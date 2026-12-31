"""Read the catalog again while the server runs, so a table or column added since startup is
served once it is checked, and one the database dropped leaves the catalog.

A reload runs every refresh_minutes, and at once, at most once a minute, when a query names a
table or column the catalog lacks or reads a column its table lost. It reads every table and
column as startup did. A table whose columns are unchanged keeps the very objects startup made,
and so does each column a changed table keeps, so what a served column comes back as changes
only when the value check finds a text column personal whose earlier samples held no text, or
in PHI mode when a check after startup finds a record number, in a new table, a new column or
a number column whose earlier samples held no value, which gives its stand-ins to the number
columns of its name: each reload checks a column whose samples held nothing again, on its
table's newest rows. Each new column goes through what startup applied: the labels in
pseudogate.yaml, dbt meta (the manifest is read again when it changed), BigQuery policy tags,
the name rules, strict mode, keys, parts: outside PHI mode and, in PHI mode, its classes. Then the value check runs on
it in the background, with PHI mode's number check, and its table waits for that check before
it is served, as at startup. The new catalog replaces the old one only after all of that is
set, so no query reads a new column unchecked.

DuckDB is not reloaded: no other process can change a file pseudogate holds open. The log
names tables and columns, never a value.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import phi as phi_rules
from .catalog import DEFAULT_PARTS_MIN_ROWS, Catalog, Table
from .detect import detect_columns, log_detected
from .labels import DbtDocs, Label, apply_labels, read_dbt_manifest
from .parts import apply_parts

logger = logging.getLogger("pseudogate")

# A query that names a table or column the catalog lacks reloads it at most this often, so a
# misspelled name sent again and again does not read the whole catalog each time.
ON_DEMAND_SECONDS = 60


@dataclass
class Rules:
    """What startup applied to each column, kept to apply to new ones."""

    schemas: list[str]  # as given; empty for the database's default
    labels: list[Label]  # personal: in pseudogate.yaml
    public: list[Label]
    detect: str | None  # None keeps the default value scan; names applies the JSON key rule instead
    strict: bool
    manifest: Path | None = None
    phi_clean_text: bool = False  # PHI mode cleans text in this process
    phi_fix: str = phi_rules.PHI_EXTRA  # how a withheld text column names the phi extra
    parts: list[Label] = field(default_factory=list)  # parts: in pseudogate.yaml, unused in PHI mode
    parts_min_rows: int = DEFAULT_PARTS_MIN_ROWS


@dataclass
class Changes:
    """What a reload found, by name."""

    added_tables: list[str] = field(default_factory=list)
    added_columns: list[str] = field(default_factory=list)
    dropped_tables: list[str] = field(default_factory=list)
    dropped_columns: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.added_tables or self.added_columns or self.dropped_tables or self.dropped_columns)

    def line(self) -> str:
        parts = [
            (words, names)
            for words, names in (
                ("added tables", self.added_tables),
                ("added columns", self.added_columns),
                ("dropped tables", self.dropped_tables),
                ("dropped columns", self.dropped_columns),
            )
            if names
        ]
        return "; ".join(f"{words} {', '.join(names)}" for words, names in parts)


class Refresh:
    """Reloads ``gateway.catalog``, which only it replaces once the gateway serves."""

    def __init__(self, gateway, rules: Rules, minutes: int, *, clock=time.monotonic):
        self._gateway = gateway
        self._rules = rules
        self.minutes = minutes
        self.clock = clock  # seconds, for ON_DEMAND_SECONDS
        self._lock = threading.Lock()  # one reload at a time
        self._last: float | None = None  # when the last reload began, by clock
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._manifest: tuple[tuple[int, int], DbtDocs] | None = None  # the manifest as last read, by its file's stamp

    def start(self) -> None:
        """Reload every ``minutes`` in a thread of its own, until stop()."""
        logger.info(
            "reading the catalog again every %d minute%s, and when a query names a table or column it lacks "
            "(at most once a minute)",
            self.minutes,
            "" if self.minutes == 1 else "s",
        )
        with self._lock:
            if self._stopped.is_set() or self._thread is not None:
                return
            thread = threading.Thread(target=self._every, name="pseudogate-catalog-reload", daemon=True)
            thread.start()
            self._thread = thread

    def stop(self) -> None:
        self._stopped.set()

    def join(self) -> None:
        # The lock drains an on-demand reload as well as a periodic one.
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join()

    def reload(self) -> Changes:
        """Reload now and return what changed. What reading the catalog raises is raised, and the
        catalog stays as it was."""
        with self._lock:
            return Changes() if self._stopped.is_set() else self._reload()

    def on_demand(self) -> None:
        """Reload now, unless a reload began less than ON_DEMAND_SECONDS ago."""
        with self._lock:
            if self._stopped.is_set():
                return
            if self._last is None or self.clock() - self._last >= ON_DEMAND_SECONDS:
                self._logged()

    def _every(self) -> None:
        while not self._stopped.wait(self.minutes * 60):
            with self._lock:
                if self._stopped.is_set():
                    return
                self._logged()

    def _logged(self) -> None:
        try:
            self._reload()
        except Exception as error:
            # Only the error's class: a database's message can quote a value.
            logger.warning(
                "could not read the catalog again, so the tables and columns read before stay served: %s",
                type(error).__name__,
            )

    def _reload(self) -> Changes:
        # Set before reading, so a reload that fails also counts for ON_DEMAND_SECONDS.
        self._last = self.clock()
        gateway = self._gateway
        current = gateway.catalog
        fresh = gateway.backend.load_catalog(self._rules.schemas)
        before = {(t.schema, t.name): t for t in current.tables}
        changes = Changes()
        tables: list[Table] = []  # the new catalog's tables
        changed: list[Table] = []  # its new and changed tables
        unchanged: list[Table] = []  # the tables it keeps as they were
        new_parts: list[Table] = []  # each new table, and each changed one with only its new columns
        kept_parts: list[Table] = []  # each table with only the columns it keeps from the catalog
        dropped_columns: list[tuple[str, str]] = []
        for table in fresh.tables:
            old = before.pop((table.schema, table.name), None)
            if old is None:
                tables.append(table)
                changed.append(table)
                new_parts.append(table)
                changes.added_tables.append(table.display_name)
                continue
            # A column whose type changed is a new column: its type decides which rules apply.
            kept = {(c.name, c.type): c for c in old.columns}
            # An ALTER can change a column's collation and keep its type, and the collation sets
            # how a search compares letters (search.like_folds), so a kept column takes the fresh one.
            for column in table.columns:
                if (column.name, column.type) in kept:
                    kept[(column.name, column.type)].collation = column.collation
            now = {(c.name, c.type) for c in table.columns}
            columns = [kept.get((c.name, c.type), c) for c in table.columns]
            added = [c for c in table.columns if (c.name, c.type) not in kept]
            dropped = [c for c in old.columns if (c.name, c.type) not in now]
            if not added and not dropped and old.external == table.external:
                tables.append(old)
                unchanged.append(old)
                kept_parts.append(old)
                continue
            merged = Table(
                old.schema,
                old.name,
                columns,
                old.description,
                database=old.database,
                pseudo_columns=table.pseudo_columns,
                external=table.external,
            )
            tables.append(merged)
            changed.append(merged)
            kept_parts.append(Table(old.schema, old.name, [c for c in columns if (c.name, c.type) in kept]))
            if added:
                new_parts.append(Table(old.schema, old.name, added, database=old.database))
            changes.added_columns += [f"{merged.display_name}.{c.name}" for c in added]
            changes.dropped_columns += [f"{merged.display_name}.{c.name}" for c in dropped]
            dropped_columns += [(merged.display_name, c.name) for c in dropped]
        changes.dropped_tables = [t.display_name for t in before.values()]
        if new_parts:
            self._check_new(new_parts, kept_parts, current)
        # Where unqualified names are looked up stays as at startup: on BigQuery with no datasets
        # set, a fresh read would take whichever dataset sorts first now, so a dataset made later
        # could change which table a name like orders reads.
        catalog = (
            Catalog(current.dialect, tables, search_schemas=current.search_schemas, database=current.database)
            if changes
            else current
        )
        # Queued for their value check before the catalog serves them: a query reads the catalog
        # before it reads which tables wait, so it never takes a new table as checked. Each
        # reload, whether or not the catalog changed, also queues each unchanged table with a
        # column no sample has shown a value in, so a column added empty is checked once filled.
        if gateway.scan is not None:
            gateway.scan.add(changed, changes.dropped_tables, dropped_columns, unchanged, catalog=catalog)
        if not changes:
            return changes
        if gateway.hints is not None:
            gateway.hints.forget(changes.dropped_tables)
            gateway.hints.add(changed, gateway.scan)
        gateway.catalog = catalog
        logger.info("catalog read again: %s", changes.line())
        return changes

    def _check_new(self, parts: list[Table], kept: list[Table], current: Catalog) -> None:
        """Apply what startup applies to the new columns, which are all of ``parts``' columns."""
        rules = self._rules
        gateway = self._gateway
        docs = self._docs()
        apply_labels(parts, rules.labels + (docs.labels if docs else []), docs)
        detect_columns(parts, rules.public, rules.detect, rules.strict, phi_mode=gateway.phi is not None)
        gateway.backend.load_keys(Catalog(current.dialect, parts, search_schemas=current.search_schemas, database=current.database))
        if gateway.phi is not None:
            phi_rules.classify(parts, rules.public, clean_text=rules.phi_clean_text, fix=rules.phi_fix, served=kept)
            phi_rules.log_changes(parts)
        else:
            apply_parts(parts, rules.parts, min_rows=rules.parts_min_rows)
            log_detected(parts)

    def _docs(self) -> DbtDocs | None:
        """The dbt manifest's labels and descriptions, read again when its file changed."""
        path = self._rules.manifest
        if path is None:
            return None
        stat = os.stat(path)
        stamp = (stat.st_mtime_ns, stat.st_size)
        if self._manifest is None or self._manifest[0] != stamp:
            self._manifest = (stamp, read_dbt_manifest(path))
        return self._manifest[1]

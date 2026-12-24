"""Find personal columns by their values, once at startup, in the background.

For each table, a sample of rows is read into memory, checked with the rule
``pseudogate suggest`` uses, and dropped. Only table names, column names and token kinds
are logged or saved. Until a table is checked, queries that touch it are refused. A table
whose rows cannot be read is never checked: it is served on name rules alone until --rescan.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

import yaml

from .backends import DatabaseError, QueryTimeout
from .catalog import Catalog, Table, ascii_lower
from .detect import NO_PERSONAL_WARNING, is_nested_type, is_text_type
from .freetext import Detector
from .labels import Label
from .suggest import classify_values
from .tokens import check_kind

logger = logging.getLogger("pseudogate")

SAVED_FILE = "pseudogate.detected.yaml"
SAMPLE_ROWS = 20
CELL_CHARS = 1000
# In the saved file, the "kind" of a column whose text holds personal data but is not one kind of it.
FREE_TEXT = "free_text"
HOW = "values"

_HEADER = (
    "# Written by pseudogate: what it detected by sampling values. It holds table and column\n"
    "# names and kinds only, never a value. These are guesses. To fix a false hit, list the\n"
    "# column under `public:` in pseudogate.yaml; to fix a miss, label it. Tables under\n"
    "# `unreadable` could not be read and are skipped. Delete this file or start with --rescan\n"
    "# to check again.\n"
)


@dataclass(frozen=True)
class Saved:
    scanned: dict[str, frozenset[str]]  # table -> columns already checked
    detected: dict[tuple[str, str], str]  # (table, column) -> token kind or FREE_TEXT
    unreadable: frozenset[str] = frozenset()  # tables whose rows could not be read; skipped until --rescan


def read_saved(path: Path) -> Saved:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        scanned = {str(t): frozenset(str(c) for c in cols) for t, cols in (data.get("scanned") or {}).items()}
        detected = {}
        for entry in data.get("detected") or []:
            kind = str(entry["kind"])
            if kind != FREE_TEXT:
                check_kind(kind)
            detected[(str(entry["table"]), str(entry["column"]))] = kind
        unreadable = frozenset(str(t) for t in data.get("unreadable") or [])
    except (OSError, yaml.YAMLError, AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(f"{path} could not be read; delete it or start with --rescan to check the values again") from None
    return Saved(scanned, detected, unreadable)


def write_saved(path: Path, saved: Saved) -> None:
    data = {
        "scanned": {t: sorted(cols) for t, cols in sorted(saved.scanned.items())},
        "detected": [
            {"table": t, "column": c, "kind": kind, "how": HOW} for (t, c), kind in sorted(saved.detected.items())
        ],
    }
    if saved.unreadable:
        data["unreadable"] = sorted(saved.unreadable)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(_HEADER + yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    os.replace(temporary, path)


def candidate_columns(table: Table, public: list[Label]) -> list[str]:
    """Unlabelled plain text columns the table's owner has not marked public.

    Arrays, structs and maps of text are left out: they hold no string cell to classify, and
    cutting them to 1,000 characters in SQL fails to bind on DuckDB.
    """
    return [
        c.name
        for c in table.columns
        if not c.kind and not c.hidden and is_text_type(c.type) and not is_nested_type(c.type) and not any(label.matches(table, c.name) for label in public)
    ]


class ValueScan:
    def __init__(
        self,
        backend,
        catalog: Catalog,
        detector: Detector,
        public: list[Label],
        path: Path,
        *,
        rescan: bool = False,
        rows: int = SAMPLE_ROWS,
        save: bool = True,
        on_kind=None,
    ):
        self._backend = backend
        self._catalog = catalog
        self._detector = detector
        self._public = public
        self._path = path
        self._rows = rows
        self._save = save  # False for `pseudogate check`, which must leave the saved file as the server wrote it
        self._on_kind = on_kind
        self._lock = threading.Lock()
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._saved = Saved({}, {}) if rescan or not path.exists() else read_saved(path)
        self.unreadable: frozenset[str] = self._saved.unreadable  # tables served on name rules alone
        self._thread: threading.Thread | None = None
        self._todo: list[tuple[Table, list[str]]] = []

    def start(self) -> None:
        """Apply the saved decisions, then check the other tables in a background thread."""
        for table in self._catalog.tables:
            columns = candidate_columns(table, self._public)
            done = self._saved.scanned.get(table.display_name, frozenset())
            for name in columns:
                kind = self._saved.detected.get((table.display_name, name))
                if name in done and kind:
                    self._apply(table, name, kind)
            fresh = [name for name in columns if name not in done]
            # A table whose rows could not be read before is not sampled again until --rescan, so its
            # answer stays the same; what was saved for it earlier still applies.
            if fresh and table.display_name not in self._saved.unreadable:
                self._todo.append((table, fresh))
                self._pending.add(table.display_name)
        if self._todo:
            logger.info("checking values in %d tables; queries that touch them wait until they are checked", len(self._todo))
            self._thread = threading.Thread(target=self._run, name="pseudogate-value-scan", daemon=True)
            self._thread.start()
        else:
            logger.info("values were checked on an earlier start: read %s", self._path.name)

    def waiting(self) -> frozenset[str]:
        """Tables whose columns have not been checked, which queries may not touch."""
        with self._lock:
            return frozenset(self._pending | self._failed)

    def refusal(self, table: Table) -> str:
        with self._lock:
            failed = table.display_name in self._failed
        if failed:
            return (
                f"{table.display_name} could not be checked for personal data, so it is closed. "
                "Ask the person running pseudogate to look at its log."
            )
        return f"Still checking this table, try again shortly: {table.display_name}."

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _apply(self, table: Table, name: str, kind: str) -> None:
        column = next(c for c in table.columns if c.name == name)
        if kind == FREE_TEXT:
            column.clean_text = True
        else:
            column.kind = kind
        column.detected = HOW
        if self._on_kind:
            self._on_kind(column, kind)

    def _run(self) -> None:
        scanned = dict(self._saved.scanned)
        detected = dict(self._saved.detected)
        unreadable = set(self._saved.unreadable)
        for table, columns in self._todo:
            name = table.display_name
            try:
                self._check(table, columns, scanned, detected)
            except QueryTimeout as stopped:
                logger.warning(
                    "could not read rows from %s within query_timeout (%g s), so its text columns were not checked by value",
                    name,
                    stopped.seconds,
                )
                unreadable.add(name)
                self._finish(name)
            except DatabaseError:
                # A view the database cannot read row by row; the error text may quote data, so it is left out.
                logger.warning("could not read rows from %s, so its text columns were not checked by value", name)
                unreadable.add(name)
                self._finish(name)
            except Exception as error:
                # Only this table stays closed; say only the error's class, its message may quote a value.
                logger.error("value scan failed table=%s error=%s", name, type(error).__name__)
                with self._lock:
                    self._pending.discard(name)
                    self._failed.add(name)
        self.unreadable = frozenset(unreadable)
        if self._save:
            try:
                write_saved(self._path, Saved(scanned, detected, frozenset(unreadable)))
            except OSError as error:
                logger.warning("could not save %s: %s", self._path.name, type(error).__name__)
        logger.info("value scan finished")
        if not any(c.kind or c.clean_text for t in self._catalog.tables for c in t.columns):
            logger.warning(NO_PERSONAL_WARNING)

    def _check(self, table: Table, columns: list[str], scanned: dict, detected: dict) -> None:
        name = table.display_name
        try:
            rows = self._backend.sample(table, columns, self._rows, spread=True, cell_chars=CELL_CHARS)
        except QueryTimeout:
            # Rows spread across a table are picked from all of it, while the first rows of a
            # large table, or of a view over a join, often read at once. Checking those beats
            # serving the table on name rules alone. BigQuery reads first rows both times.
            logger.info("value scan table=%s ran past query_timeout picking rows, so its first rows are checked", name)
            rows = self._backend.sample(table, columns, self._rows, cell_chars=CELL_CHARS)
        for index, column in enumerate(columns):
            values = [r[index][:CELL_CHARS] for r in rows if isinstance(r[index], str) and r[index].strip()]
            found = classify_values(self._detector, values) if values else None
            if found:
                kind = found[0] or FREE_TEXT
                detected[(name, column)] = kind
                self._apply(table, column, kind)
                logger.info("detected by values: %s.%s (%s)", name, column, kind)
        if rows:
            # A table with no rows shows nothing, so it is checked again on the next start.
            scanned[name] = frozenset(scanned.get(name, frozenset()) | set(columns))
        logger.info("value scan table=%s sampled=%d", name, len(rows))
        self._finish(name)

    def _finish(self, name: str) -> None:
        with self._lock:
            self._pending.discard(name)

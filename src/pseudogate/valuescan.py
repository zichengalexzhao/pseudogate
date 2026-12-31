"""Find personal columns by their values, in the background: at startup, and for each table a
catalog reload finds new or changed or with a column no sample has shown a value in yet.

For each table, a sample of rows is read into memory, checked with the rule ``pseudogate
suggest`` uses, and dropped. The sample is spread across the table, except for an unchanged
table a reload queues only for its columns no sample has shown a value in: that sample is its
newest rows by primary key, or without one a few pages or its first rows, and never sorts the
whole table. Only table names, column names and token kinds are logged or saved. Nothing is
served from a table before its check: a query that touches an unchecked table moves it to the
front of the scan and waits for its check, up to QUERY_WAIT seconds, and is refused after that.
A table whose rows cannot be read is never checked: it is served on name rules alone until
--rescan.

In PHI mode the scan also reads the number columns no rule names and tells record numbers
from measures (phi.judge_numbers). A record number becomes key stand-ins, and so does every
number column of the same name, so a table waits for the check of each other table that has
an unchecked number column of a name it shares. A table's declared primary key of one number
column, which already comes back as key stand-ins, shares them the same way at start. A table
whose rows cannot be read has those number columns withheld until --rescan, unless they are
named like a measure. A reload's tables take part as startup's do: each number column a
reload checks, whether its table is new, it is new or it is checked again, gets the stand-ins
of a record number of its name and gives its own to the columns of its name in every table,
served ones included, which wait for that check. A reload's check withholds a number column
whose sample holds too few values to judge (phi.withhold_few) and checks it again at each
reload, while startup's judges whatever its sample holds. Once the startup checks end, at
every start, PHI mode also counts which tables and public: columns can single out one person
(singling.py), in the scan's thread, after ``then``.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from .backends import DatabaseError, QueryTimeout
from .catalog import Catalog, Table, ascii_lower
from . import phi, singling
from .detect import NO_PERSONAL_WARNING, is_json_type, is_nested_type, is_text_type
from .freetext import Detector, finds_names, holds_json, json_texts
from .labels import Label
from .suggest import classify_values
from .tokens import check_kind

logger = logging.getLogger("pseudogate")

SAVED_FILE = "pseudogate.detected.yaml"
SAMPLE_ROWS = 20
CELL_CHARS = 1000
QUERY_WAIT = 15  # seconds a query waits for the check of an unchecked table it names
# In the saved file, the "kind" of a column whose text holds personal data but is not one kind of it.
FREE_TEXT = "free_text"
HOW = "values"
# In the saved file, the finder that checked its text columns when it was not a model: fixed
# patterns, without the presidio extra. A file another finder wrote is not trusted, as a column
# one finder passed can hold what only the other finds, such as a name.
PATTERNS = "patterns"

_HEADER = (
    "# Written by pseudogate: what it detected by sampling values. It holds table and column\n"
    "# names and kinds only, never a value. These are guesses. To fix a false hit, list the\n"
    "# column under `public:` in pseudogate.yaml; to fix a miss, label it. Tables under\n"
    "# `unreadable` could not be read and are skipped. In PHI mode, columns under `measures`\n"
    "# are numbers served as stored whose values differ in nearly every row. `finder: patterns`\n"
    "# means text was checked by fixed patterns, without the presidio extra; a start with the\n"
    "# extra checks it again. Delete this file or start with --rescan to check again.\n"
)


@dataclass(frozen=True)
class Saved:
    scanned: dict[str, frozenset[str]]  # table -> columns already checked
    detected: dict[tuple[str, str], str]  # (table, column) -> token kind or FREE_TEXT
    unreadable: frozenset[str] = frozenset()  # tables whose rows could not be read; skipped until --rescan
    measures: frozenset[tuple[str, str]] = frozenset()  # (table, column) of PHI mode's near-unique measures
    finder: str = ""  # PATTERNS when fixed patterns checked the text; "" for a model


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
        measures = frozenset((str(entry["table"]), str(entry["column"])) for entry in data.get("measures") or [])
        finder = str(data.get("finder") or "")
    except (OSError, yaml.YAMLError, AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(f"{path} could not be read; delete it or start with --rescan to check the values again") from None
    return Saved(scanned, detected, unreadable, measures, finder)


def write_saved(path: Path, saved: Saved) -> None:
    data = {"finder": saved.finder} if saved.finder else {}
    data |= {
        "scanned": {t: sorted(cols) for t, cols in sorted(saved.scanned.items())},
        "detected": [
            {"table": t, "column": c, "kind": kind, "how": HOW} for (t, c), kind in sorted(saved.detected.items())
        ],
    }
    if saved.unreadable:
        data["unreadable"] = sorted(saved.unreadable)
    if saved.measures:
        data["measures"] = [{"table": t, "column": c} for t, c in sorted(saved.measures)]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(_HEADER + yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    os.replace(temporary, path)


def candidate_columns(table: Table, public: list[Label], *, json: bool = True) -> list[str]:
    """Unlabelled plain text columns, and with ``json`` JSON columns, the table's owner has not marked public.

    JSON columns and file columns marked for JSON sampling are read as text. Other arrays,
    structs and maps are left out because they do not hold a string cell to classify.
    """
    return [
        c.name
        for c in table.columns
        if not c.kind
        and not c.hidden
        and (c.dynamic or (is_text_type(c.type) and not is_nested_type(c.type)) or (json and (is_json_type(c.type) or c.sample_as_json)))
        and not any(label.matches(table, c.name) for label in public)
    ]


def _is_document(cell: str) -> bool:
    """Whether a sampled text cell holds a JSON object or array, as MariaDB stores a JSON column;
    a cell cut at CELL_CHARS no longer parses, so one that starts like a document counts."""
    return holds_json(cell) or (len(cell) >= CELL_CHARS and cell.lstrip().startswith(("{", "[")))


def _json_holds_personal(detector: Detector, cells: list[str]) -> bool:
    """Whether cleaning would replace anything in sampled cells that hold JSON."""
    texts: list[str] = []
    for cell in cells:
        found, secret = json_texts(cell)
        if secret:
            return True
        texts += [text for text in found if text.strip()]
    return bool(texts) and classify_values(detector, texts) is not None


class ValueScan:
    def __init__(
        self,
        backend,
        catalog: Catalog,
        detector: Detector | None,
        public: list[Label],
        path: Path,
        *,
        rescan: bool = False,
        rows: int = SAMPLE_ROWS,
        save: bool = True,
        on_kind=None,
        numbers: bool = False,
    ):
        self._backend = backend
        self._catalog = catalog
        self._detector = detector
        self._public = public
        self._path = path
        self._rows = rows
        self._save = save  # False for `pseudogate check`, which must leave the saved file as the server wrote it
        self._on_kind = on_kind
        # PHI mode, after phi.classify: also check the number columns no rule names. Text columns
        # are checked only with a detector.
        self._numbers = numbers
        self.wait = QUERY_WAIT
        self._lock = threading.Lock()
        self._ended = threading.Condition(self._lock)  # notified when a table's check ends
        self._write_lock = threading.Lock()  # held while the saved file is written
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._stopped = threading.Event()
        self._skipped: set[str] = set()  # tables whose rows a check again could not read; not saved
        # The table object each pending name waits for. A reload can queue a newer version of a
        # table whose older version is being checked; that older check's end leaves it pending.
        self._queued: dict[str, Table] = {}
        read = not rescan and path.exists()
        saved = read_saved(path) if read else Saved({}, {})
        # Without a detector (pseudogate reveal) the file is applied whoever wrote it, and its
        # finder is written back as it was.
        self._finder = saved.finder if detector is None else "" if finds_names(detector) else PATTERNS
        if read and saved.finder != self._finder:
            logger.info(
                "%s was written after checking text %s, so the values are checked again",
                path.name,
                "by fixed patterns" if saved.finder else "with the presidio extra",
            )
            saved = Saved({}, {})
        # What is known so far, from the saved file and from each check this run; written back
        # to the file after each round of checks. Changed only under _lock.
        self._scanned = dict(saved.scanned)
        self._detected = dict(saved.detected)
        self._unreadable = set(saved.unreadable)
        self._measures = set(saved.measures)
        self.unreadable: frozenset[str] = saved.unreadable  # tables served on name rules alone
        self.singling: list[singling.Finding] = []  # PHI mode's warnings about singling out one person, once counted
        self._threads: list[threading.Thread] = []
        self._running = False  # a thread is checking tables; set and cleared under _lock
        # Tables not started yet, in the order they are checked: each with its text and number
        # columns, True when only its newest rows are read, and True when a catalog read queued it.
        self._todo: list[tuple[Table, list[str], list[str], bool, bool]] = []
        self._waits: dict[str, set[str]] = {}  # table -> tables whose check it waits for, itself among them until checked
        self._fresh: dict[str, set[str]] = {}  # queued or running table -> its unchecked number columns, ascii_lower
        self._current: str | None = None  # the table being checked now
        self._started = 0.0  # when its check began, by time.monotonic()
        self._checks = 0  # checks ended so far,
        self._spent = 0.0  # and the seconds they took

    @property
    def measures(self) -> list[str]:
        """PHI mode's measures whose sampled values differ in nearly every row, as table.column."""
        return [f"{t}.{c}" for t, c in sorted(self._measures)]

    def apply_saved(self) -> list[tuple[Table, list[str], list[str]]]:
        """Apply the saved decisions and return the tables, text columns and number columns still to check.

        ``pseudogate reveal`` calls it alone, with no detector: it reads what the server saved
        and samples nothing.
        """
        return self._plan(self._catalog.tables)

    def _plan(
        self, tables: list[Table], served: frozenset[tuple[str, str]] = frozenset()
    ) -> list[tuple[Table, list[str], list[str]]]:
        """Apply the saved decisions to ``tables`` and return what is left to check in each.

        ``served`` are the (table, column) a reload keeps: what was saved for them was applied,
        and its warnings logged, when they were first served.
        """
        todo = []
        for table in tables:
            name = table.display_name
            text = self._text_columns(table)
            numbers = [c.name for c in phi.number_columns(table)] if self._numbers else []
            done = self._scanned.get(name, frozenset())
            for column in text + numbers:
                kind = self._detected.get((name, column))
                if column in done and kind and (name, column) not in served:
                    self._apply(table, column, kind)
                    if column in numbers:
                        logger.warning("PHI mode: %s", phi.record_number_warning(f"{name}.{column}"))
            for column in numbers:
                if (name, column) in self._measures and (name, column) not in served:
                    logger.warning("PHI mode: %s", phi.measure_warning(f"{name}.{column}"))
            fresh_text, fresh_numbers = self._unchecked(table)
            # A table whose rows could not be read before is not sampled again until --rescan, so its
            # answer stays the same; what was saved for it earlier still applies.
            if name in self._unreadable:
                if fresh_numbers:
                    phi.withhold_unread([c for c in table.columns if c.name in fresh_numbers])
                    logger.warning("PHI mode: %s", phi.unread_warning(name))
            elif fresh_text or fresh_numbers:
                todo.append((table, fresh_text, fresh_numbers))
        if self._numbers:
            self._share()
        return todo

    def _text_columns(self, table: Table) -> list[str]:
        # PHI mode checks text columns by value only with a detector, and never JSON columns,
        # which it cleans whatever a sample holds.
        if self._numbers and self._detector is None:
            return []
        return candidate_columns(table, self._public, json=not self._numbers)

    def _unchecked(self, table: Table) -> tuple[list[str], list[str]]:
        """The candidate text columns no sample has shown text in yet, and in PHI mode the number
        columns not judged yet: no sample has shown a value in them, or too few (phi.withhold_few)."""
        done = self._scanned.get(table.display_name, frozenset())
        text = [name for name in self._text_columns(table) if name not in done]
        numbers = [c.name for c in phi.unjudged_numbers(table) if c.name not in done] if self._numbers else []
        return text, numbers

    def start(self, then=None) -> None:
        """Apply the saved decisions, then check the other tables in a background thread.

        ``then`` runs in that thread once every table is checked, or in a thread of its own when
        none needs checking; join() waits for it either way. In PHI mode the singling counts run
        just after it, so the schema hints it reads never wait behind them.
        """
        if self._numbers:
            then = self._singling_after(then)
        self._todo = [(table, text, numbers, False, False) for table, text, numbers in self.apply_saved()]
        self._fresh = {table.display_name: {ascii_lower(c) for c in numbers} for table, _, numbers, *_ in self._todo}
        self._waits = {table.display_name: {table.display_name} for table, *_ in self._todo}
        self._wait_on()
        self._pending.update(self._waits)
        self._queued.update((table.display_name, table) for table, *_ in self._todo)
        if self._todo:
            logger.info("checking values in %d tables; queries that touch them wait until they are checked", len(self._todo))
            self._running = True
            with self._lock:
                self._start_worker("pseudogate-value-scan", self._run, then, True)
        else:
            logger.info("values were checked on an earlier start: read %s", self._path.name)
            if then is not None:
                name = "pseudogate-singling" if self._numbers else "pseudogate-value-hints"
                with self._lock:
                    self._start_worker(name, then)

    def _start_worker(self, name, target, *args) -> None:
        # Hold _lock: a reload can queue a new scan while a previous callback is still running.
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        thread.start()
        self._threads = [active for active in self._threads if active.is_alive()] + [thread]

    def _singling_after(self, then):
        def run() -> None:
            if then is not None:
                then()
            # A scan stopped as the server closes starts no count.
            if not self._stopped.is_set():
                self.singling = singling.check(self._backend, self._catalog, self._stopped.is_set)

        return run

    def _wait_on(self) -> None:
        """Make each table wait for every check not ended yet of a number column of a name it
        shares. Hold _lock.

        A record number a check finds reaches every number column of its name (_share), so a
        table that serves a number column waits for each check that could change it.
        """
        if not self._numbers:
            return
        for table in self._catalog.tables:
            name = table.display_name
            names = {ascii_lower(c.name) for c in phi.number_columns(table)}
            others = {other for other, found in self._fresh.items() if other != name and found & names}
            if others:
                self._waits.setdefault(name, set()).update(others)
                self._pending.add(name)

    def add(
        self,
        tables: list[Table],
        dropped_tables: Iterable[str] = (),
        dropped_columns: Iterable[tuple[str, str]] = (),
        unchanged: Iterable[Table] = (),
        *,
        catalog: Catalog | None = None,
    ) -> None:
        """Queue the tables a catalog reload found new or changed, before they are served.

        What is known of their columns applies first, as at startup; a table with columns left
        to check waits for its check, which runs in the background like the startup scan.
        What was known of a table or (table, column) the database no longer has is forgotten,
        so one made again later is checked again. Of the ``unchanged`` tables, each with a
        column no sample has shown a value in is checked again on that column, and waits for it:
        a column a migration added is often empty when first checked and filled later. That
        check reads the table's newest rows by primary key, where such a column gets its first
        values, since a spread sample can sort a whole table and would do so at every reload.

        ``catalog`` is the reloaded catalog the server is about to serve. In PHI mode a record
        number reaches the number columns of its name across it, and a table waits for the
        checks that could change one of its number columns.
        """
        start = False
        with self._lock:
            before = {table.display_name: table for table in self._catalog.tables}
            if catalog is not None:
                self._catalog = catalog
            for name in dropped_tables:
                self._scanned.pop(name, None)
                self._unreadable.discard(name)
                for key in [key for key in self._detected if key[0] == name]:
                    del self._detected[key]
                self._measures = {key for key in self._measures if key[0] != name}
                self._forget(name)
            for name, column in dropped_columns:
                if name in self._scanned:
                    self._scanned[name] = self._scanned[name] - {column}
                self._detected.pop((name, column), None)
                self._measures.discard((name, column))
            for table in tables:
                self._forget(table.display_name)
            # A changed table keeps the very column objects it served.
            served = frozenset(
                (table.display_name, column.name)
                for table in tables
                if (old := before.get(table.display_name)) is not None
                for column in table.columns
                if any(column is kept for kept in old.columns)
            )
            todo = [(table, text, numbers, False, True) for table, text, numbers in self._plan(tables, served)]
            for table in unchanged:
                name = table.display_name
                # A table already waiting is checked on every column it lacks; a failed one
                # stays closed and an unreadable one is skipped, as at startup, and so is one
                # whose rows an earlier check again could not read this run.
                if name in self._queued or name in self._failed or name in self._unreadable or name in self._skipped:
                    continue
                text, numbers = self._unchecked(table)
                if text or numbers:
                    todo.append((table, text, numbers, True, True))
            for table, text, numbers, newest, read in todo:
                name = table.display_name
                self._todo.append((table, text, numbers, newest, read))
                self._fresh[name] = {ascii_lower(c) for c in numbers}
                self._waits.setdefault(name, set()).add(name)
                self._pending.add(name)
                self._queued[name] = table
                # Once stop() was called nothing checks them, so they stay closed.
                start = start or not (self._running or self._stopped.is_set())
            self._wait_on()
            if start:
                self._running = True
                self._start_worker("pseudogate-value-scan", self._run, None, False)

    def _forget(self, name: str) -> None:
        """Stop waiting for a table's older version; a check of it already running ends it. Hold _lock."""
        self._todo = [item for item in self._todo if item[0].display_name != name]
        self._failed.discard(name)
        self._skipped.discard(name)
        if name != self._current:
            self._queued.pop(name, None)
            self._fresh.pop(name, None)
            self._waits.pop(name, None)
            self._pending.discard(name)
            self._release(name)

    def _release(self, name: str) -> None:
        """Count a table's check as ended for each table that waits for it. Hold _lock."""
        for table, waits in list(self._waits.items()):
            waits.discard(name)
            if not waits:
                del self._waits[table]
                self._pending.discard(table)
        self._ended.notify_all()

    def wait_checked(self, tables: list[Table]) -> None:
        """Wait for these tables' checks or shutdown, without reordering the queue."""
        names = {table.display_name for table in tables}
        with self._lock:
            while not self._stopped.is_set() and self._pending.intersection(names):
                self._ended.wait()

    def waiting(self) -> frozenset[str]:
        """Tables whose columns have not been checked, which queries may not touch."""
        with self._lock:
            return frozenset(self._pending | self._failed)

    def wait_for(self, tables: list[Table]) -> None:
        """Move these tables, and the tables whose check they wait for, to the front of the scan,
        and wait until each one's check ends.

        Returns after ``wait`` seconds even if a check is still running. A check already
        running is never stopped, so the wait can include the end of another table's check.
        """
        wanted = [table.display_name for table in tables]
        deadline = time.monotonic() + self.wait
        with self._lock:
            needed = set(wanted).union(*(self._waits.get(name, set()) for name in wanted))
            first = {name: index for index, name in enumerate(wanted)}
            front = sorted(
                (item for item in self._todo if item[0].display_name in needed),
                key=lambda item: first.get(item[0].display_name, len(wanted)),
            )
            if front:
                self._todo = front + [item for item in self._todo if item[0].display_name not in needed]
            unchecked = [name for name in wanted if name in self._pending]
            if unchecked:
                logger.info("a query waits up to %g seconds for the value check of %s", self.wait, ", ".join(unchecked))
            while self._pending.intersection(wanted):
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                self._ended.wait(left)

    def refusal(self, table: Table) -> str:
        name = table.display_name
        with self._lock:
            if name in self._failed:
                return (
                    f"{name} could not be checked for personal data, so it is closed. "
                    "Ask the person running pseudogate to look at its log."
                )
            left = len(self._todo) + (1 if self._current else 0)
            ahead = next((i for i, (t, *_) in enumerate(self._todo) if t.display_name == name), None)
            if name == self._current:
                place = "being checked now"
            elif ahead is not None:
                place = "next in line" if ahead == 0 else f"behind {_count(ahead, 'other table')}"
            else:
                others = ", ".join(sorted(self._waits.get(name, set()) - {name}))
                place = f"waiting for the check of {others}, which has a number column of a name it shares"
            running = time.monotonic() - self._started if self._current else 0.0
            each = self._spent / self._checks if self._checks else 0.0
            # A query is refused only after waiting, so the check now running is often slower than
            # those before it, and the pace so far would understate it: its own time is said instead.
            if self._checks and running <= each:
                pace = f" (about {_duration(left * each)} at the pace so far)"
            elif self._checks:
                rest = left - 1
                pace = f" (the check now running has taken {_duration(running)} so far"
                if rest:
                    others = "the other one takes" if rest == 1 else f"the other {rest} take"
                    pace += f"; {others} about {_duration(rest * each)} at the pace so far"
                pace += ")"
            elif self._current:
                pace = f" (the first check has run for {_duration(running)} so far)"
            else:
                pace = ""
        return (
            f"Still checking this table for personal data: {name}. It is {place}, with "
            f"{_count(left, 'table')} left to check in all{pace}. Try again shortly."
        )

    def status(self, table: Table) -> str:
        """What a table listing says about a table queries may not touch yet."""
        with self._lock:
            failed = table.display_name in self._failed
        if failed:
            return self.refusal(table).rstrip(".")
        return "still checking this table for personal data, and a query on it waits for that check"

    def join(self, timeout: float | None = None) -> None:
        with self._lock:
            thread = self._threads[-1] if self._threads else None
        if thread is not None:
            thread.join(timeout)

    def stop(self, *, all_workers: bool = False) -> None:
        """Stop the scan and save the tables checked. An embedded caller also drains earlier callbacks.

        Call it before closing the backend and before the process exits. spaCy's matrix library,
        BLIS, frees its memory in an exit handler and aborts the process when this thread is
        inside one of its calls then. A table whose check is cut short is checked on the next start.
        """
        with self._lock:
            self._stopped.set()
            self._todo.clear()
            self._ended.notify_all()
            threads = self._threads
        if all_workers:
            for thread in threads:
                thread.join()
        else:
            self.join()

    def _apply(self, table: Table, name: str, kind: str) -> None:
        column = next(c for c in table.columns if c.name == name)
        if kind == FREE_TEXT:
            column.clean_text = True
        else:
            column.kind = kind
        column.detected = HOW
        if self._on_kind:
            self._on_kind(column, kind)

    def _run(self, then, startup: bool) -> None:
        try:
            self._scan_all(startup)
        finally:
            if then is not None:
                then()

    def _scan_all(self, startup: bool) -> None:
        while (item := self._next()) is not None:
            table, text, numbers, newest, read = item
            name = table.display_name
            failed = False
            unchecked = "columns" if numbers else "text columns"
            try:
                # Numbers first: on BigQuery they can be read where text cannot (capped_query).
                if numbers:
                    self._check_numbers(table, numbers, newest, read)
                    unchecked = "text columns"
                # A close during the number check ends the table here: its text sample is a
                # query of its own, which could hold the close up to query_timeout.
                if text and not self._stopped.is_set():
                    self._check_text(table, text, newest)
            except _NotReadAgain as error:
                # The table was checked and served before. Saving it as unreadable for one failed
                # read, such as a dropped connection, would also skip the value check of each
                # column a later migration adds to it; it stays as it was until the next start.
                logger.warning(
                    "could not read rows from %s to check it again by value (%s), so it stays as it was until the next start",
                    name,
                    error.kind,
                )
                with self._lock:
                    self._skipped.add(name)
            except QueryTimeout as stopped:
                logger.warning(
                    "could not read rows from %s within query_timeout (%g s), so its %s were not checked by value",
                    name,
                    stopped.seconds,
                    unchecked,
                )
                with self._lock:
                    self._unreadable.add(name)
            except DatabaseError:
                # A view the database cannot read row by row; the error text may quote data, so it is left out.
                logger.warning("could not read rows from %s, so its %s were not checked by value", name, unchecked)
                with self._lock:
                    self._unreadable.add(name)
            except Exception as error:
                # Only this table stays closed; say only the error's class, its message may quote a value.
                logger.error("value scan failed table=%s error=%s", name, type(error).__name__)
                failed = True
            self._finish(table, failed)
        # A reload can start the next round's thread while this one still writes: one writer at
        # a time, each with what is known when it writes, so an older record never lands last.
        with self._write_lock:
            with self._lock:
                known = Saved(
                    dict(self._scanned),
                    dict(self._detected),
                    frozenset(self._unreadable),
                    frozenset(self._measures),
                    self._finder,
                )
            self.unreadable = known.unreadable
            if self._save:
                try:
                    write_saved(self._path, known)
                except OSError as error:
                    logger.warning("could not save %s: %s", self._path.name, type(error).__name__)
        if self._stopped.is_set():
            logger.info("value scan stopped as the server closes; tables it did not check are checked on the next start")
            return
        logger.info("value scan finished")
        # PHI mode changes columns by their names and types whatever this scan finds.
        if startup and not self._numbers and not any(c.kind or c.clean_text for t in self._catalog.tables for c in t.columns):
            logger.warning(NO_PERSONAL_WARNING)

    def _next(self) -> tuple[Table, list[str], list[str], bool, bool] | None:
        with self._lock:
            if not self._todo:
                # Cleared under the lock, so a table add() queues from now on starts a new thread.
                self._running = False
                return None
            item = self._todo.pop(0)
            self._current, self._started = item[0].display_name, time.monotonic()
            return item

    def _sample(self, table: Table, columns: list[str], rows: int, **options) -> list[tuple]:
        try:
            return self._backend.sample(table, columns, rows, spread=True, **options)
        except QueryTimeout:
            # Rows spread across a table are picked from all of it, while the first rows of a
            # large table, or of a view over a join, often read at once. Checking those beats
            # serving the table on name rules alone.
            logger.info(
                "value scan table=%s ran past query_timeout picking rows, so its first rows are checked", table.display_name
            )
            return self._backend.sample(table, columns, rows, **options)

    def _newest(self, table: Table, columns: list[str], rows: int, **options) -> list[tuple]:
        try:
            return self._backend.sample(table, columns, rows, newest=True, **options)
        except (QueryTimeout, DatabaseError) as error:
            # The error's class only: a database error's text may quote data.
            raise _NotReadAgain(type(error).__name__) from None

    def _check_text(self, table: Table, columns: list[str], newest: bool = False) -> None:
        name = table.display_name
        if newest:
            rows = self._newest(table, columns, self._rows, cell_chars=CELL_CHARS)
        else:
            rows = self._sample(table, columns, self._rows, cell_chars=CELL_CHARS)
        shown = []  # columns whose sampled rows held text
        json_columns = {c.name for c in table.columns if is_json_type(c.type) or c.sample_as_json}
        for index, column in enumerate(columns):
            if self._stopped.is_set():
                return  # its text columns are not added to scanned, so the next start checks them again
            values = [r[index][:CELL_CHARS] for r in rows if isinstance(r[index], str) and r[index].strip()]
            if not values:
                continue
            shown.append(column)
            documents = [v for v in values if _is_document(v)]
            if column in json_columns or len(documents) == len(values):
                # Cleaned string by string, which keeps the document's keys and shape; one kind's
                # token would stand for the whole document.
                kind = FREE_TEXT if _json_holds_personal(self._detector, values) else None
            else:
                found = classify_values(self._detector, values)
                kind = (found[0] or FREE_TEXT) if found else None
                # The finder misses a name between a document's quotes and braces that cleaning
                # finds in the string alone.
                if not kind and documents and _json_holds_personal(self._detector, documents):
                    kind = FREE_TEXT
            if kind:
                with self._lock:
                    self._detected[(name, column)] = kind
                self._apply(table, column, kind)
                logger.info("detected by values: %s.%s (%s)", name, column, kind)
        if shown:
            # A column with no text in its sample shows nothing, as in an empty table or a column
            # a migration just added, so it is checked again at the next reload and start.
            with self._lock:
                self._scanned[name] = frozenset(self._scanned.get(name, frozenset()) | set(shown))
        logger.info("value scan table=%s sampled=%d", name, len(rows))

    def _check_numbers(self, table: Table, names: list[str], newest: bool = False, read: bool = False) -> None:
        name = table.display_name
        # A column another table's record number reached (_share) is judged already.
        columns = [c for c in phi.unjudged_numbers(table) if c.name in names]
        if not columns:
            return
        wanted = [c.name for c in columns]
        if newest:
            # Without capped_query: a check again repeats at every reload, and on BigQuery that
            # would run a billed query each time.
            rows = self._newest(table, wanted, phi.NUMBER_SAMPLE_ROWS)
        else:
            try:
                rows = self._sample(table, wanted, phi.NUMBER_SAMPLE_ROWS, capped_query=True)
            except DatabaseError:
                phi.withhold_unread(columns)
                logger.warning("PHI mode: %s", phi.unread_warning(name))
                raise
        records, measures = phi.judge_numbers(columns, rows)
        # A catalog read often meets a column on its first few values, such as one a migration
        # just added, so it withholds one with too few to judge; the startup scan judges
        # whatever its sample holds.
        withheld = {column.name for column in columns if column.why == phi.FEW_NUMBERS}
        few = {column.name for column in phi.withhold_few(columns, rows)} if read else set()
        records = [column for column in records if column.name not in few]
        # Once per column: a slowly filling one stays withheld for many reads.
        for column_name in sorted(few - withheld):
            logger.warning("PHI mode: %s", phi.few_warning(f"{name}.{column_name}"))
        for column in records:
            self._apply(table, column.name, phi.RECORD_NUMBER)
            logger.warning("PHI mode: %s", phi.record_number_warning(f"{name}.{column.name}"))
        for column in measures:
            logger.warning("PHI mode: %s", phi.measure_warning(f"{name}.{column.name}"))
        with self._lock:
            for column in records:
                self._detected[(name, column.name)] = phi.RECORD_NUMBER
            self._measures.update((name, column.name) for column in measures)
            # A column with no value in its sample shows nothing, as in an empty table or a column
            # a migration just added, so it is checked again at the next reload and start.
            shown = {column for index, column in enumerate(wanted) if any(row[index] is not None for row in rows)} - few
            if shown:
                self._scanned[name] = frozenset(self._scanned.get(name, frozenset()) | shown)
        logger.info("value scan table=%s number columns sampled=%d", name, len(rows))
        with self._lock:
            self._share()

    def _share(self) -> None:
        """Give every number column still to judge the stand-ins of a record number of its name.

        A record number usually sits in one table with a row per person and repeats in others,
        such as a visits table, where it falls under phi.NEAR_UNIQUE and would come back raw.
        Stand-ins of one kind join, so the tables still join on it. Only the column found by
        its values is saved as detected; the others are found again from it at each start, so
        listing it under public: serves them as stored too.

        A declared primary key of one number column already comes back as key stand-ins
        (phi.classify), so it is a source too, known before any check. A part of a key of
        several columns, such as a line number, is no record number of its own and is not.
        Hold _lock.
        """
        found: dict[str, str] = {}
        for table in self._catalog.tables:
            key = [c for c in table.columns if c.primary]
            for column in table.columns:
                judged = self._detected.get((table.display_name, column.name)) == phi.RECORD_NUMBER
                declared = key == [column] and column.kind == phi.RECORD_NUMBER
                if (judged or declared) and column.change == phi.FAKE and phi.type_class(column.type) == "number":
                    found.setdefault(ascii_lower(column.name), f"{table.display_name}.{column.name}")
        if not found:
            return
        for table in self._catalog.tables:
            # A column withheld for too few values takes them too, so a join on it still matches.
            for column in phi.unjudged_numbers(table):
                source = found.get(ascii_lower(column.name))
                if source is None:
                    continue
                name = table.display_name
                self._scanned[name] = frozenset(self._scanned.get(name, frozenset()) | {column.name})
                self._apply(table, column.name, phi.RECORD_NUMBER)
                logger.warning("PHI mode: %s", phi.shared_number_warning(f"{name}.{column.name}", source))

    def _finish(self, table: Table, failed: bool) -> None:
        # Called only after the check applied what it found, so a query let through sees it.
        name = table.display_name
        with self._lock:
            if self._queued.get(name) is table:
                del self._queued[name]
                self._fresh.pop(name, None)
                self._release(name)
                if failed:
                    self._failed.add(name)
            self._current = None
            self._checks += 1
            self._spent += time.monotonic() - self._started
            self._ended.notify_all()


class _NotReadAgain(Exception):
    """A check again could not read a table's newest rows; ``kind`` is the error's class name."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _duration(seconds: float) -> str:
    if seconds < 90:
        return _count(max(1, math.ceil(seconds)), "second")
    return _count(round(seconds / 60), "minute")

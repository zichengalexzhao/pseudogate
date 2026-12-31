"""SQLite main-file reads. Never attach files or load extensions."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from .backends import DatabaseError, HINT_SECONDS, MissingColumn, QueryTimeout, Result, _Deadline, _sample_sql
from .catalog import Catalog, Column, Table, ascii_lower
from .config import DEFAULT_QUERY_TIMEOUT
from .rewrite import digest_parameter

_LOCAL = re.compile(r"""(?:[\w!#$%&'*+/=?^_`{|}~-]+(?:\.[\w!#$%&'*+/=?^_`{|}~-]+)*|"(?:[^"\\\x00-\x1f\x7f]|\\[^\x00-\x1f\x7f])+")""")


def _domain(value):
    if not isinstance(value, str):
        return None
    local, _, domain = value.strip(" ").rpartition("@")
    if "." not in domain or not _LOCAL.fullmatch(local):
        return None
    for label in domain.split("."):
        if not 1 <= len(label) <= 63 or label.startswith("-") or label.endswith("-"):
            return None
        if not label.replace("-", "").isalnum():
            return None
    return domain.lower()


def _number(value):
    if value is None or isinstance(value, (int, float)):
        return value
    raise ValueError("Expected numeric SQLite storage")


def _digest(value):
    if value is None:
        return None
    data = value if isinstance(value, bytes) else str(value).encode()
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class SQLiteBackend:
    dialect = "sqlite"

    def __init__(self, path: str, timeout: float = DEFAULT_QUERY_TIMEOUT):
        if sqlite3.sqlite_version_info < (3, 37):
            raise sqlite3.NotSupportedError("SQLite 3.37 required")
        file = Path(path).resolve(strict=True)
        if not file.is_file():
            raise sqlite3.OperationalError("Expected a database file")
        self.timeout = timeout
        self._lock = threading.Lock()
        self._version = None
        self._tables = set()
        self._matches = ()
        self._key = None
        con = self._con = sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, isolation_level=None,
                                          check_same_thread=False, cached_statements=0, timeout=min(5, timeout))
        try:
            con.execute("PRAGMA query_only=ON")
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("PRAGMA temp_store=MEMORY")
            if con.execute("PRAGMA query_only").fetchone() != (1,) or con.execute("PRAGMA trusted_schema").fetchone() != (0,):
                raise sqlite3.OperationalError("SQLite settings unavailable")
            if hasattr(sqlite3, "SQLITE_DBCONFIG_DQS_DML"):
                con.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
            con.create_function("pseudogate_number", 1, _number)
            con.create_function("pseudogate_token", 2, self._token)
            con.create_function("pseudogate_sample", -1, lambda *items: hashlib.sha256(repr(items).encode()).digest())
            con.create_function("pseudogate_domain", 1, _domain)
            con.create_function("md5", 1, _digest)
            con.create_function("pseudogate_match", 2, lambda d, i: None if d is None else d in self._matches[i])
            con.create_function("least", 2, lambda a, b: None if a is None or b is None else min(a, b))
            con.create_function("greatest", 2, lambda a, b: None if a is None or b is None else max(a, b))
            con.create_function("lpad", 3, lambda s, n, pad: str(s).rjust(n, pad))
        except BaseException:
            con.close()
            raise

    def _token(self, kind, value):
        if value is None:
            return None
        return self._key.token(kind, value.hex() if isinstance(value, bytes) else str(value))

    def _authorize(self, action, first, second, database, origin):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and database in ("main", None) and first in self._tables:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and ascii_lower(second) not in {
            "load_extension", "readfile", "writefile", "fts3_tokenizer", "eval",
        }:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    @contextmanager
    def _read(self, *, metadata=False, timeout=None):
        con = self._con
        with self._lock:
            deadline = _Deadline(con, timeout or self.timeout)
            try:
                with deadline:
                    con.execute("BEGIN")
                    version = con.execute("PRAGMA main.schema_version").fetchone()[0]
                    if metadata:
                        self._version = version
                    else:
                        if version != self._version:
                            raise DatabaseError("SQLite schema changed. Reconnect to refresh the catalog.")
                        con.set_authorizer(self._authorize)
                    yield con
            except sqlite3.Error as error:
                if deadline.fired:
                    raise QueryTimeout(timeout or self.timeout) from None
                if metadata:
                    raise
                missing = None
                if str(error).startswith("no such column: "):
                    qualifier, _, name = str(error).removeprefix("no such column: ").rpartition(".")
                    missing = MissingColumn(name, qualifier or None)
                raise DatabaseError("SQLite could not execute this query. Check field names and SQLite syntax.",
                                    missing_column=missing) from None
            finally:
                con.set_authorizer(None)
                self._matches = ()
                self._key = None
                con.rollback()

    def check_catalog(self):
        with self._read():
            pass

    def load_catalog(self, schemas):
        tables, primary, foreign = [], {}, []
        with self._read(metadata=True) as con:
            names = sorted(name for schema, name, kind, *_ in con.execute("PRAGMA main.table_list")
                           if schema == "main" and kind in ("table", "view")
                           and not ascii_lower(name).startswith("sqlite_") and (not schemas or "main" in schemas))
            for name in names:
                rows = con.execute("SELECT name,type,pk FROM pragma_table_xinfo(?, 'main') WHERE hidden != 1 "
                                   "ORDER BY cid", (name,)).fetchall()
                columns = [Column(field, declared or "ANY", key=bool(pk), primary=bool(pk), dynamic=True)
                           for field, declared, pk in rows]
                tables.append(Table("main", name, columns))
                primary[name] = {pk - 1: field for field, _, pk in rows if pk}
                for _, seq, target, field, ref, *_ in con.execute("SELECT * FROM pragma_foreign_key_list(?, 'main')", (name,)):
                    foreign.append((name, field, target, ref, seq))
            self._tables = set(names)
        fields = {ascii_lower(t.name): (t.name, {ascii_lower(c.name): c for c in t.columns}) for t in tables}
        for name, field, target, ref, seq in foreign:
            column = fields[ascii_lower(name)][1][ascii_lower(field)]
            column.key = True
            if ascii_lower(target) in fields:
                actual, candidates = fields[ascii_lower(target)]
                key = ref if ref is not None else primary[actual].get(seq)
                if key is not None and ascii_lower(key) in candidates:
                    column.references = ("main", actual, candidates[ascii_lower(key)].name)
        return Catalog("sqlite", tables, schemas or ["main"])

    def load_keys(self, catalog):
        """Keys are loaded in the same snapshot as the columns."""

    def execute(self, query, key, max_rows):
        with self._read() as con:
            self._key = key
            self._matches = tuple(frozenset(items) for items in query.digests)
            params = {digest_parameter(i): i for i in range(len(self._matches))}
            cursor = con.execute(query.sql, params)
            rows = cursor.fetchmany(max_rows + 1)
            return Result([item[0] for item in cursor.description], rows[:max_rows], len(rows) > max_rows)

    def sample(self, table, columns, rows, *, spread=False, newest=False, cell_chars=None, capped_query=False):
        sql = _sample_sql(table, columns, rows, self.dialect, spread=spread, newest=newest, cell_chars=cell_chars)
        with self._read() as con:
            return con.execute(sql).fetchall()

    def hint_rows(self, sql, rows):
        with self._read(timeout=min(self.timeout, HINT_SECONDS)) as con:
            return con.execute(sql).fetchmany(rows)

    def end_hints(self):
        """Hint cursors are local to each read."""

    def close(self):
        with self._lock:
            self._con.close()

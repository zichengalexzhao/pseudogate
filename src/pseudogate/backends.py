"""Database connections: read the catalog and run rewritten queries read-only.

Each driver is an optional extra and is imported only when its backend is used.
"""

from __future__ import annotations

import concurrent.futures
import logging
import math
import os
import re
import threading
import time
import zlib
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field

from sqlglot import exp
from sqlglot.dialects.mysql import MySQL
from sqlglot.tokens import TokenType

from .catalog import LOAD_TIME_COLUMNS, Catalog, Column, Table
from .config import DEFAULT_QUERY_TIMEOUT
from .credentials import MYSQL_PWD_ENV, parse_mysql_url
from .diagnostics import ValidationError
from .detect import is_json_type
from .extras import MissingExtra
from .labels import GENERIC_KIND
from .pg_grouping import confirm_group_key, group_additions, with_group_additions
from .refusal import Refused
from .rewrite import Rewritten, digest_parameter
from .temporal import TemporalInfinity
from .tokens import BIGQUERY_PARAM_NAMES, MYSQL_PARAM_NAMES, TokenKey

logger = logging.getLogger("pseudogate")

# Postgres's SQLSTATE for a statement stopped by statement_timeout, which the Postgres
# endpoint also answers for a query stopped at query_timeout on DuckDB or BigQuery.
QUERY_CANCELED = "57014"
_POSTGRES_REJECTED_STARTUP_OPTION = re.compile(r"\bFATAL:[ \t]+unsupported startup parameter(?: in options)?:")


@dataclass(frozen=True)
class MissingColumn:
    """A column a query names that the database found in no table it could see there."""

    name: str  # as the database reports it
    qualifier: str | None = None  # the table name or alias written before it, as c in c.emial
    matches: tuple[str, ...] = ()  # the database's own close matches, as it wrote them


class UnsafeRoleError(RuntimeError):
    """A first-party refusal with structured role and privilege information."""

    def __init__(self, product: str, login: str, reason: str, *, role: str | None = None, privilege: str | None = None):
        self.product, self.login, self.reason = product, login, reason
        self.role, self.privilege = role, privilege
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        if self.product == "Postgres":
            why = {"superuser": "it is a superuser", "superuser-member": f"it is a member of the superuser role {self.role}",
                   "member": f"it is a member of {self.role}"}[self.reason]
            return (
                f"refusing to connect to Postgres as {self.login}: {why}, so it can read files or run programs "
                "on the database server. Connect as a role that can only SELECT the tables you serve."
            )
        held = "every privilege" if self.privilege == "ALL" else f"the {self.privilege} privilege"
        why = "it is root" if self.reason == "root" else f"it holds {held}"
        if self.role:
            why += f" through the role {self.role}"
        return (
            f"refusing to connect to {self.product} as {self.login}: {why}, so it can read or write files on the "
            "database server or change its settings. Connect as a user that can only SELECT the tables you serve."
        )


class DatabaseError(Exception):
    """A failed database operation, with a message from the database or pseudogate.

    ``type_error`` is True when the database could not apply a function, operator,
    comparison or cast to a value of the type it was given, such as year() on text.
    ``missing_column`` is set when the database reported a column that does not exist.
    """

    def __init__(
        self,
        message: str,
        sqlstate: str | None = None,
        *,
        type_error: bool = False,
        missing_column: MissingColumn | None = None,
        editor_code: str | None = None,
    ):
        super().__init__(message)
        self.sqlstate = sqlstate  # Postgres's error code, or a QueryTimeout's; the Postgres endpoint passes it on
        self.type_error = type_error
        self.missing_column = missing_column
        self.editor_code = editor_code


class RewordedDatabaseError(DatabaseError):
    """Fixed wording from pseudogate that contains no part of the database's message text."""


class PostgresLimitsError(DatabaseError):
    """Startup refused rather than drop caller options or serve with unverified limits."""


class QueryTimeout(DatabaseError):
    """The query ran past query_timeout and was stopped; the message is worded for the agent."""

    def __init__(self, seconds: float, *, editor_code: str | None = "timeout"):
        super().__init__(
            f"The query ran longer than {seconds:g} s and was stopped. "
            "Add filters, aggregate first or use a smaller LIMIT.",
            QUERY_CANCELED,
            editor_code=editor_code,
        )
        self.seconds = seconds


def _milliseconds(seconds: float) -> int:
    # Postgres, BigQuery and MySQL take whole milliseconds. Postgres, MySQL and MariaDB read 0
    # as no limit, and MariaDB keeps whole microseconds, so a shorter limit would become none.
    return max(1, math.ceil(seconds * 1000))


# DuckDB raises BinderException for unknown columns too, so its type errors are told apart
# by their wording.
DUCKDB_TYPE_ERRORS = (
    "No function matches the given name and argument types",
    "Could not choose a best candidate function",
    "Cannot compare values of type",
    "Cannot mix values of type",
)
# SQLSTATEs for a function or operator with no match for its argument types (42883), a
# type mismatch (42804), a cast that cannot be made (42846, 22018), and text that is not a
# valid date, time or number (22007, 22008, 22P02).
POSTGRES_TYPE_ERRORS = frozenset({"42883", "42804", "42846", "22018", "22007", "22008", "22P02"})
# Each database's words for a column no table in scope has. DuckDB names a qualified one's
# table "Values list" when that table is a subquery, as every token subquery is.
DUCKDB_MISSING_COLUMN = (
    re.compile(r'Referenced column "(?P<name>[^"]+)" not found in FROM clause!'),
    re.compile(r'(?:Table|Values list) "(?P<qualifier>[^"]+)" does not have a column named "(?P<name>[^"]+)"'),
)
DUCKDB_CANDIDATES = re.compile(r"^Candidate bindings:(?P<names>.*)$", re.MULTILINE)
POSTGRES_UNDEFINED_COLUMN = "42703"
POSTGRES_MISSING_COLUMN = (
    re.compile(r'^column "(?P<name>[^"]+)" does not exist$'),
    # Postgres writes a qualified name unquoted: column c.emial does not exist.
    re.compile(r"^column (?P<qualifier>.+)\.(?P<name>[^.]+) does not exist$"),
)
POSTGRES_HINTED = re.compile(r'the column "(?P<name>[^"]+)"')
BIGQUERY_MISSING_COLUMN = (
    re.compile(r"Unrecognized name: (?P<name>[^;\s]+)(?:; Did you mean (?P<match>[^?\s]+)\?)?"),
    re.compile(r"Name (?P<name>\S+) not found inside (?P<qualifier>\S+)"),
)
# An integer type as each database's catalog names it, such as integer, BIGINT, int unsigned or
# UBIGINT: a sequence, identity or AUTO_INCREMENT key of one grows with each insert.
INTEGER_TYPE = re.compile(r"^U?(TINY|SMALL|MEDIUM|BIG|HUGE)?INT(EGER|[0-9]+)?( UNSIGNED)?(\([0-9]+\))?$", re.IGNORECASE)
# A Postgres spread sample reads this many pages per row asked: 100 pages, 800 kB, for 20
# rows. Each page holds at least one row unless its rows were deleted, so it finds enough.
SAMPLE_PAGES_PER_ROW = 5
BIGQUERY_TYPE_ERRORS = (
    "No matching signature for",
    "Invalid date",
    "Invalid datetime",
    "Invalid timestamp",
    "Bad int64 value",
    "Bad double value",
    "Bad numeric value",
    "Bad bool value",
)
# A BigQuery cancel request, sent once the agent has its answer, waits this many seconds for a
# reply and is not retried after this many, so it ends within about twice this.
CANCEL_SECONDS = 30.0

# A schema hint query (hints.py) on DuckDB, Postgres, MySQL or MariaDB is stopped after this many
# seconds, or at query_timeout when that is shorter, so one large column cannot keep the database
# busy; that column gets no hint.
HINT_SECONDS = 5
# A schema hint query on BigQuery runs only when its dry run reads less than this, and no more
# than max_bytes. A BigQuery job can take seconds just to start, so its time limit is longer,
# again never past query_timeout.
HINT_BYTES = 100_000_000
BIGQUERY_HINT_SECONDS = 30
# BigQuery describes one table per API call, so the catalog read takes this many calls at once:
# on a project with hundreds of tables, one after another would take tens of seconds, and a
# reload a query starts runs inside the agent's tool call. Kept under the 10 connections the
# client's HTTP session keeps open per host, so no call opens and drops one of its own.
BIGQUERY_TABLE_READS = 8


@dataclass
class Result:
    columns: list[str]
    rows: list[tuple]
    truncated: bool
    bytes_scanned: int | None = None
    # Each column's type as the database names it (a DuckDB type name, a Postgres type OID
    # or a BigQuery type); the Postgres endpoint describes columns with it.
    types: list | None = None
    # Output positions PHI mode's cleaner rewrote, None for every position. It writes bytes,
    # JSON, arrays and structs there as JSON text, so ``types`` no longer says what they hold.
    cleaned: frozenset[int] | None = frozenset()
    # The columns whose cleaned text keyword searches matched to choose the rows; a reply says so.
    searched: tuple[str, ...] = ()
    # Rows the gateway left out for holding fewer people than a marked table's minimum (groups.py).
    hidden_groups: int = 0


def _missing_driver(extra: str, database: str) -> MissingExtra:
    return MissingExtra(extra, f"connecting to {database} needs the {extra} extra")


def _group_tables(rows, database: str = "") -> list[Table]:
    tables: dict[tuple[str, str], Table] = {}
    for schema, name, column, data_type in rows:
        table = tables.setdefault((schema, name), Table(schema=schema, name=name, columns=[], database=database))
        table.columns.append(Column(name=column, type=str(data_type)))
    return list(tables.values())


def _set_comments(tables: list[Table], table_comments, column_comments) -> None:
    """Set descriptions from the database's own comments: (schema, table, comment) and
    (schema, table, column, comment) rows. An empty comment leaves the description empty, so a
    dbt description can still fill it."""
    by_name = {(t.schema, t.name): t for t in tables}
    columns = {(t.schema, t.name, c.name): c for t in tables for c in t.columns}
    for schema, table, comment in table_comments:
        if comment and (schema, table) in by_name:
            by_name[(schema, table)].description = comment
    for schema, table, column, comment in column_comments:
        if comment and (schema, table, column) in columns:
            columns[(schema, table, column)].description = comment


def _mark_keys(catalog: Catalog, keys) -> None:
    """Mark primary and foreign key columns from (schema, table, column, schema, table, column) rows.

    The last three are the column a foreign key points to, or None for a primary key.
    A primary-key row sets primary; a foreign-key row sets references. A column in both keeps both.
    """
    columns = {(t.schema, t.name, c.name): c for t in catalog.tables for c in t.columns}
    for schema, table, column, ref_schema, ref_table, ref_column in keys:
        found = columns.get((schema, table, column))
        if found is None:
            continue
        found.key = True
        if ref_table and ref_column:
            found.references = (ref_schema or schema, ref_table, ref_column)
        else:
            found.primary = True


def _row_key(table: Table) -> str | None:
    """The column of a table's one-column integer primary key, whose index gives its newest rows."""
    keys = [c for c in table.columns if c.primary]
    # Which column leads a key of several is not recorded, and ordering by one that does not
    # lead its index sorts every row. A key of another type, such as a random UUID, does not
    # grow with each insert, so the end of its index holds the same rows at every read.
    if len(keys) == 1 and INTEGER_TYPE.match(keys[0].type.strip()):
        return keys[0].name
    return None


def _sample_sql(
    table: Table,
    columns: list[str],
    rows: int,
    dialect: str,
    *,
    spread: bool = False,
    newest: bool = False,
    cell_chars: int | None = None,
    percent: float | None = None,
) -> str:
    """The first ``rows`` rows, with ``spread`` rows picked across the whole table, or with
    ``newest`` the last rows by a one-column integer primary key, the first ones in a table
    without one.

    ``cell_chars`` cuts each cell in the database, so a huge text cell never reaches memory.
    On Postgres, ``percent`` picks the rows from that share of the table's pages
    (TABLESAMPLE SYSTEM) rather than from all of them.
    """
    # A JSON column is read as its text: Postgres has no substring of json, and its driver would
    # hand back a parsed object, not the text the value scan classifies.
    json_columns = {c.name for c in table.columns if is_json_type(c.type) or c.sample_as_json}
    structured = {c.name for c in table.columns if c.sample_as_json}
    cells = []
    for name in columns:
        cell = exp.column(name, quoted=True)
        if name in structured:
            cell = exp.Anonymous(this="to_json", expressions=[cell])
        if name in json_columns:
            cell = exp.cast(cell, exp.DataType.build("text"))
        cells.append(cell)
    if cell_chars:
        def clipped(c):
            piece = exp.Substring(this=c.copy(), start=exp.Literal.number(1), length=exp.Literal.number(cell_chars))
            if dialect != "sqlite":
                return piece
            # SQLite substr(number, ...) produces text. Preserve the original
            # storage class so the value scanner cannot mistake numbers for identifiers.
            storage = exp.Anonymous(this="typeof", expressions=[c.copy()])
            text = exp.In(this=storage, expressions=[exp.Literal.string(t) for t in ("text", "blob")])
            return exp.Case().when(text, piece).else_(c)

        cells = [clipped(c) for c in cells]
    seed = zlib.crc32(f"{table.schema}\0{table.name}".encode()) if spread and not newest else None
    query = exp.select(*cells)
    ref = exp.Table(this=exp.to_identifier(table.name, quoted=True), db=exp.to_identifier(table.schema, quoted=True))
    if percent is not None:
        ref.set("sample", exp.TableSample(
            method=exp.var("SYSTEM"), percent=exp.Literal.number(repr(percent)),
            seed=exp.Literal.number(seed) if seed is not None else None,
        ))
    query = query.from_(ref)
    key = _row_key(table)
    if newest and key:
        # Read from the end of the primary key's index, however large the table is. A key holds
        # no NULL, but each database reads its index backwards only in its own order for NULLs:
        # sqlglot writes NULLS LAST for Postgres, whose DESC puts them first, unless told the
        # order is NULLS FIRST, and Postgres then sorts every row instead.
        ordered = exp.Ordered(this=exp.column(key, quoted=True), desc=True, nulls_first=dialect == "postgres")
        return query.order_by(ordered).limit(rows).sql(dialect=dialect)
    if seed is not None:
        return _spread_sample_sql(query, rows, dialect, seed)
    if spread:
        return query.order_by(exp.Rand()).limit(rows).sql(dialect=dialect)
    return query.limit(rows).sql(dialect=dialect)


def _spread_sample_sql(query: exp.Select, rows: int, dialect: str, seed: int) -> str:
    # A seeded RNG still assigns different draws when a plan reads rows in a different order.
    # Number only identical sampled tuples together, so each copy gets its own chance without
    # needing a row ID (which a view may not have) or reading any extra columns.
    names = [f"cell_{i}" for i in range(len(query.expressions))]
    query.set("expressions", [exp.alias_(cell, name) for cell, name in zip(query.expressions, names)])
    cells = ", ".join(names)
    if dialect == "sqlite":
        key = f"pseudogate_sample({cells})"
        priority = f"pseudogate_sample(sample_key, occurrence, {seed})"
    elif dialect == "postgres":
        key = f'CAST(ROW({cells}) AS TEXT) COLLATE "C"'
        priority = f"pg_catalog.hashtextextended(sample_key || ':' || occurrence, {seed})"
    elif dialect == "mysql":
        # A fixed-width key avoids collation or long-sort-key limits on the sampled cells.
        key = f"SHA2(JSON_ARRAY({cells}), 256)"
        priority = f"SHA2(CONCAT(sample_key, ':', occurrence, ':{seed}'), 256)"
    else:
        key = f"CAST(to_json(ROW({cells})) AS VARCHAR)"
        priority = f"hash(sample_key, occurrence, {seed})"
    return f"""SELECT {cells} FROM (
    SELECT {cells}, sample_key, ROW_NUMBER() OVER (PARTITION BY sample_key) AS occurrence
    FROM (SELECT {cells}, {key} AS sample_key FROM ({query.sql(dialect=dialect)}) AS sample_cells) AS sample_keys
) AS sample_rows ORDER BY {priority}, sample_key, occurrence LIMIT {int(rows)}"""


class _Deadline:
    """Interrupts a DuckDB connection's query once ``seconds`` pass; ``fired`` says it did.

    Enter and leave it while holding the connection's lock. The guard makes the stop and the
    end of the query exclusive: a timer that fires just as the query ends interrupts nothing
    once the query has left, so it cannot stop the next query on the connection.
    """

    def __init__(self, con, seconds: float):
        self._con = con
        self._guard = threading.Lock()
        self._running = False
        self.fired = False
        self._timer = threading.Timer(seconds, self._stop)
        self._timer.daemon = True

    def __enter__(self) -> _Deadline:
        self._running = True
        self._timer.start()
        return self

    def __exit__(self, *exc) -> None:
        with self._guard:
            self._running = False
        self._timer.cancel()
        # The timer refers back to this object through _stop, a cycle only the garbage collector
        # frees, and its thread lives on briefly after cancel(). Both would keep the connection
        # open after its backend is dropped, so the file could not be opened again at once.
        self._timer.join()
        self._timer = None

    def _stop(self) -> None:
        with self._guard:
            if self._running:
                self.fired = True
                self._con.interrupt()


def _open_duckdb(path: str):
    import duckdb

    # External access off: no file, URL or extension reads even if a path slips through.
    return duckdb.connect(path, read_only=True, config={"enable_external_access": False, "lock_configuration": True})


class DuckDBBackend:
    dialect = "duckdb"

    def __init__(self, path: str, timeout: float = DEFAULT_QUERY_TIMEOUT):
        import duckdb

        self._duckdb = duckdb
        self.timeout = timeout
        self._con = self._connect(path)
        self._lock = threading.Lock()
        self._hint_lock = threading.Lock()  # held by a hint query; close() waits for it

    def _connect(self, path: str):
        return _open_duckdb(path)

    def load_catalog(self, schemas: list[str]) -> Catalog:
        with self._lock:
            database, current_schema = self._con.execute(
                "SELECT current_database(), current_schema()"
            ).fetchone()
            wanted = schemas or [current_schema]
            rows = self._con.execute(
                """
                SELECT table_schema, table_name, column_name, data_type
                FROM information_schema.columns
                WHERE table_catalog = current_database() AND table_schema IN (SELECT unnest($1))
                ORDER BY table_schema, table_name, ordinal_position
                """,
                [wanted],
            ).fetchall()
            table_comments = self._con.execute(
                """
                SELECT schema_name, table_name, comment FROM duckdb_tables()
                WHERE database_name = current_database() AND comment IS NOT NULL
                UNION ALL
                SELECT schema_name, view_name, comment FROM duckdb_views()
                WHERE database_name = current_database() AND NOT internal AND comment IS NOT NULL
                """
            ).fetchall()
            column_comments = self._con.execute(
                """
                SELECT schema_name, table_name, column_name, comment FROM duckdb_columns()
                WHERE database_name = current_database() AND NOT internal AND comment IS NOT NULL
                """
            ).fetchall()
        tables = _group_tables(rows)
        _set_comments(tables, table_comments, column_comments)
        return Catalog("duckdb", tables, search_schemas=wanted, database=database)

    def load_keys(self, catalog: Catalog) -> None:
        """Mark primary and foreign keys; PHI mode treats them as identifiers."""
        with self._lock:
            rows = self._con.execute(
                """
                SELECT schema_name, table_name, constraint_column_names, referenced_table, referenced_column_names
                FROM duckdb_constraints()
                WHERE database_name = current_database() AND constraint_type IN ('PRIMARY KEY', 'FOREIGN KEY')
                """
            ).fetchall()
        keys = []
        for schema, table, columns, ref_table, ref_columns in rows:
            ref_columns = list(ref_columns or [])
            for i, column in enumerate(columns):
                # DuckDB refuses foreign keys across schemas, so the target shares the schema.
                ref = ref_columns[i] if i < len(ref_columns) else None
                keys.append((schema, table, column, schema, ref_table, ref))
        _mark_keys(catalog, keys)

    def _query_scope(self, deadline: _Deadline) -> AbstractContextManager[_Deadline]:
        return deadline

    @staticmethod
    def _fetch_result(connection, sql: str, params, max_rows: int) -> Result:
        # DuckDB converts +/- infinity to Python's finite endpoints on fetch.
        # Attach flags by position to the same result before conversion. This keeps
        # duplicate aliases, ordering and bound values out of the generated syntax.
        relation = connection.sql(sql, params=params)
        columns = relation.columns
        types = [str(t) for t in relation.types]
        indices = [i for i, t in enumerate(types) if t in ("DATE", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE")]
        if indices:
            flags = [f"CASE WHEN isinf(#{i+1}) THEN CAST(#{i+1} AS VARCHAR) END" for i in indices]
            relation = relation.project("*, " + ", ".join(flags))
        # Bound the fetch even for queries supplied directly to the backend.
        rows = relation.limit(max_rows + 1).fetchall()
        if indices:
            width = len(columns)
            for n, row in enumerate(rows):
                cells = list(row[:width])
                for i, marker in zip(indices, row[width:], strict=True):
                    if marker is not None:
                        cells[i] = TemporalInfinity(marker)
                rows[n] = tuple(cells)
        return Result(columns, rows[:max_rows], truncated=len(rows) > max_rows, types=types)

    def execute(self, query: Rewritten, key: TokenKey, max_rows: int) -> Result:
        params = query.params(key)
        deadline = _Deadline(self._con, self.timeout)
        with self._lock:
            try:
                with self._query_scope(deadline):
                    result = self._fetch_result(self._con, query.sql, params, max_rows)
                    # Only undo driver suffixes when the select list maps one-to-one.
                    # A real alias like x_1 must survive alongside two columns named x.
                    if len(query.output_names) == len(result.columns):
                        for i, name in enumerate(query.output_names):
                            label = result.columns[i]
                            if name and label.startswith(name + "_") and label[len(name) + 1:].isdigit():
                                result.columns[i] = name
                    return result
            except self._duckdb.Error as error:
                if deadline.fired:
                    raise QueryTimeout(self.timeout) from None
                raise self._database_error(error, query=True) from None

    def _database_error(self, error, *, query: bool = False) -> DatabaseError:
        return DatabaseError(
            str(error),
            type_error=query and self._type_error(error),
            missing_column=self._missing_column(error) if query else None,
        )

    def _missing_column(self, error) -> MissingColumn | None:
        if not isinstance(error, self._duckdb.BinderException):
            return None
        message = str(error)
        for pattern in DUCKDB_MISSING_COLUMN:
            found = pattern.search(message)
            if found:
                candidates = DUCKDB_CANDIDATES.search(message)
                matches = re.findall(r'"([^"]+)"', candidates.group("names")) if candidates else []
                return MissingColumn(found.group("name"), found.groupdict().get("qualifier"), tuple(matches))
        return None

    def _type_error(self, error) -> bool:
        if isinstance(error, self._duckdb.ConversionException):
            return True
        return isinstance(error, self._duckdb.BinderException) and any(
            wording in str(error) for wording in DUCKDB_TYPE_ERRORS
        )

    def sample(
        self,
        table: Table,
        columns: list[str],
        rows: int,
        *,
        spread: bool = False,
        newest: bool = False,
        cell_chars: int | None = None,
        capped_query: bool = False,
    ) -> list[tuple]:
        """Rows of the given columns, raw: the first ones, with ``spread`` ones from across the
        table, or with ``newest`` the last ones by primary key.

        ``capped_query`` matters only on BigQuery: DuckDB reads a view's rows as a table's.
        """
        sql = _sample_sql(table, columns, rows, self.dialect, spread=spread, newest=newest, cell_chars=cell_chars)
        deadline = _Deadline(self._con, self.timeout)
        with self._lock:
            try:
                with self._query_scope(deadline):
                    return self._con.execute(sql).fetchall()
            except self._duckdb.Error as error:
                if deadline.fired:
                    raise QueryTimeout(self.timeout) from None
                raise self._database_error(error) from None

    def hint_rows(self, sql: str, rows: int) -> list[tuple]:
        """Up to ``rows`` rows of a schema hint query, stopped after HINT_SECONDS or query_timeout.

        It runs on a cursor of its own, a separate DuckDB connection, without the lock agent
        queries take, so an agent's query never waits behind it. _hint_lock is that cursor's lock.
        """
        with self._hint_lock:
            cursor = self._con.cursor()
            try:
                with _Deadline(cursor, min(HINT_SECONDS, self.timeout)):
                    return self._fetch_result(cursor, sql, None, rows).rows
            except self._duckdb.Error as error:
                raise self._database_error(error) from None
            finally:
                # Closed only once the deadline is left, so its interrupt never reaches a closed cursor.
                cursor.close()

    def end_hints(self) -> None:
        """Nothing to release: each hint query's cursor is closed when it ends."""

    def close(self) -> None:
        # DuckDB refuses to close a connection while one of its cursors runs a query, so this
        # waits for a running hint query, which ends at its time limit.
        with self._hint_lock:
            self._con.close()


class PostgresBackend:
    dialect = "postgres"

    def __init__(self, dsn: str, timeout: float = DEFAULT_QUERY_TIMEOUT, password: str | None = None, *,
                 reconnect: bool = True, agent_role: str | None = None):
        """``password``, when given, is passed to libpq at each connect, in place of the address's
        or PGPASSWORD's, and never set in os.environ, where programs this process starts would read it."""
        try:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict, make_conninfo
        except ImportError:
            raise _missing_driver("postgres", "Postgres") from None
        self._psycopg = psycopg
        self.timeout = timeout
        custom_options = conninfo_to_dict(dsn).get("options") or ""
        self._has_custom_options = bool(custom_options.strip())
        self._retry_conninfo = make_conninfo(dsn, options=custom_options)
        # DateStyle fixes the text form a date is hashed from, so a date gets the same
        # token here as on DuckDB and BigQuery whatever the server's default.
        # jit is off because Postgres does not act on statement_timeout while it loads LLVM and
        # compiles a costly query: on a CI runner whose disk had not read LLVM yet, a join sent
        # with a 1 s limit was stopped only after 5.4 s, holding the connection all that time.
        options = (
            f"{custom_options} -c default_transaction_read_only=on -c statement_timeout={_milliseconds(timeout)}"
            " -c DateStyle=ISO -c jit=off"
        )
        self._conninfo = make_conninfo(dsn, options=options.strip())
        self._password = password
        self._reconnect = reconnect
        self._agent_role = agent_role
        self._conn, self.pooler = self._connect()
        self._lock = threading.Lock()
        self._hint_conn = None  # opened for schema hints and closed once they are read
        self._hint_lock = threading.Lock()

    def _connect(self):
        extra = {} if self._password is None else {"password": self._password}
        retried = False
        try:
            conn = self._psycopg.connect(self._conninfo, autocommit=False, **extra)
        except self._psycopg.OperationalError as error:
            if not _POSTGRES_REJECTED_STARTUP_OPTION.search(str(error)):
                raise
            try:
                conn = self._psycopg.connect(self._retry_conninfo, autocommit=False, **extra)
            except self._psycopg.OperationalError as retry_error:
                if self._has_custom_options and _POSTGRES_REJECTED_STARTUP_OPTION.search(str(retry_error)):
                    raise PostgresLimitsError(
                        "Postgres pooler refused startup options from the connection address. "
                        "Use a direct Postgres address or configure the pooler to support those options."
                    ) from None
                raise
            retried = True
        try:
            pooled = retried or conn.info.parameter_status("pgbouncer.version") is not None
            if pooled:
                conn.prepare_threshold = None
            conn.read_only = True
            with self._transaction_cursor(conn, self.timeout) as cursor:
                self._verify_limits(cursor)
            conn.rollback()
        except BaseException as error:
            conn.close()
            if isinstance(error, self._psycopg.Error) and "transaction blocks not allowed in statement pooling mode" in str(error):
                raise PostgresLimitsError(
                    "Postgres pooler does not allow transactions in statement mode. Set pool_mode = transaction."
                ) from None
            raise
        return conn, pooled

    def _verify_limits(self, cursor) -> None:
        read_only, timeout_ms = cursor.execute(
            "SELECT pg_catalog.current_setting('transaction_read_only'), setting::integer "
            "FROM pg_catalog.pg_settings WHERE name = 'statement_timeout'"
        ).fetchone()
        if read_only != "on":
            setting = "transaction_read_only"
        elif timeout_ms != _milliseconds(self.timeout):
            setting = "statement_timeout"
        else:
            return
        raise PostgresLimitsError(
            f"Postgres did not keep {setting}. If you use a pooler, check that pool_mode = transaction "
            "keeps BEGIN READ ONLY and transaction-local settings on the same server."
        )

    def _transaction_cursor(self, conn, seconds: float, *, raw: bool = False):
        # The owner selects the effective role. Never accept a role from a tool call.
        # This is the first statement after BEGIN READ ONLY, also on hint connections,
        # after a rollback, on a replacement connection and on transaction poolers.
        if self._agent_role is not None:
            try:
                sql = self._psycopg.sql
                with conn.cursor() as cursor:
                    cursor.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self._agent_role)), prepare=False)
            except self._psycopg.Error:
                raise PostgresLimitsError("Postgres could not assume postgres_agent_role.") from None
        # Psycopg starts BEGIN READ ONLY before the first statement. Transaction pooling can
        # assign a different server next time, so no limit can depend on the last transaction.
        conn.execute(
            "SELECT pg_catalog.set_config('statement_timeout', %s, true), "
            "pg_catalog.set_config('jit', 'off', true), pg_catalog.set_config('DateStyle', 'ISO', true)",
            [str(_milliseconds(seconds))],
            prepare=False,
        )
        if self._agent_role is not None:
            self._verify_agent_role(conn, seconds)
        return self._psycopg.RawCursor(conn) if raw else conn.cursor()

    def _verify_agent_role(self, conn, seconds: float) -> None:
        # SET LOCAL expires at rollback. Recheck before any catalog or data access.
        # An administrator may change membership while the session is open.
        with conn.execute(
            """
            SELECT current_user, pg_catalog.current_setting('transaction_read_only'),
                   (SELECT setting::integer FROM pg_catalog.pg_settings WHERE name = 'statement_timeout'),
                   EXISTS (
                       SELECT 1 FROM pg_catalog.pg_roles r
                       WHERE pg_catalog.pg_has_role(current_user, r.oid, 'MEMBER')
                         AND (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolreplication
                              OR r.rolname IN ('pg_execute_server_program', 'pg_read_server_files',
                                               'pg_write_server_files', 'pg_read_all_data', 'pg_write_all_data'))
                   )
            """, prepare=False,
        ) as cursor:
            if cursor.fetchone() != (self._agent_role, "on", _milliseconds(seconds), False):
                raise PostgresLimitsError("Postgres could not verify the restricted agent role and read-only limits.")

    def _open(self):
        """Reuse the connection or, only for callers that allow it, reconnect after loss.

        Legacy serving can reconnect on the next request after a disconnect. A trusted Phase 1
        handle instead stays unavailable until its caller explicitly opens a new session.
        """
        if self._conn.closed:
            if not self._reconnect:
                raise DatabaseError("The configured Postgres connection ended.", editor_code="source_unavailable")
            self._conn, self.pooler = self._connect()
        return self._conn

    @property
    def connection_closed(self) -> bool:
        return self._conn.closed

    def check_connection(self) -> None:
        """Check the lease even before serving cached metadata from a closed server connection."""
        with self._lock:
            try:
                try:
                    with self._transaction_cursor(self._open(), self.timeout) as cursor:
                        cursor.execute("SELECT 1")
                finally:
                    self._end_transaction()
            except self._psycopg.Error as error:
                raise DatabaseError(
                    "Postgres did not answer the connection check.", editor_code=self._editor_error_code(error),
                ) from None

    def refuse_powerful_role(self) -> None:
        """Stop when the effective role can access server files or run programs.

        A superuser can, and so can members of a superuser role or of the predefined roles that
        grant those powers. The query checks refuse every such call, but a role without them
        keeps a future gap in those checks from reaching the server's files.
        """
        with self._lock:
            try:
                with self._transaction_cursor(self._open(), self.timeout) as cursor:
                    cursor.execute(
                        """
                        SELECT current_user, r.rolname, r.rolsuper
                        FROM pg_roles r
                        WHERE pg_has_role(current_user, r.oid, 'MEMBER')
                          AND (r.rolsuper OR r.rolname IN (
                              'pg_execute_server_program', 'pg_read_server_files', 'pg_write_server_files'))
                        ORDER BY r.rolname = current_user DESC, r.rolsuper DESC, r.rolname
                        """
                    )
                    found = cursor.fetchall()
            finally:
                self._end_transaction()
        if found:
            login, role, superuser = found[0]
            reason = "superuser" if superuser and role == login else "superuser-member" if superuser else "member"
            raise UnsafeRoleError("Postgres", login, reason, role=role)

    def load_catalog(self, schemas: list[str]) -> Catalog:
        with self._lock:
            try:
                with self._transaction_cursor(self._open(), self.timeout) as cursor:
                    cursor.execute("SELECT current_database(), current_schemas(false)")
                    database, search_path = cursor.fetchone()
                    wanted = schemas or list(search_path)
                    cursor.execute(
                        """
                        SELECT table_schema, table_name, column_name, data_type
                        FROM information_schema.columns
                        WHERE table_schema = ANY(%s)
                        ORDER BY table_schema, table_name, ordinal_position
                        """,
                        [wanted],
                    )
                    rows = cursor.fetchall()
                    # pg_class and pg_description, not information_schema, which has no comments.
                    cursor.execute(
                        """
                        SELECT n.nspname, c.relname, obj_description(c.oid, 'pg_class')
                        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
                        """,
                        [wanted],
                    )
                    table_comments = cursor.fetchall()
                    cursor.execute(
                        """
                        SELECT n.nspname, c.relname, a.attname, col_description(c.oid, a.attnum)
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                        WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
                        """,
                        [wanted],
                    )
                    column_comments = cursor.fetchall()
            finally:
                self._end_transaction()
        tables = _group_tables(rows)
        _set_comments(tables, table_comments, column_comments)
        return Catalog("postgres", tables, search_schemas=wanted, database=database)

    def load_keys(self, catalog: Catalog) -> None:
        """Mark primary and foreign keys; PHI mode treats them as identifiers."""
        # pg_constraint, not information_schema: the latter hides constraints from a role
        # that can only SELECT the table.
        schemas = sorted({t.schema for t in catalog.tables})
        with self._lock:
            try:
                with self._transaction_cursor(self._open(), self.timeout) as cursor:
                    cursor.execute(
                        """
                        SELECT n.nspname, c.relname, a.attname, rn.nspname, rc.relname, ra.attname
                        FROM pg_constraint k
                        JOIN pg_class c ON c.oid = k.conrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        CROSS JOIN LATERAL unnest(k.conkey) WITH ORDINALITY AS u(attnum, i)
                        JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.attnum
                        LEFT JOIN pg_class rc ON rc.oid = k.confrelid
                        LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
                        LEFT JOIN pg_attribute ra ON ra.attrelid = k.confrelid AND ra.attnum = k.confkey[u.i]
                        WHERE k.contype IN ('p', 'f') AND n.nspname = ANY(%s)
                        """,
                        [schemas],
                    )
                    rows = cursor.fetchall()
            finally:
                self._end_transaction()
        _mark_keys(catalog, rows)

    def execute(self, query: Rewritten, key: TokenKey, max_rows: int) -> Result:
        params = query.params(key)
        with self._lock:
            started = time.monotonic()
            try:
                conn = self._open()
                # RawCursor sends the SQL with $1 placeholders as is and the pads, and a keyword
                # search's digests, as bind parameters, so the SQL text never carries them.
                with self._transaction_cursor(conn, self.timeout, raw=True) as cursor:
                    sql = query.sql
                    probed = False

                    def confirm(table: Table, keys: list[str], dependent: str) -> str | None:
                        nonlocal probed
                        probed = True
                        errors = self._psycopg.errors
                        try:
                            # A proof error must not abort the original query's transaction.
                            with conn.transaction():
                                self._set_query_budget(conn, started)
                                return confirm_group_key(cursor, table, keys, dependent)
                        except (errors.GroupingError, errors.UndefinedTable, errors.UndefinedColumn,
                                errors.InsufficientPrivilege):
                            return None

                    additions = group_additions(sql, query.tables, confirm)
                    if additions:
                        sql = with_group_additions(sql, additions)
                        logged = query.log_sql or query.sql
                        query.log_sql = sql if logged == query.sql else with_group_additions(logged, additions)
                    if probed:
                        self._set_query_budget(conn, started)
                    cursor.execute(sql, params)
                    columns = [d.name for d in cursor.description]
                    types = [d.type_code for d in cursor.description]
                    if query.json_key_columns:
                        from psycopg.adapt import Transformer
                        from psycopg.pq import Format

                        # Keep the exact digits only at protected positions, not in every JSON loader (including arrays).
                        reader = Transformer(cursor)
                        reader.set_pgresult(cursor.pgresult, set_loaders=False)
                        text = cursor.adapters.types["text"].oid
                        reader.set_loader_types([text if i in query.json_key_columns else t for i, t in enumerate(types)], Format.TEXT)
                        rows = reader.load_rows(0, min(max_rows + 1, cursor.pgresult.ntuples), tuple)
                    else:
                        rows = cursor.fetchmany(max_rows + 1)
            except self._psycopg.Error as error:
                code = self._editor_error_code(error)
                if self._timed_out(error, started):
                    raise QueryTimeout(self.timeout, editor_code=code) from None
                raise DatabaseError(
                    str(error).strip(),
                    error.sqlstate,
                    type_error=error.sqlstate in POSTGRES_TYPE_ERRORS,
                    missing_column=_postgres_missing_column(error),
                    editor_code=code,
                ) from None
            finally:
                self._end_transaction()
        return Result(columns, rows[:max_rows], truncated=len(rows) > max_rows, types=types)

    def _editor_error_code(self, error) -> str | None:
        state = error.sqlstate or ""
        if state == QUERY_CANCELED:
            # 57014 also covers timeouts, and a stored routine can raise it. Require PostgreSQL's
            # own interrupt site and a known diagnostic; localized or unfamiliar diagnostics stay unknown.
            if error.diag.source_function == "ProcessInterrupts":
                return {
                    "canceling statement due to statement timeout": "timeout",
                    "canceling statement due to user request": "cancelled",
                }.get(error.diag.message_primary)
            return None
        if state == "42P01":
            return "unknown_table"
        if self._conn.closed or state.startswith("08") or state in {"57P01", "57P02", "57P03"}:
            return "source_unavailable"
        if state == "42601":
            return "invalid_sql"
        return None

    def sample(
        self,
        table: Table,
        columns: list[str],
        rows: int,
        *,
        spread: bool = False,
        newest: bool = False,
        cell_chars: int | None = None,
        capped_query: bool = False,
    ) -> list[tuple]:
        """Rows of the given columns, raw: the first ones, with ``spread`` ones from across the
        table, or with ``newest`` the last ones by primary key.

        A spread sample reads about SAMPLE_PAGES_PER_ROW pages per row asked, picked with
        repeatable TABLESAMPLE SYSTEM, then ranks rows at a stable pseudorandom priority.
        A view cannot take TABLESAMPLE, and pages of deleted rows can leave the sample short,
        so those cases rank every row instead. A newest sample never does: a table without a
        one-column integer primary key gives rows from randomly selected pages, however few,
        and a view its first rows. ``capped_query`` matters only on BigQuery.
        """
        keyed = newest and _row_key(table) is not None
        with self._lock:
            started = time.monotonic()
            try:
                with self._transaction_cursor(self._open(), self.timeout) as cursor:
                    percent = self._sample_percent(cursor, table, rows) if (spread or newest) and not keyed else None
                    if percent is not None:
                        cursor.execute(
                            _sample_sql(
                                table, columns, rows, self.dialect, spread=True, newest=newest,
                                cell_chars=cell_chars, percent=percent,
                            )
                        )
                        found = cursor.fetchall()
                        if newest or len(found) >= rows or percent >= 100:
                            return found
                    cursor.execute(
                        _sample_sql(table, columns, rows, self.dialect, spread=spread, newest=newest, cell_chars=cell_chars)
                    )
                    return cursor.fetchall()
            except self._psycopg.Error as error:
                if self._timed_out(error, started):
                    raise QueryTimeout(self.timeout) from None
                raise DatabaseError(str(error).strip()) from None
            finally:
                self._end_transaction()

    def _set_query_budget(self, conn, started: float) -> None:
        remaining = self.timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise QueryTimeout(self.timeout)
        conn.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true)",
                     [str(_milliseconds(remaining))], prepare=False)

    def _timed_out(self, error, started: float) -> bool:
        # An administrator's cancel gives 57014 too, so only a statement that ran the whole
        # limit counts as stopped by statement_timeout. This clock starts before the server's,
        # so it never reads less than the time the server counted.
        return error.sqlstate == QUERY_CANCELED and time.monotonic() - started >= self.timeout

    def _sample_percent(self, cursor, table: Table, rows: int) -> float | None:
        """The share of a table's pages to sample for ``rows`` rows, or None for a view or foreign table.

        The size is read from the files, which is exact even before the table was ever analyzed.
        A query on a table also reads its partitions and inheriting tables, so their pages count;
        a partitioned table's own size is 0.
        """
        cursor.execute(
            """
            SELECT c.relkind, (
                WITH RECURSIVE tree(oid) AS (
                    VALUES (c.oid)
                    UNION ALL
                    SELECT i.inhrelid FROM pg_inherits i JOIN tree t ON i.inhparent = t.oid
                )
                SELECT sum(pg_relation_size(oid)) FROM tree
            )::bigint / current_setting('block_size')::bigint
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            """,
            [table.schema, table.name],
        )
        found = cursor.fetchone()
        if found is None or found[0] not in ("r", "p", "m"):
            return None
        pages = found[1] or 0
        return min(100.0, 100.0 * rows * SAMPLE_PAGES_PER_ROW / pages) if pages else 100.0

    def hint_rows(self, sql: str, rows: int) -> list[tuple]:
        """Up to ``rows`` rows of a schema hint query, stopped after HINT_SECONDS or query_timeout.

        It runs on a connection of its own, with the same settings, so an agent's query never
        waits behind it; end_hints() closes that connection.
        """
        with self._hint_lock:
            try:
                if self._hint_conn is None or self._hint_conn.closed:
                    self._hint_conn, _ = self._connect()
                with self._transaction_cursor(self._hint_conn, min(HINT_SECONDS, self.timeout)) as cursor:
                    cursor.execute(sql)
                    return cursor.fetchmany(rows)
            except self._psycopg.Error as error:
                raise DatabaseError(str(error).strip(), error.sqlstate) from None
            finally:
                if self._hint_conn is not None and not self._hint_conn.closed:
                    self._hint_conn.rollback()

    def end_hints(self) -> None:
        """Close the hint connection, waiting for a hint query that runs on it."""
        with self._hint_lock:
            if self._hint_conn is not None:
                self._hint_conn.close()
                self._hint_conn = None

    def _end_transaction(self) -> None:
        # A lost connection is already closed; rolling it back would raise over the
        # error that reported the loss.
        if not self._conn.closed:
            self._conn.rollback()

    def close(self) -> None:
        self.end_hints()
        self._conn.close()


def mysql_connect_args(url: str, environ=os.environ, password: str | None = None) -> dict:
    """PyMySQL's connection arguments from a mysql:// or mariadb:// URL.

    The password is the URL's, else MYSQL_PWD's, as the mysql client takes it, else ``password``,
    one read from the system's secret store; PyMySQL reads neither variable nor option file itself.
    Errors name the part that is wrong, never the URL, which can hold a password.
    """
    scheme = url.strip().partition("://")[0].lower()
    parts = parse_mysql_url(url) if scheme in ("mysql", "mariadb") else None
    if parts is None:
        raise ValidationError("a MySQL URL starts with mysql:// or mariadb://")
    if parts["options"]:
        raise ValidationError(f"the MySQL URL has options pseudogate does not read: {', '.join(parts['options'])}",
                              safe="the MySQL URL has unsupported options; remove those options")
    return {
        "host": parts["host"],
        "port": parts["port"],
        "user": parts["user"],
        "password": parts["password"] or environ.get(MYSQL_PWD_ENV) or password or "",
        "database": parts["database"],
    }


def bind_mysql(sql: str, pads: list[bytes], digests: tuple[tuple[str, ...], ...] = ()) -> tuple[str, list | None]:
    """The SQL with each pad's name swapped for PyMySQL's %s, and each search's digest list name
    for one %s per digest, with the values in that order; (sql, None) when it takes neither.

    PyMySQL fills %s with Python's % operator over the whole statement, quoting each value, so
    every other % is doubled. The names are found as SQL tokens, never as text, so a string
    literal or a quoted name that spells one stays as written and is never filled.
    """
    values = dict(zip(MYSQL_PARAM_NAMES, pads))
    lists = {digest_parameter(index): found for index, found in enumerate(digests)}
    if not values and not lists:
        return sql, None
    tokens = MySQL().tokenize(sql)
    pieces: list[str] = []
    args: list = []
    at = 0
    for colon, name in zip(tokens, tokens[1:]):
        if (
            colon.token_type == TokenType.COLON
            and name.token_type == TokenType.VAR
            and name.start == colon.end + 1
            and (name.text in values or name.text in lists)
        ):
            found = lists[name.text] if name.text in lists else (values[name.text],)
            pieces += [sql[at : colon.start].replace("%", "%%"), ", ".join(["%s"] * len(found))]
            args += found
            at = name.end + 1
    pieces.append(sql[at:].replace("%", "%%"))
    return "".join(pieces), args


# The errors MySQL and MariaDB give for a statement stopped at max_execution_time and at
# max_statement_time. Neither gives them for any other stop, such as KILL QUERY.
MYSQL_TIMEOUTS = frozenset({3024, 1969})
MYSQL_BAD_FIELD = 1054
MYSQL_MISSING_COLUMN = re.compile(r"^Unknown column '(?:(?P<qualifier>.+)\.)?(?P<name>[^.]+)' in '")
# A syntax error quotes the SQL that follows the mistake, which can hold a pad PyMySQL wrote
# into the statement, so that part of the message is cut.
MYSQL_QUOTED_SQL = re.compile(r" near '.*' at line \d+$", re.DOTALL)
# Other errors, such as an out-of-range value, quote the expression that failed, and a token's
# expression holds the pads: as PyMySQL wrote them (_binary'...'), or as the server prints bytes
# (0x... on MySQL, X'... on MariaDB), always inside sha2(concat(...)). The server cuts a message
# at 511 characters, so a pad can show only in part, which TokenKey.appears_in cannot see.
MYSQL_PAD_TEXT = re.compile(r"_binary|\b0x[0-9a-f]|\bx'[0-9a-f]|sha2\(", re.IGNORECASE)
# A keyword search's test, md5(...) IN (...), holds the digests of the raw texts it matched.
MYSQL_DIGEST_TEXT = re.compile(r"md5\(|[0-9a-f]{32}", re.IGNORECASE)
# sql_mode flags that change how the server reads SQL text: quotes, ||, backslashes, NOT, a space
# after a function name, another database's syntax, or '' read as NULL. pseudogate writes SQL for
# the default reading. MariaDB's ORACLE mode would also make CONCAT skip a NULL, so a NULL would
# get a token.
MYSQL_SYNTAX_MODES = frozenset({
    "ANSI", "ANSI_QUOTES", "PIPES_AS_CONCAT", "NO_BACKSLASH_ESCAPES", "HIGH_NOT_PRECEDENCE", "IGNORE_SPACE",
    "ORACLE", "MSSQL", "DB2", "POSTGRESQL", "MAXDB", "MYSQL323", "MYSQL40", "EMPTY_STRING_IS_NULL",
})  # fmt: skip
# Global privileges that read or write files on the server (FILE) or change its settings and
# pass read_only (SUPER). ALL holds both.
MYSQL_POWERFUL_PRIVILEGES = ("FILE", "SUPER")
MYSQL_GLOBAL_GRANT = re.compile(r"^GRANT (?P<privileges>.+?) ON \*\.\* TO ")
MYSQL_QUOTED_NAME = re.compile(r"`((?:[^`]|``)*)`")
# A result column's type code, as the protocol sends it, named as information_schema's DATA_TYPE
# names the column's type, so a result and the catalog copy map it to one Postgres type. The
# string and blob codes stand for both text and bytes; MYSQL_BYTES_TYPES names the bytes ones.
MYSQL_TYPE_CODES = {
    0: "DECIMAL", 1: "TINYINT", 2: "SMALLINT", 3: "INT", 4: "FLOAT", 5: "DOUBLE", 7: "TIMESTAMP",
    8: "BIGINT", 9: "MEDIUMINT", 10: "DATE", 11: "TIME", 12: "DATETIME", 13: "YEAR", 14: "DATE",
    15: "VARCHAR", 16: "BIT", 245: "JSON", 246: "DECIMAL", 247: "ENUM", 248: "SET", 249: "TEXT",
    250: "TEXT", 251: "TEXT", 252: "TEXT", 253: "VARCHAR", 254: "CHAR",
}  # fmt: skip
MYSQL_BYTES_TYPES = {"VARCHAR": "VARBINARY", "CHAR": "BINARY", "TEXT": "BLOB"}
MYSQL_BINARY_CHARSET = 63


def mysql_type_name(type_code: int, charset: int) -> str | None:
    """A result column's type, as information_schema names it; None for NULL and GEOMETRY."""
    name = MYSQL_TYPE_CODES.get(type_code)
    if charset == MYSQL_BINARY_CHARSET and name in MYSQL_BYTES_TYPES:
        return MYSQL_BYTES_TYPES[name]
    return name


class MySQLBackend:
    """MySQL 8 and MariaDB 10.6 or newer, through PyMySQL. ``mariadb`` says which answered."""

    dialect = "mysql"

    def __init__(self, url: str, timeout: float = DEFAULT_QUERY_TIMEOUT, password: str | None = None):
        try:
            import pymysql
        except ImportError:
            raise _missing_driver("mysql", "MySQL") from None
        self._pymysql = pymysql
        self.timeout = timeout
        self._args = mysql_connect_args(url, password=password)
        self.mariadb = False
        self._conn = self._connect()
        self._lock = threading.Lock()
        self._hint_conn = None  # opened for schema hints and closed once they are read
        self._hint_lock = threading.Lock()

    @property
    def product(self) -> str:
        return "MariaDB" if self.mariadb else "MySQL"

    def _connect(self, seconds: float | None = None):
        """A read-only session whose statements stop after ``seconds``, query_timeout by default."""
        limit = _milliseconds(self.timeout if seconds is None else seconds)
        # Autocommit, so the session settings below start no transaction; every query then
        # runs in a transaction of its own that _begin starts and _end_transaction rolls back.
        conn = self._pymysql.connect(**self._args, charset="utf8mb4", autocommit=True)
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT VERSION(), @@SESSION.sql_mode")
                version, sql_mode = cursor.fetchone()
                self.mariadb = "mariadb" in str(version).lower()
                kept = [m for m in str(sql_mode).split(",") if m and m.upper() not in MYSQL_SYNTAX_MODES]
                cursor.execute("SET SESSION sql_mode = %s", [",".join(kept)])
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
                if self.mariadb:
                    cursor.execute("SET SESSION max_statement_time = %s", [limit / 1000])
                else:
                    cursor.execute("SET SESSION max_execution_time = %s", [limit])
        except BaseException:
            conn.close()
            raise
        return conn

    def _open(self):
        """The connection, opened again when the server closed it.

        A restart, a failover or a proxy that drops idle connections closes it. The query that
        finds it closed fails; the next one gets a new connection with the same settings.
        """
        if not self._conn.open:
            self._conn = self._connect()
        return self._conn

    def _begin(self):
        cursor = self._open().cursor()
        cursor.execute("START TRANSACTION READ ONLY")
        return cursor

    def _end_transaction(self) -> None:
        # A lost connection is already closed; rolling it back would raise over the error
        # that reported the loss.
        if self._conn.open:
            self._conn.rollback()

    def refuse_powerful_role(self) -> None:
        """Stop when the login user is root or holds FILE or SUPER, itself or through a role.

        FILE reads and writes files on the database server, and MariaDB lets it write them even
        inside a read-only transaction; SUPER changes the server's settings and passes read_only.
        The query checks refuse every call that would use them, but a user without them keeps a
        future gap in those checks from reaching the server's files or settings. A role counts
        whether or not it is active, since the user could turn it on.
        """
        with self._lock:
            try:
                cursor = self._begin()
                cursor.execute("SELECT CURRENT_USER()")
                login, _, host = str(cursor.fetchone()[0]).rpartition("@")
                found = None if login == "root" else self._powerful_grant(cursor, login, host)
            finally:
                self._end_transaction()
        if login == "root":
            raise UnsafeRoleError(self.product, login, "root")
        if found is not None:
            privilege, role = found
            raise UnsafeRoleError(self.product, login, "privilege", role=role, privilege=privilege)

    def _powerful_grant(self, cursor, login: str, host: str) -> tuple[str, str | None] | None:
        """(privilege, the role it comes through or None) for the first powerful grant, or None.

        The grant lines are read here and never logged or shown: MariaDB's hold the password hash.
        """
        # Named, the account shows only its own grants; as CURRENT_USER(), MySQL adds its active roles'.
        cursor.execute(f"SHOW GRANTS FOR {_mysql_name(login)}@{_mysql_name(host)}")
        lines = [str(row[0]) for row in cursor.fetchall()]
        held = _powerful_privilege(lines)
        if held:
            return held, None
        if self.mariadb:
            return self._mariadb_role_grant(cursor)
        # A role grant line has no ON: GRANT `filer`@`%`,`audit`@`%` TO `reader`@`%`. USING adds
        # a role's privileges, and those of the roles granted to it, to the user's own.
        for line in lines:
            if " ON " in line or not line.startswith("GRANT "):
                continue
            granted = line[len("GRANT ") : line.rindex(" TO ")]
            names = MYSQL_QUOTED_NAME.findall(granted)
            # The names come from SHOW GRANTS, where a backtick inside one is already doubled.
            for role, role_host in zip(names[::2], names[1::2]):
                cursor.execute(f"SHOW GRANTS FOR CURRENT_USER() USING `{role}`@`{role_host}`")
                held = _powerful_privilege([str(row[0]) for row in cursor.fetchall()])
                if held:
                    return held, role.replace("``", "`")
        return None

    def _mariadb_role_grant(self, cursor) -> tuple[str, str] | None:
        # MariaDB's SHOW GRANTS adds only the active role's privileges, and those of the roles
        # granted to it, so each role the user may turn on is turned on in turn, and the role
        # active before is turned back on.
        cursor.execute("SELECT CURRENT_ROLE()")
        (current,) = cursor.fetchone()
        cursor.execute("SELECT DISTINCT ROLE_NAME FROM information_schema.APPLICABLE_ROLES WHERE GRANTEE = CURRENT_USER()")
        roles = [str(row[0]) for row in cursor.fetchall()]
        try:
            for role in roles:
                cursor.execute(f"SET ROLE {_mysql_name(role)}")
                cursor.execute("SHOW GRANTS")
                held = _powerful_privilege([str(row[0]) for row in cursor.fetchall()])
                if held:
                    return held, role
        finally:
            cursor.execute(f"SET ROLE {_mysql_name(current) if current else 'NONE'}")
        return None

    def load_catalog(self, schemas: list[str]) -> Catalog:
        with self._lock:
            try:
                cursor = self._begin()
                cursor.execute("SELECT DATABASE()")
                (current,) = cursor.fetchone()
                wanted = list(schemas) or ([current] if current else [])
                if not wanted:
                    raise ValidationError("name a database in the MySQL URL, or the databases to serve as schemas")
                marks = ", ".join(["%s"] * len(wanted))
                # MySQL and MariaDB keep BOOLEAN as TINYINT(1), the width connectors read as a yes
                # or no, so the catalog names it boolean, as the other databases do. PHI mode then
                # serves it unchanged rather than withholding a number named like a date, such as
                # deceased.
                cursor.execute(
                    f"""
                    SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME,
                           CASE WHEN LOWER(COLUMN_TYPE) = 'tinyint(1)' THEN 'boolean' ELSE DATA_TYPE END,
                           COLUMN_COMMENT, COLLATION_NAME
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA IN ({marks})
                    ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
                    """,
                    wanted,
                )
                rows = cursor.fetchall()
                # A view's TABLE_COMMENT reads VIEW, which is no description.
                cursor.execute(
                    f"""
                    SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_COMMENT
                    FROM information_schema.TABLES
                    WHERE TABLE_SCHEMA IN ({marks}) AND TABLE_TYPE <> 'VIEW'
                    """,
                    wanted,
                )
                table_comments = cursor.fetchall()
            finally:
                self._end_transaction()
        tables = _group_tables([row[:4] for row in rows])
        _set_comments(tables, table_comments, [(s, t, c, comment) for s, t, c, _, comment, _ in rows])
        collations = {(s, t, c): collation for s, t, c, _, _, collation in rows}
        for table in tables:
            for column in table.columns:
                column.collation = collations[(table.schema, table.name, column.name)] or ""
        return Catalog("mysql", tables, search_schemas=wanted)

    def load_keys(self, catalog: Catalog) -> None:
        """Mark primary and foreign keys; PHI mode treats them as identifiers."""
        schemas = sorted({t.schema for t in catalog.tables})
        if not schemas:
            return
        marks = ", ".join(["%s"] * len(schemas))
        with self._lock:
            try:
                cursor = self._begin()
                # A unique key's rows have no referenced table either, so PRIMARY is named.
                cursor.execute(
                    f"""
                    SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME,
                           REFERENCED_TABLE_SCHEMA, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
                    FROM information_schema.KEY_COLUMN_USAGE
                    WHERE TABLE_SCHEMA IN ({marks})
                      AND (CONSTRAINT_NAME = 'PRIMARY' OR REFERENCED_TABLE_NAME IS NOT NULL)
                    """,
                    schemas,
                )
                rows = cursor.fetchall()
            finally:
                self._end_transaction()
        _mark_keys(catalog, rows)

    @contextmanager
    def _marked_grouping(self, marked: bool):
        if not marked:
            yield
            return
        conn = self._open()
        if self.mariadb:
            yield
            return
        with conn.cursor() as cursor:
            cursor.execute("SELECT @@SESSION.sql_mode")
            (original,) = cursor.fetchone()
        modes = original.split(",") if original else []
        if "ONLY_FULL_GROUP_BY" in modes:
            yield
            return
        try:
            with conn.cursor() as cursor:
                cursor.execute("SET SESSION sql_mode = %s", [",".join([*modes, "ONLY_FULL_GROUP_BY"])])
            yield
        finally:
            if conn.open:
                try:
                    with conn.cursor() as cursor:
                        cursor.execute("SET SESSION sql_mode = %s", [original])
                except BaseException:
                    # An ordinary query must never reuse a session whose mode could not be restored.
                    if conn.open:
                        conn.close()
                    raise

    def execute(self, query: Rewritten, key: TokenKey, max_rows: int) -> Result:
        sql, args = bind_mysql(query.sql, key.params() if query.uses_key else [], query.digests)
        with self._lock:
            try:
                with self._marked_grouping(bool(query.group_counts)):
                    try:
                        cursor = self._begin()
                        cursor.execute(sql, args)
                        columns = [d[0] for d in cursor.description or ()]
                        # PEP 249's description holds no character set, and only the field's tells
                        # BINARY, VARBINARY and BLOB from CHAR, VARCHAR and TEXT, as PyMySQL itself tells
                        # them apart, so the type is read from its field packets.
                        fields = cursor._result.fields if cursor.description else []
                        types = [mysql_type_name(f.type_code, f.charsetnr) for f in fields]
                        rows = cursor.fetchmany(max_rows + 1)
                    finally:
                        self._end_transaction()
            except self._pymysql.MySQLError as error:
                raise self._error(error) from None
        return Result(columns, list(rows[:max_rows]), truncated=len(rows) > max_rows, types=types)

    def sample(
        self,
        table: Table,
        columns: list[str],
        rows: int,
        *,
        spread: bool = False,
        newest: bool = False,
        cell_chars: int | None = None,
        capped_query: bool = False,
    ) -> list[tuple]:
        """Rows of the given columns, raw: the first ones, with ``spread`` ones from across the
        table, or with ``newest`` the last ones by primary key; ``capped_query`` matters only on
        BigQuery."""
        sql = _sample_sql(table, columns, rows, self.dialect, spread=spread, newest=newest, cell_chars=cell_chars)
        with self._lock:
            try:
                cursor = self._begin()
                cursor.execute(sql)
                return list(cursor.fetchall())
            except self._pymysql.MySQLError as error:
                raise self._error(error) from None
            finally:
                self._end_transaction()

    def hint_rows(self, sql: str, rows: int) -> list[tuple]:
        """Up to ``rows`` rows of a schema hint query, stopped after HINT_SECONDS or query_timeout.

        It runs on a connection of its own, read-only like the agent's and with that shorter time
        limit, so an agent's query never waits behind it; end_hints() closes that connection.
        """
        with self._hint_lock:
            try:
                if self._hint_conn is None or not self._hint_conn.open:
                    self._hint_conn = self._connect(min(HINT_SECONDS, self.timeout))
                with self._hint_conn.cursor() as cursor:
                    cursor.execute("START TRANSACTION READ ONLY")
                    cursor.execute(sql)
                    return list(cursor.fetchmany(rows))
            except self._pymysql.MySQLError as error:
                raise DatabaseError(str(error)) from None
            finally:
                if self._hint_conn is not None and self._hint_conn.open:
                    self._hint_conn.rollback()

    def end_hints(self) -> None:
        """Close the hint connection, waiting for a hint query that runs on it."""
        with self._hint_lock:
            if self._hint_conn is not None:
                self._hint_conn.close()
                self._hint_conn = None

    def _error(self, error) -> DatabaseError:
        code = error.args[0] if error.args else None
        if code in MYSQL_TIMEOUTS:
            return QueryTimeout(self.timeout)
        message = str(error.args[1]) if len(error.args) > 1 else str(error)
        missing = None
        if code == MYSQL_BAD_FIELD and (found := MYSQL_MISSING_COLUMN.match(message)):
            missing = MissingColumn(found["name"], found["qualifier"])
        message = MYSQL_QUOTED_SQL.sub("", message).strip()
        if MYSQL_PAD_TEXT.search(message):
            notice = (
                "(details withheld because they quote the SQL that computes tokens). "
                "Token columns hold text, so a cast or arithmetic on one is a likely cause."
            )
        elif MYSQL_DIGEST_TEXT.search(message):
            notice = "(details withheld because they quote the SQL of a keyword search)."
        else:
            return DatabaseError(message, missing_column=missing)
        # A driver error with no numeric code can have message text as its first argument.
        number = f" {code}" if type(code) is int else ""
        return RewordedDatabaseError(f"{self.product} error{number} {notice}", missing_column=missing)

    def close(self) -> None:
        self.end_hints()
        self._conn.close()


def _powerful_privilege(grant_lines: list[str]) -> str | None:
    """FILE, SUPER or ALL when a line grants it on every database, else None."""
    for line in grant_lines:
        found = MYSQL_GLOBAL_GRANT.match(line)
        if not found:
            continue
        privileges = {p.strip().upper() for p in found["privileges"].split(",")}
        if privileges & {"ALL", "ALL PRIVILEGES"}:
            return "ALL"
        for privilege in MYSQL_POWERFUL_PRIVILEGES:
            if privilege in privileges:
                return privilege
    return None


def _mysql_name(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


@dataclass
class BigQuerySettings:
    project: str
    datasets: list[str] = field(default_factory=list)
    location: str | None = None
    max_bytes: int = 1_000_000_000
    policy_tag_kinds: dict[str, str] = field(default_factory=dict)
    query_timeout: float = DEFAULT_QUERY_TIMEOUT


def human_bytes(count: int) -> str:
    value = float(count)
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{count} bytes"


class BigQueryBackend:
    dialect = "bigquery"

    def __init__(self, settings: BigQuerySettings, client=None):
        try:
            from google.cloud import bigquery
        except ImportError:
            raise _missing_driver("bigquery", "BigQuery") from None
        self._bigquery = bigquery
        self.settings = settings
        self._client = client or bigquery.Client(project=settings.project, location=settings.location)
        self._constraints: dict[tuple[str, str], object] = {}

    def _kind(self, field) -> str | None:
        names = list(getattr(field.policy_tags, "names", None) or []) if field.policy_tags else []
        if names:
            return next((self.settings.policy_tag_kinds[n] for n in names if n in self.settings.policy_tag_kinds), GENERIC_KIND)
        for sub in field.fields or ():
            if self._kind(sub):
                # A personal field inside a RECORD makes the whole column personal.
                return GENERIC_KIND
        return None

    def load_catalog(self, schemas: list[str]) -> Catalog:
        project = self.settings.project
        datasets = schemas or self.settings.datasets or [d.dataset_id for d in self._client.list_datasets(project)]
        listed = [(dataset, item.reference) for dataset in datasets for item in self._client.list_tables(f"{project}.{dataset}")]
        # map keeps the listed order, so a name resolves as it did read one table at a time, and
        # raises the first failed call's error, so a reload that fails keeps the last catalog.
        with concurrent.futures.ThreadPoolExecutor(BIGQUERY_TABLE_READS, thread_name_prefix="pseudogate-catalog") as pool:
            described = list(pool.map(self._client.get_table, [reference for _, reference in listed]))
        tables = []
        for (dataset, _), table in zip(listed, described):
            columns = []
            for f in table.schema:
                kind = self._kind(f)
                columns.append(
                    Column(
                        name=f.name,
                        type="ARRAY" if f.mode == "REPEATED" else f.field_type,
                        kind=kind,
                        description=f.description or "",
                        labelled="policy_tag" if kind else "",
                    )
                )
            tables.append(
                Table(
                    dataset,
                    table.table_id,
                    columns,
                    table.description or "",
                    database=project,
                    pseudo_columns=_load_time_columns(table.time_partitioning),
                    external=getattr(table, "table_type", None) == "EXTERNAL",
                )
            )
            self._constraints[(dataset, table.table_id)] = getattr(table, "table_constraints", None)
        return Catalog("bigquery", tables, search_schemas=datasets[:1], database=project)

    def load_keys(self, catalog: Catalog) -> None:
        """Mark primary and foreign keys, which BigQuery keeps unenforced; PHI mode treats them as identifiers."""
        keys = []
        for (dataset, name), constraints in self._constraints.items():
            if constraints is None:
                continue
            primary = getattr(constraints, "primary_key", None)
            for column in getattr(primary, "columns", None) or []:
                keys.append((dataset, name, column, None, None, None))
            for foreign in getattr(constraints, "foreign_keys", None) or []:
                target = foreign.referenced_table
                for pair in foreign.column_references or []:
                    keys.append((dataset, name, pair.referencing_column, target.dataset_id, target.table_id, pair.referenced_column))
        _mark_keys(catalog, keys)

    @property
    def timeout(self) -> float:
        return self.settings.query_timeout

    @property
    def max_bytes(self) -> int:
        return self.settings.max_bytes

    def _job_config(self, key: TokenKey, query: Rewritten, **options):
        bigquery = self._bigquery
        params = []
        if query.uses_key:
            params = [
                bigquery.ScalarQueryParameter(name, "BYTES", value)
                for name, value in zip(BIGQUERY_PARAM_NAMES, key.params())
            ]
        params += [
            bigquery.ArrayQueryParameter(digest_parameter(index), "STRING", list(found))
            for index, found in enumerate(query.digests)
        ]
        return bigquery.QueryJobConfig(query_parameters=params, use_legacy_sql=False, **options)

    def _dry_run(self, query: Rewritten, key: TokenKey):
        dry = self._client.query(query.sql, job_config=self._job_config(key, query, dry_run=True, use_query_cache=False))
        if dry.statement_type != "SELECT":
            raise Refused("read-only", "pseudogate is read-only: only SELECT queries run.")
        return dry

    def scan_bytes(self, query: Rewritten, key: TokenKey) -> int:
        return self.estimate_bytes(query, key) or 0

    def estimate_bytes(self, query: Rewritten, key: TokenKey) -> int | None:
        """The bytes ``query`` would scan, as a dry run, which is not billed, says; refuse a
        statement other than SELECT."""
        from google.api_core.exceptions import GoogleAPICallError

        try:
            return self._dry_run(query, key).total_bytes_processed
        except GoogleAPICallError as error:
            raise _bigquery_error(error) from None

    def execute(self, query: Rewritten, key: TokenKey, max_rows: int) -> Result:
        from google.api_core.exceptions import GoogleAPICallError

        cap = self.settings.max_bytes
        seconds = self.settings.query_timeout
        started = None
        try:
            if query.scanned is None or max_rows == 0:
                dry = self._dry_run(query, key)
                scanned = dry.total_bytes_processed or 0
                if scanned > cap:
                    raise Refused(
                        "byte-cap",
                        f"Refused before running: this query would scan {human_bytes(scanned)}, over the "
                        f"limit of {human_bytes(cap)}. Select fewer columns, filter on a partition or "
                        "date column, or query a smaller table.",
                    )
                if max_rows == 0:  # columns only: the dry run has them, and a dry run is not billed
                    schema = dry.schema or []
                    columns = [f.name for f in schema]
                    types = [f.field_type + ("[]" if f.mode == "REPEATED" else "") for f in schema]
                    return Result(columns, [], truncated=False, bytes_scanned=0, types=types)
            else:
                # The gateway made the dry run, checked it is a SELECT, and held the bytes to the cap.
                scanned = query.scanned
            started = time.monotonic()
            job = self._client.query(
                query.sql,
                job_config=self._job_config(key, query, maximum_bytes_billed=cap, job_timeout_ms=_milliseconds(seconds)),
            )
            columns, types, rows = self._read_until(job, max_rows + 1, started + seconds)
            if query.domain_tail and (actual := getattr(job, "total_bytes_processed", None)) is not None:
                scanned = actual
        except GoogleAPICallError as error:
            # BigQuery stops a job at job_timeout_ms itself and reports it failed. This clock
            # started before the job was created, so it never reads less than BigQuery's.
            if started is not None and time.monotonic() - started >= seconds:
                raise QueryTimeout(seconds) from None
            raise _bigquery_error(error) from None
        return Result(columns, rows[:max_rows], truncated=len(rows) > max_rows, bytes_scanned=scanned, types=types)

    def _read_until(self, job, max_results: int, deadline: float) -> tuple[list, list, list]:
        """Wait for a job and read its rows, or raise QueryTimeout at the deadline and cancel it."""
        from google.api_core.exceptions import RetryError
        from google.cloud.bigquery.retry import DEFAULT_JOB_RETRY

        bigquery = self._bigquery
        seconds = self.settings.query_timeout
        answer: concurrent.futures.Future = concurrent.futures.Future()

        def read() -> None:
            try:
                # Both retries stop at the limit, each counted from its own request or poll. The
                # defaults would keep this thread polling for up to 40 minutes after the agent's
                # answer, and could start a failed job again then, out of the cancel's reach. A
                # job started again still carries job_timeout_ms.
                rows_iter = job.result(
                    max_results=max_results,
                    timeout=seconds,
                    retry=bigquery.DEFAULT_RETRY.with_deadline(seconds),
                    job_retry=DEFAULT_JOB_RETRY.with_deadline(seconds),
                )
                schema = rows_iter.schema
                types = [f.field_type + ("[]" if f.mode == "REPEATED" else "") for f in schema]
                answer.set_result(([f.name for f in schema], types, [tuple(row.values()) for row in rows_iter]))
            except BaseException as error:
                answer.set_exception(error)

        # QueryJob.result's timeout does not bound its wait: each poll asks BigQuery to hold the
        # request open for up to ten seconds, under a transport timeout of at least 120, so it
        # returns only when BigQuery ends the job, seconds after job_timeout_ms. This thread stops
        # waiting at the deadline instead. The client may be shared between threads: its DB-API
        # module declares threadsafety 2.
        threading.Thread(target=read, name="bigquery-read", daemon=True).start()
        try:
            return answer.result(timeout=max(0.0, deadline - time.monotonic()))
        except (concurrent.futures.TimeoutError, RetryError):
            # A RetryError means no retry could start before the deadline, so the agent gets the
            # answer it would get there. The answer does not wait for the cancel's round trip.
            threading.Thread(target=self._cancel, args=(job,), name="bigquery-cancel", daemon=True).start()
            raise QueryTimeout(seconds) from None

    def _cancel(self, job) -> None:
        bigquery = self._bigquery
        try:
            # A new job object, since the reading thread may still be updating this one.
            self._client.cancel_job(
                job.job_id,
                project=job.project,
                location=job.location,
                timeout=CANCEL_SECONDS,
                retry=bigquery.DEFAULT_RETRY.with_deadline(CANCEL_SECONDS),
            )
        except Exception as error:
            # job_timeout_ms already asks BigQuery to stop the job, and this thread has no caller
            # to raise to: the agent was answered when the limit passed.
            logger.warning("could not cancel a BigQuery job that ran past query_timeout error=%s", type(error).__name__)

    def sample(
        self,
        table: Table,
        columns: list[str],
        rows: int,
        *,
        spread: bool = False,
        newest: bool = False,
        cell_chars: int | None = None,
        capped_query: bool = False,
    ) -> list[tuple]:
        """Rows of the given columns, read through the table data API, which bills no bytes,
        unlike SELECT ... LIMIT. The caller cuts long cells.

        The API reads in storage order from a row number, with no ORDER BY, so a spread or
        newest sample reads half its rows from the top and half from the end, where rows added
        later usually sit: a column a migration added gets its first values there.

        The API cannot read a view. With ``capped_query``, a table it cannot read is read with a
        query instead, as a schema hint is (hint_rows): only when its dry run reads under
        HINT_BYTES and no more than max_bytes, billed for what it reads.
        """
        from google.api_core.exceptions import GoogleAPICallError, RetryError

        bigquery = self._bigquery
        seconds = self.settings.query_timeout
        deadline = time.monotonic() + seconds
        reference = bigquery.TableReference.from_string(f"{table.database}.{table.schema}.{table.name}")
        fields = [bigquery.SchemaField(name, "STRING") for name in columns]
        tail = rows // 2 if spread or newest else 0

        def read(count: int, limit: float, **start):
            # The timeout bounds each request, and the retry's deadline the retries of a request
            # that timed out, which the default retry repeats for ten minutes.
            return self._client.list_rows(
                reference,
                selected_fields=fields,
                max_results=count,
                timeout=limit,
                retry=bigquery.DEFAULT_RETRY.with_deadline(limit),
                **start,
            )

        try:
            listed = read(rows - tail, seconds)
            found = [tuple(row.values()) for row in listed]
            total = listed.total_rows if tail else None  # known once the first page is read
            start = max(total - tail, len(found)) if total is not None else None
            if start is not None and start < total:
                # Both reads together stay within query_timeout.
                left = deadline - time.monotonic()
                if left <= 0:
                    raise QueryTimeout(seconds)
                found += [tuple(row.values()) for row in read(total - start, left, start_index=start)]
            return found
        except RetryError:
            raise QueryTimeout(seconds) from None
        except GoogleAPICallError as error:
            if not capped_query:
                raise DatabaseError(getattr(error, "message", None) or str(error)) from None
        cells = [exp.column(c, quoted=True) for c in columns]
        ref = exp.Table(
            this=exp.to_identifier(table.name, quoted=True),
            db=exp.to_identifier(table.schema, quoted=True),
            catalog=exp.to_identifier(table.database, quoted=True),
        )
        sql = exp.select(*cells).from_(ref).limit(rows).sql(dialect=self.dialect)
        try:
            found = self.hint_rows(sql, rows)
        except TimeoutError:
            # job.result() past its time limit; the job's own timeout stops it in BigQuery.
            raise QueryTimeout(min(BIGQUERY_HINT_SECONDS, seconds)) from None
        if found is None:
            raise DatabaseError(f"reading {table.display_name} with a query would read more than the cap on billed bytes")
        return found

    def hint_rows(self, sql: str, rows: int) -> list[tuple] | None:
        """Up to ``rows`` rows of a schema hint query, or None when its dry run reads HINT_BYTES or
        more, or more than max_bytes, and it is not run."""
        from google.api_core.exceptions import GoogleAPICallError

        bigquery = self._bigquery
        cap = self.settings.max_bytes
        seconds = min(BIGQUERY_HINT_SECONDS, self.settings.query_timeout)
        try:
            dry = self._client.query(sql, job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False, use_legacy_sql=False))
            scanned = dry.total_bytes_processed or 0
            if scanned >= HINT_BYTES or scanned > cap:
                return None
            job = self._client.query(
                sql,
                job_config=bigquery.QueryJobConfig(
                    use_legacy_sql=False,
                    maximum_bytes_billed=min(HINT_BYTES, cap),
                    job_timeout_ms=_milliseconds(seconds),
                ),
            )
            return [tuple(row.values()) for row in job.result(max_results=rows, timeout=seconds)]
        except GoogleAPICallError as error:
            raise DatabaseError(getattr(error, "message", None) or str(error)) from None

    def end_hints(self) -> None:
        """Nothing to release: BigQuery jobs share no connection."""

    def close(self) -> None:
        self._client.close()


def _postgres_missing_column(error) -> MissingColumn | None:
    if error.sqlstate != POSTGRES_UNDEFINED_COLUMN:
        return None
    primary = error.diag.message_primary or ""
    for pattern in POSTGRES_MISSING_COLUMN:
        found = pattern.match(primary)
        if found:
            matches = POSTGRES_HINTED.findall(error.diag.message_hint or "")
            return MissingColumn(found.group("name"), found.groupdict().get("qualifier"), tuple(matches))
    return None


def _load_time_columns(partitioning) -> tuple[str, ...]:
    """The pseudo-columns of a table BigQuery partitions by load time: one split with no partition column named."""
    if partitioning is None or partitioning.field:
        return ()
    return LOAD_TIME_COLUMNS if partitioning.type_ == "DAY" else LOAD_TIME_COLUMNS[:1]


def _bigquery_error(error) -> DatabaseError:
    message = getattr(error, "message", None) or str(error)
    return DatabaseError(
        message,
        type_error=any(w in message for w in BIGQUERY_TYPE_ERRORS),
        missing_column=_bigquery_missing_column(message),
    )


def _bigquery_missing_column(message: str) -> MissingColumn | None:
    for pattern in BIGQUERY_MISSING_COLUMN:
        found = pattern.search(message)
        if found:
            groups = found.groupdict()
            return MissingColumn(
                found.group("name"), groups.get("qualifier"), (groups["match"],) if groups.get("match") else ()
            )
    return None

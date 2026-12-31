"""One Postgres client's session: what each statement it sends does.

Queries go to the gateway, which rewrites, checks and audits them exactly as it does for
run_query, or, when they read only pg_catalog and information_schema, to the catalog copy
(pgcatalog). Bound parameters are written into the SQL as literals first: the gateway
refuses $1-style parameters, because it sends the token key's pads as $1 and $2 itself. On
MySQL and BigQuery, whose SQL has no $1, the client's $1 is still read as a parameter.

The statements a driver sends around its queries are answered here and never reach the
database: BEGIN, COMMIT, ROLLBACK and savepoints (so the transaction status a client sees
behaves as in Postgres, though each query still runs in its own read-only transaction),
SET of a few session settings, SET TRANSACTION and SET SESSION CHARACTERISTICS (their
modes are accepted and ignored, as BEGIN's are), SHOW, RESET, DISCARD and DEALLOCATE. Any
other SET goes to the gateway, which refuses it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError, TokenError
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.tokens import TokenType

from .audit import Entry
from .backends import Result
from .catalog import normalize
from .gateway import Gateway, GatewayError, search_note
from .phi import HIDDEN_COLUMN_HINT
from .pgcatalog import CatalogCopy, CatalogError, catalog_query, parse_postgres, served_column_oid, served_part_oid
from .pgtypes import ARRAYS, SCALARS, TEXT, BadParameter, column_oid, parameter_literal, parameter_null, type_name
from .rewrite import PARAMETER_REFUSAL, TABLE_FUNCTION_HINT, UNKNOWN_TABLE_HINT, USE_SCHEMA_HINT

logger = logging.getLogger("pseudogate")

SERVER_VERSION = "16.0"  # psql and drivers shape their catalog queries by this version
SERVER_VERSION_NUM = "160000"

# The tool names audit lines carry for statements from Postgres clients.
TOOL_QUERY = "postgres"
TOOL_CATALOG = "postgres-catalog"
TOOL_SESSION = "postgres-session"

# Settings a client may change; every other SET goes to the gateway and is refused.
SETTABLE = {"application_name", "client_encoding", "extra_float_digits"}
UTF8_NAMES = {"utf8", "utf-8", "unicode"}

# The SQLSTATE each gateway refusal is reported with.
REFUSAL_CODES = {
    "read-only": "25006",
    "use-schema": "0A000",
    "unknown-table": "42P01",
    "parse": "42601",
    "statements": "42601",
    "parameter": "0A000",
    "variable": "0A000",
    "table-clause": "0A000",
    "table-alias": "42712",
    "typed-filter": "42804",
    "token-math": "0A000",
    "still-checking": "55000",
    "byte-cap": "54000",
    # The catalog copy does not list a column PHI mode removes or withholds, so naming one is
    # answered as Postgres answers a column that does not exist.
    "phi-hidden-column": "42703",
    "hidden-column": "42501",
}
REFUSED = "42501"  # function and table-function refusals, and any reason added later

# The reason the audit line of a statement the endpoint refuses itself gives, by SQLSTATE.
ENDPOINT_REFUSALS = {
    "25P02": "failed-transaction",
    "25P01": "transaction",
    "25001": "transaction",
    "3B001": "transaction",
    "22023": "setting",
    "42704": "setting",
    "08P01": "parameter",
    "22P02": "parameter",
    "42P02": "parameter",
    "26000": "statement-name",
    "42P05": "statement-name",
    "42P03": "statement-name",
    "34000": "statement-name",
    "42601": "parse",
}

ENDPOINT_HINTS = {
    UNKNOWN_TABLE_HINT: "Run \\dt or read information_schema.tables to see the tables you can read.",
    TABLE_FUNCTION_HINT: "query the tables that \\dt lists.",
    USE_SCHEMA_HINT: "Run \\dt to list the tables, or \\d+ with a table's name for its columns.",
    HIDDEN_COLUMN_HINT: "Run \\d+ with the table's name to see what each column comes back as.",
}

_TRANSACTION_WORDS = {"WORK", "TRANSACTION"}
_ISOLATION_LEVELS = (("SERIALIZABLE",), ("REPEATABLE", "READ"), ("READ", "COMMITTED"), ("READ", "UNCOMMITTED"))


class PgError(Exception):
    """An error to send the client as an ErrorResponse."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        severity: str = "ERROR",
        hint: str | None = None,
        reason: str | None = None,
        routine: str | None = None,
        shown: set[str] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.severity = severity
        self.hint = hint
        self.reason = reason or ENDPOINT_REFUSALS.get(code, "unsupported")  # for the audit line
        self.routine = routine  # the Postgres function that would raise it, for clients that read the R field
        self.shown = shown or set()


@dataclass
class Notice:
    severity: str  # WARNING or NOTICE
    code: str
    message: str


@dataclass
class Outcome:
    """What one statement sends back, before encoding."""

    tag: str = ""
    fields: list[tuple[str, int]] | None = None  # (name, type oid) when the statement returns rows
    rows: list[tuple] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    changed: dict[str, str] = field(default_factory=dict)  # ParameterStatus to send
    empty: bool = False


@dataclass
class Prepared:
    """A statement from a Parse message, or one statement of a simple query."""

    sql: str
    kind: str  # empty, begin, commit, rollback, rollback-to, savepoint, release, set, show, reset, discard, deallocate, query
    words: list[str]
    param_oids: list[int]
    catalog: bool = False
    fields: list[tuple[str, int]] | None = None  # set once a Describe ran it


@dataclass
class Portal:
    statement: Prepared
    sql: str
    formats: list[int]
    outcome: Outcome | None = None
    sent: int = 0  # rows already sent by earlier Execute messages
    described: bool = False


def _tokens(sql: str):
    return Dialect.get_or_raise("postgres").tokenize(sql)


def split_statements(sql: str) -> list[str]:
    """The statements in a simple query, without empty ones."""
    try:
        tokens = _tokens(sql)
    except (TokenError, ParseError):
        return [sql] if sql.strip() else []
    statements, start = [], None
    for token in tokens:
        if token.token_type == TokenType.SEMICOLON:
            if start is not None:
                statements.append(sql[start:token.start])
            start = None
        elif start is None:
            start = token.start
    if start is not None:
        statements.append(sql[start:])
    return [s.strip() for s in statements if s.strip()]


_COMMAND_TOKENS = Dialect.get_or_raise("postgres").tokenizer_class.COMMANDS


def _words(sql: str, *, command: bool = False) -> list[str]:
    """The statement's leading tokens: keywords upper-cased, names as written."""
    try:
        tokens = _tokens(sql)
    except (TokenError, ParseError):
        return ["?"]
    words: list[str] = []
    for i, token in enumerate(tokens[:40]):
        if token.token_type == TokenType.STRING and i and tokens[i - 1].token_type in _COMMAND_TOKENS and not command:
            # sqlglot reads the rest of SHOW, SAVEPOINT, RELEASE, RESET, DISCARD and DEALLOCATE
            # as one string, the text as written: read its words, so SHOW TimeZone, DISCARD ALL
            # and SAVEPOINT "a" give the names Postgres reads.
            words.extend(_words(token.text, command=True))
        elif token.token_type in (TokenType.STRING, TokenType.NATIONAL_STRING):
            words.append("'" + token.text)
        elif token.token_type == TokenType.IDENTIFIER:
            words.append('"' + token.text)
        else:
            words.append(token.text.upper())
    return words


def classify(sql: str) -> tuple[str, list[str]]:
    words = _words(sql)
    if not words:
        return "empty", words
    first, rest = words[0], words[1:]
    second = rest[0] if rest else ""
    if first == "BEGIN" or (first == "START" and second == "TRANSACTION"):
        return "begin", words
    if first in ("COMMIT", "END") and second != "PREPARED":
        return "commit", words
    if first in ("ROLLBACK", "ABORT") and second != "PREPARED":
        return ("rollback-to" if "TO" in rest else "rollback"), words
    if first == "SAVEPOINT":
        return "savepoint", words
    if first == "RELEASE":
        return "release", words
    if first == "SET" and _transaction_modes(words) is not None:
        return "set-transaction", words
    if first == "SET" and _setting(words) is not None:
        return "set", words
    if first == "SHOW":
        return "show", words
    if first == "RESET":
        return "reset", words
    if first == "DISCARD":
        return "discard", words
    if first == "DEALLOCATE":
        return "deallocate", words
    return "query", words


def _name(word: str) -> str:
    """A setting or savepoint name as Postgres folds it."""
    if word.startswith('"'):
        return word[1:]
    if word.startswith("'"):
        return word[1:]
    return word.lower()


def _transaction_modes(words: list[str]) -> list[str] | None:
    """The modes of SET TRANSACTION or SET SESSION CHARACTERISTICS AS TRANSACTION, else None."""
    rest = words[1:]
    if rest[:4] == ["SESSION", "CHARACTERISTICS", "AS", "TRANSACTION"]:
        return rest[4:]
    if rest[:1] == ["TRANSACTION"] and rest[1:2] != ["SNAPSHOT"]:
        return rest[1:]
    return None


def _setting(words: list[str]) -> tuple[str, str] | None:
    """(name, value) for a SET this session answers itself, else None."""
    rest = words[1:]
    if rest and rest[0] in ("SESSION", "LOCAL"):
        rest = rest[1:]
    if len(rest) < 3 or rest[1] not in ("TO", "="):
        return None
    name = _name(rest[0])
    if name not in SETTABLE:
        return None
    value = rest[2:]
    if len(value) != 1 and not (len(value) == 2 and value[0] == "-"):
        return None
    text = "".join(value)
    return name, text[1:] if text.startswith(("'", '"')) else text


class Session:
    def __init__(self, gateway: Gateway, copy: CatalogCopy, *, user: str, application_name: str, pid: int):
        self.gateway = gateway
        self.copy = copy
        self.user = user
        self.pid = pid
        self.status = "I"  # I idle, T in a transaction block, E in a failed transaction block
        self.savepoints: list[str] = []
        self.statements: dict[str, Prepared] = {}
        self.portals: dict[str, Portal] = {}
        # The statement being handled until its audit line is written; refused() writes one
        # for a statement refused before the gateway or a session statement wrote its own.
        self.in_hand: str | None = None
        self.settings = {
            "application_name": application_name,
            "client_encoding": "UTF8",
            "datestyle": "ISO, MDY",
            "default_transaction_isolation": "read committed",
            "default_transaction_read_only": "on",
            "extra_float_digits": "1",
            "in_hot_standby": "off",
            "integer_datetimes": "on",
            "intervalstyle": "postgres",
            "is_superuser": "off",
            "lc_collate": "C",
            "lc_ctype": "C",
            "max_identifier_length": "63",
            "max_index_keys": "32",
            "search_path": ", ".join(gateway.catalog.search_schemas),
            "server_encoding": "UTF8",
            "server_version": SERVER_VERSION,
            "server_version_num": SERVER_VERSION_NUM,
            "session_authorization": user,
            "standard_conforming_strings": "on",
            "timezone": "UTC",
            "transaction_isolation": "read committed",
            "transaction_read_only": "on",
        }
        self._defaults = dict(self.settings)

    # The settings sent as ParameterStatus after authentication, with Postgres's spelling.
    REPORTED = {
        "application_name": "application_name", "client_encoding": "client_encoding", "datestyle": "DateStyle",
        "default_transaction_read_only": "default_transaction_read_only", "in_hot_standby": "in_hot_standby",
        "integer_datetimes": "integer_datetimes", "intervalstyle": "IntervalStyle", "is_superuser": "is_superuser",
        "server_encoding": "server_encoding", "server_version": "server_version",
        "session_authorization": "session_authorization", "standard_conforming_strings": "standard_conforming_strings",
        "timezone": "TimeZone",
    }

    @property
    def client(self) -> str:
        return self.settings["application_name"] or self.user

    # ---- statements ---------------------------------------------------------------------

    def prepare(self, sql: str, param_oids: list[int] | None = None, *, extended: bool = False) -> Prepared:
        self.in_hand = sql
        kind, words = classify(sql)
        if extended and self.status == "E" and kind not in ("commit", "rollback", "rollback-to"):
            raise PgError("25P02", "current transaction is aborted, commands ignored until end of transaction block")
        if extended and kind != "empty" and len(split_statements(sql)) > 1:
            raise PgError("42601", "cannot insert multiple commands into a prepared statement", reason="statements")
        prepared = Prepared(sql, kind, words, list(param_oids or []))
        if kind == "query":
            prepared.catalog = catalog_query(sql) is not None
            prepared.param_oids += [0] * (self._parameter_count(prepared) - len(prepared.param_oids))
            if not extended and not prepared.catalog and prepared.param_oids:
                # A simple query binds no values. The gateway refuses $1 itself on DuckDB and
                # Postgres, but MySQL and BigQuery would read it as a column name, so the refusal
                # is given here, in the gateway's words, on every database.
                raise PgError(REFUSAL_CODES["parameter"], PARAMETER_REFUSAL, reason="parameter")
            if not prepared.catalog and 0 in prepared.param_oids:
                found = self._parameter_types(prepared)
                prepared.param_oids = [oid or found.get(n, 0) for n, oid in enumerate(prepared.param_oids, start=1)]
        return prepared

    def _parameter_types(self, prepared: Prepared) -> dict[int, int]:
        """The type Postgres would give each parameter the client left untyped, where it can be told.

        A parameter compared with a served column takes the column's type, one in a cast the
        cast's type, one in LIMIT, OFFSET or FETCH bigint. pgjdbc sends a date with no type and its
        zone offset, which DuckDB refuses as text but reads as a date.
        """
        dialect = self._dialect(prepared)
        tree = self._parse(prepared.sql, dialect)
        if tree is None:
            return {}
        catalog = self.gateway.catalog
        # Resolve each SELECT independently. An alias or CTE in the inner
        # query must not overwrite the outer query's source with the same name.
        scopes = {id(scope.expression): scope for scope in traverse_scope(tree)}

        def column_type(column: exp.Column) -> int | None:
            if not isinstance(column.this, exp.Identifier):
                return None
            scope = scopes.get(id(column.find_ancestor(exp.Select)))
            qualifier = normalize(column.args["table"], dialect) if column.table else None
            candidates = []
            while scope is not None:
                for alias, source in scope.sources.items():
                    if qualifier and normalize(alias, dialect) != qualifier:
                        continue
                    if not isinstance(source, exp.Table):
                        # Derived columns may have different types from their inputs.
                        if qualifier:
                            return None
                        continue
                    table = catalog.resolve(source)
                    if table is None and qualifier:
                        return None
                    if table is not None:
                        candidates.append(table)
                if candidates or not qualifier:
                    break
                scope = scope.parent
            name = normalize(column.this, dialect)
            oids = {
                served_column_oid(catalog.dialect, c)
                for t in candidates for c in t.columns if normalize(c.name, dialect) == name
            } | {
                served_part_oid(catalog.dialect, c)
                for t in candidates for c in t.parts if normalize(c.part_name, dialect) == name
            }
            return oids.pop() if len(oids) == 1 else None

        found: dict[int, int] = {}
        for node in _parameters(tree, dialect):
            number, parent = _parameter_number(node), node.parent
            oid = None
            if isinstance(parent, exp.Cast):
                oid = _CAST_OIDS.get(parent.to.this)
            elif isinstance(parent, (exp.Limit, exp.Offset, exp.Fetch)):
                oid = 20
            elif isinstance(parent, _COMPARISONS):
                other = parent.expression if parent.this is node else parent.this
                oid = column_type(other) if isinstance(other, exp.Column) else None
            elif isinstance(parent, (exp.Between, exp.In)) and parent.this is not node and isinstance(parent.this, exp.Column):
                oid = column_type(parent.this)
            if oid is not None and 1 <= number <= len(prepared.param_oids) and not prepared.param_oids[number - 1]:
                if found.setdefault(number, oid) != oid:
                    raise PgError("42P08", f"inconsistent types deduced for parameter ${number}; specify its type")
        return found

    def _parameter_count(self, prepared: Prepared) -> int:
        dialect = self._dialect(prepared)
        tree = self._parse(prepared.sql, dialect)
        if tree is None:
            return 0
        return max((_parameter_number(node) for node in _parameters(tree, dialect)), default=0)

    def _dialect(self, prepared: Prepared) -> str:
        return "postgres" if prepared.catalog else self.gateway.catalog.dialect

    @staticmethod
    def _parse(sql: str, dialect: str):
        """The statement's tree, with each $1 the client can bind as a parameter node."""
        try:
            statements = parse_postgres(sql) if dialect == "postgres" else sqlglot.parse(sql, read=dialect)
        except (ParseError, TokenError):
            return None
        if len(statements) != 1:
            return None
        tree = statements[0]
        # MySQL and BigQuery have no $1 parameters, and their sqlglot dialects read $1 as a
        # column name (MySQL allows $ in names). A Postgres client means a parameter by it; a
        # column really named $1 is still reached quoted, as `$1`.
        for column in list(tree.find_all(exp.Column)):
            name = column.this
            if not column.table and isinstance(name, exp.Identifier) and not name.quoted:
                number = _DOLLAR_PARAMETER.fullmatch(name.this)
                if number:
                    column.replace(exp.Placeholder(this=number.group(1)))
        return tree

    def bind(
        self, prepared: Prepared, values: list[bytes | None], formats: list[int], *, describing: bool = False
    ) -> str:
        """The statement's SQL with each bound parameter written in as a literal; a Describe
        binds NULLs, each of its parameter's type where the database can cast to it."""
        self.in_hand = prepared.sql
        if len(values) != len(prepared.param_oids):
            raise PgError(
                "08P01",
                f"bind message supplies {len(values)} parameters, but prepared statement requires {len(prepared.param_oids)}",
            )
        if not values:
            return prepared.sql
        dialect = self._dialect(prepared)
        tree = self._parse(prepared.sql, dialect)
        if tree is None:
            return prepared.sql  # the gateway reports why it does not parse
        literals = []
        for number, (value, oid) in enumerate(zip(values, prepared.param_oids)):
            binary = (formats[number] if len(formats) > 1 else formats[0] if formats else 0) == 1
            try:
                literals.append(parameter_null(oid, dialect) if describing else parameter_literal(value, oid, binary, dialect))
            except BadParameter as error:
                raise PgError("22P02", f"parameter ${number + 1} ({type_name(oid or TEXT)}): {error}") from None
        for node in _parameters(tree, dialect):
            number = _parameter_number(node)
            if not 1 <= number <= len(literals):
                raise PgError("42P02", f"there is no parameter ${number}")
            node.replace(literals[number - 1].copy())
        return tree.sql(dialect=dialect)

    def run(self, prepared: Prepared, sql: str, *, max_rows: int | None = None) -> Outcome:
        """Run one statement; the caller sends its outcome or its PgError.

        ``max_rows`` 0 asks a query for its columns only, as a Describe does.
        """
        self.in_hand = sql
        if self.status == "E" and prepared.kind not in ("commit", "rollback", "rollback-to"):
            raise PgError("25P02", "current transaction is aborted, commands ignored until end of transaction block")
        try:
            if prepared.kind == "query":
                return self._query(prepared, sql, max_rows)
            return getattr(self, "_" + prepared.kind.replace("-", "_"))(prepared, sql)
        except PgError:
            self.fail()
            raise

    def fail(self) -> None:
        """An error inside a transaction block fails the block until it ends, as in Postgres."""
        if self.status == "T":
            self.status = "E"

    def describe(self, prepared: Prepared) -> list[tuple[str, int]] | None:
        """The columns a statement returns, for a Describe of the statement itself."""
        if prepared.kind == "show":
            return self._show_fields(prepared.words)
        if prepared.kind != "query":
            return None
        if prepared.fields is None:
            prepared.fields = self._columns(prepared)
        return prepared.fields

    def _columns(self, prepared: Prepared) -> list[tuple[str, int]]:
        # Only the database knows the columns: ask it with every parameter a NULL of its type
        # and LIMIT 0, so it reads no rows (and BigQuery stops at its free dry run).
        sql = self.bind(prepared, [None] * len(prepared.param_oids), [0], describing=True)
        return self.run(prepared, _without_rows(sql, self._dialect(prepared)), max_rows=0).fields

    def refused(self, error: PgError) -> None:
        """Write the audit line of a statement refused before any line was written for it."""
        if self.in_hand is None:
            return
        try:
            self._session(self.in_hand, Outcome(), refused=error.reason)
        except PgError:
            pass  # the gateway logged that it could not write the line; the client still gets the refusal

    # ---- queries ------------------------------------------------------------------------

    def _query(self, prepared: Prepared, sql: str, max_rows: int | None = None) -> Outcome:
        tree = catalog_query(sql) if prepared.catalog else None
        if tree is not None:
            return self._catalog(sql, tree)
        try:
            result = self.gateway.query(sql, TOOL_QUERY, self.client, max_rows=max_rows)
        except GatewayError as error:
            raise _gateway_error(error) from None
        finally:
            self.in_hand = None  # the gateway writes the line, whatever the outcome
        dialect = self.gateway.catalog.dialect
        # A run for columns only (max_rows 0) is a Describe, such as the one _columns makes
        # below: it announces the columns it finds rather than the ones announced before.
        described = prepared.fields if max_rows != 0 else None
        if described is not None and _fields(result, dialect, []) != described:
            # The client was told other columns, and reads these rows by them. A catalog read
            # can change a table under a prepared statement (a column added or dropped under
            # SELECT *, or a check that turns a column into tokens); Postgres then refuses the
            # statement in these words until it is prepared again, and pgjdbc prepares it again
            # when the error names this routine. A column whose type follows a parameter also
            # differs here, since a Describe binds every parameter as NULL and Execute binds
            # typed values, so only a Describe run again tells whether the columns changed.
            if self._columns(prepared) != described:
                raise PgError("0A000", "cached plan must not change result type", routine="RevalidateCachedQuery")
        return self._rows(result, dialect, described)

    def _catalog(self, sql: str, tree) -> Outcome:
        entry = Entry(TOOL_CATALOG, sql, self.client)
        try:
            result = self.copy.answer(tree, user=self.user, settings=self.settings, pid=self.pid)
        except CatalogError as error:
            self._record(entry)
            raise PgError("42P01" if "does not exist" in str(error) else "42601", str(error)) from None
        entry.outcome, entry.result = "ok", result
        self._record(entry)
        return self._rows(result, "duckdb", None)

    def _rows(self, result: Result, dialect: str, described: list[tuple[str, int]] | None) -> Outcome:
        """The outcome of a query; ``described`` is what a Describe of its statement announced."""
        fields = _fields(result, dialect, result.rows) if described is None else described
        outcome = Outcome(f"SELECT {len(result.rows)}", fields, result.rows)
        if result.truncated:
            outcome.notices.append(Notice(
                "WARNING", "01000",
                f"pseudogate cut the result at {len(result.rows)} rows; add filters, GROUP BY or a LIMIT to read fewer",
            ))
        if result.searched:
            phi = self.gateway.phi is not None
            outcome.notices.append(Notice("NOTICE", "00000", search_note(result.searched, phi=phi)))
        return outcome

    def _record(self, entry: Entry) -> None:
        self.in_hand = None
        try:
            self.gateway.record(entry)
        except GatewayError as error:
            raise _gateway_error(error) from None

    def _session(self, sql: str, outcome: Outcome, *, refused: str | None = None) -> Outcome:
        entry = Entry(TOOL_SESSION, sql, self.client)
        entry.outcome, entry.reason = ("refused", refused) if refused else ("ok", None)
        self._record(entry)
        return outcome

    # ---- transaction control ------------------------------------------------------------

    def _empty(self, prepared: Prepared, sql: str) -> Outcome:
        return Outcome(empty=True)

    def _begin(self, prepared: Prepared, sql: str) -> Outcome:
        modes = prepared.words[1:]
        if modes and modes[0] in _TRANSACTION_WORDS:
            modes = modes[1:]
        read_write = _check_modes(modes)
        if read_write:
            self._session(sql, Outcome(), refused="read-only")
            raise PgError("25006", "pseudogate is read-only: a transaction cannot be READ WRITE.")
        outcome = Outcome("BEGIN")
        if self.status == "T":
            outcome.notices.append(Notice("WARNING", "25001", "there is already a transaction in progress"))
        self.status = "T"
        return self._session(sql, outcome)

    def _commit(self, prepared: Prepared, sql: str) -> Outcome:
        chain = _chain(prepared.words[1:])
        outcome = Outcome("ROLLBACK" if self.status == "E" else "COMMIT")
        if self.status == "I":
            outcome.notices.append(Notice("WARNING", "25P01", "there is no transaction in progress"))
        self._end(chain)
        return self._session(sql, outcome)

    def _rollback(self, prepared: Prepared, sql: str) -> Outcome:
        chain = _chain(prepared.words[1:])
        outcome = Outcome("ROLLBACK")
        if self.status == "I":
            outcome.notices.append(Notice("WARNING", "25P01", "there is no transaction in progress"))
        self._end(chain)
        return self._session(sql, outcome)

    def _end(self, chain: bool) -> None:
        self.savepoints.clear()
        self.status = "T" if chain and self.status != "I" else "I"
        if self.status == "I":
            self.portals.clear()

    def _rollback_to(self, prepared: Prepared, sql: str) -> Outcome:
        name = _savepoint_name(prepared.words[prepared.words.index("TO") + 1:])
        if self.status == "I":
            raise PgError("25P01", "ROLLBACK TO SAVEPOINT can only be used in transaction blocks")
        if name not in self.savepoints:
            raise PgError("3B001", f'savepoint "{name}" does not exist')
        del self.savepoints[len(self.savepoints) - self.savepoints[::-1].index(name):]
        self.status = "T"
        return self._session(sql, Outcome("ROLLBACK"))

    def _savepoint(self, prepared: Prepared, sql: str) -> Outcome:
        name = _savepoint_name(prepared.words[1:], keyword=False)
        if self.status == "I":
            raise PgError("25P01", "SAVEPOINT can only be used in transaction blocks")
        self.savepoints.append(name)
        return self._session(sql, Outcome("SAVEPOINT"))

    def _release(self, prepared: Prepared, sql: str) -> Outcome:
        name = _savepoint_name(prepared.words[1:])
        if self.status == "I":
            raise PgError("25P01", "RELEASE SAVEPOINT can only be used in transaction blocks")
        if name not in self.savepoints:
            raise PgError("3B001", f'savepoint "{name}" does not exist')
        del self.savepoints[len(self.savepoints) - 1 - self.savepoints[::-1].index(name):]
        return self._session(sql, Outcome("RELEASE"))

    def _set_transaction(self, prepared: Prepared, sql: str) -> Outcome:
        # JDBC drivers send these to set an isolation level or read-only mode. The modes are
        # accepted and ignored as BEGIN's are: each statement is read on its own.
        if _check_modes(_transaction_modes(prepared.words)):
            self._session(sql, Outcome(), refused="read-only")
            raise PgError("25006", "pseudogate is read-only: a transaction cannot be READ WRITE.")
        outcome = Outcome("SET")
        if prepared.words[1] == "TRANSACTION" and self.status == "I":
            outcome.notices.append(Notice("WARNING", "25P01", "SET TRANSACTION can only be used in transaction blocks"))
        return self._session(sql, outcome)

    # ---- settings -----------------------------------------------------------------------

    def _set(self, prepared: Prepared, sql: str) -> Outcome:
        name, value = _setting(prepared.words)
        if name == "client_encoding" and value.lower() not in UTF8_NAMES:
            raise PgError("22023", "pseudogate sends text as UTF8 only; set client_encoding to UTF8")
        if name == "client_encoding":
            value = "UTF8"
        if name == "extra_float_digits":
            try:
                if not -15 <= int(value) <= 3:
                    raise ValueError
            except ValueError:
                raise PgError("22023", f'invalid value for parameter "extra_float_digits": "{value}"') from None
        self.settings[name] = value
        outcome = Outcome("SET")
        if name in self.REPORTED:
            outcome.changed[self.REPORTED[name]] = value
        return self._session(sql, outcome)

    def _show_name(self, words: list[str]) -> str:
        return " ".join(_name(w) for w in words[1:]) if len(words) > 1 else ""

    def _show_key(self, words: list[str]) -> str:
        name = self._show_name(words)
        key = {"time zone": "timezone", "transaction isolation level": "transaction_isolation"}.get(name, name)
        if key != "all" and key not in self.settings:
            raise PgError("42704", f'unrecognized configuration parameter "{name}"')
        return key

    def _show_fields(self, words: list[str]) -> list[tuple[str, int]]:
        key = self._show_key(words)
        if key == "all":
            return [("name", TEXT), ("setting", TEXT), ("description", TEXT)]
        return [(self.REPORTED.get(key, key), TEXT)]

    def _show(self, prepared: Prepared, sql: str) -> Outcome:
        key = self._show_key(prepared.words)
        if key == "all":
            rows = [(name, value, "") for name, value in sorted(self.settings.items())]
        else:
            rows = [(self.settings[key],)]
        return self._session(sql, Outcome("SHOW", self._show_fields(prepared.words), rows))

    def _reset(self, prepared: Prepared, sql: str) -> Outcome:
        name = self._show_name(prepared.words)
        outcome = Outcome("RESET")
        for key in SETTABLE if name == "all" else {name} & SETTABLE:
            if self.settings[key] != self._defaults[key]:
                self.settings[key] = self._defaults[key]
                if key in self.REPORTED:
                    outcome.changed[self.REPORTED[key]] = self.settings[key]
        return self._session(sql, outcome)

    def _discard(self, prepared: Prepared, sql: str) -> Outcome:
        what = prepared.words[1] if len(prepared.words) > 1 else ""
        if what == "ALL":
            if self.status != "I":
                raise PgError("25001", "DISCARD ALL cannot run inside a transaction block")
            self.statements.clear()
            self.portals.clear()
            outcome = Outcome("DISCARD ALL")
            for key in SETTABLE:
                if self.settings[key] != self._defaults[key]:
                    self.settings[key] = self._defaults[key]
                    if key in self.REPORTED:
                        outcome.changed[self.REPORTED[key]] = self.settings[key]
            return self._session(sql, outcome)
        if what in ("PLANS", "SEQUENCES", "TEMP", "TEMPORARY"):
            return self._session(sql, Outcome("DISCARD " + ("TEMP" if what == "TEMPORARY" else what)))
        raise PgError("42601", f'syntax error at or near "{what or "end of input"}"')

    def _deallocate(self, prepared: Prepared, sql: str) -> Outcome:
        rest = prepared.words[1:]
        if rest and rest[0] == "PREPARE":
            rest = rest[1:]
        if len(rest) != 1:
            raise PgError("42601", "DEALLOCATE takes one statement name or ALL")
        if rest[0] == "ALL":
            self.statements.clear()
            return self._session(sql, Outcome("DEALLOCATE ALL"))
        name = _name(rest[0])
        if name not in self.statements:
            raise PgError("26000", f'prepared statement "{name}" does not exist')
        del self.statements[name]
        return self._session(sql, Outcome("DEALLOCATE"))


def _fields(result: Result, dialect: str, rows: list[tuple]) -> list[tuple[str, int]]:
    """(name, type oid) of each result column, each type checked against its values in ``rows``.

    A Describe reads no rows, so with ``rows`` empty this is what a Describe of the statement
    announces for the same result columns: it equals what one announced before only while the
    statement's columns and their types are unchanged, and while no parameter typed at Execute
    sets a column's type, as in ``SELECT total * $1``, which a Describe binds as NULL.
    """
    types = result.types or [None] * len(result.columns)
    fields = []
    for i, name in enumerate(result.columns):
        oid = column_oid(dialect, types[i], [row[i] for row in rows])
        if (result.cleaned is None or i in result.cleaned) and _cleaned_as_text(oid):
            oid = TEXT
        fields.append((name, oid))
    return fields


def _cleaned_as_text(oid: int) -> bool:
    """Whether PHI mode's cleaner hands back text for a column of this type: it cleans strings and
    writes bytes, JSON, arrays and structs as JSON text, and passes numbers, booleans, dates,
    times and intervals as they are.

    A Describe reads no rows, so the type alone has to say it, as the catalog copy does.
    """
    return oid in ARRAYS or SCALARS[oid].category not in ("N", "B", "D", "T")


def _without_rows(sql: str, dialect: str) -> str:
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except (ParseError, TokenError):
        return sql
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        return sql
    tree = statements[0]
    tree.set("limit", exp.Limit(expression=exp.Literal.number(0)))
    return tree.sql(dialect=dialect)


_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ)
_TYPE = exp.DataType.Type
_CAST_OIDS = {
    _TYPE.BOOLEAN: 16, _TYPE.SMALLINT: 21, _TYPE.INT: 23, _TYPE.BIGINT: 20, _TYPE.FLOAT: 700, _TYPE.DOUBLE: 701,
    _TYPE.DECIMAL: 1700, _TYPE.TEXT: TEXT, _TYPE.VARCHAR: 1043, _TYPE.CHAR: 1042, _TYPE.DATE: 1082,
    _TYPE.TIME: 1083, _TYPE.TIMESTAMP: 1114, _TYPE.TIMESTAMPNTZ: 1114, _TYPE.DATETIME: 1114,
    _TYPE.TIMESTAMPTZ: 1184, _TYPE.TIMESTAMPLTZ: 1184, _TYPE.INTERVAL: 1186, _TYPE.UUID: 2950,
    _TYPE.JSON: 114, _TYPE.JSONB: 3802,
}


_DOLLAR_PARAMETER = re.compile(r"\$([0-9]+)")


def _parameters(tree: exp.Expression, dialect: str) -> list[exp.Expression]:
    """The nodes a client's bound values fill.

    In MySQL @name is a user variable, not a parameter: it goes to the gateway, which refuses it
    with the reason run_query gives.
    """
    return [
        node for node in tree.find_all(exp.Parameter, exp.Placeholder)
        if not (dialect == "mysql" and isinstance(node, exp.Parameter))
    ]


def _parameter_number(node: exp.Expression) -> int:
    value = node.this
    if isinstance(value, exp.Literal):
        value = value.this
    try:
        return int(str(value))
    except (TypeError, ValueError):
        raise PgError("0A000", "only numbered parameters such as $1 are accepted") from None


def _check_modes(modes: list[str]) -> bool:
    """Whether the transaction modes ask for READ WRITE; any other mode is accepted and ignored."""
    read_write = False
    i = 0
    while i < len(modes):
        word = modes[i]
        if word == ",":
            i += 1
        elif modes[i:i + 2] == ["ISOLATION", "LEVEL"]:
            for level in _ISOLATION_LEVELS:
                if tuple(modes[i + 2:i + 2 + len(level)]) == level:
                    i += 2 + len(level)
                    break
            else:
                raise PgError("42601", f'syntax error at or near "{modes[i + 2] if i + 2 < len(modes) else "end of input"}"')
        elif modes[i:i + 2] == ["READ", "ONLY"]:
            i += 2
        elif modes[i:i + 2] == ["READ", "WRITE"]:
            read_write = True
            i += 2
        elif word == "DEFERRABLE":
            i += 1
        elif modes[i:i + 2] == ["NOT", "DEFERRABLE"]:
            i += 2
        else:
            raise PgError("42601", f'syntax error at or near "{word}"')
    return read_write


def _chain(words: list[str]) -> bool:
    if words and words[0] in _TRANSACTION_WORDS:
        words = words[1:]
    if not words:
        return False
    if words in (["AND", "CHAIN"], ["AND", "NO", "CHAIN"]):
        return words == ["AND", "CHAIN"]
    raise PgError("42601", f'syntax error at or near "{words[0]}"')


def _savepoint_name(words: list[str], keyword: bool = True) -> str:
    if keyword and words and words[0] == "SAVEPOINT":
        words = words[1:]
    if len(words) != 1:
        raise PgError("42601", "expected one savepoint name")
    return _name(words[0])


def _gateway_error(error: GatewayError) -> PgError:
    message = str(error)
    for hint, endpoint_hint in ENDPOINT_HINTS.items():
        message = message.replace(hint, endpoint_hint)
    if error.reason:
        code = REFUSAL_CODES.get(error.reason, REFUSED)
    else:
        code = error.sqlstate or "XX000"
    return PgError(code, message, shown=error.shown)


def encode_fields(fields: list[tuple[str, int]], formats: list[int]) -> list[tuple[str, int, int, int]]:
    """(name, type oid, type length, format) for a RowDescription."""
    described = []
    for i, (name, oid) in enumerate(fields):
        scalar = SCALARS.get(oid)
        length = scalar.length if scalar and oid not in ARRAYS else -1
        described.append((name, oid, length, _format(formats, i, len(fields))))
    return described


def _format(formats: list[int], i: int, count: int) -> int:
    if not formats:
        return 0
    if len(formats) == 1:
        return formats[0]
    if len(formats) != count:
        raise PgError("08P01", f"bind message has {len(formats)} result formats but query has {count} columns")
    return formats[i]

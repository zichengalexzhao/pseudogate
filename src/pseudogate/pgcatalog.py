"""What a Postgres client sees when it reads the catalog: the served tables and nothing else.

Clients list tables and columns through pg_catalog and information_schema (psql's \\dt and
\\d, ORMs, notebooks). The Postgres endpoint answers those queries from a copy of the
catalog kept in an in-memory DuckDB database: the relations in ``pgcatalog_columns``, with
one row for each served schema, table and column, and the built-in types. The copy holds
no row of data, no other table and no connection to the served database, so a catalog
query cannot read past what list_tables shows, however it is written. Its DuckDB has file
access off, like the gateway's.

A catalog reload (refresh.Refresh) can replace the gateway's catalog while clients are
connected, so the copy is filled again before the next catalog query that finds the served
tables changed; a query already running reads the copy as it was when it began. A table or
column the copy has not listed yet stays out of it while its table waits for its value check,
so a client sees it only typed as it comes back. A dropped one leaves at once.

A query goes to the copy only when every table it reads is one of those catalog relations;
a query that mixes them with served tables, or reads a catalog relation the copy lacks
(pg_stats, pg_largeobject, ...), goes to the gateway, which refuses it as an unknown table.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import replace

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType

from . import parts as part_rules
from . import phi as phi_rules
from .backends import Result
from .catalog import Catalog, Column, Table, ascii_lower
from .freetext import PATTERN_FINDS
from .pgcatalog_columns import COLUMNS
from .pgtypes import ARRAYS, BUILTIN, SCALARS, TEXT, database_oid
from .rewrite import _is_cte_reference

OWNER = "pseudogate"  # the role that owns every served table in the copy
OWNER_OID = 10
CATALOG_ROW_CAP = 10_000
CATALOG_TIMEOUT_SECONDS = 10

# Schemas of the copy: DuckDB keeps the names pg_catalog and information_schema for itself.
COPY_SCHEMAS = {"pg_catalog": "pgcat", "information_schema": "pginfo"}
_NAMESPACE_OIDS = {"pg_catalog": 11, "information_schema": 13000}
_DATABASE_OID = 16384
_FIRST_OID = 16385
_PG_CLASS_OID = 1259  # pg_description.classoid for tables and columns
# Catalog tables a query names as 'pg_class'::regclass to match pg_description.classoid (as
# Metabase does for table descriptions): their oids, the same in every PostgreSQL version.
_CATALOG_TABLE_OIDS = {
    "pg_class": _PG_CLASS_OID, "pg_type": 1247, "pg_proc": 1255, "pg_attribute": 1249,
    "pg_namespace": 2615, "pg_constraint": 2606,
}
_TEXT_LIKE = {18, 19, 25, 1042, 1043}
_DEFAULT_COLLATION = 100

_COPY_TYPES = {
    "oid": "BIGINT", "regproc": "BIGINT", "regtype": "BIGINT", "regclass": "BIGINT", "xid": "BIGINT",
    "name": "VARCHAR", "text": "VARCHAR", '"char"': "VARCHAR", "pg_node_tree": "VARCHAR",
    "sql_identifier": "VARCHAR", "character_data": "VARCHAR", "yes_or_no": "VARCHAR",
    "boolean": "BOOLEAN", "smallint": "SMALLINT", "integer": "INTEGER", "bigint": "BIGINT",
    "real": "REAL", "cardinal_number": "INTEGER", "timestamp with time zone": "TIMESTAMPTZ",
    "time_stamp": "TIMESTAMPTZ", "bytea": "BLOB", "text[]": "VARCHAR[]", "aclitem[]": "VARCHAR[]",
    '"char"[]': "VARCHAR[]", "anyarray": "VARCHAR[]", "oid[]": "BIGINT[]", "oidvector": "BIGINT[]",
    "int2vector": "SMALLINT[]", "smallint[]": "SMALLINT[]",
}


def _relations() -> dict[tuple[str, str], list[tuple[str, str]]]:
    relations = {}
    for entry in re.sub(r"\n\s+", " ", COLUMNS).strip().splitlines():
        name, columns = entry.split(": ", 1)
        schema, relation = name.split(".")
        relations[(schema, relation)] = [tuple(column.split(" ", 1)) for column in columns.split(", ")]
    return relations


RELATIONS = _relations()
CATALOG_NAMES = {schema: {r for s, r in RELATIONS if s == schema} for schema in COPY_SCHEMAS}

# Set-returning functions a catalog query may read from (psql's \d uses them).
TABLE_FUNCTIONS = (exp.Explode, exp.Unnest, exp.ExplodingGenerateSeries, exp.GenerateSeries)
# Catalog functions read as tables, with the columns they return; the copy returns no rows.
EMPTY_TABLE_FUNCTIONS = {
    "pg_available_extensions": ("name", "default_version", "comment"),
    "pg_available_extension_versions": ("name", "version", "installed", "superuser", "trusted",
                                        "relocatable", "schema", "requires", "comment"),
}
# A query without tables that calls one of these asks about the session or the server.
SESSION_NODES = (
    exp.CurrentDatabase, exp.CurrentCatalog, exp.CurrentSchema, exp.CurrentSchemas,
    exp.CurrentVersion, exp.CurrentUser, exp.SessionUser,
)
SESSION_WORDS = {"user", "current_role", "current_user", "session_user", "current_catalog"}
# PostgreSQL functions the copy defines, as pgfn_<name> macros.
MACROS = {
    "pg_get_userbyid", "pg_table_is_visible", "pg_type_is_visible", "pg_function_is_visible",
    "pg_collation_is_visible", "pg_conversion_is_visible", "pg_opclass_is_visible",
    "pg_operator_is_visible", "pg_ts_config_is_visible", "format_type", "obj_description",
    "col_description", "shobj_description", "pg_get_expr", "pg_get_indexdef",
    "pg_get_constraintdef", "pg_get_viewdef", "pg_get_triggerdef", "pg_get_ruledef",
    "pg_get_statisticsobjdef_columns", "pg_get_function_arguments", "pg_get_function_result",
    "pg_get_function_identity_arguments", "pg_get_partkeydef", "pg_get_serial_sequence",
    "pg_relation_is_publishable", "pg_encoding_to_char", "pg_database_size", "pg_table_size",
    "pg_relation_size", "pg_total_relation_size", "pg_indexes_size", "has_table_privilege",
    "has_schema_privilege", "has_database_privilege", "has_column_privilege",
    "has_any_column_privilege", "has_function_privilege", "has_sequence_privilege",
    "pg_has_role", "to_regclass", "to_regtype", "to_regnamespace", "quote_ident",
    "array_upper", "array_lower", "pg_is_in_recovery", "pg_tablespace_location",
    "pg_partition_ancestors", "pg_partition_root", "_pg_expandarray",
}
# The functions information_schema itself defines that a catalog query may call: pgjdbc's
# getPrimaryKeys and getIndexInfo call information_schema._pg_expandarray.
INFORMATION_SCHEMA_FUNCTIONS = {"_pg_expandarray"}
_SESSION_FUNCTIONS = {"current_setting", "pg_backend_pid", "inet_server_addr", "inet_server_port", "inet_client_addr", "inet_client_port"}
CATALOG_FUNCTIONS = MACROS | _SESSION_FUNCTIONS | {"version", "current_database", "current_schema", "current_schemas"}

_OPERATORS = {
    "~": exp.RegexpLike, "~*": exp.RegexpILike, "~~": exp.Like, "~~*": exp.ILike,
    "=": exp.EQ, "<>": exp.NEQ, "!=": exp.NEQ, "<": exp.LT, "<=": exp.LTE, ">": exp.GT, ">=": exp.GTE,
    "||": exp.DPipe,
}
_NEGATED_OPERATORS = {"!~": exp.RegexpLike, "!~*": exp.RegexpILike, "!~~": exp.Like, "!~~*": exp.ILike}


class CatalogError(Exception):
    """A catalog query the copy cannot answer, worded for the client."""


def parse_postgres(sql: str) -> list[exp.Expression]:
    """The statements as Postgres reads them; raises ParseError or TokenError."""
    try:
        return [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except ParseError:
        labelled = _quote_keyword_labels(sql)
        if labelled == sql:
            raise
        return [s for s in sqlglot.parse(labelled, read="postgres") if s is not None]


# Postgres takes any keyword as a column label after AS, and Metabase's table-privileges
# query names its columns select, insert, update and delete; sqlglot refuses AS SELECT.
_LABEL_KEYWORDS = {TokenType.SELECT, TokenType.NOT}
_AFTER_LABEL = {TokenType.COMMA, TokenType.R_PAREN, TokenType.FROM, TokenType.SEMICOLON}


def _quote_keyword_labels(sql: str) -> str:
    """The SQL with a keyword written as a column label after AS quoted, as Postgres folds it."""
    try:
        tokens = sqlglot.tokenize(sql, read="postgres")
    except TokenError:
        return sql
    parts, done = [], 0
    for i in range(1, len(tokens)):
        token, after = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else None
        if (
            tokens[i - 1].token_type == TokenType.ALIAS
            and token.token_type in _LABEL_KEYWORDS
            and (after is None or after.token_type in _AFTER_LABEL)
        ):
            parts += [sql[done:token.start], '"' + token.text.lower() + '"']
            done = token.end + 1
    return "".join(parts) + sql[done:]


def catalog_query(sql: str) -> exp.Query | None:
    """The parsed query when it reads only the PostgreSQL catalog, else None (for the gateway)."""
    try:
        statements = parse_postgres(sql)
    except (ParseError, TokenError):
        return None
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        return None
    tree = statements[0]
    relations = 0
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            if isinstance(table.this, TABLE_FUNCTIONS) or _empty_table_function(table) is not None:
                continue
            return None
        if _is_cte_reference(table, "postgres"):
            continue
        if _catalog_schema(table) is None:
            return None
        relations += 1
    if relations:
        return tree
    for node in tree.walk():
        if isinstance(node, SESSION_NODES):
            return tree
        if isinstance(node, exp.Anonymous) and ascii_lower(node.name) in CATALOG_FUNCTIONS:
            return tree
        if isinstance(node, exp.Column) and not node.table and _session_word(node):
            return tree
    return None


def _empty_table_function(table: exp.Table) -> tuple[str, ...] | None:
    function = table.this
    if not isinstance(function, exp.Anonymous) or function.expressions:
        return None
    db = table.args.get("db")
    if db is not None and not (isinstance(db, exp.Identifier) and _folded(db) == "pg_catalog"):
        return None
    return EMPTY_TABLE_FUNCTIONS.get(ascii_lower(function.name))


def _catalog_schema(table: exp.Table) -> str | None:
    """pg_catalog or information_schema when the table names one of the copy's relations."""
    if table.args.get("catalog") is not None:
        return None
    name = _folded(table.this)
    db = table.args.get("db")
    if db is None:
        # pg_catalog is searched first whatever the search path; information_schema is not searched.
        return "pg_catalog" if name in CATALOG_NAMES["pg_catalog"] else None
    schema = _folded(db) if isinstance(db, exp.Identifier) else None
    if schema in CATALOG_NAMES and name in CATALOG_NAMES[schema]:
        return schema
    return None


def _folded(identifier: exp.Identifier) -> str:
    return identifier.this if identifier.args.get("quoted") else ascii_lower(identifier.this)


def _session_word(column: exp.Column) -> bool:
    identifier = column.this
    return isinstance(identifier, exp.Identifier) and not identifier.args.get("quoted") and ascii_lower(identifier.this) in SESSION_WORDS


class CatalogCopy:
    """The catalog relations, filled for the served tables, in an in-memory DuckDB database.

    ``catalog`` returns the catalog the gateway serves now, and ``waiting`` the display names of
    the tables whose value check has not ended (ValueScan.waiting).
    """

    def __init__(
        self,
        catalog: Callable[[], Catalog],
        *,
        waiting: Callable[[], frozenset[str]] = frozenset,
        dialect: str,
        database: str,
        version: str,
        phi: phi_rules.Mode | None = None,
        names_in_text: bool = True,
    ):
        self._catalog = catalog
        self._waiting = waiting
        self.dialect = dialect
        self.database = database
        self.version = version
        self.phi = phi  # PHI mode: columns are listed as PHI mode serves them
        self.names_in_text = names_in_text  # False when fixed patterns clean text, without the presidio extra
        self._lock = threading.Lock()
        self._con = duckdb.connect(
            ":memory:",
            config={
                "enable_external_access": False,
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
                "memory_limit": "256MB",
                "threads": 1,
                "lock_configuration": True,
            },
        )
        for schema in COPY_SCHEMAS.values():
            self._con.execute(f"CREATE SCHEMA {schema}")
        for (schema, relation), columns in RELATIONS.items():
            body = ", ".join(f'"{name}" {_COPY_TYPES[pg_type]}' for name, pg_type in columns)
            self._con.execute(f'CREATE TABLE {COPY_SCHEMAS[schema]}."{relation}" ({body})')
        self._con.execute("CREATE TABLE pgcat.pseudogate_visible (oid BIGINT, qualified VARCHAR, visible BOOLEAN)")
        self._create_macros()
        self._shape = None
        # (schema, table) -> the (name, type) of each column the copy listed when last filled;
        # None until the first fill.
        self._shown: dict[tuple[str, str], set[tuple[str, str]]] | None = None
        self._oids = _Oids()
        self._fill()

    @property
    def schemas(self) -> list[str]:
        return list(self._catalog().search_schemas)

    def _listed(self) -> Catalog:
        """The served catalog as the copy lists it now.

        While a table waits for its value check, only the columns the copy listed before are
        listed, and a table it never listed is left out: a reload queues a new table or column
        for that check, which decides what it comes back as, and a query on its table waits for
        it. The first fill, at startup, lists every table, as list_tables names the tables the
        startup scan is still checking.
        """
        # The catalog first, then which tables wait, as the gateway reads them: a reload queues
        # a new table for its check before it replaces the catalog, so a new table this catalog
        # holds unchecked is among those read here.
        catalog = self._catalog()
        waiting = self._waiting()
        shown = self._shown
        if shown is None or not waiting:
            return catalog
        tables = []
        for table in catalog.tables:
            if table.display_name not in waiting:
                tables.append(table)
            elif (table.schema, table.name) in shown:
                listed = shown[(table.schema, table.name)]
                tables.append(replace(table, columns=[c for c in table.columns if (c.name, c.type) in listed]))
        return Catalog(catalog.dialect, tables, search_schemas=catalog.search_schemas, database=catalog.database)

    def _shape_now(self, catalog: Catalog):
        # Every field a row is made from, so the copy is filled again when a reload changes the
        # tables or a value check ends or changes a column, and when the birth-year cutoff PHI
        # mode's descriptions name moves on the first of January.
        cutoff = self.phi.cutoff() if self.phi else None
        return cutoff, tuple(
            (t.schema, t.name, tuple((c.name, c.type, c.kind, c.clean_text, c.change, c.why, c.description, c.part) for c in t.columns))
            for t in catalog.tables
        )

    def _fill(self) -> None:
        """Write the rows for the tables listed now, when they differ from the rows written last."""
        listed = self._listed()
        shape = self._shape_now(listed)
        if shape == self._shape:
            return
        con = self._con
        con.execute("BEGIN")
        for (schema, relation) in RELATIONS:
            con.execute(f'DELETE FROM {COPY_SCHEMAS[schema]}."{relation}"')
        con.execute("DELETE FROM pgcat.pseudogate_visible")
        rows = _CatalogRows(listed, self.dialect, self.database, shape[0], self._oids, self.names_in_text)
        for (schema, relation), filled in rows.tables().items():
            columns = [name for name, _ in RELATIONS[(schema, relation)]]
            for row in filled:
                unknown = set(row) - set(columns)
                assert not unknown, f"{relation} has no columns {unknown}"
                names = [c for c in columns if c in row]
                con.execute(
                    f'INSERT INTO {COPY_SCHEMAS[schema]}."{relation}" ({", ".join(chr(34) + n + chr(34) for n in names)}) '
                    f'VALUES ({", ".join("?" for _ in names)})',
                    [row[n] for n in names],
                )
        for oid, qualified, visible in rows.visibility:
            con.execute("INSERT INTO pgcat.pseudogate_visible VALUES (?, ?, ?)", [oid, qualified, visible])
        con.execute("COMMIT")
        self._shape = shape
        self._shown = {(t.schema, t.name): {(c.name, c.type) for c in _served_columns(t)} for t in listed.tables}

    def _fill_settings(self, settings: dict[str, str]) -> None:
        """pg_settings as this session sees it, as SHOW and current_setting() do.

        pgjdbc's getIndexInfo reads max_index_keys from it and fails when the row is missing.
        """
        con = self._con
        con.execute("BEGIN")
        con.execute(f'DELETE FROM {COPY_SCHEMAS["pg_catalog"]}."pg_settings"')
        con.executemany(
            f'INSERT INTO {COPY_SCHEMAS["pg_catalog"]}."pg_settings" (name, setting, vartype, source, pending_restart) '
            "VALUES (?, ?, 'string', 'session', false)",
            sorted(settings.items()),
        )
        con.execute("COMMIT")

    def _create_macros(self) -> None:
        none = "NULL::VARCHAR"
        definitions = {
            # First: the macros after it call it.
            "pseudogate_unquote": [("s", "regexp_replace(s, '\"', '', 'g')")],
            "pg_get_userbyid": [("r", f"CASE WHEN r = {OWNER_OID} THEN '{OWNER}' ELSE 'unknown (OID=' || r || ')' END")],
            "pg_table_is_visible": [("o", "coalesce((SELECT visible FROM pgcat.pseudogate_visible v WHERE v.oid = o), false)")],
            "format_type": [("t", "m", "(SELECT pseudogate_sql FROM pgcat.pseudogate_types WHERE oid = t)")],
            "obj_description": [
                ("o", "(SELECT description FROM pgcat.pg_description WHERE objoid = o AND objsubid = 0)"),
                ("o", "c", "(SELECT description FROM pgcat.pg_description WHERE objoid = o AND objsubid = 0)"),
            ],
            "col_description": [("o", "n", "(SELECT description FROM pgcat.pg_description WHERE objoid = o AND objsubid = n)")],
            "shobj_description": [("o", "c", none)],
            "pg_encoding_to_char": [("e", "'UTF8'")],
            "pg_relation_is_publishable": [("o", "false")],
            "pg_is_in_recovery": [("false",)],
            # No served table is a partition, so a table is its own root and only ancestor.
            "pg_partition_ancestors": [("o", "TRY_CAST(o AS BIGINT)")],
            "pg_partition_root": [("o", "TRY_CAST(o AS BIGINT)")],
            # Set-returning, as in Postgres: one (x, n) row per element, n counting from 1. Two
            # unnests of one length pair up row by row; a lambda would need DuckDB 1.3 or later.
            "_pg_expandarray": [("a", "{'x': unnest(a), 'n': unnest(range(1, len(a) + 1))}")],
            "quote_ident": [("s", "CASE WHEN regexp_full_match(s, '[a-z_][a-z0-9_$]*') THEN s ELSE '\"' || replace(s, '\"', '\"\"') || '\"' END")],
            "array_upper": [("a", "d", "CASE WHEN d = 1 AND len(a) > 0 THEN len(a) END")],
            "array_lower": [("a", "d", "CASE WHEN d = 1 AND len(a) > 0 THEN 1 END")],
            "to_regclass": [("s", "(SELECT oid FROM pgcat.pseudogate_visible WHERE qualified = pgfn_pseudogate_unquote(s) OR (visible AND split_part(qualified, '.', 2) = pgfn_pseudogate_unquote(s)) LIMIT 1)")],
            "to_regtype": [("s", "(SELECT oid FROM pgcat.pseudogate_types WHERE typname = lower(s) OR pseudogate_sql = lower(s) LIMIT 1)")],
            "to_regnamespace": [("s", "(SELECT oid FROM pgcat.pg_namespace WHERE nspname = pgfn_pseudogate_unquote(s))")],
            "regclass": [("o", "(SELECT CASE WHEN visible THEN split_part(qualified, '.', 2) ELSE qualified END FROM pgcat.pseudogate_visible WHERE oid = o)")],
            "regnamespace": [("o", "(SELECT nspname FROM pgcat.pg_namespace WHERE oid = o)")],
        }
        for name in ("pg_type_is_visible", "pg_function_is_visible", "pg_collation_is_visible", "pg_conversion_is_visible",
                     "pg_opclass_is_visible", "pg_operator_is_visible", "pg_ts_config_is_visible"):
            definitions[name] = [("o", "true")]
        for name in ("pg_get_expr", "pg_get_indexdef", "pg_get_constraintdef", "pg_get_viewdef", "pg_get_triggerdef",
                     "pg_get_ruledef", "pg_get_statisticsobjdef_columns", "pg_get_function_arguments",
                     "pg_get_function_result", "pg_get_function_identity_arguments", "pg_get_partkeydef",
                     "pg_get_serial_sequence", "pg_tablespace_location"):
            definitions[name] = [("a", none), ("a", "b", none), ("a", "b", "c", none)]
        for name in ("pg_database_size", "pg_table_size", "pg_relation_size", "pg_total_relation_size", "pg_indexes_size"):
            definitions[name] = [("a", "NULL::BIGINT"), ("a", "b", "NULL::BIGINT")]
        # Privileges: the served objects can be read, and nothing can be written.
        reads = "upper(p) SIMILAR TO '.*(SELECT|USAGE|CONNECT|MEMBER).*' AND upper(p) NOT SIMILAR TO '.*(INSERT|UPDATE|DELETE|TRUNCATE|CREATE|TEMP|REFERENCES|TRIGGER).*'"
        for name in ("has_table_privilege", "has_schema_privilege", "has_database_privilege", "has_any_column_privilege",
                     "has_function_privilege", "has_sequence_privilege"):
            definitions[name] = [("o", "p", reads), ("u", "o", "p", reads)]
        definitions["has_column_privilege"] = [("o", "c", "p", reads), ("u", "o", "c", "p", reads)]
        definitions["pg_has_role"] = [("r", "p", f"r = '{OWNER}'"), ("u", "r", "p", f"r = '{OWNER}'")]
        self._con.execute(
            "CREATE TABLE pgcat.pseudogate_types (oid BIGINT, typname VARCHAR, pseudogate_sql VARCHAR)"
        )
        for oid, name, sql in _type_rows():
            self._con.execute("INSERT INTO pgcat.pseudogate_types VALUES (?, ?, ?)", [oid, name, sql])
        for name, overloads in definitions.items():
            bodies = ", ".join(f"({', '.join(o[:-1])}) AS {o[-1]}" for o in overloads)
            self._con.execute(f"CREATE MACRO pgfn_{name} {bodies}")

    def answer(self, tree: exp.Query, *, user: str, settings: dict[str, str], pid: int) -> Result:
        sql = self.to_copy_sql(tree, user=user, settings=settings, pid=pid)
        with self._lock:
            self._fill()
            if '"pg_settings"' in sql:
                self._fill_settings(settings)
            cursor = self._con.cursor()
            timer = threading.Timer(CATALOG_TIMEOUT_SECONDS, cursor.interrupt)
            timer.start()
            try:
                result = cursor.execute(sql)
                columns = [d[0] for d in result.description]
                types = [str(d[1]) for d in result.description]
                rows = result.fetchmany(CATALOG_ROW_CAP + 1)
            except duckdb.Error as error:
                raise CatalogError(_copy_error(str(error))) from None
            finally:
                timer.cancel()
                cursor.close()
        return Result(columns, rows[:CATALOG_ROW_CAP], truncated=len(rows) > CATALOG_ROW_CAP, types=types)

    def to_copy_sql(self, tree: exp.Query, *, user: str, settings: dict[str, str], pid: int) -> str:
        """The query in DuckDB SQL over the copy's schemas, with the session's own values filled in."""
        tree = tree.copy()
        _name_columns(tree)
        schemas = self.schemas or ["public"]

        def visit(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Table):
                return _copy_table(node)
            if isinstance(node, exp.Unnest) and isinstance(node.parent, (exp.From, exp.Join)):
                if len(node.expressions) == 1 and not node.args.get("offset"):
                    _name_function_column(node.args.get("alias"))
                return node
            if isinstance(node, exp.Column):
                if not node.table and _session_word(node):
                    return exp.Literal.string(self.database if ascii_lower(node.name) == "current_catalog" else user)
                db = node.args.get("db")
                if isinstance(db, exp.Identifier) and _folded(db) in COPY_SCHEMAS:
                    node.set("db", None)
                return node
            if isinstance(node, (exp.CurrentDatabase, exp.CurrentCatalog)):
                return exp.Literal.string(self.database)
            if isinstance(node, exp.CurrentSchema):
                return exp.Literal.string(schemas[0])
            if isinstance(node, exp.CurrentSchemas):
                implicit = node.this
                names = (["pg_catalog"] if isinstance(implicit, exp.Boolean) and implicit.this else []) + schemas
                return exp.Array(expressions=[exp.Literal.string(s) for s in names])
            if isinstance(node, exp.CurrentVersion):
                return exp.Literal.string(self.version)
            if isinstance(node, (exp.CurrentUser, exp.SessionUser)):
                return exp.Literal.string(user)
            if isinstance(node, exp.Dot) and isinstance(node.this, exp.Identifier) and isinstance(node.expression, exp.Func):
                schema = _folded(node.this)
                # The function was visited first, so it already has its macro's name.
                if schema == "pg_catalog" or (
                    schema == "information_schema"
                    and ascii_lower(node.expression.name) in {f"pgfn_{name}" for name in INFORMATION_SCHEMA_FUNCTIONS}
                ):
                    return visit(node.expression)
            if isinstance(node, exp.Format):
                return _copy_format(node.this, node.expressions)
            if isinstance(node, exp.Anonymous):
                return _copy_function(node, settings, pid)
            if isinstance(node, exp.Collate):
                return node.this
            if isinstance(node, exp.Operator):
                return _copy_operator(node)
            if isinstance(node, exp.Cast):
                return _copy_cast(node)
            return node

        # Children first, so a node rebuilt from its children (a cast, an operator) holds
        # children already moved to the copy.
        for node in reversed(list(tree.dfs())):
            new = visit(node)
            if new is not node:
                if node is tree:
                    tree = new
                else:
                    node.replace(new)
        return tree.sql(dialect="duckdb")


_COLUMN_NAMES = {exp.CurrentVersion: "version", exp.Case: "case", exp.Array: "array", exp.Exists: "exists"}


def _name_columns(tree: exp.Expression) -> None:
    """Alias each unnamed output column with the name Postgres would give it.

    DuckDB names an expression column by its text, and the copy changes that text: the
    column of version() would be called 'PostgreSQL 16.0 (pseudogate)'.
    """
    while isinstance(tree, exp.SetOperation):
        tree = tree.this
    if not isinstance(tree, exp.Select):
        return
    for i, projection in enumerate(tree.expressions):
        if isinstance(projection, (exp.Alias, exp.Star)) or isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
            continue
        tree.expressions[i] = exp.alias_(projection, _column_name(projection), quoted=True)
        tree.expressions[i].parent = tree


def _column_name(node: exp.Expression) -> str:
    """Postgres's FigureColname, for the expressions catalog queries use."""
    if isinstance(node, exp.Column):
        return node.name
    if isinstance(node, exp.Dot):
        return _column_name(node.expression)
    if isinstance(node, exp.Cast):
        inner = _column_name(node.this)
        if inner != "?column?":
            return inner
        name = _type_name(node.args.get("to"))
        return name or ascii_lower(node.args["to"].sql(dialect="postgres")).split("(")[0]
    if isinstance(node, exp.Anonymous):
        return _folded(node.this) if isinstance(node.this, exp.Identifier) else ascii_lower(node.name)
    for kind, name in _COLUMN_NAMES.items():
        if isinstance(node, kind):
            return name
    if isinstance(node, exp.Func):
        return type(node).sql_names()[0].lower()
    if isinstance(node, exp.Boolean):
        return "bool"
    return "?column?"


def _copy_table(node: exp.Table) -> exp.Expression:
    if not isinstance(node.this, exp.Identifier):
        columns = _empty_table_function(node)
        if columns is not None:
            nulls = ", ".join(f"NULL::VARCHAR AS {name}" for name in columns)
            empty = sqlglot.parse_one(f"(SELECT {nulls} WHERE false)", read="duckdb")
            alias = node.args.get("alias") or exp.TableAlias(this=exp.to_identifier(ascii_lower(node.this.name)))
            return exp.Subquery(this=empty.this if isinstance(empty, exp.Subquery) else empty, alias=alias)
        node.set("db", None)  # a set-returning function such as pg_catalog.unnest
        if not isinstance(node.this, exp.Unnest) or len(node.this.expressions) == 1:
            _name_function_column(node.args.get("alias"))
        return node
    if _is_cte_reference(node, "postgres"):
        return node
    schema = _catalog_schema(node)
    if schema is None:  # catalog_query let only catalog relations through
        raise CatalogError(f"relation {node.sql(dialect='postgres')} does not exist")
    name = _folded(node.this)
    copy = exp.Table(this=exp.to_identifier(name, quoted=True), db=exp.to_identifier(COPY_SCHEMAS[schema]))
    for key in ("alias", "joins", "laterals", "pivots"):
        if node.args.get(key) is not None:
            copy.set(key, node.args[key])
    if copy.args.get("alias") is None:
        copy.set("alias", exp.TableAlias(this=exp.to_identifier(name, quoted=True)))
    return copy


def _name_function_column(alias: exp.TableAlias | None) -> None:
    """Name the one column of a set-returning function after its alias, as Postgres does.

    In FROM generate_series(0, 2) s, Postgres reads s as the number. DuckDB before 2.0 reads
    it as the whole row, a struct, and psql's \\d then fails to index an array with it.
    """
    if alias is not None and alias.name and not alias.columns:
        alias.set("columns", [alias.this.copy()])


def _copy_function(node: exp.Anonymous, settings: dict[str, str], pid: int) -> exp.Expression:
    name = ascii_lower(node.name)
    if name == "current_setting":
        args = node.expressions
        if not args or not isinstance(args[0], exp.Literal) or not args[0].is_string:
            raise CatalogError("current_setting() needs the setting's name written as a string")
        value = settings.get(ascii_lower(args[0].this))
        if value is None:
            missing_ok = len(args) > 1 and isinstance(args[1], exp.Boolean) and args[1].this
            if missing_ok:
                return exp.Null()
            raise CatalogError(f'unrecognized configuration parameter "{args[0].this}"')
        return exp.Literal.string(value)
    if name == "format" and node.expressions:
        return _copy_format(node.expressions[0], node.expressions[1:])
    if name == "pg_backend_pid":
        return exp.Literal.number(pid)
    if name in ("inet_server_addr", "inet_server_port", "inet_client_addr", "inet_client_port"):
        return exp.Null()
    if name in MACROS:
        node.set("this", f"pgfn_{name}")
    return node


def _copy_format(template: exp.Expression, args: list[exp.Expression]) -> exp.Expression:
    """Postgres's format() with the %s, %I and %% specifiers catalog queries use.

    DuckDB's format() and printf() know neither %I nor %L; Metabase quotes table names with
    format('%I.%I', schema, table).
    """
    if not (isinstance(template, exp.Literal) and template.is_string):
        raise CatalogError("format() needs its format written as a string")
    parts, remaining = [], list(args)
    for piece in re.split(r"(%.?)", template.this):
        if not piece.startswith("%"):
            if piece:
                parts.append(exp.Literal.string(piece))
            continue
        if piece == "%%":
            parts.append(exp.Literal.string("%"))
            continue
        if piece[1:] not in ("s", "I"):
            raise CatalogError(f'unrecognized format() type specifier "{piece[1:]}"')
        if not remaining:
            raise CatalogError("too few arguments for format()")
        value = exp.cast(remaining.pop(0), "VARCHAR")
        if piece == "%s":  # a NULL is written as nothing
            parts.append(exp.Coalesce(this=value, expressions=[exp.Literal.string("")]))
        else:
            parts.append(exp.Anonymous(this="pgfn_quote_ident", expressions=[value]))
    return exp.Concat(expressions=parts or [exp.Literal.string("")])


def _copy_operator(node: exp.Operator) -> exp.Expression:
    operator = str(node.args.get("operator") or "").split(".")[-1].strip()
    left, right = node.this, node.expression
    if operator in _OPERATORS:
        return _OPERATORS[operator](this=left, expression=right)
    if operator in _NEGATED_OPERATORS:
        return exp.Not(this=_NEGATED_OPERATORS[operator](this=left, expression=right))
    raise CatalogError(f"operator {operator} is not supported in catalog queries")


def _type_name(to: exp.Expression) -> str | None:
    """The lower-case name of a PostgreSQL type a cast names, without a pg_catalog prefix."""
    if isinstance(to, exp.ObjectIdentifier):
        return ascii_lower(to.name)
    if isinstance(to, exp.DataType) and to.this == exp.DataType.Type.USERDEFINED:
        kind = to.args.get("kind")
        if isinstance(kind, exp.Dot):
            kind = kind.expression
        if isinstance(kind, exp.Identifier):
            return kind.this if kind.args.get("quoted") else ascii_lower(kind.this)
    return None


_TEXT_CASTS = {"text", "name", "char", "varchar", "bpchar"}
_NUMBER_CASTS = {"oid": "BIGINT", "xid": "BIGINT", "xid8": "BIGINT", "cid": "BIGINT", "int2": "SMALLINT",
                 "int4": "INTEGER", "int8": "BIGINT", "float4": "REAL", "float8": "DOUBLE", "bool": "BOOLEAN"}


def _copy_cast(node: exp.Cast) -> exp.Expression:
    to = node.args.get("to")
    if isinstance(to, exp.DataType) and to.this == exp.DataType.Type.ARRAY and to.expressions:
        element = _type_name(to.expressions[0])
        if element in _NUMBER_CASTS or element in _TEXT_CASTS:
            target = _NUMBER_CASTS.get(element, "VARCHAR")
            return exp.cast(node.this, exp.DataType.build(f"{target}[]", dialect="duckdb"))
        return node
    name = _type_name(to)
    if name is None:
        return node
    value = node.this
    literal = isinstance(value, exp.Literal) and value.is_string
    if literal and name.startswith("reg") and value.this.isdigit():
        return exp.cast(value, exp.DataType.build("BIGINT", dialect="duckdb"))  # '16385'::regclass is an oid
    if name == "regclass" and literal:
        catalog_table = _CATALOG_TABLE_OIDS.get(ascii_lower(value.this).removeprefix("pg_catalog."))
        if catalog_table is not None:
            return exp.Literal.number(catalog_table)
    if name == "regclass":
        # A name, written out or built from text (Metabase's format('%I.%I', ...)::regclass),
        # is looked up; anything else is an oid, named.
        to_text = isinstance(value, exp.Cast) and (value.to.is_type("text", "varchar", "char") or _type_name(value.to) in _TEXT_CASTS)
        named = literal or to_text or isinstance(value, (exp.Concat, exp.DPipe))
        return exp.Anonymous(this="pgfn_to_regclass" if named else "pgfn_regclass", expressions=[value])
    if name == "regtype":
        if literal:
            return exp.Anonymous(this="pgfn_to_regtype", expressions=[value])
        return exp.Anonymous(this="pgfn_format_type", expressions=[value, exp.Null()])
    if name == "regnamespace":
        return exp.Anonymous(this="pgfn_to_regnamespace" if literal else "pgfn_regnamespace", expressions=[value])
    if name == "regrole":
        if literal:
            return exp.Literal.number(OWNER_OID)
        return exp.Anonymous(this="pgfn_pg_get_userbyid", expressions=[value])
    if name.startswith("reg"):  # regproc, regoper, regconfig and the like name nothing the copy holds
        return exp.cast(exp.Null(), "VARCHAR")
    if name in _NUMBER_CASTS:
        return exp.cast(value, exp.DataType.build(_NUMBER_CASTS[name], dialect="duckdb"))
    if name in _TEXT_CASTS:
        return exp.cast(value, exp.DataType.build("VARCHAR", dialect="duckdb"))
    if name in ("int2vector", "oidvector"):
        return exp.cast(value, exp.DataType.build("SMALLINT[]" if name == "int2vector" else "BIGINT[]", dialect="duckdb"))
    return node


def _copy_error(message: str) -> str:
    # Name the relations the way the client wrote them, not as the copy stores them.
    for schema, copy in COPY_SCHEMAS.items():
        message = message.replace(f"{copy}.", f"{schema}.")
    return message.splitlines()[0] if message else "the catalog query failed"


def _type_rows():
    for t in BUILTIN:
        yield t.oid, t.name, t.sql
        yield t.array, "_" + t.name, t.sql + "[]"


# PHI mode's changes that come back as text: phi.column_sql writes years, ages and ZIP codes as
# text, a stand-in replaces a keyed token, and the cleaner writes text, JSON and bytes as text.
# A year is text, not an integer, because a year 90 or more years back is a group label
# such as "1936 or earlier", which one column cannot mix with an integer year.
_PHI_TEXT = {phi_rules.FAKE, phi_rules.YEAR, phi_rules.BIRTH_YEAR, phi_rules.AGE, phi_rules.ZIP3, phi_rules.CLEAN}


def served_column_oid(dialect: str, column: Column) -> int:
    """The PostgreSQL type a served column is listed with: the type its values come back as.

    A personal column's tokens are text, and so are PHI mode's changes.
    """
    if column.kind or column.change in _PHI_TEXT:
        return TEXT
    return _pg_type_oid(dialect, column.type)


def served_part_oid(dialect: str, column: Column) -> int:
    """The PostgreSQL type a column's part is listed with: the type the database computes it as."""
    return _pg_type_oid(dialect, part_rules.type_name(column.part, dialect))


def _served_columns(table: Table) -> list[Column]:
    """The columns a query can read: hidden, removed and withheld columns are left out."""
    return [c for c in table.columns if not c.hidden and c.change not in phi_rules.HIDDEN]


def _pg_type_oid(dialect: str, column_type: str) -> int:
    """The PostgreSQL type a served column is listed with in the copy."""
    if dialect == "postgres":
        # Postgres gives information_schema's data_type, such as "character varying" or "ARRAY".
        if column_type == "ARRAY":
            return 1009
        for t in BUILTIN:
            if t.sql == column_type:
                return t.oid
        return TEXT
    return database_oid(dialect, column_type) or TEXT


class _Oids:
    """The oid of each schema and table the copy lists, kept from one fill to the next.

    Postgres keeps an object's oid for its life, and clients read a table's oid in one query
    and its columns by that oid in the next, as psql's \\d does: had a table taken another's
    oid when a reload changed the tables in between, the second query would read the other
    table's columns. A dropped table's oid is not given again, as in Postgres.
    """

    def __init__(self) -> None:
        self._next = _FIRST_OID
        self._schemas: dict[str, int] = dict(_NAMESPACE_OIDS)
        self._tables: dict[tuple[str, str], int] = {}

    def schema(self, name: str) -> int:
        if name not in self._schemas:
            self._schemas[name] = 2200 if name == "public" else self._next
            self._next += 1
        return self._schemas[name]

    def tables(self, tables: list[Table]) -> dict[int, int]:
        """id() of each table -> its oid; a table not among them loses its oid."""
        kept = {}
        for table in tables:
            key = (table.schema, table.name)
            if key not in self._tables:
                self._tables[key] = self._next
                self._next += 1
            kept[key] = self._tables[key]
        self._tables = kept
        return {id(table): kept[(table.schema, table.name)] for table in tables}


class _CatalogRows:
    """The rows of each catalog relation for the served tables."""

    def __init__(
        self, catalog: Catalog, dialect: str, database: str, cutoff: int | None, oids: _Oids, names_in_text: bool = True
    ):
        self.catalog = catalog
        self.dialect = dialect
        self.database = database
        self.cutoff = cutoff  # PHI mode's birth-year cutoff; None when PHI mode is off
        self.names_in_text = names_in_text
        self.visibility: list[tuple[int, str, bool]] = []
        self.namespaces = dict(_NAMESPACE_OIDS)
        for schema in [table.schema for table in catalog.tables] + list(catalog.search_schemas):
            self.namespaces.setdefault(schema, oids.schema(schema))
        self.table_oids = oids.tables(catalog.tables)

    def tables(self) -> dict[tuple[str, str], list[dict]]:
        rows: dict[tuple[str, str], list[dict]] = {key: [] for key in RELATIONS}
        pg = lambda name: rows[("pg_catalog", name)]  # noqa: E731
        info = lambda name: rows[("information_schema", name)]  # noqa: E731
        database = self.database
        pg("pg_database").append({
            "oid": _DATABASE_OID, "datname": database, "datdba": OWNER_OID, "encoding": 6, "datlocprovider": "c",
            "datistemplate": False, "datallowconn": True, "datconnlimit": -1, "datfrozenxid": 0, "datminmxid": 0,
            "dattablespace": 1663, "datcollate": "C", "datctype": "C",
        })
        role = {"rolsuper": False, "rolinherit": True, "rolcreaterole": False, "rolcreatedb": False, "rolcanlogin": True,
                "rolreplication": False, "rolconnlimit": -1, "rolpassword": "********", "rolbypassrls": False}
        pg("pg_roles").append({"rolname": OWNER, "oid": OWNER_OID, **role})
        pg("pg_user").append({"usename": OWNER, "usesysid": OWNER_OID, "usecreatedb": False, "usesuper": False,
                              "userepl": False, "usebypassrls": False, "passwd": "********"})
        pg("pg_am").extend([{"oid": 2, "amname": "heap", "amhandler": 0, "amtype": "t"},
                            {"oid": 403, "amname": "btree", "amhandler": 0, "amtype": "i"}])
        pg("pg_tablespace").append({"oid": 1663, "spcname": "pg_default", "spcowner": OWNER_OID})
        for oid, name, provider in ((100, "default", "d"), (950, "C", "c"), (951, "POSIX", "c")):
            pg("pg_collation").append({"oid": oid, "collname": name, "collnamespace": 11, "collowner": OWNER_OID,
                                       "collprovider": provider, "collisdeterministic": True, "collencoding": -1,
                                       "collcollate": None if provider == "d" else name,
                                       "collctype": None if provider == "d" else name})
        for t in BUILTIN:
            pg("pg_type").append(_type_row(t.oid, t.name, t.length, t.category, 0, t.array))
            pg("pg_type").append(_type_row(t.array, "_" + t.name, -1, "A", t.oid, 0))
        for name, oid in self.namespaces.items():
            pg("pg_namespace").append({"oid": oid, "nspname": name, "nspowner": OWNER_OID})
            if name not in _NAMESPACE_OIDS:
                info("schemata").append({"catalog_name": database, "schema_name": name, "schema_owner": OWNER})

        seen: set[str] = set()
        visible_schemas = [s for s in self.catalog.search_schemas]
        for table in self.catalog.tables:
            oid = self.table_oids[id(table)]
            namespace = self.namespaces[table.schema]
            columns = [
                (c.name, served_column_oid(self.dialect, c), _column_description(c, self.cutoff, self.names_in_text))
                for c in _served_columns(table)
            ]
            # After the columns, so each keeps the number it has with no part. A client that reads
            # columns from here names the part, which is how a query reads one.
            if self.cutoff is None:
                columns += [(c.part_name, served_part_oid(self.dialect, c), _part_description(c)) for c in table.parts]
            first = next((s for s in visible_schemas if any(t.schema == s and t.name == table.name for t in self.catalog.tables)), None)
            visible = first == table.schema and table.name not in seen
            if visible:
                seen.add(table.name)
            self.visibility.append((oid, f"{table.schema}.{table.name}", visible))
            pg("pg_class").append({
                "oid": oid, "relname": table.name, "relnamespace": namespace, "reltype": 0, "reloftype": 0,
                "relowner": OWNER_OID, "relam": 2, "relfilenode": 0, "reltablespace": 0, "relpages": 0,
                "reltuples": -1.0, "relallvisible": 0, "reltoastrelid": 0, "relhasindex": False, "relisshared": False,
                "relpersistence": "p", "relkind": "r", "relnatts": len(columns), "relchecks": 0,
                "relhasrules": False, "relhastriggers": False, "relhassubclass": False, "relrowsecurity": False,
                "relforcerowsecurity": False, "relispopulated": True, "relreplident": "d", "relispartition": False,
                "relrewrite": 0, "relfrozenxid": 0, "relminmxid": 0,
            })
            pg("pg_tables").append({"schemaname": table.schema, "tablename": table.name, "tableowner": OWNER,
                                    "hasindexes": False, "hasrules": False, "hastriggers": False, "rowsecurity": False})
            info("tables").append({"table_catalog": database, "table_schema": table.schema, "table_name": table.name,
                                   "table_type": "BASE TABLE", "is_insertable_into": "NO", "is_typed": "NO"})
            info("table_privileges").append({"grantor": OWNER, "grantee": "PUBLIC", "table_catalog": database,
                                             "table_schema": table.schema, "table_name": table.name,
                                             "privilege_type": "SELECT", "is_grantable": "NO", "with_hierarchy": "YES"})
            if table.description:
                pg("pg_description").append({"objoid": oid, "classoid": _PG_CLASS_OID, "objsubid": 0, "description": table.description})
            for number, (name, type_oid, description) in enumerate(columns, start=1):
                element = ARRAYS.get(type_oid)
                scalar = SCALARS.get(element if element else type_oid)
                length = -1 if element else scalar.length if scalar else -1
                pg("pg_attribute").append({
                    "attrelid": oid, "attname": name, "atttypid": type_oid, "attlen": length, "attnum": number,
                    "attcacheoff": -1, "atttypmod": -1, "attndims": 1 if element else 0,
                    "attbyval": length in (1, 2, 4, 8), "attalign": "i", "attstorage": "x" if length == -1 else "p",
                    "attcompression": "", "attnotnull": False, "atthasdef": False, "atthasmissing": False,
                    "attidentity": "", "attgenerated": "", "attisdropped": False, "attislocal": True,
                    "attinhcount": 0, "attstattarget": -1,
                    "attcollation": _DEFAULT_COLLATION if type_oid in _TEXT_LIKE else 0,
                })
                if description:
                    pg("pg_description").append({"objoid": oid, "classoid": _PG_CLASS_OID, "objsubid": number,
                                                 "description": description})
                info("columns").append({
                    "table_catalog": database, "table_schema": table.schema, "table_name": table.name,
                    "column_name": name, "ordinal_position": number, "is_nullable": "YES",
                    "data_type": "ARRAY" if element else scalar.sql if scalar else "text",
                    "udt_catalog": database, "udt_schema": "pg_catalog",
                    "udt_name": ("_" + scalar.name) if element else scalar.name if scalar else "text",
                    "dtd_identifier": str(number), "is_self_referencing": "NO", "is_identity": "NO",
                    "is_generated": "NEVER", "is_updatable": "NO", **_numeric_facts(type_oid),
                })
        return rows


def _type_row(oid: int, name: str, length: int, category: str, element: int, array: int) -> dict:
    return {
        "oid": oid, "typname": name, "typnamespace": 11, "typowner": OWNER_OID, "typlen": length,
        "typbyval": length in (1, 2, 4, 8), "typtype": "b", "typcategory": category, "typispreferred": False,
        "typisdefined": True, "typdelim": ",", "typrelid": 0, "typsubscript": 0, "typelem": element,
        "typarray": array, "typinput": 0, "typoutput": 0, "typreceive": 0, "typsend": 0, "typmodin": 0,
        "typmodout": 0, "typanalyze": 0, "typalign": "i", "typstorage": "x" if length == -1 else "p",
        "typnotnull": False, "typbasetype": 0, "typtypmod": -1, "typndims": 0,
        "typcollation": _DEFAULT_COLLATION if oid in _TEXT_LIKE else 0,
    }


def _numeric_facts(oid: int) -> dict:
    bits = {21: 16, 23: 32, 20: 64, 700: 24, 701: 53}
    if oid in bits:
        return {"numeric_precision": bits[oid], "numeric_precision_radix": 2, "numeric_scale": 0 if oid in (20, 21, 23) else None}
    if oid == 1700:
        return {"numeric_precision_radix": 10}
    if oid in (1082, 1083, 1114, 1184, 1266):
        return {"datetime_precision": 0 if oid == 1082 else 6}
    return {}


def _part_description(column: Column) -> str:
    """What \\d+ and col_description() show for a part."""
    text = part_rules.describe(column)
    return f"{text[:1].upper()}{text[1:]}."


def _column_description(column: Column, cutoff: int | None, names_in_text: bool = True) -> str:
    """What \\d+ and col_description() show: how the column comes back, then its own description."""
    if cutoff is not None:
        how = f"PHI mode: {phi_rules.describe(column, cutoff)}."
    elif column.kind:
        how = f"Comes back as a token ({column.kind}_...)."
    elif column.clean_text and not names_in_text:
        how = f"{PATTERN_FINDS[:1].upper()}{PATTERN_FINDS[1:]} inside this text come back as tokens; names come back as stored."
    elif column.clean_text:
        how = "Personal data inside this text comes back as tokens."
    else:
        how = ""
    return " ".join(part for part in (how, column.description) if part)

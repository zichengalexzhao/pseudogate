"""Rewrite an agent's SQL so personal columns can only be read as tokens, and secret-named columns are left out.

Every reference to a served table is replaced by a subquery over that table which lists exactly
the columns the catalog holds: tokens in the personal columns, the hidden ones left out. Whatever
the agent's SQL does next (joins, filters, functions, whole-row references, error messages), it
only ever sees tokens, because the raw values are hidden below the subquery. A column the table
gained after the catalog loaded, which no rule has checked, is not in the list, so the agent
cannot read it by name, through ``*`` or in a whole row. The other checks here keep the agent
away from paths around that subquery: other statements, table functions, functions that read
data by name, and tables outside the catalog. Cleaned text and JSON are read raw inside this process;
separate checks prevent the database from computing on them before cleaning.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

from . import group_query, trace_labels
from . import groups as group_rules
from . import parts as part_rules
from . import phi as phi_rules
from .catalog import Catalog, Column, Table, ascii_lower, normalize
from .detect import JSON_KEYS
from .duckdb_parser import parse_duckdb
from .refusal import Refused
from .search import SearchWords
from .tokens import TOKEN_HEX_DIGITS, TOKEN_PATTERN, TokenKey, key_params, token_sql

DIALECT_NAMES = {"sqlite": "SQLite", "duckdb": "DuckDB", "postgres": "Postgres", "bigquery": "BigQuery", "mysql": "MySQL"}
# A keyword search on cleaned text runs as two queries (gateway.py), and the
# second becomes a test of the column's md5 digest against a list of digests, never written into
# the SQL by the rewrite. The list always holds the empty string, which no digest equals, so the
# test is NULL for a NULL cell, as the LIKE was, even when no cell matched. Both queries compute
# the digest with the same expression, so they agree in any column encoding.
_DIGEST_TESTS = {
    # IN over a subquery is a hash join in DuckDB, also when negated.
    "duckdb": "md5(c) IN (SELECT unnest(CAST($9 AS VARCHAR[])))",
    # Postgres hashes = ANY over an array the planner sees as a constant, which a bound array is.
    "postgres": "md5(c) = ANY(CAST($9 AS TEXT[]))",
    # BigQuery's MD5 gives bytes; the digests are bound as an ARRAY<STRING> named parameter.
    "bigquery": "TO_HEX(MD5(c)) IN UNNEST(@d)",
    # MySQL and MariaDB take no array: the backend writes the digests into the list as quoted
    # strings when it binds the statement (backends.bind_mysql).
    "mysql": "MD5(c) IN (:d)",
}

# Functions sqlglot does not recognise arrive as Anonymous. Those can read files,
# settings or other tables by name (query_to_xml, pg_read_file, getenv, query, ...),
# so only these known-pure ones pass unless the server owner allows more. Each reads only
# its arguments, or the clock: none reads a file, a setting, another table, a sequence or
# the network.
DEFAULT_ALLOWED_FUNCTIONS = {
    "sqlite": frozenset({"date", "datetime", "time", "julianday", "unixepoch", "strftime", "typeof",
                         "total", "json_extract", "json_valid", "json_array_length", "group_concat"}),
    "duckdb": frozenset({
        "age", "arbitrary", "bar", "bit_count", "century", "count_star", "current_localtime",
        "damerau_levenshtein", "date_part", "date_sub", "datepart", "datesub", "element_at",
        "entropy", "epoch_ns", "epoch_us", "even", "favg", "format_bytes", "fsum", "gcd",
        "geomean", "geometric_mean", "get_current_timestamp", "hamming", "hash", "histogram",
        "isfinite", "isoyear", "jaccard", "json_array_length", "json_group_array",
        "json_group_object", "json_valid", "json_value", "kahan_sum", "lcm", "list_agg", "mad",
        "map_extract", "mean", "now", "ord", "prefix", "product", "regexp_split_to_array",
        "reservoir_quantile", "round_even", "row_to_json", "sem", "strip_accents", "suffix",
        "sumkahan", "timezone", "to_hours", "to_json", "to_minutes", "to_months", "to_seconds",
        "to_weeks", "to_years", "transaction_timestamp", "try_strptime", "weighted_avg",
        "yearweek",
    }),
    "postgres": frozenset({
        "age", "array_lower", "array_positions", "array_replace", "array_to_json", "array_upper",
        "clock_timestamp", "date_subtract", "gcd", "isfinite", "json_array_length",
        "json_build_array", "json_build_object", "json_object_keys", "json_typeof", "jsonb_agg",
        "jsonb_array_elements", "jsonb_array_elements_text", "jsonb_array_length",
        "jsonb_build_array", "jsonb_build_object", "jsonb_each", "jsonb_extract_path_text",
        "jsonb_object_keys", "jsonb_path_exists", "jsonb_path_query_first", "jsonb_strip_nulls",
        "jsonb_typeof", "lcm", "make_timestamptz", "num_nonnulls", "num_nulls", "octet_length",
        "pg_typeof", "regexp_match", "regexp_matches", "regexp_split_to_array",
        "regexp_split_to_table", "row_to_json", "scale", "statement_timestamp", "string_to_table",
        "timeofday", "to_json", "to_jsonb", "transaction_timestamp", "trim_array", "trim_scale",
    }),
    "bigquery": frozenset({
        "date_bucket", "datetime_bucket", "timestamp_bucket",
    }),
    # MySQL and MariaDB share this list; a name only one of them has is an error on the other.
    # LOAD_FILE, SLEEP, BENCHMARK, the lock functions and the sequence functions stay out.
    "mysql": frozenset({
        "adddate", "addtime", "bin", "bin_to_uuid", "charset", "coercibility", "conv", "crc32",
        "export_set", "field", "format_bytes", "format_pico_time", "from_days", "get_format",
        "inet6_aton", "inet6_ntoa", "inet_aton", "inet_ntoa", "is_ipv4", "is_ipv4_compat",
        "is_ipv4_mapped", "is_ipv6", "is_uuid", "json_array", "json_arrayagg", "json_compact",
        "json_contains", "json_contains_path", "json_depth", "json_detailed", "json_equals",
        "json_exists", "json_insert", "json_length", "json_loose", "json_merge", "json_merge_patch",
        "json_merge_preserve", "json_normalize", "json_overlaps", "json_pretty", "json_query",
        "json_quote", "json_replace", "json_schema_valid", "json_search", "json_storage_size",
        "json_unquote", "json_valid", "make_set", "makedate", "microsecond", "natural_sort_key",
        "now", "oct", "octet_length", "ord", "period_add", "period_diff", "quote", "sec_to_time",
        "strcmp", "subdate", "subtime", "sysdate", "time_format", "time_to_sec", "timediff",
        "to_seconds", "uncompress", "uncompressed_length", "unix_timestamp", "uuid_to_bin",
        "weekday", "weight_string", "yearweek",
    }),
}

# Recognised functions that read files or change state.
DENIED_FUNCTIONS = (exp.ReadCSV, exp.ReadParquet, exp.NextValueFor)

WRITE_NODES = (
    exp.DML, exp.Create, exp.Drop, exp.Alter, exp.Command, exp.Into, exp.Lock, exp.Set,
    exp.Pragma, exp.Use, exp.Transaction, exp.Commit, exp.Rollback, exp.Describe,
    exp.Show, exp.Grant, exp.Revoke, exp.Analyze, exp.Refresh, exp.Cache, exp.Uncache,
    exp.LoadData, exp.Kill, exp.Summarize, exp.TruncateTable, exp.Attach, exp.Detach,
    exp.Install, exp.Declare, exp.Execute, exp.Comment,
)

PARAMETER_NODES = (exp.Placeholder, exp.Parameter, exp.SessionParameter)
PARAMETER_REFUSAL = "Query parameters are not accepted; write values into the SQL instead."

COMPARISONS = (
    exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
    exp.Like, exp.ILike, exp.SimilarTo, exp.Glob, exp.RegexpLike, exp.RegexpILike,
    exp.StartsWith, exp.EndsWith, exp.Contains, exp.In, exp.Between,
)
_EQUALITIES = (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.In)

# Table clauses that stay on the raw table inside the token subquery: they choose
# which rows or which version are read, or how, never which values come out. sqlglot writes
# no table hint, such as WITH (NOLOCK), for DuckDB, Postgres or BigQuery, so a kept hint is left
# out of the SQL sent there. For MySQL it writes the hint, which the server runs when it is an
# index hint, such as USE INDEX, and rejects as a syntax error otherwise.
INNER_TABLE_ARGS = ("version", "system_time", "when", "only", "sample", "partition", "hints")
# Table clauses that move outside, onto the token subquery.
OUTER_TABLE_ARGS = ("alias", "pivots", "joins", "laterals")
# How a refusal names a table clause the subquery cannot keep. None runs on a table in DuckDB,
# Postgres or BigQuery either: WITH ORDINALITY is for table functions.
UNKEPT_CLAUSE_NAMES = {"ordinality": "WITH ORDINALITY"}


READ_ONLY_MESSAGE = (
    "pseudogate is read-only: only SELECT queries run. Writes, SELECT INTO, row locks and commands are refused."
)
# MySQL statements and clauses sqlglot cannot parse, which would otherwise be called invalid SQL.
MYSQL_COMMAND_WORDS = frozenset({"HANDLER", "DO"})
MYSQL_FILE_TARGETS = frozenset({"OUTFILE", "DUMPFILE"})

# The endpoint for Postgres clients swaps these for hints that name its own commands.
UNKNOWN_TABLE_HINT = "Call list_tables to see the tables you can read."
TABLE_FUNCTION_HINT = "query the tables that list_tables shows."
USE_SCHEMA_HINT = "Call schema for every table's columns and types, or describe_table for one table's columns and sample rows."

# Statements that ask which tables and columns there are, rather than read rows. They are
# refused like every statement but SELECT (SUMMARIZE would read raw values), and their answer
# names the tools that give the same facts. A PRAGMA or SHOW not listed here reads or
# changes a setting, such as PRAGMA threads = 4 or SHOW search_path, and stays read-only.
SCHEMA_PRAGMAS = frozenset({
    "database_list", "show", "show_databases", "show_tables", "show_tables_expanded", "storage_info", "table_info",
})
SCHEMA_SHOW_WORDS = frozenset({"TABLES", "COLUMNS", "FIELDS", "DATABASES", "SCHEMAS"})


@dataclass(frozen=True)
class SearchRead:
    """The first query of a keyword search, before its LIMIT: each different text of the searched
    column, with its md5 digest, in the rows the search can choose, as in SELECT DISTINCT note,
    md5(note) FROM support_notes WHERE NOT note IS NULL."""

    select: exp.Select
    # It reads the table through its token subquery, whose tokens use the key's pads.
    uses_key: bool = False
    # It holds conditions copied from the search's WHERE, so it reads only the rows they choose.
    narrowed: bool = False
    # In PHI mode, the same query naming the stand-ins its copied conditions compare with, where
    # ``select`` has the keyed tokens the database compares, which the audit log must not hold; None when
    # the two agree.
    log_select: exp.Select | None = None

    def sql(self, limit: int, dialect: str) -> str:
        return _generate(self.select.limit(limit), dialect)

    def log_sql(self, limit: int, dialect: str) -> str:
        """The SQL as the audit log keeps it."""
        return _generate((self.log_select or self.select).limit(limit), dialect)


@dataclass
class Rewritten:
    sql: str
    tables: list[Table]
    uses_key: bool
    # Output columns (by position) whose text may come from a column found to hold personal
    # data inside text; None when that cannot be traced, so every output column counts.
    text_columns: frozenset[int] | None = frozenset()
    columns: list[tuple[Table, Column]] = field(default_factory=list)  # conservative legacy audit candidates
    observed_columns: list[tuple[Table, Column]] | None = None
    # The SQL as the audit log keeps it. In PHI mode it names stand-ins where ``sql`` has the
    # keyed tokens they stand for, which must never leave the process.
    log_sql: str = ""
    # Token columns stored as another type than text (a date, a number) that the query hands
    # to a function, cast, arithmetic or comparison, which would need that type.
    typed_tokens: list[Column] = field(default_factory=list)
    # PHI mode: for each output column, its name when it reads a column whose change the
    # database already made, else None. None when the select list cannot be traced. Every output
    # column but those is cleaned.
    settled_outputs: tuple[str | None, ...] | None = None
    observation_fields: tuple[str, ...] = ()
    # For each output position, the piece of cleaned text to cut from its whole cell, or None;
    # None for the whole tuple when the query reads no piece.
    text_pieces: tuple[phi_rules.Piece | None, ...] | None = None
    # The text literals the client typed outside any filter. They can come back in a result,
    # where a cleaner would give a personal value in one the token or stand-in a column has.
    typed_text: tuple[str, ...] = ()
    # For each output column, whether the query can build its value rather than read one stored
    # value: from text it typed, alone or joined with more, or a name it writes that becomes
    # data, such as a struct key; or by joining or computing stored values, such as letters cut
    # out of other text. A cleaner must not give a value found there its token or stand-in.
    # Empty when the query builds no output; None when the select list cannot be traced.
    built_outputs: tuple[bool, ...] | None = ()
    # Each name the SQL gives a catalog table, its alias or else its own name, folded; a name
    # that stands for two different tables is left out. For naming the table of a missing column.
    references: dict[str, Table] = field(default_factory=dict)
    # The column names the client's SQL itself writes, folded.
    named_columns: frozenset[str] = frozenset()
    # Each keyword search on cleaned text the query holds, as in note ILIKE '%refund%'. Where
    # searches run, ``sql`` tests md5(column) in its place against a bound array of digests.
    searches: tuple[phi_rules.Search, ...] = ()
    # For each search, in order, the md5 digests of the cells it matches, bound after the key's
    # pads; the gateway fills them in once it has matched the cleaned text.
    digests: tuple[tuple[str, ...], ...] = ()
    # For each search, in order, the first query that reads the texts it matches.
    search_reads: tuple[SearchRead, ...] = ()
    # The parts the query reads (parts.py), each as its table and the column it is a part of.
    parts: list[tuple[Table, Column]] = field(default_factory=list)
    # A guarded result ends with private sort keys (if needed), a row marker, and a refusal index.
    # They are never returned to a client, including through serve-pg.
    domain_tail: int = 0
    domain_refusals: tuple[str, ...] = ()
    domain_labels: dict[str, str | int] = field(default_factory=dict)
    # BigQuery: the bytes a dry run already made for this SQL said it scans, so the backend need
    # not make another. None when no dry run was made.
    scanned: int | None = None
    # The subset of cleaned outputs that carry native JSON protected by key names.
    json_key_columns: frozenset[int] = frozenset()
    json_output_width: int | None = None
    # The people counts added as the last output columns, one for each reference to a table that
    # answers only in groups. The first may report a failed group check instead of a count.
    group_counts: tuple[group_rules.Count, ...] = ()
    group_sort_width: int = 0
    # Older DuckDB releases rename repeated labels on parameterized relations.
    output_names: tuple[str, ...] = ()
    # Metadata for agent replies only. Never retain the filter values here.
    aggregate_in_list: bool = False

    def params(self, key: TokenKey) -> list | None:
        """The bind parameters for ``sql`` on DuckDB or Postgres, or None when it takes none."""
        params = [*(key.params() if self.uses_key else ()), *(list(found) for found in self.digests)]
        return params or None


def _aggregate_in_list(tree: exp.Expression) -> bool:
    """A positive WHERE conjunct limits this aggregate to listed text values."""
    if not isinstance(tree, exp.Select) or not (where := tree.args.get("where")):
        return False
    pending = [where.this]
    while pending:
        term = pending.pop().unnest()
        if isinstance(term, exp.And):
            pending.extend((term.this, term.expression))
            continue
        if not isinstance(term, exp.In):
            continue
        field = term.this.unnest()
        if isinstance(field, (exp.Lower, exp.Upper)):
            field = field.this.unnest()
        if (isinstance(field, exp.Column) and len(term.expressions) >= 2
                and all(isinstance(v, exp.Literal) and v.is_string and not TOKEN_PATTERN.fullmatch(v.this)
                        for v in term.expressions)):
            # Ignore aggregates inside nested queries. The outer filter need
            # not limit the input rows of those aggregates.
            return any(isinstance(node, exp.AggFunc) for item in tree.expressions
                       for node in item.walk(prune=lambda n: isinstance(n, exp.Query)))
    return False


def digest_parameter(index: int) -> str:
    """The name of the parameter that holds the digests of search number ``index``, from 0, on
    BigQuery and MySQL, which take named parameters."""
    return f"pseudogate_digests_{index + 1}"


@lru_cache(maxsize=1)
def _strictest_search_words() -> SearchWords:
    # For a caller that names no term check: no name word and no token is a term.
    return SearchWords(finds_names=False, kinds=())


def rewrite(
    sql: str,
    catalog: Catalog,
    *,
    max_rows: int,
    allow_functions: frozenset[str] = frozenset(),
    phi: phi_rules.Mode | None = None,
    search_words: SearchWords | None = None,
    searchable: Callable[[Table, Column], bool] = lambda table, column: False,
    observe_access: bool = False,
    groups_only: Mapping[str, group_rules.Rule] | None = None,
    check_domains: bool = True,
) -> Rewritten:
    """``search_words`` is the term check a keyword search on cleaned text is held to,
    ``searchable`` tells which cleaned text columns a search runs on, and ``groups_only`` maps the
    display name of each table that answers only in groups to how its people are counted (groups.py)."""
    dialect = catalog.dialect
    words = _strictest_search_words() if search_words is None else search_words
    tree = _parse_one(sql, catalog)
    _check_nodes(tree, catalog, DEFAULT_ALLOWED_FUNCTIONS[dialect] | allow_functions)
    aggregate_in_list = not phi and _aggregate_in_list(tree)

    sources: list[tuple[exp.Table, Table]] = []
    for node in list(tree.find_all(exp.Table)):
        if _is_cte_reference(node, dialect):
            continue
        table = catalog.resolve(node)
        if table is None:
            raise Refused(
                "unknown-table",
                f"Table {node.sql(dialect=dialect)} is not available. {UNKNOWN_TABLE_HINT}",
            )
        sources.append((node, table))
    # Before the other checks: a row read on a marked table is refused for that first, whatever else it does.
    marked = group_rules.check(
        tree,
        sources,
        groups_only or {},
        phi=phi is not None,
        functions=DEFAULT_ALLOWED_FUNCTIONS[dialect],
        named=lambda node: _operation(node, sql, dialect),
        dialect=dialect,
    )

    group_names = group_rules.held_names(tree, sources, dialect=dialect) if marked else None
    named_columns = frozenset(
        ascii_lower(node.name) for node in tree.find_all(exp.Column) if not isinstance(node.this, exp.Star)
    )
    # PHI mode serves no load time: rows loaded each day, such as visits, would give away their day.
    pseudo = frozenset() if phi else {ascii_lower(p) for _, t in sources for p in t.pseudo_columns} & named_columns
    # A part is served only to a query that names it, and never in PHI mode, whose columns already
    # come back as their own change.
    named_parts = frozenset() if phi else {ascii_lower(c.part_name) for _, t in sources for c in t.parts} & named_columns
    if dialect == "bigquery":
        domain_tables = {
            id(table) for _, table in sources
            if any(c.part == part_rules.DOMAIN and ascii_lower(c.part_name) in named_parts for c in table.parts)
        }
        for node, table in sources:
            select = node.find_ancestor(exp.Select)
            sampled = node.args.get("sample") is not None or (
                node.args.get("version") is not None and select is not None and select.args.get("sample") is not None
            )
            if id(table) in domain_tables and sampled:
                raise Refused(
                    "domain-source", "BigQuery cannot check a whole table and read a native sample of it in the same "
                    "query. Remove TABLESAMPLE from that table to read the email domain part.",
                )
    owners = {id(column): table for _, table in sources for column in table.columns}

    def hint(found: Column | _Row) -> str:
        # A whole row read as one value, as in to_json(c), gets no part: its refusal names the row.
        if not isinstance(found, Column):
            return ""
        part = part_rules.refusal_hint(owners.get(id(found)), found, catalog.tables)
        if marked or len(sources) != 1 or found.part:
            return part
        if part and sum(table.name == sources[0][1].name for table in catalog.tables) > 1:
            # Keep the qualified configuration key for ambiguous table names.
            return part
        # For a plain preview keep the actionable count the current editor
        # supports. A grouped or filtered request still gets the opt-in hint.
        return _count_alternative(tree, sources[0], found, catalog) or part

    swaps: list[tuple[exp.Literal, str]] = []
    typed_tokens: list[Column] = []
    settled_outputs = None
    text_pieces = None
    json_key_columns: frozenset[int] = frozenset()
    json_output_width = None
    searches: list[phi_rules.Search] = []
    domain_tests: tuple[tuple[_DomainOrigin, tuple[str, ...]], ...] = ()
    # Before PHI's own hidden-column check: a secret name is hidden in both modes, and the
    # database's missing-column error would not say the owner hid it.
    _refuse_owner_hidden(tree, sources)
    if phi:
        swaps, pieces, searches = phi_rules.check_query(tree, sources, phi.fakes, words, dialect, searchable)
        text_pieces = phi_rules.cut_pieces(tree, pieces)
        text_columns: frozenset[int] | None = frozenset()
        settled_outputs = _settled_outputs(tree, sources)
    else:
        token_column = _token_column_finder(sources)
        _refuse_typed_filters(tree, token_column, dialect, hint)
        _refuse_small_areas(tree, sources, named_parts)
        if check_domains:
            domain_tests = _domain_tests(tree, sources, named_parts, catalog)
        trace = (_NativeJsonTrace(sources, dialect, pseudo, named_parts)
                 if any(_native_json(c) for _, table in sources for c in table.columns) else None)
        pieces, searches = phi_rules.check_text(
            tree, sources, words, searchable, dialect=dialect, scoped=trace,
            cleaned=lambda c: c.clean_text and not c.kind and c.detected != JSON_KEYS,
        )
        if trace is not None:
            projected = trace.outputs(tree)
            json_key_columns = frozenset(i for i, (_, protected) in enumerate(projected) if protected)
            json_output_width = len(projected) if json_key_columns else None
        text_pieces = phi_rules.cut_pieces(tree, pieces)
        _refuse_token_math(tree, token_column, sources, dialect, pseudo, sql, hint)
        text_columns = _text_output_columns(tree, sources)
        if text_columns is not None:
            text_columns |= json_key_columns
        typed_tokens = _typed_token_uses(tree, token_column, dialect)
    typed_text = _typed_text(tree, {id(search.pattern) for search in searches if search.pattern is not None})
    # After cut_pieces, which leaves a piece's whole column where its start and length were,
    # and before the token subqueries, whose own SQL holds literals the client did not type.
    built_outputs = _built_outputs(tree, sources, dialect, pseudo, phi=phi is not None)
    columns = _read_columns(tree, sources)
    observed_columns = (
        _single_scope_columns(tree, sources) if observe_access and dialect == "postgres" and not allow_functions else None
    )
    if marked:
        # Report the resolved reads without tracing generated SQL or making an unknown receipt available.
        people = {(id(ref.table), id(ref.person)): (ref.table, ref.person) for ref in marked}
        for reads in (columns, observed_columns):
            if reads is not None:
                seen = {(id(table), id(column)) for table, column in reads}
                reads.extend(pair for identity, pair in people.items() if identity not in seen)
    references = _references(sources)

    for column in tree.find_all(exp.Column):
        if ascii_lower(column.name) in pseudo:
            column.set("this", exp.to_identifier(pseudo_column_alias(column.name)))

    # Before the tables become token subqueries, after which a column no longer finds its table.
    # A search on a marked table copies no condition: one such as customer_id = 7 would narrow its
    # first query to fewer people than the minimum, and the search-rows and search-too-long
    # refusals would then state a fact about them.
    marked_names = groups_only or {}
    narrowing = [
        None if search.table.display_name in marked_names else _narrowing(search, sources)
        for search in searches
    ]

    # Every table is replaced, not only those with personal columns: the subquery's column list
    # is what keeps a column the catalog does not hold away from the agent.
    _refuse_shared_names(tree, sources, dialect)
    uses_key = False
    served_parts: dict[int, tuple[Table, list[Column]]] = {}  # each subquery that serves a part
    # One cutoff for the query and the first queries of its searches, which read its tables alike.
    observation_fields = trace_labels.observation_projection(tree, sources, dialect) if (
        phi and phi.trace_labels and not searches and not marked_names
    ) else ()
    cutoff = phi.cutoff() if phi else None
    for node, table in sources:
        _unqualify_columns(tree, node, table, catalog)
        subquery = _token_subquery(node, table, catalog, cutoff, pseudo, named_parts, bool(observation_fields))
        node.replace(subquery)
        listed = [c for c in table.parts if ascii_lower(c.part_name) in named_parts]
        if listed:
            served_parts[id(subquery)] = (table, listed)
        if phi:
            uses_key = uses_key or any(c.change == phi_rules.FAKE for c in table.columns)
        else:
            uses_key = uses_key or bool(table.personal)
    def search_reads_now() -> tuple[SearchRead, ...]:
        # After the tables were replaced, so each copied condition reads as the second query does.
        return tuple(_search_read(search, found, catalog, pseudo, cutoff) for search, found in zip(searches, narrowing))

    search_reads = search_reads_now()
    if searches:
        first = len(key_params(dialect)) + 1 if uses_key else 1
        for index, search in enumerate(searches):
            parameter = f"${first + index}" if dialect in ("duckdb", "postgres") else digest_parameter(index)
            search.node.replace(_digest_test(search, parameter, dialect))

    _leave_parts_out_of_stars(tree, served_parts, dialect)
    _cap_rows(tree, max_rows + 1)
    tree, domain_tail, domain_refusals, domain_labels = _guard_domain_result(tree, domain_tests, dialect)
    unique = list({id(t): t for _, t in sources}.values())

    def grouped_sql() -> tuple[str, tuple[group_rules.Count, ...], int]:
        if not marked:
            return _generate(tree, dialect), (), 0
        # Build the counts after tracing the client's columns. Copy the value checks separately
        # for logged and executed SQL: PHI stand-ins are swapped for tokens only in the latter.
        statement, counts, hidden_width = group_query.rewrite(tree, marked, dialect, group_names)
        return _generate(statement, dialect), counts, hidden_width

    log_sql, group_counts, group_sort_width = grouped_sql()
    for literal, token in swaps:
        literal.set("this", token)
        literal.set("is_string", True)
    if swaps:
        # Copied again from conditions that now hold the keyed tokens the database compares;
        # the first copies, which name the stand-ins, are what the audit log keeps.
        search_reads = tuple(
            replace(read, log_select=logged.select) for read, logged in zip(search_reads_now(), search_reads)
        )
    return Rewritten(
        sql=grouped_sql()[0] if swaps else log_sql,
        aggregate_in_list=aggregate_in_list,
        output_names=tuple(c.alias or (c.name if isinstance(c, exp.Column) else "") for c in tree.selects)
        if dialect == "duckdb" and (uses_key or searches) and not marked else (),
        tables=unique,
        uses_key=uses_key,
        text_columns=text_columns,
        json_key_columns=json_key_columns,
        json_output_width=json_output_width,
        columns=columns,
        observed_columns=observed_columns,
        log_sql=log_sql,
        typed_tokens=typed_tokens,
        settled_outputs=settled_outputs,
        observation_fields=observation_fields,
        text_pieces=text_pieces,
        typed_text=typed_text,
        built_outputs=built_outputs,
        references=references,
        named_columns=named_columns,
        searches=tuple(searches),
        search_reads=search_reads,
        parts=list({id(c): (t, c) for t, listed in served_parts.values() for c in listed}.values()),
        group_counts=group_counts,
        group_sort_width=group_sort_width,
        domain_tail=domain_tail,
        domain_refusals=domain_refusals,
        domain_labels=domain_labels,
    )


def digest_sql(column: exp.Expression, dialect: str) -> exp.Expression:
    """The md5 digest of a text column in lower-case hex, as both of a search's queries compute
    it, so their digests agree."""
    if dialect == "bigquery":
        return exp.Anonymous(this="TO_HEX", expressions=[exp.Anonymous(this="MD5", expressions=[column])])
    return exp.Anonymous(this="md5", expressions=[column])


# What a condition copied into a search's first query may hold: columns, constants, operators and
# functions that give a row the same answer in both queries. A function the database may answer
# differently from one statement to the next, such as now() or random(), would choose other rows
# in the first query than in the second, and so might a function the owner allowed, which
# pseudogate knows nothing about; a condition holding either stays out.
_NARROWING_NODES = (
    exp.Column, exp.Identifier, exp.Literal, exp.Boolean, exp.Null, exp.Paren, exp.Neg, exp.Not, exp.And, exp.Or,
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Is, exp.In, exp.Between,
    exp.Like, exp.ILike, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Cast, exp.TryCast, exp.DataType,
    exp.DataTypeParam, exp.Interval, exp.Case, exp.If, exp.Coalesce, exp.Lower, exp.Upper, exp.Length, exp.Abs,
    exp.Extract, exp.DateTrunc, exp.TimestampTrunc,
)  # fmt: skip
# Where a bare word such as YEAR or DAY is a unit, not a value.
_UNIT_HOLDERS = (exp.Interval, exp.Extract, exp.DateTrunc, exp.TimestampTrunc)
# Postgres reads a string holding one of these words, alone or beside a time as in 'today 10:00',
# as a date or time the statement starts at, so the two queries could read different dates.
_NOW_WORDS = frozenset({"now", "today", "tomorrow", "yesterday"})


def _narrowing(search: phi_rules.Search, sources: list) -> tuple[exp.Table, Table, list[exp.Expression]] | None:
    """The table ``search`` reads, as its node in ``sources``, with the conditions of its WHERE
    that its first query can hold too; None when there are none.

    The search must be an AND-ed condition of the WHERE of its own SELECT, in its NOT form or not.
    Another condition goes whole or not at all, and only one a row must meet to pass that WHERE,
    another of its AND-ed conditions, so nothing reached through OR or NOT goes by itself. It must
    hold nothing _NARROWING_NODES leaves out and read only columns of the same table that are not
    cleaned text, a token column as its token. Such a condition changes no answer: a row the
    second query keeps meets it, so the first query read that row's text, and a row that does not
    meet it is dropped whatever its text holds.
    """
    column = search.node.this
    while isinstance(column, exp.Paren):
        column = column.this
    read = phi_rules.read_source(column, sources)
    if read is None:
        return None
    node, table, _ = read
    where = column.find_ancestor(exp.Select).args.get("where")
    held = search.node
    parent = held.parent
    while isinstance(parent, exp.Paren):
        parent = parent.parent
    if isinstance(parent, exp.Not):
        held, parent = parent, parent.parent
    while isinstance(parent, (exp.Paren, exp.And)):
        parent = parent.parent
    if where is None or parent is not where:
        return None
    found = [
        condition for condition in _conjuncts(where.this)
        if condition is not held and _narrows(condition, node, sources)
    ]  # fmt: skip
    return (node, table, found) if found else None


def _conjuncts(condition: exp.Expression) -> list[exp.Expression]:
    """The conditions a row must each meet to meet ``condition``: the operands of its ANDs, each
    without the parentheses around it."""
    while isinstance(condition, exp.Paren):
        condition = condition.this
    if isinstance(condition, exp.And):
        return _conjuncts(condition.this) + _conjuncts(condition.expression)
    return [condition]


def _narrows(condition: exp.Expression, node: exp.Table, sources: list) -> bool:
    """Whether ``condition`` can be copied into the first query of a search on the table ``node``.

    It must read a column of that table: one that reads none, such as 1 = 1, chooses no rows of it,
    and a search-rows refusal would credit it with narrowing the read."""
    reads = False
    for part in condition.walk():
        if isinstance(part, exp.Column):
            read = phi_rules.read_source(part, sources)
            if read is None or read[0] is not node or _cleaned_text(read[2]):
                return False
            reads = True
        elif isinstance(part, exp.Var):
            if not isinstance(part.parent, _UNIT_HOLDERS):
                return False
        elif not isinstance(part, _NARROWING_NODES) or (
            isinstance(part, exp.Literal)
            and part.is_string
            and not _NOW_WORDS.isdisjoint(re.findall(r"[a-z]+", part.this.lower()))
        ):
            return False
    return reads


def _cleaned_text(column: Column) -> bool:
    """Whether ``column`` is text cleaned after the query runs, in PHI mode or by value detection."""
    return column.change == phi_rules.CLEAN or (column.clean_text and not column.kind)


def _search_read(
    search: phi_rules.Search,
    narrowing: tuple[exp.Table, Table, list[exp.Expression]] | None,
    catalog: Catalog,
    pseudo: frozenset[str],
    cutoff: int | None = None,
) -> SearchRead:
    """The first query of ``search``: the different texts of its column, with the conditions
    ``narrowing`` found, if any. ``cutoff`` is PHI mode's, for whose changes the table is read."""
    column = exp.column(search.column.name, quoted=True)
    # The digest is part of DISTINCT: a MySQL _ci collation, or a PAD SPACE one, would otherwise
    # take refund and Refund, or a text and the same text with spaces after it, for one text.
    select = exp.select(column, digest_sql(column.copy(), catalog.dialect)).distinct()
    unread = exp.Not(this=exp.Is(this=column.copy(), expression=exp.Null()))
    if narrowing is None:
        return SearchRead(select.from_(catalog.table_ref(search.table)).where(unread))
    node, table, conditions = narrowing
    # The table as the second query reads it, under the same name, so each condition finds its
    # columns there and a token column gives its token; but without TABLESAMPLE or another clause
    # that could leave out a row the second query reads.
    kept = {key: node.args[key].copy() for key in ("this", "db", "catalog", "alias") if node.args.get(key)}
    source = _token_subquery(exp.Table(**kept), table, catalog, cutoff, pseudo)
    select = select.from_(source).where(exp.and_(unread, *(condition.copy() for condition in conditions)))
    if cutoff is None:
        uses_key = bool(table.personal)
    else:
        uses_key = any(column.change == phi_rules.FAKE for column in table.columns)
    return SearchRead(select, uses_key=uses_key, narrowed=True)


def _digest_test(search: phi_rules.Search, parameter: str, dialect: str) -> exp.Expression:
    """The test that takes the place of ``search``: the digest of its column is among the digests
    bound as ``parameter``, $3 or a name, or for NOT LIKE and NOT ILIKE is not."""
    column = search.node.this
    while isinstance(column, exp.Paren):
        column = column.this
    if dialect == "sqlite":
        test = exp.Anonymous(this="pseudogate_match", expressions=[
            digest_sql(column, dialect), exp.Placeholder(this=parameter),
        ])
        return exp.Paren(this=exp.Not(this=test) if search.negated else test)
    test = sqlglot.parse_one(_DIGEST_TESTS[dialect], read=dialect)
    test.set("this", digest_sql(column, dialect))
    marker = parameter if parameter.startswith("$") else ("@" if dialect == "bigquery" else ":") + parameter
    test.find(exp.Placeholder, exp.Parameter).replace(exp.maybe_parse(marker, dialect=dialect))
    return exp.Paren(this=exp.Not(this=exp.Paren(this=test)) if search.negated else test)


def _generate(tree: exp.Expression, dialect: str) -> str:
    # MySQL runs the SQL inside a /*! ... */ comment, and MariaDB inside /*M! ... */, so no
    # comment of the client's reaches them.
    return tree.sql(dialect=dialect, comments=dialect != "mysql")


def _references(sources: list[tuple[exp.Table, Table]]) -> dict[str, Table]:
    found: dict[str, Table | None] = {}
    for node, table in sources:
        name = ascii_lower(node.alias_or_name)
        found[name] = table if found.get(name, table) is table else None
    return {name: table for name, table in found.items() if table is not None}


# Clauses that only choose rows: a literal there is never returned.
_FILTER_CLAUSES = (exp.Where, exp.Having, exp.Qualify, exp.Limit, exp.Offset)


def _typed_text(tree: exp.Expression, search_patterns: set[int]) -> tuple[str, ...]:
    """The distinct text literals of a query that sit outside a filter, in the order typed."""
    found: dict[str, None] = {}
    for node in tree.find_all(exp.Literal):
        if id(node) in search_patterns or not node.is_string or not str(node.this).strip():
            continue
        if node.find_ancestor(*_FILTER_CLAUSES) is not None:
            continue
        if _in_join_condition(node):
            continue
        parent = node.parent
        if _is_date_part_unit(node):
            continue
        if isinstance(parent, exp.Cast) and not parent.to.is_type(*exp.DataType.TEXT_TYPES):
            continue  # DATE '2024-01-01' is read as a date, not returned as text
        found.setdefault(str(node.this))
    return tuple(found)


# A date part or unit word names no person. Format and parse functions are not skipped:
# strftime and to_char copy any text that is not a format code into their result.
_DATE_PART_NODES = (exp.DateTrunc, exp.TimestampTrunc, exp.Extract)
_DATE_PART_FUNCTIONS = frozenset(
    {"date_part", "datepart", "date_trunc", "datetime_trunc", "timestamp_trunc", "time_trunc", "extract"}
)
_DATE_PART_UNITS = frozenset(
    {
        "year", "quarter", "month", "week", "day", "hour", "minute", "second", "millisecond", "microsecond",
        "dow", "doy", "dayofweek", "dayofyear", "dayofmonth", "isodow", "isoyear", "epoch", "decade",
        "century", "millennium", "weekday", "yearweek", "isoweek", "julian", "timezone", "date", "time",
    }
)  # fmt: skip


def _is_date_part_unit(literal: exp.Literal) -> bool:
    """Whether a text literal is the unit word of a date function, such as 'dow' in date_part('dow', d)."""
    parent = literal.parent
    named = isinstance(parent, _DATE_PART_NODES) or (
        isinstance(parent, exp.Anonymous) and str(parent.this).lower() in _DATE_PART_FUNCTIONS
    )
    return named and str(literal.this).strip().lower() in _DATE_PART_UNITS


def _in_join_condition(node: exp.Expression) -> bool:
    child = node
    while child.parent is not None:
        if isinstance(child.parent, exp.Join) and child is child.parent.args.get("on"):
            return True
        child = child.parent
    return False


def _joined_columns(tree: exp.Select, sources: list[tuple[exp.Table, Table]]) -> list[tuple[Table, Column]] | None:
    """Resolve only a direct two-table join with explicit, qualified inputs."""
    (left, first), (right, second) = sources
    source = tree.args.get("from_")
    joins = tree.args.get("joins") or []
    if (source is None or source.this is not left or len(joins) != 1 or joins[0].this is not right
        or first is second or any(tree.args.get(key) for key in ("distinct", "windows", "having", "qualify"))):
        return None
    join = joins[0]
    if (not join.args.get("on") or join.args.get("using") or join.method
        or join.side not in ("", "LEFT") or join.kind not in ("", "INNER", "OUTER")):
        return None
    visible = {}
    for node, table in sources:
        alias = node.args.get("alias")
        if (alias and alias.args.get("columns")) or any(node.args.get(k) for k in ("joins", "pivots", "laterals")):
            return None
        qualifier = normalize(alias.this if alias else node.this, "postgres")
        if qualifier in visible:
            return None
        visible[qualifier] = {c.name for c in table.columns if not c.hidden}
    aliases = [normalize(item.args["alias"], "postgres") for item in tree.expressions if isinstance(item, exp.Alias)]
    if len(aliases) != len(set(aliases)) or tree.find(exp.Star):
        return None
    picked = set()
    for column in tree.find_all(exp.Column):
        if column.args.get("catalog") or column.args.get("db") or not isinstance(column.this, exp.Identifier):
            return None
        name = normalize(column.this, "postgres")
        ref = column.args.get("table")
        if ref is None:
            # Only the top-level ORDER BY can use a standalone output alias here.
            ordered = column.parent
            if (isinstance(ordered, exp.Ordered) and ordered.parent is tree.args.get("order")
                and name in aliases and all(name not in names for names in visible.values())):
                continue
            return None
        qualifier = normalize(ref, "postgres")
        if qualifier not in visible or name not in visible[qualifier]:
            return None
        picked.add((qualifier, name))
    return [(table, c) for qualifier, (_, table) in zip(visible, sources, strict=True)
            for c in table.columns if (qualifier, c.name) in picked]


def _single_scope_columns(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> list[tuple[Table, Column]] | None:
    # A CTE may never run. Do not infer its accesses from the legacy candidates.
    if (not isinstance(tree, exp.Select) or len(sources) > 2
        or any(tree.args.get(key) for key in ("with_", "laterals"))
        or any(query is not tree for query in tree.find_all(exp.Query))):
        return None
    if len(sources) == 2:
        return _joined_columns(tree, sources)
    if any(tree.args.get(key) for key in ("joins", "group", "having")):
        return None
    distinct = tree.args.get("distinct")
    if (tree.args.get("order") or (distinct is not None and distinct.args.get("on"))) and any(
        isinstance(item, exp.Alias) for item in tree.expressions
    ):
        return None
    if not sources:
        return [] if tree.args.get("from_") is None else None
    node, table = sources[0]
    source = tree.args.get("from_")
    if source is None or source.this is not node or any(node.args.get(key) for key in ("laterals", "pivots")):
        return None
    alias = node.args.get("alias")
    if alias is not None and alias.args.get("columns"):
        return None
    qualifier = normalize(alias.this if alias else node.this, "postgres")
    named = {column.name for column in table.columns if not column.hidden}
    picked = set()
    for column in tree.find_all(exp.Column):
        ref = column.args.get("table")
        schema = column.args.get("db")
        if (ref is not None and normalize(ref, "postgres") != qualifier
            or schema is not None and normalize(schema, "postgres") != table.schema
            or column.args.get("catalog")):
            return None
        if isinstance(column.this, exp.Star):
            picked.update(named)
        else:
            name = normalize(column.this, "postgres")
            if name not in named:
                return None
            picked.add(name)
    for star in tree.find_all(exp.Star):
        if star.parent is tree:
            picked.update(named)
        elif not isinstance(star.parent, (exp.Count, exp.Column)):
            return None
    return [(table, column) for column in table.columns if column.name in picked]


def _read_columns(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> list[tuple[Table, Column]]:
    """The catalog columns a query reads, for the audit log. A hidden column is never one: its value is not served.

    A column counts when the query names it or a field of it, as in ``intake.name``, and every
    column of a table counts when the query reads the table whole: ``*``, ``t.*``,
    ``COLUMNS()``, a ``#2`` position, a natural join or a whole-row reference such as
    ``to_json(t)``. Names are matched without following scopes, so a name two tables share
    counts for both: the list errs toward more columns than the query reads.
    """
    named: set[tuple[str, str]] = set()  # (qualifier, or "" when unqualified; column name)
    whole: set[str] = set()  # qualifiers read whole; "" means every table
    # Each qualifier that may be a column whose field is read, as intake in intake.name or
    # p.intake.name, which sqlglot reads as a column named name: (its qualifier or ""; its name).
    fields: set[tuple[str, str]] = set()
    for node in tree.find_all(exp.Column):
        qualifier = ascii_lower(node.table) if node.table else ""
        if isinstance(node.this, exp.Star):
            whole.add(qualifier)
        else:
            named.add((qualifier, ascii_lower(node.name)))
        parts = [ascii_lower(part) for part in (node.table, node.db, node.catalog)]
        fields |= {(outer, name) for name, outer in zip(parts, parts[1:] + [""]) if name}
    for join in tree.find_all(exp.Join):
        for identifier in join.args.get("using") or []:
            named.add(("", ascii_lower(identifier.name)))
        if str(join.args.get("method") or "").upper() == "NATURAL":
            whole.add("")
    if any(not isinstance(star.parent, (exp.Count, exp.Column)) for star in tree.find_all(exp.Star)):
        whole.add("")
    # COLUMNS('e.*') and COLUMNS(lambda) pick columns by pattern, which is not traced.
    if any(True for _ in tree.find_all(exp.Columns, exp.PositionalColumn)):
        whole.add("")

    chosen: dict[int, set[str]] = {}
    for node, table in sources:
        reference = ascii_lower(node.alias_or_name)
        names = {ascii_lower(c.name) for c in table.columns if not c.hidden}  # a hidden column is never read
        picked = chosen.setdefault(id(table), set())
        row_read = any(q == "" and n == reference and n not in names for q, n in named)
        if whole & {"", reference} or row_read:
            picked.update(names)
        else:
            picked.update(n for q, n in named if q in ("", reference) and n in names)
            picked.update(n for q, n in fields if (q == reference or (q == "" and n != reference)) and n in names)
    read: list[tuple[Table, Column]] = []
    for table in {id(t): t for _, t in sources}.values():
        read += [(table, c) for c in table.columns if ascii_lower(c.name) in chosen[id(table)]]
    return read


def _text_output_columns(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> frozenset[int] | None:
    """Which output columns may carry text detected by value that needs cleaning.

    Traced only for one plain SELECT whose output columns line up with its select list. The
    trace is by name: a select item is marked when it mentions such a column, a table (a
    whole-row read such as ``to_json(s)``) that has one, or an earlier marked item's alias.
    Anything it cannot follow (stars, ``COLUMNS()``, ``#2`` positions, ``SELECT AS STRUCT``, subqueries, set operations, CTEs, column
    alias lists, table functions) gives None, which means every output column is cleaned.
    """
    flagged, holders = set(), set()
    for node, table in sources:
        for column in table.columns:
            if column.clean_text and column.detected != JSON_KEYS:
                flagged.add(ascii_lower(column.name))
                holders.add(ascii_lower(node.alias_or_name))
    if not flagged:
        return frozenset()
    if not isinstance(tree, exp.Select) or len(list(tree.find_all(exp.Select))) != 1:
        return None
    if any(isinstance(n, exp.Star) and not isinstance(n.parent, exp.Count) for n in tree.find_all(exp.Star)):
        return None
    if any(True for _ in tree.find_all(exp.Columns, exp.PositionalColumn, exp.Unnest, exp.Lateral, exp.Pivot, exp.Values, exp.With)):
        return None
    if tree.args.get("kind"):  # BigQuery SELECT AS STRUCT / AS VALUE: the output is one value, not the select list
        return None
    if any(alias.args.get("columns") for alias in tree.find_all(exp.TableAlias)):
        return None
    marked = flagged | holders
    found: set[int] = set()
    changed = True
    while changed:
        changed = False
        for index, item in enumerate(tree.expressions):
            if index in found:
                continue
            if any(ascii_lower(c.name) in marked for c in item.find_all(exp.Column)):
                found.add(index)
                changed = True
                if item.alias:
                    marked = marked | {ascii_lower(item.alias)}
    return frozenset(found)


def _settled_outputs(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> tuple[str | None, ...] | None:
    """For one plain SELECT, each output column's name when it is a bare reference to a column
    whose PHI change the database already made, on a table this SELECT reads directly; None for
    any other output.

    Every change but cleaning in this process is made in the database: a stand-in, a year, the
    first 3 ZIP digits, an age, a number, or a column listed as public passed as stored. The
    cleaner must leave those alone, since the finder can read a year such as 1951 as an age or a
    ZIP3 as a code and change it again. A star over catalog tables stands for their columns as
    PHI mode serves them, in FROM order. The check follows the reference, not the output name, so
    ``notes AS state`` is still cleaned. An unqualified name counts only when every relation in
    the FROM is a catalog table and each that has the name changes it in the database. Anything
    else, such as a CTE, a subquery, a set operation, or a star with EXCLUDE or over a USING or
    NATURAL join, gives None for the whole query, and then every output is cleaned.
    """
    if not isinstance(tree, exp.Select) or tree.args.get("kind"):
        return None
    catalog_tables = {id(node): table for node, table in sources}
    relations: dict[str, Table | None] = {}
    from_ = tree.args.get("from_")
    joins = tree.args.get("joins") or []
    for relation in [from_.this if from_ else None, *(join.this for join in joins)]:
        if relation is None:
            continue
        table = catalog_tables.get(id(relation)) if isinstance(relation, exp.Table) else None
        relations[ascii_lower(relation.alias_or_name)] = table
    if tree.args.get("laterals"):
        return None
    aliases = {ascii_lower(item.alias) for item in tree.expressions if isinstance(item, exp.Alias)}
    outputs: list[str | None] = []
    for item in tree.expressions:
        inner = item.this if isinstance(item, exp.Alias) else item
        if isinstance(inner, exp.Star):
            # A USING or NATURAL join merges columns of the same name, so the star's columns
            # no longer line up with the tables'.
            if any(inner.args.values()) or any(j.args.get("using") or j.args.get("method") for j in joins):
                return None
            tables = list(relations.values())
        elif isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star):
            if any(inner.this.args.values()) or inner.args.get("db") is not None:
                return None
            tables = [relations.get(ascii_lower(inner.table))]
        else:
            outputs.append(item.alias_or_name if _reads_settled(inner, relations, aliases) else None)
            continue
        if not tables or any(table is None for table in tables):
            return None
        for table in tables:
            outputs.extend(_served_outputs(table))
    return tuple(outputs)


def _served_outputs(table: Table) -> list[str | None]:
    """A star's outputs for one table, as _token_subquery serves it: removed and withheld columns
    are left out, and a table with none left answers one placeholder column."""
    served = [c for c in table.columns if c.change not in phi_rules.HIDDEN]
    if not served:
        return [None]
    return [None if c.change == phi_rules.CLEAN else c.name for c in served]


def _reads_settled(item: exp.Expression, relations: dict[str, Table | None], aliases: set[str]) -> bool:
    if not isinstance(item, exp.Column) or item.args.get("db") is not None:
        return False
    name = ascii_lower(item.name)

    def settled_in(table: Table) -> bool | None:
        # Names that differ only in case are two columns on a case-sensitive database; both must be settled.
        changes = [c.change for c in table.columns if ascii_lower(c.name) == name]
        return all(change != phi_rules.CLEAN for change in changes) if changes else None

    if item.table:
        table = relations.get(ascii_lower(item.table))
        return table is not None and settled_in(table) is True
    if name in aliases or not relations or any(table is None for table in relations.values()):
        return False
    found = [settled for table in relations.values() if (settled := settled_in(table)) is not None]
    return bool(found) and all(found)


def _parse_one(sql: str, catalog: Catalog) -> exp.Expression:
    dialect = catalog.dialect
    try:
        parsed = parse_duckdb(sql) if dialect == "duckdb" else sqlglot.parse(sql, read=dialect)
        statements = [s for s in parsed if s is not None]
    except ParseError as error:
        if dialect == "mysql" and _is_mysql_command(sql):
            raise Refused("read-only", READ_ONLY_MESSAGE) from None
        detail = error.errors[0] if error.errors else {}
        where = f" (line {detail.get('line')}, column {detail.get('col')})" if detail else ""
        description = detail.get("description", "syntax error")
        raise Refused(
            "parse", f"The query is not valid {DIALECT_NAMES[dialect]} SQL: {description}{where}."
        ) from None
    if len(statements) != 1:
        raise Refused("statements", "Send exactly one SELECT statement at a time.")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        words = _schema_statement(tree, catalog)
        if words:
            raise _schema_refusal(words)
        raise Refused("read-only", "pseudogate is read-only: only SELECT queries run.")
    return tree


def _is_mysql_command(sql: str) -> bool:
    """Whether SQL sqlglot could not parse is a MySQL statement or clause that is no plain read:
    HANDLER, DO, or SELECT ... INTO OUTFILE or DUMPFILE."""
    try:
        tokens = sqlglot.Dialect.get_or_raise("mysql").tokenize(sql)
    except TokenError:
        return False
    if tokens and tokens[0].text.upper() in MYSQL_COMMAND_WORDS:
        return True
    return any(
        first.token_type == TokenType.INTO and second.text.upper() in MYSQL_FILE_TARGETS
        for first, second in zip(tokens, tokens[1:])
    )


def _check_nodes(tree: exp.Expression, catalog: Catalog, allowed: frozenset[str]) -> None:
    dialect = catalog.dialect
    for node in tree.walk():
        if isinstance(node, WRITE_NODES):
            words = _schema_statement(node, catalog)
            if words:
                raise _schema_refusal(words)
            raise Refused("read-only", READ_ONLY_MESSAGE)
        if isinstance(node, PARAMETER_NODES):
            raise _parameter_refusal(node, dialect)
        # Only the MySQL dialect keeps a hint: for the others sqlglot reads /*+ ... */ as a comment
        # and writes it back as /* + ... */, which no server reads as a hint.
        if dialect == "mysql" and isinstance(node, exp.Hint):
            raise Refused(
                "hint",
                "Optimizer hints (/*+ ... */) are not accepted: a hint can change a server setting for the "
                "query, such as its time limit. Send the query without it.",
            )
        if isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)):
            name = node.name
            if _is_quantified_array(node):
                continue
            if isinstance(node.parent, exp.Dot) or ascii_lower(name) not in allowed:
                raise Refused(
                    "function",
                    f"Function {name}() is not available through pseudogate. Use standard SQL "
                    "functions, or ask the server owner to add it to allow_functions.",
                )
        elif isinstance(node, DENIED_FUNCTIONS):
            raise Refused(
                "function", f"{node.sql(dialect=dialect)} reads outside the database tables and is refused."
            )
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise Refused(
                "table-function",
                f"Table functions are not available through pseudogate; {TABLE_FUNCTION_HINT}",
            )


def _parameter_refusal(node: exp.Expression, dialect: str) -> Refused:
    # In MySQL @name is a user variable and @@name a system variable, not a parameter. A user
    # variable carries a value from one statement to the next, and a system variable reads a
    # server setting.
    if dialect == "mysql" and isinstance(node, exp.SessionParameter):
        return Refused("variable", f"System variables such as @@{node.name} are not available through pseudogate.")
    if dialect == "mysql" and isinstance(node, exp.Parameter):
        return Refused(
            "variable",
            f"User variables such as @{node.name} are not available through pseudogate; "
            "write values into the SQL instead.",
        )
    return Refused("parameter", PARAMETER_REFUSAL)


def _schema_statement(node: exp.Expression, catalog: Catalog) -> str | None:
    """The statement's leading words when it asks which tables and columns there are, such as
    DESCRIBE or SHOW TABLES; None for any other statement."""
    if isinstance(node, exp.Describe):
        return "DESCRIBE"
    if isinstance(node, exp.Summarize):
        return "SUMMARIZE"
    # Outside DuckDB, SUMMARIZE orders parses as a column named summarize under the alias orders.
    if isinstance(node, exp.Alias) and isinstance(node.this, exp.Column) and not node.this.table:
        named = node.this.this
        if isinstance(named, exp.Identifier) and not named.quoted and named.name.upper() == "SUMMARIZE":
            return "SUMMARIZE"
    if isinstance(node, exp.Pragma):
        # PRAGMA name = value sets a setting, whatever its name.
        name = ascii_lower(node.this.name) if isinstance(node.this, (exp.Anonymous, exp.Column)) else ""
        return f"PRAGMA {name}" if name in SCHEMA_PRAGMAS else None
    if isinstance(node, exp.Show):
        words = str(node.name).upper().split()
    elif isinstance(node, exp.Command) and str(node.name).upper() == "SHOW":
        rest = node.args.get("expression")
        words = (rest.name if isinstance(rest, exp.Expression) else str(rest or "")).split()
    else:
        return None
    for i, word in enumerate(words[:2]):
        if word.upper() in SCHEMA_SHOW_WORDS:
            return " ".join(["SHOW", *(w.upper() for w in words[: i + 1])])
    # DuckDB's SHOW followed by a table's name describes that table.
    if catalog.dialect == "duckdb" and len(words) == 1:
        try:
            named = exp.to_table(words[0], dialect=catalog.dialect)
        except (ParseError, ValueError):
            return None
        if catalog.resolve(named) is not None:
            return "SHOW"
    return None


def _schema_refusal(words: str) -> Refused:
    message = f"{words} is not run: pseudogate runs only SELECT queries. {USE_SCHEMA_HINT}"
    if words == "SUMMARIZE":
        message += " For counts, averages and ranges, run a SELECT with count, avg, min and max."
    return Refused("use-schema", message)


def _cte_name(cte: exp.CTE, dialect: str) -> str | None:
    alias = cte.args.get("alias")
    ident = alias.this if isinstance(alias, exp.TableAlias) else None
    return normalize(ident, dialect) if isinstance(ident, exp.Identifier) else None


def _is_cte_reference(table: exp.Table, dialect: str) -> bool:
    """True when the database will read this name from a WITH clause in scope.

    When unsure this answers False: the name is then treated as a real table, which
    is refused or tokenized, never read raw.
    """
    return _cte_for(table, dialect) is not None


def _cte_for(table: exp.Table, dialect: str) -> exp.CTE | None:
    """The CTE the database reads this name from, or None, as _is_cte_reference decides it."""
    if table.args.get("db") is not None or table.args.get("catalog") is not None:
        return None
    if not isinstance(table.this, exp.Identifier):
        return None
    name = normalize(table.this, dialect)
    child, node = table, table.parent
    while node is not None:
        if isinstance(node, exp.With):
            ctes = node.expressions
            index = next((i for i, cte in enumerate(ctes) if cte is child), None)
            if index is not None:
                # A CTE sees the CTEs before it. A recursive one also sees itself, but
                # only in its recursive term: the right arm of a two-branch UNION. In the
                # anchor arm, and in any other set operation, DuckDB reads the real
                # table of that name, so there the name must be treated as that table.
                visible = list(ctes[:index])
                if node.args.get("recursive") and _in_recursive_term(table, ctes[index].this):
                    visible.append(ctes[index])
                found = next((cte for cte in visible if _cte_name(cte, dialect) == name), None)
                if found is not None:
                    return found
        else:
            with_ = node.args.get("with_")
            if isinstance(with_, exp.With) and child is not with_:
                found = next((cte for cte in with_.expressions if _cte_name(cte, dialect) == name), None)
                if found is not None:
                    return found
        child, node = node, node.parent
    return None


def _in_recursive_term(table: exp.Table, body: exp.Expression) -> bool:
    if not isinstance(body, exp.Union) or isinstance(body.this, exp.SetOperation):
        return False
    if any(body.args.get(key) for key in ("by_name", "side", "kind", "on")):
        return False
    node = table
    while node is not None and node is not body:
        if node is body.expression:
            return True
        node = node.parent
    return False


def _unqualify_columns(tree: exp.Expression, node: exp.Table, table: Table, catalog: Catalog) -> None:
    """Drop the schema from columns that name it with an unaliased table: main.customers.id.

    The table becomes a subquery named after the table alone, which a column naming the
    schema too no longer finds. BI tools such as Metabase write every column this way, and
    DuckDB and Postgres also find ``public.orders.id`` when the FROM item is plain ``orders``,
    so the column is matched against the schema the table resolved to, not the one written.
    """
    if node.args.get("alias") is not None:
        return
    dialect = catalog.dialect
    name = normalize(node.this, dialect)
    for column in tree.find_all(exp.Column):
        qualifier, db, written = (column.args.get(key) for key in ("table", "db", "catalog"))
        if not isinstance(qualifier, exp.Identifier) or not isinstance(db, exp.Identifier):
            continue
        if normalize(qualifier, dialect) != name or not catalog.same_name(db, table.schema):
            continue
        if written is not None and not (
            isinstance(written, exp.Identifier) and catalog.same_name(written, table.database or catalog.database)
        ):
            continue
        column.set("db", None)
        column.set("catalog", None)


def _refuse_shared_names(tree: exp.Expression, sources: list[tuple[exp.Table, Table]], dialect: str) -> None:
    """Refuse two different tables read under one name with no alias, such as main.orders and other.orders.

    Each becomes a subquery named after the table alone. In one FROM clause the database would
    refuse the two equal names, and a column that tells them apart by its schema, as
    ``other.orders.id`` does, loses the schema and could find the other table.
    """
    unaliased: dict[str, list[tuple[exp.Table, Table]]] = {}
    for node, table in sources:
        if node.args.get("alias") is None:
            unaliased.setdefault(normalize(node.this, dialect), []).append((node, table))
    qualified = {
        normalize(column.args["table"], dialect)
        for column in tree.find_all(exp.Column)
        if isinstance(column.args.get("db"), exp.Identifier) and isinstance(column.args.get("table"), exp.Identifier)
    }
    for name, found in unaliased.items():
        tables = list({id(table): table for _, table in found}.values())
        if len(tables) < 2:
            continue
        # The SELECT whose FROM clause each one sits in.
        scopes = {}
        for node, table in found:
            scopes.setdefault(id(node.find_ancestor(exp.Select)), set()).add(id(table))
        if name in qualified or any(len(ids) > 1 for ids in scopes.values()):
            listed = " and ".join(sorted(t.display_name for t in tables))
            raise Refused(
                "table-alias",
                f"{listed} are both read without an alias, and pseudogate names each table it reads by its "
                "name alone, so the two would share one name. Give each its own alias, such as "
                f"{tables[0].display_name} AS a, and name their columns through the aliases.",
            )


def _refuse_owner_hidden(tree: exp.Expression, sources: list[tuple[exp.Table, Table]]) -> None:
    """Refuse a query that names a column the owner hid.

    This says the owner hid it, where the database would only report a missing column. The
    message holds the column name, never a value.
    """
    column = phi_rules.first_named_column(tree, sources, lambda c: bool(c.hidden))
    if column is not None:
        raise Refused(
            "hidden-column",
            f"{column.name} is hidden. The owner hid this column, so it is left out of results and a query "
            "cannot name it. Call describe_table to see what each column comes back as.",
        )


def pseudo_column_alias(name: str) -> str:
    """The name the token subquery gives a pseudo-column such as _PARTITIONTIME. BigQuery reserves
    the pseudo-column's own name and selects it only under an alias, so the agent's references to
    it are renamed to this one."""
    return "pseudogate" + ascii_lower(name)


def _table_read(node: exp.Table, table: Table, catalog: Catalog, *, sampled: bool = True) -> exp.Table:
    ref = catalog.table_ref(table)
    for key in INNER_TABLE_ARGS:
        if (expr := node.args.get(key)) is not None and (sampled or key != "sample"):
            ref.set(key, expr.copy() if isinstance(expr, exp.Expression) else expr)
    return ref


def _token_subquery(
    node: exp.Table,
    table: Table,
    catalog: Catalog,
    birth_cutoff: int | None = None,
    pseudo: frozenset[str] = frozenset(),
    named_parts: frozenset[str] = frozenset(),
    observation: bool = False,
) -> exp.Subquery:
    """The subquery that stands in for a table, listing the catalog's columns and no other: tokens
    for personal columns, or with ``birth_cutoff`` set, every column's PHI mode change (phi.py).
    The table's pseudo-columns whose lowercase names are in ``pseudo`` are listed too, only when
    the query names them, so SELECT * reads what it reads on the table itself; then, last, so a
    position such as DuckDB's #2 counts the same columns with or without them, each served part
    whose lowercase name is in ``named_parts``, which _leave_parts_out_of_stars keeps out of *."""
    dialect = catalog.dialect
    unsupported = [
        key for key, value in node.args.items()
        if value not in (None, False, [])
        and key not in ("this", "db", "catalog", *INNER_TABLE_ARGS, *OUTER_TABLE_ARGS)
    ]
    if unsupported:
        clause = UNKEPT_CLAUSE_NAMES.get(unsupported[0], "That table clause")
        raise Refused(
            "table-clause",
            f"{clause} is not supported on {table.display_name}: pseudogate reads every table through a "
            "subquery of the columns it serves, and the clause cannot be kept there. Leave it out.",
        )
    inner = _table_read(node, table, catalog)
    projection = []
    for column in table.columns:
        if column.hidden:
            continue
        ref = exp.column(column.name, quoted=True)
        if birth_cutoff is not None and column.change != phi_rules.FAKE:
            changed = phi_rules.column_sql(column, ref, birth_cutoff, dialect)
            if changed is not None:
                projection.append(changed if changed is ref else exp.alias_(changed, column.name, quoted=True))
        elif column.kind:
            replacement = token_sql(ref, column.kind, dialect, column.type)
            if observation and column.name == "name":
                replacement = trace_labels.observation_name(replacement, dialect)
            projection.append(exp.alias_(replacement, column.name, quoted=True))
        elif dialect == "bigquery" and _native_json(column):
            # The BigQuery SDK decodes JSON numbers as floats. Read its JSON serialization, preserving SQL NULL.
            encoded = exp.If(this=exp.Is(this=ref.copy(), expression=exp.Null()), true=exp.Null(),
                             false=exp.Anonymous(this="TO_JSON_STRING", expressions=[ref]))
            projection.append(exp.alias_(encoded, column.name, quoted=True))
        elif column.sample_as_json and column.clean_text:
            # Use the sample's JSON representation so native scalars reach the same text cleaner.
            projection.append(exp.alias_(exp.Anonymous(this="to_json", expressions=[ref]), column.name, quoted=True))
        else:
            projection.append(ref)
    if not projection:
        # Every column is removed or withheld: the table still answers COUNT(*).
        projection.append(exp.alias_(exp.Literal.number(1), "pseudogate_no_columns", quoted=True))
    for name in table.pseudo_columns:
        if ascii_lower(name) in pseudo:
            projection.append(exp.alias_(exp.column(name), pseudo_column_alias(name), quoted=True))
    for column in table.parts:
        if birth_cutoff is None and ascii_lower(column.part_name) in named_parts:
            source = None
            if column.part == part_rules.DOMAIN:
                if table.external and dialect == "bigquery":
                    raise Refused(
                        "domain-source", f"BigQuery cannot guarantee that an external table stays on one version. "
                        f"Read the email domain part from a native BigQuery table instead of {table.display_name}.",
                    )
                if inner.args.get("sample") is not None:
                    source = _table_read(node, table, catalog, sampled=False)
            part = part_rules.sql(column, exp.column(column.name, quoted=True), dialect, sampled_from=source)
            projection.append(exp.alias_(part, column.part_name, quoted=True))
    subquery = exp.Subquery(this=exp.select(*projection).from_(inner))
    alias = node.args.get("alias") or exp.TableAlias(this=node.this.copy())
    subquery.set("alias", alias)
    for key in ("pivots", "joins", "laterals"):
        if node.args.get(key):
            subquery.set(key, node.args[key])
    return subquery


# Dialects whose * takes EXCLUDE or EXCEPT, which sqlglot writes for each from Star's except_.
_STAR_EXCEPT_DIALECTS = ("duckdb", "bigquery")


def _leave_parts_out_of_stars(
    tree: exp.Expression, served_parts: dict[int, tuple[Table, list[Column]]], dialect: str
) -> None:
    """Leave the parts a query names out of each * over a subquery that serves them, so * reads a
    table's served columns whether or not the query names a part.

    ``t.*`` over such a subquery keeps the part out by EXCLUDE on DuckDB, EXCEPT on BigQuery, and
    on Postgres and MySQL, which have neither, by naming the subquery's other columns instead. A
    bare * becomes each FROM item's own ``t.*`` in FROM order, which the database expands to the
    same columns, with the serving subqueries' handled as above. A bare * that cannot be split so,
    over a USING or NATURAL join, an item with no name, a lateral view or with modifiers of its own,
    takes the parts' names in EXCLUDE or EXCEPT on DuckDB and BigQuery, which also leaves out a
    column of the same name another item has; on Postgres and MySQL it cannot safely omit a domain
    part and asks for explicit output columns. Only a
    subquery or a CTE splits: ``x.*`` fails on BigQuery when an UNNEST item ``x`` holds no struct.
    DuckDB 1.1 does not parse a qualified name in EXCLUDE, as in ``* EXCLUDE (c.y)``, so a bare *
    never takes one.
    """
    if not served_parts:
        return
    for select in list(tree.find_all(exp.Select)):
        relations = _from_relations(select)
        if not any(id(relation) in served_parts for relation in relations):
            continue
        items: list[exp.Expression] = []
        for item in select.expressions:
            if isinstance(item, exp.Column) and isinstance(item.this, exp.Star):
                qualifier = ascii_lower(item.table)
                relation = next((r for r in relations if ascii_lower(r.alias_or_name) == qualifier), None)
                if relation is None or id(relation) not in served_parts or item.args.get("db") is not None:
                    items.append(item)
                else:
                    items += _star_without_parts(item, *served_parts[id(relation)], dialect)
            elif isinstance(item, exp.Star):
                items += _bare_star_without_parts(item, select, relations, served_parts, dialect)
            else:
                items.append(item)
        select.set("expressions", items)


def _star_without_parts(star: exp.Column, table: Table, listed: list[Column], dialect: str) -> list[exp.Expression]:
    """``t.*`` over a subquery serving ``listed``'s parts, without them."""
    if dialect in _STAR_EXCEPT_DIALECTS:
        kept = list(star.this.args.get("except_") or [])
        star.this.set("except_", kept + [exp.column(c.part_name, quoted=True) for c in listed])
        return [star]
    qualifier = star.args["table"]
    return [
        exp.Column(this=exp.to_identifier(column.name, quoted=True), table=qualifier.copy())
        for column in table.columns
        if not column.hidden
    ]


def _bare_star_without_parts(
    star: exp.Star,
    select: exp.Select,
    relations: list[exp.Expression],
    served_parts: dict[int, tuple[Table, list[Column]]],
    dialect: str,
) -> list[exp.Expression]:
    joins = select.args.get("joins") or []
    qualifiers = [_relation_qualifier(relation) for relation in relations]
    splittable = (
        not any(star.args.values())
        and not select.args.get("laterals")
        and all(qualifier is not None for qualifier in qualifiers)
        and not any(join.args.get("using") or str(join.args.get("method") or "").upper() == "NATURAL" for join in joins)
        and not any(relation.args.get("pivots") for relation in relations)
    )
    if not splittable:
        if dialect in _STAR_EXCEPT_DIALECTS:
            names = [c.part_name for r in relations if id(r) in served_parts for c in served_parts[id(r)][1]]
            kept = list(star.args.get("except_") or [])
            star.set("except_", kept + [exp.column(name, quoted=True) for name in dict.fromkeys(names)])
        elif any(column.part == part_rules.DOMAIN for relation in relations if id(relation) in served_parts
                 for column in served_parts[id(relation)][1]):
            raise Refused(
                "domain-star", "This SELECT * cannot omit the email domain part in this join. "
                "List the output columns or use table-qualified wildcards, such as customers.*.",
            )
        return [star]
    items: list[exp.Expression] = []
    kinds = [""] + [str(join.args.get("kind") or "").upper() for join in joins]
    for relation, qualifier, kind in zip(relations, qualifiers, kinds):
        if kind in ("SEMI", "ANTI"):
            continue  # its columns are not in the result
        whole = exp.Column(this=exp.Star(), table=qualifier)
        if id(relation) in served_parts:
            items += _star_without_parts(whole, *served_parts[id(relation)], dialect)
        else:
            items.append(whole)
    return items


def _relation_qualifier(relation: exp.Expression) -> exp.Identifier | None:
    """The name a column takes to read from a subquery or CTE in FROM, or None for any other item
    or one with no name."""
    alias = relation.args.get("alias")
    if not isinstance(relation, (exp.Subquery, exp.Table)):
        return None
    if isinstance(relation, exp.Table) and not (isinstance(relation.this, exp.Identifier) and not relation.args.get("db")):
        return None
    if isinstance(alias, exp.TableAlias) and isinstance(alias.this, exp.Identifier):
        return alias.this.copy()
    return relation.this.copy() if isinstance(relation, exp.Table) else None


# Tests of a value against one or more others, which cannot pick out the rows of a 3-digit area
# or a domain a part never holds.
_EQUALITY_TESTS = (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.In)


def _part_literal_tests(
    tree: exp.Expression, sources: list[tuple[exp.Table, Table]], named_parts: frozenset[str], kind: str
) -> list[tuple[Table, Column, str]]:
    """Each test of a ``kind`` part with =, <>, IN or a null-safe test against typed text, as the
    part's table and column and the text, in the order the SQL holds them."""
    if not named_parts:
        return []
    by_reference = {ascii_lower(node.alias_or_name): table for node, table in sources}
    by_name: dict[str, tuple[Table, Column]] = {}
    for _, table in sources:
        for column in table.parts:
            if column.part == kind:
                by_name.setdefault(ascii_lower(column.part_name), (table, column))
    if not by_name:
        return []

    def part(side: exp.Expression | None) -> tuple[Table, Column] | None:
        if not isinstance(side, exp.Column) or not isinstance(side.this, exp.Identifier):
            return None
        name = ascii_lower(side.name)
        table = by_reference.get(ascii_lower(side.table)) if side.table else None
        if table is None:
            return by_name.get(name)
        column = next((c for c in table.parts if c.part == kind and ascii_lower(c.part_name) == name), None)
        return None if column is None else (table, column)

    found = []
    for node in tree.find_all(*_EQUALITY_TESTS):
        if isinstance(node, exp.In):
            pairs = [(node.this, other) for other in node.expressions]
        else:
            pairs = [(node.this, node.expression), (node.expression, node.this)]
        for side, other in pairs:
            tested = part(side)
            if tested is not None and isinstance(other, exp.Literal) and other.is_string:
                found.append((*tested, str(other.this)))
    return found


def _refuse_small_areas(tree: exp.Expression, sources: list[tuple[exp.Table, Table]], named_parts: frozenset[str]) -> None:
    """Refuse testing a ZIP part with =, <> or IN against a 3-digit area it never holds
    (parts.small_area_refusal). The literal is a ZIP area, which names no one."""
    for _, column, literal in _part_literal_tests(tree, sources, named_parts, part_rules.ZIP3):
        message = part_rules.small_area_refusal(column, literal)
        if message:
            raise Refused("small-area", message)


_DomainOwner = tuple[Table, Column, exp.Table]


@dataclass(frozen=True)
class _DomainSet:
    left: _DomainOrigin
    right: _DomainOrigin
    intersection: bool


_DomainOrigin = _DomainOwner | _DomainSet
_DomainLayout = list[tuple[str, _DomainOrigin | None]]


def _domain_sources(origin: _DomainOrigin, dialect: str) -> exp.Query:
    if isinstance(origin, _DomainSet):
        left = _domain_sources(origin.left, dialect)
        right = _domain_sources(origin.right, dialect)
        operation = exp.Intersect if origin.intersection else exp.Union
        return operation(
            this=left.subquery() if isinstance(left, exp.SetOperation) else left,
            expression=right.subquery() if isinstance(right, exp.SetOperation) else right,
            distinct=True,
        )
    _, column, source = origin
    return part_rules.served_domains(column, source, dialect)


def _domain_example(origin: _DomainOrigin) -> _DomainOwner:
    while isinstance(origin, _DomainSet):
        origin = origin.left
    return origin


def _domain_set(left: _DomainOrigin | None, right: _DomainOrigin | None, operation: exp.SetOperation) -> _DomainOrigin | None:
    if isinstance(operation, exp.Except):
        return left
    if not left or not right:
        return (left or right) if isinstance(operation, exp.Intersect) else None
    return _DomainSet(left, right, isinstance(operation, exp.Intersect))


def _domain_tests(
    tree: exp.Expression, sources: list[tuple[exp.Table, Table]], named_parts: frozenset[str], catalog: Catalog
) -> tuple[tuple[_DomainOrigin, tuple[str, ...]], ...]:
    """Resolve literal tests against the domain part a scope actually reads, not a like-named column."""
    if not any(c.part == part_rules.DOMAIN and ascii_lower(c.part_name) in named_parts
               for _, table in sources for c in table.parts):
        return ()
    dialect = catalog.dialect
    physical = {id(node): table for node, table in sources}
    scopes = traverse_scope(tree)
    by_select = {id(scope.expression): scope for scope in scopes}
    layouts: dict[Scope, _DomainLayout | None] = {}
    relations: dict[Scope, dict[str, tuple[_DomainLayout | None, Table | None]]] = {}
    fold = (lambda name: name) if dialect == "postgres" else ascii_lower

    def name(identifier: exp.Identifier) -> str:
        return normalize(identifier, dialect) if dialect == "postgres" else ascii_lower(identifier.name)

    def resolve(side: exp.Expression, scope: Scope) -> _DomainOrigin | None:
        side = side.unnest()
        # Domain values are already lowercase. LOWER preserves their origin.
        while isinstance(side, exp.Lower):
            side = side.this.unnest()
        if not isinstance(side, exp.Column) or not isinstance(side.this, exp.Identifier):
            return None
        key = name(side.this)
        visible = relations.get(scope, {})
        if side.table:
            qualifier = name(side.args["table"])
            if qualifier not in visible and scope.can_be_correlated and scope.parent:
                return resolve(side, scope.parent)
            candidates = [visible[qualifier]] if qualifier in visible else []
        else:
            candidates = list(visible.values())
        if any(layout is None for layout, _ in candidates):
            return None
        matched = [owner for layout, _ in candidates for column, owner in layout if column == key]
        if not matched and not side.table and scope.can_be_correlated and scope.parent:
            return resolve(side, scope.parent)
        return matched[0] if len(matched) == 1 else None

    for scope in scopes:
        visible = relations[scope] = {}
        try:
            selected = scope.selected_sources
        except OptimizeError:
            layouts[scope] = None
            continue  # The database can report ambiguous source aliases.
        for alias, (node, source) in selected.items():
            table = physical.get(id(source))
            if table is None:
                layout = layouts.get(source) if isinstance(source, Scope) else None
            else:
                layout = [(fold(c.name), None) for c in table.columns if not c.hidden]
                layout += [(fold(n), None) for n in table.pseudo_columns]
                ref = _table_read(source, table, catalog, sampled=False)
                layout += [(fold(c.part_name), (table, c, ref) if c.part == part_rules.DOMAIN else None)
                           for c in table.parts if ascii_lower(c.part_name) in named_parts]
            if layout is not None and node.alias_column_names:
                layout = [(fold(key), owner) for key, (_, owner) in zip(node.alias_column_names, layout)] + layout[len(node.alias_column_names):]
            node_alias = node.args.get("alias")
            identifier = node_alias.this if node_alias is not None else node.this
            key = name(identifier) if isinstance(identifier, exp.Identifier) else fold(alias)
            visible[key] = layout, table
        if isinstance(scope.expression, exp.SetOperation) and not scope.expression.args.get("by_name"):
            branches = scope.set_operation_scopes
            left, right = (layouts.get(branch) for branch in branches) if len(branches) == 2 else (None, None)
            if left is not None and right is not None and len(left) == len(right):
                layouts[scope] = [
                    (key, _domain_set(a, b, scope.expression))
                    for (key, a), (_, b) in zip(left, right)
                ]
            else:
                layouts[scope] = None
            continue
        if not isinstance(scope.expression, exp.Select) or scope.expression.args.get("kind"):
            layouts[scope] = None
            continue
        output: _DomainLayout = []
        for item in scope.expression.expressions:
            if _is_star(item):
                star = item.this if isinstance(item, exp.Column) else item
                if any(star.args.values()) or any(j.args.get("using") or j.args.get("method")
                                                 for j in scope.expression.args.get("joins") or []):
                    break
                choices = ([visible[name(item.args["table"])]] if isinstance(item, exp.Column)
                           and name(item.args["table"]) in visible else list(visible.values()))
                if any(layout is None for layout, _ in choices):
                    break
                for layout, table in choices:
                    output.extend((key, owner) for key, owner in layout
                                  if table is None or table.has_name(key))
            else:
                operand = item.this if isinstance(item, exp.Alias) else item
                identifier = item.args.get("alias") if isinstance(item, exp.Alias) else getattr(operand.unnest(), "this", None)
                key = name(identifier) if isinstance(identifier, exp.Identifier) else fold(item.output_name)
                output.append((key, resolve(operand, scope)))
        else:
            layouts[scope] = [(fold(key), owner) for key, (_, owner) in zip(scope.outer_columns, output)] + output[len(scope.outer_columns):]
            continue
        layouts[scope] = None

    found: dict[tuple, tuple[_DomainOrigin, dict[str, None]]] = {}

    def identity(origin: _DomainOrigin) -> tuple:
        if isinstance(origin, _DomainSet):
            return origin.intersection, identity(origin.left), identity(origin.right)
        _, column, source = origin
        return id(column), source.sql(dialect=dialect)
    for test in tree.find_all(*_EQUALITY_TESTS):
        scope = by_select.get(id(test.find_ancestor(exp.Select)))
        if scope is None:
            continue
        pairs = ((test.this, other) for other in test.expressions) if isinstance(test, exp.In) else (
            (test.this, test.expression), (test.expression, test.this),
        )
        for side, literal in pairs:
            literal = literal.unnest()
            if isinstance(literal, exp.Literal) and literal.is_string and (owner := resolve(side, scope)):
                found.setdefault(identity(owner), (owner, {}))[1][literal.this] = None
    return tuple((owner, tuple(literals)) for owner, literals in found.values())


def _guard_domain_result(
    tree: exp.Expression, tests: tuple[tuple[_DomainOrigin, tuple[str, ...]], ...], dialect: str,
) -> tuple[exp.Expression, int, tuple[str, ...], dict[str, str | int]]:
    """Return both the requested rows and an internal refusal signal in one database statement."""
    checks: list[exp.Select] = []
    messages: list[str] = []
    for origin, literals in tests:
        table, column, _ = _domain_example(origin)
        asked = []
        for literal in literals:
            if literal == part_rules.OTHER:
                continue
            message = (part_rules.domain_refusal(table, column, literal) if not isinstance(origin, _DomainSet)
                       or literal != literal.lower() else
                       f"{column.part_name} does not hold '{literal}' on this combined result. "
                       f"Small and absent domains cannot be tested by name. Compare with '{part_rules.OTHER}' "
                       "to count small domains together.")
            if literal != literal.lower():
                raise Refused("small-domain", message)
            asked.append((literal, len(messages)))
            messages.append(message)
        if asked:
            checks.append(part_rules.unheld_domain_index(_domain_sources(origin, dialect), asked))
    if not checks:
        return tree, 0, (), {}

    taken = {ascii_lower(identifier.name) for identifier in tree.find_all(exp.Identifier)}

    def private(label: str) -> str:
        name = "pseudogate_domain_" + label
        while name in taken:
            name += "_"
        taken.add(name)
        return name

    status_name, rows_name, page_name, marker = (
        private("check"), private("rows"), private("page"), private("present"),
    )
    failures = checks[0]
    for check in checks[1:]:
        failures = failures.union(check, distinct=False)
    failure_name = private("failure")
    status = exp.select(exp.alias_(exp.Min(this=exp.column("failed", quoted=True)), failure_name, quoted=True))
    status = status.from_(failures.subquery("domain_checks"))
    failed = exp.column(failure_name, table=status_name, quoted=True)
    labels = _disambiguate_domain_page(tree, private, dialect)
    order_by, sort_count = _guarded_result_order(tree, private, dialect)
    values = exp.select("*", exp.alias_(exp.Literal.number(1), marker, quoted=True)).from_(tree.subquery(page_name, copy=False), copy=False)
    answer = exp.select(exp.Column(this=exp.Star(), table=exp.to_identifier(rows_name)), failed.copy())
    answer = answer.from_(status.subquery(status_name)).join(
        values.subquery(rows_name, copy=False), join_type="LEFT", on=exp.Is(this=failed, expression=exp.Null()), copy=False,
    )
    if order_by:
        answer.set("order", order_by)
    return answer, sort_count + 2, tuple(messages), labels


def _disambiguate_domain_page(
    tree: exp.Expression, private: Callable[[str], str], dialect: str,
) -> dict[str, str | int]:
    """A MySQL derived table must have unique labels, and DuckDB renames duplicates in it."""
    if dialect not in ("duckdb", "mysql"):
        return {}
    while isinstance(tree, exp.SetOperation) and not tree.args.get("by_name"):
        tree = tree.this.unnest()
    if not isinstance(tree, exp.Select):
        return {}
    relations = _from_relations(tree)
    projections = []
    for item in tree.expressions:
        if not _is_star(item):
            projections.append(item)
            continue
        qualified = isinstance(item, exp.Column)
        star = item.this if qualified else item
        if any(star.args.get(key) for key in star.args if key != "except_") or (
            not qualified and any(j.args.get("using") or j.args.get("method") for j in tree.args.get("joins") or [])
        ):
            return {}
        selected = [r for r in relations if not qualified or r.alias_or_name == item.table]
        if not selected:
            return {}
        excluded = {ascii_lower(column.name) for column in star.args.get("except_") or []}
        for relation in selected:
            source = _cte_for(relation, dialect) if isinstance(relation, exp.Table) else relation
            if not isinstance(source, (exp.CTE, exp.Subquery)) or not isinstance(source.this, exp.Select):
                return {}
            names = source.this.named_selects
            if len(names) != len(source.this.expressions) or any(not name or name == "*" for name in names):
                return {}
            alias_columns = relation.alias_column_names or source.alias_column_names
            names = list(alias_columns) + names[len(alias_columns):]
            projections.extend(exp.column(name, table=relation.alias_or_name, quoted=True)
                               for name in names if ascii_lower(name) not in excluded)
    seen: dict[str, int] = {}
    restore: dict[str, str | int] = {}
    for index, item in enumerate(projections):
        name = item.alias_or_name
        key = ascii_lower(name) if name else item.sql(dialect=dialect)
        if key not in seen:
            seen[key] = index
            continue
        alias = private("label")
        value = item.this if isinstance(item, exp.Alias) else item
        projections[index] = exp.alias_(value, alias, quoted=True, copy=False)
        restore[alias] = name or seen[key]
    if restore:
        tree.set("expressions", projections)
    return restore


def _guarded_result_order(tree: exp.Expression, private: Callable[[str], str], dialect: str) -> tuple[exp.Order | None, int]:
    """Carry the order of the limited inner page through the outer check join."""
    if (order := tree.args.get("order")) is None:
        return None, 0
    outside = order.copy()
    projections = tree.selects
    extra = 0
    for inside_key, key in zip(order.expressions, outside.expressions):
        value = inside_key.this
        if _position(value) is not None or isinstance(value, exp.Var) and value.name.upper() == "ALL":
            continue
        matched = next(((i, item) for i, item in enumerate(projections) if (
            value == (item.this if isinstance(item, exp.Alias) else item)
            or isinstance(value, exp.Column) and not value.table and item.alias_or_name
            and normalize(value.this, dialect) == normalize(item.args.get("alias") or item.alias_or_name, dialect)
        )), None)
        if matched is not None:
            index, item = matched
            if not any(_is_star(prior) for prior in projections[:index]):
                key.set("this", exp.Literal.number(1 + index))
                continue
            identifier = item.args.get("alias") if isinstance(item, exp.Alias) else item.this
            if isinstance(identifier, exp.Identifier):
                key.set("this", exp.column(normalize(identifier, dialect), quoted=True))
                continue
        if isinstance(tree, exp.Select) and not tree.args.get("distinct"):
            name = private("sort")
            inside_key.set("this", exp.column(name, quoted=True))
            tree.append("expressions", exp.alias_(value, name, quoted=True, copy=False))
            key.set("this", exp.column(name, quoted=True))
            extra += 1
        else:
            # The outer query can order a set or DISTINCT page by the names it exposes.
            for column in key.find_all(exp.Column):
                column.set("table", None)
    return outside, extra


def _token_column_finder(sources: list[tuple[exp.Table, Table]]):
    """A function that gives the token column a column reference in the SQL names, or None.

    A qualified name is looked up in the table its qualifier names; any other name, such as
    one qualified by a CTE or subquery alias, matches a token column of that name in any
    table the query reads.
    """
    by_reference: dict[str, Table] = {}
    by_name: dict[str, Column] = {}
    for node, table in sources:
        alias = node.args.get("alias")
        ref_ident = alias.this if isinstance(alias, exp.TableAlias) and alias.this else node.this
        by_reference[ascii_lower(ref_ident.this)] = table
        for column in table.columns:
            if column.kind:
                by_name.setdefault(ascii_lower(column.name), column)

    def find(column: exp.Column) -> Column | None:
        name = ascii_lower(column.name)
        table = by_reference.get(ascii_lower(column.table)) if column.table else None
        if table is None:
            return by_name.get(name)
        return next((c for c in table.columns if c.kind and ascii_lower(c.name) == name), None)

    return find


def _refuse_typed_filters(tree: exp.Expression, token_column, dialect: str, hint) -> None:
    """Refuse comparisons of a personal column with a typed value.

    The comparison could never match, because the column is a token by then. Refusing
    it tells the agent why and how to filter instead, ending with ``hint(column)``: the part
    to filter on, or how the owner can serve one.
    """
    for node in tree.walk():
        if not isinstance(node, COMPARISONS):
            continue
        sides = [node.this]
        if isinstance(node, exp.Between):
            sides += [node.args.get("low"), node.args.get("high")]
        elif isinstance(node, exp.In):
            sides += list(node.expressions)
        else:
            sides.append(node.args.get("expression"))
        sides = [s for s in sides if isinstance(s, exp.Expression)]
        for i, side in enumerate(sides):
            found = _compared_token(side, token_column)
            if not found:
                continue
            if any(_is_typed_value(other) for j, other in enumerate(sides) if j != i):
                name, kind = found.name, found.kind
                # A token matches only the whole value it was made from, so it can stand in for
                # a typed value in an equality on the whole token, never in a range, a pattern or
                # an equality on a piece of it, such as split_part(email, '@', 2).
                whole = _whole_token(side, token_column, dialect) if isinstance(node, _EQUALITIES) else None
                raise Refused(
                    "typed-filter",
                    f"{name} comes back as a token ({kind}_...), so it cannot be compared with a "
                    f"typed value. Compare it with a token from an earlier result "
                    f"({name} = '{kind}_0123456789abcdef'), join on {name}, or count it with "
                    f"COUNT(DISTINCT {name}).{hint(found)}",
                    token_kind=None if whole is None else whole.kind,
                )


def _whole_token(side: exp.Expression, token_column, dialect: str) -> Column | None:
    """The token column this side of a comparison gives back whole: the column itself, or one
    wrapped only in what _passes_token lets its tokens through, with no cast that cuts them."""
    for node in side.find_all(exp.Column):
        found = token_column(node)
        if found is None:
            continue
        child, parent = node, node.parent
        while child is not side and _passes_token(parent, child.arg_key):
            if isinstance(parent, (exp.Cast, exp.TryCast)) and _cuts_token(parent.to, found, dialect):
                break
            child, parent = parent, parent.parent
        if child is side:
            return found
    return None


# Parts of a window or subquery that only choose which rows it reads, how they are grouped
# and in what order. The value it returns never comes from them.
_ROW_CHOOSING = (
    (exp.Window, frozenset({"partition_by", "order", "spec"})),
    (
        (exp.Select, exp.SetOperation),
        frozenset({"where", "group", "having", "qualify", "windows", "order", "limit", "offset"}),
    ),
    (exp.Join, frozenset({"on", "using", "match_condition"})),
)


def _compared_token(side: exp.Expression, token_column) -> Column | None:
    """The token column whose value can reach this side of a comparison, if any.

    A token in a window's PARTITION BY or ORDER BY, or in a subquery's WHERE, JOIN ... ON,
    GROUP BY, HAVING, QUALIFY, ORDER BY or LIMIT, does not count: row_number() OVER
    (PARTITION BY email) is a number, and a subquery returns its select list. A window
    function's arguments and a subquery's select list and FROM still count, so
    lag(email) OVER (...) and (SELECT email FROM ...) do.

    A COUNT, a condition (IS NULL, a comparison, AND, NOT), a CASE or IF test and an
    aggregate's FILTER clause return a number or a boolean, never the token, so they
    do not count either.
    """
    queue = deque([side])
    while queue:
        node = queue.popleft()
        if isinstance(node, exp.Column):
            found = token_column(node)
            if found:
                return found
            continue
        if isinstance(node, (exp.Predicate, exp.Connector, exp.Not, exp.Count)):
            continue
        skipped = next((keys for kinds, keys in _ROW_CHOOSING if isinstance(node, kinds)), frozenset())
        if isinstance(node, (exp.Case, exp.If)):
            skipped = skipped | {"this"}
        elif isinstance(node, exp.Filter):
            skipped = skipped | {"expression"}
        queue.extend(child for child in node.iter_expressions() if child.arg_key not in skipped)
    return None


# Functions that take a token as readily as the value it stands for, so a token column
# inside one is never the cause of a type error the database reports. MIN and MAX are
# not here: they are refused, because their answer would be about the token.
TOKEN_SAFE = (exp.Count, exp.AnyValue, exp.Coalesce, exp.ArrayAgg, exp.GroupConcat)
# Functions, casts, arithmetic (including unary minus) and comparisons. AND, OR and || are
# left out: they never need a date or number.
TYPED_USES = (exp.Func, exp.Binary, exp.Between, exp.In, exp.Neg)


# Outside PHI mode a token column allows only what returns its tokens whole or tests them for
# equality. Any other function, operator, cast or sort reads the token's letters, length or
# order, and its answer is about the token, not the stored value: split_part(email, '@', 2) is
# empty and lower(email) matches no other token. That answer comes with no error, and a wrong
# answer is worse than a refusal, so the check lists what is allowed, as PHI mode does for its
# stand-ins, rather than what is refused.
#
# Wrappers that give the token back whole, alone or beside other values, under the named
# argument: the check goes on to what uses the wrapper, which must be allowed too, so
# split_part(coalesce(email, ''), '@', 2) is refused like split_part(email, '@', 2).
# The value pickers return one stored token, chosen by row or by another column, as ANY_VALUE
# does; ARG_MAX's second argument is not one, since it would choose by the token's order.
_VALUE_PICKERS = (
    exp.AnyValue, exp.First, exp.Last, exp.FirstValue, exp.LastValue, exp.NthValue, exp.Lag, exp.Lead,
    exp.ArgMax, exp.ArgMin, exp.Mode,
)  # fmt: skip
_TOKEN_AGGREGATES = (exp.ArrayAgg, exp.GroupConcat, exp.JSONArrayAgg)
_CONCATENATIONS = (exp.DPipe, exp.Concat, exp.ConcatWs)
# The same for functions that arrive as Anonymous: DuckDB's arbitrary is any_value, and the
# others collect values into a JSON array or, as Postgres's build functions, an object.
_TOKEN_CARRYING_FUNCTIONS = frozenset(
    {"arbitrary", "json_group_array", "jsonb_agg", "json_arrayagg", "json_build_object", "jsonb_build_object"}
)
# Postgres's bpchar is text too: without a length it keeps every character.
_TEXT_TYPES = (*exp.DataType.TEXT_TYPES, exp.DataType.Type.BPCHAR)
# How a refusal names an operator, a clause or a part of SQL that is not a function.
_OPERATIONS = (
    (exp.Ordered, "ORDER BY"), (exp.Bracket, "an index such as [1]"), (exp.Dot, "a field reference"),
    (exp.Struct, "a struct"), (exp.JSONKeyValue, "a JSON object key"),
    (exp.Like, "LIKE"), (exp.ILike, "ILIKE"), (exp.SimilarTo, "SIMILAR TO"), (exp.Glob, "GLOB"),
    (exp.GT, ">"), (exp.GTE, ">="), (exp.LT, "<"), (exp.LTE, "<="), (exp.Between, "BETWEEN"),
    (exp.Collate, "COLLATE"), (exp.And, "AND"), (exp.Or, "OR"), (exp.Not, "NOT"), (exp.Neg, "-"),
    (exp.Add, "+"), (exp.Sub, "-"), (exp.Mul, "*"), (exp.Div, "/"), (exp.Mod, "%"),
)  # fmt: skip

# How a refusal names a JSON operator, which has no name in the SQL to quote.
_JSON_OPERATORS = (
    (exp.JSONExtractScalar, "->>"), (exp.JSONExtract, "->"), (exp.JSONBExtractScalar, "#>>"), (exp.JSONBExtract, "#>"),
)  # fmt: skip
# Functions that turn a whole row into JSON with one field per column, which keeps each token whole.
_ROW_TO_JSON_FUNCTIONS = frozenset({"to_json", "to_jsonb", "row_to_json"})
# Functions that read the field a JSON path names out of their first argument. Postgres's
# jsonb_extract_path_text takes the path as one argument per key.
_JSON_PATH_FUNCTIONS = frozenset({"json_value", "jsonb_path_query_first"})
_JSON_KEYS_FUNCTIONS = frozenset({"jsonb_extract_path_text"})

# An output the trace cannot follow, such as a star with EXCLUDE or over a USING join. The
# outputs after it cannot be counted either, so a list of outputs ends at it.
_UNKNOWN = object()


@dataclass(frozen=True, eq=False)
class _Row:
    """A whole row the query reads as one value, as c is in to_json(c) or c['email'], that holds
    token columns. ``held`` is empty when pseudogate cannot tell which columns it holds."""

    name: str  # the FROM item's, which qualifies the row's columns
    held: tuple[Column, ...]
    shown: str = ""  # the name the query reads it by where the refusal points, when another name carries it


def _refuse_token_math(
    tree: exp.Expression,
    token_column,
    sources: list[tuple[exp.Table, Table]],
    dialect: str,
    pseudo: frozenset[str],
    sql: str,
    hint,
) -> None:
    """Refuse any use of a token column but those _ends_token and _passes_token allow.

    Each reference to a token column, and each name a CTE, subquery, column list, UNION, star
    RENAME or REPLACE, or UNPIVOT gives one, is followed up the query to the use that takes its
    value. So are a scalar subquery or an ANY (SELECT ...) that returns a token, and DuckDB's
    COLUMNS(...) and #2 when they can stand for a token column. A whole row that holds a token
    column, as c is in to_json(c), is followed the same way, and a field read out of it by name,
    as in c['email'] or to_json(c)->>'email', is followed as the column of that name. A sort is
    also followed through a position into ``*``. A position or COLUMNS(...) pseudogate cannot
    follow is refused when the query reads a token column. ``sql`` is the query as the agent
    wrote it, for naming a function as written. ``hint(column)`` ends a refusal on a column: the
    part to use instead, or how the owner can serve one.
    """
    trace = _TokenTrace(tree, token_column, sources, dialect, pseudo)
    for column in tree.find_all(exp.Column):
        found = None if _is_sort_key(column) else trace.column(column)
        if found:
            _check_token_use(column, found, sql, dialect, trace, hint)
    for query in tree.find_all(exp.Query):
        if _read_as_relation(query):
            continue
        entries = trace.outputs(query)
        if entries and entries[0] is not _UNKNOWN and entries[0]:
            _check_token_use(query, entries[0], sql, dialect, trace, hint)
    for node in tree.find_all(exp.Columns, exp.PositionalColumn):
        if isinstance(node, exp.PositionalColumn) and _is_sort_key(node):
            continue
        found = trace.chosen(node)
        if found is _UNKNOWN:
            misuse = _token_use(node, None)
            if misuse is not None and trace.reads_tokens:
                operation = _operation(misuse[0], sql, dialect)
                raise Refused(
                    "token-math",
                    f"{operation} on {node.sql(dialect=dialect)} is not run here: pseudogate cannot tell which column "
                    f"{node.sql(dialect=dialect)} stands for, and on a token column {operation} would read the token, "
                    "not the stored value. Name the column instead.",
                )
        elif found:
            _check_token_use(node, found, sql, dialect, trace, hint)
    for order in tree.find_all(exp.Order):
        parent = order.parent
        if isinstance(parent, exp.Window):  # its keys are refused above, as any other use
            continue
        for ordered in order.expressions:
            found = _ordered_token(ordered.this, trace, parent)
            if found is _UNKNOWN:
                if not trace.reads_tokens:
                    continue
                raise Refused(
                    "token-math",
                    f"ORDER BY {ordered.this.sql(dialect=dialect)} is not run here: pseudogate cannot tell which "
                    "column it sorts on, and token columns are not sorted. Sort by a named column.",
                )
            if found:
                raise Refused("token-math", _token_math_message(found, "ORDER BY", dialect) + hint(found))


def _check_token_use(
    start: exp.Expression, found: Column | _Row, sql: str, dialect: str, trace: _TokenTrace, hint
) -> None:
    misuse = _token_use(start, found, dialect, trace)
    if misuse is not None:
        use, read = misuse
        message = _token_math_message(read, _operation(use, sql, dialect), dialect, use)
        raise Refused("token-math", message + hint(read))


def _token_use(
    start: exp.Expression, found: Column | _Row | None, dialect: str = "", trace: _TokenTrace | None = None
) -> tuple[exp.Expression, Column | _Row | None] | None:
    """Follow a token's value from ``start`` up through the wrappers that keep it whole, and return
    the first use that is not allowed with what it reads there, or None. A cast that cuts
    ``found``'s tokens is one.

    A whole row also goes through what _row_step keeps whole: a JSON conversion, and a field read,
    after which the walk follows the field's column, or stops when that column comes back as
    stored. A read further into a token field, as in to_json(c)->'$.email.x', is a use of it."""
    child, node = start, start.parent
    while node is not None:
        key = child.arg_key
        if isinstance(found, _Row) and trace is not None:
            step = _row_step(node)
            if step is not None and step[0] is child:
                _, name, deeper = step
                if name is not None:
                    found = trace.field(found, name)
                    if found is None:
                        return None
                    if deeper and isinstance(found, Column):
                        return node, found
                child, node = node, node.parent
                continue
            # DuckDB's unnest(c) spreads a row into columns; it runs only at the top of a select item.
            if isinstance(node, exp.Explode) and isinstance(node.parent, (exp.Select, exp.Alias)):
                return None
        if _ends_token(node, key):
            return None
        if not _passes_token(node, key):
            return node, found
        if found is not None and isinstance(node, (exp.Cast, exp.TryCast)) and _cuts_token(node.to, found, dialect):
            return node, found
        child, node = node, node.parent
    return None


def _cuts_token(to: exp.DataType, found: Column | _Row, dialect: str) -> bool:
    """Whether a cast to text keeps fewer characters than ``found``'s tokens have: a length
    shorter than the token, or Postgres's CHAR with no length, which is CHAR(1). Postgres, MySQL
    and MariaDB cut the value to that length with no error. DuckDB ignores a length, and sqlglot
    leaves it out of DuckDB's types. Any length can cut a whole row's text inside a token."""
    for param in to.expressions:
        length = param.this if isinstance(param, exp.DataTypeParam) else None
        if isinstance(length, exp.Literal) and not length.is_string and str(length.this).isdigit():
            return isinstance(found, _Row) or int(length.this) < len(found.kind) + 1 + TOKEN_HEX_DIGITS
    return dialect == "postgres" and to.is_type(exp.DataType.Type.CHAR, exp.DataType.Type.NCHAR)


def _row_step(node: exp.Expression) -> tuple[exp.Expression, str | None, bool] | None:
    """What ``node`` does with a whole row it takes, when it keeps the row's tokens whole: the
    argument it takes the row from, the name of the field it reads, and whether it reads further
    into that field. A JSON conversion, as in to_json(c), reads no field (None), nor does a read
    whose field is not written as a name, as in c[1] or to_json(c)->'$.*': both still give the
    whole row's tokens. None when ``node`` is neither, as for a JSON path with a filter, which
    reads the values."""
    if isinstance(node, exp.JSONFormat):  # BigQuery's TO_JSON_STRING and TO_JSON
        return node.this, None, False
    if isinstance(node, (exp.Cast, exp.TryCast)) and node.to.is_type(exp.DataType.Type.JSON, exp.DataType.Type.JSONB):
        return node.this, None, False
    if isinstance(node, exp.Dot):
        return node.this, node.expression.name if isinstance(node.expression, exp.Identifier) else None, False
    if isinstance(node, (exp.Bracket, exp.StructExtract)):
        keys = node.expressions if isinstance(node, exp.Bracket) else [node.expression]
        named = len(keys) == 1 and isinstance(keys[0], exp.Literal) and keys[0].is_string
        return node.this, keys[0].name if named else None, False
    if isinstance(node, (exp.JSONExtract, exp.JSONExtractScalar)):
        path = node.expression
        if not isinstance(path, exp.JSONPath):  # a key the query works out, which reads no token
            return node.this, None, False
        field = _path_field(path)
        return (node.this, *field) if field else None
    if isinstance(node, (exp.JSONBExtract, exp.JSONBExtractScalar)):  # Postgres's #> and #>> '{email}'
        path = node.expression
        if not (isinstance(path, exp.Literal) and path.is_string):
            return node.this, None, False
        keys = [key.strip().strip('"') for key in path.name.strip().strip("{}").split(",") if key.strip()]
        return node.this, keys[0] if keys else None, len(keys) > 1
    if isinstance(node, exp.Anonymous) and node.expressions:
        name, (source, *rest) = ascii_lower(str(node.name)), node.expressions
        if name in _ROW_TO_JSON_FUNCTIONS:
            return source, None, False
        if name in _JSON_KEYS_FUNCTIONS:
            named = bool(rest) and all(isinstance(key, exp.Literal) and key.is_string for key in rest)
            return source, rest[0].name if named else None, len(rest) > 1
        if name in _JSON_PATH_FUNCTIONS and len(rest) == 1 and isinstance(rest[0], exp.Literal) and rest[0].is_string:
            try:
                field = _path_field(sqlglot.jsonpath.parse(rest[0].name))
            except (ParseError, TokenError):
                return None
            return (source, *field) if field else None
    return None


def _path_field(path: exp.JSONPath) -> tuple[str | None, bool] | None:
    """The field a JSON path reads first, when it names one, and whether it goes further; None
    for a path with a filter or a script, which reads the values it chooses by."""
    parts = [part for part in path.expressions if not isinstance(part, exp.JSONPathRoot)]
    if any(not isinstance(part, (exp.JSONPathKey, exp.JSONPathSubscript, exp.JSONPathWildcard)) for part in parts):
        return None
    if parts and isinstance(parts[0], exp.JSONPathKey) and isinstance(parts[0].this, str):
        return parts[0].this, len(parts) > 1
    return None, False


def _ends_token(node: exp.Expression, key: str) -> bool:
    """Whether ``node`` takes a token under ``key`` in a use that needs nothing but the token: the
    select list, a rename, GROUP BY and GROUPING(), DISTINCT ON, a count, a test with =, <>, IN
    or IS NULL, the value a simple CASE compares, a window's PARTITION BY, a star's EXCLUDE or
    EXCEPT list, or the columns DuckDB's UNPIVOT ... ON moves into its value column, where the
    trace follows them."""
    if isinstance(node, (exp.Select, exp.Group, exp.Grouping)):
        return True
    if isinstance(node, exp.Star):
        return key == "except_"
    if isinstance(node, exp.Pivot):
        return key == "expressions" and bool(node.args.get("unpivot"))
    if isinstance(node, exp.Alias):
        return isinstance(node.parent, (exp.Select, exp.Star))
    if isinstance(node, (exp.Count, exp.ApproxDistinct)):
        return key in ("this", "expressions")
    if isinstance(node, phi_rules.EQUALITY):
        return True
    if isinstance(node, exp.In):
        return key in ("this", "expressions")
    if isinstance(node, exp.Is):
        return key == "this" and isinstance(node.expression, exp.Null)
    if isinstance(node, exp.Case):
        return key == "this"
    if isinstance(node, exp.Window):
        return key == "partition_by"
    return False


def _is_quantified_array(node: exp.Expression) -> bool:
    """Whether ``node`` is ALL or SOME over an array on the right of a comparison, as in
    city <> ALL (ARRAY['x']). sqlglot parses these as a function call named ALL or SOME, where
    ANY gets its own node; the comparison above decides what the call may do with a token."""
    return (
        isinstance(node, exp.Anonymous)
        and isinstance(node.this, str)
        and node.this.upper() in ("ALL", "SOME")
        and len(node.expressions) == 1
        and isinstance(node.parent, exp.Binary)
        and node.arg_key == "expression"
    )


def _passes_token(node: exp.Expression, key: str) -> bool:
    """Whether ``node`` gives the token it takes under ``key`` back whole: parentheses, a tuple or
    grouping set, DISTINCT, COALESCE, a CASE or IF result, a value picker, a list or string
    aggregate and its ORDER BY, LIMIT, FILTER and OVER, BigQuery's HAVING MAX, a list such as
    [email, phone], a cast to text, or a concatenation. A named argument, as in e := email,
    passes the token to the function it is given to, and ANY or ALL to the comparison it is
    in. A JSON object keeps the value of each pair it is given, not a key. A struct is not one:
    the trace does not follow a field it names. A cast to text that cuts the token is refused in _token_use, which knows the token's length."""
    if isinstance(node, (exp.Paren, exp.Tuple, exp.Rollup, exp.Cube, exp.GroupingSets, exp.Distinct, exp.Coalesce)):
        return True
    if isinstance(node, (exp.IgnoreNulls, exp.RespectNulls, *_CONCATENATIONS)):
        return True
    if isinstance(node, exp.Alias):
        return key == "this"
    if isinstance(node, exp.Array):
        return key == "expressions"
    if isinstance(node, (exp.PropertyEQ, exp.JSONKeyValue)):
        return key == "expression"
    if isinstance(node, exp.JSONObject):
        return key == "expressions"
    if isinstance(node, (exp.Window, exp.Filter, exp.Order, exp.Limit, exp.HavingMax, exp.Any, exp.All)):
        return key == "this"
    if isinstance(node, (*_VALUE_PICKERS, *_TOKEN_AGGREGATES)):
        return key == "this"
    if isinstance(node, exp.Case):
        return key in ("ifs", "default")
    if isinstance(node, exp.If):
        return key in ("true", "false")
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return key == "this" and node.to.is_type(*_TEXT_TYPES)
    if isinstance(node, exp.Anonymous):
        return key == "expressions" and (
            _is_quantified_array(node) or ascii_lower(str(node.name)) in _TOKEN_CARRYING_FUNCTIONS
        )
    return False


def _is_sort_key(column: exp.Expression) -> bool:
    """Whether a column or DuckDB's #2 is a whole key of a query's ORDER BY, as in ORDER BY e. The
    sort check reads such a key, since an output name of the query, such as count(*) AS e, comes
    before a token the name stands for elsewhere in the query, and #2 there names an output."""
    node = column.parent
    while isinstance(node, exp.Paren):
        node = node.parent
    return isinstance(node, exp.Ordered) and isinstance(node.parent, exp.Order) and not isinstance(node.parent.parent, exp.Window)


def _read_as_relation(query: exp.Query) -> bool:
    """Whether a query or subquery is read as rows, by FROM, JOIN, a set operation, IN or EXISTS,
    or is the whole statement, rather than read as values, as a scalar subquery, ANY (SELECT ...)
    and ARRAY(SELECT ...) are."""
    parent = query.parent
    if isinstance(parent, exp.In):
        return query.arg_key == "query"
    return parent is None or isinstance(
        parent, (exp.From, exp.Join, exp.Lateral, exp.SetOperation, exp.Exists, exp.Subquery, exp.CTE)
    )


def _operation(node: exp.Expression, sql: str, dialect: str) -> str:
    """How a refusal names what would read the token: a function as the agent wrote its name."""
    name = next((name for kind, name in _OPERATIONS if isinstance(node, kind)), None)
    if name:
        return name
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return f"a cast to {node.to.sql(dialect=dialect)}"
    if isinstance(node, exp.HavingMax):
        return "HAVING MAX" if node.args.get("max") else "HAVING MIN"
    if isinstance(node, exp.Func):
        # sqlglot keeps where a function's name stood in the SQL; its own name for the function can
        # differ from the one written, as STR_SPLIT for DuckDB's string_split.
        start, end = node.meta.get("start"), node.meta.get("end")
        written = sql[start : end + 1] if isinstance(start, int) and isinstance(end, int) else ""
        if _NAME.fullmatch(written):
            return written
        operator = next((name for kind, name in _JSON_OPERATORS if type(node) is kind), None)
        return operator or node.sql(dialect=dialect).split("(", 1)[0].lower()
    return node.key.upper()


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")


def _count_alternative(tree, source, column: Column, catalog: Catalog) -> str:
    """Offer a separate metric only for an unfiltered, single-column preview."""
    node, table = source
    if not isinstance(tree, exp.Select) or len(tree.expressions) != 1:
        return ""
    if any(value and key not in {"expressions", "from_", "from", "distinct"} for key, value in tree.args.items()):
        return ""
    if node.parent is None or not isinstance(node.parent, exp.From) or node.parent.parent is not tree:
        return ""
    if any(value and key not in {"this", "db", "catalog", "alias"} for key, value in node.args.items()):
        return ""
    projection = tree.expressions[0].unalias()
    if not isinstance(projection, (exp.Substring, exp.Left, exp.Right, exp.SplitPart)):
        return ""
    if len(list(projection.find_all(exp.Column))) != 1 or projection.find(exp.Query):
        return ""
    # Construct the suggestion from the served identifiers only. No user SQL,
    # literals or comments are copied into the proposed query.
    field = exp.column(column.name, quoted=True)
    count = exp.Count(this=exp.Distinct(expressions=[field]))
    alternative = exp.select(count).from_(catalog.table_ref(table)).sql(dialect=catalog.dialect)
    meaning = "whole email addresses" if column.kind == "EMAIL" else "whole protected values"
    return f" If a different metric helps, this counts distinct {meaning} across the table: {alternative}"


def _token_math_message(
    found: Column | _Row, operation: str, dialect: str, use: exp.Expression | None = None,
) -> str:
    if isinstance(found, _Row):
        return _row_math_message(found, operation)
    name, kind = found.name, found.kind
    refused = (
        f"{name} comes back as a token ({kind}_...), so {operation} would read the token, not the stored value, "
        "and is not run. "
    )
    if isinstance(use, (exp.Min, exp.Max, exp.ArgMin, exp.ArgMax, exp.HavingMax)):
        alternative = "Ask for a count instead."
        if dialect != "bigquery":
            alternative += f" Or choose a row by a unique public key and select its whole {name} token in a separate query."
        return refused + "Finding a stored minimum or maximum needs the stored value's order. " + alternative
    if isinstance(use, (exp.MD5, exp.MD5Digest, exp.SHA, exp.SHA1Digest, exp.SHA2, exp.SHA2Digest)) or (
        isinstance(use, exp.Anonymous) and ascii_lower(use.name) in {"digest", "sha224"}
    ):
        if dialect == "bigquery":
            alternative = f"Select the whole {name} token instead."
        else:
            alternative = f"Group by the whole {name} token in a separate query for a stable key within this gateway."
        return refused + alternative + " The keyed token is not the unkeyed digest this query asks for."
    if isinstance(use, (exp.Upper, exp.Lower)):
        return refused + f"Select the whole {name} token instead. It cannot display the stored value."
    return refused + (
        f"Send {name} as it is, GROUP BY {name}, COUNT(DISTINCT {name}), a join on {name}, or "
        f"{name} = '{kind}_0123456789abcdef' with a token from an earlier result instead. If the question needs "
        f"the stored value, tell the user that pseudogate returns {name} only as a token."
    )


def _row_math_message(row: _Row, operation: str) -> str:
    names = [column.name for column in row.held]
    if not names:
        holds, reads, stored = "may hold a column that comes back as a token", "the token, not the stored value", ""
    elif len(names) == 1:
        holds = f"holds {names[0]} as a token ({row.held[0].kind}_...)"
        reads = "the token, not the stored value"
        stored = f" If the question needs the stored value, tell the user that pseudogate returns {names[0]} only as a token."
    else:
        listed = f"{', '.join(names[:-1])} and {names[-1]}"
        holds, reads = f"holds {listed} as tokens", "the tokens, not the stored values"
        stored = f" If the question needs a stored value, tell the user that pseudogate returns {listed} only as tokens."
    name = row.shown or row.name
    return (
        f"{name} is a whole row that {holds}, so {operation} would read {reads}, and is not run. "
        f"Send {name} as it is, or name the columns the question needs instead.{stored}"
    )


def _ordered_token(key, trace: _TokenTrace, query) -> Column | object | None:
    """The token column an ORDER BY key sorts on, _UNKNOWN when its position cannot be followed, or None."""
    while isinstance(key, exp.Paren):
        key = key.this
    while isinstance(query, exp.Subquery):
        query = query.this
    outputs = trace.outputs(query) if isinstance(query, (exp.Select, exp.SetOperation)) else []
    if isinstance(key, exp.Column):
        # A name that is a token column counts as one even where an output name of the same
        # name hides it: refusing errs safe.
        found = trace.token_column(key)
        if found or key.table:
            return found or trace.bare(key)
        name = ascii_lower(key.name)
        if isinstance(query, exp.Select):
            target = next(
                (item.this for item in query.expressions if isinstance(item, exp.Alias) and ascii_lower(item.alias) == name),
                None,
            )
            if target is not None:
                return trace.carried(target)
        elif isinstance(query, exp.SetOperation):
            # A set operation's output takes the first part's name and any part's values.
            position = _first_part_position(query, name)
            if position is not None:
                return _entry(outputs, position)
        return trace.bare(key)
    position = _position(key)
    if position is not None:
        return _entry(outputs, position)
    if isinstance(key, exp.Var) and key.name.upper() == "ALL":
        if _UNKNOWN in outputs:
            return _UNKNOWN
        return next((entry for entry in outputs if entry is not None), None)
    return None


def _position(key: exp.Expression) -> int | None:
    """The 0-based output position ORDER BY 2 or DuckDB's ORDER BY #2 names."""
    if isinstance(key, exp.PositionalColumn):
        key = key.this
    if isinstance(key, exp.Literal) and not key.is_string and str(key.this).isdigit():
        return int(key.this) - 1
    return None


def _first_part_position(operation: exp.SetOperation, name: str) -> int | None:
    first = operation
    while isinstance(first, (exp.SetOperation, exp.Subquery, exp.Paren)):
        first = first.this
    for index, item in enumerate(first.expressions if isinstance(first, exp.Select) else []):
        if _is_star(item.this if isinstance(item, exp.Alias) else item):
            return None
        if isinstance(item, (exp.Alias, exp.Column)) and ascii_lower(item.alias_or_name) == name:
            return index
    return None


def _entry(entries: list, index: int):
    """The output at a 0-based position: a token column, None, or _UNKNOWN when an output
    before it cannot be followed. Past the last output, None: the database reports that."""
    for at, entry in enumerate(entries):
        if entry is _UNKNOWN or at == index:
            return entry
    return None


def _is_star(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (isinstance(node, exp.Column) and isinstance(node.this, exp.Star))


class _OutputTrace:
    """Follows a query's output columns, in order, through stars, CTEs, subqueries and set operations.

    A star over a catalog table, a CTE or a subquery stands for its columns in FROM order, a
    catalog table's as _token_subquery serves them. A subclass says what an output's entry is:
    ``_item`` for a select item, ``_catalog`` for each column of a catalog table, ``_values``
    for each column of a VALUES list.
    """

    def __init__(self, sources: list[tuple[exp.Table, Table]], dialect: str, pseudo: frozenset[str]):
        self._pseudo = pseudo  # the pseudo-columns the query names, which _token_subquery lists last
        self._dialect = dialect
        self._tables = {id(node): table for node, table in sources}
        self._open: set[int] = set()  # CTEs being expanded, since a recursive one reads itself

    def outputs(self, query: exp.Expression) -> list:
        """Each output column of a query: its entry, or a last _UNKNOWN."""
        while isinstance(query, (exp.Subquery, exp.Paren)):
            query = query.this
        if isinstance(query, exp.SetOperation):
            if query.args.get("by_name"):
                return [_UNKNOWN]
            return self._merge_set(self.outputs(query.this), self.outputs(query.expression))
        if not isinstance(query, exp.Select) or query.args.get("kind"):  # BigQuery SELECT AS STRUCT
            return [_UNKNOWN]
        entries: list = []
        for item in query.expressions:
            inner = item.this if isinstance(item, exp.Alias) else item
            if _is_star(inner):
                entries += self._star(query, inner)
            elif isinstance(inner, exp.PositionalColumn):
                entries.append(self._from_position(query, inner))
            elif inner.find(exp.Columns):  # DuckDB COLUMNS(): one item, any number of outputs
                entries.append(_UNKNOWN)
            else:
                entries.append(self._item(inner))
            if _UNKNOWN in entries:
                return entries[: entries.index(_UNKNOWN) + 1]
        return entries

    def _merge_set(self, left: list, right: list) -> list:
        merged = []
        for a, b in zip(left, right):
            if a is _UNKNOWN or b is _UNKNOWN:
                return merged + [_UNKNOWN]
            merged.append(a or b)
        return merged

    def _item(self, node: exp.Expression):
        raise NotImplementedError

    def _catalog(self, table: Table) -> list:
        raise NotImplementedError

    def _values(self, node: exp.Values) -> list:
        return [_UNKNOWN]

    def _served(self, table: Table) -> list[Column | None]:
        """The columns _token_subquery serves outside PHI mode, in its order: a position counts
        what the database sees, not the catalog. None stands for the placeholder of a table
        with no column left and for each pseudo-column the query names."""
        served: list[Column | None] = [column for column in table.columns if not column.hidden] or [None]
        return served + [None for name in table.pseudo_columns if ascii_lower(name) in self._pseudo]

    def _star(self, select: exp.Select, star: exp.Expression) -> list:
        from_ = select.args.get("from_")
        joins = select.args.get("joins") or []
        if from_ is None or select.args.get("laterals"):
            return [_UNKNOWN]
        relations = [from_.this, *(join.this for join in joins)]
        if isinstance(star, exp.Column):
            if any(star.this.args.values()) or star.args.get("db") is not None:
                return [_UNKNOWN]
            qualifier = ascii_lower(star.table)
            relation = next((r for r in relations if ascii_lower(r.alias_or_name) == qualifier), None)
            return self._relation(relation) if relation is not None else [_UNKNOWN]
        if any(star.args.values()):  # EXCLUDE, EXCEPT, REPLACE or RENAME
            return [_UNKNOWN]
        entries = self._relation(from_.this)
        for join in joins:
            # A USING or NATURAL join merges columns of the same name, so the star's columns no
            # longer line up with the tables'. A semi or anti join adds none.
            if join.args.get("using") or str(join.args.get("method") or "").upper() == "NATURAL":
                return [_UNKNOWN]
            if str(join.args.get("kind") or "").upper() in ("SEMI", "ANTI"):
                continue
            if _UNKNOWN in entries:
                break
            entries = entries + self._relation(join.this)
        return entries

    def _from_position(self, select: exp.Select, positional: exp.PositionalColumn):
        """The column DuckDB's #2 reads: the second of the FROM's columns."""
        entries = self._star(select, exp.Star())
        position = _position(positional)
        if position is None or (position >= len(entries) and _UNKNOWN not in entries):
            return _UNKNOWN
        return _entry(entries, position)

    def _relation(self, node: exp.Expression | None) -> list:
        """The columns a FROM item, a CTE or a subquery puts in a star, in order."""
        if node is None or node.args.get("pivots"):
            return [_UNKNOWN]
        if isinstance(node, exp.Table):
            table = self._tables.get(id(node))
            if table is not None:
                return self._catalog(table)
            return self._relation(_cte_for(node, self._dialect))
        if isinstance(node, exp.CTE):
            if id(node) in self._open:
                return [_UNKNOWN]
            self._open.add(id(node))
            try:
                return self.outputs(node.this)
            finally:
                self._open.discard(id(node))
        if isinstance(node, exp.Subquery):
            inner = node.this
            return self._relation(inner) if isinstance(inner, (exp.Table, exp.Values)) else self.outputs(inner)
        if isinstance(node, exp.Values):
            return self._values(node)
        return [_UNKNOWN]


def _native_json(column: Column) -> bool:
    return column.detected == JSON_KEYS and column.clean_text and not column.kind and not column.hidden


class _NativeJsonTrace(_OutputTrace):
    """Track the origin of each whole document, before SQL can inspect it and after the query returns it.

    An entry is (output name, protected). Names bind references within a SELECT; positions bind set
    arms and the final reply. An unknown shape is refused, not cleaned as if every output were JSON.
    """

    def __init__(self, sources, dialect, pseudo, parts):
        super().__init__(sources, dialect, pseudo)
        self._parts = parts
        self._shapes: dict[int, list] = {}

    @staticmethod
    def _unknown() -> None:
        raise Refused(
            "free-text", "pseudogate cannot follow the columns of this query on a table with JSON it cleans. "
            "Name the columns and use explicit table aliases.",
        )

    def _key(self, name: exp.Identifier | str) -> str:
        return normalize(name, self._dialect) if self._dialect == "postgres" else ascii_lower(
            name.name if isinstance(name, exp.Identifier) else name
        )

    def outputs(self, query: exp.Expression) -> list[tuple[str, bool]]:
        if id(query) not in self._shapes:
            entries = super().outputs(query)
            if _UNKNOWN in entries:
                self._unknown()
            self._shapes[id(query)] = entries
        return self._shapes[id(query)]

    def _catalog(self, table: Table) -> list:
        visible = [(self._key(exp.to_identifier(c.name, quoted=True)), _native_json(c)) for c in table.columns if not c.hidden]
        if not visible:
            visible.append(("pseudogate_no_columns", False))
        return visible + [(self._key(n), False) for n in table.pseudo_columns if ascii_lower(n) in self._pseudo]

    def _merge_set(self, left: list, right: list) -> list:
        if _UNKNOWN in left or _UNKNOWN in right or len(left) != len(right):
            return [_UNKNOWN]
        if any(a[1] != b[1] for a, b in zip(left, right)):
            raise Refused(
                "free-text", "Each output of a UNION ALL on JSON that pseudogate cleans must read cleaned JSON "
                "in every arm, or in none. Select the protected documents in a separate query.",
            )
        return left

    def _relation_name(self, relation: exp.Expression) -> str:
        alias = relation.args.get("alias")
        identifier = alias.this if alias else relation.this if isinstance(relation, exp.Table) else None
        return self._key(identifier) if isinstance(identifier, exp.Identifier) else ""

    def _star(self, select: exp.Select, column: exp.Expression) -> list:
        star = column.this if isinstance(column, exp.Column) else column
        if any(v for k, v in star.args.items() if k != "except_"):
            return [_UNKNOWN]
        if isinstance(column, exp.Column):
            qualifier = self._key(column.args["table"])
            matches = [r for r in _from_relations(select) if self._relation_name(r) == qualifier]
            if len(matches) != 1 or column.db:
                return [_UNKNOWN]
            entries = self._relation(matches[0])
        else:
            entries = super()._star(select, exp.Star())
        if _UNKNOWN in entries:
            return [_UNKNOWN]
        excluded = {self._key(c.this) for c in star.args.get("except_") or []}
        return [entry for entry in entries if entry[0] not in excluded]

    def _item(self, node: exp.Expression) -> tuple[str, bool]:
        alias = node.parent.args.get("alias") if isinstance(node.parent, exp.Alias) else None
        inner = phi_rules._unwrap(node)
        if isinstance(inner, exp.Substring):
            inner = phi_rules._unwrap(inner.this)
        if isinstance(inner, exp.Column):
            name = self._key(alias or inner.this) if isinstance(node, exp.Column) or alias else ""
            return name, self.reads(inner)
        if isinstance(inner, exp.Query):
            entries = self.outputs(inner)
            return self._key(alias) if alias else "", len(entries) == 1 and entries[0][1]
        return self._key(alias) if alias else "", False

    def _relations(self, select: exp.Select, name: str, qualifier: str, column: exp.Column) -> list[bool]:
        found = []
        row = False
        for relation in _from_relations(select):
            relation_name = self._relation_name(relation)
            if qualifier and qualifier != relation_name:
                continue
            table = self._tables.get(id(relation))
            if column.db and (table is None or relation.alias or self._key(column.args["db"]) != self._key(
                exp.to_identifier(table.schema, quoted=True)
            )):
                self._unknown()
            entries = self._relation(relation)
            if _UNKNOWN in entries:
                self._unknown()
            if table is not None:
                entries += [(self._key(c.part_name), False) for c in table.parts if ascii_lower(c.part_name) in self._parts]
            elif any(protected for _, protected in entries):
                headings = [heading for heading, _ in entries]
                # An engine can invent or disambiguate derived column names. Never guess those bindings.
                if len(set(headings)) != len(headings) or not all(headings):
                    self._unknown()
            found += [protected for heading, protected in entries if heading == name]
            row |= not qualifier and relation_name == name and any(protected for _, protected in entries)
        if not found and row:
            raise Refused("free-text", "A whole row can hold JSON that pseudogate cleans. Name its columns instead.")
        return found

    def reads(self, column: exp.Column) -> bool:
        name = self._key(column.this)
        qualifier = self._key(column.args["table"]) if column.table else ""
        order = column.find_ancestor(exp.Order, exp.Select)
        if isinstance(order, exp.Order) and isinstance(order.parent, exp.SetOperation):
            return any(held for heading, held in self.outputs(order.parent) if heading == name)
        select = column.find_ancestor(exp.Select)
        while select is not None:
            own = self._relations(select, name, qualifier, column)
            if not qualifier:
                # DuckDB can read earlier select aliases in another select item, and multiple engines
                # allow select aliases in clauses. A matching input does not make an alias there safe.
                branch = column
                while branch.parent is not select:
                    branch = branch.parent
                for item in select.expressions:
                    if item is branch:
                        break
                    if isinstance(item, exp.Alias) and self._key(item.args["alias"]) == name:
                        own.append(self._item(item.this)[1])
            if own:
                return any(own)
            select = select.find_ancestor(exp.Select)
        raise Refused("unknown-column", f"pseudogate could not bind {column.sql(dialect=self._dialect)} to a served column.")

    def compares(self, join: exp.Join) -> bool:
        keys = {self._key(key) for key in join.args.get("using") or []}
        natural = join.method == "NATURAL"
        if not natural and not keys:
            return False
        for relation in _from_relations(join.find_ancestor(exp.Select)):
            entries = self._relation(relation)
            if _UNKNOWN in entries or any(held and (natural or name in keys) for name, held in entries):
                return True
            if relation is join.this:
                break
        return False


class _TokenTrace(_OutputTrace):
    """Which names and output positions of a query hand back a token column's tokens whole.

    That is a token column itself, a wrapper _passes_token lets a token through, such as
    coalesce(email, ''), and each name the query gives one further on: an alias, a column list
    on a CTE, a subquery or a table, and the output name of a set operation. Names are matched
    without following scopes, as _token_column_finder matches them, so a name that carries a
    token anywhere in the query counts everywhere in it. A whole row that holds a token column,
    and a field read out of one, are handed back the same way.
    """

    def __init__(
        self,
        tree: exp.Expression,
        token_column,
        sources: list[tuple[exp.Table, Table]],
        dialect: str,
        pseudo: frozenset[str],
    ):
        super().__init__(sources, dialect, pseudo)
        self.token_column = token_column
        self.reads_tokens = any(table.personal for _, table in sources)
        self._references = {ascii_lower(node.alias_or_name) for node, _ in sources}
        self._relations: dict[str, list[exp.Expression]] = {}  # each FROM item by its name, for a name no scope places
        for select in tree.find_all(exp.Select):
            for relation in _from_relations(select):
                self._relations.setdefault(ascii_lower(relation.alias_or_name), []).append(relation)
        self._expanding: set[str] = set()  # rows being worked out, since a subquery can share its name with a table in it
        self._names: dict[str, Column | _Row] = {}
        changed = True
        while changed:
            changed = False
            for name, column in list(self._renames(tree)):
                if ascii_lower(name) not in self._names:
                    self._names[ascii_lower(name)] = column
                    changed = True

    def column(self, node: exp.Column) -> Column | _Row | None:
        if isinstance(node.this, exp.Star):
            return self.row(node)
        found = self.token_column(node)
        if found or (node.table and ascii_lower(node.table) in self._references):
            return found
        carried = self._names.get(ascii_lower(node.name))
        if isinstance(carried, _Row):
            return replace(carried, shown=node.name)
        return carried or self.row(node)

    def row(self, node: exp.Column) -> _Row | None:
        """The whole row a reference reads, as c does in to_json(c), and Postgres's c.* does
        anywhere but at the top of a select list, when the row holds a token column. MySQL and
        MariaDB have no whole-row reference: there c is a column the database answers is missing."""
        if self._dialect == "mysql":
            return None
        if isinstance(node.this, exp.Star):
            if not node.table or node.args.get("db") is not None or isinstance(node.parent, exp.Select):
                return None
            name = node.table
        elif node.table:
            return None
        else:
            name = node.name
        key = ascii_lower(name)
        if key in self._expanding:
            return None
        self._expanding.add(key)
        try:
            relations = self._row_relations(node, key)
            entries = [entry for relation in relations for entry in self._relation(relation)]
        finally:
            self._expanding.discard(key)
        held: dict[int, Column] = {}
        for entry in entries:
            for column in entry.held if isinstance(entry, _Row) else [entry] if isinstance(entry, Column) else []:
                held.setdefault(id(column), column)
        if held or (_UNKNOWN in entries and self.reads_tokens):
            return _Row(name, tuple(held.values()))
        return None

    def _row_relations(self, node: exp.Column, key: str) -> list[exp.Expression]:
        """The FROM items a reference named ``key`` reads as whole rows, as the databases find
        them: in the nearest SELECT around it whose FROM has a column or an item of that name, a
        column before an item. A name no SELECT around it places is looked up in the whole
        query. Only a table, CTE or subquery is read as a row: a table function's name, as in
        FROM unnest(...) AS x, is its column."""
        star = isinstance(node.this, exp.Star)
        select = node.find_ancestor(exp.Select)
        while select is not None:
            relations = _from_relations(select)
            if not star and any(key in self._relation_names(relation) for relation in relations):
                return []
            named = [relation for relation in relations if ascii_lower(relation.alias_or_name) == key]
            if named:
                return named if all(_reads_as_row(relation) for relation in named) else []
            select = select.find_ancestor(exp.Select)
        return [relation for relation in self._relations.get(key, []) if _reads_as_row(relation)]

    def _relation_names(self, relation: exp.Expression | None, seen: frozenset[int] = frozenset()) -> list[str]:
        """The column names a FROM item, CTE or subquery certainly has, in order. A star with
        EXCLUDE, REPLACE or RENAME gives none, so a name it may give is read as a whole row,
        which errs toward the check."""
        if relation is None or id(relation) in seen:
            return []
        seen = seen | {id(relation)}
        alias = relation.args.get("alias")
        listed = [ascii_lower(name.name) for name in alias.args.get("columns") or []] if isinstance(alias, exp.TableAlias) else []
        if isinstance(relation, exp.Table) and id(relation) in self._tables:
            names = [ascii_lower(c.name) for c in self._tables[id(relation)].columns if not c.hidden]
        elif isinstance(relation, exp.Table):
            names = self._relation_names(_cte_for(relation, self._dialect), seen)
        elif isinstance(relation, (exp.CTE, exp.Subquery)):
            query = relation.this
            while isinstance(query, (exp.Subquery, exp.Paren, exp.SetOperation)):
                query = query.this
            names = []
            for item in query.expressions if isinstance(query, exp.Select) else []:
                inner = item.this if isinstance(item, exp.Alias) else item
                if isinstance(inner, exp.Star) and not any(inner.args.values()):
                    names += [name for r in _from_relations(query) for name in self._relation_names(r, seen)]
                elif isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star) and not any(inner.this.args.values()):
                    qualifier = ascii_lower(inner.table)
                    named = [r for r in _from_relations(query) if ascii_lower(r.alias_or_name) == qualifier]
                    names += [name for r in named for name in self._relation_names(r, seen)]
                elif not _is_star(inner) and item.alias_or_name:
                    names.append(ascii_lower(item.alias_or_name))
        else:
            names = []
        return listed + names[len(listed):]

    def field(self, row: _Row, name: str) -> Column | _Row | None:
        """What a field of a whole row hands back, read as a column the row's name qualifies: a
        token column, a whole row, or None for a column that comes back as stored."""
        return self.column(exp.column(name, table=row.name))

    def bare(self, node: exp.Expression | None) -> Column | _Row | None:
        while isinstance(node, exp.Paren):
            node = node.this
        return self.column(node) if isinstance(node, exp.Column) else None

    def carried(self, node: exp.Expression | None) -> Column | _Row | None:
        """The token column, or whole row, whose tokens an expression gives back whole, if any:
        the column, or a wrapper _passes_token lets them through, or a scalar subquery that
        returns one, or a JSON conversion of a whole row, or a field read out of one."""
        queue = deque([node] if node is not None else [])
        while queue:
            node = queue.popleft()
            if isinstance(node, exp.Column):
                found = self.column(node)
                if found:
                    return found
                continue
            if isinstance(node, exp.Query):
                entries = self.outputs(node)
                if entries and entries[0] is not _UNKNOWN and entries[0]:
                    return entries[0]
                continue
            if isinstance(node, (exp.Columns, exp.PositionalColumn)):
                found = self.chosen(node)
                if found and found is not _UNKNOWN:
                    return found
                continue
            step = _row_step(node)
            if step is not None:
                source, name, deeper = step
                found = self.carried(source)
                if isinstance(found, _Row):
                    found = self.field(found, name) if name is not None else found
                    if found and not (deeper and isinstance(found, Column)):
                        return found
                continue
            queue.extend(child for child in node.iter_expressions() if _passes_token(node, child.arg_key))
        return None

    def chosen(self, node: exp.Columns | exp.PositionalColumn) -> Column | object | None:
        """A token column DuckDB's COLUMNS(...) or #2 can stand for, _UNKNOWN when the columns it
        chooses from cannot be followed, or None. A pattern is matched against each name the
        query gives the token column, without case, so a pattern Python reads differently from
        DuckDB, or cannot read, counts as matching."""
        select = node.find_ancestor(exp.Select)
        if select is None:
            return None
        if isinstance(node, exp.PositionalColumn):
            return self._from_position(select, node)
        entries = self._star(select, node.this if isinstance(node.this, exp.Star) else exp.Star())
        for entry in entries:
            if entry is _UNKNOWN or (entry is not None and self._may_choose(node.this, entry)):
                return entry
        return None

    def _may_choose(self, argument: exp.Expression, column: Column) -> bool:
        names = {ascii_lower(column.name)} | {name for name, found in self._names.items() if found is column}
        if isinstance(argument, exp.Literal) and argument.is_string:
            try:
                pattern = re.compile(argument.name, re.IGNORECASE)
            except re.error:
                return True
            return any(pattern.search(name) for name in names)
        if isinstance(argument, exp.Array) and all(
            isinstance(item, exp.Literal) and item.is_string for item in argument.expressions
        ):
            return any(ascii_lower(item.name) in names for item in argument.expressions)
        return True

    def _item(self, node: exp.Expression) -> Column | None:
        return self.carried(node)

    def _catalog(self, table: Table) -> list:
        return [column if column is not None and column.kind else None for column in self._served(table)]

    def _renames(self, tree: exp.Expression):
        for alias in tree.find_all(exp.Alias):
            if isinstance(alias.parent, (exp.Select, exp.Star)):  # a star's RENAME or REPLACE
                found = self.carried(alias.this)
                if found:
                    yield alias.alias, found
        for pivot in tree.find_all(exp.Pivot):
            found = self._unpivoted(pivot) if pivot.args.get("unpivot") else None
            if found:
                for name in self._unpivot_values(pivot):
                    yield name, found
        for table_alias in tree.find_all(exp.TableAlias):
            names = table_alias.args.get("columns") or []
            if not names:
                continue
            for name, entry in zip(names, self._relation(table_alias.parent)):
                if entry is _UNKNOWN:
                    break
                if entry is not None:
                    yield name.name, entry
        for operation in tree.find_all(exp.SetOperation):
            first = operation
            while isinstance(first, (exp.SetOperation, exp.Subquery, exp.Paren)):
                first = first.this
            if operation.args.get("by_name") or not isinstance(first, exp.Select):
                continue
            for item, entry in zip(first.expressions, self.outputs(operation)):
                if entry is _UNKNOWN or _is_star(item):
                    break
                if entry is not None and item.alias_or_name:
                    yield item.alias_or_name, entry

    def _unpivoted(self, pivot: exp.Pivot) -> Column | None:
        """A token column whose tokens an UNPIVOT moves into its value column: one its IN list, or
        DuckDB's UNPIVOT ... ON, names, or one a COLUMNS(...) there can stand for."""
        fields = pivot.args.get("fields")
        listed = [field.expressions for field in fields if isinstance(field, exp.In)] if fields else [pivot.expressions]
        source = pivot.parent if fields else pivot.this
        for item in (item for items in listed for item in items):
            for node in item.find_all(exp.Column, exp.Columns):
                if isinstance(node, exp.Columns):
                    found = next((entry for entry in self._unpivot_source(source) if entry), None)
                else:
                    found = self.column(node)
                if found and found is not _UNKNOWN:
                    return found
        return None

    def _unpivot_source(self, node: exp.Expression | None) -> list:
        if isinstance(node, exp.Table) and id(node) in self._tables:
            return self._catalog(self._tables[id(node)])
        if isinstance(node, exp.Table):
            return self._relation(_cte_for(node, self._dialect))
        if isinstance(node, exp.Subquery):
            return self.outputs(node.this)
        return [_UNKNOWN]

    @staticmethod
    def _unpivot_values(pivot: exp.Pivot) -> list[str]:
        """The value columns an UNPIVOT writes: the names before FOR, or DuckDB's VALUE name, which
        is value when UNPIVOT ... ON gives none."""
        if pivot.args.get("fields"):
            names = (name for item in pivot.expressions for name in (item.expressions if isinstance(item, exp.Tuple) else [item]))
            return [name.name for name in names]
        into = pivot.args.get("into")
        return [name.name for name in into.expressions] if into else ["value"]


# The ways a query writes a value of its own. A number counts as well as text: a cast, a
# concatenation or chr() turns one into text, such as 666 || '-' || 1 || '-' || 4821.
_TYPED_VALUES = (
    exp.Literal, exp.HexString, exp.ByteString, exp.BitString, exp.RawString, exp.National, exp.UnicodeString,
)  # fmt: skip
# Parts of an expression whose value never comes back in its result: a condition, which rows a
# query, join or window reads and in what order, where and how long a text function cuts, how
# many rows back a window function looks, and the characters initcap starts a word after, which
# sqlglot fills in when the query gives none. Conditions and types are left out whole in
# _BuiltTrace.built.
_NOT_RETURNED = (
    *_ROW_CHOOSING,
    ((exp.Case, exp.If), frozenset({"this"})),
    (exp.Filter, frozenset({"expression"})),
    (exp.Substring, frozenset({"start", "length"})),
    ((exp.Left, exp.Right), frozenset({"expression"})),
    ((exp.Lag, exp.Lead, exp.NthValue), frozenset({"offset"})),
    (exp.Initcap, frozenset({"expression"})),
)
# A boolean or a type, never text a query can choose.
_NOT_TEXT = (exp.Predicate, exp.Connector, exp.Not, exp.DataType)
# Functions and operators whose value is one value they are given, chosen, cut, recased or cast,
# or several kept apart in a list, struct or JSON value, whose texts a cleaner reads one by one.
# None joins two values into one text, so none can spell a value out of letters of others.
_CARRIES = (
    exp.Paren, exp.Dot, exp.Collate, exp.Columns,
    exp.Case, exp.If, exp.Coalesce, exp.Nullif, exp.Greatest, exp.Least,
    exp.Min, exp.Max, exp.AnyValue, exp.First, exp.Last, exp.Mode, exp.ArgMin, exp.ArgMax,
    exp.FirstValue, exp.LastValue, exp.NthValue, exp.Lag, exp.Lead,
    exp.Substring, exp.Left, exp.Right, exp.Trim, exp.Upper, exp.Lower, exp.Initcap, exp.Cast,
    exp.Array, exp.Struct, exp.ArrayAgg, exp.JSONArrayAgg, exp.JSONFormat, exp.Unnest,
)  # fmt: skip
# The same for functions that arrive as Anonymous.
_CARRYING_FUNCTIONS = frozenset({"to_json", "to_jsonb", "row_to_json", "array_to_json", "json_group_array", "jsonb_agg"})


def _built_outputs(
    tree: exp.Expression, sources: list[tuple[exp.Table, Table]], dialect: str, pseudo: frozenset[str], *, phi: bool
) -> tuple[bool, ...] | None:
    """For each output column, whether the query can build its value rather than read one stored
    value; empty when it builds none, None when the select list cannot be traced.

    A cleaner gives a personal value it finds the token or stand-in the same value has in a
    column. A value the query builds would then give anyone who knows a value the token that
    finds its row: from text it typed, even split across literals as in
    'kenji.bauer' || '@example.com' or written as a struct key, or from letters cut out of
    stored text and joined, as in substr(city, 1, 1) || substr(city, 4, 1) || ...
    """
    trace = _BuiltTrace(tree, sources, dialect, pseudo, phi)
    if not trace.built(tree):
        return ()
    outputs = trace.outputs(tree)
    return None if _UNKNOWN in outputs else tuple(outputs)


def _replaced(star: exp.Star) -> list[exp.Expression]:
    """The values a star's REPLACE puts in place of columns."""
    return [alias.this for alias in star.args.get("replace") or []]


class _BuiltTrace(_OutputTrace):
    """Which output columns of a query hold a value it builds.

    A query builds a value from text it typed: a literal, or a struct key it names. It also
    builds one with any function or operator but those in _CARRIES, such as ||, concat,
    string_agg, chr or arithmetic, which can join or compute pieces of stored values into a
    value no row holds. A column of a CTE, subquery or VALUES list that holds a built value is
    followed by name as _TokenTrace follows tokens: a name built anywhere in the query counts
    everywhere in it. A name pseudogate cannot place counts too: the database names an unnamed
    expression itself, such as Postgres's replace for replace(...) or BigQuery's f0_, and a CTE
    or subquery read whole, as in to_json(t), puts the column names the query gave it in the
    value. A blank text, a type's size, and the position and length a text function cuts at do
    not count.
    """

    def __init__(
        self, tree: exp.Expression, sources: list[tuple[exp.Table, Table]], dialect: str, pseudo: frozenset[str], phi: bool
    ):
        super().__init__(sources, dialect, pseudo)
        self._phi = phi
        # The names of the CTEs, subqueries and VALUES lists a FROM reads: each can be read whole.
        self._derived = {
            ascii_lower(relation.alias_or_name)
            for select in tree.find_all(exp.Select)
            for relation in _from_relations(select)
            if id(relation) not in self._tables
        }
        # A name that stands for a catalog table in one place and a CTE or subquery in another is neither.
        self._catalog_tables = {ascii_lower(node.alias_or_name) for node, _ in sources} - self._derived
        self._catalog_columns = {ascii_lower(c.name) for _, table in sources for c in table.columns}
        self._names = {ascii_lower(a.alias) for a in tree.find_all(exp.Alias)} | {
            ascii_lower(column.name) for a in tree.find_all(exp.TableAlias) for column in a.args.get("columns") or []
        }
        self._built_names: set[str] = set()
        changed = True
        while changed:
            changed = False
            for name in list(self._renames(tree)):
                if name not in self._built_names:
                    self._built_names.add(name)
                    changed = True

    def built(self, node: exp.Expression) -> bool:
        queue = deque([node])
        while queue:
            node = queue.popleft()
            if isinstance(node, exp.Column):
                if self._column(node):
                    return True
                if isinstance(node.this, exp.Star):
                    queue.extend(_replaced(node.this))
                continue
            if isinstance(node, _TYPED_VALUES):
                if not (isinstance(node, exp.Literal) and node.is_string and not str(node.this).strip()):
                    return True
                continue
            if isinstance(node, exp.Star):
                if self._star_reads_derived(node):
                    return True
                queue.extend(_replaced(node))
                continue
            if isinstance(node, _NOT_TEXT):
                continue
            if isinstance(node, exp.PropertyEQ) or (isinstance(node, exp.Alias) and not isinstance(node.parent, exp.Select)):
                return True  # a struct key the query names, as in {'k': 1}, struct_pack(k := 1) or STRUCT(1 AS k)
            if isinstance(node, (exp.Func, exp.Binary, exp.Unary)) and not self._carries(node):
                return True
            skipped = frozenset().union(*(keys for kinds, keys in _NOT_RETURNED if isinstance(node, kinds)))
            queue.extend(child for child in node.iter_expressions() if child.arg_key not in skipped)
        return False

    @staticmethod
    def _carries(node: exp.Expression) -> bool:
        if isinstance(node, exp.Anonymous):
            return str(node.this).lower() in _CARRYING_FUNCTIONS
        return isinstance(node, _CARRIES)

    def _item(self, node: exp.Expression) -> bool:
        return self.built(node)

    def _catalog(self, table: Table) -> list:
        return [False] * len(_served_outputs(table) if self._phi else self._served(table))

    def _values(self, node: exp.Values) -> list:
        if not node.expressions:
            return [_UNKNOWN]
        first = node.expressions[0]
        return [self.built(node)] * (len(first.expressions) if isinstance(first, exp.Tuple) else 1)

    def _column(self, node: exp.Column) -> bool:
        name = ascii_lower(node.name)
        qualifier = ascii_lower(node.table) if node.table else ""
        if isinstance(node.this, exp.Star):  # t.* inside an expression
            return qualifier not in self._catalog_tables
        if qualifier in self._catalog_tables:
            return False
        if name in self._built_names or (not qualifier and name in self._derived):
            return True
        if qualifier in self._catalog_columns:
            return False  # a field of a catalog column, such as a struct's
        # A load-time column the query names is one of the table's, a date or timestamp with no fields.
        if name in self._catalog_columns or name in self._names or (not qualifier and name in self._pseudo):
            return False
        return qualifier != "" or name not in self._catalog_tables  # a catalog table read whole is not built

    def _star_reads_derived(self, star: exp.Star) -> bool:
        """Whether a bare * outside COUNT, in a select list or a function's argument, reads a CTE or subquery."""
        if isinstance(star.parent, exp.Count):
            return False
        select = star.find_ancestor(exp.Select)
        return select is not None and any(id(relation) not in self._tables for relation in _from_relations(select))

    def _renames(self, tree: exp.Expression):
        """Each name, folded, that holds a built value: an alias, a star's REPLACE or RENAME, a
        column list's name, a set operation's output name."""
        for alias in tree.find_all(exp.Alias):
            if isinstance(alias.parent, (exp.Select, exp.Star)) and self.built(alias.this):
                yield ascii_lower(alias.alias)
        for table_alias in tree.find_all(exp.TableAlias):
            names = table_alias.args.get("columns") or []
            entries = self._relation(table_alias.parent) if names else []
            for index, name in enumerate(names):
                entry = _entry(entries, index)
                if entry is _UNKNOWN or entry:
                    yield ascii_lower(name.name)
        for operation in tree.find_all(exp.SetOperation):
            first = operation
            while isinstance(first, (exp.SetOperation, exp.Subquery, exp.Paren)):
                first = first.this
            if operation.args.get("by_name") or not isinstance(first, exp.Select):
                continue
            for item, entry in zip(first.expressions, self.outputs(operation)):
                if entry is _UNKNOWN or _is_star(item):
                    break
                if entry and item.alias_or_name:
                    yield ascii_lower(item.alias_or_name)


def _reads_as_row(relation: exp.Expression) -> bool:
    return isinstance(relation, exp.Table) or (isinstance(relation, exp.Subquery) and isinstance(relation.this, exp.Query))


def _from_relations(select: exp.Select) -> list[exp.Expression]:
    from_ = select.args.get("from_")
    return [from_.this, *(join.this for join in select.args.get("joins") or [])] if from_ is not None else []


def _typed_token_uses(tree: exp.Expression, token_column, dialect: str) -> list[Column]:
    """Token columns stored as another type than text that the SQL hands to a function,
    cast, arithmetic or comparison.

    A token is text, so the database cannot apply year(), + INTERVAL, a cast to DATE or a
    comparison with a date to it. When the database rejects such a query for a type error,
    the gateway names these columns instead of passing on an error that quotes the rewrite.
    """
    found: dict[int, Column] = {}
    for node in tree.find_all(exp.Column):
        column = token_column(node)
        if column is None or not _stored_as_non_text(column.type, dialect):
            continue
        parent = node.parent
        while isinstance(parent, (exp.Paren, exp.Distinct)):
            parent = parent.parent
        if isinstance(parent, TOKEN_SAFE):
            continue
        if isinstance(parent, exp.Cast) and parent.to.is_type(*exp.DataType.TEXT_TYPES):
            continue
        if isinstance(parent, TYPED_USES) and not isinstance(parent, (exp.Connector, exp.DPipe)):
            found.setdefault(id(column), column)
    return list(found.values())


def _stored_as_non_text(stored_type: str, dialect: str) -> bool:
    """True when the column's stored type is known and is not text.

    An unknown type, such as Postgres's USER-DEFINED for an enum or citext, counts as text:
    the gateway then claims nothing about it.
    """
    try:
        built = exp.DataType.build(stored_type, dialect=dialect)
    except (ParseError, ValueError):
        return False
    unknown = (exp.DataType.Type.USERDEFINED, exp.DataType.Type.UNKNOWN)
    return not built.is_type(*exp.DataType.TEXT_TYPES, *unknown)


def _is_typed_value(side: exp.Expression) -> bool:
    if side.find(exp.Column) is not None or side.find(exp.Query) is not None:
        return False
    for literal in side.find_all(exp.Literal):
        if not (literal.is_string and TOKEN_PATTERN.match(literal.this)):
            return True
    return side.find(exp.Boolean) is not None


def _cap_rows(tree: exp.Expression, cap: int) -> None:
    current = tree.args.get("limit")
    count = None
    if isinstance(current, exp.Limit):
        count = current.expression
        if current.args.get("limit_options") is not None:  # LIMIT n PERCENT and similar
            count = None
    elif isinstance(current, exp.Fetch):
        count = current.args.get("count")
    if isinstance(count, exp.Literal) and not count.is_string and count.this.isdigit():
        if int(count.this) <= cap:
            return
    tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))

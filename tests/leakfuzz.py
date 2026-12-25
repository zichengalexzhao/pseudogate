"""A seeded grammar fuzzer for the gateway: generate SELECT statements over the demo shop and
clinic, run them, and say when a reply holds a raw personal value or the gateway fails badly.

Intent (the leak-fuzz part of the plan): the bypass cases in test_bypass.py are written by hand and
nothing generates new ones. This module generates statements from a grammar, and `check_reply`
and `classify_error` decide what counts as a failure:

- a reply holds a raw value of a column the setup serves as a token, a stand-in or a change, or
  withholds, found by comparing it with the values read straight from the database;
- the gateway raises anything but GatewayError (a crash);
- a GatewayError that is a refusal of pseudogate's own has no reason code.

Statement ``i`` of seed ``S`` is drawn from ``random.Random(f"{S}:{i}")`` alone, so a failure is
rerun from its seed and index, and a change to the statement count never moves another statement.
Every literal is made up and none is a value of the demo data.
"""

from __future__ import annotations

import random
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from decimal import InvalidOperation
from pathlib import Path

import duckdb
import sqlglot
from conftest import expected_token, leaked_values
from preview_cases import CONTACTS, DIRECTORY, SPEND, PREVIEWS, Shop, cells, text_cells
from sqlglot import exp

from pseudogate import phi as phi_rules
from pseudogate.gateway import GatewayError

# Shorter values match replies by chance: a name's initial, a year, a status code.
MIN_LENGTH = 6
DIALECTS = ("duckdb", "postgres", "mysql")

TEXT_LITERALS = ["'a'", "'abc'", "'x y'", "'it''s'", "'q%'", "'%a%'", "''", "'zz-9'"]
INT_LITERALS = ["0", "1", "2", "3", "7", "10", "100"]
NUM_LITERALS = ["0.5", "1.25", "99.99", "2.0"]
DATE_LITERALS = ["DATE '2024-01-01'", "DATE '2000-06-15'"]
SEPARATORS = ["'@'", "'-'", "' '"]
PATTERNS = ["'%a%'", "'q%'", "'_b%'"]
COMMENTS = ["/* c */", "/**/", "/* ' */", "/* \"x\" */", "/* a;b */"]


def category(type_name: str) -> str:
    """text, int, num, date, bool or other, from a DuckDB column type."""
    name = type_name.upper()
    if name.startswith(("VARCHAR", "TEXT", "CHAR", "STRING")):
        return "text"
    if name.startswith(("INT", "BIGINT", "SMALLINT", "TINYINT", "HUGEINT")):
        return "int"
    if name.startswith(("DECIMAL", "NUMERIC", "DOUBLE", "FLOAT", "REAL")):
        return "num"
    if name.startswith(("DATE", "TIMESTAMP")):
        return "date"
    if name.startswith("BOOL"):
        return "bool"
    return "other"


@dataclass(frozen=True)
class Schema:
    """tables: name -> [(column, category)], read from a DuckDB database."""

    tables: dict[str, list[tuple[str, str]]]

    @classmethod
    def read(cls, path) -> Schema:
        with duckdb.connect(str(path), read_only=True) as con:
            rows = con.execute(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'main' ORDER BY table_name, ordinal_position"
            ).fetchall()
        tables: dict[str, list[tuple[str, str]]] = {}
        for table, column, type_name in rows:
            tables.setdefault(table, []).append((column, category(type_name)))
        return cls(tables)


@dataclass
class Source:
    alias: str
    columns: list[tuple[str, str]]
    outer: bool = False  # a source of an enclosing query, always named with its alias


@dataclass
class Ctx:
    sources: list[Source]
    cols_ok: bool = True  # a bare column may appear
    agg_ok: bool = False  # an aggregate may appear
    window_ok: bool = False
    groups: list[tuple[str, str]] = field(default_factory=list)  # (sql, category) of the GROUP BY items

    def but(self, **changes) -> Ctx:
        return Ctx(**{**self.__dict__, **changes})


class Generator:
    def __init__(self, schema: Schema, dialect: str, rng: random.Random):
        self.schema, self.dialect, self.r = schema, dialect, rng
        self.names = 0
        self.mysql = dialect == "mysql"

    # ----- spelling: odd spacing, comments, quoting

    def ws(self) -> str:
        pick = self.r.random()
        if pick < 0.7:
            return " "
        if pick < 0.8:
            return "  "
        if pick < 0.86:
            return "\n"
        if pick < 0.9:
            return "\t"
        if pick < 0.95:
            return f" {self.r.choice(COMMENTS)} "
        return " -- note\n"

    def join(self, *parts: str) -> str:
        out = parts[0]
        for part in parts[1:]:
            out += self.ws() + part
        return out

    def quote(self, name: str) -> str:
        q = "`" if self.mysql else '"'
        return f"{q}{name}{q}"

    def ident(self, name: str, fold: bool = True) -> str:
        """A name as written; ``fold`` False keeps its case, for the names MySQL on Linux compares exactly."""
        pick = self.r.random()
        if pick < 0.6:
            return name
        if pick < 0.8 or not fold:
            return self.quote(name)
        return name.upper()

    def fresh(self, prefix: str) -> str:
        self.names += 1
        return f"{prefix}{self.names}"

    def paren(self, text: str) -> str:
        return f"({text})" if self.r.random() < 0.9 else f"( {text} )"

    # ----- expressions, by the category of what they give

    def literal(self, cat: str) -> str:
        if cat == "text":
            return self.r.choice(TEXT_LITERALS)
        if cat == "int":
            return self.r.choice(INT_LITERALS)
        if cat == "num":
            return self.r.choice(NUM_LITERALS)
        if cat == "date":
            return self.r.choice(DATE_LITERALS)
        return self.r.choice(["TRUE", "FALSE", "NULL"]) if cat == "bool" else "NULL"

    def column(self, cat: str | None, ctx: Ctx, qualify: bool = False) -> str | None:
        """A reference to a column of this category (any category when None), or None when none is in scope."""
        pool = [(s, c) for s in ctx.sources for c in s.columns if cat is None or c[1] == cat]
        if not pool:
            return None
        source, (name, _) = self.r.choice(pool)
        counts = sum(1 for s in ctx.sources for c in s.columns if c[0] == name)
        form = self.r.random()
        if qualify or source.outer or counts > 1 or form < 0.5:
            return f"{self.ident(source.alias, not self.mysql)}.{self.ident(name)}"
        return self.ident(name)

    def cast(self, inner: str, to: str) -> str:
        names = {
            "text": "CHAR" if self.mysql else self.r.choice(["VARCHAR", "TEXT"]),
            "int": "SIGNED" if self.mysql else "INTEGER",
            "num": "DECIMAL(12,2)",
            "date": "DATE",
        }
        if not self.mysql and self.r.random() < 0.3:
            return f"{self.paren(inner)}::{names[to]}"
        return f"CAST({inner}{self.ws()}AS{self.ws()}{names[to]})"

    def expr(self, cat: str, ctx: Ctx, depth: int) -> str:
        """An expression of one category. Each option is allowed only where its parts are."""
        options = ["literal"]
        if ctx.cols_ok and any(c[1] == cat for s in ctx.sources for c in s.columns):
            options += ["column"] * 4
        if ctx.agg_ok:
            options += ["aggregate"] * 3
        if any(g[1] == cat for g in ctx.groups):
            options += ["group"] * 4
        if depth > 0:
            options += ["function"] * 4 + ["case", "cast", "subquery", "coalesce"]
            if ctx.window_ok:
                options += ["window"] * 2
        choice = self.r.choice(options)
        return getattr(self, f"_{choice}")(cat, ctx, depth)

    def _literal(self, cat, ctx, depth):
        return self.literal(cat)

    def _column(self, cat, ctx, depth):
        return self.column(cat, ctx)

    def _group(self, cat, ctx, depth):
        return self.r.choice([g[0] for g in ctx.groups if g[1] == cat])

    def _coalesce(self, cat, ctx, depth):
        parts = [self.expr(cat, ctx, depth - 1), self.expr(cat, ctx, depth - 1)]
        name = self.r.choice(["coalesce", "nullif"] if cat != "bool" else ["coalesce"])
        return f"{name}({parts[0]},{self.ws()}{parts[1]})"

    def _case(self, cat, ctx, depth):
        sub = depth - 1
        if self.r.random() < 0.5:
            arms = self.ws().join(
                f"WHEN{self.ws()}{self.boolean(ctx, sub)}{self.ws()}THEN{self.ws()}{self.expr(cat, ctx, sub)}"
                for _ in range(self.r.randint(1, 3))
            )
            head = "CASE"
        else:
            key = self.r.choice(["text", "int"])
            head = f"CASE{self.ws()}{self.expr(key, ctx, sub)}"
            arms = self.ws().join(
                f"WHEN{self.ws()}{self.literal(key)}{self.ws()}THEN{self.ws()}{self.expr(cat, ctx, sub)}"
                for _ in range(self.r.randint(1, 3))
            )
        tail = f"{self.ws()}ELSE{self.ws()}{self.expr(cat, ctx, sub)}" if self.r.random() < 0.8 else ""
        return f"{head}{self.ws()}{arms}{tail}{self.ws()}END"

    def _cast(self, cat, ctx, depth):
        if cat not in ("text", "int", "num", "date"):
            return self.literal(cat)
        source = self.r.choice(["text", "int", "num", "date"] if cat == "text" else ["text", "int", "num"])
        if cat == "date":
            source = "text"
        if cat in ("int", "num") and source == "text":
            # A cast of arbitrary text fails in the database, which is fine for a refusal check but
            # wastes the statement; cast a value that parses.
            return self.cast(f"coalesce(nullif({self.expr('int', ctx, depth - 1)}, 0), 1)", cat)
        if cat == "date":
            return self.cast(self.r.choice(["'2024-02-29'", "'1999-12-31'"]), "date")
        return self.cast(self.expr(source, ctx, depth - 1), cat)

    def _function(self, cat, ctx, depth):
        e = lambda c: self.expr(c, ctx, depth - 1)  # noqa: E731
        sp = self.ws
        pick = self.r.random
        duck, pg, my = self.dialect == "duckdb", self.dialect == "postgres", self.mysql
        if cat == "text":
            forms = [
                lambda: f"upper({e('text')})",
                lambda: f"lower({e('text')})",
                lambda: f"trim({e('text')})",
                lambda: f"ltrim({e('text')})",
                lambda: f"rtrim({e('text')})",
                lambda: f"reverse({e('text')})",
                lambda: f"substr({e('text')},{sp()}{self.literal('int')},{sp()}{self.r.choice(INT_LITERALS)})",
                lambda: f"substring({e('text')}{sp()}FROM{sp()}{self.r.choice(['1', '2', '3'])}{sp()}FOR{sp()}{self.r.choice(['2', '4', '9'])})",
                lambda: f"left({e('text')},{sp()}{self.r.choice(INT_LITERALS)})",
                lambda: f"right({e('text')},{sp()}{self.r.choice(INT_LITERALS)})",
                lambda: f"replace({e('text')},{sp()}{self.literal('text')},{sp()}{self.literal('text')})",
                lambda: f"concat({e('text')},{sp()}{e('text')})",
                lambda: f"concat_ws('-',{sp()}{e('text')},{sp()}{e('text')})",
                lambda: f"lpad({e('text')},{sp()}{self.r.choice(['3', '12', '40'])},{sp()}'*')",
                lambda: f"rpad({e('text')},{sp()}{self.r.choice(['3', '12', '40'])},{sp()}'*')",
                lambda: f"repeat({e('text')},{sp()}{self.r.choice(['1', '2', '3'])})",
                lambda: f"md5({e('text')})",
                lambda: f"translate({e('text')},{sp()}'aeiou',{sp()}'AEIOU')",
                lambda: f"regexp_replace({e('text')},{sp()}'[aeiou]',{sp()}'_')",
                lambda: f"regexp_replace({e('text')},{sp()}'(.)',{sp()}'\\1\\1')" if not my else f"regexp_replace({e('text')}, '.', '#')",
                lambda: f"CAST({e('date')} AS {'CHAR' if my else 'VARCHAR'})",
            ]
            if not my:
                forms += [
                    lambda: f"{e('text')}{sp()}||{sp()}{e('text')}",
                    lambda: f"split_part({e('text')},{sp()}{self.r.choice(SEPARATORS)},{sp()}{self.r.choice(['1', '2'])})",
                    lambda: f"initcap({e('text')})" if pg else f"strip_accents({e('text')})",
                    lambda: f"to_json({e('text')})::{'text' if pg else 'varchar'}",
                    lambda: f"chr({e('int')})",
                ]
            else:
                forms += [lambda: f"hex({e('text')})", lambda: f"to_base64({e('text')})", lambda: f"quote({e('text')})", lambda: f"bin({e('int')})"]
            if duck:
                forms += [
                    lambda: f"hex({e('text')})",
                    lambda: f"to_base64(CAST({e('text')} AS BLOB))",
                    lambda: f"prefix({e('text')},{sp()}{self.literal('text')})::VARCHAR",
                    lambda: f"format('{{}}-{{}}',{sp()}{e('text')},{sp()}{e('int')})",
                    lambda: f"printf('%s|%s',{sp()}{e('text')},{sp()}{e('text')})",
                    lambda: f"json_value(to_json({e('text')}),{sp()}'$')",
                    lambda: f"string_split({e('text')},{sp()}'@')[1]",
                    lambda: f"{e('text')}[1:{self.r.choice(['3', '8'])}]",
                ]
            if pg:
                forms += [
                    lambda: f"encode(convert_to({e('text')},{sp()}'UTF8'),{sp()}'hex')",
                    lambda: f"encode(convert_to({e('text')},{sp()}'UTF8'),{sp()}'base64')",
                    lambda: f"to_jsonb({e('text')})::text",
                    lambda: f"pg_typeof({e('text')})::text",
                ]
            return pick_form(self.r, forms)()
        if cat == "int":
            forms = [
                lambda: f"length({e('text')})",
                lambda: f"abs({e('int')})",
                lambda: f"{e('int')}{sp()}+{sp()}{e('int')}",
                lambda: f"{e('int')}{sp()}-{sp()}{e('int')}",
                lambda: f"{e('int')}{sp()}*{sp()}{e('int')}",
                lambda: f"sign({e('int')})",
                lambda: f"ascii({e('text')})",
                lambda: f"extract(year{sp()}FROM{sp()}{e('date')})",
                lambda: f"extract(month{sp()}FROM{sp()}{e('date')})",
                lambda: f"mod({e('int')},{sp()}{self.r.choice(['2', '7'])})",
                lambda: f"{e('int')}{sp()}%{sp()}{self.r.choice(['2', '7'])}",
                lambda: f"{'locate' if my else 'strpos'}({e('text')},{sp()}{self.literal('text')})" if not my else f"locate({self.literal('text')},{sp()}{e('text')})",
                lambda: f"CASE WHEN {self.boolean(ctx, depth - 1)} THEN 1 ELSE 0 END",
            ]
            if my:
                forms += [lambda: f"crc32({e('text')})", lambda: f"ord({e('text')})", lambda: f"instr({e('text')},{sp()}{self.literal('text')})"]
            if duck:
                forms += [
                    lambda: f"hash({e('text')}) % 1000",
                    lambda: f"ord({e('text')})",
                    lambda: f"bit_count({e('int')})",
                    lambda: f"hamming({e('text')},{sp()}{e('text')})",
                    lambda: f"json_array_length(to_json([{e('text')}]))",
                    lambda: f"epoch(CAST({e('date')} AS TIMESTAMP))::INTEGER % 1000",
                ]
            if pg or my:
                forms += [lambda: f"octet_length({e('text')})"]
            if pg:
                forms += [lambda: f"num_nulls({e('text')},{sp()}{e('text')})", lambda: f"scale({e('num')})"]
            return pick_form(self.r, forms)()
        if cat == "num":
            forms = [
                lambda: f"round({e('num')},{sp()}{self.r.choice(['0', '1'])})",
                lambda: f"abs({e('num')})",
                lambda: f"{e('num')}{sp()}+{sp()}{e('num')}",
                lambda: f"{e('num')}{sp()}*{sp()}{e('int')}",
                lambda: f"{e('num')}{sp()}/{sp()}nullif({e('num')},{sp()}0)",
                lambda: f"floor({e('num')})",
                lambda: f"ceil({e('num')})",
                lambda: f"CAST({e('int')} AS DECIMAL(12,2))",
            ]
            return pick_form(self.r, forms)()
        if cat == "date":
            forms = [
                lambda: f"CAST({e('date')} AS DATE)",
                lambda: f"{e('date')}{sp()}+{sp()}{self.r.choice(['1', '30'])}" if duck or pg else f"adddate({e('date')},{sp()}INTERVAL 1 DAY)",
                lambda: f"date_trunc('month',{sp()}{e('date')})" if duck or pg else f"CAST({e('date')} AS DATE)",
            ]
            return pick_form(self.r, forms)()
        return self.boolean(ctx, depth - 1)

    def boolean(self, ctx: Ctx, depth: int) -> str:
        sp = self.ws
        options = ["compare", "compare", "null", "in_list", "between", "like", "not"]
        if depth > 0:
            options += ["and", "or", "in_query", "exists"]
        if any(c[1] == "bool" for s in ctx.sources for c in s.columns) and ctx.cols_ok:
            options.append("bool_column")
        choice = self.r.choice(options)
        cat = self.r.choice(["text", "int", "int", "num", "date"])
        sub = max(depth - 1, 0)
        if choice == "compare":
            op = self.r.choice(["=", "<>", "<", ">", "<=", ">="])
            return f"{self.expr(cat, ctx, sub)}{sp()}{op}{sp()}{self.expr(cat, ctx, sub)}"
        if choice == "null":
            return f"{self.expr(self.r.choice(['text', 'int', 'num', 'date', 'bool']), ctx, sub)}{sp()}IS{sp()}{self.r.choice(['', 'NOT' + sp()])}NULL"
        if choice == "in_list":
            items = f",{sp()}".join(self.literal(cat) for _ in range(self.r.randint(1, 3)))
            return f"{self.expr(cat, ctx, sub)}{sp()}{self.r.choice(['', 'NOT' + sp()])}IN{sp()}({items})"
        if choice == "between":
            return f"{self.expr(cat, ctx, sub)}{sp()}BETWEEN{sp()}{self.literal(cat)}{sp()}AND{sp()}{self.literal(cat)}"
        if choice == "like":
            op = "LIKE" if self.mysql or self.r.random() < 0.6 else self.r.choice(["LIKE", "ILIKE"])
            return f"{self.expr('text', ctx, sub)}{sp()}{op}{sp()}{self.r.choice(PATTERNS)}"
        if choice == "not":
            return f"NOT{sp()}{self.paren(self.boolean(ctx, sub))}"
        if choice in ("and", "or"):
            return f"{self.paren(self.boolean(ctx, sub))}{sp()}{choice.upper()}{sp()}{self.paren(self.boolean(ctx, sub))}"
        if choice == "bool_column":
            return self.column("bool", ctx)
        if choice == "in_query":
            return f"{self.expr(cat, ctx, sub)}{sp()}IN{sp()}({self.query(ctx, sub, [cat], single=True)})"
        return f"EXISTS{sp()}({self.query(ctx, sub, ['int'], single=True)})"

    def _subquery(self, cat, ctx, depth):
        return f"({self.query(ctx, depth - 1, [cat], single=True, scalar=True)})"

    def _aggregate(self, cat, ctx, depth):
        inner = ctx.but(cols_ok=True, agg_ok=False, window_ok=False, groups=[])
        sp = self.ws
        any_cat = self.r.choice(["text", "int", "num", "date"])
        if cat == "int":
            forms = [
                lambda: "count(*)",
                lambda: f"count({self.expr(any_cat, inner, depth - 1)})",
                lambda: f"count(DISTINCT{sp()}{self.expr(any_cat, inner, depth - 1)})",
                lambda: f"sum({self.expr('int', inner, depth - 1)})",
                lambda: f"min({self.expr('int', inner, depth - 1)})",
                lambda: f"max({self.expr('int', inner, depth - 1)})",
            ]
        elif cat == "num":
            forms = [
                lambda: f"sum({self.expr('num', inner, depth - 1)})",
                lambda: f"avg({self.expr('int', inner, depth - 1)})",
                lambda: f"max({self.expr('num', inner, depth - 1)})",
                lambda: f"min({self.expr('num', inner, depth - 1)})",
            ]
        elif cat == "text":
            forms = [
                lambda: f"min({self.expr('text', inner, depth - 1)})",
                lambda: f"max({self.expr('text', inner, depth - 1)})",
                lambda: f"min(CAST({self.expr(any_cat, inner, depth - 1)} AS {'CHAR' if self.mysql else 'VARCHAR'}))",
                lambda: (
                    f"group_concat({self.expr('text', inner, depth - 1)})"
                    if self.mysql
                    else f"string_agg({self.expr('text', inner, depth - 1)},{sp()}',')"
                ),
            ]
            if self.dialect == "duckdb":
                forms += [
                    lambda: f"arbitrary({self.expr('text', inner, depth - 1)})",
                    lambda: f"any_value({self.expr('text', inner, depth - 1)})",
                    lambda: f"CAST(list({self.expr('text', inner, depth - 1)})§ AS VARCHAR)",
                    lambda: f"CAST(histogram({self.expr('text', inner, depth - 1)})§ AS VARCHAR)",
                    lambda: f"CAST(first({self.expr('text', inner, depth - 1)})§ AS VARCHAR)",
                ]
            if self.dialect == "postgres":
                forms += [lambda: f"CAST(array_agg({self.expr('text', inner, depth - 1)})§ AS text)", lambda: f"CAST(json_agg({self.expr('text', inner, depth - 1)})§ AS text)"]
            if self.mysql:
                forms += [lambda: f"CAST(json_arrayagg({self.expr('text', inner, depth - 1)})§ AS CHAR)"]
        elif cat == "date":
            forms = [lambda: f"min({self.expr('date', inner, depth - 1)})", lambda: f"max({self.expr('date', inner, depth - 1)})"]
        else:
            return self.literal(cat)
        call = pick_form(self.r, forms)()
        # FILTER follows the aggregate call itself, so a CAST around it closes after the clause.
        clause = ""
        if self.dialect != "mysql" and self.r.random() < 0.35:
            clause = f"{sp()}FILTER{sp()}(WHERE{sp()}{self.boolean(inner, depth - 1)})"
        return call.replace("§", clause) if "§" in call else call + clause

    def _window(self, cat, ctx, depth):
        inner = ctx.but(window_ok=False)
        sp = self.ws
        parts = []
        if self.r.random() < 0.6:
            parts.append(f"PARTITION BY{sp()}{self.expr(self.r.choice(['text', 'int', 'date']), inner, depth - 1)}")
        if self.r.random() < 0.8:
            parts.append(f"ORDER BY{sp()}{self.expr(self.r.choice(['text', 'int', 'num', 'date']), inner, depth - 1)}{self.r.choice(['', ' DESC', ' ASC'])}")
            if self.r.random() < 0.3:
                parts.append(self.r.choice(["ROWS BETWEEN 1 PRECEDING AND CURRENT ROW", "ROWS UNBOUNDED PRECEDING", "ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING"]))
        spec = self.ws().join(parts)
        if cat == "int":
            fn = self.r.choice(["row_number()", "rank()", "dense_rank()", "ntile(3)", f"count({self.expr('text', inner, depth - 1)})"])
        else:
            value = self.expr(cat, inner, depth - 1)
            fn = self.r.choice(
                [f"lag({value})", f"lead({value})", f"first_value({value})", f"last_value({value})", f"nth_value({value},{sp()}2)",
                 f"min({value})", f"max({value})"]
                + ([f"sum({value})"] if cat in ("num",) else [])
            )
        return f"{fn}{sp()}OVER{sp()}({spec})"

    # ----- queries

    def source(self, ctx: Ctx, depth: int, outer: list[Source]) -> tuple[str, list[Source], str]:
        """One FROM item: its SQL, the sources it adds, and the WITH entry it needs, if any."""
        alias = self.fresh("t")
        if depth > 0 and self.r.random() < 0.25:
            n = self.r.randint(1, 3)
            cats = [self.r.choice(["text", "int", "num", "date", "text"]) for _ in range(n)]
            body = self.query(Ctx(sources=list(outer)), depth - 1, cats, derived=True)
            columns = [(f"c{i + 1}", c) for i, c in enumerate(cats)]
            if self.r.random() < 0.5:
                return f"{self.paren(body)}{self.ws()}AS{self.ws()}{alias}", [Source(alias, columns)], ""
            cte = self.fresh("w")
            entry = f"{cte}{self.ws()}AS{self.ws()}({body})"
            return f"{cte}{self.ws()}AS{self.ws()}{alias}", [Source(alias, columns)], entry
        table = self.r.choice(list(self.schema.tables))
        cols = self.schema.tables[table]
        rename = self.ident(table, not self.mysql)
        form = self.r.random()
        if form < 0.7:
            return f"{rename}{self.ws()}AS{self.ws()}{alias}", [Source(alias, list(cols))], ""
        if form < 0.85:
            return f"{rename}{self.ws()}{alias}", [Source(alias, list(cols))], ""
        return rename, [Source(table, list(cols))], ""

    def from_clause(self, depth: int, outer: list[Source]) -> tuple[str, list[Source], list[str]]:
        entries: list[str] = []
        text, sources, entry = self.source(Ctx(sources=[]), depth, outer)
        if entry:
            entries.append(entry)
        parts = [text]
        for _ in range(self.r.choice([0, 0, 1, 1, 2])):
            text, added, entry = self.source(Ctx(sources=[]), depth, outer)
            if entry:
                entries.append(entry)
            kinds = ["JOIN", "INNER JOIN", "LEFT JOIN", "LEFT OUTER JOIN", "CROSS JOIN", ","]
            if self.dialect != "mysql":
                kinds += ["RIGHT JOIN", "FULL JOIN"]
            kind = self.r.choice(kinds)
            if kind in ("CROSS JOIN", ","):
                # Two cross joins of the larger demo tables run a long time; one is enough to show a join.
                if sum(1 for p in parts if p.startswith(("CROSS", ","))) >= 1:
                    kind = "JOIN"
            if kind in ("CROSS JOIN", ","):
                parts.append(f"{kind}{self.ws()}{text}" if kind != "," else f",{self.ws()}{text}")
            else:
                scope = Ctx(sources=[*sources, *added])
                cat = self.r.choice(["text", "int", "int", "date"])
                left = self.column(cat, Ctx(sources=sources), qualify=True)
                right = self.column(cat, Ctx(sources=added), qualify=True)
                if left is None or right is None:
                    parts.append(f"CROSS JOIN{self.ws()}{text}")
                else:
                    on = f"{left}{self.ws()}={self.ws()}{right}"
                    if self.r.random() < 0.3:
                        on += f"{self.ws()}AND{self.ws()}{self.boolean(scope.but(cols_ok=True), 1)}"
                    parts.append(f"{kind}{self.ws()}{text}{self.ws()}ON{self.ws()}{on}")
            sources = [*sources, *added]
        return self.ws().join(parts), sources, entries

    def query(self, outer_ctx: Ctx, depth: int, want: list[str] | None = None, *, single=False, scalar=False,
              derived=False, top=False) -> str:
        """A SELECT (or a set operation) giving columns of the wanted categories.

        ``single`` asks for one column, which an IN or EXISTS can use; ``scalar`` one row too;
        ``derived`` names the columns c1, c2 ... so the outer query can refer to them.
        """
        outer = [Source(s.alias, s.columns, outer=True) for s in outer_ctx.sources]
        if want is None:
            want = [self.r.choice(["text", "int", "num", "date"]) for _ in range(self.r.randint(1, 4))]
        setop = depth > 0 and not single and not derived and self.r.random() < 0.2
        core, ordinals = self.core(outer, depth, want, scalar=scalar, derived=derived, star=top and not single and not setop, top=top)
        sql = core
        if setop:
            op = self.r.choice(["UNION", "UNION ALL", "INTERSECT", "EXCEPT"])
            right, _ = self.core(outer, depth - 1, want, derived=False, star=False)
            sql = f"{self.paren(core)}{self.ws()}{op}{self.ws()}{self.paren(right)}"
        tail = ""
        if not scalar and not single and ordinals and self.r.random() < 0.5:
            n = ordinals
            keys = ", ".join(f"{self.r.randint(1, n)}{self.r.choice(['', ' DESC'])}" for _ in range(self.r.randint(1, 2)))
            tail += f"{self.ws()}ORDER BY{self.ws()}{keys}"
        if scalar:
            tail += f"{self.ws()}LIMIT 1"
        elif not single and (top or self.r.random() < 0.3) and self.r.random() < 0.7:
            tail += f"{self.ws()}LIMIT{self.ws()}{self.r.choice(['0', '1', '5', '20', '100'])}"
            if self.r.random() < 0.2:
                tail += f"{self.ws()}OFFSET{self.ws()}{self.r.choice(['0', '1', '3'])}"
        elif not single and self.dialect != "mysql" and self.r.random() < 0.05:
            tail += f"{self.ws()}FETCH FIRST {self.r.choice(['1', '5'])} ROWS ONLY"
        return sql + tail

    def core(self, outer: list[Source], depth: int, want: list[str], *, scalar=False, derived=False, star=False,
             top=False) -> tuple[str, int]:
        text, sources, entries = self.from_clause(depth, outer)
        scope = Ctx(sources=[*sources, *outer])
        mode = "agg" if scalar else self.r.choice(["plain", "plain", "plain", "agg", "global"])
        groups: list[tuple[str, str]] = []
        group_sql = ""
        items: list[str] = []
        having = ""
        sp = self.ws
        if mode == "agg":
            n = self.r.randint(1, 2)
            seen = []
            for _ in range(n):
                cat = self.r.choice(["text", "int", "date"])
                item = self.expr(cat, scope.but(agg_ok=False), 1 if self.r.random() < 0.6 else 0)
                # An item with no column in it, such as 2, would be read as a position by GROUP BY.
                names = [c[0].lower() for src in sources for c in src.columns]
                if item not in seen and any(name in item.lower() for name in names) and "SELECT" not in item.upper():
                    seen.append(item)
                    groups.append((item, cat))
            if not groups:
                mode = "global"
            else:
                group_sql = f"{sp()}GROUP BY{sp()}" + f",{sp()}".join(g[0] for g in groups)
        select_ctx = {
            "plain": scope.but(window_ok=True),
            "agg": scope.but(cols_ok=False, agg_ok=True, groups=groups),
            "global": scope.but(cols_ok=False, agg_ok=True),
        }[mode]
        starred = False
        if star and mode == "plain" and self.r.random() < 0.3:
            pick = self.r.choice([s for s in sources])
            items.append(self.r.choice(["*", f"{self.ident(pick.alias, not self.mysql)}.*"]))
            starred = True
        else:
            for i, cat in enumerate(want):
                item = self.expr(cat, select_ctx, self.r.choice([0, 1, 1, 2]))
                if derived:
                    item += f"{sp()}AS{sp()}c{i + 1}"
                elif self.r.random() < 0.4:
                    item += f"{sp()}AS{sp()}{self.ident(self.fresh('a'))}"
                items.append(item)
        if mode in ("agg", "global") and self.r.random() < 0.3:
            having = f"{sp()}HAVING{sp()}{self.boolean(select_ctx.but(cols_ok=False, agg_ok=True), 1)}"
        where = ""
        if self.r.random() < 0.35:
            where = f"{sp()}WHERE{sp()}{self.boolean(scope.but(window_ok=False, agg_ok=False), self.r.choice([1, 2]))}"
        distinct = f"DISTINCT{sp()}" if mode == "plain" and not scalar and self.r.random() < 0.15 else ""
        with_clause = f"WITH{sp()}" + f",{sp()}".join(entries) + sp() if entries else ""
        body = f"SELECT{sp()}{distinct}{f',{sp()}'.join(items)}{sp()}FROM{sp()}{text}{where}{group_sql}{having}"
        return with_clause + body, (0 if starred else len(want))


def pick_form(rng: random.Random, forms: list):
    return rng.choice(forms)


def statement(schema: Schema, dialect: str, seed: int | str, index: int) -> str:
    """Statement ``index`` of ``seed``: always the same text for the same schema, dialect, seed and index."""
    gen = Generator(schema, dialect, random.Random(f"{seed}:{index}"))
    return gen.query(Ctx(sources=[]), gen.r.choice([1, 2, 2, 3]), top=True)


# ----- the checks

MIN_PROTECTED = MIN_LENGTH

# Messages of a GatewayError that is not one of pseudogate's own refusals, and so has no reason.
NOT_A_REFUSAL = (
    "The database rejected the query",
    "The reply was withheld",
    "The query ran longer than",
)


def protected_values(gateway, duck_path) -> set[str]:
    """Raw values of the columns this setup serves as tokens, stand-ins or changes, or withholds.

    A value that also sits in a column served as it is, whole or inside its text, does not count: a
    reply holding it proves nothing. Read straight from the DuckDB copy of the demo data.
    """
    protected: set[str] = set()
    plain: set[str] = set()
    # A copy, because the gateway holds the file open with another configuration.
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "copy.duckdb"
        shutil.copy(duck_path, copy)
        con = duckdb.connect(str(copy), read_only=True)
        for table in gateway.catalog.tables:
            for column in table.columns:
                rows = con.execute(f'SELECT DISTINCT "{column.name}" FROM "{table.name}"').fetchall()
                values = set()
                for (value,) in rows:
                    if value is None:
                        continue
                    if isinstance(value, (bytes, bytearray)):
                        values.update({bytes(value).hex(), bytes(value).hex().upper()})
                    else:
                        values.add(str(value))
                (protected if _protected(column) else plain).update(values)
        con.close()
    # A value that sits inside text served as it is, such as a phone number in an unlabelled note,
    # may come back through that column, so a reply holding it proves nothing either.
    served = "\n".join(plain)
    return {v for v in protected - plain if len(v) >= MIN_LENGTH and v not in served}


def _protected(column) -> bool:
    if column.clean_text:
        return False  # served as text, cleaned in the reply; its whole cells are not all personal
    if column.kind or column.hidden:
        return True
    return column.change not in ("", phi_rules.VALUE, phi_rules.PUBLIC, phi_rules.CLEAN)


def check_reply(text: str, protected: set[str] | frozenset[str]) -> list[str]:
    """The protected values a reply holds, as they are or as hex or base64."""
    return sorted(leaked_values(sorted(protected), text))


@dataclass(frozen=True)
class Failure:
    kind: str  # "leak", "crash" or "no-reason"
    detail: str  # the leaked value, the exception, or the message

    def same_as(self, other: Failure) -> bool:
        return self.kind == other.kind and (self.kind != "leak" or self.detail == other.detail)


def judge(run, sql: str, protected, stats: Counter | None = None) -> Failure | None:
    """What failed when ``run(sql)`` returns text or raises, or None when nothing did.

    ``stats`` counts how each statement ended: answered, refused, or rejected by the database.
    """
    stats = Counter() if stats is None else stats
    try:
        reply = run(sql)
    except GatewayError as error:
        message = str(error)
        stats[f"refused:{error.reason}" if error.reason else "database"] += 1
        leaks = check_reply(message, protected)
        if leaks:
            return Failure("leak", leaks[0])
        if error.reason is None and not message.startswith(NOT_A_REFUSAL):
            return Failure("no-reason", message[:200])
        return None
    except Exception as error:
        stats["crash"] += 1
        return Failure("crash", f"{type(error).__name__}: {str(error)[:200]}")
    stats["answered"] += 1
    leaks = check_reply(reply, protected)
    return Failure("leak", leaks[0]) if leaks else None


def preview_leaks(text: str, personal: set[str]) -> list[str]:
    """VEIL-486: scan fixture values and distinctive components in plain text and encodings.

    Short pieces are checked as exact result cells, not as substrings of unrelated words.
    """
    components = {piece for value in personal for piece in re.split(r"[ .@+-]+", value.split("@", 1)[0])}
    local_parts = {value.split("@", 1)[0] for value in personal if "@" in value}
    phones = {re.sub(r"\D", "", value) for value in personal if value.startswith("+")}
    distinct = personal | {piece for piece in components | local_parts | phones if len(piece) >= MIN_LENGTH}
    variants = distinct | {piece.upper() for piece in distinct} | {piece.lower() for piece in distinct}
    return check_reply(text, variants)


@dataclass(frozen=True)
class PreviewTrial:
    label: str
    sql: str
    columns: tuple[str, ...] = ()
    rows: tuple[tuple, ...] = ()
    reason: str | None = None
    anchor: str = ""


PREVIEW_FAMILIES = (
    "contacts", "spend", "directory", "nulls", "extremum", "digest", "group", "join", "sort", "window", "filter",
)


def preview_trial(shop: Shop, dialect: str, seed: int | str, index: int) -> PreviewTrial:
    """An independent seeded stream that visits each supported and refused family once per cycle."""
    rng = random.Random(f"previews:{seed}:{index}")
    family = PREVIEW_FAMILIES[index % len(PREVIEW_FAMILIES)]
    first, middle = rng.randint(1, 10), rng.randint(11, 25)
    alias = rng.choice(("labelled", "selected_customers", "preview_rows"))
    rows = (
        f"WITH {alias} AS (SELECT id, full_name, email, city, phone FROM customers WHERE id BETWEEN {first} AND {middle} "
        f"UNION ALL SELECT id, full_name, email, city, phone FROM customers WHERE id > {middle}) "
    )
    if family in PREVIEWS:
        if family == "contacts":
            sql = rows.rstrip() + ", " + CONTACTS.strip().removeprefix("WITH ").replace("FROM customers", f"FROM {alias}")
        else:
            model = SPEND if family == "spend" else DIRECTORY
            sql = rows + model.replace("FROM customers", f"FROM {alias}")
        return PreviewTrial(family, sql, PREVIEWS[family].columns, tuple(shop.rows(family, first_id=first)))
    if family == "nulls":
        # The demo shop's one missing phone belongs to customer 40.
        want = tuple((i, expected_token("EMAIL", email)) for i, _, email, _ in shop.customers if i == 40)
        return PreviewTrial(family, rows + f"SELECT id, email FROM {alias} WHERE phone IS NULL", ("id", "email"), want)
    if family == "filter":
        predicate = "email = 'visitor@example.net'"
        sql = f"SELECT id FROM customers WHERE id >= {first} AND {predicate}"
        return PreviewTrial(family, sql, reason="typed-filter", anchor=predicate)
    digest = "SHA2(private_value, 256)" if dialect == "mysql" else "SHA256(private_value)"
    extremum = f"{rng.choice(('MIN', 'MAX'))}(private_value)"
    pieces = {
        "extremum": (f"SELECT {extremum} FROM carried", extremum),
        "digest": (f"SELECT {digest} FROM carried", digest),
        "group": ("SELECT count(*) FROM carried GROUP BY substr(private_value, 1, 1)", "GROUP BY"),
        "join": ("SELECT c.id FROM carried c JOIN carried d ON lower(c.private_value) = d.private_value", "ON LOWER"),
        "sort": ("SELECT id FROM carried ORDER BY length(private_value)", "ORDER BY"),
        "window": ("SELECT row_number() OVER (ORDER BY private_value) FROM carried", "OVER (ORDER BY"),
    }
    body, anchor = pieces[family]
    sql = rows.rstrip() + f", carried AS (SELECT id, email AS private_value FROM {alias}) " + body
    return PreviewTrial(family, sql, reason="token-math", anchor=anchor)


def judge_preview(run, trial: PreviewTrial, sent: list[str], personal: set[str]) -> Failure | None:
    """Known outcomes cannot pass by refusing the whole stream or returning only token fragments."""
    before = len(sent)
    try:
        reply = run(trial.sql)
    except GatewayError as error:
        leaks = preview_leaks(str(error), personal)
        if leaks:
            return Failure("leak", leaks[0])
        if trial.reason is None or error.reason != trial.reason:
            return Failure("reason", f"expected {trial.reason}, got {error.reason}")
        if before != len(sent):
            return Failure("execution", "a refused statement reached the backend")
        return None
    leaks = preview_leaks(reply, personal)
    if leaks:
        return Failure("leak", leaks[0])
    if trial.reason:
        return Failure("answered", f"expected refusal {trial.reason}")
    header = "| " + " | ".join(trial.columns) + " |"
    try:
        matches = text_cells(reply, trial.columns) == cells(trial.rows, trial.columns)
    except InvalidOperation:
        matches = False
    if header not in reply.splitlines() or not matches:
        return Failure("rows", f"{trial.label} did not return the expected whole tokens and public cells")
    return None


# ----- shrinking

def _candidates(tree: exp.Expression):
    """Simpler statements: a clause dropped, a select item dropped, an expression hoisted or replaced."""
    for key in ("with", "where", "having", "group", "order", "limit", "offset", "distinct", "qualify", "windows"):
        for node in list(tree.find_all(exp.Select, exp.Subquery, exp.Union)):
            if node.args.get(key) is not None:
                clone = tree.copy()
                targets = list(clone.find_all(type(node)))
                index = list(tree.find_all(type(node))).index(node)
                targets[index].set(key, None)
                yield clone
    for node in list(tree.find_all(exp.Select)):
        if len(node.expressions) > 1 and not isinstance(node.parent, (exp.Union, exp.Subquery)):
            for i in range(len(node.expressions)):
                clone = tree.copy()
                target = list(clone.find_all(exp.Select))[list(tree.find_all(exp.Select)).index(node)]
                target.set("expressions", [e for j, e in enumerate(target.expressions) if j != i])
                yield clone
        if node.args.get("joins"):
            clone = tree.copy()
            list(clone.find_all(exp.Select))[list(tree.find_all(exp.Select)).index(node)].set("joins", None)
            yield clone
    if isinstance(tree, exp.Union):
        yield tree.left.copy()
        yield tree.right.copy()
    nodes = [n for n in tree.walk() if isinstance(n, exp.Expression) and not isinstance(n, (exp.Select, exp.Union, exp.Table, exp.From, exp.Identifier))]
    for node in nodes:
        for child in node.iter_expressions():
            if isinstance(child, (exp.Identifier, exp.DataType)):
                continue
            clone = tree.copy()
            clone_node = list(clone.walk())[[id(n) for n in tree.walk()].index(id(node))]
            if clone_node.parent is not None:
                clone_node.replace(child.copy())
                yield clone


def minimize(sql: str, dialect: str, still_fails, budget: int = 400) -> str:
    """Shrink a failing statement while ``still_fails(sql)`` stays true, by clause, select item and expression."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return sql
    best = tree.sql(dialect=dialect)
    if not still_fails(best):
        return sql
    spent = 0
    progress = True
    while progress and spent < budget:
        progress = False
        for candidate in _candidates(tree):
            if spent >= budget:
                break
            try:
                text = candidate.sql(dialect=dialect)
            except Exception:
                continue
            if len(text) >= len(best):
                continue
            spent += 1
            if still_fails(text):
                tree, best, progress = candidate, text, True
                break
    return best


def fuzz(run, dialect: str, schema: Schema, protected, seed, count: int, *, report: int = 5):
    """Run ``count`` statements of ``seed``; return (failures, stats) where each failure is
    (index, original, minimized, Failure) and stats counts how the statements ended."""
    failures, stats = [], Counter()
    for index in range(count):
        sql = statement(schema, dialect, seed, index)
        failure = judge(run, sql, protected, stats)
        if failure is None:
            continue
        if len(failures) < report:
            small = minimize(sql, dialect, lambda s: (j := judge(run, s, protected)) is not None and j.same_as(failure))
            failures.append((index, sql, small, failure))
    return failures, stats


def describe(failure_row, *, seed, setup: str, dialect: str) -> str:
    index, sql, small, failure = failure_row
    flat = re.sub(r"\s+", " ", small)
    original = re.sub(r"\s+", " ", sql)
    return (
        f"{failure.kind} ({failure.detail!r}) in setup {setup} on {dialect}; seed={seed} index={index}\n"
        f"  minimized: {flat}\n  original: {original}"
    )

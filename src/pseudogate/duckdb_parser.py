from __future__ import annotations

from functools import cache

from sqlglot import exp
from sqlglot.dialects.duckdb import DuckDB
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType


class _BacktickTokenizer(DuckDB.Tokenizer):
    IDENTIFIERS = [*DuckDB.Tokenizer.IDENTIFIERS, "`"]


@cache
def _native_backtick_identifiers() -> bool:
    from duckdb import token_type, tokenize

    # Older DuckDB lexers read backticks as operators, even in a parsed SELECT.
    return tokenize("`x`") == [(0, token_type.identifier)]


def parse_duckdb(sql: str) -> list[exp.Expression | None]:
    dialect = DuckDB()
    if "`" not in sql or not _native_backtick_identifiers():
        return dialect.parse(sql)
    try:
        tokens = _BacktickTokenizer(dialect=dialect).tokenize(sql)
    except TokenError:
        raise ParseError("syntax error") from None
    for token in tokens:
        if token.token_type == TokenType.IDENTIFIER and not token.text and sql[token.start] == "`":
            description = "zero-length delimited identifier"
            raise ParseError.new(description, description=description, line=token.line, col=token.col)
    return dialect.parser().parse(tokens, sql)

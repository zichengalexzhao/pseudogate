"""Stable pseudonyms across database projections and local text cleaning."""

import secrets

import duckdb
import pytest
from sqlglot import exp

from pseudogate.tokens import TokenKey, token_sql


@pytest.mark.parametrize("size", [16, 64, 65, 128])
def test_local_tokens_match_database_for_utf8_and_long_keys(size):
    key = TokenKey(secrets.token_bytes(size))
    values = ["", "配送を確認しました", "Réception", "user@example.org", "a\x00b"]
    with duckdb.connect() as db:
        db.execute("create table items(idx int, body varchar)")
        db.executemany("insert into items values (?, ?)", list(enumerate(values)))
        projection = token_sql(exp.column("body"), "SECRET", "duckdb").sql(dialect="duckdb")
        rows = db.execute(f"select {projection} from items order by idx", key.params()).fetchall()
    assert rows == [(key.token("SECRET", value),) for value in values]

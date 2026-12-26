"""DuckDB identifier quotes at the SQL parser and gateway boundaries."""

import duckdb
import pytest
import sqlglot
from conftest import TOP_CUSTOMER, expected_token, open_gateway, table_rows, watch_database

from pseudogate.duckdb_parser import parse_duckdb
from pseudogate.gateway import GatewayError

CUSTOMER_ID = TOP_CUSTOMER["id"]
BACKTICK_SELECT = f"SELECT `c`.`email` FROM `customers` AS `c` WHERE `c`.`id` = {CUSTOMER_ID}"
DOUBLE_QUOTED_SELECT = f'SELECT "c"."email" FROM "customers" AS "c" WHERE "c"."id" = {CUSTOMER_ID}'


@pytest.fixture(scope="session")
def native_backtick_support():
    with duckdb.connect(":memory:", config={"enable_external_access": False}) as native:
        try:
            native.extract_statements(BACKTICK_SELECT)
        except duckdb.ParserException:
            pytest.skip("this DuckDB does not support backtick identifiers")


@pytest.fixture
def backtick_gateway(demo_duckdb, native_backtick_support, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def test_duckdb_backtick_query_returns_same_protected_result(demo_duckdb, native_backtick_support, monkeypatch):
    with duckdb.connect(str(demo_duckdb), read_only=True) as native:
        assert native.execute(BACKTICK_SELECT).fetchall() == [(TOP_CUSTOMER["email"],)]
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    try:
        protected = gateway.run_query(BACKTICK_SELECT)
        assert protected == gateway.run_query(DOUBLE_QUOTED_SELECT)
        assert table_rows(protected) == [[expected_token("EMAIL", TOP_CUSTOMER["email"])]]
        assert TOP_CUSTOMER["email"] not in protected
    finally:
        gateway.backend.close()


@pytest.mark.parametrize(
    ("template", "reason"),
    [
        ("SELECT lower({q}email{q}) FROM {q}customers{q}", "token-math"),
        ("SELECT {q}email{q} FROM {q}customers{q}; SELECT 1", "statements"),
        ("VALUES ({q}id{q})", "read-only"),
        ("SELECT {q}id{q} FROM {q}unlisted_table{q}", "unknown-table"),
    ],
    ids=["token-math", "statements", "read-only", "unknown-table"],
)
def test_duckdb_backtick_refusal_parity(backtick_gateway, monkeypatch, template, reason):
    sent = watch_database(backtick_gateway, monkeypatch)
    with pytest.raises(GatewayError) as canonical:
        backtick_gateway.run_query(template.format(q='"'))
    with pytest.raises(GatewayError) as quoted:
        backtick_gateway.run_query(template.format(q="`"))
    assert quoted.value.reason == canonical.value.reason == reason
    assert str(quoted.value) == str(canonical.value)
    assert sent == []


@pytest.mark.parametrize("identifier", ["`", "``"], ids=["unterminated", "empty"])
def test_duckdb_backtick_bad_identifier_is_refused(backtick_gateway, monkeypatch, identifier):
    sent = watch_database(backtick_gateway, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        backtick_gateway.run_query(f"SELECT {identifier} FROM customers")
    assert refusal.value.reason == "parse"
    assert str(refusal.value).startswith("The query is not valid DuckDB SQL:")
    assert sent == []


def test_duckdb_parser_matches_installed_lexer():
    backticks = "SELECT `a;b` FROM `customers`"
    double_quotes = 'SELECT "a;b" FROM "customers"'
    with duckdb.connect(":memory:", config={"enable_external_access": False}) as native:
        try:
            native.extract_statements(backticks)
        except duckdb.ParserException:
            with pytest.raises(sqlglot.errors.ParseError):
                parse_duckdb(backticks)
            return
    assert parse_duckdb(backticks) == sqlglot.parse(double_quotes, read="duckdb")


def test_duckdb_parser_keeps_literals_comments_and_delimiter_escapes(native_backtick_support):
    original = '''SELECT `e"mail` AS `alias``name`, 'a`b', $$c`d$$ /* e`f */ FROM `customers`'''
    canonical = '''SELECT "e""mail" AS "alias`name", 'a`b', $$c`d$$ /* e`f */ FROM "customers"'''
    parsed = parse_duckdb(original)
    expected = sqlglot.parse(canonical, read="duckdb")
    assert parsed == expected
    assert parsed[0].sql(dialect="duckdb") == expected[0].sql(dialect="duckdb")

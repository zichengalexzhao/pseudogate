"""Conditions on a keyword search's own table narrow the first query it reads its texts with.

Intent: from the plan for keyword search on cleaned text, the step that pushes same-table filters
into a search's first query (tests/test_search_run.py owns the two queries themselves). When a
search is an AND-ed condition of the WHERE of the SELECT that reads its table, that WHERE's other
AND-ed conditions are copied into the first query when they read only the same table's columns
that are not cleaned text, a token column as the rewritten query sends it, so WHERE customer_id = 7
AND note ILIKE '%refund%' reads only that customer's notes and fits the budget on a large table.
Nothing is copied from under OR, or under a NOT that covers more than the search, and nothing
that reads another table, a subquery or a text column. Counts are the same with and without the
copied conditions, and the database never receives the term.

The demo shop is served on every database and a made-up big_notes table on DuckDB and Postgres,
as on a plain install.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import duckdb
import pytest
from conftest import POSTGRES_DSN, READER_ROLE, table_rows
from test_search_run import MATCHERS, count, shop, watch  # noqa: F401 (shop is a fixture)

from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.gateway import GatewayError

# MySQL and MariaDB quote names with backticks, the others with double quotes.
FIRST = re.compile(
    r'SELECT DISTINCT (?P<q>["`])note(?P=q), MD5\((?P=q)note(?P=q)\) FROM (?P<source>.+) '
    r"WHERE NOT (?P=q)note(?P=q) IS NULL(?P<rest>.*) LIMIT \d+"
)


def first_query(sent: list[tuple[str, tuple]]) -> re.Match:
    [match] = [found for statement, _ in sent if (found := FIRST.fullmatch(statement))]
    return match


def pushed(sent: list[tuple[str, tuple]]) -> str:
    """The conditions the first query holds besides NOT note IS NULL, as it holds them."""
    return first_query(sent)["rest"].removeprefix(" AND ")


def without_pushdown(monkeypatch) -> None:
    # The first query as before this step: every different text of the column.
    monkeypatch.setattr("pseudogate.rewrite._narrowing", lambda search, sources: None)


@dataclass(frozen=True)
class Shape:
    id: str
    sql: str
    answer: list[list[str]]
    pushed: str  # the conditions the first query holds, "" for none
    term: str
    # The answer on MySQL and MariaDB where it differs: their LIKE ignores case under the demo
    # shop's default collation.
    mysql_answer: list[list[str]] | None = None


# Worked out from the five demo notes: 1 (customer 7) "... a late parcel ...", 2 (customer 1),
# 3 (customer 7) "... as last order ...", 4 (customer 3) "Parcel left ...", 5 (customer 5)
# "Refund of order 1004 ...". Customer 7 lives in Milltown, customer 3 in Lakeview.
PUSHED = [
    Shape(
        "equal",
        "SELECT count(*) FROM support_notes WHERE customer_id = 7 AND note ILIKE '%parcel%'",
        [["1"]], "customer_id = 7", "parcel",
    ),
    Shape(
        "not-ilike",
        "SELECT count(*) FROM support_notes WHERE customer_id = 7 AND note NOT ILIKE '%parcel%'",
        [["1"]], "customer_id = 7", "parcel",
    ),
    Shape(
        "not-before-the-search",
        "SELECT count(*) FROM support_notes WHERE NOT note ILIKE '%order%' AND id BETWEEN 2 AND 5",
        [["2"]], "id BETWEEN 2 AND 5", "order",
    ),
    Shape(
        "like-keeps-case",
        "SELECT count(*) FROM support_notes WHERE note LIKE '%Parcel%' AND customer_id IN (3, 7)",
        [["1"]], "customer_id IN (3, 7)", "Parcel", mysql_answer=[["2"]],
    ),
    Shape(
        "nested-and",
        "SELECT id FROM support_notes WHERE (customer_id > 2 AND id <> 4) AND (note ILIKE '%order%') ORDER BY id",
        [["3"], ["5"]], "customer_id > 2 AND id <> 4", "order",
    ),
    Shape(
        "or-inside-a-condition",
        "SELECT count(*) FROM support_notes WHERE (customer_id = 7 OR id = 5) AND NOT (note ILIKE '%parcel%')",
        [["2"]], "(customer_id = 7 OR id = 5)", "parcel",
    ),
    Shape(
        "alias-beside-another-table",
        "SELECT c.city FROM support_notes AS n JOIN customers AS c ON c.id = n.customer_id "
        "WHERE n.customer_id IN (3, 7) AND c.city = 'Milltown' AND n.note ILIKE '%parcel%'",
        [["Milltown"]], "n.customer_id IN (3, 7)", "parcel",
    ),
    Shape(
        "in-a-subquery",
        "SELECT count(*) FROM customers WHERE id IN "
        "(SELECT customer_id FROM support_notes WHERE id > 1 AND note ILIKE '%order%')",
        [["2"]], "id > 1", "order",
    ),
]  # fmt: skip

NOT_PUSHED = [
    Shape(
        "or",
        "SELECT count(*) FROM support_notes WHERE customer_id = 7 OR note ILIKE '%refund%'",
        [["3"]], "", "refund",
    ),
    Shape(
        "search-under-or",
        "SELECT count(*) FROM support_notes WHERE customer_id = 7 AND (note ILIKE '%parcel%' OR note ILIKE '%order%')",
        [["2"]], "", "parcel",
    ),
    Shape(
        "not-over-both",
        "SELECT count(*) FROM support_notes WHERE NOT (customer_id = 7 AND note ILIKE '%parcel%')",
        [["4"]], "", "parcel",
    ),
    Shape(
        "another-table",
        "SELECT count(*) FROM support_notes AS n JOIN customers AS c ON c.id = n.customer_id "
        "WHERE c.city = 'Milltown' AND n.note ILIKE '%parcel%'",
        [["1"]], "", "parcel",
    ),
    Shape(
        "a-subquery",
        "SELECT count(*) FROM support_notes WHERE customer_id IN (SELECT id FROM customers WHERE city = 'Milltown') "
        "AND note ILIKE '%parcel%'",
        [["1"]], "", "parcel",
    ),
    Shape(
        "the-text-column",
        "SELECT count(*) FROM support_notes WHERE note IS NOT NULL AND note ILIKE '%parcel%'",
        [["2"]], "", "parcel",
    ),
    Shape(
        "a-function-answering-anew",
        "SELECT count(*) FROM support_notes WHERE id < random() + 10 AND now() > TIMESTAMP '2000-01-01' "
        "AND id < 10 AND note ILIKE '%parcel%'",
        [["2"]], "id < 10", "parcel",
    ),
]  # fmt: skip


@pytest.mark.parametrize("shape", PUSHED + NOT_PUSHED, ids=lambda shape: shape.id)
def test_counts_are_the_same_with_and_without_pushdown(shop, monkeypatch, shape):
    sent = watch(shop, monkeypatch)
    pushed_reply = table_rows(shop.run_query(shape.sql))
    narrowed, sent[:] = pushed(sent), []
    without_pushdown(monkeypatch)
    plain_reply = table_rows(shop.run_query(shape.sql))
    assert pushed(sent) == ""
    answer = shape.mysql_answer if shop.catalog.dialect == "mysql" and shape.mysql_answer else shape.answer
    assert (narrowed, pushed_reply, plain_reply) == (shape.pushed, answer, answer)


@pytest.mark.parametrize("shape", PUSHED, ids=lambda shape: shape.id)
def test_a_narrowed_search_sends_neither_its_term_nor_a_matcher(shop, monkeypatch, shape):
    sent = watch(shop, monkeypatch)
    shop.run_query(shape.sql)
    assert first_query(sent)["source"].startswith("(SELECT ")  # read as the second query reads the table
    for statement, digests in sent:
        assert not MATCHERS.search(statement), statement
        literals = re.findall(r"'((?:[^']|'')*)'", statement)
        assert not [text for text in literals if shape.term.lower() in text.lower()], statement
        assert not [d for found in digests for d in found if shape.term.lower() in d.lower()]


def test_a_date_postgres_reads_as_today_is_not_pushed(shop_source, shop, monkeypatch):
    if shop_source[0] != "postgres":
        pytest.skip(f"{shop_source[0]} reads no date from 'today'")
    sent = watch(shop, monkeypatch)
    found = count(
        shop,
        "SELECT count(*) FROM support_notes WHERE id < EXTRACT(YEAR FROM CAST('today' AS DATE)) AND customer_id = 7 "
        "AND id < EXTRACT(YEAR FROM CAST('yesterday 23:59' AS TIMESTAMP)) AND note ILIKE '%parcel%'",
    )
    assert (found, pushed(sent)) == (1, "customer_id = 7")


# ---- A large table ------------------------------------------------------------------------------

# big_notes: 120,000 made-up notes, each different, more than the default search_rows of 100,000.
# Note i belongs to customer (i - 1) % 400 + 1, whose email is shopperN@example.com; the customer's
# notes are numbered 0 to 299 in order, and every third one from 0 asks for a refund, so each
# customer has 100 refund notes. Each note also names the customer's email, which cleaning turns
# into a token, so value detection finds personal data in the column.
NOTES = 120_000
CUSTOMERS = 400
BIG_NOTES = {
    "duckdb": (
        "CREATE TABLE big_notes AS SELECT i AS id, (i - 1) % 400 + 1 AS customer_id, "
        "'shopper' || ((i - 1) % 400 + 1) || '@example.com' AS email, "
        "'Ticket ' || i || ': ' || CASE WHEN ((i - 1) // 400) % 3 = 0 THEN 'asked for a refund of the late order.' "
        "ELSE 'asked where the parcel is.' END || ' Reply to shopper' || ((i - 1) % 400 + 1) || '@example.com.' "
        f"AS note FROM range(1, {NOTES + 1}) AS t(i)"
    ),
    "postgres": (
        "CREATE TABLE search_narrow.big_notes AS SELECT i AS id, (i - 1) % 400 + 1 AS customer_id, "
        "'shopper' || ((i - 1) % 400 + 1) || '@example.com' AS email, "
        "'Ticket ' || i || ': ' || CASE WHEN ((i - 1) / 400) % 3 = 0 THEN 'asked for a refund of the late order.' "
        "ELSE 'asked where the parcel is.' END || ' Reply to shopper' || ((i - 1) % 400 + 1) || '@example.com.' "
        f"AS note FROM generate_series(1, {NOTES}) AS t(i)"
    ),
}
TABLE = {"duckdb": "main.big_notes", "postgres": "search_narrow.big_notes"}


@pytest.fixture(params=["duckdb", "postgres"])
def big_notes(request, tmp_path, monkeypatch):
    """The gateway serving big_notes on each database, its email column labelled EMAIL."""
    if request.param == "duckdb":
        path = tmp_path / "big.duckdb"
        with duckdb.connect(str(path)) as con:
            con.execute(BIG_NOTES["duckdb"])
        source = ["--duckdb", str(path)]
    else:
        dsn = request.getfixturevalue("postgres_demo")
        import psycopg
        from psycopg import sql

        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS search_narrow CASCADE")
            conn.execute("CREATE SCHEMA search_narrow")
            conn.execute(BIG_NOTES["postgres"])
            reader = sql.Identifier(READER_ROLE)
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA search_narrow TO {}").format(reader))
            conn.execute(sql.SQL("GRANT SELECT ON search_narrow.big_notes TO {}").format(reader))
        source = ["--postgres", dsn, "--schema", "search_narrow"]
    config = tmp_path / "pseudogate.yaml"
    config.write_text("personal:\n  big_notes.email: EMAIL\n", encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "test-key-for-search-narrow-0123456789")
    args = [*source, "--config", str(config), "--detected-file", str(tmp_path / "detected.yaml")]
    gateway = build_gateway(parse_args(args))
    if gateway.scan:
        gateway.scan.join()
    yield gateway
    _close(gateway)
    if request.param == "postgres":
        import psycopg

        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS search_narrow CASCADE")


def test_a_customer_filter_lifts_the_budget_refusal_on_a_large_table(big_notes, monkeypatch):
    table = TABLE[big_notes.catalog.dialect]
    # A condition that reads no column, such as 1 = 1, chooses no rows and is not copied.
    for sql in (
        "SELECT count(*) FROM big_notes WHERE note ILIKE '%refund%'",
        "SELECT count(*) FROM big_notes WHERE 1 = 1 AND note ILIKE '%refund%'",
    ):
        with pytest.raises(GatewayError) as whole:
            big_notes.run_query(sql)
        # The refusal for a read nothing narrowed; tests/test_search_run.py owns its whole wording.
        assert (whole.value.reason, f"and note in {table} holds more." in str(whole.value)) == ("search-rows", True)
    sent = watch(big_notes, monkeypatch)
    assert count(big_notes, "SELECT count(*) FROM big_notes WHERE customer_id = 7 AND note ILIKE '%refund%'") == 100
    assert pushed(sent) == "customer_id = 7"
    # 350 customers' notes are still more than search_rows.
    with pytest.raises(GatewayError) as wide:
        big_notes.run_query("SELECT count(*) FROM big_notes WHERE customer_id > 50 AND note ILIKE '%refund%'")
    assert (wide.value.reason, str(wide.value)) == (
        "search-rows",
        "A search on note cleans each different text it reads before it matches, at most 100,000, and the rows of "
        f"{table} that the conditions it copied choose hold more: those AND-ed with the search at the top of its "
        f"WHERE that read only columns of {table} other than cleaned text and call no function such as now(). "
        "Narrow those conditions, answer without the search, or ask the person running pseudogate to raise "
        "search_rows.",
    )


def test_a_token_column_condition_compares_tokens_in_the_first_query(big_notes, monkeypatch):
    [[token]] = table_rows(big_notes.run_query("SELECT DISTINCT email FROM big_notes WHERE customer_id = 7"))
    assert token.startswith("EMAIL_")
    sent = watch(big_notes, monkeypatch)
    found = count(big_notes, f"SELECT count(*) FROM big_notes WHERE email = '{token}' AND note ILIKE '%refund%'")
    first = first_query(sent)
    assert (found, first["rest"]) == (100, f" AND email = '{token}'")
    assert "shopper7@example.com" not in first.group()

"""Tables that answer only in groups of enough people, on the made-up demo shop and clinic.

Intent, from the approved plan for a minimum group size, its engine part: a table marked with a
person column answers only in groups holding at least its minimum of distinct people. A smaller
group is left out of the answer, which says in one sentence how many groups were, and the audit
line counts them too. A row read, and each query shape that could return one person's value, is
refused with reason groups-only and what to send instead. The minimum is 50 people when the
owner names none, the size the owner chose in the plan. People are counted, not rows: a NULL
person counts as no one, and a token column can be the person column. Each test runs on DuckDB,
and on Postgres, MySQL and MariaDB when their variables are set.
"""

from __future__ import annotations

import json
import random
from dataclasses import replace

import pytest
import sqlglot
from conftest import (
    CLINIC_SCHEMA, CUSTOMER_COUNT, DETECTED_FILE, MYSQL_READER, POSTGRES_DSN, READER_ROLE, TEST_KEY, open_gateway, table_rows,
)
from test_parts import shop_with_year  # noqa: F401  (a fixture)
from test_search_run import REPLY_LINE as SEARCH_LINE

from pseudogate import groups
from pseudogate import rewrite as rewrite_module
from pseudogate.audit import Entry
from pseudogate.backends import DatabaseError, DuckDBBackend, MySQLBackend, PostgresBackend
from pseudogate.catalog import Catalog
from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG
from pseudogate.gateway import Gateway, GatewayError
from pseudogate.groups import Count, Rule
from pseudogate.refusal import Refused
from pseudogate.rewrite import Rewritten, rewrite
from pseudogate.tokens import TokenKey

WAY_FORWARD = "Send GROUP BY with count, sum or avg instead."
# Customers in each city, typed from src/pseudogate/demo/shop.sql. Brookside has one: customer 29.
CUSTOMERS_BY_CITY = [
    ["Brookside", "1"], ["Fairview", "6"], ["Hillcrest", "4"], ["Lakeview", "6"],
    ["Milltown", "6"], ["Oakdale", "5"], ["Riverton", "8"], ["Springfield", "4"],
]  # fmt: skip
BY_CITY = "SELECT city, count(*) AS customers FROM customers GROUP BY city ORDER BY city"


@pytest.fixture
def shop(shop_source, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def mark(gateway, **rules: Rule) -> None:
    gateway.groups_only = {name(gateway, table): rule for table, rule in rules.items()}


def name(gateway, table: str) -> str:
    return gateway.catalog.find(table).display_name


def header(text: str) -> list[str]:
    line = next(line for line in text.splitlines() if line.startswith("| "))
    return [cell.strip() for cell in line.strip()[2:-2].split(" | ")]


def test_a_group_with_fewer_people_than_the_minimum_is_left_out(shop):
    mark(shop, customers=Rule("id", 2))
    text = shop.run_query(BY_CITY)
    assert header(text) == ["city", "customers"]
    assert table_rows(text) == [row for row in CUSTOMERS_BY_CITY if row[0] != "Brookside"]
    assert text.endswith(
        f"7 rows.\n1 group held fewer than 2 people and was left out: {name(shop, 'customers')} answers only in "
        "groups of at least 2 people."
    )


def test_a_row_read_on_a_marked_table_is_refused(shop):
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query("SELECT * FROM customers WHERE city = 'Brookside'")
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        f"The outermost SELECT reads rows without grouping them. {name(shop, 'customers')} answers only in groups "
        f"of at least 2 people, counted by id. {WAY_FORWARD}"
    )


def test_a_count_of_every_customer_comes_back(shop):
    mark(shop, customers=Rule("id", 11))
    text = shop.run_query("SELECT count(*) AS customers FROM customers")
    assert table_rows(text) == [[str(CUSTOMER_COUNT)]]
    assert "left out" not in text


def test_the_minimum_is_50_people_when_none_is_named(shop):
    mark(shop, customers=Rule("id"))
    text = shop.run_query("SELECT count(*) AS customers FROM customers")
    assert table_rows(text) == []
    assert text.endswith(
        f"0 rows.\n1 group held fewer than 50 people and was left out: {name(shop, 'customers')} answers only in "
        "groups of at least 50 people."
    )


def test_people_are_counted_not_order_rows(shop):
    # Typed from shop.sql: Springfield has 17 orders from 4 customers, Hillcrest 13 from 4,
    # Oakdale 10 from 5 and Brookside 5 from 1, so each holds 6 order rows or more but fewer
    # than 6 people.
    mark(shop, orders=Rule("customer_id", 6), customers=Rule("id", 6))
    text = shop.run_query(
        "SELECT c.city, count(*) AS orders FROM orders o JOIN customers c ON c.id = o.customer_id "
        "GROUP BY c.city ORDER BY orders DESC, c.city"
    )
    assert table_rows(text) == [["Milltown", "35"], ["Riverton", "24"], ["Lakeview", "23"], ["Fairview", "19"]]
    assert text.endswith(
        f"4 groups held fewer than 6 people each and were left out: {name(shop, 'orders')} and "
        f"{name(shop, 'customers')} answer only in groups of at least 6 people."
    )


def test_tables_with_different_minimums_each_name_their_own(shop):
    # Both tables count the same customers per city here, so a group is kept only with 6 or more.
    mark(shop, orders=Rule("customer_id", 6), customers=Rule("id", 2))
    text = shop.run_query(
        "SELECT c.city, count(*) AS orders FROM orders o JOIN customers c ON c.id = o.customer_id "
        "GROUP BY c.city ORDER BY orders DESC, c.city"
    )
    assert table_rows(text) == [["Milltown", "35"], ["Riverton", "24"], ["Lakeview", "23"], ["Fairview", "19"]]
    assert text.endswith(
        f"4 groups were left out for holding fewer people than a table's minimum: {name(shop, 'orders')} answers "
        f"only in groups of at least 6 people; {name(shop, 'customers')} answers only in groups of at least 2 people."
    )


def test_a_group_by_an_output_name_is_counted_like_its_column(shop):
    mark(shop, customers=Rule("id", 2))
    text = shop.run_query("SELECT city AS place, count(*) AS customers FROM customers GROUP BY place ORDER BY place")
    assert table_rows(text) == [row for row in CUSTOMERS_BY_CITY if row[0] != "Brookside"]


def test_a_null_person_counts_as_no_one_and_a_token_column_counts_people(shop):
    # phone comes back as a PHONE token. Customer 40, in Fairview, gave none, so Fairview's six
    # customers are five people by phone.
    mark(shop, customers=Rule("phone", 6))
    text = shop.run_query(BY_CITY)
    assert table_rows(text) == [["Lakeview", "6"], ["Milltown", "6"], ["Riverton", "8"]]
    assert "5 groups held fewer than 6 people each and were left out" in text


def test_the_allowed_aggregates_give_the_database_answer_for_each_group_kept(shop):
    sql = (
        "SELECT city, count(*) AS n, count(DISTINCT email) AS emails, sum(id) AS ids, avg(id) AS mean_id, "
        "stddev(id) AS spread, variance(id) AS var FROM customers GROUP BY city ORDER BY city"
    )
    unmarked = table_rows(shop.run_query(sql))
    mark(shop, customers=Rule("id", 6))
    kept = {"Fairview", "Lakeview", "Milltown", "Riverton"}  # the cities with 6 customers or more
    actual = table_rows(shop.run_query(sql))
    expected = [row for row in unmarked if row[0] in kept]
    assert [row[:5] for row in actual] == [row[:5] for row in expected]
    # The engine can accumulate variance in a different row order after the page selects its groups.
    assert [float(value) for row in actual for value in row[5:]] == pytest.approx(
        [float(value) for row in expected for value in row[5:]], rel=1e-12,
    )


def test_the_counts_are_removed_and_the_cut_flag_kept(shop):
    # The first 3 cities by name are Brookside, Fairview and Hillcrest, and more follow.
    mark(shop, customers=Rule("id", 2))
    shop.max_rows = 3
    text = shop.run_query(BY_CITY)
    assert table_rows(text) == [["Fairview", "6"], ["Hillcrest", "4"]]
    assert "Showing 2 of the first 3 rows; more rows were cut." in text
    result = shop.query(BY_CITY, "query")  # as serve-pg reads rows
    assert result.columns == ["city", "customers"]
    assert len(result.types) == 2
    assert result.truncated
    assert result.hidden_groups == 1


def test_a_result_whose_counts_cannot_be_found_is_withheld(shop, monkeypatch):
    # A database that renamed the count column would leave the gateway unable to tell which
    # groups are too small, so nothing of the result is shown.
    execute = shop.backend.execute

    def renamed(query, key, max_rows):
        result = execute(query, key, max_rows)
        return replace(result, columns=[*result.columns[:-1], "renamed"])

    monkeypatch.setattr(shop.backend, "execute", renamed)
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as withheld:
        shop.run_query(BY_CITY)
    assert str(withheld.value) == (
        "The result was withheld because pseudogate could not find the people counts it adds to a query on a "
        "table that answers only in groups. Ask the person running pseudogate to check it."
    )
    # As for every other withheld result, an editor is told to restore the protection.
    assert withheld.value.editor_code == "protection_unavailable"


def test_the_audit_line_counts_the_groups_left_out(shop_source, monkeypatch, tmp_path):
    log = tmp_path / "audit.jsonl"
    gateway = open_gateway(*shop_source, "--audit-log", str(log), monkeypatch=monkeypatch)
    try:
        mark(gateway, customers=Rule("id", 2))
        gateway.run_query(BY_CITY)
        gateway.run_query("SELECT count(*) FROM customers")
        with pytest.raises(GatewayError):
            gateway.run_query("SELECT * FROM customers WHERE city = 'Brookside'")
    finally:
        gateway.audit.close()
        gateway.backend.close()
    grouped, total, refused = (json.loads(line) for line in log.read_text(encoding="utf-8").splitlines())
    assert (grouped["outcome"], grouped["rows"], grouped["hidden_groups"]) == ("ok", 7, 1)
    # The engine reads id even when the query names no column. Its synthetic output is not a catalog column.
    assert [(c["table"], c["column"]) for c in total["columns"]] == [(name(gateway, "customers"), "id")]
    assert (refused["outcome"], refused["reason"]) == ("refused", "groups-only")


@pytest.mark.parametrize(
    ("marked", "sql", "rows", "ending"),
    [
        pytest.param(
            ("support_notes", "customer_id"),
            "SELECT count(*) AS notes FROM support_notes WHERE note ILIKE '%refund%'",
            [],
            "0 rows.\n1 group held fewer than 2 people and was left out",
            id="count-of-matching-notes",
        ),
        pytest.param(
            ("customers", "id"),
            "SELECT c.city, count(*) AS notes FROM customers c JOIN support_notes s ON s.customer_id = c.id "
            "WHERE NOT s.note ILIKE '%refund%' GROUP BY c.city ORDER BY notes DESC, c.city",
            [["Lakeview", "2"]],
            "1 row.\n1 group held fewer than 2 people and was left out",
            id="cities-of-notes-not-matching",
        ),
    ],
)
def test_a_keyword_search_on_a_marked_table_leaves_out_small_groups(gateway, marked, sql, rows, ending):
    # A keyword search answers from a second query, built after the rewrite added the people counts.
    # Typed from src/pseudogate/demo/shop.sql: the one note matching refund is customer 5's. The
    # four others are customer 1's and customer 3's in Lakeview and two of customer 7's in Milltown.
    table, person = marked
    mark(gateway, **{table: Rule(person, 2)})
    text = gateway.run_query(sql)
    assert table_rows(text) == rows
    assert text.endswith(
        f"{ending}: {name(gateway, table)} answers only in groups of at least 2 people.\n{SEARCH_LINE}"
    )


def test_a_search_on_a_marked_table_reads_every_text_whatever_the_where_holds(shop, monkeypatch):
    # Typed from the demo shop: support_notes holds 5 distinct notes, 2 of them customer 7's.
    # Only the one about a late parcel matches. The same cap must observe different read scopes.
    sql = "SELECT count(*) AS notes FROM support_notes WHERE customer_id = 7 AND note ILIKE '%parcel%'"
    monkeypatch.setattr(shop, "search_rows", 2)
    assert table_rows(shop.run_query(sql)) == [["1"]]
    mark(shop, support_notes=Rule("customer_id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query(sql)
    assert refused.value.reason == "search-rows"
    assert str(refused.value) == (
        f"A search on note cleans each different text it reads before it matches, at most 2, and note in "
        f"{name(shop, 'support_notes')} holds more. On a table that answers only in groups, a search reads every "
        "text in its column, whatever its WHERE holds. Answer without the search, or ask the person running "
        "pseudogate to raise search_rows."
    )


def test_a_search_stopped_on_a_marked_table_does_not_say_how_many_texts_the_table_holds(gateway, monkeypatch):
    # A keyword search reads every different text of its column, with no filter, before it matches.
    # Unmarked, the stopped search says it had cleaned 0 of the demo shop's 5 notes
    # (tests/test_search_run.py): a count of the whole table, which can hold fewer people than its minimum.
    mark(gateway, support_notes=Rule("customer_id", 2))
    monkeypatch.setattr(gateway.backend, "timeout", 0.0)
    with pytest.raises(GatewayError) as stopped:
        gateway.run_query("SELECT count(*) FROM support_notes WHERE note ILIKE '%refund%'")
    assert str(stopped.value) == (
        "The search on note was stopped after 0 s: it had not finished cleaning the different texts in note, and a "
        "search cleans them all before it matches. Answer without the search, or ask the person running pseudogate "
        "to raise query_timeout."
    )


def test_groups_are_left_out_before_phi_mode_swaps_in_stand_ins(clinic_source, monkeypatch):
    # Typed from src/pseudogate/demo/clinic.sql: provider PR-01 and provider PR-02 each have 3 of
    # the 8 patients, PR-03 has 1 and 1 has none. PHI mode serves primary_provider_id as stand-ins.
    backend, source = clinic_source
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
    args = [f"--{backend}", source, "--config", str(CLINIC_CONFIG), "--detected-file", str(DETECTED_FILE[0])]
    gateway = build_gateway(parse_args(args + (["--schema", CLINIC_SCHEMA] if backend == "postgres" else [])))
    swapped = []
    swap_rows = gateway.phi.fakes.swap_rows

    def watched(columns, rows):
        swapped.append((list(columns), list(rows)))
        return swap_rows(columns, rows)

    monkeypatch.setattr(gateway.phi.fakes, "swap_rows", watched)
    try:
        if gateway.scan:
            gateway.scan.join()
        mark(gateway, patients=Rule("id", 2))
        text = gateway.run_query(
            "SELECT primary_provider_id AS provider, count(*) AS patients FROM patients GROUP BY primary_provider_id"
        )
        columns = gateway.catalog.find("patients").columns
        kind = next(column.kind for column in columns if column.name == "primary_provider_id")
        providers = [gateway.phi.fakes.for_token(gateway.key.token(kind, value)) for value in ("PR-01", "PR-02")]
    finally:
        gateway.backend.close()
    # The swap draws a stand-in for each token it is handed: it saw only the kept groups, with no count.
    assert [(columns, len(rows)) for columns, rows in swapped] == [(["provider", "patients"], 2)]
    assert sorted(table_rows(text)) == sorted([provider, "3"] for provider in providers)
    assert "2 groups held fewer than 2 people each and were left out" in text


@pytest.fixture(scope="module")
def shop_catalog(demo_duckdb, tmp_path_factory) -> Catalog:
    """The demo shop's catalog as pseudogate reads it from DuckDB."""
    with pytest.MonkeyPatch.context() as patch:
        DETECTED_FILE[:] = [tmp_path_factory.mktemp("groups") / "pseudogate.detected.yaml"]
        gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=patch)
    gateway.backend.close()
    return gateway.catalog


MARKED = {"main.customers": Rule("id", 11)}


def test_a_column_left_out_of_group_by_is_refused(shop):
    # MariaDB would answer full_name with one customer's name in each city.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query("SELECT city, full_name, count(*) FROM customers GROUP BY city")
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        "full_name is read outside an aggregate and is not in GROUP BY, so it could return one row's value. "
        f"{name(shop, 'customers')} answers only in groups of at least 2 people, counted by id. {WAY_FORWARD}"
    )


def test_a_column_list_on_a_marked_tables_alias_is_refused(shop):
    # o(customer_id, b) gives the order id the person column's name, so the people count would
    # count orders and each customer with enough of them would come back as a group of their own.
    mark(shop, orders=Rule("customer_id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query("SELECT o.b, count(*), sum(o.total) FROM orders AS o(customer_id, b) GROUP BY o.b")
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        "Column alias lists such as o(customer_id, b) are not run on a table that answers only in groups; name each "
        f"column with AS. {name(shop, 'orders')} answers only in groups of at least 2 people, counted by "
        f"customer_id. {WAY_FORWARD}"
    )


@pytest.mark.parametrize(
    ("sql", "problem"),
    [
        pytest.param(
            "SELECT signed_up_on AS city, count(*) FROM customers GROUP BY city",
            "signed_up_on is read outside an aggregate and is not in GROUP BY",
            id="output-name-of-a-table-column",
        ),
        pytest.param(
            "SELECT city AS signed_up_on, count(*) FROM customers GROUP BY city "
            "HAVING signed_up_on > DATE '2024-01-01'",
            "signed_up_on is read outside an aggregate and is not in GROUP BY",
            id="having-name-of-a-table-column",
        ),
        pytest.param(
            "SELECT *, count(*) FROM (SELECT 1 AS k) AS one JOIN customers ON TRUE GROUP BY 1",
            "* is read outside an aggregate and is not in GROUP BY",
            id="ordinal-of-a-star",
        ),
        pytest.param(
            "SELECT city, (SELECT sum(c.id + z.n) FROM (SELECT 0 AS n) AS z), count(*) FROM customers AS c "
            "GROUP BY city",
            "c.id is read inside a subquery of the select list, HAVING or ORDER BY",
            id="aggregate-in-a-subquery",
        ),
        pytest.param(
            "SELECT city AS id, count(*) FROM customers GROUP BY city ORDER BY id + 0",
            "id is read outside an aggregate and is not in GROUP BY",
            id="output-name-inside-a-sort-expression",
        ),
    ],
)
def test_a_column_mariadb_reads_from_one_row_of_a_group_is_refused(shop, sql, problem):
    # MariaDB answered each of these with one customer's values in groups of enough people: the
    # signup date the city's first row holds, a whole customer row, a customer id for each city,
    # and the cities sorted by one customer's id each.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query(sql)
    assert refused.value.reason == "groups-only"
    assert str(refused.value).startswith(problem)


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "SELECT signed_up_on AS city, city AS place, count(*) FROM customers GROUP BY city, signed_up_on",
            id="bare",
        ),
        pytest.param(
            "SELECT signed_up_on AS city, (city) AS place, count(*) FROM customers GROUP BY (city), signed_up_on",
            id="in-parentheses",
        ),
    ],
)
def test_a_group_by_name_mysql_reads_as_another_columns_output_is_refused(shop, sql):
    # MySQL without ONLY_FULL_GROUP_BY grouped each of these by signed_up_on alone and answered one
    # customer's city for each signup date two customers in different cities share.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query(sql)
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        "city in GROUP BY names both a column and the output of another expression, which databases read "
        "differently, so a column could return one row's value. Qualify the column with its table or give the "
        f"output another name. {name(shop, 'customers')} answers only in groups of at least 2 people, counted by "
        f"id. {WAY_FORWARD}"
    )


@pytest.mark.parametrize(
    ("sql", "place", "column"),
    [
        pytest.param(
            "SELECT s.signed_up_on AS signed_up_on, c.signed_up_on AS place, count(*) "
            "FROM customers c JOIN newsletter_signups s ON TRUE GROUP BY signed_up_on",
            "GROUP BY",
            "signed_up_on",
            id="two-tables",
        ),
        pytest.param(
            "SELECT s.signed_up_on, c.signed_up_on AS place, count(*) "
            "FROM customers c LEFT JOIN newsletter_signups s USING (signed_up_on) GROUP BY signed_up_on",
            "GROUP BY",
            "signed_up_on",
            id="left-join-using",
        ),
        pytest.param(
            "SELECT s.signed_up_on AS signed_up_on, c.signed_up_on AS place, count(*) "
            "FROM customers c JOIN (SELECT signed_up_on FROM newsletter_signups) s ON TRUE GROUP BY signed_up_on",
            "GROUP BY",
            "signed_up_on",
            id="subquery",
        ),
        pytest.param(
            "SELECT s.signed_up_on AS signed_up_on, c.signed_up_on AS place, count(*) FROM customers c "
            "JOIN orders o JOIN newsletter_signups s ON TRUE ON o.customer_id = c.id GROUP BY signed_up_on",
            "GROUP BY",
            "signed_up_on",
            id="nested-join",
        ),
        pytest.param(
            "SELECT signed_up_on, count(*) FROM customers c LEFT JOIN newsletter_signups s USING (signed_up_on) "
            "GROUP BY s.signed_up_on",
            "the select list",
            "signed_up_on",
            id="using-name-beside-a-qualified-group-by",
        ),
        pytest.param(
            "SELECT signed_up_on, count(*) FROM customers c NATURAL LEFT JOIN newsletter_signups s "
            "GROUP BY s.signed_up_on",
            "the select list",
            "signed_up_on",
            id="natural-join-name-beside-a-qualified-group-by",
        ),
        pytest.param(
            "SELECT (SELECT signed_up_on FROM (SELECT 0 AS n) AS z) AS d, count(*) FROM customers c "
            "LEFT JOIN newsletter_signups s USING (signed_up_on) GROUP BY s.signed_up_on",
            "the select list",
            "signed_up_on",
            id="using-name-inside-a-subquery",
        ),
        pytest.param(
            "SELECT (SELECT signed_up_on) AS d, count(*) FROM customers c NATURAL LEFT JOIN newsletter_signups s "
            "GROUP BY s.signed_up_on",
            "the select list",
            "signed_up_on",
            id="natural-join-name-inside-a-subquery",
        ),
        pytest.param(
            "SELECT c.city, s.signed_up_on AS d, count(*) FROM customers c LEFT JOIN newsletter_signups s "
            "USING (signed_up_on) GROUP BY c.city, s.signed_up_on ORDER BY (SELECT signed_up_on)",
            "ORDER BY",
            "signed_up_on",
            id="using-name-inside-an-order-by-subquery",
        ),
        pytest.param(
            "SELECT c.city, s.signed_up_on AS \u017figned_up_on, count(*) FROM customers c LEFT JOIN "
            "newsletter_signups s USING (signed_up_on) GROUP BY c.city, s.signed_up_on ORDER BY signed_up_on",
            "ORDER BY",
            "signed_up_on",
            id="sort-key-beside-an-output-spelled-with-the-long-s",
        ),
        pytest.param(
            "SELECT s.customer_id AS customer_id, o.customer_id AS place, count(*) FROM customers c "
            "JOIN (orders o JOIN support_notes s ON TRUE) ON o.customer_id = c.id GROUP BY customer_id",
            "GROUP BY",
            "customer_id",
            id="parenthesized-join",
        ),
        pytest.param(
            "SELECT customer_id, count(*) FROM customers c "
            "JOIN (orders o LEFT JOIN support_notes s USING (customer_id)) ON o.customer_id = c.id "
            "GROUP BY s.customer_id",
            "the select list",
            "customer_id",
            id="using-name-inside-a-parenthesized-join",
        ),
    ],
)
def test_a_column_name_more_than_one_relation_can_hold_is_refused(shop, sql, place, column):
    # MySQL without ONLY_FULL_GROUP_BY and MariaDB answered the first eight with one customer's
    # signup date per group, in groups of 38 to 146 rows: the first four grouped by the newsletter's
    # dates, read as the output signed_up_on, and the next four read signed_up_on as the customers'
    # column under the LEFT JOIN, inside a subquery or not. Both sorted the ninth by one customer's
    # date per group, and read a bare sort key spelled with plain letters as the column, not as an
    # output spelled with the long s, as in the tenth. Both answered the last two, where the two
    # tables sit inside a parenthesized join, with one customer's id per group of 122 to 292 rows.
    # DuckDB and Postgres refused each one.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query(sql)
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        f"{column} in {place} could be a column of more than one table or subquery in the FROM, which "
        "databases read differently, so a column could return one row's value. Qualify the column with its table "
        f"wherever the query names it. {name(shop, 'customers')} answers only in groups of at least 2 people, "
        f"counted by id. {WAY_FORWARD}"
    )


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "SELECT c.signed_up_on AS joined, count(*) FROM customers c JOIN newsletter_signups C ON TRUE "
            "GROUP BY C.signed_up_on",
            id="two-tables",
        ),
        pytest.param(
            "SELECT c.city, count(*) FROM customers c JOIN (SELECT 1 AS city) C ON TRUE GROUP BY C.city",
            id="table-and-subquery",
        ),
        pytest.param(
            "SELECT c.signed_up_on AS joined, count(*) FROM customers c "
            "JOIN (orders o JOIN newsletter_signups C ON TRUE) ON o.customer_id = c.id GROUP BY C.signed_up_on",
            id="table-inside-a-parenthesized-join",
        ),
        pytest.param(
            "SELECT c.city, count(*) FROM customers c "
            "JOIN (orders o JOIN (SELECT 1 AS city) C ON TRUE) ON o.customer_id = c.id GROUP BY C.city",
            id="subquery-inside-a-parenthesized-join",
        ),
        pytest.param(
            "SELECT c.city, count(*) FROM customers c "
            "JOIN ((orders o JOIN (SELECT 1 AS city) C ON TRUE)) ON o.customer_id = c.id GROUP BY C.city",
            id="subquery-inside-double-parentheses",
        ),
        pytest.param(
            "SELECT (SELECT c.city FROM (SELECT 1 AS city) C) AS place, count(*) FROM customers c "
            "GROUP BY (SELECT C.city FROM (SELECT 1 AS city) C)",
            id="subqueries-in-the-select-list-and-group-by",
        ),
        pytest.param(
            "SELECT (SELECT C.city FROM (SELECT 1 AS city) C) AS g, (SELECT c.city FROM (SELECT 1 AS city) C) "
            "AS place, count(*) FROM customers c GROUP BY 1",
            id="group-by-the-ordinal-of-a-subquery",
        ),
    ],
)
def test_table_names_that_differ_only_in_case_are_refused(shop, sql):
    # MySQL without ONLY_FULL_GROUP_BY and MariaDB, which keep the names c and C apart on Unix,
    # answered the first with one customer's signup date beside each newsletter date and the second
    # with one customer's city, each in groups holding every customer they read, and answered so
    # with C inside a parenthesized join too. DuckDB and Postgres refused those as naming one table
    # twice. In the last two MySQL and MariaDB read c.city in the select list as the customers'
    # column and grouped by C.city, the constant 1, so the twelve customers from id 29 answered one
    # city; DuckDB and Postgres read both as the constant.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query(sql)
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        "The query names two tables or subqueries c and C, which differ only in case. MySQL and MariaDB can read "
        "them as two tables where pseudogate reads one, so a column could return one row's value. Give each table "
        f"or subquery a name that differs in more than case. {name(shop, 'customers')} answers only in groups of at "
        f"least 2 people, counted by id. {WAY_FORWARD}"
    )


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "SELECT (SELECT c.city FROM (SELECT 1 AS city) z) AS place, count(*) FROM customers c WHERE c.id >= 29 "
            "GROUP BY (SELECT city FROM (SELECT 1 AS city) z)",
            id="written-in-group-by",
        ),
        pytest.param(
            "SELECT (SELECT city FROM (SELECT 1 AS city) z) AS g, (SELECT c.city FROM (SELECT 1 AS city) z) AS place, "
            "count(*) FROM customers c WHERE c.id >= 29 GROUP BY 1",
            id="ordinal",
        ),
        pytest.param(
            "SELECT (SELECT city FROM (SELECT 1 AS city) z) AS g, (SELECT c.city FROM (SELECT 1 AS city) z) AS place, "
            "count(*) FROM customers c WHERE c.id >= 29 GROUP BY g",
            id="output-name",
        ),
        pytest.param(
            "SELECT coalesce((SELECT c.city FROM (SELECT 'x' AS city) z), 'y') AS place, count(*) FROM customers c "
            "WHERE c.id >= 29 GROUP BY coalesce((SELECT city FROM (SELECT 'x' AS city) z), 'y')",
            id="inside-coalesce",
        ),
        pytest.param(
            "SELECT (SELECT customer_id FROM orders o LEFT JOIN support_notes s USING (customer_id) "
            "WHERE o.customer_id = c.id LIMIT 1) AS place, count(*) FROM customers c GROUP BY (SELECT s.customer_id "
            "FROM orders o LEFT JOIN support_notes s USING (customer_id) WHERE o.customer_id = c.id LIMIT 1)",
            id="using-name",
        ),
        pytest.param(
            "SELECT (SELECT city FROM (SELECT 1 AS city) z) AS g, count(*) FROM customers c GROUP BY ALL "
            "ORDER BY (SELECT c.city FROM (SELECT 1 AS city) z)",
            id="group-by-all",
        ),
    ],
)
def test_a_subquery_group_by_reaches_is_refused(shop, sql):
    # A name inside a subquery can read the subquery's own FROM where the same name outside it reads
    # the customers. MySQL without ONLY_FULL_GROUP_BY and MariaDB answered the first four with
    # customer 29's city, Brookside, for the twelve customers from id 29, grouped by the constant
    # the bare city reads, and the fifth with one customer's id for a group of 36 customers. DuckDB
    # and Postgres refused each ungrouped outer column themselves.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop.run_query(sql)
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        "GROUP BY groups by a subquery, written there or through an ordinal, an output name or GROUP BY ALL, which "
        "is not run on a table that answers only in groups: a name inside a subquery can read another table than "
        "the same name outside it, so a column could return one row's value. Group by columns, and join the table "
        f"the subquery reads. {name(shop, 'customers')} answers only in groups of at least 2 people, counted by id. "
        f"{WAY_FORWARD}"
    )


# Customers in each birth year holding at least 2, typed from src/pseudogate/demo/shop.sql; each of
# the other 20 years holds one customer.
BIRTH_YEARS_OF_TWO_OR_MORE = [
    ["1961", "3"], ["1983", "3"], ["1950", "2"], ["1953", "2"], ["1954", "2"],
    ["1956", "2"], ["1965", "2"], ["1974", "2"], ["1984", "2"],
]  # fmt: skip


def test_a_year_part_groups_a_marked_table_like_a_column(shop_with_year):
    mark(shop_with_year, customers=Rule("id", 2))
    text = shop_with_year.run_query(
        "SELECT birth_date_year, count(*) AS n FROM customers GROUP BY birth_date_year ORDER BY n DESC, birth_date_year"
    )
    assert table_rows(text) == BIRTH_YEARS_OF_TWO_OR_MORE
    assert text.endswith(
        f"9 rows.\n20 groups held fewer than 2 people each and were left out: {name(shop_with_year, 'customers')} "
        "answers only in groups of at least 2 people."
    )


@pytest.mark.parametrize(
    ("sql", "problem"),
    [
        pytest.param(
            "SELECT city AS birth_date_year, count(*) FROM customers GROUP BY birth_date_year",
            "city is read outside an aggregate and is not in GROUP BY, so it could return one row's value.",
            id="output-named-like-the-part",
        ),
        pytest.param(
            "SELECT signed_up_on AS birth_date_year, birth_date_year AS place, count(*) FROM customers "
            "GROUP BY birth_date_year, signed_up_on",
            "birth_date_year in GROUP BY names both a column and the output of another expression, which databases "
            "read differently, so a column could return one row's value. Qualify the column with its table or give "
            "the output another name.",
            id="part-and-output-of-one-name",
        ),
        pytest.param(
            "SELECT c.birth_date_year AS birth_date_year, d.birth_date_year AS place, count(*) "
            "FROM customers c JOIN customers d ON d.id = c.id + 1 GROUP BY birth_date_year",
            "birth_date_year in GROUP BY could be a column of more than one table or subquery in the FROM, which "
            "databases read differently, so a column could return one row's value. Qualify the column with its table "
            "wherever the query names it.",
            id="part-two-tables-hold",
        ),
    ],
)
def test_a_part_name_read_two_ways_is_refused(shop_with_year, sql, problem):
    # A part such as birth_date_year is a column of the subquery the rewrite reads in the table's
    # place, though the table lists no column of that name. Unchecked, MariaDB grouped the first by
    # the year and answered one customer's city in each year; MySQL without ONLY_FULL_GROUP_BY grouped
    # the second by signed_up_on alone and answered one customer's year in each group; both grouped
    # the third by c's year and answered one of d's years in each. DuckDB and Postgres rejected the
    # first and third themselves and grouped the second by both columns.
    mark(shop_with_year, customers=Rule("id", 2))
    with pytest.raises(GatewayError) as refused:
        shop_with_year.run_query(sql)
    assert refused.value.reason == "groups-only"
    assert str(refused.value) == (
        f"{problem} {name(shop_with_year, 'customers')} answers only in groups of at least 2 people, counted by id. "
        f"{WAY_FORWARD}"
    )


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELECT city FROM customers", id="no-grouping"),
        pytest.param("SELECT city, count(*) OVER () FROM customers GROUP BY city", id="window"),
        pytest.param("SELECT city, count(*) FROM customers GROUP BY ROLLUP (city)", id="rollup"),
        pytest.param("SELECT city, count(*) FROM customers GROUP BY CUBE (city)", id="cube"),
        pytest.param("SELECT city, count(*) FROM customers GROUP BY GROUPING SETS ((city), ())", id="grouping-sets"),
        pytest.param("SELECT count(*) FROM customers UNION ALL SELECT count(*) FROM customers", id="union"),
        pytest.param("WITH c AS (SELECT * FROM customers) SELECT count(*) FROM c", id="cte"),
        pytest.param("SELECT count(*) FROM (SELECT * FROM customers) AS c", id="derived-table"),
        pytest.param(
            "SELECT count(*) FROM orders WHERE customer_id IN (SELECT id FROM customers WHERE city = 'Brookside')",
            id="where-subquery",
        ),
        pytest.param("SELECT (SELECT count(*) FROM customers) AS customers", id="scalar-subquery"),
        pytest.param(
            "SELECT count(*) FROM orders o, LATERAL (SELECT c.city FROM customers c WHERE c.id = o.customer_id) AS x",
            id="lateral",
        ),
        pytest.param("SELECT city, count(*) FROM customers GROUP BY city ORDER BY full_name", id="ungrouped-order-by"),
        pytest.param("SELECT city, count(*) FROM customers GROUP BY city HAVING full_name > ''", id="ungrouped-having"),
        pytest.param("SELECT * FROM customers GROUP BY id", id="star-grouped-by-key"),
        pytest.param(
            "SELECT a.city AS city, b.city AS place, count(*) FROM customers a JOIN customers b ON TRUE GROUP BY city",
            id="group-by-name-of-a-self-join",
        ),
        pytest.param(
            "SELECT year(c.signed_up_on), count(*) FROM customers c JOIN newsletter_signups s ON TRUE "
            "GROUP BY year(signed_up_on)",
            id="name-two-tables-hold-inside-a-group-by-expression",
        ),
        pytest.param(
            "SELECT s.signed_up_on AS d, count(*) FROM customers c LEFT JOIN newsletter_signups s USING (signed_up_on) "
            "GROUP BY s.signed_up_on HAVING signed_up_on > DATE '2024-01-01'",
            id="using-name-in-having",
        ),
        pytest.param(
            "SELECT s.signed_up_on AS d, count(*) FROM customers c LEFT JOIN newsletter_signups s USING (signed_up_on) "
            "GROUP BY s.signed_up_on ORDER BY year(signed_up_on)",
            id="using-name-in-a-sort-expression",
        ),
        pytest.param(
            "SELECT s.signed_up_on AS d, count(*) FROM customers c LEFT JOIN newsletter_signups s USING (signed_up_on) "
            "GROUP BY s.signed_up_on HAVING (SELECT signed_up_on) > DATE '2024-01-01'",
            id="using-name-inside-a-having-subquery",
        ),
        *(
            pytest.param(f"SELECT city, {aggregate} FROM customers GROUP BY city", id=aggregate.split("(")[0])
            for aggregate in (
                "min(signed_up_on)", "max(signed_up_on)", "any_value(signed_up_on)", "arbitrary(signed_up_on)",
                "arg_max(id, signed_up_on)", "first(signed_up_on)", "list(signed_up_on)", "array_agg(signed_up_on)",
                "string_agg(city, ',')", "mode(signed_up_on)", "median(id)", "quantile_cont(id, 0.5)",
                "percentile_disc(0.5) WITHIN GROUP (ORDER BY id)",
            )
        ),  # fmt: skip
    ],
)
def test_each_shape_that_could_return_one_row_is_refused(shop_catalog, sql):
    with pytest.raises(Refused) as refused:
        rewrite(sql, shop_catalog, max_rows=100, groups_only=MARKED)
    assert refused.value.reason == "groups-only"
    assert refused.value.message.endswith(
        f"main.customers answers only in groups of at least 11 people, counted by id. {WAY_FORWARD}"
    )


@pytest.mark.parametrize(
    ("sql", "problem"),
    [
        pytest.param(
            "SELECT DISTINCT city, count(*) FROM customers GROUP BY city",
            "SELECT DISTINCT is not run on a table that answers only in groups; GROUP BY gives one row per group.",
            id="distinct",
        ),
        pytest.param(
            "SELECT * FROM customers PIVOT (count(*) FOR city IN ('Fairview', 'Lakeview'))",
            "PIVOT and UNPIVOT are not run on a table that answers only in groups.",
            id="pivot",
        ),
    ],
)
def test_a_shape_that_reads_rows_another_way_is_refused_for_what_it_is(shop_catalog, sql, problem):
    with pytest.raises(Refused) as refused:
        rewrite(sql, shop_catalog, max_rows=100, groups_only=MARKED)
    assert refused.value.reason == "groups-only"
    assert refused.value.message.startswith(problem)


def test_a_function_the_owner_allowed_is_refused_on_a_marked_table(shop_catalog):
    # pseudogate cannot tell whether an owner-added function is an aggregate that returns one row.
    with pytest.raises(Refused) as refused:
        rewrite("SELECT city, my_agg(id) FROM customers GROUP BY city", shop_catalog, max_rows=100,
                allow_functions=frozenset({"my_agg"}), groups_only=MARKED)  # fmt: skip
    assert refused.value.reason == "groups-only"
    assert refused.value.message.startswith(
        "my_agg() is not run on a table that answers only in groups: pseudogate cannot tell whether it returns "
        "one row's value."
    )


def test_a_person_column_pseudogate_does_not_serve_stops_every_query_on_the_table(shop_catalog):
    with pytest.raises(Refused) as refused:
        rewrite("SELECT count(*) FROM customers", shop_catalog, max_rows=100,
                groups_only={"main.customers": Rule("loyalty_id", 11)})  # fmt: skip
    assert refused.value.reason == "groups-only"
    assert refused.value.message == (
        "main.customers answers only in groups of people counted by loyalty_id, a column pseudogate does not "
        "serve, so no query on it runs. Ask the person running pseudogate to name a column it serves."
    )


@pytest.mark.parametrize(
    ("column", "output"),
    [
        pytest.param("catégorie", "CATÉGORIE", id="accented-letter-in-both"),
        pytest.param("\u212aind", "kind", id="kelvin-sign-in-the-column"),
        pytest.param("kind", "\u212aind", id="kelvin-sign-in-the-output-name"),
    ],
)
def test_an_output_name_mysql_matches_to_a_column_beyond_ascii_is_not_taken_for_one(shop_catalog, column, output):
    # MariaDB 10.6 and MySQL 8.4 grouped each of these output names by the column of the other
    # spelling, so full_name would be one customer's name in each group.
    def renamed(table):
        columns = [replace(c, name=column) if c.name == "city" else c for c in table.columns]
        return replace(table, schema="shop", columns=columns)

    catalog = Catalog("mysql", [renamed(table) for table in shop_catalog.tables], ["shop"])
    with pytest.raises(Refused) as refused:
        rewrite(f"SELECT full_name AS `{output}`, count(*) FROM customers GROUP BY `{output}`", catalog,
                max_rows=100, groups_only={"shop.customers": Rule("id", 11)})  # fmt: skip
    assert refused.value.reason == "groups-only"
    assert refused.value.message.startswith("full_name is read outside an aggregate and is not in GROUP BY")


@pytest.mark.parametrize(
    ("column", "output", "grouped"),
    [
        pytest.param("catégorie", "CATÉGORIE", "catégorie", id="accented-letter-in-both"),
        pytest.param("kind", "kind", "\u212aind", id="kelvin-sign-in-group-by"),
        pytest.param("kind", "\u212aind", "kind", id="kelvin-sign-in-the-output-name"),
        pytest.param("city", "city", "c\u0130ty", id="dotted-capital-i-in-group-by"),
        pytest.param("city", "c\u0130ty", "city", id="dotted-capital-i-in-the-output-name"),
    ],
)
def test_a_group_by_name_mysql_matches_to_another_columns_output_beyond_ascii_is_refused(
    shop_catalog, column, output, grouped
):
    # MySQL 8.4 matched CATÉGORIE to catégorie, the Kelvin sign to k and the dotted capital I to i
    # both ways, so it would read each GROUP BY name here as the output signed_up_on, group by it
    # alone and answer one row's city.
    def renamed(table):
        columns = [replace(c, name=column) if c.name == "city" else c for c in table.columns]
        return replace(table, schema="shop", columns=columns)

    catalog = Catalog("mysql", [renamed(table) for table in shop_catalog.tables], ["shop"])
    with pytest.raises(Refused) as refused:
        rewrite(f"SELECT signed_up_on AS `{output}`, `{grouped}` AS place, count(*) FROM customers "
                f"GROUP BY `{grouped}`, signed_up_on", catalog, max_rows=100,
                groups_only={"shop.customers": Rule("id", 11)})  # fmt: skip
    assert refused.value.reason == "groups-only"
    assert refused.value.message.startswith(
        f"`{grouped}` in GROUP BY names both a column and the output of another expression"
    )


def test_rollup_written_the_mysql_way_is_refused(shop_catalog):
    tables = [replace(table, schema="shop") for table in shop_catalog.tables]
    catalog = Catalog("mysql", tables, ["shop"])
    with pytest.raises(Refused) as refused:
        rewrite("SELECT city, count(*) FROM customers GROUP BY city WITH ROLLUP", catalog, max_rows=100,
                groups_only={"shop.customers": Rule("id", 11)})  # fmt: skip
    assert refused.value.reason == "groups-only"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM customers",
        "SELECT city, count(DISTINCT email) FROM customers GROUP BY city",
        "SELECT city, sum(id), avg(id), stddev(id), variance(id) FROM customers GROUP BY city",
        "SELECT city, count(*) FILTER (WHERE signed_up_on > DATE '2024-01-01') FROM customers GROUP BY city",
        "SELECT city AS place, count(*) AS n FROM customers GROUP BY 1 HAVING count(*) > 1 ORDER BY n DESC, place",
        "SELECT upper(CITY), count(*) FROM customers GROUP BY customers.city",
        "SELECT city, count(*) FROM customers GROUP BY ALL",
        "SELECT city AS place, count(*) FROM customers GROUP BY place",
        "SELECT city AS id, count(*) FROM customers GROUP BY city ORDER BY id",
        "SELECT customers.city AS city, count(*) FROM customers GROUP BY city",
        "SELECT signed_up_on AS city, city AS place, count(*) FROM customers GROUP BY customers.city, signed_up_on",
        "SELECT customers.city, count(*) FROM orders JOIN customers ON customers.id = orders.customer_id GROUP BY city",
        "SELECT newsletter_signups.signed_up_on, count(*) FROM customers JOIN newsletter_signups ON TRUE "
        "GROUP BY newsletter_signups.signed_up_on",
        "SELECT newsletter_signups.signed_up_on AS signed_up_on, count(*) FROM customers JOIN newsletter_signups "
        "ON TRUE GROUP BY newsletter_signups.signed_up_on ORDER BY signed_up_on",
    ],
)
def test_a_grouped_query_runs_with_a_people_count_after_its_own_columns(shop_catalog, demo_duckdb, sql):
    query = rewrite(sql, shop_catalog, max_rows=100, groups_only=MARKED)
    assert query.group_counts == (Count("main.customers", 11, "pseudogate_people_1", -1),)
    backend = DuckDBBackend(str(demo_duckdb))
    try:
        key = TokenKey(TEST_KEY.encode())
        result = backend.execute(query, key, 100)
        original = backend.execute(rewrite(sql, shop_catalog, max_rows=100), key, 100)
    finally:
        backend.close()
    assert result.columns[:len(original.columns)] == original.columns
    assert result.columns[-1] == "pseudogate_people_1"
    assert result.rows and all(1 <= row[-1] <= CUSTOMER_COUNT for row in result.rows)


@pytest.mark.parametrize(
    "label, different",
    [("'Lakeview'", 0), ("NULL", 0), ("CASE WHEN id = 1 THEN NULL ELSE 'Lakeview' END", 1)],
    ids=["uniform-text", "uniform-null", "mixed-null-and-text"],
)
def test_the_sql_group_guard_counts_null_as_its_own_value(shop, label, different):
    # VEIL-446: exercise the aggregate in the real engine without selecting a representative value.
    source = rewrite(f"SELECT {label} AS label FROM customers WHERE id IN (1, 3)", shop.catalog, max_rows=2)
    check = groups._nonuniform(sqlglot.exp.column("label", table="labels"), shop.catalog.dialect)
    statement = f"SELECT CASE WHEN {check.sql(shop.catalog.dialect)} THEN 1 ELSE 0 END FROM ({source.sql}) AS labels"
    result = shop.backend.execute(replace(source, sql=statement), shop.key, 1)
    assert result.rows == [(different,)]


@pytest.fixture
def case_insensitive_collation(shop):
    if shop.catalog.dialect != "postgres":
        yield "NOCASE" if shop.catalog.dialect == "duckdb" else "utf8mb4_general_ci"
        return
    import psycopg

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as db:
        db.execute("CREATE COLLATION pseudogate_group_case (provider = icu, locale = 'und-u-ks-level2', deterministic = false)")
        try:
            yield "pseudogate_group_case"
        finally:
            db.execute("DROP COLLATION pseudogate_group_case")


@pytest.mark.parametrize("page", ["LIMIT 1", "LIMIT 0", "LIMIT 1 OFFSET 99"])
def test_the_guard_refuses_a_group_outside_the_page(shop, case_insensitive_collation, page):
    # VEIL-446: Lakeview has both spellings, but the earlier Fairview group has just one.
    label = f"(CASE WHEN id = 1 THEN 'LAKEVIEW' ELSE city END) COLLATE {case_insensitive_collation}"
    ordered = (f"SELECT city AS place, {label} AS label, COUNT(*) AS people FROM customers "
               f"WHERE city IN ('Fairview', 'Lakeview') GROUP BY 1, 2 ORDER BY place {page}")
    expected = [["Fairview", "Fairview", "6"]] if page == "LIMIT 1" else []
    assert table_rows(shop.run_query(ordered)) == expected
    mark(shop, customers=Rule("id", 2))
    query = rewrite(ordered, shop.catalog, max_rows=100, groups_only=shop.groups_only)
    result = shop.backend.execute(query, shop.key, 100)
    assert result.rows == [(None, None, None, 0, -1)]
    entry = Entry("run_query", ordered, executions=[])
    with pytest.raises(GatewayError, match="The database found more than one value") as refusal:
        shop.run_query(ordered, entry=entry)
    assert refusal.value.reason == "groups-only"
    assert len(entry.executions) == 1 and entry.executions[0][1]
    uniform = ordered.replace("'Fairview', 'Lakeview'", "'Fairview'")
    assert table_rows(shop.run_query(uniform)) == expected


def test_a_guarded_offset_keeps_the_order_and_width_of_a_page(shop):
    # VEIL-853: the verdict cannot change the sort order or add columns to an ordinary page.
    sql = "SELECT city, COUNT(*) FROM customers GROUP BY city ORDER BY LENGTH(city), city LIMIT 3 OFFSET 1"
    expected = [["Fairview", "6"], ["Lakeview", "6"], ["Milltown", "6"]]
    assert table_rows(shop.run_query(sql)) == expected
    mark(shop, customers=Rule("id", 2))
    assert table_rows(shop.run_query(sql)) == expected


@pytest.mark.parametrize("shop_source", ["postgres"], indirect=True)
def test_postgres_paged_groups_keep_case_distinct_output_names(shop):
    # VEIL-853: the quoted group and sort key names the city, not the count under an unquoted name.
    sql = 'SELECT city AS "Place", COUNT(*) AS place FROM customers GROUP BY "Place" ORDER BY "Place" LIMIT 2 OFFSET 1'
    expected = [["Fairview", "6"], ["Hillcrest", "4"]]
    assert table_rows(shop.run_query(sql)) == expected
    mark(shop, customers=Rule("id", 2))
    assert table_rows(shop.run_query(sql)) == expected


@pytest.mark.parametrize("page", ["LIMIT 0", "LIMIT 1 OFFSET 99"])
def test_the_empty_page_does_not_evaluate_discarded_aggregate_outputs(shop, page):
    # VEIL-853: the guard needs city, but no row needs the aggregate that casts its spelling to a number.
    mark(shop, customers=Rule("id", 2))
    sql = f"SELECT city, SUM(CAST(city AS INTEGER)) FROM customers GROUP BY city {page}"
    assert table_rows(shop.run_query(sql)) == []


@pytest.mark.parametrize("select_city", [True, False], ids=["checked-output", "aggregate-only"])
def test_only_the_selected_group_evaluates_a_discardable_aggregate(shop, select_city):
    # VEIL-853: only Fairview can cast its projected aggregate argument to a number.
    mark(shop, customers=Rule("id", 2))
    projection = "city, " if select_city else ""
    sql = (f"SELECT {projection}SUM(CAST(CASE WHEN city = 'Fairview' THEN '7' ELSE city END AS INTEGER)) AS total "
           "FROM customers GROUP BY city ORDER BY CASE WHEN city = 'Fairview' THEN 0 ELSE 1 END, city LIMIT 1")
    assert table_rows(shop.run_query(sql)) == [["Fairview", "42"] if select_city else ["42"]]


def test_a_small_group_does_not_evaluate_its_discarded_aggregate(shop):
    # VEIL-853: the hidden Brookside row needs its people count, not the failing cast.
    mark(shop, customers=Rule("id", 2))
    sql = ("SELECT city, SUM(CAST(CASE WHEN city = 'Fairview' THEN '7' ELSE city END AS INTEGER)) AS total "
           "FROM customers WHERE city IN ('Brookside', 'Fairview') GROUP BY city ORDER BY city")
    result = shop.run_query(sql)
    assert table_rows(result) == [["Fairview", "42"]]
    assert "1 group held fewer than 2 people and was left out:" in result


@pytest.mark.parametrize("branch", ["case", "coalesce"])
def test_marked_groups_check_the_value_a_conditional_returns(shop, case_insensitive_collation, branch):
    # VEIL-853: the active arm can turn different inputs into one output.
    conditional = ("CASE WHEN COUNT(*) = 2 THEN {value} ELSE 'wrong size' END" if branch == "case"
                   else "COALESCE(NULLIF(CONCAT(COUNT(*)), '2'), {value})")
    select = (f"SELECT {conditional} AS place FROM customers JOIN ("
              f"SELECT customer_id, (CASE WHEN id = 1000 THEN 'LAKEVIEW' ELSE 'Lakeview' END) "
              f"COLLATE {case_insensitive_collation} AS city_label FROM orders WHERE id IN (1000, 1006)"
              f") AS labels ON customers.id = labels.customer_id GROUP BY labels.city_label")
    uniform = select.format(value="LOWER(labels.city_label)")
    assert table_rows(shop.run_query(uniform)) == [["lakeview"]]
    mark(shop, customers=Rule("id", 2))
    assert table_rows(shop.run_query(uniform)) == [["lakeview"]]
    with pytest.raises(GatewayError, match="The database found more than one value") as refused:
        shop.run_query(select.format(value="labels.city_label"))
    assert refused.value.reason == "groups-only"


@pytest.mark.parametrize(
    "output", ["CASE WHEN COUNT(*) > 0 THEN COUNT(*) ELSE CAST(city AS INTEGER) END",
               "COALESCE(COUNT(*), CAST(city AS INTEGER))"],
    ids=["case", "coalesce"],
)
def test_a_dead_branch_does_not_fail_a_valid_marked_read(shop, output):
    # VEIL-853: the normal output never casts the city name to a number.
    mark(shop, customers=Rule("id", 2))
    sql = f"SELECT {output} AS people FROM customers WHERE city = 'Fairview' GROUP BY city"
    assert table_rows(shop.run_query(sql)) == [["6"]]


@pytest.mark.parametrize("page, rows", [
    ("LIMIT 1 OFFSET 1", [["Lakeview", "2"]]), ("LIMIT 0", []), ("LIMIT 1 OFFSET 99", []),
])
def test_postgres_page_and_guard_read_the_same_evaluated_input(postgres_demo, page, rows):
    # VEIL-853: the fixture admits the differently spelled customer only on a second read.
    import psycopg

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as owner:
        owner.execute("CREATE SCHEMA group_fixture")
        try:
            owner.execute("CREATE COLLATION group_fixture.ci (provider=icu, locale='und-u-ks-level2', deterministic=false)")
            owner.execute("CREATE TABLE group_fixture.labels (id integer, city text COLLATE group_fixture.ci)")
            owner.execute("INSERT INTO group_fixture.labels SELECT id, city FROM public.customers WHERE id IN (1,2,3,10,27)")
            owner.execute("UPDATE group_fixture.labels SET city = 'LAKEVIEW' WHERE id = 1")
            owner.execute("""CREATE FUNCTION group_fixture.include(id integer) RETURNS boolean LANGUAGE plpgsql VOLATILE AS $$
                DECLARE seen integer := COALESCE(NULLIF(current_setting('group_fixture.calls', true), ''), '0')::integer + 1;
                BEGIN
                    PERFORM set_config('group_fixture.calls', seen::text, true);
                    IF seen % 5 = 0 THEN RAISE NOTICE 'group fixture read % rows', seen; END IF;
                    RETURN seen > 5 OR id <> 1;
                END
            $$""")
            owner.execute("CREATE VIEW group_fixture.signups AS SELECT id, city FROM group_fixture.labels WHERE group_fixture.include(id)")
            owner.execute(f"GRANT USAGE ON SCHEMA group_fixture TO {READER_ROLE}")
            owner.execute(f"GRANT SELECT ON group_fixture.signups TO {READER_ROLE}")
            backend = PostgresBackend(postgres_demo)
            try:
                notices = []
                backend._conn.add_notice_handler(lambda notice: notices.append(notice.message_primary))
                gateway = Gateway(backend, backend.load_catalog(["group_fixture"]), TokenKey(TEST_KEY.encode()))
                sql = f"SELECT city, COUNT(*) AS people FROM signups GROUP BY city ORDER BY city {page}"
                mark(gateway, signups=Rule("id", 2))
                assert table_rows(gateway.run_query(sql)) == rows
                assert notices == ["group fixture read 5 rows"]
            finally:
                backend.close()
        finally:
            owner.execute("DROP SCHEMA group_fixture CASCADE")


@pytest.mark.parametrize("inner", [
    "SELECT o.id FROM orders o WHERE o.id = 1000",
    "SELECT o.id FROM orders o WHERE o.id = 1000 AND city = c.city AND c.city = 'Lakeview'",
    "SELECT o.id FROM (SELECT * FROM (SELECT id, 'Fairview' AS city FROM orders) AS labels) AS o "
    "WHERE o.id = 1000 AND city = 'Fairview' AND c.city = 'Lakeview'",
], ids=["local", "outer", "shadow"])
def test_a_moved_aggregate_keeps_its_subquery_bindings(shop, inner):
    # VEIL-853: the qualified and bare outer references move, but a derived city still shadows the outer city.
    sql = (f"SELECT c.city, SUM(({inner})) AS total "
           "FROM customers c WHERE c.id IN (1, 3) GROUP BY c.city")
    expected = [["Lakeview", "2000"]]
    assert table_rows(shop.run_query(sql)) == expected
    mark(shop, customers=Rule("id", 2))
    assert table_rows(shop.run_query(sql)) == expected


@pytest.mark.parametrize("annotation", ["output", "correlation"])
def test_request_parser_metadata_is_not_a_group_binding(shop, monkeypatch, annotation):
    # VEIL-853: SQLGlot's parser metadata can contain ordinary strings and booleans from comments.
    parse = rewrite_module._parse_one

    def parse_annotated(sql, catalog):
        tree = parse(sql, catalog)
        if annotation == "output":
            tree.find(sqlglot.exp.Count).meta["pseudogate_output_occurrence"] = "example_label"
        else:
            local = next(column for column in tree.find_all(sqlglot.exp.Column) if column.table == "o")
            local.meta["pseudogate_outer_column"] = True
        return tree

    monkeypatch.setattr(rewrite_module, "_parse_one", parse_annotated)
    mark(shop, customers=Rule("id", 2))
    sql = ("SELECT c.city, COUNT(*) AS people, SUM((SELECT o.id FROM orders o WHERE o.id = 1000)) AS total "
           "FROM customers c WHERE c.id IN (1, 3) GROUP BY c.city")
    assert table_rows(shop.run_query(sql)) == [["Lakeview", "2", "2000"]]


@pytest.mark.parametrize("shop_source", ["postgres"], indirect=True)
@pytest.mark.parametrize("alias, fixture_city", [("CITY", "Fairview"), ('"CITY"', "Lakeview")])
def test_postgres_correlation_respects_a_derived_columns_quoted_spelling(shop, alias, fixture_city):
    # VEIL-853: unquoted CITY shadows bare city; quoted "CITY" leaves bare city correlated.
    sql = (f"SELECT c.city, SUM((SELECT o.id FROM (SELECT id, 'Fairview' AS {alias} FROM orders) o "
           f"WHERE o.id = 1000 AND city = '{fixture_city}')) AS total "
           "FROM customers c WHERE c.id IN (1, 3) GROUP BY c.city")
    expected = [["Lakeview", "2000"]]
    assert table_rows(shop.run_query(sql)) == expected
    mark(shop, customers=Rule("id", 2))
    assert table_rows(shop.run_query(sql)) == expected


@pytest.mark.parametrize("shop_source", ["postgres"], indirect=True)
@pytest.mark.parametrize("subquery, count", [
    ("SELECT COUNT(c.city)", "6"),
    ("SELECT COUNT(1) FILTER (WHERE c.city = 'Lakeview')", "6"),
    ("SELECT COUNT(city) FILTER (WHERE c.city = 'Lakeview') FROM (SELECT 'Fairview' AS city) AS labels", "1"),
    ("SELECT COUNT(1)", "1"),
], ids=["outer-argument", "outer-filter", "local-and-outer", "no-references"])
def test_postgres_preserves_the_owning_level_of_a_subquery_aggregate(shop, subquery, count):
    # VEIL-853: PostgreSQL moves an aggregate to the closest query that owns its variables.
    sql = (f"SELECT c.city, ({subquery}) AS people FROM customers c "
           "WHERE c.city = 'Lakeview' GROUP BY c.city")
    expected = [["Lakeview", count]]
    assert table_rows(shop.run_query(sql)) == expected
    mark(shop, customers=Rule("id", 2))
    assert table_rows(shop.run_query(sql)) == expected


@pytest.mark.parametrize("shop_source", ["postgres"], indirect=True)
@pytest.mark.parametrize("expression", ["SUM(RANDOM())", "SUM(RANDOM()) + LENGTH(city)"])
def test_postgres_keeps_independent_volatile_aggregate_occurrences(shop, expression):
    # VEIL-853: ordering by first reuses its result, but a separately written SUM needs a second draw.
    sql = (f"SELECT {expression} AS first, {expression} AS second FROM customers "
           "WHERE id = 1 GROUP BY city ORDER BY first")
    shop.backend._conn.execute("SELECT setseed(0.5)")
    expected = table_rows(shop.run_query(sql))
    assert len(expected) == 1 and expected[0][0] != expected[0][1]
    shop.backend._conn.execute("SELECT setseed(0.5)")
    mark(shop, customers=Rule("id", 1))
    assert table_rows(shop.run_query(sql)) == expected


@pytest.mark.parametrize("shop_source", ["postgres"], indirect=True)
def test_postgres_fetch_with_ties_keeps_the_native_boundary(shop):
    # VEIL-853: three cities tie on six customers at the cutoff, before any hidden ordering key.
    sql = "SELECT city, COUNT(*) FROM customers GROUP BY city ORDER BY COUNT(*) DESC FETCH FIRST 2 ROWS WITH TIES"
    expected = [["Fairview", "6"], ["Lakeview", "6"], ["Milltown", "6"], ["Riverton", "8"]]
    assert sorted(table_rows(shop.run_query(sql))) == expected
    mark(shop, customers=Rule("id", 2))
    assert sorted(table_rows(shop.run_query(sql))) == expected


def test_seeded_join_and_alias_shapes_keep_uniform_groups(shop, case_insensitive_collation):
    # VEIL-446: varying the JOIN and alias spelling must not change which city groups are returned.
    rng = random.Random(446)
    joined = [
        "customers {c} LEFT JOIN orders {o} ON {c}.id = {o}.customer_id",
        "orders {o} RIGHT JOIN customers {c} ON {o}.customer_id = {c}.id",
        "customers {c} CROSS JOIN (SELECT 1 AS present) {o}",
    ]
    for join in joined:
        for grouping in ("ordinal", "column", "output"):
            if grouping == "output" and "SELECT" in join:
                continue  # A derived relation makes bare names conservatively ambiguous.
            names = [f"{word}_{rng.randrange(1_000_000)}" for word in ("c", "o", "place")]
            c, o, label = (
                sqlglot.exp.to_identifier(alias.upper(), quoted=True).sql(shop.catalog.dialect)
                if rng.choice((True, False)) else alias
                for alias in names
            )
            group = {"ordinal": "1", "column": f"{c}.city", "output": label}[grouping]
            sql = (f"SELECT {c}.city AS {label}, count(DISTINCT {c}.id) AS people FROM "
                   f"{join.format(c=c, o=o)} GROUP BY {group} ORDER BY {label}")
            mark(shop)
            assert table_rows(shop.run_query(sql)) == CUSTOMERS_BY_CITY, sql
            mark(shop, customers=Rule("id", 2))
            assert table_rows(shop.run_query(sql)) == CUSTOMERS_BY_CITY[1:], sql
            ungrouped = sql.replace(" AS people FROM ", f" AS people, {c}.signed_up_on FROM ")
            with pytest.raises(GatewayError) as refusal:
                shop.run_query(ungrouped)
            assert refusal.value.reason == "groups-only", ungrouped
            value = f"(CASE WHEN {c}.id = 1 THEN 'LAKEVIEW' ELSE {c}.city END) COLLATE {case_insensitive_collation}"
            divergent = sql.replace(f"{c}.city AS {label}", f"{value} AS {label}")
            if grouping == "column":
                divergent = divergent.replace(f"GROUP BY {c}.city", f"GROUP BY {value}")
            with pytest.raises(GatewayError, match="The database found more than one value") as checked:
                shop.run_query(divergent)
            assert checked.value.reason == "groups-only", divergent


def test_a_volatile_output_is_refused_without_refusing_an_aggregate_over_it(shop):
    # VEIL-446: a per-row random expression does not have a stable value to check per group.
    mark(shop, customers=Rule("id", 2))
    with pytest.raises(GatewayError, match="can change within a group") as refusal:
        shop.run_query("SELECT RANDOM() AS sample, COUNT(*) FROM customers GROUP BY city")
    assert refusal.value.reason == "groups-only"
    assert table_rows(shop.run_query("SELECT COUNT(RANDOM()) FROM customers")) == [[str(CUSTOMER_COUNT)]]


@pytest.mark.parametrize(
    "sql, guidance",
    [
        ("SELECT customers.* FROM customers GROUP BY ALL", "Select the grouped columns by name"),
        ("SELECT STRUCT_PACK(place := city).* FROM customers GROUP BY ALL", "Select the grouped columns by name"),
        ("SELECT COLUMNS('^city$') FROM customers GROUP BY ALL", "Name the columns explicitly"),
        ("SELECT #1 FROM customers GROUP BY ALL", "Name the columns explicitly"),
        ("SELECT city, COUNT(*) FROM customers GROUP BY city QUALIFY COUNT(*) > 1", "Filter the groups with HAVING"),
    ],
    ids=["star", "struct-star", "pattern", "position", "qualify"],
)
def test_the_guard_requires_explicit_outputs_and_no_client_window_filters(shop_catalog, sql, guidance):
    # VEIL-446: the guard needs named outputs and its internal window is not available to clients.
    with pytest.raises(Refused, match=guidance) as refusal:
        rewrite(sql, shop_catalog, max_rows=100, groups_only=MARKED)
    assert refusal.value.reason == "groups-only"


def test_mysql_uses_strict_grouping_only_for_marked_dispatch(mysql_server):
    # VEIL-446: observe the actual session value during each dispatch, including after an SQL error.
    backend = MySQLBackend(mysql_server.url(MYSQL_READER))
    key = TokenKey(TEST_KEY.encode())
    try:
        with backend._conn.cursor() as cursor:
            cursor.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES'")
        probe = Rewritten(sql="SELECT CONNECTION_ID(), @@SESSION.sql_mode", tables=[], uses_key=False)
        marked = replace(probe, group_counts=(Count("pseudogate_test.customers", 2, "pseudogate_people_1", -1),))
        inherited = "STRICT_TRANS_TABLES"
        expected = {inherited} if backend.mariadb else {inherited, "ONLY_FULL_GROUP_BY"}
        ((session, mode),) = backend.execute(probe, key, 1).rows
        assert mode == inherited
        ((marked_session, marked_mode),) = backend.execute(marked, key, 1).rows
        assert marked_session == session
        assert set(marked_mode.split(",")) == expected
        with pytest.raises(DatabaseError) as error:
            backend.execute(replace(marked, sql="SELECT no_such_column FROM customers"), key, 1)
        assert error.value.missing_column.name == "no_such_column"
        assert backend.execute(probe, key, 1).rows == [(session, inherited)]
    finally:
        backend.close()


def test_bigquery_rewrite_adds_a_check_for_the_scalar_part_of_an_output(shop_catalog):
    # VEIL-446: BigQuery's SQL must check a nonaggregate input even when it shares an output with SUM.
    dataset = "pseudogate_demo"
    table = replace(shop_catalog.find("customers"), schema=dataset, database="demo_project")
    catalog = Catalog(dialect="bigquery", tables=[table], search_schemas=[dataset], database="demo_project")
    sql = "SELECT SUM(id) + LENGTH(city) AS total FROM customers GROUP BY city"
    original = rewrite(sql, catalog, max_rows=100)
    guarded = rewrite(sql, catalog, max_rows=100, groups_only={table.display_name: Rule("id", 2)})
    plain, checked = (sqlglot.parse_one(query.sql, read="bigquery") for query in (original, guarded))
    label_select = checked.this.this.this
    assert label_select.expressions[:1] == plain.expressions
    assert not plain.ctes
    reads = next(cte for cte in checked.ctes if any(
        ref.name == table.name and ref.db == dataset for ref in cte.find_all(sqlglot.exp.Table)
    ))
    stats = next(cte for cte in checked.ctes if cte.find(sqlglot.exp.Sum))
    grouped_sum = next(item for item in stats.this.expressions if isinstance(item.this, sqlglot.exp.Sum))
    outputs = next(cte for cte in checked.ctes if cte.find(sqlglot.exp.Length))
    mixed = outputs.find(sqlglot.exp.Add)
    assert mixed.this.name == grouped_sum.alias and isinstance(mixed.expression, sqlglot.exp.Length)
    assert outputs.find(sqlglot.exp.Unnest) is not None
    verdict = next(cte for cte in checked.ctes if cte.find(sqlglot.exp.Having))
    distinct = verdict.find(sqlglot.exp.Distinct)
    evaluated = (outputs.alias, mixed.parent.alias)
    assert distinct is not None and {(col.table, col.name) for col in distinct.find_all(sqlglot.exp.Column)} == {evaluated}
    rendered = checked.this.expression.expressions[0].args["ifs"][0].args["true"]
    assert (rendered.table, rendered.name) == evaluated
    assert isinstance(reads.this, sqlglot.exp.Union) and not reads.this.args.get("distinct")
    tail = reads.this.expression
    assert tail.args["from_"].this.name == reads.alias and tail.args["where"].this == sqlglot.exp.false()

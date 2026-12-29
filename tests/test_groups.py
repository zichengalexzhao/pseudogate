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
from dataclasses import replace

import pytest
import sqlglot
from conftest import CLINIC_SCHEMA, CUSTOMER_COUNT, DETECTED_FILE, TEST_KEY, open_gateway, table_rows
from test_parts import shop_with_year  # noqa: F401  (a fixture)
from test_search_run import REPLY_LINE as SEARCH_LINE

from pseudogate.catalog import Catalog
from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG
from pseudogate.gateway import GatewayError
from pseudogate.groups import Count, Rule
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite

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
    assert table_rows(shop.run_query(sql)) == [row for row in unmarked if row[0] in kept]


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
def test_a_grouped_query_runs_with_a_people_count_after_its_own_columns(shop_catalog, sql):
    query = rewrite(sql, shop_catalog, max_rows=100, groups_only=MARKED)
    assert query.group_counts == (Count("main.customers", 11, "pseudogate_people_1", -1),)
    outputs = sqlglot.parse_one(query.sql, read="duckdb").selects
    assert len(outputs) == len(sqlglot.parse_one(sql, read="duckdb").selects) + 1
    assert outputs[-1].sql("duckdb") == 'COUNT(DISTINCT customers."id") AS "pseudogate_people_1"'

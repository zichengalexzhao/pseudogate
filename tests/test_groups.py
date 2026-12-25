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


def test_the_audit_line_counts_the_groups_left_out(shop_source, monkeypatch, tmp_path):
    log = tmp_path / "audit.jsonl"
    gateway = open_gateway(*shop_source, "--audit-log", str(log), monkeypatch=monkeypatch)
    try:
        mark(gateway, customers=Rule("id", 2))
        gateway.run_query(BY_CITY)
        with pytest.raises(GatewayError):
            gateway.run_query("SELECT * FROM customers WHERE city = 'Brookside'")
    finally:
        gateway.audit.close()
        gateway.backend.close()
    grouped, refused = (json.loads(line) for line in log.read_text(encoding="utf-8").splitlines())
    assert (grouped["outcome"], grouped["rows"], grouped["hidden_groups"]) == ("ok", 7, 1)
    assert (refused["outcome"], refused["reason"]) == ("refused", "groups-only")


def test_groups_are_left_out_before_phi_mode_swaps_in_stand_ins(clinic_source, monkeypatch):
    # Typed from src/pseudogate/demo/clinic.sql: of its 8 patients, 2 live in OR and every
    # other state, and no state, holds one. PHI mode serves patients.id as stand-ins and
    # state unchanged, as clinic.yaml lists it public.
    backend, source = clinic_source
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
    args = [f"--{backend}", source, "--config", str(CLINIC_CONFIG), "--detected-file", str(DETECTED_FILE[0])]
    gateway = build_gateway(parse_args(args + (["--schema", CLINIC_SCHEMA] if backend == "postgres" else [])))
    try:
        if gateway.scan:
            gateway.scan.join()
        mark(gateway, patients=Rule("id", 2))
        text = gateway.run_query("SELECT state, count(*) AS patients FROM patients GROUP BY state ORDER BY state")
    finally:
        gateway.backend.close()
    assert table_rows(text) == [["OR", "2"]]
    assert "6 groups held fewer than 2 people each and were left out" in text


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
    ],
)
def test_a_grouped_query_runs_with_a_people_count_after_its_own_columns(shop_catalog, sql):
    query = rewrite(sql, shop_catalog, max_rows=100, groups_only=MARKED)
    assert query.group_counts == (Count("main.customers", "id", 11, "pseudogate_people_1", -1),)
    outputs = sqlglot.parse_one(query.sql, read="duckdb").selects
    assert len(outputs) == len(sqlglot.parse_one(sql, read="duckdb").selects) + 1
    assert outputs[-1].sql("duckdb") == 'COUNT(DISTINCT customers."id") AS "pseudogate_people_1"'

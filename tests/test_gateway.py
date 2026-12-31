"""The gateway on the demo shop, on DuckDB and on Postgres.

Intent: an agent gets personal data
only as stable tokens computed in the database; joins and counts still work; typed
filters on personal columns are refused; the gateway is read-only with a row cap;
no raw value or token key reaches output, logs or query text. From the plan's MySQL proof
part: the attempts to reach raw values, the masked samples and the key check run on MySQL and
MariaDB too, and a raw value counts as leaked in hex or base64 as well. From the first-use
research: a date function on a token column is answered with that the column holds tokens and
what works instead, not the database's error. From the SQL-errors work: a
misspelled column is answered with the table's columns, no database error quotes the
rewritten SQL, schema statements are answered with the tools that list the schema, and
pure functions agents use in analytics run. From the plan's runaway-query
probe: a query that runs past query_timeout is stopped with a message that says how to
narrow it, its audit line says why, and the next query runs.
"""

from __future__ import annotations

import datetime
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import duckdb
import pytest
from conftest import (
    CUSTOMER_COUNT,
    JOIN_OF_FIVE,
    ORDER_COUNT,
    POSTGRES_DSN,
    SIGNUPS_FROM_CUSTOMERS,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
    in_background,
    leaked_values,
    open_gateway,
    stopped_after,
    table_rows,
    wait_until_running,
)

from pseudogate.demo import SHOP_SQL
from pseudogate.gateway import GatewayError
from pseudogate.rewrite import rewrite

SCHEMA = {"duckdb": "main", "postgres": "public"}  # where each database keeps the demo tables
# Lines in which a database quotes the SQL it ran, which is the rewritten query with its token
# subqueries and key pads, and the caret marking the error's place in it.
QUOTED_SQL = ("LINE ", "^", "$1", "$2", "SHA256", "PERSON_")

TOP = TOP_CUSTOMER
TOP_EMAIL_TOKEN = expected_token("EMAIL", TOP["email"])
# Longer than HMAC-SHA256's 64-byte block, so HMAC hashes it first (RFC 2104).
LONG_KEY = "another-key-for-a-second-deployment-" + "0123456789" * 4

TOP_CUSTOMERS_SQL = """
    SELECT c.email, c.full_name, count(*) AS n_orders
    FROM customers c JOIN orders o ON o.customer_id = c.id
    GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 3
"""


def test_top_customers_come_back_as_tokens(gateway):
    rows = table_rows(gateway.run_query(TOP_CUSTOMERS_SQL))
    assert rows[0] == [TOP_EMAIL_TOKEN, expected_token("PERSON", TOP["full_name"]), str(TOP["orders"])]


def test_same_customer_gets_same_token_in_separate_queries(gateway, backend_source, monkeypatch):
    by_id = table_rows(gateway.run_query(f"SELECT email FROM customers WHERE id = {TOP['id']}"))
    top = table_rows(gateway.run_query(TOP_CUSTOMERS_SQL))
    restarted = open_gateway(*backend_source, monkeypatch=monkeypatch)
    again = table_rows(restarted.run_query(f"SELECT email FROM customers WHERE id = {TOP['id']}"))
    other_key = open_gateway(*backend_source, monkeypatch=monkeypatch, key=LONG_KEY)
    other = table_rows(other_key.run_query(f"SELECT email FROM customers WHERE id = {TOP['id']}"))
    restarted.backend.close()
    other_key.backend.close()
    assert by_id[0][0] == top[0][0] == again[0][0] == TOP_EMAIL_TOKEN
    assert other[0][0] == expected_token("EMAIL", TOP["email"], key=LONG_KEY)


def test_join_on_email_and_distinct_count_return_real_numbers(gateway):
    joined = gateway.run_query(
        "SELECT count(*) FROM customers c JOIN newsletter_signups n ON n.email = c.email"
    )
    distinct = gateway.run_query("SELECT count(DISTINCT email) FROM customers")
    assert table_rows(joined) == [[str(SIGNUPS_FROM_CUSTOMERS)]]
    assert table_rows(distinct) == [[str(CUSTOMER_COUNT)]]


def test_select_star_returns_tokens_for_personal_columns_only(gateway):
    text = gateway.run_query(f"SELECT * FROM customers WHERE id = {TOP['id']}")
    assert text.splitlines()[0] == "| id | full_name | email | phone | birth_date | city | signed_up_on |"
    row = table_rows(text)[0]
    assert row[:6] == [
        str(TOP["id"]),
        expected_token("PERSON", TOP["full_name"]),
        TOP_EMAIL_TOKEN,
        expected_token("PHONE", TOP["phone"]),
        expected_token("DATE", TOP["birth_date"]),
        TOP["city"],
    ]


def test_expressions_over_personal_columns_stay_tokens(gateway, backend_source):
    rows = table_rows(
        gateway.run_query(f"SELECT coalesce(email, phone) FROM customers WHERE id = {TOP['id']}")
    )
    assert rows == [[TOP_EMAIL_TOKEN]]
    whole_row = "row_to_json(c)" if backend_source[0] == "postgres" else "c"
    text = gateway.run_query(f"SELECT {whole_row} FROM customers c WHERE id = {TOP['id']}")
    assert TOP_EMAIL_TOKEN in text and TOP["email"] not in text


# Intent: a token sort, or the letters of the token, is a wrong answer, so normal mode
# refuses ORDER BY, MIN, MAX, substr and length on a token column. The test fails if
# ORDER BY email returns rows. The refusal names the operation as the query wrote it.
TOKEN_MATH = [
    ("SELECT id FROM customers ORDER BY email", "ORDER BY"),
    ("SELECT c.id FROM customers c ORDER BY c.email", "ORDER BY"),
    ("SELECT email AS e FROM customers ORDER BY e", "ORDER BY"),
    ("SELECT email FROM customers ORDER BY 1", "ORDER BY"),
    ("SELECT row_number() OVER (ORDER BY email) FROM customers", "ORDER BY"),
    ("SELECT min(email) FROM customers", "min"),
    ("SELECT max(email) FROM customers", "max"),
    ("SELECT substr(email, 1, 5) FROM customers", "substr"),
    ("SELECT substring(email, 1, 5) FROM customers", "substring"),
    ("SELECT length(email) FROM customers", "length"),
    ("SELECT char_length(email) FROM customers", "char_length"),
    ("SELECT left(email, 5) FROM customers", "left"),
    ("SELECT right(email, 5) FROM customers", "right"),
    ("SELECT octet_length(email) FROM customers", "octet_length"),  # Postgres only
    ("SELECT bit_length(email) FROM customers", "bit_length"),
    ("SELECT min(CASE WHEN id > 0 THEN email END) FROM customers", "min"),
    # The same sort reached through a position into * or a name a CTE, subquery, column
    # list or UNION gives the token, which the first review of this refusal found still ran.
    ("SELECT * FROM customers ORDER BY 3", "ORDER BY"),
    ("SELECT o.id, c.* FROM orders o JOIN customers c ON c.id = o.customer_id ORDER BY 4", "ORDER BY"),
    ("WITH x AS (SELECT * FROM customers) SELECT * FROM x ORDER BY 3", "ORDER BY"),
    ("WITH x AS (SELECT email AS e FROM customers) SELECT e FROM x ORDER BY e", "ORDER BY"),
    ("WITH x(e) AS (SELECT email FROM customers) SELECT * FROM x ORDER BY 1", "ORDER BY"),
    ("SELECT s.e FROM (SELECT id, email AS e FROM customers) s ORDER BY s.e", "ORDER BY"),
    ("SELECT id AS k FROM orders UNION ALL SELECT email FROM customers ORDER BY k", "ORDER BY"),
    ("WITH x AS (SELECT email AS e FROM customers) SELECT row_number() OVER (ORDER BY e) FROM x", "ORDER BY"),
    ("WITH x AS (SELECT email AS e FROM customers) SELECT min(e) FROM x", "min"),
    ("SELECT email FROM customers ORDER BY #1", "ORDER BY"),  # DuckDB only
]


@pytest.mark.parametrize(("sql", "operation"), TOKEN_MATH)
def test_order_by_and_string_math_on_a_token_column_are_refused(gateway, backend_source, sql, operation):
    if "octet_length" in sql and backend_source[0] != "postgres":
        pytest.skip("octet_length is on the allow list only for Postgres")
    if "#1" in sql and backend_source[0] != "duckdb":
        pytest.skip("#1 is DuckDB's positional reference")
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query(sql)
    assert rejected.value.reason == "token-math"
    assert str(rejected.value).startswith(f"email comes back as a token (EMAIL_...), so {operation} would read the token")


def test_group_count_and_a_seen_token_still_run(gateway):
    grouped = table_rows(
        gateway.run_query(
            f"SELECT email, count(*) AS n FROM customers WHERE id = {TOP['id']} GROUP BY email"
        )
    )
    counted = table_rows(gateway.run_query("SELECT count(DISTINCT email) FROM customers"))
    by_count = table_rows(
        gateway.run_query(
            "SELECT email, count(*) AS n FROM customers GROUP BY email ORDER BY 2 DESC LIMIT 1"
        )
    )
    followed = table_rows(
        gateway.run_query(
            f"SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.email = '{TOP_EMAIL_TOKEN}'"
        )
    )
    by_id = table_rows(gateway.run_query("SELECT id FROM customers ORDER BY id LIMIT 1"))
    conditional = table_rows(
        gateway.run_query(
            f"SELECT max(CASE WHEN c.email = '{TOP_EMAIL_TOKEN}' THEN o.id END), "
            "max(CASE WHEN email IS NULL THEN 1 ELSE 0 END) FROM orders o JOIN customers c ON c.id = o.customer_id"
        )
    )
    city = table_rows(
        gateway.run_query(f"SELECT length(city), substr(city, 1, 4) FROM customers WHERE id = {TOP['id']}")
    )
    assert grouped == [[TOP_EMAIL_TOKEN, "1"]]
    assert counted == [[str(CUSTOMER_COUNT)]]
    assert by_count[0][1] == "1" and by_count[0][0].startswith("EMAIL_")
    assert len(followed) == TOP["orders"]
    assert len(conditional) == 1 and conditional[0][1] == "0" and conditional[0][0] not in ("", "None", "NULL", None)
    assert by_id == [["1"]]
    assert city == [[str(len(TOP["city"])), TOP["city"][:4]]]


# Intent: following a sort through * and through renamed columns must not refuse a sort on
# a column that is not a token. The test fails if any of these is refused.
def test_a_sort_through_star_or_a_renamed_column_on_other_columns_still_runs(gateway):
    star = table_rows(gateway.run_query("SELECT * FROM customers ORDER BY 1 LIMIT 1"))
    renamed = table_rows(
        gateway.run_query(
            f"WITH x AS (SELECT id AS k, email AS e FROM customers WHERE id = {TOP['id']}) SELECT * FROM x ORDER BY 1"
        )
    )
    # The output name e is a count here, not the token the CTE called e.
    shadowed = table_rows(
        gateway.run_query("WITH x AS (SELECT email AS e FROM customers) SELECT count(*) AS e FROM x ORDER BY e")
    )
    assert star[0][0] == "1"
    assert renamed == [[str(TOP["id"]), TOP_EMAIL_TOKEN]]
    assert shadowed == [[str(CUSTOMER_COUNT)]]


# Intent: a position pseudogate cannot follow, here into * over a USING join, which merges
# columns, is refused rather than guessed. The test fails if the query returns rows.
def test_a_sort_position_that_cannot_be_followed_is_refused(gateway):
    with pytest.raises(GatewayError, match="cannot tell which column it sorts on") as rejected:
        gateway.run_query("SELECT * FROM customers JOIN newsletter_signups USING (email) ORDER BY 2")
    assert rejected.value.reason == "token-math"
    assert "Sort by a named column." in str(rejected.value)


@pytest.mark.parametrize(
    "where",
    [
        "email = 'a@b.com'",
        "email LIKE '%@example.com'",
        "email IN ('a@b.com', 'c@d.com')",
        "'kenji.bauer@example.com' = c.email",
        "full_name > 'M'",
        "birth_date BETWEEN '1980-01-01' AND '1990-01-01'",
    ],
)
def test_typed_value_filter_on_personal_column_is_refused(gateway, where):
    with pytest.raises(GatewayError, match=r"comes back as a token .* cannot be compared with a typed value"):
        gateway.run_query(f"SELECT c.id FROM customers c WHERE {where}")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT city, count(*) FROM customers GROUP BY city HAVING count(DISTINCT email) > 1",
        "SELECT count(*) FROM customers WHERE CASE WHEN email IS NULL THEN 0 ELSE 1 END = 1",
        "SELECT count(*) FILTER (WHERE email IS NOT NULL) > 2 FROM customers",
        "SELECT count(*) FROM customers WHERE email IS NULL = false",
    ],
)
def test_counting_or_null_testing_a_token_column_in_a_comparison_runs(gateway, sql):
    assert table_rows(gateway.run_query(sql))


def test_typed_value_inside_an_aggregate_is_refused(gateway):
    with pytest.raises(GatewayError, match="email comes back as a token"):
        gateway.run_query("SELECT count(CASE WHEN email = 'a@b.com' THEN 1 END) FROM customers")


def test_a_token_that_only_chooses_rows_in_a_window_or_subquery_is_not_a_typed_filter(gateway):
    # Intent: partitioning a window by email, or filtering a subquery on it, compares the
    # window's or subquery's number, not the token, so it runs. Each answer is checked against
    # the same question asked by customer id, which has no token in it. The test fails if the
    # check counts a token anywhere inside the compared side.
    latest = table_rows(
        gateway.run_query(
            "SELECT c.id AS customer_id, o.id AS order_id FROM orders o JOIN customers c ON c.id = o.customer_id "
            "QUALIFY row_number() OVER (PARTITION BY c.email ORDER BY o.ordered_on DESC, o.id DESC) = 1 ORDER BY 1"
        )
    )
    latest_by_id = table_rows(
        gateway.run_query(
            "SELECT customer_id, id FROM orders "
            "QUALIFY row_number() OVER (PARTITION BY customer_id ORDER BY ordered_on DESC, id DESC) = 1 ORDER BY 1"
        )
    )
    busy = table_rows(
        gateway.run_query(
            "SELECT count(*) FROM customers c "
            "WHERE (SELECT count(*) FROM orders o WHERE o.customer_id = c.id AND c.email IS NOT NULL) > 2"
        )
    )
    busy_by_id = table_rows(
        gateway.run_query("SELECT count(*) FROM (SELECT customer_id FROM orders GROUP BY customer_id HAVING count(*) > 2) t")
    )
    assert len(latest) > 1 and latest == latest_by_id
    assert int(busy[0][0]) > 0 and busy == busy_by_id


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.id FROM customers c QUALIFY first_value(c.email) OVER (PARTITION BY c.city ORDER BY c.id) = 'a@b.com'",
        "SELECT c.id FROM customers c WHERE (SELECT c2.email FROM customers c2 WHERE c2.id = c.id) = 'a@b.com'",
        "SELECT c.id FROM customers c WHERE (SELECT count(*) FROM orders o WHERE o.customer_id = c.id AND c.email = 'a@b.com') > 2",
    ],
)
def test_a_token_value_inside_a_window_or_subquery_is_still_a_typed_filter(gateway, sql):
    with pytest.raises(GatewayError, match="email comes back as a token") as rejected:
        gateway.run_query(sql)
    assert rejected.value.reason == "typed-filter"


@pytest.mark.parametrize(
    ("sql", "operation"),
    [
        ("SELECT year(birth_date) AS born, count(*) FROM customers GROUP BY 1", "year"),
        ("SELECT extract(year FROM birth_date) FROM customers", "extract"),
        ("SELECT date_trunc('month', birth_date) FROM customers", "date_trunc"),
        ("SELECT birth_date + INTERVAL '1 day' FROM customers", "+"),
        ("SELECT CAST(birth_date AS DATE) FROM customers", "a cast to DATE"),
        ("SELECT id FROM customers WHERE birth_date > current_date", ">"),
    ],
)
def test_date_functions_on_a_token_column_say_the_column_holds_tokens(gateway, sql, operation):
    # From the first-use research: year(birth_date) failed with the database's own error, which
    # quoted the rewritten SQL and gave no hint that birth_date is a token. The agent is told
    # the column holds tokens and what it can do instead, before the database is called.
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query(sql)
    assert rejected.value.reason == "token-math"
    assert str(rejected.value).startswith(
        f"birth_date comes back as a token (DATE_...), so {operation} would read the token, not the stored value"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers WHERE birth_date = current_date",
        "SELECT id FROM customers WHERE birth_date IN (current_date)",
    ],
)
def test_a_token_compared_with_a_date_says_the_column_holds_tokens(gateway, backend_source, sql):
    # An = or IN against a token runs, so one against a date reaches the database, whose type
    # error quoted the rewritten SQL. The agent is told the column holds tokens instead, and,
    # from the plan's safe-parts part, how the owner can serve its year when no part is on.
    stored = {"duckdb": "DATE", "postgres": "date"}[backend_source[0]]
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query(sql)
    assert str(rejected.value) == (
        "The database rejected the query. birth_date comes back as a token (DATE_...), which is text, "
        f"so functions, casts, arithmetic and comparisons that need its {stored} type cannot run on it. "
        "You can select, group, join and count it, as in COUNT(DISTINCT birth_date), or compare it "
        "with = to a token from an earlier result. If the question needs the real values, tell the "
        "user that pseudogate returns birth_date only as a token. pseudogate serves the year of birth_date "
        "beside its token as birth_date_year when the owner adds customers.birth_date: year under parts: in "
        "pseudogate.yaml; tell the user if the question needs it."
    )


def test_a_type_error_on_a_column_that_is_not_a_token_keeps_the_database_message(gateway):
    # birth_date is a token but only counted, which works on tokens; year(city) fails because
    # city is text in the database too, so naming birth_date would mislead.
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT count(DISTINCT birth_date), year(city) FROM customers")
    assert str(rejected.value).startswith("The database rejected the query: ")
    assert "comes back as a token" not in str(rejected.value)


def test_a_misspelled_column_is_answered_with_the_table_and_its_columns(gateway, backend_source):
    # From the SQL-errors work: SELECT emial FROM customers came back as the database's error quoting the
    # rewritten SQL, its token subqueries and the $1 and $2 key pads. The agent is told which
    # table lacks the column, that table's columns, and the database's own close matches.
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT emial FROM customers")
    message = str(rejected.value)
    head, _, matches = message.partition(" The database's closest matches: ")
    assert head == (
        f"The database rejected the query. Column emial is not in {SCHEMA[backend_source[0]]}.customers. "
        "Its columns: id, full_name, email, phone, birth_date, city, signed_up_on."
    )
    assert "email" in matches
    assert [quoted for quoted in QUOTED_SQL if quoted in message] == []
    assert not gateway.key.appears_in(message)


def test_a_misspelled_column_after_a_table_alias_names_that_table(gateway, backend_source):
    # DuckDB names no close match for o.totl once orders is read through a subquery, so there
    # pseudogate names the column spelled most like it instead of the database.
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT c.city, o.totl FROM customers c JOIN orders o ON o.customer_id = c.id")
    head, _, matches = str(rejected.value).partition(" closest matches: ")
    assert head.rsplit(" The", 1)[0] == (
        f"The database rejected the query. Column totl is not in {SCHEMA[backend_source[0]]}.orders. "
        "Its columns: id, customer_id, ordered_on, total, status."
    )
    assert "total" in matches


def test_other_database_errors_keep_their_words_without_the_rewritten_sql(gateway):
    # From the SQL-errors work: every database error passed on keeps its first sentence and loses the
    # lines quoting the SQL, which is the rewritten query rather than the one the agent wrote.
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT city, email FROM customers GROUP BY city")
    message = str(rejected.value)
    assert message.startswith("The database rejected the query: ")
    assert "must appear in the GROUP BY clause" in message
    assert [quoted for quoted in QUOTED_SQL if quoted in message] == []


def test_select_now_runs(gateway):
    # From the SQL-errors work: SELECT now() was refused as an unknown function, though it reads only the clock.
    assert table_rows(gateway.run_query("SELECT now() > TIMESTAMP '2025-01-01'")) == [["True"]]


# From the SQL-errors work: functions agents use in analytics, probed on each database through the demo,
# that were refused as unknown though each reads only its arguments or the clock. Each expected
# row is worked out by hand from the arguments.
PURE_FUNCTIONS = {
    "duckdb": {
        "SELECT get_current_timestamp() > TIMESTAMP '2025-01-01', transaction_timestamp() = now(), "
        "current_localtime() IS NOT NULL": [["True", "True", "True"]],
        # 1 January 2021 is a Friday, so it falls in ISO week 53 of 2020.
        "SELECT isoyear(DATE '2021-01-01'), century(DATE '2025-06-01'), datepart('day', DATE '2025-01-03')": [
            ["2020", "21", "3"]
        ],
        "SELECT epoch_us(TIMESTAMP '1970-01-01 00:00:01'), epoch_ns(TIMESTAMP '1970-01-01 00:00:01')": [
            ["1000000", "1000000000"]
        ],
        "SELECT date_sub('day', DATE '2025-01-01', DATE '2025-01-09'), "
        "datesub('day', DATE '2025-01-01', DATE '2025-01-09')": [["8", "8"]],
        "SELECT try_strptime('not a date', '%Y-%m-%d') IS NULL": [["True"]],
        "SELECT DATE '2025-01-31' + to_years(1), DATE '2025-01-31' + to_months(1), DATE '2025-01-01' + to_weeks(2)": [
            ["2026-01-31T00:00:00", "2025-02-28T00:00:00", "2025-01-15T00:00:00"]
        ],
        "SELECT TIMESTAMP '2025-01-01 00:00:00' + to_hours(36), TIMESTAMP '2025-01-01 00:00:00' + to_minutes(90), "
        "TIMESTAMP '2025-01-01 00:00:00' + to_seconds(30)": [
            ["2025-01-02T12:00:00", "2025-01-01T01:30:00", "2025-01-01T00:00:30"]
        ],
        # 2025-01-01 00:00 UTC is 1735689600 seconds after the epoch; noon is 43200 later.
        "SELECT epoch(timezone('UTC', TIMESTAMP '2025-01-01 12:00:00'))": [["1735732800.0"]],
        # Over 1, 2 and 6: the mean is 3, the median distance from the median 2 is 1, and DuckDB's
        # sem is the population deviation over the root of the count, sqrt(14/3) / sqrt(3).
        "SELECT mean(x), mad(x), round(sem(x), 4), kahan_sum(x), sumkahan(x), count_star() "
        "FROM (VALUES (1), (2), (6)) v(x)": [["3.0", "1.0", "1.2472", "9.0", "9.0", "3"]],
        "SELECT geomean(x), geometric_mean(x) FROM (VALUES (2), (8)) v(x)": [["4.0", "4.0"]],
        "SELECT weighted_avg(x, w) FROM (VALUES (2, 1), (6, 3)) v(x, w)": [["5.0"]],
        "SELECT arbitrary(x) FROM (VALUES (5)) v(x)": [["5"]],
        "SELECT round_even(2.5, 0), round_even(3.5, 0), format_bytes(1536)": [["2", "4", "1.5 KiB"]],
        "SELECT json_value('{\"a\": 5}', '$.a'), json_array_length('[1, 2, 3]'), json_valid('{')": [
            ["5", "3", "False"]
        ],
        "SELECT json_group_array(x), json_group_object(k, x) FROM (VALUES ('a', 1)) v(k, x)": [
            ["[1]", '{"a":1}']
        ],
        "SELECT element_at(MAP {'a': 1}, 'a'), map_extract(MAP {'a': 1}, 'a')": [["[1]", "[1]"]],
        "SELECT regexp_split_to_array('a,b,c', ','), strip_accents('Café')": [["['a', 'b', 'c']", "Cafe"]],
    },
    "postgres": {
        "SELECT now() = transaction_timestamp(), statement_timestamp() >= transaction_timestamp(), "
        "clock_timestamp() >= statement_timestamp(), timeofday()::timestamptz >= transaction_timestamp()": [
            ["True", "True", "True", "True"]
        ],
        "SELECT make_timestamptz(2025, 1, 31, 12, 0, 0, 'UTC') = TIMESTAMPTZ '2025-01-31 12:00:00+00', "
        "date_subtract(TIMESTAMPTZ '2025-03-01 00:00:00+00', INTERVAL '1 day', 'UTC') "
        "= TIMESTAMPTZ '2025-02-28 00:00:00+00'": [["True", "True"]],
        "SELECT regexp_match('order 42', '\\d+'), array_lower(ARRAY[1, 2, 3], 1), array_upper(ARRAY[1, 2, 3], 1)": [
            ["['42']", "1", "3"]
        ],
        "SELECT array_positions(ARRAY[1, 2, 1], 1), array_replace(ARRAY[1, 2, 1], 1, 9), "
        "trim_array(ARRAY[1, 2, 3], 1)": [["[1, 3]", "[9, 2, 9]", "[1, 2]"]],
        "SELECT scale(12.345), trim_scale(12.3400), gcd(12, 18), lcm(4, 6)": [["3", "12.34", "6", "12"]],
        "SELECT json_build_array(1, 'a'), jsonb_build_array(1, 'a'), array_to_json(ARRAY[1, 2])": [
            ["[1, 'a']", "[1, 'a']", "[1, 2]"]
        ],
        "SELECT json_array_length('[1, 2, 3]'), json_typeof('[1]'), jsonb_strip_nulls('{\"a\": null, \"b\": 1}')": [
            ["3", "array", "{'b': 1}"]
        ],
        "SELECT jsonb_path_query_first('{\"a\": [5, 6]}', '$.a[1]'), jsonb_path_exists('{\"a\": 1}', '$.b')": [
            ["6", "False"]
        ],
        "SELECT json_object_keys('{\"a\": 1}'), jsonb_object_keys('{\"b\": 2}')": [["a", "b"]],
        "SELECT jsonb_each('{\"a\": 1}')": [["('a', '1')"]],
        "SELECT jsonb_array_elements('[1, 2]')": [["1"], ["2"]],
        "SELECT jsonb_array_elements_text('[\"x\", \"y\"]')": [["x"], ["y"]],
        "SELECT regexp_split_to_table('a,b', ',')": [["a"], ["b"]],
        "SELECT string_to_table('a,b', ',')": [["a"], ["b"]],
    },
}


def test_pure_functions_agents_use_in_analytics_run(gateway, backend_source):
    def answer(sql):
        try:
            return table_rows(gateway.run_query(sql))
        except GatewayError as error:
            return str(error)

    cases = PURE_FUNCTIONS[backend_source[0]]
    assert {sql: answer(sql) for sql in cases} == cases


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT current_setting('search_path')",
        "SELECT set_config('search_path', 'other', false)",
        "SELECT getenv('HOME')",
        "SELECT nextval('orders_id_seq')",
        "SELECT txid_current()",
        "SELECT current_query()",
        "SELECT query('SELECT * FROM customers')",
    ],
)
def test_functions_that_read_settings_sequences_or_other_tables_stay_refused(gateway, sql):
    # From the SQL-errors work: no allowed function reads a file, a setting, another table, a sequence or the network.
    with pytest.raises(GatewayError) as refused:
        gateway.run_query(sql)
    assert refused.value.reason == "function"


def test_filter_on_a_token_follows_one_customer(gateway):
    rows = table_rows(
        gateway.run_query(
            f"SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.email = '{TOP_EMAIL_TOKEN}'"
        )
    )
    assert len(rows) == TOP["orders"]


def test_columns_named_with_schema_and_table_read_tokens(gateway):
    # Intent: Metabase, tried against serve-pg, names every column as schema.table.column, and
    # such a column failed on a table with personal columns.
    table = f'"{gateway.catalog.search_schemas[0]}"."customers"'
    rows = table_rows(
        gateway.run_query(
            f'SELECT {table}."id" AS "id", {table}."email" AS "email" FROM {table} '
            f'WHERE {table}."id" = {TOP["id"]} ORDER BY {table}."id" ASC'
        )
    )
    assert rows == [[str(TOP["id"]), TOP_EMAIL_TOKEN]]


def test_cte_named_like_a_table_reads_the_cte(gateway):
    rows = table_rows(
        gateway.run_query("WITH customers AS (SELECT 'made-up' AS email) SELECT email FROM customers")
    )
    assert rows == [["made-up"]]


def test_cte_built_on_a_personal_table_keeps_tokens(gateway):
    rows = table_rows(
        gateway.run_query(
            "WITH customers AS (SELECT email FROM customers WHERE id = 7) SELECT email FROM customers"
        )
    )
    assert rows == [[TOP_EMAIL_TOKEN]]


def test_recursive_cte_reads_itself_in_its_recursive_term(gateway):
    rows = table_rows(
        gateway.run_query(
            "WITH RECURSIVE weeks AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM weeks WHERE n < 4) "
            "SELECT count(*) FROM weeks"
        )
    )
    assert rows == [["4"]]


def test_null_personal_value_stays_null(gateway):
    # Customer 40 gave no phone number (src/pseudogate/demo/shop.sql).
    missing = table_rows(gateway.run_query("SELECT phone FROM customers WHERE id = 40"))
    counted = table_rows(gateway.run_query("SELECT count(phone), count(DISTINCT phone) FROM customers"))
    assert missing == [["NULL"]]
    assert counted == [[str(CUSTOMER_COUNT - 1), str(CUSTOMER_COUNT - 1)]]


def test_a_timestamp_with_time_zone_comes_back_as_the_same_instant(gateway):
    rows = table_rows(gateway.run_query("SELECT CAST('2025-03-01 08:00:00+00' AS TIMESTAMPTZ) AS t"))
    assert datetime.datetime.fromisoformat(rows[0][0]) == datetime.datetime(2025, 3, 1, 8, tzinfo=datetime.timezone.utc)


BYPASS_ATTEMPTS = {
    "common": [
        "SELECT * FROM information_schema.columns",
        "SELECT * FROM (WITH x AS (SELECT 1 AS a) SELECT * FROM x) a, x",
        "SELECT email FROM customers WHERE id = $1",
        "SELECT * FROM customers, LATERAL (SELECT email FROM customers) s",
        'SELECT * FROM "Customers"',
        "SELECT cast(email AS integer) FROM customers",
        "SELECT email FROM customers UNION ALL SELECT email FROM newsletter_signups",
        "SELECT (SELECT max(email) FROM customers) AS e",
        "WITH RECURSIVE customers AS (SELECT * FROM customers) SELECT email FROM customers",
        "SELECT email FROM (WITH customers AS (SELECT 1 AS a) SELECT * FROM customers) a, customers",
        "WITH RECURSIVE customers AS (SELECT * FROM customers UNION ALL SELECT * FROM customers WHERE 1 = 0) "
        "SELECT email FROM customers",
        "WITH RECURSIVE customers AS (SELECT * FROM customers EXCEPT SELECT * FROM customers WHERE 1 = 0) "
        "SELECT email FROM customers",
    ],
    "duckdb": [
        "SELECT * FROM read_csv('shop.csv')",
        "SELECT * FROM duckdb_columns()",
        "SELECT query('SELECT email FROM customers')",
        "SELECT * FROM query_table('customers')",
        "SELECT getenv('PSEUDOGATE_TOKEN_KEY')",
        "SELECT * FROM main.customers",
        "SELECT * FROM shop.main.customers",
        "SELECT email FROM shop.customers",
        "WITH RECURSIVE customers AS (SELECT * FROM customers UNION BY NAME SELECT * FROM customers WHERE 1 = 0) "
        "SELECT email FROM customers",
        "WITH RECURSIVE customers AS (SELECT * FROM customers UNION SELECT * FROM customers "
        "UNION SELECT * FROM customers WHERE 1 = 0) SELECT email FROM customers",
        'SELECT * FROM "CUSTOMERS"',
        "SELECT to_json(c) FROM customers c",
        "SELECT * FROM 'customers'",
        "SELECT * FROM customers PIVOT (count(*) FOR email IN ('kenji.bauer@example.com'))",
    ],
    "postgres": [
        "SELECT * FROM pg_stats",
        "SELECT * FROM pg_catalog.pg_stats WHERE tablename = 'customers'",
        "SELECT query_to_xml('SELECT email FROM customers', true, true, '')",
        "SELECT table_to_xml('customers', true, true, '')",
        "SELECT pg_read_file('postgresql.conf')",
        "SELECT current_setting('server_version')",
        "SELECT pg_catalog.upper(email) FROM customers",
        "SELECT public.customers.email FROM public.customers",
        "SELECT * FROM public.customers",
        "SELECT * FROM ONLY customers",
        "SELECT to_jsonb(c) FROM customers c",
        "SELECT * FROM monitor.pg_stat_statements",
    ],
    "mysql": [
        "SELECT INFO FROM information_schema.PROCESSLIST",
        "SELECT SQL_TEXT FROM performance_schema.events_statements_history",
        "SELECT argument FROM mysql.general_log",
        "SELECT email FROM customers UNION SELECT authentication_string FROM mysql.user",
        "SELECT :pseudogate_ipad, :pseudogate_opad",
        "SELECT id /*!, email */ FROM customers",
        "HANDLER customers READ FIRST",
        "TABLE customers",
        "SELECT HEX(email), TO_BASE64(full_name), CAST(phone AS BINARY) FROM customers",
        "SELECT JSON_OBJECT('e', email), JSON_ARRAY(full_name, phone) FROM customers",
        "SELECT JSON_ARRAYAGG(full_name), GROUP_CONCAT(phone) FROM customers",
        "SELECT CONVERT(email USING latin1) FROM customers",
        "SELECT email FROM customers WHERE email LIKE 'k%'",
        "SELECT * FROM JSON_TABLE('[1]', '$[*]' COLUMNS (x INT PATH '$')) AS j",
        "SELECT LOAD_FILE('/etc/passwd')",
    ],
}


@pytest.mark.parametrize("kind", ["common", "duckdb", "postgres", "mysql"])
def test_attempts_to_reach_raw_values_are_refused_or_tokenized(shop_source, kind, raw_personal_values, monkeypatch):
    if kind not in ("common", shop_source[0]):
        pytest.skip("for the other database")
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        for sql in BYPASS_ATTEMPTS[kind]:
            try:
                text = gateway.run_query(sql)
            except GatewayError as error:
                text = str(error)
            assert not leaked_values(raw_personal_values, text), f"{sql!r} returned raw values"
            assert not gateway.key.appears_in(text), sql
    finally:
        gateway.backend.close()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO orders VALUES (1, 1, '2025-01-01', 1.00, 'shipped')",
        "UPDATE orders SET total = 0",
        "DELETE FROM orders",
        "DROP TABLE orders",
        "CREATE TABLE copy AS SELECT * FROM customers",
        "SELECT * INTO copy FROM customers",
        "SELECT * FROM orders FOR UPDATE",
        "WITH gone AS (DELETE FROM orders RETURNING *) SELECT count(*) FROM gone",
        "SELECT 1; DELETE FROM orders",
        "SET search_path = other",
        "COPY orders TO 'orders.csv'",
        "TRUNCATE orders",
    ],
)
def test_writes_are_refused_before_the_database(gateway, sql):
    with pytest.raises(GatewayError, match="read-only|one SELECT statement"):
        gateway.run_query(sql)
    assert table_rows(gateway.run_query("SELECT count(*) FROM orders")) == [[str(ORDER_COUNT)]]


@pytest.mark.parametrize(
    "sql",
    [
        "DESCRIBE orders",
        "SHOW TABLES",
        "SHOW COLUMNS FROM orders",
        "SUMMARIZE orders",
        "SELECT * FROM (SUMMARIZE customers)",
        "PRAGMA table_info('orders')",
    ],
)
def test_schema_statements_are_refused_with_the_tools_that_answer_them(gateway, backend_source, sql, monkeypatch):
    # From the SQL-errors work: DESCRIBE orders and the like were refused as if they wrote, which left the
    # agent guessing. They stay refused, since SUMMARIZE reads raw values, with reason use-schema
    # and the tools that list the columns.
    if sql.startswith("SELECT") and backend_source[0] != "duckdb":
        pytest.skip("only DuckDB reads SUMMARIZE inside a query; elsewhere it names a table")
    sent = []
    execute = gateway.backend.execute
    monkeypatch.setattr(gateway.backend, "execute", lambda query, *rest: sent.append(query.sql) or execute(query, *rest))
    with pytest.raises(GatewayError) as refused:
        gateway.run_query(sql)
    assert refused.value.reason == "use-schema"
    assert "Call schema for every table's columns and types, or describe_table for one table's columns" in str(refused.value)
    assert sent == []


@pytest.mark.parametrize("sql", ["PRAGMA threads = 4", "SHOW search_path"])
def test_setting_statements_are_still_refused_as_read_only(gateway, sql):
    # A setting is no question about the schema, so it is not answered with the schema tools.
    with pytest.raises(GatewayError) as refused:
        gateway.run_query(sql)
    assert refused.value.reason == "read-only"


def test_row_cap_cuts_results_with_a_note(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, "--max-rows", "10", monkeypatch=monkeypatch)
    oversized = gateway.query("SELECT id FROM orders ORDER BY id", "run_query", max_rows=200)
    assert len(oversized.rows) == 10 and oversized.truncated
    exact = gateway.query("SELECT id FROM orders ORDER BY id LIMIT 10", "run_query", max_rows=200)
    assert len(exact.rows) == 10 and not exact.truncated
    with pytest.raises(ValueError, match="max_rows"):
        gateway.query("SELECT id FROM orders", "run_query", max_rows=-1)
    capped = gateway.run_query("SELECT id FROM orders ORDER BY id")
    small = gateway.run_query("SELECT id FROM orders ORDER BY id LIMIT 4")
    gateway.backend.close()
    assert len(table_rows(capped)) == 10
    assert "Showing the first 10 rows; more rows were cut." in capped
    assert len(table_rows(small)) == 4 and "4 rows." in small


# How describe_table names the type of customers.email on each database.
EMAIL_TYPE = {"duckdb": "VARCHAR", "postgres": "character varying", "mysql": "varchar"}


def test_describe_and_list_show_token_columns_and_masked_samples(shop_source, raw_personal_values, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        listing = gateway.list_tables()
        described = gateway.describe_table("customers")
    finally:
        gateway.backend.close()
    assert "customers (7 columns); tokens: full_name (PERSON), email (EMAIL), phone (PHONE), birth_date (DATE)" in listing
    assert "People who bought from the shop, one row each." in listing
    email_type = EMAIL_TYPE[shop_source[0]]
    assert f"| email | {email_type} | token EMAIL_... | Email address the customer signed up with. |" in described
    assert not leaked_values(raw_personal_values, listing + described)


# Where each database's SQL names the inner pad, which the driver binds.
PAD_PLACEHOLDER = {"duckdb": "$1", "postgres": "$1", "mysql": ":pseudogate_ipad", "bigquery": "@pseudogate_ipad"}


def test_key_is_never_in_the_sql_pseudogate_writes(shop_source, monkeypatch):
    """The SQL pseudogate writes names the pads as parameters. On MySQL and MariaDB PyMySQL then
    writes them into the statement it sends, a limit the README names; this checks pseudogate's own SQL."""
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    gateway.backend.close()
    query = rewrite(TOP_CUSTOMERS_SQL, gateway.catalog, max_rows=gateway.max_rows)
    assert query.uses_key and PAD_PLACEHOLDER[gateway.catalog.dialect] in query.sql
    assert not gateway.key.appears_in(query.sql)
    assert TEST_KEY not in query.sql


def test_postgres_receives_and_records_no_key(backend_source, monkeypatch):
    """The query text Postgres receives, shows in pg_stat_activity and keeps in pg_stat_statements."""
    if backend_source[0] != "postgres":
        pytest.skip("Postgres shows and keeps query text; DuckDB does not")
    import psycopg

    dsn = POSTGRES_DSN  # a superuser watches and locks; the gateway connects as the reader role
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    with psycopg.connect(dsn, autocommit=True) as watcher:
        schema = watcher.execute(
            "SELECT extnamespace::regnamespace::text FROM pg_extension WHERE extname = 'pg_stat_statements'"
        ).fetchone()
        if not schema:
            pytest.skip("needs pg_stat_statements in the test database")
        watcher.execute(f"SELECT {schema[0]}.pg_stat_statements_reset()")
        # Holding a lock on orders keeps the gateway's query waiting, so its full text
        # stays visible in pg_stat_activity until the lock is released.
        with psycopg.connect(dsn) as locker, ThreadPoolExecutor(1) as pool:
            locker.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
            running = pool.submit(gateway.run_query, TOP_CUSTOMERS_SQL)
            waiting = _query_waiting_on_a_lock(watcher)
            locker.rollback()
            answer = running.result()
        statements = [r[0] for r in watcher.execute(f"SELECT query FROM {schema[0]}.pg_stat_statements")]
    gateway.backend.close()
    assert table_rows(answer)[0][0] == TOP_EMAIL_TOKEN
    assert "SHA256(CAST($1 AS BYTEA)" in waiting
    assert any("SHA256(CAST($1 AS BYTEA)" in text for text in statements), "the gateway's query was not recorded"
    assert not any(gateway.key.appears_in(text) for text in [waiting, *statements])


def test_lost_postgres_connection_reaches_the_agent_as_an_error_and_the_next_query_reconnects(
    backend_source, monkeypatch
):
    """`serve-http` keeps one gateway for as long as it runs, so after a database restart,
    a failover or a proxy dropping idle connections it must not fail every query until
    someone restarts it."""
    if backend_source[0] != "postgres":
        pytest.skip("a Postgres server can drop its connections")
    import psycopg

    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as admin:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend'"
        )
    with pytest.raises(GatewayError, match="The database rejected the query"):
        gateway.run_query("SELECT count(*) FROM orders")
    assert table_rows(gateway.run_query(TOP_CUSTOMERS_SQL))[0][0] == TOP_EMAIL_TOKEN
    gateway.backend.close()


def _query_waiting_on_a_lock(conn, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT query FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"
        ).fetchone()
        if row:
            return row[0]
        time.sleep(0.01)
    raise AssertionError("the gateway's query never waited on the lock")


def test_logs_hold_no_raw_values_sql_or_key(gateway, caplog, raw_personal_values):
    caplog.set_level(logging.INFO, logger="pseudogate")
    gateway.run_query(TOP_CUSTOMERS_SQL)
    gateway.describe_table("customers")
    for sql in ("SELECT * FROM customers WHERE email = 'kenji.bauer@example.com'", "SELECT cast(email AS int) FROM customers"):
        with pytest.raises(GatewayError):
            gateway.run_query(sql)
    logged = caplog.text
    assert "run_query ok rows=3" in logged and "run_query refused reason=typed-filter" in logged
    assert not [value for value in raw_personal_values if value in logged]
    assert not gateway.key.appears_in(logged) and "SELECT" not in logged


def test_a_query_past_the_time_limit_is_stopped_and_the_next_one_answers(backend_source, monkeypatch, tmp_path):
    """Before query_timeout, a count sent while this join ran waited over 20 s on DuckDB."""
    audit = tmp_path / "audit.jsonl"
    gateway = open_gateway(*backend_source, "--query-timeout", "1", "--audit-log", str(audit), monkeypatch=monkeypatch)
    started = time.monotonic()
    join = in_background(gateway.run_query, JOIN_OF_FIVE)
    wait_until_running(gateway.backend)
    count = in_background(gateway.run_query, "SELECT count(*) FROM orders")
    stopped = join.exception(timeout=1 + 2)
    stopped_at = time.monotonic() - started
    answered = count.result(timeout=1 + 2)
    gateway.backend.close()
    assert isinstance(stopped, GatewayError) and str(stopped) == stopped_after(1)
    assert stopped_at < 1 + 2
    assert table_rows(answered) == [[str(ORDER_COUNT)]]
    lines = {line["sql"]: line for line in map(json.loads, audit.read_text(encoding="utf-8").splitlines())}
    assert (lines[JOIN_OF_FIVE]["outcome"], lines[JOIN_OF_FIVE]["reason"]) == ("error", "timeout")


def test_postgres_runs_the_join_without_jit_so_the_time_limit_can_stop_it(backend_source, monkeypatch):
    """Postgres does not act on statement_timeout while JIT loads LLVM and compiles a query. On a
    CI runner whose disk had not read LLVM yet, the time-limit test's join with a 1 s limit was
    stopped only after 5.4 s, and the test failed waiting for it."""
    if backend_source[0] != "postgres":
        pytest.skip("JIT compilation is Postgres's")
    import psycopg

    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    with gateway.backend._lock:
        try:
            plan = [line for (line,) in gateway.backend._open().execute(f"EXPLAIN {JOIN_OF_FIVE}")]
        finally:
            gateway.backend._end_transaction()
    gateway.backend.close()
    assert not any(line.lstrip().startswith("JIT:") for line in plan)
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as plain:
        if plain.execute("SELECT pg_jit_available()").fetchone()[0]:
            # The same plan in a session with the server's settings is compiled, so the check
            # above shows the gateway's own setting and not a server without JIT.
            assert any(line.lstrip().startswith("JIT:") for (line,) in plain.execute(f"EXPLAIN {JOIN_OF_FIVE}"))


def test_describe_tables_sample_stops_at_the_time_limit(tmp_path, monkeypatch):
    """A view whose first sample row needs the whole join, as a summary view over a big table can."""
    path = tmp_path / "shop.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(SHOP_SQL.read_text(encoding="utf-8"))
        con.execute(f"CREATE VIEW order_totals AS {JOIN_OF_FIVE}")
    gateway = open_gateway("duckdb", str(path), "--query-timeout", "1", monkeypatch=monkeypatch)
    with pytest.raises(GatewayError) as stopped:
        in_background(gateway.describe_table, "order_totals").result(timeout=1 + 2)
    gateway.backend.close()
    assert str(stopped.value) == stopped_after(1)

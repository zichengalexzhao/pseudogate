"""The gateway on the demo shop, on DuckDB and on Postgres.

Intent: an agent gets personal data
only as stable tokens computed in the database; joins and counts still work; typed
filters on personal columns are refused; the gateway is read-only with a row cap;
no raw value or token key reaches output, logs or query text. From the first-use
research: a date function on a token column is answered with that the column holds
tokens and what works instead, not the database's error.
"""

from __future__ import annotations

import datetime
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import (
    CUSTOMER_COUNT,
    ORDER_COUNT,
    POSTGRES_DSN,
    SIGNUPS_FROM_CUSTOMERS,
    TEST_KEY,
    TOP_CUSTOMER,
    expected_token,
    open_gateway,
    table_rows,
)

from pseudogate.gateway import GatewayError
from pseudogate.rewrite import rewrite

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
        gateway.run_query(f"SELECT upper(email) FROM customers WHERE id = {TOP['id']}")
    )
    assert rows == [[TOP_EMAIL_TOKEN.upper()]]
    whole_row = "row_to_json(c)" if backend_source[0] == "postgres" else "c"
    text = gateway.run_query(f"SELECT {whole_row} FROM customers c WHERE id = {TOP['id']}")
    assert TOP_EMAIL_TOKEN in text and TOP["email"] not in text


# Intent: a token sort, or the letters of the token, is a wrong answer, so normal mode
# refuses ORDER BY, MIN, MAX, substr and length on a token column. The test fails if
# ORDER BY email returns rows.
TOKEN_MATH = [
    ("SELECT id FROM customers ORDER BY email", "ORDER BY"),
    ("SELECT c.id FROM customers c ORDER BY c.email", "ORDER BY"),
    ("SELECT email AS e FROM customers ORDER BY e", "ORDER BY"),
    ("SELECT email FROM customers ORDER BY 1", "ORDER BY"),
    ("SELECT row_number() OVER (ORDER BY email) FROM customers", "ORDER BY"),
    ("SELECT min(email) FROM customers", "MIN"),
    ("SELECT max(email) FROM customers", "MAX"),
    ("SELECT substr(email, 1, 5) FROM customers", "substr"),
    ("SELECT substring(email, 1, 5) FROM customers", "substr"),
    ("SELECT length(email) FROM customers", "length"),
    ("SELECT char_length(email) FROM customers", "length"),
    ("SELECT left(email, 5) FROM customers", "left"),
    ("SELECT right(email, 5) FROM customers", "right"),
    ("SELECT octet_length(email) FROM customers", "octet_length"),  # Postgres only
    ("SELECT bit_length(email) FROM customers", "bit_length"),
    ("SELECT min(CASE WHEN id > 0 THEN email END) FROM customers", "MIN"),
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
    ("WITH x AS (SELECT email AS e FROM customers) SELECT min(e) FROM x", "MIN"),
    ("SELECT email FROM customers ORDER BY #1", "ORDER BY"),  # DuckDB only
]
STILL_WORKS = "Group by it, count it, or filter on a token already seen."


@pytest.mark.parametrize(("sql", "operation"), TOKEN_MATH)
def test_order_by_and_string_math_on_a_token_column_are_refused(gateway, backend_source, sql, operation):
    if "octet_length" in sql and backend_source[0] != "postgres":
        pytest.skip("octet_length is on the allow list only for Postgres")
    if "#1" in sql and backend_source[0] != "duckdb":
        pytest.skip("#1 is DuckDB's positional reference")
    with pytest.raises(GatewayError, match="email is a token") as rejected:
        gateway.run_query(sql)
    message = str(rejected.value)
    assert operation in message
    assert STILL_WORKS in message
    assert rejected.value.reason == "token-math"
    assert "EMAIL_" not in message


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
    "sql",
    [
        "SELECT year(birth_date) AS born, count(*) FROM customers GROUP BY 1",
        "SELECT extract(year FROM birth_date) FROM customers",
        "SELECT date_trunc('month', birth_date) FROM customers",
        "SELECT birth_date + INTERVAL '1 day' FROM customers",
        "SELECT CAST(birth_date AS DATE) FROM customers",
        "SELECT id FROM customers WHERE birth_date > current_date",
    ],
)
def test_date_functions_on_a_token_column_say_the_column_holds_tokens(gateway, backend_source, sql):
    # From the first-use research: year(birth_date) failed with the database's own error, which
    # quoted the rewritten SQL and gave no hint that birth_date is a token. The agent is told
    # the column holds tokens and what it can do instead.
    stored = {"duckdb": "DATE", "postgres": "date"}[backend_source[0]]
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query(sql)
    assert str(rejected.value) == (
        "The database rejected the query. birth_date comes back as a token (DATE_...), which is text, "
        f"so functions, casts, arithmetic and comparisons that need its {stored} type cannot run on it. "
        "You can select, group, join and count it, as in COUNT(DISTINCT birth_date), or compare it "
        "with = to a token from an earlier result. If the question needs the real values, tell the "
        "user that pseudogate returns birth_date only as a token."
    )


def test_a_type_error_on_a_column_that_is_not_a_token_keeps_the_database_message(gateway):
    # birth_date is a token but only counted, which works on tokens; year(city) fails because
    # city is text in the database too, so naming birth_date would mislead.
    with pytest.raises(GatewayError) as rejected:
        gateway.run_query("SELECT count(DISTINCT birth_date), year(city) FROM customers")
    assert str(rejected.value).startswith("The database rejected the query: ")
    assert "comes back as a token" not in str(rejected.value)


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
}


@pytest.mark.parametrize("kind", ["common", "duckdb", "postgres"])
def test_attempts_to_reach_raw_values_are_refused_or_tokenized(gateway, backend_source, kind, raw_personal_values):
    if kind not in ("common", backend_source[0]):
        pytest.skip("for the other database")
    for sql in BYPASS_ATTEMPTS[kind]:
        try:
            text = gateway.run_query(sql)
        except GatewayError as error:
            text = str(error)
        leaked = [value for value in raw_personal_values if value in text]
        assert not leaked, f"{sql!r} returned raw values"
        assert not gateway.key.appears_in(text), sql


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


def test_row_cap_cuts_results_with_a_note(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, "--max-rows", "10", monkeypatch=monkeypatch)
    capped = gateway.run_query("SELECT id FROM orders ORDER BY id")
    small = gateway.run_query("SELECT id FROM orders ORDER BY id LIMIT 4")
    gateway.backend.close()
    assert len(table_rows(capped)) == 10
    assert "Showing the first 10 rows; more rows were cut." in capped
    assert len(table_rows(small)) == 4 and "4 rows." in small


def test_describe_and_list_show_token_columns_and_masked_samples(gateway, raw_personal_values):
    listing = gateway.list_tables()
    described = gateway.describe_table("customers")
    assert "customers (7 columns); tokens: full_name (PERSON), email (EMAIL), phone (PHONE), birth_date (DATE)" in listing
    assert "People who bought from the shop, one row each." in listing
    assert "| email | VARCHAR | token EMAIL_... | Email address the customer signed up with. |" in described.replace(
        "character varying", "VARCHAR"
    )
    assert not [value for value in raw_personal_values if value in listing + described]


def test_key_is_never_in_the_sql_sent_to_the_database(gateway):
    query = rewrite(TOP_CUSTOMERS_SQL, gateway.catalog, max_rows=gateway.max_rows)
    placeholder = "@pseudogate_ipad" if gateway.catalog.dialect == "bigquery" else "$1"
    assert query.uses_key and placeholder in query.sql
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

"""Outside PHI mode, a token column allows only uses that need nothing but the token.

Intent, from the plan's token-functions part: a function that reads a token's characters ran on
the token, not on the stored value, and returned a wrong answer with no error. On the demo shop
in DuckDB, split_part(email, '@', 2) and regexp_extract(email, '@(.*)$', 1) returned empty text
for all 40 customers, full_name[1] returned P, string_split(full_name, ' ')[1] returned the whole
token as a first name, lower(email) returned a token that matches no other, and md5(email)
returned a hash of the token. On a token column only select, rename, GROUP BY, DISTINCT, COUNT
and COUNT(DISTINCT), joins, comparison with =, <>, IN and IS NULL against a token, COALESCE, CASE
results, ANY_VALUE and other functions that pick one stored token, list and string aggregates, a
cast to text that keeps the whole token and concatenation run; anything else is refused with
reason token-math, before the database is called, on DuckDB, Postgres, MySQL, MariaDB and
BigQuery and through serve-pg. Each refusal names the column, says the function would read the
token and not the stored value, and names what to send instead. The allowed uses return the
rows they did, and functions on columns that come back as stored are not touched. A token stays
followed where the query moves it under another name (DuckDB's COLUMNS(...), #3, a star's
RENAME or REPLACE, UNPIVOT) or compares it through ALL or SOME; a cast that cuts the token is
refused; a star's EXCLUDE list, GROUPING(), ANY (SELECT ...), and BigQuery's LIMIT and HAVING
MAX inside an aggregate keep running.
"""

from __future__ import annotations

import secrets
import shutil

import duckdb
import psycopg
import pytest
from conftest import CUSTOMER_COUNT, SIGNUPS_FROM_CUSTOMERS, TOP_CUSTOMER, expected_token, open_gateway, table_rows, watch_database
from psycopg.conninfo import make_conninfo

from pseudogate.catalog import Catalog, Column, Table
from pseudogate.gateway import GatewayError
from pseudogate.pgwire import PgServer
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite
from pseudogate.tokens import TOKEN_IN_TEXT

# Customer 8 of the demo shop, typed from src/pseudogate/demo/shop.sql.
SOFIA = {"id": 8, "email": "sofia.sato@example.org", "phone": "+1-202-555-0107"}
E7 = expected_token("EMAIL", TOP_CUSTOMER["email"])
P7 = expected_token("PHONE", TOP_CUSTOMER["phone"])
E8 = expected_token("EMAIL", SOFIA["email"])
P8 = expected_token("PHONE", SOFIA["phone"])

# The goal's queries on DuckDB, and the same reads in each other database's SQL, with the
# column each reads and the operation as the refusal names it.
READS_THE_TOKEN = {
    "duckdb": [
        ("SELECT split_part(email, '@', 2) FROM customers", "email", "split_part"),
        ("SELECT regexp_extract(email, '@(.*)$', 1) FROM customers", "email", "regexp_extract"),
        ("SELECT full_name[1] FROM customers", "full_name", "an index such as [1]"),
        ("SELECT string_split(full_name, ' ')[1] FROM customers", "full_name", "string_split"),
        ("SELECT lower(email) FROM customers", "email", "lower"),
        ("SELECT md5(email) FROM customers", "email", "md5"),
        ("SELECT min(COLUMNS('email')) FROM customers", "email", "min"),
        ("SELECT lower(#3) FROM customers", "email", "lower"),
        ("SELECT lower(e) FROM (SELECT * RENAME (email AS e) FROM customers) s", "email", "lower"),
        ("SELECT lower(city) FROM (SELECT * REPLACE (email AS city) FROM customers) s", "email", "lower"),
        ("SELECT lower(v) FROM customers UNPIVOT (v FOR k IN (email, phone))", "email", "lower"),
    ],
    "postgres": [
        ("SELECT split_part(email, '@', 2) FROM customers", "email", "split_part"),
        ("SELECT substring(email from '@(.*)$') FROM customers", "email", "substring"),
        ("SELECT (string_to_array(full_name, ' '))[1] FROM customers", "full_name", "string_to_array"),
        ("SELECT lower(email) FROM customers", "email", "lower"),
        ("SELECT md5(email) FROM customers", "email", "md5"),
        # A cast to text cuts the value to its length with no error; CHAR with no length is CHAR(1).
        ("SELECT CAST(email AS VARCHAR(5)) FROM customers", "email", "a cast to VARCHAR(5)"),
        ("SELECT email::char FROM customers", "email", "a cast to CHAR"),
    ],
    "mysql": [
        ("SELECT substring_index(email, '@', -1) FROM customers", "email", "substring_index"),
        ("SELECT regexp_substr(email, '@.*$') FROM customers", "email", "regexp_substr"),
        ("SELECT lower(email) FROM customers", "email", "lower"),
        ("SELECT md5(email) FROM customers", "email", "md5"),
        ("SELECT CAST(email AS CHAR(5)) FROM customers", "email", "a cast to CHAR(5)"),
    ],
}
# The same reads reached another way, which every database parses alike: through a wrapper and
# a name a subquery gives it, through a scalar subquery, and by an order comparison, also
# against every token a subquery returns.
READS_THE_TOKEN_ANYWHERE = [
    ("SELECT lower(e) FROM (SELECT coalesce(email, '') AS e FROM customers) s", "email", "lower"),
    ("SELECT md5((SELECT email FROM customers WHERE id = 7))", "email", "md5"),
    ("SELECT count(*) FROM customers c JOIN newsletter_signups n ON n.email < c.email", "email", "<"),
    ("SELECT id FROM customers WHERE email > 'EMAIL_0123456789abcdef'", "email", ">"),
    ("SELECT id FROM customers WHERE 'EMAIL_0123456789abcdef' > ALL (SELECT email FROM newsletter_signups)", "email", ">"),
]
DIALECT = {"duckdb": "duckdb", "postgres": "postgres", "mysql": "mysql", "mariadb": "mysql"}
SOURCES = ["duckdb", "postgres", "mysql", "mariadb"]


def reads(source: str) -> list:
    return [(source, *case) for case in READS_THE_TOKEN[DIALECT[source]] + READS_THE_TOKEN_ANYWHERE]


def assert_token_refusal(reason: str, message: str, column: str, operation: str) -> None:
    kind = {"email": "EMAIL", "full_name": "PERSON"}[column]
    assert reason == "token-math"
    assert message.startswith(
        f"{column} comes back as a token ({kind}_...), so {operation} would read the token, not the stored value, "
        "and is not run."
    )
    assert f"Send {column} as it is, GROUP BY {column}, COUNT(DISTINCT {column}), a join on {column}" in message
    # The one token in the message is the made-up example of a token from an earlier result.
    assert TOKEN_IN_TEXT.findall(message) == [f"{kind}_0123456789abcdef"]


@pytest.mark.parametrize(
    ("shop_source", "sql", "column", "operation"),
    [pytest.param(*case, id=f"{case[0]}-{case[1]}") for source in SOURCES for case in reads(source)],
    indirect=["shop_source"],
)
def test_a_function_that_reads_a_token_is_refused_before_the_database(shop_source, sql, column, operation, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        seen = watch_database(gateway, monkeypatch)
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(sql)
    finally:
        gateway.backend.close()
    assert seen == []
    assert_token_refusal(refused.value.reason, str(refused.value), column, operation)


def test_a_function_on_a_column_pseudogate_cannot_follow_is_refused(demo_duckdb, monkeypatch):
    """COLUMNS(*) over a star with EXCLUDE may stand for a token column, and pseudogate cannot tell
    which columns it reads, so lower over it is refused rather than run on tokens."""
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    try:
        seen = watch_database(gateway, monkeypatch)
        with pytest.raises(GatewayError) as refused:
            gateway.run_query("SELECT lower(COLUMNS(*)) FROM (SELECT * EXCLUDE (id) FROM customers) s")
    finally:
        gateway.backend.close()
    assert seen == []
    assert refused.value.reason == "token-math"
    assert str(refused.value) == (
        "lower on COLUMNS(*) is not run here: pseudogate cannot tell which column COLUMNS(*) stands for, and on a "
        "token column lower would read the token, not the stored value. Name the column instead."
    )


@pytest.fixture(scope="module")
def raw_counts(demo_duckdb, tmp_path_factory) -> dict[str, str]:
    """Counts over the stored values, read straight from a copy of the demo database: a token
    stands for one value, so a count over tokens must equal them."""
    # A copy, because a gateway an earlier test opened may still hold the demo file open with
    # another configuration, and DuckDB then refuses a second connection to it.
    copy = tmp_path_factory.mktemp("raw") / "shop.duckdb"
    shutil.copy(demo_duckdb, copy)
    with duckdb.connect(str(copy), read_only=True) as con:
        def one(sql: str) -> str:
            return str(con.execute(sql).fetchone()[0])

        return {
            "signups": one("SELECT count(DISTINCT email) FROM newsletter_signups"),
            "unequal": one("SELECT count(*) FROM customers c JOIN newsletter_signups n ON n.email <> c.email"),
            "no_phone": one("SELECT count(*) FROM customers WHERE phone IS NULL"),
            "signed_up": one("SELECT count(*) FROM customers WHERE email = ANY (SELECT email FROM newsletter_signups)"),
            "last_email": one("SELECT email FROM customers WHERE phone IS NULL"),
        }


def allowed(source: str, raw: dict[str, str]) -> dict[str, list[list[str]]]:
    """Each allowed use of a token column on this database, with the rows it returns."""
    no_phone = expected_token("EMAIL", raw["last_email"])
    rows = {
        "SELECT email FROM customers WHERE id = 7": [[E7]],
        "SELECT email AS contact FROM customers WHERE id = 7": [[E7]],
        "SELECT count(email), count(DISTINCT email) FROM customers": [[str(CUSTOMER_COUNT), str(CUSTOMER_COUNT)]],
        "SELECT count(*) FROM (SELECT email FROM customers GROUP BY email) g": [[str(CUSTOMER_COUNT)]],
        "SELECT count(*) FROM (SELECT DISTINCT email FROM newsletter_signups) d": [[raw["signups"]]],
        "SELECT count(*) FROM customers c JOIN newsletter_signups n ON n.email = c.email": [[str(SIGNUPS_FROM_CUSTOMERS)]],
        "SELECT count(*) FROM customers c JOIN newsletter_signups n ON n.email <> c.email": [[raw["unequal"]]],
        f"SELECT id FROM customers WHERE email = '{E7}'": [["7"]],
        f"SELECT id FROM customers WHERE email IN ('{E7}', '{E8}') ORDER BY id": [["7"], ["8"]],
        "SELECT count(*) FROM customers WHERE phone IS NULL": [[raw["no_phone"]]],
        "SELECT coalesce(phone, email) FROM customers WHERE phone IS NULL": [[no_phone]],
        "SELECT CASE WHEN id = 7 THEN email ELSE phone END FROM customers WHERE id IN (7, 8) ORDER BY id": [[E7], [P8]],
        "SELECT concat(email, ' / ', phone) FROM customers WHERE id = 7": [[f"{E7} / {P7}"]],
        "SELECT prev FROM (SELECT id, lag(email) OVER (ORDER BY id) AS prev FROM customers) t WHERE id = 8": [[E7]],
        "SELECT count(*) FROM customers WHERE email = ANY (SELECT email FROM newsletter_signups)": [[raw["signed_up"]]],
    }
    if source == "mysql" or source == "mariadb":
        rows["SELECT CAST(email AS CHAR), CAST(email AS CHAR(255)) FROM customers WHERE id = 7"] = [[E7, E7]]
        rows["SELECT group_concat(email ORDER BY id SEPARATOR ',') FROM customers WHERE id IN (7, 8)"] = [[f"{E7},{E8}"]]
    else:
        rows["SELECT CAST(email AS VARCHAR), CAST(email AS VARCHAR(255)) FROM customers WHERE id = 7"] = [[E7, E7]]
        rows["SELECT email || ' / ' || phone FROM customers WHERE id = 7"] = [[f"{E7} / {P7}"]]
        rows["SELECT string_agg(email, ',' ORDER BY id) FROM customers WHERE id IN (7, 8)"] = [[f"{E7},{E8}"]]
    if source != "mariadb":  # MariaDB 10.6 has no ANY_VALUE
        rows["SELECT any_value(email) FROM customers WHERE id = 7"] = [[E7]]
    if source == "duckdb" or source == "postgres":
        grouping = "SELECT GROUPING(email) AS g, count(*) FROM customers WHERE id = 7 GROUP BY ROLLUP (email) ORDER BY g"
        rows[grouping] = [["0", "1"], ["1", "1"]]
    if source == "duckdb":
        rows["SELECT id FROM (SELECT * EXCLUDE (email) FROM customers) s WHERE id = 7"] = [["7"]]
        rows["SELECT v FROM customers UNPIVOT (v FOR k IN (email, phone)) WHERE id = 7 ORDER BY k"] = [[E7], [P7]]
        # DuckDB ignores a text type's length, so the cast keeps the whole token.
        rows["SELECT CAST(email AS VARCHAR(5)) FROM customers WHERE id = 7"] = [[E7]]
    return rows


# Lists come back in each database's own form, so these check only that both tokens are in it.
LISTS = {
    "duckdb": "SELECT list(email ORDER BY id) FROM customers WHERE id IN (7, 8)",
    "postgres": "SELECT array_agg(email ORDER BY id) FROM customers WHERE id IN (7, 8)",
    "mysql": "SELECT json_arrayagg(email) FROM customers WHERE id IN (7, 8)",
    "mariadb": "SELECT json_arrayagg(email) FROM customers WHERE id IN (7, 8)",
}


@pytest.mark.parametrize("shop_source", SOURCES, indirect=True)
def test_allowed_uses_of_a_token_column_return_their_rows(shop_source, request, raw_counts, monkeypatch):
    source = request.node.callspec.params["shop_source"]
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        answers = {sql: table_rows(gateway.run_query(sql)) for sql in allowed(source, raw_counts)}
        listed = table_rows(gateway.run_query(LISTS[source]))
    finally:
        gateway.backend.close()
    assert answers == allowed(source, raw_counts)
    assert len(listed) == 1 and E7 in listed[0][0] and E8 in listed[0][0]


@pytest.mark.parametrize("shop_source", SOURCES, indirect=True)
def test_functions_on_a_column_that_comes_back_as_stored_still_run(shop_source, request, monkeypatch):
    source = request.node.callspec.params["shop_source"]
    cut = "substring_index(city, 'l', 1)" if DIALECT[source] == "mysql" else "split_part(city, 'l', 1)"
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        rows = table_rows(gateway.run_query(f"SELECT lower(city), upper(city), length(city), {cut} FROM customers WHERE id = 7"))
    finally:
        gateway.backend.close()
    city = TOP_CUSTOMER["city"]  # Milltown
    assert rows == [[city.lower(), city.upper(), str(len(city)), "Mi"]]


@pytest.mark.parametrize("shop_source", SOURCES, indirect=True)
def test_serve_pg_refuses_a_token_function_and_serves_the_token(shop_source, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    seen = watch_database(gateway, monkeypatch)
    password = secrets.token_urlsafe(24)
    server = PgServer(gateway, password=password, port=0)
    server.start()
    try:
        conninfo = make_conninfo(host=server.host, port=server.port, user="agent", password=password, connect_timeout=5)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            with pytest.raises(psycopg.Error) as refused:
                conn.execute("SELECT lower(email) FROM customers")
            refused_sent = list(seen)
            served = conn.execute("SELECT email FROM customers WHERE id = 7").fetchall()
    finally:
        server.close()
        gateway.backend.close()
    assert refused_sent == []
    assert refused.value.sqlstate == "0A000"
    assert_token_refusal("token-math", refused.value.diag.message_primary, "email", "lower")
    assert served == [(E7,)]


BIGQUERY_SHOP = Catalog(
    "bigquery",
    [
        Table("shop", "customers", [
            Column("id", "INT64"), Column("full_name", "STRING", kind="PERSON"), Column("email", "STRING", kind="EMAIL"),
            Column("phone", "STRING", kind="PHONE"), Column("city", "STRING"),
        ], database="demo-project"),
    ],
    search_schemas=["shop"],
    database="demo-project",
)  # fmt: skip


@pytest.mark.parametrize(
    ("sql", "column", "operation"),
    [
        ("SELECT SPLIT(email, '@')[OFFSET(1)] FROM customers", "email", "SPLIT"),
        ("SELECT REGEXP_EXTRACT(email, r'@(.*)$') FROM customers", "email", "REGEXP_EXTRACT"),
        ("SELECT SPLIT(full_name, ' ')[SAFE_OFFSET(0)] FROM customers", "full_name", "SPLIT"),
        ("SELECT LOWER(email) FROM customers", "email", "LOWER"),
        # sqlglot reads TO_HEX(MD5(x)) as one node, which the refusal names as written from its start.
        ("SELECT TO_HEX(MD5(email)) FROM customers", "email", "TO_HEX"),
        ("SELECT ANY_VALUE(id HAVING MAX email) FROM customers", "email", "HAVING MAX"),
        ("SELECT CAST(email AS STRING(5)) FROM customers", "email", "a cast to STRING(5)"),
    ],
)
def test_bigquery_functions_that_read_a_token_are_refused(sql, column, operation):
    """A refusal in the rewrite comes before any BigQuery job, so no stand-in backend is needed."""
    with pytest.raises(Refused) as refused:
        rewrite(sql, BIGQUERY_SHOP, max_rows=10)
    assert_token_refusal(refused.value.reason, refused.value.message, column, operation)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT CAST(email AS STRING), SAFE_CAST(phone AS STRING), CAST(email AS STRING(100)) FROM customers",
        "SELECT STRING_AGG(email, ','), ARRAY_AGG(email), ANY_VALUE(email) FROM customers",
        "SELECT ARRAY_AGG(email ORDER BY id LIMIT 5), ANY_VALUE(email HAVING MAX id) FROM customers",
        "SELECT * EXCEPT (email) FROM customers",
        "SELECT IFNULL(phone, email), CONCAT(email, ' / ', phone) FROM customers",
        "SELECT COUNT(DISTINCT email), APPROX_COUNT_DISTINCT(email) FROM customers",
        "SELECT id FROM customers WHERE email IN UNNEST(['EMAIL_0123456789abcdef'])",
        "SELECT LOWER(city), SPLIT(city, 'l')[OFFSET(0)] FROM customers",
    ],
)
def test_bigquery_uses_that_need_only_the_token_are_rewritten(sql):
    assert rewrite(sql, BIGQUERY_SHOP, max_rows=10).sql


POSTGRES_SHOP = Catalog(
    "postgres",
    [
        Table("shop", "customers", [
            Column("id", "integer"), Column("email", "text", kind="EMAIL"), Column("city", "text"),
        ]),
    ],
    search_schemas=["shop"],
)  # fmt: skip


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM customers WHERE city <> ALL (ARRAY['x'])",
        "SELECT id FROM customers WHERE city = SOME (ARRAY['x', 'y'])",
        "SELECT id FROM customers WHERE id > ALL (ARRAY[1, 2])",
        "SELECT id FROM customers WHERE email <> ALL (ARRAY['EMAIL_0123456789abcdef'])",
        "SELECT id FROM customers WHERE 'EMAIL_0123456789abcdef' <> ALL (ARRAY[email])",
    ],
)
def test_postgres_compares_with_all_or_some_over_an_array(sql):
    assert rewrite(sql, POSTGRES_SHOP, max_rows=10).sql


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT id FROM customers WHERE email > ALL (ARRAY['a'])", "typed-filter"),
        ("SELECT id FROM customers WHERE 'a' > ALL (ARRAY[email])", "typed-filter"),
        ("SELECT id FROM customers WHERE ALL(ARRAY['x'])", "function"),
        ("SELECT id FROM customers WHERE city <> ALL (ARRAY['x'], ARRAY['y'])", "function"),
        ("SELECT id FROM customers WHERE city <> ALL (pg_read_file('x'))", "function"),
    ],
)
def test_postgres_all_over_an_array_refuses_what_it_should(sql, reason):
    with pytest.raises(Refused) as refused:
        rewrite(sql, POSTGRES_SHOP, max_rows=10)
    assert refused.value.reason == reason

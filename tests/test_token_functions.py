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

A field read by name out of a whole row, as in lower(c['email']), struct_extract(c, 'email'),
(c).email or row_to_json(c)->>'email', ran on the token too: on the demo shop it returned
email_..., the lowercased token. It is now refused like lower(email) on DuckDB, Postgres and
BigQuery, also through a name a subquery or CTE gives the row or its JSON, while the same field
read on a column that comes back as stored still runs. A whole row that holds a token column is
followed like one: it can be selected, as JSON too, grouped, counted and compared with =, and
any other use, such as lower(c::text) or ORDER BY c, is refused. MySQL and MariaDB have no
whole-row reference.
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
N7 = expected_token("PERSON", TOP_CUSTOMER["full_name"])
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
        ("SELECT arg_min(id, email) FROM customers", "email", "arg_min"),
        ("SELECT arg_max(id, email) FROM customers", "email", "arg_max"),
        ("SELECT lower(#3) FROM customers", "email", "lower"),
        ("SELECT lower(e) FROM (SELECT * RENAME (email AS e) FROM customers) s", "email", "lower"),
        ("SELECT lower(city) FROM (SELECT * REPLACE (email AS city) FROM customers) s", "email", "lower"),
        ("SELECT lower(v) FROM customers UNPIVOT (v FOR k IN (email, phone))", "email", "lower"),
        # A field read by name out of a whole row is the column of that name.
        ("SELECT lower(c['email']) FROM customers c", "email", "lower"),
        ("SELECT lower(struct_extract(c, 'email')) FROM customers c", "email", "lower"),
        ("SELECT split_part(json_extract_string(to_json(c), '$.email'), '@', 2) FROM customers c", "email", "split_part"),
        ("SELECT md5(customers['email']) FROM customers", "email", "md5"),
        ("SELECT lower(r['email']) FROM (SELECT c AS r FROM customers c) s", "email", "lower"),
        ("SELECT id FROM customers c ORDER BY c['email']", "email", "ORDER BY"),
    ],
    "postgres": [
        ("SELECT split_part(email, '@', 2) FROM customers", "email", "split_part"),
        ("SELECT substring(email from '@(.*)$') FROM customers", "email", "substring"),
        ("SELECT (string_to_array(full_name, ' '))[1] FROM customers", "full_name", "string_to_array"),
        ("SELECT lower(email) FROM customers", "email", "lower"),
        ("SELECT md5(email) FROM customers", "email", "md5"),
        ("SELECT sha384(email) FROM customers", "email", "sha384"),
        # A cast to text cuts the value to its length with no error; CHAR with no length is CHAR(1).
        ("SELECT CAST(email AS VARCHAR(5)) FROM customers", "email", "a cast to VARCHAR(5)"),
        ("SELECT email::char FROM customers", "email", "a cast to CHAR"),
        ("SELECT lower(row_to_json(c)->>'email') FROM customers c", "email", "lower"),
        ("SELECT lower(to_jsonb(c)#>>'{email}') FROM customers c", "email", "lower"),
        ("SELECT lower(jsonb_extract_path_text(to_jsonb(c), 'email')) FROM customers c", "email", "lower"),
        ("SELECT lower((c.*).email) FROM customers c", "email", "lower"),
        ("WITH t AS (SELECT row_to_json(c) AS j FROM customers c) SELECT lower(j->>'email') FROM t", "email", "lower"),
        ("SELECT id FROM customers c ORDER BY (c).email", "email", "ORDER BY"),
    ],
    "mysql": [
        ("SELECT substring_index(email, '@', -1) FROM customers", "email", "substring_index"),
        ("SELECT regexp_substr(email, '@.*$') FROM customers", "email", "regexp_substr"),
        ("SELECT lower(email) FROM customers", "email", "lower"),
        ("SELECT LCASE(email) FROM customers", "email", "LCASE"),
        ("SELECT UCASE(email) FROM customers", "email", "UCASE"),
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
# Field reads out of a whole row that DuckDB and Postgres both run.
READS_A_ROW_FIELD = [
    ("SELECT lower((c).email) FROM customers c", "email", "lower"),
    ("SELECT lower(to_json(c)->>'email') FROM customers c", "email", "lower"),
]
DIALECT = {"duckdb": "duckdb", "postgres": "postgres", "mysql": "mysql", "mariadb": "mysql"}
SOURCES = ["duckdb", "postgres", "mysql", "mariadb"]
ROW_SOURCES = ["duckdb", "postgres"]  # MySQL and MariaDB have no whole-row reference


def reads(source: str) -> list:
    rows = READS_A_ROW_FIELD if source in ROW_SOURCES else []
    return [(source, *case) for case in READS_THE_TOKEN[DIALECT[source]] + READS_THE_TOKEN_ANYWHERE + rows]


def assert_token_refusal(reason: str, message: str, column: str, operation: str) -> None:
    kind = {"email": "EMAIL", "full_name": "PERSON"}[column]
    assert reason == "token-math"
    assert message.startswith(
        f"{column} comes back as a token ({kind}_...), so {operation} would read the token, not the stored value, "
        "and is not run."
    )
    if operation.upper() in {"MIN", "ARG_MIN", "ARG_MAX", "HAVING MAX"}:
        assert "Ask for a count instead." in message
    elif operation.upper() in {"MD5", "SHA384", "TO_HEX"}:
        assert "not the unkeyed digest" in message
    elif operation.upper() in {"LOWER", "LCASE", "UCASE"}:
        assert f"Select the whole {column} token instead." in message
    else:
        assert f"Send {column} as it is, GROUP BY {column}, COUNT(DISTINCT {column}), a join on {column}" in message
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


CUSTOMER_TOKENS = "full_name, email, phone and birth_date"
# Uses of a whole row that would read the tokens it holds, as the query wrote each one.
READS_A_WHOLE_ROW = {
    "duckdb": [
        ("SELECT lower(CAST(c AS VARCHAR)) FROM customers c", "lower"),
        ("SELECT id FROM customers c ORDER BY c", "ORDER BY"),
        # An output alias, or a column of another query, that shares the row's name leaves c the row.
        ("SELECT lower(CAST(c AS VARCHAR)) AS c FROM customers c", "lower"),
        ("SELECT lower(CAST(c AS VARCHAR)) FROM customers c WHERE EXISTS (SELECT 1 FROM (SELECT status AS c FROM orders) o)",
         "lower"),
    ],
    "postgres": [
        ("SELECT lower(c::text) FROM customers c", "lower"),
        ("SELECT lower(c::text) AS c FROM customers c", "lower"),
        ("SELECT lower(c::text) FROM customers c WHERE EXISTS (SELECT 1 FROM (SELECT status AS c FROM orders) o)", "lower"),
        # A filter in a JSON path reads the values it tests, here a token's first letter.
        ("SELECT jsonb_path_query_first(to_jsonb(c), '$.email ? (@ starts with \"E\")') FROM customers c",
         "jsonb_path_query_first"),
    ],
}


def row_refusal(row: str, held: str, operation: str) -> str:
    return (
        f"{row} is a whole row that holds {held} as tokens, so {operation} would read the tokens, not the stored "
        f"values, and is not run. Send {row} as it is, or name the columns the question needs instead. If the "
        f"question needs a stored value, tell the user that pseudogate returns {held} only as tokens."
    )


@pytest.mark.parametrize(
    ("shop_source", "sql", "operation"),
    [pytest.param(source, *case, id=f"{source}-{case[0]}") for source in ROW_SOURCES for case in READS_A_WHOLE_ROW[source]],
    indirect=["shop_source"],
)
def test_a_function_on_a_whole_row_that_holds_tokens_is_refused(shop_source, sql, operation, monkeypatch):
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        seen = watch_database(gateway, monkeypatch)
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(sql)
    finally:
        gateway.backend.close()
    assert seen == []
    assert refused.value.reason == "token-math"
    assert str(refused.value) == row_refusal("c", CUSTOMER_TOKENS, operation)


def whole_rows(source: str) -> dict[str, list[list[str]]]:
    """Whole rows of the demo shop and fields read out of them, with the rows each returns."""
    city = TOP_CUSTOMER["city"]  # Milltown
    if source == "duckdb":
        return {
            "SELECT c['email'], struct_extract(c, 'phone'), (c).full_name FROM customers c WHERE id = 7": [[E7, P7, N7]],
            "SELECT to_json(c)->>'email', json_extract_string(to_json(c), '$.phone') FROM customers c WHERE id = 7": [[E7, P7]],
            "SELECT lower(c['city']), upper(to_json(c)->>'city') FROM customers c WHERE id = 7": [[city.lower(), city.upper()]],
            "SELECT count(DISTINCT c['email']) FROM customers c": [[str(CUSTOMER_COUNT)]],
            f"SELECT id FROM customers c WHERE c['email'] = '{E7}'": [["7"]],
            "SELECT r['email'] FROM (SELECT c AS r FROM customers c) s WHERE r['id'] = 7": [[E7]],
            # A whole row with no token column is not followed.
            "SELECT upper(o['status']), length(CAST(o AS VARCHAR)) > 0 FROM orders o WHERE id = 1000": [["RETURNED", "True"]],
            # A column wins over a row of the same name, as in the database.
            "SELECT upper(c) FROM (SELECT city AS c FROM customers WHERE id = 7) c": [[city.upper()]],
            "SELECT upper(city) FROM customers city WHERE id = 7": [[city.upper()]],
        }
    return {
        "SELECT (c).email, row_to_json(c)->>'phone', to_jsonb(c)->>'full_name' FROM customers c WHERE id = 7": [[E7, P7, N7]],
        "SELECT jsonb_extract_path_text(to_jsonb(c), 'email'), to_json(c)#>>'{phone}' FROM customers c WHERE id = 7": [[E7, P7]],
        "SELECT lower((c).city), upper(row_to_json(c)->>'city') FROM customers c WHERE id = 7": [[city.lower(), city.upper()]],
        "SELECT count(DISTINCT (c).email) FROM customers c": [[str(CUSTOMER_COUNT)]],
        f"SELECT id FROM customers c WHERE (c).email = '{E7}'": [["7"]],
        "SELECT j->>'email' FROM (SELECT row_to_json(c) AS j FROM customers c WHERE id = 7) s": [[E7]],
        "SELECT upper((o).status), length(o::text) > 0 FROM orders o WHERE id = 1000": [["RETURNED", "True"]],
        "SELECT upper(c) FROM (SELECT city AS c FROM customers WHERE id = 7) c": [[city.upper()]],
        "SELECT upper(city) FROM customers city WHERE id = 7": [[city.upper()]],
    }


@pytest.mark.parametrize("shop_source", ROW_SOURCES, indirect=True)
def test_whole_rows_and_fields_read_out_of_them_return_their_tokens(shop_source, request, monkeypatch):
    source = request.node.callspec.params["shop_source"]
    whole = ["SELECT c FROM customers c WHERE id = 7", "SELECT to_json(c) FROM customers c WHERE id = 7"]
    if source == "postgres":
        whole.append("SELECT row_to_json(c) FROM customers c WHERE id = 7")
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        answers = {sql: table_rows(gateway.run_query(sql)) for sql in whole_rows(source)}
        texts = [gateway.run_query(sql) for sql in whole]
    finally:
        gateway.backend.close()
    assert answers == whole_rows(source)
    for text in texts:
        assert E7 in text and P7 in text and TOP_CUSTOMER["email"] not in text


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


# A JSON object keeps the token it is given as a value, as the list above does.
JSON_OBJECTS = {
    "duckdb": "json_object('e', email)",
    "postgres": "json_build_object('e', email)",
    "mysql": "JSON_OBJECT('e', email)",
    "mariadb": "JSON_OBJECT('e', email)",
}


@pytest.mark.parametrize("shop_source", SOURCES, indirect=True)
def test_a_json_object_holding_a_token_returns_the_token_and_a_read_of_it_is_refused(shop_source, request, monkeypatch):
    source = request.node.callspec.params["shop_source"]
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        listed = table_rows(gateway.run_query(f"SELECT {JSON_OBJECTS[source]} FROM customers WHERE id = 7"))
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(f"SELECT lower({JSON_OBJECTS[source]}) FROM customers WHERE id = 7")
    finally:
        gateway.backend.close()
    assert len(listed) == 1 and E7 in listed[0][0]
    assert refused.value.reason == "token-math"
    assert "so lower would read the token" in str(refused.value)


@pytest.mark.parametrize("shop_source", SOURCES, indirect=True)
def test_a_token_used_as_a_json_object_key_is_refused_by_what_the_query_wrote(shop_source, request, monkeypatch):
    source = request.node.callspec.params["shop_source"]
    if source == "postgres":  # Postgres's builder is a plain function: a token key stays whole in the JSON
        pytest.skip("a token key stays whole in the object")
    keyed = JSON_OBJECTS[source].replace("'e', email", "email, 1")
    gateway = open_gateway(*shop_source, monkeypatch=monkeypatch)
    try:
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(f"SELECT {keyed} FROM customers WHERE id = 7")
    finally:
        gateway.backend.close()
    assert refused.value.reason == "token-math"
    assert "JSONKEYVALUE" not in str(refused.value)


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
        ("SELECT LOWER((c).email) FROM customers c", "email", "LOWER"),
        ("SELECT LOWER(JSON_VALUE(TO_JSON_STRING(c), '$.email')) FROM customers c", "email", "LOWER"),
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
        "SELECT c, TO_JSON_STRING(c), (c).email, JSON_VALUE(TO_JSON_STRING(c), '$.email') FROM customers c",
        "SELECT LOWER((c).city), LOWER(JSON_VALUE(TO_JSON_STRING(c), '$.city')) FROM customers c",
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


def test_bigquery_function_on_a_whole_row_is_refused():
    with pytest.raises(Refused) as refused:
        rewrite("SELECT LOWER(TO_JSON_STRING(c)) FROM customers c", BIGQUERY_SHOP, max_rows=10)
    assert refused.value.reason == "token-math"
    assert refused.value.message == row_refusal("c", "full_name, email and phone", "LOWER")


ONE_TOKEN_SHOP = Catalog("duckdb", [Table("main", "customers", [Column("id", "INTEGER"), Column("email", "VARCHAR", kind="EMAIL")])], ["main"])


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        (
            "SELECT lower(CAST(c AS VARCHAR)) FROM customers c",
            "c is a whole row that holds email as a token (EMAIL_...), so lower would read the token, not the stored "
            "value, and is not run. Send c as it is, or name the columns the question needs instead. If the question "
            "needs the stored value, tell the user that pseudogate returns email only as a token.",
        ),
        (
            # pseudogate cannot tell which columns a star with EXCLUDE gives the row.
            "SELECT lower(CAST(s AS VARCHAR)) FROM (SELECT * EXCLUDE (id) FROM customers) s",
            "s is a whole row that may hold a column that comes back as a token, so lower would read the token, not "
            "the stored value, and is not run. Send s as it is, or name the columns the question needs instead.",
        ),
        (
            # The refusal names the row by the name the query uses where it reads it.
            "SELECT lower(CAST(r AS VARCHAR)) FROM (SELECT c AS r FROM customers c) s",
            "r is a whole row that holds email as a token (EMAIL_...), so lower would read the token, not the stored "
            "value, and is not run. Send r as it is, or name the columns the question needs instead. If the question "
            "needs the stored value, tell the user that pseudogate returns email only as a token.",
        ),
    ],
)
def test_a_whole_row_refusal_names_the_token_columns_it_holds(sql, message):
    with pytest.raises(Refused) as refused:
        rewrite(sql, ONE_TOKEN_SHOP, max_rows=10)
    assert (refused.value.reason, refused.value.message) == ("token-math", message)


def test_mysql_reads_a_table_name_as_a_column_not_a_whole_row():
    """MySQL and MariaDB have no whole-row reference, so c in lower(c) is left to the database,
    which answers that customers has no column c."""
    catalog = Catalog("mysql", [Table("shop", "customers", [Column("id", "int"), Column("email", "text", kind="EMAIL")])], ["shop"])
    assert rewrite("SELECT lower(c) FROM customers c", catalog, max_rows=10).sql

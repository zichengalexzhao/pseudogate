"""Parts: a year or a 3-digit ZIP served beside a token when the owner lists its column under parts:.

Intent, from the plan's safe-parts part: an agent could not work out an age or group by birth
year, since birth_date comes back only as a DATE token. With customers.birth_date: year under
parts:, a query reads birth_date_year, worked out in the database: the average age on the demo
shop is the number its rows give, the part can be filtered, grouped and computed on, SELECT *
leaves it out and the token is unchanged, on DuckDB, Postgres, MySQL and MariaDB. With no part
on, schema marks birth_date part-off: and a refusal on it says how the owner turns it on, unless
the table already has a column of the part's name; with it on, the refusal names it. A zip3 part holds the first 3 ZIP digits, 000 for an area of
20,000 people or fewer as PHI mode gives, and a test against such an area is refused. PHI mode serves no part. schema, list_tables,
describe_table, pseudogate check, the audit log and serve-pg's catalog name each part; a column
added after startup gets its part.
"""

from __future__ import annotations

import json
from decimal import Decimal

import duckdb
import pytest
import yaml
from conftest import TEST_KEY, TOP_CUSTOMER, expected_token, open_gateway, table_rows
from test_catalog_reload import GRANT, as_owner
from test_check import check
from test_pg_endpoint import described_parameter_types, described_types, listed_columns, serve
from test_phi import open_clinic

from pseudogate.config import load_settings
from pseudogate.demo import CLINIC_CONFIG, DEMO_CONFIG, build_demo_duckdb
from pseudogate.gateway import GatewayError

YEAR = {"customers.birth_date": "year"}
ZIPS = {"patients.zip": "zip3", "providers.office_zip": "zip3"}
# The demo shop's customers table in shop.sql, as SELECT * returns it.
CUSTOMER_COLUMNS = ["id", "full_name", "email", "phone", "birth_date", "city", "signed_up_on"]
ORDER_COLUMNS = ["id", "customer_id", "ordered_on", "total", "status"]
TURN_ON = (
    " pseudogate serves the year of birth_date beside its token as birth_date_year when the owner adds "
    "customers.birth_date: year under parts: in pseudogate.yaml; tell the user if the question needs it."
)
USE_PART = (
    " For its year, use birth_date_year, a whole number you can filter, group and compute on, as in "
    "extract(year from current_date) - birth_date_year."
)


def with_parts(tmp_path, parts: dict[str, str], base=DEMO_CONFIG) -> str:
    """A config file: ``base``'s settings with ``parts`` added."""
    settings = yaml.safe_load(base.read_text(encoding="utf-8"))
    if "dbt_manifest" in settings:
        settings["dbt_manifest"] = str(base.parent / settings["dbt_manifest"])
    settings["parts"] = parts
    path = tmp_path / "pseudogate.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return str(path)


@pytest.fixture
def shop_with_year(shop_source, tmp_path, monkeypatch):
    gateway = open_gateway(*shop_source, "--config", with_parts(tmp_path, YEAR), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


@pytest.fixture
def duckdb_with_year(demo_duckdb, tmp_path, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), "--config", with_parts(tmp_path, YEAR), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def refusal(gateway, sql: str) -> GatewayError:
    with pytest.raises(GatewayError) as refused:
        gateway.run_query(sql)
    return refused.value


# ---- the year part ---------------------------------------------------------------------------


def test_the_average_age_is_the_number_the_demo_rows_give(shop_with_year):
    rows = table_rows(shop_with_year.run_query("SELECT avg(2026 - birth_date_year) AS age FROM customers"))
    # The 40 birth years in shop.sql sum to 78,889: 2026 - 78,889 / 40 = 53.775.
    assert Decimal(rows[0][0]) == Decimal("53.775")


def test_the_year_part_is_filtered_and_grouped_as_a_number_beside_the_unchanged_token(shop_with_year):
    grouped = shop_with_year.run_query(
        "SELECT birth_date_year, count(*) AS n FROM customers WHERE birth_date_year >= 1990 "
        "GROUP BY birth_date_year ORDER BY birth_date_year"
    )
    # The birth dates in shop.sql from 1990 on: one customer born in each of these years.
    assert table_rows(grouped) == [[year, "1"] for year in ("1992", "1993", "1994", "1995", "1999", "2003")]
    row = table_rows(shop_with_year.run_query(f"SELECT birth_date, birth_date_year FROM customers WHERE id = {TOP_CUSTOMER['id']}"))
    assert row == [[expected_token("DATE", TOP_CUSTOMER["birth_date"]), TOP_CUSTOMER["birth_date"][:4]]]


def test_select_star_leaves_the_part_out_even_when_the_query_names_it(shop_with_year):
    top = TOP_CUSTOMER["id"]
    alone = shop_with_year.run_query(f"SELECT * FROM customers WHERE id = {top} AND birth_date_year > 1900")
    joined = shop_with_year.run_query(
        f"SELECT * FROM customers c JOIN orders o ON o.customer_id = c.id WHERE c.id = {top} AND birth_date_year > 1900"
    )
    named = shop_with_year.run_query(f"SELECT *, birth_date_year FROM customers WHERE id = {top}")
    assert alone.splitlines()[0] == "| " + " | ".join(CUSTOMER_COLUMNS) + " |"
    assert joined.splitlines()[0] == "| " + " | ".join(CUSTOMER_COLUMNS + ORDER_COLUMNS) + " |"
    assert named.splitlines()[0] == "| " + " | ".join([*CUSTOMER_COLUMNS, "birth_date_year"]) + " |"
    assert table_rows(named)[0][-1] == TOP_CUSTOMER["birth_date"][:4]


def test_schema_list_tables_and_describe_table_list_the_part_beside_its_column(duckdb_with_year):
    listed = duckdb_with_year.list_tables()
    schema = duckdb_with_year.schema()
    described = duckdb_with_year.describe_table("customers")
    assert (
        "- main.customers (7 columns); tokens: full_name (PERSON), email (EMAIL), phone (PHONE), birth_date (DATE); "
        "parts: birth_date_year (year of birth_date)." in listed
    )
    assert 'birth_date date token:DATE "Date of birth.", birth_date_year integer part-of:birth_date, city varchar' in schema
    assert "part-off" not in schema
    assert (
        "| birth_date | DATE | token DATE_... | Date of birth. |\n"
        "| birth_date_year | INTEGER | year of birth_date, a whole number; read it by name, as SELECT * leaves it out | |\n"
        "| city | VARCHAR |" in described
    )


# ---- with no part listed ---------------------------------------------------------------------


def test_with_no_part_schema_marks_birth_date_and_says_how_the_owner_turns_it_on(gateway):
    # Intent: in an agent run on the demo shop, agents asked for an average age read schema and
    # stopped there, never sending the query whose refusal says a part can be turned on.
    lines = gateway.schema().splitlines()
    customers = next(line for line in lines if ".customers(" in line)
    assert 'birth_date date token:DATE part-off:birth_date_year "Date of birth."' in customers
    assert lines[-1] == (
        "part-off: the owner can serve the year of a column marked part-off: beside its token, under the name the "
        "mark gives and worked out in the database, by adding the column under parts: in pseudogate.yaml, as "
        "customers.birth_date: year. It is not served now, so tell the user if the question needs it."
    )
    assert sum("part-off:" in line for line in lines[:-1]) == 1  # birth_date is the shop's one date token


def test_with_no_part_schema_marks_each_zip_token_column(clinic_duckdb, monkeypatch):
    gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, config=None)
    try:
        schema = gateway.schema()
    finally:
        gateway.backend.close()
    # clinic.sql: patients.zip is text and providers.office_zip a number, both ADDRESS tokens.
    assert "zip varchar token:ADDRESS part-off:zip_zip3," in schema
    assert "office_zip integer token:ADDRESS part-off:office_zip_zip3)" in schema
    assert schema.splitlines()[-1].startswith(
        "part-off: the owner can serve the year or first 3 ZIP digits of a column marked part-off: beside its token"
    )


def test_no_part_is_offered_under_a_name_the_table_already_has(tmp_path, monkeypatch):
    # From review: a part whose name the table already has is never served, as pseudogate check
    # tells the owner, so neither schema nor a refusal may say the owner can turn it on.
    source = build_demo_duckdb(tmp_path / "shop.duckdb")
    with duckdb.connect(str(source)) as con:
        con.execute("ALTER TABLE customers ADD COLUMN birth_date_year INTEGER")
    gateway = open_gateway("duckdb", str(source), monkeypatch=monkeypatch)
    try:
        schema = gateway.schema()
        refused = refusal(gateway, "SELECT year(birth_date) FROM customers")
    finally:
        gateway.backend.close()
    assert 'birth_date date token:DATE "Date of birth."' in schema
    assert "part-off" not in schema
    assert str(refused).endswith("tell the user that pseudogate returns birth_date only as a token.")


# ---- refusals --------------------------------------------------------------------------------

REFUSED_ON_BIRTH_DATE = [
    ("SELECT year(birth_date) FROM customers", "token-math"),
    ("SELECT avg(date_diff('year', birth_date, current_date)) FROM customers", "token-math"),
    ("SELECT count(*) FROM customers WHERE birth_date >= DATE '1990-01-01'", "typed-filter"),
]


@pytest.mark.parametrize(("sql", "reason"), REFUSED_ON_BIRTH_DATE)
def test_with_no_part_a_refusal_on_birth_date_says_how_the_owner_turns_it_on(gateway, sql, reason):
    refused = refusal(gateway, sql)
    assert refused.reason == reason
    assert str(refused).endswith(TURN_ON)


def test_with_no_part_naming_it_is_answered_with_how_the_owner_turns_it_on(gateway):
    refused = refusal(gateway, "SELECT avg(2026 - birth_date_year) FROM customers")
    assert str(refused).startswith("The database rejected the query. Column birth_date_year is not in ")
    assert str(refused).endswith(TURN_ON)


@pytest.mark.parametrize(("sql", "reason"), REFUSED_ON_BIRTH_DATE)
def test_with_the_part_on_a_refusal_on_birth_date_names_it(duckdb_with_year, sql, reason):
    refused = refusal(duckdb_with_year, sql)
    assert refused.reason == reason
    assert str(refused).endswith(USE_PART)


def test_with_the_part_on_a_type_error_the_database_gives_names_it(duckdb_with_year):
    # An = against a token runs, so one against a date reaches the database's type error.
    refused = refusal(duckdb_with_year, "SELECT id FROM customers WHERE birth_date = current_date")
    assert str(refused).startswith("The database rejected the query. birth_date comes back as a token")
    assert str(refused).endswith(USE_PART)


@pytest.mark.parametrize("backend", ["duckdb", "postgres"])
def test_a_cte_that_reads_the_table_with_star_is_answered_with_where_to_name_the_part(
    backend, demo_duckdb, tmp_path, monkeypatch, request
):
    source = str(demo_duckdb) if backend == "duckdb" else request.getfixturevalue("postgres_demo")
    gateway = open_gateway(backend, source, "--config", with_parts(tmp_path, YEAR), monkeypatch=monkeypatch)
    schema = {"duckdb": "main", "postgres": "public"}[backend]
    try:
        refused = refusal(gateway, "WITH c AS (SELECT * FROM customers) SELECT avg(2026 - birth_date_year) FROM c")
        named = gateway.run_query("WITH c AS (SELECT *, birth_date_year FROM customers) SELECT avg(2026 - birth_date_year) AS age FROM c")
    finally:
        gateway.backend.close()
    assert str(refused) == (
        f"The database rejected the query. birth_date_year is the year of birth_date in {schema}.customers, which "
        f"only a SELECT that reads {schema}.customers and names birth_date_year has: SELECT * leaves it out, so a CTE "
        f"or subquery that selects * from {schema}.customers does not have it. Add it to that select list, as in "
        "(SELECT *, birth_date_year FROM customers)."
    )
    assert Decimal(table_rows(named)[0][0]) == Decimal("53.775")


# ---- the 3-digit ZIP part --------------------------------------------------------------------


@pytest.fixture(params=["duckdb", "postgres", "mysql", "mariadb"])
def clinic_source(request, clinic_duckdb):
    if request.param == "duckdb":
        return "duckdb", str(clinic_duckdb)
    if request.param == "postgres":
        return "postgres", request.getfixturevalue("postgres_clinic")
    return "mysql", request.getfixturevalue(f"{request.param}_clinic")


def test_a_zip_part_holds_the_first_3_digits_and_000_for_a_small_area(clinic_source, tmp_path, monkeypatch):
    config = tmp_path / "pseudogate.yaml"
    config.write_text(yaml.safe_dump({"parts": ZIPS}), encoding="utf-8")
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch, config=config)
    try:
        patients = table_rows(gateway.run_query("SELECT id, zip_zip3 FROM patients ORDER BY id"))
        providers = table_rows(gateway.run_query("SELECT id, office_zip_zip3 FROM providers ORDER BY id"))
        zip_token = table_rows(gateway.run_query("SELECT zip FROM patients WHERE id = 'PT-0001'"))
    finally:
        gateway.backend.close()
    # clinic.sql: areas 821, 059 and 202 held 20,000 people or fewer in the 2020 Census, and
    # 974, 100 and 021 more; PT-0006's 97401-2210 is a ZIP+4, PT-0008 has no ZIP, and
    # office_zip is a number, so PR-02's 2134 is ZIP 02134.
    assert patients == [
        ["PT-0001", "974"], ["PT-0002", "000"], ["PT-0003", "000"], ["PT-0004", "000"],
        ["PT-0005", "100"], ["PT-0006", "974"], ["PT-0007", "021"], ["PT-0008", "NULL"],
    ]
    assert providers == [["PR-01", "974"], ["PR-02", "021"], ["PR-03", "000"]]
    assert zip_token == [[expected_token("ADDRESS", "97405")]]


@pytest.mark.parametrize(
    ("sql", "area"),
    [
        ("SELECT count(*) FROM patients WHERE zip_zip3 = '821'", "821"),
        ("SELECT count(*) FROM patients WHERE zip_zip3 IN ('974', '059')", "059"),
        ("SELECT count(*) FROM patients WHERE zip_zip3 <> '202'", "202"),
    ],
)
def test_a_zip_part_tested_against_a_small_area_is_refused(clinic_duckdb, tmp_path, monkeypatch, sql, area):
    config = tmp_path / "pseudogate.yaml"
    config.write_text(yaml.safe_dump({"parts": ZIPS}), encoding="utf-8")
    gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, config=config)
    try:
        refused = refusal(gateway, sql)
        large = table_rows(gateway.run_query("SELECT count(*) FROM patients WHERE zip_zip3 = '974'"))
    finally:
        gateway.backend.close()
    assert refused.reason == "small-area"
    assert str(refused) == (
        f"zip_zip3 never holds '{area}': a 3-digit ZIP area that held 20,000 people or fewer in the 2020 Census "
        f"comes back as '000', so a test against '{area}' cannot pick out that area's rows. Compare zip_zip3 "
        "with '000' to count those areas together."
    )
    assert large == [["2"]]  # PT-0001 and PT-0006 in clinic.sql


# ---- PHI mode, check, config, audit, serve-pg and reloads ------------------------------------


def test_phi_mode_serves_no_part(clinic_duckdb, tmp_path, monkeypatch):
    # Each run draws stand-ins of its own, so only answers that hold none are compared whole.
    answers = []
    for config in (CLINIC_CONFIG, with_parts(tmp_path, {"patients.birth_date": "year", **ZIPS}, base=CLINIC_CONFIG)):
        gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, config=config)
        try:
            answers.append([
                gateway.list_tables(),
                gateway.schema(),
                gateway.describe_table("patients").split("Sample rows")[0],
                gateway.run_query("SELECT * FROM patients LIMIT 1").split("\n| --- ")[0],
                gateway.run_query("SELECT birth_date, zip FROM patients ORDER BY birth_date, zip"),
                str(refusal(gateway, "SELECT birth_date_year FROM patients")),
            ])
        finally:
            gateway.backend.close()
    assert answers[0] == answers[1]
    assert "parts:" not in answers[1][-1]
    assert "part-off" not in answers[1][1]


def test_check_lists_each_part_and_each_entry_that_serves_none(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    config = with_parts(tmp_path, {**YEAR, "customers.city": "year", "customers.postcode": "zip3"})
    _, out = check(capsys, "--demo", "shop", "--config", config)
    assert [line for line in out if " part: " in f" {line}"] == [
        "ok      part: main.customers.birth_date_year serves the year of birth_date, worked out in the database, to a "
        "query that names it; SELECT * leaves it out",
        "warn    part: main.customers.city is VARCHAR, and a year part needs a date or timestamp column, so it serves none",
        "warn    part: parts: customers.postcode matches no column, so it serves no part",
    ]
    _, phi_out = check(capsys, "--demo", "clinic", "--config", with_parts(tmp_path, ZIPS, base=CLINIC_CONFIG))
    assert [line for line in phi_out if " part: " in f" {line}"] == [
        "warn    part: PHI mode serves no part, so parts: is not used: its years and 3-digit ZIPs already come back in "
        "place of their columns"
    ]


def test_a_part_other_than_year_or_zip3_stops_the_config(tmp_path):
    path = tmp_path / "pseudogate.yaml"
    path.write_text("parts:\n  customers.birth_date: month\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"pseudogate.yaml: parts: customers\.birth_date must be year or zip3$"):
        load_settings(path)


def test_the_audit_line_names_each_part_the_query_reads(demo_duckdb, tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    gateway = open_gateway(
        "duckdb", str(demo_duckdb), "--config", with_parts(tmp_path, YEAR), "--audit-log", str(audit), monkeypatch=monkeypatch
    )
    try:
        gateway.run_query("SELECT avg(2026 - birth_date_year) FROM customers")
        gateway.run_query("SELECT count(*) FROM customers")
    finally:
        gateway.backend.close()
        gateway.audit.close()
    first, second = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert first["parts"] == [{"table": "main.customers", "column": "birth_date_year", "part_of": "birth_date", "part": "year"}]
    assert "parts" not in second


def test_serve_pg_lists_the_part_typed_as_it_comes_back(shop_with_year, shop_source):
    endpoint = serve(shop_with_year)
    try:
        with endpoint.connect() as conn:
            listed = listed_columns(conn, "customers")
            star = conn.execute("SELECT * FROM customers WHERE id = %s", [TOP_CUSTOMER["id"]])
            star_names = [d.name for d in star.description]
            counted = conn.execute("SELECT count(*) FROM customers WHERE birth_date_year >= %s", [1990]).fetchone()
        described = described_types(endpoint, "SELECT birth_date_year FROM customers WHERE id = $1")
        parameter = described_parameter_types(endpoint, "SELECT count(*) FROM customers WHERE birth_date_year >= $1")
    finally:
        endpoint.server.close()
    # MySQL and MariaDB results come back as PyMySQL reads them, with every integer a bigint.
    integer = "bigint" if shop_source[0] == "mysql" else "integer"
    assert [name for name, _ in listed] == [*CUSTOMER_COLUMNS, "birth_date_year"]
    assert listed[-1] == ("birth_date_year", integer)
    assert described == [("birth_date_year", {"integer": 23, "bigint": 20}[integer])]
    assert parameter == [{"integer": 23, "bigint": 20}[integer]]  # an untyped parameter takes the part's type
    assert star_names == CUSTOMER_COLUMNS
    assert counted == (6,)  # six customers in shop.sql were born in 1990 or later


def test_a_column_added_after_startup_gets_its_part(postgres_demo, tmp_path, monkeypatch):
    config = tmp_path / "pseudogate.yaml"
    config.write_text(yaml.safe_dump({"personal": {"gift_cards.issued_on": "DATE"}, "parts": {"gift_cards.issued_on": "year"}}))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = open_gateway("postgres", postgres_demo, "--config", str(config), monkeypatch=monkeypatch)
    as_owner(
        "CREATE TABLE gift_cards (id INTEGER, issued_on DATE)",
        "INSERT INTO gift_cards VALUES (1, '2024-05-17')",
        GRANT.format("gift_cards"),
    )
    try:
        gateway.refresh.reload()
        rows = table_rows(gateway.run_query("SELECT issued_on, issued_on_year FROM gift_cards"))
    finally:
        as_owner("DROP TABLE gift_cards")
        gateway.backend.close()
    assert rows == [[expected_token("DATE", "2024-05-17"), "2024"]]

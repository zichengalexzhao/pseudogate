"""Parts: a year, a 3-digit ZIP or an email domain served beside a token when the owner lists its column under parts:.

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

Intent, from the plan's safe-parts-domain part: in an agent run on the demo shop, every agent
asked how many customers have an email address at each domain gave up before sending a query,
as email comes back only as a token. With customers.email: domain, email_domain holds the
domain, and one that fewer than the configured number of different addresses in the table share comes back as other,
so the part never singles out an address at a small domain; a test against a domain the part
does not hold is refused. With no part on, schema marks each email token column part-off:.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal

import duckdb
import pytest
import yaml
from conftest import MYSQL_READER, TEST_KEY, TOP_CUSTOMER, expected_token, open_gateway, table_rows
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


def with_parts(tmp_path, parts: dict[str, str], base=DEMO_CONFIG, *, min_rows=None) -> str:
    """A config file: ``base``'s settings with ``parts`` added."""
    settings = yaml.safe_load(base.read_text(encoding="utf-8"))
    if "dbt_manifest" in settings:
        settings["dbt_manifest"] = str(base.parent / settings["dbt_manifest"])
    settings["parts"] = parts
    if min_rows is not None:
        settings["parts_min_rows"] = min_rows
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
    assert "part-off:birth_date_year" not in schema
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
        "part-off: the owner can serve the year or email domain of a column marked part-off: beside its token, under "
        "the name the mark gives and worked out in the database, by adding the column under parts: in "
        "pseudogate.yaml, as customers.birth_date: year or customers.email: domain. It is not served now, so tell "
        "the user if the question needs it."
    )
    # shop.sql: birth_date is the shop's one date token, and customers.email and
    # newsletter_signups.email its email tokens.
    tables = [re.match(r"\w+\.(\w+)\((.*)", line) for line in lines]
    marks = {table[1]: re.findall(r"part-off:(\w+)", table[2]) for table in tables if table}
    assert marks == {
        "customers": ["email_domain", "birth_date_year"], "newsletter_signups": ["email_domain"],
        "orders": [], "support_notes": [],
    }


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
        "part-off: the owner can serve the year, first 3 ZIP digits or email domain of a column marked part-off: "
        "beside its token"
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
    assert "part-off:birth_date_year" not in schema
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


# ---- the email domain part -------------------------------------------------------------------

DOMAINS = {"customers.email": "domain", "newsletter_signups.email": "domain"}


def small_domain(gateway, domain: str) -> str:
    """The refusal of a test of newsletter_signups.email_domain against a domain it does not hold."""
    table = gateway.catalog.find("newsletter_signups").display_name
    return (
        f"email_domain does not hold '{domain}': a domain that fewer than 10 different addresses in {table} share "
        f"comes back as 'other', so a test against '{domain}' cannot count its rows. Fewer than 10 different "
        "addresses there have that domain, possibly none. Compare email_domain with 'other' to count the small "
        "domains together."
    )


@pytest.fixture
def shop_with_domains(shop_source, tmp_path, monkeypatch):
    gateway = open_gateway(*shop_source, "--config", with_parts(tmp_path, DOMAINS, min_rows=10), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


@pytest.fixture
def duckdb_with_domains(demo_duckdb, tmp_path, monkeypatch):
    gateway = open_gateway("duckdb", str(demo_duckdb), "--config", with_parts(tmp_path, DOMAINS, min_rows=10), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def test_the_default_domain_part_counts_customers_and_newsletter_signups(shop_source, tmp_path, monkeypatch):
    gateway = open_gateway(*shop_source, "--config", with_parts(tmp_path, DOMAINS), monkeypatch=monkeypatch)
    try:
        customers = gateway.run_query(
            "SELECT email_domain, count(*) FROM customers GROUP BY 1 ORDER BY 1"
        )
        signups = gateway.run_query(
            "SELECT email_domain, count(*) FROM newsletter_signups GROUP BY 1 ORDER BY 1"
        )
    finally:
        gateway.backend.close()
    # All three groups in both tables meet the approved default of five distinct addresses.
    assert table_rows(customers) == [["example.com", "14"], ["example.net", "13"], ["example.org", "13"]]
    assert table_rows(signups) == [["example.com", "8"], ["example.net", "9"], ["example.org", "7"]]


def test_the_domain_part_comes_back_beside_the_unchanged_token_and_a_filter_keeps_it(shop_with_domains):
    # The filter keeps one row of example.com's 14, which still comes back as example.com: the
    # count is of the whole table's addresses.
    row = shop_with_domains.run_query(f"SELECT email, email_domain FROM customers WHERE id = {TOP_CUSTOMER['id']}")
    star = shop_with_domains.run_query(f"SELECT * FROM customers WHERE id = {TOP_CUSTOMER['id']} AND email_domain <> 'other'")
    assert table_rows(row) == [[expected_token("EMAIL", TOP_CUSTOMER["email"]), "example.com"]]
    assert star.splitlines()[0] == "| " + " | ".join(CUSTOMER_COLUMNS) + " |"


def test_the_domain_check_preserves_an_ordered_page_and_a_successful_empty_result(duckdb_with_domains):
    # The review choice adds a refusal status to the result statement, not a column or row to the reply.
    result = duckdb_with_domains.query(
        "SELECT CAST(NULL AS INT) AS note, id FROM customers WHERE email_domain = 'example.com' "
        "ORDER BY abs(id - 20), id LIMIT 3 OFFSET 1", "run_query",
    )
    # The nearest IDs at example.com are 19, 22, 16 and 25, in that order (shop.sql).
    assert result.columns == ["note", "id"]
    assert result.types == ["INTEGER", "INTEGER"]
    assert result.rows == [(None, 22), (None, 16), (None, 25)]
    empty = duckdb_with_domains.query(
        "SELECT id FROM customers WHERE id < 0 AND email_domain = 'example.com'", "run_query",
    )
    assert (empty.columns, empty.rows, empty.truncated) == (["id"], [], False)


def test_a_domain_filter_keeps_duplicate_join_column_names(shop_with_domains):
    # A check cannot rename the two id outputs of an ordinary join.
    result = shop_with_domains.query(
        "SELECT c.id, o.id FROM customers c JOIN orders o ON c.id = o.customer_id "
        "WHERE c.email_domain = 'example.com' ORDER BY o.id LIMIT 2", "run_query",
    )
    assert result.columns == ["id", "id"]
    assert result.rows == [(1, 1000), (4, 1015)]  # the first orders at that domain in shop.sql
    star = shop_with_domains.query(
        "SELECT * FROM customers c JOIN orders o ON c.id = o.customer_id "
        "WHERE c.email_domain = 'example.com' ORDER BY o.id LIMIT 2", "run_query",
    )
    assert star.columns == CUSTOMER_COLUMNS + ORDER_COLUMNS
    assert [(row[0], row[len(CUSTOMER_COLUMNS)]) for row in star.rows] == result.rows
    ordered = shop_with_domains.query(
        "SELECT c.*, abs(c.id - 20) AS proximity FROM customers c "
        "WHERE c.email_domain = 'example.com' ORDER BY proximity, c.id LIMIT 2", "run_query",
    )
    assert ordered.columns == CUSTOMER_COLUMNS + ["proximity"]
    assert [(row[0], row[-1]) for row in ordered.rows] == [(19, 1), (22, 2)]


def test_a_bare_star_never_exposes_a_domain_part_in_a_using_join(shop_with_domains):
    # The opt-in plan leaves the part out of SELECT *, even when a filter names it.
    sql = (
        "SELECT * FROM customers a JOIN (SELECT customer_id AS id, status FROM orders) b USING (id) "
        "WHERE id = 1 AND a.email_domain = 'example.com'"
    )
    if shop_with_domains.catalog.dialect in ("postgres", "mysql"):
        stopped = refusal(shop_with_domains, sql)
        assert stopped.reason == "domain-star"
        assert "List the output columns" in str(stopped)
    else:
        result = shop_with_domains.query(sql, "run_query")
        assert result.columns == CUSTOMER_COLUMNS + ["status"]
        assert result.rows[0][0] == 1


def test_a_sample_keeps_the_domains_held_by_the_whole_table(demo_duckdb, tmp_path, monkeypatch):
    # The review choice keeps native sampling but checks eligibility before it.
    sample = "customers TABLESAMPLE BERNOULLI (20 PERCENT) REPEATABLE (7)"
    with duckdb.connect(str(demo_duckdb), read_only=True) as shop:
        sampled = shop.execute(f"SELECT id, split_part(email, '@', 2) FROM {sample} ORDER BY id").fetchall()
    gateway = open_gateway("duckdb", str(demo_duckdb), "--config", with_parts(tmp_path, DOMAINS), monkeypatch=monkeypatch)
    try:
        answer = gateway.run_query(f"SELECT id, email_domain FROM {sample} ORDER BY id")
    finally:
        gateway.backend.close()
    assert 0 < sum(domain == "example.com" for _, domain in sampled) < 5
    assert table_rows(answer) == [[str(id_), domain] for id_, domain in sampled]


def test_domain_check_and_result_keep_one_snapshot_after_a_concurrent_change(postgres_demo, tmp_path, monkeypatch):
    # The review choice keeps the whole-table test and user result in one database statement.
    as_owner(
        "CREATE TABLE domain_snapshot_mail AS SELECT email FROM customers",
        GRANT.format("domain_snapshot_mail"),
    )
    try:
        gateway = open_gateway("postgres", postgres_demo, "--config", with_parts(tmp_path, {"domain_snapshot_mail.email": "domain"}),
                               monkeypatch=monkeypatch)
        try:
            execute = gateway.backend.execute
            statements = []

            def update_before_reply(query, key, max_rows):
                statements.append(query.sql)
                result = execute(query, key, max_rows)
                if len(statements) == 1:
                    as_owner("DELETE FROM domain_snapshot_mail WHERE email LIKE '%@example.com'")
                return result

            monkeypatch.setattr(gateway.backend, "execute", update_before_reply)
            answered = gateway.run_query("SELECT count(*) FROM domain_snapshot_mail WHERE email_domain = 'example.com'")
            assert table_rows(answered) == [["14"]]
            assert len(statements) == 1
            refused = refusal(gateway, "SELECT count(*) FROM domain_snapshot_mail WHERE email_domain = 'example.com'")
            assert refused.reason == "small-domain"
            assert len(statements) == 2
        finally:
            gateway.backend.close()
    finally:
        as_owner("DROP TABLE domain_snapshot_mail")


def test_a_domain_is_served_from_five_different_addresses_counted_in_lowercase(tmp_path, monkeypatch):
    source = build_demo_duckdb(tmp_path / "shop.duckdb")
    mail = (
        [f"buyer{n}@example.org" for n in range(5)]
        # Four addresses, one written twice in other case and spacing, so five rows.
        + [f"buyer{n}@example.net" for n in range(4)] + [" BUYER0@Example.NET "]
        + [None, "no address", "trailing@", '"sales@desk"@example.org']
        + [f"contact{n}@other" for n in range(10)]
        + [f"delivery note {n}@example.net" for n in range(10)]
    )
    with duckdb.connect(str(source)) as con:
        con.execute("CREATE TABLE mailing (id INTEGER, email VARCHAR)")
        con.executemany("INSERT INTO mailing VALUES (?, ?)", list(enumerate(mail)))
    config = tmp_path / "pseudogate.yaml"
    config.write_text(yaml.safe_dump({"personal": {"mailing.email": "EMAIL"}, "parts": {"mailing.email": "domain"}}))
    gateway = open_gateway("duckdb", str(source), "--config", str(config), monkeypatch=monkeypatch)
    try:
        grouped = gateway.run_query(
            "SELECT email_domain, count(*) AS n FROM mailing GROUP BY email_domain ORDER BY email_domain NULLS LAST"
        )
        first = gateway.run_query("SELECT email_domain FROM mailing WHERE id = 0")
    finally:
        gateway.backend.close()
    assert table_rows(grouped) == [["example.org", "6"], ["other", "5"], ["NULL", "23"]]
    assert table_rows(first) == [["example.org"]]


def test_duckdb_domain_label_length_counts_characters_within_each_label(tmp_path, monkeypatch):
    # The domain part only holds valid DNS-style labels, even where five addresses share a domain.
    source = build_demo_duckdb(tmp_path / "shop.duckdb")
    longest = "east-region-service-" + "é" * 43
    valid = f"accounts.{longest}.example.org"
    invalid = f"accounts.{longest}é.example.org"
    with duckdb.connect(str(source)) as con:
        con.execute("CREATE TABLE service_contacts (email VARCHAR)")
        con.executemany("INSERT INTO service_contacts VALUES (?)", [
            (f"buyer{n}@{domain}",) for domain in (valid, invalid) for n in range(5)
        ])
    config = tmp_path / "pseudogate.yaml"
    config.write_text(yaml.safe_dump({
        "personal": {"service_contacts.email": "EMAIL"}, "parts": {"service_contacts.email": "domain"},
    }))
    gateway = open_gateway("duckdb", str(source), "--config", str(config), monkeypatch=monkeypatch)
    try:
        result = gateway.query(
            "SELECT email_domain, count(*) FROM service_contacts GROUP BY 1 ORDER BY 1 NULLS LAST", "run_query",
        )
    finally:
        gateway.backend.close()
    assert result.rows == [(valid, 5), (None, 5)]


def test_a_domain_that_differs_only_in_an_accent_is_counted_apart(mysql_server, tmp_path, monkeypatch):
    # MySQL's and MariaDB's default collations compare example.org and exämple.org as equal, so a
    # count by domain under them would give exämple.org's one address the other nine's company.
    conn = mysql_server.admin()
    try:
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE pseudogate_mailing (id INTEGER PRIMARY KEY, email VARCHAR(100))")
            mail = [f"buyer{n}@example.org" for n in range(9)] + ["buyer9@exämple.org"]
            cursor.executemany("INSERT INTO pseudogate_mailing VALUES (%s, %s)", list(enumerate(mail)))
        config = tmp_path / "pseudogate.yaml"
        config.write_text(
            yaml.safe_dump({"personal": {"pseudogate_mailing.email": "EMAIL"}, "parts": {"pseudogate_mailing.email": "domain"}, "parts_min_rows": 10})
        )
        gateway = open_gateway("mysql", mysql_server.url(MYSQL_READER), "--config", str(config), monkeypatch=monkeypatch)
        try:
            rows = table_rows(gateway.run_query("SELECT DISTINCT email_domain FROM pseudogate_mailing"))
            with conn.cursor() as cursor:
                more = ["buyer9@example.org"] + [f"buyer{i}@exämple.org" for i in range(10, 20)]
                cursor.executemany("INSERT INTO pseudogate_mailing VALUES (%s, %s)", list(enumerate(more, 10)))
            grouped = table_rows(gateway.run_query(
                "SELECT email_domain, count(*) FROM pseudogate_mailing GROUP BY 1 ORDER BY 1"
            ))
            filtered = table_rows(gateway.run_query(
                "SELECT count(*) FROM pseudogate_mailing WHERE email_domain IN ('example.org', 'exämple.org') "
                "AND email_domain = 'exämple.org'"
            ))
        finally:
            gateway.backend.close()
    finally:
        with conn.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS pseudogate_mailing")
        conn.close()
    assert rows == [["other"]]
    assert grouped == [["example.org", "10"], ["exämple.org", "11"]]
    assert filtered == [["11"]]


@pytest.mark.parametrize(
    ("sql", "domain"),
    [
        ("SELECT count(*) FROM newsletter_signups WHERE email_domain = 'example.com'", "example.com"),  # 8 addresses
        ("SELECT count(*) FROM newsletter_signups WHERE email_domain = 'gmail.com'", "gmail.com"),  # none
        ("SELECT count(*) FROM newsletter_signups WHERE email_domain IN ('other', 'example.org')", "example.org"),
        ("SELECT count(*) FROM newsletter_signups WHERE email_domain <> 'example.net'", "example.net"),
        (
            "SELECT count(*) FROM customers c JOIN newsletter_signups s ON s.email = c.email "
            "WHERE c.email_domain = 'example.com' AND s.email_domain = 'example.com'",
            "example.com",
        ),
    ],
)
def test_a_domain_part_tested_against_a_domain_it_does_not_hold_is_refused(shop_with_domains, sql, domain):
    refused = refusal(shop_with_domains, sql)
    small = table_rows(shop_with_domains.run_query("SELECT count(*) FROM newsletter_signups WHERE email_domain = 'other'"))
    large = table_rows(shop_with_domains.run_query("SELECT count(*) FROM customers WHERE email_domain IN ('example.com')"))
    assert refused.reason == "small-domain"
    assert str(refused) == small_domain(shop_with_domains, domain)
    assert (small, large) == ([["24"]], [["14"]])


def test_domain_comparisons_follow_a_scoped_column_not_its_spelling(duckdb_with_domains):
    # Review: only the pass-through alias refers to the protected part; a local same-named
    # column from another relation must not inherit the newsletter's domain restrictions.
    renamed = refusal(
        duckdb_with_domains,
        "WITH signups(domain) AS (SELECT email_domain FROM newsletter_signups) "
        "SELECT count(*) FROM signups WHERE ((domain)) = ('example.com')",
    )
    unrelated = duckdb_with_domains.run_query(
        "WITH summary AS (SELECT email_domain, count(*) AS n FROM newsletter_signups GROUP BY 1) "
        "SELECT (SELECT email_domain FROM (SELECT 'example.com' AS email_domain) AS note "
        "WHERE email_domain = 'example.com'), n FROM summary"
    )
    correlated = refusal(
        duckdb_with_domains,
        "SELECT count(*) FROM newsletter_signups WHERE EXISTS "
        "(SELECT 1 FROM orders WHERE email_domain = 'example.com' AND id < 0)",
    )
    assert str(renamed) == str(correlated) == small_domain(duckdb_with_domains, "example.com")
    assert table_rows(unrelated) == [["example.com", "24"]]


def test_domain_comparisons_follow_set_operation_outputs(duckdb_with_domains):
    # The review finding: a renamed result made only of domain parts must retain their refusal rule.
    two_sources = (
        "WITH people(d) AS (SELECT email_domain FROM customers UNION ALL SELECT email_domain FROM newsletter_signups) "
        "SELECT count(*) FROM people WHERE d = "
    )
    held = duckdb_with_domains.run_query(two_sources + "'example.com'")
    assert table_rows(held) == [["14"]]
    error = refusal(duckdb_with_domains, two_sources + "'example.invalid'")
    assert error.reason == "small-domain"


def test_domain_parts_require_email_tokens_and_config_hints_qualify_ambiguous_tables(tmp_path, monkeypatch):
    # Review: the opt-in only serves the part of a protected email column, and an example
    # must not silently opt a same-named table in from another schema.
    source = build_demo_duckdb(tmp_path / "shop.duckdb")
    with duckdb.connect(str(source)) as con:
        con.execute("CREATE SCHEMA archive")
        con.execute("CREATE TABLE archive.customers AS SELECT id, email FROM customers")
    settings = yaml.safe_load(DEMO_CONFIG.read_text())
    settings.pop("dbt_manifest")
    settings["personal"].pop("*.email")
    settings["personal"].pop("customers.email")
    settings["personal"]["main.customers.email"] = "EMAIL"
    settings["public"] = ["archive.customers.email"]
    settings["parts"] = {"archive.customers.email": "domain"}
    config = tmp_path / "pseudogate.yaml"
    config.write_text(yaml.safe_dump(settings))
    gateway = open_gateway("duckdb", str(source), "--schema", "main", "--schema", "archive", "--config", str(config),
                           monkeypatch=monkeypatch)
    try:
        schema = gateway.schema()
        archive = next(line for line in schema.splitlines() if line.startswith("archive.customers("))
        assert "email_domain" not in archive
        assert "main.customers.email: domain" in schema.splitlines()[-1]
        assert "main.customers.email: domain" in str(refusal(gateway, "SELECT email_domain FROM main.customers"))
        assert "main.customers.email: domain" in str(refusal(gateway, "SELECT split_part(email, '@', 2) FROM main.customers"))
    finally:
        gateway.backend.close()


def test_a_domain_typed_with_a_capital_is_refused_with_its_lowercase(duckdb_with_domains):
    refused = refusal(duckdb_with_domains, "SELECT count(*) FROM customers WHERE email_domain = 'Example.com'")
    assert refused.reason == "small-domain"
    assert str(refused) == (
        "email_domain holds each domain in lowercase, so it never holds 'Example.com'. Compare it with 'example.com'."
    )


def test_schema_list_tables_describe_table_and_the_schema_tool_name_the_domain_part(duckdb_with_domains):
    from pseudogate.server import tool_descriptions

    schema = duckdb_with_domains.schema()
    assert (
        'email varchar token:EMAIL "Email address the customer signed up with.", email_domain varchar part-of:email, '
        "phone varchar" in schema
    )
    assert "part-off:email_domain" not in schema
    assert "parts: email_domain (email domain of email)." in duckdb_with_domains.list_tables()
    assert (
        "| email_domain | VARCHAR | email domain of email, the text after its last @ in lowercase, with other where "
        "fewer than 10 different addresses in the table share that domain; read it by name, as SELECT * leaves it out | |"
        in duckdb_with_domains.describe_table("newsletter_signups")
    )
    assert (
        "An email domain part holds other for a domain that fewer than the configured minimum of different addresses in its table share."
        in tool_descriptions(duckdb_with_domains)["schema"]
    )


SPLIT_EMAIL = "SELECT split_part(email, '@', 2) AS domain, count(*) FROM customers GROUP BY 1"


def test_with_no_part_a_refusal_on_email_says_how_the_owner_turns_the_domain_on(gateway):
    assert str(refusal(gateway, SPLIT_EMAIL)).endswith(
        " pseudogate serves the email domain of email beside its token as email_domain when the owner adds "
        "customers.email: domain under parts: in pseudogate.yaml; tell the user if the question needs it."
    )


def test_with_the_domain_part_on_a_refusal_on_email_names_it(duckdb_with_domains):
    assert str(refusal(duckdb_with_domains, SPLIT_EMAIL)).endswith(
        " For its email domain, use email_domain, lowercase text you can filter and group on; a domain that fewer "
        "than 10 different addresses in main.customers share comes back as 'other'."
    )


# ---- PHI mode, check, config, audit, serve-pg and reloads ------------------------------------


def test_phi_mode_serves_no_part(clinic_duckdb, tmp_path, monkeypatch):
    # Each run draws stand-ins of its own, so only answers that hold none are compared whole.
    answers = []
    parts = {"patients.birth_date": "year", "patients.email": "domain", **ZIPS}
    for config in (CLINIC_CONFIG, with_parts(tmp_path, parts, base=CLINIC_CONFIG)):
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
        "place of their columns, and its emails as made-up stand-ins"
    ]


def test_check_names_the_domain_part_and_a_column_that_cannot_serve_one(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    config = with_parts(tmp_path, {"customers.email": "domain", "customers.birth_date": "domain"})
    _, out = check(capsys, "--demo", "shop", "--config", config)
    assert [line for line in out if " part: " in f" {line}"] == [
        "ok      part: main.customers.email_domain serves the email domain of email, worked out in the database, to a "
        "query that names it; SELECT * leaves it out; a domain that fewer than 5 different addresses share comes "
        "back as other",
        "warn    part: main.customers.birth_date is DATE, and a domain part needs a text column, so it serves none",
    ]


def test_a_part_other_than_year_zip3_or_domain_stops_the_config(tmp_path):
    path = tmp_path / "pseudogate.yaml"
    path.write_text("parts:\n  customers.birth_date: month\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"pseudogate.yaml: parts: customers\.birth_date must be year, zip3 or domain$"):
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


def test_domain_audit_records_the_statement_that_produced_the_answer_or_refusal(demo_duckdb, tmp_path, monkeypatch):
    # The gateway evaluates the refusal inside the executed statement, not in a separate read.
    audit = tmp_path / "audit.jsonl"
    gateway = open_gateway(
        "duckdb", str(demo_duckdb), "--config", with_parts(tmp_path, DOMAINS, min_rows=10), "--audit-log", str(audit),
        monkeypatch=monkeypatch,
    )
    execute = gateway.backend.execute
    statements = []

    def observe(query, key, max_rows):
        statements.append(query.sql)
        return execute(query, key, max_rows)

    monkeypatch.setattr(gateway.backend, "execute", observe)
    try:
        gateway.run_query("SELECT count(*) FROM customers WHERE email_domain IN ('example.com', 'other')")
        refusal(gateway, "SELECT count(*) FROM newsletter_signups WHERE email_domain = 'example.com'")
    finally:
        gateway.backend.close()
        gateway.audit.close()
    first, stopped = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert first["parts"] == [{"table": "main.customers", "column": "email_domain", "part_of": "email", "part": "domain"}]
    assert stopped["reason"] == "small-domain" and stopped["rows"] is None
    assert [first["rewritten_sql"], stopped["rewritten_sql"]] == statements


def test_serve_pg_lists_the_domain_part_as_text_and_refuses_a_bound_domain_it_does_not_hold(shop_with_domains):
    import psycopg

    endpoint = serve(shop_with_domains)
    try:
        with endpoint.connect() as conn:
            listed = listed_columns(conn, "newsletter_signups")
            counted = conn.execute("SELECT count(*) FROM newsletter_signups WHERE email_domain = %s", ["other"]).fetchone()
            with pytest.raises(psycopg.Error) as refused:
                conn.execute("SELECT count(*) FROM newsletter_signups WHERE email_domain = %s", ["gmail.com"])
        # A Describe reads no rows, so it neither runs nor needs the query that reads the held domains.
        described = described_types(endpoint, "SELECT email_domain FROM newsletter_signups WHERE email_domain = 'gmail.com'")
    finally:
        endpoint.server.close()
    assert listed[-1] == ("email_domain", "text")
    assert counted == (24,)
    assert refused.value.diag.message_primary == small_domain(shop_with_domains, "gmail.com")
    assert described == [("email_domain", 25)]  # text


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


def test_lowercase_domain_alias_keeps_the_same_threshold(duckdb_with_domains):
    sql = ("WITH grouped AS (SELECT lower(email_domain) AS d FROM newsletter_signups) "
           "SELECT count(*) FROM grouped WHERE d = 'example.com'")
    assert refusal(duckdb_with_domains, sql).reason == "small-domain"

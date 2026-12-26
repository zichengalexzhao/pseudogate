"""PHI mode on the demo clinic, on DuckDB, Postgres, MySQL and MariaDB.

Intent: PHI mode is off by default and on with `phi: safe_harbor` or `--phi`. When on, each
column gets a Safe Harbor change inside the database: identifiers come back as realistic
made-up stand-ins drawn at random for the run (the same value gets the same stand-in, so joins
and counts work, and a stand-in in the agent's SQL is swapped back); dates become years; years
90 or more years back and ages over 89 are grouped; ZIP codes keep 3 digits, or 000 where
the area had 20,000 people or fewer in the 2020 Census; places, pictures and binary data are
removed; without the phi extra, text and JSON are withheld. Anything but =, IN, joins, grouping and counting on an
identifier is refused. A fixed query set returns no source value of any identifier column.
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import logging
import random
import re
import sys
import threading
from urllib.parse import urlparse

import duckdb
import pytest
from conftest import CLINIC_SCHEMA, DETECTED_FILE, TEST_KEY, table_rows

from pseudogate import phi
from pseudogate.backends import DatabaseError, DuckDBBackend
from pseudogate.catalog import Column, Table
from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG
from pseudogate.fakes import Fakes, names
from pseudogate.gateway import GatewayError
from pseudogate.tokens import TokenKey
from pseudogate.valuescan import ValueScan, read_saved

# The clock for these tests: birth years 1936 and earlier are 90 or more years back.
TODAY = datetime.date(2026, 12, 21)

# Identifier columns of the demo clinic, typed from src/pseudogate/demo/clinic.sql by the rules
# PHI mode was asked for: names, the 164.514(b)(2)(i) identifiers (an employer's name among
# them), id, *_id and keys.
IDENTIFIERS = {
    "providers": ["id", "full_name", "license_number"],
    "patients": [
        "id", "mrn", "first_name", "last_name", "full_name", "ssn", "drivers_license",
        "email", "phone", "fax", "primary_provider_id", "employer",
    ],
    "visits": ["id", "patient_id", "provider_id"],
    "coverage": ["id", "patient_id", "member_id", "policy_number", "account_number"],
    "devices": ["id", "patient_id", "udi", "serial_number"],
    "portal_logins": ["id", "patient_id", "ip_address", "login_url"],
    "transport": ["id", "patient_id", "vin", "plate"],
}
# Columns that never come back: places, pictures and binary data are removed, text and JSON withheld.
HIDDEN = {
    "patients": ["sex", "street_address", "city", "county", "photo", "intake", "notes"],
    "visits": ["diagnosis_notes"],
    "coverage": ["plan_name"],
    "transport": ["pickup_lat", "pickup_lng"],
}
# Columns whose other values must not come back whole: full dates, 5-digit ZIP codes and coordinates.
OTHER_SOURCE_COLUMNS = {
    "providers": ["office_zip"],
    "patients": ["birth_date", "death_date", "zip"],
    "visits": ["admit_date", "discharge_date"],
    "devices": ["implanted_on"],
    "portal_logins": ["logged_in_at"],
    "transport": ["trip_date", "pickup_lat", "pickup_lng"],
}
# 3-digit ZIP areas with 20,000 people or fewer in the 2020 Census, read from the DHC national
# geography file (POP100 of summary level 860, summed by prefix) when the data file was built.
SMALL_ZIP_AREAS_2020 = {
    "036", "059", "102", "202", "203", "204", "205", "369", "556",
    "692", "753", "772", "821", "823", "878", "879", "884", "893",
}
LOOSE_TOKEN = re.compile(r"[A-Z][A-Z0-9_]*_[0-9a-fA-F]{16}")


def open_clinic(backend: str, source: str, *extra: str, monkeypatch, config=CLINIC_CONFIG, finder=None, join=True):
    """A gateway on the demo clinic, without the phi extra unless ``finder`` stands in for its model."""
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.setattr("pseudogate.phitext.available", lambda: finder is not None)
    monkeypatch.setattr("pseudogate.phitext.load_finder", lambda: finder)
    args = [f"--{backend}", source, *extra]
    if config:
        args += ["--config", str(config)]
    if backend == "postgres":
        args += ["--schema", CLINIC_SCHEMA]
    args += ["--detected-file", str(DETECTED_FILE[0])]  # the value scan saves what it found
    gateway = build_gateway(parse_args(args))
    if gateway.phi:
        gateway.phi.today = lambda: TODAY
    if gateway.scan and join:
        gateway.scan.join()  # the value scan runs in the background; most tests want it finished
    return gateway


@pytest.fixture(params=["duckdb", "postgres", "mysql", "mariadb"])
def clinic_source(request, clinic_duckdb):
    """The demo clinic on each database PHI mode serves; MySQL's and MariaDB's are clinic.mysql.sql."""
    if request.param == "duckdb":
        return "duckdb", str(clinic_duckdb)
    if request.param == "postgres":
        return "postgres", request.getfixturevalue("postgres_clinic")
    return "mysql", request.getfixturevalue(f"{request.param}_clinic")


@pytest.fixture
def clinic(clinic_source, monkeypatch):
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


@pytest.fixture
def duckdb_clinic(clinic_duckdb, monkeypatch):
    gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


@pytest.fixture(scope="session")
def clinic_values(clinic_duckdb) -> dict[tuple[str, str], set[str]]:
    """Every non-null value of every column, read straight from the demo database as text.

    Read once, before any gateway holds the file open with its own settings.
    """
    found: dict[tuple[str, str], set[str]] = {}
    with duckdb.connect(str(clinic_duckdb), read_only=True) as con:
        columns = con.execute("SELECT table_name, column_name FROM information_schema.columns").fetchall()
        for table, name in columns:
            rows = con.execute(f'SELECT CAST("{name}" AS VARCHAR) FROM "{table}" WHERE "{name}" IS NOT NULL').fetchall()
            found[(table, name)] = {row[0] for row in rows}
    return found


def source_values(values, *groups: dict[str, list[str]]) -> list[str]:
    return sorted({value for columns in groups for table, names_ in columns.items() for name in names_ for value in values[(table, name)]})


def counts(text: str) -> dict[str, str]:
    return {row[0]: row[1] for row in table_rows(text)}


def columns_of(text: str) -> list[str]:
    header = next(line for line in text.splitlines() if line.startswith("| "))
    return [cell.strip() for cell in header.strip()[2:-2].split(" | ")]


# --- on and off -------------------------------------------------------------------------


def test_phi_mode_is_off_by_default(clinic_duckdb, monkeypatch):
    gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, config=None)
    rows = table_rows(gateway.run_query("SELECT age, length_of_stay_days FROM patients p JOIN visits v ON v.patient_id = p.id WHERE p.id = 'PT-0001' ORDER BY 2"))
    gateway.backend.close()
    assert gateway.phi is None
    assert rows == [["93", "3"], ["93", "6"]]


@pytest.mark.parametrize("how", ["config", "flag"])
def test_phi_mode_turns_on_with_config_or_flag(how, clinic_duckdb, tmp_path, monkeypatch):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("phi: safe_harbor\n" if how == "config" else "max_rows: 100\n", encoding="utf-8")
    extra = ["--phi"] if how == "flag" else []
    gateway = open_clinic("duckdb", str(clinic_duckdb), *extra, monkeypatch=monkeypatch, config=config)
    rows = table_rows(gateway.run_query("SELECT age FROM patients WHERE deceased"))
    gateway.backend.close()
    assert rows == [["90 or older"]]


@pytest.mark.parametrize("line", ["phi: off", 'phi: "off"'])
def test_phi_setting_accepts_off(line, clinic_duckdb, tmp_path, monkeypatch):
    config = tmp_path / "pseudogate.yaml"
    config.write_text(line + "\n", encoding="utf-8")
    off = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, config=config)
    off.backend.close()
    assert off.phi is None


def test_phi_setting_refuses_other_values(clinic_duckdb, tmp_path, monkeypatch):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("phi: hipaa\n", encoding="utf-8")
    with pytest.raises(ValueError, match="phi must be safe_harbor or off"):
        open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, config=config)


# --- what each column becomes ------------------------------------------------------------


def test_dates_come_back_as_years(clinic):
    rows = table_rows(clinic.run_query("SELECT charge, admit_date, discharge_date FROM visits ORDER BY charge"))
    assert rows == [
        ["95.00", "2026", "NULL"],
        ["180.00", "2025", "2025"],
        ["210.00", "2025", "2025"],
        ["1460.00", "2026", "2026"],
        ["1840.00", "2024", "2024"],
        ["2675.25", "2026", "2026"],
        ["5120.50", "2025", "2025"],
    ]


def test_birth_years_90_or_more_years_back_are_one_group(clinic):
    years = counts(clinic.run_query("SELECT birth_date, COUNT(*) FROM patients GROUP BY birth_date"))
    clinic.phi.today = lambda: datetime.date(2027, 1, 1)
    next_year = counts(clinic.run_query("SELECT birth_date, COUNT(*) FROM patients GROUP BY birth_date"))
    assert years == {"1936 or earlier": "2", "1937": "1", "1949": "1", "1965": "1", "1974": "1", "1981": "1", "1996": "1"}
    assert next_year["1937 or earlier"] == "3"


def test_a_year_90_or_more_years_back_is_grouped_in_every_date_column(clinic):
    # Intent: a non-birth date such as 1934-02-11 must not come back as 1934, and this test
    # fails if grouping is limited to birth_date columns. The group uses the year of the run.
    # devices.implanted_on in clinic.sql is 1934-02-11, and its change is year, not birth_year.
    # The test clock is 2026-12-21, so 1936 is the latest such year; 2027-01-01 makes it 1937.
    # Those labels are worked out from the clock, not from the code under test.
    implanted = next(
        column
        for table in clinic.catalog.tables
        if table.name == "devices"
        for column in table.columns
        if column.name == "implanted_on"
    )
    assert implanted.change == phi.YEAR
    # id is a stand-in, so the row is read with the other device dates, not filtered by id.
    shown = clinic.run_query("SELECT implanted_on FROM devices ORDER BY implanted_on")
    assert "1934" not in shown
    assert "1936 or earlier" in shown
    assert "2024" in shown
    clinic.phi.today = lambda: datetime.date(2027, 1, 1)
    later = clinic.run_query("SELECT implanted_on FROM devices ORDER BY implanted_on")
    assert "1934" not in later
    assert "1937 or earlier" in later
    assert "1936 or earlier" not in later


def test_ages_over_89_are_one_group(clinic):
    ages = counts(clinic.run_query("SELECT age, COUNT(*) FROM patients GROUP BY age"))
    assert ages == {"90 or older": "2", "89": "1", "77": "1", "61": "1", "52": "1", "45": "1", "30": "1"}


def test_columns_named_with_schema_and_table_read_their_changes(clinic):
    # Intent: BI tools such as Metabase name every column as schema.table.column, and such a
    # column failed on a table that is swapped for a subquery, as every PHI mode table is.
    # PT-0001 in clinic.sql: born 1931-05-09, age 93, died 2025-11-03.
    q = "`" if clinic.catalog.dialect == "mysql" else '"'  # MySQL reads "..." as a string
    table = f"{q}{clinic.catalog.search_schemas[0]}{q}.{q}patients{q}"
    rows = table_rows(
        clinic.run_query(
            f"SELECT {table}.{q}birth_date{q}, {table}.{q}age{q}, {table}.{q}death_date{q} FROM {table} "
            f"WHERE {table}.{q}deceased{q}"
        )
    )
    assert rows == [["1936 or earlier", "90 or older", "2025"]]


# Review finding: an age kept as an interval, such as the output of age(), is exact to the day
# and came back unchanged, so ages over 89 were not grouped.
@pytest.mark.parametrize("name", ["age", "age_at_admission"])
def test_an_age_kept_as_an_interval_is_withheld(name):
    column = Column(name, "INTERVAL")
    phi.classify([Table("main", "t", [column])], [])
    assert (column.change, column.why) == (phi.WITHHELD, phi.DATE_INTERVAL)


def test_zip_codes_keep_3_digits_or_000_for_small_areas(clinic):
    # 82190, 05901 and 20202 lie in areas 821, 059 and 202, each 20,000 people or fewer.
    patients = counts(clinic.run_query("SELECT zip, COUNT(*) FROM patients GROUP BY zip"))
    # Kept as numbers: 97405, 2134 (02134 without its leading zero) and 82190.
    offices = counts(clinic.run_query("SELECT specialty, office_zip FROM providers"))
    assert patients == {"974": "2", "000": "3", "100": "1", "021": "1", "NULL": "1"}
    assert offices == {"cardiology": "974", "family medicine": "021", "pulmonology": "000"}


def test_zip_data_file_names_its_source_and_drops_small_areas():
    text = phi.ZIP_DATA.read_text(encoding="utf-8")
    listed = {line.split(",")[0] for line in text.splitlines() if line[:1].isdigit()}
    assert "2020 Census" in text and "census.gov" in text and "scripts/build_phi_data.py" in text
    assert listed - set(phi.large_zip_areas()) == SMALL_ZIP_AREAS_2020


@pytest.mark.parametrize("table", sorted(HIDDEN))
def test_places_pictures_binary_and_text_never_come_back(clinic, table):
    shown = columns_of(clinic.run_query(f"SELECT * FROM {table}"))
    for column in HIDDEN[table]:
        with pytest.raises(GatewayError) as refused:
            clinic.run_query(f"SELECT {column} FROM {table}")
        assert refused.value.reason == "phi-hidden-column"
        assert column not in shown


def test_why_a_column_is_hidden_is_said(duckdb_clinic):
    with pytest.raises(GatewayError, match="city is removed in PHI mode: a place smaller than a state"):
        duckdb_clinic.run_query("SELECT city FROM patients")
    with pytest.raises(GatewayError, match="notes is withheld in PHI mode: text or JSON"):
        duckdb_clinic.run_query("SELECT p.notes FROM patients p")


# Names the task asked PHI mode to know, with the change each gets on a text or date column.
HEALTH_NAMES = [
    ("mrn", "VARCHAR", phi.FAKE, "MRN"),
    ("member_id", "VARCHAR", phi.FAKE, "PLAN"),
    ("subscriber_id", "VARCHAR", phi.FAKE, "PLAN"),
    ("policy_number", "VARCHAR", phi.FAKE, "PLAN"),
    ("account_number", "VARCHAR", phi.FAKE, "ACCOUNT"),
    ("license_number", "VARCHAR", phi.FAKE, "LICENSE"),
    ("vin", "VARCHAR", phi.FAKE, "VIN"),
    ("plate", "VARCHAR", phi.FAKE, "PLATE"),
    ("serial", "VARCHAR", phi.FAKE, "DEVICE"),
    ("udi", "VARCHAR", phi.FAKE, "UDI"),
    ("device_id", "VARCHAR", phi.FAKE, "DEVICE"),
    ("ip_address", "VARCHAR", phi.FAKE, "IP"),
    ("url", "VARCHAR", phi.FAKE, "URL"),
    ("fax", "VARCHAR", phi.FAKE, "FAX"),
    ("admit_date", "TIMESTAMP", phi.YEAR, None),
    ("discharge_date", "DATE", phi.YEAR, None),
    ("death_date", "DATE", phi.YEAR, None),
    ("admitted_at", "BIGINT", phi.WITHHELD, None),
    ("age", "INTEGER", phi.AGE, None),
    ("zip", "VARCHAR", phi.ZIP3, None),
    ("city", "VARCHAR", phi.REMOVED, None),
    ("county", "VARCHAR", phi.REMOVED, None),
    ("emergency_contact_name", "VARCHAR", phi.FAKE, "PERSON"),
    ("chief_complaint", "VARCHAR", phi.WITHHELD, None),
    ("guardian_name", "VARCHAR", phi.FAKE, "PERSON"),
    ("middle_initial", "VARCHAR", phi.FAKE, "FIRST_NAME"),
    ("last_initial", "VARCHAR", phi.FAKE, "LAST_NAME"),
    ("patient_initials", "VARCHAR", phi.FAKE, "PERSON"),
    ("visit_id", "INTEGER", phi.FAKE, "KEY"),
    ("checked_in", "TIME", phi.REMOVED, None),
    ("x_ray", "BLOB", phi.REMOVED, None),
    ("is_mobile", "BOOLEAN", phi.VALUE, None),
    ("charge", "DECIMAL(10,2)", phi.VALUE, None),
    # MySQL and MariaDB types, from the MySQL setup work. A YEAR column is a year of a date.
    ("birth_year", "year", phi.BIRTH_YEAR, None),
    ("death_year", "year", phi.YEAR, None),
    ("visit_count", "mediumint", phi.VALUE, None),
    ("x_ray", "mediumblob", phi.REMOVED, None),
    ("service_area", "multipolygon", phi.REMOVED, None),
]


# The ask to treat employer and company names as identifiers in PHI mode: 164.514(b)(2)(i)
# lists the identifiers of the individual's employers. A column for an employer's address,
# phone, number or key keeps the change of what it holds.
EMPLOYER_NAMES = [
    ("employer", "VARCHAR", phi.FAKE, "COMPANY"),
    ("employer_name", "VARCHAR", phi.FAKE, "COMPANY"),
    ("company", "VARCHAR", phi.FAKE, "COMPANY"),
    ("company_name", "VARCHAR", phi.FAKE, "COMPANY"),
    ("patientEmployer", "VARCHAR", phi.FAKE, "COMPANY"),
    ("employer_address", "VARCHAR", phi.REMOVED, None),
    ("employer_phone", "VARCHAR", phi.FAKE, "PHONE"),
    ("company_number", "VARCHAR", phi.FAKE, "KEY"),
    ("employer_id", "INTEGER", phi.FAKE, "KEY"),
]


@pytest.mark.parametrize(("name", "type_", "change", "kind"), HEALTH_NAMES + EMPLOYER_NAMES)
def test_column_change_follows_its_name_and_type(name, type_, change, kind):
    column = Column(name, type_)
    phi.classify([Table("main", "t", [column])], [])
    assert (column.change, column.kind) == (change, kind)


# --- stand-ins ---------------------------------------------------------------------------

SHAPES = {
    "phone": re.compile(r"[2-9]\d\d-555-01\d\d"),  # the range kept for fiction
    "fax": re.compile(r"[2-9]\d\d-555-01\d\d"),
    "email": re.compile(r"[a-z]+\.[a-z]+\d+@example\.com"),  # RFC 2606
    # Areas 000 and 666 are never assigned as SSNs; group 00 and serial 0000 are not drawn.
    "ssn": re.compile(r"(000|666)-(0[1-9]|[1-9]\d)-(?!0000)\d{4}"),
}
DOCUMENTATION_NETWORKS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")]


def test_identifiers_come_back_as_realistic_stand_ins(clinic, clinic_values):
    rows = table_rows(clinic.run_query("SELECT full_name, first_name, last_name, employer, phone, fax, email, ssn FROM patients"))
    logins = table_rows(clinic.run_query("SELECT ip_address, login_url FROM portal_logins"))
    real = source_values(clinic_values, IDENTIFIERS)
    firsts, lasts = set(names("first_names.txt")), set(names("last_names.txt"))
    for full, first, last, employer, *numbers in rows:
        assert full.split(" ")[0] in firsts and full.split(" ")[1] in lasts
        assert first in firsts and last in lasts
        assert employer == "NULL" or employer.rsplit(" ", 2)[0] in lasts  # a surname, a firm word and an ending
        for (column, shape), value in zip(SHAPES.items(), numbers):
            assert value == "NULL" or shape.fullmatch(value), column
    for ip, url in logins:
        assert any(ipaddress.ip_address(ip) in network for network in DOCUMENTATION_NETWORKS)
        assert urlparse(url).scheme == "https" and urlparse(url).hostname.endswith(".example.com")
    assert not {cell for row in rows + logins for cell in row} & set(real)


# Shapes of the other identifier kinds, as fakes.SHAPES draws them for every value of a kind.
ID_SHAPES = {
    ("patients", "mrn"): r"[1-9]\d{7}",
    ("patients", "drivers_license"): r"[A-Z][1-9]\d{6}",
    ("providers", "license_number"): r"[A-Z][1-9]\d{6}",
    ("coverage", "member_id"): r"[A-Z]{3}[1-9]\d{8}",
    ("coverage", "policy_number"): r"[A-Z]{3}[1-9]\d{8}",
    ("coverage", "account_number"): r"[1-9]\d{9}",
    ("devices", "udi"): r"\(01\)[1-9]\d{13}\(21\)[A-Z0-9]{8}",
    ("devices", "serial_number"): r"SN[A-Z0-9]{10}",
    ("transport", "vin"): r"[A-HJ-NPR-Z0-9]{17}",  # never I, O or Q
    ("transport", "plate"): r"[1-9][A-Z]{3}\d{3}",
    ("visits", "patient_id"): r"[1-9]\d{6}",
}


@pytest.mark.parametrize(("table", "column"), sorted(ID_SHAPES))
def test_other_identifiers_come_back_in_their_kinds_shape(duckdb_clinic, table, column):
    values = [row[0] for row in table_rows(duckdb_clinic.run_query(f"SELECT {column} FROM {table}"))]
    assert values and all(re.fullmatch(ID_SHAPES[(table, column)], v) for v in values if v != "NULL"), values


def test_same_value_gets_same_stand_in_and_joins_still_work(clinic):
    visits = counts(clinic.run_query("SELECT patient_id, COUNT(*) FROM visits GROUP BY patient_id"))
    patients = table_rows(clinic.run_query("SELECT id, mrn FROM patients WHERE deceased"))
    joined = table_rows(
        clinic.run_query(
            "SELECT p.mrn, COUNT(*), COUNT(DISTINCT v.provider_id) FROM patients p "
            "JOIN visits v ON v.patient_id = p.id GROUP BY p.mrn"
        )
    )
    distinct = table_rows(clinic.run_query("SELECT COUNT(DISTINCT patient_id), COUNT(DISTINCT ip_address) FROM portal_logins"))
    deceased_id, deceased_mrn = patients[0]
    assert visits[deceased_id] == "2"  # PT-0001, who died, had two visits
    assert [deceased_mrn, "2", "1"] in joined
    assert distinct == [["3", "3"]]


class Misses:
    """A stand-in for the text model that finds nothing, as the model does when it misses a name."""

    def find_batch(self, texts):
        return [[] for _ in texts]


# The ask to treat employer names as identifiers: an employer column is never left raw, even
# by a text finder that misses the name. Two clinic patients share one employer.
def test_an_employer_column_comes_back_as_company_stand_ins(clinic_source, clinic_values, monkeypatch):
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch, finder=Misses())
    if gateway.scan:
        gateway.scan.join()
    grouped = gateway.run_query("SELECT employer, COUNT(*) FROM patients GROUP BY employer")
    employers = counts(grouped)
    shared = next(name for name, count in employers.items() if count == "2")
    found = table_rows(gateway.run_query(f"SELECT COUNT(*) FROM patients WHERE employer = '{shared}'"))
    gateway.backend.close()
    assert sorted(employers.values()) == ["1", "1", "1", "2", "3"]  # 4 employers and 3 patients with none
    assert found == [["2"]]
    assert [name for name in clinic_values[("patients", "employer")] if name in grouped] == []


def test_stand_in_named_in_sql_reads_its_row(clinic):
    patient_id, mrn = table_rows(clinic.run_query("SELECT id, mrn FROM patients WHERE deceased"))[0]
    by_id = table_rows(clinic.run_query(f"SELECT mrn, birth_date FROM patients WHERE id = '{patient_id}'"))
    unquoted = table_rows(clinic.run_query(f"SELECT COUNT(*) FROM visits WHERE patient_id = {patient_id}"))
    listed = table_rows(clinic.run_query(f"SELECT COUNT(*) FROM patients WHERE mrn IN ('{mrn}', NULL) OR mrn IS NULL"))
    assert by_id == [[mrn, "1936 or earlier"]]
    assert unquoted == [["2"]]
    assert listed == [["1"]]


def test_a_new_run_draws_new_stand_ins(clinic_source, monkeypatch):
    sql = "SELECT full_name, mrn, ssn, email, phone FROM patients WHERE deceased"
    first = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    second = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    one, two = table_rows(first.run_query(sql)), table_rows(second.run_query(sql))
    first.backend.close()
    second.backend.close()
    assert one != two


# Review finding: keyed with PSEUDOGATE_TOKEN_KEY, a token that a server in normal mode showed
# for the same value matched a stand-in column through a subquery or a CTE, linking the
# stand-in to that server's exact dates and values.
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT email, birth_date FROM patients WHERE email = (SELECT '{token}')",
        "WITH shown AS (SELECT '{token}' AS e) SELECT p.email, p.birth_date FROM patients p JOIN shown ON p.email = shown.e",
    ],
)
def test_a_token_shown_in_normal_mode_matches_nothing_in_phi_mode(clinic_source, monkeypatch, tmp_path, sql):
    names_only = tmp_path / "normal-mode.yaml"
    names_only.write_text("detect: names\n", encoding="utf-8")
    normal = open_clinic(*clinic_source, monkeypatch=monkeypatch, config=names_only)
    try:
        [[token]] = table_rows(normal.run_query("SELECT email FROM patients WHERE age = 93"))
    finally:
        normal.backend.close()
    phi_mode = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    try:
        rows = table_rows(phi_mode.run_query(sql.format(token=token)))
    finally:
        phi_mode.backend.close()
    assert token.startswith("EMAIL_")
    assert rows == []


def test_stand_in_is_drawn_without_reading_the_value():
    key = TokenKey(TEST_KEY.encode())
    one = Fakes(key, rng=random.Random(7)).for_value("PERSON", "Zephyrine Quillfeather")
    two = Fakes(key, rng=random.Random(7)).for_value("PERSON", "Odalric Brisevaine")
    assert one == two


def test_stand_in_is_never_a_value_already_read():
    key = TokenKey(TEST_KEY.encode())
    drawn = Fakes(key, rng=random.Random(11)).for_value("KEY", "first record")
    fakes = Fakes(key, rng=random.Random(11))
    # The same draw would give `drawn` again; a record whose real value is `drawn` was read first.
    assert fakes.for_value("KEY", drawn) != drawn


def test_value_equal_to_an_earlier_stand_in_gets_its_own():
    key = TokenKey(TEST_KEY.encode())
    fakes = Fakes(key, rng=random.Random(11))
    earlier = fakes.for_value("KEY", "first record")
    later = fakes.for_value("KEY", earlier)  # read after `earlier` was shown for another record
    assert later != earlier
    assert fakes.token_for("KEY", earlier) == key.token("KEY", "first record")
    assert fakes.token_for("KEY", later) == key.token("KEY", earlier)
    assert fakes.late_matches == 1


# IRS Publication 1915: an ITIN "is a nine-digit number beginning with the number 9, has a range
# of numbers from 50 to 65, 70 to 88, 90 to 92 and 94 to 99 for the fourth and fifth digits".
ITIN = re.compile(r"9\d\d-(5\d|6[0-5]|7\d|8[0-8]|9[0-2]|9[4-9])-\d{4}")


def test_a_stand_in_ssn_is_never_itin_shaped():
    # The ask: draw SSN stand-ins from areas 000 or 666, which no ITIN uses. Areas 900 to 999,
    # drawn before, gave an ITIN's shape about 44 times in 100.
    fakes = Fakes(TokenKey(TEST_KEY.encode()))
    drawn = [fakes.for_value("SSN", f"666-00-{serial:04d}") for serial in range(1, 5001)]
    assert len(set(drawn)) == 5000
    assert [ssn for ssn in drawn if ITIN.fullmatch(ssn) or ssn.startswith("9")] == []


def test_many_values_never_share_a_stand_in():
    # RFC 5737 holds 762 IPv4 hosts; past them stand-ins move to the IPv6 documentation block.
    fakes = Fakes(TokenKey(TEST_KEY.encode()), rng=random.Random(3))
    drawn = [fakes.for_value("IP", f"10.0.{i // 250}.{i % 250}") for i in range(900)]
    assert len(set(drawn)) == 900
    assert all(any(ipaddress.ip_address(ip) in network for network in DOCUMENTATION_NETWORKS) for ip in drawn)


# --- what PHI mode refuses -----------------------------------------------------------------

REFUSED = [
    ("SELECT upper(full_name) FROM patients", "phi-expression"),
    ("SELECT mrn FROM patients WHERE mrn LIKE 'CLN%'", "phi-expression"),
    ("SELECT substr(ssn, 1, 3) FROM patients", "phi-expression"),
    ("SELECT max(mrn) FROM patients", "phi-expression"),
    ("SELECT mrn || '' FROM patients", "phi-expression"),
    ("SELECT CAST(id AS VARCHAR) FROM patients", "phi-expression"),
    ("SELECT * FROM patients ORDER BY mrn", "phi-order"),
    ("SELECT mrn, age FROM patients ORDER BY 1", "phi-order"),
    ("SELECT row_number() OVER (ORDER BY mrn) FROM patients", "phi-order"),
    ("SELECT lower(m) FROM (SELECT mrn AS m FROM patients) s", "phi-expression"),
    ("SELECT lower(a) FROM (SELECT age AS a FROM patients UNION ALL SELECT mrn FROM patients) s", "phi-expression"),
    ("SELECT lower(state) FROM (SELECT * REPLACE (mrn AS state) FROM patients) s", "phi-expression"),
    ("SELECT substr(m, 1, 2) FROM (SELECT (SELECT mrn FROM patients LIMIT 1) AS m) s", "phi-expression"),
    ("SELECT ARRAY(SELECT mrn FROM patients)", "phi-subquery"),
    ("SELECT (SELECT mrn FROM patients LIMIT 1)", "phi-subquery"),
    ("SELECT to_json(p) FROM patients p", "phi-whole-row"),
    ("SELECT * FROM patients AS p(a, b)", "phi-unsupported"),
    ("SELECT COLUMNS('m.*') FROM patients", "phi-unsupported"),
    ("SELECT #2 FROM patients", "phi-unsupported"),
    ("SELECT * RENAME (mrn AS m) FROM patients", "phi-unsupported"),
    ("SELECT struct_pack(*) FROM patients", "phi-star"),
    ("SELECT * FROM patients UNION ALL SELECT * FROM patients", "phi-star"),
    ("SELECT mrn FROM patients WHERE mrn = 'CLN-48213'", "phi-unknown-stand-in"),
]


@pytest.mark.parametrize(("sql", "reason"), REFUSED)
def test_anything_but_equality_grouping_and_counting_on_an_identifier_is_refused(duckdb_clinic, sql, reason):
    with pytest.raises(GatewayError) as refused:
        duckdb_clinic.run_query(sql)
    assert refused.value.reason == reason


def test_refusal_does_not_repeat_a_value_the_agent_typed(duckdb_clinic):
    with pytest.raises(GatewayError) as refused:
        duckdb_clinic.run_query("SELECT * FROM patients WHERE ssn = '666-00-4821'")
    assert "666-00-4821" not in str(refused.value)


ALLOWED = [
    "SELECT DISTINCT p.mrn, v.provider_id FROM patients p JOIN visits v ON p.id = v.patient_id",
    "SELECT patient_id, COUNT(*) FROM devices JOIN portal_logins USING (patient_id) GROUP BY patient_id",
    "SELECT COUNT(mrn), COUNT(DISTINCT mrn), COUNT(*) FROM patients WHERE ssn IS NOT NULL",
    "SELECT mrn, rank() OVER (PARTITION BY primary_provider_id ORDER BY age) FROM patients",
    "SELECT primary_provider_id, COUNT(*) FROM patients GROUP BY ROLLUP (primary_provider_id)",
    "SELECT m FROM (SELECT mrn AS m FROM patients) s WHERE m IN (SELECT mrn FROM patients)",
    "SELECT id FROM patients WHERE EXISTS (SELECT 1 FROM visits WHERE visits.patient_id = patients.id)",
    "WITH p AS (SELECT id, mrn FROM patients) SELECT p.mrn FROM p JOIN visits v ON v.patient_id = p.id",
    "SELECT mrn FROM patients UNION SELECT mrn FROM patients",
    "SELECT state, COUNT(*) FROM patients GROUP BY state ORDER BY 2 DESC",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_equality_joins_grouping_and_counting_on_identifiers_run(duckdb_clinic, sql):
    assert table_rows(duckdb_clinic.run_query(sql))


def test_reply_holding_a_keyed_token_in_any_spelling_is_withheld(duckdb_clinic):
    with pytest.raises(GatewayError, match="held a keyed token"):
        duckdb_clinic.run_query("SELECT 'MRN_0123456789ABCDEF' AS copied")


def test_database_error_keeps_its_words_without_keyed_tokens_or_the_rewritten_sql(clinic):
    # The SQL the database ran holds the keyed token of the stand-in filtered on. From the SQL-errors work:
    # in PHI mode too, the lines quoting that SQL are dropped and the error's first sentence stays.
    if getattr(clinic.backend, "mariadb", False):
        pytest.skip("MariaDB's default sql_mode answers a column left out of GROUP BY, so the query has no error")
    words = "is not in GROUP BY clause" if clinic.catalog.dialect == "mysql" else "must appear in the GROUP BY clause"
    mrn = table_rows(clinic.run_query("SELECT mrn FROM patients WHERE deceased"))[0][0]
    with pytest.raises(GatewayError) as rejected:
        clinic.run_query(f"SELECT mrn, age FROM patients WHERE mrn = '{mrn}' GROUP BY mrn")
    message = str(rejected.value)
    assert message.startswith("The database rejected the query: ")
    assert words in message
    assert not LOOSE_TOKEN.search(message)
    assert [quoted for quoted in ("LINE ", "^", "$1", "$2", "SHA256") if quoted in message] == []


def test_a_misspelled_column_lists_only_the_columns_phi_mode_serves(clinic, clinic_source):
    # From the SQL-errors work: a misspelled column is answered with the table's columns. Those removed or
    # withheld in PHI mode (HIDDEN above) are not columns the agent can select, so are not listed.
    backend, source = clinic_source
    schema = {"duckdb": "main", "postgres": CLINIC_SCHEMA}.get(backend) or urlparse(source).path.lstrip("/")
    with pytest.raises(GatewayError) as rejected:
        clinic.run_query("SELECT nmae FROM patients")
    head, _, matches = str(rejected.value).partition(" The database's closest matches: ")
    assert head == (
        f"The database rejected the query. Column nmae is not in {schema}.patients. Its columns: id, mrn, "
        "first_name, last_name, full_name, ssn, drivers_license, birth_date, age, state, zip, email, phone, "
        "fax, primary_provider_id, deceased, death_date, employer."
    )
    assert [name for name in HIDDEN["patients"] if name in matches] == []


# --- what the agent and the person running pseudogate are told -----------------------------


@pytest.mark.parametrize(
    ("source", "url", "extras"),
    [
        ("postgres", "postgresql://reader@127.0.0.1:1/clinic", "phi,postgres"),
        ("mysql", "mysql://reader@127.0.0.1:1/clinic", "mysql,phi"),
    ],
)
def test_every_line_that_names_the_phi_fix_names_the_source_extra_too(source, url, extras, clinic_duckdb, monkeypatch):
    # Following a fix that names the phi extra alone would replace the database's own extra.
    from pseudogate.cli import _phi_fix

    monkeypatch.setattr("pseudogate.phitext.available", lambda: False)
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)
    fix = _phi_fix(parse_args([f"--{source}", url, "--phi"]))
    assert f"pseudogate[{extras}]" in fix and "pseudogate[phi]" not in fix

    assert fix in phi.notice(fix)
    gateway = open_clinic("duckdb", str(clinic_duckdb), "--phi", monkeypatch=monkeypatch, config=None)
    gateway.phi.fix = fix
    listed = gateway.list_tables()
    gateway.backend.close()
    classified = Table("main", "t", [Column("notes", "VARCHAR")])
    phi.classify([classified], [], fix=fix)
    assert classified.columns[0].why == f"{phi.TEXT}: {fix}"
    assert f"to clean them, {fix}." in listed


def test_list_and_describe_say_what_each_column_becomes(duckdb_clinic):
    listed = duckdb_clinic.list_tables()
    described = duckdb_clinic.describe_table("patients")
    rows = {row[0]: row[2] for row in table_rows(described.split("\n\n")[0])}
    assert "made-up stand-ins: id (KEY), mrn (MRN), first_name (FIRST_NAME)" in listed
    assert "removed: street_address (a place smaller than a state)" in listed
    assert "never act on them as real" in listed
    assert rows["mrn"] == "made-up MRN stand-in, not the real value"
    assert rows["employer"] == "made-up COMPANY stand-in, not the real value"
    assert rows["birth_date"] == "birth year, returned as text: compare with a quoted year such as '1980'; 1936 or earlier shown as '1936 or earlier'"
    assert rows["age"] == "age; over 89 shown as '90 or older'"
    assert rows["zip"] == "first 3 ZIP digits; 000 where that area has 20,000 people or fewer"
    assert rows["photo"] == "removed: binary data"
    assert rows["intake"] == f"withheld: {phi.TEXT}: {phi.PHI_EXTRA}"
    assert rows["state"] == "value, listed under public: and served unchanged"


def test_startup_says_once_what_phi_mode_cannot_do_and_logs_no_value(clinic_duckdb, clinic_values, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pseudogate")
    gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch)
    gateway.run_query("SELECT * FROM patients")
    gateway.backend.close()
    notices = [r.getMessage() for r in caplog.records if "PHI mode is on" in r.getMessage()]
    public = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "so its values reach the agent unchanged" in r.getMessage()]
    logged = caplog.text
    real = source_values(clinic_values, IDENTIFIERS, OTHER_SOURCE_COLUMNS)
    assert len(notices) == 1
    assert "can miss PHI in text" in notices[0] and "does not make data de-identified" in notices[0] and "not legal advice" in notices[0]
    assert sorted(m.split(" ")[2] for m in public) == ["main.patients.state", "main.providers.specialty", "main.visits.reason_code"]
    assert [value for value in real if value in logged] == []
    assert not LOOSE_TOKEN.search(logged)


def test_audit_log_keeps_stand_ins_and_marks_phi_mode(clinic_duckdb, clinic_values, tmp_path, monkeypatch):
    log = tmp_path / "queries.jsonl"
    gateway = open_clinic("duckdb", str(clinic_duckdb), "--audit-log", str(log), monkeypatch=monkeypatch)
    mrn = table_rows(gateway.run_query("SELECT mrn FROM patients WHERE deceased"))[0][0]
    gateway.run_query(f"SELECT age FROM patients WHERE mrn = '{mrn}'")
    gateway.audit.close()
    gateway.backend.close()
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    text = log.read_text(encoding="utf-8")
    real = source_values(clinic_values, IDENTIFIERS)
    assert [line["phi"] for line in lines] == ["safe_harbor", "safe_harbor"]
    assert [line["token_kinds"] for line in lines] == [["MRN"], []]  # the second query reads only age
    assert f"= '{mrn}'" in lines[1]["rewritten_sql"]
    assert not LOOSE_TOKEN.search(text)
    assert [value for value in real if value in text] == []


def test_clean_free_text_is_not_used_in_phi_mode(clinic_duckdb, monkeypatch, caplog):
    gateway = open_clinic("duckdb", str(clinic_duckdb), "--clean-free-text", monkeypatch=monkeypatch)
    gateway.backend.close()
    assert gateway.cleaner is None and gateway.column_cleaner is None
    assert "clean_free_text has nothing to clean" in caplog.text


def test_foreign_key_takes_the_kind_it_points_to(tmp_path, monkeypatch):
    path = tmp_path / "keys.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(
            "CREATE TABLE charts (mrn VARCHAR PRIMARY KEY, opened DATE);"
            "CREATE TABLE scans (scan_ref VARCHAR REFERENCES charts (mrn), taken DATE);"
            "INSERT INTO charts VALUES ('CLN-1', '2020-01-02'), ('CLN-2', '2021-03-04');"
            "INSERT INTO scans VALUES ('CLN-1', '2022-05-06'), ('CLN-1', '2023-07-08');"
        )
    gateway = open_clinic("duckdb", str(path), "--phi", monkeypatch=monkeypatch, config=None)
    rows = table_rows(gateway.run_query("SELECT c.opened, COUNT(*) FROM charts c JOIN scans s ON s.scan_ref = c.mrn GROUP BY c.opened"))
    gateway.backend.close()
    assert rows == [["2020", "2"]]


# --- numbers no rule names ------------------------------------------------------------------
#
# The ask: in PHI mode a number column whose name matches no rule came back raw, as a made-up
# chart number did. When its values are unique or near-unique per row it no longer comes back
# raw until it is listed public; charges, lengths of stay and other measures come back as
# stored, with a startup warning. The review's choices settled how: such a column gets keyed
# stand-ins, as a declared key does, and so does every number column of its name; the check
# runs in the background value scan and is saved; a BigQuery view is read with a capped query.
# Every value below is made up.

CHART_NUMBERS = [7781204, 7781205, 7781311, 7781420, 7781533, 7781647]
# One row per visit, so a chart number repeats and this column alone is not near-unique.
VISIT_CHARTS = [7781204, 7781204, 7781205, 7781311, 7781311]


def open_records(tmp_path, monkeypatch, config: str | None = None, join: bool = True):
    path = tmp_path / "records.duckdb"
    if not path.exists():
        with duckdb.connect(str(path)) as con:
            con.execute(
                "CREATE TABLE patients (chart INTEGER, ward INTEGER, hba1c DOUBLE);"
                "CREATE TABLE visits (chart INTEGER, charge DECIMAL(10, 2), billed_charge DECIMAL(10, 2), length_of_stay_days INTEGER);"
            )
            con.executemany(
                "INSERT INTO patients VALUES (?, ?, ?)",
                [(chart, 1 + i % 2, 5.4 + i / 10) for i, chart in enumerate(CHART_NUMBERS)],
            )
            con.executemany(
                "INSERT INTO visits VALUES (?, ?, ?, ?)",
                [
                    (chart, *rest)
                    for chart, rest in zip(
                        VISIT_CHARTS,
                        [(180.00, 1840.00, 3), (180.00, 5120.50, 6), (95.00, 210.00, 0), (95.00, 2675.25, 2), (180.00, 1460.00, 9)],
                    )
                ],
            )
    settings = None
    if config is not None:
        settings = tmp_path / "pseudogate.yaml"
        settings.write_text(config, encoding="utf-8")
    return open_clinic("duckdb", str(path), "--phi", monkeypatch=monkeypatch, config=settings, join=join)


def charts(gateway, sql: str) -> list[str]:
    return [row[0] for row in table_rows(gateway.run_query(sql))]


def is_key_stand_in(value: str) -> bool:
    return re.fullmatch(r"\d{7}", value) is not None and int(value) not in CHART_NUMBERS


# The check runs whatever detect says, and without the phi extra, which these tests leave out.
@pytest.mark.parametrize("config", [None, "detect: off\n", "detect: names\n"])
def test_a_unique_whole_number_no_rule_names_comes_back_as_key_stand_ins(config, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pseudogate")
    gateway = open_records(tmp_path, monkeypatch, config)
    served = charts(gateway, "SELECT chart FROM patients")
    described = gateway.describe_table("patients")
    gateway.backend.close()
    assert len(set(served)) == len(CHART_NUMBERS) and all(is_key_stand_in(c) for c in served)
    assert "| chart | INTEGER | made-up KEY stand-in, not the real value |" in described
    assert "main.patients.chart comes back as made-up key stand-ins" in caplog.text
    assert "List it under public: if it holds no identifier" in caplog.text
    assert [n for n in CHART_NUMBERS if str(n) in described + caplog.text] == []


def test_a_number_column_of_a_record_numbers_name_gets_its_stand_ins(tmp_path, monkeypatch, caplog):
    gateway = open_records(tmp_path, monkeypatch)
    visits = charts(gateway, "SELECT chart FROM visits")
    patients = set(charts(gateway, "SELECT chart FROM patients"))
    by_ward = table_rows(
        gateway.run_query(
            "SELECT p.ward, COUNT(*) FROM visits v JOIN patients p ON v.chart = p.chart GROUP BY p.ward ORDER BY p.ward"
        )
    )
    gateway.backend.close()
    assert set(visits) <= patients and len(set(visits)) == len(set(VISIT_CHARTS))
    # Visits of 7781204 and 7781311 are in ward 1, the one of 7781205 in ward 2.
    assert by_ward == [["1", "4"], ["2", "1"]]
    assert "main.visits.chart comes back as made-up key stand-ins, as main.patients.chart does" in caplog.text


def test_a_number_column_named_as_a_declared_primary_key_gets_its_stand_ins(tmp_path, monkeypatch, caplog):
    path = tmp_path / "keyed.duckdb"
    wards = {chart: 1 + i % 2 for i, chart in enumerate(CHART_NUMBERS)}
    with duckdb.connect(str(path)) as con:
        # No foreign key ties visits to patients. beds has a key of two columns, whose parts are
        # no record numbers of their own.
        con.execute(
            "CREATE TABLE patients (chart INTEGER PRIMARY KEY, ward INTEGER);"
            "CREATE TABLE visits (chart INTEGER, ward INTEGER);"
            "CREATE TABLE beds (ward INTEGER, bed INTEGER, PRIMARY KEY (ward, bed));"
        )
        con.executemany("INSERT INTO patients VALUES (?, ?)", list(wards.items()))
        con.executemany("INSERT INTO visits VALUES (?, ?)", [(chart, wards[chart]) for chart in VISIT_CHARTS])
        con.executemany("INSERT INTO beds VALUES (?, ?)", [(1, 1), (1, 2), (2, 1)])
    gateway = open_clinic("duckdb", str(path), "--phi", monkeypatch=monkeypatch, config=None)
    visits = table_rows(gateway.run_query("SELECT chart, ward FROM visits"))
    patients = set(charts(gateway, "SELECT chart FROM patients"))
    by_ward = table_rows(
        gateway.run_query(
            "SELECT p.ward, COUNT(*) FROM visits v JOIN patients p ON v.chart = p.chart GROUP BY p.ward ORDER BY p.ward"
        )
    )
    gateway.backend.close()
    assert {chart for chart, _ in visits} <= patients and len(patients) == len(CHART_NUMBERS)
    # Visits of 7781204 and 7781311 are in ward 1, the one of 7781205 in ward 2.
    assert by_ward == [["1", "4"], ["2", "1"]]
    assert sorted(ward for _, ward in visits) == ["1", "1", "1", "1", "2"]
    assert "main.visits.chart comes back as made-up key stand-ins, as main.patients.chart does" in caplog.text
    assert "main.visits.ward comes back" not in caplog.text


def test_a_record_number_listed_public_comes_back(tmp_path, monkeypatch, caplog):
    # Listed after a first start saved it as a record number, as an owner fixing a false hit does.
    open_records(tmp_path, monkeypatch).backend.close()
    gateway = open_records(tmp_path, monkeypatch, "public:\n  - patients.chart\n")
    patients = charts(gateway, "SELECT chart FROM patients")
    visits = charts(gateway, "SELECT chart FROM visits")
    gateway.backend.close()
    assert sorted(int(c) for c in patients) == CHART_NUMBERS
    # Its name no longer gives the column of the same name in visits stand-ins either.
    assert sorted(int(c) for c in visits) == sorted(VISIT_CHARTS)
    assert "main.patients.chart is listed under public:" in caplog.text


def test_a_repeated_charge_comes_back_as_stored(tmp_path, monkeypatch, caplog):
    gateway = open_records(tmp_path, monkeypatch)
    rows = table_rows(gateway.run_query("SELECT charge FROM visits"))
    gateway.backend.close()
    assert sorted(row[0] for row in rows) == ["180.00", "180.00", "180.00", "95.00", "95.00"]
    assert "main.visits.charge " not in caplog.text


def test_a_unique_measure_comes_back_with_a_startup_warning(tmp_path, monkeypatch, caplog):
    gateway = open_records(tmp_path, monkeypatch)
    rows = table_rows(gateway.run_query("SELECT billed_charge, length_of_stay_days FROM visits"))
    readings = table_rows(gateway.run_query("SELECT hba1c FROM patients"))
    gateway.backend.close()
    warned = sorted(r.getMessage().split(" ")[2] for r in caplog.records if "is a measure served as stored" in r.getMessage())
    assert sorted(row[1] for row in rows) == ["0", "2", "3", "6", "9"]
    assert "5120.50" in [row[0] for row in rows]
    assert len(readings) == len(CHART_NUMBERS)
    # A charge and a length of stay by their names, a reading by its fractions.
    assert warned == ["main.patients.hba1c", "main.visits.billed_charge", "main.visits.length_of_stay_days"]
    assert [v for v in ("1840", "5120.5", "2675.25") if v in caplog.text] == []


def test_a_second_start_uses_the_saved_number_check_and_reads_no_rows(tmp_path, monkeypatch, caplog):
    open_records(tmp_path, monkeypatch).backend.close()
    caplog.clear()

    def no_rows(*args, **options):
        raise AssertionError("a saved number check reads no rows")

    monkeypatch.setattr(DuckDBBackend, "sample", no_rows)
    gateway = open_records(tmp_path, monkeypatch)
    patients = set(charts(gateway, "SELECT chart FROM patients"))
    visits = set(charts(gateway, "SELECT chart FROM visits"))
    gateway.backend.close()
    assert len(patients) == len(CHART_NUMBERS) and all(is_key_stand_in(c) for c in patients) and visits <= patients
    assert "main.patients.chart comes back as made-up key stand-ins" in caplog.text
    assert "main.visits.chart comes back as made-up key stand-ins, as main.patients.chart does" in caplog.text
    assert "main.visits.billed_charge is a measure served as stored" in caplog.text


def test_startup_does_not_wait_for_the_number_check(tmp_path, monkeypatch):
    release = threading.Event()
    sample = DuckDBBackend.sample

    def held(self, *args, **options):
        assert release.wait(30)
        return sample(self, *args, **options)

    monkeypatch.setattr(DuckDBBackend, "sample", held)
    gateway = open_records(tmp_path, monkeypatch, join=False)
    waiting = gateway.scan.waiting()
    release.set()
    served = charts(gateway, "SELECT chart FROM patients")
    gateway.scan.join()
    gateway.backend.close()
    assert waiting == {"main.patients", "main.visits"}
    assert len(set(served)) == len(CHART_NUMBERS) and all(is_key_stand_in(c) for c in served)


# The text sample is a separate query that could add a full query timeout to CLI shutdown.
def test_closing_during_a_tables_number_check_reads_none_of_its_text(tmp_path, monkeypatch):
    path = tmp_path / "intake.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE intake (chart INTEGER, reason VARCHAR)")
        con.executemany("INSERT INTO intake VALUES (?, ?)", [(chart, "follow-up") for chart in CHART_NUMBERS])
    reading = threading.Event()
    release = threading.Event()
    read = []
    sample, join = DuckDBBackend.sample, ValueScan.join

    def held(self, table, columns, rows, **options):
        read.append(columns)
        reading.set()
        assert release.wait(10)
        return sample(self, table, columns, rows, **options)

    def release_then_join(self, timeout=None):
        # stop() marks the scan stopped before it waits for the scan's thread.
        release.set()
        join(self, timeout)

    monkeypatch.setattr(DuckDBBackend, "sample", held)
    monkeypatch.setattr(ValueScan, "join", release_then_join)
    gateway = open_clinic("duckdb", str(path), "--phi", monkeypatch=monkeypatch, config=None, finder=Misses(), join=False)
    try:
        assert reading.wait(10), "the value scan did not enter its numeric sample"
    finally:
        _close(gateway)
    assert read == [["chart"]]
    assert read_saved(DETECTED_FILE[0]).scanned == {"main.intake": frozenset({"chart"})}  # reason waits for the next start


def test_a_table_whose_rows_cannot_be_read_withholds_its_numbers_not_named_like_a_measure(tmp_path, monkeypatch, caplog):
    path = tmp_path / "intake.duckdb"
    with duckdb.connect(str(path)) as con:
        # A row read with chart fails on the chart number 'n/a', so no sample can be read; a query
        # that leaves chart out still reads.
        con.execute(
            "CREATE TABLE intake_raw (chart VARCHAR, charge VARCHAR);"
            "INSERT INTO intake_raw VALUES ('7781204', '180.00'), ('n/a', '95.00');"
            "CREATE VIEW intake AS SELECT CAST(chart AS INTEGER) AS chart, CAST(charge AS DECIMAL(10, 2)) AS charge FROM intake_raw"
        )
    replies = []
    for start in ("first", "saved"):
        gateway = open_clinic("duckdb", str(path), "--phi", monkeypatch=monkeypatch, config=None)
        with pytest.raises(GatewayError) as refused:
            gateway.run_query("SELECT chart FROM intake")
        replies.append((str(refused.value), table_rows(gateway.run_query("SELECT charge FROM intake ORDER BY charge"))))
        gateway.backend.close()
        if start == "first":
            assert read_saved(DETECTED_FILE[0]).unreadable == {"main.intake"}
            monkeypatch.setattr(DuckDBBackend, "sample", lambda *a, **k: pytest.fail("an unreadable table is not read again"))
    for refusal, charges in replies:
        assert f"chart is withheld in PHI mode: {phi.UNREAD_NUMBER}" in refusal
        assert charges == [["95.00"], ["180.00"]]
    assert caplog.text.count("main.intake's rows could not be read, so its number columns not named like a measure are withheld") == 2
    assert [v for v in ("7781204", "n/a") if v in caplog.text + replies[0][0]] == []


def test_a_view_too_slow_to_sample_across_has_its_numbers_checked_from_its_first_rows(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pseudogate")
    path = tmp_path / "mix.duckdb"
    with duckdb.connect(str(path)) as con:
        # Picking rows across the view reads all 10^12 of its rows, while its first rows read at
        # once; no two rows have the same number.
        con.execute(
            "CREATE TABLE pad AS SELECT range AS n FROM range(1000);"
            "CREATE VIEW chart_mix AS SELECT a.n * 1000000000 + b.n * 1000000 + c.n * 1000 + d.n AS chart"
            " FROM pad a, pad b, pad c, pad d"
        )
    gateway = open_clinic("duckdb", str(path), "--phi", "--query-timeout", "1", monkeypatch=monkeypatch, config=None)
    described = gateway.describe_table("chart_mix")
    gateway.backend.close()
    assert "value scan table=main.chart_mix ran past query_timeout picking rows" in caplog.text
    assert read_saved(DETECTED_FILE[0]).unreadable == frozenset()
    assert "| chart | BIGINT | made-up KEY stand-in, not the real value |" in described


def test_a_view_read_only_with_a_capped_query_has_its_numbers_checked(tmp_path, monkeypatch):
    sample = DuckDBBackend.sample

    def like_bigquery(self, table, columns, rows, *, capped_query=False, **options):
        # BigQuery's table data API cannot read a view's rows; a query capped in bytes can.
        if table.name == "patient_view" and not capped_query:
            raise DatabaseError("Cannot list a table of type VIEW.")
        return sample(self, table, columns, rows, **options)

    open_records(tmp_path, monkeypatch).backend.close()
    with duckdb.connect(str(tmp_path / "records.duckdb")) as con:
        con.execute("CREATE VIEW patient_view AS SELECT chart * 1 AS chart_ref, ward FROM patients")
    monkeypatch.setattr(DuckDBBackend, "sample", like_bigquery)
    gateway = open_records(tmp_path, monkeypatch)
    served = charts(gateway, "SELECT chart_ref FROM patient_view")
    gateway.backend.close()
    assert len(set(served)) == len(CHART_NUMBERS) and all(is_key_stand_in(c) for c in served)


def test_numbers_read_as_text_are_judged_as_numbers():
    # BigQuery's table data API, which the value scan reads tables through, gives numbers as text.
    chart, level, ward = Column("chart", "INT64"), Column("fasting_level", "NUMERIC"), Column("ward", "INT64")
    rows = [(str(n), f"{5.4 + i / 10:.1f}", str(1 + i % 2)) for i, n in enumerate(CHART_NUMBERS)]
    assert phi.judge_numbers([chart, level, ward], rows) == ([chart], [level])


def bigquery_view(dry_run_bytes: int, queries: list, max_bytes: int = 50_000_000):
    """A BigQuery backend on a stand-in client that cannot list a view's rows, as the table data API cannot."""
    from google.api_core.exceptions import BadRequest

    from pseudogate.backends import BigQueryBackend, BigQuerySettings

    class Row:
        def __init__(self, *values):
            self._values = values

        def values(self):
            return self._values

    class Job:
        total_bytes_processed = dry_run_bytes

        def result(self, max_results, timeout):
            return [Row(n) for n in CHART_NUMBERS][:max_results]

    class Client:
        def list_rows(self, *args, **options):
            raise BadRequest("Cannot list a table of type VIEW.")

        def query(self, sql, job_config):
            queries.append((sql, job_config))
            return Job()

    return BigQueryBackend(BigQuerySettings(project="p", max_bytes=max_bytes), client=Client())


VIEW = Table("clinic", "patient_view", [], database="p")
VIEW_SQL = "SELECT `chart` FROM `p`.`clinic`.`patient_view` LIMIT 1000"


def test_bigquery_reads_a_views_numbers_with_a_query_capped_at_the_lower_byte_limit():
    queries = []
    rows = bigquery_view(5_000, queries).sample(VIEW, ["chart"], 1000, spread=True, capped_query=True)
    assert rows == [(n,) for n in CHART_NUMBERS]
    assert [sql for sql, _ in queries] == [VIEW_SQL, VIEW_SQL]
    assert queries[0][1].dry_run
    # The schema hints' 100 MB limit and max_bytes, whichever is lower.
    assert queries[1][1].maximum_bytes_billed == 50_000_000


@pytest.mark.parametrize("dry_run_bytes", [100_000_000, 60_000_000])
def test_bigquery_does_not_query_a_view_that_would_read_past_a_byte_limit(dry_run_bytes):
    queries = []
    with pytest.raises(DatabaseError, match="would read more than the cap on billed bytes"):
        bigquery_view(dry_run_bytes, queries).sample(VIEW, ["chart"], 1000, capped_query=True)
    assert [sql for sql, config in queries if not config.dry_run] == []


def test_bigquery_never_queries_a_view_for_text():
    queries = []
    with pytest.raises(DatabaseError, match="Cannot list a table of type VIEW"):
        bigquery_view(5_000, queries).sample(VIEW, ["note"], 20)
    assert queries == []


# --- singling out one person -----------------------------------------------------------------
#
# The ask: PHI mode changes each column on its own and has no small-cell suppression, so on the
# 8-patient clinic a filter on state returned one patient's profile with diagnosis and charge.
# At startup PHI mode warns, naming singling out, when a served table has few rows (fewer than
# 11, the smallest count CMS's cell size suppression policy shows) or a column listed under
# public: is unique or near-unique. It names tables and columns, never a value, and refuses
# nothing.

# Typed from src/pseudogate/demo/clinic.sql: every clinic table holds 2 to 8 rows.
CLINIC_TABLES = ["coverage", "devices", "patients", "portal_logins", "providers", "transport", "visits"]
# Typed from clinic.sql and clinic.yaml. patients.state holds 7 states, 6 of them different;
# providers.specialty 3 specialties, all different; visits.reason_code 7 codes, 5 different,
# under 4 in 5, so it gets no warning.
CLINIC_PUBLIC_VALUES = ["OR", "WY", "VT", "DC", "NY", "MA", "cardiology", "family medicine", "pulmonology",
                        "I50.9", "J44.9", "Z00.00", "R07.9", "J45.909"]


def singling_warnings(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.WARNING and "single out one person" in r.getMessage() and "is a measure" not in r.getMessage()
    ]


def test_startup_warns_that_the_clinic_can_single_out_one_person_and_still_answers(clinic_source, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pseudogate")
    gateway = open_clinic(*clinic_source, monkeypatch=monkeypatch)
    rows = table_rows(gateway.run_query("SELECT state, age FROM patients WHERE state = 'DC'"))
    schema = gateway.catalog.tables[0].schema
    gateway.backend.close()
    small = ", ".join(f"{schema}.{name}" for name in CLINIC_TABLES)
    assert singling_warnings(caplog) == [
        f"PHI mode: {small} each have fewer than 11 rows, so a query that filters on one or two columns of one of them "
        "can single out one person and read the rest of that person's row; PHI mode changes each column on its own "
        "and sets no minimum group size",
        f"PHI mode: {schema}.patients.state is listed under public:, and nearly every value read from it is different, "
        "so one value can single out one person",
        f"PHI mode: {schema}.providers.specialty is listed under public:, and every value read from it is different, "
        "so one value can single out one person",
    ]
    assert rows == [["DC", "45"]]  # warned, not refused
    shown = " ".join(singling_warnings(caplog))
    assert [v for v in CLINIC_PUBLIC_VALUES if re.search(rf"(?<![\w.]){re.escape(v)}(?![\w.])", shown)] == []


def test_a_table_of_11_rows_or_more_whose_public_columns_repeat_gets_no_singling_warning(tmp_path, monkeypatch, caplog):
    # Made-up wards: 4 ward names over 40 beds, and a bed code different in every row.
    path = tmp_path / "wards.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE beds (ward VARCHAR, bed_code VARCHAR, occupied BOOLEAN)")
        con.executemany(
            "INSERT INTO beds VALUES (?, ?, ?)",
            [(("north", "south", "east", "west")[i % 4], f"B-{100 + i}", i % 3 == 0) for i in range(40)],
        )
    settings = tmp_path / "pseudogate.yaml"
    settings.write_text("phi: safe_harbor\npublic: [beds.ward, beds.bed_code]\n", encoding="utf-8")
    gateway = open_clinic("duckdb", str(path), monkeypatch=monkeypatch, config=settings)
    gateway.backend.close()
    assert singling_warnings(caplog) == [
        "PHI mode: main.beds.bed_code is listed under public:, and every value read from it is different, "
        "so one value can single out one person",
    ]


def test_schema_hints_are_read_before_the_singling_counts_and_a_close_starts_no_further_count(clinic_duckdb, monkeypatch):
    # Review finding: the counts ran before the hints, so an agent's schema hints waited behind
    # one count per table and per public: column.
    release, started = threading.Event(), threading.Event()
    counts = []
    read, join = DuckDBBackend.hint_rows, ValueScan.join

    def held(self, sql, rows):
        if "first_rows" in sql:  # a singling count, not a schema hint
            counts.append(sql)
            started.set()
            assert release.wait(10)
        return read(self, sql, rows)

    def release_then_join(self, timeout=None):
        # stop() marks the scan stopped before it waits for the scan's thread.
        release.set()
        join(self, timeout)

    monkeypatch.setattr(DuckDBBackend, "hint_rows", held)
    monkeypatch.setattr(ValueScan, "join", release_then_join)
    gateway = open_clinic("duckdb", str(clinic_duckdb), monkeypatch=monkeypatch, join=False)
    assert started.wait(10)
    hints_read = gateway.hints.join(0)
    _close(gateway)
    assert hints_read
    assert len(counts) == 1  # of 10: one per clinic table and one per public: column


# --- the leak scan ---------------------------------------------------------------------------


def leak_scan_replies(gateway) -> list[str]:
    """Replies to a fixed query set: every table whole, joins, groups, stand-ins named in SQL,
    database errors and refusals."""
    replies = [gateway.list_tables()]
    tables = list(IDENTIFIERS)
    replies += [gateway.describe_table(table) for table in tables]
    replies += [gateway.run_query(f"SELECT * FROM {table}") for table in tables]
    replies += [
        gateway.run_query(sql)
        for sql in (
            "SELECT p.full_name, p.mrn, v.admit_date, pr.full_name AS provider FROM patients p "
            "JOIN visits v ON v.patient_id = p.id JOIN providers pr ON pr.id = v.provider_id",
            "SELECT p.email, c.member_id, c.policy_number, c.account_number FROM patients p JOIN coverage c ON c.patient_id = p.id",
            "SELECT d.udi, d.serial_number, l.ip_address, l.login_url FROM devices d JOIN portal_logins l USING (patient_id)",
            "SELECT t.vin, t.plate, p.phone, p.fax, p.ssn, p.drivers_license FROM transport t JOIN patients p ON p.id = t.patient_id",
            "SELECT primary_provider_id, zip, COUNT(*) FROM patients GROUP BY primary_provider_id, zip",
        )
    ]
    patient_id, mrn = table_rows(gateway.run_query("SELECT id, mrn FROM patients WHERE deceased"))[0]
    replies.append(gateway.run_query(f"SELECT *, mrn = '{mrn}' FROM patients WHERE id = '{patient_id}'"))
    try:
        # MySQL and MariaDB cast '1936 or earlier' to its leading number, 1936; the others fail.
        replies.append(gateway.run_query("SELECT CAST(birth_date AS INTEGER) FROM patients"))
    except GatewayError as failed:
        replies.append(str(failed))
    for sql in (
        f"SELECT mrn FROM patients WHERE mrn = '{mrn}' AND no_such_column = 1",
        "SELECT upper(full_name) FROM patients",
        "SELECT * FROM patients WHERE ssn = '666-00-4821'",
        "SELECT notes, intake FROM patients",
        "SELECT to_json(p) FROM patients p",
    ):
        with pytest.raises(GatewayError) as refused:
            gateway.run_query(sql)
        replies.append(str(refused.value))
    return replies


def test_leak_scan_finds_no_identifier_value(clinic, clinic_values):
    real = source_values(clinic_values, IDENTIFIERS)
    # Precondition for an exact scan: no real value can occur inside a name a stand-in uses.
    listed = "\n".join(names("first_names.txt") + names("last_names.txt"))
    assert [value for value in real if value in listed] == []
    text = "\n".join(leak_scan_replies(clinic))
    found = sum(text.count(value) for value in real)
    assert found == 0


def test_leak_scan_finds_no_full_date_zip_code_place_or_text(clinic, clinic_values):
    others = source_values(clinic_values, OTHER_SOURCE_COLUMNS)
    dates = {value[:10] for value in others if re.match(r"\d{4}-\d\d-\d\d", value)}
    zips = {value[:5] for value in others if re.fullmatch(r"\d{5}(-\d{4})?", value)}
    # Every removed or withheld value but a one-letter sex or the plan name "Gold".
    hidden = {value for value in source_values(clinic_values, HIDDEN) if len(value) >= 6}
    text = "\n".join(leak_scan_replies(clinic))
    found = [d for d in dates if d in text]
    found += [z for z in zips if re.search(rf"(?<!\d){z}(?!\d)", text)]
    found += [h for h in hidden if h in text]
    # Distinct values in clinic.sql: 25 full dates, 7 five-digit ZIP codes, 41 hidden values.
    assert (len(dates), len(zips), len(hidden)) == (25, 7, 41)
    assert found == []

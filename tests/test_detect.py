"""Name rules, the public: list and strict mode.

Intent: a first run with no labels must not return real names, emails or phone numbers;
`public:` exempts a column and an explicit label always wins; `strict` tokenizes every
unlabelled text column; `suggest` works on a plain install; no value reaches the logs.
The scratch database holds made-up people.
"""

from __future__ import annotations

import logging
import sys

import duckdb
import pytest
from conftest import DETECTED_FILE, TEST_KEY, expected_token, table_rows

from pseudogate.cli import build_gateway, main, parse_args
from pseudogate.config import load_settings
from pseudogate.detect import holds_text, kind_for_name

PEOPLE = [
    (1, "Mira Okafor", "mira.okafor@example.com", "+1-202-555-0171", "1990-04-02", "Brookfield", "open", "mira.okafor@example.com"),
    (2, "Dev Larsen", "dev.larsen@example.org", "+1-202-555-0172", "1985-11-23", "Ashford", "closed", "dev.larsen@example.org"),
]
RAW = [value for row in PEOPLE for value in row if isinstance(value, str) and value not in ("open", "closed")]


@pytest.fixture
def people_db(tmp_path):
    path = tmp_path / "people.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(
            "CREATE TABLE people (id INTEGER, full_name VARCHAR, email VARCHAR, mobile VARCHAR, "
            "dob DATE, city VARCHAR, status VARCHAR, contact VARCHAR)"
        )
        con.executemany("INSERT INTO people VALUES (?, ?, ?, ?, ?, ?, ?, ?)", PEOPLE)
    return path


def open_gateway(people_db, tmp_path, monkeypatch, config: str | None = None):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = ["--duckdb", str(people_db), "--detected-file", str(DETECTED_FILE[0])]
    if config is not None:
        (tmp_path / "pseudogate.yaml").write_text(config, encoding="utf-8")
        args += ["--config", str(tmp_path / "pseudogate.yaml")]
    return build_gateway(parse_args(args))


def row(gateway, columns: str) -> list[str]:
    return table_rows(gateway.run_query(f"SELECT {columns} FROM people WHERE id = 1"))[0]


def test_with_no_config_name_email_and_phone_columns_come_back_as_tokens(people_db, tmp_path, monkeypatch):
    gateway = open_gateway(people_db, tmp_path, monkeypatch)
    assert row(gateway, "full_name, email, mobile, dob") == [
        expected_token("PERSON", "Mira Okafor"),
        expected_token("EMAIL", "mira.okafor@example.com"),
        expected_token("PHONE", "+1-202-555-0171"),
        expected_token("DATE", "1990-04-02"),
    ]
    # Not matched by any rule: stays readable, with strict off.
    assert row(gateway, "city, status") == ["Brookfield", "open"]
    # Named like no rule, but its value is an email address, which the value scan finds by a
    # fixed pattern even without the presidio extra.
    assert row(gateway, "contact") == [expected_token("EMAIL", "mira.okafor@example.com")]


def test_list_tables_marks_each_column_detected_by_name(people_db, tmp_path, monkeypatch):
    listing = open_gateway(people_db, tmp_path, monkeypatch).list_tables()
    assert (
        "tokens: full_name (PERSON, detected by name), email (EMAIL, detected by name), "
        "mobile (PHONE, detected by name), dob (DATE, detected by name)" in listing
    )


def test_detect_off_returns_the_columns_raw(people_db, tmp_path, monkeypatch):
    gateway = open_gateway(people_db, tmp_path, monkeypatch, "detect: off\n")
    assert row(gateway, "full_name, email") == ["Mira Okafor", "mira.okafor@example.com"]


def test_a_public_column_comes_back_raw_and_the_rest_stay_tokens(people_db, tmp_path, monkeypatch):
    gateway = open_gateway(people_db, tmp_path, monkeypatch, "public: [people.email]\n")
    assert row(gateway, "email, mobile") == ["mira.okafor@example.com", expected_token("PHONE", "+1-202-555-0171")]
    assert "email" not in gateway.list_tables().split("tokens:")[1]


def test_an_explicit_label_wins_over_public_and_over_a_name_rule(people_db, tmp_path, monkeypatch):
    config = "public: [people.email, people.mobile]\npersonal:\n  people.email: WORK_EMAIL\n  people.dob: PII\n"
    gateway = open_gateway(people_db, tmp_path, monkeypatch, config)
    assert row(gateway, "email, mobile, dob") == [
        expected_token("WORK_EMAIL", "mira.okafor@example.com"),
        "+1-202-555-0171",
        expected_token("PII", "1990-04-02"),
    ]
    assert "dob (PII)" in gateway.list_tables()


def test_strict_tokenizes_an_unlabelled_text_column_until_it_is_public(people_db, tmp_path, monkeypatch):
    strict = open_gateway(people_db, tmp_path, monkeypatch, "strict: true\n")
    assert row(strict, "city, status, id") == [expected_token("TEXT", "Brookfield"), expected_token("TEXT", "open"), "1"]
    assert "city (TEXT, strict: not marked public)" in strict.list_tables()
    exempt = open_gateway(people_db, tmp_path, monkeypatch, "strict: true\npublic: [people.city, people.status]\n")
    assert row(exempt, "city, status") == ["Brookfield", "open"]


def test_strict_works_with_detect_off(people_db, tmp_path, monkeypatch):
    gateway = open_gateway(people_db, tmp_path, monkeypatch, "strict: true\ndetect: off\n")
    assert row(gateway, "email, city") == [expected_token("TEXT", "mira.okafor@example.com"), expected_token("TEXT", "Brookfield")]


def test_a_startup_warning_when_no_column_is_personal(tmp_path, monkeypatch, caplog):
    path = tmp_path / "plain.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE plain AS SELECT 1 AS id, 'Brookfield' AS city")
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--detected-file", str(DETECTED_FILE[0])]))
    gateway.scan.join()  # the warning waits for the value scan, which could still find a column
    assert "no column is marked personal" in caplog.text


def test_no_warning_when_a_column_is_personal(people_db, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    open_gateway(people_db, tmp_path, monkeypatch)
    assert "no column is marked personal" not in caplog.text


def test_the_startup_log_names_columns_and_kinds_and_no_value(people_db, tmp_path, monkeypatch, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    # Not strict, so city, status and contact come back raw: a logged result would show.
    gateway = open_gateway(people_db, tmp_path, monkeypatch)
    gateway.list_tables()
    gateway.describe_table("people")
    assert "Brookfield" in gateway.run_query("SELECT * FROM people")
    assert "detected by name: main.people.full_name (PERSON), main.people.email (EMAIL)" in caplog.text
    seen = capsys.readouterr()
    assert not [value for value in RAW + ["Brookfield"] if value in caplog.text + seen.err + seen.out]


def test_strict_startup_log_names_the_tokenized_columns(people_db, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    open_gateway(people_db, tmp_path, monkeypatch, "strict: true\n")
    assert "tokenized by strict mode: main.people.city (TEXT)" in caplog.text


def test_a_boolean_column_named_like_a_rule_stays_readable(tmp_path, monkeypatch):
    path = tmp_path / "flags.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE flags AS SELECT true AS is_mobile, true AS has_email, 'a@b.example' AS email")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--detected-file", str(DETECTED_FILE[0])]))
    assert table_rows(gateway.run_query("SELECT is_mobile, has_email, email FROM flags WHERE is_mobile"))[0][:2] == [
        "True",
        "True",
    ]


def test_a_struct_with_a_boolean_member_still_matches_the_name_rules(tmp_path, monkeypatch):
    path = tmp_path / "addr.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE homes AS SELECT {'street': 'Elm Road', 'verified': true} AS address, [true] AS flags")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--detected-file", str(DETECTED_FILE[0])]))
    assert table_rows(gateway.run_query("SELECT address FROM homes"))[0][0].startswith("ADDRESS_")


def test_strict_tokenizes_arrays_and_structs_even_when_their_type_names_no_text(tmp_path, monkeypatch):
    path = tmp_path / "nested.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE nested AS SELECT [1, 2] AS places, {'a': 1} AS home, 7 AS n")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    (tmp_path / "c.yaml").write_text("strict: true\n", encoding="utf-8")
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--config", str(tmp_path / "c.yaml")]))
    places, home, n = table_rows(gateway.run_query("SELECT places, home, n FROM nested"))[0]
    assert (places.startswith("TEXT_"), home.startswith("TEXT_"), n) == (True, True, "7")


@pytest.mark.parametrize(
    ("type_name", "tokenized"),
    [
        ("VARCHAR", True), ("character varying", True), ("text", True), ("STRING", True),
        ("json", True), ("jsonb", True), ("JSON", True), ("ARRAY", True), ("USER-DEFINED", True),
        ("RECORD", True), ("STRUCT<a STRING>", True), ("VARCHAR[]", True), ("MAP(VARCHAR, VARCHAR)", True),
        ("INTEGER", False), ("DATE", False), ("BOOLEAN", False), ("NUMERIC", False), ("TIMESTAMP", False),
    ],
)
def test_strict_covers_these_column_types(type_name, tokenized):
    assert holds_text(type_name) is tokenized


@pytest.mark.parametrize(
    ("column", "kind"),
    [
        ("firstname", "PERSON"), ("LastName", "PERSON"), ("fullname", "PERSON"), ("birthdate", "DATE"),
        ("dateofbirth", "DATE"), ("phonenumber", "PHONE"), ("emailaddress", "EMAIL"),
        ("zipcode", "ADDRESS"), ("zip_code", "ADDRESS"), ("postal_code", "ADDRESS"),
        ("email", "EMAIL"), ("E_Mail", "EMAIL"), ("mail", "EMAIL"), ("customerEmail", "EMAIL"),
        ("email_address", "EMAIL"), ("phone", "PHONE"), ("Mobile", "PHONE"), ("tel", "PHONE"),
        ("telephone", "PHONE"), ("billing_phone_number", "PHONE"),
        ("first_name", "PERSON"), ("last_name", "PERSON"), ("full_name", "PERSON"),
        ("surname", "PERSON"), ("given_name", "PERSON"), ("user_given_name", "PERSON"),
        ("birth_date", "DATE"), ("date_of_birth", "DATE"), ("dob", "DATE"),
        ("ssn", "ID"), ("national_id", "ID"), ("passport", "ID"), ("tax_id", "ID"),
        ("street", "ADDRESS"), ("address", "ADDRESS"), ("postcode", "ADDRESS"), ("zip", "ADDRESS"),
        ("street_address", "ADDRESS"), ("ip_address", "ADDRESS"),
        ("city", None), ("name", None), ("id", None), ("voicemail", None), ("email_verified", None),
        ("mail_sent_at", None), ("user_id", None),
    ],
)
def test_name_rules(column, kind):
    assert kind_for_name(column) == kind


def test_bad_detect_values_are_refused_and_a_bare_off_is_read_as_off(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("detect: sometimes\n", encoding="utf-8")
    with pytest.raises(ValueError, match="detect must be one of off, names, values"):
        load_settings(path)
    path.write_text("detect: off\nstrict: true\npublic: [a.b]\n", encoding="utf-8")
    settings = load_settings(path)
    assert (settings.detect, settings.strict, settings.public) == ("off", True, ["a.b"])
    assert load_settings(None).detect is None and load_settings(None).strict is False


def test_suggest_on_a_plain_install_proposes_by_name_and_says_how_to_check_values(
    people_db, monkeypatch, capsys
):
    # A None entry makes `import presidio_analyzer` fail, as on a plain install.
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)
    monkeypatch.setattr(
        "pseudogate.backends.DuckDBBackend.sample", lambda *a: pytest.fail("a plain install must not read rows")
    )
    main(["suggest", "--duckdb", str(people_db)])  # returns normally: exit status 0
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith("# For value checks too, install `pseudogate[presidio]` and the spaCy model")
    assert "# These are guesses: check each one before you rely on it." in out
    assert out[out.index("personal:") + 1 :] == [
        "  main.people.full_name: PERSON  # matched by column name",
        "  main.people.email: EMAIL  # matched by column name",
        "  main.people.mobile: PHONE  # matched by column name",
        "  main.people.dob: DATE  # matched by column name",
    ]


def test_suggest_with_presidio_still_finds_an_oddly_named_column_by_value(people_db, detector, monkeypatch, capsys):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    main(["suggest", "--duckdb", str(people_db)])
    assert "  main.people.contact: EMAIL  # 2 of 2 sampled values" in capsys.readouterr().out

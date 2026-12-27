"""JSON columns outside PHI mode: value detection checks them, and one that holds personal data is cleaned text.

The value scan reads a JSON cell the way cleaning does, string by string, and on MariaDB, where
a JSON column is text, it reads a text cell holding a JSON object or array the same way. A JSON
column found to hold personal data is cleaned text, never one token: selected whole, alone or
beside other columns, it comes back with each value found replaced, and a JSON operator, JSON
function, field read or filter on it is refused with reason free-text before the database is
called, on every database pseudogate serves. PHI mode cleans every JSON column without
sampling it. The people are made up.
"""

from __future__ import annotations

import ast
import json

import duckdb
import pytest
from conftest import DETECTED_FILE, TEST_KEY, expected_token, table_rows, watch_database
from test_phi_text import Marks

from pseudogate.backends import BigQueryBackend, BigQuerySettings
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.cli import _close, build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG
from pseudogate.gateway import GatewayError
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite
from pseudogate.valuescan import CELL_CHARS, ValueScan, read_saved

CONTACT = "Odalric Brisevaine"  # patient PT-0001's emergency contact in the demo clinic's intake JSON


def serve(*args: str, monkeypatch):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args([*args, "--detected-file", str(DETECTED_FILE[0])]))
    if gateway.scan:
        gateway.scan.join()
    return gateway


@pytest.fixture
def with_presidio(monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)


@pytest.fixture(params=["duckdb", "postgres", "mysql", "mariadb"])
def plain_clinic(request, clinic_duckdb, with_presidio, monkeypatch):
    """The demo clinic without PHI mode, with value detection, on each database; yields (gateway, database)."""
    if request.param == "duckdb":
        args = ["--duckdb", str(clinic_duckdb)]
    elif request.param == "postgres":
        args = ["--postgres", request.getfixturevalue("postgres_clinic"), "--schema", "clinic"]
    else:
        args = ["--mysql", request.getfixturevalue(f"{request.param}_clinic")]
    gateway = serve(*args, monkeypatch=monkeypatch)
    yield gateway, request.param
    _close(gateway)


def test_the_clinic_intake_comes_back_with_the_contact_replaced(plain_clinic):
    gateway, database = plain_clinic
    reply = gateway.run_query("SELECT id, intake FROM patients WHERE id = 'PT-0001'")
    assert CONTACT not in reply
    cell = table_rows(reply)[0][1]
    # The Postgres driver hands json back parsed, and a reply shows a dict as Python writes it.
    intake = ast.literal_eval(cell) if database == "postgres" else json.loads(cell)
    assert intake == {"allergies": "penicillin", "emergency_contact": expected_token("PERSON", CONTACT)}
    assert "intake (detected by values)" in gateway.list_tables()


JSON_READS = {
    "duckdb": [
        "SELECT intake->>'emergency_contact' FROM patients",
        "SELECT intake->'emergency_contact' FROM patients",
        "SELECT json_extract_string(intake, '$.emergency_contact') FROM patients",
        "SELECT json_extract(intake, '$.emergency_contact') FROM patients",
        "SELECT intake.emergency_contact FROM patients",
        "SELECT id FROM patients WHERE intake->>'allergies' = 'latex'",
    ],
    "postgres": [
        "SELECT intake->>'emergency_contact' FROM patients",
        "SELECT intake #>> '{emergency_contact}' FROM patients",
        "SELECT jsonb_extract_path_text(intake::jsonb, 'emergency_contact') FROM patients",
        "SELECT id FROM patients WHERE intake->>'allergies' = 'latex'",
    ],
    "mysql": [
        "SELECT intake->>'$.emergency_contact' FROM patients",
        "SELECT JSON_UNQUOTE(JSON_EXTRACT(intake, '$.emergency_contact')) FROM patients",
        "SELECT JSON_VALUE(intake, '$.emergency_contact') FROM patients",
        "SELECT id FROM patients WHERE JSON_EXTRACT(intake, '$.allergies') = 'latex'",
    ],
}
JSON_READS["mariadb"] = JSON_READS["mysql"]


def test_a_json_operator_function_field_or_filter_on_the_intake_is_refused_before_the_database(plain_clinic, monkeypatch):
    gateway, database = plain_clinic
    sent = watch_database(gateway, monkeypatch)
    for sql in JSON_READS[database]:
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query(sql)
        assert refusal.value.reason == "free-text", sql
        assert str(refusal.value).startswith("intake is text or JSON that pseudogate cleans"), sql
    assert sent == []


def test_a_bigquery_json_column_is_sampled_as_text_and_its_fields_refused(tmp_path, detector):
    # The table data API reads each column through the STRING field it is given, so a JSON
    # column's cells arrive as the document's text, as this stand-in hands them back.
    from google.cloud.bigquery.table import Row

    documents = [json.dumps({"allergies": "penicillin", "emergency_contact": CONTACT}), '{"allergies": "none"}']

    class Page(list):
        total_rows = len(documents)

    class Client:
        def list_rows(self, reference, selected_fields, max_results, start_index=0, **bounds):
            assert [(f.name, f.field_type) for f in selected_fields] == [("intake", "STRING")]
            return Page(Row((d,), {"intake": 0}) for d in documents[start_index : start_index + max_results])

    backend = BigQueryBackend(BigQuerySettings(project="demo-project", max_bytes=10**9), client=Client())
    patients = Table("clinic", "patients", [Column("id", "INT64"), Column("intake", "JSON")], database="demo-project")
    catalog = Catalog("bigquery", [patients], search_schemas=["clinic"], database="demo-project")
    scan = ValueScan(backend, catalog, detector, [], tmp_path / "pseudogate.detected.yaml")
    scan.start()
    scan.join()
    assert (patients.columns[1].kind, patients.columns[1].clean_text) == (None, True)
    for sql in ["SELECT JSON_VALUE(intake, '$.emergency_contact') FROM patients", "SELECT intake.emergency_contact FROM patients"]:
        with pytest.raises(Refused) as refusal:
            rewrite(sql, catalog, max_rows=100)
        assert refusal.value.reason == "free-text", sql


def json_table(tmp_path, rows: list[str | None]):
    path = tmp_path / "docs.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE docs (id INTEGER, body JSON)")
        con.executemany("INSERT INTO docs VALUES (?, ?)", list(enumerate(rows, 1)))
    return path


def test_a_document_longer_than_the_sample_cut_is_read_up_to_the_cut(tmp_path, with_presidio, monkeypatch):
    # The sample keeps a cell's first 1,000 characters, so the document no longer parses. Its
    # complete strings before the cut are checked one by one; read as one text, the finder
    # misses the name between the quotes and braces.
    long = json.dumps({"emergency_contact": CONTACT, "history": "Seen for a sprained ankle. " * 60})
    assert len(long) > CELL_CHARS
    gateway = serve("--duckdb", str(json_table(tmp_path, [long, '{"history": "none"}'])), monkeypatch=monkeypatch)
    try:
        listing = gateway.list_tables()
        reply = gateway.run_query("SELECT body FROM docs WHERE id = 1")
    finally:
        _close(gateway)
    assert "body (detected by values)" in listing
    assert CONTACT not in reply
    assert expected_token("PERSON", CONTACT) in reply


def test_json_documents_kept_in_a_text_column_are_read_string_by_string(tmp_path, with_presidio, monkeypatch):
    # Among plain notes, as an application may keep a form beside them in one text column.
    path = tmp_path / "notes.duckdb"
    rows = ["Prefers morning visits", json.dumps({"emergency_contact": CONTACT}), "Uses the side entrance", '{"allergies": "latex"}']
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE notes (id INTEGER, body VARCHAR)")
        con.executemany("INSERT INTO notes VALUES (?, ?)", list(enumerate(rows, 1)))
    gateway = serve("--duckdb", str(path), monkeypatch=monkeypatch)
    try:
        listing = gateway.list_tables()
        reply = gateway.run_query("SELECT body FROM notes WHERE id = 2")
    finally:
        _close(gateway)
    assert "body (detected by values)" in listing
    assert json.loads(table_rows(reply)[0][0]) == {"emergency_contact": expected_token("PERSON", CONTACT)}


def test_a_secret_field_marks_a_json_column_without_the_presidio_extra(tmp_path, monkeypatch):
    # The value has no known key prefix, so only its field's name says it is a secret, as cleaning reads it.
    secret = "q8Lr2mZt7Vb4Nx"
    path = json_table(tmp_path, [json.dumps({"service": "billing", "api_key": secret}), '{"service": "mail"}'])
    gateway = serve("--duckdb", str(path), monkeypatch=monkeypatch)
    try:
        assert "body (detected by values)" in gateway.list_tables()
        reply = gateway.run_query("SELECT body FROM docs WHERE id = 1")
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query("SELECT body->>'api_key' FROM docs")
    finally:
        _close(gateway)
    assert secret not in reply
    assert json.loads(table_rows(reply)[0][0]) == {"service": "billing", "api_key": expected_token("SECRET", secret)}
    assert refusal.value.reason == "free-text"


def test_a_json_column_with_nothing_personal_is_served_as_stored_and_its_fields_read(tmp_path, with_presidio, monkeypatch):
    path = json_table(tmp_path, ['{"allergies": "penicillin"}', '{"allergies": "none"}', '{"allergies": "latex"}'])
    gateway = serve("--duckdb", str(path), monkeypatch=monkeypatch)
    try:
        assert "detected by values" not in gateway.list_tables()
        rows = table_rows(gateway.run_query("SELECT id FROM docs WHERE body->>'allergies' = 'latex'"))
    finally:
        _close(gateway)
    assert rows == [["3"]]


def test_a_json_column_of_whole_names_is_cleaned_text_not_one_token(tmp_path, with_presidio, monkeypatch):
    # As a text column it would become PERSON tokens of the whole value; a JSON column keeps its
    # shape, here a JSON string, with the name inside replaced.
    names = ["Kenji Bauer", "Ana Farah", "Tomasz Wirth", "Ines Okafor"]
    gateway = serve("--duckdb", str(json_table(tmp_path, [json.dumps(n) for n in names])), monkeypatch=monkeypatch)
    try:
        body = next(c for c in gateway.catalog.tables[0].columns if c.name == "body")
        rows = table_rows(gateway.run_query("SELECT body FROM docs WHERE id = 1"))
    finally:
        _close(gateway)
    assert (body.kind, body.clean_text) == (None, True)
    assert rows == [[json.dumps(expected_token("PERSON", "Kenji Bauer"))]]


def test_a_detections_file_saved_before_checks_the_json_column_at_the_next_start(clinic_duckdb, with_presidio, monkeypatch):
    # A file the scan wrote when it skipped JSON lists the other text columns as checked.
    DETECTED_FILE[0].write_text("scanned:\n  main.patients: [notes]\ndetected: []\n", encoding="utf-8")
    gateway = serve("--duckdb", str(clinic_duckdb), monkeypatch=monkeypatch)
    try:
        assert CONTACT not in gateway.run_query("SELECT intake FROM patients WHERE id = 'PT-0001'")
    finally:
        _close(gateway)
    assert "intake" in read_saved(DETECTED_FILE[0]).scanned["main.patients"]


def test_phi_mode_samples_no_json_column(clinic_duckdb, monkeypatch):
    # PHI mode cleans every JSON column with the phi extra whatever a sample holds, so its scan reads none.
    monkeypatch.setattr("pseudogate.phitext.available", lambda: True)
    monkeypatch.setattr("pseudogate.phitext.load_finder", lambda: Marks())
    gateway = serve("--duckdb", str(clinic_duckdb), "--config", str(CLINIC_CONFIG), "--phi", monkeypatch=monkeypatch)
    try:
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query("SELECT intake->>'emergency_contact' FROM patients")
    finally:
        _close(gateway)
    scanned = read_saved(DETECTED_FILE[0]).scanned["main.patients"]
    assert "notes" in scanned and "intake" not in scanned
    assert refusal.value.reason == "phi-text"


def test_approved_format_parity_nested_documents_and_typed_cells():
    from pathlib import Path
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cases = json.loads((Path(__file__).parent / "fixtures/format_parity/cases.json").read_text())
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    token = expected_token("EMAIL", "ada@example.test")
    source = cases["nested"]["source"]
    expected = cases["nested"]["expected"]
    expected["records"][0]["message"] = f"Email: {token}"
    expected["arguments"] = json.dumps({"contact": token, "items": [False, 42]}, separators=(",", ":"))
    for native in (False, True):
        result = cleaner.clean_value(json.dumps(source), json_keys=native, content_policy=True)
        actual = json.loads(result)
        assert json.loads(actual.pop("arguments")) == json.loads(expected["arguments"])
        assert actual == {k: v for k, v in expected.items() if k != "arguments"}
        assert actual["records"][0]["safe"][2] is True
    from decimal import Decimal
    from pseudogate.backends import Result

    typed_case = cases["typed"]
    typed_case["source"][0]["amount"] = Decimal("123456789.123456789")
    expected_typed = typed_case["expected"]
    expected_typed[0]["message"] = token
    expected_typed[0]["amount"] = Decimal("123456789.123456789")
    result = Result(["payload"], [(typed_case["source"],)], False, types=[typed_case["type"]])
    cleaned = cleaner.clean(result, content_policy=True)
    assert cleaned.rows == [(expected_typed,)]
    assert cleaned.rows[0][0][0]["active"] is False
    assert (cleaned.columns, cleaned.types, cleaned.truncated) == (result.columns, result.types, False)


def test_approved_format_parity_dynamic_key_collision_and_known_key():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    from pathlib import Path

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    token = expected_token("EMAIL", "ada@example.test")
    case = json.loads((Path(__file__).parent / "fixtures/format_parity/cases.json").read_text())["collision"]
    source = {k.replace(case["replacement"], token): v for k, v in case["source"].items()}
    expected = [(k.replace(case["replacement"], token), v) for k, v in case["expected_pairs"]]
    for native in (False, True):
        result = cleaner.clean_value(json.dumps(source), json_keys=native, content_policy=True)
        assert list(json.loads(result).items()) == expected
    assert cleaner.clean_value("Email: ada@example.test", content_policy=True) == f"Email: {token}"


def test_approved_format_parity_scans_field_shaped_sensitive_keys():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    secret = "sk_test_1234567890abcdef"
    token = expected_token("SECRET", secret)
    source = json.dumps({secret: "first", token: "second"})
    for native in (False, True):
        result = cleaner.clean_value(source, json_keys=native, content_policy=True)
        assert list(json.loads(result).items()) == [(token, "first"), (f"{token} (2)", "second")]
    assert secret in cleaner.clean_value(source, json_keys=True)


def test_approved_format_parity_preserves_exact_numbers_and_handles_invalid_inputs():
    from decimal import Decimal
    from pseudogate.freetext import CELL_WITHHELD, MAX_CELL_CHARS, WITHHELD, Cleaner, JSON_WITHHELD, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    token = expected_token("EMAIL", "ada@example.test")
    source = '{"safe": [9007199254740993, 1.234567890123456789, 1e+300, true, null], "email": "ada@example.test"}'
    for native in (False, True):
        result = cleaner.clean_value(source, json_keys=native, content_policy=True)
        assert '9007199254740993' in result
        assert '1.234567890123456789' in result
        assert '1e+300' in result
        decoded = json.loads(result, parse_float=Decimal)
        assert type(decoded["safe"][0]) is int and decoded["safe"][0] == 9007199254740993
        assert type(decoded["safe"][1]) is Decimal and decoded["safe"][1] == Decimal("1.234567890123456789")
        assert type(decoded["safe"][2]) is Decimal and decoded["safe"][2] == Decimal("1e+300")
        assert decoded["safe"][3] is True and decoded["safe"][4] is None
        assert decoded["email"] == token
    malformed = '{"contact": "ada@example.test"'
    assert cleaner.clean_value(malformed, content_policy=True) == malformed.replace("ada@example.test", token)
    assert cleaner.clean_value(malformed, json_keys=True, content_policy=True) == JSON_WITHHELD
    assert cleaner.clean_value({"unsafe": b"ada@example.test"}, content_policy=True) == CELL_WITHHELD
    assert cleaner.clean_value("a" * (MAX_CELL_CHARS + 1), content_policy=True) == WITHHELD


def test_approved_format_parity_known_key_policy_does_not_change_default():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    source = '{"national_id": "ABC-8726"}'
    token = expected_token("ID", "ABC-8726")
    assert json.loads(cleaner.clean_value(source, content_policy=True)) == {"national_id": token}
    assert json.loads(cleaner.clean_value(source, json_keys=True, content_policy=True)) == {"national_id": token}
    assert json.loads(cleaner.clean_value(source)) == {"national_id": "ABC-8726"}


def test_approved_format_parity_backend_values_match_a_labeled_column(tmp_path):
    from sqlglot import exp
    from pseudogate.backends import DuckDBBackend
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.rewrite import Rewritten
    from pseudogate.tokens import TokenKey, token_sql

    path = tmp_path / "parity.duckdb"
    document = '{"detail":"ada@example.test","nested":"{\\"value\\":\\"ada@example.test\\"}"}'
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE docs (email VARCHAR, text_doc VARCHAR, native_doc JSON, typed STRUCT(message VARCHAR, active BOOLEAN)[])")
        con.execute("INSERT INTO docs VALUES (?, ?, ?::JSON, [{'message': ?, 'active': false}])", [
            "ada@example.test", document, document, "ada@example.test"
        ])
    key = TokenKey(TEST_KEY.encode())
    labeled = token_sql(exp.column("email"), "EMAIL", "duckdb").sql(dialect="duckdb")
    backend = DuckDBBackend(str(path))
    try:
        result = backend.execute(Rewritten(sql=f"SELECT {labeled} AS email, text_doc, native_doc, typed FROM docs", tables=[], uses_key=True), key, 10)
    finally:
        backend.close()
    cleaned = Cleaner(key, PatternDetector()).clean(result, only=frozenset({1, 2, 3}), json_keys_at=frozenset({2}), content_policy=True)
    reference, text, native, typed = cleaned.rows[0]
    assert reference == expected_token("EMAIL", "ada@example.test")
    for document in (text, native):
        parsed = json.loads(document)
        assert parsed["detail"] == reference
        assert json.loads(parsed["nested"]) == {"value": reference}
    assert typed == [{"message": reference, "active": False}]
    assert typed[0]["active"] is False
    assert (cleaned.columns, cleaned.types, cleaned.truncated) == (result.columns, result.types, result.truncated)


def test_approved_format_parity_withholds_unencodable_broad_output():
    from pseudogate.freetext import CELL_WITHHELD, Cleaner, JSON_WITHHELD, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    document = '{"message":"\\ud800", "safe": 1.234567890123456789}'
    assert cleaner.clean_value(document, content_policy=True) == CELL_WITHHELD
    assert cleaner.clean_value(document, json_keys=True, content_policy=True) == JSON_WITHHELD
    assert cleaner.clean_value([{"message": "\ud800"}], content_policy=True) == CELL_WITHHELD
    assert cleaner.clean_value({"\ud800": "safe"}, content_policy=True) == CELL_WITHHELD
    assert json.loads(cleaner.clean_value('{"message":"café"}', content_policy=True)) == {"message": "café"}


def test_approved_format_parity_keeps_typed_tuple_descendants_and_serialized_known_values():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    token = expected_token("EMAIL", "ada@example.test")
    typed = {"address": [{"parts": ("ada@example.test",)}]}
    assert cleaner.clean_value(typed, content_policy=True) == {"address": [{"parts": (token,)}]}
    nested = '{ "contact": "ada@example.test", "safe": true }'
    for native in (False, True):
        result = cleaner.clean_value(json.dumps({"address": nested}), json_keys=native, content_policy=True)
        inner = json.loads(json.loads(result)["address"])
        assert inner == {"contact": token, "safe": True}
        assert inner["safe"] is True
    names_only = json.loads(cleaner.clean_value(json.dumps({"address": nested}), json_keys=True))
    assert names_only["address"] == expected_token("ADDRESS", nested)
    cleaned = cleaner.clean_value({"address": nested}, content_policy=True)
    assert json.loads(cleaned["address"]) == {"contact": token, "safe": True}


def test_approved_format_parity_keeps_inspected_safe_json_spelling():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    inner = ' { "ok" : true, "amount" : 1.0000 } '
    text = json.dumps({"message": inner}, separators=(",", ":"))
    assert cleaner.clean_value(text, content_policy=True) == text
    assert json.loads(cleaner.clean_value(text, json_keys=True, content_policy=True))["message"] == inner
    assert cleaner.clean_value({"message": inner}, content_policy=True)["message"] == inner


def test_approved_format_parity_withholds_duplicate_json_members():
    from pseudogate.freetext import CELL_WITHHELD, Cleaner, JSON_WITHHELD, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    duplicate = '{"item":"ada@example.test", "item":"safe"}'
    assert cleaner.clean_value(duplicate, content_policy=True) == CELL_WITHHELD
    assert cleaner.clean_value(duplicate, json_keys=True, content_policy=True) == JSON_WITHHELD
    assert cleaner.clean_value(json.dumps({"inner": duplicate}), content_policy=True) == CELL_WITHHELD
    assert cleaner.clean_value({"inner": duplicate}, content_policy=True) == CELL_WITHHELD
    malformed = duplicate + ' trailing'
    assert cleaner.clean_value(malformed, content_policy=True) == malformed.replace(
        'ada@example.test', expected_token('EMAIL', 'ada@example.test')
    )


def test_approved_format_parity_applies_known_key_rules_to_serialized_arrays():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    token = expected_token("ADDRESS", "North Hall")
    inner = '["North Hall", null, true]'
    for native in (False, True):
        result = cleaner.clean_value(json.dumps({"address": inner}), json_keys=native, content_policy=True)
        values = json.loads(json.loads(result)["address"])
        assert values == [token, None, True]
        assert values[2] is True
    typed = cleaner.clean_value({"address": inner}, content_policy=True)
    assert json.loads(typed["address"]) == [token, None, True]
    direct = cleaner.clean_value({"address": ["North Hall", None, True]}, content_policy=True)
    assert direct["address"] == [token, None, True]


def test_approved_format_parity_preserves_legacy_recursion_failure():
    from pseudogate.freetext import CELL_WITHHELD, Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    nested = []
    for _ in range(1200):
        nested = [nested]
    assert cleaner.clean_value(nested, content_policy=True) == CELL_WITHHELD
    with pytest.raises(RecursionError):
        cleaner.clean_value(nested)


def test_approved_format_parity_legacy_native_checks_only_returned_encoding():
    from pseudogate.freetext import Cleaner, JSON_WITHHELD, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    nested = '{"message":"\\ud800"}'
    document = json.dumps({"address": nested})
    legacy = cleaner.clean_value(document, json_keys=True)
    assert json.loads(legacy) == {"address": expected_token("ADDRESS", nested)}
    assert cleaner.clean_value(document, json_keys=True, content_policy=True) == JSON_WITHHELD


@pytest.mark.parametrize(("message", "expected"), [
    ("🛒 DOB: 04/16/1986.", "🛒 DOB: " + expected_token("DATE", "04/16/1986") + "."),
    ("Cafe\u0301: member ID: AB-123456.", "Cafe\u0301: member ID: " + expected_token("ID", "AB-123456") + "."),
    ("Cafe\u0301 🛒 order ID: AB-123456.", "Cafe\u0301 🛒 order ID: AB-123456."),
])
def test_approved_format_parity_decodes_contextual_identifiers_across_wrappers(message, expected):
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    for ensure_ascii in (False, True):
        document = json.dumps({"message": message}, ensure_ascii=ensure_ascii)
        for native in (False, True):
            result = cleaner.clean_value(document, json_keys=native, content_policy=True)
            assert json.loads(result)["message"] == expected
        assert json.loads(cleaner.clean_value(document, json_keys=True))["message"] == expected
    assert cleaner.clean_value(message, content_policy=True) == expected
    assert cleaner.clean_value({"message": message}, content_policy=True)["message"] == expected


@pytest.mark.parametrize("native", [False, True])
def test_approved_format_parity_nested_precision_survives_masked_sibling(native):
    from decimal import Decimal
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    inner = '{"values":[0.12345678901234567890123456789,900719925474099312345,1.234567890123456789e-200],"contact":"ada@example.test"}'
    document = json.dumps({"nested": [{"arguments": inner}]})
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    result = cleaner.clean_value(document, json_keys=native, content_policy=True, mark="[masked]")
    payload = json.loads(result)["nested"][0]["arguments"]
    decoded = json.loads(payload, parse_float=Decimal)
    assert decoded["values"] == [Decimal("0.12345678901234567890123456789"), 900719925474099312345, Decimal("1.234567890123456789e-200")]
    assert type(decoded["values"][1]) is int
    assert decoded["contact"] == "[masked]"
    assert "1.234567890123456789e-200" in payload


@pytest.mark.parametrize("native", [False, True])
def test_approved_format_parity_withholds_escaped_duplicate_members(native):
    from pseudogate.freetext import CELL_WITHHELD, Cleaner, JSON_WITHHELD, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    document = '{"item":"ada@example.test", "\\u0069tem":"ordinary"}'
    assert cleaner.clean_value(document, json_keys=native, content_policy=True) == (JSON_WITHHELD if native else CELL_WITHHELD)
    nested = json.dumps({"payload": document})
    assert cleaner.clean_value(nested, json_keys=native, content_policy=True) == (JSON_WITHHELD if native else CELL_WITHHELD)


@pytest.mark.parametrize("native", [False, True])
def test_approved_format_parity_keeps_occupied_collision_suffix_order(native):
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    token = expected_token("EMAIL", "ada@example.test")
    source = {f"{token} (2)": "literal", "ada@example.test": "first", token: "second"}
    result = cleaner.clean_value(json.dumps(source), json_keys=native, content_policy=True)
    assert list(json.loads(result).items()) == [(f"{token} (2)", "literal"), (token, "first"), (f"{token} (3)", "second")]


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_approved_format_parity_counts_nested_cell_text_at_limit(offset):
    from pseudogate.freetext import MAX_CELL_CHARS, Cleaner, PatternDetector, WITHHELD
    from pseudogate.tokens import TokenKey

    size = MAX_CELL_CHARS + offset
    tail = "ada@example.test"
    text = " " * (size - len("payload") - len(tail)) + tail
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    result = cleaner.clean_value({"payload": [text]}, mark="[masked]", content_policy=True)
    if offset > 0:
        assert result == WITHHELD
    else:
        assert result == {"payload": [text[:-len(tail)] + "[masked]"]}


def test_approved_format_parity_decodes_quoted_json_leaves():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    wrapped = '"ada\\u0040example.test"'
    token = expected_token("EMAIL", "ada@example.test")
    for native in (False, True):
        result = cleaner.clean_value(json.dumps({"message": wrapped}), json_keys=native, content_policy=True)
        assert json.loads(json.loads(result)["message"]) == token
    assert json.loads(cleaner.clean_value({"message": wrapped}, content_policy=True)["message"]) == token
    address = '"North Hall"'
    result = cleaner.clean_value({"address": address}, content_policy=True)
    assert json.loads(result["address"]) == expected_token("ADDRESS", "North Hall")
    for native in (False, True):
        result = cleaner.clean_value(json.dumps({"address": address}), json_keys=native, content_policy=True)
        assert json.loads(json.loads(result)["address"]) == expected_token("ADDRESS", "North Hall")
    double_wrapped = json.dumps(wrapped)
    cleaned = cleaner.clean_value({"message": double_wrapped}, content_policy=True)["message"]
    assert json.loads(json.loads(cleaned)) == token
    malformed = '"ada\\u0040example.test'
    assert cleaner.clean_value(malformed, content_policy=True) == malformed
    assert cleaner.clean_value(wrapped) == wrapped


def test_approved_format_parity_inspects_serialized_composite_keys():
    from pseudogate.freetext import Cleaner, PatternDetector
    from pseudogate.tokens import TokenKey

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    raw_key = '{"ref":"ada\\u0040example.test"}'
    token = expected_token("EMAIL", "ada@example.test")
    protected_key = json.dumps({"ref": token})
    source = {raw_key: "first", protected_key: "second"}
    for native in (False, True):
        result = cleaner.clean_value(json.dumps(source), json_keys=native, content_policy=True)
        assert list(json.loads(result).items()) == [(protected_key, "first"), (protected_key + " (2)", "second")]
    assert list(cleaner.clean_value(source, content_policy=True).items()) == [(protected_key, "first"), (protected_key + " (2)", "second")]

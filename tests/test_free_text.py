"""Free-text cleaning: names, emails and phones inside text cells become the same tokens.

Intent: clean names, emails and phone numbers found inside
free-text cells of a result with the same tokens a labeled column gives. Nothing raw may leak, so a failure withholds the
result. The demo notes in src/pseudogate/demo/shop.sql quote customers 7 and 1 exactly as
the customers table spells them.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from conftest import TEST_KEY, TOP_CUSTOMER, expected_token, open_gateway, table_rows

from pseudogate.backends import Result
from pseudogate.cli import build_gateway, parse_args
from pseudogate.config import load_settings
from pseudogate.demo import DEMO_CONFIG
from pseudogate.freetext import MAX_CELL_CHARS, WITHHELD, Cleaner, DetectionError, Detector
from pseudogate.gateway import GatewayError
from pseudogate.tokens import TokenKey

KENJI = expected_token("PERSON", "Kenji Bauer")
KENJI_EMAIL = expected_token("EMAIL", "kenji.bauer@example.com")
KENJI_PHONE = expected_token("PHONE", "+1-202-555-0106")
ANA = expected_token("PERSON", "Ana Farah")
ANA_EMAIL = expected_token("EMAIL", "ana.farah@example.com")
NOTE_RAW = ["Kenji Bauer", "kenji.bauer@example.com", "+1-202-555-0106", "Ana Farah", "ana.farah@example.com"]


@pytest.fixture
def cleaning_gateway(backend_source, monkeypatch, detector):
    # Loading the spaCy model takes seconds, so the session detector stands in for each new one.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway(*backend_source, "--clean-free-text", monkeypatch=monkeypatch)
    yield gateway
    gateway.backend.close()


def notes(gateway, where: str) -> list[str]:
    reply = gateway.run_query(f"SELECT note FROM support_notes WHERE {where} ORDER BY id")
    return [row[0] for row in table_rows(reply)]


def test_names_emails_and_phones_in_notes_become_tokens(cleaning_gateway):
    assert notes(cleaning_gateway, "id IN (1, 2, 3)") == [
        f"{KENJI} called from {KENJI_PHONE} about a late parcel. Send the update to {KENJI_EMAIL}.",
        f"{ANA} asked us to write to {ANA_EMAIL} instead of her old address.",
        f"{KENJI} wants the same gift wrap as last order. Call {KENJI_PHONE} after 5pm.",
    ]


def test_token_in_a_note_is_the_token_of_the_labeled_column(cleaning_gateway):
    column = cleaning_gateway.run_query("SELECT full_name, email, phone FROM customers WHERE id = 7")
    assert table_rows(column) == [[KENJI, KENJI_EMAIL, KENJI_PHONE]]
    assert all(token in notes(cleaning_gateway, "id = 1")[0] for token in table_rows(column)[0])


def test_notes_without_personal_data_come_back_unchanged(cleaning_gateway):
    assert notes(cleaning_gateway, "id IN (4, 5)") == [
        "Parcel left with the neighbour. Customer was happy with the quick delivery.",
        "Refund of order 1004 approved by the shop team.",
    ]


def test_no_raw_value_reaches_the_agent(cleaning_gateway):
    everything = "\n".join(
        [
            cleaning_gateway.run_query("SELECT * FROM support_notes"),
            cleaning_gateway.describe_table("support_notes"),
        ]
    )
    assert not [raw for raw in NOTE_RAW if raw in everything]


def test_text_inside_a_list_cell_is_cleaned(demo_duckdb, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway("duckdb", str(demo_duckdb), "--clean-free-text", monkeypatch=monkeypatch)
    try:
        reply = gateway.run_query("SELECT [note] FROM support_notes WHERE id = 2")
    finally:
        gateway.backend.close()
    assert ANA in reply and ANA_EMAIL in reply
    assert not [raw for raw in NOTE_RAW if raw in reply]


def test_a_token_already_in_the_text_is_left_alone(cleaning_gateway):
    reply = cleaning_gateway.run_query("SELECT 'Write to ' || email FROM customers WHERE id = 7")
    assert table_rows(reply) == [[f"Write to {KENJI_EMAIL}"]]


def test_without_the_option_notes_are_returned_as_stored(backend_source, monkeypatch):
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    try:
        assert TOP_CUSTOMER["email"] in notes(gateway, "id = 1")[0]
    finally:
        gateway.backend.close()


def test_a_failure_withholds_the_result_and_quotes_nothing(cleaning_gateway, caplog):
    class Broken:
        def analyze(self, text, **_):
            raise ValueError(f"cannot read {text}")

    cleaning_gateway.cleaner = Cleaner(cleaning_gateway.key, Detector(Broken()))
    with pytest.raises(GatewayError) as refusal:
        cleaning_gateway.run_query("SELECT note FROM support_notes WHERE id = 1")
    assert "withheld" in str(refusal.value)
    assert not [raw for raw in NOTE_RAW if raw in str(refusal.value) + caplog.text]


def test_a_cell_too_long_to_clean_is_withheld(cleaning_gateway):
    reply = cleaning_gateway.run_query(f"SELECT repeat('a', {MAX_CELL_CHARS + 1})")
    assert table_rows(reply) == [[WITHHELD]]


def test_empty_and_null_cells_pass_through(cleaning_gateway):
    reply = cleaning_gateway.run_query("SELECT '', NULL, 7")
    assert table_rows(reply) == [["", "NULL", "7"]]


def test_overlapping_spans_keep_the_first_and_longest():
    def result(kind, start, end):
        return SimpleNamespace(entity_type=kind, start=start, end=end)

    text = "write to Kenji Bauer@example.com"
    analyzer = SimpleNamespace(
        analyze=lambda **_: [result("PERSON", 9, 20), result("EMAIL_ADDRESS", 9, 32), result("PERSON", 15, 20)]
    )
    spans = Detector(analyzer).find(text)
    assert [(s.kind, text[s.start : s.end]) for s in spans] == [("EMAIL", "Kenji Bauer@example.com")]


def test_a_detector_error_says_only_its_class():
    class Broken:
        def analyze(self, text, **_):
            raise ValueError(f"cannot read {text}")

    with pytest.raises(DetectionError) as error:
        Detector(Broken()).find("Kenji Bauer")
    assert str(error.value) == "Presidio failed with ValueError"


def test_token_computed_in_python_matches_the_database_token(gateway):
    key = TokenKey(TEST_KEY.encode())
    reply = gateway.run_query("SELECT email FROM customers WHERE id = 7")
    assert table_rows(reply) == [[key.token("EMAIL", TOP_CUSTOMER["email"])]]
    assert key.token("EMAIL", TOP_CUSTOMER["email"]) == expected_token("EMAIL", TOP_CUSTOMER["email"])


def test_missing_presidio_stops_startup_with_the_fix(demo_duckdb, monkeypatch):
    monkeypatch.undo()  # the shared plain-install stand-in would hide the real error
    monkeypatch.setitem(sys.modules, "presidio_analyzer", None)
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = parse_args(["--duckdb", str(demo_duckdb), "--config", str(DEMO_CONFIG), "--clean-free-text"])
    with pytest.raises(RuntimeError, match=r"pip install 'pseudogate\[presidio\]'"):
        build_gateway(args)


def test_config_turns_cleaning_on_and_checks_its_shape(tmp_path):
    path = tmp_path / "pseudogate.yaml"
    path.write_text("clean_free_text: true\n")
    assert load_settings(path).clean_free_text is True
    path.write_text("clean_free_text: yes please\n")
    with pytest.raises(ValueError, match="clean_free_text must be true or false"):
        load_settings(path)


def test_a_database_error_that_quotes_a_note_is_cleaned(cleaning_gateway):
    with pytest.raises(GatewayError) as refusal:
        cleaning_gateway.run_query("SELECT CAST(note AS INTEGER) FROM support_notes WHERE id = 1")
    assert "rejected the query" in str(refusal.value)
    assert not [raw for raw in NOTE_RAW if raw in str(refusal.value)]


def test_names_inside_dict_keys_are_cleaned(detector):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), detector)
    result = cleaner.clean(Result(["j"], [({"Ana Farah": 2, "late parcel": 1},)], truncated=False))
    assert result.rows == [({ANA: 2, "late parcel": 1},)]


def test_keys_that_clean_to_the_same_token_keep_both_entries(detector):
    # A key that is already Ana's token and her raw name clean to one key; the second is
    # numbered rather than dropped, so the reply holds every entry the database returned.
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), detector)
    result = cleaner.clean(Result(["j"], [({"Ana Farah": 2, ANA: 3},)], truncated=False))
    assert result.rows == [({ANA: 2, f"{ANA} (2)": 3},)]


def test_a_nested_cell_over_the_size_limit_is_withheld_whole():
    class Counting:
        calls = 0

        def analyze(self, text, **_):
            Counting.calls += 1
            return []

    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), Detector(Counting()))
    half = MAX_CELL_CHARS // 2 + 1
    cell = ["a" * half, {"b" * half: 1}]
    assert cleaner.clean_value(cell) == WITHHELD
    assert Counting.calls == 0


def test_a_span_inside_an_existing_token_is_dropped():
    text = f"Write to {KENJI_EMAIL} today"
    start = text.index("EMAIL_")
    analyzer = SimpleNamespace(
        analyze=lambda **_: [SimpleNamespace(entity_type="PERSON", start=start + 2, end=start + 9)]
    )
    assert Detector(analyzer).find(text) == []


def test_a_missing_spacy_model_stops_startup_without_downloading(monkeypatch):
    monkeypatch.setattr("spacy.util.is_package", lambda name: False)
    monkeypatch.setattr("spacy.cli.download", lambda *a, **k: pytest.fail("the model must not be downloaded"))
    with pytest.raises(RuntimeError, match="python -m spacy download en_core_web_lg"):
        Detector()

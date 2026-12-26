"""Lap times do not look like phone numbers, without losing regional phone formats."""

import json

import pytest
from conftest import TEST_KEY, expected_token

from pseudogate.freetext import CLEANING_ENTITY_KINDS, Cleaner, PatternDetector
from pseudogate.suggest import classify_values
from pseudogate.tokens import TokenKey


@pytest.fixture(params=["plain", "presidio"])
def phone_finder(request):
    return PatternDetector() if request.param == "plain" else request.getfixturevalue("detector")


def test_lap_times_do_not_label_a_column(phone_finder):
    assert classify_values(phone_finder, ["1:16.806", "12:16.806", "00:01:16.806"]) is None


def phone_spans(finder, text):
    spans = finder.spans(text, CLEANING_ENTITY_KINDS)
    return [text[span.start : span.end] for span in sorted(spans, key=lambda s: s.start) if span.kind == "PHONE"]


@pytest.mark.parametrize(
    ("text", "phones"),
    [
        ("Lap 1:16.806; call (202) 555-0142.", ["(202) 555-0142"]),
        ("Call +44 20 7946 0958; lap 12:16.806.", ["+44 20 7946 0958"]),
        ("Lap 00:01:16.806, split 0:16.806.", []),
    ],
    ids=["lap-before-phone", "lap-after-phone", "repeated-times"],
)
def test_lap_times_do_not_hide_nearby_phones(phone_finder, text, phones):
    assert phone_spans(phone_finder, text) == phones


def test_clean_text_keeps_the_lap_time_but_tokens_the_adjacent_contacts(phone_finder):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), phone_finder)
    phone, email = "(202) 555-0142", "pit@example.com"
    assert cleaner.clean_text(f"Lap 1:16.806; call {phone} or email {email}.") == (
        f"Lap 1:16.806; call {expected_token('PHONE', phone)} or email {expected_token('EMAIL', email)}."
    )


@pytest.mark.parametrize(
    ("text", "phone"),
    [
        ("Contact 2:2025550142", "2025550142"),
        ("(202) 555-0142 ext. 42", "(202) 555-0142 ext. 42"),
        ("Phone: 16.806", "16.806"),
        ("Phone 1:16.806", "16.806"),
        ("Tel. # 2:16.806", "16.806"),
        ("0600123", "0600123"),
        ("03023125000123", "03023125000123"),
        ("+49 30 23125000321", "+49 30 23125000321"),
    ],
    ids=[
        "number-after-colon", "extension", "seconds-alone", "numbered-phone", "numbered-tel",
        "bare-short", "bare-long", "formatted-long",
    ],
)
def test_presidio_keeps_phone_formats(detector, text, phone):
    assert phone_spans(detector, text) == [phone]


def test_presidio_still_labels_a_column_of_bare_full_phone_numbers(detector):
    assert classify_values(detector, ["2025550142", "2025550143"]) == ("PHONE", 2)


def test_value_scan_finds_a_number_after_an_explicit_numbered_phone_label(detector):
    assert classify_values(detector, ["Phone 1:16.806"]) == (None, 1)


@pytest.mark.parametrize("label", ["Lap 1:", "Phone 1:"])
def test_cleaning_uses_phone_context_across_a_chunk_start(detector, monkeypatch, label):
    from pseudogate import freetext

    number, adjacent = "16.806", "(202) 555-0142"
    ending = " ok" * 80
    text = f"{label}{number}; call {adjacent}." + ending
    cut = len(label)
    monkeypatch.setattr(freetext, "chunks", lambda _: [(0, len(text) - 1), (cut, len(text))])
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), detector)
    value = expected_token("PHONE", number) if label.startswith("Phone") else number
    expected = f"{label}{value}; call {expected_token('PHONE', adjacent)}." + ending
    assert cleaner.clean_text(text) == expected
    assert json.loads(cleaner.clean_value(json.dumps({"note": text}), json_keys=True)) == {"note": expected}

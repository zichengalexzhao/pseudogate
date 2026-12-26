"""Text on a plain install: fixed patterns find email addresses and phone numbers inside it.

Intent: on a plain install (no presidio extra) a free-text column came back as stored, so the
demo's support note showed a customer's phone number and email address. Now the startup value
scan checks text columns by fixed patterns, a column that holds an email address or a phone
number is treated as cleaned text, and what the patterns find comes back as the token the
presidio extra's cleaning writes. Names inside text are found only with the extra, and check,
schema, list_tables, describe_table and the server instructions say so.
"""

from __future__ import annotations

import re

import duckdb
import pytest
from conftest import TEST_KEY, expected_token, table_rows, watch_database
from test_conversation_logs import DB_PASSWORD, INES_ADDRESS, INES_EMAIL, OPENAI_KEY, TOMASZ_ADDRESS, TOMASZ_EMAIL
from test_free_text import ANA_EMAIL, KENJI_EMAIL, KENJI_PHONE

from pseudogate.cli import _close, build_gateway, main, parse_args
from pseudogate.freetext import CLEANING_ENTITY_KINDS, Cleaner
from pseudogate.gateway import GatewayError
from pseudogate.server import build_server
from pseudogate.tokens import TokenKey

NAMES_CAVEAT = "Names inside text are found only with the presidio extra"


def test_the_demo_note_returns_tokens_for_the_phone_and_the_email(presidio_missing, gateway):
    reply = gateway.run_query("SELECT note FROM support_notes WHERE id IN (1, 2) ORDER BY id")
    assert [row[0] for row in table_rows(reply)] == [
        f"Kenji Bauer called from {KENJI_PHONE} about a late parcel. Send the update to {KENJI_EMAIL}.",
        f"Ana Farah asked us to write to {ANA_EMAIL} instead of her old address.",
    ]


def test_clean_free_text_help_distinguishes_returned_text_from_sampling(capsys):
    with pytest.raises(SystemExit) as finished:
        parse_args(["--help"])
    assert finished.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "in returned text, including JSON; recognizes birth dates and IDs with explicit cues" in help_text
    assert "separate from startup value detection" in help_text


def test_check_no_longer_reports_the_note_as_stored(presidio_missing, capsys, monkeypatch):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    with pytest.raises(SystemExit) as finished:
        main(["check", "--demo"])
    out = capsys.readouterr().out.splitlines()
    assert finished.value.code == 0
    assert [line for line in out if "main.support_notes.note" in line] == [
        "ok      text: main.support_notes.note: email addresses, phone numbers, card numbers, IP addresses, street "
        "addresses, secrets, and birth dates and IDs with explicit cues inside the text become tokens, detected by "
        "its values; names inside it come back as stored, as they are found only with the presidio extra"
    ]
    assert out[-1] == "ready: an MCP client can start pseudogate with these settings"


def test_a_filter_on_the_note_is_refused_before_the_database(presidio_missing, gateway, monkeypatch):
    sent = watch_database(gateway, monkeypatch)
    with pytest.raises(GatewayError) as refusal:
        gateway.run_query("SELECT id FROM support_notes WHERE length(note) > 40")
    with pytest.raises(GatewayError) as search:
        gateway.run_query("SELECT id FROM support_notes WHERE note LIKE '%kenji.bauer@example.com%'")
    assert refusal.value.reason == "free-text"
    # The note holds the address's token, so the raw address is not a search term.
    assert search.value.reason == "search-term"
    assert sent == []


def test_schema_list_tables_describe_table_and_instructions_say_names_need_the_extra(presidio_missing, gateway):
    schema = gateway.schema()
    assert f"tokens-inside: {NAMES_CAVEAT}" in schema
    # Table and column notes are cleaned text too, and come back whole.
    assert "-- People who bought from the shop, one row each." in schema and "withheld" not in schema
    assert NAMES_CAVEAT in gateway.list_tables()
    described = {row[0]: row[2] for row in table_rows(gateway.describe_table("support_notes").split("\n\n")[0])}
    assert described["note"] == "text, personal data replaced except names, searchable"
    assert NAMES_CAVEAT in build_server(gateway).instructions


def test_secrets_and_street_addresses_in_a_marked_column_come_back_as_tokens(presidio_missing, tmp_path, monkeypatch):
    # The secret and address patterns clean a column the value scan marked for its email
    # addresses, as they do with the extra.
    path = tmp_path / "tickets.duckdb"
    rows = [
        f"Ship to {INES_ADDRESS}. Reply to {INES_EMAIL}.",
        f"Our developer pasted the api key {OPENAI_KEY} here; write to {TOMASZ_EMAIL}.",
        f"Move {TOMASZ_ADDRESS} to the new account, password={DB_PASSWORD}",
    ]
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE tickets (id INTEGER, body VARCHAR)")
        con.executemany("INSERT INTO tickets VALUES (?, ?)", list(enumerate(rows, 1)))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--detected-file", str(tmp_path / "detected.yaml")]))
    try:
        reply = gateway.run_query("SELECT body FROM tickets ORDER BY id")
    finally:
        _close(gateway)
    assert [row[0] for row in table_rows(reply)] == [
        f"Ship to {expected_token('ADDRESS', INES_ADDRESS)}. Reply to {expected_token('EMAIL', INES_EMAIL)}.",
        f"Our developer pasted the api key {expected_token('SECRET', OPENAI_KEY)} here; "
        f"write to {expected_token('EMAIL', TOMASZ_EMAIL)}.",
        f"Move {expected_token('ADDRESS', TOMASZ_ADDRESS)} to the new account, "
        f"password={expected_token('SECRET', DB_PASSWORD)}",
    ]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Call me at (202) 555-0142 or 202.555.0143.", [("PHONE", "(202) 555-0142"), ("PHONE", "202.555.0143")]),
        ("Office +44 20 7946 0958, home 020 7946 0959", [("PHONE", "+44 20 7946 0958"), ("PHONE", "020 7946 0959")]),
        ("Toll free on 1-800-555-0199 until 6", [("PHONE", "1-800-555-0199")]),
        ("Reply to rosa.ito+orders@mail.example.co.uk today", [("EMAIL", "rosa.ito+orders@mail.example.co.uk")]),
        # A quote or code mark before an address stays out of it, as in the labeled column's value.
        (
            "Set 'kenji.bauer@example.com' or `ana.farah@example.com`",
            [("EMAIL", "kenji.bauer@example.com"), ("EMAIL", "ana.farah@example.com")],
        ),
        ("Card 4111 1111 1111 1111 was declined", [("CARD", "4111 1111 1111 1111")]),
        ("Signed in from 192.0.2.10 and 2001:db8::1.", [("IP", "192.0.2.10"), ("IP", "2001:db8::1")]),
        # Dates, times, order numbers, versions and ZIP codes are digits too, and none is a phone.
        ("Shipped 05.12.2024 at 17:30, order #10234, app 3.12.1, ZIP 20500", []),
        ("Card 4111 1111 1111 1112 fails the card checksum", []),
    ],
)
def test_fixed_patterns_find_what_people_write(text, found):
    from pseudogate.freetext import PatternDetector

    spans = sorted(PatternDetector().spans(text, CLEANING_ENTITY_KINDS), key=lambda span: span.start)
    assert [(span.kind, text[span.start : span.end]) for span in spans] == found


def test_the_patterns_give_the_tokens_the_presidio_extra_gives(detector):
    from pseudogate.freetext import PatternDetector

    key = TokenKey(TEST_KEY.encode())
    plain, extra = Cleaner(key, PatternDetector()), Cleaner(key, detector)
    lines = [
        "Kenji Bauer called from +1-202-555-0106 about a late parcel. Send the update to kenji.bauer@example.com.",
        "Call me at (202) 555-0142 or 202.555.0143, or write to rosa.ito+orders@mail.example.co.uk.",
        "Office +44 20 7946 0958, home 020 7946 0959, toll free 1-800-555-0199.",
        "Set 'kenji.bauer@example.com' as the reply address, or `ana.farah@example.com`.",
        "Write to ...kenji.bauer@example.com, or to...ana.farah@example.com.",
    ]
    for line in lines:
        tokens = re.compile(r"(?:EMAIL|PHONE)_[0-9a-f]{16}")
        assert tokens.findall(plain.clean_text(line)) == tokens.findall(extra.clean_text(line)), line


SECRET_ONLY = [
    f"deploy failed, retry with api_key={OPENAI_KEY}",
    f"connection string uses password={DB_PASSWORD}",
    "nothing to report",
]
ADDRESS_ONLY = [f"Parcel for {INES_ADDRESS} was left at the door", f"Return to {TOMASZ_ADDRESS}", "no notes"]


@pytest.mark.parametrize("values", [SECRET_ONLY, ADDRESS_ONLY], ids=["secrets", "addresses"])
def test_a_sample_holding_only_secrets_or_addresses_marks_the_column_in_both_modes(values, detector):
    from pseudogate.freetext import PatternDetector
    from pseudogate.suggest import classify_values

    for finder in (PatternDetector(), detector):
        assert classify_values(finder, values) == (None, 2)
    assert classify_values(detector, ["nothing to report", "no notes"]) is None


@pytest.mark.parametrize(("values", "kind"), [(SECRET_ONLY, "SECRET"), (ADDRESS_ONLY, "ADDRESS")])
def test_a_plain_install_cleans_a_column_holding_only_secrets_or_addresses(presidio_missing, tmp_path, monkeypatch, values, kind):
    path = tmp_path / "logs.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE logs (id INTEGER, line VARCHAR)")
        con.executemany("INSERT INTO logs VALUES (?, ?)", list(enumerate(values, 1)))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args(["--duckdb", str(path), "--detected-file", str(tmp_path / "detected.yaml")]))
    try:
        reply = gateway.run_query("SELECT line FROM logs ORDER BY id")
        with pytest.raises(GatewayError):
            gateway.run_query("SELECT id FROM logs WHERE line = 'no notes'")
    finally:
        _close(gateway)
    secret = OPENAI_KEY if kind == "SECRET" else INES_ADDRESS
    assert secret not in reply
    assert re.search(rf"{kind}_[0-9a-f]{{16}}", reply)

"""PHI mode cleans text, JSON and checkpoint blobs in this process before a reply.

Intent: PHI mode with the phi extra installed finds Safe Harbor identifiers in text and JSON
cells with a pinned model, Presidio's pattern recognizers and our rules (a code rule, dates kept
as their year, ages over 89 as "90 or older"), and swaps each for a fake from the table columns
use, so one real value gets one fake for the run. JSON keys named like identifier columns get
that column's change. LangGraph msgpack checkpoint blobs are decoded without importing classes;
pickle, unknown bytes and base64 pictures and sounds are removed. SQL may not compute on a text
column, because the database holds its raw text. Without the extra, text stays withheld and the
reply says what to install. Each rule's test fails with that rule off.

The model is not loaded here: stub finders stand in for it, and the rules run themselves.
"""

from __future__ import annotations

import base64
import datetime
import json
import pickle
import random
import sys
from pathlib import Path

import duckdb
import pytest
from conftest import TEST_KEY, table_rows

from bench.phi.traces import packb, packed_message
from pseudogate import phitext
from pseudogate.backends import Result
from pseudogate.catalog import Column
from pseudogate.cli import build_gateway, parse_args
from pseudogate.demo import CLINIC_CONFIG, build_demo_duckdb
from pseudogate.fakes import Fakes
from pseudogate.gateway import GatewayError
from pseudogate.phi import CLEAN, FAKE, REMOVED, ZIP3
from pseudogate.phitext import WINDOW_CHARS, WINDOW_STEP, Cleaner, PhiFinder, Span, birth_year_text, unpack_msgpack
from pseudogate.tokens import TokenKey

ROOT = Path(__file__).resolve().parent.parent
KEY = TokenKey(TEST_KEY.encode())


def fakes(seed: int = 1) -> Fakes:
    return Fakes(KEY, random.Random(seed))


def cleaner(finder=None, seed: int = 1) -> Cleaner:
    return Cleaner(fakes(seed), finder)


class Marks:
    """A stand-in for the model: marks each listed word wherever it appears, with its label's kind."""

    def __init__(self, **kinds: str):
        self.kinds = kinds
        self.calls: list[list[str]] = []

    def find_batch(self, texts):
        self.calls.append(list(texts))
        found = []
        for text in texts:
            spans = []
            for word, kind in self.kinds.items():
                at = text.find(word)
                while at >= 0:
                    spans.append(Span(at, at + len(word), kind))
                    at = text.find(word, at + 1)
            found.append(spans)
        return found


# --- our rules -----------------------------------------------------------------------------


def test_code_rule_replaces_a_word_of_digits_and_keeps_years_and_units():
    text = cleaner().clean_text("Code AB12C99 and 84729103, year 2024, dose 10mg.")
    assert "AB12C99" not in text
    assert "84729103" not in text
    assert "2024" in text
    assert "10mg" in text


def test_dates_are_kept_as_their_year():
    text = cleaner().clean_text("Seen on March 12, 2019, on 2019-03-12, and in 2019.")
    assert text == "Seen on 2019, on 2019, and in 2019."


def test_ages_over_89_become_90_or_older():
    text = cleaner().clean_text("Patient is 94 years old (age 93). Neighbour is 40 years old, aged 45.")
    assert text == "Patient is 90 or older (90 or older). Neighbour is 40 years old, aged 45."


# --- fakes shared with columns -------------------------------------------------------------


def test_same_value_gets_the_same_fake_in_text_and_a_column():
    shared = fakes()
    text = Cleaner(shared, Marks(**{"Zebadiah Quux": "PERSON"})).clean_text("Seen Zebadiah Quux today")
    column = shared.for_token(KEY.token("PERSON", "Zebadiah Quux"))
    assert text == f"Seen {column} today"


def test_a_first_and_last_name_together_take_the_full_name_columns_fake():
    shared = fakes()
    text = Cleaner(shared, Marks(Zebadiah="FIRST_NAME", Quux="LAST_NAME")).clean_text("Seen Zebadiah Quux today")
    assert text == f"Seen {shared.for_token(KEY.token('PERSON', 'Zebadiah Quux'))} today"


def test_a_fake_is_not_computed_from_the_value():
    first = Fakes(KEY, random.Random(1)).for_value("PERSON", "Zebadiah Quux")
    second = Fakes(KEY, random.Random(1)).for_value("PERSON", "Completely Different Name")
    assert first == second


# --- JSON, structs and blobs ---------------------------------------------------------------


def test_json_keys_get_the_column_change_and_stay_valid_json():
    made = cleaner()
    raw = json.dumps(
        {
            "patient_name": "Ada Lovelace",
            "mrn": "84729103",
            "ssn": "123-45-6789",
            "email": "ada@hospital.test",
            "dob": "1984-03-12",
            "note": "seen on March 12, 2019",
            "extra": json.dumps({"ssn": "999-88-7777"}),
        }
    )
    parsed = json.loads(made.clean_text(raw))
    assert parsed["patient_name"] == made.fakes.for_token(KEY.token("PERSON", "Ada Lovelace"))
    assert parsed["mrn"] == made.fakes.for_token(KEY.token("MRN", "84729103"))
    assert parsed["ssn"] == made.fakes.for_token(KEY.token("SSN", "123-45-6789"))
    assert parsed["email"].endswith("@example.com")
    assert parsed["dob"] == birth_year_text("1984-03-12", made.cutoff)
    assert parsed["note"] == "seen on 2019"
    assert json.loads(parsed["extra"])["ssn"] == made.fakes.for_token(KEY.token("SSN", "999-88-7777"))


def test_a_struct_cell_comes_back_as_json_with_dates_as_years_and_pictures_and_pickle_removed():
    # Field names no JSON key rule matches, so the values themselves decide.
    cell = {
        "seen": datetime.date(2019, 3, 12),
        "began": datetime.datetime(2019, 3, 12, 9, 30, tzinfo=datetime.timezone.utc),
        "slot": datetime.time(9, 30),
        "attachment": b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
        # Pickle protocol 0 is plain ASCII, so it would read as text if it were not caught.
        "cache": pickle.dumps({"note": "Ada Lovelace"}, protocol=0),
        "note": "MRN 84729103",
    }
    row = cleaner().clean(Result(["visit"], [(cell,)], False)).rows[0]
    parsed = json.loads(row[0])
    assert parsed["seen"] == "2019"
    assert parsed["began"] == "2019"
    assert parsed["slot"] is None
    assert parsed["attachment"] is None
    assert parsed["cache"] is None
    assert "84729103" not in parsed["note"]


def test_msgpack_blob_is_decoded_without_importing_classes():
    blob = packb([packed_message({"type": "human", "content": "MRN 84729103"}), {"patient_name": "Ada Lovelace"}])
    module = "langchain_core.messages.human"
    assert module not in sys.modules
    made = cleaner()
    result = made.clean(Result(["type", "blob"], [("msgpack", blob)], False))
    assert module not in sys.modules
    parsed = json.loads(result.rows[0][1])
    assert parsed[0]["type"] == "human"
    assert parsed[0]["content"].startswith("MRN ")
    assert "84729103" not in parsed[0]["content"]
    assert parsed[1]["patient_name"] == made.fakes.for_token(KEY.token("PERSON", "Ada Lovelace"))


def test_pickle_and_unknown_bytes_are_removed():
    pickled = pickle.dumps({"ssn": "123-45-6789"})
    unknown = b"\x00\x01not-msgpack"
    result = cleaner().clean(Result(["type", "blob"], [("pickle", pickled), ("msgpack", unknown), ("msgpack", pickled)], False))
    assert [row[1] for row in result.rows] == [None, None, None]


def test_unpack_rejects_an_unknown_extension():
    # fixext 1, type 9, one data byte: not a LangGraph message and not a timestamp.
    with pytest.raises(ValueError):
        unpack_msgpack(bytes([0xD4, 9, 0]))


def test_base64_image_and_audio_are_removed():
    png = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 40).decode()
    wav = "data:audio/wav;base64," + base64.b64encode(b"RIFF\x00\x00\x00\x00WAVE" + b"y" * 20).decode()
    bare = base64.b64encode(b"\xff\xd8\xff\xe0" + b"z" * 80).decode()
    text = cleaner().clean_text(f"Photo {png} clip {wav} scan {bare} done")
    assert text == "Photo  clip  scan  done"


# --- batching ------------------------------------------------------------------------------


def test_strings_are_batched_into_one_finder_call():
    finder = Marks()
    cells = ("one", json.dumps({"note": "two"}), "three", "one")
    Cleaner(fakes(), finder).clean(Result(["a", "b", "c", "d"], [cells], False))
    assert finder.calls == [["one", "two", "three"]]


def test_model_windows_are_one_call_and_spans_land_in_place():
    name = "Zebadiah"
    text = "x" * (WINDOW_STEP + 9) + " " + name + " " + "y" * WINDOW_CHARS

    class Pipe:
        def __init__(self):
            self.calls = []

        def __call__(self, pieces, batch_size=16):
            self.calls.append(list(pieces))
            # Token classifiers count the space before a word as part of it; spans are trimmed.
            return [
                [{"entity_group": "first_name", "start": piece.find(name) - 1, "end": piece.find(name) + len(name)}]
                if name in piece else []
                for piece in pieces
            ]

    pipe = Pipe()
    spans = PhiFinder(pipe=pipe, recognizers=[]).find_batch(["alpha", text])
    assert len(pipe.calls) == 1
    assert pipe.calls[0][0] == "alpha"
    assert len(pipe.calls[0]) == 1 + 3  # the long text in windows that overlap
    # The name sits in the first two windows; each finds it at the same place in the text.
    assert {(s.start, s.end, s.kind) for s in spans[1]} == {(WINDOW_STEP + 10, WINDOW_STEP + 10 + len(name), "FIRST_NAME")}


def test_a_model_span_widens_to_its_whole_word_without_the_space_before():
    class Pipe:
        def __call__(self, pieces, batch_size=16):
            # The model labelled only the piece " Sam" of "Sammons", space included.
            return [[{"entity_group": "last_name", "start": 4, "end": 8}] for _ in pieces]

    text = "Seen Sammons. Then home."
    spans = PhiFinder(pipe=Pipe(), recognizers=[]).find_batch([text])[0]
    assert [text[s.start : s.end] for s in spans] == ["Sammons"]


def test_pieces_of_one_word_are_replaced_as_one():
    class Pipe:
        def __call__(self, pieces, batch_size=16):
            # The model labelled the VIN in two pieces, "PTT" and "PFDA4FBNDSCWDP".
            return [[{"entity_group": "vehicle_identifier", "start": s, "end": e} for s, e in ((4, 7), (7, 21))] for _ in pieces]

    made = cleaner(PhiFinder(pipe=Pipe(), recognizers=[]))
    text = made.clean_text("VIN PTTPFDA4FBNDSCWDP.")
    # The whole word takes the one fake the whole value gets, as it would in a VIN column.
    assert text == "VIN " + made.fakes.for_value("VIN", "PTTPFDA4FBNDSCWDP") + "."


def test_a_phone_the_code_rule_misses_is_still_found():
    # 415-555-0134 is three short words, so the code rule does not cover it.
    text = "Call 415-555-0134 today"
    spans = PhiFinder(pipe=None, recognizers=phitext._pattern_recognizers()).find_batch([text])[0]
    assert ("415-555-0134", "PHONE") in {(text[s.start : s.end], s.kind) for s in spans}


# --- value detection -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "kind", "becomes"),
    [
        (CLEAN, "MRN", FAKE),
        (CLEAN, "ADDRESS", REMOVED),
        (CLEAN, "DATE", CLEAN),
        (REMOVED, "MRN", REMOVED),
        (ZIP3, "PHONE", ZIP3),
    ],
)
def test_value_detection_changes_only_a_cleaned_text_column(change, kind, becomes):
    column = Column("c", "VARCHAR")
    column.change = change
    phitext.apply_detected(column, kind)
    assert column.change == becomes


def test_value_detection_marks_a_text_column(tmp_path, monkeypatch):
    db = tmp_path / "ids.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE records (body VARCHAR)")
    con.executemany("INSERT INTO records VALUES (?)", [("84729103",), ("10293847",), ("56473829",), ("91827364",)])
    con.close()
    config = tmp_path / "pseudogate.yaml"
    config.write_text('detect: "values"\n')
    gateway = _phi_gateway(db, config, Marks(), tmp_path / "detected.yaml", monkeypatch)
    try:
        gateway.scan.join()
        listed = gateway.describe_table("records")
        text = gateway.run_query("SELECT body FROM records")
    finally:
        gateway.backend.close()
    # The code rule marks each value whole as an ID, so the column becomes an ID column.
    assert "made-up ID stand-in" in listed
    assert not any(value in text for value in ("84729103", "10293847", "56473829", "91827364"))


# --- through the gateway -------------------------------------------------------------------


def _phi_gateway(db: Path, config: Path, finder, detected: Path, monkeypatch, *, extra: bool = True):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    monkeypatch.setattr("pseudogate.phitext.available", lambda: extra)
    monkeypatch.setattr("pseudogate.phitext.load_finder", lambda: finder)
    return build_gateway(
        parse_args(["--duckdb", str(db), "--config", str(config), "--phi", "--detected-file", str(detected)])
    )


@pytest.fixture
def notes_db(tmp_path):
    db = tmp_path / "notes.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE notes (body VARCHAR, code VARCHAR)")
    con.execute("INSERT INTO notes VALUES ('Patient Ada Lovelace, MRN 84729103', 'AB12345')")
    con.close()
    config = tmp_path / "pseudogate.yaml"
    config.write_text('detect: "off"\npublic:\n  - notes.code\n')
    return db, config


def test_gateway_cleans_text_before_the_reply(notes_db, tmp_path, monkeypatch):
    gateway = _phi_gateway(*notes_db, Marks(**{"Ada Lovelace": "PERSON"}), tmp_path / "none.yaml", monkeypatch)
    try:
        rows = table_rows(gateway.run_query("SELECT body, code FROM notes"))
        stand_in = gateway.phi.fakes.for_token(gateway.key.token("PERSON", "Ada Lovelace"))
    finally:
        gateway.backend.close()
    assert rows[0][0].startswith(f"Patient {stand_in}, MRN ")
    assert "84729103" not in rows[0][0]
    # A column listed as public comes back as stored, though the code rule would match it.
    assert rows[0][1] == "AB12345"


def test_naming_text_like_a_public_column_does_not_skip_cleaning(notes_db, tmp_path, monkeypatch):
    gateway = _phi_gateway(*notes_db, Marks(**{"Ada Lovelace": "PERSON"}), tmp_path / "none.yaml", monkeypatch)
    try:
        queries = (
            "SELECT body AS code FROM notes",
            "SELECT (SELECT body FROM notes) AS code",
            "SELECT code FROM notes UNION ALL SELECT body FROM notes",
            "WITH notes2 AS (SELECT body AS code FROM notes) SELECT code FROM notes2",
        )
        replies = [gateway.run_query(sql) for sql in queries]
    finally:
        gateway.backend.close()
    for sql, reply in zip(queries, replies):
        assert "Ada Lovelace" not in reply, sql
        assert "84729103" not in reply, sql


REFUSED_ON_TEXT = [
    ("SELECT count(*) FROM patients WHERE notes LIKE '%Tybalt%'", "phi-text"),
    ("SELECT length(notes) FROM patients", "phi-text"),
    ("SELECT CAST(substr(notes, 1, 1) AS INT) FROM patients", "phi-text"),
    ("SELECT intake->>'allergies' FROM patients", "phi-text"),
    ("SELECT id FROM patients WHERE notes = 'Walks with a cane'", "phi-text"),
    ("SELECT notes FROM patients ORDER BY notes", "phi-order"),
    ("SELECT notes, age FROM patients ORDER BY 1", "phi-order"),
    ("SELECT lower(n) FROM (SELECT notes AS n FROM patients) s", "phi-text"),
    ("WITH x AS (SELECT 'Walks with a cane' AS notes) SELECT count(*) FROM patients JOIN x USING (notes)", "phi-text"),
    ("SELECT count(*) FROM patients NATURAL JOIN visits", "phi-text"),
    ("SELECT count(*) FROM patients WHERE 'Walks with a cane' IN (SELECT notes FROM patients)", "phi-subquery"),
]


@pytest.fixture
def clinic_with_extra(tmp_path, monkeypatch):
    db = build_demo_duckdb(tmp_path / "clinic.duckdb", "clinic")
    gateway = _phi_gateway(db, CLINIC_CONFIG, Marks(), tmp_path / "none.yaml", monkeypatch)
    if gateway.scan:
        gateway.scan.join()
    yield gateway
    gateway.backend.close()


@pytest.mark.parametrize(("sql", "reason"), REFUSED_ON_TEXT)
def test_sql_that_would_read_raw_text_is_refused(clinic_with_extra, sql, reason):
    with pytest.raises(GatewayError) as refused:
        clinic_with_extra.run_query(sql)
    assert refused.value.reason == reason


ALLOWED_ON_TEXT = [
    "SELECT notes, intake FROM patients",
    "SELECT count(notes), count(DISTINCT notes) FROM patients WHERE notes IS NOT NULL",
    "SELECT notes, count(*) FROM patients GROUP BY notes",
    "SELECT n.notes FROM (SELECT notes FROM patients) n",
]


@pytest.mark.parametrize("sql", ALLOWED_ON_TEXT)
def test_selecting_grouping_and_counting_text_run(clinic_with_extra, sql):
    assert table_rows(clinic_with_extra.run_query(sql))


def test_without_the_extra_text_is_withheld_and_the_reply_names_the_install(notes_db, tmp_path, monkeypatch):
    gateway = _phi_gateway(*notes_db, None, tmp_path / "none.yaml", monkeypatch, extra=False)
    try:
        listed = gateway.describe_table("notes")
        with pytest.raises(GatewayError) as refused:
            gateway.run_query("SELECT body FROM notes")
    finally:
        gateway.backend.close()
    assert "pip install 'pseudogate[phi]'" in listed
    assert "pip install 'pseudogate[phi]'" in str(refused.value)


# --- the README ----------------------------------------------------------------------------


def test_readme_phi_section_opens_with_the_disclaimer():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = " ".join(readme.split("## PHI mode", 1)[1].split("\n## ", 1)[0].split())
    opening = section.split("PHI mode gives every column", 1)[0]
    assert "can miss PHI in text" in opening
    assert "does not de-identify data under HIPAA" in opening
    assert "not legal advice" in opening
    assert "business associate agreement" in opening
    assert "expert" in opening
    ceiling = json.loads((ROOT / "bench" / "phi" / "phi-ceiling.json").read_text(encoding="utf-8"))
    assert f"{ceiling['leaked']['phi']['nemotron']:,} of {ceiling['sets']['nemotron']['identifiers']:,}" in section
    assert "cannot tell from real" in section
    assert "hard to spot" in section

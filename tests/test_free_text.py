"""Free-text cleaning: names, emails and phones inside text cells become the same tokens.

Intent: clean names, emails and phone numbers found inside
free-text cells of a result with the same tokens a labeled column gives. Nothing raw may leak, so a failure withholds the
result. The demo notes in src/pseudogate/demo/shop.sql quote customers 7 and 1 exactly as
the customers table spells them.

Intent (a reported leak): a column that value detection finds to hold personal data inside
text is raw in the database and cleaned only once the rows come back, so outside PHI mode as in
it, SQL may not compute on it. Each way a test of pseudogate got the raw notes back is refused
before the database runs it: encode, reverse, translate, pieces of a substr joined together, a
slice, a cast, a LIKE filter that confirms a guessed email, a sort, a group or join on a
function of it, a whole-row read, the join that would map each customer's tokens to the names
in their notes, and a guessed note put beside it by INTERSECT or UNION and then grouped with
it. A substr of it in the outermost select list is cut from the cleaned text.

Intent (a reported leak): a value the query builds from text it typed, in pieces joined
together, through a CTE, a subquery, VALUES or a UNION, or as a struct key, never gets the token
its column gives: a value found in an output column that typed text reaches shows
[personal data], and other columns keep their tokens.

Intent (a reported leak): a value the query spells out of letters cut from other stored text,
such as city names, and joined never gets the token its column gives either: a value found in
an output column the query builds by joining or computing stored values shows [personal data],
and one stored text cut or chosen keeps its tokens.

Intent (a reported leak): a name written right after a token in one text cell, such as a token
column joined to a note, is replaced like any other name. Presidio can read the token and the
name as one name, and that span used to be dropped whole because it touched a token, so the
name came back raw.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import duckdb
import pytest
from conftest import TEST_KEY, TOP_CUSTOMER, expected_token, open_gateway, table_rows

from pseudogate.backends import Result
from pseudogate.cli import build_gateway, parse_args
from pseudogate.config import load_settings
from pseudogate.demo import DEMO_CONFIG
from pseudogate.freetext import MAX_CELL_CHARS, WITHHELD, Cleaner, DetectionError, Detector, PatternDetector
from pseudogate.gateway import PERSONAL_MARK, BUILT_MARK_NOTE, GatewayError
from pseudogate.rewrite import rewrite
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


def names_only_gateway(backend: str, source: str, tmp_path, monkeypatch):
    """--clean-free-text with value detection off: note is not found by its values, so SQL may
    compute on it, and every text cell of a result is cleaned once it comes back."""
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\n", encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args([f"--{backend}", source, "--config", str(config), "--clean-free-text"]))
    assert "detected by values" not in gateway.list_tables()
    return gateway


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


def test_text_inside_a_list_cell_is_cleaned(demo_duckdb, tmp_path, monkeypatch, detector):
    # A column found by its values cannot be put in a list, so this note is one it did not find.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = names_only_gateway("duckdb", str(demo_duckdb), tmp_path, monkeypatch)
    try:
        reply = gateway.run_query("SELECT [note] FROM support_notes WHERE id = 2")
    finally:
        gateway.backend.close()
    assert ANA in reply and ANA_EMAIL in reply
    assert not [raw for raw in NOTE_RAW if raw in reply]


def test_a_token_already_in_the_text_is_left_alone(cleaning_gateway):
    reply = cleaning_gateway.run_query("SELECT 'Write to ' || email FROM customers WHERE id = 7")
    assert table_rows(reply) == [[f"Write to {KENJI_EMAIL}"]]


def test_detect_names_without_the_option_returns_notes_as_stored(backend_source, tmp_path, monkeypatch):
    # What an owner sets to keep notes as stored on an install without the presidio extra, where
    # the value scan would otherwise find the email address and phone number in them.
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\n", encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    gateway = build_gateway(parse_args([f"--{backend_source[0]}", backend_source[1], "--config", str(config)]))
    try:
        assert notes(gateway, "id = 1") == [
            "Kenji Bauer called from +1-202-555-0106 about a late parcel. Send the update to kenji.bauer@example.com."
        ]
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


CONTEXTUAL_SPAN_CASES = [
    ("DATE", "04/16/1986", "My DOB is {}.", "The order shipped on {}."),
    ("DATE", "04/16/1986", "DOB: ({}).", "Shipped on ({})."),
    ("DATE", "1986-04-16", "Birth date: {}.", "The shipment date is {}."),
    ("DATE", "April 16, 1986", "I was born on {}.", "The shop opened on {}."),
    ("DATE", "16 Apr 1986", "Date of birth: '{}'.", "The shop opened on '{}'."),
    ("DATE", "04/16/1986", "Date of\nbirth:\u00a0{}.", "Shipped on\u00a0{}."),
    ("ID", "AB-123456", "My member ID is {}.", "Order ID {} shipped."),
    ("ID", "AB-123456", "Member ID: #{}.", "Order ID: #{}."),
    ("ID", "AB-123456", "Member\r\nID:\u202f{}.", "Order ID:\u202f{}."),
    ("ID", "0048123095", "Medical record number: {}.", "Inventory number: {}."),
    ("ID", "MR-482039", "MRN #{}.", "Order ID {} shipped."),
    ("ID", "PLN-1842-9035", "Insurance policy number: {}.", "Inventory number: {}."),
]


@pytest.fixture
def no_spans():
    return Detector(SimpleNamespace(analyze=lambda **_: []))


@pytest.mark.parametrize(("kind", "value", "personal", "ordinary"), CONTEXTUAL_SPAN_CASES)
def test_contextual_spans_replace_only_the_personal_use(no_spans, kind, value, personal, ordinary):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), no_spans)
    personal_raw, benign = personal.format(value), ordinary.format(value)
    personal_clean = personal.format(expected_token(kind, value))
    assert cleaner.clean_text(personal_raw) == personal_clean
    assert cleaner.clean_text(benign) == benign
    assert cleaner.clean_text(f"{personal_raw} {benign}") == f"{personal_clean} {benign}"
    assert cleaner.clean_text(f"{benign} {personal_raw}") == f"{benign} {personal_clean}"


def test_contextual_spans_require_an_adjacent_whole_value(no_spans):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), no_spans)
    text = (
        "04/16/1986, AB-123456. DOB checked; shipment date: 04/16/1986. "
        "DOB: (\n04/16/1986). Member ID: #\nAB-123456. Member ID pending. Insurance ID AB-123456@example.com. "
        "MRN: MR-482039/review. DOB: 1986-04-16/archive. "
        "Member\n\nID: AB-123456. Date of\u2029birth: 04/16/1986."
    )
    assert cleaner.clean_text(text) == text


@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_contextual_spans_require_the_cue_and_value_on_the_same_line(no_spans, line_break):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), no_spans)
    for note in (
        f"DOB{line_break}04/16/1986", f"DOB:{line_break}(04/16/1986)", f"DOB: ({line_break}04/16/1986)",
        f"Member ID{line_break}AB-123456", f"Member ID:{line_break}#AB-123456", f"Member ID: #{line_break}AB-123456",
    ):
        assert cleaner.clean_text(note) == note


def test_contextual_spans_keep_the_whole_date_over_a_nested_name_guess():
    text = "Born on April 16, 1986. Insurance ID: april16@example.com."
    month_start = text.index("April")
    email_start = text.index("april16")
    analyzer = SimpleNamespace(
        analyze=lambda **_: [
            SimpleNamespace(entity_type="PERSON", start=month_start, end=month_start + len("April")),
            SimpleNamespace(entity_type="EMAIL_ADDRESS", start=email_start, end=len(text) - 1),
        ]
    )
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), Detector(analyzer))
    date = expected_token("DATE", "April 16, 1986")
    email = expected_token("EMAIL", "april16@example.com")
    assert cleaner.clean_text(text) == f"Born on {date}. Insurance ID: {email}."


def test_contextual_spans_keep_independent_address_and_medical_record_tokens(no_spans):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), no_spans)
    address, record = "12 Maple Street", "12345"
    assert cleaner.clean_text(f"{address}, MRN {record}") == (
        f"{expected_token('ADDRESS', address)}, MRN {expected_token('ID', record)}"
    )


@pytest.mark.parametrize(
    ("before", "after", "before_clean", "after_clean"),
    [
        ("Member ID: AB-123456; mail ", ", order ID AB-123456.",
         f"Member ID: {expected_token('ID', 'AB-123456')}; mail ", ", order ID AB-123456."),
        ("(", "); MRN: 482039; inventory number 482039.",
         "(", f"); MRN: {expected_token('ID', '482039')}; inventory number 482039."),
        ("MRN: 482039; ", "; insurance ID: PLN-1842-9035.",
         f"MRN: {expected_token('ID', '482039')}; ", f"; insurance ID: {expected_token('ID', 'PLN-1842-9035')}."),
        ("Order ID AB-123456; contact ", "; inventory number 482039.",
         "Order ID AB-123456; contact ", "; inventory number 482039."),
    ],
)
def test_contextual_spans_do_not_split_a_recognized_email(before, after, before_clean, after_clean):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    email = "alerts+MRN=12345!DOB=04/16/1986!copy@example.com"
    assert cleaner.clean_text(f"{before}{email}{after}") == f"{before_clean}{expected_token('EMAIL', email)}{after_clean}"


def test_contextual_spans_keep_independent_phone_uses_of_an_id(detector):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), detector)
    number = "202-555-0142"
    id_token, phone = expected_token("ID", number), expected_token("PHONE", number)
    assert cleaner.clean_text(number) == phone
    assert cleaner.clean_text(f"My member ID is {number}.") == f"My member ID is {id_token}."
    assert cleaner.clean_text(f"Call me at {number}.") == f"Call me at {phone}."
    assert cleaner.clean_text(f"My member ID is {number}. Call me at {number}.") == (
        f"My member ID is {id_token}. Call me at {phone}."
    )
    assert cleaner.clean_text(f"Call me at {number}. My member ID is {number}.") == (
        f"Call me at {phone}. My member ID is {id_token}."
    )


def test_contextual_spans_keep_contacts_beside_wrapped_labels():
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    date, member = "04/16/1986", "AB-123456"
    email, phone = TOP_CUSTOMER["email"], TOP_CUSTOMER["phone"]
    note = "Date of\nbirth: {}. Member\nID: {}. Reply to {} or call {}."
    assert cleaner.clean_text(note.format(date, member, email, phone)) == note.format(
        expected_token("DATE", date), expected_token("ID", member), KENJI_EMAIL, KENJI_PHONE,
    )


def test_contextual_spans_do_not_split_an_existing_secret(no_spans):
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), no_spans)
    block = "-----BEGIN PRIVATE KEY-----\nDOB: 04/16/1986\n-----END PRIVATE KEY-----"
    assert cleaner.clean_text(f"Pasted block: {block}") == f"Pasted block: {expected_token('SECRET', block)}"


def test_contextual_spans_match_explicitly_labeled_columns(no_spans, tmp_path, monkeypatch):
    path = tmp_path / "intake.duckdb"
    combined = "My DOB is {}. My member ID is {}. I have lupus."
    date, member = "04/16/1986", "AB-123456"
    inputs = [
        (seq, personal.format(value), value if kind == "DATE" else None, value if kind == "ID" else None)
        for seq, (kind, value, personal, _) in enumerate(CONTEXTUAL_SPAN_CASES)
    ]
    inputs.append((len(inputs), combined.format(date, member), date, member))
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE intake (seq INTEGER, body VARCHAR, birth_value VARCHAR, reference_value VARCHAR)")
        con.executemany("INSERT INTO intake VALUES (?, ?, ?, ?)", inputs)
    config = tmp_path / "pseudogate.yaml"
    config.write_text(
        "detect: off\nvalue_hints: false\npersonal:\n  intake.birth_value: DATE\n  intake.reference_value: ID\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: no_spans)
    gateway = open_gateway("duckdb", str(path), "--config", str(config), "--clean-free-text", monkeypatch=monkeypatch)
    try:
        rows = gateway.query("SELECT body, birth_value, reference_value FROM intake ORDER BY seq", "test").rows
    finally:
        gateway.backend.close()
    expected = []
    for kind, value, personal, _ in CONTEXTUAL_SPAN_CASES:
        token = expected_token(kind, value)
        expected.append((personal.format(token), token if kind == "DATE" else None, token if kind == "ID" else None))
    date_token, member_token = expected_token("DATE", date), expected_token("ID", member)
    expected.append((combined.format(date_token, member_token), date_token, member_token))
    assert rows == expected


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


def test_a_database_error_that_quotes_a_note_marks_its_personal_data(backend_source, tmp_path, monkeypatch, detector):
    # A cast of a column found by its values is refused before the database runs it, so this
    # note is one value detection did not find: the database runs the cast and quotes the note.
    # The error shows a mark, not the token, as it would for a value the query typed.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = names_only_gateway(*backend_source, tmp_path, monkeypatch)
    try:
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query("SELECT CAST(note AS INTEGER) FROM support_notes WHERE id = 1")
    finally:
        gateway.backend.close()
    assert "rejected the query" in str(refusal.value)
    assert PERSONAL_MARK in str(refusal.value)
    assert KENJI not in str(refusal.value)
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


def test_a_span_over_a_token_and_the_name_after_it_keeps_the_name():
    text = f"{KENJI_EMAIL} Kenji Bauer asked about the late parcel."
    end = text.index(" asked")
    analyzer = SimpleNamespace(analyze=lambda **_: [SimpleNamespace(entity_type="PERSON", start=0, end=end)])
    assert [(s.kind, text[s.start : s.end]) for s in Detector(analyzer).find(text)] == [("PERSON", "Kenji Bauer")]
    cleaned = Cleaner(TokenKey(TEST_KEY.encode()), Detector(analyzer)).clean_text(text)
    assert cleaned == f"{KENJI_EMAIL} {KENJI} asked about the late parcel."


def test_a_letter_left_beside_a_token_is_no_name():
    text = f"{KENJI}'s parcel is late."
    end = text.index(" parcel")
    analyzer = SimpleNamespace(analyze=lambda **_: [SimpleNamespace(entity_type="PERSON", start=0, end=end)])
    assert Detector(analyzer).find(text) == []
    assert Cleaner(TokenKey(TEST_KEY.encode()), Detector(analyzer)).clean_text(text) == text


def test_a_name_written_right_after_a_token_gets_its_token(detector):
    # Presidio reads this email token and the name after it as one name.
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), detector)
    text = f"{KENJI_EMAIL} Kenji Bauer asked about the late parcel."
    assert cleaner.clean_text(text) == f"{KENJI_EMAIL} {KENJI} asked about the late parcel."
    assert cleaner.clean_text(text, PERSONAL_MARK) == f"{KENJI_EMAIL} {PERSONAL_MARK} asked about the late parcel."


def test_a_missing_spacy_model_stops_startup_without_downloading(monkeypatch):
    monkeypatch.setattr("spacy.util.is_package", lambda name: False)
    monkeypatch.setattr("spacy.cli.download", lambda *a, **k: pytest.fail("the model must not be downloaded"))
    with pytest.raises(RuntimeError, match="python -m spacy download en_core_web_lg"):
        Detector()


# ---- a column found by its values to hold personal data inside text ----------------------

KENJI_NOTE = f"{KENJI} called from {KENJI_PHONE} about a late parcel. Send the update to {KENJI_EMAIL}."
ANA_NOTE = f"{ANA} asked us to write to {ANA_EMAIL} instead of her old address."


@pytest.fixture
def detected_gateway(backend_source, monkeypatch, detector):
    # Without --clean-free-text, as on any server with Presidio installed: value detection
    # finds support_notes.note, and only output that reads it is cleaned.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway(*backend_source, monkeypatch=monkeypatch)
    assert "note (detected by values)" in gateway.list_tables()
    yield gateway
    gateway.backend.close()


# Each one, sent to the database, works on the raw note, where cleaning cannot see it: the
# text comes back scrambled or cut so the cleaner finds no name in it, or the rows that match
# confirm a guess. The second form is Postgres's, where it differs.
RAW_TEXT_QUERIES = {
    "encode": (
        "SELECT encode(note) FROM support_notes WHERE id = 1",
        "SELECT encode(CAST(note AS bytea), 'hex') FROM support_notes WHERE id = 1",
    ),
    "reverse": ("SELECT reverse(note) FROM support_notes WHERE id = 1",),
    "translate": ("SELECT translate(note, 'aeiou', '12345') FROM support_notes WHERE id = 2",),
    "split-substr": ("SELECT substr(note, 80, 12) || '-' || substr(note, 92, 12) FROM support_notes WHERE id = 1",),
    "slice": (
        "SELECT note[80:103] FROM support_notes WHERE id = 1",
        "SELECT right(note, 24) FROM support_notes WHERE id = 1",
    ),
    "cast": (
        "SELECT CAST(note AS BLOB) FROM support_notes WHERE id = 1",
        "SELECT CAST(note AS bytea) FROM support_notes WHERE id = 1",
    ),
    "like-oracle": ("SELECT id FROM support_notes WHERE note LIKE '%ana.farah@example.com%'",),
    "sort": ("SELECT id FROM support_notes ORDER BY note",),
    "sort-by-position": ("SELECT note, id FROM support_notes ORDER BY 1",),
    "group-on-a-function": ("SELECT length(note) AS n, count(*) FROM support_notes GROUP BY length(note)",),
    "join-on-a-guess": (
        "SELECT s.id FROM support_notes s JOIN (SELECT 'Kenji Bauer' AS guess) g ON strpos(s.note, g.guess) > 0",
    ),
    "token-join": (
        "SELECT c.full_name, c.email, c.phone, encode(s.note) FROM support_notes s JOIN customers c ON c.id = s.customer_id",
        "SELECT c.full_name, c.email, c.phone, encode(CAST(s.note AS bytea), 'hex') "
        "FROM support_notes s JOIN customers c ON c.id = s.customer_id",
    ),
    "whole-row": ("SELECT reverse(CAST(to_json(s) AS TEXT)) FROM support_notes s WHERE s.id = 1",),
    "intersect-a-guess": (
        "SELECT count(*) AS n FROM (SELECT note FROM support_notes WHERE id = 5 "
        "INTERSECT SELECT 'Refund of order 1004 approved by the shop team.') u",
    ),
    "group-a-guess": (
        "SELECT count(*) AS n FROM (SELECT note FROM support_notes WHERE id = 5 "
        "UNION ALL SELECT 'Refund of order 1004 approved by the shop team.') u GROUP BY note",
    ),
}
# The same attempts as MySQL and MariaDB spell them, and the encodings only they have.
MYSQL_RAW_TEXT_QUERIES = {
    "hex": "SELECT HEX(note) FROM support_notes WHERE id = 1",
    "base64": "SELECT TO_BASE64(note) FROM support_notes WHERE id = 1",
    "quote": "SELECT QUOTE(note) FROM support_notes WHERE id = 1",
    "convert": "SELECT CONVERT(note USING latin1) FROM support_notes WHERE id = 1",
    "cast": "SELECT CAST(note AS BINARY) FROM support_notes WHERE id = 1",
    "reverse": "SELECT REVERSE(note) FROM support_notes WHERE id = 1",
    "split-substr": "SELECT CONCAT(SUBSTR(note, 80, 12), '-', SUBSTR(note, 92, 12)) FROM support_notes WHERE id = 1",
    "like-oracle": "SELECT id FROM support_notes WHERE note LIKE '%ana.farah@example.com%'",
    "sort": "SELECT id FROM support_notes ORDER BY note",
    "join-on-a-guess": "SELECT s.id FROM support_notes s JOIN (SELECT 'Kenji Bauer' AS guess) g ON LOCATE(g.guess, s.note) > 0",
    "whole-row": "SELECT REVERSE(JSON_OBJECT('n', s.note)) FROM support_notes s WHERE s.id = 1",
    "group-a-guess": (
        "SELECT count(*) AS n FROM (SELECT note FROM support_notes WHERE id = 5 "
        "UNION ALL SELECT 'Refund of order 1004 approved by the shop team.') u GROUP BY note"
    ),
}


@pytest.mark.parametrize("name", RAW_TEXT_QUERIES)
def test_a_query_that_computes_on_a_detected_text_column_is_refused_before_the_database(
    detected_gateway, backend_source, monkeypatch, name
):
    forms = RAW_TEXT_QUERIES[name]
    sql = forms[-1] if backend_source[0] == "postgres" else forms[0]
    sent = []
    monkeypatch.setattr(detected_gateway.backend, "execute", lambda query, *rest: sent.append(query.sql))
    with pytest.raises(GatewayError) as refusal:
        detected_gateway.run_query(sql)
    # A LIKE on the note is a keyword search, and a raw email address is not a search term.
    assert refusal.value.reason == ("search-term" if name == "like-oracle" else "free-text")
    assert sent == []
    assert not [raw for raw in NOTE_RAW if raw in str(refusal.value)]


def test_the_refusal_and_list_tables_say_what_runs_on_a_detected_text_column(detected_gateway):
    with pytest.raises(GatewayError) as refusal:
        detected_gateway.run_query("SELECT reverse(note) FROM support_notes WHERE id = 1")
    assert str(refusal.value).startswith("note is text or JSON that pseudogate cleans after the query runs.")
    assert "It can be selected, grouped by, counted and checked for NULL, substr(column, start, length)" in str(
        refusal.value
    )
    assert "SQL can select, group, count and test them for NULL" in detected_gateway.list_tables()


def test_a_substr_of_a_detected_text_column_is_cut_from_the_cleaned_text(detected_gateway):
    # Cut from the raw note, these two pieces were " kenji.bauer" and "@example.com".
    reply = detected_gateway.run_query(
        "SELECT substr(note, 80, 12) AS e1, substr(note, 92, 12) AS e2 FROM support_notes WHERE id = 1"
    )
    assert table_rows(reply) == [[KENJI_NOTE[79:91].strip(), KENJI_NOTE[91:103].strip()]]
    assert not [raw for raw in NOTE_RAW if raw in reply]


def test_a_detected_text_column_can_still_be_selected_grouped_counted_and_tested_for_null(detected_gateway):
    counted = detected_gateway.run_query(
        "SELECT count(DISTINCT note), count(note) FROM support_notes WHERE note IS NOT NULL"
    )
    assert table_rows(counted) == [["5", "5"]]
    grouped = detected_gateway.run_query(
        "SELECT c.full_name, s.note, count(*) AS n FROM support_notes s JOIN customers c ON c.id = s.customer_id "
        "WHERE s.id IN (1, 2) GROUP BY c.full_name, s.note"
    )
    assert sorted(table_rows(grouped)) == sorted([[KENJI, KENJI_NOTE, "1"], [ANA, ANA_NOTE, "1"]])
    assert not [raw for raw in NOTE_RAW if raw in counted + grouped]


def test_a_typed_email_in_the_select_list_does_not_come_back_as_its_column_token(cleaning_gateway):
    # The token a typed value would get is the token its column holds, so it would find the row.
    for sql in (
        f"SELECT '{TOP_CUSTOMER['email']}' AS probe",
        f"SELECT 'Write to {TOP_CUSTOMER['email']}' || '' AS probe",
        f"WITH t AS (SELECT '{TOP_CUSTOMER['email']}' AS e) SELECT e FROM t",
        f"SELECT CASE WHEN id = 1 THEN '{TOP_CUSTOMER['email']}' END FROM customers",
    ):
        with pytest.raises(GatewayError) as refusal:
            cleaning_gateway.run_query(sql)
        assert refusal.value.reason == "typed-value"
        assert TOP_CUSTOMER["email"] not in str(refusal.value)


# Source: a review found that the check above cleans each literal on its own, so an email split
# across literals in the select list came back as the token customers.email has for customer 7.
# An email typed as a quoted name that becomes data, as a column of a subquery read whole, did too.
BUILT_EMAILS = [
    "SELECT 'kenji.bauer' || '@example.com' AS e",
    "SELECT replace('kenji.bauer#example.com', '#', '@') AS e",
    "SELECT concat('kenji.bauer', '@', 'example.com') AS e",
    "SELECT chr(107) || 'enji.bauer' || chr(64) || 'example.com' AS e",
    "SELECT CASE WHEN id = 7 THEN 'kenji.bauer' END || '@example.com' AS e FROM customers WHERE id = 7",
    "WITH t AS (SELECT 'kenji.bauer' AS a) SELECT a || '@example.com' AS e FROM t",
    "SELECT x || y AS e FROM (SELECT 'kenji.bauer' AS x) a, (SELECT '@example.com' AS y) b",
    "SELECT a || b AS e FROM (VALUES ('kenji.bauer', '@example.com')) v(a, b)",
    "SELECT note FROM support_notes WHERE id = 4 UNION ALL SELECT 'kenji.bauer' || '@example.com'",
    'SELECT to_json(t) AS j FROM (SELECT 1 AS "kenji.bauer@example.com") t',
]


@pytest.mark.parametrize("sql", BUILT_EMAILS)
def test_an_email_built_in_the_select_list_never_gets_its_column_token(cleaning_gateway, sql):
    reply = cleaning_gateway.run_query(sql)
    assert KENJI_EMAIL not in reply
    assert TOP_CUSTOMER["email"] not in reply
    assert PERSONAL_MARK in reply
    assert BUILT_MARK_NOTE in reply


def test_an_email_built_as_a_struct_key_never_gets_its_column_token(cleaning_gateway):
    if cleaning_gateway.catalog.dialect != "duckdb":
        pytest.skip("struct literals are DuckDB's")
    for sql in (
        """SELECT struct_pack("kenji.bauer@example.com" := id) AS s FROM orders LIMIT 1""",
        "SELECT {'kenji.bauer@example.com': 1} AS s",
    ):
        reply = cleaning_gateway.run_query(sql)
        assert KENJI_EMAIL not in reply, sql
        assert TOP_CUSTOMER["email"] not in reply, sql
        assert PERSONAL_MARK in reply, sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT note FROM support_notes WHERE id = 4 UNION ALL SELECT 'kenji.bauer' || '@example.com'",
        "SELECT CASE WHEN note IS NULL THEN '' ELSE 'kenji.bauer' || '@example.com' END AS e "
        "FROM support_notes WHERE id = 1",
        "WITH t AS (SELECT note, 'kenji.bauer' AS a FROM support_notes WHERE id = 4) "
        "SELECT note, a || '@example.com' AS e FROM t",
    ],
)
def test_an_email_built_beside_a_detected_column_never_gets_its_column_token(detected_gateway, sql):
    # Value detection cleans only output that reads the note, or every output when the trace of
    # which does cannot follow the query; the built email is in that output each time.
    reply = detected_gateway.run_query(sql)
    assert KENJI_EMAIL not in reply
    assert TOP_CUSTOMER["email"] not in reply
    assert PERSONAL_MARK in reply


def test_an_email_built_where_nothing_is_cleaned_comes_back_as_typed(detected_gateway):
    # No output reads a cleaned column, so the reply is not cleaned and gives no token at all.
    reply = detected_gateway.run_query("SELECT 'kenji.bauer' || '@example.com' AS e")
    assert table_rows(reply) == [["kenji.bauer@example.com"]]


# Source: a value whose letters were cut out of other stored text and joined came back as the
# token its column gives. Letters of the demo shop's city names, one at a time beside a blank
# literal, spelled customer 4's name and gave the token customers.full_name has for her.
LENA = expected_token("PERSON", "Lena Santos")
# Each letter of "Lena Santos" as (customer id, position in that customer's city); None is the blank.
LENA_LETTERS = [(1, 1), (1, 4), (4, 8), (1, 2), None, (17, 1), (1, 2), (4, 8), (4, 5), (4, 6), (9, 8)]
LETTERS = [
    "' '" if at is None else f"(SELECT substr(city, {at[1]}, 1) FROM customers WHERE id = {at[0]})" for at in LENA_LETTERS
]
CUT_NAMES = [
    "SELECT " + " || ".join(LETTERS) + " AS n",
    "SELECT concat(" + ", ".join(LETTERS) + ") AS n",
    "SELECT " + " || ".join(f"chr(ascii({p}))" for p in LETTERS) + " AS n",
    "SELECT string_agg(c, '' ORDER BY k) AS n FROM ("
    + " UNION ALL ".join(f"SELECT {k} AS k, {p} AS c" for k, p in enumerate(LETTERS))
    + ") l",
    "WITH l AS (SELECT "
    + ", ".join(f"{p} AS c{i}" for i, p in enumerate(LETTERS))
    + ") SELECT "
    + " || ".join(f"c{i}" for i in range(len(LETTERS)))
    + " AS n FROM l",
]


def test_the_cut_letters_spell_a_customer_name():
    cities = {1: "Lakeview", 4: "Milltown", 9: "Hillcrest", 17: "Springfield"}
    assert "".join(" " if at is None else cities[at[0]][at[1] - 1] for at in LENA_LETTERS) == "Lena Santos"


@pytest.mark.parametrize("sql", CUT_NAMES)
def test_a_name_cut_letter_by_letter_from_stored_text_never_gets_its_token(cleaning_gateway, sql):
    reply = cleaning_gateway.run_query(sql)
    assert LENA not in reply
    assert table_rows(reply) == [[PERSONAL_MARK]]
    assert BUILT_MARK_NOTE in reply


def test_a_name_cut_from_stored_text_beside_a_detected_column_never_gets_its_token(detected_gateway):
    # Value detection cleans the UNION's one output column, as it reads the note.
    reply = detected_gateway.run_query(
        "SELECT note FROM support_notes WHERE id = 4 UNION ALL SELECT " + " || ".join(LETTERS)
    )
    assert LENA not in reply
    assert PERSONAL_MARK in reply


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT note FROM support_notes WHERE id = 1",
        "SELECT substr(note, 1, 23) AS n FROM support_notes WHERE id = 1",
        "SELECT coalesce(note, '') AS n FROM support_notes WHERE id = 1",
        "SELECT max(note) AS n FROM support_notes WHERE id = 1",
        "SELECT CASE WHEN id = 1 THEN note END AS n FROM support_notes WHERE id = 1",
        "SELECT n FROM (SELECT note AS n FROM support_notes WHERE id = 1) s",
    ],
)
def test_one_stored_text_cut_or_chosen_keeps_its_tokens(backend_source, tmp_path, monkeypatch, detector, sql):
    # With detect: names, SQL may compute on the note. A piece of one stored text, or one stored
    # text a query chooses, holds no letters from anywhere else, so its values keep their tokens.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = names_only_gateway(*backend_source, tmp_path, monkeypatch)
    try:
        reply = gateway.run_query(sql)
    finally:
        gateway.backend.close()
    assert table_rows(reply)[0][0].startswith(f"{KENJI} called from")
    assert PERSONAL_MARK not in reply


def test_two_stored_texts_joined_show_the_mark(backend_source, tmp_path, monkeypatch, detector):
    # Joined pieces of stored text cannot be told apart from cut letters, so a value found
    # there is marked, though each text selected on its own keeps its tokens.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = names_only_gateway(*backend_source, tmp_path, monkeypatch)
    try:
        joined = gateway.run_query(
            "SELECT s.note || ' ' || c.city AS n FROM support_notes s JOIN customers c ON c.id = s.customer_id "
            "WHERE s.id = 1"
        )
    finally:
        gateway.backend.close()
    mark = PERSONAL_MARK
    assert table_rows(joined) == [[f"{mark} called from {mark} about a late parcel. Send the update to {mark}. Milltown"]]
    assert BUILT_MARK_NOTE in joined


def test_a_token_column_joined_to_a_note_marks_the_name_after_the_token(backend_source, tmp_path, monkeypatch, detector):
    # Presidio reads customer 7's full_name token and the name that opens the note as one name.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = names_only_gateway(*backend_source, tmp_path, monkeypatch)
    try:
        joined = gateway.run_query(
            "SELECT c.full_name || ' ' || s.note AS n FROM support_notes s JOIN customers c ON c.id = s.customer_id "
            "WHERE s.id = 1"
        )
    finally:
        gateway.backend.close()
    mark = PERSONAL_MARK
    assert table_rows(joined) == [[f"{KENJI} {mark} called from {mark} about a late parcel. Send the update to {mark}."]]
    assert not [raw for raw in NOTE_RAW if raw in joined]


@pytest.mark.parametrize(
    "sql, built",
    [
        # Filters, conditions, sorts, blank text, a type's size, and where and how long a text
        # function cuts never come back as text.
        (
            "SELECT c.email, o.status FROM customers c JOIN orders o ON o.customer_id = c.id AND o.status <> 'x' "
            "WHERE o.status = 'shipped' GROUP BY 1, 2 ORDER BY 2 LIMIT 5",
            (),
        ),
        ("SELECT CASE WHEN status = 'paid' THEN status END, max(total) FILTER (WHERE status = 'x') FROM orders", ()),
        ("SELECT coalesce(status, ''), CAST(total AS VARCHAR(20)), upper(status) FROM orders", ()),
        ("SELECT substr(city, 1, 40), left(city, 3), right(city, 2), trim(city), initcap(city) FROM customers", ()),
        ("SELECT * EXCLUDE (id) FROM orders", ()),  # a star it cannot follow, but nothing built
        ("SELECT * REPLACE (upper(status) AS status) FROM orders", ()),
        ("SELECT to_json(c) FROM customers c", ()),  # a catalog table read whole
        # One stored value at a time, chosen, or kept apart in a list.
        ("SELECT min(status), max(total), any_value(status), list(status) FROM orders", ()),
        ("SELECT lag(status) OVER (ORDER BY id), first_value(status) OVER (PARTITION BY customer_id) FROM orders", ()),
        ("SELECT lead(status, 2) OVER (ORDER BY id), nth_value(status, 3) OVER (ORDER BY id) FROM orders", ()),
        ("SELECT lag(status, 1, 'none') OVER (ORDER BY id) FROM orders", (True,)),  # a default it typed
        ("SELECT (SELECT city FROM customers WHERE id = 1) AS c", ()),
        # Typed text is followed to the outputs it reaches, and only those.
        ("SELECT id, 'tag' AS kind, note FROM support_notes", (False, True, False)),
        ("SELECT * FROM (SELECT note, 'tag' AS kind FROM support_notes) s", (False, True)),
        ("WITH t AS (SELECT 'kenji.bauer' AS a) SELECT a || '@example.com', 1 > 0 FROM t", (True, False)),
        ("SELECT note FROM support_notes UNION ALL SELECT 'x'", (True,)),
        ("SELECT col0 FROM (VALUES ('x'))", (True,)),  # a name the database gave
        ('SELECT to_json(t) FROM (SELECT 1 AS "a@b.example") t', (True,)),  # a subquery read whole
        ("SELECT struct_pack(k := id) FROM orders", (True,)),  # a struct key
        ("SELECT 666 || '-' || 1", (True,)),
        ("SELECT * EXCLUDE (id), 'x' FROM orders", None),  # a star it cannot follow beside typed text
        ("SELECT * REPLACE ('x' AS status) FROM orders", None),
        # Joining or computing stored values builds one, however few the pieces and wherever cut.
        ("SELECT date_part('dow', ordered_on), status || ' ', CAST(total AS VARCHAR(20)) FROM orders", (True, True, False)),
        ("SELECT substr(city, 1, 1) || substr(city, 2, 1) FROM customers", (True,)),
        ("SELECT (SELECT substr(city, 1, 1) FROM customers WHERE id = 1) || ' ' AS n", (True,)),
        ("SELECT concat(city, city), string_agg(city, ''), chr(ascii(city)), lpad(city, 9) FROM customers", (True,) * 4),
        ("SELECT city, CAST(id * id AS VARCHAR), CAST(count(*) AS VARCHAR) FROM customers GROUP BY city", (False, True, True)),
        ("WITH l AS (SELECT substr(city, 1, 1) AS a, substr(city, 2, 1) AS b FROM customers) SELECT a, a || b FROM l", (False, True)),
        ("WITH t AS (SELECT * REPLACE (city || city AS city) FROM customers) SELECT city FROM t", (True,)),
        ("SELECT note FROM support_notes UNION ALL SELECT city || city FROM customers", (True,)),
    ],
)
def test_which_output_columns_the_query_builds(demo_duckdb, monkeypatch, sql, built):
    gateway = open_gateway("duckdb", str(demo_duckdb), monkeypatch=monkeypatch)
    try:
        assert rewrite(sql, gateway.catalog, max_rows=gateway.max_rows).built_outputs == built
    finally:
        gateway.backend.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, 'tag' AS kind, note FROM support_notes WHERE id = 1",
        "SELECT * FROM (SELECT 'tag' AS kind, note FROM support_notes WHERE id = 1) s",
        "WITH t AS (SELECT note, 'tag' AS kind FROM support_notes WHERE id = 1) SELECT kind, note FROM t",
        "SELECT CASE WHEN note IS NULL THEN 'none' END AS missing, note FROM support_notes WHERE id = 1",
    ],
)
def test_a_note_beside_typed_text_keeps_its_tokens(cleaning_gateway, detected_gateway, sql):
    # Only the output columns typed text reaches are marked; the note itself is not one.
    for gateway in (cleaning_gateway, detected_gateway):
        reply = gateway.run_query(sql)
        assert KENJI_NOTE in reply, sql
        assert PERSONAL_MARK not in reply, sql
        assert BUILT_MARK_NOTE not in reply, sql


def test_a_note_computed_with_typed_text_shows_the_mark(backend_source, tmp_path, monkeypatch, detector):
    # With detect: names, SQL may compute on the note. A value found where typed text reaches
    # cannot be told apart from a typed one, so the note's values are marked there too, and
    # the note selected on its own keeps its tokens.
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = names_only_gateway(*backend_source, tmp_path, monkeypatch)
    try:
        built = gateway.run_query("SELECT coalesce(note, 'none') AS n FROM support_notes WHERE id = 1")
        bare = gateway.run_query("SELECT note FROM support_notes WHERE id = 1")
    finally:
        gateway.backend.close()
    mark = PERSONAL_MARK
    assert table_rows(built) == [[f"{mark} called from {mark} about a late parcel. Send the update to {mark}."]]
    assert BUILT_MARK_NOTE in built
    assert table_rows(bare) == [[KENJI_NOTE]]


# Source: a task fixing the demo refusing date_part('dow', ordered_on) and SELECT 'Mark' AS label
# with reason typed-value, though value detection marks only support_notes.note.
def test_a_date_part_name_runs_when_the_query_reads_no_cleaned_column(detected_gateway):
    reply = detected_gateway.run_query("SELECT date_part('dow', ordered_on) AS d FROM orders")
    assert table_rows(reply)


def test_a_typed_label_runs_when_the_query_reads_no_cleaned_column(detected_gateway):
    reply = detected_gateway.run_query("SELECT 'Mark' AS label FROM orders")
    assert set(map(tuple, table_rows(reply))) == {("Mark",)}


def test_a_typed_email_beside_a_cleaned_column_is_still_refused(detected_gateway):
    with pytest.raises(GatewayError) as refusal:
        detected_gateway.run_query(f"SELECT '{TOP_CUSTOMER['email']}' AS e, note FROM support_notes")
    assert refusal.value.reason == "typed-value"


def test_date_part_names_and_plain_format_strings_run_with_cleaning_on(cleaning_gateway):
    # With cleaning on everywhere, a literal that only names a date part or format still runs.
    for sql in (
        "SELECT date_part('dow', ordered_on) FROM orders",
        "SELECT date_trunc('month', ordered_on) FROM orders",
    ):
        assert table_rows(cleaning_gateway.run_query(sql)), sql
    if cleaning_gateway.catalog.dialect == "duckdb":  # Postgres refuses strftime as a function
        assert table_rows(cleaning_gateway.run_query("SELECT strftime(ordered_on, '%Y-%m') FROM orders"))


def test_an_email_typed_as_a_format_string_is_still_refused(cleaning_gateway):
    # strftime copies the text of its format that is not a format code into its result.
    if cleaning_gateway.catalog.dialect != "duckdb":
        pytest.skip("strftime is DuckDB's; Postgres refuses it as a function")
    with pytest.raises(GatewayError) as refusal:
        cleaning_gateway.run_query(f"SELECT strftime(DATE '2024-01-01', '{TOP_CUSTOMER['email']}') AS e")
    assert refusal.value.reason == "typed-value"


def test_an_error_quoting_a_typed_email_marks_it_when_no_cleaned_column_is_read(detected_gateway):
    # Both databases quote the text they failed to convert in the error's first sentence.
    with pytest.raises(GatewayError) as failure:
        detected_gateway.run_query(f"SELECT CAST('{TOP_CUSTOMER['email']}' AS INTEGER) FROM orders")
    assert TOP_CUSTOMER["email"] not in str(failure.value)
    assert "EMAIL" not in str(failure.value)
    assert PERSONAL_MARK in str(failure.value)


def test_an_error_that_quoted_a_typed_email_only_in_its_sql_line_keeps_its_first_sentence(detected_gateway):
    # From the SQL-errors work: quoted SQL lines are dropped from database errors, and the first
    # sentence is kept. DuckDB quotes the typed email only on its LINE 1 line here.
    if detected_gateway.catalog.dialect != "duckdb":
        pytest.skip("Postgres quotes the typed text in its first sentence, as the test above covers")
    with pytest.raises(GatewayError) as failure:
        detected_gateway.run_query(f"SELECT '{TOP_CUSTOMER['email']}' + 1 FROM orders")
    assert TOP_CUSTOMER["email"] not in str(failure.value)
    assert "EMAIL" not in str(failure.value)
    assert "Could not choose a best candidate function" in str(failure.value)


# Source: a review found that a database error quoting a value the query typed came back with
# that value's column token, which is the lookup the typed-value check stops. Comparing each
# literal with the error missed a value split across literals, as in the second query.
TYPED_IN_ERRORS = [
    f"SELECT CAST('{TOP_CUSTOMER['email']}' AS INTEGER)",
    "SELECT CAST('kenji.bauer' || '@example.com' AS INTEGER)",
    "SELECT id FROM orders WHERE total = 'kenji.bauer' || '@example.com'",
    "SELECT o.id FROM orders o JOIN customers c ON o.customer_id = c.id AND o.total = 'kenji.' || 'bauer@example.com'",
]


def assert_error_holds_no_typed_token(gateway, sql: str) -> None:
    with pytest.raises(GatewayError) as failure:
        gateway.run_query(sql)
    message = str(failure.value)
    assert message.startswith("The database rejected the query: ")
    assert KENJI_EMAIL not in message
    assert TOP_CUSTOMER["email"] not in message


@pytest.mark.parametrize("sql", TYPED_IN_ERRORS)
def test_a_database_error_never_gives_a_typed_value_its_token_with_cleaning_on(cleaning_gateway, sql):
    assert_error_holds_no_typed_token(cleaning_gateway, sql)


@pytest.mark.parametrize("sql", TYPED_IN_ERRORS)
def test_a_database_error_never_gives_a_typed_value_its_token_with_value_detection(detected_gateway, sql):
    assert_error_holds_no_typed_token(detected_gateway, sql)


def test_an_error_on_a_date_part_query_keeps_its_hint(detected_gateway):
    with pytest.raises(GatewayError) as failure:
        detected_gateway.run_query("SELECT date_part('dow', ordred_on) FROM orders")
    assert "withheld" not in str(failure.value)
    # The database's own hint names the column it suggests; the cleaner may rewrite the typo.
    assert "ordered_on" in str(failure.value)


def test_plain_literals_and_filters_still_run_with_cleaning_on(cleaning_gateway):
    assert table_rows(cleaning_gateway.run_query("SELECT 'hello' AS greeting")) == [["hello"]]
    assert table_rows(cleaning_gateway.run_query("SELECT DATE '2024-01-01' AS d")) == [["2024-01-01"]]
    assert table_rows(cleaning_gateway.run_query("SELECT 'x' AS tag FROM customers WHERE id = 1")) == [["x"]]


def test_partial_matches_in_links_and_labeled_numbers_cover_the_whole_value():
    clean = Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())
    for label, value in (
        ("See", "https://192.0.2.1:8000/patients/example?visit=9481"),
        ("Health plan beneficiary number:", "PLAN-4381-9852-01"),
        ("Card number:", "3723 394563 10006"),
        ("Address:", "249 Fortuna Ave 102C"),
    ):
        assert clean.clean_text(f"{label} {value}.", mark="[X]") == f"{label} [X]."

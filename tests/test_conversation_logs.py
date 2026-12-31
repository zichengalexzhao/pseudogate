"""Conversation logs: personal data and secrets inside long chat traces and their JSON.

Intent: LLM conversation logs, such as a Langfuse export copied into a DuckDB table, hold
names, emails, phone numbers, street addresses, card numbers, IP addresses and secrets inside
long JSON text. Every one of them comes back as a token (a secret as a SECRET token); a long
trace is cleaned in overlapping pieces cut at sentence or message ends instead of withheld;
JSON stays valid JSON with its keys kept; a lone first or last name takes the token of the
full name found in the same cell; and text repeated across rows is read once. Names are
marked even where chat text hides them from the model's entity tagger (typed in lower case,
after a greeting, a first name the tagger leaves off): a word wrongly taken for a name is a
smaller harm than a name left readable. An agent reads messages from a table that holds one per
row: JSON functions on a column found to hold personal text would run on its raw text, so they are
refused (a reported leak, see test_free_text.py).

Everyone, every address, card, IP address and key below is made up. Card numbers are the
card networks' published test numbers, IP addresses come from the documentation ranges, and
keys are built from pieces so this file holds no string a secret scanner takes for a real key.
"""

from __future__ import annotations

import json

import duckdb
import pytest
from conftest import TEST_KEY, expected_token, open_gateway, table_rows

from pseudogate.backends import Result
from pseudogate.freetext import CHUNK_CHARS, CHUNK_OVERLAP, WITHHELD, Cleaner, Detector, chunks
from pseudogate.gateway import GatewayError
from pseudogate.tokens import TOKEN_IN_TEXT, TokenKey

SYSTEM_PROMPT = "You are the support agent for Willow Mugs. Answer briefly and never promise refunds."

INES = "Ines Weber"
INES_EMAIL = "ines.weber@example.com"
INES_PHONE = "(415) 555-0134"
INES_ADDRESS = "57 Willow Bend Lane, Fairview, OR 97024"
INES_CARD = "4111 1111 1111 1111"
INES_IP = "203.0.113.7"
TOMASZ = "Tomasz Nowak"
TOMASZ_EMAIL = "tomasz.nowak@example.org"
TOMASZ_PHONE = "+1-202-555-0188"
TOMASZ_ADDRESS = "1290 Harbor Avenue, Apt 4B, Riverton, CA 94110"
TOMASZ_CARD = "5555-5555-5555-4444"
TOMASZ_CARD_END = "4242"
TOMASZ_IP = "198.51.100.23"
OPENAI_KEY = "sk-" + "proj-" + "Q7xV2mN9pL4rT8wK3zB6yH1d"
AWS_KEY_ID = "AKIA" + "Z7Q4M2X9P1L8K3B6"
GITHUB_TOKEN = "ghp" + "_" + "R4nD0mL00k1nGt0k3nF0rT3st1ngOnLy9x2"
BEARER = "mF3kQ9vT2xR7pL5wN8zC4bJ1"
DB_PASSWORD = "Wq8zR3pK1m"
PRIVATE_KEY = (
    "-----BEGIN " + "PRIVATE KEY-----\n"
    "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7madeupkeyonly\n"
    "q8Zt2Lw4Rk9Vb3Nf6Hs1Jd5Xc7Pm0Ty2Ga8We4Qo6Ui1Ez3Ar5Sx7Dv9Fb2Gn4Hk6Jm\n"
    "-----END " + "PRIVATE KEY-----"
)
METADATA_KEY = "lf" + "-demo-" + "7Hq2Zx9Kp3Lm"

PLANTED = {
    "PERSON": [INES, TOMASZ],
    "EMAIL": [INES_EMAIL, TOMASZ_EMAIL],
    "PHONE": [INES_PHONE, TOMASZ_PHONE],
    "ADDRESS": [INES_ADDRESS, TOMASZ_ADDRESS],
    "CARD": [INES_CARD, TOMASZ_CARD, TOMASZ_CARD_END],
    "IP": [INES_IP, TOMASZ_IP],
    "SECRET": [OPENAI_KEY, AWS_KEY_ID, GITHUB_TOKEN, BEARER, DB_PASSWORD, PRIVATE_KEY, METADATA_KEY],
}
# Parts of the planted values that must not be left raw either, such as a lone first name.
RAW_PARTS = ["Ines", "Weber", "Tomasz", "Nowak", "Willow Bend", "Harbor Avenue", "1111 1111", "5555-5555", "PRIVATE KEY"]


def chat_export() -> list[dict]:
    """Rows of a Langfuse-style observations export: input and output are JSON text, metadata an object."""
    ines = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "name": "Ines", "content": f"Hi, I'm {INES}. My parcel never arrived.\nEmail me at {INES_EMAIL} or call {INES_PHONE}."},
        {"role": "assistant", "content": "Sorry Ines! Which address did you order to?"},
        {"role": "user", "content": f"{INES_ADDRESS}. I paid with card {INES_CARD}."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup_order", "arguments": json.dumps({"email": INES_EMAIL, "ip": INES_IP})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": f"Order 1042 for Ms. Weber, placed from IP {INES_IP}."},
    ]
    tomasz = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"{TOMASZ} here, {TOMASZ_EMAIL}, {TOMASZ_PHONE}. My Visa card ending {TOMASZ_CARD_END} was charged twice."},
        {"role": "assistant", "content": f"Thanks Tomasz. Is your address still {TOMASZ_ADDRESS}?"},
        {"role": "user", "content": f"Yes. Our developer pasted the api key {OPENAI_KEY} and {AWS_KEY_ID} here by mistake. Mastercard {TOMASZ_CARD}, logged in from {TOMASZ_IP}."},
    ]
    deploy = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "The deploy failed. Log lines:\n"
                f"Authorization: Bearer {BEARER}\n"
                f"DATABASE_URL=postgres://app:{DB_PASSWORD}@db.internal:5432/shop\n"
                f"{PRIVATE_KEY}\n"
                f"pushed with {GITHUB_TOKEN}"
            ),
        },
    ]
    return [
        {
            "id": "obs-1", "trace_id": "trace-1", "trace_name": "support-chat", "user_id": INES_EMAIL,
            "input": json.dumps(ines), "output": json.dumps({"role": "assistant", "content": "Thanks, Ines. Order 1042 ships tomorrow."}),
            "metadata": {"client": "web", "api_key": METADATA_KEY},
        },
        {
            "id": "obs-2", "trace_id": "trace-2", "trace_name": "support-chat", "user_id": TOMASZ_EMAIL,
            "input": json.dumps(tomasz), "output": json.dumps({"role": "assistant", "content": "Mr. Nowak, please rotate those keys now."}),
            "metadata": {"client": "ios", "api_key": None},
        },
        {
            "id": "obs-3", "trace_id": "trace-3", "trace_name": "deploy-help", "user_id": "dev-7",
            "input": json.dumps(deploy), "output": json.dumps({"role": "assistant", "content": "Rotate the key and the password."}),
            "metadata": {"client": "cli", "api_key": None},
        },
    ]


@pytest.fixture
def chat_table(tmp_path):
    """The export as JSONL, copied into DuckDB tables as the README's recipe does: the
    observations whole, and their messages one per row."""
    export = tmp_path / "observations.jsonl"
    export.write_text("".join(json.dumps(row) + "\n" for row in chat_export()), encoding="utf-8")
    path = tmp_path / "langfuse.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE observations AS SELECT * FROM read_json(?, format = 'newline_delimited')", [str(export)])
        con.execute(
            "CREATE TABLE messages AS "
            "SELECT id, unnest(json_extract_string(input, '$[*].content')) AS content FROM observations"
        )
    return path


@pytest.fixture
def cleaner(detector):
    return Cleaner(TokenKey(TEST_KEY.encode()), detector)


def raw_left(text: str) -> list[str]:
    """Planted values and their parts still in text; tokens are taken out first, as their hex could hold digits such as 4242."""
    bare = TOKEN_IN_TEXT.sub("", text)
    return [raw for values in PLANTED.values() for raw in values + RAW_PARTS if raw in bare]


def test_every_planted_value_in_a_chat_export_comes_back_as_a_token(chat_table, cleaner):
    with duckdb.connect(str(chat_table), read_only=True) as con:
        cursor = con.execute("SELECT * FROM observations ORDER BY id")
        result = Result([d[0] for d in cursor.description], cursor.fetchall(), truncated=False)
    cleaned = cleaner.clean(result)
    text = "\n".join(str(cell) for row in cleaned.rows for cell in row)
    assert raw_left(text) == []
    expected = {expected_token(kind, value) for kind, values in PLANTED.items() for value in values}
    assert sorted(token for token in expected if token not in text) == []
    roles = result.columns.index("input")
    for before, after in zip(result.rows, cleaned.rows):
        assert [m["role"] for m in json.loads(after[roles])] == [m["role"] for m in json.loads(before[roles])]


def test_an_agent_reading_messages_through_the_gateway_sees_only_tokens(chat_table, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway("duckdb", str(chat_table), "--clean-free-text", monkeypatch=monkeypatch)
    try:
        # JSON functions would run on the raw text, so the messages are split when they are copied in.
        with pytest.raises(GatewayError) as refusal:
            gateway.run_query("SELECT id, unnest(json_extract_string(input, '$[*].content')) FROM observations")
        reply = gateway.run_query("SELECT id, content FROM messages ORDER BY id")
    finally:
        gateway.backend.close()
    assert refusal.value.reason == "free-text"
    assert raw_left(reply) == []
    contents = [content for _, content in table_rows(reply)]
    assert f"{expected_token('ADDRESS', INES_ADDRESS)}. I paid with card {expected_token('CARD', INES_CARD)}." in contents
    assert (
        f"Yes. Our developer pasted the api key {expected_token('SECRET', OPENAI_KEY)} and "
        f"{expected_token('SECRET', AWS_KEY_ID)} here by mistake. Mastercard {expected_token('CARD', TOMASZ_CARD)}, "
        f"logged in from {expected_token('IP', TOMASZ_IP)}."
    ) in contents


def test_json_text_stays_valid_json_with_its_keys_and_only_its_values_cleaned(cleaner):
    # Python's json.dumps writes "María" as "María" and a line break as "\n"; read as raw
    # text, neither name would be found, and a token after "\" would break the JSON.
    trace = json.dumps(
        {
            "messages": [
                {"role": "user", "name": "Ines", "content": f"Hola.\n{INES} here, and my colleague María García."},
                {
                    "role": "assistant",
                    "tool_calls": [{"type": "function", "function": {"name": "lookup_customer", "arguments": json.dumps({"email": INES_EMAIL})}}],
                },
            ],
            "participants": {INES: "customer"},
        }
    )
    cleaned = json.loads(cleaner.clean_text(trace))
    ines = expected_token("PERSON", INES)
    assert cleaned == {
        "messages": [
            {"role": "user", "name": ines, "content": f"Hola.\n{ines} here, and my colleague {expected_token('PERSON', 'María García')}."},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {"name": "lookup_customer", "arguments": json.dumps({"email": expected_token("EMAIL", INES_EMAIL)})},
                    }
                ],
            },
        ],
        "participants": {ines: "customer"},
    }


def test_addresses_cards_and_ip_addresses_become_tokens(cleaner):
    text = (
        f"Ship to {TOMASZ_ADDRESS}. Charge {INES_CARD}; the Visa card ending {TOMASZ_CARD_END} was declined. "
        f"Seen from {INES_IP}."
    )
    assert cleaner.clean_text(text) == (
        f"Ship to {expected_token('ADDRESS', TOMASZ_ADDRESS)}. Charge {expected_token('CARD', INES_CARD)}; "
        f"the Visa card ending {expected_token('CARD', TOMASZ_CARD_END)} was declined. Seen from {expected_token('IP', INES_IP)}."
    )


def test_secrets_become_secret_tokens(cleaner):
    text = (
        f"key {OPENAI_KEY} and {AWS_KEY_ID}\nAuthorization: Bearer {BEARER}\n"
        f"url postgres://app:{DB_PASSWORD}@db.internal/shop\n{PRIVATE_KEY}\ntoken {GITHUB_TOKEN}"
    )
    secret = {value: expected_token("SECRET", value) for value in PLANTED["SECRET"]}
    assert cleaner.clean_text(text) == (
        f"key {secret[OPENAI_KEY]} and {secret[AWS_KEY_ID]}\nAuthorization: Bearer {secret[BEARER]}\n"
        f"url postgres://app:{secret[DB_PASSWORD]}@db.internal/shop\n{secret[PRIVATE_KEY]}\ntoken {secret[GITHUB_TOKEN]}"
    )
    assert json.loads(cleaner.clean_text(json.dumps({"api_key": METADATA_KEY}))) == {"api_key": secret[METADATA_KEY]}


def test_a_lone_first_or_last_name_takes_the_token_of_the_full_name_in_its_cell(cleaner):
    ines = expected_token("PERSON", INES)
    assert cleaner.clean_text(f"Sorry Ines! {INES} wrote again. Ms. Weber wants a refund.") == (
        f"Sorry {ines}! {ines} wrote again. Ms. {ines} wants a refund."
    )
    # Two full names share "Ines", so a lone Ines could be either and keeps a token of its own.
    two = cleaner.clean_text(f"{INES} and Ines Kohl both wrote. Ines asked first.")
    assert two == (
        f"{ines} and {expected_token('PERSON', 'Ines Kohl')} both wrote. {expected_token('PERSON', 'Ines')} asked first."
    )
    # Another cell knows nothing of the full name.
    rows = cleaner.clean(Result(["note"], [(f"{INES} called.",), ("Ines called back.",)], truncated=False)).rows
    assert rows == [(f"{ines} called.",), (f"{expected_token('PERSON', 'Ines')} called back.",)]


def test_names_typed_in_lower_case_become_tokens(cleaner):
    assert cleaner.clean_text("thanks priya you're the best") == (
        f"thanks {expected_token('PERSON', 'priya')} you're the best"
    )
    assert cleaner.clean_text("i already talked to mateo about it") == (
        f"i already talked to {expected_token('PERSON', 'mateo')} about it"
    )


def test_a_name_after_a_greeting_or_an_introduction_becomes_a_token(cleaner):
    # Written alone, Mateo and Diego are places to the model's tagger (San Mateo, San Diego).
    assert cleaner.clean_text("Hello Mateo! Your ticket is now closed.") == (
        f"Hello {expected_token('PERSON', 'Mateo')}! Your ticket is now closed."
    )
    assert cleaner.clean_text("Thanks, Diego!") == f"Thanks, {expected_token('PERSON', 'Diego')}!"
    assert cleaner.clean_text("hey, olusegun here. still no refund") == (
        f"hey, {expected_token('PERSON', 'olusegun')} here. still no refund"
    )
    assert cleaner.clean_text("this is joaquin, order 5521") == f"this is {expected_token('PERSON', 'joaquin')}, order 5521"


def test_a_first_name_the_tagger_leaves_off_a_full_name_is_part_of_its_token(cleaner):
    assert cleaner.clean_text("Grace Hill and Hope Martin share the account.") == (
        f"{expected_token('PERSON', 'Grace Hill')} and {expected_token('PERSON', 'Hope Martin')} share the account."
    )
    assert cleaner.clean_text("Will Turner wrote back.") == f"{expected_token('PERSON', 'Will Turner')} wrote back."


def test_a_name_from_the_cell_written_in_another_casing_takes_its_token(cleaner):
    ines = expected_token("PERSON", INES)
    assert cleaner.clean_text(f"{INES} opened the ticket. INES wrote again in capitals.") == (
        f"{ines} opened the ticket. {ines} wrote again in capitals."
    )


def test_a_50000_character_trace_is_cleaned_not_withheld(cleaner):
    chat = [
        {"role": "user", "content": f"Question {n}: does the large blue mug fit in a standard dishwasher rack?"}
        if n % 2 == 0
        else {"role": "assistant", "content": f"Answer {n}: yes, the large blue mug fits the top rack and stays bright."}
        for n in range(340)
    ]
    catalog = " ".join(
        f"Item {n} is a stoneware mug in glaze number {n % 12}, sold in sets of {n % 4 + 1}." for n in range(250)
    )
    planted = f" Supplier contact: {TOMASZ}, {TOMASZ_PHONE}, {TOMASZ_ADDRESS}. Billing card {TOMASZ_CARD} from {TOMASZ_IP}. "
    middle = len(catalog) // 2
    tool = {"role": "tool", "content": catalog[:middle] + planted + catalog[middle:]}
    trace = json.dumps(
        [{"role": "user", "content": f"I'm {INES}, write to {INES_EMAIL}."}, *chat[:170], tool, *chat[170:],
         {"role": "user", "content": f"My key is {OPENAI_KEY}."}]
    )
    assert len(trace) >= 50_000 and len(tool["content"]) > 2 * CHUNK_CHARS
    cleaned = cleaner.clean_text(trace)
    assert cleaned != WITHHELD
    assert raw_left(cleaned) == []
    for kind, value in [("PERSON", INES), ("EMAIL", INES_EMAIL), ("PERSON", TOMASZ), ("PHONE", TOMASZ_PHONE),
                        ("ADDRESS", TOMASZ_ADDRESS), ("CARD", TOMASZ_CARD), ("IP", TOMASZ_IP), ("SECRET", OPENAI_KEY)]:
        assert expected_token(kind, value) in cleaned
    assert len(json.loads(cleaned)) == len(chat) + 3


def test_long_text_is_read_in_pieces_cut_at_line_and_sentence_ends():
    lines = [f"Customer {n} asked about order {1000 + n}. The agent answered within the hour." for n in range(400)]
    text = "\n".join(lines)
    pieces = chunks(text)
    assert len(pieces) > 1
    assert pieces[0][0] == 0 and pieces[-1][1] == len(text)
    for (start, end), (next_start, _) in zip(pieces, pieces[1:]):
        assert end - start <= CHUNK_CHARS
        assert end - next_start >= CHUNK_OVERLAP
        assert text[end - 1] == "\n" and text[next_start - 1] in "\n "


def test_an_email_cut_by_a_piece_boundary_is_whole_in_the_next_piece(cleaner):
    # A tool's output with no space or line end: the first piece ends at the email's last "." or "@" before its size.
    head = "Tool output: " + "BLUE-MUG;RED-CUP;" * CHUNK_CHARS
    head = head[: CHUNK_CHARS - 8].rstrip(";") + ";"
    text = head + INES_EMAIL + ";GREEN-BOWL;" + "TEAPOT;" * 50 + " end of output."
    assert chunks(text)[0][1] < len(head) + len(INES_EMAIL)
    cleaned = cleaner.clean_text(text)
    assert cleaned == head + expected_token("EMAIL", INES_EMAIL) + text[len(head) + len(INES_EMAIL) :]


def test_text_repeated_across_rows_is_read_once(detector):
    class Recording:
        def __init__(self):
            self.texts: list[str] = []

        def analyze(self, text, **options):
            self.texts.append(text)
            return detector._analyzer.analyze(text=text, **options)

    analyzer = Recording()
    cleaner = Cleaner(TokenKey(TEST_KEY.encode()), Detector(analyzer))
    rows = [
        (json.dumps([{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": question}]),)
        for question in (f"I'm {INES}.", f"I'm {TOMASZ}.", "Where is my parcel?")
    ]
    first = cleaner.clean(Result(["input"], rows, truncated=False))
    assert analyzer.texts.count(SYSTEM_PROMPT) == 1
    calls = len(analyzer.texts)
    assert cleaner.clean(Result(["input"], rows, truncated=False)) == first
    assert len(analyzer.texts) == calls


def test_healthcare_trace_through_mcp(tmp_path, monkeypatch, detector):
    """Reconstruct a failed synthetic appointment lookup from an export without sampling."""
    import anyio
    from mcp import Client

    from pseudogate.server import build_server

    events = [
        ("lookup_slots", "ok", {"calls": [{"arguments": json.dumps({"email": INES_EMAIL})}]}),
        ("book_visit", "error", {"error": f"Slot expired. Call {INES_PHONE}.", "key": OPENAI_KEY}),
        ("lookup_slots", "ok", {"retry": True}),
    ]
    export = tmp_path / "observations.jsonl"
    export.write_text("".join(json.dumps(dict(step=i, tool=tool, status=status, payload=json.dumps(data))) + "\n"
                              for i, (tool, status, data) in enumerate(events)), encoding="utf-8")
    path = tmp_path / "events.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE observations AS SELECT * FROM read_json(?, format='newline_delimited')", [str(export)])
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    gateway = open_gateway("duckdb", str(path), "--clean-free-text", monkeypatch=monkeypatch)

    async def inspect():
        async with Client(build_server(gateway)) as client:
            assert raw_left(client.instructions) == []
            result = await client.call_tool("run_query", {"sql": "SELECT * FROM observations ORDER BY step"})
            assert not result.is_error
            text = result.content[0].text
            assert raw_left(text) == []
            rows = table_rows(text)
            assert [(t, s) for _, t, s, _ in rows] == [(t, s) for t, s, _ in events]
            args = json.loads(rows[0][3].replace("\\\\", "\\"))["calls"][0]["arguments"]
            assert json.loads(args)["email"] == expected_token("EMAIL", INES_EMAIL)
            assert "expired" in rows[1][3] and "SECRET_" in rows[1][3] and "PHONE_" in rows[1][3]
            gateway.max_rows = 2
            partial = await client.call_tool("run_query", {"sql": "SELECT * FROM observations ORDER BY step"})
            assert "more rows were cut" in partial.content[0].text and not raw_left(partial.content[0].text)

    try:
        anyio.run(inspect)
    finally:
        gateway.backend.close()

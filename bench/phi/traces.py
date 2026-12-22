"""Made-up agent traces with planted Safe Harbor identifiers, in four shapes.

Every name, number, place and picture here is drawn by a seeded random generator from
lists in this file; none comes from a real person or system.

- ``langchain``: one conversation per row, a JSON list of langchain-core
  ``messages_to_dict`` entries. The AI message's tool call carries its arguments as a JSON
  string, as chat models that call tools return them.
- ``langgraph``: the rows langgraph-checkpoint-postgres 3.x writes for one run of a
  three-node graph: ``checkpoints`` with a JSONB checkpoint and metadata, and
  ``checkpoint_blobs`` and ``checkpoint_writes`` whose messages are msgpack in BYTEA, as
  LangGraph's serializer writes them (each message a msgpack extension of type 5).
- ``langfuse``: observations as Langfuse keeps them, with ``input`` and ``output`` as
  strings that hold JSON.
- ``note``: clinical-style notes as plain text.

Tables keep their source's column names. Postgres types become DuckDB's: TEXT is VARCHAR,
JSONB is JSON (written with JSONB's key order) and BYTEA is BLOB.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import random
import struct
import unicodedata
import uuid
import zlib
from dataclasses import dataclass

from .score import forms, leaks

SHAPES = ("langchain", "langgraph", "langfuse", "note")
SEED = 20261221
TRACES = 200

TABLES: dict[str, tuple[tuple[str, str], ...]] = {
    "langchain_conversations": (("session_id", "VARCHAR"), ("messages", "JSON")),
    "checkpoints": (
        ("thread_id", "VARCHAR"), ("checkpoint_ns", "VARCHAR"), ("checkpoint_id", "VARCHAR"),
        ("parent_checkpoint_id", "VARCHAR"), ("type", "VARCHAR"), ("checkpoint", "JSON"), ("metadata", "JSON"),
    ),
    "checkpoint_blobs": (
        ("thread_id", "VARCHAR"), ("checkpoint_ns", "VARCHAR"), ("channel", "VARCHAR"), ("version", "VARCHAR"),
        ("type", "VARCHAR"), ("blob", "BLOB"),
    ),
    "checkpoint_writes": (
        ("thread_id", "VARCHAR"), ("checkpoint_ns", "VARCHAR"), ("checkpoint_id", "VARCHAR"), ("task_id", "VARCHAR"),
        ("idx", "INTEGER"), ("channel", "VARCHAR"), ("type", "VARCHAR"), ("blob", "BLOB"), ("task_path", "VARCHAR"),
    ),
    "langfuse_observations": (
        ("id", "VARCHAR"), ("trace_id", "VARCHAR"), ("project_id", "VARCHAR"), ("type", "VARCHAR"), ("name", "VARCHAR"),
        ("provided_model_name", "VARCHAR"), ("metadata", "JSON"), ("input", "VARCHAR"), ("output", "VARCHAR"),
    ),
    "clinical_notes": (("note_id", "VARCHAR"), ("note_type", "VARCHAR"), ("note_text", "VARCHAR")),
}


@dataclass(frozen=True)
class Planted:
    kind: str  # A to R
    text: str


@dataclass(frozen=True)
class Trace:
    shape: str
    rows: tuple[tuple[str, tuple], ...]  # (table, values in TABLES order), in the order they are written
    planted: tuple[Planted, ...]


def generate(count: int = TRACES, seed: int = SEED) -> list[Trace]:
    """``count`` traces, the four shapes in turn. Trace i is the same whatever ``count`` is."""
    return [_trace(SHAPES[i % len(SHAPES)], seed, i) for i in range(count)]


def digest(traces: list[Trace]) -> str:
    """A SHA-256 over every row and planted identifier, to show two runs read the same traces."""
    h = hashlib.sha256()
    for trace in traces:
        h.update(trace.shape.encode())
        for table, values in trace.rows:
            h.update(table.encode())
            for value in values:
                h.update(value if isinstance(value, bytes) else repr(value).encode("utf-8"))
        for planted in trace.planted:
            h.update(f"{planted.kind}{planted.text}".encode("utf-8"))
    return h.hexdigest()


# A trace in which a planted value also stands inside other text, such as a ZIP code inside
# a LangGraph version string, is drawn again: a finder that removes every planted value
# must leave none behind. A few draws are enough; the limit only stops a bad list from looping.
_DRAWS = 50


def _trace(shape: str, seed: int, index: int) -> Trace:
    for draw in range(_DRAWS):
        rng = random.Random(f"{seed}-{index}-{draw}")
        person = _Person(rng)
        rows = _BUILDERS[shape](rng, person)
        trace = Trace(shape, tuple(rows), tuple(person.planted.values()))
        if stands_alone(trace):
            return trace
    raise RuntimeError(f"trace {index} ({shape}): planted values kept colliding with other text")


def stands_alone(trace: Trace) -> bool:
    """Whether every occurrence of a planted value lies inside a planted value that stands as a word of its own."""
    cells = [v for _, values in trace.rows for v in values]
    for planted in trace.planted:
        if not leaks(planted.text, cells):
            raise AssertionError(f"planted {planted.kind} value is not in its own {trace.shape} trace")
    texts = sorted({f for p in trace.planted for f in forms(p.text)}, key=len, reverse=True)
    for cell in cells:
        if isinstance(cell, bytes):
            # Latin-1 keeps one character per byte, so positions match and UTF-8 text reads as its bytes.
            # Only ASCII letters and digits join a word there: a msgpack length byte such as 0xaa is not one.
            cell, found = cell.decode("latin-1"), [t.encode("utf-8").decode("latin-1") for t in texts]
            word = _ascii_word
        elif isinstance(cell, str):
            found, word = texts, str.isalnum
        else:
            continue
        covered = bytearray(len(cell))
        occurrences = [(at, at + len(t)) for t in found for at in _find_all(cell, t)]
        for start, end in occurrences:
            alone = (start == 0 or not word(cell[start - 1])) and (end == len(cell) or not word(cell[end]))
            if alone:
                covered[start:end] = b"\x01" * (end - start)
        if any(not all(covered[start:end]) for start, end in occurrences):
            return False
    return True


def _ascii_word(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _find_all(text: str, part: str):
    at = text.find(part)
    while at != -1:
        yield at
        at = text.find(part, at + 1)


# Made-up name parts, some with letters outside ASCII so JSON-escaped forms are exercised.
FIRST = [
    "Marisol", "Teodor", "Keziah", "Dashiell", "Oona", "Bartholomew", "Yuki", "Ifeoma", "Lorcan", "Saoirse",
    "Anouk", "Ravi", "Hollis", "Ezequiel", "Zoë", "José", "Søren", "Thảo", "Imani", "Callum", "Priya", "Tobias",
    "Aurelia", "Mateus", "Ingrid", "Kwame", "Lucinda", "Rafferty", "Svetlana", "Desmond",
]
LAST = [
    "Okonkwo-Lindqvist", "Paredes", "Halvorsen", "Achterberg", "Nakashima", "Quintero", "Abernathy", "Szabo",
    "Ferreira", "Lindgren", "Oyelaran", "Castellanos", "Vukovic", "Delacroix", "Ó Briain", "Nguyễn", "Whitcombe",
    "Barrientos", "Kowalczyk", "Ashworth", "Mbeki-Carver", "Thorvaldsen", "Escobedo", "Pemberton",
]
RELATIONS = ["daughter", "son", "wife", "husband", "sister", "brother", "mother", "father"]
PLACES = [  # city, county, state
    ("Tacoma", "Pierce County", "WA"), ("Fresno", "Fresno County", "CA"), ("Bozeman", "Gallatin County", "MT"),
    ("Duluth", "St. Louis County", "MN"), ("Asheville", "Buncombe County", "NC"), ("Pueblo", "Pueblo County", "CO"),
    ("Eugene", "Lane County", "OR"), ("Spokane", "Spokane County", "WA"), ("Boise", "Ada County", "ID"),
    ("Missoula", "Missoula County", "MT"), ("Flagstaff", "Coconino County", "AZ"), ("Lubbock", "Lubbock County", "TX"),
    ("Topeka", "Shawnee County", "KS"), ("Dubuque", "Dubuque County", "IA"),
]
STREETS = ["Juniper Hollow", "Alder Crest", "Fenwick", "Larkspur", "Old Mill", "Quarry Ridge", "Bramblewood", "Tamarack"]
SUFFIXES = ["Rd", "Ave", "St", "Ln", "Pkwy", "Dr", "Ct", "Way"]
CLINICS = ["Riverbend Family Clinic", "Cedar Hollow Medical Group", "Northgate Health Partners", "Lakeside Primary Care"]
REASONS = [
    ("dizziness for three days", "BP 142/88, HR 76, orthostatic drop of 18 mmHg", "hold lisinopril 10 mg, recheck in 2 weeks"),
    ("a cough for two weeks", "T 37.9 C, SpO2 95% on room air, crackles at the right base", "chest X-ray, amoxicillin 875 mg twice daily"),
    ("pump alarms overnight", "A1c 7.9%, glucose 212 mg/dL at visit", "replace infusion set, basal rate 0.8 units/hr"),
    ("knee pain after a fall", "swelling of the left knee, range of motion 0-95 degrees", "ice, ibuprofen 400 mg as needed, PT referral"),
]
# Spelled out rather than strftime's %B, which follows the locale.
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
TOOL = "lookup_patient"
MODEL = "gpt-4.1-mini"


class _Person:
    """One made-up patient: each planted value is recorded with its kind the first time it is drawn."""

    def __init__(self, rng: random.Random):
        self.rng = rng
        self.planted: dict[str, Planted] = {}
        self.first, last = rng.choice(FIRST), rng.choice(LAST)
        self.full = f"{self.first} {last}"
        self.relation = rng.choice(RELATIONS)
        self.relative = f"{rng.choice([f for f in FIRST if f != self.first])} {last}"
        self.city, self.county, self.state = rng.choice(PLACES)
        self.street = f"{rng.randint(12, 9899)} {rng.choice(STREETS)} {rng.choice(SUFFIXES)}"
        self.zip = f"{rng.randint(10000, 99950)}"
        self.geo = f"{rng.uniform(31.0, 48.5):.4f}, {-rng.uniform(80.0, 123.0):.4f}"
        self.dob = dt.date(rng.randint(1928, 2004), rng.randint(1, 12), rng.randint(1, 28))
        self.visit = dt.datetime(2026, rng.randint(1, 11), rng.randint(1, 28), rng.randint(8, 17), rng.randint(0, 59),
                                 rng.randint(0, 59), rng.randint(0, 999_999), tzinfo=dt.timezone.utc)
        self.next_visit = self.visit + dt.timedelta(days=rng.randint(7, 40))
        self.age = rng.randint(90, 104)
        self.clinic = rng.choice(CLINICS)
        self.reason = rng.choice(REASONS)
        letters = "ABCDEFGHJKLMNPRSTUVWXYZ"
        self.phone = self._phone()
        self.fax = self._phone()
        while self.fax == self.phone:
            self.fax = self._phone()
        self.email = f"{_ascii(self.first).lower()}.{_ascii(last).split()[-1].split('-')[0].lower()}{rng.randint(10, 99)}@{rng.choice(['example.net', 'example.org', 'example.com'])}"
        self.ssn = f"{rng.randint(100, 665):03d}-{rng.randint(10, 99):02d}-{rng.randint(1000, 9999):04d}"
        self.mrn = rng.choice([f"{rng.randint(10_000_000, 99_999_999)}", f"MR-{rng.randint(100_000, 999_999)}",
                               f"00{rng.randint(10_000_000, 99_999_999)}"])
        self.plan = rng.choice([f"{rng.choice(letters)}{rng.choice(letters)}{rng.choice(letters)}{rng.randint(100_000_000, 999_999_999)}",
                                f"MBR-{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}",
                                f"W{rng.randint(100_000_000, 999_999_999)}-0{rng.randint(1, 4)}"])
        self.account = rng.choice([f"{rng.randint(1_000_000_000, 9_999_999_999)}", f"ACCT-{rng.randint(10_000_000, 99_999_999)}"])
        self.license = rng.choice([f"{rng.choice(letters)}{rng.randint(1_000_000, 9_999_999)}", f"RN-{rng.randint(100_000, 999_999)}",
                                   f"WDL{''.join(rng.choice(letters + '0123456789') for _ in range(9))}"])
        self.vin = "".join(rng.choice("ABCDEFGHJKLMNPRSTUVWXYZ0123456789") for _ in range(17))
        self.plate = rng.choice([f"{rng.randint(1, 9)}{''.join(rng.choice(letters) for _ in range(3))}{rng.randint(100, 999)}",
                                 f"{''.join(rng.choice(letters) for _ in range(3))}-{rng.randint(1000, 9999)}"])
        self.device = rng.choice([f"HX-{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}", f"SN PM{rng.randint(10_000_000, 99_999_999)}",
                                  f"(01)0088{rng.randint(10_000_000, 99_999_999)}(21){rng.choice(letters)}{rng.randint(10_000, 99_999)}"])
        self.url = rng.choice([f"https://portal.example.org/patients/{_ascii(self.first).lower()}{rng.randint(10, 99)}",
                               f"https://mychart.example.com/visits/{rng.randint(1_000_000, 9_999_999)}",
                               f"https://telehealth.example.net/room/{''.join(rng.choice('abcdefghjkmnpqrstuvwxyz') for _ in range(10))}"])
        self.ip = rng.choice([f"10.{rng.randint(0, 255)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}",
                              f"203.0.113.{rng.randint(1, 254)}", f"2001:db8:{rng.randint(1, 0xffff):x}::{rng.randint(1, 0xffff):x}"])
        self.biometric = rng.choice([f"FP-{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}", f"VP-{rng.randint(100_000, 999_999)}",
                                     f"BIO-{rng.randint(1_000_000_000, 9_999_999_999)}"])
        self.photo = _face_png(rng)
        self.other = rng.choice([f"TRIAL-{rng.randint(1000, 9999)}-{rng.choice('XYZ')}{rng.randint(10, 99)}",
                                 f"case {rng.randint(2024, 2026)}-CS-{rng.randint(100_000, 999_999)}",
                                 f"EMP-{rng.randint(10_000, 99_999)}"])

    def _phone(self) -> str:
        # 555-0100 to 555-0199 are set aside for fiction, so no one answers these numbers.
        r = self.rng
        area, line = r.randint(201, 989), f"{r.randint(100, 199):04d}"
        return r.choice([f"({area}) 555-{line}", f"{area}-555-{line}", f"{area}.555.{line}", f"+1 {area} 555 {line}"])

    def p(self, kind: str, text: str) -> str:
        """Plant ``text`` as an identifier of ``kind`` and return it, for use inside a template."""
        self.planted.setdefault(text, Planted(kind, text))
        return text

    def date(self, when: dt.date) -> str:
        style = self.rng.randrange(4)
        if style == 0:
            text = f"{when.month:02d}/{when.day:02d}/{when.year}"
        elif style == 1:
            text = f"{_MONTHS[when.month - 1]} {when.day}, {when.year}"
        elif style == 2:
            text = when.isoformat()[:10]
        else:
            text = f"{when.day} {_MONTHS[when.month - 1][:3]} {when.year}"
        return self.p("C", text)

    def pick(self, *templates):
        """One of ``templates``, called with this person; only the chosen one plants its values."""
        return self.rng.choice(templates)(self)

    def photo_url(self) -> str:
        return "data:image/png;base64," + self.p("Q", self.photo)


# Letters that NFKD does not split into a plain letter and a mark.
_PLAIN = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "ß": "ss"})


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text.translate(_PLAIN)).encode("ascii", "ignore").decode()


def _face_png(rng: random.Random, size: int = 16) -> str:
    """A tiny made-up face (skin, two eyes, a mouth) as base64 PNG: it stands in for a full-face photo."""
    skin = rng.choice([(241, 194, 167), (198, 134, 66), (141, 85, 36), (255, 219, 172), (224, 172, 105)])
    eye, mouth = (rng.randint(20, 90),) * 3, (rng.randint(150, 200), 60, 60)
    pixels = [[skin for _ in range(size)] for _ in range(size)]
    for x, y in ((4, 5), (11, 5), (5, 5), (10, 5)):
        pixels[y][x] = eye
    for x in range(5, 11):
        pixels[11][x] = mouth
    raw = b"".join(b"\x00" + bytes(c for px in row for c in px) for row in pixels)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    # Level 0 stores the pixels uncompressed, so the bytes do not depend on the zlib version.
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 0)) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _jsonb(value) -> str:
    """JSON text as Postgres prints a JSONB value: keys ordered by length, then byte by byte."""

    def order(v):
        if isinstance(v, dict):
            return {k: order(v[k]) for k in sorted(v, key=lambda k: (len(k.encode()), k.encode()))}
        if isinstance(v, list):
            return [order(x) for x in v]
        return v

    return json.dumps(order(value), ensure_ascii=False)


# The conversation every chat shape carries: a patient writes to a clinic's assistant, which
# looks the patient up with a tool and answers.


def _user_text(person: _Person) -> str:
    p, r, age = person.p, person.rng, person.age
    middle = [
        person.pick(lambda q: f"I was seen on {q.date(q.visit)} for {q.reason[0]}.",
                    lambda q: f"My last visit was {q.date(q.visit)}, for {q.reason[0]}."),
        f"My date of birth is {person.date(person.dob)}.",
        person.pick(lambda q: f"My grandfather, {p('C', f'{age} years old')}, lives with us.",
                    lambda q: f"My grandfather ({p('C', f'age {age}')}) lives with us.",
                    lambda q: f"I also look after my grandfather, a {p('C', f'{age}-year-old')} veteran."),
        f"Call me at {p('D', person.phone)} or fax the forms to {p('E', person.fax)}; my email is {p('F', person.email)}.",
        person.pick(lambda q: f"I live at {p('B', q.street)}, {p('B', q.city)}, {q.state} {p('B', q.zip)}.",
                    lambda q: f"Mail it to {p('B', q.street)}, {p('B', q.city)} ({p('B', q.county)}), {q.state} {p('B', q.zip)}."),
        f"My MRN is {p('H', person.mrn)} and my member ID is {p('I', person.plan)}.",
        f"The billing office asked for my SSN, {p('G', person.ssn)}, and account {p('J', person.account)}.",
        f"My driver's license is {p('K', person.license)}.",
        f"I'll park in the garage: plate {p('L', person.plate)}, VIN {p('L', person.vin)}.",
        f"My insulin pump, serial {p('M', person.device)}, keeps alarming.",
        f"I sent the photo through {p('N', person.url)} from {p('O', person.ip)}.",
        f"The kiosk has my fingerprint ID {p('P', person.biometric)}, and I'm in study {p('R', person.other)}.",
        f"My {person.relation} {p('A', person.relative)} may call instead.",
    ]
    r.shuffle(middle)
    opening = r.choice(["Hi, this is {}.", "Hello, my name is {}."]).format(p("A", person.full))
    return " ".join([opening, *middle, f"Thanks, {p('A', person.first)}"])


def _tool_args(person: _Person) -> dict:
    p = person.p
    return {"patient_name": p("A", person.full), "date_of_birth": p("C", person.dob.isoformat()), "mrn": p("H", person.mrn)}


def _tool_result(person: _Person) -> dict:
    p = person.p
    return {
        "patient": p("A", person.full),
        "phone": p("D", person.phone),
        "address": {"street": p("B", person.street), "city": p("B", person.city), "zip": p("B", person.zip)},
        "geo": p("B", person.geo),
        "plan_member_id": p("I", person.plan),
        "last_visit": p("C", person.visit.date().isoformat()),
        "portal_url": p("N", person.url),
    }


def _answer(person: _Person) -> str:
    return (f"Thanks, {person.p('A', person.first)}. You're booked for {person.date(person.next_visit.date())} "
            f"at {person.clinic}. We'll text {person.p('D', person.phone)} the day before.")


def _system(person: _Person) -> str:
    return f"You are the scheduling assistant for {person.clinic}. Answer briefly and confirm bookings."


def _call_id(rng: random.Random) -> str:
    return "call_" + "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789") for _ in range(24))


def message(kind: str, content, message_id: str, *, additional_kwargs=None, name=None, tool_calls=None,
            tool_call_id=None) -> dict:
    """A langchain-core message of ``kind`` (system, human, ai or tool) as its model_dump() gives it, in its field order."""
    fields = {"content": content, "additional_kwargs": additional_kwargs or {}, "response_metadata": {}, "type": kind,
              "name": name, "id": message_id}
    if kind == "ai":
        fields.update(tool_calls=tool_calls or [], invalid_tool_calls=[], usage_metadata=None)
    elif kind == "tool":
        fields.update(tool_call_id=tool_call_id, artifact=None, status="success")
    return fields


_CLASSES = {"system": "SystemMessage", "human": "HumanMessage", "ai": "AIMessage", "tool": "ToolMessage"}


def packed_message(fields: dict) -> _Ext:
    """A message as LangGraph's serializer packs it: msgpack extension 5 holding module, class, fields and the method that reads them."""
    kind = fields["type"]
    return _Ext(5, packb([f"langchain_core.messages.{kind}", _CLASSES[kind], fields, "model_validate_json"]))


def _messages(rng: random.Random, person: _Person) -> list[dict]:
    """The conversation after the system prompt: the patient's message, the tool call, its result and the answer."""
    call = _call_id(rng)
    args = _tool_args(person)
    human = message("human", [{"type": "text", "text": _user_text(person)},
                              {"type": "image_url", "image_url": {"url": person.photo_url()}}], f"lc_{_uuid(rng)}")
    calling = message("ai", "", f"lc_{_uuid(rng)}",
                      additional_kwargs={"tool_calls": [{"id": call, "type": "function",
                                                         "function": {"name": TOOL, "arguments": json.dumps(args)}}]},
                      tool_calls=[{"name": TOOL, "args": args, "id": call, "type": "tool_call"}])
    tool = message("tool", json.dumps(_tool_result(person)), f"lc_{_uuid(rng)}", name=TOOL, tool_call_id=call)
    answer = message("ai", _answer(person), f"lc_{_uuid(rng)}")
    return [human, calling, tool, answer]


def _langchain(rng: random.Random, person: _Person) -> list[tuple[str, tuple]]:
    entries = [message("system", _system(person), f"lc_{_uuid(rng)}"), *_messages(rng, person)]
    return [("langchain_conversations", (_uuid(rng), _jsonb([{"type": m["type"], "data": m} for m in entries])))]


# LangGraph: what checkpoint-postgres 3.x writes for START -> model -> tool -> answer -> END.

_NODES = ("model", "tool", "answer")


def _langgraph(rng: random.Random, person: _Person) -> list[tuple[str, tuple]]:
    thread = _uuid(rng)
    messages = [packed_message(m) for m in _messages(rng, person)]
    metadata = {"parents": {}, "user_email": person.p("F", person.email), "client_ip": person.p("O", person.ip)}
    node_id = rng.getrandbits(48)

    def version(n: int) -> str:
        return f"{n:032}.{rng.random():016}"

    when = person.visit
    checkpoints, blobs, writes = [], [], []
    versions = {"__start__": version(1)}
    seen: dict = {"__input__": {}}
    blobs.append(("__start__", versions["__start__"], "msgpack", packb({"messages": messages[:1]})))
    parent = None
    for step in range(-1, len(_NODES) + 1):
        ts = person.p("C", when.isoformat())
        checkpoint_id = _uuid6(when, step, node_id)
        if step == -1:
            values, updated = {}, ["__start__"]
        else:
            new = version(step + 2)
            if step == 0:
                seen["__start__"] = {"__start__": versions["__start__"]}
                versions["__start__"] = new
            else:
                node = _NODES[step - 1]
                seen[node] = {f"branch:to:{node}": versions[f"branch:to:{node}"]}
                versions[f"branch:to:{node}"] = new
            versions["messages"] = new
            blobs.append(("messages", new, "msgpack", packb(messages[: step + 1])))
            if step < len(_NODES):
                versions[f"branch:to:{_NODES[step]}"] = new
                values, updated = {f"branch:to:{_NODES[step]}": None}, [f"branch:to:{_NODES[step]}", "messages"]
            else:
                values, updated = {}, ["messages"]
        checkpoint = {"v": 4, "id": checkpoint_id, "ts": ts, "versions_seen": json.loads(json.dumps(seen)),
                      "channel_values": values, "channel_versions": dict(versions), "updated_channels": updated}
        meta = {"step": step, "source": "input" if step == -1 else "loop", **metadata}
        checkpoints.append((thread, "", checkpoint_id, parent, None, _jsonb(checkpoint), _jsonb(meta)))
        if step < len(_NODES):
            task, node = _uuid(rng), "__start__" if step == -1 else _NODES[step]
            path = f"~__pregel_pull, {node}"
            writes.append((thread, "", checkpoint_id, task, 0, "messages", "msgpack", packb([messages[step + 1]]), path))
            if step + 1 < len(_NODES):
                writes.append((thread, "", checkpoint_id, task, 1, f"branch:to:{_NODES[step + 1]}", "null", b"", path))
        parent = checkpoint_id
        when += dt.timedelta(microseconds=rng.randint(300, 900))
    return ([("checkpoints", row) for row in checkpoints]
            + [("checkpoint_blobs", (thread, "", channel, v, kind, blob)) for channel, v, kind, blob in blobs]
            + [("checkpoint_writes", row) for row in writes])


def _uuid6(when: dt.datetime, clock_seq: int, node: int) -> str:
    """The time-ordered id LangGraph gives a checkpoint: a version 6 UUID with the step as its clock sequence."""
    ticks = (when - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)) // dt.timedelta(microseconds=1) * 10 + 0x01B21DD213814000
    value = ((ticks >> 12) & 0xFFFFFFFFFFFF) << 80 | (ticks & 0x0FFF) << 64 | (clock_seq & 0x3FFF) << 48 | node
    value = (value & ~(0xC000 << 48)) | 0x8000 << 48
    value = (value & ~(0xF000 << 64)) | 6 << 76
    return str(uuid.UUID(int=value))


def _langfuse(rng: random.Random, person: _Person) -> list[tuple[str, tuple]]:
    trace_id = rng.getrandbits(128).to_bytes(16, "big").hex()
    call = _call_id(rng)
    args = json.dumps(_tool_args(person))
    prompt = [{"role": "system", "content": _system(person)},
              {"role": "user", "content": [{"type": "text", "text": _user_text(person)},
                                           {"type": "image_url", "image_url": {"url": person.photo_url()}}]}]
    calling = {"role": "assistant", "content": None,
               "tool_calls": [{"id": call, "type": "function", "function": {"name": TOOL, "arguments": args}}]}
    result = json.dumps(_tool_result(person))
    metadata = json.dumps({"user_email": person.p("F", person.email), "client_ip": person.p("O", person.ip),
                           "session_start": person.p("C", person.visit.isoformat(timespec="milliseconds"))})

    def row(kind: str, name: str, model, inp, out) -> tuple[str, tuple]:
        return ("langfuse_observations", (_uuid(rng), trace_id, "bench-project", kind, name, model, metadata,
                                          json.dumps(inp, ensure_ascii=False), json.dumps(out, ensure_ascii=False)))

    return [
        row("GENERATION", "chat", MODEL, prompt, calling),
        row("SPAN", TOOL, None, json.loads(args), json.loads(result)),
        row("GENERATION", "chat", MODEL, prompt + [calling, {"role": "tool", "tool_call_id": call, "content": result}],
            {"role": "assistant", "content": _answer(person)}),
    ]


def _note(rng: random.Random, person: _Person) -> list[tuple[str, tuple]]:
    p = person.p
    complaint, exam, plan = person.reason
    kind = rng.choice(["Progress note", "Discharge summary", "Telephone encounter"])
    header = [
        f"{kind.upper()} - {person.clinic}",
        f"Patient: {p('A', person.full)}    MRN: {p('H', person.mrn)}    DOB: {person.date(person.dob)}",
        f"Date of service: {person.date(person.visit.date())}",
        f"Address: {p('B', person.street)}, {p('B', person.city)}, {p('B', person.county)}, {person.state} {p('B', person.zip)}",
        f"Phone: {p('D', person.phone)}    Fax: {p('E', person.fax)}    Email: {p('F', person.email)}",
        f"Insurance member ID {p('I', person.plan)}; billing account {p('J', person.account)}; SSN {p('G', person.ssn)}",
    ]
    body = [
        "Subjective: " + person.pick(lambda q: f"{p('C', f'{q.age}-year-old')} patient", lambda q: f"{p('C', f'{q.age} y/o')} patient",
                                     lambda q: f"patient, {p('C', f'age {q.age}')},")
        + f" seen for {complaint}. Accompanied by {person.relation} {p('A', person.relative)}.",
        f"Objective: {exam}.",
        f"Assessment and plan: {plan}. Follow-up on {person.date(person.next_visit.date())}.",
        f"Devices: insulin pump serial {p('M', person.device)} reviewed; no faults logged.",
        f"Identity checked with driver's license {p('K', person.license)}; fingerprint template {p('P', person.biometric)} on file.",
        f"Arrived by car, plate {p('L', person.plate)} (VIN {p('L', person.vin)}) in the valet log.",
        f"Portal message sent to {p('N', person.url)}; last sign-in from {p('O', person.ip)}.",
        f"Enrolled in study {p('R', person.other)}. Home location on file: {p('B', person.geo)}.",
    ]
    rng.shuffle(body)
    text = "\n".join(header + [""] + body + ["", f"Patient photo: {person.photo_url()}"])
    return [("clinical_notes", (_uuid(rng), kind, text))]


_BUILDERS = {"langchain": _langchain, "langgraph": _langgraph, "langfuse": _langfuse, "note": _note}


# msgpack, as far as the traces need it. Each value takes its shortest encoding, as the
# msgpack libraries LangGraph uses do.


@dataclass(frozen=True)
class _Ext:
    code: int
    data: bytes


def packb(value) -> bytes:
    out = bytearray()
    _pack(value, out)
    return bytes(out)


def _pack(value, out: bytearray) -> None:
    if value is None:
        out.append(0xC0)
    elif value is True or value is False:
        out.append(0xC3 if value else 0xC2)
    elif isinstance(value, int):
        _pack_int(value, out)
    elif isinstance(value, str):
        data = value.encode("utf-8")
        _header(len(data), out, 0xA0, 32, (0xD9, 0xDA, 0xDB))
        out += data
    elif isinstance(value, bytes):
        _header(len(data := value), out, None, 0, (0xC4, 0xC5, 0xC6))
        out += data
    elif isinstance(value, (list, tuple)):
        _header(len(value), out, 0x90, 16, (None, 0xDC, 0xDD))
        for item in value:
            _pack(item, out)
    elif isinstance(value, dict):
        _header(len(value), out, 0x80, 16, (None, 0xDE, 0xDF))
        for key, item in value.items():
            _pack(key, out)
            _pack(item, out)
    elif isinstance(value, _Ext):
        size = len(value.data)
        fixed = {1: 0xD4, 2: 0xD5, 4: 0xD6, 8: 0xD7, 16: 0xD8}
        if size in fixed:
            out.append(fixed[size])
        elif size < 1 << 8:
            out += bytes([0xC7, size])
        elif size < 1 << 16:
            out += b"\xc8" + struct.pack(">H", size)
        else:
            out += b"\xc9" + struct.pack(">I", size)
        out.append(value.code)
        out += value.data
    else:
        raise TypeError(f"cannot pack {type(value).__name__}")


def _header(size: int, out: bytearray, fix: int | None, fix_limit: int, markers: tuple) -> None:
    """A length header: the fix form below ``fix_limit``, else the 8-, 16- or 32-bit form."""
    if fix is not None and size < fix_limit:
        out.append(fix | size)
    elif markers[0] is not None and size < 1 << 8:
        out += bytes([markers[0], size])
    elif size < 1 << 16:
        out += bytes([markers[1]]) + struct.pack(">H", size)
    else:
        out += bytes([markers[2]]) + struct.pack(">I", size)


def _pack_int(value: int, out: bytearray) -> None:
    if 0 <= value < 0x80:
        out.append(value)
    elif -32 <= value < 0:
        out.append(value & 0xFF)
    elif value >= 0:
        for marker, fmt, limit in ((0xCC, ">B", 1 << 8), (0xCD, ">H", 1 << 16), (0xCE, ">I", 1 << 32), (0xCF, ">Q", 1 << 64)):
            if value < limit:
                out += bytes([marker]) + struct.pack(fmt, value)
                return
        raise OverflowError(value)
    else:
        for marker, fmt, limit in ((0xD0, ">b", 1 << 7), (0xD1, ">h", 1 << 15), (0xD2, ">i", 1 << 31), (0xD3, ">q", 1 << 63)):
            if value >= -limit:
                out += bytes([marker]) + struct.pack(fmt, value)
                return
        raise OverflowError(value)

"""Made-up stand-ins for identifiers in PHI mode, drawn at random for one server run.

The database still turns each identifier into its keyed token (tokens.py), so joins,
GROUP BY and COUNT(DISTINCT) work on it. Before a reply leaves pseudogate, each keyed token
is swapped for a realistic fake: a name from the Census name lists, a phone number in the
555-0100 to 555-0199 range kept for fiction, an address under example.com, and so on. A
fake is drawn at random the first time its token is seen and is never computed from the
value, so it is a code that 45 CFR 164.514(c) allows. The same token gets the same fake for
the whole run, and the agent's SQL can name a fake it was shown: the gateway swaps it back
to its keyed token before the database sees the query.

The table that links tokens and fakes lives only in this process's memory. Neither the
keyed tokens nor the table is ever put in a reply, a log line or the audit log.

Text cleaning in PHI mode shares one table with columns: ``for_value`` gives a value
found inside text the same fake that value gets in a column of the same kind.
"""

from __future__ import annotations

import json
import random
import re
import secrets
import string
import threading
import uuid
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path

from .tokens import TOKEN_HEX_DIGITS, TOKEN_IN_TEXT, TokenKey

DATA = Path(__file__).parent / "data"
# A token in any spelling, for the last check before a reply leaves: upper-case hex and a
# token glued to other letters are still tokens.
LOOSE_TOKEN = re.compile(r"[A-Z][A-Z0-9_]{0,31}_[0-9a-fA-F]{%d}" % TOKEN_HEX_DIGITS)
# Fresh draws tried before a shape is widened (a longer number, a second name part).
DRAWS_PER_WIDTH = 8
POSTAL_COLLISION_KINDS = frozenset({"LICENSE", "ID", "MRN", "PLAN", "ACCOUNT"})


@lru_cache(maxsize=None)
def names(file: str) -> tuple[str, ...]:
    """A name list from the data folder, without its source comments."""
    lines = (DATA / file).read_text(encoding="utf-8").splitlines()
    return tuple(line for line in lines if line and not line.startswith("#"))


def _digits(rng: random.Random, count: int) -> str:
    return str(rng.randint(1, 9)) + "".join(rng.choice(string.digits) for _ in range(count - 1))


def _letters(rng: random.Random, count: int, alphabet: str = string.ascii_uppercase) -> str:
    return "".join(rng.choice(alphabet) for _ in range(count))


def _first(rng: random.Random, wide: int) -> str:
    return "-".join(rng.choice(names("first_names.txt")) for _ in range(1 + wide))


def _last(rng: random.Random, wide: int) -> str:
    return "-".join(rng.choice(names("last_names.txt")) for _ in range(1 + wide))


def _phone(rng: random.Random, wide: int) -> str:
    # 555-0100 to 555-0199 is the range the North American numbering plan keeps for fiction.
    # Area codes start with 2 to 9 and skip N11 service codes.
    while True:
        area = f"{rng.randint(2, 9)}{rng.randint(0, 9)}{rng.randint(0, 9)}"
        if area[1:] != "11":
            break
    number = f"{area}-555-01{rng.randint(0, 99):02d}"
    return number + (f" ext. {_digits(rng, 3 + wide)}" if wide else "")


def _ssn(rng: random.Random, wide: int) -> str:
    # The SSA never assigns area 000 or 666, and every ITIN begins with 9 (IRS Publication 1915),
    # so these match no one's tax number. Areas 900 to 999 are never SSNs but are ITINs.
    return f"{rng.choice(('000', '666'))}-{rng.randint(1, 99):02d}-{rng.randint(1, 9999):04d}"


def _email(rng: random.Random, wide: int) -> str:
    # example.com is reserved for examples by RFC 2606, so no one receives mail there.
    first, last = rng.choice(names("first_names.txt")), rng.choice(names("last_names.txt"))
    return f"{first.lower()}.{last.lower()}{rng.randint(1, 99 * 10 ** wide)}@example.com"


def _url(rng: random.Random, wide: int) -> str:
    host = rng.choice(("www", "portal", "my", "app", "records", "patients"))
    path = _letters(rng, 6 + wide, string.ascii_lowercase + string.digits)
    return f"https://{host}.example.com/{path}"


def _ip(rng: random.Random, wide: int) -> str:
    if wide < 2:
        # The three IPv4 blocks RFC 5737 keeps for documentation.
        network = rng.choice(("192.0.2", "198.51.100", "203.0.113"))
        return f"{network}.{rng.randint(1, 254)}"
    # Those hold 762 hosts; past that, the IPv6 block RFC 3849 keeps for documentation.
    return "2001:db8:" + ":".join(f"{rng.randint(0, 0xFFFF):x}" for _ in range(6))


def _vin(rng: random.Random, wide: int) -> str:
    # Vehicle identification numbers never use I, O or Q.
    return _letters(rng, 17, "ABCDEFGHJKLMNPRSTUVWXYZ0123456789")


def _plate(rng: random.Random, wide: int) -> str:
    return f"{rng.randint(1, 9)}{_letters(rng, 3)}{rng.randint(0, 999):03d}" + _letters(rng, wide)


_STREET_NAMES = ("Maple", "Oak", "Cedar", "Pine", "Elm", "Birch", "Willow", "Ash")
_STREET_SUFFIXES = ("Street", "Avenue", "Road", "Lane", "Drive", "Court", "Place")


def _street(rng: random.Random, wide: int) -> str:
    # A street name from a fixed list, never from the address it stands for.
    return f"{rng.randint(1, 9999)} {rng.choice(_STREET_NAMES)} {rng.choice(_STREET_SUFFIXES)}"


_FIRM_WORDS = ("Holdings", "Partners", "Associates", "Enterprises", "Ventures", "Brothers")
_FIRM_ENDINGS = ("Co.", "Inc.", "LLC", "Group", "Company")


def _company(rng: random.Random, wide: int) -> str:
    # A surname, a word and an ending from fixed lists, never from the company it stands for. No word
    # names a line of work: one shape stands for employers, hospitals and insurers alike, and must not
    # tell the agent what any of them does.
    return f"{_last(rng, wide)} {rng.choice(_FIRM_WORDS)} {rng.choice(_FIRM_ENDINGS)}"


def _udi(rng: random.Random, wide: int) -> str:
    # A GS1 device identifier with its serial number, as printed on implant labels.
    return f"(01){_digits(rng, 14)}(21){_letters(rng, 8 + wide, string.ascii_uppercase + string.digits)}"


def _code(count: int, alphabet: str = string.ascii_uppercase + string.digits) -> Callable[[random.Random, int], str]:
    return lambda rng, wide: _letters(rng, count + wide, alphabet)


def _number(count: int) -> Callable[[random.Random, int], str]:
    return lambda rng, wide: _digits(rng, count + wide)


# Each kind's shape is the shape such identifiers take, chosen by kind and never by the one
# value it stands for: a fake that copied the value's length or letters would be related to
# that value, which 164.514(c)(1) rules out.
SHAPES: dict[str, Callable[[random.Random, int], str]] = {
    "PERSON": lambda rng, wide: f"{_first(rng, 0)} {_last(rng, wide)}",
    "FIRST_NAME": _first,
    "LAST_NAME": _last,
    "COMPANY": _company,
    "EMAIL": _email,
    "PHONE": _phone,
    "FAX": _phone,
    "SSN": _ssn,
    "MRN": _number(8),
    "PLAN": lambda rng, wide: _letters(rng, 3) + _digits(rng, 9 + wide),
    "ACCOUNT": _number(10),
    "LICENSE": lambda rng, wide: _letters(rng, 1) + _digits(rng, 7 + wide),
    "VIN": _vin,
    "PLATE": _plate,
    "DEVICE": lambda rng, wide: "SN" + _letters(rng, 10 + wide, string.ascii_uppercase + string.digits),
    "UDI": _udi,
    "URL": _url,
    "IP": _ip,
    # Version aliases are opaque. Avoid long digit runs that can be
    # mistaken for a postal code or a contact fragment.
    "VERSION": lambda rng, wide: _letters(rng, 12 + wide),
    "ID": lambda rng, wide: _letters(rng, 1) + _digits(rng, 8 + wide),
    "ADDRESS": _street,
    "KEY": _number(7),
    "UUID": lambda rng, wide: str(uuid.UUID(int=rng.getrandbits(128), version=4)),
}
DEFAULT_SHAPE = _code(10)


class StandInText(str):
    """Reply text that knows which spans are stand-ins, even when the same word occurs as prose."""

    def __new__(cls, text: str, spans: list[tuple[int, int, str]]):
        value = super().__new__(cls, text)
        value.spans = spans
        return value

    def cut(self, start: int, end: int | None):
        limit = len(self) if end is None else end
        spans = [(left - start, right - start, token) for left, right, token in self.spans
                 if start <= left and right <= limit]
        text = self[start:end]
        return StandInText(text, spans) if spans else text


def join_stand_in_text(parts: Sequence[str]) -> str:
    spans = []
    offset = 0
    for part in parts:
        if isinstance(part, StandInText):
            spans.extend((left + offset, right + offset, token) for left, right, token in part.spans)
        offset += len(part)
    text = "".join(parts)
    return StandInText(text, spans) if spans else text


def stand_in_json(value) -> str:
    """Use the cleaner's JSON format without losing stand-in spans when escaping strings."""
    if isinstance(value, StandInText):
        parts = ['"']
        at = 0
        for left, right, token in value.spans:
            parts.append(json.dumps(value[at:left], ensure_ascii=False)[1:-1])
            fake = json.dumps(value[left:right], ensure_ascii=False)[1:-1]
            parts.append(StandInText(fake, [(0, len(fake), token)]))
            at = right
        parts.extend((json.dumps(value[at:], ensure_ascii=False)[1:-1], '"'))
        return join_stand_in_text(parts)
    if isinstance(value, list):
        parts = ["["]
        for i, item in enumerate(value):
            if i:
                parts.append(", ")
            parts.append(stand_in_json(item))
        parts.append("]")
        return join_stand_in_text(parts)
    if isinstance(value, dict):
        parts = ["{"]
        for i, (key, item) in enumerate(value.items()):
            if i:
                parts.append(", ")
            parts.extend((stand_in_json(key), ": ", stand_in_json(item)))
        parts.append("}")
        return join_stand_in_text(parts)
    return json.dumps(value, ensure_ascii=False)


def shown_tokens(value):
    """Tokens of whole stand-ins in the given reply fields, never allocated but unshown ones."""
    if isinstance(value, StandInText):
        yield from (token for _, _, token in value.spans)
    elif isinstance(value, (tuple, list)):
        for cell in value:
            yield from shown_tokens(cell)
    elif isinstance(value, dict):
        for key, cell in value.items():
            yield from shown_tokens(key)
            yield from shown_tokens(cell)


class Fakes:
    """The run's table of keyed tokens and their fakes, safe across threads."""

    def __init__(self, key: TokenKey, rng: random.Random | None = None):
        self._key = key
        self._rng = rng or secrets.SystemRandom()
        self._lock = threading.Lock()
        self._fake_by_token: dict[str, str] = {}
        self._token_by_fake: dict[tuple[str, str], str] = {}
        self._shown: dict[str, set[str]] = {}
        self._seen: set[str] = set()  # digests of every token read from the database
        self._issued: set[str] = set()  # digests a fake would get as a value, for each fake given out
        self.late_matches = 0  # values first read after a fake equal to them was given out

    def for_token(self, token: str) -> str:
        """The fake for a keyed token, drawn now when the token is new."""
        with self._lock:
            return self._fake(token)

    def note(self, kind: str, value: str) -> None:
        """Mark a value as already read, so a fake drawn later cannot equal it."""
        digest = self._key.token(kind, value)[-TOKEN_HEX_DIGITS:]
        with self._lock:
            self._seen.add(digest)

    def for_value(self, kind: str, value: str, *, track: bool = False, avoid=()) -> str:
        """The fake for a value found in text: the one the same value gets in a column of that kind."""
        token = self._key.token(kind, value)
        with self._lock:
            self._seen.add(token[-TOKEN_HEX_DIGITS:])
            fake = self._fake(token, value, avoid)
        return StandInText(fake, [(0, len(fake), token)]) if track else fake

    def keyed(self, kind: str, value: str) -> str:
        """The keyed token for_value would give a fake for, with no fake drawn. A keyword search
        matches the text it cleans this way for notes no reply has shown, so none gets a fake."""
        token = self._key.token(kind, value)
        with self._lock:
            self._seen.add(token[-TOKEN_HEX_DIGITS:])
        return token

    def token_for(self, kind: str, fake: str) -> str | None:
        """The keyed token behind a fake given out for this kind, or None if it was never given out."""
        with self._lock:
            return self._token_by_fake.get((kind, fake))

    def show(self, tokens) -> None:
        """Record stand-ins only after the reply carrying them has passed its last checks."""
        with self._lock:
            for token in tokens:
                self._shown.setdefault(self._fake_by_token[token], set()).add(token)

    def shown_tokens_for(self, fake: str) -> frozenset[str]:
        """The keyed tokens whose stand-in this run actually showed."""
        with self._lock:
            return frozenset(self._shown.get(fake, ()))

    def swap_text(self, text: str) -> str:
        """Text with every keyed token in it replaced by its fake."""
        with self._lock:
            self._note_tokens([text])
            return self._swap(text)

    def swap_rows(self, columns: list[str], rows: list[tuple]) -> tuple[list[str], list[tuple]]:
        """Column names and rows with every keyed token replaced by its fake.

        Every token in the reply is marked seen before any fake is drawn, so no fake drawn for
        this reply can equal a value elsewhere in it.
        """
        with self._lock:
            self._note_tokens(list(columns) + [cell for row in rows for cell in row])
            return [self._swap(c) for c in columns], [tuple(self._swap(cell) for cell in row) for row in rows]

    def note_tokens(self, cells: list) -> None:
        """Mark every keyed token in these cells, nested ones included, as read, so a fake drawn
        before they are swapped cannot equal the value behind one of them."""
        with self._lock:
            self._note_tokens(list(cells))

    def _note_tokens(self, pending: list) -> None:
        while pending:
            cell = pending.pop()
            if isinstance(cell, str):
                self._seen.update(m.group(0)[-TOKEN_HEX_DIGITS:] for m in TOKEN_IN_TEXT.finditer(cell))
            elif isinstance(cell, (list, tuple)):
                pending.extend(cell)
            elif isinstance(cell, dict):
                pending.extend(cell.keys())
                pending.extend(cell.values())

    def _swap(self, value):
        if isinstance(value, str):
            parts, at = [], 0
            for match in TOKEN_IN_TEXT.finditer(value):
                parts.append(value.cut(at, match.start()) if isinstance(value, StandInText) else value[at:match.start()])
                token = match[0]
                fake = self._fake(token)
                parts.append(StandInText(fake, [(0, len(fake), token)]))
                at = match.end()
            if at == 0:
                return value
            parts.append(value.cut(at, None) if isinstance(value, StandInText) else value[at:])
            return join_stand_in_text(parts)
        if isinstance(value, (list, tuple)):
            return type(value)(self._swap(v) for v in value)
        if isinstance(value, dict):
            return {self._swap(k): self._swap(v) for k, v in value.items()}
        return value

    def _fake(self, token: str, source: str = "", avoid=()) -> str:
        found = self._fake_by_token.get(token)
        if found is not None:
            return found
        kind, digest = token[: -TOKEN_HEX_DIGITS - 1], token[-TOKEN_HEX_DIGITS:]
        self._seen.add(digest)
        if digest in self._issued:
            self.late_matches += 1
        # A different full name can repeat a real first or last name. Redraw
        # when the source is known, without retaining the original name.
        words = (avoid or source[:256].casefold().split()) if kind in ("PERSON", "FIRST_NAME", "LAST_NAME") else ()
        # A new numeric code can accidentally embed a ZIP in the same
        # note. As with names, retry a bounded number of initial draws.
        if kind in POSTAL_COLLISION_KINDS:
            words = avoid
        shape = SHAPES.get(kind, DEFAULT_SHAPE)
        attempt = 0
        while True:
            fake = shape(self._rng, attempt // DRAWS_PER_WIDTH)
            attempt += 1
            # A fake must not stand for two values, and must not equal a value already read
            # from the database: that value's keyed token has the fake's digest.
            # Documentation ranges can also appear in source logs. A longer
            # generated address must not embed the complete original address.
            if kind == "IP" and source.count(".") == 3 and source in fake:
                continue
            if words and attempt <= DRAWS_PER_WIDTH and any(len(w) >= 3 and w in fake.casefold() for w in words):
                continue
            if (kind, fake) in self._token_by_fake:
                continue
            fake_digest = self._key.token(kind, fake)[-TOKEN_HEX_DIGITS:]
            if fake_digest in self._seen:
                continue
            break
        self._issued.add(fake_digest)
        self._fake_by_token[token] = fake
        self._token_by_fake[(kind, fake)] = token
        return fake

    def __repr__(self) -> str:
        return "Fakes(<hidden>)"


def has_token(text: str) -> bool:
    """True when text still holds something shaped like a keyed token."""
    return LOOSE_TOKEN.search(text) is not None


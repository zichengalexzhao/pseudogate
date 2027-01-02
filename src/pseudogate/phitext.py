"""Clean text, JSON and checkpoint blobs in PHI mode, in this process, before a reply leaves.

The finder is OpenMed's clinical token classifier, pinned and run on the CPU,
plus Presidio's pattern recognizers. Our rules sit on top: a catch-all code
rule, the name a line or table row labeled as a name field holds, dates kept as their year, a
year 90 or more years back shown as one group, ages over 89 shown as "90 or older", and a text
that is a short code alone (one letter, two letters in one case, or three letters in one case
that are not a Census name) kept as it is. Each find is swapped for a fake from the run's shared table
(fakes.py). Without the phi extra the columns stay withheld and the startup line names what to
install.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import decimal
import json
import re
import struct
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from .contact_log import email_kinds, phi_contact_labels, preserve_labels
from . import trace_labels
from .backends import Result
from .detect import name_words
from .fakes import POSTAL_COLLISION_KINDS, SHAPES, Fakes, join_stand_in_text, names, stand_in_json
from .freetext import MAX_CELL_CHARS, WALK_ON, WEB_LINK, WITHHELD, outside_tokens, walk
from .notice_fields import notification
from .phi import (
    AGE,
    BIRTH_YEAR,
    CLEAN,
    FAKE,
    NAME_KINDS,
    OLDEST_AGE,
    PLACE,
    REMOVED,
    YEAR,
    ZIP3,
    birth_cutoff,
    identifier_kind,
    json_key_change,
    large_zip_areas,
)
from .search import MASK
from .tokens import TOKEN_PATTERN

MODEL = "OpenMed/OpenMed-PII-SuperClinical-Small-44M-v1"
REVISION = "a2360d3f42526fc660ac3b2b2301e1c2d94eba61"
# The classifier's context is 512 tokens. A window of 2,000 characters stays inside it, and
# the next window starts 500 characters back so an identifier a cut splits is whole in one of them.
WINDOW_CHARS = 2_000
WINDOW_STEP = 1_500
MODEL_BATCH = 16
# LangGraph packs a message as msgpack extension type 5: module, class, fields, reader.
# The fields are the message. The class is never imported.
LANGCHAIN_EXT = 5

# OpenMed label -> stand-in kind, or a rule kind. Labels that are not identifiers are left out.
_LABEL_KIND = {
    "first_name": "FIRST_NAME",
    "last_name": "LAST_NAME",
    "company_name": "COMPANY",  # an employer's name; the model cannot tell an employer from another company
    "email": "EMAIL",
    "phone_number": "PHONE",
    "fax_number": "FAX",
    "ssn": "SSN",
    "medical_record_number": "MRN",
    "health_plan_beneficiary_number": "PLAN",
    "account_number": "ACCOUNT",
    "credit_debit_card": "ACCOUNT",
    "certificate_license_number": "LICENSE",
    "license_plate": "PLATE",
    "vehicle_identifier": "VIN",
    "device_identifier": "DEVICE",
    "mac_address": "DEVICE",
    "url": "URL",
    "ipv4": "IP",
    "ipv6": "IP",
    "street_address": "ADDRESS",
    "city": "REMOVE",
    "county": "REMOVE",
    "coordinate": "REMOVE",
    "postcode": "ZIP",
    "date": "DATE",
    "date_of_birth": "DATE",
    "date_time": "DATE",
    "age": "AGE",
    "biometric_identifier": "ID",
    "national_id": "ID",
    "tax_id": "ID",
    "employee_id": "ID",
    "customer_id": "ID",
    "unique_id": "ID",
    "user_name": "ID",
    "bank_routing_number": "ACCOUNT",
    "swift_bic": "ACCOUNT",
    "pin": "SECRET",
    "password": "SECRET",
    "api_key": "SECRET",
    "http_cookie": "SECRET",
    "cvv": "SECRET",
}
# Presidio pattern entity -> stand-in kind. Others are ignored so a foreign-id pattern cannot
# replace a clinical word.
_PATTERN_KIND = {
    "EMAIL_ADDRESS": "EMAIL",
    "PHONE_NUMBER": "PHONE",
    "IP_ADDRESS": "IP",
    "URL": "URL",
    "CREDIT_CARD": "ACCOUNT",
    "US_SSN": "SSN",
    "MEDICAL_LICENSE": "LICENSE",
    "US_DRIVER_LICENSE": "LICENSE",
    "MAC_ADDRESS": "DEVICE",
    "US_BANK_NUMBER": "ACCOUNT",
    "DATE_TIME": "DATE",
    "US_PASSPORT": "ID",
    "US_ITIN": "ID",
    "IBAN_CODE": "ACCOUNT",
    "US_MBI": "PLAN",
    "CRYPTO": "SECRET",
}
# A record number may start with an apparent date. Removal, URL or MRN protection
# wins, a code span loses to a specific kind the model or a pattern named, and an age, then a year alone, rank last: an age of 89 or under is kept as it is and would
# keep the rest with it.
_PRIORITY = {"REMOVE": 0, "URL": 1, "MRN": 2, "DATE": 3, "ZIP": 4, "ID": 8, "AGE": 9, "YEAR": 10}
_RULE_KINDS = frozenset({"DATE", "AGE", "ZIP", "REMOVE", "YEAR"})
# A year the finder already marked keeps that mark. This span only groups a year the finder left,
# so a recent year the finder replaced is not put back as a year.
# A number inside a decimal, or before a multi-letter time or dose unit, is not a year: "1920 mL".
_YEAR_ALONE = re.compile(
    r"(?<![\d.])\b(?:19|20)\d\d\b(?!\.\d)(?!\s?(?i:hrs?|hours?|mg|mcg|ml|units?|kcal|mmhg|bpm|min|mins|sec|secs)\b)"
)
_SPACE_BETWEEN = re.compile(r"[ \t]{1,3}")

_WORD = re.compile(r"[A-Za-z0-9#_-]+")
# The code rule skips a year, which year_spans groups when it is 90 or more years back, and a dose,
# a time unit or an ordinal.
_YEAR_WORD = re.compile(r"(19|20)\d\d")
_UNIT = re.compile(
    r"(?i)^\d+(mg|mcg|ml|l|g|kg|lb|lbs|cm|mm|mmhg|bpm|iu|units?|hrs?|min|mins|sec|y|yr|yrs|yo|st|nd|rd|th|k|m|am|pm)$"
)
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
# The model can split a record number into multiple dates. Cover the entire
# identifier even with no model hits. ISO timestamps have a clock before
# any timezone offset, and a plain YYYY-MM-DD needs an explicit record cue.
_RECORD_NUMBER = re.compile(
    r"(?i)\b(?:mrn|medical[ \t]+record[ \t]+(?:number|no\.?))[ \t]*(?:[:=#]|is\b)?[ \t]*"
    r"(?P<number>(?:19|20)\d{2}(?:-\d+)*)\b"
)
_EXTENDED_NUMBER = re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}(?:-\d+)+\b")
_DATES = (
    re.compile(r"\b(?:19|20)\d\d-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"),
    re.compile(rf"\b{_MONTH}\.?\s+\d{{1,2}},?\s+(?:19|20)\d\d\b"),
    re.compile(rf"\b\d{{1,2}}\s+{_MONTH}\.?\s+(?:19|20)\d\d\b"),
    re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-](?:19|20)\d\d\b"),
    re.compile(r"\b\d{1,2}\.\d{1,2}\.(?:19|20)\d\d\b"),
    re.compile(r"\b(?:19|20)\d\d\.\d{1,2}\.\d{1,2}\b"),
)
# "94 years old", "94-year-old", "94 y/o", "age 94", "aged: 94". The whole phrase is the span, so an
# age over 89 becomes "90 or older" and the words around it do not repeat the age.
_AGE = re.compile(
    r"(?i)\b(?:age[d]?\s*[:=]?\s*)?(\d{2,3})\s*[- ]?\s*(?:years?\s*[- ]?\s*old|yrs?\s*old|y/?o)\b"
    r"|\bage[d]?\s*[:=]?\s*(\d{2,3})\b"
)
_YEAR = re.compile(r"(?:19|20)\d\d")
# A line written as a field, such as "Patient Name: Ada Price" or "- **Last Name:** Price", and a
# table row of two cells, such as "| **Last Name** | Price |". The label is read as a column's name.
_LABEL = r"(?:\*\*|__)?(?P<label>[^\W\d_]+(?:['’]s)?(?:[ \t]+[^\W\d_]+(?:['’]s)?){0,4})(?:\*\*|__)?"
_FIELD_LINE = re.compile(rf"^[ \t]*(?:[-*+][ \t]+)?{_LABEL}[ \t]*:(?P<value>[^\n]*)", re.M)
_FIELD_ROW = re.compile(rf"^[ \t]*\|[ \t]*{_LABEL}[ \t]*\|(?P<value>[^|\n]*)\|[ \t\r]*$", re.M)
# The row under a table's header row, such as |---|:---:|. A row above it is a header, not a field.
_TABLE_RULE = re.compile(r"[ \t]*\|?(?:[ \t]*:?-+:?[ \t]*\|)+(?:[ \t]*:?-+:?)?[ \t\r]*")
# A name: words of letters joined by the spaces, apostrophes, hyphens, periods, commas and
# ampersands names and company names hold. A digit, bracket or underscore marks a date, a code or a
# placeholder such as [Provider Name] or first_name, which the other rules and the model read.
_NAME_VALUE = re.compile(r"[^\W\d_]+(?:[ '’.,&-]+[^\W\d_]+){0,5}\.?")
_TITLE = re.compile(r"(?:Dr|Mr|Mrs|Ms|Mx|Miss|Prof)\b\.?[ \t]*")
_NUMBER_TEXT = re.compile(r"\s*\d+(?:\.\d+)?\s*")
_MEDIA = re.compile(
    r"data:(?:image|audio)/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\r\n]+",
    re.IGNORECASE,
)
_B64_WORD = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{80,}={0,2}(?![A-Za-z0-9+/])")
_IMAGE = (b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
_AUDIO = (b"ID3", b"OggS", b"fLaC")


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    kind: str


def available() -> bool:
    """True when the phi extra's packages import."""
    try:
        import presidio_analyzer  # noqa: F401
        import torch  # noqa: F401
        import transformers  # noqa: F401
    except ImportError:
        return False
    return True


def code_spans(text: str) -> list[Span]:
    """A word with 5 or more digits, or 3 or more digits and a letter, except a year or a unit."""
    found = []
    for match in _WORD.finditer(text):
        word = match.group()
        digits = sum(c.isdigit() for c in word)
        letters = sum(c.isalpha() for c in word)
        if _YEAR_WORD.fullmatch(word) or _UNIT.match(word):
            continue
        if digits >= 5 or (digits >= 3 and letters >= 1):
            found.append(Span(match.start(), match.end(), "ID"))
    return found


# Permit a time in the next table cell without consuming the delimiter.
_TIME_AFTER_DATE = re.compile(
    r"(?i)(?:[ \t]*[|,T][ \t]*|[ \t]+)(?P<clock>(?:[01]?\d|2[0-3]):[0-5]\d"
    r"(?::[0-5]\d(?:\.\d+)?)?(?:[ \t]*[AP]M|Z|[+-]\d\d:?\d\d)?)(?!\w)"
)


def date_spans(text: str) -> list[Span]:
    """Dates the year rule keeps as their year. A year alone is a year span, not a date span."""
    spans = []
    for pattern in _DATES:
        for match in pattern.finditer(text):
            spans.append(Span(*match.span(), "DATE"))
            clock = _TIME_AFTER_DATE.match(text, match.end())
            if clock:
                spans.append(Span(*clock.span("clock"), "REMOVE"))
    return spans


def year_spans(text: str) -> list[Span]:
    """Years standing alone. The replacement groups one that is 90 or more years back."""
    return [Span(m.start(), m.end(), "YEAR") for m in _YEAR_ALONE.finditer(text)]


def age_spans(text: str) -> list[Span]:
    """Age phrases. The replacement keeps an age of 89 or under and groups the rest."""
    return [Span(m.start(), m.end(), "AGE") for m in _AGE.finditer(text)]


# A clinical organization can end in a generic noun that the model
# omits. Keep the suffix in the same alias, without absorbing an adjacent
# document title such as "Health Insurance Plan" or "Healthcare Provider".
_COMPANY_END = re.compile(
    r"[ \t]+(?:Health(?![ \t]+(?:Insurance|History|Record|Plan|Care)\b)|Medical Group)\b"
    r"(?=$|[.,:;*|\r\n]|[ \t]+(?:Provider|Report|Agreement|Clinic)\b)"
)


def company_spans(text: str, found: list[Span]) -> list[Span]:
    spans = []
    for span in found:
        if span.kind == "COMPANY" and (suffix := _COMPANY_END.match(text, span.end)):
            spans.append(Span(span.start, suffix.end(), "COMPANY"))
    return spans


def field_spans(text: str, finder: list[Span] = ()) -> list[Span]:
    """The name a field holds, on a line or a two-cell table row whose label names a person's or
    an employer's name as a column's name would, such as "Patient Name: Ada Price". The span takes
    that column's kind.

    The model can miss a name it reads as an ordinary word, such as the surname Fields, and its
    labels change with the text around a name. A field's label says what its value is, as a JSON
    key or a column name does. A title before the name, such as Dr., stays, so the name takes the
    stand-in a name column gives it. So does a period after it where one of the ``finder``'s spans
    ends right before it, as at the end of a sentence; otherwise the period stays in the span,
    since it can end a name such as Harrow Lane Co.
    """
    ends = {span.end for span in finder}
    found = []
    for pattern in (_FIELD_LINE, _FIELD_ROW):
        for match in pattern.finditer(text):
            kind = identifier_kind(match["label"])
            if kind not in NAME_KINDS:
                continue
            if pattern is _FIELD_ROW and _TABLE_RULE.fullmatch(_next_line(text, match.end())):
                continue
            start, end = match.span("value")
            while start < end and text[start] in " \t*_":
                start += 1
            while end > start and text[end - 1] in " \t\r*_":
                end -= 1
            # A missing name must not become a plausible contact. Match the entire
            # field before stripping a title. Never discard an independent finder span.
            if text[start:end].lower() in {"not listed", "not provided", "not available", "not recorded"}:
                continue
            title = _TITLE.match(text, start, end)
            if title:
                start = title.end()
            if text[end - 1 : end] == "." and end - 1 in ends:
                end -= 1
            if start < end and _NAME_VALUE.fullmatch(text, start, end):
                found.append(Span(start, end, kind))
    return found


def _next_line(text: str, end: int) -> str:
    """The line after the one that ends at ``end``, or "" when it is the last."""
    if not text.startswith("\n", end):
        return ""
    stop = text.find("\n", end + 1)
    return text[end + 1 : stop if stop >= 0 else len(text)]


def year_of(value) -> str:
    """The 4-digit year in a date, or "" when it has none."""
    match = _YEAR.search(str(value))
    return match.group() if match else ""


def birth_year_text(value, cutoff: int) -> str:
    year = year_of(value)
    if not year:
        return ""
    if int(year) <= cutoff:
        return f"{cutoff} or earlier"
    return year


def age_value(value):
    """An age over 89 becomes '90 or older'; a younger age is left as it is."""
    match = re.search(r"\d{2,3}", str(value))
    if match and int(match.group()) > OLDEST_AGE:
        return f"{OLDEST_AGE + 1} or older"
    return value


def zip3_text(value) -> str:
    digits = "".join(c for c in str(value) if c.isdigit())
    if len(digits) < 3:
        return "000"
    prefix = digits[:3]
    return prefix if prefix in _large_areas() else "000"


def _large_areas() -> frozenset[str]:
    return frozenset(large_zip_areas())


def _priority(kind: str) -> int:
    return _PRIORITY.get(kind, 5)


def _merge(spans: list[Span]) -> list[Span]:
    """Overlapping spans joined into one, so no part of either is left raw. The joined span
    takes the kind that ranks first in _PRIORITY."""
    spans = sorted(spans, key=lambda s: (s.start, _priority(s.kind), -s.end))
    kept: list[Span] = []
    for span in spans:
        if kept and span.start < kept[-1].end:
            previous = kept[-1]
            kind = span.kind if _priority(span.kind) < _priority(previous.kind) else previous.kind
            kept[-1] = Span(previous.start, max(previous.end, span.end), kind)
            continue
        kept.append(span)
    return kept


def _join_names(text: str, spans: list[Span]) -> list[Span]:
    """A first name and a last name next to each other become one PERSON span, so a full name in
    text takes the fake that the same name gets in a name column."""
    out: list[Span] = []
    run: list[Span] = []

    def flush():
        kinds = {s.kind for s in run}
        if len(run) > 1 and kinds == {"FIRST_NAME", "LAST_NAME"}:
            out.append(Span(run[0].start, run[-1].end, "PERSON"))
        else:
            out.extend(run)
        run.clear()

    for span in spans:
        if span.kind in ("FIRST_NAME", "LAST_NAME"):
            if run and not _SPACE_BETWEEN.fullmatch(text[run[-1].end : span.start]):
                flush()
            run.append(span)
            continue
        flush()
        out.append(span)
    flush()
    return out


@lru_cache(maxsize=1)
def _three_letter_names() -> frozenset[str]:
    return frozenset(name.upper() for name in names("three_letter_names.txt"))


def _is_short_code(text: str) -> bool:
    """One letter alone, such as a sex code F or a flag Y; two letters in one case alone, such
    as a state code DC or wa or a blood type AB; or three ASCII letters in one case alone, such
    as a currency USD, an airport SFO or a unit mcg, unless they spell a first name or surname
    of the 1990 Census lists, such as BOB, LEE or KEN. Spaces around it do not count.

    Letters in title case, such as Al or Tom, are how a name is written, so they are not a
    code, and neither are letters without case, such as the Chinese name 李明. Two letters
    take no name check because it would undo the rule: the Census lists' two-letter names
    include 19 of the 56 US state and territory codes, such as AL, MA and NY. Their 973
    three-letter names hold every common upper-case name, such as BOB and ANN, and about one
    in five currency, country, airport, unit and clinical codes, such as SEK, SEA and KEN,
    which still go to the model and may be replaced.
    """
    code = text.strip()
    if not code.isalpha() or len(code) > 3:
        return False
    if len(code) == 1:
        return True
    if not (code.isupper() or code.islower()):
        return False
    return len(code) == 2 or (code.isascii() and code.upper() not in _three_letter_names())


_RESIDENCE = re.compile(r"\b(?:resides?|lives?)[ \t]+in[ \t]+", re.I)
_PLACE_WORD = re.compile(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*")


def residence_spans(text: str) -> list[Span]:
    """Cover an unqualified proper place after a residence cue, even if it could be a state.

    The model can leave a whole city or just part of a compound place. Stop at
    clause boundaries, keeping surrounding events and explicit state fields.
    """
    spans = []
    for cue in _RESIDENCE.finditer(text):
        # An uppercase passage can itself include another cue. Only scan each
        # covered run once, including when parsing a long pasted transcript.
        if spans and cue.end() < spans[-1].end:
            continue
        start = pos = cue.end()
        end = start
        while word := _PLACE_WORD.match(text, pos):
            value = word[0]
            if value[0].isupper():
                end = word.end()
                if value.lower() in {"st", "ste", "ft", "mt"} and text.startswith(".", end):
                    end += 1
            elif pos == start or value not in {"de", "del", "la", "of", "the", "upon", "van"}:
                break
            pos = max(end, word.end())
            if pos == len(text) or text[pos] not in " \t":
                break
            while pos < len(text) and text[pos] in " \t":
                pos += 1
        if end > start:
            spans.append(Span(start, end, "REMOVE"))
    return spans


def spans_in(text: str, found: list[Span]) -> list[Span]:
    """The finder's spans for a text with our rules added, ready to replace.

    A short code alone (_is_short_code) has none. With no words around it, the model tags such a
    text as a first name, a place or an ID by chance: every lone letter, DC, AL and WA but not
    CA or TX, SFO, JFK and CHF but not USD or LAX, and nearly every lower-case code. A column
    of codes would otherwise come back partly as made-up names, and grouping by it would split.
    A code inside longer text, such as the J of "J. Smith", keeps what the finder found.

    A keyed token already in the text is cut out of every span, so the swap still finds it and a
    value written right beside it is still replaced.
    """
    # LangGraph channel versions are single opaque identifiers. Splitting
    # them at dots can retain short numeric components or collapse aliases
    # for versions that share a counter. Only handle complete scalar values.
    if re.fullmatch(r"[0-9]{32}\.[0-9]+(?:\.[0-9]+)?", text):
        kind = "REMOVE" if any(s.kind == "REMOVE" for s in found) else "VERSION"
        return [Span(0, len(text), kind)]
    if _is_short_code(text):
        return []
    # The finder's spans come first, so where a field's span is the same span the model named,
    # the model's kind stays: a company under Provider Name keeps the company stand-in.
    spans = list(found) + field_spans(text, found) + code_spans(text) + date_spans(text) + year_spans(text) + age_spans(text)
    spans.extend(Span(*m.span("number"), "MRN") for m in _RECORD_NUMBER.finditer(text))
    spans.extend(Span(*m.span(), "MRN") for m in _EXTENDED_NUMBER.finditer(text))
    spans.extend(company_spans(text, found))
    spans.extend(residence_spans(text))
    # A model may identify only a host or a piece of a URL path.
    spans.extend(Span(*m.span(), "URL") for m in WEB_LINK.finditer(text))
    # LangGraph pull paths start with a literal protocol marker. A model
    # sometimes tags just "pregel" as an ID. Preserve only that exact word,
    # never a span overlapping the node name or any other path component.
    if text.startswith("~__pregel_pull, "):
        spans = [s for s in spans if (s.start, s.end) != (3, 9)]
    spans = notification(text, spans, Span, phi=True)
    protected = preserve_labels(text, _join_names(text, _merge(outside_tokens(spans, text))))
    return phi_contact_labels(text, email_kinds(text, protected))


def _is_pickle(data: bytes) -> bool:
    return data[:1] == b"\x80" or data[:2] in (b"}q", b"]q", b"(d", b"(l", b"(i")


def _is_media_bytes(data: bytes) -> bool:
    if data.startswith(_IMAGE) or data.startswith(_AUDIO):
        return True
    return len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] in (b"WAVE", b"WEBP", b"AVI ")


def _strip_media(text: str) -> str:
    def word(match: re.Match) -> str:
        try:
            raw = base64.b64decode(match.group(), validate=True)
        except (ValueError, TypeError):
            return match.group()
        return "" if _is_media_bytes(raw) else match.group()

    return _B64_WORD.sub(word, _MEDIA.sub("", text))


def _plain(value):
    """A decoded blob, struct, list or JSONB value as JSON values only.

    A date or timestamp inside comes out as text, which the date rule then keeps as its year; a
    time of day is removed, as in columns.
    Bytes inside are read as UTF-8 text, or removed when they are pickle or not UTF-8, as a
    picture or a sound never is.
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key = _plain(key)
            out[key if isinstance(key, str) else json.dumps(key, default=str)] = _plain(item)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, datetime.time):
        return None
    if isinstance(value, decimal.Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if _is_pickle(data):
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return str(value)


def _key_change(key, value) -> tuple[str, str | None] | None:
    """The change a JSON key gives its value, or None to clean the value by span.

    The age rule only groups a number, so any other value of an age key, such as
    "45, daughter Mary Jones" or a nested object, is cleaned like other text.
    """
    if isinstance(value, str) and key in ("tool", "tool_name", "function_name"):
        return FAKE, "PERSON"
    change = json_key_change(key) if isinstance(key, str) else None
    if change is not None and change[0] == AGE and not _is_number(value):
        return None
    return change


# Exact protocol vocabulary only. A dynamic key still goes through the finder.
_TRACE_KEYS = frozenset("""
    additional_kwargs response_metadata usage_metadata tool_calls invalid_tool_calls tool_call_id
    content type role status status_code error_code error_type arguments args function tool_name
    input output data text name id message messages metadata artifact
    channel_values channel_versions versions_seen updated_channels parents step source
    date_of_birth patient_name plan_member_id portal_url last_visit client_ip user_email
    trace_id session_id request_id span_id parent_id start_time end_time session_start
""".split())


def _field_key(key: str) -> bool:
    """A key that is one word naming an identifier field, such as dob or mrn, stays as written.

    The model can read such a short word as a code and give it a fake, though its value already
    takes the field's change. A key of more words can hold a name or an ID beside the field's
    word, so it still goes through the finder.
    """
    return key in _TRACE_KEYS or (len(name_words(key)) == 1 and json_key_change(key) is not None and not code_spans(key))


def _is_number(value) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) or (isinstance(value, str) and _NUMBER_TEXT.fullmatch(value) is not None)


def _as_text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


# Passed down as the mark by clean_keyed: an identifier found becomes its keyed token, not a mark.
_KEYED = object()
_TRACKED = object()


class Cleaner:
    """Replaces identifiers in text, JSON and msgpack with fakes from the shared table.

    A result is read twice through freetext.walk: first to gather every distinct string, JSON
    keys included, which the finder reads in one batch, then to replace what it found.
    """

    def __init__(self, fakes: Fakes, finder=None, *, tool_names=None, cutoff: Callable[[], int] | int | None = None):
        self.fakes = fakes
        self.tool_names = tool_names
        self.finder = finder
        # A callable is read for every value, so a server running across January 1 groups
        # years like the SQL path does on the day of each query.
        self._cutoff = birth_cutoff if cutoff is None else cutoff

    @property
    def cutoff(self) -> int:
        return self._cutoff() if callable(self._cutoff) else self._cutoff

    def clean_text(self, text: str, mark: str | None = None, *, track: bool = False) -> str:
        return self.clean_value(text, _TRACKED if track else mark)

    def clean_value(self, value, mark: str | object | None = None):
        """A cell cleaned. With ``mark``, each identifier found becomes the mark instead of its
        stand-in; dates, ages and ZIP codes still get their changes."""
        cell = self._prepare(value, msgpack=False)
        return self._finish(cell, self._found([cell]), mark)

    def clean_keyed(self, values: list) -> list:
        """Cells cleaned as a reply cleans them, but with each identifier found written as its keyed
        token, so no stand-in is drawn (Fakes.keyed): each is the text a reply would show, with
        every stand-in in it as the token it stands for. A keyword search matches these, and
        reads notes no reply has shown, which must not get stand-ins of their own."""
        cells = [self._prepare(value, msgpack=False) for value in values]
        found = self._found(cells)
        return [self._finish(cell, found, _KEYED) for cell in cells]

    def clean(
        self,
        result: Result,
        only: frozenset[int] | None = None,
        *,
        mark: str | None = None,
        mark_at: frozenset[int] | None = frozenset(),
        track: bool = False,
    ) -> Result:
        """Clean every column, or only the columns at the positions in ``only``. At the positions
        in ``mark_at``, all of them when it is None, each identifier found becomes ``mark``."""
        rows = []
        for row in result.rows:
            # A row whose type cell says msgpack holds LangGraph checkpoint bytes. Other bytes,
            # pickle included, are removed rather than decoded.
            msgpack = any(isinstance(cell, str) and cell == "msgpack" for cell in row)
            rows.append([self._prepare(cell, msgpack) if only is None or i in only else cell for i, cell in enumerate(row)])
        found = self._found(cell for row in rows for i, cell in enumerate(row) if only is None or i in only)
        unmarked = _TRACKED if track else None
        cleaned = [
            tuple(
                self._finish(cell, found, mark if mark_at is None or i in mark_at else unmarked)
                if only is None or i in only
                else cell
                for i, cell in enumerate(row)
            )
            for row in rows
        ]
        return dataclasses.replace(result, rows=cleaned, cleaned=only)

    def _prepare(self, cell, msgpack: bool):
        """A cell as text or a plain value: bytes decoded or removed, containers written as JSON."""
        if isinstance(cell, (bytes, bytearray, memoryview)):
            data = bytes(cell)
            if not msgpack or not data or _is_pickle(data):
                return None
            try:
                cell = unpack_msgpack(data)
            except ValueError:
                return None
        if isinstance(cell, (dict, list, tuple)):
            cell = json.dumps(_plain(cell), ensure_ascii=False)
        if isinstance(cell, str) and len(cell) > MAX_CELL_CHARS:
            return WITHHELD
        return cell

    def _trace_field(self, parent, key, value, path):
        # Preserve fixed protocol words and permitted labels in tool slots.
        # Never accept a generic name field or an arbitrary identifier-shaped string.
        if not isinstance(value, str):
            return False
        if key == "type" and value in ("tool", "tool_call", "function", "tool_result"):
            return True
        if key == "status" and value in ("success", "error", "pending", "failed", "timeout"):
            return True
        if any(k in ("args", "arguments", "parameters", "error", "content", "metadata") for k in path):
            return False
        return trace_labels.slot(parent, key, path) and trace_labels.readable(value, self.tool_names)

    def _found(self, cells) -> dict[str, list[Span]]:
        """The spans in every distinct string of these cells, the model read in one batch."""
        texts: dict[str, None] = {}

        def collect(text: str, secret: bool) -> str:
            if secret:
                self.fakes.note("SECRET", text)
                return text
            stripped = _strip_media(text)
            if stripped.strip() and not TOKEN_PATTERN.fullmatch(stripped):
                texts.setdefault(stripped)
            return text

        def keyed(key, value):
            change = _key_change(key, value)
            if change is None:
                return WALK_ON
            if change[0] == FAKE and value is not None and not isinstance(value, bool):
                self.fakes.note(change[1], _as_text(value))
            return value

        for cell in cells:
            if cell is not WITHHELD:
                walk(cell, collect, keyed, every_key=True, keep_key=_field_key, keep_field=self._trace_field)
        unique = list(texts)
        model = self.finder.find_batch(unique) if self.finder is not None and unique else [[] for _ in unique]
        found = {text: spans_in(text, spans) for text, spans in zip(unique, model)}
        # Every value read is marked before any fake is drawn, so no fake can equal one of them.
        for text, spans in found.items():
            for span in spans:
                if span.kind not in _RULE_KINDS:
                    self.fakes.note(span.kind, text[span.start : span.end])
        return found

    def _finish(self, cell, found: dict[str, list[Span]], mark: str | object | None = None):
        if cell is WITHHELD:
            return cell

        def replace(text: str, secret: bool) -> str:
            if secret:
                return self._stand_in("SECRET", text, mark)
            stripped = _strip_media(text)
            if stripped != text and not stripped.strip():
                return ""
            if not stripped.strip() or TOKEN_PATTERN.fullmatch(stripped):
                return stripped
            spans = found.get(stripped)
            if spans is None:
                spans = spans_in(stripped, self.finder.find_batch([stripped])[0] if self.finder is not None else [])
            return self._replace(stripped, spans, mark)

        def keyed(key, value):
            change = _key_change(key, value)
            if change is None:
                return WALK_ON
            protected = self._keyed(change, value, mark)
            # Reconstruct only fixed envelopes after applying the whole-field
            # rule. Never copy values or dynamic keys out of a protected object.
            if isinstance(value, dict):
                if key == "address" and value.keys() == {"street", "city", "zip"} and change[0] == REMOVED:
                    return {"street": None, "city": None, "zip": None}
                if key == "image_url" and value.keys() == {"url"} and change == (FAKE, "URL"):
                    return {"url": protected}
            return protected

        return walk(
            cell, replace, keyed, every_key=True, keep_key=_field_key, keep_field=self._trace_field,
            dump=stand_in_json if mark is _TRACKED else None,
            suffix=(lambda key, tail: join_stand_in_text((key, tail))) if mark is _TRACKED else None,
        )

    def _keyed(self, change: tuple[str, str | None], value, mark: str | object | None = None):
        """A JSON field named like an identifier column: its whole value gets that column's change."""
        action, kind = change
        if action == REMOVED:
            return None
        if value is None or isinstance(value, bool):
            return value
        if action == ZIP3:
            return zip3_text(value)
        if action in (YEAR, BIRTH_YEAR):
            return birth_year_text(value, self.cutoff) or None
        if action == AGE:
            return age_value(value)
        return self._stand_in(kind, _as_text(value), mark)

    def _replace(self, text: str, spans: list[Span], mark: str | object | None = None) -> str:
        out, last = [], 0
        # Avoid redrawing a name seen elsewhere in this note. Bound work on long cells.
        avoid = set()
        postal = set()
        for s in spans:
            if s.kind == "ZIP" and len(postal) < 128:
                code = text[s.start:s.end][:5]
                if len(code) == 5 and code.isdecimal():
                    postal.add(code)
            if s.kind in ("PERSON", "FIRST_NAME", "LAST_NAME") and len(avoid) < 128:
                avoid.update(text[s.start:s.end][:256].casefold().split())
        for span in spans:
            out.append(text[last : span.start])
            exclude = postal if span.kind in POSTAL_COLLISION_KINDS else avoid
            out.append(self._replacement(text[span.start : span.end], span.kind, mark, exclude))
            last = span.end
        out.append(text[last:])
        return join_stand_in_text(out) if mark is _TRACKED else "".join(out)

    def _replacement(self, text: str, kind: str, mark: str | object | None = None, avoid=()) -> str:
        if kind in ("DATE", "YEAR"):
            return birth_year_text(text, self.cutoff)
        if kind == "AGE":
            return age_value(text)
        if kind == "ZIP":
            return zip3_text(text)
        if kind == "REMOVE":
            return ""
        return self._stand_in(kind, text, mark, avoid)

    def _stand_in(self, kind: str, text: str, mark: str | object | None, avoid=()) -> str:
        """What an identifier found becomes: its stand-in, ``mark``, or with _KEYED its keyed token."""
        if mark is None or mark is _TRACKED:
            return self.fakes.for_value(kind, text, track=mark is _TRACKED, avoid=avoid)
        if mark is _KEYED:
            # A bare token can merge with adjoining prose and stop looking like a whole token.
            return MASK + self.fakes.keyed(kind, text) + MASK
        return mark


def unpack_msgpack(data: bytes):
    """One msgpack value. Extension type 5 returns its fields and never imports the named class.

    Any other extension, a truncated buffer or trailing bytes raises ValueError, and the
    caller removes the blob.
    """
    reader = _Reader(data)
    value = reader.unpack()
    if reader.i != len(data):
        raise ValueError("trailing bytes")
    return value


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.i = 0

    def unpack(self):
        marker = self._byte()
        if marker <= 0x7F:
            return marker
        if marker >= 0xE0:
            return marker - 0x100
        if 0xA0 <= marker <= 0xBF:
            return self._str(marker & 0x1F)
        if 0x90 <= marker <= 0x9F:
            return [self.unpack() for _ in range(marker & 0x0F)]
        if 0x80 <= marker <= 0x8F:
            return self._map(marker & 0x0F)
        if marker == 0xC0:
            return None
        if marker == 0xC2:
            return False
        if marker == 0xC3:
            return True
        if marker == 0xC4:
            return self._raw(self._byte())
        if marker == 0xC5:
            return self._raw(self._uint(2))
        if marker == 0xC6:
            return self._raw(self._uint(4))
        if marker == 0xC7:
            return self._ext(self._byte())
        if marker == 0xC8:
            return self._ext(self._uint(2))
        if marker == 0xC9:
            return self._ext(self._uint(4))
        if marker == 0xCA:
            return struct.unpack(">f", self._raw(4))[0]
        if marker == 0xCB:
            return struct.unpack(">d", self._raw(8))[0]
        if marker == 0xCC:
            return self._byte()
        if marker == 0xCD:
            return self._uint(2)
        if marker == 0xCE:
            return self._uint(4)
        if marker == 0xCF:
            return self._uint(8)
        if marker == 0xD0:
            return struct.unpack(">b", self._raw(1))[0]
        if marker == 0xD1:
            return struct.unpack(">h", self._raw(2))[0]
        if marker == 0xD2:
            return struct.unpack(">i", self._raw(4))[0]
        if marker == 0xD3:
            return struct.unpack(">q", self._raw(8))[0]
        if marker == 0xD4:
            return self._ext(1)
        if marker == 0xD5:
            return self._ext(2)
        if marker == 0xD6:
            return self._ext(4)
        if marker == 0xD7:
            return self._ext(8)
        if marker == 0xD8:
            return self._ext(16)
        if marker == 0xD9:
            return self._str(self._byte())
        if marker == 0xDA:
            return self._str(self._uint(2))
        if marker == 0xDB:
            return self._str(self._uint(4))
        if marker == 0xDC:
            return [self.unpack() for _ in range(self._uint(2))]
        if marker == 0xDD:
            return [self.unpack() for _ in range(self._uint(4))]
        if marker == 0xDE:
            return self._map(self._uint(2))
        if marker == 0xDF:
            return self._map(self._uint(4))
        raise ValueError(f"unknown marker {marker:#x}")

    def _ext(self, size: int):
        code = struct.unpack(">b", self._raw(1))[0]
        payload = self._raw(size)
        if code == LANGCHAIN_EXT:
            inner = unpack_msgpack(payload)
            # [module, class, fields, reader]. The fields are the message; the class is not imported.
            if isinstance(inner, list) and len(inner) >= 3 and isinstance(inner[2], dict):
                return inner[2]
            return inner
        if code == -1:
            return _timestamp_year(payload)
        raise ValueError(f"unknown extension {code}")

    def _map(self, count: int) -> dict:
        return {self.unpack(): self.unpack() for _ in range(count)}

    def _str(self, size: int) -> str:
        try:
            return self._raw(size).decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("bad string") from error

    def _raw(self, size: int) -> bytes:
        end = self.i + size
        if end > len(self.data):
            raise ValueError("truncated")
        chunk = self.data[self.i : end]
        self.i = end
        return chunk

    def _byte(self) -> int:
        return self._raw(1)[0]

    def _uint(self, size: int) -> int:
        return int.from_bytes(self._raw(size), "big")


def _timestamp_year(payload: bytes) -> str:
    """A msgpack timestamp as its year. The time of day is not returned."""
    if len(payload) == 4:
        seconds = int.from_bytes(payload, "big")
    elif len(payload) == 8:
        seconds = int.from_bytes(payload, "big") & 0x3FFFFFFFF
    elif len(payload) == 12:
        seconds = struct.unpack(">q", payload[4:])[0]
    else:
        raise ValueError("bad timestamp")
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y")


class PhiFinder:
    """OpenMed on the CPU, batched, plus Presidio's pattern recognizers."""

    def __init__(self, pipe=None, recognizers=None):
        self._pipe = pipe
        self._recognizers = recognizers
        self._lock = threading.Lock()

    def find_batch(self, texts: list[str]) -> list[list[Span]]:
        """Spans for each text. The model is called in batches, not once per string."""
        if not texts:
            return []
        pieces: list[str] = []
        index: list[tuple[int, int]] = []
        for i, text in enumerate(texts):
            start = 0
            while start < len(text):
                pieces.append(text[start : start + WINDOW_CHARS])
                index.append((i, start))
                if start + WINDOW_CHARS >= len(text):
                    break
                start += WINDOW_STEP
        found: list[list[Span]] = [[] for _ in texts]
        if pieces and self._pipe is not None:
            with self._lock:
                tagged = self._pipe(pieces, batch_size=MODEL_BATCH)
            if tagged and isinstance(tagged[0], dict):
                tagged = [tagged]
            for (i, offset), entities in zip(index, tagged):
                for entity in entities:
                    kind = _LABEL_KIND.get(str(entity.get("entity_group", "")).lower())
                    if not kind:
                        continue
                    span = _whole_words(texts[i], offset + int(entity["start"]), offset + int(entity["end"]), kind)
                    if span:
                        found[i].append(span)
        for i, text in enumerate(texts):
            found[i].extend(self._pattern_spans(text))
        return found

    def _pattern_spans(self, text: str) -> list[Span]:
        spans = []
        for recognizer in self._recognizers or []:
            try:
                results = recognizer.analyze(text=text, entities=list(_PATTERN_KIND), nlp_artifacts=None)
            except Exception as error:
                raise RuntimeError(f"Presidio failed with {type(error).__name__}") from None
            for result in results:
                kind = _PATTERN_KIND.get(result.entity_type)
                if kind:
                    spans.append(Span(result.start, result.end, kind))
        return spans


def _whole_words(text: str, start: int, end: int, kind: str) -> Span | None:
    """A model span widened to the whole words it touches, without the space before it.

    The model labels word pieces, and can label one word in pieces with different labels
    ("Sam", "mon", "s") or only part of it ("PTT" of a VIN). Replacing only the piece would
    leave the rest of the word raw. The tokenizer counts the space before a word as part of
    it; replacing that space would join the fake to the word before it.
    """
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start == end:
        return None
    while start > 0 and text[start - 1].isalnum() and text[start].isalnum():
        start -= 1
    while end < len(text) and text[end].isalnum() and text[end - 1].isalnum():
        end += 1
    return Span(start, end, kind)


class AsDetector:
    """The find_all() shape value detection calls, backed by the PHI finder and our rules."""

    def __init__(self, finder: PhiFinder):
        self._finder = finder

    def find_all(self, texts: list[str]) -> list[list[Span]]:
        """The spans in each of a column's sampled values, read by the model in one batch.

        Base64 pictures and sounds are taken out first, as the cleaner removes them, so a column
        is judged by the text it serves: media alone does not make a notes column a stand-in.
        """
        texts = [_strip_media(text) for text in texts]
        return [spans_in(text, spans) for text, spans in zip(texts, self._finder.find_batch(texts))]


def apply_detected(column, kind: str) -> None:
    """A cleaned text column whose sampled values are wholly one identifier kind becomes that
    kind's stand-in, as a column named for it would; one wholly of street addresses or towns is
    removed, as a column named for them is. Other columns keep the change their name and type
    gave them: value detection never undoes a removal or a ZIP code's 3 digits."""
    if column.change != CLEAN:
        return
    if kind in ("ADDRESS", "REMOVE"):
        column.change, column.why = REMOVED, PLACE
    elif kind in SHAPES or kind == "SECRET":
        column.change, column.why, column.kind = FAKE, "", kind


def load_finder() -> PhiFinder:
    """The pinned model and Presidio's pattern recognizers. The model downloads on first use.

    A model that cannot be loaded, as on a first start with no network, is a RuntimeError
    whose message is the one line the server and `pseudogate check` print.
    """
    try:
        from transformers import pipeline

        # Label every flagged piece. _whole_words widens each to the full word.
        pipe = pipeline("token-classification", model=MODEL, revision=REVISION,
                        aggregation_strategy="simple", device=-1)
    except Exception as error:
        detail = (str(error).strip().splitlines() or [""])[0]
        raise RuntimeError(f"PHI mode could not load its text finder {MODEL}: {type(error).__name__}: {detail}") from error
    return PhiFinder(pipe=pipe, recognizers=_pattern_recognizers())


def _pattern_recognizers():
    from presidio_analyzer import PatternRecognizer, RecognizerRegistry
    from presidio_analyzer.predefined_recognizers import PhoneRecognizer

    registry = RecognizerRegistry()
    registry.load_predefined_recognizers(languages=["en"])
    found = [r for r in registry.recognizers if isinstance(r, PatternRecognizer)]
    # Phone numbers are a local recognizer, not a pattern class, and still need no NLP engine.
    found.append(PhoneRecognizer(supported_regions=["US"], supported_language="en"))
    return found

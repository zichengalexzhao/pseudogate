"""Find personal data in free text and replace it with tokens.

The gateway uses it to give each name, email address and phone number the token the same
value gets in a labeled column. It also tokenizes street addresses, card numbers, IP addresses,
secrets, and birth dates and IDs with explicit cues. ``pseudogate suggest`` and value detection
use its name, email and phone finder. Presidio runs on rows already read, so no text goes to a
service. Without the presidio extra, the cleaner uses only fixed patterns and finds no names.
"""

from __future__ import annotations

import bisect
import dataclasses
import hashlib
import ipaddress
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from .contact_log import notice_spans, preserve_labels
from .backends import Result
from .detect import SECRET_FIELDS, kind_for_name
from .extras import NLP_MODEL, MissingExtra
from .notice_fields import notification
from .fakes import StandInText, join_stand_in_text, stand_in_json
from .tokens import TOKEN_IN_TEXT, TOKEN_PATTERN, TokenKey

# Presidio entity name -> token kind: what suggest and value detection look for.
ENTITY_KINDS = {"PERSON": "PERSON", "EMAIL_ADDRESS": "EMAIL", "PHONE_NUMBER": "PHONE"}
# Names in chat text that the model's entity tagger misses, found by chatnames.ChatNameRecognizer.
NAME_IN_CHAT = "NAME_IN_CHAT"
# What cleaning also replaces. Presidio's LOCATION is left out: it tags every city and country,
# and a city alone stays readable, as a city column does; a city written after a street address
# is part of that ADDRESS.
CLEANING_ENTITY_KINDS = {**ENTITY_KINDS, NAME_IN_CHAT: "PERSON", "CREDIT_CARD": "CARD", "IP_ADDRESS": "IP"}
# Presidio scores a phone number without a country code 0.4; this floor keeps those and drops weaker guesses.
MIN_SCORE = 0.35
# Presidio reads a long text in pieces of at most CHUNK_CHARS, cut at a message or sentence end
# where there is one. Each piece starts at least CHUNK_OVERLAP characters before the last one
# ended, more than any name, email, phone, card or IP address is long, so one that a cut splits is
# whole in the next piece.
CHUNK_CHARS = 5_000
CHUNK_OVERLAP = 200
# Cleaning takes about 30 ms per 1,000 characters on a laptop, so a cell this long takes about
# 6 seconds; a longer one is withheld rather than cleaned.
MAX_CELL_CHARS = 200_000
WITHHELD = "[withheld: text too long to clean]"
# Texts whose spans are kept, by hash, so text repeated across rows, such as a system prompt, is read once.
CACHE_ENTRIES = 4096
PATTERN_FINDS = (
    "email addresses, phone numbers, card numbers, IP addresses, street addresses, secrets, "
    "and birth dates and IDs with explicit cues"
)
# What the agent and the owner are told when PatternDetector cleans text.
NAMES_NEED_PRESIDIO = (
    "Names inside text are found only with the presidio extra, which this server runs without. A name not "
    f"protected by a JSON key comes back as stored; {PATTERN_FINDS} in cleaned text come back as tokens."
)


class DetectionError(RuntimeError):
    """Presidio failed without exposing the text or arbitrary exception detail."""

    def __init__(self, error: Exception):
        self.kind = type(error) if type(error) in (ValueError, TypeError, RuntimeError, OSError) else None
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        return f"Presidio failed with {self.kind.__name__}" if self.kind else "Presidio failed; check the detector configuration"


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    kind: str


class _Finder:
    """What value detection and cleaning call: ``spans`` of the given entities, and ``find``."""

    finds_names = True  # read through finds_names(), as other finders, such as phitext.AsDetector, lack it

    def spans(self, text: str, entities: dict[str, str] = ENTITY_KINDS) -> list[Span]:
        raise NotImplementedError

    def find(self, text: str) -> list[Span]:
        """Non-overlapping spans of names, emails and phones, with any token already in the text cut out of them."""
        spans = sorted(outside_tokens(self.spans(text), text), key=lambda s: (s.start, s.start - s.end))
        kept: list[Span] = []
        for span in spans:
            if kept and span.start < kept[-1].end:
                continue
            kept.append(span)
        return kept

    def find_all(self, texts: list[str]) -> list[list[Span]]:
        return [self.find(text) for text in texts]


def finds_names(finder) -> bool:
    """Whether a finder, or a Cleaner, finds names; only PatternDetector, and a Cleaner using it, do not."""
    return getattr(finder, "finds_names", True)


_LAP_TIME = re.compile(
    r"\b(?:(?P<phone>phone|telephone|tel\.?|mobile|cell(?:phone)?|fax)"
    r"(?:[ \t]+(?:number|no\.?))?[ \t]+(?:#[ \t]*)?)?"
    r"\d+:(?P<seconds>[0-5]\d\.\d{3})(?!\w|\.\d)",
    re.IGNORECASE,
)


def _without_lap_phones(text: str, spans: list[Span]) -> list[Span]:
    if ":" not in text or not any(span.kind == "PHONE" for span in spans):
        return spans
    # The regional recognizer can read the same decimal as a phone after a numbered label.
    lap_seconds = {m.span("seconds") for m in _LAP_TIME.finditer(text) if not m["phone"]}
    return [s for s in spans if s.kind != "PHONE" or (s.start, s.end) not in lap_seconds]


class Detector(_Finder):
    def __init__(self, analyzer=None):
        self._analyzer = analyzer or _load_analyzer()

    def spans(self, text: str, entities: dict[str, str] = ENTITY_KINDS) -> list[Span]:
        """Presidio spans in token kinds, excluding lap-time phone hits and retaining overlaps."""
        return _without_lap_phones(text, self._analyze(text, entities))

    def _cleaning_spans(self, text: str) -> list[Span]:
        # A chunk can start after a lap time's colon, leaving its suffix without context.
        return _without_lap_phones(text, _chunked_spans(text, self._analyze))

    def _analyze(self, text: str, entities: dict[str, str]) -> list[Span]:
        try:
            found = self._analyzer.analyze(
                text=text, language="en", entities=list(entities), score_threshold=MIN_SCORE
            )
        except Exception as error:
            raise DetectionError(error) from None
        return [Span(r.start, r.end, entities[r.entity_type]) for r in found if r.entity_type in entities]


# PatternDetector's patterns. Each is written to keep a match whole and stop at a sentence's
# end. A phone number must hold as many digits as one does, a card number must pass the Luhn
# checksum and an IP address must parse, so dates such as 05.12.2024 or 2024-05-12, clock
# times and three-part versions are not taken for one, nor is a bare run of digits taken for
# a phone number. A number written the way a phone number or an IP address is written, such
# as 0123-456-789 or 1.0.0.1, is.
_EMAIL = re.compile(
    # A match starts only where a run of the characters an address may hold starts: starting
    # at every letter inside a long run, such as a-a-a-..., took minutes on a long cell. Dots
    # and marks at the run's start, such as a quote, are matched outside the address group,
    # as Presidio leaves them out; inside it, as in Presidio's pattern, dots may stand anywhere
    # but at either end of the part before the @.
    r"(?<![\w.!#$%&'*+/=?^`{|}~-])[.!#$%&'*+/=?^`{|}~-]*"
    r"(?P<address>\w(?:[\w.!#$%&'*+/=?^`{|}~-]*[\w!#$%&'*+/=?^`{|}~-])?"
    r"@\w(?:[\w-]*\w)?(?:\.\w(?:[\w-]*\w)?)*\.[^\W\d_]{2,})(?![\w-]|\.\w)"
)
_PHONE = re.compile(
    r"(?<![\w+./-])(?:"
    # With a country code: +1-202-555-0106, +44 20 7946 0958. The digit runs are possessive, so a
    # long run of digits is cut one way only instead of every way, which took seconds on a long cell.
    r"\+\d{1,3}+(?:[ .-]?\(\d{1,4}+\))?(?:[ .-]?\d{1,4}+){1,6}"
    r"|(?:1[ .-])?(?:\([2-9]\d{2}\)[ .-]?|[2-9]\d{2}[ .-])[2-9]\d{2}[ .-]\d{4}"  # North American: (202) 555-0106
    r"|0\d{1,4}(?:[ -]\d{2,8}){1,4}"  # national, after a trunk 0: 020 7946 0958, 07700 900123, 01 23 45 67 89
    r")(?![\w:/-]|[.,]\d)"
)
# Digits a phone number holds: E.164 allows at most 15; a national one with its leading 0 has 10 or 11.
_PHONE_DIGITS = {"+": range(8, 16), "0": range(10, 12)}
_CARD = re.compile(  # Presidio's card pattern; a match counts only when it passes the Luhn checksum
    r"\b(?!1\d{12}(?!\d))(?:4\d{3}|5[0-5]\d{2}|6\d{3}|1\d{3}|3\d{3})[- ]?\d{3,4}[- ]?\d{3,4}[- ]?\d{3,5}\b"
)
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)")
# Any run of hex digits, colons and dots up to the longest written address; _ipv6_spans keeps
# the ones that parse.
_IPV6 = re.compile(r"(?<![\w:.])[0-9A-Fa-f:.]{2,45}(?![\w:.])")


def _phone(match: re.Match) -> bool:
    digits = sum(c.isdigit() for c in match.group())
    allowed = _PHONE_DIGITS.get(match.group()[0])
    return allowed is None or digits in allowed


def _luhn(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    total = sum(digits[-1::-2]) + sum(sum(divmod(2 * d, 10)) for d in digits[-2::-2])
    return total % 10 == 0


def _ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _ipv6_spans(text: str) -> list[tuple[int, int]]:
    found = []
    for match in _IPV6.finditer(text):
        start, end = match.span()
        while end > start and text[end - 1] == ".":  # a sentence's last period
            end -= 1
        candidate = text[start:end]
        # "::" alone is no address anyone wrote down, and a clock time such as 12:30:45 fails to parse.
        if candidate.count(":") >= 2 and any(c not in ":." for c in candidate) and _ip(candidate):
            found.append((start, end))
    return found


class PatternDetector(_Finder):
    """Email addresses, phone numbers, card numbers and IP addresses found by fixed patterns.

    It needs no extra install, so a server without the presidio extra uses it to check text
    columns by their values and to clean them. It finds no names: a name inside text comes
    back as stored. Its phone pattern finds a number written with a country code, a North
    American number with separators and a national number after a trunk 0; a number written
    as bare digits, such as 2025550106, is not found.
    """

    finds_names = False

    def spans(self, text: str, entities: dict[str, str] = ENTITY_KINDS) -> list[Span]:
        found: list[tuple[int, int, str]] = []
        if "EMAIL_ADDRESS" in entities:
            found += [(*m.span("address"), "EMAIL_ADDRESS") for m in _EMAIL.finditer(text)]
        if "PHONE_NUMBER" in entities:
            found += [(*m.span(), "PHONE_NUMBER") for m in _PHONE.finditer(text) if _phone(m)]
        if "CREDIT_CARD" in entities:
            found += [(*m.span(), "CREDIT_CARD") for m in _CARD.finditer(text) if _luhn(m.group())]
        if "IP_ADDRESS" in entities:
            found += [(*m.span(), "IP_ADDRESS") for m in _IPV4.finditer(text) if _ip(m.group())]
            found += [(*span, "IP_ADDRESS") for span in _ipv6_spans(text)]
        return [Span(start, end, entities[entity]) for start, end, entity in found]


def _load_analyzer():
    try:
        from presidio_analyzer import AnalyzerEngine
        from presidio_analyzer.nlp_engine import NlpEngineProvider
    except ImportError:
        raise MissingExtra(
            "presidio", f"checking values and cleaning free text need the presidio extra and the spaCy model {NLP_MODEL}"
        ) from None
    import spacy.util

    if not spacy.util.is_package(NLP_MODEL):
        # Presidio would download the model itself, writing pip output to the MCP channel.
        raise MissingExtra("presidio", f"the spaCy model {NLP_MODEL} is not installed")
    configuration = {
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": NLP_MODEL}],
    }
    nlp_engine = NlpEngineProvider(nlp_configuration=configuration).create_engine()
    analyzer = AnalyzerEngine(nlp_engine=nlp_engine, supported_languages=["en"])
    from .chatnames import ChatNameRecognizer

    analyzer.registry.add_recognizer(ChatNameRecognizer(NAME_IN_CHAT))
    return analyzer


# Regular expressions for what Presidio has no English recognizer for. They run over the whole
# text, not in pieces, so a private key longer than the overlap is still found whole. Where a
# pattern has a group named "v", only that group is replaced.
_STREET_SUFFIX = (
    r"(?i:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|Place|Pl|Terrace|Ter"
    r"|Way|Circle|Cir|Parkway|Pkwy|Highway|Hwy|Square|Sq|Trail|Trl|Crescent|Close|Row|Alley|Plaza|Loop)"
)
_DIRECTION = r"(?:N|S|E|W|NE|NW|SE|SW|North|South|East|West)"
# An IP address or ID inside a link is only part of the identifier.
# Keep a sentence's final punctuation outside the replacement.
WEB_LINK = re.compile(r"""(?i)\bhttps?://[^\s<>"'|`]*[^\s<>"'|`.,;:!?]""")
_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("URL", WEB_LINK),
    ("CARD", re.compile(r"(?i)\b(?:card(?: number)?|amex)\s*(?:is\s+|[:#=]\s*)?(?P<v>\d{4}[ -]\d{6}[ -]\d{5})\b")),
    (
        "SECRET",  # a private key block, or everything after its first line when the text cuts it off
        re.compile(r"-----BEGIN[A-Z ]*PRIVATE KEY-----.*?(?:-----END[A-Z ]*PRIVATE KEY-----|$)", re.DOTALL),
    ),
    (
        "SECRET",
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{20,}"  # OpenAI, Anthropic and Langfuse secret keys
            r"|pk-lf-[A-Za-z0-9-]{20,}"
            r"|[spr]k_(?:live|test)_[A-Za-z0-9]{10,}"  # Stripe
            r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
            r"|(?:AKIA|ASIA)[0-9A-Z]{16}"  # AWS access key IDs
            r"|AIza[0-9A-Za-z_-]{35}"  # Google API keys
            r"|xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
            r"|hf_[A-Za-z0-9]{30,}"  # Hugging Face
            r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"  # JSON web tokens
        ),
    ),
    ("SECRET", re.compile(r"(?i)\bbearer\s+(?P<v>[A-Za-z0-9._~+/-]{16,}=*)")),
    ("SECRET", re.compile(r"://[^/\s:@]+:(?P<v>[^/\s@]+)@")),  # the password in user:password@host
    (
        "SECRET",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret(?:[_-]?(?:access[_-]?)?key)?|client[_-]?secret|password|passwd|pwd"
            r"|(?:access|refresh|auth|id)[_-]?token|private[_-]?key|access[_-]?key(?:[_-]?id)?)"
            r"[\"']?\s*[:=]\s*[\"']?(?P<v>[^\s\"',;]{6,})"
        ),
    ),
    (
        "ADDRESS",
        re.compile(
            r"\b\d{1,6}[A-Za-z]?\s+"  # house number
            rf"(?:{_DIRECTION}\.?\s+)?"
            r"(?:(?:[A-Z][A-Za-z'.-]*|\d{1,3}(?:st|nd|rd|th))\s+){1,4}"  # street name
            rf"{_STREET_SUFFIX}\b\.?"
            rf"(?:\s+{_DIRECTION}\b\.?)?"
            r"(?:,?\s+(?:(?:Apt|Apartment|Suite|Ste|Unit|Floor|Fl|Room|Rm|#)\.?\s*#?[A-Za-z0-9-]+|\d{1,4}[A-Z]\b))?"
            r"(?:,\s*[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})?"  # city, without a sentence's last period
            r"(?:,?\s+[A-Z]{2}\b)?"  # state
            r"(?:,?\s+\d{5}(?:-\d{4})?)?"  # ZIP code
        ),
    ),
    ("ADDRESS", re.compile(r"\bP\.?\s?O\.?\s+Box\s+\d+", re.IGNORECASE)),
    # The last four digits of a card, which Presidio's card recognizer needs all of.
    (
        "CARD",
        re.compile(
            r"(?i)\b(?:(?:card|visa|mastercard|amex)\b[^\n.]{0,30}?\b(?:ending|ends)(?:\s+(?:in|with))?"
            r"|last\s+(?:4|four)(?:\s+digits)?(?:\s+(?:are|is|of))?)\s*[:#]?\s*(?P<v>\d{4})\b"
        ),
    ),
]
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
# Allow a soft wrap inside a label, but not a paragraph break or a value on the next line.
_HSPACE = r"[^\S\r\n\v\f\x1c-\x1e\x85\u2028\u2029]"
_LABEL_SPACE = rf"(?:{_HSPACE}*+\r?\n{_HSPACE}*+|{_HSPACE}++)"
_AFTER_CUE = rf"(?:{_HSPACE}+(?:is|was)\b)?(?:{_HSPACE}*+[:=#]{_HSPACE}*+|{_HSPACE}++)(?:[#(]{_HSPACE}*+)?[\"'`]?"
_BIRTH_CUE = rf"(?:DOB|birth(?:{_LABEL_SPACE})?date|date{_LABEL_SPACE}of{_LABEL_SPACE}birth|born(?:{_HSPACE}+on)?)\b"
_BIRTH_DATE = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"|[0-9]{1,2}(?P<sep>[-/.])[0-9]{1,2}(?P=sep)[0-9]{4}"
    rf"|{_MONTH}\.?[ \t]+[0-9]{{1,2}}(?:st|nd|rd|th)?,?[ \t]+[0-9]{{4}}"
    rf"|[0-9]{{1,2}}(?:st|nd|rd|th)?[ \t]+{_MONTH}\.?[ \t]+[0-9]{{4}}"
)
_ID_LABEL = rf"{_LABEL_SPACE}(?:ID|number|no\.?)(?!\w)"
_ID_CUE = rf"(?:(?:health{_LABEL_SPACE}plan{_LABEL_SPACE})?beneficiary{_ID_LABEL}|member{_ID_LABEL}|medical{_LABEL_SPACE}record{_ID_LABEL}|MRN\b|insurance(?:{_LABEL_SPACE}policy)?{_ID_LABEL})"
# A bounded code with at least one digit keeps prose such as “member ID pending” out.
_ID_VALUE = r"(?a:(?=[A-Z0-9-]{5,24}(?![A-Z0-9-]))(?=[A-Z0-9-]*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*)"
# Use one scan so the full cue-and-value ranges are ordered and never overlap.
_CONTEXTUAL = re.compile(
    rf"\b(?:{_BIRTH_CUE}{_AFTER_CUE}(?P<DATE>{_BIRTH_DATE})|{_ID_CUE}{_AFTER_CUE}(?P<ID>{_ID_VALUE}))"
    r"(?![\w@/-]|[.:+]\w)",
    re.IGNORECASE,
)
CLEANING_KINDS = frozenset(CLEANING_ENTITY_KINDS.values()) | frozenset(kind for kind, _ in _PATTERNS) | {"DATE", "ID"}


# English entity recognition may miss a name directly after a full-width
# label. Mask the entire field, including spaces and initials. Missing
# markers receive no additional mask. Other detectors still run as usual.
_NAME_FIELD = re.compile(
    r"(?:担当者名?|氏名|お名前|患者名|姓名|联系人|聯絡人|患者姓名|负责人|負責人|성명|담당자|이름)"
    r"[ \t　]*[:：=][ \t　]*(?P<name>[^。；;|｜、，\r\n]+)"
)


def contextual_spans(text: str, *, emails: Iterable[Span] = ()) -> list[tuple[tuple[int, int], Span]]:
    """Return each cue-and-value range and its value span, excluding cues inside recognized emails."""
    matches = list(_CONTEXTUAL.finditer(text))
    if not matches:
        return []
    addresses = sorted(((span.start, span.end) for span in emails), reverse=True)
    email_end = 0
    found = []
    for match in matches:
        while addresses and addresses[-1][0] <= match.start():
            _, end = addresses.pop()
            email_end = max(email_end, end)
        if match.end() > email_end:
            kind = "DATE" if match["DATE"] is not None else "ID"
            found.append((match.span(), Span(*match.span(kind), kind)))
    return found


# When the walker does not inspect every key, field-shaped JSON keys are kept; other keys are cleaned.
_FIELD_NAME = re.compile(r"[@$]?[A-Za-z_][A-Za-z0-9_.:-]{0,63}")

# Words of a person's name: letters, with apostrophes and hyphens inside (O'Neil, Weber-Ruiz).
_NAME_WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
# Titles and name particles, which are never a lone first or last name.
_NOT_A_NAME = frozenset(
    "mr mrs ms miss mx dr prof sir madam dame de da del della der den di du la le van von bin al el jr sr".split()
)

# Where a piece may end, best first: a blank line, a line end, a sentence end, a space, any other
# character that is not part of a word. A piece that starts inside a word can show the model a
# word that is not there, such as "ED-CUP", and get a name back.
_BOUNDARIES = [re.compile(p) for p in (r"\n[ \t]*\n", r"\n", r"[.!?][\"')\]]*\s", r"\s", r"\W")]


def _cut(text: str, low: int, high: int) -> int:
    """The end of the last and best boundary in text[low:high]; high when there is none."""
    for boundary in _BOUNDARIES:
        last = None
        for match in boundary.finditer(text, low, high):
            last = match.end()
        if last is not None and last > low:
            return last
    return high


def chunks(text: str) -> list[tuple[int, int]]:
    """The (start, end) pieces Presidio reads a text in; consecutive pieces share at least CHUNK_OVERLAP characters."""
    pieces: list[tuple[int, int]] = []
    start = 0
    while len(text) - start > CHUNK_CHARS:
        end = _cut(text, start + CHUNK_CHARS // 2, start + CHUNK_CHARS)
        pieces.append((start, end))
        start = _cut(text, end - 2 * CHUNK_OVERLAP, end - CHUNK_OVERLAP)
    pieces.append((start, len(text)))
    return pieces


def _chunked_spans(text: str, find_spans) -> list[Span]:
    return [
        Span(start + span.start, start + span.end, span.kind)
        for start, end in chunks(text)
        for span in find_spans(text[start:end], CLEANING_ENTITY_KINDS)
    ]


def outside_tokens(spans, text: str) -> list:
    """The spans with every token already in text cut out of them.

    A finder can read a token and the value written right beside it as one value, such as
    "PERSON_0123456789abcdef Kenji Bauer" as one name. Dropping that span would leave the value
    raw, and replacing it whole would replace the token too, so each part beside a token becomes
    a span of its own, without the spaces and punctuation between them. A part with fewer than
    two letters or digits, such as the s of "PERSON_0123456789abcdef's", is no value.
    """
    return _outside_ranges(spans, text, [m.span() for m in TOKEN_IN_TEXT.finditer(text)])


def _outside_ranges(spans, text: str, ranges: list[tuple[int, int]]) -> list:
    ends = [end for _, end in ranges]
    out = []
    for span in spans:
        edges = [span.start]
        i = bisect.bisect_right(ends, span.start)
        while i < len(ranges) and ranges[i][0] < span.end:
            edges += [max(ranges[i][0], span.start), min(ranges[i][1], span.end)]
            i += 1
        if len(edges) == 1:
            out.append(span)
            continue
        edges.append(span.end)
        for low, high in zip(edges[::2], edges[1::2]):
            if low > span.start:
                while low < high and not text[low].isalnum():
                    low += 1
            if high < span.end:
                while high > low and not text[high - 1].isalnum():
                    high -= 1
            if sum(c.isalnum() for c in text[low:high]) >= 2:
                out.append(dataclasses.replace(span, start=low, end=high))
    return out


def holds_pattern_find(text: str) -> bool:
    """Whether a secret or a street address, which Cleaner finds by pattern in either mode, is in the text."""
    return any(pattern.search(text) for _, pattern in _PATTERNS)


def _merge(spans: list[Span], text: str) -> tuple[Span, ...]:
    """Spans with overlapping ones joined into one, so no part of either is left raw; tokens already in the text are cut out first."""
    merged: list[Span] = []
    for span in sorted(outside_tokens(spans, text), key=lambda s: (s.start, s.start - s.end)):
        if merged and span.start < merged[-1].end:
            if span.end > merged[-1].end:
                merged[-1] = Span(merged[-1].start, span.end, merged[-1].kind)
            continue
        merged.append(span)
    return tuple(merged)


def _overlaps(span: Span, ranges: list[tuple[int, int]]) -> bool:
    """Whether the span overlaps any of the sorted, non-overlapping ranges."""
    index = bisect.bisect_left(ranges, (span.end,))
    return index > 0 and ranges[index - 1][1] > span.start


def _name_words(name: str) -> list[str]:
    words = [re.sub(r"['’]s$", "", w) for w in _NAME_WORD.findall(name)]
    return [w for w in words if w.casefold() not in _NOT_A_NAME]


class _Names:
    """The full names found in one cell, so a lone first or last name takes its full name's token."""

    def __init__(self):
        self._full: dict[tuple[str, ...], str] = {}  # the name's words in lower case -> the name as first found
        self._parts: dict[str, tuple[str, ...] | None] = {}  # a word in lower case -> its full name; None when two share it
        self._pattern: re.Pattern | None = None

    def add(self, name: str) -> None:
        words = _name_words(name)
        if len(words) < 2:
            return
        full = tuple(w.casefold() for w in words)
        self._full.setdefault(full, name)
        for word in full:
            self._parts[word] = full if self._parts.get(word, full) == full else None
        self._pattern = None

    def value(self, name: str) -> str:
        """What a PERSON token is made from: a lone first or last name of one full name gives that full name."""
        words = _name_words(name)
        if len(words) == 1:
            full = self._parts.get(words[0].casefold())
            if full:
                return self._full[full]
        return name

    def mentions(self, text: str) -> list[Span]:
        """Where a word of a full name stands in text, whether Presidio found it there or not.

        A word is matched in any casing ("ines" after "Ines Weber"), except a common word such as
        "will" or "may", which is matched only as the name spells it.
        """
        if not self._full:
            # No full name was found, as always with the fixed patterns. chatnames needs Presidio
            # and spaCy, which a plain install lacks, so it is imported only when a name is.
            return []
        if self._pattern is None:
            from .chatnames import NOT_A_NAME

            words = {w for name in self._full.values() for w in _name_words(name) if len(w) > 1}
            alternatives = [
                re.escape(w) if w.casefold() in NOT_A_NAME else f"(?i:{re.escape(w)})"
                for w in sorted(words, key=len, reverse=True)
                if w.casefold() not in NOT_A_NAME or w[0].isupper()
            ]
            self._pattern = re.compile(rf"(?<!\w)(?:{'|'.join(alternatives) or '(?!)'})(?!\w)")
        return [Span(m.start(), m.end(), "PERSON") for m in self._pattern.finditer(text)]


@dataclass(frozen=True)
class _JsonNumber:
    literal: str


def _not_json(_constant: str):
    raise ValueError("not a JSON number")


class _DuplicateJson(Exception):
    pass


def _load_native_json(text: str, *, reject_duplicates: bool = False):
    # Let the decoder validate each number's spelling, then keep that spelling rather than a float.
    duplicate = False

    def pairs(items):
        nonlocal duplicate
        result = dict(items)
        duplicate |= len(result) != len(items)
        return result

    value = json.loads(
        text, parse_int=_JsonNumber, parse_float=_JsonNumber, parse_constant=_not_json,
        object_pairs_hook=pairs if reject_duplicates else None,
    )
    if duplicate:
        raise _DuplicateJson
    return value


def _dump_native_json(value) -> str:
    if isinstance(value, _JsonNumber):
        return value.literal
    if isinstance(value, (list, dict)):
        mapping = isinstance(value, dict)
        parts = ["{" if mapping else "["]
        for index, item in enumerate(value):
            if index:
                parts.append(", ")
            if mapping:
                parts.extend((_dump_native_json(item), ": "))
                item = value[item]
            parts.append(_dump_native_json(item))
        parts.append("}" if mapping else "]")
        return join_stand_in_text(parts)
    return stand_in_json(value)


JSON_WITHHELD = json.dumps("[withheld: could not clean the native JSON document]")
CELL_WITHHELD = "[withheld: unsupported or unreadable cell]"


def _json_container(text: str, *, exact: bool = False, reject_duplicates: bool = False, quoted: bool = False):
    """The object, array or allowed quoted string a text holds as JSON, or None."""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[", '"') if quoted else ("{", "[")):
        return None
    try:
        parsed = _load_native_json(text, reject_duplicates=reject_duplicates) if exact else json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) or (quoted and isinstance(parsed, str)) else None


def _is_secret_field(key) -> bool:
    return isinstance(key, str) and key.strip().lower().replace("-", "_") in SECRET_FIELDS


def _text_size(value) -> int:
    """Characters of text in a cell, counting nested values and dict keys."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, (list, tuple)):
        return sum(_text_size(v) for v in value)
    if isinstance(value, dict):
        return sum(_text_size(k) + _text_size(v) for k, v in value.items())
    return 0


# What a ``keyed`` hook returns to have a field's value walked like any other value.
WALK_ON = object()


def walk(value, clean, keyed=None, *, every_key: bool = False, keep_key=None, dump=None, suffix=None, keep_field=None):
    """``value`` with each string in it passed through ``clean(text, secret)``.

    Lists, tuples and dicts are walked, and a string that holds a JSON object or array is
    parsed and walked too, such as a tool call's arguments. Inside JSON a key that looks like
    a field name is kept and any other key, such as a person's name used as a key, is cleaned;
    with ``every_key`` every key is cleaned, as an ID shaped like a field name can be a key. A
    key ``keep_key(key)`` accepts is kept in either case, in a dict cell too. A key that cleans
    to the same text as another is numbered rather than dropped. A secret field's whole string
    value is cleaned as a secret. ``keyed(key, value)``, when given, sees each field first, by
    its stored key, and returns its value, or WALK_ON. ``dump`` and ``suffix`` can preserve
    span information when JSON is written or a colliding key is numbered.
    """
    hook = None if keyed is None else lambda key, value, walk_value: keyed(key, value)
    return _Walk(clean, hook, every_key, keep_key, False, dump, suffix, keep_field=keep_field).cell(value)


_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def holds_json(text: str) -> bool:
    """Whether cleaning reads a text cell as a JSON object or array, string by string."""
    return _json_container(text) is not None


def json_texts(text: str) -> tuple[list[str], bool]:
    """What cleaning reads in a JSON cell: the texts it runs the finder on, each string and each
    key that is not a field name on its own, and whether a secret field holds a value, which it
    replaces whole.

    A document the value scan cut short no longer parses; its complete strings before the cut
    are read instead, keys among them. The finder misses a name inside a whole document's
    quotes and braces that it finds in the string alone.
    """
    value = text
    if _json_container(text) is None and text.lstrip().startswith(("{", "[")):
        value = []
        for literal in _JSON_STRING.findall(text):
            try:
                value.append(json.loads(literal))
            except ValueError:
                continue
    texts: list[str] = []
    secret = False

    def collect(found: str, is_secret: bool) -> str:
        nonlocal secret
        if is_secret:
            secret = True
        else:
            texts.append(found)
        return found

    walk(value, collect)
    return texts, secret


def _entries(pairs, suffix) -> dict:
    out: dict = {}
    for key, value in pairs:
        unique, number = key, 2
        while unique in out:
            unique, number = suffix(key, f" ({number})"), number + 1
        out[unique] = value
    return out


class _Walk:
    def __init__(self, clean, keyed, every_key: bool, keep_key, normalize_json: bool, dump=None, suffix=None, *, preserve_json=False, keep_field=None):
        self.clean = clean
        self.keyed = keyed
        self.every_key = every_key
        self.keep_key = keep_key
        self.keep_field = keep_field
        self.field_path = []
        self.normalize_json = normalize_json
        self.preserve_json = preserve_json
        self.dump = dump or (lambda value: json.dumps(value, ensure_ascii=False))
        self.suffix = suffix or (lambda key, tail: f"{key}{tail}")

    def kept(self, key) -> bool:
        return self.keep_key is not None and isinstance(key, str) and bool(self.keep_key(key))

    def cell(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (list, tuple)):
            return type(value)(self.cell(v) for v in value)
        if isinstance(value, dict):
            return _entries(
                ((k if self.kept(k) else self.cell(k), self.field(k, v, self.cell, value)) for k, v in value.items()), self.suffix
            )
        return value

    def text(self, text: str) -> str:
        parsed = _json_container(text, exact=self.normalize_json, reject_duplicates=self.preserve_json, quoted=self.preserve_json)
        if parsed is None:
            return self.clean(text, False)
        return self.finish_json(text, parsed, self.parsed(parsed))

    def finish_json(self, text, parsed, cleaned):
        if self.normalize_json:
            rendered = _dump_native_json(cleaned)
            if self.preserve_json:
                rendered.encode("utf-8")
            return text if self.preserve_json and cleaned == parsed else rendered
        # Unchanged JSON keeps its own spacing; changed JSON is written again, still valid JSON.
        return text if cleaned == parsed else self.dump(cleaned)

    def parsed(self, value):
        if isinstance(value, str):
            return self.text(value)  # JSON inside a string, such as a tool call's arguments
        if isinstance(value, list):
            return [self.parsed(v) for v in value]
        if isinstance(value, dict):
            return _entries(
                (
                    (
                        k if (not self.every_key and _FIELD_NAME.fullmatch(k)) or self.kept(k)
                        else self.text(k) if self.preserve_json else self.clean(k, False),
                        self.field(k, v, self.parsed, value),
                    )
                    for k, v in value.items()
                ),
                self.suffix,
            )
        return value

    def field(self, key, value, walk_value, parent):
        if self.keep_field and self.keep_field(parent, key, value, self.field_path):
            return value
        if self.keyed is not None:
            found = self.keyed(key, value, walk_value)
            if found is not WALK_ON:
                return found
        if _is_secret_field(key) and isinstance(value, str) and value.strip():
            return self.clean(value, True)
        if not self.keep_field:
            return walk_value(value)
        self.field_path.append(key)
        try:
            return walk_value(value)
        finally:
            self.field_path.pop()


class Cleaner:
    """Replaces personal data inside text cells with tokens from the server's key."""

    def __init__(self, key: TokenKey, detector: _Finder):
        self.key = key
        self.detector = detector
        # Keyed by a hash so the raw text is not kept after the query that read it.
        self._cache: OrderedDict[bytes, tuple[Span, ...]] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def finds_names(self) -> bool:
        return finds_names(self.detector)

    def clean_text(self, text: str, mark: str | None = None) -> str:
        return self.clean_value(text, mark)

    def clean_value(self, value, mark: str | None = None, *, json_keys: bool = False, content_policy: bool = False):
        """A cell with its text, nested text and JSON cleaned; a cell over MAX_CELL_CHARS is withheld whole.

        The cell is read twice: first to find every full name in it, then to replace, so a lone
        first or last name anywhere in the cell takes the token of its full name. With ``mark``,
        each value found becomes the mark instead of its token.
        """
        def supported(item):
            if item is None or isinstance(item, (str, bool, int, float, Decimal, _JsonNumber)):
                return True
            if isinstance(item, (list, tuple)):
                return all(supported(v) for v in item)
            if isinstance(item, dict):
                return all(isinstance(k, str) and supported(v) for k, v in item.items())
            return False

        def check_encoding(item):
            if isinstance(item, str):
                item.encode("utf-8")
            elif isinstance(item, (list, tuple)):
                for child in item:
                    check_encoding(child)
            elif isinstance(item, dict):
                for key, child in item.items():
                    check_encoding(key)
                    check_encoding(child)

        try:
            if content_policy and not json_keys and not supported(value):
                return CELL_WITHHELD
            if _text_size(value) > MAX_CELL_CHARS:
                return json.dumps(WITHHELD) if json_keys else WITHHELD
        except RecursionError:
            if not content_policy:
                raise
            return JSON_WITHHELD if json_keys else CELL_WITHHELD
        if json_keys:
            if value is None:  # SQL NULL, distinct from a native JSON null
                return None
            try:
                if isinstance(value, bytes):
                    value = value.decode("utf-8")
                    if len(value) > MAX_CELL_CHARS:
                        return json.dumps(WITHHELD)
                if not isinstance(value, str):
                    return JSON_WITHHELD
                value = _load_native_json(value, reject_duplicates=content_policy)
            except (ValueError, RecursionError, _DuplicateJson):
                return JSON_WITHHELD
        names = _Names()
        found: dict[str, tuple[Span, ...]] = {}

        def collect(text: str, secret: bool) -> str:
            if not secret and text not in found:
                found[text] = self._spans(text)
                for span in found[text]:
                    if span.kind == "PERSON":
                        names.add(text[span.start : span.end])
            return text

        def replace(text: str, secret: bool) -> str:
            if secret:
                if mark is not None:
                    return mark
                # Only this newly issued replacement is trusted by output inspection.
                token = self.key.token("SECRET", text)
                return StandInText(token, [(0, len(token), token)])
            return self._replace(text, found[text], names, mark)

        def named_value(value, kind: str, walk_value):
            if isinstance(value, (list, tuple)):
                return type(value)(named_value(item, kind, walk_value) for item in value)
            if isinstance(value, dict):
                return walk_value(value)
            if value is None or isinstance(value, bool):
                return value
            if content_policy and isinstance(value, str):
                parsed = _json_container(value, exact=True, reject_duplicates=True, quoted=True)
                if isinstance(parsed, (list, str)):
                    cleaned = named_value(parsed, kind, replacement.parsed)
                    return replacement.finish_json(value, parsed, cleaned)
                if parsed is not None:
                    return replacement.finish_json(value, parsed, replacement.parsed(parsed))
            text = value.literal if isinstance(value, _JsonNumber) else str(value)
            if not text.strip() or TOKEN_PATTERN.fullmatch(text):
                return value
            return self.key.token(kind, text) if mark is None else mark

        def keyed(key, value, walk_value):
            kind = kind_for_name(key) if isinstance(key, str) else None
            return named_value(value, kind, walk_value) if kind and not isinstance(value, dict) else WALK_ON

        if not json_keys and not content_policy:
            walk(value, collect)
            return walk(value, replace, dump=stand_in_json)
        try:
            collector = _Walk(collect, None, content_policy, None, True, preserve_json=content_policy)
            replacement = _Walk(replace, keyed, content_policy, None, True, preserve_json=content_policy)
            if not json_keys:
                collector.cell(value)
                cleaned = replacement.cell(value)
                check_encoding(cleaned)
                return cleaned
            collector.parsed(value)
            cleaned = _dump_native_json(replacement.parsed(value))
            cleaned.encode("utf-8")  # A database may store an unpaired surrogate in a JSON escape.
            return cleaned
        except (UnicodeError, RecursionError, _DuplicateJson):
            return JSON_WITHHELD if json_keys else CELL_WITHHELD

    def clean(
        self,
        result: Result,
        only: frozenset[int] | None = None,
        *,
        mark: str | None = None,
        mark_at: frozenset[int] | None = frozenset(),
        json_keys_at: frozenset[int] = frozenset(),
        content_policy: bool = False,
    ) -> Result:
        """Clean every column, or only the columns at the positions in ``only``. At the positions
        in ``mark_at``, each value found becomes ``mark``. At the positions in ``json_keys_at``,
        native JSON fields also follow the column name rules."""
        rows = [
            tuple(
                self.clean_value(
                    v, mark if mark_at is None or i in mark_at else None, json_keys=i in json_keys_at,
                    content_policy=content_policy,
                ) if only is None or i in only else v
                for i, v in enumerate(row)
            )
            for row in result.rows
        ]
        return dataclasses.replace(result, rows=rows)

    def _spans(self, text: str) -> tuple[Span, ...]:
        if not text.strip():
            return ()
        digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
        with self._lock:
            spans = self._cache.get(digest)
            if spans is not None:
                self._cache.move_to_end(digest)
                return spans
        spans = self._find(text)
        with self._lock:
            self._cache[digest] = spans
            if len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return spans

    def _find(self, text: str) -> tuple[Span, ...]:
        found: list[Span] = []
        for kind, pattern in _PATTERNS:
            for match in pattern.finditer(text):
                start, end = match.span("v") if "v" in pattern.groupindex else match.span()
                found.append(Span(start, end, kind))
        if isinstance(self.detector, Detector):
            found.extend(self.detector._cleaning_spans(text))
        else:
            found.extend(_chunked_spans(text, self.detector.spans))
        for match in _NAME_FIELD.finditer(text):
            value = match["name"].rstrip()
            if value and value.casefold() not in {"none", "null", "n/a", "なし", "未設定"}:
                start = match.start("name")
                found.append(Span(start, start + len(value), "PERSON"))
        contextual = contextual_spans(text, emails=(span for span in found if span.kind == "EMAIL"))
        if contextual:
            # A wide hit can sweep up a cue, as when an address recognizer treats an MRN as a ZIP.
            # Keep secrets whole even when a cue looks like part of one.
            found = [span for span in found if span.kind in {"SECRET", "URL"}] + _outside_ranges(
                (span for span in found if span.kind not in {"SECRET", "URL"}), text, [cue for cue, _ in contextual]
            )
            found.extend(span for _, span in contextual)
        return preserve_labels(text, _merge(notification(text, notice_spans(text, found), Span), text))

    def _replace(self, text: str, spans: tuple[Span, ...], names: _Names, mark: str | None = None) -> str:
        taken = [(s.start, s.end) for s in spans]
        protected = sorted(taken + [m.span() for m in TOKEN_IN_TEXT.finditer(text)])
        alone = [s for s in names.mentions(text) if not _overlaps(s, protected)]
        out, last = [], 0
        for span in sorted(spans + tuple(alone), key=lambda s: s.start):
            value = text[span.start : span.end]
            if span.kind == "PERSON":
                value = names.value(value)
            out.append(text[last : span.start])
            out.append(self.key.token(span.kind, value) if mark is None else mark)
            last = span.end
        out.append(text[last:])
        return "".join(out)

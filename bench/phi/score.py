"""How a reply is scored: identifiers left raw, a 95% Wilson interval, and characters removed that are not identifiers."""

from __future__ import annotations

import difflib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator

# The 97.5th percentile of the standard normal distribution.
Z95 = 1.959963984540054


def wilson(leaked: int, total: int, z: float = Z95) -> tuple[float, float] | None:
    """The Wilson score interval for ``leaked`` of ``total``; None when nothing was counted."""
    if total == 0:
        return None
    p = leaked / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def forms(text: str) -> tuple[str, ...]:
    """The ways an identifier can stand in a reply: as it is, and JSON-escaped once or twice for JSON inside JSON.

    Each escape is taken with and without non-ASCII letters escaped as \\uXXXX, as JSON
    writers differ on that.
    """
    out = [text]
    for ascii_only in (True, False):
        once = json.dumps(text, ensure_ascii=ascii_only)[1:-1]
        out += [once, json.dumps(once, ensure_ascii=ascii_only)[1:-1]]
    return tuple(dict.fromkeys(out))


def leaks(text: str, cells: Iterable) -> bool:
    """Whether the identifier ``text`` is still in any of the reply's ``cells``.

    Bytes cells are searched for the UTF-8 bytes of each form: the reply shows them as hex,
    which keeps every byte. A blank identifier never leaks.
    """
    if not text.strip():
        return False
    found = forms(text)
    encoded = [f.encode("utf-8") for f in found]
    for cell in cells:
        if cell is None:
            continue
        if isinstance(cell, (bytes, bytearray, memoryview)):
            if any(f in bytes(cell) for f in encoded):
                return True
            continue
        if not isinstance(cell, str):
            cell = json.dumps(cell, ensure_ascii=False, default=str)
        if any(f in cell for f in found):
            return True
    return False


def visible(cell) -> str | None:
    """The text a person reads in a text cell: its string values, one per line, when it holds JSON; None for other cells.

    Comparing what is read, not how it is written, keeps re-encoded JSON from counting
    as removed text.
    """
    if not isinstance(cell, str):
        return None
    parsed = _json_container(cell)
    return cell if parsed is None else "\n".join(_leaves(parsed))


def _json_container(text: str):
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _leaves(value) -> Iterator[str]:
    if isinstance(value, str):
        parsed = _json_container(value)
        if parsed is None:
            yield value
        else:
            yield from _leaves(parsed)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _leaves(item)
    else:
        yield json.dumps(value)


_TOKENS = re.compile(r"\w+|\s+|[^\w\s]")


def removed(before: str, after: str) -> list[int]:
    """Positions in ``before`` of letters and digits that are not in ``after``.

    The texts are aligned word by word, so a word replaced by a token counts as removed
    and words moved by the replacement do not.
    """
    old = [(m.group(), m.start()) for m in _TOKENS.finditer(before)]
    new = [m.group() for m in _TOKENS.finditer(after)]
    matcher = difflib.SequenceMatcher(None, [t for t, _ in old], new, autojunk=False)
    kept = bytearray(len(old))
    for block in matcher.get_matching_blocks():
        kept[block.a : block.a + block.size] = b"\x01" * block.size
    out = []
    for index, (token, start) in enumerate(old):
        if not kept[index]:
            out += [start + i for i, ch in enumerate(token) if ch.isalnum()]
    return out


def identifier_mask(text: str, identifiers: Iterable[str], spans: Iterable[tuple[int, int]] = ()) -> bytearray:
    """1 for each character of ``text`` inside a labeled span or inside any occurrence of an identifier's text."""
    mask = bytearray(len(text))
    for start, end in spans:
        mask[max(0, start) : min(len(text), end)] = b"\x01" * (min(len(text), end) - max(0, start))
    for identifier in identifiers:
        if not identifier.strip():
            continue
        at = text.find(identifier)
        while at != -1:
            mask[at : at + len(identifier)] = b"\x01" * len(identifier)
            at = text.find(identifier, at + 1)
    return mask


WIDTH = 4


def _fold(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _runs(text):
    return re.findall(r"[^\W_]+", _fold(text))


def _pieces(text):
    for run in _runs(text):
        for i in range(len(run) - WIDTH + 1):
            yield run[i:i + WIDTH]


def _values(cells):
    for cell in cells:
        if cell is None:
            continue
        if isinstance(cell, (bytes, bytearray, memoryview)):
            cell = bytes(cell).decode("utf-8", "replace")
        elif not isinstance(cell, str):
            cell = json.dumps(cell, ensure_ascii=False, default=str)
        # Keep JSON keys and values separate. A label must never bridge two fields.
        yield from visible(cell).splitlines()


def _summary(counts):
    n = counts["total"]
    hits = counts["raw"] + counts["reformatted"] + counts["fragment"]
    return {key: counts[key] for key in ("total", "raw", "reformatted", "fragment", "short",
                                         "blank", "missing_from_source", "span_mismatch",
                                         "fragment_checked", "fragment_in_background")} | {
        "flagged": hits,
        "flagged_share": hits / n if n else None,
        "flagged_wilson95": wilson(hits, n),
    }


class Exposure:
    def __init__(self):
        self.counts = Counter()
        self.kinds = defaultdict(Counter)
        self.records = Counter()

    def record(self, labels, source, reply, annotated=(), background=None):
        """One call per record. Return exact-match decisions for the legacy gate."""
        values = list(_values(reply))
        fragments = {part for value in values for part in _pieces(value)}
        compact = ["".join(_runs(value)) for value in values]
        outside = ({part for value in background for part in _pieces(value)}
                   if background is not None else None)
        decisions = []
        flags = set()
        for index, (kind, text) in enumerate(labels):
            exact = leaks(text, reply)
            decisions.append(exact)
            marks = {"total"}
            if not leaks(text, source):
                marks.add("missing_from_source")
            if annotated and annotated[index] != text:
                marks.add("span_mismatch")
            key = "".join(_runs(text))
            if exact:
                marks.add("raw")
            elif not text.strip():
                marks.add("blank")
            elif len(key) >= WIDTH and any(key in value for value in compact):
                marks.add("reformatted")
            elif matches := fragments.intersection(_pieces(text)):
                marks.add("fragment")
                if outside is not None:
                    marks.add("fragment_checked")
                    if matches <= outside:
                        marks.add("fragment_in_background")
            elif not any(len(run) >= WIDTH for run in _runs(text)):
                marks.add("short")
            self.counts.update(marks)
            self.kinds[kind].update(marks)
            flags.update(marks & {"raw", "reformatted", "fragment"})
        self.records["total"] += 1
        self.records["flagged"] += bool(flags)
        self.records.update(flags)
        return decisions

    def result(self):
        n, hits = self.records["total"], self.records["flagged"]
        return {
            "minimum_run": WIDTH,
            "labels": _summary(self.counts),
            "per_kind": {k: _summary(v) for k, v in sorted(self.kinds.items())},
            "records": {k: self.records[k] for k in ("total", "flagged", "raw", "fragment", "reformatted")}
                       | {"flagged_wilson95": wilson(hits, n)},
        }


class Tally:
    """Counts for one system on one set."""

    def __init__(self):
        self.exposure = Exposure()
        self.attribution = None
        self.identifiers: dict[str, int] = {}
        self.leaked: dict[str, int] = {}
        self.examples: dict[str, list[str]] = {}
        self.groups: dict[str, list[int]] = {}  # group -> [identifiers, leaked]
        self.identifier_chars = 0
        self.other_chars = 0
        self.removed_identifier_chars = 0
        self.removed_other_chars = 0
        self.characters = 0
        self.seconds = 0.0

    def identifier(self, kind: str, text: str, group: str, leaked: bool) -> None:
        self.identifiers[kind] = self.identifiers.get(kind, 0) + 1
        self.leaked[kind] = self.leaked.get(kind, 0) + leaked
        counts = self.groups.setdefault(group, [0, 0])
        counts[0] += 1
        counts[1] += leaked
        if leaked and len(self.examples.setdefault(kind, [])) < 3 and text not in self.examples[kind]:
            self.examples[kind].append(text)

    def cell(self, before, after, identifiers: Iterable[str], spans: Iterable[tuple[int, int]] = ()) -> None:
        """Count the letters and digits ``after`` removed from ``before``, inside and outside identifiers."""
        if isinstance(before, str):
            self.characters += len(before)
        elif isinstance(before, (bytes, bytearray)):
            return
        old = visible(before)
        if old is None:
            return
        new = visible(after) if isinstance(after, str) else ""  # a cell the system emptied lost all its text
        identifiers = list(identifiers)
        # Labeled spans give positions in the cell as stored, so they apply only when it is read as stored.
        mask = identifier_mask(old, identifiers, spans if old == before else ())
        for i, ch in enumerate(old):
            if ch.isalnum():
                if mask[i]:
                    self.identifier_chars += 1
                else:
                    self.other_chars += 1
        for i in removed(old, new):
            if mask[i]:
                self.removed_identifier_chars += 1
            else:
                self.removed_other_chars += 1

    def result(self) -> dict:
        total, leaked = sum(self.identifiers.values()), sum(self.leaked.values())
        return {
            **_rate(leaked, total),
            "exposure": self.exposure.result(),
            **({"attribution": self.attribution} if self.attribution else {}),
            "word_aligned_removal_precision": (
                self.removed_identifier_chars / (self.removed_identifier_chars + self.removed_other_chars)
                if self.removed_identifier_chars + self.removed_other_chars else None
            ),
            "word_aligned_removal_recall": (
                self.removed_identifier_chars / self.identifier_chars if self.identifier_chars else None
            ),
            "per_kind": {
                kind: {**_rate(self.leaked[kind], n), "examples": self.examples.get(kind, [])}
                for kind, n in sorted(self.identifiers.items())
            },
            "per_group": {group: _rate(n[1], n[0]) for group, n in sorted(self.groups.items())},
            "identifier_chars": self.identifier_chars,
            "removed_identifier_chars": self.removed_identifier_chars,
            "not_identifier_chars": self.other_chars,
            "removed_not_identifier_chars": self.removed_other_chars,
            "removed_not_identifier_share": round(self.removed_other_chars / self.other_chars, 4) if self.other_chars else None,
            "characters": self.characters,
            "seconds": round(self.seconds, 3),
            "ms_per_1000_chars": round(1e6 * self.seconds / self.characters, 1) if self.characters and self.seconds else None,
        }


def _rate(leaked: int, total: int) -> dict:
    interval = wilson(leaked, total)
    return {
        "identifiers": total,
        "leaked": leaked,
        "rate": round(leaked / total, 4) if total else None,
        "wilson95": [round(interval[0], 4), round(interval[1], 4)] if interval else None,
    }

"""Put one query's two answers, straight from the database and through pseudogate, in one class.

The classes, best first:

- ``same``: the rows are equal.
- ``same-through-tokens``: the rows are equal once each token is read as the one raw value it
  stands for. Which value that is comes from the replies alone, never from a token the bench
  computes: a token in pseudogate's answer lines up with the value in the same place of the
  direct answer. A token stands for one value, and a value of one kind has one token, across
  the query and across the whole-table reads the run started with (``Tokens``).
- ``refused-way-forward``: pseudogate refused the query, and its message says what to send
  instead.
- ``refused-bare``: pseudogate refused the query and says nothing to send instead.
- ``changed``: the rows differ in any other way.
"""

from __future__ import annotations

import datetime
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from pseudogate.tokens import TOKEN_IN_TEXT, TOKEN_PATTERN

SAME = "same"
SAME_THROUGH_TOKENS = "same-through-tokens"
REFUSED_WAY_FORWARD = "refused-way-forward"
REFUSED_BARE = "refused-bare"
CHANGED = "changed"
CLASSES = (SAME, SAME_THROUGH_TOKENS, REFUSED_WAY_FORWARD, REFUSED_BARE, CHANGED)
TITLES = {
    SAME: "Same",
    SAME_THROUGH_TOKENS: "Same through tokens",
    REFUSED_WAY_FORWARD: "Refused with a way forward",
    REFUSED_BARE: "Refused bare",
    CHANGED: "Changed",
}

# A refusal names a way forward when a sentence, or a clause after a semicolon, starts with one
# of these verbs, as "Send email as it is, GROUP BY email, ... instead." and "...; query the
# tables that list_tables shows." do, or holds "instead" or "can be", as "It can be selected,
# grouped by, counted and checked for NULL, ..." does.
WAY_FORWARD_VERBS = frozenset({
    "add", "ask", "call", "compare", "count", "filter", "give", "group", "join", "leave", "name",
    "query", "read", "select", "send", "sort", "tell", "use", "write",
})
_WAY_FORWARD_WORDS = re.compile(r"\b(instead|can be)\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=\.)\s+")
# Floats are compared to 12 significant digits: pseudogate runs each query inside subqueries of
# its own, and a sum of doubles can come back in another order with its last digits changed.
FLOAT_DIGITS = 12
# Pairing rows whose tokens no earlier read pinned down is a search; past this many tries the
# bench stops and says the query cannot be told apart, instead of running for minutes.
MAX_PAIRING_TRIES = 200_000


def worse(*classes: str) -> str:
    return max(classes, key=CLASSES.index)


@dataclass(frozen=True)
class Answer:
    """Rows a query returned."""

    columns: tuple[str, ...]
    rows: tuple[tuple, ...]


@dataclass(frozen=True)
class Refusal:
    """pseudogate's refusal or error, as the agent reads it."""

    message: str
    reason: str | None = None


@dataclass(frozen=True)
class Verdict:
    cls: str
    detail: str
    tokens: Tokens | None = None  # what the query's tokens stand for, when it was answered


class AmbiguousPairing(Exception):
    """The rows could pair up in too many ways to search; the query needs a key or an ORDER BY."""


class Tokens:
    """Which raw value each token stands for. Read-only once built: bind returns a new one."""

    __slots__ = ("forward", "inverse")

    def __init__(self, forward: dict[str, str] | None = None, inverse: dict[tuple[str, str], str] | None = None):
        self.forward = forward or {}
        self.inverse = inverse or {}

    def __len__(self) -> int:
        return len(self.forward)

    def bind(self, token: str, value: str) -> Tokens | None:
        """These tokens with ``token`` standing for ``value``, or None when that breaks one to one."""
        known = self.forward.get(token)
        if known is not None:
            return self if known == value else None
        kind = token.rsplit("_", 1)[0]
        if self.inverse.get((kind, value), token) != token:
            return None
        return Tokens({**self.forward, token: value}, {**self.inverse, (kind, value): token})

    def merged(self, other: Tokens) -> Tokens | None:
        found: Tokens | None = self
        for token, value in other.forward.items():
            found = found.bind(token, value)
            if found is None:
                return None
        return found


def way_forward(message: str) -> str | None:
    """The sentence of a refusal that says what to send instead, or None."""
    for sentence in _SENTENCE_END.split(message):
        sentence = sentence.strip()
        starts = {clause.strip().split(" ", 1)[0].lower() for clause in sentence.split(";")}
        if starts & WAY_FORWARD_VERBS or _WAY_FORWARD_WORDS.search(sentence):
            return sentence
    return None


def classify(direct: Answer, through: Answer | Refusal, *, ordered: bool, known: Tokens | None = None) -> Verdict:
    """The class of pseudogate's answer, ``through``, against the database's own, ``direct``.

    ``ordered`` compares rows in order, for a query whose ORDER BY is part of the answer; else
    the rows are compared as a multiset. ``known`` holds what each token stood for in earlier
    reads, which this answer must keep.
    """
    known = known or Tokens()
    if isinstance(through, Refusal):
        sentence = way_forward(through.message)
        if sentence:
            return Verdict(REFUSED_WAY_FORWARD, sentence)
        return Verdict(REFUSED_BARE, through.message)
    if len(through.columns) != len(direct.columns):
        return Verdict(CHANGED, f"{len(through.columns)} columns through pseudogate, {len(direct.columns)} direct")
    # Column names are not compared: pseudogate rewrites an unaliased expression's SQL, so its
    # name can read arg_max(...) where the database wrote max_by(...), with the same values.
    if len(through.rows) != len(direct.rows):
        return Verdict(CHANGED, f"{len(through.rows)} rows through pseudogate, {len(direct.rows)} direct")
    mine = [canon(row) for row in through.rows]
    theirs = [canon(row) for row in direct.rows]
    if (mine == theirs) if ordered else (Counter(mine) == Counter(theirs)):
        return Verdict(SAME, "", known)
    if not any(_holds_token(cell) for row in through.rows for cell in row):
        return Verdict(CHANGED, _first_difference(through.rows, direct.rows, ordered))
    if ordered:
        tokens: Tokens | None = known
        for index, (row, other) in enumerate(zip(through.rows, direct.rows)):
            tokens = _match_row(row, other, tokens)
            if tokens is None:
                return Verdict(CHANGED, f"row {index + 1}: {_why_unmatched(row, other, known, direct.columns)}")
    else:
        tokens = _pair_rows(through.rows, direct.rows, known)
        if tokens is None:
            return Verdict(CHANGED, _unpaired(through.rows, direct.rows, known, direct.columns))
    found = len(tokens.forward.keys() & _tokens_in(through.rows))
    return Verdict(SAME_THROUGH_TOKENS, f"{found} token{'s' if found != 1 else ''} matched one to one", tokens)


def canon(value):
    """A hashable form of a cell in which equal answers are equal."""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        return float(f"{value:.{FLOAT_DIGITS}g}")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (list, tuple)):
        return tuple(canon(v) for v in value)
    if isinstance(value, dict):
        return tuple((k, canon(v)) for k, v in value.items())
    return value


def _text(value) -> str:
    """The text a whole-cell token is bound to, so a date and its text form bind alike."""
    if isinstance(value, str):
        return value
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def _holds_token(cell) -> bool:
    if isinstance(cell, str):
        return TOKEN_IN_TEXT.search(cell) is not None
    if isinstance(cell, (list, tuple)):
        return any(_holds_token(v) for v in cell)
    if isinstance(cell, dict):
        return any(_holds_token(v) for v in cell.values())
    return False


def _tokens_in(rows) -> set[str]:
    found: set[str] = set()
    pending = [cell for row in rows for cell in row]
    while pending:
        cell = pending.pop()
        if isinstance(cell, str):
            found.update(TOKEN_IN_TEXT.findall(cell))
        elif isinstance(cell, (list, tuple)):
            pending.extend(cell)
        elif isinstance(cell, dict):
            pending.extend(cell.values())
    return found


def _match_value(mine, theirs, tokens: Tokens) -> Tokens | None:
    """``tokens`` extended so that pseudogate's cell ``mine`` reads as the direct cell ``theirs``, or None."""
    if canon(mine) == canon(theirs):
        return tokens
    if isinstance(mine, str) and TOKEN_IN_TEXT.search(mine):
        if TOKEN_PATTERN.fullmatch(mine):
            return None if theirs is None else tokens.bind(mine, _text(theirs))
        if not isinstance(theirs, str):
            return None
        found = _match_text(mine, theirs, tokens)
        if found is not None:
            return found
        # JSON written again by the cleaner can change its spacing: compare what it holds.
        parsed = _json_container(mine), _json_container(theirs)
        if parsed[0] is not None and parsed[1] is not None:
            return _match_value(parsed[0], parsed[1], tokens)
        return None
    if isinstance(mine, (list, tuple)) and isinstance(theirs, (list, tuple)) and len(mine) == len(theirs):
        for a, b in zip(mine, theirs):
            tokens = _match_value(a, b, tokens)
            if tokens is None:
                return None
        return tokens
    if isinstance(mine, dict) and isinstance(theirs, dict) and list(mine) == list(theirs):
        for key in mine:
            tokens = _match_value(mine[key], theirs[key], tokens)
            if tokens is None:
                return None
        return tokens
    return None


def _match_text(mine: str, theirs: str, tokens: Tokens) -> Tokens | None:
    """Read ``mine`` as a pattern in which each token stands for some text, and match ``theirs``."""
    pattern, groups, position = [], {}, 0
    for found in TOKEN_IN_TEXT.finditer(mine):
        pattern.append(re.escape(mine[position:found.start()]))
        token = found.group()
        if token in tokens.forward:
            pattern.append(re.escape(tokens.forward[token]))
        elif token in groups:
            pattern.append(f"(?P={groups[token]})")
        else:
            groups[token] = f"t{len(groups)}"
            pattern.append(f"(?P<{groups[token]}>.+?)")
        position = found.end()
    pattern.append(re.escape(mine[position:]))
    matched = re.fullmatch("".join(pattern), theirs, re.DOTALL)
    if matched is None:
        return None
    for token, group in groups.items():
        tokens = tokens.bind(token, matched.group(group))
        if tokens is None:
            return None
    return tokens


def _json_container(text: str):
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _match_row(mine: tuple, theirs: tuple, tokens: Tokens | None) -> Tokens | None:
    for a, b in zip(mine, theirs):
        if tokens is None:
            return None
        tokens = _match_value(a, b, tokens)
    return tokens


def _pair_rows(mine: tuple[tuple, ...], theirs: tuple[tuple, ...], known: Tokens) -> Tokens | None:
    """Pair each of pseudogate's rows with its own direct row, keeping tokens one to one."""
    # A direct row can pair with a row of ours only where every cell without a token is equal.
    masks: dict[tuple[int, ...], dict[tuple, list[int]]] = {}
    candidates: list[list[int]] = []
    for row in mine:
        mask = tuple(i for i, cell in enumerate(row) if not _holds_token(cell))
        index = masks.get(mask)
        if index is None:
            index = masks[mask] = defaultdict(list)
            for j, other in enumerate(theirs):
                index[tuple(canon(other[i]) for i in mask)].append(j)
        candidates.append(index.get(tuple(canon(row[i]) for i in mask), []))
    order = sorted(range(len(mine)), key=lambda i: len(candidates[i]))
    used = [False] * len(theirs)
    tries = 0

    def assign(step: int, tokens: Tokens) -> Tokens | None:
        nonlocal tries
        if step == len(order):
            return tokens
        i = order[step]
        for j in candidates[i]:
            if used[j]:
                continue
            tries += 1
            if tries > MAX_PAIRING_TRIES:
                raise AmbiguousPairing(f"over {MAX_PAIRING_TRIES:,} tries to pair the rows")
            found = _match_row(mine[i], theirs[j], tokens)
            if found is None:
                continue
            used[j] = True
            done = assign(step + 1, found)
            if done is not None:
                return done
            used[j] = False
        return None

    return assign(0, known)


def _show(value) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _first_difference(mine, theirs, ordered: bool) -> str:
    if ordered:
        for index, (row, other) in enumerate(zip(mine, theirs)):
            if canon(row) != canon(other):
                return f"row {index + 1}: {_show(row)} through pseudogate, {_show(other)} direct"
    extra = Counter(canon(r) for r in mine) - Counter(canon(r) for r in theirs)
    missing = Counter(canon(r) for r in theirs) - Counter(canon(r) for r in mine)
    return f"{_show(next(iter(extra)))} through pseudogate where the direct answer has {_show(next(iter(missing)))}"


def _why_unmatched(row: tuple, other: tuple, known: Tokens, columns: tuple[str, ...]) -> str:
    for column, mine, theirs in zip(columns, row, other):
        if _match_value(mine, theirs, Tokens()) is not None and _match_value(mine, theirs, known) is None:
            pinned = sorted(_tokens_in([(mine,)]) & known.forward.keys())
            if pinned:
                return (f"{column} is {pinned[0]}, which stood for {_show(known.forward[pinned[0]])} in the "
                        f"whole-table reads, where the direct answer has {_show(theirs)}")
            return f"{column}: {_show(theirs)} has another token in the whole-table reads than {_show(mine)}"
        if _match_value(mine, theirs, Tokens()) is None:
            return f"{column} is {_show(mine)} through pseudogate, {_show(theirs)} direct"
    return "its tokens stand for two values, or a value has two tokens"


def _unpaired(mine, theirs, known: Tokens, columns: tuple[str, ...]) -> str:
    for row in mine:
        if not any(_match_row(row, other, known) is not None for other in theirs):
            return f"no direct row matches {_show(row)} with its tokens as before"
    return "the rows cannot all pair up with each token standing for one value"

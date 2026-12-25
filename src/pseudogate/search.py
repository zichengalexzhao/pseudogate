"""The term check and the mask a keyword search on cleaned text goes through.

A search such as ``note ILIKE '%refund%'`` on a column cleaned as free text is matched in
pseudogate's process on the cleaned text, never in the database on the raw text. Two rules
keep a match from telling an agent more than reading the cleaned notes would:

- The term, the text between the pattern's % signs, is 1 to 3 words of letters, each on the
  bundled list of common English words (SCOWL size 50) or among the words the owner lists
  under ``search_words:``, or else exactly one whole token of a kind the server writes.
- Before a match, the mask replaces every word off that list, so a match reads only listed
  words and tokens: ``%ken%`` cannot match the "Kenji" a plain install leaves in a note. A term
  of words never matches inside a token, and a token term only a whole token.

A cleaner that finds no names, as on a plain install, leaves every name in the text. There a
word on the bundled first-name and surname lists is neither a term nor kept by the mask, even
when it is a common word such as grace, unless the owner listed it, and a PERSON token, which
such a cleaner never writes, is not a term.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from .fakes import names as data_lines
from .tokens import TOKEN_HEX_DIGITS, TOKEN_IN_TEXT, TOKEN_PATTERN

WORDS_FILE = "search_words.txt"
# The 1990 Census first names and 5,000 most common surnames, which PHI mode also reads, and
# the Social Security Administration's 1,000 most given names of each year.
NAME_FILES = ("first_names.txt", "last_names.txt", "popular_first_names.txt")
# Entries of those lists that are not names a note gives a person, so a server that finds no names
# still searches them: the Social Security Administration's placeholder records for a child not
# yet named, and English function words found only as rare entries of the Census first-name list.
# Function words that are also surnames or popular first names, such as do, her, oh, may and
# will, stay refused.
NOT_NAMES = frozenset(
    {"baby", "infant", "male", "unknown", "unnamed"} | {"an", "else", "in", "many", "my", "so", "soon", "yon"}
)
MAX_TERM_WORDS = 3
# Only name finding writes this kind into text: without it a name stays as stored, so a search
# for a PERSON token would count nothing in notes that still name the person.
NAME_KIND = "PERSON"
# It holds no letter and no space, the only characters a term of words holds, so no term can
# match into or across a masked word.
MASK = "#"

_WORD = re.compile(r"[^\W\d_]+")
_TERM = re.compile(r"[^\W\d_]+(?: [^\W\d_]+){0,%d}" % (MAX_TERM_WORDS - 1))
# At each place a token is tried before a word, so a token's kind is never read as a word.
_PIECE = re.compile(rf"(?P<token>{TOKEN_IN_TEXT.pattern})|[^\W\d_]+")

# Why a term is refused. None quotes the term: an agent may be probing for the value it holds.
NOT_A_TERM = (
    f"A search term is 1 to {MAX_TERM_WORDS} words of letters with one space between them, or one whole "
    "token such as EMAIL_0123456789abcdef."
)
UNLISTED = (
    "Each word of a search term must be on pseudogate's list of common English words. A person, an email "
    "address or a phone number is searched by its token, such as the PERSON_... token a labeled column returns."
)
UNLISTED_NO_NAMES = (
    "Each word of a search term must be on pseudogate's list of common English words. An email address or a "
    "phone number is searched by its token, such as the EMAIL_... token a labeled column returns. This server "
    "finds no names in text, so a name is not searched."
)
NAME_WORD = (
    "A word of the search term is also a common first name or surname, and this server finds no names in "
    "text, so it is not searched."
)
NAME_TOKEN = (
    "This server finds no names in text: a name there stays as stored and is never a PERSON token, so a "
    "PERSON token is not searched."
)
UNKNOWN_KIND = "A token in a search term must be one of a kind this server writes, such as EMAIL_0123456789abcdef."
OWNER_NAMES_WARNING = (
    "search_words holds %s, also on the bundled lists of common first names and surnames: a keyword search "
    "for such a word can count notes that name a person whose name cleaning left in the text"
)


@lru_cache(maxsize=None)
def common_words() -> frozenset[str]:
    return frozenset(data_lines(WORDS_FILE))


@lru_cache(maxsize=None)
def name_words() -> frozenset[str]:
    """Every name on the bundled first-name and surname lists, in lower case, less NOT_NAMES."""
    return frozenset(name.lower() for file in NAME_FILES for name in data_lines(file)) - NOT_NAMES


def owner_word(value) -> str:
    """A search_words entry as the term check reads it: one word of letters, in lower case."""
    if not isinstance(value, str) or not _WORD.fullmatch(value.strip()):
        raise ValueError(f"search_words entries must each be one word of letters, such as acme; {value!r} is not")
    return value.strip().lower()


def names_among(words: Iterable[str]) -> list[str]:
    """The words that are also on the bundled first-name or surname lists, sorted."""
    return sorted(set(words) & name_words())


def _kind(token: str) -> str:
    return token[: -(TOKEN_HEX_DIGITS + 1)]


class SearchWords:
    """What one server's keyword searches may match.

    ``finds_names`` is whether its cleaner finds names in text, ``kinds`` the token kinds its
    cleaning can write, of which PERSON is dropped when it finds no names, and ``owner_words``
    its search_words, which are searched even when they are names.
    """

    def __init__(self, *, finds_names: bool, kinds: Iterable[str], owner_words: Iterable[str] = ()):
        self.finds_names = finds_names
        self.kinds = frozenset(kinds) if finds_names else frozenset(kinds) - {NAME_KIND}
        owner = frozenset(owner_words)
        self._names = frozenset() if finds_names else (common_words() & name_words()) - owner
        self.words = (common_words() - self._names) | owner

    def check(self, term: str) -> str | None:
        """None when a search may use ``term``, the text between the % signs of an ILIKE or LIKE
        pattern; otherwise the reason it may not."""
        if TOKEN_PATTERN.fullmatch(term):
            kind = _kind(term)
            if kind in self.kinds:
                return None
            return NAME_TOKEN if kind == NAME_KIND and not self.finds_names else UNKNOWN_KIND
        if not _TERM.fullmatch(term):
            return NOT_A_TERM
        for word in term.lower().split(" "):
            if word in self._names:
                return NAME_WORD
            if word not in self.words:
                return UNLISTED if self.finds_names else UNLISTED_NO_NAMES
        return None

    def mask(self, text: str) -> str:
        """Cleaned text with every word a term may not hold replaced by MASK, and every whole
        token of the server's kinds kept."""
        return _PIECE.sub(self._piece, text)

    def matches(self, term: str, masked: str, *, ilike: bool) -> bool:
        """Whether a search for ``term`` matches ``masked``, a text ``mask`` returned, by ILIKE's
        rule or LIKE's. A token term matches a whole token there, and a term of words the listed
        words alone: never a token's kind, as phone in PHONE_..., or letters among its hex digits."""
        if TOKEN_PATTERN.fullmatch(term):
            tokens = [token for token in TOKEN_IN_TEXT.findall(masked) if _kind(token) in self.kinds]
            return term.lower() in (token.lower() for token in tokens) if ilike else term in tokens
        words = TOKEN_IN_TEXT.sub(self._masked_token, masked)
        return term.lower() in words.lower() if ilike else term in words

    def _masked_token(self, match: re.Match) -> str:
        return MASK if _kind(match.group()) in self.kinds else match.group()

    def _piece(self, match: re.Match) -> str:
        piece = match.group()
        if match.lastgroup == "token":
            return piece if _kind(piece) in self.kinds else _WORD.sub(self._piece, piece)
        return piece if piece.lower() in self.words else MASK

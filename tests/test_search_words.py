"""The term check and the mask keyword search on cleaned text goes through.

Intent: an agent may count the notes that mention a common word, such as a refund, without a
search confirming that a person is named in them. A term is 1 to 3 words of letters, each on
the bundled list of common English words or among the owner's search_words, or one whole token.
On a server that finds no names in text, words that are also common first names or surnames are
refused too. Before a match, the mask hides every word off the list, so a match reads only listed
words and tokens. Startup warns when an owner's word is on a names list. The demo shop's customers
and notes are made up.
"""

from __future__ import annotations

import logging
import re

import duckdb
import pytest
from conftest import DETECTED_FILE, TEST_KEY, expected_token

from pseudogate.cli import build_gateway, parse_args
from pseudogate.config import load_settings
from pseudogate.demo import SHOP_SQL
from pseudogate.freetext import CLEANING_KINDS, Cleaner, PatternDetector
from pseudogate.search import (
    NAME_TOKEN,
    NAME_WORD,
    NOT_A_TERM,
    UNKNOWN_KIND,
    UNLISTED,
    UNLISTED_NO_NAMES,
    SearchWords,
)
from pseudogate.tokens import TokenKey

KENJI = expected_token("PERSON", "Kenji Bauer")
KENJI_EMAIL = expected_token("EMAIL", "kenji.bauer@example.com")
# Demo notes 1 and 3, typed from src/pseudogate/demo/shop.sql: both name Kenji Bauer.
KENJI_NOTES = [
    "Kenji Bauer called from +1-202-555-0106 about a late parcel. Send the update to kenji.bauer@example.com.",
    "Kenji Bauer wants the same gift wrap as last order. Call +1-202-555-0106 after 5pm.",
]


def demo_rows(table: str) -> list[tuple[str, ...]]:
    """The quoted values of each row the demo shop's SQL inserts into a table."""
    block = re.search(rf"INSERT INTO {table} VALUES(.*?);\n", SHOP_SQL.read_text(encoding="utf-8"), re.S).group(1)
    return [tuple(re.findall(r"'((?:[^']|'')*)'", row)) for row in re.findall(r"^\s*\((.*)\),?$", block, re.M)]


def plain_cleaner() -> Cleaner:
    return Cleaner(TokenKey(TEST_KEY.encode()), PatternDetector())


@pytest.fixture(params=["presidio", "plain"])
def words(request, detector) -> SearchWords:
    """The check a server builds from its real cleaner, with the presidio extra or as a plain install."""
    finder = detector if request.param == "presidio" else PatternDetector()
    return SearchWords(finds_names=Cleaner(TokenKey(TEST_KEY.encode()), finder).finds_names, kinds=CLEANING_KINDS)


def ilike(text: str, pattern: str) -> bool:
    """Whether DuckDB's ILIKE matches, as the database the agent's SQL is written for would."""
    return duckdb.execute("SELECT ? ILIKE ?", [text, pattern]).fetchone()[0]


def test_demo_customer_names_are_refused_with_or_without_name_finding(words):
    """A name cleaning missed must not be a term an agent can probe with. Where names are not
    found, the refusal does not point the agent to a PERSON token, which that server never writes."""
    refusal = UNLISTED if words.finds_names else UNLISTED_NO_NAMES
    for term in ("kenji", "farah", "bauer", "holm", "Kenji Bauer"):
        assert words.check(term) == refusal, term


def test_refund_and_parcel_are_searched_with_or_without_name_finding(words):
    for term in ("refund", "parcel", "late parcel"):
        assert words.check(term) is None, term


def test_grace_is_searched_only_where_the_cleaner_finds_names(detector):
    """grace is a common word and a demo customer's first name. With Presidio a name is already a
    token in cleaned text; a plain install leaves Grace Yilmaz in a note, so grace is refused there."""
    key = TokenKey(TEST_KEY.encode())
    with_names = SearchWords(finds_names=Cleaner(key, detector).finds_names, kinds=CLEANING_KINDS)
    plain = SearchWords(finds_names=plain_cleaner().finds_names, kinds=CLEANING_KINDS)
    assert with_names.check("grace") is None
    assert plain.check("grace") == NAME_WORD


def test_no_word_of_a_demo_customer_name_is_searched_without_name_finding():
    """A gap in the lists would let a name through on a plain install: lee, berg, shah and grace
    are common words and demo surnames or first names."""
    plain = SearchWords(finds_names=False, kinds=CLEANING_KINDS)
    names = [row[0] for row in demo_rows("customers")]
    assert len(names) == 40
    assert [word for name in names for word in name.split() if plain.check(word) is None] == []


def test_function_words_and_placeholder_records_are_searched_without_name_finding():
    """The 1990 Census first-name list holds rare entries such as In and My, and the Social Security
    list placeholder records such as Unknown and Baby. They are not names a note gives a person, so
    a plain install searches them; her and will, a surname and a first name in use, stay refused."""
    plain = SearchWords(finds_names=False, kinds=CLEANING_KINDS)
    for term in ("in", "my parcel", "so", "unknown", "baby"):
        assert plain.check(term) is None, term
    assert plain.mask("Unknown caller asked about my parcel") == "Unknown caller asked about my parcel"
    for term in ("her", "will"):
        assert plain.check(term) == NAME_WORD, term


def test_after_masking_ken_cannot_match_kenji_in_a_plain_install_note():
    plain = SearchWords(finds_names=False, kinds=CLEANING_KINDS)
    cleaned = [plain_cleaner().clean_text(note) for note in KENJI_NOTES]
    masked = [plain.mask(note) for note in cleaned]
    assert all(ilike(note, "%ken%") for note in cleaned)  # a plain install leaves Kenji in the text
    assert not any(ilike(note, "%ken%") for note in masked)
    # Listed words and whole tokens are still there to match.
    assert ilike(masked[0], "%late parcel%")
    assert ilike(masked[0], f"%{KENJI_EMAIL}%")
    assert ilike(masked[1], "%gift wrap%")


def test_no_customer_name_word_survives_the_mask_on_a_plain_install():
    plain = SearchWords(finds_names=False, kinds=CLEANING_KINDS)
    name_words = {word.lower() for row in demo_rows("customers") for word in row[0].split()}
    for (note,) in demo_rows("support_notes"):
        masked = plain.mask(plain_cleaner().clean_text(note))
        assert set(re.findall(r"[^\W\d_]+", masked.lower())) & name_words == set(), masked


def test_a_whole_token_is_searched_and_a_partial_one_refused(words):
    assert words.check(KENJI_EMAIL) is None
    assert words.check(KENJI_EMAIL[:10]) == NOT_A_TERM  # EMAIL_ and the first 4 hex digits
    assert words.check(KENJI_EMAIL + "0") == NOT_A_TERM
    assert words.check(KENJI_EMAIL.replace("EMAIL", "ORDER")) == UNKNOWN_KIND  # cleaning writes no ORDER token


def test_a_person_token_is_searched_only_where_the_cleaner_finds_names(detector):
    """A plain install leaves Kenji Bauer in the note and writes no PERSON token, so a search for
    his token would count no notes while they name him: it is refused, with a reason, instead."""
    key = TokenKey(TEST_KEY.encode())
    with_names, plain = Cleaner(key, detector), plain_cleaner()
    assert KENJI in with_names.clean_text(KENJI_NOTES[0])
    assert KENJI not in plain.clean_text(KENJI_NOTES[0])
    assert SearchWords(finds_names=with_names.finds_names, kinds=CLEANING_KINDS).check(KENJI) is None
    refusal = SearchWords(finds_names=plain.finds_names, kinds=CLEANING_KINDS).check(KENJI)
    assert refusal == NAME_TOKEN
    assert KENJI not in refusal


def test_a_term_is_one_to_three_words_of_letters_and_no_refusal_quotes_it(words):
    assert words.check("gift wrap order") is None
    for term in (
        "late parcel gift wrap", "order 1004", "kenji.bauer@example.com", "555-0106", "re_fund", "re%fund",
        " refund", "refund ", "late  parcel", "late\tparcel", "",
    ):
        assert words.check(term) == NOT_A_TERM, term
    for term in ("kenji", "PERSON_41e2", KENJI.replace("PERSON", "ORDER")):
        assert term not in words.check(term)


def test_owner_words_are_searched_even_when_they_are_names(tmp_path):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("search_words: [Acme, grace]\n", encoding="utf-8")
    owner = load_settings(config).search_words
    assert owner == {"acme", "grace"}
    plain = SearchWords(finds_names=False, kinds=CLEANING_KINDS, owner_words=owner)
    assert plain.check("acme") is None
    assert plain.check("grace") is None
    assert plain.mask("Acme sent Grace a parcel") == "Acme sent Grace a parcel"


def test_startup_warns_about_an_owner_word_that_is_a_name(demo_duckdb, tmp_path, monkeypatch, caplog):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("search_words: [Acme, grace]\n", encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    with caplog.at_level(logging.WARNING, logger="pseudogate"):
        args = ["--duckdb", str(demo_duckdb), "--config", str(config), "--detected-file", str(DETECTED_FILE[0])]
        gateway = build_gateway(parse_args(args))
    # DuckDB refuses to close a connection the background value scan or schema hints still read.
    for job in (gateway.scan, gateway.hints):
        if job:
            job.join()
    gateway.backend.close()
    warned = [r.getMessage() for r in caplog.records if r.getMessage().startswith("search_words holds")]
    assert warned == [
        "search_words holds grace, also on the bundled lists of common first names and surnames: a keyword search "
        "for such a word can count notes that name a person whose name cleaning left in the text"
    ]


@pytest.mark.parametrize("entry", ['"gift wrap"', "sku1", "7", "true", '"re-fund"'])
def test_a_search_words_entry_must_be_one_word_of_letters(tmp_path, entry):
    config = tmp_path / "pseudogate.yaml"
    config.write_text(f"search_words: [{entry}]\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"^{re.escape(str(config))}: search_words entries must each be one word"):
        load_settings(config)

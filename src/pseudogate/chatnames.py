"""A Presidio recognizer for names in chat text that the spaCy model's entity tagger misses.

The model tags names in edited text well, but in chat messages it misses names typed in lower
case ("thanks priya"), takes some first names after a greeting for places ("Hello Mateo!", as in
San Mateo), and can leave a first name off a full name ("Hope Martin" found as "Martin"). This
recognizer reads the parse Presidio already made, so it adds no second pass over the text. It
errs toward marking: a common word taken for a name costs some readability, a missed name leaks
it.
"""

from __future__ import annotations

from presidio_analyzer import EntityRecognizer, RecognizerResult
from spacy.lang.en.stop_words import STOP_WORDS

# Above freetext.MIN_SCORE, below the 0.85 Presidio gives the model's own names.
SCORE = 0.5

# Words that are not a name although the model may read them as one, in lower case: chat words,
# and spaCy's stop words such as "will" and "may", which count only when a name the model found
# stands beside them ("Will Turner").
CHAT_WORDS = frozenset(
    "hi hello hey hiya dear thanks thank thx ty cheers bye goodbye welcome congrats congratulations good morning "
    "afternoon evening night day great ok okay lol team guys guy folks mate sir madam customer customers support "
    "friend friends buddy man dude yall ya".split()
)
NOT_A_NAME = frozenset(STOP_WORDS) | CHAT_WORDS
# Word sequences, as spaCy splits them, after which a name often follows: greetings, then introductions.
GREETINGS = tuple(
    tuple(cue.split())
    for cue in (
        "hi", "hello", "hey", "hiya", "dear", "thanks", "thank you", "thx", "ty", "cheers", "bye", "goodbye",
        "welcome", "congrats", "congratulations", "good morning", "good afternoon", "good evening",
    )
)
INTRODUCTIONS = tuple(
    tuple(cue.split())
    for cue in ("my name is", "my name 's", "my name ’s", "call me", "this is", "i 'm", "i ’m", "i m", "i am")
)
_CUE_FIRST_WORDS = frozenset(cue[0] for cue in GREETINGS + INTRODUCTIONS)
# Entity types whose words are never a name. Places and organizations are not listed: the model
# takes many first names for places.
NOT_A_PERSON = frozenset({"DATE", "TIME", "MONEY", "QUANTITY", "PERCENT", "CARDINAL", "ORDINAL"})


class ChatNameRecognizer(EntityRecognizer):
    def __init__(self, entity: str):
        super().__init__(supported_entities=[entity], name="ChatNameRecognizer")
        self.entity = entity

    def load(self) -> None:
        pass

    def analyze(self, text, entities, nlp_artifacts) -> list[RecognizerResult]:
        doc = nlp_artifacts.tokens
        found = [*_after_cues(doc), *_lower_case_proper_nouns(doc), *_widened_names(doc)]
        return [
            RecognizerResult(self.entity, doc[start].idx, doc[end - 1].idx + len(doc[end - 1]), SCORE)
            for start, end in found
        ]


def _name_like(token, not_a_name: frozenset[str] = NOT_A_NAME) -> bool:
    return (
        token.is_alpha
        and len(token) > 1
        and token.lower_ not in not_a_name
        and token.ent_type_ not in NOT_A_PERSON
    )


def _after_cues(doc):
    """(start, end) token ranges of a name after a greeting or an introduction.

    After a greeting ("hey, olusegun") the name may be any noun; after an introduction ("this is
    lars") a common noun counts only when the clause ends with it, so "this is account 4471" is
    left alone.
    """
    for i in range(len(doc)):
        if doc[i].lower_ not in _CUE_FIRST_WORDS:
            continue
        start = _cue_end(doc, i, GREETINGS)
        greeting = start is not None
        if not greeting:
            start = _cue_end(doc, i, INTRODUCTIONS)
            if start is None:
                continue
        if start < len(doc) and doc[start].text in {",", "!"}:
            start += 1
        if start >= len(doc) or doc[start].pos_ not in {"PROPN", "NOUN"} or not _name_like(doc[start]):
            continue
        end = start + 1
        while end < len(doc) and doc[end].pos_ == "PROPN" and _name_like(doc[end]):
            end += 1
        if doc[start].pos_ == "PROPN" or greeting or end > start + 1 or end == len(doc) or doc[end].is_punct:
            yield start, end


def _cue_end(doc, i, cues):
    """The token index after the cue that starts at token i, or None."""
    for cue in cues:
        if tuple(t.lower_ for t in doc[i : i + len(cue)]) == cue:
            return i + len(cue)
    return None


def _lower_case_proper_nouns(doc):
    """Runs of words typed in lower case that the model still reads as proper nouns ("talked to mateo").

    A run after "the" or "a" is left alone: the model reads terms such as "the api key" as proper
    nouns too, and a name seldom follows a determiner.
    """
    i = 0
    while i < len(doc):
        if (
            doc[i].pos_ == "PROPN"
            and doc[i].text.islower()
            and _name_like(doc[i])
            and not (i > 0 and doc[i - 1].pos_ == "DET")
        ):
            end = i + 1
            while end < len(doc) and doc[end].pos_ == "PROPN" and doc[end].text.islower() and _name_like(doc[end]):
                end += 1
            yield i, end
            i = end
        else:
            i += 1


def _widened_names(doc):
    """A name the model found, widened over capitalized proper nouns on either side ("Hope" before "Martin").

    Before a one-word name, a capitalized auxiliary verb counts too: the model reads "Will" and
    "May" at a sentence start as verbs ("Will Turner"). "Did Kenji" then becomes one token that
    no longer matches "Kenji" alone, but nothing is left readable.
    """
    for ent in doc.ents:
        if ent.label_ != "PERSON":
            continue
        start, end = ent.start, ent.end
        word_classes = {"PROPN", "AUX"} if len(ent) == 1 else {"PROPN"}
        while start > 0 and _capitalized_name_word(doc[start - 1], word_classes):
            start -= 1
        while end < len(doc) and _capitalized_name_word(doc[end], {"PROPN"}):
            end += 1
        if (start, end) != (ent.start, ent.end):
            yield start, end


def _capitalized_name_word(token, word_classes) -> bool:
    return token.pos_ in word_classes and token.text[:1].isupper() and _name_like(token, CHAT_WORDS)

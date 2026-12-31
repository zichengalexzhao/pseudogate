"""Characterize the answer classifier's one-to-one rule for names repeated in one cell."""

from types import SimpleNamespace

import pytest

from bench.answers.classify import CHANGED, SAME_THROUGH_TOKENS, Answer, classify
from pseudogate.freetext import Cleaner, Span

FULL_NAME = "Kenji Bauer"
SHORT_NAME = "Kenji"
FULL_TOKEN = "PERSON_0000000000000001"
SHORT_TOKEN = "PERSON_0000000000000002"
NOTE = "Parcel for {}; {} signed for it."


def _classify_note(direct: str, through: str) -> str:
    columns = ("note",)
    return classify(Answer(columns, ((direct,),)), Answer(columns, ((through,),)), ordered=False).cls


def test_the_cleaner_reuses_a_token_but_the_classifier_calls_the_answer_changed():
    direct = NOTE.format(FULL_NAME, SHORT_NAME)
    start = direct.index(FULL_NAME)
    detector = SimpleNamespace(spans=lambda _text, _entities: [Span(start, start + len(FULL_NAME), "PERSON")])
    tokens = {("PERSON", FULL_NAME): FULL_TOKEN, ("PERSON", SHORT_NAME): SHORT_TOKEN}
    tokenizer = SimpleNamespace(token=lambda kind, value: tokens[kind, value])

    through = Cleaner(tokenizer, detector).clean_text(direct)

    assert through == NOTE.format(FULL_TOKEN, FULL_TOKEN)
    assert _classify_note(direct, through) == CHANGED


@pytest.mark.parametrize(
    ("second_mention", "second_token"),
    [
        pytest.param(FULL_NAME, FULL_TOKEN, id="same-spelling-same-token"),
        pytest.param(SHORT_NAME, SHORT_TOKEN, id="different-spellings-distinct-tokens"),
    ],
)
def test_one_to_one_name_substitutions_are_same_through_tokens(second_mention, second_token):
    direct = NOTE.format(FULL_NAME, second_mention)
    through = NOTE.format(FULL_TOKEN, second_token)
    assert _classify_note(direct, through) == SAME_THROUGH_TOKENS

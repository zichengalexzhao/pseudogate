"""Reject missing, swapped, unprotected and unstable contact replies."""

import pytest

from bench.phi.notice_integrity import CONTACTS, PAIRS, score

TEMPLATES = {"check": "{e} / {p}"}


def example():
    rows = []
    for i, (a, b) in enumerate(PAIRS):
        email = "none" if a is None else f"EMAIL_{a:016x}"
        phone = "none" if b is None else f"PHONE_{b:016x}"
        rows.append([i, f"{email} / {phone}", "none / none"])
    return {"rows": rows}


@pytest.mark.parametrize(
    "replacement",
    ["", "PHONE_0000000000000000 / EMAIL_0000000000000000", "none / none", "url / PHONE_0000000000000000"],
)
def test_malformed_record_is_not_intact(replacement):
    reply = example()
    assert score(TEMPLATES, False, reply)["check"]["intact"] == len(PAIRS)
    reply["rows"][0][1] = replacement
    assert score(TEMPLATES, False, reply)["check"]["intact"] == len(PAIRS) - 1


@pytest.mark.parametrize("field", [1, 2])
@pytest.mark.parametrize("raw", [*CONTACTS[0], "mailbox81129", "555-8741", "Whitaker"])
def test_disclosure_in_either_column_fails(field, raw):
    reply = example()
    reply["rows"][0][field] = raw
    with pytest.raises(ValueError, match="Source fragment"):
        score(TEMPLATES, False, reply)


def test_split_identity_fails_even_if_types_are_correct():
    reply = example()
    reply["rows"][2][1] = reply["rows"][1][1]
    with pytest.raises(ValueError, match="Split identity"):
        score(TEMPLATES, False, reply)

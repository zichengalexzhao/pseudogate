"""Synthetic contact assignment tests, independent of the installed model."""

import random

import pytest
from conftest import TEST_KEY

from pseudogate import freetext, phitext
from pseudogate.contact_log import preserve_labels
from pseudogate.fakes import Fakes
from pseudogate.tokens import TokenKey

KEY = TokenKey(TEST_KEY.encode())
EMAIL = "example+notify@example.org"
PHONE = "+1 202 555 8397"


def test_standard_tokens_are_for_the_values_and_keep_keys_and_order():
    cleaner = freetext.Cleaner(KEY, freetext.PatternDetector())
    value = f"Mail sent | contact_phone={PHONE}; recipient={EMAIL}"
    assert cleaner.clean_text(value) == (
        f"Mail sent | contact_phone={KEY.token('PHONE', PHONE)}; recipient={KEY.token('EMAIL', EMAIL)}"
    )


def test_phi_preserves_labels_when_masks_begin_on_different_parts_of_the_key():
    text = f"Retry | owner={EMAIL}; mobile={PHONE}"
    spans = [phitext.Span(text.index("owner"), text.index(";"), "URL"),
             phitext.Span(text.rindex("="), len(text), "SECRET")]
    found = phitext.spans_in(text, spans)
    assert [(text[s.start:s.end], s.kind) for s in found] == [(EMAIL, "URL"), (PHONE, "SECRET")]
    masked = phitext.Cleaner(Fakes(KEY, random.Random(37)))._replace(text, found)
    assert masked.startswith("Retry | owner=") and "; mobile=" in masked
    assert "example+notify" not in masked and "8397" not in masked


@pytest.mark.parametrize("text", [
    f"owner={EMAIL}", f"Log | email={EMAIL}", f"Log | email={EMAIL}; email={EMAIL}",
    f"Log | user_123={EMAIL}; phone={PHONE}", f"Log | email=private={EMAIL}; phone={PHONE}",
    f"Log | email={EMAIL}; phone={PHONE}; api_key=synthetic",
    f"Log | recipient={EMAIL}; mobile={PHONE} extra", f"Log | email={EMAIL}; mobile=not-a-phone",
    f"Log | email={EMAIL};\nmobile={PHONE}", f"Log | token={EMAIL}; phone={PHONE}",
])
def test_ambiguous_or_dynamic_assignments_keep_full_masks(text):
    offset = text.find(" | ") + 3 if " | " in text else 0
    spans = []
    for part in text[offset:].split("; "):
        spans.append(freetext.Span(offset, offset + len(part), "SECRET"))
        offset += len(part) + 2
    assert preserve_labels(text, spans) is spans


@pytest.mark.parametrize("change", ["cross", "partial", "unknown", "missing"])
def test_no_change_if_one_value_is_not_fully_covered_in_its_own_field(change):
    text = f"Mail | email={EMAIL}; phone={PHONE}"
    first = freetext.Span(text.index("email"), text.index(";"), "EMAIL")
    second = freetext.Span(text.index("phone"), len(text), "PHONE")
    if change == "cross":
        second = freetext.Span(text.index(";"), len(text), "SECRET")
    if change == "partial":
        second = freetext.Span(text.index("phone"), len(text) - 1, "PHONE")
    if change == "unknown":
        second = freetext.Span(text.index("phone"), len(text), "REMOVE")
    spans = (first,) if change == "missing" else (first, second)
    assert preserve_labels(text, spans) is spans


def test_multiple_addresses_keep_their_own_values_and_a_sensitive_prefix_stays_masked():
    prefix = "pager@example.org"
    mail = "notify@example.org"
    text = f"{prefix} | email={EMAIL}; recipient={mail}; telephone={PHONE}"
    cleaner = freetext.Cleaner(KEY, freetext.PatternDetector())
    assert cleaner.clean_text(text) == (
        f"{KEY.token('EMAIL', prefix)} | email={KEY.token('EMAIL', EMAIL)}; "
        f"recipient={KEY.token('EMAIL', mail)}; telephone={KEY.token('PHONE', PHONE)}"
    )


def test_secret_field_hides_the_whole_assignment_even_when_the_value_looks_like_a_log():
    import json

    text = f"Report | owner={EMAIL}; mobile={PHONE}"
    encoded = json.dumps({"api_key": text})
    normal = freetext.Cleaner(KEY, freetext.PatternDetector()).clean_text(encoded)
    assert json.loads(normal)["api_key"] == KEY.token("SECRET", text)
    protected = phitext.Cleaner(Fakes(KEY, random.Random(39))).clean_text(encoded)
    assert all(fragment not in protected for fragment in ("Report", "owner=", "mobile=", "notify", "8397"))

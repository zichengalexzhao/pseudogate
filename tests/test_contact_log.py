"""Synthetic contact assignment tests, independent of the installed model."""

import random

import pytest
from conftest import TEST_KEY, expected_token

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
    assert [(text[s.start:s.end], s.kind) for s in found] == [(EMAIL, "EMAIL"), (PHONE, "SECRET")]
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


@pytest.mark.parametrize("template", [
    "Bestellung versandt. Kontakt <{}>. Telefon {}.",
    "Livraison annulée / {1} / {0}",
    "Ticket — Correo: {} | Teléfono: {}",
    "E-mail {}. Mobile {}. Done.",
])
@pytest.mark.parametrize("empty", [True, False])
def test_contact_notice_preserves_operational_slots_only(template, empty):
    from pseudogate.contact_log import notice_spans

    text = template.format("none", "none") if empty else template.format(EMAIL, PHONE)
    values = [] if empty else [
        freetext.Span(text.index(v), text.index(v) + len(v), kind)
        for v, kind in [(EMAIL, "EMAIL"), (PHONE, "PHONE")]
    ]
    labels = [
        freetext.Span(text.index(v), text.index(v) + len(v), "PERSON")
        for v in ("Bestellung", "Livraison annulée", "Telefon", "— Correo", "Mobile", "E-mail") if v in text
    ]
    assert labels
    assert notice_spans(text, values + labels) == values
    if not empty:
        assert notice_spans(text, values[:1] + labels) == values[:1] + labels


@pytest.mark.parametrize("text, value", [
    ("Alex Example / none / none", "Alex Example"),
    ("Réservation Alex / none / none", "Réservation Alex"),
    ("Anfrage bestätigt. Kontakt <user>. Telefon none.", "Anfrage"),
    ("Email none. Phone none. Alex Example", "Alex Example"),
    ("Alex Example — Email none | Phone none", "Alex Example"),
    ("Email none. Phone none.", "Email none"),
    ("Email none. Phone none.", "none"),
    ("Contact: Zahlung bestätigt", "Zahlung"),
])
def test_notice_rule_preserves_unrelated_or_ambiguous_masks(text, value):
    from pseudogate.contact_log import notice_spans

    start = text.index(value)
    spans = [freetext.Span(start, start + len(value), "PERSON")]
    assert notice_spans(text, spans) == spans


def test_notice_changes_only_person_guesses_and_never_whole_secrets():
    from pseudogate.contact_log import notice_spans

    text = "Facture validée / none / none"
    spans = [freetext.Span(0, 7, kind) for kind in ("SECRET", "URL", "PERSON")]
    assert notice_spans(text, spans) == spans[:2]
    assert freetext.Cleaner(KEY, freetext.PatternDetector()).clean_value({"api_key": text}) == {
        "api_key": expected_token("SECRET", text)
    }


@pytest.mark.parametrize("text", [
    "https://name@example.org/dashboard", "mailto:demo@example.org", "owner=name@example.org",
    "https://portal.example.org", "name@example.org/path",
])
def test_url_with_a_mailbox_or_path_keeps_url_shape(text):
    assert phitext.spans_in(text, [phitext.Span(0, len(text), "URL")]) == [
        phitext.Span(0, len(text), "URL")
    ]


def test_missing_contact_only_restores_exact_key_and_separator():
    text = f"Retry | owner=none; mobile={PHONE}"
    key, semi, phone = text.index("owner"), text.index(";"), text.index("+")
    spans = [phitext.Span(key, key + 5, "SECRET"), phitext.Span(semi, semi + 1, "SECRET"),
             phitext.Span(phone, len(text), "PHONE")]
    assert preserve_labels(text, spans) == spans[-1:]
    spans[0] = phitext.Span(key, semi, "SECRET")
    assert preserve_labels(text, spans) == [spans[0], spans[-1]]
    assert preserve_labels(text, spans[:-1]) == spans[:-1]


def test_bracketed_phone_retains_value_boundary_only_on_complete_match():
    text = f"[{PHONE}]"
    spans = [freetext.Span(0, len(text) - 1, "PHONE")]
    assert preserve_labels(text, spans) == [freetext.Span(1, len(text) - 1, "PHONE")]
    assert preserve_labels(text[:-1], spans) == spans
    secret = [freetext.Span(0, len(text) - 1, "SECRET")]
    assert preserve_labels(text, secret) == secret


@pytest.mark.parametrize("template", [
    "Patient: Bel {p}. Email: {e}.",
    "Contact Marlowe Bel {p}. Email: {e}.",
    "Bel {p}. Email: {e}. Extra: {p}.",
    "Bel {p}. Email: unknown.",
])
def test_ambiguous_cue_does_not_drop_a_person_mask(template):
    from pseudogate.contact_log import notice_spans

    text = template.format(e=EMAIL, p=PHONE)
    start = text.index("Bel")
    spans = [freetext.Span(start, start + 3, "PERSON")]
    spans.extend(freetext.Span(text.index(v), text.index(v) + len(v), kind)
                 for v, kind in ((EMAIL, "EMAIL"), (PHONE, "PHONE")) if v in text)
    assert notice_spans(text, spans) == spans


def test_status_must_be_a_complete_clause_and_leave_personal_prose_protected():
    from pseudogate.contact_log import notice_spans

    text = "Betaling ontvangen! Bel none of schrijf naar none. Patient: Alex Example."
    spans = [freetext.Span(text.index(v), text.index(v) + len(v), "PERSON")
             for v in ("Betaling", "Bel", "schrijf naar", "Alex Example")]
    assert notice_spans(text, spans) == spans[-1:]
    secret = freetext.Span(0, len(text), "SECRET")
    assert notice_spans(text, [secret]) == [secret]


def test_channel_versions_are_whole_opaque_identities():
    cleaner = phitext.Cleaner(Fakes(KEY, random.Random(21)))
    versions = [f"{42:032}.0.{suffix}" for suffix in ("123", "124", "123")]
    output = []
    for value in versions:
        spans = phitext.spans_in(value, [])
        assert spans == [phitext.Span(0, len(value), "VERSION")]
        output.append(cleaner._replace(value, spans))
    assert output[0] == output[2] != output[1]
    assert all(v.isalpha() and len(v) >= 12 for v in output)
    assert phitext.spans_in("1.2.3", []) == []


@pytest.mark.parametrize("kind", ["PERSON", "LAST_NAME", "FIRST_NAME", "SECRET", "REMOVE", "ID"])
def test_phi_requires_two_contact_headings_and_exact_name_boundaries(kind):
    from pseudogate.contact_log import phi_contact_labels

    text = f"Telefon: {PHONE} ; Courriel: {EMAIL}."
    start = text.index("Courriel")
    field = phitext.Span(start, start + len("Courriel"), kind)
    values = [phitext.Span(text.index(v), text.index(v) + len(v), k)
              for v, k in ((PHONE, "PHONE"), (EMAIL, "EMAIL"))]
    expected = values if kind in {"PERSON", "LAST_NAME", "FIRST_NAME"} else [field, *values]
    assert phi_contact_labels(text, [field, *values]) == expected
    assert phi_contact_labels(text, [field]) == [field]
    partial = phitext.Span(start, start + 3, kind)
    assert phi_contact_labels(text, [partial, *values]) == [partial, *values]


def test_channel_identifier_respects_removal_and_leaves_ordinary_dotted_values_alone():
    scalar = "1" * 32 + ".0.456"
    assert phitext.spans_in(scalar, [phitext.Span(0, 10, "REMOVE")]) == [
        phitext.Span(0, len(scalar), "REMOVE")
    ]
    assert phitext.spans_in("24.0.456", []) == []
    assert all(s.kind != "VERSION" for s in phitext.spans_in("Release " + scalar, []))


@pytest.mark.parametrize("label", ["担当者", "氏名", "患者名", "姓名", "联系人", "성명", "담당자"])
@pytest.mark.parametrize("value", ["Marlowe Whitaker", "山田 太郎", "王小明", "김민수", "S. Example"])
def test_name_heading_protects_complete_values_without_english_name_detection(label, value):
    cleaner = freetext.Cleaner(KEY, freetext.PatternDetector())
    before = f"受付済。{label}：{value}。"
    assert cleaner.clean_text(before) == f"受付済。{label}：{KEY.token('PERSON', value)}。"
    assert cleaner.clean_text(f"{label}：none。") == f"{label}：none。"


@pytest.mark.parametrize("template", [
    "Entretien prévu. Pour informer {n}, composer le {p} ou écrire à {e}.",
    "配送を確認しました。氏名：{n}／電話：{p}／メール：{e}。",
    "Atendimento confirmado | nome: {n} | telefone: {p} | Email: {e}",
])
def test_recognized_notice_protects_every_slot_even_with_a_whole_message_guess(template):
    from pseudogate.notice_fields import notification

    name = "Harper Example"
    body = template.format(e=EMAIL, p=PHONE, n=name)
    wide = freetext.Span(0, len(body), "PERSON")
    secret = freetext.Span(0, len(body), "SECRET")
    spans = notification(body, [wide, secret], freetext.Span)
    assert secret in spans
    assert {(s.kind, body[s.start:s.end]) for s in spans if s is not secret} == {
        ("EMAIL", EMAIL), ("PHONE", PHONE), ("PERSON", name)
    }
    for extra in [" Unexpected", " | unknown: Alex", " | Email: " + EMAIL]:
        assert notification(body + extra, [wide], freetext.Span) == [wide]
    assert notification(body.replace(EMAIL, "unrecognized"), [wide], freetext.Span) == [wide]


def test_phi_notification_respects_stronger_masks_and_exact_absent_boundaries():
    from pseudogate.notice_fields import notification

    text = "申請を確認しました。氏名：none／電話：none／メール：none。"
    left = text.index("none")
    identifier = phitext.Span(left, left + 4, "ID")
    assert not notification(text, [identifier], phitext.Span, phi=True)
    for kind in ("SECRET", "REMOVE", "ADDRESS"):
        mask = phitext.Span(left, left + 4, kind)
        assert notification(text, [mask], phitext.Span, phi=True) == [mask]
    assert notification(text + "extra", [identifier], phitext.Span, phi=True) == [identifier]
    wide = phitext.Span(0, left + 4, "ID")
    assert notification(text, [wide], phitext.Span, phi=True) == [wide]


def test_phi_contact_id_fallback_never_restores_digits_or_variable_names():
    from pseudogate.notice_fields import notification

    text = "Antwort angefordert (Versuch 2) – unter none, E-Mail an none"
    spans = [phitext.Span(text.index(v), text.index(v) + len(v), "ID") for v in ("angefordert", "2")]
    assert notification(text, spans, phitext.Span, phi=True) == spans[1:]

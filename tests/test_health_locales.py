from bench.phi.health_locales import cases, screen, evaluate, passed
from bench.phi.record_numbers import year_prefixes
from bench.phi.run import Case, Dataset
from pseudogate.notice_fields import patient_fields
from pseudogate.phitext import Span


def test_prefix_gate_is_separate_from_an_unrelated_year():
    table = "nemotron_records"
    value = "1995-04-07-88"
    case = Case("a", (("H", value),), [(table, 0)], {(table, 0, 0): ((6, 19),)})
    data = Dataset("nemotron", {table: [(0, "MRN = " + value)]}, {}, [case], {})
    for result, hits in (("MRN = 1995", 1), ("MRN = alias Seen 1995", 0)):
        assert year_prefixes(data, {table: {0: (0, result)}}) == (1, hits)


def test_name_screen_separates_literal_and_normalized():
    hits = screen("Α\u0301ρ\u200fης", {"Άρης Καστρινός"})
    assert not hits["component"] and hits["normalized_component"] and not hits["normalized_full"]


def test_negative_controls_for_name_contact_order_and_continuity():
    sources = cases()
    aliases = {}
    rows = []
    for i, (_, t, v) in enumerate(sources):
        protected = {}
        for key, raw in v.items():
            kind = dict(e="EMAIL", n="PERSON", p="PHONE")[key]
            protected[key] = (
                "none" if raw == "none" else aliases.setdefault(raw, f"{kind}_{len(aliases):016x}")
            )
        rows.append([i, t.format(**protected), t.format(e="none", n="none", p="none")])
    assert passed(evaluate(sources, False, {"rows": rows}), False)
    _, t, v = sources[0]
    for changed in (t.format(**v), "", rows[1][1], rows[0][1].replace("PHONE_", "EMAIL_")):
        assert not passed(evaluate(sources, False, {"rows": [[0, changed, rows[0][2]], *rows[1:]]}), False)


def test_field_rules_preserve_stronger_protection_and_unrelated_names():
    text = "Пациент — Мирон Львов | Email: alias"
    spans = [Span(0, len(text), k) for k in ("SECRET", "REMOVE", "PERSON")]
    assert patient_fields(text, spans, Span) == spans + [Span(10, 21, "PERSON")]
    plain = "Για πληροφορίες: Έλενα"
    assert patient_fields(plain, spans, Span) == spans


def test_multiple_sentences_keep_contacts_and_restrictions():
    text = "Пациент: Елена Жукова. Телефон: +1 202 555 8320"
    spans = [Span(text.index("+"), len(text), "PHONE")]
    assert patient_fields(text, spans, Span) == spans + [Span(9, 21, "PERSON")]
    text = "שם המטופל: אורי כהן | טלפון: 123"
    start = text.index("טלפון")
    for kind in ("SECRET", "REMOVE", "DATE", "URL", "PHONE", "MRN"):
        protected = Span(start, start + 5, kind)
        assert protected in patient_fields(text, [protected], Span, phi=True)
    overlap = Span(start, len(text), "ID")
    assert overlap in patient_fields(text, [overlap], Span, phi=True)


def test_appointment_clock_is_never_restored_from_phi_or_a_secret():
    text = "، الساعة ١١:٤٥. البريد: none، اسم المراجع: none."
    for kind in ("PERSON", "ID", "REMOVE", "SECRET"):
        hit = Span(text.index("١"), text.index("١") + 5, kind)
        assert hit in patient_fields(text, [hit], Span, phi=True)
        if kind != "PERSON":
            assert hit in patient_fields(text, [hit], Span)


def test_clock_boundaries_and_crossing_guesses():
    for clock, valid in [("٠٠:٠٠", True), ("٢٣:٥٩", True), ("٢٤:٠٠", False), ("٢٣:٦٠", False)]:
        bare = f"، الساعة {clock}. البريد: none"
        text = bare + "، اسم المراجع: none."
        start = text.index(clock)
        guess = Span(start, start + len(clock), "PERSON")
        assert patient_fields(bare, [guess], Span) == [guess]
        assert (guess not in patient_fields(text, [guess], Span)) == valid
        crossing = Span(start, len(bare), "PERSON")
        assert crossing in patient_fields(text, [crossing], Span)


def test_straddling_guess_can_lose_only_fixed_separator_and_next_label():
    text = "ФИО: Леонид Сухов | Почта: адрес"
    end = text.index(" |")
    name = Span(5, end, "PERSON")
    crossing = Span(5, text.index(": адрес"), "PERSON")
    assert patient_fields(text, [crossing], Span) == [name]
    for kind in ("PERSON", "SECRET", "REMOVE", "URL"):
        longer = Span(5, len(text), kind)
        assert longer in patient_fields(text, [longer], Span)


def test_reviewed_matches_flag_moved_dropped_or_repeated_labels():
    import json
    from pathlib import Path
    import pytest
    from bench.phi.record_numbers import verify_matches

    ledger = json.loads((Path(__file__).parents[1] / "bench/phi/health_matches.json").read_text())
    entries = [tuple(item) for group in ledger.values() for item in group]
    assert len(entries) == 44 and len({item[0] for item in entries}) == 30
    verify_matches(entries)
    row, start, end, kind, count = entries[0]
    for altered in ([], [(row + 1, start, end, kind, count)], [(row, start, end, kind, count + 1)]):
        with pytest.raises(ValueError, match="Pinned health matches"):
            verify_matches(entries[1:] + altered)

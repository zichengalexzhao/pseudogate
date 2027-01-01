"""The PHI accuracy bench in bench/phi: its oracle, its intervals, its made-up traces and its gate.

Intent: a reproducible bench measures, for each of the 18 Safe Harbor identifier kinds in
45 CFR 164.514(b)(2)(i)(A)-(R), how many identifiers pseudogate leaves raw in text and JSON,
how many characters it removes that are not identifiers, and its time per 1,000 characters.
An identifier leaks when its exact text, or its JSON-escaped form, is in the reply. Leak
rates carry a 95% Wilson interval. A seeded generator writes made-up traces in four shapes
(LangChain message lists, LangGraph checkpoint-postgres rows, Langfuse observations, clinical
notes) with all 18 kinds planted, and a release may not leak more than the committed baseline.

Every person, number and place below is made up.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench.phi import kinds, run, score, traces

FIXTURES = Path(__file__).parent / "fixtures" / "phi_bench"


def test_wilson_interval_matches_worked_values():
    # Worked by hand from the Wilson score formula with z = 1.96.
    low, high = score.wilson(0, 10)
    assert low == 0.0 and high == pytest.approx(0.2775, abs=1e-4)
    low, high = score.wilson(5, 10)
    assert low == pytest.approx(0.2366, abs=1e-4) and high == pytest.approx(0.7634, abs=1e-4)
    assert score.wilson(0, 0) is None


def test_an_identifier_leaks_as_its_text_or_its_json_escaped_form():
    name = "Zoë Ó Briain"
    tool_args = json.dumps({"patient_name": name})  # as a chat model writes tool arguments: ë escapes
    langfuse_output = json.dumps({"role": "assistant", "tool_calls": [{"function": {"arguments": tool_args}}]})
    assert score.leaks(name, ["Seen today: Zoë Ó Briain, 93 y/o."])
    assert score.leaks(name, [tool_args])
    assert score.leaks(name, [langfuse_output])  # arguments as a JSON string inside JSON
    assert score.leaks(name, [b"\x91\xc7\x10\x05" + name.encode("utf-8")])  # msgpack bytes in a BYTEA column
    assert not score.leaks(name, ["Seen today: PERSON_1f0c2a9e4b7d6c35, 93 y/o.", json.dumps({"patient_name": "[X]"})])
    assert not score.leaks(" ", ["a reply with spaces"])  # a blank label cannot be found, so it never counts as left raw


def test_nemotron_labels_map_to_the_plan_kinds_and_ages_count_only_over_89():
    assert kinds.nemotron_kind("medical_record_number", "MRN-0042-7731") == "H"
    assert kinds.nemotron_kind("credit_debit_card", "4111 1111 1111 1111") == "J"
    assert kinds.nemotron_kind("user_name", "oona_h") == "R"
    assert kinds.nemotron_kind("company_name", "Vexholt Cooperage") == "A"  # the rule lists employers' identifiers
    assert kinds.nemotron_kind("age", "92 years") == "C"
    assert kinds.nemotron_kind("age", "89") is None
    assert kinds.nemotron_kind("state", "Oregon") is None
    assert set(kinds.NEMOTRON_LABELS.values()) == set(kinds.KINDS) - {"Q"}  # no Nemotron label is a face photo


def test_traces_are_the_same_for_the_same_seed():
    assert traces.digest(traces.generate(8)) == traces.digest(traces.generate(8))
    assert traces.digest(traces.generate(4)) == traces.digest(traces.generate(8)[:4])
    assert traces.digest(traces.generate(8, seed=7)) != traces.digest(traces.generate(8))


def test_every_shape_plants_all_18_kinds_each_found_in_its_own_trace():
    made = traces.generate(8)
    for shape in traces.SHAPES:
        planted = [p for t in made if t.shape == shape for p in t.planted]
        assert {p.kind for p in planted} == set(kinds.KINDS), shape
    for trace in made:
        cells = [v for _, values in trace.rows for v in values]
        assert all(score.leaks(p.text, cells) for p in trace.planted)
        photos = [p.text for p in trace.planted if p.kind == "Q"]
        assert photos and all(p.startswith("iVBORw0KGgo") for p in photos)  # base64 of a PNG's signature


def test_a_trace_whose_planted_value_also_stands_inside_other_text_is_drawn_again():
    zip_code = traces.Planted("B", "18050")
    version = "00000000000000000000000000000002.0.7927180502420579"  # a LangGraph channel version
    row = ("checkpoints", (json.dumps({"zip": "18050", "channel_versions": {"messages": version}}),))
    assert not traces.stands_alone(traces.Trace("langgraph", (row,), (zip_code,)))
    row = ("checkpoints", (json.dumps({"zip": "18050", "channel_versions": {"messages": version.replace("18050", "18051")}}),))
    assert traces.stands_alone(traces.Trace("langgraph", (row,), (zip_code,)))
    inside_planted = ("checkpoints", (json.dumps({"ts": "2026-09-05T16:01:33.833467+00:00", "last_visit": "2026-09-05"}),))
    planted = (traces.Planted("C", "2026-09-05T16:01:33.833467+00:00"), traces.Planted("C", "2026-09-05"))
    assert traces.stands_alone(traces.Trace("langgraph", (inside_planted,), planted))


def test_chat_shapes_keep_tool_call_arguments_and_langfuse_input_output_as_json_text():
    made = traces.generate(4)
    (langchain,) = [values for t in made for table, values in t.rows if table == "langchain_conversations"]
    entries = json.loads(langchain[1])
    assert [e["type"] for e in entries] == ["system", "human", "ai", "tool", "ai"]
    call = entries[2]["data"]["additional_kwargs"]["tool_calls"][0]["function"]["arguments"]
    assert isinstance(call, str) and json.loads(call) == entries[2]["data"]["tool_calls"][0]["args"]
    observations = [values for t in made for table, values in t.rows if table == "langfuse_observations"]
    assert len(observations) == 3
    for values in observations:
        assert isinstance(values[7], str) and isinstance(values[8], str)
        assert isinstance(json.loads(values[7]), (list, dict)) and isinstance(json.loads(values[8]), (list, dict))


def test_langgraph_messages_pack_as_langgraph_serializer_does():
    # The fixture is what JsonPlusSerializer.dumps_typed of langgraph-checkpoint 4.4.1 wrote
    # for these four langchain-core 1.9.6 messages: each a msgpack extension of type 5.
    text = (
        "Hi, this is Zoë Ó Briain. My MRN is 48213377 and my date of birth is 03/14/1931. "
        "Please call me at (503) 555-0142 or write to zoe.obriain@example.net about the visit on "
        "March 2, 2026; my insulin pump, serial HX-4471-2093, alarmed twice overnight and I am worried."
    )
    args = {"patient_name": "Zoë Ó Briain", "mrn": "48213377"}
    image = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4AQEDAPz/AP/Bu0kGAXgB/BIAAAAASUVORK5CYII="
    call = "call_Xq1Rk2Lm3Np4"
    messages = [
        traces.message("human", [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": image}}],
                       "lc_6f1d2c3a-8b4e-4f5a-9c7d-0e1f2a3b4c5d"),
        traces.message("ai", "", "lc_0a9b8c7d-6e5f-4a3b-8c1d-2e3f4a5b6c7d",
                       additional_kwargs={"tool_calls": [{"id": call, "type": "function",
                                                          "function": {"name": "lookup_patient", "arguments": json.dumps(args)}}]},
                       tool_calls=[{"name": "lookup_patient", "args": args, "id": call, "type": "tool_call"}]),
        traces.message("tool", json.dumps({"phone": "(503) 555-0142", "last_visit": "2026-03-02"}),
                       "lc_1b2c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e", name="lookup_patient", tool_call_id=call),
        traces.message("ai", "You're booked for March 16, 2026, Zoë.", "lc_2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f"),
    ]
    packed = traces.packb([traces.packed_message(m) for m in messages])
    assert packed == (FIXTURES / "langgraph_messages.msgpack").read_bytes()


def test_removed_counts_letters_and_digits_replaced_outside_identifiers():
    before = "Seen on 03/14/2026 for dizziness; MRN:48213377, BP 142/88."
    after = "Seen on DATE_5b1e0c9a7d3f2e41 for [X]; MRN:ID_0c1d2e3f4a5b6c7d, BP 142/88."
    removed = score.removed(before, after)
    assert "".join(before[i] for i in removed) == "03142026dizziness48213377"  # MRN, kept beside the token, is not removed
    tally = score.Tally()
    tally.cell(before, after, ["03/14/2026", "48213377"])
    assert (tally.removed_identifier_chars, tally.removed_other_chars) == (16, 9)
    assert (tally.identifier_chars, tally.other_chars) == (16, 28)  # Seen on for dizziness MRN BP 142 88


def _perfect(dataset: run.Dataset) -> dict:
    """Replies with every planted value, in every form, replaced by a token: what a perfect finder returns."""
    texts = sorted({f for case in dataset.cases for _, text in case.identifiers for f in score.forms(text)}, key=len, reverse=True)
    replies = {}
    for table, rows in dataset.tables.items():
        replies[table] = {}
        for row in rows:
            cells = []
            for value in row:
                for text in texts:
                    if isinstance(value, str):
                        value = value.replace(text, "PHI_0000000000000000")
                    elif isinstance(value, bytes):
                        value = value.replace(text.encode("utf-8"), b"PHI_0000000000000000")
                cells.append(value)
            replies[table][row[0]] = tuple(cells)
    return replies


def test_a_finder_that_removes_every_planted_value_scores_no_leaks_and_no_other_removal():
    dataset = run.load("traces", run.parse_args(["--traces", "8"]))
    tally = run.score(dataset, _perfect(dataset))
    assert sum(tally.leaked.values()) == 0 and sum(tally.identifiers.values()) > 0
    assert tally.removed_other_chars == 0 and tally.removed_identifier_chars > 0
    stored = {table: {row[0]: row for row in rows} for table, rows in dataset.tables.items()}
    unchanged = run.score(dataset, stored)
    assert unchanged.leaked == unchanged.identifiers
    assert unchanged.removed_identifier_chars == unchanged.removed_other_chars == 0


def _report(leaked: int, identifiers: int = 5960) -> dict:
    return {
        "sets": {"nemotron": {"seed": 20261221, "records": 1000, "revision": "b70ffaf5", "identifiers": identifiers}},
        "results": {"pseudogate": {"nemotron": {"leaked": leaked}}, "presidio-all": {"nemotron": {"leaked": 1377}}},
    }


def test_a_run_leaking_more_than_the_baseline_fails_and_fewer_is_reported():
    baseline = run.baseline_of(_report(2860))
    assert baseline["leaked"] == {"pseudogate": {"nemotron": 2860}}  # the presidio-all reference is not held to it
    assert run.compare(_report(2860), baseline) == ([], [])
    problems, _ = run.compare(_report(2861), baseline)
    assert problems == ["pseudogate on nemotron: 2861 identifiers left raw, more than the baseline's 2860"]
    problems, gains = run.compare(_report(2859), baseline)
    assert problems == [] and gains[0].startswith("pseudogate on nemotron: 2859 identifiers left raw, fewer")
    problems, _ = run.compare(_report(100, identifiers=114), baseline)
    assert len(problems) == 1 and problems[0].startswith("nemotron: this run's set")
    without = {**_report(2860), "results": {"presidio-all": {"nemotron": {"leaked": 1377}}}}
    problems, _ = run.compare(without, baseline)
    assert problems == ["pseudogate on nemotron: not run; the baseline check needs every system the baseline holds"]


def test_committed_baseline_gates_nemotron_with_company_names():
    # The pinned corpus has 5,960 other identifiers and 183 company names.
    baseline = json.loads(run.BASELINE.read_text(encoding="utf-8"))
    assert baseline["sets"]["nemotron"]["identifiers"] == 5_960 + 183
    assert "nemotron" in baseline["leaked"]["pseudogate"]


def test_bench_runs_the_traces_through_the_gateway_and_writes_both_reports(tmp_path, monkeypatch, detector):
    monkeypatch.setattr("pseudogate.cli.Detector", lambda: detector)
    code = run.main(["--sets", "traces", "--traces", "4", "--systems", "none", "pseudogate", "--out", str(tmp_path)])
    assert code == 0
    report = json.loads((tmp_path / "phi-bench.json").read_text(encoding="utf-8"))
    raw, cleaned = report["results"]["none"]["traces"], report["results"]["pseudogate"]["traces"]
    assert set(raw["per_kind"]) == set(kinds.KINDS)
    assert all(k["leaked"] == k["identifiers"] > 0 for k in raw["per_kind"].values())
    assert raw["removed_not_identifier_chars"] == 0 and raw["ms_per_1000_chars"] is None
    assert cleaned["leaked"] < cleaned["identifiers"] and cleaned["ms_per_1000_chars"] > 0
    assert cleaned["wilson95"][0] <= cleaned["rate"] <= cleaned["wilson95"][1]
    markdown = (tmp_path / "phi-bench.md").read_text(encoding="utf-8")
    assert "| Q. Full-face photos and comparable images | 4 |" in markdown


def test_bench_runs_when_finder_code_or_model_pins_change_and_before_each_release():
    # Intent: the bench runs when finder code or the model pin changes and before each release, not on every push.
    import yaml

    workflows = Path(__file__).parent.parent / ".github" / "workflows"
    bench = yaml.safe_load((workflows / "phi-bench.yml").read_text(encoding="utf-8"))
    triggers = bench[True]  # YAML 1.1 reads the key `on` as true
    assert set(triggers) == {"pull_request", "workflow_dispatch", "workflow_call"}
    paths = triggers["pull_request"]["paths"]
    assert {"src/pseudogate/freetext.py", "src/pseudogate/chatnames.py", "pyproject.toml", "uv.lock", "bench/**"} <= set(paths)
    release = yaml.safe_load((workflows / "release.yml").read_text(encoding="utf-8"))["jobs"]
    assert release["bench"]["uses"] == "./.github/workflows/phi-bench.yml"
    assert release["build"]["needs"] == "bench"


def test_exposure_screen_keeps_exact_gate_and_separates_possible_matches():
    audit = score.Exposure()
    labels = [("A", "Sampleton"), ("A", "River Stone"), ("B", "123-4567"), ("C", "Li")]
    reply = [json.dumps({"args": json.dumps(["Sampleton", "[X] Stone"])}), b"\xff1234567"]
    assert audit.record(labels, [v for _, v in labels], reply) == [True, False, False, False]
    audit.record([("A", "Northfield")], ["Northfield"], ["[X]"])
    result = audit.result()
    assert result["records"]["flagged"] == 1
    assert result["records"]["total"] == 2
    stats = result["labels"]
    assert stats["raw"] == stats["fragment"] == stats["reformatted"] == stats["short"] == 1
    assert stats["flagged"] == 3
    assert result["per_kind"]["A"]["fragment"] == 1
    assert "Sampleton" not in json.dumps(result)


def test_audit_does_not_join_json_fields_and_checks_annotation_quality():
    audit = score.Exposure()
    audit.record([("A", "WXYZ"), ("B", "ＡＢＣＤＥ")], ["WXYZ", "abcde"],
                 ['{"AB":"CD"}', "abc-de"], ["WXYZ", "abcde"])
    stats = audit.result()["labels"]
    assert stats["reformatted"] == 1  # only the full-width label
    assert stats["span_mismatch"] == stats["missing_from_source"] == 1
    split = score.Exposure()
    split.record([("A", "ABCD")], ["ABCD"], ['{"AB":"CD"}', "AB", "CD"])
    assert split.result()["labels"]["flagged"] == 0


def test_character_precision_and_recall_are_distinct_from_label_screen():
    tally = score.Tally()
    assert tally.result()["word_aligned_removal_precision"] is None
    assert tally.result()["word_aligned_removal_recall"] is None
    assert tally.result()["exposure"]["records"]["flagged_wilson95"] is None
    tally.cell("pay 1234", "[X]", ["1234"])
    assert tally.result()["word_aligned_removal_precision"] == pytest.approx(4 / 7)
    assert tally.result()["word_aligned_removal_recall"] == 1


def test_missing_reply_columns_fail_instead_of_counting_as_protected():
    dataset = run.Dataset("shop", {"shop": [(0, "Sampleton")]}, {},
                          [run.Case("row", (("A", "Sampleton"),), [("shop", 0)])], {})
    with pytest.raises(ValueError):
        run.score(dataset, {"shop": {0: (0,)}})


@pytest.mark.parametrize("engine", ["sqlite", "duckdb"])
def test_explicit_protection_in_structured_agent_sessions(engine, monkeypatch):
    from bench.phi import structured

    wire = []
    verify = structured.verify

    def capture(key, output):
        wire.append((key, output))
        return verify(key, output)

    monkeypatch.setattr(structured, "verify", capture)
    assert structured.measure(engine) == {"rows": 1000, "email": 1000, "person": 5, "nulls": 995}
    key, output = wire[0]
    catalog, detail, aggregate = output.splitlines()
    reply = json.loads(detail)
    reply["notes"] = ["患者199"]
    with pytest.raises(ValueError, match="Stored identifier"):
        verify(key, "\n".join([catalog, json.dumps(reply), aggregate]))
    reply["notes"] = []
    reply["rows"][0][1] += "partial"
    with pytest.raises(ValueError, match="Protected value"):
        verify(key, "\n".join([catalog, json.dumps(reply), aggregate]))


def test_fragment_overlap_is_reported_only_with_source_spans():
    original = "West clinic saw Westfield"
    case = run.Case("record", (("A", "Westfield"),), [("clinic", 0)], {("clinic", 0, 0): ((16, 25),)})
    dataset = run.Dataset("clinic", {"clinic": [(0, original)]}, {}, [case], {})

    def audit(reply):
        return run.score(dataset, {"clinic": {0: (0, reply)}}).result()["exposure"]["labels"]

    ambiguous = audit("West clinic saw [X]")
    assert ambiguous["fragment"] == ambiguous["fragment_in_background"] == 1
    partial = audit("West clinic saw [X]field")
    assert partial["fragment_checked"] == 1 and partial["fragment_in_background"] == 0
    case.spans.clear()
    unknown = audit("West clinic saw [X]")
    assert unknown["fragment"] == 1 and unknown["fragment_checked"] == 0


def test_unrelated_text_regression_fails_even_when_leak_count_improves():
    report = _report(2)
    measured = report["results"]["pseudogate"]["nemotron"]
    measured["removed_not_identifier_chars"] = 12
    baseline = run.baseline_of(report)
    measured.update(leaked=1, removed_not_identifier_chars=13)
    errors, gains = run.compare(report, baseline)
    assert len(errors) == len(gains) == 1 and "unrelated" in errors[0]


def test_trace_attribution_reconciles_and_never_reports_dynamic_keys():
    from bench.phi.attribution import Attribution

    audit = Attribution()
    tally = score.Tally()
    before = json.dumps([{"type": "tool", "name": "lookup_patient", "id": "call_12345",
                          "arguments": json.dumps({"private-key": "Miriam", "name": "lookup_patient"})}])
    after = json.dumps([{"type": "tool", "name": "changed", "id": "opaque",
                         "arguments": json.dumps({"changed": "hidden", "name": "lookup_patient"})}])
    tally.cell(before, after, ["Miriam"])
    audit.cell("langchain", "langchain_conversations.messages", before, after, ["Miriam"])
    result = audit.result(tally)
    assert all(v not in json.dumps(result) for v in ("private-key", "Miriam", "call_12345", "opaque"))
    counts = result["families"]["langchain"]
    assert counts["protect"] == 6 and counts["approved_changed"] == 13
    assert counts["links_unique_replacement"] == 1
    assert result["paths"]["langchain_conversations.messages[].arguments.name"]["unknown"] == 13


def test_trace_link_splits_and_collisions_are_not_preserved():
    from bench.phi.attribution import Attribution

    audit = Attribution()
    tally = score.Tally()
    for source, reply in [("a", "x"), ("a", "y"), ("b", "y"), ("c", "c"), ("d", None)]:
        audit.cell("langgraph", "checkpoints.thread_id", source, reply, [])
        tally.cell(source, reply, [])
    counts = audit.result(tally)["families"]["langgraph"]
    assert counts["distinct_links"] == 4
    assert counts["links_unique_replacement"] == 0 and counts["links_raw_same_path"] == 1


def test_family_loss_cannot_be_offset_by_another_family_or_a_changed_denominator():
    from bench.phi.attribution import limits, regressions

    families = {"one": {"approved": 100, "approved_changed": 4, "distinct_links": 2,
                        "links_unique_replacement": 2}, "two": {"approved": 50, "approved_changed": 4}}
    expected = limits(families)
    assert not regressions(expected, families)
    families["one"].update(approved_changed=5, links_raw_same_path=1, links_unique_replacement=1)
    families["two"].update(approved_changed=0, approved=51)
    assert len(regressions(expected, families)) == 4
    assert regressions(expected, {})


def test_residence_controls_reject_fragments_even_in_other_records_and_identity_changes():
    from bench.phi import residence

    notes = [text.replace("New York", "").replace("Albany", "").replace("Cedar Rapids", "")
             for text in residence.NOTES]
    notes[8] = notes[8].replace("Port Arthur", "").replace("Sylvia Brookstone", "alias")
    rows = [(i, note, json.dumps({"phone": f"alias{i % 2}"})) for i, note in enumerate(notes)]
    assert residence.verify(rows)["notes"] == 9
    for note, details in (
        (notes[0] + " 555.9468", rows[0][2]),
        (notes[0] + " York", rows[0][2]),
        (notes[0], json.dumps({"phone": "alias1"})),
        ("", rows[0][2]),
    ):
        with pytest.raises(ValueError):
            residence.verify([(0, note, details), *rows[1:]])


def test_shared_download_cache_checks_before_replacing(tmp_path, monkeypatch):
    import hashlib
    import io
    import urllib.request

    from bench.phi.nemotron import fetch

    payload = b"synthetic benchmark fixture"
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / "cache" / "fixture"
    calls = []

    def download(url, timeout):
        calls.append(url)
        return io.BytesIO(payload)

    monkeypatch.setattr(urllib.request, "urlopen", download)
    for _ in range(2):
        assert fetch("fixture", digest, path).read_bytes() == payload
    assert calls == ["fixture"]
    path.write_bytes(b"stale")
    with pytest.raises(RuntimeError, match="SHA-256"):
        fetch("fixture", "0" * 64, path)
    assert path.read_bytes() == b"stale"
    assert list(path.parent.iterdir()) == [path]
    assert fetch("fixture", digest, path).read_bytes() == payload

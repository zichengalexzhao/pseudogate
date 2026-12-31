import json

import pytest

from bench.agent_tasks.journals import summarize


def test_closed_session_still_needs_review(tmp_path):
    events = [
        {"session": 3},
        {"id": 3, "tool": "run_query", "result": {"ok": True, "text": "example"}},
        {"id": 3, "answer": 146, "elapsed_ms": 100},
        {"closed": True},
    ]
    path = tmp_path / "3.jsonl"
    path.write_text("\n".join(map(json.dumps, events)))
    assert summarize(tmp_path, {})["results"][2]["outcome"] == "unverified"
    report = summarize(tmp_path, {"3": {"leak": False, "sources_verified": True}})
    assert report["results"][2]["outcome"] == "pass"
    assert report["context_tokens"] is None
    assert "example" not in json.dumps(report)
    path.write_text("\n".join(map(json.dumps, events[:-1])))
    with pytest.raises(ValueError, match="incomplete"):
        summarize(tmp_path, {})


def test_missing_turn_is_not_a_complete_session(tmp_path):
    events = [{"session": 6}, {"id": 6, "answer": 6}, {"closed": True}]
    (tmp_path / "6.jsonl").write_text("\n".join(map(json.dumps, events)))
    with pytest.raises(ValueError, match="sequence"):
        summarize(tmp_path, {})


@pytest.mark.parametrize("value, outcome", [
    ({"answer": "223.03", "explanation": "Delivered only."}, "pass"),
    ({"answer": [1006, "223.03"], "explanation": "Delivered only."}, "fail"),
    ({"answer": "223.03", "explanation": "Delivered only.", "id": 1006}, "fail"),
    ({"answer": "223.03", "explanation": 1006}, "fail"),
])
def test_private_explanation_preserves_strict_amount_check(tmp_path, value, outcome):
    events = [
        {"session": 17},
        {"id": 17, "answer": value, "elapsed_ms": 10},
        {"closed": True},
    ]
    (tmp_path / "17.jsonl").write_text("\n".join(map(json.dumps, events)))
    report = summarize(tmp_path, {"17": {"leak": False, "sources_verified": True}})
    assert report["results"][16]["outcome"] == outcome
    assert "Delivered only" not in json.dumps(report)

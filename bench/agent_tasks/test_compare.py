import json

import pytest

from bench.agent_tasks.compare import compare, prompt_digest
from bench.agent_tasks.test_run import receipt


def run(arm, usage=100):
    tool = "sql" if arm == "direct" else "run_query"
    rows = [dict(receipt(i, answer), tools=[tool, tool], context_tokens=usage, unnecessary_calls=1)
            for i, answer in [(3, 146), (4, 40)]]
    rows.append(dict(receipt(24, "private answer"), tools=[], review_pass=True))
    return dict(arm=arm, fresh_sessions=True, prompts=prompt_digest(), model="test", effort="low",
                budget="1000", engine="duckdb", fixture="shop", token_meter="test", labels={}, rows=rows)


def test_only_common_correct_analytical_turns_count():
    a, b = run("gateway", 70), run("direct")
    a["rows"][0]["unnecessary_calls"] = 0
    report = compare(a, b)
    assert report["paired"] == [3, 4]
    assert report["median_context_tokens"]["reduction_percent"] == 30
    assert report["unnecessary_calls"]["reduction_percent"] == 50
    assert report["gateway"]["policy"]["pass"] == 1
    assert "private answer" not in json.dumps(report)
    b["rows"][0]["sources_verified"] = False
    a["rows"][1]["answer"] = 41
    report = compare(a, b)
    assert not report["paired"] and report["median_context_tokens"]["reduction_percent"] is None


def test_incomplete_usage_and_zero_denominators_do_not_estimate_savings():
    a, b = run("gateway"), run("direct", 0)
    del a["rows"][1]["unnecessary_calls"]
    report = compare(a, b)
    assert report["unnecessary_calls"]["missing"] == [4]
    assert report["unnecessary_calls"]["reduction_percent"] is None
    assert report["median_context_tokens"]["reduction_percent"] is None
    b["rows"][0]["context_tokens"] = None
    assert compare(a, b)["median_context_tokens"]["missing"] == [3]


@pytest.mark.parametrize("field", ["effort", "budget", "model", "prompts", "engine", "fixture",
                                  "token_meter", "arm", "fresh_sessions"])
def test_only_matched_runs(field):
    with pytest.raises(ValueError):
        compare(run("gateway"), dict(run("direct"), **{field: "different"}))


def test_invalid_review_and_direct_tool():
    b = run("direct")
    b["rows"][0]["unnecessary_calls"] = 3
    with pytest.raises(ValueError):
        compare(run("gateway"), b)
    b["rows"][0]["tools"] = ["schema"] * 3
    with pytest.raises(ValueError):
        compare(run("gateway"), b)


def test_private_journals_use_observer_usage_only(tmp_path):
    from bench.agent_tasks.compare import load_run

    for arm, tool in (("gateway", "run_query"), ("direct", "sql")):
        directory = tmp_path / arm
        directory.mkdir()
        manifest = run(arm)
        del manifest["rows"], manifest["labels"]
        manifest.update(journals=".", reviews="reviews.json")
        (directory / "manifest.json").write_text(json.dumps(manifest))
        reviews = {"3": {"sources_verified": True, "leak": False, "unnecessary_calls": 0, "context_tokens": 153}}
        (directory / "reviews.json").write_text(json.dumps(reviews))
        events = [{"session": 3, "arm": arm}, {"id": 3, "tool": tool, "result": {"ok": True, "text": "private"}},
                  {"id": 3, "answer": 146, "elapsed_ms": 10, "context_tokens": 1}, {"closed": True}]
        (directory / "3.jsonl").write_text("\n".join(map(json.dumps, events)))
    result = compare(*(load_run(tmp_path / arm / "manifest.json") for arm in ("gateway", "direct")))
    assert result["paired"] == [3]
    assert result["median_context_tokens"]["gateway"] == 153
    assert "private" not in json.dumps(result)

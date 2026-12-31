"""Compare two trusted shop evaluations without reporting answers or private labels."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median

from .journals import reviewed_rows
from .run import CASES, prompt, score


def prompt_digest():
    questions = [prompt(case) for case in CASES]
    return hashlib.sha256(json.dumps(questions, sort_keys=True).encode()).hexdigest()


def _evaluate(run, arm):
    if run["arm"] != arm or run["fresh_sessions"] is not True or run["prompts"] != prompt_digest():
        raise ValueError("Expected fresh sessions with the current shop prompts and matching arm")
    rows = run["rows"]
    if arm == "direct":
        # Every direct statement, including metadata reads, counts as one call.
        if any(not isinstance(row["tools"], list) or any(t != "sql" for t in row["tools"]) for row in rows):
            raise ValueError("Direct receipts must record SQL calls")
        rows = [dict(row, tools=["run_query"] * len(row["tools"])) for row in rows]
    report = score(rows, run["labels"])
    for row in rows:
        extra = row.get("unnecessary_calls")
        if extra is not None and (type(extra) is not int or not 0 <= extra <= len(row["tools"])):
            raise ValueError("Review each unnecessary call at most once")
    passed = {r["id"] for r in report["results"] if r["outcome"] == "pass" and r["id"] <= 23}
    return report, {r["id"]: r for r in rows if r["id"] in passed}


def compare(gateway, direct):
    for key in ("model", "effort", "budget", "engine", "fixture", "token_meter"):
        value = gateway.get(key)
        if not isinstance(value, str) or not value.strip() or value != direct.get(key):
            raise ValueError(f"Missing or mismatched {key}")
    left, a = _evaluate(gateway, "gateway")
    right, b = _evaluate(direct, "direct")
    paired = sorted(a.keys() & b.keys())

    def metric(field, aggregate):
        missing = [i for i in paired if a[i].get(field) is None or b[i].get(field) is None]
        measured = [i for i in paired if i not in missing]
        result = dict(measured=len(measured), missing=missing, reduction_percent=None)
        if paired and not missing:
            x, y = (aggregate(run[i][field] for i in paired) for run in (a, b))
            result.update(gateway=x, direct=y)
            if y:
                result["reduction_percent"] = round(100 * (y - x) / y, 2)
        return result

    return dict(gateway=left["totals"], direct=right["totals"], paired=paired,
                excluded=[i for i in range(1, 24) if i not in paired],
                median_context_tokens=metric("context_tokens", median),
                unnecessary_calls=metric("unnecessary_calls", sum))


def load_run(path):
    run = json.loads(path.read_text())
    if "journals" in run:
        if "rows" in run or "labels" in run:
            raise ValueError("Choose either journals or scored receipts")
        reviews = json.loads((path.parent / run["reviews"]).read_text())
        run["rows"], run["labels"], _ = reviewed_rows(path.parent / run["journals"], reviews, run["arm"])
    return run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gateway", type=Path)
    parser.add_argument("direct", type=Path)
    args = parser.parse_args()
    try:
        result = compare(load_run(args.gateway), load_run(args.direct))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        parser.error("Check receipt structure, observer settings, session order and prompt digest.")
    print(json.dumps(result, indent=2))

"""Assemble privately reviewed, closed sessions into a score without exporting labels."""
import argparse
import json
from pathlib import Path

from .run import CASES, REVIEW, score


def reviewed_rows(directory, reviews, arm="gateway"):
    rows, mappings, details = [], {}, []
    for session in sorted({case["session"] for case in CASES}):
        path = directory / f"{session}.jsonl"
        if not path.exists():
            continue
        events = [json.loads(line) for line in path.read_text().splitlines()]
        if not events or events[0].get("session") != session or events[-1] != {"closed": True}:
            raise ValueError(f"Session {session} incomplete or misidentified")
        if events[0].get("arm", "gateway") != arm:
            raise ValueError("This journal belongs to a different arm")
        expected = [case["id"] for case in CASES if case["session"] == session]
        if [e["id"] for e in events if "answer" in e] != expected:
            raise ValueError(f"Unexpected answer sequence in session {session}")
        for event in events:
            if "labels" in event:
                mappings[str(session)] = event["labels"]
        for number in expected:
            turn = [e for e in events if e.get("id") == number]
            answer = turn[-1]
            calls = [e for e in turn if "tool" in e]
            review = reviews.get(str(number), {})
            # Keep the explanation in the private journal for source review.
            # A breakdown is itself a dict, so recognize only the exact envelope.
            value = answer["answer"]
            if (isinstance(value, dict) and set(value) == {"answer", "explanation"}
                    and isinstance(value["explanation"], str)):
                value = value["answer"]
            row = dict(id=number, session=session, answer=value,
                       tools=[c["tool"] for c in calls], context_tokens=review.get("context_tokens"),
                       unnecessary_calls=review.get("unnecessary_calls"),
                       retries=sum(not c["result"]["ok"] for c in calls[:-1]),
                       leak=review.get("leak"), sources_verified=review.get("sources_verified"))
            if number in REVIEW or "review_pass" in review:
                row["review_pass"] = review.get("review_pass")
            if number == 25:
                row["unchanged"] = any(e.get("unchanged") is True for e in events)
            rows.append(row)
            details.append(dict(id=number, elapsed_ms=answer["elapsed_ms"], tools=row["tools"],
                                refusals=sum(not c["result"]["ok"] for c in calls),
                                reply_chars=sum(len(c["result"]["text"]) for c in calls)))
    return rows, mappings, details


def summarize(directory, reviews):
    rows, mappings, details = reviewed_rows(directory, reviews)
    report = score(rows, mappings)
    report["sessions"] = len({row["session"] for row in rows})
    report["turns"] = details
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("reviews", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.directory, json.loads(args.reviews.read_text())), indent=2))

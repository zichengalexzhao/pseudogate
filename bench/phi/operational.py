"""Additional default-policy gate for the frozen trace families, independent of live data."""

from __future__ import annotations

import hashlib
import json
import random
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from pseudogate.audit import Entry
from pseudogate.gateway import GatewayError
from pseudogate.cli import build_gateway, parse_args
from pseudogate.fakes import Fakes

from . import attribution, run, score

MANIFEST = "5e3f1e1baed21390612c90e2492884632a4f16150d4b67bed237ae7ea4157e3e"
EXPECTED = {
    200: dict(langchain=33650, langgraph=61850, langfuse=33200, note=754),
    50: dict(langchain=8749, langgraph=16081, langfuse=7968, note=190),
}


def manifest():
    root = Path(__file__).resolve().parents[2]
    raw = Path(__file__).with_name("manifest-v1.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != MANIFEST:
        raise ValueError("Frozen action manifest changed")
    data = json.loads(raw)
    for path, digest in data["source"].items():
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != digest:
            raise ValueError("Frozen fixture or attribution changed")
    return data


def measure(dataset, replies, policy):
    """Match each approved key and literal at its original path. Never credit a replacement."""
    groups = defaultdict(Counter)
    links = defaultdict(list)
    source = {t: {row[0]: row[1:] for row in rows} for t, rows in dataset.tables.items()}
    for case in dataset.cases:
        counts = groups[case.group]
        for table, index in case.rows:
            for (column, _), before, after in zip(
                dataset.columns[table], source[table][index], replies[table][index][1:], strict=True
            ):
                if isinstance(before, bytes):
                    counts["binary_excluded"] += 1
                if not isinstance(before, str):
                    continue
                field = table + "." + column
                mask = score.identifier_mask(score.visible(before), [v for _, v in case.identifiers])
                reply = dict(attribution.leaves(after)) if isinstance(after, str) else {}
                offset = 0
                for (path, key), text in attribution.leaves(before):
                    role = attribution.action(field, path, key, text)
                    new = reply.get((path, key))
                    if role == "link":
                        links[case.group, text].append(new)
                    task = field == "checkpoint_writes.task_path"
                    if (key and text not in policy["fixed_keys"]) or (task and text not in policy["task_paths"]):
                        raise ValueError("Unclassified operational element")
                    if role == "approved" or key or task:
                        size = sum(ch.isalnum() and not mask[offset + j] for j, ch in enumerate(text))
                        counts["operational"] += size
                        counts["lost"] += size if new != text else 0
                    offset += len(text) + 1
    originals = {v for _, v in links}
    reverse = defaultdict(set)
    for (_, original), replacements in links.items():
        for value in replacements:
            reverse[value].add(original)
    for (family, _), values in links.items():
        if not values[0] or len(set(values)) != 1 or values[0] in originals or len(reverse[values[0]]) != 1:
            raise ValueError("Link missing, raw, split or merged")
        groups[family]["repeated" if len(values) > 1 else "singleton"] += 1
    return groups


def validate(groups, count):
    if {family: c["operational"] for family, c in groups.items()} != EXPECTED[count]:
        raise ValueError("Unexpected coverage")
    for family, counts in groups.items():
        if 20 * counts["lost"] >= counts["operational"]:
            raise ValueError(f"Operational loss at or above 5% in {family}")


def check(folder, policy, seed, count, digest):
    dataset = run.load("traces", run.parse_args(["--traces", str(count), "--seed", seed]))
    if dataset.about["digest"] != digest:
        raise ValueError("Unexpected source traces")
    database = folder / "traces.duckdb"
    run.write_duckdb(database, [dataset])
    config = folder / "phi.yaml"
    public = "".join(f"  - {table}.bench_row\n" for table in dataset.tables)
    limit = max(map(len, dataset.tables.values()))
    replies, monitor = query_tables(database, config, public, limit, dataset, seed, block=False)
    _, blocking = query_tables(database, config, public, limit, dataset, seed, block=True)
    for table, observation in monitor.items():
        if observation["status"] != blocking[table]["status"]:
            raise ValueError("Inspection differed between policies")
    print(seed, json.dumps(dict(monitor=monitor, block=blocking), sort_keys=True))
    if sum(run.score(dataset, replies).leaked.values()):
        raise ValueError("Exact planted label match")
    groups = measure(dataset, replies, policy)
    print(seed, json.dumps(groups, sort_keys=True))
    validate(groups, count)
    # Preserve the monitor score even if a newly detected signal needs review.
    if any(item["status"] != "no-match" for item in monitor.values()):
        raise ValueError("Review new inspection warnings or incomplete projections on the frozen fixtures")


def query_tables(database, config, public, limit, dataset, seed, *, block):
    """One fresh gateway per policy. Status comes from the live query before serialization."""
    families = {table: case.group for case in dataset.cases for table, _ in case.rows}
    stats = {}
    config.write_text(f'block_sensitive_output: {str(block).lower()}\ndetect: "off"\nmax_rows: {limit}\npublic:\n{public}')
    gateway = build_gateway(parse_args(["--duckdb", str(database), "--config", str(config), "--phi"]))
    replies = {}
    try:
        if gateway.block_sensitive_output is not block:
            raise ValueError("Gateway did not activate the requested inspection policy")
        if gateway.phi_cleaner is None:
            raise RuntimeError("Install the phi extra")
        gateway.phi.fakes = gateway.phi_cleaner.fakes = Fakes(gateway.key, random.Random(int(seed)))
        for table, rows in dataset.tables.items():
            counts = stats[table] = dict(family=families[table], withheld=0, controls=1, control_withheld=0)
            for control in (False, True):
                sql = f"SELECT COUNT(*) FROM {table}" if control else f"SELECT * FROM {table} ORDER BY bench_row"
                entry = Entry("phi-bench", sql, phi=True)
                try:
                    result = gateway.query(sql, entry.tool, entry=entry)
                except GatewayError as exc:
                    if not block or exc.reason != "output-inspection" or entry.outcome != "withheld":
                        raise
                    counts["control_withheld" if control else "withheld"] += 1
                    result = None
                if entry.inspection not in {"no-match", "possible-match", "incomplete"}:
                    raise ValueError("Missing or failed live inspection")
                if (result is None) != (block and entry.inspection != "no-match"):
                    raise ValueError("Output policy did not match inspection")
                if control:
                    if result is None or entry.inspection != "no-match" or result.rows != [(len(rows),)]:
                        raise ValueError("Safe count flagged, withheld or incorrect")
                    continue
                counts["status"] = entry.inspection
                if result is not None:
                    if result.truncated or [r[0] for r in result.rows] != sorted(r[0] for r in rows):
                        raise ValueError("Missing, extra or reordered events")
                    replies[table] = {r[0]: r for r in result.rows}
    finally:
        gateway.backend.close()
    return replies, stats


if __name__ == "__main__":
    policy = manifest()
    print("Scorer SHA-256", {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                             for name in ("operational.py", "score.py", "run.py", "manifest-v1.json")})
    for seed, (count, digest) in policy["fixtures"].items():
        with tempfile.TemporaryDirectory() as folder:
            check(Path(folder), policy, seed, count, digest)

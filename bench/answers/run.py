"""Run the answer bench: each query in queries.yaml straight on the database and through pseudogate."""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import yaml

from .classify import (
    CHANGED,
    CLASSES,
    AmbiguousPairing,
    REFUSED_WAY_FORWARD,
    TITLES,
    Answer,
    Refusal,
    Tokens,
    Verdict,
    classify,
    worse,
)
from .databases import DATABASES, DEMOS, available, demos

QUERIES = Path(__file__).with_name("queries.yaml")
BASELINE = Path(__file__).with_name("baseline.json")
REPORT = "answer-bench"
# Tokens depend on the key; a fixed one keeps them the same run to run, so reports can be compared.
BENCH_KEY = "pseudogate-answer-bench-fixed-key-not-a-secret"
AREAS = {
    "whole-table": "whole-table read",
    "join": "join",
    "window": "window",
    "date-math": "date math",
    "percentile": "percentile",
    "top-n": "top-N per group",
    "cohort": "cohort count",
    "set-operation": "set operation",
    "cte": "CTE",
    "string-personal": "string function on a personal column",
    "string-other": "string function on another column",
    "known-value": "filter on a known value",
    "free-text": "free-text read",
}
MAX_ROWS = 100  # both demo configs set max_rows: 100
PACKAGES = ("pseudogate", "duckdb", "sqlglot", "presidio-analyzer", "psycopg", "pymysql")

logger = logging.getLogger("bench.answers")


class QueryListError(Exception):
    """The list asks for something the bench cannot measure, such as a query the database itself rejects."""


@dataclass(frozen=True)
class Query:
    id: str
    demo: str
    area: str
    ask: str
    sql: dict[str, str | None]  # database -> SQL, None where the list skips it
    ordered: bool = False
    anchor: bool = False
    follow_up: dict[str, str | None] | None = None
    before: str | None = None

    def sql_for(self, database: str) -> str | None:
        return self.sql[database]

    def follow_up_for(self, database: str) -> str | None:
        return self.follow_up[database] if self.follow_up else None


def load_queries(path: Path = QUERIES) -> list[Query]:
    entries = yaml.safe_load(path.read_text(encoding="utf-8"))
    queries, seen = [], set()
    for entry in entries:
        name = entry.get("id")
        if not name or name in seen:
            raise QueryListError(f"{path.name}: every query needs an id of its own (found {name!r})")
        seen.add(name)
        unknown = set(entry) - {"id", "demo", "area", "ask", "sql", *DATABASES, "skip", "ordered", "anchor", "follow_up", "before"}
        if unknown:
            raise QueryListError(f"{name}: unknown keys {sorted(unknown)}")
        if entry.get("demo") not in DEMOS or entry.get("area") not in AREAS or not entry.get("sql") or not entry.get("ask"):
            raise QueryListError(f"{name}: needs demo ({', '.join(DEMOS)}), area ({', '.join(AREAS)}), ask and sql")
        if entry.get("anchor") and not entry.get("ordered"):
            raise QueryListError(f"{name}: a whole-table read that pins tokens must be ordered by the table's key")
        follow_up = entry.get("follow_up")
        if follow_up is not None and not (isinstance(follow_up, dict) and follow_up.get("sql")):
            raise QueryListError(f"{name}: follow_up needs sql")
        queries.append(Query(
            id=name,
            demo=entry["demo"],
            area=entry["area"],
            ask=entry["ask"].strip(),
            sql=_by_database(entry, entry.get("skip") or {}),
            ordered=bool(entry.get("ordered")),
            anchor=bool(entry.get("anchor")),
            follow_up=_by_database(follow_up, entry.get("skip") or {}) if follow_up else None,
            before=(entry.get("before") or "").strip() or None,
        ))
    return queries


def _by_database(entry: dict, skip: dict) -> dict[str, str | None]:
    return {db: None if db in skip else " ".join(str(entry.get(db) or entry["sql"]).split()) for db in DATABASES}


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m bench.answers",
        description="Run each query of the answer bench straight on the database and through pseudogate, and put "
        "each pair in a class: same, same through tokens, refused with a way forward, refused bare or changed.",
    )
    parser.add_argument(
        "--databases", nargs="+", choices=DATABASES, default=None,
        help="databases to run on (default: duckdb, sqlite, and postgres and mysql when their test variables are set)",
    )
    parser.add_argument("--out", type=Path, default=Path("bench-results"), help="folder for the reports (default bench-results)")
    parser.add_argument("--baseline", type=Path, help="fail when a query's class is worse than this baseline file's")
    parser.add_argument("--write-baseline", type=Path, metavar="FILE", help="write this run's classes into FILE")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    databases = args.databases or available()
    queries = load_queries()
    # The gateway logs every query, and Presidio warns about languages it skips; neither is the bench's.
    quiet = {name: logging.getLogger(name) for name in ("pseudogate", "presidio-analyzer")}
    levels = {name: log.level for name, log in quiet.items()}
    for log in quiet.values():
        log.setLevel(logging.ERROR)
    try:
        results = {database: run_database(database, queries) for database in databases}
    except QueryListError as error:
        logger.error("%s", error)
        return 2
    finally:
        for name, log in quiet.items():
            log.setLevel(levels[name])
    report = build_report(queries, results)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"{REPORT}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown = render_markdown(report)
    (args.out / f"{REPORT}.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    logger.info("wrote %s and %s", args.out / f"{REPORT}.json", args.out / f"{REPORT}.md")
    # Read before writing: --baseline and --write-baseline may name the same file.
    baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else {}
    if args.write_baseline:
        write_baseline(args.write_baseline, report)
        logger.info("wrote the baseline %s", args.write_baseline)
    problems, gains = compare(report, baseline)
    for line in gains:
        logger.info("%s", line)
    for line in problems:
        logger.error("%s", line)
    return 1 if problems else 0


def run_database(database: str, queries: list[Query], environ=os.environ) -> dict[str, dict]:
    """Each query's class on one database, the follow-up's beside it where one ran."""
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="answer-bench-") as folder:
        with demos(database, Path(folder), environ) as places:
            for demo in DEMOS:
                mine = [q for q in queries if q.demo == demo and q.sql_for(database)]
                place = places[demo]
                direct = read_direct(place, mine, database)
                through = read_through(place, mine, database, demo, Path(folder))
                results.update(classify_all(mine, direct, through, database))
    counts = Counter(r["class"] for r in results.values())
    logger.info("%s: %s", database, ", ".join(f"{counts[c]} {TITLES[c].lower()}" for c in CLASSES))
    return results


def _statements(query: Query, database: str) -> list[str]:
    return [s for s in (query.sql_for(database), query.follow_up_for(database)) if s]


def read_direct(place, queries: list[Query], database: str) -> dict[str, Answer]:
    connection = place.direct()
    answers: dict[str, Answer] = {}
    try:
        for query in queries:
            for sql in _statements(query, database):
                try:
                    answers[sql] = connection.run(sql)
                except Exception as error:
                    raise QueryListError(f"{query.id} on {database}: the database itself rejected {sql!r}: {error}") from None
                if len(answers[sql].rows) > MAX_ROWS:
                    raise QueryListError(
                        f"{query.id} on {database}: returns {len(answers[sql].rows)} rows, over the demos' max_rows of "
                        f"{MAX_ROWS}, so pseudogate would cut it; add a LIMIT or a GROUP BY"
                    )
    finally:
        connection.close()
    return answers


def read_through(place, queries: list[Query], database: str, demo: str, folder: Path) -> dict[str, Answer | Refusal]:
    config = _config(demo, folder)
    detected = folder / f"{database}-{demo}.detected.yaml"
    statements = [sql for query in queries for sql in _statements(query, database)]
    return answers_through([*place.source, "--config", str(config), "--detected-file", str(detected)], statements)


def answers_through(argv: list[str], statements: list[str]) -> dict[str, Answer | Refusal]:
    """Each statement's answer from a gateway started with the server options ``argv``, as run_query gives it."""
    from pseudogate.cli import build_gateway, parse_args as gateway_args
    from pseudogate.gateway import GatewayError
    from pseudogate.tokens import KEY_ENV

    saved = os.environ.get(KEY_ENV)
    os.environ[KEY_ENV] = BENCH_KEY
    try:
        gateway = build_gateway(gateway_args(argv))
    finally:
        if saved is None:
            del os.environ[KEY_ENV]
        else:
            os.environ[KEY_ENV] = saved
    answers: dict[str, Answer | Refusal] = {}
    try:
        if gateway.scan:
            gateway.scan.join()  # the value scan decides which columns are tokens; every query waits for it
        if gateway.hints:
            gateway.hints.join()
        for sql in statements:
            try:
                result = gateway.query(sql, "run_query", "answer-bench")
            except GatewayError as error:
                answers[sql] = Refusal(str(error), error.reason)
            else:
                answers[sql] = Answer(tuple(result.columns), tuple(tuple(row) for row in result.rows))
    finally:
        gateway.backend.close()
    return answers


def _config(demo: str, folder: Path) -> Path:
    """The demo's own config, but the clinic's without PHI mode (see bench/answers/README.md)."""
    from pseudogate.demo import CLINIC_CONFIG, DEMO_CONFIG

    if demo == "shop":
        return DEMO_CONFIG
    settings = yaml.safe_load(CLINIC_CONFIG.read_text(encoding="utf-8"))
    settings.pop("phi", None)
    path = folder / "clinic.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return path


def classify_all(queries: list[Query], direct: dict, through: dict, database: str) -> dict[str, dict]:
    """Whole-table reads first: what each token stands for there holds for every later query."""
    known = Tokens()
    results: dict[str, dict] = {}

    def verdict_on(query: Query, sql: str) -> Verdict:
        try:
            return classify(direct[sql], through[sql], ordered=query.ordered, known=known)
        except AmbiguousPairing as error:
            raise QueryListError(f"{query.id} on {database}: {error}; select a key or order the rows") from None

    for query in sorted(queries, key=lambda q: not q.anchor):
        verdict = verdict_on(query, query.sql_for(database))
        if query.anchor and verdict.tokens is not None:
            known = verdict.tokens
        result = {"class": verdict.cls, "detail": verdict.detail}
        follow_up = query.follow_up_for(database)
        if verdict.cls == REFUSED_WAY_FORWARD and follow_up:
            then = verdict_on(query, follow_up)
            result["follow_up"] = {"class": then.cls, "detail": then.detail}
            result["class"] = worse(verdict.cls, then.cls)
        results[query.id] = result
    return {q.id: results[q.id] for q in queries}


def build_report(queries: list[Query], results: dict[str, dict[str, dict]]) -> dict:
    listed = {q.id: q for q in queries}
    databases = {}
    for database, found in results.items():
        counts = Counter(r["class"] for r in found.values())
        databases[database] = {
            "queries_run": len(found),
            "counts": {c: counts[c] for c in CLASSES},
            "results": {
                name: {"demo": listed[name].demo, "area": listed[name].area, **result} for name, result in found.items()
            },
        }
    return {
        "bench": "answers",
        "format": 1,
        "classes": TITLES,
        "queries": {
            q.id: {"demo": q.demo, "area": q.area, "ask": q.ask, "sql": q.sql, "ordered": q.ordered,
                   "follow_up": q.follow_up, "before": q.before}
            for q in queries
        },
        "versions": _versions(),
        "databases": databases,
    }


def _versions() -> dict:
    found = {"python": platform.python_version(), "platform": platform.platform(terse=True)}
    for package in PACKAGES:
        try:
            found[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            found[package] = None
    try:
        found["commit"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, cwd=Path(__file__).parent
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        found["commit"] = None
    return found


def write_baseline(path: Path, report: dict) -> None:
    """Each query's class on each database run, kept beside the classes of databases not run."""
    baseline = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for database, found in report["databases"].items():
        baseline[database] = {name: result["class"] for name, result in found["results"].items()}
    path.write_text(json.dumps(dict(sorted(baseline.items())), indent=2) + "\n", encoding="utf-8")


def compare(report: dict, baseline: dict) -> tuple[list[str], list[str]]:
    """Lines saying which queries fail the bench, and which do better than the baseline."""
    problems, gains = [], []
    for database, found in report["databases"].items():
        held = baseline.get(database, {})
        for name, result in found["results"].items():
            now, before = result["class"], held.get(name)
            if now == CHANGED:
                problems.append(f"{database} {name}: changed: {result['detail']}")
            elif before is not None and CLASSES.index(now) > CLASSES.index(before):
                problems.append(f"{database} {name}: {TITLES[now].lower()}, worse than the baseline's {TITLES[before].lower()}")
            elif before is not None and CLASSES.index(now) < CLASSES.index(before):
                gains.append(
                    f"{database} {name}: {TITLES[now].lower()}, better than the baseline's {TITLES[before].lower()}; "
                    "write a new baseline with --write-baseline to keep the gain"
                )
        if baseline:
            gone = sorted(set(held) - set(found["results"]))
            new = sorted(set(found["results"]) - set(held))
            if gone:
                gains.append(f"{database}: the baseline holds queries this run did not: {', '.join(gone)}")
            if new:
                gains.append(f"{database}: queries with no baseline class yet: {', '.join(new)}; write one with --write-baseline")
    return problems, gains


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def render_markdown(report: dict) -> str:
    databases = list(report["databases"])
    lines = ["# Answer bench", ""]
    lines.append(
        "Each query runs straight on the database and through pseudogate on the made-up demo shop and clinic. "
        "Same: equal rows. Same through tokens: equal once each token is read as the one raw value it stands for. "
        "Refused with a way forward: the refusal says what to send instead. Refused bare: it does not. "
        "Changed: the rows differ in any other way."
    )
    lines += ["", "| Class | " + " | ".join(databases) + " |", "| --- | " + " | ".join("---:" for _ in databases) + " |"]
    for cls in CLASSES:
        lines.append(f"| {TITLES[cls]} | " + " | ".join(str(report["databases"][d]["counts"][cls]) for d in databases) + " |")
    lines.append("| **Queries run** | " + " | ".join(f"**{report['databases'][d]['queries_run']}**" for d in databases) + " |")
    for database in databases:
        lines += ["", f"## {database}", "", "| Query | Demo | Area | Class | Detail |", "| --- | --- | --- | --- | --- |"]
        for name, result in report["databases"][database]["results"].items():
            detail = result["detail"]
            if "follow_up" in result:
                then = result["follow_up"]
                detail = f"{detail} Follow-up: {TITLES[then['class']].lower()}" + (f": {then['detail']}" if then["detail"] else ".")
            lines.append(
                f"| `{name}` | {result['demo']} | {AREAS[result['area']]} | {TITLES[result['class']]} | {_cell(detail)} |"
            )
    versions = report["versions"]
    lines += ["", "Measured with " + ", ".join(f"{k} {v}" for k, v in versions.items() if v) + "."]
    return "\n".join(lines) + "\n"


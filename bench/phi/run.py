"""Run the PHI accuracy bench through pseudogate's own gateway and write the JSON and markdown reports."""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import random
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

from pseudogate.backends import Result

from . import attribution, nemotron, traces
from .kinds import KINDS
from .record_numbers import check_reviewed_matches, year_prefixes
from .score import Tally, _json_container

SETS = ("nemotron", "traces")
SYSTEMS = ("none", "pseudogate", "presidio-all", "phi", "phi-tools")
SYSTEM_NOTES = {
    "none": "no cleaning: the reply as stored, which shows the oracle finds every identifier",
    "pseudogate": "pseudogate's free-text cleaning (clean_free_text: true), as it ships",
    "presidio-all": "reference: every Presidio entity at score 0.35 or more, JSON walked, replaced by [X]",
    "phi-tools": "PHI with owner-approved lookup_patient in tool slots only",
    "phi": "PHI mode: the pinned OpenMed finder, Presidio pattern recognizers, and the code, name field, date and age rules",
}
# Systems a baseline holds to their counts. "none" and "presidio-all" are references.
HELD = ("pseudogate", "phi")
SET_TITLES = {"nemotron": "Nemotron-PII US health records", "traces": "Made-up agent traces"}
BASELINE = Path(__file__).with_name("baseline.json")
REPORT = "phi-bench"
ORACLE = (
    "An identifier leaks when its exact text, or its JSON-escaped form (once or twice, with or without "
    "\\uXXXX escapes), is still in any cell of the reply for its record or trace, bytes cells included."
)
# Tokens depend on the key; a fixed one keeps them, and the removed-character count, the same run to run.
BENCH_KEY = "pseudogate-bench-fixed-key-not-a-secret"
PACKAGES = ("pseudogate", "presidio-analyzer", "spacy", "en-core-web-lg", "duckdb")

logger = logging.getLogger("bench.phi")


@dataclass
class Case:
    """What is scored together: one Nemotron record, or one trace's rows."""

    group: str
    identifiers: tuple[tuple[str, str], ...]  # (kind, text)
    rows: list[tuple[str, int]] = field(default_factory=list)  # (table, bench_row)
    spans: dict[tuple[str, int, int], tuple[tuple[int, int], ...]] = field(default_factory=dict)


@dataclass
class Dataset:
    name: str
    tables: dict[str, list[tuple]]  # table -> rows, bench_row first
    columns: dict[str, tuple[tuple[str, str], ...]]
    cases: list[Case]
    about: dict


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m bench.phi",
        description="Measure, for each Safe Harbor identifier kind, how many identifiers pseudogate leaves raw "
        "in text and JSON, how many other characters it removes, and its time per 1,000 characters.",
    )
    parser.add_argument("--sets", nargs="+", choices=SETS, default=list(SETS), help="data sets to run (default: both)")
    parser.add_argument(
        "--systems", nargs="+", choices=SYSTEMS, default=["none", "pseudogate", "presidio-all"],
        help="systems to measure (default: none, pseudogate, presidio-all; phi needs the phi extra)",
    )
    parser.add_argument("--records", type=int, default=nemotron.RECORDS, help=f"Nemotron-PII records (default {nemotron.RECORDS})")
    parser.add_argument("--traces", type=int, default=traces.TRACES, help=f"made-up traces (default {traces.TRACES})")
    parser.add_argument("--seed", type=int, default=traces.SEED, help=f"seed for the record sample and the traces (default {traces.SEED})")
    parser.add_argument("--cache", type=Path, default=None, help="folder for the downloaded test split (default: the user cache folder)")
    parser.add_argument("--out", type=Path, default=Path("bench-results"), help="folder for the reports (default bench-results)")
    parser.add_argument("--baseline", type=Path, help="fail when a system leaks more identifiers than this baseline file allows")
    parser.add_argument("--write-baseline", type=Path, metavar="FILE", help="write this run's counts as the new baseline")
    args = parser.parse_args(argv)
    if args.records < 1 or args.traces < 1:
        parser.error("--records and --traces must be at least 1")
    if args.write_baseline and not set(args.systems) & set(HELD):
        parser.error("--write-baseline needs the pseudogate or phi system")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    datasets = [load(name, args) for name in args.sets]
    # The gateway logs every query and warns that no column is personal; both are expected here.
    quiet = logging.getLogger("pseudogate")
    level = quiet.level
    quiet.setLevel(logging.ERROR)
    try:
        with tempfile.TemporaryDirectory(prefix="phi-bench-") as folder:
            database = Path(folder) / "bench.duckdb"
            write_duckdb(database, datasets)
            results = measure(database, datasets, args.systems, seed=args.seed)
    finally:
        quiet.setLevel(level)
    report = build_report(args, datasets, results)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"{REPORT}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    markdown = render_markdown(report)
    (args.out / f"{REPORT}.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    logger.info("wrote %s and %s", args.out / f"{REPORT}.json", args.out / f"{REPORT}.md")
    if args.write_baseline:
        args.write_baseline.write_text(json.dumps(baseline_of(report), indent=2) + "\n", encoding="utf-8")
        logger.info("wrote the baseline %s", args.write_baseline)
    if args.baseline:
        problems, gains = compare(report, json.loads(args.baseline.read_text(encoding="utf-8")))
        for line in gains:
            logger.info("%s", line)
        for line in problems:
            logger.error("%s", line)
        if problems:
            return 1
    return 0


def load(name: str, args: argparse.Namespace) -> Dataset:
    if name == "nemotron":
        path = nemotron.download(args.cache or nemotron.default_cache())
        records = nemotron.records(path, args.records, args.seed)
        cases, rows = [], []
        for index, record in enumerate(records):
            rows.append((index, record.text))
            spans = tuple((i.start, i.end) for i in record.identifiers)
            cases.append(Case("record", tuple((i.kind, i.text) for i in record.identifiers),
                              [("nemotron_records", index)], {("nemotron_records", index, 0): spans}))
        about = {
            "source": nemotron.CREDIT,
            "dataset": nemotron.DATASET,
            "revision": nemotron.REVISION,
            "file": nemotron.FILE,
            "sha256": nemotron.SHA256,
            "domains": list(nemotron.DOMAINS),
            "locale": nemotron.LOCALE,
            "seed": args.seed,
            "records": len(records),
        }
        return Dataset(name, {"nemotron_records": rows}, {"nemotron_records": (("text", "VARCHAR"),)}, cases, about)
    made = traces.generate(args.traces, args.seed)
    tables: dict[str, list[tuple]] = {table: [] for table in traces.TABLES}
    cases = []
    for trace in made:
        case = Case(trace.shape, tuple((p.kind, p.text) for p in trace.planted))
        for table, values in trace.rows:
            row = sum(len(r) for r in tables.values())
            tables[table].append((row, *values))
            case.rows.append((table, row))
        cases.append(case)
    about = {
        "source": "made up by bench/phi/traces.py; no real person or system",
        "seed": args.seed,
        "traces": len(made),
        "shapes": {shape: sum(t.shape == shape for t in made) for shape in traces.SHAPES},
        "rows": {table: len(rows) for table, rows in tables.items()},
        "digest": traces.digest(made),
    }
    return Dataset(name, tables, dict(traces.TABLES), cases, about)


def write_duckdb(path: Path, datasets: list[Dataset]) -> None:
    import duckdb

    with duckdb.connect(str(path)) as con:
        for dataset in datasets:
            for table, rows in dataset.tables.items():
                columns = dataset.columns[table]
                con.execute(f"CREATE TABLE {table} (bench_row INTEGER, {', '.join(f'{c} {t}' for c, t in columns)})")
                if rows:
                    con.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' for _ in range(len(columns) + 1))})", rows)


class _Timed:
    """Wraps a cleaner and adds up the time it spends cleaning."""

    def __init__(self, cleaner):
        self.cleaner = cleaner
        self.seconds = 0.0

    def clean(self, result, only=None, **marks):
        started = time.perf_counter()
        try:
            return self.cleaner.clean(result, only, **marks)
        finally:
            self.seconds += time.perf_counter() - started

    def clean_text(self, text: str, mark: str | None = None) -> str:
        return self.cleaner.clean_text(text, mark)


class PresidioAll:
    """The reference: Presidio with every recognizer pseudogate loads, every entity at its minimum score.

    Each text is read whole, JSON inside text is walked as pseudogate walks it, and every
    span is replaced by [X], overlapping spans merged.
    """

    def __init__(self, analyzer, score: float):
        self.analyzer = analyzer
        self.score = score

    # mark and mark_at are taken as the gateway passes them and left unused: every span is [X] already.
    def clean(self, result, only=None, *, mark=None, mark_at=frozenset()):
        rows = [tuple(self.clean_value(v) if only is None or i in only else v for i, v in enumerate(row)) for row in result.rows]
        return Result(result.columns, rows, result.truncated, result.bytes_scanned)

    def clean_text(self, text: str, mark: str | None = None) -> str:
        return self.clean_value(text)

    def clean_value(self, value):
        if not isinstance(value, str):
            return value
        parsed = _json_container(value)
        if parsed is None:
            return self._redact(value)
        cleaned = self._walk(parsed)
        return value if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)

    def _walk(self, value):
        if isinstance(value, str):
            return self.clean_value(value)
        if isinstance(value, list):
            return [self._walk(v) for v in value]
        if isinstance(value, dict):
            return {k: self._walk(v) for k, v in value.items()}
        return value

    def _redact(self, text: str) -> str:
        if not text.strip():
            return text
        found = self.analyzer.analyze(text=text, language="en", score_threshold=self.score)
        out, last = [], 0
        for start, end in sorted((r.start, r.end) for r in found):
            start = max(start, last)
            if end <= start:
                continue
            out += [text[last:start], "[X]"]
            last = end
        out.append(text[last:])
        return "".join(out)


def measure(database: Path, datasets: list[Dataset], systems: list[str], seed: int = traces.SEED) -> dict[str, dict[str, dict]]:
    """Each system's tallies, per set, from replies read through pseudogate's gateway."""
    results: dict[str, dict[str, dict]] = {}
    text_systems = [system for system in systems if system not in ("phi", "phi-tools")]
    if text_systems:
        results.update(_measure_text(database, datasets, text_systems))
    if "phi" in systems:
        results.update(_measure_phi(database, datasets, seed))
    if "phi-tools" in systems:
        results["phi-tools"] = _measure_phi(database, datasets, seed, tools=True)["phi"]
    return results


def _measure_text(database: Path, datasets: list[Dataset], systems: list[str]) -> dict[str, dict[str, dict]]:
    from pseudogate.cli import build_gateway, parse_args as gateway_args
    from pseudogate.freetext import MIN_SCORE
    from pseudogate.tokens import KEY_ENV

    config = database.with_name("pseudogate.yaml")
    rows = sum(len(r) for d in datasets for r in d.tables.values())
    # Free-text cleaning alone: no column is found by name or by value, so every finding is the text cleaner's.
    config.write_text(f"clean_free_text: true\ndetect: \"off\"\nmax_rows: {max(rows, 1)}\n", encoding="utf-8")
    saved = os.environ.get(KEY_ENV)
    os.environ[KEY_ENV] = BENCH_KEY
    try:
        gateway = build_gateway(gateway_args(["--duckdb", str(database), "--config", str(config)]))
    finally:
        if saved is None:
            del os.environ[KEY_ENV]
        else:
            os.environ[KEY_ENV] = saved
    shipped = gateway.cleaner
    cleaners = {
        "none": None,
        "pseudogate": shipped,
        "presidio-all": PresidioAll(shipped.detector._analyzer, MIN_SCORE),
    }
    gateway.column_cleaner = None
    return _run_systems(gateway, datasets, systems, cleaners)


def _measure_phi(database: Path, datasets: list[Dataset], seed: int, *, tools=False) -> dict[str, dict[str, dict]]:
    from pseudogate.cli import build_gateway, parse_args as gateway_args
    from pseudogate.fakes import Fakes

    config = database.with_name("phi.yaml")
    rows = sum(len(r) for d in datasets for r in d.tables.values())
    # bench_row is the bench's own row number, which PHI mode would withhold as a record number;
    # the score matches each reply row to its stored row by it.
    public = "".join(f"  - {table}.bench_row\n" for d in datasets for table in d.tables)
    names = "phi_tool_names: [lookup_patient]\n" if tools else ""
    config.write_text(f"{names}detect: \"off\"\nmax_rows: {max(rows, 1)}\npublic:\n{public}", encoding="utf-8")
    gateway = build_gateway(gateway_args(["--duckdb", str(database), "--config", str(config), "--phi"]))
    if gateway.phi_cleaner is None:
        gateway.backend.close()
        raise RuntimeError("the phi system needs the phi extra: pip install 'pseudogate[phi]'")
    # A fake can share a word with the value it replaces, such as a common first name, and the
    # oracle counts that word as left raw. Drawing fakes from the seed makes the count repeatable.
    fakes = Fakes(gateway.key, random.Random(seed))
    gateway.phi.fakes = gateway.phi_cleaner.fakes = fakes
    timed = _Timed(gateway.phi_cleaner)
    gateway.phi_cleaner = timed
    return _run_systems(gateway, datasets, ["phi"], {"phi": timed})


def _run_systems(gateway, datasets, systems, cleaners) -> dict[str, dict[str, dict]]:
    results: dict[str, dict[str, dict]] = {}
    try:
        for system in systems:
            for dataset in datasets:
                if system == "phi":
                    # The phi cleaner sits inside the gateway for the whole run; time each set alone.
                    timed = cleaners[system]
                    timed.seconds = 0.0
                else:
                    timed = _Timed(cleaners[system]) if cleaners[system] else None
                    gateway.cleaner = timed
                replies = {}
                for table in dataset.tables:
                    result = gateway._run(f"SELECT * FROM {table} ORDER BY bench_row", "run_query", "phi-bench")
                    replies[table] = {row[0]: row for row in result.rows}
                if system == "phi" and dataset.name == "nemotron":
                    check_reviewed_matches(dataset, replies)
                    checked, hits = year_prefixes(dataset, replies)
                    logger.info("Record number prefix matches: %d of %d", hits, checked)
                    if hits:
                        raise ValueError("Review possible partial record number disclosure")
                tally = score(dataset, replies)
                tally.seconds = timed.seconds if timed else 0.0
                results.setdefault(system, {})[dataset.name] = tally.result()
                logger.info("%s on %s: %d of %d identifiers left raw", system, dataset.name,
                            sum(tally.leaked.values()), sum(tally.identifiers.values()))
    finally:
        gateway.backend.close()
    return results


def score(dataset: Dataset, replies: dict[str, dict[int, tuple]]) -> Tally:
    """Count, per case, the identifiers still in its reply cells and the characters removed from them."""
    stored = {table: {row[0]: row for row in rows} for table, rows in dataset.tables.items()}
    tally = Tally()
    audit = attribution.Attribution() if dataset.name == "traces" else None
    for case in dataset.cases:
        texts = [text for _, text in case.identifiers]
        cells, source, annotated, background = [], [], [], []
        for table, row in case.rows:
            before, after = stored[table][row][1:], replies[table][row][1:]
            cells += after
            source += before
            for column, (old, new) in enumerate(zip(before, after, strict=True)):
                spans = case.spans.get((table, row, column), ())
                if case.spans and isinstance(old, str):
                    masked = list(old)
                    for a, b in spans:
                        annotated.append(old[a:b])
                        masked[a:b] = "*" * (b - a)
                    background.append("".join(masked))
                tally.cell(old, new, texts, spans)
                if audit is not None:
                    audit.cell(case.group, table + "." + dataset.columns[table][column][0], old, new, texts)
        exact = tally.exposure.record(case.identifiers, source, cells, annotated,
                                      background if case.spans else None)
        for (kind, text), raw in zip(case.identifiers, exact, strict=True):
            tally.identifier(kind, text, case.group, raw)
    if audit is not None:
        tally.attribution = audit.result(tally)
    return tally


def build_report(args: argparse.Namespace, datasets: list[Dataset], results: dict) -> dict:
    about = {}
    for dataset in datasets:
        tally = Tally()
        for case in dataset.cases:
            for kind, text in case.identifiers:
                tally.identifier(kind, text, case.group, False)
        about[dataset.name] = {
            **dataset.about,
            "characters": sum(len(v) for rows in dataset.tables.values() for row in rows for v in row[1:] if isinstance(v, str)),
            "identifiers": sum(tally.identifiers.values()),
            "per_kind": dict(sorted(tally.identifiers.items())),
        }
    return {
        "bench": "phi",
        "format": 1,
        "kinds": KINDS,
        "oracle": ORACLE,
        "systems": {name: SYSTEM_NOTES[name] for name in args.systems},
        "versions": versions(PACKAGES),
        "sets": about,
        "results": results,
    }


def versions(packages) -> dict:
    found = {"python": platform.python_version(), "platform": platform.platform(terse=True)}
    for package in packages:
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


def baseline_of(report: dict) -> dict:
    """The counts a later run may not exceed: each held system's leaks per set, with what each set was."""
    keep = ("seed", "records", "traces", "revision", "digest", "identifiers")
    families = report["results"].get("phi", {}).get("traces", {}).get("attribution", {}).get("families")
    return {
        **({"phi_trace_limits": attribution.limits(families)} if families else {}),
        "removed_other_max": {
            system: {name: result["removed_not_identifier_chars"] for name, result in sets.items()
                     if "removed_not_identifier_chars" in result}
            for system, sets in report["results"].items() if system in HELD
        },
        "sets": {name: {k: v for k, v in about.items() if k in keep} for name, about in report["sets"].items()},
        "leaked": {
            system: {name: result["leaked"] for name, result in sets.items()}
            for system, sets in report["results"].items()
            if system in HELD
        },
    }


def compare(report: dict, baseline: dict) -> tuple[list[str], list[str]]:
    """Lines saying where this run is worse than the baseline, and where it is better."""
    problems, gains = [], []
    for name, expected in baseline["sets"].items():
        if name not in report["sets"]:
            problems.append(f"{name}: not run; the baseline check needs every set the baseline holds")
            continue
        found = {k: report["sets"][name].get(k) for k in expected}
        if found != expected:
            problems.append(
                f"{name}: this run's set ({found}) is not the baseline's ({expected}); run with the default "
                "options, or write a new baseline with --write-baseline in the change that alters the set"
            )
    for system, sets in baseline["leaked"].items():
        for name, allowed in sets.items():
            if any(p.startswith(f"{name}:") for p in problems):
                continue
            result = report["results"].get(system, {}).get(name)
            if result is None:
                problems.append(f"{system} on {name}: not run; the baseline check needs every system the baseline holds")
                continue
            if result["leaked"] > allowed:
                problems.append(f"{system} on {name}: {result['leaked']} identifiers left raw, more than the baseline's {allowed}")
            elif result["leaked"] < allowed:
                gains.append(
                    f"{system} on {name}: {result['leaked']} identifiers left raw, fewer than the baseline's {allowed}; "
                    "write a new baseline with --write-baseline to keep the gain"
                )
            ceiling = baseline.get("removed_other_max", {}).get(system, {}).get(name)
            if ceiling is not None:
                removed = result.get("removed_not_identifier_chars")
                if removed is None or removed > ceiling:
                    problems.append(f"{system} on {name}: removed {removed} unrelated characters, limit {ceiling}")
    if "phi_trace_limits" in baseline:
        actual = report["results"].get("phi", {}).get("traces", {}).get("attribution", {}).get("families", {})
        problems.extend(attribution.regressions(baseline["phi_trace_limits"], actual))
    return problems, gains


def _percent(result: dict) -> str:
    if not result or result.get("rate") is None:
        return "–"
    low, high = result["wilson95"]
    return f"{100 * result['rate']:.1f}% [{100 * low:.1f}, {100 * high:.1f}]"


def render_markdown(report: dict) -> str:
    systems = list(report["results"])
    lines = ["# PHI accuracy bench", ""]
    lines.append(
        "Leak rate: the share of identifiers still raw in the reply, with its 95% Wilson interval in brackets. "
        + report["oracle"]
        + " Additional matches flag shared sequences for review. Common text may match by chance."
        + " A missing flag does not establish complete protection."
    )
    lines += ["", "Systems: " + "; ".join(f"`{s}`: {report['systems'][s]}" for s in systems) + ".", ""]
    for name, about in report["sets"].items():
        size = f"{about['records']:,} records" if name == "nemotron" else f"{about['traces']:,} traces"
        lines += [f"## {SET_TITLES[name]} ({size}, {about['characters']:,} characters of text)", ""]
        lines.append(f"Source: {about['source']}")
        lines.append("")
        lines.append("| Kind | Identifiers | " + " | ".join(f"`{s}`" for s in systems) + " |")
        lines.append("| --- | ---: | " + " | ".join("---" for _ in systems) + " |")
        for kind, title in report["kinds"].items():
            n = about["per_kind"].get(kind, 0)
            cells = [_percent(report["results"][s][name]["per_kind"].get(kind)) for s in systems]
            lines.append(f"| {kind}. {title} | {n:,} | " + " | ".join(cells) + " |")
        totals = [report["results"][s][name] for s in systems]
        lines.append(f"| **All kinds** | **{about['identifiers']:,}** | " + " | ".join(f"**{_percent(r)}**" for r in totals) + " |")
        lines.append("| Left raw | | " + " | ".join(f"{r['leaked']:,} of {r['identifiers']:,}" for r in totals) + " |")
        audits = [r["exposure"] for r in totals]
        for title, section, key in (
            ("Possible reformatted matches", "labels", "reformatted"),
            ("Possible fragments", "labels", "fragment"),
            ("Unmatched labels without a four-character run", "labels", "short"),
            ("Labels absent verbatim from source", "labels", "missing_from_source"),
            ("Label and span disagree", "labels", "span_mismatch"),
            ("Records with any match", "records", "flagged"),
        ):
            lines.append(f"| {title} | | " + " | ".join(
                f"{a[section][key]:,} of {a[section]['total']:,}" for a in audits) + " |")
        if any(a["labels"]["fragment_checked"] for a in audits):
            lines.append("| All matched fragments also outside spans | | " + " | ".join(
                f"{a['labels']['fragment_in_background']:,} of {a['labels']['fragment_checked']:,}"
                if a["labels"]["fragment_checked"] else "–" for a in audits) + " |")
        lines.append(
            "| Other letters and digits removed | | "
            + " | ".join(f"{r['removed_not_identifier_chars']:,} of {r['not_identifier_chars']:,} ({100 * (r['removed_not_identifier_share'] or 0):.1f}%)" for r in totals)
            + " |"
        )
        lines.append(
            "| ms per 1,000 characters | | " + " | ".join("–" if r["ms_per_1000_chars"] is None else f"{r['ms_per_1000_chars']}" for r in totals) + " |"
        )
        groups = sorted({g for r in totals for g in r["per_group"]})
        if len(groups) > 1:
            lines += ["", "| Shape | Identifiers | " + " | ".join(f"`{s}`" for s in systems) + " |",
                      "| --- | ---: | " + " | ".join("---" for _ in systems) + " |"]
            for group in groups:
                n = totals[0]["per_group"][group]["identifiers"]
                lines.append(f"| {group} | {n:,} | " + " | ".join(_percent(r["per_group"].get(group)) for r in totals) + " |")
        lines.extend(attribution.markdown(systems, totals))
        lines.append("")
    versions = report["versions"]
    lines.append("Measured with " + ", ".join(f"{k} {v}" for k, v in versions.items() if v) + ".")
    return "\n".join(lines) + "\n"

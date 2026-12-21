"""The reports `pseudogate flow` writes: terminal text, a pull request comment and SARIF."""

from __future__ import annotations

import hashlib
import json

from . import __version__
from .flow import Finding, Result

COMMENT_MARKER = "<!-- pseudogate-flow -->"
RULE_ID = "pseudogate-flow/unmasked-personal-column"
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _path(finding: Finding) -> str:
    return " -> ".join(finding.origin.path)


def _what(finding: Finding) -> str:
    return (
        f"{finding.origin.kind} column {finding.origin.node}.{finding.origin.column} reaches "
        f"{finding.table}.{finding.column} unmasked"
    )


def summary(result: Result, shown: list[Finding], *, diff: bool) -> str:
    checked = f"{_plural(len(result.ai_tables), 'AI-facing table')} checked in {_plural(result.node_count, 'dbt node')}"
    if not result.ai_tables:
        return f"No AI-facing tables found ({checked}). Tag a model `ai` or add an exposure tagged `ai`."
    scope = "new " if diff else ""
    if not shown:
        return f"No {scope}personal column reaches an AI-facing table unmasked ({checked})."
    return f"{_plural(len(shown), scope + 'personal column')} reach{'es' if len(shown) == 1 else ''} an AI-facing table unmasked ({checked})."


def text(result: Result, shown: list[Finding], *, diff: bool) -> str:
    lines = []
    for finding in shown:
        lines.append(f"FAIL {finding.table}.{finding.column}: {_what(finding)}")
        lines.append(f"     path: {_path(finding)}  ({finding.file}:{finding.line}, {finding.why_ai_facing})")
    for note in result.not_followed:
        lines.append(f"WARN {note}")
    lines.append(summary(result, shown, diff=diff))
    return "\n".join(lines)


def comment(result: Result, shown: list[Finding], *, diff: bool) -> str:
    lines = [COMMENT_MARKER, "### pseudogate flow: personal columns reaching AI-facing tables", "", summary(result, shown, diff=diff)]
    if shown:
        lines += [
            "",
            "| AI-facing table | Column | Personal column | Path | File |",
            "| --- | --- | --- | --- | --- |",
        ]
        for f in shown:
            lines.append(
                f"| `{f.table}` | `{f.column}` | `{f.origin.node}.{f.origin.column}` ({f.origin.kind}) "
                f"| {' → '.join(f'`{n}`' for n in f.origin.path)} | `{f.file}:{f.line}` |"
            )
        lines += ["", "Hash it (`sha256(...)`), count it, or drop it from the model before it reaches the AI-facing table."]
    if result.not_followed:
        lines += ["", "Not followed:"] + [f"- {note}" for note in result.not_followed]
    return "\n".join(lines) + "\n"


def sarif(shown: list[Finding]) -> str:
    results = []
    for f in shown:
        fingerprint = hashlib.sha256("|".join(f.key).encode()).hexdigest()[:32]
        results.append({
            "ruleId": RULE_ID,
            "level": "error",
            "message": {"text": f"{_what(f)}. Path: {_path(f)}."},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": f.file},
                    "region": {"startLine": f.line},
                }
            }],
            "partialFingerprints": {"pseudogateFlow/v1": fingerprint},
            "properties": {"kind": f.origin.kind, "path": list(f.origin.path)},
        })
    document = {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "pseudogate flow",
                "version": __version__,
                "rules": [{
                    "id": RULE_ID,
                    "name": "UnmaskedPersonalColumn",
                    "shortDescription": {"text": "A personal column reaches an AI-facing table unmasked"},
                    "fullDescription": {"text": (
                        "A column labeled personal flows into a table that AI agents read without a "
                        "hash, masking function or COUNT in between. MIN and MAX still return the value."
                    )},
                    "defaultConfiguration": {"level": "error"},
                }],
            }},
            "results": results,
        }],
    }
    return json.dumps(document, indent=2) + "\n"

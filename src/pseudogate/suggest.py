"""``pseudogate suggest``: propose personal-column labels from column names and a few sample rows.

Column names are matched against the name rules; with Presidio installed, rows are
also read into memory, checked and dropped. Only table and column
names, token kinds and match counts are printed or logged, never a sampled value.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .backends import DatabaseError
from .catalog import Catalog, Table
from .detect import is_boolean_type, is_secret_name, is_text_type, kind_for_name
from .freetext import Detector, holds_pattern_find

logger = logging.getLogger("pseudogate")

DEFAULT_SAMPLE_ROWS = 20
# A span covering this share of a value means the whole cell is that kind of data.
WHOLE_VALUE_SHARE = 0.8
# A column is proposed when at least this share of its sampled values is the same kind.
COLUMN_SHARE = 0.5


@dataclass
class Suggestion:
    table: Table
    column: str
    kind: str | None  # None: personal data appears inside longer text
    matched: int
    sampled: int
    by_name: bool = False


def classify_values(detector: Detector, values: list[str]) -> tuple[str | None, int] | None:
    """What a column's sampled values say about it: ``(kind, count)``, or None when nothing personal shows.

    ``kind`` is the one Presidio kind that fills at least half the values; None for the
    kind means personal data sits inside longer text, and the count is how many values hold some.
    """
    whole: dict[str, int] = {}
    inside = 0
    for value, spans in zip(values, detector.find_all(values)):
        if not spans:
            # Secrets and addresses are found by pattern with or without Presidio, so a column
            # holding only those is marked the same way in both modes.
            inside += holds_pattern_find(value)
            continue
        inside += 1
        covered: dict[str, int] = {}
        for span in spans:
            covered[span.kind] = covered.get(span.kind, 0) + span.end - span.start
        kind, length = max(covered.items(), key=lambda item: item[1])
        if length >= WHOLE_VALUE_SHARE * len(value.strip()):
            whole[kind] = whole.get(kind, 0) + 1
    if whole:
        kind, count = max(whole.items(), key=lambda item: item[1])
        if count >= COLUMN_SHARE * len(values):
            return kind, count
    return (None, inside) if inside else None


def suggest(
    backend, catalog: Catalog, detector: Detector | None, rows: int = DEFAULT_SAMPLE_ROWS
) -> tuple[list[Suggestion], list[Table]]:
    """The proposals, and the tables whose rows could not be read."""
    suggestions: list[Suggestion] = []
    skipped: list[Table] = []
    for table in catalog.tables:
        by_name = {
            c.name: kind_for_name(c.name)
            for c in table.columns
            if not c.kind and not c.hidden and not is_secret_name(c.name) and not is_boolean_type(c.type)
        }
        by_name = {name: kind for name, kind in by_name.items() if kind}
        columns = [
            c.name for c in table.columns
            if not c.kind and not c.hidden and not is_secret_name(c.name) and c.name not in by_name and is_text_type(c.type)
        ]
        proposals = [Suggestion(table, name, kind, 0, 0, by_name=True) for name, kind in by_name.items()]
        if not columns or detector is None:
            suggestions += proposals
            continue
        try:
            sample = backend.sample(table, columns, rows)
        except DatabaseError:
            # A BigQuery view cannot be read row by row; the error text is left out in case it quotes data.
            skipped.append(table)
            suggestions += proposals
            continue
        found: list[Suggestion] = []
        for index, column in enumerate(columns):
            values = [r[index] for r in sample if isinstance(r[index], str) and r[index].strip()]
            if not values:
                continue
            found_kind = classify_values(detector, values)
            if found_kind:
                kind, matched = found_kind
                found.append(Suggestion(table, column, kind, matched, len(values)))
        order = {c.name: i for i, c in enumerate(table.columns)}
        suggestions += sorted(proposals + found, key=lambda s: order[s.column])
        logger.info("suggest table=%s sampled=%d", table.display_name, len(sample))
    return suggestions, skipped


VALUE_CHECKS_LINE = (
    "# For value checks too, install `pseudogate[presidio]` and the spaCy model: "
    "pip install 'pseudogate[presidio]' && python -m spacy download en_core_web_lg"
)


def render(suggestions: list[Suggestion], skipped: list[Table], rows: int, *, values_checked: bool = True) -> str:
    labels = [s for s in suggestions if s.kind]
    free_text = [s for s in suggestions if not s.kind]
    if values_checked:
        lines = [f"# pseudogate suggest: checked up to {rows} rows per table; no values are shown."]
    else:
        lines = ["# pseudogate suggest: proposals from column names only; no values were read.", VALUE_CHECKS_LINE]
    lines.append("# These are guesses: check each one before you rely on it.")
    if labels:
        lines += ["personal:"]
        for s in labels:
            key = f"{s.table.schema}.{s.table.name}.{s.column}"
            evidence = "matched by column name" if s.by_name else f"{s.matched} of {s.sampled} sampled values"
            lines.append(f"  {key}: {s.kind}  # {evidence}")
    else:
        lines.append("# No column looks like a name, email address or phone number.")
    if free_text:
        lines += [
            "",
            "# Names, emails or phone numbers appear inside longer text in these columns.",
            "# Add `clean_free_text: true` to turn them into tokens in results:",
        ]
        lines += [
            f"#   {s.table.schema}.{s.table.name}.{s.column}  ({s.matched} of {s.sampled} sampled values)"
            for s in free_text
        ]
    if skipped:
        lines += ["", "# Could not read rows from these tables or views, so they were not checked:"]
        lines += [f"#   {t.display_name}" for t in skipped]
    return "\n".join(lines)

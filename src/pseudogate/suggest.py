"""``pseudogate suggest``: propose personal-column labels from a few sample rows.

Rows are read into memory, checked with Presidio and dropped. Only table and column
names, token kinds and match counts are printed or logged, never a sampled value.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .backends import DatabaseError
from .catalog import Catalog, Table
from .freetext import Detector

logger = logging.getLogger("pseudogate")

DEFAULT_SAMPLE_ROWS = 20
# A span covering this share of a value means the whole cell is that kind of data.
WHOLE_VALUE_SHARE = 0.8
# A column is proposed when at least this share of its sampled values is the same kind.
COLUMN_SHARE = 0.5
_TEXT_TYPES = ("CHAR", "TEXT", "STRING")


@dataclass
class Suggestion:
    table: Table
    column: str
    kind: str | None  # None: personal data appears inside longer text
    matched: int
    sampled: int


def _is_text(type_name: str) -> bool:
    return any(word in type_name.upper() for word in _TEXT_TYPES)


def suggest(
    backend, catalog: Catalog, detector: Detector, rows: int = DEFAULT_SAMPLE_ROWS
) -> tuple[list[Suggestion], list[Table]]:
    """The proposals, and the tables whose rows could not be read."""
    suggestions: list[Suggestion] = []
    skipped: list[Table] = []
    for table in catalog.tables:
        columns = [c.name for c in table.columns if not c.kind and _is_text(c.type)]
        if not columns:
            continue
        try:
            sample = backend.sample(table, columns, rows)
        except DatabaseError:
            # A BigQuery view cannot be read row by row; the error text is left out in case it quotes data.
            skipped.append(table)
            continue
        for index, column in enumerate(columns):
            values = [r[index] for r in sample if isinstance(r[index], str) and r[index].strip()]
            if not values:
                continue
            whole: dict[str, int] = {}
            inside = 0
            for value in values:
                spans = detector.find(value)
                if not spans:
                    continue
                inside += 1
                covered = {}
                for span in spans:
                    covered[span.kind] = covered.get(span.kind, 0) + span.end - span.start
                kind, length = max(covered.items(), key=lambda item: item[1])
                if length >= WHOLE_VALUE_SHARE * len(value.strip()):
                    whole[kind] = whole.get(kind, 0) + 1
            if whole:
                kind, count = max(whole.items(), key=lambda item: item[1])
                if count >= COLUMN_SHARE * len(values):
                    suggestions.append(Suggestion(table, column, kind, count, len(values)))
                    continue
            if inside:
                suggestions.append(Suggestion(table, column, None, inside, len(values)))
        logger.info("suggest table=%s sampled=%d", table.display_name, len(sample))
    return suggestions, skipped


def render(suggestions: list[Suggestion], skipped: list[Table], rows: int) -> str:
    labels = [s for s in suggestions if s.kind]
    free_text = [s for s in suggestions if not s.kind]
    lines = [f"# pseudogate suggest: checked up to {rows} rows per table; no values are shown."]
    if labels:
        lines += ["personal:"]
        for s in labels:
            key = f"{s.table.schema}.{s.table.name}.{s.column}"
            lines.append(f"  {key}: {s.kind}  # {s.matched} of {s.sampled} sampled values")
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

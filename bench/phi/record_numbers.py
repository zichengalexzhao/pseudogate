"""Supplemental positional check, independent of exact-label scoring."""

import re


def year_prefixes(dataset, replies):
    checked = hits = extended = extended_hits = 0
    table = "nemotron_records"
    source = {row[0]: row[1] for row in dataset.tables[table]}
    for case in dataset.cases:
        for _, row in case.rows:
            spans = case.spans[(table, row, 0)]
            for (kind, value), (a, b) in zip(case.identifiers, spans, strict=True):
                if kind != "H" or not re.match(r"(?:19|20)\d{2}-", value):
                    continue
                if source[row][a:b] != value:
                    raise ValueError("Misaligned record label")
                checked += 1
                context = source[row][max(0, a - 6) : a + 4]
                output = replies[table][row][1]
                hits += context in output
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:-\d+)+", value):
                    extended += 1
                    extended_hits += value[:4] in output
    # The wider screen can also find a genuine unrelated year. Only enforce
    # the known denominators on the pinned sample, where all five were reviewed.
    if dataset.about.get("seed") == 20261221 and dataset.about.get("records") == 1000:
        if (checked, extended) != (38, 5) or extended_hits:
            raise ValueError("Review pinned record prefix coverage or whole-record matches")
    return checked, hits


def check_reviewed_matches(dataset, replies):
    """Gate the pinned sample by source row, annotation bounds, kind and reply count."""
    from .score import leaks

    if dataset.about.get("seed") != 20261221 or dataset.about.get("records") != 1000:
        return
    table = "nemotron_records"
    matches = []
    for case in dataset.cases:
        for _, row in case.rows:
            output = replies[table][row][1]
            for (kind, value), (start, end) in zip(
                case.identifiers, case.spans[(table, row, 0)], strict=True
            ):
                if leaks(value, [output]):
                    matches.append((row, start, end, kind, output.count(value)))
    verify_matches(matches)


def verify_matches(matches):
    from pathlib import Path
    import json

    ledger = json.loads(Path(__file__).with_name("health_matches.json").read_text(encoding="utf-8"))
    expected = [tuple(item) for group in ledger.values() for item in group]
    if sorted(matches) != sorted(expected):
        raise ValueError("Pinned health matches changed. Review source spans and returned context.")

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

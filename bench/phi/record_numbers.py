"""Supplemental positional check, independent of exact-label scoring."""

import re


def year_prefixes(dataset, replies):
    checked = hits = 0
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
                hits += context in replies[table][row][1]
    return checked, hits

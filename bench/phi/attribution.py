"""Source-only annotation for the synthetic trace fixture. Never used for runtime policy."""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

from . import score

# Only these literal segments can appear in published paths. Actual dynamic keys
# are kept in memory for matching, including keys inside serialized arguments.
KEYS = frozenset("""
type data content role additional_kwargs tool_calls tool_call_id function name arguments args
id ts v channel_versions channel_values versions_seen updated_channels source step parents
messages metadata image_url url __start__ __input__ model tool answer branch:to:model
branch:to:tool branch:to:answer response_metadata invalid_tool_calls usage_metadata status artifact
""".split())
KINDS = frozenset("ai human user assistant tool system text image_url function tool_call".split())
CHANNELS = frozenset("messages __start__ branch:to:model branch:to:tool branch:to:answer".split())
LINK = re.compile(r"(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|(?:lc|call|msg|run)_[a-zA-Z0-9_-]+|\d{32}\.\d+(?:\.\d+)?)")
PUBLIC = {
    "clinical_notes.note_type": {"Progress note", "Discharge summary", "Telephone encounter"},
    "langfuse_observations.type": {"GENERATION", "SPAN"},
    "langfuse_observations.name": {"chat", "lookup_patient"},
    "langfuse_observations.provided_model_name": {"gpt-4.1-mini"},
    "checkpoint_writes.channel": CHANNELS, "checkpoint_blobs.channel": CHANNELS,
    "checkpoint_writes.type": {"null", "msgpack"}, "checkpoint_blobs.type": {"msgpack"},
}


def leaves(value, path=()):
    """Same order as score.visible, retaining array indices and key/value distinction."""
    if isinstance(value, str):
        parsed = score._json_container(value)
        if parsed is not None:
            yield from leaves(parsed, path)
        else:
            yield (path, False), value
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, (*path, index))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield ((*path, key), True), key
            yield from leaves(item, (*path, key))
    else:
        yield (path, False), json.dumps(value)


def action(field, path, key, text):
    if not path:
        if field.endswith(("_id", ".id", ".version")) and text:
            return "link"
        return "approved" if text in PUBLIC.get(field, ()) else "unknown"
    if not key and LINK.fullmatch(text):
        return "link"
    # Do not count message bodies, nested arguments, metadata values or
    # dynamic keys as public on the strength of a familiar word.
    if any(isinstance(p, str) and p not in KEYS for p in path):
        return "unknown"
    if any(p in ("arguments", "args", "content", "url") for p in path[:-1]):
        return "unknown"
    if key:
        return "approved"
    if path[-1] in ("type", "role") and text in KINDS:
        return "approved"
    if path[-1] == "status" and text == "success":
        return "approved"
    if path[-1] == "name" and text == "lookup_patient":
        return "approved"
    if field == "checkpoints.metadata" and path == ("source",) and text in ("input", "loop"):
        return "approved"
    if field == "checkpoints.checkpoint" and path[0] == "updated_channels" and text in CHANNELS:
        return "approved"
    return "unknown"


def public_path(field, path, key):
    suffix = "".join("[]" if isinstance(p, int) else "." + (p if p in KEYS else "*") for p in path)
    return field + suffix + ("#key" if key else "")


class Attribution:
    def __init__(self):
        self.paths = defaultdict(Counter)
        self.families = defaultdict(Counter)
        self.forward = defaultdict(set)
        self.reverse = defaultdict(set)

    def cell(self, family, field, before, after, identifiers):
        if not isinstance(before, str):
            return
        # Assign roles before looking at the reply. The label mask takes
        # precedence over every category, including operational vocabulary.
        old = score.visible(before)
        mask = score.identifier_mask(old, identifiers)
        source = [(p, key, text, action(field, p, key, text)) for (p, key), text in leaves(before)]
        aligned = set(score.removed(old, score.visible(after) or ""))
        reply = dict(leaves(after)) if isinstance(after, str) else {}
        total = self.families[family]
        offset = 0
        for path, key, text, role in source:
            target = reply.get((path, key))
            counts = self.paths[public_path(field, path, key)]
            if role == "link":
                self.forward[family, text].add(target)
                if target:
                    self.reverse[family, target].add(text)
            for i, char in enumerate(text, offset):
                if not char.isalnum():
                    continue
                group = "protect" if mask[i] else role
                for counter in (counts, total):
                    counter[group] += 1
                    if i in aligned:
                        counter[group + "_removed"] += 1
                    if group == "approved" and target != text:
                        counter["approved_changed"] += 1
            offset += len(text) + 1
        if source and offset != len(old) + 1:
            raise ValueError("Trace leaf alignment changed")

    def result(self, tally):
        for (family, original), replacements in self.forward.items():
            counter = self.families[family]
            counter["distinct_links"] += 1
            if original in replacements:
                counter["links_raw_same_path"] += 1
            if len(replacements) == 1:
                value = next(iter(replacements))
                if value and value != original and len(self.reverse[family, value]) == 1:
                    counter["links_unique_replacement"] += 1
        groups = ("approved", "link", "unknown")
        for suffix, expected in (("", tally.other_chars), ("_removed", tally.removed_other_chars)):
            if sum(c[g + suffix] for c in self.families.values() for g in groups) != expected:
                raise ValueError("Trace attribution disagrees with historical metric")
        return {"families": dict(self.families), "paths": dict(self.paths)}


def markdown(systems, totals):
    if not all("attribution" in r for r in totals):
        return []
    lines = ["", "Changed approved characters at the same path. The historical removal metric above is unchanged.",
             "", "| System | Family | Approved changed | Link characters removed | Unknown removed |",
             "| --- | --- | ---: | ---: | ---: |"]
    for system, result in zip(systems, totals, strict=True):
        families = result["attribution"]["families"]
        for family in [*sorted(families), "overall"]:
            counts = Counter()
            for name, values in families.items():
                if family in (name, "overall"):
                    counts.update(values)
            n = counts["approved"]
            changed = counts["approved_changed"]
            rate = f"{changed:,}/{n:,} ({100 * changed / n:.2f}%)" if n else "unmeasured"
            lines.append(f"| {system} | {family} | {rate} | {counts['link_removed']:,} | {counts['unknown_removed']:,} |")
    return lines


def limits(families):
    return {family: {k: counts.get(k, 0) for k in (
        "approved", "approved_changed", "distinct_links", "links_raw_same_path", "links_unique_replacement"
    )} for family, counts in families.items()}


def regressions(expected, actual):
    if expected.keys() != actual.keys():
        return ["PHI trace families changed or attribution missing"]
    problems = []
    for family, target in expected.items():
        for key, bound in target.items():
            value = actual[family].get(key, 0)
            if key in ("approved", "distinct_links"):
                failed = value != bound
            elif key == "links_unique_replacement":
                failed = value < bound
            else:
                failed = value > bound
            if failed:
                problems.append(f"PHI {family} {key} was {value}, baseline {bound}")
    return problems

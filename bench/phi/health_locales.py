"""Frozen synthetic patient notifications through the real agent session."""

import hashlib
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

from .notice_integrity import CONTACTS, CROSSED, SHAPES, flags, inputs, project

DIGEST = "9cd356498459599a85be32355faab51081e0a470fea7657182176dac1b7c00d4"
FACTS = {
    "ar": {"status": "تأجيل", "day": "الخميس", "confirmation": "للتأكيد"},
    "hi": {"status": "तैयार", "negation": "नहीं"},
    "el": {"status": "ανανεώθηκε", "duration": "30 ημέρες"},
    "th": {"status": "ยืนยันนัดตรวจแล้ว", "time": "09:30"},
    "ru": {"status": "принята", "ordinal": "№ 3", "negation": "ещё не назначена"},
    "he": {"status": "נשלחו", "condition": "אם ההודעה לא התקבלה"},
}


def cases():
    raw = Path(__file__).with_suffix(".json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != DIGEST:
        raise ValueError("Healthcare test input changed")
    return [
        row for c in json.loads(raw) for row in inputs({c["locale"]: c["template"]}, [*c["names"], "none"])
    ]


def folded(text):
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", text.casefold())
        if unicodedata.category(c) not in {"Mn", "Mc", "Me", "Cf"}
    )


def screen(text, names):
    normalized = folded(text)
    words = {part for name in names for part in name.split()}
    return dict(
        full=any(n in text for n in names),
        component=any(w in text for w in words),
        normalized_full=any(folded(n) in normalized for n in names),
        normalized_component=any(folded(w) in normalized for w in words),
        contact=any(any(flags([text], *pair).values()) for pair in CONTACTS),
    )


def evaluate(sources, phi, reply):
    names = {v["n"] for _, _, v in sources} - {"none"}
    aliases, reverse = {}, {}
    report = {}
    for i, ((locale, template, values), (seq, body, control)) in enumerate(
        zip(sources, reply["rows"], strict=True)
    ):
        if seq != i:
            raise ValueError("Changed row order")
        counts = report.setdefault(locale, Counter())
        counts["rows"] += 1
        for field, text in (("body", body), ("control", control)):
            for label, hit in screen(text, names).items():
                counts[field + "_" + label] += hit
            for key, fact in FACTS[locale].items():
                counts[field + "_lost_" + key] += fact not in text
        expected = template.format(n="none", e="none", p="none")
        counts["controls"] += control == expected
        day = FACTS["ar"]["day"] if phi and locale == "ar" else None
        if day and control != expected and control == expected.replace(day, ""):
            counts["control_day_only"] += 1
        pattern = re.escape(template)
        for slot, shape in SHAPES[phi].items():
            wanted = "none" if values[slot] == "none" else f"(?P<{slot}>{shape})"
            pattern = pattern.replace(re.escape("{" + slot + "}"), wanted)
        match = re.fullmatch(pattern, body)
        counts["intact"] += bool(match)
        if not match and day:
            match = re.fullmatch(pattern.replace(day, ""), body)
            counts["body_day_only"] += bool(match)
        if not match:
            counts["unassessed_aliases"] += 1
            continue
        for slot, alias in match.groupdict().items():
            source = (slot, values[slot])
            counts["split"] += aliases.setdefault(source, alias) != alias
            counts["collision"] += reverse.setdefault(alias, source) != source
    return report


def passed(report, phi):
    """Regression gate. The PHI finder removes the Arabic weekday. Score that loss separately."""
    if set(report) != set(FACTS):
        return False
    for locale, counts in report.items():
        remaining = counts.copy()
        for field, key in (("body", "intact"), ("control", "controls")):
            allowed = 0
            if phi and locale == "ar":
                allowed = remaining.pop(field + "_day_only", 0)
                if remaining.pop(field + "_lost_day", 0) != allowed:
                    return False
            if remaining.pop(key) + allowed != len(CROSSED):
                return False
        if remaining.pop("rows") != len(CROSSED) or any(remaining.values()):
            return False
    return True


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions")
    sources = cases()
    rows = [(i, t.format(**v), t.format(n="none", e="none", p="none")) for i, (_, t, v) in enumerate(sources)]
    success = True
    for mode in (False, True):
        result = project(rows, mode)
        metrics = evaluate(sources, mode, result)
        print(json.dumps(dict(phi=mode, inspection=result["inspection"], results=metrics)), flush=True)
        success &= result["inspection"] == "no-match" and passed(metrics, mode)
    if not success:
        raise SystemExit("Review healthcare notification failures")

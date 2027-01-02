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


CONFIRM = {
    "ar": {"day": "الأحد", "clock": "١٠:٣٠", "status": "موعد المتابعة"},
    "hi": {"status": "पुनः जाँच ज़रूरी"},
    "el": {"negation": "Δεν απαιτείται νηστεία"},
    "th": {"negation": "ยังไม่ได้ยืนยันนัดหมาย"},
    "ru": {"negation": "ещё не готов"},
    "he": {"status": "התור בוטל", "negation": "אין להגיע"},
}


def followup():
    raw = Path(__file__).with_name("health_followup.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != "6e63b594335578208960501c1e795f7e923251fa61779efd4679637c81285324":
        raise ValueError("Follow-up input changed")
    data = json.loads(raw)
    sources = [row for locale, t, a, b, _ in data for row in inputs({locale: t}, [a, b, "none"])]
    return sources, {locale: {"status": phrase} for locale, _, _, _, phrase in data}


def confirmation():
    raw = Path(__file__).with_name("health_confirmation.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != "8885989726ec54422f45a07b7e919fc68b2adf3169d8fb9872d0a57ebcc04c45":
        raise ValueError("Confirmation input changed")
    return [row for locale, t, a, b in json.loads(raw) for row in inputs({locale: t}, [a, b, "none"])]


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


def evaluate(sources, phi, reply, facts=FACTS):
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
            for key, fact in facts[locale].items():
                counts[field + "_lost_" + key] += fact not in text
        expected = template.format(n="none", e="none", p="none")
        counts["controls"] += control == expected
        day = FACTS["ar"]["day"] if facts is FACTS and phi and locale == "ar" else None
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
    success = True
    for sources, facts in ((cases(), FACTS), (confirmation(), CONFIRM), followup()):
        rows = [
            (i, t.format(**v), t.format(n="none", e="none", p="none")) for i, (_, t, v) in enumerate(sources)
        ]
        for mode in (False, True):
            result = project(rows, mode)
            metrics = evaluate(sources, mode, result, facts)
            print(
                json.dumps(
                    dict(
                        sample="A" if facts is FACTS else "B" if facts is CONFIRM else "C",
                        phi=mode,
                        inspection=result["inspection"],
                        results=metrics,
                    )
                ),
                flush=True,
            )
            success &= result["inspection"] == "no-match" and passed(metrics, mode)
    if not success:
        raise SystemExit("Review healthcare notification failures")

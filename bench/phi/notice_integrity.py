"""Additional exact slot, type and continuity checks through the agent session."""

import hashlib
import json
from pathlib import Path
import re
from collections import Counter

from .notice_cases import CONTACTS, FRESH, MIXED, NAME
from .notices import CASES, flags, project

FORMATS = {k: t.replace("{u}", u) for k, u, t in CASES} | MIXED
PAIRS = [(0, 0), (1, 1), (0, 1), (0, 0), (0, None), (None, 1)]
CONFIRM = {
    "nl": "Taak voltooid! Bel {p} of schrijf naar {e}.",
    "delivery": "Route ready [{p}] — send receipt to {e}. Patient: {n}.",
    "service": "Demande en cours : {e} (rappel au {p}).",
}
UNSEEN = {
    "dispatch": "Suivi #42 — Téléphone: {p} ; Courriel: {e}.",
    "refund": "Reembolso autorizado. Correo: {e}. Llamar: {p}.",
    "review": "Patient: {n}. Review complete! Email {e} (phone {p}).",
    "update": "Neue Meldung: {e} / Rufnummer {p}.",
    "payment": "Betaling verwerkt! Bel {p} of schrijf naar {e}.",
}
SHAPES = {
    False: {"e": r"EMAIL_[a-f0-9]{16}", "p": r"PHONE_[a-f0-9]{16}", "n": r"PERSON_[a-f0-9]{16}"},
    True: {
        "e": r"[^@\s]+@example\.com",
        "p": r"\d{3}-555-01\d{2}(?: ext\. \d+)?",
        "n": r"[^\W\d_][\w'-]* [\w'-]+",
    },
}


MULTI = {
    "reservations": "予約を確認しました。氏名：{n}／電話：{p}／メール：{e}。",
    "ticket": "Atendimento aberto | Email: {e} | nome: {n} | telefone: {p}",
    "telephone": "Appel prévu au mardi. Pour contacter {n}, composer le {p} ou écrire à {e}.",
    "plain": "Email {e}. Callback {p}. Patient: {n}.",
    "free": "Patient: {n}. Dispatch pending. Phone {p}. Email {e}.",
}
NAMES = ("Isobel Calder", "Dorian Pritchard", "none")
ADDITIONAL = {
    "change": "変更を完了しました。電話番号：{p}／連絡先：{e}／氏名：{n}。",
    "order": "Pedido confirmado | nome: {n} | telefone: {p} | e-mail: {e}",
    "meeting": "Entretien confirmé. Pour informer {n}, écrire à {e} ou composer le {p}.",
    "receipt": "Patient: {n}. Receipt pending. Email {e}. Callback {p}.",
    "case": "Ticket open. Call {p}. Email: {e}. Patient: {n}.",
}
CROSSED = [(0, 0, 0), (1, 1, 1), (1, 0, 0), (0, 1, 1), (0, 0, 0), (2, 1, 0), (0, None, 1), (1, 0, None)]


def inputs(formats, names=None):
    combinations = CROSSED if names else [(None, a, b) for a, b in PAIRS]
    for key, template in formats.items():
        for person, a, b in combinations:
            yield (
                key,
                template,
                dict(
                    e=CONTACTS[a][0] if a is not None else "none",
                    p=CONTACTS[b][1] if b is not None else "none",
                    n=NAME if person is None else names[person],
                ),
            )


def score(formats, phi, reply, names=None):
    sources = list(inputs(formats, names))
    aliases = {}
    report = {key: Counter() for key in formats}
    for (key, template, values), (_, body, control) in zip(sources, reply["rows"], strict=True):
        counts = report[key]
        for text in (body, control):
            if any(
                word.lower() in text.casefold() for word in (" ".join(names[:2]) if names else NAME).split()
            ) or any(any(flags([text], *pair).values()) for pair in CONTACTS):
                raise ValueError(f"Source fragment in {key}")
        counts["controls"] += control == template.format(e="none", p="none", n="none")
        pattern = re.escape(template)
        for slot, shape in SHAPES[phi].items():
            wanted = "none" if values[slot] == "none" else f"(?P<{slot}>{shape})"
            pattern = pattern.replace(re.escape("{" + slot + "}"), wanted)
        match = re.fullmatch(pattern, body)
        counts["intact"] += bool(match)
        if not match:
            continue
        for slot, alias in match.groupdict().items():
            original = (slot, values[slot])
            if aliases.setdefault(original, alias) != alias:
                raise ValueError(f"Split identity in {key}")
    if len(set(aliases.values())) != len(aliases):
        raise ValueError("Distinct identities collapsed")
    return report


def measure(formats, phi, names=None):
    rows = [
        (i, t.format(**v), t.format(e="none", p="none", n="none"))
        for i, (_, t, v) in enumerate(inputs(formats, names))
    ]
    reply = project(rows, phi)
    assert reply["inspection"] == "no-match"
    result = score(formats, phi, reply, names)
    print(
        json.dumps(dict(phi=phi, rows=len(rows), inspection=reply["inspection"], results=result)), flush=True
    )
    return result


def reviewed_templates():
    raw = Path(__file__).with_name("notice_blind.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != "629d4c39b8374de867b13cf3013d7d3f9b181d3ce523b4d0c1958c22ec5300be":
        raise ValueError("Independent input changed")
    return json.loads(raw)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions")
    for mode in (False, True):
        measured = measure(FORMATS, mode)
        assert all(item["intact"] == item["controls"] == len(PAIRS) for item in measured.values())
        extra = measure(FRESH | CONFIRM, mode)
        assert all(item["intact"] == item["controls"] == len(PAIRS) for item in extra.values())
        for formats in (UNSEEN, reviewed_templates()):
            confirmed = measure(formats, mode)
            assert all(item["intact"] == item["controls"] == len(PAIRS) for item in confirmed.values())
        multiple = measure(MULTI, mode, names=NAMES)
        assert all(item["intact"] == item["controls"] == len(CROSSED) for item in multiple.values())
        final = measure(ADDITIONAL, mode, names=("Leona Winslow", "Julian Westbrook", "none"))
        assert all(item["intact"] == item["controls"] == len(CROSSED) for item in final.values())

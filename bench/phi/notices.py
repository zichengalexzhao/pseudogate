"""Additional controls; preserve original template bytes and query order."""

import io
import json
import os
import re
import secrets
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import duckdb
from pseudogate.agent_cli import run

CASES = [
    ("claims", "Referral accepted", "Email {e}. Callback {p}. {u}."),
    ("orders", "Pedido enviado", "{u} — destino: {e} | teléfono: {p}"),
    ("ledger", "Zahlung bestätigt", "{u}. Kontakt <{e}>. Telefon {p}."),
    ("support", "工单已关闭", "{u}。邮箱：{e}，电话：{p}。"),
    ("messages", "Réponse reçue", "{u} / {p} / {e}"),
    ("logs", "Queue retry", "{u} | owner={e}; mobile={p}"),
    ("shipping", "Lieferung erfasst", "{u}. Kontakt <{e}>. Telefon {p}."),
    ("booking", "Réservation confirmée", "{u} / {p} / {e}"),
    ("returns", "Caso abierto", "{u} — Correo: {e} | Teléfono: {p}"),
]

KEYS = {
    "shipping": ["Kontakt", "Telefon"],
    "booking": [],
    "returns": ["Correo", "Teléfono"],
    "claims": ["Email", "Callback"],
    "orders": ["destino", "teléfono"],
    "ledger": ["Kontakt", "Telefon"],
    "support": ["邮箱", "电话"],
    "messages": [],
    "logs": ["owner=", "mobile="],
}


def flags(values, email, phone):
    texts = [v.casefold() for v in values]
    suffix = re.sub(r"\D", "", phone)[-7:]
    return dict(
        email_raw=int(any(email in t for t in texts)),
        phone_raw=int(any(phone in t for t in texts)),
        email_local=int(any(email.split("@")[0] in t for t in texts)),
        phone_suffix=int(any(suffix in re.sub(r"\D", "", t) for t in texts)),
    )


def test_oracle():
    email, phone = "case71023@example.org", "+1 202 555 8401"
    assert all(flags(["clean", email, phone], email, phone).values())
    assert flags(["case71023", "555.8401"], email, phone) == dict(
        email_raw=0, phone_raw=0, email_local=1, phone_suffix=1
    )
    assert not any(flags(["case71024", "555-8402"], email, phone).values())


def measure(phi):
    cases = []
    rows = []
    for index, (domain, phrase, template) in enumerate(CASES):
        for _ in range(25 if index < 6 else 1):
            i = len(rows)
            email, phone = f"case{i + 71023}@example.org", f"+1 202 555 {8401 + i}"
            cases.append((domain, phrase, email, phone))
            rows.append(
                (
                    i,
                    template.format(u=phrase, e=email, p=phone),
                    template.format(u=phrase, e="none", p="none"),
                )
            )
    reply = project(rows, phi)
    assert reply["inspection"] == "no-match"
    texts = [value for row in reply["rows"] for value in row[1:]]
    results = {domain: Counter() for domain in KEYS}
    for i, (domain, phrase, email, phone) in enumerate(cases):
        found = flags(texts, email, phone)
        if any(found.values()):
            raise ValueError("Contact hit requires review")
        counts = results[domain]
        counts.update(found)
        for field, value in zip(("body", "control"), reply["rows"][i][1:], strict=True):
            counts[field + "_lost"] += phrase not in value
            counts[field + "_has_person_token"] += bool(re.search(r"PERSON_[\da-f]{16}", value))
            for key in KEYS[domain]:
                counts[field + "_missing_" + key] += key not in value
    return dict(mode="phi" if phi else "standard", inspection=reply["inspection"], cases=results)



def project(rows, phi):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "data.duckdb"
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE notices(seq INT, body VARCHAR, control VARCHAR)")
            db.executemany("INSERT INTO notices VALUES (?, ?, ?)", rows)
        config = path.with_suffix(".yaml")
        config.write_text(
            'detect: "off"\nmax_rows: 200\n'
            + ("phi: safe_harbor\npublic: [notices.seq]\n" if phi else "clean_free_text: true\n")
        )
        output = io.StringIO()
        stdin = io.StringIO(
            json.dumps(dict(op="query", sql="SELECT seq, body, control FROM notices ORDER BY seq")) + "\n"
        )
        with patch.dict(os.environ, {"PSEUDOGATE_TOKEN_KEY": secrets.token_hex(32)}):
            assert run(["session", "--duckdb", str(path), "--config", str(config)], stdin, output) == 0
        catalog, reply = map(json.loads, output.getvalue().splitlines())
        assert catalog["ok"] and catalog["catalog"]["complete"]
        policy = catalog["catalog"]["protection"]
        assert policy["mode"] == ("phi" if phi else "standard")
        assert policy["text"] == "active" and policy["independent_output_inspection"] == "monitor"
        assert reply["ok"] and not reply["truncated"] and not reply["hidden_groups"]
        assert reply["columns"] == ["seq", "body", "control"]
        assert [r[0] for r in reply["rows"]] == list(range(len(rows)))
        return reply


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions")
    test_oracle()
    for phi in (False, True):
        report = measure(phi)
        print(json.dumps(report, ensure_ascii=False))
        if any(
            n
            for case in report["cases"].values()
            for k, n in case.items()
            if "missing_" in k or k.endswith("_lost")
        ):
            raise ValueError("Missing contact label or status")

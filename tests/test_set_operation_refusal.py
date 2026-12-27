"""Check set-operation refusals and retry plans without a database."""

from __future__ import annotations

import secrets

import pytest

from bench.answers.classify import REFUSED_WAY_FORWARD, Answer, Refusal, classify
from pseudogate import phi
from pseudogate.catalog import Catalog, Column, Table
from pseudogate.detect import JSON_KEYS
from pseudogate.fakes import Fakes
from pseudogate.refusal import Refused
from pseudogate.rewrite import rewrite
from pseudogate.tokens import TokenKey


@pytest.mark.parametrize("protection", ["values", "phi", "json-keys"])
@pytest.mark.parametrize("operator", ["UNION", "INTERSECT", "EXCEPT", "UNION ALL"])
def test_refused_set_operations_name_accepted_queries_with_cleaned_outputs(protection, operator):
    mode = None
    if protection == "values":
        table_name = "support_notes"
        cleaned = Column("note", "VARCHAR", clean_text=True)
    else:
        table_name = "patients"
        if protection == "phi":
            cleaned = Column("intake", "JSON", change=phi.CLEAN)
            mode = phi.Mode(Fakes(TokenKey(secrets.token_bytes(32))))
        else:
            cleaned = Column("intake", "JSON", clean_text=True, detected=JSON_KEYS)
    table = Table("main", table_name, [cleaned])
    catalog = Catalog("duckdb", [table], ["main"])

    with_clause = f"WITH batch AS (SELECT {cleaned.name} FROM {table_name}) "
    left = f"SELECT {cleaned.name} FROM batch WHERE {cleaned.name} IS NULL"
    right = f"SELECT {cleaned.name} FROM batch WHERE {cleaned.name} IS NOT NULL"
    combined = f"{left} {operator} {right}"
    if operator == "UNION ALL":
        combined = f"SELECT {cleaned.name} FROM ({combined}) AS combined"

    with pytest.raises(Refused) as refusal:
        rewrite(with_clause + combined, catalog, max_rows=100, phi=mode)

    error = refusal.value
    assert error.reason == ("phi-text" if protection == "phi" else "free-text")
    verdict = classify(Answer((), ()), Refusal(error.message, error.reason), ordered=False)
    assert (verdict.cls, verdict.detail) == (
        REFUSED_WAY_FORWARD,
        "Send each input SELECT as a separate query, including any WITH clauses it needs.",
    )
    assert "Apply the set operation locally to the complete cleaned results." in error.message
    assert "Matches can differ from matches on stored values." in error.message

    for retry in (left, right, f"{left} UNION ALL {right}"):
        plan = rewrite(with_clause + retry, catalog, max_rows=100, phi=mode)
        assert plan.tables == [table]
        if protection == "phi":
            assert plan.settled_outputs in (None, (None,))
        elif protection == "json-keys":
            assert plan.json_key_columns == {0}
        else:
            assert plan.text_columns is None or plan.text_columns == {0}

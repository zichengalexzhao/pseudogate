"""VEIL-486: a refused demo preview must not run; separate whole-token previews may answer."""

import json
import shutil
from collections import Counter

import psycopg
import pytest
from conftest import open_gateway, watch_database
from leakfuzz import preview_leaks
from preview_cases import PREVIEWS, Shop, assert_previews
from test_pg_endpoint import serve


@pytest.fixture(scope="module")
def shop(demo_duckdb, tmp_path_factory):
    # The gateway may already hold the shared demo open with locked settings.
    # Read expected rows independently of connection lifetime and test order.
    control = tmp_path_factory.mktemp("preview-control") / "shop.duckdb"
    shutil.copyfile(demo_duckdb, control)
    return Shop.read(control)


@pytest.fixture
def preview_gateway(shop_source, monkeypatch, tmp_path):
    dialect, source = shop_source
    audit = tmp_path / "previews.jsonl"
    gateway = open_gateway(dialect, source, "--audit-log", str(audit), monkeypatch=monkeypatch)
    try:
        yield gateway, dialect, audit
    finally:
        gateway.backend.close()
        gateway.audit.close()


def test_inlined_originals_refuse_and_separate_token_previews_answer(preview_gateway, shop, monkeypatch, caplog):
    """VEIL-486: use the public ID for contacts, existing key for spend and whole name token for directory."""
    gateway, dialect, audit = preview_gateway
    messages = assert_previews(gateway, dialect, shop, monkeypatch)
    audit_text = audit.read_text()
    assert not preview_leaks("\n".join([*messages, audit_text, caplog.text]), shop.personal())
    entries = [json.loads(line) for line in audit_text.splitlines()]
    negatives = [entry for entry in entries if entry["outcome"] == "refused"]
    assert len(negatives) == (4 if dialect == "mysql" else 3)
    assert all(entry["rewritten_sql"] is None and entry["rows"] is None for entry in negatives)
    assert [entry["rows"] for entry in entries if entry["outcome"] == "ok"] == [8, 8, 40, 40, 40, 40]


def test_postgres_client_receives_the_same_error_mapping_and_a_whole_token(preview_gateway, shop, monkeypatch, caplog):
    """VEIL-486: verify the wire row and refusal, not just the gateway's Python result."""
    gateway, _, audit = preview_gateway
    seen = watch_database(gateway, monkeypatch)
    endpoint = serve(gateway)
    try:
        with endpoint.connect() as conn:
            contacts = PREVIEWS["contacts"]
            with pytest.raises(psycopg.Error) as refused:
                conn.execute(contacts.original)
            assert refused.value.sqlstate == "0A000"
            assert "stored value's order" in refused.value.diag.message_primary
            assert seen == []
            directory = PREVIEWS["directory"]
            result = conn.execute(directory.sql)
            assert tuple(col.name for col in result.description) == directory.columns
            rows = result.fetchall()
            assert Counter(rows) == Counter(shop.rows("directory"))
    finally:
        endpoint.server.close()
    assert not preview_leaks(str(refused.value) + repr(rows) + audit.read_text() + caplog.text, shop.personal())

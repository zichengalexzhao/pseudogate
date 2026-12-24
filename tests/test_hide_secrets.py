"""Secret-named columns are left out, not tokenized.

Intent: with no config, a column named like password_hash, api_key, access_token,
refresh_token or webhook_secret is absent from results; a query that names it is refused
and the refusal says the owner hid it; a public label serves api_key as stored; check
prints the names of columns that still come back as stored and no values. The columns
and values are made up.
"""

from __future__ import annotations

import pytest
from conftest import TEST_KEY

from pseudogate.cli import build_gateway, main, parse_args
from pseudogate.detect import is_secret_name, kind_for_name
from pseudogate.gateway import GatewayError

API_KEY = "pg-demo-key-7f3a"
PASSWORD_HASH = "hash-demo-not-real"
ACCESS_TOKEN = "access-demo-token"
REFRESH_TOKEN = "refresh-demo-token"
WEBHOOK_SECRET = "whsec-demo-not-real"
STATUS = "open"
SECRETS = {
    "password_hash": PASSWORD_HASH,
    "api_key": API_KEY,
    "access_token": ACCESS_TOKEN,
    "refresh_token": REFRESH_TOKEN,
    "webhook_secret": WEBHOOK_SECRET,
}
STORED = (API_KEY, PASSWORD_HASH, ACCESS_TOKEN, REFRESH_TOKEN, WEBHOOK_SECRET)


@pytest.fixture
def apps_db(tmp_path):
    import duckdb

    path = tmp_path / "apps.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(
            "CREATE TABLE apps (id INTEGER, status VARCHAR, password_hash VARCHAR, api_key VARCHAR, "
            "access_token VARCHAR, refresh_token VARCHAR, webhook_secret VARCHAR)"
        )
        con.execute(
            "INSERT INTO apps VALUES (1, ?, ?, ?, ?, ?, ?)",
            [STATUS, PASSWORD_HASH, API_KEY, ACCESS_TOKEN, REFRESH_TOKEN, WEBHOOK_SECRET],
        )
    return path


def open_gateway(apps_db, tmp_path, monkeypatch, config: str | None = None, phi: bool = False):
    """Serve the scratch database and wait for the value scan, which reads no hidden column."""
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    args = ["--duckdb", str(apps_db), "--detected-file", str(tmp_path / "detected.yaml")]
    if config is not None:
        path = tmp_path / "pseudogate.yaml"
        path.write_text(config, encoding="utf-8")
        args += ["--config", str(path)]
    if phi:
        args.append("--phi")
    gateway = build_gateway(parse_args(args))
    if gateway.scan:
        gateway.scan.join()
    return gateway


def test_secret_named_columns_are_absent_from_results(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch)
    try:
        result = gateway.query("SELECT * FROM apps", "run_query")
        text = gateway.run_query("SELECT * FROM apps")
    finally:
        gateway.backend.close()
    assert result.columns == ["id", "status"]
    assert result.rows == [(1, STATUS)]
    assert STATUS in text
    assert not [value for value in STORED if value in text]
    assert "TEXT_" not in text and "SECRET_" not in text


def test_list_tables_names_the_hidden_columns_and_no_value(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch)
    try:
        listing = gateway.list_tables()
        described = gateway.describe_table("apps")
    finally:
        gateway.backend.close()
    assert "hidden by the owner: password_hash, api_key, access_token, refresh_token, webhook_secret" in listing
    assert "| api_key | VARCHAR | hidden by the owner |" in described
    assert not [value for value in STORED if value in listing + described]


def test_a_query_that_names_a_secret_column_is_refused(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch)
    try:
        with pytest.raises(GatewayError, match="owner hid") as refused:
            gateway.run_query("SELECT api_key FROM apps")
        assert refused.value.reason == "hidden-column"
        assert API_KEY not in str(refused.value)
        for name in SECRETS:
            with pytest.raises(GatewayError, match="owner hid"):
                gateway.run_query(f"SELECT {name} FROM apps")
    finally:
        gateway.backend.close()


def test_an_explicit_label_on_a_secret_name_is_kept(apps_db, tmp_path, monkeypatch):
    # README: a column with an explicit label keeps that label, even when public: lists it.
    config = "personal:\n  apps.api_key: EMAIL\npublic: [apps.api_key]\n"
    gateway = open_gateway(apps_db, tmp_path, monkeypatch, config)
    try:
        result = gateway.query("SELECT api_key FROM apps", "run_query")
    finally:
        gateway.backend.close()
    assert str(result.rows[0][0]).startswith("EMAIL_")
    assert API_KEY not in str(result.rows)


def test_a_public_api_key_comes_back_raw(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch, "public: [apps.api_key]\n")
    try:
        result = gateway.query("SELECT api_key, status FROM apps", "run_query")
    finally:
        gateway.backend.close()
    assert result.columns == ["api_key", "status"]
    assert result.rows == [(API_KEY, STATUS)]


def test_check_prints_raw_column_names_and_no_values(apps_db, monkeypatch, capsys):
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    with pytest.raises(SystemExit) as finished:
        main(["check", "--duckdb", str(apps_db)])
    out = capsys.readouterr().out
    assert finished.value.code == 0
    assert "raw: main.apps.id comes back as stored" in out
    assert "raw: main.apps.status comes back as stored" in out
    assert "hidden: main.apps.api_key is hidden by its name; the owner hid it" in out
    assert "hidden: main.apps.password_hash is hidden by its name; the owner hid it" in out
    assert not [value for value in STORED if value in out]


def test_strict_hides_a_secret_instead_of_tokenizing_it(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch, "strict: true\n")
    try:
        result = gateway.query("SELECT * FROM apps", "run_query")
        with pytest.raises(GatewayError, match="owner hid"):
            gateway.run_query("SELECT api_key FROM apps")
    finally:
        gateway.backend.close()
    assert result.columns == ["id", "status"]
    assert result.rows[0][0] == 1
    assert str(result.rows[0][1]).startswith("TEXT_")
    assert API_KEY not in str(result.rows)


def test_phi_mode_hides_a_secret_named_column(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch, phi=True)
    try:
        result = gateway.query("SELECT * FROM apps", "run_query")
        with pytest.raises(GatewayError, match="owner hid") as refused:
            gateway.run_query("SELECT api_key FROM apps")
    finally:
        gateway.backend.close()
    assert "api_key" not in result.columns
    assert API_KEY not in str(result.rows)
    assert refused.value.reason == "hidden-column"


@pytest.mark.parametrize(
    ("column", "secret"),
    [
        ("api_key", True),
        ("password_hash", True),
        ("access_token", True),
        ("refresh_token", True),
        ("webhook_secret", True),
        ("user_api_key", True),
        ("apiKey", True),
        ("token_count", False),
        ("token_address", False),
        ("authorization_number", False),
        ("api_key_no", False),
        ("api_key_created_at", False),
        ("status", False),
        ("email", False),
    ],
)
def test_secret_names_match_the_last_words_only(column, secret):
    assert is_secret_name(column) is secret
    if secret:
        assert kind_for_name(column) is None


def test_phi_mode_keeps_an_explicit_label_on_a_secret_name(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch, "personal:\n  apps.api_key: EMAIL\n", phi=True)
    try:
        result = gateway.query("SELECT api_key FROM apps", "run_query")
    finally:
        gateway.backend.close()
    assert API_KEY not in str(result.rows)
    # PHI mode serves a labelled EMAIL column as a made-up address, not as a token or the stored key.
    assert str(result.rows[0][0]).endswith("@example.com")


def test_the_audit_log_does_not_count_a_hidden_column_as_read(apps_db, tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", TEST_KEY)
    log = tmp_path / "audit.jsonl"
    args = ["--duckdb", str(apps_db), "--detected-file", str(tmp_path / "detected.yaml"), "--audit-log", str(log)]
    gateway = build_gateway(parse_args(args))
    try:
        gateway.run_query("SELECT * FROM apps")
        gateway.audit.close()
    finally:
        gateway.backend.close()
    read = [column["column"] for column in json.loads(log.read_text().splitlines()[-1])["columns"]]
    assert sorted(read) == ["id", "status"]


def test_a_table_of_only_secrets_refuses_an_unsupported_clause_without_calling_it_personal(tmp_path, monkeypatch):
    import duckdb

    path = tmp_path / "keys.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE keys (api_key VARCHAR)")
    gateway = open_gateway(path, tmp_path, monkeypatch)
    try:
        with pytest.raises(GatewayError, match="^WITH ORDINALITY is not supported on main.keys") as refused:
            gateway.run_query("SELECT * FROM keys WITH ORDINALITY")
    finally:
        gateway.backend.close()
    assert "personal" not in str(refused.value)


def test_schema_marks_a_hidden_column(apps_db, tmp_path, monkeypatch):
    gateway = open_gateway(apps_db, tmp_path, monkeypatch)
    try:
        text = gateway.schema()
    finally:
        gateway.backend.close()
    assert "api_key varchar hidden" in text
    assert "status varchar" in text and "status varchar hidden" not in text

"""The setup-page plan requires startup logs to keep token keys and passwords private."""

import logging

import pytest

from pseudogate import cli, keystore
from pseudogate.source import Source


@pytest.mark.parametrize("command", ["server", "suggest"])
@pytest.mark.parametrize("error_type", [ValueError, keystore.ReadRefused])
def test_startup_failure_log_hides_credentials(command, error_type, monkeypatch, caplog):
    key = "made-up-token-key-for-demo-shop-4f9c2a"
    env_password = "made-up-env-password-Qz81"
    saved_password = "made-up-saved-password-Js62"
    mysql_password = "made-up-mysql-password-Na71"
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", key)
    monkeypatch.setenv("PGPASSWORD", env_password)
    monkeypatch.setenv("MYSQL_PWD", mysql_password)
    source = Source("postgres", "host=localhost dbname=shop", "--postgres")

    def refuse(args):
        args.database_password = saved_password
        raise error_type(f"connection failed: {key} {env_password} {saved_password} {mysql_password}")

    with caplog.at_level(logging.ERROR, logger="pseudogate"):
        if command == "server":
            args = cli.parse_args(["--postgres", source.target, "--connection", "shop"])
            monkeypatch.setattr(cli, "build_gateway", refuse)
            gateway, message, _ = cli._try_gateway(args, source)
            assert gateway is None
            assert message is not None
            for secret in (key, env_password, saved_password, mysql_password):
                assert secret not in message
        else:
            monkeypatch.setattr(cli, "run_suggest", refuse)
            with pytest.raises(SystemExit) as exit_code:
                cli.main(["suggest", "--postgres", source.target, "--connection", "shop"])
            assert exit_code.value.code == 2
    assert ("could not start" if error_type is ValueError else "connection failed:") in caplog.text
    for secret in (key, env_password, saved_password, mysql_password):
        assert secret not in caplog.text


@pytest.mark.parametrize("command", ["server", "suggest"])
def test_store_read_failure_does_not_echo_a_saved_secret(command, monkeypatch, caplog):
    from keyring.errors import KeyringError
    from memory_keyring import MemoryKeyring

    key = "made-up-token-key-in-store-4f9c2a"
    password = "made-up-password-in-store-Qz81"
    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keystore, "_backend", lambda: backend)

    def refuse(*args):
        raise KeyringError(f"could not read {key} {password}")

    monkeypatch.setattr(backend, "get_password", refuse)
    source = Source("postgres", "host=localhost dbname=shop", "--postgres")

    def start(args):
        keystore.read("shop", keystore.TOKEN_KEY)

    with caplog.at_level(logging.ERROR, logger="pseudogate"):
        if command == "server":
            args = cli.parse_args(["--postgres", source.target, "--connection", "shop"])
            monkeypatch.setattr(cli, "build_gateway", start)
            _, message, _ = cli._try_gateway(args, source)
            assert key not in message and password not in message
        else:
            monkeypatch.setattr(cli, "run_suggest", start)
            with pytest.raises(SystemExit) as exit_code:
                cli.main(["suggest", "--postgres", source.target, "--connection", "shop"])
            assert exit_code.value.code == 2
    assert "could not read" in caplog.text
    assert key not in caplog.text and password not in caplog.text


@pytest.mark.parametrize("key_set, expected_status", [(False, "problem"), (True, "warn")])
def test_check_hides_backend_initialization_error(key_set, expected_status, monkeypatch, tmp_path):
    import keyring

    secret = "made-up-initialization-secret-Rq92"

    def fail_initialization():
        raise RuntimeError(f"backend could not load {secret}")

    monkeypatch.setattr(keyring, "get_keyring", fail_initialization)
    environ = {"PSEUDOGATE_TOKEN_KEY": "made-up-demo-key-3848abcd"} if key_set else {}
    args = cli.parse_args(["--demo", "--connection", "shop"], check=True)
    report = cli.run_check(args, environ, tmp_path, tmp_path)
    lines = [line for line in report.lines if line.item == "secrets"]
    assert [(line.status, line.text) for line in lines] == [
        (expected_status, "could not read the secrets of connection shop: keyring could not load the backend "
         "it is set to use (RuntimeError). " + keystore._INSTEAD)
    ]
    assert secret not in report.text() and secret not in report.json()


@pytest.mark.parametrize("source, key_set, expected_status", [
    (["--demo"], False, "problem"),
    (["--demo"], True, "warn"),
    ([], False, "problem"),
])
def test_check_uses_one_redacted_store_diagnostic(source, key_set, expected_status, monkeypatch, tmp_path):
    secret = "made-up-password-inside-error-Zf82"

    def fail_store():
        raise keystore.ReadRefused(f"the store refused {secret}")

    monkeypatch.setattr(keystore, "_backend", fail_store)
    environ = {"PGPASSWORD": secret}
    if key_set:
        environ["PSEUDOGATE_TOKEN_KEY"] = "made-up-demo-key-3848abcd"
    args = cli.parse_args([*source, "--connection", "shop"], check=True)
    report = cli.run_check(args, environ, tmp_path, tmp_path)
    lines = [line for line in report.lines if line.item == "secrets"]
    assert [(line.status, line.text) for line in lines] == [
        (expected_status, "could not read the secrets of connection shop: the store refused [hidden]")
    ]
    assert secret not in report.text() and secret not in report.json()


@pytest.mark.parametrize("store_state", ["saved", "empty", "refused", "short-key"])
@pytest.mark.parametrize("sensitive_name", [True, False])
def test_check_redacts_a_connection_label_that_matches_a_credential(store_state, sensitive_name, monkeypatch, tmp_path):
    import json
    from memory_keyring import MemoryKeyring

    credential = "madeupconnectionkey3848abcd123456"
    name = credential if sensitive_name else "shop"
    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keystore, "_backend", lambda: backend)
    if store_state == "saved":
        backend.set_password("pseudogate", f"{name}/token-key", "made-up-store-token-0123456789")
    elif store_state == "short-key":
        backend.set_password("pseudogate", f"{name}/token-key", "short")
    elif store_state == "refused":
        def refuse(*args):
            raise keystore.ReadRefused("the test store refused the read")
        monkeypatch.setattr(backend, "get_password", refuse)

    environ = {"PGPASSWORD": credential}
    args = cli.parse_args(["--demo", "--connection", name], check=True)
    report = cli.run_check(args, environ, tmp_path, tmp_path)
    text, structured = report.text(), report.json()
    json.loads(structured)
    if sensitive_name:
        assert credential not in text and credential not in structured
        assert "[hidden]" in text and "[hidden]" in structured
    else:
        assert credential not in text and credential not in structured
        assert "connection shop" in text
        assert "shop" in structured


@pytest.mark.parametrize("store_state", ["saved", "refused"])
def test_check_does_not_print_a_connection_label_matching_the_environment_key(store_state, monkeypatch, tmp_path):
    from memory_keyring import MemoryKeyring

    key = "madeupconnectionkey3848abcd123456"
    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keystore, "_backend", lambda: backend)
    if store_state == "saved":
        backend.set_password("pseudogate", f"{key}/database-password", "made-up-store-password")
    else:
        def refuse(*args):
            raise keystore.ReadRefused("the test store refused the read")
        monkeypatch.setattr(backend, "get_password", refuse)
    args = cli.parse_args(["--demo", "--connection", key], check=True)
    report = cli.run_check(args, {"PSEUDOGATE_TOKEN_KEY": key}, tmp_path, tmp_path)
    assert key not in report.text() and key not in report.json()
    assert "[hidden]" in report.text() and "[hidden]" in report.json()


@pytest.mark.parametrize("state", ["empty", "short-key"])
@pytest.mark.parametrize("sensitive_name", [True, False])
def test_check_gives_usable_key_recovery_for_connection_label(state, sensitive_name, monkeypatch, tmp_path):
    from memory_keyring import MemoryKeyring

    credential = "madeupconnectionkey3848abcd123456"
    name = credential if sensitive_name else "shop"
    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keystore, "_backend", lambda: backend)
    if state == "short-key":
        backend.set_password("pseudogate", f"{name}/token-key", "short")
    args = cli.parse_args(["--demo", "--connection", name], check=True)
    report = cli.run_check(args, {"PGPASSWORD": credential}, tmp_path, tmp_path)
    text = report.text()
    assert credential not in text and credential not in report.json()
    if sensitive_name:
        assert "pseudogate secret set --connection YOUR_CONNECTION_NAME token-key" in text
        assert "replace YOUR_CONNECTION_NAME with the connection name from your settings" in text
    else:
        assert "pseudogate secret set --connection shop token-key" in text
        assert "YOUR_CONNECTION_NAME" not in text


@pytest.mark.parametrize("database", ["postgres", "mysql"])
@pytest.mark.parametrize("sensitive_name", [True, False])
def test_startup_password_advice_explains_a_hidden_connection_name(database, sensitive_name):
    from argparse import Namespace

    credential = "madeupconnectionkey3848abcd123456"
    name = credential if sensitive_name else "shop"
    if database == "postgres":
        psycopg = pytest.importorskip("psycopg")
        error = psycopg.OperationalError("no password supplied")
        source = Source("postgres", "host=localhost dbname=shop")
    else:
        pymysql = pytest.importorskip("pymysql")
        error = pymysql.err.OperationalError(1045, "Access denied (using password: NO)")
        source = Source("mysql", "mysql://reader@localhost/shop")
    args = Namespace(connection=name)
    text = cli.startup_failure(error, source, args, {"PSEUDOGATE_TOKEN_KEY": credential})
    assert credential not in text
    if sensitive_name:
        assert "pseudogate secret set --connection YOUR_CONNECTION_NAME database-password" in text
        assert "replace YOUR_CONNECTION_NAME with the connection name from your settings" in text
    else:
        assert "pseudogate secret set --connection shop database-password" in text
        assert "YOUR_CONNECTION_NAME" not in text


@pytest.mark.parametrize("state", ["empty", "short-key"])
@pytest.mark.parametrize("sensitive_name", [True, False])
def test_key_recovery_command_survives_a_credential_in_its_fixed_syntax(state, sensitive_name, monkeypatch, tmp_path):
    from memory_keyring import MemoryKeyring

    backend = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keystore, "_backend", lambda: backend)
    name = "key" if sensitive_name else "shop"
    if state == "short-key":
        backend.set_password("pseudogate", f"{name}/token-key", "short")
    args = cli.parse_args(["--demo", "--connection", name], check=True)
    report = cli.run_check(args, {"PGPASSWORD": "key"}, tmp_path, tmp_path)
    shown = "YOUR_CONNECTION_NAME" if sensitive_name else "shop"
    assert f"pseudogate secret set --connection {shown} token-key" in report.text()
    if sensitive_name:
        assert "replace YOUR_CONNECTION_NAME with the connection name from your settings" in report.text()
        assert "--connection key " not in report.text() and "--connection key " not in report.json()


@pytest.mark.parametrize("database", ["postgres", "mysql"])
@pytest.mark.parametrize("sensitive_name", [True, False])
def test_password_recovery_command_survives_a_credential_in_its_fixed_syntax(database, sensitive_name):
    from argparse import Namespace

    if database == "postgres":
        psycopg = pytest.importorskip("psycopg")
        error = psycopg.OperationalError("no password supplied")
        source = Source("postgres", "host=localhost dbname=shop")
        environ = {"MYSQL_PWD": "password"}
    else:
        pymysql = pytest.importorskip("pymysql")
        error = pymysql.err.OperationalError(1045, "Access denied (using password: NO)")
        source = Source("mysql", "mysql://reader@localhost/shop")
        environ = {"PGPASSWORD": "password"}
    name = "password" if sensitive_name else "shop"
    text = cli.startup_failure(error, source, Namespace(connection=name), environ)
    shown = "YOUR_CONNECTION_NAME" if sensitive_name else "shop"
    assert f"pseudogate secret set --connection {shown} database-password" in text
    if sensitive_name:
        assert "replace YOUR_CONNECTION_NAME with the connection name from your settings" in text
        assert "--connection password " not in text


@pytest.mark.parametrize("command", ["server", "suggest", "check"])
@pytest.mark.parametrize("error_type", [ValueError, Exception])
def test_unrecognized_startup_failure_never_forwards_transformed_credentials(command, error_type, monkeypatch, caplog, tmp_path):
    """The setup-page plan forbids credentials in startup logs, tool replies and check output."""
    from pseudogate.source import not_serving

    password = "madeup-db-password-zx85"
    transformed = password.upper()
    monkeypatch.setenv("PGPASSWORD", password)

    def fail(*args, **kwargs):
        raise error_type(f"external diagnostic: {transformed}")

    args = cli.parse_args(["--demo", "--connection", "shop"], check=command == "check")
    source = Source("demo", "shop", "--demo")
    with caplog.at_level(logging.ERROR, logger="pseudogate"):
        if command == "server":
            monkeypatch.setattr(cli, "build_gateway", fail)
            _, message, _ = cli._try_gateway(args, source)
            output = caplog.text + not_serving(message)
        elif command == "suggest":
            monkeypatch.setattr(cli, "run_suggest", fail)
            with pytest.raises(SystemExit) as result:
                cli.main(["suggest", "--demo", "--connection", "shop"])
            assert result.value.code == 2
            output = caplog.text
        else:
            monkeypatch.setattr(cli, "_prepare", fail)
            report = cli.run_check(args, {"PGPASSWORD": password, "PSEUDOGATE_TOKEN_KEY": "made-up-demo-key-0123456789"}, tmp_path, tmp_path)
            output = report.text() + report.json()
            assert not report.ready
    assert transformed not in output and password not in output
    assert "could not start" in output


@pytest.mark.parametrize("family", ["postgres", "mysql", "duckdb", "google_auth", "bigquery_forbidden", "bigquery_missing", "bigquery_other"])
def test_unclassified_provider_details_do_not_reach_startup_diagnostics(family):
    """The setup-page plan excludes credentials from shared startup diagnostics."""
    from argparse import Namespace

    sentinel = "MADEUP-DB-PASSWORD-ZX85"
    if family == "postgres":
        error = pytest.importorskip("psycopg").OperationalError(sentinel)
        source = Source("postgres", "host=localhost dbname=shop", "--postgres")
    elif family == "mysql":
        error = pytest.importorskip("pymysql").err.OperationalError(9999, sentinel)
        source = Source("mysql", "mysql://reader@localhost/shop", "--mysql")
    elif family == "duckdb":
        error = pytest.importorskip("duckdb").IOException(sentinel)
        source = Source("duckdb", "shop.duckdb", "--duckdb")
    else:
        name = {"google_auth": "UnexpectedError", "bigquery_forbidden": "Forbidden", "bigquery_missing": "NotFound", "bigquery_other": "UnexpectedError"}[family]
        module = "google.auth.fake" if family == "google_auth" else "google.api_core.fake"
        error = type(name, (Exception,), {"__module__": module})(sentinel)
        source = Source("bigquery", "example-project", "--bigquery")
    message = cli.startup_failure(error, source, Namespace(connection="shop"), {"PGPASSWORD": sentinel.lower()})
    assert sentinel not in message
    assert ";" in message


def test_role_refusal_uses_structured_fields_not_arbitrary_exception_text():
    """The setup-page plan keeps startup diagnostics private without losing role advice."""
    from argparse import Namespace
    from pseudogate.backends import UnsafeRoleError

    error = UnsafeRoleError("Postgres", "reader", "member", role="pg_execute_server_program")
    error.args = ("provider detail: MADEUP-DB-PASSWORD-ZX85",)
    source = Source("postgres", "host=localhost dbname=shop user=reader", "--postgres")
    message = cli.startup_failure(error, source, Namespace(connection="shop"), {"PGPASSWORD": "madeup-db-password-zx85"})
    assert "MADEUP-DB-PASSWORD-ZX85" not in message
    assert "member of pg_execute_server_program" in message
    assert "only SELECT" in message


@pytest.mark.parametrize("kind", ["certificate", "listener", "detector", "configuration"])
def test_controlled_startup_failures_keep_advice_without_external_detail(kind, tmp_path):
    """The setup-page plan requires safe diagnostics and actionable startup recovery."""
    from argparse import Namespace
    from pseudogate.freetext import DetectionError
    from pseudogate.pgwire import ListenError, TLSConfigError

    sentinel = "MADEUP-DB-PASSWORD-ZX85"
    if kind == "certificate":
        error, expected = TLSConfigError("server-cert.pem", "server-key.pem"), "check that both files are readable"
    elif kind == "listener":
        error, expected = ListenError("127.0.0.1", 5433), "check the address"
    elif kind == "detector":
        error, expected = DetectionError(ValueError()), "Presidio failed"
    else:
        from pseudogate.config import ConfigReadError, load_settings

        with pytest.raises(ConfigReadError) as failure:
            load_settings(tmp_path / "shop.yaml")
        error, expected = failure.value, "check that it exists and is readable"
    error.args = (f"external detail: {sentinel}",)
    args = Namespace(connection="shop", config="shop.yaml")
    source = Source("demo", "shop", "--demo")
    message = cli.startup_failure(error, source, args, {"PGPASSWORD": sentinel.lower()})
    assert sentinel not in message
    assert expected in message


@pytest.mark.parametrize("output_format", ["text", "json"])
def test_check_reports_malformed_config_without_quoting_its_contents(output_format, monkeypatch, tmp_path, capsys):
    """The setup-page plan prohibits secrets in check text and JSON, even for invalid configuration."""
    sentinel = "made-up-config-password-qz86"
    config = tmp_path / "shop.yaml"
    config.write_text(f'personal: "{sentinel}\n', encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "made-up-demo-key-0123456789")
    monkeypatch.setenv("HOME", str(tmp_path))
    args = ["check", "--demo", "--config", str(config)]
    if output_format == "json":
        args.append("--json")
    with pytest.raises(SystemExit) as result:
        cli.main(args)
    output = capsys.readouterr()
    assert result.value.code == 1
    assert sentinel not in output.out + output.err
    assert "could not parse configuration file" in output.out
    assert "line" in output.out and "column" in output.out


@pytest.mark.parametrize("case", ["short-key", "mysql-options", "audit-path", "endpoint-password"])
def test_first_party_validation_retains_actionable_safe_advice(case, tmp_path):
    """The startup-error plan keeps first-party fixes useful without printing credentials."""
    from argparse import Namespace
    from pseudogate.backends import mysql_connect_args
    from pseudogate.config import Settings
    from pseudogate.diagnostics import ValidationError
    from pseudogate.tokens import TokenKey

    args = Namespace(connection="shop", audit_log=str(tmp_path / "missing" / "audit.log"))
    source = Source("mysql", "mysql://reader@localhost/shop", "--mysql")
    if case == "audit-path":
        with pytest.raises(OSError) as failure:
            cli._open_audit(args, Settings())
        expected = "audit_log: could not open"
    else:
        with pytest.raises(ValidationError) as failure:
            if case == "short-key":
                TokenKey(b"short")
            elif case == "mysql-options":
                mysql_connect_args("mysql://reader@localhost/shop?unrecognized=made-up-value")
            else:
                cli.endpoint_password({})
        expected = {"short-key": "at least 16 bytes", "mysql-options": "unsupported options", "endpoint-password": "set PSEUDOGATE_PG_PASSWORD"}[case]
    message = cli.startup_failure(failure.value, source, args, {})
    assert expected in message
    assert "made-up-value" not in message


@pytest.mark.parametrize("contents", ["dbt_manifest: [1]\n", "1: value\nunexpected: value\n"])
@pytest.mark.parametrize("output_format", ["text", "json"])
def test_check_reports_type_invalid_configuration(contents, output_format, monkeypatch, tmp_path, capsys):
    """The check contract reports invalid config instead of losing its text or JSON report."""
    config = tmp_path / "shop.yaml"
    config.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "made-up-demo-key-0123456789")
    monkeypatch.setenv("HOME", str(tmp_path))
    args = ["check", "--demo", "--config", str(config)]
    if output_format == "json":
        args.append("--json")
    with pytest.raises(SystemExit) as result:
        cli.main(args)
    output = capsys.readouterr()
    assert result.value.code == 1
    assert "problem" in output.out and "config" in output.out
    assert "Traceback" not in output.err


@pytest.mark.parametrize("command", ["reveal", "token", "flow"])
@pytest.mark.parametrize("sensitive_name", [True, False])
def test_terminal_configuration_diagnostic_hides_sensitive_file_name(command, sensitive_name, tmp_path):
    """The approved setup plan keeps credentials out of terminal diagnostics."""
    from terminal import environment, run

    key = "made-up-token-key-zx851234567890"
    name = key if sensitive_name else "shop-config"
    config = tmp_path / f"{name}.yaml"
    config.write_text('personal: "unfinished\n', encoding="utf-8")
    commands = {
        "reveal": ["reveal", "EMAIL_0123456789abcdef", "--demo"],
        "token": ["token", "EMAIL", "person@example.org", "--demo"],
        "flow": ["flow"],
    }
    code, output, _ = run(commands[command], tmp_path, env=environment(PSEUDOGATE_TOKEN_KEY=key, PSEUDOGATE_CONFIG=str(config)))
    assert code == 2
    assert key not in output
    assert "could not parse configuration file" in output and "line" in output and "column" in output
    assert ("[hidden]" if sensitive_name else name) in output


def test_mysql_invalid_port_has_actionable_fixed_advice():
    """The startup plan keeps setup advice without quoting a connection password."""
    from argparse import Namespace
    from pseudogate.backends import mysql_connect_args

    url = "mysql://reader:made-up-db-password@localhost:not-a-port/shop"
    with pytest.raises(ValueError) as failure:
        mysql_connect_args(url)
    message = cli.startup_failure(failure.value, Source("mysql", url, "--mysql"), Namespace(connection="shop"), {})
    assert "port is not a number" in message
    assert "made-up-db-password" not in message


@pytest.mark.parametrize("kind", ["relative-missing", "directory", "unreadable"])
def test_check_names_an_unreadable_configuration_file(kind, monkeypatch, tmp_path, capsys):
    """The check contract gives actionable advice for a configuration file it cannot read."""
    from pathlib import Path

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PSEUDOGATE_TOKEN_KEY", "made-up-demo-key-0123456789")
    if kind == "relative-missing":
        name = "./missing.yaml"
    elif kind == "directory":
        (tmp_path / "config-dir").mkdir()
        name = "config-dir"
    else:
        path = tmp_path / "unreadable.yaml"
        path.write_text("personal: {}\n", encoding="utf-8")
        path.chmod(0)
        name = str(path)
    try:
        with pytest.raises(SystemExit) as result:
            cli.main(["check", "--demo", "--config", name])
        output = capsys.readouterr()
        assert result.value.code == 1
        assert "problem" in output.out and "could not read configuration file" in output.out
        assert Path(name).name in output.out
        assert "check that it exists and is readable" in output.out
    finally:
        if kind == "unreadable":
            path.chmod(0o600)


@pytest.mark.parametrize("command", ["reveal", "token", "flow"])
@pytest.mark.parametrize("database", ["postgres", "mysql"])
def test_terminal_configuration_diagnostic_hides_password_in_database_address(command, database, tmp_path):
    """The setup-page plan keeps address passwords out of configuration error logs."""
    from terminal import environment, run

    password = "made-up-address-password-qz8632"
    config = tmp_path / f"{password}.yaml"
    config.write_text('personal: "unfinished\n', encoding="utf-8")
    url = f"{database}://reader:{password}@localhost/shop"
    commands = {
        "reveal": ["reveal", "EMAIL_0123456789abcdef"],
        "token": ["token", "EMAIL", "person@example.org"],
        "flow": ["flow"],
    }
    code, output, _ = run(commands[command], tmp_path, env=environment(PSEUDOGATE_SOURCE=url, PSEUDOGATE_CONFIG=str(config)))
    assert code == 2
    assert password not in output and "[hidden]" in output
    assert "could not parse configuration file" in output

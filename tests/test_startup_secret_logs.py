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
    assert "connection failed:" in caplog.text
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

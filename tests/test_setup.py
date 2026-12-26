"""Intent: the approved setup page shows check's metadata behind a local, expiring browser session."""

from __future__ import annotations

import http.client
import json
import os
import pty
import select
import shlex
import signal
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import duckdb
import keyring.core
import pytest
from starlette.testclient import TestClient

from memory_keyring import MemoryKeyring
from terminal import environment

from pseudogate import keystore, phitext, setup
from pseudogate.cli import PatternDetector, parse_setup_args, run_check
from pseudogate.source import redact_diagnostic
from pseudogate.valuescan import ValueScan
from pseudogate.demo import DEMO_CONFIG, build_demo_duckdb

ORIGIN = "http://127.0.0.1:45231"
TAB = "2b" * 32
SAVED_KEY = "made-up-setup-store-key-4f9c"
SAVED_PASSWORD = "made-up-setup-store-password-Qz8"


@pytest.fixture
def session():
    page = setup.SetupPage(45231, {"tables": ["customers", "orders"]})
    return page, TestClient(page, base_url=ORIGIN)


def exchange(client, token, *, origin=ORIGIN):
    response = client.post("/session", headers={"origin": origin, "x-pseudogate-launch": token, "x-pseudogate-tab": TAB})
    if response.status_code == 204:
        client.headers["x-pseudogate-tab"] = TAB
    return response


def test_status_needs_the_cookie_and_exact_origin_tab_proof(session):
    page, client = session
    token = page.launch_token
    assert setup.SetupPage(45231, {}).launch_token != token
    guest = TestClient(page, base_url=ORIGIN)
    assert guest.get("/").status_code == 200
    assert guest.get("/status", params={"token": token}).status_code == 401
    assert client.post("/session", headers={"origin": ORIGIN, "x-pseudogate-tab": TAB}).status_code == 401
    assert client.post("/session", headers={"origin": ORIGIN, "x-pseudogate-launch": token}).status_code == 401
    assert exchange(client, "other-launch-token").status_code == 401
    assert exchange(client, "falsch-ü".encode("latin-1")).status_code == 401
    response = exchange(client, token)
    assert response.status_code == 204
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert token not in response.headers["set-cookie"]
    assert client.get("/status").json() == {"tables": ["customers", "orders"]}
    assert exchange(guest, token).status_code == 401
    assert guest.get("/status", headers={"x-pseudogate-tab": TAB}).status_code == 401
    guest.cookies.update(client.cookies)
    assert guest.get("/status").status_code == 401
    assert guest.get("/status", headers={"x-pseudogate-tab": "c1" * 32}).status_code == 401


def test_host_must_be_loopback_at_the_listening_port(session):
    page, client = session
    assert client.get("/", headers={"host": "localhost:45231"}).status_code == 200
    assert client.get("/", headers={"host": "127.0.0.1:45231"}).status_code == 200
    for host in ("shop.example:45231", "127.0.0.1:45232", "localhost", "127.0.0.1.example:45231"):
        assert client.get("/", headers={"host": host}).status_code == 403
    duplicate = [("host", "localhost:45231"), ("host", "shop.example:45231")]
    assert client.get("/", headers=duplicate).status_code == 403
    assert client.post("/session", headers={"host": "shop.example:45231", "origin": ORIGIN,
                                            "x-pseudogate-launch": page.launch_token}).status_code == 403


def test_writes_require_the_exact_origin_and_no_settings_can_be_written(session):
    page, client = session
    token = page.launch_token
    assert client.post("/session", headers={"x-pseudogate-launch": token}).status_code == 403
    for origin in ("null", "https://shop.example", "http://localhost:45231", "http://127.0.0.1:45232"):
        assert exchange(client, token, origin=origin).status_code == 403
    duplicate = [("origin", ORIGIN), ("origin", "https://shop.example"), ("x-pseudogate-launch", token),
                 ("x-pseudogate-tab", TAB)]
    assert client.post("/session", headers=duplicate).status_code == 403
    assert exchange(client, token).status_code == 204
    assert client.post("/status", headers={"origin": "https://shop.example"}).status_code == 403
    assert client.post("/status", headers={"origin": ORIGIN}).status_code == 405


def test_setup_does_not_grant_cross_origin_access(session):
    page, client = session
    assert exchange(client, page.launch_token).status_code == 204
    origin = {"origin": "https://shop.example"}
    preflight = client.options("/session", headers={**origin, "access-control-request-method": "POST"})
    assert preflight.status_code == 403
    for response in (client.get("/status", headers=origin), client.get("/", headers=origin), preflight):
        assert not any(name.startswith("access-control-") for name in response.headers)


def test_setup_content_policy_blocks_framing_inline_code_and_remote_sources(session):
    page, client = session
    assert exchange(client, page.launch_token).status_code == 204
    for path in ("/", "/setup.css", "/setup.js", "/status"):
        response = client.get(path)
        assert response.status_code == 200
        policy = {directive.strip() for directive in response.headers["content-security-policy"].split(";")}
        assert policy == {
            "default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'",
            "object-src 'none'", "base-uri 'none'", "form-action 'none'", "frame-ancestors 'none'",
        }
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"


def test_fifteen_minutes_without_a_session_request_is_idle(monkeypatch):
    now = 1000
    monkeypatch.setattr(setup, "time", SimpleNamespace(monotonic=lambda: now))
    page = setup.SetupPage(45231, {"tables": ["customers"]})
    client = TestClient(page, base_url=ORIGIN)
    assert exchange(client, page.launch_token).status_code == 204
    now = 1899
    assert client.get("/status").status_code == 200
    now = 2798
    assert not page.idle()
    assert TestClient(page, base_url=ORIGIN).get("/").status_code == 200
    now = 2799
    assert page.idle()
    assert client.get("/status").status_code == 410


def test_report_shows_demo_schema_and_only_secret_presence(tmp_path, monkeypatch):
    store = MemoryKeyring()
    monkeypatch.setitem(keystore.SYSTEM_STORES, "memory_keyring.MemoryKeyring", "the test store")
    monkeypatch.setattr(keyring.core, "_keyring_backend", store)
    keystore.save("shop", "token-key", SAVED_KEY)
    keystore.save("shop", "database-password", SAVED_PASSWORD)
    project, home, database_folder = (tmp_path / name for name in ("project", "home", "database"))
    for folder in (project, home, database_folder):
        folder.mkdir()
    database = build_demo_duckdb(database_folder / "shop.duckdb")
    with duckdb.connect(str(database)) as db:
        db.execute("ALTER TABLE customers ADD COLUMN api_key VARCHAR DEFAULT 'shop-demo-integration-key'")
        db.execute('CREATE TABLE "warehouse <west>" (inventory_count INTEGER)')
    config = project / "pseudogate.yaml"
    config.write_text(DEMO_CONFIG.read_text().replace("dbt_manifest: manifest.json\n", "detect: names\n"))
    args = parse_setup_args(["--duckdb", str(database), "--config", str(config), "--connection", "shop"])
    report = run_check(args, {}, project, home)
    page = setup.SetupPage(45231, setup.status_payload(report, lambda text: text))
    client = TestClient(page, base_url=ORIGIN)
    assert exchange(client, page.launch_token).status_code == 204
    response = client.get("/status")
    status = response.json()
    assert status["ready"] is True
    assert "shop.duckdb" in status["database"]
    assert sorted(status["tables"]) == [
        "main.customers", "main.newsletter_signups", "main.orders", "main.support_notes", "main.warehouse <west>",
    ]
    assert status["counts"] == {"token": 5, "hidden": 1, "raw": 14, "text": 0, "mixed": 0, "stand_in": 0, "reduced": 0}
    assert status["secrets"] == {"Token key": "Set", "Database password": "Not applicable",
                                 "Saved token-key": "Set", "Saved database-password": "Set"}
    for withheld in (SAVED_KEY, SAVED_PASSWORD, "ana.farah@example.com", "shop-demo-integration-key"):
        assert withheld not in response.text


def test_closed_table_counts_and_retry_step_come_from_the_scan(tmp_path, monkeypatch):
    demo = build_demo_duckdb(tmp_path / "shop.duckdb")
    sample = ValueScan._check_text

    def check_table(self, table, columns, newest=False):
        if table.name == "support_notes":
            raise ValueError("unclassified failure during note sampling")
        return sample(self, table, columns, newest)

    monkeypatch.setattr(ValueScan, "_check_text", check_table)
    args = parse_setup_args(["--duckdb", str(demo), "--config", str(DEMO_CONFIG)])
    report = run_check(args, {}, tmp_path, tmp_path)
    status = setup.status_payload(report, str)
    assert status["tables"] == ["main.customers", "main.newsletter_signups", "main.orders"]
    assert status["counts"] == {"token": 5, "hidden": 0, "raw": 10, "text": 0, "mixed": 0, "stand_in": 0, "reduced": 0}
    warning, = (row for row in status["findings"] if row["item"] == "tables")
    assert "server closes it" in warning["text"] and warning["fix"].endswith("rerun with --rescan.")


def test_status_is_not_ready_if_the_scan_closes_its_only_table(tmp_path, monkeypatch):
    demo = tmp_path / "support.duckdb"
    with duckdb.connect(str(demo)) as db:
        db.execute("CREATE TABLE support_notes (id INTEGER, note VARCHAR)")

    def fail_scan(self, table, columns, newest=False):
        raise ValueError("unclassified failure during note sampling")

    monkeypatch.setattr(ValueScan, "_check_text", fail_scan)
    report = run_check(parse_setup_args(["--duckdb", str(demo)]), {}, tmp_path / "agent", tmp_path)
    assert report.ready
    status = setup.status_payload(report, str)
    assert status["tables"] == [] and status["ready"] is False


def test_global_free_text_cleaning_is_counted_without_changing_check_lines(tmp_path, monkeypatch):
    demo = build_demo_duckdb(tmp_path / "shop.duckdb")
    config = tmp_path / "pseudogate.yaml"
    config.write_text(DEMO_CONFIG.read_text().replace("dbt_manifest: manifest.json\n", "detect: names\n"))
    with duckdb.connect(str(demo)) as db:
        db.execute("CREATE TABLE shipping_summary (quantity_buckets INTEGER[], tags VARCHAR[], "
                   "fulfillment ENUM('packed', 'shipped'), details STRUCT(order_id INTEGER, note VARCHAR))")
    monkeypatch.setattr("pseudogate.cli.Detector", PatternDetector)
    args = parse_setup_args(["--duckdb", str(demo), "--config", str(config), "--clean-free-text"])
    report = run_check(args, {}, tmp_path, tmp_path)
    status = setup.status_payload(report, str)
    assert status["counts"] == {"token": 5, "hidden": 0, "raw": 10, "text": 6, "mixed": 1, "stand_in": 0, "reduced": 0}
    assert "main.customers.city comes back as stored" in report.text()


def test_clinic_warnings_offer_a_step_specific_to_each_privacy_risk(tmp_path, monkeypatch):
    monkeypatch.setattr(phitext, "available", lambda: False)
    demo_folder = tmp_path / "demo"
    demo_folder.mkdir()
    report = run_check(parse_setup_args(["--demo", "clinic"]), {}, tmp_path, tmp_path, demo_folder=demo_folder)
    status = setup.status_payload(report, str)
    assert status["counts"] == {"token": 0, "hidden": 11, "raw": 6, "text": 0, "mixed": 0, "stand_in": 35, "reduced": 10}
    fixes = {row["fix"] for row in status["findings"] if row["item"] == "phi" and row["fix"]}
    assert fixes == {
        "If this measure should not identify an individual, serve a rounded or aggregated version instead.",
        "Keep small groups out of the schema the agent can read, or serve an aggregated view instead.",
        "Remove the column from public: if it should not identify an individual.",
    }


def test_phi_model_error_has_browser_guidance_without_upstream_detail(tmp_path, monkeypatch):
    detail = "model fetch refused a made-up authentication value"
    monkeypatch.setattr(phitext, "available", lambda: True)

    def model_error():
        raise RuntimeError(detail)

    monkeypatch.setattr(phitext, "load_finder", model_error)
    report = run_check(parse_setup_args(["--demo", "clinic"]), {}, tmp_path, tmp_path, demo_folder=tmp_path)
    assert detail in report.text()
    status = setup.status_payload(report, str)
    error, = (row for row in status["findings"] if row["item"] == "extras" and row["level"] == "problem")
    assert error["text"] == "The PHI text finder could not load."
    assert "model cache is readable" in error["fix"] and detail not in json.dumps(status)


def test_postgres_password_is_present_even_when_the_driver_is_missing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    dsn = f"postgresql://reader:{SAVED_PASSWORD}@shop.example/shop"
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\n")
    args = parse_setup_args(["--postgres", dsn, "--config", str(config)])
    report = run_check(args, {}, tmp_path, tmp_path)
    status = setup.status_payload(report, lambda text: redact_diagnostic(text, args.source, {}))
    assert status["secrets"]["Database password"] == "Set"
    assert status["ready"] is False and SAVED_PASSWORD not in json.dumps(status)


def test_report_shows_problem_and_fix_if_no_database_is_configured(tmp_path):
    config = tmp_path / "pseudogate.yaml"
    config.write_text("detect: names\n")
    report = run_check(parse_setup_args(["--config", str(config)]), {}, tmp_path, tmp_path)
    page = setup.SetupPage(45231, setup.status_payload(report, lambda text: text))
    client = TestClient(page, base_url=ORIGIN)
    assert exchange(client, page.launch_token).status_code == 204
    status = client.get("/status").json()
    assert status["ready"] is False and status["database"] is None and status["counts"] is None
    assert status["secrets"]["Token key"] == "Not set"
    assert [(row["level"], row["item"]) for row in status["findings"]] == [("problem", "source"), ("warn", "key")]
    assert "no database is set; set PSEUDOGATE_SOURCE" in status["findings"][0]["text"]
    assert "set it in this server's settings" in status["findings"][1]["text"]


# Shorten idle time, count browser dispatches and observe the actual socket.bind call.
CHILD = """
import json, os, socket, sys
from pathlib import Path
from pseudogate import setup
from pseudogate.cli import main

def audit(event, args):
    if event == 'socket.bind' and args[0].family == socket.AF_INET:
        if args[1] != ('127.0.0.1', 0):
            raise RuntimeError('setup did not request an OS-assigned IPv4 loopback socket')
        print(json.dumps(args[1]), file=sys.stderr, flush=True)

start_browser = setup._start_browser

def observed_start(address):
    child = start_browser(address)
    if child is not None:
        Path('opener-helper').write_text(str(child.pid))
    return child

sys.addaudithook(audit)
setup._start_browser = observed_start
if 'SETUP_TEST_IDLE' in os.environ:
    setup.IDLE_SECONDS = float(os.environ['SETUP_TEST_IDLE'])
main(sys.argv[1:])
"""


@contextmanager
def command(folder, *args, terminal=False, idle=None, browser_opener=None):
    master, slave = pty.openpty() if terminal else (None, None)
    config = folder / "pseudogate.yaml"
    config.write_text("detect: names\n")
    opener = folder / "probe-browser"
    opener.write_text(browser_opener or ('printf "%s" "$1" > opened-address\n'
                      'printf "%s" "$1"\n'
                      'if [ "${PSEUDOGATE_TOKEN_KEY+x}" ]; then touch key-in-browser-environment; fi\n'
                      'if [ -p opener-ready ]; then\n'
                      '  printf "ready" > opener-ready; read -r _ < opener-release; printf "exited" > opener-ready\n'
                      'fi\nexit 0\n'))
    env = environment(HOME=str(folder), PSEUDOGATE_TOKEN_KEY=SAVED_KEY, SETUP_TEST_IDLE=idle,
                      BROWSER=f"/bin/sh {shlex.quote(str(opener))} %s")
    proc = subprocess.Popen([sys.executable, "-c", CHILD, "setup", "--config", str(config), *args], cwd=folder, env=env,
                            stdin=subprocess.DEVNULL, stdout=slave if terminal else subprocess.PIPE, stderr=subprocess.PIPE)
    if slave is not None:
        os.close(slave)
    try:
        yield proc, master
    finally:
        if master is not None:
            os.close(master)
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)


def read_line(fd, timeout=10) -> str:
    assert select.select([fd], [], [], timeout)[0], "setup did not announce the expected event"
    return os.read(fd, 4096).decode().strip()


def response_at(url):
    with socket.create_connection((url.hostname, url.port), timeout=2) as listener:
        listener.sendall(f"GET / HTTP/1.1\r\nHost: {url.netloc}\r\nConnection: close\r\n\r\n".encode())
        response = http.client.HTTPResponse(listener)
        response.begin()
        return response.status, response.read()


def test_terminal_link_on_os_selected_ipv4_loopback_port_and_ctrl_c(tmp_path):
    with command(tmp_path, "--no-browser", terminal=True) as (proc, terminal):
        address = read_line(terminal)
        url = urlsplit(address)
        assert url.hostname == "127.0.0.1" and url.port > 0 and len(url.fragment) >= 32
        assert SAVED_KEY not in address and not url.query
        code, body = response_at(url)
        assert code == 200 and b"<title>pseudogate setup</title>" in body
        proc.send_signal(signal.SIGINT)
        _, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0
        assert json.loads(stderr) == ["127.0.0.1", 0]
        assert not (tmp_path / "opener-helper").exists()
        with pytest.raises(ConnectionRefusedError):
            response_at(url)


def browser_opener(folder, settings):
    options = folder / "browser-options.json"
    options.write_text(json.dumps(settings))
    script = Path(__file__).with_name("setup_browser.mjs")
    input_json = "import json,sys; print(json.dumps(dict(json.load(open(sys.argv[1])),address=sys.stdin.read())))"
    return (f'printf "%s" "$1" | {shlex.quote(sys.executable)} -I -c {shlex.quote(input_json)} {shlex.quote(str(options))}'
            f' | node {shlex.quote(str(script))} > browser-proof.txt 2>&1\n'
            'printf "%s" "$?" > browser-outcome\nexit 0\n')


def test_setup_reaps_the_browser_helper_without_stopping_its_opener(tmp_path):
    for pipe in ("opener-ready", "opener-release"):
        os.mkfifo(tmp_path / pipe)
    ready = os.open(tmp_path / "opener-ready", os.O_RDWR)
    release = os.open(tmp_path / "opener-release", os.O_RDWR)
    try:
        with command(tmp_path, terminal=True) as (proc, terminal):
            read_line(terminal)
            assert read_line(ready) == "ready"
            helper = int((tmp_path / "opener-helper").read_text())
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=10)
            assert proc.returncode == 0
            with pytest.raises(ProcessLookupError):
                os.kill(helper, 0)
    finally:
        try:
            if (tmp_path / "opened-address").exists():
                os.write(release, b"leave browser running\n")
                assert read_line(ready) == "exited"
        finally:
            os.close(release)
            os.close(ready)


@pytest.mark.skipif(not os.environ.get("PSEUDOGATE_TEST_SETUP_BROWSER"), reason="a Chromium executable is required")
def test_browser_replaces_launch_address_and_reloads_the_original_tab(tmp_path):
    database = build_demo_duckdb(tmp_path / "shop.duckdb")
    with duckdb.connect(str(database)) as db:
        db.execute('CREATE TABLE "warehouse <b>west</b>" (inventory_count INTEGER)')
        db.execute(f'CREATE TABLE "checkout_{SAVED_KEY}" (inventory_count INTEGER)')
    os.mkfifo(tmp_path / "browser-outcome")
    outcome = os.open(tmp_path / "browser-outcome", os.O_RDWR)
    try:
        opener = browser_opener(tmp_path, {"browser": os.environ["PSEUDOGATE_TEST_SETUP_BROWSER"], "scratch": str(tmp_path),
                                           "expect": ["main.warehouse <b>west</b>", "main.checkout_[hidden]",
                                                      "Keep the database and its credentials outside the agent’s reach"],
                                           "withhold": [SAVED_KEY, "ana.farah@example.com"]})
        with command(tmp_path, "--duckdb", str(database), terminal=True, browser_opener=opener) as (proc, terminal):
            read_line(terminal)
            result = read_line(outcome, timeout=60)
            assert result == "0", (tmp_path / "browser-proof.txt").read_text()
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=10)
    finally:
        os.close(outcome)


def test_redirected_invocation_dispatches_browser_without_printing_and_stops_when_idle(tmp_path):
    with command(tmp_path, idle="1") as (proc, _):
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0
        address = (tmp_path / "opened-address").read_text()
        url = urlsplit(address)
        assert url.hostname == "127.0.0.1" and url.port > 0 and len(url.fragment) >= 32
        if stdout or address.encode() in stderr or SAVED_KEY.encode() in stderr:
            pytest.fail("setup wrote to redirected stdout or disclosed protected material")
        assert not (tmp_path / "key-in-browser-environment").exists()
        with pytest.raises(ConnectionRefusedError):
            response_at(url)

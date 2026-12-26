"""Intent: the approved setup lineage view agrees with flow and never treats unknown paths as safe."""

import copy
import http.client
import json
import os
import signal
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient

from test_setup import browser_opener, command, read_line

from pseudogate import setup
from pseudogate.cli import parse_flow_args, run_flow

SHOP = Path(__file__).parent / "fixtures" / "flow" / "manifest.json"
SOURCE = "source.shop_demo.shop.customers"
CONTACTS = "model.shop_demo.ai_customer_contacts"
SPEND = "model.shop_demo.ai_customer_spend"
STAGING = "model.shop_demo.stg_customers"
ORIGIN = "http://127.0.0.1:45231"
TAB = "2b" * 32


def shop():
    return json.loads(SHOP.read_text())


def test_shop_page_findings_match_the_flow_cli():
    report, code = run_flow(parse_flow_args(["--manifest", str(SHOP)]))
    data = setup.lineage_payload(shop(), [], str)
    findings = [(f["table"], f["column"], f["file"], f["line"]) for f in data["findings"]]
    assert findings == [("ai_customer_contacts", "sample_email", "models/ai/ai_customer_contacts.sql", 5),
                        ("customer_directory", "display_name", "models/customer_directory.sql", 2)]
    assert code == 1
    assert [line.split(":", 1)[0][5:] for line in report.splitlines() if line.startswith("FAIL ")] == [
        "ai_customer_contacts.sample_email", "customer_directory.display_name"]
    for _, _, file, line in findings:
        assert f"{file}:{line}" in report
    spend = next(node for node in data["nodes"] if node["id"] == SPEND)
    assert any(c["column"] == "customer_key" and c["masked"] and not c["leak"] for c in spend["personal_columns"])


def test_counted_and_unfollowed_paths_are_distinct_from_absent_data():
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select count(c.email) as emails, min(c.email) as sample_email '
        'from "shop"."main"."stg_customers" as c'
    )
    data = setup.lineage_payload(manifest, [], str)
    assert data["counted_columns"][CONTACTS] == [{
        "column": "emails", "from": {"node": SOURCE, "column": "email", "kind": "EMAIL"},
        "path": [SOURCE, STAGING, CONTACTS],
    }]
    assert any(f["table"] == "ai_customer_contacts" and f["column"] == "sample_email" for f in data["findings"])
    manifest["nodes"][CONTACTS]["compiled_code"] = None
    unknown = setup.lineage_payload(manifest, [], str)
    assert unknown["counted_columns"][CONTACTS] == []
    assert any(item["node"] == CONTACTS for item in unknown["not_followed"])
    manifest = shop()
    manifest["nodes"][STAGING]["compiled_code"] = None
    unknown = setup.lineage_payload(manifest, [], str)
    assert any(item["node"] == STAGING for item in unknown["not_followed"])
    assert any(item["node"] == CONTACTS for item in unknown["incomplete"])
    manifest = shop()
    manifest["sources"][SOURCE]["columns"] = {}
    unknown = setup.lineage_payload(manifest, [], str)
    assert any(item["node"] == SOURCE for item in unknown["incomplete"])
    assert any(item["node"] == CONTACTS for item in unknown["incomplete"])


def test_count_does_not_make_a_mixed_raw_output_safe():
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select coalesce(min(c.email), cast(count(c.email) as varchar)) as sample_email '
        'from "shop"."main"."stg_customers" as c'
    )
    data = setup.lineage_payload(manifest, [], str)
    assert any(f["table"] == "ai_customer_contacts" and f["column"] == "sample_email" for f in data["findings"])
    assert not any(c["column"] == "sample_email" for c in data["counted_columns"][CONTACTS])


def test_lineage_upload_requires_the_tab_and_exact_origin_and_returns_only_metadata():
    page = setup.SetupPage(45231, {}, safe=str)
    client = TestClient(page, base_url=ORIGIN)
    guest = TestClient(page, base_url=ORIGIN)
    body = SHOP.read_bytes()
    assert guest.get("/lineage").status_code == 401
    assert guest.post("/lineage", content=body, headers={"origin": ORIGIN, "x-pseudogate-tab": TAB}).status_code == 401
    response = client.post("/session", headers={"origin": ORIGIN, "x-pseudogate-launch": page.launch_token,
                                                "x-pseudogate-tab": TAB})
    assert response.status_code == 204
    client.headers["x-pseudogate-tab"] = TAB
    assert client.post("/lineage", content=body, headers={"origin": "https://shop.example"}).status_code == 403
    guest.cookies.update(client.cookies)
    assert guest.post("/lineage", content=body, headers={"origin": ORIGIN}).status_code == 401
    result = client.post("/lineage", content=body, headers={"origin": ORIGIN})
    assert result.status_code == 200
    assert len(result.json()["findings"]) == 2
    assert "compiled_code" not in result.text
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = "select 'made-up-private-value' as sample_email"
    manifest["nodes"][CONTACTS]["raw_code"] = manifest["nodes"][CONTACTS]["compiled_code"]
    result = client.post("/lineage", content=json.dumps(manifest), headers={"origin": ORIGIN})
    assert result.status_code == 200
    assert "made-up-private-value" not in result.text
    assert client.post("/lineage", content=b" " * (setup.MAX_MANIFEST_BYTES + 1),
                       headers={"origin": ORIGIN}).status_code == 413
    assert client.post("/lineage", content=b"not a manifest", headers={"origin": ORIGIN}).status_code == 400
    assert "not a manifest" not in client.post("/lineage", content=b"not a manifest", headers={"origin": ORIGIN}).text


def test_configured_manifest_reaches_the_authorized_setup_session(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(SHOP.read_bytes())
    config = tmp_path / "lineage.yaml"
    config.write_text("dbt_manifest: manifest.json\ndetect: names\n")
    with command(tmp_path, "--no-browser", "--config", str(config), terminal=True) as (proc, terminal):
        address = urlsplit(read_line(terminal))
        client = http.client.HTTPConnection(address.hostname, address.port, timeout=10)
        origin = f"http://{address.netloc}"
        client.request("POST", "/session", headers={"Origin": origin, "X-Pseudogate-Launch": address.fragment,
                                                    "X-Pseudogate-Tab": TAB})
        response = client.getresponse()
        assert response.status == 204
        cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        response.read()
        client.request("GET", "/lineage", headers={"Cookie": cookie, "X-Pseudogate-Tab": TAB})
        response = client.getresponse()
        assert response.status == 200
        findings = json.loads(response.read())["findings"]
        assert [(row["table"], row["column"]) for row in findings] == [
            ("ai_customer_contacts", "sample_email"), ("customer_directory", "display_name")]
        client.close()
        proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=10)


@pytest.mark.skipif(not os.environ.get("PSEUDOGATE_TEST_SETUP_BROWSER"), reason="a Chromium executable is required")
def test_browser_without_manifest_explains_how_to_make_one(tmp_path):
    os.mkfifo(tmp_path / "browser-outcome")
    outcome = os.open(tmp_path / "browser-outcome", os.O_RDWR)
    try:
        opener = browser_opener(tmp_path, {"browser": os.environ["PSEUDOGATE_TEST_SETUP_BROWSER"],
                                          "scratch": str(tmp_path), "expect": ["Run dbt compile, then choose its manifest.json."]})
        with command(tmp_path, terminal=True, browser_opener=opener) as (proc, terminal):
            read_line(terminal)
            result = read_line(outcome, timeout=60)
            assert result == "0", (tmp_path / "browser-proof.txt").read_text()
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=10)
    finally:
        os.close(outcome)


@pytest.mark.skipif(not os.environ.get("PSEUDOGATE_TEST_SETUP_BROWSER"), reason="a Chromium executable is required")
def test_browser_folds_a_200_node_shop_and_shows_proven_paths(tmp_path):
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select count(c.email) as emails, min(c.email) as sample_email '
        'from "shop"."main"."stg_customers" as c'
    )
    original = manifest["nodes"]["model.shop_demo.stg_orders"]
    for index in range(192):
        model = copy.deepcopy(original)
        name = f"warehouse_model_{index:03}"
        model.update(unique_id=f"model.shop_demo.{name}", name=name, alias=name,
                     compiled_code="select 1 as order_count", raw_code="select 1 as order_count",
                     depends_on={"nodes": [], "macros": []}, columns={}, tags=[],
                     language="python" if index == 0 else "sql")
        model["config"]["tags"] = []
        manifest["nodes"][model["unique_id"]] = model
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    selected = shop()
    selected["nodes"][CONTACTS]["compiled_code"] = None
    selected_path = tmp_path / "selected.json"
    selected_path.write_text(json.dumps(selected))
    os.mkfifo(tmp_path / "browser-outcome")
    outcome = os.open(tmp_path / "browser-outcome", os.O_RDWR)
    try:
        opener = browser_opener(tmp_path, {"browser": os.environ["PSEUDOGATE_TEST_SETUP_BROWSER"],
                                          "scratch": str(tmp_path), "expect": [], "lineage": str(selected_path)})
        with command(tmp_path, "--dbt-manifest", str(manifest_path), terminal=True, browser_opener=opener) as (proc, terminal):
            read_line(terminal)
            result = read_line(outcome, timeout=60)
            assert result == "0", (tmp_path / "browser-proof.txt").read_text()
            proc.send_signal(signal.SIGINT)
            proc.communicate(timeout=10)
    finally:
        os.close(outcome)

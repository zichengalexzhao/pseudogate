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

from pseudogate import flow, setup
from pseudogate.cli import parse_flow_args, run_flow
from pseudogate.labels import dbt_docs

SHOP = Path(__file__).parent / "fixtures" / "flow" / "manifest.json"
SOURCE = "source.shop_demo.shop.customers"
CONTACTS = "model.shop_demo.ai_customer_contacts"
STAGING = "model.shop_demo.stg_customers"
ORIGIN = "http://127.0.0.1:45231"
TAB = "2b" * 32


def shop():
    return json.loads(SHOP.read_text())


def node_id(data, name):
    return next(node["id"] for node in data["nodes"] if node["name"] == name)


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
    spend = next(node for node in data["nodes"] if node["name"] == "ai_customer_spend")
    assert any(c["column"] == "customer_key" and c["masked"] and not c["leak"] for c in spend["personal_columns"])


def test_counted_and_unfollowed_paths_are_distinct_from_absent_data():
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select count(c.email) as emails, min(c.email) as sample_email '
        'from "shop"."main"."stg_customers" as c'
    )
    data = setup.lineage_payload(manifest, [], str)
    source = node_id(data, "customers")
    staging = node_id(data, "stg_customers")
    contacts = node_id(data, "ai_customer_contacts")
    counted, = data["counted_columns"][contacts]
    assert counted["column"] == "emails"
    assert counted["from"]["node"] == source and counted["from"]["column"] == "email"
    assert counted["path"] == [source, staging, contacts]
    assert sorted(counted["edges"]) == sorted([[source, staging], [staging, contacts]])
    assert any(f["table"] == "ai_customer_contacts" and f["column"] == "sample_email" for f in data["findings"])
    manifest["nodes"][CONTACTS]["compiled_code"] = None
    unknown = setup.lineage_payload(manifest, [], str)
    assert unknown["counted_columns"][node_id(unknown, "ai_customer_contacts")] == []
    assert any(item["node"] == node_id(unknown, "ai_customer_contacts") for item in unknown["not_followed"])
    manifest = shop()
    manifest["nodes"][STAGING]["compiled_code"] = None
    unknown = setup.lineage_payload(manifest, [], str)
    assert any(item["node"] == node_id(unknown, "stg_customers") for item in unknown["not_followed"])
    assert any(item["node"] == node_id(unknown, "ai_customer_contacts") for item in unknown["incomplete"])
    manifest = shop()
    manifest["sources"][SOURCE]["columns"] = {}
    unknown = setup.lineage_payload(manifest, [], str)
    assert any(item["node"] == node_id(unknown, "customers") for item in unknown["incomplete"])
    assert any(item["node"] == node_id(unknown, "ai_customer_contacts") for item in unknown["incomplete"])


def test_count_does_not_make_a_mixed_raw_output_safe():
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select coalesce(min(c.email), cast(count(c.email) as varchar)) as sample_email '
        'from "shop"."main"."stg_customers" as c'
    )
    data = setup.lineage_payload(manifest, [], str)
    assert any(f["table"] == "ai_customer_contacts" and f["column"] == "sample_email" for f in data["findings"])
    contacts = node_id(data, "ai_customer_contacts")
    assert any(c["column"] == "sample_email" for c in data["counted_columns"][contacts])
    assert any(c["column"] == "sample_email" and c["leak"] for c in next(n for n in data["nodes"] if n["id"] == contacts)["personal_columns"])


def test_terminal_flow_does_not_collect_setup_count_or_edge_provenance():
    manifest = shop()
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select count(c.email) as emails from "shop"."main"."stg_customers" c'
    )
    labels = dbt_docs(manifest).labels
    terminal = flow.follow(manifest, labels)
    browser = flow.follow(manifest, labels, _trace=True)
    assert terminal.counted is None
    assert all(not origin.edges for columns in terminal.carried.values() for _, origin in columns)
    assert browser.counted[CONTACTS]
    assert any(origin.edges for columns in browser.carried.values() for _, origin in columns)


def test_case_condition_does_not_add_a_personal_value_route():
    manifest = shop()
    alternate = copy.deepcopy(manifest["nodes"][STAGING])
    alt_id = "model.shop_demo.stg_customers_alt"
    alternate.update(unique_id=alt_id, name="stg_customers_alt", alias="stg_customers_alt")
    manifest["nodes"][alt_id] = alternate
    contacts = manifest["nodes"][CONTACTS]
    contacts["depends_on"]["nodes"].append(alt_id)
    contacts["compiled_code"] = (
        'select case when b.email is not null then a.email end as sample_email '
        'from "shop"."main"."stg_customers" a join "shop"."main"."stg_customers_alt" b on a.id = b.id'
    )
    data = setup.lineage_payload(manifest, [], str)
    node = next(n for n in data["nodes"] if n["name"] == "ai_customer_contacts")
    column = next(c for c in node["personal_columns"] if c["column"] == "sample_email" and c["from"]["column"] == "email")
    assert [node_id(data, "stg_customers"), node["id"]] in column["edges"]
    assert [node_id(data, "stg_customers_alt"), node["id"]] not in column["edges"]


@pytest.mark.parametrize("operator", ["except", "intersect"])
def test_set_operations_trace_only_value_operands_without_changing_flow_findings(operator):
    manifest = shop()
    alternate = copy.deepcopy(manifest["nodes"][STAGING])
    alt_id = "model.shop_demo.stg_customers_alt"
    alternate.update(unique_id=alt_id, name="stg_customers_alt", alias="stg_customers_alt")
    manifest["nodes"][alt_id] = alternate
    contacts = manifest["nodes"][CONTACTS]
    contacts["depends_on"]["nodes"].append(alt_id)
    contacts["compiled_code"] = (
        'select a.email as sample_email from "shop"."main"."stg_customers" a '
        f'{operator} select b.email from "shop"."main"."stg_customers_alt" b'
    )
    data = setup.lineage_payload(manifest, [], str)
    node = next(n for n in data["nodes"] if n["name"] == "ai_customer_contacts")
    column = next(c for c in node["personal_columns"] if c["column"] == "sample_email")
    assert [node_id(data, "stg_customers"), node["id"]] in column["edges"]
    assert [node_id(data, "stg_customers_alt"), node["id"]] not in column["edges"]
    assert column["proven"]
    contacts["compiled_code"] = contacts["compiled_code"].replace("a.email as sample_email", "a.city as sample_email")
    data = setup.lineage_payload(manifest, [], str)
    node = next(n for n in data["nodes"] if n["name"] == "ai_customer_contacts")
    column = next(c for c in node["personal_columns"] if c["column"] == "sample_email")
    assert not column["proven"] and not column["path"] and not column["edges"]
    assert any(f["node"] == node["id"] and f["column"] == "sample_email" for f in data["findings"])


@pytest.mark.parametrize("operator", ["except", "intersect"])
@pytest.mark.parametrize("left", ["sha256(a.email)", "a.city"])
def test_masked_value_route_survives_an_untraced_flow_warning(operator, left):
    manifest = shop()
    alternate = copy.deepcopy(manifest["nodes"][STAGING])
    alt_id = "model.shop_demo.stg_customers_alt"
    alternate.update(unique_id=alt_id, name="stg_customers_alt", alias="stg_customers_alt")
    manifest["nodes"][alt_id] = alternate
    contacts = manifest["nodes"][CONTACTS]
    contacts["depends_on"]["nodes"].append(alt_id)
    contacts["compiled_code"] = (
        f'select {left} as sample_email from "shop"."main"."stg_customers" a '
        f'{operator} select b.email from "shop"."main"."stg_customers_alt" b'
    )
    directory = manifest["nodes"]["model.shop_demo.customer_directory"]
    directory["depends_on"]["nodes"].append(CONTACTS)
    directory["compiled_code"] = (
        'select sample_email as display_name from "shop"."main"."ai_customer_contacts" '
        'union all select sha256(email) from "shop"."main"."stg_customers"'
    )
    data = setup.lineage_payload(manifest, [], str)
    ids = {node["name"]: node["id"] for node in data["nodes"]}
    for name, output in [("ai_customer_contacts", "sample_email"), ("customer_directory", "display_name")]:
        node = next(node for node in data["nodes"] if node["name"] == name)
        column = next(column for column in node["personal_columns"] if column["column"] == output)
        assert column["leak"]
        assert any(f["node"] == node["id"] and f["column"] == output for f in data["findings"])
        if name == "ai_customer_contacts" and left == "a.city":
            assert not column["proven"] and not column["edges"]
        else:
            assert column["proven"] and column["masked"]
            assert column["path"][0] == ids["customers"] and column["path"][-1] == node["id"]
            assert [ids["stg_customers_alt"], ids["ai_customer_contacts"]] not in column["edges"]
    cli = flow.check(manifest, dbt_docs(manifest).labels)
    assert {(f.table, f.column) for f in cli.findings} == {(f["table"], f["column"]) for f in data["findings"]}


def test_postgres_unicode_column_identities_use_ascii_equivalence():
    manifest = shop()
    manifest["metadata"]["adapter_type"] = "postgres"
    columns = manifest["sources"][SOURCE]["columns"]
    for name in ("Émail", "émail"):
        columns[name] = {"name": name, "meta": {"pii": "EMAIL"}}
    manifest["nodes"][STAGING]["compiled_code"] = 'select "Émail", "émail" from "shop"."main"."customers"'
    manifest["nodes"][CONTACTS]["compiled_code"] = (
        'select min(c."Émail") as "Émail", sha256(min(c."émail")) as "émail" '
        'from "shop"."main"."stg_customers" c'
    )
    data = setup.lineage_payload(manifest, [], str)
    node = next(n for n in data["nodes"] if n["name"] == "ai_customer_contacts")
    entries = {c["column"]: c for c in node["personal_columns"]}
    assert set(entries) == {"Émail", "émail"}
    assert entries["Émail"]["from"]["key"] != entries["émail"]["from"]["key"]
    assert entries["Émail"]["output_key"] != entries["émail"]["output_key"]
    assert entries["Émail"]["leak"] and entries["émail"]["masked"] and not entries["émail"]["leak"]


def test_duplicate_model_names_do_not_share_a_finding():
    manifest = shop()
    alternate = copy.deepcopy(manifest["nodes"][CONTACTS])
    alternate.update(unique_id="model.shop_demo.other_contacts", schema="archive",
                     original_file_path="models/ai/archive_contacts.sql",
                     compiled_code='select count(c.email) as sample_email from "shop"."main"."stg_customers" c')
    manifest["nodes"][alternate["unique_id"]] = alternate
    data = setup.lineage_payload(manifest, [], str)
    contacts = [n for n in data["nodes"] if n["name"].endswith(".ai_customer_contacts")]
    assert len(contacts) == 2 and contacts[0]["id"] != contacts[1]["id"]
    leak, = [f for f in data["findings"] if f["column"] == "sample_email"]
    assert leak["file"] == "models/ai/ai_customer_contacts.sql"
    assert leak["node"] == next(n["id"] for n in contacts if n["file"] == leak["file"])
    safe_node = next(n for n in contacts if n["file"] == "models/ai/archive_contacts.sql")
    assert any(c["column"] == "sample_email" for c in data["counted_columns"][safe_node["id"]])
    assert not any(f["node"] == safe_node["id"] for f in data["findings"])


def test_redaction_keeps_schema_and_opaque_joins_distinct():
    data = setup.lineage_payload(shop(), [], lambda text: text.replace("nodes", "[hidden]").replace("shop_demo", "[hidden]").replace("model", "[hidden]"))
    assert "nodes" in data and "not_followed" in data
    ids = [node["id"] for node in data["nodes"]]
    assert len(ids) == len(set(ids)) and all("shop_demo" not in value for value in ids)
    assert all(edge["from"] in ids and edge["to"] in ids for edge in data["edges"])
    assert all(f["node"] in ids for f in data["findings"])
    assert any(node["is_model"] for node in data["nodes"])


def test_payload_ids_do_not_depend_on_redaction_text():
    def safe(text):
        return "[redacted]" if text.startswith("id-") else text

    plain = setup.lineage_payload(shop(), [], str)
    redacted = setup.lineage_payload(shop(), [], safe)
    assert [node["id"] for node in plain["nodes"]] == [node["id"] for node in redacted["nodes"]]
    assert plain["edges"] == redacted["edges"]
    assert redacted["findings"] == plain["findings"]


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


@pytest.mark.parametrize("invalid", [False, True])
def test_bad_label_configuration_keeps_status_and_refuses_both_lineage_routes(tmp_path, invalid):
    config = tmp_path / "bad.yaml"
    if invalid:
        config.write_text("personal:\n  customers.email: not-a-valid-kind\n")
    with command(tmp_path, "--no-browser", "--config", str(config), "--dbt-manifest", str(SHOP.resolve()),
                 terminal=True) as (proc, terminal):
        address = urlsplit(read_line(terminal))
        origin = f"http://{address.netloc}"
        client = http.client.HTTPConnection(address.hostname, address.port, timeout=10)
        client.request("POST", "/session", headers={"Origin": origin, "X-Pseudogate-Launch": address.fragment,
                                                    "X-Pseudogate-Tab": TAB})
        response = client.getresponse()
        assert response.status == 204
        cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        response.read()
        headers = {"Cookie": cookie, "X-Pseudogate-Tab": TAB}
        client.request("GET", "/status", headers=headers)
        response = client.getresponse()
        assert response.status == 200 and "findings" in json.loads(response.read())
        client.request("GET", "/lineage", headers=headers)
        response = client.getresponse()
        assert response.status == 200 and "Could not load lineage labels" in json.loads(response.read())["error"]
        client.request("POST", "/lineage", body=SHOP.read_bytes(), headers={**headers, "Origin": origin})
        response = client.getresponse()
        assert response.status == 400 and "Could not load lineage labels" in json.loads(response.read())["error"]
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
    alternate = copy.deepcopy(manifest["nodes"][STAGING])
    alternate.update(unique_id="model.shop_demo.stg_customers_alt", name="stg_customers_alt", alias="stg_customers_alt")
    manifest["nodes"][alternate["unique_id"]] = alternate
    contacts = manifest["nodes"][CONTACTS]
    contacts["depends_on"]["nodes"].append(alternate["unique_id"])
    contacts["compiled_code"] = (
        'select count(c.email) as emails, case when max(b.email) is not null then min(c.email) end as sample_email, '
        'sha256(min(c.full_name)) as hash_name '
        'from "shop"."main"."stg_customers" c join "shop"."main"."stg_customers_alt" b on c.id = b.id'
    )
    directory = manifest["nodes"]["model.shop_demo.customer_directory"]
    directory["depends_on"]["nodes"].append(CONTACTS)
    directory["compiled_code"] = directory["compiled_code"].replace("city\n", "city, missing as mystery\n")
    crossover = [
        ("cross_merge", [STAGING, alternate["unique_id"]],
         'select a.email as left_value, b.email as right_value from "shop"."main"."stg_customers" a '
         'join "shop"."main"."stg_customers_alt" b on a.id = b.id'),
        ("cross_left", ["model.shop_demo.cross_merge"],
         'select left_value as email from "shop"."main"."cross_merge"'),
        ("cross_right", ["model.shop_demo.cross_merge"],
         'select right_value as email from "shop"."main"."cross_merge"'),
        ("cross_final", ["model.shop_demo.cross_left", "model.shop_demo.cross_right"],
         'select email from "shop"."main"."cross_left" union all select email from "shop"."main"."cross_right"'),
        ("cross_warning", [STAGING, alternate["unique_id"]],
         'select sha256(a.email) as email from "shop"."main"."stg_customers" a '
         'except select b.email from "shop"."main"."stg_customers_alt" b'),
        ("cross_mixed", [STAGING, alternate["unique_id"]],
         'select sha256(a.email) as email, a.email as raw_email, sha256(a.email) as WWWWWWWWWWWWWWWWWWWWWWWW, a.city as untraced_email '
         'from "shop"."main"."stg_customers" a except '
         'select b.email, b.email, sha256(b.email), b.email from "shop"."main"."stg_customers_alt" b'),
        ("cross_mixed_count", [STAGING, alternate["unique_id"]],
         'select coalesce(min(a.email), cast(count(a.email) as varchar)) as mixed_email, count(a.city) as untraced_count '
         'from "shop"."main"."stg_customers" a except '
         'select min(b.email), count(b.email) from "shop"."main"."stg_customers_alt" b'),
    ]
    for name, parents, sql in crossover:
        model = copy.deepcopy(manifest["nodes"][STAGING])
        model.update(unique_id=f"model.shop_demo.{name}", name=name, alias=name,
                     depends_on={"nodes": parents, "macros": []}, columns={}, tags=["ai"] if name in {"cross_final", "cross_warning", "cross_mixed", "cross_mixed_count"} else [],
                     config={**model["config"], "tags": []}, compiled_code=sql, raw_code=sql)
        manifest["nodes"][model["unique_id"]] = model
    original = manifest["nodes"]["model.shop_demo.stg_orders"]
    for index in range(184):
        model = copy.deepcopy(original)
        name = "WWWWWWWWWWWWWWWWWWWWWWWW" if index == 0 else f"warehouse_model_{index:03}"
        previous = f"warehouse_model_{index - 1:03}"
        sql = "select 1 as order_count" if index <= 1 else f'select order_count from "shop"."main"."{previous}"'
        parents = [] if index <= 1 else [f"model.shop_demo.{previous}"]
        model.update(unique_id=f"model.shop_demo.{name}", name=name, alias=name,
                     compiled_code=sql, raw_code=sql,
                     depends_on={"nodes": parents, "macros": []}, columns={}, tags=["ai"] if index else [],
                     language="python" if index == 0 else "sql")
        model["config"]["tags"] = []
        manifest["nodes"][model["unique_id"]] = model
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    selected = shop()
    selected["nodes"][CONTACTS]["compiled_code"] = None
    for model in selected["nodes"].values():
        model["tags"] = ["ai"]
    selected["sources"]["source.shop_demo.shop.orders"]["columns"]["id"]["meta"]["pii"] = "PII"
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

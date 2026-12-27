"""VEIL-487 requires a guarded local shell for the separate editor."""

import io
from pathlib import Path

import pytest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from pseudogate import flow_api, local_page

ORIGIN = "http://127.0.0.1:45231"
TAB = "2b" * 32


@pytest.fixture
def page():
    async def read_graph(request):
        manifest = flow_api.read_manifest(Path(__file__).parent / "fixtures" / "flow" / "manifest.json")
        return JSONResponse(flow_api.graph(flow_api.follow(manifest, flow_api.dbt_docs(manifest).labels)))

    async def submit(request):
        body = await request.json()
        return JSONResponse({"model": body["model"]})

    async def fail(request):
        raise ValueError("made-up-private-value")

    return local_page.LocalPage(45231, assets={"/": (b"local editor", "text/html")}, routes={
        ("GET", "/graph"): read_graph, ("POST", "/proposal"): submit, ("GET", "/failure"): fail,
    })


def test_v1_routes_require_a_single_use_session_and_tab_proof(page):
    local_page.require_compatibility(1, ("guarded_routes", "terminal_launcher", "tab_session", "lineage_renderer"))
    client = TestClient(page, base_url=ORIGIN)
    guest = TestClient(page, base_url=ORIGIN)
    assert client.get("/graph").status_code == 401
    token = page.launch_token
    response = client.post("/session", headers={"origin": ORIGIN, "x-pseudogate-launch": token, "x-pseudogate-tab": TAB})
    assert response.status_code == 204
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert guest.post("/session", headers={"origin": ORIGIN, "x-pseudogate-launch": token, "x-pseudogate-tab": TAB}).status_code == 401
    guest.cookies.update(client.cookies)
    assert guest.get("/graph").status_code == 401
    client.headers["x-pseudogate-tab"] = TAB
    result = client.get("/graph")
    assert len(result.json()["nodes"]) == 8
    assert result.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in result.headers["content-security-policy"]
    assert not any(key.startswith("access-control-") for key in result.headers)
    assert client.post("/proposal", headers={"origin": "https://shop.example"}).status_code == 403
    assert client.post("/proposal", headers={"origin": ORIGIN}, json={"model": "stg_customers"}).json() == {"model": "stg_customers"}
    assert client.get("/graph", headers={"host": "shop.example:45231"}).status_code == 403
    failure = client.get("/failure")
    assert failure.status_code == 500
    assert "made-up-private-value" not in failure.text


def test_v1_launcher_refuses_without_a_terminal(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO())
    with pytest.raises(RuntimeError, match="terminal"):
        local_page.serve_local(version=1, capabilities=("guarded_routes",))


def test_shared_assets_are_bundled_and_unknown_assets_refuse():
    script, media_type = local_page.shared_asset("lineage_renderer.js")
    assert media_type == "text/javascript"
    assert script
    with pytest.raises(ValueError):
        local_page.shared_asset("../setup.py")


@pytest.mark.parametrize("version", [0, 2, True, "1"])
def test_local_page_preflight_refuses_incompatible_versions(version):
    with pytest.raises(local_page.LocalPageCompatibilityError, match="local page API v1"):
        local_page.require_compatibility(version, ("guarded_routes",))


def test_local_page_preflight_refuses_missing_capabilities():
    with pytest.raises(local_page.LocalPageCompatibilityError, match="required local page API v1 capabilities"):
        local_page.serve_local(version=1, capabilities=("future_capability",))

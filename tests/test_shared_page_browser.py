"""VEIL-487 requires authenticated shared-page requests and selection events."""

import json
import os
import socket
import subprocess
import threading
from pathlib import Path

import pytest
import uvicorn
from starlette.responses import JSONResponse

from pseudogate import flow_api, local_page

SHOP = Path(__file__).parent / "fixtures" / "flow" / "manifest.json"
RUNNER = Path(__file__).with_name("shared_page_browser.mjs")


@pytest.mark.skipif(not os.environ.get("PSEUDOGATE_TEST_SETUP_BROWSER"), reason="a Chromium executable is required")
def test_authenticated_session_origin_refusal_and_pointer_selection(tmp_path):
    manifest = flow_api.read_manifest(SHOP)
    orders = manifest["nodes"]["model.shop_demo.stg_orders"]
    orders["compiled_code"] = orders["compiled_code"].replace(
        "customer_id,", "customer_id, customer_id as customer_identifier_with_a_long_descriptive_suffix,", 1)
    graph = flow_api.graph(flow_api.follow(manifest, flow_api.dbt_docs(manifest).labels))

    async def read_graph(request):
        return JSONResponse(graph)

    html = b'''<!doctype html><html><head><script defer src="/local_session.js"></script>
<script defer src="/lineage_renderer.js"></script></head><body><svg id="graph"></svg></body></html>'''
    assets = {"/": (html, "text/html")}
    for name in ("local_session.js", "lineage_renderer.js"):
        assets["/" + name] = local_page.shared_asset(name)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        page = local_page.LocalPage(port, assets=assets, routes={("GET", "/graph"): read_graph})
        server = uvicorn.Server(uvicorn.Config(page, host="127.0.0.1", port=port, log_level="critical", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            arguments = {"browser": os.environ["PSEUDOGATE_TEST_SETUP_BROWSER"], "profile": str(tmp_path / "profile"),
                         "address": f"http://127.0.0.1:{port}/#{page.launch_token}"}
            result = subprocess.run(["node", str(RUNNER)], input=json.dumps(arguments), text=True,
                                    capture_output=True, timeout=30)
            assert result.returncode == 0, result.stderr
            assert "pointer selection passed" in result.stdout
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()

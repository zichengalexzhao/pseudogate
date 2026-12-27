"""VEIL-487 requires a shared graph v1 renderer with selection and theme hooks."""

import copy
import html
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from pseudogate import flow
from pseudogate.labels import dbt_docs

SHOP = Path(__file__).parent / "fixtures" / "flow" / "manifest.json"
RENDERER = Path(__file__).parents[1] / "src" / "pseudogate" / "setup_page" / "lineage_renderer.js"
STYLES = RENDERER.with_suffix(".css")
SESSION = RENDERER.with_name("local_session.js")


@pytest.mark.skipif(not os.environ.get("PSEUDOGATE_TEST_SETUP_BROWSER"), reason="a Chromium executable is required")
def test_graph_v1_selection_and_theme_in_a_real_browser(tmp_path):
    manifest = flow.read_manifest(SHOP)
    stage = manifest["nodes"]["model.shop_demo.stg_customers"]
    warning = copy.deepcopy(stage)
    warning.update(unique_id="model.shop_demo.cross_warning", name="cross_warning", alias="cross_warning",
                   tags=["ai"], depends_on={"nodes": [stage["unique_id"]], "macros": []},
                   compiled_code='select sha256(email) as email from "shop"."main"."stg_customers" '
                                 'except select email from "shop"."main"."stg_customers"')
    warning["config"]["tags"] = []
    manifest["nodes"][warning["unique_id"]] = warning
    graph = flow.graph(flow.follow(manifest, dbt_docs(manifest).labels))
    document = tmp_path / "renderer.html"
    graph_json = json.dumps(graph).replace("<", "\\u003c")
    document.write_text(f'''<!doctype html><html><head>
<link rel="stylesheet" href="{html.escape(STYLES.as_uri())}">
<script src="{html.escape(SESSION.as_uri())}"></script>
<script src="{html.escape(RENDERER.as_uri())}"></script></head><body>
<svg id="graph"></svg><pre id="result">pending</pre>
<script id="data" type="application/json">{graph_json}</script>
<script>
try {{
  const data = JSON.parse(document.getElementById('data').textContent);
  const renderer = PseudogateLineageV1;
  if (renderer.version !== 1 || PseudogateLocalSessionV1.version !== 1) throw Error('browser contract version');
  const source = 'source.shop_demo.shop.customers';
  const stage = 'model.shop_demo.stg_customers';
  const contacts = 'model.shop_demo.ai_customer_contacts';
  if (renderer.select(data, source, 'email').status !== 'selected') throw Error('selection');
  if (renderer.select(data, 'missing', 'email').status !== 'node-not-found') throw Error('missing node');
  if (renderer.select(data, source, 'missing').status !== 'column-not-found') throw Error('missing column');
  const graph = document.getElementById('graph');
  renderer.render(data, {{graph, selected: {{node: source, column: 'email'}}}});
  const selectedNode = graph.querySelector('[data-node="' + source + '"].selected');
  if (!selectedNode || selectedNode.querySelector('.node-column')?.textContent !== 'email') throw Error('selected node and column');
  const edges = Array.from(graph.querySelectorAll('.edge.selected'));
  if (!edges.some(edge => edge.dataset.from === source && edge.dataset.to === stage) ||
      !edges.some(edge => edge.dataset.from === stage && edge.dataset.to === contacts)) throw Error('selected dependency');
  const target = graph.querySelector('[data-node="' + contacts + '"] .node-column');
  if (!target || target.textContent !== 'sample_email') throw Error('selected downstream column');
  renderer.render({{...data, findings: [], counted_columns: {{}}, incomplete: []}}, {{graph}});
  const warning = graph.querySelector('[data-node="model.shop_demo.cross_warning"]');
  if (!warning?.classList.contains('unknown') || warning.classList.contains('leak')) throw Error('conservative warning');
  renderer.render(data, {{graph, selected: {{node: 'source.shop_demo.shop.orders', column: 'customer_id'}}}});
  const orderEdge = Array.from(graph.querySelectorAll('.edge.selected')).find(edge =>
      edge.dataset.from === 'source.shop_demo.shop.orders' && edge.dataset.to === 'model.shop_demo.stg_orders');
  const orderTarget = graph.querySelector('[data-node="model.shop_demo.stg_orders"] .node-column');
  if (!orderEdge || !orderTarget || !orderTarget.textContent.includes('customer_id')) throw Error('folded selected route');
  document.documentElement.style.setProperty('--fg', 'rgb(3, 40, 80)');
  const selected = graph.querySelector('.edge.selected');
  if (getComputedStyle(selected).stroke !== 'rgb(3, 40, 80)') throw Error('first theme');
  document.documentElement.style.setProperty('--fg', 'rgb(230, 220, 210)');
  if (getComputedStyle(selected).stroke !== 'rgb(230, 220, 210)') throw Error('second theme');
  let refused = false;
  try {{ renderer.render({{...data, version: 2}}, {{graph}}); }} catch {{ refused = true; }}
  if (!refused || graph.childElementCount !== 0) throw Error('version or stale graph');
  document.getElementById('result').textContent = 'pass';
}} catch (error) {{ document.getElementById('result').textContent = 'fail: ' + error.message; }}
</script></body></html>''')
    result = subprocess.run([
        os.environ["PSEUDOGATE_TEST_SETUP_BROWSER"], "--headless", "--disable-gpu", "--no-first-run",
        "--disable-background-networking", f"--user-data-dir={tmp_path / 'profile'}", "--dump-dom", document.as_uri(),
    ], capture_output=True, text=True, timeout=30, check=True)
    result_text = re.search(r'<pre id="result">([^<]+)</pre>', result.stdout)
    assert result_text and result_text.group(1) == "pass", result_text.group(1) if result_text else result.stdout

import assert from "node:assert/strict";
import {browserPipe} from "./browser_pipe.mjs";
import {readFileSync, rmSync} from "node:fs";

const {browser, profile, address} = JSON.parse(readFileSync(0, "utf8"));
const {send, event, close} = browserPipe(browser, profile);

try {
  const {targetId} = await send("Target.createTarget", {url: "about:blank"});
  const {sessionId} = await send("Target.attachToTarget", {targetId, flatten: true});
  const call = (method, params = {}) => send(method, params, sessionId);
  await call("Page.enable");
  await Promise.all([event(sessionId, "Page.loadEventFired", "page load"), call("Page.navigate", {url: address})]);
  const evaluation = await call("Runtime.evaluate", {awaitPromise: true, returnByValue: true, expression: `(async () => {
    await PseudogateLocalSessionV1.start();
    const response = await PseudogateLocalSessionV1.request('/graph');
    const data = await response.json();
    const realFetch = window.fetch;
    let calls = 0;
    window.fetch = (...args) => { calls++; return realFetch(...args); };
    let refused = false;
    try { const pending = PseudogateLocalSessionV1.request('http://localhost:' + location.port + '/graph'); pending.catch(() => {}); }
    catch { refused = true; }
    window.selection = null;
    window.lineage = data;
    PseudogateLineageV1.render(data, {graph: document.getElementById('graph'),
      selected: {node: 'source.shop_demo.shop.customers', column: 'email'},
      onSelect: (selection) => { window.selection = selection; }});
    const label = document.querySelector('[data-node="source.shop_demo.shop.customers"] .node-column');
    const rect = label.getBoundingClientRect();
    return {status: response.status, nodes: data.nodes.length, refused, calls,
      fragment: location.hash, x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
  })()`});
  if (evaluation.exceptionDetails) throw Error("Browser session setup failed");
  const value = evaluation.result.value;
  assert.equal(value.status, 200);
  assert.equal(value.nodes, 8);
  assert.equal(value.refused, true);
  assert.equal(value.calls, 0);
  assert.equal(value.fragment, "");
  await call("Input.dispatchMouseEvent", {type: "mouseMoved", x: value.x, y: value.y});
  await call("Input.dispatchMouseEvent", {type: "mousePressed", x: value.x, y: value.y, button: "left", clickCount: 1});
  await call("Input.dispatchMouseEvent", {type: "mouseReleased", x: value.x, y: value.y, button: "left", clickCount: 1});
  const selected = await call("Runtime.evaluate", {expression: "window.selection", returnByValue: true});
  assert.deepEqual(selected.result.value, {node: "source.shop_demo.shop.customers", column: "email"});
  const table = await call("Runtime.evaluate", {returnByValue: true, expression: `(() => {
    const rect = document.querySelector('[data-node="source.shop_demo.shop.customers"] .node-name').getBoundingClientRect();
    return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
  })()`});
  await call("Input.dispatchMouseEvent", {type: "mousePressed", ...table.result.value, button: "left", clickCount: 1});
  await call("Input.dispatchMouseEvent", {type: "mouseReleased", ...table.result.value, button: "left", clickCount: 1});
  const selectedTable = await call("Runtime.evaluate", {expression: "window.selection", returnByValue: true});
  assert.deepEqual(selectedTable.result.value, {node: "source.shop_demo.shop.customers", column: null});
  const overflow = await call("Runtime.evaluate", {returnByValue: true, expression: `(() => {
    window.selection = null;
    PseudogateLineageV1.render(window.lineage, {graph: document.getElementById('graph'),
      selected: {node: 'source.shop_demo.shop.orders', column: 'customer_id'},
      onSelect: (selection) => { window.selection = selection; }});
    const row = document.querySelector('[data-node="model.shop_demo.stg_orders"] .node-column');
    const column = row?.querySelector('[data-column="customer_id"]');
    const rect = column?.getBoundingClientRect();
    return {text: row?.textContent, x: rect?.x + rect?.width / 2, y: rect?.y + rect?.height / 2};
  })()`});
  assert.ok(overflow.result.value.text.endsWith("…"), "the later column should be clipped");
  assert.ok(Number.isFinite(overflow.result.value.x), "the fully visible first column needs a click target");
  await call("Input.dispatchMouseEvent", {type: "mousePressed", x: overflow.result.value.x, y: overflow.result.value.y, button: "left", clickCount: 1});
  await call("Input.dispatchMouseEvent", {type: "mouseReleased", x: overflow.result.value.x, y: overflow.result.value.y, button: "left", clickCount: 1});
  const selectedOverflow = await call("Runtime.evaluate", {expression: "window.selection", returnByValue: true});
  assert.deepEqual(selectedOverflow.result.value, {node: "model.shop_demo.stg_orders", column: "customer_id"});
  console.log("Authenticated same-origin graph, cross-origin refusal before fetch, and pointer selection passed.");
} finally {
  await close();
  rmSync(profile, {recursive: true, force: true});
}

import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {readFileSync} from "node:fs";

const {browser, profile, address} = JSON.parse(readFileSync(0, "utf8"));
const child = spawn(browser, ["--headless", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
  "--no-first-run", "--disable-background-networking", "about:blank"],
  {stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"]});
const stopped = new Promise((resolve) => child.once("close", resolve));
const replies = new Map();
const events = new Map();
let sequence = 0, pending = "";
function wait(map, key) {
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => { map.delete(key); reject(new Error(`Browser did not respond: ${key}`)); }, 8000);
    map.set(key, (message) => { clearTimeout(timeout); resolve(message); });
  });
}
child.stdio[4].setEncoding("utf8").on("data", (chunk) => {
  pending += chunk;
  let end;
  while ((end = pending.indexOf("\0")) !== -1) {
    const message = JSON.parse(pending.slice(0, end));
    pending = pending.slice(end + 1);
    const key = message.id ?? `${message.sessionId}:${message.method}`;
    const map = message.id ? replies : events;
    map.get(key)?.(message);
    map.delete(key);
  }
});
child.stdio[3].on("error", () => {});
async function send(method, params = {}, sessionId) {
  const reply = wait(replies, ++sequence);
  child.stdio[3].write(`${JSON.stringify({id: sequence, method, params, sessionId})}\0`);
  const message = await reply;
  if (message.error) throw Error(`Browser rejected ${method}`);
  return message.result;
}
try {
  const {targetId} = await send("Target.createTarget", {url: "about:blank"});
  const {sessionId} = await send("Target.attachToTarget", {targetId, flatten: true});
  const call = (method, params = {}) => send(method, params, sessionId);
  await call("Page.enable");
  const loaded = wait(events, `${sessionId}:Page.loadEventFired`);
  await call("Page.navigate", {url: address});
  await loaded;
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
  child.kill("SIGTERM");
  await stopped;
}

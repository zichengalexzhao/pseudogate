// Intent: the approved setup page removes its one-time address and reloads with an HttpOnly cookie.
// The launcher passes the address on stdin. The browser uses a disposable profile and a private pipe.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {closeSync, mkdtempSync, openSync, readFileSync, readSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as deadlineAfter} from "node:timers/promises";

const {browser, scratch, address, expect, withhold = [], screenshots, lifetime, lineage} = JSON.parse(readFileSync(0, "utf8"));
const profile = mkdtempSync(join(scratch, "setup-browser-"));
const origin = new URL(address).origin;
const child = spawn(browser, [
  "--headless", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
  "--no-first-run", "--disable-background-networking", "--disable-component-update",
  // A disposable profile does not isolate the macOS Keychain.
  ...(process.platform === "darwin" ? ["--use-mock-keychain"] : []),
  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "about:blank",
], {stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"]});
const stopped = new Promise((resolve) => child.once("close", resolve));
const running = () => child.pid !== undefined && child.exitCode === null && child.signalCode === null;

async function stoppedWithinDeadline() {
  const deadline = new AbortController();
  try {
    return await Promise.race([stopped.then(() => true), deadlineAfter(1000, false, {signal: deadline.signal})]);
  } finally {
    deadline.abort();
  }
}

const replies = new Map();
const events = new Map();
const requests = [];
let id = 0;
let pending = "";

function wait(map, key, label) {
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      map.delete(key);
      reject(new Error(`Browser did not respond to ${label}`));
    }, 8000);
    map.set(key, (data) => { clearTimeout(timeout); resolve(data); });
  });
}

child.stdio[4].setEncoding("utf8").on("data", (chunk) => {
  pending += chunk;
  let end;
  while ((end = pending.indexOf("\0")) !== -1) {
    const payload = JSON.parse(pending.slice(0, end));
    pending = pending.slice(end + 1);
    const key = payload.id ?? `${payload.sessionId}:${payload.method}`;
    const map = payload.id ? replies : events;
    map.get(key)?.(payload);
    map.delete(key);
    if (payload.method === "Network.requestWillBeSent") requests.push(payload.params.request.url);
  }
});
child.on("error", () => {});
child.stdio[3].on("error", () => {});

async function send(method, params = {}, sessionId) {
  const reply = wait(replies, ++id, method);
  child.stdio[3].write(`${JSON.stringify({id, method, params, sessionId})}\0`);
  const result = await reply;
  if (result.error) throw new Error(`Browser rejected ${method}: ${result.error.code}`);
  return result.result;
}

try {
  const {targetId} = await send("Target.createTarget", {url: "about:blank"});
  const {sessionId} = await send("Target.attachToTarget", {targetId, flatten: true});
  const call = (method, params) => send(method, params, sessionId);
  await call("Page.enable");
  await call("Network.enable");
  await call("Emulation.setDeviceMetricsOverride", {width: 900, height: 980, deviceScaleFactor: 1, mobile: false});
  const loaded = (session = sessionId) => wait(events, `${session}:Page.loadEventFired`, "page load");
  async function view() {
    const {result} = await call("Runtime.evaluate", {expression: `new Promise(resolve => {
      const report = document.getElementById('report');
      const message = document.getElementById('message');
      if (!report || !message) {
        resolve({error: 'Setup Status elements are missing'});
        return;
      }
      const check = () => {
        const denied = message.textContent.startsWith('This tab has no setup session');
        if (report.hidden && !denied) return;
        observer.disconnect();
        if (denied) resolve({error: message.textContent});
        else resolve({href: location.href, text: document.body.innerText, cookieVisible: !!document.cookie,
                      clickableMarkup: !!document.querySelector('#tables li > *')});
      };
      const observer = new MutationObserver(check);
      observer.observe(report, {attributes: true, attributeFilter: ['hidden']});
      observer.observe(message, {childList: true});
      check();
    })`, awaitPromise: true, returnByValue: true});
    const current = result.value;
    assert.equal(current.error, undefined, current.error);
    assert.equal(current.href === `${origin}/`, true, "launch address stayed in the browser");
    assert.equal(current.cookieVisible, false, "a session cookie was visible to JavaScript");
    assert.equal(current.clickableMarkup, false, "table name created live markup");
    for (const text of expect) assert.ok(current.text.includes(text), `missing display text: ${text}`);
    for (const text of withhold) assert.ok(!current.text.includes(text), "protected text appeared in the page");
    return current.text;
  }

  let pageLoad = loaded();
  await call("Page.navigate", {url: address});
  await pageLoad;
  await view();
  if (lineage) {
    const result = await call("Runtime.evaluate", {expression: `new Promise(resolve => {
      const check = () => {
        const content = document.getElementById('lineage-content');
        if (!content.hidden) {
          const select = document.getElementById('lineage-column');
          const warningNode = () => [...document.querySelectorAll('#lineage-graph g.graph-node')].find(node =>
            node.querySelector('.node-name').textContent === 'cross_warning');
          const states = node => [...node.querySelectorAll('.state-label')].map(item => item.textContent).join(' | ');
          const defaultWarning = states(warningNode());
          const defaultWarningClass = warningNode().getAttribute('class');
          const option = [...select.options].find(item => item.textContent === 'customers.email (EMAIL)');
          if (!option) { resolve({error: 'personal column missing'}); return; }
          select.value = option.value;
          select.dispatchEvent(new Event('change'));
          const fold = document.getElementById('lineage-fold');
          const nodes = [...document.querySelectorAll('#lineage-graph g.graph-node')];
          const named = name => nodes.find(node => node.querySelector('.node-name').textContent === name);
          const x = name => Number(named(name).querySelector('rect').getAttribute('x'));
          const conditionEdge = [...document.querySelectorAll('#lineage-graph .edge')].find(edge =>
            edge.dataset.from === named('stg_customers_alt').dataset.node && edge.dataset.to === named('ai_customer_contacts').dataset.node);
          const before = {label: fold.textContent, count: nodes.length, defaultWarning, defaultWarningClass,
            conditionEdge: conditionEdge && conditionEdge.classList.contains('selected'),
            selectedEdges: [...document.querySelectorAll('#lineage-graph .edge.selected')].map(edge => {
              const name = id => nodes.find(node => node.dataset.node === id).querySelector('.node-name').textContent;
              return name(edge.dataset.from) + ' → ' + name(edge.dataset.to);
            }).sort(),
            width: Number(document.getElementById('lineage-graph').getAttribute('width')),
            contactsX: x('ai_customer_contacts'), directoryX: x('customer_directory'),
            warningState: states(named('cross_warning')), mixedState: states(named('cross_mixed')),
            mixedCountState: states(named('cross_mixed_count')),
            labelWidths: [...document.querySelectorAll('#lineage-graph .state-label, #lineage-graph .node-name, #lineage-graph .node-column')].map(item => item.getComputedTextLength()),
            wideNameTitle: [...document.querySelectorAll('#lineage-graph g.graph-node title')].map(item => item.textContent).find(text => text.startsWith('WWWWWWWWWWWWWWWWWWWWWWWW:')),
            wideColumnTitle: named('cross_mixed').querySelector('title').textContent,
            paths: document.getElementById('lineage-paths').innerText,
            dependencies: document.getElementById('lineage-dependencies').innerText,
            findings: [...document.querySelectorAll('#lineage-findings li')].map(item => item.textContent),
            unknown: document.getElementById('lineage-unfollowed').innerText};
          select.value = [...select.options].find(item => item.textContent === 'customers.full_name (PERSON)').value;
          select.dispatchEvent(new Event('change'));
          const updated = [...document.querySelectorAll('#lineage-graph g.graph-node')];
          const directory = updated.find(node => node.querySelector('.node-name').textContent === 'customer_directory');
          before.partial = states(directory);
          before.partialClass = directory.getAttribute('class');
          before.otherLeak = states(updated.find(node => node.querySelector('.node-name').textContent === 'ai_customer_contacts'));
          before.otherWarning = states(warningNode());
          fold.click();
          resolve({...before, expandedLabel: fold.textContent,
            expandedCount: document.querySelectorAll('#lineage-graph rect').length});
        } else if (performance.now() > 6000) resolve({error: 'lineage did not load'});
        else requestAnimationFrame(check);
      };
      check();
    })`, awaitPromise: true, returnByValue: true});
    const observed = result.result.value;
    assert.equal(observed.error, undefined);
    assert.equal(observed.label, "Show 184 other models");
    assert.equal(observed.expandedLabel, "Hide 184 other models");
    assert.equal(observed.count, 16);
    assert.equal(observed.conditionEdge, false, "a condition-only dependency was highlighted");
    assert.deepEqual(observed.selectedEdges, [
      "cross_left → cross_final", "cross_merge → cross_left", "cross_merge → cross_right", "cross_right → cross_final",
      "customers → stg_customers", "customers → stg_customers_alt", "stg_customers → ai_customer_contacts",
      "stg_customers → ai_customer_spend", "stg_customers → cross_merge", "stg_customers → cross_mixed", "stg_customers → cross_mixed_count", "stg_customers → cross_warning", "stg_customers_alt → cross_merge",
    ]);
    assert.ok(observed.width <= 1260, `folded graph was ${observed.width}px wide`);
    assert.ok(observed.directoryX > observed.contactsX, "AI dependency ran backwards");
    assert.equal(observed.partial, "leak · not followed");
    assert.equal(observed.warningState, "masked warning");
    assert.equal(observed.mixedState, "masked warning · leak | masked safe | flow warning");
    assert.equal(observed.mixedCountState, "leak · not followed");
    assert.ok(observed.labelWidths.every(width => width <= 190), `a graph label exceeded its node: ${observed.labelWidths}`);
    assert.ok(observed.wideNameTitle.startsWith("WWWWWWWWWWWWWWWWWWWWWWWW:"));
    assert.ok(observed.wideColumnTitle.includes("wwwwwwwwwwwwwwwwwwwwwwww"));
    assert.equal(observed.defaultWarning, "flow warning");
    assert.equal(observed.otherWarning, "flow warning");
    assert.ok(observed.defaultWarningClass.includes('unknown') && !observed.defaultWarningClass.includes('leak'));
    assert.equal(observed.otherLeak, "masked safe | other leak");
    assert.ok(observed.partialClass.includes('leak') && observed.partialClass.includes('unknown'));
    assert.equal(observed.expandedCount, 200);
    assert.ok(observed.paths.includes("ai_customer_contacts.emails: counted · safe"));
    assert.ok(observed.paths.includes("ai_customer_contacts.sample_email: leak"));
    assert.ok(observed.paths.includes("ai_customer_spend.customer_key: hashed or masked · safe"));
    assert.ok(observed.paths.includes("customers.email → stg_customers → ai_customer_contacts"));
    assert.ok(observed.paths.includes("customers.email → stg_customers → ai_customer_spend"));
    assert.ok(observed.paths.includes("cross_warning.email: hashed or masked · traced · flow warning"));
    assert.ok(observed.paths.includes("customers.email → stg_customers → cross_warning"));
    const finalPaths = observed.paths.split("\n").filter(line => line.startsWith("cross_final.email:"));
    assert.equal(finalPaths.length, 1, "model edges invented crossover routes");
    assert.ok(finalPaths[0].includes("customers.email → stg_customers → cross_merge → cross_left → cross_final"));
    assert.ok(observed.dependencies.includes("cross_merge → cross_right"));
    assert.ok(observed.dependencies.includes("cross_left → cross_final"));
    assert.ok(observed.findings.includes("ai_customer_contacts.sample_email: leak · models/ai/ai_customer_contacts.sql:5"));
    assert.ok(observed.findings.includes("customer_directory.display_name: leak · models/customer_directory.sql:2"));
    assert.equal(observed.findings.length, 8);
    assert.ok(observed.findings.includes("cross_warning.email: flow warning · raw path not followed · models/staging/stg_customers.sql:1"));
    assert.ok(observed.unknown.includes("WWWWWWWWWWWWWWWWWWWWWWWW: python models cannot be followed"));
    assert.ok(observed.paths.includes("cross_mixed_count.mixed_email: leak"));
    assert.ok(!observed.paths.includes("cross_mixed_count.mixed_email: counted"));
    assert.ok(observed.paths.includes("cross_mixed_count.untraced_count: not followed"));
    const {root} = await call("DOM.getDocument");
    const {nodeId} = await call("DOM.querySelector", {nodeId: root.nodeId, selector: "#manifest-file"});
    await call("DOM.setFileInputFiles", {nodeId, files: [lineage]});
    const selected = await call("Runtime.evaluate", {expression: `new Promise(resolve => {
      const check = () => {
        const text = document.getElementById('lineage-unfollowed').innerText;
        if (text.includes('ai_customer_contacts: no compiled SQL')) resolve(text);
        else if (performance.now() > 8000) resolve(text);
        else requestAnimationFrame(check);
      };
      check();
    })`, awaitPromise: true, returnByValue: true});
    assert.ok(selected.result.value.includes("ai_customer_contacts: no compiled SQL"));
    const foldVisibility = await call("Runtime.evaluate", {expression: `({hidden: document.getElementById('lineage-fold').hidden,
      display: getComputedStyle(document.getElementById('lineage-fold')).display})`, returnByValue: true});
    assert.equal(foldVisibility.result.value.hidden, true);
    assert.equal(foldVisibility.result.value.display, "none");
  }
  const {cookies} = await call("Network.getCookies", {urls: [origin]});
  assert.equal(cookies.length, 1);
  assert.ok(cookies[0].httpOnly && cookies[0].sameSite === "Strict");
  pageLoad = loaded();
  await call("Page.reload");
  await pageLoad;
  const text = await view();
  const cookieOnly = await call("Runtime.evaluate", {expression: `fetch('/status').then(r => r.status)`, awaitPromise: true});
  assert.equal(cookieOnly.result.value, 401, "the loopback cookie alone unlocked Status");

  const secondTarget = await send("Target.createTarget", {url: "about:blank"});
  const fresh = await send("Target.attachToTarget", {targetId: secondTarget.targetId, flatten: true});
  const freshCall = (method, params) => send(method, params, fresh.sessionId);
  await freshCall("Page.enable");
  pageLoad = loaded(fresh.sessionId);
  await freshCall("Page.navigate", {url: `${origin}/`});
  await pageLoad;
  const denied = await freshCall("Runtime.evaluate", {expression: `document.getElementById('report').hidden &&
    document.getElementById('message').textContent.includes('This tab has no setup session')`});
  assert.equal(denied.result.value, true, "a fresh tab inherited the original tab's session");
  await send("Target.closeTarget", {targetId: secondTarget.targetId});
  assert.equal(requests.filter((url) => url === `${origin}/session`).length, 1);
  assert.ok(requests.every((url) => url.startsWith(`${origin}/`) && !url.includes("#") && !url.includes("?")));

  for (const [scheme, output] of Object.entries(screenshots ?? {})) {
    await call("Emulation.setEmulatedMedia", {features: [{name: "prefers-color-scheme", value: scheme}]});
    const {contentSize} = await call("Page.getLayoutMetrics");
    const {data} = await call("Page.captureScreenshot", {
      format: "png", captureBeyondViewport: true,
      clip: {x: 0, y: 0, width: contentSize.width, height: contentSize.height, scale: 1},
    });
    writeFileSync(output, Buffer.from(data, "base64"));
  }
  console.log("Address cleaned; original tab reloads; the HttpOnly SameSite=Strict cookie alone and a fresh tab were refused; one exchange.");
  console.log(text);
  if (lifetime) {
    writeFileSync(lifetime.ready, "ready");
    const gate = openSync(lifetime.release, "r");
    try {
      assert.equal(readSync(gate, Buffer.alloc(1), 0, 1, null), 1);
    } finally {
      closeSync(gate);
    }
    const afterStop = await call("Runtime.evaluate", {expression: "document.body.innerText"});
    assert.equal(afterStop.result.value, text);
    console.log("The same browser tab still showed its report after setup and its helper stopped.");
  }
} finally {
  child.stdio[3].destroy();
  child.stdio[4].destroy();
  if (running()) child.kill();
  if (!(await stoppedWithinDeadline())) {
    if (running()) child.kill("SIGKILL");
    if (!(await stoppedWithinDeadline())) {
      child.unref();
      throw new Error("Could not stop the disposable browser; its profile was retained");
    }
  }
  rmSync(profile, {recursive: true, force: true});
}

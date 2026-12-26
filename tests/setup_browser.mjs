// Intent: the approved setup page removes its one-time address and reloads with an HttpOnly cookie.
// The launcher passes the address on stdin. The browser uses a disposable profile and a private pipe.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";

const {browser, scratch, address, expect, withhold = [], screenshots} = JSON.parse(readFileSync(0, "utf8"));
const profile = mkdtempSync(join(scratch, "setup-browser-"));
const origin = new URL(address).origin;
const child = spawn(browser, [
  "--headless", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
  "--no-first-run", "--disable-background-networking", "--disable-component-update",
  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "about:blank",
], {stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"]});
const stopped = new Promise((resolve) => child.once("close", resolve));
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
    const key = payload.id ?? payload.method;
    const map = payload.id ? replies : events;
    map.get(key)?.(payload);
    map.delete(key);
    if (key === "Network.requestWillBeSent") requests.push(payload.params.request.url);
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
  const loaded = () => wait(events, "Page.loadEventFired", "page load");
  async function view() {
    const {result} = await call("Runtime.evaluate", {expression: `new Promise(resolve => {
      const check = () => {
        if (!document.getElementById('report')?.hidden || performance.now() > 2500) {
          resolve({href: location.href, text: document.body.innerText, cookieVisible: !!document.cookie,
                   clickableMarkup: !!document.querySelector('#tables li > *')});
        } else requestAnimationFrame(check);
      };
      check();
    })`, awaitPromise: true, returnByValue: true});
    const current = result.value;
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
  const {cookies} = await call("Network.getCookies", {urls: [origin]});
  assert.equal(cookies.length, 1);
  assert.ok(cookies[0].httpOnly && cookies[0].sameSite === "Strict");
  pageLoad = loaded();
  await call("Page.reload");
  await pageLoad;
  const text = await view();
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
  console.log("Address cleaned; reload retained the HttpOnly SameSite=Strict session; one exchange; loopback requests only.");
  console.log(text);
} finally {
  child.kill();
  await stopped;
  rmSync(profile, {recursive: true, force: true});
}

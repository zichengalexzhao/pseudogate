import {spawn} from "node:child_process";
import {setTimeout as deadlineAfter} from "node:timers/promises";

export function browserPipe(browser, profile) {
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

  const replies = new Map(), events = new Map(), requests = [];
  let id = 0, pending = "";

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

  function event(session, method, label) {
    return wait(events, `${session}:${method}`, label);
  }

  async function close() {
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
  }

  return {send, event, requests, close};
}

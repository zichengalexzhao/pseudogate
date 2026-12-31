"use strict";

const PseudogateLocalSessionV1 = (() => {
  const proofKey = "pseudogate.setup.tab";

  async function start() {
    const token = location.hash.slice(1);
    if (location.hash) history.replaceState(null, "", location.pathname);
    let proof = sessionStorage.getItem(proofKey);
    if (token) {
      const bytes = crypto.getRandomValues(new Uint8Array(32));
      proof = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
      const response = await fetch("/session", {
        method: "POST", headers: {"X-Pseudogate-Launch": token, "X-Pseudogate-Tab": proof},
      });
      if (!response.ok) throw new Error("The local session could not be opened.");
      sessionStorage.setItem(proofKey, proof);
    }
    if (!proof) throw new Error("This tab has no local session.");
  }

  function request(path, options = {}) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin) throw new Error("Local session requests must stay on the same origin.");
    const proof = sessionStorage.getItem(proofKey);
    if (!proof) throw new Error("This tab has no local session.");
    const headers = new Headers(options.headers);
    headers.set("X-Pseudogate-Tab", proof);
    return fetch(url, {...options, headers, redirect: "error"});
  }

  return Object.freeze({version: 1, start, request});
})();

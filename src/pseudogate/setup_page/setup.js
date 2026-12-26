"use strict";

const byId = (id) => document.getElementById(id);
const message = byId("message");
const tabProofKey = "pseudogate.setup.tab";
const countLabels = {
  token: "Become tokens",
  hidden: "Hidden",
  raw: "Stay readable",
  text: "Cleaned text or JSON",
  mixed: "Mixed or unknown",
  stand_in: "Made-up stand-ins",
  reduced: "Reduced values",
};

function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function pair(list, label, value) {
  const row = document.createElement("div");
  row.append(element("dt", label), element("dd", value));
  list.append(row);
}

function show(report) {
  const readiness = byId("readiness");
  readiness.textContent = report.ready ? "Ready" : report.tables?.length === 0 ? "No tables served" : "Needs attention";
  readiness.dataset.state = report.ready ? "ok" : "problem";
  byId("database").textContent = report.database ?? "No database selected";
  byId("unavailable").hidden = report.tables !== null;
  byId("table-heading").hidden = report.tables === null;
  if (report.counts) {
    for (const [key, label] of Object.entries(countLabels)) {
      if (["mixed", "stand_in", "reduced"].includes(key) && !report.counts[key]) continue;
      pair(byId("counts"), label, report.counts[key]);
    }
    for (const name of report.tables) byId("tables").append(element("li", name));
    if (!report.tables.length) byId("tables").append(element("li", "None"));
  }
  for (const [name, state] of Object.entries(report.secrets)) pair(byId("secrets"), name, state);
  for (const finding of report.findings) {
    const item = document.createElement("li");
    const label = finding.level === "warn" ? "Warning" : "Problem";
    const heading = element("strong", `${label} · ${finding.item}`);
    heading.dataset.state = finding.level;
    item.append(heading, element("p", finding.text));
    if (finding.fix) item.append(element("p", finding.fix));
    byId("findings").append(item);
  }
  byId("no-findings").hidden = report.findings.length > 0;
  byId("report").hidden = false;
  message.textContent = "";
}

async function load() {
  const token = location.hash.slice(1);
  if (location.hash) history.replaceState(null, "", "/");
  message.textContent = "Loading status…";
  try {
    let proof = sessionStorage.getItem(tabProofKey);
    if (token) {
      const bytes = crypto.getRandomValues(new Uint8Array(32));
      proof = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
      const exchange = await fetch("/session", {
        method: "POST", headers: {"X-Pseudogate-Launch": token, "X-Pseudogate-Tab": proof},
      });
      if (!exchange.ok) throw new Error();
      sessionStorage.setItem(tabProofKey, proof);
    }
    if (!proof) throw new Error();
    const response = await fetch("/status", {headers: {"X-Pseudogate-Tab": proof}});
    if (!response.ok) throw new Error();
    show(await response.json());
  } catch {
    message.textContent = "This tab has no setup session. Reload the original tab, or run pseudogate setup again.";
  }
}

load();

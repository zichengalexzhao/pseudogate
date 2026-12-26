"use strict";

const byId = (id) => document.getElementById(id);
const message = byId("message");
const countLabels = {
  token: "Become tokens",
  hidden: "Hidden",
  raw: "Stay readable",
  text: "Cleaned text or JSON",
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
  readiness.textContent = report.ready ? "Ready" : "Needs attention";
  readiness.dataset.state = report.ready ? "ok" : "problem";
  byId("database").textContent = report.database ?? "No database selected";
  byId("unavailable").hidden = report.tables !== null;
  byId("table-heading").hidden = report.tables === null;
  if (report.counts) {
    for (const [key, label] of Object.entries(countLabels)) {
      if ((key === "stand_in" || key === "reduced") && !report.counts[key]) continue;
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
    if (token) {
      const exchange = await fetch("/session", {method: "POST", headers: {"X-Pseudogate-Launch": token}});
      if (!exchange.ok) throw new Error();
    }
    const response = await fetch("/status");
    if (!response.ok) throw new Error();
    show(await response.json());
  } catch {
    message.textContent = "This setup session is unavailable. Run pseudogate setup again and open its new address.";
  }
}

load();

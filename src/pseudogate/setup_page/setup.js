"use strict";

const byId = (id) => document.getElementById(id);
const message = byId("message");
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

let lineage = null;
let showFolded = false;
let lineageRequest = 0;

function setLineage(data) {
  lineage = data;
  showFolded = false;
  const select = byId("lineage-column");
  select.replaceChildren();
  const origins = new Map();
  for (const node of data.nodes) {
    for (const column of node.personal_columns) origins.set(PseudogateLineageV1.originKey(column.from), column.from);
    for (const column of data.counted_columns[node.id] || []) origins.set(PseudogateLineageV1.originKey(column.from), column.from);
  }
  const names = new Map(data.nodes.map((node) => [node.id, node.name]));
  select.append(element("option", "Choose a personal column"));
  select.firstChild.value = "";
  for (const [key, origin] of origins) {
    const option = element("option", `${names.get(origin.node) || origin.node}.${origin.column} (${origin.kind})`);
    option.value = key;
    select.append(option);
  }
  const findings = byId("lineage-findings");
  findings.replaceChildren();
  for (const finding of data.findings) {
    const state = PseudogateLineageV1.findingIsLeak(data, finding) ? "leak" : "flow warning · raw path not followed";
    findings.append(element("li", `${finding.table}.${finding.column}: ${state} · ${finding.file}:${finding.line}`));
  }
  if (!data.findings.length) findings.append(element("li", "No leaks reported. Not-followed models may hide paths."));
  const unfollowed = byId("lineage-unfollowed");
  unfollowed.replaceChildren();
  const unknown = [...data.not_followed, ...data.incomplete];
  for (const item of unknown) unfollowed.append(element("li", `${names.get(item.node) || item.node}: ${item.reason}`));
  if (!unknown.length) unfollowed.append(element("li", "None reported."));
  byId("lineage-message").textContent = "";
  byId("lineage-content").hidden = false;
  drawLineage();
}

function drawLineage() {
  if (!lineage) return;
  PseudogateLineageV1.render(lineage, {
    graph: byId("lineage-graph"), foldButton: byId("lineage-fold"),
    paths: byId("lineage-paths"), dependencies: byId("lineage-dependencies"),
    selected: byId("lineage-column").value, showFolded, format: "setup",
  });
}

byId("lineage-column").addEventListener("change", drawLineage);
byId("lineage-fold").addEventListener("click", () => { showFolded = !showFolded; drawLineage(); });
byId("manifest-file").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  const request = ++lineageRequest;
  byId("lineage-message").textContent = "Reading manifest…";
  try {
    const response = await PseudogateLocalSessionV1.request("/lineage", {method: "POST", body: file});
    const data = await response.json();
    if (request !== lineageRequest) return;
    if (!response.ok) throw new Error(data.error);
    setLineage(data);
  } catch (error) {
    if (request !== lineageRequest) return;
    byId("lineage-content").hidden = true;
    byId("lineage-message").textContent = error.message || "Could not read this manifest.";
  }
});

async function load() {
  message.textContent = "Loading status…";
  try {
    await PseudogateLocalSessionV1.start();
    const response = await PseudogateLocalSessionV1.request("/status");
    if (!response.ok) throw new Error();
    show(await response.json());
    const request = lineageRequest;
    try {
      const lineageResponse = await PseudogateLocalSessionV1.request("/lineage");
      if (!lineageResponse.ok) throw new Error();
      const data = await lineageResponse.json();
      if (request !== lineageRequest) return;
      if (data?.error) byId("lineage-message").textContent = data.error;
      else if (data) setLineage(data);
    } catch {
      if (request === lineageRequest) byId("lineage-message").textContent = "Could not load lineage. Run setup again.";
    }
  } catch {
    message.textContent = "This tab has no setup session. Reload the original tab, or run pseudogate setup again.";
  }
}

load();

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

const svgNS = "http://www.w3.org/2000/svg";
let lineage = null;
let showFolded = false;
let lineageRequest = 0;

function svgElement(tag, attributes, text) {
  const node = document.createElementNS(svgNS, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function originKey(origin) {
  return JSON.stringify([origin.node, origin.column]);
}

function setLineage(data) {
  lineage = data;
  showFolded = false;
  const select = byId("lineage-column");
  select.replaceChildren();
  const origins = new Map();
  for (const node of data.nodes) {
    for (const column of node.personal_columns) origins.set(originKey(column.from), column.from);
    for (const column of data.counted_columns[node.id] || []) origins.set(originKey(column.from), column.from);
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
    findings.append(element("li", `${finding.table}.${finding.column}: leak · ${finding.file}:${finding.line}`));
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
  const graph = byId("lineage-graph");
  graph.replaceChildren();
  const selected = byId("lineage-column").value;
  const notFollowed = new Set([...lineage.not_followed, ...lineage.incomplete].map((item) => item.node));
  const folded = new Set(lineage.nodes.filter((node) => node.kind === "model" && !node.ai_facing &&
    !node.personal_columns.length && !(lineage.counted_columns[node.id] || []).length && !notFollowed.has(node.id)).map((node) => node.id));
  const foldButton = byId("lineage-fold");
  foldButton.hidden = !folded.size;
  foldButton.textContent = showFolded ? `Hide ${folded.size} other models` : `Show ${folded.size} other models`;
  const nodes = lineage.nodes.filter((node) => showFolded || !folded.has(node.id));
  const ranks = new Map();
  for (const node of lineage.nodes) {
    const parents = lineage.edges.filter((edge) => edge.to === node.id);
    ranks.set(node.id, Math.max(0, ...parents.map((edge) => (ranks.get(edge.from) ?? -1) + 1)));
  }
  const maxRank = Math.max(1, ...ranks.values());
  for (const node of nodes) if (node.ai_facing) ranks.set(node.id, maxRank);
  const rows = new Map();
  const positions = new Map();
  for (const node of nodes) {
    const rank = ranks.get(node.id);
    const row = rows.get(rank) || 0;
    rows.set(rank, row + 1);
    positions.set(node.id, {x: 20 + rank * 250, y: 20 + row * 100});
  }
  const width = Math.max(500, 260 + maxRank * 250);
  const height = Math.max(120, 20 + Math.max(0, ...rows.values()) * 100);
  graph.setAttribute("viewBox", `0 0 ${width} ${height}`);
  graph.setAttribute("width", width);
  graph.setAttribute("height", height);
  const defs = svgElement("defs", {});
  for (const kind of ["normal", "selected"]) {
    const marker = svgElement("marker", {id: `arrow-${kind}`, viewBox: "0 0 10 10", refX: 9, refY: 5,
      markerWidth: 6, markerHeight: 6, orient: "auto"});
    marker.append(svgElement("path", {d: "M 0 0 L 10 5 L 0 10 z", class: `arrow ${kind}`}));
    defs.append(marker);
  }
  graph.append(defs);
  const highlighted = new Set();
  for (const node of lineage.nodes) {
    const carried = [...node.personal_columns, ...(lineage.counted_columns[node.id] || [])];
    for (const column of carried) if (originKey(column.from) === selected) {
      for (let i = 1; i < column.path.length; i++) highlighted.add(JSON.stringify([column.path[i - 1], column.path[i]]));
    }
  }
  const matching = new Map();
  for (const node of lineage.nodes) {
    const carried = [...node.personal_columns, ...(lineage.counted_columns[node.id] || [])];
    matching.set(node.id, new Set(carried.filter((column) => originKey(column.from) === selected).map((column) => column.column)));
  }
  for (const node of lineage.nodes) {
    for (const column of lineage.columns[node.id] || []) {
      if (!matching.get(node.id).has(column.column) || !column.from) continue;
      for (const input of column.from) {
        if (matching.get(input.node)?.has(input.column)) highlighted.add(JSON.stringify([input.node, node.id]));
      }
    }
  }
  const paths = byId("lineage-paths");
  paths.replaceChildren();
  if (selected) {
    for (const node of lineage.nodes.filter((item) => item.ai_facing)) {
      const carried = node.personal_columns.filter((column) => originKey(column.from) === selected);
      const counted = (lineage.counted_columns[node.id] || []).filter((column) => originKey(column.from) === selected);
      for (const column of carried) {
        const finding = lineage.findings.find((f) => f.table === node.name && f.column === column.column &&
          originKey({node: f.source, column: f.source_column}) === selected);
        const state = finding ? `leak · ${finding.file}:${finding.line}` : notFollowed.has(node.id) ? "not followed" :
          column.masked ? "hashed or masked · safe" : "not followed";
        paths.append(element("li", `${node.name}.${column.column}: ${state}`));
      }
      for (const column of counted) {
        if (!carried.some((item) => item.column === column.column)) {
          paths.append(element("li", `${node.name}.${column.column}: ${notFollowed.has(node.id) ? "not followed" : "counted · safe"}`));
        }
      }
    }
  }
  if (!paths.children.length) paths.append(element("li", selected ? "No traced AI-facing path for this column." : "Choose a personal column."));
  for (const edge of lineage.edges) {
    const from = positions.get(edge.from), to = positions.get(edge.to);
    if (!from || !to) continue;
    const active = highlighted.has(JSON.stringify([edge.from, edge.to]));
    graph.append(svgElement("line", {x1: from.x + 210, y1: from.y + 38, x2: to.x, y2: to.y + 38,
      class: active ? "edge selected" : "edge", "marker-end": active ? "url(#arrow-selected)" : "url(#arrow-normal)"}));
  }
  for (const node of nodes) {
    const pos = positions.get(node.id);
    const carried = node.personal_columns.filter((column) => originKey(column.from) === selected);
    const counted = (lineage.counted_columns[node.id] || []).filter((column) => originKey(column.from) === selected);
    const leak = carried.some((column) => column.leak);
    const state = notFollowed.has(node.id) ? "not followed" : leak ? "leak" :
      node.ai_facing && carried.some((column) => column.masked) ? "hashed or masked · safe" :
      node.ai_facing && counted.length ? "counted · safe" : node.ai_facing ? "AI-facing" : node.kind;
    const group = svgElement("g", {class: `graph-node${leak ? " leak" : ""}${notFollowed.has(node.id) ? " unknown" : ""}`});
    group.append(svgElement("rect", {x: pos.x, y: pos.y, width: 210, height: 76, rx: 6}));
    const columnNames = [...new Set([...carried, ...counted].map((column) => column.column))].join(", ");
    const title = svgElement("title", {}, `${node.name}: ${state}${columnNames ? ` · ${columnNames}` : ""}`);
    group.append(title);
    const name = node.name.length > 26 ? `${node.name.slice(0, 25)}…` : node.name;
    group.append(svgElement("text", {x: pos.x + 10, y: pos.y + 25, class: "node-name"}, name));
    group.append(svgElement("text", {x: pos.x + 10, y: pos.y + 47, class: "node-state"}, state));
    if (columnNames) group.append(svgElement("text", {x: pos.x + 10, y: pos.y + 65, class: "node-state"},
      columnNames.length > 26 ? `${columnNames.slice(0, 25)}…` : columnNames));
    graph.append(group);
  }
}

byId("lineage-column").addEventListener("change", drawLineage);
byId("lineage-fold").addEventListener("click", () => { showFolded = !showFolded; drawLineage(); });
byId("manifest-file").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  const request = ++lineageRequest;
  byId("lineage-message").textContent = "Reading manifest…";
  try {
    const response = await fetch("/lineage", {method: "POST", headers: {"X-Pseudogate-Tab": sessionStorage.getItem(tabProofKey)}, body: file});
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
    const request = lineageRequest;
    try {
      const lineageResponse = await fetch("/lineage", {headers: {"X-Pseudogate-Tab": proof}});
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

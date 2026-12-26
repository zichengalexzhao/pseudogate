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
  return origin.key;
}

function tracedLeak(column) {
  return column.proven && !column.masked;
}

function fitLabel(label, text) {
  label.textContent = text;
  if (label.getComputedTextLength() <= 190) return;
  const characters = Array.from(text);
  let low = 0, high = characters.length;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    label.textContent = `${characters.slice(0, middle).join("")}…`;
    if (label.getComputedTextLength() <= 190) low = middle;
    else high = middle - 1;
  }
  label.textContent = `${characters.slice(0, low).join("")}…`;
}

function findingIsLeak(data, finding) {
  const node = data.nodes.find((item) => item.id === finding.node);
  return node?.personal_columns.some((column) => column.output_key === finding.output_key &&
    originKey(column.from) === finding.source_key && tracedLeak(column));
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
    const state = findingIsLeak(data, finding) ? "leak" : "flow warning · raw path not followed";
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
  const graph = byId("lineage-graph");
  graph.replaceChildren();
  const selected = byId("lineage-column").value;
  const notFollowed = new Set([...lineage.not_followed, ...lineage.incomplete].map((item) => item.node));
  const folded = new Set(lineage.nodes.filter((node) => node.is_model &&
    !node.personal_columns.length && !(lineage.counted_columns[node.id] || []).length && !notFollowed.has(node.id)).map((node) => node.id));
  const foldButton = byId("lineage-fold");
  foldButton.hidden = !folded.size;
  foldButton.textContent = showFolded ? `Hide ${folded.size} other models` : `Show ${folded.size} other models`;
  const nodes = lineage.nodes.filter((node) => showFolded || !folded.has(node.id));
  const ranks = new Map();
  const visible = new Set(nodes.map((node) => node.id));
  for (const node of nodes) {
    const parents = lineage.edges.filter((edge) => edge.to === node.id && visible.has(edge.from));
    ranks.set(node.id, Math.max(0, ...parents.map((edge) => (ranks.get(edge.from) ?? -1) + 1)));
  }
  const maxRank = Math.max(1, ...ranks.values());
  const rows = new Map();
  const positions = new Map();
  for (const node of nodes) {
    const rank = ranks.get(node.id);
    const row = rows.get(rank) || 0;
    rows.set(rank, row + 1);
    positions.set(node.id, {x: 20 + rank * 250, y: 20 + row * 140});
  }
  const width = Math.max(500, 260 + maxRank * 250);
  const height = Math.max(120, 20 + Math.max(0, ...rows.values()) * 140);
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
      for (const edge of column.edges) highlighted.add(JSON.stringify(edge));
    }
  }
  const paths = byId("lineage-paths");
  paths.replaceChildren();
  const names = new Map(lineage.nodes.map((node) => [node.id, node.name]));
  function addPath(node, column, state) {
    const route = column.proven ? column.path.map((id, index) => index === 0 ?
      `${names.get(id)}.${column.from.column}` : names.get(id)).join(" → ") : "path not followed";
    paths.append(element("li", `${node.name}.${column.column}: ${state} · ${route}`));
  }
  const dependencies = byId("lineage-dependencies");
  dependencies.replaceChildren();
  for (const edge of lineage.edges) {
    if (highlighted.has(JSON.stringify([edge.from, edge.to]))) {
      dependencies.append(element("li", `${names.get(edge.from)} → ${names.get(edge.to)}`));
    }
  }
  if (!dependencies.children.length) dependencies.append(element("li", selected ? "No traced dependencies." : "Choose a personal column."));
  if (selected) {
    for (const node of lineage.nodes) {
      const carried = node.personal_columns.filter((column) => originKey(column.from) === selected);
      const counted = (lineage.counted_columns[node.id] || []).filter((column) => originKey(column.from) === selected);
      for (const column of carried) {
        const finding = lineage.findings.find((f) => f.node === node.id && f.output_key === column.output_key &&
          f.source_key === selected);
        const state = finding ? (tracedLeak(column) ? `leak · ${finding.file}:${finding.line}` :
          `${column.proven ? "hashed or masked · traced" : "not followed"} · flow warning · ${finding.file}:${finding.line}`) :
          !column.proven || notFollowed.has(node.id) ? "not followed" :
          !node.ai_facing ? "traced" : column.masked ? "hashed or masked · safe" : "not followed";
        addPath(node, column, state);
      }
      for (const column of counted) {
        if (!carried.some((item) => item.output_key === column.output_key)) {
          addPath(node, column, !column.proven || notFollowed.has(node.id) ? "not followed" : node.ai_facing ? "counted · safe" : "counted");
        }
      }
    }
  }
  if (!paths.children.length) paths.append(element("li", selected ? "No traced path for this column." : "Choose a personal column."));
  for (const edge of lineage.edges) {
    const from = positions.get(edge.from), to = positions.get(edge.to);
    if (!from || !to) continue;
    const active = highlighted.has(JSON.stringify([edge.from, edge.to]));
    graph.append(svgElement("line", {x1: from.x + 210, y1: from.y + 38, x2: to.x, y2: to.y + 38,
      "data-from": edge.from, "data-to": edge.to,
      class: active ? "edge selected" : "edge", "marker-end": active ? "url(#arrow-selected)" : "url(#arrow-normal)"}));
  }
  for (const node of nodes) {
    const pos = positions.get(node.id);
    const carried = node.personal_columns.filter((column) => originKey(column.from) === selected);
    const counted = (lineage.counted_columns[node.id] || []).filter((column) => originKey(column.from) === selected);
    const findings = lineage.findings.filter((finding) => finding.node === node.id);
    const leak = findings.some((finding) => findingIsLeak(lineage, finding));
    const warning = findings.some((finding) => !findingIsLeak(lineage, finding));
    const selectedLeak = carried.some((column) => column.leak && tracedLeak(column));
    const selectedWarning = carried.some((column) => column.leak && !tracedLeak(column));
    const hasSelection = carried.length > 0 || counted.length > 0;
    const states = new Set();
    for (const column of carried) {
      if (column.leak) states.add(tracedLeak(column) ? "leak" : column.proven && column.masked ? "masked warning" : "flow warning");
      else if (!column.proven) states.add("not followed");
      else if (column.masked) states.add(node.ai_facing && !notFollowed.has(node.id) ? "masked safe" : "masked");
      else states.add("traced");
    }
    for (const column of counted) {
      if (carried.some((item) => item.output_key === column.output_key)) continue;
      if (!column.proven || notFollowed.has(node.id)) states.add("not followed");
      else states.add(node.ai_facing ? "counted safe" : "counted");
    }
    if (leak && !selectedLeak) states.add(hasSelection ? "other leak" : "leak");
    if (warning && !selectedWarning) states.add(hasSelection ? "other warning" : "flow warning");
    if (notFollowed.has(node.id)) states.add("not followed");
    if (!states.size) states.add(node.ai_facing ? "AI-facing" : node.kind);
    const lines = [];
    for (const state of states) {
      const last = lines.length - 1;
      if (last >= 0 && lines[last].length + state.length + 3 <= 21) lines[last] += ` · ${state}`;
      else lines.push(state);
    }
    const columnNames = [...new Set([...carried, ...counted].map((column) => column.column))].join(", ");
    const group = svgElement("g", {"data-node": node.id,
      class: `graph-node${leak ? " leak" : ""}${notFollowed.has(node.id) || warning ? " unknown" : ""}`});
    group.append(svgElement("rect", {x: pos.x, y: pos.y, width: 210,
      height: 58 + (lines.length - 1) * 16 + (columnNames ? 16 : 0), rx: 6}));
    const title = svgElement("title", {}, `${node.name}: ${[...states].join(" · ")}${columnNames ? ` · ${columnNames}` : ""}`);
    group.append(title);
    const nameLabel = svgElement("text", {x: pos.x + 10, y: pos.y + 25, class: "node-name"});
    group.append(nameLabel);
    lines.forEach((line, index) => group.append(svgElement("text", {x: pos.x + 10, y: pos.y + 47 + index * 16, class: "node-state state-label"}, line)));
    let columnLabel;
    if (columnNames) {
      columnLabel = svgElement("text", {x: pos.x + 10, y: pos.y + 47 + lines.length * 16, class: "node-state node-column"});
      group.append(columnLabel);
    }
    graph.append(group);
    fitLabel(nameLabel, node.name);
    if (columnLabel) fitLabel(columnLabel, columnNames);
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

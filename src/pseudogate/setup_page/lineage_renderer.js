"use strict";

const PseudogateLineageV1 = (() => {
const svgNS = "http://www.w3.org/2000/svg";
function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}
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

function prepare(data, format = "graph-v1") {
  if (!data || data.version !== 1 || !Array.isArray(data.nodes) || !Array.isArray(data.edges) ||
      !data.columns || typeof data.columns !== "object" || Array.isArray(data.columns) ||
      !Array.isArray(data.not_followed) || data.nodes.some((node) => !node || typeof node.id !== "string" ||
        typeof node.name !== "string" || !Array.isArray(node.personal_columns)) ||
      data.edges.some((edge) => !edge || typeof edge.from !== "string" || typeof edge.to !== "string") ||
      Object.values(data.columns).some((columns) => !Array.isArray(columns) || columns.some((column) =>
        !column || typeof column.column !== "string" || (column.from != null && !Array.isArray(column.from))))) {
    throw new Error("A version 1 lineage graph with columns is required.");
  }
  if (format === "setup") {
    if (!data.counted_columns || !data.findings || !data.incomplete) throw new Error("Invalid setup lineage.");
    return data;
  }
  if (format !== "graph-v1") throw new Error("Unsupported lineage format.");
  const findings = [];
  const nodes = data.nodes.map((node) => ({...node, is_model: node.kind === "model",
    personal_columns: node.personal_columns.map((column) => {
      const key = JSON.stringify([column.from.node, column.from.column]);
      const output = JSON.stringify([node.id, column.column]);
      const path = column.path || [];
      if (column.leak) findings.push({node: node.id, output_key: output, source_key: key,
        file: node.file, line: null});
      return {...column, output_key: output, from: {...column.from, key}, proven: false,
        edges: path.slice(1).map((id, index) => [path[index], id])};
    })}));
  return {...data, nodes, findings, counted_columns: {}, incomplete: []};
}

function select(data, nodeId, column, format = "graph-v1") {
  const lineage = prepare(data, format);
  const node = lineage.nodes.find((item) => item.id === nodeId);
  if (!node) return {status: "node-not-found", node: nodeId, column};
  if (column != null && !(lineage.columns[nodeId] || []).some((item) => item.column === column)) {
    return {status: "column-not-found", node: nodeId, column};
  }
  return {status: "selected", node: nodeId, column};
}

function render(data, {graph, foldButton = document.createElement("button"),
  paths = document.createElement("ul"), dependencies = document.createElement("ul"),
  selected = "", showFolded = false, format = "graph-v1", onSelect = null}) {
  graph.replaceChildren();
  paths.replaceChildren();
  dependencies.replaceChildren();
  foldButton.hidden = true;
  const lineage = prepare(data, format);
  const selectedColumn = selected && typeof selected === "object" ? selected : null;
  if (selectedColumn && select(lineage, selectedColumn.node, selectedColumn.column, format).status !== "selected") {
    throw new Error("The selected node or column is not in the lineage graph.");
  }
  const highlighted = new Set();
  const selectedColumns = new Map();
  if (selectedColumn?.column != null) {
    const links = [];
    for (const [node, columns] of Object.entries(lineage.columns)) {
      for (const column of columns) for (const parent of column.from || []) {
        links.push({from: JSON.stringify([parent.node, parent.column]),
          to: JSON.stringify([node, column.column]), edge: [parent.node, node]});
      }
    }
    const start = JSON.stringify([selectedColumn.node, selectedColumn.column]);
    const matched = new Set([start]);
    for (const [input, output] of [["from", "to"], ["to", "from"]]) {
      const reached = new Set([start]);
      const pending = [start];
      while (pending.length) {
        const current = pending.pop();
        for (const link of links) {
          if (link[input] !== current) continue;
          highlighted.add(JSON.stringify(link.edge));
          if (!reached.has(link[output])) { reached.add(link[output]); matched.add(link[output]); pending.push(link[output]); }
        }
      }
    }
    for (const key of matched) {
      const [node, column] = JSON.parse(key);
      if (!selectedColumns.has(node)) selectedColumns.set(node, new Set());
      selectedColumns.get(node).add(column);
    }
  }
  const notFollowed = new Set([...lineage.not_followed, ...lineage.incomplete].map((item) => item.node));
  const folded = new Set(lineage.nodes.filter((node) => node.is_model && !selectedColumns.has(node.id) && node.id !== selectedColumn?.node &&
    !node.personal_columns.length && !(lineage.counted_columns[node.id] || []).length && !notFollowed.has(node.id)).map((node) => node.id));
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
  for (const node of lineage.nodes) {
    const carried = [...node.personal_columns, ...(lineage.counted_columns[node.id] || [])];
    for (const column of carried) if (originKey(column.from) === selected) {
      for (const edge of column.edges) highlighted.add(JSON.stringify(edge));
    }
  }
  paths.replaceChildren();
  const names = new Map(lineage.nodes.map((node) => [node.id, node.name]));
  function addPath(node, column, state) {
    const route = column.proven ? column.path.map((id, index) => index === 0 ?
      `${names.get(id)}.${column.from.column}` : names.get(id)).join(" → ") : "path not followed";
    paths.append(element("li", `${node.name}.${column.column}: ${state} · ${route}`));
  }
  dependencies.replaceChildren();
  for (const edge of lineage.edges) {
    if (highlighted.has(JSON.stringify([edge.from, edge.to]))) {
      dependencies.append(element("li", `${names.get(edge.from)} → ${names.get(edge.to)}`));
    }
  }
  if (!dependencies.children.length) dependencies.append(element("li", selected ? "No traced dependencies." : "Choose a personal column."));
  if (selectedColumn) {
    if (selectedColumn.column == null) {
      paths.append(element("li", names.get(selectedColumn.node)));
    } else {
      for (const node of lineage.nodes) for (const column of selectedColumns.get(node.id) || []) {
        paths.append(element("li", `${node.name}.${column}`));
      }
    }
  } else if (selected) {
    for (const node of lineage.nodes) {
      const carried = node.personal_columns.filter((column) => originKey(column.from) === selected);
      const counted = (lineage.counted_columns[node.id] || []).filter((column) => originKey(column.from) === selected);
      for (const column of carried) {
        const finding = lineage.findings.find((f) => f.node === node.id && f.output_key === column.output_key &&
          f.source_key === selected);
        const location = finding?.line == null ? finding?.file : `${finding.file}:${finding.line}`;
        const state = finding ? (tracedLeak(column) ? `leak · ${location}` :
          `${column.proven ? "hashed or masked · traced" : "not followed"} · flow warning · ${location}`) :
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
    const columns = selectedColumn ? [...(selectedColumns.get(node.id) || [])] :
      [...new Set([...carried, ...counted].map((column) => column.column))];
    const columnNames = columns.join(", ");
    const group = svgElement("g", {"data-node": node.id,
      class: `graph-node${leak ? " leak" : ""}${notFollowed.has(node.id) || warning ? " unknown" : ""}${selectedColumn?.node === node.id ? " selected" : ""}`});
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
    if (onSelect && columnLabel) {
      let remaining = columnLabel.textContent;
      columnLabel.replaceChildren();
      for (const [index, column] of columns.entries()) {
        if (index && remaining.startsWith(", ")) {
          columnLabel.append(document.createTextNode(", "));
          remaining = remaining.slice(2);
        }
        const suffix = remaining.slice(column.length);
        if (!remaining.startsWith(column) || (suffix && suffix !== "…" && !suffix.startsWith(", "))) break;
        columnLabel.append(svgElement("tspan", {"data-column": column}, column));
        remaining = suffix;
      }
      if (remaining) columnLabel.append(document.createTextNode(remaining));
    }
    if (onSelect) group.addEventListener("click", (event) => onSelect({node: node.id,
      column: event.target.getAttribute("data-column") ??
        (event.target === columnLabel && columns.length === 1 ? columns[0] : null)}));
  }
}

return Object.freeze({version: 1, render, select, originKey, findingIsLeak});
})();

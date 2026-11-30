// entelia console: a client of the engine's management API (/api) and nothing else. What it
// shows follows /api/capabilities (processes only when a Runtime Manager is attached).
"use strict";

const state = { caps: null, token: localStorage.getItem("entelia.token") || "", timer: null };
const $ = (sel, root = document) => root.querySelector(sel);
const main = $("#main");

// ---- the API ---------------------------------------------------------------------------------
async function api(method, path, body) {
  const headers = { accept: "application/json" };
  if (state.token) headers.authorization = `Bearer ${state.token}`;
  if (body !== undefined) headers["content-type"] = "application/json";
  const res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await res.text();
  let value = text;
  try { value = text ? JSON.parse(text) : null; } catch (_) { /* text */ }
  if (!res.ok) {
    const message = value && value.error ? value.error : text || res.statusText;
    const err = new Error(`${res.status}: ${message}`);
    err.status = res.status;
    throw err;
  }
  return value;
}
const get = (path) => api("GET", path);
const post = (path, body) => api("POST", path, body === undefined ? {} : body);
const del = (path) => api("DELETE", path);

// ---- small helpers ---------------------------------------------------------------------------
function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
const badge = (word) => `<span class="badge ${esc(word)}">${esc(word)}</span>`;
const json = (v) => `<pre>${esc(JSON.stringify(v, null, 2))}</pre>`;
const enc = encodeURIComponent;
function when(t) {
  if (!t) return "";
  const d = new Date(t * 1000);
  return `<span title="${esc(d.toISOString())}">${esc(d.toLocaleString())}</span>`;
}
function table(columns, rows, empty = "Nothing here yet.") {
  if (!rows.length) return `<div class="table-wrap"><div class="empty">${esc(empty)}</div></div>`;
  const head = columns.map((c) => `<th${c.num ? ' class="num"' : ""}>${esc(c.label)}</th>`).join("");
  const body = rows.map((r) => `<tr>${columns.map((c) => `<td${c.num ? ' class="num"' : ""}>${c.cell(r)}</td>`).join("")}</tr>`).join("");
  return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function toast(message, bad = false) {
  const el = $("#toast");
  el.textContent = message;
  el.className = bad ? "toast bad" : "toast";
  el.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (el.hidden = true), bad ? 6000 : 2500);
}
async function act(fn, done) {
  try {
    const out = await fn();
    if (done) toast(done);
    await Promise.all([render(), refreshChrome()]);
    return out;
  } catch (e) {
    toast(e.message, true);
  }
}
function parseJson(text, fallback) {
  if (!text.trim()) return fallback;
  return JSON.parse(text);
}
function bind(root, handlers) {
  root.querySelectorAll("[data-do]").forEach((el) => {
    const [name, ...args] = el.dataset.do.split("|");
    const kind = el.tagName === "FORM" ? "submit" : "click";
    el.addEventListener(kind, (ev) => {
      ev.preventDefault();
      handlers[name] && handlers[name](el, ...args);
    });
  });
}
function reasons(row) {
  const parts = (row.reasons || []).map((r) => {
    if (r.kind === "answer") return `waits for an answer: ${esc(r.question)}`;
    if (r.kind === "join") return `waits for ${esc((r.children || []).join(", "))}`;
    if (r.kind === "sleep") return `sleeps until ${new Date(r.until * 1000).toLocaleTimeString()}`;
    if (r.kind === "fault") return `<span class="error-text">fault: ${esc(r.error)}</span>`;
    return esc(r.kind);
  });
  if (row.unresolved) parts.push(`<span class="error-text">unrunnable: ${esc(row.unresolved.join("; "))}</span>`);
  return parts.length ? `<div class="reason">${parts.join("<br>")}</div>` : "";
}

// ---- views -----------------------------------------------------------------------------------
const views = {};

views.overview = async () => {
  const [health, metrics, caps] = await Promise.all([get("/api/health"), get("/api/metrics?format=json"), get("/api/capabilities")]);
  const agents = metrics.agents || {};
  const invs = metrics.invocations || {};
  const card = (label, value) => `<div class="card"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`;
  return `
    <h1>Overview</h1>
    <p class="sub">${esc(caps.engine)} ${esc(caps.engine_version)} · protocol ${esc((caps.protocol || []).join(", "))} · store ${esc(caps.store)} · workspace ${esc(caps.workspace.provider)}</p>
    <div class="cards">
      ${card("Runs", metrics.runs)}
      ${card("Running steps", metrics.running_steps)}
      ${card("Workers", metrics.workers)}
      ${card("Suspended agents", agents.suspended || 0)}
      ${card("Succeeded agents", agents.succeeded || 0)}
      ${card("Unknown invocations", invs.indeterminate || 0)}
    </div>
    <div class="panel">
      <div class="row"><strong class="grow">Maintenance</strong>${badge(metrics.maintenance ? "on" : "off")}
      <button data-do="maintenance|${metrics.maintenance ? "off" : "on"}">${metrics.maintenance ? "Resume work" : "Pause new work"}</button></div>
      <p class="reason">In maintenance the engine hands out no new steps; running steps finish.</p>
    </div>
    <h2>Capabilities</h2>
    ${table([{ label: "Capability", cell: (r) => esc(r[0]) }, { label: "", cell: (r) => badge(r[1] ? "ok" : "off") }],
      Object.entries(caps.capabilities || {}))}
    <p class="reason">Engine started ${when(health.started)}.</p>`;
};
views.overview.handlers = {
  maintenance: (el, on) => act(() => post("/api/maintenance", { on: on === "on" }), on === "on" ? "Maintenance on" : "Maintenance off"),
};

views.runs = async () => {
  const [runs, agents] = await Promise.all([get("/api/runs"), get("/api/agents")]);
  const names = [...new Set(agents.filter((a) => a.lifecycle !== "disabled").map((a) => a.name))].sort();
  runs.sort((a, b) => String(b.id).localeCompare(String(a.id)));
  return `
    <h1>Runs</h1>
    <form class="panel" data-do="start">
      <div class="row">
        <label class="field grow">Agent<select name="agent">${names.map((n) => `<option>${esc(n)}</option>`).join("")}</select></label>
        <label class="field grow">Run id (optional)<input name="run" placeholder="generated"></label>
      </div>
      <label class="field">Input (JSON)<textarea name="input" placeholder="{}"></textarea></label>
      <button class="primary" ${names.length ? "" : "disabled"}>Start run</button>
      ${names.length ? "" : `<span class="reason">No agent is registered: start a worker.</span>`}
    </form>
    ${table([
      { label: "Run", cell: (r) => `<a href="#/runs/${enc(r.id)}">${esc(r.id)}</a>` },
      { label: "Agent", cell: (r) => `${esc(r.agent)} <span class="reason">${esc(r.version)}</span>` },
      { label: "View", cell: (r) => badge(r.view) + reasons(r) },
      { label: "Agents", num: true, cell: (r) => esc(r.agents) },
      { label: "Questions", num: true, cell: (r) => (r.questions ? `<span class="badge warn">${esc(r.questions)}</span>` : "") },
      { label: "State", cell: (r) => `<span class="mono">${esc(r.state)}</span> · step ${esc(r.step)}` },
    ], runs, "No runs yet.")}`;
};
views.runs.handlers = {
  start: (form) => act(async () => {
    const body = { agent: form.agent.value, input: parseJson(form.input.value, {}) };
    if (form.run.value.trim()) body.run = form.run.value.trim();
    const started = await post("/api/runs", body);
    location.hash = `#/runs/${enc(started.run)}`;
  }, "Run started"),
};

views.run = async (id) => {
  const [run, invs, artifacts, questions, history] = await Promise.all([
    get(`/api/runs/${enc(id)}`), get(`/api/runs/${enc(id)}/invocations`), get(`/api/artifacts?run=${enc(id)}`),
    get(`/api/questions?run=${enc(id)}`), get(`/api/runs/${enc(id)}/history`),
  ]);
  const tab = state.tab || "agents";
  const depth = (a) => (a.id.match(/\//g) || []).length;
  const tabs = ["agents", "invocations", "artifacts", "history", "files"]
    .map((t) => `<button data-do="tab|${t}" class="${t === tab ? "on" : ""}">${t[0].toUpperCase() + t.slice(1)}</button>`).join("");
  let body = "";
  if (tab === "agents") {
    body = table([
      { label: "Agent", cell: (a) => `<span style="padding-left:${depth(a) * 16}px">${esc(a.name || a.id)}</span><div class="reason mono">${esc(a.id)}</div>` },
      { label: "Type", cell: (a) => `${esc(a.agent)} <span class="reason">${esc(a.version)}</span>` },
      { label: "View", cell: (a) => badge(a.view) + reasons(a) },
      { label: "State", cell: (a) => `<span class="mono">${esc(a.state)}</span> · step ${esc(a.step)}` },
      { label: "Result", cell: (a) => (a.result === null || a.result === undefined ? "" : `<code>${esc(JSON.stringify(a.result)).slice(0, 200)}</code>`) },
      { label: "", cell: (a) => a.status === "succeeded" || a.status === "terminated" ? "" : `<div class="actions">
          ${(a.reasons || []).some((r) => r.kind === "fault" || r.kind === "stopped") ? `<button data-do="signal|${esc(a.id)}|CONT">Continue</button>` : `<button data-do="signal|${esc(a.id)}|STOP">Stop</button>`}
          <button class="danger" data-do="signal|${esc(a.id)}|TERM">Terminate</button>
          <button data-do="message|${esc(a.id)}">Message</button></div>` },
    ], run.tree || []);
  } else if (tab === "invocations") {
    body = invocationsTable(invs);
  } else if (tab === "artifacts") {
    body = table([
      { label: "Kind", cell: (r) => esc(r.kind) },
      { label: "Agent", cell: (r) => `<span class="mono">${esc(r.agent)}</span>` },
      { label: "Digest", cell: (r) => `<a href="#" data-do="artifact|${esc(r.sha256)}" class="mono">${esc(String(r.sha256).slice(0, 16))}…</a>` },
    ], artifacts, "No artifact was published.") + `<div id="artifact-view"></div>`;
  } else if (tab === "history") {
    body = table([
      { label: "Agent", cell: (h) => `<span class="mono">${esc(h.agent)}</span>` },
      { label: "Rev", num: true, cell: (h) => esc(h.revision) },
      { label: "Kind", cell: (h) => esc(h.kind) },
      { label: "Detail", cell: (h) => (h.detail ? `<code>${esc(JSON.stringify(h.detail))}</code>` : "") },
    ], history);
  } else if (tab === "files") {
    body = run.workspace ? await filesView(run.workspace) : `<div class="empty">This run has no workspace.</div>`;
  }
  return `
    <h1>Run <span class="mono">${esc(run.id)}</span> ${badge(run.view)}</h1>
    <p class="sub">${esc(run.agent)} ${esc(run.version)}${run.workspace ? ` · workspace <a href="#/workspaces/${enc(run.workspace)}">${esc(run.workspace)}</a>` : ""}</p>
    ${questions.length ? `<h2>Questions</h2>${questions.map(questionForm).join("")}` : ""}
    ${run.result !== null && run.result !== undefined ? `<h2>Result</h2>${json(run.result)}` : ""}
    <div class="tabs">${tabs}</div>
    ${body}
    <h2>Input</h2>${json(run.input || {})}`;
};
views.run.handlers = {
  tab: (el, t) => { state.tab = t; render(); },
  signal: (el, agent, signal) => act(() => post(`/api/runs/${enc(currentRoute()[1])}/signals`, { agent, signal }), `${signal} sent`),
  message: (el, agent) => {
    const text = prompt("Message (JSON or text)");
    if (text === null) return;
    let message = text;
    try { message = JSON.parse(text); } catch (_) { /* text */ }
    act(() => post(`/api/runs/${enc(currentRoute()[1])}/signals`, { agent, signal: "USR", message }), "Message sent");
  },
  artifact: async (el, sha) => {
    try {
      const res = await fetch(`/api/artifacts/${sha}`, { headers: state.token ? { authorization: `Bearer ${state.token}` } : {} });
      const text = await res.text();
      let shown = text;
      try { shown = JSON.stringify(JSON.parse(text), null, 2); } catch (_) { /* raw */ }
      $("#artifact-view").innerHTML = `<h2>Artifact ${esc(sha.slice(0, 16))}…</h2><pre>${esc(shown)}</pre>`;
    } catch (e) { toast(e.message, true); }
  },
  answer: answerHandler,
  resolve: resolveHandler,
  file: fileHandler,
};

function questionForm(q) {
  const schema = q.schema && Object.keys(q.schema).length ? `<code>${esc(JSON.stringify(q.schema))}</code>` : "any JSON";
  return `<form class="panel" data-do="answer|${esc(q.question_id)}">
    <div><strong>${esc(q.question)}</strong></div>
    <p class="reason">${esc(q.agent)} · answer: ${schema}${q.default !== null && q.default !== undefined ? ` · default <code>${esc(JSON.stringify(q.default))}</code>` : ""}</p>
    <div class="row"><input class="grow" name="answer" placeholder="JSON, e.g. 10 or &quot;yes&quot;" aria-label="Answer"><button class="primary">Answer</button></div>
  </form>`;
}
function answerHandler(form, questionId) {
  let value = form.answer.value;
  try { value = JSON.parse(value); } catch (_) { /* a plain string */ }
  return act(() => post(`/api/questions/${questionId}/answer`, { answer: value }), "Answered");
}

function invocationsTable(invs) {
  return table([
    { label: "Invocation", cell: (i) => `<span class="mono">${esc(i.id)}</span><div class="reason mono">${esc(i.key)}</div>` },
    { label: "Effect", cell: (i) => `${esc(i.effect)} <span class="reason">${esc(i.version)}</span>` },
    { label: "Policy", cell: (i) => esc((i.policy || {}).kind) },
    { label: "Status", cell: (i) => badge(i.status) + (i.error ? `<div class="error-text">${esc(i.error.message || JSON.stringify(i.error))}</div>` : "") },
    { label: "Run", cell: (i) => `<a href="#/runs/${enc(i.run)}">${esc(i.run)}</a><div class="reason mono">${esc(i.agent)}</div>` },
    { label: "", cell: (i) => (i.status === "indeterminate" || i.status === "sent" ? `<div class="actions">
        <button data-do="resolve|${esc(i.id)}|completed">It ran…</button>
        <button data-do="resolve|${esc(i.id)}|failed">It did not run</button>
        <button data-do="resolve|${esc(i.id)}|replay">Send again</button></div>` : "") },
  ], invs, "No invocations.");
}
function resolveHandler(el, id, outcome) {
  let body = { outcome };
  if (outcome === "completed") {
    const text = prompt("The result it produced (JSON)", "null");
    if (text === null) return;
    try { body.result = JSON.parse(text); } catch (e) { toast("The result is not JSON", true); return; }
  } else if (!confirm(outcome === "replay" ? "Send the invocation again? Only if it surely did not run." : "Mark the invocation as not run (failed)?")) {
    return;
  }
  return act(() => post(`/api/invocations/${id}/resolve`, body), "Resolved");
}

views.questions = async () => {
  const questions = await get("/api/questions");
  return `<h1>Questions</h1><p class="sub">Agents that wait for a person.</p>
    ${questions.length ? questions.map((q) => `<div class="reason">run <a href="#/runs/${enc(q.run)}">${esc(q.run)}</a></div>${questionForm(q)}`).join("") : `<div class="panel empty">No open question.</div>`}`;
};
views.questions.handlers = { answer: answerHandler };

views.invocations = async () => {
  const filter = state.invFilter || "indeterminate";
  const invs = await get(`/api/invocations${filter === "all" ? "" : `?status=${filter}`}`);
  const choices = ["indeterminate", "sent", "failed", "completed", "all"]
    .map((s) => `<button data-do="filter|${s}" class="${s === filter ? "on" : ""}">${s}</button>`).join("");
  return `<h1>Invocations</h1>
    <p class="sub">An unknown (indeterminate) invocation may have run: a non-repeatable effect blocks its step until you settle it.</p>
    <div class="tabs">${choices}</div>${invocationsTable(invs)}`;
};
views.invocations.handlers = { filter: (el, s) => { state.invFilter = s; render(); }, resolve: resolveHandler };

views.registry = async () => {
  const [agents, effects] = await Promise.all([get("/api/agents"), get("/api/effects")]);
  const lifecycle = (kind, d) => `<div class="actions">${["active", "deprecated", "disabled"].filter((s) => s !== d.lifecycle)
    .map((s) => `<button data-do="lifecycle|${kind}|${esc(d.name)}|${esc(d.version)}|${s}">${s === "active" ? "Activate" : s === "deprecated" ? "Deprecate" : "Disable"}</button>`).join("")}</div>`;
  return `<h1>Registry</h1>
    <h2>Agents</h2>
    ${table([
      { label: "Agent", cell: (a) => `<strong>${esc(a.name)}</strong> <span class="reason">${esc(a.version)}</span><div class="reason">${esc(a.description)}</div>` },
      { label: "Status", cell: (a) => `${badge(a.lifecycle)} ${badge(a.live ? "live" : "offline")} ${a.runnable ? "" : badge("unrunnable")}` },
      { label: "Requires", cell: (a) => (a.requirements || []).map((r) => `<div class="mono">${esc(r.effect)} ${esc(r.range)} → ${r.version ? esc(r.version) : `<span class="error-text">${esc(r.problem || "missing")}</span>`}</div>`).join("") },
      { label: "States", cell: (a) => `<span class="mono">${esc((a.states || []).join(" → "))}</span>` },
      { label: "", cell: (a) => lifecycle("agent", a) },
    ], agents, "No agent is registered.")}
    <h2>Effects</h2>
    ${table([
      { label: "Effect", cell: (e) => `<strong>${esc(e.name)}</strong> <span class="reason">${esc(e.version)}</span><div class="reason">${esc(e.description)}</div>` },
      { label: "Policy", cell: (e) => esc((e.policy || {}).kind) },
      { label: "Workspace", cell: (e) => esc(e.workspace) },
      { label: "Status", cell: (e) => `${badge(e.lifecycle)} ${badge(e.live ? "live" : "offline")} <span class="reason">${esc(e.implementations || 0)} worker(s)</span>` },
      { label: "", cell: (e) => lifecycle("effect", e) },
    ], effects, "No effect is registered.")}`;
};
views.registry.handlers = {
  lifecycle: (el, kind, name, version, s) => act(() => post(`/api/definitions/${kind}/${enc(name)}/${enc(version)}/lifecycle`, { state: s }), `${name} ${version}: ${s}`),
};

views.workers = async () => {
  const workers = await get("/api/workers");
  return `<h1>Workers</h1><p class="sub">Live sessions: what each worker registered and how agents reach its effects.</p>
    ${table([
      { label: "Worker", cell: (w) => `<strong>${esc(w.worker_id)}</strong><div class="reason">${esc(w.language)} · ${esc(w.sdk)} · ${esc(w.principal)}</div>` },
      { label: "Agents", cell: (w) => (w.agents || []).map((a) => `<div class="mono">${esc(a)}</div>`).join("") },
      { label: "Effects", cell: (w) => (w.effects || []).map((a) => `<div class="mono">${esc(a)}</div>`).join("") },
      { label: "Data plane", cell: (w) => (w.connectivity ? `<span class="mono">${esc(w.connectivity.url || w.connectivity.path)}</span>` : "") },
      { label: "Beat", num: true, cell: (w) => `${Number(w.last_beat_seconds || 0).toFixed(1)}s` },
      { label: "Running", num: true, cell: (w) => esc(w.running) },
      { label: "", cell: (w) => `<button class="danger" data-do="disconnect|${esc(w.session_id)}">Disconnect</button>` },
    ], workers, "No worker is connected.")}`;
};
views.workers.handlers = {
  disconnect: (el, id) => confirm("Disconnect this worker? Its running steps are given to another worker.") && act(() => del(`/api/workers/${id}`), "Disconnected"),
};

async function filesView(ws) {
  const files = await get(`/api/workspaces/${enc(ws)}/files`);
  const open = state.file && state.file.ws === ws ? state.file : null;
  let content = `<div class="empty">Choose a file.</div>`;
  if (open) {
    try {
      const text = await api("GET", `/api/workspaces/${enc(ws)}/file?path=${enc(open.path)}`);
      content = `<h2 class="mono">${esc(open.path)}</h2><pre>${esc(typeof text === "string" ? text : JSON.stringify(text, null, 2))}</pre>`;
    } catch (e) { content = `<div class="error-text">${esc(e.message)}</div>`; }
  }
  return `<div class="split"><div class="panel list">${files.length ? files.map((f) => `<a href="#" class="mono ${open && open.path === f ? "on" : ""}" data-do="file|${esc(ws)}|${esc(f)}">${esc(f)}</a>`).join("") : `<div class="empty">No files.</div>`}</div>
    <div>${content}</div></div>`;
}
function fileHandler(el, ws, path) { state.file = { ws, path }; render(); }

views.workspaces = async (id) => {
  const workspaces = await get("/api/workspaces");
  if (id) {
    return `<h1>Workspace <span class="mono">${esc(id)}</span></h1>${await filesView(id)}`;
  }
  return `<h1>Workspaces</h1>${table([
    { label: "Workspace", cell: (w) => `<a href="#/workspaces/${enc(w.id)}" class="mono">${esc(w.id)}</a>` },
    { label: "Owner", cell: (w) => (w.owner ? `<a href="#/runs/${enc(w.owner)}">${esc(w.owner)}</a>` : "") },
    { label: "Provider", cell: (w) => esc(w.provider) },
    { label: "Grants", num: true, cell: (w) => esc((w.grants || []).length) },
    { label: "Created", cell: (w) => when(w.created) },
  ], workspaces, "No workspaces.")}`;
};
views.workspaces.handlers = { file: fileHandler };

views.processes = async () => {
  const caps = state.caps || (await get("/api/capabilities"));
  if (!caps.capabilities.process_management) {
    return `<h1>Processes</h1><div class="panel empty">No Runtime Manager is attached: processes are managed by your deployment (Kubernetes, systemd, …).</div>`;
  }
  const procs = await get("/api/runtime/processes");
  const open = state.logs;
  let logs = "";
  if (open) {
    try {
      const got = await get(`/api/runtime/processes/${enc(open)}/logs`);
      logs = `<h2>Logs of ${esc(open)}</h2><pre>${esc((got.lines || []).join(""))}</pre>`;
    } catch (e) { logs = `<div class="error-text">${esc(e.message)}</div>`; }
  }
  return `<h1>Processes</h1><p class="sub">Supervised by the Runtime Manager at <span class="mono">${esc(caps.runtime)}</span>.</p>
    ${table([
      { label: "Process", cell: (p) => `<strong>${esc(p.name)}</strong> <span class="reason">${esc(p.kind)}</span><div class="reason mono">${esc(p.command)}</div>` },
      { label: "Status", cell: (p) => badge(p.status) },
      { label: "PID", num: true, cell: (p) => esc(p.pid ?? "") },
      { label: "Restarts", num: true, cell: (p) => esc(p.restarts) },
      { label: "Started", cell: (p) => when(p.started) },
      { label: "", cell: (p) => `<div class="actions">
          ${p.status === "running" ? `<button data-do="proc|${esc(p.name)}|restart">Restart</button><button class="danger" data-do="proc|${esc(p.name)}|stop">Stop</button>` : `<button data-do="proc|${esc(p.name)}|start">Start</button>`}
          <button data-do="logs|${esc(p.name)}">Logs</button></div>` },
    ], procs)}${logs}`;
};
views.processes.handlers = {
  proc: (el, name, action) => (action !== "stop" || name !== "engine" || confirm("Stop the engine? The console loses its connection.")) && act(() => post(`/api/runtime/processes/${enc(name)}/${action}`), `${name}: ${action}`),
  logs: (el, name) => { state.logs = name; render(); },
};

views.settings = async () => {
  let tokens = null;
  try { tokens = await get("/api/auth/tokens"); } catch (_) { /* not an admin */ }
  return `<h1>Settings</h1>
    <form class="panel" data-do="token">
      <label class="field">API token (kept in this browser)<input name="token" type="password" value="${esc(state.token)}" autocomplete="off"></label>
      <div class="row"><button class="primary">Save</button><button type="button" data-do="forget">Forget</button></div>
      <p class="reason">With no token, an engine that has none configured serves loopback callers as the operator.</p>
    </form>
    ${tokens === null ? "" : `<h2>Tokens</h2>
      <form class="panel" data-do="addToken"><div class="row">
        <input name="name" placeholder="name" class="grow" required aria-label="Token name">
        <select name="scope" aria-label="Scope"><option>read</option><option>control</option><option>admin</option><option value="worker">worker</option></select>
        <input name="prefix" placeholder="run prefix (optional)" aria-label="Run prefix">
        <button class="primary">Create</button></div><div id="new-token"></div></form>
      ${table([
        { label: "Name", cell: (t) => esc(t.name) },
        { label: "Scopes", cell: (t) => esc((t.scopes || []).join(", ")) + (t.worker ? " worker" : "") },
        { label: "Prefix", cell: (t) => esc(t.prefix || "") },
        { label: "Status", cell: (t) => badge(t.revoked ? "revoked" : "active") },
        { label: "", cell: (t) => (t.revoked ? "" : `<button class="danger" data-do="revoke|${esc(t.name)}">Revoke</button>`) },
      ], tokens, "No tokens: the engine serves loopback callers only.")}`}`;
};
views.settings.handlers = {
  token: (form) => { state.token = form.token.value.trim(); localStorage.setItem("entelia.token", state.token); toast("Saved"); refreshChrome(); render(); },
  forget: () => { state.token = ""; localStorage.removeItem("entelia.token"); toast("Forgotten"); refreshChrome(); render(); },
  addToken: async (form) => {
    try {
      const worker = form.scope.value === "worker";
      const body = { name: form.name.value, scopes: worker ? [] : [form.scope.value], worker };
      if (form.prefix.value.trim()) body.prefix = form.prefix.value.trim();
      const made = await post("/api/auth/tokens", body);
      await render();
      $("#new-token").innerHTML = `<p>Copy it now; it is not shown again:</p><pre>${esc(made.token)}</pre>`;
    } catch (e) { toast(e.message, true); }
  },
  revoke: (el, name) => confirm(`Revoke ${name}?`) && act(() => del(`/api/auth/tokens/${enc(name)}`), "Revoked"),
};

// ---- routing and refresh ---------------------------------------------------------------------
function currentRoute() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  return parts[0] ? parts : ["overview"];
}

let rendering = false;
let again = false;
async function render() {
  if (rendering) {
    again = true; // a navigation during a render: render once more when this one ends
    return;
  }
  rendering = true;
  again = false;
  const [route, arg] = currentRoute();
  const name = route === "runs" && arg ? "run" : route;
  const view = views[name] || views.overview;
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.route === route || (route === "overview" && a.dataset.route === "overview")));
  const typing = document.activeElement && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName);
  try {
    if (!(typing && render.auto)) {
      const html = await view(arg);
      main.innerHTML = html;
      bind(main, view.handlers || {});
    }
  } catch (e) {
    main.innerHTML = `<h1>${esc(name)}</h1><div class="panel error-text">${esc(e.message)}</div>${e.status === 401 || e.status === 403 ? `<p><a href="#/settings">Set an API token</a></p>` : ""}`;
  } finally {
    rendering = false;
  }
  if (again) {
    render.auto = false;
    await render();
  }
}

async function refreshChrome() {
  $("#who").textContent = state.token ? "token: set" : "token: none";
  try {
    state.caps = await get("/api/capabilities");
    $("#engine-line").textContent = `${state.caps.engine} ${state.caps.engine_version} · ${state.caps.store} · ${state.caps.workspace.provider}`;
    $("#nav-processes").hidden = !state.caps.capabilities.process_management;
    const [questions, metrics] = await Promise.all([get("/api/questions"), get("/api/metrics?format=json")]);
    $("#question-count").textContent = questions.length || "";
    $("#unknown-count").textContent = (metrics.invocations || {}).indeterminate || "";
    $("#maintenance-badge").hidden = !metrics.maintenance;
  } catch (e) {
    $("#engine-line").textContent = `engine: ${e.message}`;
  }
}

window.addEventListener("hashchange", () => { state.tab = state.tab && currentRoute()[0] === "runs" ? state.tab : undefined; state.logs = undefined; render(); });
refreshChrome().then(render);
state.timer = setInterval(() => { render.auto = true; refreshChrome(); render().finally(() => (render.auto = false)); }, 3000);

// The dashboard: checks, the stack's services, start/stop, the console, settings, output.
'use strict';

const $ = (sel) => document.querySelector(sel);
const output = $('#output');
let current = null;
let checks = null;

function line(text) {
  output.textContent += `${text}\n`;
  output.scrollTop = output.scrollHeight;
}

function pill(ok, label, title) {
  const span = document.createElement('span');
  span.className = `pill ${ok ? 'ok' : 'bad'}`;
  span.textContent = label;
  if (title) span.title = title;
  return span;
}

function renderChecks() {
  const box = $('#checks');
  box.replaceChildren();
  const d = checks.docker;
  box.append(pill(d.ok, d.ok ? `Docker ${d.docker}` : d.why, d.detail));
  if (d.ok) box.append(pill(checks.image, checks.image ? current.image : `no image ${current.image}`));
  const l = checks.local;
  box.append(pill(l.ok, l.ok ? `Local entelia ${l.version}` : 'Local: not installed', l.why));
}

function renderMode() {
  document.querySelectorAll('[data-mode]').forEach((b) => b.setAttribute('aria-checked', String(b.dataset.mode === current.mode)));
  const docker = current.mode === 'docker';
  $('#mode-note').textContent = docker
    ? 'The Compose stack: API, workers and console on PostgreSQL and S3 (SeaweedFS), in Docker.'
    : 'A server and the console from a Python environment, on SQLite and a local folder.';
  const setup = $('#setup');
  if (docker) {
    const verb = checks && checks.source ? 'Build' : 'Pull';
    setup.textContent = checks && checks.image ? `${verb} image again` : `${verb} image`;
    setup.hidden = false;
  } else {
    setup.textContent = checks && checks.local.ok ? 'Reinstall' : 'Install entelia';
    setup.hidden = false;
  }
}

function renderServices(found) {
  const body = $('#services tbody');
  body.replaceChildren();
  const rows = found.services || [];
  if (!rows.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 4;
    td.className = 'empty';
    td.textContent = found.ok === false && found.why ? found.why : 'Not running';
    tr.append(td);
    body.append(tr);
    return;
  }
  for (const s of rows) {
    const tr = document.createElement('tr');
    const finished = s.state === 'exited' && s.exitCode === 0; // a one-shot job that did its work
    const state = finished ? 'done' : s.health ? `${s.state} (${s.health})` : s.state;
    const good = s.state === 'running' && (!s.health || s.health === 'healthy');
    const cells = [s.service, null, s.ports.join(', ') || '-'];
    cells.forEach((value, i) => {
      const td = document.createElement('td');
      if (i === 1) td.append(pill(good || finished, state));
      else td.textContent = value;
      tr.append(td);
    });
    const td = document.createElement('td');
    if (current.mode === 'docker') {
      const b = document.createElement('button');
      b.className = 'small';
      b.textContent = 'Logs';
      b.addEventListener('click', async () => line(await window.entelia.logs(s.service)));
      td.append(b);
    }
    tr.append(td);
    body.append(tr);
  }
}

async function refresh() {
  renderServices(await window.entelia.status());
}

function fillForm() {
  const form = $('#settings');
  for (const input of form.querySelectorAll('input')) input.value = current[input.name] ?? '';
}

async function busy(button, work) {
  button.disabled = true;
  try {
    return await work();
  } finally {
    button.disabled = false;
    await refresh();
  }
}

async function main() {
  window.entelia.onLine(line);
  current = await window.entelia.settings();
  fillForm();
  checks = await window.entelia.check();
  renderChecks();
  renderMode();
  await refresh();
  document.querySelectorAll('[data-mode]').forEach((b) => b.addEventListener('click', async () => {
    current = await window.entelia.save({ mode: b.dataset.mode });
    renderMode();
    await refresh();
  }));
  $('#start').addEventListener('click', (e) => busy(e.target, async () => line(`start: exit ${await window.entelia.start()}`)));
  $('#stop').addEventListener('click', (e) => busy(e.target, async () => line(`stop: exit ${await window.entelia.stop(false)}`)));
  $('#open-console').addEventListener('click', () => window.entelia.console());
  $('#setup').addEventListener('click', (e) => busy(e.target, async () => {
    const code = current.mode === 'docker' ? await window.entelia.image() : await window.entelia.install();
    line(`${e.target.textContent}: exit ${code}`);
    checks = await window.entelia.check();
    renderChecks();
    renderMode();
  }));
  $('#clear').addEventListener('click', () => { output.textContent = ''; });
  $('#settings').addEventListener('submit', async (e) => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    for (const k of ['workers', 'apiPort', 'consolePort']) data[k] = Number(data[k]);
    current = await window.entelia.save(data);
    fillForm();
    line('settings saved');
  });
  setInterval(refresh, 3000);
  // after two frames the last update is on screen (what a smoke capture sees)
  requestAnimationFrame(() => requestAnimationFrame(() => window.entelia.rendered()));
}

main();

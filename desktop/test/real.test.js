// entelia Desktop against the real things: the Compose stack in Docker, and a private Python
// environment installed from the entelia GitHub release. Skipped without Docker and the images,
// or without python3 and the network.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const settings = require('../src/settings');
const stack = require('../src/stack');

const where = stack.resources(null);

function freePort() {
  return new Promise((resolve) => {
    const server = net.createServer().listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

async function until(check, timeoutMs = 120000) {
  const end = Date.now() + timeoutMs;
  for (;;) {
    try {
      const found = await check();
      if (found) return found;
    } catch { /* not yet */ }
    if (Date.now() > end) throw new Error('the condition was not reached');
    await new Promise((r) => setTimeout(r, 500));
  }
}

const imagesPresent = () => ['entelia:local', 'postgres:16-alpine', 'chrislusf/seaweedfs:4.55'].every((image) => {
  try { execFileSync('docker', ['image', 'inspect', image], { stdio: 'ignore' }); return true; } catch { return false; }
});

test('the Docker stack starts, is healthy, serves the console with the token, and stops', { timeout: 600000 }, async (t) => {
  if (!(await stack.checkDocker()).ok || !imagesPresent()) return t.skip('Docker or the images are not available');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'entelia-desktop-'));
  const s = { ...settings.load(dir), image: 'entelia:local', apiPort: await freePort(), consolePort: await freePort(), project: `entelia-desktop-test-${process.pid}` };
  const lines = [];
  try {
    assert.equal(await stack.up(s, where, (l) => lines.push(l)), 0, lines.join('\n'));
    const found = await stack.status(s, where);
    const byService = Object.fromEntries(found.services.map((r) => [r.service, r]));
    for (const name of ['api', 'workers', 'console', 'postgres', 'seaweedfs']) assert.equal(byService[name].state, 'running', name);
    assert.equal(byService.api.health, 'healthy');
    assert.deepEqual(byService.api.ports, [s.apiPort]);
    assert.equal((await fetch(`http://127.0.0.1:${s.consolePort}/api/runs`)).status, 401);
    // opening the console with the token sets its cookie and redirects (a browser keeps both)
    const page = await fetch(stack.consoleUrl(s), { redirect: 'manual' });
    assert.ok([302, 303, 307].includes(page.status), String(page.status));
    const cookie = page.headers.get('set-cookie') || '';
    assert.ok(cookie, 'no cookie');
    const runs = await fetch(`http://127.0.0.1:${s.consolePort}/api/runs`, { headers: { cookie: cookie.split(';')[0] } });
    assert.equal(runs.status, 200);
    assert.match(await stack.logs(s, where, 'api'), /entelia \S+ serving on http:\/\/0\.0\.0\.0:8080 with a bearer token; store PostgresStore, workspace S3Workspace/);
  } finally {
    await stack.down(s, where, { volumes: true });
  }
  assert.deepEqual((await stack.status(s, where)).services, []);
});

test('Install makes a private environment from the GitHub release, and the local mode runs it', { timeout: 600000 }, async (t) => {
  try { execFileSync(stack.SYSTEM_PYTHON, ['--version'], { stdio: 'ignore' }); } catch { return t.skip(`${stack.SYSTEM_PYTHON} is not available`); }
  const s0 = settings.DEFAULTS;
  const url = stack.wheels(s0.release)[0].split(' @ ')[1];
  const head = await fetch(url, { method: 'HEAD', redirect: 'follow' }).catch(() => null);
  if (!head || !head.ok) return t.skip(`the release is not reachable: ${url}`);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'entelia-desktop-'));
  const s = { ...settings.load(dir), mode: 'local', apiPort: await freePort(), consolePort: await freePort() };
  const lines = [];
  assert.equal(await stack.install(s, dir, (l) => lines.push(l)), 0, lines.slice(-20).join('\n'));
  const found = await stack.checkLocal(s, dir);
  assert.equal(found.ok, true, found.why);
  assert.equal(found.version, s.release);
  try {
    stack.startLocal(s, where, dir, (l) => lines.push(l));
    await until(async () => (await fetch(`http://127.0.0.1:${s.apiPort}/health`)).ok);
    const headers = { authorization: `Bearer ${s.token}` };
    await until(async () => (await fetch(`http://127.0.0.1:${s.consolePort}/api/health`, { headers })).ok);
    const registry = await (await fetch(`http://127.0.0.1:${s.consolePort}/api/registry`, { headers })).json();
    assert.ok(JSON.stringify(registry).includes('survey'));
    assert.deepEqual(stack.localStatus().map((p) => [p.service, p.state]), [['api', 'running'], ['console', 'running']]);
  } finally {
    stack.stopLocal();
  }
});

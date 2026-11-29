// entelia Desktop's core, without Docker or Python: settings, the Compose environment, status
// parsing, release wheels, the local configuration.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const yaml = require('js-yaml');
const settings = require('../src/settings');
const stack = require('../src/stack');

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'entelia-desktop-'));

test('the token is made once, kept private, and never handed to the window', () => {
  const dir = tmp();
  const first = settings.load(dir);
  assert.match(first.token, /^[0-9a-f]{64}$/);
  assert.equal(settings.load(dir).token, first.token);
  if (process.platform !== 'win32') { // Windows keeps access in ACLs, not mode bits
    assert.equal(fs.statSync(path.join(dir, 'settings.json')).mode & 0o777, 0o600);
  }
  const shown = settings.visible(first);
  assert.equal('token' in shown, false);
  assert.equal(shown.hasToken, true);
  settings.save(dir, { ...first, workers: 3, evil: 'x' });
  const saved = JSON.parse(fs.readFileSync(path.join(dir, 'settings.json'), 'utf8'));
  assert.equal(saved.workers, 3);
  assert.equal('evil' in saved, false);
});

test('the Compose environment carries the settings and the bundled defaults', () => {
  const where = stack.resources(null);
  const s = { ...settings.DEFAULTS, token: 't', workers: 2, apiPort: 9001, consolePort: 9002 };
  const env = stack.composeEnv(s, where);
  assert.equal(env.ENTELIA_TOKEN, 't');
  assert.equal(env.ENTELIA_WORKERS, '2');
  assert.equal(env.ENTELIA_PORT, '9001');
  assert.equal(env.ENTELIA_APP, where.examples);
  assert.equal(env.ENTELIA_APP_NAME, 'examples');
  assert.equal(env.ENTELIA_CONFIG_FILE, path.join(where.compose, 'entelia.yaml'));
  assert.ok(fs.existsSync(path.join(where.compose, 'compose.yaml')));
});

test('compose status is read in both of its formats', () => {
  const row = { Service: 'api', Name: 'p-api-1', State: 'running', Health: 'healthy',
    Publishers: [{ PublishedPort: 8080 }, { PublishedPort: 8080 }, { PublishedPort: 0 }], ExitCode: 0 };
  const lines = `${JSON.stringify(row)}\n${JSON.stringify({ ...row, Service: 'bucket', State: 'exited', Health: '', Publishers: [] })}\n`;
  const parsed = stack.parseStatus(lines);
  assert.deepEqual(parsed[0], { service: 'api', name: 'p-api-1', state: 'running', health: 'healthy', ports: [8080], exitCode: 0 });
  assert.equal(parsed[1].state, 'exited');
  assert.deepEqual(stack.parseStatus(JSON.stringify([row])).map((r) => r.service), ['api']);
  assert.deepEqual(stack.parseStatus(''), []);
});

test('the private environment installs a release from GitHub or from a wheel folder', () => {
  assert.deepEqual(stack.wheels('0.0.2'), [
    'entelia[console] @ https://github.com/kimGreg/entelia/releases/download/v0.0.2/entelia-0.0.2-py3-none-any.whl',
  ]);
  const local = pathToFileURL(path.join('/w', 'entelia-0.0.2-py3-none-any.whl')).href;
  assert.deepEqual(stack.wheels('0.0.2', '/w'), [`entelia[console] @ ${local}`]);
});

test('the local configuration keeps the agents and puts the store and files in the app folder', () => {
  const dir = tmp();
  const out = stack.localConfig({ ...settings.DEFAULTS }, stack.resources(null), dir);
  const data = yaml.load(fs.readFileSync(out, 'utf8'));
  assert.deepEqual(data.store, { provider: 'sqlite', path: path.join(dir, 'local', 'entelia.db') });
  assert.deepEqual(data.workspace, { provider: 'local', root: path.join(dir, 'local', 'workspaces') });
  assert.deepEqual(Object.keys(data.agents).sort(), ['inspect', 'survey']);
});

test('the private environment is laid out for this platform', () => {
  const python = stack.envPython(path.join('x', 'runtime'));
  if (process.platform === 'win32') {
    assert.equal(python, path.join('x', 'runtime', 'Scripts', 'python.exe'));
    assert.equal(stack.SYSTEM_PYTHON, 'python');
  } else {
    assert.equal(python, path.join('x', 'runtime', 'bin', 'python'));
    assert.equal(stack.SYSTEM_PYTHON, 'python3');
  }
});

// How entelia Desktop runs entelia: the Compose stack through the docker CLI, or a server and a
// console from a Python environment (local mode). Plain Node, no Electron: the window calls it
// through IPC, and the tests call it directly against a real Docker and Python.
'use strict';

const { spawn, execFile } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const yaml = require('js-yaml');

const WINDOWS = process.platform === 'win32';
// the interpreter that makes the private environment, and where an environment keeps its own
const SYSTEM_PYTHON = WINDOWS ? 'python' : 'python3';
const envPython = (dir) => (WINDOWS ? path.join(dir, 'Scripts', 'python.exe') : path.join(dir, 'bin', 'python'));

const SERVICES = ['api', 'workers', 'console', 'postgres', 'seaweedfs'];

function run(command, args, { env, cwd, timeout = 120000 } = {}) {
  return new Promise((resolve) => {
    execFile(command, args, { env, cwd, timeout, maxBuffer: 32 * 1024 * 1024 }, (error, stdout, stderr) => {
      resolve({ code: error ? (typeof error.code === 'number' ? error.code : 1) : 0, stdout, stderr });
    });
  });
}

// Run a command and hand its output to `onLine` line by line; resolves with the exit code.
function stream(command, args, { env, cwd, onLine = () => {} } = {}) {
  return new Promise((resolve) => {
    const child = spawn(command, args, { env, cwd });
    const feed = (chunk) => String(chunk).split(/\r?\n/).filter(Boolean).forEach(onLine);
    child.stdout.on('data', feed);
    child.stderr.on('data', feed);
    child.on('error', (err) => { onLine(String(err.message)); resolve(127); });
    child.on('close', (code) => resolve(code ?? 1));
  });
}

// Where the bundled files are: next to the sources in development, in resources when packaged.
function resources(base) {
  const packaged = base && fs.existsSync(path.join(base, 'compose', 'compose.yaml'));
  const repo = path.resolve(__dirname, '..', '..');
  return packaged
    ? { compose: path.join(base, 'compose'), examples: path.join(base, 'examples'), repo: null }
    : { compose: path.join(repo, 'deploy', 'compose'), examples: path.join(repo, 'examples'), repo };
}

async function checkDocker() {
  const engine = await run('docker', ['version', '--format', '{{.Server.Version}}'], { timeout: 15000 });
  if (engine.code !== 0) {
    const missing = /ENOENT|not found/.test(engine.stderr) || engine.code === 127;
    return { ok: false, why: missing ? 'Docker is not installed' : 'Docker is not running', detail: engine.stderr.trim() };
  }
  const compose = await run('docker', ['compose', 'version', '--short'], { timeout: 15000 });
  if (compose.code !== 0) return { ok: false, why: 'Docker Compose is not available' };
  return { ok: true, docker: engine.stdout.trim(), compose: compose.stdout.trim() };
}

function project(settings) {
  return settings.project || 'entelia-desktop';
}

function composeArgs(settings, where) {
  return ['compose', '-f', path.join(where.compose, 'compose.yaml'), '-p', project(settings)];
}

function composeEnv(settings, where) {
  const appFolder = settings.appFolder || where.examples;
  return {
    ...process.env,
    ENTELIA_TOKEN: settings.token,
    ENTELIA_IMAGE: settings.image,
    ENTELIA_PORT: String(settings.apiPort),
    ENTELIA_CONSOLE_PORT: String(settings.consolePort),
    ENTELIA_WORKERS: String(settings.workers),
    ENTELIA_APP: appFolder,
    ENTELIA_APP_NAME: settings.appName || path.basename(appFolder),
    ENTELIA_CONFIG_FILE: settings.configFile || path.join(where.compose, 'entelia.yaml'),
  };
}

// `docker compose ps --format json`: one JSON object per line (Compose 2.21+) or one array.
function parseStatus(text) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return [];
  let rows;
  if (trimmed.startsWith('[')) rows = JSON.parse(trimmed);
  else rows = trimmed.split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line));
  return rows.map((r) => ({
    service: r.Service,
    name: r.Name,
    state: r.State,
    health: r.Health || '',
    // one port is listed once per address family (0.0.0.0 and ::)
    ports: [...new Set((r.Publishers || []).filter((p) => p.PublishedPort).map((p) => p.PublishedPort))],
    exitCode: r.ExitCode ?? 0,
  }));
}

async function status(settings, where) {
  const ps = await run('docker', [...composeArgs(settings, where), 'ps', '--all', '--format', 'json'], {
    env: composeEnv(settings, where),
  });
  if (ps.code !== 0) return { ok: false, why: ps.stderr.trim(), services: [] };
  return { ok: true, services: parseStatus(ps.stdout) };
}

async function imagePresent(image) {
  return (await run('docker', ['image', 'inspect', image], { timeout: 15000 })).code === 0;
}

// Build the entelia image from an entelia source folder (the repository), as its Dockerfile says.
function buildImage(source, image, onLine) {
  return stream('docker', ['build', '-f', path.join(source, 'deploy', 'docker', 'Dockerfile'), '-t', image, source], { onLine });
}

// Pull the image from its registry (an installed app has no source to build from).
function pullImage(image, onLine) {
  return stream('docker', ['pull', image], { onLine });
}

function up(settings, where, onLine) {
  return stream('docker', [...composeArgs(settings, where), 'up', '-d', '--wait'], { env: composeEnv(settings, where), onLine });
}

function down(settings, where, { volumes = false } = {}, onLine) {
  const args = [...composeArgs(settings, where), 'down', '--remove-orphans', ...(volumes ? ['-v'] : [])];
  return stream('docker', args, { env: composeEnv(settings, where), onLine });
}

async function logs(settings, where, service, tail = 200) {
  if (!SERVICES.includes(service)) return `no service ${service}`;
  const found = await run('docker', [...composeArgs(settings, where), 'logs', '--no-color', '--tail', String(tail), service], {
    env: composeEnv(settings, where),
  });
  return found.stdout + found.stderr;
}

function consoleUrl(settings) {
  return `http://127.0.0.1:${settings.consolePort}/?token=${settings.token}`;
}

// ---- local mode -----------------------------------------------------------------------------

function venv(dataDir) {
  return path.join(dataDir, 'runtime');
}

function pythonOf(settings, dataDir) {
  return settings.python || envPython(venv(dataDir));
}

async function checkLocal(settings, dataDir) {
  const python = pythonOf(settings, dataDir);
  const found = await run(python, ['-c', 'import entelia, entelia.console, importlib.metadata as m; print(m.version("entelia"))'], { timeout: 30000 });
  return found.code === 0
    ? { ok: true, python, version: found.stdout.trim() }
    : { ok: false, python, why: fs.existsSync(python) ? 'entelia is not installed in this Python' : 'no Python environment yet: Install' };
}

// What the private environment installs: entelia with its console, from the release's wheel on
// GitHub or from a folder holding that wheel.
function wheels(release, source) {
  const name = `entelia-${release}-py3-none-any.whl`;
  if (source && !/^https?:/.test(source)) return [`entelia[console] @ ${pathToFileURL(path.join(source, name)).href}`];
  const base = source || `https://github.com/kimGreg/entelia/releases/download/v${release}`;
  return [`entelia[console] @ ${base}/${name}`];
}

// The private environment: a venv in the app's folder with entelia and its console installed.
async function install(settings, dataDir, onLine, { source, python = SYSTEM_PYTHON } = {}) {
  const target = venv(dataDir);
  onLine(`making a Python environment in ${target}`);
  if ((await stream(python, ['-m', 'venv', target], { onLine })) !== 0) return 1;
  const pip = envPython(target);
  onLine(`installing entelia ${settings.release}`);
  return stream(pip, ['-m', 'pip', 'install', '--disable-pip-version-check', ...wheels(settings.release, source)], { onLine });
}

// The local mode's configuration: the app's agents with a SQLite store and a workspace folder in
// the app's own folder (a configuration's store and workspace are replaced).
function localConfig(settings, where, dataDir) {
  const given = settings.configFile || path.join(where.examples, 'survey', 'entelia.yaml');
  const data = yaml.load(fs.readFileSync(given, 'utf8')) || {};
  const home = path.join(dataDir, 'local');
  fs.mkdirSync(home, { recursive: true });
  data.store = { provider: 'sqlite', path: path.join(home, 'entelia.db') };
  data.workspace = { provider: 'local', root: path.join(home, 'workspaces') };
  const out = path.join(home, 'entelia.yaml');
  fs.writeFileSync(out, yaml.dump(data));
  return out;
}

const local = { processes: [] };

function startLocal(settings, where, dataDir, onLine = () => {}) {
  stopLocal();
  const config = localConfig(settings, where, dataDir);
  const python = pythonOf(settings, dataDir);
  const appFolder = settings.appFolder || where.examples;
  const env = { ...process.env, PYTHONPATH: path.dirname(appFolder), ENTELIA_TOKEN: settings.token };
  const commands = [
    ['api', ['-m', 'entelia', 'serve', '--config', config, '--port', String(settings.apiPort)]],
    ['console', ['-m', 'entelia.console', '--config', config, '--port', String(settings.consolePort), '--executors', '0']],
  ];
  for (const [name, args] of commands) {
    const child = spawn(python, args, { env });
    const feed = (chunk) => String(chunk).split(/\r?\n/).filter(Boolean).forEach((l) => onLine(`[${name}] ${l}`));
    child.stdout.on('data', feed);
    child.stderr.on('data', feed);
    child.on('exit', (code) => onLine(`[${name}] exited (${code})`));
    local.processes.push({ name, child });
  }
  return config;
}

function stopLocal() {
  for (const { child } of local.processes) if (child.exitCode === null) child.kill('SIGTERM');
  local.processes = [];
}

function localStatus() {
  return local.processes.map(({ name, child }) => ({
    service: name,
    state: child.exitCode === null ? 'running' : 'exited',
    health: '',
    ports: [],
    exitCode: child.exitCode ?? 0,
  }));
}

module.exports = {
  SERVICES, SYSTEM_PYTHON, buildImage, envPython, checkDocker, checkLocal, composeArgs, composeEnv, consoleUrl, down,
  imagePresent, install, localConfig, pullImage, localStatus, logs, parseStatus, resources, startLocal,
  status, stopLocal, up, wheels,
};

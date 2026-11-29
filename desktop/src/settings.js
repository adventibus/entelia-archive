// Settings of entelia Desktop: one JSON file in the app's own folder, readable by this user only.
// The API token is made on first start (32 random bytes) and kept there; it is never logged.
'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

// The app runs the entelia of its own version: the image on GHCR and the release's wheel.
const VERSION = require('../package.json').version;

const DEFAULTS = {
  mode: 'docker', // 'docker': the Compose stack; 'local': processes from a Python environment
  image: `ghcr.io/kimgreg/entelia:${VERSION}`,
  workers: 1,
  apiPort: 8080,
  consolePort: 8790,
  appFolder: '', // a Python package folder with your agents ('' = the bundled survey sample)
  appName: '', // its import name ('' = the folder's name)
  configFile: '', // its configuration ('' = the bundled one for the mode)
  python: '', // the local mode's interpreter ('' = the private environment, made by Install)
  release: VERSION, // the entelia GitHub release the private environment installs
};

function file(dir) {
  return path.join(dir, 'settings.json');
}

function load(dir) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  let saved = {};
  try {
    saved = JSON.parse(fs.readFileSync(file(dir), 'utf8'));
  } catch {
    saved = {};
  }
  const settings = { ...DEFAULTS, ...saved };
  if (!/^[0-9a-f]{64}$/.test(settings.token || '')) {
    settings.token = crypto.randomBytes(32).toString('hex');
    save(dir, settings);
  }
  return settings;
}

function save(dir, settings) {
  const known = Object.fromEntries(
    Object.entries(settings).filter(([k]) => k in DEFAULTS || k === 'token'),
  );
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.writeFileSync(file(dir), JSON.stringify(known, null, 2), { mode: 0o600 });
  fs.chmodSync(file(dir), 0o600);
  return known;
}

// What the window may show and change: everything but the token.
function visible(settings) {
  const { token, ...rest } = settings;
  return { ...rest, hasToken: Boolean(token) };
}

module.exports = { DEFAULTS, VERSION, load, save, visible };

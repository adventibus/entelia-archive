// entelia Desktop's main process: one window (the dashboard) and, on demand, the console in a
// second one. The window reaches the stack only through the IPC calls below.
//   electron .                      the app
//   electron . --smoke OUT.png      open hidden, render the dashboard once, save it, quit
'use strict';

const { app, BrowserWindow, ipcMain, shell } = require('electron');
const path = require('node:path');
const fs = require('node:fs');
const settingsStore = require('./settings');
const stack = require('./stack');

const smokeAt = process.argv.indexOf('--smoke');
const smoke = smokeAt > 0 ? process.argv[smokeAt + 1] : null;
let window = null;
const dataDir = () => process.env.ENTELIA_DESKTOP_HOME || app.getPath('userData');
const where = () => stack.resources(process.resourcesPath);
const settings = () => settingsStore.load(dataDir());
const send = (line) => window && !window.isDestroyed() && window.webContents.send('line', line);

function handlers() {
  ipcMain.handle('settings:get', () => settingsStore.visible(settings()));
  ipcMain.handle('settings:set', (_e, changes) => {
    const allowed = Object.fromEntries(Object.entries(changes || {}).filter(([k]) => k in settingsStore.DEFAULTS));
    return settingsStore.visible(settingsStore.save(dataDir(), { ...settings(), ...allowed }));
  });
  ipcMain.handle('check', async () => {
    const s = settings();
    const docker = await stack.checkDocker();
    const image = docker.ok ? await stack.imagePresent(s.image) : false;
    const local = await stack.checkLocal(s, dataDir());
    return { docker, image, local, source: where().repo };
  });
  ipcMain.handle('status', async () => {
    const s = settings();
    return s.mode === 'local' ? { ok: true, services: stack.localStatus() } : stack.status(s, where());
  });
  ipcMain.handle('start', async () => {
    const s = settings();
    if (s.mode === 'local') {
      stack.startLocal(s, where(), dataDir(), send);
      return 0;
    }
    return stack.up(s, where(), send);
  });
  ipcMain.handle('stop', async (_e, volumes) => {
    const s = settings();
    if (s.mode === 'local') {
      stack.stopLocal();
      return 0;
    }
    return stack.down(s, where(), { volumes: Boolean(volumes) }, send);
  });
  ipcMain.handle('logs', (_e, service) => stack.logs(settings(), where(), String(service)));
  // from the entelia source next to the app (development), or pulled from the image's registry
  ipcMain.handle('image', () => (where().repo
    ? stack.buildImage(where().repo, settings().image, send)
    : stack.pullImage(settings().image, send)));
  ipcMain.handle('install', () => stack.install(settings(), dataDir(), send));
  ipcMain.handle('console', () => {
    const view = new BrowserWindow({ width: 1280, height: 860, title: 'entelia console',
      webPreferences: { contextIsolation: true, sandbox: true } });  // the console page only
    view.webContents.setWindowOpenHandler(({ url }) => { shell.openExternal(url); return { action: 'deny' }; });
    view.loadURL(stack.consoleUrl(settings()));
    return true;
  });
}

function open() {
  window = new BrowserWindow({
    width: 1100,
    height: 760,
    show: !smoke,
    title: 'entelia Desktop',
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: true, nodeIntegration: false },
  });
  window.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  if (smoke) {
    ipcMain.once('rendered', async () => {
      const image = await window.webContents.capturePage();
      fs.writeFileSync(smoke, image.toPNG());
      app.quit();
    });
    setTimeout(() => app.exit(2), 60000);
  }
}

app.whenReady().then(() => {
  handlers();
  open();
});
app.on('window-all-closed', () => {
  stack.stopLocal();
  app.quit();
});

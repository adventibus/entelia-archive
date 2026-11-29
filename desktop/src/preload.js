// The only bridge between the dashboard page and the main process: named calls, no Node access.
'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('entelia', {
  settings: () => ipcRenderer.invoke('settings:get'),
  save: (changes) => ipcRenderer.invoke('settings:set', changes),
  check: () => ipcRenderer.invoke('check'),
  status: () => ipcRenderer.invoke('status'),
  start: () => ipcRenderer.invoke('start'),
  stop: (volumes) => ipcRenderer.invoke('stop', volumes),
  logs: (service) => ipcRenderer.invoke('logs', service),
  image: () => ipcRenderer.invoke('image'),
  install: () => ipcRenderer.invoke('install'),
  console: () => ipcRenderer.invoke('console'),
  onLine: (fn) => ipcRenderer.on('line', (_e, line) => fn(line)),
  rendered: () => ipcRenderer.send('rendered'),
});

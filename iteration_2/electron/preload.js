"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("fixai", {
  getAppVersion: () => ipcRenderer.invoke("fixai:get-app-version"),
  getTheme: () => ipcRenderer.invoke("fixai:get-theme"),
  getSystemTheme: () => ipcRenderer.invoke("fixai:get-system-theme"),
  getSystemMemory: () => ipcRenderer.invoke("fixai:get-system-memory"),
  setTheme: (theme) => ipcRenderer.invoke("fixai:set-theme", theme),
  selectFolder: (defaultPath) => ipcRenderer.invoke("fixai:select-folder", defaultPath),
  openExternal: (url) => ipcRenderer.invoke("fixai:open-external", url),
  checkClose: () => ipcRenderer.invoke("fixai:check-close"),
  completeOnboarding: () => ipcRenderer.invoke("fixai:complete-onboarding"),
  windowAction: (action) => ipcRenderer.invoke("fixai:window-action", action),
  updaterAction: (action) => ipcRenderer.invoke("fixai:updater-action", action),
  sendWsMessage: (type, payload = {}, requestId = null) =>
    ipcRenderer.invoke("fixai:ws-send", { type, payload, requestId }),
  onWsEvent: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on("fixai:ws-event", handler);
    return () => ipcRenderer.removeListener("fixai:ws-event", handler);
  },
  onThemeChanged: (callback) => {
    const handler = (_event, theme) => callback(theme);
    ipcRenderer.on("fixai:theme-changed", handler);
    return () => ipcRenderer.removeListener("fixai:theme-changed", handler);
  },
  onUpdateStatus: (callback) => {
    const handler = (_event, status) => callback(status);
    ipcRenderer.on("fixai:update-status", handler);
    return () => ipcRenderer.removeListener("fixai:update-status", handler);
  },
  onCloseWarning: (callback) => {
    const handler = (_event, info) => callback(info);
    ipcRenderer.on("fixai:close-warning", handler);
    return () => ipcRenderer.removeListener("fixai:close-warning", handler);
  }
});

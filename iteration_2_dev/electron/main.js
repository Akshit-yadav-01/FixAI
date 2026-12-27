"use strict";

const { app, BrowserWindow, dialog, ipcMain, nativeTheme, powerMonitor } = require("electron");
const { execFile, execFileSync, spawn } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const WebSocket = require("ws");

const MIN_OFFLINE_RAM_BYTES = 16 * 1024 * 1024 * 1024;
const WM_QUERYENDSESSION = 0x0011;

let autoUpdater = null;
try {
  ({ autoUpdater } = require("electron-updater"));
} catch (_err) {
  autoUpdater = null;
}

const FIXAI_DATA_DIR =
  (process.env.FIXAI_STORAGE_DIR && process.env.FIXAI_STORAGE_DIR.trim()) ||
  path.resolve(__dirname, "..", "..", "dev-v-1");
const FIXAI_LOGS_DIR = path.join(FIXAI_DATA_DIR, "logs");
const APP_LOG_PATH = path.join(FIXAI_LOGS_DIR, "app.log");
const CLIENT_CONFIG_PATH = path.join(FIXAI_DATA_DIR, "config.json");
const IPC_SECRET_PATH = path.join(FIXAI_DATA_DIR, ".ipc_secret");

try {
  fs.mkdirSync(path.join(FIXAI_DATA_DIR, "electron"), { recursive: true });
  app.setPath("userData", path.join(FIXAI_DATA_DIR, "electron"));
} catch (_err) {
  // Non-fatal fallback to default Electron userData
}

function isRunningAsAdmin() {
  if (process.platform !== "win32") {
    return true;
  }
  try {
    execFileSync("net", ["session"], { windowsHide: true, stdio: "ignore" });
    return true;
  } catch (_err) {
    return false;
  }
}

function escapePsSingleQuoted(value) {
  return String(value).replace(/'/g, "''");
}

function ensureAdminElevation() {
  if (
    process.platform !== "win32" ||
    process.argv.includes("--no-elevate") ||
    process.env.FIXAI_NO_ELEVATE === "1" ||
    isRunningAsAdmin()
  ) {
    return true;
  }
  const args = process.argv.slice(1);
  const exeEsc = escapePsSingleQuoted(process.execPath);
  const cwdEsc = escapePsSingleQuoted(process.cwd());
  const argBlock = args.length
    ? `$argList = @(${args.map((a) => `'${escapePsSingleQuoted(a)}'`).join(", ")}); Start-Process -FilePath '${exeEsc}' -ArgumentList $argList -WorkingDirectory '${cwdEsc}' -Verb RunAs`
    : `Start-Process -FilePath '${exeEsc}' -WorkingDirectory '${cwdEsc}' -Verb RunAs`;
  try {
    execFileSync(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", argBlock],
      { windowsHide: true, stdio: "ignore" }
    );
    app.exit(0);
    process.exit(0);
  } catch (_err) {
    return false;
  }
}

const ADMIN_ELEVATED = ensureAdminElevation();

const SINGLE_INSTANCE_LOCK = ADMIN_ELEVATED ? app.requestSingleInstanceLock() : true;
if (!SINGLE_INSTANCE_LOCK) {
  app.quit();
  process.exit(0);
}

const IS_DEV =
  process.argv.includes("--dev") || process.env.NODE_ENV === "development";
const FORCE_ONBOARDING = process.argv.includes("--onboarding");
const RESUME_SESSION_ARG = (() => {
  const idx = process.argv.indexOf("--resume-session");
  return idx >= 0 && process.argv[idx + 1] ? process.argv[idx + 1] : null;
})();

function redactSecrets(text) {
  return String(text || "")
    .replace(/sk-[A-Za-z0-9_-]{12,}/g, "[REDACTED]")
    .replace(/AIza[0-9A-Za-z_-]{20,}/g, "[REDACTED]")
    .replace(/tvly-[A-Za-z0-9_-]{12,}/g, "[REDACTED]")
    .replace(/gsk_[A-Za-z0-9_-]{12,}/g, "[REDACTED]")
    .replace(/lsv2_[A-Za-z0-9_-]{12,}/g, "[REDACTED]")
    .replace(/(Bearer\s+)[A-Za-z0-9._-]{8,}/gi, "$1[REDACTED]");
}

function logToAppLog(level, message) {
  try {
    fs.mkdirSync(FIXAI_LOGS_DIR, { recursive: true });
    const line = `${new Date().toISOString()} [${level}] ${redactSecrets(message)}\n`;
    fs.appendFileSync(APP_LOG_PATH, line, "utf8");
  } catch (_err) {
    // Non-fatal if log directory is unwritable
  }
}

const UPDATE_BOOT_DELAY_MS = 20 * 1000;
const UPDATE_COOLDOWN_MS = 5 * 60 * 60 * 1000;
const UPDATE_RECURRING_MS = 8 * 60 * 60 * 1000;

let mainWindow = null;
let onboardingWindow = null;
let pythonProc = null;
let wsClient = null;
let wsSeq = 0;
let currentTheme = nativeTheme.shouldUseDarkColors ? "black" : "light";
let activeScriptRunning = false;
let activeRepairBlocking = false;
let agentRebootInitiated = false;
let stagedUpdateReady = false;
let isQuitting = false;
let pendingCloseReplyResolve = null;

function readClientConfig() {
  try {
    if (fs.existsSync(CLIENT_CONFIG_PATH)) {
      return JSON.parse(fs.readFileSync(CLIENT_CONFIG_PATH, "utf8"));
    }
  } catch (_err) {
    // Fall back to defaults on corrupt config
  }
  return {};
}

function writeClientConfig(patch) {
  try {
    fs.mkdirSync(FIXAI_DATA_DIR, { recursive: true });
    const next = { ...readClientConfig(), ...patch };
    const tmp = `${CLIENT_CONFIG_PATH}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(next, null, 2), "utf8");
    fs.renameSync(tmp, CLIENT_CONFIG_PATH);
    return next;
  } catch (_err) {
    return {};
  }
}

function resolvePythonExecutable() {
  const repoRoot = path.resolve(__dirname, "..", "..");
  const venvPython = path.join(repoRoot, ".venv", "Scripts", "python.exe");
  if (fs.existsSync(venvPython)) {
    return venvPython;
  }
  const bundledPython = path.join(process.resourcesPath || "", "python", "python.exe");
  if (fs.existsSync(bundledPython)) {
    return bundledPython;
  }
  return "python";
}

function resolveBackendScript() {
  const devScript = path.resolve(__dirname, "..", "main.py");
  if (fs.existsSync(devScript)) {
    return devScript;
  }
  return path.join(process.resourcesPath || "", "main.py");
}

function deleteStaleIpcSecret() {
  try {
    if (fs.existsSync(IPC_SECRET_PATH)) {
      fs.unlinkSync(IPC_SECRET_PATH);
    }
  } catch (_err) {
    // Non-fatal if inaccessible
  }
}

async function waitForIpcSecret(expectedPid, expectedNonce = null, timeoutMs = 25000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      if (fs.existsSync(IPC_SECRET_PATH)) {
        const raw = fs.readFileSync(IPC_SECRET_PATH, "utf8");
        const parsed = JSON.parse(raw);
        const nonceMatch = Boolean(expectedNonce && parsed.nonce && parsed.nonce === expectedNonce);
        const pidMatch = !expectedPid || parsed.pid === expectedPid;
        if (parsed && parsed.port && parsed.token && (nonceMatch || (!expectedNonce && pidMatch))) {
          return parsed;
        }
      }
    } catch (_err) {
      // Retry while backend finishes atomic write
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error("Timed out waiting for Python backend .ipc_secret handshake.");
}

function broadcastToWindows(channel, data) {
  for (const win of [onboardingWindow, mainWindow]) {
    if (win && !win.isDestroyed()) {
      win.webContents.send(channel, data);
    }
  }
}

async function startBackendAndConnectWs() {
  deleteStaleIpcSecret();

  const pyExe = resolvePythonExecutable();
  const mainPy = resolveBackendScript();
  const args = [mainPy, "--server", "--parent-pid", String(process.pid)];
  if (IS_DEV) {
    args.push("--dev");
  }
  if (RESUME_SESSION_ARG) {
    args.push("--resume-session", RESUME_SESSION_ARG);
  }

  const ipcNonce = crypto.randomBytes(16).toString("hex");
  const childEnv = {
    ...process.env,
    FIXAI_STORAGE_DIR: FIXAI_DATA_DIR,
    FIXAI_IPC_NONCE: ipcNonce
  };
  if (app.isPackaged) {
    childEnv.FIXAI_APP_EXE = process.execPath;
  }

  pythonProc = spawn(pyExe, args, {
    cwd: path.resolve(__dirname, ".."),
    env: childEnv,
    windowsHide: true,
    stdio: ["ignore", "pipe", "pipe"]
  });
  logToAppLog("INFO", `Spawned Python backend pid=${pythonProc.pid}`);

  // In dev mode, write Python stdio to app.log rather than process.stdout/stderr,
  // because synchronous console writes on Windows block Electron's UI thread if QuickEdit pauses the console.
  pythonProc.stdout.on("data", (chunk) => {
    if (IS_DEV) {
      const text = chunk.toString("utf8").trimEnd();
      if (text) {
        logToAppLog("PY", text);
      }
    }
  });
  pythonProc.stderr.on("data", (chunk) => {
    if (IS_DEV) {
      const text = chunk.toString("utf8").trimEnd();
      if (text) {
        logToAppLog("PY:ERR", text);
      }
    }
  });
  pythonProc.on("exit", (code) => {
    wsClient = null;
    if (!isQuitting && !agentRebootInitiated) {
      broadcastToWindows("fixai:ws-event", {
        type: "error",
        seq: 0,
        payload: { message: `Backend process exited unexpectedly (code ${code}).` }
      });
    }
  });

  const secret = await waitForIpcSecret(pythonProc.pid, ipcNonce);
  const wsUrl = `ws://127.0.0.1:${secret.port}`;

  await new Promise((resolve, reject) => {
    const socket = new WebSocket(wsUrl, {
      headers: { Authorization: `Bearer ${secret.token}` }
    });
    socket.once("open", () => {
      wsClient = socket;
      logToAppLog("INFO", `Connected to Python backend WebSocket (${wsUrl})`);
      resolve();
    });
    socket.once("error", (err) => reject(err));
    socket.on("message", (raw) => {
      try {
        const envelope = JSON.parse(raw.toString("utf8"));
        handleBackendEnvelope(envelope);
      } catch (_err) {
        // Ignore malformed frame
      }
    });
    socket.on("close", () => {
      wsClient = null;
    });
  });
}

function handleBackendEnvelope(envelope) {
  if (!envelope || !envelope.type) {
    return;
  }
  if (envelope.type === "status_change") {
    const st = envelope.payload?.status;
    activeScriptRunning = st === "running_script" || st === "working";
    activeRepairBlocking = st === "running_script";
  } else if (envelope.type === "hardware_info" && envelope.payload) {
    const nodeTotalRam = os.totalmem();
    const pyTotalRam = Number(envelope.payload.total_ram_bytes || 0);
    const effectiveRam = pyTotalRam > 0 ? Math.min(pyTotalRam, nodeTotalRam) : nodeTotalRam;
    envelope.payload.node_total_ram_bytes = nodeTotalRam;
    if (effectiveRam < MIN_OFFLINE_RAM_BYTES) {
      envelope.payload.builtin_offline_eligible = false;
      envelope.payload.offline_disabled_reason =
        "Requires 16 GB+ RAM. Please use Cloud AI or External Local Server.";
    }
  } else if (envelope.type === "reboot_required") {
    agentRebootInitiated = Boolean(envelope.payload?.agent_reboot_initiated ?? true);
    activeScriptRunning = false;
    activeRepairBlocking = false;
  } else if (envelope.type === "paused" || envelope.type === "session_end" || envelope.type === "error") {
    activeScriptRunning = false;
    activeRepairBlocking = false;
  } else if (envelope.type === "close_status" && pendingCloseReplyResolve) {
    const res = pendingCloseReplyResolve;
    pendingCloseReplyResolve = null;
    res(envelope.payload || { can_close: true });
  }
  broadcastToWindows("fixai:ws-event", envelope);
}

function sendWsMessage(type, payload = {}, requestId = null) {
  if (!wsClient || wsClient.readyState !== WebSocket.OPEN) {
    return { sent: false, error: "WebSocket backend is not connected." };
  }
  wsSeq += 1;
  const frame = {
    type,
    seq: wsSeq,
    request_id: requestId,
    payload
  };
  wsClient.send(JSON.stringify(frame));
  return { sent: true, seq: wsSeq };
}

function queryCloseStatus(timeoutMs = 2000) {
  if (!wsClient || wsClient.readyState !== WebSocket.OPEN) {
    return Promise.resolve({ can_close: true, blocking_repair: false, is_running: false });
  }
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      if (pendingCloseReplyResolve) {
        pendingCloseReplyResolve = null;
        resolve({ can_close: !activeRepairBlocking, blocking_repair: activeRepairBlocking, is_running: activeScriptRunning });
      }
    }, timeoutMs);
    pendingCloseReplyResolve = (payload) => {
      clearTimeout(timer);
      resolve(payload);
    };
    sendWsMessage("close_check", {}, `close-${Date.now()}`);
  });
}

function openExternalDeElevated(url) {
  if (!/^https?:\/\//i.test(url)) {
    return false;
  }
  // Never run elevated shell.openExternal; delegate to explorer.exe on Windows
  if (process.platform === "win32") {
    spawn("explorer.exe", [url], { detached: true, stdio: "ignore", windowsHide: true }).unref();
    return true;
  }
  return false;
}

function attachWindowDiagnostics(win, label) {
  if (!win) {
    return;
  }
  win.on("unresponsive", () => {
    logToAppLog("ERROR", `[${label}] Window became UNRESPONSIVE`);
  });
  win.on("responsive", () => {
    logToAppLog("INFO", `[${label}] Window became RESPONSIVE again`);
  });
  win.webContents.on("did-fail-load", (_e, code, desc) => {
    logToAppLog("ERROR", `[${label}] did-fail-load code=${code} desc=${desc}`);
  });
  win.webContents.on("render-process-gone", (_e, details) => {
    logToAppLog("ERROR", `[${label}] render-process-gone reason=${details?.reason} exitCode=${details?.exitCode}`);
  });
}

function attachZoomShortcuts(win) {
  if (!win || !win.webContents) {
    return;
  }
  win.webContents.on("before-input-event", (event, input) => {
    if (input.type !== "keyDown" || !(input.control || input.meta) || input.alt) {
      return;
    }
    const key = String(input.key || "");
    const code = String(input.code || "");
    const wc = win.webContents;
    if (key === "+" || key === "=" || code === "Equal" || code === "NumpadAdd") {
      event.preventDefault();
      wc.setZoomLevel(Math.min(5, wc.getZoomLevel() + 0.5));
    } else if (key === "-" || key === "_" || code === "Minus" || code === "NumpadSubtract") {
      event.preventDefault();
      wc.setZoomLevel(Math.max(-5, wc.getZoomLevel() - 0.5));
    } else if (key === "0" || code === "Digit0" || code === "Numpad0") {
      event.preventDefault();
      wc.setZoomLevel(0);
    }
  });
}

function createOnboardingWindow() {
  onboardingWindow = new BrowserWindow({
    width: 960,
    height: 700,
    minWidth: 820,
    minHeight: 620,
    frame: true,
    backgroundColor: currentTheme === "light" ? "#f5f5f7" : currentTheme === "grey" ? "#2a2a2a" : "#000000",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true
    }
  });
  onboardingWindow.setMenuBarVisibility(false);
  attachWindowDiagnostics(onboardingWindow, "onboarding");
  attachZoomShortcuts(onboardingWindow);
  onboardingWindow.loadFile(path.join(__dirname, "onboarding", "onboarding.html"));
  onboardingWindow.on("closed", () => {
    onboardingWindow = null;
  });
}

function createMainWindow() {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 980,
    minHeight: 640,
    frame: false,
    backgroundColor: currentTheme === "light" ? "#f5f5f7" : currentTheme === "grey" ? "#2a2a2a" : "#000000",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true
    }
  });

  attachWindowDiagnostics(mainWindow, "main");
  attachZoomShortcuts(mainWindow);
  mainWindow.loadFile(path.join(__dirname, "renderer", "index.html"));

  mainWindow.on("close", async (event) => {
    if (isQuitting || agentRebootInitiated) {
      return;
    }
    event.preventDefault();
    const status = await queryCloseStatus();
    if (status.blocking_repair) {
      const msg =
        status.reason ||
        "A repair script is currently running on your system. Please wait for it to complete to ensure system stability.";
      broadcastToWindows("fixai:close-warning", { reason: msg });
      return;
    }

    if (status.is_running) {
      broadcastToWindows("fixai:close-warning", {
        reason: "Waiting for the current diagnostic check to finish..."
      });
      const deadline = Date.now() + 15000;
      while (Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 500));
        const nextStatus = await queryCloseStatus(1000);
        if (!nextStatus.is_running) {
          break;
        }
      }
    }

    if (stagedUpdateReady && autoUpdater) {
      const choice = await dialog.showMessageBox(mainWindow, {
        type: "question",
        buttons: ["Install & Exit", "Exit without Updating", "Cancel"],
        defaultId: 0,
        cancelId: 2,
        title: "FixAI Update Ready",
        message: "An update is ready to install."
      });
      if (choice.response === 2) {
        return;
      }
      if (choice.response === 0) {
        isQuitting = true;
        terminateBackend();
        autoUpdater.quitAndInstall();
        return;
      }
    }

    isQuitting = true;
    await terminateBackendGracefully();
    mainWindow.destroy();
  });

  mainWindow.on("session-end", (event) => {
    if (agentRebootInitiated) {
      isQuitting = true;
      terminateBackend();
      return;
    }
    if (activeRepairBlocking) {
      event.preventDefault();
      broadcastToWindows("fixai:close-warning", {
        reason:
          "A repair script is currently running on your system. Please wait for it to complete to ensure system stability."
      });
    }
  });

  // Native Windows WM_QUERYENDSESSION handler (allows agent-initiated reboot, warns during active repair)
  if (process.platform === "win32" && typeof mainWindow.hookWindowMessage === "function") {
    mainWindow.hookWindowMessage(WM_QUERYENDSESSION, () => {
      if (agentRebootInitiated) {
        isQuitting = true;
        terminateBackend();
        return;
      }
      if (activeRepairBlocking) {
        broadcastToWindows("fixai:close-warning", {
          reason:
            "A repair script is currently running on your system. Please wait for it to complete to ensure system stability."
        });
      }
    });
  }

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

function terminateBackend() {
  const proc = pythonProc;
  const pid = proc && !proc.killed ? proc.pid : null;
  if (wsClient && wsClient.readyState === WebSocket.OPEN) {
    try {
      sendWsMessage("shutdown", {});
    } catch (_err) {
      // ignore
    }
  }
  if (wsClient) {
    try {
      wsClient.close();
    } catch (_err) {
      // ignore
    }
    wsClient = null;
  }
  if (proc && !proc.killed && pid) {
    setTimeout(() => {
      try {
        if (proc.exitCode === null && !proc.killed) {
          if (process.platform === "win32") {
            execFile("taskkill", ["/PID", String(pid), "/T", "/F"], { windowsHide: true }, () => {});
          } else {
            proc.kill("SIGTERM");
          }
        }
      } catch (_err) {
        // ignore
      }
    }, 1500).unref();
  }
  pythonProc = null;
  deleteStaleIpcSecret();
}

function terminateBackendGracefully(timeoutMs = 1500) {
  const proc = pythonProc;
  if (!proc || proc.killed || proc.exitCode !== null) {
    terminateBackend();
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      pythonProc = null;
      deleteStaleIpcSecret();
      resolve();
    };
    proc.once("exit", finish);
    if (wsClient && wsClient.readyState === WebSocket.OPEN) {
      try {
        sendWsMessage("shutdown", {});
      } catch (_err) {
        // ignore
      }
    }
    setTimeout(() => {
      if (!settled) {
        const pid = proc.pid;
        try {
          if (process.platform === "win32" && pid) {
            execFile("taskkill", ["/PID", String(pid), "/T", "/F"], { windowsHide: true }, () => finish());
          } else {
            proc.kill("SIGTERM");
            finish();
          }
        } catch (_err) {
          finish();
        }
      }
    }, timeoutMs);
  });
}

function initAutoUpdater() {
  if (!autoUpdater || !app.isPackaged) {
    return;
  }
  autoUpdater.autoDownload = false;

  const maybeCheckForUpdates = (manual = false) => {
    const cfg = readClientConfig();
    if (!manual && cfg.updateOptOut === true) {
      return;
    }
    if (!manual && cfg.lastUpdateCheckMs && Date.now() - cfg.lastUpdateCheckMs < UPDATE_COOLDOWN_MS) {
      return;
    }
    if (activeScriptRunning || activeRepairBlocking) {
      broadcastToWindows("fixai:update-status", {
        state: "deferred",
        message: "Update check deferred while diagnostic/repair script is running."
      });
      return;
    }
    writeClientConfig({ lastUpdateCheckMs: Date.now() });
    autoUpdater.checkForUpdates().catch(() => {});
  };

  autoUpdater.on("update-available", (info) => {
    if (activeScriptRunning || activeRepairBlocking) {
      broadcastToWindows("fixai:update-status", { state: "deferred", version: info?.version });
      return;
    }
    broadcastToWindows("fixai:update-status", {
      state: "available",
      version: info?.version
    });
  });

  autoUpdater.on("update-downloaded", (info) => {
    stagedUpdateReady = true;
    if (activeScriptRunning || activeRepairBlocking) {
      broadcastToWindows("fixai:update-status", { state: "deferred", version: info?.version });
      return;
    }
    broadcastToWindows("fixai:update-status", {
      state: "downloaded",
      version: info?.version
    });
  });

  autoUpdater.on("error", (err) => {
    broadcastToWindows("fixai:update-status", {
      state: "error",
      message: err?.message || "Update verification or fetch failed."
    });
  });

  setTimeout(() => maybeCheckForUpdates(false), UPDATE_BOOT_DELAY_MS);
  setInterval(() => maybeCheckForUpdates(false), UPDATE_RECURRING_MS);
}

app.on("second-instance", () => {
  const target = mainWindow || onboardingWindow;
  if (target) {
    if (target.isMinimized()) {
      target.restore();
    }
    target.focus();
  }
});

app.on("before-quit", () => {
  isQuitting = true;
  terminateBackend();
});

powerMonitor.on("shutdown", (event) => {
  if (agentRebootInitiated) {
    isQuitting = true;
    terminateBackend();
    return;
  }
  if (activeRepairBlocking) {
    event.preventDefault();
    broadcastToWindows("fixai:close-warning", {
      reason:
        "A repair script is currently running on your system. Please wait for it to complete to ensure system stability."
    });
  }
});

app.on("window-all-closed", () => {
  terminateBackend();
  app.quit();
});

// Register IPC handlers
ipcMain.handle("fixai:get-app-version", () => app.getVersion());
ipcMain.handle("fixai:get-system-theme", () => (nativeTheme.shouldUseDarkColors ? "black" : "light"));
ipcMain.handle("fixai:get-system-memory", () => os.totalmem());
ipcMain.handle("fixai:get-theme", () => currentTheme);
ipcMain.handle("fixai:set-theme", (_event, theme) => {
  if (["light", "grey", "black"].includes(theme)) {
    currentTheme = theme;
    writeClientConfig({ theme });
    sendWsMessage("set_theme", { theme });
    broadcastToWindows("fixai:theme-changed", currentTheme);
  }
  return currentTheme;
});
ipcMain.handle("fixai:select-folder", async (_event, defaultPath) => {
  const targetWin = BrowserWindow.getFocusedWindow() || onboardingWindow || mainWindow;
  const res = await dialog.showOpenDialog(targetWin, {
    defaultPath: defaultPath || path.join(FIXAI_DATA_DIR, "models"),
    properties: ["openDirectory", "createDirectory"]
  });
  if (res.canceled || !res.filePaths || res.filePaths.length === 0) {
    return null;
  }
  return res.filePaths[0];
});
ipcMain.handle("fixai:open-external", (_event, url) => openExternalDeElevated(url));
ipcMain.handle("fixai:check-close", () => queryCloseStatus());
ipcMain.handle("fixai:ws-send", (_event, { type, payload, requestId }) =>
  sendWsMessage(type, payload, requestId)
);
ipcMain.handle("fixai:complete-onboarding", () => {
  writeClientConfig({ onboardingCompleted: true });
  if (!mainWindow) {
    createMainWindow();
  }
  if (onboardingWindow && !onboardingWindow.isDestroyed()) {
    onboardingWindow.close();
  }
  return true;
});
ipcMain.handle("fixai:window-action", (event, action) => {
  const win = BrowserWindow.fromWebContents(event.sender);
  if (!win) {
    return false;
  }
  if (action === "minimize") {
    win.minimize();
  } else if (action === "maximize") {
    if (win.isMaximized()) {
      win.unmaximize();
    } else {
      win.maximize();
    }
  } else if (action === "close") {
    win.close();
  }
  return true;
});
ipcMain.handle("fixai:updater-action", async (_event, action) => {
  if (action === "status") {
    const cfg = readClientConfig();
    const lastCheck = cfg.lastUpdateCheckMs || null;
    const cooldownRemainingMs = lastCheck
      ? Math.max(0, UPDATE_COOLDOWN_MS - (Date.now() - lastCheck))
      : 0;
    return {
      lastCheck,
      cooldownRemainingMs,
      optOut: Boolean(cfg.updateOptOut),
      stagedUpdateReady
    };
  }
  if (action === "check") {
    if (activeScriptRunning || activeRepairBlocking) {
      return { status: "deferred", reason: "Repair or diagnostic script is active." };
    }
    writeClientConfig({ lastUpdateCheckMs: Date.now() });
    if (autoUpdater && app.isPackaged) {
      await autoUpdater.checkForUpdates().catch(() => {});
    }
    return { status: "checked", lastCheck: readClientConfig().lastUpdateCheckMs || Date.now() };
  }
  if (action === "download" && autoUpdater && app.isPackaged) {
    await autoUpdater.downloadUpdate().catch(() => {});
    return { status: "downloading" };
  }
  if (action === "download-and-install" && autoUpdater && app.isPackaged) {
    autoUpdater.once("update-downloaded", () => {
      if (!activeScriptRunning && !activeRepairBlocking) {
        isQuitting = true;
        terminateBackend();
        autoUpdater.quitAndInstall();
      }
    });
    await autoUpdater.downloadUpdate().catch(() => {});
    return { status: "downloading" };
  }
  if (action === "opt-out") {
    writeClientConfig({ updateOptOut: true });
    return { status: "opted_out" };
  }
  if (action === "install" && autoUpdater && stagedUpdateReady) {
    isQuitting = true;
    terminateBackend();
    autoUpdater.quitAndInstall();
    return { status: "installing" };
  }
  return { status: "noop" };
});

app.on("render-process-gone", (_event, _webContents, details) => {
  logToAppLog("ERROR", `[app] render-process-gone reason=${details?.reason} exitCode=${details?.exitCode}`);
});

app.on("child-process-gone", (_event, details) => {
  logToAppLog("ERROR", `[app] child-process-gone type=${details?.type} reason=${details?.reason} exitCode=${details?.exitCode}`);
});

app.whenReady().then(async () => {
  if (!ADMIN_ELEVATED) {
    logToAppLog("ERROR", "Administrator elevation was declined or failed.");
    dialog.showErrorBox(
      "Administrator Privileges Required",
      "FixAI requires Administrator privileges to diagnose and repair Windows system issues."
    );
    app.quit();
    return;
  }
  logToAppLog("INFO", `FixAI Electron starting (dev=${IS_DEV}, packaged=${app.isPackaged})`);
  const cfg = readClientConfig();
  if (cfg.theme && ["light", "grey", "black"].includes(cfg.theme)) {
    currentTheme = cfg.theme;
  }

  try {
    await startBackendAndConnectWs();
  } catch (err) {
    logToAppLog("ERROR", `Failed to connect Python backend: ${err?.message || err}`);
  }

  const onboarded = Boolean(cfg.onboardingCompleted) && !FORCE_ONBOARDING;
  if (onboarded || RESUME_SESSION_ARG) {
    createMainWindow();
  } else {
    createOnboardingWindow();
  }

  initAutoUpdater();
});

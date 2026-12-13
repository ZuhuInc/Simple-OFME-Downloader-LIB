const { app, BrowserWindow, ipcMain, dialog, shell } = require('electron');
const crypto = require('crypto');
const http = require('http');
const path = require('path');
const os = require('os');
const { spawn } = require('child_process');
const fs = require('fs');
const https = require('https');
const { autoUpdater } = require('electron-updater');

// Per-session API authentication token (transmitted via stdin pipe, never saved to disk)
const backendApiToken = crypto.randomBytes(32).toString('hex');
const BACKEND_PORT = 5004;

function backendHttpRequest(method, endpoint, body = null) {
  return new Promise((resolve, reject) => {
    if (typeof endpoint !== 'string' || !endpoint.startsWith('/api/') || /[\r\n]/.test(endpoint)) {
      return reject(new Error('Invalid API endpoint'));
    }
    const cleanMethod = String(method || 'GET').toUpperCase();
    if (!['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'].includes(cleanMethod)) {
      return reject(new Error('Unsupported HTTP method'));
    }

    let payload = null;
    if (body !== null && body !== undefined) {
      payload = typeof body === 'string' ? body : JSON.stringify(body);
    }

    const headers = {
      Authorization: `Bearer ${backendApiToken}`,
      Accept: 'application/json'
    };
    if (payload !== null) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = Buffer.byteLength(payload, 'utf8');
    }

    const req = http.request(
      {
        hostname: '127.0.0.1',
        port: BACKEND_PORT,
        path: endpoint,
        method: cleanMethod,
        headers,
        timeout: 120000
      },
      (res) => {
        let raw = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => {
          raw += chunk;
        });
        res.on('end', () => {
          let parsed = null;
          try {
            parsed = raw ? JSON.parse(raw) : {};
          } catch {
            parsed = { error: res.statusMessage || 'Invalid backend response' };
          }
          const ok = res.statusCode >= 200 && res.statusCode < 300;
          resolve({
            ok,
            status: res.statusCode || 500,
            data: ok ? parsed : null,
            error: ok ? null : (parsed?.error || `HTTP ${res.statusCode}`)
          });
        });
      }
    );

    req.on('timeout', () => {
      req.destroy(new Error('Backend request timed out'));
    });
    req.on('error', (err) => {
      reject(err);
    });

    if (payload !== null) {
      req.write(payload);
    }
    req.end();
  });
}

// Configure autoUpdater settings (Notify only, download on user click)
autoUpdater.autoDownload = false;
autoUpdater.autoInstallOnAppQuit = true;
autoUpdater.allowDowngrade = true;

function readBetaUpdatesSetting() {
  try {
    const zuhuDir = path.join(os.homedir(), 'Documents', 'ZuhuProjects', 'ZuhuOFME');
    const dataFolder = fs.existsSync(zuhuDir) ? zuhuDir : path.join(os.homedir(), '.fanta_ofme');
    const settingsPath = path.join(dataFolder, 'Settings.json');
    if (fs.existsSync(settingsPath)) {
      const parsed = JSON.parse(fs.readFileSync(settingsPath, 'utf-8'));
      return Boolean(parsed?.beta_updates);
    }
  } catch (_) {}
  return false;
}

let betaUpdatesEnabled = readBetaUpdatesSetting();

let mainWindow = null;
let overlayWindow = null;
let pythonProcess = null;
const logBuffer = [];

function findPythonPath() {
  const rootDir = path.join(__dirname, '..', '..');
  const isWin = process.platform === 'win32';

  const candidates = [
    process.env.PYTHON,
    // Project-specific .venv / venv
    path.join(rootDir, '.venv', isWin ? 'Scripts' : 'bin', isWin ? 'python.exe' : 'python'),
    path.join(rootDir, 'venv', isWin ? 'Scripts' : 'bin', isWin ? 'python.exe' : 'python'),
    // System PATH fallbacks
    'python3',
    'python',
    'py'
  ];

  for (const candidate of candidates) {
    if (candidate) {
      if (fs.existsSync(candidate) || candidate === 'python' || candidate === 'python3' || candidate === 'py') {
        return candidate;
      }
    }
  }
  return 'python';
}

function broadcastLog(text, customLevel = null) {
  if (!text || typeof text !== 'string') return;
  const cleanText = text.trim();
  if (!cleanText) return;

  let level = customLevel;
  if (!level) {
    const lower = cleanText.toLowerCase();
    if (lower.includes('error') || lower.includes('failed') || lower.includes('exception') || lower.includes('traceback') || lower.includes('errno')) {
      level = 'danger';
    } else if (lower.includes('warn') || lower.includes('warning') || lower.includes('skipped')) {
      level = 'warning';
    } else if (lower.includes('success') || lower.includes('connected') || lower.includes('loaded') || lower.includes('ready') || lower.includes('starting')) {
      level = 'success';
    } else {
      level = 'info';
    }
  }

  const logEntry = {
    text: cleanText,
    level,
    time: new Date().toLocaleTimeString()
  };

  logBuffer.push(logEntry);
  if (logBuffer.length > 200) {
    logBuffer.shift();
  }

  if (mainWindow && mainWindow.webContents) {
    mainWindow.webContents.send('backend-log', logEntry);
  }
}

function isSourceMode() {
  return !app.isPackaged || process.env.NODE_ENV === 'development' || Boolean(process.defaultApp);
}

function isPortable() {
  return Boolean(process.env.PORTABLE_EXECUTABLE_DIR || process.env.PORTABLE_EXECUTABLE_FILE);
}

function hasDevUpdateConfig() {
  if (app.isPackaged) return false;
  if (process.env.FANTA_DEV_UPDATER !== '1') return false;
  return fs.existsSync(path.join(app.getAppPath(), 'dev-app-update.yml'));
}

function hasUpdateConfig() {
  if (hasDevUpdateConfig()) return true;
  if (!app.isPackaged) return false;
  const updateYml = path.join(process.resourcesPath, 'app-update.yml');
  return fs.existsSync(updateYml);
}

function applyUpdaterChannelConfig() {
  autoUpdater.allowPrerelease = Boolean(betaUpdatesEnabled);
  autoUpdater.allowDowngrade = true;

  if (hasDevUpdateConfig()) {
    autoUpdater.forceDevUpdateConfig = true;
    autoUpdater.channel = betaUpdatesEnabled ? 'beta' : 'latest';
  } else {
    // Let GitHubProvider resolve any prerelease tag when allowPrerelease is true,
    // or latest.yml when allowPrerelease is false.
    autoUpdater._channel = null;
  }
}

function cleanVersion(v) {
  if (!v || typeof v !== 'string') return '0.0.0';
  return v.trim().replace(/^[vV]/, '').split('+')[0];
}

function compareSemVer(a, b) {
  const cleanA = cleanVersion(a);
  const cleanB = cleanVersion(b);

  const dashA = cleanA.indexOf('-');
  const dashB = cleanB.indexOf('-');
  const coreA = (dashA >= 0 ? cleanA.slice(0, dashA) : cleanA).split('.').map(n => parseInt(n, 10) || 0);
  const coreB = (dashB >= 0 ? cleanB.slice(0, dashB) : cleanB).split('.').map(n => parseInt(n, 10) || 0);

  for (let i = 0; i < Math.max(coreA.length, coreB.length); i++) {
    const numA = coreA[i] || 0;
    const numB = coreB[i] || 0;
    if (numA > numB) return 1;
    if (numA < numB) return -1;
  }

  const preA = dashA >= 0 ? cleanA.slice(dashA + 1) : '';
  const preB = dashB >= 0 ? cleanB.slice(dashB + 1) : '';
  if (!preA && !preB) return 0;
  if (!preA) return 1;  // Stable > prerelease
  if (!preB) return -1; // Prerelease < stable

  const partsA = preA.split('.');
  const partsB = preB.split('.');
  for (let i = 0; i < Math.min(partsA.length, partsB.length); i++) {
    const tokA = partsA[i];
    const tokB = partsB[i];
    if (tokA === tokB) continue;

    const isNumA = /^\d+$/.test(tokA);
    const isNumB = /^\d+$/.test(tokB);
    if (isNumA && isNumB) {
      const intA = parseInt(tokA, 10);
      const intB = parseInt(tokB, 10);
      return intA > intB ? 1 : -1;
    }
    if (isNumA !== isNumB) {
      return isNumA ? -1 : 1; // Numeric identifiers have lower precedence than non-numeric
    }
    return tokA > tokB ? 1 : -1;
  }

  if (partsA.length === partsB.length) return 0;
  return partsA.length > partsB.length ? 1 : -1;
}

function isNewerVersion(remoteVer, currentVer) {
  return compareSemVer(remoteVer, currentVer) > 0;
}

function checkGitHubRelease(allowPrerelease = betaUpdatesEnabled) {
  return new Promise((resolve) => {
    const apiPath = allowPrerelease
      ? '/repos/ZuhuInc/Simple-OFME-Downloader-LIB/releases?per_page=25'
      : '/repos/ZuhuInc/Simple-OFME-Downloader-LIB/releases/latest';

    const options = {
      hostname: 'api.github.com',
      path: apiPath,
      headers: {
        'User-Agent': 'Fanta-OFME-Downloader'
      }
    };

    const req = https.get(options, (res) => {
      let data = '';
      res.on('data', (chunk) => data += chunk);
      res.on('end', () => {
        if (res.statusCode === 200) {
          try {
            const payload = JSON.parse(data);
            const currentVer = cleanVersion(app.getVersion());

            if (!allowPrerelease) {
              const rawTag = payload.tag_name || '';
              const cleanedTag = cleanVersion(rawTag);
              const cmp = compareSemVer(cleanedTag, currentVer);
              const returningToStable = currentVer.includes('-') && cmp < 0;
              if (cmp > 0 || returningToStable) {
                resolve({
                  status: 'update-available',
                  version: cleanedTag,
                  releaseUrl: payload.html_url || 'https://github.com/ZuhuInc/Simple-OFME-Downloader-LIB/releases',
                  releaseNotes: payload.body || '',
                  isPrerelease: false
                });
              } else {
                resolve({ status: 'up-to-date', version: currentVer });
              }
              return;
            }

            const releases = Array.isArray(payload)
              ? payload.filter(r => r && !r.draft && r.tag_name)
              : [];

            let bestRelease = null;
            let bestTag = '0.0.0';
            for (const rel of releases) {
              const candidateTag = cleanVersion(rel.tag_name);
              if (!bestRelease || compareSemVer(candidateTag, bestTag) > 0) {
                bestRelease = rel;
                bestTag = candidateTag;
              }
            }

            if (bestRelease && compareSemVer(bestTag, currentVer) > 0) {
              resolve({
                status: 'update-available',
                version: bestTag,
                releaseUrl: bestRelease.html_url || 'https://github.com/ZuhuInc/Simple-OFME-Downloader-LIB/releases',
                releaseNotes: bestRelease.body || '',
                isPrerelease: Boolean(bestRelease.prerelease)
              });
            } else {
              resolve({ status: 'up-to-date', version: currentVer });
            }
          } catch (e) {
            resolve({ status: 'up-to-date', version: app.getVersion() });
          }
        } else if (res.statusCode === 404) {
          resolve({ status: 'no-release', version: app.getVersion() });
        } else {
          resolve({ status: 'up-to-date', version: app.getVersion() });
        }
      });
    });

    req.on('error', () => {
      resolve({ status: 'up-to-date', version: app.getVersion() });
    });
  });
}

function setupAutoUpdater() {
  const devConfigActive = hasDevUpdateConfig();
  if (!app.isPackaged && !devConfigActive) {
    console.log('[AutoUpdater] Development/source mode detected: Auto-update checks disabled.');
    return;
  }

  applyUpdaterChannelConfig();

  if (!hasUpdateConfig()) {
    console.log('[AutoUpdater] Standalone portable mode: Checking GitHub releases via API...');
    setTimeout(async () => {
      const releaseInfo = await checkGitHubRelease(betaUpdatesEnabled);
      if (releaseInfo.status === 'update-available') {
        broadcastLog(`[AutoUpdater] New release available on GitHub: v${releaseInfo.version}!`, 'success');
        if (mainWindow && mainWindow.webContents) {
          mainWindow.webContents.send('updater-event', {
            type: 'portable-available',
            version: releaseInfo.version,
            releaseUrl: releaseInfo.releaseUrl
          });
        }
      }
    }, 5000);
    return;
  }

  autoUpdater.on('checking-for-update', () => {
    broadcastLog('[AutoUpdater] Checking GitHub releases for updates...', 'info');
    if (mainWindow && mainWindow.webContents) {
      mainWindow.webContents.send('updater-event', { type: 'checking' });
    }
  });

  autoUpdater.on('update-available', (info) => {
    broadcastLog(`[AutoUpdater] New update found: v${info.version}! Waiting for user confirmation to download...`, 'info');
    if (mainWindow && mainWindow.webContents) {
      mainWindow.webContents.send('updater-event', {
        type: 'available',
        version: info.version,
        releaseDate: info.releaseDate,
        releaseNotes: info.releaseNotes
      });
    }
  });

  autoUpdater.on('update-not-available', (info) => {
    broadcastLog(`[AutoUpdater] Current version (v${app.getVersion()}) is up-to-date.`, 'info');
    if (mainWindow && mainWindow.webContents) {
      mainWindow.webContents.send('updater-event', {
        type: 'not-available',
        version: app.getVersion()
      });
    }
  });

  autoUpdater.on('download-progress', (progressObj) => {
    const percent = Math.floor(progressObj.percent || 0);
    const speedMB = (progressObj.bytesPerSecond / (1024 * 1024)).toFixed(1);
    if (mainWindow && mainWindow.webContents) {
      mainWindow.webContents.send('updater-event', {
        type: 'progress',
        percent: percent,
        speed: `${speedMB} MB/s`,
        transferred: progressObj.transferred,
        total: progressObj.total
      });
    }
  });

  autoUpdater.on('update-downloaded', (info) => {
    broadcastLog(`[AutoUpdater] Update v${info.version} downloaded successfully and ready for install!`, 'success');
    if (mainWindow && mainWindow.webContents) {
      mainWindow.webContents.send('updater-event', {
        type: 'downloaded',
        version: info.version
      });
    }
  });

  autoUpdater.on('error', (err) => {
    const errText = err?.message || String(err);
    console.error('[AutoUpdater] Error:', errText);
    if (hasDevUpdateConfig() && errText.includes('ERR_CONNECTION_REFUSED')) {
      broadcastLog('[AutoUpdater] Local mock update server (127.0.0.1:8787) is not running. Start it with: node scripts/mock-update-server.js', 'info');
      if (mainWindow && mainWindow.webContents) {
        mainWindow.webContents.send('updater-event', {
          type: 'not-available',
          version: app.getVersion()
        });
      }
      return;
    }
    if (errText.includes('404') || errText.includes('HttpError: 404') || errText.includes('Cannot find latest') || errText.includes('ENOENT')) {
      broadcastLog(`[AutoUpdater] GitHub release check: App is currently on latest v${app.getVersion()}.`, 'info');
      if (mainWindow && mainWindow.webContents) {
        mainWindow.webContents.send('updater-event', {
          type: 'not-available',
          version: app.getVersion()
        });
      }
    } else {
      broadcastLog(`[AutoUpdater] Update check notice: ${errText}`, 'warning');
      if (mainWindow && mainWindow.webContents) {
        mainWindow.webContents.send('updater-event', {
          type: 'error',
          message: errText
        });
      }
    }
  });

  // Automatically check 5 seconds after startup
  setTimeout(() => {
    if (hasUpdateConfig()) {
      applyUpdaterChannelConfig();
      autoUpdater.checkForUpdates().catch(err => {
        console.warn('[AutoUpdater] Initial check notice:', err?.message || err);
      });
    }
  }, 5000);
}


function startBackend() {
  const sourceMode = isSourceMode();
  let pythonExe;
  let args = [];
  let cwd;

  if (app.isPackaged) {
    // Packaged production mode: Run frozen PyInstaller binary bundled in resources
    const primaryBin = path.join(process.resourcesPath, 'backend', 'bridge_server', 'bridge_server.exe');
    const fallbackBin = path.join(process.resourcesPath, 'bridge_server', 'bridge_server.exe');
    if (fs.existsSync(primaryBin)) {
      pythonExe = primaryBin;
    } else if (fs.existsSync(fallbackBin)) {
      pythonExe = fallbackBin;
    } else {
      pythonExe = path.join(__dirname, '..', '..', 'dist_backend', 'bridge_server', 'bridge_server.exe');
    }
    args = [];
    cwd = path.dirname(pythonExe);
  } else {
    // Source development mode: Run Python interpreter with bridge_server.py
    pythonExe = findPythonPath();
    const backendScript = path.join(__dirname, '..', 'backend', 'bridge_server.py');
    args = [backendScript];
    cwd = path.join(__dirname, '..', '..');
  }

  const spawnMsg = `[Main] Spawning Backend (${app.isPackaged ? 'Frozen Binary' : 'Python Interpreter'}, SourceMode=${sourceMode}): ${pythonExe}`;
  console.log(spawnMsg);
  broadcastLog(spawnMsg, 'info');

  try {
    pythonProcess = spawn(pythonExe, args, {
      cwd: cwd,
      stdio: ['pipe', 'pipe', 'pipe'],
      env: {
        ...process.env,
        PYTHONUNBUFFERED: '1',
        FANTA_BACKEND_PORT: String(BACKEND_PORT),
        FANTA_REQUIRE_AUTH: '1',
        FANTA_SOURCE_MODE: sourceMode ? '1' : '0',
        FANTA_APP_VERSION: app.getVersion()
      }
    });

    if (pythonProcess.stdin) {
      pythonProcess.stdin.write(`FANTA_API_TOKEN=${backendApiToken}\n`);
      pythonProcess.stdin.end();
    }

    pythonProcess.stdout.on('data', (data) => {
      const raw = data.toString();
      console.log(`[Python Backend] ${raw.trim()}`);
      raw.split(/\r?\n/).forEach(line => {
        if (line.trim()) broadcastLog(line);
      });
    });

    pythonProcess.stderr.on('data', (data) => {
      const raw = data.toString();
      console.log(`[Python Backend] ${raw.trim()}`);
      raw.split(/\r?\n/).forEach(line => {
        if (line.trim()) {
          // Suppress harmless Flask/WSGI server warnings from live UI console
          if (line.includes('WARNING: This is a development server') || line.includes('WSGI server instead') || line.includes('allow_unsafe_werkzeug')) {
            return;
          }
          // Filter common HTTP request info from being treated as errors
          if (line.includes('HTTP/1.1" 200') || line.includes('HTTP/1.1" 304') || line.includes('Running on http://')) {
            broadcastLog(line, 'info');
          } else {
            broadcastLog(line);
          }
        }
      });
    });

    pythonProcess.on('close', (code) => {
      const exitMsg = `[Python Backend] Exited with code ${code}`;
      console.log(exitMsg);
      broadcastLog(exitMsg, code === 0 ? 'info' : 'warning');
      pythonProcess = null;
    });
  } catch (err) {
    const errMsg = `[Main] Failed to spawn Python backend process: ${err.message}`;
    console.error(errMsg);
    broadcastLog(errMsg, 'danger');
  }
}

function createWindow() {
  const iconPath = path.join(__dirname, '..', 'renderer', 'assets', 'OFME-DWND-ICO.ico');
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 840,
    minWidth: 1000,
    minHeight: 700,
    frame: false,
    titleBarStyle: 'hidden',
    backgroundColor: '#0a0a0d',
    icon: iconPath,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false
    }
  });

  mainWindow.loadFile(path.join(__dirname, '..', 'renderer', 'index.html'));

  mainWindow.on('closed', () => {
    mainWindow = null;
    if (overlayWindow && !overlayWindow.isDestroyed()) {
      overlayWindow.destroy();
      overlayWindow = null;
    }
    app.quit();
  });
}

function createOverlayWindow() {
  const { screen } = require('electron');
  const primaryDisplay = screen.getPrimaryDisplay();
  const { width, height } = primaryDisplay.workAreaSize;

  const overlayWidth = 540;
  const overlayHeight = 150;
  const x = Math.round((width - overlayWidth) / 2);
  const y = height - overlayHeight - 35; // 35px from bottom of screen

  overlayWindow = new BrowserWindow({
    width: overlayWidth,
    height: overlayHeight,
    x: x,
    y: y,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    focusable: false,
    show: false,
    hasShadow: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false
    }
  });

  overlayWindow.setAlwaysOnTop(true, 'screen-saver');
  overlayWindow.setIgnoreMouseEvents(true);
  overlayWindow.loadFile(path.join(__dirname, '..', 'renderer', 'overlay.html'));

  overlayWindow.on('closed', () => {
    overlayWindow = null;
  });
}

// Window control IPCs
ipcMain.on('minimize-window', () => {
  if (mainWindow) mainWindow.minimize();
});

ipcMain.on('maximize-window', () => {
  if (mainWindow) {
    if (mainWindow.isMaximized()) {
      mainWindow.unmaximize();
    } else {
      mainWindow.maximize();
    }
  }
});

ipcMain.on('close-window', () => {
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    overlayWindow.destroy();
    overlayWindow = null;
  }
  if (mainWindow) {
    mainWindow.close();
  } else {
    app.quit();
  }
});

function resolveDialogDefaultPath(rawPath) {
  if (!rawPath || typeof rawPath !== 'string') return undefined;
  let clean = rawPath.trim().replace(/^["']|["']$/g, '');
  if (!clean) return undefined;
  clean = path.normalize(clean);
  let cur = clean;
  while (cur) {
    try {
      if (fs.existsSync(cur)) {
        return cur;
      }
    } catch (_) {}
    const parent = path.dirname(cur);
    if (!parent || parent === cur) break;
    cur = parent;
  }
  return undefined;
}

ipcMain.handle('select-directory', async (event, defaultPath) => {
  if (!mainWindow) return null;
  let startPath = resolveDialogDefaultPath(defaultPath);
  if (startPath) {
    try {
      if (fs.statSync(startPath).isFile()) {
        startPath = path.dirname(startPath);
      }
    } catch (_) {}
  }
  const dialogOptions = {
    properties: ['openDirectory']
  };
  if (startPath) {
    dialogOptions.defaultPath = startPath;
  }
  const result = await dialog.showOpenDialog(mainWindow, dialogOptions);
  if (!result.canceled && result.filePaths.length > 0) {
    const picked = result.filePaths[0];
    try {
      await backendHttpRequest('POST', '/api/security/approve-path', { path: picked, kind: 'dir' });
    } catch (_) {}
    return picked;
  }
  return null;
});

ipcMain.handle('select-file', async (event, options = {}) => {
  if (!mainWindow) return null;
  const dialogOptions = {
    properties: ['openFile'],
    ...options
  };
  const startPath = resolveDialogDefaultPath(options.defaultPath);
  if (startPath) {
    dialogOptions.defaultPath = startPath;
  } else {
    delete dialogOptions.defaultPath;
  }
  const result = await dialog.showOpenDialog(mainWindow, dialogOptions);
  if (!result.canceled && result.filePaths.length > 0) {
    const picked = result.filePaths[0];
    try {
      await backendHttpRequest('POST', '/api/security/approve-path', { path: picked, kind: 'file' });
    } catch (_) {}
    return picked;
  }
  return null;
});

ipcMain.handle('api-request', async (event, opts = {}) => {
  return await backendHttpRequest(opts.method || 'GET', opts.endpoint || '', opts.body ?? null);
});

ipcMain.handle('get-backend-token', () => backendApiToken);

ipcMain.handle('open-path', async (event, targetPath) => {
  if (!targetPath) return false;
  try {
    if (fs.existsSync(targetPath)) {
      const stat = fs.statSync(targetPath);
      if (stat.isDirectory()) {
        await shell.openPath(targetPath);
      } else {
        // Target is a file (.exe, .txt, etc.) - show it in explorer without executing it!
        shell.showItemInFolder(targetPath);
      }
      return true;
    } else {
      const parent = path.dirname(targetPath);
      if (fs.existsSync(parent)) {
        await shell.openPath(parent);
        return true;
      }
    }
  } catch (err) {
    console.error('[Main] openPath error:', err);
  }
  return false;
});

ipcMain.handle('show-item-in-folder', async (event, itemPath) => {
  if (!itemPath) return false;
  try {
    if (fs.existsSync(itemPath)) {
      shell.showItemInFolder(itemPath);
      return true;
    } else {
      const parent = path.dirname(itemPath);
      if (fs.existsSync(parent)) {
        await shell.openPath(parent);
        return true;
      }
    }
  } catch (err) {
    console.error('[Main] showItemInFolder error:', err);
  }
  return false;
});

ipcMain.handle('open-external', async (event, url) => {
  if (!url || typeof url !== 'string') return false;
  const cleanUrl = url.trim();
  const lower = cleanUrl.toLowerCase();
  const isAllowed = lower.startsWith('http://') || lower.startsWith('https://') || lower.startsWith('steam://');
  if (!isAllowed) return false;
  try {
    await shell.openExternal(cleanUrl);
    return true;
  } catch (err) {
    console.error('[Main] openExternal error:', err);
    return false;
  }
});

ipcMain.handle('get-app-version', () => app.getVersion());
ipcMain.handle('get-initial-logs', () => logBuffer);
ipcMain.handle('is-source-mode', () => isSourceMode());
ipcMain.handle('is-portable', () => isPortable());

// Auto-updater IPC handlers
ipcMain.handle('set-beta-updates', async (event, enabled) => {
  betaUpdatesEnabled = Boolean(enabled);
  applyUpdaterChannelConfig();
  broadcastLog(`[AutoUpdater] Beta update channel ${betaUpdatesEnabled ? 'ENABLED' : 'DISABLED'}`, 'info');
  return { success: true, beta_updates: betaUpdatesEnabled };
});

ipcMain.handle('check-for-updates', async () => {
  const devConfigActive = hasDevUpdateConfig();
  if (!app.isPackaged && !devConfigActive) {
    return { status: 'dev-mode', message: 'Auto-updater is inactive in source/development mode.' };
  }
  if (!hasUpdateConfig()) {
    // Portable build: query GitHub API directly
    try {
      const releaseInfo = await checkGitHubRelease(betaUpdatesEnabled);
      if (releaseInfo.status === 'update-available') {
        return {
          status: 'portable-update-available',
          version: releaseInfo.version,
          releaseUrl: releaseInfo.releaseUrl,
          message: `New version v${releaseInfo.version} is available on GitHub!`
        };
      }
      return {
        status: 'up-to-date',
        message: 'Your standalone version is currently on the latest release.'
      };
    } catch (e) {
      return { status: 'up-to-date', message: 'Checked GitHub for updates.' };
    }
  }
  try {
    applyUpdaterChannelConfig();
    const result = await autoUpdater.checkForUpdates();
    return { status: 'success', updateInfo: result?.updateInfo };
  } catch (err) {
    const msg = err?.message || String(err);
    if (msg.includes('404') || msg.includes('HttpError: 404') || msg.includes('Cannot find latest') || msg.includes('ENOENT')) {
      return {
        status: 'no-release',
        message: 'No newer release published on GitHub yet (app is up to date).'
      };
    }
    return { status: 'error', error: msg };
  }
});

ipcMain.handle('start-download-update', async () => {
  if (!hasUpdateConfig()) {
    return { status: 'error', message: 'Download updater is only active in the installed build.' };
  }
  try {
    broadcastLog('[AutoUpdater] User triggered download: Fetching update package...', 'info');
    await autoUpdater.downloadUpdate();
    return { status: 'downloading' };
  } catch (err) {
    const msg = err?.message || String(err);
    broadcastLog(`[AutoUpdater] Download failed: ${msg}`, 'warning');
    return { status: 'error', error: msg };
  }
});

ipcMain.handle('restart-and-install-update', () => {
  // isSilent = true: Headless background install without wizard UI
  // isForceRunAfter = true: Automatically relaunches the updated application in the same location
  autoUpdater.quitAndInstall(true, true);
});

// Achievement Overlay IPCs
ipcMain.on('show-achievement-overlay', (event, data) => {
  if (!overlayWindow || overlayWindow.isDestroyed()) {
    createOverlayWindow();
  }
  if (overlayWindow && overlayWindow.webContents) {
    overlayWindow.webContents.send('achievement-popup', data);
    overlayWindow.showInactive();
  }
});

ipcMain.on('hide-achievement-overlay', () => {
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    overlayWindow.hide();
  }
});

app.whenReady().then(() => {
  createWindow();
  createOverlayWindow();
  startBackend();
  setupAutoUpdater();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

app.on('will-quit', () => {
  if (pythonProcess) {
    console.log('[Main] Terminating Python backend process...');
    pythonProcess.kill();
    pythonProcess = null;
  }
});

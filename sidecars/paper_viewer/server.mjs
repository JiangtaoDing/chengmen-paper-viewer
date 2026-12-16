/**
 * Native Antigravity UI Sidecar for Chengmen Paper Viewer.
 *
 * - Listens strictly on loopback 127.0.0.1:${ANTIGRAVITY_SIDECAR_WEB_PORT}.
 * - Drives a persistent stdio child of `mcp_server.py` sharing the exact same
 *   plugin data directory (`~/.gemini/antigravity/plugin_data/chengmen-paper-viewer`),
 *   so `open_paper` tool calls in chat and the UI Plugins side pane stay synced.
 * - Serves `/`, `/ui.html`, `/preload.js`, `/healthz`, `/_chengmen_rpc`, and
 *   standard `/_sidecar/*` Agent API endpoints (`window.sidecar.agent.sendMessage`).
 */

import { execFile, execFileSync, spawn } from 'node:child_process';
import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = resolve(__dirname, '..', '..');
const MCP_SERVER_PY = join(PLUGIN_ROOT, 'mcp_server.py');
const PAPER_VIEWER_PY = join(PLUGIN_ROOT, 'paper_viewer.py');
const PAPER_LOCK_PY = join(PLUGIN_ROOT, 'paper_lock.py');
const PAPER_COLLAB_PY = join(PLUGIN_ROOT, 'paper_collab.py');
const VENUE_REFS_PY = join(PLUGIN_ROOT, 'venue_refs.py');
const PAPER_UPDATER_PY = join(PLUGIN_ROOT, 'paper_updater.py');
const PLUGIN_JSON = join(PLUGIN_ROOT, 'plugin.json');
const SIDECAR_BRIDGE_JS = join(__dirname, 'sidecar_bridge.js');

function readPluginVersion() {
  try {
    const raw = readFileSync(PLUGIN_JSON, 'utf-8').replace(/^\uFEFF/, '').replace(/,\s*([}\]])/g, '$1');
    const obj = JSON.parse(raw);
    return String(obj?.version || '0.0.0').trim() || '0.0.0';
  } catch {
    return '0.0.0';
  }
}

const BIND_HOST = '127.0.0.1';
const PORT = parseInt(process.env.ANTIGRAVITY_SIDECAR_WEB_PORT || '18788', 10);
const UI_TOKEN = (
  process.env.ANTIGRAVITY_SIDECAR_UI_TOKEN ||
  process.env.ANTIGRAVITY_SIDECAR_AUTH_TOKEN ||
  process.env.ANTIGRAVITY_SIDECAR_WEB_TOKEN ||
  ''
).trim();
const RPC_TOKEN = randomBytes(24).toString('hex');
const INSTANCE_ID = randomBytes(8).toString('hex');

function resolvePythonExe() {
  if (process.env.CHENGMEN_PYTHON && process.env.CHENGMEN_PYTHON.trim()) {
    return process.env.CHENGMEN_PYTHON.trim();
  }
  const candidates = [];
  if (process.env.VIRTUAL_ENV) {
    candidates.push(
      join(process.env.VIRTUAL_ENV, 'Scripts', 'python.exe'),
      join(process.env.VIRTUAL_ENV, 'bin', 'python3'),
      join(process.env.VIRTUAL_ENV, 'bin', 'python'),
    );
  }
  if (process.env.CONDA_PREFIX) {
    candidates.push(
      join(process.env.CONDA_PREFIX, 'python.exe'),
      join(process.env.CONDA_PREFIX, 'bin', 'python'),
    );
  }
  if (process.platform === 'win32') {
    candidates.push('python', 'python3');
  } else {
    candidates.push('python3', 'python');
  }
  for (const cand of candidates) {
    try {
      execFileSync(cand, ['-c', 'import pymupdf'], {
        stdio: 'ignore',
        timeout: 4000,
        windowsHide: true,
      });
      return cand;
    } catch {
      // try next candidate
    }
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

const PYTHON_EXE = resolvePythonExe();

function resolveDataDir() {
  if (process.env.PLUGIN_DATA && process.env.PLUGIN_DATA.trim()) {
    return process.env.PLUGIN_DATA.trim();
  }
  const agyPluginDataParent = join(homedir(), '.gemini', 'antigravity', 'plugin_data');
  if (existsSync(agyPluginDataParent)) {
    return join(agyPluginDataParent, 'chengmen-paper-viewer');
  }
  return join(homedir(), '.chengmen_paper_viewer');
}

const DATA_DIR = resolveDataDir();

function loadPreloadJs() {
  const candidates = [
    join(homedir(), '.gemini', 'config', 'node_modules', 'sidecar_sdk', 'preload.js'),
    join(homedir(), '.gemini', 'antigravity', 'lib', 'node_modules', 'sidecar_sdk', 'preload.js'),
    join(process.cwd(), '..', '..', 'node_modules', 'sidecar_sdk', 'preload.js'),
  ];
  for (const p of candidates) {
    try {
      if (existsSync(p)) return readFileSync(p, 'utf-8');
    } catch {
      // try next
    }
  }
  return '// Antigravity sidecar preload stub\n';
}

const PRELOAD_JS = loadPreloadJs();

const HEAD_SHIELD_INJECT = `<script src="/preload.js"></script>
  <script>window.__CHENGMEN_RPC_TOKEN__ = ${JSON.stringify(RPC_TOKEN)};</script>
  <style>
    /* Shield viewer variables on <body> so preload.js theme-change on <html> never darkens contrast */
    :root, body {
      color-scheme: dark;
    }
    body {
      --bg: #1a1c20;
      --toolbar: #25282e;
      --panel: #202228;
      --card: #282b33;
      --cm-popover-bg: #252830;
      --popover-bg: #252830;
      --card-hover: #2f333d;
      --card-active: #2a354a;
      --border: #3a3e47;
      --border-subtle: #333845;
      --text: #eaecef;
      --zh-text: #eef1f6;
      --muted: #98a0ad;
      --tertiary: #7f8794;
      --accent: #6aa1ff;
      --accent-soft: rgba(106, 161, 255, 0.16);
      --todo: #f6b73c;
      --todo-soft: rgba(246, 183, 60, 0.16);
      --btn-bg: #32363f;
      --btn-hover: #404550;
      background: var(--bg) !important;
      color: var(--text) !important;
      font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", Roboto, sans-serif) !important;
    }
    select {
      color-scheme: dark;
      background-color: var(--btn-bg);
      color: var(--text);
    }
    select option, select optgroup {
      background-color: #25282e;
      color: #eaecef;
    }
    [data-theme="light"], [data-theme="light"] body {
      color-scheme: light;
    }
    [data-theme="light"] body {
      --bg: #f4f6f9;
      --toolbar: #ffffff;
      --panel: #f8f9fb;
      --card: #ffffff;
      --cm-popover-bg: #ffffff;
      --popover-bg: #ffffff;
      --card-hover: #eef2f7;
      --card-active: rgba(37, 99, 235, 0.10);
      --border: #d5dbe4;
      --border-subtle: #e2e8f0;
      --text: #1b2230;
      --zh-text: #1f2937;
      --muted: #5f6b7d;
      --tertiary: #7a8599;
      --accent: #2563eb;
      --accent-soft: rgba(37, 99, 235, 0.12);
      --btn-bg: #eef2f7;
      --btn-hover: #dde4ee;
      background: var(--bg) !important;
      color: var(--text) !important;
      font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", Roboto, sans-serif) !important;
    }
    [data-theme="light"] select {
      color-scheme: light;
    }
    [data-theme="light"] select option, [data-theme="light"] select optgroup {
      background-color: #ffffff;
      color: #1b2230;
    }
  </style>`;

// ---- Persistent stdio bridge to mcp_server.py ----

let pyProc = null;
let pyProcCodeFingerprint = '';
let pyProcViewerHash = '';
let workerNeedsRestart = false;
let nextRpcId = 1;
const pendingRpc = new Map();

function safeTokenEqual(a, b) {
  const sa = String(a || '');
  const sb = String(b || '');
  if (!sa || !sb) return false;
  const ba = Buffer.from(sa, 'utf-8');
  const bb = Buffer.from(sb, 'utf-8');
  if (ba.length !== bb.length) return false;
  return timingSafeEqual(ba, bb);
}

function isValidPortStr(portStr) {
  if (!/^\d{1,5}$/.test(portStr)) return false;
  const n = Number(portStr);
  return Number.isInteger(n) && n >= 1 && n <= 65535;
}

function extractHostnameFromHostHeader(rawHost) {
  const s = String(rawHost || '').trim().toLowerCase();
  if (!s || /[\s/\\@#?]/.test(s)) return '';
  if (s.startsWith('[')) {
    const close = s.indexOf(']');
    if (close < 0) return '';
    const inner = s.slice(1, close);
    if (!inner || !inner.includes(':') || inner.includes('[') || inner.includes(']')) return '';
    const rest = s.slice(close + 1);
    if (rest) {
      if (!rest.startsWith(':') || !isValidPortStr(rest.slice(1))) return '';
    }
    return inner;
  }
  if (s.includes('[') || s.includes(']')) return '';
  const colon = s.indexOf(':');
  if (colon >= 0) {
    if (s.lastIndexOf(':') !== colon) return '';
    const portPart = s.slice(colon + 1);
    if (!isValidPortStr(portPart)) return '';
    return s.slice(0, colon);
  }
  return s;
}

const DNS_PREFIX_RE = /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$/;
const INTERNAL_PREFIX_RE = /^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?)*$/;

function hasValidSubdomain(host, suffix, { allowUnderscore = false } = {}) {
  if (!host.endsWith(suffix)) return false;
  const prefix = host.slice(0, -suffix.length);
  const re = allowUnderscore ? INTERNAL_PREFIX_RE : DNS_PREFIX_RE;
  return Boolean(prefix) && re.test(prefix);
}

function isLoopbackHostname(host) {
  if (!host) return false;
  if (
    host === '127.0.0.1'
    || host === 'localhost'
    || host === '::1'
    || host === '::ffff:127.0.0.1'
    || /^::ffff:7f[0-9a-f]{2}:[0-9a-f]{1,4}$/.test(host)
    || /^127\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)$/.test(host)
  ) {
    return true;
  }
  return hasValidSubdomain(host, '.localhost');
}

function isInternalSidecarHostname(host) {
  if (isLoopbackHostname(host)) return true;
  if (
    host === 'chengmen-paper-viewer'
    || host === 'paper_viewer'
    || host === 'chengmen-paper-viewer.paper_viewer'
  ) {
    return true;
  }
  return (
    hasValidSubdomain(host, '.internal', { allowUnderscore: true })
    || hasValidSubdomain(host, '.antigravity', { allowUnderscore: true })
    || hasValidSubdomain(host, '.sidecar', { allowUnderscore: true })
    || hasValidSubdomain(host, '.chengmen-paper-viewer', { allowUnderscore: true })
  );
}

function hasValidAuthToken(req, url) {
  const rpcHdr = typeof req.headers['x-chengmen-token'] === 'string' ? req.headers['x-chengmen-token'].trim() : '';
  if (rpcHdr && safeTokenEqual(rpcHdr, RPC_TOKEN)) {
    return true;
  }
  if (UI_TOKEN) {
    const hdr = req.headers['x-sidecar-token'];
    const provided =
      (typeof hdr === 'string' ? hdr.trim() : '') || (url ? (url.searchParams.get('token') || '').trim() : '');
    if (provided && safeTokenEqual(provided, UI_TOKEN)) {
      return true;
    }
  }
  return false;
}

function isValidLoopbackHost(req, url) {
  // Requests carrying Antigravity's authenticated UI_TOKEN or per-instance RPC_TOKEN
  // cannot be forged by DNS-rebinding pages (covers local & remote Antigravity gateways).
  if (hasValidAuthToken(req, url)) return true;
  const host = extractHostnameFromHostHeader(req.headers.host);
  if (isInternalSidecarHostname(host)) return true;
  console.warn(`[chengmen-sidecar] rejected Host header: ${JSON.stringify(req.headers.host || '')} path=${JSON.stringify(req.url || '')}`);
  return false;
}

function retirePythonWorker(proc) {
  if (!proc || proc.killed || proc.exitCode !== null) return;
  // Close stdin first so mcp_server.py finishes in-flight local_pool/proxy_pool tasks cleanly before exiting
  try {
    if (proc.stdin && !proc.stdin.destroyed) {
      proc.stdin.end();
    }
  } catch {
    // ignore
  }
  const forceKill = setTimeout(() => {
    try {
      if (!proc.killed && proc.exitCode === null) proc.kill();
    } catch {
      // ignore
    }
  }, 3500);
  if (typeof forceKill.unref === 'function') forceKill.unref();
}

function recyclePythonWorkerIfIdle() {
  if (!workerNeedsRestart || !pyProc || pyProc.killed || pyProc.exitCode !== null) return;
  if (pendingRpc.size > 0 || (pyProc._orphanedIds && pyProc._orphanedIds.size > 0)) return;
  const old = pyProc;
  pyProc = null;
  workerNeedsRestart = false;
  retirePythonWorker(old);
}

function getWorkerCodeFingerprint() {
  const parts = [`ver:${readPluginVersion()}`];
  for (const p of [MCP_SERVER_PY, PAPER_VIEWER_PY, PAPER_LOCK_PY, PAPER_COLLAB_PY, VENUE_REFS_PY, PAPER_UPDATER_PY, PLUGIN_JSON, SIDECAR_BRIDGE_JS]) {
    try {
      const st = statSync(p);
      parts.push(`${st.mtimeMs}:${st.size}`);
    } catch {
      parts.push('missing');
    }
  }
  return parts.join('|');
}

function getViewerContentHash() {
  try {
    const raw = readFileSync(PAPER_VIEWER_PY);
    const hasNull = raw.includes(0);
    const norm = hasNull
      ? raw
      : Buffer.from(raw.toString('binary').replace(/\r\n/g, '\n').replace(/\r/g, '\n'), 'binary');
    return createHash('sha256').update(norm).digest('hex').slice(0, 12);
  } catch {
    return '';
  }
}

function ensurePythonWorker({ forceIfStale = false } = {}) {
  const curFp = getWorkerCodeFingerprint();
  const viewerHashComputed = forceIfStale || !pyProc || pyProc.killed || pyProc.exitCode !== null;
  const curViewerHash = viewerHashComputed ? getViewerContentHash() : pyProcViewerHash;
  const isStale = workerNeedsRestart
    || (curFp !== pyProcCodeFingerprint)
    || (forceIfStale && Boolean(curViewerHash) && curViewerHash !== pyProcViewerHash);
  if (pyProc && !pyProc.killed && pyProc.exitCode === null) {
    if (!isStale) {
      return pyProc;
    }
    if (pendingRpc.size > 0 || (pyProc._orphanedIds && pyProc._orphanedIds.size > 0)) {
      workerNeedsRestart = true;
      return pyProc;
    }
    const old = pyProc;
    pyProc = null;
    retirePythonWorker(old);
  }
  workerNeedsRestart = false;
  pyProcCodeFingerprint = curFp;
  pyProcViewerHash = viewerHashComputed ? curViewerHash : getViewerContentHash();
  const child = spawn(
    PYTHON_EXE,
    ['-B', MCP_SERVER_PY, '--data-dir', DATA_DIR, '--host-mode', 'app'],
    {
      cwd: PLUGIN_ROOT,
      env: {
        ...process.env,
        PYTHONIOENCODING: 'utf-8',
        PYTHONUTF8: '1',
        CHENGMEN_BRIDGE_JS_PATH: SIDECAR_BRIDGE_JS,
        CHENGMEN_SIDECAR_PID: String(process.pid),
      },
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    },
  );
  if (child.stdin) {
    child.stdin.on('error', () => {});
  }

  const rl = createInterface({ input: child.stdout, crlfDelay: Infinity });
  child._orphanedIds = new Set();
  rl.on('line', (line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    try {
      const msg = JSON.parse(trimmed);
      if (msg && msg.id !== undefined) {
        if (pendingRpc.has(msg.id)) {
          const entry = pendingRpc.get(msg.id);
          pendingRpc.delete(msg.id);
          clearTimeout(entry.timer);
          entry.resolve(msg);
        } else if (child._orphanedIds) {
          child._orphanedIds.delete(msg.id);
        }
        if (workerNeedsRestart && pendingRpc.size === 0 && (!child._orphanedIds || child._orphanedIds.size === 0)) {
          setImmediate(recyclePythonWorkerIfIdle);
        }
      }
    } catch (err) {
      console.error('[chengmen-sidecar] invalid JSON from mcp_server.py:', err);
    }
  });

  child.stderr.on('data', (chunk) => {
    const s = chunk.toString('utf-8').trim();
    if (s) console.error('[chengmen-sidecar][py]', s);
  });

  const rejectPendingForChild = (err) => {
    for (const [id, entry] of pendingRpc.entries()) {
      if (entry.child !== child) continue;
      pendingRpc.delete(id);
      clearTimeout(entry.timer);
      entry.reject(err);
    }
  };

  child.on('error', (err) => {
    if (pyProc === child) pyProc = null;
    rejectPendingForChild(new Error(`mcp_server.py spawn error: ${err?.message || err}`));
  });

  child.on('exit', (code, sig) => {
    if (pyProc === child) pyProc = null;
    rejectPendingForChild(new Error(`mcp_server.py exited (code=${code}, sig=${sig})`));
  });

  pyProc = child;
  return child;
}

function callMcpRpc(method, params = {}, timeoutMs = 65000, { forceIfStale = false } = {}) {
  return new Promise((resolve, reject) => {
    let child;
    try {
      child = ensurePythonWorker({ forceIfStale });
    } catch (err) {
      reject(err);
      return;
    }
    const id = nextRpcId++;
    const timer = setTimeout(() => {
      pendingRpc.delete(id);
      if (child._orphanedIds) child._orphanedIds.add(id);
      const orphanDecay = setTimeout(() => {
        if (child._orphanedIds) child._orphanedIds.delete(id);
        if (workerNeedsRestart && pendingRpc.size === 0 && (!child._orphanedIds || child._orphanedIds.size === 0)) {
          recyclePythonWorkerIfIdle();
        }
      }, 15000);
      if (typeof orphanDecay.unref === 'function') orphanDecay.unref();
      reject(new Error(`MCP RPC '${method}' timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    pendingRpc.set(id, { resolve, reject, timer, child });
    const payload = JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n';
    child.stdin.write(payload, 'utf-8', (err) => {
      if (err) {
        pendingRpc.delete(id);
        clearTimeout(timer);
        if (workerNeedsRestart && pendingRpc.size === 0) {
          setImmediate(recyclePythonWorkerIfIdle);
        }
        reject(err);
      }
    });
  });
}

// ---- Sidecar Agent API helper ----

function execAgentApi(args, { projectId } = {}) {
  return new Promise((resolve, reject) => {
    const env = { ...process.env };
    if (projectId) env.ANTIGRAVITY_PROJECT_ID = projectId;
    const exe = process.env.ANTIGRAVITY_AGENTAPI_EXE;
    const file = exe || 'agentapi';
    const execArgs = exe ? ['agentapi', ...args] : args;

    execFile(
      file,
      execArgs,
      {
        encoding: 'utf-8',
        env,
        timeout: 30000,
        maxBuffer: 4 * 1024 * 1024,
        windowsHide: true,
      },
      (err, stdout, stderr) => {
        if (err) {
          reject(new Error((stderr || stdout || err.message || String(err)).trim()));
          return;
        }
        const trimmed = (stdout || '').trim();
        if (!trimmed) {
          resolve({});
          return;
        }
        try {
          resolve(JSON.parse(trimmed));
        } catch {
          resolve({ ok: true, output: trimmed });
        }
      },
    );
  });
}

function sendJson(res, status, obj) {
  const buf = Buffer.from(JSON.stringify(obj), 'utf-8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'Content-Length': String(buf.length),
  });
  res.end(buf);
}

function readBody(req, limitBytes = 12 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > limitBytes) {
        reject(new Error('Payload too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

const IDE_SCHEME_ORIGIN_RE = /^(plugin|vscode-webview|antigravity):\/\/([a-z0-9._-]+)(?::(\d{1,5}))?$/;

function isIdeSchemeOrigin(rawOrigin) {
  const origin = String(rawOrigin || '').trim().toLowerCase();
  const m = IDE_SCHEME_ORIGIN_RE.exec(origin);
  if (!m) return false;
  if (m[3] !== undefined && !isValidPortStr(m[3])) return false;
  return true;
}

function isLoopbackHttpOrigin(rawOrigin) {
  const origin = String(rawOrigin || '').trim().toLowerCase();
  if (!origin) return false;
  try {
    const u = new URL(origin);
    if (u.protocol === 'http:' || u.protocol === 'https:') {
      return isLoopbackHostname(u.hostname.replace(/^\[|\]$/g, ''));
    }
  } catch {
    return false;
  }
  return false;
}

function isSidecarOriginAllowed(req, hasValidToken = false) {
  const origin = String(req.headers.origin || '').trim().toLowerCase();
  const secFetchSite = String(req.headers['sec-fetch-site'] || '').trim().toLowerCase();
  // Custom IDE webview protocols (plugin://, vscode-webview://, antigravity://)
  if (origin && isIdeSchemeOrigin(origin)) return true;
  // SafeContentFrame blob: documents have opaque Origin: null (Chromium sends Sec-Fetch-Site: cross-site)
  // and authenticate via X-Sidecar-Token / X-Chengmen-Token.
  if (origin === 'null' && hasValidToken) return true;
  // Never allow browser cross-site requests on HTTP(S) or unauthenticated opaque origins
  if (secFetchSite && secFetchSite !== 'same-origin' && secFetchSite !== 'none') {
    return false;
  }
  if (origin) {
    if (isLoopbackHttpOrigin(origin)) return true;
    // Remote Antigravity hosts forward same-origin HTTPS requests with X-Sidecar-Token
    if (hasValidToken) return true;
    return false;
  }
  return true;
}

function isSidecarTokenValid(req, url) {
  if (hasValidAuthToken(req, url)) {
    return true;
  }
  if (UI_TOKEN) {
    return false;
  }
  // When UI_TOKEN is unset, fail closed for any cross-origin / headerless request
  const origin = String(req.headers.origin || '').trim().toLowerCase();
  if (origin) {
    return isIdeSchemeOrigin(origin) || isLoopbackHttpOrigin(origin);
  }
  const referer = String(req.headers.referer || '').trim().toLowerCase();
  if (referer) {
    try {
      const u = new URL(referer);
      return isLoopbackHttpOrigin(u.origin) || isIdeSchemeOrigin(`${u.protocol}//${u.host}`);
    } catch {
      return false;
    }
  }
  return false;
}

const server = createServer(async (req, res) => {
  try {
  let url;
  try {
    url = new URL(req.url || '/', `http://${BIND_HOST}:${PORT}`);
  } catch {
    sendJson(res, 400, { ok: false, error: 'Invalid request URL' });
    return;
  }
  const pathname = url.pathname;

  if (req.method === 'GET' && pathname === '/preload.js') {
    res.writeHead(200, {
      'Content-Type': 'application/javascript; charset=utf-8',
      'Cache-Control': 'no-store',
    });
    res.end(PRELOAD_JS);
    return;
  }

  if (!isValidLoopbackHost(req, url)) {
    sendJson(res, 403, { ok: false, error: 'Forbidden: invalid Host header' });
    return;
  }

  if (req.method === 'GET' && pathname === '/healthz') {
    sendJson(res, 200, {
      ok: true,
      version: readPluginVersion(),
      instanceId: INSTANCE_ID,
      python: PYTHON_EXE,
      dataDir: DATA_DIR,
      mcpServerExists: existsSync(MCP_SERVER_PY),
    });
    return;
  }

  if (req.method === 'POST' && pathname === '/_chengmen_restart') {
    const tok = req.headers['x-chengmen-token'];
    if (typeof tok !== 'string' || !safeTokenEqual(tok.trim(), RPC_TOKEN)) {
      sendJson(res, 403, { error: { code: 403, message: 'Forbidden: invalid X-Chengmen-Token' } });
      return;
    }
    sendJson(res, 200, { ok: true, restarting: true, version: readPluginVersion(), instanceId: INSTANCE_ID });
    setTimeout(() => {
      try {
        shutdown();
      } catch {
        process.exit(0);
      }
    }, 300);
    return;
  }

  if (req.method === 'POST' && pathname === '/_chengmen_rpc') {
    const tok = req.headers['x-chengmen-token'];
    if (typeof tok !== 'string' || !safeTokenEqual(tok.trim(), RPC_TOKEN)) {
      sendJson(res, 403, { error: { code: 403, message: 'Forbidden: invalid X-Chengmen-Token' } });
      return;
    }
    try {
      const raw = await readBody(req);
      const body = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
      if (!body || typeof body.name !== 'string') {
        sendJson(res, 400, { error: { code: 400, message: 'Missing tool name' } });
        return;
      }
      const rpcTimeout = (
        body.name === 'app_compile_tex'
        || body.name === 'app_git_sync'
        || body.name === 'app_build_diff_pdf'
        || body.name === 'app_search_venue_refs'
        || body.name === 'app_download_venue_ref'
        || body.name === 'app_updater'
      ) ? 130000 : 65000;
      const rpcResp = await callMcpRpc('tools/call', {
        name: body.name,
        arguments: body.arguments && typeof body.arguments === 'object' ? body.arguments : {},
      }, rpcTimeout);
      if (body.name === 'app_updater') {
        const act = String(body.arguments?.action || '').toLowerCase();
        const sc = rpcResp?.result?.structuredContent;
        if ((act === 'apply' || act === 'rollback') && sc && sc.ok && !sc.already_latest) {
          workerNeedsRestart = true;
          setTimeout(recyclePythonWorkerIfIdle, 20);
        }
      }
      sendJson(res, 200, rpcResp);
    } catch (err) {
      sendJson(res, 500, { error: { code: 500, message: String(err?.message || err) } });
    }
    return;
  }

  if (req.method === 'POST' && pathname.startsWith('/_sidecar/')) {
    const ctype = String(req.headers['content-type'] || '').trim().toLowerCase();
    if (!ctype.startsWith('application/json')) {
      sendJson(res, 415, { ok: false, error: 'Content-Type must be application/json' });
      return;
    }
    const authed = hasValidAuthToken(req, url);
    if (!isSidecarOriginAllowed(req, authed) || !isSidecarTokenValid(req, url)) {
      sendJson(res, 401, { ok: false, error: 'unauthorized' });
      return;
    }
    try {
      const raw = await readBody(req, 2 * 1024 * 1024);
      const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
      if (pathname === '/_sidecar/get-conversation-metadata') {
        if (!data.conversationId) {
          sendJson(res, 400, { error: 'missing conversationId' });
          return;
        }
        const out = await execAgentApi(['get-conversation-metadata', String(data.conversationId)]);
        sendJson(res, 200, out);
        return;
      }
      if (pathname === '/_sidecar/send-message') {
        if (!data.conversationId || !data.message) {
          sendJson(res, 400, { error: 'missing conversationId or message' });
          return;
        }
        const args = ['send-message'];
        if (data.title) args.push('--title', String(data.title));
        args.push(String(data.conversationId), String(data.message));
        const out = await execAgentApi(args, { projectId: data.projectId });
        sendJson(res, 200, out);
        return;
      }
      if (pathname === '/_sidecar/new-conversation') {
        if (!data.message) {
          sendJson(res, 400, { error: 'missing message' });
          return;
        }
        const args = ['new-conversation', '--model', String(data.model || 'flash'), String(data.message)];
        const out = await execAgentApi(args, { projectId: data.projectId });
        sendJson(res, 200, out);
        return;
      }
      sendJson(res, 404, { error: 'unknown sidecar endpoint' });
    } catch (err) {
      sendJson(res, 500, { error: String(err?.message || err) });
    }
    return;
  }

  if (req.method === 'GET' && (pathname === '/' || pathname === '/index.html' || pathname === '/ui.html')) {
    try {
      const rpcResp = await callMcpRpc('resources/read', { uri: 'ui://chengmen/viewer.html' }, 15000, { forceIfStale: true });
      const rawHtml = rpcResp?.result?.contents?.[0]?.text || '';
      if (!rawHtml) {
        throw new Error('Empty viewer HTML returned by mcp_server.py');
      }
      const html = rawHtml.replace('<meta charset="UTF-8" />', () => `<meta charset="UTF-8" />\n  ${HEAD_SHIELD_INJECT}`);
      const buf = Buffer.from(html, 'utf-8');
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Cache-Control': 'no-store, no-cache, must-revalidate',
        'Content-Length': String(buf.length),
      });
      res.end(buf);
    } catch (err) {
      res.writeHead(500, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Failed to render Chengmen Paper Viewer: ' + String(err?.message || err));
    }
    return;
  }

  res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
  res.end('Not found');
  } catch (err) {
    if (!res.headersSent) {
      try {
        sendJson(res, 500, { ok: false, error: String(err?.message || 'Internal server error') });
      } catch {}
    } else {
      try { res.end(); } catch {}
    }
  }
});

ensurePythonWorker();

server.listen(PORT, BIND_HOST, () => {
  console.log(`[chengmen-paper-viewer] sidecar listening on http://${BIND_HOST}:${PORT} (python=${PYTHON_EXE}, data=${DATA_DIR})`);
});

let shuttingDown = false;
function shutdown() {
  if (shuttingDown) return;
  shuttingDown = true;
  if (pyProc && !pyProc.killed) {
    try {
      pyProc.kill();
    } catch {
      // ignore
    }
  }
  if (typeof server.closeAllConnections === 'function') {
    try {
      server.closeAllConnections();
    } catch {
      // ignore
    }
  }
  const forceExit = setTimeout(() => process.exit(0), 1000);
  if (typeof forceExit.unref === 'function') forceExit.unref();
  server.close(() => process.exit(0));
}

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, shutdown);
}
process.on('exit', () => {
  if (pyProc && !pyProc.killed) {
    try {
      pyProc.kill();
    } catch {
      // ignore
    }
  }
});

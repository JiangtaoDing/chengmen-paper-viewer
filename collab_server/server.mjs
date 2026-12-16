#!/usr/bin/env node
/**
 * Chengmen Paper Viewer — Multi-User Real-Time & Async Collaboration Server (v0.6.0)
 *
 * Zero npm dependencies (pure Node.js 18+/20+ ESM + Python mcp_server.py worker).
 * Features:
 *   - Multi-project rooms with cryptographic role tokens (owner / editor / commenter / viewer)
 *   - RFC 6455 WebSocket live OT co-editing + online collaborator presence & cursor tracking
 *   - TeXPage-style Async Personal Drafts + Isolated Personal Preview PDF + 3-Way Merge Commit
 *   - Live broadcasts for review comments, PDF recompilation, and Diff PDF generation
 *   - Hardened `-no-shell-escape` + `openin_any=p` / `openout_any=p` local or Docker sandbox compilation
 *
 * Usage:
 *   node collab_server/server.mjs --pdf /path/to/main.pdf --host 0.0.0.0 --port 8790
 */

import { execFileSync, spawn } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir, networkInterfaces } from 'node:os';
import { basename, dirname, isAbsolute, join, relative, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

import { computeMinimalOp, isNoopOp, RoomCollabEngine, threeWayMerge } from './collab_engine.mjs';
import { authorizeAndScopeToolCall, roleAtLeast, RoomRegistry, safeTokenEqual } from './rooms.mjs';
import {
  clearUserCompileCache,
  compileDraftPreviewInSandbox,
  CompileScheduler,
  compileSharedInSandbox,
  compileUserIsolatedInSandbox,
  publishUserBuildToShared,
  safeUserSlug,
  userBuildDirFor,
} from './sandbox_compiler.mjs';
import { attachWebSocketServer } from './ws_lite.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = resolve(__dirname, '..');
const MCP_SERVER_PY = join(PLUGIN_ROOT, 'mcp_server.py');
const PAPER_VIEWER_PY = join(PLUGIN_ROOT, 'paper_viewer.py');
const PAPER_LOCK_PY = join(PLUGIN_ROOT, 'paper_lock.py');
const PAPER_COLLAB_PY = join(PLUGIN_ROOT, 'paper_collab.py');
const VENUE_REFS_PY = join(PLUGIN_ROOT, 'venue_refs.py');
const PAPER_UPDATER_PY = join(PLUGIN_ROOT, 'paper_updater.py');
const COLLAB_BRIDGE_JS = join(__dirname, 'collab_bridge.js');
const PLUGIN_JSON = join(PLUGIN_ROOT, 'plugin.json');

function readPluginVersion() {
  try {
    const raw = readFileSync(PLUGIN_JSON, 'utf-8').replace(/^\uFEFF/, '').replace(/,\s*([}\]])/g, '$1');
    const obj = JSON.parse(raw);
    return String(obj?.version || '0.0.0').trim() || '0.0.0';
  } catch {
    return '0.0.0';
  }
}

const SERVER_VERSION = readPluginVersion();
const SERVER_HASH_FILES = [
  'server.mjs',
  'collab_engine.mjs',
  'ws_lite.mjs',
  'rooms.mjs',
  'sandbox_compiler.mjs',
];

export function computeServerCodeHash() {
  const h = createHash('sha256');
  for (const fn of SERVER_HASH_FILES) {
    const fp = join(__dirname, fn);
    h.update(fn);
    h.update('\0');
    try {
      h.update(readFileSync(fp));
    } catch {
      h.update('missing');
    }
    h.update('\0');
  }
  return h.digest('hex').slice(0, 12);
}

const SERVER_CODE_HASH = computeServerCodeHash();

function escapeHtml(raw) {
  return String(raw ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function normalizeRunBibtexParam(val, defaultVal = 'auto') {
  if (val === undefined || val === null || val === '') return defaultVal;
  if (val === true || val === 'true') return true;
  if (val === false || val === 'false') return false;
  if (String(val).trim().toLowerCase() === 'auto') return 'auto';
  return defaultVal;
}

function resolveRootTexName(room) {
  const fallback = basename(room.pdfPath, '.pdf') + '.tex';
  const stem = basename(room.pdfPath, '.pdf');
  const paperDir = resolve(room.paperDir);
  const zhCandidates = [
    join(paperDir, '.paper_viewer', `${stem}_zh.json`),
    join(paperDir, `${stem}_zh.json`),
  ];
  for (const zp of zhCandidates) {
    if (!existsSync(zp)) continue;
    try {
      const raw = JSON.parse(readFileSync(zp, 'utf-8').replace(/^\uFEFF/, ''));
      const hint = typeof raw?.tex === 'string' ? raw.tex.trim() : '';
      if (!hint) continue;
      const cand = isAbsolute(hint) ? resolve(hint) : resolve(paperDir, hint);
      const rel = relative(paperDir, cand);
      if (rel && !rel.startsWith('..') && !isAbsolute(rel) && cand.toLowerCase().endsWith('.tex') && existsSync(cand)) {
        const cleanRel = rel.replace(/\\/g, '/');
        const segs = cleanRel.toLowerCase().split('/');
        if (!segs.includes('.paper_viewer') && !segs.includes('.git')) {
          return cleanRel;
        }
      }
    } catch {}
  }
  return fallback;
}

export function syncPostSaveToEngine(engine, normRel, { user = 'Editor', prevDiskText = null, preSaveRev = null, preSaveContent = null, savedMtime = null } = {}) {
  const curDoc = engine.getDoc(normRel);
  if (preSaveRev !== null && curDoc && curDoc.rev > preSaveRev) {
    // Concurrent WS OT edits arrived while worker app_save_tex was in flight; preserve them!
    let diskText = '';
    let diskStat = null;
    try {
      diskStat = statSync(curDoc.absPath);
      diskText = readFileSync(curDoc.absPath, 'utf-8').replace(/^\uFEFF/, '').replace(/\r\n/g, '\n');
    } catch {
      diskText = curDoc.content;
    }
    // Consume the app_save_tex disk write into lastDisk* BEFORE calling flushDoc() so
    // flushDoc() does not treat the same write as a brand-new external edit and double-merge/wipe OT.
    if (diskStat) {
      curDoc.lastDiskContent = diskText;
      curDoc.lastDiskMtimeMs = diskStat.mtimeMs;
      curDoc.lastDiskSize = diskStat.size;
    }
    const baseText = typeof preSaveContent === 'string' ? preSaveContent : curDoc.content;
    let reason = `${user} 保存已保留并发协同编辑`;
    if (diskText !== baseText && diskText !== curDoc.content) {
      const merged = threeWayMerge(baseText, diskText, curDoc.content, {
        oursLabel: `${user} 保存稿`,
        theirsLabel: '并发协同编辑',
      });
      const nextText = merged.merged.replace(/\r\n/g, '\n');
      const op = computeMinimalOp(curDoc.content, nextText);
      if (!isNoopOp(op)) {
        const prevText = curDoc.content;
        curDoc.content = nextText;
        curDoc.rev += 1;
        curDoc.history.push({ rev: curDoc.rev, op, clientId: 'system:save-merge', user, ts: Date.now() });
        if (curDoc.history.length > 600) curDoc.history.shift();
        engine._recordAttribution(curDoc.relPath, prevText, op, { user, rev: curDoc.rev });
      }
      reason = merged.hasConflicts ? `${user} 保存与并发编辑存在冲突，已保留标记` : `${user} 保存并与并发编辑自动合并`;
    }
    if (diskText !== curDoc.content) {
      curDoc.dirty = true;
      engine.flushDoc(curDoc.relPath);
    } else {
      curDoc.dirty = false;
    }
    const finalMtime = curDoc.lastDiskMtimeMs ? (curDoc.lastDiskMtimeMs / 1000) : savedMtime;
    engine.broadcast({
      type: 'doc_sync',
      file: curDoc.relPath,
      rev: curDoc.rev,
      content: curDoc.content,
      mtime: finalMtime,
      reason,
    });
    engine.broadcast({ type: 'edits_updated', file: curDoc.relPath, edits: engine.getEditsSummary() });
    return { rev: curDoc.rev, content: curDoc.content, mtime: finalMtime, preservedConcurrentOt: true };
  }
  const synced = engine.syncDocFromDisk(normRel, { user, prevContent: prevDiskText });
  if (synced) {
    const dObj = engine.getDoc(normRel);
    const finalMtime = (dObj && dObj.lastDiskMtimeMs) ? (dObj.lastDiskMtimeMs / 1000) : savedMtime;
    engine.broadcast({
      type: 'doc_sync',
      file: normRel,
      rev: synced.rev,
      content: synced.content,
      mtime: finalMtime,
      reason: `${user} 保存了源文件`,
    });
    engine.broadcast({ type: 'edits_updated', file: normRel, edits: engine.getEditsSummary() });
    return { ...synced, mtime: finalMtime };
  }
  return synced;
}

// Suppress EPIPE when detached collab_server outlives its launching Python worker during hot-reload.
if (process.stdout && typeof process.stdout.on === 'function') {
  process.stdout.on('error', () => {});
}
if (process.stderr && typeof process.stderr.on === 'function') {
  process.stderr.on('error', () => {});
}

function safeDecodeUriComponent(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return null;
  }
}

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
      // try next
    }
  }
  return process.platform === 'win32' ? 'python' : 'python3';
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

const LOOPBACK_ORIGIN_RE = /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$/i;
const VIRTUAL_IFACE_RE = /(vethernet|vmware|vmnet|virtualbox|vbox|hyper-v|wsl|docker|br-|veth|meta|clash|mihomo|sing-box|utun|wintun|loopback|isatap|teredo)/i;
const MESH_VPN_IFACE_RE = /(tailscale|zerotier|wireguard|headscale)/i;
const PHYSICAL_LAN_IFACE_RE = /(以太网|ethernet|wlan|wi-fi|wifi|^en\d+$|^eth\d+$|^ens\d|^enp\d|^wlp\d)/i;

function isPrivateLanIpv4(ip) {
  if (/^10\./.test(ip)) return true;
  if (/^192\.168\./.test(ip)) return true;
  const m172 = ip.match(/^172\.(\d+)\./);
  if (m172) {
    const second = parseInt(m172[1], 10);
    if (second >= 16 && second <= 31) return true;
  }
  return false;
}

function isCgnatMeshIpv4(ip) {
  const m = ip.match(/^100\.(\d+)\./);
  if (!m) return false;
  const second = parseInt(m[1], 10);
  return second >= 64 && second <= 127;
}

/**
 * Detect reachable LAN & Mesh-VPN IPv4 addresses on this machine,
 * ranking real lab Ethernet/Wi-Fi first, Tailscale/ZeroTier second,
 * and filtering out proxy fake-IP (198.18.x.x) and VMware/Hyper-V virtual NICs.
 */
export function detectLanAddresses() {
  const ifaces = networkInterfaces();
  const candidates = [];
  const seen = new Set();

  for (const [name, list] of Object.entries(ifaces || {})) {
    for (const info of list || []) {
      const fam = typeof info.family === 'string' ? info.family : (info.family === 4 ? 'IPv4' : '');
      if (fam !== 'IPv4' || info.internal || !info.address) continue;
      const ip = String(info.address).trim();
      if (!ip || seen.has(ip)) continue;
      // Skip APIPA (169.254.x.x) and Clash/Mihomo fake-IP benchmark range (198.18.0.0/15)
      if (/^169\.254\./.test(ip) || /^198\.(18|19)\./.test(ip)) continue;
      seen.add(ip);

      const isMesh = MESH_VPN_IFACE_RE.test(name) || isCgnatMeshIpv4(ip);
      const isVirtual = !isMesh && VIRTUAL_IFACE_RE.test(name);
      if (isVirtual) continue;

      let priority = 30;
      let kind = 'lan';
      let label = name;
      if (PHYSICAL_LAN_IFACE_RE.test(name) && isPrivateLanIpv4(ip)) {
        priority = 10;
        kind = 'lan';
        label = `${name} (局域网)`;
      } else if (isMesh) {
        priority = 20;
        kind = 'vpn';
        label = `${name} (组网/VPN)`;
      } else if (isPrivateLanIpv4(ip)) {
        priority = 25;
        kind = 'lan';
        label = `${name} (局域网)`;
      } else {
        priority = 40;
        kind = 'other';
      }
      candidates.push({ ip, iface: name, kind, label, priority });
    }
  }

  candidates.sort((a, b) => (a.priority - b.priority) || a.ip.localeCompare(b.ip));
  return candidates.map(({ ip, iface, kind, label }) => ({ ip, iface, kind, label }));
}

function readBody(req, limitBytes = 12 * 1024 * 1024) {
  return new Promise((resolveBody, rejectBody) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > limitBytes) {
        rejectBody(new Error('Payload too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolveBody(Buffer.concat(chunks)));
    req.on('error', rejectBody);
  });
}

function buildRequestOrigin(req, fallbackHost, fallbackPort) {
  const proto = String(req.headers['x-forwarded-proto'] || 'http').split(',')[0].trim();
  const host = String(req.headers['x-forwarded-host'] || req.headers.host || `${fallbackHost}:${fallbackPort}`).split(',')[0].trim();
  return `${proto}://${host}`;
}

function buildWsOrigin(httpOrigin) {
  return httpOrigin.replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:');
}

function discoverPdfsInDir(dirPath) {
  const out = [];
  if (!dirPath || !existsSync(dirPath)) return out;
  for (const ent of readdirSync(dirPath, { withFileTypes: true })) {
    const full = join(dirPath, ent.name);
    if (ent.isFile() && ent.name.toLowerCase().endsWith('.pdf') && !ent.name.endsWith('_diff.pdf')) {
      out.push(full);
    } else if (ent.isDirectory() && !ent.name.startsWith('.') && ent.name !== 'node_modules') {
      for (const sub of readdirSync(full, { withFileTypes: true })) {
        if (sub.isFile() && sub.name.toLowerCase().endsWith('.pdf') && !sub.name.endsWith('_diff.pdf')) {
          out.push(join(full, sub.name));
        }
      }
    }
  }
  return out;
}

class PythonMcpWorker {
  constructor({ pythonExe, dataDir }) {
    this.pythonExe = pythonExe;
    this.dataDir = dataDir;
    this.proc = null;
    this.startedMtime = 0;
    this.nextId = 1;
    this.pending = new Map();
    this.closed = false;
  }

  _pySourceMtime() {
    let mt = 0;
    for (const p of [MCP_SERVER_PY, PAPER_VIEWER_PY, PAPER_LOCK_PY, PAPER_COLLAB_PY, VENUE_REFS_PY, PAPER_UPDATER_PY, COLLAB_BRIDGE_JS]) {
      try {
        const cur = statSync(p).mtimeMs;
        if (cur > mt) mt = cur;
      } catch {
        // ignore missing file
      }
    }
    return mt;
  }

  ensure() {
    if (this.closed) throw new Error('Worker is shut down');
    const latestMtime = this._pySourceMtime();
    if (this.proc && !this.proc.killed && this.proc.exitCode === null) {
      // Transparently hot-reload internal Python worker when .py files update while keeping WS/relay clients alive.
      if (latestMtime > this.startedMtime && this.pending.size === 0) {
        const oldProc = this.proc;
        this.proc = null;
        try { oldProc.kill(); } catch {}
      } else {
        return this.proc;
      }
    }

    mkdirSync(this.dataDir, { recursive: true });
    this.startedMtime = latestMtime;
    const child = spawn(this.pythonExe, ['-B', MCP_SERVER_PY, '--data-dir', this.dataDir, '--host-mode', 'app'], {
      cwd: PLUGIN_ROOT,
      env: {
        ...process.env,
        PYTHONIOENCODING: 'utf-8',
        PYTHONUTF8: '1',
        CHENGMEN_BRIDGE_JS_PATH: COLLAB_BRIDGE_JS,
      },
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    });
    if (child.stdin) {
      child.stdin.on('error', () => {});
    }

    const rl = createInterface({ input: child.stdout, crlfDelay: Infinity });
    rl.on('line', (line) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      try {
        const msg = JSON.parse(trimmed);
        if (msg && msg.id !== undefined && this.pending.has(msg.id)) {
          const entry = this.pending.get(msg.id);
          this.pending.delete(msg.id);
          clearTimeout(entry.timer);
          entry.resolve(msg);
        }
      } catch (err) {
        console.error('[chengmen-collab] invalid JSON from mcp_server.py:', err);
      }
    });

    child.stderr.on('data', (chunk) => {
      const s = chunk.toString('utf-8').trim();
      if (s) console.error('[chengmen-collab][py]', s);
    });

    const rejectForChild = (err) => {
      for (const [id, entry] of this.pending.entries()) {
        if (entry.child !== child) continue;
        this.pending.delete(id);
        clearTimeout(entry.timer);
        entry.reject(err);
      }
    };

    child.on('error', (err) => {
      if (this.proc === child) this.proc = null;
      rejectForChild(new Error(`mcp_server.py spawn error: ${err?.message || err}`));
    });

    child.on('exit', (code, sig) => {
      if (this.proc === child) this.proc = null;
      rejectForChild(new Error(`mcp_server.py exited (code=${code}, sig=${sig})`));
    });

    this.proc = child;
    return child;
  }

  call(method, params = {}, timeoutMs = 65000) {
    return new Promise((resolveRpc, rejectRpc) => {
      let child;
      try {
        child = this.ensure();
      } catch (err) {
        rejectRpc(err);
        return;
      }
      const id = this.nextId++;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        rejectRpc(new Error(`MCP RPC '${method}' timed out after ${timeoutMs}ms`));
      }, timeoutMs);
      this.pending.set(id, { resolve: resolveRpc, reject: rejectRpc, timer, child });
      const payload = JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n';
      child.stdin.write(payload, 'utf-8', (err) => {
        if (err) {
          this.pending.delete(id);
          clearTimeout(timer);
          rejectRpc(err);
        }
      });
    });
  }

  close() {
    this.closed = true;
    for (const [id, entry] of this.pending.entries()) {
      this.pending.delete(id);
      clearTimeout(entry.timer);
      entry.reject(new Error('Collab server shutting down'));
    }
    if (this.proc && !this.proc.killed) {
      try { this.proc.kill(); } catch {}
    }
    this.proc = null;
  }
}

export async function startCollabServer({
  host = process.env.CHENGMEN_COLLAB_HOST || '127.0.0.1',
  port = parseInt(process.env.CHENGMEN_COLLAB_PORT || '8790', 10),
  autoPort = false,
  jsonReady = false,
  parentPid = 0,
  pdfPath = '',
  paperDir = '',
  roomId = '',
  dataDir = process.env.CHENGMEN_COLLAB_DATA_DIR || join(homedir(), '.chengmen_collab_server'),
  sandboxMode = (process.env.CHENGMEN_COMPILE_SANDBOX || 'local').toLowerCase(),
  dockerImage = process.env.CHENGMEN_TEX_DOCKER_IMAGE || 'chengmen-texlive:latest',
  maxConcurrentCompiles = parseInt(process.env.CHENGMEN_MAX_CONCURRENT_COMPILES || '2', 10),
  adminToken = process.env.CHENGMEN_ADMIN_TOKEN || randomBytes(20).toString('hex'),
  pythonExe = resolvePythonExe(),
  heartbeatMs = 25000,
  relayPresenceIdleMs = 30_000,
  relaySessionTtlMs = 180_000,
  relayReaperIntervalMs = 5_000,
  staleRelayEvictMs = 8_000,
  staleHiddenRelayEvictMs = 28_000,
  wsProbeTimeoutMs = 4_000,
  quiet = false,
} = {}) {
  const absDataDir = resolve(dataDir);
  mkdirSync(absDataDir, { recursive: true });

  const registry = new RoomRegistry(absDataDir);
  const engines = new Map(); // roomId -> RoomCollabEngine
  const relayClients = new Map(); // clientId -> { room, role, engine, client, ws, queue, lastSeen, hidden }
  const wsProbeTimers = new Map(); // clientId -> Timeout
  const compileScheduler = new CompileScheduler({ maxConcurrent: maxConcurrentCompiles });
  const worker = new PythonMcpWorker({ pythonExe, dataDir: join(absDataDir, 'worker_data') });

  // Two-tier relay lifecycle:
  //   - Presence hides silent relay sessions after 30s so closed tabs vanish rapidly.
  //   - Underlying relay session remains resumable up to 180s to tolerate throttled Chromium background tabs.
  //   - On reconnect from same device/host, foreground tabs (polling <=2.2s) evict after 8s,
  //     while hidden background tabs (20s keepalive) or legacy clients evict only after 28s.
  const RELAY_PRESENCE_IDLE_MS = Number.isFinite(Number(relayPresenceIdleMs)) ? Math.max(50, Number(relayPresenceIdleMs)) : 30_000;
  const RELAY_SESSION_TTL_MS = Number.isFinite(Number(relaySessionTtlMs)) ? Math.max(RELAY_PRESENCE_IDLE_MS, Number(relaySessionTtlMs)) : 180_000;
  const RELAY_REAPER_INTERVAL_MS = Number.isFinite(Number(relayReaperIntervalMs)) ? Math.max(25, Number(relayReaperIntervalMs)) : 5_000;
  const STALE_RELAY_EVICT_MS = Number.isFinite(Number(staleRelayEvictMs)) ? Math.max(0, Number(staleRelayEvictMs)) : 8_000;
  const STALE_HIDDEN_RELAY_EVICT_MS = Number.isFinite(Number(staleHiddenRelayEvictMs))
    ? Math.max(STALE_RELAY_EVICT_MS, Number(staleHiddenRelayEvictMs))
    : Math.max(STALE_RELAY_EVICT_MS, 28_000);
  const WS_PROBE_TIMEOUT_MS = Number.isFinite(Number(wsProbeTimeoutMs)) ? Math.max(50, Number(wsProbeTimeoutMs)) : 4_000;
  const hostKeySalt = randomBytes(16).toString('hex');
  function normalizeRemoteIp(rawAddr) {
    let ip = String(rawAddr || '').trim().toLowerCase();
    const zoneIdx = ip.indexOf('%');
    if (zoneIdx !== -1) ip = ip.slice(0, zoneIdx);
    if (ip.startsWith('::ffff:')) ip = ip.slice(7);
    if (ip === '::1' || ip === '0:0:0:0:0:0:0:1') return '127.0.0.1';
    return ip;
  }
  function computeClientHostKey(req, targetRoomId) {
    const ip = normalizeRemoteIp(req?.socket?.remoteAddress || '');
    if (!ip) return '';
    const localIps = new Set(['127.0.0.1', 'localhost']);
    try {
      const ifaces = networkInterfaces();
      for (const addrs of Object.values(ifaces)) {
        for (const info of addrs || []) {
          if (info && info.address) {
            localIps.add(normalizeRemoteIp(info.address));
          }
        }
      }
    } catch {}
    if (localIps.has(ip)) return 'host-local';
    return 'net_' + createHash('sha256').update(`${hostKeySalt}|${targetRoomId}|${ip}`).digest('hex').slice(0, 12);
  }
  function probeWsClientLiveness(engine, candidate, { deferSyncBroadcast = false } = {}) {
    if (!candidate || !candidate.ws || typeof candidate.ws.ping !== 'function') return;
    const cid = candidate.clientId;
    if (wsProbeTimers.has(cid)) return;
    const ws = candidate.ws;
    let settled = false;
    const cleanup = () => {
      if (settled) return;
      settled = true;
      const t = wsProbeTimers.get(cid);
      if (t) {
        clearTimeout(t);
        wsProbeTimers.delete(cid);
      }
      if (typeof ws.off === 'function') {
        ws.off('pong', onAlive);
        ws.off('message', onAlive);
        ws.off('close', cleanup);
      } else if (typeof ws.removeListener === 'function') {
        ws.removeListener('pong', onAlive);
        ws.removeListener('message', onAlive);
        ws.removeListener('close', cleanup);
      }
    };
    const evictBroken = (broadcastNow) => {
      cleanup();
      try {
        if (typeof ws.terminate === 'function') ws.terminate();
        else if (typeof ws.close === 'function') ws.close(4000, 'liveness probe timeout');
      } catch {}
      if (engine.clients.has(cid)) {
        engine.removeClient(cid);
        if (broadcastNow) {
          engine.broadcast({ type: 'presence', members: engine.listPresence() });
        }
      }
    };
    const onAlive = () => cleanup();
    ws.on('pong', onAlive);
    ws.on('message', onAlive);
    ws.on('close', cleanup);
    const timer = setTimeout(() => {
      if (settled) return;
      evictBroken(true);
    }, WS_PROBE_TIMEOUT_MS);
    if (typeof timer.unref === 'function') timer.unref();
    wsProbeTimers.set(cid, timer);
    try {
      const ok = ws.ping('probe');
      if (ok === false) {
        evictBroken(!deferSyncBroadcast);
      }
    } catch {
      evictBroken(!deferSyncBroadcast);
    }
  }
  const relayReaper = setInterval(() => {
    const nowMs = Date.now();
    const hardCutoff = nowMs - RELAY_SESSION_TTL_MS;
    const idleCutoff = nowMs - RELAY_PRESENCE_IDLE_MS;
    const dirtyEngines = new Set();
    for (const [cid, entry] of Array.from(relayClients.entries())) {
      if (entry.lastSeen < hardCutoff) {
        const wasVisible = !entry.client?.presenceHidden;
        relayClients.delete(cid);
        entry.engine.removeClient(cid);
        if (wasVisible) dirtyEngines.add(entry.engine);
      } else if (entry.lastSeen < idleCutoff) {
        if (entry.engine.setClientPresenceHidden(cid, true)) {
          dirtyEngines.add(entry.engine);
        }
      }
    }
    for (const eng of dirtyEngines) {
      eng.broadcast({ type: 'presence', members: eng.listPresence() });
    }
  }, RELAY_REAPER_INTERVAL_MS);
  if (typeof relayReaper.unref === 'function') relayReaper.unref();

  function dispatchCollabMsg({ room, role, engine, client, ws, msg }) {
    const clientId = client.clientId;
    const type = String(msg?.type || '');

    if (type === 'ping') {
      ws.send({ type: 'pong', ts: Date.now() });
      return;
    }

    if (type === 'join_file') {
      const rel = String(msg.file || '').trim();
      if (!rel) return;
      try {
        const doc = engine.openDoc(rel, { notifyExternal: true, excludeClientId: clientId });
        engine.updatePresence(clientId, { file: doc.relPath });
        const draftInfo = roleAtLeast(role, 'editor') ? engine.getDraft(client.user, doc.relPath) : null;
        ws.send({
          type: 'doc_init',
          file: doc.relPath,
          rev: doc.rev,
          content: doc.content,
          mtime: doc.lastDiskMtimeMs ? (doc.lastDiskMtimeMs / 1000) : null,
          draft: draftInfo && draftInfo.hasDraft ? draftInfo : null,
        });
        engine.broadcast({ type: 'presence', members: engine.listPresence() });
      } catch (err) {
        ws.send({ type: 'error', message: String(err?.message || err) });
      }
      return;
    }

    if (type === 'op') {
      if (!roleAtLeast(role, 'editor')) {
        ws.send({ type: 'error', code: 403, message: `权限不足：当前角色 '${role}' 为只读/批注权限，无法实时修改源码` });
        return;
      }
      const rel = String(msg.file || client.file || '').trim();
      if (!rel || !Array.isArray(msg.op)) {
        ws.send({ type: 'error', message: 'Malformed op message' });
        return;
      }
      try {
        const resObj = engine.applyClientOp(rel, Number(msg.baseRev), msg.op, {
          clientId,
          user: client.user,
          color: client.color,
        });
        if (!resObj.ok) {
          ws.send({
            type: 'doc_sync',
            file: resObj.relPath || rel,
            rev: resObj.rev,
            content: resObj.content,
            mtime: resObj.mtime ?? null,
            reason: resObj.error || 'Revision sync required',
          });
          return;
        }
        ws.send({ type: 'ack', file: resObj.relPath, rev: resObj.rev, seq: msg.seq ?? null });
        engine.touchClientSeen(clientId, { active: true });
        if (!resObj.noop) {
          engine.broadcast(
            {
              type: 'op',
              file: resObj.relPath,
              rev: resObj.rev,
              op: resObj.op,
              clientId,
              user: client.user,
              color: client.color,
            },
            clientId,
          );
          engine.broadcast({
            type: 'edits_updated',
            file: resObj.relPath,
            edits: engine.getEditsSummary(),
          });
        }
      } catch (err) {
        ws.send({ type: 'error', message: String(err?.message || err) });
      }
      return;
    }

    if (type === 'cursor') {
      engine.updatePresence(clientId, {
        user: msg.user,
        file: msg.file,
        line: msg.line,
        col: msg.col,
        selStart: msg.selStart,
        selEnd: msg.selEnd,
        mode: msg.mode,
      });
      engine.broadcast({ type: 'presence', members: engine.listPresence() });
      return;
    }

    if (type === 'flush') {
      if (roleAtLeast(role, 'editor')) {
        try {
          let mtime = null;
          let outFile = msg.file || '*';
          if (msg.file) {
            const { relPath: normRel } = engine.resolveSafeRelPath(String(msg.file));
            outFile = normRel;
            const flRes = engine.flushDoc(normRel);
            if (flRes && typeof flRes === 'object' && flRes.mtime) {
              mtime = flRes.mtime;
            } else {
              // Doc was not dirty — still check for external/AI disk edits so clients stay synced
              const d = engine.openDoc(normRel, { notifyExternal: true, excludeClientId: null });
              if (d && d.lastDiskMtimeMs) mtime = d.lastDiskMtimeMs / 1000;
            }
          } else {
            engine.flushAll();
          }
          ws.send({ type: 'flushed', file: outFile, mtime });
        } catch (err) {
          ws.send({ type: 'error', message: `保存磁盘失败: ${err?.message || err}` });
        }
      }
      return;
    }

    if (type === 'comments_updated') {
      if (!roleAtLeast(role, 'commenter')) {
        ws.send({ type: 'error', code: 403, message: `权限不足：当前角色 '${role}' 无批注广播权限` });
        return;
      }
      engine.broadcast(
        { type: 'comments_updated', action: String(msg.action || 'update'), by: client.user, ts: Date.now() },
        clientId,
      );
      return;
    }
  }

  const getOrCreateEngine = (room) => {
    let eng = engines.get(room.roomId);
    if (!eng) {
      eng = new RoomCollabEngine({
        roomId: room.roomId,
        paperDir: room.paperDir,
        pdfPath: room.pdfPath,
      });
      engines.set(room.roomId, eng);
    }
    return eng;
  };

  // Bootstrap initial room(s)
  const initialRooms = [];
  if (pdfPath) {
    const absPdf = resolve(pdfPath);
    if (!existsSync(absPdf)) {
      throw new Error(`Initial PDF not found: ${absPdf}`);
    }
    initialRooms.push(registry.createOrGetRoom({ pdfPath: absPdf, roomId }));
  } else if (paperDir) {
    for (const p of discoverPdfsInDir(resolve(paperDir))) {
      initialRooms.push(registry.createOrGetRoom({ pdfPath: p }));
    }
  }

  let cachedViewerHtml = null;
  let cachedViewerMtime = 0;

  async function getBaseViewerHtml() {
    let curMtime = 0;
    try {
      curMtime = Math.max(
        statSync(MCP_SERVER_PY).mtimeMs,
        statSync(join(PLUGIN_ROOT, 'paper_viewer.py')).mtimeMs,
        statSync(COLLAB_BRIDGE_JS).mtimeMs,
      );
    } catch {
      curMtime = Date.now();
    }
    if (cachedViewerHtml && curMtime <= cachedViewerMtime) {
      return cachedViewerHtml;
    }
    const resp = await worker.call('resources/read', { uri: 'ui://chengmen/viewer.html' }, 20000);
    const html = resp?.result?.contents?.[0]?.text || '';
    if (!html) throw new Error('Empty viewer HTML returned by mcp_server.py');
    cachedViewerHtml = html;
    cachedViewerMtime = curMtime;
    return html;
  }

  function extractRoomToken(req, url) {
    const hdr = req.headers['x-collab-token'];
    if (typeof hdr === 'string' && hdr.trim()) return hdr.trim();
    const auth = req.headers.authorization;
    if (typeof auth === 'string' && auth.toLowerCase().startsWith('bearer ')) {
      return auth.slice(7).trim();
    }
    return (url.searchParams.get('token') || '').trim();
  }

  function authenticateRoomRequest(roomIdParam, req, url) {
    const room = registry.getRoom(roomIdParam);
    if (!room) return { ok: false, status: 404, error: `Room '${roomIdParam}' not found` };
    const token = extractRoomToken(req, url);
    const role = registry.authenticate(room, token);
    if (!role) return { ok: false, status: 403, error: 'Forbidden: invalid or missing room token' };
    return { ok: true, room, role, token };
  }

  const httpServer = createServer(async (req, res) => {
    try {
    let reqUrl;
    try {
      reqUrl = new URL(req.url || '/', `http://${host}:${port || 8790}`);
    } catch {
      sendJson(res, 400, { ok: false, error: 'Invalid request URL' });
      return;
    }
    const pathname = reqUrl.pathname;

    // Loopback-only CORS so local Antigravity Sidecar (127.0.0.1:18788) can call
    // draft/preview endpoints on a local LAN room (127.0.0.1:8790) seamlessly.
    const reqOrigin = String(req.headers.origin || '').trim();
    if (reqOrigin && LOOPBACK_ORIGIN_RE.test(reqOrigin)) {
      res.setHeader('Access-Control-Allow-Origin', reqOrigin);
      res.setHeader('Vary', 'Origin');
      res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
      res.setHeader('Access-Control-Allow-Headers', 'Content-Type, X-Collab-Token, X-Collab-User, X-Admin-Token, Authorization');
      if (req.method === 'OPTIONS') {
        res.writeHead(204);
        res.end();
        return;
      }
    }

    // ---- Health check ----
    if (req.method === 'GET' && pathname === '/healthz') {
      const lanIps = detectLanAddresses();
      sendJson(res, 200, {
        ok: true,
        service: 'chengmen-collab-server',
        version: SERVER_VERSION,
        serverCodeHash: SERVER_CODE_HASH,
        sandboxMode,
        roomCount: registry.rooms.size,
        primaryIp: lanIps[0]?.ip || '127.0.0.1',
        lanIps,
      });
      return;
    }

    // ---- Admin Flush API (POST /api/admin/flush) ----
    if (req.method === 'POST' && pathname === '/api/admin/flush') {
      const admHdr = String(req.headers['x-admin-token'] || reqUrl.searchParams.get('admin_token') || '').trim();
      if (!safeTokenEqual(admHdr, adminToken)) {
        sendJson(res, 403, { ok: false, error: 'Forbidden: invalid X-Admin-Token' });
        return;
      }
      let flushed = 0;
      for (const eng of engines.values()) {
        try {
          eng.flushAll();
          flushed += 1;
        } catch {}
      }
      sendJson(res, 200, { ok: true, flushed });
      return;
    }

    // ---- Landing page (does not expose tokens) ----
    if (req.method === 'GET' && pathname === '/') {
      const roomsSummary = registry.listRooms();
      const body = `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>Chengmen Collab Server</title>` +
        `<style>body{font-family:system-ui,sans-serif;background:#181a20;color:#eaecef;max-width:720px;margin:48px auto;padding:0 20px;line-height:1.6}` +
        `code{background:#262a34;padding:2px 6px;border-radius:4px;color:#7cb7ff}.card{background:#22252d;border:1px solid #363b47;border-radius:10px;padding:18px;margin-top:16px}</style></head>` +
        `<body><h1>Chengmen Paper Viewer · 多人协同服务端 (v${escapeHtml(SERVER_VERSION)})</h1>` +
        `<div class="card"><div>当前在线论文房间数：<strong>${roomsSummary.length}</strong> · 编译沙箱模式：<code>${escapeHtml(sandboxMode)}</code></div>` +
        `<p style="color:#98a0ad;margin-bottom:0">请使用房主分享的带权限邀请链接 <code>/r/&lt;roomId&gt;?token=&lt;role_token&gt;</code> 访问对应论文协同空间。</p></div></body></html>`;
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
      res.end(body);
      return;
    }

    // ---- Admin Room Management API (/api/rooms) ----
    if (pathname === '/api/rooms') {
      const admHdr = String(req.headers['x-admin-token'] || reqUrl.searchParams.get('admin_token') || '').trim();
      if (!safeTokenEqual(admHdr, adminToken)) {
        sendJson(res, 403, { ok: false, error: 'Forbidden: invalid X-Admin-Token' });
        return;
      }
      if (req.method === 'GET') {
        sendJson(res, 200, { ok: true, rooms: registry.listRooms() });
        return;
      }
      if (req.method === 'POST') {
        try {
          const raw = await readBody(req, 1024 * 1024);
          const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
          if (!data.pdfPath || !existsSync(resolve(String(data.pdfPath)))) {
            sendJson(res, 400, { ok: false, error: 'pdfPath is required and must exist on server' });
            return;
          }
          const rotateTokens = Boolean(data.rotateTokens);
          const room = registry.createOrGetRoom({
            pdfPath: String(data.pdfPath),
            roomId: String(data.roomId || ''),
            title: String(data.title || ''),
            rotateTokens,
          });
          if (rotateTokens) {
            const eng = engines.get(room.roomId);
            if (eng) {
              try { eng.flushAll(); } catch {}
              for (const c of Array.from(eng.clients.values())) {
                try { if (c.ws && typeof c.ws.close === 'function') c.ws.close(1000, 'token rotated'); } catch {}
                eng.removeClient(c.clientId);
              }
            }
            for (const [cid, rc] of Array.from(relayClients.entries())) {
              if (rc && rc.room && rc.room.roomId === room.roomId) {
                try { if (rc.engine && typeof rc.engine.removeClient === 'function') rc.engine.removeClient(cid); } catch {}
                relayClients.delete(cid);
              }
            }
          }
          const actualP = httpServer.address()?.port || port;
          const lanIps = detectLanAddresses();
          const primaryIp = lanIps[0]?.ip || '127.0.0.1';
          const lanOrigin = `http://${primaryIp}:${actualP}`;
          const origin = buildRequestOrigin(req, host, actualP);
          sendJson(res, 200, {
            ok: true,
            port: actualP,
            primaryIp,
            lanIps,
            room: { roomId: room.roomId, title: room.title, pdfPath: room.pdfPath },
            tokens: room.tokens,
            inviteLinks: registry.buildInviteLinks(room, host === '0.0.0.0' ? lanOrigin : origin, 'owner'),
            localInviteLinks: registry.buildInviteLinks(room, `http://127.0.0.1:${actualP}`, 'owner'),
          });
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }
    }

    // ---- Admin Single-Room Delete API (DELETE /api/rooms/<roomId>) ----
    const delRoomMatch = pathname.match(/^\/api\/rooms\/([^/]+)$/);
    if (delRoomMatch && req.method === 'DELETE') {
      const admHdr = String(req.headers['x-admin-token'] || reqUrl.searchParams.get('admin_token') || '').trim();
      if (!safeTokenEqual(admHdr, adminToken)) {
        sendJson(res, 403, { ok: false, error: 'Forbidden: invalid X-Admin-Token' });
        return;
      }
      const rid = safeDecodeUriComponent(delRoomMatch[1]);
      if (rid === null) {
        sendJson(res, 400, { ok: false, error: 'Invalid percent-encoding in roomId' });
        return;
      }
      const removed = registry.deleteRoom(rid);
      const eng = engines.get(rid);
      if (eng) {
        try { eng.flushAll(); } catch {}
        for (const c of eng.clients.values()) {
          try { if (c.ws && typeof c.ws.close === 'function') c.ws.close(1000, 'room closed'); } catch {}
        }
        engines.delete(rid);
      }
      for (const [cid, rc] of relayClients.entries()) {
        if (rc && ((rc.room && rc.room.roomId === rid) || rc.roomId === rid)) {
          try {
            if (rc.engine && typeof rc.engine.removeClient === 'function') {
              rc.engine.removeClient(cid);
            }
          } catch {}
          relayClients.delete(cid);
        }
      }
      sendJson(res, 200, {
        ok: true,
        deleted: removed ? rid : '',
        remainingRooms: registry.listRooms(),
      });
      return;
    }

    // ---- Room Routes: /r/<roomId>/* ----
    const roomMatch = pathname.match(/^\/r\/([^/]+)(\/.*)?$/);
    if (roomMatch) {
      const targetRoomId = safeDecodeUriComponent(roomMatch[1]);
      if (targetRoomId === null) {
        sendJson(res, 400, { ok: false, error: 'Invalid percent-encoding in roomId' });
        return;
      }
      const subPath = roomMatch[2] || '/';
      const auth = authenticateRoomRequest(targetRoomId, req, reqUrl);
      if (!auth.ok) {
        if (req.method === 'GET' && (subPath === '/' || subPath === '')) {
          res.writeHead(auth.status, { 'Content-Type': 'text/html; charset=utf-8' });
          res.end(`<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>访问受限</title></head><body style="font-family:system-ui;background:#181a20;color:#eaecef;padding:40px"><h2>无法进入协同房间</h2><p>${escapeHtml(auth.error)}</p></body></html>`);
        } else {
          sendJson(res, auth.status, { ok: false, error: { code: auth.status, message: auth.error } });
        }
        return;
      }

      const { room, role, token } = auth;
      const engine = getOrCreateEngine(room);
      const origin = buildRequestOrigin(req, host, httpServer.address()?.port || port);
      const wsOrigin = buildWsOrigin(origin);

      // 1. Room HTML page
      if (req.method === 'GET' && (subPath === '/' || subPath === '')) {
        try {
          const rawHtml = await getBaseViewerHtml();
          const collabConfig = {
            roomId: room.roomId,
            roomTitle: room.title,
            role,
            token,
            rpcUrl: `/r/${encodeURIComponent(room.roomId)}/rpc`,
            wsUrl: `${wsOrigin}/r/${encodeURIComponent(room.roomId)}/ws`,
            apiBase: `/r/${encodeURIComponent(room.roomId)}/api`,
            sandboxMode,
            inviteLinks: registry.buildInviteLinks(room, origin, role),
          };
          const injectScript = `<script>window.__CHENGMEN_COLLAB__ = ${JSON.stringify(collabConfig).replace(/</g, '\\u003c')};</script>`;
          const html = rawHtml.replace('<meta charset="UTF-8" />', () => `<meta charset="UTF-8" />\n  ${injectScript}`);
          const buf = Buffer.from(html, 'utf-8');
          res.writeHead(200, {
            'Content-Type': 'text/html; charset=utf-8',
            'Cache-Control': 'no-store, no-cache, must-revalidate',
            'Content-Length': String(buf.length),
          });
          res.end(buf);
        } catch (err) {
          res.writeHead(500, { 'Content-Type': 'text/plain; charset=utf-8' });
          res.end('Failed to render collaborative viewer: ' + String(err?.message || err));
        }
        return;
      }

      // 2. Room metadata & online presence
      if (req.method === 'GET' && subPath === '/api/room') {
        const userKey = String(reqUrl.searchParams.get('user') || '').trim();
        sendJson(res, 200, {
          ok: true,
          roomId: room.roomId,
          title: room.title,
          role,
          sandboxMode,
          members: engine.listPresence(),
          inviteLinks: registry.buildInviteLinks(room, origin, role),
          drafts: userKey ? engine.listDrafts(userKey) : [],
        });
        return;
      }

      // 2b. HTTPS-safe HTTP Relay transport (/r/<roomId>/api/relay) for HTTPS webviews
      if (req.method === 'POST' && subPath === '/api/relay') {
        try {
          const raw = await readBody(req, 4 * 1024 * 1024);
          const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
          const action = String(data.action || '').trim();

          if (action === 'connect') {
            const user = String(data.user || '').trim() || `User-${randomBytes(2).toString('hex')}`;
            const tabId = String(data.tabId || '').trim().slice(0, 64);
            const deviceId = String(data.deviceId || '').trim().slice(0, 64);
            const hostKey = computeClientHostKey(req, room.roomId);
            const initialHidden = typeof data.hidden === 'boolean' ? data.hidden : undefined;
            const { evictedIds, wsProbeClients } = engine.evictStaleClientsOnReconnect({
              tabId,
              deviceId,
              hostKey,
              user,
              role,
              staleRelayMs: STALE_RELAY_EVICT_MS,
              staleHiddenRelayMs: STALE_HIDDEN_RELAY_EVICT_MS,
              relayLookup: relayClients,
            });
            for (const evictedCid of evictedIds) {
              relayClients.delete(evictedCid);
            }
            for (const cand of wsProbeClients) {
              probeWsClientLiveness(engine, cand, { deferSyncBroadcast: true });
            }
            const clientId = `rly_${randomBytes(6).toString('hex')}`;
            const relaySecret = randomBytes(16).toString('hex');
            const queue = [];
            const virtualWs = {
              send(payload) {
                try {
                  const obj = typeof payload === 'string' ? JSON.parse(payload) : payload;
                  if (!obj || typeof obj !== 'object') return;
                  if (obj.type === 'presence') {
                    const idx = queue.findIndex((m) => m && m.type === 'presence');
                    if (idx !== -1) {
                      queue[idx] = obj;
                      return;
                    }
                  } else if (obj.type === 'edits_updated') {
                    const idx = queue.findIndex((m) => m && m.type === 'edits_updated' && m.file === obj.file);
                    if (idx !== -1) {
                      queue[idx] = obj;
                      return;
                    }
                  }
                  if (queue.length < 512) {
                    queue.push(obj);
                  } else if (obj.type === 'op' || obj.type === 'doc_sync' || obj.type === 'doc_init') {
                    // Preserve convergence on relay overflow by collapsing dropped ops into a single resync_required marker
                    for (let i = queue.length - 1; i >= 0; i--) {
                      if (queue[i] && (queue[i].type === 'op' || queue[i].type === 'doc_sync') && queue[i].file === obj.file) {
                        queue.splice(i, 1);
                      }
                    }
                    const hasMarker = queue.some((m) => m && m.type === 'resync_required' && m.file === (obj.file || ''));
                    if (!hasMarker) {
                      queue.push({
                        type: 'resync_required',
                        file: obj.file || '',
                        reason: 'Relay message queue overflowed; full document resync required',
                      });
                    }
                  }
                } catch {}
              },
              close() {},
            };
            const client = engine.addClient({ clientId, user, role, ws: virtualWs, tabId, deviceId, hostKey });
            const entry = { room, role, relaySecret, engine, client, ws: virtualWs, queue, lastSeen: Date.now(), hidden: initialHidden };
            relayClients.set(clientId, entry);
            virtualWs.send({
              type: 'welcome',
              clientId,
              hostKey: client.hostKey || '',
              roomId: room.roomId,
              roomTitle: room.title,
              role,
              user: client.user,
              color: client.color,
              sandboxMode,
              members: engine.listPresence(),
              edits: engine.getEditsSummary(),
              inviteLinks: registry.buildInviteLinks(room, origin, role),
            });
            engine.broadcast({ type: 'presence', members: engine.listPresence() }, clientId);
            const messages = queue.splice(0, queue.length);
            sendJson(res, 200, { ok: true, clientId, relaySecret, messages });
            return;
          }

          const clientId = String(data.clientId || '').trim();
          const entry = relayClients.get(clientId);
          if (!entry || entry.room.roomId !== room.roomId) {
            sendJson(res, 404, { ok: false, expired: true, error: 'Relay session expired; please reconnect' });
            return;
          }
          const suppliedSecret = String(data.relaySecret || '').trim();
          if (entry.role !== role || !entry.relaySecret || !safeTokenEqual(suppliedSecret, entry.relaySecret)) {
            sendJson(res, 403, { ok: false, error: 'Forbidden: relay session ownership mismatch' });
            return;
          }

          if (action === 'disconnect') {
            const wasVisible = !entry.client?.presenceHidden;
            relayClients.delete(clientId);
            engine.removeClient(clientId);
            if (wasVisible) {
              engine.broadcast({ type: 'presence', members: engine.listPresence() });
            }
            sendJson(res, 200, { ok: true });
            return;
          }

          if (action === 'poll') {
            entry.lastSeen = Date.now();
            if (typeof data.hidden === 'boolean') entry.hidden = data.hidden;
            const unhidPresence = entry.engine.touchClientSeen(clientId);
            if (unhidPresence) {
              entry.engine.broadcast({ type: 'presence', members: entry.engine.listPresence() });
            }
            const messages = entry.queue.splice(0, entry.queue.length);
            sendJson(res, 200, { ok: true, messages });
            return;
          }
          if (action === 'send') {
            entry.lastSeen = Date.now();
            if (typeof data.hidden === 'boolean') entry.hidden = data.hidden;
            const msgs = Array.isArray(data.messages) ? data.messages : (data.msg ? [data.msg] : []);
            const willBroadcastCursor = msgs.some((m) => m && typeof m === 'object' && m.type === 'cursor');
            const unhidPresence = entry.engine.touchClientSeen(clientId);
            for (const m of msgs) {
              if (m && typeof m === 'object') {
                dispatchCollabMsg({ room, role, engine, client: entry.client, ws: entry.ws, msg: m });
              }
            }
            if (unhidPresence && !willBroadcastCursor) {
              entry.engine.broadcast({ type: 'presence', members: entry.engine.listPresence() });
            }
            const outMsgs = entry.queue.splice(0, entry.queue.length);
            sendJson(res, 200, { ok: true, messages: outMsgs });
            return;
          }
          sendJson(res, 400, { ok: false, error: `Unknown relay action: ${action}` });
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }

      // 2c. Per-Author Edit Attribution Ledger (/r/<roomId>/api/edits)
      if (subPath === '/api/edits' && (req.method === 'GET' || req.method === 'POST')) {
        try {
          if (req.method === 'GET') {
            sendJson(res, 200, engine.getEditsSummary());
            return;
          }
          const raw = await readBody(req, 1024 * 1024);
          const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
          const action = String(data.action || 'get').trim().toLowerCase();
          if (action === 'get') {
            sendJson(res, 200, engine.getEditsSummary());
            return;
          }
          if (action === 'clear') {
            if (!roleAtLeast(role, 'editor')) {
              sendJson(res, 403, { ok: false, error: `权限不足：当前角色 '${role}' 无法清空改动着色记录（需要 editor）` });
              return;
            }
            const summary = engine.clearEdits(String(data.rel_path || '').trim());
            engine.broadcast({ type: 'edits_updated', file: String(data.rel_path || ''), edits: summary });
            sendJson(res, 200, summary);
            return;
          }
          sendJson(res, 400, { ok: false, error: `Unknown edits action: ${action}` });
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }

      // 3. TeXPage-style Async Personal Draft API
      if (req.method === 'POST' && subPath === '/api/draft') {
        if (!roleAtLeast(role, 'editor')) {
          sendJson(res, 403, { ok: false, error: `权限不足：当前角色 '${role}' 不能编辑个人草稿（需要 editor）` });
          return;
        }
        try {
          const raw = await readBody(req, 12 * 1024 * 1024);
          const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
          const action = String(data.action || 'get').trim();
          const user = String(data.user || 'Collaborator').trim();
          const relPath = String(data.rel_path || '').trim();

          if (action === 'list') {
            sendJson(res, 200, { ok: true, drafts: engine.listDrafts(user) });
            return;
          }
          if (action === 'get') {
            sendJson(res, 200, engine.getDraft(user, relPath));
            return;
          }
          if (action === 'save') {
            const resObj = engine.saveDraft(user, relPath, String(data.content ?? ''), { user });
            sendJson(res, 200, resObj);
            return;
          }
          if (action === 'preview_merge') {
            sendJson(res, 200, engine.previewMergeDraft(user, relPath));
            return;
          }
          if (action === 'discard') {
            sendJson(res, 200, engine.discardDraft(user, relPath));
            return;
          }
          if (action === 'commit') {
            const rawExpRev = data.expected_rev;
            const expectedRev = (rawExpRev !== undefined && rawExpRev !== null && rawExpRev !== '' && Number.isInteger(Number(rawExpRev)))
              ? Number(rawExpRev)
              : null;
            const commitRes = engine.commitDraft(user, relPath, {
              mergedContent: typeof data.merged_content === 'string' ? data.merged_content : null,
              expectedRev,
              clientId: String(data.client_id || 'draft-merge'),
              user,
            });
            if (commitRes.ok && commitRes.changed) {
              engine.broadcast({
                type: 'doc_sync',
                file: commitRes.relPath,
                rev: commitRes.rev,
                content: commitRes.content,
                reason: `${user} 合并提交了个人草稿`,
              });
              engine.broadcast({
                type: 'edits_updated',
                file: commitRes.relPath,
                edits: engine.getEditsSummary(),
              });
            }
            sendJson(res, commitRes.ok ? 200 : 409, commitRes);
            return;
          }
          if (action === 'compile_preview') {
            // Ensure latest saved draft is on disk if content was sent inline
            if (relPath && typeof data.content === 'string') {
              engine.saveDraft(user, relPath, data.content, { user });
            }
            engine.flushAll();
            const overlay = engine.collectDraftOverlay(user);
            const rootTexName = resolveRootTexName(room);
            const buildRes = await compileScheduler.schedule(room.roomId, `draft:${user}`, () =>
              compileDraftPreviewInSandbox({
                paperDir: room.paperDir,
                rootTexName,
                userKey: user,
                overlayMap: overlay,
                engine: String(data.engine || 'pdflatex'),
                runBibtex: normalizeRunBibtexParam(data.run_bibtex, 'auto'),
                sandboxMode,
                dockerImage,
              }),
            );
            if (buildRes.busy) {
              sendJson(res, 429, buildRes);
              return;
            }
            if (buildRes.ok && buildRes.previewPdfPath) {
              // Fetch page geometry via Python worker so frontend can render preview pages cleanly
              try {
                const metaResp = await worker.call('tools/call', {
                  name: 'app_get_meta',
                  arguments: { pdf_path: buildRes.previewPdfPath },
                }, 20000);
                const metaSc = metaResp?.result?.structuredContent;
                if (metaSc && Array.isArray(metaSc.pages)) {
                  buildRes.pages = metaSc.pages;
                  buildRes.page_count = metaSc.pages.length;
                }
              } catch {
                // non-fatal
              }
            }
            sendJson(res, 200, buildRes);
            return;
          }
          sendJson(res, 400, { ok: false, error: `Unknown draft action: ${action}` });
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }

      // 4. Personal Draft Preview PDF SVG Page Endpoint
      const draftSvgMatch = subPath.match(/^\/api\/draft_preview\/page\/(\d+)\.svg$/);
      if (req.method === 'GET' && draftSvgMatch) {
        if (!roleAtLeast(role, 'editor')) {
          sendJson(res, 403, { ok: false, error: 'Forbidden' });
          return;
        }
        const pageIdx = parseInt(draftSvgMatch[1], 10);
        const user = String(reqUrl.searchParams.get('user') || 'Collaborator').trim();
        const safeSlug = safeUserSlug(user);
        const previewPdf = join(room.paperDir, '.paper_viewer', 'collab_drafts', safeSlug, 'preview.pdf');
        if (!existsSync(previewPdf)) {
          sendJson(res, 404, { ok: false, error: 'Personal draft preview PDF not built yet' });
          return;
        }
        try {
          const svgArgs = { pdf_path: previewPdf, page_idx: pageIdx };
          const chunkIdxRaw = reqUrl.searchParams.get('chunk_idx');
          const chunkIdRaw = reqUrl.searchParams.get('chunk_id');
          if (chunkIdxRaw !== null && /^\d+$/.test(chunkIdxRaw)) svgArgs.chunk_idx = parseInt(chunkIdxRaw, 10);
          if (chunkIdRaw) svgArgs.chunk_id = chunkIdRaw;
          const svgResp = await worker.call('tools/call', {
            name: 'app_get_page_svg',
            arguments: svgArgs,
          }, 30000);
          sendJson(res, 200, svgResp?.result?.structuredContent || {});
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }

      // 4b. Overleaf-Style Per-User Independent Incremental Compile API (/r/<roomId>/api/compile)
      if (subPath === '/api/compile') {
        const headerUser = typeof req.headers['x-collab-user'] === 'string' ? req.headers['x-collab-user'].trim() : '';
        const rootTexName = resolveRootTexName(room);
        const rootStem = basename(rootTexName, '.tex');
        if (req.method === 'GET') {
          const user = String(reqUrl.searchParams.get('user') || headerUser || role || 'Collaborator').trim();
          const uPdf = join(userBuildDirFor(room.paperDir, user), `${rootStem}.pdf`);
          const hasPdf = existsSync(uPdf);
          sendJson(res, 200, {
            ok: true,
            user,
            user_slug: safeUserSlug(user),
            has_user_pdf: hasPdf,
            user_pdf_mtime: hasPdf ? statSync(uPdf).mtimeMs / 1000 : null,
            scheduler: compileScheduler.getStatus(),
          });
          return;
        }
        if (req.method === 'POST') {
          if (!roleAtLeast(role, 'editor')) {
            sendJson(res, 403, { ok: false, error: `Role '${role}' cannot compile (requires 'editor').` });
            return;
          }
          try {
            const raw = await readBody(req);
            const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
            const action = String(data.action || 'compile').trim().toLowerCase();
            const user = String(data.user || headerUser || role || 'Collaborator').trim() || 'Collaborator';

            if (action === 'status') {
              const uPdf = join(userBuildDirFor(room.paperDir, user), `${rootStem}.pdf`);
              const hasPdf = existsSync(uPdf);
              sendJson(res, 200, {
                ok: true,
                user,
                has_user_pdf: hasPdf,
                user_pdf_mtime: hasPdf ? statSync(uPdf).mtimeMs / 1000 : null,
                scheduler: compileScheduler.getStatus(),
              });
              return;
            }
            if (action === 'clear_cache') {
              const clr = clearUserCompileCache({ paperDir: room.paperDir, userKey: user });
              sendJson(res, 200, { ...clr, user });
              return;
            }
            if (action === 'publish_shared') {
              const pub = publishUserBuildToShared({ paperDir: room.paperDir, rootTexName, userKey: user });
              if (pub.ok) {
                engine.broadcast({
                  type: 'pdf_updated',
                  by: user,
                  byClientId: String(data.client_id || ''),
                  role,
                  shared: true,
                  ts: Date.now(),
                });
              }
              sendJson(res, pub.ok ? 200 : 400, pub);
              return;
            }
            if (action === 'compile') {
              // Flush any pending OT edits first and detect concurrent external/AI merges
              const preMergedFiles = engine.flushAll();
              let savedTexMtime = null;
              let savedCollabRev = null;
              let preservedConcurrentOt = false;
              if (typeof data.content === 'string' && !data.use_draft_overlay) {
                const rawRelForSave = data.tex_rel || rootTexName;
                let normRelForSave = rawRelForSave;
                let prevDiskText = null;
                let preSaveRev = null;
                let preSaveContent = null;
                try {
                  const resolved = engine.resolveSafeRelPath(rawRelForSave);
                  normRelForSave = resolved.relPath;
                  const existingDoc = engine.getDoc(normRelForSave);
                  if (existingDoc) {
                    preSaveRev = existingDoc.rev;
                    preSaveContent = existingDoc.content;
                  } else if (existsSync(resolved.absPath)) {
                    prevDiskText = readFileSync(resolved.absPath, 'utf-8');
                  }
                } catch {}
                const flInfo = preMergedFiles.get(normRelForSave) || preMergedFiles.get(engine._docKey(normRelForSave));
                if (!data.force && flInfo && flInfo.mergedExternal) {
                  const mergedDoc = engine.getDoc(normRelForSave);
                  sendJson(res, 409, {
                    ok: false,
                    conflict: true,
                    error: '磁盘文件已被外部或 AI 修改并完成三路合并，请确认同步后的源码再重新编译。',
                    mtime: mergedDoc && mergedDoc.lastDiskMtimeMs ? (mergedDoc.lastDiskMtimeMs / 1000) : null,
                  });
                  return;
                }
                let effExpectedMtime = data.expected_mtime;
                if (
                  !data.force
                  && flInfo
                  && !flInfo.mergedExternal
                  && flInfo.prevMtimeSec !== null
                  && effExpectedMtime !== undefined
                  && effExpectedMtime !== null
                  && Math.abs(Number(effExpectedMtime) - flInfo.prevMtimeSec) <= 2.0
                ) {
                  effExpectedMtime = flInfo.mtime;
                }
                const saveResp = await worker.call('tools/call', {
                  name: 'app_save_tex',
                  arguments: {
                    pdf_path: room.pdfPath,
                    tex_rel: normRelForSave || undefined,
                    content: data.content,
                    expected_mtime: effExpectedMtime,
                    force: Boolean(data.force),
                  },
                }, 20000);
                const saveSc = saveResp?.result?.structuredContent;
                if (saveSc && saveSc.conflict) {
                  sendJson(res, 409, saveSc);
                  return;
                }
                if (!saveSc || !saveSc.ok) {
                  sendJson(res, 400, saveSc || { ok: false, error: '保存源文件失败，已中止编译' });
                  return;
                }
                if (saveSc && saveSc.ok) {
                  savedTexMtime = saveSc.mtime ?? null;
                  try {
                    const synced = syncPostSaveToEngine(engine, normRelForSave, {
                      user,
                      prevDiskText,
                      preSaveRev,
                      preSaveContent,
                      savedMtime: savedTexMtime,
                    });
                    if (synced) {
                      savedCollabRev = synced.rev;
                      if (synced.mtime) savedTexMtime = synced.mtime;
                      if (synced.preservedConcurrentOt) preservedConcurrentOt = true;
                    }
                  } catch {}
                }
              }
              engine.flushAll();
              if (savedTexMtime === null && data.tex_rel) {
                try {
                  const { relPath: normRel, absPath } = engine.resolveSafeRelPath(data.tex_rel);
                  const dObj = engine.getDoc(normRel);
                  if (dObj && dObj.lastDiskMtimeMs) savedTexMtime = dObj.lastDiskMtimeMs / 1000;
                  else if (existsSync(absPath)) savedTexMtime = statSync(absPath).mtimeMs / 1000;
                } catch {}
              }
              const overlay = data.use_draft_overlay ? engine.collectDraftOverlay(user) : new Map();
              const buildRes = await compileScheduler.schedule(room.roomId, user, () =>
                compileUserIsolatedInSandbox({
                  paperDir: room.paperDir,
                  rootTexName,
                  userKey: user,
                  overlayMap: overlay,
                  engine: String(data.engine || 'auto'),
                  runBibtex: normalizeRunBibtexParam(data.run_bibtex, 'auto'),
                  cleanCache: Boolean(data.clean_cache),
                  sandboxMode,
                  dockerImage,
                }),
              );
              if (buildRes.busy) {
                sendJson(res, 429, buildRes);
                return;
              }
              if (savedTexMtime !== null) buildRes.tex_mtime = savedTexMtime;
              if (savedCollabRev !== null) buildRes.collab_rev = savedCollabRev;
              if (preservedConcurrentOt) buildRes.preserved_concurrent_ot = true;
              if (buildRes.ok && buildRes.pdf_path) {
                try {
                  const metaResp = await worker.call('tools/call', {
                    name: 'app_get_meta',
                    arguments: { pdf_path: buildRes.pdf_path },
                  }, 20000);
                  const metaSc = metaResp?.result?.structuredContent;
                  if (metaSc && Array.isArray(metaSc.pages)) {
                    buildRes.pages = metaSc.pages;
                    buildRes.page_count = metaSc.pages.length;
                  }
                } catch {}
                const shouldPublish = !data.use_draft_overlay && (data.publish_shared === true || (role === 'owner' && data.publish_shared !== false));
                if (shouldPublish) {
                  const pub = publishUserBuildToShared({ paperDir: room.paperDir, rootTexName, userKey: user });
                  buildRes.published_shared = Boolean(pub.ok);
                  if (pub.ok) {
                    engine.broadcast({
                      type: 'pdf_updated',
                      by: user,
                      byClientId: String(data.client_id || ''),
                      role,
                      shared: true,
                      ts: Date.now(),
                    });
                  }
                } else {
                  buildRes.published_shared = false;
                }
              }
              sendJson(res, 200, buildRes);
              return;
            }
            sendJson(res, 400, { ok: false, error: `Unknown compile action: ${action}` });
          } catch (err) {
            sendJson(res, 500, { ok: false, error: String(err?.message || err) });
          }
          return;
        }
      }

      // 4c. Per-User Isolated Compiled PDF SVG Page Endpoint (/r/<roomId>/api/user_pdf/page/<idx>.svg)
      const userPdfSvgMatch = subPath.match(/^\/api\/user_pdf\/page\/(\d+)\.svg$/);
      if (req.method === 'GET' && userPdfSvgMatch) {
        if (!roleAtLeast(role, 'editor')) {
          sendJson(res, 403, { ok: false, error: 'Forbidden' });
          return;
        }
        const pageIdx = parseInt(userPdfSvgMatch[1], 10);
        const headerUser = typeof req.headers['x-collab-user'] === 'string' ? req.headers['x-collab-user'].trim() : '';
        const user = String(reqUrl.searchParams.get('user') || headerUser || role || 'Collaborator').trim();
        const rootStem = basename(resolveRootTexName(room), '.tex');
        const userPdf = join(userBuildDirFor(room.paperDir, user), `${rootStem}.pdf`);
        if (!existsSync(userPdf)) {
          sendJson(res, 404, { ok: false, error: 'Personal isolated build PDF not built yet' });
          return;
        }
        try {
          const svgArgs = { pdf_path: userPdf, page_idx: pageIdx };
          const chunkIdxRaw = reqUrl.searchParams.get('chunk_idx');
          const chunkIdRaw = reqUrl.searchParams.get('chunk_id');
          if (chunkIdxRaw !== null && /^\d+$/.test(chunkIdxRaw)) svgArgs.chunk_idx = parseInt(chunkIdxRaw, 10);
          if (chunkIdRaw) svgArgs.chunk_id = chunkIdRaw;
          const svgResp = await worker.call('tools/call', {
            name: 'app_get_page_svg',
            arguments: svgArgs,
          }, 30000);
          sendJson(res, 200, svgResp?.result?.structuredContent || {});
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }

      // 4d. Per-User Isolated SyncTeX Endpoint (/r/<roomId>/api/user_synctex)
      if (req.method === 'POST' && subPath === '/api/user_synctex') {
        if (!roleAtLeast(role, 'editor')) {
          sendJson(res, 403, { ok: false, error: 'Forbidden' });
          return;
        }
        try {
          const raw = await readBody(req);
          const data = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
          const headerUser = typeof req.headers['x-collab-user'] === 'string' ? req.headers['x-collab-user'].trim() : '';
          const user = String(data.user || headerUser || role || 'Collaborator').trim();
          const rootStem = basename(resolveRootTexName(room), '.tex');
          const userPdf = join(userBuildDirFor(room.paperDir, user), `${rootStem}.pdf`);
          if (!existsSync(userPdf)) {
            sendJson(res, 404, { ok: false, error: 'Personal isolated build PDF not built yet' });
            return;
          }
          const stArgs = {
            direction: String(data.direction || 'inverse'),
            pdf_path: userPdf,
          };
          if (data.page !== undefined) stArgs.page = data.page;
          if (data.x !== undefined) stArgs.x = data.x;
          if (data.y !== undefined) stArgs.y = data.y;
          if (data.tex_rel !== undefined) stArgs.tex_rel = data.tex_rel;
          if (data.line !== undefined) stArgs.line = data.line;
          if (data.col !== undefined) stArgs.col = data.col;
          const stResp = await worker.call('tools/call', {
            name: 'app_synctex',
            arguments: stArgs,
          }, 15000);
          sendJson(res, 200, stResp?.result?.structuredContent || { ok: false, error: 'SyncTeX failed' });
        } catch (err) {
          sendJson(res, 500, { ok: false, error: String(err?.message || err) });
        }
        return;
      }

      // 5. Room-Authenticated & RBAC-Protected MCP RPC (/r/<roomId>/rpc)
      if (req.method === 'POST' && subPath === '/rpc') {
        try {
          const raw = await readBody(req);
          const body = raw.length ? JSON.parse(raw.toString('utf-8')) : {};
          const toolName = String(body?.name || '').trim();
          if (!toolName) {
            sendJson(res, 400, { error: { code: 400, message: 'Missing tool name' } });
            return;
          }

          const check = authorizeAndScopeToolCall(room, role, toolName, body.arguments || {});
          if (!check.ok) {
            sendJson(res, check.status, { error: { code: check.status, message: check.error } });
            return;
          }

          // Local-only state isolation in multi-user mode
          if (toolName === 'app_save_state') {
            sendJson(res, 200, { jsonrpc: '2.0', result: { structuredContent: { ok: true, local_only: true } } });
            return;
          }
          if (toolName === 'app_get_state') {
            sendJson(res, 200, {
              jsonrpc: '2.0',
              result: {
                structuredContent: {
                  ok: true,
                  last_pdf: room.pdfPath,
                  recent_papers: [{ pdf_path: room.pdfPath, name: basename(room.pdfPath) }],
                  ui_state: {},
                },
              },
            });
            return;
          }

          // Flush OT edits before reading/saving/compiling/diffing/git-syncing
          let rpcFlushedMap = new Map();
          if (['app_save_tex', 'app_compile_tex', 'app_git_sync', 'app_git_history', 'app_build_diff_pdf', 'app_get_tex', 'app_edits'].includes(toolName)) {
            rpcFlushedMap = engine.flushAll();
          }

          // Overleaf-style per-user isolated incremental compile for ALL room `app_compile_tex` calls
          if (toolName === 'app_compile_tex') {
            const headerUser = typeof req.headers['x-collab-user'] === 'string' ? req.headers['x-collab-user'].trim() : '';
            const actor = String(body.user || body.author || headerUser || role || 'Collaborator').trim();
            const rootTexName = resolveRootTexName(room);
            let savedMeta = null;
            let syncedRev = null;
            if (typeof check.scopedArgs.content === 'string') {
              const rawRelForSave = check.scopedArgs.tex_rel || rootTexName;
              let normRelForSave = rawRelForSave;
              let prevDiskText = null;
              let preSaveRev = null;
              let preSaveContent = null;
              try {
                const resolved = engine.resolveSafeRelPath(rawRelForSave);
                normRelForSave = resolved.relPath;
                const existingDoc = engine.getDoc(normRelForSave);
                if (existingDoc) {
                  preSaveRev = existingDoc.rev;
                  preSaveContent = existingDoc.content;
                } else if (existsSync(resolved.absPath)) {
                  prevDiskText = readFileSync(resolved.absPath, 'utf-8');
                }
              } catch {}
              const flInfo = rpcFlushedMap.get(normRelForSave) || rpcFlushedMap.get(engine._docKey(normRelForSave));
              if (!check.scopedArgs.force && flInfo && flInfo.mergedExternal) {
                const mergedDoc = engine.getDoc(normRelForSave);
                sendJson(res, 200, {
                  jsonrpc: '2.0',
                  result: {
                    structuredContent: {
                      ok: false,
                      conflict: true,
                      error: '磁盘文件已被外部或 AI 修改并完成三路合并，请确认同步后的源码再重新编译。',
                      mtime: mergedDoc && mergedDoc.lastDiskMtimeMs ? (mergedDoc.lastDiskMtimeMs / 1000) : null,
                    },
                  },
                });
                return;
              }
              let effExpectedMtime = check.scopedArgs.expected_mtime;
              if (
                !check.scopedArgs.force
                && flInfo
                && !flInfo.mergedExternal
                && flInfo.prevMtimeSec !== null
                && effExpectedMtime !== undefined
                && effExpectedMtime !== null
                && Math.abs(Number(effExpectedMtime) - flInfo.prevMtimeSec) <= 2.0
              ) {
                effExpectedMtime = flInfo.mtime;
              }
              const saveResp = await worker.call('tools/call', {
                name: 'app_save_tex',
                arguments: {
                  pdf_path: room.pdfPath,
                  tex_rel: normRelForSave,
                  content: check.scopedArgs.content,
                  expected_mtime: effExpectedMtime,
                  force: Boolean(check.scopedArgs.force),
                },
              }, 20000);
              const saveSc = saveResp?.result?.structuredContent;
              if (saveSc && saveSc.conflict) {
                sendJson(res, 200, { jsonrpc: '2.0', result: { structuredContent: saveSc } });
                return;
              }
              if (!saveSc || !saveSc.ok) {
                sendJson(res, 200, {
                  jsonrpc: '2.0',
                  result: { structuredContent: saveSc || { ok: false, error: '保存源文件失败，已中止编译' } },
                });
                return;
              }
              savedMeta = saveSc;
              if (saveSc && saveSc.ok) {
                try {
                  const synced = syncPostSaveToEngine(engine, normRelForSave, {
                    user: actor,
                    prevDiskText,
                    preSaveRev,
                    preSaveContent,
                    savedMtime: saveSc.mtime ?? null,
                  });
                  if (synced) {
                    syncedRev = synced.rev;
                    if (synced.mtime && savedMeta) savedMeta.mtime = synced.mtime;
                  }
                } catch {}
              }
            }
            engine.flushAll();
            const compiled = await compileScheduler.schedule(room.roomId, actor, () =>
              compileUserIsolatedInSandbox({
                paperDir: room.paperDir,
                rootTexName,
                userKey: actor,
                engine: String(check.scopedArgs.engine || 'auto'),
                runBibtex: normalizeRunBibtexParam(check.scopedArgs.run_bibtex, 'auto'),
                sandboxMode,
                dockerImage,
              }),
            );
            if (savedMeta) {
              compiled.saved = true;
              compiled.tex_mtime = savedMeta.mtime;
              compiled.tex_mtime_str = savedMeta.mtime_str;
              if (savedMeta.spans) compiled.spans = savedMeta.spans;
              if (savedMeta.item_files) compiled.item_files = savedMeta.item_files;
              if (savedMeta.tex_files) compiled.tex_files = savedMeta.tex_files;
              if (syncedRev !== null) compiled.collab_rev = syncedRev;
            }
            if (compiled.ok && compiled.pdf_path) {
              try {
                const metaResp = await worker.call('tools/call', {
                  name: 'app_get_meta',
                  arguments: { pdf_path: compiled.pdf_path },
                }, 20000);
                const metaSc = metaResp?.result?.structuredContent;
                if (metaSc && Array.isArray(metaSc.pages)) {
                  compiled.pages = metaSc.pages;
                  compiled.page_count = metaSc.pages.length;
                }
              } catch {}
              if (role === 'owner' && body.arguments?.publish_shared !== false) {
                const pub = publishUserBuildToShared({ paperDir: room.paperDir, rootTexName, userKey: actor });
                compiled.published_shared = Boolean(pub.ok);
                if (pub.ok) {
                  engine.broadcast({
                    type: 'pdf_updated',
                    by: actor,
                    byClientId: String(body.client_id || ''),
                    role,
                    shared: true,
                    ts: Date.now(),
                  });
                }
              } else {
                compiled.published_shared = false;
              }
            }
            sendJson(res, 200, { jsonrpc: '2.0', result: { structuredContent: compiled } });
            return;
          }

          let prevSaveDiskText = null;
          let normRelSaveRpc = '';
          let preSaveRevRpc = null;
          let preSaveContentRpc = null;
          if (toolName === 'app_save_tex') {
            const rawRelForSave = check.scopedArgs.tex_rel || resolveRootTexName(room);
            normRelSaveRpc = rawRelForSave;
            try {
              const resolved = engine.resolveSafeRelPath(rawRelForSave);
              normRelSaveRpc = resolved.relPath;
              const existingDoc = engine.getDoc(normRelSaveRpc);
              if (existingDoc) {
                preSaveRevRpc = existingDoc.rev;
                preSaveContentRpc = existingDoc.content;
              } else if (existsSync(resolved.absPath)) {
                prevSaveDiskText = readFileSync(resolved.absPath, 'utf-8');
              }
            } catch {}
            const flInfo = rpcFlushedMap.get(normRelSaveRpc) || rpcFlushedMap.get(engine._docKey(normRelSaveRpc));
            if (!check.scopedArgs.force && flInfo && flInfo.mergedExternal) {
              const mergedDoc = engine.getDoc(normRelSaveRpc);
              sendJson(res, 200, {
                jsonrpc: '2.0',
                result: {
                  structuredContent: {
                    ok: false,
                    conflict: true,
                    error: '磁盘文件已被外部或 AI 修改并完成三路合并，请确认同步后的最新内容再保存。',
                    mtime: mergedDoc && mergedDoc.lastDiskMtimeMs ? (mergedDoc.lastDiskMtimeMs / 1000) : null,
                  },
                },
              });
              return;
            }
            if (
              !check.scopedArgs.force
              && flInfo
              && !flInfo.mergedExternal
              && flInfo.prevMtimeSec !== null
              && check.scopedArgs.expected_mtime !== undefined
              && check.scopedArgs.expected_mtime !== null
              && Math.abs(Number(check.scopedArgs.expected_mtime) - flInfo.prevMtimeSec) <= 2.0
            ) {
              check.scopedArgs.expected_mtime = flInfo.mtime;
            }
          }

          const rpcTimeout = ['app_compile_tex', 'app_git_sync', 'app_build_diff_pdf'].includes(toolName) ? 130000 : 65000;
          const rpcResp = await worker.call('tools/call', {
            name: toolName,
            arguments: check.scopedArgs,
          }, rpcTimeout);

          // Broadcast real-time side effects to all room collaborators
          const sc = rpcResp?.result?.structuredContent;
          if (toolName === 'app_save_tex' && sc && sc.ok) {
            const rel = normRelSaveRpc || check.scopedArgs.tex_rel || resolveRootTexName(room);
            try {
              const headerUser = typeof req.headers['x-collab-user'] === 'string' ? req.headers['x-collab-user'].trim() : '';
              const actor = String(body.user || body.author || headerUser || role || 'Editor').trim();
              const synced = syncPostSaveToEngine(engine, rel, {
                user: actor,
                prevDiskText: prevSaveDiskText,
                preSaveRev: preSaveRevRpc,
                preSaveContent: preSaveContentRpc,
                savedMtime: sc.mtime ?? null,
              });
              if (synced) {
                sc.collab_rev = synced.rev;
                if (synced.mtime) sc.mtime = synced.mtime;
                if (synced.preservedConcurrentOt) sc.preserved_concurrent_ot = true;
              }
            } catch {
              // ignore if file wasn't open in OT map yet
            }
          } else if (toolName === 'app_git_sync' && String(check.scopedArgs.action || '') === 'pull' && sc && sc.ok && sc.updated) {
            for (const doc of Array.from(engine.docs.values())) {
              try {
                const synced = engine.syncDocFromDisk(doc.relPath, { user: 'Git Pull' });
                if (synced) {
                  engine.broadcast({
                    type: 'doc_sync',
                    file: doc.relPath,
                    rev: synced.rev,
                    content: synced.content,
                    mtime: doc.lastDiskMtimeMs ? (doc.lastDiskMtimeMs / 1000) : null,
                    reason: 'Git Pull 更新了源文件',
                  });
                }
              } catch {}
            }
            engine.broadcast({ type: 'edits_updated', file: '', edits: engine.getEditsSummary() });
            engine.broadcast({ type: 'pdf_updated', by: role, shared: true, ts: Date.now() });
          } else if (toolName === 'app_edits' && sc && sc.ok && String(check.scopedArgs.action || '') === 'clear') {
            engine.edits = engine._loadEdits();
            engine.broadcast({ type: 'edits_updated', file: '', edits: engine.getEditsSummary() });
          } else if (toolName === 'app_compile_tex' && sc && sc.ok) {
            engine.broadcast({ type: 'pdf_updated', by: role, ts: Date.now() });
          } else if (toolName === 'app_comments' && sc && sc.ok) {
            const act = String(check.scopedArgs.action || '');
            if (['create_thread', 'reply', 'resolve', 'reopen', 'reanchor_thread', 'delete_thread'].includes(act)) {
              engine.broadcast({ type: 'comments_updated', action: act, by: role, ts: Date.now() });
            }
          } else if (toolName === 'app_git_history' && check.scopedArgs.action === 'restore_file' && sc && sc.ok) {
            const rel = String(check.scopedArgs.rel_path || '');
            try {
              const synced = engine.syncDocFromDisk(rel);
              if (synced) {
                engine.broadcast({
                  type: 'doc_sync',
                  file: rel,
                  rev: synced.rev,
                  content: synced.content,
                  reason: '历史版本回滚',
                });
              }
            } catch {}
          }

          sendJson(res, 200, rpcResp);
        } catch (err) {
          sendJson(res, 500, { error: { code: 500, message: String(err?.message || err) } });
        }
        return;
      }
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
  // Exceed Python collab_http_proxy keep-alive pool TTL (20s) so server never closes idle sockets prematurely.
  httpServer.keepAliveTimeout = 65_000;
  httpServer.headersTimeout = 70_000;

  // ---- WebSocket Live Collaboration Server (/r/<roomId>/ws) ----
  const wss = attachWebSocketServer(httpServer, {
    heartbeatMs,
    onUpgrade(req) {
      let reqUrl;
      try {
        reqUrl = new URL(req.url || '/', `http://${host}:${port || 8790}`);
      } catch {
        return { ok: false, status: 400, error: 'Invalid WebSocket URL' };
      }
      const m = reqUrl.pathname.match(/^\/r\/([^/]+)\/ws$/);
      if (!m) return { ok: false, status: 404, error: 'Unknown WebSocket endpoint' };
      const targetRoomId = safeDecodeUriComponent(m[1]);
      if (targetRoomId === null) return { ok: false, status: 400, error: 'Invalid percent-encoding in roomId' };
      const auth = authenticateRoomRequest(targetRoomId, req, reqUrl);
      if (!auth.ok) return { ok: false, status: auth.status, error: auth.error };
      const user = String(reqUrl.searchParams.get('user') || '').trim() || `User-${randomBytes(2).toString('hex')}`;
      const tabId = String(reqUrl.searchParams.get('tabId') || '').trim().slice(0, 64);
      const deviceId = String(reqUrl.searchParams.get('deviceId') || '').trim().slice(0, 64);
      return {
        ok: true,
        context: {
          room: auth.room,
          role: auth.role,
          user,
          tabId,
          deviceId,
          hostKey: computeClientHostKey(req, auth.room.roomId),
          origin: buildRequestOrigin(req, host, httpServer.address()?.port || port),
        },
      };
    },
    onConnection(ws, _req, ctx) {
      const { room, role, user, tabId, deviceId, hostKey, origin } = ctx;
      const engine = getOrCreateEngine(room);
      const { evictedIds, wsProbeClients } = engine.evictStaleClientsOnReconnect({
        tabId,
        deviceId,
        hostKey,
        user,
        role,
        staleRelayMs: STALE_RELAY_EVICT_MS,
        staleHiddenRelayMs: STALE_HIDDEN_RELAY_EVICT_MS,
        relayLookup: relayClients,
      });
      for (const evictedCid of evictedIds) {
        relayClients.delete(evictedCid);
      }
      for (const cand of wsProbeClients) {
        probeWsClientLiveness(engine, cand, { deferSyncBroadcast: true });
      }
      const clientId = `cli_${randomBytes(6).toString('hex')}`;
      const client = engine.addClient({ clientId, user, role, ws, tabId, deviceId, hostKey });

      ws.send({
        type: 'welcome',
        clientId,
        hostKey: client.hostKey || '',
        roomId: room.roomId,
        roomTitle: room.title,
        role,
        user: client.user,
        color: client.color,
        sandboxMode,
        members: engine.listPresence(),
        edits: engine.getEditsSummary(),
        inviteLinks: registry.buildInviteLinks(room, origin, role),
      });
      engine.broadcast({ type: 'presence', members: engine.listPresence() }, clientId);

      ws.on('message', (raw) => {
        if (typeof raw !== 'string') return;
        let msg;
        try {
          msg = JSON.parse(raw);
        } catch {
          ws.send({ type: 'error', message: 'Invalid JSON frame' });
          return;
        }
        dispatchCollabMsg({ room, role, engine, client, ws, msg });
      });

      ws.on('close', () => {
        engine.removeClient(clientId);
        engine.broadcast({ type: 'presence', members: engine.listPresence() });
      });
    },
  });

  const listenOn = (tryPort) =>
    new Promise((resolveListen, rejectListen) => {
      httpServer.once('error', rejectListen);
      httpServer.listen(tryPort, host, () => {
        httpServer.removeListener('error', rejectListen);
        resolveListen();
      });
    });

  try {
    await listenOn(port);
  } catch (err) {
    if (autoPort && err && err.code === 'EADDRINUSE' && port !== 0) {
      // Try a small deterministic nearby range (e.g. 8791..8799) before falling back to random port 0
      let bound = false;
      const maxProbe = Math.min(65535, port + 9);
      for (let cand = port + 1; cand <= maxProbe; cand++) {
        try {
          await listenOn(cand);
          bound = true;
          break;
        } catch (e2) {
          if (!e2 || e2.code !== 'EADDRINUSE') throw e2;
        }
      }
      if (!bound) {
        await listenOn(0);
      }
    } else {
      throw err;
    }
  }

  const addr = httpServer.address();
  const actualPort = typeof addr === 'object' && addr ? addr.port : port;
  const lanIps = detectLanAddresses();
  const primaryIp = lanIps[0]?.ip || '127.0.0.1';
  const displayHost = host === '0.0.0.0' ? primaryIp : host;
  const baseUrl = `http://${host === '0.0.0.0' ? '127.0.0.1' : host}:${actualPort}`;
  const lanBaseUrl = `http://${displayHost}:${actualPort}`;

  if (jsonReady) {
    const primaryRoom = initialRooms[0] || null;
    const readyPayload = {
      ready: true,
      host,
      port: actualPort,
      sandboxMode,
      serverCodeHash: SERVER_CODE_HASH,
      adminToken,
      primaryIp,
      lanIps,
      room: primaryRoom
        ? {
            roomId: primaryRoom.roomId,
            title: primaryRoom.title,
            pdfPath: primaryRoom.pdfPath,
            tokens: primaryRoom.tokens,
            inviteLinks: registry.buildInviteLinks(primaryRoom, lanBaseUrl, 'owner'),
            localWsUrl: `ws://127.0.0.1:${actualPort}/r/${encodeURIComponent(primaryRoom.roomId)}/ws`,
            localApiBase: `http://127.0.0.1:${actualPort}/r/${encodeURIComponent(primaryRoom.roomId)}/api`,
          }
        : null,
    };
    process.stdout.write(`__CHENGMEN_READY__:${JSON.stringify(readyPayload)}\n`);
  } else if (!quiet) {
    console.log(`[chengmen-collab] Server running at http://${host}:${actualPort} (sandbox=${sandboxMode})`);
    if (lanIps.length) {
      console.log(`[chengmen-collab] Detected LAN IPs: ${lanIps.map((x) => `${x.ip} (${x.label})`).join(', ')}`);
    }
    console.log(`[chengmen-collab] Admin Token: ${adminToken}`);
    for (const room of initialRooms) {
      const links = registry.buildInviteLinks(room, lanBaseUrl, 'owner');
      console.log(`[chengmen-collab] Room '${room.roomId}' (${basename(room.pdfPath)}):`);
      console.log(`  Owner:     ${links.owner}`);
      console.log(`  Editor:    ${links.editor}`);
      console.log(`  Commenter: ${links.commenter}`);
      console.log(`  Viewer:    ${links.viewer}`);
    }
  }

  let parentWatchTimer = null;
  if (Number.isInteger(parentPid) && parentPid > 0) {
    parentWatchTimer = setInterval(() => {
      try {
        process.kill(parentPid, 0);
      } catch (e) {
        if (e && e.code === 'ESRCH') {
          clearInterval(parentWatchTimer);
          parentWatchTimer = null;
          close().finally(() => process.exit(0));
        }
      }
    }, 3000);
    if (typeof parentWatchTimer.unref === 'function') parentWatchTimer.unref();
  }

  async function close() {
    if (parentWatchTimer) {
      clearInterval(parentWatchTimer);
      parentWatchTimer = null;
    }
    clearInterval(relayReaper);
    for (const t of wsProbeTimers.values()) clearTimeout(t);
    wsProbeTimers.clear();
    relayClients.clear();
    for (const eng of engines.values()) eng.flushAll();
    wss.closeAll();
    const closeP = new Promise((r) => httpServer.close(() => r()));
    if (typeof httpServer.closeAllConnections === 'function') {
      try { httpServer.closeAllConnections(); } catch {}
    }
    await closeP;
    worker.close();
  }

  return {
    httpServer,
    port: actualPort,
    baseUrl,
    lanBaseUrl,
    primaryIp,
    lanIps,
    adminToken,
    serverCodeHash: SERVER_CODE_HASH,
    registry,
    engines,
    relayClients,
    initialRooms,
    close,
  };
}

// ---- CLI entry point ----
function parseCliArgs(argv) {
  const opts = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--host' && argv[i + 1]) opts.host = argv[++i];
    else if (a === '--port' && argv[i + 1]) opts.port = parseInt(argv[++i], 10);
    else if (a === '--auto-port') opts.autoPort = true;
    else if (a === '--json-ready') { opts.jsonReady = true; opts.quiet = true; }
    else if (a === '--parent-pid' && argv[i + 1]) opts.parentPid = parseInt(argv[++i], 10);
    else if (a === '--pdf' && argv[i + 1]) opts.pdfPath = argv[++i];
    else if (a === '--paper-dir' && argv[i + 1]) opts.paperDir = argv[++i];
    else if (a === '--room' && argv[i + 1]) opts.roomId = argv[++i];
    else if (a === '--data-dir' && argv[i + 1]) opts.dataDir = argv[++i];
    else if (a === '--sandbox' && argv[i + 1]) opts.sandboxMode = argv[++i].toLowerCase();
    else if (a === '--docker-image' && argv[i + 1]) opts.dockerImage = argv[++i];
    else if (a === '--admin-token' && argv[i + 1]) opts.adminToken = argv[++i];
  }
  return opts;
}

const isDirectRun = process.argv[1] && resolve(process.argv[1]) === resolve(fileURLToPath(import.meta.url));
if (isDirectRun) {
  const cliOpts = parseCliArgs(process.argv.slice(2));
  startCollabServer(cliOpts)
    .then((handle) => {
      const onSig = () => {
        handle.close().finally(() => process.exit(0));
      };
      process.on('SIGINT', onSig);
      process.on('SIGTERM', onSig);
    })
    .catch((err) => {
      console.error('[chengmen-collab] Startup failed:', err?.message || err);
      process.exit(1);
    });
}

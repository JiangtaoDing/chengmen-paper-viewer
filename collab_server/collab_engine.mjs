/**
 * Convergent Operational Transformation (OT), Live Presence, and TeXPage-style
 * Async Personal Draft + 3-Way Merge Engine for Chengmen Paper Viewer.
 *
 * TextOp representation (classic Jupiter / ot.js):
 *   Array of components:
 *     - positive integer `n`: retain `n` characters
 *     - negative integer `-d`: delete `d` characters
 *     - non-empty string `s`: insert `s`
 *
 * Satisfies TP1 convergence for ALL pairs of concurrent edits:
 *   applyOp(applyOp(doc, opA), opBPrime) === applyOp(applyOp(doc, opB), opAPrime)
 */

import { randomBytes } from 'node:crypto';
import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { basename, dirname, extname, isAbsolute, join, normalize, relative, resolve, sep } from 'node:path';
import { safeUserSlug } from './sandbox_compiler.mjs';

const MAX_OP_HISTORY = 600;
const FLUSH_DEBOUNCE_MS = 650;
const IS_CASE_INSENSITIVE_FS = process.platform === 'win32' || process.platform === 'darwin';
const EDITABLE_COLLAB_EXTS = new Set(['.tex', '.bib', '.cls', '.sty', '.bst', '.md', '.txt']);
const FORBIDDEN_COLLAB_DIRS = new Set([
  '.git', '.paper_viewer', '.hg', '.svn', '.venv', 'venv', 'node_modules', '__pycache__', '.vscode',
]);

function normalizeDiskText(raw) {
  const noBom = String(raw ?? '').replace(/^\uFEFF/, '');
  const eol = noBom.includes('\r\n') ? '\r\n' : '\n';
  return { content: noBom.replace(/\r\n/g, '\n'), eol };
}

const USER_COLORS = [
  '#6aa1ff', '#f59e0b', '#10b981', '#ec4899',
  '#a78bfa', '#38bdf8', '#fb7185', '#34d399',
];

// ============================================================================
// Pure OT primitives (TextOp)
// ============================================================================

export function normalizeOp(ops) {
  const out = [];
  for (const comp of ops || []) {
    if (typeof comp === 'number') {
      if (!Number.isFinite(comp) || !Number.isInteger(comp) || comp === 0) continue;
      if (out.length > 0 && typeof out[out.length - 1] === 'number') {
        const prev = out[out.length - 1];
        if ((prev > 0 && comp > 0) || (prev < 0 && comp < 0)) {
          out[out.length - 1] = prev + comp;
          continue;
        }
      }
      out.push(comp);
    } else if (typeof comp === 'string') {
      if (!comp.length) continue;
      if (out.length > 0 && typeof out[out.length - 1] === 'string') {
        out[out.length - 1] += comp;
      } else {
        out.push(comp);
      }
    } else {
      throw new Error(`Invalid TextOp component: ${typeof comp}`);
    }
  }
  return out;
}

export function opLengths(ops) {
  let baseLen = 0;
  let targetLen = 0;
  for (const c of ops) {
    if (typeof c === 'number') {
      if (c > 0) {
        baseLen += c;
        targetLen += c;
      } else if (c < 0) {
        baseLen += -c;
      }
    } else if (typeof c === 'string') {
      targetLen += c.length;
    } else {
      throw new Error(`Invalid TextOp component: ${typeof c}`);
    }
  }
  return { baseLen, targetLen };
}

export function isNoopOp(ops) {
  for (const c of ops) {
    if (typeof c === 'string' && c.length > 0) return false;
    if (typeof c === 'number' && c < 0) return false;
  }
  return true;
}

export function applyOp(text, ops) {
  const src = String(text ?? '');
  const { baseLen } = opLengths(ops);
  if (baseLen !== src.length) {
    throw new Error(`Op base length (${baseLen}) does not match document length (${src.length})`);
  }
  let idx = 0;
  const parts = [];
  for (const c of ops) {
    if (typeof c === 'number') {
      if (c > 0) {
        parts.push(src.slice(idx, idx + c));
        idx += c;
      } else if (c < 0) {
        idx += -c;
      }
    } else if (typeof c === 'string') {
      parts.push(c);
    }
  }
  return parts.join('');
}

export function computeMinimalOp(oldText, newText) {
  const a = String(oldText ?? '');
  const b = String(newText ?? '');
  if (a === b) return a.length ? [a.length] : [];

  const minLen = Math.min(a.length, b.length);
  let prefix = 0;
  while (prefix < minLen && a.charCodeAt(prefix) === b.charCodeAt(prefix)) {
    prefix++;
  }
  let suffix = 0;
  const maxSuffix = minLen - prefix;
  while (
    suffix < maxSuffix &&
    a.charCodeAt(a.length - 1 - suffix) === b.charCodeAt(b.length - 1 - suffix)
  ) {
    suffix++;
  }

  const delLen = a.length - prefix - suffix;
  const insStr = b.slice(prefix, b.length - suffix);
  const raw = [];
  if (prefix > 0) raw.push(prefix);
  if (delLen > 0) raw.push(-delLen);
  if (insStr.length > 0) raw.push(insStr);
  if (suffix > 0) raw.push(suffix);
  return normalizeOp(raw);
}

/**
 * Transform two concurrent operations (opsA, opsB) created against the same base document.
 * Returns [opsAPrime, opsBPrime] such that:
 *   applyOp(applyOp(S, opsA), opsBPrime) === applyOp(applyOp(S, opsB), opsAPrime)
 * Tie-breaker: when both insert at the same position, `opsA` goes first.
 */
export function transformOps(rawA, rawB) {
  const opsA = normalizeOp(rawA);
  const opsB = normalizeOp(rawB);
  const lenA = opLengths(opsA).baseLen;
  const lenB = opLengths(opsB).baseLen;
  if (lenA !== lenB) {
    throw new Error(`Cannot transform ops with mismatched base lengths (${lenA} vs ${lenB})`);
  }

  const aPrime = [];
  const bPrime = [];
  let i1 = 0;
  let i2 = 0;
  let op1 = opsA[i1++];
  let op2 = opsB[i2++];

  while (op1 !== undefined || op2 !== undefined) {
    if (typeof op1 === 'string') {
      aPrime.push(op1);
      bPrime.push(op1.length);
      op1 = opsA[i1++];
      continue;
    }
    if (typeof op2 === 'string') {
      aPrime.push(op2.length);
      bPrime.push(op2);
      op2 = opsB[i2++];
      continue;
    }

    if (op1 === undefined || op2 === undefined) {
      throw new Error('Unexpected end of operation during transformOps');
    }

    if (op1 > 0 && op2 > 0) {
      const m = Math.min(op1, op2);
      aPrime.push(m);
      bPrime.push(m);
      op1 = op1 === m ? opsA[i1++] : op1 - m;
      op2 = op2 === m ? opsB[i2++] : op2 - m;
    } else if (op1 < 0 && op2 < 0) {
      const d1 = -op1;
      const d2 = -op2;
      const m = Math.min(d1, d2);
      op1 = d1 === m ? opsA[i1++] : -(d1 - m);
      op2 = d2 === m ? opsB[i2++] : -(d2 - m);
    } else if (op1 < 0 && op2 > 0) {
      const d1 = -op1;
      const m = Math.min(d1, op2);
      aPrime.push(-m);
      op1 = d1 === m ? opsA[i1++] : -(d1 - m);
      op2 = op2 === m ? opsB[i2++] : op2 - m;
    } else if (op1 > 0 && op2 < 0) {
      const d2 = -op2;
      const m = Math.min(op1, d2);
      bPrime.push(-m);
      op1 = op1 === m ? opsA[i1++] : op1 - m;
      op2 = d2 === m ? opsB[i2++] : -(d2 - m);
    }
  }

  return [normalizeOp(aPrime), normalizeOp(bPrime)];
}

/**
 * Transform a 0-based character cursor index through a TextOp.
 */
export function transformIndex(index, ops) {
  let oldPos = 0;
  let newPos = 0;
  const target = Math.max(0, Number(index) || 0);
  for (const c of ops) {
    if (typeof c === 'string') {
      if (oldPos <= target) {
        newPos += c.length;
      }
    } else if (c > 0) {
      if (target <= oldPos + c) {
        return newPos + (target - oldPos);
      }
      oldPos += c;
      newPos += c;
    } else if (c < 0) {
      const del = -c;
      if (target <= oldPos + del) {
        return newPos;
      }
      oldPos += del;
    }
  }
  return newPos;
}

// ============================================================================
// Pure-JS Line-Level 3-Way Merge (Async Personal Draft -> Shared Main)
// ============================================================================

function splitLinesKeepEmpty(text) {
  const s = String(text ?? '').replace(/\r\n/g, '\n');
  if (!s) return [];
  return s.split('\n');
}

function lcsDiffHunks(baseLines, targetLines) {
  // Trim identical prefix & suffix for fast performance on large LaTeX files
  let p = 0;
  const minLen = Math.min(baseLines.length, targetLines.length);
  while (p < minLen && baseLines[p] === targetLines[p]) p++;
  let s = 0;
  const maxS = minLen - p;
  while (
    s < maxS &&
    baseLines[baseLines.length - 1 - s] === targetLines[targetLines.length - 1 - s]
  ) {
    s++;
  }

  const bMid = baseLines.slice(p, baseLines.length - s);
  const tMid = targetLines.slice(p, targetLines.length - s);
  if (bMid.length === 0 && tMid.length === 0) return [];

  // Guard DP matrix memory on massive diffs
  if (bMid.length * tMid.length > 4_000_000) {
    return [{
      bStart: p,
      bEnd: baseLines.length - s,
      lines: tMid,
    }];
  }

  const m = bMid.length;
  const n = tMid.length;
  const dp = new Int32Array((m + 1) * (n + 1));
  const cols = n + 1;

  for (let i = m - 1; i >= 0; i--) {
    const rowOff = i * cols;
    const nextOff = (i + 1) * cols;
    for (let j = n - 1; j >= 0; j--) {
      if (bMid[i] === tMid[j]) {
        dp[rowOff + j] = dp[nextOff + j + 1] + 1;
      } else {
        const down = dp[nextOff + j];
        const right = dp[rowOff + j + 1];
        dp[rowOff + j] = down >= right ? down : right;
      }
    }
  }

  // Extract maximal changed hunks anchored to base indices
  const hunks = [];
  let i = 0;
  let j = 0;
  let curBStart = null;
  let curLines = [];

  const flush = (bEndAbs) => {
    if (curBStart !== null) {
      hunks.push({ bStart: curBStart, bEnd: bEndAbs, lines: curLines });
      curBStart = null;
      curLines = [];
    }
  };

  while (i < m && j < n) {
    if (bMid[i] === tMid[j]) {
      flush(p + i);
      i++;
      j++;
    } else if (dp[(i + 1) * cols + j] >= dp[i * cols + (j + 1)]) {
      if (curBStart === null) curBStart = p + i;
      i++;
    } else {
      if (curBStart === null) curBStart = p + i;
      curLines.push(tMid[j]);
      j++;
    }
  }
  while (i < m) {
    if (curBStart === null) curBStart = p + i;
    i++;
  }
  while (j < n) {
    if (curBStart === null) curBStart = p + i;
    curLines.push(tMid[j]);
    j++;
  }
  flush(p + m);
  return hunks;
}

export function threeWayMerge(baseText, oursText, theirsText, { oursLabel = '我的草稿', theirsLabel = '公共版本' } = {}) {
  const baseNorm = String(baseText ?? '').replace(/\r\n/g, '\n');
  const oursNorm = String(oursText ?? '').replace(/\r\n/g, '\n');
  const theirsNorm = String(theirsText ?? '').replace(/\r\n/g, '\n');

  if (oursNorm === theirsNorm) {
    return { merged: oursNorm, hasConflicts: false, conflictCount: 0 };
  }
  if (oursNorm === baseNorm) {
    return { merged: theirsNorm, hasConflicts: false, conflictCount: 0 };
  }
  if (theirsNorm === baseNorm) {
    return { merged: oursNorm, hasConflicts: false, conflictCount: 0 };
  }

  const baseLines = splitLinesKeepEmpty(baseNorm);
  const oursLines = splitLinesKeepEmpty(oursNorm);
  const theirsLines = splitLinesKeepEmpty(theirsNorm);

  const hA = lcsDiffHunks(baseLines, oursLines);
  const hB = lcsDiffHunks(baseLines, theirsLines);

  const out = [];
  let bPos = 0;
  let ia = 0;
  let ib = 0;
  let conflictCount = 0;

  const hunksOverlap = (a, b) => {
    if (a.bStart === a.bEnd && b.bStart === b.bEnd) return a.bStart === b.bStart;
    if (a.bStart === a.bEnd) return a.bStart >= b.bStart && a.bStart <= b.bEnd;
    if (b.bStart === b.bEnd) return b.bStart >= a.bStart && b.bStart <= a.bEnd;
    return a.bStart < b.bEnd && b.bStart < a.bEnd;
  };

  while (ia < hA.length || ib < hB.length) {
    const a = hA[ia];
    const b = hB[ib];

    if (a && (!b || (a.bEnd <= b.bStart && !hunksOverlap(a, b)))) {
      while (bPos < a.bStart) out.push(baseLines[bPos++]);
      out.push(...a.lines);
      bPos = a.bEnd;
      ia++;
      continue;
    }
    if (b && (!a || (b.bEnd <= a.bStart && !hunksOverlap(a, b)))) {
      while (bPos < b.bStart) out.push(baseLines[bPos++]);
      out.push(...b.lines);
      bPos = b.bEnd;
      ib++;
      continue;
    }

    // Collect maximal overlapping cluster of hunks from A and B
    let cStart = Math.min(a.bStart, b.bStart);
    let cEnd = Math.max(a.bEnd, b.bEnd);
    const groupA = [a];
    const groupB = [b];
    ia++;
    ib++;

    let extended = true;
    while (extended) {
      extended = false;
      while (ia < hA.length && hA[ia].bStart <= cEnd) {
        groupA.push(hA[ia]);
        if (hA[ia].bEnd > cEnd) cEnd = hA[ia].bEnd;
        ia++;
        extended = true;
      }
      while (ib < hB.length && hB[ib].bStart <= cEnd) {
        groupB.push(hB[ib]);
        if (hB[ib].bEnd > cEnd) cEnd = hB[ib].bEnd;
        ib++;
        extended = true;
      }
    }

    while (bPos < cStart) out.push(baseLines[bPos++]);

    const reconstructCluster = (group) => {
      const seg = [];
      let pos = cStart;
      for (const h of group) {
        while (pos < h.bStart) seg.push(baseLines[pos++]);
        seg.push(...h.lines);
        pos = h.bEnd;
      }
      while (pos < cEnd) seg.push(baseLines[pos++]);
      return seg;
    };

    const segA = reconstructCluster(groupA);
    const segB = reconstructCluster(groupB);

    if (segA.join('\n') === segB.join('\n')) {
      out.push(...segA);
    } else {
      conflictCount++;
      out.push(`<<<<<<< ${oursLabel}`);
      out.push(...segA);
      out.push('=======');
      out.push(...segB);
      out.push(`>>>>>>> ${theirsLabel}`);
    }
    bPos = cEnd;
  }

  while (bPos < baseLines.length) out.push(baseLines[bPos++]);
  return {
    merged: out.join('\n'),
    hasConflicts: conflictCount > 0,
    conflictCount,
  };
}

// ============================================================================
// Per-Room Document, Presence & Async Draft Manager
// ============================================================================

function syncSleepMs(ms) {
  try {
    const sab = new SharedArrayBuffer(4);
    Atomics.wait(new Int32Array(sab), 0, 0, Math.max(1, ms));
  } catch {
    const end = Date.now() + Math.max(1, ms);
    while (Date.now() < end) {
      // fallback busy-wait for environments without SharedArrayBuffer
    }
  }
}

function atomicWriteUtf8(filePath, content) {
  mkdirSync(dirname(filePath), { recursive: true });
  const tmp = `${filePath}.cmtmp.${process.pid}.${Date.now()}.${randomBytes(4).toString('hex')}`;
  try {
    writeFileSync(tmp, content, 'utf-8');
    let lastErr = null;
    for (let attempt = 0; attempt < 8; attempt++) {
      try {
        renameSync(tmp, filePath);
        lastErr = null;
        break;
      } catch (err) {
        const code = err && err.code;
        if (code === 'EPERM' || code === 'EBUSY' || code === 'EACCES') {
          lastErr = err;
          syncSleepMs(15 * (attempt + 1));
          continue;
        }
        throw err;
      }
    }
    if (lastErr) throw lastErr;
  } finally {
    try {
      if (existsSync(tmp)) unlinkSync(tmp);
    } catch {
      // ignore cleanup error
    }
  }
}

/**
 * Update 1-based line-level author attribution map when `op` transforms `prevText -> nextText`.
 * Automatically shifts unchanged attributed lines below insertions/deletions by exact newline deltas
 * so per-author colors never drift off their lines.
 */
export function updateLineAttributionForOp(prevText, prevLinesMap, rawOp, authorMeta) {
  const src = String(prevText ?? '');
  const ops = normalizeOp(rawOp);
  const oldMap = prevLinesMap && typeof prevLinesMap === 'object' ? prevLinesMap : {};

  let oldLine = 1;
  let newLine = 1;
  let oldIdx = 0;
  const oldToNewLine = new Map();
  const touchedNewLines = new Set();

  const countNewlines = (str) => {
    let c = 0;
    for (let i = 0; i < str.length; i++) {
      if (str.charCodeAt(i) === 10) c++;
    }
    return c;
  };

  for (const comp of ops) {
    if (typeof comp === 'number' && comp > 0) {
      const slice = src.slice(oldIdx, oldIdx + comp);
      if (!oldToNewLine.has(oldLine)) {
        oldToNewLine.set(oldLine, newLine);
      }
      for (let i = 0; i < slice.length; i++) {
        if (slice.charCodeAt(i) === 10) {
          oldLine += 1;
          newLine += 1;
          oldToNewLine.set(oldLine, newLine);
        }
      }
      oldIdx += comp;
    } else if (typeof comp === 'number' && comp < 0) {
      const delLen = -comp;
      const delSlice = src.slice(oldIdx, oldIdx + delLen);
      const delNL = countNewlines(delSlice);
      const atCol0 = oldIdx === 0 || src.charCodeAt(oldIdx - 1) === 10;
      const wholeLinesDeleted = atCol0 && delSlice.endsWith('\n') && delNL > 0;
      if (!wholeLinesDeleted) {
        touchedNewLines.add(newLine);
      }
      oldLine += delNL;
      oldIdx += delLen;
    } else if (typeof comp === 'string' && comp.length > 0) {
      const insNL = countNewlines(comp);
      const atCol0 = oldIdx === 0 || src.charCodeAt(oldIdx - 1) === 10;
      if (atCol0 && comp.endsWith('\n') && insNL > 0) {
        // Pure whole-line insertion before oldLine: mark inserted lines only, keep oldLine untouched
        for (let k = 0; k < insNL; k++) {
          touchedNewLines.add(newLine + k);
        }
        newLine += insNL;
      } else {
        touchedNewLines.add(newLine);
        for (let k = 1; k <= insNL; k++) {
          newLine += 1;
          touchedNewLines.add(newLine);
        }
      }
    }
  }

  const nextMap = {};
  for (const [oLn, nLn] of oldToNewLine.entries()) {
    const prevEntry = oldMap[String(oLn)] || oldMap[oLn];
    if (prevEntry && !touchedNewLines.has(nLn)) {
      nextMap[String(nLn)] = prevEntry;
    }
  }
  const stamp = {
    user: String(authorMeta?.user || 'Collaborator'),
    color: String(authorMeta?.color || USER_COLORS[0]),
    ts: Number(authorMeta?.ts || Date.now()),
    rev: Number(authorMeta?.rev || 0),
  };
  for (const nLn of touchedNewLines) {
    nextMap[String(nLn)] = stamp;
  }
  return nextMap;
}

export class RoomCollabEngine {
  constructor({ roomId, paperDir, pdfPath }) {
    this.roomId = roomId;
    this.paperDir = resolve(paperDir);
    this.pdfPath = resolve(pdfPath);
    this.docs = new Map(); // relPath -> { relPath, absPath, rev, content, history, dirty, flushTimer, lastDiskMtimeMs }
    this.clients = new Map(); // clientId -> { clientId, user, userKey, role, color, file, line, col, selStart, selEnd, mode, ws }
    this._colorCursor = 0;
    this._editsPath = this._resolveEditsPath();
    this._editsDirty = false;
    this._editsFlushTimer = null;
    this.edits = this._loadEdits();
  }

  _resolveEditsPath() {
    const stem = basename(this.pdfPath, '.pdf') || 'paper';
    const pvDir = join(this.paperDir, '.paper_viewer');
    mkdirSync(pvDir, { recursive: true });
    return join(pvDir, `${stem}.edits.json`);
  }

  _loadEdits() {
    if (existsSync(this._editsPath)) {
      try {
        const raw = JSON.parse(readFileSync(this._editsPath, 'utf-8'));
        if (raw && typeof raw === 'object') {
          return {
            version: 1,
            updatedAt: raw.updatedAt || '',
            authorColors: raw.authorColors && typeof raw.authorColors === 'object' ? { ...raw.authorColors } : {},
            files: raw.files && typeof raw.files === 'object' ? { ...raw.files } : {},
          };
        }
      } catch {
        // start fresh on corrupt ledger
      }
    }
    return { version: 1, updatedAt: '', authorColors: {}, files: {} };
  }

  getColorForUser(user) {
    const clean = String(user || 'Collaborator').trim().slice(0, 40) || 'Collaborator';
    if (this.edits.authorColors[clean]) {
      return this.edits.authorColors[clean];
    }
    const used = new Set(Object.values(this.edits.authorColors));
    let picked = USER_COLORS.find((c) => !used.has(c));
    if (!picked) {
      let hash = 0;
      for (let i = 0; i < clean.length; i++) hash = ((hash * 31) + clean.charCodeAt(i)) >>> 0;
      picked = USER_COLORS[(this._colorCursor++ + hash) % USER_COLORS.length];
    }
    this.edits.authorColors[clean] = picked;
    this._scheduleEditsFlush();
    return picked;
  }

  _recordAttribution(relPath, prevText, op, { user = 'Collaborator', color = '', rev = 0 } = {}) {
    const cleanUser = String(user || 'Collaborator').trim().slice(0, 40) || 'Collaborator';
    const userColor = color || this.getColorForUser(cleanUser);
    const prevLines = this.edits.files[relPath] || {};
    this.edits.files[relPath] = updateLineAttributionForOp(prevText, prevLines, op, {
      user: cleanUser,
      color: userColor,
      ts: Date.now(),
      rev,
    });
    this.edits.updatedAt = new Date().toISOString();
    this._scheduleEditsFlush();
  }

  _scheduleEditsFlush(delayMs = FLUSH_DEBOUNCE_MS) {
    this._editsDirty = true;
    if (this._editsFlushTimer) clearTimeout(this._editsFlushTimer);
    this._editsFlushTimer = setTimeout(() => {
      this._editsFlushTimer = null;
      try {
        this.flushEdits();
        this._editsRetryCount = 0;
      } catch (err) {
        this._editsRetryCount = (this._editsRetryCount || 0) + 1;
        if (this._editsRetryCount <= 5) {
          this._scheduleEditsFlush(1500);
        } else {
          try { console.error('[collab] flushEdits failed after retries:', err?.message || err); } catch {}
        }
      }
    }, delayMs);
    if (typeof this._editsFlushTimer.unref === 'function') this._editsFlushTimer.unref();
  }

  flushEdits() {
    if (!this._editsDirty) return false;
    if (this._editsFlushTimer) {
      clearTimeout(this._editsFlushTimer);
      this._editsFlushTimer = null;
    }
    atomicWriteUtf8(this._editsPath, JSON.stringify(this.edits, null, 2));
    this._editsDirty = false;
    return true;
  }

  getEditsSummary() {
    const counts = new Map(); // user -> { user, color, lineCount, files: Set }
    for (const [rel, linesObj] of Object.entries(this.edits.files || {})) {
      if (!linesObj || typeof linesObj !== 'object') continue;
      for (const entry of Object.values(linesObj)) {
        if (!entry || !entry.user) continue;
        let rec = counts.get(entry.user);
        if (!rec) {
          rec = {
            user: entry.user,
            color: entry.color || this.getColorForUser(entry.user),
            lineCount: 0,
            files: new Set(),
          };
          counts.set(entry.user, rec);
        }
        rec.lineCount += 1;
        rec.files.add(rel);
      }
    }
    const authors = Array.from(counts.values())
      .map((a) => ({ user: a.user, color: a.color, lineCount: a.lineCount, files: Array.from(a.files).sort() }))
      .sort((a, b) => (b.lineCount - a.lineCount) || a.user.localeCompare(b.user));
    return {
      ok: true,
      source: 'collab',
      updatedAt: this.edits.updatedAt || '',
      authors,
      files: this.edits.files || {},
    };
  }

  clearEdits(relPath = '') {
    if (relPath) {
      const { relPath: normRel } = this.resolveSafeRelPath(relPath);
      delete this.edits.files[normRel];
    } else {
      this.edits.files = {};
    }
    this.edits.updatedAt = new Date().toISOString();
    this._editsDirty = true;
    this.flushEdits();
    return this.getEditsSummary();
  }

  _docKey(normRel) {
    const clean = String(normRel || '').replace(/\\/g, '/');
    return IS_CASE_INSENSITIVE_FS ? clean.toLowerCase() : clean;
  }

  getDoc(relPath) {
    let normRel = String(relPath || '');
    try {
      normRel = this.resolveSafeRelPath(relPath).relPath;
    } catch {}
    return this.docs.get(this._docKey(normRel)) || null;
  }

  hasDoc(relPath) {
    return this.getDoc(relPath) !== null;
  }

  resolveSafeRelPath(relPath) {
    const raw = String(relPath || '').replace(/\\/g, '/').replace(/^\/+/, '').trim();
    if (!raw || raw.includes('\0') || isAbsolute(raw)) {
      throw new Error('Invalid relative path');
    }
    const normRel = normalize(raw).replace(/\\/g, '/');
    if (normRel.startsWith('..') || normRel.split('/').includes('..')) {
      throw new Error('Path traversal outside paper directory is forbidden');
    }
    const lowerSegs = normRel.toLowerCase().split('/');
    if (lowerSegs.some((seg) => FORBIDDEN_COLLAB_DIRS.has(seg))) {
      throw new Error('Editing internal metadata directory is forbidden');
    }
    const baseLow = lowerSegs[lowerSegs.length - 1] || '';
    if (baseLow.endsWith('.locks.json') || baseLow.endsWith('_zh.json')) {
      throw new Error('Editing protected companion or lock file is forbidden');
    }
    const ext = extname(baseLow).toLowerCase();
    if (!EDITABLE_COLLAB_EXTS.has(ext)) {
      throw new Error(`Editing non-manuscript file extension '${ext || '(none)'}' is forbidden`);
    }
    const abs = resolve(this.paperDir, normRel);
    const relCheck = relative(this.paperDir, abs);
    if (!relCheck || relCheck.startsWith('..') || isAbsolute(relCheck)) {
      throw new Error('Resolved path escapes paper directory');
    }
    // Enforce realpath confinement to defeat symlinks pointing outside paperDir
    try {
      const realRoot = realpathSync(this.paperDir);
      let probe = abs;
      while (!existsSync(probe)) {
        const parent = dirname(probe);
        if (parent === probe) break;
        probe = parent;
      }
      if (existsSync(probe)) {
        const realProbe = realpathSync(probe);
        const realRel = relative(realRoot, realProbe);
        if (realRel.startsWith('..') || isAbsolute(realRel)) {
          throw new Error('Resolved symlink escapes paper directory');
        }
      }
    } catch (err) {
      if (err && /symlink escapes/i.test(String(err.message || ''))) throw err;
    }
    return { relPath: relCheck.replace(/\\/g, '/'), absPath: abs };
  }

  openDoc(relPath, { notifyExternal = false, excludeClientId = '' } = {}) {
    const { relPath: normRel, absPath } = this.resolveSafeRelPath(relPath);
    if (!existsSync(absPath)) {
      throw new Error(`File not found: ${normRel}`);
    }
    const st = statSync(absPath);
    if (!st.isFile()) throw new Error(`Not a regular file: ${normRel}`);

    const dKey = this._docKey(normRel);
    let doc = this.docs.get(dKey);
    if (!doc) {
      const { content, eol } = normalizeDiskText(readFileSync(absPath, 'utf-8'));
      doc = {
        relPath: normRel,
        absPath,
        rev: 0,
        content,
        eol,
        lastDiskContent: content,
        history: [],
        dirty: false,
        flushTimer: null,
        flushRetryCount: 0,
        lastDiskMtimeMs: st.mtimeMs,
        lastDiskSize: st.size,
        _justSyncedFromDisk: false,
      };
      this.docs.set(dKey, doc);
    } else {
      doc._justSyncedFromDisk = false;
      const statChanged = (
        st.mtimeMs !== doc.lastDiskMtimeMs
        || st.size !== doc.lastDiskSize
        || Math.abs(Date.now() - doc.lastDiskMtimeMs) < 1000
      );
      if (!doc.dirty && statChanged) {
        // External write on disk (e.g., AI Agent or Git pull)
        const extSync = this.syncDocFromDisk(doc.relPath);
        if (extSync) {
          doc._justSyncedFromDisk = true;
          if (notifyExternal) {
            this.broadcast(
              {
                type: 'doc_sync',
                file: doc.relPath,
                rev: extSync.rev,
                content: extSync.content,
                mtime: doc.lastDiskMtimeMs ? (doc.lastDiskMtimeMs / 1000) : null,
                reason: '检测到磁盘外部修改（AI/编辑器）',
              },
              excludeClientId,
            );
            this.broadcast({
              type: 'edits_updated',
              file: doc.relPath,
              edits: this.getEditsSummary(),
            });
          }
        }
      }
    }
    return doc;
  }

  syncDocFromDisk(relPath, { user = '', color = '', prevContent = null } = {}) {
    const { relPath: normRel, absPath } = this.resolveSafeRelPath(relPath);
    if (!existsSync(absPath)) return null;
    const st = statSync(absPath);
    const { content: diskText, eol } = normalizeDiskText(readFileSync(absPath, 'utf-8'));

    const dKey = this._docKey(normRel);
    let doc = this.docs.get(dKey);
    if (!doc) {
      if (typeof prevContent !== 'string') return null;
      const prevNorm = normalizeDiskText(prevContent).content;
      if (diskText === prevNorm) return null;
      doc = {
        relPath: normRel,
        absPath,
        rev: 0,
        content: prevNorm,
        eol,
        lastDiskContent: prevNorm,
        history: [],
        dirty: false,
        flushTimer: null,
        flushRetryCount: 0,
        lastDiskMtimeMs: st.mtimeMs,
        lastDiskSize: st.size,
        _justSyncedFromDisk: false,
      };
      this.docs.set(dKey, doc);
    }

    doc.lastDiskMtimeMs = st.mtimeMs;
    doc.lastDiskSize = st.size;
    doc.eol = eol;
    if (diskText === doc.content) {
      doc.lastDiskContent = diskText;
      return null;
    }

    const prevText = doc.content;
    const op = computeMinimalOp(prevText, diskText);
    doc.content = diskText;
    doc.lastDiskContent = diskText;
    doc.rev += 1;
    doc.dirty = false;
    const actor = String(user || 'Disk/AI').trim() || 'Disk/AI';
    doc.history.push({ rev: doc.rev, op, clientId: 'system:disk', user: actor, ts: Date.now() });
    if (doc.history.length > MAX_OP_HISTORY) doc.history.shift();
    if (!isNoopOp(op)) {
      this._recordAttribution(doc.relPath, prevText, op, { user: actor, color, rev: doc.rev });
    }
    return { rev: doc.rev, op, content: doc.content };
  }

  applyClientOp(relPath, baseRev, rawOp, { clientId = 'anon', user = 'Collaborator', color = '' } = {}) {
    const doc = this.openDoc(relPath, { notifyExternal: true, excludeClientId: clientId });
    const docMtimeSec = doc.lastDiskMtimeMs ? (doc.lastDiskMtimeMs / 1000) : null;
    if (doc._justSyncedFromDisk) {
      doc._justSyncedFromDisk = false;
      return {
        ok: false,
        resync: true,
        relPath: doc.relPath,
        mtime: docMtimeSec,
        error: '检测到磁盘外部修改（AI/编辑器），已同步最新版本',
        rev: doc.rev,
        content: doc.content,
      };
    }
    let op = normalizeOp(rawOp);

    if (typeof baseRev !== 'number' || !Number.isInteger(baseRev) || baseRev < 0 || baseRev > doc.rev) {
      return {
        ok: false,
        resync: true,
        relPath: doc.relPath,
        mtime: docMtimeSec,
        error: `Invalid baseRev ${baseRev} (server rev=${doc.rev})`,
        rev: doc.rev,
        content: doc.content,
      };
    }

    if (baseRev < doc.rev) {
      const oldestBase = doc.history.length ? doc.history[0].rev - 1 : doc.rev;
      if (baseRev < oldestBase) {
        return {
          ok: false,
          resync: true,
          relPath: doc.relPath,
          mtime: docMtimeSec,
          error: 'Client revision too far behind; full resync required',
          rev: doc.rev,
          content: doc.content,
        };
      }
      // Transform client op forward against every committed op after baseRev
      for (const entry of doc.history) {
        if (entry.rev <= baseRev) continue;
        // Server's committed op has priority (left argument), client's op transforms after it
        const [, clientPrime] = transformOps(entry.op, op);
        op = clientPrime;
      }
    }

    const { baseLen } = opLengths(op);
    if (baseLen !== doc.content.length) {
      return {
        ok: false,
        resync: true,
        error: `Op length mismatch (${baseLen} vs ${doc.content.length})`,
        rev: doc.rev,
        content: doc.content,
      };
    }

    if (isNoopOp(op)) {
      return { ok: true, noop: true, rev: doc.rev, op, relPath: doc.relPath };
    }

    const prevText = doc.content;
    doc.content = applyOp(prevText, op);
    doc.rev += 1;
    doc.dirty = true;
    doc.history.push({ rev: doc.rev, op, clientId, user, ts: Date.now() });
    if (doc.history.length > MAX_OP_HISTORY) doc.history.shift();
    this._recordAttribution(doc.relPath, prevText, op, { user, color, rev: doc.rev });
    this._scheduleFlush(doc);

    return {
      ok: true,
      noop: false,
      rev: doc.rev,
      op,
      relPath: doc.relPath,
      clientId,
      user,
    };
  }

  _scheduleFlush(doc, delayMs = FLUSH_DEBOUNCE_MS) {
    if (doc.flushTimer) clearTimeout(doc.flushTimer);
    doc.flushTimer = setTimeout(() => {
      doc.flushTimer = null;
      try {
        this.flushDoc(doc.relPath);
        doc.flushRetryCount = 0;
      } catch (err) {
        doc.dirty = true;
        doc.flushRetryCount = (doc.flushRetryCount || 0) + 1;
        if (doc.flushRetryCount <= 5) {
          this._scheduleFlush(doc, 1500);
        } else {
          try { console.error('[collab] flushDoc failed after retries:', doc.relPath, err?.message || err); } catch {}
        }
      }
    }, delayMs);
    if (typeof doc.flushTimer.unref === 'function') doc.flushTimer.unref();
  }

  flushDoc(relPath) {
    let normRel = relPath;
    try {
      normRel = this.resolveSafeRelPath(relPath).relPath;
    } catch {
      // fall back to direct key lookup if already normalized
    }
    const doc = this.docs.get(this._docKey(normRel));
    if (!doc || !doc.dirty) return false;
    if (doc.flushTimer) {
      clearTimeout(doc.flushTimer);
      doc.flushTimer = null;
    }

    // Protect against silent overwrite of concurrent external/AI disk edits during flush debounce.
    // Compute merged content into local variables FIRST; only mutate doc state AFTER atomicWriteUtf8 succeeds
    // so transient Windows EPERM/EBUSY retries can NEVER double-merge or double-bump doc.rev.
    let nextContent = doc.content;
    let mergeInfo = null;
    try {
      if (existsSync(doc.absPath)) {
        const curStat = statSync(doc.absPath);
        if (curStat.mtimeMs !== doc.lastDiskMtimeMs || curStat.size !== doc.lastDiskSize) {
          const { content: diskText } = normalizeDiskText(readFileSync(doc.absPath, 'utf-8'));
          const baseText = typeof doc.lastDiskContent === 'string' ? doc.lastDiskContent : '';
          if (diskText !== baseText && diskText !== doc.content) {
            const m = threeWayMerge(baseText, doc.content, diskText, {
              oursLabel: '协同实时编辑',
              theirsLabel: '磁盘外部/AI修改',
            });
            const mergedNorm = m.merged.replace(/\r\n/g, '\n');
            const op = computeMinimalOp(doc.content, mergedNorm);
            nextContent = mergedNorm;
            mergeInfo = { prevText: doc.content, mergedNorm, op, mergeHadConflict: m.hasConflicts };
          }
        }
      }
    } catch {
      // proceed with flush if stat/read failed transiently
    }

    const prevMtimeSec = doc.lastDiskMtimeMs ? (doc.lastDiskMtimeMs / 1000) : null;
    const diskOut = doc.eol === '\r\n' ? nextContent.replace(/\n/g, '\r\n') : nextContent;
    atomicWriteUtf8(doc.absPath, diskOut);

    if (mergeInfo) {
      doc.content = mergeInfo.mergedNorm;
      doc.rev += 1;
      doc.history.push({ rev: doc.rev, op: mergeInfo.op, clientId: 'system:disk-merge', user: 'Disk/AI', ts: Date.now() });
      if (doc.history.length > MAX_OP_HISTORY) doc.history.shift();
      if (!isNoopOp(mergeInfo.op)) {
        this._recordAttribution(doc.relPath, mergeInfo.prevText, mergeInfo.op, { user: 'Disk/AI', rev: doc.rev });
      }
    }
    doc.dirty = false;
    doc.lastDiskContent = doc.content;
    try {
      const fStat = statSync(doc.absPath);
      doc.lastDiskMtimeMs = fStat.mtimeMs;
      doc.lastDiskSize = fStat.size;
    } catch {
      doc.lastDiskMtimeMs = Date.now();
    }
    const mtimeSec = doc.lastDiskMtimeMs / 1000;
    if (mergeInfo) {
      this.broadcast({
        type: 'doc_sync',
        file: doc.relPath,
        rev: doc.rev,
        content: doc.content,
        mtime: mtimeSec,
        reason: mergeInfo.mergeHadConflict
          ? '协同编辑与磁盘外部/AI修改存在重叠冲突，已保留双边标记'
          : '已自动合并磁盘外部/AI修改',
      });
      this.broadcast({
        type: 'edits_updated',
        file: doc.relPath,
        edits: this.getEditsSummary(),
      });
    } else {
      // Keep every connected editor's cached mtime synchronized after debounced OT background flushes
      this.broadcast({
        type: 'flushed',
        file: doc.relPath,
        mtime: mtimeSec,
        rev: doc.rev,
      });
    }
    return { flushed: true, prevMtimeSec, mtime: mtimeSec, rev: doc.rev, mergedExternal: Boolean(mergeInfo) };
  }

  flushAll() {
    const flushedMap = new Map();
    for (const doc of this.docs.values()) {
      try {
        const res = this.flushDoc(doc.relPath);
        if (res && res.flushed) {
          flushedMap.set(doc.relPath, res);
          flushedMap.set(this._docKey(doc.relPath), res);
        }
      } catch {
        // ignore
      }
    }
    try {
      this.flushEdits();
    } catch {
      // ignore
    }
    return flushedMap;
  }

  // ---- Presence ----

  addClient({ clientId, user, role, ws, tabId = '', deviceId = '', hostKey = '' }) {
    const cleanUser = String(user || 'Collaborator').trim().slice(0, 40) || 'Collaborator';
    const cleanTabId = String(tabId || '').trim().slice(0, 64);
    const cleanDeviceId = String(deviceId || '').trim().slice(0, 64);
    const cleanHostKey = String(hostKey || '').trim().slice(0, 64);
    const color = this.getColorForUser(cleanUser);
    const nowMs = Date.now();
    const info = {
      clientId,
      tabId: cleanTabId,
      deviceId: cleanDeviceId,
      hostKey: cleanHostKey,
      user: cleanUser,
      userKey: safeUserSlug(cleanUser),
      role,
      color,
      file: '',
      line: 1,
      col: 1,
      selStart: 0,
      selEnd: 0,
      mode: 'live',
      connectedAt: new Date(nowMs).toISOString(),
      lastSeenAt: nowMs,
      lastActivityAt: nowMs,
      presenceHidden: false,
      ws,
    };
    this.clients.set(clientId, info);
    return info;
  }

  touchClientSeen(clientId, { active = false } = {}) {
    const c = this.clients.get(clientId);
    if (!c) return false;
    const nowMs = Date.now();
    c.lastSeenAt = nowMs;
    if (active) c.lastActivityAt = nowMs;
    if (c.presenceHidden) {
      c.presenceHidden = false;
      return true;
    }
    return false;
  }

  setClientPresenceHidden(clientId, hidden) {
    const c = this.clients.get(clientId);
    if (!c) return false;
    const next = Boolean(hidden);
    if (c.presenceHidden === next) return false;
    c.presenceHidden = next;
    return true;
  }

  evictClientsByTabId(tabId, exceptClientId = '', { hostKey = '', role = '' } = {}) {
    const cleanTabId = String(tabId || '').trim().slice(0, 64);
    if (!cleanTabId) return [];
    const cleanHost = String(hostKey || '').trim().slice(0, 64);
    const cleanRoleLow = String(role || '').trim().toLowerCase();
    const enforceScope = Boolean(cleanHost || cleanRoleLow);
    const evicted = [];
    for (const [cid, c] of Array.from(this.clients.entries())) {
      if (cid === exceptClientId) continue;
      if (c.tabId && c.tabId === cleanTabId) {
        if (enforceScope) {
          const sameHost = Boolean(cleanHost && c.hostKey && c.hostKey === cleanHost);
          const sameRole = !cleanRoleLow || String(c.role || '').trim().toLowerCase() === cleanRoleLow || cleanHost === 'host-local';
          if (!sameHost || !sameRole) continue;
        }
        this.clients.delete(cid);
        evicted.push(cid);
        try {
          if (c.ws && typeof c.ws.close === 'function') {
            c.ws.close(4000, 'replaced by newer connection from same tab');
          }
        } catch {}
      }
    }
    return evicted;
  }

  evictStaleClientsOnReconnect({
    tabId = '',
    deviceId = '',
    hostKey = '',
    user = '',
    role = '',
    staleRelayMs = 8000,
    staleHiddenRelayMs = 28000,
    relayLookup = null,
    exceptClientId = '',
    now = Date.now(),
  } = {}) {
    const evictedIds = this.evictClientsByTabId(tabId, exceptClientId, { hostKey, role });
    const evictedSet = new Set(evictedIds);
    const wsProbeClients = [];
    const cleanDev = String(deviceId || '').trim().slice(0, 64);
    const cleanHost = String(hostKey || '').trim().slice(0, 64);
    const cleanUserLow = String(user || '').trim().toLowerCase();
    const cleanRoleLow = String(role || '').trim().toLowerCase();
    const fgThreshold = Number.isFinite(Number(staleRelayMs)) ? Math.max(0, Number(staleRelayMs)) : 8000;
    const bgThreshold = Number.isFinite(Number(staleHiddenRelayMs))
      ? Math.max(fgThreshold, Number(staleHiddenRelayMs))
      : Math.max(fgThreshold, 28000);

    for (const [cid, c] of Array.from(this.clients.entries())) {
      if (cid === exceptClientId || evictedSet.has(cid)) continue;
      const roleAuthorized = !cleanRoleLow || String(c.role || '').trim().toLowerCase() === cleanRoleLow || cleanHost === 'host-local';
      const hostMatches = (!cleanHost && !c.hostKey) || Boolean(cleanHost && c.hostKey && c.hostKey === cleanHost);
      const sameDevice = Boolean(cleanDev && c.deviceId && c.deviceId === cleanDev && hostMatches && roleAuthorized);
      const sameHostUser = Boolean(
        cleanHost && c.hostKey && c.hostKey === cleanHost
        && (!cleanUserLow || String(c.user || '').trim().toLowerCase() === cleanUserLow)
        && roleAuthorized,
      );
      if (!sameDevice && !sameHostUser) continue;

      const relayEntry = relayLookup && typeof relayLookup.get === 'function' ? relayLookup.get(cid) : null;
      if (relayEntry) {
        const lastSeen = Number(relayEntry.lastSeen || c.lastSeenAt || 0);
        // Only apply fast foreground stale eviction when the client explicitly reported visible foreground polling (`hidden === false`);
        // hidden background tabs (20s keepalive) and legacy clients without `hidden` use the higher bgThreshold to prevent false evictions.
        const effThreshold = relayEntry.hidden === false ? fgThreshold : bgThreshold;
        if (c.presenceHidden || (now - lastSeen) >= effThreshold) {
          this.clients.delete(cid);
          evictedIds.push(cid);
          evictedSet.add(cid);
        }
      } else if (c.ws && typeof c.ws.ping === 'function') {
        wsProbeClients.push(c);
      }
    }
    return { evictedIds, wsProbeClients };
  }

  removeClient(clientId) {
    this.clients.delete(clientId);
  }

  updatePresence(clientId, patch = {}) {
    const c = this.clients.get(clientId);
    if (!c) return null;
    const nowMs = Date.now();
    c.lastSeenAt = nowMs;
    c.lastActivityAt = nowMs;
    c.presenceHidden = false;
    if (typeof patch.user === 'string' && patch.user.trim()) {
      const nextUser = patch.user.trim().slice(0, 40);
      if (nextUser !== c.user) {
        c.user = nextUser;
        c.userKey = safeUserSlug(c.user);
        c.color = this.getColorForUser(c.user);
      }
    }
    if (typeof patch.file === 'string') c.file = patch.file.slice(0, 240);
    if (Number.isFinite(Number(patch.line))) c.line = Math.max(1, Math.floor(Number(patch.line)));
    if (Number.isFinite(Number(patch.col))) c.col = Math.max(1, Math.floor(Number(patch.col)));
    if (Number.isFinite(Number(patch.selStart))) c.selStart = Math.max(0, Math.floor(Number(patch.selStart)));
    if (Number.isFinite(Number(patch.selEnd))) c.selEnd = Math.max(0, Math.floor(Number(patch.selEnd)));
    if (patch.mode === 'live' || patch.mode === 'draft') c.mode = patch.mode;
    return c;
  }

  listPresence() {
    return Array.from(this.clients.values())
      .filter((c) => !c.presenceHidden)
      .map((c) => ({
        clientId: c.clientId,
        deviceId: c.deviceId || '',
        hostKey: c.hostKey || '',
        user: c.user,
        role: c.role,
        color: c.color,
        file: c.file,
        line: c.line,
        col: c.col,
        selStart: c.selStart,
        selEnd: c.selEnd,
        mode: c.mode,
        lastActivityAt: c.lastActivityAt || 0,
      }));
  }

  broadcast(payload, excludeClientId = null) {
    const msg = typeof payload === 'string' ? payload : JSON.stringify(payload);
    for (const c of this.clients.values()) {
      if (excludeClientId && c.clientId === excludeClientId) continue;
      if (c.ws) c.ws.send(msg);
    }
  }

  // ---- TeXPage-Style Async Personal Drafts & 3-Way Merge ----

  _draftRootFor(userKey) {
    return join(this.paperDir, '.paper_viewer', 'collab_drafts', safeUserSlug(userKey));
  }

  _draftPathsFor(userKey, relPath) {
    const { relPath: normRel } = this.resolveSafeRelPath(relPath);
    const root = this._draftRootFor(userKey);
    const filePath = resolve(root, normRel);
    const relCheck = relative(root, filePath);
    if (!relCheck || relCheck.startsWith('..') || isAbsolute(relCheck)) {
      throw new Error('Draft path escapes draft root');
    }
    const metaPath = `${filePath}.draftmeta.json`;
    return { normRel, root, filePath, metaPath };
  }

  saveDraft(userKey, relPath, content, { user = '' } = {}) {
    const doc = this.openDoc(relPath);
    const { normRel, filePath, metaPath } = this._draftPathsFor(userKey, doc.relPath);
    const normContent = String(content ?? '').replace(/\r\n/g, '\n');

    let baseRev = doc.rev;
    let baseContent = doc.content;
    if (existsSync(metaPath)) {
      try {
        const prev = JSON.parse(readFileSync(metaPath, 'utf-8'));
        if (typeof prev.baseContent === 'string') {
          baseRev = Number(prev.baseRev) || 0;
          baseContent = prev.baseContent;
        }
      } catch {
        // re-anchor to current shared doc
      }
    }

    atomicWriteUtf8(filePath, normContent);
    const meta = {
      relPath: normRel,
      user: user || userKey,
      userKey: safeUserSlug(userKey),
      baseRev,
      baseContent,
      updatedAt: new Date().toISOString(),
    };
    atomicWriteUtf8(metaPath, JSON.stringify(meta, null, 2));
    return {
      ok: true,
      relPath: normRel,
      baseRev,
      sharedRev: doc.rev,
      behindBy: Math.max(0, doc.rev - baseRev),
      updatedAt: meta.updatedAt,
    };
  }

  getDraft(userKey, relPath) {
    const doc = this.openDoc(relPath);
    const { normRel, filePath, metaPath } = this._draftPathsFor(userKey, doc.relPath);
    if (!existsSync(filePath) || !existsSync(metaPath)) {
      return {
        ok: true,
        hasDraft: false,
        relPath: normRel,
        sharedRev: doc.rev,
        sharedContent: doc.content,
      };
    }
    const content = readFileSync(filePath, 'utf-8').replace(/\r\n/g, '\n');
    const meta = JSON.parse(readFileSync(metaPath, 'utf-8'));
    return {
      ok: true,
      hasDraft: true,
      relPath: normRel,
      content,
      baseRev: Number(meta.baseRev) || 0,
      sharedRev: doc.rev,
      behindBy: Math.max(0, doc.rev - (Number(meta.baseRev) || 0)),
      updatedAt: meta.updatedAt || '',
    };
  }

  listDrafts(userKey) {
    const root = this._draftRootFor(userKey);
    if (!existsSync(root)) return [];
    const results = [];
    const walk = (dir) => {
      for (const ent of readdirSync(dir, { withFileTypes: true })) {
        const full = join(dir, ent.name);
        if (ent.isDirectory()) {
          walk(full);
        } else if (ent.name.endsWith('.draftmeta.json')) {
          try {
            const meta = JSON.parse(readFileSync(full, 'utf-8'));
            results.push({
              relPath: meta.relPath,
              baseRev: meta.baseRev,
              updatedAt: meta.updatedAt,
            });
          } catch {
            // ignore corrupted meta
          }
        }
      }
    };
    walk(root);
    return results;
  }

  collectDraftOverlay(userKey) {
    const overlay = new Map();
    const root = this._draftRootFor(userKey);
    if (!existsSync(root)) return overlay;
    for (const item of this.listDrafts(userKey)) {
      try {
        const { normRel, filePath } = this._draftPathsFor(userKey, item.relPath);
        if (existsSync(filePath)) {
          overlay.set(normRel, readFileSync(filePath, 'utf-8'));
        }
      } catch {
        // skip invalid draft path
      }
    }
    return overlay;
  }

  previewMergeDraft(userKey, relPath) {
    const doc = this.openDoc(relPath);
    const { normRel, filePath, metaPath } = this._draftPathsFor(userKey, doc.relPath);
    if (!existsSync(filePath) || !existsSync(metaPath)) {
      return { ok: false, error: '当前文件没有未提交的个人草稿' };
    }
    const ours = readFileSync(filePath, 'utf-8').replace(/\r\n/g, '\n');
    const meta = JSON.parse(readFileSync(metaPath, 'utf-8'));
    const base = typeof meta.baseContent === 'string' ? meta.baseContent : doc.content;
    const theirs = doc.content;
    const mergeRes = threeWayMerge(base, ours, theirs, {
      oursLabel: `${meta.user || userKey} 的草稿`,
      theirsLabel: `公共稿 (rev ${doc.rev})`,
    });
    return {
      ok: true,
      relPath: normRel,
      baseRev: Number(meta.baseRev) || 0,
      sharedRev: doc.rev,
      ...mergeRes,
    };
  }

  _saveConflictBaseMeta(metaPath, doc) {
    if (!existsSync(metaPath)) return;
    try {
      const meta = JSON.parse(readFileSync(metaPath, 'utf-8'));
      if (meta && typeof meta === 'object') {
        meta.conflictBaseRev = doc.rev;
        meta.conflictBaseContent = doc.content;
        meta.updatedAt = new Date().toISOString();
        atomicWriteUtf8(metaPath, JSON.stringify(meta, null, 2));
      }
    } catch {
      // non-fatal; commitDraft will fail closed if conflict base is missing
    }
  }

  commitDraft(userKey, relPath, { mergedContent = null, expectedRev = null, force = false, clientId = 'draft-merge', user = '' } = {}) {
    const doc = this.openDoc(relPath, { notifyExternal: true, excludeClientId: clientId });
    const { normRel, filePath, metaPath } = this._draftPathsFor(userKey, doc.relPath);
    let finalText = mergedContent;

    if (typeof finalText !== 'string') {
      const preview = this.previewMergeDraft(userKey, normRel);
      if (!preview.ok) return preview;
      if (preview.hasConflicts) {
        this._saveConflictBaseMeta(metaPath, doc);
        return {
          ok: false,
          hasConflicts: true,
          conflictCount: preview.conflictCount,
          merged: preview.merged,
          sharedRev: doc.rev,
          error: `存在 ${preview.conflictCount} 处重叠行冲突，请先在编辑器中解决冲突标记后再合并提交`,
        };
      }
      finalText = preview.merged.replace(/\r\n/g, '\n');
    } else {
      finalText = finalText.replace(/\r\n/g, '\n');
      if (finalText.includes('<<<<<<< ') && finalText.includes('=======') && finalText.includes('>>>>>>> ')) {
        return {
          ok: false,
          hasConflicts: true,
          error: '提交内容仍包含未解决的冲突标记 (<<<<<<< / ======= / >>>>>>>)，请先清理',
        };
      }

      // Resolve effective expectedRev: if caller omitted expectedRev, anchor to saved
      // conflictBaseRev or draft baseRev so concurrent live OT edits are NEVER silently overwritten.
      let effExpectedRev = (Number.isInteger(expectedRev) && expectedRev >= 0) ? expectedRev : null;
      let savedMeta = null;
      if (existsSync(metaPath)) {
        try {
          const parsedMeta = JSON.parse(readFileSync(metaPath, 'utf-8'));
          if (parsedMeta && typeof parsedMeta === 'object') savedMeta = parsedMeta;
        } catch {}
      }
      if (effExpectedRev === null && !force) {
        if (savedMeta && Number.isInteger(savedMeta.conflictBaseRev) && savedMeta.conflictBaseRev >= 0) {
          effExpectedRev = savedMeta.conflictBaseRev;
        } else if (savedMeta && Number.isInteger(savedMeta.baseRev) && savedMeta.baseRev >= 0) {
          effExpectedRev = savedMeta.baseRev;
        } else if (doc.rev > 0) {
          effExpectedRev = -1;
        }
      }

      if (!force && effExpectedRev !== null && effExpectedRev !== doc.rev) {
        // Shared document advanced while user was manually resolving conflicts — merge strictly
        // against the exact shared snapshot at effExpectedRev (never rev 0 and never fail-open to doc.content).
        let conflictBaseContent = null;
        if (savedMeta) {
          if (savedMeta.conflictBaseRev === effExpectedRev && typeof savedMeta.conflictBaseContent === 'string') {
            conflictBaseContent = savedMeta.conflictBaseContent;
          } else if (savedMeta.baseRev === effExpectedRev && typeof savedMeta.baseContent === 'string') {
            conflictBaseContent = savedMeta.baseContent;
          }
        }
        if (typeof conflictBaseContent !== 'string') {
          if (finalText !== doc.content) {
            const oursLabel = `${user || userKey} 的待提交稿`;
            const theirsLabel = `最新公共稿 (rev ${doc.rev})`;
            const fb = threeWayMerge('', finalText, doc.content, { oursLabel, theirsLabel });
            const fallbackMerged = fb.hasConflicts
              ? fb.merged
              : `<<<<<<< ${oursLabel}\n${finalText}\n=======\n${doc.content}\n>>>>>>> ${theirsLabel}`;
            this._saveConflictBaseMeta(metaPath, doc);
            return {
              ok: false,
              hasConflicts: true,
              staleConflictBase: true,
              conflictCount: fb.conflictCount || 1,
              merged: fallbackMerged,
              sharedRev: doc.rev,
              error: `解决冲突期间公共稿已推进至 rev ${doc.rev}，且缺少基线快照；已标注差异块，请核对并清理冲突标记后再提交`,
            };
          }
        } else {
          const reMerged = threeWayMerge(conflictBaseContent, finalText, doc.content, {
            oursLabel: `${user || userKey} 的已解决稿`,
            theirsLabel: `最新公共稿 (rev ${doc.rev})`,
          });
          if (reMerged.hasConflicts) {
            this._saveConflictBaseMeta(metaPath, doc);
            return {
              ok: false,
              hasConflicts: true,
              staleConflictBase: true,
              conflictCount: reMerged.conflictCount,
              merged: reMerged.merged,
              sharedRev: doc.rev,
              error: `解决冲突期间公共稿已推进至 rev ${doc.rev} 并产生新冲突，请确认最新合并内容后再提交`,
            };
          }
          finalText = reMerged.merged.replace(/\r\n/g, '\n');
        }
      }
    }

    if (finalText.includes('<<<<<<< ') && finalText.includes('=======') && finalText.includes('>>>>>>> ')) {
      return {
        ok: false,
        hasConflicts: true,
        error: '提交内容仍包含未解决的冲突标记 (<<<<<<< / ======= / >>>>>>>)，请先清理',
      };
    }

    const prevText = doc.content;
    const op = computeMinimalOp(prevText, finalText);
    const changed = !isNoopOp(op);
    if (changed) {
      doc.content = finalText;
      doc.rev += 1;
      doc.dirty = true;
      const actor = user || userKey;
      doc.history.push({ rev: doc.rev, op, clientId, user: actor, ts: Date.now() });
      if (doc.history.length > MAX_OP_HISTORY) doc.history.shift();
      this._recordAttribution(doc.relPath, prevText, op, { user: actor, rev: doc.rev });
      this.flushDoc(doc.relPath);
      this.flushEdits();
    }

    // Remove draft files after successful commit
    try { if (existsSync(filePath)) unlinkSync(filePath); } catch {}
    try { if (existsSync(metaPath)) unlinkSync(metaPath); } catch {}

    return {
      ok: true,
      relPath: doc.relPath,
      changed,
      rev: doc.rev,
      op,
      content: doc.content,
    };
  }

  discardDraft(userKey, relPath) {
    const { normRel, filePath, metaPath } = this._draftPathsFor(userKey, relPath);
    try { if (existsSync(filePath)) unlinkSync(filePath); } catch {}
    try { if (existsSync(metaPath)) unlinkSync(metaPath); } catch {}
    return { ok: true, relPath: normRel };
  }

  clearAllDrafts(userKey) {
    const root = this._draftRootFor(userKey);
    if (existsSync(root)) {
      rmSync(root, { recursive: true, force: true });
    }
    return { ok: true };
  }
}

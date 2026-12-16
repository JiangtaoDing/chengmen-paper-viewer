/**
 * Hardened LaTeX Compilation Sandbox for Chengmen Collab Server.
 *
 * Security invariants enforced in BOTH `local` and `docker` modes:
 *   1. Strict engine allowlist: `pdflatex` | `xelatex` | `lualatex`
 *   2. Always passes `-no-shell-escape` and `-interaction=nonstopmode`
 *   3. Sets `openin_any=p` and `openout_any=p` (blocks reading/writing outside working dir)
 *   4. Strict execution timeout (default 60s per pass)
 *   5. In `docker` mode: adds `--rm --network=none --pids-limit=96 --memory=1g --cpus=1
 *      --cap-drop=ALL --security-opt=no-new-privileges` around the compilation workdir.
 *   6. Isolated Personal Draft Preview compilation copies manuscript files into a private
 *      temporary build folder and writes only `preview.pdf`, never touching the shared PDF.
 */

import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { basename, dirname, extname, isAbsolute, join, relative, resolve } from 'node:path';

const ALLOWED_ENGINES = new Set(['pdflatex', 'xelatex', 'lualatex']);
const SKIP_COPY_DIRS = new Set(['.git', '.paper_viewer', 'node_modules', '__pycache__']);
const SKIP_COPY_EXTS = new Set(['.aux', '.log', '.out', '.toc', '.fls', '.fdb_latexmk', '.synctex', '.gz', '.blg']);
const PERSISTENT_CACHE_EXTS = new Set(['.aux', '.bbl', '.blg', '.toc', '.out', '.fls', '.fdb_latexmk', '.log', '.lof', '.lot', '.nav', '.snm', '.synctex', '.cm_bib_sig']);

export function detectAutoEngine(workDir, rootTexName) {
  try {
    const texPath = join(resolve(workDir), basename(String(rootTexName || 'main.tex')));
    if (existsSync(texPath)) {
      const head = readFileSync(texPath, 'utf-8').split(/\r?\n/).slice(0, 120)
        .filter((ln) => !ln.trimStart().startsWith('%'))
        .join('\n');
      if (/\\usepackage(?:\[[^\]]*\])?\{(?:xeCJK|fontspec)\}/.test(head)) {
        return 'xelatex';
      }
    }
  } catch {
    // fallback to pdflatex
  }
  return 'pdflatex';
}

export function normalizeEngine(engine, workDir = '', rootTexName = '') {
  const e = String(engine || 'pdflatex').trim().toLowerCase();
  if (e === 'auto') {
    return workDir && rootTexName ? detectAutoEngine(workDir, rootTexName) : 'pdflatex';
  }
  if (!ALLOWED_ENGINES.has(e)) {
    throw new Error(`Unsupported LaTeX engine '${e}' (allowed: auto, pdflatex, xelatex, lualatex)`);
  }
  return e;
}

export function buildSandboxCommand({
  workDir,
  rootTexName,
  engine = 'pdflatex',
  sandboxMode = 'local',
  dockerImage = 'chengmen-texlive:latest',
  runKind = 'latex', // 'latex' | 'bibtex'
}) {
  const safeEngine = normalizeEngine(engine);
  const absWork = resolve(workDir);
  const safeRoot = basename(String(rootTexName || 'main.tex'));
  const stem = safeRoot.replace(/\.tex$/i, '');

  const innerCmd = runKind === 'bibtex'
    ? ['bibtex', stem]
    : [safeEngine, '-no-shell-escape', '-interaction=nonstopmode', '-synctex=1', safeRoot];

  const hardenedEnv = {
    ...process.env,
    openin_any: 'p',
    openout_any: 'p',
    shell_escape: 'f',
  };

  if (String(sandboxMode).toLowerCase() === 'docker') {
    const dockerArgs = [
      'run',
      '--rm',
      '--network=none',
      '--pids-limit=96',
      '--memory=1g',
      '--cpus=1',
      '--cap-drop=ALL',
      '--security-opt=no-new-privileges',
      '-e', 'openin_any=p',
      '-e', 'openout_any=p',
      '-e', 'shell_escape=f',
      '-v', `${absWork}:/work:rw`,
      '-w', '/work',
      String(dockerImage || 'chengmen-texlive:latest'),
      ...innerCmd,
    ];
    return {
      command: 'docker',
      args: dockerArgs,
      cwd: absWork,
      env: hardenedEnv,
      sandboxMode: 'docker',
    };
  }

  return {
    command: innerCmd[0],
    args: innerCmd.slice(1),
    cwd: absWork,
    env: hardenedEnv,
    sandboxMode: 'local',
  };
}

function runCommandSafe(cmdSpec, timeoutMs = 60000) {
  return new Promise((resolveRun) => {
    const t0 = Date.now();
    execFile(
      cmdSpec.command,
      cmdSpec.args,
      {
        cwd: cmdSpec.cwd,
        env: cmdSpec.env,
        timeout: timeoutMs,
        maxBuffer: 8 * 1024 * 1024,
        encoding: 'utf-8',
        windowsHide: true,
      },
      (err, stdout, stderr) => {
        const elapsedMs = Date.now() - t0;
        const code = err && typeof err.code === 'number' ? err.code : err ? 1 : 0;
        const timedOut = Boolean(err && err.killed);
        resolveRun({
          ok: !err,
          code,
          timedOut,
          elapsedMs,
          stdout: String(stdout || ''),
          stderr: String(stderr || ''),
          errorMessage: err ? String(err.message || err) : '',
        });
      },
    );
  });
}

export function parseLatexLogErrors(logText, fallbackFile = 'main.tex') {
  const lines = String(logText || '').split(/\r?\n/);
  const errors = [];
  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i];
    if (ln.startsWith('! ')) {
      let lineNum = null;
      for (let j = i + 1; j < Math.min(lines.length, i + 8); j++) {
        const m = lines[j].match(/^l\.(\d+)\b/);
        if (m) {
          lineNum = parseInt(m[1], 10);
          break;
        }
      }
      errors.push({
        file: fallbackFile,
        line: lineNum,
        message: ln.slice(2).trim(),
      });
      if (errors.length >= 25) break;
    }
  }
  return errors;
}

async function runMultiPassBuild({
  workDir,
  rootTexName,
  engine = 'pdflatex',
  runBibtex = 'auto',
  sandboxMode = 'local',
  dockerImage = 'chengmen-texlive:latest',
  timeoutMs = 60000,
}) {
  const t0 = Date.now();
  const safeEngine = normalizeEngine(engine, workDir, rootTexName);
  const stem = basename(rootTexName).replace(/\.tex$/i, '');
  const outPdf = join(workDir, `${stem}.pdf`);
  const auxFile = join(workDir, `${stem}.aux`);
  const bblFile = join(workDir, `${stem}.bbl`);
  const bibSigFile = join(workDir, `${stem}.cm_bib_sig`);
  const synctexGz = join(workDir, `${stem}.synctex.gz`);
  const hadWarmAux = existsSync(auxFile);

  const computeBibSig = () => {
    try {
      const auxTxt = existsSync(auxFile) ? readFileSync(auxFile, 'utf-8') : '';
      const bibLines = auxTxt
        .split(/\r?\n/)
        .filter((ln) => /^\\(?:citation|bibdata|bibstyle)\{/.test(ln))
        .join('\n');
      const hasBibData = auxTxt.includes('\\bibdata{');
      if (!hasBibData) return { hasBibData: false, sig: '' };
      const bibMeta = [];
      const scanBibDir = (dir, relPrefix = '') => {
        try {
          for (const ent of readdirSync(dir, { withFileTypes: true })) {
            if (SKIP_COPY_DIRS.has(ent.name)) continue;
            const full = join(dir, ent.name);
            const relName = relPrefix ? `${relPrefix}/${ent.name}` : ent.name;
            if (ent.isDirectory()) {
              scanBibDir(full, relName);
            } else if (ent.isFile() && ent.name.toLowerCase().endsWith('.bib')) {
              const st = statSync(full);
              bibMeta.push(`${relName}:${st.size}:${Math.floor(st.mtimeMs)}`);
            }
          }
        } catch {}
      };
      scanBibDir(workDir);
      bibMeta.sort();
      const sig = createHash('sha256')
        .update(bibLines + '\n---\n' + bibMeta.join('|'), 'utf-8')
        .digest('hex')
        .slice(0, 24);
      return { hasBibData: true, sig };
    } catch {
      return { hasBibData: false, sig: '' };
    }
  };

  const logFile = join(workDir, `${stem}.log`);
  try {
    if (existsSync(logFile)) unlinkSync(logFile);
  } catch {}

  const pass1 = await runCommandSafe(
    buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'latex' }),
    timeoutMs,
  );
  let combinedLog = pass1.stdout + (pass1.stderr ? `\n${pass1.stderr}` : '');
  let lastPass = pass1;
  let anyTimedOut = Boolean(pass1.timedOut);

  const bibMode = runBibtex === 'auto' ? 'auto' : Boolean(runBibtex);
  let needBib = bibMode === true;
  let curBibInfo = { hasBibData: false, sig: '' };
  if (!anyTimedOut && existsSync(auxFile)) {
    curBibInfo = computeBibSig();
    if (!needBib && curBibInfo.hasBibData) {
      if (!existsSync(bblFile)) {
        needBib = true;
      } else if (bibMode === 'auto') {
        let prevSig = '';
        try {
          if (existsSync(bibSigFile)) prevSig = readFileSync(bibSigFile, 'utf-8').trim();
        } catch {}
        if (prevSig !== curBibInfo.sig) {
          needBib = true;
        }
      }
    }
  }

  if (needBib && !anyTimedOut) {
    const bibRes = await runCommandSafe(
      buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'bibtex' }),
      Math.min(timeoutMs, 30000),
    );
    combinedLog += `\n--- bibtex ---\n${bibRes.stdout}\n${bibRes.stderr}`;
    anyTimedOut = anyTimedOut || Boolean(bibRes.timedOut);
    if (bibRes.ok && !bibRes.timedOut && curBibInfo.sig) {
      try { writeFileSync(bibSigFile, curBibInfo.sig, 'utf-8'); } catch {}
    }
    if (!anyTimedOut) {
      const pass2 = await runCommandSafe(
        buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'latex' }),
        timeoutMs,
      );
      combinedLog += `\n--- pass 2 ---\n${pass2.stdout}`;
      lastPass = pass2;
      anyTimedOut = anyTimedOut || Boolean(pass2.timedOut);

      if (!anyTimedOut) {
        const pass3 = await runCommandSafe(
          buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'latex' }),
          timeoutMs,
        );
        combinedLog += `\n--- pass 3 ---\n${pass3.stdout}`;
        lastPass = pass3;
        anyTimedOut = anyTimedOut || Boolean(pass3.timedOut);
      }
    }
  } else if (!anyTimedOut && lastPass.ok && existsSync(logFile)) {
    try {
      const p1Log = readFileSync(logFile, 'utf-8');
      if (/Rerun to get|Label\(s\) may have changed/i.test(p1Log)) {
        const pass2 = await runCommandSafe(
          buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'latex' }),
          timeoutMs,
        );
        combinedLog += `\n--- pass 2 ---\n${pass2.stdout}`;
        lastPass = pass2;
        anyTimedOut = anyTimedOut || Boolean(pass2.timedOut);
      }
    } catch {}
  }

  const logExists = existsSync(logFile);
  const fullLog = logExists ? readFileSync(logFile, 'utf-8') : combinedLog;
  const errors = parseLatexLogErrors(fullLog, basename(rootTexName));
  const pdfExists = existsSync(outPdf);
  const hasOutputWritten = logExists && /Output written on/i.test(fullLog);
  const ok = pdfExists && !anyTimedOut && (lastPass.ok || (hasOutputWritten && errors.length === 0));
  const elapsedMs = Date.now() - t0;

  return {
    ok,
    engine: safeEngine,
    sandbox_mode: sandboxMode,
    cache_hit: hadWarmAux,
    synctex_available: existsSync(synctexGz),
    elapsed_ms: elapsedMs,
    elapsed_sec: Math.round(elapsedMs / 100) / 10,
    pdf_path: pdfExists ? outPdf : '',
    pdf_mtime: pdfExists ? statSync(outPdf).mtimeMs / 1000 : null,
    errors,
    error: ok ? '' : (anyTimedOut ? '编译超时（已强制中止）' : (errors[0]?.message || lastPass.errorMessage || 'LaTeX 编译失败')),
    log_tail: fullLog.split(/\r?\n/).slice(-60).join('\n'),
  };
}

export async function compileSharedInSandbox({
  paperDir,
  rootTexName,
  engine = 'pdflatex',
  runBibtex = false,
  sandboxMode = 'local',
  dockerImage = 'chengmen-texlive:latest',
  timeoutMs = 60000,
}) {
  return runMultiPassBuild({
    workDir: resolve(paperDir),
    rootTexName,
    engine,
    runBibtex,
    sandboxMode,
    dockerImage,
    timeoutMs,
  });
}

function copyManuscriptTree(srcDir, dstDir) {
  mkdirSync(dstDir, { recursive: true });
  for (const ent of readdirSync(srcDir, { withFileTypes: true })) {
    if (SKIP_COPY_DIRS.has(ent.name)) continue;
    const srcPath = join(srcDir, ent.name);
    const dstPath = join(dstDir, ent.name);
    if (ent.isDirectory()) {
      copyManuscriptTree(srcPath, dstPath);
    } else if (ent.isFile()) {
      const ext = extname(ent.name).toLowerCase();
      if (SKIP_COPY_EXTS.has(ext) || ent.name.endsWith('_diff.pdf')) continue;
      copyFileSync(srcPath, dstPath);
    }
  }
}

export function safeUserSlug(userKey) {
  const raw = String(userKey || 'anon').trim();
  if (!raw) return 'anon';
  const ascii = raw
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '_')
    .replace(/^[._]+|[._]+$/g, '')
    .slice(0, 36);
  const hasNonAscii = /[^\x20-\x7e]/.test(raw);
  const unsafeDots = !ascii || ascii === '.' || ascii === '..' || ascii.includes('..');
  if (unsafeDots || hasNonAscii) {
    const hash = createHash('sha256').update(raw, 'utf-8').digest('hex').slice(0, 10);
    const cleanPrefix = ascii.replace(/\.+/g, '_').replace(/^_+|_+$/g, '').slice(0, 24);
    return cleanPrefix ? `${cleanPrefix}_${hash}` : `u_${hash}`;
  }
  return ascii;
}

export function userBuildDirFor(paperDir, userKey) {
  return join(resolve(paperDir), '.paper_viewer', 'collab_builds', safeUserSlug(userKey));
}

function isPersistentCacheFile(name, rootStem) {
  const low = name.toLowerCase();
  if (low === `${rootStem.toLowerCase()}.pdf` || low === `${rootStem.toLowerCase()}.synctex.gz`) {
    return true;
  }
  const ext = extname(low);
  return PERSISTENT_CACHE_EXTS.has(ext);
}

/**
 * Overleaf-CLSI-style incremental sync from shared paperDir -> persistent per-user buildDir.
 * Copies only new or modified source/asset files while preserving `.aux` / `.bbl` / `.toc` caches!
 */
export function syncWorkspaceIncremental(srcDir, dstDir, rootStem, overlayMap = new Map()) {
  const absSrc = resolve(srcDir);
  const absDst = resolve(dstDir);
  mkdirSync(absDst, { recursive: true });
  let copiedCount = 0;

  const walkSync = (curSrc, curDst, isRootLevel) => {
    mkdirSync(curDst, { recursive: true });
    const srcEntries = readdirSync(curSrc, { withFileTypes: true });
    const srcNames = new Set();

    for (const ent of srcEntries) {
      if (SKIP_COPY_DIRS.has(ent.name)) continue;
      const sp = join(curSrc, ent.name);
      const dp = join(curDst, ent.name);
      if (ent.isDirectory()) {
        srcNames.add(ent.name);
        walkSync(sp, dp, false);
      } else if (ent.isFile()) {
        const low = ent.name.toLowerCase();
        const ext = extname(low);
        if (SKIP_COPY_EXTS.has(ext) || low.endsWith('_diff.pdf')) continue;
        if (isRootLevel && low === `${rootStem.toLowerCase()}.pdf`) continue;
        // For prebuilt root .bbl, copy only if destination has no .bbl yet (warm citations on 1st pass)
        if (isRootLevel && low === `${rootStem.toLowerCase()}.bbl` && existsSync(dp)) {
          srcNames.add(ent.name);
          continue;
        }
        srcNames.add(ent.name);
        let needCopy = true;
        if (existsSync(dp)) {
          try {
            const sst = statSync(sp);
            const dst = statSync(dp);
            if (sst.size === dst.size && sst.mtimeMs <= dst.mtimeMs + 1) {
              // Compare bytes for editable source files so equal-length discarded draft overlays never linger
              const isTextSource = sst.size <= 2 * 1024 * 1024 && ['.tex', '.bib', '.cls', '.sty', '.bst', '.md', '.txt'].includes(ext);
              if (isTextSource) {
                needCopy = Buffer.compare(readFileSync(sp), readFileSync(dp)) !== 0;
              } else {
                needCopy = false;
              }
            }
          } catch {
            needCopy = true;
          }
        }
        if (needCopy) {
          copyFileSync(sp, dp);
          copiedCount += 1;
        }
      }
    }

    // Remove deleted source files from buildDir while preserving persistent LaTeX cache files
    for (const dent of readdirSync(curDst, { withFileTypes: true })) {
      if (srcNames.has(dent.name)) continue;
      const dp = join(curDst, dent.name);
      if (dent.isDirectory()) {
        try {
          rmSync(dp, { recursive: true, force: true });
        } catch {}
      } else if (dent.isFile()) {
        if (isRootLevel && isPersistentCacheFile(dent.name, rootStem)) continue;
        try {
          unlinkSync(dp);
        } catch {}
      }
    }
  };

  walkSync(absSrc, absDst, true);

  // Apply per-user draft overlays without rewriting identical content (preserving mtime)
  if (overlayMap && typeof overlayMap.entries === 'function') {
    for (const [relPath, content] of overlayMap.entries()) {
      const dst = resolve(absDst, relPath);
      const rel = relative(absDst, dst);
      if (!rel || rel.startsWith('..') || isAbsolute(rel)) continue;
      mkdirSync(dirname(dst), { recursive: true });
      const nextText = String(content ?? '');
      let same = false;
      if (existsSync(dst)) {
        try {
          same = readFileSync(dst, 'utf-8') === nextText;
        } catch {
          same = false;
        }
      }
      if (!same) {
        writeFileSync(dst, nextText, 'utf-8');
        copiedCount += 1;
      }
    }
  }
  return { copiedCount };
}

export function clearUserCompileCache({ paperDir, userKey }) {
  const buildDir = userBuildDirFor(paperDir, userKey);
  if (!existsSync(buildDir)) return { ok: true, cleared: 0 };
  let cleared = 0;
  for (const ent of readdirSync(buildDir, { withFileTypes: true })) {
    if (!ent.isFile()) continue;
    const low = ent.name.toLowerCase();
    const ext = extname(low);
    if (PERSISTENT_CACHE_EXTS.has(ext) || low.endsWith('.synctex.gz')) {
      try {
        unlinkSync(join(buildDir, ent.name));
        cleared += 1;
      } catch {}
    }
  }
  return { ok: true, cleared };
}

/**
 * Overleaf-style Compile Scheduler:
 *   - Per-user single-flight (prevents one user from spawning colliding builds in the same cache dir)
 *   - Global room/server concurrency cap (e.g. max 2 parallel pdflatex processes so host CPU never melts)
 */
export class CompileScheduler {
  constructor({ maxConcurrent = 2 } = {}) {
    this.maxConcurrent = Math.max(1, Math.min(6, Number(maxConcurrent) || 2));
    this.running = 0;
    this.activeUsers = new Set();
    this.waitQueue = [];
  }

  getStatus() {
    return {
      running: this.running,
      maxConcurrent: this.maxConcurrent,
      queued: this.waitQueue.length,
      activeUsers: Array.from(this.activeUsers),
    };
  }

  async schedule(roomId, userKey, taskFn) {
    const slotKey = `${roomId}:${safeUserSlug(userKey)}`;
    if (this.activeUsers.has(slotKey)) {
      return {
        ok: false,
        busy: true,
        error: '你的上一次独立编译正在进行中，请等待当前编译完成…',
        scheduler: this.getStatus(),
      };
    }
    this.activeUsers.add(slotKey);
    const queuedAt = Date.now();
    while (this.running >= this.maxConcurrent) {
      await new Promise((resolveWait) => this.waitQueue.push(resolveWait));
    }
    const queuedMs = Date.now() - queuedAt;
    this.running += 1;
    try {
      const res = await taskFn();
      return {
        ...(res || {}),
        queued_ms: queuedMs,
      };
    } finally {
      this.running = Math.max(0, this.running - 1);
      this.activeUsers.delete(slotKey);
      const next = this.waitQueue.shift();
      if (next) next();
    }
  }
}

/**
 * Overleaf-style per-user isolated incremental compilation into `.paper_viewer/collab_builds/<user>/`.
 * Never mutates the shared paper PDF unless explicitly published via `publishUserBuildToShared`.
 */
export async function compileUserIsolatedInSandbox({
  paperDir,
  rootTexName,
  userKey,
  overlayMap = new Map(),
  engine = 'auto',
  runBibtex = false,
  cleanCache = false,
  sandboxMode = 'local',
  dockerImage = 'chengmen-texlive:latest',
  timeoutMs = 60000,
}) {
  const absPaper = resolve(paperDir);
  const slug = safeUserSlug(userKey);
  const buildDir = userBuildDirFor(absPaper, userKey);
  const stem = basename(String(rootTexName || 'main.tex')).replace(/\.tex$/i, '');

  if (cleanCache) {
    clearUserCompileCache({ paperDir: absPaper, userKey });
  }
  const syncInfo = syncWorkspaceIncremental(absPaper, buildDir, stem, overlayMap);
  const res = await runMultiPassBuild({
    workDir: buildDir,
    rootTexName,
    engine,
    runBibtex,
    sandboxMode,
    dockerImage,
    timeoutMs,
  });

  return {
    ...res,
    isolated: true,
    user: String(userKey || 'Collaborator'),
    user_slug: slug,
    build_dir: buildDir,
    synced_files: syncInfo.copiedCount,
  };
}

function renameSyncWithRetry(srcPath, dstPath) {
  let lastErr = null;
  for (let attempt = 0; attempt < 8; attempt++) {
    try {
      renameSync(srcPath, dstPath);
      return;
    } catch (err) {
      const code = err && err.code;
      if (code === 'EPERM' || code === 'EBUSY' || code === 'EACCES') {
        lastErr = err;
        try {
          Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 15 * (attempt + 1));
        } catch {
          const end = Date.now() + 15 * (attempt + 1);
          while (Date.now() < end) {}
        }
        continue;
      }
      throw err;
    }
  }
  if (lastErr) throw lastErr;
}

/**
 * Atomically promote a collaborator's verified isolated PDF to the shared manuscript PDF.
 */
export function publishUserBuildToShared({ paperDir, rootTexName, userKey }) {
  const absPaper = resolve(paperDir);
  const buildDir = userBuildDirFor(absPaper, userKey);
  const stem = basename(String(rootTexName || 'main.tex')).replace(/\.tex$/i, '');
  const srcPdf = join(buildDir, `${stem}.pdf`);
  if (!existsSync(srcPdf)) {
    return { ok: false, error: '尚未生成个人独立编译 PDF，请先编译成功后再发布到公共稿。' };
  }
  const dstPdf = join(absPaper, `${stem}.pdf`);
  const tmpPdf = `${dstPdf}.pub.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2, 8)}`;
  try {
    copyFileSync(srcPdf, tmpPdf);
    renameSyncWithRetry(tmpPdf, dstPdf);
  } catch (err) {
    try { rmSync(tmpPdf, { force: true }); } catch {}
    return { ok: false, error: `发布公共 PDF 失败: ${err?.message || err}` };
  }
  // Also promote matching SyncTeX file atomically so forward/inverse jump coordinates stay aligned
  let synctexPublished = false;
  for (const ext of ['.synctex.gz', '.synctex']) {
    const srcSync = join(buildDir, `${stem}${ext}`);
    if (existsSync(srcSync)) {
      const dstSync = join(absPaper, `${stem}${ext}`);
      const otherExt = ext === '.synctex.gz' ? '.synctex' : '.synctex.gz';
      const tmpSync = `${dstSync}.pub.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2, 8)}`;
      try {
        copyFileSync(srcSync, tmpSync);
        renameSyncWithRetry(tmpSync, dstSync);
        synctexPublished = true;
        // Remove stale alternate SyncTeX sibling so SyncTeX reader never picks outdated coordinates
        const staleOther = join(absPaper, `${stem}${otherExt}`);
        if (existsSync(staleOther)) {
          try { rmSync(staleOther, { force: true }); } catch {}
        }
      } catch {
        try { rmSync(tmpSync, { force: true }); } catch {}
      }
      break;
    }
  }
  return {
    ok: true,
    pdf_path: dstPdf,
    pdf_mtime: statSync(dstPdf).mtimeMs / 1000,
    synctex_published: synctexPublished,
    published_by: String(userKey || 'Collaborator'),
  };
}

/**
 * Compile a user's isolated Async Personal Draft into `.paper_viewer/collab_drafts/<user>/preview.pdf`
 * using persistent incremental build caching without ever touching or mutating the shared paper PDF.
 */
export async function compileDraftPreviewInSandbox({
  paperDir,
  rootTexName,
  userKey,
  overlayMap = new Map(),
  engine = 'pdflatex',
  runBibtex = false,
  sandboxMode = 'local',
  dockerImage = 'chengmen-texlive:latest',
  timeoutMs = 60000,
}) {
  const absPaper = resolve(paperDir);
  const slug = safeUserSlug(userKey);
  const userDraftRoot = join(absPaper, '.paper_viewer', 'collab_drafts', slug);
  const buildDir = join(userDraftRoot, 'build');
  const previewPdfPath = join(userDraftRoot, 'preview.pdf');
  const stem = basename(String(rootTexName || 'main.tex')).replace(/\.tex$/i, '');

  syncWorkspaceIncremental(absPaper, buildDir, stem, overlayMap);
  const res = await runMultiPassBuild({
    workDir: buildDir,
    rootTexName,
    engine,
    runBibtex,
    sandboxMode,
    dockerImage,
    timeoutMs,
  });

  if (res.ok && res.pdf_path && existsSync(res.pdf_path)) {
    mkdirSync(userDraftRoot, { recursive: true });
    const tmpPreview = `${previewPdfPath}.tmp.${process.pid}.${Date.now()}`;
    try {
      copyFileSync(res.pdf_path, tmpPreview);
      renameSyncWithRetry(tmpPreview, previewPdfPath);
    } catch (err) {
      try { rmSync(tmpPreview, { force: true }); } catch {}
      throw err;
    }
    return {
      ...res,
      previewPdfPath,
      preview_mtime: statSync(previewPdfPath).mtimeMs / 1000,
    };
  }

  return {
    ...res,
    previewPdfPath: '',
  };
}

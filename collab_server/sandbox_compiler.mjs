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
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { basename, dirname, extname, isAbsolute, join, relative, resolve } from 'node:path';

const ALLOWED_ENGINES = new Set(['pdflatex', 'xelatex', 'lualatex']);
const SKIP_COPY_DIRS = new Set(['.git', '.paper_viewer', 'node_modules', '__pycache__']);
const SKIP_COPY_EXTS = new Set(['.aux', '.log', '.out', '.toc', '.fls', '.fdb_latexmk', '.synctex', '.gz', '.blg']);

export function normalizeEngine(engine) {
  const e = String(engine || 'pdflatex').trim().toLowerCase();
  if (!ALLOWED_ENGINES.has(e)) {
    throw new Error(`Unsupported LaTeX engine '${e}' (allowed: pdflatex, xelatex, lualatex)`);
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
  runBibtex = false,
  sandboxMode = 'local',
  dockerImage = 'chengmen-texlive:latest',
  timeoutMs = 60000,
}) {
  const t0 = Date.now();
  const safeEngine = normalizeEngine(engine);
  const stem = basename(rootTexName).replace(/\.tex$/i, '');
  const outPdf = join(workDir, `${stem}.pdf`);

  const pass1 = await runCommandSafe(
    buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'latex' }),
    timeoutMs,
  );
  let combinedLog = pass1.stdout + (pass1.stderr ? `\n${pass1.stderr}` : '');

  if (runBibtex && !pass1.timedOut) {
    const bibRes = await runCommandSafe(
      buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'bibtex' }),
      Math.min(timeoutMs, 30000),
    );
    combinedLog += `\n--- bibtex ---\n${bibRes.stdout}\n${bibRes.stderr}`;
    const pass2 = await runCommandSafe(
      buildSandboxCommand({ workDir, rootTexName, engine: safeEngine, sandboxMode, dockerImage, runKind: 'latex' }),
      timeoutMs,
    );
    combinedLog += `\n--- pass 2 ---\n${pass2.stdout}`;
  }

  const logFile = join(workDir, `${stem}.log`);
  const fullLog = existsSync(logFile) ? readFileSync(logFile, 'utf-8') : combinedLog;
  const errors = parseLatexLogErrors(fullLog, basename(rootTexName));
  const pdfExists = existsSync(outPdf);
  const ok = pdfExists && !pass1.timedOut && (pass1.ok || errors.length === 0);

  return {
    ok,
    engine: safeEngine,
    sandbox_mode: sandboxMode,
    elapsed_ms: Date.now() - t0,
    pdf_path: pdfExists ? outPdf : '',
    pdf_mtime: pdfExists ? statSync(outPdf).mtimeMs / 1000 : null,
    errors,
    error: ok ? '' : (pass1.timedOut ? '编译超时（已强制中止）' : (errors[0]?.message || pass1.errorMessage || 'LaTeX 编译失败')),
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

function safeUserSlug(userKey) {
  const cleaned = String(userKey || 'anon')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 48);
  return cleaned || 'anon';
}

/**
 * Compile a user's isolated Async Personal Draft into `.paper_viewer/collab_drafts/<user>/preview.pdf`
 * without ever touching or mutating the shared paper PDF.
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
  const buildDir = join(userDraftRoot, `_build_${Date.now()}`);
  const previewPdfPath = join(userDraftRoot, 'preview.pdf');

  try {
    copyManuscriptTree(absPaper, buildDir);
    // Apply personal draft overlays strictly inside buildDir
    for (const [relPath, content] of overlayMap.entries()) {
      const dst = resolve(buildDir, relPath);
      const rel = relative(buildDir, dst);
      if (!rel || rel.startsWith('..') || isAbsolute(rel)) continue;
      mkdirSync(dirname(dst), { recursive: true });
      writeFileSync(dst, String(content ?? ''), 'utf-8');
    }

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
      const tmpPreview = `${previewPdfPath}.tmp.${process.pid}`;
      copyFileSync(res.pdf_path, tmpPreview);
      renameSync(tmpPreview, previewPdfPath);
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
  } finally {
    try {
      rmSync(buildDir, { recursive: true, force: true });
    } catch {
      // ignore cleanup error
    }
  }
}

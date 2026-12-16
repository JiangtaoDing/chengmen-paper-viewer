/**
 * Comprehensive Phase 3 Automated Test & Concurrent Co-Editing Stress Suite.
 * Zero external dependencies — runs with built-in `node --test collab_server/test_collab_server.mjs`.
 */

import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { createServer, request as httpRequest } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const PLUGIN_VERSION = JSON.parse(
  readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '..', 'plugin.json'), 'utf-8').replace(/^\uFEFF/, ''),
).version;

import {
  applyOp,
  computeMinimalOp,
  RoomCollabEngine,
  threeWayMerge,
  transformIndex,
  transformOps,
  updateLineAttributionForOp,
} from './collab_engine.mjs';
import { authorizeAndScopeToolCall, RoomRegistry } from './rooms.mjs';
import { buildSandboxCommand, compileSharedInSandbox, CompileScheduler, publishUserBuildToShared, safeUserSlug, syncWorkspaceIncremental, userBuildDirFor } from './sandbox_compiler.mjs';
import { computeServerCodeHash, startCollabServer, syncPostSaveToEngine } from './server.mjs';
import { attachWebSocketServer, connectWebSocket } from './ws_lite.mjs';

function waitForWsMessage(ws, predicate, timeoutMs = 8000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      ws.removeListener('message', onMsg);
      reject(new Error(`Timed out waiting for WS message (${timeoutMs}ms)`));
    }, timeoutMs);
    const onMsg = (raw) => {
      let parsed = raw;
      if (typeof raw === 'string') {
        try { parsed = JSON.parse(raw); } catch {}
      }
      if (predicate(parsed)) {
        clearTimeout(timer);
        ws.removeListener('message', onMsg);
        resolve(parsed);
      }
    };
    ws.on('message', onMsg);
  });
}

function makeMinimalTexAndPdf(dir) {
  const texPath = join(dir, 'paper.tex');
  const secPath = join(dir, 'intro.tex');
  const tex = [
    '\\documentclass{article}',
    '\\begin{document}',
    '\\title{Collab Test Paper}',
    '\\maketitle',
    '\\section{Introduction}',
    'Hello collaborative world.',
    '\\input{intro}',
    '\\end{document}',
    '',
  ].join('\n');
  const intro = [
    'Line 1: Shared baseline paragraph.',
    'Line 2: Second stable sentence.',
    'Line 3: Third stable sentence.',
    'Line 4: Fourth stable sentence.',
    'Line 5: Ending sentence.',
    '',
  ].join('\n');
  writeFileSync(texPath, tex, 'utf-8');
  writeFileSync(secPath, intro, 'utf-8');

  // Compile a real PDF via pdflatex if available, else generate a valid 1-page PDF via PyMuPDF
  const pdfPath = join(dir, 'paper.pdf');
  let hasPdflatex = false;
  try {
    execFileSync('pdflatex', ['-no-shell-escape', '-interaction=nonstopmode', 'paper.tex'], {
      cwd: dir,
      timeout: 30000,
      stdio: 'ignore',
      windowsHide: true,
    });
    hasPdflatex = existsSync(pdfPath);
  } catch {
    hasPdflatex = false;
  }
  if (!hasPdflatex) {
    execFileSync('python', [
      '-c',
      'import fitz, sys; d=fitz.open(); p=d.new_page(); p.insert_text((72,72),"Collab Test Paper"); d.save(sys.argv[1]); d.close()',
      pdfPath,
    ], { stdio: 'ignore', windowsHide: true });
  }
  return { texPath, secPath, pdfPath, hasPdflatex };
}

// ============================================================================
// 1. RFC 6455 ws_lite.mjs unit tests
// ============================================================================

test('ws_lite: handshake, masked echo, >64KB large payload, and ping/pong', async () => {
  const httpServer = createServer();
  const wss = attachWebSocketServer(httpServer, {
    heartbeatMs: 0,
    onUpgrade: (req) => {
      if (req.url === '/reject') return { ok: false, status: 403, error: 'nope' };
      return { ok: true, context: { tag: 'ok' } };
    },
    onConnection: (ws) => {
      ws.on('message', (msg) => {
        ws.send(`echo:${msg}`);
      });
    },
  });

  await new Promise((r) => httpServer.listen(0, '127.0.0.1', r));
  const { port } = httpServer.address();

  try {
    // Rejected upgrade returns HTTP 403
    await assert.rejects(
      () => connectWebSocket(`ws://127.0.0.1:${port}/reject`),
      /HTTP 403/,
    );

    const client = await connectWebSocket(`ws://127.0.0.1:${port}/ws`);
    const p1 = waitForWsMessage(client, (m) => m === 'echo:hello-utf8-你好');
    client.send('hello-utf8-你好');
    assert.equal(await p1, 'echo:hello-utf8-你好');

    // >64KB frame (exercises 127 / 64-bit length framing)
    const big = 'X'.repeat(80_000);
    const p2 = waitForWsMessage(client, (m) => typeof m === 'string' && m.length === big.length + 5);
    client.send(big);
    assert.equal(await p2, `echo:${big}`);

    // Ping / pong control frames
    const pongP = new Promise((r) => client.once('pong', r));
    client.ping('check');
    const pongBuf = await pongP;
    assert.equal(pongBuf.toString('utf-8'), 'check');

    client.close(1000, 'done');
  } finally {
    wss.closeAll();
    await new Promise((r) => httpServer.close(r));
  }
});

// ============================================================================
// 2. OT TP1 Convergence Stress Test (200 randomized concurrent pairs)
// ============================================================================

test('collab_engine: OT TP1 convergence holds across 200 randomized concurrent edit pairs', () => {
  let seed = 421337;
  const rand = () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed / 0x100000000;
  };
  const randInt = (n) => Math.floor(rand() * n);
  const alphabet = ['a', 'b', 'c', '\\alpha', ' ', '\n', 'X', '中文'];

  for (let trial = 0; trial < 200; trial++) {
    const baseLen = 5 + randInt(40);
    let doc = '';
    for (let i = 0; i < baseLen; i++) doc += alphabet[randInt(alphabet.length)];

    const makeRandomEdit = (s) => {
      const start = randInt(s.length + 1);
      const del = randInt(Math.min(12, s.length - start + 1));
      const insCount = randInt(5);
      let ins = '';
      for (let k = 0; k < insCount; k++) ins += alphabet[randInt(alphabet.length)];
      const next = s.slice(0, start) + ins + s.slice(start + del);
      return { op: computeMinimalOp(s, next), next };
    };

    const eA = makeRandomEdit(doc);
    const eB = makeRandomEdit(doc);
    assert.equal(applyOp(doc, eA.op), eA.next);
    assert.equal(applyOp(doc, eB.op), eB.next);

    const [aPrime, bPrime] = transformOps(eA.op, eB.op);
    const path1 = applyOp(eA.next, bPrime);
    const path2 = applyOp(eB.next, aPrime);
    assert.equal(path1, path2, `TP1 divergence on trial ${trial}`);

    // Cursor transformation stays strictly within bounds [0, targetLen]
    for (const pos of [0, Math.floor(doc.length / 2), doc.length]) {
      const mapped = transformIndex(pos, eA.op);
      assert.ok(mapped >= 0 && mapped <= eA.next.length);
    }
  }
});

// ============================================================================
// 3. Pure-JS 3-Way Merge (Clean Merge & Conflict Markers)
// ============================================================================

test('collab_engine: threeWayMerge merges non-overlapping edits cleanly and marks overlapping conflicts', () => {
  const base = ['L1: title', 'L2: intro', 'L3: method', 'L4: exp', 'L5: conclusion'].join('\n');
  const ours = ['L1: title', 'L2: intro (Alice polish)', 'L3: method', 'L4: exp', 'L5: conclusion'].join('\n');
  const theirs = ['L1: title', 'L2: intro', 'L3: method', 'L4: exp (Bob table)', 'L5: conclusion'].join('\n');

  const clean = threeWayMerge(base, ours, theirs);
  assert.equal(clean.hasConflicts, false);
  assert.equal(clean.conflictCount, 0);
  assert.equal(
    clean.merged,
    ['L1: title', 'L2: intro (Alice polish)', 'L3: method', 'L4: exp (Bob table)', 'L5: conclusion'].join('\n'),
  );

  // Overlapping divergent edits on L3
  const oursConflict = ['L1: title', 'L2: intro', 'L3: method Alice v2', 'L4: exp', 'L5: conclusion'].join('\n');
  const theirsConflict = ['L1: title', 'L2: intro', 'L3: method Bob v2', 'L4: exp', 'L5: conclusion'].join('\n');
  const conflicted = threeWayMerge(base, oursConflict, theirsConflict);
  assert.equal(conflicted.hasConflicts, true);
  assert.equal(conflicted.conflictCount, 1);
  assert.match(conflicted.merged, /<<<<<<< /);
  assert.match(conflicted.merged, /=======/);
  assert.match(conflicted.merged, />>>>>>> /);
});

test('collab_engine: updateLineAttributionForOp tracks per-author lines and shifts line numbers without drift', () => {
  const doc0 = ['Line 1', 'Line 2', 'Line 3', 'Line 4', 'Line 5'].join('\n');
  // 1. Bob edits Line 4
  const doc1 = doc0.replace('Line 4', 'Line 4 (Bob edited)');
  const opBob = computeMinimalOp(doc0, doc1);
  const map1 = updateLineAttributionForOp(doc0, {}, opBob, { user: 'Bob', color: '#f59e0b', ts: 100, rev: 1 });
  assert.equal(map1['4']?.user, 'Bob');
  assert.equal(map1['4']?.color, '#f59e0b');
  assert.equal(map1['2'], undefined);

  // 2. Alice inserts 2 whole new lines BEFORE Line 2 (col 0) -> Alice owns lines 2-3, Bob shifts cleanly from 4 -> 6!
  const doc2 = ['Line 1', 'Alice Added A', 'Alice Added B', 'Line 2', 'Line 3', 'Line 4 (Bob edited)', 'Line 5'].join('\n');
  const opAlice = computeMinimalOp(doc1, doc2);
  const map2 = updateLineAttributionForOp(doc1, map1, opAlice, { user: 'Alice', color: '#6aa1ff', ts: 200, rev: 2 });
  assert.equal(map2['2']?.user, 'Alice');
  assert.equal(map2['3']?.user, 'Alice');
  assert.equal(map2['4'], undefined, 'Unchanged shifted Line 2 must not be stolen by Alice');
  assert.equal(map2['6']?.user, 'Bob', 'Bob edit on old line 4 must shift cleanly to line 6');
  assert.equal(map2['6']?.color, '#f59e0b');

  // 3. Alice deletes her first added line (Line 2) -> Bob shifts back from 6 -> 5!
  const doc3 = ['Line 1', 'Alice Added B', 'Line 2', 'Line 3', 'Line 4 (Bob edited)', 'Line 5'].join('\n');
  const opDel = computeMinimalOp(doc2, doc3);
  const map3 = updateLineAttributionForOp(doc2, map2, opDel, { user: 'Alice', color: '#6aa1ff', ts: 300, rev: 3 });
  assert.equal(map3['5']?.user, 'Bob', 'Bob edit on line 6 must shift cleanly back to line 5 after deletion above');
});

// ============================================================================
// 4. RBAC & Path Confinement + Hardened Sandbox Commands
// ============================================================================

test('rooms & sandbox_compiler: enforces strict RBAC, path confinement, and sandbox flags', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-rbac-'));
  try {
    const paperDir = join(tmp, 'paper');
    mkdirSync(paperDir, { recursive: true });
    const pdfPath = join(paperDir, 'main.pdf');
    writeFileSync(pdfPath, '%PDF-1.4\n', 'utf-8');

    const reg = new RoomRegistry(join(tmp, 'data'));
    const room = reg.createOrGetRoom({ pdfPath, roomId: 'icml2027' });

    assert.equal(reg.authenticate(room, room.tokens.owner), 'owner');
    assert.equal(reg.authenticate(room, room.tokens.editor), 'editor');
    assert.equal(reg.authenticate(room, room.tokens.commenter), 'commenter');
    assert.equal(reg.authenticate(room, room.tokens.viewer), 'viewer');
    assert.equal(reg.authenticate(room, 'wrong_token'), null);

    // Viewer blocked from writing or commenting
    assert.equal(authorizeAndScopeToolCall(room, 'viewer', 'app_save_tex', { content: 'x' }).ok, false);
    assert.equal(authorizeAndScopeToolCall(room, 'viewer', 'app_comments', { action: 'create_thread' }).ok, false);
    assert.equal(authorizeAndScopeToolCall(room, 'viewer', 'app_comments', { action: 'list' }).ok, true);

    // Commenter can add comments & build diff pdf, but NOT save/compile tex
    assert.equal(authorizeAndScopeToolCall(room, 'commenter', 'app_comments', { action: 'create_thread' }).ok, true);
    assert.equal(authorizeAndScopeToolCall(room, 'commenter', 'app_build_diff_pdf', {}).ok, false);
    assert.equal(authorizeAndScopeToolCall(room, 'editor', 'app_build_diff_pdf', {}).ok, true);
    assert.equal(authorizeAndScopeToolCall(room, 'commenter', 'app_compile_tex', {}).ok, false);

    // Editor can save/compile tex, but NOT git push or restore history or toggle locks
    assert.equal(authorizeAndScopeToolCall(room, 'editor', 'app_save_tex', { content: 'ok' }).ok, true);
    assert.equal(authorizeAndScopeToolCall(room, 'editor', 'app_git_sync', { action: 'push' }).ok, false);
    assert.equal(authorizeAndScopeToolCall(room, 'editor', 'app_git_history', { action: 'restore_file' }).ok, false);
    assert.equal(authorizeAndScopeToolCall(room, 'editor', 'app_update_locks', { action: 'unlock' }).ok, false);

    // Owner allowed all; path escape strictly clamped to room.pdfPath
    const scoped = authorizeAndScopeToolCall(room, 'viewer', 'app_get_tex', { pdf_path: '/etc/passwd' });
    assert.equal(scoped.ok, true);
    assert.equal(scoped.scopedArgs.pdf_path, room.pdfPath);

    // Sandbox command hardening
    const localCmd = buildSandboxCommand({ workDir: paperDir, rootTexName: 'main.tex', engine: 'pdflatex', sandboxMode: 'local' });
    assert.equal(localCmd.command, 'pdflatex');
    assert.ok(localCmd.args.includes('-no-shell-escape'));
    assert.equal(localCmd.env.openin_any, 'p');
    assert.equal(localCmd.env.openout_any, 'p');
    assert.equal(localCmd.env.shell_escape, 'f');

    const dockerCmd = buildSandboxCommand({ workDir: paperDir, rootTexName: 'main.tex', engine: 'xelatex', sandboxMode: 'docker' });
    assert.equal(dockerCmd.command, 'docker');
    assert.ok(dockerCmd.args.includes('--network=none'));
    assert.ok(dockerCmd.args.includes('--pids-limit=96'));
    assert.ok(dockerCmd.args.includes('--memory=1g'));
    assert.ok(dockerCmd.args.includes('--cap-drop=ALL'));
    assert.ok(dockerCmd.args.includes('--security-opt=no-new-privileges'));
    assert.ok(dockerCmd.args.includes('-no-shell-escape'));

    assert.throws(() => buildSandboxCommand({ workDir: paperDir, rootTexName: 'main.tex', engine: 'bash' }));
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('sandbox_compiler: safeUserSlug isolates Unicode names and CompileScheduler enforces single-flight & concurrency cap', async () => {
  const s1 = safeUserSlug('张三');
  const s2 = safeUserSlug('李四');
  assert.notEqual(s1, s2, 'Distinct Chinese collaborator names must never collide to the same build dir');
  assert.match(s1, /^[a-z0-9._-]+$/);

  const sched = new CompileScheduler({ maxConcurrent: 2 });
  let activeNow = 0;
  let maxSeen = 0;
  const makeJob = (ms, tag) => async () => {
    activeNow += 1;
    maxSeen = Math.max(maxSeen, activeNow);
    await new Promise((r) => setTimeout(r, ms));
    activeNow -= 1;
    return { ok: true, tag };
  };

  // Same user concurrent burst -> second call gets busy:true immediately
  const pAlice1 = sched.schedule('r1', 'Alice', makeJob(80, 'a1'));
  const pAliceDup = sched.schedule('r1', 'Alice', makeJob(10, 'a2'));
  const pBob = sched.schedule('r1', 'Bob', makeJob(80, 'b1'));
  const pCarol = sched.schedule('r1', 'Carol', makeJob(40, 'c1'));

  const [rA1, rADup, rB, rC] = await Promise.all([pAlice1, pAliceDup, pBob, pCarol]);
  assert.equal(rA1.ok, true);
  assert.equal(rADup.ok, false);
  assert.equal(rADup.busy, true);
  assert.equal(rB.ok, true);
  assert.equal(rC.ok, true);
  assert.equal(maxSeen, 2, 'Global concurrency cap must never exceed maxConcurrent=2');
  assert.ok(rC.queued_ms >= 30, 'Third parallel user should queue cleanly until a slot frees up');
});

// ============================================================================
// 5. Live End-to-End 2-User Concurrent OT + Async Draft + Personal Preview PDF
// ============================================================================

test('server e2e: live 2-user concurrent OT, RBAC, live comment broadcast & async draft 3-way merge', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-e2e-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath, secPath, hasPdflatex } = makeMinimalTexAndPdf(paperDir);

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'demo',
    dataDir,
    heartbeatMs: 0,
    quiet: true,
  });

  let wsAlice = null;
  let wsBob = null;
  let wsViewer = null;

  try {
    const room = srv.initialRooms[0];
    const base = srv.baseUrl;

    // 1. Health check, loopback CORS preflight & Room HTML page
    const health = await fetch(`${base}/healthz`).then((r) => r.json());
    assert.equal(health.ok, true);
    assert.equal(health.version, PLUGIN_VERSION);
    assert.ok(Array.isArray(health.lanIps));

    const corsResp = await fetch(`${base}/r/demo/api/draft`, {
      method: 'OPTIONS',
      headers: { Origin: 'http://127.0.0.1:18788' },
    });
    assert.equal(corsResp.status, 204);
    assert.equal(corsResp.headers.get('access-control-allow-origin'), 'http://127.0.0.1:18788');

    const badRoomResp = await fetch(`${base}/r/demo?token=bad`);
    assert.equal(badRoomResp.status, 403);

    const htmlResp = await fetch(`${base}/r/demo?token=${room.tokens.editor}`);
    assert.equal(htmlResp.status, 200);
    const htmlText = await htmlResp.text();
    assert.ok(htmlText.includes('window.__CHENGMEN_COLLAB__'));
    assert.ok(htmlText.includes('collabMenuBtn'));

    // 2. Connect Alice (editor), Bob (editor), Viewer (viewer) over real WebSockets
    const wsBase = base.replace(/^http:/, 'ws:');
    wsAlice = await connectWebSocket(`${wsBase}/r/demo/ws?token=${room.tokens.editor}&user=Alice`);
    const welcomeAlice = await waitForWsMessage(wsAlice, (m) => m.type === 'welcome');
    assert.equal(welcomeAlice.role, 'editor');

    wsBob = await connectWebSocket(`${wsBase}/r/demo/ws?token=${room.tokens.editor}&user=Bob`);
    await waitForWsMessage(wsBob, (m) => m.type === 'welcome');

    wsViewer = await connectWebSocket(`${wsBase}/r/demo/ws?token=${room.tokens.viewer}&user=Reviewer`);
    const welcomeViewer = await waitForWsMessage(wsViewer, (m) => m.type === 'welcome');
    assert.equal(welcomeViewer.role, 'viewer');

    // Join `intro.tex` on all three clients
    const initA = waitForWsMessage(wsAlice, (m) => m.type === 'doc_init' && m.file === 'intro.tex');
    const initB = waitForWsMessage(wsBob, (m) => m.type === 'doc_init' && m.file === 'intro.tex');
    const initV = waitForWsMessage(wsViewer, (m) => m.type === 'doc_init' && m.file === 'intro.tex');
    wsAlice.send({ type: 'join_file', file: 'intro.tex' });
    wsBob.send({ type: 'join_file', file: 'intro.tex' });
    wsViewer.send({ type: 'join_file', file: 'intro.tex' });
    const [docA, docB, docV] = await Promise.all([initA, initB, initV]);
    assert.equal(docA.content, docB.content);
    assert.equal(docA.content, docV.content);
    const origText = docA.content;

    // 3. Viewer attempting to send an op MUST be rejected with 403
    const errV = waitForWsMessage(wsViewer, (m) => m.type === 'error' && m.code === 403);
    wsViewer.send({ type: 'op', file: 'intro.tex', baseRev: 0, op: ['HACK', origText.length] });
    await errV;

    // 4. TRUE CONCURRENT OT RACE: Alice and Bob BOTH edit against baseRev = 0 simultaneously!
    const aliceTarget = origText.replace('Line 1: Shared baseline paragraph.', 'Line 1: Alice edited start.');
    const bobTarget = origText.replace('Line 5: Ending sentence.', 'Line 5: Bob edited ending.');
    const opAlice = computeMinimalOp(origText, aliceTarget);
    const opBob = computeMinimalOp(origText, bobTarget);

    let textA = aliceTarget;
    let textB = bobTarget;
    let textV = origText;

    const aliceAckP = waitForWsMessage(wsAlice, (m) => m.type === 'ack' && m.seq === 1);
    const bobAckP = waitForWsMessage(wsBob, (m) => m.type === 'ack' && m.seq === 2);
    const aliceGotBobP = waitForWsMessage(wsAlice, (m) => m.type === 'op' && m.user === 'Bob');
    const bobGotAliceP = waitForWsMessage(wsBob, (m) => m.type === 'op' && m.user === 'Alice');
    const viewerOps = [];
    const viewerGot2P = new Promise((resolve) => {
      const onM = (raw) => {
        const m = JSON.parse(raw);
        if (m.type === 'op') {
          textV = applyOp(textV, m.op);
          viewerOps.push(m);
          if (viewerOps.length === 2) {
            wsViewer.removeListener('message', onM);
            resolve();
          }
        }
      };
      wsViewer.on('message', onM);
    });

    wsAlice.send({ type: 'op', file: 'intro.tex', baseRev: 0, op: opAlice, seq: 1 });
    wsBob.send({ type: 'op', file: 'intro.tex', baseRev: 0, op: opBob, seq: 2 });

    const [ackA, ackB, opFromBob, opFromAlice] = await Promise.all([
      aliceAckP, bobAckP, aliceGotBobP, bobGotAliceP, viewerGot2P,
    ]);

    // Apply incoming server-transformed op on whichever client won/lost the race
    if (ackA.rev < ackB.rev) {
      // Alice committed first at rev 1, Bob transformed to rev 2
      textA = applyOp(textA, opFromBob.op);
      const [alicePrime] = transformOps(opFromAlice.op, opBob);
      textB = applyOp(textB, alicePrime);
    } else {
      textB = applyOp(textB, opFromAlice.op);
      const [bobPrime] = transformOps(opFromBob.op, opAlice);
      textA = applyOp(textA, bobPrime);
    }

    // Flush to disk and verify ALL THREE clients + disk converged identically!
    const flushedP = waitForWsMessage(wsAlice, (m) => m.type === 'flushed');
    wsAlice.send({ type: 'flush', file: 'intro.tex' });
    await flushedP;
    const diskText = readFileSync(secPath, 'utf-8').replace(/\r\n/g, '\n');

    assert.equal(textA, diskText);
    assert.equal(textB, diskText);
    assert.equal(textV, diskText);
    assert.ok(diskText.includes('Line 1: Alice edited start.'));
    assert.ok(diskText.includes('Line 5: Bob edited ending.'));

    // 5. Live comment broadcast via /r/demo/rpc with Commenter token
    const commentBroadcastP = waitForWsMessage(wsBob, (m) => m.type === 'comments_updated' && m.action === 'create_thread');
    const cmtResp = await fetch(`${base}/r/demo/rpc`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Collab-Token': room.tokens.commenter,
      },
      body: JSON.stringify({
        name: 'app_comments',
        arguments: {
          action: 'create_thread',
          item_id: '1-P1',
          author: 'Reviewer',
          text: 'Please clarify equation 1.',
        },
      }),
    });
    assert.equal(cmtResp.status, 200);
    await commentBroadcastP;

    // 6. TeXPage-Style Async Personal Draft + Isolated Preview PDF + 3-Way Merge Commit
    const sharedPdfBeforeMtime = statSync(pdfPath).mtimeMs;
    const aliceDraftText = diskText.replace('Line 2: Second stable sentence.', 'Line 2: Alice private draft rewrite.');
    const saveDraftRes = await fetch(`${base}/r/demo/api/draft`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'save', user: 'Alice', rel_path: 'intro.tex', content: aliceDraftText }),
    }).then((r) => r.json());
    assert.equal(saveDraftRes.ok, true);

    // Compile personal draft preview PDF if pdflatex exists (never touches shared paper.pdf!)
    if (hasPdflatex) {
      const prevRes = await fetch(`${base}/r/demo/api/draft`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
        body: JSON.stringify({ action: 'compile_preview', user: 'Alice', rel_path: 'intro.tex', engine: 'pdflatex' }),
      }).then((r) => r.json());
      assert.equal(prevRes.ok, true, `Draft preview compile failed: ${prevRes.error}`);
      assert.ok(prevRes.page_count >= 1);
      // Shared PDF must remain completely untouched
      assert.equal(statSync(pdfPath).mtimeMs, sharedPdfBeforeMtime);

      const svgRes = await fetch(`${base}/r/demo/api/draft_preview/page/0.svg?user=Alice`, {
        headers: { 'X-Collab-Token': room.tokens.editor },
      }).then((r) => r.json());
      assert.ok(svgRes.svg || svgRes.svg_gz_b64);
    }

    // While Alice is in draft mode, Bob live-edits Line 4 on the shared doc!
    const bobLine4Target = diskText.replace('Line 4: Fourth stable sentence.', 'Line 4: Bob live update during Alice draft.');
    const bobOp2 = computeMinimalOp(diskText, bobLine4Target);
    const bobAck2P = waitForWsMessage(wsBob, (m) => m.type === 'ack' && m.seq === 99);
    wsBob.send({ type: 'op', file: 'intro.tex', baseRev: Math.max(ackA.rev, ackB.rev), op: bobOp2, seq: 99 });
    await bobAck2P;

    // Alice commits her personal draft -> pure-JS 3-way merge combines Line 2 (Alice) + Line 4 (Bob) cleanly & broadcasts doc_sync to Bob!
    const bobSyncP = waitForWsMessage(wsBob, (m) => m.type === 'doc_sync' && m.file === 'intro.tex');
    const mergeCommitRes = await fetch(`${base}/r/demo/api/draft`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'commit', user: 'Alice', rel_path: 'intro.tex' }),
    }).then((r) => r.json());
    assert.equal(mergeCommitRes.ok, true);
    assert.equal(mergeCommitRes.changed, true);
    assert.ok(mergeCommitRes.content.includes('Line 2: Alice private draft rewrite.'));
    assert.ok(mergeCommitRes.content.includes('Line 4: Bob live update during Alice draft.'));

    const syncMsg = await bobSyncP;
    assert.equal(syncMsg.content, mergeCommitRes.content);

    // 7. Conflicting Async Draft returns 409 with conflict markers & blocks unresolved commit
    const baseRevBeforeConflict = mergeCommitRes.rev;
    const conflictDraft = mergeCommitRes.content.replace('Line 3: Third stable sentence.', 'Line 3: Alice conflict edit.');
    await fetch(`${base}/r/demo/api/draft`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'save', user: 'Alice', rel_path: 'intro.tex', content: conflictDraft }),
    });
    const bobConflictTarget = mergeCommitRes.content.replace('Line 3: Third stable sentence.', 'Line 3: Bob conflict edit.');
    const bobAck3P = waitForWsMessage(wsBob, (m) => m.type === 'ack' && m.seq === 100);
    wsBob.send({
      type: 'op',
      file: 'intro.tex',
      baseRev: baseRevBeforeConflict,
      op: computeMinimalOp(mergeCommitRes.content, bobConflictTarget),
      seq: 100,
    });
    await bobAck3P;

    const conflictResp = await fetch(`${base}/r/demo/api/draft`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'commit', user: 'Alice', rel_path: 'intro.tex' }),
    });
    assert.equal(conflictResp.status, 409);
    const conflictJson = await conflictResp.json();
    assert.equal(conflictJson.hasConflicts, true);
    assert.match(conflictJson.merged, /<<<<<<< /);

    // Submitting with unresolved markers is also rejected (409)
    const stillBadResp = await fetch(`${base}/r/demo/api/draft`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({
        action: 'commit',
        user: 'Alice',
        rel_path: 'intro.tex',
        merged_content: conflictJson.merged,
      }),
    });
    assert.equal(stillBadResp.status, 409);

    // Resolving markers commits cleanly (200)
    const resolved = mergeCommitRes.content.replace('Line 3: Third stable sentence.', 'Line 3: Alice + Bob combined edit.');
    const resolvedResp = await fetch(`${base}/r/demo/api/draft`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({
        action: 'commit',
        user: 'Alice',
        rel_path: 'intro.tex',
        merged_content: resolved,
      }),
    });
    assert.equal(resolvedResp.status, 200);
    const resolvedJson = await resolvedResp.json();
    assert.equal(resolvedJson.ok, true);
    assert.ok(readFileSync(secPath, 'utf-8').includes('Line 3: Alice + Bob combined edit.'));

    // 8. v0.7.0 Per-Author Edit Attribution Ledger (/r/demo/api/edits + persistence + RBAC clear)
    const editsResp = await fetch(`${base}/r/demo/api/edits`, {
      headers: { 'X-Collab-Token': room.tokens.viewer },
    });
    assert.equal(editsResp.status, 200);
    const editsJson = await editsResp.json();
    assert.equal(editsJson.ok, true);
    const authorNames = (editsJson.authors || []).map((a) => a.user);
    assert.ok(authorNames.includes('Alice'), `Expected Alice in authors, got ${JSON.stringify(authorNames)}`);
    assert.ok(authorNames.includes('Bob'), `Expected Bob in authors, got ${JSON.stringify(authorNames)}`);
    const aliceMeta = editsJson.authors.find((a) => a.user === 'Alice');
    const bobMeta = editsJson.authors.find((a) => a.user === 'Bob');
    assert.notEqual(aliceMeta.color, bobMeta.color, 'Alice and Bob must receive distinct attribution colors');
    assert.ok(editsJson.files['intro.tex'] && Object.keys(editsJson.files['intro.tex']).length >= 2);

    // Flush and verify .paper_viewer/paper.edits.json persists on disk
    const flushedEditsP = waitForWsMessage(wsAlice, (m) => m.type === 'flushed');
    wsAlice.send({ type: 'flush', file: 'intro.tex' });
    await flushedEditsP;
    const editsDiskPath = join(paperDir, '.paper_viewer', 'paper.edits.json');
    assert.ok(existsSync(editsDiskPath), 'Expected .paper_viewer/paper.edits.json to persist on disk');

    // Viewer cannot clear attribution (403); editor can clear and triggers edits_updated broadcast
    const viewerClearResp = await fetch(`${base}/r/demo/api/edits`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.viewer },
      body: JSON.stringify({ action: 'clear' }),
    });
    assert.equal(viewerClearResp.status, 403);

    const clearedBroadcastP = waitForWsMessage(wsBob, (m) => m.type === 'edits_updated' && Array.isArray(m.edits?.authors) && m.edits.authors.length === 0);
    const editorClearResp = await fetch(`${base}/r/demo/api/edits`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'clear' }),
    });
    assert.equal(editorClearResp.status, 200);
    const clearedJson = await editorClearResp.json();
    assert.equal((clearedJson.authors || []).length, 0);
    await clearedBroadcastP;

    // 9. v0.8.0 Overleaf-Style Per-User Concurrent Isolated Incremental Compilation + Publish + SyncTeX
    const viewerCompileResp = await fetch(`${base}/r/demo/api/compile`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.viewer },
      body: JSON.stringify({ action: 'compile', user: 'Reviewer' }),
    });
    assert.equal(viewerCompileResp.status, 403);

    if (hasPdflatex) {
      const sharedBeforeIso = statSync(pdfPath).mtimeMs;
      // Alice and Bob compile concurrently at the EXACT same instant -> zero file-lock collision!
      const [aliceBuild, bobBuild] = await Promise.all([
        fetch(`${base}/r/demo/api/compile`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
          body: JSON.stringify({ action: 'compile', user: 'Alice', engine: 'auto' }),
        }).then((r) => r.json()),
        fetch(`${base}/r/demo/api/compile`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
          body: JSON.stringify({ action: 'compile', user: 'Bob', engine: 'auto' }),
        }).then((r) => r.json()),
      ]);
      assert.equal(aliceBuild.ok, true, `Alice isolated build failed: ${aliceBuild.error}`);
      assert.equal(bobBuild.ok, true, `Bob isolated build failed: ${bobBuild.error}`);
      assert.equal(aliceBuild.isolated, true);
      assert.equal(bobBuild.isolated, true);
      assert.equal(aliceBuild.published_shared, false);
      assert.equal(bobBuild.published_shared, false);
      assert.ok(aliceBuild.page_count >= 1);
      assert.ok(bobBuild.page_count >= 1);
      // Shared PDF must remain completely untouched until explicitly published!
      assert.equal(statSync(pdfPath).mtimeMs, sharedBeforeIso);
      assert.ok(existsSync(join(paperDir, '.paper_viewer', 'collab_builds', 'alice', 'paper.aux')));
      assert.ok(existsSync(join(paperDir, '.paper_viewer', 'collab_builds', 'bob', 'paper.aux')));

      // Alice 2nd compile reuses warm incremental cache (cache_hit === true)
      const aliceBuild2 = await fetch(`${base}/r/demo/api/compile`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
        body: JSON.stringify({ action: 'compile', user: 'Alice', engine: 'auto' }),
      }).then((r) => r.json());
      assert.equal(aliceBuild2.ok, true);
      assert.equal(aliceBuild2.cache_hit, true);

      // Isolated SVG page render for Alice
      const uSvg = await fetch(`${base}/r/demo/api/user_pdf/page/0.svg?user=Alice`, {
        headers: { 'X-Collab-Token': room.tokens.editor },
      }).then((r) => r.json());
      assert.ok(uSvg.svg || uSvg.svg_gz_b64);

      // Isolated SyncTeX endpoint works against Alice's build
      const uSyncResp = await fetch(`${base}/r/demo/api/user_synctex`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
        body: JSON.stringify({ user: 'Alice', direction: 'forward', tex_rel: 'paper.tex', line: 6, col: 1 }),
      });
      assert.equal(uSyncResp.status, 200);

      // Clear Alice cache removes .aux/.log cleanly
      const clrCache = await fetch(`${base}/r/demo/api/compile`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
        body: JSON.stringify({ action: 'clear_cache', user: 'Alice' }),
      }).then((r) => r.json());
      assert.equal(clrCache.ok, true);
      assert.ok(clrCache.cleared >= 1);

      // Publish Alice's verified isolated PDF to shared room PDF & broadcast pdf_updated to Bob
      const pubBroadcastP = waitForWsMessage(wsBob, (m) => m.type === 'pdf_updated' && m.by === 'Alice' && m.shared === true);
      const pubRes = await fetch(`${base}/r/demo/api/compile`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
        body: JSON.stringify({ action: 'publish_shared', user: 'Alice' }),
      }).then((r) => r.json());
      assert.equal(pubRes.ok, true);
      await pubBroadcastP;
    }
  } finally {
    try { wsAlice?.close(); } catch {}
    try { wsBob?.close(); } catch {}
    try { wsViewer?.close(); } catch {}
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('server e2e: DELETE /api/rooms/<roomId> evicts active HTTP relay clients cleanly (v0.9.2)', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-del-relay-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath } = makeMinimalTexAndPdf(paperDir);

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'relay-del',
    dataDir,
    heartbeatMs: 0,
    quiet: true,
  });

  try {
    const room = srv.initialRooms[0];
    const base = srv.baseUrl;

    // Connect an HTTP Relay client (Sidecar guest transport)
    const connResp = await fetch(`${base}/r/relay-del/api/relay`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'connect', user: 'SidecarGuest' }),
    });
    assert.equal(connResp.status, 200);
    const connData = await connResp.json();
    assert.equal(connData.ok, true);
    assert.ok(connData.clientId);
    assert.equal(srv.relayClients.size, 1, 'Expected 1 active relay client before room delete');

    // Host closes single room via DELETE /api/rooms/relay-del
    const delResp = await fetch(`${base}/api/rooms/relay-del`, {
      method: 'DELETE',
      headers: { 'X-Admin-Token': srv.adminToken },
    });
    assert.equal(delResp.status, 200);
    const delData = await delResp.json();
    assert.equal(delData.ok, true);
    assert.equal(delData.deleted, 'relay-del');
    assert.equal(srv.relayClients.size, 0, 'DELETE /api/rooms/:id must evict HTTP relay clients matching rc.room.roomId');

    // Subsequent poll from the evicted relay client is rejected (404 room gone)
    const pollResp = await fetch(`${base}/r/relay-del/api/relay`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({ action: 'poll', clientId: connData.clientId, relaySecret: connData.relaySecret }),
    });
    assert.equal(pollResp.status, 404);
  } finally {
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('server e2e: reconnecting with same tabId evicts stale relay session while preserving distinct tabs with deviceId', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-tab-evict-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath } = makeMinimalTexAndPdf(paperDir);

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'tab-dedup',
    dataDir,
    heartbeatMs: 0,
    quiet: true,
  });

  try {
    const room = srv.initialRooms[0];
    const base = srv.baseUrl;
    const headers = { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.owner };

    // 1. First connection from tab_A on dev_1
    const c1 = await fetch(`${base}/r/tab-dedup/api/relay`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ action: 'connect', user: 'Ding', tabId: 'tab_A', deviceId: 'dev_1' }),
    }).then((r) => r.json());
    assert.equal(c1.ok, true);
    assert.equal(srv.relayClients.size, 1);

    // 2. Same tab_A reloads / reconnects without disconnect -> must immediately evict c1!
    const c2 = await fetch(`${base}/r/tab-dedup/api/relay`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ action: 'connect', user: 'Ding', tabId: 'tab_A', deviceId: 'dev_1' }),
    }).then((r) => r.json());
    assert.equal(c2.ok, true);
    assert.notEqual(c2.clientId, c1.clientId);
    assert.equal(srv.relayClients.size, 1, 'Reconnect from same tabId must evict stale relay session immediately');
    const welcome2 = c2.messages.find((m) => m.type === 'welcome');
    assert.equal(welcome2.members.length, 1);
    assert.equal(welcome2.members[0].clientId, c2.clientId);
    assert.equal(welcome2.members[0].deviceId, 'dev_1');

    // Old evicted c1 poll must immediately return 404 expired
    const oldPoll = await fetch(`${base}/r/tab-dedup/api/relay`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ action: 'poll', clientId: c1.clientId, relaySecret: c1.relaySecret }),
    });
    assert.equal(oldPoll.status, 404);

    // 3. Second distinct tab_B on same dev_1 stays connected alongside tab_A with shared deviceId
    const c3 = await fetch(`${base}/r/tab-dedup/api/relay`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ action: 'connect', user: 'Ding', tabId: 'tab_B', deviceId: 'dev_1' }),
    }).then((r) => r.json());
    assert.equal(c3.ok, true);
    assert.equal(srv.relayClients.size, 2);
    const welcome3 = c3.messages.find((m) => m.type === 'welcome');
    assert.equal(welcome3.members.length, 2);
    assert.ok(welcome3.members.every((m) => m.deviceId === 'dev_1'));
  } finally {
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.0.3 security & isolation: CJK draft isolation, dot-slug traversal, case-insensitive .GIT block, XSS escape & stale conflict rev', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v103-sec-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath, texPath } = makeMinimalTexAndPdf(paperDir);

  const engine = new RoomCollabEngine({ roomId: 'sec', paperDir, pdfPath });

  // 1. Two Chinese collaborators must NEVER collide into 'anon' draft directory
  engine.saveDraft('张三', 'paper.tex', '张三的私有草稿内容\n');
  engine.saveDraft('李四', 'paper.tex', '李四的私有草稿内容\n');
  const dZhang = engine.getDraft('张三', 'paper.tex');
  const dLi = engine.getDraft('李四', 'paper.tex');
  assert.equal(dZhang.hasDraft, true);
  assert.equal(dLi.hasDraft, true);
  assert.equal(dZhang.content, '张三的私有草稿内容\n');
  assert.equal(dLi.content, '李四的私有草稿内容\n');
  // Discarding 李四's draft must NOT affect 张三
  engine.discardDraft('李四', 'paper.tex');
  assert.equal(engine.getDraft('张三', 'paper.tex').hasDraft, true);
  assert.equal(engine.getDraft('张三', 'paper.tex').content, '张三的私有草稿内容\n');

  // 2. Dot-segment user slugs ('.', '..') must NEVER escape collab_drafts/ or collab_builds/
  const dotDraftDir = engine._draftRootFor('..');
  assert.ok(
    dotDraftDir.includes('collab_drafts') && !dotDraftDir.endsWith('.paper_viewer'),
    `Dot user slug escaped collab_drafts: ${dotDraftDir}`,
  );
  const dotBuildDir = userBuildDirFor(paperDir, '..');
  assert.ok(
    dotBuildDir.includes('collab_builds') && !dotBuildDir.endsWith('.paper_viewer'),
    `Dot user slug escaped collab_builds: ${dotBuildDir}`,
  );

  // 3. Case-insensitive .GIT / .PAPER_VIEWER blocking on Windows/macOS
  for (const badRel of ['.GIT/config', '.Paper_Viewer/paper.locks.json', 'sub/.GIT/hooks/pre-commit']) {
    assert.throws(() => engine.resolveSafeRelPath(badRel), /forbidden/i, `Expected block for ${badRel}`);
  }

  // 4. Stale conflict resolution (expectedRev < doc.rev) must use exact conflictBaseContent (rev N),
  //    never resurrect rev N+1 reverts, and fail closed if draft metadata is missing!
  const orig = readFileSync(texPath, 'utf-8').replace(/\r\n/g, '\n');
  assert.ok(orig.includes('Hello collaborative world.'), 'Fixture must contain baseline line');
  const doc = engine.openDoc('paper.tex');
  engine.saveDraft('Alice', 'paper.tex', orig.replace('Hello collaborative world.', 'Alice draft edit.'));
  // Teammate edits line -> rev 1
  const op1 = computeMinimalOp(doc.content, orig.replace('Hello collaborative world.', 'Bob live edit 1.'));
  const r1 = engine.applyClientOp('paper.tex', doc.rev, op1, { clientId: 'bob', user: 'Bob' });
  assert.equal(r1.ok, true);
  const conflictRes = engine.commitDraft('Alice', 'paper.tex', { user: 'Alice' });
  assert.equal(conflictRes.ok, false);
  assert.equal(conflictRes.hasConflicts, true);
  const conflictRev = conflictRes.sharedRev;
  // While Alice resolves conflict, Bob pushes rev 2 on the same line!
  const op2 = computeMinimalOp(doc.content, orig.replace('Hello collaborative world.', 'Bob live edit 2 (CRITICAL).'));
  const r2 = engine.applyClientOp('paper.tex', doc.rev, op2, { clientId: 'bob', user: 'Bob' });
  assert.equal(r2.ok, true);
  const staleCommit = engine.commitDraft('Alice', 'paper.tex', {
    mergedContent: orig.replace('Hello collaborative world.', 'Alice resolved against rev 1.'),
    expectedRev: conflictRev,
    user: 'Alice',
  });
  assert.equal(staleCommit.ok, false, 'Stale conflict commit must reject rather than silently clobber rev 2');
  assert.equal(staleCommit.hasConflicts, true);
  assert.equal(staleCommit.staleConflictBase, true);

  // 4b. Revert-resurrection test: Bob reverts rev 2 back to rev 0 while Alice resolved against rev 2
  //     keeping Bob's rev 2 line untouched -> rev 3 revert MUST be preserved, not resurrected!
  const rev2Snapshot = staleCommit.sharedRev; // rev 2
  const opRevert = computeMinimalOp(doc.content, orig); // rev 3 reverts back to rev 0
  const r3 = engine.applyClientOp('paper.tex', doc.rev, opRevert, { clientId: 'bob', user: 'Bob' });
  assert.equal(r3.ok, true);
  // Alice submits resolved text equal to rev 2 on that line (she accepted Bob's rev 2) + real unrelated title edit
  assert.ok(orig.includes('\\title{Collab Test Paper}'), 'Fixture must contain baseline title');
  const aliceResolvedRev2 = orig
    .replace('Hello collaborative world.', 'Bob live edit 2 (CRITICAL).')
    .replace('\\title{Collab Test Paper}', '\\title{Alice Revised Title}');
  const revertMergeRes = engine.commitDraft('Alice', 'paper.tex', {
    mergedContent: aliceResolvedRev2,
    expectedRev: rev2Snapshot,
    user: 'Alice',
  });
  assert.equal(revertMergeRes.ok, true, `Expected clean 3-way merge preserving Bob's revert: ${revertMergeRes.error}`);
  assert.ok(
    revertMergeRes.content.includes('Hello collaborative world.') && !revertMergeRes.content.includes('Bob live edit 2'),
    'Bob rev 3 revert MUST be preserved (no resurrection of rev 2)!',
  );
  assert.ok(
    revertMergeRes.content.includes('\\title{Alice Revised Title}'),
    'Alice unrelated title edit must be preserved alongside Bob revert',
  );

  // 4c. Fail-closed when draft meta is missing on stale expectedRev: must return conflict-marked `merged`
  //     so a 2nd commit click without resolving markers CANNOT silently bypass & clobber doc.content!
  const failClosedRes = engine.commitDraft('Alice', 'paper.tex', {
    mergedContent: orig.replace('Hello collaborative world.', 'Stale overwrite attempt'),
    expectedRev: 0,
    user: 'Alice',
  });
  assert.equal(failClosedRes.ok, false, 'Missing conflictBase metadata must fail closed, never clobber doc.content');
  assert.equal(failClosedRes.staleConflictBase, true);
  assert.equal(typeof failClosedRes.merged, 'string', 'Fallback stale rejection must provide conflict-marked merged text');
  assert.ok(failClosedRes.merged.includes('<<<<<<< ') && failClosedRes.merged.includes('>>>>>>> '));
  assert.equal(failClosedRes.sharedRev, doc.rev);
  const secondClickRes = engine.commitDraft('Alice', 'paper.tex', {
    mergedContent: failClosedRes.merged,
    expectedRev: failClosedRes.sharedRev,
    user: 'Alice',
  });
  assert.equal(secondClickRes.ok, false, '2nd click with unresolved fallback conflict markers must be rejected');
  assert.equal(secondClickRes.hasConflicts, true);
  assert.equal(secondClickRes.sharedRev, undefined, 'Leftover conflict-marker rejection must omit sharedRev');
  assert.ok(
    doc.content.includes('\\title{Alice Revised Title}') && !doc.content.includes('Stale overwrite attempt'),
    'Shared doc.content must remain untouched after rejected stale/marker commits',
  );

  // 5. Reflected XSS escaped on GET /r/<malicious> error page + collab_bridge.js CJK header guard
  const bridgeSrc = readFileSync(new URL('./collab_bridge.js', import.meta.url), 'utf-8');
  assert.ok(bridgeSrc.includes('/^[\\x20-\\x7e]+$/'), 'collab_bridge.js must guard X-Collab-User header to ISO-8859-1/ASCII');

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'xss-check',
    dataDir,
    heartbeatMs: 0,
    quiet: true,
  });
  try {
    const resp = await fetch(`${srv.baseUrl}/r/%3Cimg%20src=x%20onerror=alert(1)%3E`);
    assert.equal(resp.status, 404);
    const html = await resp.text();
    assert.ok(!html.includes('<img src=x'), 'Unescaped HTML tag reflected in 404 error page!');
    assert.ok(html.includes('&lt;img'), 'Expected HTML-escaped error text');
  } finally {
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.0.4 engine resilience: external disk/AI 3-way merge, CRLF preservation, prevContent attribution & presence color', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v104-eng-'));
  const paperDir = join(tmp, 'paper');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath, texPath, secPath } = makeMinimalTexAndPdf(paperDir);

  try {
    // 1. Write CRLF file and verify flushDoc preserves \r\n line endings
    const crlfOrig = [
      '\\documentclass{article}',
      '\\begin{document}',
      'Line A: baseline first.',
      'Line B: baseline second.',
      'Line C: baseline third.',
      'Line D: baseline fourth.',
      '\\end{document}',
      '',
    ].join('\r\n');
    writeFileSync(texPath, crlfOrig, 'utf-8');

    const broadcasts = [];
    const engine = new RoomCollabEngine({
      roomId: 'v104-eng',
      paperDir,
      pdfPath,
    });
    engine.addClient({
      clientId: 'observer',
      user: 'Observer',
      role: 'editor',
      ws: { send: (raw) => broadcasts.push(typeof raw === 'string' ? JSON.parse(raw) : raw) },
    });

    const doc = engine.openDoc('paper.tex');
    assert.equal(doc.eol, '\r\n', 'openDoc must detect and preserve CRLF EOL');

    const op1 = computeMinimalOp(doc.content, doc.content.replace('Line A: baseline first.', 'Line A: Alice edited.'));
    const r1 = engine.applyClientOp('paper.tex', doc.rev, op1, { clientId: 'c1', user: 'Alice' });
    assert.equal(r1.ok, true);
    broadcasts.length = 0;
    // Non-normalized path ('./paper.tex') must resolve cleanly in flushDoc
    const fl1 = engine.flushDoc('./paper.tex');
    assert.equal(fl1.flushed, true);
    assert.equal(typeof fl1.mtime, 'number');
    assert.equal(typeof fl1.prevMtimeSec, 'number');
    assert.ok(broadcasts.some((m) => m.type === 'flushed' && m.file === 'paper.tex' && typeof m.mtime === 'number'), 'Normal flush must broadcast flushed mtime');
    const diskAfter1 = readFileSync(texPath, 'utf-8');
    assert.ok(diskAfter1.includes('Line A: Alice edited.\r\n'), 'flushDoc must preserve CRLF endings on disk');

    // 2. External/AI disk edit during active session -> flushDoc performs 3-way merge instead of wiping!
    const op2 = computeMinimalOp(doc.content, doc.content.replace('Line A: Alice edited.', 'Line A: Alice second edit.'));
    const r2 = engine.applyClientOp('paper.tex', doc.rev, op2, { clientId: 'c1', user: 'Alice' });
    assert.equal(r2.ok, true);
    const extDisk = diskAfter1.replace('Line D: baseline fourth.', 'Line D: External AI edit.');
    writeFileSync(texPath, extDisk, 'utf-8');
    const futureSec = Date.now() / 1000 + 5;
    utimesSync(texPath, futureSec, futureSec);

    broadcasts.length = 0;
    const fl2 = engine.flushDoc('paper.tex');
    assert.equal(fl2.flushed, true);
    const diskAfter2 = readFileSync(texPath, 'utf-8');
    assert.ok(diskAfter2.includes('Line A: Alice second edit.\r\n'), 'Collab edit must survive external disk merge');
    assert.ok(diskAfter2.includes('Line D: External AI edit.\r\n'), 'External/AI disk edit must NOT be overwritten on flush');
    assert.ok(broadcasts.some((m) => m.type === 'doc_sync' && m.file === 'paper.tex'), '3-way merged flush must broadcast doc_sync');

    // 3. External disk edit BEFORE applyClientOp -> returns { ok: false, resync: true } and broadcasts doc_sync
    const extDisk2 = diskAfter2.replace('Line C: baseline third.', 'Line C: Another AI edit.');
    writeFileSync(texPath, extDisk2, 'utf-8');
    const futureSec2 = Date.now() / 1000 + 10;
    utimesSync(texPath, futureSec2, futureSec2);
    broadcasts.length = 0;
    const staleOp = computeMinimalOp(doc.content, doc.content.replace('Line B: baseline second.', 'Line B: stale client.'));
    const r3 = engine.applyClientOp('paper.tex', doc.rev, staleOp, { clientId: 'c1', user: 'Alice' });
    assert.equal(r3.ok, false);
    assert.equal(r3.resync, true, 'External disk change before applyClientOp must force resync');
    assert.ok(doc.content.includes('Line C: Another AI edit.'));
    assert.ok(broadcasts.some((m) => m.type === 'doc_sync' && m.file === 'paper.tex'));

    // 4. syncDocFromDisk with explicit prevContent records attribution even when file was never opened in engine.docs
    assert.equal(engine.docs.has('intro.tex'), false);
    const prevIntro = readFileSync(secPath, 'utf-8');
    const nextIntro = prevIntro.replace('Line 1: Shared baseline paragraph.', 'Line 1: Inline card edit by Carol.');
    writeFileSync(secPath, nextIntro, 'utf-8');
    engine.syncDocFromDisk('intro.tex', { user: 'Carol', prevContent: prevIntro });
    const editsSnap = engine.getEditsSummary();
    assert.ok(
      (editsSnap.authors || []).some((a) => a.user === 'Carol'),
      'syncDocFromDisk with prevContent must attribute edits for unopened files',
    );

    // 5. updatePresence nickname change refreshes user color consistently
    engine.addClient({ clientId: 'cli_nick', user: 'OldNick', role: 'editor', ws: { send: () => {} } });
    const beforeColor = engine.clients.get('cli_nick').color;
    engine.updatePresence('cli_nick', { user: 'CompletelyDifferentAuthorName' });
    const expectedColor = engine.getColorForUser('CompletelyDifferentAuthorName');
    assert.equal(engine.clients.get('cli_nick').user, 'CompletelyDifferentAuthorName');
    assert.equal(engine.clients.get('cli_nick').color, expectedColor);
    assert.ok(typeof beforeColor === 'string' && beforeColor.startsWith('#'));
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.0.4 rooms scope, synctex publish & WS comments_updated / mtime / external join sync', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v104-srv-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath, secPath } = makeMinimalTexAndPdf(paperDir);
  const otherPdfPath = join(paperDir, 'other.pdf');
  writeFileSync(otherPdfPath, readFileSync(pdfPath));

  // 1. RoomRegistry Windows case-insensitive dedup + app_select_paper lock + venue_refs editor scope
  const reg = new RoomRegistry(dataDir);
  const r1 = reg.createOrGetRoom({ pdfPath, roomId: 'main' });
  if (process.platform === 'win32') {
    const swapped = pdfPath.replace(/paper\.pdf$/i, 'PAPER.PDF');
    const r2 = reg.createOrGetRoom({ pdfPath: swapped });
    assert.equal(r2.roomId, r1.roomId, 'Windows case-differing PDF path must deduplicate to same room');
  }

  // app_select_paper must reject switching to another PDF in the same directory even for owner
  const selOther = authorizeAndScopeToolCall(r1, 'owner', 'app_select_paper', { pdf_path: otherPdfPath });
  assert.equal(selOther.ok, false, 'app_select_paper must lock strictly to room.pdfPath');
  const selSame = authorizeAndScopeToolCall(r1, 'owner', 'app_select_paper', { pdf_path: pdfPath });
  assert.equal(selSame.ok, true);

  // venue_refs write allowed for editor, denied for viewer
  const vrEditor = authorizeAndScopeToolCall(r1, 'editor', 'app_save_venue_refs', { target_venue: 'ICML 2027' });
  assert.equal(vrEditor.ok, true);
  const vrViewer = authorizeAndScopeToolCall(r1, 'viewer', 'app_save_venue_refs', { target_venue: 'ICML 2027' });
  assert.equal(vrViewer.ok, false);

  // 2. publishUserBuildToShared must copy paper.synctex.gz alongside paper.pdf and remove stale .synctex sibling
  const uDir = userBuildDirFor(paperDir, 'Alice');
  mkdirSync(uDir, { recursive: true });
  writeFileSync(join(uDir, 'paper.pdf'), readFileSync(pdfPath));
  writeFileSync(join(uDir, 'paper.synctex.gz'), Buffer.from('fake-synctex-gz-bytes'));
  writeFileSync(join(paperDir, 'paper.synctex'), 'stale-uncompressed-synctex');
  const pubRes = publishUserBuildToShared({ paperDir, rootTexName: 'paper.tex', userKey: 'Alice' });
  assert.equal(pubRes.ok, true);
  assert.equal(pubRes.synctex_published, true);
  assert.equal(readFileSync(join(paperDir, 'paper.synctex.gz'), 'utf-8'), 'fake-synctex-gz-bytes');
  assert.equal(existsSync(join(paperDir, 'paper.synctex')), false, 'Stale alternate .synctex sibling must be removed');

  // 3. Live WS server: doc_init/flushed mtime, comments_updated RBAC broadcast, join_file external sync
  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'v104-ws',
    dataDir: join(tmp, 'srv-data'),
    heartbeatMs: 0,
    quiet: true,
  });
  let wsEditor = null;
  let wsCommenter = null;
  let wsViewer = null;
  try {
    const room = srv.initialRooms[0];
    const wsBase = srv.baseUrl.replace(/^http:/, 'ws:');
    wsEditor = await connectWebSocket(`${wsBase}/r/v104-ws/ws?token=${room.tokens.editor}&user=Ed`);
    await waitForWsMessage(wsEditor, (m) => m.type === 'welcome');
    wsCommenter = await connectWebSocket(`${wsBase}/r/v104-ws/ws?token=${room.tokens.commenter}&user=Cmt`);
    await waitForWsMessage(wsCommenter, (m) => m.type === 'welcome');
    wsViewer = await connectWebSocket(`${wsBase}/r/v104-ws/ws?token=${room.tokens.viewer}&user=Vw`);
    await waitForWsMessage(wsViewer, (m) => m.type === 'welcome');

    // join_file returns doc_init with mtime
    const initEdP = waitForWsMessage(wsEditor, (m) => m.type === 'doc_init' && m.file === 'intro.tex');
    wsEditor.send({ type: 'join_file', file: 'intro.tex' });
    const initEd = await initEdP;
    assert.equal(typeof initEd.mtime, 'number');
    assert.ok(initEd.mtime > 0);

    // flush returns flushed with mtime
    const flP = waitForWsMessage(wsEditor, (m) => m.type === 'flushed' && m.file === 'intro.tex');
    wsEditor.send({ type: 'flush', file: 'intro.tex' });
    const flMsg = await flP;
    assert.equal(typeof flMsg.mtime, 'number');
    assert.ok(flMsg.mtime > 0);

    // WS comments_updated: commenter broadcasts to peers; viewer is rejected with 403
    const cmtRxP = waitForWsMessage(wsEditor, (m) => m.type === 'comments_updated' && m.action === 'reply');
    wsCommenter.send({ type: 'comments_updated', action: 'reply', thread_id: 't1' });
    const cmtRx = await cmtRxP;
    assert.equal(cmtRx.by, 'Cmt');

    const vwErrP = waitForWsMessage(wsViewer, (m) => m.type === 'error' && m.code === 403);
    wsViewer.send({ type: 'comments_updated', action: 'reply', thread_id: 't1' });
    await vwErrP;

    // External disk edit before peer joins triggers doc_sync to already-connected editor
    const diskIntro = readFileSync(secPath, 'utf-8');
    writeFileSync(secPath, diskIntro + '\n% External AI appended note\n', 'utf-8');
    const bumpSec = Date.now() / 1000 + 6;
    utimesSync(secPath, bumpSec, bumpSec);
    const syncEdP = waitForWsMessage(wsEditor, (m) => m.type === 'doc_sync' && m.file === 'intro.tex');
    const initCmtP = waitForWsMessage(wsCommenter, (m) => m.type === 'doc_init' && m.file === 'intro.tex');
    wsCommenter.send({ type: 'join_file', file: 'intro.tex' });
    const [syncEd, initCmt] = await Promise.all([syncEdP, initCmtP]);
    assert.ok(syncEd.content.includes('External AI appended note'));
    assert.equal(typeof syncEd.mtime, 'number');
    assert.equal(initCmt.content, syncEd.content);

    // Gate 1 #1 regression: /rpc app_save_tex MUST return conflict:true (not overwrite!) when flushAll() merges an external/AI disk edit
    const curBase = initCmt.content;
    const opEd = computeMinimalOp(curBase, curBase.replace('Line 1: Shared baseline paragraph.', 'Line 1: Editor unsaved OT line.'));
    const ackEdP = waitForWsMessage(wsEditor, (m) => m.type === 'ack' && m.seq === 77);
    wsEditor.send({ type: 'op', file: 'intro.tex', baseRev: initCmt.rev, op: opEd, seq: 77 });
    await ackEdP;
    // Concurrent AI edit on disk during 1.2s OT flush debounce
    const aiText = curBase.replace('Line 5: Ending sentence.', 'Line 5: AI external edit MUST survive.');
    writeFileSync(secPath, aiText, 'utf-8');
    const bumpSec2 = Date.now() / 1000 + 12;
    utimesSync(secPath, bumpSec2, bumpSec2);
    const rpcSaveResp = await fetch(`${srv.baseUrl}/r/v104-ws/rpc`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor },
      body: JSON.stringify({
        name: 'app_save_tex',
        arguments: {
          tex_rel: 'intro.tex',
          content: curBase.replace('Line 1: Shared baseline paragraph.', 'Line 1: Editor unsaved OT line.'),
          expected_mtime: initCmt.mtime,
          force: false,
        },
      }),
    }).then((r) => r.json());
    const rpcSaveSc = rpcSaveResp?.result?.structuredContent;
    assert.equal(rpcSaveSc?.conflict, true, 'RPC app_save_tex must return conflict when flushAll merged external AI edit');
    const finalDiskIntro = readFileSync(secPath, 'utf-8');
    assert.ok(finalDiskIntro.includes('Line 5: AI external edit MUST survive.'), 'External AI edit must survive on disk');
    assert.ok(finalDiskIntro.includes('Line 1: Editor unsaved OT line.'), 'Merged OT edit must also survive on disk');
  } finally {
    try { wsEditor?.close(); } catch {}
    try { wsCommenter?.close(); } catch {}
    try { wsViewer?.close(); } catch {}
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.0.5 presence hostKey normalization for WS & HTTP relay clients', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v105-hostkey-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath } = makeMinimalTexAndPdf(paperDir);

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'v105-hk',
    dataDir,
    heartbeatMs: 0,
    quiet: true,
  });

  let wsOwner = null;
  try {
    const room = srv.initialRooms[0];
    const base = srv.baseUrl;
    const wsBase = base.replace(/^http:/, 'ws:');

    // 1. Local WS owner gets hostKey === 'host-local' in welcome and presence
    wsOwner = await connectWebSocket(`${wsBase}/r/v105-hk/ws?token=${room.tokens.owner}&user=Collaborator&deviceId=dev_ws`);
    const welcomeWs = await waitForWsMessage(wsOwner, (m) => m.type === 'welcome');
    assert.equal(welcomeWs.hostKey, 'host-local');
    assert.equal(welcomeWs.members[0].hostKey, 'host-local');

    // 2. Local HTTP relay owner (simulating sandboxed MCP App iframe with distinct random deviceId) also gets 'host-local'
    const relayConn = await fetch(`${base}/r/v105-hk/api/relay`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.owner },
      body: JSON.stringify({ action: 'connect', user: 'Collaborator', tabId: 'tab_iframe1', deviceId: 'dev_random_1' }),
    }).then((r) => r.json());
    assert.equal(relayConn.ok, true);
    const welcomeRly = relayConn.messages.find((m) => m.type === 'welcome');
    assert.equal(welcomeRly.hostKey, 'host-local');
    assert.equal(welcomeRly.members.length, 2);
    assert.ok(welcomeRly.members.every((m) => m.hostKey === 'host-local'));

    // 3. Disconnect relay cleanly drops presence back to 1
    const discResp = await fetch(`${base}/r/v105-hk/api/relay`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.owner },
      body: JSON.stringify({ action: 'disconnect', clientId: relayConn.clientId, relaySecret: relayConn.relaySecret }),
    }).then((r) => r.json());
    assert.equal(discResp.ok, true);
    const roomInfo = await fetch(`${base}/r/v105-hk/api/room`, {
      headers: { 'X-Collab-Token': room.tokens.owner },
    }).then((r) => r.json());
    assert.equal(roomInfo.members.length, 1);
  } finally {
    try { wsOwner?.close(); } catch {}
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.0.6 stable token vault across close/reopen, explicit token rotation with WS kick, tolerant ws_lite heartbeat & HTTP keepAliveTimeout', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v106-stab-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath } = makeMinimalTexAndPdf(paperDir);

  try {
    // 1. RoomRegistry persists stable tokens in room_tokens_vault.json across deleteRoom + fresh boot
    const reg1 = new RoomRegistry(dataDir);
    const r1 = reg1.createOrGetRoom({ pdfPath, roomId: 'stable_paper' });
    const origTokens = { ...r1.tokens };
    assert.equal(existsSync(join(dataDir, 'room_tokens_vault.json')), true);

    // Deleting active room removes it from active rooms (404 semantics, zero zombie room),
    // while retaining the vault entry for seamless reopen.
    reg1.deleteRoom('stable_paper');
    assert.equal(reg1.getRoom('stable_paper'), null);

    const reg2 = new RoomRegistry(dataDir);
    assert.equal(reg2.getRoom('stable_paper'), null, 'Closed room must NOT resurrect as zombie on restart');
    const r2 = reg2.createOrGetRoom({ pdfPath });
    assert.equal(r2.roomId, 'stable_paper');
    assert.deepEqual(r2.tokens, origTokens, 'Reopening same paper must preserve all 4 role tokens');

    // Explicit rotateTokens: true generates fresh tokens and updates the vault
    const r3 = reg2.createOrGetRoom({ pdfPath, rotateTokens: true });
    assert.equal(r3.roomId, 'stable_paper');
    assert.notEqual(r3.tokens.editor, origTokens.editor);
    assert.notEqual(r3.tokens.owner, origTokens.owner);
    const rotatedTokens = { ...r3.tokens };
    reg2.deleteRoom('stable_paper');
    const reg3 = new RoomRegistry(dataDir);
    const r4 = reg3.createOrGetRoom({ pdfPath });
    assert.deepEqual(r4.tokens, rotatedTokens, 'Rotated tokens must persist across subsequent reopens');

    // 2. Live server: keepAliveTimeout >= 60s + POST /api/rooms rotateTokens kicks active WS with 'token rotated'
    const srv = await startCollabServer({
      host: '127.0.0.1',
      port: 0,
      pdfPath,
      dataDir,
      heartbeatMs: 0,
      quiet: true,
    });
    let wsEd = null;
    try {
      assert.ok(srv.httpServer.keepAliveTimeout >= 60_000, 'keepAliveTimeout must exceed Python proxy pool TTL');
      const liveRoom = srv.initialRooms[0];
      assert.deepEqual(liveRoom.tokens, rotatedTokens);
      // Create a second independent room on the same server to verify rotation isolation
      const otherDir = join(tmp, 'paper_b');
      mkdirSync(otherDir, { recursive: true });
      const pdfB = join(otherDir, 'other_paper_with_a_very_long_filename_suffix.pdf');
      writeFileSync(pdfB, readFileSync(pdfPath));
      const roomBResp = await fetch(`${srv.baseUrl}/api/rooms`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Token': srv.adminToken },
        body: JSON.stringify({ pdfPath: pdfB }),
      }).then((r) => r.json());
      assert.equal(roomBResp.ok, true);
      const roomBId = roomBResp.room.roomId;
      const roomBEdTok = roomBResp.tokens.editor;

      const wsBase = srv.baseUrl.replace(/^http:/, 'ws:');
      wsEd = await connectWebSocket(`${wsBase}/r/${liveRoom.roomId}/ws?token=${liveRoom.tokens.editor}&user=Teammate`);
      await waitForWsMessage(wsEd, (m) => m.type === 'welcome');
      const wsB = await connectWebSocket(`${wsBase}/r/${roomBId}/ws?token=${roomBEdTok}&user=OtherProj`);
      await waitForWsMessage(wsB, (m) => m.type === 'welcome');
      let wsBClosed = false;
      wsB.once('close', () => { wsBClosed = true; });

      // Also attach an HTTP relay client to Room A
      const rlyConn = await fetch(`${srv.baseUrl}/r/${liveRoom.roomId}/api/relay`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': liveRoom.tokens.editor },
        body: JSON.stringify({ action: 'connect', user: 'RelayGuest', tabId: 'tab_rly_rot' }),
      }).then((r) => r.json());
      assert.equal(rlyConn.ok, true);

      const closedP = new Promise((resolve) => {
        wsEd.once('close', (code, reason) => resolve({ code, reason }));
      });
      const rotResp = await fetch(`${srv.baseUrl}/api/rooms`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Admin-Token': srv.adminToken },
        body: JSON.stringify({ pdfPath, rotateTokens: true }),
      }).then((r) => r.json());
      assert.equal(rotResp.ok, true);
      assert.notEqual(rotResp.tokens.editor, rotatedTokens.editor);

      const closeEv = await closedP;
      assert.equal(closeEv.code, 1000);
      assert.match(String(closeEv.reason || ''), /token rotated/i);
      assert.equal(wsBClosed, false, 'Rotating Room A tokens must NOT disconnect Room B');

      // Evicted relay client gets immediate 403 on next poll with old token, and is removed from relayClients
      assert.equal(srv.relayClients.has(rlyConn.clientId), false, 'Relay client must be evicted on token rotation');
      const oldRlyPoll = await fetch(`${srv.baseUrl}/r/${liveRoom.roomId}/api/relay`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Collab-Token': rotatedTokens.editor },
        body: JSON.stringify({ action: 'poll', clientId: rlyConn.clientId }),
      });
      assert.equal(oldRlyPoll.status, 403);

      // Old token rejected with 403, new token accepted with 200, Room B still 200
      const oldTry = await fetch(`${srv.baseUrl}/r/${liveRoom.roomId}/api/room`, {
        headers: { 'X-Collab-Token': rotatedTokens.editor },
      });
      assert.equal(oldTry.status, 403);
      const newTry = await fetch(`${srv.baseUrl}/r/${liveRoom.roomId}/api/room`, {
        headers: { 'X-Collab-Token': rotResp.tokens.editor },
      });
      assert.equal(newTry.status, 200);
      const roomBTry = await fetch(`${srv.baseUrl}/r/${roomBId}/api/room`, {
        headers: { 'X-Collab-Token': roomBEdTok },
      });
      assert.equal(roomBTry.status, 200);
      try { wsB.close(); } catch {}
    } finally {
      try { wsEd?.close(); } catch {}
      await srv.close();
    }

    // 3. ws_lite tolerant heartbeat: data frames keep connection alive even without pongs,
    //    and silent sockets survive up to 2 missed pings before termination on the 3rd.
    const hbSrv = createServer();
    const hbWss = attachWebSocketServer(hbSrv, {
      heartbeatMs: 55,
      maxMissedHeartbeats: 3,
      onConnection: (ws) => {
        ws.on('message', () => {});
      },
    });
    await new Promise((r) => hbSrv.listen(0, '127.0.0.1', r));
    const hbPort = hbSrv.address().port;
    let activeClient = null;
    let silentClient = null;
    try {
      activeClient = await connectWebSocket(`ws://127.0.0.1:${hbPort}/ws`);
      // Suppress automatic pong on client to verify normal data frames alone refresh server liveness
      activeClient.pong = () => true;
      let activeClosed = false;
      activeClient.on('close', () => { activeClosed = true; });
      const tick = setInterval(() => {
        if (!activeClosed) activeClient.send('{"type":"ping"}');
      }, 45);
      await new Promise((r) => setTimeout(r, 260));
      clearInterval(tick);
      assert.equal(activeClosed, false, 'Active client sending data frames must stay alive across >4 heartbeat intervals');

      // Truly silent dead client (no pongs and no data) is terminated after 3 missed intervals
      silentClient = await connectWebSocket(`ws://127.0.0.1:${hbPort}/ws`);
      silentClient.pong = () => true;
      const silentClosedP = new Promise((resolve) => silentClient.once('close', () => resolve(true)));
      const closedInTime = await Promise.race([
        silentClosedP,
        new Promise((resolve) => setTimeout(() => resolve(false), 600)),
      ]);
      assert.equal(closedInTime, true, 'Truly silent dead socket must still be reaped after maxMissedHeartbeats');
    } finally {
      try { activeClient?.close(); } catch {}
      try { silentClient?.close(); } catch {}
      hbWss.closeAll();
      await new Promise((r) => hbSrv.close(r));
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.0.9 two-tier relay presence hide, fg/bg stale-device eviction, hidden disconnect no-flash, WS liveness probe & serverCodeHash', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v109-collab-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const pdfPath = join(paperDir, 'presence_v109.pdf');
  const texPath = join(paperDir, 'presence_v109.tex');
  writeFileSync(texPath, '\\documentclass{article}\n\\begin{document}\nLine A\nLine B\n\\end{document}\n', 'utf-8');
  writeFileSync(pdfPath, '%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n', 'utf-8');

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    dataDir,
    heartbeatMs: 0,
    relayPresenceIdleMs: 180,
    relaySessionTtlMs: 3000,
    relayReaperIntervalMs: 40,
    staleRelayEvictMs: 220,
    staleHiddenRelayEvictMs: 700,
    wsProbeTimeoutMs: 160,
    quiet: true,
  });
  let wsGhost = null;
  let wsAliveSecond = null;
  let wsFresh = null;
  let wsObserver = null;
  try {
    // 1. /healthz exposes current plugin.json version and deterministic serverCodeHash
    const hz = await fetch(`${srv.baseUrl}/healthz`).then((r) => r.json());
    assert.equal(hz.ok, true);
    assert.equal(hz.version, PLUGIN_VERSION);
    assert.match(String(hz.serverCodeHash || ''), /^[0-9a-f]{12}$/);
    assert.equal(hz.serverCodeHash, srv.serverCodeHash);
    assert.equal(hz.serverCodeHash, computeServerCodeHash());

    const room = srv.initialRooms[0];
    const rlyUrl = `${srv.baseUrl}/r/${room.roomId}/api/relay`;
    const rlyHeaders = { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.editor };
    const wsBase = srv.baseUrl.replace(/^http:/, 'ws:');

    // Observer WS to verify zero ghost-flash on hidden relay disconnect
    // Attach message listener immediately after welcome so ws_lite._earlyMessages never buffers historical presence frames
    wsObserver = await connectWebSocket(`${wsBase}/r/${room.roomId}/ws?token=${room.tokens.owner}&user=OwnerObs&tabId=tab_obs&deviceId=dev_obs`);
    await waitForWsMessage(wsObserver, (m) => m.type === 'welcome');
    const observedWhileHiddenDisconnect = [];
    const onObsMsg = (raw) => {
      try { observedWhileHiddenDisconnect.push(JSON.parse(raw)); } catch {}
    };
    wsObserver.on('message', onObsMsg);
    const eng = srv.engines.get(room.roomId);

    // 2. Two-tier relay presence: idle > 180ms hides from presence, session stays alive (< 3000ms) and wakes on poll!
    const c1 = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Sleeper', tabId: 'tab_sleep_1', deviceId: 'dev_sleep', hidden: true }),
    }).then((r) => r.json());
    assert.equal(c1.ok, true);
    assert.equal(eng.listPresence().filter((m) => m.user === 'Sleeper').length, 1);
    assert.ok(eng.listPresence().find((m) => m.user === 'Sleeper').lastActivityAt > 0, 'Presence must include lastActivityAt');

    await new Promise((r) => setTimeout(r, 280));
    assert.equal(eng.listPresence().filter((m) => m.user === 'Sleeper').length, 0, 'Silent relay client must vanish from presence after relayPresenceIdleMs');
    assert.equal(srv.relayClients.has(c1.clientId), true, 'Sleeping relay session must remain resumable within TTL');

    // Disconnecting an already-hidden relay session must NOT flash it back online or emit spurious presence broadcasts
    observedWhileHiddenDisconnect.length = 0;
    await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'disconnect', clientId: c1.clientId, relaySecret: c1.relaySecret }),
    });
    await new Promise((r) => setTimeout(r, 60));
    wsObserver.off('message', onObsMsg);
    const presenceFlashes = observedWhileHiddenDisconnect.filter((m) => m.type === 'presence');
    assert.equal(presenceFlashes.length, 0, 'Disconnecting already-hidden relay session must not ghost-flash presence');

    // Also verify waking a hidden relay session via poll brings it right back online without 404
    const cWake = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Waker', tabId: 'tab_wake_1', deviceId: 'dev_wake', hidden: true }),
    }).then((r) => r.json());
    await new Promise((r) => setTimeout(r, 280));
    assert.equal(eng.listPresence().filter((m) => m.user === 'Waker').length, 0);
    const wake = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'poll', clientId: cWake.clientId, relaySecret: cWake.relaySecret, hidden: false }),
    }).then((r) => r.json());
    assert.equal(wake.ok, true, 'Sleeping relay tab must resume without 404 expired');
    assert.equal(eng.listPresence().filter((m) => m.user === 'Waker').length, 1, 'Woken relay tab must re-appear in presence');
    await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'disconnect', clientId: cWake.clientId, relaySecret: cWake.relaySecret }),
    });

    // 3. Reloading same device with a new tabId:
    //    - evicts stale foreground ghost (`hidden: false`, >220ms)
    //    - keeps healthy background tab (`hidden: true`, <700ms) AND legacy tab (`hidden` omitted, <700ms)
    //    - keeps actively polling foreground tab (<220ms)
    //    (Temporarily keep relayPresenceIdleMs well above test sleep by refreshing or using custom connect timestamps)
    const rFgStale = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Collaborator', tabId: 'tab_fg_stale', deviceId: 'dev_reloader', hidden: false }),
    }).then((r) => r.json());
    const rBgHealthy = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Collaborator', tabId: 'tab_bg_ok', deviceId: 'dev_reloader', hidden: true }),
    }).then((r) => r.json());
    const rLegacy = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Collaborator', tabId: 'tab_legacy', deviceId: 'dev_reloader' }),
    }).then((r) => r.json());
    const rFgLive = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Collaborator', tabId: 'tab_fg_live', deviceId: 'dev_reloader', hidden: false }),
    }).then((r) => r.json());

    // Simulate 320ms elapsed on rFgStale, rBgHealthy, rLegacy (above fg 220ms, below bg 700ms) while keeping presenceHidden=false
    const backdate = Date.now() - 320;
    for (const cid of [rFgStale.clientId, rBgHealthy.clientId, rLegacy.clientId]) {
      const ent = srv.relayClients.get(cid);
      ent.lastSeen = backdate;
      ent.client.lastSeenAt = backdate;
      ent.client.presenceHidden = false;
    }
    const rNew = await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({ action: 'connect', user: 'Collaborator', tabId: 'tab_new_3', deviceId: 'dev_reloader', hidden: false }),
    }).then((r) => r.json());
    assert.equal(rNew.ok, true);
    assert.equal(srv.relayClients.has(rFgStale.clientId), false, 'Stale foreground relay ghost must be evicted immediately');
    assert.equal(srv.relayClients.has(rBgHealthy.clientId), true, 'Healthy background relay tab (<bgThreshold) must NOT be falsely evicted');
    assert.equal(srv.relayClients.has(rLegacy.clientId), true, 'Legacy relay tab without hidden flag (<bgThreshold) must NOT be falsely evicted');
    assert.equal(srv.relayClients.has(rFgLive.clientId), true, 'Actively polling foreground second tab must NOT be falsely evicted');
    assert.equal(srv.relayClients.has(rNew.clientId), true);

    // Verify cursor update bumps lastActivityAt monotonically
    const beforeAct = eng.listPresence().find((m) => m.clientId === rNew.clientId)?.lastActivityAt || 0;
    await new Promise((r) => setTimeout(r, 25));
    await fetch(rlyUrl, {
      method: 'POST',
      headers: rlyHeaders,
      body: JSON.stringify({
        action: 'send',
        clientId: rNew.clientId,
        relaySecret: rNew.relaySecret,
        hidden: false,
        messages: [{ type: 'cursor', file: 'presence_v109.tex', line: 4, col: 1 }],
      }),
    });
    const afterAct = eng.listPresence().find((m) => m.clientId === rNew.clientId)?.lastActivityAt || 0;
    assert.ok(afterAct > beforeAct, 'Cursor update must advance lastActivityAt');

    // Clean up relay tabs before WS probe test
    for (const rObj of [rBgHealthy, rLegacy, rFgLive, rNew]) {
      await fetch(rlyUrl, {
        method: 'POST',
        headers: rlyHeaders,
        body: JSON.stringify({ action: 'disconnect', clientId: rObj.clientId, relaySecret: rObj.relaySecret }),
      });
    }

    // 4. Half-open silent WS ghost from same deviceId is rapidly probed & terminated,
    //    while a live second WS tab responding to pong survives!
    wsGhost = await connectWebSocket(`${wsBase}/r/${room.roomId}/ws?token=${room.tokens.editor}&user=Collaborator&tabId=tab_ws_old&deviceId=dev_ws_same`);
    await waitForWsMessage(wsGhost, (m) => m.type === 'welcome');
    wsGhost.pong = () => true; // Simulate frozen/half-open TCP socket

    wsAliveSecond = await connectWebSocket(`${wsBase}/r/${room.roomId}/ws?token=${room.tokens.editor}&user=Collaborator&tabId=tab_ws_alive&deviceId=dev_ws_same`);
    await waitForWsMessage(wsAliveSecond, (m) => m.type === 'welcome');
    let aliveSecondClosed = false;
    wsAliveSecond.on('close', () => { aliveSecondClosed = true; });

    const ghostClosedP = new Promise((resolve) => wsGhost.once('close', () => resolve(true)));

    wsFresh = await connectWebSocket(`${wsBase}/r/${room.roomId}/ws?token=${room.tokens.editor}&user=Collaborator&tabId=tab_ws_new&deviceId=dev_ws_same`);
    await waitForWsMessage(wsFresh, (m) => m.type === 'welcome');

    const ghostReapedFast = await Promise.race([
      ghostClosedP,
      new Promise((resolve) => setTimeout(() => resolve(false), 600)),
    ]);
    assert.equal(ghostReapedFast, true, 'Silent dead WS from same deviceId must be reaped rapidly by liveness probe');
    await new Promise((r) => setTimeout(r, 80));
    assert.equal(aliveSecondClosed, false, 'Live second WS tab responding to pong must survive liveness probe');
    const finalTabs = Array.from(eng.clients.values()).filter((c) => !c.presenceHidden).map((c) => c.tabId);
    assert.equal(finalTabs.includes('tab_ws_old'), false, 'Evicted WS ghost must be removed from presence');
    assert.equal(finalTabs.includes('tab_ws_alive'), true, 'Live second WS tab must stay in presence');
    assert.equal(finalTabs.includes('tab_ws_new'), true);
    assert.ok(eng.listPresence().every((m) => m.tabId === undefined), 'Public listPresence() must not expose raw tabId');
  } finally {
    try { wsGhost?.close(); } catch {}
    try { wsAliveSecond?.close(); } catch {}
    try { wsFresh?.close(); } catch {}
    try { wsObserver?.close(); } catch {}
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.1.0 security & stability: malformed URI 400 (H5), relay session hijack & cross-role eviction defense (H6), admin flush (M10), CompileScheduler while loop (L5)', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v110-sec-'));
  const paperDir = join(tmp, 'paper');
  const dataDir = join(tmp, 'data');
  mkdirSync(paperDir, { recursive: true });
  const { pdfPath, texPath } = makeMinimalTexAndPdf(paperDir);

  const srv = await startCollabServer({
    host: '127.0.0.1',
    port: 0,
    pdfPath,
    roomId: 'sec-v110',
    dataDir,
    heartbeatMs: 0,
    quiet: true,
  });

  try {
    const room = srv.initialRooms[0];
    const base = srv.baseUrl;
    const rlyUrl = `${base}/r/${room.roomId}/api/relay`;
    const ownerHeaders = { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.owner };
    const viewerHeaders = { 'Content-Type': 'application/json', 'X-Collab-Token': room.tokens.viewer };

    // 1. H5: Malformed percent-encoding must return HTTP 400 and never crash the server
    const badRoomResp = await fetch(`${base}/r/%ZZ/`);
    assert.equal(badRoomResp.status, 400);
    const badDelResp = await fetch(`${base}/api/rooms/%ZZ`, {
      method: 'DELETE',
      headers: { 'X-Admin-Token': srv.adminToken },
    });
    assert.equal(badDelResp.status, 400);
    const healthAfter = await fetch(`${base}/healthz`).then((r) => r.json());
    assert.equal(healthAfter.ok, true);
    assert.equal(healthAfter.version, PLUGIN_VERSION);

    // 2. H6: Relay session secret & role ownership verification
    const ownerConn = await fetch(rlyUrl, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({ action: 'connect', user: 'OwnerA', tabId: 'secret_owner_tab', deviceId: 'dev_owner' }),
    }).then((r) => r.json());
    assert.equal(ownerConn.ok, true);
    assert.ok(ownerConn.relaySecret && ownerConn.relaySecret.length >= 16);

    const eng = srv.engines.get(room.roomId);
    const pres = eng.listPresence();
    assert.equal(pres.length, 1);
    assert.equal(pres[0].tabId, undefined, 'listPresence() must omit tabId');
    assert.equal(pres[0].relaySecret, undefined, 'listPresence() must never expose relaySecret');

    // Viewer attempting to poll/send/disconnect owner's clientId without secret -> 403
    const hijackPoll = await fetch(rlyUrl, {
      method: 'POST',
      headers: viewerHeaders,
      body: JSON.stringify({ action: 'poll', clientId: ownerConn.clientId }),
    });
    assert.equal(hijackPoll.status, 403);

    // Even if viewer knew relaySecret, role mismatch (viewer != owner) -> 403
    const crossRoleSend = await fetch(rlyUrl, {
      method: 'POST',
      headers: viewerHeaders,
      body: JSON.stringify({
        action: 'send',
        clientId: ownerConn.clientId,
        relaySecret: ownerConn.relaySecret,
        messages: [{ type: 'cursor', file: 'sec_v110.tex', line: 1, col: 1 }],
      }),
    });
    assert.equal(crossRoleSend.status, 403);

    // Same-role request with wrong relaySecret -> 403
    const badSecretDisc = await fetch(rlyUrl, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({ action: 'disconnect', clientId: ownerConn.clientId, relaySecret: 'wrong_secret' }),
    });
    assert.equal(badSecretDisc.status, 403);
    assert.equal(srv.relayClients.has(ownerConn.clientId), true, 'Owner relay must survive failed hijack attempts');

    // 3. H6: Cross-host/cross-role tabId collision must NOT evict owner
    const ownerClient = eng.clients.get(ownerConn.clientId);
    ownerClient.hostKey = 'host-owner-lan';
    const evictedCrossHost = eng.evictClientsByTabId('secret_owner_tab', '', { hostKey: 'host-attacker-lan', role: 'viewer' });
    assert.equal(evictedCrossHost.length, 0, 'Cross-host viewer must not evict owner by tabId');
    assert.equal(eng.clients.has(ownerConn.clientId), true);

    // 4. M10: POST /api/admin/flush requires X-Admin-Token and flushes dirty OT doc immediately
    const unauthFlush = await fetch(`${base}/api/admin/flush`, { method: 'POST' });
    assert.equal(unauthFlush.status, 403);
    const doc = eng.openDoc('paper.tex');
    const op = computeMinimalOp(doc.content, `${doc.content}\n% v110-flushed\n`);
    eng.applyClientOp('paper.tex', doc.rev, op, { clientId: ownerConn.clientId, user: 'OwnerA' });
    const okFlush = await fetch(`${base}/api/admin/flush`, {
      method: 'POST',
      headers: { 'X-Admin-Token': srv.adminToken },
    });
    assert.equal(okFlush.status, 200);
    const flushBody = await okFlush.json();
    assert.equal(flushBody.ok, true);
    assert.ok(readFileSync(texPath, 'utf-8').includes('% v110-flushed'), 'Admin flush must persist dirty OT doc to disk');

    // Clean owner disconnect with valid secret succeeds
    const goodDisc = await fetch(rlyUrl, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({ action: 'disconnect', clientId: ownerConn.clientId, relaySecret: ownerConn.relaySecret }),
    });
    assert.equal(goodDisc.status, 200);

    // 5. L5: CompileScheduler strictly respects maxConcurrent=1 under burst contention
    const sched = new CompileScheduler({ maxConcurrent: 1 });
    let curRunning = 0;
    let peakRunning = 0;
    const tasks = ['u1', 'u2', 'u3', 'u4'].map((u) => sched.schedule('r1', u, async () => {
      curRunning += 1;
      peakRunning = Math.max(peakRunning, curRunning);
      await new Promise((r) => setTimeout(r, 25));
      curRunning -= 1;
      return { ok: true, user: u };
    }));
    const results = await Promise.all(tasks);
    assert.equal(results.every((r) => r.ok), true);
    assert.equal(peakRunning, 1, 'CompileScheduler must never exceed maxConcurrent=1');
  } finally {
    await srv.close();
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.1.1 security & resilience: RBAC open_browser/diff/venue confinement, ext/BOM/case OT guards, ws_lite RFC6455, sandbox stale-pdf, relay overflow & sidecar DNS-rebinding', async () => {
  const tmp = mkdtempSync(join(tmpdir(), 'cm-v111-'));
  try {
    const paperDir = join(tmp, 'paper');
    mkdirSync(paperDir, { recursive: true });
    const pdfPath = join(paperDir, 'paper.pdf');
    const texPath = join(paperDir, 'paper.tex');
    writeFileSync(pdfPath, '%PDF-1.4\n% minimal\n', 'utf-8');
    // Write with UTF-8 BOM to verify BOM stripping (MED #11)
    writeFileSync(texPath, '\uFEFF\\documentclass{article}\n\\begin{document}\nLine A\nLine B\n\\end{document}\n', 'utf-8');

    const reg = new RoomRegistry(join(tmp, 'data'));
    const room = reg.createOrGetRoom({ pdfPath, roomId: 'v111' });

    // 1. HIGH #3 & #9: open_browser stripped on open_paper; venue_refs confined to paperDir
    const opScope = authorizeAndScopeToolCall(room, 'viewer', 'open_paper', { open_browser: true });
    assert.equal(opScope.ok, true);
    assert.equal(opScope.scopedArgs.open_browser, undefined, 'open_browser must be stripped in collab rooms');
    const vrScope = authorizeAndScopeToolCall(room, 'viewer', 'app_get_venue_refs', {});
    assert.equal(vrScope.ok, true);
    assert.equal(vrScope.scopedArgs._restrict_to_paper_dir, true);
    const vrsScope = authorizeAndScopeToolCall(room, 'editor', 'app_save_venue_refs', { target_venue: 'ICML' });
    assert.equal(vrsScope.ok, true);
    assert.equal(vrsScope.scopedArgs._restrict_to_paper_dir, true);

    // 2. HIGH #8: resolveSafeRelPath blocks non-manuscript extensions, locks, companions, hidden dirs
    const eng = new RoomCollabEngine({ roomId: 'v111', paperDir, pdfPath });
    for (const badRel of ['paper.locks.json', 'paper_zh.json', '.env', 'script.sh', '.venv/a.tex', 'node_modules/a.tex']) {
      assert.throws(() => eng.resolveSafeRelPath(badRel), `Must reject ${badRel}`);
    }

    // 3. MED #11 (BOM strip + rapid external edit) & MED #9 (case-insensitive map on win32/darwin)
    const doc = eng.openDoc('paper.tex');
    assert.equal(doc.content.startsWith('\uFEFF'), false, 'UTF-8 BOM must be stripped on openDoc');
    if (process.platform === 'win32' || process.platform === 'darwin') {
      const sameDoc = eng.openDoc('PAPER.tex');
      assert.strictEqual(sameDoc, doc, 'Case variants must map to the same doc on case-insensitive FS');
    }
    // Equal-length rapid external disk edit must be detected immediately
    writeFileSync(texPath, '\\documentclass{article}\n\\begin{document}\nLine X\nLine B\n\\end{document}\n', 'utf-8');
    const refreshed = eng.openDoc('paper.tex');
    assert.ok(refreshed.content.includes('Line X'), 'Equal-length rapid external disk edit must be detected');
    assert.equal(refreshed.rev, 1);

    // 4. MED #13: commitDraft with mergedContent and omitted expectedRev must NOT silently clobber concurrent live OT
    const rev1Content = refreshed.content;
    eng.saveDraft('Alice', 'paper.tex', rev1Content.replace('Line X', 'Alice Draft'));
    // Bob pushes a live OT edit while Alice holds draft -> rev 2
    const bobOp = computeMinimalOp(rev1Content, rev1Content.replace('Line X', 'Bob Live Edit'));
    const bobRes = eng.applyClientOp('paper.tex', refreshed.rev, bobOp, { clientId: 'bob1', user: 'Bob' });
    assert.equal(bobRes.ok, true);
    assert.equal(refreshed.rev, 2);
    // Alice submits mergedContent WITHOUT expectedRev -> must merge/conflict against baseRev (1), NOT silently overwrite Bob!
    const noExpRes = eng.commitDraft('Alice', 'paper.tex', {
      mergedContent: rev1Content.replace('Line X', 'Alice Unchecked Overwrite'),
      user: 'Alice',
    });
    assert.equal(noExpRes.ok, false, 'Omitted expectedRev with stale draft base must reject conflict instead of clobbering Bob');
    assert.equal(noExpRes.hasConflicts, true);
    assert.ok(refreshed.content.includes('Bob Live Edit'), 'Bob live edit must remain intact');

    // 5. LOW #15: Cross-host same-role deviceId spoof must NOT evict victim
    eng.addClient({ clientId: 'victim', user: 'Alice', role: 'editor', ws: { send() {}, close() {} }, deviceId: 'dev_shared', hostKey: 'net_victim' });
    const fakeRelayMap = new Map([['victim', { lastSeen: Date.now() - 60000, hidden: false }]]);
    const spoofRes = eng.evictStaleClientsOnReconnect({
      deviceId: 'dev_shared',
      hostKey: 'net_attacker',
      role: 'editor',
      staleRelayMs: 1000,
      relayLookup: fakeRelayMap,
    });
    assert.equal(spoofRes.evictedIds.length, 0, 'Different hostKey must not evict client by spoofed deviceId');
    assert.equal(eng.clients.has('victim'), true);

    // 6. HIGH #12: syncWorkspaceIncremental replaces equal-length discarded draft overlay in buildDir
    const buildDir = join(tmp, 'build');
    const draftOverlay = new Map([['paper.tex', refreshed.content.replace('Line B', 'Line Z')]]);
    syncWorkspaceIncremental(paperDir, buildDir, 'paper', draftOverlay);
    assert.ok(readFileSync(join(buildDir, 'paper.tex'), 'utf-8').includes('Line Z'));
    // Now discard draft (empty overlay) — same byte length, buildDir mtime >= src mtime -> must still restore Line B!
    syncWorkspaceIncremental(paperDir, buildDir, 'paper', new Map());
    assert.ok(readFileSync(join(buildDir, 'paper.tex'), 'utf-8').includes('Line B'), 'Discarded equal-length draft must be overwritten by shared source');

    // 7. HIGH #12: sandbox_compiler must NOT return ok:true on failing compiler with pre-existing stale PDF & log
    const staleDir = join(tmp, 'stale_build');
    mkdirSync(staleDir, { recursive: true });
    writeFileSync(join(staleDir, 'paper.tex'), '\\documentclass{article}\\begin{document}Hi\\end{document}\n', 'utf-8');
    writeFileSync(join(staleDir, 'paper.pdf'), '%PDF-1.4\n% stale\n', 'utf-8');
    writeFileSync(join(staleDir, 'paper.log'), 'Output written on paper.pdf (1 page).\n', 'utf-8');
    const badDocker = await compileSharedInSandbox({
      paperDir: staleDir,
      rootTexName: 'paper.tex',
      engine: 'pdflatex',
      sandboxMode: 'docker',
      dockerImage: 'nonexistent-chengmen-image-for-test:0',
      timeoutMs: 5000,
    });
    assert.equal(badDocker.ok, false, 'Failing sandbox build must not report ok:true from stale PDF/log');

    // 8. HIGH #10: ws_lite RFC 6455 control frame & UTF-8 close reason validation
    const wsSrv = createServer();
    let lastCloseCode = null;
    attachWebSocketServer(wsSrv, {
      heartbeatMs: 0,
      onUpgrade: () => ({ ok: true, context: {} }),
      onConnection: (ws) => {
        ws.on('close', (code) => { lastCloseCode = code; });
      },
    });
    await new Promise((r) => wsSrv.listen(0, '127.0.0.1', r));
    const wsPort = wsSrv.address().port;
    try {
      const cli = await connectWebSocket(`ws://127.0.0.1:${wsPort}/`);
      // Send fragmented ping control frame (fin=0, opcode=0x9, masked, 0-byte payload) -> server MUST close 1002
      const badPing = Buffer.from([0x09, 0x80, 0x01, 0x02, 0x03, 0x04]);
      const closedP = new Promise((r) => cli.once('close', (code) => r(code)));
      cli.socket.write(badPing);
      const cliCode = await closedP;
      assert.equal(cliCode, 1002, 'Fragmented control frame must trigger RFC 6455 protocol error 1002');
      assert.equal(lastCloseCode, 1002);

      // CJK close reason > 123 UTF-8 bytes must truncate safely without corrupting frame
      const cli2 = await connectWebSocket(`ws://127.0.0.1:${wsPort}/`);
      const longCjk = '协同连接测试关闭原因'.repeat(10); // 300 UTF-8 bytes
      const closed2 = new Promise((r) => cli2.once('close', (code, reason) => r({ code, reason })));
      cli2.close(1000, longCjk);
      const res2 = await closed2;
      assert.equal(res2.code, 1000);
    } finally {
      await new Promise((r) => wsSrv.close(r));
    }

    // 9. CRIT #1 & HIGH #3: Sidecar server.mjs DNS rebinding guard, fail-closed auth & graceful worker retire
    const scSrc = readFileSync(new URL('../sidecars/paper_viewer/server.mjs', import.meta.url), 'utf-8');
    assert.ok(scSrc.includes('isValidLoopbackHost'), 'Sidecar must enforce Host header loopback validation');
    assert.ok(scSrc.includes('isSidecarOriginAllowed'), 'Sidecar must enforce fail-closed Origin/Token auth');
    assert.ok(scSrc.includes('retirePythonWorker'), 'Sidecar must gracefully retire Python workers via stdin EOF');
    assert.ok(scSrc.includes('_orphanedIds'), 'Sidecar must track timed-out RPC IDs in a Set');
    assert.ok(scSrc.includes('415'), 'Sidecar must enforce application/json Content-Type on /_sidecar/*');

    // 10. HIGH #14 (Gate 1 fix): syncPostSaveToEngine MUST consume app_save_tex disk write into lastDisk*
    //     so engine.flushDoc() never double-merges, injects spurious conflicts, or wipes concurrent OT edits.
    {
      const otDir = join(tmp, 'sync_post_save');
      mkdirSync(otDir, { recursive: true });
      const bMsgs = [];
      const engOt = new RoomCollabEngine({ roomId: 'ot_sync', paperDir: otDir, pdfPath: join(otDir, 'm.pdf') });
      engOt.addClient({
        clientId: 'watcher',
        user: 'Watcher',
        role: 'editor',
        ws: { send(m) { bMsgs.push(typeof m === 'string' ? JSON.parse(m) : m); }, close() {} },
      });

      // Case A: Bob's concurrent OT flushed to disk BEFORE Alice's stale app_save_tex wrote baseText
      const fA = join(otDir, 'case_a.tex');
      writeFileSync(fA, 'Line 1\nLine 2\n', 'utf-8');
      const dA = engOt.openDoc('case_a.tex');
      const preRevA = dA.rev;
      const preContentA = dA.content;
      const opBobA = computeMinimalOp(preContentA, 'Line 1\nLine 2 Bob\n');
      engOt.applyClientOp('case_a.tex', preRevA, opBobA, { clientId: 'bob', user: 'Bob' });
      engOt.flushDoc('case_a.tex');
      // Alice's stale save overwrites disk with baseText
      writeFileSync(fA, preContentA, 'utf-8');
      const resA = syncPostSaveToEngine(engOt, 'case_a.tex', {
        user: 'Alice',
        preSaveRev: preRevA,
        preSaveContent: preContentA,
      });
      assert.equal(resA.preservedConcurrentOt, true);
      assert.equal(engOt.getDoc('case_a.tex').content, 'Line 1\nLine 2 Bob\n', 'Bob OT must NOT be wiped by stale save');
      assert.equal(readFileSync(fA, 'utf-8'), 'Line 1\nLine 2 Bob\n');

      // Case B: Non-overlapping edits — Alice saves Line 1 while Bob edits Line 2 via OT and flushes first
      const fB = join(otDir, 'case_b.tex');
      writeFileSync(fB, 'Line 1\nLine 2\n', 'utf-8');
      const dB = engOt.openDoc('case_b.tex');
      const preRevB = dB.rev;
      const preContentB = dB.content;
      const opBobB = computeMinimalOp(preContentB, 'Line 1\nLine 2 Bob\n');
      engOt.applyClientOp('case_b.tex', preRevB, opBobB, { clientId: 'bob', user: 'Bob' });
      engOt.flushDoc('case_b.tex');
      writeFileSync(fB, 'Line 1 Alice\nLine 2\n', 'utf-8');
      bMsgs.length = 0;
      const resB = syncPostSaveToEngine(engOt, 'case_b.tex', {
        user: 'Alice',
        preSaveRev: preRevB,
        preSaveContent: preContentB,
      });
      assert.equal(resB.preservedConcurrentOt, true);
      assert.equal(engOt.getDoc('case_b.tex').content, 'Line 1 Alice\nLine 2 Bob\n', 'Clean non-overlapping merge must have ZERO spurious conflict markers');
      assert.equal(readFileSync(fB, 'utf-8'), 'Line 1 Alice\nLine 2 Bob\n');
      assert.equal(bMsgs.filter((m) => m.type === 'doc_sync').length, 1, 'Must emit exactly 1 doc_sync');

      // Case C: Overlapping edits — Alice & Bob edit same line (Bob unflushed) -> single conflict block, NOT nested
      const fC = join(otDir, 'case_c.tex');
      writeFileSync(fC, 'Alpha\nBeta\n', 'utf-8');
      const dC = engOt.openDoc('case_c.tex');
      const preRevC = dC.rev;
      const preContentC = dC.content;
      const opBobC = computeMinimalOp(preContentC, 'Alpha Bob\nBeta\n');
      engOt.applyClientOp('case_c.tex', preRevC, opBobC, { clientId: 'bob', user: 'Bob' });
      writeFileSync(fC, 'Alpha Alice\nBeta\n', 'utf-8');
      bMsgs.length = 0;
      syncPostSaveToEngine(engOt, 'case_c.tex', {
        user: 'Alice',
        preSaveRev: preRevC,
        preSaveContent: preContentC,
      });
      const finalC = readFileSync(fC, 'utf-8');
      assert.equal((finalC.match(/<<<<<<</g) || []).length, 1, `Must have single conflict marker, not nested:\n${finalC}`);
      assert.equal(bMsgs.filter((m) => m.type === 'doc_sync').length, 1, 'Must emit exactly 1 doc_sync for overlapping merge');
      engOt.flushAll();
    }

    // 11. MED #12: Relay queue coalesces presence and emits resync_required on op overflow
    const srv = await startCollabServer({
      host: '127.0.0.1',
      port: 0,
      pdfPath,
      roomId: 'rly_v111',
      dataDir: join(tmp, 'srv_data'),
      quiet: true,
    });
    try {
      const rlyUrl = `${srv.baseUrl}/r/rly_v111/api/relay`;
      const rObj = srv.registry.getRoom('rly_v111');
      const hdrs = { 'Content-Type': 'application/json', 'X-Collab-Token': rObj.tokens.editor };
      const cResp = await fetch(rlyUrl, {
        method: 'POST',
        headers: hdrs,
        body: JSON.stringify({ action: 'connect', user: 'FloodVictim', tabId: 'tv1' }),
      });
      const cJson = await cResp.json();
      assert.equal(cJson.ok, true);
      const rEntry = srv.relayClients.get(cJson.clientId);
      assert.ok(rEntry);
      // Push 50 presence updates -> must coalesce to 1
      for (let i = 0; i < 50; i++) rEntry.ws.send({ type: 'presence', members: [{ n: i }] });
      assert.equal(rEntry.queue.filter((m) => m.type === 'presence').length, 1);
      // Overflow queue with >520 ops -> must emit resync_required
      for (let i = 0; i < 530; i++) rEntry.ws.send({ type: 'op', file: 'paper.tex', rev: i + 1, op: [1] });
      assert.ok(rEntry.queue.some((m) => m.type === 'resync_required' && m.file === 'paper.tex'), 'Overflowed relay queue must emit resync_required');
    } finally {
      await srv.close();
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('v1.1.2 sidecar live HTTP: Antigravity gateway/plugin Host & Origin compatibility + DNS-rebinding defense', async () => {
  const sidecarPath = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'sidecars', 'paper_viewer', 'server.mjs');
  const tmp = mkdtempSync(join(tmpdir(), 'chengmen_sidecar_v112_'));

  const reservePort = async () => {
    const probeSrv = createServer();
    try {
      await new Promise((r) => probeSrv.listen(0, '127.0.0.1', r));
      return probeSrv.address().port;
    } finally {
      await new Promise((r) => probeSrv.close(r));
    }
  };

  const stopChildCleanly = async (child) => {
    if (!child || child.exitCode !== null) return;
    const exitP = once(child, 'exit').catch(() => {});
    try { child.kill(); } catch {}
    await Promise.race([exitP, new Promise((r) => setTimeout(r, 2500))]);
    if (child.exitCode === null) {
      try { child.kill('SIGKILL'); } catch {}
      await Promise.race([exitP, new Promise((r) => setTimeout(r, 1000))]);
    }
  };

  const rawReq = (port, method, path, headers = {}, bodyStr = null, { setHost = true } = {}) => new Promise((resolveReq, rejectReq) => {
    const req = httpRequest(
      { host: '127.0.0.1', port, method, path, headers, agent: false, setHost, timeout: 5000 },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => resolveReq({ status: res.statusCode, body: Buffer.concat(chunks).toString('utf-8') }));
      },
    );
    req.on('timeout', () => req.destroy(new Error('HTTP request timed out')));
    req.on('error', rejectReq);
    if (bodyStr !== null) req.write(bodyStr);
    req.end();
  });

  const waitReady = async (port) => {
    for (let i = 0; i < 40; i++) {
      try {
        const r = await rawReq(port, 'GET', '/healthz', { Host: `127.0.0.1:${port}` });
        if (r.status === 200) return true;
      } catch {}
      await new Promise((r) => setTimeout(r, 100));
    }
    return false;
  };

  let child1 = null;
  let child2 = null;
  try {
    // --- Sub-case A: UI_TOKEN configured (normal Antigravity host) ---
    const scPort = await reservePort();
    const altPort = scPort > 60000 ? scPort - 111 : scPort + 111;
    const uiTok = 'v112_test_ui_token_secret';
    child1 = spawn(process.execPath, [sidecarPath], {
      env: {
        ...process.env,
        ANTIGRAVITY_SIDECAR_WEB_PORT: String(scPort),
        ANTIGRAVITY_SIDECAR_UI_TOKEN: uiTok,
        PLUGIN_DATA: join(tmp, 'data1'),
      },
      stdio: 'ignore',
    });
    assert.equal(await waitReady(scPort), true, 'Sidecar server (with UI_TOKEN) failed to start');

    // 1. Antigravity gateway proxy with different loopback port, plugin:// host, *.localhost & remote host w/ UI_TOKEN
    for (const h of [
      `127.0.0.1:${altPort}`,
      `localhost:${altPort}`,
      `[::1]:${altPort}`,
      `[::ffff:127.0.0.1]:${altPort}`,
      'chengmen-paper-viewer',
      'chengmen-paper-viewer.paper_viewer',
      `chengmen-paper-viewer.localhost:${altPort}`,
      'paper_viewer.chengmen-paper-viewer',
    ]) {
      const r = await rawReq(scPort, 'GET', '/healthz', { Host: h });
      assert.equal(r.status, 200, `Expected 200 for Antigravity/loopback Host=${h}, got ${r.status}: ${r.body}`);
    }
    const rRemoteTok = await rawReq(scPort, 'GET', `/healthz?token=${uiTok}`, { Host: 'remote-ide.example.com' });
    assert.equal(rRemoteTok.status, 200, 'Authenticated remote Antigravity gateway must be allowed');

    // 2. Missing, malformed & DNS-rebinding Host headers WITHOUT valid token MUST be rejected
    const rNoHost = await rawReq(scPort, 'GET', '/healthz', {}, null, { setHost: false });
    assert.ok(rNoHost.status === 400 || rNoHost.status === 403, `Missing Host must be rejected (got ${rNoHost.status})`);
    for (const badHost of [
      '   ',
      `evil.com:${scPort}`,
      `chengmen-paper-viewer.evil.com:${scPort}`,
      `127.0.0.1.nip.io:${scPort}`,
      `localhost.attacker.org:${scPort}`,
      '127.0.0.1@evil.com',
      '127.0.0.1:99999',
      '127.0.0.1:0',
      `::1:${scPort}`,
      `[localhost]:${scPort}`,
      `.localhost:${scPort}`,
      `evil.local:${scPort}`,
      `attacker:${scPort}`,
    ]) {
      const r = await rawReq(scPort, 'GET', '/healthz', { Host: badHost }, null, { setHost: false });
      assert.equal(r.status, 403, `Bad/DNS-rebinding Host=${JSON.stringify(badHost)} must be blocked with 403 (got ${r.status})`);
    }

    // 3. Static /preload.js loads even behind a remote gateway Host
    const rPreload = await rawReq(scPort, 'GET', '/preload.js', { Host: 'remote-ide.example.com' });
    assert.equal(rPreload.status, 200);

    // 4. POST /_sidecar/* accepts plugin://, gateway loopback port, IPv6-mapped loopback & SafeContentFrame Origin: null with UI_TOKEN
    for (const orig of [
      'plugin://chengmen-paper-viewer',
      `http://127.0.0.1:${altPort}`,
      `http://[::ffff:127.0.0.1]:${altPort}`,
      'null',
    ]) {
      const r = await rawReq(
        scPort,
        'POST',
        '/_sidecar/get-conversation-metadata',
        {
          Host: `127.0.0.1:${altPort}`,
          Origin: orig,
          'Content-Type': 'application/json',
          'X-Sidecar-Token': uiTok,
        },
        '{}',
      );
      assert.equal(r.status, 400, `Expected 400 (passed auth, missing conversationId) for Origin=${orig}, got ${r.status}: ${r.body}`);
    }

    // Real Chromium SafeContentFrame sends Origin: null + Sec-Fetch-Site: cross-site + X-Sidecar-Token
    const rSafeFrame = await rawReq(
      scPort,
      'POST',
      '/_sidecar/get-conversation-metadata',
      {
        Host: `127.0.0.1:${altPort}`,
        Origin: 'null',
        'Sec-Fetch-Site': 'cross-site',
        'Content-Type': 'application/json',
        'X-Sidecar-Token': uiTok,
      },
      '{}',
    );
    assert.equal(rSafeFrame.status, 400, 'Authenticated SafeContentFrame (Origin: null + cross-site + token) must pass auth');

    const rSafeFrameNoTok = await rawReq(
      scPort,
      'POST',
      '/_sidecar/get-conversation-metadata',
      {
        Host: `127.0.0.1:${altPort}`,
        Origin: 'null',
        'Sec-Fetch-Site': 'cross-site',
        'Content-Type': 'application/json',
      },
      '{}',
    );
    assert.equal(rSafeFrameNoTok.status, 401, 'Unauthenticated Origin: null + cross-site must be rejected');

    // 5. Sec-Fetch-Site: cross-site on HTTP origin, bare plugin://, cross-origin w/o token -> 401; non-JSON -> 415
    const rCrossSite = await rawReq(
      scPort,
      'POST',
      '/_sidecar/get-conversation-metadata',
      {
        Host: `127.0.0.1:${scPort}`,
        Origin: `http://127.0.0.1:${altPort}`,
        'Sec-Fetch-Site': 'cross-site',
        'Content-Type': 'application/json',
        'X-Sidecar-Token': uiTok,
      },
      '{}',
    );
    assert.equal(rCrossSite.status, 401, 'Sec-Fetch-Site: cross-site must be rejected on HTTP origins');

    const rBareScheme = await rawReq(
      scPort,
      'POST',
      '/_sidecar/get-conversation-metadata',
      {
        Host: `127.0.0.1:${scPort}`,
        Origin: 'plugin://',
        'Content-Type': 'application/json',
      },
      '{}',
    );
    assert.equal(rBareScheme.status, 401, 'Bare plugin:// without host must be rejected');

    const rBadAuth = await rawReq(
      scPort,
      'POST',
      '/_sidecar/get-conversation-metadata',
      { Host: `127.0.0.1:${scPort}`, Origin: 'https://evil.com', 'Content-Type': 'application/json' },
      '{}',
    );
    assert.equal(rBadAuth.status, 401);

    const rBadCt = await rawReq(
      scPort,
      'POST',
      '/_sidecar/get-conversation-metadata',
      { Host: `127.0.0.1:${scPort}`, Origin: 'plugin://chengmen-paper-viewer', 'Content-Type': 'text/plain', 'X-Sidecar-Token': uiTok },
      '{}',
    );
    assert.equal(rBadCt.status, 415);

    await stopChildCleanly(child1);
    child1 = null;

    // --- Sub-case B: UI_TOKEN unset -> headerless & Origin: null MUST fail closed (401) ---
    const scPort2 = await reservePort();
    const altPort2 = scPort2 > 60000 ? scPort2 - 111 : scPort2 + 111;
    const envNoTok = { ...process.env, ANTIGRAVITY_SIDECAR_WEB_PORT: String(scPort2), PLUGIN_DATA: join(tmp, 'data2') };
    delete envNoTok.ANTIGRAVITY_SIDECAR_UI_TOKEN;
    delete envNoTok.ANTIGRAVITY_SIDECAR_AUTH_TOKEN;
    delete envNoTok.ANTIGRAVITY_SIDECAR_WEB_TOKEN;
    child2 = spawn(process.execPath, [sidecarPath], { env: envNoTok, stdio: 'ignore' });
    assert.equal(await waitReady(scPort2), true, 'Sidecar server (without UI_TOKEN) failed to start');

    const rHeaderless = await rawReq(
      scPort2,
      'POST',
      '/_sidecar/get-conversation-metadata',
      { Host: `127.0.0.1:${scPort2}`, 'Content-Type': 'application/json' },
      '{}',
    );
    assert.equal(rHeaderless.status, 401, 'Headerless POST /_sidecar/* without UI_TOKEN must fail closed');

    const rNullNoTok = await rawReq(
      scPort2,
      'POST',
      '/_sidecar/get-conversation-metadata',
      { Host: `127.0.0.1:${scPort2}`, Origin: 'null', 'Content-Type': 'application/json' },
      '{}',
    );
    assert.equal(rNullNoTok.status, 401, 'Origin: null without UI_TOKEN must fail closed');

    const rSameLoop = await rawReq(
      scPort2,
      'POST',
      '/_sidecar/get-conversation-metadata',
      { Host: `127.0.0.1:${scPort2}`, Origin: `http://127.0.0.1:${altPort2}`, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json' },
      '{}',
    );
    assert.equal(rSameLoop.status, 400, 'Same-origin loopback without UI_TOKEN should pass auth and reach endpoint validation');
  } finally {
    await stopChildCleanly(child1);
    await stopChildCleanly(child2);
    rmSync(tmp, { recursive: true, force: true });
  }
});

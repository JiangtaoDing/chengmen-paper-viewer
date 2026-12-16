(function () {
  const MAX_CONCURRENT_TOOL_CALLS = 3;
  const MAX_CONCURRENT_RELAY_CALLS = 2;
  const RPC_TOKEN = window.__CHENGMEN_RPC_TOKEN__ || '';

  function stripUndefinedDeep(val) {
    if (Array.isArray(val)) {
      return val.map((item) => (item && typeof item === 'object' ? stripUndefinedDeep(item) : item));
    }
    if (!val || typeof val !== 'object') return val;
    const out = {};
    for (const [k, v] of Object.entries(val)) {
      if (v === undefined) continue;
      out[k] = v && typeof v === 'object' ? stripUndefinedDeep(v) : v;
    }
    return out;
  }

  function makeAbortError() {
    try {
      return new DOMException('Aborted', 'AbortError');
    } catch (_) {
      const err = new Error('Aborted');
      err.name = 'AbortError';
      return err;
    }
  }

  function extractTextFromContent(content) {
    if (!Array.isArray(content)) return '';
    return content
      .filter((b) => b && b.type === 'text' && typeof b.text === 'string')
      .map((b) => b.text)
      .join('\n')
      .trim();
  }

  function unwrapToolResult(res) {
    if (!res || typeof res !== 'object') return res;
    if (res.isError) {
      const msg = extractTextFromContent(res.content) || 'Tool returned an error';
      const err = new Error(msg);
      err.isToolError = true;
      err.rawResult = res;
      throw err;
    }
    if (res.structuredContent !== undefined) {
      return res.structuredContent;
    }
    const txt = extractTextFromContent(res.content);
    if (txt) {
      try {
        return JSON.parse(txt);
      } catch (_) {
        return { text: txt };
      }
    }
    return res;
  }

  const toolInputListeners = new Set();
  const toolResultListeners = new Set();
  const toolCancelledListeners = new Set();
  const hostContextListeners = new Set();

  let lastToolResult = null;
  let lastSyncedPdf = '';
  let lastSyncedOpenedAt = '';
  let lastSyncedExplicitZh = '';
  let myWorkspaceUris = [];
  let activeCalls = 0;
  let activeRelayCalls = 0;
  let nextSeq = 0;
  const pendingQueue = [];
  const relayPendingQueue = [];

  function isCollabRelayControlCall(name, args) {
    if (name !== 'app_collab_proxy' || !args || typeof args !== 'object') return false;
    const u = String(args.url || '');
    return /\/api\/relay(?:\?|$)/i.test(u);
  }

  function normalizeFsPath(raw) {
    let s = String(raw || '').trim();
    if (!s) return '';
    if (/^file:\/\//i.test(s)) {
      s = s.replace(/^file:\/\//i, '');
      try { s = decodeURIComponent(s); } catch (_) {}
    }
    s = s.replace(/\\/g, '/').replace(/\/+$/, '');
    if (/^\/[a-zA-Z]:\//.test(s)) s = s.slice(1);
    return s.toLowerCase();
  }

  function pathBelongsToWorkspace(pdfPath, wsUris) {
    if (!Array.isArray(wsUris) || wsUris.length === 0) return true;
    const normPdf = normalizeFsPath(pdfPath);
    if (!normPdf) return false;
    for (const u of wsUris) {
      const normWs = normalizeFsPath(u);
      if (!normWs) continue;
      if (normPdf === normWs || normPdf.startsWith(normWs + '/')) return true;
    }
    return false;
  }

  function findRecentEntryForPdf(recentList, pdfPath) {
    const target = normalizeFsPath(pdfPath);
    if (!target || !Array.isArray(recentList)) return null;
    for (const r of recentList) {
      if (r && r.pdf_path && normalizeFsPath(r.pdf_path) === target) {
        return r;
      }
    }
    return null;
  }

  function findOpenedAtForPdf(recentList, pdfPath) {
    const entry = findRecentEntryForPdf(recentList, pdfPath);
    return entry ? String(entry.opened_at || '') : '';
  }

  function pickWorkspaceStateCandidate(st, wsUris, currentPdf) {
    if (!st || typeof st !== 'object') return null;
    const topRecent = Array.isArray(st.recent_papers) ? st.recent_papers[0] : null;
    const globalPdf = String(st.last_pdf || '').trim();
    const globalZh = String(st.last_zh || '').trim();
    const globalOpenedAt = String(
      findOpenedAtForPdf(st.recent_papers, globalPdf) || (topRecent && topRecent.opened_at) || ''
    );
    if (!Array.isArray(wsUris) || wsUris.length === 0) {
      return globalPdf
        ? { pdfPath: globalPdf, zhPath: globalZh, hasZhField: true, openedAt: globalOpenedAt, belongsToMyWs: true }
        : null;
    }
    let bestWs = null;
    const plp = st.project_last_paper;
    if (plp && typeof plp === 'object') {
      for (const entry of Object.values(plp)) {
        if (!entry || typeof entry !== 'object' || !entry.pdf_path) continue;
        const p = String(entry.pdf_path).trim();
        const pr = String(entry.project_root || '').trim();
        if (!pathBelongsToWorkspace(p, wsUris) && !(pr && pathBelongsToWorkspace(pr, wsUris))) continue;
        const ts = String(entry.opened_at || findOpenedAtForPdf(st.recent_papers, p) || '');
        if (!bestWs || ts > bestWs.openedAt) {
          const hasZh = Object.prototype.hasOwnProperty.call(entry, 'zh_path');
          bestWs = {
            pdfPath: p,
            zhPath: hasZh ? String(entry.zh_path || '').trim() : '',
            hasZhField: hasZh,
            openedAt: ts,
            belongsToMyWs: true,
          };
        }
      }
    }
    if (globalPdf && pathBelongsToWorkspace(globalPdf, wsUris)) {
      if (!bestWs || globalOpenedAt >= bestWs.openedAt) {
        bestWs = {
          pdfPath: globalPdf,
          zhPath: globalZh,
          hasZhField: true,
          openedAt: globalOpenedAt,
          belongsToMyWs: true,
        };
      }
    }
    if (bestWs) return bestWs;
    const normCur = normalizeFsPath(currentPdf);
    if (normCur) {
      const curEntry = findRecentEntryForPdf(st.recent_papers, currentPdf);
      if (curEntry && curEntry.opened_at) {
        const hasZh = Object.prototype.hasOwnProperty.call(curEntry, 'zh_path');
        return {
          pdfPath: currentPdf,
          zhPath: hasZh ? String(curEntry.zh_path || '').trim() : '',
          hasZhField: hasZh,
          openedAt: String(curEntry.opened_at || ''),
          belongsToMyWs: false,
        };
      }
    }
    return null;
  }

  if (typeof window !== 'undefined' && window.sidecar && typeof window.sidecar.onWorkspaceChange === 'function') {
    window.sidecar.onWorkspaceChange((uris) => {
      if (Array.isArray(uris)) {
        myWorkspaceUris = uris.filter((u) => typeof u === 'string' && u.trim());
      }
    });
  }

  async function postRpcTool(name, args, signal) {
    const headers = { 'Content-Type': 'application/json' };
    if (RPC_TOKEN) headers['X-Chengmen-Token'] = RPC_TOKEN;
    const resp = await fetch('/_chengmen_rpc', {
      method: 'POST',
      headers,
      body: JSON.stringify({ name, arguments: args }),
      signal: signal || undefined,
    });
    if (!resp.ok) {
      throw new Error('Sidecar RPC HTTP ' + resp.status);
    }
    const data = await resp.json();
    if (data && data.error) {
      throw new Error(data.error.message || JSON.stringify(data.error));
    }
    return unwrapToolResult(data ? data.result : null);
  }

  function pumpQueue() {
    while (activeRelayCalls < MAX_CONCURRENT_RELAY_CALLS && relayPendingQueue.length > 0) {
      relayPendingQueue.sort((a, b) => (b.priority - a.priority) || (a.seq - b.seq));
      const job = relayPendingQueue.shift();
      if (!job) break;
      if (job.signal && job.signal.aborted) {
        job.reject(makeAbortError());
        continue;
      }
      activeRelayCalls += 1;
      postRpcTool(job.name, job.args, job.signal)
        .then((res) => job.resolve(res))
        .catch((err) => job.reject(err))
        .finally(() => {
          activeRelayCalls = Math.max(0, activeRelayCalls - 1);
          pumpQueue();
        });
    }
    while (activeCalls < MAX_CONCURRENT_TOOL_CALLS && pendingQueue.length > 0) {
      pendingQueue.sort((a, b) => (b.priority - a.priority) || (a.seq - b.seq));
      const job = pendingQueue.shift();
      if (!job) break;
      if (job.signal && job.signal.aborted) {
        job.reject(makeAbortError());
        continue;
      }
      activeCalls += 1;
      postRpcTool(job.name, job.args, job.signal)
        .then((res) => job.resolve(res))
        .catch((err) => job.reject(err))
        .finally(() => {
          activeCalls = Math.max(0, activeCalls - 1);
          pumpQueue();
        });
    }
  }

  function callTool(name, args = {}, priorityOrOpts = 0) {
    let priority = 0;
    let signal = null;
    if (typeof priorityOrOpts === 'number') {
      priority = priorityOrOpts;
    } else if (priorityOrOpts && typeof priorityOrOpts === 'object') {
      priority = typeof priorityOrOpts.priority === 'number' ? priorityOrOpts.priority : 0;
      signal = priorityOrOpts.signal || null;
    }
    if (signal && signal.aborted) {
      return Promise.reject(makeAbortError());
    }
    return new Promise((resolve, reject) => {
      let onAbort = null;
      const cleanupSignal = () => {
        if (signal && onAbort) {
          try { signal.removeEventListener('abort', onAbort); } catch (_) {}
          onAbort = null;
        }
      };
      const job = {
        name: String(name),
        args: args && typeof args === 'object' ? stripUndefinedDeep(args) : {},
        priority,
        signal,
        seq: nextSeq++,
        resolve: (val) => {
          cleanupSignal();
          if ((name === 'app_select_paper' || name === 'open_paper') && val && typeof val === 'object') {
            if (val.meta && val.meta.pdf_path) {
              lastSyncedPdf = val.meta.pdf_path;
            } else if (val.pdf_path) {
              lastSyncedPdf = val.pdf_path;
            }
            if (typeof val.explicit_zh_path === 'string') {
              lastSyncedExplicitZh = val.explicit_zh_path;
            } else if (name === 'open_paper' || name === 'app_select_paper') {
              lastSyncedExplicitZh = '';
            }
            const matchedOpened = findOpenedAtForPdf(val.recent_papers, lastSyncedPdf);
            if (matchedOpened) {
              lastSyncedOpenedAt = matchedOpened;
            }
          }
          resolve(val);
        },
        reject: (err) => {
          cleanupSignal();
          reject(err);
        },
      };
      const targetQueue = isCollabRelayControlCall(job.name, job.args) ? relayPendingQueue : pendingQueue;
      if (signal) {
        onAbort = () => {
          const idx = targetQueue.indexOf(job);
          if (idx !== -1) {
            targetQueue.splice(idx, 1);
            cleanupSignal();
            reject(makeAbortError());
          }
        };
        signal.addEventListener('abort', onAbort, { once: true });
      }
      targetQueue.push(job);
      pumpQueue();
    });
  }

  function emitToolResult(structured, meta = {}) {
    const payload = (structured && typeof structured === 'object' && meta && meta.fromBackgroundSync)
      ? { ...structured, _fromBackgroundSync: true }
      : structured;
    const wrapped = { structuredContent: payload };
    lastToolResult = wrapped;
    if (structured && structured.meta && structured.meta.pdf_path) {
      lastSyncedPdf = structured.meta.pdf_path;
    } else if (structured && structured.pdf_path) {
      lastSyncedPdf = structured.pdf_path;
    }
    if (structured && typeof structured.explicit_zh_path === 'string') {
      lastSyncedExplicitZh = structured.explicit_zh_path;
    } else if (structured && structured.has_paper) {
      lastSyncedExplicitZh = '';
    }
    if (structured && Array.isArray(structured.recent_papers) && lastSyncedPdf) {
      const matchedOpened = findOpenedAtForPdf(structured.recent_papers, lastSyncedPdf);
      if (matchedOpened) lastSyncedOpenedAt = matchedOpened;
    }
    toolResultListeners.forEach((fn) => {
      try {
        fn(wrapped);
      } catch (e) {
        console.error('[chengmen-sidecar] onToolResult error:', e);
      }
    });
  }

  const ready = Promise.resolve().then(async () => {
    // Wait briefly for this Antigravity window's workspace URIs so each project window
    // opens its own paper immediately without flashing another project's PDF.
    if (typeof window !== 'undefined' && window.sidecar && typeof window.sidecar.getWorkspaceUris === 'function') {
      try {
        const wsList = await Promise.race([
          window.sidecar.getWorkspaceUris(),
          new Promise((r) => setTimeout(() => r(null), 350)),
        ]);
        if (Array.isArray(wsList) && wsList.length) {
          myWorkspaceUris = wsList.filter((u) => typeof u === 'string' && u.trim());
        }
      } catch (_) {}
    }
    try {
      const initArgs = myWorkspaceUris.length ? { workspace_uris: myWorkspaceUris } : {};
      const sc = await callTool('open_paper', initArgs, 10);
      if (sc) emitToolResult(sc);
    } catch (e) {
      console.warn('[chengmen-sidecar] initial open_paper note:', e);
    }
    // Watch state.json so calling open_paper from chat updates ONLY the matching project's
    // sidecar window — never hijacking another open project window (e.g., KV2R vs 农业).
    let statePollInFlight = false;
    setInterval(async () => {
      if (statePollInFlight) return;
      if (document.hidden) return;
      const pickerEl = document.getElementById('emptyGuide');
      if (pickerEl && pickerEl.classList.contains('open') && lastSyncedPdf) return;
      if (window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__) return;
      if (typeof window.__CHENGMEN_SKIP_BG_SYNC__ === 'function' ? window.__CHENGMEN_SKIP_BG_SYNC__() : Boolean(window.__CHENGMEN_SKIP_BG_SYNC__)) return;
      statePollInFlight = true;
      try {
        const st = await callTool('app_get_state', {}, 0);
        const cand = pickWorkspaceStateCandidate(st, myWorkspaceUris, lastSyncedPdf);
        if (!cand || !cand.pdfPath) return;
        const newestPdf = cand.pdfPath;
        const newestOpenedAt = cand.openedAt || '';
        const normNewest = normalizeFsPath(newestPdf);
        const normLast = normalizeFsPath(lastSyncedPdf);
        const currentBelongsToMyWs = !normLast || pathBelongsToWorkspace(lastSyncedPdf, myWorkspaceUris);
        const externalReopen = Boolean(
          lastSyncedOpenedAt && newestOpenedAt && newestOpenedAt > lastSyncedOpenedAt
        );
        const firstWsLoad = Boolean(!normLast && cand.belongsToMyWs && normNewest);
        const wsMismatchRecovery = Boolean(
          normLast && !currentBelongsToMyWs && cand.belongsToMyWs && normNewest && normNewest !== normLast
        );
        const wsPdfChanged = Boolean(
          normLast && normNewest && normNewest !== normLast && (currentBelongsToMyWs || externalReopen)
        );
        const newestZh = cand.hasZhField ? String(cand.zhPath || '').trim() : '';
        const zhTargetChanged = Boolean(
          cand.hasZhField
          && normNewest === normLast
          && normalizeFsPath(newestZh) !== normalizeFsPath(lastSyncedExplicitZh)
        );
        if (firstWsLoad || wsMismatchRecovery || wsPdfChanged || externalReopen || zhTargetChanged) {
          const openArgs = { pdf_path: newestPdf };
          if (cand.hasZhField && newestZh) openArgs.zh_path = newestZh;
          const sc = await callTool('open_paper', openArgs, 8);
          if (sc) {
            if (newestOpenedAt) lastSyncedOpenedAt = newestOpenedAt;
            emitToolResult(sc, { fromBackgroundSync: true });
          }
        } else if (newestOpenedAt && !lastSyncedOpenedAt && normNewest === normLast) {
          lastSyncedOpenedAt = newestOpenedAt;
        }
      } catch (_) {
      } finally {
        statePollInFlight = false;
      }
    }, 3500);
    return bridge;
  });

  async function sendMessage(text) {
    const msg = String(text || '').trim();
    if (!msg) return { ok: false };
    const ag = window.sidecar && window.sidecar.agent;
    if (!ag) return { ok: false, isError: true };
    try {
      if (window.sidecar.conversationId && typeof ag.sendMessage === 'function') {
        await ag.sendMessage(msg);
        return { ok: true };
      }
      if (typeof ag.startConversation === 'function') {
        await ag.startConversation(msg, 'Chengmen Paper Review');
        return { ok: true };
      }
      if (typeof ag.sendMessage === 'function') {
        await ag.sendMessage(msg);
        return { ok: true };
      }
    } catch (err) {
      console.error('[chengmen-sidecar] sidecar.agent.sendMessage failed:', err);
    }
    return { ok: false, isError: true };
  }

  async function updateModelContext(input, meta = null) {
    let text = '';
    if (typeof input === 'string') {
      text = input;
    } else if (Array.isArray(input)) {
      text = extractTextFromContent(input);
    } else if (input && typeof input === 'object' && Array.isArray(input.content)) {
      text = extractTextFromContent(input.content);
    }
    const comment = String(text || '').trim();
    if (!comment) return { ok: false };

    const ui = window.sidecar && window.sidecar.ui;
    if (ui && typeof ui.addArtifactComment === 'function') {
      try {
        const uri = (meta && typeof meta.uri === 'string' && meta.uri) || lastSyncedPdf || '';
        const selection = (meta && typeof meta.selection === 'string' && meta.selection) || (meta && meta.title) || '';
        const pageTitle = (meta && typeof meta.pageTitle === 'string' && meta.pageTitle) || 'Chengmen Paper Viewer';
        ui.addArtifactComment({ uri, comment, selection, pageTitle });
        return { ok: true, mode: 'artifact_comment' };
      } catch (err) {
        console.error('[chengmen-sidecar] addArtifactComment failed:', err);
      }
    }
    // Fallback: send directly to active conversation if addArtifactComment is unavailable
    return sendMessage(comment);
  }

  async function openFileInAuxPane(fileUri) {
    if (typeof fileUri !== 'string' || !fileUri.startsWith('file://')) {
      return { ok: false, isError: true };
    }
    const ui = window.sidecar && window.sidecar.ui;
    if (ui && typeof ui.toggleAuxPane === 'function') {
      try {
        ui.toggleAuxPane({ tabType: 'fileView', uri: fileUri });
        return { ok: true };
      } catch (err) {
        console.error('[chengmen-sidecar] toggleAuxPane failed:', err);
      }
    }
    return { ok: false, unsupported: true };
  }

  async function openLink(urlOrParams) {
    const url = typeof urlOrParams === 'string' ? urlOrParams : urlOrParams && urlOrParams.url;
    if (typeof url === 'string' && /^https?:\/\//i.test(url.trim())) {
      window.open(url.trim(), '_blank', 'noopener,noreferrer');
      return { ok: true };
    }
    return { ok: false, isError: true };
  }

  const bridge = {
    ready,
    isConnected: () => true,
    getConnectError: () => null,
    callTool,
    getCapabilities: () => ({
      serverTools: true,
      message: true,
      updateModelContext: true,
      openLinks: true,
    }),
    getHostContext: () => ({ theme: 'dark' }),
    sendMessage,
    updateModelContext,
    openLink,
    openFileInAuxPane,
    onToolInput: (fn) => {
      if (typeof fn === 'function') toolInputListeners.add(fn);
      return () => toolInputListeners.delete(fn);
    },
    onToolResult: (fn) => {
      if (typeof fn !== 'function') return () => {};
      toolResultListeners.add(fn);
      if (lastToolResult) {
        try { fn(lastToolResult); } catch (_) {}
      }
      return () => toolResultListeners.delete(fn);
    },
    onToolCancelled: (fn) => {
      if (typeof fn === 'function') toolCancelledListeners.add(fn);
      return () => toolCancelledListeners.delete(fn);
    },
    onHostContextChanged: (fn) => {
      if (typeof fn === 'function') hostContextListeners.add(fn);
      return () => hostContextListeners.delete(fn);
    },
    maxConcurrentCalls: MAX_CONCURRENT_TOOL_CALLS,
  };

  window.__CHENGMEN_MCP_BRIDGE__ = bridge;
})();

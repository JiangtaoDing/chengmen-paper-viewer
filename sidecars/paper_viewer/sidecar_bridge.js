(function () {
  const MAX_CONCURRENT_TOOL_CALLS = 3;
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
  let activeCalls = 0;
  let nextSeq = 0;
  const pendingQueue = [];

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
      const job = {
        name: String(name),
        args: args && typeof args === 'object' ? stripUndefinedDeep(args) : {},
        priority,
        signal,
        seq: nextSeq++,
        resolve: (val) => {
          if (name === 'app_select_paper' && val && val.meta && val.meta.pdf_path) {
            lastSyncedPdf = val.meta.pdf_path;
          }
          resolve(val);
        },
        reject,
      };
      if (signal) {
        signal.addEventListener(
          'abort',
          () => {
            const idx = pendingQueue.indexOf(job);
            if (idx !== -1) {
              pendingQueue.splice(idx, 1);
              reject(makeAbortError());
            }
          },
          { once: true },
        );
      }
      pendingQueue.push(job);
      pumpQueue();
    });
  }

  function emitToolResult(structured) {
    const wrapped = { structuredContent: structured };
    lastToolResult = wrapped;
    if (structured && structured.meta && structured.meta.pdf_path) {
      lastSyncedPdf = structured.meta.pdf_path;
    }
    if (structured && Array.isArray(structured.recent_papers) && structured.recent_papers[0]) {
      lastSyncedOpenedAt = structured.recent_papers[0].opened_at || lastSyncedOpenedAt;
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
    try {
      const sc = await callTool('open_paper', {}, 10);
      if (sc) emitToolResult(sc);
    } catch (e) {
      console.warn('[chengmen-sidecar] initial open_paper note:', e);
    }
    // Watch state.json so calling open_paper from chat updates the open sidecar automatically
    setInterval(async () => {
      if (document.hidden) return;
      try {
        const st = await callTool('app_get_state', {}, 0);
        const topRecent = st && Array.isArray(st.recent_papers) ? st.recent_papers[0] : null;
        const newestOpenedAt = (topRecent && topRecent.opened_at) || '';
        const newestPdf = (st && st.last_pdf) || '';
        if (newestPdf && ((lastSyncedPdf && newestPdf !== lastSyncedPdf) || (lastSyncedOpenedAt && newestOpenedAt && newestOpenedAt !== lastSyncedOpenedAt))) {
          lastSyncedOpenedAt = newestOpenedAt;
          const sc = await callTool('open_paper', {}, 8);
          if (sc) emitToolResult(sc);
        } else if (newestOpenedAt && !lastSyncedOpenedAt) {
          lastSyncedOpenedAt = newestOpenedAt;
        }
      } catch (_) {}
    }, 3500);
    return bridge;
  });

  async function sendMessage(text) {
    const msg = String(text || '').trim();
    if (!msg) return { ok: false };
    try {
      if (window.sidecar && window.sidecar.agent && typeof window.sidecar.agent.sendMessage === 'function') {
        await window.sidecar.agent.sendMessage(msg);
        return { ok: true };
      }
      if (window.sidecar && window.sidecar.agent && typeof window.sidecar.agent.newConversation === 'function') {
        await window.sidecar.agent.newConversation(msg);
        return { ok: true };
      }
    } catch (err) {
      console.error('[chengmen-sidecar] sidecar.agent.sendMessage failed:', err);
    }
    return { ok: false, isError: true };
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
      updateModelContext: false,
      openLinks: true,
    }),
    getHostContext: () => ({ theme: 'dark' }),
    sendMessage,
    updateModelContext: async () => ({ ok: false, unsupported: true }),
    openLink,
    openFileInAuxPane: async () => ({ ok: false, unsupported: true }),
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

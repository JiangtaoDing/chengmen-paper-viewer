(function () {
  const MAX_CONCURRENT_TOOL_CALLS = 3;
  const CFG = window.__CHENGMEN_COLLAB__ || {};
  const ROOM_ID = CFG.roomId || '';
  const ROOM_TOKEN = CFG.token || '';
  const RPC_URL = CFG.rpcUrl || ('/r/' + encodeURIComponent(ROOM_ID) + '/rpc');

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
    if (res.structuredContent !== undefined) return res.structuredContent;
    const txt = extractTextFromContent(res.content);
    if (txt) {
      try { return JSON.parse(txt); } catch (_) { return { text: txt }; }
    }
    return res;
  }

  const toolInputListeners = new Set();
  const toolResultListeners = new Set();
  const toolCancelledListeners = new Set();
  const hostContextListeners = new Set();

  let lastToolResult = null;
  let activeCalls = 0;
  let nextSeq = 0;
  const pendingQueue = [];

  function getCollabUserNick() {
    try {
      const v = window.localStorage && window.localStorage.getItem('chengmen_collab_nick');
      if (v && String(v).trim()) return String(v).trim().slice(0, 40);
    } catch (_) {}
    return '';
  }

  async function postRpcTool(name, args, signal) {
    const headers = { 'Content-Type': 'application/json' };
    if (ROOM_TOKEN) headers['X-Collab-Token'] = ROOM_TOKEN;
    const nick = getCollabUserNick();
    // Fetch HTTP headers only allow ISO-8859-1 ByteStrings; send UTF-8/CJK nicknames in JSON body
    if (nick && /^[\x20-\x7e]+$/.test(nick)) headers['X-Collab-User'] = nick;
    const bodyObj = { name, arguments: args };
    if (nick) bodyObj.user = nick;
    const resp = await fetch(RPC_URL, {
      method: 'POST',
      headers,
      body: JSON.stringify(bodyObj),
      signal: signal || undefined,
    });
    const data = await resp.json().catch(() => null);
    if (!resp.ok) {
      const msg = (data && data.error && (data.error.message || data.error)) || ('Collab RPC HTTP ' + resp.status);
      throw new Error(String(msg));
    }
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
    if (signal && signal.aborted) return Promise.reject(makeAbortError());

    return new Promise((resolve, reject) => {
      const job = {
        name: String(name),
        args: args && typeof args === 'object' ? stripUndefinedDeep(args) : {},
        priority,
        signal,
        seq: nextSeq++,
        resolve,
        reject,
      };
      if (signal) {
        signal.addEventListener('abort', () => {
          const idx = pendingQueue.indexOf(job);
          if (idx !== -1) {
            pendingQueue.splice(idx, 1);
            reject(makeAbortError());
          }
        }, { once: true });
      }
      pendingQueue.push(job);
      pumpQueue();
    });
  }

  function emitToolResult(structured) {
    const wrapped = { structuredContent: structured };
    lastToolResult = wrapped;
    toolResultListeners.forEach((fn) => {
      try { fn(wrapped); } catch (e) { console.error('[chengmen-collab] onToolResult error:', e); }
    });
  }

  const ready = Promise.resolve().then(async () => {
    try {
      const sc = await callTool('open_paper', {}, 10);
      if (sc) emitToolResult(sc);
    } catch (e) {
      console.warn('[chengmen-collab] initial open_paper failed:', e);
    }
    return bridge;
  });

  async function copyFallback(text) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(String(text || ''));
        return { ok: true, mode: 'clipboard' };
      }
    } catch (_) {}
    return { ok: false, unsupported: true };
  }

  const bridge = {
    ready,
    isConnected: () => true,
    getConnectError: () => null,
    callTool,
    getCapabilities: () => ({
      serverTools: true,
      message: false,
      updateModelContext: false,
      openLinks: true,
    }),
    getHostContext: () => ({ theme: 'dark', collabRoom: ROOM_ID, role: CFG.role || 'viewer' }),
    sendMessage: copyFallback,
    updateModelContext: copyFallback,
    openLink: async (urlOrParams) => {
      const url = typeof urlOrParams === 'string' ? urlOrParams : urlOrParams && urlOrParams.url;
      if (typeof url === 'string' && /^https?:\/\//i.test(url.trim())) {
        window.open(url.trim(), '_blank', 'noopener,noreferrer');
        return { ok: true };
      }
      return { ok: false, isError: true };
    },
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

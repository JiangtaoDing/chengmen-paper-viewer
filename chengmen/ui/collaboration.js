    // =========================================================================
    // Phase 3: Multi-User Live OT, Presence & Async Personal Draft Controller
    // =========================================================================
    const collabMenuBtn = document.getElementById('collabMenuBtn');
    const collabPopover = document.getElementById('collabPopover');
    const collabStatusDot = document.getElementById('collabStatusDot');
    const collabStatusLabel = document.getElementById('collabStatusLabel');
    const collabRoleBadge = document.getElementById('collabRoleBadge');
    const collabRoomMeta = document.getElementById('collabRoomMeta');
    const collabOnlineSection = document.getElementById('collabOnlineSection');
    const collabModeLiveBtn = document.getElementById('collabModeLiveBtn');
    const collabModeDraftBtn = document.getElementById('collabModeDraftBtn');
    const collabDraftBox = document.getElementById('collabDraftBox');
    const collabDraftInfo = document.getElementById('collabDraftInfo');
    const collabDraftSaveBtn = document.getElementById('collabDraftSaveBtn');
    const collabDraftPreviewBtn = document.getElementById('collabDraftPreviewBtn');
    const collabDraftMergeBtn = document.getElementById('collabDraftMergeBtn');
    const collabDraftDiscardBtn = document.getElementById('collabDraftDiscardBtn');
    const collabMembersList = document.getElementById('collabMembersList');
    const collabInviteBox = document.getElementById('collabInviteBox');
    const collabInviteBtns = document.getElementById('collabInviteBtns');
    const collabNickInput = document.getElementById('collabNickInput');
    const collabDisconnectBtn = document.getElementById('collabDisconnectBtn');
    const collabConnectForm = document.getElementById('collabConnectForm');
    const collabJoinUrlInput = document.getElementById('collabJoinUrlInput');
    const collabJoinNickInput = document.getElementById('collabJoinNickInput');
    const collabJoinBtn = document.getElementById('collabJoinBtn');
    const texCollabStrip = document.getElementById('texCollabStrip');
    const texDraftBanner = document.getElementById('texDraftBanner');
    const texDraftBannerText = document.getElementById('texDraftBannerText');
    const texDraftQuickPreviewBtn = document.getElementById('texDraftQuickPreviewBtn');
    const texDraftQuickMergeBtn = document.getElementById('texDraftQuickMergeBtn');

    var collabState = {
      connected: false,
      connecting: false,
      ws: null,
      reconnectTimer: null,
      manualDisconnect: false,
      clientId: '',
      hostKey: '',
      roomId: '',
      roomTitle: '',
      role: 'viewer',
      token: '',
      wsUrl: '',
      apiBase: '',
      sandboxMode: 'local',
      user: safeStorageGet('chengmen_collab_nick', '') || 'Collaborator',
      color: '#6aa1ff',
      inviteLinks: {},
      members: [],
      mode: 'live', // 'live' | 'draft'
      file: '',
      rev: 0,
      syncedText: '',
      inFlight: null, // { seq, op, afterText }
      seq: 1,
      applyingRemote: false,
      cursorTimer: null,
      draftHasConflict: false,
      draftConflictRev: null,
      draftBehindBy: 0,
      relayReconnectAttempt: 0,
      relaySilentReconnect: false,
      relayReconnectToastShown: false,
      relayWakePoll: null,
      wsPingTimer: null,
      wsLastActivityAt: 0,
      wsReconnectAttempt: 0,
      wsSilentReconnect: false,
      wsReconnectToastShown: false,
      sessionHeartbeatTimer: null,
      connectEpoch: 0,
      roomSessionSeq: 0,
      joinedWsKey: '',
    };

    function getOrCreateCollabId(storageKind, key, prefix) {
      try {
        const store = storageKind === 'session' ? window.sessionStorage : null;
        const existing = store ? store.getItem(key) : safeStorageGet(key, '');
        if (existing && String(existing).trim()) return String(existing).trim().slice(0, 64);
      } catch (_) {}
      const fresh = `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      try {
        if (storageKind === 'session') window.sessionStorage.setItem(key, fresh);
        else safeStorageSet(key, fresh);
      } catch (_) {}
      return fresh;
    }
    // Per-instance unique tab ID (never shared via sessionStorage across Sidecar/Sidebar
    // webviews or duplicated browser tabs, preventing mutual eviction reconnect loops).
    const COLLAB_TAB_ID = `tab_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
    const COLLAB_DEVICE_ID = getOrCreateCollabId('local', 'chengmen_collab_device_id', 'dev');

    function isGenericCollabNick(name) {
      const norm = String(name || '').trim().toLowerCase();
      return !norm || norm === 'collaborator' || norm === 'user' || /^user-[0-9a-f]{4}$/.test(norm);
    }

    function dedupeCollabMembers(rawMembers) {
      const members = Array.isArray(rawMembers) ? rawMembers : [];
      const myNormUser = String(collabState.user || '').trim().toLowerCase();
      const myHostKey = String(collabState.hostKey || '').trim();
      const myRole = String(collabState.role || '').trim().toLowerCase();
      const roleRank = (r) => ({ owner: 4, editor: 3, commenter: 2, viewer: 1 }[String(r || '').trim().toLowerCase()] || 0);

      // Identity-based clustering (Union-Find via alias map):
      // - Named users merge by username regardless of role/tabs.
      // - Generic nicknames on the host machine (role=owner OR hostKey=host-local) collapse into 1 local owner chip.
      // - Generic remote teammates merge whenever they share EITHER deviceId OR hostKey (handles WiFi/Tailscale/IPv6 switches and multi-role tabs without merging distinct LAN teammates).
      const groups = [];
      const aliasToGroup = new Map();
      let seqIdx = 0;

      const pickBetterCursor = (target, cand, candIsDirectMe, candSeq) => {
        const candAct = Number(cand._bestActivityAt !== undefined ? cand._bestActivityAt : cand.lastActivityAt) || 0;
        const curAct = Number(target._bestActivityAt) || 0;
        const candHasFile = Boolean(cand.file);
        const curHasFile = Boolean(target.file);
        const curIsDirectMe = Boolean(target._isDirectMe);

        // Always keep direct self's live metadata when it has a file (or target has none)
        if (candIsDirectMe && (candHasFile || !curHasFile)) {
          return true;
        }
        if (curIsDirectMe && curHasFile && !candIsDirectMe) {
          return false;
        }
        if (!curHasFile && candHasFile) return true;
        if (curHasFile && !candHasFile) return false;
        // Both have files (or neither): prefer the most recently active window!
        if (candAct !== curAct) return candAct > curAct;
        // Same timestamp (e.g. older server without lastActivityAt): prefer same-file or newer connection
        if (collabState.file && target.file !== collabState.file && cand.file === collabState.file) return true;
        if (collabState.file && target.file === collabState.file && cand.file !== collabState.file) return false;
        return candSeq >= (target._bestSeq || 0);
      };

      const mergeGroupInto = (dst, src) => {
        if (dst === src || src._merged) return dst;
        src._merged = true;
        dst.connections += src.connections;
        for (const f of src.files) {
          if (f && !dst.files.includes(f)) dst.files.push(f);
        }
        if (src.isMe) dst.isMe = true;
        if (roleRank(src.role) > roleRank(dst.role)) dst.role = src.role;
        const srcAct = Number(src._bestActivityAt !== undefined ? src._bestActivityAt : src.lastActivityAt) || 0;
        const srcSeq = src._bestSeq || 0;
        if (pickBetterCursor(dst, src, Boolean(src._isDirectMe), srcSeq)) {
          dst.clientId = src.clientId;
          dst.file = src.file || dst.file;
          dst.line = src.line || dst.line;
          dst.mode = src.mode || dst.mode;
          dst.color = src.color || dst.color;
          dst.lastActivityAt = srcAct;
          dst._bestActivityAt = srcAct;
          dst._bestSeq = srcSeq;
          dst._isDirectMe = Boolean(src._isDirectMe);
        }
        for (const [k, g] of aliasToGroup.entries()) {
          if (g === src) aliasToGroup.set(k, dst);
        }
        return dst;
      };

      for (const m of members) {
        if (!m || typeof m !== 'object') continue;
        seqIdx += 1;
        const userName = String(m.user || 'User').trim() || 'User';
        const normUser = userName.toLowerCase();
        const devId = String(m.deviceId || '').trim();
        const hostKey = String(m.hostKey || '').trim();
        const role = String(m.role || '').trim().toLowerCase();
        const generic = isGenericCollabNick(userName);

        const isDirectMe = Boolean(collabState.clientId && m.clientId === collabState.clientId);
        const isLocalHostEntry = Boolean(role === 'owner' || hostKey === 'host-local');
        const isSameOwnerMe = Boolean(
          generic && isLocalHostEntry && (myRole === 'owner' || myHostKey === 'host-local') && (!myNormUser || normUser === myNormUser)
        );
        const isSameHostMe = Boolean(
          hostKey && myHostKey && hostKey === myHostKey && (!myNormUser || normUser === myNormUser)
        );
        const isSameDeviceMe = Boolean(
          devId && devId === COLLAB_DEVICE_ID && (!myNormUser || normUser === myNormUser)
        );
        const isMe = isDirectMe || isSameOwnerMe || isSameHostMe || isSameDeviceMe;

        const keys = [];
        if (!generic) {
          keys.push(`u:${normUser}`);
        } else if (isLocalHostEntry || (isMe && myRole === 'owner')) {
          keys.push(`local-owner|u:${normUser}`);
        } else {
          if (hostKey) keys.push(`host:${hostKey}|u:${normUser}`);
          if (devId) keys.push(`dev:${devId}|u:${normUser}`);
          if (!keys.length) keys.push(`cid:${m.clientId || Math.random()}`);
        }

        let target = null;
        for (const k of keys) {
          const hit = aliasToGroup.get(k);
          if (hit && !hit._merged) {
            if (!target) target = hit;
            else if (target !== hit) target = mergeGroupInto(target, hit);
          }
        }

        if (!target) {
          target = {
            ...m,
            user: userName,
            role: role || m.role,
            isMe,
            connections: 1,
            files: m.file ? [m.file] : [],
            _bestActivityAt: Number(m.lastActivityAt) || 0,
            _bestSeq: seqIdx,
            _isDirectMe: isDirectMe,
            _merged: false,
          };
          groups.push(target);
        } else {
          target.connections += 1;
          if (m.file && !target.files.includes(m.file)) target.files.push(m.file);
          if (isMe) target.isMe = true;
          if (roleRank(role) > roleRank(target.role)) target.role = role || target.role;
          if (pickBetterCursor(target, m, isDirectMe, seqIdx)) {
            const mAct = Number(m.lastActivityAt) || 0;
            target.clientId = m.clientId;
            target.file = m.file || target.file;
            target.line = m.line || target.line;
            target.mode = m.mode || target.mode;
            target.color = m.color || target.color;
            target.lastActivityAt = mAct;
            target._bestActivityAt = mAct;
            target._bestSeq = seqIdx;
            target._isDirectMe = Boolean(isDirectMe);
          }
        }
        for (const k of keys) {
          aliasToGroup.set(k, target);
        }
      }

      const active = groups.filter((g) => !g._merged).map((g) => {
        const clean = { ...g };
        delete clean._bestActivityAt;
        delete clean._bestSeq;
        delete clean._isDirectMe;
        delete clean._merged;
        return clean;
      });
      // Put self first so UI order stays stable
      return active.sort((a, b) => (b.isMe ? 1 : 0) - (a.isMe ? 1 : 0));
    }

    const COLLAB_SESSION_STORAGE_KEY = 'paper_collab_session';
    const COLLAB_HOST_AUTO_RESTART_TTL_MS = 15 * 60 * 1000;
    let collabHostSessionsCache = {};
    let collabGuestSessionsCache = {};
    let collabGuestSessionsHydrated = false;
    let collabGuestSessionMutationSeq = 0;

    function normCollabPdfKey(p) {
      return String(p || '').trim().replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    }

    function currentCollabWsKey() {
      const uris = (projectPickerState && Array.isArray(projectPickerState.workspaceUris))
        ? projectPickerState.workspaceUris
        : [];
      return normalizeCollabWsKey(uris);
    }

    function isPersistentSidecarEnv() {
      return Boolean(typeof window !== 'undefined' && (window.__CHENGMEN_RPC_TOKEN__ || window.sidecar));
    }

    function saveCollabSessionMeta(meta) {
      if (!meta || typeof meta !== 'object' || !meta.token) return;
      const pdfP = String(meta.pdfPath || currentPdfPath || '');
      const wsKey = normalizeCollabWsKey(
        meta.wsKey
        || (typeof collabState !== 'undefined' && collabState && collabState.joinedWsKey)
        || currentCollabWsKey()
        || 'default'
      );
      const payload = {
        isHost: Boolean(meta.isHost),
        roomId: String(meta.roomId || ''),
        roomTitle: String(meta.roomTitle || meta.roomId || ''),
        token: String(meta.token || ''),
        wsUrl: String(meta.wsUrl || ''),
        apiBase: String(meta.apiBase || ''),
        rpcUrl: String(meta.rpcUrl || ''),
        port: Number(meta.port) || 8790,
        pdfPath: pdfP,
        wsKey,
        user: String(meta.user || collabState.user || 'Collaborator'),
        savedAt: Date.now(),
      };
      try {
        window.sessionStorage.setItem(COLLAB_SESSION_STORAGE_KEY, JSON.stringify(payload));
      } catch (_) {}
      if (!IS_MCP_APP) {
        safeStorageSet(COLLAB_SESSION_STORAGE_KEY, JSON.stringify(payload));
      }
      if (IS_MCP_APP && isPersistentSidecarEnv() && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        if (payload.isHost && pdfP) {
          const pk = normCollabPdfKey(pdfP);
          collabHostSessionsCache = { ...collabHostSessionsCache, [pk]: payload };
          MCP_BRIDGE.callTool('app_save_state', {
            ui_state: { collab_host_sessions: collabHostSessionsCache },
          }, 2).catch(() => {});
        } else if (!payload.isHost) {
          collabGuestSessionMutationSeq += 1;
          collabGuestSessionsCache = { ...collabGuestSessionsCache, [wsKey]: payload };
          MCP_BRIDGE.callTool('app_save_state', {
            ui_state: { collab_guest_sessions: collabGuestSessionsCache },
          }, 2).catch(() => {});
        }
      }
    }

    function loadCollabSessionMetaLocal() {
      try {
        const sraw = window.sessionStorage.getItem(COLLAB_SESSION_STORAGE_KEY);
        if (sraw) {
          const sobj = JSON.parse(sraw);
          if (sobj && typeof sobj === 'object' && sobj.token) return sobj;
        }
      } catch (_) {}
      if (!IS_MCP_APP) {
        try {
          const raw = safeStorageGet(COLLAB_SESSION_STORAGE_KEY, '');
          if (raw) {
            const obj = JSON.parse(raw);
            if (obj && typeof obj === 'object' && obj.token) return obj;
          }
        } catch (_) {}
      }
      return null;
    }

    async function loadCollabSessionMetaAsync(forPdfPath = '') {
      if (IS_MCP_APP && typeof ensureWorkspaceUrisSeeded === 'function') {
        await ensureWorkspaceUrisSeeded(350);
      }
      const localMeta = loadCollabSessionMetaLocal();
      const targetPdfKey = normCollabPdfKey(forPdfPath || currentPdfPath || '');
      const wsKey = currentCollabWsKey();
      let diskHost = null;
      let diskGuest = null;
      if (IS_MCP_APP && isPersistentSidecarEnv() && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        const loadMutSeq = collabGuestSessionMutationSeq;
        try {
          const st = await MCP_BRIDGE.callTool('app_get_state', {}, 4);
          const ui = (st && st.ui_state && typeof st.ui_state === 'object') ? st.ui_state : {};
          if (ui.collab_host_sessions && typeof ui.collab_host_sessions === 'object') {
            collabHostSessionsCache = { ...ui.collab_host_sessions };
            if (targetPdfKey && collabHostSessionsCache[targetPdfKey]) {
              diskHost = collabHostSessionsCache[targetPdfKey];
            }
          }
          if (loadMutSeq === collabGuestSessionMutationSeq) {
            if (ui.collab_guest_sessions && typeof ui.collab_guest_sessions === 'object') {
              collabGuestSessionsCache = { ...ui.collab_guest_sessions };
            }
            collabGuestSessionsHydrated = true;
          }
          if (collabGuestSessionsCache[wsKey]) {
            diskGuest = collabGuestSessionsCache[wsKey];
          } else {
            for (const [k, v] of Object.entries(collabGuestSessionsCache)) {
              if (v && v.token && normalizeCollabWsKey(k) === wsKey) {
                diskGuest = v;
                break;
              }
            }
          }
          // Backward compatibility: migrate legacy v0.8.2 single collab_session ONLY if its pdfPath matches this paper
          if (!diskHost && !diskGuest && ui.collab_session && typeof ui.collab_session === 'object' && ui.collab_session.token) {
            const leg = ui.collab_session;
            if (leg.isHost && targetPdfKey && normCollabPdfKey(leg.pdfPath) === targetPdfKey) {
              diskHost = leg;
            }
          }
        } catch (_) {}
      }
      // Prefer a matching guest session STRICTLY scoped to THIS window/workspace!
      const localGuestRawWs = (localMeta && !localMeta.isHost && typeof localMeta.wsKey === 'string')
        ? localMeta.wsKey.trim()
        : '';
      const localGuestWsKey = localGuestRawWs ? normalizeCollabWsKey(localGuestRawWs) : '';
      const localGuestMatchesWs = Boolean(
        localMeta
        && !localMeta.isHost
        && (
          !IS_MCP_APP
          || (localGuestWsKey ? (localGuestWsKey === wsKey) : (wsKey === 'default'))
        )
      );
      if (localGuestMatchesWs) return localMeta;
      if (diskGuest && diskGuest.token) return diskGuest;
      // Only return a host session if it matches THIS window's current paper!
      if (localMeta && localMeta.isHost && (!targetPdfKey || normCollabPdfKey(localMeta.pdfPath) === targetPdfKey)) {
        if (!diskHost || (Number(localMeta.savedAt) || 0) >= (Number(diskHost.savedAt) || 0)) {
          return localMeta;
        }
      }
      if (diskHost && diskHost.token) return diskHost;
      return null;
    }

    function clearCollabSessionMeta(opts = {}) {
      const clearHost = opts && opts.isHost !== undefined ? Boolean(opts.isHost) : null;
      const pdfKey = normCollabPdfKey((opts && opts.pdfPath) || currentPdfPath || '');
      const wsKey = currentCollabWsKey();
      const guestKeysToDelete = new Set();
      if (opts && opts.wsKey) {
        const k = normalizeCollabWsKey(opts.wsKey);
        if (k) guestKeysToDelete.add(k);
      }
      if (typeof collabState !== 'undefined' && collabState && collabState.joinedWsKey) {
        const k = normalizeCollabWsKey(collabState.joinedWsKey);
        if (k) guestKeysToDelete.add(k);
      }
      if (wsKey) guestKeysToDelete.add(wsKey);
      guestKeysToDelete.add('default');
      try {
        window.sessionStorage.removeItem(COLLAB_SESSION_STORAGE_KEY);
      } catch (_) {}
      try {
        window.localStorage.removeItem(COLLAB_SESSION_STORAGE_KEY);
      } catch (_) {
        safeStorageSet(COLLAB_SESSION_STORAGE_KEY, '');
      }
      if (IS_MCP_APP && isPersistentSidecarEnv() && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        const patch = { collab_session: null };
        if (clearHost === true || clearHost === null) {
          if (pdfKey && collabHostSessionsCache[pdfKey]) {
            const nextH = { ...collabHostSessionsCache };
            delete nextH[pdfKey];
            collabHostSessionsCache = nextH;
            patch.collab_host_sessions = nextH;
          }
        }
        if (clearHost === false || clearHost === null) {
          const mutSeq = ++collabGuestSessionMutationSeq;
          const nextG = { ...collabGuestSessionsCache };
          let removedAny = false;
          for (const existingKey of Object.keys(nextG)) {
            if (guestKeysToDelete.has(existingKey) || guestKeysToDelete.has(normalizeCollabWsKey(existingKey))) {
              delete nextG[existingKey];
              removedAny = true;
            }
          }
          if (removedAny) {
            collabGuestSessionsCache = nextG;
            patch.collab_guest_sessions = nextG;
          } else if (!collabGuestSessionsHydrated) {
            MCP_BRIDGE.callTool('app_get_state', {}, 2).then((st) => {
              if (mutSeq !== collabGuestSessionMutationSeq) return;
              const ui = (st && st.ui_state && typeof st.ui_state === 'object') ? st.ui_state : {};
              const diskMap = (ui.collab_guest_sessions && typeof ui.collab_guest_sessions === 'object')
                ? { ...ui.collab_guest_sessions }
                : {};
              let diskChanged = false;
              for (const existingKey of Object.keys(diskMap)) {
                if (guestKeysToDelete.has(existingKey) || guestKeysToDelete.has(normalizeCollabWsKey(existingKey))) {
                  delete diskMap[existingKey];
                  diskChanged = true;
                }
              }
              collabGuestSessionsCache = diskMap;
              collabGuestSessionsHydrated = true;
              if (diskChanged) {
                MCP_BRIDGE.callTool('app_save_state', {
                  ui_state: { collab_guest_sessions: diskMap },
                }, 2).catch(() => {});
              }
            }).catch(() => {});
          }
        }
        MCP_BRIDGE.callTool('app_save_state', { ui_state: patch }, 2).catch(() => {});
      }
    }

    function startCollabSessionHeartbeat(getMetaFn) {
      if (collabState.sessionHeartbeatTimer) {
        clearInterval(collabState.sessionHeartbeatTimer);
        collabState.sessionHeartbeatTimer = null;
      }
      collabState.sessionHeartbeatTimer = setInterval(() => {
        if (!collabState.connected || collabState.manualDisconnect) return;
        const meta = typeof getMetaFn === 'function' ? getMetaFn() : null;
        if (meta && meta.token) saveCollabSessionMeta(meta);
      }, 120000);
    }

    function scheduleRelayReconnect(reason = '', customDelayMs = 0, { silent = false } = {}) {
      if (collabState.manualDisconnect) return;
      if (!collabState.apiBase || !collabState.token) return;
      collabState.relayWakePoll = null;
      if (collabState.relayPollTimer) {
        clearTimeout(collabState.relayPollTimer);
        collabState.relayPollTimer = null;
      }
      if (collabState.reconnectTimer) {
        clearTimeout(collabState.reconnectTimer);
        collabState.reconnectTimer = null;
      }
      collabState.connected = false;
      collabState.connecting = true;
      collabState.inFlight = null;
      collabState.relaySecret = '';
      collabState.relayOutbox = [];
      collabState.relaySending = false;
      const attempt = (collabState.relayReconnectAttempt || 0) + 1;
      collabState.relayReconnectAttempt = attempt;
      const isSilent = Boolean(silent && attempt <= 2);
      collabState.relaySilentReconnect = isSilent;
      const MAX_RETRIES = 36;
      if (attempt > MAX_RETRIES) {
        collabState.connecting = false;
        collabState.relaySilentReconnect = false;
        collabState.relayReconnectToastShown = false;
        collabUpdateUi();
        showToast('⚠ 协同房间长时间无响应，已暂停自动重连（点击 🌐 协同 可随时重新接入）');
        return;
      }
      const backoffSteps = [800, 1500, 2500, 4000, 6000, 8000];
      const delay = customDelayMs > 0
        ? customDelayMs
        : backoffSteps[Math.min(attempt - 1, backoffSteps.length - 1)];
      collabUpdateUi();
      if (!isSilent && reason && !collabState.relayReconnectToastShown) {
        collabState.relayReconnectToastShown = true;
        showToast(`🔄 ${reason}`);
      }
      collabState.reconnectTimer = setTimeout(() => {
        collabState.reconnectTimer = null;
        if (collabState.manualDisconnect || collabState.connected) return;
        collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
        connectCollabViaRelay(collabState.connectEpoch);
      }, delay);
    }

    if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
    if (collabNickInput) collabNickInput.value = collabState.user;

    function collabNormalizeOp(ops) {
      const out = [];
      for (const c of ops || []) {
        if (typeof c === 'number') {
          if (!Number.isFinite(c) || c === 0) continue;
          const prev = out[out.length - 1];
          if (typeof prev === 'number' && ((prev > 0 && c > 0) || (prev < 0 && c < 0))) {
            out[out.length - 1] = prev + c;
          } else {
            out.push(c);
          }
        } else if (typeof c === 'string' && c.length) {
          if (typeof out[out.length - 1] === 'string') out[out.length - 1] += c;
          else out.push(c);
        }
      }
      return out;
    }

    function collabOpBaseLen(ops) {
      let n = 0;
      for (const c of ops || []) {
        if (typeof c === 'number') n += c > 0 ? c : -c;
      }
      return n;
    }

    function collabIsNoop(ops) {
      for (const c of ops || []) {
        if (typeof c === 'string' && c.length) return false;
        if (typeof c === 'number' && c < 0) return false;
      }
      return true;
    }

    function collabComputeMinimalOp(oldText, newText) {
      const a = String(oldText ?? '');
      const b = String(newText ?? '');
      if (a === b) return a.length ? [a.length] : [];
      const minLen = Math.min(a.length, b.length);
      let p = 0;
      while (p < minLen && a.charCodeAt(p) === b.charCodeAt(p)) p++;
      let s = 0;
      const maxS = minLen - p;
      while (s < maxS && a.charCodeAt(a.length - 1 - s) === b.charCodeAt(b.length - 1 - s)) s++;
      const del = a.length - p - s;
      const ins = b.slice(p, b.length - s);
      const raw = [];
      if (p > 0) raw.push(p);
      if (del > 0) raw.push(-del);
      if (ins.length > 0) raw.push(ins);
      if (s > 0) raw.push(s);
      return collabNormalizeOp(raw);
    }

    function collabApplyOp(text, ops) {
      const src = String(text ?? '');
      let idx = 0;
      const parts = [];
      for (const c of ops || []) {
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

    function collabTransformOps(rawA, rawB) {
      const opsA = collabNormalizeOp(rawA);
      const opsB = collabNormalizeOp(rawB);
      const aPrime = [];
      const bPrime = [];
      let i1 = 0, i2 = 0;
      let op1 = opsA[i1++], op2 = opsB[i2++];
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
        if (op1 === undefined || op2 === undefined) break;
        if (op1 > 0 && op2 > 0) {
          const m = Math.min(op1, op2);
          aPrime.push(m);
          bPrime.push(m);
          op1 = op1 === m ? opsA[i1++] : op1 - m;
          op2 = op2 === m ? opsB[i2++] : op2 - m;
        } else if (op1 < 0 && op2 < 0) {
          const d1 = -op1, d2 = -op2, m = Math.min(d1, d2);
          op1 = d1 === m ? opsA[i1++] : -(d1 - m);
          op2 = d2 === m ? opsB[i2++] : -(d2 - m);
        } else if (op1 < 0 && op2 > 0) {
          const d1 = -op1, m = Math.min(d1, op2);
          aPrime.push(-m);
          op1 = d1 === m ? opsA[i1++] : -(d1 - m);
          op2 = op2 === m ? opsB[i2++] : op2 - m;
        } else if (op1 > 0 && op2 < 0) {
          const d2 = -op2, m = Math.min(op1, d2);
          bPrime.push(-m);
          op1 = op1 === m ? opsA[i1++] : op1 - m;
          op2 = d2 === m ? opsB[i2++] : -(d2 - m);
        }
      }
      return [collabNormalizeOp(aPrime), collabNormalizeOp(bPrime)];
    }

    function collabTransformIndex(index, ops) {
      let oldPos = 0, newPos = 0;
      const target = Math.max(0, Number(index) || 0);
      for (const c of ops || []) {
        if (typeof c === 'string') {
          if (oldPos <= target) newPos += c.length;
        } else if (c > 0) {
          if (target <= oldPos + c) return newPos + (target - oldPos);
          oldPos += c;
          newPos += c;
        } else if (c < 0) {
          const del = -c;
          if (target <= oldPos + del) return newPos;
          oldPos += del;
        }
      }
      return newPos;
    }

    function collabCanEdit() {
      return collabState.role === 'owner' || collabState.role === 'editor';
    }

    function collabIsDraftMode() {
      const activeRoom = Boolean(collabState.connected || collabState.relaySilentReconnect || collabState.wsSilentReconnect);
      return Boolean(activeRoom && collabState.mode === 'draft' && collabCanEdit());
    }

    function collabNeedsHttpRelay(wsUrl) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return false;
      const proto = (typeof window !== 'undefined' && window.location && window.location.protocol) || '';
      const isNonHttpPage = Boolean(proto && proto !== 'http:');
      return Boolean(isNonHttpPage && String(wsUrl || '').toLowerCase().startsWith('ws://'));
    }

    async function collabProxyRequest(url, { method = 'POST', payload = null, timeout = 25 } = {}) {
      const target = String(url || '');
      const isDirectGuestPage = Boolean(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl);
      const proto = (typeof window !== 'undefined' && window.location && window.location.protocol) || '';
      let isCrossOrigin = false;
      try {
        const curOrigin = (typeof window !== 'undefined' && window.location && window.location.origin) || '';
        if (curOrigin && /^https?:\/\//i.test(target)) {
          isCrossOrigin = new URL(target).origin !== curOrigin;
        }
      } catch (_) {}
      const useProxy = Boolean(
        !isDirectGuestPage
        && IS_MCP_APP
        && MCP_BRIDGE
        && (
          collabState.transport === 'relay'
          || Boolean(collabState.remoteRpcUrl)
          || isCrossOrigin
          || (Boolean(proto && proto !== 'http:') && target.startsWith('http://'))
        )
      );
      if (useProxy) {
        const res = await MCP_BRIDGE.callTool(
          'app_collab_proxy',
          {
            url: target,
            method,
            token: collabState.token || '',
            payload: payload || undefined,
            timeout,
          },
          8,
        );
        if (!res || typeof res !== 'object') return { ok: false, error: 'Relay failed' };
        if (res.ok === false) {
          const inner = res.data && typeof res.data === 'object' ? res.data : {};
          return { ...inner, ok: false, status: res.status || 0, error: res.error || inner.error || 'Relay failed' };
        }
        if (res.data && typeof res.data === 'object') return res.data;
        return res;
      }
      const opts = {
        method,
        headers: { 'X-Collab-Token': collabState.token || '' },
      };
      if (method === 'POST') {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(payload || {});
      }
      const resp = await fetch(target, opts);
      const parsed = await resp.json().catch(() => ({ ok: false, error: 'Invalid response' }));
      if (!resp.ok && parsed && typeof parsed === 'object' && parsed.status === undefined) {
        parsed.status = resp.status;
      }
      return parsed;
    }

    function collabRelayFlushOutbox() {
      if (collabState.transport !== 'relay' || !collabState.connected || !collabState.clientId || !collabState.apiBase) return;
      if (collabState.relaySending || !collabState.relayOutbox || !collabState.relayOutbox.length) return;
      const epoch = collabState.connectEpoch;
      const batch = collabState.relayOutbox.splice(0, collabState.relayOutbox.length);
      const hadOp = batch.some((m) => m && m.type === 'op');
      collabState.relaySending = true;
      collabProxyRequest(collabState.apiBase + '/relay', {
        method: 'POST',
        payload: { action: 'send', clientId: collabState.clientId, relaySecret: collabState.relaySecret || '', messages: batch, hidden: Boolean(document.hidden) },
        timeout: 15,
      })
        .then((res) => {
          if (epoch !== collabState.connectEpoch) return;
          if (res && res.expired) {
            collabState.inFlight = null;
            scheduleRelayReconnect('协同会话已过期，正在自动重连…', 250, { silent: true });
            return;
          }
          if (res && res.status === 403) {
            handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
            return;
          }
          if (!res || (res.ok === false && !Array.isArray(res.messages))) {
            if (hadOp) collabState.inFlight = null;
            if (res && res.status === 404) {
              handleForcedCollabEjection('协同房间已关闭');
            } else if (collabState.connected) {
              scheduleRelayReconnect('协同中继发送失败，正在自动重连…');
            }
            return;
          }
          if (res && Array.isArray(res.messages)) {
            for (const m of res.messages) collabHandleServerMsg(m);
          }
        })
        .catch(() => {
          if (epoch !== collabState.connectEpoch) return;
          if (hadOp) collabState.inFlight = null;
          if (collabState.connected && !collabState.manualDisconnect) {
            scheduleRelayReconnect('协同中继网络异常，正在自动重连…');
          }
        })
        .finally(() => {
          if (epoch !== collabState.connectEpoch) return;
          collabState.relaySending = false;
          if (collabState.connected && collabState.relayOutbox && collabState.relayOutbox.length) {
            collabRelayFlushOutbox();
          }
        });
    }

    function broadcastCollabEvent(eventType, extra = {}) {
      if (!eventType || typeof collabState === 'undefined' || !collabState.connected) return false;
      return collabSendWs({ type: String(eventType), ...extra });
    }

    function collabSendWs(obj) {
      if (collabState.transport === 'relay') {
        if (!collabState.connected || !collabState.clientId) return false;
        if (!collabState.relayOutbox) collabState.relayOutbox = [];
        collabState.relayOutbox.push(obj);
        collabRelayFlushOutbox();
        return true;
      }
      if (!collabState.ws || collabState.ws.readyState !== WebSocket.OPEN) return false;
      try {
        collabState.ws.send(JSON.stringify(obj));
        return true;
      } catch (_) {
        return false;
      }
    }

    function collabFlushNow() {
      if (!collabState.connected || collabState.mode !== 'live' || !collabState.file) return;
      collabPumpLocalOps();
      collabSendWs({ type: 'flush', file: collabState.file });
    }

    function collabUpdateUi() {
      const online = collabState.connected;
      const visualOnline = Boolean(online || collabState.relaySilentReconnect || collabState.wsSilentReconnect);
      const isDraft = collabIsDraftMode();
      const uniqueMembers = dedupeCollabMembers(collabState.members);
      const memberCount = uniqueMembers.length;

      if (collabMenuBtn) {
        if (visualOnline) {
          collabMenuBtn.textContent = isDraft
            ? `📝 草稿 · ${Math.max(1, memberCount)}人`
            : `🟢 协同 · ${Math.max(1, memberCount)}人`;
          collabMenuBtn.classList.add('active');
        } else if (collabState.connecting && collabState.token) {
          collabMenuBtn.textContent = '🔄 协同重连中';
          collabMenuBtn.classList.add('active');
        } else {
          collabMenuBtn.textContent = '🌐 协同';
          collabMenuBtn.classList.remove('active');
        }
      }
      if (collabStatusDot) {
        collabStatusDot.classList.toggle('online', visualOnline && !isDraft);
        collabStatusDot.classList.toggle('draft', visualOnline && isDraft);
      }
      if (collabStatusLabel) {
        collabStatusLabel.textContent = visualOnline
          ? `已接入房间 ${collabState.roomId}（${memberCount} 人在线）`
          : (collabState.connecting ? '正在连接协同房间...' : '单机模式（未连接房间）');
      }
      if (collabRoleBadge) {
        collabRoleBadge.style.display = visualOnline ? 'inline-block' : 'none';
        collabRoleBadge.textContent = collabState.role || 'viewer';
      }
      if (collabRoomMeta) {
        const lanAlive = Boolean(typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running);
        collabRoomMeta.textContent = visualOnline
          ? `论文：${collabState.roomTitle || collabState.roomId} · 编译沙箱：${collabState.sandboxMode || 'local'} · 当前文件版本 rev ${collabState.rev}`
          : (lanAlive
            ? `本机局域网房间运行中（端口 ${lanRoomState.port}），点击下方「🔗 接入房间」即可实时同步在线成员与光标。`
            : '同实验室局域网可直接点下方「🏠 一键开房」，或粘贴他人分享的邀请链接加入。');
      }
      if (collabOnlineSection) collabOnlineSection.style.display = visualOnline ? 'flex' : 'none';
      if (collabConnectForm) collabConnectForm.style.display = visualOnline ? 'none' : 'flex';
      if (typeof collabLanAttachBtn !== 'undefined' && collabLanAttachBtn && typeof lanRoomState !== 'undefined' && lanRoomState) {
        const showAttach = Boolean(lanRoomState.running && !visualOnline && !collabState.connecting && !collabState.remoteRpcUrl);
        collabLanAttachBtn.style.display = showAttach ? 'inline-flex' : 'none';
      }

      if (collabModeLiveBtn) {
        collabModeLiveBtn.classList.toggle('active', !isDraft);
      }
      if (collabModeDraftBtn) {
        collabModeDraftBtn.classList.toggle('active', isDraft);
        collabModeDraftBtn.disabled = !collabCanEdit();
      }
      if (collabDraftBox) {
        collabDraftBox.classList.toggle('open', visualOnline && isDraft);
      }
      if (texDraftBanner) {
        texDraftBanner.classList.toggle('open', visualOnline && isDraft);
        texDraftBanner.classList.toggle('conflict', Boolean(collabState.draftHasConflict));
      }
      if (texDraftBannerText && visualOnline && isDraft) {
        if (collabState.draftHasConflict) {
          texDraftBannerText.textContent = '⚠ 三路合并检测到重叠行冲突：请先清理编辑器中的 <<<<<<< / ======= / >>>>>>> 标记后再点击合并提交';
        } else {
          const behind = collabState.draftBehindBy > 0 ? `（公共稿已前进 ${collabState.draftBehindBy} 个版本）` : '';
          texDraftBannerText.textContent = `📝 异步个人草稿模式${behind} · 修改仅对自己可见，可独立预览 PDF 后合并`;
        }
      }
      if (collabDraftInfo && visualOnline && isDraft) {
        collabDraftInfo.textContent = collabState.draftHasConflict
          ? '存在合并冲突标记，清理后再次点击「🔀 合并提交」'
          : (collabState.draftBehindBy > 0
            ? `个人草稿落后公共稿 ${collabState.draftBehindBy} 个版本，提交时将自动三路合并`
            : '个人草稿模式：可随时保存草稿或独立编译预览 PDF');
      }

      // Compute stable display labels once over all uniqueMembers so popover and editor strip keep identical #1/#2 numbering
      const totalUnnamedRemotes = uniqueMembers.filter((m) => !m.isMe && isGenericCollabNick(m.user)).length;
      const memberDisplayNames = new Map();
      const unnamedRemoteMembers = new Set();
      let globalUnnamedSeq = 0;
      for (const m of uniqueMembers) {
        let label = m.user || 'User';
        if (!m.isMe && isGenericCollabNick(label)) {
          unnamedRemoteMembers.add(m);
          globalUnnamedSeq += 1;
          if (totalUnnamedRemotes > 1) {
            label = `${label} #${globalUnnamedSeq}`;
          }
        }
        memberDisplayNames.set(m, label);
      }

      // Render deduplicated online collaborator chips in both popover and editor strip
      const renderChipsInto = (container, filterSameFile) => {
        if (!container) return;
        container.textContent = '';
        const list = uniqueMembers.filter((m) => {
          if (!filterSameFile) return true;
          if (m.isMe) return false;
          return !collabState.file || !m.file || m.file === collabState.file || (Array.isArray(m.files) && m.files.includes(collabState.file));
        });
        if (!list.length) {
          if (!filterSameFile) {
            const empty = document.createElement('span');
            empty.className = 'muted';
            empty.textContent = '暂无其他在线协作者';
            container.appendChild(empty);
          } else {
            container.classList.remove('open');
          }
          return;
        }
        if (filterSameFile) {
          container.classList.add('open');
          const lbl = document.createElement('span');
          lbl.textContent = '同屏协作者:';
          container.appendChild(lbl);
        }
        for (const m of list) {
          const chip = document.createElement('span');
          chip.className = 'collab-member-chip';
          const isMe = Boolean(m.isMe);
          const swatch = document.createElement('span');
          swatch.className = 'collab-member-swatch';
          swatch.style.background = m.color || '#6aa1ff';
          chip.appendChild(swatch);
          const displayName = memberDisplayNames.get(m) || m.user || 'User';
          const isUnnamedRemote = unnamedRemoteMembers.has(m);
          const loc = m.file ? ` · ${m.file.split('/').pop()}:L${m.line || 1}` : '';
          const modeTag = m.mode === 'draft' ? ' [草稿]' : '';
          const txt = document.createElement('span');
          txt.textContent = `${displayName}${isMe ? ' (我)' : ''}${loc}${modeTag}`;
          chip.appendChild(txt);
          const winHint = (m.connections && m.connections > 1) ? `（共 ${m.connections} 个窗口在线，已自动合并）` : '';
          const nickHint = isUnnamedRemote ? '（未设置昵称的远端协作者，可在面板底部修改昵称）' : '';
          if (isMe) {
            chip.title = winHint ? `你当前在 ${m.connections} 个窗口/面板中打开了本协同房间（已自动合并显示）` : '当前窗口';
          } else if (m.file) {
            chip.title = `点击跳转到 ${displayName} 正在编辑的 ${m.file} 第 ${m.line || 1} 行${winHint}${nickHint}`;
            chip.onclick = async () => {
              if (currentTex && currentTex.tex_rel !== m.file) {
                if (typeof collabIsDraftMode === 'function' && collabIsDraftMode() && texDirty) {
                  const okSave = await collabSaveDraft();
                  if (!okSave) return;
                } else {
                  collabFlushNow();
                }
                await loadTex(false, false, m.file);
              }
              if (typeof jumpToTexLine === 'function') {
                jumpToTexLine(m.line || 1, m.line || 1, null, true);
              }
              if (collabPopover) collabPopover.classList.remove('open');
            };
          } else if (winHint || nickHint) {
            chip.title = `${displayName}${winHint}${nickHint}`;
          }
          container.appendChild(chip);
        }
      };
      renderChipsInto(collabMembersList, false);
      if (texCollabStrip) {
        if (visualOnline) renderChipsInto(texCollabStrip, true);
        else { texCollabStrip.textContent = ''; texCollabStrip.classList.remove('open'); }
      }

      // Render role invite copy buttons
      if (collabInviteBox && collabInviteBtns) {
        const entries = Object.entries(collabState.inviteLinks || {});
        collabInviteBtns.textContent = '';
        if (visualOnline && entries.length) {
          collabInviteBox.style.display = 'flex';
          const labels = {
            owner: '🔑 Owner',
            editor: '✏ Editor (协作编辑)',
            commenter: '💬 Commenter (批注)',
            viewer: '👁 Viewer (只读)',
          };
          for (const [rk, link] of entries) {
            const btn = document.createElement('button');
            btn.textContent = labels[rk] || rk;
            btn.title = link;
            btn.onclick = async () => {
              if (await copyTextToClipboard(link)) {
                showToast(`已复制 ${rk} 权限邀请链接`);
                return;
              }
              showToast(`邀请链接: ${link}`);
            };
            collabInviteBtns.appendChild(btn);
          }
        } else {
          collabInviteBox.style.display = 'none';
        }
      }

      // Enforce UI read-only/role gates cleanly so viewer/commenter guests never diverge locally
      const inRoomGate = Boolean(
        visualOnline
        || collabState.remoteRpcUrl
        || (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)
      );
      const canEditNow = !inRoomGate || collabCanEdit();
      const canCommentNow = !inRoomGate || collabState.role !== 'viewer';
      const isOwnerNow = !inRoomGate || collabState.role === 'owner';
      if (texTextarea && currentTex && currentTex.available) {
        texTextarea.readOnly = !canEditNow;
      }
      if (texSaveBtn) texSaveBtn.disabled = !canEditNow || texSaving;
      if (texCompileBtn) texCompileBtn.disabled = !canEditNow || texCompiling;
      if (texNewFileBtn) texNewFileBtn.disabled = !canEditNow;
      if (texUploadAssetBtn) texUploadAssetBtn.disabled = !canEditNow;
      if (texReplaceOneBtn) texReplaceOneBtn.disabled = !canEditNow;
      if (texReplaceAllBtn) texReplaceAllBtn.disabled = !canEditNow;
      if (texAssetInsertBtn) texAssetInsertBtn.disabled = !canEditNow;
      if (authorClearBtn) authorClearBtn.disabled = !canEditNow;
      if (lockMenuBtn) lockMenuBtn.disabled = !isOwnerNow;
      if (gitPullBtn) gitPullBtn.disabled = !isOwnerNow;
      if (gitPushBtn) gitPushBtn.disabled = !isOwnerNow;
      if (commentCreateBtn) commentCreateBtn.disabled = !canCommentNow;
      if (commentNewText) commentNewText.disabled = !canCommentNow;
    }

    function collabJoinActiveFile() {
      if (!collabState.connected || !currentTex || !currentTex.available) return;
      const rel = currentTex.tex_rel || currentTex.tex || '';
      if (!rel) return;
      collabState.file = rel;
      collabState.fileReady = false;
      collabState.inFlight = null;
      collabState.draftHasConflict = false;
      collabState.draftConflictRev = null;
      collabSendWs({ type: 'join_file', file: rel });
      collabScheduleCursorBroadcast();
    }

    function collabPumpLocalOps() {
      if (!collabState.connected || collabState.mode !== 'live' || !collabCanEdit()) return;
      if (!texTextarea || !collabState.file || !collabState.fileReady || collabState.inFlight || collabState.applyingRemote) return;
      const cur = texTextarea.value.replace(/\r\n/g, '\n');
      if (cur === collabState.syncedText) return;
      const op = collabComputeMinimalOp(collabState.syncedText, cur);
      if (collabIsNoop(op)) {
        collabState.syncedText = cur;
        return;
      }
      const seq = collabState.seq++;
      collabState.inFlight = { seq, op, afterText: cur };
      collabSendWs({
        type: 'op',
        file: collabState.file,
        baseRev: collabState.rev,
        op,
        seq,
      });
    }

    function collabOnLocalTexInput() {
      if (!collabState.connected) return;
      if (collabState.mode === 'live' && collabCanEdit()) {
        collabPumpLocalOps();
      }
      collabScheduleCursorBroadcast();
    }

    function collabScheduleCursorBroadcast() {
      if (!collabState.connected) return;
      if (collabState.cursorTimer) clearTimeout(collabState.cursorTimer);
      collabState.cursorTimer = setTimeout(() => {
        collabState.cursorTimer = null;
        if (!collabState.connected) return;
        let line = 1, col = 1, selStart = 0, selEnd = 0;
        if (texTextarea) {
          selStart = texTextarea.selectionStart || 0;
          selEnd = texTextarea.selectionEnd || 0;
          const before = texTextarea.value.slice(0, selStart);
          const parts = before.split('\n');
          line = parts.length;
          col = parts[parts.length - 1].length + 1;
        }
        collabSendWs({
          type: 'cursor',
          user: collabState.user,
          file: collabState.file || (currentTex && currentTex.tex_rel) || '',
          line,
          col,
          selStart,
          selEnd,
          mode: collabState.mode,
        });
      }, 120);
    }

    function collabApplyRemoteOpToEditor(remoteOp) {
      if (!texTextarea) return;
      const prevSynced = collabState.syncedText;
      if (collabOpBaseLen(remoteOp) !== prevSynced.length) {
        // Length mismatch safety fallback: ask server to re-init
        if (collabState.file) collabSendWs({ type: 'join_file', file: collabState.file });
        return;
      }
      collabState.syncedText = collabApplyOp(prevSynced, remoteOp);
      if (collabState.mode !== 'live') return;

      const curVal = texTextarea.value.replace(/\r\n/g, '\n');
      if (!collabCanEdit()) {
        const oldScroll = texTextarea.scrollTop;
        collabState.applyingRemote = true;
        try {
          texTextarea.value = collabState.syncedText;
          texTextarea.scrollTop = oldScroll;
          if (texGutter) texGutter.scrollTop = oldScroll;
          syncTexHighlightScroll();
          texDirty = false;
          scheduleRenderTexGutter(100);
          scheduleRenderTexHighlight(20);
        } finally {
          collabState.applyingRemote = false;
        }
        return;
      }
      let applyToTextarea = remoteOp;

      if (collabState.inFlight) {
        const prevAfterInFlight = collabState.inFlight.afterText;
        const [msgAfterInFlight, inFlightPrime] = collabTransformOps(remoteOp, collabState.inFlight.op);
        collabState.inFlight.op = inFlightPrime;
        collabState.inFlight.afterText = collabApplyOp(collabState.syncedText, inFlightPrime);
        const bufferedOp = collabComputeMinimalOp(prevAfterInFlight, curVal);
        const [msgAfterAll] = collabTransformOps(msgAfterInFlight, bufferedOp);
        applyToTextarea = msgAfterAll;
      } else if (curVal !== prevSynced) {
        const localUnacked = collabComputeMinimalOp(prevSynced, curVal);
        const [msgPrime] = collabTransformOps(remoteOp, localUnacked);
        applyToTextarea = msgPrime;
      }

      const oldStart = texTextarea.selectionStart || 0;
      const oldEnd = texTextarea.selectionEnd || 0;
      const oldScroll = texTextarea.scrollTop;
      const nextVal = collabApplyOp(curVal, applyToTextarea);
      const newStart = collabTransformIndex(oldStart, applyToTextarea);
      const newEnd = collabTransformIndex(oldEnd, applyToTextarea);

      collabState.applyingRemote = true;
      try {
        texTextarea.value = nextVal;
        texTextarea.setSelectionRange(newStart, newEnd);
        texTextarea.scrollTop = oldScroll;
        if (texGutter) texGutter.scrollTop = oldScroll;
        syncTexHighlightScroll();
        scheduleRenderTexGutter(100);
        scheduleRenderTexHighlight(20);
      } finally {
        collabState.applyingRemote = false;
      }
    }

    async function collabDraftApi(payload) {
      if (!collabState.apiBase) throw new Error('当前未连接到协同服务端');
      const isBuild = payload && payload.action === 'compile_preview';
      return await collabProxyRequest(collabState.apiBase + '/draft', {
        method: 'POST',
        payload: {
          user: collabState.user,
          rel_path: collabState.file || (currentTex && currentTex.tex_rel) || '',
          client_id: collabState.clientId,
          ...payload,
        },
        timeout: isBuild ? 110 : 25,
      });
    }

    async function collabSetMode(nextMode, { skipDirtyPrompt = false } = {}) {
      if (!collabState.connected) return;
      if (nextMode === 'draft' && !collabCanEdit()) {
        showToast(`当前角色 (${collabState.role}) 无编辑权限`);
        return;
      }
      if (nextMode === collabState.mode) return;
      let autoSavedDraft = false;
      if (nextMode === 'live' && collabState.mode === 'draft' && texDirty && !skipDirtyPrompt) {
        // Auto-save private draft non-destructively (avoids window.confirm traps in sandboxed webviews)
        const savedOk = await collabSaveDraft();
        if (!savedOk) return;
        autoSavedDraft = true;
      }
      if (nextMode === 'draft') {
        // Flush pending live OT edits BEFORE flipping mode away from 'live'
        collabFlushNow();
      }
      collabState.mode = nextMode;
      collabState.draftHasConflict = false;
      collabState.draftConflictRev = null;
      collabScheduleCursorBroadcast();
      if (nextMode === 'draft') {
        try {
          const d = await collabDraftApi({ action: 'get' });
          if (d && d.ok && d.hasDraft && texTextarea) {
            collabState.draftBehindBy = d.behindBy || 0;
            texTextarea.value = d.content || '';
            texDirty = false;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
            showToast(`已切换至个人草稿模式并恢复未提交草稿 (${collabState.file})`);
          } else {
            collabState.draftBehindBy = 0;
            showToast('已切换至异步个人草稿模式：修改仅对自己可见');
          }
        } catch (e) {
          showToast('切换草稿模式失败: ' + (e?.message || e));
        }
      } else {
        if (texTextarea) {
          texTextarea.value = collabState.syncedText;
          texDirty = false;
          scheduleRenderTexGutter(60);
          scheduleRenderTexHighlight(20);
        }
        if (collabState.file) collabSendWs({ type: 'join_file', file: collabState.file });
        showToast(autoSavedDraft ? '💾 已自动保存个人草稿，并切回实时同屏协同模式' : '已切回实时同屏协同模式');
      }
      collabUpdateUi();
    }

    async function collabSaveDraft() {
      if (!texTextarea) return false;
      try {
        const res = await collabDraftApi({ action: 'save', content: texTextarea.value });
        if (!res || !res.ok) {
          showToast('保存个人草稿失败: ' + (res?.error || 'unknown'));
          return false;
        }
        collabState.draftBehindBy = res.behindBy || 0;
        texDirty = false;
        updateTexStatusHeader();
        collabUpdateUi();
        showToast(`💾 个人草稿已保存 (${res.relPath})`);
        return true;
      } catch (e) {
        showToast('保存个人草稿异常: ' + (e?.message || e));
        return false;
      }
    }

    async function collabIsolatedCompile({ cleanCache = false } = {}) {
      if (!texTextarea || texCompiling) return;
      if (!collabState.connected || !collabState.apiBase) return;
      const isDraft = typeof collabIsDraftMode === 'function' && collabIsDraftMode();
      if (isDraft) {
        const savedDraftOk = await collabSaveDraft();
        if (!savedDraftOk) return;
      } else if (typeof collabFlushNow === 'function') {
        collabFlushNow();
      }
      const activeRel = (currentTex && (currentTex.tex_rel || currentTex.tex)) || undefined;
      const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');
      texCompiling = true;
      liveDot.classList.add('updating');
      updateTexStatusHeader();
      showToast(`👤 正在个人隔离沙箱中${cleanCache ? '清缓存重编' : '增量独立编译'}（不影响其他协作者）...`);
      try {
        const curNorm = texTextarea.value.replace(/\r\n/g, '\n');
        const startRev = collabState.rev;
        const startFile = activeRel || '';
        const otSyncedNow = Boolean(
          !isDraft
          && collabState.file === startFile
          && !collabState.inFlight
          && curNorm === collabState.syncedText
        );
        const sendInlineContent = Boolean(!isDraft && texDirty && !otSyncedNow);
        const res = await collabProxyRequest(collabState.apiBase + '/compile', {
          method: 'POST',
          payload: {
            action: 'compile',
            user: collabState.user,
            client_id: collabState.clientId || undefined,
            tex_rel: activeRel,
            content: sendInlineContent ? texTextarea.value : undefined,
            expected_mtime: (sendInlineContent && currentTex && !texConflictPending) ? (currentTex.mtime || undefined) : undefined,
            force: Boolean(texConflictPending),
            engine: chosenEngine,
            run_bibtex: 'auto',
            clean_cache: Boolean(cleanCache),
            use_draft_overlay: isDraft,
          },
          timeout: 115,
        });
        if (res && res.busy) {
          showToast(res.error || '⏳ 你的上一次独立编译仍在进行中，请稍候…');
          return;
        }
        if (res && res.conflict) {
          texConflictPending = true;
          updateTexStatusHeader();
          showToast(res.error || '磁盘文件已变动，请先确认覆盖或重读');
          return;
        }
        if (!res || !res.ok) {
          renderTexDiagnostics(res?.errors || [{ line: null, message: res?.error || '独立编译失败' }], [], null, res?.log_tail || '', true);
          showToast('个人独立编译失败: ' + (res?.error || '请查看日志（不影响其他协作者）'));
          return;
        }
        if (res.tex_mtime) {
          if (currentTex) currentTex.mtime = res.tex_mtime;
          if (currentMeta) currentMeta.tex_mtime = res.tex_mtime;
        }
        const stillSameEditor = Boolean(texTextarea && texTextarea.value.replace(/\r\n/g, '\n') === curNorm);
        const noNewOt = collabState.rev === startRev && collabState.file === startFile;
        if (res.collab_rev !== undefined && Number.isInteger(Number(res.collab_rev)) && stillSameEditor && noNewOt && !res.preserved_concurrent_ot) {
          collabState.rev = Number(res.collab_rev);
          collabState.syncedText = curNorm;
        }
        if (stillSameEditor && noNewOt && !res.preserved_concurrent_ot) {
          texDirty = false;
          texConflictPending = false;
        }
        renderTexDiagnostics([], [], [], res.log_tail || '', false);
        if (Array.isArray(res.pages) && res.pages.length) {
          enterUserBuildPdfMode(res);
        }
        const cacheTag = res.cache_hit ? '增量缓存' : '首次构建';
        const pubTag = res.published_shared ? '已同步公共稿' : '不影响他人';
        showToast(`✅ 个人独立编译完成 (${res.elapsed_sec || 0}s · ${cacheTag} · ${pubTag})`);
      } catch (e) {
        showToast('个人独立编译异常: ' + (e?.message || e));
      } finally {
        texCompiling = false;
        setTimeout(() => liveDot.classList.remove('updating'), 350);
        updateTexStatusHeader();
      }
    }

    async function loadCollabPreviewPageImage(baseUrl, imgEl, expectedEpoch = null) {
      if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
      try {
        const sc = await collabProxyRequest(baseUrl, { method: 'GET', timeout: 30 });
        if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
        if (!sc || typeof sc !== 'object') return;
        let svgText = sc.svg || '';
        const firstChunk = sc.svg_gz_chunk || sc.chunk_b64 || '';
        if (!svgText && sc.encoding === 'svg+gzip' && sc.svg_gz_b64) {
          svgText = await decodeGzipBase64ToText(sc.svg_gz_b64);
        } else if (!svgText && sc.encoding === 'svg+gzip+chunked' && firstChunk && Number(sc.total_chunks) > 0) {
          const total = Number(sc.total_chunks) || 1;
          const cid = String(sc.chunk_id || '');
          const parts = [String(firstChunk)];
          const sep = baseUrl.includes('?') ? '&' : '?';
          for (let ci = 1; ci < total; ci += 1) {
            if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
            const cUrl = `${baseUrl}${sep}chunk_idx=${ci}${cid ? '&chunk_id=' + encodeURIComponent(cid) : ''}`;
            const nxt = await collabProxyRequest(cUrl, { method: 'GET', timeout: 30 });
            const nxtChunk = nxt && (nxt.svg_gz_chunk || nxt.chunk_b64);
            if (!nxtChunk || (cid && nxt.chunk_id && nxt.chunk_id !== cid)) return;
            parts.push(String(nxtChunk));
          }
          svgText = await decodeGzipBase64ToText(parts.join(''));
        }
        if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
        if (svgText) {
          const blob = new Blob([svgText], { type: 'image/svg+xml;charset=utf-8' });
          const u = URL.createObjectURL(blob);
          if (typeof activeBlobUrls !== 'undefined') activeBlobUrls.add(u);
          imgEl.src = u;
          return;
        }
        if (sc.encoding === 'png_fallback' && sc.png_b64) {
          imgEl.src = `data:${sc.mime_type || 'image/png'};base64,${sc.png_b64}`;
        }
      } catch (_) {}
    }

    function observeCollabPreviewCards(cards, epoch, focusPage = 1) {
      if (!Array.isArray(cards) || !cards.length) return;
      const loadCard = (card) => {
        if (!card || card.dataset.previewLoaded === '1' || card.dataset.previewLoading === '1') return;
        const url = card.dataset.previewUrl || '';
        const img = card.querySelector('img');
        if (!url || !img) return;
        card.dataset.previewLoading = '1';
        loadCollabPreviewPageImage(url, img, epoch).finally(() => {
          delete card.dataset.previewLoading;
          if (img.src) card.dataset.previewLoaded = '1';
        });
      };
      if (typeof IntersectionObserver !== 'undefined') {
        if (mcpPageObserver) {
          try { mcpPageObserver.disconnect(); } catch (_) {}
        }
        mcpPageObserver = new IntersectionObserver((entries) => {
          entries.forEach((entry) => {
            if (entry.isIntersecting) loadCard(entry.target);
          });
        }, { root: viewer, rootMargin: '420px 0px' });
        cards.forEach((c) => mcpPageObserver.observe(c));
      } else {
        cards.forEach((c) => loadCard(c));
        return;
      }
      const focusIdx = Math.max(0, Math.min(cards.length - 1, (Number(focusPage) || 1) - 1));
      const eagerIndices = [];
      for (const idx of [focusIdx, focusIdx + 1, focusIdx - 1]) {
        if (idx >= 0 && idx < cards.length && !eagerIndices.includes(idx)) eagerIndices.push(idx);
      }
      eagerIndices.forEach((idx) => loadCard(cards[idx]));
    }

    function enterUserBuildPdfMode(info) {
      if (!info || !Array.isArray(info.pages) || !info.pages.length) return;
      const anchor = captureViewerScrollAnchor();
      const keepPg = Math.max(1, Math.min(info.pages.length, anchor.page || currentPage || 1));
      const prevPg = (diffPdfState && diffPdfState.prevPage) ? diffPdfState.prevPage : keepPg;
      const lockSeq = ++viewerScrollLockSeq;
      diffPdfState = { ...info, active: true, isUserBuild: true, prevPage: prevPg };
      suppressAutoFollowBriefly(900);
      if (diffPdfBanner && diffPdfBannerText) {
        const modeTag = info.published_shared ? '已同步公共 PDF' : '独立视图（不影响他人）';
        const cacheTag = info.cache_hit ? '增量' : '全量';
        diffPdfBannerText.textContent = `👤 个人独立编译 (${info.user || collabState.user} · ${info.pages.length} 页 · ${info.elapsed_sec || 0}s · ${cacheTag} · ${modeTag})`;
        diffPdfBanner.classList.add('open');
      }
      if (publishSharedPdfBtn) {
        publishSharedPdfBtn.style.display = info.published_shared ? 'none' : 'inline-flex';
      }
      if (cleanCacheRecompileBtn) {
        cleanCacheRecompileBtn.style.display = 'inline-flex';
      }
      if (exitDiffPdfBtn) {
        exitDiffPdfBtn.textContent = '📄 切回公共 PDF';
      }

      const w = computePageWidth(anchor ? anchor.pageWidth : 0);
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      const epoch = fileSwitchEpoch;
      revokeAllBlobUrls();
      pageCountEl.textContent = info.pages.length;
      pageInput.max = info.pages.length;
      const uName = info.user || collabState.user || 'Collaborator';
      const cards = [];
      const frag = document.createDocumentFragment();
      info.pages.forEach((p, i) => {
        const rawW = Number(p && p.w);
        const rawH = Number(p && p.h);
        const pw = (Number.isFinite(rawW) && rawW > 0) ? rawW : 612;
        const ph = (Number.isFinite(rawH) && rawH > 0) ? rawH : 792;
        const card = document.createElement('div');
        card.className = 'page-card';
        card.dataset.page = String(i + 1);
        card.dataset.pw = String(pw);
        card.dataset.ph = String(ph);
        card.style.width = w + 'px';
        card.style.setProperty('--page-scale', (w / pw).toFixed(5));
        card.style.aspectRatio = `${pw} / ${ph}`;
        const img = document.createElement('img');
        img.draggable = false;
        img.alt = `User Build Page ${i + 1}`;
        const overlay = document.createElement('div');
        overlay.className = 'page-overlay';
        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `MY BUILD ${i + 1} / ${info.pages.length}`;
        card.appendChild(img);
        card.appendChild(overlay);
        card.appendChild(badge);
        card.addEventListener('dblclick', (ev) => {
          const rect = card.getBoundingClientRect();
          if (!rect.width || !rect.height) return;
          const nx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
          const ny = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));
          runSynctexInverse(i + 1, nx * pw, ny * ph, nx, ny);
        });
        card.dataset.previewUrl = `${collabState.apiBase}/user_pdf/page/${i}.svg?user=${encodeURIComponent(uName)}&v=${encodeURIComponent(info.pdf_mtime || Date.now())}`;
        frag.appendChild(card);
        cards.push(card);
      });
      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (typeof viewerInner.replaceChildren === 'function') {
        viewerInner.replaceChildren(frag);
      } else {
        viewerInner.textContent = '';
        viewerInner.appendChild(frag);
      }
      if (isViewerLayoutVisible() && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: false, skipIfHidden: true });
      }
      const restoredPg = restoreViewerScrollAnchor(anchor);
      observeCollabPreviewCards(cards, epoch, restoredPg);
      if (!isViewerLayoutVisible()) {
        pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
      } else {
        pendingViewportRestore = null;
        requestAnimationFrame(() => {
          if (epoch === fileSwitchEpoch && lockSeq === viewerScrollLockSeq) {
            if (!isViewerLayoutVisible()) {
              pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
              return;
            }
            if (cardsNeedZoomSync()) {
              applyZoom({ preserveScroll: false, skipIfHidden: true });
            }
            restoreViewerScrollAnchor(anchor);
            captureViewerScrollAnchor();
          }
        });
      }
    }


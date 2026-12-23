    // ---- One-Click Local LAN Collab Room Controller ----
    const collabLanBox = document.getElementById('collabLanBox');
    const collabLanStatus = document.getElementById('collabLanStatus');
    const collabLanPortInput = document.getElementById('collabLanPortInput');
    const collabLanStartBtn = document.getElementById('collabLanStartBtn');
    var collabLanAttachBtn = document.getElementById('collabLanAttachBtn');
    const collabLanStopBtn = document.getElementById('collabLanStopBtn');
    const collabLanActivePanel = document.getElementById('collabLanActivePanel');
    const collabLanIpSelect = document.getElementById('collabLanIpSelect');
    const collabLanEditorPreview = document.getElementById('collabLanEditorPreview');
    const collabLanOpenBrowserBtn = document.getElementById('collabLanOpenBrowserBtn');
    const collabLanRotateBtn = document.getElementById('collabLanRotateBtn');
    const collabLanFwBtn = document.getElementById('collabLanFwBtn');
    const collabLanOtherRoomsNote = document.getElementById('collabLanOtherRoomsNote');

    var lanRoomState = {
      running: false,
      serverRunning: false,
      busy: false,
      port: 8790,
      primaryIp: '',
      selectedIp: '',
      lanIps: [],
      links_by_ip: null,
      firewallCmd: '',
      roomId: '',
      pdfPath: '',
      sharedRooms: [],
      lastStatusPayload: null,
    };

    // Hide local LAN host panel when already browsing a remote collaborator room URL
    if (collabLanBox && window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) {
      collabLanBox.style.display = 'none';
    }

    async function callLanRoomApi(action, extra = {}) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) throw new Error('MCP bridge unavailable');
        return await MCP_BRIDGE.callTool(
          'app_lan_room',
          {
            action,
            port: extra.port !== undefined ? extra.port : undefined,
            host: extra.host || undefined,
            url: extra.url || undefined,
            pdf_path: extra.pdf_path || currentPdfPath || undefined,
            file: currentFile || undefined,
          },
          10,
        );
      }
      if (action === 'status') {
        const qs = currentFile ? ('?file=' + encodeURIComponent(currentFile)) : '';
        const resp = await fetch('/api/lan_room' + qs, { cache: 'no-store' });
        return await resp.json();
      }
      const resp = await fetch('/api/lan_room', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Viewer-Token': VIEWER_TOKEN,
        },
        body: JSON.stringify({
          action,
          file: currentFile || undefined,
          port: extra.port || 8790,
          host: extra.host || '0.0.0.0',
          url: extra.url || undefined,
        }),
      });
      return await resp.json();
    }

    function applyLanSelectedIpLinks() {
      if (!lanRoomState.running || !lanRoomState.links_by_ip) return;
      const ip = lanRoomState.selectedIp || lanRoomState.primaryIp || '127.0.0.1';
      const links = lanRoomState.links_by_ip[ip] || lanRoomState.links_by_ip[lanRoomState.primaryIp] || {};
      collabState.inviteLinks = links;
      if (collabLanEditorPreview) {
        collabLanEditorPreview.value = links.editor || links.viewer || '';
      }
      collabUpdateUi();
    }

    function renderLanRoomPanel() {
      if (!collabLanBox || (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)) return;
      if (collabLanStatus) {
        collabLanStatus.textContent = lanRoomState.running
          ? `🟢 局域网房间已开 · 端口 ${lanRoomState.port}`
          : (lanRoomState.busy ? '⏳ 正在启动局域网房间...' : '🏠 局域网一键开房');
      }
      if (collabLanStartBtn) {
        collabLanStartBtn.style.display = lanRoomState.running ? 'none' : 'inline-flex';
        collabLanStartBtn.disabled = lanRoomState.busy;
      }
      if (collabLanAttachBtn) {
        const showAttach = Boolean(
          lanRoomState.running
          && !collabState.connected
          && !collabState.connecting
          && !collabState.remoteRpcUrl
        );
        collabLanAttachBtn.style.display = showAttach ? 'inline-flex' : 'none';
        collabLanAttachBtn.disabled = lanRoomState.busy;
      }
      if (collabLanStopBtn) {
        collabLanStopBtn.style.display = lanRoomState.running ? 'inline-flex' : 'none';
        collabLanStopBtn.disabled = lanRoomState.busy;
      }
      if (collabLanRotateBtn) {
        collabLanRotateBtn.disabled = lanRoomState.busy;
      }
      if (collabLanPortInput) {
        collabLanPortInput.style.display = lanRoomState.running ? 'none' : 'inline-block';
        collabLanPortInput.disabled = lanRoomState.busy;
      }
      if (collabLanActivePanel) {
        collabLanActivePanel.style.display = lanRoomState.running ? 'flex' : 'none';
      }
      if (collabLanOtherRoomsNote) {
        const curKey = normCollabPdfKey(currentPdfPath);
        const others = (Array.isArray(lanRoomState.sharedRooms) ? lanRoomState.sharedRooms : [])
          .filter(r => r && (!curKey || normCollabPdfKey(r.pdf_path) !== curKey));
        if (others.length > 0) {
          const names = others.map(r => r.pdf_name || r.room_id).join('、');
          collabLanOtherRoomsNote.textContent = `ℹ️ 后台另有 ${others.length} 篇论文共享中（端口 ${lanRoomState.port}）：${names}（各项目互不干扰）`;
          collabLanOtherRoomsNote.style.display = 'block';
        } else {
          collabLanOtherRoomsNote.textContent = '';
          collabLanOtherRoomsNote.style.display = 'none';
        }
      }
      if (lanRoomState.running && collabLanIpSelect) {
        collabLanIpSelect.textContent = '';
        const list = Array.isArray(lanRoomState.lanIps) && lanRoomState.lanIps.length
          ? lanRoomState.lanIps
          : [{ ip: lanRoomState.primaryIp || '127.0.0.1', label: '本机 (127.0.0.1)' }];
        for (const item of list) {
          const opt = document.createElement('option');
          opt.value = item.ip;
          opt.textContent = `${item.ip} · ${item.label || item.iface || 'LAN'}`;
          collabLanIpSelect.appendChild(opt);
        }
        if (lanRoomState.selectedIp && list.some((x) => x.ip === lanRoomState.selectedIp)) {
          collabLanIpSelect.value = lanRoomState.selectedIp;
        } else {
          lanRoomState.selectedIp = list[0].ip;
          collabLanIpSelect.value = lanRoomState.selectedIp;
        }
      }
      if (collabPopover && collabPopover.classList.contains('open') && collabMenuBtn) {
        positionPopoverBelow(collabMenuBtn, collabPopover);
      }
    }

    function applyLanStatusPayload(res) {
      lanRoomState.serverRunning = Boolean(res && (res.server_running || res.running));
      lanRoomState.sharedRooms = (res && Array.isArray(res.shared_rooms)) ? res.shared_rooms : [];
      if (res && res.port) lanRoomState.port = Number(res.port) || 8790;
      if (!res || !res.running) {
        lanRoomState.running = false;
        lanRoomState.links_by_ip = null;
        lanRoomState.roomId = '';
        lanRoomState.pdfPath = '';
        renderLanRoomPanel();
        return;
      }
      lanRoomState.running = true;
      lanRoomState.port = Number(res.port) || 8790;
      lanRoomState.primaryIp = res.primary_ip || '127.0.0.1';
      lanRoomState.lanIps = Array.isArray(res.lan_ips) ? res.lan_ips : [];
      lanRoomState.links_by_ip = res.links_by_ip || null;
      lanRoomState.firewallCmd = res.firewall_cmd || '';
      lanRoomState.roomId = res.room_id || '';
      lanRoomState.pdfPath = res.pdf_path || currentPdfPath || '';
      lanRoomState.lastStatusPayload = res;
      if (!lanRoomState.selectedIp || !(lanRoomState.links_by_ip && lanRoomState.links_by_ip[lanRoomState.selectedIp])) {
        lanRoomState.selectedIp = lanRoomState.primaryIp;
      }
      renderLanRoomPanel();
      applyLanSelectedIpLinks();
    }

    async function refreshLanRoomStatus({ autoAttach = true } = {}) {
      if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) return;
      try {
        const res = await callLanRoomApi('status');
        applyLanStatusPayload(res);
        if (
          autoAttach
          && res && res.running && res.current_pdf_shared && res.local_ws_url && res.owner_token
          && !collabState.connected && !collabState.connecting
          && !collabState.remoteRpcUrl && !collabState.manualDisconnect
        ) {
          attachHostToLanRoom(res);
        }
      } catch (_) {}
    }

    function attachHostToLanRoom(res, { userOverride = '' } = {}) {
      if (!res || !res.running) return false;
      applyLanStatusPayload(res);
      if (res.local_ws_url && res.owner_token) {
        const nick = userOverride || (collabJoinNickInput && collabJoinNickInput.value.trim()) || collabState.user || 'Owner';
        collabState.user = String(nick).slice(0, 40);
        safeStorageSet('chengmen_collab_nick', collabState.user);
        if (collabNickInput) collabNickInput.value = collabState.user;
        if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
        const ip = lanRoomState.selectedIp || lanRoomState.primaryIp;
        const lanLinks = (res.links_by_ip && res.links_by_ip[ip]) || res.invite_links || {};
        connectCollabRoom({
          roomId: res.room_id,
          roomTitle: res.room_title || res.room_id,
          role: 'owner',
          token: res.owner_token,
          wsUrl: res.local_ws_url,
          apiBase: res.local_api_base || '',
          sandboxMode: res.sandbox_mode || 'local',
          inviteLinks: lanLinks,
          user: collabState.user,
        });
        const hostMeta = {
          isHost: true,
          roomId: res.room_id,
          roomTitle: res.room_title || res.room_id,
          token: res.owner_token,
          wsUrl: res.local_ws_url,
          apiBase: res.local_api_base || '',
          port: Number(res.port) || lanRoomState.port || 8790,
          pdfPath: res.pdf_path || currentPdfPath || '',
          user: collabState.user,
        };
        saveCollabSessionMeta(hostMeta);
        startCollabSessionHeartbeat(() => ({
          ...hostMeta,
          port: lanRoomState.port || hostMeta.port,
          pdfPath: res.pdf_path || currentPdfPath || hostMeta.pdfPath,
          user: collabState.user,
        }));
      }
      return true;
    }

    if (collabLanStartBtn) {
      collabLanStartBtn.onclick = async () => {
        if (lanRoomState.busy) return;
        const portVal = parseInt(collabLanPortInput && collabLanPortInput.value ? collabLanPortInput.value : '8790', 10);
        const port = (Number.isFinite(portVal) && portVal >= 1024 && portVal <= 65535) ? portVal : 8790;
        lanRoomState.busy = true;
        renderLanRoomPanel();
        try {
          const res = await callLanRoomApi('start', { port, host: '0.0.0.0' });
          if (!res || !res.ok || !res.running) {
            showToast('一键开房失败: ' + (res?.error || 'unknown error'));
            return;
          }
          attachHostToLanRoom(res);
          showToast(`🏠 局域网房间已开启 (${res.primary_ip}:${res.port})，点击下方按钮复制编辑链接发给合作者！`);
        } catch (e) {
          showToast('一键开房异常: ' + (e?.message || e));
        } finally {
          lanRoomState.busy = false;
          renderLanRoomPanel();
        }
      };
    }

    if (collabLanAttachBtn) {
      collabLanAttachBtn.onclick = async () => {
        if (lanRoomState.busy) return;
        collabState.manualDisconnect = false;
        const cached = lanRoomState.lastStatusPayload;
        if (cached && cached.running && cached.current_pdf_shared && cached.local_ws_url && cached.owner_token) {
          attachHostToLanRoom(cached);
          showToast(`🔗 已接入当前论文协同房间 (端口 ${cached.port || lanRoomState.port})`);
          return;
        }
        try {
          const res = await callLanRoomApi('status');
          if (res && res.running && res.current_pdf_shared && res.local_ws_url && res.owner_token) {
            attachHostToLanRoom(res);
            showToast(`🔗 已接入当前论文协同房间 (端口 ${res.port || lanRoomState.port})`);
          } else {
            applyLanStatusPayload(res || { running: false, shared_rooms: [] });
            showToast('当前论文的局域网房间未在运行');
          }
        } catch (e) {
          showToast('接入房间失败: ' + (e?.message || e));
        }
      };
    }

    if (collabLanStopBtn) {
      collabLanStopBtn.onclick = async () => {
        if (lanRoomState.busy) return;
        lanRoomState.busy = true;
        renderLanRoomPanel();
        try {
          const stopPdf = lanRoomState.pdfPath || currentPdfPath || '';
          if (diffPdfState && diffPdfState.active && (diffPdfState.isUserBuild || diffPdfState.isDraftPreview)) {
            exitDiffPdfMode();
          }
          disconnectCollabRoom(true);
          clearCollabSessionMeta({ isHost: true, pdfPath: stopPdf });
          const stopRes = await callLanRoomApi('stop', { pdf_path: stopPdf || undefined });
          applyLanStatusPayload(stopRes || { running: false, shared_rooms: [] });
          collabState.inviteLinks = {};
          collabUpdateUi();
          if (stopRes && stopRes.server_running && Array.isArray(stopRes.shared_rooms) && stopRes.shared_rooms.length > 0) {
            showToast('⏹ 已关闭当前论文的协同房间（其他项目的共享房间保持运行）');
          } else {
            showToast('⏹ 已关闭局域网协同房间');
          }
        } catch (e) {
          showToast('关闭房间失败: ' + (e?.message || e));
        } finally {
          lanRoomState.busy = false;
          renderLanRoomPanel();
        }
      };
    }

    if (collabLanIpSelect) {
      collabLanIpSelect.addEventListener('change', () => {
        lanRoomState.selectedIp = collabLanIpSelect.value;
        applyLanSelectedIpLinks();
        showToast(`已切换邀请地址至 ${lanRoomState.selectedIp}`);
      });
    }

    if (collabLanEditorPreview) {
      collabLanEditorPreview.addEventListener('click', () => {
        collabLanEditorPreview.select();
      });
    }

    if (collabLanOpenBrowserBtn) {
      collabLanOpenBrowserBtn.onclick = async () => {
        const ip = lanRoomState.selectedIp || lanRoomState.primaryIp || '127.0.0.1';
        const links = (lanRoomState.links_by_ip && lanRoomState.links_by_ip[ip]) || collabState.inviteLinks || {};
        const url = links.owner || links.editor || '';
        if (!url) { showToast('房间尚未就绪'); return; }
        try {
          const r = await callLanRoomApi('open_browser', { url });
          if (r && r.ok) {
            showToast('🌐 已在系统默认浏览器中打开协同房间');
            return;
          }
        } catch (_) {}
        if (IS_MCP_APP && MCP_BRIDGE && typeof MCP_BRIDGE.openLink === 'function') {
          await MCP_BRIDGE.openLink(url);
        } else {
          window.open(url, '_blank', 'noopener,noreferrer');
        }
      };
    }

    if (collabLanRotateBtn) {
      collabLanRotateBtn.onclick = async () => {
        if (lanRoomState.busy || !lanRoomState.running) return;
        const targetPdf = lanRoomState.pdfPath || currentPdfPath || '';
        lanRoomState.busy = true;
        renderLanRoomPanel();
        let rotatedOk = false;
        try {
          // Detach local host socket & clear stale credentials BEFORE rotating so no event can reconnect with old tokens
          disconnectCollabRoom(false, { clearCredentials: true });
          const res = await callLanRoomApi('rotate_tokens', { pdf_path: targetPdf || undefined });
          if (!res || !res.ok || !res.running) {
            showToast('刷新协同链接失败: ' + (res?.error || 'unknown error'));
            return;
          }
          attachHostToLanRoom(res);
          rotatedOk = true;
          showToast('🔄 已刷新房间邀请链接，旧链接已全部吊销，请重新复制发给合作者');
        } catch (e) {
          showToast('刷新协同链接异常: ' + (e?.message || e));
        } finally {
          lanRoomState.busy = false;
          renderLanRoomPanel();
          if (!rotatedOk) {
            collabState.manualDisconnect = false;
            refreshLanRoomStatus({ autoAttach: true });
          }
        }
      };
    }

    if (collabLanFwBtn) {
      collabLanFwBtn.onclick = async () => {
        const cmd = lanRoomState.firewallCmd || `netsh advfirewall firewall add rule name="Chengmen Collab ${lanRoomState.port}" dir=in action=allow protocol=TCP localport=${lanRoomState.port}`;
        if (await copyTextToClipboard(cmd)) {
          showToast('已复制防火墙放行命令（在管理员 PowerShell 中粘贴运行即可）');
          return;
        }
        showToast(cmd);
      };
    }

    async function syncCollabForCurrentPaper() {
      if (typeof collabState === 'undefined' || !collabState) return;
      if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) return;
      if (collabState.remoteRpcUrl) return;
      const curKey = normCollabPdfKey(currentPdfPath);
      // If currently connected as local host to a DIFFERENT paper, detach local UI WS
      // WITHOUT stopping the previous paper's shared room in the background!
      if ((collabState.connected || collabState.connecting) && !collabState.remoteRpcUrl && lanRoomState.pdfPath) {
        if (curKey && normCollabPdfKey(lanRoomState.pdfPath) !== curKey) {
          disconnectCollabRoom(false, { clearCredentials: true });
          collabState.mode = 'live';
          collabState.draftHasConflict = false;
          collabState.draftConflictRev = null;
          collabState.draftBehindBy = 0;
          if (collabState.sessionHeartbeatTimer) {
            clearInterval(collabState.sessionHeartbeatTimer);
            collabState.sessionHeartbeatTimer = null;
          }
          lanRoomState.running = false;
          lanRoomState.links_by_ip = null;
          lanRoomState.roomId = '';
          lanRoomState.pdfPath = '';
          lanRoomState.lastStatusPayload = null;
          collabState.inviteLinks = {};
          collabUpdateUi();
          renderLanRoomPanel();
        }
      }
      if (!currentPdfPath) return;
      try {
        const st = await callLanRoomApi('status', { pdf_path: currentPdfPath });
        if (st && st.running && st.current_pdf_shared && st.local_ws_url && st.owner_token) {
          if (
            (!collabState.connected && !collabState.connecting && !collabState.manualDisconnect)
            || normCollabPdfKey(lanRoomState.pdfPath) !== curKey
          ) {
            attachHostToLanRoom(st);
          } else {
            applyLanStatusPayload(st);
          }
        } else {
          applyLanStatusPayload(st || { running: false, shared_rooms: [] });
        }
      } catch (_) {}
    }

    var _collabAutoRestoreDone = false;
    var _collabAutoRestoreInFlight = false;
    async function autoRestoreCollabSession() {
      if (typeof collabState === 'undefined' || !collabState) return;
      if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) return;
      if (_collabAutoRestoreDone || _collabAutoRestoreInFlight) return;
      if (collabState.connected || collabState.connecting) {
        _collabAutoRestoreDone = true;
        return;
      }
      _collabAutoRestoreInFlight = true;
      try {
        const saved = await loadCollabSessionMetaAsync(currentPdfPath);
        if (collabState.connected || collabState.connecting || _collabAutoRestoreDone) {
          _collabAutoRestoreDone = true;
          return;
        }

        // 1. Guest mode (strictly scoped to THIS window/workspace)
        if (saved && !saved.isHost && IS_MCP_APP && MCP_BRIDGE && saved.rpcUrl && saved.token && saved.wsUrl && saved.apiBase) {
          _collabAutoRestoreDone = true;
          const joinedWs = normalizeCollabWsKey(saved.wsKey || currentCollabWsKey() || 'default');
          collabState.joinedWsKey = joinedWs;
          if (saved.user) {
            collabState.user = String(saved.user).slice(0, 40);
            safeStorageSet('chengmen_collab_nick', collabState.user);
            if (collabNickInput) collabNickInput.value = collabState.user;
            if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
          }
          const restoreRpcUrl = saved.rpcUrl;
          installRemoteRoomRpcProxy(restoreRpcUrl, saved.token);
          connectCollabRoom({
            roomId: saved.roomId || '',
            roomTitle: saved.roomTitle || saved.roomId || '',
            token: saved.token,
            wsUrl: saved.wsUrl,
            apiBase: saved.apiBase,
            user: collabState.user,
          });
          const restoreSeq = collabState.roomSessionSeq;
          startCollabSessionHeartbeat(() => ({
            ...saved,
            wsKey: collabState.joinedWsKey || joinedWs,
            roomTitle: collabState.roomTitle || saved.roomTitle,
            user: collabState.user,
          }));
          try {
            const sc = await MCP_BRIDGE.callTool('open_paper', {}, 10);
            if (collabState.roomSessionSeq !== restoreSeq || collabState.remoteRpcUrl !== restoreRpcUrl) {
              return;
            }
            if (sc) {
              applyOpenPaperPayload(sc);
              showToast(`🔄 已自动恢复协同房间 ${saved.roomId || ''}`);
            }
          } catch (err) {
            if (collabState.roomSessionSeq !== restoreSeq || collabState.remoteRpcUrl !== restoreRpcUrl) {
              return;
            }
            const emsg = String(err?.message || err || '');
            if (emsg.includes('403') || emsg.toLowerCase().includes('forbidden') || emsg.toLowerCase().includes('invalid or missing room token')) {
              leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: false, oldWsKey: joinedWs });
              showToast('协同房间令牌已失效，请重新粘贴邀请链接');
            } else {
              showToast('🔄 正在等待房主协同房间恢复并自动重连…');
            }
          }
          return;
        }

        // 2. Host mode — STRICTLY matched to THIS window's currentPdfPath!
        if (!currentPdfPath) return;
        _collabAutoRestoreDone = true;
        try {
          const st = await callLanRoomApi('status', { pdf_path: currentPdfPath });
          if (st && st.running && st.current_pdf_shared && st.local_ws_url && st.owner_token) {
            attachHostToLanRoom(st, { userOverride: saved && saved.user ? saved.user : '' });
            showToast(`🔄 已自动接管当前论文协同房间 (${st.primary_ip}:${st.port})`);
            return;
          }
          applyLanStatusPayload(st || { running: false, shared_rooms: [] });
          if (saved && saved.isHost && normCollabPdfKey(saved.pdfPath) === normCollabPdfKey(currentPdfPath)) {
            const ageMs = Date.now() - (Number(saved.savedAt) || 0);
            if (ageMs >= 0 && ageMs <= COLLAB_HOST_AUTO_RESTART_TTL_MS) {
              const restartRes = await callLanRoomApi('start', {
                port: Number(saved.port) || 8790,
                host: '0.0.0.0',
                pdf_path: currentPdfPath,
              });
              if (restartRes && restartRes.ok && restartRes.running) {
                attachHostToLanRoom(restartRes, { userOverride: saved.user || '' });
                showToast(`🔄 更新后已自动恢复协同房间 (${restartRes.primary_ip}:${restartRes.port})，合作者将自动重连`);
                return;
              }
            } else if (ageMs > COLLAB_HOST_AUTO_RESTART_TTL_MS) {
              clearCollabSessionMeta({ isHost: true, pdfPath: currentPdfPath });
            }
          }
        } catch (_) {}
      } finally {
        _collabAutoRestoreInFlight = false;
      }
    }

    // Best-effort clean disconnect on tab close / reload so relay presence disappears immediately
    var collabUnloadSent = false;
    function collabNotifyUnloadDisconnect() {
      if (collabUnloadSent) return;
      collabUnloadSent = true;
      if (collabState.ws) {
        try { collabState.ws.close(1000, 'page unload'); } catch (_) {}
      }
      if (collabState.transport === 'relay' && collabState.clientId && collabState.apiBase) {
        const cid = collabState.clientId;
        const rsec = collabState.relaySecret || '';
        const api = collabState.apiBase;
        const tok = collabState.token || '';
        const body = JSON.stringify({ action: 'disconnect', clientId: cid, relaySecret: rsec });
        if (!IS_MCP_APP && typeof fetch === 'function') {
          try {
            fetch(api + '/relay', {
              method: 'POST',
              keepalive: true,
              headers: {
                'Content-Type': 'application/json',
                ...(tok ? { 'X-Collab-Token': tok } : {}),
              },
              body,
            }).catch(() => {});
          } catch (_) {}
        } else {
          try {
            collabProxyRequest(api + '/relay', {
              method: 'POST',
              payload: { action: 'disconnect', clientId: cid, relaySecret: rsec },
              timeout: 3,
            }).catch(() => {});
          } catch (_) {}
        }
      }
    }
    window.addEventListener('pagehide', collabNotifyUnloadDisconnect);
    window.addEventListener('beforeunload', collabNotifyUnloadDisconnect);
    window.addEventListener('pageshow', () => { collabUnloadSent = false; });

    // Auto-connect immediately when served directly by collab_server/server.mjs,
    // otherwise seamlessly restore persisted host/guest collaboration sessions in Sidecar / MCP App / HTTP mode.
    if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl && window.__CHENGMEN_COLLAB__.token) {
      connectCollabRoom(window.__CHENGMEN_COLLAB__);
    } else {
      // Fallback for non-MCP standalone mode or empty startup; MCP App triggers immediately in applyOpenPaperPayload
      setTimeout(() => { autoRestoreCollabSession(); }, 1800);
    }


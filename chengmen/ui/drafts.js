    async function collabPublishSharedPdf() {
      if (!collabState.connected || !collabState.apiBase) return;
      try {
        const res = await collabProxyRequest(collabState.apiBase + '/compile', {
          method: 'POST',
          payload: { action: 'publish_shared', user: collabState.user, client_id: collabState.clientId || undefined },
          timeout: 15,
        });
        if (res && res.ok) {
          if (diffPdfState && diffPdfState.isUserBuild) diffPdfState.published_shared = true;
          if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
          showToast('📤 已将你的独立编译 PDF 发布为房间公共 PDF');
        } else {
          showToast('发布公共 PDF 失败: ' + (res?.error || 'unknown error'));
        }
      } catch (e) {
        showToast('发布公共 PDF 异常: ' + (e?.message || e));
      }
    }

    if (publishSharedPdfBtn) publishSharedPdfBtn.onclick = () => collabPublishSharedPdf();
    if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.onclick = () => collabIsolatedCompile({ cleanCache: true });

    async function collabCompileDraftPreview() {
      if (!texTextarea || texCompiling) return;
      texCompiling = true;
      liveDot.classList.add('updating');
      showToast('正在隔离沙箱中编译个人草稿预览 PDF（不影响公共版本）...');
      try {
        const chosenEngine = (texEngineSelect && texEngineSelect.value)
          ? texEngineSelect.value
          : (texEngine || 'auto');
        const res = await collabDraftApi({
          action: 'compile_preview',
          content: texTextarea.value,
          engine: chosenEngine,
        });
        if (!res || !res.ok) {
          renderTexDiagnostics(res?.errors || [{ line: null, message: res?.error || '个人预览编译失败' }], [], null, res?.log_tail || '', true);
          showToast('个人草稿预览编译失败: ' + (res?.error || '请查看日志'));
          return;
        }
        if (Array.isArray(res.pages) && res.pages.length) {
          enterDraftPreviewPdfMode(res);
        }
        showToast(`👁 个人草稿预览编译成功 (${((res.elapsed_ms || 0) / 1000).toFixed(1)}s · 公共 PDF 未受影响)`);
      } catch (e) {
        showToast('个人草稿预览异常: ' + (e?.message || e));
      } finally {
        texCompiling = false;
        setTimeout(() => liveDot.classList.remove('updating'), 350);
        updateTexStatusHeader();
      }
    }

    function enterDraftPreviewPdfMode(info) {
      if (!info || !Array.isArray(info.pages) || !info.pages.length) return;
      const anchor = captureViewerScrollAnchor();
      const prevPg = (diffPdfState && diffPdfState.prevPage) ? diffPdfState.prevPage : (anchor.page || currentPage || 1);
      const lockSeq = ++viewerScrollLockSeq;
      diffPdfState = { ...info, active: true, isDraftPreview: true, prevPage: prevPg };
      suppressAutoFollowBriefly(900);
      if (diffPdfBanner && diffPdfBannerText) {
        diffPdfBannerText.textContent = `📝 个人草稿预览 PDF (${info.page_count || info.pages.length} 页 · ${info.sandbox_mode || 'local'} 沙箱 · 不影响公共稿)`;
        diffPdfBanner.classList.add('open');
      }
      if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
      if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
      if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '📄 切回公共 PDF';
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
        img.alt = `Draft Preview Page ${i + 1}`;
        const overlay = document.createElement('div');
        overlay.className = 'page-overlay';
        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `DRAFT ${i + 1} / ${info.pages.length}`;
        card.appendChild(img);
        card.appendChild(overlay);
        card.appendChild(badge);
        card.dataset.previewUrl = `${collabState.apiBase}/draft_preview/page/${i}.svg?user=${encodeURIComponent(collabState.user)}&v=${encodeURIComponent(info.preview_mtime || Date.now())}`;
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

    async function collabMergeCommitDraft() {
      if (!texTextarea) return;
      try {
        // Save latest draft text first unless user is submitting resolved conflict text
        if (!collabState.draftHasConflict) {
          await collabDraftApi({ action: 'save', content: texTextarea.value });
        }
        const payload = collabState.draftHasConflict
          ? {
              action: 'commit',
              merged_content: texTextarea.value,
              ...(Number.isInteger(collabState.draftConflictRev) ? { expected_rev: collabState.draftConflictRev } : {}),
            }
          : { action: 'commit' };
        const res = await collabDraftApi(payload);
        if (res && res.hasConflicts) {
          collabState.draftHasConflict = true;
          if (typeof res.merged === 'string') {
            if (res.sharedRev !== undefined && Number.isInteger(Number(res.sharedRev))) {
              collabState.draftConflictRev = Number(res.sharedRev);
            }
            texTextarea.value = res.merged;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          }
          collabUpdateUi();
          showToast(res.error || '存在三路合并冲突，请先清理冲突标记后再点击合并提交');
          return;
        }
        if (!res || !res.ok) {
          showToast('合并提交失败: ' + (res?.error || 'unknown'));
          return;
        }
        collabState.draftHasConflict = false;
        collabState.draftConflictRev = null;
        collabState.draftBehindBy = 0;
        collabState.rev = res.rev;
        collabState.syncedText = res.content || texTextarea.value;
        collabState.mode = 'live';
        texTextarea.value = collabState.syncedText;
        texDirty = false;
        scheduleRenderTexGutter(60);
        scheduleRenderTexHighlight(20);
        if (diffPdfState && diffPdfState.isDraftPreview) exitDiffPdfMode();
        collabScheduleCursorBroadcast();
        collabUpdateUi();
        showToast(`✅ 个人草稿已三路合并提交至公共稿 (rev ${res.rev})，全员已自动同步`);
      } catch (e) {
        showToast('合并提交异常: ' + (e?.message || e));
      }
    }

    async function collabDiscardDraft() {
      try {
        await collabDraftApi({ action: 'discard' });
        collabState.draftHasConflict = false;
        collabState.draftConflictRev = null;
        collabState.draftBehindBy = 0;
        texDirty = false;
        if (diffPdfState && diffPdfState.isDraftPreview) exitDiffPdfMode();
        await collabSetMode('live', { skipDirtyPrompt: true });
        showToast('已放弃当前文件的个人草稿');
      } catch (e) {
        showToast('放弃草稿失败: ' + (e?.message || e));
      }
    }

    function disconnectCollabRoom(manual = true, opts = {}) {
      const wasDraft = collabState.mode === 'draft';
      const wasRemote = Boolean(collabState.remoteRpcUrl);
      const reloadIfDraft = !opts || opts.reloadIfDraft !== false;
      const clearCreds = Boolean(manual || (opts && opts.clearCredentials));
      collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
      collabState.roomSessionSeq = (collabState.roomSessionSeq || 0) + 1;
      collabState.manualDisconnect = manual;
      collabState.relayWakePoll = null;
      collabState.relaySilentReconnect = false;
      collabState.wsSilentReconnect = false;
      if (clearCreds) {
        collabState.relayReconnectAttempt = 0;
        collabState.relayReconnectToastShown = false;
        collabState.wsReconnectAttempt = 0;
        collabState.wsReconnectToastShown = false;
        collabState.wsLastActivityAt = 0;
      }
      if (manual) {
        if (collabState.sessionHeartbeatTimer) {
          clearInterval(collabState.sessionHeartbeatTimer);
          collabState.sessionHeartbeatTimer = null;
        }
      }
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (collabState.reconnectTimer) {
        clearTimeout(collabState.reconnectTimer);
        collabState.reconnectTimer = null;
      }
      if (collabState.relayPollTimer) {
        clearTimeout(collabState.relayPollTimer);
        collabState.relayPollTimer = null;
      }
      if (collabState.transport === 'relay' && collabState.clientId && collabState.apiBase) {
        const oldCid = collabState.clientId;
        const oldSecret = collabState.relaySecret || '';
        const oldApi = collabState.apiBase;
        collabProxyRequest(oldApi + '/relay', {
          method: 'POST',
          payload: { action: 'disconnect', clientId: oldCid, relaySecret: oldSecret },
          timeout: 5,
        }).catch(() => {});
      }
      if (collabState.ws) {
        try { collabState.ws.close(1000, 'user disconnect'); } catch (_) {}
        collabState.ws = null;
      }
      collabState.clientId = '';
      collabState.relaySecret = '';
      collabState.hostKey = '';
      collabState.transport = 'ws';
      collabState.relayOutbox = [];
      collabState.relaySending = false;
      collabState.connected = false;
      collabState.connecting = false;
      collabState.members = [];
      collabState.inFlight = null;
      collabState.fileReady = false;
      collabState.file = '';
      collabState.rev = 0;
      collabState.syncedText = '';
      if (clearCreds) {
        collabState.token = '';
        collabState.wsUrl = '';
        collabState.apiBase = '';
        collabState.roomId = '';
        collabState.roomTitle = '';
        collabState.inviteLinks = {};
      }
      if (manual) {
        collabState.mode = 'live';
        collabState.draftHasConflict = false;
        collabState.draftConflictRev = null;
        collabState.draftBehindBy = 0;
      }
      collabUpdateUi();
      // Only reload shared live disk content on EXPLICIT manual local disconnect;
      // NEVER wipe unsaved Personal Draft edits during transient WS auto-reconnects (manual=false)
      // or when tearing down a remote guest proxy that is about to switch back to local workspace!
      if (manual && wasDraft && reloadIfDraft && !wasRemote && currentTex && currentTex.available) {
        texDirty = false;
        loadTex(true, false);
      }
    }

    function collabHandleServerMsg(msg) {
      const type = msg && msg.type;
      if (type === 'welcome') {
        collabState.clientId = msg.clientId || '';
        collabState.hostKey = msg.hostKey ? String(msg.hostKey) : '';
        collabState.roomId = msg.roomId || collabState.roomId;
        collabState.roomTitle = msg.roomTitle || collabState.roomTitle;
        collabState.role = msg.role || collabState.role;
        collabState.color = msg.color || collabState.color;
        collabState.sandboxMode = msg.sandboxMode || collabState.sandboxMode;
        collabState.members = Array.isArray(msg.members) ? msg.members : [];
        if (msg.inviteLinks && !(typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running && lanRoomState.links_by_ip)) {
          collabState.inviteLinks = msg.inviteLinks;
        }
        if (msg.edits) applyAuthorEditsPayload(msg.edits);
        if (commentAuthorInput && collabState.user && collabState.user !== 'Collaborator' && !safeStorageGet('paper_comment_author', '')) {
          commentAuthorInput.value = collabState.user;
        }
        collabUpdateUi();
        if (currentTex && currentTex.available) collabJoinActiveFile();
      } else if (type === 'presence') {
        collabState.members = Array.isArray(msg.members) ? msg.members : [];
        collabUpdateUi();
      } else if (type === 'doc_init') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || 0;
        collabState.syncedText = String(msg.content ?? '');
        collabState.fileReady = true;
        collabState.inFlight = null;
        if (msg.mtime && currentTex && (currentTex.tex_rel || currentTex.tex) === msg.file) {
          currentTex.mtime = Number(msg.mtime);
        }
        if (collabState.mode === 'live' && texTextarea && texTextarea.value.replace(/\r\n/g, '\n') !== collabState.syncedText) {
          collabState.applyingRemote = true;
          try {
            texTextarea.value = collabState.syncedText;
            texDirty = false;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          } finally {
            collabState.applyingRemote = false;
          }
        }
        collabState.draftBehindBy = (msg.draft && msg.draft.hasDraft) ? (msg.draft.behindBy || 0) : 0;
        collabUpdateUi();
      } else if (type === 'ack') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || collabState.rev;
        if (collabState.inFlight && (msg.seq === null || msg.seq === collabState.inFlight.seq)) {
          collabState.syncedText = collabState.inFlight.afterText;
          collabState.inFlight = null;
          collabPumpLocalOps();
        }
        if (
          collabState.mode === 'live'
          && !collabState.inFlight
          && texTextarea
          && texTextarea.value.replace(/\r\n/g, '\n') === collabState.syncedText
        ) {
          texDirty = false;
          texConflictPending = false;
          updateTexStatusHeader();
        }
        collabUpdateUi();
      } else if (type === 'flushed') {
        if (msg.mtime && currentTex && (!msg.file || msg.file === '*' || (currentTex.tex_rel || currentTex.tex) === msg.file)) {
          currentTex.mtime = Number(msg.mtime);
          if (currentMeta) currentMeta.tex_mtime = Number(msg.mtime);
        }
      } else if (type === 'op') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || collabState.rev;
        if (Array.isArray(msg.op)) {
          collabApplyRemoteOpToEditor(msg.op);
        }
        if (collabState.mode === 'draft') {
          collabState.draftBehindBy += 1;
        }
        collabUpdateUi();
      } else if (type === 'doc_sync') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || collabState.rev;
        collabState.syncedText = String(msg.content ?? '');
        collabState.fileReady = true;
        collabState.inFlight = null;
        if (msg.mtime && currentTex && (currentTex.tex_rel || currentTex.tex) === msg.file) {
          currentTex.mtime = Number(msg.mtime);
          if (currentMeta) currentMeta.tex_mtime = Number(msg.mtime);
        }
        if (collabState.mode === 'live' && texTextarea) {
          const oldScroll = texTextarea.scrollTop;
          collabState.applyingRemote = true;
          try {
            texTextarea.value = collabState.syncedText;
            texTextarea.scrollTop = oldScroll;
            texDirty = false;
            texConflictPending = false;
            updateTexStatusHeader();
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          } finally {
            collabState.applyingRemote = false;
          }
          if (msg.reason) showToast(`🔄 ${msg.reason}（已同步 rev ${collabState.rev}）`);
        } else if (collabState.mode === 'draft') {
          collabState.draftBehindBy += 1;
        }
        collabUpdateUi();
      } else if (type === 'comments_updated') {
        if (typeof loadComments === 'function') loadComments(true);
      } else if (type === 'edits_updated') {
        if (msg.edits && authorEditsState.source !== 'git_blame') {
          applyAuthorEditsPayload(msg.edits);
        }
      } else if (type === 'pdf_updated') {
        if (msg.byClientId && collabState.clientId && msg.byClientId === collabState.clientId) {
          return;
        }
        if (diffPdfState && diffPdfState.active && diffPdfState.isUserBuild) {
          if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '🔔 切回公共 PDF（已更新）';
          showToast(`🔔 ${msg.by || '协作者'} 已发布最新公共 PDF（你当前在个人独立编译视图，不受打断）`);
        } else if (!diffPdfState || !diffPdfState.active) {
          loadMeta(true, true);
          loadZh(true);
          showToast(`📄 ${msg.by || '协作者'} 已更新公共 PDF，左侧画面已自动刷新`);
        }
      } else if (type === 'resync_required') {
        if (!msg.file || msg.file === collabState.file) {
          collabState.inFlight = null;
          if (currentTex && currentTex.available) collabJoinActiveFile();
          showToast('🔄 协同通道消息队列已重置，正在重新同步最新文档…');
        }
      } else if (type === 'error' && msg.message) {
        showToast('协同提示: ' + msg.message);
      }
    }

    async function handleForcedCollabEjection(toastMsg) {
      const wasRemote = Boolean(collabState.remoteRpcUrl);
      const prevPdf = (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.pdfPath) || currentPdfPath || '';
      if (wasRemote) {
        leaveRemoteCollabForLocalSwitch({
          clearSaved: true,
          resetPaperState: true,
          oldWsKey: collabState.joinedWsKey || currentCollabWsKey(),
        });
      } else {
        if (diffPdfState && diffPdfState.active && (diffPdfState.isUserBuild || diffPdfState.isDraftPreview)) {
          exitDiffPdfMode();
        }
        disconnectCollabRoom(true, { reloadIfDraft: true });
        clearCollabSessionMeta({ isHost: true, pdfPath: prevPdf });
      }
      if (toastMsg) showToast(toastMsg);
      if (wasRemote && IS_MCP_APP && MCP_BRIDGE) {
        try {
          const wsArgs = (projectPickerState && Array.isArray(projectPickerState.workspaceUris) && projectPickerState.workspaceUris.length)
            ? { workspace_uris: projectPickerState.workspaceUris }
            : {};
          const sc = await MCP_BRIDGE.callTool('open_paper', wsArgs, 10);
          if (sc) await applyOpenPaperPayload(sc);
          else showEmptyGuide('');
        } catch (_) {
          showEmptyGuide('');
        }
      }
    }

    async function connectCollabViaRelay(expectedEpoch) {
      const epoch = Number.isFinite(expectedEpoch) ? expectedEpoch : (++collabState.connectEpoch);
      if (!collabState.apiBase) {
        collabState.connecting = false;
        collabUpdateUi();
        showToast('缺少协同房间 API 地址');
        return;
      }
      const reqApiBase = collabState.apiBase;
      const wasReconnecting = (collabState.relayReconnectAttempt || 0) > 0;
      const initialConnectHidden = Boolean(document.hidden);
      collabState.transport = 'relay';
      collabState.relayOutbox = [];
      collabState.relaySending = false;
      try {
        const res = await collabProxyRequest(reqApiBase + '/relay', {
          method: 'POST',
          payload: {
            action: 'connect',
            user: collabState.user,
            tabId: COLLAB_TAB_ID,
            deviceId: COLLAB_DEVICE_ID,
            hidden: initialConnectHidden,
          },
          timeout: 12,
        });
        if (epoch !== collabState.connectEpoch || collabState.manualDisconnect) {
          if (res && res.ok && res.clientId && reqApiBase) {
            collabProxyRequest(reqApiBase + '/relay', {
              method: 'POST',
              payload: { action: 'disconnect', clientId: res.clientId, relaySecret: res.relaySecret || '' },
              timeout: 5,
            }).catch(() => {});
          }
          return;
        }
        if (!res || !res.ok || !res.clientId) {
          if (res && res.status === 403) {
            handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
            return;
          }
          if (res && res.status === 404) {
            handleForcedCollabEjection('该协同房间未开启或已被房主关闭（HTTP 404）');
            return;
          }
          if (!collabState.manualDisconnect) {
            scheduleRelayReconnect('协同通道暂时不可达，正在后台自动重连…');
            return;
          }
          collabState.connecting = false;
          collabState.connected = false;
          collabUpdateUi();
          showToast('安全中继接入失败: ' + (res?.error || '房间未响应'));
          return;
        }
        const shouldAnnounceReconnect = Boolean(collabState.relayReconnectToastShown);
        collabState.connecting = false;
        collabState.connected = true;
        collabState.relayReconnectAttempt = 0;
        collabState.relaySilentReconnect = false;
        collabState.relayReconnectToastShown = false;
        collabState.clientId = res.clientId;
        collabState.relaySecret = String(res.relaySecret || '');
        if (Array.isArray(res.messages)) {
          for (const m of res.messages) collabHandleServerMsg(m);
        }
        collabUpdateUi();
        if (currentTex && currentTex.available) collabJoinActiveFile();
        if (wasReconnecting) {
          if (shouldAnnounceReconnect) {
            showToast('✅ 已自动重连至协同房间');
          }
          if (IS_MCP_APP && MCP_BRIDGE && collabState.remoteRpcUrl && !currentPdfPath) {
            MCP_BRIDGE.callTool('open_paper', {}, 10).then((sc) => {
              if (sc) applyOpenPaperPayload(sc);
            }).catch(() => {});
          }
        }

        let consecutiveFails = 0;
        let lastRelayPollAt = Date.now();
        let lastReportedHidden = initialConnectHidden;
        const HIDDEN_KEEPALIVE_MS = 20000;
        const scheduleRelayPoll = (delayMs) => {
          if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
          if (collabState.relayPollTimer) {
            clearTimeout(collabState.relayPollTimer);
            collabState.relayPollTimer = null;
          }
          collabState.relayPollTimer = setTimeout(async () => {
            collabState.relayPollTimer = null;
            if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
            const nowMs = Date.now();
            const isHiddenNow = Boolean(document.hidden);
            if (isHiddenNow && lastReportedHidden && (nowMs - lastRelayPollAt) < HIDDEN_KEEPALIVE_MS) {
              scheduleRelayPoll(Math.min(5000, Math.max(1200, HIDDEN_KEEPALIVE_MS - (nowMs - lastRelayPollAt))));
              return;
            }
            const t0 = Date.now();
            lastRelayPollAt = t0;
            try {
              const p = await collabProxyRequest(collabState.apiBase + '/relay', {
                method: 'POST',
                payload: { action: 'poll', clientId: collabState.clientId, relaySecret: collabState.relaySecret || '', hidden: isHiddenNow },
                timeout: 12,
              });
              if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
              if (p && p.expired) {
                scheduleRelayReconnect('协同会话已过期，正在自动重连…', 250, { silent: true });
                return;
              }
              if (p && p.status === 403) {
                handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
                return;
              }
              if (p && p.status === 404 && !p.expired) {
                handleForcedCollabEjection('该协同房间已关闭（HTTP 404）');
                return;
              }
              if (p && p.ok === false && !Array.isArray(p.messages)) {
                consecutiveFails += 1;
              } else {
                consecutiveFails = 0;
                lastReportedHidden = isHiddenNow;
                if (p && Array.isArray(p.messages)) {
                  for (const m of p.messages) collabHandleServerMsg(m);
                }
              }
            } catch (_) {
              if (epoch !== collabState.connectEpoch) return;
              consecutiveFails += 1;
            }
            if (epoch !== collabState.connectEpoch) return;
            if (consecutiveFails >= 6) {
              scheduleRelayReconnect('与房主通道暂时超时，正在自动重连…');
              return;
            }
            const rtt = Date.now() - t0;
            const nextDelay = document.hidden
              ? 5000
              : (consecutiveFails > 0
                ? 1800
                : (rtt > 350 ? Math.min(2200, Math.max(1200, Math.round(rtt * 1.5))) : 500));
            scheduleRelayPoll(nextDelay);
          }, delayMs);
        };
        collabState.relayWakePoll = () => {
          if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
          if (collabState.relayPollTimer) {
            scheduleRelayPoll(50);
          }
        };
        scheduleRelayPoll(500);
      } catch (err) {
        if (epoch !== collabState.connectEpoch) return;
        if (!collabState.manualDisconnect) {
          scheduleRelayReconnect('协同连接中断，正在自动重连…');
          return;
        }
        collabState.connecting = false;
        collabState.connected = false;
        collabUpdateUi();
        showToast('安全中继连接失败: ' + (err?.message || err));
      }
    }

    function scheduleWsReconnect({ silent = false, immediate = false } = {}) {
      if (collabState.manualDisconnect) return;
      if (!collabState.wsUrl || !collabState.token) return;
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (collabState.reconnectTimer) {
        clearTimeout(collabState.reconnectTimer);
        collabState.reconnectTimer = null;
      }
      collabState.connected = false;
      collabState.connecting = true;
      collabState.inFlight = null;
      const attempt = (collabState.wsReconnectAttempt || 0) + 1;
      collabState.wsReconnectAttempt = attempt;
      const isSilent = Boolean(attempt <= 2 || silent);
      collabState.wsSilentReconnect = isSilent;
      const MAX_WS_RETRIES = 36;
      if (attempt > MAX_WS_RETRIES) {
        collabState.connecting = false;
        collabState.wsSilentReconnect = false;
        collabState.wsReconnectToastShown = false;
        collabUpdateUi();
        showToast('⚠ 协同房间长时间无响应，已暂停自动重连（点击 🌐 协同 可随时重新接入）');
        return;
      }
      collabUpdateUi();
      if (!isSilent && !collabState.wsReconnectToastShown) {
        collabState.wsReconnectToastShown = true;
        showToast('🔄 协同连接短暂波动，正在后台自动重连…');
      }
      // On 2nd failure (and every 5th thereafter), probe /api/room to detect explicit 403/404 immediately.
      // Guard against roomSessionSeq + token/apiBase (not connectEpoch) so slow Tailscale probes (>1.5s) are never dropped by retry ticks.
      if ((attempt === 2 || attempt % 5 === 0) && collabState.apiBase) {
        const probeSessionSeq = collabState.roomSessionSeq;
        const probeToken = collabState.token;
        const probeApiBase = collabState.apiBase;
        collabProxyRequest(probeApiBase + '/room', { method: 'GET', timeout: 6 })
          .then((probe) => {
            if (
              probeSessionSeq !== collabState.roomSessionSeq
              || probeToken !== collabState.token
              || probeApiBase !== collabState.apiBase
              || collabState.manualDisconnect
              || collabState.connected
            ) return;
            if (probe && probe.status === 403) {
              handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
            } else if (probe && probe.status === 404) {
              handleForcedCollabEjection('房主已关闭该协同房间（HTTP 404）');
            }
          })
          .catch(() => {});
      }
      const backoffSteps = [800, 1500, 2500, 4000, 6000, 8000];
      const delay = immediate ? 150 : backoffSteps[Math.min(attempt - 1, backoffSteps.length - 1)];
      collabState.reconnectTimer = setTimeout(() => {
        collabState.reconnectTimer = null;
        if (collabState.manualDisconnect || collabState.connected) return;
        collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
        openCollabWebSocket(collabState.connectEpoch, { isReconnect: true });
      }, delay);
    }

    function openCollabWebSocket(expectedEpoch, { isReconnect = false } = {}) {
      const epoch = Number.isFinite(expectedEpoch) ? expectedEpoch : (++collabState.connectEpoch);
      if (!collabState.wsUrl || !collabState.token || collabState.manualDisconnect) return;
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (collabState.ws) {
        const oldWs = collabState.ws;
        collabState.ws = null;
        try { oldWs.close(1000, 'reconnecting'); } catch (_) {}
      }
      const sep = collabState.wsUrl.includes('?') ? '&' : '?';
      const fullWs = `${collabState.wsUrl}${sep}token=${encodeURIComponent(collabState.token)}&user=${encodeURIComponent(collabState.user)}&tabId=${encodeURIComponent(COLLAB_TAB_ID)}&deviceId=${encodeURIComponent(COLLAB_DEVICE_ID)}`;
      let ws;
      try {
        ws = new WebSocket(fullWs);
      } catch (err) {
        if (!isReconnect && IS_MCP_APP && MCP_BRIDGE && collabState.apiBase) {
          connectCollabViaRelay(epoch);
          return;
        }
        scheduleWsReconnect();
        return;
      }
      collabState.transport = 'ws';
      collabState.ws = ws;
      let everOpened = false;

      ws.onopen = () => {
        if (collabState.ws !== ws || epoch !== collabState.connectEpoch) {
          try { ws.close(1000, 'superseded'); } catch (_) {}
          return;
        }
        everOpened = true;
        const shouldAnnounce = Boolean(isReconnect && collabState.wsReconnectToastShown);
        collabState.connecting = false;
        collabState.connected = true;
        collabState.wsReconnectAttempt = 0;
        collabState.wsSilentReconnect = false;
        collabState.wsReconnectToastShown = false;
        collabState.wsLastActivityAt = Date.now();
        collabUpdateUi();
        if (currentTex && currentTex.available) {
          collabJoinActiveFile();
        }
        if (shouldAnnounce) {
          showToast('✅ 已自动重连至协同房间');
        }
        const pingTimer = setInterval(() => {
          if (collabState.ws !== ws || epoch !== collabState.connectEpoch) {
            clearInterval(pingTimer);
            if (collabState.wsPingTimer === pingTimer) collabState.wsPingTimer = null;
            return;
          }
          if (ws.readyState !== WebSocket.OPEN) return;
          const idleMs = Date.now() - (collabState.wsLastActivityAt || 0);
          if (collabState.wsLastActivityAt && idleMs > 85000) {
            clearInterval(pingTimer);
            if (collabState.wsPingTimer === pingTimer) collabState.wsPingTimer = null;
            forceTearDownStaleWs(ws, 'ping timeout');
            return;
          }
          try {
            ws.send(JSON.stringify({ type: 'ping', ts: Date.now() }));
          } catch (_) {}
        }, 20000);
        collabState.wsPingTimer = pingTimer;
      };

      ws.onmessage = (ev) => {
        if (collabState.ws !== ws || epoch !== collabState.connectEpoch) return;
        collabState.wsLastActivityAt = Date.now();
        let msg;
        try { msg = JSON.parse(String(ev.data || '')); } catch (_) { return; }
        if (msg && msg.type === 'pong') return;
        collabHandleServerMsg(msg);
      };

      ws.onclose = (ev) => {
        if (collabState.ws !== ws) return;
        if (collabState.wsPingTimer) {
          clearInterval(collabState.wsPingTimer);
          collabState.wsPingTimer = null;
        }
        collabState.ws = null;
        collabState.connected = false;
        collabState.inFlight = null;
        const closeReason = String((ev && ev.reason) || '').toLowerCase();
        if (ev && ev.code === 1000 && closeReason.includes('room closed')) {
          handleForcedCollabEjection('房主已关闭该协同房间');
          return;
        }
        if (ev && ev.code === 1000 && closeReason.includes('token rotated')) {
          handleForcedCollabEjection('房主已重置协同链接，请向房主重新获取最新邀请链接');
          return;
        }
        if (ev && ev.code === 4000 && closeReason.includes('replaced')) {
          collabState.connecting = false;
          collabState.wsSilentReconnect = false;
          collabUpdateUi();
          return;
        }
        const isDirectGuestPage = Boolean(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl);
        if (!everOpened && !isReconnect && !collabState.manualDisconnect && !isDirectGuestPage && IS_MCP_APP && MCP_BRIDGE && collabState.apiBase) {
          collabState.connecting = true;
          collabUpdateUi();
          connectCollabViaRelay(epoch);
          return;
        }
        if (!collabState.manualDisconnect && collabState.wsUrl && collabState.token) {
          scheduleWsReconnect();
        } else {
          collabState.connecting = false;
          collabState.wsSilentReconnect = false;
          collabUpdateUi();
        }
      };
    }

    function connectCollabRoom(cfg) {
      if (!cfg || !cfg.wsUrl || !cfg.token) return;
      if (typeof collabUnloadSent !== 'undefined') collabUnloadSent = false;
      disconnectCollabRoom(false);
      const epoch = collabState.connectEpoch;
      collabState.manualDisconnect = false;
      collabState.relayReconnectAttempt = 0;
      collabState.relaySilentReconnect = false;
      collabState.relayReconnectToastShown = false;
      collabState.wsReconnectAttempt = 0;
      collabState.wsSilentReconnect = false;
      collabState.wsReconnectToastShown = false;
      collabState.wsLastActivityAt = 0;
      collabState.connecting = true;
      collabState.roomId = cfg.roomId || '';
      collabState.roomTitle = cfg.roomTitle || cfg.roomId || '';
      collabState.role = cfg.role || 'viewer';
      collabState.token = cfg.token;
      collabState.wsUrl = cfg.wsUrl;
      collabState.apiBase = cfg.apiBase || '';
      collabState.sandboxMode = cfg.sandboxMode || 'local';
      collabState.inviteLinks = cfg.inviteLinks || {};
      if (cfg.user) collabState.user = cfg.user;
      collabUpdateUi();

      // In HTTPS webviews (like Antigravity Sidecar), browsers block ws:// Mixed Content.
      // Automatically switch to the HTTPS-safe MCP HTTP relay channel with zero cert friction!
      if (collabNeedsHttpRelay(cfg.wsUrl) && collabState.apiBase) {
        connectCollabViaRelay(epoch);
        return;
      }
      openCollabWebSocket(epoch, { isReconnect: false });
    }

    if (collabMenuBtn && collabPopover) {
      collabMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (gitPopover) gitPopover.classList.remove('open');
        if (lockPopover) lockPopover.classList.remove('open');
        closeUpdPopoverIfOpen();
        const opening = !collabPopover.classList.contains('open');
        collabPopover.classList.toggle('open', opening);
        if (opening) {
          collabUpdateUi();
          if (typeof refreshLanRoomStatus === 'function') refreshLanRoomStatus();
          positionPopoverBelow(collabMenuBtn, collabPopover);
        }
      };
      collabPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => collabPopover.classList.remove('open'));
    }
    if (collabModeLiveBtn) collabModeLiveBtn.onclick = () => collabSetMode('live');
    if (collabModeDraftBtn) collabModeDraftBtn.onclick = () => collabSetMode('draft');
    if (collabDraftSaveBtn) collabDraftSaveBtn.onclick = () => collabSaveDraft();
    if (collabDraftPreviewBtn) collabDraftPreviewBtn.onclick = () => collabCompileDraftPreview();
    if (collabDraftMergeBtn) collabDraftMergeBtn.onclick = () => collabMergeCommitDraft();
    if (collabDraftDiscardBtn) collabDraftDiscardBtn.onclick = () => collabDiscardDraft();
    if (texDraftQuickPreviewBtn) texDraftQuickPreviewBtn.onclick = () => collabCompileDraftPreview();
    if (texDraftQuickMergeBtn) texDraftQuickMergeBtn.onclick = () => collabMergeCommitDraft();
    if (collabDisconnectBtn) {
      collabDisconnectBtn.onclick = async () => {
        const wasRemote = Boolean(collabState.remoteRpcUrl);
        const prevPdf = (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.pdfPath) || currentPdfPath || '';
        if (wasRemote) {
          leaveRemoteCollabForLocalSwitch({
            clearSaved: true,
            resetPaperState: true,
            oldWsKey: collabState.joinedWsKey || currentCollabWsKey(),
          });
        } else {
          if (diffPdfState && diffPdfState.active && (diffPdfState.isUserBuild || diffPdfState.isDraftPreview)) {
            exitDiffPdfMode();
          }
          uninstallRemoteRoomRpcProxy();
          disconnectCollabRoom(true, { reloadIfDraft: true });
          clearCollabSessionMeta({ isHost: true, pdfPath: prevPdf });
        }
        if (wasRemote && IS_MCP_APP && MCP_BRIDGE) {
          try {
            const wsArgs = (projectPickerState && Array.isArray(projectPickerState.workspaceUris) && projectPickerState.workspaceUris.length)
              ? { workspace_uris: projectPickerState.workspaceUris }
              : {};
            const sc = await MCP_BRIDGE.callTool('open_paper', wsArgs, 10);
            if (sc) await applyOpenPaperPayload(sc);
            else showEmptyGuide('');
          } catch (_) {
            showEmptyGuide('');
          }
          showToast('已断开多人协同房间，已切回本地工作区');
        } else {
          showToast('已断开多人协同房间');
        }
      };
    }
    if (collabNickInput) {
      collabNickInput.addEventListener('change', () => {
        const v = collabNickInput.value.trim();
        if (!v) return;
        if (typeof collabIsDraftMode === 'function' && collabIsDraftMode() && texDirty) {
          collabNickInput.value = collabState.user;
          showToast('当前有未保存个人草稿，请先保存或提交草稿后再修改协作昵称');
          return;
        }
        collabState.user = v.slice(0, 40);
        safeStorageSet('chengmen_collab_nick', collabState.user);
        if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
        collabScheduleCursorBroadcast();
      });
    }

    // Remote Room RPC Proxy: allows an Antigravity Sidecar joining a host's LAN room
    // to automatically load the host's PDF, Chinese companion, .tex tree & compile
    // directly inside the Sidecar with ZERO git clone!
    let _origLocalCallTool = null;
    const _LOCAL_ONLY_TOOLS = new Set(['app_lan_room', 'app_collab_proxy', 'app_get_state', 'app_save_state', 'app_list_projects', 'app_updater', 'app_copy_clipboard']);

    function uninstallRemoteRoomRpcProxy() {
      if (MCP_BRIDGE && _origLocalCallTool) {
        MCP_BRIDGE.callTool = _origLocalCallTool;
      }
      collabState.remoteRpcUrl = '';
      if (typeof window !== 'undefined') window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__ = false;
      if (MCP_BRIDGE && typeof MCP_BRIDGE.setRemoteCollabActive === 'function') {
        MCP_BRIDGE.setRemoteCollabActive(false);
      }
    }

    function leaveRemoteCollabForLocalSwitch({ clearSaved = true, resetPaperState = false, oldWsKey = '' } = {}) {
      if (typeof collabState === 'undefined' || !collabState) return false;
      if (!collabState.remoteRpcUrl) return false;
      const prevJoinedWs = normalizeCollabWsKey(oldWsKey || collabState.joinedWsKey || currentCollabWsKey() || 'default');
      // Uninstall remote RPC proxy FIRST so subsequent local MCP calls always target the local server.
      uninstallRemoteRoomRpcProxy();
      disconnectCollabRoom(true, { reloadIfDraft: false });
      collabState.joinedWsKey = '';
      _collabAutoRestoreDone = true;
      if (collabPopover) collabPopover.classList.remove('open');
      try {
        window.sessionStorage.removeItem(COLLAB_SESSION_STORAGE_KEY);
      } catch (_) {}
      if (clearSaved) {
        clearCollabSessionMeta({ isHost: false, wsKey: prevJoinedWs });
      }
      if (diffPdfState && diffPdfState.active) {
        diffPdfState = null;
        if (diffPdfBanner) diffPdfBanner.classList.remove('open');
        if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
        if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
        if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
      }
      if (typeof resetAuthorEditsForPaperSwitch === 'function') {
        resetAuthorEditsForPaperSwitch();
      }
      if (resetPaperState) {
        fileSwitchEpoch += 1;
        if (metaAbortCtrl) metaAbortCtrl.abort();
        if (zhAbortCtrl) zhAbortCtrl.abort();
        if (textAbortCtrl) textAbortCtrl.abort();
        currentPdfPath = '';
        currentPaperDir = '';
        currentZhPath = '';
        currentTexPath = '';
        currentTexUri = '';
        currentFile = '';
        currentMeta = null;
        currentZh = null;
        currentTex = null;
        currentPage = 1;
        lastKnownViewportAnchor = null;
        pendingViewportRestore = null;
        texDirty = false;
        texConflictPending = false;
        if (typeof viewerInner !== 'undefined' && viewerInner) viewerInner.textContent = '';
        if (typeof zhList !== 'undefined' && zhList) zhList.textContent = '';
        if (typeof fileSelect !== 'undefined' && fileSelect) fileSelect.textContent = '';
        if (typeof pageCountEl !== 'undefined' && pageCountEl) pageCountEl.textContent = '0';
        if (typeof pageInput !== 'undefined' && pageInput) { pageInput.value = '1'; pageInput.max = 1; }
        if (typeof texTextarea !== 'undefined' && texTextarea) texTextarea.value = '';
        if (typeof guidePdfInput !== 'undefined' && guidePdfInput) guidePdfInput.value = '';
        if (typeof guideZhInput !== 'undefined' && guideZhInput) guideZhInput.value = '';
        projectPickerState.activeProjectName = '';
        projectPickerState.activeProjectRoot = '';
        updateProjectSwitchBtnLabel();
      }
      return true;
    }

    function installRemoteRoomRpcProxy(rpcUrl, token) {
      if (!IS_MCP_APP || !MCP_BRIDGE || typeof MCP_BRIDGE.callTool !== 'function') return false;
      if (!_origLocalCallTool) {
        _origLocalCallTool = MCP_BRIDGE.callTool.bind(MCP_BRIDGE);
      }
      collabState.remoteRpcUrl = rpcUrl;
      if (typeof window !== 'undefined') window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__ = true;
      if (MCP_BRIDGE && typeof MCP_BRIDGE.setRemoteCollabActive === 'function') {
        MCP_BRIDGE.setRemoteCollabActive(true);
      }
      MCP_BRIDGE.callTool = async (name, args = {}, priorityOrOpts = 0) => {
        const tname = String(name || '');
        if (_LOCAL_ONLY_TOOLS.has(tname)) {
          return await _origLocalCallTool(tname, args, priorityOrOpts);
        }
        const isLong = (
          tname === 'app_compile_tex'
          || tname === 'app_build_diff_pdf'
          || tname === 'app_git_sync'
          || tname === 'app_search_venue_refs'
          || tname === 'app_download_venue_ref'
        );
        const proxyRes = await _origLocalCallTool(
          'app_collab_proxy',
          {
            url: rpcUrl,
            method: 'POST',
            token,
            payload: {
              name: tname,
              user: collabState.user || undefined,
              arguments: args && typeof args === 'object' ? args : {},
            },
            timeout: isLong ? 115 : 30,
          },
          priorityOrOpts,
        );
        if (!proxyRes || typeof proxyRes !== 'object') {
          throw new Error('远端协同房间无响应');
        }
        if (proxyRes.ok === false) {
          const innerErr = proxyRes.data && typeof proxyRes.data === 'object' ? proxyRes.data.error : null;
          const emsg = proxyRes.error || innerErr || `远端协同请求失败 (HTTP ${proxyRes.status || 0})`;
          throw new Error(typeof emsg === 'string' ? emsg : (emsg.message || JSON.stringify(emsg)));
        }
        const rpcData = (proxyRes.data && typeof proxyRes.data === 'object' && Object.keys(proxyRes.data).length) ? proxyRes.data : proxyRes;
        if (!rpcData || typeof rpcData !== 'object') {
          throw new Error('远端协同房间无响应');
        }
        if (rpcData.error) {
          const emsg = typeof rpcData.error === 'string' ? rpcData.error : (rpcData.error.message || JSON.stringify(rpcData.error));
          throw new Error(emsg);
        }
        const result = rpcData.result || rpcData;
        if (result && result.isError) {
          const txt = Array.isArray(result.content)
            ? result.content.map((b) => (b && b.text) || '').join('\n').trim()
            : '远端工具返回错误';
          throw new Error(txt || '远端工具返回错误');
        }
        if (result && result.structuredContent !== undefined) return result.structuredContent;
        return result;
      };
      return true;
    }

    if (collabJoinBtn && collabJoinUrlInput) {
      collabJoinBtn.onclick = async () => {
        const rawUrl = collabJoinUrlInput.value.trim();
        if (!rawUrl) { showToast('请粘贴协作者邀请链接'); return; }
        let parsed;
        try { parsed = new URL(rawUrl); } catch (_) { showToast('链接格式不正确'); return; }
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
          showToast('仅支持 http:// 或 https:// 协同链接');
          return;
        }
        const m = parsed.pathname.match(/^\/r\/([^/]+)/);
        const tok = parsed.searchParams.get('token') || '';
        if (!m || !tok) {
          showToast('链接需包含 /r/<roomId>?token=<token>');
          return;
        }
        // In standalone browser HTTP mode, navigate straight to the full remote room page
        if (!IS_MCP_APP) {
          window.location.href = rawUrl;
          return;
        }
        const nick = (collabJoinNickInput && collabJoinNickInput.value.trim()) || collabState.user || 'Collaborator';
        collabState.user = nick.slice(0, 40);
        safeStorageSet('chengmen_collab_nick', collabState.user);
        if (collabNickInput) collabNickInput.value = collabState.user;
        const rid = decodeURIComponent(m[1]);
        const wsProto = parsed.protocol === 'https:' ? 'wss:' : 'ws:';
        const rpcUrl = `${parsed.origin}/r/${encodeURIComponent(rid)}/rpc`;
        const wsUrl = `${wsProto}//${parsed.host}/r/${encodeURIComponent(rid)}/ws`;
        const apiBase = `${parsed.origin}/r/${encodeURIComponent(rid)}/api`;

        await ensureWorkspaceUrisSeeded(350);
        const joinedWs = currentCollabWsKey();
        collabState.joinedWsKey = joinedWs;

        // Route all paper reading/editing/compile tools to the host's room so zero git clone is needed!
        installRemoteRoomRpcProxy(rpcUrl, tok);
        connectCollabRoom({
          roomId: rid,
          roomTitle: rid,
          token: tok,
          wsUrl,
          apiBase,
          user: collabState.user,
        });
        const joinSeq = collabState.roomSessionSeq;
        showToast('正在从房主加载论文 PDF 与中文对照...');
        try {
          const sc = await MCP_BRIDGE.callTool('open_paper', {}, 10);
          if (collabState.roomSessionSeq !== joinSeq || collabState.remoteRpcUrl !== rpcUrl) {
            return;
          }
          if (sc) {
            applyOpenPaperPayload(sc);
            const guestMeta = {
              isHost: false,
              roomId: rid,
              roomTitle: collabState.roomTitle || rid,
              token: tok,
              wsUrl,
              apiBase,
              rpcUrl,
              wsKey: joinedWs,
              user: collabState.user,
            };
            saveCollabSessionMeta(guestMeta);
            startCollabSessionHeartbeat(() => ({
              ...guestMeta,
              wsKey: collabState.joinedWsKey || joinedWs,
              roomTitle: collabState.roomTitle || guestMeta.roomTitle,
              user: collabState.user,
            }));
            if (collabPopover) collabPopover.classList.remove('open');
            showToast(`✅ 已接入房间 ${rid}，论文与中文对照已自动加载！`);
          }
        } catch (err) {
          if (collabState.roomSessionSeq !== joinSeq || collabState.remoteRpcUrl !== rpcUrl) {
            return;
          }
          uninstallRemoteRoomRpcProxy();
          disconnectCollabRoom(true, { reloadIfDraft: false });
          collabState.joinedWsKey = '';
          const rawMsg = String((err && err.message) || err || '');
          const low = rawMsg.toLowerCase();
          if (low.includes('403') || low.includes('forbidden') || low.includes('invalid or missing room token')) {
            showToast('房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
          } else if (low.includes('404') || low.includes('not found')) {
            showToast('该协同房间未开启或已被房主关闭（HTTP 404）');
          } else {
            showToast('拉取房主论文失败: ' + rawMsg);
          }
        }
      };
    }


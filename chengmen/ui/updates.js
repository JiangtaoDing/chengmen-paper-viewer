    // =================================================================
    // Release Update Checker, Idle Auto-Updater & Hot-Reload Controller
    // =================================================================
    const updMenuWrap = document.getElementById('updMenuWrap');
    const updMenuBtn = document.getElementById('updMenuBtn');
    const updBtnLabel = document.getElementById('updBtnLabel');
    const updPopover = document.getElementById('updPopover');
    const updVersionTitle = document.getElementById('updVersionTitle');
    const updInstallBadge = document.getElementById('updInstallBadge');
    const updStatusLine = document.getElementById('updStatusLine');
    const updHostNoticeBox = document.getElementById('updHostNoticeBox');
    const updHostNoticeText = document.getElementById('updHostNoticeText');
    const updDismissNoticeBtn = document.getElementById('updDismissNoticeBtn');
    const updNotesBox = document.getElementById('updNotesBox');
    const updReloadUiBtn = document.getElementById('updReloadUiBtn');
    const updApplyBtn = document.getElementById('updApplyBtn');
    const updCheckBtn = document.getElementById('updCheckBtn');
    const updSkipBtn = document.getElementById('updSkipBtn');
    const updRollbackBtn = document.getElementById('updRollbackBtn');
    const updPolicySelect = document.getElementById('updPolicySelect');
    const updChannelSelect = document.getElementById('updChannelSelect');
    const updMirrorInput = document.getElementById('updMirrorInput');
    const updSaveMirrorBtn = document.getElementById('updSaveMirrorBtn');
    const updMetaFooter = document.getElementById('updMetaFooter');

    if (updBtnLabel && VIEWER_UI_VERSION) {
      updBtnLabel.textContent = `v${VIEWER_UI_VERSION}`;
    }

    const updaterUiState = {
      data: null,
      busy: false,
      idleRetryTimer: null,
      idleRetryCount: 0,
      hostNoticeToasted: false,
      lastActionError: '',
      unconfirmedVersion: '',
      pendingApplyConfirm: false,
      pendingApplyConfirmTimer: null,
      pendingApplyWarnText: '',
      pendingRollbackConfirm: false,
      pendingRollbackConfirmTimer: null,
      pendingReloadConfirm: false,
      pendingReloadConfirmTimer: null,
      pendingReloadWarnText: '',
      lastLocalStatusPollAt: 0,
    };

    function hasPendingUpdaterConfirm() {
      return Boolean(
        updaterUiState.pendingApplyConfirm
        || updaterUiState.pendingRollbackConfirm
        || updaterUiState.pendingReloadConfirm
      );
    }

    function clearUpdaterConfirmState() {
      updaterUiState.pendingApplyConfirm = false;
      updaterUiState.pendingApplyWarnText = '';
      if (updaterUiState.pendingApplyConfirmTimer) {
        clearTimeout(updaterUiState.pendingApplyConfirmTimer);
        updaterUiState.pendingApplyConfirmTimer = null;
      }
      updaterUiState.pendingRollbackConfirm = false;
      if (updaterUiState.pendingRollbackConfirmTimer) {
        clearTimeout(updaterUiState.pendingRollbackConfirmTimer);
        updaterUiState.pendingRollbackConfirmTimer = null;
      }
      updaterUiState.pendingReloadConfirm = false;
      updaterUiState.pendingReloadWarnText = '';
      if (updaterUiState.pendingReloadConfirmTimer) {
        clearTimeout(updaterUiState.pendingReloadConfirmTimer);
        updaterUiState.pendingReloadConfirmTimer = null;
      }
    }

    const _IS_REMOTE_GUEST_PAGE = Boolean(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl);
    if (_IS_REMOTE_GUEST_PAGE) {
      if (updMenuWrap) updMenuWrap.style.display = 'none';
      if (openPaperPickerBtn) openPaperPickerBtn.style.display = 'none';
      if (fileSelect) fileSelect.disabled = true;
    }

    async function callUpdaterApi(action, opts = {}) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) throw new Error('MCP bridge unavailable');
        return await MCP_BRIDGE.callTool('app_updater', { action, ...opts }, 2);
      }
      if (action === 'status') {
        const qs = new URLSearchParams({ action });
        const resp = await fetch('/api/update?' + qs.toString(), { cache: 'no-store' });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok && !data.error) throw new Error('HTTP ' + resp.status);
        return data;
      }
      const resp = await fetch('/api/update', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Viewer-Token': VIEWER_TOKEN,
        },
        body: JSON.stringify({ action, ...opts }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok && !data.error) throw new Error('HTTP ' + resp.status);
      return data;
    }

    function isEditorIdleForAutoUpdate() {
      if (document.hidden) return false;
      if (hasPendingPaperEdits()) return false;
      if (typeof collabState !== 'undefined' && collabState && (collabState.connected || collabState.connecting)) return false;
      if (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running) return false;
      return true;
    }

    async function waitForServerVersionReady(healthUrl, expectedVer, oldInstanceId = '', maxAttempts = 28) {
      for (let i = 0; i < maxAttempts; i += 1) {
        await new Promise((r) => setTimeout(r, 450));
        try {
          const resp = await fetch(healthUrl, { cache: 'no-store' });
          if (!resp.ok) continue;
          const info = await resp.json().catch(() => null);
          if (!info || !info.ok) continue;
          if (oldInstanceId && (!info.instanceId || info.instanceId === oldInstanceId)) continue;
          if (expectedVer && info.version && info.version !== expectedVer) continue;
          return true;
        } catch (_) {
          // Server is restarting; keep polling
        }
      }
      return false;
    }

    function reloadWhenReady(ready) {
      if (hasPendingPaperEdits()) {
        showToast('已保留当前编辑，保存并结束编译后再刷新阅读器');
      } else if (!ready) {
        showToast('未能确认新版服务已就绪，已保留当前页面，请稍后再刷新');
      } else {
        window.location.reload();
        return;
      }
      updaterUiState.busy = false;
      renderUpdaterUi(updaterUiState.data || {});
    }

    function hasPanelDraft() {
      return Boolean(commentNewText?.value.trim() || reviewModalBackdrop?.classList.contains('open')
        || venueRefsModal?.classList.contains('open')
        || Array.from(document.querySelectorAll('.comment-reply-row input')).some(input => input.value.trim()));
    }

    function panelSnapshot() {
      if (hasPanelDraft()) throw new Error('请先处理批注、回复或打开的编辑窗口，再原位更新');
      if (hasPendingPaperEdits() || inlineCardEdit || diffPdfState?.active ||
          collabState?.connected || collabState?.connecting || lanRoomState?.running ||
          collabState?.remoteRpcUrl || sessionLost) {
        throw new Error('请先完成编辑、编译或协同会话，再原位更新');
      }
      return {
        payload: currentMeta ? {
          has_paper:true, pdf_path:currentPdfPath, paper_dir:currentPaperDir,
          file:currentFile, zh_path:currentZhPath, meta:currentMeta, zh:currentZh,
          recent_papers:recentPapers,
          ui_state:{zhVisible, rightPaneMode, texWrap, texSyntaxOn, texTreeVisible,
            texEngine, splitDir, zhFilterMode, zhFontSize, autoFollow, showPdfLockMarks, zoomMode, zoomScale},
        } : null,
        page:currentPage, anchor:captureViewerScrollAnchor() || lastKnownViewportAnchor,
        zhScroll:zhList.scrollTop, selectedZhId, activeSent, filter:zhFilterInput.value,
      };
    }

    let attemptedPanelVersion = '';
    async function refreshCodexPanel() {
      try {
        panelSnapshot();
        attemptedPanelVersion = updaterUiState.data?.current_version || '';
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        const expected = attemptedPanelVersion;
        await window.__cmPanel.refresh(panelSnapshot, decodeGzipBase64ToText, expected);
      } catch (error) {
        updaterUiState.busy = false;
        updaterUiState.lastActionError = '暂未刷新面板：' + error.message;
        renderUpdaterUi(updaterUiState.data || {});
        showToast(updaterUiState.lastActionError);
      }
    }

    async function triggerPostUpdateReload(res) {
      if (res?.status) renderUpdaterUi(res.status);
      if (hasPendingPaperEdits()) {
        showToast('版本已切换，已保留当前编辑。保存或结束编译后请重新加载阅读器');
        return;
      }
      const targetVer = String((res && res.new_version) || '').trim();
      const verb = targetVer ? `v${targetVer}` : '新版本';
      if (IS_MCP_APP) {
        if (!window.__CHENGMEN_RPC_TOKEN__) {
          if (window.__cmPanel) return refreshCodexPanel();
          // Pure SEP-1865 MCP App iframe (non-Sidecar): avoid blank reload; instruct host reopen
          if (res && res.status) renderUpdaterUi(res.status);
          showToast(`✅ 已更新至 ${verb}！请关闭并重新打开阅读器面板（或在插件页开关一次）以加载新版本。`);
          return;
        }
        const collabRestartHint = Boolean(
          res && res.collab_server_changed && typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running
        );
        if (res && res.server_mjs_changed) {
          showToast(`✅ 已切换至 ${verb}，正在平滑重启 Sidecar...`);
          let oldInstanceId = '';
          try {
            const rResp = await fetch('/_chengmen_restart', {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json',
                'X-Chengmen-Token': window.__CHENGMEN_RPC_TOKEN__,
              },
              body: '{}',
            });
            const rData = await rResp.json().catch(() => null);
            if (rData && rData.instanceId) oldInstanceId = String(rData.instanceId);
          } catch (_) {}
          reloadWhenReady(await waitForServerVersionReady('/healthz', targetVer, oldInstanceId, 30));
          return;
        }
        showToast(
          collabRestartHint
            ? `✅ 已切换至 ${verb}，正在热重载界面（重开局域网房间即可启用新版协同服务）...`
            : `✅ 已切换至 ${verb}，正在热重载界面...`
        );
        reloadWhenReady(!targetVer || await waitForServerVersionReady('/healthz', targetVer, '', 12));
        return;
      }
      showToast(`✅ 已切换至 ${verb}，正在重启本地服务...`);
      let oldInstanceId = '';
      try {
        const rResp = await fetch('/api/restart', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-Viewer-Token': VIEWER_TOKEN,
          },
          body: '{}',
        });
        const rData = await rResp.json().catch(() => null);
        if (rData && rData.instanceId) oldInstanceId = String(rData.instanceId);
      } catch (_) {}
      reloadWhenReady(await waitForServerVersionReady('/api/healthz', targetVer, oldInstanceId, 30));
    }

    function computeUiStaleState(data) {
      const curVer = String((data && data.current_version) || '0.0.0').trim() || '0.0.0';
      const pageVer = String(VIEWER_UI_VERSION || '').trim();
      const pageHash = String(VIEWER_UI_HASH || '').trim();
      const diskUiHash = String((data && data.disk_ui_hash) || '').trim();
      const uiStaleVersion = Boolean(pageVer && curVer && curVer !== '0.0.0' && pageVer !== curVer);
      const uiStaleBuild = Boolean(!uiStaleVersion && pageHash && diskUiHash && pageHash !== diskUiHash);
      return {
        curVer,
        pageVer,
        displayVer: (curVer && curVer !== '0.0.0') ? curVer : (pageVer || '0.0.0'),
        uiStaleVersion,
        uiStaleBuild,
        uiNeedsReload: uiStaleVersion || uiStaleBuild,
      };
    }

    function renderUpdaterUi(data) {
      if (!data || typeof data !== 'object') return;
      updaterUiState.data = data;
      const stale = computeUiStaleState(data);
      const curVer = stale.curVer;
      if (updaterUiState.unconfirmedVersion && (updaterUiState.unconfirmedVersion === curVer || (data.ok && data.update_available === false && data.latest_version && data.current_version))) updaterUiState.unconfirmedVersion = '';
      const displayVer = stale.displayVer;
      const latVer = String(data.latest_version || '');
      const hasUpd = Boolean(data.update_available);
      const isSkipped = Boolean(data.is_skipped);
      const showAlert = hasUpd && !isSkipped;
      const isPureMcpApp = Boolean(IS_MCP_APP && !window.__CHENGMEN_RPC_TOKEN__ && !window.__cmPanel);
      const reloadBtnLabel = stale.uiStaleVersion ? `🔄 刷新至 v${curVer}` : '🔄 刷新加载新版界面';
      const install = (data.install && typeof data.install === 'object') ? data.install : {};
      const manifest = (data.manifest && typeof data.manifest === 'object') ? data.manifest : null;
      const backups = Array.isArray(data.backups) ? data.backups : [];

      if (updMenuBtn) {
        updMenuBtn.classList.toggle('stale-ui', stale.uiNeedsReload);
        updMenuBtn.classList.toggle('has-update', !stale.uiNeedsReload && showAlert);
        if (stale.uiStaleVersion) {
          updMenuBtn.title = isPureMcpApp
            ? `当前旧版 MCP App 标签页仍在运行 v${stale.pageVer}（本机已安装 v${curVer}），请关闭此旧标签并改用原生侧栏「Chengmen 论文双语阅读器」`
            : `当前标签页仍在运行旧版 v${stale.pageVer}，本机已安装 v${curVer}，点击刷新以加载新版界面`;
        } else if (stale.uiStaleBuild) {
          updMenuBtn.title = isPureMcpApp
            ? `本机插件界面已更新（v${displayVer}），当前旧版 MCP App 标签页无法原地重载，请关闭此旧标签并改用原生侧栏「Chengmen 论文双语阅读器」`
            : `本机插件界面已更新（v${displayVer}），当前标签页仍为旧缓存，点击刷新以生效`;
        } else if (showAlert) {
          updMenuBtn.title = `发现新版本 v${latVer}（当前 v${displayVer}），点击查看更新并一键热升级`;
        } else {
          updMenuBtn.title = `Chengmen Paper Viewer v${displayVer}（点击检查更新与配置自动更新）`;
        }
      }
      if (updBtnLabel) {
        if (stale.uiStaleVersion) {
          updBtnLabel.textContent = isPureMcpApp ? `⚠ 旧版 v${stale.pageVer}` : `↻ 刷新 v${curVer}`;
        } else if (stale.uiStaleBuild) {
          updBtnLabel.textContent = isPureMcpApp ? '⚠ 界面已过期' : '↻ 刷新页面';
        } else {
          updBtnLabel.textContent = showAlert ? `⬆ v${latVer}` : `v${displayVer}`;
        }
      }
      if (updVersionTitle) {
        if (stale.uiStaleVersion) {
          updVersionTitle.textContent = `页面 v${stale.pageVer} → 已装 v${curVer}`;
        } else if (stale.uiStaleBuild) {
          updVersionTitle.textContent = `页面待刷新 (v${displayVer})`;
        } else {
          updVersionTitle.textContent = hasUpd ? `v${displayVer} → v${latVer}` : `当前版本 v${displayVer}`;
        }
      }
      if (updInstallBadge) {
        if (install.dev_protected) {
          updInstallBadge.textContent = '开发保护';
        } else if (install.mode === 'git') {
          updInstallBadge.textContent = 'Git 安装';
        } else {
          updInstallBadge.textContent = 'Release';
        }
      }

      if (updStatusLine) {
        if (updaterUiState.busy) {
          updStatusLine.textContent = '⏳ 正在执行更新/校验操作，请勿关闭窗口...';
          updStatusLine.style.color = '';
        } else if (updaterUiState.unconfirmedVersion && !updaterUiState.lastActionError) {
          updStatusLine.textContent = '⚠ 更新请求超时，结果尚未确认。请先检查更新，避免重复安装。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.pendingReloadConfirm) {
          updStatusLine.textContent = updaterUiState.pendingReloadWarnText || '⚠ 刷新页面将重新加载界面，请在 8 秒内再次点击确认刷新。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.pendingApplyConfirm) {
          updStatusLine.textContent = updaterUiState.pendingApplyWarnText || '⚠ 更新后将刷新页面，请在 8 秒内再次点击按钮确认立即更新。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.pendingRollbackConfirm) {
          updStatusLine.textContent = '⚠ 确认回滚到更新前备份的上一版本吗？请在 8 秒内再次点击按钮确认回滚。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.lastActionError) {
          updStatusLine.textContent = `❌ ${updaterUiState.lastActionError}`;
          updStatusLine.style.color = '#f87171';
        } else if (stale.uiNeedsReload) {
          const oldDesc = stale.uiStaleVersion ? `旧版前端 v${stale.pageVer}` : '旧版缓存页面';
          updStatusLine.textContent = isPureMcpApp
            ? `⚠ 当前旧版 MCP App 标签页仍停留在${oldDesc}（本机已安装 v${displayVer}），请关闭此旧标签并打开侧栏「Chengmen 论文双语阅读器」。`
            : `⚠ 当前标签页仍在运行${oldDesc}（本机已安装 v${displayVer}），点击下方「${reloadBtnLabel}」即可生效。`;
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (install.dev_protected && hasUpd) {
          updStatusLine.textContent = `🔒 发现新版本 v${latVer}（${install.reason || '当前目录处于开发保护状态，已禁止自动覆写'}）`;
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (data.error && !hasUpd) {
          updStatusLine.textContent = `检查更新失败：${data.error}`;
          updStatusLine.style.color = '#f87171';
        } else if (hasUpd) {
          const skipTag = isSkipped ? '（已跳过提醒）' : '';
          const brkTag = manifest && manifest.breaking ? ' · 含破坏性变更，请手动确认' : '';
          updStatusLine.textContent = `发现新版本 v${latVer}${skipTag}${brkTag}`;
          updStatusLine.style.color = '';
        } else if (data.last_checked_iso) {
          updStatusLine.textContent = `已是最新版本 v${displayVer}`;
          updStatusLine.style.color = '';
        } else {
          updStatusLine.textContent = `当前运行 v${displayVer}，点击「检查更新」获取最新 Release`;
          updStatusLine.style.color = '';
        }
      }

      const notice = String(data.pending_host_reload_notice || '').trim();
      if (updHostNoticeBox && updHostNoticeText) {
        updHostNoticeText.textContent = notice;
        updHostNoticeBox.classList.toggle('open', Boolean(notice));
        if (notice && !updaterUiState.hostNoticeToasted) {
          updaterUiState.hostNoticeToasted = true;
          showToast(notice);
        }
      }

      const notes = String((manifest && (manifest.notes_zh || manifest.notes_en)) || '').trim();
      if (updNotesBox) {
        if (hasUpd && notes) {
          updNotesBox.textContent = notes;
          updNotesBox.classList.add('open');
        } else {
          updNotesBox.textContent = '';
          updNotesBox.classList.remove('open');
        }
      }

      if (updReloadUiBtn) {
        updReloadUiBtn.style.display = (stale.uiNeedsReload && !isPureMcpApp) ? 'inline-flex' : 'none';
        updReloadUiBtn.disabled = updaterUiState.busy;
        updReloadUiBtn.textContent = updaterUiState.pendingReloadConfirm
          ? '⚠ 再次点击确认刷新'
          : reloadBtnLabel;
        updReloadUiBtn.title = stale.uiStaleVersion
          ? `重载当前标签页以从 v${stale.pageVer} 切换至已安装的 v${curVer}`
          : '重载当前标签页以加载最新同步的插件界面';
      }

      if (updApplyBtn) {
        updApplyBtn.style.display = hasUpd ? 'inline-flex' : 'none';
        updApplyBtn.disabled = updaterUiState.busy || Boolean(install.dev_protected);
        updApplyBtn.textContent = updaterUiState.busy
          ? '⏳ 更新中...'
          : (updaterUiState.pendingApplyConfirm ? '⚠ 再次点击确认更新' : `⬇ 立即更新到 v${latVer}`);
        updApplyBtn.title = install.dev_protected
          ? (install.reason || '当前目录处于开发保护状态')
          : '下载、校验 SHA-256、备份当前版本并原子热替换';
      }
      if (updCheckBtn) {
        updCheckBtn.disabled = updaterUiState.busy;
        updCheckBtn.textContent = updaterUiState.busy ? '检查中...' : '↻ 检查更新';
      }
      if (updSkipBtn) {
        updSkipBtn.style.display = (hasUpd && !isSkipped) ? 'inline-flex' : 'none';
        updSkipBtn.disabled = updaterUiState.busy;
      }
      if (updRollbackBtn) {
        const canRb = backups.length > 0 && install.mode !== 'git' && !install.dev_protected;
        updRollbackBtn.style.display = canRb ? 'inline-flex' : 'none';
        updRollbackBtn.disabled = updaterUiState.busy;
        if (canRb) {
          updRollbackBtn.textContent = updaterUiState.pendingRollbackConfirm
            ? '⚠ 再次点击确认回滚'
            : `↩ 回滚至 v${backups[0].from_version || '上版'}`;
        }
      }

      if (updPolicySelect && data.policy) updPolicySelect.value = data.policy;
      if (updChannelSelect && data.channel) updChannelSelect.value = data.channel;
      if (updMirrorInput && document.activeElement !== updMirrorInput) {
        updMirrorInput.value = String(data.mirror_url || '');
      }
      if (updMetaFooter) {
        const parts = [];
        if (data.last_checked_iso) parts.push(`上次检查: ${data.last_checked_iso}`);
        if (data.last_source_via_mirror) parts.push('通过镜像获取');
        if (install.dev_protected && install.reason) parts.push(install.reason);
        updMetaFooter.textContent = parts.join(' · ');
      }
    }

    async function runUpdaterApply({ fromAuto = false } = {}) {
      if (updaterUiState.busy) return;
      if (fromAuto && updaterUiState.unconfirmedVersion) return;
      if (fromAuto && !isEditorIdleForAutoUpdate()) return;
      // Sandboxed Antigravity Sidecar / WebViews silently block window.confirm() (always returns false).
      // Use an in-popover two-step click confirmation instead when busy so updates work reliably everywhere!
      if (!fromAuto && !isEditorIdleForAutoUpdate()) {
        const busyWarn = [];
        if (hasPendingPaperEdits()) busyWarn.push('有未保存的编辑或正在保存、编译');
        if (typeof collabState !== 'undefined' && collabState && collabState.connected) busyWarn.push('当前正在多人协同房间中');
        if (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running) busyWarn.push('本机局域网房间运行中');
        if (busyWarn.length && !updaterUiState.pendingApplyConfirm) {
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          updaterUiState.pendingApplyConfirm = true;
          updaterUiState.pendingApplyWarnText = `⚠ 检测到${busyWarn.join('、')}，更新后将刷新页面。请在 8 秒内再次点击「确认更新」继续。`;
          updaterUiState.pendingApplyConfirmTimer = setTimeout(() => {
            updaterUiState.pendingApplyConfirm = false;
            updaterUiState.pendingApplyWarnText = '';
            updaterUiState.pendingApplyConfirmTimer = null;
            if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          }, 8000);
          renderUpdaterUi(updaterUiState.data || {});
          showToast(updaterUiState.pendingApplyWarnText);
          return;
        }
      }
      clearUpdaterConfirmState();
      updaterUiState.lastActionError = '';
      const target = updaterUiState.data?.latest_version;
      updaterUiState.unconfirmedVersion = '';
      let awaitingApply = true;
      updaterUiState.busy = true;
      renderUpdaterUi(updaterUiState.data || {});
      try {
        showToast(fromAuto ? '⬇ 正在后台自动下载并校验新版本...' : '⬇ 正在下载并校验新版本（如直连较慢将自动切换国内镜像）...');
        const res = await callUpdaterApi('apply', { auto_pip: false });
        awaitingApply = false;
        if (!res || !res.ok) {
          const msg = String((res && res.error) || '更新失败');
          updaterUiState.lastActionError = `更新失败：${msg}`;
          showToast('❌ ' + updaterUiState.lastActionError);
          if (res && res.status) renderUpdaterUi(res.status);
          else renderUpdaterUi(updaterUiState.data || {});
          return;
        }
        if (res.already_latest) {
          showToast(res.message || '当前已是最新版本');
          if (res.status) renderUpdaterUi(res.status);
          return;
        }
        if (res.pip_required) {
          showToast('⚠ 新版本更新了 Python 依赖，请在终端执行 pip install -r requirements.txt');
        }
        await triggerPostUpdateReload(res);
      } catch (err) {
        const emsg = String((err && err.message) || err);
        if (awaitingApply && target && (err?.code === -32001 || /-32001|timed?\s*out|超时/i.test(emsg))) {
          // The host can stop waiting while the worker is still installing.
          // Only query local status. Never repeat apply or reload a dirty editor.
          updaterUiState.unconfirmedVersion = target;
          showToast('更新请求超时，正在核对本机版本…');
          for (const delay of [0, 2000, 5000]) {
            if (delay) await new Promise(resolve => setTimeout(resolve, delay));
            let status;
            try {
              status = await callUpdaterApi('status');
            } catch {
              break;
            }
            if (!status?.ok) break;
            renderUpdaterUi(status);
            if (!updaterUiState.unconfirmedVersion) {
              if (window.__cmPanel) return await refreshCodexPanel();
              showToast(`本机已安装 v${status.current_version}，请保存编辑后重新打开阅读器`);
              return;
            }
          }
          return;
        }
        updaterUiState.lastActionError = `更新异常：${emsg}`;
        showToast('❌ ' + updaterUiState.lastActionError);
      } finally {
        updaterUiState.busy = false;
        renderUpdaterUi(updaterUiState.data || {});
      }
    }

    function scheduleIdleAutoUpdate(stData) {
      if (!stData || !stData.should_auto_apply) return;
      if (updaterUiState.idleRetryTimer) {
        clearTimeout(updaterUiState.idleRetryTimer);
        updaterUiState.idleRetryTimer = null;
      }
      if (isEditorIdleForAutoUpdate()) {
        runUpdaterApply({ fromAuto: true });
        return;
      }
      if (updaterUiState.idleRetryCount >= 12) return;
      updaterUiState.idleRetryCount += 1;
      updaterUiState.idleRetryTimer = setTimeout(() => {
        updaterUiState.idleRetryTimer = null;
        scheduleIdleAutoUpdate(updaterUiState.data);
      }, 30000);
    }

    async function refreshUpdaterStatus(doCheck = false, forceCheck = false) {
      if (_IS_REMOTE_GUEST_PAGE) return;
      if (!forceCheck && (updaterUiState.busy || hasPendingUpdaterConfirm())) return;
      updaterUiState.lastLocalStatusPollAt = Date.now();
      try {
        const res = await callUpdaterApi(doCheck ? 'check' : 'status', { force: forceCheck });
        if (!forceCheck && (updaterUiState.busy || hasPendingUpdaterConfirm())) return;
        if (res) {
          renderUpdaterUi(res);
          if (window.__cmPanel && !doCheck && res.ok && computeUiStaleState(res).uiStaleVersion
              && res.current_version !== attemptedPanelVersion && isEditorIdleForAutoUpdate()
              && !hasPanelDraft() && !inlineCardEdit && !diffPdfState?.active && !collabState?.remoteRpcUrl) {
            await refreshCodexPanel();
            return;
          }
          if (doCheck && res.should_auto_apply) {
            scheduleIdleAutoUpdate(res);
          }
        }
      } catch (err) {
        if (forceCheck) {
          showToast('检查更新失败：' + String((err && err.message) || err));
        }
      }
    }

    if (updMenuBtn && updPopover) {
      updMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (gitPopover) gitPopover.classList.remove('open');
        if (lockPopover) lockPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        const opening = !updPopover.classList.contains('open');
        updPopover.classList.toggle('open', opening);
        if (opening) {
          positionPopoverBelow(updMenuBtn, updPopover);
          refreshUpdaterStatus(false, false);
        } else {
          clearUpdaterConfirmState();
        }
      };
      updPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => {
        if (updPopover.classList.contains('open')) {
          updPopover.classList.remove('open');
          clearUpdaterConfirmState();
        }
      });
    }

    if (updCheckBtn) {
      updCheckBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        updaterUiState.lastLocalStatusPollAt = Date.now();
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        try {
          const res = await callUpdaterApi('check', { force: true });
          updaterUiState.busy = false;
          if (res && !res.ok && res.error) {
            updaterUiState.lastActionError = `检查更新失败：${res.error}`;
          }
          if (res) renderUpdaterUi(res);
          if (res && res.update_available) {
            showToast(`发现新版本 v${res.latest_version}！`);
          } else if (res && res.ok) {
            const staleNow = computeUiStaleState(res);
            const isPureMcpNow = Boolean(IS_MCP_APP && !window.__CHENGMEN_RPC_TOKEN__ && !window.__cmPanel);
            const btnTxt = staleNow.uiStaleVersion ? `🔄 刷新至 v${staleNow.curVer}` : '🔄 刷新加载新版界面';
            showToast(
              staleNow.uiNeedsReload
                ? (isPureMcpNow
                  ? `本机已安装最新 v${res.current_version}，请关闭此旧标签页并改用侧栏「Chengmen 论文双语阅读器」`
                  : `本机已安装最新 v${res.current_version}，当前标签页仍在运行旧界面，请点击「${btnTxt}」生效`)
                : `当前已是最新版本 v${res.current_version}`
            );
          } else {
            showToast('检查更新失败：' + String((res && res.error) || '请检查网络或配置国内镜像'));
          }
        } catch (err) {
          updaterUiState.busy = false;
          updaterUiState.lastActionError = '检查更新异常：' + String((err && err.message) || err);
          if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          showToast(updaterUiState.lastActionError);
        }
      };
    }

    if (updReloadUiBtn) {
      updReloadUiBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        const isPureMcpApp = Boolean(IS_MCP_APP && !window.__CHENGMEN_RPC_TOKEN__ && !window.__cmPanel);
        if (isPureMcpApp) {
          const cur = (updaterUiState.data && updaterUiState.data.current_version) || '';
          showToast(`请关闭此旧标签页，并改用原生侧栏「Chengmen 论文双语阅读器」以加载最新${cur ? ' v' + cur : '界面'}。`);
          return;
        }
        if (window.__cmPanel) return refreshCodexPanel();
        const reloadWarn = [];
        if (hasPendingPaperEdits()) {
          showToast('请先保存或取消编辑，等待编译结束后再刷新阅读器');
          return;
        }
        if (!IS_MCP_APP && typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running) {
          reloadWarn.push('局域网协同房间正在运行（重启服务会断开）');
        } else if (typeof collabState !== 'undefined' && collabState && collabState.connected) {
          reloadWarn.push('当前正在多人协同房间中');
        }
        if (reloadWarn.length && !updaterUiState.pendingReloadConfirm) {
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          updaterUiState.pendingReloadConfirm = true;
          updaterUiState.pendingReloadWarnText = `⚠ 检测到${reloadWarn.join('、')}，请在 8 秒内再次点击确认刷新。`;
          updaterUiState.pendingReloadConfirmTimer = setTimeout(() => {
            updaterUiState.pendingReloadConfirm = false;
            updaterUiState.pendingReloadWarnText = '';
            updaterUiState.pendingReloadConfirmTimer = null;
            if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          }, 8000);
          renderUpdaterUi(updaterUiState.data || {});
          showToast(updaterUiState.pendingReloadWarnText);
          return;
        }
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        if (IS_MCP_APP) {
          showToast('🔄 正在刷新加载新版界面...');
          setTimeout(() => reloadWhenReady(true), 120);
          return;
        }
        // Standalone HTTP mode: restart local Python server so the refreshed page serves updated disk code
        const rawVer = String((updaterUiState.data && updaterUiState.data.current_version) || '').trim();
        const targetVer = (rawVer && rawVer !== '0.0.0') ? rawVer : '';
        showToast(`🔄 正在重启本地服务并加载新版界面${targetVer ? ' (v' + targetVer + ')' : ''}...`);
        let oldInstanceId = '';
        try {
          const rResp = await fetch('/api/restart', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: '{}',
          });
          const rData = await rResp.json().catch(() => null);
          if (!rResp.ok && rResp.status === 400) {
            updaterUiState.busy = false;
            updaterUiState.lastActionError = (rData && rData.error) || '当前为嵌入式服务，请由宿主程序重启以加载新版界面';
            renderUpdaterUi(updaterUiState.data || {});
            showToast('❌ ' + updaterUiState.lastActionError);
            return;
          }
          if (rData && rData.instanceId) oldInstanceId = String(rData.instanceId);
        } catch (_) {}
        reloadWhenReady(await waitForServerVersionReady('/api/healthz', targetVer, oldInstanceId, 24));
      };
    }

    if (updApplyBtn) {
      updApplyBtn.onclick = () => runUpdaterApply({ fromAuto: false });
    }

    if (updSkipBtn) {
      updSkipBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        const lat = updaterUiState.data && updaterUiState.data.latest_version;
        if (!lat) return;
        try {
          const res = await callUpdaterApi('set_config', { skipped_version: lat });
          if (res) renderUpdaterUi(res);
          showToast(`已跳过 v${lat} 的更新提醒`);
        } catch (err) {
          showToast('设置失败：' + String((err && err.message) || err));
        }
      };
    }

    if (updRollbackBtn) {
      updRollbackBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        if (!updaterUiState.pendingRollbackConfirm) {
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          updaterUiState.pendingRollbackConfirm = true;
          updaterUiState.pendingRollbackConfirmTimer = setTimeout(() => {
            updaterUiState.pendingRollbackConfirm = false;
            updaterUiState.pendingRollbackConfirmTimer = null;
            if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          }, 8000);
          renderUpdaterUi(updaterUiState.data || {});
          showToast('⚠ 确认回滚到上一版本吗？请在 8 秒内再次点击「确认回滚」');
          return;
        }
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        try {
          const res = await callUpdaterApi('rollback', {});
          if (!res || !res.ok) {
            const msg = String((res && res.error) || 'unknown error');
            updaterUiState.lastActionError = `回滚失败：${msg}`;
            showToast('❌ ' + updaterUiState.lastActionError);
            return;
          }
          await triggerPostUpdateReload(res);
        } catch (err) {
          updaterUiState.lastActionError = `回滚异常：${String((err && err.message) || err)}`;
          showToast('❌ ' + updaterUiState.lastActionError);
        } finally {
          updaterUiState.busy = false;
          renderUpdaterUi(updaterUiState.data || {});
        }
      };
    }

    if (updPolicySelect) {
      updPolicySelect.addEventListener('change', async () => {
        if (updaterUiState.busy) {
          if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          return;
        }
        try {
          const res = await callUpdaterApi('set_config', { policy: updPolicySelect.value });
          if (res) {
            renderUpdaterUi(res);
            if (res.should_auto_apply) scheduleIdleAutoUpdate(res);
          }
          showToast('已保存更新策略');
        } catch (err) {
          showToast('保存策略失败：' + String((err && err.message) || err));
        }
      });
    }

    if (updChannelSelect) {
      updChannelSelect.addEventListener('change', async () => {
        if (updaterUiState.busy) {
          if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          return;
        }
        try {
          const res = await callUpdaterApi('set_config', { channel: updChannelSelect.value });
          if (res) renderUpdaterUi(res);
          showToast(`已切换至 ${updChannelSelect.value} 通道`);
        } catch (err) {
          showToast('切换通道失败：' + String((err && err.message) || err));
        }
      });
    }

    if (updSaveMirrorBtn && updMirrorInput) {
      updSaveMirrorBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        try {
          const res = await callUpdaterApi('set_config', { mirror_url: updMirrorInput.value.trim() });
          if (res) renderUpdaterUi(res);
          showToast(updMirrorInput.value.trim() ? '已保存自定义镜像加速地址' : '已恢复默认直连 GitHub');
        } catch (err) {
          showToast('镜像地址无效：' + String((err && err.message) || err));
        }
      };
    }

    if (updPopover) {
      const chips = updPopover.querySelectorAll('.upd-mirror-chips button[data-mirror]');
      chips.forEach((btn) => {
        btn.onclick = async () => {
          if (updaterUiState.busy) return;
          const val = btn.getAttribute('data-mirror') || '';
          if (updMirrorInput) updMirrorInput.value = val;
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          try {
            const res = await callUpdaterApi('set_config', { mirror_url: val });
            if (res) renderUpdaterUi(res);
            showToast(val ? `已启用镜像 ${val}` : '已切换为直连 GitHub');
          } catch (err) {
            showToast('镜像设置失败：' + String((err && err.message) || err));
          }
        };
      });
    }

    if (updDismissNoticeBtn) {
      updDismissNoticeBtn.onclick = async () => {
        try {
          const res = await callUpdaterApi('set_config', { clear_host_reload_notice: true });
          if (res) renderUpdaterUi(res);
        } catch (_) {}
      };
    }

    // Delayed, non-blocking startup check (respects 6h cache & policy='off')
    if (!_IS_REMOTE_GUEST_PAGE) {
      setTimeout(async () => {
        await refreshUpdaterStatus(false, false);
        if (window.__cmPanel && attemptedPanelVersion) return;
        if (updaterUiState.data && updaterUiState.data.policy !== 'off') {
          await refreshUpdaterStatus(true, false);
        }
      }, 4500);
      if (window.__cmPanel) {
        setInterval(() => {
          if (!document.hidden && !sessionLost && Date.now() - updaterUiState.lastLocalStatusPollAt >= 25000) {
            refreshUpdaterStatus(false, false);
          }
        }, 30000);
      }
      // Lightweight local-only status re-check on tab focus (0 network calls) so stale tabs
      // immediately switch their badge to "↻ 刷新" after an upgrade in another tab / CLI.
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState !== 'visible' || _IS_REMOTE_GUEST_PAGE) return;
        if (updaterUiState.busy || hasPendingUpdaterConfirm()) return;
        const now = Date.now();
        if (now - (updaterUiState.lastLocalStatusPollAt || 0) < 15000) return;
        refreshUpdaterStatus(false, false);
      });
    }

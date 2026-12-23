    const projectPickerState = {
      activeProjectName: '',
      activeProjectRoot: '',
      workspaceUris: [],
      autoSwitchByWorkspace: safeStorageGet('paper_auto_ws_switch') !== '0',
      includeAllPdfs: false,
      catalog: null,
      selectedProjectId: '',
      loading: false,
      lastAutoSwitchedWsKey: '',
    };

    function updateProjectSwitchBtnLabel() {
      if (!openPaperPickerBtn) return;
      const pname = String(projectPickerState.activeProjectName || '').trim();
      if (pname) {
        const shortName = pname.length > 13 ? pname.slice(0, 12) + '…' : pname;
        openPaperPickerBtn.textContent = `📁 ${shortName} ▾`;
        openPaperPickerBtn.title = `按项目切换论文（当前项目：${pname}）`;
      } else {
        openPaperPickerBtn.textContent = '📂 换论文';
        openPaperPickerBtn.title = '按项目切换论文或打开本地 PDF';
      }
    }

    function canonicalizeCollabWsUri(raw) {
      let s = String(raw || '').trim();
      if (!s) return '';
      if (/^file:\/\//i.test(s)) {
        s = s.replace(/^file:\/\//i, '');
        try { s = decodeURIComponent(s); } catch (_) {}
        s = s.replace(/\\/g, '/').replace(/\/+$/, '');
        if (/^\/[a-zA-Z]:(?:\/|$)/.test(s)) s = s.slice(1);
        return 'file:///' + s.replace(/^\/+/, '').toLowerCase();
      }
      try { s = decodeURIComponent(s); } catch (_) {}
      return s.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    }

    function normalizeCollabWsKey(uris) {
      const list = Array.isArray(uris)
        ? uris
        : (typeof uris === 'string' && uris.trim() && uris.trim().toLowerCase() !== 'default' ? uris.split('|') : []);
      const clean = list.map(u => canonicalizeCollabWsUri(u)).filter(Boolean).sort();
      return clean.length ? clean.join('|') : 'default';
    }

    async function ensureWorkspaceUrisSeeded(timeoutMs = 350) {
      if (projectPickerState.workspaceUris.length) {
        return projectPickerState.workspaceUris;
      }
      if (MCP_BRIDGE && typeof MCP_BRIDGE.getWorkspaceUris === 'function') {
        const cached = MCP_BRIDGE.getWorkspaceUris();
        if (Array.isArray(cached) && cached.length) {
          const clean = cached.filter(u => typeof u === 'string' && u.trim());
          if (clean.length) {
            projectPickerState.workspaceUris = clean;
            return clean;
          }
        }
      }
      if (typeof window !== 'undefined' && window.sidecar && typeof window.sidecar.getWorkspaceUris === 'function') {
        try {
          const wsList = await Promise.race([
            window.sidecar.getWorkspaceUris(),
            new Promise((resolve) => setTimeout(() => resolve(null), timeoutMs)),
          ]);
          if (Array.isArray(wsList) && wsList.length) {
            const clean = wsList.filter(u => typeof u === 'string' && u.trim());
            if (clean.length && !projectPickerState.workspaceUris.length) {
              projectPickerState.workspaceUris = clean;
              return clean;
            }
          }
        } catch (_) {}
      }
      return projectPickerState.workspaceUris;
    }

    function renderProjectRootsBar() {
      if (!projectRootsChips) return;
      projectRootsChips.textContent = '';
      const roots = Array.isArray(projectPickerState.catalog?.scan_roots) ? projectPickerState.catalog.scan_roots : [];
      if (!roots.length) {
        const hint = document.createElement('span');
        hint.className = 'muted';
        hint.textContent = '未设置（可添加项目总目录）';
        projectRootsChips.appendChild(hint);
        return;
      }
      roots.forEach(r => {
        const chip = document.createElement('span');
        chip.className = 'proj-root-chip';
        const txt = document.createElement('span');
        txt.textContent = r.auto ? `${r.path} (自动)` : r.path;
        chip.appendChild(txt);
        if (!r.auto) {
          const rmBtn = document.createElement('button');
          rmBtn.type = 'button';
          rmBtn.textContent = '×';
          rmBtn.title = `移除扫描目录 ${r.path}`;
          rmBtn.addEventListener('click', () => loadProjectCatalog({ removeRoot: r.path }));
          chip.appendChild(rmBtn);
        }
        projectRootsChips.appendChild(chip);
      });
    }

    function renderProjectPickerLists() {
      if (!projectSidebarList || !projectPapersList) return;
      const q = String(projectSearchInput?.value || '').trim().toLowerCase();
      const allProjects = Array.isArray(projectPickerState.catalog?.projects) ? projectPickerState.catalog.projects : [];
      const filteredProjects = allProjects.filter(p => {
        if (!q) return true;
        if (String(p.name || '').toLowerCase().includes(q) || String(p.root || '').toLowerCase().includes(q)) return true;
        return (p.papers || []).some(f =>
          String(f.file || '').toLowerCase().includes(q)
          || String(f.rel_path || '').toLowerCase().includes(q)
          || String(f.title_zh || '').toLowerCase().includes(q)
        );
      });

      projectSidebarList.textContent = '';
      projectPapersList.textContent = '';
      renderProjectRootsBar();

      if (!filteredProjects.length) {
        const emptyP = document.createElement('div');
        emptyP.className = 'zh-empty';
        emptyP.textContent = projectPickerState.loading ? '正在扫描项目目录…' : '未匹配到项目（可添加扫描根目录或在下方手动指定路径）';
        projectSidebarList.appendChild(emptyP);
        if (manualPathDetails && !allProjects.length && !projectPickerState.loading) {
          manualPathDetails.open = true;
        }
        return;
      }

      let selected = filteredProjects.find(p => p.id === projectPickerState.selectedProjectId)
        || filteredProjects.find(p => p.is_current_workspace && (p.paper_count || 0) > 0)
        || filteredProjects.find(p => p.is_active && (p.paper_count || 0) > 0)
        || filteredProjects.find(p => (p.paper_count || 0) > 0)
        || filteredProjects[0];
      projectPickerState.selectedProjectId = selected ? selected.id : '';

      filteredProjects.forEach(p => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'proj-item-btn' + (selected && p.id === selected.id ? ' active' : '');
        btn.title = p.root;
        const nm = document.createElement('span');
        nm.className = 'proj-item-name';
        const prefix = p.is_current_workspace ? '📍 ' : (p.is_active ? '● ' : '📁 ');
        nm.textContent = prefix + p.name;
        const cnt = document.createElement('span');
        cnt.className = 'proj-item-cnt';
        cnt.textContent = String(p.paper_count || 0);
        btn.appendChild(nm);
        btn.appendChild(cnt);
        btn.addEventListener('click', () => {
          projectPickerState.selectedProjectId = p.id;
          renderProjectPickerLists();
        });
        projectSidebarList.appendChild(btn);
      });

      if (!selected) return;
      const papers = (selected.papers || []).filter(f => {
        if (!q || String(selected.name || '').toLowerCase().includes(q)) return true;
        return String(f.file || '').toLowerCase().includes(q)
          || String(f.rel_path || '').toLowerCase().includes(q)
          || String(f.title_zh || '').toLowerCase().includes(q);
      });
      if (!papers.length) {
        const emptyF = document.createElement('div');
        emptyF.className = 'zh-empty';
        emptyF.textContent = '该项目下暂未发现编译好的论文 PDF（可勾选「显示全部 PDF」或先编译 .tex）';
        projectPapersList.appendChild(emptyF);
        return;
      }

      papers.forEach(f => {
        const card = document.createElement('button');
        card.type = 'button';
        card.className = 'proj-paper-card' + (f.is_active ? ' is-active' : '');
        const top = document.createElement('div');
        top.className = 'proj-paper-top';
        const fn = document.createElement('span');
        fn.className = 'proj-paper-file';
        fn.textContent = f.file || f.pdf_path;
        top.appendChild(fn);

        if (f.is_active) {
          const t = document.createElement('span');
          t.className = 'proj-tag active';
          t.textContent = '正在阅读';
          top.appendChild(t);
        } else if (f.is_last) {
          const t = document.createElement('span');
          t.className = 'proj-tag last';
          t.textContent = '上次阅读';
          top.appendChild(t);
        }
        if (f.is_primary) {
          const t = document.createElement('span');
          t.className = 'proj-tag primary';
          t.textContent = '主稿';
          top.appendChild(t);
        }
        if (f.has_tex) {
          const t = document.createElement('span');
          t.className = 'proj-tag';
          t.textContent = '.tex';
          top.appendChild(t);
        }
        if (f.has_zh) {
          const t = document.createElement('span');
          t.className = 'proj-tag';
          t.textContent = '中文对照';
          top.appendChild(t);
        }
        card.appendChild(top);

        if (f.title_zh) {
          const tz = document.createElement('div');
          tz.className = 'proj-paper-title';
          tz.textContent = f.title_zh;
          card.appendChild(tz);
        }
        const rel = document.createElement('div');
        rel.className = 'proj-paper-rel';
        rel.textContent = `${f.rel_path || f.file}${f.mtime_str ? ' · ' + f.mtime_str : ''}`;
        card.appendChild(rel);

        card.addEventListener('click', () => {
          if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
            if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
              leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true });
            } else {
              if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
              if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
              if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
            }
          }
          projectPickerState.activeProjectName = selected.name;
          projectPickerState.activeProjectRoot = selected.root;
          updateProjectSwitchBtnLabel();
          selectPaperViaMcp({
            pdf_path: f.pdf_path,
            paper_dir: f.paper_dir || undefined,
            zh_path: f.zh_path || undefined,
            workspace_uris: projectPickerState.workspaceUris.length ? projectPickerState.workspaceUris : undefined,
          });
        });
        projectPapersList.appendChild(card);
      });
    }

    async function loadProjectCatalog({ addRoot = '', removeRoot = '', silent = false } = {}) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return null;
      projectPickerState.loading = true;
      if (!silent) renderProjectPickerLists();
      try {
        const inRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
        const res = await MCP_BRIDGE.callTool(
          'app_list_projects',
          {
            workspace_uris: projectPickerState.workspaceUris.length ? projectPickerState.workspaceUris : undefined,
            add_root: addRoot || undefined,
            remove_root: removeRoot || undefined,
            include_all_pdfs: Boolean(projectPickerState.includeAllPdfs),
            current_pdf: inRemote ? undefined : (currentPdfPath || undefined),
          },
          9,
        );
        if (res && res.ok) {
          projectPickerState.catalog = res;
          const stillRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
          if (res.active_project_name && !stillRemote) {
            projectPickerState.activeProjectName = res.active_project_name;
            projectPickerState.activeProjectRoot = res.active_project_root || '';
            updateProjectSwitchBtnLabel();
          }
        }
        return res;
      } catch (e) {
        if (!silent) showToast('扫描项目目录失败: ' + (e?.message || e));
        return null;
      } finally {
        projectPickerState.loading = false;
        if (!silent) renderProjectPickerLists();
      }
    }

    let wsSwitchSeq = 0;

    async function handleWorkspaceUrisChanged(uris, isInitial = false) {
      const clean = Array.isArray(uris) ? uris.filter(u => typeof u === 'string' && u.trim()) : [];
      const prevWsKey = normalizeCollabWsKey(projectPickerState.workspaceUris);
      projectPickerState.workspaceUris = clean;
      if (!clean.length || !IS_MCP_APP || !MCP_BRIDGE) return;
      const wsKey = clean.join('|');
      const nextCollabWsKey = normalizeCollabWsKey(clean);
      const seq = ++wsSwitchSeq;

      const inRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
      if (inRemote) {
        const joinedKey = normalizeCollabWsKey(collabState.joinedWsKey || prevWsKey || 'default');
        const isDifferentWs = Boolean(
          nextCollabWsKey !== 'default'
          && nextCollabWsKey !== joinedKey
          && (joinedKey !== 'default' || !isInitial)
        );
        if (!isDifferentWs) {
          if ((!collabState.joinedWsKey || collabState.joinedWsKey === 'default') && nextCollabWsKey !== 'default') {
            collabState.joinedWsKey = nextCollabWsKey;
          }
          return;
        }
        if (!projectPickerState.autoSwitchByWorkspace) return;
        if (hasPendingPaperEdits()) {
          showToast('当前协同源码有未保存修改，请先保存或断开协同再切换工作区');
          return;
        }
        if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
          leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true, oldWsKey: joinedKey });
        }
        const catalog = await loadProjectCatalog({ silent: true });
        if (seq !== wsSwitchSeq) return;
        if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) return;
        const wsProj = catalog && catalog.ok
          ? (catalog.projects || []).find(p => p.is_current_workspace)
          : null;
        const rec = catalog && catalog.ok ? catalog.recommended_paper : null;
        if (wsProj) {
          projectPickerState.activeProjectName = wsProj.name || '';
          projectPickerState.activeProjectRoot = wsProj.root || '';
          updateProjectSwitchBtnLabel();
        }
        if (rec && rec.pdf_path) {
          projectPickerState.lastAutoSwitchedWsKey = wsKey;
          await selectPaperViaMcp({
            pdf_path: rec.pdf_path,
            paper_dir: rec.paper_dir || undefined,
            zh_path: rec.zh_path || undefined,
            workspace_uris: clean,
          });
          if (seq !== wsSwitchSeq) return;
          showToast(`📁 已切换工作区至「${wsProj ? wsProj.name : '新项目'}」，已退出原协同房间并加载 ${rec.file}`);
        } else {
          // Clear #viewerInner (NEVER #viewer, which owns #diffPdfBanner and #viewerInner!)
          if (typeof viewerInner !== 'undefined' && viewerInner) viewerInner.textContent = '';
          if (typeof zhList !== 'undefined' && zhList) zhList.textContent = '';
          if (typeof fileSelect !== 'undefined' && fileSelect) fileSelect.textContent = '';
          if (typeof pageCountEl !== 'undefined' && pageCountEl) pageCountEl.textContent = '0';
          if (typeof pageInput !== 'undefined' && pageInput) { pageInput.value = '1'; pageInput.max = 1; }
          if (typeof texTextarea !== 'undefined' && texTextarea) texTextarea.value = '';
          if (typeof guidePdfInput !== 'undefined' && guidePdfInput) guidePdfInput.value = '';
          if (typeof guideZhInput !== 'undefined' && guideZhInput) guideZhInput.value = '';
          projectPickerState.lastAutoSwitchedWsKey = wsKey;
          const projLabel = wsProj && wsProj.name ? `「${wsProj.name}」` : '新工作区';
          showEmptyGuide(`已切换至${projLabel}并退出原协同房间；该目录暂未发现已编译 PDF，请在下方选择论文或编译后刷新。`);
          showToast(`📁 已切换工作区至${projLabel}，已退出原协同房间`);
        }
        return;
      }

      const catalog = await loadProjectCatalog({ silent: true });
      if (seq !== wsSwitchSeq) return;
      if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) return;
      if (!catalog || !catalog.ok) return;
      const wsProj = (catalog.projects || []).find(p => p.is_current_workspace);
      const rec = catalog.recommended_paper;
      if (!projectPickerState.autoSwitchByWorkspace) return;
      const pickerOpen = Boolean(emptyGuide && emptyGuide.classList.contains('open'));
      if (pickerOpen && currentMeta) return;
      if (hasPendingPaperEdits()) return;
      if (!rec || !rec.pdf_path) {
        if (pickerOpen && !currentMeta) {
          projectPickerState.lastAutoSwitchedWsKey = wsKey;
          if (wsProj) {
            projectPickerState.activeProjectName = wsProj.name || '';
            projectPickerState.activeProjectRoot = wsProj.root || '';
            updateProjectSwitchBtnLabel();
          }
          if (typeof renderProjectPickerLists === 'function') renderProjectPickerLists();
        }
        return;
      }
      if (wsProj && wsProj.is_active) {
        projectPickerState.lastAutoSwitchedWsKey = wsKey;
        return;
      }
      if (isInitial && projectPickerState.lastAutoSwitchedWsKey === wsKey) return;
      if (currentPdfPath && currentPdfPath.toLowerCase() === String(rec.pdf_path).toLowerCase()) {
        projectPickerState.lastAutoSwitchedWsKey = wsKey;
        return;
      }
      if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) return;
      projectPickerState.lastAutoSwitchedWsKey = wsKey;
      await selectPaperViaMcp({
        pdf_path: rec.pdf_path,
        paper_dir: rec.paper_dir || undefined,
        zh_path: rec.zh_path || undefined,
        workspace_uris: clean,
      });
      if (seq !== wsSwitchSeq) return;
      if (wsProj) {
        showToast(`📁 已随工作区自动切换至「${wsProj.name}」的 ${rec.file}`);
      }
    }

    function renderRecentPapers() {
      if (!recentSection || !recentList) return;
      recentList.textContent = '';
      if (!Array.isArray(recentPapers) || recentPapers.length === 0) {
        recentSection.style.display = 'none';
        return;
      }
      recentSection.style.display = 'block';
      recentPapers.forEach(rp => {
        const btn = document.createElement('button');
        btn.className = 'recent-item';
        const nm = document.createElement('div');
        nm.className = 'recent-item-name';
        nm.textContent = rp.title_zh ? `${rp.file || rp.pdf_path} — ${rp.title_zh}` : (rp.file || rp.pdf_path || '未命名 PDF');
        const pth = document.createElement('div');
        pth.className = 'recent-item-path';
        pth.textContent = rp.pdf_path || rp.paper_dir || '';
        btn.appendChild(nm);
        btn.appendChild(pth);
        btn.onclick = () => {
          if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
            if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
              leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true });
            } else {
              if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
              if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
              if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
            }
          }
          selectPaperViaMcp({
            pdf_path: rp.pdf_path || undefined,
            paper_dir: rp.paper_dir || undefined,
            zh_path: rp.zh_path || undefined,
          });
        };
        recentList.appendChild(btn);
      });
    }

    function showEmptyGuide(note = '') {
      if (!emptyGuide) return;
      if (emptyGuideSub) {
        emptyGuideSub.textContent = note || '按项目自动发现主稿 PDF，切换 Antigravity 项目窗口时自动记住各自上次阅读的论文。';
      }
      if (guidePdfInput && !guidePdfInput.value && (currentPdfPath || currentPaperDir)) {
        guidePdfInput.value = currentPdfPath || currentPaperDir;
      }
      if (guideZhInput && !guideZhInput.value && currentZhPath) {
        guideZhInput.value = currentZhPath;
      }
      if (guideCloseBtn) {
        guideCloseBtn.style.display = currentMeta ? 'inline-flex' : 'none';
      }
      if (autoSwitchWorkspaceChk) {
        autoSwitchWorkspaceChk.checked = Boolean(projectPickerState.autoSwitchByWorkspace);
      }
      if (projectShowAllPdfsChk) {
        projectShowAllPdfsChk.checked = Boolean(projectPickerState.includeAllPdfs);
      }
      renderRecentPapers();
      emptyGuide.classList.add('open');
      loadProjectCatalog({ silent: false });
    }

    function hideEmptyGuide() {
      if (emptyGuide) emptyGuide.classList.remove('open');
    }

    let paperRequestSeq = 0;
    async function selectPaperViaMcp(args) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return;
      try {
        if (hasPendingPaperEdits()) {
          showToast('请先保存或取消编辑，等待编译结束后再切换论文');
          return;
        }
        const request = ++paperRequestSeq;
        liveDot.classList.add('updating');
        const payload = await MCP_BRIDGE.callTool('app_select_paper', args || {}, 10);
        if (request !== paperRequestSeq) return;
        await applyOpenPaperPayload(payload);
      } catch (e) {
        console.error(e);
        showToast('打开论文失败: ' + (e?.message || e));
      } finally {
        setTimeout(() => liveDot.classList.remove('updating'), 300);
      }
    }

    async function applyOpenPaperPayload(sc) {
      if (!sc || typeof sc !== 'object') return;
      const incomingPdfPath = sc.pdf_path || sc.meta?.pdf_path || '';
      const incomingFile = sc.file || sc.meta?.file || '';
      const switching = (incomingPdfPath && incomingPdfPath !== currentPdfPath)
        || (incomingFile && incomingFile !== currentFile)
        || (sc._explicitLocalOpen && collabState?.remoteRpcUrl);
      if (switching && hasPendingPaperEdits()) {
        if (fileSelect) fileSelect.value = currentFile;
        showToast('已保留当前论文，请保存或取消编辑，等待编译结束后再切换');
        return;
      }
      const payloadSeq = ++openPayloadSeq;
      let exitedRemoteCollab = false;
      if (sc._explicitLocalOpen && typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
        if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
          exitedRemoteCollab = leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: false });
        } else {
          if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
          if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
          if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
          exitedRemoteCollab = true;
        }
        if (exitedRemoteCollab) {
          showToast('📄 已切换至本地论文，已退出原协同房间');
        }
      }
      if (Array.isArray(sc.recent_papers)) {
        recentPapers = sc.recent_papers;
      }
      if (typeof sc.active_project_name === 'string' && sc.active_project_name) {
        projectPickerState.activeProjectName = sc.active_project_name;
        projectPickerState.activeProjectRoot = sc.active_project_root || '';
        updateProjectSwitchBtnLabel();
      }
      const switchedPdf = exitedRemoteCollab
        || !currentMeta
        || (Boolean(incomingPdfPath) && incomingPdfPath !== currentPdfPath)
        || (Boolean(incomingFile) && incomingFile !== currentFile);
      if (sc.ui_state && !hasHydratedUiState) {
        hydrateUiState(sc.ui_state);
      }
      if (sc.has_paper === false) {
        showEmptyGuide(sc.note || '');
        return;
      }
      // Never slam the project picker closed on a background poll while browsing with an active paper!
      const pickerOpen = Boolean(emptyGuide && emptyGuide.classList.contains('open'));
      if (!(sc._fromBackgroundSync && pickerOpen && currentMeta && !sc._explicitLocalOpen) && !(pickerOpen && !switchedPdf && currentMeta)) {
        hideEmptyGuide();
      }
      const nextZhPath = typeof sc.zh_path === 'string'
        ? sc.zh_path
        : (switchedPdf ? '' : currentZhPath);
      const zhPathChanged = nextZhPath !== currentZhPath;

      if (switchedPdf) {
        fileSwitchEpoch += 1;
        if (metaAbortCtrl) metaAbortCtrl.abort();
        if (zhAbortCtrl) zhAbortCtrl.abort();
        if (textAbortCtrl) textAbortCtrl.abort();
      } else if (zhPathChanged) {
        if (zhAbortCtrl) zhAbortCtrl.abort();
        currentZh = null;
      }
      const epoch = fileSwitchEpoch;

      currentPdfPath = incomingPdfPath || currentPdfPath;
      currentPaperDir = sc.paper_dir || sc.meta?.paper_dir || currentPaperDir;
      currentZhPath = nextZhPath;
      currentFile = incomingFile || currentFile;
      if (switchedPdf) {
        currentMeta = null;
        currentZh = null;
        currentTex = null;
        projectFilesData = null;
        projectSymbols = { citations: [], labels: [], macros: [], figures: [] };
        currentTexErrorLines = new Set();
        lastCompileDiag = { diagnostics: [], logTail: '', tab: 'all', open: false };
        closeAssetPreview();
        closeTexAutocomplete();
        inlineCardEdit = null;
        commentsData = null;
        historyData = null;
        venueRefsData = null;
        vrSearchResults = [];
        vrSearchSelectedIds.clear();
        closeVenueRefsModal();
        if (diffPdfState && diffPdfState.active) {
          diffPdfState = null;
          if (diffPdfBanner) diffPdfBanner.classList.remove('open');
          if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
          if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
          if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
        }
        if (typeof resetAuthorEditsForPaperSwitch === 'function') resetAuthorEditsForPaperSwitch();
        texDirty = false;
        texConflictPending = false;
        activeTexItemId = null;
        activeTexRange = null;
        currentPage = 1;
        lastKnownViewportAnchor = null;
        pendingViewportRestore = null;
        selectedZhId = null;
        clearPickedItems(true);
        closeReviewComposer();
        activeSent = null;
        hoverSent = null;
        hoveredPdfLink = null;
        hoveredItemId = null;
        hoveredPage = null;
        jumpHistory = [];
        updateBackJumpBtn();
        hoverPill.style.display = 'none';
        hideSelectionActionBar();
      }

      if (sc.meta && !sc.meta_deferred) {
        applyLoadedMeta(sc.meta, !switchedPdf, false, epoch);
      } else {
        await loadMeta(!switchedPdf, false);
      }
      if (epoch !== fileSwitchEpoch || payloadSeq !== openPayloadSeq) return;
      if (switchedPdf) {
        // Defer via macrotask so synchronous onToolResult replay during Sidecar boot
        // waits until Phase 3 collabState / lanRoomState initialization completes.
        setTimeout(() => {
          if (epoch !== fileSwitchEpoch) return;
          if (typeof _collabAutoRestoreDone !== 'undefined' && !_collabAutoRestoreDone && typeof autoRestoreCollabSession === 'function') {
            autoRestoreCollabSession();
          } else if (typeof syncCollabForCurrentPaper === 'function') {
            syncCollabForCurrentPaper();
          }
        }, 0);
      }

      if (sc.zh && !sc.zh_deferred) {
        applyLoadedZh(sc.zh, false);
      } else {
        await loadZh(false);
      }
      if (epoch !== fileSwitchEpoch || payloadSeq !== openPayloadSeq) return;

      if (isTexPaneVisible()) {
        await loadTex(false, false);
      }

      if (epoch !== fileSwitchEpoch || payloadSeq !== openPayloadSeq) return;
      if (sc.jump_id && itemById[sc.jump_id]) {
        jumpToZhItem(sc.jump_id, true);
        if (isTexPaneVisible()) {
          jumpToTexItem(sc.jump_id, false);
        }
        jumpToPdfItem(sc.jump_id, sc.page || itemById[sc.jump_id].page || 1);
        flashPdfBlock(sc.jump_id);
      } else if (sc.page && Number(sc.page) >= 1) {
        jumpToPage(Number(sc.page));
      }
    }


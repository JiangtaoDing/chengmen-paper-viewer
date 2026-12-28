    function applyLoadedMeta(meta, preserveScroll = false, isAuto = false, epoch = fileSwitchEpoch, forceRebuild = false) {
      if (!meta || epoch !== fileSwitchEpoch) return;
      const prevTexMtime = currentMeta ? currentMeta.tex_mtime : 0;
      if (meta.pdf_path) currentPdfPath = meta.pdf_path;
      if (meta.paper_dir) currentPaperDir = meta.paper_dir;
      if (meta.tex_path) currentTexPath = meta.tex_path;
      if (meta.tex_uri) {
        currentTexUri = meta.tex_uri;
      } else if (!currentZh?.tex_uri) {
        currentTexUri = '';
      }
      updateOpenTexButton();
      const filesChanged = !currentMeta || JSON.stringify(currentMeta.files || []) !== JSON.stringify(meta.files || []);
      const changed = forceRebuild || !currentMeta || currentMeta.file !== meta.file || currentMeta.mtime !== meta.mtime;
      if (changed) {
        liveDot.classList.add('updating');
        currentMeta = meta;
        indexMetaLinks(meta);
        syncFileDropdown(meta);
        if (!(diffPdfState && diffPdfState.active && isAuto)) {
          const preAnchor = preserveScroll ? captureViewerScrollAnchor() : null;
          if (diffPdfState && diffPdfState.active) {
            diffPdfState = null;
            if (diffPdfBanner) diffPdfBanner.classList.remove('open');
            if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
            if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
            if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
          }
          pageCountEl.textContent = meta.page_count;
          pageInput.max = meta.page_count;
          updatedAt.textContent = meta.mtime_str;
          buildPages(meta, preserveScroll, epoch, preAnchor);
        }
        if (isAuto) showToast(`已自动刷新 ${meta.file} (${meta.mtime_str})`);
        if (!isAuto) {
          loadGitStatus(true);
          loadComments(true);
          loadVenueRefs(true);
          if (isTexPaneVisible()) loadProjectFiles(false);
        }
        setTimeout(() => liveDot.classList.remove('updating'), 400);
      } else {
        if (currentMeta && meta.tex_mtime) currentMeta.tex_mtime = meta.tex_mtime;
        if (filesChanged && currentMeta) {
          currentMeta.files = meta.files;
          syncFileDropdown(meta);
        }
      }
      if (
        isAuto
        && meta.tex_mtime
        && prevTexMtime
        && meta.tex_mtime !== prevTexMtime
        && currentTex
        && !texDirty
        && !texSaving
        && !texCompiling
        && !(typeof collabState !== 'undefined' && collabState.connected)
      ) {
        loadTex(false, true);
      }
    }

    function applyLoadedZh(zh, isAuto = false) {
      if (!zh) return;
      if (zh.tex_path) currentTexPath = zh.tex_path;
      if (zh.tex_uri) {
        currentTexUri = zh.tex_uri;
      }
      updateOpenTexButton();
      const changed = !currentZh
        || currentZh.zh_path !== zh.zh_path
        || currentZh.mtime !== zh.mtime
        || currentZh.pdf_mtime !== zh.pdf_mtime
        || currentZh.locks_mtime !== zh.locks_mtime
        || currentZh.available !== zh.available
        || currentZh.file !== zh.file
        || currentZh.error !== zh.error
        || currentZh.note !== zh.note;
      if (changed) {
        const textUpdated = currentZh && currentZh.mtime !== zh.mtime;
        if (textUpdated || currentZh?.pdf_mtime !== zh.pdf_mtime || currentZh?.zh_path !== zh.zh_path) {
          activeSent = null;
          hoverSent = null;
        }
        currentZh = zh;
        indexZhData(zh);
        const typingInCard = Boolean(
          inlineCardEdit
          && document.activeElement
          && document.activeElement.closest
          && document.activeElement.closest('.inline-tex-editor')
        );
        if (!(isAuto && typingInCard)) {
          renderZhPane(true);
        }
        rebuildTexJumpDropdown();
        scheduleRenderTexGutter(60);
        renderPdfOverlays();
        if (!isAuto) loadAuthorEdits('get', true);
        if (isAuto && textUpdated && zh.available) showToast(`已同步更新中文对照 (${zh.mtime_str})`);
      }
    }

    async function loadMeta(preserveScroll = false, isAuto = false, forceRebuild = false) {
      if (isAuto && (metaInFlight || document.hidden)) return;
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      const epoch = fileSwitchEpoch;
      const reqFile = currentFile;
      if (!isAuto && metaAbortCtrl) metaAbortCtrl.abort();
      const ctrl = new AbortController();
      metaAbortCtrl = ctrl;
      metaInFlight = true;
      try {
        let meta;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          meta = await MCP_BRIDGE.callTool(
            'app_get_meta',
            {
              pdf_path: currentPdfPath || undefined,
              paper_dir: currentPaperDir || undefined,
              file: reqFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            { priority: isAuto ? 1 : 9, signal: ctrl.signal },
          );
        } else {
          const url = `/api/meta${reqFile ? '?file=' + encodeURIComponent(reqFile) : ''}`;
          const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) return;
          meta = await res.json();
        }
        if (epoch !== fileSwitchEpoch || ctrl !== metaAbortCtrl || ctrl.signal.aborted || !meta) return;
        if (reqFile && meta.file !== reqFile && currentFile === reqFile) {
          currentFile = meta.file;
        }
        applyLoadedMeta(meta, preserveScroll, isAuto, epoch, forceRebuild);
        return true;
      } catch (e) {
        if (e?.name !== 'AbortError') console.error(e);
      } finally {
        if (metaAbortCtrl === ctrl) metaInFlight = false;
      }
    }

    async function loadZh(isAuto = false) {
      if (isAuto && (zhInFlight || document.hidden)) return;
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      const epoch = fileSwitchEpoch;
      const reqFile = currentFile;
      if (!isAuto && zhAbortCtrl) zhAbortCtrl.abort();
      const ctrl = new AbortController();
      zhAbortCtrl = ctrl;
      zhInFlight = true;
      try {
        let zh;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          zh = await MCP_BRIDGE.callTool(
            'app_get_zh',
            {
              pdf_path: currentPdfPath || undefined,
              file: reqFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            { priority: isAuto ? 1 : 9, signal: ctrl.signal },
          );
          if (zh && zh.encoding === 'json+gzip' && typeof zh.zh_gz_b64 === 'string' && zh.zh_gz_b64) {
            zh = JSON.parse(await decodeGzipBase64ToText(zh.zh_gz_b64));
          }
        } else {
          const url = `/api/zh${reqFile ? '?file=' + encodeURIComponent(reqFile) : ''}`;
          const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) return;
          zh = await res.json();
        }
        if (epoch !== fileSwitchEpoch || ctrl !== zhAbortCtrl || ctrl.signal.aborted || !zh) return;
        applyLoadedZh(zh, isAuto);
        return true;
      } catch (e) {
        if (e?.name !== 'AbortError') console.error(e);
      } finally {
        if (zhAbortCtrl === ctrl) zhInFlight = false;
      }
    }

    function jumpToPage(n) {
      const maxPages = (diffPdfState && diffPdfState.active && Array.isArray(diffPdfState.pages) && diffPdfState.pages.length)
        ? diffPdfState.pages.length
        : (currentMeta ? currentMeta.page_count : 0);
      if (!maxPages) return;
      const target = Math.max(1, Math.min(maxPages, Number(n) || 1));
      suppressAutoFollowBriefly(750);
      cancelPendingViewportRestore();
      currentPage = target;
      ensureMcpPageLoaded(target, 8);
      if (!isViewerLayoutVisible()) {
        if (pageInput) pageInput.value = target;
        const targetAnchor = {
          page: target,
          relY: 0,
          relX: 0,
          scrollTop: 0,
          scrollLeft: 0,
          zoomMode,
          zoomScale,
          pageWidth: lastAppliedPageWidth || 0,
          viewerWidth: lastValidViewerWidth || 0,
        };
        lastKnownViewportAnchor = targetAnchor;
        pendingViewportRestore = {
          anchor: targetAnchor,
          epoch: fileSwitchEpoch,
          lockSeq: viewerScrollLockSeq,
          preserveScroll: true,
        };
      } else {
        const el = viewer.querySelector(`.page-card[data-page="${target}"]`);
        if (el) {
          scrollChildIntoContainer(viewer, el, 'start', 'smooth');
          if (pageInput) pageInput.value = target;
        }
      }
      highlightZhCards(true, true);
    }

    function updateCurrentPageOnScroll() {
      const cards = viewer.querySelectorAll('.page-card');
      if (!cards.length) return;
      if (!isViewerLayoutVisible()) return;
      if (pendingViewportRestore && (pendingViewportRestore.epoch !== fileSwitchEpoch || pendingViewportRestore.lockSeq !== viewerScrollLockSeq)) {
        pendingViewportRestore = null;
      }
      const vRect = viewer.getBoundingClientRect();
      const vTop = vRect.top;
      const vBot = vRect.bottom;
      const prevTop = viewer.scrollTop || 0;
      const prevLeft = viewer.scrollLeft || 0;
      const vw = viewer.clientWidth || Math.round(vRect.width || 0);
      if (vw >= 120) lastValidViewerWidth = vw;
      const probeY = vTop + Math.min(80, vRect.height * 0.15);
      let anchorCard = null;
      let anchorRect = null;
      let best = Number(cards[0].dataset.page) || 1;
      const atBottom = viewer.scrollHeight > viewer.clientHeight + 8 && prevTop + viewer.clientHeight >= viewer.scrollHeight - 4;
      let bestVisible = -1;
      for (const c of cards) {
        const cr = c.getBoundingClientRect();
        if (!anchorCard && cr.bottom >= probeY) {
          anchorCard = c;
          anchorRect = cr;
        }
        if (!atBottom) {
          const vis = Math.max(0, Math.min(vBot, cr.bottom) - Math.max(vTop, cr.top));
          if (vis > bestVisible) {
            bestVisible = vis;
            best = Number(c.dataset.page) || best;
          }
        }
      }
      if (atBottom) {
        best = Number(cards[cards.length - 1].dataset.page) || best;
      }
      if (!anchorCard) {
        anchorCard = cards[cards.length - 1];
        anchorRect = anchorCard.getBoundingClientRect();
      }
      if (!pendingViewportRestore && anchorCard && anchorRect) {
        const cardH = anchorRect.height || anchorCard.offsetHeight || 0;
        if (cardH > 0) {
          const pg = Number(anchorCard.dataset.page) || best || 1;
          const cardTopInViewer = (anchorRect.top - vTop) + prevTop;
          const rawRel = (prevTop - cardTopInViewer) / cardH;
          const relY = Number.isFinite(rawRel) ? Math.max(-0.25, Math.min(1.05, rawRel)) : 0;
          const maxScrollX = Math.max(0, (viewer.scrollWidth || 0) - (viewer.clientWidth || 0));
          const relX = maxScrollX > 0 ? Math.max(0, Math.min(1, prevLeft / maxScrollX)) : 0;
          const firstCardW = parseFloat(cards[0].style.width) || cards[0].offsetWidth || 0;
          const fallbackPageW = firstCardW >= 240 ? firstCardW : (lastAppliedPageWidth || 0);
          lastKnownViewportAnchor = {
            page: pg,
            relY,
            relX,
            scrollTop: prevTop,
            scrollLeft: prevLeft,
            zoomMode,
            zoomScale,
            pageWidth: parseFloat(anchorCard.style.width) || anchorRect.width || fallbackPageW,
            viewerWidth: vw,
          };
        }
      }
      if (document.activeElement !== pageInput) {
        pageInput.value = best;
      }
      if (best !== currentPage) {
        currentPage = best;
        ensureMcpPageLoaded(best, 5);
        if (!suppressNextAutoFollow) {
          highlightZhCards(true);
        }
      }
    }

    async function runSearch() {
      const q = searchInput.value.trim();
      if (!q) {
        searchDrawer.classList.remove('open');
        searchDrawer.textContent = '';
        return;
      }
      let data = { matches: [] };
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) return;
        const qLow = q.toLowerCase();
        try {
          if (currentMeta && mcpLoadedTextPages.size < currentMeta.page_count) {
            const fullTl = await MCP_BRIDGE.callTool(
              'app_get_text_layer',
              { pdf_path: currentPdfPath || undefined, file: currentFile || undefined },
              8,
            );
            if (fullTl && Array.isArray(fullTl.pages)) {
              fullTl.pages.forEach((pg, idx) => mcpLoadedTextPages.set(idx, pg));
            }
          }
        } catch (_) {}
        const matches = [];
        const totalPages = currentMeta ? currentMeta.page_count : mcpLoadedTextPages.size;
        for (let idx = 0; idx < totalPages; idx++) {
          const pg = mcpLoadedTextPages.get(idx);
          if (!pg || !Array.isArray(pg.runs)) continue;
          const fullTxt = pg.runs.map(r => r[4] || '').join(' ');
          const low = fullTxt.toLowerCase();
          const pos = low.indexOf(qLow);
          if (pos !== -1) {
            let count = 0;
            let curPos = pos;
            while (curPos !== -1) {
              count += 1;
              curPos = low.indexOf(qLow, curPos + qLow.length);
            }
            const start = Math.max(0, pos - 40);
            const end = Math.min(fullTxt.length, pos + q.length + 60);
            matches.push({ page: idx + 1, count, snippet: fullTxt.slice(start, end).replace(/\s+/g, ' ').trim() });
          }
        }
        data = { matches };
      } else {
        const res = await fetch(`/api/search?file=${encodeURIComponent(currentFile)}&q=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        data = await res.json();
      }
      searchDrawer.classList.add('open');
      searchDrawer.textContent = '';
      if (!data.matches || !data.matches.length) {
        const empty = document.createElement('div');
        empty.className = 'muted';
        empty.style.padding = '8px';
        empty.textContent = `未找到 "${q}"`;
        searchDrawer.appendChild(empty);
        return;
      }
      const hdr = document.createElement('div');
      hdr.className = 'muted';
      hdr.style.marginBottom = '6px';
      hdr.textContent = `共 ${data.matches.length} 页匹配`;
      searchDrawer.appendChild(hdr);
      data.matches.forEach(m => {
        const div = document.createElement('div');
        div.className = 'search-item';
        const pgEl = document.createElement('div');
        pgEl.className = 'pg';
        pgEl.textContent = `第 ${m.page} 页 (${m.count} 处)`;
        const snipEl = document.createElement('div');
        snipEl.className = 'snip';
        snipEl.textContent = m.snippet;
        div.appendChild(pgEl);
        div.appendChild(snipEl);
        div.onclick = () => jumpToPage(m.page);
        searchDrawer.appendChild(div);
      });
      jumpToPage(data.matches[0].page);
    }

    let isDragging = false;
    let dragSplitterKind = null;
    splitter.addEventListener('mousedown', (e) => {
      e.preventDefault();
      isDragging = true;
      dragSplitterKind = 'main';
      splitter.classList.add('dragging');
      document.body.style.userSelect = 'none';
    });
    if (splitterTex) {
      splitterTex.addEventListener('mousedown', (e) => {
        e.preventDefault();
        isDragging = true;
        dragSplitterKind = 'tex';
        splitterTex.classList.add('dragging');
        document.body.style.userSelect = 'none';
      });
    }
    function computeTriColWidths(kind, clientX, rectLeft, rectRight, containerWidth, currentWidths) {
      const w = Math.max(1, containerWidth - 10); // subtract 2 x 5px splitters
      const minPct = Math.min(28, Math.max(18, (160 / w) * 100));
      const curTex = Number(currentWidths && currentWidths[0]) || 34;
      const curPdf = Number(currentWidths && currentWidths[2]) || 38;
      if (kind === 'tex') {
        // Visual order: #viewer (PDF) | #splitter (main) | #zhPane (中文对照) | #splitterTex (tex) | #texPaneHost (LaTeX 源码)
        const fixedPdf = Math.max(minPct, Math.min(curPdf, 100 - 2 * minPct));
        const maxTex = Math.max(minPct, 100 - fixedPdf - minPct);
        const texPct = Math.max(minPct, Math.min(maxTex, ((rectRight - clientX) / w) * 100));
        const zhPct = Math.max(minPct, 100 - fixedPdf - texPct);
        return [texPct, zhPct, fixedPdf];
      }
      // kind === 'main': dragging #splitter between left #viewer (PDF) and middle #zhPane
      const fixedTex = Math.max(minPct, Math.min(curTex, 100 - 2 * minPct));
      const maxPdf = Math.max(minPct, 100 - fixedTex - minPct);
      const pdfPct = Math.max(minPct, Math.min(maxPdf, ((clientX - rectLeft) / w) * 100));
      const zhPct = Math.max(minPct, 100 - fixedTex - pdfPct);
      return [fixedTex, zhPct, pdfPct];
    }
    window.addEventListener('mousemove', (e) => {
      if (!isDragging) return;
      const rect = splitContainer.getBoundingClientRect();
      if (rightPaneMode === 'both' && zhVisible) {
        triWidths = computeTriColWidths(dragSplitterKind, e.clientX, rect.left, rect.right, rect.width, triWidths);
        if (texPaneHost) texPaneHost.style.flex = `0 0 ${triWidths[0].toFixed(1)}%`;
        zhPane.style.flex = `0 0 ${triWidths[1].toFixed(1)}%`;
        viewer.style.flex = `1 1 ${triWidths[2].toFixed(1)}%`;
        if (texPaneHost && texTreeVisible && texPaneHost.clientWidth > 0 && texPaneHost.clientWidth < 340) {
          texTreeVisible = false;
          if (texFileTree) texFileTree.classList.add('collapsed');
          if (texTreeToggleBtn) texTreeToggleBtn.classList.remove('active');
        }
      } else if (splitDir === 'row') {
        const rightPx = Math.max(250, Math.min(rect.width - 260, rect.right - e.clientX));
        const pct = (rightPx / rect.width) * 100;
        zhPane.style.flex = `0 0 ${pct.toFixed(1)}%`;
        viewer.style.flex = `1 1 ${(100 - pct).toFixed(1)}%`;
      } else {
        const bottomPx = Math.max(170, Math.min(rect.height - 200, rect.bottom - e.clientY));
        const pct = (bottomPx / rect.height) * 100;
        zhPane.style.flex = `0 0 ${pct.toFixed(1)}%`;
        viewer.style.flex = `1 1 ${(100 - pct).toFixed(1)}%`;
      }
      if (zoomMode === 'fit') applyZoom({ preserveScroll: true, skipIfHidden: true });
      if (isTexPaneVisible()) {
        if (texWrap) scheduleRenderTexGutter(80);
        scheduleRenderTexHighlight(60);
      }
    });
    window.addEventListener('mouseup', () => {
      if (!isDragging) return;
      isDragging = false;
      dragSplitterKind = null;
      splitter.classList.remove('dragging');
      if (splitterTex) splitterTex.classList.remove('dragging');
      document.body.style.userSelect = '';
      if (rightPaneMode === 'both') {
        safeStorageSet('paper_tri_widths', JSON.stringify(triWidths.map(v => Number(v.toFixed(1)))));
      }
    });

    fileSelect.addEventListener('change', () => {
      const nextFile = fileSelect.value;
      if (nextFile === currentFile) return;
      if (hasPendingPaperEdits()) {
        fileSelect.value = currentFile;
        showToast('请先保存或取消编辑，等待编译结束后再切换论文');
        return;
      }
      if (IS_MCP_APP) {
        if (MCP_BRIDGE) {
          selectPaperViaMcp({ paper_dir: currentPaperDir || undefined, file: nextFile });
        }
        return;
      }
      fileSwitchEpoch += 1;
      if (metaAbortCtrl) metaAbortCtrl.abort();
      if (zhAbortCtrl) zhAbortCtrl.abort();
      if (textAbortCtrl) textAbortCtrl.abort();
      inlineCardEdit = null;
      currentFile = nextFile;
      currentMeta = null;
      currentZh = null;
      currentTex = null;
      projectFilesData = null;
      projectSymbols = { citations: [], labels: [], macros: [], figures: [] };
      currentTexErrorLines = new Set();
      lastCompileDiag = { diagnostics: [], logTail: '', tab: 'all', open: false };
      closeAssetPreview();
      closeTexAutocomplete();
      texDirty = false;
      texConflictPending = false;
      activeTexItemId = null;
      activeTexRange = null;
      currentPage = 1;
      lastKnownViewportAnchor = null;
      pendingViewportRestore = null;
      selectedZhId = null;
      activeSent = null;
      hoverSent = null;
      hoveredPdfLink = null;
      hoveredItemId = null;
      hoveredPage = null;
      jumpHistory = [];
      updateBackJumpBtn();
      hoverPill.style.display = 'none';
      if (typeof resetAuthorEditsForPaperSwitch === 'function') resetAuthorEditsForPaperSwitch();
      loadMeta(false, false).then(() => {
        if (typeof syncCollabForCurrentPaper === 'function') syncCollabForCurrentPaper();
      });
      loadZh(false);
      if (isTexPaneVisible()) {
        loadTex(false, false);
        loadProjectFiles(false);
      }
    });
    if (openPaperPickerBtn) {
      openPaperPickerBtn.onclick = () => showEmptyGuide();
    }
    if (projectSearchInput) {
      projectSearchInput.addEventListener('input', () => renderProjectPickerLists());
    }
    if (autoSwitchWorkspaceChk) {
      autoSwitchWorkspaceChk.checked = Boolean(projectPickerState.autoSwitchByWorkspace);
      autoSwitchWorkspaceChk.addEventListener('change', () => {
        projectPickerState.autoSwitchByWorkspace = Boolean(autoSwitchWorkspaceChk.checked);
        safeStorageSet('paper_auto_ws_switch', projectPickerState.autoSwitchByWorkspace ? '1' : '0');
        showToast(projectPickerState.autoSwitchByWorkspace ? '📁 已开启随工作区自动切换论文' : '已关闭随工作区自动切换论文');
      });
    }
    if (projectShowAllPdfsChk) {
      projectShowAllPdfsChk.addEventListener('change', () => {
        projectPickerState.includeAllPdfs = Boolean(projectShowAllPdfsChk.checked);
        loadProjectCatalog({ silent: false });
      });
    }
    if (projectRefreshBtn) {
      projectRefreshBtn.onclick = () => loadProjectCatalog({ silent: false });
    }
    if (projectAddRootBtn && projectAddRootInput) {
      const doAddRoot = async () => {
        const raw = projectAddRootInput.value.trim();
        if (!raw) return;
        const res = await loadProjectCatalog({ addRoot: raw, silent: false });
        if (res && res.ok) {
          projectAddRootInput.value = '';
          showToast(`✅ 已添加项目根目录：${raw}`);
        }
      };
      projectAddRootBtn.onclick = doAddRoot;
      projectAddRootInput.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') { ev.preventDefault(); doAddRoot(); }
      });
    }
    if (IS_MCP_APP && MCP_BRIDGE && typeof MCP_BRIDGE.onWorkspaceChange === 'function') {
      MCP_BRIDGE.onWorkspaceChange((uris, isInitial) => {
        handleWorkspaceUrisChanged(uris, Boolean(isInitial));
      });
    } else if (typeof window !== 'undefined' && window.sidecar && typeof window.sidecar.onWorkspaceChange === 'function') {
      let firstWs = true;
      window.sidecar.onWorkspaceChange((uris) => {
        handleWorkspaceUrisChanged(uris, firstWs);
        firstWs = false;
      });
    }
    if (IS_MCP_APP) {
      ensureWorkspaceUrisSeeded(350);
    }
    if (guideCloseBtn) {
      guideCloseBtn.onclick = () => hideEmptyGuide();
    }
    if (guideOpenBtn) {
      guideOpenBtn.onclick = () => {
        const raw = (guidePdfInput?.value || '').trim();
        const zhRaw = (guideZhInput?.value || '').trim();
        if (!raw) {
          showToast('请输入本地 PDF 路径或论文目录');
          return;
        }
        const args = {};
        if (/\.pdf$/i.test(raw)) {
          args.pdf_path = raw;
        } else {
          args.paper_dir = raw;
        }
        if (zhRaw) args.zh_path = zhRaw;
        if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
          if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
            leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true });
          } else {
            if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
            if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
            if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
          }
        }
        selectPaperViaMcp(args);
      };
    }
    if (guidePdfInput) {
      guidePdfInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && guideOpenBtn) guideOpenBtn.click();
      });
    }
    if (openTexBtn) {
      openTexBtn.onclick = async () => {
        closeToolbarMorePopover();
        if (!IS_MCP_APP || !MCP_BRIDGE || !currentTexUri) return;
        const res = await MCP_BRIDGE.openFileInAuxPane(currentTexUri);
        if (res && res.ok) {
          showToast('已在侧栏打开 .tex 源码');
        } else if (res && res.unsupported) {
          auxPaneUnsupported = true;
          updateOpenTexButton();
        } else {
          showToast('当前视图无法在侧栏打开源码');
        }
      };
    }
    if (selEditTexBtn) {
      selEditTexBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        jumpToTexSelection(lastSelectionPayload);
      };
    }
    if (selCommentBtn) {
      selCommentBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        const p = lastSelectionPayload;
        hideSelectionActionBar();
        const it = p.item || null;
        const fInfo = (it && currentTex && currentTex.item_files) ? currentTex.item_files[it.id] : null;
        openCommentForTarget({
          item_id: it ? it.id : '',
          tex_rel: fInfo ? fInfo.rel : '',
          line_start: fInfo && fInfo.span ? fInfo.span[0] : null,
          line_end: fInfo && fInfo.span ? fInfo.span[1] : null,
          quote: (p.snippet || '').slice(0, 240),
        });
      };
    }
    if (selAttachBtn) {
      selAttachBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        attachContextToAgent(lastSelectionPayload.item, lastSelectionPayload.snippet);
      };
    }
    if (selReviewBtn) {
      selReviewBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        sendReviewToAgent(lastSelectionPayload.item, lastSelectionPayload.snippet, { instant: e.shiftKey });
      };
    }
    if (batchPickSecBtn) batchPickSecBtn.onclick = () => pickCurrentSection();
    if (batchPickPageBtn) batchPickPageBtn.onclick = () => pickCurrentPage();
    if (batchChatBtn) {
      batchChatBtn.onclick = () => {
        const picked = getOrderedPickedItems();
        if (!picked.length) return;
        attachContextToAgent(null, '', { items: picked });
      };
    }
    if (batchReviewBtn) {
      batchReviewBtn.onclick = (e) => {
        const picked = getOrderedPickedItems();
        if (!picked.length) return;
        sendReviewToAgent(null, '', { items: picked, instant: e.shiftKey });
      };
    }
    if (batchClearBtn) batchClearBtn.onclick = () => clearPickedItems(false);
    if (reviewCloseBtn) reviewCloseBtn.onclick = closeReviewComposer;
    if (reviewCancelBtn) reviewCancelBtn.onclick = closeReviewComposer;
    if (reviewCopyBtn) reviewCopyBtn.onclick = () => copyReviewComposerPrompt();
    if (reviewSendBtn) reviewSendBtn.onclick = () => submitReviewComposer();
    if (reviewModalBackdrop) {
      reviewModalBackdrop.addEventListener('mousedown', (e) => {
        if (e.target === reviewModalBackdrop) closeReviewComposer();
      });
    }
    document.addEventListener('mousedown', (e) => {
      if (selActionBar && selActionBar.classList.contains('open') && !selActionBar.contains(e.target)) {
        hideSelectionActionBar();
      }
    });
    document.getElementById('prevBtn').onclick = () => jumpToPage(Number(pageInput.value) - 1);
    document.getElementById('nextBtn').onclick = () => jumpToPage(Number(pageInput.value) + 1);
    if (backJumpBtn) backJumpBtn.onclick = goBackJump;
    pageInput.addEventListener('change', () => jumpToPage(pageInput.value));
    document.getElementById('zoomInBtn').onclick = () => {
      const base = zoomMode === 'fit' ? (computePageWidth() / 760) : zoomScale;
      setZoomAround(base + 0.2);
    };
    document.getElementById('zoomOutBtn').onclick = () => {
      const base = zoomMode === 'fit' ? (computePageWidth() / 760) : zoomScale;
      setZoomAround(base - 0.2);
    };
    fitBtn.onclick = () => {
      cancelPendingViewportRestore();
      zoomMode = 'fit';
      applyZoom({ preserveScroll: true });
      viewer.scrollLeft = 0;
      scheduleSaveUiState();
    };

    viewer.addEventListener('wheel', (e) => {
      if (!e.ctrlKey && !e.metaKey) {
        cancelPendingViewportRestore();
        return;
      }
      e.preventDefault();
      const base = zoomMode === 'fit' ? (computePageWidth() / 760) : zoomScale;
      const factor = e.deltaY < 0 ? 1.12 : (1 / 1.12);
      setZoomAround(base * factor, e.clientX, e.clientY);
    }, { passive: false });
    viewer.addEventListener('touchstart', () => {
      cancelPendingViewportRestore();
    }, { passive: true });

    let panMode = false;
    let spaceHeld = false;
    const panModeBtn = document.getElementById('panModeBtn');

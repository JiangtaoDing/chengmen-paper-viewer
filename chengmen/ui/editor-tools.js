    // ---- Phase 1: LaTeX Autocomplete Popup ----
    const _COMMON_TEX_ENVS = [
      'figure', 'figure*', 'table', 'table*', 'tabular', 'equation', 'align', 'align*',
      'itemize', 'enumerate', 'description', 'theorem', 'lemma', 'proposition', 'corollary',
      'definition', 'remark', 'proof', 'algorithm', 'algorithmic', 'minipage', 'center', 'abstract',
    ];
    const _COMMON_TEX_CMDS = [
      { label: '\\section{}', insert: '\\section{}', cursorBack: 1, detail: '章节标题' },
      { label: '\\subsection{}', insert: '\\subsection{}', cursorBack: 1, detail: '二级标题' },
      { label: '\\subsubsection{}', insert: '\\subsubsection{}', cursorBack: 1, detail: '三级标题' },
      { label: '\\paragraph{}', insert: '\\paragraph{}', cursorBack: 1, detail: '段落标题' },
      { label: '\\textbf{}', insert: '\\textbf{}', cursorBack: 1, detail: '粗体' },
      { label: '\\emph{}', insert: '\\emph{}', cursorBack: 1, detail: '斜体强调' },
      { label: '\\texttt{}', insert: '\\texttt{}', cursorBack: 1, detail: '等宽代码体' },
      { label: '\\cref{}', insert: '\\cref{}', cursorBack: 1, detail: '智能交叉引用' },
      { label: '\\Cref{}', insert: '\\Cref{}', cursorBack: 1, detail: '句首智能引用' },
      { label: '\\ref{}', insert: '\\ref{}', cursorBack: 1, detail: '交叉引用' },
      { label: '\\eqref{}', insert: '\\eqref{}', cursorBack: 1, detail: '公式引用' },
      { label: '\\label{}', insert: '\\label{}', cursorBack: 1, detail: '定义标签' },
      { label: '\\cite{}', insert: '\\cite{}', cursorBack: 1, detail: '引用文献' },
      { label: '\\citep{}', insert: '\\citep{}', cursorBack: 1, detail: '括号引用 (natbib)' },
      { label: '\\citet{}', insert: '\\citet{}', cursorBack: 1, detail: '正文引用 (natbib)' },
      { label: '\\caption{}', insert: '\\caption{}', cursorBack: 1, detail: '图表标题' },
      { label: '\\includegraphics[width=\\linewidth]{}', insert: '\\includegraphics[width=\\linewidth]{}', cursorBack: 1, detail: '插入图片' },
      { label: '\\input{}', insert: '\\input{}', cursorBack: 1, detail: '引入子文件' },
      { label: '\\begin{}', insert: '\\begin{}', cursorBack: 1, detail: '环境起始' },
      { label: '\\frac{}{}', insert: '\\frac{}{}', cursorBack: 3, detail: '分式' },
      { label: '\\mathbb{}', insert: '\\mathbb{}', cursorBack: 1, detail: '黑板粗体数学符号' },
      { label: '\\mathcal{}', insert: '\\mathcal{}', cursorBack: 1, detail: '花体数学符号' },
      { label: '\\mathrm{}', insert: '\\mathrm{}', cursorBack: 1, detail: '正体数学符号' },
      { label: '\\toprule', insert: '\\toprule', cursorBack: 0, detail: '三线表顶线' },
      { label: '\\midrule', insert: '\\midrule', cursorBack: 0, detail: '三线表中线' },
      { label: '\\bottomrule', insert: '\\bottomrule', cursorBack: 0, detail: '三线表底线' },
    ];

    function closeTexAutocomplete() {
      texAcState = null;
      if (texAcPopup) {
        texAcPopup.classList.remove('open');
        texAcPopup.textContent = '';
      }
    }

    function renderTexAcPopup() {
      if (!texAcPopup || !texTextarea || !texAcState || !texAcState.items.length) {
        closeTexAutocomplete();
        return;
      }
      const pos = texTextarea.selectionStart || 0;
      const before = texTextarea.value.slice(0, pos);
      const lines = before.split('\n');
      const curLine = lines.length;
      const curLinePrefix = lines[lines.length - 1] || '';
      const gutterW = texGutter ? (texGutter.offsetWidth || 56) : 56;
      const gRow = texGutter && texGutter.children[curLine - 1];
      let caretTop = (gRow ? (gRow.offsetTop + 20) : (curLine * 20 + 10)) - texTextarea.scrollTop;
      let caretLeft = gutterW + 10 + curLinePrefix.length * 7.5 - texTextarea.scrollLeft;
      if (texWrap && texMirror && texTextarea.clientWidth > 40) {
        try {
          texMirror.style.width = `${texTextarea.clientWidth}px`;
          const mRow = document.createElement('div');
          mRow.className = 'tex-mirror-ln';
          mRow.appendChild(document.createTextNode(curLinePrefix));
          const marker = document.createElement('span');
          marker.textContent = '\u200b';
          mRow.appendChild(marker);
          texMirror.textContent = '';
          texMirror.appendChild(mRow);
          const baseTop = gRow ? gRow.offsetTop : ((curLine - 1) * 20 + 10);
          caretTop = baseTop + Math.max(0, marker.offsetTop - mRow.offsetTop) + 20 - texTextarea.scrollTop;
          caretLeft = gutterW + marker.offsetLeft - texTextarea.scrollLeft;
        } catch (_) {}
      }
      const editorBox = texEditorStage ? texEditorStage.parentElement : null;
      const boxH = editorBox ? editorBox.clientHeight : (texEditorStage ? texEditorStage.clientHeight : 320);
      const boxW = editorBox ? editorBox.clientWidth : (texEditorStage ? texEditorStage.clientWidth + gutterW : 420);
      const popW = Math.min(260, Math.max(160, boxW - 16));
      const popTop = caretTop + 200 > boxH ? Math.max(8, caretTop - 224) : Math.max(24, caretTop + 2);
      const popLeft = Math.max(8, Math.min(Math.max(8, boxW - popW - 8), caretLeft));
      texAcPopup.style.top = `${Math.round(popTop)}px`;
      texAcPopup.style.left = `${Math.round(popLeft)}px`;

      const frag = document.createDocumentFragment();
      texAcState.items.forEach((it, idx) => {
        const row = document.createElement('div');
        row.className = 'tex-ac-item' + (idx === texAcState.activeIdx ? ' active' : '');
        const lbl = document.createElement('div');
        lbl.className = 'tex-ac-label';
        lbl.textContent = it.label;
        row.appendChild(lbl);
        if (it.detail) {
          const det = document.createElement('div');
          det.className = 'tex-ac-detail';
          det.textContent = it.detail;
          row.appendChild(det);
        }
        row.addEventListener('mousedown', (e) => {
          e.preventDefault();
          texAcState.activeIdx = idx;
          acceptTexAutocomplete();
        });
        frag.appendChild(row);
      });
      texAcPopup.textContent = '';
      texAcPopup.appendChild(frag);
      texAcPopup.classList.add('open');
      const actEl = texAcPopup.children[texAcState.activeIdx];
      if (actEl) scrollChildIntoContainer(texAcPopup, actEl, 'center', 'auto');
    }

    function acceptTexAutocomplete() {
      if (!texAcState || !texTextarea) return false;
      if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
        closeTexAutocomplete();
        return false;
      }
      const item = texAcState.items[texAcState.activeIdx];
      if (!item) {
        closeTexAutocomplete();
        return false;
      }
      const start = texAcState.startOffset;
      const end = texAcState.endOffset;
      const insertStr = item.insert;
      const back = item.cursorBack || 0;
      closeTexAutocomplete();
      texTextarea.focus({ preventScroll: true });
      texTextarea.setRangeText(insertStr, start, end, 'end');
      if (back > 0) {
        const nextCaret = start + insertStr.length - back;
        texTextarea.setSelectionRange(nextCaret, nextCaret);
      }
      texDirty = true;
      texConflictPending = false;
      updateTexStatusHeader();
      scheduleRenderTexGutter(100);
      scheduleRenderTexHighlight(15);
      syncCursorToTexSpan();
      if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      return true;
    }

    function updateTexAutocomplete(manualTrigger = false) {
      if (!texTextarea || !currentTex || !currentTex.available) {
        closeTexAutocomplete();
        return;
      }
      const pos = texTextarea.selectionStart || 0;
      if (pos !== (texTextarea.selectionEnd || 0)) {
        closeTexAutocomplete();
        return;
      }
      const val = texTextarea.value || '';
      const lineStart = val.lastIndexOf('\n', pos - 1) + 1;
      const lineBefore = val.slice(lineStart, pos);

      // 1. \cite{...}
      const mCite = lineBefore.match(/\\cite[a-zA-Z]*\*?(?:\[[^\]]*\])*\{([^}]*)$/);
      if (mCite) {
        const rawArg = mCite[1];
        const commaIdx = rawArg.lastIndexOf(',');
        const q = (commaIdx >= 0 ? rawArg.slice(commaIdx + 1) : rawArg).trim().toLowerCase();
        const startOff = pos - (commaIdx >= 0 ? rawArg.slice(commaIdx + 1).trimStart().length : rawArg.length);
        const list = (projectSymbols.citations || [])
          .filter(c => !q || c.key.toLowerCase().includes(q) || (c.title || '').toLowerCase().includes(q) || (c.author || '').toLowerCase().includes(q))
          .slice(0, 14)
          .map(c => ({
            label: c.key,
            insert: c.key,
            cursorBack: 0,
            detail: [c.year, c.author ? c.author.split(' and ')[0] : '', c.title].filter(Boolean).join(' · '),
          }));
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'cite' };
          renderTexAcPopup();
          return;
        }
      }

      // 2. \cref{...} / \ref{...} / \eqref{...}
      const mRef = lineBefore.match(/\\(?:c|C|eq|auto|page|name)?ref\*?\{([^}]*)$/);
      if (mRef) {
        const rawArg = mRef[1];
        const commaIdx = rawArg.lastIndexOf(',');
        const q = (commaIdx >= 0 ? rawArg.slice(commaIdx + 1) : rawArg).trim().toLowerCase();
        const startOff = pos - (commaIdx >= 0 ? rawArg.slice(commaIdx + 1).trimStart().length : rawArg.length);
        const list = (projectSymbols.labels || [])
          .filter(l => !q || l.label.toLowerCase().includes(q))
          .slice(0, 14)
          .map(l => ({
            label: l.label,
            insert: l.label,
            cursorBack: 0,
            detail: `${l.file}:L${l.line}`,
          }));
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'ref' };
          renderTexAcPopup();
          return;
        }
      }

      // 3. \begin{...}
      const mEnv = lineBefore.match(/\\begin\{([a-zA-Z*]*)$/);
      if (mEnv) {
        const q = mEnv[1].toLowerCase();
        const startOff = pos - mEnv[1].length;
        const alreadyClosed = val[pos] === '}';
        const list = _COMMON_TEX_ENVS
          .filter(e => !q || e.toLowerCase().startsWith(q))
          .slice(0, 12)
          .map(e => {
            const tail = `\n  \n\\end{${e}}`;
            return {
              label: e,
              insert: alreadyClosed ? e : `${e}}${tail}`,
              cursorBack: alreadyClosed ? 0 : (`\n\\end{${e}}`).length,
              detail: alreadyClosed ? `环境 ${e}` : `自动补全 \\end{${e}}`,
            };
          });
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'env' };
          renderTexAcPopup();
          return;
        }
      }

      // 4. \includegraphics[...]{...}
      const mFig = lineBefore.match(/\\includegraphics(?:\[[^\]]*\])*\{([^}]*)$/);
      if (mFig) {
        const q = mFig[1].toLowerCase();
        const startOff = pos - mFig[1].length;
        const list = (projectSymbols.figures || [])
          .filter(f => !q || f.toLowerCase().includes(q))
          .slice(0, 14)
          .map(f => ({ label: f, insert: f, cursorBack: 0, detail: '项目图表资源' }));
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'fig' };
          renderTexAcPopup();
          return;
        }
      }

      // 5. \macro or common LaTeX commands
      const mCmd = manualTrigger ? lineBefore.match(/\\([a-zA-Z]*)$/) : lineBefore.match(/\\([a-zA-Z]{2,})$/);
      if (mCmd) {
        const q = ('\\' + mCmd[1]).toLowerCase();
        const startOff = pos - mCmd[0].length;
        const macroItems = (projectSymbols.macros || []).map(m => ({
          label: m,
          insert: m,
          cursorBack: 0,
          detail: '项目自定义宏',
        }));
        const merged = [];
        const seen = new Set();
        for (const c of [...macroItems, ..._COMMON_TEX_CMDS]) {
          if (seen.has(c.label)) continue;
          if (!q || c.label.toLowerCase().startsWith(q)) {
            seen.add(c.label);
            merged.push(c);
          }
          if (merged.length >= 14) break;
        }
        if (merged.length && !(merged.length === 1 && merged[0].insert === mCmd[0])) {
          texAcState = { items: merged, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'cmd' };
          renderTexAcPopup();
          return;
        }
      }
      closeTexAutocomplete();
    }

    // ---- Phase 1: Inline Find & Replace ----
    function recomputeTexFindMatches(jumpNearest = false) {
      if (!texFindInput || !texTextarea) return;
      const needleRaw = texFindInput.value || '';
      texFindMatches = [];
      texFindCurIdx = -1;
      if (!needleRaw) {
        if (texFindCount) texFindCount.textContent = '0/0';
        return;
      }
      const hay = texFindCaseSensitive ? (texTextarea.value || '') : (texTextarea.value || '').toLowerCase();
      const needle = texFindCaseSensitive ? needleRaw : needleRaw.toLowerCase();
      let idx = hay.indexOf(needle, 0);
      while (idx !== -1 && texFindMatches.length < 2000) {
        texFindMatches.push(idx);
        idx = hay.indexOf(needle, idx + Math.max(1, needle.length));
      }
      if (!texFindMatches.length) {
        if (texFindCount) texFindCount.textContent = '0/0';
        return;
      }
      if (jumpNearest) {
        const caret = texTextarea.selectionStart || 0;
        let found = texFindMatches.findIndex(p => p >= caret);
        if (found === -1) found = 0;
        jumpTexFindMatch(found, false);
      } else if (texFindCount) {
        texFindCount.textContent = `0/${texFindMatches.length}`;
      }
    }

    function jumpTexFindMatch(index, focusEditor = false) {
      if (!texFindMatches.length || !texTextarea || !texFindInput) {
        if (texFindCount) texFindCount.textContent = '0/0';
        return;
      }
      const n = texFindMatches.length;
      texFindCurIdx = ((index % n) + n) % n;
      const start = texFindMatches[texFindCurIdx];
      const len = (texFindInput.value || '').length;
      if (texFindCount) texFindCount.textContent = `${texFindCurIdx + 1}/${n}`;
      const hitLine = (texTextarea.value || '').slice(0, start).split('\n').length;
      jumpToTexLine(hitLine, hitLine, activeTexItemId, false);
      if (focusEditor) texTextarea.focus({ preventScroll: true });
      texTextarea.setSelectionRange(start, start + len);
      syncCursorToTexSpan();
    }

    function openTexFindBar(focusReplace = false) {
      if (!texFindBar) return;
      texFindBar.classList.add('open');
      if (texFindBtn) texFindBtn.classList.add('active');
      if (texTextarea && texFindInput) {
        const sel = (texTextarea.value || '').slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0);
        if (sel && !sel.includes('\n') && sel.length <= 80) {
          texFindInput.value = sel;
        }
      }
      recomputeTexFindMatches(true);
      if (focusReplace && texReplaceInput) {
        texReplaceInput.focus();
        texReplaceInput.select();
      } else if (texFindInput) {
        texFindInput.focus();
        texFindInput.select();
      }
    }

    function closeTexFindBar() {
      if (!texFindBar) return;
      texFindBar.classList.remove('open');
      if (texFindBtn) texFindBtn.classList.remove('active');
      if (texTextarea) texTextarea.focus({ preventScroll: true });
    }

    function replaceTexCurrent() {
      if (!texTextarea || !texFindInput || !texReplaceInput || !texFindMatches.length) return;
      if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
        showToast('当前为只读权限，无法替换源码');
        return;
      }
      const needle = texFindInput.value || '';
      const repl = texReplaceInput.value || '';
      if (!needle) return;
      if (texFindCurIdx < 0 || texFindCurIdx >= texFindMatches.length) {
        jumpTexFindMatch(0, false);
      }
      const start = texFindMatches[texFindCurIdx];
      const curSlice = (texTextarea.value || '').slice(start, start + needle.length);
      const eq = texFindCaseSensitive ? (curSlice === needle) : (curSlice.toLowerCase() === needle.toLowerCase());
      if (!eq) {
        recomputeTexFindMatches(true);
        return;
      }
      texTextarea.setRangeText(repl, start, start + needle.length, 'end');
      texDirty = true;
      texConflictPending = false;
      updateTexStatusHeader();
      scheduleRenderTexGutter(100);
      scheduleRenderTexHighlight(15);
      if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      recomputeTexFindMatches(true);
    }

    function replaceTexAll() {
      if (!texTextarea || !texFindInput || !texReplaceInput) return;
      if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
        showToast('当前为只读权限，无法替换源码');
        return;
      }
      const needle = texFindInput.value || '';
      if (!needle) return;
      const repl = texReplaceInput.value || '';
      recomputeTexFindMatches(false);
      if (!texFindMatches.length) {
        showToast(`未找到 "${needle}"`);
        return;
      }
      const esc = needle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const re = new RegExp(esc, texFindCaseSensitive ? 'g' : 'gi');
      const count = texFindMatches.length;
      const nextVal = (texTextarea.value || '').replace(re, () => repl);
      texTextarea.setRangeText(nextVal, 0, texTextarea.value.length, 'start');
      texDirty = true;
      texConflictPending = false;
      updateTexStatusHeader();
      scheduleRenderTexGutter(100);
      scheduleRenderTexHighlight(15);
      if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      recomputeTexFindMatches(false);
      showToast(`已替换全部 ${count} 处匹配`);
    }

    // ---- Phase 1: Modular Project File Tree & Asset Management ----
    async function loadProjectFiles(showToastOnDone = false) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        let data;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          data = await MCP_BRIDGE.callTool(
            'app_list_files',
            {
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            4,
          );
        } else {
          const url = `/api/files${currentFile ? '?file=' + encodeURIComponent(currentFile) : ''}`;
          const res = await fetch(url, { cache: 'no-store' });
          if (!res.ok) return;
          data = await res.json();
        }
        if (!data || !data.ok) return;
        projectFilesData = data;
        projectSymbols = data.symbols || { citations: [], labels: [], macros: [], figures: [] };
        renderProjectFileTree();
        if (showToastOnDone) {
          showToast(`已刷新项目文件树（${(data.files || []).length} 个文件，${(projectSymbols.citations || []).length} 条文献，${(projectSymbols.labels || []).length} 个标签）`);
        }
      } catch (e) {
        console.error('[chengmen] loadProjectFiles error:', e);
      }
    }

    function openTreePrompt(mode, initVal = '', oldRel = '') {
      if (!texTreePromptRow || !texTreePromptInput) return;
      texTreePromptState = { mode, oldRel };
      texTreePromptInput.value = initVal;
      texTreePromptInput.placeholder = mode === 'rename' ? '输入新路径，例如 sections/intro.tex' : '新建路径，例如 sections/new.tex';
      texTreePromptRow.style.display = 'flex';
      texTreePromptInput.focus();
      texTreePromptInput.select();
    }

    function closeTreePrompt() {
      texTreePromptState = null;
      if (texTreePromptRow) texTreePromptRow.style.display = 'none';
    }

    async function callProjectFileAction(payload) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_manage_file',
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          9,
        );
      }
      const res = await fetch('/api/files', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, ...payload }),
      });
      const out = await res.json();
      if (!res.ok || out.error) throw new Error(out.error || `HTTP ${res.status}`);
      return out;
    }

    async function submitTreePrompt() {
      if (!texTreePromptState || !texTreePromptInput) return;
      const val = texTreePromptInput.value.trim().replace(/\\/g, '/');
      if (!val) {
        showToast('请输入有效的相对文件路径');
        return;
      }
      const { mode, oldRel } = texTreePromptState;
      closeTreePrompt();
      try {
        if (mode === 'create') {
          const out = await callProjectFileAction({ action: 'create_file', rel_path: val });
          await loadProjectFiles(false);
          if (!texDirty) {
            await loadTex(false, false, out.rel || val);
          }
          showToast(`✅ 已新建文件：${out.rel || val}`);
        } else if (mode === 'rename') {
          if (val === oldRel) return;
          const out = await callProjectFileAction({ action: 'rename_file', rel_path: oldRel, new_rel_path: val });
          await loadProjectFiles(false);
          const curRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
          if (curRel === oldRel && !texDirty) {
            await loadTex(false, false, out.rel || val);
          }
          showToast(`✅ 已重命名：${oldRel} → ${out.rel || val}`);
        }
      } catch (e) {
        showToast('文件操作失败: ' + (e?.message || e));
      }
    }

    async function uploadProjectAssetFile(fileObj) {
      if (!fileObj) return;
      if (fileObj.size > 6 * 1024 * 1024) {
        showToast('单张资源文件不能超过 6 MiB');
        return;
      }
      const safeName = (fileObj.name || 'figure.png').replace(/[^a-zA-Z0-9._\-]/g, '_');
      const relPath = `figures/${safeName}`;
      try {
        const b64 = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.onerror = () => reject(new Error('读取本地文件失败'));
          reader.readAsDataURL(fileObj);
        });
        const out = await callProjectFileAction({
          action: 'upload_asset',
          rel_path: relPath,
          content_b64: b64,
          overwrite: true,
        });
        await loadProjectFiles(false);
        showToast(`✅ 已上传图表至 ${out.rel || relPath}`);
        openAssetPreview(out.rel || relPath);
      } catch (e) {
        showToast('上传图表失败: ' + (e?.message || e));
      }
    }

    function closeAssetPreview() {
      if (texAssetPreview) texAssetPreview.classList.remove('open');
      currentAssetSnippet = '';
    }

    async function openAssetPreview(relPath) {
      if (!texAssetPreview || !relPath) return;
      try {
        let data;
        if (IS_MCP_APP) {
          data = await MCP_BRIDGE.callTool(
            'app_manage_file',
            {
              action: 'preview_asset',
              rel_path: relPath,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            8,
          );
        } else {
          const qs = `rel=${encodeURIComponent(relPath)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
          const res = await fetch(`/api/asset?${qs}`, { cache: 'no-store' });
          data = await res.json();
          if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
        }
        currentAssetSnippet = data.include_snippet || `\\includegraphics[width=\\linewidth]{${relPath}}`;
        if (texAssetTitle) texAssetTitle.textContent = `🖼 ${data.rel || relPath}`;
        if (texAssetImg) {
          if (data.data_uri) {
            texAssetImg.src = data.data_uri;
            texAssetImg.style.display = 'block';
          } else {
            texAssetImg.style.display = 'none';
          }
        }
        if (texAssetMeta) {
          const kb = data.size ? `${(data.size / 1024).toFixed(1)} KiB` : '';
          const dim = (data.width && data.height) ? `${data.width}×${data.height}px` : '';
          texAssetMeta.textContent = [data.mime || '', kb, dim].filter(Boolean).join(' · ');
        }
        if (texAssetCode) texAssetCode.textContent = currentAssetSnippet;
        texAssetPreview.classList.add('open');
      } catch (e) {
        showToast('预览资源失败: ' + (e?.message || e));
      }
    }

    function renderProjectFileTree() {
      if (!texTreeList) return;
      const files = (projectFilesData && Array.isArray(projectFilesData.files)) ? projectFilesData.files : [];
      texTreeList.textContent = '';
      if (!files.length) {
        const empty = document.createElement('div');
        empty.className = 'muted';
        empty.style.padding = '8px 6px';
        empty.style.fontSize = '11px';
        empty.textContent = '暂无项目文件';
        texTreeList.appendChild(empty);
        return;
      }
      const activeRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
      const groups = [
        ['tex', '📄 TeX 源码'],
        ['bib', '📚 参考文献'],
        ['style', '🎨 样式与宏'],
        ['asset', '🖼 图表资源'],
        ['other', '📝 其他'],
      ];
      const frag = document.createDocumentFragment();
      groups.forEach(([gk, gtitle]) => {
        const list = files.filter(f => f.kind === gk);
        if (!list.length) return;
        const gh = document.createElement('div');
        gh.className = 'tex-tree-group';
        gh.textContent = `${gtitle} (${list.length})`;
        frag.appendChild(gh);
        list.forEach(f => {
          const row = document.createElement('div');
          row.className = 'tex-tree-item' + (f.rel === activeRel ? ' active' : '');
          row.title = f.rel;

          const main = document.createElement('div');
          main.className = 'tex-tree-item-main';
          const ico = document.createElement('span');
          ico.textContent = f.is_root ? '★' : (gk === 'tex' ? '📄' : (gk === 'bib' ? '📚' : (gk === 'asset' ? '🖼' : '⚙')));
          const nm = document.createElement('span');
          nm.className = 'tex-tree-name';
          nm.textContent = f.rel;
          main.appendChild(ico);
          main.appendChild(nm);
          row.appendChild(main);

          const meta = document.createElement('div');
          meta.className = 'tex-tree-meta';
          if (f.locked_count > 0) {
            const lk = document.createElement('span');
            lk.textContent = `🔒${f.locked_count}`;
            lk.style.color = '#38bdf8';
            meta.appendChild(lk);
          }
          if (!f.is_root && f.locked_count === 0) {
            const renBtn = document.createElement('button');
            renBtn.className = 'tex-tree-rename';
            renBtn.textContent = '✎';
            renBtn.title = `重命名 ${f.rel}`;
            renBtn.onclick = (e) => {
              e.stopPropagation();
              openTreePrompt('rename', f.rel, f.rel);
            };
            meta.appendChild(renBtn);
          }
          row.appendChild(meta);

          row.onclick = async () => {
            if (f.editable) {
              closeAssetPreview();
              if (f.rel === activeRel) return;
              if (texDirty) {
                showToast(`当前 ${activeRel} 有未保存修改，请先按 Ctrl+S 保存或点「重读」后再切换`);
                return;
              }
              await loadTex(false, false, f.rel);
              showToast(`已打开 ${f.rel}`);
            } else {
              openAssetPreview(f.rel);
            }
          };
          frag.appendChild(row);
        });
      });
      texTreeList.appendChild(frag);
    }

    // ---- Phase 1: Bidirectional SyncTeX Jump ----
    function flashSynctexPdfRect(pageNum, rect) {
      if (!Array.isArray(rect) || rect.length < 4) return;
      const pageCard = viewer.querySelector(`.page-card[data-page="${pageNum}"]`);
      if (!pageCard) {
        jumpToPage(pageNum);
        return;
      }
      suppressAutoFollowBriefly(750);
      cancelPendingViewportRestore();
      currentPage = pageNum;
      pageInput.value = pageNum;
      ensureMcpPageLoaded(pageNum, 8);
      const cardRect = pageCard.getBoundingClientRect();
      const vRect = viewer.getBoundingClientRect();
      const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
      const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;
      const targetY = cardTopInViewer + rect[1] * pageCard.clientHeight - Math.max(48, viewer.clientHeight * 0.28);
      const midX = cardLeftInViewer + ((rect[0] + rect[2]) / 2) * pageCard.clientWidth;
      const targetX = viewer.scrollWidth > viewer.clientWidth + 4 ? Math.max(0, midX - viewer.clientWidth / 2) : 0;
      viewer.scrollTo({ left: targetX, top: Math.max(0, targetY), behavior: 'smooth' });

      viewer.querySelectorAll('.synctex-flash-box').forEach(el => el.remove());
      const ov = pageCard.querySelector('.page-overlay');
      if (ov) {
        const box = document.createElement('div');
        box.className = 'synctex-flash-box';
        box.style.left = `${(rect[0] * 100).toFixed(3)}%`;
        box.style.top = `${(rect[1] * 100).toFixed(3)}%`;
        box.style.width = `${Math.max(4, (rect[2] - rect[0]) * 100).toFixed(3)}%`;
        box.style.height = `${Math.max(1.4, (rect[3] - rect[1]) * 100).toFixed(3)}%`;
        ov.appendChild(box);
        if (synctexFlashTimer) clearTimeout(synctexFlashTimer);
        synctexFlashTimer = setTimeout(() => {
          box.remove();
          synctexFlashTimer = null;
        }, 1900);
      }
    }

    function syncPdfHitToZh(pageNum, nx, ny, fallbackItemId = null) {
      const sentHit = (typeof nx === 'number' && typeof ny === 'number')
        ? hitTestSentence(pageNum, nx, ny)
        : null;
      const regHit = sentHit
        ? { id: sentHit.itemId }
        : ((typeof nx === 'number' && typeof ny === 'number') ? hitTestRegion(pageNum, nx, ny) : null);
      const zhId = (regHit && itemById[regHit.id])
        ? regHit.id
        : (fallbackItemId && itemById[fallbackItemId] ? fallbackItemId : null);
      if (!zhId) return { sentHit: null, zhId: null };
      currentPage = pageNum;
      if (pageInput) pageInput.value = pageNum;
      if (sentHit && sentHit.itemId === zhId) {
        activeSent = {
          itemId: sentHit.itemId,
          zhIndices: sentHit.zhIndices || [],
          enIndices: [sentHit.enIdx],
        };
      } else {
        activeSent = null;
      }
      jumpToZhItem(zhId, true, sentHit?.zhIndices?.[0]);
      renderPdfHoverOverlays();
      return { sentHit: (sentHit && sentHit.itemId === zhId) ? sentHit : null, zhId };
    }

    let synctexSequence = 0;
    function beginSynctexJump() {
      const sequence = ++synctexSequence;
      const epoch = fileSwitchEpoch;
      const selected = selectedZhId;
      const jump = zhJumpSequence;
      const meta = currentMeta;
      return () => sequence === synctexSequence && epoch === fileSwitchEpoch
        && selected === selectedZhId && jump === zhJumpSequence && meta === currentMeta;
    }

    async function runSynctexForward(explicitLine = null) {
      if (!texTextarea || !currentTex || !currentTex.available) return;
      syncCursorToTexSpan();
      const pos = texTextarea.selectionStart || 0;
      const stillWanted = beginSynctexJump();
      const lineNo = explicitLine || (texTextarea.value.slice(0, pos).split('\n').length);
      const activeRel = currentTex.tex_rel || currentTex.tex || '';
      try {
        let res;
        if (diffPdfState && diffPdfState.active && diffPdfState.isUserBuild && typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase) {
          res = await collabProxyRequest(collabState.apiBase + '/user_synctex', {
            method: 'POST',
            payload: { user: collabState.user, direction: 'forward', tex_rel: activeRel || undefined, line: lineNo, col: 1 },
            timeout: 15,
          });
        } else if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_synctex',
            {
              direction: 'forward',
              tex_rel: activeRel || undefined,
              line: lineNo,
              col: 1,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            9,
          );
        } else {
          const qs = `dir=forward&line=${encodeURIComponent(lineNo)}&tex_rel=${encodeURIComponent(activeRel)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
          const httpRes = await fetch(`/api/synctex?${qs}`, { cache: 'no-store' });
          res = await httpRes.json();
        }
        if (!stillWanted()) return;
        if (res && res.ok && res.page && Array.isArray(res.rect)) {
          flashSynctexPdfRect(res.page, res.rect);
          const cx = (res.rect[0] + res.rect[2]) * 0.5;
          const cy = (res.rect[1] + res.rect[3]) * 0.5;
          syncPdfHitToZh(res.page, cx, cy, activeTexItemId);
          showToast(`SyncTeX → 第 ${res.page} 页 (${activeRel}:L${lineNo})`);
          return;
        }
      } catch (_) {}
      if (!stillWanted()) return;
      // Seamless fallback to companion paragraph jump when .synctex.gz is unavailable
      const cid = activeTexItemId || selectedZhId;
      if (cid && itemById[cid]) {
        selectedZhId = cid;
        jumpToZhItem(cid, true);
        jumpToPdfItem(cid, itemById[cid].page || currentPage);
        flashPdfBlock(cid);
        showToast(`已按段落定位至 ${cid}（提示：点击「保存并编译」一次即可启用 SyncTeX 精准行级跳转）`);
      } else {
        showToast('未生成 .synctex.gz 或当前行无 PDF 对应框，请先点击「保存并编译」');
      }
    }

    async function runSynctexInverse(pageNum, xPt, yPt, nx, ny) {
      // Immediately align Chinese companion card & matched sentence on PDF double-click
      const { sentHit, zhId } = syncPdfHitToZh(pageNum, nx, ny);
      const stillWanted = beginSynctexJump();
      try {
        let res;
        if (diffPdfState && diffPdfState.active && diffPdfState.isUserBuild && typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase) {
          res = await collabProxyRequest(collabState.apiBase + '/user_synctex', {
            method: 'POST',
            payload: { user: collabState.user, direction: 'inverse', page: pageNum, x: xPt, y: yPt },
            timeout: 15,
          });
        } else if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_synctex',
            {
              direction: 'inverse',
              page: pageNum,
              x: xPt,
              y: yPt,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            9,
          );
        } else {
          const qs = `dir=inverse&page=${encodeURIComponent(pageNum)}&x=${encodeURIComponent(xPt.toFixed(2))}&y=${encodeURIComponent(yPt.toFixed(2))}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
          const httpRes = await fetch(`/api/synctex?${qs}`, { cache: 'no-store' });
          res = await httpRes.json();
        }
        if (!stillWanted()) return;
        if (res && res.ok && res.tex_rel && res.line) {
          if (rightPaneMode !== 'both') rightPaneMode = 'tex';
          zhVisible = true;
          applyLayoutState(true);
          if (!currentTex || !currentTex.available) {
            await loadTex(false, false, res.tex_rel, stillWanted);
          } else {
            const curRel = currentTex.tex_rel || currentTex.tex || '';
            if (curRel !== res.tex_rel) {
              if (texDirty) {
                showToast(`SyncTeX 命中 ${res.tex_rel}:L${res.line}，但当前 ${curRel} 有未保存修改，请先保存`);
                return;
              }
              await loadTex(false, false, res.tex_rel, stillWanted);
            }
          }
          if (!stillWanted() || (currentTex?.tex_rel || currentTex?.tex) !== res.tex_rel) return;
          jumpToTexLine(res.line, res.line, zhId, true);
          syncCursorToTexSpan();
          if (!zhId && activeTexItemId && itemById[activeTexItemId]) {
            jumpToZhItem(activeTexItemId, true);
          }
          const finalId = zhId || activeTexItemId;
          const sentNote = sentHit ? ` · 第 ${sentHit.enIdx + 1} 句` : '';
          showToast(`SyncTeX ← ${res.tex_rel}:L${res.line}${finalId ? ` (${finalId}${sentNote})` : ''}`);
          return;
        }
      } catch (_) {}
      if (!stillWanted()) return;
      // Fallback to companion paragraph/sentence anchor on double-click when .synctex.gz is not yet built
      if (zhId && itemById[zhId]) {
        await setRightPaneMode('tex', zhId, true);
        if (sentHit) {
          activeSent = {
            itemId: sentHit.itemId,
            zhIndices: sentHit.zhIndices || [],
            enIndices: [sentHit.enIdx],
          };
          renderPdfHoverOverlays();
          requestAnimationFrame(() => updateZhSentenceClasses());
        }
        showToast(`已对齐 ${zhId}${sentHit ? ` 第 ${sentHit.enIdx + 1} 句` : ''}（编译一次后可启用 SyncTeX 精确行反跳）`);
      } else {
        showToast('尚未生成 .synctex.gz，请点击右侧「保存并编译」以开启双击 PDF 精确反跳源码');
      }
    }

    // ---- Phase 1: Built-In Git / GitHub Sync Panel ----
    async function callGitApi(action, message = null) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_git_sync',
          {
            action,
            message: message || undefined,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          8,
        );
      }
      if (action === 'status' || action === 'diff') {
        const qs = `action=${encodeURIComponent(action)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
        const res = await fetch(`/api/git?${qs}`, { cache: 'no-store' });
        return await res.json();
      }
      const res = await fetch('/api/git', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, action, message }),
      });
      return await res.json();
    }

    function renderGitPopover(st) {
      gitStateData = st;
      if (gitMenuBtn) {
        if (st && st.is_repo && st.branch) {
          const chCnt = Array.isArray(st.changes) ? st.changes.length : 0;
          const badge = chCnt > 0 ? ` •${chCnt}` : '';
          const shortBr = st.branch.length > 13 ? st.branch.slice(0, 12) + '…' : st.branch;
          gitMenuBtn.textContent = `⎇ ${shortBr}${badge}`;
          gitMenuBtn.title = `本地 Git / GitHub 协作同步（分支：${st.branch}${chCnt > 0 ? `，${chCnt} 项待提交改动` : ''}）`;
          gitMenuBtn.classList.toggle('active', chCnt > 0 || (st.ahead || 0) > 0 || (st.behind || 0) > 0);
        } else {
          gitMenuBtn.textContent = '⎇ Git';
          gitMenuBtn.title = '本地 Git / GitHub 协作同步（拉取、Diff 预览、一键提交推送）';
          gitMenuBtn.classList.remove('active');
        }
      }
      if (!gitBranchBadge || !gitChangesList || !gitCommitsList) return;
      if (!st || !st.is_repo) {
        gitBranchBadge.textContent = '⎇ 未初始化 Git 仓库';
        if (gitAbPill) gitAbPill.style.display = 'none';
        if (gitStatusNote) gitStatusNote.textContent = st?.error || '当前论文目录尚未关联 Git 仓库。';
        gitChangesList.textContent = '';
        gitCommitsList.textContent = '';
        if (gitPullBtn) gitPullBtn.disabled = true;
        if (gitDiffBtn) gitDiffBtn.disabled = true;
        if (gitPushBtn) gitPushBtn.disabled = true;
        return;
      }
      if (gitPullBtn) gitPullBtn.disabled = gitBusy;
      if (gitDiffBtn) gitDiffBtn.disabled = gitBusy;
      if (gitPushBtn) gitPushBtn.disabled = gitBusy;
      gitBranchBadge.textContent = `⎇ ${st.branch || 'HEAD'}`;
      if (gitAbPill) {
        const ab = [];
        if (st.ahead > 0) ab.push(`↑${st.ahead}`);
        if (st.behind > 0) ab.push(`↓${st.behind}`);
        gitAbPill.textContent = ab.join(' ');
        gitAbPill.style.display = ab.length ? 'inline-block' : 'none';
      }
      if (gitStatusNote) {
        gitStatusNote.textContent = st.remote_url ? `远端：${st.remote_url}` : '本地仓库（未配置远端 origin）';
      }

      gitChangesList.textContent = '';
      const changes = Array.isArray(st.changes) ? st.changes : [];
      if (!changes.length) {
        const cleanEl = document.createElement('div');
        cleanEl.className = 'muted';
        cleanEl.textContent = '✅ 工作区干净，无待提交改动';
        gitChangesList.appendChild(cleanEl);
      } else {
        changes.forEach(ch => {
          const row = document.createElement('div');
          row.className = 'git-change-row';
          const tag = document.createElement('span');
          tag.className = 'git-st-tag';
          tag.textContent = ch.status || 'M';
          const pEl = document.createElement('span');
          pEl.textContent = ch.path || '';
          pEl.style.overflow = 'hidden';
          pEl.style.textOverflow = 'ellipsis';
          pEl.style.whiteSpace = 'nowrap';
          row.appendChild(tag);
          row.appendChild(pEl);
          gitChangesList.appendChild(row);
        });
      }

      gitCommitsList.textContent = '';
      const commits = Array.isArray(st.commits) ? st.commits : (Array.isArray(st.recent_commits) ? st.recent_commits : []);
      if (commits.length) {
        const title = document.createElement('div');
        title.className = 'muted';
        title.style.fontSize = '10px';
        title.textContent = '最近提交';
        gitCommitsList.appendChild(title);
        commits.slice(0, 6).forEach(c => {
          const row = document.createElement('div');
          row.className = 'git-commit-row';
          const sha = document.createElement('span');
          sha.className = 'git-commit-sha';
          sha.textContent = c.hash || '';
          const sub = document.createElement('span');
          sub.className = 'git-commit-sub';
          sub.textContent = c.subject || '';
          const dt = c.date || c.when || '';
          sub.title = `${c.hash} ${c.subject} (${dt})`;
          const wh = document.createElement('span');
          wh.textContent = dt;
          wh.style.flexShrink = '0';
          row.appendChild(sha);
          row.appendChild(sub);
          row.appendChild(wh);
          gitCommitsList.appendChild(row);
        });
      }
    }

    async function loadGitStatus(silent = false) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        const res = await callGitApi('status');
        renderGitPopover(res);
      } catch (e) {
        if (!silent) showToast('读取 Git 状态失败: ' + (e?.message || e));
      }
    }

    async function runGitDiff() {
      if (!gitDiffBox || gitBusy) return;
      if (gitDiffBox.classList.contains('open')) {
        gitDiffBox.classList.remove('open');
        return;
      }
      gitBusy = true;
      try {
        const res = await callGitApi('diff');
        const txt = (res && res.diff) ? res.diff : '（当前工作区无已跟踪文件改动 Diff）';
        gitDiffBox.textContent = '';
        const frag = document.createDocumentFragment();
        txt.split('\n').forEach((ln, idx, arr) => {
          const sp = document.createElement('span');
          if (ln.startsWith('+') && !ln.startsWith('+++')) sp.className = 'git-diff-add';
          else if (ln.startsWith('-') && !ln.startsWith('---')) sp.className = 'git-diff-del';
          else if (ln.startsWith('@@') || ln.startsWith('diff --git')) sp.className = 'git-diff-hunk';
          sp.textContent = ln + (idx < arr.length - 1 ? '\n' : '');
          frag.appendChild(sp);
        });
        gitDiffBox.appendChild(frag);
        gitDiffBox.classList.add('open');
      } catch (e) {
        showToast('获取 Diff 失败: ' + (e?.message || e));
      } finally {
        gitBusy = false;
      }
    }

    async function runGitPull() {
      if (gitBusy) return;
      gitBusy = true;
      if (gitPullBtn) gitPullBtn.textContent = '⏳ 拉取中...';
      try {
        const res = await callGitApi('pull');
        renderGitPopover(res);
        if (res && res.ok) {
          showToast('✅ Git Pull 完成，正在同步本地文件...');
          await Promise.all([loadMeta(true, false), loadZh(false), loadProjectFiles(false)]);
          if (isTexPaneVisible() && !texDirty) await loadTex(true, false);
        } else {
          showToast('Git Pull 失败: ' + (res?.error || '请检查冲突或网络'));
        }
      } catch (e) {
        showToast('Git Pull 异常: ' + (e?.message || e));
      } finally {
        gitBusy = false;
        if (gitPullBtn) gitPullBtn.textContent = '⬇ Pull 拉取';
        if (gitStateData) renderGitPopover(gitStateData);
      }
    }

    async function runGitPush() {
      if (gitBusy) return;
      if (texDirty) {
        const savedOk = await saveTexContent(false);
        if (!savedOk) return;
      }
      const msg = (gitCommitMsg?.value || '').trim() || 'Update manuscript via Chengmen Paper Viewer';
      gitBusy = true;
      if (gitPushBtn) gitPushBtn.textContent = '⏳ 推送中...';
      try {
        const res = await callGitApi('push', msg);
        renderGitPopover(res);
        if (res && res.ok) {
          if (gitCommitMsg) gitCommitMsg.value = '';
          if (gitDiffBox) gitDiffBox.classList.remove('open');
          showToast(res.committed ? `✅ 已提交并推送至 ${res.branch || '远端'}` : `✅ 已推送至 ${res.branch || '远端'}`);
        } else {
          showToast('Git 推送失败: ' + (res?.error || '请检查远端权限或先 Pull'));
        }
      } catch (e) {
        showToast('Git 推送异常: ' + (e?.message || e));
      } finally {
        gitBusy = false;
        if (gitPushBtn) gitPushBtn.textContent = '⬆ 推送';
        if (gitStateData) renderGitPopover(gitStateData);
      }
    }


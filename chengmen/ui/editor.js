    function updateTexStatusHeader() {
      if (texDirtyPill) {
        texDirtyPill.style.display = texDirty ? 'inline-block' : 'none';
      }
      if (texTriDirtyPill) {
        texTriDirtyPill.style.display = texDirty ? 'inline-block' : 'none';
      }
      const collabReadOnly = Boolean(typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit());
      if (texSaveBtn) {
        texSaveBtn.classList.toggle('is-dirty', texDirty);
        texSaveBtn.textContent = texSaving ? '保存中...' : (texConflictPending ? '⚠ 确认覆盖' : (texDirty ? '💾 保存*' : '💾 保存'));
        texSaveBtn.disabled = collabReadOnly || texSaving;
      }
      if (texCompileBtn) {
        texCompileBtn.textContent = texCompiling ? '⏳ 编译中...' : '⚡ 保存并编译';
        texCompileBtn.disabled = collabReadOnly || texCompiling;
      }
      const texStatusText = !currentTex
        ? (texInFlight ? '读取源码中...' : '源码未加载')
        : (!currentTex.available
          ? '未找到 .tex'
          : `${currentTex.tex_rel || currentTex.tex || '.tex'} · ${texDirty ? '未保存' : ('已存 ' + (currentTex.mtime_str || '--:--:--'))}`);
      if (texTriUpdatedAt) {
        texTriUpdatedAt.textContent = texStatusText;
      }
      if (rightPaneMode === 'tex' && zhUpdatedAt) {
        zhUpdatedAt.textContent = texStatusText;
      } else if (isZhPaneVisible() && zhUpdatedAt && currentZh) {
        zhUpdatedAt.textContent = currentZh.available ? `同步 ${currentZh.mtime_str}` : (currentZh.error ? 'JSON 异常' : '未挂载对照');
      }
    }

    function applyLayoutState(persist = true) {
      const isBoth = (rightPaneMode === 'both');
      const isTexSolo = (rightPaneMode === 'tex');
      const isComments = (rightPaneMode === 'comments');
      const isHistory = (rightPaneMode === 'history');
      const showTex = zhVisible && (isTexSolo || isBoth);
      const showZh = zhVisible && (rightPaneMode === 'zh' || isBoth);
      const showComments = zhVisible && isComments;
      const showHistory = zhVisible && isHistory;
      const wasTri = splitContainer.classList.contains('tri-col');

      if (isBoth && zhVisible) {
        if (texControlsRow && texPaneHeader && texControlsRow.parentElement !== texPaneHeader) {
          texPaneHeader.appendChild(texControlsRow);
        }
        if (texViewWrap && texPaneHost && texViewWrap.parentElement !== texPaneHost) {
          texPaneHost.appendChild(texViewWrap);
        }
        if (texPaneHost) texPaneHost.classList.remove('hidden');
        if (splitterTex) splitterTex.classList.remove('hidden');
        splitContainer.classList.add('tri-col');
        if (texPaneHost) texPaneHost.style.flex = `0 0 ${triWidths[0].toFixed(1)}%`;
        zhPane.style.flex = `0 0 ${triWidths[1].toFixed(1)}%`;
        viewer.style.flex = `1 1 ${triWidths[2].toFixed(1)}%`;
      } else {
        if (texControlsRow && zhPaneHeader && texControlsRow.parentElement !== zhPaneHeader) {
          zhPaneHeader.appendChild(texControlsRow);
        }
        if (texViewWrap && texViewWrap.parentElement !== zhPane) {
          zhPane.appendChild(texViewWrap);
        }
        if (texPaneHost) texPaneHost.classList.add('hidden');
        if (splitterTex) splitterTex.classList.add('hidden');
        splitContainer.classList.remove('tri-col');
        if (wasTri) {
          zhPane.style.flex = '0 0 42%';
          viewer.style.flex = '1 1 58%';
        }
      }

      zhPane.classList.toggle('hidden', !zhVisible);
      splitter.classList.toggle('hidden', !zhVisible);
      zhToggleBtn.classList.toggle('active', zhVisible && rightPaneMode === 'zh');
      if (texToggleBtn) texToggleBtn.classList.toggle('active', zhVisible && isTexSolo);
      if (triColBtn) triColBtn.classList.toggle('active', zhVisible && isBoth);
      if (paneTabZhBtn) paneTabZhBtn.classList.toggle('active', rightPaneMode === 'zh');
      if (paneTabTexBtn) paneTabTexBtn.classList.toggle('active', isTexSolo);
      if (paneTabBothBtn) paneTabBothBtn.classList.toggle('active', isBoth);
      if (paneTabCommentsBtn) paneTabCommentsBtn.classList.toggle('active', isComments);
      if (paneTabHistoryBtn) paneTabHistoryBtn.classList.toggle('active', isHistory);
      if (zhControlsRow) zhControlsRow.classList.toggle('hidden', !showZh);
      if (texControlsRow) texControlsRow.classList.toggle('open', showTex);
      if (zhList) zhList.classList.toggle('hidden', !showZh);
      if (zhTipBar) zhTipBar.classList.toggle('hidden', !showZh);
      if (texViewWrap) texViewWrap.classList.toggle('open', showTex);
      if (commentsViewWrap) commentsViewWrap.classList.toggle('open', showComments);
      if (historyViewWrap) historyViewWrap.classList.toggle('open', showHistory);
      if (texWrapBtn) texWrapBtn.classList.toggle('active', texWrap);
      if (texSyntaxBtn) texSyntaxBtn.classList.toggle('active', texSyntaxOn);
      if (texTreeToggleBtn) texTreeToggleBtn.classList.toggle('active', texTreeVisible);
      if (texFileTree) texFileTree.classList.toggle('collapsed', !texTreeVisible);
      if (texEngineSelect && ['auto', 'pdflatex', 'xelatex', 'lualatex'].includes(texEngine)) {
        texEngineSelect.value = texEngine;
      }
      if (texTextarea) texTextarea.classList.toggle('nowrap', !texWrap);
      if (texHighlight) texHighlight.classList.toggle('nowrap', !texWrap);
      updateTexStatusHeader();

      splitContainer.classList.toggle('dir-row', isBoth || splitDir === 'row');
      splitContainer.classList.toggle('dir-col', !isBoth && splitDir === 'col');
      splitDirBtn.textContent = splitDir === 'row' ? '左右分栏' : '上下分栏';
      splitDirBtn.style.display = (zhVisible && !isBoth) ? 'inline-flex' : 'none';
      if (typeof updateBatchReviewUi === 'function') updateBatchReviewUi();

      if (persist) {
        safeStorageSet('paper_zh_visible', zhVisible ? '1' : '0');
        safeStorageSet('paper_right_mode', rightPaneMode);
        safeStorageSet('paper_tex_wrap', texWrap ? '1' : '0');
        safeStorageSet('paper_tex_syntax', texSyntaxOn ? '1' : '0');
        safeStorageSet('paper_tex_tree', texTreeVisible ? '1' : '0');
        safeStorageSet('paper_tex_engine', texEngine);
        safeStorageSet('paper_split_dir', splitDir);
        scheduleSaveUiState();
      }
      requestAnimationFrame(() => {
        if (!flushPendingViewportRestore() && zoomMode === 'fit') {
          applyZoom({ preserveScroll: true, skipIfHidden: true });
        }
        if (showTex) {
          if (!currentTex && !texInFlight && (currentPdfPath || currentFile || !IS_MCP_APP)) {
            loadTex(false, false);
          } else {
            scheduleRenderTexGutter(0);
            scheduleRenderTexHighlight(0);
          }
          if (!projectFilesData && (currentPdfPath || currentFile || !IS_MCP_APP)) {
            loadProjectFiles(false);
          }
        }
        if (showComments && (currentPdfPath || currentFile || !IS_MCP_APP)) {
          loadComments(false);
        }
        if (showHistory && (currentPdfPath || currentFile || !IS_MCP_APP)) {
          loadHistoryTimeline(false);
        }
      });
    }

    async function setRightPaneMode(mode, targetItemId = null, focusEditor = false) {
      let nextMode = ['both', 'tex', 'comments', 'history'].includes(mode) ? mode : 'zh';
      if (nextMode === 'tex' && rightPaneMode === 'both' && targetItemId) {
        nextMode = 'both';
      }
      if (nextMode === 'zh' || nextMode === 'tex') {
        lastTwoColMode = nextMode;
      } else if (nextMode === 'both' && rightPaneMode !== 'both') {
        if (window.innerWidth < 1480 && texTreeVisible) {
          texTreeVisible = false;
        }
      }
      rightPaneMode = nextMode;
      zhVisible = true;
      applyLayoutState(true);
      if (nextMode === 'tex' || nextMode === 'both') {
        if (!currentTex || !currentTex.available) {
          await loadTex(false, false);
        }
        if (!projectFilesData) {
          loadProjectFiles(false);
        }
        const jumpId = targetItemId || selectedZhId;
        if (jumpId) {
          if (nextMode === 'both' && itemById[jumpId]) {
            jumpToZhItem(jumpId, true);
          }
          await jumpToTexItem(jumpId, focusEditor);
        } else {
          renderTexGutter();
          renderTexHighlight();
          if (focusEditor && texTextarea) texTextarea.focus();
        }
      } else if (nextMode === 'comments') {
        if (typeof syncCommentDraftTargetFromActive === 'function') syncCommentDraftTargetFromActive(false);
        await loadComments(false);
      } else if (nextMode === 'history') {
        await loadHistoryTimeline(false);
      } else if (targetItemId && itemById[targetItemId]) {
        jumpToZhItem(targetItemId, true);
      }
    }

    function parseLineRangeFallback(linesStr) {
      if (!linesStr || typeof linesStr !== 'string') return null;
      const tail = linesStr.includes(':') ? linesStr.split(':').pop() : linesStr;
      const m = tail.match(/L?(\d+)(?:\s*[-–—]\s*L?(\d+))?/i);
      if (!m) return null;
      const s = Number(m[1]);
      const e = m[2] ? Number(m[2]) : s;
      if (!Number.isFinite(s) || s < 1) return null;
      return [s, Math.max(s, e)];
    }

    function getSpanForItem(itemId, onlyCurrentFile = true) {
      if (!itemId) return null;
      if (currentTex && currentTex.spans && Array.isArray(currentTex.spans[itemId])) {
        const [s, e] = currentTex.spans[itemId];
        if (s >= 1) return [s, Math.max(s, e || s)];
      }
      if (!onlyCurrentFile && currentTex && currentTex.item_files && currentTex.item_files[itemId]) {
        const sp = currentTex.item_files[itemId].span;
        if (Array.isArray(sp) && sp[0] >= 1) return [sp[0], Math.max(sp[0], sp[1] || sp[0])];
      }
      if (currentTex && Array.isArray(currentTex.tex_files) && currentTex.tex_files.length > 1) {
        return null;
      }
      const it = itemById[itemId];
      if (it && it.lines) {
        return parseLineRangeFallback(it.lines);
      }
      return null;
    }

    function rebuildTexFileDropdown() {
      if (!texFileSelect) return;
      const files = (currentTex && Array.isArray(currentTex.tex_files)) ? currentTex.tex_files : [];
      if (files.length <= 1) {
        texFileSelect.style.display = 'none';
        texFileSelect.innerHTML = '';
        return;
      }
      texFileSelect.style.display = 'inline-block';
      texFileSelect.innerHTML = '';
      const activeRel = currentTex.tex_rel || currentTex.tex || '';
      files.forEach(tf => {
        const opt = document.createElement('option');
        opt.value = tf.rel;
        const lockMark = tf.locked_count > 0 ? '🔒 ' : '';
        const roleTag = tf.is_root ? '主入口' : `${tf.lines}行`;
        opt.textContent = `${lockMark}${tf.rel} (${roleTag})`;
        if (tf.rel === activeRel) opt.selected = true;
        texFileSelect.appendChild(opt);
      });
    }

    function rebuildTexJumpDropdown() {
      if (!texJumpSelect) return;
      const prevVal = texJumpSelect.value;
      texJumpSelect.innerHTML = '';
      const defOpt = document.createElement('option');
      defOpt.value = '';
      defOpt.textContent = '跳至段落...';
      texJumpSelect.appendChild(defOpt);
      const isMulti = Boolean(currentTex && Array.isArray(currentTex.tex_files) && currentTex.tex_files.length > 1);
      const items = (currentZh && Array.isArray(currentZh.items)) ? currentZh.items : [];
      items.forEach(it => {
        const fInfo = currentTex && currentTex.item_files ? currentTex.item_files[it.id] : null;
        const sp = fInfo ? fInfo.span : getSpanForItem(it.id, false);
        const opt = document.createElement('option');
        opt.value = it.id;
        const relShort = (isMulti && fInfo && fInfo.rel) ? `${fInfo.rel.replace(/\.tex$/i, '')}:` : '';
        const lnTag = sp ? `${relShort}L${sp[0]}-${sp[1]}` : (`P${it.page}`);
        const ttl = (it.title || it.section || '').slice(0, 20);
        opt.textContent = `${it.id} (${lnTag})${ttl ? ' · ' + ttl : ''}`;
        texJumpSelect.appendChild(opt);
      });
      if (activeTexItemId && items.some(x => x.id === activeTexItemId)) {
        texJumpSelect.value = activeTexItemId;
      } else if (prevVal && items.some(x => x.id === prevVal)) {
        texJumpSelect.value = prevVal;
      }
    }

    function findMatchingBracketInfo(text, pos) {
      if (!text || pos < 0 || pos > text.length) return null;
      const openMap = { '{': '}', '[': ']', '(': ')' };
      const closeMap = { '}': '{', ']': '[', ')': '(' };
      let idx = -1;
      if (pos > 0 && (openMap[text[pos - 1]] || closeMap[text[pos - 1]])) {
        idx = pos - 1;
      } else if (pos < text.length && (openMap[text[pos]] || closeMap[text[pos]])) {
        idx = pos;
      }
      if (idx === -1) return null;
      // Ignore escaped brackets like \{ or \}
      let bs = 0;
      for (let k = idx - 1; k >= 0 && text[k] === '\\'; k--) bs++;
      if (bs % 2 === 1) return null;

      const ch = text[idx];
      const maxScan = 5000;
      if (openMap[ch]) {
        const target = openMap[ch];
        let depth = 0;
        const limit = Math.min(text.length, idx + maxScan);
        for (let i = idx; i < limit; i++) {
          if (text[i] === '\\') { i++; continue; }
          if (text[i] === ch) depth++;
          else if (text[i] === target) {
            depth--;
            if (depth === 0) {
              const ln = text.slice(0, i).split('\n').length;
              return { matched: true, ch, target, line: ln };
            }
          }
        }
        return { matched: false, ch, target };
      }
      const target = closeMap[ch];
      let depth = 0;
      const limit = Math.max(0, idx - maxScan);
      for (let i = idx; i >= limit; i--) {
        let b2 = 0;
        for (let k = i - 1; k >= 0 && text[k] === '\\'; k--) b2++;
        if (b2 % 2 === 1) continue;
        if (text[i] === ch) depth++;
        else if (text[i] === target) {
          depth--;
          if (depth === 0) {
            const ln = text.slice(0, i).split('\n').length;
            return { matched: true, ch, target, line: ln };
          }
        }
      }
      return { matched: false, ch, target };
    }

    function updateTexSpanBanner(cursorLine = null) {
      if (!texSpanInfo) return;
      if (!currentTex || !currentTex.available) {
        texSpanInfo.textContent = currentTex?.error || '未找到对应的 .tex 源码文件';
        return;
      }
      const id = activeTexItemId;
      const it = id ? itemById[id] : null;
      const rng = activeTexRange;
      const fileTag = currentTex.tex_rel || currentTex.tex || '.tex';
      const effLine = cursorLine || activeTexCursorLine || 1;
      const lnPart = `${fileTag} · L${effLine} · `;
      let bracketNote = '';
      if (texTextarea) {
        const bInfo = findMatchingBracketInfo(texTextarea.value || '', texTextarea.selectionStart || 0);
        if (bInfo) {
          bracketNote = bInfo.matched ? ` · 匹配 ${bInfo.target} (L${bInfo.line})` : ` · ⚠ 未闭合 ${bInfo.ch}`;
        }
      }
      if (it && rng) {
        texSpanInfo.textContent = `${lnPart}${it.id} (L${rng[0]}–${rng[1]}) · ${it.section || ''} ${it.title || ''}${bracketNote}`;
        if (lockedSet.has(it.id)) {
          const tag = document.createElement('span');
          tag.className = 'span-lock-tag';
          tag.textContent = '🔒 Agent已锁（人工可直接改，保存自动同步锁行号）';
          texSpanInfo.appendChild(tag);
        }
      } else if (rng) {
        texSpanInfo.textContent = `${lnPart}定位范围 L${rng[0]}–${rng[1]}（共 ${currentTex.line_count || 0} 行）${bracketNote}`;
      } else {
        texSpanInfo.textContent = `${lnPart}共 ${(texTextarea?.value || '').split('\n').length} 行${bracketNote || ' · 双击左侧 PDF 可 SyncTeX 反跳'}`;
      }
    }

    function scheduleRenderTexGutter(delayMs = 90) {
      if (texGutterTimer) clearTimeout(texGutterTimer);
      if (delayMs <= 0) {
        renderTexGutter();
        return;
      }
      texGutterTimer = setTimeout(() => {
        texGutterTimer = null;
        renderTexGutter();
      }, delayMs);
    }

    function appendHlSpan(parent, cls, text) {
      if (!text) return;
      if (!cls) {
        parent.appendChild(document.createTextNode(text));
        return;
      }
      const sp = document.createElement('span');
      sp.className = cls;
      sp.textContent = text;
      parent.appendChild(sp);
    }

    function tokenizeBibLineInto(row, line) {
      const mEntry = line.match(/^(\s*@[a-zA-Z]+)(\{)([^,\s}]*)(.*)$/);
      if (mEntry) {
        appendHlSpan(row, 'hl-sec', mEntry[1]);
        appendHlSpan(row, 'hl-brace', mEntry[2]);
        appendHlSpan(row, 'hl-ref', mEntry[3]);
        appendHlSpan(row, '', mEntry[4]);
        return;
      }
      const mField = line.match(/^(\s*)([a-zA-Z_][a-zA-Z0-9_-]*)(\s*=\s*)(.*)$/);
      if (mField) {
        appendHlSpan(row, '', mField[1]);
        appendHlSpan(row, 'hl-cmd', mField[2]);
        appendHlSpan(row, '', mField[3]);
        appendHlSpan(row, '', mField[4]);
        return;
      }
      if (line.trimStart().startsWith('%')) {
        appendHlSpan(row, 'hl-comment', line);
        return;
      }
      appendHlSpan(row, '', line || ' ');
    }

    const _TEX_SEC_CMDS = new Set([
      'part', 'chapter', 'section', 'subsection', 'subsubsection', 'paragraph', 'subparagraph',
      'title', 'author', 'maketitle', 'appendix', 'documentclass', 'usepackage',
    ]);
    const _TEX_REF_CMDS = new Set([
      'cite', 'citep', 'citet', 'citealt', 'citealp', 'citeauthor', 'citeyear', 'nocite',
      'ref', 'cref', 'Cref', 'eqref', 'autoref', 'pageref', 'label', 'input', 'include',
      'includegraphics', 'bibliography', 'bibliographystyle', 'url', 'href',
    ]);

    function tokenizeTexLineInto(row, line, isBib) {
      if (!line) {
        row.appendChild(document.createTextNode('\u200b'));
        return;
      }
      if (isBib) {
        tokenizeBibLineInto(row, line);
        return;
      }
      const n = line.length;
      let i = 0;
      let plainStart = 0;
      const flushPlain = (end) => {
        if (end > plainStart) {
          row.appendChild(document.createTextNode(line.slice(plainStart, end)));
        }
      };
      while (i < n) {
        const ch = line[i];
        if (ch === '%') {
          flushPlain(i);
          appendHlSpan(row, 'hl-comment', line.slice(i));
          plainStart = n;
          break;
        }
        if (ch === '$') {
          flushPlain(i);
          const isDbl = (i + 1 < n && line[i + 1] === '$');
          const delimLen = isDbl ? 2 : 1;
          let j = i + delimLen;
          while (j < n) {
            if (line[j] === '\\') { j += 2; continue; }
            if (isDbl && line[j] === '$' && j + 1 < n && line[j + 1] === '$') { j += 2; break; }
            if (!isDbl && line[j] === '$') { j += 1; break; }
            j++;
          }
          appendHlSpan(row, 'hl-math', line.slice(i, j));
          i = j;
          plainStart = i;
          continue;
        }
        if (ch === '\\') {
          flushPlain(i);
          if (i + 1 < n && /[a-zA-Z@]/.test(line[i + 1])) {
            let j = i + 1;
            while (j < n && /[a-zA-Z@]/.test(line[j])) j++;
            if (j < n && line[j] === '*') j++;
            const cmdRaw = line.slice(i, j);
            const cmdBase = cmdRaw.slice(1).replace(/\*$/, '');
            if (cmdBase === 'begin' || cmdBase === 'end') {
              let endEnv = j;
              if (j < n && line[j] === '{') {
                const closeIdx = line.indexOf('}', j + 1);
                if (closeIdx !== -1) endEnv = closeIdx + 1;
              }
              appendHlSpan(row, 'hl-env', line.slice(i, endEnv));
              i = endEnv;
            } else if (_TEX_SEC_CMDS.has(cmdBase)) {
              appendHlSpan(row, 'hl-sec', cmdRaw);
              i = j;
            } else if (_TEX_REF_CMDS.has(cmdBase)) {
              appendHlSpan(row, 'hl-ref', cmdRaw);
              i = j;
            } else {
              appendHlSpan(row, 'hl-cmd', cmdRaw);
              i = j;
            }
          } else {
            const step = Math.min(n, i + 2);
            appendHlSpan(row, 'hl-cmd', line.slice(i, step));
            i = step;
          }
          plainStart = i;
          continue;
        }
        if (ch === '{' || ch === '}' || ch === '[' || ch === ']') {
          flushPlain(i);
          appendHlSpan(row, 'hl-brace', ch);
          i++;
          plainStart = i;
          continue;
        }
        i++;
      }
      flushPlain(n);
    }

    function syncTexHighlightScroll() {
      if (!texHighlight || !texTextarea) return;
      texHighlight.scrollTop = texTextarea.scrollTop;
      texHighlight.scrollLeft = texTextarea.scrollLeft;
    }

    function updateActiveHighlightLine(curLine) {
      activeTexCursorLine = Math.max(1, curLine || 1);
      if (!texHighlight) return;
      const children = texHighlight.children;
      for (let i = 0; i < children.length; i++) {
        children[i].classList.toggle('is-active-line', (i + 1) === activeTexCursorLine);
      }
    }

    function renderTexHighlight() {
      if (!texHighlight || !texEditorStage || !texTextarea) return;
      if (!isTexPaneVisible()) return;
      const val = texTextarea.value || '';
      const plainFallback = !texSyntaxOn || !currentTex || !currentTex.available || val.length > 140000;
      texEditorStage.classList.toggle('plain-mode', plainFallback);
      if (plainFallback) {
        texHighlight.textContent = '';
        return;
      }
      const cw = Math.max(40, texTextarea.clientWidth || 0);
      const ch = Math.max(40, texTextarea.clientHeight || 0);
      const sbH = Math.max(0, (texTextarea.offsetHeight || 0) - ch);
      texHighlight.style.width = `${cw}px`;
      texHighlight.style.height = `${ch}px`;
      texHighlight.style.minWidth = '';
      texHighlight.style.paddingBottom = `${28 + sbH}px`;
      if (texGutter) texGutter.style.paddingBottom = `${28 + sbH}px`;
      const relLower = String(currentTex.tex_rel || currentTex.tex || '').toLowerCase();
      const isBib = relLower.endsWith('.bib');
      const authorLineMap = authorEditsState.enabled ? getAuthorLineMapForFile(currentTex.tex_rel || currentTex.tex || '').map : null;
      const lines = val.split('\n');
      const frag = document.createDocumentFragment();
      for (let idx = 0; idx < lines.length; idx++) {
        const lnNo = idx + 1;
        const row = document.createElement('div');
        let cls = 'tex-hl-line';
        if (lnNo === activeTexCursorLine) cls += ' is-active-line';
        if (currentTexErrorLines.has(lnNo)) cls += ' is-err-line';
        const aEnt = authorLineMap && authorLineMap[String(lnNo)];
        if (aEnt && aEnt.color) {
          cls += ' has-author';
          row.style.setProperty('--author-bg', hexToRgba(aEnt.color, 0.12));
        }
        row.className = cls;
        tokenizeTexLineInto(row, lines[idx], isBib);
        frag.appendChild(row);
      }
      texHighlight.textContent = '';
      texHighlight.appendChild(frag);
      syncTexHighlightScroll();
    }

    function scheduleRenderTexHighlight(delayMs = 25) {
      if (texHighlightTimer) clearTimeout(texHighlightTimer);
      if (delayMs <= 0) {
        renderTexHighlight();
        return;
      }
      texHighlightTimer = setTimeout(() => {
        texHighlightTimer = null;
        renderTexHighlight();
      }, delayMs);
    }

    function renderTexGutter() {
      if (!texGutter || !texTextarea) return;
      if (!isTexPaneVisible()) return;
      const val = texTextarea.value || '';
      const lines = val.split('\n');
      const nLines = Math.max(1, lines.length);

      const lockedLines = new Set();
      if (currentTex && currentTex.spans && lockedSet.size > 0) {
        lockedSet.forEach(cid => {
          const sp = currentTex.spans[cid];
          if (Array.isArray(sp) && sp.length >= 2) {
            for (let k = sp[0]; k <= sp[1]; k++) lockedLines.add(k);
          }
        });
      }
      const spanS = activeTexRange ? activeTexRange[0] : -1;
      const spanE = activeTexRange ? activeTexRange[1] : -1;

      let heights = null;
      if (texWrap && texMirror && texTextarea.clientWidth > 40) {
        texMirror.style.width = `${texTextarea.clientWidth}px`;
        const mFrag = document.createDocumentFragment();
        for (let i = 0; i < nLines; i++) {
          const row = document.createElement('div');
          row.className = 'tex-mirror-ln';
          row.textContent = lines[i] || ' ';
          mFrag.appendChild(row);
        }
        texMirror.textContent = '';
        texMirror.appendChild(mFrag);
        const mChildren = texMirror.children;
        heights = new Array(nLines);
        for (let i = 0; i < nLines; i++) {
          heights[i] = mChildren[i] ? Math.max(20, mChildren[i].offsetHeight) : 20;
        }
      }

      const authorLineMap = authorEditsState.enabled ? getAuthorLineMapForFile((currentTex && (currentTex.tex_rel || currentTex.tex)) || '').map : null;
      const gFrag = document.createDocumentFragment();
      for (let i = 1; i <= nLines; i++) {
        const div = document.createElement('div');
        let cls = 'tex-gutter-ln';
        if (currentTexErrorLines.has(i)) cls += ' is-err-line';
        else if (i >= spanS && i <= spanE) cls += ' is-span-line';
        else if (lockedLines.has(i)) cls += ' is-locked-line';
        const aEnt = authorLineMap && authorLineMap[String(i)];
        if (aEnt && aEnt.color) {
          cls += ' has-author';
          div.style.setProperty('--author-col', aEnt.color);
          div.style.setProperty('--author-bg', hexToRgba(aEnt.color, 0.14));
        }
        div.className = cls;
        div.dataset.line = String(i);
        div.title = aEnt && aEnt.user
          ? `● ${aEnt.user} 修改了第 ${i} 行（双击 SyncTeX 正向跳转 PDF）`
          : `双击第 ${i} 行 SyncTeX 正向跳转 PDF`;
        if (heights) {
          div.style.height = `${heights[i - 1]}px`;
        }
        div.textContent = String(i);
        gFrag.appendChild(div);
      }
      const sbH = Math.max(0, (texTextarea.offsetHeight || 0) - (texTextarea.clientHeight || 0));
      texGutter.style.paddingBottom = `${28 + sbH}px`;
      texGutter.textContent = '';
      texGutter.appendChild(gFrag);
      texGutter.scrollTop = texTextarea.scrollTop;
    }

    function getLineCharOffsets(text, startLine, endLine) {
      const lines = text.split('\n');
      const total = lines.length;
      const sLn = Math.max(1, Math.min(total, Number(startLine) || 1));
      const eLn = Math.max(sLn, Math.min(total, Number(endLine) || sLn));
      let charStart = 0;
      for (let i = 0; i < sLn - 1; i++) {
        charStart += lines[i].length + 1;
      }
      let charEnd = charStart;
      for (let i = sLn - 1; i < eLn; i++) {
        charEnd += lines[i].length + (i < eLn - 1 ? 1 : 0);
      }
      return { sLn, eLn, charStart, charEnd };
    }

    function jumpToTexLine(startLine, endLine = startLine, itemId = null, focusEditor = false) {
      if (!texTextarea || !currentTex || !currentTex.available) return;
      const val = texTextarea.value || '';
      const { sLn, eLn, charStart } = getLineCharOffsets(val, startLine, endLine);
      activeTexItemId = itemId;
      activeTexRange = [sLn, eLn];
      activeTexCursorLine = sLn;
      if (texJumpSelect) {
        texJumpSelect.value = (itemId && itemById[itemId]) ? itemId : '';
      }
      renderTexGutter();
      updateActiveHighlightLine(sLn);
      updateTexSpanBanner(sLn);

      const gRow = texGutter.children[sLn - 1];
      const topPx = gRow ? (gRow.offsetTop - 10) : ((sLn - 1) * 20);
      const targetScroll = Math.max(0, topPx - Math.round(texTextarea.clientHeight * 0.22));
      texTextarea.scrollTop = targetScroll;
      texGutter.scrollTop = texTextarea.scrollTop;
      syncTexHighlightScroll();

      if (focusEditor) {
        texTextarea.focus({ preventScroll: true });
        texTextarea.setSelectionRange(charStart, charStart);
      }
    }

    async function jumpToTexItem(itemId, focusEditor = false) {
      if (!itemId) return;
      selectedZhId = itemId;
      const targetInfo = currentTex && currentTex.item_files ? currentTex.item_files[itemId] : null;
      const activeRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
      if (targetInfo && targetInfo.rel && targetInfo.rel !== activeRel) {
        if (texDirty) {
          showToast(`当前 ${activeRel} 有未保存修改，请先按 Ctrl+S 保存后再跨文件跳至 ${targetInfo.rel}`);
          return;
        }
        await loadTex(false, false, targetInfo.rel, () => selectedZhId === itemId);
        if (selectedZhId !== itemId || currentTex?.tex_rel !== targetInfo.rel) return;
      }
      const sp = getSpanForItem(itemId, true);
      if (sp) {
        jumpToTexLine(sp[0], sp[1], itemId, focusEditor);
      } else {
        activeTexItemId = itemId;
        activeTexRange = null;
        updateTexSpanBanner();
        showToast(`未在当前 .tex 中定位到 ${itemId} 的精确行号，可直接在上方搜索框查找`);
      }
    }

    function syncCursorToTexSpan() {
      if (!texTextarea || !currentTex || !currentTex.available) return;
      const pos = texTextarea.selectionStart || 0;
      const curLine = texTextarea.value.slice(0, pos).split('\n').length;
      let hitId = null;
      let hitRange = null;
      if (currentTex.spans) {
        for (const [cid, rng] of Object.entries(currentTex.spans)) {
          if (Array.isArray(rng) && curLine >= rng[0] && curLine <= rng[1]) {
            if (!hitRange || (rng[1] - rng[0]) < (hitRange[1] - hitRange[0])) {
              hitId = cid;
              hitRange = [rng[0], rng[1]];
            }
          }
        }
      }
      const changedSpan = hitId !== activeTexItemId;
      activeTexItemId = hitId;
      activeTexRange = hitRange;
      if (texJumpSelect && hitId && itemById[hitId]) {
        texJumpSelect.value = hitId;
      }
      updateActiveHighlightLine(curLine);
      updateTexSpanBanner(curLine);
      if (changedSpan && texGutter) {
        const s = hitRange ? hitRange[0] : -1;
        const e = hitRange ? hitRange[1] : -1;
        for (let i = 0; i < texGutter.children.length; i++) {
          const ln = i + 1;
          texGutter.children[i].classList.toggle('is-span-line', ln >= s && ln <= e);
        }
      }
    }

    function refreshCurrentTexErrorLines() {
      currentTexErrorLines = new Set();
      const curRel = String(currentTex?.tex_rel || currentTex?.tex || '').replace(/\\/g, '/').toLowerCase();
      (lastCompileDiag.diagnostics || []).forEach(d => {
        if (!d || d.severity !== 'error' || !Number.isInteger(d.line)) return;
        const df = String(d.file || '').replace(/\\/g, '/').toLowerCase();
        if (!df || !curRel || df === curRel || curRel.endsWith('/' + df) || df.endsWith('/' + curRel)) {
          currentTexErrorLines.add(d.line);
        }
      });
    }

    function renderTexDiagnostics(errors = [], warnings = [], richDiagnostics = null, logTail = null, forceOpen = null) {
      if (!texDiagBar) return;
      let items = Array.isArray(richDiagnostics) ? richDiagnostics : null;
      if (!items) {
        items = [];
        if (Array.isArray(errors)) {
          errors.forEach(e => {
            if (typeof e === 'string') {
              items.push({ severity: 'error', category: 'latex', file: '', line: null, message: e });
            } else if (e) {
              items.push({ severity: 'error', category: 'latex', file: e.file || '', line: e.line ?? null, message: e.message || String(e) });
            }
          });
        }
        if (Array.isArray(warnings)) {
          warnings.forEach(w => {
            if (typeof w === 'string') {
              items.push({ severity: 'warning', category: 'warning', file: '', line: null, message: w });
            } else if (w) {
              items.push({ severity: 'warning', category: w.category || 'warning', file: w.file || '', line: w.line ?? null, message: w.message || String(w) });
            }
          });
        }
      }
      lastCompileDiag.diagnostics = items;
      if (typeof logTail === 'string') lastCompileDiag.logTail = logTail;
      const nErr = items.filter(d => d.severity === 'error').length;
      const nWarn = items.filter(d => d.severity !== 'error').length;
      if (forceOpen === true) lastCompileDiag.open = true;
      else if (forceOpen === false) lastCompileDiag.open = false;
      else lastCompileDiag.open = nErr > 0;
      if (nErr > 0 && lastCompileDiag.tab === 'warn') lastCompileDiag.tab = 'error';

      refreshCurrentTexErrorLines();
      if (texDiagToggleBtn) {
        const hasAny = items.length > 0 || Boolean(lastCompileDiag.logTail);
        texDiagToggleBtn.style.display = hasAny ? 'inline-flex' : 'none';
        if (nErr > 0) texDiagToggleBtn.textContent = `❌ ${nErr} 错 · ⚠ ${nWarn}`;
        else if (nWarn > 0) texDiagToggleBtn.textContent = `⚠ ${nWarn} 警告`;
        else texDiagToggleBtn.textContent = '📄 日志';
      }

      texDiagBar.textContent = '';
      texDiagBar.classList.toggle('has-errors', nErr > 0);
      if (!lastCompileDiag.open) {
        texDiagBar.classList.remove('open');
        return;
      }

      const head = document.createElement('div');
      head.className = 'tex-diag-head';
      const tabs = document.createElement('div');
      tabs.className = 'tex-diag-tabs';
      const tabDefs = [
        ['all', `全部 (${items.length})`],
        ['error', `❌ 错误 (${nErr})`],
        ['warn', `⚠ 警告 (${nWarn})`],
        ['log', '📄 原始日志'],
      ];
      tabDefs.forEach(([tid, label]) => {
        const b = document.createElement('button');
        b.className = 'tex-diag-tab' + (lastCompileDiag.tab === tid ? ' active' : '');
        b.textContent = label;
        b.onclick = () => {
          lastCompileDiag.tab = tid;
          renderTexDiagnostics(errors, warnings, lastCompileDiag.diagnostics, lastCompileDiag.logTail, true);
        };
        tabs.appendChild(b);
      });
      const closeBtn = document.createElement('button');
      closeBtn.className = 'tex-diag-tab';
      closeBtn.textContent = '✕';
      closeBtn.title = '收起编译诊断面板';
      closeBtn.onclick = () => {
        lastCompileDiag.open = false;
        texDiagBar.classList.remove('open');
      };
      head.appendChild(tabs);
      head.appendChild(closeBtn);
      texDiagBar.appendChild(head);

      const body = document.createElement('div');
      body.className = 'tex-diag-body';
      if (lastCompileDiag.tab === 'log') {
        const pre = document.createElement('pre');
        pre.className = 'tex-diag-log';
        pre.textContent = lastCompileDiag.logTail || '（暂无编译日志输出）';
        body.appendChild(pre);
      } else {
        const filtered = items.filter(d => {
          if (lastCompileDiag.tab === 'error') return d.severity === 'error';
          if (lastCompileDiag.tab === 'warn') return d.severity !== 'error';
          return true;
        });
        if (!filtered.length) {
          const okDiv = document.createElement('div');
          okDiv.className = 'muted';
          okDiv.style.padding = '4px 6px';
          okDiv.textContent = lastCompileDiag.tab === 'error' ? '✅ 无编译错误' : '✅ 当前分类无警告或错误';
          body.appendChild(okDiv);
        } else {
          filtered.forEach(diag => {
            const row = document.createElement('div');
            row.className = 'tex-diag-item' + (diag.severity === 'error' ? '' : ' is-warn');
            const ico = document.createElement('span');
            ico.textContent = diag.severity === 'error' ? '❌' : '⚠';
            row.appendChild(ico);
            const df = diag.file || '';
            const ln = Number.isInteger(diag.line) ? diag.line : null;
            if (df || ln) {
              const loc = document.createElement('span');
              loc.className = 'tex-diag-loc';
              loc.textContent = df ? (ln ? `${df}:L${ln}` : df) : `L${ln}`;
              row.appendChild(loc);
            }
            const msgEl = document.createElement('span');
            msgEl.textContent = diag.message || '';
            row.appendChild(msgEl);
            if (df || ln) {
              row.title = `点击跳至 ${df || '当前文件'}${ln ? ' 第 ' + ln + ' 行' : ''}`;
              row.onclick = async () => {
                const curRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
                if (df && df !== curRel) {
                  if (texDirty) {
                    showToast(`当前 ${curRel} 有未保存修改，请先按 Ctrl+S 保存后再跳至 ${df}`);
                    return;
                  }
                  await loadTex(false, false, df);
                }
                if (ln) jumpToTexLine(ln, ln, null, true);
              };
            }
            body.appendChild(row);
          });
        }
      }
      texDiagBar.appendChild(body);
      texDiagBar.classList.add('open');
    }

    let texLoadSequence = 0;
    async function loadTex(forceDisk = false, isAuto = false, targetRel = null, stillWanted = () => true) {
      if (texInFlight && isAuto) return;
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      const epoch = fileSwitchEpoch;
      const request = ++texLoadSequence;
      const reqRel = targetRel !== null ? (targetRel || '') : (currentTex?.tex_rel || '');
      texInFlight = true;
      updateTexStatusHeader();
      try {
        let data;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          data = await MCP_BRIDGE.callTool(
            'app_get_tex',
            {
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
              tex_rel: reqRel || undefined,
            },
            isAuto ? 1 : 9,
          );
          if (data && data.encoding === 'json+gzip' && typeof data.tex_gz_b64 === 'string' && data.tex_gz_b64) {
            data = JSON.parse(await decodeGzipBase64ToText(data.tex_gz_b64));
          }
        } else {
          const qsParts = [];
          if (currentFile) qsParts.push('file=' + encodeURIComponent(currentFile));
          if (reqRel) qsParts.push('tex_rel=' + encodeURIComponent(reqRel));
          const url = `/api/tex${qsParts.length ? '?' + qsParts.join('&') : ''}`;
          const res = await fetch(url, { cache: 'no-store' });
          if (!res.ok) return;
          data = await res.json();
        }
        if (request !== texLoadSequence || epoch !== fileSwitchEpoch || !data) return;
        let draftOverlay = null;
        if (data.available && !forceDisk && typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
          const dRel = data.tex_rel || data.tex || '';
          if (dRel) {
            try {
              const d = await collabDraftApi({ action: 'get', rel_path: dRel });
              if (epoch !== fileSwitchEpoch) return;
              if (d && d.ok && d.hasDraft && typeof d.content === 'string' && collabIsDraftMode()) {
                draftOverlay = d;
              }
            } catch (_) {}
          }
        }
        // A click can start a cross-file read just before the next keystroke.
        // Recheck after all awaits, before touching either the path or the text.
        if (request !== texLoadSequence || epoch !== fileSwitchEpoch || !stillWanted()) return;
        if (texDirty && !forceDisk && currentTex?.available) {
          if (targetRel !== null) {
            showToast('当前源码有未保存修改，已取消文件切换');
            return;
          }
          currentTex.spans = data.spans || currentTex.spans;
          if (data.item_files) currentTex.item_files = data.item_files;
          if (data.tex_files) currentTex.tex_files = data.tex_files;
          if (data.mtime && data.mtime !== currentTex.mtime) {
            showToast('检测到磁盘 .tex 有外部修改（当前编辑器有未保存内容，未自动覆盖）');
          }
          return;
        }
        if (data.tex_path) currentTexPath = data.tex_path;
        if (data.tex_uri) currentTexUri = data.tex_uri;
        updateOpenTexButton();

        const prevScroll = texTextarea ? texTextarea.scrollTop : 0;
        const switchedSubfile = Boolean(currentTex && data.tex_rel && data.tex_rel !== currentTex.tex_rel);
        currentTex = data;
        if (switchedSubfile) {
          activeTexItemId = null;
          activeTexRange = null;
        }
        if (texTextarea) {
          if (data.available) {
            texTextarea.disabled = false;
            texTextarea.readOnly = Boolean(
              typeof collabState !== 'undefined'
              && collabState.connected
              && typeof collabCanEdit === 'function'
              && !collabCanEdit()
            );
            texTextarea.value = draftOverlay ? draftOverlay.content : (data.content || '');
          } else {
            texTextarea.disabled = true;
            texTextarea.readOnly = false;
            texTextarea.value = data.error || '未找到对应的 .tex 源码文件。';
          }
        }
        if (typeof collabState !== 'undefined') {
          collabState.draftBehindBy = draftOverlay ? (draftOverlay.behindBy || 0) : 0;
          collabState.draftConflictRev = null;
        }
        texDirty = false;
        texConflictPending = false;
        closeTexAutocomplete();
        refreshCurrentTexErrorLines();
        rebuildTexFileDropdown();
        rebuildTexJumpDropdown();
        renderProjectFileTree();
        updateTexStatusHeader();
        renderTexGutter();
        renderTexHighlight();
        updateTexSpanBanner();
        if (typeof collabJoinActiveFile === 'function') collabJoinActiveFile();
        if (texFindBar && texFindBar.classList.contains('open')) recomputeTexFindMatches(false);
        if (!switchedSubfile && preserveScrollNeeded(isAuto, forceDisk) && texTextarea) {
          texTextarea.scrollTop = prevScroll;
          if (texGutter) texGutter.scrollTop = prevScroll;
          syncTexHighlightScroll();
        } else if (switchedSubfile && texTextarea) {
          texTextarea.scrollTop = 0;
          if (texGutter) texGutter.scrollTop = 0;
          syncTexHighlightScroll();
        }
        if (forceDisk && !isAuto) {
          showToast(`已从磁盘重读 ${data.tex_rel || data.tex || '.tex'}`);
        }
      } catch (e) {
        console.error(e);
        if (!isAuto) showToast('加载 .tex 源码失败: ' + (e?.message || e));
      } finally {
        if (request === texLoadSequence) {
          texInFlight = false;
          updateTexStatusHeader();
        }
      }
    }

    function preserveScrollNeeded(isAuto, forceDisk) {
      return Boolean(isAuto || forceDisk);
    }

    async function saveTexContent(forceOverride = false) {
      if (!currentTex || !currentTex.available || !texTextarea || texSaving) return false;
      if (typeof collabState !== 'undefined' && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit()) {
        showToast(`当前角色 (${collabState.role}) 无编辑权限`);
        return false;
      }
      if (typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
        return await collabSaveDraft();
      }
      const inLiveCollab = Boolean(
        typeof collabState !== 'undefined'
        && collabState
        && collabState.connected
        && collabState.mode === 'live'
      );
      const useHostRoomRpc = Boolean(
        inLiveCollab
        && collabState.apiBase
        && !collabState.remoteRpcUrl
        && !(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)
        && typeof collabProxyRequest === 'function'
      );
      const viaRoomRpc = Boolean(useHostRoomRpc || (inLiveCollab && (collabState.remoteRpcUrl || (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl))));
      // When routing through room /rpc, server synchronously calls engine.flushAll() and preserves
      // mtime / external-AI 3-way merge protection; only issue WS flush in standalone non-room fallback.
      if (!viaRoomRpc && typeof collabFlushNow === 'function') collabFlushNow();
      const content = texTextarea.value;
      // NEVER auto-set force=true on OT-synced docs: preserve mtime conflict checks so external/AI disk edits are never silently overwritten!
      const force = Boolean(forceOverride || texConflictPending);
      const activeRel = currentTex.tex_rel || undefined;
      texSaving = true;
      updateTexStatusHeader();
      try {
        let res;
        if (useHostRoomRpc) {
          const roomRpcUrl = String(collabState.apiBase).replace(/\/api\/?$/, '/rpc');
          const rpcWrap = await collabProxyRequest(roomRpcUrl, {
            method: 'POST',
            payload: {
              name: 'app_save_tex',
              user: collabState.user || undefined,
              client_id: collabState.clientId || undefined,
              arguments: {
                content,
                tex_rel: activeRel,
                expected_mtime: force ? undefined : (currentTex.mtime || undefined),
                force,
              },
            },
            timeout: 25,
          });
          if (!rpcWrap || typeof rpcWrap !== 'object') {
            res = { ok: false, error: '协同房间无响应' };
          } else if (rpcWrap.error) {
            const emsg = typeof rpcWrap.error === 'string' ? rpcWrap.error : (rpcWrap.error.message || JSON.stringify(rpcWrap.error));
            res = { ok: false, error: emsg };
          } else if (rpcWrap.ok === false && !rpcWrap.result && rpcWrap.structuredContent === undefined) {
            const rawErr = rpcWrap.error || (rpcWrap.data && rpcWrap.data.error) || '协同保存失败';
            res = { ok: false, error: typeof rawErr === 'string' ? rawErr : (rawErr.message || JSON.stringify(rawErr)) };
          } else {
            const inner = (rpcWrap.result && typeof rpcWrap.result === 'object') ? rpcWrap.result : rpcWrap;
            if (inner && inner.isError) {
              const txt = Array.isArray(inner.content) ? inner.content.map((b) => (b && b.text) || '').join('\n').trim() : '协同保存返回错误';
              res = { ok: false, error: txt || '协同保存返回错误' };
            } else {
              res = (inner && inner.structuredContent !== undefined) ? inner.structuredContent : inner;
            }
          }
        } else if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_save_tex',
            {
              content,
              tex_rel: activeRel,
              expected_mtime: force ? undefined : (currentTex.mtime || undefined),
              force,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            10,
          );
        } else {
          const httpRes = await fetch('/api/tex', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: JSON.stringify({
              file: currentFile,
              tex_rel: activeRel || null,
              content,
              expected_mtime: force ? null : (currentTex.mtime || null),
              force,
            }),
          });
          res = await httpRes.json();
        }
        if (res && res.conflict) {
          texConflictPending = true;
          updateTexStatusHeader();
          showToast(res.error || '磁盘文件已变动，再次点击「⚠ 确认覆盖」将强制写入');
          return false;
        }
        if (!res || !res.ok) {
          showToast('保存失败: ' + (res?.error || 'unknown error'));
          return false;
        }
        currentTex.mtime = res.mtime;
        currentTex.mtime_str = res.mtime_str;
        currentTex.line_count = res.line_count;
        if (res.spans) currentTex.spans = res.spans;
        if (res.item_files) currentTex.item_files = res.item_files;
        if (res.tex_files) currentTex.tex_files = res.tex_files;
        if (currentMeta) currentMeta.tex_mtime = res.mtime;
        if (
          inLiveCollab
          && collabState.file === (currentTex.tex_rel || currentTex.tex || '')
          && res.collab_rev !== undefined
          && Number.isInteger(Number(res.collab_rev))
        ) {
          collabState.rev = Number(res.collab_rev);
          collabState.syncedText = content.replace(/\r\n/g, '\n');
          collabState.inFlight = null;
        }
        texDirty = false;
        texConflictPending = false;
        rebuildTexFileDropdown();
        rebuildTexJumpDropdown();
        renderTexGutter();
        renderTexHighlight();
        updateTexStatusHeader();
        loadProjectFiles(false);
        showToast(`已保存 ${res.tex_rel || res.tex || '.tex'} (${res.mtime_str})`);
        return true;
      } catch (e) {
        console.error(e);
        showToast('保存异常: ' + (e?.message || e));
        return false;
      } finally {
        texSaving = false;
        updateTexStatusHeader();
      }
    }

    async function saveAndCompileTex() {
      if (!currentTex || !currentTex.available || !texTextarea || texCompiling) return;
      if (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit()) {
        showToast(`当前角色 (${collabState.role || 'viewer'}) 无编译与编辑权限`);
        return;
      }
      if (typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
        await collabCompileDraftPreview();
        return;
      }
      if (typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase) {
        await collabIsolatedCompile({ cleanCache: false });
        return;
      }
      if (typeof collabFlushNow === 'function') collabFlushNow();
      const force = Boolean(texConflictPending);
      const activeRel = currentTex.tex_rel || undefined;
      const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');
      texCompiling = true;
      liveDot.classList.add('updating');
      updateTexStatusHeader();
      showToast(`正在保存并运行 ${chosenEngine === 'auto' ? 'LaTeX' : chosenEngine} 编译（含 SyncTeX）...`);
      try {
        const content = texTextarea.value;
        let res;
        if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_compile_tex',
            {
              content,
              tex_rel: activeRel,
              expected_mtime: currentTex.mtime || undefined,
              force,
              engine: chosenEngine,
              run_bibtex: 'auto',
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            10,
          );
        } else {
          const httpRes = await fetch('/api/compile', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: JSON.stringify({
              file: currentFile,
              tex_rel: activeRel || null,
              content,
              expected_mtime: currentTex.mtime || null,
              force,
              engine: chosenEngine,
              run_bibtex: 'auto',
            }),
          });
          res = await httpRes.json();
        }
        if (res && res.conflict) {
          texConflictPending = true;
          updateTexStatusHeader();
          showToast(res.error || '磁盘文件已变动，请先点「⚠ 确认覆盖」或「重读」');
          return;
        }
        if (res && res.saved) {
          currentTex.mtime = res.tex_mtime || currentTex.mtime;
          currentTex.mtime_str = res.tex_mtime_str || currentTex.mtime_str;
          if (res.spans) currentTex.spans = res.spans;
          if (res.item_files) currentTex.item_files = res.item_files;
          if (res.tex_files) currentTex.tex_files = res.tex_files;
          if (currentMeta && res.tex_mtime) currentMeta.tex_mtime = res.tex_mtime;
          texDirty = false;
          texConflictPending = false;
          rebuildTexFileDropdown();
          rebuildTexJumpDropdown();
          renderTexGutter();
          renderTexHighlight();
        }
        if (!res || !res.ok) {
          renderTexDiagnostics(
            res?.errors || [{ line: null, message: res?.error || '编译失败' }],
            res?.warnings || [],
            res?.diagnostics || null,
            res?.log_tail || '',
            true,
          );
          renderTexGutter();
          renderTexHighlight();
          showToast(`编译存在错误：${res?.error || '请查看上方诊断面板'}`);
          return;
        }
        renderTexDiagnostics([], res.warnings || [], res.diagnostics || [], res.log_tail || '', false);
        renderTexGutter();
        renderTexHighlight();
        await Promise.all([loadMeta(true, false), loadZh(false)]);
        loadProjectFiles(false);
        const bibNote = res.bibtex_ran ? ' + BibTeX' : '';
        const stxNote = res.synctex_available ? ' · SyncTeX 就绪' : '';
        const warnNote = (Array.isArray(res.warnings) && res.warnings.length > 0) ? `（含 ${res.warnings.length} 处警告）` : '';
        showToast(`✅ ${res.engine || 'LaTeX'}${bibNote} 编译成功 (${res.elapsed_sec}s)${stxNote}${warnNote}`);
      } catch (e) {
        console.error(e);
        showToast('编译请求失败: ' + (e?.message || e));
      } finally {
        texCompiling = false;
        setTimeout(() => liveDot.classList.remove('updating'), 350);
        updateTexStatusHeader();
      }
    }

    function runTexSearch(reverse = false) {
      if (!texTextarea || !texSearchInput || !currentTex || !currentTex.available) return;
      const raw = texSearchInput.value.trim();
      if (!raw) return;
      const lineMatch = raw.match(/^:(\d+)$/);
      if (lineMatch) {
        const ln = Number(lineMatch[1]);
        jumpToTexLine(ln, ln, null, true);
        showToast(`已跳至第 ${ln} 行`);
        return;
      }
      const hay = texTextarea.value.toLowerCase();
      const needle = raw.toLowerCase();
      if (lastTexSearchQuery !== needle) {
        lastTexSearchQuery = needle;
        lastTexSearchPos = -1;
      }
      let idx = -1;
      if (reverse) {
        const from = lastTexSearchPos > 0 ? (lastTexSearchPos - 1) : (hay.length - 1);
        idx = hay.lastIndexOf(needle, from);
        if (idx === -1) idx = hay.lastIndexOf(needle);
      } else {
        const from = Math.max(0, (lastTexSearchPos >= 0 ? lastTexSearchPos + 1 : (texTextarea.selectionStart || 0)));
        idx = hay.indexOf(needle, from);
        if (idx === -1) idx = hay.indexOf(needle, 0);
      }
      if (idx === -1) {
        showToast(`源码中未找到 "${raw}"`);
        return;
      }
      lastTexSearchPos = idx;
      const hitLine = texTextarea.value.slice(0, idx).split('\n').length;
      jumpToTexLine(hitLine, hitLine, activeTexItemId, false);
      texTextarea.focus({ preventScroll: true });
      texTextarea.setSelectionRange(idx, idx + raw.length);
      syncCursorToTexSpan();
    }


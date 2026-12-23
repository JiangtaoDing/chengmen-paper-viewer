    // ---- In-Card Inline LaTeX Editor (edit heading & prose right inside Chinese card) ----
    function parseLatexHeadingLine(line) {
      if (typeof line !== 'string') return null;
      const m = line.match(/^(\s*\\(?:icmltitle|title|chapter|section|subsection|subsubsection|paragraph)\*?)/);
      if (!m) return null;
      const cmdRaw = m[1];
      const cmdName = cmdRaw.trim();
      let i = m[0].length;
      const n = line.length;
      while (i < n && (line[i] === ' ' || line[i] === '\t')) i++;
      // Optional balanced [short title]
      if (i < n && line[i] === '[') {
        let bDepth = 0;
        let cDepth = 0;
        while (i < n) {
          if (line[i] === '\\') { i += 2; continue; }
          if (line[i] === '{') cDepth++;
          else if (line[i] === '}') cDepth = Math.max(0, cDepth - 1);
          else if (line[i] === '[' && cDepth === 0) bDepth++;
          else if (line[i] === ']' && cDepth === 0) {
            bDepth--;
            if (bDepth === 0) { i++; break; }
          }
          i++;
        }
        while (i < n && (line[i] === ' ' || line[i] === '\t')) i++;
      }
      if (i >= n || line[i] !== '{') return null;
      const titleStart = i + 1;
      let depth = 0;
      let titleEnd = -1;
      for (let j = i; j < n; j++) {
        if (line[j] === '\\') { j++; continue; }
        if (line[j] === '{') depth++;
        else if (line[j] === '}') {
          depth--;
          if (depth === 0) {
            titleEnd = j;
            break;
          }
        }
      }
      if (titleEnd === -1) return null;
      return {
        cmdName,
        prefix: line.slice(0, titleStart),
        titleText: line.slice(titleStart, titleEnd),
        suffix: line.slice(titleEnd),
      };
    }

    function expandStartToAdjacentHeading(allLines, startLine, item) {
      if (!Array.isArray(allLines) || startLine < 2) return startLine;
      if (item && (item.kind === 'table' || item.kind === 'figure')) return startLine;
      if (parseLatexHeadingLine(allLines[startLine - 1] || '')) return startLine;
      const limit = Math.max(1, startLine - 5);
      for (let ln = startLine - 1; ln >= limit; ln--) {
        const s = (allLines[ln - 1] || '').trim();
        if (!s || s.startsWith('%') || s.startsWith('\\label')) continue;
        const hInfo = parseLatexHeadingLine(allLines[ln - 1] || '');
        if (hInfo) {
          return ln;
        }
        break;
      }
      return startLine;
    }

    function computeProseClipEndLine(allLines, startLine, endLine, item) {
      if (!Array.isArray(allLines) || endLine <= startLine) return endLine;
      if (item && (item.kind === 'table' || item.kind === 'figure')) return endLine;
      let seenContent = false;
      for (let ln = startLine; ln <= endLine; ln++) {
        const s = (allLines[ln - 1] || '').trim();
        if (seenContent && /^\\begin\{(?:table|figure|algorithm)\*?\}/.test(s)) {
          let clip = ln - 1;
          while (clip > startLine && !(allLines[clip - 1] || '').trim()) clip--;
          return clip >= startLine ? clip : endLine;
        }
        if (s && !s.startsWith('%')) seenContent = true;
      }
      return endLine;
    }

    function splitInlineSliceFields(allLines, startLine, endLine) {
      const slice = allLines.slice(startLine - 1, endLine);
      const leadingBlanks = [];
      let headingIdx = -1;
      let headingInfo = null;
      for (let i = 0; i < slice.length; i++) {
        if (!slice[i].trim()) {
          leadingBlanks.push(slice[i]);
          continue;
        }
        const parsed = parseLatexHeadingLine(slice[i]);
        if (parsed) {
          headingIdx = i;
          headingInfo = parsed;
        }
        break;
      }
      if (headingInfo) {
        const restLines = slice.slice(headingIdx + 1);
        const hasBody = restLines.some(l => l.trim().length > 0);
        return {
          leadingBlanks,
          headingInfo,
          headingVal: headingInfo.titleText,
          hasBody,
          bodyVal: restLines.join('\n'),
        };
      }
      return {
        leadingBlanks: [],
        headingInfo: null,
        headingVal: '',
        hasBody: true,
        bodyVal: slice.join('\n'),
      };
    }

    function reconstructInlineFullContent(state) {
      const lines = state.fullLines.slice();
      let sliceLines;
      if (state.headingInfo) {
        const cleanTitle = (state.headingVal || '').replace(/[\r\n]+/g, ' ');
        const rebuiltHeading = state.headingInfo.prefix + cleanTitle + state.headingInfo.suffix;
        if (state.hasBody || (state.bodyVal && state.bodyVal.length > 0)) {
          sliceLines = [...state.leadingBlanks, rebuiltHeading, ...(state.bodyVal || '').split('\n')];
        } else {
          sliceLines = [...state.leadingBlanks, rebuiltHeading];
        }
      } else {
        sliceLines = (state.bodyVal || '').split('\n');
      }
      lines.splice(state.startLine - 1, state.endLine - state.startLine + 1, ...sliceLines);
      return { fullContent: lines.join('\n'), newLines: lines, newEndLine: state.startLine + sliceLines.length - 1 };
    }

    async function fetchTexDataOnly(targetRel = null) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) return null;
        let data = await MCP_BRIDGE.callTool(
          'app_get_tex',
          {
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
            tex_rel: targetRel || undefined,
          },
          9,
        );
        if (data && data.encoding === 'json+gzip' && typeof data.tex_gz_b64 === 'string' && data.tex_gz_b64) {
          data = JSON.parse(await decodeGzipBase64ToText(data.tex_gz_b64));
        }
        return data;
      }
      const qsParts = [];
      if (currentFile) qsParts.push('file=' + encodeURIComponent(currentFile));
      if (targetRel) qsParts.push('tex_rel=' + encodeURIComponent(targetRel));
      const url = `/api/tex${qsParts.length ? '?' + qsParts.join('&') : ''}`;
      const res = await fetch(url, { cache: 'no-store' });
      if (!res.ok) return null;
      return await res.json();
    }

    function closeInlineCardEditor(force = false) {
      if (!inlineCardEdit) return;
      if (inlineCardEdit.dirty && !force && !inlineCardEdit.discardPending) {
        inlineCardEdit.discardPending = true;
        renderZhPane(true);
        showToast('卡片内有未保存修改，再次点击「✕ 放弃修改」关闭或按 Ctrl+S 保存');
        return;
      }
      inlineCardEdit = null;
      renderZhPane(true);
    }

    async function toggleInlineCardEditor(itemId) {
      if (!itemId) return;
      if (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit()) {
        showToast(`当前协同角色（${collabState.role || 'viewer'}）为只读权限，无法编辑源码`);
        return;
      }
      if (inlineCardEdit && inlineCardEdit.itemId === itemId) {
        closeInlineCardEditor(false);
        return;
      }
      if (inlineCardEdit && inlineCardEdit.dirty) {
        showToast(`卡片 ${inlineCardEdit.itemId} 有未保存修改，请先保存或收起后再切换`);
        return;
      }
      const item = itemById[itemId];
      if (!item) return;

      // Determine target .tex subfile quickly
      let hintRel = currentTex && currentTex.item_files && currentTex.item_files[itemId]
        ? currentTex.item_files[itemId].rel
        : null;
      if (!hintRel && typeof item.lines === 'string' && item.lines.includes(':')) {
        const maybeFile = item.lines.split(':')[0].trim();
        if (/\.tex$/i.test(maybeFile)) hintRel = maybeFile;
      }

      if (texDirty && currentTex && hintRel && (currentTex.tex_rel || currentTex.tex) === hintRel) {
        showToast(`「LaTeX 源码」标签页对 ${hintRel} 有未保存修改，请先保存后再在卡片内就地编辑`);
        return;
      }

      try {
        let data = await fetchTexDataOnly(hintRel);
        if (!data || !data.available) {
          showToast(data?.error || '未找到对应的 .tex 源码文件');
          return;
        }
        const mappedRel = data.item_files && data.item_files[itemId] ? data.item_files[itemId].rel : null;
        if (mappedRel && mappedRel !== (data.tex_rel || data.tex)) {
          if (texDirty && currentTex && (currentTex.tex_rel || currentTex.tex) === mappedRel) {
            showToast(`「LaTeX 源码」标签页对 ${mappedRel} 有未保存修改，请先保存`);
            return;
          }
          data = await fetchTexDataOnly(mappedRel);
          if (!data || !data.available) {
            showToast(`无法读取子文件 ${mappedRel}`);
            return;
          }
        }
        if (texDirty && currentTex && (currentTex.tex_rel || currentTex.tex) === (data.tex_rel || data.tex)) {
          showToast(`「LaTeX 源码」标签页对 ${data.tex_rel || data.tex} 有未保存修改，请先保存`);
          return;
        }

        // Draft mode protection: never open inline card editor against shared disk text if
        // this file already has a saved personal draft (would overwrite earlier draft edits).
        const resolvedRel = data.tex_rel || data.tex || '';
        if (typeof collabIsDraftMode === 'function' && collabIsDraftMode() && resolvedRel) {
          try {
            const dCheck = await collabDraftApi({ action: 'get', rel_path: resolvedRel });
            if (dCheck && dCheck.ok && dCheck.hasDraft) {
              showToast(`当前文件 (${resolvedRel}) 已有未提交个人草稿，已为你切至「LaTeX 源码」标签页继续编辑草稿`);
              await setRightPaneMode('tex', itemId, true);
              if (
                texTextarea &&
                currentTex &&
                (currentTex.tex_rel || currentTex.tex) === resolvedRel &&
                !texDirty &&
                typeof dCheck.content === 'string' &&
                texTextarea.value !== dCheck.content
              ) {
                texTextarea.value = dCheck.content;
                texDirty = false;
                if (typeof collabState !== 'undefined') collabState.draftBehindBy = dCheck.behindBy || 0;
                scheduleRenderTexGutter(60);
                scheduleRenderTexHighlight(20);
                if (typeof collabUpdateUi === 'function') collabUpdateUi();
              }
              return;
            }
          } catch (_) {}
        }

        const fullLines = (data.content || '').split('\n');
        const total = Math.max(1, fullLines.length);
        let sp = data.spans && Array.isArray(data.spans[itemId]) ? data.spans[itemId] : null;
        if (!sp && item.lines) sp = parseLineRangeFallback(item.lines);
        if (!sp) {
          showToast(`未能在 ${data.tex_rel || data.tex} 中定位 ${itemId}，已为你切至全屏源码`);
          setRightPaneMode('tex', itemId, true);
          return;
        }
        let startLine = Math.max(1, Math.min(total, Number(sp[0]) || 1));
        const fullEndLine = Math.max(startLine, Math.min(total, Number(sp[1]) || startLine));
        startLine = expandStartToAdjacentHeading(fullLines, startLine, item);
        const clipEndLine = computeProseClipEndLine(fullLines, startLine, fullEndLine, item);
        const fields = splitInlineSliceFields(fullLines, startLine, clipEndLine);

        inlineCardEdit = {
          itemId,
          texRel: data.tex_rel || data.tex || '',
          origMtime: data.mtime || null,
          fullLines,
          startLine,
          endLine: clipEndLine,
          fullEndLine,
          expandedFull: clipEndLine === fullEndLine,
          leadingBlanks: fields.leadingBlanks,
          headingInfo: fields.headingInfo,
          headingVal: fields.headingVal,
          hasBody: fields.hasBody,
          bodyVal: fields.bodyVal,
          dirty: false,
          saving: false,
          compiling: false,
          conflictPending: false,
          discardPending: false,
          errorMsg: '',
        };
        selectedZhId = itemId;
        renderZhPane(true);
        requestAnimationFrame(() => {
          const ed = zhList.querySelector('.inline-tex-editor');
          if (ed) {
            scrollChildIntoContainer(zhList, ed, 'center', 'smooth');
            const firstInput = ed.querySelector('.inline-tex-title-input') || ed.querySelector('.inline-tex-area');
            if (firstInput) firstInput.focus({ preventScroll: true });
          }
        });
      } catch (e) {
        console.error(e);
        showToast('读取卡片对应源码失败: ' + (e?.message || e));
      }
    }

    function toggleInlineExpandFull() {
      const st = inlineCardEdit;
      if (!st || st.fullEndLine <= st.endLine && st.expandedFull) return;
      if (st.dirty) {
        showToast('请先保存当前改动后再切换展开范围');
        return;
      }
      const nextEnd = st.expandedFull
        ? computeProseClipEndLine(st.fullLines, st.startLine, st.fullEndLine, itemById[st.itemId])
        : st.fullEndLine;
      const fields = splitInlineSliceFields(st.fullLines, st.startLine, nextEnd);
      st.endLine = nextEnd;
      st.expandedFull = (nextEnd === st.fullEndLine);
      st.leadingBlanks = fields.leadingBlanks;
      st.headingInfo = fields.headingInfo;
      st.headingVal = fields.headingVal;
      st.hasBody = fields.hasBody;
      st.bodyVal = fields.bodyVal;
      renderZhPane(true);
    }

    async function saveInlineCardEditor(compileAfter = false, forceOverride = false) {
      const st = inlineCardEdit;
      if (!st || st.saving || st.compiling) return;
      const force = Boolean(forceOverride || st.conflictPending);
      const { fullContent, newLines, newEndLine } = reconstructInlineFullContent(st);
      const lineDelta = newEndLine - st.endLine;
      const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');

      st.saving = !compileAfter;
      st.compiling = compileAfter;
      st.errorMsg = '';
      st.discardPending = false;
      renderZhPane(true);
      if (compileAfter) {
        liveDot.classList.add('updating');
        showToast(`正在保存 ${st.texRel} 并编译刷新左侧 PDF...`);
      }

      try {
        // Async Personal Draft isolation: save inline card edits to personal draft overlay instead of mutating shared disk .tex
        if (typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
          const dRes = await collabDraftApi({
            action: 'save',
            rel_path: st.texRel || undefined,
            content: fullContent,
          });
          if (!dRes || !dRes.ok) {
            st.errorMsg = dRes?.error || '保存个人草稿失败';
            showToast('保存个人草稿失败: ' + st.errorMsg);
            return;
          }
          st.fullLines = newLines;
          st.endLine = newEndLine;
          st.fullEndLine = Math.max(newEndLine, st.fullEndLine + lineDelta);
          st.dirty = false;
          st.conflictPending = false;
          collabState.draftBehindBy = dRes.behindBy || 0;
          if (currentTex && (currentTex.tex_rel || currentTex.tex) === st.texRel && texTextarea) {
            texTextarea.value = fullContent;
            texDirty = false;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          }
          collabUpdateUi();
          if (compileAfter) {
            const pEngine = chosenEngine || 'auto';
            const prevRes = await collabDraftApi({
              action: 'compile_preview',
              rel_path: st.texRel || undefined,
              content: fullContent,
              engine: pEngine,
            });
            if (!prevRes || !prevRes.ok) {
              st.errorMsg = (prevRes && prevRes.errors && prevRes.errors[0] && prevRes.errors[0].message) || prevRes?.error || '个人草稿预览编译失败';
              renderTexDiagnostics(prevRes?.errors || [{ line: null, message: st.errorMsg }], [], null, prevRes?.log_tail || '', true);
              showToast('个人草稿预览编译失败: ' + st.errorMsg);
              return;
            }
            if (Array.isArray(prevRes.pages) && prevRes.pages.length) {
              enterDraftPreviewPdfMode(prevRes);
            }
            showToast(`👁 个人草稿已保存并预览编译成功 (${((prevRes.elapsed_ms || 0) / 1000).toFixed(1)}s · 公共稿不受影响)`);
          } else {
            showToast(`💾 个人草稿已保存 (${dRes.relPath || st.texRel} · 仅自己可见)`);
          }
          return;
        }

        const useHostRoomRpc = Boolean(
          typeof collabState !== 'undefined'
          && collabState.connected
          && collabState.apiBase
          && !collabState.remoteRpcUrl
          && !(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)
          && typeof collabProxyRequest === 'function'
        );

        let res;
        if (useHostRoomRpc) {
          const roomRpcUrl = String(collabState.apiBase).replace(/\/api\/?$/, '/rpc');
          const toolName = compileAfter ? 'app_compile_tex' : 'app_save_tex';
          const toolArgs = {
            content: fullContent,
            tex_rel: st.texRel || undefined,
            expected_mtime: st.origMtime || undefined,
            force,
            ...(compileAfter ? { engine: chosenEngine, run_bibtex: 'auto' } : {}),
          };
          const rpcWrap = await collabProxyRequest(roomRpcUrl, {
            method: 'POST',
            payload: {
              name: toolName,
              user: collabState.user || undefined,
              client_id: collabState.clientId || undefined,
              arguments: toolArgs,
            },
            timeout: compileAfter ? 115 : 25,
          });
          if (!rpcWrap || typeof rpcWrap !== 'object') {
            res = { ok: false, error: '协同房间无响应' };
          } else if (rpcWrap.error) {
            const emsg = typeof rpcWrap.error === 'string'
              ? rpcWrap.error
              : (rpcWrap.error.message || JSON.stringify(rpcWrap.error));
            res = { ok: false, error: emsg };
          } else if (rpcWrap.ok === false && !rpcWrap.result && rpcWrap.structuredContent === undefined) {
            const rawErr = rpcWrap.error || (rpcWrap.data && rpcWrap.data.error) || '协同请求失败';
            res = { ok: false, error: typeof rawErr === 'string' ? rawErr : (rawErr.message || JSON.stringify(rawErr)) };
          } else {
            const inner = (rpcWrap.result && typeof rpcWrap.result === 'object') ? rpcWrap.result : rpcWrap;
            if (inner && inner.isError) {
              const txt = Array.isArray(inner.content)
                ? inner.content.map((b) => (b && b.text) || '').join('\n').trim()
                : '协同工具返回错误';
              res = { ok: false, error: txt || '协同工具返回错误' };
            } else {
              res = (inner && inner.structuredContent !== undefined) ? inner.structuredContent : inner;
            }
          }
        } else if (compileAfter) {
          if (IS_MCP_APP) {
            res = await MCP_BRIDGE.callTool(
              'app_compile_tex',
              {
                content: fullContent,
                tex_rel: st.texRel || undefined,
                expected_mtime: st.origMtime || undefined,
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
              headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
              body: JSON.stringify({
                file: currentFile,
                tex_rel: st.texRel || null,
                content: fullContent,
                expected_mtime: st.origMtime || null,
                force,
                engine: chosenEngine,
                run_bibtex: 'auto',
              }),
            });
            res = await httpRes.json();
          }
        } else {
          if (IS_MCP_APP) {
            res = await MCP_BRIDGE.callTool(
              'app_save_tex',
              {
                content: fullContent,
                tex_rel: st.texRel || undefined,
                expected_mtime: st.origMtime || undefined,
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
              headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
              body: JSON.stringify({
                file: currentFile,
                tex_rel: st.texRel || null,
                content: fullContent,
                expected_mtime: st.origMtime || null,
                force,
              }),
            });
            res = await httpRes.json();
          }
        }

        if (res && res.conflict) {
          st.conflictPending = true;
          st.errorMsg = res.error || '磁盘文件已变动，再次点击「⚠ 确认覆盖」将强制写入';
          showToast(st.errorMsg);
          return;
        }

        const savedOk = compileAfter ? Boolean(res && (res.saved || res.ok)) : Boolean(res && res.ok);
        if (savedOk) {
          st.origMtime = (compileAfter ? res.tex_mtime : res.mtime) || st.origMtime;
          st.fullLines = newLines;
          st.endLine = newEndLine;
          st.fullEndLine = Math.max(newEndLine, st.fullEndLine + lineDelta);
          st.dirty = false;
          st.conflictPending = false;
          // Keep full LaTeX tab synchronized if it holds the same file cleanly; only update
          // OT syncedText together with the exact server rev to preserve syncedText === doc@rev.
          if (currentTex && (currentTex.tex_rel || currentTex.tex) === st.texRel && !texDirty) {
            currentTex.content = fullContent;
            currentTex.mtime = st.origMtime;
            if (res.spans) currentTex.spans = res.spans;
            if (res.item_files) currentTex.item_files = res.item_files;
            if (res.tex_files) currentTex.tex_files = res.tex_files;
            if (texTextarea) texTextarea.value = fullContent;
            if (
              typeof collabState !== 'undefined'
              && collabState.connected
              && collabState.file === st.texRel
              && res.collab_rev !== undefined
              && Number.isInteger(Number(res.collab_rev))
            ) {
              collabState.rev = Number(res.collab_rev);
              collabState.syncedText = fullContent.replace(/\r\n/g, '\n');
              collabState.inFlight = null;
            }
          }
          if (currentMeta && st.origMtime) currentMeta.tex_mtime = st.origMtime;
          loadGitStatus(true);
        }

        if (compileAfter) {
          if (!res || !res.ok) {
            const firstErr = (res && Array.isArray(res.errors) && res.errors[0]) ? res.errors[0] : null;
            st.errorMsg = firstErr
              ? `${firstErr.file ? firstErr.file + ':' : ''}${firstErr.line ? 'L' + firstErr.line + ' ' : ''}${firstErr.message}`
              : (res?.error || '编译失败');
            renderTexDiagnostics(res?.errors || [], res?.warnings || [], res?.diagnostics || null, res?.log_tail || '', true);
            showToast(`编译存在错误：${st.errorMsg}`);
            return;
          }
          renderTexDiagnostics([], res.warnings || [], res.diagnostics || [], res.log_tail || '', false);
          if (res.isolated && Array.isArray(res.pages) && res.pages.length && typeof enterUserBuildPdfMode === 'function') {
            enterUserBuildPdfMode(res);
            showToast(
              res.published_shared
                ? `👤 已独立编译并同步公共 PDF (${res.elapsed_sec || 0}s)`
                : `👤 已独立编译 (${res.elapsed_sec || 0}s，不影响其他协作者)`
            );
          } else {
            await Promise.all([loadMeta(true, false), loadZh(false)]);
            showToast(`✅ 已保存并编译 (${res.elapsed_sec}s)，左侧 PDF 已实时刷新`);
          }
        } else if (savedOk) {
          showToast(`✅ 已保存 ${st.texRel}（按 Ctrl+Enter 可立即编译刷新 PDF）`);
        } else {
          st.errorMsg = res?.error || '保存失败';
          showToast('保存失败: ' + st.errorMsg);
        }
      } catch (e) {
        console.error(e);
        st.errorMsg = String(e?.message || e);
        showToast('请求失败: ' + st.errorMsg);
      } finally {
        if (inlineCardEdit === st) {
          st.saving = false;
          st.compiling = false;
          renderZhPane(true);
        }
        if (compileAfter) setTimeout(() => liveDot.classList.remove('updating'), 350);
      }
    }

    function buildInlineCardEditorDom(st) {
      const box = document.createElement('div');
      box.className = 'inline-tex-editor';
      box.onclick = (e) => e.stopPropagation();
      box.onmousedown = (e) => e.stopPropagation();

      const head = document.createElement('div');
      head.className = 'inline-tex-head';
      const loc = document.createElement('span');
      loc.className = 'inline-tex-loc';
      const lkTag = lockedSet.has(st.itemId) ? ' · 🔒 已锁(人工改自动更新锁)' : '';
      loc.textContent = `${st.texRel} · L${st.startLine}–${st.endLine}${lkTag}`;
      head.appendChild(loc);

      const hBtns = document.createElement('div');
      hBtns.className = 'inline-tex-head-btns';
      if (st.fullEndLine > st.endLine || (st.expandedFull && computeProseClipEndLine(st.fullLines, st.startLine, st.fullEndLine, itemById[st.itemId]) < st.fullEndLine)) {
        const expBtn = document.createElement('button');
        expBtn.type = 'button';
        expBtn.textContent = st.expandedFull ? '仅看正文' : `展开全段 (L${st.startLine}–${st.fullEndLine})`;
        expBtn.title = '切换是否包含紧随其后的表格/图表 LaTeX 代码';
        expBtn.onclick = (e) => { e.stopPropagation(); toggleInlineExpandFull(); };
        hBtns.appendChild(expBtn);
      }
      const fullBtn = document.createElement('button');
      fullBtn.type = 'button';
      fullBtn.textContent = '↗ 全屏源码';
      fullBtn.title = '切换到右侧「LaTeX 源码」完整 IDE 标签页';
      fullBtn.onclick = (e) => {
        e.stopPropagation();
        if (st.dirty) {
          showToast('当前卡片内有未保存修改，请先点保存后再切去全屏源码');
          return;
        }
        const targetId = st.itemId;
        inlineCardEdit = null;
        setRightPaneMode('tex', targetId, true);
      };
      hBtns.appendChild(fullBtn);
      head.appendChild(hBtns);
      box.appendChild(head);

      const handleShortcutKey = (e) => {
        if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          saveInlineCardEditor(false);
        } else if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          saveInlineCardEditor(true);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeInlineCardEditor(false);
        }
      };

      if (st.headingInfo) {
        const hField = document.createElement('div');
        hField.className = 'inline-tex-field';
        const hLbl = document.createElement('div');
        hLbl.className = 'inline-tex-label';
        hLbl.textContent = `标题 (${st.headingInfo.cmdName}) — 直接改文字，无需手写花括号`;
        const hInput = document.createElement('input');
        hInput.type = 'text';
        hInput.className = 'inline-tex-title-input';
        hInput.value = st.headingVal;
        hInput.spellcheck = false;
        hInput.oninput = () => {
          st.headingVal = hInput.value;
          st.dirty = true;
          st.discardPending = false;
          st.conflictPending = false;
          const saveB = box.querySelector('.inline-save-btn');
          if (saveB) { saveB.textContent = '💾 保存*'; saveB.classList.add('is-dirty'); }
        };
        hInput.onkeydown = handleShortcutKey;
        hField.appendChild(hLbl);
        hField.appendChild(hInput);
        box.appendChild(hField);
      }

      if (st.hasBody || !st.headingInfo) {
        const bField = document.createElement('div');
        bField.className = 'inline-tex-field';
        const bLbl = document.createElement('div');
        bLbl.className = 'inline-tex-label';
        bLbl.textContent = st.headingInfo ? '正文 LaTeX' : '对应 LaTeX 源码';
        const area = document.createElement('textarea');
        area.className = 'inline-tex-area';
        area.value = st.bodyVal;
        area.spellcheck = false;
        const lineCnt = (st.bodyVal || '').split('\n').length;
        area.rows = Math.max(4, Math.min(11, lineCnt + 1));
        area.oninput = () => {
          st.bodyVal = area.value;
          st.dirty = true;
          st.discardPending = false;
          st.conflictPending = false;
          const saveB = box.querySelector('.inline-save-btn');
          if (saveB) { saveB.textContent = '💾 保存*'; saveB.classList.add('is-dirty'); }
        };
        area.onkeydown = handleShortcutKey;
        bField.appendChild(bLbl);
        bField.appendChild(area);
        box.appendChild(bField);
      }

      if (st.errorMsg) {
        const errBox = document.createElement('div');
        errBox.className = 'inline-tex-err';
        const errTxt = document.createElement('span');
        errTxt.textContent = `❌ ${st.errorMsg}`;
        errBox.appendChild(errTxt);
        const goBtn = document.createElement('button');
        goBtn.type = 'button';
        goBtn.style.height = '20px';
        goBtn.style.fontSize = '10px';
        goBtn.textContent = '去排错';
        goBtn.onclick = (e) => {
          e.stopPropagation();
          const targetId = st.itemId;
          inlineCardEdit = null;
          setRightPaneMode('tex', targetId, true);
        };
        errBox.appendChild(goBtn);
        box.appendChild(errBox);
      }

      const actRow = document.createElement('div');
      actRow.className = 'inline-tex-actions';
      const leftAct = document.createElement('div');
      leftAct.className = 'inline-tex-actions-left';

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'tex-save-btn inline-save-btn' + (st.dirty ? ' is-dirty' : '');
      saveBtn.disabled = st.saving || st.compiling;
      saveBtn.textContent = st.saving ? '保存中...' : (st.conflictPending ? '⚠ 确认覆盖' : (st.dirty ? '💾 保存*' : '💾 保存'));
      saveBtn.title = '仅写入 .tex 文件，不重新编译 (Ctrl+S)';
      saveBtn.onclick = (e) => { e.stopPropagation(); saveInlineCardEditor(false); };
      leftAct.appendChild(saveBtn);

      const compBtn = document.createElement('button');
      compBtn.type = 'button';
      compBtn.className = 'tex-compile-btn';
      compBtn.disabled = st.saving || st.compiling;
      compBtn.textContent = st.compiling ? '⏳ 编译中...' : '⚡ 保存并编译';
      compBtn.title = '保存并立即编译刷新左侧 PDF，保持当前中文对照不动 (Ctrl+Enter)';
      compBtn.onclick = (e) => { e.stopPropagation(); saveInlineCardEditor(true); };
      leftAct.appendChild(compBtn);

      const rightAct = document.createElement('div');
      rightAct.className = 'inline-tex-actions-right';
      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.textContent = st.discardPending ? '✕ 放弃修改' : '✕ 收起';
      closeBtn.onclick = (e) => { e.stopPropagation(); closeInlineCardEditor(Boolean(st.discardPending)); };
      rightAct.appendChild(closeBtn);

      actRow.appendChild(leftAct);
      actRow.appendChild(rightAct);
      box.appendChild(actRow);
      return box;
    }

    function renderZhPane(preserveScroll = true) {
      const prevScroll = zhList.scrollTop;
      filterAllBtn.classList.toggle('active', zhFilterMode === 'all');
      filterPageBtn.classList.toggle('active', zhFilterMode === 'page');
      if (filterLockedBtn) filterLockedBtn.classList.toggle('active', zhFilterMode === 'locked');
      filterTodoBtn.classList.toggle('active', zhFilterMode === 'todo');
      filterPageBtn.textContent = `仅当前页 (P${currentPage})`;
      autoSyncBtn.classList.toggle('active', autoFollow);
      lastRenderedFilterPage = zhFilterMode === 'page' ? currentPage : null;
      renderLockControls();

      const zhTitleEl = zhPane.querySelector('.zh-title');
      if (zhTitleEl) {
        zhTitleEl.title = (currentZh && currentZh.available && currentZh.title_zh) ? currentZh.title_zh : '';
      }

      if (!currentZh || !currentZh.available) {
        zhCountPill.textContent = '无';
        zhUpdatedAt.textContent = currentZh?.error ? 'JSON 异常' : '未挂载对照';
        zhList.textContent = '';
        const emptyDiv = document.createElement('div');
        emptyDiv.className = 'zh-empty';
        if (currentZh?.error) {
          emptyDiv.textContent = `中文对照 JSON 解析失败：${currentZh.error}`;
        } else {
          emptyDiv.textContent = currentZh?.note || '当前 PDF 暂无中文对照 JSON。';
        }
        zhList.appendChild(emptyDiv);
        return;
      }

      zhUpdatedAt.textContent = `同步 ${currentZh.mtime_str}`;
      const q = zhFilterInput.value.trim().toLowerCase();
      const allItems = currentZh.items || [];
      const filtered = allItems.filter(item => {
        if (zhFilterMode === 'page' && !itemMatchesPage(item, currentPage)) return false;
        if (zhFilterMode === 'locked' && !lockedSet.has(item.id)) return false;
        if (zhFilterMode === 'todo' && !item.is_todo) return false;
        if (q) {
          const hay = `${item.id} ${item.section} ${item.title} ${item.en_preview} ${item.zh} p${item.page}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      lastFilteredIds = filtered.map(it => it.id);
      zhCountPill.textContent = `${filtered.length}/${allItems.length} 段`;
      if (!filtered.length) {
        zhList.textContent = '';
        const emptyDiv = document.createElement('div');
        emptyDiv.className = 'zh-empty';
        emptyDiv.textContent = '当前筛选条件下无匹配段落。';
        zhList.appendChild(emptyDiv);
        updateBatchReviewUi();
        return;
      }

      const frag = document.createDocumentFragment();
      filtered.forEach(item => {
        const isLocked = lockedSet.has(item.id);
        const isPicked = pickedIds.has(item.id);
        const card = document.createElement('article');
        card.className = 'zh-card';
        card.dataset.id = item.id;
        card.dataset.page = String(item.page);
        if (itemMatchesPage(item, currentPage)) card.classList.add('is-current-page');
        if (item.id === selectedZhId) card.classList.add('is-selected');
        if (item.is_todo) card.classList.add('is-todo');
        if (isLocked) card.classList.add('is-locked');
        if (isPicked) card.classList.add('is-picked');
        const itemAuthors = getAuthorAttributionForItem(item);
        if (itemAuthors.length > 0) {
          card.classList.add('has-author');
          card.style.setProperty('--card-author-col', itemAuthors[0].color);
        }

        const metaRow = document.createElement('div');
        metaRow.className = 'zh-card-meta';

        const pickBtn = document.createElement('button');
        pickBtn.type = 'button';
        pickBtn.className = 'card-pick-btn' + (isPicked ? ' is-picked' : '');
        pickBtn.textContent = isPicked ? '✓' : '';
        pickBtn.title = '勾选加入多段联合审校（支持 Shift 连续多选，快捷键 X）';
        pickBtn.setAttribute('aria-label', `勾选 ${item.id}`);
        pickBtn.setAttribute('aria-pressed', isPicked ? 'true' : 'false');
        pickBtn.onclick = (e) => {
          e.stopPropagation();
          togglePickItem(item.id, e.shiftKey);
        };
        metaRow.appendChild(pickBtn);

        const idBadge = document.createElement('span');
        idBadge.className = 'badge badge-id';
        idBadge.textContent = item.id;
        metaRow.appendChild(idBadge);

        const pgBadge = document.createElement('span');
        pgBadge.className = 'badge badge-page';
        pgBadge.textContent = `P${item.page}`;
        metaRow.appendChild(pgBadge);

        if (item.lines) {
          const lnBadge = document.createElement('span');
          lnBadge.className = 'badge badge-lines';
          lnBadge.textContent = item.lines;
          metaRow.appendChild(lnBadge);
        }

        if (item.is_todo) {
          const todoBadge = document.createElement('span');
          todoBadge.className = 'badge badge-todo';
          todoBadge.textContent = 'TODO';
          metaRow.appendChild(todoBadge);
        }

        if (itemAuthors.length > 0) {
          const primaryA = itemAuthors[0];
          const aPill = document.createElement('span');
          aPill.className = 'zh-card-author-pill';
          aPill.style.setProperty('--card-author-border', hexToRgba(primaryA.color, 0.55));
          aPill.style.setProperty('--card-author-bg', hexToRgba(primaryA.color, 0.14));
          itemAuthors.slice(0, 3).forEach(a => {
            const dot = document.createElement('span');
            dot.className = 'author-dot';
            dot.style.background = a.color;
            aPill.appendChild(dot);
          });
          const aTxt = document.createElement('span');
          aTxt.textContent = itemAuthors.length === 1
            ? `${primaryA.user} 改了 ${primaryA.count} 行`
            : itemAuthors.slice(0, 2).map(a => `${a.user}(${a.count})`).join(' · ') + (itemAuthors.length > 2 ? '…' : '');
          aPill.appendChild(aTxt);
          aPill.title = itemAuthors.map(a => `● ${a.user} 修改了 ${a.count} 行`).join('\n') + '\n点击跳源码定位';
          aPill.addEventListener('click', (ev) => {
            ev.stopPropagation();
            jumpToAuthorLocation(primaryA.user, primaryA.file, primaryA.firstLine, primaryA.firstLine, true);
          });
          metaRow.appendChild(aPill);
        }

        const copyBtn = document.createElement('button');
        copyBtn.className = 'copy-id-btn';
        copyBtn.textContent = '复制编号';
        copyBtn.title = `复制 ${item.id} (${item.lines || 'P' + item.page})`;
        copyBtn.onclick = async (e) => {
          e.stopPropagation();
          const tag = `${item.id} (${item.lines || 'P' + item.page})`;
          const ok = await copyTextToClipboard(tag);
          showToast(ok ? `已复制 ${tag}` : `复制失败：${tag}`);
        };
        metaRow.appendChild(copyBtn);

        const isInlineEditing = Boolean(inlineCardEdit && inlineCardEdit.itemId === item.id);
        const editTexBtn = document.createElement('button');
        editTexBtn.className = 'edit-tex-card-btn' + (isInlineEditing ? ' active' : '');
        editTexBtn.textContent = isInlineEditing ? '📝 收起编辑' : '📝 改英文';
        editTexBtn.title = `在当前中文卡片内直接展开标题/正文 LaTeX 编辑框，边看中文和 PDF 边改并一键编译（Shift+点击跳全屏源码）`;
        editTexBtn.onclick = (e) => {
          e.stopPropagation();
          if (e.shiftKey) {
            setRightPaneMode('tex', item.id, true);
          } else {
            toggleInlineCardEditor(item.id);
          }
        };
        metaRow.appendChild(editTexBtn);

        const cmtBtn = document.createElement('button');
        cmtBtn.type = 'button';
        cmtBtn.className = 'edit-tex-card-btn';
        const openForCard = (commentsData && Array.isArray(commentsData.threads))
          ? commentsData.threads.filter(t => t.item_id === item.id && t.status !== 'resolved').length
          : 0;
        cmtBtn.textContent = openForCard > 0 ? `💬 ${openForCard}` : '💬';
        cmtBtn.title = `对 ${item.id} 发表或查看审稿批注`;
        cmtBtn.onclick = (e) => {
          e.stopPropagation();
          const fInfo = currentTex && currentTex.item_files ? currentTex.item_files[item.id] : null;
          let rel = fInfo ? fInfo.rel : '';
          let ls = fInfo && Array.isArray(fInfo.span) ? fInfo.span[0] : null;
          let le = fInfo && Array.isArray(fInfo.span) ? fInfo.span[1] : null;
          if (!rel && typeof item.lines === 'string' && item.lines.includes(':')) {
            rel = item.lines.split(':')[0].trim();
          }
          if (!ls && item.lines) {
            const rng = parseLineRangeFallback(item.lines);
            if (rng) { ls = rng[0]; le = rng[1]; }
          }
          openCommentForTarget({
            item_id: item.id,
            tex_rel: rel,
            line_start: ls,
            line_end: le,
            quote: (item.en_preview || item.title || '').slice(0, 180),
          });
        };
        metaRow.appendChild(cmtBtn);

        const lockBtn = document.createElement('button');
        lockBtn.className = 'lock-card-btn' + (isLocked ? ' is-locked' : '');
        lockBtn.textContent = isLocked ? '🔒 已锁定' : '🔓 锁定';
        lockBtn.title = isLocked ? '点击解锁：解锁后 Agent 才允许修改该段对应的 .tex 源码' : '点击锁定：锁定后 Agent 将被 Hook 拦截，无法擅自修改该段';
        lockBtn.onclick = (e) => {
          e.stopPropagation();
          postLockAction('toggle', [item.id]);
        };
        metaRow.appendChild(lockBtn);

        if (IS_MCP_APP) {
          if (MCP_BRIDGE) {
            mcpCapabilities = MCP_BRIDGE.getCapabilities();
          }
          const ctxBtn = document.createElement('button');
          ctxBtn.className = 'mcp-action-btn mcp-ctx-btn' + (mcpCapabilities.updateModelContext ? '' : ' mcp-cap-hidden');
          ctxBtn.textContent = '📎 对话';
          ctxBtn.title = '打开自定义提问浮层并直发左侧对话（已勾选多段时自动联合带入，快捷键 Alt+C）';
          ctxBtn.onclick = (e) => {
            e.stopPropagation();
            attachContextToAgent(item);
          };
          metaRow.appendChild(ctxBtn);

          const msgBtn = document.createElement('button');
          msgBtn.className = 'mcp-action-btn mcp-msg-btn' + (mcpCapabilities.message ? '' : ' mcp-cap-hidden');
          msgBtn.textContent = '✨ 审校';
          msgBtn.title = '打开审校提问浮层（支持选模板/自定义问题；Shift+点击跳过浮层直接秒发，快捷键 Alt+R）';
          msgBtn.onclick = (e) => {
            e.stopPropagation();
            sendReviewToAgent(item, '', { instant: e.shiftKey });
          };
          metaRow.appendChild(msgBtn);
        }

        const heading = document.createElement('div');
        heading.className = 'zh-card-heading';
        heading.innerHTML = `<span class="sec"></span> · <span class="ttl"></span>`;
        heading.querySelector('.sec').textContent = item.section || '';
        heading.querySelector('.ttl').textContent = item.title || '';

        const enPrev = document.createElement('div');
        enPrev.className = 'zh-en-preview';
        enPrev.textContent = item.en_preview || '';

        const body = document.createElement('div');
        body.className = 'zh-body';
        const sm = item.sent_map;
        if (sm && Array.isArray(sm.zh_tokens) && Array.isArray(sm.en_sents) && sm.en_sents.length > 0) {
          sm.zh_tokens.forEach(tok => {
            if (tok.s === null || tok.s === undefined) {
              body.appendChild(document.createTextNode(tok.t));
            } else {
              const sp = document.createElement('span');
              sp.className = 'zh-sent';
              sp.dataset.itemId = item.id;
              sp.dataset.sidx = String(tok.s);
              sp.textContent = tok.t;
              const mappedEn = (sm.zh_to_en && sm.zh_to_en[tok.s]) ? sm.zh_to_en[tok.s] : [];

              sp.addEventListener('mouseenter', () => {
                if (isMouseDownInZh) return;
                hoverSent = { itemId: item.id, zhIndices: [tok.s], enIndices: mappedEn };
                renderPdfHoverOverlays();
              });
              sp.addEventListener('mouseleave', () => {
                if (isMouseDownInZh) return;
                if (hoverSent && hoverSent.itemId === item.id && hoverSent.zhIndices[0] === tok.s) {
                  hoverSent = null;
                  renderPdfHoverOverlays();
                }
              });
              sp.addEventListener('click', (e) => {
                const sel = window.getSelection();
                if (justDraggedZhSelection || (sel && !sel.isCollapsed && sel.toString().trim().length > 0)) {
                  return;
                }
                e.stopPropagation();
                selectedZhId = item.id;
                suppressAutoFollowBriefly(700);
                const isSameSingle = activeSent
                  && activeSent.itemId === item.id
                  && activeSent.zhIndices.length === 1
                  && activeSent.zhIndices[0] === tok.s;
                if (isSameSingle) {
                  activeSent = null;
                  renderPdfOverlays();
                } else {
                  activeSent = { itemId: item.id, zhIndices: [tok.s], enIndices: mappedEn };
                  const rects = getEnRectsFor(item.id, mappedEn);
                  jumpToPdfRects(rects, item.id, item.page);
                }
                highlightZhCards(false);
                updateZhSentenceClasses();
              });
              body.appendChild(sp);
            }
          });
        } else {
          body.textContent = item.zh || '';
        }

        card.appendChild(metaRow);
        card.appendChild(heading);
        if (item.en_preview || (sm && sm.en_sents && sm.en_sents.length)) card.appendChild(enPrev);
        card.appendChild(body);
        if (isInlineEditing) {
          card.appendChild(buildInlineCardEditorDom(inlineCardEdit));
        }

        card.onclick = () => {
          const sel = window.getSelection();
          if (justDraggedZhSelection || (sel && !sel.isCollapsed && sel.toString().trim().length > 0)) {
            return;
          }
          selectedZhId = item.id;
          activeSent = null;
          suppressAutoFollowBriefly(700);
          jumpToPdfItem(item.id, item.page);
          flashPdfBlock(item.id);
          if (isTexPaneVisible()) {
            jumpToTexItem(item.id, false);
          }
          highlightZhCards(false);
          updateZhSentenceClasses();
        };

        frag.appendChild(card);
      });

      zhList.innerHTML = '';
      zhList.appendChild(frag);
      updateZhSentenceClasses();
      updateBatchReviewUi();
      zhList.scrollTop = preserveScroll ? prevScroll : 0;
    }

    function applyZhTextSelection(commitDomAndScroll = false) {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || sel.rangeCount === 0) return false;
      const rawTxt = sel.toString().trim();
      if (!rawTxt) return false;
      const range = sel.getRangeAt(0);
      if (!zhList.contains(range.commonAncestorContainer)) return false;

      const hitSpans = [];
      zhList.querySelectorAll('.zh-sent').forEach(sp => {
        try {
          if (range.intersectsNode(sp)) hitSpans.push(sp);
        } catch (_) {}
      });
      if (!hitSpans.length) return false;

      const targetItemId = hitSpans[0].dataset.itemId;
      const it = itemById[targetItemId];
      if (!it || !it.sent_map) return false;

      const zhSet = new Set();
      const enSet = new Set();
      hitSpans.forEach(sp => {
        if (sp.dataset.itemId !== targetItemId) return;
        const zIdx = Number(sp.dataset.sidx);
        zhSet.add(zIdx);
        const mapped = (it.sent_map.zh_to_en && it.sent_map.zh_to_en[zIdx]) || [];
        mapped.forEach(eIdx => enSet.add(eIdx));
      });
      const zhIndices = Array.from(zhSet).sort((a, b) => a - b);
      const enIndices = Array.from(enSet).sort((a, b) => a - b);
      if (!enIndices.length) return false;

      selectedZhId = targetItemId;
      activeSent = { itemId: targetItemId, zhIndices, enIndices };
      hoverSent = null;
      renderPdfHoverOverlays();
      renderPdfActiveOverlays();

      if (commitDomAndScroll) {
        suppressAutoFollowBriefly(700);
        highlightZhCards(false);
        updateZhSentenceClasses();
        const rects = getEnRectsFor(targetItemId, enIndices);
        jumpToPdfRects(rects, targetItemId, it.page);
      }
      return true;
    }

    zhList.addEventListener('mousedown', (e) => {
      if (e.target && e.target.closest && e.target.closest('.inline-tex-editor')) return;
      if (e.button === 0) isMouseDownInZh = true;
    });
    window.addEventListener('mouseup', () => {
      if (!isMouseDownInZh) return;
      isMouseDownInZh = false;
      if (applyZhTextSelection(true)) {
        justDraggedZhSelection = true;
        setTimeout(() => { justDraggedZhSelection = false; }, 180);
      }
    });
    document.addEventListener('selectionchange', () => {
      if (isMouseDownInZh) {
        applyZhTextSelection(false);
      }
    });

    function highlightZhCards(scrollToActive = false, ignoreSuppress = false) {
      filterPageBtn.textContent = `仅当前页 (P${currentPage})`;
      const rerenderedPageFilter = (zhFilterMode === 'page' && lastRenderedFilterPage !== currentPage);
      if (rerenderedPageFilter) {
        renderZhPane(false);
      }
      let firstForPage = null;
      zhList.querySelectorAll('.zh-card').forEach(card => {
        const it = itemById[card.dataset.id];
        const isPg = it ? itemMatchesPage(it, currentPage) : (Number(card.dataset.page) === currentPage);
        card.classList.toggle('is-current-page', isPg);
        card.classList.toggle('is-selected', card.dataset.id === selectedZhId);
        if (isPg && !firstForPage) firstForPage = card;
      });
      if (scrollToActive && autoFollow && (ignoreSuppress || !suppressNextAutoFollow) && firstForPage) {
        if (isZhPaneVisible() && !rerenderedPageFilter) {
          const listRect = zhList.getBoundingClientRect();
          const cardRect = firstForPage.getBoundingClientRect();
          if (cardRect.top < listRect.top || cardRect.top > listRect.top + listRect.height * 0.45) {
            scrollChildIntoContainer(zhList, firstForPage, 'start', 'smooth');
          }
        }
        if (isTexPaneVisible()) {
          if (document.activeElement !== texTextarea && currentTex && currentTex.available) {
            jumpToTexItem(firstForPage.dataset.id, false);
          }
        }
      }
    }


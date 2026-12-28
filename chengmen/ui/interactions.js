    function updatePanCursorMode() {
      const active = panMode || spaceHeld;
      viewer.classList.toggle('force-pan', active);
      if (panModeBtn) panModeBtn.classList.toggle('active', panMode);
    }
    function isTextInputTarget(el) {
      if (!el) return false;
      const tag = el.tagName;
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!el.isContentEditable;
    }
    function isInteractiveTarget(el) {
      if (!el) return false;
      const tag = el.tagName;
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A' || !!el.isContentEditable;
    }
    function closeUpdPopoverIfOpen() {
      const up = document.getElementById('updPopover');
      if (up && up.classList.contains('open')) {
        if (typeof clearUpdaterConfirmState === 'function') clearUpdaterConfirmState();
        up.classList.remove('open');
        return true;
      }
      return false;
    }
    function dismissOpenPopoverOnEscape(activeEl) {
      if (isTextInputTarget(activeEl)) return false;
      const cp = document.getElementById('collabPopover');
      if (selActionBar && selActionBar.classList.contains('open')) {
        hideSelectionActionBar();
        return true;
      }
      if (lockPopover && lockPopover.classList.contains('open')) {
        lockPopover.classList.remove('open');
        return true;
      }
      if (cp && cp.classList.contains('open')) {
        cp.classList.remove('open');
        return true;
      }
      if (gitPopover && gitPopover.classList.contains('open')) {
        gitPopover.classList.remove('open');
        return true;
      }
      if (closeUpdPopoverIfOpen()) {
        return true;
      }
      if (toolbarMorePopover && toolbarMorePopover.classList.contains('open')) {
        closeToolbarMorePopover();
        return true;
      }
      return false;
    }
    function stepZhCard(delta) {
      if (!lastFilteredIds.length) return;
      let idx = selectedZhId ? lastFilteredIds.indexOf(selectedZhId) : -1;
      if (idx === -1) {
        idx = delta > 0 ? 0 : lastFilteredIds.length - 1;
      } else {
        idx = Math.max(0, Math.min(lastFilteredIds.length - 1, idx + delta));
      }
      const nextId = lastFilteredIds[idx];
      const it = itemById[nextId];
      if (!it) return;
      jumpToZhItem(nextId, true);
      jumpToPdfItem(nextId, it.page || currentPage);
      flashPdfBlock(nextId);
      if (isTexPaneVisible()) {
        jumpToTexItem(nextId, false);
      }
    }
    function resolveActiveComposerContext() {
      if (isTexPaneVisible() && texTextarea && (document.activeElement === texTextarea || rightPaneMode === 'tex')) {
        syncCursorToTexSpan();
        const cid = activeTexItemId || selectedZhId;
        const it = cid ? itemById[cid] : null;
        const selText = texTextarea.value.slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0).trim();
        return { item: it || null, snippet: selText };
      }
      if (lastSelectionPayload && selActionBar && selActionBar.classList.contains('open')) {
        return { item: lastSelectionPayload.item || null, snippet: lastSelectionPayload.snippet || '' };
      }
      const fallbackId = selectedZhId
        || (currentZh && Array.isArray(currentZh.items) && (currentZh.items.find(it => itemMatchesPage(it, currentPage))?.id || currentZh.items[0]?.id))
        || null;
      return { item: fallbackId ? itemById[fallbackId] : null, snippet: '' };
    }
    if (panModeBtn) {
      panModeBtn.onclick = () => {
        panMode = !panMode;
        updatePanCursorMode();
        showToast(panMode ? '已切换为抓手平移模式' : '已切换为英文划词复制模式');
      };
    }
    if (venueRefsBtn) {
      venueRefsBtn.onclick = () => {
        closeToolbarMorePopover();
        openVenueRefsModal();
      };
    }
    if (reviewVenuePill) {
      reviewVenuePill.onclick = () => {
        closeReviewComposer();
        openVenueRefsModal();
      };
    }
    if (vrCloseBtn) vrCloseBtn.onclick = () => closeVenueRefsModal();
    if (venueRefsModal) {
      venueRefsModal.addEventListener('click', (e) => {
        if (e.target === venueRefsModal) closeVenueRefsModal();
      });
    }
    if (vrSaveBtn) vrSaveBtn.onclick = () => saveVenueRefsFromModal(false);
    if (vrSearchBtn) vrSearchBtn.onclick = () => searchVenueRefsFromModal();
    if (vrAgentCurateBtn) vrAgentCurateBtn.onclick = () => askAgentCurateVenueRefs();
    if (vrRefreshBtn) {
      vrRefreshBtn.onclick = async () => {
        setVrStatus('正在刷新本地参考库...');
        await loadVenueRefs(false);
        renderVenueRefsModal(true);
        setVrStatus('✅ 本地参考库已刷新');
      };
    }
    if (vrSelectTopBtn) {
      vrSelectTopBtn.onclick = () => {
        const quota = Number(vrMinPapersInput ? vrMinPapersInput.value : 12) || 12;
        vrSearchSelectedIds.clear();
        let cnt = 0;
        for (const r of vrSearchResults) {
          if (!r.already_downloaded && cnt < quota) {
            vrSearchSelectedIds.add(r.id);
            cnt += 1;
          }
        }
        renderVrSearchResults();
        showToast(`已勾选前 ${cnt} 篇顶配候选`);
      };
    }
    if (vrDownloadSelectedBtn) vrDownloadSelectedBtn.onclick = () => downloadSelectedSearchRefs();
    if (vrImportLocalBtn) vrImportLocalBtn.onclick = () => importUnregisteredLocalPdfs();
    if (vrKeywordsInput) {
      vrKeywordsInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          searchVenueRefsFromModal();
        }
      });
    }

    window.addEventListener('keydown', (e) => {
      if (isVenueRefsModalOpen()) {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          closeVenueRefsModal();
          return;
        }
        return;
      }
      if (isReviewComposerOpen()) {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          closeReviewComposer();
          return;
        }
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          e.stopPropagation();
          submitReviewComposer();
          return;
        }
        return;
      }

      const keyLower = (typeof e.key === 'string') ? e.key.toLowerCase() : '';
      if (e.altKey && !e.ctrlKey && !e.metaKey) {
        if (e.key === 'ArrowLeft') {
          e.preventDefault();
          goBackJump();
          return;
        }
        if (keyLower === 'c') {
          e.preventDefault();
          const ctx = resolveActiveComposerContext();
          attachContextToAgent(ctx.item, ctx.snippet);
          return;
        }
        if (keyLower === 'r') {
          e.preventDefault();
          const ctx = resolveActiveComposerContext();
          sendReviewToAgent(ctx.item, ctx.snippet);
          return;
        }
        if (keyLower === 'e') {
          e.preventDefault();
          const targetId = activeTexItemId || selectedZhId;
          if (rightPaneMode === 'both') {
            if (texTextarea) texTextarea.focus();
            if (targetId) jumpToTexItem(targetId, true);
          } else {
            setRightPaneMode(rightPaneMode === 'tex' ? 'zh' : 'tex', targetId, rightPaneMode !== 'tex');
          }
          return;
        }
        if (keyLower === '3') {
          e.preventDefault();
          const targetId = activeTexItemId || selectedZhId;
          if (zhVisible && rightPaneMode === 'both') {
            setRightPaneMode(lastTwoColMode || 'zh', targetId, false);
          } else {
            setRightPaneMode('both', targetId, false);
          }
          return;
        }
        if (keyLower === 'v') {
          e.preventDefault();
          if (isVenueRefsModalOpen()) closeVenueRefsModal();
          else openVenueRefsModal();
          return;
        }
        if (keyLower === 'l') {
          e.preventDefault();
          const picked = getOrderedPickedItems();
          if (picked.length > 0) {
            const ids = picked.map(it => it.id);
            const allLocked = ids.every(id => lockedSet.has(id));
            postLockAction(allLocked ? 'unlock' : 'lock', ids);
          } else {
            const cid = activeTexItemId || selectedZhId;
            if (cid && itemById[cid]) {
              postLockAction('toggle', [cid]);
            } else {
              showToast('请先选中一个段落再按 Alt+L 锁定/解锁');
            }
          }
          return;
        }
      }

      if (e.key === 'Escape' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        if (dismissOpenPopoverOnEscape(document.activeElement)) {
          e.preventDefault();
          return;
        }
      }

      if (isInteractiveTarget(document.activeElement)) {
        return;
      }

      if (e.code === 'Space' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        if (!spaceHeld) {
          spaceHeld = true;
          updatePanCursorMode();
        }
        return;
      }

      if (!e.ctrlKey && !e.metaKey && !e.altKey) {
        if (keyLower === 'j') {
          e.preventDefault();
          stepZhCard(1);
          return;
        }
        if (keyLower === 'k') {
          e.preventDefault();
          stepZhCard(-1);
          return;
        }
        if (keyLower === 'x') {
          e.preventDefault();
          const cid = selectedZhId || (lastFilteredIds.length ? lastFilteredIds[0] : null);
          if (cid && itemById[cid]) {
            togglePickItem(cid, e.shiftKey);
          }
          return;
        }
        if (e.key === '[') {
          e.preventDefault();
          jumpToPage(Number(pageInput.value) - 1);
          return;
        }
        if (e.key === ']') {
          e.preventDefault();
          jumpToPage(Number(pageInput.value) + 1);
          return;
        }
        if (e.key === '/' && zhFilterInput) {
          e.preventDefault();
          if (!isZhPaneVisible()) setRightPaneMode('zh');
          zhFilterInput.focus();
          zhFilterInput.select();
          return;
        }
        if (e.key === 'Escape') {
          if (pickedIds.size > 0) {
            clearPickedItems(false);
          }
        }
      }
    }, true);
    window.addEventListener('keyup', (e) => {
      if (e.code === 'Space') {
        spaceHeld = false;
        updatePanCursorMode();
      }
    });
    window.addEventListener('blur', () => {
      spaceHeld = false;
      isMouseDownInZh = false;
      isDragging = false;
      dragSplitterKind = null;
      panState = null;
      viewer.classList.remove('panning');
      splitter.classList.remove('dragging');
      if (splitterTex) splitterTex.classList.remove('dragging');
      document.body.style.userSelect = '';
      updatePanCursorMode();
    });

    viewer.addEventListener('mousedown', (e) => {
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      if (
        vRect
        && (
          e.clientX >= vRect.left + (viewer.clientWidth || 0)
          || e.clientY >= vRect.top + (viewer.clientHeight || 0)
        )
      ) {
        // User clicked native scrollbar track/thumb: cancel any pending restore so it never snaps back
        cancelPendingViewportRestore();
        return;
      }
      const isMiddle = e.button === 1;
      if (e.button !== 0 && !isMiddle) return;
      // Let native browser text selection work when dragging on PDF text (unless in panMode / Space / middle click)
      if (!isMiddle && !panMode && !spaceHeld && e.target && e.target.classList && e.target.classList.contains('pdf-tl-span')) {
        return;
      }
      if (isMiddle) e.preventDefault();
      panState = {
        startX: e.clientX,
        startY: e.clientY,
        scrollLeft: viewer.scrollLeft,
        scrollTop: viewer.scrollTop,
        moved: false,
      };
    });
    window.addEventListener('mousemove', (e) => {
      if (!panState) return;
      const dx = e.clientX - panState.startX;
      const dy = e.clientY - panState.startY;
      if (!panState.moved && Math.hypot(dx, dy) > 4) {
        panState.moved = true;
        cancelPendingViewportRestore();
        viewer.classList.add('panning');
        hoverPill.style.display = 'none';
      }
      if (panState.moved) {
        e.preventDefault();
        viewer.scrollLeft = panState.scrollLeft - dx;
        viewer.scrollTop = panState.scrollTop - dy;
      }
    });
    window.addEventListener('mouseup', () => {
      if (panState) {
        if (panState.moved) {
          suppressNextPdfClick = true;
          setTimeout(() => { suppressNextPdfClick = false; }, 120);
        }
        viewer.classList.remove('panning');
        panState = null;
        return;
      }
      // If user drag-selected English text on the PDF, keep selection intact for Ctrl+C AND sync matching Chinese sentence!
      const sel = window.getSelection();
      if (sel && !sel.isCollapsed && sel.rangeCount > 0 && sel.toString().trim().length > 0) {
        const selText = sel.toString().trim();
        const range = sel.getRangeAt(0);
        if (zhList && zhList.contains(range.commonAncestorContainer)) {
          const ancEl = range.commonAncestorContainer.nodeType === 1
            ? range.commonAncestorContainer
            : range.commonAncestorContainer.parentElement;
          if (ancEl && ancEl.closest && ancEl.closest('.inline-tex-editor')) {
            return;
          }
          if (document.activeElement && document.activeElement.closest && document.activeElement.closest('.inline-tex-editor')) {
            return;
          }
          const cardEl = ancEl ? ancEl.closest?.('.zh-card') : null;
          const matchedItem = cardEl ? itemById[cardEl.dataset.id] : (selectedZhId ? itemById[selectedZhId] : null);
          showSelectionActionBar(range, { item: matchedItem || null, snippet: selText });
          return;
        }
        if (viewer.contains(range.commonAncestorContainer)) {
          suppressNextPdfClick = true;
          setTimeout(() => { suppressNextPdfClick = false; }, 180);
          const hitSpans = [];
          viewer.querySelectorAll('.pdf-tl-span').forEach(sp => {
            try {
              if (range.intersectsNode(sp)) {
                hitSpans.push(sp);
              }
            } catch (_) {}
          });
          let matchedItemObj = null;
          if (hitSpans.length) {
            const zhSet = new Set();
            const enSet = new Set();
            let targetItem = null;
            hitSpans.forEach(sp => {
              const spCard = sp.closest('.page-card');
              const pg = spCard ? Number(spCard.dataset.page) : currentPage;
              const x0 = Number(sp.dataset.x0);
              const x1 = Number(sp.dataset.x1);
              let nx = Number(sp.dataset.nx);
              const ny = Number(sp.dataset.ny);
              const txtLen = (sp.textContent || '').length;
              if (Number.isFinite(x0) && Number.isFinite(x1) && x1 > x0 && txtLen > 0) {
                let sOff = 0;
                let eOff = txtLen;
                const tn = sp.firstChild;
                if (tn && range.startContainer === tn) sOff = Math.max(0, Math.min(txtLen, range.startOffset));
                if (tn && range.endContainer === tn) eOff = Math.max(sOff, Math.min(txtLen, range.endOffset));
                nx = x0 + (((sOff + eOff) / 2) / txtLen) * (x1 - x0);
              }
              const sh = hitTestSentence(pg, nx, ny);
              if (sh) {
                if (!targetItem) targetItem = sh.itemId;
                if (sh.itemId === targetItem) {
                  enSet.add(sh.enIdx);
                  (sh.zhIndices || []).forEach(z => zhSet.add(z));
                }
              }
            });
            if (targetItem && enSet.size > 0) {
              selectedZhId = targetItem;
              activeSent = {
                itemId: targetItem,
                zhIndices: Array.from(zhSet).sort((a, b) => a - b),
                enIndices: Array.from(enSet).sort((a, b) => a - b),
              };
              const targetObj = itemById[targetItem];
              matchedItemObj = targetObj || null;
              if (!zhVisible) {
                zhVisible = true;
                applyLayoutState();
              }
              let needRerender = false;
              if (zhFilterInput.value.trim()) {
                zhFilterInput.value = '';
                needRerender = true;
              }
              if (targetObj && zhFilterMode === 'todo' && !targetObj.is_todo) {
                zhFilterMode = 'all';
                safeStorageSet('paper_zh_filter', 'all');
                scheduleSaveUiState();
                needRerender = true;
              } else if (targetObj && zhFilterMode === 'locked' && !lockedSet.has(targetObj.id)) {
                zhFilterMode = 'all';
                safeStorageSet('paper_zh_filter', 'all');
                scheduleSaveUiState();
                needRerender = true;
              } else if (targetObj && zhFilterMode === 'page' && !itemMatchesPage(targetObj, currentPage)) {
                zhFilterMode = 'all';
                safeStorageSet('paper_zh_filter', 'all');
                scheduleSaveUiState();
                needRerender = true;
              }
              if (needRerender) {
                renderZhPane(false);
              } else {
                highlightZhCards(false);
              }
              renderPdfActiveOverlays();
              updateZhSentenceClasses();
              if (activeSent.zhIndices.length > 0 && isZhPaneVisible()) {
                const targetSpan = zhList.querySelector(
                  `.zh-card[data-id="${CSS.escape(targetItem)}"] .zh-sent[data-sidx="${activeSent.zhIndices[0]}"]`
                );
                if (targetSpan) scrollChildIntoContainer(zhList, targetSpan, 'center', 'smooth');
              }
              if (isTexPaneVisible()) {
                jumpToTexItem(targetItem, false);
              }
            }
          }
          showSelectionActionBar(range, { item: matchedItemObj, snippet: selText });
        }
      }
    });

    zhToggleBtn.onclick = () => {
      if (!zhVisible) {
        setRightPaneMode('zh');
      } else if (rightPaneMode !== 'zh') {
        setRightPaneMode('zh');
      } else {
        zhVisible = false;
        applyLayoutState();
      }
    };
    if (texToggleBtn) {
      texToggleBtn.onclick = () => {
        if (!zhVisible || rightPaneMode !== 'tex') {
          setRightPaneMode('tex', selectedZhId || null, true);
        } else {
          zhVisible = false;
          applyLayoutState();
        }
      };
    }
    if (triColBtn) {
      triColBtn.onclick = () => {
        if (!zhVisible || rightPaneMode !== 'both') {
          setRightPaneMode('both', selectedZhId || activeTexItemId || null, false);
        } else {
          setRightPaneMode(lastTwoColMode || 'zh', activeTexItemId || selectedZhId || null, false);
        }
      };
    }
    if (exitTriColBtn) {
      exitTriColBtn.onclick = () => {
        setRightPaneMode(lastTwoColMode || 'zh', activeTexItemId || selectedZhId || null, false);
      };
    }
    if (paneTabZhBtn) {
      paneTabZhBtn.onclick = () => setRightPaneMode('zh', activeTexItemId || selectedZhId || null, false);
    }
    if (paneTabTexBtn) {
      paneTabTexBtn.onclick = () => setRightPaneMode('tex', selectedZhId || activeTexItemId || null, true);
    }
    if (paneTabBothBtn) {
      paneTabBothBtn.onclick = () => setRightPaneMode('both', selectedZhId || activeTexItemId || null, false);
    }
    if (paneTabCommentsBtn) {
      paneTabCommentsBtn.onclick = () => setRightPaneMode('comments');
    }
    if (paneTabHistoryBtn) {
      paneTabHistoryBtn.onclick = () => setRightPaneMode('history');
    }
    if (exitDiffPdfBtn) {
      exitDiffPdfBtn.onclick = () => exitDiffPdfMode();
    }
    if (commentsFilterOpenBtn) {
      commentsFilterOpenBtn.onclick = () => { commentsFilterMode = 'open'; renderCommentsList(); };
    }
    if (commentsFilterAllBtn) {
      commentsFilterAllBtn.onclick = () => { commentsFilterMode = 'all'; renderCommentsList(); };
    }
    if (commentsRefreshBtn) {
      commentsRefreshBtn.onclick = () => loadComments(false);
    }
    if (commentsExportMdBtn) {
      commentsExportMdBtn.onclick = async () => {
        try {
          const res = await callCommentsApi({ action: 'export_markdown', include_resolved: commentsFilterMode === 'all' });
          if (res && res.markdown && await copyTextToClipboard(res.markdown)) {
            showToast('已复制批注 Markdown 清单到剪贴板');
          } else {
            showToast('导出完成（当前环境不支持剪贴板）');
          }
        } catch (e) {
          showToast('导出批注失败: ' + (e?.message || e));
        }
      };
    }
    if (commentAuthorInput) {
      commentAuthorInput.addEventListener('change', () => {
        const v = commentAuthorInput.value.trim() || 'Author';
        commentAuthorInput.value = v;
        safeStorageSet('paper_comment_author', v);
      });
    }
    if (commentClearTargetBtn) {
      commentClearTargetBtn.onclick = () => {
        commentDraftTarget = null;
        commentDraftExplicitGeneral = true;
        updateCommentComposerTarget();
      };
    }
    if (commentBindActiveBtn) {
      commentBindActiveBtn.onclick = () => {
        commentDraftExplicitGeneral = false;
        syncCommentDraftTargetFromActive(true);
      };
    }
    const submitNewComment = async () => {
      if (!commentNewText) return;
      const txt = commentNewText.value.trim();
      if (!txt) { showToast('请输入批注内容'); return; }
      const author = (commentAuthorInput?.value || 'Author').trim() || 'Author';
      safeStorageSet('paper_comment_author', author);
      if (!commentDraftTarget && !commentDraftExplicitGeneral) {
        commentDraftTarget = buildCommentTargetFromActiveContext();
      }
      const t = commentDraftTarget || {};
      try {
        const res = await callCommentsApi({
          action: 'create_thread',
          item_id: t.item_id || '',
          tex_rel: t.tex_rel || '',
          line_start: t.line_start || null,
          line_end: t.line_end || null,
          quote: t.quote || '',
          author,
          text: txt,
        });
        if (res && res.ok) {
          commentsData = res;
          commentNewText.value = '';
          commentDraftExplicitGeneral = false;
          commentDraftTarget = buildCommentTargetFromActiveContext();
          updateCommentComposerTarget();
          renderCommentsList();
          renderZhPane(true);
          if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          showToast(t.item_id ? `✅ 批注已绑定至 ${t.item_id}` : '✅ 全稿批注已保存');
        }
      } catch (e) {
        showToast('发表批注失败: ' + (e?.message || e));
      }
    };
    if (commentCreateBtn) commentCreateBtn.onclick = submitNewComment;
    if (commentNewText) {
      commentNewText.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submitNewComment(); }
      });
    }
    if (histRefreshBtn) histRefreshBtn.onclick = () => loadHistoryTimeline(false);
    if (histCompareBtn) histCompareBtn.onclick = () => runHistoryCompare();
    if (histDiffPdfBtn) histDiffPdfBtn.onclick = () => runBuildDiffPdf(false);
    if (histMultiAuthorDiffBtn) histMultiAuthorDiffBtn.onclick = () => runBuildDiffPdf(true);
    if (texTreeToggleBtn) {
      texTreeToggleBtn.onclick = () => {
        texTreeVisible = !texTreeVisible;
        applyLayoutState(true);
        requestAnimationFrame(() => {
          renderTexGutter();
          renderTexHighlight();
        });
      };
    }
    if (texSyntaxBtn) {
      texSyntaxBtn.onclick = () => {
        texSyntaxOn = !texSyntaxOn;
        applyLayoutState(true);
        renderTexHighlight();
        showToast(texSyntaxOn ? '已开启 LaTeX 语法高亮' : '已切换为纯文本模式');
      };
    }
    if (texEngineSelect) {
      texEngineSelect.onchange = () => {
        texEngine = texEngineSelect.value || 'auto';
        applyLayoutState(true);
        showToast(`已将编译引擎设为：${texEngine === 'auto' ? 'Auto（自动识别）' : texEngine}`);
      };
    }
    if (texWrapBtn) {
      texWrapBtn.onclick = () => {
        texWrap = !texWrap;
        applyLayoutState(true);
        renderTexGutter();
        renderTexHighlight();
        showToast(texWrap ? '已开启 LaTeX 自动换行' : '已切换为不换行模式');
      };
    }
    if (texFindBtn) {
      texFindBtn.onclick = () => {
        if (texFindBar && texFindBar.classList.contains('open')) closeTexFindBar();
        else openTexFindBar(false);
      };
    }
    if (texFindInput) {
      texFindInput.addEventListener('input', () => recomputeTexFindMatches(true));
      texFindInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (texFindMatches.length) jumpTexFindMatch(texFindCurIdx + (e.shiftKey ? -1 : 1), false);
          else recomputeTexFindMatches(true);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeTexFindBar();
        }
      });
    }
    if (texReplaceInput) {
      texReplaceInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          replaceTexCurrent();
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeTexFindBar();
        }
      });
    }
    if (texFindPrevBtn) texFindPrevBtn.onclick = () => jumpTexFindMatch(texFindCurIdx - 1, false);
    if (texFindNextBtn) texFindNextBtn.onclick = () => jumpTexFindMatch(texFindCurIdx + 1, false);
    if (texFindCaseBtn) {
      texFindCaseBtn.onclick = () => {
        texFindCaseSensitive = !texFindCaseSensitive;
        texFindCaseBtn.classList.toggle('active', texFindCaseSensitive);
        recomputeTexFindMatches(true);
      };
    }
    if (texReplaceOneBtn) texReplaceOneBtn.onclick = () => replaceTexCurrent();
    if (texReplaceAllBtn) texReplaceAllBtn.onclick = () => replaceTexAll();
    if (texFindCloseBtn) texFindCloseBtn.onclick = () => closeTexFindBar();

    if (texNewFileBtn) texNewFileBtn.onclick = () => openTreePrompt('create', 'sections/new_section.tex', '');
    if (texTreeRefreshBtn) texTreeRefreshBtn.onclick = () => loadProjectFiles(true);
    if (texTreePromptOk) texTreePromptOk.onclick = () => submitTreePrompt();
    if (texTreePromptCancel) texTreePromptCancel.onclick = () => closeTreePrompt();
    if (texTreePromptInput) {
      texTreePromptInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submitTreePrompt(); }
        else if (e.key === 'Escape') { e.preventDefault(); closeTreePrompt(); }
      });
    }
    if (texUploadAssetBtn && texUploadInput) {
      texUploadAssetBtn.onclick = () => {
        texUploadInput.value = '';
        texUploadInput.click();
      };
      texUploadInput.onchange = () => {
        const f = texUploadInput.files && texUploadInput.files[0];
        if (f) uploadProjectAssetFile(f);
      };
    }
    if (texFileTree) {
      texFileTree.addEventListener('dragover', (e) => {
        e.preventDefault();
        texFileTree.classList.add('drop-hover');
      });
      texFileTree.addEventListener('dragleave', () => texFileTree.classList.remove('drop-hover'));
      texFileTree.addEventListener('drop', (e) => {
        e.preventDefault();
        texFileTree.classList.remove('drop-hover');
        const files = e.dataTransfer && e.dataTransfer.files;
        if (files && files.length) {
          Array.from(files).slice(0, 5).forEach(f => uploadProjectAssetFile(f));
        }
      });
    }
    if (texAssetCloseBtn) texAssetCloseBtn.onclick = () => closeAssetPreview();
    if (texAssetCopyBtn) {
      texAssetCopyBtn.onclick = () => {
        if (!currentAssetSnippet) return;
        copyTextToClipboard(currentAssetSnippet).then(ok => showToast(ok ? '已复制 \\includegraphics 代码' : currentAssetSnippet));
      };
    }
    if (texAssetInsertBtn) {
      texAssetInsertBtn.onclick = () => {
        if (!currentAssetSnippet || !texTextarea || !currentTex || !currentTex.available) return;
        if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
          showToast('当前为只读权限，无法插入代码');
          return;
        }
        const start = texTextarea.selectionStart || 0;
        const end = texTextarea.selectionEnd || 0;
        texTextarea.focus({ preventScroll: true });
        texTextarea.setRangeText(currentAssetSnippet, start, end, 'end');
        texDirty = true;
        texConflictPending = false;
        updateTexStatusHeader();
        scheduleRenderTexGutter(100);
        scheduleRenderTexHighlight(20);
        if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
        showToast('已在光标处插入图片代码');
      };
    }
    if (texDiagToggleBtn) {
      texDiagToggleBtn.onclick = () => {
        const nextOpen = !lastCompileDiag.open;
        renderTexDiagnostics([], [], lastCompileDiag.diagnostics, lastCompileDiag.logTail, nextOpen);
      };
    }
    if (texGutter) {
      texGutter.addEventListener('dblclick', (e) => {
        const row = e.target && e.target.closest ? e.target.closest('.tex-gutter-ln') : null;
        if (!row) return;
        const ln = Number(row.dataset.line);
        if (Number.isInteger(ln) && ln >= 1) {
          runSynctexForward(ln);
        }
      });
    }
    if (texFileSelect) {
      texFileSelect.onchange = async () => {
        const nextRel = texFileSelect.value;
        const curRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
        if (!nextRel || nextRel === curRel) return;
        if (texDirty) {
          texFileSelect.value = curRel;
          showToast(`当前 ${curRel} 有未保存修改，请先按 Ctrl+S 保存或点「重读」放弃后再切换文件`);
          return;
        }
        await loadTex(false, false, nextRel);
        if (currentTex?.tex_rel === nextRel) showToast(`已切换至 ${nextRel}`);
        else texFileSelect.value = currentTex?.tex_rel || curRel;
      };
    }
    if (texJumpSelect) {
      texJumpSelect.onchange = () => {
        const val = texJumpSelect.value;
        if (!val) return;
        jumpToTexItem(val, true);
        const it = itemById[val];
        if (it) jumpToPdfItem(val, it.page || currentPage);
      };
    }
    if (texAttachBtn) {
      texAttachBtn.onclick = () => {
        syncCursorToTexSpan();
        const cid = activeTexItemId || selectedZhId;
        const it = cid ? itemById[cid] : null;
        const selText = texTextarea ? texTextarea.value.slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0).trim() : '';
        attachContextToAgent(it || null, selText);
      };
    }
    if (texReviewBtn) {
      texReviewBtn.onclick = (e) => {
        syncCursorToTexSpan();
        const cid = activeTexItemId || selectedZhId;
        const it = cid ? itemById[cid] : null;
        const selText = texTextarea ? texTextarea.value.slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0).trim() : '';
        sendReviewToAgent(it || null, selText, { instant: e.shiftKey });
      };
    }
    if (texJumpPdfBtn) {
      texJumpPdfBtn.onclick = () => runSynctexForward();
    }
    if (texReloadDiskBtn) {
      texReloadDiskBtn.onclick = () => loadTex(true, false);
    }
    if (texSaveBtn) {
      texSaveBtn.onclick = () => saveTexContent(false);
    }
    if (texCompileBtn) {
      texCompileBtn.onclick = () => saveAndCompileTex();
    }
    if (texSearchInput) {
      texSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          runTexSearch(e.shiftKey);
        } else if (e.key === 'Escape') {
          texSearchInput.value = '';
          if (texTextarea) texTextarea.focus();
        }
      });
    }
    if (texTextarea) {
      texTextarea.addEventListener('scroll', () => {
        if (texGutter) texGutter.scrollTop = texTextarea.scrollTop;
        syncTexHighlightScroll();
        if (texAcState) closeTexAutocomplete();
      }, { passive: true });
      texTextarea.addEventListener('input', () => {
        texDirty = true;
        texConflictPending = false;
        updateTexStatusHeader();
        scheduleRenderTexGutter(120);
        scheduleRenderTexHighlight(25);
        syncCursorToTexSpan();
        updateTexAutocomplete(false);
        if (texFindBar && texFindBar.classList.contains('open')) recomputeTexFindMatches(false);
        if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      });
      texTextarea.addEventListener('click', () => {
        closeTexAutocomplete();
        syncCursorToTexSpan();
        if (typeof collabScheduleCursorBroadcast === 'function') collabScheduleCursorBroadcast();
      });
      texTextarea.addEventListener('blur', () => {
        setTimeout(() => closeTexAutocomplete(), 160);
      });
      texTextarea.addEventListener('keyup', (e) => {
        if (e.key.startsWith('Arrow') || e.key === 'Home' || e.key === 'End' || e.key === 'PageUp' || e.key === 'PageDown' || e.key === 'Enter') {
          syncCursorToTexSpan();
          if (typeof collabScheduleCursorBroadcast === 'function') collabScheduleCursorBroadcast();
          if (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End') {
            closeTexAutocomplete();
          }
        }
      });
      texTextarea.addEventListener('keydown', (e) => {
        if (texAcState && texAcState.items.length) {
          if (e.key === 'ArrowDown') {
            e.preventDefault();
            texAcState.activeIdx = (texAcState.activeIdx + 1) % texAcState.items.length;
            renderTexAcPopup();
            return;
          }
          if (e.key === 'ArrowUp') {
            e.preventDefault();
            texAcState.activeIdx = (texAcState.activeIdx - 1 + texAcState.items.length) % texAcState.items.length;
            renderTexAcPopup();
            return;
          }
          if (e.key === 'Enter' || e.key === 'Tab') {
            e.preventDefault();
            acceptTexAutocomplete();
            return;
          }
          if (e.key === 'Escape') {
            e.preventDefault();
            closeTexAutocomplete();
            return;
          }
        }
        if (e.ctrlKey && e.code === 'Space') {
          e.preventDefault();
          updateTexAutocomplete(true);
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          saveTexContent(false);
          return;
        }
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          saveAndCompileTex();
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 'j' || e.key === 'J')) {
          e.preventDefault();
          runSynctexForward();
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 'f' || e.key === 'F')) {
          e.preventDefault();
          openTexFindBar(false);
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 'h' || e.key === 'H')) {
          e.preventDefault();
          openTexFindBar(true);
          return;
        }
        if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
          e.preventDefault();
          if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
            return;
          }
          const start = texTextarea.selectionStart || 0;
          const end = texTextarea.selectionEnd || 0;
          texTextarea.setRangeText('  ', start, end, 'end');
          texDirty = true;
          texConflictPending = false;
          updateTexStatusHeader();
          scheduleRenderTexGutter(120);
          scheduleRenderTexHighlight(20);
          if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
        }
      });
    }
    function positionPopoverBelow(btn, pop) {
      if (!btn || !pop) return;
      const rect = btn.getBoundingClientRect();
      const vw = window.innerWidth || document.documentElement.clientWidth || 800;
      const vh = window.innerHeight || document.documentElement.clientHeight || 600;
      const popW = Math.min(pop.offsetWidth || 356, vw - 16);
      let left = rect.left;
      if (left + popW > vw - 8) left = rect.right - popW;
      left = Math.max(8, Math.min(vw - popW - 8, left));
      const availBelow = Math.max(0, vh - rect.bottom - 14);
      const availAbove = Math.max(0, rect.top - 14);
      let top = rect.bottom + 6;
      let maxH = availBelow;
      if (availBelow < 240 && availAbove > availBelow) {
        maxH = availAbove;
        const estH = Math.min(pop.scrollHeight || 280, Math.max(140, availAbove));
        top = Math.max(8, rect.top - estH - 6);
      } else {
        top = Math.max(8, Math.min(vh - 90, rect.bottom + 6));
      }
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
      pop.style.maxHeight = `${Math.max(140, Math.floor(maxH))}px`;
      pop.style.overflowY = 'auto';
      pop.style.right = 'auto';
    }
    if (toolbarMoreBtn && toolbarMorePopover) {
      toolbarMoreBtn.onclick = (e) => {
        e.stopPropagation();
        if (gitPopover) gitPopover.classList.remove('open');
        if (lockPopover) lockPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        closeUpdPopoverIfOpen();
        const opening = !toolbarMorePopover.classList.contains('open');
        toolbarMorePopover.classList.toggle('open', opening);
        toolbarMoreBtn.classList.toggle('active', opening);
        if (opening) {
          positionPopoverBelow(toolbarMoreBtn, toolbarMorePopover);
        }
      };
      toolbarMorePopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => closeToolbarMorePopover());
    }
    if (gitMenuBtn && gitPopover) {
      gitMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (lockPopover) lockPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        closeUpdPopoverIfOpen();
        const opening = !gitPopover.classList.contains('open');
        gitPopover.classList.toggle('open', opening);
        if (opening) {
          positionPopoverBelow(gitMenuBtn, gitPopover);
          loadGitStatus(false);
        }
      };
      gitPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => gitPopover.classList.remove('open'));
    }
    if (gitRefreshBtn) gitRefreshBtn.onclick = () => loadGitStatus(false);
    if (gitPullBtn) gitPullBtn.onclick = () => runGitPull();
    if (gitDiffBtn) gitDiffBtn.onclick = () => runGitDiff();
    if (gitPushBtn) gitPushBtn.onclick = () => runGitPush();
    if (gitCommitMsg) {
      gitCommitMsg.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); runGitPush(); }
      });
    }
    splitDirBtn.onclick = () => {
      splitDir = splitDir === 'row' ? 'col' : 'row';
      zhPane.style.flex = '0 0 42%';
      viewer.style.flex = '1 1 58%';
      applyLayoutState();
    };
    [filterAllBtn, filterPageBtn, filterLockedBtn, filterTodoBtn].forEach(btn => {
      if (!btn) return;
      btn.onclick = () => {
        zhFilterMode = btn.dataset.filter;
        safeStorageSet('paper_zh_filter', zhFilterMode);
        scheduleSaveUiState();
        renderZhPane(false);
      };
    });
    if (pdfLockMarkBtn) {
      pdfLockMarkBtn.classList.toggle('active', showPdfLockMarks);
      pdfLockMarkBtn.onclick = () => {
        showPdfLockMarks = !showPdfLockMarks;
        safeStorageSet('paper_pdf_lock_marks', showPdfLockMarks ? '1' : '0');
        scheduleSaveUiState();
        pdfLockMarkBtn.classList.toggle('active', showPdfLockMarks);
        renderPdfLockOverlays();
        showToast(showPdfLockMarks ? '已开启左侧 PDF 细锁边条' : '已隐藏左侧 PDF 锁标（保持纯净 PDF 排版视图）');
      };
    }
    if (authorColorBtn) {
      authorColorBtn.classList.toggle('active', authorEditsState.enabled);
      authorColorBtn.onclick = () => {
        const hasAuthors = (authorEditsState.authors || []).length > 0;
        if (authorEditsState.enabled && !hasAuthors && !authorEditsState.pinned) {
          authorEditsState.pinned = true;
          renderAuthorLegendBar();
          loadAuthorEdits('get', true);
          showToast('🎨 已展开多人改动着色栏：协同编辑自动分色，或点击「⎇ 按Git作者」查看 Git 作者分色');
          return;
        }
        authorEditsState.enabled = !authorEditsState.enabled;
        authorEditsState.pinned = authorEditsState.enabled;
        safeStorageSet('paper_author_colors', authorEditsState.enabled ? '1' : '0');
        refreshAuthorAttributionViews();
        if (authorEditsState.enabled && !hasAuthors) loadAuthorEdits('get', true);
        showToast(authorEditsState.enabled ? '🎨 已开启多人改动分色视图' : '已暂时隐藏多人改动分色（保持纯净排版视图）');
      };
    }
    if (authorModeCollabBtn) {
      authorModeCollabBtn.onclick = () => {
        authorEditsState.enabled = true;
        authorEditsState.pinned = true;
        loadAuthorEdits('get', false);
      };
    }
    if (authorModeGitBtn) {
      authorModeGitBtn.onclick = () => {
        authorEditsState.enabled = true;
        authorEditsState.pinned = true;
        loadAuthorEdits('git_blame', false);
      };
    }
    if (authorDiffPdfBtn) {
      authorDiffPdfBtn.onclick = () => runBuildDiffPdf(true);
    }
    if (authorClearBtn) {
      authorClearBtn.onclick = () => loadAuthorEdits('clear', false);
    }
    if (authorLegendHideBtn) {
      authorLegendHideBtn.onclick = () => {
        authorEditsState.enabled = false;
        authorEditsState.pinned = false;
        safeStorageSet('paper_author_colors', '0');
        refreshAuthorAttributionViews();
        showToast('已隐藏多人改动分色（可再次点工具栏「🎨 改动着色」开启）');
      };
    }
    if (lockMenuBtn && lockPopover) {
      lockMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (gitPopover) gitPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        closeUpdPopoverIfOpen();
        lockPopover.classList.toggle('open');
        if (lockPopover.classList.contains('open')) {
          renderLockControls();
          positionPopoverBelow(lockMenuBtn, lockPopover);
        }
      };
      lockPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => lockPopover.classList.remove('open'));
    }
    if (lockModeDenyBtn) {
      lockModeDenyBtn.onclick = () => postLockAction('set_mode', [], 'deny');
    }
    if (lockModeAskBtn) {
      lockModeAskBtn.onclick = () => postLockAction('set_mode', [], 'force_ask');
    }
    autoSyncBtn.onclick = () => {
      autoFollow = !autoFollow;
      safeStorageSet('paper_zh_follow', autoFollow ? '1' : '0');
      scheduleSaveUiState();
      autoSyncBtn.classList.toggle('active', autoFollow);
      showToast(autoFollow ? '已开启滚动跟随' : '已暂停滚动跟随');
    };
    zhFilterInput.addEventListener('input', () => renderZhPane(false));
    document.getElementById('reloadBtn').onclick = async () => {
      closeToolbarMorePopover();
      fileSwitchEpoch += 1;
      if (metaAbortCtrl) metaAbortCtrl.abort();
      if (zhAbortCtrl) zhAbortCtrl.abort();
      if (textAbortCtrl) textAbortCtrl.abort();
      const hasActiveMeta = Boolean(currentMeta);
      if (hasActiveMeta && isViewerLayoutVisible()) {
        captureViewerScrollAnchor();
      }
      const refreshEpoch = fileSwitchEpoch;
      const metaRead = loadMeta(hasActiveMeta, false, true);
      const reads = [metaRead, loadZh(false)];
      if (isTexPaneVisible() && !texDirty) {
        loadTex(false, false);
      }
      const results = await Promise.all(reads);
      if (refreshEpoch === fileSwitchEpoch && !sessionLost) {
        showToast(results.every(Boolean) ? '已刷新 PDF 与右侧面板' : '刷新未完成，请等待编译结束后重试');
      }
    };
    document.getElementById('searchBtn').onclick = () => {
      runSearch();
      if (searchInput && searchInput.value.trim()) closeToolbarMorePopover();
    };
    searchInput.addEventListener('keydown', e => {
      if (e.key === 'Enter') {
        runSearch();
        if (searchInput.value.trim()) closeToolbarMorePopover();
      }
      if (e.key === 'Escape') {
        if (searchInput.value) {
          searchInput.value = '';
          runSearch();
        } else {
          closeToolbarMorePopover();
          searchInput.blur();
        }
      }
    });
    viewer.addEventListener('scroll', updateCurrentPageOnScroll, { passive: true });
    window.addEventListener('resize', () => {
      if (!flushPendingViewportRestore() && zoomMode === 'fit') {
        applyZoom({ preserveScroll: true, skipIfHidden: true });
      }
      if (isTexPaneVisible()) {
        scheduleRenderTexGutter(80);
        scheduleRenderTexHighlight(60);
      }
      if (gitPopover && gitPopover.classList.contains('open')) positionPopoverBelow(gitMenuBtn, gitPopover);
      if (lockPopover && lockPopover.classList.contains('open')) positionPopoverBelow(lockMenuBtn, lockPopover);
      if (toolbarMorePopover && toolbarMoreBtn && toolbarMorePopover.classList.contains('open')) positionPopoverBelow(toolbarMoreBtn, toolbarMorePopover);
      const cp = document.getElementById('collabPopover');
      const cb = document.getElementById('collabMenuBtn');
      if (cp && cb && cp.classList.contains('open')) positionPopoverBelow(cb, cp);
      const up = document.getElementById('updPopover');
      const ub = document.getElementById('updMenuBtn');
      if (up && ub && up.classList.contains('open')) positionPopoverBelow(ub, up);
    });
    if (typeof ResizeObserver !== 'undefined') {
      let _roTexLastW = 0;
      let _roTexLastH = 0;
      if (texTextarea) {
        const texRo = new ResizeObserver(() => {
          if (!isTexPaneVisible()) return;
          const cw = texTextarea.clientWidth || 0;
          const ch = texTextarea.clientHeight || 0;
          if (cw === _roTexLastW && ch === _roTexLastH) return;
          _roTexLastW = cw;
          _roTexLastH = ch;
          scheduleRenderTexGutter(50);
          scheduleRenderTexHighlight(40);
        });
        texRo.observe(texTextarea);
      }
      let _roViewerLastW = 0;
      if (viewer) {
        const viewerRo = new ResizeObserver(() => {
          if (!isViewerLayoutVisible()) return; // Hidden or vertically collapsed pane: never shrink or clobber scrollTop
          const vw = viewer.clientWidth || 0;
          lastValidViewerWidth = vw;
          if (flushPendingViewportRestore()) {
            _roViewerLastW = vw;
            return;
          }
          const needsFitSync = zoomMode === 'fit' && cardsNeedZoomSync();
          if (vw === _roViewerLastW && !needsFitSync) return;
          _roViewerLastW = vw;
          if (zoomMode === 'fit') applyZoom({ preserveScroll: true, skipIfHidden: true });
        });
        viewerRo.observe(viewer);
      }
    }

    function scheduleNextPoll() {
      if (pollTimer) clearTimeout(pollTimer);
      const isRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
      const intervalMs = isRemote ? 12000 : (IS_MCP_APP ? 3000 : 1500);
      pollTimer = setTimeout(async () => {
        if (!sessionLost && !document.hidden && (!IS_MCP_APP || currentPdfPath || currentFile)) {
          const [loaded] = await Promise.all([loadMeta(true, true), loadZh(true)]);
          if (loaded && IS_MCP_APP && !sessionLost) ensureMcpPageLoaded(currentPage, 2);
        }
        scheduleNextPoll();
      }, intervalMs);
    }
    function forceTearDownStaleWs(staleWs, reason = 'stale socket') {
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (staleWs) {
        try {
          staleWs.onopen = null;
          staleWs.onmessage = null;
          staleWs.onerror = null;
          staleWs.onclose = null;
        } catch (_) {}
        try { staleWs.close(4000, reason); } catch (_) {}
        if (collabState.ws === staleWs) collabState.ws = null;
      }
      collabState.connected = false;
      collabState.inFlight = null;
      if (!collabState.manualDisconnect && typeof scheduleWsReconnect === 'function') {
        scheduleWsReconnect({ silent: true, immediate: true });
      }
    }

    function rescueCollabConnectionNow() {
      if (typeof collabState === 'undefined' || !collabState || collabState.manualDisconnect) return;
      if (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.busy) return;
      if (collabState.transport === 'relay') {
        if (collabState.connected && typeof collabState.relayWakePoll === 'function') {
          collabState.relayWakePoll();
        } else if (!collabState.connected && collabState.token && collabState.apiBase) {
          // Only intervene if waiting in backoff timer or previously paused; never clobber an in-flight handshake
          if (collabState.connecting && !collabState.reconnectTimer) return;
          if (collabState.reconnectTimer) {
            clearTimeout(collabState.reconnectTimer);
            collabState.reconnectTimer = null;
          }
          // Preserve offline visibility (never reset >=2 back to 0 so we don't flash a fake green badge while offline)
          const curAttempt = collabState.relayReconnectAttempt || 0;
          if (curAttempt >= 36) {
            collabState.relayReconnectAttempt = 33; // Grant 3 fresh attempts when resuming from paused
          } else if (curAttempt >= 2 || collabState.relayReconnectToastShown) {
            collabState.relayReconnectAttempt = Math.max(2, curAttempt);
          }
          collabState.relaySilentReconnect = false;
          collabState.connecting = true;
          collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
          connectCollabViaRelay(collabState.connectEpoch);
        }
        return;
      }
      if (collabState.transport === 'ws' && collabState.wsUrl && collabState.token) {
        if (collabState.connected && collabState.ws) {
          if (collabState.ws.readyState === WebSocket.OPEN) {
            const idleMs = Date.now() - (collabState.wsLastActivityAt || 0);
            if (collabState.wsLastActivityAt && idleMs > 90000) {
              forceTearDownStaleWs(collabState.ws, 'resume stale socket');
            } else {
              try { collabState.ws.send(JSON.stringify({ type: 'ping', ts: Date.now() })); } catch (_) {}
            }
          } else if (typeof scheduleWsReconnect === 'function') {
            scheduleWsReconnect({ silent: true, immediate: true });
          }
        } else if (!collabState.connected && typeof openCollabWebSocket === 'function') {
          if (collabState.connecting && !collabState.reconnectTimer) return;
          if (collabState.reconnectTimer) {
            clearTimeout(collabState.reconnectTimer);
            collabState.reconnectTimer = null;
          }
          const curAttempt = collabState.wsReconnectAttempt || 0;
          if (curAttempt >= 36) {
            collabState.wsReconnectAttempt = 33; // Grant 3 fresh attempts when resuming from paused
          } else if (curAttempt >= 2 || collabState.wsReconnectToastShown) {
            collabState.wsReconnectAttempt = Math.max(2, curAttempt);
          }
          collabState.wsSilentReconnect = false;
          collabState.connecting = true;
          collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
          openCollabWebSocket(collabState.connectEpoch, { isReconnect: true });
        }
      }
    }
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) {
        requestAnimationFrame(() => {
          syncViewportAfterLayoutChange();
        });
        if (!IS_MCP_APP || currentPdfPath || currentFile) {
          loadMeta(true, true);
          loadZh(true);
        }
        rescueCollabConnectionNow();
      } else if (
        typeof collabState !== 'undefined'
        && collabState
        && collabState.connected
        && collabState.transport === 'relay'
        && typeof collabState.relayWakePoll === 'function'
      ) {
        // Immediately notify server of hidden=true transition before entering 20s background keepalive
        collabState.relayWakePoll();
      }
    });
    window.addEventListener('online', () => {
      rescueCollabConnectionNow();
    });
    window.__CHENGMEN_SKIP_BG_SYNC__ = () => Boolean(
      hasPendingPaperEdits()
      || (typeof diffPdfState !== 'undefined' && diffPdfState && diffPdfState.active)
      || (typeof projectPickerState !== 'undefined' && projectPickerState && projectPickerState.autoSwitchByWorkspace === false)
    );

    applyLayoutState(false);
    if (IS_MCP_APP) {
      if (!MCP_BRIDGE) {
        showEmptyGuide('未检测到 MCP 桥接模块，请在 Antigravity 中通过 open_paper 打开。');
      } else {
        let receivedInitialToolInput = false;
        let receivedInitialToolResult = false;
        let lastInputArgs = null;
        let startupFallbackTimer = null;
        const cancelStartupFallback = () => {
          if (startupFallbackTimer) {
            clearTimeout(startupFallbackTimer);
            startupFallbackTimer = null;
          }
        };
        const runStartupStateFallback = async (overrideArgs = null) => {
          startupFallbackTimer = null;
          if (receivedInitialToolResult || currentMeta) return;
          try {
            const st = await MCP_BRIDGE.callTool('app_get_state', {}, 8);
            if (receivedInitialToolResult || currentMeta) return;
            if (st) {
              if (Array.isArray(st.recent_papers)) recentPapers = st.recent_papers;
              if (st.ui_state && !hasHydratedUiState) hydrateUiState(st.ui_state);
            }
            const explicit = overrideArgs?.pdf_path || overrideArgs?.paper_dir || overrideArgs?.file;
            const reqPdf = explicit ? overrideArgs.pdf_path : st?.last_pdf;
            const reqDir = overrideArgs?.paper_dir;
            // The server restores a previous companion only for the same PDF.
            const reqZh = overrideArgs?.zh_path || (!explicit ? st?.last_zh : undefined);
            if (explicit || reqPdf) {
              try {
                const payload = await MCP_BRIDGE.callTool(
                  'app_select_paper',
                  {
                    pdf_path: reqPdf || undefined,
                    paper_dir: reqDir || undefined,
                    file: (overrideArgs && overrideArgs.file) || undefined,
                    zh_path: reqZh,
                    jump_id: (overrideArgs && overrideArgs.jump_id) || undefined,
                    page: (overrideArgs && overrideArgs.page) || undefined,
                  },
                  8,
                );
                if (receivedInitialToolResult || currentMeta) return;
                if (payload && payload.has_paper !== false && !payload.error) {
                  await applyOpenPaperPayload(payload);
                } else {
                  showEmptyGuide();
                }
              } catch (_) {
                if (!receivedInitialToolResult && !currentMeta) showEmptyGuide();
              }
            } else {
              showEmptyGuide();
            }
          } catch (_) {
            if (!receivedInitialToolResult && !currentMeta) showEmptyGuide();
          }
        };
        applyCapabilityVisibility();
        MCP_BRIDGE.onToolInput((params) => {
          receivedInitialToolInput = true;
          cancelStartupFallback();
          const args = params?.arguments || params || {};
          lastInputArgs = args;
          if (args.pdf_path || args.paper_dir) {
            showToast('正在加载论文...');
          }
          // Safety fallback in case host omitted an oversized historical CallToolResult
          if (!receivedInitialToolResult) {
            startupFallbackTimer = setTimeout(() => runStartupStateFallback(lastInputArgs), 1200);
          }
        });
        MCP_BRIDGE.onToolResult((result) => {
          const sc = result?.structuredContent ?? result;
          if (result?.isError || sc?.error) {
            cancelStartupFallback();
            receivedInitialToolResult = true;
            const message = sc?.error || result.content?.[0]?.text || '无法加载论文，请重新选择文件';
            if (currentMeta) showToast(message);
            else showEmptyGuide(message);
            return;
          }
          // A text-only reply is not an open payload. Keep the pending recovery
          // timer so the panel can still resolve the original request.
          if (!(sc?.meta || sc?.pdf_path || sc?.file || sc?.has_paper === false)) return;
          receivedInitialToolResult = true;
          cancelStartupFallback();
          applyOpenPaperPayload(sc);
        });
        MCP_BRIDGE.onHostContextChanged(() => {
          applyCapabilityVisibility();
        });
        const resumed = window.__cmPanel?.resume;
        MCP_BRIDGE.ready.then(async () => {
          applyCapabilityVisibility();
          scheduleNextPoll();
          if (resumed?.payload && !receivedInitialToolResult) {
            receivedInitialToolResult = true;
            cancelStartupFallback();
            zhFilterInput.value = resumed.filter;
            await applyOpenPaperPayload(resumed.payload);
            if (currentPdfPath !== resumed.payload.pdf_path) return;
            selectedZhId = resumed.selectedZhId;
            activeSent = resumed.activeSent;
            currentPage = resumed.page;
            if (resumed.anchor) restoreViewerScrollAnchor(resumed.anchor);
            ensureMcpPageLoaded(resumed.page);
            highlightZhCards(false);
            updateZhSentenceClasses();
            renderPdfOverlays();
            zhList.scrollTop = resumed.zhScroll;
            showToast(`当前侧栏已更新至 v${VIEWER_UI_VERSION}`);
            return;
          }
          if (receivedInitialToolInput || receivedInitialToolResult || currentMeta) return;
          startupFallbackTimer = setTimeout(() => runStartupStateFallback(null), 350);
        }).catch((err) => {
          console.error('[chengmen] MCP bridge connect failed:', err);
          showEmptyGuide('未检测到 MCP 宿主连接，请在 Antigravity 中通过 open_paper 打开。');
        });
      }
    } else {
      Promise.all([loadMeta(false, false), loadZh(false)]).finally(scheduleNextPoll);
    }


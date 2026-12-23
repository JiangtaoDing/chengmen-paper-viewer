    // ---- Phase 2: Threaded Review Comments, Version History & Diff PDF Mode ----
    function renderColorizedDiffInto(preEl, diffText) {
      if (!preEl) return;
      preEl.textContent = '';
      const frag = document.createDocumentFragment();
      const txt = diffText || '（无文本改动 Diff）';
      txt.split('\n').forEach((ln, idx, arr) => {
        const sp = document.createElement('span');
        if (ln.startsWith('+') && !ln.startsWith('+++')) sp.className = 'git-diff-add';
        else if (ln.startsWith('-') && !ln.startsWith('---')) sp.className = 'git-diff-del';
        else if (ln.startsWith('@@') || ln.startsWith('diff --git')) sp.className = 'git-diff-hunk';
        sp.textContent = ln + (idx < arr.length - 1 ? '\n' : '');
        frag.appendChild(sp);
      });
      preEl.appendChild(frag);
      preEl.classList.add('open');
    }

    function buildCommentTargetFromActiveContext() {
      const id = selectedZhId || (activeSent && activeSent.itemId) || '';
      if (!id || !itemById[id]) return null;
      const it = itemById[id];
      const fInfo = (currentTex && currentTex.item_files) ? currentTex.item_files[id] : null;
      const span = (fInfo && Array.isArray(fInfo.span)) ? fInfo.span : getSpanForItem(id, false);
      let quote = '';
      if (activeSent && activeSent.itemId === id && Array.isArray(activeSent.enIndices) && activeSent.enIndices.length && it.sent_map && Array.isArray(it.sent_map.en_sents)) {
        quote = activeSent.enIndices
          .map(idx => (it.sent_map.en_sents[idx] && it.sent_map.en_sents[idx].text) || '')
          .filter(Boolean)
          .join(' ')
          .trim()
          .slice(0, 240);
      }
      if (!quote && it.en_preview) {
        quote = String(it.en_preview).trim().slice(0, 200);
      }
      return {
        item_id: id,
        tex_rel: (fInfo && fInfo.rel) ? fInfo.rel : (currentTex && currentTex.tex_rel ? currentTex.tex_rel : ''),
        line_start: span && span[0] ? Number(span[0]) : null,
        line_end: span && span[1] ? Number(span[1]) : (span && span[0] ? Number(span[0]) : null),
        quote,
        autoBound: true,
      };
    }

    function syncCommentDraftTargetFromActive(force = false) {
      if (!force && commentDraftExplicitGeneral) {
        updateCommentComposerTarget();
        return;
      }
      if (!force && commentDraftTarget && !commentDraftTarget.autoBound) {
        updateCommentComposerTarget();
        return;
      }
      commentDraftTarget = buildCommentTargetFromActiveContext();
      updateCommentComposerTarget();
    }

    async function focusCommentThreadFromPdf(threadId, itemId = '') {
      if (itemId && itemById[itemId]) {
        selectedZhId = itemId;
        flashPdfBlock(itemId);
      }
      const allThreads = (commentsData && Array.isArray(commentsData.threads)) ? commentsData.threads : [];
      const found = allThreads.find(t => t.id === threadId);
      if (found && found.status === 'resolved' && commentsFilterMode !== 'all') {
        commentsFilterMode = 'all';
      }
      await setRightPaneMode('comments');
      requestAnimationFrame(() => {
        if (!commentsList) return;
        const card = commentsList.querySelector(`.comment-thread[data-thread-id="${CSS.escape(threadId)}"]`);
        if (!card) return;
        const scrollWrap = commentsList.closest('.subview-scroll');
        if (scrollWrap) scrollChildIntoContainer(scrollWrap, card, 'center', 'smooth');
        card.classList.add('is-flash');
        setTimeout(() => card.classList.remove('is-flash'), 1600);
      });
    }

    function updateCommentComposerTarget() {
      if (!commentTargetLabel) return;
      if (!commentDraftTarget) {
        commentTargetLabel.textContent = '新建全稿批注（点击 PDF 句子/段落或点「📍 绑定当前句」可绑定位置）';
        if (commentClearTargetBtn) commentClearTargetBtn.style.display = 'none';
        if (commentBindActiveBtn) {
          commentBindActiveBtn.style.display = (selectedZhId && itemById[selectedZhId]) ? 'inline-flex' : 'none';
        }
        if (commentTargetQuote) { commentTargetQuote.style.display = 'none'; commentTargetQuote.textContent = ''; }
        return;
      }
      const parts = [];
      if (commentDraftTarget.item_id) parts.push(commentDraftTarget.item_id);
      if (commentDraftTarget.tex_rel) {
        const lnS = commentDraftTarget.line_start ? `:L${commentDraftTarget.line_start}` : '';
        parts.push(`${commentDraftTarget.tex_rel}${lnS}`);
      }
      const prefix = commentDraftTarget.autoBound ? '自动定位：' : '定位批注：';
      commentTargetLabel.textContent = `${prefix}${parts.join(' · ') || '当前选区'}`;
      if (commentClearTargetBtn) commentClearTargetBtn.style.display = 'inline-flex';
      if (commentBindActiveBtn) commentBindActiveBtn.style.display = 'none';
      if (commentTargetQuote) {
        if (commentDraftTarget.quote) {
          commentTargetQuote.textContent = commentDraftTarget.quote.slice(0, 220);
          commentTargetQuote.style.display = 'block';
        } else {
          commentTargetQuote.style.display = 'none';
        }
      }
    }

    async function openCommentForTarget(target) {
      commentDraftExplicitGeneral = false;
      commentDraftTarget = target ? { ...target, autoBound: false } : buildCommentTargetFromActiveContext();
      updateCommentComposerTarget();
      await setRightPaneMode('comments');
      if (commentNewText) commentNewText.focus();
    }

    async function callCommentsApi(payload) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_comments',
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          7,
        );
      }
      if (payload.action === 'list' || payload.action === 'export_markdown') {
        const qs = `action=${encodeURIComponent(payload.action)}${payload.include_resolved ? '&include_resolved=1' : ''}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
        const res = await fetch(`/api/comments?${qs}`, { cache: 'no-store' });
        return await res.json();
      }
      const res = await fetch('/api/comments', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, ...payload }),
      });
      return await res.json();
    }

    function sendCommentThreadToAgent(thread) {
      if (!thread) return;
      const item = thread.item_id ? itemById[thread.item_id] : null;
      const msgsText = (thread.messages || [])
        .map(m => `- ${m.author || 'Reviewer'} (${m.created_at || ''}): ${m.text || ''}`)
        .join('\n');
      const locTag = [thread.item_id, thread.tex_rel ? `${thread.tex_rel}${thread.line_start ? ':L' + thread.line_start : ''}` : ''].filter(Boolean).join(' · ');
      const prompt = [
        `请根据以下合作者审稿批注修改论文 ${currentFile || ''}（若对应段落已锁定，请先给出修改方案不要直接改源码）：`,
        locTag ? `目标位置：${locTag}` : '',
        thread.quote ? `引用片段：${thread.quote}` : '',
        '',
        '批注记录：',
        msgsText,
        item ? `\n段落上下文：\n${formatItemContextMarkdown(item, thread.quote || '')}` : '',
      ].filter(Boolean).join('\n');

      if (IS_MCP_APP && MCP_BRIDGE) {
        MCP_BRIDGE.sendMessage(prompt).then(r => {
          showToast(r && r.ok ? `已将批注 ${thread.id} 发给 Agent 修改` : '发送给 Agent 失败');
        }).catch(() => showToast('发送给 Agent 失败'));
      } else {
        copyTextToClipboard(prompt).then(ok => showToast(ok ? '已复制批注修改指令到剪贴板' : '复制失败'));
      }
    }

    function renderCommentsList() {
      if (!commentsList) return;
      const openCnt = commentsData ? (commentsData.open_count || 0) : 0;
      if (commentsCountPill) {
        commentsCountPill.textContent = String(openCnt);
        commentsCountPill.style.display = openCnt > 0 ? 'inline-block' : 'none';
      }
      if (commentsFilterOpenBtn) commentsFilterOpenBtn.classList.toggle('active', commentsFilterMode === 'open');
      if (commentsFilterAllBtn) commentsFilterAllBtn.classList.toggle('active', commentsFilterMode === 'all');

      commentsList.textContent = '';
      const allThreads = (commentsData && Array.isArray(commentsData.threads)) ? commentsData.threads : [];
      const shown = allThreads.filter(t => commentsFilterMode === 'all' || t.status !== 'resolved');
      if (!shown.length) {
        const empty = document.createElement('div');
        empty.className = 'zh-empty';
        empty.textContent = commentsFilterMode === 'open' ? '当前没有未解决的审稿批注。' : '暂无审稿批注。';
        commentsList.appendChild(empty);
        renderPdfCommentOverlays();
        return;
      }

      const frag = document.createDocumentFragment();
      shown.forEach(t => {
        const isRes = t.status === 'resolved';
        const card = document.createElement('div');
        card.className = 'comment-thread' + (isRes ? ' is-resolved' : '');
        card.dataset.threadId = t.id || '';

        const head = document.createElement('div');
        head.className = 'comment-thread-head';
        const left = document.createElement('div');
        left.style.display = 'flex';
        left.style.alignItems = 'center';
        left.style.gap = '5px';

        const stBadge = document.createElement('span');
        stBadge.className = 'badge';
        stBadge.textContent = isRes ? '✅ 已解决' : '💬 待处理';
        left.appendChild(stBadge);

        const locParts = [];
        if (t.item_id) locParts.push(t.item_id);
        if (t.tex_rel) locParts.push(`${t.tex_rel}${t.line_start ? ':L' + t.line_start : ''}`);
        if (locParts.length) {
          const locBtn = document.createElement('button');
          locBtn.type = 'button';
          locBtn.className = 'comment-loc-btn';
          locBtn.textContent = locParts.join(' · ');
          locBtn.title = '点击定位到 PDF 对应句子与源码行';
          locBtn.onclick = async () => {
            if (t.item_id && itemById[t.item_id]) {
              const it = itemById[t.item_id];
              selectedZhId = t.item_id;
              const matchedEn = t.quote ? findMatchingEnSentIndices(it, t.quote) : [];
              if (matchedEn.length) {
                const zhSet = new Set();
                matchedEn.forEach(ei => {
                  const es = it.sent_map && it.sent_map.en_sents && it.sent_map.en_sents[ei];
                  if (es && Array.isArray(es.zh)) es.zh.forEach(zi => zhSet.add(zi));
                });
                activeSent = { itemId: t.item_id, zhIndices: Array.from(zhSet), enIndices: matchedEn };
                const rects = getEnRectsFor(t.item_id, matchedEn);
                jumpToPdfRects(rects, t.item_id, it.page || currentPage);
                renderPdfOverlays();
              } else {
                activeSent = null;
                jumpToPdfItem(t.item_id, it.page || currentPage);
              }
              flashPdfBlock(t.item_id);
            } else if (t.tex_rel && t.line_start) {
              await setRightPaneMode('tex');
              if (!texDirty && currentTex && (currentTex.tex_rel || currentTex.tex) !== t.tex_rel) {
                await loadTex(false, false, t.tex_rel);
              }
              jumpToTexLine(t.line_start, t.line_end || t.line_start, null, true);
            }
          };
          left.appendChild(locBtn);
        }
        head.appendChild(left);

        const timeEl = document.createElement('span');
        timeEl.className = 'muted';
        timeEl.style.fontSize = '10px';
        timeEl.textContent = t.updated_at || t.created_at || '';
        head.appendChild(timeEl);
        card.appendChild(head);

        if (t.quote) {
          const qEl = document.createElement('div');
          qEl.className = 'comment-quote';
          qEl.textContent = t.quote;
          card.appendChild(qEl);
        }

        (t.messages || []).forEach(m => {
          const mBox = document.createElement('div');
          mBox.className = 'comment-msg';
          const mMeta = document.createElement('div');
          mMeta.className = 'comment-msg-meta';
          const auth = document.createElement('span');
          auth.className = 'comment-msg-author';
          auth.textContent = m.author || 'Author';
          const dt = document.createElement('span');
          dt.textContent = m.created_at || '';
          mMeta.appendChild(auth);
          mMeta.appendChild(dt);
          const mBody = document.createElement('div');
          mBody.className = 'comment-msg-body';
          mBody.textContent = m.text || '';
          mBox.appendChild(mMeta);
          mBox.appendChild(mBody);
          card.appendChild(mBox);
        });

        const repRow = document.createElement('div');
        repRow.className = 'comment-reply-row';
        const repInput = document.createElement('input');
        repInput.type = 'text';
        repInput.placeholder = '输入回复...';
        const repBtn = document.createElement('button');
        repBtn.type = 'button';
        repBtn.textContent = '回复';
        const doReply = async () => {
          const txt = repInput.value.trim();
          if (!txt) return;
          const author = (commentAuthorInput?.value || 'Author').trim() || 'Author';
          const res = await callCommentsApi({ action: 'reply', thread_id: t.id, author, text: txt });
          if (res && res.ok) {
            commentsData = res;
            renderCommentsList();
            if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          }
        };
        repBtn.onclick = doReply;
        repInput.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); doReply(); } };
        repRow.appendChild(repInput);
        repRow.appendChild(repBtn);
        card.appendChild(repRow);

        const acts = document.createElement('div');
        acts.className = 'comment-actions-row';

        const aiBtn = document.createElement('button');
        aiBtn.type = 'button';
        aiBtn.className = 'tex-compile-btn';
        aiBtn.textContent = IS_MCP_APP ? '✨ 交 AI 按批注修改' : '📋 复制 AI 修改指令';
        aiBtn.onclick = () => sendCommentThreadToAgent(t);
        acts.appendChild(aiBtn);

        const resBtn = document.createElement('button');
        resBtn.type = 'button';
        resBtn.textContent = isRes ? '↺ 重新打开' : '✅ 标记已解决';
        resBtn.onclick = async () => {
          const res = await callCommentsApi({ action: isRes ? 'reopen' : 'resolve', thread_id: t.id });
          if (res && res.ok) {
            commentsData = res;
            renderCommentsList();
            if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          }
        };
        acts.appendChild(resBtn);

        const hasAnchor = Boolean(t.item_id || t.tex_rel);
        const bindBtn = document.createElement('button');
        bindBtn.type = 'button';
        bindBtn.textContent = hasAnchor ? '🔗 改绑当前句' : '🔗 绑定当前句';
        bindBtn.title = hasAnchor
          ? '将这条批注重新绑定到左侧当前选中的 PDF 句子/段落'
          : '将这条全稿批注绑定到左侧当前选中的 PDF 句子/段落';
        bindBtn.onclick = async () => {
          const ctx = buildCommentTargetFromActiveContext();
          if (!ctx || !ctx.item_id) {
            showToast('请先在左侧 PDF 点击要对应的句子或段落');
            return;
          }
          try {
            const res = await callCommentsApi({
              action: 'reanchor_thread',
              thread_id: t.id,
              item_id: ctx.item_id,
              tex_rel: ctx.tex_rel || '',
              line_start: ctx.line_start || null,
              line_end: ctx.line_end || null,
              quote: ctx.quote || '',
            });
            if (res && res.ok) {
              commentsData = res;
              renderCommentsList();
              renderZhPane(true);
              if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
              showToast(hasAnchor ? `🔗 已改绑批注至 ${ctx.item_id}` : `🔗 已绑定批注至 ${ctx.item_id}`);
            }
          } catch (e) {
            showToast('绑定批注失败: ' + (e?.message || e));
          }
        };
        acts.appendChild(bindBtn);

        if (hasAnchor) {
          const unbindBtn = document.createElement('button');
          unbindBtn.type = 'button';
          unbindBtn.textContent = '✕ 取消绑定';
          unbindBtn.title = '取消当前位置绑定，恢复为全稿批注并移除 PDF 标点';
          unbindBtn.onclick = async () => {
            try {
              const res = await callCommentsApi({
                action: 'reanchor_thread',
                thread_id: t.id,
                item_id: '',
                tex_rel: '',
                line_start: null,
                line_end: null,
                quote: '',
              });
              if (res && res.ok) {
                commentsData = res;
                renderCommentsList();
                renderZhPane(true);
                if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
                showToast('已取消批注位置绑定');
              }
            } catch (e) {
              showToast('取消绑定失败: ' + (e?.message || e));
            }
          };
          acts.appendChild(unbindBtn);
        }

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.textContent = '🗑 删除';
        delBtn.onclick = async () => {
          const res = await callCommentsApi({ action: 'delete_thread', thread_id: t.id });
          if (res && res.ok) {
            commentsData = res;
            renderCommentsList();
            if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          }
        };
        acts.appendChild(delBtn);

        card.appendChild(acts);
        frag.appendChild(card);
      });
      commentsList.appendChild(frag);
      renderPdfCommentOverlays();
    }

    async function loadComments(silent = true) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        const res = await callCommentsApi({ action: 'list' });
        if (res && res.ok) {
          commentsData = res;
          renderCommentsList();
        }
      } catch (e) {
        if (!silent) showToast('读取批注失败: ' + (e?.message || e));
      }
    }

    async function callHistoryApi(payload) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_git_history',
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          7,
        );
      }
      if (payload.action === 'restore_file') {
        const res = await fetch('/api/history', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
          body: JSON.stringify({ file: currentFile, ...payload }),
        });
        return await res.json();
      }
      const qs = new URLSearchParams({ action: payload.action || 'timeline' });
      if (currentFile) qs.set('file', currentFile);
      if (payload.rev) qs.set('rev', payload.rev);
      if (payload.rev_a) qs.set('rev_a', payload.rev_a);
      if (payload.rev_b) qs.set('rev_b', payload.rev_b);
      if (payload.rel_path) qs.set('rel', payload.rel_path);
      if (payload.limit) qs.set('limit', String(payload.limit));
      const res = await fetch(`/api/history?${qs.toString()}`, { cache: 'no-store' });
      return await res.json();
    }

    function populateHistoryRevDropdowns(data) {
      if (!histRevASelect || !histRevBSelect) return;
      const prevA = histRevASelect.value;
      const prevB = histRevBSelect.value;
      const commits = Array.isArray(data?.commits) ? data.commits : [];
      const branches = Array.isArray(data?.branches) ? data.branches : [];
      const tags = Array.isArray(data?.tags) ? data.tags : [];

      const fillSel = (sel, includeWorktree) => {
        sel.textContent = '';
        if (includeWorktree) {
          const opt = document.createElement('option');
          opt.value = 'WORKTREE';
          opt.textContent = '当前工作区 (WORKTREE)';
          sel.appendChild(opt);
        }
        commits.forEach((c, idx) => {
          const opt = document.createElement('option');
          opt.value = c.short_hash;
          opt.textContent = `${c.short_hash}${idx === 0 ? ' (HEAD)' : ''} · ${c.date} · ${(c.subject || '').slice(0, 28)}`;
          sel.appendChild(opt);
        });
        branches.forEach(b => {
          const opt = document.createElement('option');
          opt.value = b;
          opt.textContent = `分支: ${b}`;
          sel.appendChild(opt);
        });
        tags.forEach(t => {
          const opt = document.createElement('option');
          opt.value = t;
          opt.textContent = `标签: ${t}`;
          sel.appendChild(opt);
        });
      };

      fillSel(histRevASelect, false);
      fillSel(histRevBSelect, true);
      if (prevA && Array.from(histRevASelect.options).some(o => o.value === prevA)) {
        histRevASelect.value = prevA;
      } else if (commits.length >= 2) {
        histRevASelect.value = commits[1].short_hash;
      } else if (commits.length === 1) {
        histRevASelect.value = commits[0].short_hash;
      }
      if (prevB && Array.from(histRevBSelect.options).some(o => o.value === prevB)) {
        histRevBSelect.value = prevB;
      } else {
        histRevBSelect.value = 'WORKTREE';
      }
    }

    async function runHistoryCompare() {
      const ra = histRevASelect?.value;
      const rb = histRevBSelect?.value || 'WORKTREE';
      if (!ra) { showToast('请先选择旧版本 (Base)'); return; }
      try {
        const res = await callHistoryApi({ action: 'compare_revs', rev_a: ra, rev_b: rb });
        if (!res || !res.ok) {
          showToast('对比失败: ' + (res?.error || 'unknown error'));
          return;
        }
        const files = Array.isArray(res.files) ? res.files : [];
        if (histDiffSummary) {
          histDiffSummary.textContent = `${ra} → ${rb}：共 ${files.length} 个文件变动${res.truncated ? '（Diff 已截断）' : ''}`;
        }
        if (histCompareFiles) {
          histCompareFiles.textContent = '';
          files.forEach(f => {
            const row = document.createElement('div');
            row.className = 'hist-file-row';
            const lbl = document.createElement('span');
            lbl.textContent = `[${f.status}] ${f.path}`;
            row.appendChild(lbl);
            histCompareFiles.appendChild(row);
          });
        }
        renderColorizedDiffInto(histDiffBox, res.diff || '（两个版本之间无文本差异）');
      } catch (e) {
        showToast('版本对比失败: ' + (e?.message || e));
      }
    }

    async function loadMcpDiffPageSvg(card, pageIdx, mtime, epoch) {
      if (!IS_MCP_APP || !MCP_BRIDGE || !diffPdfState || !diffPdfState.active) return;
      if (card.dataset.diffLoaded === '1' || card.dataset.diffLoading === '1') return;
      card.dataset.diffLoading = '1';
      const img = card.querySelector('img');
      try {
        const svgRes = await MCP_BRIDGE.callTool(
          'app_get_diff_page_svg',
          { page_idx: pageIdx, pdf_path: currentPdfPath || undefined, file: currentFile || undefined },
          5,
        );
        if (!diffPdfState || !diffPdfState.active || epoch !== fileSwitchEpoch) return;
        let src = '';
        if (svgRes && typeof svgRes.svg === 'string' && svgRes.svg) {
          src = URL.createObjectURL(new Blob([svgRes.svg], { type: 'image/svg+xml;charset=utf-8' }));
          activeBlobUrls.add(src);
        } else if (svgRes && typeof svgRes.svg_gz_b64 === 'string' && svgRes.svg_gz_b64) {
          src = await decodeGzipBase64ToBlobUrl(svgRes.svg_gz_b64, 'image/svg+xml;charset=utf-8');
        } else if (svgRes && svgRes.encoding === 'svg+gzip+chunked' && svgRes.svg_gz_chunk) {
          const parts = new Array(svgRes.total_chunks);
          parts[0] = svgRes.svg_gz_chunk;
          for (let ci = 1; ci < svgRes.total_chunks; ci++) {
            const nxt = await MCP_BRIDGE.callTool(
              'app_get_diff_page_svg',
              { page_idx: pageIdx, chunk_idx: ci, chunk_id: svgRes.chunk_id, pdf_path: currentPdfPath || undefined, file: currentFile || undefined },
              5,
            );
            if (!nxt || !nxt.svg_gz_chunk || (svgRes.chunk_id && nxt.chunk_id && nxt.chunk_id !== svgRes.chunk_id)) {
              throw new Error('Diff SVG chunk missing or stale');
            }
            parts[ci] = nxt.svg_gz_chunk;
          }
          src = await decodeGzipBase64ToBlobUrl(parts.join(''), 'image/svg+xml;charset=utf-8');
        } else if (svgRes && svgRes.png_b64) {
          src = `data:${svgRes.mime_type || 'image/png'};base64,${svgRes.png_b64}`;
        }
        if (src && img) {
          await setImageSrcAndWait(img, src);
          card.dataset.diffLoaded = '1';
        }
      } catch (e) {
        console.error('[chengmen] Diff PDF page render error:', e);
      } finally {
        delete card.dataset.diffLoading;
      }
    }

    function enterDiffPdfMode(info) {
      if (!info || !info.ok || !Array.isArray(info.pages) || !info.pages.length) return;
      const anchor = captureViewerScrollAnchor();
      const prevPg = Math.max(1, Math.min(info.page_count || info.pages.length, anchor.page || currentPage || 1));
      const lockSeq = ++viewerScrollLockSeq;
      diffPdfState = { ...info, active: true, prevPage: prevPg };
      suppressAutoFollowBriefly(900);
      if (diffPdfBanner && diffPdfBannerText) {
        const wordsTag = `+${info.added_words || 0} / -${info.deleted_words || 0} 词`;
        const authorList = (info.multi_author && Array.isArray(info.authors) && info.authors.length)
          ? ` · 作者: ${info.authors.map(a => a.user).join(', ')}`
          : '';
        const iconLabel = info.multi_author ? '🎨 多人分色修订 PDF' : '📑 修订对比 PDF';
        diffPdfBannerText.textContent = `${iconLabel} (${info.rev_a} → ${info.rev_b}${authorList} · ${wordsTag} · ${info.page_count} 页 · ${info.diff_engine || 'diff'})`;
        diffPdfBanner.classList.add('open');
      }
      if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
      if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
      if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
      const w = computePageWidth(anchor ? anchor.pageWidth : 0);
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      const epoch = fileSwitchEpoch;
      revokeAllBlobUrls();
      pageCountEl.textContent = info.page_count;
      pageInput.max = info.page_count;
      const cards = [];
      const frag = document.createDocumentFragment();
      for (let i = 0; i < info.page_count; i++) {
        const p = info.pages[i] || { w: 612, h: 792 };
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
        img.loading = IS_MCP_APP ? 'eager' : (Math.abs((i + 1) - prevPg) <= 1 ? 'eager' : 'lazy');
        img.draggable = false;
        img.alt = `Diff Page ${i + 1}`;
        if (!IS_MCP_APP) {
          img.src = `/api/diff_pdf/page/${i}.svg?file=${encodeURIComponent(currentFile)}&v=${encodeURIComponent(info.mtime || Date.now())}`;
        }
        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `DIFF ${i + 1} / ${info.page_count}`;
        card.appendChild(img);
        card.appendChild(badge);
        frag.appendChild(card);
        cards.push(card);
      }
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
      if (IS_MCP_APP && MCP_BRIDGE) {
        if (mcpPageObserver) {
          try { mcpPageObserver.disconnect(); } catch (_) {}
        }
        if (typeof IntersectionObserver !== 'undefined') {
          mcpPageObserver = new IntersectionObserver((entries) => {
            entries.forEach(entry => {
              if (!entry.isIntersecting) return;
              const idx = Number(entry.target.dataset.page) - 1;
              if (idx >= 0) loadMcpDiffPageSvg(entry.target, idx, info.mtime, epoch);
            });
          }, { root: viewer, rootMargin: '420px 0px' });
          cards.forEach(c => mcpPageObserver.observe(c));
        }
        const focusIdx = Math.max(0, Math.min(cards.length - 1, restoredPg - 1));
        for (const idx of [focusIdx, focusIdx + 1, focusIdx - 1]) {
          if (idx >= 0 && idx < cards.length) {
            loadMcpDiffPageSvg(cards[idx], idx, info.mtime, epoch);
          }
        }
      }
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

    function exitDiffPdfMode() {
      if (!diffPdfState || !diffPdfState.active) return;
      const anchor = captureViewerScrollAnchor();
      viewerScrollLockSeq += 1;
      const wasUserBuild = Boolean(diffPdfState.isUserBuild);
      diffPdfState = null;
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      if (diffPdfBanner) diffPdfBanner.classList.remove('open');
      if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
      if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
      if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
      if (currentMeta) {
        pageCountEl.textContent = currentMeta.page_count;
        pageInput.max = currentMeta.page_count;
        buildPages(currentMeta, true, fileSwitchEpoch, anchor);
        if (wasUserBuild) {
          loadMeta(true, true);
          loadZh(true);
        }
      }
      showToast(wasUserBuild ? '已切回公共论文 PDF 视图' : '已返回原论文 PDF 视图');
    }

    async function runBuildDiffPdf(multiAuthor = false) {
      const ra = (histRevASelect && histRevASelect.value) ? histRevASelect.value : 'HEAD~1';
      const rb = (histRevBSelect && histRevBSelect.value) ? histRevBSelect.value : 'WORKTREE';
      const isMulti = Boolean(multiAuthor);
      const activeBtn = isMulti ? (histMultiAuthorDiffBtn || authorDiffPdfBtn) : histDiffPdfBtn;
      const origLabel = activeBtn ? activeBtn.textContent : '';
      if (histDiffPdfBtn) histDiffPdfBtn.disabled = true;
      if (histMultiAuthorDiffBtn) histMultiAuthorDiffBtn.disabled = true;
      if (authorDiffPdfBtn) authorDiffPdfBtn.disabled = true;
      if (activeBtn) activeBtn.textContent = isMulti ? '⏳ 生成分色 PDF...' : '⏳ 生成 Diff PDF 中...';
      liveDot.classList.add('updating');
      showToast(`正在对比 ${ra} → ${rb} 并编译${isMulti ? '多人分色' : '审阅'} Diff PDF（约 10–30 秒）...`);
      try {
        const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');
        let res;
        if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_build_diff_pdf',
            { rev_a: ra, rev_b: rb, engine: chosenEngine, multi_author: isMulti, pdf_path: currentPdfPath || undefined, file: currentFile || undefined, zh_path: currentZhPath || undefined },
            10,
          );
        } else {
          const httpRes = await fetch('/api/diff_pdf', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
            body: JSON.stringify({ file: currentFile, rev_a: ra, rev_b: rb, engine: chosenEngine, multi_author: isMulti }),
          });
          res = await httpRes.json();
        }
        if (!res || !res.ok) {
          showToast('Diff PDF 生成失败: ' + (res?.error || 'unknown error'));
          if (histDiffSummary) histDiffSummary.textContent = `❌ ${res?.error || '生成失败'}`;
          return;
        }
        const aTag = (isMulti && Array.isArray(res.authors) && res.authors.length)
          ? `，作者：${res.authors.map(a => a.user).join(' / ')}`
          : '';
        if (histDiffSummary) {
          histDiffSummary.textContent = `✅ ${isMulti ? '多人分色' : ''}Diff PDF 已生成（+${res.added_words || 0} / -${res.deleted_words || 0} 词${aTag}，${res.page_count} 页，耗时 ${res.elapsed_sec}s，引擎 ${res.diff_engine}）`;
        }
        enterDiffPdfMode(res);
        showToast(`✅ ${isMulti ? '多人分色' : ''}Diff PDF 已就绪（${res.page_count} 页${aTag}，+${res.added_words}/-${res.deleted_words} 词）`);
      } catch (e) {
        showToast('生成 Diff PDF 异常: ' + (e?.message || e));
      } finally {
        if (histDiffPdfBtn) {
          histDiffPdfBtn.disabled = false;
          histDiffPdfBtn.textContent = '📑 生成审阅 Diff PDF';
        }
        if (histMultiAuthorDiffBtn) {
          histMultiAuthorDiffBtn.disabled = false;
          histMultiAuthorDiffBtn.textContent = '🎨 多人分色 PDF';
        }
        if (authorDiffPdfBtn) {
          authorDiffPdfBtn.disabled = false;
          authorDiffPdfBtn.textContent = '🎨 分色PDF';
        }
        if (activeBtn && origLabel && activeBtn !== histDiffPdfBtn && activeBtn !== histMultiAuthorDiffBtn && activeBtn !== authorDiffPdfBtn) {
          activeBtn.textContent = origLabel;
        }
        setTimeout(() => liveDot.classList.remove('updating'), 350);
      }
    }

    function renderHistoryTimeline() {
      if (!histTimelineList) return;
      histTimelineList.textContent = '';
      if (!historyData || !historyData.is_repo) {
        if (histBranchLabel) histBranchLabel.textContent = '🕒 未初始化 Git 仓库';
        const empty = document.createElement('div');
        empty.className = 'zh-empty';
        empty.textContent = historyData?.error || '当前论文目录未初始化 Git 仓库。';
        histTimelineList.appendChild(empty);
        return;
      }
      if (histBranchLabel) {
        histBranchLabel.textContent = `🕒 版本时间线 · ${historyData.branch || 'HEAD'} (${(historyData.commits || []).length} 条)`;
      }
      const commits = Array.isArray(historyData.commits) ? historyData.commits : [];
      if (!commits.length) {
        const empty = document.createElement('div');
        empty.className = 'zh-empty';
        empty.textContent = '暂无 Git 提交记录。';
        histTimelineList.appendChild(empty);
        return;
      }
      const frag = document.createDocumentFragment();
      commits.forEach(c => {
        const card = document.createElement('div');
        card.className = 'hist-card';
        const top = document.createElement('div');
        top.style.display = 'flex';
        top.style.alignItems = 'center';
        top.style.justifyContent = 'space-between';
        top.style.gap = '6px';

        const meta = document.createElement('div');
        meta.style.display = 'flex';
        meta.style.alignItems = 'center';
        meta.style.gap = '6px';
        const sha = document.createElement('span');
        sha.className = 'git-commit-sha';
        sha.textContent = c.short_hash;
        const dt = document.createElement('span');
        dt.className = 'muted';
        dt.style.fontSize = '10.5px';
        dt.textContent = `${c.date} (${c.relative}) · ${c.author}`;
        meta.appendChild(sha);
        meta.appendChild(dt);

        const inspectBtn = document.createElement('button');
        inspectBtn.type = 'button';
        inspectBtn.style.height = '21px';
        inspectBtn.style.fontSize = '10.5px';
        inspectBtn.style.padding = '0 7px';
        inspectBtn.textContent = historyExpandedRev === c.short_hash ? '收起改动' : '📄 查看改动';
        const detailBox = document.createElement('div');
        detailBox.style.display = historyExpandedRev === c.short_hash ? 'flex' : 'none';
        detailBox.style.flexDirection = 'column';
        detailBox.style.gap = '4px';

        inspectBtn.onclick = async () => {
          if (historyExpandedRev === c.short_hash) {
            historyExpandedRev = null;
            renderHistoryTimeline();
            return;
          }
          historyExpandedRev = c.short_hash;
          inspectBtn.textContent = '加载中...';
          try {
            const det = await callHistoryApi({ action: 'show_commit', rev: c.short_hash });
            detailBox.textContent = '';
            detailBox.style.display = 'flex';
            inspectBtn.textContent = '收起改动';
            const files = Array.isArray(det?.files) ? det.files : [];
            files.forEach(f => {
              const frow = document.createElement('div');
              frow.className = 'hist-file-row';
              const fnm = document.createElement('span');
              fnm.textContent = `[${f.status}] ${f.path}`;
              const fbtns = document.createElement('div');
              fbtns.style.display = 'flex';
              fbtns.style.gap = '4px';

              const diffB = document.createElement('button');
              diffB.type = 'button';
              diffB.textContent = '🔍 Diff';
              diffB.onclick = async () => {
                const fd = await callHistoryApi({ action: 'show_commit', rev: c.short_hash, rel_path: f.path });
                renderColorizedDiffInto(histDiffBox, fd?.diff || '');
                if (histDiffSummary) histDiffSummary.textContent = `提交 ${c.short_hash} · ${f.path}`;
              };
              fbtns.appendChild(diffB);

              if (/\.(tex|bib|sty|cls|txt|md)$/i.test(f.path)) {
                const restKey = `${c.short_hash}:${f.path}`;
                const restB = document.createElement('button');
                restB.type = 'button';
                restB.textContent = historyRestoreConfirmKey === restKey ? '⚠ 确认回滚' : '↩ 回滚此章';
                restB.onclick = async () => {
                  if (historyRestoreConfirmKey !== restKey) {
                    historyRestoreConfirmKey = restKey;
                    restB.textContent = '⚠ 确认回滚';
                    showToast(`再次点击「⚠ 确认回滚」将把 ${f.path} 恢复到 ${c.short_hash} 版本`);
                    return;
                  }
                  historyRestoreConfirmKey = '';
                  const rr = await callHistoryApi({ action: 'restore_file', rev: c.short_hash, rel_path: f.path, force: false });
                  if (rr && rr.locked_conflict) {
                    showToast(rr.error || '该文件含已锁定段落，请先解锁后再回滚');
                    return;
                  }
                  if (rr && rr.ok) {
                    showToast(`✅ 已将 ${f.path} 回滚至 ${c.short_hash}（可按 Ctrl+Enter 重编译刷新 PDF）`);
                    if (currentTex && (currentTex.tex_rel || currentTex.tex) === f.path) {
                      await loadTex(true, false, f.path);
                    }
                    loadGitStatus(true);
                  } else {
                    showToast('回滚失败: ' + (rr?.error || 'unknown error'));
                  }
                };
                fbtns.appendChild(restB);
              }
              frow.appendChild(fnm);
              frow.appendChild(fbtns);
              detailBox.appendChild(frow);
            });
            if (det && det.diff) {
              renderColorizedDiffInto(histDiffBox, det.diff);
              if (histDiffSummary) histDiffSummary.textContent = `提交 ${c.short_hash}：${c.subject}`;
            }
          } catch (e) {
            showToast('加载提交详情失败: ' + (e?.message || e));
          }
        };

        top.appendChild(meta);
        top.appendChild(inspectBtn);
        card.appendChild(top);

        const sub = document.createElement('div');
        sub.style.fontWeight = '600';
        sub.textContent = c.subject || '';
        card.appendChild(sub);
        card.appendChild(detailBox);
        frag.appendChild(card);
      });
      histTimelineList.appendChild(frag);
    }

    async function loadHistoryTimeline(silent = true) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        const res = await callHistoryApi({ action: 'timeline', limit: 30 });
        if (res) {
          historyData = res;
          populateHistoryRevDropdowns(res);
          renderHistoryTimeline();
        }
      } catch (e) {
        if (!silent) showToast('读取 Git 历史失败: ' + (e?.message || e));
      }
    }


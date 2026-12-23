    function buildReviewComposerPrompt() {
      const customText = (reviewPromptInput ? reviewPromptInput.value : '').trim();
      const targets = reviewDraftItems;
      const label = targets.length > 1
        ? `${targets.length} 个段落（${targets.map(it => it.id).join(', ')}）`
        : (targets.length === 1
          ? `${targets[0].id}${targets[0].lines ? ' (' + targets[0].lines + ')' : ''}`
          : `第 ${currentPage} 页选中片段`);
      const lockClause = (reviewRespectLockChk && reviewRespectLockChk.checked)
        ? '（如包含已锁定段落，请仅给修改建议不要直接改源码）'
        : '';
      const head = customText
        ? `关于论文 ${currentFile || '(当前论文)'} 的 ${label}${lockClause}：\n${customText}`
        : `请审校论文 ${currentFile || '(当前论文)'} 的 ${label}${lockClause}：`;
      const md = formatMultiItemContextMarkdown(targets, reviewDraftExcerpt);
      const venueBlock = (reviewIncludeVenueChk && reviewIncludeVenueChk.checked)
        ? buildVenueBenchmarkPromptBlock()
        : '';
      const body = venueBlock ? `${head}\n\n${venueBlock}\n\n${md}` : `${head}\n\n${md}`;
      return { prompt: body, label };
    }

    function closeReviewComposer() {
      if (reviewModalBackdrop) reviewModalBackdrop.classList.remove('open');
    }

    function openReviewComposer({ items = [], extraSnippet = '', mode = 'chat', presetKey = '' } = {}) {
      if (!reviewModalBackdrop) return;
      reviewDraftItems = (items || []).filter(Boolean);
      reviewDraftExcerpt = (extraSnippet || '').trim();
      const n = reviewDraftItems.length;
      if (reviewModalTitle) {
        if (mode === 'review') {
          reviewModalTitle.textContent = n > 1 ? `✨ 联合审校（已选 ${n} 段）` : '✨ 审校当前片段';
        } else {
          reviewModalTitle.textContent = n > 1 ? `📎 联合提问对话（已选 ${n} 段）` : '📎 发起自定义对话';
        }
      }
      renderReviewComposerTargets();
      if (reviewExcerptBox) {
        reviewExcerptBox.textContent = reviewDraftExcerpt;
        reviewExcerptBox.classList.toggle('open', Boolean(reviewDraftExcerpt));
      }
      if (presetKey) {
        reviewActivePreset = presetKey;
      } else if (mode === 'review') {
        reviewActivePreset = n > 1 ? 'coherence' : 'reviewer';
      } else {
        reviewActivePreset = '';
      }
      renderReviewPresets();
      if (reviewPromptInput) {
        if (reviewActivePreset) {
          const found = REVIEW_PRESETS.find(p => p.key === reviewActivePreset);
          reviewPromptInput.value = found ? found.text : '';
        } else {
          reviewPromptInput.value = '';
        }
      }
      const canSendDirect = Boolean(IS_MCP_APP && MCP_BRIDGE && (MCP_BRIDGE.getCapabilities()?.message));
      if (reviewSendBtn) {
        reviewSendBtn.textContent = canSendDirect ? '🚀 发送到左侧对话' : '📋 复制 Prompt';
      }
      updateVenueRefsToolbarBtn();
      if (reviewIncludeVenueChk && venueRefsData) {
        reviewIncludeVenueChk.checked = Boolean(venueRefsData.target_venue || (venueRefsData.papers && venueRefsData.papers.some(p => p.selected)));
      }
      hideSelectionActionBar();
      reviewModalBackdrop.classList.add('open');
      requestAnimationFrame(() => {
        if (reviewPromptInput) {
          reviewPromptInput.focus();
          const end = reviewPromptInput.value.length;
          reviewPromptInput.setSelectionRange(end, end);
        }
      });
    }

    async function copyReviewComposerPrompt() {
      const { prompt, label } = buildReviewComposerPrompt();
      if (await copyTextToClipboard(prompt)) {
        showToast(`已复制 ${label} 的完整提问到剪贴板`);
        return true;
      }
      showToast('剪贴板不可用，请手动复制输入框内容');
      return false;
    }

    async function submitReviewComposer() {
      const { prompt, label } = buildReviewComposerPrompt();
      if (IS_MCP_APP && MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
        if (mcpCapabilities.message) {
          try {
            const res = await MCP_BRIDGE.sendMessage(prompt);
            if (res && res.ok) {
              showToast(`已发送 ${label} 到左侧对话`);
              closeReviewComposer();
              return;
            }
            showToast('发送消息被宿主拒绝，可点「仅复制」手动粘贴');
            return;
          } catch (e) {
            console.error(e);
            showToast('发送消息失败，可点「仅复制」手动粘贴');
            return;
          }
        }
      }
      const ok = await copyReviewComposerPrompt();
      if (ok) closeReviewComposer();
    }

    async function attachContextToAgent(item, extraSnippet = '', opts = {}) {
      const targets = Array.isArray(opts.items) ? opts.items : resolveTargetItems(item);
      if (opts.directContext && IS_MCP_APP && MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
        if (mcpCapabilities.updateModelContext) {
          try {
            const md = formatMultiItemContextMarkdown(targets, extraSnippet);
            const first = targets[0] || item || null;
            const label = targets.length > 1
              ? `${targets.length} 个段落`
              : (first ? `${first.id}${first.lines ? ' (' + first.lines + ')' : ''}` : `P${currentPage} 选区`);
            await MCP_BRIDGE.updateModelContext(
              [{ type: 'text', text: md }],
              {
                uri: currentTexUri || currentPdfPath || '',
                itemId: first ? first.id : '',
                title: label,
                selection: extraSnippet || (first ? (first.en_preview || first.zh || label) : label),
                pageTitle: `${currentFile || 'Paper'} · ${label}`,
              },
            );
          } catch (e) {
            console.error(e);
          }
        }
      }
      openReviewComposer({ items: targets, extraSnippet, mode: 'chat' });
    }

    async function sendReviewToAgent(item, extraSnippet = '', opts = {}) {
      const targets = Array.isArray(opts.items) ? opts.items : resolveTargetItems(item);
      if (opts.instant && IS_MCP_APP && MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
        if (!mcpCapabilities.message) return;
        try {
          const md = formatMultiItemContextMarkdown(targets, extraSnippet);
          const label = targets.length > 1
            ? `${targets.length} 个段落（${targets.map(it => it.id).join(', ')}）`
            : (targets[0] ? `${targets[0].id}${targets[0].lines ? ' (' + targets[0].lines + ')' : ''}` : `第 ${currentPage} 页选中片段`);
          const venueBlock = buildVenueBenchmarkPromptBlock();
          const prompt = venueBlock
            ? `请审校论文 ${currentFile} 的 ${label}（如已锁定请仅给修改建议不要直接改源码）：\n\n${venueBlock}\n\n${md}`
            : `请审校论文 ${currentFile} 的 ${label}（如已锁定请仅给修改建议不要直接改源码）：\n\n${md}`;
          const res = await MCP_BRIDGE.sendMessage(prompt);
          if (res && res.ok) {
            showToast(`已秒发 ${label} 给 Agent 审校`);
          } else {
            showToast('发送消息被宿主拒绝');
          }
          hideSelectionActionBar();
        } catch (e) {
          console.error(e);
          showToast('发送审校消息失败');
        }
        return;
      }
      openReviewComposer({ items: targets, extraSnippet, mode: 'review', presetKey: opts.presetKey || '' });
    }


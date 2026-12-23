    function indexZhData(zh) {
      regionsByPage = {};
      regionsById = {};
      itemById = {};
      enSentRectsByPage = {};
      lockedSet = new Set(Array.isArray(zh?.locked_ids) ? zh.locked_ids : []);
      lockMode = zh?.lock_mode === 'force_ask' ? 'force_ask' : 'deny';
      if (!zh || !zh.available) return;
      (zh.items || []).forEach(it => {
        itemById[it.id] = it;
        const sm = it.sent_map;
        if (sm && Array.isArray(sm.en_sents)) {
          sm.en_sents.forEach((es, eIdx) => {
            (es.rects || []).forEach(rp => {
              if (!enSentRectsByPage[rp.page]) enSentRectsByPage[rp.page] = [];
              enSentRectsByPage[rp.page].push({
                itemId: it.id,
                enIdx: eIdx,
                zhIndices: es.zh || [],
                rect: rp.rect,
              });
            });
          });
        }
      });
      (zh.regions || []).forEach(r => {
        if (!regionsByPage[r.page]) regionsByPage[r.page] = [];
        regionsByPage[r.page].push(r);
        if (!regionsById[r.id]) regionsById[r.id] = [];
        regionsById[r.id].push(r);
      });
    }

    function alignmentReady() {
      return !diffPdfState?.active && (!currentZh?.pdf_mtime || !currentMeta?.mtime
        || currentZh.pdf_mtime === currentMeta.mtime);
    }

    function hitTestSentence(page, nx, ny) {
      if (!alignmentReady()) return null;
      // Backend rectangles already include padding. Resolve overlaps using the
      // nearest baseline band, never the order of the companion JSON.
      let best = null;
      let bestScore = Infinity;
      for (const hit of enSentRectsByPage[page] || []) {
        const [x0, y0, x1, y1] = hit.rect;
        if (nx < x0 || nx > x1 || ny < y0 || ny > y1) continue;
        const lineDistance = Math.abs(2 * ny - y0 - y1) / Math.max(0.0001, y1 - y0);
        const edge = Math.min(nx - x0, x1 - nx);
        const score = lineDistance + Math.max(0, 0.003 - edge) * 100;
        if (score < bestScore) {
          best = hit;
          bestScore = score;
        }
      }
      return best;
    }

    function getEnRectsFor(itemId, enIndices) {
      const it = itemById[itemId];
      if (!it || !it.sent_map || !Array.isArray(it.sent_map.en_sents)) return [];
      const out = [];
      enIndices.forEach(eIdx => {
        const es = it.sent_map.en_sents[eIdx];
        if (es && Array.isArray(es.rects)) {
          es.rects.forEach(rp => out.push(rp));
        }
      });
      return out;
    }

    function hitTestRegion(page, nx, ny) {
      if (!alignmentReady()) return null;
      const list = regionsByPage[page] || [];
      if (!list.length) return null;
      let exact = null;
      let exactArea = Infinity;
      for (const r of list) {
        const [x0, y0, x1, y1] = r.rect;
        if (nx >= x0 && nx <= x1 && ny >= y0 && ny <= y1) {
          const area = (x1 - x0) * (y1 - y0);
          if (area < exactArea) {
            exact = r;
            exactArea = area;
          }
        }
      }
      return exact;
    }

    function indexMetaLinks(meta) {
      pdfLinksByPage = {};
      if (!meta || !Array.isArray(meta.links)) return;
      meta.links.forEach((arr, idx) => {
        if (Array.isArray(arr) && arr.length) {
          pdfLinksByPage[idx + 1] = arr;
        }
      });
    }

    function hitTestPdfLink(page, nx, ny) {
      const list = pdfLinksByPage[page];
      if (!list || !list.length) return null;
      const padX = 0.0025;
      const padY = 0.0018;
      let best = null;
      let bestArea = Infinity;
      for (const lnk of list) {
        const [x0, y0, x1, y1] = lnk.r;
        if (nx >= x0 - padX && nx <= x1 + padX && ny >= y0 - padY && ny <= y1 + padY) {
          const area = (x1 - x0) * (y1 - y0);
          if (area < bestArea) {
            best = lnk;
            bestArea = area;
          }
        }
      }
      return best;
    }

    function formatPdfLinkLabel(lnk) {
      if (!lnk) return '';
      if (lnk.t === 'uri') {
        return `🔗 打开链接 ${lnk.u}`;
      }
      const d = lnk.d || '';
      const pg = `P${lnk.p}`;
      if (d.startsWith('appendix.')) return `🔗 跳至 Appendix ${d.slice(9)} (${pg})`;
      if (d.startsWith('section.')) return `🔗 跳至 Section ${d.slice(8)} (${pg})`;
      if (d.startsWith('subsection.')) return `🔗 跳至 Section ${d.slice(11)} (${pg})`;
      if (d.startsWith('subsubsection.')) return `🔗 跳至 Section ${d.slice(14)} (${pg})`;
      if (d.startsWith('equation.')) return `🔗 跳至 Equation (${d.slice(9)}) (${pg})`;
      if (d.startsWith('proposition.')) return `🔗 跳至 Proposition ${d.slice(12)} (${pg})`;
      if (d.startsWith('theorem.')) return `🔗 跳至 Theorem ${d.slice(8)} (${pg})`;
      if (d.startsWith('lemma.')) return `🔗 跳至 Lemma ${d.slice(6)} (${pg})`;
      if (d.startsWith('table.')) return `🔗 跳至 Table (${pg})`;
      if (d.startsWith('figure.')) return `🔗 跳至 Figure (${pg})`;
      if (d.startsWith('cite.')) return `🔗 跳至参考文献 ${d.slice(5)} (${pg})`;
      return `🔗 跳至第 ${lnk.p} 页`;
    }

    function updateBackJumpBtn() {
      if (!backJumpBtn) return;
      if (jumpHistory.length > 0) {
        const last = jumpHistory[jumpHistory.length - 1];
        backJumpBtn.disabled = false;
        backJumpBtn.classList.add('active');
        backJumpBtn.textContent = `↩ 返回 P${last.page}`;
        backJumpBtn.title = `返回第 ${last.page} 页原位置 (Alt+←，共 ${jumpHistory.length} 步历史)`;
      } else {
        backJumpBtn.disabled = true;
        backJumpBtn.classList.remove('active');
        backJumpBtn.textContent = '↩ 返回';
        backJumpBtn.title = '返回跳转前的位置 (Alt+←)';
      }
    }

    function pushJumpHistory() {
      jumpHistory.push({
        scrollRatioY: viewer.scrollHeight > 0 ? viewer.scrollTop / viewer.scrollHeight : 0,
        scrollRatioX: viewer.scrollWidth > 0 ? viewer.scrollLeft / viewer.scrollWidth : 0,
        page: currentPage,
        zhScroll: zhList ? zhList.scrollTop : 0,
        selectedZhId,
        activeSent: activeSent ? {
          itemId: activeSent.itemId,
          zhIndices: [...activeSent.zhIndices],
          enIndices: [...activeSent.enIndices],
        } : null,
      });
      if (jumpHistory.length > 30) jumpHistory.shift();
      updateBackJumpBtn();
    }

    function flashLinkTarget(pageNum, nx, ny) {
      const pageCard = viewer.querySelector(`.page-card[data-page="${pageNum}"]`);
      if (!pageCard) return;
      const ov = pageCard.querySelector('.page-overlay');
      if (!ov) return;
      const { flashLayer } = ensureOverlayLayers(ov);
      const ring = document.createElement('div');
      ring.className = 'pdf-link-target-ring';
      ring.style.left = (Math.max(0.03, Math.min(0.97, nx || 0.12)) * 100).toFixed(3) + '%';
      ring.style.top = (Math.max(0.03, Math.min(0.97, ny || 0.08)) * 100).toFixed(3) + '%';
      flashLayer.appendChild(ring);
      setTimeout(() => { ring.remove(); }, 1350);
    }

    function jumpToPdfLink(lnk) {
      if (!lnk) return;
      if (lnk.t === 'uri' && lnk.u) {
        if (IS_MCP_APP) {
          if (MCP_BRIDGE && /^https?:\/\//i.test(lnk.u)) {
            MCP_BRIDGE.openLink({ url: lnk.u }).then(res => {
              if (!res || !res.ok) showToast(`链接地址：${lnk.u}`);
            }).catch(() => showToast(`链接地址：${lnk.u}`));
          } else {
            showToast(`外部链接：${lnk.u}`);
          }
          return;
        }
        if (/^https?:\/\//i.test(lnk.u)) {
          window.open(lnk.u, '_blank', 'noopener,noreferrer');
        } else {
          showToast(`已拦截非 HTTP(S) 外部链接：${lnk.u}`);
        }
        return;
      }
      if (lnk.t !== 'goto' || !lnk.p) return;
      pushJumpHistory();
      const targetPage = Math.max(1, Math.min(currentMeta ? currentMeta.page_count : lnk.p, Number(lnk.p)));
      const pageCard = viewer.querySelector(`.page-card[data-page="${targetPage}"]`);
      suppressAutoFollowBriefly(750);
      cancelPendingViewportRestore();
      currentPage = targetPage;
      pageInput.value = targetPage;
      if (pageCard) {
        ensureMcpPageLoaded(targetPage, 8);
        const cardRect = pageCard.getBoundingClientRect();
        const vRect = viewer.getBoundingClientRect();
        const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
        const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;
        const destY = cardTopInViewer + (lnk.y || 0) * pageCard.clientHeight - Math.max(36, viewer.clientHeight * 0.12);
        const destX = viewer.scrollWidth > viewer.clientWidth + 4
          ? Math.max(0, cardLeftInViewer + (lnk.x || 0) * pageCard.clientWidth - viewer.clientWidth * 0.18)
          : 0;
        viewer.scrollTo({ left: destX, top: Math.max(0, destY), behavior: 'smooth' });
        flashLinkTarget(targetPage, lnk.x, lnk.y);
      } else {
        jumpToPage(targetPage);
      }
      highlightZhCards(true);
      showToast(formatPdfLinkLabel(lnk) + '（点「↩ 返回」或按 Alt+← 可回到原处）');
    }

    function goBackJump() {
      if (!jumpHistory.length) return;
      const prev = jumpHistory.pop();
      updateBackJumpBtn();
      suppressAutoFollowBriefly(750);
      cancelPendingViewportRestore();
      const maxPage = currentMeta ? currentMeta.page_count : prev.page;
      const safePage = Math.max(1, Math.min(maxPage || 1, Number(prev.page) || 1));
      currentPage = safePage;
      pageInput.value = safePage;
      ensureMcpPageLoaded(safePage, 8);
      selectedZhId = prev.selectedZhId;
      activeSent = prev.activeSent;
      const targetTop = Math.round((prev.scrollRatioY || 0) * viewer.scrollHeight);
      const targetLeft = Math.round((prev.scrollRatioX || 0) * viewer.scrollWidth);
      viewer.scrollTo({ left: targetLeft, top: targetTop, behavior: 'smooth' });
      renderPdfOverlays();
      highlightZhCards(false);
      updateZhSentenceClasses();
      if (zhList && typeof prev.zhScroll === 'number') {
        zhList.scrollTo({ top: prev.zhScroll, behavior: 'smooth' });
      }
      showToast(`已返回第 ${safePage} 页原位置`);
    }

    function renderPdfLinkHoverOverlay() {
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { linkLayer } = ensureOverlayLayers(ov);
        linkLayer.innerHTML = '';
        if (hoveredPdfLink && hoveredPdfLink.page === pg && hoveredPdfLink.link) {
          const [x0, y0, x1, y1] = hoveredPdfLink.link.r;
          const box = document.createElement('div');
          box.className = 'pdf-link-hover-box';
          box.style.left = (Math.max(0, x0 - 0.0015) * 100).toFixed(3) + '%';
          box.style.top = (Math.max(0, y0 - 0.001) * 100).toFixed(3) + '%';
          box.style.width = (Math.min(1, x1 - x0 + 0.003) * 100).toFixed(3) + '%';
          box.style.height = (Math.min(1, y1 - y0 + 0.002) * 100).toFixed(3) + '%';
          linkLayer.appendChild(box);
        }
      });
    }

    function hexToRgba(hex, alpha = 0.14) {
      const s = String(hex || '').trim().replace(/^#/, '');
      let r = 106, g = 161, b = 255;
      if (/^[0-9a-fA-F]{6}$/.test(s)) {
        r = parseInt(s.slice(0, 2), 16);
        g = parseInt(s.slice(2, 4), 16);
        b = parseInt(s.slice(4, 6), 16);
      } else if (/^[0-9a-fA-F]{3}$/.test(s)) {
        r = parseInt(s[0] + s[0], 16);
        g = parseInt(s[1] + s[1], 16);
        b = parseInt(s[2] + s[2], 16);
      }
      return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }

    function parseItemLineRange(linesVal) {
      if (Array.isArray(linesVal) && linesVal.length >= 2) {
        const s = Number(linesVal[0]) || 0;
        const e = Number(linesVal[1]) || s;
        return s > 0 ? { file: null, start: Math.min(s, e), end: Math.max(s, e) } : null;
      }
      const raw = String(linesVal || '').trim();
      if (!raw) return null;
      let file = null;
      let rest = raw;
      const colonIdx = raw.indexOf(':');
      if (colonIdx > 0 && /\.tex$/i.test(raw.slice(0, colonIdx).trim())) {
        file = raw.slice(0, colonIdx).trim().replace(/\\/g, '/');
        rest = raw.slice(colonIdx + 1).trim();
      }
      const m = rest.match(/L?(\d+)(?:\s*[-–—~]\s*L?(\d+))?/i);
      if (!m) return null;
      const s = Number(m[1]) || 0;
      const e = Number(m[2] || m[1]) || s;
      return s > 0 ? { file, start: Math.min(s, e), end: Math.max(s, e) } : null;
    }

    function getAuthorLineMapForFile(fileHint) {
      const files = authorEditsState.files || {};
      const keys = Object.keys(files);
      if (!keys.length) return { rel: '', map: null };
      const norm = String(fileHint || '').trim().replace(/\\/g, '/').replace(/^\.\//, '');
      if (norm && files[norm]) return { rel: norm, map: files[norm] };
      const base = norm ? norm.split('/').pop() : '';
      if (base) {
        if (files[base]) return { rel: base, map: files[base] };
        const matched = keys.find(k => k.split('/').pop() === base);
        if (matched) return { rel: matched, map: files[matched] };
      }
      if (!norm && keys.length === 1) return { rel: keys[0], map: files[keys[0]] };
      return { rel: norm, map: null };
    }

    function getAuthorAttributionForItem(item) {
      if (!authorEditsState.enabled || !item) return [];
      const parsed = parseItemLineRange(item.lines);
      const activeRel = (currentTex && (currentTex.tex_rel || currentTex.tex)) || '';
      const fileHint = item.tex_rel || item.tex_file || (parsed && parsed.file) || (currentZh && currentZh.tex) || activeRel || '';
      let s = 0, e = 0;
      const sp = currentTex && currentTex.spans && currentTex.spans[item.id];
      const sameAsActive = !item.tex_rel || !activeRel || item.tex_rel === activeRel || item.tex_rel.split('/').pop() === activeRel.split('/').pop();
      if (sameAsActive && Array.isArray(sp) && sp.length >= 2) {
        s = Number(sp[0]) || 0;
        e = Number(sp[1]) || s;
      } else if (parsed) {
        s = parsed.start;
        e = parsed.end;
      }
      if (s <= 0 || e < s) return [];
      const { rel, map } = getAuthorLineMapForFile(fileHint);
      if (!map) return [];
      const byUser = new Map();
      for (let ln = s; ln <= e; ln++) {
        const ent = map[String(ln)];
        if (!ent || !ent.user) continue;
        const u = String(ent.user);
        let rec = byUser.get(u);
        if (!rec) {
          rec = { user: u, color: ent.color || '#6aa1ff', count: 0, firstLine: ln, file: rel || fileHint };
          byUser.set(u, rec);
        }
        rec.count += 1;
      }
      return Array.from(byUser.values()).sort((a, b) => (b.count - a.count) || a.user.localeCompare(b.user));
    }

    function applyAuthorEditsPayload(data) {
      if (!data || typeof data !== 'object') return;
      if (data.source) authorEditsState.source = String(data.source);
      if (typeof data.updatedAt === 'string') authorEditsState.updatedAt = data.updatedAt;
      authorEditsState.authors = Array.isArray(data.authors) ? data.authors : [];
      authorEditsState.files = (data.files && typeof data.files === 'object') ? data.files : {};
      refreshAuthorAttributionViews();
    }

    function resetAuthorEditsForPaperSwitch() {
      authorEditsState.authors = [];
      authorEditsState.files = {};
      authorEditsState.jumpCursors = {};
      authorEditsState.source = 'collab';
      authorEditsState.updatedAt = '';
      refreshAuthorAttributionViews();
    }

    function refreshAuthorAttributionViews() {
      if (authorColorBtn) authorColorBtn.classList.toggle('active', Boolean(authorEditsState.enabled));
      renderAuthorLegendBar();
      renderPdfAuthorOverlays();
      const typingInCard = Boolean(
        inlineCardEdit
        && document.activeElement
        && document.activeElement.closest
        && document.activeElement.closest('.inline-tex-editor')
      );
      if (!typingInCard) {
        renderZhPane(true);
      }
      scheduleRenderTexGutter(30);
      scheduleRenderTexHighlight(25);
    }

    async function loadAuthorEdits(action = 'get', silent = false) {
      if (authorEditsState.loading && silent) return null;
      const act = String(action || 'get').trim().toLowerCase();
      authorEditsState.loading = true;
      try {
        let data = null;
        if (typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase && (act === 'get' || act === 'clear')) {
          if (act === 'get') {
            data = await collabProxyRequest(collabState.apiBase + '/edits', { method: 'GET', timeout: 8 });
          } else {
            data = await collabProxyRequest(collabState.apiBase + '/edits', { method: 'POST', payload: { action: 'clear' }, timeout: 8 });
          }
        } else if (IS_MCP_APP) {
          if (!MCP_BRIDGE || (!currentPdfPath && !currentFile)) return null;
          data = await MCP_BRIDGE.callTool(
            'app_edits',
            {
              action: act,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            act === 'git_blame' ? 9 : 4,
          );
        } else {
          if (act === 'clear') {
            const resp = await fetch('/api/edits', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
              body: JSON.stringify({ file: currentFile, action: 'clear' }),
            });
            data = await resp.json();
          } else {
            const qs = `?action=${encodeURIComponent(act)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
            const resp = await fetch('/api/edits' + qs, { cache: 'no-store' });
            if (resp.ok) data = await resp.json();
          }
        }
        if (data && data.ok !== false) {
          applyAuthorEditsPayload(data);
          if (!silent) {
            if (act === 'git_blame') {
              const cnt = (data.authors || []).length;
              showToast(cnt > 0 ? `🎨 已按 Git 作者分色（共 ${cnt} 位作者）` : '未检测到已提交的 .tex 作者记录');
            } else if (act === 'clear') {
              showToast('🧹 已清空本轮多人改动分色记录');
            }
          }
        } else if (!silent && data && data.error) {
          showToast('改动着色提示: ' + data.error);
        }
        return data;
      } catch (e) {
        if (!silent) showToast('加载多人改动分色失败: ' + (e?.message || e));
        return null;
      } finally {
        authorEditsState.loading = false;
      }
    }

    function collectAuthorEditHunks(userName) {
      const hunks = [];
      const files = authorEditsState.files || {};
      const fileKeys = Object.keys(files).sort();
      for (const rel of fileKeys) {
        const lmap = files[rel] || {};
        const lines = [];
        for (const [k, ent] of Object.entries(lmap)) {
          if (ent && ent.user === userName) {
            const ln = Number(k);
            if (ln > 0) lines.push(ln);
          }
        }
        lines.sort((a, b) => a - b);
        for (const ln of lines) {
          const prev = hunks[hunks.length - 1];
          if (prev && prev.file === rel && ln <= prev.end + 1) {
            prev.end = ln;
          } else {
            hunks.push({ file: rel, start: ln, end: ln });
          }
        }
      }
      return hunks;
    }

    async function jumpToAuthorLocation(userName, file, startLine, endLine = startLine, openTexIfHidden = false) {
      let hitItem = null;
      if (currentZh && Array.isArray(currentZh.items)) {
        const fileBase = String(file || '').split('/').pop();
        for (const it of currentZh.items) {
          const itFile = String(it.tex_rel || it.tex_file || currentZh.tex || '').split('/').pop();
          if (fileBase && itFile && itFile !== fileBase) continue;
          const rng = parseItemLineRange(it.lines);
          const sp = currentTex && currentTex.spans && currentTex.spans[it.id];
          const s = (Array.isArray(sp) && sp.length >= 2) ? Number(sp[0]) : (rng ? rng.start : 0);
          const e = (Array.isArray(sp) && sp.length >= 2) ? Number(sp[1]) : (rng ? rng.end : 0);
          if (s > 0 && e >= startLine && s <= endLine) {
            hitItem = it;
            break;
          }
        }
      }
      if (hitItem) {
        selectedZhId = hitItem.id;
        highlightZhCards(true);
        jumpToPdfItem(hitItem.id, hitItem.page);
      }
      const needTex = openTexIfHidden || isTexPaneVisible() || !hitItem;
      if (needTex) {
        if (!isTexPaneVisible()) {
          await setRightPaneMode('tex', hitItem ? hitItem.id : null, false);
        }
        const curRel = (currentTex && (currentTex.tex_rel || currentTex.tex)) || '';
        if (file && curRel !== file && curRel.split('/').pop() !== file.split('/').pop()) {
          await loadTex(false, false, file);
        }
        jumpToTexLine(startLine, endLine, hitItem ? hitItem.id : null, false);
      }
    }

    async function jumpToNextAuthorEdit(userName) {
      const hunks = collectAuthorEditHunks(userName);
      if (!hunks.length) {
        showToast(`未找到 ${userName} 的改动行`);
        return;
      }
      const cur = Number(authorEditsState.jumpCursors[userName] ?? -1);
      const nextIdx = (cur + 1) % hunks.length;
      authorEditsState.jumpCursors[userName] = nextIdx;
      const target = hunks[nextIdx];
      await jumpToAuthorLocation(userName, target.file, target.start, target.end, false);
      const lnTxt = target.end > target.start ? `L${target.start}-L${target.end}` : `L${target.start}`;
      showToast(`🎨 ${userName} · ${target.file}:${lnTxt}（第 ${nextIdx + 1}/${hunks.length} 处改动）`);
    }

    function renderAuthorLegendBar() {
      if (!authorLegendBar || !authorLegendChips) return;
      const authors = authorEditsState.authors || [];
      const shouldShow = Boolean(authorEditsState.enabled && (authors.length > 0 || authorEditsState.pinned));
      authorLegendBar.classList.toggle('open', shouldShow);
      if (authorModeCollabBtn) authorModeCollabBtn.classList.toggle('active', authorEditsState.source !== 'git_blame');
      if (authorModeGitBtn) authorModeGitBtn.classList.toggle('active', authorEditsState.source === 'git_blame');
      if (authorClearBtn) authorClearBtn.style.display = authorEditsState.source === 'git_blame' ? 'none' : '';
      if (authorLegendTitle) {
        authorLegendTitle.textContent = authorEditsState.source === 'git_blame'
          ? '🎨 Git 作者分色'
          : '🎨 多人改动分色';
      }
      authorLegendChips.textContent = '';
      if (!authors.length) {
        const empty = document.createElement('span');
        empty.className = 'muted';
        empty.style.fontSize = '10.5px';
        empty.textContent = authorEditsState.source === 'git_blame'
          ? '未检测到 Git 提交记录'
          : '暂无协同改动记录（协同编辑/合并草稿将自动按人着色，或点击右侧「⎇ 按Git作者」）';
        authorLegendChips.appendChild(empty);
        return;
      }
      for (const a of authors) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'author-chip';
        btn.style.borderColor = hexToRgba(a.color, 0.55);
        btn.style.background = hexToRgba(a.color, 0.13);
        btn.title = `点击循环跳转到 ${a.user} 修改过的 ${a.lineCount} 行位置`;
        const dot = document.createElement('span');
        dot.className = 'author-dot';
        dot.style.background = a.color || '#6aa1ff';
        const lbl = document.createElement('span');
        lbl.textContent = `${a.user} (${a.lineCount}行)`;
        btn.appendChild(dot);
        btn.appendChild(lbl);
        btn.addEventListener('click', () => jumpToNextAuthorEdit(a.user));
        authorLegendChips.appendChild(btn);
      }
    }

    function ensureOverlayLayers(ov) {
      let flashLayer = ov.querySelector('.ov-flash');
      if (!flashLayer) {
        const authorLayer = document.createElement('div');
        authorLayer.className = 'ov-author';
        const lockLayer = document.createElement('div');
        lockLayer.className = 'ov-lock';
        flashLayer = document.createElement('div');
        flashLayer.className = 'ov-flash';
        const hoverLayer = document.createElement('div');
        hoverLayer.className = 'ov-hover';
        const activeLayer = document.createElement('div');
        activeLayer.className = 'ov-active';
        const commentLayer = document.createElement('div');
        commentLayer.className = 'ov-comment';
        const linkLayer = document.createElement('div');
        linkLayer.className = 'ov-link';
        ov.appendChild(authorLayer);
        ov.appendChild(lockLayer);
        ov.appendChild(flashLayer);
        ov.appendChild(hoverLayer);
        ov.appendChild(activeLayer);
        ov.appendChild(commentLayer);
        ov.appendChild(linkLayer);
      }
      return {
        authorLayer: ov.querySelector('.ov-author'),
        lockLayer: ov.querySelector('.ov-lock'),
        flashLayer: ov.querySelector('.ov-flash'),
        hoverLayer: ov.querySelector('.ov-hover'),
        activeLayer: ov.querySelector('.ov-active'),
        commentLayer: ov.querySelector('.ov-comment'),
        linkLayer: ov.querySelector('.ov-link'),
      };
    }

    function renderPdfAuthorOverlays() {
      const hasAny = Boolean(authorEditsState.enabled && (authorEditsState.authors || []).length > 0);
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { authorLayer } = ensureOverlayLayers(ov);
        if (!authorLayer) return;
        authorLayer.textContent = '';
        if (!hasAny) return;
        const regs = regionsByPage[pg] || [];
        regs.forEach(r => {
          const item = itemById[r.id];
          if (!item) return;
          const attrs = getAuthorAttributionForItem(item);
          if (!attrs.length) return;
          const primary = attrs[0];
          const wash = document.createElement('div');
          wash.className = 'pdf-author-wash';
          wash.style.left = (r.rect[0] * 100) + '%';
          wash.style.top = (r.rect[1] * 100) + '%';
          wash.style.width = ((r.rect[2] - r.rect[0]) * 100) + '%';
          wash.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
          wash.style.background = hexToRgba(primary.color, 0.11);
          authorLayer.appendChild(wash);

          const bar = document.createElement('div');
          bar.className = 'pdf-author-bar';
          bar.style.left = `max(2px, calc(${(r.rect[0] * 100).toFixed(3)}% - 8px))`;
          bar.style.top = (r.rect[1] * 100) + '%';
          bar.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
          if (attrs.length === 1) {
            bar.style.background = primary.color;
          } else {
            const stops = attrs.slice(0, 4).map((a, idx, arr) => {
              const p0 = Math.round((idx / arr.length) * 100);
              const p1 = Math.round(((idx + 1) / arr.length) * 100);
              return `${a.color} ${p0}% ${p1}%`;
            });
            bar.style.background = `linear-gradient(to bottom, ${stops.join(', ')})`;
          }
          const summary = attrs.map(a => `● ${a.user} (${a.count}行)`).join(' · ');
          bar.title = `${summary} · 点击跳源码定位`;
          bar.addEventListener('click', (ev) => {
            ev.stopPropagation();
            jumpToAuthorLocation(primary.user, primary.file, primary.firstLine, primary.firstLine, true);
          });
          authorLayer.appendChild(bar);
        });
      });
    }

    function renderPdfLockOverlays() {
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { lockLayer } = ensureOverlayLayers(ov);
        lockLayer.innerHTML = '';
        if (!showPdfLockMarks || lockedSet.size === 0) return;
        const regs = regionsByPage[pg] || [];
        regs.forEach(r => {
          if (!lockedSet.has(r.id)) return;
          const rail = document.createElement('div');
          rail.className = 'pdf-lock-rail';
          rail.style.left = `max(0px, calc(${(r.rect[0] * 100).toFixed(3)}% - 3px))`;
          rail.style.top = (r.rect[1] * 100) + '%';
          rail.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
          lockLayer.appendChild(rail);
        });
      });
    }

    function flashPdfBlock(itemId) {
      if (flashTimer) clearTimeout(flashTimer);
      flashingItemId = itemId;
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { flashLayer } = ensureOverlayLayers(ov);
        flashLayer.innerHTML = '';
        if (itemId && regionsById[itemId]) {
          regionsById[itemId].forEach(r => {
            if (r.page !== pg) return;
            const box = document.createElement('div');
            box.className = 'pdf-flash-box';
            box.style.left = (r.rect[0] * 100) + '%';
            box.style.top = (r.rect[1] * 100) + '%';
            box.style.width = ((r.rect[2] - r.rect[0]) * 100) + '%';
            box.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
            flashLayer.appendChild(box);
          });
        }
      });
      flashTimer = setTimeout(() => {
        flashingItemId = null;
        viewer.querySelectorAll('.page-overlay .ov-flash').forEach(el => { el.innerHTML = ''; });
      }, 1150);
    }

    function renderPdfHoverOverlays() {
      const hoverRects = (hoverSent && hoverSent.enIndices.length) ? getEnRectsFor(hoverSent.itemId, hoverSent.enIndices) : [];
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { hoverLayer } = ensureOverlayLayers(ov);
        hoverLayer.innerHTML = '';
        hoverRects.forEach(rp => {
          if (rp.page !== pg) return;
          const sbox = document.createElement('div');
          sbox.className = 'pdf-sent-hover-box';
          sbox.style.left = (rp.rect[0] * 100) + '%';
          sbox.style.top = (rp.rect[1] * 100) + '%';
          sbox.style.width = ((rp.rect[2] - rp.rect[0]) * 100) + '%';
          sbox.style.height = ((rp.rect[3] - rp.rect[1]) * 100) + '%';
          hoverLayer.appendChild(sbox);
        });
      });
    }

    function renderPdfActiveOverlays() {
      const hasActiveSent = !!(activeSent && activeSent.itemId === selectedZhId && activeSent.enIndices.length);
      const activeRects = hasActiveSent ? getEnRectsFor(activeSent.itemId, activeSent.enIndices) : [];
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { activeLayer } = ensureOverlayLayers(ov);
        activeLayer.innerHTML = '';
        activeRects.forEach(rp => {
          if (rp.page !== pg) return;
          const sbox = document.createElement('div');
          sbox.className = 'pdf-sent-hl-box';
          sbox.style.left = (rp.rect[0] * 100) + '%';
          sbox.style.top = (rp.rect[1] * 100) + '%';
          sbox.style.width = ((rp.rect[2] - rp.rect[0]) * 100) + '%';
          sbox.style.height = ((rp.rect[3] - rp.rect[1]) * 100) + '%';
          activeLayer.appendChild(sbox);
        });
      });
    }

    function findMatchingEnSentIndices(item, quoteText) {
      if (!item || !quoteText || !item.sent_map || !Array.isArray(item.sent_map.en_sents)) return [];
      const norm = (s) => String(s || '').toLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g, ' ').trim();
      const qNorm = norm(quoteText);
      if (qNorm.length < 10) return [];
      const sents = item.sent_map.en_sents;
      const hits = [];
      for (let i = 0; i < sents.length; i++) {
        const sNorm = norm(sents[i] && sents[i].text);
        if (!sNorm) continue;
        if (sNorm.includes(qNorm) || (sNorm.length >= 16 && qNorm.includes(sNorm))) {
          hits.push(i);
        }
      }
      if (hits.length) return hits;
      const qWords = new Set(qNorm.split(' ').filter(w => w.length >= 3));
      if (qWords.size < 3) return [];
      let bestIdx = -1;
      let bestScore = 0;
      for (let i = 0; i < sents.length; i++) {
        const sWords = norm(sents[i] && sents[i].text).split(' ').filter(w => w.length >= 3);
        if (!sWords.length) continue;
        let overlap = 0;
        for (const w of sWords) {
          if (qWords.has(w)) overlap += 1;
        }
        const score = overlap / Math.min(qWords.size, sWords.length);
        if (score > bestScore) {
          bestScore = score;
          bestIdx = i;
        }
      }
      return (bestIdx >= 0 && bestScore >= 0.55) ? [bestIdx] : [];
    }

    function renderPdfCommentOverlays() {
      const threads = (commentsData && Array.isArray(commentsData.threads)) ? commentsData.threads : [];
      const openByItem = new Map();
      for (const t of threads) {
        if (!t || t.status === 'resolved' || !t.item_id) continue;
        if (!openByItem.has(t.item_id)) openByItem.set(t.item_id, []);
        openByItem.get(t.item_id).push(t);
      }
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { commentLayer } = ensureOverlayLayers(ov);
        if (!commentLayer) return;
        commentLayer.textContent = '';
        if (!openByItem.size) return;

        const regs = regionsByPage[pg] || [];
        const pinnedItems = new Set();
        regs.forEach(r => {
          const list = openByItem.get(r.id);
          if (!list || !list.length) return;
          const it = itemById[r.id];
          const sentIdxSet = new Set();
          if (it) {
            for (const th of list) {
              if (th.quote) {
                for (const idx of findMatchingEnSentIndices(it, th.quote)) sentIdxSet.add(idx);
              }
            }
          }
          if (sentIdxSet.size && !pinnedItems.has(r.id)) {
            const rects = getEnRectsFor(r.id, Array.from(sentIdxSet));
            rects.forEach(rp => {
              if (rp.page !== pg) return;
              const hl = document.createElement('div');
              hl.className = 'pdf-comment-sent-hl';
              hl.style.left = (rp.rect[0] * 100) + '%';
              hl.style.top = (rp.rect[1] * 100) + '%';
              hl.style.width = ((rp.rect[2] - rp.rect[0]) * 100) + '%';
              hl.style.height = ((rp.rect[3] - rp.rect[1]) * 100) + '%';
              commentLayer.appendChild(hl);
            });
          } else if (!sentIdxSet.size) {
            const wash = document.createElement('div');
            wash.className = 'pdf-comment-wash';
            wash.style.left = (r.rect[0] * 100) + '%';
            wash.style.top = (r.rect[1] * 100) + '%';
            wash.style.width = ((r.rect[2] - r.rect[0]) * 100) + '%';
            wash.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
            commentLayer.appendChild(wash);
          }

          if (!pinnedItems.has(r.id)) {
            pinnedItems.add(r.id);
            const pin = document.createElement('button');
            pin.type = 'button';
            pin.className = 'pdf-comment-pin';
            pin.textContent = list.length > 1 ? `💬${list.length}` : '💬';
            // Route left-column pins to the outer left margin so they never occlude right-column text or rails
            const isLeftCol = (r.rect[2] < 0.54 && r.rect[0] < 0.35);
            const pinLeftPct = isLeftCol
              ? Math.max(2.0, r.rect[0] * 100 - 2.6)
              : Math.min(97.8, r.rect[2] * 100 + 2.0);
            pin.style.left = pinLeftPct.toFixed(2) + '%';
            pin.style.top = (r.rect[1] * 100) + '%';
            const firstMsg = (list[0].messages && list[0].messages[0]) ? list[0].messages[0] : null;
            const preview = firstMsg ? `${firstMsg.author || 'Author'}: ${String(firstMsg.text || '').slice(0, 72)}` : '';
            pin.title = `${list.length} 条未解决批注 (${r.id})${preview ? '\n' + preview : ''}\n点击查看右侧批注`;
            pin.addEventListener('click', (ev) => {
              ev.stopPropagation();
              focusCommentThreadFromPdf(list[0].id, r.id);
            });
            commentLayer.appendChild(pin);
          }
        });
      });
    }

    function renderPdfOverlays() {
      renderPdfLockOverlays();
      renderPdfAuthorOverlays();
      renderPdfHoverOverlays();
      renderPdfActiveOverlays();
      renderPdfCommentOverlays();
    }

    async function postLockAction(action, ids = [], mode = null) {
      try {
        let data;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) {
            showToast('MCP 桥接未就绪，暂无法更新锁定');
            return;
          }
          const toolArgs = {
            action,
            ids,
            file: currentFile || undefined,
            pdf_path: currentPdfPath || undefined,
            zh_path: currentZhPath || undefined,
          };
          if (mode) toolArgs.mode = mode;
          data = await MCP_BRIDGE.callTool('app_update_locks', toolArgs, 10);
          if (!data || data.error) {
            showToast('锁定更新失败: ' + (data?.error || 'unknown error'));
            return;
          }
        } else {
          const payload = { file: currentFile, action, ids };
          if (mode) payload.mode = mode;
          const res = await fetch('/api/locks', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: JSON.stringify(payload),
          });
          data = await res.json();
          if (!res.ok || data.error) {
            showToast('锁定更新失败: ' + (data.error || res.status));
            return;
          }
        }
        lockedSet = new Set(data.locked_ids || []);
        lockMode = data.mode === 'force_ask' ? 'force_ask' : 'deny';
        if (currentZh) {
          currentZh.locked_ids = data.locked_ids || [];
          currentZh.lock_mode = lockMode;
          currentZh.mode = lockMode;
          currentZh.locks_mtime = data.locks_mtime || Date.now() / 1000;
          (currentZh.items || []).forEach(it => { it.locked = lockedSet.has(it.id); });
        }
        renderLockControls();
        renderZhPane(true);
        renderPdfLockOverlays();
        const unmatched = Array.isArray(data.unmatched) ? data.unmatched : [];
        const warnings = Array.isArray(data.warnings) ? data.warnings : [];
        if (action === 'set_mode') {
          showToast(lockMode === 'deny' ? '已切换为：硬锁禁改模式（Agent 绝对无法修改锁定段）' : '已切换为：强询问模式（Agent 碰触锁定段时强制弹窗确认）');
        } else if (warnings.length > 0) {
          showToast(warnings[0]);
        } else if (unmatched.length > 0) {
          showToast(`未能在 .tex 中定位 ${unmatched.join(', ')}（未写入空锁，当前共锁定 ${lockedSet.size} 处）`);
        } else {
          const n = lockedSet.size;
          showToast(`已更新锁定状态（当前共锁定 ${n} 处）`);
        }
      } catch (e) {
        console.error(e);
        showToast('锁定请求异常: ' + (e?.message || ''));
      }
    }

    function renderLockControls() {
      const nLocked = lockedSet.size;
      if (lockMenuBtn) {
        lockMenuBtn.textContent = `🔒 锁定管理 (${nLocked}) ▾`;
        lockMenuBtn.classList.toggle('active', nLocked > 0);
      }
      if (filterLockedBtn) {
        filterLockedBtn.textContent = `仅已锁 (${nLocked})`;
      }
      if (lockModeStatus) {
        lockModeStatus.textContent = lockMode === 'deny' ? '硬锁禁改' : '弹窗确认';
      }
      if (lockModeDenyBtn) lockModeDenyBtn.classList.toggle('active', lockMode === 'deny');
      if (lockModeAskBtn) lockModeAskBtn.classList.toggle('active', lockMode === 'force_ask');
      if (pdfLockMarkBtn) pdfLockMarkBtn.classList.toggle('active', showPdfLockMarks);

      if (!lockSecList) return;
      if (!currentZh || !currentZh.available) {
        lockSecList.textContent = '';
        return;
      }
      const groups = [];
      const gMap = {};
      (currentZh.items || []).forEach(it => {
        const g = it.section_group || '其他';
        if (!gMap[g]) {
          gMap[g] = [];
          groups.push(g);
        }
        gMap[g].push(it.id);
      });
      lockSecList.innerHTML = '';
      groups.forEach(g => {
        const ids = gMap[g];
        const cnt = ids.filter(id => lockedSet.has(id)).length;
        const allLocked = cnt === ids.length && ids.length > 0;
        const row = document.createElement('div');
        row.className = 'lock-sec-row';
        const left = document.createElement('div');
        left.innerHTML = `<span class="sec-name"></span><span class="sec-cnt">${cnt}/${ids.length}</span>`;
        left.querySelector('.sec-name').textContent = g;
        const btn = document.createElement('button');
        btn.className = allLocked ? 'all-locked' : '';
        btn.textContent = allLocked ? '🔓 解锁整节' : '🔒 锁整节';
        btn.onclick = (e) => {
          e.stopPropagation();
          postLockAction(allLocked ? 'unlock' : 'lock', ids);
        };
        row.appendChild(left);
        row.appendChild(btn);
        lockSecList.appendChild(row);
      });
    }

    function updateZhSentenceClasses() {
      zhList.querySelectorAll('.zh-card').forEach(card => {
        const cid = card.dataset.id;
        const it = itemById[cid];
        const prevEl = card.querySelector('.zh-en-preview');
        const isActCard = activeSent && activeSent.itemId === cid && activeSent.enIndices.length > 0;
        const isHovCard = hoverSent && hoverSent.itemId === cid && hoverSent.enIndices.length > 0;

        if (prevEl && it) {
          if (isActCard && it.sent_map && Array.isArray(it.sent_map.en_sents)) {
            const enTxt = activeSent.enIndices
              .map(i => it.sent_map.en_sents[i]?.text || '')
              .filter(Boolean)
              .join(' ');
            if (enTxt && prevEl.textContent !== enTxt) {
              prevEl.textContent = enTxt;
            }
            prevEl.classList.add('is-sent-preview');
          } else {
            const defTxt = it.en_preview || '';
            if (prevEl.textContent !== defTxt) {
              prevEl.textContent = defTxt;
            }
            prevEl.classList.remove('is-sent-preview');
          }
        }

        card.querySelectorAll('.zh-sent').forEach(sp => {
          const sIdx = Number(sp.dataset.sidx);
          const isAct = isActCard && activeSent.zhIndices.includes(sIdx);
          const isHov = !isAct && isHovCard && hoverSent.zhIndices.includes(sIdx);
          sp.classList.toggle('is-active', !!isAct);
          sp.classList.toggle('is-hover', !!isHov);
        });
      });
    }

    function jumpToPdfRects(rects, fallbackItemId, fallbackPage) {
      if (!alignmentReady()) {
        showToast(diffPdfState?.active ? '请返回原论文后再定位译文' : 'PDF 已更新，正在等待新对照');
        return;
      }
      if (!rects || !rects.length) {
        jumpToPdfItem(fallbackItemId, fallbackPage);
        return;
      }
      const primary = rects.find(r => r.page === currentPage) || rects[0];
      const pageCard = viewer.querySelector(`.page-card[data-page="${primary.page}"]`);
      if (!pageCard) {
        jumpToPage(primary.page);
        renderPdfOverlays();
        return;
      }
      suppressAutoFollowBriefly(750);
      cancelPendingViewportRestore();
      currentPage = primary.page;
      pageInput.value = primary.page;
      ensureMcpPageLoaded(primary.page, 8);
      const cardRect = pageCard.getBoundingClientRect();
      const vRect = viewer.getBoundingClientRect();
      const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
      const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;

      const sentTopPx = cardTopInViewer + primary.rect[1] * pageCard.clientHeight;
      const sentBotPx = cardTopInViewer + primary.rect[3] * pageCard.clientHeight;
      const visTop = viewer.scrollTop + 48;
      const visBot = viewer.scrollTop + viewer.clientHeight - 48;

      let targetY = viewer.scrollTop;
      if (sentTopPx < visTop || sentBotPx > visBot) {
        targetY = Math.max(0, sentTopPx - viewer.clientHeight * 0.30);
      }

      const left = cardLeftInViewer + primary.rect[0] * pageCard.clientWidth;
      const right = cardLeftInViewer + primary.rect[2] * pageCard.clientWidth;
      let targetX = viewer.scrollLeft;
      if (left < targetX || right > targetX + viewer.clientWidth) {
        targetX = Math.max(0, (left + right - viewer.clientWidth) / 2);
      }
      viewer.scrollTo({ left: targetX, top: targetY, behavior: 'smooth' });
      renderPdfOverlays();
    }

    let zhJumpSequence = 0;
    function jumpToZhItem(itemId, flash = true, sentenceIndex = null) {
      const item = itemById[itemId];
      if (!item) return;
      selectedZhId = itemId;
      const sequence = ++zhJumpSequence;
      suppressAutoFollowBriefly();

      if (!zhVisible) {
        zhVisible = true;
        applyLayoutState();
      }

      let needRerender = false;
      if (zhFilterInput.value.trim()) {
        zhFilterInput.value = '';
        needRerender = true;
      }
      if (zhFilterMode === 'todo' && !item.is_todo) {
        zhFilterMode = 'all';
        safeStorageSet('paper_zh_filter', 'all');
        scheduleSaveUiState();
        needRerender = true;
      } else if (zhFilterMode === 'locked' && !lockedSet.has(item.id)) {
        zhFilterMode = 'all';
        safeStorageSet('paper_zh_filter', 'all');
        scheduleSaveUiState();
        needRerender = true;
      } else if (zhFilterMode === 'page' && !itemMatchesPage(item, currentPage)) {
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

      renderPdfOverlays();

      requestAnimationFrame(() => {
        if (sequence !== zhJumpSequence || selectedZhId !== itemId || itemById[itemId] !== item) return;
        updateZhSentenceClasses();
        const card = zhList.querySelector(`.zh-card[data-id="${CSS.escape(itemId)}"]`);
        if (card) {
          const sentence = Number.isInteger(sentenceIndex)
            ? card.querySelector(`.zh-sent[data-sidx="${sentenceIndex}"]`) : null;
          scrollChildIntoContainer(zhList, sentence || card, 'center', 'smooth');
          if (flash) {
            card.classList.remove('flash-ring');
            void card.offsetWidth;
            card.classList.add('flash-ring');
          }
        }
      });
    }

    function jumpToPdfItem(itemId, fallbackPage) {
      const regs = regionsById[itemId];
      if (!regs?.length) {
        // A companion page hint can be stale, or an implicit page 1.
        showToast(`段落 ${itemId} 未匹配到英文原文，已保留当前阅读位置`);
        renderPdfOverlays();
        return;
      }
      jumpToPdfRects(regs, itemId, fallbackPage);
    }


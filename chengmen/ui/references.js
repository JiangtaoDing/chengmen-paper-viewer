    function isVenueRefsModalOpen() {
      return Boolean(venueRefsModal && venueRefsModal.classList.contains('open'));
    }

    function vrTierMeta(tier) {
      const t = String(tier || 'Other');
      const low = t.toLowerCase();
      if (low.includes('best') || low.includes('outstanding')) return { cls: 'vr-tier-best', text: '🏆 ' + t };
      if (low.includes('spotlight') || low.includes('featured')) return { cls: 'vr-tier-spotlight', text: '⭐ ' + t };
      if (low.includes('oral')) return { cls: 'vr-tier-oral', text: '🎤 ' + t };
      if (low.includes('high') || low.includes('dossier')) return { cls: 'vr-tier-high', text: '🔥 ' + t };
      return { cls: 'vr-tier-other', text: t };
    }

    async function callVenueRefsApi(kind, payload = {}) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) throw new Error('MCP 桥接未就绪');
        const toolMap = {
          get: 'app_get_venue_refs',
          save: 'app_save_venue_refs',
          search: 'app_search_venue_refs',
          download: 'app_download_venue_ref',
        };
        const toolName = toolMap[kind] || 'app_get_venue_refs';
        return await MCP_BRIDGE.callTool(
          toolName,
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          7,
        );
      }
      if (kind === 'get') {
        const url = `/api/venue_refs${currentFile ? '?file=' + encodeURIComponent(currentFile) : ''}`;
        const res = await fetch(url, { cache: 'no-store' });
        const data = await res.json();
        if (!res.ok) throw new Error(data?.error || ('HTTP ' + res.status));
        return data;
      }
      const epMap = {
        save: '/api/venue_refs',
        search: '/api/venue_refs/search',
        download: '/api/venue_refs/download',
      };
      const res = await fetch(epMap[kind] || '/api/venue_refs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, ...payload }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data?.error || ('HTTP ' + res.status));
      return data;
    }

    function updateVenueRefsToolbarBtn() {
      const d = venueRefsData;
      const tv = (d && d.target_venue) ? d.target_venue.trim() : '';
      const st = (d && d.stats) ? d.stats : {};
      const minReq = Number(st.min_ref_papers || d?.min_ref_papers || 12);
      const localPdfs = Number(st.total_local_pdf_count || 0);
      const selectedCnt = Number(st.selected_count || 0);
      const quotaMet = Boolean(st.quota_met);

      if (venueRefsBtn) {
        venueRefsBtn.classList.remove('vr-ok', 'vr-warn');
        if (tv) {
          const shortTv = tv.length > 14 ? tv.slice(0, 14) + '…' : tv;
          venueRefsBtn.textContent = `🎯 ${shortTv} · ${localPdfs}/${minReq}`;
          venueRefsBtn.classList.add(quotaMet ? 'vr-ok' : 'vr-warn');
          venueRefsBtn.title = `目标会刊：${tv}｜本地参考 PDF：${localPdfs}/${minReq} 篇（已选 ${selectedCnt} 篇注入审校）· Alt+V`;
        } else {
          venueRefsBtn.textContent = `🎯 设会刊 (${localPdfs}/${minReq})`;
          venueRefsBtn.classList.add('vr-warn');
          venueRefsBtn.title = '尚未设置目标期刊/会议！点击设置并检索下载 ≥12 篇顶配参考论文 (Alt+V)';
        }
      }
      if (reviewVenuePill) {
        if (tv) {
          reviewVenuePill.textContent = `${tv} · ${selectedCnt || localPdfs} 篇标杆`;
        } else {
          reviewVenuePill.textContent = '未设会刊（点击设置）';
        }
      }
      if (vrQuotaPill) {
        vrQuotaPill.classList.toggle('ok', quotaMet);
        vrQuotaPill.textContent = tv
          ? `${tv} · ${localPdfs}/${minReq} PDF${quotaMet ? ' ✓达标' : ' · 需补齐'}`
          : `未设会刊 · ${localPdfs}/${minReq} PDF`;
      }
    }

    function buildVenueBenchmarkPromptBlock() {
      if (!venueRefsData) return '';
      const tv = (venueRefsData.target_venue || '').trim();
      const papers = Array.isArray(venueRefsData.papers) ? venueRefsData.papers : [];
      const selected = papers.filter(p => p && p.selected);
      const summary = (venueRefsData.style_summary || venueRefsData.style_guide_excerpt || '').trim();
      if (!tv && !selected.length && !summary) return '';

      const lines = ['### 🎯 目标会刊与顶配参考标杆'];
      if (tv) {
        const vtLabel = venueRefsData.venue_type === 'journal'
          ? '期刊（优先 Best / Featured / 高引标杆）'
          : '顶会（优先 Best Paper / Spotlight，不足再补 Oral）';
        lines.push(`- **目标会刊**: ${tv} · ${vtLabel}`);
      }
      const kws = Array.isArray(venueRefsData.domain_keywords) ? venueRefsData.domain_keywords : [];
      if (kws.length) {
        lines.push(`- **对标领域**: ${kws.join(', ')}`);
      }
      if (venueRefsData.style_guide_exists && venueRefsData.style_guide_path) {
        lines.push(`- **风格基准文档**: \`${venueRefsData.style_guide_path}\``);
      }
      if (summary) {
        lines.push(`- **会刊写作与审稿基准要点**: ${summary.slice(0, 650)}`);
      }
      if (selected.length) {
        lines.push(`- **当前对标的同会刊顶配参考论文（共 ${selected.length} 篇，展示前 ${Math.min(12, selected.length)} 篇）**:`);
        selected.slice(0, 12).forEach(p => {
          const vPart = [p.venue, p.year && !String(p.venue || '').includes(String(p.year)) ? String(p.year) : ''].filter(Boolean).join(' ');
          const locPart = p.local_path ? ` · \`${p.local_path}\`` : '';
          const tkPart = p.takeaway ? ` — ${p.takeaway}` : '';
          lines.push(`  - [${p.tier || 'Ref'}] **${p.title}**${vPart ? ' (' + vPart + ')' : ''}${locPart}${tkPart}`);
        });
      }
      return lines.join('\n');
    }

    async function loadVenueRefs(silent = true) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return null;
      try {
        const res = await callVenueRefsApi('get');
        if (res && res.ok) {
          venueRefsData = res;
          updateVenueRefsToolbarBtn();
          if (isVenueRefsModalOpen()) renderVenueRefsModal(false);
          return res;
        }
      } catch (e) {
        if (!silent) showToast('读取会刊配置失败: ' + (e?.message || e));
      }
      return null;
    }

    function setVrStatus(msg) {
      if (vrStatusLine) vrStatusLine.textContent = msg || '';
    }

    function renderVrSearchResults() {
      if (!vrSearchSection || !vrSearchList) return;
      if (!Array.isArray(vrSearchResults) || !vrSearchResults.length) {
        vrSearchSection.style.display = 'none';
        return;
      }
      vrSearchSection.style.display = 'flex';
      vrSearchList.textContent = '';
      const frag = document.createDocumentFragment();
      vrSearchResults.forEach(p => {
        const row = document.createElement('div');
        row.className = 'vr-paper-row';

        const chk = document.createElement('input');
        chk.type = 'checkbox';
        chk.checked = vrSearchSelectedIds.has(p.id);
        chk.disabled = Boolean(p.already_downloaded);
        chk.onchange = () => {
          if (chk.checked) vrSearchSelectedIds.add(p.id);
          else vrSearchSelectedIds.delete(p.id);
        };
        row.appendChild(chk);

        const main = document.createElement('div');
        main.className = 'vr-paper-main';
        const ttl = document.createElement('div');
        ttl.className = 'vr-paper-title';
        ttl.textContent = p.title || '(无标题)';
        main.appendChild(ttl);

        const meta = document.createElement('div');
        meta.className = 'vr-paper-meta';
        const tm = vrTierMeta(p.tier);
        const tb = document.createElement('span');
        tb.className = 'vr-tier-badge ' + tm.cls;
        tb.textContent = tm.text;
        meta.appendChild(tb);

        const infoParts = [];
        if (p.venue) infoParts.push(p.venue);
        else if (p.year) infoParts.push(String(p.year));
        if (typeof p.citations === 'number') infoParts.push(`引用 ${p.citations}`);
        if (typeof p.relevance_score === 'number') infoParts.push(`相关度 ${p.relevance_score}`);
        if (Array.isArray(p.authors) && p.authors.length) {
          infoParts.push(p.authors.slice(0, 3).join(', ') + (p.authors.length > 3 ? ' et al.' : ''));
        }
        if (p.already_downloaded) infoParts.push('✅ 已在本地库');
        const infoSpan = document.createElement('span');
        infoSpan.textContent = infoParts.join(' · ');
        meta.appendChild(infoSpan);
        main.appendChild(meta);
        row.appendChild(main);

        const btns = document.createElement('div');
        btns.className = 'vr-paper-btns';
        const dlBtn = document.createElement('button');
        dlBtn.type = 'button';
        dlBtn.textContent = p.already_downloaded ? '✅ 已下载' : '⬇ 下载';
        dlBtn.disabled = vrBusy || Boolean(p.already_downloaded);
        dlBtn.onclick = () => downloadSingleRef(p);
        btns.appendChild(dlBtn);
        if (p.url) {
          const linkBtn = document.createElement('button');
          linkBtn.type = 'button';
          linkBtn.textContent = '🔗 主页';
          linkBtn.onclick = () => {
            if (IS_MCP_APP && MCP_BRIDGE && MCP_BRIDGE.openLink) MCP_BRIDGE.openLink(p.url);
            else window.open(p.url, '_blank', 'noopener,noreferrer');
          };
          btns.appendChild(linkBtn);
        }
        row.appendChild(btns);
        frag.appendChild(row);
      });
      vrSearchList.appendChild(frag);
    }

    async function openLocalRefPdf(absPath) {
      if (!absPath) return;
      if (IS_MCP_APP && MCP_BRIDGE) {
        closeVenueRefsModal();
        await selectPaperViaMcp({ pdf_path: absPath });
        showToast('已在阅读器中打开参考论文（点「📂 换论文」可一键切回主论文）');
      } else {
        showToast('本地路径：' + absPath);
      }
    }

    function renderVenueRefsModal(syncInputs = true) {
      const d = venueRefsData || {};
      updateVenueRefsToolbarBtn();
      if (syncInputs) {
        if (vrVenueInput) vrVenueInput.value = d.target_venue || '';
        if (vrVenueTypeSelect) vrVenueTypeSelect.value = d.venue_type === 'journal' ? 'journal' : 'conference';
        if (vrMinPapersInput) vrMinPapersInput.value = String(d.min_ref_papers || 12);
        if (vrKeywordsInput) vrKeywordsInput.value = Array.isArray(d.domain_keywords) ? d.domain_keywords.join(', ') : '';
        if (vrStyleSummaryInput) vrStyleSummaryInput.value = d.style_summary || d.style_guide_excerpt || '';
      }
      if (vrRefDirHint) {
        vrRefDirHint.textContent = d.ref_papers_dir ? `保存目录: ${d.ref_papers_dir}` : '';
      }
      const unreg = Array.isArray(d.unregistered_pdfs) ? d.unregistered_pdfs : [];
      if (vrImportLocalBtn) {
        vrImportLocalBtn.style.display = unreg.length > 0 ? 'inline-flex' : 'none';
        vrImportLocalBtn.textContent = `➕ 导入 ${unreg.length} 篇本地 PDF`;
      }

      if (vrLibraryList) {
        vrLibraryList.textContent = '';
        const papers = Array.isArray(d.papers) ? d.papers : [];
        const st = d.stats || {};
        if (vrLibraryTitle) {
          vrLibraryTitle.textContent = `📚 当前项目参考论文库（已登记 ${papers.length} 篇 · 本地 PDF ${st.total_local_pdf_count || 0}/${st.min_ref_papers || 12} · 已选注入 ${st.selected_count || 0} 篇）`;
        }
        if (!papers.length) {
          const emp = document.createElement('div');
          emp.className = 'muted';
          emp.style.padding = '8px';
          emp.textContent = '暂未登记顶配参考论文。填写上方目标会刊与领域关键词后，点击「🔎 检索顶配标杆」即可一键批量下载 ≥12 篇 Best Paper / Spotlight / Oral PDF 到 ref_papers/。';
          vrLibraryList.appendChild(emp);
        } else {
          const frag = document.createDocumentFragment();
          papers.forEach((p, idx) => {
            const row = document.createElement('div');
            row.className = 'vr-paper-row';

            const chk = document.createElement('input');
            chk.type = 'checkbox';
            chk.checked = Boolean(p.selected);
            chk.title = '勾选后在审校/提问 Prompt 中自动带入此标杆论文';
            chk.onchange = async () => {
              p.selected = chk.checked;
              await persistVenuePapersMutation(papers);
            };
            row.appendChild(chk);

            const main = document.createElement('div');
            main.className = 'vr-paper-main';
            const ttl = document.createElement('div');
            ttl.className = 'vr-paper-title';
            ttl.textContent = p.title || '(无标题)';
            main.appendChild(ttl);

            const meta = document.createElement('div');
            meta.className = 'vr-paper-meta';
            const tm = vrTierMeta(p.tier);
            const tb = document.createElement('span');
            tb.className = 'vr-tier-badge ' + tm.cls;
            tb.textContent = tm.text;
            meta.appendChild(tb);

            const parts = [];
            if (p.venue) parts.push(p.venue);
            else if (p.year) parts.push(String(p.year));
            if (typeof p.citations === 'number') parts.push(`引用 ${p.citations}`);
            parts.push(p.local_exists ? `📄 ${p.local_path}` : '☁ 仅元数据');
            const mSpan = document.createElement('span');
            mSpan.textContent = parts.join(' · ');
            meta.appendChild(mSpan);
            main.appendChild(meta);

            if (p.takeaway) {
              const tk = document.createElement('div');
              tk.className = 'muted';
              tk.style.fontSize = '10.5px';
              tk.textContent = '💡 ' + p.takeaway;
              main.appendChild(tk);
            }
            row.appendChild(main);

            const btns = document.createElement('div');
            btns.className = 'vr-paper-btns';
            if (p.local_exists && p.local_abs_path && p.local_abs_path.toLowerCase().endsWith('.pdf')) {
              const openBtn = document.createElement('button');
              openBtn.type = 'button';
              openBtn.textContent = '📄 阅读 PDF';
              openBtn.onclick = () => openLocalRefPdf(p.local_abs_path);
              btns.appendChild(openBtn);
            } else if (!p.local_exists) {
              const dlBtn = document.createElement('button');
              dlBtn.type = 'button';
              dlBtn.textContent = '⬇ 下载 PDF';
              dlBtn.disabled = vrBusy;
              dlBtn.onclick = () => downloadSingleRef(p);
              btns.appendChild(dlBtn);
            }
            const rmBtn = document.createElement('button');
            rmBtn.type = 'button';
            rmBtn.textContent = '✕ 移除';
            rmBtn.onclick = async () => {
              const next = papers.filter((_, j) => j !== idx);
              await persistVenuePapersMutation(next);
            };
            btns.appendChild(rmBtn);
            row.appendChild(btns);
            frag.appendChild(row);
          });
          vrLibraryList.appendChild(frag);
        }
      }

      if (vrLocalDossiersRow) {
        const notes = (d.local_scan && Array.isArray(d.local_scan.notes)) ? d.local_scan.notes : [];
        const dirs = (d.local_scan && Array.isArray(d.local_scan.dirs)) ? d.local_scan.dirs : [];
        if (notes.length || dirs.length > 1) {
          vrLocalDossiersRow.style.display = 'block';
          vrLocalDossiersRow.textContent = `📁 已自动发现本地参考目录：${dirs.join('、') || 'ref_papers'}（含 ${notes.length} 份 Markdown 拆解笔记 / 风格基准）`;
        } else {
          vrLocalDossiersRow.style.display = 'none';
        }
      }
      renderVrSearchResults();
    }

    async function persistVenuePapersMutation(nextPapers) {
      try {
        const res = await callVenueRefsApi('save', { papers: nextPapers });
        if (res && res.ok) {
          venueRefsData = res;
          renderVenueRefsModal(false);
        }
      } catch (e) {
        showToast('更新参考库失败: ' + (e?.message || e));
      }
    }

    async function saveVenueRefsFromModal(silent = false) {
      const payload = {
        target_venue: (vrVenueInput ? vrVenueInput.value : '').trim(),
        venue_type: vrVenueTypeSelect ? vrVenueTypeSelect.value : 'conference',
        min_ref_papers: Math.max(1, Math.min(50, Number(vrMinPapersInput ? vrMinPapersInput.value : 12) || 12)),
        domain_keywords: (vrKeywordsInput ? vrKeywordsInput.value : '').trim(),
        style_summary: (vrStyleSummaryInput ? vrStyleSummaryInput.value : '').trim(),
      };
      try {
        const res = await callVenueRefsApi('save', payload);
        if (res && res.ok) {
          venueRefsData = res;
          renderVenueRefsModal(false);
          if (!silent) {
            setVrStatus(`✅ 已保存目标会刊配置：${res.target_venue || '(未填)'}（最低要求 ${res.min_ref_papers} 篇）`);
            showToast('已保存目标会刊与参考库配置');
          }
          return res;
        }
      } catch (e) {
        setVrStatus('❌ 保存失败: ' + (e?.message || e));
        if (!silent) showToast('保存会刊配置失败: ' + (e?.message || e));
      }
      return null;
    }

    async function searchVenueRefsFromModal() {
      if (vrBusy) return;
      const tv = (vrVenueInput ? vrVenueInput.value : '').trim();
      if (!tv) {
        showToast('请先填写目标期刊或会议（例如 ICML 2027）');
        if (vrVenueInput) vrVenueInput.focus();
        return;
      }
      vrBusy = true;
      if (vrSearchBtn) vrSearchBtn.disabled = true;
      setVrStatus(`🔎 正在检索 ${tv} 顶配标杆论文（Best Paper / Spotlight → Oral）...`);
      try {
        await saveVenueRefsFromModal(true);
        const res = await callVenueRefsApi('search', {
          target_venue: tv,
          venue_type: vrVenueTypeSelect ? vrVenueTypeSelect.value : 'conference',
          domain_keywords: (vrKeywordsInput ? vrKeywordsInput.value : '').trim(),
          limit: 24,
        });
        vrSearchResults = Array.isArray(res?.results) ? res.results : [];
        vrSearchSelectedIds.clear();
        const quota = Number(vrMinPapersInput ? vrMinPapersInput.value : 12) || 12;
        let picked = 0;
        for (const r of vrSearchResults) {
          if (!r.already_downloaded && picked < quota) {
            vrSearchSelectedIds.add(r.id);
            picked += 1;
          }
        }
        const tb = res?.tier_breakdown || {};
        const tbText = Object.entries(tb).map(([k, v]) => `${k}: ${v}`).join(' · ');
        if (vrSearchSummary) {
          vrSearchSummary.textContent = `检索到 ${vrSearchResults.length} 篇候选（${tbText || '按顶配排序'}）`;
        }
        setVrStatus(`✅ 检索完成：扫描 ${res?.total_candidates_scanned || 0} 篇，精选 ${vrSearchResults.length} 篇顶配候选（来源：${(res?.sources_used || []).join(', ') || 'online'}）`);
        renderVrSearchResults();
      } catch (e) {
        setVrStatus('❌ 检索失败: ' + (e?.message || e));
        showToast('检索顶配参考论文失败: ' + (e?.message || e));
      } finally {
        vrBusy = false;
        if (vrSearchBtn) vrSearchBtn.disabled = false;
      }
    }

    async function downloadSingleRef(paper) {
      if (vrBusy || !paper) return;
      vrBusy = true;
      setVrStatus(`⬇ 正在下载：${paper.title}...`);
      try {
        const res = await callVenueRefsApi('download', { paper });
        if (res && res.ok) {
          if (res.venue_refs) venueRefsData = res.venue_refs;
          paper.already_downloaded = true;
          vrSearchSelectedIds.delete(paper.id);
          setVrStatus(`✅ 已下载 ${res.downloaded?.local_path || ''} (${res.downloaded?.size_kb || 0} KB)`);
          renderVenueRefsModal(false);
          showToast(`✅ 已下载参考论文 (${res.downloaded?.size_kb || 0} KB)`);
        }
      } catch (e) {
        setVrStatus('❌ 下载失败: ' + (e?.message || e));
        showToast('下载 PDF 失败: ' + (e?.message || e));
      } finally {
        vrBusy = false;
        renderVenueRefsModal(false);
      }
    }

    async function downloadSelectedSearchRefs() {
      if (vrBusy) return;
      const queue = vrSearchResults.filter(p => vrSearchSelectedIds.has(p.id) && !p.already_downloaded);
      if (!queue.length) {
        showToast('请先勾选至少一篇未下载的候选论文');
        return;
      }
      vrBusy = true;
      if (vrDownloadSelectedBtn) vrDownloadSelectedBtn.disabled = true;
      let okCnt = 0;
      let failCnt = 0;
      for (let i = 0; i < queue.length; i += 1) {
        const p = queue[i];
        setVrStatus(`⬇ 批量下载中 (${i + 1}/${queue.length})：[${p.tier}] ${p.title.slice(0, 60)}...`);
        try {
          const res = await callVenueRefsApi('download', { paper: p });
          if (res && res.ok) {
            if (res.venue_refs) venueRefsData = res.venue_refs;
            p.already_downloaded = true;
            vrSearchSelectedIds.delete(p.id);
            okCnt += 1;
            renderVenueRefsModal(false);
          } else {
            failCnt += 1;
          }
        } catch (_) {
          failCnt += 1;
        }
      }
      vrBusy = false;
      if (vrDownloadSelectedBtn) vrDownloadSelectedBtn.disabled = false;
      setVrStatus(`✅ 批量下载完成：成功 ${okCnt} 篇${failCnt ? '，跳过/失败 ' + failCnt + ' 篇（无开放 PDF 或受限）' : ''}`);
      showToast(`已下载 ${okCnt} 篇参考 PDF 到 ref_papers/`);
      renderVenueRefsModal(false);
    }

    async function importUnregisteredLocalPdfs() {
      if (!venueRefsData || !Array.isArray(venueRefsData.unregistered_pdfs) || !venueRefsData.unregistered_pdfs.length) return;
      const cur = Array.isArray(venueRefsData.papers) ? venueRefsData.papers.slice() : [];
      venueRefsData.unregistered_pdfs.forEach(item => {
        cur.push({
          title: item.name.replace(/\.pdf$/i, '').replace(/[_]+/g, ' '),
          venue: venueRefsData.target_venue || '',
          tier: item.name.toLowerCase().includes('best') ? 'Best Paper'
            : (item.name.toLowerCase().includes('spotlight') ? 'Spotlight'
              : (item.name.toLowerCase().includes('oral') ? 'Oral' : 'High-Impact')),
          local_path: item.rel_path,
          selected: true,
          source: 'local_scan',
        });
      });
      await persistVenuePapersMutation(cur);
      showToast(`已导入 ${venueRefsData.unregistered_pdfs.length} 篇本地 PDF`);
    }

    async function askAgentCurateVenueRefs() {
      const saved = await saveVenueRefsFromModal(true);
      const d = saved || venueRefsData || {};
      const tv = (d.target_venue || (vrVenueInput ? vrVenueInput.value : '') || '').trim() || '(请先确认目标会刊)';
      const kws = (vrKeywordsInput ? vrKeywordsInput.value : '').trim() || '(请根据当前论文主题提炼领域关键词)';
      const minReq = Number(d.min_ref_papers || 12);
      const prompt = [
        `请为论文 ${currentFile || '(当前论文)'} 建立并补齐目标会刊顶配参考论文库：`,
        `- **目标期刊/会议**: ${tv}`,
        `- **相关领域关键词**: ${kws}`,
        `- **选文梯度硬性要求**: 至少下载 **${minReq} 篇**同会刊相关领域真实 PDF 至 \`ref_papers/\`；**优先选 Best Paper / Outstanding / Spotlight**，若同领域数量不足再选正常 **Oral**（期刊优先 Featured / 高引标杆）。`,
        `- **产出要求**: 下载 PDF 后，通读摘要/引言/实验结构，生成或更新 \`ref_papers/VENUE_STYLE_BENCHMARK.md\`（总结该会刊顶配论文的叙事范式、图表设计、实验/消融标准与审稿人常见挑刺点），并同步写入 \`paper/.paper_viewer/venue_refs.json\`。`,
      ].join('\n');
      if (IS_MCP_APP && MCP_BRIDGE && MCP_BRIDGE.getCapabilities()?.message) {
        const res = await MCP_BRIDGE.sendMessage(prompt);
        if (res && res.ok) {
          showToast('已发送会刊标杆补齐任务到左侧对话');
          closeVenueRefsModal();
          return;
        }
      }
      if (await copyTextToClipboard(prompt)) {
        showToast('已复制会刊标杆补齐指令到剪贴板');
      } else {
        showToast('复制失败');
      }
    }

    async function openVenueRefsModal() {
      if (!venueRefsModal) return;
      venueRefsModal.classList.add('open');
      setVrStatus('正在读取当前论文的目标会刊与本地参考库...');
      await loadVenueRefs(true);
      renderVenueRefsModal(true);
      setVrStatus('');
      if (vrVenueInput && !vrVenueInput.value) vrVenueInput.focus();
    }

    function closeVenueRefsModal() {
      if (venueRefsModal) venueRefsModal.classList.remove('open');
    }


    function isViewerLayoutVisible() {
      if (!viewer) return false;
      const vw = viewer.clientWidth || 0;
      const vh = viewer.clientHeight || 0;
      if (vw < 120 || vh <= 0) return false;
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      return Boolean(vRect && vRect.width >= 120 && vRect.height > 0);
    }

    function getEffectiveViewerWidth(fallbackPageWidth = 0) {
      const vw = viewer ? (viewer.clientWidth || 0) : 0;
      if (vw >= 120) {
        lastValidViewerWidth = vw;
        return vw;
      }
      if (viewer && typeof viewer.getBoundingClientRect === 'function') {
        const rectW = Math.round(viewer.getBoundingClientRect().width || 0);
        if (rectW >= 120) {
          lastValidViewerWidth = rectW;
          return rectW;
        }
      }
      if (lastValidViewerWidth >= 120) {
        return lastValidViewerWidth;
      }
      if (Number.isFinite(fallbackPageWidth) && fallbackPageWidth >= 240) {
        return Math.round(fallbackPageWidth) + 36;
      }
      if (viewer && typeof viewer.querySelector === 'function') {
        const existingCard = viewer.querySelector('.page-card');
        if (existingCard) {
          const cardW = parseFloat(existingCard.style.width) || existingCard.offsetWidth || 0;
          if (cardW >= 240) return Math.round(cardW) + 36;
        }
      }
      return 0;
    }

    function cancelPendingViewportRestore() {
      viewerScrollLockSeq += 1;
      pendingViewportRestore = null;
    }

    function computePageWidth(fallbackPageWidth = 0) {
      if (zoomMode === 'fit') {
        const effVw = getEffectiveViewerWidth(fallbackPageWidth);
        if (effVw > 0) {
          return Math.min(Math.max(240, effVw - 36), 960);
        }
        return 240;
      }
      const safeScale = (Number.isFinite(zoomScale) && zoomScale >= 0.45 && zoomScale <= 5.0) ? zoomScale : 1.0;
      return Math.round(760 * safeScale);
    }

    function syncZoomToolbarUi() {
      if (zoomLabel) {
        zoomLabel.textContent = zoomMode === 'fit' ? '适应' : Math.round(zoomScale * 100) + '%';
      }
      if (fitBtn) {
        fitBtn.classList.toggle('active', zoomMode === 'fit');
      }
    }

    function cardsNeedZoomSync() {
      if (!viewer || typeof viewer.querySelector !== 'function') return false;
      const firstCard = viewer.querySelector('.page-card');
      if (!firstCard) return false;
      const targetW = computePageWidth();
      const curW = parseFloat(firstCard.style.width) || firstCard.offsetWidth || 0;
      return Math.abs(curW - targetW) >= 0.5;
    }

    function applyZoom(opts = {}) {
      const preserveAnchor = Boolean(opts && opts.preserveScroll === true);
      const explicitAnchor = (opts && opts.anchor) || null;
      const fallbackW = (opts && Number.isFinite(opts.fallbackWidth)) ? opts.fallbackWidth : 0;
      const skipIfHidden = Boolean(opts && opts.skipIfHidden === true);
      if (skipIfHidden && zoomMode === 'fit' && !isViewerLayoutVisible()) {
        syncZoomToolbarUi();
        return false;
      }
      const cards = document.querySelectorAll('.page-card');
      const w = computePageWidth(fallbackW);
      let anyWidthChanged = false;
      cards.forEach(card => {
        const curW = parseFloat(card.style.width) || 0;
        if (Math.abs(curW - w) >= 0.5) anyWidthChanged = true;
      });
      const anchor = (preserveAnchor && anyWidthChanged && cards.length)
        ? (explicitAnchor || captureViewerScrollAnchor())
        : null;
      if (anyWidthChanged) {
        cards.forEach(card => {
          card.style.width = w + 'px';
          const pw = Number(card.dataset.pw) || 612;
          card.style.setProperty('--page-scale', (w / pw).toFixed(5));
        });
      }
      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (anchor) {
        restoreViewerScrollAnchor(anchor);
      }
      return anyWidthChanged;
    }

    function flushPendingViewportRestore() {
      if (!pendingViewportRestore) return false;
      const pending = pendingViewportRestore;
      if (pending.epoch !== fileSwitchEpoch || pending.lockSeq !== viewerScrollLockSeq) {
        pendingViewportRestore = null;
        return false;
      }
      if (!isViewerLayoutVisible()) return false;
      pendingViewportRestore = null;
      const prevW = lastAppliedPageWidth;
      applyZoom({ preserveScroll: false, skipIfHidden: true });
      if (pending.preserveScroll && pending.anchor) {
        restoreViewerScrollAnchor(pending.anchor);
        requestAnimationFrame(() => {
          if (pending.epoch !== fileSwitchEpoch || pending.lockSeq !== viewerScrollLockSeq) return;
          if (!isViewerLayoutVisible()) {
            pendingViewportRestore = pending;
            return;
          }
          if (cardsNeedZoomSync()) {
            applyZoom({ preserveScroll: false, skipIfHidden: true });
          }
          restoreViewerScrollAnchor(pending.anchor);
          captureViewerScrollAnchor();
        });
      } else if (prevW !== lastAppliedPageWidth) {
        requestAnimationFrame(() => {
          if (pending.epoch !== fileSwitchEpoch || pending.lockSeq !== viewerScrollLockSeq) return;
          if (!isViewerLayoutVisible()) {
            pendingViewportRestore = pending;
            return;
          }
          if (cardsNeedZoomSync()) {
            applyZoom({ preserveScroll: false, skipIfHidden: true });
          }
        });
      }
      return true;
    }

    function syncViewportAfterLayoutChange() {
      if (!isViewerLayoutVisible()) return;
      const vw = viewer.clientWidth || 0;
      if (vw >= 120) lastValidViewerWidth = vw;
      if (flushPendingViewportRestore()) return;
      if (zoomMode === 'fit' && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: true, skipIfHidden: true });
      }
    }

    function setZoomAround(newScale, clientX, clientY) {
      cancelPendingViewportRestore();
      const clamped = Math.max(0.45, Math.min(5.0, newScale));
      const rect = viewer.getBoundingClientRect();
      const relX = (clientX !== undefined ? clientX - rect.left : viewer.clientWidth / 2);
      const relY = (clientY !== undefined ? clientY - rect.top : viewer.clientHeight / 2);
      const oldW = Math.max(1, viewer.scrollWidth);
      const oldH = Math.max(1, viewer.scrollHeight);
      const ratioX = (viewer.scrollLeft + relX) / oldW;
      const ratioY = (viewer.scrollTop + relY) / oldH;

      zoomScale = clamped;
      zoomMode = 'manual';
      applyZoom();
      scheduleSaveUiState();

      viewer.scrollLeft = Math.max(0, ratioX * viewer.scrollWidth - relX);
      viewer.scrollTop = Math.max(0, ratioY * viewer.scrollHeight - relY);
      if (isViewerLayoutVisible()) {
        captureViewerScrollAnchor();
      }
    }

    let panState = null;
    let suppressNextPdfClick = false;

    function attachPageInteraction(card, pageNum) {
      card.addEventListener('mousemove', (e) => {
        if (panState && panState.moved) return;
        const rect = card.getBoundingClientRect();
        const nx = (e.clientX - rect.left) / rect.width;
        const ny = (e.clientY - rect.top) / rect.height;

        const linkHit = (!panMode && !spaceHeld) ? hitTestPdfLink(pageNum, nx, ny) : null;
        if (linkHit) {
          card.classList.add('has-link-hover');
          card.classList.add('has-hover');
          const changedLink = !hoveredPdfLink || hoveredPdfLink.page !== pageNum || hoveredPdfLink.link !== linkHit;
          if (changedLink) {
            hoveredPdfLink = { page: pageNum, link: linkHit };
            renderPdfLinkHoverOverlay();
          }
          hoverPill.textContent = formatPdfLinkLabel(linkHit);
          hoverPill.style.display = 'block';
          const px = Math.min(window.innerWidth - 290, e.clientX + 14);
          const py = Math.min(window.innerHeight - 32, e.clientY + 14);
          hoverPill.style.left = px + 'px';
          hoverPill.style.top = py + 'px';
          return;
        }
        if (hoveredPdfLink !== null) {
          card.classList.remove('has-link-hover');
          hoveredPdfLink = null;
          renderPdfLinkHoverOverlay();
        } else {
          card.classList.remove('has-link-hover');
        }

        const sentHit = hitTestSentence(pageNum, nx, ny);
        const hit = sentHit ? { id: sentHit.itemId } : hitTestRegion(pageNum, nx, ny);
        if (hit && itemById[hit.id]) {
          const it = itemById[hit.id];
          card.classList.add('has-hover');
          let needOverlay = false;
          if (hoveredItemId !== hit.id || hoveredPage !== pageNum) {
            hoveredItemId = hit.id;
            hoveredPage = pageNum;
          }
          if (sentHit) {
            if (!hoverSent || hoverSent.itemId !== sentHit.itemId || hoverSent.enIndices[0] !== sentHit.enIdx) {
              hoverSent = { itemId: sentHit.itemId, zhIndices: sentHit.zhIndices || [], enIndices: [sentHit.enIdx] };
              needOverlay = true;
              updateZhSentenceClasses();
            }
            hoverPill.textContent = `${it.id} · 第 ${sentHit.enIdx + 1} 句`;
          } else {
            if (hoverSent !== null) {
              hoverSent = null;
              needOverlay = true;
              updateZhSentenceClasses();
            }
            hoverPill.textContent = `${it.id} · ${it.title}`;
          }
          if (needOverlay) renderPdfHoverOverlays();
          hoverPill.style.display = 'block';
          const px = Math.min(window.innerWidth - 290, e.clientX + 14);
          const py = Math.min(window.innerHeight - 32, e.clientY + 14);
          hoverPill.style.left = px + 'px';
          hoverPill.style.top = py + 'px';
        } else {
          card.classList.remove('has-hover');
          hoverPill.style.display = 'none';
          hoveredItemId = null;
          hoveredPage = null;
          if (hoverSent !== null) {
            hoverSent = null;
            renderPdfHoverOverlays();
            updateZhSentenceClasses();
          }
        }
      });

      card.addEventListener('mouseleave', () => {
        card.classList.remove('has-hover');
        card.classList.remove('has-link-hover');
        hoverPill.style.display = 'none';
        hoveredItemId = null;
        hoveredPage = null;
        if (hoveredPdfLink !== null) {
          hoveredPdfLink = null;
          renderPdfLinkHoverOverlay();
        }
        if (hoverSent !== null) {
          hoverSent = null;
          renderPdfHoverOverlays();
          updateZhSentenceClasses();
        }
      });

      card.addEventListener('click', (e) => {
        if (suppressNextPdfClick) return;
        const sel = window.getSelection();
        if (sel && !sel.isCollapsed && sel.toString().trim().length > 0) return;
        const rect = card.getBoundingClientRect();
        const nx = (e.clientX - rect.left) / rect.width;
        const ny = (e.clientY - rect.top) / rect.height;

        if (!panMode && !spaceHeld) {
          const linkHit = hitTestPdfLink(pageNum, nx, ny);
          if (linkHit) {
            e.preventDefault();
            e.stopPropagation();
            hoveredPdfLink = null;
            renderPdfLinkHoverOverlay();
            hoverPill.style.display = 'none';
            jumpToPdfLink(linkHit);
            return;
          }
        }

        if (panMode || spaceHeld || e.detail > 1) return;
        const { sentHit, zhId } = syncPdfHitToZh(pageNum, nx, ny);
        if (!zhId) return;
        if (!sentHit) flashPdfBlock(zhId);
        if (rightPaneMode === 'comments' && typeof syncCommentDraftTargetFromActive === 'function') {
          syncCommentDraftTargetFromActive(false);
        }
        if (isTexPaneVisible()) jumpToTexItem(zhId, false);
      });

      card.addEventListener('dblclick', (e) => {
        if (panMode || spaceHeld) return;
        const rect = card.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const nx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
        const ny = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
        const pw = Number(card.dataset.pw) || 612;
        const ph = Number(card.dataset.ph) || 792;
        e.preventDefault();
        runSynctexInverse(pageNum, nx * pw, ny * ph, nx, ny);
      });
    }

    const _measureCanvas = document.createElement('canvas');
    const _measureCtx = _measureCanvas.getContext('2d');

    function populateSinglePageTextLayer(card, pInfo) {
      if (!card || !pInfo) return;
      const tl = card.querySelector('.page-text-layer');
      if (!tl) return;
      tl.textContent = '';
      const pw = pInfo.w || Number(card.dataset.pw) || 612;
      const ph = pInfo.h || Number(card.dataset.ph) || 792;
      const frag = document.createDocumentFragment();
      (pInfo.runs || []).forEach(run => {
        const [x0, y0, rw, rh, txt, sep] = run;
        if (!txt) return;
        // Defensive skip for degenerate vertical/rotated bounding boxes
        if (rh > rw * 1.8 && rh > 20) return;
        // Render at a fixed 16px font size and scale via transform so Chromium's 12px zh-CN
        // minimum font-size floor can NEVER inflate or misalign selection boxes!
        const baseFs = 16;
        const safeRh = Math.max(4.5, Math.min(48, rh || 10));
        _measureCtx.font = `${baseFs}px "Times New Roman", Times, Georgia, serif`;
        const natW = Math.max(1.0, _measureCtx.measureText(txt).width);
        const syUnit = safeRh / baseFs;
        const aspectFactor = Math.max(0.55, Math.min(1.65, (rw / safeRh) / (natW / baseFs)));
        const sxUnit = syUnit * aspectFactor;

        const sp = document.createElement('span');
        sp.className = 'pdf-tl-span';
        sp.dataset.x0 = (x0 / pw).toFixed(4);
        sp.dataset.x1 = ((x0 + rw) / pw).toFixed(4);
        sp.dataset.nx = ((x0 + rw * 0.5) / pw).toFixed(4);
        sp.dataset.ny = ((y0 + rh * 0.5) / ph).toFixed(4);
        sp.style.left = ((x0 / pw) * 100).toFixed(3) + '%';
        sp.style.top = ((y0 / ph) * 100).toFixed(3) + '%';
        sp.style.fontSize = `${baseFs}px`;
        sp.style.transform = `scale(calc(var(--page-scale) * ${sxUnit.toFixed(5)}), calc(var(--page-scale) * ${syUnit.toFixed(5)}))`;
        sp.textContent = txt;
        frag.appendChild(sp);
        if (sep) frag.appendChild(document.createTextNode(sep));
      });
      tl.appendChild(frag);
    }

    function populateTextLayers(textData) {
      if (!textData || !Array.isArray(textData.pages)) return;
      if (currentMeta && textData.file && textData.file !== currentMeta.file) return;
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pIdx = Number(card.dataset.page) - 1;
        const pInfo = textData.pages[pIdx];
        if (pInfo) {
          mcpLoadedTextPages.set(pIdx, pInfo);
          populateSinglePageTextLayer(card, pInfo);
        }
      });
    }

    function scrollChildIntoContainer(container, child, block = 'start', behavior = 'smooth') {
      if (!container || !child) return;
      const cRect = container.getBoundingClientRect();
      const tRect = child.getBoundingClientRect();
      const relTop = tRect.top - cRect.top + container.scrollTop;
      let nextTop = relTop;
      if (block === 'center') {
        nextTop = relTop - (container.clientHeight - tRect.height) / 2;
      } else if (block === 'end') {
        nextTop = relTop - (container.clientHeight - tRect.height);
      } else {
        const bannerPad = (container === viewer && diffPdfBanner && diffPdfBanner.classList.contains('open'))
          ? ((diffPdfBanner.offsetHeight || 36) + 8)
          : 8;
        nextTop = relTop - bannerPad;
      }
      container.scrollTo({ top: Math.max(0, Math.round(nextTop)), behavior });
    }

    async function decodeGzipBase64ToArrayBuffer(b64) {
      if (typeof DecompressionStream === 'undefined') {
        throw new Error('DecompressionStream unavailable');
      }
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) {
        bytes[i] = bin.charCodeAt(i);
      }
      const ds = new DecompressionStream('gzip');
      const stream = new Blob([bytes]).stream().pipeThrough(ds);
      return await new Response(stream).arrayBuffer();
    }

    async function decodeGzipBase64ToText(b64) {
      const ab = await decodeGzipBase64ToArrayBuffer(b64);
      return new TextDecoder('utf-8').decode(ab);
    }

    async function decodeGzipBase64ToBlobUrl(b64, mimeType = 'image/svg+xml;charset=utf-8') {
      const ab = await decodeGzipBase64ToArrayBuffer(b64);
      const blobUrl = URL.createObjectURL(new Blob([ab], { type: mimeType }));
      activeBlobUrls.add(blobUrl);
      return blobUrl;
    }

    function setImageSrcAndWait(img, src) {
      if (!img || !src) {
        return Promise.reject(new Error('Missing image element or src'));
      }
      // In mock/headless DOMs without HTMLImageElement.prototype.decode, set src synchronously and resolve.
      if (typeof img.decode !== 'function') {
        img.src = src;
        return Promise.resolve();
      }
      img.loading = 'eager';
      return new Promise((resolve, reject) => {
        let settled = false;
        const finish = (ok, err) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          img.removeEventListener('load', onLoad);
          img.removeEventListener('error', onError);
          if (ok) resolve();
          else reject(err);
        };
        const onLoad = () => finish(true);
        const onError = () => finish(false, new Error('Image failed to decode'));
        const timer = setTimeout(() => finish(true), 4000);
        img.addEventListener('load', onLoad, { once: true });
        img.addEventListener('error', onError, { once: true });
        img.src = src;
        if (img.complete && img.naturalWidth > 0) {
          finish(true);
        }
      });
    }

    async function loadMcpPageAssets(card, pageIdx, meta, epoch, priority = 2, signal = null) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return;
      if (diffPdfState && diffPdfState.active) return;
      if (epoch !== fileSwitchEpoch) return;
      if (card.dataset.mcpLoading === '1' || card.dataset.tlLoading === '1') return;
      if (card.dataset.mcpLoaded === '1') {
        if (card.dataset.tlLoaded !== '1') await loadMcpTextLayer(card, pageIdx, meta, epoch, priority, signal);
        return;
      }
      card.dataset.mcpLoading = '1';
      const img = card.querySelector('img');
      try {
        const svgRes = await MCP_BRIDGE.callTool(
          'app_get_page_svg',
          { page_idx: pageIdx, pdf_path: currentPdfPath || undefined, file: meta.file },
          { priority, signal },
        );
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        let resolvedSrc = '';
        if (svgRes && typeof svgRes.svg === 'string' && svgRes.svg) {
          const blobUrl = URL.createObjectURL(new Blob([svgRes.svg], { type: 'image/svg+xml;charset=utf-8' }));
          activeBlobUrls.add(blobUrl);
          resolvedSrc = blobUrl;
        } else if (svgRes && typeof svgRes.svg_gz_b64 === 'string' && svgRes.svg_gz_b64) {
          resolvedSrc = await decodeGzipBase64ToBlobUrl(svgRes.svg_gz_b64, 'image/svg+xml;charset=utf-8');
        } else if (
          svgRes &&
          svgRes.encoding === 'svg+gzip+chunked' &&
          typeof svgRes.svg_gz_chunk === 'string' &&
          svgRes.svg_gz_chunk &&
          Number.isInteger(svgRes.total_chunks) &&
          svgRes.total_chunks >= 1
        ) {
          const totalChunks = svgRes.total_chunks;
          const chunkParts = new Array(totalChunks);
          chunkParts[0] = svgRes.svg_gz_chunk;
          const chunkId = typeof svgRes.chunk_id === 'string' && svgRes.chunk_id ? svgRes.chunk_id : undefined;
          for (let ci = 1; ci < totalChunks; ci++) {
            if (epoch !== fileSwitchEpoch) return;
            const nextRes = await MCP_BRIDGE.callTool(
              'app_get_page_svg',
              {
                page_idx: pageIdx,
                chunk_idx: ci,
                chunk_id: chunkId,
                pdf_path: currentPdfPath || undefined,
                file: meta.file,
              },
              { priority, signal },
            );
            if (epoch !== fileSwitchEpoch) return;
            if (
              !nextRes
              || typeof nextRes.svg_gz_chunk !== 'string'
              || !nextRes.svg_gz_chunk
              || (chunkId && nextRes.chunk_id && nextRes.chunk_id !== chunkId)
            ) {
              throw new Error(`Missing or stale SVG chunk ${ci + 1}/${totalChunks} for page ${pageIdx + 1}`);
            }
            chunkParts[ci] = nextRes.svg_gz_chunk;
          }
          const fullGzB64 = chunkParts.join('');
          if (Number.isInteger(svgRes.total_b64_len) && fullGzB64.length !== svgRes.total_b64_len) {
            throw new Error(`Chunked SVG length mismatch: got ${fullGzB64.length}, expected ${svgRes.total_b64_len}`);
          }
          resolvedSrc = await decodeGzipBase64ToBlobUrl(fullGzB64, 'image/svg+xml;charset=utf-8');
        } else if (svgRes && typeof svgRes.png_b64 === 'string' && svgRes.png_b64) {
          resolvedSrc = `data:${svgRes.mime_type || 'image/png'};base64,${svgRes.png_b64}`;
        }
        if (!resolvedSrc || !img) {
          throw new Error('Empty or truncated page payload from app_get_page_svg');
        }
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        await setImageSrcAndWait(img, resolvedSrc);
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        card.dataset.mcpLoaded = '1';
      } catch (err) {
        if (err?.name === 'AbortError' || epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        // A new build can have fewer pages. PNG cannot resolve a stale index.
        if (/page out of range|empty stream|PDF 正在/i.test(err?.message || '')) return;
        // Graceful fallback to PNG data URI if SVG fails or exceeds host payload budget
        for (const fallbackZoom of [2.0, 1.5]) {
          try {
            const pngRes = await MCP_BRIDGE.callTool(
              'app_get_page_png',
              { page_idx: pageIdx, zoom: fallbackZoom, pdf_path: currentPdfPath || undefined, file: meta.file },
              { priority, signal },
            );
            if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
            if (pngRes && typeof pngRes.png_b64 === 'string' && pngRes.png_b64 && img) {
              const dataUrl = `data:${pngRes.mime_type || 'image/png'};base64,${pngRes.png_b64}`;
              await setImageSrcAndWait(img, dataUrl);
              if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
              card.dataset.mcpLoaded = '1';
              break;
            }
          } catch (err2) {
            if (err2?.name === 'AbortError' || epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
            console.error('[chengmen] PNG fallback error:', err2);
          }
        }
      } finally {
        delete card.dataset.mcpLoading;
      }

      if (card.dataset.mcpLoaded === '1') await loadMcpTextLayer(card, pageIdx, meta, epoch, priority, signal);
    }

    async function loadMcpTextLayer(card, pageIdx, meta, epoch, priority, signal) {
      if (epoch !== fileSwitchEpoch || diffPdfState?.active || card.dataset.tlLoaded === '1') return;
      card.dataset.tlLoading = '1';
      try {
        const tlRes = await MCP_BRIDGE.callTool(
          'app_get_text_layer',
          { page_idx: pageIdx, pdf_path: currentPdfPath || undefined, file: meta.file },
          { priority: Math.max(0, priority - 1), signal },
        );
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        if (tlRes && Array.isArray(tlRes.runs)) {
          const pInfo = {
            w: tlRes.w || Number(card.dataset.pw) || 612,
            h: tlRes.h || Number(card.dataset.ph) || 792,
            runs: tlRes.runs,
          };
          mcpLoadedTextPages.set(pageIdx, pInfo);
          populateSinglePageTextLayer(card, pInfo);
          card.dataset.tlLoaded = '1';
        }
      } catch (err) {
        if (err?.name !== 'AbortError') console.error(err);
      } finally {
        delete card.dataset.tlLoading;
      }
    }

    function ensureMcpPageLoaded(pageNum, priority = 8) {
      if (!IS_MCP_APP || !MCP_BRIDGE || !currentMeta || (diffPdfState && diffPdfState.active)) return;
      const total = currentMeta.page_count || 1;
      const center = Math.max(1, Math.min(total, Number(pageNum) || 1));
      const signal = textAbortCtrl && !textAbortCtrl.signal.aborted ? textAbortCtrl.signal : null;
      const targets = [
        [center, priority],
        [center + 1, Math.max(2, priority - 2)],
        [center - 1, Math.max(2, priority - 2)],
      ];
      targets.forEach(([pg, prio]) => {
        if (pg < 1 || pg > total) return;
        const card = viewer.querySelector(`.page-card[data-page="${pg}"]`);
        if (!card) return;
        if (card.dataset.mcpLoaded === '1' && card.dataset.tlLoaded === '1') return;
        loadMcpPageAssets(card, pg - 1, currentMeta, fileSwitchEpoch, prio, signal);
      });
    }

    async function loadTextLayer(expectedFile = currentFile, epoch = fileSwitchEpoch) {
      if (IS_MCP_APP) return; // MCP App mode loads text layer on demand per page
      if (textAbortCtrl) textAbortCtrl.abort();
      textAbortCtrl = new AbortController();
      const signal = textAbortCtrl.signal;
      try {
        const url = `/api/text${expectedFile ? '?file=' + encodeURIComponent(expectedFile) : ''}`;
        const res = await fetch(url, { cache: 'no-store', signal });
        if (!res.ok) return;
        const data = await res.json();
        if (epoch !== fileSwitchEpoch) return;
        if (currentMeta && data.file && data.file !== currentMeta.file) return;
        populateTextLayers(data);
      } catch (e) {
        if (e?.name !== 'AbortError') console.error(e);
      }
    }

    function captureViewerScrollAnchor() {
      const prevTop = (viewer && viewer.scrollTop) || 0;
      const prevLeft = (viewer && viewer.scrollLeft) || 0;
      const cards = viewer ? viewer.querySelectorAll('.page-card') : [];
      const firstCardW = (cards && cards.length)
        ? (parseFloat(cards[0].style.width) || cards[0].offsetWidth || 0)
        : 0;
      const fallbackPageW = firstCardW >= 240 ? firstCardW : (lastAppliedPageWidth || 0);
      const fallbackAnchor = () => {
        if (lastKnownViewportAnchor) {
          return {
            ...lastKnownViewportAnchor,
            zoomMode,
            zoomScale,
            pageWidth: lastKnownViewportAnchor.pageWidth || fallbackPageW,
            viewerWidth: lastValidViewerWidth || lastKnownViewportAnchor.viewerWidth || 0,
          };
        }
        return {
          page: currentPage || 1,
          relY: 0,
          relX: 0,
          scrollTop: prevTop,
          scrollLeft: prevLeft,
          zoomMode,
          zoomScale,
          pageWidth: fallbackPageW,
          viewerWidth: lastValidViewerWidth || 0,
        };
      };
      if (!cards || !cards.length) {
        return fallbackAnchor();
      }
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      const vw = (viewer && viewer.clientWidth) || (vRect ? Math.round(vRect.width || 0) : 0);
      if (!vRect || !vRect.height || vw < 120) {
        return fallbackAnchor();
      }
      lastValidViewerWidth = vw;
      const probeY = vRect.top + Math.min(80, vRect.height * 0.15);
      let anchorCard = null;
      for (const c of cards) {
        const r = c.getBoundingClientRect();
        if (r.bottom >= probeY) {
          anchorCard = c;
          break;
        }
      }
      if (!anchorCard) anchorCard = cards[cards.length - 1];
      const cRect = anchorCard.getBoundingClientRect();
      const cardH = cRect.height || anchorCard.offsetHeight || 0;
      if (cardH <= 0) {
        return fallbackAnchor();
      }
      const pg = Number(anchorCard.dataset.page) || currentPage || 1;
      const cardTopInViewer = (cRect.top - vRect.top) + prevTop;
      const rawRel = (prevTop - cardTopInViewer) / cardH;
      const relY = Number.isFinite(rawRel) ? Math.max(-0.25, Math.min(1.05, rawRel)) : 0;
      const maxScrollX = Math.max(0, (viewer.scrollWidth || 0) - (viewer.clientWidth || 0));
      const relX = maxScrollX > 0 ? Math.max(0, Math.min(1, prevLeft / maxScrollX)) : 0;
      const snap = {
        page: pg,
        relY,
        relX,
        scrollTop: prevTop,
        scrollLeft: prevLeft,
        zoomMode,
        zoomScale,
        pageWidth: parseFloat(anchorCard.style.width) || cRect.width || fallbackPageW,
        viewerWidth: vw,
      };
      lastKnownViewportAnchor = snap;
      return snap;
    }

    function restoreViewerScrollAnchor(anchor) {
      if (!viewer || !anchor) return currentPage || 1;
      const cards = viewer.querySelectorAll('.page-card');
      if (!cards || !cards.length) return currentPage || 1;
      const clampedPg = Math.max(1, Math.min(cards.length, Number(anchor.page) || 1));
      const targetCard = viewer.querySelector(`.page-card[data-page="${clampedPg}"]`) || cards[clampedPg - 1];
      if (!targetCard) return clampedPg;
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      const cRect = typeof targetCard.getBoundingClientRect === 'function' ? targetCard.getBoundingClientRect() : null;
      if (vRect && vRect.height > 0 && cRect && (cRect.height || targetCard.offsetHeight)) {
        const cardTopInViewer = (cRect.top - vRect.top) + (viewer.scrollTop || 0);
        const cardH = Math.max(1, cRect.height || targetCard.offsetHeight || 1);
        const desiredTop = (clampedPg === 1 && Number.isFinite(anchor.scrollTop) && anchor.scrollTop <= 1 && (anchor.relY || 0) <= 0)
          ? 0
          : Math.max(0, Math.round(cardTopInViewer + (anchor.relY || 0) * cardH));
        viewer.scrollTop = desiredTop;
      } else if (Number.isFinite(anchor.scrollTop)) {
        viewer.scrollTop = Math.max(0, anchor.scrollTop);
      }
      if (zoomMode === 'fit') {
        viewer.scrollLeft = 0;
      } else {
        const maxScrollX = Math.max(0, (viewer.scrollWidth || 0) - (viewer.clientWidth || 0));
        if (maxScrollX > 0 && Number.isFinite(anchor.relX)) {
          viewer.scrollLeft = Math.max(0, Math.min(maxScrollX, Math.round(anchor.relX * maxScrollX)));
        } else {
          viewer.scrollLeft = Math.max(0, anchor.scrollLeft || 0);
        }
      }
      currentPage = clampedPg;
      if (pageInput && document.activeElement !== pageInput) {
        pageInput.value = clampedPg;
      }
      return clampedPg;
    }

    function buildPages(meta, preserveScroll = false, epoch = fileSwitchEpoch, explicitAnchor = null) {
      const anchor = preserveScroll ? (explicitAnchor || captureViewerScrollAnchor()) : null;
      const lockSeq = ++viewerScrollLockSeq;
      if (preserveScroll) {
        suppressAutoFollowBriefly(900);
      } else {
        lastKnownViewportAnchor = null;
        pendingViewportRestore = null;
      }
      const w = computePageWidth(anchor ? anchor.pageWidth : 0);

      if (IS_MCP_APP) {
        revokeAllBlobUrls();
        if (textAbortCtrl) textAbortCtrl.abort();
        textAbortCtrl = new AbortController();
      }
      const pageSignal = textAbortCtrl ? textAbortCtrl.signal : null;

      const pagesArr = meta.pages || meta.sizes || [];
      const cards = [];
      const frag = document.createDocumentFragment();
      const hintPg = anchor ? Math.max(1, Math.min(meta.page_count || 1, Number(anchor.page) || 1)) : 1;
      for (let i = 0; i < meta.page_count; i++) {
        const p = pagesArr[i] || { w: 612, h: 792 };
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
        img.loading = IS_MCP_APP ? 'eager' : (Math.abs((i + 1) - hintPg) <= 1 ? 'eager' : 'lazy');
        img.draggable = false;
        img.alt = `Page ${i + 1}`;
        if (!IS_MCP_APP) {
          img.src = `/api/page/${i}.svg?file=${encodeURIComponent(meta.file)}&v=${encodeURIComponent(meta.mtime)}`;
        }

        const overlay = document.createElement('div');
        overlay.className = 'page-overlay';

        const textLayer = document.createElement('div');
        textLayer.className = 'page-text-layer';

        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `${i + 1} / ${meta.page_count}`;

        card.appendChild(img);
        card.appendChild(overlay);
        card.appendChild(textLayer);
        card.appendChild(badge);
        attachPageInteraction(card, i + 1);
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

      let restoredPg = 1;
      if (preserveScroll && anchor) {
        restoredPg = restoreViewerScrollAnchor(anchor);
      } else {
        // Explicit reset when switching papers (preserveScroll=false) because atomic replaceChildren does not collapse scrollTop
        if (viewer) {
          viewer.scrollTop = 0;
          viewer.scrollLeft = 0;
        }
        currentPage = 1;
        if (pageInput && document.activeElement !== pageInput) {
          pageInput.value = 1;
        }
      }

      renderPdfOverlays();
      if (IS_MCP_APP) {
        if (MCP_BRIDGE) {
          if (mcpPageObserver) {
            try { mcpPageObserver.disconnect(); } catch (_) {}
          }
          if (typeof IntersectionObserver !== 'undefined') {
            mcpPageObserver = new IntersectionObserver((entries) => {
              entries.forEach(entry => {
                if (!entry.isIntersecting) return;
                const card = entry.target;
                const idx = Number(card.dataset.page) - 1;
                if (idx >= 0) {
                  loadMcpPageAssets(card, idx, meta, epoch, 3, pageSignal);
                }
              });
            }, { root: viewer, rootMargin: '420px 0px' });
            cards.forEach(card => mcpPageObserver.observe(card));
          }
          // Eagerly kick off pages around the current scroll anchor (not hardcoded page 1!)
          const focusIdx = Math.max(0, Math.min(cards.length - 1, (preserveScroll ? restoredPg : 1) - 1));
          const eagerSet = [];
          for (const idx of [focusIdx, focusIdx + 1, focusIdx - 1]) {
            if (idx >= 0 && idx < cards.length && !eagerSet.includes(idx)) eagerSet.push(idx);
          }
          eagerSet.forEach((idx, rank) => {
            loadMcpPageAssets(cards[idx], idx, meta, epoch, rank === 0 ? 7 : 5, pageSignal);
          });
        }
      } else {
        loadTextLayer(meta.file, epoch);
      }

      if (!isViewerLayoutVisible()) {
        pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: Boolean(preserveScroll && anchor) };
      } else {
        pendingViewportRestore = null;
        requestAnimationFrame(() => {
          if (epoch === fileSwitchEpoch && lockSeq === viewerScrollLockSeq) {
            if (!isViewerLayoutVisible()) {
              pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: Boolean(preserveScroll && anchor) };
              return;
            }
            if (cardsNeedZoomSync()) {
              applyZoom({ preserveScroll: false, skipIfHidden: true });
            }
            if (preserveScroll && anchor) {
              restoreViewerScrollAnchor(anchor);
              captureViewerScrollAnchor();
            }
          }
        });
      }
    }

    function syncFileDropdown(meta) {
      fileSelect.innerHTML = '';
      meta.files.forEach(f => {
        const opt = document.createElement('option');
        opt.value = f;
        opt.textContent = f;
        if (f === meta.file) opt.selected = true;
        fileSelect.appendChild(opt);
      });
      currentFile = meta.file;
      document.title = `${meta.file} — 中英对照矢量预览`;
    }


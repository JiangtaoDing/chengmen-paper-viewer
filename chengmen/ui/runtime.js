    const VIEWER_MODE = __VIEWER_MODE__;
    const VIEWER_TOKEN = __VIEWER_SESSION_TOKEN__;
    const VIEWER_UI_VERSION = __VIEWER_UI_VERSION__;
    const VIEWER_UI_HASH = __VIEWER_UI_HASH__;
    const IS_MCP_APP = (VIEWER_MODE === 'mcp-app') || (window.__CHENGMEN_MODE__ === 'mcp-app');
    const MCP_BRIDGE = IS_MCP_APP ? (window.__CHENGMEN_MCP_BRIDGE__ || null) : null;
    if (IS_MCP_APP && document.body) {
      document.body.classList.add('is-mcp-app');
    }

    // A closed Codex thread cannot service background reads. Do not retry
    // writes or open another panel when connectivity is restored.
    let sessionLost = false;
    if (MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
      const send = MCP_BRIDGE.callTool.bind(MCP_BRIDGE);
      const notice = document.getElementById('sessionNotice');
      const retry = document.getElementById('sessionRetry');
      let generation = 0;
      MCP_BRIDGE.callTool = async (...args) => {
        const request = generation;
        if (!sessionLost) {
          try {
            return await send(...args);
          } catch (err) {
            if (!/thread not found/i.test(String(err?.message || err))) throw err;
            if (request === generation) {
              sessionLost = true;
              notice.hidden = false;
            }
          }
        }
        const error = new Error('会话已断开，请先重连');
        error.name = 'AbortError';
        throw error;
      };
      retry.onclick = async () => {
        retry.disabled = true;
        try {
          await send('app_get_state', {}, 9);
          generation++;
          sessionLost = false;
          notice.hidden = true;
          if (currentPdfPath || currentFile) {
            await Promise.all([loadMeta(true, false), loadZh(false)]);
            ensureMcpPageLoaded(currentPage);
          } else {
            showEmptyGuide();
          }
        } catch (_) {
          showToast('无法重连，请保存修改并重新打开阅读器');
        } finally {
          retry.disabled = false;
        }
      };
    }

    function safeStorageGet(key, fallback = null) {
      try {
        const v = window.localStorage.getItem(key);
        return v === null ? fallback : v;
      } catch (_) {
        return fallback;
      }
    }
    function safeStorageSet(key, val) {
      try {
        window.localStorage.setItem(key, String(val));
      } catch (_) {}
    }

    let currentFile = '';
    try {
      currentFile = new URLSearchParams(location.search).get('file') || '';
    } catch (_) {
      currentFile = '';
    }
    let currentPdfPath = '';
    let currentPaperDir = '';
    let currentZhPath = '';
    let currentTexPath = '';
    let currentTexUri = '';
    let recentPapers = [];
    let mcpCapabilities = { serverTools: false, message: false, updateModelContext: false, openLinks: false };
    let auxPaneUnsupported = false;
    let lastSelectionPayload = null;
    let saveStateTimer = null;
    const activeBlobUrls = new Set();
    const mcpLoadedTextPages = new Map(); // page_idx -> { w, h, runs }
    let mcpPageObserver = null;
    let currentMeta = null;
    let currentZh = null;
    let currentPage = 1;
    let selectedZhId = null;
    let flashingItemId = null;
    let flashTimer = null;
    let activeSent = null;     // { itemId, zhIndices: [], enIndices: [] }
    let hoverSent = null;      // { itemId, zhIndices: [], enIndices: [] }
    let hoveredItemId = null;
    let hoveredPage = null;
    let isMouseDownInZh = false;
    let justDraggedZhSelection = false;
    let zoomMode = 'fit';
    let zoomScale = 1.0;
    let lastValidViewerWidth = 0;
    let lastAppliedPageWidth = 0;
    let lastKnownViewportAnchor = null;
    let pendingViewportRestore = null; // { anchor, epoch, lockSeq, preserveScroll }
    let hasHydratedUiState = false;

    let regionsByPage = {};
    let regionsById = {};
    let itemById = {};
    let enSentRectsByPage = {}; // page -> [{ itemId, enIdx, zhIndices, rect }]
    let pdfLinksByPage = {};    // page -> [{ r:[x0,y0,x1,y1], t:'goto'|'uri', p?, x?, y?, d?, u? }]
    let hoveredPdfLink = null;  // { page, link }
    let jumpHistory = [];       // [{ scrollRatioY, scrollRatioX, page, zhScroll, selectedZhId, activeSent }]

    let zhVisible = safeStorageGet('paper_zh_visible') !== '0';
    let splitDir = safeStorageGet('paper_split_dir') || (window.innerWidth < 760 ? 'col' : 'row');
    let zhFilterMode = safeStorageGet('paper_zh_filter') || 'all';
    let autoFollow = safeStorageGet('paper_zh_follow') !== '0';
    let showPdfLockMarks = safeStorageGet('paper_pdf_lock_marks') === '1';
    const authorEditsState = {
      enabled: safeStorageGet('paper_author_colors') !== '0',
      pinned: false,
      source: 'collab',
      updatedAt: '',
      authors: [],
      files: {},
      jumpCursors: {},
      loading: false,
    };
    let suppressNextAutoFollow = false;
    let suppressAutoFollowTimer = null;
    let lastRenderedFilterPage = null;
    let fileSwitchEpoch = 0;
    let viewerScrollLockSeq = 0;
    let openPayloadSeq = 0;
    let metaInFlight = false;
    let zhInFlight = false;
    let metaAbortCtrl = null;
    let zhAbortCtrl = null;
    let textAbortCtrl = null;
    let pollTimer = null;
    let lockedSet = new Set();
    let lockMode = 'deny';

    function revokeAllBlobUrls() {
      activeBlobUrls.forEach(u => {
        try { URL.revokeObjectURL(u); } catch (_) {}
      });
      activeBlobUrls.clear();
      if (mcpPageObserver) {
        try { mcpPageObserver.disconnect(); } catch (_) {}
        mcpPageObserver = null;
      }
      mcpLoadedTextPages.clear();
    }
    window.addEventListener('beforeunload', revokeAllBlobUrls);

    function scheduleSaveUiState() {
      if (!IS_MCP_APP || !MCP_BRIDGE) return;
      if (saveStateTimer) clearTimeout(saveStateTimer);
      saveStateTimer = setTimeout(() => {
        saveStateTimer = null;
        const fontSizeChanged = pendingFontSave;
        pendingFontSave = false;
        MCP_BRIDGE.callTool('app_save_state', {
          ui_state: {
            zhVisible,
            rightPaneMode,
            texWrap,
            texSyntaxOn,
            texTreeVisible,
            texEngine,
            splitDir,
            zhFilterMode,
            ...(fontSizeChanged ? { zhFontSize } : {}),
            autoFollow,
            showPdfLockMarks,
            zoomMode,
            zoomScale,
          },
        }, 1).catch(() => {});
      }, 300);
    }

    function hydrateUiState(uiState) {
      if (!uiState || typeof uiState !== 'object') return;
      hasHydratedUiState = true;
      if (typeof uiState.zhVisible === 'boolean') zhVisible = uiState.zhVisible;
      if (uiState.rightPaneMode === 'zh' || uiState.rightPaneMode === 'tex' || uiState.rightPaneMode === 'both') rightPaneMode = uiState.rightPaneMode;
      if (typeof uiState.texWrap === 'boolean') texWrap = uiState.texWrap;
      if (typeof uiState.texSyntaxOn === 'boolean') texSyntaxOn = uiState.texSyntaxOn;
      if (typeof uiState.texTreeVisible === 'boolean') texTreeVisible = uiState.texTreeVisible;
      if (['auto', 'pdflatex', 'xelatex', 'lualatex'].includes(uiState.texEngine)) texEngine = uiState.texEngine;
      if (uiState.splitDir === 'row' || uiState.splitDir === 'col') splitDir = uiState.splitDir;
      if (['all', 'page', 'locked', 'todo'].includes(uiState.zhFilterMode)) zhFilterMode = uiState.zhFilterMode;
      if (typeof uiState.autoFollow === 'boolean') autoFollow = uiState.autoFollow;
      if (Number.isFinite(uiState.zhFontSize)) setZhFontSize(uiState.zhFontSize);
      if (typeof uiState.showPdfLockMarks === 'boolean') showPdfLockMarks = uiState.showPdfLockMarks;
      if (uiState.zoomMode === 'fit' || uiState.zoomMode === 'manual') zoomMode = uiState.zoomMode;
      if (typeof uiState.zoomScale === 'number' && uiState.zoomScale >= 0.45 && uiState.zoomScale <= 5.0) {
        zoomScale = uiState.zoomScale;
      }
      applyLayoutState(false);
      applyZoom({ preserveScroll: true, skipIfHidden: true });
    }

    function suppressAutoFollowBriefly(ms = 750) {
      suppressNextAutoFollow = true;
      if (suppressAutoFollowTimer) clearTimeout(suppressAutoFollowTimer);
      suppressAutoFollowTimer = setTimeout(() => {
        suppressNextAutoFollow = false;
        suppressAutoFollowTimer = null;
      }, ms);
    }

    function itemMatchesPage(item, pageNum) {
      if (!item) return false;
      if (Number(item.page) === pageNum) return true;
      const regs = regionsById[item.id];
      if (Array.isArray(regs) && regs.some(r => Number(r.page) === pageNum)) return true;
      return false;
    }

    const fileSelect = document.getElementById('fileSelect');
    const openPaperPickerBtn = document.getElementById('openPaperPickerBtn');
    const projectSearchInput = document.getElementById('projectSearchInput');
    const autoSwitchWorkspaceChk = document.getElementById('autoSwitchWorkspaceChk');
    const projectShowAllPdfsChk = document.getElementById('projectShowAllPdfsChk');
    const projectRefreshBtn = document.getElementById('projectRefreshBtn');
    const projectSidebarList = document.getElementById('projectSidebarList');
    const projectPapersList = document.getElementById('projectPapersList');
    const projectRootsChips = document.getElementById('projectRootsChips');
    const projectAddRootInput = document.getElementById('projectAddRootInput');
    const projectAddRootBtn = document.getElementById('projectAddRootBtn');
    const manualPathDetails = document.getElementById('manualPathDetails');
    const openTexBtn = document.getElementById('openTexBtn');
    const emptyGuide = document.getElementById('emptyGuide');
    const emptyGuideSub = document.getElementById('emptyGuideSub');
    const guidePdfInput = document.getElementById('guidePdfInput');
    const guideZhInput = document.getElementById('guideZhInput');
    const guideOpenBtn = document.getElementById('guideOpenBtn');
    const guideCloseBtn = document.getElementById('guideCloseBtn');
    const recentSection = document.getElementById('recentSection');
    const recentList = document.getElementById('recentList');
    const selActionBar = document.getElementById('selActionBar');
    const selEditTexBtn = document.getElementById('selEditTexBtn');
    const selAttachBtn = document.getElementById('selAttachBtn');
    const selReviewBtn = document.getElementById('selReviewBtn');
    const viewer = document.getElementById('viewer');
    const viewerInner = document.getElementById('viewerInner');
    const pageInput = document.getElementById('pageInput');
    const pageCountEl = document.getElementById('pageCount');
    const backJumpBtn = document.getElementById('backJumpBtn');
    const zoomLabel = document.getElementById('zoomLabel');
    const fitBtn = document.getElementById('fitBtn');
    const updatedAt = document.getElementById('updatedAt');
    const liveDot = document.getElementById('liveDot');
    const searchInput = document.getElementById('searchInput');
    const searchDrawer = document.getElementById('searchDrawer');
    const toast = document.getElementById('toast');
    const hoverPill = document.getElementById('hoverPill');

    const splitContainer = document.getElementById('splitContainer');
    const splitter = document.getElementById('splitter');
    const zhPane = document.getElementById('zhPane');
    const zhToggleBtn = document.getElementById('zhToggleBtn');
    const texToggleBtn = document.getElementById('texToggleBtn');
    const triColBtn = document.getElementById('triColBtn');
    const toolbarMoreBtn = document.getElementById('toolbarMoreBtn');
    const toolbarMorePopover = document.getElementById('toolbarMorePopover');
    function closeToolbarMorePopover() {
      if (toolbarMorePopover) toolbarMorePopover.classList.remove('open');
      if (toolbarMoreBtn) toolbarMoreBtn.classList.remove('active');
    }
    const paneTabZhBtn = document.getElementById('paneTabZhBtn');
    const paneTabTexBtn = document.getElementById('paneTabTexBtn');
    const paneTabBothBtn = document.getElementById('paneTabBothBtn');
    const texPaneHost = document.getElementById('texPaneHost');
    const texPaneHeader = document.getElementById('texPaneHeader');
    const texTriDirtyPill = document.getElementById('texTriDirtyPill');
    const texTriUpdatedAt = document.getElementById('texTriUpdatedAt');
    const exitTriColBtn = document.getElementById('exitTriColBtn');
    const splitterTex = document.getElementById('splitterTex');
    const zhPaneHeader = document.getElementById('zhPaneHeader');
    const texDirtyPill = document.getElementById('texDirtyPill');
    const zhControlsRow = document.getElementById('zhControlsRow');
    const texControlsRow = document.getElementById('texControlsRow');
    const texTreeToggleBtn = document.getElementById('texTreeToggleBtn');
    const texFileSelect = document.getElementById('texFileSelect');
    const texJumpSelect = document.getElementById('texJumpSelect');
    const texEngineSelect = document.getElementById('texEngineSelect');
    const texWrapBtn = document.getElementById('texWrapBtn');
    const texSyntaxBtn = document.getElementById('texSyntaxBtn');
    const texFindBtn = document.getElementById('texFindBtn');
    const texSearchInput = document.getElementById('texSearchInput');
    const texReloadDiskBtn = document.getElementById('texReloadDiskBtn');
    const texSaveBtn = document.getElementById('texSaveBtn');
    const texCompileBtn = document.getElementById('texCompileBtn');
    const zhTipBar = document.getElementById('zhTipBar');
    const texViewWrap = document.getElementById('texViewWrap');
    const texFileTree = document.getElementById('texFileTree');
    const texTreeList = document.getElementById('texTreeList');
    const texNewFileBtn = document.getElementById('texNewFileBtn');
    const texUploadAssetBtn = document.getElementById('texUploadAssetBtn');
    const texUploadInput = document.getElementById('texUploadInput');
    const texTreeRefreshBtn = document.getElementById('texTreeRefreshBtn');
    const texTreePromptRow = document.getElementById('texTreePromptRow');
    const texTreePromptInput = document.getElementById('texTreePromptInput');
    const texTreePromptOk = document.getElementById('texTreePromptOk');
    const texTreePromptCancel = document.getElementById('texTreePromptCancel');
    const texSpanInfo = document.getElementById('texSpanInfo');
    const texDiagToggleBtn = document.getElementById('texDiagToggleBtn');
    const texAttachBtn = document.getElementById('texAttachBtn');
    const texReviewBtn = document.getElementById('texReviewBtn');
    const texJumpPdfBtn = document.getElementById('texJumpPdfBtn');
    const texFindBar = document.getElementById('texFindBar');
    const texFindInput = document.getElementById('texFindInput');
    const texFindCount = document.getElementById('texFindCount');
    const texFindPrevBtn = document.getElementById('texFindPrevBtn');
    const texFindNextBtn = document.getElementById('texFindNextBtn');
    const texFindCaseBtn = document.getElementById('texFindCaseBtn');
    const texReplaceInput = document.getElementById('texReplaceInput');
    const texReplaceOneBtn = document.getElementById('texReplaceOneBtn');
    const texReplaceAllBtn = document.getElementById('texReplaceAllBtn');
    const texFindCloseBtn = document.getElementById('texFindCloseBtn');
    const texAssetPreview = document.getElementById('texAssetPreview');
    const texAssetTitle = document.getElementById('texAssetTitle');
    const texAssetImg = document.getElementById('texAssetImg');
    const texAssetMeta = document.getElementById('texAssetMeta');
    const texAssetCode = document.getElementById('texAssetCode');
    const texAssetCopyBtn = document.getElementById('texAssetCopyBtn');
    const texAssetInsertBtn = document.getElementById('texAssetInsertBtn');
    const texAssetCloseBtn = document.getElementById('texAssetCloseBtn');
    const texDiagBar = document.getElementById('texDiagBar');
    const texGutter = document.getElementById('texGutter');
    const texEditorStage = document.getElementById('texEditorStage');
    const texHighlight = document.getElementById('texHighlight');
    const texTextarea = document.getElementById('texTextarea');
    const texAcPopup = document.getElementById('texAcPopup');
    const texMirror = document.getElementById('texMirror');
    const gitMenuBtn = document.getElementById('gitMenuBtn');
    const gitPopover = document.getElementById('gitPopover');
    const gitBranchBadge = document.getElementById('gitBranchBadge');
    const gitAbPill = document.getElementById('gitAbPill');
    const gitRefreshBtn = document.getElementById('gitRefreshBtn');
    const gitStatusNote = document.getElementById('gitStatusNote');
    const gitChangesList = document.getElementById('gitChangesList');
    const gitPullBtn = document.getElementById('gitPullBtn');
    const gitDiffBtn = document.getElementById('gitDiffBtn');
    const gitDiffBox = document.getElementById('gitDiffBox');
    const gitCommitMsg = document.getElementById('gitCommitMsg');
    const gitPushBtn = document.getElementById('gitPushBtn');
    const gitCommitsList = document.getElementById('gitCommitsList');
    const splitDirBtn = document.getElementById('splitDirBtn');
    const pdfLockMarkBtn = document.getElementById('pdfLockMarkBtn');
    const authorColorBtn = document.getElementById('authorColorBtn');
    const authorLegendBar = document.getElementById('authorLegendBar');
    const authorLegendTitle = document.getElementById('authorLegendTitle');
    const authorLegendChips = document.getElementById('authorLegendChips');
    const authorModeCollabBtn = document.getElementById('authorModeCollabBtn');
    const authorModeGitBtn = document.getElementById('authorModeGitBtn');
    const authorDiffPdfBtn = document.getElementById('authorDiffPdfBtn');
    const authorClearBtn = document.getElementById('authorClearBtn');
    const authorLegendHideBtn = document.getElementById('authorLegendHideBtn');
    const zhList = document.getElementById('zhList');
    const zhFontDown = document.getElementById('zhFontDown');
    const zhFontUp = document.getElementById('zhFontUp');
    const zhFontReset = document.getElementById('zhFontReset');
    const defaultZhFontSize = 13.5;
    let zhFontSize = defaultZhFontSize;
    let pendingFontSave = false;

    function setZhFontSize(size, persist = false) {
      if (!Number.isFinite(size)) return;
      // Anchor the visible selection or the middle of the reading area during reflow.
      const bounds = zhList.getBoundingClientRect();
      const middle = (bounds.top + bounds.bottom) / 2;
      const visible = el => {
        const r = el.getBoundingClientRect();
        return r.bottom > bounds.top && r.top < bounds.bottom;
      };
      const card = persist && zhList.scrollTop > 0 && (
        Array.from(zhList.querySelectorAll('.zh-card.is-selected')).find(visible)
        || Array.from(zhList.children).find(el => el.getBoundingClientRect().bottom > middle)
      );
      const anchor = card && (Array.from(card.querySelectorAll('.zh-sent.is-active')).find(visible)
        || Array.from(card.querySelectorAll('.zh-sent')).find(el => el.getBoundingClientRect().bottom > middle)
        || card);
      const before = anchor && anchor.getBoundingClientRect().top;
      zhFontSize = Math.min(28, Math.max(12, size));
      zhList.style.setProperty('--zh-body-size', zhFontSize + 'px');
      zhFontDown.disabled = zhFontSize <= 12;
      zhFontUp.disabled = zhFontSize >= 28;
      zhFontReset.textContent = String(zhFontSize);
      zhFontReset.setAttribute('aria-label', `中文字号 ${zhFontSize} 像素，点击恢复默认`);
      if (anchor) zhList.scrollTop += anchor.getBoundingClientRect().top - before;
      if (persist) {
        pendingFontSave = true;
        safeStorageSet('paper_zh_font_size', zhFontSize);
        scheduleSaveUiState();
      }
    }
    zhFontDown.onclick = () => setZhFontSize(Math.ceil(zhFontSize) - 1, true);
    zhFontUp.onclick = () => setZhFontSize(Math.floor(zhFontSize) + 1, true);
    zhFontReset.onclick = () => setZhFontSize(defaultZhFontSize, true);
    setZhFontSize(Number(safeStorageGet('paper_zh_font_size')) || defaultZhFontSize);
    const zhCountPill = document.getElementById('zhCountPill');
    const zhUpdatedAt = document.getElementById('zhUpdatedAt');
    const filterAllBtn = document.getElementById('filterAllBtn');
    const filterPageBtn = document.getElementById('filterPageBtn');
    const filterLockedBtn = document.getElementById('filterLockedBtn');
    const filterTodoBtn = document.getElementById('filterTodoBtn');
    const autoSyncBtn = document.getElementById('autoSyncBtn');
    const zhFilterInput = document.getElementById('zhFilterInput');
    const lockMenuBtn = document.getElementById('lockMenuBtn');
    const lockPopover = document.getElementById('lockPopover');
    const lockModeStatus = document.getElementById('lockModeStatus');
    const lockModeDenyBtn = document.getElementById('lockModeDenyBtn');
    const lockModeAskBtn = document.getElementById('lockModeAskBtn');
    const lockSecList = document.getElementById('lockSecList');
    const diffPdfBanner = document.getElementById('diffPdfBanner');
    const diffPdfBannerText = document.getElementById('diffPdfBannerText');
    const exitDiffPdfBtn = document.getElementById('exitDiffPdfBtn');
    const publishSharedPdfBtn = document.getElementById('publishSharedPdfBtn');
    const cleanCacheRecompileBtn = document.getElementById('cleanCacheRecompileBtn');
    const paneTabCommentsBtn = document.getElementById('paneTabCommentsBtn');
    const commentsCountPill = document.getElementById('commentsCountPill');
    const paneTabHistoryBtn = document.getElementById('paneTabHistoryBtn');
    const commentsViewWrap = document.getElementById('commentsViewWrap');
    const commentsFilterOpenBtn = document.getElementById('commentsFilterOpenBtn');
    const commentsFilterAllBtn = document.getElementById('commentsFilterAllBtn');
    const commentsExportMdBtn = document.getElementById('commentsExportMdBtn');
    const commentsRefreshBtn = document.getElementById('commentsRefreshBtn');
    const commentAuthorInput = document.getElementById('commentAuthorInput');
    const commentTargetLabel = document.getElementById('commentTargetLabel');
    const commentBindActiveBtn = document.getElementById('commentBindActiveBtn');
    const commentClearTargetBtn = document.getElementById('commentClearTargetBtn');
    const commentTargetQuote = document.getElementById('commentTargetQuote');
    const commentNewText = document.getElementById('commentNewText');
    const commentCreateBtn = document.getElementById('commentCreateBtn');
    const commentsList = document.getElementById('commentsList');
    const historyViewWrap = document.getElementById('historyViewWrap');
    const histBranchLabel = document.getElementById('histBranchLabel');
    const histRefreshBtn = document.getElementById('histRefreshBtn');
    const histRevASelect = document.getElementById('histRevASelect');
    const histRevBSelect = document.getElementById('histRevBSelect');
    const histCompareBtn = document.getElementById('histCompareBtn');
    const histDiffPdfBtn = document.getElementById('histDiffPdfBtn');
    const histMultiAuthorDiffBtn = document.getElementById('histMultiAuthorDiffBtn');
    const histDiffSummary = document.getElementById('histDiffSummary');
    const histCompareFiles = document.getElementById('histCompareFiles');
    const histDiffBox = document.getElementById('histDiffBox');
    const histTimelineList = document.getElementById('histTimelineList');
    const selCommentBtn = document.getElementById('selCommentBtn');

    const savedRightMode = safeStorageGet('paper_right_mode');
    let rightPaneMode = ['tex', 'both', 'comments', 'history'].includes(savedRightMode) ? savedRightMode : 'zh';
    let lastTwoColMode = rightPaneMode === 'tex' ? 'tex' : 'zh';
    let triWidths = [34, 28, 38];
    try {
      const savedTri = JSON.parse(safeStorageGet('paper_tri_widths') || 'null');
      if (Array.isArray(savedTri) && savedTri.length === 3 && savedTri.every(v => Number.isFinite(v) && v >= 15)) {
        const sumTri = savedTri[0] + savedTri[1] + savedTri[2];
        if (Math.abs(sumTri - 100) < 2) triWidths = savedTri;
      }
    } catch (_) {}
    function isTexPaneVisible() {
      return zhVisible && (rightPaneMode === 'tex' || rightPaneMode === 'both');
    }
    function isZhPaneVisible() {
      return zhVisible && (rightPaneMode === 'zh' || rightPaneMode === 'both');
    }
    let texWrap = safeStorageGet('paper_tex_wrap') !== '0';
    let texSyntaxOn = safeStorageGet('paper_tex_syntax') !== '0';
    let texTreeVisible = safeStorageGet('paper_tex_tree') !== '0';
    let texEngine = safeStorageGet('paper_tex_engine') || 'auto';
    let currentTex = null;
    let projectFilesData = null;
    let projectSymbols = { citations: [], labels: [], macros: [], figures: [] };
    let texTreePromptState = null; // { mode: 'create'|'rename', oldRel: '' }
    let currentAssetSnippet = '';
    let texInFlight = false;
    let texDirty = false;
    let texSaving = false;
    let texCompiling = false;

    function hasPendingPaperEdits() {
      return Boolean(texDirty || texSaving || texCompiling
        || inlineCardEdit?.dirty || inlineCardEdit?.saving || inlineCardEdit?.compiling);
    }
    let texConflictPending = false;
    let activeTexItemId = null;
    let activeTexRange = null;
    let activeTexCursorLine = 1;
    let texGutterTimer = null;
    let texHighlightTimer = null;
    let lastTexSearchQuery = '';
    let lastTexSearchPos = -1;
    let texFindCaseSensitive = false;
    let texFindMatches = [];
    let texFindCurIdx = -1;
    let texAcState = null; // { items, activeIdx, startOffset, endOffset, kind }
    let lastCompileDiag = { diagnostics: [], logTail: '', tab: 'all', open: false };
    let currentTexErrorLines = new Set();
    let gitStateData = null;
    let gitBusy = false;
    let synctexFlashTimer = null;
    let inlineCardEdit = null; // In-card inline LaTeX editor state inside Chinese companion panel
    let commentsData = null;
    let commentsFilterMode = 'open'; // 'open' | 'all'
    let commentDraftTarget = null; // { item_id, tex_rel, line_start, line_end, quote, autoBound }
    let commentDraftExplicitGeneral = false;
    let historyData = null;
    let historyExpandedRev = null;
    let historyRestoreConfirmKey = '';
    let diffPdfState = null; // { active, rev_a, rev_b, pages, page_count, added_words, deleted_words, diff_engine, mtime, prevPage }
    if (commentAuthorInput) {
      commentAuthorInput.value = safeStorageGet('paper_comment_author') || 'Author';
    }

    let toastTimer = null;
    function showToast(msg) {
      toast.textContent = msg;
      toast.classList.add('show');
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => toast.classList.remove('show'), 1900);
    }

    function _execCommandCopySync(text) {
      let ta = null;
      try {
        ta = document.createElement('textarea');
        ta.value = String(text ?? '');
        ta.setAttribute('readonly', '');
        ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;pointer-events:none;';
        document.body.appendChild(ta);
        ta.focus({ preventScroll: true });
        ta.select();
        ta.setSelectionRange(0, ta.value.length);
        return Boolean(document.execCommand('copy'));
      } catch (_) {
        return false;
      } finally {
        if (ta && ta.parentNode) ta.parentNode.removeChild(ta);
      }
    }

    async function copyTextToClipboard(text) {
      const str = String(text ?? '');
      // 1. Inside local Antigravity Sidecar iframe, browser clipboard APIs are often blocked
      //    by iframe Permissions Policy, so write via the local-only app_copy_clipboard RPC first.
      if (IS_MCP_APP && !_IS_REMOTE_GUEST_PAGE && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        try {
          const res = await MCP_BRIDGE.callTool('app_copy_clipboard', { text: str });
          if (res && res.ok) return true;
        } catch (_) {}
      }
      // 2. Standard Async Clipboard API (top-level localhost / HTTPS browser)
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
          await navigator.clipboard.writeText(str);
          return true;
        } catch (_) {}
      }
      // 3. Synchronous DOM textarea + execCommand fallback
      if (_execCommandCopySync(str)) return true;
      // 4. Standalone HTTP backend OS clipboard fallback
      if (!IS_MCP_APP) {
        try {
          const r = await fetch('/api/clipboard', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN || '',
            },
            body: JSON.stringify({ text: str }),
          });
          if (r.ok) {
            const j = await r.json();
            if (j && j.ok) return true;
          }
        } catch (_) {}
      }
      return false;
    }

    function updateOpenTexButton() {
      if (!openTexBtn) return;
      const show = IS_MCP_APP && !auxPaneUnsupported && Boolean(currentTexUri);
      openTexBtn.classList.toggle('mcp-cap-hidden', !show);
      if (currentTexPath) {
        openTexBtn.title = `在侧栏打开源码：${currentTexPath}`;
      }
    }

    function applyCapabilityVisibility() {
      if (!IS_MCP_APP) return;
      if (MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
      }
      const canCtx = Boolean(IS_MCP_APP && mcpCapabilities.updateModelContext);
      const canMsg = Boolean(IS_MCP_APP && mcpCapabilities.message);
      document.querySelectorAll('.mcp-ctx-btn').forEach(btn => btn.classList.toggle('mcp-cap-hidden', !canCtx));
      document.querySelectorAll('.mcp-msg-btn').forEach(btn => btn.classList.toggle('mcp-cap-hidden', !canMsg));
      if (selAttachBtn) selAttachBtn.classList.toggle('mcp-cap-hidden', !canCtx);
      if (selReviewBtn) selReviewBtn.classList.toggle('mcp-cap-hidden', !canMsg);
      if (texAttachBtn) texAttachBtn.classList.toggle('mcp-cap-hidden', !canCtx);
      if (texReviewBtn) texReviewBtn.classList.toggle('mcp-cap-hidden', !canMsg);
      updateOpenTexButton();
    }

    function hideSelectionActionBar() {
      if (selActionBar) selActionBar.classList.remove('open');
      lastSelectionPayload = null;
    }

    function showSelectionActionBar(range, payload) {
      if (!selActionBar) return;
      const canCtx = Boolean(IS_MCP_APP && mcpCapabilities.updateModelContext);
      const canMsg = Boolean(IS_MCP_APP && mcpCapabilities.message);
      if (selAttachBtn) selAttachBtn.classList.toggle('mcp-cap-hidden', !canCtx);
      if (selReviewBtn) selReviewBtn.classList.toggle('mcp-cap-hidden', !canMsg);
      lastSelectionPayload = payload;
      selActionBar.style.visibility = 'hidden';
      selActionBar.classList.add('open');
      const barW = Math.max(140, selActionBar.offsetWidth || 320);
      const barH = Math.max(30, selActionBar.offsetHeight || 34);
      const rect = range.getBoundingClientRect();
      const vw = window.innerWidth || document.documentElement.clientWidth || 800;
      const vh = window.innerHeight || document.documentElement.clientHeight || 600;
      const tb = document.querySelector('.toolbar');
      const tbBottom = tb ? tb.getBoundingClientRect().bottom : 44;
      const lgBottom = (authorLegendBar && authorLegendBar.classList.contains('open'))
        ? authorLegendBar.getBoundingClientRect().bottom
        : tbBottom;
      const minTop = Math.max(48, Math.ceil(Math.max(tbBottom, lgBottom)) + 4);
      const left = Math.max(8, Math.min(vw - barW - 8, rect.left + rect.width / 2 - barW / 2));
      const top = (rect.top - barH - 6) >= minTop
        ? (rect.top - barH - 6)
        : Math.max(minTop, Math.min(vh - barH - 8, rect.bottom + 8));
      selActionBar.style.left = `${Math.round(left)}px`;
      selActionBar.style.top = `${Math.round(top)}px`;
      selActionBar.style.visibility = '';
    }

    async function jumpToTexSelection(payload) {
      if (!payload) return;
      const itemId = payload.item ? payload.item.id : selectedZhId;
      const snippet = (payload.snippet || '').trim();
      hideSelectionActionBar();
      await setRightPaneMode('tex', itemId || null, true);
      if (!texTextarea || !currentTex || !currentTex.available || !snippet) return;
      const words = (snippet.match(/[A-Za-z0-9]{2,}/g) || []).slice(0, 6);
      if (words.length < 2) return;
      const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const pat = new RegExp(words.map(esc).join('[\\s~\\\\{}a-zA-Z0-9_^$.,:;()\\[\\]\\-]{1,40}'), 'i');
      const fullText = texTextarea.value || '';
      let searchStart = 0;
      let searchSlice = fullText;
      if (activeTexRange) {
        const { charStart, charEnd } = getLineCharOffsets(fullText, activeTexRange[0], activeTexRange[1]);
        searchStart = charStart;
        searchSlice = fullText.slice(charStart, charEnd);
      }
      let m = pat.exec(searchSlice);
      if (!m && searchStart > 0) {
        searchStart = 0;
        m = pat.exec(fullText);
      }
      if (m) {
        const hitStart = searchStart + m.index;
        const hitEnd = hitStart + m[0].length;
        const hitLine = fullText.slice(0, hitStart).split('\n').length;
        jumpToTexLine(hitLine, activeTexRange ? activeTexRange[1] : hitLine, activeTexItemId, false);
        texTextarea.focus({ preventScroll: true });
        texTextarea.setSelectionRange(hitStart, hitEnd);
        syncCursorToTexSpan();
      }
    }

    const batchReviewBar = document.getElementById('batchReviewBar');
    const batchCountPill = document.getElementById('batchCountPill');
    const batchIdsPreview = document.getElementById('batchIdsPreview');
    const batchPickSecBtn = document.getElementById('batchPickSecBtn');
    const batchPickPageBtn = document.getElementById('batchPickPageBtn');
    const batchChatBtn = document.getElementById('batchChatBtn');
    const batchReviewBtn = document.getElementById('batchReviewBtn');
    const batchClearBtn = document.getElementById('batchClearBtn');
    const reviewModalBackdrop = document.getElementById('reviewModalBackdrop');
    const reviewModalTitle = document.getElementById('reviewModalTitle');
    const reviewTargetsList = document.getElementById('reviewTargetsList');
    const reviewExcerptBox = document.getElementById('reviewExcerptBox');
    const reviewPresetsRow = document.getElementById('reviewPresetsRow');
    const reviewPromptInput = document.getElementById('reviewPromptInput');
    const reviewRespectLockChk = document.getElementById('reviewRespectLockChk');
    const reviewIncludeVenueChk = document.getElementById('reviewIncludeVenueChk');
    const reviewVenuePill = document.getElementById('reviewVenuePill');
    const reviewCloseBtn = document.getElementById('reviewCloseBtn');
    const reviewCopyBtn = document.getElementById('reviewCopyBtn');
    const reviewCancelBtn = document.getElementById('reviewCancelBtn');
    const reviewSendBtn = document.getElementById('reviewSendBtn');

    const venueRefsBtn = document.getElementById('venueRefsBtn');
    const venueRefsModal = document.getElementById('venueRefsModal');
    const vrQuotaPill = document.getElementById('vrQuotaPill');
    const vrCloseBtn = document.getElementById('vrCloseBtn');
    const vrVenueInput = document.getElementById('vrVenueInput');
    const vrVenueTypeSelect = document.getElementById('vrVenueTypeSelect');
    const vrMinPapersInput = document.getElementById('vrMinPapersInput');
    const vrKeywordsInput = document.getElementById('vrKeywordsInput');
    const vrSaveBtn = document.getElementById('vrSaveBtn');
    const vrSearchBtn = document.getElementById('vrSearchBtn');
    const vrAgentCurateBtn = document.getElementById('vrAgentCurateBtn');
    const vrRefreshBtn = document.getElementById('vrRefreshBtn');
    const vrStatusLine = document.getElementById('vrStatusLine');
    const vrSearchSection = document.getElementById('vrSearchSection');
    const vrSearchSummary = document.getElementById('vrSearchSummary');
    const vrSelectTopBtn = document.getElementById('vrSelectTopBtn');
    const vrDownloadSelectedBtn = document.getElementById('vrDownloadSelectedBtn');
    const vrSearchList = document.getElementById('vrSearchList');
    const vrLibraryTitle = document.getElementById('vrLibraryTitle');
    const vrImportLocalBtn = document.getElementById('vrImportLocalBtn');
    const vrRefDirHint = document.getElementById('vrRefDirHint');
    const vrLibraryList = document.getElementById('vrLibraryList');
    const vrLocalDossiersRow = document.getElementById('vrLocalDossiersRow');
    const vrStyleSummaryInput = document.getElementById('vrStyleSummaryInput');

    let venueRefsData = null;
    let vrSearchResults = [];
    let vrSearchSelectedIds = new Set();
    let vrBusy = false;

    const pickedIds = new Set();
    let lastPickedId = null;
    let lastFilteredIds = [];
    let reviewDraftItems = [];
    let reviewDraftExcerpt = '';
    let reviewActivePreset = '';

    const REVIEW_PRESETS = [
      {
        key: 'reviewer',
        label: '🔍 审稿人挑刺',
        text: '请从顶会审稿人视角审校以下内容，指出论证漏洞、过度宣称（overclaiming）或证据缺口，并给出具体修改建议。',
      },
      {
        key: 'numbers',
        label: '🔢 核对数字/引用',
        text: '请核对以下内容中的所有实验数字、百分比、表格/图表与章节交叉引用是否与正文及实验汇总严格一致，标记任何偏差。',
      },
      {
        key: 'polish',
        label: '✍️ 学术英文润色',
        text: '请对以下英文表述进行顶会学术润色：提升精炼度与流畅度、消除重复和中式表达，同时保持核心科学含义和 LaTeX 宏不变。',
      },
      {
        key: 'compress',
        label: '✂️ 压缩篇幅',
        text: '请在不丢失任何关键定量结果与技术细节的前提下，将以下内容压缩精简约 15%–25% 以节省版面。',
      },
      {
        key: 'coherence',
        label: '🔗 跨段逻辑衔接',
        text: '请联合审校以下多个段落的整体叙事结构、跨段逻辑递进、术语符号统一性与前后呼应，指出冗余或断层并给出重构建议。',
      },
      {
        key: 'bilingual',
        label: '🌐 中英对照校准',
        text: '请核对以下段落的英文源码与中文伴随翻译是否逐句准确对应，检查是否有漏译、误译或过时数字。',
      },
    ];

    function getOrderedPickedItems() {
      if (!currentZh || !Array.isArray(currentZh.items)) return [];
      return currentZh.items.filter(it => pickedIds.has(it.id));
    }

    function updateBatchReviewUi() {
      const ordered = getOrderedPickedItems();
      const validIds = new Set(ordered.map(it => it.id));
      for (const pid of Array.from(pickedIds)) {
        if (!validIds.has(pid)) pickedIds.delete(pid);
      }
      if (batchReviewBar) {
        batchReviewBar.classList.toggle('open', ordered.length > 0 && isZhPaneVisible());
      }
      if (batchCountPill) {
        batchCountPill.textContent = `已选 ${ordered.length} 段`;
      }
      if (batchIdsPreview) {
        const previewIds = ordered.slice(0, 4).map(it => it.id).join(', ');
        batchIdsPreview.textContent = ordered.length > 4 ? `${previewIds} 等` : previewIds;
        batchIdsPreview.title = ordered.map(it => it.id).join(', ');
      }
      if (zhList) {
        zhList.querySelectorAll('.zh-card').forEach(card => {
          const cid = card.dataset.id;
          const isP = pickedIds.has(cid);
          card.classList.toggle('is-picked', isP);
          const pb = card.querySelector('.card-pick-btn');
          if (pb) {
            pb.classList.toggle('is-picked', isP);
            pb.textContent = isP ? '✓' : '';
            pb.setAttribute('aria-pressed', isP ? 'true' : 'false');
          }
        });
      }
    }

    function togglePickItem(itemId, shiftKey = false) {
      if (!itemId || !itemById[itemId]) return;
      if (shiftKey && lastPickedId && lastFilteredIds.length) {
        const a = lastFilteredIds.indexOf(lastPickedId);
        const b = lastFilteredIds.indexOf(itemId);
        if (a !== -1 && b !== -1) {
          const lo = Math.min(a, b);
          const hi = Math.max(a, b);
          for (let i = lo; i <= hi; i += 1) {
            pickedIds.add(lastFilteredIds[i]);
          }
          lastPickedId = itemId;
          updateBatchReviewUi();
          showToast(`已连续勾选 ${hi - lo + 1} 个段落（共 ${pickedIds.size} 段）`);
          return;
        }
      }
      if (pickedIds.has(itemId)) {
        pickedIds.delete(itemId);
      } else {
        pickedIds.add(itemId);
        lastPickedId = itemId;
      }
      updateBatchReviewUi();
    }

    function pickCurrentSection() {
      if (!currentZh || !Array.isArray(currentZh.items)) return;
      const anchorItem = (selectedZhId && itemById[selectedZhId])
        || getOrderedPickedItems()[0]
        || currentZh.items.find(it => itemMatchesPage(it, currentPage))
        || currentZh.items[0];
      if (!anchorItem) return;
      const grp = anchorItem.section_group || '其他';
      let added = 0;
      currentZh.items.forEach(it => {
        if ((it.section_group || '其他') === grp) {
          if (!pickedIds.has(it.id)) added += 1;
          pickedIds.add(it.id);
        }
      });
      lastPickedId = anchorItem.id;
      updateBatchReviewUi();
      showToast(`已勾选「${grp}」整节共 ${pickedIds.size} 段（新增 ${added} 段）`);
    }

    function pickCurrentPage() {
      if (!currentZh || !Array.isArray(currentZh.items)) return;
      let added = 0;
      currentZh.items.forEach(it => {
        if (itemMatchesPage(it, currentPage)) {
          if (!pickedIds.has(it.id)) added += 1;
          pickedIds.add(it.id);
        }
      });
      updateBatchReviewUi();
      showToast(`已勾选第 ${currentPage} 页全部段落（共 ${pickedIds.size} 段，新增 ${added} 段）`);
    }

    function clearPickedItems(silent = false) {
      if (pickedIds.size === 0) return;
      pickedIds.clear();
      lastPickedId = null;
      updateBatchReviewUi();
      if (!silent) showToast('已清空多选段落');
    }

    function formatItemContextMarkdown(item, extraSnippet = '') {
      const fInfo = (item && currentTex && currentTex.item_files) ? currentTex.item_files[item.id] : null;
      const subfileTag = fInfo && fInfo.rel ? `${fInfo.rel}:L${fInfo.span[0]}–${fInfo.span[1]}` : (item?.lines || '');
      const lines = [
        `Paper: ${currentFile || '(unknown)'}`,
        currentTexPath ? `TeX: ${currentTexPath}` : '',
        item ? `Paragraph ID: ${item.id} | Page: P${item.page}${subfileTag ? ' | Source: ' + subfileTag : ''}${item.section ? ' | Section: ' + item.section : ''}` : `Page: P${currentPage}`,
        item ? `Lock status: ${lockedSet.has(item.id) ? 'LOCKED (do not edit without unlocking)' : 'unlocked'}` : '',
      ].filter(Boolean);
      if (extraSnippet) {
        lines.push('', 'Selected excerpt:', extraSnippet);
      }
      if (item && item.en_preview) {
        lines.push('', 'English preview:', item.en_preview);
      }
      if (item && item.zh) {
        lines.push('', 'Chinese companion:', item.zh);
      }
      return lines.join('\n');
    }

    function formatMultiItemContextMarkdown(itemsArr, extraSnippet = '') {
      const valid = (itemsArr || []).filter(Boolean);
      if (valid.length <= 1) {
        return formatItemContextMarkdown(valid[0] || null, extraSnippet);
      }
      const lines = [
        `Paper: ${currentFile || '(unknown)'}`,
        currentTexPath ? `TeX: ${currentTexPath}` : '',
        `Selected paragraphs (${valid.length}): ${valid.map(it => it.id).join(', ')}`,
      ].filter(Boolean);
      if (extraSnippet) {
        lines.push('', 'Selected excerpt:', extraSnippet);
      }
      valid.forEach((it, idx) => {
        const fInfo = (currentTex && currentTex.item_files) ? currentTex.item_files[it.id] : null;
        const subfileTag = fInfo && fInfo.rel ? `${fInfo.rel}:L${fInfo.span[0]}–${fInfo.span[1]}` : (it.lines || '');
        const lockTag = lockedSet.has(it.id) ? 'LOCKED (do not edit without unlocking)' : 'unlocked';
        lines.push(
          '',
          `### [${idx + 1}/${valid.length}] ${it.id} | Page: P${it.page}${subfileTag ? ' | Source: ' + subfileTag : ''}${it.section ? ' | Section: ' + it.section : ''}`,
          `Lock status: ${lockTag}`,
        );
        if (it.en_preview) lines.push(`English preview: ${it.en_preview}`);
        if (it.zh) lines.push(`Chinese companion: ${it.zh}`);
      });
      return lines.join('\n');
    }

    function resolveTargetItems(singleItem) {
      const picked = getOrderedPickedItems();
      if (picked.length > 0 && (!singleItem || pickedIds.has(singleItem.id))) {
        return picked;
      }
      return singleItem ? [singleItem] : [];
    }

    function isReviewComposerOpen() {
      return Boolean(reviewModalBackdrop && reviewModalBackdrop.classList.contains('open'));
    }

    function renderReviewComposerTargets() {
      if (!reviewTargetsList) return;
      reviewTargetsList.textContent = '';
      if (!reviewDraftItems.length) {
        const span = document.createElement('span');
        span.className = 'review-target-chip';
        span.textContent = `P${currentPage} 当前选区`;
        reviewTargetsList.appendChild(span);
        return;
      }
      reviewDraftItems.forEach(it => {
        const chip = document.createElement('span');
        const isLocked = lockedSet.has(it.id);
        chip.className = 'review-target-chip' + (isLocked ? ' is-locked' : '');
        const fInfo = (currentTex && currentTex.item_files) ? currentTex.item_files[it.id] : null;
        const subTag = fInfo && fInfo.rel ? `${fInfo.rel}:L${fInfo.span[0]}–${fInfo.span[1]}` : (it.lines || `P${it.page}`);
        const lbl = document.createElement('span');
        lbl.textContent = `${isLocked ? '🔒 ' : ''}${it.id} (${subTag})`;
        chip.appendChild(lbl);
        if (reviewDraftItems.length > 1) {
          const rm = document.createElement('button');
          rm.type = 'button';
          rm.textContent = '×';
          rm.title = `从本次对话中移除 ${it.id}`;
          rm.onclick = () => {
            reviewDraftItems = reviewDraftItems.filter(x => x.id !== it.id);
            renderReviewComposerTargets();
          };
          chip.appendChild(rm);
        }
        reviewTargetsList.appendChild(chip);
      });
    }

    function renderReviewPresets() {
      if (!reviewPresetsRow) return;
      reviewPresetsRow.textContent = '';
      REVIEW_PRESETS.forEach(pr => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'review-preset-btn' + (reviewActivePreset === pr.key ? ' active' : '');
        btn.textContent = pr.label;
        btn.onclick = () => {
          reviewActivePreset = pr.key;
          if (reviewPromptInput) {
            reviewPromptInput.value = pr.text;
            reviewPromptInput.focus();
            const end = reviewPromptInput.value.length;
            reviewPromptInput.setSelectionRange(end, end);
          }
          renderReviewPresets();
        };
        reviewPresetsRow.appendChild(btn);
      });
    }


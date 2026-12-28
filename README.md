# Chengmen Paper Viewer (`chengmen-paper-viewer`)

## Codex Desktop 原生侧栏 / Native conversation panel

**侧栏原位更新（v1.2.3 起）** 在版本菜单里安装更新后，阅读器会尝试在当前标签内加载新版，保留论文、页码、滚动位置、缩放和中文字号。在外部更新了插件时，回到侧栏后也可点击版本菜单中的刷新按钮。阅读器不会为更新另开论文标签。

首次从不支持热更新的旧版升级时，先保存编辑，再重新加载插件以启用此功能。存在未保存源码、未发送批注、编译任务或协同会话时，先结束相关操作再刷新。宿主注册、权限或桥接协议变更仍可能需要重新加载插件。

**中文字号** 在中文对照栏的「跟随」旁，点「字−」或「字+」调整正文大小（12–28 px），点中间数字恢复 13.5 px。字号会保存，英文 PDF 缩放保持不变。

**断线重连** 如果面板提示会话已断开，请先保留未保存的修改，再点「重连」。若原会话已失效，请重新打开阅读器。

**编译后保留原标签**。让 AI 重新编译或同步译文时，保持 PDF 路径不变。当前面板会自动读取更新，切回后台标签时也会检查一次。需要核对锚点时调用 `sync_paper_companion`。只有明确要打开论文时才调用 `open_paper`，重复调用可能新增标签。

**更新超时**。如果界面显示更新结果未确认，先点「检查更新」核对本机版本。已安装目标版本时，保存编辑并重启宿主即可。Git 安装从 v1.2.1 起按发布标签更新，无法快进时会保留本地提交并停止。

**Codex 用户请从 main 安装原生侧栏。** 旧版 v1.1.5 Release 的 Codex 安装入口会打开网页。以下命令使用单独的目录，不会替换 Antigravity。已安装旧版的用户请先保存当前编辑。

```sh
git clone --branch main --single-branch https://github.com/JiangtaoDing/chengmen-paper-viewer.git chengmen-sidebar
cd chengmen-sidebar
python codex/native-sidebar/install.py
```

安装后重启一次 Codex，在论文项目里直接说 **“打开当前论文双语阅读器”** 或 **“在右侧打开 main.pdf”**。插件会请求在会话右侧显示原生面板，无需先点「＋」。脚本同时注册独立的对话入口 chengmen_viewer 和菜单插件 chengmen_panel。看到 127.0.0.1 地址栏说明打开的是网页版。[安装要求、旧版迁移和排查](codex/native-sidebar/README.md)

For Codex Desktop use the source installer above, restart Codex once, then ask “Open my paper in Chengmen.” The bundled frontend does not require npm. Antigravity users can continue with the existing installation below.

## Antigravity & standalone viewer

> 中英双栏实时矢量论文预览、右侧 LaTeX 源码直改与防误改协作台 · Bilingual Live Vector-SVG Paper Viewer, In-Place `.tex` Editor & Antigravity Plugin

A lightweight, zero-intrusion **live bilingual preview, in-place `.tex` source editor, navigation, and lock-guarded co-writing toolkit** for writing English LaTeX research papers (ICML / NeurIPS / ICLR / ACL / CVPR / IEEE, single-column or two-column) — available as a **native Antigravity UI Sidecar + MCP plugin** and as a **standalone local HTTP viewer** for any browser or AI coding agent.

Render your compiled English `.pdf` on the left as **lossless vector SVG** (with selectable/copyable English text and clickable PDF hyperlinks) while seamlessly switching the right pane between synchronized **Chinese paragraph & sentence companions** and **direct in-place LaTeX (`.tex`) source editing & 1-click recompilation** — without touching a single line of your submission `.tex` template or polluting your LaTeX folder.

---

## Key Features / 核心特性

0. **GitHub Releases One-Line Install, Automatic Update Detection & Atomic Hot-Reload (New in v1.0.0)**
   - **Zero-Git One-Line Installer (`install.ps1` / `install.sh`)**: Installs directly from verified GitHub Releases (auto-checking Python 3.9+ & `pymupdf`, SHA-256 verifying the archive, backing up prior installs, and supporting domestic mirror acceleration via `-Mirror` / `--mirror`).
   - **Rate-Limit-Free Update Detection (`paper_updater.py`)**: Checks `releases/latest/download/manifest.json` asynchronously in the backend (bypasses GitHub's 60 req/hr unauthenticated API limit, 6-hour local cache, automatic mirror fallback with mandatory SHA-256 verification).
   - **One-Click Atomic Upgrade, Idle Auto-Update & Instant Rollback**: Toolbar version badge (`v1.0.0` → `⬆ v1.0.1`) opens a clean update popover with Chinese release notes, **One-Click Update**, **Skip Version**, **Rollback to Previous Backup**, and configurable policies (**Notify + 1-Click Update** [default] / **Idle Background Auto-Update** / **Manual Only**). Protects active `.tex` edits, active collaboration rooms, and dirty developer `.git` worktrees; seamlessly hot-reloads Sidecar & Python workers after upgrading.
1. **Project-Based Paper Switcher & Overleaf-Style Per-User Isolated Incremental Compilation (v0.8.0–v0.9.x)**
   - **Project-Grouped Paper Switcher (`📁 项目 · 换论文`)**: Automatically discovers research projects and primary manuscript PDFs across your active Antigravity workspace, open history, and sibling project roots (e.g. `G:\科研项目`), filtering out `ref_papers/`, `figures/`, and `_diff.pdf` noise while ranking `.tex`-backed & `*_zh.json`-paired manuscripts first.
   - **Per-Project Memory & Workspace Auto-Switch (`window.sidecar.onWorkspaceChange`)**: Remembers each project's last opened manuscript independently (`project_last_paper` in `state.json`) and automatically switches to that project's manuscript whenever you switch Antigravity workspaces (with a 1-click toggle and toolbar project badge).
   - **Overleaf-Style Per-User Independent Incremental Compilation (`.paper_viewer/collab_builds/<user>/`)**: In multi-user collaboration rooms, every collaborator compiles in their own persistent incremental build cache (reusing `.aux`/`.bbl` for fast rebuilds, Unicode-safe user slugs, per-user single-flight lock + global concurrency cap). Each user gets their own isolated PDF preview, diagnostics, and pixel-accurate SyncTeX without ever colliding on file locks or interrupting teammates' reading; includes **`🧹 清缓存重编`** (*Clear cached files*) and atomic **`📤 发布为公共 PDF`** (auto-published for `Owner`, opt-in for `Editor`, with non-intrusive notifications).
2. **Per-Author Color-Coded Edit Attribution & Multi-Author Diff PDF (v0.7.0)**
   - **Real-Time Per-Author Highlighting Across All 3 Views (`🎨 改动着色`)**: Automatically assigns each collaborator a distinct color across the **left vector PDF** (crisp margin bars + subtle highlight wash + hover details + multi-author gradient stripes), **right Chinese companion cards** (author-colored left border + `● Alice 改了 3 行` pill), and **LaTeX source editor** (3px gutter color bar + soft row tint + hover author tooltip) — with zero `.tex` pollution (`.paper_viewer/<stem>.edits.json`).
   - **Automatic Line-Shift Drift Prevention & Click-to-Jump Author Legend**: Top author legend bar (`● Alice (12行) · ● Bob (5行)`) lets you click any collaborator pill to cycle smoothly through their edited hunks across PDF, Chinese cards, and `.tex` sub-files; line numbers automatically shift when insertions/deletions happen above attributed lines so colors never drift.
   - **Offline `⎇ 按Git作者` Mode & Multi-Author Track-Changes Diff PDF (`🎨 多人分色 PDF`)**: Works even in solo or Git-based workflows via `git blame --line-porcelain`; compiles print-readable multi-author Diff PDFs (`\CMaddA`, `\CMaddB`, ...) with an automatic `[Revision Colors]` author legend (including per-line attribution when multiple authors edit the same paragraph), plus one-click `🧹 清空本轮` to reset for a new review round.
2. **One-Click Lab LAN Room, Multi-User Real-Time OT, TeXPage-Style Async Drafts, Review Comments, Git History & Visual Diff PDF (v0.6.x)**
   - **1-Click Lab LAN Room (`🌐 协同` → `🏠 一键开房`)**: Spin up a local LAN multi-user room directly from the toolbar with zero terminal commands; automatically detects your real lab LAN IPv4 (Ethernet/Wi-Fi) and Tailscale/ZeroTier VPN IP while filtering out virtual/proxy adapters, auto-connects you as `OWNER`, and generates 1-click copyable `Editor` / `Commenter` / `Viewer` invite links (plus 1-click Windows Firewall allow command).
   - **Threaded Review Comments (`💬 批注`)**: Anchor review threads to any paragraph card, selected PDF text, or LaTeX line range (`.paper_viewer/<stem>.comments.json`); supports replies, resolve/reopen, Markdown export, and 1-click **`✨ 交 AI 按批注修改`**.
   - **Git Version History Timeline & Lock-Aware Rollback (`🕒 历史`)**: Browse recent commits, inspect colorized commit or revision-to-revision code diffs, and safely roll back any single `.tex` chapter (automatically refusing overwrite if locked paragraphs exist in that file).
   - **Visual Track-Changes Diff PDF (`📑 生成审阅 Diff PDF`)**: Two-tier engine (`latexdiff` when healthy + pure-Python LaTeX-aware word-level fallback working out-of-the-box without Perl/`ulem.sty`) that flattens `\input` sub-files across any two Git revisions (or `HEAD` vs `WORKTREE`) and renders the red/blue Track-Changes Diff PDF directly in the left vector viewer.
   - **Self-Hosted Zero-Dependency Multi-User Collab Server (`collab_server/`) & `🌐 协同` Panel**:
     - Pure Node.js RFC 6455 WebSocket + TP1-convergent Jupiter/TextOp Operational Transformation (OT) for real-time multi-author co-editing, live presence chips (click to jump to a peer's line), and live comment/PDF update broadcasts.
     - **TeXPage-Style Async Personal Draft + 3-Way Merge**: Work in an isolated personal draft branch, compile a private preview PDF without touching the shared manuscript, and commit via automatic pure-JS 3-way merge (with `<<<<<<< / ======= / >>>>>>>` conflict detection when lines overlap).
     - **4-Role Room RBAC & Hardened Compilation Sandbox**: Cryptographic invite links for `owner` / `editor` / `commenter` / `viewer`, strict path confinement, `-no-shell-escape` + `openin_any=p` / `openout_any=p`, and production `Dockerfile` + `docker-compose.yml` + `Caddyfile.example` (plus `--sandbox docker` `--network=none` container compile isolation).
2. **TeXPage-Grade Local LaTeX IDE, In-Card Inline Editor, Bidirectional SyncTeX & Built-in Git Sync (v0.5.0)**
   - **Pro Self-Contained LaTeX Editor (Zero CDN)**: Real-time syntax highlighting (`%` comments, sectioning, `\begin/\end`, `\cite/\cref/\ref/\label`, macros, `$...$` math, `.bib` fields), active-line highlight, balanced bracket matching, inline Find & Replace (`Ctrl+F` / `Ctrl+H`), and context-aware autocomplete (`Ctrl+Space` or automatic for `\cite{`, `\cref{`/`\ref{`, `\begin{`, `\includegraphics{`, and project macros).
   - **In-Card Inline Heading & Prose Editor (`中文对照` 卡片内就地直改)**: Click **`📝 改英文`** on any Chinese companion card to expand an inline editor right inside that card—keeping the PDF and Chinese translation visible side-by-side! Automatically extracts `\section`/`\subsection`/`\subsubsection`/`\paragraph`/`\icmltitle` into a dedicated single-line title input box, clips trailing table/figure LaTeX noise (with 1-click **`展开全段`**), and saves/recompiles (`Ctrl+S` / `Ctrl+Enter`) in place.
   - **Modular Project File Tree & Figure Asset Manager**: Collapsible left file tree grouped by `.tex`, `.bib`, styles (`.sty`/`.cls`/`.bst`), and `figures/` assets; supports editing non-`.tex` text files, creating/renaming unlocked files, uploading figures (button or drag-and-drop), and inline thumbnail preview (including `.pdf` figures) with 1-click `\includegraphics` insertion.
   - **Bidirectional Exact SyncTeX + Multi-Engine Auto-BibTeX Compile**: Compiles with `-synctex=1`, engine selector (`Auto` / `pdfLaTeX` / `XeLaTeX` / `LuaLaTeX`), and automatic `bibtex` multi-pass runs. Double-click any PDF location for exact inverse SyncTeX jump across `\input` sub-files; press `Ctrl+J`, click **`↖ 定位 PDF`**, or double-click any gutter line number for forward SyncTeX jump with a cyan PDF flash indicator.
   - **Structured Compile Diagnostics & Built-In Git Sync (`⎇ Git`)**: Multi-file `.log` + `.blg` parser categorized into clickable Errors / Warnings (`Overfull`, undefined refs, BibTeX) / Raw Log; top-toolbar **`⎇ Git`** popover shows branch, ahead/behind, changed files, colorized Diff preview, `git pull --rebase --autostash`, and safe Commit & Push (automatically blocking `.locks.json` and `.paper_viewer/` from ever being staged).
   - **Conflict-Safe Save (`Ctrl+S`) & Automatic Lock Re-Anchoring**: Atomically saves UTF-8 edits while preserving original `CRLF`/`LF` line endings, checking `mtime` conflicts, and automatically re-anchoring locked line numbers & SHA-256 hashes across sub-files in `<stem>.locks.json`.
2. **Native Antigravity UI Sidecar + MCP Plugin**
   - Ships with a native **Antigravity UI Sidecar** (`sidecars/paper_viewer/`, appearing directly in the **UI Plugins (`插件`)** menu and openable via `[Chengmen 论文双语阅读器](sidecar://chengmen-paper-viewer/paper_viewer/)` chat pills) synced automatically with `open_paper` tool calls — zero manual port management and no cramped inline chat iframe cards.
   - Zero-dependency Sidecar bridge (`sidecars/paper_viewer/sidecar_bridge.js`) + 3-tier lossless chunked-gzipped SVG transport under strict 1 MiB RPC caps, requiring only Python 3.9+ + `pymupdf` and Node.js.
   - Adapts automatically to light/dark themes, shares persistent `recent_papers` & UI preferences via `${PLUGIN_DATA}`, and supports **Attach paragraph to chat**, **Send to Agent for review**, and external link opening.
   - Bundles the `PreToolUse` paragraph-lock hook (`hooks.json`), workspace rules (`rules/AGENTS.md`), and agent skill (`skills/chengmen-paper-viewer/SKILL.md`) in a single toggleable plugin.
3. **True Vector-SVG Rendering + Native English Text Selection (45%–500% Zoom)**
   - Exports each PDF page via PyMuPDF `get_svg_image(text_as_path=True)` so math formulas, vector plots, and tables stay razor-sharp at any magnification with zero missing-font risk.
   - Overlays an aligned transparent text layer so you can **drag-select and `Ctrl+C` copy English text** directly from the vector PDF (while auto-syncing the corresponding Chinese sentence!). Hold `Space` or toggle **`抓手`** (Hand Mode) to pan freely.
4. **Clickable PDF Internal & External Hyperlinks + Multi-Step Back History**
   - Automatically extracts PDF link annotations (`page.get_links()` + named destinations) so clicking `Appendix D`, `Section 4.5`, `Equation (2)`, `Table 1`, `Figure 3`, citations, or external URLs jumps directly to the exact destination with a target pulse ring and synced Chinese card.
   - Includes a toolbar **`↩ 返回`** (Back) button and **`Alt + ←`** shortcut with multi-level jump history to return to your exact scroll position and highlight.
5. **Bidirectional Paragraph, Figure/Table & Sentence-Level Sync**
   - **Sentence-level highlighter (Right ↔ Left)**: Extracts word-level PDF geometry and aligns Chinese companion sentences to exact English lines via monotonic dynamic programming (or optional explicit `sent_align` overrides). Hovering, clicking, or drag-selecting in Chinese highlights the corresponding English lines in multiply-blended highlighter ink (`mix-blend-mode: multiply`), and vice versa.
   - **Whole-paragraph & float regions**: Clicking a card header or any figure/table highlights the full block (including cross-column / cross-page continuations, stacked floats, and `\onecolumn` appendices).
6. **Paragraph & Section Hard-Lock Guard for AI Co-Writing (`paper_lock.py`)**
   - Lock any finalized paragraph, figure, table, or entire section with one click in the UI (`🔓 锁定` / `🔒 锁定管理`).
   - Pair with an AI agent `PreToolUse` hook (`python path/to/paper_lock.py --hook`) supporting both **Antigravity** and **Claude Code** hook protocols, with **`Hard Lock (deny)`** or **`Ask Approval (force_ask / ask)`** modes so AI assistants never accidentally overwrite locked LaTeX spans or tamper with `.locks.json`.
   - Supports storing lock files inside an ignored `.paper_viewer/<stem>.locks.json` directory (automatically used when `.paper_viewer/` exists, while remaining backward-compatible with `<stem>.locks.json`).
   - Optional subtle left-edge lock bars on the PDF (`PDF锁标`, off by default to keep typography inspection pure).
7. **Automatic Hot Reload (~1.5 s) & Zero LaTeX Pollution**
   - Whenever `pdflatex` / `xelatex` updates `.pdf` or you/your AI assistant edits `*_zh.json` / `.tex`, both panes reload automatically while preserving scroll position and dynamically recomputing page numbers, bounding boxes, and hyperlinks.
   - Keep `*_zh.json` outside your submission folder via `--zh` / `zh_path` (or inside an ignored `.paper_viewer/` or `companions/` directory).

---

## Antigravity 与 OpenAI Codex 双端安装

两端共用同一套 Python 服务、阅读器和三个公开 MCP 工具，各自使用独立的插件目录和状态目录。两端打开同一篇论文时，磁盘上的 PDF、译文和段落锁仍然共享。

| 宿主 | 插件配置 | 打开论文 |
|---|---|---|
| Antigravity | `plugin.json`、`mcp_config.json` | 在 UI Plugins 打开 Sidecar，调用 `open_paper` 切换论文 |
| OpenAI Codex | `.codex-plugin/plugin.json`、`.mcp.json` | 启用 Chengmen Paper Viewer 后，`open_paper` 在会话原生侧栏中打开论文 |

**Windows 开发版** 在仓库根目录运行以下命令，将当前源码同步到两个本地插件目录。同步会覆盖对应目录中的插件程序文件，保留论文和独立状态目录。

```powershell
python -m pip install -r requirements.txt
.\scripts\dev_sync.ps1 -Target all
```

只同步一端可将 `all` 改为 `antigravity` 或 `codex`。Codex 注册脚本更新 `~/.agents/plugins/marketplace.json`，按[市场根目录规则](https://developers.openai.com/plugins/build/plugins)定位插件。更新后重新加载对应宿主。

**发布版** 使用 `.\install.ps1 -Target all` 或 `bash install.sh --target all` 下载已发布版本。下方不带目标参数的安装命令默认安装 Antigravity。

**验证** 在两个宿主分别调用 `open_paper`，传入同一个 PDF 的绝对路径。需要浏览器链接时，单独使用 `mcp_server.py` 的 `open_browser: true` 参数。Codex 不加载 Antigravity 的 `PreToolUse` 钩子，编辑前先调用 `list_paper_locks` 检查锁定范围。

### Option A: Official Release One-Line Installer (Recommended, No Git Required)

Windows PowerShell:
```powershell
irm https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/install.ps1 | iex
```

macOS / Linux:
```bash
curl -fsSL https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/install.sh | bash
```

> **Mainland China / Mirror Acceleration**: You can pass a custom HTTPS mirror prefix (every downloaded archive is still strictly SHA-256 verified against `manifest.json`):
> - Windows: `.\install.ps1 -Mirror "https://ghfast.top/"`
> - macOS / Linux: `bash install.sh --mirror https://ghfast.top/`
> - After installation, click the version badge (`v1.0.0`) on the right side of the viewer toolbar to check for updates, switch to **Idle Auto-Update**, configure mirrors, or roll back to the previous backup in one click. You can also run `python paper_updater.py check|apply|rollback` from CLI.

### Option B: Developer `git clone` Install

Antigravity automatically discovers plugins placed under `~/.gemini/config/plugins/<name>/` (no extra registration step required):

```bash
# 1. Install the only Python runtime dependency
pip install "pymupdf>=1.24.0,<2.0"

# 2. Clone directly into Antigravity's plugins directory
git clone https://github.com/JiangtaoDing/chengmen-paper-viewer.git \
  ~/.gemini/config/plugins/chengmen-paper-viewer
```

On Windows PowerShell:
```powershell
pip install "pymupdf>=1.24.0,<2.0"
git clone https://github.com/JiangtaoDing/chengmen-paper-viewer.git `
  "$HOME\.gemini\config\plugins\chengmen-paper-viewer"
```

Once installed, **Chengmen Paper Viewer** appears automatically in:
- **UI Plugins (`插件`) Menu** and **Sidecar Aux Pane** (`[Chengmen 论文双语阅读器](sidecar://chengmen-paper-viewer/paper_viewer/)`, opening with your last paper or a paper picker when launched empty).
- **MCP Tools** (`chengmen_viewer`):
  - `open_paper` — open or jump to a paper/paragraph (`pdf_path`, `paper_dir`, `zh_path`, `jump_id`, `page`, `open_browser`, all optional) and keep the native Sidecar synced.
  - `list_paper_locks` — inspect locked sections and lock mode.
  - `sync_paper_companion` — audit PDF region & `.tex` span alignment for `*_zh.json`.
  - Internal Sidecar / Collab worker RPCs (`app_*`, enabled only via explicit `--host-mode app`) are never exposed to external MCP hosts.
- **Built-in `PreToolUse` Lock Guard** (`hooks.json`), **Workspace Rules** (`rules/AGENTS.md`), and **Agent Skill** (`skills/chengmen-paper-viewer/SKILL.md`).

> **Release workflow** Update the version in `plugin.json`, `.codex-plugin/plugin.json` and `codex/native-sidebar/plugin.json` and push a matching SemVer tag. GitHub Actions runs the Python and Node suites, builds the plugin ZIP, manifest and checksums, and publishes the release.

> **Fast UI development**: Set `CHENGMEN_APP_HTML=/abs/path/to/viewer.html` in the server environment to iterate on UI HTML without restarting the Sidecar worker. Run `.\scripts\dev_sync.ps1` to sync the source repo to `~/.gemini/config/plugins/chengmen-paper-viewer`.

---

## Repository Structure / 目录结构

| Path | Description |
|---|---|
| `plugin.json` | Antigravity plugin manifest and release version |
| `.codex-plugin/plugin.json`, `.mcp.json` | Codex manifest and MCP launch settings |
| `scripts/register_codex.py` | Shared Codex registration for PowerShell, Bash and developer sync |
| `chengmen/tools.py` | MCP schemas and public tool allowlist |
| `chengmen/ui/` | HTML, CSS and JavaScript sections in the order defined by `scripts.json` |
| `chengmen/frontend.py` | Assembles the shared self-contained page for browser and Sidecar |
| `chengmen/runtime.mjs` | Detects worker source changes for Sidecar and collaboration servers |
| `mcp_config.json` | MCP server registration (`chengmen_viewer` over stdio) |
| `hooks.json` | Bundled Antigravity `PreToolUse` paragraph-lock hook |
| `sidecars/paper_viewer/` | Native Antigravity UI Sidecar (`sidecar.json`, `server.mjs`, `sidecar_bridge.js`) |
| `collab_server/` | Zero-dependency Node.js multi-user live OT + async draft server, sandbox compiler, Dockerfile & Compose bundle |
| `mcp_server.py` | Zero-extra-dependency MCP JSON-RPC 2.0 stdio server & internal Sidecar/Collab RPC worker |
| `paper_viewer.py` | Dual-mode vector-SVG viewer + in-place `.tex` editor, SyncTeX, compiler & updater UI |
| `paper_collab.py` | Threaded review comments, Git history & lock-aware rollback, and 2-tier Track-Changes Diff PDF engine |
| `paper_lock.py` | Paragraph/section lock engine + `PreToolUse` hook guard (Antigravity & Claude Code) |
| `paper_updater.py` | Rate-limit-free Release update checker, SHA-256 verified atomic self-updater & rollback engine |
| `venue_refs.py` | Target-venue lock & top-exemplar (Best/Spotlight → Oral) reference corpus manager |
| `install.ps1` / `install.sh` | One-click Windows PowerShell & macOS/Linux Release installers with mirror + SHA-256 verification |
| `scripts/build_release.py` | Deterministic Release zip + `manifest.json` + `SHA256SUMS.txt` packager |
| `scripts/dev_sync.ps1` | Developer helper syncing source repo → local installed Antigravity plugin directory |
| `.github/workflows/release.yml` | Automated CI test + build + GitHub Release publishing workflow on `v*.*.*` tags |
| `assets/logo.svg` | 128×128 high-contrast plugin icon |
| `rules/AGENTS.md` | Bundled Antigravity workspace rules |
| `skills/chengmen-paper-viewer/SKILL.md` | Bundled Antigravity plugin skill |
| `skill/bilingual-paper-workflow/SKILL.md` | Standalone agent skill prompt for non-plugin setups |
| `tests/` | Automated Python unittest & Node-VM + live WebSocket OT/Draft + Release Updater test suites |
| `start_viewer.ps1` | Windows PowerShell launcher with pre-flight path/port/Python checks |
| `zh_template.json` | Starter schema for a new paper's bilingual companion JSON |
| `requirements.txt` | Python dependencies (`pymupdf>=1.24.0,<2.0`) |

---

## Standalone Local HTTP Quick Start / 独立本地模式快速上手

### 1. Clone & Install Dependency
```bash
git clone https://github.com/JiangtaoDing/chengmen-paper-viewer.git
cd chengmen-paper-viewer
pip install -r requirements.txt
# or simply: pip install "pymupdf>=1.24.0,<2.0"
```

### 2. Run the Live Viewer
```bash
# Auto-discovers companion JSON in order:
#   1. <pdf_dir>/.paper_viewer/<stem>_zh.json
#   2. <pdf_dir>/<stem>_zh.json
#   3. <repo_dir>/companions/<stem>_zh.json
python paper_viewer.py --pdf path/to/paper/main.pdf --port 8788

# Specify the companion JSON path explicitly (use different ports for multiple papers)
python paper_viewer.py \
  --pdf path/to/paper/main.pdf \
  --zh path/to/main_zh.json \
  --port 8788

# Or serve a whole directory of PDFs with an optional default selection
python paper_viewer.py \
  --paper-dir path/to/paper \
  --default main.pdf \
  --port 8788
```

Windows PowerShell shortcuts:
```powershell
.\start_viewer.ps1 -Pdf "path\to\paper\main.pdf" -Zh "path\to\main_zh.json" -Port 8788
.\start_viewer.ps1 -PaperDir "path\to\paper" -Default "main.pdf" -Port 8788
```

Open `http://127.0.0.1:8788/` in your browser (or IDE side-pane browser).

---

## Standalone AI Co-Writing & Lock Hook / 独立配置 AI 协作与防误改锁

If you are **not** using the Antigravity plugin bundle above, you can still register `paper_lock.py --hook` manually in either **Antigravity** (`hooks.json`) or **Claude Code** (`settings.json`):

#### Antigravity (`.agents/hooks.json` or global `hooks.json`)
```json
{
  "chengmen-paper-lock": {
    "PreToolUse": [
      {
        "matcher": "edit_file|write_file|run_command",
        "hooks": [
          {
            "type": "command",
            "command": "python \"/abs/path/to/paper_lock.py\" --hook"
          }
        ]
      }
    ]
  }
}
```

#### Claude Code (`.claude/settings.json` or `~/.claude/settings.json`)
```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Edit|Write|MultiEdit|Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python \"/abs/path/to/paper_lock.py\" --hook"
          }
        ]
      }
    ]
  }
}
```

### Inspect Lock State via CLI
```bash
python paper_lock.py status path/to/paper/main.pdf
```

---

## Companion JSON Schema (`*_zh.json`)

See [`zh_template.json`](zh_template.json) for a full starter template:

```json
{
  "file": "main.pdf",
  "tex": "path/to/paper/main.tex",
  "title_zh": "论文中文标题",
  "items": [
    {
      "id": "2.2-P1",
      "page": 2,
      "lines": "L146-161",
      "section": "§2.2 Empirical Analysis",
      "title": "本段一句话小标题",
      "kind": "prose",
      "anchor": "2.2. Empirical Analysis",
      "en_preview": "Opening words of the paragraph in the compiled PDF...",
      "zh": "这一段的流畅中文对照（可用 \\n 分段，保留关键数字与术语）。",
      "sent_align": [[0], [1]],
      "is_todo": false
    }
  ]
}
```

### Field Reference
- **Top-level `"file"`**: Target PDF filename (used to guard against loading/locking the wrong PDF when switching files).
- **Top-level `"tex"`** *(optional)*: Path to the source `.tex` file (relative to the companion JSON or PDF directory, or absolute). Honored by `paper_lock.py` when `.pdf` and `.tex` live in different directories (e.g., `-output-directory=build`); falls back to `<pdf_stem>.tex` alongside the PDF if omitted or not found.
- **`id`** *(required, unique)*: Short reference tag (`Title`, `Abstract`, `1-P1`, `Fig1`, `Tab1`, `AppA-P1`). Setting `"id": "Title"` automatically binds to the title banner on Page 1 and locates `\title{...}` / `\icmltitle{...}` in `.tex`.
- **`zh`** *(recommended)*: Chinese paragraph/caption companion text (supports `\n` line breaks).
- **`kind`** *(optional)*: `"prose"` (default), `"figure"` (graphic above caption, e.g., `anchor: "Figure 1."`), or `"table"` (caption above table body, e.g., `anchor: "Table 1."`).
- **`anchor`** *(recommended)*: First 4–8 English words appearing in the compiled PDF block (auto-derived from `en_preview` if omitted).
- **`section`**, **`title`**, **`lines`**, **`en_preview`** *(recommended)*: Display metadata and fallback matching hints for UI cards and whole-section lock grouping.
- **`sent_align`** *(optional)*: Explicit mapping from each Chinese sentence index to English sentence index list(s) (e.g. `[[0], [1], [2, 3]]`); overrides automatic DP alignment when exact 1-to-1 alignment is desired.
- **`page`** *(optional)*: Initial hint; dynamically updated from the live PDF on every compile.
- **`is_todo`** *(optional)*: Marks unfinished sections with an amber badge and enables one-click `仅待写` filtering.

---

## Contributing / 欢迎共建

Contributions, bug reports, and pull requests are very welcome! Great areas to collaborate on:
- **Layout & template edge cases**: IEEE / ACM / Springer / multi-page `longtable` / wrapped figures / `tcolorbox` environments.
- **Multilingual companions**: Extensible alignment hints & UI localization for Japanese, Korean, German, French, etc.
- **SyncTeX source jump**: Clicking a PDF line to open/highlight the exact line in `.tex` inside VS Code / Cursor / Neovim.
- **Cross-platform launcher & packaging**: macOS/Linux launcher script (`start_viewer.sh`), `pyproject.toml` / `pipx` CLI entry point, and automated layout tests.

Please open an **Issue** (with a minimal PDF snippet for layout bugs) or submit a **Pull Request** directly!

## License

Released under the [MIT License](LICENSE).

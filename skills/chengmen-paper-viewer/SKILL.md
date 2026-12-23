---
name: chengmen-paper-viewer
description: >-
  Handle LaTeX recompilation and in-place preview refresh. Open, navigate, synchronize, and lock-guard English LaTeX research paper PDFs
  with Chinese paragraph/sentence companions across Antigravity, OpenAI Codex,
  and Claude Code using the Chengmen Paper Viewer MCP plugin (`open_paper`,
  `list_paper_locks`, `sync_paper_companion`, and paragraph lock protection).
---

# Chengmen Paper Viewer — Multi-Host MCP Workflow (Antigravity / Codex / Claude Code)

This skill drives **Chengmen Paper Viewer** (`chengmen-paper-viewer`) via its
standard MCP server + native Antigravity Sidecar + standalone local browser IDE
fallback, backed by lossless vector-SVG rendering, selectable English text,
clickable PDF hyperlinks, bidirectional sentence highlighting, and paragraph
lock protection against accidental agent edits.

## MCP Tools Available

| Tool | Purpose |
|---|---|
| `open_paper` | Opens or navigates the bilingual paper viewer UI. All arguments are optional (`pdf_path`, `paper_dir`, `zh_path`, `jump_id`, `page`, `open_browser`); calling with `{}` restores the last opened paper or shows the paper picker. Pass `open_browser: true` in hosts without a Sidecar pane (only on explicit browser requests, never for the Codex native panel) to launch/reuse the full local browser IDE and return its `http://127.0.0.1:<port>/` URL. |
| `list_paper_locks` | Inspects the current lock mode (`deny` / `force_ask`) and all locked paragraph/section entries for a paper (`pdf_path` may be a `.pdf` or `.tex`/subfile path; defaults to the active paper). |
| `sync_paper_companion` | Validates companion JSON (`*_zh.json`) alignment against both the compiled `.pdf` regions and the `.tex` source spans, reporting matched counts, missing IDs, `.tex` path, and warnings. |

## Host-Specific Opening & Lock Rules

- **Antigravity**: Call `open_paper(pdf_path=...)` and surface the one-click Sidecar pill `[Chengmen 论文双语阅读器](sidecar://chengmen-paper-viewer/paper_viewer/)` in your reply. The bundled `PreToolUse` hook (`hooks.json` -> `paper_lock.py --hook`) automatically hard-blocks edits to locked spans and `*.locks.json`.
- **Codex Desktop**: For requests like 打开农业论文双语阅读器 or Open my paper, call `chengmen_panel.open_paper` directly. If only the standalone Codex registration is available, call `chengmen_viewer.open_paper`. Use the requested project's absolute PDF path, or {} to resume the last paper. Invoke only one opener. Do not ask the user to click the + menu. Never start localhost, launch.py, a browser tab or an Antigravity link for a native request. If the panel tool is missing, explain how to install the native plugin and restart Codex. Do not report visible UI based on a backend response alone. The CLI alone cannot display a panel. Use a browser only when explicitly requested. **Important**: Antigravity `PreToolUse` hooks are not active in Codex — ALWAYS call `list_paper_locks` before editing any `.tex` file and strictly refuse to modify locked spans or `*.locks.json`.
- **Claude Code**: Configure `paper_lock.py --hook` in `PreToolUse` for hard-lock enforcement and call `open_paper(pdf_path=..., open_browser=True)` for the full browser viewer.

## Standard Co-Writing Workflow

### 1. Open only when the user explicitly requests a viewer
1. If `<pdf_stem>_zh.json` does not exist yet, read the `.tex` manuscript (and
   compiled `.pdf` if available) and generate `<pdf_dir>/.paper_viewer/<stem>_zh.json`
   following `zh_template.json`:
   - Top-level fields: `file` (PDF filename), optional `tex` (source `.tex` path
     when built via `-output-directory`), optional `title_zh`, and `items`.
   - Required item field: `id` (`Title`, `Abstract`, `1-P1`, `Fig1`, `Tab1`, `AppA-P1`).
   - Recommended item fields: `page`, `lines`, `section`, `title`, `anchor`,
     `en_preview`, `zh`, `is_todo`.
   - Optional fields: `kind` (`"prose"`, `"figure"`, `"table"`), `sent_align`
     (explicit mapping such as `[[0], [1, 2]]`).
2. Call `open_paper` with `pdf_path` (and optional `zh_path`, `jump_id`, `page`),
   and **only in Antigravity** surface the one-click sidecar pill in your reply:
   `[Chengmen 论文双语阅读器](sidecar://chengmen-paper-viewer/paper_viewer/)`
   so the user can toggle the panel open immediately in the side pane (it also
   appears directly in Antigravity's **UI Plugins (`插件`)** menu).
3. Users can also open the viewer anytime from Antigravity's **UI Plugins (`插件`)**
   menu or via the sidecar pill, switch the right pane between
   **`中文对照`** and **`LaTeX 源码`** (or click **`📝 改英文`** / **`📝 源码改写`**) to
   directly view and edit `.tex` in-place (`Ctrl+S` saves and auto-re-anchors
   existing locks; `Ctrl+Enter` saves & runs `pdflatex`/`xelatex` to refresh the
   left PDF live), attach a paragraph to the next chat message, or send a
   paragraph directly to the agent for revision.

### 2. Atomic Edit–Compile–Sync Loop
1. Before editing `.tex`, call `list_paper_locks` if locks may be active. The
   bundled `PreToolUse` hook (`hooks.json` -> `paper_lock.py --hook`) automatically
   blocks edits to locked `.tex` spans and any `*.locks.json` file.
2. Edit only unlocked sections in `.tex` (if a locked paragraph needs revision,
   ask the user to click Unlock in the Chengmen Paper Viewer UI).
3. Recompile the PDF (`pdflatex` / `xelatex`).
4. Update the matching cards in `<pdf_stem>_zh.json` in the same step.
5. Use `sync_paper_companion(pdf_path=...)` to verify alignment without opening a UI.
   The existing panel polls for PDF and companion changes and preserves the reading position.
   For compile, refresh, sync or verification requests, never call `open_paper` (even with
   `{}`, `jump_id` or `open_browser: false`), start a second viewer, or open a PDF tab.
   This also applies if the current tab is hidden or its state is unknown.
   If the user explicitly requests a new viewer or another paper, invoke one opener once.

### 3. Keep the LaTeX Submission Directory Clean
- Store `*_zh.json` inside `<pdf_dir>/.paper_viewer/` (or outside via `zh_path`).
- Whenever `<pdf_dir>/.paper_viewer/` exists, `paper_lock.py` automatically stores
  `<stem>.locks.json` inside `.paper_viewer/` rather than polluting the LaTeX root.

### 4. Standalone Local HTTP Fallback (Optional)
If the user explicitly prefers an external browser window (or uses another IDE),
launch the standalone server instead:

```bash
python path/to/paper_viewer.py --pdf path/to/paper/main.pdf --zh path/to/main_zh.json --port 8788
```

Windows PowerShell:

```powershell
.\start_viewer.ps1 -Pdf "path\to\paper\main.pdf" -Zh "path\to\main_zh.json" -Port 8788
```

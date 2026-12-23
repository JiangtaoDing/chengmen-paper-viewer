"""MCP schemas and the external host allowlist."""
from typing import Any

_APP_ONLY_META = {"ui": {"visibility": ["app"]}}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "open_paper",
        "title": "Chengmen Paper Viewer",
        "description": (
            "Only for explicit requests to open or navigate a paper. Never call after compilation "
            "to refresh or verify output. Use sync_paper_companion for validation. "
            "Open an English LaTeX PDF alongside its synchronized Chinese "
            "companion in the Chengmen Paper Viewer UI. All parameters are optional; calling "
            "with `{}` restores the most recently opened paper or opens the paper picker."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Optional path to a .pdf file (or filename within paper_dir)."},
                "paper_dir": {"type": "string", "description": "Optional directory containing PDF files."},
                "file": {"type": "string", "description": "Optional PDF filename inside paper_dir."},
                "zh_path": {"type": "string", "description": "Optional explicit path to *_zh.json companion file."},
                "jump_id": {"type": "string", "description": "Optional companion item ID to focus (e.g. '2.2-P1', 'Fig1')."},
                "page": {"type": "integer", "minimum": 1, "description": "Optional 1-based page number to jump to."},
                "workspace_uris": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional active workspace folder URIs so each project window opens its own paper.",
                },
                "open_browser": {
                    "type": "boolean",
                    "description": "Start or reuse a local viewer for the selected PDF and return its loopback URL. Enabled by default when CHENGMEN_VIEWER_UI=browser. Set false for metadata only.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_paper_locks",
        "title": "List Paper Locks",
        "description": (
            "Return the paragraph/section lock mode and all locked entries from `<stem>.locks.json` "
            "(or `.paper_viewer/<stem>.locks.json`) for the given or currently active paper."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Optional path to the paper .pdf or .tex file."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "sync_paper_companion",
        "title": "Sync Paper Companion",
        "description": (
            "Use after compiling or editing a paper to check it without opening any UI. "
            "Existing viewers refresh automatically. Re-validate Chinese companion JSON (`*_zh.json`) alignment against both the compiled PDF "
            "regions and the LaTeX source spans, reporting matched counts, missing IDs, `.tex` path, and warnings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Optional path to the target .pdf file."},
                "zh_path": {"type": "string", "description": "Optional explicit path to *_zh.json."},
            },
            "additionalProperties": False,
        },
    },
    # ---- Internal UI worker tools (only exposed in explicit --host-mode app for Sidecar & Collab) ----
    {
        "name": "app_select_paper",
        "title": "Select Paper (App)",
        "description": "Select or switch the active PDF/directory from inside the Chengmen Paper Viewer UI.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string"},
                "paper_dir": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
                "jump_id": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "workspace_uris": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_list_projects",
        "title": "List Research Projects & Papers (App)",
        "description": "Discover research projects and their manuscript PDFs grouped by project root (active Antigravity workspaces, remembered history, and configured/inferred project roots).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_uris": {"type": "array", "items": {"type": "string"}},
                "add_root": {"type": "string"},
                "remove_root": {"type": "string"},
                "include_all_pdfs": {"type": "boolean"},
                "current_pdf": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_meta",
        "title": "Get PDF Metadata (App)",
        "description": "Fetch PDF page geometry, hyperlinks, file list, mtime, and resolved .tex metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string"},
                "paper_dir": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_zh",
        "title": "Get Chinese Companion (App)",
        "description": "Fetch synchronized Chinese companion cards, regions, sentence mappings, and lock state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_page_svg",
        "title": "Render Page SVG (App)",
        "description": "Render a single 0-based PDF page as lossless vector SVG text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_idx": {"type": "integer", "minimum": 0},
                "chunk_idx": {"type": "integer", "minimum": 0},
                "chunk_id": {"type": "string"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
            },
            "required": ["page_idx"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_page_png",
        "title": "Render Page PNG (App)",
        "description": "Render a single 0-based PDF page as Base64-encoded PNG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_idx": {"type": "integer", "minimum": 0},
                "zoom": {"type": "number", "minimum": 0.25, "maximum": 6.0},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
            },
            "required": ["page_idx"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_text_layer",
        "title": "Get PDF Text Layer (App)",
        "description": "Fetch selectable English text runs for one 0-based page or all pages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_idx": {"type": ["integer", "null"], "minimum": 0},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_update_locks",
        "title": "Update Paragraph Locks (App)",
        "description": "Lock, unlock, toggle, or change the enforcement mode for paragraphs/sections.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["lock", "unlock", "toggle", "set_mode"]},
                "ids": {"type": "array", "items": {"type": "string"}},
                "mode": {"type": "string", "enum": ["deny", "force_ask"]},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_tex",
        "title": "Get LaTeX Source (App)",
        "description": "Read the linked LaTeX (.tex) source content (root or \\input subfile), mtime, and paragraph line-span map for the right-pane editor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tex_rel": {"type": "string"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_save_tex",
        "title": "Save LaTeX Source (App)",
        "description": "Atomically save human-edited LaTeX (.tex) content (root or \\input subfile) with mtime conflict detection and automatic lock re-anchoring.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "tex_rel": {"type": "string"},
                "expected_mtime": {"type": ["number", "null"]},
                "force": {"type": "boolean"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_compile_tex",
        "title": "Save and Compile LaTeX Source (App)",
        "description": "Optionally save LaTeX (.tex) content (root or \\input subfile) and run pdflatex/xelatex/lualatex (with SyncTeX and optional BibTeX) on the root manuscript to refresh the PDF.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": ["string", "null"]},
                "tex_rel": {"type": "string"},
                "expected_mtime": {"type": ["number", "null"]},
                "force": {"type": "boolean"},
                "engine": {"type": "string"},
                "run_bibtex": {"type": ["boolean", "string"]},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_copy_clipboard",
        "title": "Copy Text to OS Clipboard (App)",
        "description": "Write plain text to the local OS clipboard as a fallback when iframe Permissions Policy blocks browser clipboard APIs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_list_files",
        "title": "List Project Files & Symbols (App)",
        "description": "List editable project files (.tex, .bib, .sty, .cls), figure assets, and extracted BibTeX/label/macro symbols for autocomplete.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_manage_file",
        "title": "Manage Project File or Asset (App)",
        "description": "Create or rename unlocked project files, upload figure assets, or render inline previews strictly inside the manuscript directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create_file", "rename_file", "upload_asset", "preview_asset"]},
                "rel_path": {"type": "string"},
                "new_rel_path": {"type": "string"},
                "content_b64": {"type": "string"},
                "text_content": {"type": "string"},
                "overwrite": {"type": "boolean"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["action", "rel_path"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_synctex",
        "title": "SyncTeX Forward/Inverse Jump (App)",
        "description": "Run bidirectional SyncTeX mapping between LaTeX (tex_rel, line) and PDF (page, x, y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": ["forward", "inverse"]},
                "tex_rel": {"type": "string"},
                "line": {"type": "integer", "minimum": 1},
                "col": {"type": "integer", "minimum": 1},
                "page": {"type": "integer", "minimum": 1},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["direction"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_git_sync",
        "title": "Git Sync Status/Diff/Pull/Push (App)",
        "description": "Inspect Git status/diff or execute safe pull/commit-and-push (blocking lock/companion staging) inside the manuscript repo.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "diff", "pull", "push"]},
                "message": {"type": "string"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_venue_refs",
        "title": "Get Target Venue & Reference Library (App)",
        "description": "Load the paper's target venue configuration, selected top-tier exemplar papers, and scanned local reference library under ref_papers/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_save_venue_refs",
        "title": "Save Target Venue & Reference Library (App)",
        "description": "Save target venue, domain keywords, minimum reference quota (>=12), style benchmark summary, and selected exemplar papers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_venue": {"type": "string"},
                "venue_type": {"type": "string", "enum": ["conference", "journal", ""]},
                "domain_keywords": {"type": ["array", "string"]},
                "min_ref_papers": {"type": "integer", "minimum": 1, "maximum": 100},
                "tier_priority": {"type": "array", "items": {"type": "string"}},
                "ref_dirs": {"type": "array", "items": {"type": "string"}},
                "style_guide_path": {"type": "string"},
                "style_summary": {"type": "string"},
                "papers": {"type": "array", "items": {"type": "object"}},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_search_venue_refs",
        "title": "Search Target Venue Top-Tier Exemplars (App)",
        "description": "Search top-tier papers (Best Paper/Outstanding -> Spotlight -> Oral -> High-Impact) for the target venue and domain keywords.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_venue": {"type": "string"},
                "venue_type": {"type": "string"},
                "domain_keywords": {"type": ["array", "string"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 40},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_download_venue_ref",
        "title": "Download Reference Paper PDF (App)",
        "description": "Safely download one allowlisted academic PDF into ref_papers/ and register it in venue_refs.json.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paper": {"type": "object"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["paper"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_comments",
        "title": "Manage Threaded Review Comments (App)",
        "description": "List, create, reply, resolve/reopen, delete, or export Markdown for paragraph/line review comments.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "create_thread", "reply", "resolve", "reopen", "reanchor_thread", "delete_thread", "export_markdown"]},
                "thread_id": {"type": "string"},
                "item_id": {"type": "string"},
                "tex_rel": {"type": "string"},
                "line_start": {"type": ["integer", "null"]},
                "line_end": {"type": ["integer", "null"]},
                "quote": {"type": "string"},
                "author": {"type": "string"},
                "text": {"type": "string"},
                "include_resolved": {"type": "boolean"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_git_history",
        "title": "Git Version History & Safe Rollback (App)",
        "description": "Read commit timeline, inspect commit diffs, compare two revisions, view a file at a revision, or safely restore an unlocked file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["timeline", "show_commit", "file_at_rev", "compare_revs", "restore_file"]},
                "rev": {"type": "string"},
                "rev_a": {"type": "string"},
                "rev_b": {"type": "string"},
                "rel_path": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 80},
                "force": {"type": "boolean"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_build_diff_pdf",
        "title": "Build Visual Track-Changes Diff PDF (App)",
        "description": "Compare two Git revisions (or a revision vs WORKTREE) and compile a Track-Changes Diff PDF (optionally multi-author color-coded) into .paper_viewer/<stem>_diff.pdf.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rev_a": {"type": "string"},
                "rev_b": {"type": "string"},
                "engine": {"type": "string"},
                "multi_author": {"type": "boolean"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_edits",
        "title": "Manage Per-Author Color-Coded Edit Attribution (App)",
        "description": "Query live multi-author edit ledger (.paper_viewer/<stem>.edits.json), run offline git blame per-author attribution, or clear attribution for a new review round.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "clear", "git_blame"]},
                "rel_path": {"type": "string"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
                "zh_path": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_diff_page_svg",
        "title": "Render Track-Changes Diff PDF Page SVG (App)",
        "description": "Render a 0-based page of the built Track-Changes Diff PDF as lossless vector SVG (with gzip/chunked fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page_idx": {"type": "integer", "minimum": 0},
                "chunk_idx": {"type": "integer", "minimum": 0},
                "chunk_id": {"type": "string"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
            },
            "required": ["page_idx"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_lan_room",
        "title": "Start/Stop One-Click LAN Collab Room (App)",
        "description": "Start, query, or stop a local LAN multi-user collaboration room (collab_server/server.mjs) for the active manuscript with auto-detected LAN IPv4 invite links.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "start", "stop", "open_browser", "rotate_tokens"]},
                "port": {"type": "integer", "minimum": 0, "maximum": 65535},
                "host": {"type": "string", "enum": ["0.0.0.0", "127.0.0.1"]},
                "url": {"type": "string"},
                "pdf_path": {"type": "string"},
                "file": {"type": "string"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_collab_proxy",
        "title": "HTTPS-Safe Collab Room Relay Proxy (App)",
        "description": "Relay strictly scoped Chengmen collab room API calls (/r/<id>/api/relay|draft|room|draft_preview) so HTTPS webviews avoid Mixed-Content blocks when joining LAN HTTP rooms.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "method": {"type": "string", "enum": ["GET", "POST"]},
                "token": {"type": "string"},
                "payload": {"type": "object"},
                "timeout": {"type": "number", "minimum": 2, "maximum": 120},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_get_state",
        "title": "Get Persisted Viewer State (App)",
        "description": "Read persisted viewer preferences and recently opened papers from plugin data storage.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_save_state",
        "title": "Save Persisted Viewer State (App)",
        "description": "Persist viewer UI preferences (zoom, split layout, filter/lock-bar toggles) to plugin data storage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ui_state": {"type": "object"},
                "last_pdf": {"type": "string"},
                "last_paper_dir": {"type": "string"},
                "last_zh": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
    {
        "name": "app_updater",
        "title": "Check, Configure, Apply, or Rollback Release Updates (App)",
        "description": "Inspect current Release version, check GitHub Releases manifest.json for updates, configure update policy/mirror/channel, atomically apply verified updates, or rollback to the previous backup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "check", "apply", "rollback", "set_config"],
                },
                "force": {"type": "boolean"},
                "auto_pip": {"type": "boolean"},
                "backup_id": {"type": "string"},
                "policy": {"type": "string", "enum": ["notify", "auto", "off"]},
                "channel": {"type": "string", "enum": ["stable", "beta"]},
                "mirror_url": {"type": "string"},
                "skipped_version": {"type": "string"},
                "check_interval_hours": {"type": "integer", "minimum": 1, "maximum": 168},
                "clear_host_reload_notice": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "_meta": _APP_ONLY_META,
    },
]


PUBLIC_NAMES = frozenset({"open_paper", "list_paper_locks", "sync_paper_companion"})
PUBLIC_TOOLS = [
    {k: v for k, v in tool.items() if k != "_meta"}
    for tool in TOOL_DEFINITIONS
    if tool["name"] in PUBLIC_NAMES
]

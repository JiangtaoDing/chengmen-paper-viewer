"""Chengmen Paper Viewer — MCP Server (JSON-RPC 2.0 over stdio).

Zero extra Python dependencies (Python 3.9+ stdlib + PyMuPDF via `paper_viewer.py`
and `paper_lock.py`). Implements MCP JSON-RPC 2.0 over line-delimited UTF-8 stdio.

All protocol messages go to stdout; all diagnostics go strictly to stderr.
"""
from __future__ import annotations

import argparse
import base64
from collections import OrderedDict
import concurrent.futures
import contextlib
import gzip
import hashlib
import http.client
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PLUGIN_ROOT = Path(__file__).resolve().parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import paper_lock  # noqa: E402
import paper_updater  # noqa: E402
import paper_viewer  # noqa: E402
import venue_refs  # noqa: E402

SERVER_NAME = "chengmen-paper-viewer"
SERVER_VERSION = paper_updater.get_local_version(PLUGIN_ROOT)
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

# Internal-only viewer HTML resource URI used strictly by the private
# `--host-mode app` stdio workers spawned by `sidecars/paper_viewer/server.mjs`
# and `collab_server/server.mjs`. Never advertised to external MCP hosts.
INTERNAL_VIEWER_RESOURCE_URI = "chengmen://viewer.html"
_INTERNAL_VIEWER_URIS = frozenset({
    INTERNAL_VIEWER_RESOURCE_URI,
    "ui://chengmen/viewer.html",  # legacy alias for zero-downtime hot-upgrade worker restarts
})
INTERNAL_HTML_MIME_TYPE = "text/html; charset=utf-8"

MAX_HTML_BYTES = 10 * 1024 * 1024  # 10 MiB internal viewer HTML cap
MAX_OPEN_PAPER_BYTES = 550 * 1024  # < 550 KiB wire-safe budget (even with \uXXXX ASCII escaping) under 1 MiB cap
MAX_PAGE_RESULT_BYTES = 750 * 1024  # < 750 KiB safety budget under 1 MiB MCP tool-result cap
MAX_ZH_INLINE_RESULT_BYTES = 600 * 1024  # Above this wire size, app_get_zh returns lossless json+gzip
SVG_CHUNK_B64_CHARS = 600 * 1024  # ~600 KiB per chunk (leaves generous JSON envelope headroom under 1 MiB)
MAX_SVG_GZ_CHUNKS = 32  # Up to ~19 MiB gzipped SVG lossless before PNG safety fallback
MAX_SVG_CHUNK_CACHE_ENTRIES = 16
MAX_RECENT_PAPERS = 20
MAX_UI_STATE_BYTES = 64 * 1024


def _json_wire_bytes(obj: Any) -> int:
    """Upper-bound serialized JSON size across both UTF-8 and ASCII-escaped transports."""
    utf8_len = len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    ascii_len = len(json.dumps(obj, ensure_ascii=True).encode("ascii"))
    return max(utf8_len, ascii_len)


def _log(msg: str) -> None:
    sys.stderr.write(f"[chengmen-mcp] {msg}\n")
    sys.stderr.flush()


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


# =====================================================================
# Persistent State Store (${PLUGIN_DATA}/state.json)
# =====================================================================

@contextlib.contextmanager
def _advisory_file_lock(lock_path: Path, timeout: float = 2.0, stale_sec: float = 15.0):
    """Cross-process exclusive lock file; raises TimeoutError rather than yielding unlocked."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.2, float(timeout))
    acquired = False
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.3f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                st1 = lock_path.stat()
                if (time.time() - st1.st_mtime) > stale_sec:
                    # Re-check mtime before unlinking to reduce TOCTOU races
                    st2 = lock_path.stat()
                    if st2.st_mtime == st1.st_mtime and (time.time() - st2.st_mtime) > stale_sec:
                        lock_path.unlink()
                        continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring lock file: {lock_path}")
            time.sleep(0.02)
        except OSError as exc:
            raise TimeoutError(f"Unable to acquire lock file {lock_path}: {exc}") from exc
    try:
        yield
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass


class StateStore:
    """Thread-safe, atomically persisted plugin state store."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.state_path = self.data_dir / "state.json"
        self.lock_path = self.data_dir / ".state.json.lock"
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def _file_lock(self, timeout: float = 2.0):
        """Cross-process exclusive lock guarding state.json read-modify-write."""
        with _advisory_file_lock(self.lock_path, timeout=timeout, stale_sec=10.0):
            yield

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "version": 1,
            "last_pdf": "",
            "last_paper_dir": "",
            "last_zh": "",
            "recent_papers": [],
            "project_last_paper": {},
            "project_roots": [],
            "ui_state": {},
        }

    def _load_unlocked(self, *, raise_on_io_error: bool = False) -> dict[str, Any]:
        base = self._default_state()
        if not self.state_path.exists():
            return base
        raw_text: str | None = None
        last_io_err: OSError | None = None
        for attempt in range(4):
            try:
                raw_text = self.state_path.read_text(encoding="utf-8-sig")
                last_io_err = None
                break
            except (PermissionError, OSError) as exc:
                last_io_err = exc
                if attempt < 3:
                    time.sleep(0.025 * (attempt + 1))
        if raw_text is None:
            if raise_on_io_error and last_io_err is not None:
                raise last_io_err
            _log(f"Failed to read state.json ({last_io_err}); falling back to defaults.")
            return base
        try:
            raw = json.loads(raw_text)
            if not isinstance(raw, dict):
                return base
            out = dict(base)
            for k in ("last_pdf", "last_paper_dir", "last_zh"):
                if isinstance(raw.get(k), str):
                    out[k] = raw[k]
            if isinstance(raw.get("recent_papers"), list):
                out["recent_papers"] = [
                    r for r in raw["recent_papers"] if isinstance(r, dict) and isinstance(r.get("pdf_path"), str)
                ][:MAX_RECENT_PAPERS]
            if isinstance(raw.get("project_last_paper"), dict):
                out["project_last_paper"] = {
                    str(k): dict(v)
                    for k, v in raw["project_last_paper"].items()
                    if isinstance(v, dict) and isinstance(v.get("pdf_path"), str)
                }
            if isinstance(raw.get("project_roots"), list):
                out["project_roots"] = [str(r) for r in raw["project_roots"] if isinstance(r, str) and r.strip()][:20]
            if isinstance(raw.get("ui_state"), dict):
                out["ui_state"] = dict(raw["ui_state"])
            return out
        except Exception as exc:
            _log(f"Failed to parse state.json ({exc}); falling back to defaults.")
            return base

    def load(self) -> dict[str, Any]:
        with self._lock:
            return self._load_unlocked(raise_on_io_error=False)

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, ensure_ascii=False, indent=2)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=self.data_dir,
                prefix=".state.",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = Path(tf.name)
                tf.write(payload)
                tf.flush()
                os.fsync(tf.fileno())
            last_err: OSError | None = None
            for attempt in range(8):
                try:
                    os.replace(tmp_path, self.state_path)
                    tmp_path = None
                    last_err = None
                    break
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.01 * (attempt + 1))
            if last_err is not None:
                raise last_err
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def record_open(
        self,
        pdf_path: Path,
        paper_dir: Path,
        zh_path: Path | None,
        title_zh: str = "",
        workspace_uris: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._file_lock():
            st = self._load_unlocked(raise_on_io_error=True)
            pdf_s = str(pdf_path.resolve())
            pdir_s = str(paper_dir.resolve())
            zh_s = str(zh_path.resolve()) if zh_path is not None else ""
            st["last_pdf"] = pdf_s
            st["last_paper_dir"] = pdir_s
            st["last_zh"] = zh_s

            entry = {
                "pdf_path": pdf_s,
                "file": pdf_path.name,
                "paper_dir": pdir_s,
                "zh_path": zh_s,
                "title_zh": title_zh,
                "opened_at": _now_str(),
            }
            recent = [r for r in st["recent_papers"] if r.get("pdf_path") != pdf_s]
            recent.insert(0, entry)
            st["recent_papers"] = recent[:MAX_RECENT_PAPERS]

            # Persist per-project last opened paper so switching workspaces restores each project's own manuscript
            try:
                collab = paper_viewer._require_collab()
                ws_paths = [p for p in (collab.uri_to_local_path(u) for u in (workspace_uris or [])) if p is not None]
                sr_paths = [p for p in (collab.uri_to_local_path(r) for r in (st.get("project_roots") or [])) if p is not None]
                proj_root = collab.infer_project_root_for_pdf(pdf_path, workspace_paths=ws_paths, scan_roots=sr_paths)
                proj_key = collab.norm_path_key(proj_root)
                plp = dict(st.get("project_last_paper") or {})
                plp[proj_key] = {**entry, "project_root": str(proj_root)}
                st["project_last_paper"] = plp
            except Exception:
                pass

            self._write_unlocked(st)
            return st

    def update_project_roots(self, *, add_root: str | None = None, remove_root: str | None = None) -> dict[str, Any]:
        with self._lock, self._file_lock():
            st = self._load_unlocked(raise_on_io_error=True)
            collab = paper_viewer._require_collab()
            roots = list(st.get("project_roots") or [])
            if add_root:
                rp = collab.uri_to_local_path(add_root)
                if rp is None or not rp.is_dir():
                    raise FileNotFoundError(f"Project root directory not found: {add_root}")
                rk = collab.norm_path_key(rp)
                if all(collab.norm_path_key(x) != rk for x in roots):
                    roots.append(str(rp))
            if remove_root:
                rk = collab.norm_path_key(remove_root)
                roots = [x for x in roots if collab.norm_path_key(x) != rk]
            st["project_roots"] = roots[:20]
            self._write_unlocked(st)
            return st

    def save_partial(
        self,
        *,
        ui_state: dict[str, Any] | None = None,
        last_pdf: str | None = None,
        last_paper_dir: str | None = None,
        last_zh: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._file_lock():
            st = self._load_unlocked(raise_on_io_error=True)
            if ui_state is not None:
                if not isinstance(ui_state, dict):
                    raise ValueError("'ui_state' must be a JSON object.")
                merged = dict(st.get("ui_state") or {})
                merged.update(ui_state)
                if len(json.dumps(merged, ensure_ascii=False).encode("utf-8")) > MAX_UI_STATE_BYTES:
                    raise ValueError(f"'ui_state' exceeds maximum size of {MAX_UI_STATE_BYTES} bytes.")
                st["ui_state"] = merged
            if last_pdf is not None:
                if not isinstance(last_pdf, str):
                    raise ValueError("'last_pdf' must be a string.")
                st["last_pdf"] = last_pdf
            if last_paper_dir is not None:
                if not isinstance(last_paper_dir, str):
                    raise ValueError("'last_paper_dir' must be a string.")
                st["last_paper_dir"] = last_paper_dir
            if last_zh is not None:
                if not isinstance(last_zh, str):
                    raise ValueError("'last_zh' must be a string.")
                st["last_zh"] = last_zh
            self._write_unlocked(st)
            return st


# =====================================================================
# MCP Tool Schemas
# =====================================================================

_APP_ONLY_META = {"ui": {"visibility": ["app"]}}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "open_paper",
        "title": "Chengmen Paper Viewer",
        "description": (
            "Open or navigate a compiled English LaTeX PDF alongside its synchronized Chinese "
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
                    "description": "Optional: start or reuse a local loopback web viewer (http://127.0.0.1:<port>) for non-UI hosts such as Codex CLI or Claude Code and return its URL.",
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
            "Re-validate Chinese companion JSON (`*_zh.json`) alignment against both the compiled PDF "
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

_KNOWN_TOOL_NAMES = frozenset(t["name"] for t in TOOL_DEFINITIONS)


_VALID_HOST_MODES = frozenset({"auto", "app", "agent"})
# Public MCP tools exposed to all external MCP hosts (Antigravity, Codex, Claude Code).
# Internal `app_*` tools are only callable when explicitly launched with `--host-mode app`
# by the native Sidecar or Collab Server.
_PUBLIC_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {k: v for k, v in t.items() if k != "_meta"}
    for t in TOOL_DEFINITIONS
    if not t["name"].startswith("app_")
]


# =====================================================================
# MCP Server Core
# =====================================================================

class ChengmenMcpServer:
    """Stateless-per-call MCP JSON-RPC 2.0 server backed by paper_viewer & paper_lock."""

    def __init__(self, data_dir: Path, *, host_mode: str = "auto") -> None:
        self.data_dir = Path(data_dir).resolve()
        self.store = StateStore(self.data_dir)
        self.updater = paper_updater.PaperUpdater(plugin_root=PLUGIN_ROOT, data_dir=self.data_dir)
        self._svg_chunk_lock = threading.RLock()
        self._svg_chunk_cache: OrderedDict[str, tuple[str, str, float]] = OrderedDict()
        self._stdout_lock = threading.Lock()
        self._browser_lock = threading.Lock()
        self._browser_procs: list[subprocess.Popen] = []
        mode = str(host_mode or "auto").strip().lower()
        if mode not in _VALID_HOST_MODES:
            mode = "auto"
        # External MCP hosts (default 'auto' or 'agent') always run in clean agent mode
        # without inline MCP App UI metadata or resources. Only internal UI backends
        # (Sidecar / Collab Server) pass explicit '--host-mode app'.
        self._effective_host_mode = "app" if mode == "app" else "agent"

    # ---- Path & companion resolution helpers ----

    def _safe_file_in_dir(self, paper_dir: Path, filename: str) -> Path:
        if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
            raise ValueError(f"Invalid PDF filename: {filename!r}")
        pdir = paper_dir.resolve()
        if not pdir.is_dir():
            raise FileNotFoundError(f"Paper directory not found: {pdir}")
        pdfs = paper_viewer.list_pdfs_in(pdir)
        by_name = {p.name: p for p in pdfs}
        if filename in by_name:
            return by_name[filename]
        # Case-insensitive fallback on Windows / mixed case
        low = filename.lower()
        for p in pdfs:
            if p.name.lower() == low:
                return p
        raise FileNotFoundError(f"PDF '{filename}' not found in {pdir}")

    def _resolve_target(
        self,
        args: dict[str, Any],
        *,
        allow_empty: bool = False,
    ) -> tuple[Path | None, Path | None, Path | None]:
        """Resolve `(pdf_path, paper_dir, explicit_zh)` from tool args + persisted state."""
        state = self.store.load()
        raw_pdf = str(args.get("pdf_path") or "").strip()
        raw_dir = str(args.get("paper_dir") or "").strip()
        raw_file = str(args.get("file") or "").strip()
        raw_zh = str(args.get("zh_path") or "").strip()

        paper_dir: Path | None = None
        if raw_dir:
            pdir = Path(raw_dir).expanduser().resolve()
            if not pdir.is_dir():
                raise FileNotFoundError(f"Paper directory not found: {pdir}")
            paper_dir = pdir

        pdf_path: Path | None = None
        matched_zh: str = ""
        if raw_pdf:
            cand = Path(raw_pdf).expanduser()
            if not cand.is_absolute():
                if paper_dir is not None:
                    cand_res = (paper_dir / cand).resolve()
                    if paper_dir != cand_res.parent and paper_dir not in cand_res.parents:
                        raise ValueError("pdf_path escapes the specified paper_dir.")
                    cand = cand_res
                elif cand.exists():
                    cand = cand.resolve()
                elif state.get("last_paper_dir") and Path(state["last_paper_dir"]).is_dir():
                    cand = (Path(state["last_paper_dir"]) / cand).resolve()
                else:
                    cand = cand.resolve()
            else:
                cand = cand.resolve()

            # Allow passing a directory via pdf_path gracefully (e.g., from quick picker)
            if cand.is_dir():
                paper_dir = cand
                pdfs = paper_viewer.list_pdfs_in(paper_dir)
                if not pdfs:
                    raise FileNotFoundError(f"No PDF files found in directory: {paper_dir}")
                pdf_path = pdfs[0]
            else:
                if not cand.is_file():
                    raise FileNotFoundError(f"PDF file not found: {cand}")
                if cand.suffix.lower() != ".pdf":
                    raise ValueError(f"Target file is not a PDF: {cand.name}")
                pdf_path = cand
                if paper_dir is None:
                    paper_dir = pdf_path.parent
        elif raw_file:
            if paper_dir is None:
                if state.get("last_paper_dir") and Path(state["last_paper_dir"]).is_dir():
                    paper_dir = Path(state["last_paper_dir"]).resolve()
                elif state.get("last_pdf") and Path(state["last_pdf"]).parent.is_dir():
                    paper_dir = Path(state["last_pdf"]).resolve().parent
                else:
                    raise FileNotFoundError("No active paper directory; specify 'pdf_path' or 'paper_dir'.")
            pdf_path = self._safe_file_in_dir(paper_dir, raw_file)
        elif paper_dir is not None:
            pdfs = paper_viewer.list_pdfs_in(paper_dir)
            if not pdfs:
                raise FileNotFoundError(f"No PDF files found in directory: {paper_dir}")
            last_pdf_s = state.get("last_pdf") or ""
            matched_last = next((p for p in pdfs if str(p.resolve()) == last_pdf_s), None)
            pdf_path = matched_last or pdfs[0]
        else:
            # Empty args `{}`: if workspace_uris is provided, resolve THIS workspace's own paper first
            # so opening the Sidecar in Project B never hijacks or copies Project A's paper.
            ws_uris = args.get("workspace_uris") if isinstance(args.get("workspace_uris"), list) else None
            if ws_uris:
                try:
                    collab = paper_viewer._require_collab()
                    plp = state.get("project_last_paper") if isinstance(state.get("project_last_paper"), dict) else {}
                    for u in ws_uris:
                        ws_p = collab.uri_to_local_path(str(u))
                        if ws_p is None or not ws_p.is_dir():
                            continue
                        wk = collab.norm_path_key(ws_p)
                        rem = plp.get(wk)
                        rem_pdf = rem.get("pdf_path") if isinstance(rem, dict) else (rem if isinstance(rem, str) else "")
                        if rem_pdf:
                            rem_p = Path(str(rem_pdf))
                            if rem_p.is_file():
                                pdf_path = rem_p.resolve()
                                paper_dir = pdf_path.parent
                                if isinstance(rem, dict) and rem.get("zh_path"):
                                    matched_zh = str(rem.get("zh_path") or "").strip()
                                break
                    if pdf_path is None:
                        cat = paper_viewer.list_projects_for(
                            workspace_uris=ws_uris,
                            recent_papers=state.get("recent_papers") or [],
                            project_last_paper=plp,
                            scan_roots=state.get("project_roots") or [],
                        )
                        rec = cat.get("recommended_paper") if isinstance(cat, dict) else None
                        if isinstance(rec, dict) and rec.get("pdf_path"):
                            rp = Path(str(rec["pdf_path"]))
                            if rp.is_file():
                                pdf_path = rp.resolve()
                                paper_dir = pdf_path.parent
                                if rec.get("zh_path"):
                                    matched_zh = str(rec.get("zh_path") or "").strip()
                except Exception:
                    pass
            # Fallback to persisted global last_pdf or last_paper_dir
            last_pdf_s = state.get("last_pdf") or ""
            if pdf_path is None and last_pdf_s:
                lp = Path(last_pdf_s)
                if lp.is_file():
                    pdf_path = lp.resolve()
                    last_dir_s = state.get("last_paper_dir") or ""
                    if last_dir_s and Path(last_dir_s).is_dir() and (
                        Path(last_dir_s).resolve() == pdf_path.parent
                        or Path(last_dir_s).resolve() in pdf_path.parents
                    ):
                        paper_dir = Path(last_dir_s).resolve()
                    else:
                        paper_dir = pdf_path.parent
            if pdf_path is None and state.get("last_paper_dir"):
                ld = Path(state["last_paper_dir"])
                if ld.is_dir():
                    pdfs = paper_viewer.list_pdfs_in(ld)
                    if pdfs:
                        paper_dir = ld.resolve()
                        pdf_path = pdfs[0]

        if pdf_path is None:
            if allow_empty:
                return None, None, None
            raise FileNotFoundError("No active paper found. Pass 'pdf_path' or 'paper_dir' first.")

        if paper_dir is None:
            paper_dir = pdf_path.parent

        explicit_zh: Path | None = None
        if raw_zh:
            zh_cand = Path(raw_zh).expanduser()
            if not zh_cand.is_absolute():
                zh_cand = (pdf_path.parent / zh_cand).resolve()
            else:
                zh_cand = zh_cand.resolve()
            explicit_zh = zh_cand
        elif matched_zh:
            zh_ws = Path(matched_zh)
            if zh_ws.is_file():
                explicit_zh = zh_ws.resolve()
        elif state.get("last_zh") and state.get("last_pdf") == str(pdf_path.resolve()):
            zh_prev = Path(state["last_zh"])
            if zh_prev.is_file():
                explicit_zh = zh_prev.resolve()

        return pdf_path, paper_dir, explicit_zh

    @staticmethod
    def _tool_ok(text: str, structured: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
            "isError": False,
        }

    @staticmethod
    def _tool_err(message: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": f"Error: {message}"}],
            "structuredContent": {"error": message},
            "isError": True,
        }

    @staticmethod
    def _read_ui_html() -> str:
        override = os.environ.get("CHENGMEN_APP_HTML", "").strip()
        if override:
            ov_path = Path(override).expanduser()
            if ov_path.is_file():
                html = ov_path.read_text(encoding="utf-8-sig")
                if not html.strip():
                    raise RuntimeError(f"CHENGMEN_APP_HTML file is empty: {ov_path}")
                if len(html.encode("utf-8")) >= MAX_HTML_BYTES:
                    raise RuntimeError(f"CHENGMEN_APP_HTML exceeds {MAX_HTML_BYTES} bytes limit.")
                return html

        bridge_js = ""
        bridge_override = os.environ.get("CHENGMEN_BRIDGE_JS_PATH", "").strip()
        if bridge_override:
            bridge_file = Path(bridge_override).expanduser()
            if bridge_file.is_file():
                bridge_js = bridge_file.read_text(encoding="utf-8")
            else:
                _log(f"Warning: {bridge_file} not found; rendering viewer HTML without bridge.")
        else:
            _log("Warning: CHENGMEN_BRIDGE_JS_PATH unset; rendering viewer HTML without bridge.")

        html = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js=bridge_js)
        encoded_len = len(html.encode("utf-8"))
        if encoded_len == 0 or encoded_len >= MAX_HTML_BYTES:
            raise RuntimeError(f"Generated viewer HTML size invalid: {encoded_len} bytes.")
        return html

    # ---- Tool implementations ----

    def _ensure_browser_viewer(
        self,
        pdf_path: Path,
        paper_dir: Path,
        explicit_zh: Path | None,
    ) -> dict[str, Any]:
        """Start or reuse a detached local loopback paper_viewer.py server for CLI/agent hosts."""
        reg_path = self.data_dir / "browser_viewers.json"
        pdf_res = str(pdf_path.resolve())
        zh_res = str(explicit_zh.resolve()) if explicit_zh is not None else ""
        key = f"{pdf_res}|{zh_res}"

        def _probe(port: int) -> bool:
            # Direct loopback HTTPConnection bypasses HTTP_PROXY / WinINET system proxies
            path_q = f"/api/meta?file={urllib.parse.quote(pdf_path.name)}"
            conn: http.client.HTTPConnection | None = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.6)
                conn.request("GET", path_q, headers={"Accept": "application/json", "Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                if resp.status != 200:
                    resp.read()
                    return False
                data = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
                if not isinstance(data, dict):
                    return False
                meta_pdf = str(data.get("pdf_path") or "")
                if meta_pdf and Path(meta_pdf).resolve() == pdf_path.resolve():
                    return True
                return str(data.get("file") or "") == pdf_path.name
            except Exception:
                return False
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        reg_lock_path = self.data_dir / ".browser_viewers.json.lock"
        with self._browser_lock, _advisory_file_lock(reg_lock_path, timeout=10.0, stale_sec=30.0):
            registry: dict[str, Any] = {}
            if reg_path.is_file():
                try:
                    raw = json.loads(reg_path.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        registry = raw
                except Exception:
                    registry = {}

            existing = registry.get(key)
            if isinstance(existing, dict):
                ex_port = existing.get("port")
                if isinstance(ex_port, int) and 1024 <= ex_port <= 65535 and _probe(ex_port):
                    return {
                        "url": f"http://127.0.0.1:{ex_port}",
                        "port": ex_port,
                        "pid": existing.get("pid"),
                        "reused": True,
                    }

            last_err = "failed to start local browser viewer"
            for _attempt in range(3):
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = int(sock.getsockname()[1])

                cmd = [
                    sys.executable,
                    "-B",
                    str(PLUGIN_ROOT / "paper_viewer.py"),
                    "--pdf",
                    str(pdf_path.resolve()),
                    "--port",
                    str(port),
                ]
                if explicit_zh is not None and explicit_zh.is_file():
                    cmd.extend(["--zh", str(explicit_zh.resolve())])

                child_env = dict(os.environ)
                child_env["PLUGIN_DATA"] = str(self.data_dir)
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(PLUGIN_ROOT),
                    "env": child_env,
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                    "close_fds": True,
                }
                if os.name == "nt":
                    popen_kwargs["creationflags"] = (
                        getattr(subprocess, "DETACHED_PROCESS", 0)
                        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    )
                else:
                    popen_kwargs["start_new_session"] = True

                proc = subprocess.Popen(cmd, **popen_kwargs)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        last_err = f"paper_viewer.py exited with code {proc.returncode}"
                        break
                    if _probe(port):
                        self._browser_procs = [p for p in self._browser_procs if p.poll() is None][-7:]
                        self._browser_procs.append(proc)
                        registry.pop(key, None)
                        registry[key] = {
                            "port": port,
                            "pid": proc.pid,
                            "pdf_path": pdf_res,
                            "paper_dir": str(paper_dir.resolve()),
                            "zh_path": zh_res,
                            "started_at": _now_str(),
                        }
                        if len(registry) > 8:
                            for old_k in list(registry.keys())[:-8]:
                                registry.pop(old_k, None)
                        try:
                            self.data_dir.mkdir(parents=True, exist_ok=True)
                            paper_updater._atomic_write_json(reg_path, registry)
                        except OSError:
                            pass
                        return {
                            "url": f"http://127.0.0.1:{port}",
                            "port": port,
                            "pid": proc.pid,
                            "reused": False,
                        }
                    time.sleep(0.12)
                if proc.poll() is None:
                    last_err = f"paper_viewer.py on port {port} did not become ready within 5s"
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
            raise RuntimeError(f"Could not launch local browser viewer: {last_err}")

    def _build_open_result(self, args: dict[str, Any], *, allow_empty: bool) -> dict[str, Any]:
        pdf_path, paper_dir, explicit_zh = self._resolve_target(args, allow_empty=allow_empty)
        if pdf_path is None or paper_dir is None:
            st = self.store.load()
            structured = {
                "has_paper": False,
                "recent_papers": st["recent_papers"],
                "ui_state": st["ui_state"],
                "note": "No paper is currently open. Select a recent paper or enter a local PDF path or folder.",
            }
            return self._tool_ok(
                "Chengmen Paper Viewer opened with no active paper. Choose a recent paper or pass pdf_path/paper_dir.",
                structured,
            )

        zh_default = pdf_path.name if explicit_zh is not None else None
        meta = paper_viewer.get_meta_for(
            pdf_path, paper_dir=paper_dir, explicit_zh=explicit_zh, default_file=zh_default
        )
        zh = paper_viewer.get_zh_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default)

        resolved_zh = paper_viewer.resolve_zh_path_for(
            pdf_path, explicit_zh=explicit_zh, default_file=zh_default
        )
        ws_uris_arg = args.get("workspace_uris") if isinstance(args.get("workspace_uris"), list) else None
        has_explicit_target = bool(
            str(args.get("pdf_path") or "").strip()
            or str(args.get("paper_dir") or "").strip()
            or str(args.get("file") or "").strip()
            or str(args.get("zh_path") or "").strip()
            or args.get("jump_id") is not None
            or args.get("page") is not None
        )
        cur_state = self.store.load()
        if has_explicit_target or not cur_state.get("last_pdf"):
            st = self.store.record_open(
                pdf_path=pdf_path,
                paper_dir=paper_dir,
                zh_path=explicit_zh,
                title_zh=str(zh.get("title_zh") or ""),
                workspace_uris=ws_uris_arg,
            )
        else:
            st = cur_state
        active_proj_root = ""
        active_proj_name = ""
        try:
            collab = paper_viewer._require_collab()
            ws_paths = [p for p in (collab.uri_to_local_path(u) for u in (ws_uris_arg or [])) if p is not None]
            sr_paths = [p for p in (collab.uri_to_local_path(r) for r in (st.get("project_roots") or [])) if p is not None]
            pr = collab.infer_project_root_for_pdf(pdf_path, workspace_paths=ws_paths, scan_roots=sr_paths)
            active_proj_root = str(pr)
            active_proj_name = pr.name or str(pr)
        except Exception:
            pass

        jump_id = str(args.get("jump_id") or "").strip() or None
        page_arg = args.get("page")
        jump_page: int | None = None
        if page_arg is not None:
            if isinstance(page_arg, bool) or not isinstance(page_arg, int) or page_arg < 1:
                raise ValueError("'page' must be a positive 1-based integer.")
            jump_page = page_arg

        structured: dict[str, Any] = {
            "has_paper": True,
            "pdf_path": str(pdf_path.resolve()),
            "paper_dir": str(paper_dir.resolve()),
            "zh_path": str(resolved_zh.resolve()) if resolved_zh is not None else "",
            "explicit_zh_path": str(explicit_zh.resolve()) if explicit_zh is not None else "",
            "file": pdf_path.name,
            "meta": meta,
            "zh": zh,
            "zh_deferred": False,
            "meta_deferred": False,
            "jump_id": jump_id,
            "page": jump_page,
            "recent_papers": st["recent_papers"],
            "active_project_root": active_proj_root,
            "active_project_name": active_proj_name,
            "ui_state": st["ui_state"],
        }

        browser_info: dict[str, Any] | None = None
        if bool(args.get("open_browser")):
            browser_info = self._ensure_browser_viewer(pdf_path, paper_dir, explicit_zh)
            structured["browser_url"] = browser_info["url"]
            structured["browser_port"] = browser_info["port"]
            structured["browser_reused"] = bool(browser_info.get("reused"))

        page_cnt = meta.get("page_count") or len(meta.get("pages") or [])
        locked_cnt = len(zh.get("locked_ids") or zh.get("locks") or [])
        item_cnt = len(zh.get("items") or [])
        summary_parts = [
            f"Opened {pdf_path.name} ({page_cnt} pages)",
            f"companion: {'loaded (' + str(item_cnt) + ' items)' if zh.get('available') else 'unavailable'}",
            f"locks: {locked_cnt} ({zh.get('lock_mode') or zh.get('mode') or 'deny'})",
        ]
        if browser_info is not None:
            summary_parts.append(f"browser_url={browser_info['url']}")
        if jump_id:
            summary_parts.append(f"jump_id={jump_id}")
        if jump_page is not None:
            summary_parts.append(f"page={jump_page}")
        summary = " | ".join(summary_parts)

        # Enforce strict wire-safe budget so trajectory CallToolResult never hits the 1 MiB host cap
        result = self._tool_ok(summary, structured)
        if _json_wire_bytes(result) > MAX_OPEN_PAPER_BYTES:
            structured["zh_deferred"] = True
            structured["zh"] = {
                "available": bool(zh.get("available")),
                "file": zh.get("file", pdf_path.name),
                "title_zh": zh.get("title_zh", ""),
                "item_count": item_cnt,
                "lock_mode": zh.get("lock_mode") or zh.get("mode") or "deny",
                "locked_ids": zh.get("locked_ids") or [],
                "tex": zh.get("tex", ""),
                "tex_path": zh.get("tex_path", ""),
                "tex_uri": zh.get("tex_uri", ""),
                "mtime": zh.get("mtime", 0),
                "pdf_mtime": zh.get("pdf_mtime", 0),
                "locks_mtime": zh.get("locks_mtime", 0),
            }
            result = self._tool_ok(summary, structured)

        if _json_wire_bytes(result) > MAX_OPEN_PAPER_BYTES:
            structured["meta_deferred"] = True
            structured["meta"] = {
                "file": meta.get("file", pdf_path.name),
                "pdf_path": str(pdf_path.resolve()),
                "paper_dir": str(paper_dir.resolve()),
                "files": meta.get("files") or [pdf_path.name],
                "page_count": page_cnt,
                "pages": meta.get("pages") or [],
                "mtime": meta.get("mtime", 0),
                "mtime_str": meta.get("mtime_str", ""),
                "tex_path": meta.get("tex_path", ""),
                "tex_uri": meta.get("tex_uri", ""),
                "tex_mtime": meta.get("tex_mtime", 0),
            }
            result = self._tool_ok(summary, structured)

        if _json_wire_bytes(result) > MAX_OPEN_PAPER_BYTES:
            structured["recent_papers"] = st["recent_papers"][:5]
            result = self._tool_ok(summary, structured)

        return result

    def _tool_open_paper(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._build_open_result(args, allow_empty=True)

    def _tool_app_select_paper(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._build_open_result(args, allow_empty=False)

    def _tool_app_list_projects(self, args: dict[str, Any]) -> dict[str, Any]:
        add_r = str(args.get("add_root") or "").strip() or None
        rem_r = str(args.get("remove_root") or "").strip() or None
        st = self.store.update_project_roots(add_root=add_r, remove_root=rem_r) if (add_r or rem_r) else self.store.load()
        ws_uris = args.get("workspace_uris") if isinstance(args.get("workspace_uris"), list) else None
        cur_pdf = str(args.get("current_pdf") or st.get("last_pdf") or "").strip() or None
        catalog = paper_viewer.list_projects_for(
            workspace_uris=ws_uris,
            recent_papers=st.get("recent_papers") or [],
            project_last_paper=st.get("project_last_paper") or {},
            scan_roots=st.get("project_roots") or [],
            current_pdf=cur_pdf,
            include_all_pdfs=bool(args.get("include_all_pdfs")),
        )
        return self._tool_ok(
            f"Listed {len(catalog.get('projects') or [])} research projects",
            catalog,
        )

    def _tool_list_paper_locks(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_pdf = str(args.get("pdf_path") or "").strip()
        tex_target: Path | None = None
        if raw_pdf and Path(raw_pdf).expanduser().suffix.lower() == ".tex":
            cand = Path(raw_pdf).expanduser()
            if not cand.is_absolute() and not cand.exists():
                st = self.store.load()
                base_dirs: list[Path] = []
                if st.get("last_paper_dir"):
                    base_dirs.append(Path(st["last_paper_dir"]))
                if st.get("last_pdf"):
                    base_dirs.append(Path(st["last_pdf"]).parent)
                for bd in base_dirs:
                    if bd.is_dir():
                        try_p = (bd / cand).resolve()
                        if try_p.exists():
                            cand = try_p
                            break
            target = cand.resolve()
            if not target.exists():
                raise FileNotFoundError(f"TeX file not found: {target}")
            tex_target = target
            pdf_path = target.with_suffix(".pdf")
        else:
            pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
            assert pdf_path is not None

        warnings: list[str] = []
        corrupted = False
        primary_lp = paper_lock.lock_path_for(pdf_path)
        if primary_lp.is_file():
            try:
                paper_lock.load_locks(primary_lp, strict=True)
            except ValueError as exc:
                corrupted = True
                warnings.append(str(exc))

        ldata = paper_lock.get_locks_for_pdf(pdf_path)
        merged_locks: dict[str, Any] = dict(ldata.get("locks") or {})
        lock_paths_checked: list[str] = [str(primary_lp)] if primary_lp.is_file() else []
        seen_lps: set[str] = {os.path.normcase(str(primary_lp.resolve()))} if primary_lp.is_file() else set()

        if tex_target is not None:
            st = self.store.load()
            ws_paths = [p for p in (st.get("last_paper_dir"),) if p]
            found_lps = paper_lock._find_lock_files_for_tex(
                tex_target,
                {"cwd": str(tex_target.parent), "workspacePaths": ws_paths},
            )
            adopted_primary = primary_lp.is_file()
            for cand_lp in found_lps:
                lp_key = os.path.normcase(str(cand_lp.resolve()))
                if lp_key in seen_lps:
                    continue
                seen_lps.add(lp_key)
                lock_paths_checked.append(str(cand_lp))
                try:
                    raw_lp = paper_lock.load_locks(cand_lp, strict=True)
                except ValueError as exc:
                    corrupted = True
                    warnings.append(str(exc))
                    continue
                root_tp = paper_lock._lock_root_tex_for(cand_lp, raw_lp)
                root_dir = cand_lp.parent.parent if cand_lp.parent.name == ".paper_viewer" else cand_lp.parent
                pdf_name = str(raw_lp.get("pdf") or "").strip()
                cand_pdf = (root_dir / pdf_name).resolve() if pdf_name else root_tp.with_suffix(".pdf")
                cand_ldata = paper_lock.get_locks_for_pdf(cand_pdf)
                cand_locks = cand_ldata.get("locks") or {}
                if not adopted_primary:
                    adopted_primary = True
                    pdf_path = cand_pdf
                    ldata = cand_ldata
                    merged_locks = dict(cand_locks)
                else:
                    for cid, entry in cand_locks.items():
                        if cid not in merged_locks:
                            merged_locks[cid] = entry

        locks_map = merged_locks
        lock_summaries = [
            {
                "id": cid,
                "section": entry.get("section", ""),
                "title": entry.get("title", ""),
                "kind": entry.get("kind", "prose"),
                "tex_rel": entry.get("tex_rel", ldata.get("tex", "")),
                "tex_start_line": entry.get("tex_start_line"),
                "tex_end_line": entry.get("tex_end_line"),
                "locked_at": entry.get("locked_at", ""),
            }
            for cid, entry in sorted(locks_map.items())
            if isinstance(entry, dict)
        ]
        structured = {
            "pdf_path": str(pdf_path.resolve()),
            "file": pdf_path.name,
            "tex": ldata.get("tex", ""),
            "tex_path": ldata.get("tex_path") or str(paper_lock.tex_path_for(pdf_path)),
            "lock_path": ldata.get("lock_path", str(paper_lock.lock_path_for(pdf_path))),
            "lock_paths": lock_paths_checked,
            "mode": ldata.get("mode", "deny"),
            "locked_count": len(lock_summaries),
            "locked_ids": sorted(locks_map.keys()),
            "locks": lock_summaries,
            "corrupted": corrupted,
            "warnings": warnings,
        }
        if corrupted:
            warn_s = "; ".join(warnings[:3])
            text = (
                f"WARNING: Lock file corruption detected for {pdf_path.name} ({warn_s}). "
                f"Do not assume the manuscript is unlocked until repaired. "
                f"Valid locked regions found: {len(lock_summaries)}."
            )
        elif lock_summaries:
            ids_str = ", ".join(s["id"] for s in lock_summaries[:12])
            if len(lock_summaries) > 12:
                ids_str += f" (+{len(lock_summaries) - 12} more)"
            text = (
                f"{pdf_path.name}: {len(lock_summaries)} locked region(s) in '{structured['mode']}' mode "
                f"({ids_str}). Lock file: {structured['lock_path']}"
            )
        else:
            text = f"{pdf_path.name}: no locked regions (mode='{structured['mode']}')."
        return self._tool_ok(text, structured)

    def _tool_sync_paper_companion(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None

        zh_default = pdf_path.name if explicit_zh is not None else None
        zh_file = paper_viewer.resolve_zh_path_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default)
        zh_data = paper_viewer.get_zh_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default)
        items = zh_data.get("items") if isinstance(zh_data.get("items"), list) else []
        regions = zh_data.get("regions") if isinstance(zh_data.get("regions"), list) else []
        item_ids = [it["id"] for it in items if isinstance(it, dict) and isinstance(it.get("id"), str)]
        region_ids = {r.get("id") for r in regions if isinstance(r, dict) and r.get("id")}
        pdf_missing = [cid for cid in item_ids if cid not in region_ids]

        tex_hint = zh_data.get("tex_path") or zh_data.get("tex")
        base_dir = zh_file.parent if zh_file is not None else pdf_path.parent
        tp = paper_lock.tex_path_for(pdf_path, tex_hint=tex_hint, base_dir=base_dir)
        tex_exists = tp.is_file()

        tex_matched_count = 0
        tex_missing: list[str] = []
        tex_files_list: list[str] = []
        warnings: list[str] = list(zh_data.get("warnings") or [])
        if tex_exists:
            proj_files = (
                paper_lock.discover_tex_project_files(tp)
                if hasattr(paper_lock, "discover_tex_project_files")
                else [{"rel": tp.name, "path": tp, "is_root": True}]
            )
            tex_files_list = [str(pf["rel"]) for pf in proj_files]
            if items:
                if hasattr(paper_lock, "locate_project_tex_spans"):
                    spans = paper_lock.locate_project_tex_spans(tp, items)
                else:
                    tex_text = tp.read_text(encoding="utf-8-sig", errors="replace")
                    spans = paper_lock.locate_tex_spans(tex_text, items)
                tex_matched_count = sum(1 for cid in item_ids if cid in spans)
                tex_missing = [cid for cid in item_ids if cid not in spans]
        else:
            warnings.append(f"LaTeX source not found at {tp}")

        ldata = paper_lock.get_locks_for_pdf(pdf_path)
        structured = {
            "pdf_path": str(pdf_path.resolve()),
            "file": pdf_path.name,
            "zh_path": str(zh_file.resolve()) if zh_file is not None else "",
            "available": bool(zh_data.get("available")),
            "tex_path": str(tp.resolve()),
            "tex_exists": tex_exists,
            "tex_files": tex_files_list,
            "subfile_count": len(tex_files_list),
            "total_items": len(item_ids),
            "pdf_matched_count": len(item_ids) - len(pdf_missing),
            "pdf_missing_ids": pdf_missing,
            "tex_matched_count": tex_matched_count,
            "tex_missing_ids": tex_missing,
            "locked_count": len(ldata.get("locked_ids") or []),
            "lock_mode": ldata.get("mode", "deny"),
            "warnings": warnings,
            "error": zh_data.get("error") or "",
        }
        if not structured["available"]:
            msg = f"Companion JSON unavailable for {pdf_path.name}: {zh_data.get('error') or zh_data.get('note') or 'not found'}"
        else:
            sub_note = f", {len(tex_files_list)} .tex files" if len(tex_files_list) > 1 else ""
            msg = (
                f"Synced {pdf_path.name}: {structured['pdf_matched_count']}/{structured['total_items']} PDF anchors matched, "
                f"{structured['tex_matched_count']}/{structured['total_items']} LaTeX spans matched "
                f"(tex={'found' if tex_exists else 'missing'}{sub_note}, locks={structured['locked_count']})."
            )
        return self._tool_ok(msg, structured)

    def _tool_app_get_meta(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, paper_dir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None and paper_dir is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        meta = paper_viewer.get_meta_for(
            pdf_path, paper_dir=paper_dir, explicit_zh=explicit_zh, default_file=zh_default
        )
        return self._tool_ok(f"Meta for {pdf_path.name} ({meta.get('page_count', 0)} pages)", meta)

    def _tool_app_get_zh(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        zh = paper_viewer.get_zh_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default)
        summary = f"Companion for {pdf_path.name} (available={bool(zh.get('available'))}, items={len(zh.get('items') or [])})"
        res = self._tool_ok(summary, zh)
        if _json_wire_bytes(res) > MAX_ZH_INLINE_RESULT_BYTES:
            raw_bytes = json.dumps(zh, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            gz_b64 = base64.b64encode(gzip.compress(raw_bytes, compresslevel=6)).decode("ascii")
            compressed = {
                "encoding": "json+gzip",
                "zh_gz_b64": gz_b64,
                "available": bool(zh.get("available")),
                "file": pdf_path.name,
            }
            return self._tool_ok(f"{summary} [gzipped {len(gz_b64)} b64 chars]", compressed)
        return res

    def _tool_app_get_tex(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        tex_rel = str(args.get("tex_rel") or "").strip() or None
        tex = paper_viewer.get_tex_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default, tex_rel=tex_rel)
        summary = f"LaTeX source {tex.get('tex_rel', pdf_path.stem + '.tex')} (available={bool(tex.get('available'))}, lines={tex.get('line_count', 0)})"
        res = self._tool_ok(summary, tex)
        if _json_wire_bytes(res) > MAX_ZH_INLINE_RESULT_BYTES:
            raw_bytes = json.dumps(tex, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            gz_b64 = base64.b64encode(gzip.compress(raw_bytes, compresslevel=6)).decode("ascii")
            compressed = {
                "encoding": "json+gzip",
                "tex_gz_b64": gz_b64,
                "available": bool(tex.get("available")),
                "file": pdf_path.name,
            }
            return self._tool_ok(f"{summary} [gzipped {len(gz_b64)} b64 chars]", compressed)
        return res

    def _tool_app_save_tex(self, args: dict[str, Any]) -> dict[str, Any]:
        content = args.get("content")
        if not isinstance(content, str):
            raise ValueError("'content' must be a string.")
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        tex_rel = str(args.get("tex_rel") or "").strip() or None
        out = paper_viewer.save_tex_for(
            pdf_path,
            content,
            explicit_zh=explicit_zh,
            default_file=zh_default,
            expected_mtime=args.get("expected_mtime"),
            force=bool(args.get("force")),
            tex_rel=tex_rel,
        )
        msg = f"Saved {out.get('tex_rel') or out.get('tex', pdf_path.stem + '.tex')}" if out.get("ok") else f"Save conflict/failure: {out.get('error', '')}"
        return self._tool_ok(msg, out)

    def _tool_app_compile_tex(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        content = args.get("content")
        tex_rel = str(args.get("tex_rel") or "").strip() or None
        save_res: dict[str, Any] | None = None
        if content is not None:
            if not isinstance(content, str):
                raise ValueError("'content' must be a string or null.")
            save_res = paper_viewer.save_tex_for(
                pdf_path,
                content,
                explicit_zh=explicit_zh,
                default_file=zh_default,
                expected_mtime=args.get("expected_mtime"),
                force=bool(args.get("force")),
                tex_rel=tex_rel,
            )
            if not save_res.get("ok"):
                return self._tool_ok(f"Save conflict before compile: {save_res.get('error', '')}", save_res)
        engine = str(args.get("engine") or "auto")
        run_bibtex = args.get("run_bibtex", "auto")
        comp = paper_viewer.compile_tex_for(
            pdf_path,
            explicit_zh=explicit_zh,
            default_file=zh_default,
            engine=engine,
            run_bibtex=run_bibtex,
        )
        if save_res is not None:
            comp["saved"] = True
            comp["tex_mtime"] = save_res.get("mtime")
            comp["tex_mtime_str"] = save_res.get("mtime_str")
            comp["spans"] = save_res.get("spans", {})
            comp["item_files"] = save_res.get("item_files", {})
            comp["tex_files"] = save_res.get("tex_files", [])
        status_txt = "OK" if comp.get("ok") else f"FAILED ({comp.get('error', '')})"
        return self._tool_ok(f"Compile {pdf_path.name}: {status_txt}", comp)

    def _tool_app_list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        out = paper_viewer.list_project_files_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default)
        n_files = len(out.get("files") or [])
        sym = out.get("symbols") or {}
        summary = (
            f"Project files for {pdf_path.name}: {n_files} files "
            f"({len(sym.get('citations') or [])} cites, {len(sym.get('labels') or [])} labels)"
        )
        return self._tool_ok(summary, out)

    def _tool_app_manage_file(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        action = str(args.get("action") or "").strip()
        rel_path = str(args.get("rel_path") or "").strip()
        if not action or not rel_path:
            raise ValueError("'action' and 'rel_path' are required.")
        out = paper_viewer.manage_project_file_for(
            pdf_path,
            action=action,
            rel_path=rel_path,
            new_rel_path=args.get("new_rel_path"),
            content_b64=args.get("content_b64"),
            text_content=args.get("text_content"),
            overwrite=bool(args.get("overwrite")),
            explicit_zh=explicit_zh,
            default_file=zh_default,
        )
        return self._tool_ok(f"Project file {action}: {out.get('rel', rel_path)}", out)

    def _tool_app_synctex(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        direction = str(args.get("direction") or "forward").strip().lower()
        if direction == "inverse":
            page = int(args.get("page") or 1)
            x_pt = float(args.get("x") if args.get("x") is not None else 72.0)
            y_pt = float(args.get("y") if args.get("y") is not None else 100.0)
            out = paper_viewer.synctex_inverse_for(
                pdf_path,
                page,
                x_pt,
                y_pt,
                explicit_zh=explicit_zh,
                default_file=zh_default,
            )
            msg = f"SyncTeX inverse p.{page} -> {out.get('tex_rel', '')}:{out.get('line', '')}"
            return self._tool_ok(msg, out)
        if direction == "forward":
            tex_rel = str(args.get("tex_rel") or "").strip() or None
            line = int(args.get("line") or 1)
            col = int(args.get("col") or 1)
            out = paper_viewer.synctex_forward_for(
                pdf_path,
                tex_rel,
                line,
                col,
                explicit_zh=explicit_zh,
                default_file=zh_default,
            )
            msg = f"SyncTeX forward {out.get('tex_rel', '')}:{line} -> p.{out.get('page', '')}"
            return self._tool_ok(msg, out)
        raise ValueError(f"Unsupported synctex direction: {direction!r}")

    def _tool_app_git_sync(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        action = str(args.get("action") or "status").strip().lower()
        out = paper_viewer.git_sync_for(
            pdf_path,
            action=action,
            message=args.get("message"),
            explicit_zh=explicit_zh,
            default_file=zh_default,
        )
        msg = f"Git {action}: {'OK' if out.get('ok') else out.get('error', 'failed')}"
        return self._tool_ok(msg, out)

    def _tool_app_get_venue_refs(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        restrict = bool(args.get("_restrict_to_paper_dir"))
        out = venue_refs.get_venue_refs_for(pdf_path, restrict_to_paper_dir=restrict)
        st = out.get("stats") or {}
        msg = (
            f"Venue refs for {pdf_path.name}: {out.get('target_venue') or '(unset)'} "
            f"({st.get('total_local_pdf_count', 0)}/{st.get('min_ref_papers', 12)} PDFs)"
        )
        return self._tool_ok(msg, out)

    def _tool_app_save_venue_refs(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        restrict = bool(args.get("_restrict_to_paper_dir"))
        payload = {k: v for k, v in args.items() if k not in ("pdf_path", "file", "zh_path", "_restrict_to_paper_dir")}
        out = venue_refs.save_venue_refs_for(pdf_path, payload, restrict_to_paper_dir=restrict)
        st = out.get("stats") or {}
        msg = (
            f"Saved venue refs for {pdf_path.name}: {out.get('target_venue') or '(unset)'} "
            f"({st.get('registered_count', 0)} papers)"
        )
        return self._tool_ok(msg, out)

    def _tool_app_search_venue_refs(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        restrict = bool(args.get("_restrict_to_paper_dir"))
        out = venue_refs.search_venue_refs_for(
            pdf_path,
            target_venue=str(args.get("target_venue") or ""),
            domain_keywords=args.get("domain_keywords"),
            venue_type=str(args.get("venue_type") or ""),
            limit=int(args.get("limit") or 24),
            restrict_to_paper_dir=restrict,
        )
        msg = (
            f"Found {len(out.get('results') or [])} top-tier exemplars for "
            f"{out.get('target_venue', '')} ({out.get('tier_breakdown', {})})"
        )
        return self._tool_ok(msg, out)

    def _tool_app_download_venue_ref(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        restrict = bool(args.get("_restrict_to_paper_dir"))
        paper = args.get("paper")
        if not isinstance(paper, dict):
            raise ValueError("'paper' must be a JSON object.")
        out = venue_refs.download_venue_ref_for(pdf_path, paper, restrict_to_paper_dir=restrict)
        dl = out.get("downloaded") or {}
        msg = f"Downloaded {dl.get('local_path', '')} ({dl.get('size_kb', 0)} KB)"
        return self._tool_ok(msg, out)

    def _tool_app_comments(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        action = str(args.get("action") or "list").strip().lower()
        out = paper_viewer.manage_comments_for(
            pdf_path,
            action=action,
            thread_id=args.get("thread_id"),
            item_id=args.get("item_id"),
            tex_rel=args.get("tex_rel"),
            line_start=args.get("line_start"),
            line_end=args.get("line_end"),
            quote=args.get("quote"),
            author=args.get("author"),
            text=args.get("text"),
            include_resolved=bool(args.get("include_resolved")),
        )
        return self._tool_ok(
            f"Comments ({action}) for {pdf_path.name}: {out.get('open_count', 0)} open / {out.get('total_count', 0)} total",
            out,
        )

    def _tool_app_git_history(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        action = str(args.get("action") or "timeline").strip().lower()
        out = paper_viewer.git_history_for(
            pdf_path,
            action=action,
            rev=args.get("rev"),
            rev_a=args.get("rev_a"),
            rev_b=args.get("rev_b"),
            rel_path=args.get("rel_path"),
            limit=int(args.get("limit") or 25),
            force=bool(args.get("force")),
            explicit_zh=explicit_zh,
            default_file=zh_default,
        )
        return self._tool_ok(f"Git history ({action}) for {pdf_path.name}", out)

    def _tool_app_build_diff_pdf(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        out = paper_viewer.build_diff_pdf_for(
            pdf_path,
            rev_a=str(args.get("rev_a") or "HEAD~1"),
            rev_b=str(args.get("rev_b") or "WORKTREE"),
            engine=str(args.get("engine") or "auto"),
            multi_author=bool(args.get("multi_author")),
            explicit_zh=explicit_zh,
            default_file=zh_default,
        )
        status = f"OK ({out.get('page_count', 0)} pages)" if out.get("ok") else f"FAILED ({out.get('error', '')})"
        return self._tool_ok(f"Build Diff PDF {pdf_path.name}: {status}", out)

    def _tool_app_edits(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        zh_default = pdf_path.name if explicit_zh is not None else None
        action = str(args.get("action") or "get").strip().lower()
        out = paper_viewer.manage_edits_for(
            pdf_path,
            action=action,
            rel_path=args.get("rel_path"),
            explicit_zh=explicit_zh,
            default_file=zh_default,
        )
        return self._tool_ok(f"Author edits ({action}) for {pdf_path.name}", out)

    def _tool_app_get_diff_page_svg(self, args: dict[str, Any]) -> dict[str, Any]:
        page_idx = args.get("page_idx")
        if isinstance(page_idx, bool) or not isinstance(page_idx, int) or page_idx < 0:
            raise ValueError("'page_idx' must be a non-negative integer.")
        chunk_idx_raw = args.get("chunk_idx", 0)
        if isinstance(chunk_idx_raw, bool) or not isinstance(chunk_idx_raw, int) or chunk_idx_raw < 0:
            raise ValueError("'chunk_idx' must be a non-negative integer.")
        chunk_idx = int(chunk_idx_raw)
        req_chunk_id = str(args.get("chunk_id") or "").strip()
        if chunk_idx > 0 and req_chunk_id:
            cached = self._get_svg_chunk_payload(req_chunk_id)
            if cached is not None:
                gz_b64, cached_name, cached_mtime = cached
                return self._build_chunked_svg_response(
                    page_idx=page_idx,
                    chunk_idx=chunk_idx,
                    chunk_id=req_chunk_id,
                    gz_b64=gz_b64,
                    filename=cached_name,
                    mtime=cached_mtime,
                )
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        dp = paper_viewer._require_collab().diff_pdf_path_for(pdf_path)
        if not dp.is_file():
            raise FileNotFoundError("Diff PDF has not been built yet.")
        svg = paper_viewer.render_page_svg_for(dp, page_idx)
        svg_bytes = svg.encode("utf-8")
        mtime = dp.stat().st_mtime
        if chunk_idx == 0 and len(svg_bytes) <= MAX_PAGE_RESULT_BYTES:
            structured_t1 = {"page_idx": page_idx, "svg": svg, "encoding": "svg", "file": dp.name, "mtime": mtime}
            if _json_wire_bytes(structured_t1) <= MAX_PAGE_RESULT_BYTES:
                return self._tool_ok(
                    f"Rendered Diff SVG page {page_idx + 1}",
                    structured_t1,
                )
        gz_b64 = base64.b64encode(gzip.compress(svg_bytes, compresslevel=6)).decode("ascii")
        if chunk_idx == 0 and len(gz_b64) <= MAX_PAGE_RESULT_BYTES:
            structured_t2 = {"page_idx": page_idx, "svg_gz_b64": gz_b64, "encoding": "svg+gzip", "file": dp.name, "mtime": mtime}
            if _json_wire_bytes(structured_t2) <= MAX_PAGE_RESULT_BYTES:
                return self._tool_ok(
                    f"Rendered gzipped Diff SVG page {page_idx + 1}",
                    structured_t2,
                )
        chunk_size = max(1024, int(SVG_CHUNK_B64_CHARS))
        total_chunks = max(1, math.ceil(len(gz_b64) / chunk_size))
        if total_chunks <= MAX_SVG_GZ_CHUNKS:
            chunk_id = hashlib.blake2b(svg_bytes, digest_size=12).hexdigest()
            if chunk_idx > 0 and req_chunk_id and chunk_id != req_chunk_id:
                raise ValueError(
                    f"Diff SVG chunk cache expired after PDF recompile (expected {req_chunk_id}, got {chunk_id}); retry from chunk_idx=0."
                )
            self._store_svg_chunk_payload(chunk_id, gz_b64, dp.name, mtime)
            return self._build_chunked_svg_response(
                page_idx=page_idx,
                chunk_idx=chunk_idx,
                chunk_id=chunk_id,
                gz_b64=gz_b64,
                filename=dp.name,
                mtime=mtime,
            )
        if chunk_idx > 0:
            raise ValueError("Diff SVG chunk cache expired; retry from chunk_idx=0.")
        png_b64, used_zoom = self._render_capped_png_payload(dp, page_idx, zoom=2.0)
        return self._tool_ok(
            f"Rendered Diff PNG fallback page {page_idx + 1}",
            {"page_idx": page_idx, "png_b64": png_b64, "mime_type": "image/png", "encoding": "png_fallback", "zoom": used_zoom, "file": dp.name, "mtime": mtime},
        )

    def _render_capped_png_payload(self, pdf_path: Path, page_idx: int, zoom: float = 2.0) -> tuple[str, float]:
        """Render PNG base64 staying strictly within MAX_PAGE_RESULT_BYTES."""
        start_z = max(0.25, min(6.0, float(zoom)))
        candidates = [start_z]
        for z in (2.0, 1.75, 1.5, 1.25, 1.0, 0.75, 0.5, 0.35, 0.25):
            if z < start_z - 1e-6:
                candidates.append(z)
        last_b64 = ""
        last_z = candidates[-1]
        for z in candidates:
            png_b64 = paper_viewer.render_page_png_b64_for(pdf_path, page_idx, zoom=z)
            last_b64 = png_b64
            last_z = z
            if len(png_b64.encode("ascii")) <= MAX_PAGE_RESULT_BYTES:
                return png_b64, z
        return last_b64, last_z

    def _store_svg_chunk_payload(self, chunk_id: str, gz_b64: str, filename: str, mtime: float) -> None:
        with self._svg_chunk_lock:
            self._svg_chunk_cache[chunk_id] = (gz_b64, filename, mtime)
            self._svg_chunk_cache.move_to_end(chunk_id)
            while len(self._svg_chunk_cache) > MAX_SVG_CHUNK_CACHE_ENTRIES:
                self._svg_chunk_cache.popitem(last=False)

    def _get_svg_chunk_payload(self, chunk_id: str) -> tuple[str, str, float] | None:
        with self._svg_chunk_lock:
            entry = self._svg_chunk_cache.get(chunk_id)
            if entry is not None:
                self._svg_chunk_cache.move_to_end(chunk_id)
            return entry

    def _build_chunked_svg_response(
        self,
        *,
        page_idx: int,
        chunk_idx: int,
        chunk_id: str,
        gz_b64: str,
        filename: str,
        mtime: float,
    ) -> dict[str, Any]:
        chunk_size = max(1024, int(SVG_CHUNK_B64_CHARS))
        total_chunks = max(1, math.ceil(len(gz_b64) / chunk_size))
        if chunk_idx >= total_chunks:
            raise ValueError(f"'chunk_idx' {chunk_idx} out of range (total_chunks={total_chunks}).")
        start = chunk_idx * chunk_size
        end = min(len(gz_b64), start + chunk_size)
        chunk_str = gz_b64[start:end]
        structured = {
            "page_idx": page_idx,
            "encoding": "svg+gzip+chunked",
            "svg_gz_chunk": chunk_str,
            "chunk_idx": chunk_idx,
            "total_chunks": total_chunks,
            "chunk_id": chunk_id,
            "total_b64_len": len(gz_b64),
            "file": filename,
            "mtime": mtime,
        }
        return self._tool_ok(
            f"Rendered chunked gzipped SVG {chunk_idx + 1}/{total_chunks} for {filename} page {page_idx + 1} ({len(chunk_str)} b64 chars)",
            structured,
        )

    def _tool_app_get_page_svg(self, args: dict[str, Any]) -> dict[str, Any]:
        page_idx = args.get("page_idx")
        if isinstance(page_idx, bool) or not isinstance(page_idx, int) or page_idx < 0:
            raise ValueError("'page_idx' must be a non-negative integer.")
        chunk_idx_raw = args.get("chunk_idx", 0)
        if isinstance(chunk_idx_raw, bool) or not isinstance(chunk_idx_raw, int) or chunk_idx_raw < 0:
            raise ValueError("'chunk_idx' must be a non-negative integer.")
        chunk_idx = int(chunk_idx_raw)
        req_chunk_id = str(args.get("chunk_id") or "").strip()

        # Fast path for follow-up chunks (O(1) memory slice, zero re-render / re-gzip, atomic across recompiles)
        if chunk_idx > 0 and req_chunk_id:
            cached = self._get_svg_chunk_payload(req_chunk_id)
            if cached is not None:
                gz_b64, cached_name, cached_mtime = cached
                return self._build_chunked_svg_response(
                    page_idx=page_idx,
                    chunk_idx=chunk_idx,
                    chunk_id=req_chunk_id,
                    gz_b64=gz_b64,
                    filename=cached_name,
                    mtime=cached_mtime,
                )

        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        svg = paper_viewer.render_page_svg_for(pdf_path, page_idx)
        svg_bytes = svg.encode("utf-8")
        mtime = pdf_path.stat().st_mtime

        # Tier 1: Lossless raw SVG when safely under the 1 MiB MCP tool-result cap (wire-byte checked)
        if chunk_idx == 0 and len(svg_bytes) <= MAX_PAGE_RESULT_BYTES:
            structured = {
                "page_idx": page_idx,
                "svg": svg,
                "encoding": "svg",
                "file": pdf_path.name,
                "mtime": mtime,
            }
            if _json_wire_bytes(structured) <= MAX_PAGE_RESULT_BYTES:
                return self._tool_ok(f"Rendered SVG for {pdf_path.name} page {page_idx + 1} ({len(svg)} chars)", structured)

        # Tier 2: Lossless single-shot gzip-compressed SVG (typically 3x-10x smaller for vector text/tables)
        gz_b64 = base64.b64encode(gzip.compress(svg_bytes, compresslevel=6)).decode("ascii")
        if chunk_idx == 0 and len(gz_b64) <= MAX_PAGE_RESULT_BYTES:
            structured = {
                "page_idx": page_idx,
                "svg_gz_b64": gz_b64,
                "encoding": "svg+gzip",
                "file": pdf_path.name,
                "mtime": mtime,
            }
            if _json_wire_bytes(structured) <= MAX_PAGE_RESULT_BYTES:
                return self._tool_ok(
                    f"Rendered gzipped SVG for {pdf_path.name} page {page_idx + 1} ({len(gz_b64)} b64 chars)",
                    structured,
                )

        # Tier 3: Lossless chunked gzip-compressed SVG (preserves 100% vector text/tables + full-res embedded textures)
        chunk_size = max(1024, int(SVG_CHUNK_B64_CHARS))
        total_chunks = max(1, math.ceil(len(gz_b64) / chunk_size))
        if total_chunks <= MAX_SVG_GZ_CHUNKS:
            chunk_id = hashlib.blake2b(svg_bytes, digest_size=12).hexdigest()
            if chunk_idx > 0 and req_chunk_id and chunk_id != req_chunk_id:
                raise ValueError(
                    f"SVG chunk cache expired after PDF recompile (expected {req_chunk_id}, got {chunk_id}); retry from chunk_idx=0."
                )
            self._store_svg_chunk_payload(chunk_id, gz_b64, pdf_path.name, mtime)
            return self._build_chunked_svg_response(
                page_idx=page_idx,
                chunk_idx=chunk_idx,
                chunk_id=chunk_id,
                gz_b64=gz_b64,
                filename=pdf_path.name,
                mtime=mtime,
            )

        if chunk_idx > 0:
            raise ValueError("SVG chunk cache expired; retry from chunk_idx=0.")

        # Tier 4: Safety fallback to crisp Retina PNG only if even chunked gzipped SVG exceeds MAX_SVG_GZ_CHUNKS
        png_b64, used_zoom = self._render_capped_png_payload(pdf_path, page_idx, zoom=2.0)
        structured = {
            "page_idx": page_idx,
            "png_b64": png_b64,
            "mime_type": "image/png",
            "encoding": "png_fallback",
            "zoom": used_zoom,
            "file": pdf_path.name,
            "mtime": mtime,
        }
        return self._tool_ok(
            f"Rendered PNG fallback (zoom={used_zoom:g}) for {pdf_path.name} page {page_idx + 1} ({len(png_b64)} b64 chars)",
            structured,
        )

    def _tool_app_lan_room(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").strip().lower()
        port_raw = args.get("port", 8790)
        port = int(port_raw) if isinstance(port_raw, int) and not isinstance(port_raw, bool) else 8790
        host = str(args.get("host") or "0.0.0.0").strip()
        url = str(args.get("url") or "").strip() or None
        pdf_path = None
        if action == "stop":
            if str(args.get("pdf_path") or "").strip():
                try:
                    pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=True)
                except Exception:
                    pdf_path = None
        elif action != "open_browser":
            try:
                pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=(action == "status"))
            except Exception:
                if action in ("start", "rotate_tokens"):
                    raise
                pdf_path = None
        res = paper_viewer.manage_lan_room_for(
            pdf_path,
            action=action,
            port=port,
            host=host,
            data_dir=self.store.data_dir / "lan_collab",
            url=url,
        )
        if not res.get("ok"):
            return self._tool_err(str(res.get("error") or "LAN room operation failed"))
        summary = (
            f"LAN collab room running on {res.get('primary_ip')}:{res.get('port')} (room={res.get('room_id')})"
            if res.get("running")
            else "LAN collab room is stopped"
        )
        return self._tool_ok(summary, res)

    def _tool_app_collab_proxy(self, args: dict[str, Any]) -> dict[str, Any]:
        url = str(args.get("url") or "").strip()
        method = str(args.get("method") or "POST").strip().upper()
        token = str(args.get("token") or "").strip()
        payload = args.get("payload") if isinstance(args.get("payload"), dict) else None
        timeout = float(args.get("timeout") or 25.0)
        res = paper_viewer.collab_http_proxy_for(
            url,
            method=method,
            token=token,
            payload=payload,
            timeout=timeout,
        )
        return self._tool_ok("Collab relay response", res)

    def _tool_app_get_page_png(self, args: dict[str, Any]) -> dict[str, Any]:
        page_idx = args.get("page_idx")
        if isinstance(page_idx, bool) or not isinstance(page_idx, int) or page_idx < 0:
            raise ValueError("'page_idx' must be a non-negative integer.")
        zoom_raw = args.get("zoom", 2.0)
        if isinstance(zoom_raw, bool) or not isinstance(zoom_raw, (int, float)):
            raise ValueError("'zoom' must be a number between 0.25 and 6.0.")
        zoom = float(zoom_raw)
        if not (0.25 <= zoom <= 6.0):
            raise ValueError("'zoom' must be between 0.25 and 6.0.")
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        png_b64, used_zoom = self._render_capped_png_payload(pdf_path, page_idx, zoom=zoom)
        mtime = pdf_path.stat().st_mtime
        structured = {
            "page_idx": page_idx,
            "png_b64": png_b64,
            "mime_type": "image/png",
            "zoom": used_zoom,
            "file": pdf_path.name,
            "mtime": mtime,
        }
        return self._tool_ok(f"Rendered PNG for {pdf_path.name} page {page_idx + 1}", structured)

    def _tool_app_copy_clipboard(self, args: dict[str, Any]) -> dict[str, Any]:
        text = args.get("text")
        if not isinstance(text, str):
            raise ValueError("'text' must be a string.")
        res = paper_viewer.copy_text_to_os_clipboard(text)
        if not res.get("ok"):
            return self._tool_err(str(res.get("error") or "Failed to copy to clipboard"))
        return self._tool_ok("Copied text to OS clipboard.", res)

    def _tool_app_get_text_layer(self, args: dict[str, Any]) -> dict[str, Any]:
        page_idx = args.get("page_idx", None)
        if page_idx is not None and (isinstance(page_idx, bool) or not isinstance(page_idx, int) or page_idx < 0):
            raise ValueError("'page_idx' must be a non-negative integer or null.")
        pdf_path, _pdir, _zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None
        layer = paper_viewer.get_text_layer_for(pdf_path, page_idx=page_idx)
        return self._tool_ok(
            f"Text layer for {pdf_path.name} (page_idx={page_idx})",
            layer,
        )

    def _tool_app_update_locks(self, args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        ids = args.get("ids")
        mode = args.get("mode")
        pdf_path, _pdir, explicit_zh = self._resolve_target(args, allow_empty=False)
        assert pdf_path is not None

        zh_default = pdf_path.name if explicit_zh is not None else None
        zh_file = paper_viewer.resolve_zh_path_for(pdf_path, explicit_zh=explicit_zh, default_file=zh_default)
        items: list[dict[str, Any]] = []
        tex_hint: str | None = None
        base_dir = pdf_path.parent
        if zh_file is not None and zh_file.is_file():
            base_dir = zh_file.parent
            try:
                raw_zh = json.loads(zh_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw_zh, dict):
                    target_file = raw_zh.get("file")
                    if not target_file or target_file == pdf_path.name:
                        raw_items = raw_zh.get("items")
                        if isinstance(raw_items, list):
                            items = [it for it in raw_items if isinstance(it, dict) and isinstance(it.get("id"), str)]
                        if isinstance(raw_zh.get("tex"), str) and raw_zh["tex"].strip():
                            tex_hint = raw_zh["tex"].strip()
            except Exception as exc:
                _log(f"Warning: could not parse {zh_file} during app_update_locks: {exc}")

        tp = paper_lock.tex_path_for(pdf_path, tex_hint=tex_hint, base_dir=base_dir)
        ldata = paper_lock.update_locks_for_pdf(
            pdf_path,
            action=action,
            ids=ids,
            mode=mode,
            items=items,
            tex_path=tp,
        )
        structured = {
            "ok": True,
            "file": pdf_path.name,
            "pdf_path": str(pdf_path.resolve()),
            "tex": ldata.get("tex", tp.name),
            "mode": ldata.get("mode", "deny"),
            "locked_ids": ldata.get("locked_ids") or [],
            "locks": ldata.get("locks") or {},
            "locks_mtime": ldata.get("locks_mtime", 0.0),
            "unmatched": ldata.get("unmatched") or [],
            "warnings": ldata.get("warnings") or [],
        }
        return self._tool_ok(
            f"Updated locks ({action}) for {pdf_path.name}: {len(structured['locked_ids'])} locked",
            structured,
        )

    def _tool_app_get_state(self, _args: dict[str, Any]) -> dict[str, Any]:
        st = self.store.load()
        return self._tool_ok("Loaded persisted viewer state.", st)

    def _tool_app_save_state(self, args: dict[str, Any]) -> dict[str, Any]:
        st = self.store.save_partial(
            ui_state=args.get("ui_state"),
            last_pdf=args.get("last_pdf"),
            last_paper_dir=args.get("last_paper_dir"),
            last_zh=args.get("last_zh"),
        )
        return self._tool_ok("Saved viewer state.", {"ok": True, "state": st})

    def _tool_app_updater(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            res = self.updater.get_status()
            return self._tool_ok(f"Updater status: v{res.get('current_version', '?')}", res)
        if action == "check":
            res = self.updater.check_for_updates(force=bool(args.get("force")))
            summary = (
                f"Update available: v{res.get('current_version')} -> v{res.get('latest_version')}"
                if res.get("update_available")
                else f"Checked updates: v{res.get('current_version')} (latest={res.get('latest_version') or '-'})"
            )
            return self._tool_ok(summary, res)
        if action == "set_config":
            res = self.updater.set_config(
                policy=args.get("policy"),
                channel=args.get("channel"),
                mirror_url=args.get("mirror_url"),
                skipped_version=args.get("skipped_version"),
                check_interval_hours=args.get("check_interval_hours"),
                clear_host_reload_notice=bool(args.get("clear_host_reload_notice")),
            )
            return self._tool_ok(f"Saved updater config (policy={res.get('policy')}).", res)
        if action == "apply":
            res = self.updater.apply_update(
                auto_pip=bool(args.get("auto_pip")),
                force=bool(args.get("force")),
            )
            if not res.get("ok"):
                return self._tool_ok(f"Update failed: {res.get('error', 'unknown error')}", res)
            return self._tool_ok(
                f"Updated v{res.get('previous_version', '?')} -> v{res.get('new_version', '?')}",
                res,
            )
        if action == "rollback":
            res = self.updater.rollback_update(
                backup_id=str(args.get("backup_id") or "").strip() or None
            )
            if not res.get("ok"):
                return self._tool_ok(f"Rollback failed: {res.get('error', 'unknown error')}", res)
            return self._tool_ok(
                f"Rolled back v{res.get('previous_version', '?')} -> v{res.get('new_version', '?')}",
                res,
            )
        raise ValueError(f"Unsupported app_updater action: {action!r}")

    # ---- JSON-RPC 2.0 Dispatcher ----

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return self._jsonrpc_error(None, -32600, "Invalid Request: message must be an object.")

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(method, str):
            if not has_id:
                return None
            return self._jsonrpc_error(req_id, -32600, "Invalid Request: missing string 'method'.")

        # Notifications (no "id") MUST NOT receive a response
        if not has_id:
            return None

        if not isinstance(params, dict):
            return self._jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object.")

        try:
            if method == "initialize":
                proto = params.get("protocolVersion")
                if not isinstance(proto, str) or not proto.strip():
                    proto = DEFAULT_PROTOCOL_VERSION
                capabilities: dict[str, Any] = {
                    "tools": {"listChanged": False},
                }
                if self._effective_host_mode == "app":
                    capabilities["resources"] = {"subscribe": False, "listChanged": False}
                return self._jsonrpc_ok(req_id, {
                    "protocolVersion": proto,
                    "capabilities": capabilities,
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                })

            if method == "ping":
                return self._jsonrpc_ok(req_id, {})

            if method == "tools/list":
                tools_out = (
                    _PUBLIC_TOOL_DEFINITIONS
                    if self._effective_host_mode == "agent"
                    else TOOL_DEFINITIONS
                )
                return self._jsonrpc_ok(req_id, {"tools": tools_out})

            if method == "resources/list":
                return self._jsonrpc_ok(req_id, {"resources": []})

            if method == "resources/templates/list":
                return self._jsonrpc_ok(req_id, {"resourceTemplates": []})

            if method == "resources/read":
                uri = params.get("uri")
                if self._effective_host_mode != "app" or not isinstance(uri, str) or uri not in _INTERNAL_VIEWER_URIS:
                    return self._jsonrpc_error(req_id, -32002, f"Resource not found: {uri!r}")
                html = self._read_ui_html()
                return self._jsonrpc_ok(req_id, {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": INTERNAL_HTML_MIME_TYPE,
                            "text": html,
                        }
                    ]
                })

            if method == "tools/call":
                tool_name = params.get("name")
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                if not isinstance(tool_name, str) or tool_name not in _KNOWN_TOOL_NAMES:
                    return self._jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name!r}")
                if self._effective_host_mode == "agent" and tool_name.startswith("app_"):
                    return self._jsonrpc_error(
                        req_id,
                        -32602,
                        f"Tool {tool_name!r} is an internal UI tool disabled in agent host mode.",
                    )
                if not isinstance(tool_args, dict):
                    return self._jsonrpc_error(req_id, -32602, "Tool 'arguments' must be a JSON object.")

                dispatch = {
                    "open_paper": self._tool_open_paper,
                    "list_paper_locks": self._tool_list_paper_locks,
                    "sync_paper_companion": self._tool_sync_paper_companion,
                    "app_select_paper": self._tool_app_select_paper,
                    "app_list_projects": self._tool_app_list_projects,
                    "app_get_meta": self._tool_app_get_meta,
                    "app_get_zh": self._tool_app_get_zh,
                    "app_get_tex": self._tool_app_get_tex,
                    "app_save_tex": self._tool_app_save_tex,
                    "app_compile_tex": self._tool_app_compile_tex,
                    "app_list_files": self._tool_app_list_files,
                    "app_manage_file": self._tool_app_manage_file,
                    "app_synctex": self._tool_app_synctex,
                    "app_git_sync": self._tool_app_git_sync,
                    "app_get_venue_refs": self._tool_app_get_venue_refs,
                    "app_save_venue_refs": self._tool_app_save_venue_refs,
                    "app_search_venue_refs": self._tool_app_search_venue_refs,
                    "app_download_venue_ref": self._tool_app_download_venue_ref,
                    "app_comments": self._tool_app_comments,
                    "app_git_history": self._tool_app_git_history,
                    "app_build_diff_pdf": self._tool_app_build_diff_pdf,
                    "app_edits": self._tool_app_edits,
                    "app_get_diff_page_svg": self._tool_app_get_diff_page_svg,
                    "app_lan_room": self._tool_app_lan_room,
                    "app_collab_proxy": self._tool_app_collab_proxy,
                    "app_get_page_svg": self._tool_app_get_page_svg,
                    "app_get_page_png": self._tool_app_get_page_png,
                    "app_get_text_layer": self._tool_app_get_text_layer,
                    "app_update_locks": self._tool_app_update_locks,
                    "app_get_state": self._tool_app_get_state,
                    "app_save_state": self._tool_app_save_state,
                    "app_updater": self._tool_app_updater,
                    "app_copy_clipboard": self._tool_app_copy_clipboard,
                }
                try:
                    res = dispatch[tool_name](tool_args)
                except (FileNotFoundError, ValueError, IndexError, KeyError, RuntimeError) as exc:
                    res = self._tool_err(str(exc))
                except Exception as exc:
                    _log(f"Tool '{tool_name}' unexpected error: {type(exc).__name__}: {exc}")
                    res = self._tool_err(f"{type(exc).__name__}: {exc}")
                return self._jsonrpc_ok(req_id, res)

            return self._jsonrpc_error(req_id, -32601, f"Method not found: {method!r}")
        except Exception as exc:
            _log(f"RPC '{method}' internal error: {type(exc).__name__}: {exc}")
            return self._jsonrpc_error(req_id, -32603, f"Internal error: {exc}")

    @staticmethod
    def _jsonrpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _write_jsonrpc(self, resp: dict[str, Any] | None) -> None:
        if resp is None:
            return
        line = json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._stdout_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def serve_stdio(self) -> int:
        # Three-lane concurrency prevents slow remote proxies or LaTeX compiles from ever
        # blocking `resources/read` (GET /), `ping`, or local UI responsiveness:
        #   - Lane 0 (main thread): fast protocol control & `resources/read`
        #   - Lane 1 (local_pool): local PDF/SVG/TeX/compile/LAN room tools
        #   - Lane 2 (proxy_pool): remote `app_collab_proxy` calls (isolated from local tools)
        local_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="cm-local")
        proxy_pool = concurrent.futures.ThreadPoolExecutor(max_workers=6, thread_name_prefix="cm-proxy")

        def _run_async(msg_obj: dict[str, Any]) -> None:
            try:
                resp = self.handle_message(msg_obj)
            except Exception as exc:
                _log(f"Async RPC dispatch error: {type(exc).__name__}: {exc}")
                resp = self._jsonrpc_error(msg_obj.get("id"), -32603, f"Internal error: {exc}")
            self._write_jsonrpc(resp)

        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._write_jsonrpc(self._jsonrpc_error(None, -32700, f"Parse error: {exc}"))
                    continue

                if isinstance(msg, dict) and msg.get("method") == "tools/call":
                    params = msg.get("params")
                    tname = params.get("name") if isinstance(params, dict) else ""
                    pool = (
                        proxy_pool
                        if tname in ("app_collab_proxy", "app_updater", "app_search_venue_refs", "app_download_venue_ref")
                        else local_pool
                    )
                    pool.submit(_run_async, msg)
                else:
                    self._write_jsonrpc(self.handle_message(msg))
        finally:
            local_pool.shutdown(wait=True)
            proxy_pool.shutdown(wait=True)
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Chengmen Paper Viewer MCP stdio server")
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="Persistent plugin data directory (defaults to $PLUGIN_DATA or ~/.chengmen_paper_viewer).",
    )
    parser.add_argument(
        "--host-mode",
        type=str,
        choices=("auto", "app", "agent"),
        default=None,
        help=(
            "Tool exposure mode: 'auto'/'agent' (default) exposes only the 3 public tools "
            "(open_paper, list_paper_locks, sync_paper_companion) with no inline MCP App UI; "
            "'app' is reserved for internal Sidecar / Collab Server workers needing app_* RPCs."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = parse_args(argv)
    if ns.data_dir and ns.data_dir.strip():
        data_dir = Path(ns.data_dir).expanduser()
    elif os.environ.get("PLUGIN_DATA", "").strip():
        data_dir = Path(os.environ["PLUGIN_DATA"]).expanduser()
    else:
        data_dir = Path.home() / ".chengmen_paper_viewer"
    host_mode = ns.host_mode or os.environ.get("CHENGMEN_HOST_MODE", "auto")
    server = ChengmenMcpServer(data_dir=data_dir, host_mode=host_mode)
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())

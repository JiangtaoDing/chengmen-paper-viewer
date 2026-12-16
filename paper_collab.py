"""Chengmen Paper Viewer — Phase 2 Review & Collaboration Engine.

Provides zero-extra-dependency (Python 3.9+ stdlib + PyMuPDF):
  1. Paragraph / line threaded review comments stored in `.paper_viewer/<stem>.comments.json`
  2. Git version history timeline, commit/revision diff viewer, single-file preview & safe rollback
  3. Two-tier Track-Changes Diff PDF builder (`latexdiff` when healthy + built-in pure-Python
     LaTeX-aware word-level fallback that compiles cleanly even on MiKTeX without Perl/ulem).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pymupdf

import paper_lock

_comments_io_lock = threading.RLock()
_REV_RE = re.compile(r"^[A-Za-z0-9._/~^@\{\}\-]+$")
_PROTECTED_ENV_NAMES = frozenset({
    "equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*",
    "eqnarray", "eqnarray*", "split", "verbatim", "lstlisting", "minted", "tikzpicture",
    "algorithm", "algorithmic", "tabular", "tabular*", "tabularx", "array", "matrix",
    "bmatrix", "pmatrix", "cases", "table", "table*", "figure", "figure*",
    "sidewaystable", "sidewaystable*", "wrapfigure", "wraptable", "tcolorbox",
})


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_git_rev(rev: str, *, allow_worktree: bool = False) -> str:
    s = (rev or "").strip()
    if allow_worktree and s.upper() == "WORKTREE":
        return "WORKTREE"
    if not s or s.startswith("-") or ".." in s or not _REV_RE.match(s):
        raise ValueError(f"Invalid git revision identifier: {rev!r}")
    return s


def _run_git(cwd: Path, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("系统未安装 Git，无法读取版本历史。")
    return subprocess.run(
        [git_bin, *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _find_confined_git_root(work_dir: Path) -> Path | None:
    """Only attach to a Git repo rooted at work_dir or its immediate parent."""
    wd = Path(work_dir).resolve()
    if not ((wd / ".git").exists() or (wd.parent != wd and (wd.parent / ".git").exists())):
        return None
    if not shutil.which("git"):
        return None
    top = _run_git(wd, ["rev-parse", "--show-toplevel"], timeout=6)
    if top.returncode != 0:
        return None
    top_p = Path(top.stdout.strip()).resolve()
    if top_p not in (wd, wd.parent):
        return None
    return top_p


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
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
                os.replace(tmp_path, path)
                tmp_path = None
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.015 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


# =====================================================================
# 2A. Paragraph / Line Threaded Review Comments
# =====================================================================

def comments_path_for(pdf_path: Path) -> Path:
    """Resolve `<stem>.comments.json`, preferring `.paper_viewer/` when present."""
    p = Path(pdf_path).resolve()
    name = f"{p.stem}.comments.json"
    pv_dir = p.parent / ".paper_viewer"
    pv_path = pv_dir / name
    root_path = p.parent / name
    if pv_path.exists():
        return pv_path
    if root_path.exists():
        return root_path
    if pv_dir.is_dir():
        return pv_path
    return pv_path  # default into .paper_viewer/ to keep submission folder spotless


def load_comments(pdf_path: Path) -> dict[str, Any]:
    p = Path(pdf_path).resolve()
    cpath = comments_path_for(p)
    base: dict[str, Any] = {
        "version": 1,
        "file": p.name,
        "threads": [],
    }
    with _comments_io_lock:
        if not cpath.is_file():
            return base
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict) and isinstance(raw.get("threads"), list):
                base["threads"] = [t for t in raw["threads"] if isinstance(t, dict) and t.get("id")]
                return base
        except Exception:
            pass
    return base


def _comments_summary(pdf_path: Path, data: dict[str, Any]) -> dict[str, Any]:
    cpath = comments_path_for(pdf_path)
    threads = data.get("threads") or []
    open_cnt = sum(1 for t in threads if t.get("status", "open") != "resolved")
    resolved_cnt = len(threads) - open_cnt
    return {
        "ok": True,
        "file": Path(pdf_path).name,
        "comments_path": str(cpath),
        "threads": threads,
        "open_count": open_cnt,
        "resolved_count": resolved_cnt,
        "total_count": len(threads),
        "mtime": cpath.stat().st_mtime if cpath.is_file() else 0.0,
    }


def manage_comments_for(
    pdf_path: Path,
    *,
    action: str = "list",
    thread_id: str | None = None,
    item_id: str | None = None,
    tex_rel: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    quote: str | None = None,
    author: str | None = None,
    text: str | None = None,
    include_resolved: bool = False,
) -> dict[str, Any]:
    """Create, reply, resolve/reopen, delete, or export Markdown for threaded review comments."""
    p = Path(pdf_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"PDF not found: {p.name}")

    act = (action or "list").strip().lower()
    with _comments_io_lock:
        data = load_comments(p)
        threads: list[dict[str, Any]] = list(data.get("threads") or [])

        if act == "list":
            return _comments_summary(p, data)

        if act == "export_markdown":
            sel = [t for t in threads if include_resolved or t.get("status", "open") != "resolved"]
            md_lines = [f"# Review Comments — {p.name}", ""]
            if not sel:
                md_lines.append("_No open review comments._")
            for idx, t in enumerate(sel, 1):
                loc_parts = []
                if t.get("item_id"):
                    loc_parts.append(str(t["item_id"]))
                if t.get("tex_rel"):
                    ln_s = f":L{t['line_start']}" + (f"-{t['line_end']}" if t.get("line_end") and t["line_end"] != t.get("line_start") else "") if t.get("line_start") else ""
                    loc_parts.append(f"`{t['tex_rel']}{ln_s}`")
                loc_str = " · ".join(loc_parts) or "General"
                st_badge = "[RESOLVED]" if t.get("status") == "resolved" else "[OPEN]"
                md_lines.append(f"## {idx}. {st_badge} {loc_str} (`{t['id']}`)")
                if t.get("quote"):
                    md_lines.append(f"> {t['quote']}")
                for m in t.get("messages") or []:
                    md_lines.append(f"- **{m.get('author', 'Reviewer')}** ({m.get('created_at', '')}): {m.get('text', '')}")
                md_lines.append("")
            out = _comments_summary(p, data)
            out["markdown"] = "\n".join(md_lines)
            return out

        if act == "create_thread":
            msg_text = (text or "").strip()
            if not msg_text:
                raise ValueError("Comment 'text' cannot be empty.")
            auth = (author or "Author").strip()[:48] or "Author"
            now = _now_str()
            tid = f"c_{secrets.token_hex(4)}"
            mid = f"m_{secrets.token_hex(4)}"
            ls = int(line_start) if isinstance(line_start, int) and line_start >= 1 else None
            le = int(line_end) if isinstance(line_end, int) and line_end >= 1 else ls
            thread = {
                "id": tid,
                "item_id": (item_id or "").strip()[:80],
                "tex_rel": (tex_rel or "").strip().replace("\\", "/")[:200],
                "line_start": ls,
                "line_end": le,
                "quote": (quote or "").strip()[:300],
                "status": "open",
                "created_at": now,
                "updated_at": now,
                "messages": [{"id": mid, "author": auth, "text": msg_text[:4000], "created_at": now}],
            }
            threads.insert(0, thread)
            data["threads"] = threads
            _atomic_write_json(comments_path_for(p), data)
            out = _comments_summary(p, data)
            out["thread"] = thread
            return out

        tid_clean = (thread_id or "").strip()
        if not tid_clean:
            raise ValueError(f"'thread_id' is required for action '{act}'.")
        target_idx = next((i for i, t in enumerate(threads) if t.get("id") == tid_clean), -1)
        if target_idx == -1:
            raise KeyError(f"Comment thread not found: {tid_clean}")
        target = threads[target_idx]

        if act == "reply":
            msg_text = (text or "").strip()
            if not msg_text:
                raise ValueError("Reply 'text' cannot be empty.")
            auth = (author or "Author").strip()[:48] or "Author"
            now = _now_str()
            msgs = list(target.get("messages") or [])
            msgs.append({"id": f"m_{secrets.token_hex(4)}", "author": auth, "text": msg_text[:4000], "created_at": now})
            target["messages"] = msgs
            target["updated_at"] = now
        elif act == "resolve":
            target["status"] = "resolved"
            target["updated_at"] = _now_str()
        elif act == "reopen":
            target["status"] = "open"
            target["updated_at"] = _now_str()
        elif act == "reanchor_thread":
            target["item_id"] = (item_id or "").strip()
            target["tex_rel"] = (tex_rel or "").strip()
            target["line_start"] = int(line_start) if isinstance(line_start, int) and line_start > 0 else None
            target["line_end"] = int(line_end) if isinstance(line_end, int) and line_end > 0 else None
            target["quote"] = (quote or "").strip()[:300]
            target["updated_at"] = _now_str()
        elif act == "delete_thread":
            threads.pop(target_idx)
        else:
            raise ValueError(f"Unsupported comment action: {action!r}")

        data["threads"] = threads
        _atomic_write_json(comments_path_for(p), data)
        out = _comments_summary(p, data)
        if act != "delete_thread":
            out["thread"] = target
        return out


# =====================================================================
# 2B. Git Version History Timeline, Diff Compare & Safe Rollback
# =====================================================================

def _repo_rel_for(work_dir: Path, repo_root: Path, rel_path: str) -> str:
    p = (work_dir / rel_path).resolve()
    return p.relative_to(repo_root).as_posix()


def git_history_for(
    pdf_path: Path,
    *,
    root_tex: Path,
    action: str = "timeline",
    rev: str | None = None,
    rev_a: str | None = None,
    rev_b: str | None = None,
    rel_path: str | None = None,
    limit: int = 25,
    force: bool = False,
    resolve_project_file_fn: Any = None,
    save_tex_fn: Any = None,
) -> dict[str, Any]:
    """Inspect commit history, compare revisions, preview files at a revision, or safely restore a file."""
    work_dir = Path(root_tex).resolve().parent
    repo_root = _find_confined_git_root(work_dir)
    if repo_root is None:
        return {"ok": True, "is_repo": False, "commits": [], "branches": [], "tags": [], "error": "当前论文目录未初始化 Git 仓库。"}

    act = (action or "timeline").strip().lower()

    if act == "timeline":
        lim = max(1, min(80, int(limit or 25)))
        fmt = "%H\t%h\t%ad\t%ar\t%an\t%s"
        lp = _run_git(work_dir, ["log", f"-n{lim}", f"--pretty=format:{fmt}", "--date=short", "--", "."], timeout=10)
        commits: list[dict[str, Any]] = []
        if lp.returncode == 0:
            for ln in (lp.stdout or "").splitlines():
                parts = ln.split("\t", 5)
                if len(parts) == 6:
                    commits.append({
                        "hash": parts[0],
                        "short_hash": parts[1],
                        "date": parts[2],
                        "relative": parts[3],
                        "author": parts[4],
                        "subject": parts[5],
                    })
        br_p = _run_git(work_dir, ["branch", "--format=%(refname:short)"], timeout=6)
        branches = [b.strip() for b in (br_p.stdout or "").splitlines() if b.strip()] if br_p.returncode == 0 else []
        tg_p = _run_git(work_dir, ["tag", "--sort=-creatordate"], timeout=6)
        tags = [t.strip() for t in (tg_p.stdout or "").splitlines() if t.strip()][:20] if tg_p.returncode == 0 else []
        cur_br = _run_git(work_dir, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=6).stdout.strip()
        return {
            "ok": True,
            "is_repo": True,
            "branch": cur_br,
            "commits": commits,
            "branches": branches,
            "tags": tags,
        }

    if act == "show_commit":
        r = _safe_git_rev(rev or "HEAD")
        ns_p = _run_git(work_dir, ["show", "--name-status", "--pretty=format:", r, "--", "."], timeout=10)
        if ns_p.returncode != 0:
            raise ValueError(f"Unable to inspect commit {r}: {(ns_p.stderr or '').strip()[:200]}")
        files: list[dict[str, str]] = []
        for ln in (ns_p.stdout or "").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2:
                st_code = parts[0].strip()
                fpath = parts[-1].strip()
                # Convert repo-relative to work_dir-relative if needed
                try:
                    rel_w = (repo_root / fpath).resolve().relative_to(work_dir).as_posix()
                except ValueError:
                    rel_w = fpath
                files.append({"status": st_code, "path": rel_w})
        diff_args = ["show", "--pretty=format:%h %ad %an — %s%n", "--date=short", r, "--"]
        if rel_path:
            if resolve_project_file_fn:
                _, clean_rel = resolve_project_file_fn(root_tex, rel_path, allowed_kind="any_project")
            else:
                clean_rel = rel_path.strip().replace("\\", "/")
            diff_args.append(clean_rel)
        else:
            diff_args.append(".")
        dp = _run_git(work_dir, diff_args, timeout=12)
        diff_txt = dp.stdout or ""
        return {
            "ok": True,
            "is_repo": True,
            "rev": r,
            "files": files,
            "diff": diff_txt[:120_000],
            "truncated": len(diff_txt) > 120_000,
        }

    if act == "file_at_rev":
        if not rel_path:
            raise ValueError("'rel_path' is required for file_at_rev.")
        if resolve_project_file_fn:
            target_p, clean_rel = resolve_project_file_fn(root_tex, rel_path, allowed_kind="editable")
        else:
            clean_rel = rel_path.strip().replace("\\", "/")
            target_p = (work_dir / clean_rel).resolve()
        r = _safe_git_rev(rev or "HEAD", allow_worktree=True)
        if r == "WORKTREE":
            if not target_p.is_file():
                raise FileNotFoundError(f"File not found in working tree: {clean_rel}")
            content = target_p.read_text(encoding="utf-8-sig", errors="replace")
        else:
            repo_rel = _repo_rel_for(work_dir, repo_root, clean_rel)
            sp = _run_git(repo_root, ["show", f"{r}:{repo_rel}"], timeout=10)
            if sp.returncode != 0:
                raise FileNotFoundError(f"{clean_rel} not found at revision {r}")
            content = sp.stdout or ""
        return {
            "ok": True,
            "is_repo": True,
            "rev": r,
            "rel": clean_rel,
            "content": content,
            "line_count": len(content.splitlines()) if content else 0,
        }

    if act == "compare_revs":
        ra = _safe_git_rev(rev_a or "HEAD~1")
        rb = _safe_git_rev(rev_b or "WORKTREE", allow_worktree=True)
        if rb == "WORKTREE":
            ns_args = ["diff", "--name-status", ra, "--", "."]
            df_args = ["diff", ra, "--", "."]
        else:
            ns_args = ["diff", "--name-status", ra, rb, "--", "."]
            df_args = ["diff", ra, rb, "--", "."]
        ns_p = _run_git(work_dir, ns_args, timeout=10)
        if ns_p.returncode != 0:
            raise ValueError(f"Git diff failed ({ra}..{rb}): {(ns_p.stderr or '').strip()[:200]}")
        files = []
        for ln in (ns_p.stdout or "").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2:
                fpath = parts[-1].strip()
                try:
                    rel_w = (repo_root / fpath).resolve().relative_to(work_dir).as_posix()
                except ValueError:
                    rel_w = fpath
                files.append({"status": parts[0].strip(), "path": rel_w})
        dp = _run_git(work_dir, df_args, timeout=12)
        diff_txt = dp.stdout or ""
        return {
            "ok": True,
            "is_repo": True,
            "rev_a": ra,
            "rev_b": rb,
            "files": files,
            "diff": diff_txt[:120_000],
            "truncated": len(diff_txt) > 120_000,
        }

    if act == "restore_file":
        if not rel_path:
            raise ValueError("'rel_path' is required for restore_file.")
        r = _safe_git_rev(rev or "HEAD")
        if resolve_project_file_fn:
            target_p, clean_rel = resolve_project_file_fn(root_tex, rel_path, allowed_kind="editable")
        else:
            clean_rel = rel_path.strip().replace("\\", "/")
            target_p = (work_dir / clean_rel).resolve()

        # Respect active paragraph/section locks unless explicitly overridden
        ldata = paper_lock.load_locks(pdf_path)
        norm_clean_rel = os.path.normcase(clean_rel)
        locked_in_file = [
            cid for cid, entry in (ldata.get("locks") or {}).items()
            if isinstance(entry, dict)
            and os.path.normcase(str(entry.get("tex_rel") or root_tex.name).replace("\\", "/")) == norm_clean_rel
        ]
        if locked_in_file and not force:
            return {
                "ok": False,
                "locked_conflict": True,
                "locked_ids": locked_in_file,
                "rel": clean_rel,
                "error": f"{clean_rel} 包含已锁定段落 ({', '.join(locked_in_file[:4])})，请先解锁或再次确认强制回滚。",
            }

        repo_rel = _repo_rel_for(work_dir, repo_root, clean_rel)
        sp = _run_git(repo_root, ["show", f"{r}:{repo_rel}"], timeout=10)
        if sp.returncode != 0:
            raise FileNotFoundError(f"Cannot restore {clean_rel} from revision {r}: {(sp.stderr or '').strip()[:160]}")
        restored_txt = sp.stdout or ""
        if save_tex_fn is not None and target_p.is_file():
            save_res = save_tex_fn(pdf_path, restored_txt, force=True, tex_rel=clean_rel)
            return {
                "ok": bool(save_res.get("ok")),
                "is_repo": True,
                "action": "restore_file",
                "rev": r,
                "rel": clean_rel,
                "mtime": save_res.get("mtime"),
                "mtime_str": save_res.get("mtime_str"),
            }
        target_p.parent.mkdir(parents=True, exist_ok=True)
        tmp_r = target_p.parent / f".{target_p.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp_r.write_text(restored_txt, encoding="utf-8")
            os.replace(tmp_r, target_p)
        finally:
            if tmp_r.exists():
                try:
                    tmp_r.unlink()
                except OSError:
                    pass
        mt = target_p.stat().st_mtime if target_p.is_file() else 0.0
        return {
            "ok": True,
            "is_repo": True,
            "action": "restore_file",
            "rev": r,
            "rel": clean_rel,
            "mtime": mt,
            "mtime_str": time.strftime("%H:%M:%S", time.localtime(mt)) if mt else "",
        }

    raise ValueError(f"Unsupported git history action: {action!r}")


# =====================================================================
# 2C. Track-Changes Diff PDF Engine (latexdiff + Pure-Python Fallback)
# =====================================================================

_INPUT_CMD_RE = re.compile(r"^([ \t]*)\\(input|include)\s*\{([^}]+)\}(.*)$")


def _read_tex_at_rev(work_dir: Path, repo_root: Path | None, rel_path: str, rev: str) -> str | None:
    norm = rel_path.strip().replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    cands = [norm] if norm.lower().endswith(".tex") else [f"{norm}.tex", norm]
    if rev == "WORKTREE":
        for c in cands:
            fp = (work_dir / c).resolve()
            try:
                fp.relative_to(work_dir.resolve())
            except ValueError:
                continue
            if fp.is_file():
                return fp.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
        return None
    if repo_root is None:
        return None
    for c in cands:
        try:
            rrel = _repo_rel_for(work_dir, repo_root, c)
        except ValueError:
            continue
        sp = _run_git(repo_root, ["show", f"{rev}:{rrel}"], timeout=8)
        if sp.returncode == 0:
            return (sp.stdout or "").replace("\r\n", "\n")
    return None


def flatten_tex_with_origins(
    work_dir: Path,
    repo_root: Path | None,
    root_rel: str,
    rev: str,
    *,
    _seen: set[str] | None = None,
) -> tuple[str, list[tuple[str, int]]]:
    """Recursively expand \\input / \\include while tracking (rel_path, 1-based line_no) for every output line."""
    seen = set(_seen or set())
    norm = root_rel.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm in seen or len(seen) > 80:
        return "", []
    seen.add(norm)
    resolved_rel = norm
    if not resolved_rel.lower().endswith(".tex"):
        if _read_tex_at_rev(work_dir, repo_root, resolved_rel + ".tex", rev) is not None:
            resolved_rel = resolved_rel + ".tex"
    text = _read_tex_at_rev(work_dir, repo_root, resolved_rel, rev)
    if text is None:
        return "", []
    out_lines: list[str] = []
    origins: list[tuple[str, int]] = []
    for line_no, ln in enumerate(text.splitlines(), start=1):
        stripped = ln.lstrip()
        if stripped.startswith("%"):
            out_lines.append(ln)
            origins.append((resolved_rel, line_no))
            continue
        m = _INPUT_CMD_RE.match(ln)
        if m:
            child_target = m.group(3).strip()
            trailing = m.group(4) or ""
            if not trailing.strip() or trailing.strip().startswith("%"):
                child_txt, child_orig = flatten_tex_with_origins(
                    work_dir, repo_root, child_target, rev, _seen=seen,
                )
                if child_txt:
                    child_lines = child_txt.splitlines()
                    if m.group(2) == "include":
                        out_lines.append("\\clearpage")
                        origins.append((resolved_rel, line_no))
                    out_lines.append(f"% >>> BEGIN {child_target}")
                    origins.append((resolved_rel, line_no))
                    out_lines.extend(child_lines)
                    origins.extend(child_orig[: len(child_lines)])
                    out_lines.append(f"% <<< END {child_target}")
                    origins.append((resolved_rel, line_no))
                    if m.group(2) == "include":
                        out_lines.append("\\clearpage")
                        origins.append((resolved_rel, line_no))
                    continue
        out_lines.append(ln)
        origins.append((resolved_rel, line_no))
    return "\n".join(out_lines) + "\n", origins


def flatten_tex_at_rev(
    work_dir: Path,
    repo_root: Path | None,
    root_rel: str,
    rev: str,
    *,
    _seen: set[str] | None = None,
) -> str:
    """Recursively expand top-level \\input / \\include files at a given Git rev or WORKTREE."""
    txt, _orig = flatten_tex_with_origins(work_dir, repo_root, root_rel, rev, _seen=_seen)
    return txt


_DIFF_PREAMBLE_SNIPPET = r"""
% === Chengmen Track-Changes Macros ===
\makeatletter
\@ifpackageloaded{xcolor}{}{\IfFileExists{xcolor.sty}{\usepackage{xcolor}}{}}
\IfFileExists{ulem.sty}{%
  \usepackage[normalem]{ulem}%
  \long\def\CMadd#1{{\color[rgb]{0,0.36,0.84}\uline{#1}}}%
  \long\def\CMdel#1{{\color[rgb]{0.78,0.12,0.12}\sout{#1}}}%
}{%
  \long\def\CMadd#1{{\color[rgb]{0,0.36,0.84}#1}}%
  \long\def\CMdel#1{{\color[rgb]{0.78,0.12,0.12}\emph{[\,--\,#1\,]}}}%
}
\makeatother
"""

# Atomic LaTeX prose tokens: inline math $...$, escaped chars, macros with up to 1 balanced brace arg, words, punctuation
_LATEX_WORD_TOKEN_RE = re.compile(
    r"\$\$[\s\S]*?\$\$"
    r"|\$(?:\\.|[^$\\])+\$"
    r"|\\[a-zA-Z]+\*?(?:\[[^\]]*\])?(?:\{(?:[^{}]|\{[^{}]*\})*\})?"
    r"|\\[^a-zA-Z\s]"
    r"|[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*"
    r"|\s+"
    r"|."
)

_UNSAFE_WRAP_CMD_RE = re.compile(
    r"\\(?:begin|end|section|subsection|subsubsection|chapter|paragraph|label|ref|cref|Cref|cite|citep|citet|"
    r"includegraphics|input|include|bibliography|bibliographystyle|caption|item|hline|toprule|midrule|bottomrule|"
    r"multicolumn|cmidrule|FloatBarrier|clearpage|newpage|vspace|hspace|centering|noindent|footnote|def|newcommand|"
    r"renewcommand|setlength|arrayrulecolor|abovestrut|belowstrut)\b"
)


def _ends_with_odd_backslashes(s: str) -> bool:
    n = 0
    i = len(s) - 1
    while i >= 0 and s[i] == "\\":
        n += 1
        i -= 1
    return (n % 2) == 1


def _is_safe_prose_chunk(chunk: str) -> bool:
    if not chunk or not chunk.strip():
        return False
    if "%" in chunk or "&" in chunk or "\\\\" in chunk or "\n\n" in chunk:
        return False
    if _ends_with_odd_backslashes(chunk):
        return False
    if _UNSAFE_WRAP_CMD_RE.search(chunk):
        return False
    # Verify balanced braces and $ signs inside chunk
    depth = 0
    dollars = 0
    i = 0
    while i < len(chunk):
        ch = chunk[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
        elif ch == "$":
            dollars += 1
        i += 1
    return depth == 0 and (dollars % 2 == 0)


def _diff_prose_text(old_text: str, new_text: str, *, add_macro: str = "CMadd") -> tuple[str, int, int]:
    """Word-level LaTeX-safe diff between two prose blocks, returning (marked_tex, add_words, del_words)."""
    if old_text == new_text:
        return new_text, 0, 0
    old_toks = _LATEX_WORD_TOKEN_RE.findall(old_text)
    new_toks = _LATEX_WORD_TOKEN_RE.findall(new_text)
    sm = difflib.SequenceMatcher(None, old_toks, new_toks, autojunk=False)
    out: list[str] = []
    add_w = 0
    del_w = 0

    def _emit_wrapped(macro: str, raw: str) -> None:
        if not raw.strip():
            out.append(raw)
            return
        # Split leading/trailing whitespace outside the color/underline macro
        lead = raw[: len(raw) - len(raw.lstrip())]
        trail = raw[len(raw.rstrip()):]
        core = raw.strip()
        # Preserve LaTeX control-space (`\ `) such as `vs.\ ` so `\` never escapes the closing `}`!
        if _ends_with_odd_backslashes(core) and trail.startswith(" "):
            core = core + " "
            trail = trail[1:]
        if _is_safe_prose_chunk(core):
            out.append(f"{lead}\\{macro}{{{core}}}{trail}")
        else:
            # Fall back to token-by-token wrapping for safe tokens only
            for tk in _LATEX_WORD_TOKEN_RE.findall(raw):
                if tk.strip() and _is_safe_prose_chunk(tk) and not tk.startswith("\\"):
                    out.append(f"\\{macro}{{{tk}}}")
                elif macro.startswith("CMadd"):
                    out.append(tk)

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.append("".join(new_toks[j1:j2]))
        elif tag == "insert":
            seg = "".join(new_toks[j1:j2])
            add_w += len(re.findall(r"[A-Za-z0-9]+", seg))
            _emit_wrapped(add_macro, seg)
        elif tag == "delete":
            seg = "".join(old_toks[i1:i2])
            del_w += len(re.findall(r"[A-Za-z0-9]+", seg))
            _emit_wrapped("CMdel", seg)
        elif tag == "replace":
            dseg = "".join(old_toks[i1:i2])
            aseg = "".join(new_toks[j1:j2])
            del_w += len(re.findall(r"[A-Za-z0-9]+", dseg))
            add_w += len(re.findall(r"[A-Za-z0-9]+", aseg))
            _emit_wrapped("CMdel", dseg)
            _emit_wrapped(add_macro, aseg)

    return "".join(out), add_w, del_w


def _split_latex_body_blocks(body: str) -> list[tuple[str, str]]:
    """Split LaTeX document body into [('protected'|'heading'|'prose', text)] blocks."""
    blocks: list[tuple[str, str]] = []
    lines = body.splitlines(keepends=True)
    env_stack: list[str] = []
    buf: list[str] = []
    buf_kind = "prose"
    begin_re = re.compile(r"\\begin\{([^}]+)\}")
    end_re = re.compile(r"\\end\{([^}]+)\}")
    heading_re = re.compile(r"^\s*\\(?:chapter|section|subsection|subsubsection|paragraph|icmltitle|title)\*?(?:\[[^\]]*\])?\{")

    def _flush() -> None:
        nonlocal buf
        if buf:
            blocks.append((buf_kind, "".join(buf)))
            buf = []

    for ln in lines:
        s = ln.strip()
        # Strip unescaped LaTeX comments before scanning \begin/\end so commented-out
        # `% \begin{table}` lines never corrupt env_stack and hide subsequent diffs.
        clean_ln = paper_lock._strip_tex_comment_line(ln)
        b_matches = begin_re.findall(clean_ln)
        e_matches = end_re.findall(clean_ln)
        entering_prot = any(en in _PROTECTED_ENV_NAMES for en in b_matches) and not env_stack
        if entering_prot:
            _flush()
            buf_kind = "protected"
        for en in b_matches:
            if en in _PROTECTED_ENV_NAMES or env_stack:
                env_stack.append(en)
        if env_stack:
            buf.append(ln)
            for en in e_matches:
                if env_stack and env_stack[-1] == en:
                    env_stack.pop()
            if not env_stack:
                _flush()
                buf_kind = "prose"
            continue

        if not s:
            buf.append(ln)
            _flush()
            buf_kind = "prose"
        elif s.startswith("%") or s.startswith("\\label") or s.startswith("\\FloatBarrier") or s.startswith("\\begin{") or s.startswith("\\end{") or s.startswith("\\includegraphics") or s.startswith("\\bibliography"):
            _flush()
            blocks.append(("protected", ln))
        elif heading_re.match(ln):
            _flush()
            blocks.append(("heading", ln))
        else:
            buf.append(ln)
    _flush()
    return blocks


def _diff_heading_line(old_ln: str, new_ln: str, *, add_macro: str = "CMadd") -> tuple[str, int, int]:
    """Diff inside the balanced `{...}` of a heading command safely."""
    if old_ln == new_ln:
        return new_ln, 0, 0
    m_old = re.match(r"^(\s*\\(?:chapter|section|subsection|subsubsection|paragraph|icmltitle|title)\*?(?:\[[^\]]*\])?\{)(.*)(\}\s*(?:%.*)?\r?\n?)$", old_ln)
    m_new = re.match(r"^(\s*\\(?:chapter|section|subsection|subsubsection|paragraph|icmltitle|title)\*?(?:\[[^\]]*\])?\{)(.*)(\}\s*(?:%.*)?\r?\n?)$", new_ln)
    if not m_old or not m_new:
        return new_ln, 0, 0
    marked, aw, dw = _diff_prose_text(m_old.group(2), m_new.group(2), add_macro=add_macro)
    return m_new.group(1) + marked + m_new.group(3), aw, dw


_AUTHOR_PALETTE_HEX = [
    "#6aa1ff", "#f59e0b", "#10b981", "#ec4899",
    "#a78bfa", "#38bdf8", "#fb7185", "#34d399",
]


def _hex_to_print_rgb(hex_color: str) -> str:
    """Convert UI hex color to a darkened, print-readable LaTeX `r,g,b` triple on white paper."""
    h = str(hex_color or "").strip().lstrip("#")
    if len(h) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        return "0.00,0.36,0.84"
    r = int(h[0:2], 16) / 255.0
    g = int(h[2:4], 16) / 255.0
    b = int(h[4:6], 16) / 255.0
    # Darken slightly so pastel UI colors remain crisp and legible on white PDF paper
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    if lum > 0.52:
        scale = 0.52 / max(lum, 0.01)
        r *= scale
        g *= scale
        b *= scale
    return f"{r:.2f},{g:.2f},{b:.2f}"


def _escape_latex_plain(text: str) -> str:
    """Escape plain ASCII/UTF-8 text safely for a LaTeX legend label."""
    s = str(text or "").strip()
    # Keep printable ASCII / safe characters for pdfLaTeX compatibility
    ascii_safe = "".join(ch if 32 <= ord(ch) < 127 else "" for ch in s).strip() or "Author"
    for ch, rep in (
        ("\\", r"\textbackslash{}"),
        ("{", r"\{"),
        ("}", r"\}"),
        ("_", r"\_"),
        ("%", r"\%"),
        ("&", r"\&"),
        ("#", r"\#"),
        ("$", r"\$"),
        ("~", r"\textasciitilde{}"),
        ("^", r"\textasciicircum{}"),
    ):
        ascii_safe = ascii_safe.replace(ch, rep)
    return ascii_safe[:28]


def _build_multi_author_macros(author_macro_specs: list[tuple[str, str, str]]) -> str:
    """Generate LaTeX macros `\\CMaddA..` for each author `(macro_name, user_name, hex_color)`."""
    if not author_macro_specs:
        return _DIFF_PREAMBLE_SNIPPET
    ulem_defs = [
        r"  \long\def\CMadd#1{{\color[rgb]{0,0.36,0.84}\uline{#1}}}%",
        r"  \long\def\CMdel#1{{\color[rgb]{0.78,0.12,0.12}\sout{#1}}}%",
    ]
    plain_defs = [
        r"  \long\def\CMadd#1{{\color[rgb]{0,0.36,0.84}#1}}%",
        r"  \long\def\CMdel#1{{\color[rgb]{0.78,0.12,0.12}\emph{[\,--\,#1\,]}}}%",
    ]
    for macro, _uname, hex_c in author_macro_specs:
        rgb = _hex_to_print_rgb(hex_c)
        ulem_defs.append(f"  \\long\\def\\{macro}#1{{{{\\color[rgb]{{{rgb}}}\\uline{{#1}}}}}}%")
        plain_defs.append(f"  \\long\\def\\{macro}#1{{{{\\color[rgb]{{{rgb}}}#1}}}}%")
    return (
        "\n% === Chengmen Multi-Author Track-Changes Macros ===\n"
        "\\makeatletter\n"
        "\\@ifpackageloaded{xcolor}{}{\\IfFileExists{xcolor.sty}{\\usepackage{xcolor}}{}}\n"
        "\\IfFileExists{ulem.sty}{%\n"
        "  \\usepackage[normalem]{ulem}%\n"
        + "\n".join(ulem_defs)
        + "\n}{%\n"
        + "\n".join(plain_defs)
        + "\n}\n"
        "\\makeatother\n"
    )


def _find_uncommented_tex_span(tex: str, cmd_re: re.Pattern[str]) -> tuple[int, int] | None:
    """Locate the first match of `cmd_re` outside LaTeX `%` comments, returning (start, end) char offsets."""
    offset = 0
    for ln in tex.splitlines(keepends=True):
        code_part = paper_lock._strip_tex_comment_line(ln)
        m = cmd_re.search(code_part)
        if m:
            return offset + m.start(), offset + m.end()
        offset += len(ln)
    return None


def build_python_latex_diff(
    old_tex: str,
    new_tex: str,
    *,
    multi_author: bool = False,
    line_authors: dict[int, tuple[str, str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Pure-Python LaTeX-aware word-level Track-Changes diff with optional per-author coloring."""
    doc_re = re.compile(r"\\begin\{document\}")
    end_re = re.compile(r"\\end\{document\}")
    sp_new_b = _find_uncommented_tex_span(new_tex, doc_re)
    sp_old_b = _find_uncommented_tex_span(old_tex, doc_re)
    if not sp_new_b or not sp_old_b:
        return new_tex, {"added_words": 0, "deleted_words": 0, "changed_blocks": 0, "authors": []}

    preamble = new_tex[: sp_new_b[0]]
    body_start_line_1b = preamble.count("\n") + 1
    new_tail = new_tex[sp_new_b[1]:]
    old_tail = old_tex[sp_old_b[1]:]
    sp_new_e = _find_uncommented_tex_span(new_tail, end_re)
    sp_old_e = _find_uncommented_tex_span(old_tail, end_re)
    new_body = new_tail[: sp_new_e[0]] if sp_new_e else new_tail
    new_epilogue = new_tail[sp_new_e[0]:] if sp_new_e else "\n\\end{document}\n"
    old_body = old_tail[: sp_old_e[0]] if sp_old_e else old_tail

    old_blocks = _split_latex_body_blocks(old_body)
    new_blocks = _split_latex_body_blocks(new_body)

    # Track exact 1-based line ranges of every block in `new_tex` so we can look up per-author colors
    new_block_lines: list[tuple[int, int]] = []
    cur_ln = body_start_line_1b
    for _kind, btxt in new_blocks:
        nl = btxt.count("\n")
        new_block_lines.append((cur_ln, cur_ln + max(0, nl - 1)))
        cur_ln += nl

    author_macro_map: dict[str, tuple[str, str]] = {}  # user -> (macro, hex_color)
    author_macro_specs: list[tuple[str, str, str]] = []
    used_authors: dict[str, dict[str, Any]] = {}

    def _register_author_macro(user: str, color_hint: str) -> str:
        if user not in author_macro_map:
            slot = len(author_macro_specs)
            letter = chr(ord("A") + (slot % 26))
            macro = f"CMadd{letter}" if slot < 26 else f"CMaddX{letter}"
            color_hex = color_hint or _AUTHOR_PALETTE_HEX[slot % len(_AUTHOR_PALETTE_HEX)]
            author_macro_map[user] = (macro, color_hex)
            author_macro_specs.append((macro, user, color_hex))
        macro, color_hex = author_macro_map[user]
        rec = used_authors.setdefault(user, {"user": user, "color": color_hex, "macro": macro, "blocks": 0})
        rec["blocks"] += 1
        return macro

    def _macro_for_line(ln_no: int, fallback: str = "CMadd") -> str:
        if not multi_author or not line_authors:
            return "CMadd"
        hit = line_authors.get(ln_no)
        if not hit:
            return fallback
        return _register_author_macro(hit[0], hit[1])

    def _macro_for_new_block(block_idx: int) -> str:
        if not multi_author or not line_authors:
            return "CMadd"
        l_start, l_end = new_block_lines[block_idx]
        votes: dict[str, tuple[int, str]] = {}
        for ln_no in range(l_start, l_end + 1):
            hit = line_authors.get(ln_no)
            if hit:
                uname, ucol = hit
                prev_cnt, prev_col = votes.get(uname, (0, ucol))
                votes[uname] = (prev_cnt + 1, prev_col or ucol)
        if not votes:
            return "CMadd"
        best_user, (_cnt, best_col) = max(votes.items(), key=lambda kv: kv[1][0])
        return _register_author_macro(best_user, best_col)

    def _diff_prose_block(otxt: str, ntxt: str, block_idx: int) -> tuple[str, int, int]:
        if not multi_author or not line_authors:
            return _diff_prose_text(otxt, ntxt, add_macro="CMadd")
        l_start, l_end = new_block_lines[block_idx]
        distinct_users = {
            line_authors[ln_no][0]
            for ln_no in range(l_start, l_end + 1)
            if ln_no in line_authors
        }
        if len(distinct_users) <= 1:
            return _diff_prose_text(otxt, ntxt, add_macro=_macro_for_new_block(block_idx))
        # Multiple authors edited different lines within the same prose paragraph: diff line-by-line
        old_lns = otxt.splitlines(keepends=True)
        new_lns = ntxt.splitlines(keepends=True)
        lsm = difflib.SequenceMatcher(None, old_lns, new_lns, autojunk=False)
        pieces: list[str] = []
        aw_sum = 0
        dw_sum = 0
        for ltag, li1, li2, lj1, lj2 in lsm.get_opcodes():
            if ltag == "equal":
                pieces.extend(new_lns[lj1:lj2])
            elif ltag == "insert":
                for lk in range(lj1, lj2):
                    mk, aw, _ = _diff_prose_text("", new_lns[lk], add_macro=_macro_for_line(l_start + lk))
                    pieces.append(mk)
                    aw_sum += aw
            elif ltag == "delete":
                for lk in range(li1, li2):
                    mk, _, dw = _diff_prose_text(old_lns[lk], "")
                    pieces.append(mk)
                    dw_sum += dw
            elif ltag == "replace":
                o_sl = old_lns[li1:li2]
                n_sl = new_lns[lj1:lj2]
                np_ln = min(len(o_sl), len(n_sl))
                for k_i in range(np_ln):
                    mk, aw, dw = _diff_prose_text(o_sl[k_i], n_sl[k_i], add_macro=_macro_for_line(l_start + lj1 + k_i))
                    pieces.append(mk)
                    aw_sum += aw
                    dw_sum += dw
                for k_i in range(np_ln, len(n_sl)):
                    mk, aw, _ = _diff_prose_text("", n_sl[k_i], add_macro=_macro_for_line(l_start + lj1 + k_i))
                    pieces.append(mk)
                    aw_sum += aw
                for k_i in range(np_ln, len(o_sl)):
                    mk, _, dw = _diff_prose_text(o_sl[k_i], "")
                    pieces.append(mk)
                    dw_sum += dw
        return "".join(pieces), aw_sum, dw_sum

    old_keys = [b[1].strip() for b in old_blocks]
    new_keys = [b[1].strip() for b in new_blocks]

    sm = difflib.SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    out_parts: list[str] = []
    total_add = 0
    total_del = 0
    changed_blocks = 0

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(j1, j2):
                out_parts.append(new_blocks[k][1])
        elif tag == "insert":
            changed_blocks += (j2 - j1)
            for k in range(j1, j2):
                kind, txt = new_blocks[k]
                if kind == "prose":
                    marked, aw, _ = _diff_prose_block("", txt, k)
                    total_add += aw
                    out_parts.append(marked)
                elif kind == "heading":
                    macro = _macro_for_new_block(k)
                    marked, aw, _ = _diff_heading_line(txt.split("{", 1)[0] + "{}\n", txt, add_macro=macro)
                    total_add += aw
                    out_parts.append(marked)
                else:
                    total_add += len(re.findall(r"[A-Za-z0-9]+", txt))
                    out_parts.append(txt)
        elif tag == "delete":
            changed_blocks += (i2 - i1)
            for k in range(i1, i2):
                kind, txt = old_blocks[k]
                if kind == "prose":
                    marked, _, dw = _diff_prose_text(txt, "")
                    total_del += dw
                    out_parts.append(marked)
                else:
                    total_del += len(re.findall(r"[A-Za-z0-9]+", txt))
        elif tag == "replace":
            old_slice = old_blocks[i1:i2]
            new_slice = new_blocks[j1:j2]
            changed_blocks += max(len(old_slice), len(new_slice))
            n_pair = min(len(old_slice), len(new_slice))
            for idx in range(n_pair):
                okind, otxt = old_slice[idx]
                nkind, ntxt = new_slice[idx]
                if okind == "prose" and nkind == "prose":
                    marked, aw, dw = _diff_prose_block(otxt, ntxt, j1 + idx)
                    total_add += aw
                    total_del += dw
                    out_parts.append(marked)
                elif okind == "heading" and nkind == "heading":
                    macro = _macro_for_new_block(j1 + idx)
                    marked, aw, dw = _diff_heading_line(otxt, ntxt, add_macro=macro)
                    total_add += aw
                    total_del += dw
                    out_parts.append(marked)
                else:
                    out_parts.append(ntxt)
            for idx in range(n_pair, len(new_slice)):
                nkind, ntxt = new_slice[idx]
                if nkind == "prose":
                    marked, aw, _ = _diff_prose_block("", ntxt, j1 + idx)
                    total_add += aw
                    out_parts.append(marked)
                else:
                    out_parts.append(ntxt)
            for idx in range(n_pair, len(old_slice)):
                okind, otxt = old_slice[idx]
                if okind == "prose":
                    marked, _, dw = _diff_prose_text(otxt, "")
                    total_del += dw
                    out_parts.append(marked)

    rendered_body = "".join(out_parts)
    preamble_snippet = _build_multi_author_macros(author_macro_specs) if (multi_author and author_macro_specs) else _DIFF_PREAMBLE_SNIPPET

    # Inject a compact author color legend cleanly without breaking \twocolumn[...] title blocks
    if multi_author and author_macro_specs:
        chips = " \\quad ".join(
            f"\\{m}{{\\textbf{{{_escape_latex_plain(u)}}}}}"
            for m, u, _c in author_macro_specs
        )
        legend_tex = (
            "\n{\\noindent\\footnotesize\\textbf{[Revision Colors]} "
            + chips
            + " \\quad \\CMdel{Deleted}\\par\\medskip}\n"
        )
        if "\\maketitle" in rendered_body:
            rendered_body = rendered_body.replace("\\maketitle", "\\maketitle" + legend_tex, 1)
        elif "\\begin{abstract}" in rendered_body:
            rendered_body = rendered_body.replace("\\begin{abstract}", legend_tex + "\\begin{abstract}", 1)
        elif not rendered_body.lstrip().startswith("\\twocolumn"):
            rendered_body = legend_tex + rendered_body

    diff_tex = preamble + preamble_snippet + "\\begin{document}" + rendered_body + new_epilogue
    return diff_tex, {
        "added_words": total_add,
        "deleted_words": total_del,
        "changed_blocks": changed_blocks,
        "authors": list(used_authors.values()),
    }


def _latexdiff_is_healthy() -> str | None:
    ld = shutil.which("latexdiff")
    if not ld:
        return None
    # Also require ulem.sty since latexdiff UNDERLINE emits \usepackage{ulem}
    kpse = shutil.which("kpsewhich")
    if kpse:
        try:
            kp = subprocess.run([kpse, "ulem.sty"], capture_output=True, text=True, timeout=4)
            if kp.returncode != 0 or not (kp.stdout or "").strip():
                return None
        except Exception:
            return None
    try:
        p = subprocess.run([ld, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=4)
        if p.returncode == 0:
            return ld
    except Exception:
        pass
    return None


def diff_pdf_path_for(pdf_path: Path) -> Path:
    p = Path(pdf_path).resolve()
    return p.parent / ".paper_viewer" / f"{p.stem}_diff.pdf"


_DIFF_BUILD_LOCKS_GUARD = threading.Lock()
_DIFF_BUILD_LOCKS: dict[str, threading.Lock] = {}


def _get_diff_build_lock(pdf_path: Path) -> threading.Lock:
    key = os.path.normcase(str(Path(pdf_path).resolve()))
    with _DIFF_BUILD_LOCKS_GUARD:
        lk = _DIFF_BUILD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _DIFF_BUILD_LOCKS[key] = lk
        return lk


def build_diff_pdf_for(
    pdf_path: Path,
    *,
    root_tex: Path,
    rev_a: str = "HEAD~1",
    rev_b: str = "WORKTREE",
    engine: str = "auto",
    multi_author: bool = False,
) -> dict[str, Any]:
    """Build a visual Track-Changes Diff PDF (optionally color-coded per collaborator/Git author)."""
    p = Path(pdf_path).resolve()
    with _get_diff_build_lock(p):
        return _build_diff_pdf_locked(
            p,
            root_tex=root_tex,
            rev_a=rev_a,
            rev_b=rev_b,
            engine=engine,
            multi_author=multi_author,
        )


def _build_diff_pdf_locked(
    p: Path,
    *,
    root_tex: Path,
    rev_a: str = "HEAD~1",
    rev_b: str = "WORKTREE",
    engine: str = "auto",
    multi_author: bool = False,
) -> dict[str, Any]:
    root_p = Path(root_tex).resolve()
    work_dir = root_p.parent
    repo_root = _find_confined_git_root(work_dir)
    if repo_root is None:
        return {"ok": False, "error": "当前论文目录未初始化 Git 仓库，无法对比历史版本生成 Diff PDF。"}

    ra = _safe_git_rev(rev_a)
    rb = _safe_git_rev(rev_b, allow_worktree=True)

    old_flat = flatten_tex_at_rev(work_dir, repo_root, root_p.name, ra)
    if not old_flat.strip():
        return {"ok": False, "error": f"未能从版本 `{ra}` 读取主文件 `{root_p.name}`。"}
    new_flat, new_origins = flatten_tex_with_origins(work_dir, repo_root, root_p.name, rb)
    if not new_flat.strip():
        return {"ok": False, "error": f"未能从版本 `{rb}` 读取主文件 `{root_p.name}`。"}

    # Build flat-line -> (user, hex_color) attribution map when multi_author is requested
    flat_line_authors: dict[int, tuple[str, str]] | None = None
    if multi_author:
        collab_edits = load_edits(p)
        blame_edits = git_blame_edits(p, root_p) if repo_root is not None else {"files": {}}
        c_files = collab_edits.get("files") or {}
        b_files = blame_edits.get("files") or {}
        flat_line_authors = {}
        for flat_idx, (orig_rel, orig_ln) in enumerate(new_origins, start=1):
            k = str(orig_ln)
            hit = (c_files.get(orig_rel) or {}).get(k) or (b_files.get(orig_rel) or {}).get(k)
            if isinstance(hit, dict) and hit.get("user"):
                flat_line_authors[flat_idx] = (str(hit["user"]), str(hit.get("color") or ""))

    chosen = (engine or "auto").strip().lower()
    if chosen not in ("auto", "pdflatex", "xelatex", "lualatex"):
        raise ValueError(f"Unsupported engine: {engine!r}")
    if chosen == "auto":
        header_head = "\n".join(ln for ln in new_flat.splitlines()[:120] if not ln.lstrip().startswith("%"))
        chosen = "xelatex" if re.search(r"\\usepackage(?:\[[^\]]*\])?\{(?:xeCJK|fontspec)\}", header_head) else "pdflatex"

    bin_path = shutil.which(chosen)
    if not bin_path:
        return {"ok": False, "error": f"未在系统 PATH 中找到编译器 `{chosen}`。"}

    t0 = time.monotonic()
    diff_engine = "python-multi-author-diff" if multi_author else "python-latex-diff"
    stats: dict[str, Any] = {"added_words": 0, "deleted_words": 0, "changed_blocks": 0, "authors": []}

    with tempfile.TemporaryDirectory(prefix="chengmen_diff_") as td:
        tmp_dir = Path(td)
        old_file = tmp_dir / "old_flat.tex"
        new_file = tmp_dir / "new_flat.tex"
        diff_file = tmp_dir / "diff_build.tex"
        old_file.write_text(old_flat, encoding="utf-8")
        new_file.write_text(new_flat, encoding="utf-8")

        ld_bin = None if multi_author else _latexdiff_is_healthy()
        used_ld = False
        if ld_bin:
            try:
                ldp = subprocess.run(
                    [ld_bin, "--encoding=utf8", "--math-markup=coarse", str(old_file), str(new_file)],
                    cwd=str(tmp_dir),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=25,
                )
                if ldp.returncode == 0 and "\\begin{document}" in (ldp.stdout or ""):
                    diff_file.write_text(ldp.stdout, encoding="utf-8")
                    diff_engine = "latexdiff"
                    used_ld = True
                    _, stats = build_python_latex_diff(old_flat, new_flat)
            except Exception:
                used_ld = False

        if not used_ld:
            diff_tex, stats = build_python_latex_diff(
                old_flat,
                new_flat,
                multi_author=multi_author,
                line_authors=flat_line_authors,
            )
            diff_file.write_text(diff_tex, encoding="utf-8")

        # Copy prebuilt .bbl if present so citations resolve immediately without extra bibtex delay
        orig_bbl = work_dir / f"{root_p.stem}.bbl"
        if orig_bbl.is_file():
            try:
                shutil.copy2(orig_bbl, tmp_dir / "diff_build.bbl")
            except OSError:
                pass
        # Copy .bib files for fallback bibtex if needed
        for bf in work_dir.glob("*.bib"):
            try:
                shutil.copy2(bf, tmp_dir / bf.name)
            except OSError:
                pass

        # Hardened TeX environment pointing TEXINPUTS/BSTINPUTS at manuscript dir so figures & styles resolve
        env = dict(os.environ)
        sep = os.pathsep
        tex_prefix = f"{work_dir}{os.sep}//{sep}{work_dir}{sep}"
        env["TEXINPUTS"] = tex_prefix + env.get("TEXINPUTS", "")
        env["BSTINPUTS"] = tex_prefix + env.get("BSTINPUTS", "")
        env["BIBINPUTS"] = tex_prefix + env.get("BIBINPUTS", "")
        env["openin_any"] = "p"
        env["openout_any"] = "p"
        env["shell_escape"] = "f"

        cmd = [bin_path, "-no-shell-escape", "-interaction=nonstopmode", "diff_build.tex"]
        proc_rc = 0
        log_tail = ""
        try:
            for pass_idx in range(2):
                cp = subprocess.run(
                    cmd,
                    cwd=str(tmp_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=55,
                )
                proc_rc = cp.returncode
                log_p = tmp_dir / "diff_build.log"
                log_txt = log_p.read_text(encoding="utf-8", errors="replace") if log_p.is_file() else (cp.stdout or "")
                log_tail = "\n".join(log_txt.splitlines()[-45:])
                if pass_idx == 0 and not (tmp_dir / "diff_build.bbl").is_file():
                    bib_bin = shutil.which("bibtex")
                    if bib_bin and (tmp_dir / "diff_build.aux").is_file():
                        aux_txt = (tmp_dir / "diff_build.aux").read_text(encoding="utf-8", errors="replace")
                        if "\\bibdata{" in aux_txt:
                            subprocess.run(
                                [bib_bin, "diff_build"],
                                cwd=str(tmp_dir),
                                env=env,
                                stdin=subprocess.DEVNULL,
                                capture_output=True,
                                timeout=20,
                            )
                if pass_idx == 0 and proc_rc != 0 and not (tmp_dir / "diff_build.pdf").is_file():
                    break
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"{chosen} 编译 Diff PDF 超时（>55s）。", "diff_engine": diff_engine}

        built_pdf = tmp_dir / "diff_build.pdf"
        if not built_pdf.is_file():
            return {
                "ok": False,
                "error": f"Diff PDF 生成失败（{chosen} rc={proc_rc}）。",
                "diff_engine": diff_engine,
                "log_tail": log_tail,
            }

        out_pdf = diff_pdf_path_for(p)
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out_pdf.parent / f".{out_pdf.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            shutil.copy2(built_pdf, tmp_out)
            os.replace(tmp_out, out_pdf)
        finally:
            if tmp_out.exists():
                try:
                    tmp_out.unlink()
                except OSError:
                    pass

    page_count = 0
    pdf_bytes = out_pdf.read_bytes()
    pv_mod = sys.modules.get("paper_viewer")
    mupdf_lock = getattr(pv_mod, "_mupdf_lock", None) if pv_mod is not None else None
    if mupdf_lock is not None:
        with mupdf_lock:
            with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
                page_count = len(doc)
    else:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            page_count = len(doc)

    elapsed = round(time.monotonic() - t0, 2)
    return {
        "ok": True,
        "diff_pdf_path": str(out_pdf.resolve()),
        "diff_pdf_name": out_pdf.name,
        "rev_a": ra,
        "rev_b": rb,
        "engine": chosen,
        "diff_engine": diff_engine,
        "page_count": page_count,
        "elapsed_sec": elapsed,
        "added_words": stats["added_words"],
        "deleted_words": stats["deleted_words"],
        "changed_blocks": stats["changed_blocks"],
        "multi_author": bool(multi_author),
        "authors": stats.get("authors") or [],
        "returncode": proc_rc,
    }


# =============================================================================
# 3b. Per-Author Edit Attribution Ledger & Offline `git blame` Fallback
# =============================================================================

def edits_path_for(pdf_path: Path | str) -> Path:
    p = Path(pdf_path).resolve()
    pv = p.parent / ".paper_viewer"
    if pv.is_dir():
        return pv / f"{p.stem}.edits.json"
    return p.parent / ".paper_viewer" / f"{p.stem}.edits.json"


def _summarize_edits_payload(raw_files: dict[str, Any], author_colors: dict[str, str], *, source: str = "collab", updated_at: str = "") -> dict[str, Any]:
    counts: dict[str, dict[str, Any]] = {}
    used_colors = set(author_colors.values())
    color_idx = 0

    def _color_for(user: str, hint: str = "") -> str:
        nonlocal color_idx
        if hint:
            author_colors.setdefault(user, hint)
            return hint
        if user in author_colors:
            return author_colors[user]
        for c in _AUTHOR_PALETTE_HEX:
            if c not in used_colors:
                used_colors.add(c)
                author_colors[user] = c
                return c
        c = _AUTHOR_PALETTE_HEX[color_idx % len(_AUTHOR_PALETTE_HEX)]
        color_idx += 1
        author_colors[user] = c
        return c

    clean_files: dict[str, dict[str, dict[str, Any]]] = {}
    for rel, lmap in (raw_files or {}).items():
        if not isinstance(lmap, dict):
            continue
        out_lmap: dict[str, dict[str, Any]] = {}
        for ln_key, entry in lmap.items():
            if not isinstance(entry, dict) or not entry.get("user"):
                continue
            u = str(entry["user"]).strip()[:40]
            if not u:
                continue
            col = _color_for(u, str(entry.get("color") or "").strip())
            out_lmap[str(ln_key)] = {
                "user": u,
                "color": col,
                "ts": entry.get("ts") or 0,
                "rev": entry.get("rev") or 0,
            }
            rec = counts.setdefault(u, {"user": u, "color": col, "lineCount": 0, "files": set()})
            rec["lineCount"] += 1
            rec["files"].add(rel)
        if out_lmap:
            clean_files[rel] = out_lmap

    authors = sorted(
        (
            {"user": r["user"], "color": r["color"], "lineCount": r["lineCount"], "files": sorted(r["files"])}
            for r in counts.values()
        ),
        key=lambda x: (-x["lineCount"], x["user"]),
    )
    return {
        "ok": True,
        "source": source,
        "updatedAt": updated_at,
        "authors": authors,
        "files": clean_files,
    }


def load_edits(pdf_path: Path | str) -> dict[str, Any]:
    ep = edits_path_for(pdf_path)
    if not ep.is_file():
        return {"ok": True, "source": "collab", "updatedAt": "", "authors": [], "files": {}}
    try:
        raw = json.loads(ep.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"ok": True, "source": "collab", "updatedAt": "", "authors": [], "files": {}}
        return _summarize_edits_payload(
            raw.get("files") or {},
            dict(raw.get("authorColors") or {}),
            source="collab",
            updated_at=str(raw.get("updatedAt") or ""),
        )
    except Exception:
        return {"ok": True, "source": "collab", "updatedAt": "", "authors": [], "files": {}}


def clear_edits(pdf_path: Path | str, *, rel_path: str | None = None) -> dict[str, Any]:
    ep = edits_path_for(pdf_path)
    if not ep.is_file():
        return {"ok": True, "source": "collab", "updatedAt": "", "authors": [], "files": {}}
    try:
        raw = json.loads(ep.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {"version": 1, "authorColors": {}, "files": {}}
    except Exception:
        raw = {"version": 1, "authorColors": {}, "files": {}}
    files = raw.get("files") if isinstance(raw.get("files"), dict) else {}
    if rel_path:
        clean_rel = str(rel_path).strip().replace("\\", "/")
        files.pop(clean_rel, None)
    else:
        files = {}
    raw["files"] = files
    raw["updatedAt"] = _now_iso()
    ep.parent.mkdir(parents=True, exist_ok=True)
    tmp = ep.with_suffix(f".edits.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ep)
    return _summarize_edits_payload(files, dict(raw.get("authorColors") or {}), source="collab", updated_at=raw["updatedAt"])


def git_blame_edits(pdf_path: Path | str, root_tex: Path | str) -> dict[str, Any]:
    """Compute per-line author attribution across project .tex files using `git blame --line-porcelain`."""
    root_p = Path(root_tex).resolve()
    work_dir = root_p.parent
    repo_root = _find_confined_git_root(work_dir)
    if repo_root is None:
        return {"ok": False, "source": "git_blame", "error": "当前论文目录未初始化 Git 仓库", "authors": [], "files": {}}

    tex_files: list[Path] = []
    for p in sorted(work_dir.rglob("*.tex")):
        rel_parts = p.relative_to(work_dir).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        tex_files.append(p)
        if len(tex_files) >= 40:
            break

    raw_files: dict[str, dict[str, dict[str, Any]]] = {}
    author_colors: dict[str, str] = {}
    # Seed colors from existing collab edits if available for visual consistency
    ep = edits_path_for(pdf_path)
    if ep.is_file():
        try:
            existing = json.loads(ep.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and isinstance(existing.get("authorColors"), dict):
                author_colors.update({str(k): str(v) for k, v in existing["authorColors"].items()})
        except Exception:
            pass

    local_git_user = ""
    try:
        un_p = _run_git(repo_root, ["config", "user.name"], timeout=4)
        if un_p.returncode == 0 and (un_p.stdout or "").strip():
            local_git_user = un_p.stdout.strip()[:40]
    except Exception:
        local_git_user = ""

    for tf in tex_files:
        rel_w = tf.relative_to(work_dir).as_posix()
        try:
            repo_rel = _repo_rel_for(work_dir, repo_root, rel_w)
        except ValueError:
            continue
        bp = _run_git(repo_root, ["blame", "--line-porcelain", "--", repo_rel], timeout=8)
        if bp.returncode != 0 or not bp.stdout:
            continue
        lmap: dict[str, dict[str, Any]] = {}
        cur_ln: int | None = None
        cur_author = ""
        cur_ts = 0
        commit_authors: dict[str, tuple[str, int]] = {}
        cur_sha = ""
        for bln in bp.stdout.splitlines():
            if bln.startswith("\t"):
                if cur_ln is not None and cur_author:
                    resolved_user = (local_git_user or "Local") if cur_author == "Not Committed Yet" else cur_author
                    lmap[str(cur_ln)] = {"user": resolved_user, "ts": cur_ts * 1000, "rev": 0}
                cur_ln = None
                continue
            m_hdr = re.match(r"^([0-9a-f]{40})\s+\d+\s+(\d+)", bln)
            if m_hdr:
                cur_sha = m_hdr.group(1)
                cur_ln = int(m_hdr.group(2))
                if cur_sha in commit_authors:
                    cur_author, cur_ts = commit_authors[cur_sha]
                else:
                    cur_author = ""
                    cur_ts = 0
            elif bln.startswith("author "):
                cur_author = bln[7:].strip()[:40]
            elif bln.startswith("author-time "):
                try:
                    cur_ts = int(bln[12:].strip())
                except ValueError:
                    cur_ts = 0
                if cur_sha and cur_author:
                    commit_authors[cur_sha] = (cur_author, cur_ts)
        if lmap:
            raw_files[rel_w] = lmap

    return _summarize_edits_payload(raw_files, author_colors, source="git_blame", updated_at=_now_iso())


def manage_edits(
    pdf_path: Path | str,
    *,
    root_tex: Path | str | None = None,
    action: str = "get",
    rel_path: str | None = None,
) -> dict[str, Any]:
    act = (action or "get").strip().lower()
    if act == "get":
        return load_edits(pdf_path)
    if act == "clear":
        return clear_edits(pdf_path, rel_path=rel_path)
    if act == "git_blame":
        if not root_tex:
            return {"ok": False, "error": "未找到对应的 .tex 主文件"}
        return git_blame_edits(pdf_path, root_tex)
    raise ValueError(f"Unsupported edits action: {action!r}")


# =============================================================================
# 4. One-Click LAN Collab Room Manager (spawns & manages collab_server/server.mjs)
# =============================================================================

import atexit  # noqa: E402
import http.client  # noqa: E402
import queue  # noqa: E402
import sys  # noqa: E402
import urllib.parse  # noqa: E402


def _build_links_by_ip(
    room_id: str,
    tokens: dict[str, str],
    port: int,
    lan_ips: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    rid_q = urllib.parse.quote(room_id, safe="")
    out: dict[str, dict[str, str]] = {}
    ips = [str(x.get("ip") or "").strip() for x in (lan_ips or []) if isinstance(x, dict)]
    if "127.0.0.1" not in ips:
        ips.append("127.0.0.1")
    for ip in ips:
        if not ip:
            continue
        base = f"http://{ip}:{port}/r/{rid_q}"
        out[ip] = {
            role: f"{base}?token={tok}"
            for role, tok in (tokens or {}).items()
            if isinstance(tok, str) and tok
        }
    return out


def _firewall_hint_for(port: int) -> str:
    if os.name == "nt":
        return (
            f'netsh advfirewall firewall add rule name="Chengmen Collab {port}" '
            f"dir=in action=allow protocol=TCP localport={port}"
        )
    return f"sudo ufw allow {port}/tcp"


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok) and exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _is_collab_server_pid(pid: int) -> bool:
    """Verify `pid` is actually a Chengmen collab_server Node process before killing it."""
    if not _is_pid_alive(pid):
        return False
    try:
        if os.name == "nt":
            proc = subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' -ErrorAction SilentlyContinue; if ($p) {{ $p.CommandLine }}",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            cmd = (proc.stdout or "").strip().lower()
            if proc.returncode == 0 and cmd:
                return ("server.mjs" in cmd) or ("collab_server" in cmd)
            return False
        proc_cmd = Path(f"/proc/{int(pid)}/cmdline")
        if proc_cmd.is_file():
            cmd = proc_cmd.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").lower()
            return ("server.mjs" in cmd) or ("collab_server" in cmd)
        ps_p = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "args="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
        )
        cmd = (ps_p.stdout or "").strip().lower()
        return bool(cmd) and (("server.mjs" in cmd) or ("collab_server" in cmd))
    except Exception:
        return False


class _LanStoreFileLock:
    """Cross-process advisory lock file guarding lan_server.json lifecycle transitions."""

    def __init__(self, store_dir: Path, timeout: float = 8.0) -> None:
        self._lock_path = Path(store_dir).resolve() / ".lan_server.lock"
        self._timeout = max(0.5, float(timeout))
        self._acquired = False

    def __enter__(self) -> "_LanStoreFileLock":
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                fd = os.open(str(self._lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                try:
                    os.write(fd, f"{os.getpid()}:{time.time():.3f}\n".encode("ascii"))
                finally:
                    os.close(fd)
                self._acquired = True
                return self
            except FileExistsError:
                try:
                    st1 = self._lock_path.stat()
                    if (time.time() - st1.st_mtime) > 25.0:
                        st2 = self._lock_path.stat()
                        if st2.st_mtime == st1.st_mtime:
                            self._lock_path.unlink()
                            continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.03)
            except OSError:
                return self

    def __exit__(self, *_exc: Any) -> None:
        if self._acquired:
            try:
                self._lock_path.unlink()
            except OSError:
                pass


def _get_sidecar_parent_pid() -> int:
    raw = str(os.environ.get("CHENGMEN_SIDECAR_PID") or "").strip()
    if raw.isdigit():
        val = int(raw)
        if val > 0:
            return val
    return 0


_COLLAB_SERVER_HASH_FILES = (
    "server.mjs",
    "collab_engine.mjs",
    "ws_lite.mjs",
    "rooms.mjs",
    "sandbox_compiler.mjs",
)


def compute_collab_server_code_hash(collab_dir: Path | str | None = None) -> str:
    """Compute deterministic 12-char SHA-256 fingerprint matching collab_server/server.mjs."""
    base = Path(collab_dir).resolve() if collab_dir else (Path(__file__).resolve().parent / "collab_server")
    h = hashlib.sha256()
    for fn in _COLLAB_SERVER_HASH_FILES:
        h.update(fn.encode("utf-8"))
        h.update(b"\x00")
        fp = base / fn
        try:
            h.update(fp.read_bytes())
        except OSError:
            h.update(b"missing")
        h.update(b"\x00")
    return h.hexdigest()[:12]


class LanRoomManager:
    """Thread-safe lifecycle manager for a local one-click LAN collab_server instance.

    Persists runtime state in `lan_server.json` so hot-reloaded `mcp_server.py`
    workers seamlessly re-attach to an already-running `collab_server` without
    disconnecting active collaborators.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[Any] | None = None
        self._detached_pid: int = 0
        self._parent_pid: int = 0
        self._store_dir: Path | None = None
        self._port: int = 0
        self._host: str = "0.0.0.0"
        self._admin_token: str = ""
        self._primary_ip: str = "127.0.0.1"
        self._lan_ips: list[dict[str, Any]] = []
        self._sandbox_mode: str = "local"
        self._server_code_hash: str = ""
        self._last_upgrade_restart_at: float = 0.0
        self._rooms: dict[str, dict[str, Any]] = {}  # abs_pdf_str -> room info
        self._active_pdf: str = ""

    def _resolve_store_dir(self, data_dir: Path | str | None = None) -> Path:
        if data_dir:
            return Path(data_dir).resolve()
        if self._store_dir is not None:
            return self._store_dir
        return Path.home() / ".chengmen_collab_server"

    @staticmethod
    def _probe_healthz(port: int, admin_token: str = "") -> dict[str, Any] | None:
        if not isinstance(port, int) or port <= 0 or port > 65535:
            return None
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
        try:
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return None
            data = json.loads(raw)
            if not isinstance(data, dict) or not data.get("ok") or data.get("service") != "chengmen-collab-server":
                return None
            if admin_token:
                conn.request("GET", "/api/rooms", headers={"X-Admin-Token": admin_token})
                r2 = conn.getresponse()
                raw2 = r2.read().decode("utf-8", errors="replace")
                if r2.status != 200:
                    return None
                d2 = json.loads(raw2)
                if not isinstance(d2, dict) or not d2.get("ok"):
                    return None
            return data
        except Exception:
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _terminate_pid(pid: int) -> None:
        if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
            return
        if not _is_collab_server_pid(pid):
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    timeout=3,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                os.kill(pid, 15)
        except Exception:
            pass

    @classmethod
    def _terminate_and_wait_pid(cls, pid: int, timeout_s: float = 3.0) -> None:
        if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
            return
        cls._terminate_pid(pid)
        deadline = time.monotonic() + max(0.2, float(timeout_s))
        while time.monotonic() < deadline:
            if not _is_pid_alive(pid):
                return
            time.sleep(0.05)
        if os.name != "nt" and _is_pid_alive(pid):
            try:
                os.kill(pid, 9)
            except Exception:
                pass
            end_k = time.monotonic() + 0.5
            while time.monotonic() < end_k and _is_pid_alive(pid):
                time.sleep(0.05)

    def _is_alive_locked(self) -> bool:
        if self._proc is not None:
            return self._proc.poll() is None
        if self._detached_pid > 0 and self._port > 0:
            if not _is_pid_alive(self._detached_pid):
                return False
            health = self._probe_healthz(self._port, self._admin_token)
            if not health:
                return False
            if isinstance(health.get("lanIps"), list):
                self._lan_ips = list(health["lanIps"])
            if health.get("primaryIp"):
                self._primary_ip = str(health["primaryIp"])
            self._server_code_hash = str(health.get("serverCodeHash") or "")
            return True
        return False

    def _reset_locked(self) -> None:
        self._proc = None
        self._detached_pid = 0
        self._parent_pid = 0
        self._port = 0
        self._admin_token = ""
        self._server_code_hash = ""
        self._rooms.clear()
        self._active_pdf = ""

    def _save_runtime_manifest_locked(self, store_dir: Path) -> None:
        pid = self._proc.pid if self._proc is not None else self._detached_pid
        if pid <= 0 or self._port <= 0:
            return
        try:
            store_dir.mkdir(parents=True, exist_ok=True)
            manifest = {
                "version": 1,
                "pid": pid,
                "parent_pid": self._parent_pid,
                "host": self._host,
                "port": self._port,
                "admin_token": self._admin_token,
                "sandbox_mode": self._sandbox_mode,
                "server_code_hash": self._server_code_hash,
                "primary_ip": self._primary_ip,
                "lan_ips": list(self._lan_ips),
                "rooms": dict(self._rooms),
                "active_pdf": self._active_pdf,
                "updated_at": _now_iso(),
            }
            mf_path = store_dir / "lan_server.json"
            tmp = store_dir / f"lan_server.json.tmp.{os.getpid()}"
            tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, mf_path)
            (store_dir / "lan_server.pid").write_text(str(pid), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _clear_runtime_manifest_files(store_dir: Path | None) -> None:
        if store_dir is None:
            return
        for fname in ("lan_server.json", "lan_server.pid"):
            try:
                (store_dir / fname).unlink(missing_ok=True)
            except Exception:
                pass

    def _try_reattach_locked(self, data_dir: Path | str | None = None) -> bool:
        store_dir = self._resolve_store_dir(data_dir)
        mf_path = store_dir / "lan_server.json"
        if not mf_path.is_file():
            return False
        try:
            raw = json.loads(mf_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return False
            pid = int(raw.get("pid") or 0)
            port = int(raw.get("port") or 0)
            admin_token = str(raw.get("admin_token") or "")
            parent_pid = int(raw.get("parent_pid") or 0)
        except Exception:
            return False
        if pid <= 0 or port <= 0 or not admin_token:
            return False
        # If the old collab_server is bound to a dead parent Sidecar (e.g., full plugin upgrade),
        # do NOT attach to a doomed server that is about to exit within <=3s.
        if parent_pid > 0 and not _is_pid_alive(parent_pid):
            return False
        if not _is_pid_alive(pid):
            self._clear_runtime_manifest_files(store_dir)
            return False
        health = self._probe_healthz(port, admin_token)
        if not health:
            return False
        self._proc = None
        self._detached_pid = pid
        self._parent_pid = parent_pid
        self._store_dir = store_dir
        self._host = str(raw.get("host") or "0.0.0.0")
        self._port = port
        self._admin_token = admin_token
        self._sandbox_mode = str(health.get("sandboxMode") or raw.get("sandbox_mode") or "local")
        self._server_code_hash = str(health.get("serverCodeHash") or "")
        self._primary_ip = str(health.get("primaryIp") or raw.get("primary_ip") or "127.0.0.1")
        self._lan_ips = list(health.get("lanIps") or raw.get("lan_ips") or [])
        rooms = raw.get("rooms")
        self._rooms = dict(rooms) if isinstance(rooms, dict) else {}
        self._active_pdf = str(raw.get("active_pdf") or "")
        return True

    def _find_room_key_locked(self, pdf_path: Path | str | None) -> tuple[str, dict[str, Any] | None]:
        if not pdf_path:
            return "", None
        try:
            abs_str = str(Path(pdf_path).resolve())
        except Exception:
            abs_str = str(pdf_path)
        if abs_str in self._rooms:
            return abs_str, self._rooms[abs_str]
        target_norm = norm_path_key(abs_str)
        for k, room in self._rooms.items():
            if norm_path_key(k) == target_norm:
                return k, room
            rp = str((room or {}).get("pdfPath") or "")
            if rp and norm_path_key(rp) == target_norm:
                return k, room
        return "", None

    def _list_shared_rooms_locked(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k, room in self._rooms.items():
            if not isinstance(room, dict):
                continue
            rp = str(room.get("pdfPath") or k)
            rid = str(room.get("roomId") or "")
            out.append({
                "room_id": rid,
                "title": str(room.get("title") or rid),
                "pdf_path": rp,
                "pdf_name": Path(rp).name if rp else rid,
            })
        return out

    def _format_room_payload_locked(self, pdf_key: str) -> dict[str, Any]:
        _, room = self._find_room_key_locked(pdf_key)
        if not room and self._active_pdf:
            _, room = self._find_room_key_locked(self._active_pdf)
        if not room and self._rooms:
            room = next(iter(self._rooms.values()))
        links_by_ip = (
            _build_links_by_ip(
                str(room.get("roomId") or ""),
                room.get("tokens") or {},
                self._port,
                self._lan_ips,
            )
            if room
            else {}
        )
        primary_links = links_by_ip.get(self._primary_ip) or links_by_ip.get("127.0.0.1") or {}
        room_id = str(room.get("roomId") or "") if room else ""
        rid_q = urllib.parse.quote(room_id, safe="") if room_id else ""
        owner_tok = str((room.get("tokens") or {}).get("owner") or "") if room else ""
        return {
            "ok": True,
            "running": True,
            "server_running": True,
            "current_pdf_shared": True,
            "host": self._host,
            "port": self._port,
            "sandbox_mode": self._sandbox_mode,
            "primary_ip": self._primary_ip,
            "lan_ips": list(self._lan_ips),
            "room_id": room_id,
            "room_title": str(room.get("title") or room_id) if room else "",
            "pdf_path": str(room.get("pdfPath") or "") if room else "",
            "invite_links": primary_links,
            "links_by_ip": links_by_ip,
            "local_ws_url": f"ws://127.0.0.1:{self._port}/r/{rid_q}/ws" if rid_q else "",
            "local_api_base": f"http://127.0.0.1:{self._port}/r/{rid_q}/api" if rid_q else "",
            "owner_token": owner_tok,
            "role": "owner",
            "firewall_cmd": _firewall_hint_for(self._port),
            "server_code_hash": self._server_code_hash,
            "shared_rooms": self._list_shared_rooms_locked(),
        }

    def _flush_running_locked(self, timeout: float = 1.5) -> bool:
        """Best-effort flush of dirty OT buffers on the live collab_server before termination."""
        if self._port <= 0 or not self._admin_token:
            return False
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=max(0.4, float(timeout)))
        try:
            conn.request("POST", "/api/admin/flush", headers={"X-Admin-Token": self._admin_token})
            resp = conn.getresponse()
            resp.read()
            return resp.status == 200
        except Exception:
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _maybe_hot_upgrade_server_locked(
        self,
        store_dir: Path,
        preferred_pdf: Path | str | None = None,
    ) -> bool:
        """Seamlessly restart an outdated collab_server process while preserving port, rooms, and tokens."""
        expected_hash = compute_collab_server_code_hash()
        if not expected_hash or self._server_code_hash == expected_hash:
            return False
        now_m = time.monotonic()
        if self._last_upgrade_restart_at > 0 and (now_m - self._last_upgrade_restart_at) < 30.0:
            return False
        server_mjs = Path(__file__).resolve().parent / "collab_server" / "server.mjs"
        if not server_mjs.is_file() or not shutil.which("node"):
            return False

        # Collect live shared PDFs (preferred/active first) so all active rooms survive upgrade
        ordered_pdfs: list[Path] = []
        seen_keys: set[str] = set()
        candidates: list[str] = []
        if preferred_pdf:
            candidates.append(str(preferred_pdf))
        if self._active_pdf:
            candidates.append(self._active_pdf)
        for k, r in self._rooms.items():
            rp = str((r or {}).get("pdfPath") or k)
            if rp:
                candidates.append(rp)
        for raw_p in candidates:
            try:
                p = Path(raw_p).resolve()
            except OSError:
                continue
            if not p.is_file():
                continue
            nk = norm_path_key(p)
            if nk in seen_keys:
                continue
            # Only preserve PDFs that were already shared (or the explicitly preferred_pdf if already shared)
            matched_k, matched_room = self._find_room_key_locked(p)
            if matched_room is not None:
                seen_keys.add(nk)
                ordered_pdfs.append(p)
        if not ordered_pdfs:
            return False

        prev_port = self._port if self._port > 0 else 8790
        prev_host = self._host or "0.0.0.0"
        prev_active = self._active_pdf
        prev_pid = self._proc.pid if self._proc is not None else self._detached_pid
        self._last_upgrade_restart_at = now_m

        # Flush any buffered OT edits before terminating outdated server
        self._flush_running_locked(timeout=1.5)

        # Terminate outdated server without clearing room_tokens_vault.json or losing extra rooms in collab_rooms.json
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
        elif prev_pid > 0:
            self._terminate_and_wait_pid(prev_pid, timeout_s=3.0)
        self._clear_runtime_manifest_files(store_dir)
        self._reset_locked()

        primary_pdf = ordered_pdfs[0]
        try:
            boot_res = self.start(
                primary_pdf,
                port=prev_port,
                host=prev_host,
                data_dir=store_dir,
                preserve_pdfs=ordered_pdfs,
            )
        except Exception:
            return False
        if not boot_res or not boot_res.get("running"):
            return False
        for extra_pdf in ordered_pdfs[1:]:
            try:
                self._register_room_on_running_locked(extra_pdf)
            except Exception:
                pass
        if prev_active:
            mk, mr = self._find_room_key_locked(prev_active)
            if mr is not None:
                self._active_pdf = mk
                self._save_runtime_manifest_locked(store_dir)
        return True

    def _sync_rooms_from_manifest_and_server_locked(
        self,
        data_dir: Path | str | None = None,
        *,
        query_server: bool = False,
    ) -> list[str] | None:
        """Keep in-memory room map synced with other processes sharing the same collab_server."""
        store_dir = self._resolve_store_dir(data_dir)
        cur_pid = self._proc.pid if self._proc is not None else self._detached_pid
        mf_path = store_dir / "lan_server.json"
        if mf_path.is_file():
            try:
                raw = json.loads(mf_path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw, dict)
                    and int(raw.get("port") or 0) == self._port
                    and (cur_pid <= 0 or int(raw.get("pid") or 0) == cur_pid)
                ):
                    disk_rooms = raw.get("rooms")
                    if isinstance(disk_rooms, dict):
                        self._rooms = dict(disk_rooms)
                    if raw.get("active_pdf") and not self._active_pdf:
                        self._active_pdf = str(raw["active_pdf"])
            except Exception:
                pass
        if not query_server or self._port <= 0 or not self._admin_token:
            return None
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=2.0)
        try:
            conn.request("GET", "/api/rooms", headers={"X-Admin-Token": self._admin_token})
            resp = conn.getresponse()
            raw_txt = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return None
            data = json.loads(raw_txt)
            if not isinstance(data, dict) or not data.get("ok") or not isinstance(data.get("rooms"), list):
                return None
            live_ids = [
                str(r.get("roomId") or "").strip()
                for r in data["rooms"]
                if isinstance(r, dict) and str(r.get("roomId") or "").strip()
            ]
            live_set = set(live_ids)
            # Prune stale entries from self._rooms that no longer exist on the live server
            for k in list(self._rooms.keys()):
                rid = str((self._rooms.get(k) or {}).get("roomId") or "").strip()
                if rid and rid not in live_set:
                    self._rooms.pop(k, None)
            return live_ids
        except Exception:
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def status(
        self,
        pdf_path: Path | str | None = None,
        *,
        data_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if not self._is_alive_locked():
                self._reset_locked()
                if not self._try_reattach_locked(data_dir):
                    return {
                        "ok": True,
                        "running": False,
                        "server_running": False,
                        "current_pdf_shared": False,
                        "port": 8790,
                        "primary_ip": "",
                        "lan_ips": [],
                        "shared_rooms": [],
                    }
            else:
                self._sync_rooms_from_manifest_and_server_locked(data_dir, query_server=False)
            store_dir = self._resolve_store_dir(data_dir)
            self._maybe_hot_upgrade_server_locked(store_dir, preferred_pdf=pdf_path)
            if not self._is_alive_locked():
                self._reset_locked()
                return {
                    "ok": True,
                    "running": False,
                    "server_running": False,
                    "current_pdf_shared": False,
                    "port": 8790,
                    "primary_ip": "",
                    "lan_ips": [],
                    "shared_rooms": [],
                }
            if pdf_path:
                matched_key, room = self._find_room_key_locked(pdf_path)
                if not room:
                    return {
                        "ok": True,
                        "running": False,
                        "server_running": True,
                        "current_pdf_shared": False,
                        "host": self._host,
                        "port": self._port,
                        "primary_ip": self._primary_ip,
                        "lan_ips": list(self._lan_ips),
                        "firewall_cmd": _firewall_hint_for(self._port),
                        "server_code_hash": self._server_code_hash,
                        "shared_rooms": self._list_shared_rooms_locked(),
                    }
                return self._format_room_payload_locked(matched_key)
            return self._format_room_payload_locked(self._active_pdf)

    def _register_room_on_running_locked(self, abs_pdf: Path, *, rotate_tokens: bool = False) -> dict[str, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        try:
            body_obj: dict[str, Any] = {"pdfPath": str(abs_pdf)}
            if rotate_tokens:
                body_obj["rotateTokens"] = True
            body = json.dumps(body_obj).encode("utf-8")
            conn.request(
                "POST",
                "/api/rooms",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Admin-Token": self._admin_token,
                },
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if resp.status != 200 or not data.get("ok"):
                raise RuntimeError(data.get("error") or f"Failed to create room (HTTP {resp.status})")
            if isinstance(data.get("lanIps"), list):
                self._lan_ips = data["lanIps"]
            if data.get("primaryIp"):
                self._primary_ip = str(data["primaryIp"])
            room_obj = dict(data.get("room") or {})
            room_obj["tokens"] = dict(data.get("tokens") or {})
            pdf_key = str(abs_pdf)
            self._rooms[pdf_key] = room_obj
            self._active_pdf = pdf_key
            if self._store_dir is not None:
                self._save_runtime_manifest_locked(self._store_dir)
            return self._format_room_payload_locked(pdf_key)
        finally:
            conn.close()

    def rotate_tokens(
        self,
        pdf_path: Path | str,
        *,
        data_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        abs_pdf = Path(pdf_path).resolve()
        if not abs_pdf.is_file():
            raise FileNotFoundError(f"PDF not found: {abs_pdf}")
        with self._lock:
            store_dir = self._resolve_store_dir(data_dir)
            if not self._is_alive_locked():
                self._reset_locked()
                self._try_reattach_locked(store_dir)
            if not self._is_alive_locked():
                return {"ok": False, "running": False, "error": "当前局域网协同房间未在运行，无法刷新链接令牌。"}
            self._sync_rooms_from_manifest_and_server_locked(store_dir, query_server=False)
            return self._register_room_on_running_locked(abs_pdf, rotate_tokens=True)

    def start(
        self,
        pdf_path: Path | str,
        *,
        port: int = 8790,
        host: str = "0.0.0.0",
        data_dir: Path | str | None = None,
        preserve_pdfs: list[Path | str] | None = None,
    ) -> dict[str, Any]:
        abs_pdf = Path(pdf_path).resolve()
        if not abs_pdf.is_file():
            raise FileNotFoundError(f"PDF not found: {abs_pdf}")
        bind_host = host if host in ("0.0.0.0", "127.0.0.1") else "0.0.0.0"
        req_port = int(port) if isinstance(port, int) and not isinstance(port, bool) and 0 <= port <= 65535 else 8790

        node_bin = shutil.which("node")
        if not node_bin:
            return {"ok": False, "running": False, "error": "未找到 Node.js (node)，请先安装 Node 18+ 后再一键开房。"}

        server_mjs = Path(__file__).resolve().parent / "collab_server" / "server.mjs"
        if not server_mjs.is_file():
            return {"ok": False, "running": False, "error": f"未找到协同服务端脚本: {server_mjs}"}

        with self._lock:
            store_dir = self._resolve_store_dir(data_dir)
            with _LanStoreFileLock(store_dir):
                return self._start_under_locks(
                    abs_pdf,
                    bind_host=bind_host,
                    req_port=req_port,
                    node_bin=node_bin,
                    server_mjs=server_mjs,
                    store_dir=store_dir,
                    preserve_pdfs=preserve_pdfs,
                )

    def _start_under_locks(
        self,
        abs_pdf: Path,
        *,
        bind_host: str,
        req_port: int,
        node_bin: str,
        server_mjs: Path,
        store_dir: Path,
        preserve_pdfs: list[Path | str] | None = None,
    ) -> dict[str, Any]:
        if True:
            if not self._is_alive_locked():
                self._reset_locked()
                self._try_reattach_locked(store_dir)

            if self._is_alive_locked():
                self._sync_rooms_from_manifest_and_server_locked(store_dir, query_server=False)
                self._maybe_hot_upgrade_server_locked(store_dir, preferred_pdf=abs_pdf)
            if self._is_alive_locked():
                matched_key, existing_room = self._find_room_key_locked(abs_pdf)
                if existing_room is not None:
                    self._active_pdf = matched_key
                    if self._store_dir is not None:
                        self._save_runtime_manifest_locked(self._store_dir)
                    return self._format_room_payload_locked(matched_key)
                return self._register_room_on_running_locked(abs_pdf)

            self._reset_locked()
            store_dir.mkdir(parents=True, exist_ok=True)
            pid_file = store_dir / "lan_server.pid"
            mf_file = store_dir / "lan_server.json"

            # Clean up any stale or doomed collab_server PID so we reclaim the exact same port.
            stale_pids: set[int] = set()
            if mf_file.is_file():
                try:
                    raw_mf = json.loads(mf_file.read_text(encoding="utf-8"))
                    if isinstance(raw_mf, dict) and int(raw_mf.get("pid") or 0) > 0:
                        stale_pids.add(int(raw_mf["pid"]))
                except Exception:
                    pass
            if pid_file.is_file():
                try:
                    old_pid = int(pid_file.read_text(encoding="utf-8").strip())
                    if old_pid > 0:
                        stale_pids.add(old_pid)
                except Exception:
                    pass
            if stale_pids:
                for spid in stale_pids:
                    self._terminate_and_wait_pid(spid, timeout_s=3.0)
                self._clear_runtime_manifest_files(store_dir)

            # Prune unshared zombie rooms from collab_rooms.json before fresh boot while
            # preserving stable tokens for the target PDF (and all active rooms during hot-upgrade).
            keep_list = list(preserve_pdfs) if preserve_pdfs else [abs_pdf]
            if abs_pdf not in keep_list:
                keep_list.append(abs_pdf)
            self._prune_persisted_rooms_store_locked(store_dir, keep_pdfs=keep_list)

            sidecar_pid = _get_sidecar_parent_pid()
            parent_pid_for_server = sidecar_pid if sidecar_pid > 0 else os.getpid()

            cmd = [
                node_bin,
                str(server_mjs),
                "--pdf", str(abs_pdf),
                "--host", bind_host,
                "--port", str(req_port),
                "--auto-port",
                "--json-ready",
                "--parent-pid", str(parent_pid_for_server),
                "--data-dir", str(store_dir),
            ]
            env = os.environ.copy()
            env["CHENGMEN_PYTHON"] = sys.executable

            # Write collab_server stdout/stderr to a log file (NOT a pipe) so hot-reloading
            # mcp_server.py never triggers EPIPE in the detached collab_server Node process.
            log_path = store_dir / "lan_server.log"
            try:
                log_fh = open(log_path, "wb")
            except OSError:
                log_path = store_dir / f"lan_server_{os.getpid()}.log"
                log_fh = open(log_path, "wb")

            popen_kwargs: dict[str, Any] = {
                "cwd": str(server_mjs.parent.parent),
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": log_fh,
                "stderr": log_fh,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
            elif sidecar_pid > 0:
                popen_kwargs["start_new_session"] = True

            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
            finally:
                try:
                    log_fh.close()
                except Exception:
                    pass

            deadline = time.monotonic() + 15.0
            ready_data: dict[str, Any] | None = None
            err_lines: list[str] = []
            while time.monotonic() < deadline:
                try:
                    txt = log_path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    txt = ""
                if txt:
                    err_lines = []
                    for ln in txt.splitlines():
                        s = ln.strip()
                        if s.startswith("__CHENGMEN_READY__:"):
                            try:
                                ready_data = json.loads(s[len("__CHENGMEN_READY__:"):].strip())
                                break
                            except Exception:
                                pass
                        elif s:
                            err_lines.append(s)
                    if ready_data is not None:
                        break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)

            if not ready_data or not ready_data.get("ready"):
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                detail = "; ".join(err_lines[-4:]) or f"exit_code={proc.poll()}"
                return {"ok": False, "running": False, "error": f"局域网协同服务启动失败: {detail}"}

            self._proc = proc
            self._detached_pid = 0
            self._parent_pid = parent_pid_for_server
            self._store_dir = store_dir
            self._host = bind_host
            self._port = int(ready_data.get("port") or req_port)
            self._admin_token = str(ready_data.get("adminToken") or "")
            self._primary_ip = str(ready_data.get("primaryIp") or "127.0.0.1")
            self._lan_ips = list(ready_data.get("lanIps") or [])
            self._sandbox_mode = str(ready_data.get("sandboxMode") or "local")
            self._server_code_hash = str(ready_data.get("serverCodeHash") or compute_collab_server_code_hash())
            room_obj = ready_data.get("room")
            if isinstance(room_obj, dict):
                pdf_key = str(abs_pdf)
                self._rooms[pdf_key] = room_obj
                self._active_pdf = pdf_key
            self._save_runtime_manifest_locked(store_dir)
            return self._format_room_payload_locked(str(abs_pdf))

    def _prune_persisted_rooms_store_locked(
        self,
        store_dir: Path,
        *,
        keep_pdf: Path | str | None = None,
        keep_pdfs: list[Path | str] | None = None,
        remove_pdf: Path | str | None = None,
        clear_all: bool = False,
    ) -> None:
        rooms_file = store_dir / "collab_rooms.json"
        if not rooms_file.is_file():
            return
        try:
            raw = json.loads(rooms_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("rooms"), list):
                return
            keep_keys: set[str] = set()
            if keep_pdf:
                keep_keys.add(os.path.normcase(str(Path(keep_pdf).resolve())))
            for kp in (keep_pdfs or []):
                if kp:
                    keep_keys.add(os.path.normcase(str(Path(kp).resolve())))
            rem_key = os.path.normcase(str(Path(remove_pdf).resolve())) if remove_pdf else ""
            next_rooms: list[dict[str, Any]] = []
            if not clear_all:
                for r in raw["rooms"]:
                    if not isinstance(r, dict) or not r.get("pdfPath"):
                        continue
                    rkey = os.path.normcase(str(Path(str(r["pdfPath"])).resolve()))
                    if keep_keys and rkey not in keep_keys:
                        continue
                    if rem_key and rkey == rem_key:
                        continue
                    next_rooms.append(r)
            if len(next_rooms) != len(raw["rooms"]):
                raw["rooms"] = next_rooms
                raw["updatedAt"] = _now_iso()
                _atomic_write_json(rooms_file, raw)
        except Exception:
            pass

    def _delete_room_on_running_locked(self, room_id: str) -> bool:
        if not room_id or self._port <= 0 or not self._admin_token:
            return False
        conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=6)
        try:
            rid_q = urllib.parse.quote(room_id, safe="")
            conn.request(
                "DELETE",
                f"/api/rooms/{rid_q}",
                headers={"X-Admin-Token": self._admin_token},
            )
            resp = conn.getresponse()
            resp.read()
            return resp.status == 200
        except Exception:
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def stop(
        self,
        pdf_path: Path | str | None = None,
        *,
        data_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            store_dir = self._resolve_store_dir(data_dir)
            with _LanStoreFileLock(store_dir):
                return self._stop_under_locks(pdf_path=pdf_path, store_dir=store_dir)

    def _stop_under_locks(
        self,
        *,
        pdf_path: Path | str | None = None,
        store_dir: Path,
    ) -> dict[str, Any]:
        if True:
            # Per-paper room close: if a specific pdf_path is requested and OTHER rooms
            # are also shared on the same server, close ONLY that room so other projects stay live!
            if pdf_path:
                if not self._is_alive_locked():
                    self._reset_locked()
                    self._try_reattach_locked(store_dir)
                if not self._is_alive_locked():
                    # Guard against transient healthz timeout killing a live multi-room server
                    mf_path = store_dir / "lan_server.json"
                    if mf_path.is_file():
                        try:
                            raw_mf = json.loads(mf_path.read_text(encoding="utf-8"))
                            mf_pid = int(raw_mf.get("pid") or 0) if isinstance(raw_mf, dict) else 0
                            mf_rooms = raw_mf.get("rooms") if isinstance(raw_mf, dict) and isinstance(raw_mf.get("rooms"), dict) else {}
                            target_k = norm_path_key(Path(pdf_path).resolve())
                            other_rooms = [
                                k for k, r in mf_rooms.items()
                                if norm_path_key(str((r or {}).get("pdfPath") or k)) != target_k
                            ]
                            if mf_pid > 0 and other_rooms and _is_collab_server_pid(mf_pid):
                                return {
                                    "ok": False,
                                    "running": True,
                                    "server_running": True,
                                    "error": "协同服务健康检查暂时超时且存在其他在线论文房间，为避免误关已中止强停，请稍后重试。",
                                }
                        except Exception:
                            pass
                if self._is_alive_locked():
                    live_room_ids = self._sync_rooms_from_manifest_and_server_locked(store_dir, query_server=True)
                    matched_key, room = self._find_room_key_locked(pdf_path)
                    if not room:
                        return {
                            "ok": True,
                            "running": False,
                            "server_running": True,
                            "current_pdf_shared": False,
                            "shared_rooms": self._list_shared_rooms_locked(),
                        }
                    rid = str(room.get("roomId") or "")
                    has_other_live_rooms = (
                        any(x != rid for x in live_room_ids)
                        if isinstance(live_room_ids, list)
                        else len(self._rooms) > 1
                    )
                    if has_other_live_rooms:
                        self._delete_room_on_running_locked(rid)
                        self._rooms.pop(matched_key, None)
                        if self._active_pdf == matched_key:
                            self._active_pdf = next(iter(self._rooms.keys()), "")
                        self._save_runtime_manifest_locked(store_dir)
                        return {
                            "ok": True,
                            "running": False,
                            "server_running": True,
                            "current_pdf_shared": False,
                            "shared_rooms": self._list_shared_rooms_locked(),
                        }
                    # Closing the last room: explicitly delete it from collab_rooms.json
                    # before terminating the Node server so it never resurrects as a zombie room.
                    if rid:
                        self._delete_room_on_running_locked(rid)
            else:
                if self._is_alive_locked():
                    for r_obj in list(self._rooms.values()):
                        rid_all = str((r_obj or {}).get("roomId") or "")
                        if rid_all:
                            self._delete_room_on_running_locked(rid_all)
            # Flush any pending OT edits before stopping the server process
            self._flush_running_locked(timeout=1.5)
            proc = self._proc
            detached_pid = self._detached_pid
            self._reset_locked()
            extra_pids: set[int] = set()
            if detached_pid > 0:
                extra_pids.add(detached_pid)
            for fname, is_json in (("lan_server.json", True), ("lan_server.pid", False)):
                fp = store_dir / fname
                if fp.is_file():
                    try:
                        if is_json:
                            obj = json.loads(fp.read_text(encoding="utf-8"))
                            if isinstance(obj, dict) and int(obj.get("pid") or 0) > 0:
                                extra_pids.add(int(obj["pid"]))
                        else:
                            v = int(fp.read_text(encoding="utf-8").strip())
                            if v > 0:
                                extra_pids.add(v)
                    except Exception:
                        pass
            if proc is not None and proc.poll() is None:
                extra_pids.discard(proc.pid)
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for pid in extra_pids:
                self._terminate_pid(pid)
            self._clear_runtime_manifest_files(store_dir)
            self._prune_persisted_rooms_store_locked(
                store_dir,
                remove_pdf=pdf_path if pdf_path else None,
                clear_all=not bool(pdf_path),
            )
        return {
            "ok": True,
            "running": False,
            "server_running": False,
            "current_pdf_shared": False,
            "shared_rooms": [],
        }


_LAN_ROOM_MGR = LanRoomManager()


def _atexit_stop_lan_room_if_not_sidecar() -> None:
    """Keep collab_server alive across mcp_server.py hot-reloads under Sidecar."""
    sidecar_pid = _get_sidecar_parent_pid()
    if sidecar_pid > 0 and _is_pid_alive(sidecar_pid):
        return
    _LAN_ROOM_MGR.stop()


atexit.register(_atexit_stop_lan_room_if_not_sidecar)


def manage_lan_room(
    pdf_path: Path | str | None = None,
    *,
    action: str = "status",
    port: int = 8790,
    host: str = "0.0.0.0",
    data_dir: Path | str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    if act == "status":
        return _LAN_ROOM_MGR.status(pdf_path, data_dir=data_dir)
    if act == "start":
        if not pdf_path:
            return {"ok": False, "running": False, "error": "请先打开一篇论文 PDF 再点击一键开房。"}
        return _LAN_ROOM_MGR.start(pdf_path, port=port, host=host, data_dir=data_dir)
    if act == "stop":
        return _LAN_ROOM_MGR.stop(pdf_path=pdf_path, data_dir=data_dir)
    if act == "rotate_tokens":
        if not pdf_path:
            return {"ok": False, "running": False, "error": "请先打开一篇论文 PDF 再刷新协同链接令牌。"}
        return _LAN_ROOM_MGR.rotate_tokens(pdf_path, data_dir=data_dir)
    if act == "open_browser":
        import webbrowser
        target = str(url or "").strip()
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not (parsed.path or "").startswith("/r/"):
            return {"ok": False, "error": "仅允许打开合法的协同房间链接 (/r/<roomId>)"}
        if not _is_lan_or_loopback_host(parsed.hostname or ""):
            return {"ok": False, "error": "安全限制：仅允许从本机一键弹出局域网或本机房间链接"}
        opened = webbrowser.open(target, new=2)
        return {"ok": True, "opened": bool(opened), "url": target}
    raise ValueError(f"Unsupported lan_room action: {action!r}")


_COLLAB_PROXY_PATH_RE = re.compile(
    r"^/r/(?!\.{1,2}/)[A-Za-z0-9._%-]+/(?:rpc|api/(?:relay|draft|room|edits|compile|user_synctex|(?:draft_preview|user_pdf)/page/\d+\.svg))$"
)

import ipaddress as _ipaddress  # noqa: E402

_LAN_ALLOWED_NETS = (
    _ipaddress.ip_network("127.0.0.0/8"),
    _ipaddress.ip_network("10.0.0.0/8"),
    _ipaddress.ip_network("172.16.0.0/12"),
    _ipaddress.ip_network("192.168.0.0/16"),
    _ipaddress.ip_network("100.64.0.0/10"),  # Tailscale / ZeroTier / CGNAT mesh VPN
    _ipaddress.ip_network("::1/128"),
    _ipaddress.ip_network("fc00::/7"),
)


def _is_lan_or_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = _ipaddress.ip_address(h)
    except ValueError:
        return False
    return any(ip in net for net in _LAN_ALLOWED_NETS)


_PROXY_POOL_LOCK = threading.Lock()
_PROXY_CONN_POOL: dict[tuple[str, str, int], list[tuple[float, http.client.HTTPConnection]]] = {}
_PROXY_POOL_MAX_PER_KEY = 4
_PROXY_POOL_TTL_SEC = 20.0  # Strictly below collab_server keepAliveTimeout (65s) to prevent half-closed socket races
MAX_PROXY_RESPONSE_BYTES = 32 * 1024 * 1024  # 32 MiB cap against OOM from malicious/corrupt relays


def _read_capped_bytes(stream: Any, max_bytes: int = MAX_PROXY_RESPONSE_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        buf = stream.read(65536)
        if not buf:
            break
        total += len(buf)
        if total > max_bytes:
            raise ValueError(f"Collab proxy response exceeded maximum size ({max_bytes // (1024 * 1024)} MiB)")
        chunks.append(buf)
    return b"".join(chunks)


def _assert_public_proxy_target(scheme: str, host: str, port: int) -> None:
    """Enforce HTTPS and block SSRF to private/loopback/link-local/metadata IPs on external domains."""
    import socket as _sock
    if scheme != "https":
        raise ValueError(f"Blocked insecure non-HTTPS public collab proxy target: {scheme}://{host}")
    try:
        ip_direct = _ipaddress.ip_address(host.strip("[]"))
        if (
            ip_direct.is_loopback
            or ip_direct.is_private
            or ip_direct.is_link_local
            or ip_direct.is_multicast
            or ip_direct.is_reserved
            or ip_direct.is_unspecified
            or not ip_direct.is_global
        ):
            raise ValueError(f"Blocked non-public IP in collab proxy target: {host}")
        return
    except ValueError as exc:
        if "Blocked non-public IP" in str(exc):
            raise
    try:
        infos = _sock.getaddrinfo(host, port, type=_sock.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Unable to resolve collab proxy host '{host}': {exc}") from exc
    if not infos:
        raise ValueError(f"Unable to resolve collab proxy host '{host}'")
    for info in infos:
        addr = info[4][0]
        ip = _ipaddress.ip_address(addr)
        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or not ip.is_global
        ):
            raise ValueError(f"Blocked DNS-rebound non-public IP ({addr}) for collab proxy host '{host}'")


def _extract_http_error_message(data: Any, fallback: str) -> str:
    if isinstance(data, dict):
        err_val = data.get("error")
        if isinstance(err_val, dict):
            msg = str(err_val.get("message") or err_val.get("error") or "").strip()
            if msg:
                return msg
        elif isinstance(err_val, str) and err_val.strip():
            return err_val.strip()
        msg2 = str(data.get("message") or "").strip()
        if msg2:
            return msg2
    return fallback


def _borrow_keepalive_conn(
    scheme: str,
    host: str,
    port: int,
    connect_timeout: float,
) -> tuple[http.client.HTTPConnection, bool]:
    """Borrow an idle HTTP(S) keep-alive connection or establish a fresh one with a fast TCP connect timeout."""
    key = (scheme, host, port)
    now = time.monotonic()
    with _PROXY_POOL_LOCK:
        bucket = _PROXY_CONN_POOL.get(key)
        while bucket:
            ts, conn = bucket.pop()
            if (now - ts) <= _PROXY_POOL_TTL_SEC and conn.sock is not None:
                return conn, True
            try:
                conn.close()
            except Exception:
                pass
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=connect_timeout)
    conn.connect()
    return conn, False


def _return_keepalive_conn(scheme: str, host: str, port: int, conn: http.client.HTTPConnection) -> None:
    key = (scheme, host, port)
    with _PROXY_POOL_LOCK:
        bucket = _PROXY_CONN_POOL.setdefault(key, [])
        if len(bucket) >= _PROXY_POOL_MAX_PER_KEY:
            try:
                conn.close()
            except Exception:
                pass
            return
        bucket.append((time.monotonic(), conn))


def _close_all_proxy_conns() -> None:
    with _PROXY_POOL_LOCK:
        for bucket in _PROXY_CONN_POOL.values():
            for _ts, conn in bucket:
                try:
                    conn.close()
                except Exception:
                    pass
        _PROXY_CONN_POOL.clear()


atexit.register(_close_all_proxy_conns)


def collab_http_proxy(
    target_url: str,
    *,
    method: str = "POST",
    token: str = "",
    payload: dict[str, Any] | None = None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Strictly scoped HTTP Keep-Alive relay with fast TCP connect timeout for HTTPS webviews."""
    import socket
    import urllib.error
    import urllib.request

    raw_url = str(target_url or "").strip()
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Invalid collab room URL")
    raw_path = parsed.path or ""
    unquoted_path = urllib.parse.unquote(raw_path)
    if (
        "\\" in unquoted_path
        or "//" in unquoted_path
        or any(seg in (".", "..") for seg in unquoted_path.split("/"))
        or not _COLLAB_PROXY_PATH_RE.match(raw_path)
    ):
        raise ValueError(f"Blocked collab proxy path: {parsed.path!r}")

    meth = str(method or "POST").strip().upper()
    if meth not in ("GET", "POST"):
        raise ValueError(f"Unsupported method: {meth!r}")

    read_timeout = max(2.0, min(float(timeout or 25.0), 120.0))
    connect_timeout = min(4.5, read_timeout)

    headers: dict[str, str] = {"Accept": "application/json", "Connection": "keep-alive"}
    if token:
        headers["X-Collab-Token"] = str(token).strip()
    body_bytes: bytes | None = None
    if meth == "POST":
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")

    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path_qs = parsed.path + (f"?{parsed.query}" if parsed.query else "")

    # Fast direct Keep-Alive connection pool for LAN / Tailscale / loopback hosts
    # (avoids system proxy hijacking AND cuts TCP handshakes to zero across high-RTT DERP links)
    payload_action = str(payload.get("action") or "").strip().lower() if isinstance(payload, dict) else ""
    is_idempotent = (meth == "GET") or (raw_path.endswith("/api/relay") and payload_action == "poll")
    if _is_lan_or_loopback_host(host):
        last_exc: Exception | None = None
        for attempt in range(2):
            conn: http.client.HTTPConnection | None = None
            reused = False
            sent_request = False
            got_response = False
            try:
                conn, reused = _borrow_keepalive_conn(parsed.scheme, host, port, connect_timeout)
                if conn.sock is not None:
                    conn.sock.settimeout(read_timeout)
                sent_request = True
                conn.request(meth, path_qs, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                got_response = True
                raw = _read_capped_bytes(resp).decode("utf-8", errors="replace")
                status_code = resp.status
                keep_open = (resp.getheader("Connection") or "").lower() != "close"
                if keep_open and not resp.will_close:
                    _return_keepalive_conn(parsed.scheme, host, port, conn)
                else:
                    conn.close()
                try:
                    data = json.loads(raw) if raw.strip() else {}
                except Exception:
                    data = {"ok": False, "error": raw[:300] or f"HTTP {status_code}"}
                if 200 <= status_code < 300:
                    return {"ok": True, "status": status_code, "data": data}
                return {
                    "ok": False,
                    "status": status_code,
                    "data": data,
                    "error": _extract_http_error_message(data, f"HTTP {status_code}"),
                }
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                http.client.ResponseNotReady,
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
            ) as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                last_exc = exc
                # Never retry non-idempotent POSTs after response headers were already received
                if reused and attempt == 0 and (not got_response or is_idempotent):
                    continue
                break
            except http.client.IncompleteRead as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                last_exc = exc
                if reused and attempt == 0 and is_idempotent:
                    continue
                break
            except ConnectionRefusedError:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                return {
                    "ok": False,
                    "status": 0,
                    "data": {},
                    "error": f"连接被拒绝：房主 {host}:{port} 未开启协同房间或端口已变更",
                }
            except (TimeoutError, socket.timeout) as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                # Retry a stale reused socket when timeout happened before dispatch or on idempotent read/poll requests
                if reused and attempt == 0 and (not sent_request or is_idempotent):
                    last_exc = exc
                    continue
                if sent_request:
                    err_msg = f"请求读取超时 ({read_timeout:g}s)：{host}:{port} 响应过慢（如远程编译耗时较长）"
                else:
                    err_msg = f"连接超时 ({connect_timeout:g}s)：无法连通 {host}:{port}（请检查房主是否开房、防火墙是否放行端口 {port} 或网络/Tailscale 是否畅通）"
                return {
                    "ok": False,
                    "status": 0,
                    "data": {},
                    "error": err_msg,
                }
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                last_exc = exc
                break
        return {"ok": False, "status": 0, "data": {}, "error": f"无法连接协同房间 ({host}:{port}): {last_exc}"}

    # Public/domain collab servers: enforce HTTPS + public DNS resolution + strict no-redirect opener
    _assert_public_proxy_target(parsed.scheme, host, port)

    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req_obj, fp, code, msg, hdrs, newurl):
            raise urllib.error.HTTPError(
                req_obj.full_url,
                code,
                f"Blocked HTTP redirect ({code}) in collab_http_proxy",
                hdrs,
                fp,
            )

    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(raw_url, data=body_bytes, headers=headers, method=meth)
    try:
        with opener.open(req, timeout=read_timeout) as resp:
            raw = _read_capped_bytes(resp).decode("utf-8", errors="replace")
            data = json.loads(raw) if raw.strip() else {}
            return {"ok": True, "status": resp.status, "data": data}
    except urllib.error.HTTPError as exc:
        try:
            raw = _read_capped_bytes(exc).decode("utf-8", errors="replace") if exc.fp else ""
        except ValueError as cap_exc:
            return {"ok": False, "status": exc.code, "data": {}, "error": str(cap_exc)}
        try:
            data = json.loads(raw) if raw.strip() else {"ok": False, "error": str(exc)}
        except Exception:
            data = {"ok": False, "error": raw[:300] or str(exc)}
        return {
            "ok": False,
            "status": exc.code,
            "data": data,
            "error": _extract_http_error_message(data, str(exc)),
        }
    except Exception as exc:
        return {"ok": False, "status": 0, "data": {}, "error": f"无法连接协同房间: {exc}"}


# =============================================================================
# 5. Project-Based Paper Discovery & Workspace Catalog (v0.8.0)
# =============================================================================

_ALWAYS_SKIP_SCAN_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".conda",
    ".paper_viewer", ".harness", ".cache", "dist", "build_cache", "datasets", "data",
    "checkpoints", "weights", "wandb", "logs", "results", "raw-results", "snapshot",
    "outputs", "runs", ".idea", ".vscode", ".mypy_cache", ".pytest_cache",
})
_NON_MANUSCRIPT_DIR_HINTS = (
    "ref_papers", "references", "refs", "literature", "related_papers", "related", "realted",
    "figures", "figs", "fig", "images", "img", "plots", "assets", "samples", "templates",
    "archive", "archives", "backup", "backups", "old", "tmp", "temp",
    "icml中稿版参考", "绘图", "历史归档", "参考论文",
)
_SAMPLE_PDF_NAME_RE = re.compile(
    r"(?:bare_jrnl|how-to|sample\d*|template|instructions|readme)",
    re.IGNORECASE,
)
_PAPER_SUBDIR_NAMES = frozenset({
    "paper", "papers", "manuscript", "manuscripts", "latex", "tex",
    "doc", "docs", "output", "build", "submission", "draft", "drafts",
})
_FIG_PDF_NAME_RE = re.compile(
    r"(?:^|[_\-\s])(fig(?:ure)?\d*|architecture|overview|pipeline|diagram|plot|chart|banner|logo)(?:[_\-\s.]|$)",
    re.IGNORECASE,
)


def uri_to_local_path(raw: str | Path | None) -> Path | None:
    """Convert a local filesystem path or `file://` URI (including percent-encoded UTF-8) into a resolved Path."""
    if raw is None:
        return None
    if isinstance(raw, Path):
        try:
            return raw.expanduser().resolve()
        except OSError:
            return None
    s = str(raw).strip()
    if not s:
        return None
    if s.lower().startswith("file://"):
        import urllib.parse
        parsed = urllib.parse.urlparse(s)
        p_str = urllib.parse.unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            # UNC path or file://c:/... quirk
            if len(parsed.netloc) == 2 and parsed.netloc[1] == ":":
                p_str = f"{parsed.netloc}{p_str}"
            else:
                p_str = f"//{parsed.netloc}{p_str}"
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", p_str):
            p_str = p_str[1:]
        s = p_str
    try:
        return Path(s).expanduser().resolve()
    except OSError:
        return None


def norm_path_key(p: Path | str) -> str:
    try:
        s = str(Path(p).resolve())
    except OSError:
        s = str(p)
    return os.path.normcase(s).rstrip("\\/")


def _is_path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


_OS_SPECIAL_DIR_NAMES = frozenset({
    "documents", "desktop", "downloads", "onedrive", "pictures", "videos", "music",
    "appdata", "users", "temp", "tmp", "windows", "program files", "program files (x86)", "programdata",
})
_PROJECT_MARKER_NAMES = (".harness", "AGENTS.md", "monitor.toml", ".git")


def _is_project_dir(p: Path) -> bool:
    try:
        return p.is_dir() and any((p / m).exists() for m in _PROJECT_MARKER_NAMES)
    except OSError:
        return False


def _is_safe_auto_parent_root(parent: Path) -> bool:
    """Only auto-infer a parent folder as a multi-project container if it is neither root/home/OS-dir nor a project itself."""
    try:
        rp = parent.resolve()
        if rp == rp.parent:
            return False
        if rp.name.lower() in _OS_SPECIAL_DIR_NAMES:
            return False
        home = Path.home().resolve()
        if rp == home or _is_path_within(home, rp):
            return False
        if not rp.is_dir():
            return False
        if _is_project_dir(rp):
            return False
        if rp.parent != rp and _is_project_dir(rp.parent):
            return False
        subdirs = [d for d in rp.iterdir() if d.is_dir() and not d.name.startswith(".")]
        return 2 <= len(subdirs) <= 60
    except OSError:
        return False


def infer_project_root_for_pdf(
    pdf_path: Path | str,
    *,
    workspace_paths: list[Path] | None = None,
    scan_roots: list[Path] | None = None,
) -> Path:
    """Infer the canonical project root directory owning a given manuscript PDF."""
    p = Path(pdf_path).resolve()
    start_dir = p.parent if p.suffix.lower() == ".pdf" or p.is_file() else p

    # 1. Deepest matching active workspace
    ws_matches = [w.resolve() for w in (workspace_paths or []) if w.is_dir() and _is_path_within(start_dir, w)]
    if ws_matches:
        ws_matches.sort(key=lambda w: len(w.parts), reverse=True)
        return ws_matches[0]

    # 2. Immediate child folder under any known multi-project scan root (e.g. G:\科研项目\<Project>)
    for root in (scan_roots or []):
        try:
            rr = root.resolve()
            rel = start_dir.relative_to(rr)
            if rel.parts:
                cand = rr / rel.parts[0]
                if cand.is_dir():
                    return cand
        except ValueError:
            continue

    # 3. Walk up looking for the OUTERMOST ancestor with project markers (.harness, AGENTS.md, monitor.toml, .git),
    #    so a nested git repo inside `paper/.git` still resolves cleanly to the enclosing research project!
    cur = start_dir
    home = None
    try:
        home = Path.home().resolve()
    except OSError:
        home = None
    outermost_marked: Path | None = None
    for _ in range(7):
        if cur == cur.parent or (home is not None and cur == home) or cur.name.lower() in _OS_SPECIAL_DIR_NAMES:
            break
        if _is_project_dir(cur):
            outermost_marked = cur
        cur = cur.parent
    if outermost_marked is not None:
        return outermost_marked

    # 4. Peel common paper subdirectory names (paper/, manuscript/, *_tex/, etc.)
    cur = start_dir
    for _ in range(3):
        nm = cur.name.lower()
        if cur.parent != cur and (nm in _PAPER_SUBDIR_NAMES or nm.endswith("_tex") or nm.endswith("-tex")):
            cur = cur.parent
        else:
            break
    return cur


def _read_companion_title_quick(pdf_path: Path) -> tuple[str, str]:
    """Quickly check for a companion *_zh.json and extract (zh_path, title_zh) without heavy parsing."""
    candidates = [
        pdf_path.parent / ".paper_viewer" / f"{pdf_path.stem}_zh.json",
        pdf_path.parent / f"{pdf_path.stem}_zh.json",
    ]
    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            if cand.stat().st_size > 8 * 1024 * 1024:
                return str(cand.resolve()), ""
            raw = json.loads(cand.read_text(encoding="utf-8-sig"))
            title = str(raw.get("title_zh") or "").strip() if isinstance(raw, dict) else ""
            return str(cand.resolve()), title
        except Exception:
            return str(cand.resolve()), ""
    return "", ""


def discover_project_papers(
    project_root: Path | str,
    *,
    include_all_pdfs: bool = False,
    max_depth: int = 6,
    max_dirs: int = 110,
    max_pdfs: int = 40,
) -> list[dict[str, Any]]:
    """Fast, bounded scan of manuscript PDFs inside a single project folder, ranking primary drafts first."""
    root = Path(project_root).resolve()
    if not root.is_dir():
        return []

    found: list[dict[str, Any]] = []
    dirs_visited = 0
    root_depth = len(root.parts)

    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirs_visited += 1
        if dirs_visited > max_dirs:
            break
        cur = Path(dirpath)
        depth = len(cur.parts) - root_depth

        # Prune subdirectories in-place
        kept_dirs: list[str] = []
        if depth < max_depth:
            for d in sorted(dirnames):
                dl = d.lower()
                if dl.startswith(".") or dl in _ALWAYS_SKIP_SCAN_DIRS:
                    continue
                if not include_all_pdfs:
                    if dl.startswith("99_") or any(h in dl for h in _NON_MANUSCRIPT_DIR_HINTS):
                        continue
                kept_dirs.append(d)
        dirnames[:] = kept_dirs

        tex_stems = {Path(fn).stem.lower() for fn in filenames if fn.lower().endswith(".tex")}
        has_any_tex_in_dir = bool(tex_stems)

        for fn in sorted(filenames):
            if not fn.lower().endswith(".pdf"):
                continue
            fl = fn.lower()
            if not include_all_pdfs:
                if fl.endswith("_diff.pdf") or fl in ("preview.pdf", "diff_build.pdf"):
                    continue
            fp = cur / fn
            try:
                st = fp.stat()
            except OSError:
                continue
            if st.st_size < 1024:
                continue

            stem_l = fp.stem.lower()
            has_same_tex = stem_l in tex_stems
            zh_path, title_zh = _read_companion_title_quick(fp)
            has_zh = bool(zh_path)
            rel_posix = fp.relative_to(root).as_posix()
            parent_l = cur.name.lower()
            in_paper_dir = (
                depth == 0
                or parent_l in _PAPER_SUBDIR_NAMES
                or parent_l.endswith("_tex")
                or parent_l.endswith("-tex")
                or "/paper/" in f"/{rel_posix.lower()}"
                or "/manuscript/" in f"/{rel_posix.lower()}"
            )
            looks_like_fig = bool(_FIG_PDF_NAME_RE.search(fp.name)) and not has_same_tex and not has_zh
            if looks_like_fig and not include_all_pdfs:
                continue
            looks_like_sample = bool(_SAMPLE_PDF_NAME_RE.search(fp.name)) and not has_zh

            is_primary = bool((has_same_tex or has_zh or (has_any_tex_in_dir and in_paper_dir)) and not looks_like_sample)
            found.append({
                "pdf_path": str(fp.resolve()),
                "file": fp.name,
                "rel_path": rel_posix,
                "paper_dir": str(cur.resolve()),
                "zh_path": zh_path,
                "title_zh": title_zh,
                "has_tex": has_same_tex or has_any_tex_in_dir,
                "has_same_tex": has_same_tex,
                "has_zh": has_zh,
                "is_primary": is_primary,
                "depth": depth,
                "mtime": st.st_mtime,
                "mtime_str": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            })
            if len(found) >= max_pdfs * 2:
                break

    found.sort(
        key=lambda x: (
            not x["has_same_tex"],
            not x["has_zh"],
            not x["is_primary"],
            x["depth"],
            -x["mtime"],
            x["rel_path"].lower(),
        )
    )
    if not include_all_pdfs and any(x["is_primary"] for x in found):
        # Keep all primary manuscripts + up to 5 recent secondary PDFs
        prim = [x for x in found if x["is_primary"]]
        sec = [x for x in found if not x["is_primary"]][:5]
        found = prim + sec
    return found[:max_pdfs]


def list_projects_catalog(
    *,
    workspace_uris: list[str] | None = None,
    recent_papers: list[dict[str, Any]] | None = None,
    project_last_paper: dict[str, dict[str, Any]] | None = None,
    scan_roots: list[str] | None = None,
    current_pdf: str | Path | None = None,
    include_all_pdfs: bool = False,
) -> dict[str, Any]:
    """Aggregate research projects and their papers from active workspaces, history, and sibling project roots."""
    workspace_dirs: list[Path] = []
    seen_ws: set[str] = set()
    for raw in (workspace_uris or []):
        lp = uri_to_local_path(raw)
        if lp is not None and lp.is_dir():
            k = norm_path_key(lp)
            if k not in seen_ws:
                seen_ws.add(k)
                workspace_dirs.append(lp)

    user_scan_roots: list[Path] = []
    seen_sr: set[str] = set()
    for raw in (scan_roots or []):
        lp = uri_to_local_path(raw)
        if lp is not None and lp.is_dir():
            k = norm_path_key(lp)
            if k not in seen_sr:
                seen_sr.add(k)
                user_scan_roots.append(lp)

    auto_scan_roots: list[Path] = []
    def _maybe_add_auto_parent(proj_dir: Path) -> None:
        parent = proj_dir.parent
        if _is_safe_auto_parent_root(parent):
            pk = norm_path_key(parent)
            if pk not in seen_sr:
                seen_sr.add(pk)
                auto_scan_roots.append(parent)

    for wd in workspace_dirs:
        _maybe_add_auto_parent(wd)

    all_scan_roots = user_scan_roots + auto_scan_roots

    cur_pdf_path = uri_to_local_path(current_pdf)
    cur_pdf_key = norm_path_key(cur_pdf_path) if cur_pdf_path else ""
    if cur_pdf_path and not workspace_dirs:
        cur_proj_guess = infer_project_root_for_pdf(cur_pdf_path, scan_roots=all_scan_roots)
        _maybe_add_auto_parent(cur_proj_guess)
        all_scan_roots = user_scan_roots + auto_scan_roots

    # Index history records by normalized pdf_path and project_root
    recent_by_pdf: dict[str, dict[str, Any]] = {}
    for rp in (recent_papers or []):
        if isinstance(rp, dict) and rp.get("pdf_path"):
            recent_by_pdf[norm_path_key(rp["pdf_path"])] = rp

    last_by_proj: dict[str, dict[str, Any]] = {}
    for pk_raw, entry in (project_last_paper or {}).items():
        if not isinstance(entry, dict) or not entry.get("pdf_path"):
            continue
        pp = uri_to_local_path(entry["pdf_path"])
        if pp is None or not pp.is_file():
            continue
        pr = infer_project_root_for_pdf(pp, workspace_paths=workspace_dirs, scan_roots=all_scan_roots)
        rk = norm_path_key(pr)
        prev = last_by_proj.get(rk)
        if prev is None or str(entry.get("opened_at") or "") >= str(prev.get("opened_at") or ""):
            last_by_proj[rk] = entry

    # Collect candidate projects (key -> metadata)
    proj_map: dict[str, dict[str, Any]] = {}

    def _register_project(root_dir: Path, *, is_ws: bool = False, from_history: bool = False) -> dict[str, Any]:
        rk = norm_path_key(root_dir)
        rec = proj_map.get(rk)
        if rec is None:
            rec = {
                "key": rk,
                "name": root_dir.name or str(root_dir),
                "root": str(root_dir.resolve()),
                "is_current_workspace": is_ws,
                "is_active": False,
                "from_history": from_history,
                "last_opened_at": "",
                "last_pdf": "",
                "papers_by_key": {},
            }
            proj_map[rk] = rec
        else:
            if is_ws:
                rec["is_current_workspace"] = True
            if from_history:
                rec["from_history"] = True
        return rec

    for wd in workspace_dirs:
        _register_project(wd, is_ws=True)

    # Register projects from current PDF + history
    if cur_pdf_path and cur_pdf_path.is_file():
        cp_root = infer_project_root_for_pdf(cur_pdf_path, workspace_paths=workspace_dirs, scan_roots=all_scan_roots)
        _maybe_add_auto_parent(cp_root)
        all_scan_roots = user_scan_roots + auto_scan_roots
        prec = _register_project(cp_root, from_history=True)
        prec["is_active"] = True

    for rp in (recent_papers or []):
        if not isinstance(rp, dict) or not rp.get("pdf_path"):
            continue
        pp = uri_to_local_path(rp["pdf_path"])
        if pp is None or not pp.is_file():
            continue
        pr = infer_project_root_for_pdf(pp, workspace_paths=workspace_dirs, scan_roots=all_scan_roots)
        _maybe_add_auto_parent(pr)
        all_scan_roots = user_scan_roots + auto_scan_roots
        prec = _register_project(pr, from_history=True)
        op_at = str(rp.get("opened_at") or "")
        if op_at > prec["last_opened_at"]:
            prec["last_opened_at"] = op_at
        if not prec["last_pdf"]:
            prec["last_pdf"] = str(pp)

    for _rk_can, entry in last_by_proj.items():
        pp = uri_to_local_path(entry["pdf_path"])
        if pp is None or not pp.is_file():
            continue
        pr = infer_project_root_for_pdf(pp, workspace_paths=workspace_dirs, scan_roots=all_scan_roots)
        _maybe_add_auto_parent(pr)
        all_scan_roots = user_scan_roots + auto_scan_roots
        prec = _register_project(pr, from_history=True)
        prec["last_pdf"] = str(pp)
        op_at = str(entry.get("opened_at") or "")
        if op_at > prec["last_opened_at"]:
            prec["last_opened_at"] = op_at

    # Discover sibling projects under all scan roots
    for sr in all_scan_roots:
        try:
            children = sorted(sr.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            cl = child.name.lower()
            if cl in _ALWAYS_SKIP_SCAN_DIRS or cl.startswith("99_") or any(h in cl for h in _NON_MANUSCRIPT_DIR_HINTS):
                continue
            _register_project(child)

    # Scan papers for every candidate project and merge remembered metadata
    projects_out: list[dict[str, Any]] = []
    for prec in proj_map.values():
        root_p = Path(prec["root"])
        discovered = discover_project_papers(root_p, include_all_pdfs=include_all_pdfs)
        papers_by_key: dict[str, dict[str, Any]] = {}
        for item in discovered:
            pk = norm_path_key(item["pdf_path"])
            papers_by_key[pk] = item

        # Ensure any remembered/recent/current PDF belonging to this project is always present & enriched
        for rp in (recent_papers or []):
            if not isinstance(rp, dict) or not rp.get("pdf_path"):
                continue
            pp = uri_to_local_path(rp["pdf_path"])
            if pp is None or not pp.is_file():
                continue
            if norm_path_key(infer_project_root_for_pdf(pp, workspace_paths=workspace_dirs, scan_roots=all_scan_roots)) != prec["key"]:
                continue
            pk = norm_path_key(pp)
            if pk not in papers_by_key:
                rel = pp.relative_to(root_p).as_posix() if _is_path_within(pp, root_p) else pp.name
                papers_by_key[pk] = {
                    "pdf_path": str(pp),
                    "file": pp.name,
                    "rel_path": rel,
                    "paper_dir": str(pp.parent),
                    "zh_path": str(rp.get("zh_path") or ""),
                    "title_zh": str(rp.get("title_zh") or ""),
                    "has_tex": pp.with_suffix(".tex").is_file(),
                    "has_same_tex": pp.with_suffix(".tex").is_file(),
                    "has_zh": bool(rp.get("zh_path")),
                    "is_primary": True,
                    "depth": rel.count("/"),
                    "mtime": pp.stat().st_mtime,
                    "mtime_str": time.strftime("%Y-%m-%d %H:%M", time.localtime(pp.stat().st_mtime)),
                }

        saved_last = last_by_proj.get(prec["key"])
        saved_last_key = norm_path_key(saved_last["pdf_path"]) if saved_last else ""
        if saved_last and saved_last_key:
            prec["last_pdf"] = str(saved_last["pdf_path"])

        merged_papers: list[dict[str, Any]] = []
        for pk, item in papers_by_key.items():
            rp = recent_by_pdf.get(pk)
            if rp:
                if rp.get("zh_path") and Path(rp["zh_path"]).is_file():
                    item["zh_path"] = str(rp["zh_path"])
                    item["has_zh"] = True
                if rp.get("title_zh") and not item.get("title_zh"):
                    item["title_zh"] = str(rp["title_zh"])
                item["opened_at"] = str(rp.get("opened_at") or "")
            else:
                item["opened_at"] = ""
            if saved_last and pk == saved_last_key:
                if saved_last.get("zh_path") and Path(saved_last["zh_path"]).is_file():
                    item["zh_path"] = str(saved_last["zh_path"])
                    item["has_zh"] = True
                if saved_last.get("title_zh") and not item.get("title_zh"):
                    item["title_zh"] = str(saved_last["title_zh"])
                if saved_last.get("opened_at") and not item.get("opened_at"):
                    item["opened_at"] = str(saved_last["opened_at"])
            item["is_last"] = bool(saved_last_key and pk == saved_last_key)
            item["is_active"] = bool(cur_pdf_key and pk == cur_pdf_key)
            if item["is_active"]:
                prec["is_active"] = True
            merged_papers.append(item)

        # Keep empty folder ONLY if it is the current active workspace or active project
        if not merged_papers and not prec["is_current_workspace"] and not prec["is_active"]:
            continue

        merged_papers.sort(
            key=lambda x: (
                not x["is_active"],
                not x["is_last"],
                not bool(x.get("opened_at")),
                not x["has_same_tex"],
                not x["has_zh"],
                not x["is_primary"],
                x["depth"],
                -x["mtime"],
            )
        )
        projects_out.append({
            "id": prec["key"],
            "name": prec["name"],
            "root": prec["root"],
            "is_current_workspace": prec["is_current_workspace"],
            "is_active": prec["is_active"],
            "last_opened_at": prec["last_opened_at"],
            "last_pdf": prec["last_pdf"],
            "paper_count": len(merged_papers),
            "papers": merged_papers,
        })

    projects_out.sort(
        key=lambda p: (
            not p["is_current_workspace"],
            not p["is_active"],
            not bool(p["last_opened_at"]),
            "" if not p["last_opened_at"] else "",
            -p["paper_count"],
            p["name"].lower(),
        )
    )
    # Secondary stable sort for recently-opened projects by descending timestamp
    ws_or_act = [p for p in projects_out if p["is_current_workspace"] or p["is_active"]]
    recent_projs = sorted(
        [p for p in projects_out if not (p["is_current_workspace"] or p["is_active"]) and p["last_opened_at"]],
        key=lambda p: p["last_opened_at"],
        reverse=True,
    )
    other_projs = [
        p for p in projects_out
        if not (p["is_current_workspace"] or p["is_active"]) and not p["last_opened_at"]
    ]
    projects_out = ws_or_act + recent_projs + other_projs

    # Determine recommended paper for the active workspace (for workspace-change auto-switch)
    recommended_paper: dict[str, Any] | None = None
    active_ws_proj = next((p for p in projects_out if p["is_current_workspace"]), None)
    if active_ws_proj and active_ws_proj["papers"]:
        recommended_paper = active_ws_proj["papers"][0]

    active_proj = next((p for p in projects_out if p["is_active"]), None) or active_ws_proj
    return {
        "ok": True,
        "workspace_roots": [str(w) for w in workspace_dirs],
        "scan_roots": [
            {"path": str(r), "auto": False} for r in user_scan_roots
        ] + [
            {"path": str(r), "auto": True} for r in auto_scan_roots
        ],
        "active_project_root": active_proj["root"] if active_proj else "",
        "active_project_name": active_proj["name"] if active_proj else "",
        "recommended_paper": recommended_paper,
        "projects": projects_out,
    }

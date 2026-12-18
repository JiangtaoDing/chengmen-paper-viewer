"""Deterministic Release Packager for Chengmen Paper Viewer.

Builds:
  - dist/chengmen-paper-viewer-v<version>.zip (clean plugin bundle + release_files.json)
  - dist/manifest.json (rate-limit-free update manifest with SHA-256 & reload metadata)
  - dist/SHA256SUMS.txt

Usage:
  python scripts/build_release.py --out-dir dist
  python scripts/build_release.py --tag v1.0.0 --out-dir dist --notes-zh "首个正式 Release"
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import py_compile
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
import paper_updater  # noqa: E402

TOP_LEVEL_FILES: tuple[str, ...] = (
    "plugin.json",
    "mcp_config.json",
    ".mcp.json",
    "codex/native-sidebar/panel.py",
    "codex/native-sidebar/mcp_bridge.js",
    "codex/native-sidebar/THIRD_PARTY_NOTICES.txt",
    "hooks.json",
    "mcp_server.py",
    "paper_viewer.py",
    "paper_lock.py",
    "paper_collab.py",
    "venue_refs.py",
    "paper_updater.py",
    "requirements.txt",
    "start_viewer.ps1",
    "zh_template.json",
    "README.md",
    "LICENSE",
    "install.ps1",
    "install.sh",
)

INCLUDED_DIRS: tuple[str, ...] = (
    ".codex-plugin",
    "assets",
    "rules",
    "skills",
    "skill",
    "sidecars",
    "collab_server",
    "scripts",
)

EXCLUDED_NAMES: frozenset[str] = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".git",
    "node_modules",
    ".DS_Store",
    "Thumbs.db",
    ".chengmen_install.json",
    ".chengmen_dev_lock",
})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _collect_release_files(repo_root: Path) -> list[tuple[str, Path]]:
    items: dict[str, Path] = {}
    for name in TOP_LEVEL_FILES:
        fp = repo_root / name
        if fp.is_file():
            items[name] = fp

    for rel_dir in INCLUDED_DIRS:
        dp = repo_root / rel_dir
        if not dp.is_dir():
            continue
        for p in sorted(dp.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(repo_root).as_posix()
            parts = rel.split("/")
            if any(part in EXCLUDED_NAMES for part in parts):
                continue
            if rel.endswith(".pyc") or rel.endswith(".pyo"):
                continue
            # Skip test files inside collab_server from runtime bundle
            if rel.startswith("collab_server/test_"):
                continue
            items[rel] = p

    return sorted(items.items(), key=lambda kv: kv[0])


def _detect_host_reload_from_git(repo_root: Path, prev_tag: str) -> bool:
    if not prev_tag or not (repo_root / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", f"{prev_tag}..HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            return False
        for line in (proc.stdout or "").splitlines():
            rel = line.strip().replace("\\", "/")
            if any(rel == p or rel.startswith(p) for p in paper_updater.HOST_RELOAD_PREFIXES):
                return True
    except Exception:
        pass
    return False


def _git_auto_notes(repo_root: Path, prev_tag: str) -> str:
    if not (repo_root / ".git").exists():
        return ""
    rev_range = f"{prev_tag}..HEAD" if prev_tag else "-n 10"
    cmd = ["git", "log", "--pretty=format:- %s"]
    if prev_tag:
        cmd.append(rev_range)
    else:
        cmd.extend(["-n", "10"])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def _previous_git_tag(repo_root: Path, current_tag: str) -> str:
    if not (repo_root / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "tag", "--sort=-v:refname"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            return ""
        is_cur_prerelease = "-" in (current_tag or "")
        for line in (proc.stdout or "").splitlines():
            t = line.strip()
            if not t or t == current_tag:
                continue
            if not t.startswith("v"):
                continue
            if not is_cur_prerelease and "-" in t:
                continue
            return t
    except Exception:
        pass
    return ""


def build_release(
    *,
    repo_root: Path = REPO_ROOT,
    out_dir: Path,
    tag: str = "",
    repo_slug: str = paper_updater.DEFAULT_REPO,
    channel: str = "",
    notes_zh: str = "",
    notes_en: str = "",
    breaking: bool = False,
    requires_host_reload: bool | None = None,
    prev_tag: str = "",
    download_base_url: str = "",
) -> dict[str, Any]:
    repo_root = Path(repo_root).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    version = paper_updater.get_local_version(repo_root)
    if not paper_updater.is_valid_semver(version):
        raise ValueError(f"plugin.json version is not valid SemVer: {version!r}")

    # Enforce cross-manifest version parity with .codex-plugin/plugin.json when present
    codex_pj = repo_root / ".codex-plugin" / "plugin.json"
    if codex_pj.is_file():
        codex_meta = json.loads(codex_pj.read_text(encoding="utf-8-sig"))
        codex_ver = str((codex_meta or {}).get("version") or "").strip()
        if paper_updater.compare_versions(codex_ver, version) != 0:
            raise ValueError(
                f".codex-plugin/plugin.json version '{codex_ver}' does not match plugin.json version '{version}'."
            )

    clean_tag = tag.strip()
    if clean_tag:
        tag_ver = clean_tag.lstrip("vV")
        if paper_updater.compare_versions(tag_ver, version) != 0:
            raise ValueError(
                f"Tag '{clean_tag}' does not match plugin.json version '{version}'."
            )
    else:
        clean_tag = f"v{version}"

    if not channel:
        channel = "beta" if "-" in version else "stable"

    files = _collect_release_files(repo_root)
    file_rels = {rel for rel, _ in files}
    for req in paper_updater.REQUIRED_RELEASE_FILES:
        if req not in file_rels:
            raise ValueError(f"Required release file missing from repository: {req}")

    # Preflight compile-check all top-level Python scripts
    with tempfile.TemporaryDirectory(prefix="cm_rel_compile_") as ctmp:
        for rel, src in files:
            if rel.endswith(".py") and "/" not in rel:
                py_compile.compile(str(src), cfile=str(Path(ctmp) / f"{src.stem}.pyc"), doraise=True)

    # Build release_files.json manifest embedded in zip
    release_files_manifest = {
        "version": version,
        "files": [{"path": rel, "sha256": _sha256_file(src)} for rel, src in files],
    }
    release_files_bytes = (json.dumps(release_files_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    zip_name = f"chengmen-paper-viewer-v{version}.zip"
    zip_path = out_dir / zip_name
    fixed_dt = (2026, 1, 1, 0, 0, 0)

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel, src in files:
            data = src.read_bytes()
            zi = zipfile.ZipInfo(filename=rel, date_time=fixed_dt)
            zi.compress_type = zipfile.ZIP_DEFLATED
            # Preserve executable bit on .sh files
            zi.external_attr = (0o755 if rel.endswith(".sh") else 0o644) << 16
            zf.writestr(zi, data)

        zi_rf = zipfile.ZipInfo(filename="release_files.json", date_time=fixed_dt)
        zi_rf.compress_type = zipfile.ZIP_DEFLATED
        zi_rf.external_attr = 0o644 << 16
        zf.writestr(zi_rf, release_files_bytes)

    zip_sha256 = _sha256_file(zip_path)
    zip_size = zip_path.stat().st_size

    req_file = repo_root / "requirements.txt"
    req_hash = paper_updater.sha256_text_normalized(req_file) if req_file.is_file() else ""

    resolved_prev = prev_tag.strip() or _previous_git_tag(repo_root, clean_tag)
    if requires_host_reload is None:
        host_reload_flag = _detect_host_reload_from_git(repo_root, resolved_prev)
    else:
        host_reload_flag = bool(requires_host_reload)

    auto_notes = _git_auto_notes(repo_root, resolved_prev)
    final_notes_zh = (notes_zh or "").strip() or auto_notes or f"Chengmen Paper Viewer v{version}"
    final_notes_en = (notes_en or "").strip() or auto_notes

    if download_base_url:
        asset_url = download_base_url.rstrip("/") + "/" + zip_name
    else:
        asset_url = f"https://github.com/{repo_slug}/releases/download/{clean_tag}/{zip_name}"

    manifest = {
        "schema_version": 1,
        "plugin": "chengmen-paper-viewer",
        "version": version,
        "channel": channel,
        "released_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "min_python": "3.9",
        "requirements_hash": req_hash,
        "requires_host_reload": host_reload_flag,
        "breaking": bool(breaking),
        "release_url": f"https://github.com/{repo_slug}/releases/tag/{clean_tag}",
        "notes_zh": final_notes_zh,
        "notes_en": final_notes_en,
        "asset": {
            "name": zip_name,
            "url": asset_url,
            "sha256": zip_sha256,
            "size": zip_size,
        },
    }

    # Validate generated manifest with paper_updater's strict validator
    is_local_base = False
    if download_base_url:
        _p_base = urllib.parse.urlparse(download_base_url)
        is_local_base = (
            _p_base.scheme == "http"
            and (_p_base.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
        )
    paper_updater.validate_manifest(manifest, allow_localhost=is_local_base)

    manifest_path = out_dir / "manifest.json"
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)

    sum_lines = [
        f"{zip_sha256}  {zip_name}",
        f"{_sha256_bytes(manifest_bytes)}  manifest.json",
    ]
    for inst_name in ("install.ps1", "install.sh"):
        inst_fp = repo_root / inst_name
        if inst_fp.is_file():
            sum_lines.append(f"{_sha256_file(inst_fp)}  {inst_name}")
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sum_lines) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "version": version,
        "tag": clean_tag,
        "channel": channel,
        "zip_path": str(zip_path),
        "manifest_path": str(manifest_path),
        "sums_path": str(sums_path),
        "file_count": len(files) + 1,
        "zip_size": zip_size,
        "zip_sha256": zip_sha256,
        "manifest": manifest,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Chengmen Paper Viewer Release artifacts")
    parser.add_argument("--out-dir", default="dist", help="Output directory (default: dist)")
    parser.add_argument("--tag", default="", help="Git tag to validate against plugin.json (e.g. v1.0.0)")
    parser.add_argument("--repo", default=paper_updater.DEFAULT_REPO, help="GitHub owner/repo slug")
    parser.add_argument("--channel", default="", choices=("", "stable", "beta"), help="Release channel")
    parser.add_argument("--notes-zh", default="", help="Chinese release notes text")
    parser.add_argument("--notes-file", default="", help="Path to Markdown/text release notes file")
    parser.add_argument("--prev-tag", default="", help="Previous git tag for host-reload diff detection")
    parser.add_argument("--breaking", action="store_true", help="Mark release as breaking (disables silent auto-apply)")
    parser.add_argument("--host-reload", action="store_true", help="Force requires_host_reload=true")
    parser.add_argument("--download-base-url", default="", help="Override asset download base URL")
    args = parser.parse_args(argv)

    notes_zh = args.notes_zh
    if args.notes_file:
        notes_zh = Path(args.notes_file).read_text(encoding="utf-8-sig").strip()

    res = build_release(
        out_dir=Path(args.out_dir),
        tag=args.tag,
        repo_slug=args.repo,
        channel=args.channel,
        notes_zh=notes_zh,
        breaking=args.breaking,
        requires_host_reload=True if args.host_reload else None,
        prev_tag=args.prev_tag,
        download_base_url=args.download_base_url,
    )
    print(json.dumps({k: v for k, v in res.items() if k != "manifest"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

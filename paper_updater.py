"""Chengmen Paper Viewer — Release Update Checker & Atomic Self-Updater.

Zero external dependencies (Python 3.9+ standard library only).

Design highlights:
- Single source of truth for local version: ``plugin.json`` (``version``).
- Rate-limit-free update detection via GitHub Release static asset
  ``releases/latest/download/manifest.json`` (CDN 302, bypasses GitHub's
  60 req/hr unauthenticated API cap), with configurable mirror fallback for
  mainland China networks.
- Strict supply-chain & safety guarantees:
  * HTTPS-only URL allowlist (unless explicit localhost test override).
  * Mandatory SHA-256 verification of the downloaded Release zip against
    ``manifest.json`` before extraction.
  * Zip-Slip & symlink traversal prevention during staging extraction.
  * ``py_compile`` preflight syntax verification before touching live files.
  * Developer-protection guard: refuses overwriting dirty ``.git`` worktrees.
  * Snapshot backup (retains last 2 versions) + per-file atomic
    ``os.replace`` swap with Windows retry backoff + automatic rollback on
    any mid-swap failure.
- Works identically across Antigravity UI Sidecar, Standalone HTTP,
  and CLI (``python paper_updater.py check|apply|rollback|status``).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent

DEFAULT_REPO = "JiangtaoDing/chengmen-paper-viewer"
DEFAULT_MANIFEST_URL = (
    f"https://github.com/{DEFAULT_REPO}/releases/latest/download/manifest.json"
)
DEFAULT_BETA_MANIFEST_URL = (
    f"https://github.com/{DEFAULT_REPO}/releases/download/beta/manifest.json"
)

# Built-in fallback mirror prefixes used ONLY when direct GitHub fails (or when
# the user hasn't configured a custom mirror). Every downloaded archive is still
# strictly SHA-256 verified against the manifest.
BUILTIN_MIRROR_FALLBACKS: tuple[str, ...] = (
    "https://ghfast.top/",
    "https://gh-proxy.com/",
)

ALLOWED_DIRECT_HOSTS: frozenset[str] = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
})

MAX_MANIFEST_BYTES = 512 * 1024  # 512 KiB
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024  # 50 MiB
MAX_BACKUPS = 2
DEFAULT_CHECK_INTERVAL_HOURS = 6
FAIL_COOLDOWN_SEC = 600  # 10 min automatic-retry cooldown when offline
DEFAULT_RELEASES_API_URL = f"https://api.github.com/repos/{DEFAULT_REPO}/releases?per_page=10"
VALID_POLICIES = frozenset({"notify", "auto", "off"})
VALID_CHANNELS = frozenset({"stable", "beta"})

REQUIRED_RELEASE_FILES: tuple[str, ...] = (
    "plugin.json",
    "mcp_server.py",
    "paper_viewer.py",
    "paper_lock.py",
    "sidecars/paper_viewer/server.mjs",
)

HOST_RELOAD_PREFIXES: tuple[str, ...] = (
    "hooks.json",
    "mcp_config.json",
    ".mcp.json",
    ".codex-plugin/",
    "codex/native-sidebar/",
    "sidecars/paper_viewer/sidecar.json",
    "rules/",
    "skills/",
    "assets/",
)

# Fallback managed relative paths for upgrading legacy installs that lack release_files.json
LEGACY_MANAGED_TOP_FILES: frozenset[str] = frozenset({
    "plugin.json",
    "mcp_config.json",
    ".mcp.json",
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
    "release_files.json",
})

LEGACY_MANAGED_DIRS: tuple[str, ...] = (
    ".codex-plugin",
    "chengmen",
    "assets",
    "rules",
    "skills",
    "skill",
    "sidecars",
    "mcp_app/dist",  # legacy inline MCP App bridge (pruned on upgrade)
    "collab_server",
    "scripts",
)

_SEMVER_RE = re.compile(
    r"^\s*[vV]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?\s*$"
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_UPDATE_EXEC_LOCK = threading.Lock()


# =====================================================================
# Version & Path Helpers
# =====================================================================

def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _now_stamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S", time.localtime())


def default_data_dir() -> Path:
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    agy_parent = Path.home() / ".gemini" / "antigravity" / "plugin_data"
    if agy_parent.is_dir():
        return (agy_parent / "chengmen-paper-viewer").resolve()
    return (Path.home() / ".chengmen_paper_viewer").resolve()


def _strip_jsonc(text: str) -> str:
    # Minimal JSONC cleaner for plugin.json (trailing commas only; avoids mangling https:// URLs)
    return re.sub(r",\s*([}\]])", r"\1", text)


def read_plugin_manifest(plugin_root: Path | None = None) -> dict[str, Any]:
    root = Path(plugin_root or PLUGIN_ROOT).resolve()
    p = root / "plugin.json"
    if not p.is_file():
        return {}
    try:
        raw = p.read_text(encoding="utf-8-sig")
        data = json.loads(_strip_jsonc(raw))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_local_version(plugin_root: Path | None = None) -> str:
    meta = read_plugin_manifest(plugin_root)
    ver = str(meta.get("version") or "").strip()
    return ver or "0.0.0"


def _ui_files(directory: Path) -> tuple[str, ...]:
    from chengmen.frontend import script_names
    return ("viewer.html", "viewer.css", "scripts.json", *script_names(directory))


def get_local_ui_hash(plugin_root: Path | None = None) -> str:
    """Return the normalized 12-char SHA-256 prefix of the viewer and its bundled frontend."""
    root = Path(plugin_root).resolve() if plugin_root else PLUGIN_ROOT
    pv = root / "paper_viewer.py"
    if not pv.is_file():
        return ""
    try:
        backend = sha256_text_normalized(pv)
        package = root / "chengmen"
        if not package.is_dir():
            return backend[:12]  # Legacy single-file viewer
        digest = hashlib.sha256(backend.encode("ascii"))
        for path in [package / "frontend.py", *(package / "ui" / name for name in _ui_files(package / "ui"))]:
            digest.update(sha256_text_normalized(path).encode("ascii"))
        return digest.hexdigest()[:12]
    except Exception:
        return ""


def parse_semver(ver: str) -> tuple[int, int, int, int, tuple[tuple[int, Any], ...]]:
    """Parse SemVer into a sortable tuple where release > prerelease."""
    m = _SEMVER_RE.match(str(ver or ""))
    if not m:
        return (0, 0, 0, 0, ())
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = m.group(4)
    if not pre:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, Any]] = []
    for tok in pre.split("."):
        if tok.isdigit():
            parts.append((0, int(tok)))
        else:
            parts.append((1, tok.lower()))
    return (major, minor, patch, 0, tuple(parts))


def is_valid_semver(ver: str) -> bool:
    return bool(_SEMVER_RE.match(str(ver or "")))


def compare_versions(a: str, b: str) -> int:
    """Return -1 if a < b, 0 if a == b, 1 if a > b."""
    pa, pb = parse_semver(a), parse_semver(b)
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def is_newer_version(remote: str, local: str) -> bool:
    if not is_valid_semver(remote):
        return False
    return compare_versions(remote, local) > 0


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text_normalized(path: Path) -> str:
    """Compute SHA-256 normalizing CRLF/CR line endings to LF for text files.

    Prevents false-positive `pip_required` / `requires_host_reload` / `server_mjs_changed`
    triggers when upgrading a Windows CRLF installation from a Linux-built LF release zip.
    Binary files (containing NUL bytes) fall back to raw byte hashing.
    """
    raw = path.read_bytes()
    if b"\x00" not in raw:
        raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(raw).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dst.parent,
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            tf.flush()
            try:
                os.fsync(tf.fileno())
            except OSError:
                pass
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o755 if dst.suffix.lower() == ".sh" else 0o644)
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(12):
            try:
                os.replace(tmp_path, dst)
                tmp_path = None
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.03 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _atomic_write_json(dst: Path, obj: Any) -> None:
    payload = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(dst, payload)


def _unlink_with_retry(path: Path, attempts: int = 8) -> None:
    last_err: OSError | None = None
    for i in range(max(1, attempts)):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.025 * (i + 1))
    if last_err is not None:
        raise last_err


def _norm_rel(path_str: str) -> str:
    return str(path_str or "").replace("\\", "/").strip("/")


def _is_safe_rel_path(rel: str) -> bool:
    norm = _norm_rel(rel)
    if not norm or norm.startswith("/") or ":" in norm:
        return False
    parts = norm.split("/")
    return all(p not in ("", ".", "..") for p in parts)


# =====================================================================
# URL / Mirror Allowlist & Network Transport
# =====================================================================

def _allow_localhost_urls() -> bool:
    return os.environ.get("CHENGMEN_UPDATE_ALLOW_LOCALHOST", "").strip().lower() in ("1", "true", "yes")


def _is_localhost(hostname: str) -> bool:
    return hostname.lower() in ("127.0.0.1", "localhost", "::1")


def normalize_mirror_prefix(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    parsed = urllib.parse.urlparse(s)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http":
        if not (_allow_localhost_urls() and _is_localhost(host)):
            raise ValueError("镜像地址必须使用 https:// 协议。")
    elif parsed.scheme != "https":
        raise ValueError("镜像地址必须使用 https:// 协议。")
    if not host:
        raise ValueError("无效的镜像地址。")
    if "{url}" not in s and not s.endswith("/"):
        s += "/"
    return s


def is_allowed_download_url(url: str, *, extra_allowed_hosts: set[str] | None = None) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if parsed.scheme == "http":
        return _allow_localhost_urls() and _is_localhost(host)
    if parsed.scheme != "https":
        return False
    if host in ALLOWED_DIRECT_HOSTS:
        return True
    if _allow_localhost_urls() and _is_localhost(host):
        return True
    if extra_allowed_hosts and host in extra_allowed_hosts:
        return True
    return False


def _build_candidate_urls(
    primary_url: str,
    *,
    mirror_prefix: str = "",
    use_builtin_fallbacks: bool = True,
    allow_custom_primary_host: bool = False,
    trusted_custom_hosts: set[str] | None = None,
) -> tuple[list[tuple[str, bool, set[str]]], set[str]]:
    """Return ordered list of ``(url, via_mirror, allowed_hosts)`` candidates and direct allowed hosts."""
    candidates: list[tuple[str, bool, set[str]]] = []
    direct_hosts: set[str] = set()
    if trusted_custom_hosts:
        direct_hosts.update(h.lower() for h in trusted_custom_hosts if h)
    primary = str(primary_url or "").strip()
    if not primary:
        return candidates, direct_hosts

    # Only allow a non-GitHub primary host when explicitly opted in by local config/env
    p_host = (urllib.parse.urlparse(primary).hostname or "").lower()
    if allow_custom_primary_host and p_host:
        direct_hosts.add(p_host)

    clean_mirror = ""
    if mirror_prefix:
        try:
            clean_mirror = normalize_mirror_prefix(mirror_prefix)
        except ValueError:
            clean_mirror = ""

    def _apply_mirror(prefix: str, target: str) -> str:
        if "{url}" in prefix:
            return prefix.replace("{url}", target)
        return prefix.rstrip("/") + "/" + target

    is_github_url = p_host in ("github.com", "raw.githubusercontent.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")

    if clean_mirror and is_github_url:
        m_host = (urllib.parse.urlparse(clean_mirror).hostname or "").lower()
        m_hosts = set(direct_hosts)
        if m_host:
            m_hosts.add(m_host)
        candidates.append((_apply_mirror(clean_mirror, primary), True, m_hosts))

    candidates.append((primary, False, set(direct_hosts)))

    if use_builtin_fallbacks and is_github_url:
        for fb in BUILTIN_MIRROR_FALLBACKS:
            fb_norm = fb.rstrip("/") + "/"
            if fb_norm == clean_mirror:
                continue
            fb_host = (urllib.parse.urlparse(fb_norm).hostname or "").lower()
            fb_hosts = set(direct_hosts)
            if fb_host:
                fb_hosts.add(fb_host)
            candidates.append((_apply_mirror(fb_norm, primary), True, fb_hosts))

    return candidates, direct_hosts


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: set[str]) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        if not is_allowed_download_url(abs_url, extra_allowed_hosts=self._allowed_hosts):
            raise urllib.error.URLError(f"Blocked redirect to untrusted URL: {abs_url}")
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def _fetch_bytes(
    url: str,
    *,
    timeout: float = 12.0,
    max_bytes: int = MAX_MANIFEST_BYTES,
    extra_allowed_hosts: set[str] | None = None,
    user_agent: str = "chengmen-paper-viewer-updater/1.0",
) -> bytes:
    if not is_allowed_download_url(url, extra_allowed_hosts=extra_allowed_hosts):
        raise ValueError(f"Refused untrusted update URL: {url}")

    allowed = set(extra_allowed_hosts or set())
    opener = urllib.request.build_opener(_SafeRedirectHandler(allowed))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json, application/octet-stream, */*",
            "Cache-Control": "no-cache",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if not is_allowed_download_url(final_url, extra_allowed_hosts=allowed):
            raise ValueError(f"Refused untrusted final URL: {final_url}")
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit() and int(cl) > max_bytes:
            raise ValueError(f"Remote asset exceeds maximum allowed size ({int(cl)} > {max_bytes})")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = resp.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError(f"Download exceeded safety size cap ({max_bytes} bytes)")
            chunks.append(buf)
        return b"".join(chunks)


def _download_to_file(
    url: str,
    dst: Path,
    *,
    timeout: float = 60.0,
    max_bytes: int = MAX_ARCHIVE_BYTES,
    extra_allowed_hosts: set[str] | None = None,
) -> tuple[int, str]:
    """Stream download ``url`` to ``dst``, returning ``(num_bytes, sha256_hex)``."""
    if not is_allowed_download_url(url, extra_allowed_hosts=extra_allowed_hosts):
        raise ValueError(f"Refused untrusted download URL: {url}")

    allowed = set(extra_allowed_hosts or set())
    opener = urllib.request.build_opener(_SafeRedirectHandler(allowed))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "chengmen-paper-viewer-updater/1.0",
            "Accept": "application/octet-stream, application/zip, */*",
        },
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_suffix(dst.suffix + ".part")
    h = hashlib.sha256()
    total = 0
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if not is_allowed_download_url(final_url, extra_allowed_hosts=allowed):
                raise ValueError(f"Refused untrusted final download URL: {final_url}")
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise ValueError(f"Archive exceeds maximum allowed size ({int(cl)} > {max_bytes})")
            with tmp_path.open("wb") as fh:
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > max_bytes:
                        raise ValueError(f"Archive download exceeded {max_bytes} bytes")
                    fh.write(buf)
                    h.update(buf)
        os.replace(tmp_path, dst)
        return total, h.hexdigest()
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


# =====================================================================
# Install Mode & Git Guard Detection
# =====================================================================

def _run_git(plugin_root: Path, args: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(plugin_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return -1, "", str(exc)


def detect_install_info(plugin_root: Path | None = None) -> dict[str, Any]:
    root = Path(plugin_root or PLUGIN_ROOT).resolve()
    ver = get_local_version(root)
    install_stamp_path = root / ".chengmen_install.json"
    install_stamp: dict[str, Any] = {}
    if install_stamp_path.is_file():
        try:
            raw = json.loads(install_stamp_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                install_stamp = raw
        except Exception:
            pass

    dev_lock_file = (root / ".chengmen_dev_lock").exists()
    is_git = (root / ".git").exists()
    git_dirty = False
    git_branch = ""
    git_available = False

    git_status_unknown = False
    if is_git:
        rc_b, out_b, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=4.0)
        if rc_b == 0:
            git_available = True
            git_branch = out_b
        rc_s, out_s, _ = _run_git(root, ["status", "--porcelain"], timeout=4.0)
        if rc_s == 0:
            git_dirty = bool(out_s.strip())
        else:
            git_dirty = True
            git_status_unknown = True

    mode = "git" if is_git else "release"
    dev_protected = bool(dev_lock_file or (is_git and git_dirty))
    can_auto_apply = not dev_protected
    reason = ""
    if dev_lock_file:
        reason = "检测到 .chengmen_dev_lock 开发保护标记，已禁用自动覆写。"
    elif is_git and git_status_unknown:
        reason = "无法校验 Git 仓库工作区状态，为防丢失开发改动已禁止自动覆盖。"
    elif is_git and git_dirty:
        reason = "检测到插件目录为含未提交改动的 Git 开发仓库，为防丢失开发代码已禁止自动覆盖。"

    return {
        "mode": mode,
        "version": ver,
        "plugin_root": str(root),
        "install_source": str(install_stamp.get("source") or mode),
        "installed_at": str(install_stamp.get("installed_at") or ""),
        "git_available": git_available,
        "git_branch": git_branch,
        "git_dirty": git_dirty,
        "dev_protected": dev_protected,
        "can_auto_apply": can_auto_apply,
        "reason": reason,
    }


# =====================================================================
# Manifest Validation
# =====================================================================

def validate_manifest(raw: Any, *, allow_localhost: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Invalid manifest: root must be a JSON object.")
    version = str(raw.get("version") or "").strip().lstrip("vV")
    if not is_valid_semver(version):
        raise ValueError(f"Invalid manifest version: {raw.get('version')!r}")
    asset = raw.get("asset")
    if not isinstance(asset, dict):
        raise ValueError("Invalid manifest: missing 'asset' object.")
    asset_url = str(asset.get("url") or "").strip()
    asset_sha = str(asset.get("sha256") or "").strip().lower()
    asset_name = str(asset.get("name") or f"chengmen-paper-viewer-v{version}.zip").strip()
    asset_size = int(asset.get("size") or 0)
    if not asset_url:
        raise ValueError("Invalid manifest: missing asset.url.")
    parsed_asset = urllib.parse.urlparse(asset_url)
    a_host = (parsed_asset.hostname or "").lower()
    if parsed_asset.scheme == "http":
        if not ((allow_localhost or _allow_localhost_urls()) and _is_localhost(a_host)):
            raise ValueError(f"Invalid manifest: asset.url must use https:// (got {asset_url!r}).")
    elif parsed_asset.scheme != "https" or not a_host:
        raise ValueError(f"Invalid manifest: asset.url must be a valid https:// URL (got {asset_url!r}).")
    if not _SHA256_RE.match(asset_sha):
        raise ValueError("Invalid manifest: asset.sha256 must be a 64-char hex digest.")

    channel = str(raw.get("channel") or "stable").strip().lower()
    if channel not in VALID_CHANNELS:
        channel = "stable"

    return {
        "schema_version": int(raw.get("schema_version") or 1),
        "plugin": str(raw.get("plugin") or "chengmen-paper-viewer"),
        "version": version,
        "channel": channel,
        "released_at": str(raw.get("released_at") or ""),
        "min_python": str(raw.get("min_python") or "3.9"),
        "requirements_hash": str(raw.get("requirements_hash") or "").strip().lower(),
        "requires_host_reload": bool(raw.get("requires_host_reload")),
        "breaking": bool(raw.get("breaking")),
        "notes_zh": str(raw.get("notes_zh") or raw.get("notes") or "").strip(),
        "notes_en": str(raw.get("notes_en") or "").strip(),
        "release_url": str(
            raw.get("release_url")
            or f"https://github.com/{DEFAULT_REPO}/releases/tag/v{version}"
        ).strip(),
        "asset": {
            "name": asset_name,
            "url": asset_url,
            "sha256": asset_sha,
            "size": asset_size,
        },
    }


# =====================================================================
# Safe Archive Extraction & Preflight Validation
# =====================================================================

def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Extract zip safely (blocks Zip-Slip & symlinks), returning the plugin root dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Release archive is empty.")
        total_uncompressed = 0
        for info in infos:
            # Block symlinks inside zip (external_attr high 16 bits unix mode)
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise ValueError(f"Refused symlink entry in release zip: {info.filename}")
            rel = _norm_rel(info.filename)
            if not rel:
                continue
            if not _is_safe_rel_path(rel):
                raise ValueError(f"Unsafe path in release zip: {info.filename!r}")
            total_uncompressed += int(info.file_size or 0)
            if total_uncompressed > MAX_ARCHIVE_BYTES * 3:
                raise ValueError("Uncompressed archive exceeds safety limit.")
            target = (dest_resolved / rel).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise ValueError(f"Zip-Slip path traversal detected: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, target.open("wb") as out_fh:
                    shutil.copyfileobj(src_fh, out_fh, length=65536)

    # Locate plugin root (flat or single top-level directory)
    if (dest_resolved / "plugin.json").is_file():
        return dest_resolved
    top_dirs = [p for p in dest_resolved.iterdir() if p.is_dir() and p.name != "__MACOSX"]
    if len(top_dirs) == 1 and (top_dirs[0] / "plugin.json").is_file():
        return top_dirs[0]
    raise ValueError("Release archive missing plugin.json at root.")


def validate_runtime_files(root: Path, files: set[str]) -> None:
    """Use the same checks when packaging and before replacing an installation."""
    required = set(REQUIRED_RELEASE_FILES)
    if (root / "chengmen").is_dir():
        required.update({
            "chengmen/__init__.py", "chengmen/runtime.mjs", "chengmen/frontend.py",
            "chengmen/tools.py", "scripts/register_codex.py",
            "codex/native-sidebar/panel.py", "codex/native-sidebar/mcp_bridge.js", "codex/native-sidebar/hot_reload.js", ".codex-plugin/plugin.json",
            ".mcp.json", "mcp_config.json", "chengmen/ui/scripts.json",
        })
        if "chengmen/ui/scripts.json" in files:
            required.update("chengmen/ui/" + name for name in _ui_files(root / "chengmen/ui"))
    missing = required - files
    if missing:
        raise ValueError(f"Missing runtime files: {sorted(missing)}")

    with tempfile.TemporaryDirectory(prefix="cm_pycompile_") as cache:
        for rel in sorted(files):
            if rel.endswith(".py"):
                try:
                    py_compile.compile(str(root / rel), cfile=str(Path(cache) / (rel + "c")), doraise=True)
                except py_compile.PyCompileError as exc:
                    raise ValueError(f"Syntax preflight failed for {rel}: {exc}") from exc


def _preflight_validate_unpacked(unpacked_root: Path, expected_version: str) -> list[str]:
    """Verify required files, matching plugin.json version, and Python syntax."""
    unpacked_ver = get_local_version(unpacked_root)
    if compare_versions(unpacked_ver, expected_version) != 0:
        raise ValueError(
            f"Release version mismatch: manifest expects {expected_version}, archive contains {unpacked_ver}"
        )

    # Collect all relative files in unpacked package
    rel_files: list[str] = []
    for p in sorted(unpacked_root.rglob("*")):
        if not p.is_file():
            continue
        rel = _norm_rel(str(p.relative_to(unpacked_root)))
        if not _is_safe_rel_path(rel):
            continue
        if rel.startswith("__pycache__/") or "/__pycache__/" in rel or rel.endswith(".pyc"):
            continue
        rel_files.append(rel)

    validate_runtime_files(unpacked_root, set(rel_files))
    return rel_files


def _list_existing_managed_files(plugin_root: Path) -> set[str]:
    """Return relative paths of currently installed managed files."""
    rf_path = plugin_root / "release_files.json"
    if rf_path.is_file():
        try:
            raw = json.loads(rf_path.read_text(encoding="utf-8-sig"))
            files = raw.get("files") if isinstance(raw, dict) else raw
            if isinstance(files, list):
                out = set()
                for item in files:
                    rel = _norm_rel(item.get("path") if isinstance(item, dict) else str(item))
                    if _is_safe_rel_path(rel) and (plugin_root / rel).is_file():
                        out.add(rel)
                out.add("release_files.json")
                return out
        except Exception:
            pass

    managed: set[str] = set()
    for name in LEGACY_MANAGED_TOP_FILES:
        if (plugin_root / name).is_file():
            managed.add(name)
    for d in LEGACY_MANAGED_DIRS:
        dp = plugin_root / d
        if not dp.is_dir():
            continue
        for p in dp.rglob("*"):
            if not p.is_file():
                continue
            rel = _norm_rel(str(p.relative_to(plugin_root)))
            if "/__pycache__/" in rel or rel.endswith(".pyc") or "/node_modules/" in rel:
                continue
            managed.add(rel)
    return managed


def _merge_customized_mcp_json(existing_bytes: bytes, incoming_bytes: bytes) -> bytes | None:
    """Preserve machine-local Codex `.mcp.json` overrides (python path, cwd, --data-dir) across updates."""
    try:
        old_obj = json.loads(existing_bytes.decode("utf-8-sig"))
        new_obj = json.loads(incoming_bytes.decode("utf-8-sig"))
    except Exception:
        return None
    if not isinstance(old_obj, dict) or not isinstance(new_obj, dict):
        return None
    old_servers = old_obj.get("mcpServers")
    new_servers = new_obj.get("mcpServers")
    if not isinstance(old_servers, dict) or not isinstance(new_servers, dict):
        return None
    panel = "chengmen_panel" in new_servers
    name = "chengmen_panel" if panel else "chengmen_viewer"
    old_srv = old_servers.get(name, old_servers.get("chengmen_viewer"))
    new_srv = new_servers.get(name)
    if not isinstance(old_srv, dict) or not isinstance(new_srv, dict):
        return None

    old_cmd = str(old_srv.get("command") or "").strip()
    old_cwd = str(old_srv.get("cwd") or "").strip()
    old_args = [str(a) for a in (old_srv.get("args") or [])] if isinstance(old_srv.get("args"), list) else []
    new_args = [str(a) for a in (new_srv.get("args") or [])] if isinstance(new_srv.get("args"), list) else []

    has_custom_cmd = bool(old_cmd and (os.path.isabs(old_cmd) or "/" in old_cmd or "\\" in old_cmd))
    has_custom_cwd = bool(old_cwd)
    old_data_dir: str | None = None
    for idx, tok in enumerate(old_args):
        if tok == "--data-dir" and idx + 1 < len(old_args):
            old_data_dir = old_args[idx + 1]
            break
        if tok.startswith("--data-dir="):
            old_data_dir = tok.split("=", 1)[1]
            break
    old_abs_script = next(
        (
            a for a in old_args
            if (os.path.isabs(a) or "/" in a or "\\" in a) and a.replace("\\", "/").endswith("mcp_server.py")
        ),
        None,
    )
    if not (has_custom_cmd or has_custom_cwd or old_data_dir is not None or old_abs_script is not None):
        return None

    merged_srv = dict(new_srv)
    if old_cmd:
        merged_srv["command"] = old_cmd
    if old_cwd:
        merged_srv["cwd"] = old_cwd
    if isinstance(old_srv.get("env"), dict):
        merged_env = dict(new_srv.get("env") or {}) if isinstance(new_srv.get("env"), dict) else {}
        merged_env.update(old_srv["env"])
        merged_srv["env"] = merged_env

    if panel:
        if old_data_dir:
            merged_srv.setdefault("env", {}).setdefault("CHENGMEN_PANEL_DATA", old_data_dir)
        if old_cwd:
            new_args = [Path(old_cwd, arg).as_posix() if arg == "codex/native-sidebar/panel.py" else arg
                        for arg in new_args]
        merged_srv["args"] = new_args
        new_servers[name] = merged_srv
        return (json.dumps(new_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    # Start from incoming release args so deprecated flags are dropped and updated defaults
    # (e.g. --host-mode auto) take effect, while preserving user's custom script path and --data-dir.
    merged_args: list[str] = []
    inserted_data_dir = False
    new_has_data_dir = any(a == "--data-dir" or a.startswith("--data-dir=") for a in new_args)
    for tok in new_args:
        if old_abs_script is not None and tok.replace("\\", "/").endswith("mcp_server.py"):
            merged_args.append(old_abs_script)
            if old_data_dir is not None and not new_has_data_dir and not inserted_data_dir:
                merged_args.extend(["--data-dir", old_data_dir])
                inserted_data_dir = True
        else:
            merged_args.append(tok)
    if old_data_dir is not None and not new_has_data_dir and not inserted_data_dir:
        merged_args.extend(["--data-dir", old_data_dir])
    merged_srv["args"] = merged_args

    merged_root = dict(new_obj)
    merged_servers = dict(new_servers)
    merged_servers["chengmen_viewer"] = merged_srv
    merged_root["mcpServers"] = merged_servers
    return (json.dumps(merged_root, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _normalize_mcp_json_for_reload_hash(path: Path) -> str:
    """Hash structural `.mcp.json` fields while ignoring machine-local path overrides."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return sha256_text_normalized(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("mcpServers"), dict):
        return sha256_text_normalized(path)
    norm_servers: dict[str, Any] = {}
    for sname, scfg in raw["mcpServers"].items():
        if not isinstance(scfg, dict):
            norm_servers[sname] = scfg
            continue
        if sname not in ("chengmen_viewer", "chengmen_panel"):
            norm_servers[sname] = scfg
            continue
        raw_cmd = str(scfg.get("command") or "").strip()
        cmd_stem = Path(raw_cmd.replace("\\", "/")).stem.lower() if raw_cmd else ""
        norm_cmd = "python" if cmd_stem in ("python", "python3", "py") or re.match(r"^python3\.\d+$", cmd_stem) else Path(raw_cmd.replace("\\", "/")).name.lower()
        raw_args = [str(a) for a in (scfg.get("args") or [])] if isinstance(scfg.get("args"), list) else []
        norm_args: list[str] = []
        idx = 0
        while idx < len(raw_args):
            tok = raw_args[idx]
            if tok == "--data-dir":
                idx += 2
                continue
            if tok.startswith("--data-dir="):
                idx += 1
                continue
            if tok.replace("\\", "/").endswith("mcp_server.py"):
                norm_args.append("mcp_server.py")
            elif sname == "chengmen_panel" and tok.replace("\\", "/").endswith("codex/native-sidebar/panel.py"):
                norm_args.append("codex/native-sidebar/panel.py")
            else:
                norm_args.append(tok)
            idx += 1
        norm_servers[sname] = {
            "command": norm_cmd,
            "args": norm_args,
            "env": scfg.get("env") if isinstance(scfg.get("env"), dict) else {},
        }
    return sha256_bytes(json.dumps(norm_servers, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _prune_empty_parents(path: Path, stop_root: Path) -> None:
    cur = path.parent
    stop = stop_root.resolve()
    while cur.resolve() != stop and stop in cur.resolve().parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


# =====================================================================
# Persistent Updater Manager
# =====================================================================

class PaperUpdater:
    """Manages update checking, configuration, atomic upgrades, and rollbacks."""

    def __init__(
        self,
        *,
        plugin_root: Path | None = None,
        data_dir: Path | None = None,
        manifest_url: str | None = None,
    ) -> None:
        self.plugin_root = Path(plugin_root or PLUGIN_ROOT).resolve()
        self.data_dir = Path(data_dir or default_data_dir()).resolve()
        self.state_path = self.data_dir / "update_state.json"
        self.updates_dir = self.data_dir / "updates"
        self.staging_dir = self.updates_dir / "staging"
        self.backups_dir = self.updates_dir / "backups"
        self._explicit_manifest_url = (
            str(manifest_url or os.environ.get("CHENGMEN_UPDATE_MANIFEST_URL", "")).strip()
        )
        self._lock = threading.RLock()

    @staticmethod
    def _default_state() -> dict[str, Any]:
        env_mirror = os.environ.get("CHENGMEN_UPDATE_MIRROR_URL", "").strip()
        return {
            "schema_version": 1,
            "policy": "notify",
            "channel": "stable",
            "mirror_url": env_mirror,
            "check_interval_hours": DEFAULT_CHECK_INTERVAL_HOURS,
            "skipped_version": "",
            "last_checked_at": 0.0,
            "last_checked_iso": "",
            "last_failed_at": 0.0,
            "last_error": "",
            "last_source_via_mirror": False,
            "latest_manifest": None,
            "last_update": None,
            "pending_host_reload_notice": "",
        }

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            st = self._default_state()
            if not self.state_path.is_file():
                return st
            raw_text: str | None = None
            for attempt in range(4):
                try:
                    raw_text = self.state_path.read_text(encoding="utf-8-sig")
                    break
                except (PermissionError, OSError):
                    if attempt < 3:
                        time.sleep(0.025 * (attempt + 1))
            if raw_text is None:
                return st
            try:
                raw = json.loads(raw_text)
                if not isinstance(raw, dict):
                    return st
                for k in (
                    "policy",
                    "channel",
                    "mirror_url",
                    "check_interval_hours",
                    "skipped_version",
                    "last_checked_at",
                    "last_checked_iso",
                    "last_failed_at",
                    "last_error",
                    "last_source_via_mirror",
                    "latest_manifest",
                    "last_update",
                    "pending_host_reload_notice",
                ):
                    if k in raw:
                        st[k] = raw[k]
                if st["policy"] not in VALID_POLICIES:
                    st["policy"] = "notify"
                if st["channel"] not in VALID_CHANNELS:
                    st["channel"] = "stable"
                try:
                    st["check_interval_hours"] = max(1, min(168, int(st["check_interval_hours"])))
                except Exception:
                    st["check_interval_hours"] = DEFAULT_CHECK_INTERVAL_HOURS
                return st
            except Exception:
                return st

    def save_state(self, st: dict[str, Any]) -> None:
        with self._lock:
            _atomic_write_json(self.state_path, st)

    def _resolve_manifest_url(self, channel: str) -> str:
        if self._explicit_manifest_url:
            return self._explicit_manifest_url
        if channel == "beta":
            return DEFAULT_BETA_MANIFEST_URL
        return DEFAULT_MANIFEST_URL

    @staticmethod
    def _backup_sort_key(backup_dir: Path, meta: dict[str, Any] | None = None) -> tuple[float, int, str]:
        ts = 0.0
        if isinstance(meta, dict):
            raw_iso = str(meta.get("created_at") or "").strip()
            if raw_iso:
                try:
                    dt = datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    ts = dt.timestamp()
                except Exception:
                    ts = 0.0
        try:
            meta_p = backup_dir / "backup_meta.json"
            st = meta_p.stat() if meta_p.is_file() else backup_dir.stat()
            mtime_ns = int(st.st_mtime_ns)
            if ts <= 0.0:
                ts = float(st.st_mtime)
        except OSError:
            mtime_ns = 0
        return (ts, mtime_ns, backup_dir.name)

    def list_backups(self) -> list[dict[str, Any]]:
        if not self.backups_dir.is_dir():
            return []
        ranked: list[tuple[tuple[float, int, str], dict[str, Any]]] = []
        for d in self.backups_dir.iterdir():
            if not d.is_dir():
                continue
            meta_p = d / "backup_meta.json"
            if not meta_p.is_file():
                continue
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                if isinstance(meta, dict):
                    ranked.append((
                        self._backup_sort_key(d, meta),
                        {
                            "backup_id": d.name,
                            "from_version": str(meta.get("from_version") or ""),
                            "to_version": str(meta.get("to_version") or ""),
                            "created_at": str(meta.get("created_at") or ""),
                            "file_count": len(meta.get("backed_up_files") or []),
                        },
                    ))
            except Exception:
                continue
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return [entry for _, entry in ranked]

    def _prune_old_backups(self) -> None:
        if not self.backups_dir.is_dir():
            return
        valid_ranked: list[tuple[tuple[float, int, str], Path]] = []
        legacy_ranked: list[tuple[tuple[float, int, str], Path]] = []
        for d in self.backups_dir.iterdir():
            if not d.is_dir():
                continue
            meta_p = d / "backup_meta.json"
            if meta_p.is_file():
                meta: dict[str, Any] | None = None
                try:
                    raw = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        meta = raw
                except Exception:
                    meta = None
                valid_ranked.append((self._backup_sort_key(d, meta), d))
            else:
                legacy_ranked.append((self._backup_sort_key(d, None), d))
        valid_ranked.sort(key=lambda pair: pair[0], reverse=True)
        legacy_ranked.sort(key=lambda pair: pair[0], reverse=True)
        for _, old in valid_ranked[MAX_BACKUPS:]:
            shutil.rmtree(old, ignore_errors=True)
        for _, old in legacy_ranked[MAX_BACKUPS:]:
            shutil.rmtree(old, ignore_errors=True)

    def get_status(self) -> dict[str, Any]:
        st = self.load_state()
        install = detect_install_info(self.plugin_root)
        local_ver = install["version"]
        latest = st.get("latest_manifest") if isinstance(st.get("latest_manifest"), dict) else None
        latest_ver = str(latest.get("version") or "") if latest else ""
        skipped = str(st.get("skipped_version") or "").strip()

        update_available = bool(latest_ver and is_newer_version(latest_ver, local_ver))
        is_skipped = bool(update_available and skipped and compare_versions(skipped, latest_ver) == 0)
        should_auto_apply = bool(
            update_available
            and not is_skipped
            and st["policy"] == "auto"
            and install["can_auto_apply"]
            and not bool((latest or {}).get("breaking"))
        )

        return {
            "ok": True,
            "current_version": local_ver,
            "disk_ui_hash": get_local_ui_hash(self.plugin_root),
            "latest_version": latest_ver,
            "update_available": update_available,
            "is_skipped": is_skipped,
            "should_auto_apply": should_auto_apply,
            "policy": st["policy"],
            "channel": st["channel"],
            "mirror_url": st["mirror_url"],
            "check_interval_hours": st["check_interval_hours"],
            "skipped_version": skipped,
            "last_checked_at": st["last_checked_at"],
            "last_checked_iso": st["last_checked_iso"],
            "last_error": st["last_error"],
            "last_source_via_mirror": bool(st.get("last_source_via_mirror")),
            "manifest": latest,
            "install": install,
            "backups": self.list_backups(),
            "last_update": st.get("last_update"),
            "pending_host_reload_notice": str(st.get("pending_host_reload_notice") or ""),
        }

    def set_config(
        self,
        *,
        policy: str | None = None,
        channel: str | None = None,
        mirror_url: str | None = None,
        skipped_version: str | None = None,
        check_interval_hours: int | None = None,
        clear_host_reload_notice: bool = False,
    ) -> dict[str, Any]:
        st = self.load_state()
        if policy is not None:
            p = str(policy).strip().lower()
            if p not in VALID_POLICIES:
                raise ValueError(f"Unsupported update policy: {policy!r}")
            st["policy"] = p
        if channel is not None:
            c = str(channel).strip().lower()
            if c not in VALID_CHANNELS:
                raise ValueError(f"Unsupported update channel: {channel!r}")
            if c != st["channel"]:
                st["channel"] = c
                st["last_checked_at"] = 0.0
                st["last_failed_at"] = 0.0
                st["last_error"] = ""
                st["latest_manifest"] = None
        if mirror_url is not None:
            raw_m = str(mirror_url).strip()
            st["mirror_url"] = normalize_mirror_prefix(raw_m) if raw_m else ""
        if skipped_version is not None:
            st["skipped_version"] = str(skipped_version).strip().lstrip("vV")
        if check_interval_hours is not None:
            st["check_interval_hours"] = max(1, min(168, int(check_interval_hours)))
        if clear_host_reload_notice:
            st["pending_host_reload_notice"] = ""
        self.save_state(st)
        return self.get_status()

    def _fetch_beta_manifest_via_releases_api(
        self,
        *,
        mirror_prefix: str,
        timeout: float,
    ) -> tuple[dict[str, Any] | None, bool, str]:
        """Fallback for beta channel when rolling `beta` tag is absent: inspect latest releases list."""
        try:
            raw = _fetch_bytes(
                DEFAULT_RELEASES_API_URL,
                timeout=timeout,
                max_bytes=MAX_MANIFEST_BYTES,
                extra_allowed_hosts=set(ALLOWED_DIRECT_HOSTS),
            )
            releases = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(releases, list):
                return None, False, "Invalid GitHub releases API payload"
        except Exception as exc:
            return None, False, f"{DEFAULT_RELEASES_API_URL}: {exc}"

        # Prefer newest prerelease with manifest.json, falling back to newest non-draft release
        ordered = [r for r in releases if isinstance(r, dict) and not r.get("draft")]
        ordered.sort(key=lambda r: (0 if r.get("prerelease") else 1))
        last_err = "未找到包含 manifest.json 的预发版/正式版 Release"
        for rel in ordered:
            assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
            for asset in assets:
                if not isinstance(asset, dict) or asset.get("name") != "manifest.json":
                    continue
                dl_url = str(asset.get("browser_download_url") or "").strip()
                if not dl_url:
                    continue
                cands, _direct = _build_candidate_urls(
                    dl_url,
                    mirror_prefix=mirror_prefix,
                    use_builtin_fallbacks=True,
                )
                for u, via_m, cand_hosts in cands:
                    try:
                        b = _fetch_bytes(u, timeout=timeout, max_bytes=MAX_MANIFEST_BYTES, extra_allowed_hosts=cand_hosts)
                        return validate_manifest(json.loads(b.decode("utf-8-sig"))), via_m, ""
                    except Exception as exc:
                        last_err = f"{u}: {exc}"
        return None, False, last_err

    def check_for_updates(self, *, force: bool = False, timeout: float = 10.0) -> dict[str, Any]:
        st = self.load_state()
        now = time.time()
        interval_sec = int(st["check_interval_hours"]) * 3600

        if not force and st["policy"] == "off":
            res = self.get_status()
            res["cached"] = True
            res["skipped_check"] = True
            return res

        if not force and st["last_checked_at"] and (now - float(st["last_checked_at"])) < interval_sec:
            res = self.get_status()
            res["cached"] = True
            return res

        if not force and st.get("last_failed_at") and (now - float(st["last_failed_at"])) < FAIL_COOLDOWN_SEC:
            res = self.get_status()
            res["cached"] = True
            res["cooldown"] = True
            return res

        checked_channel = st["channel"]
        manifest_url = self._resolve_manifest_url(checked_channel)
        use_fallbacks = not bool(self._explicit_manifest_url)
        candidates, _direct_hosts = _build_candidate_urls(
            manifest_url,
            mirror_prefix=st["mirror_url"],
            use_builtin_fallbacks=use_fallbacks,
            allow_custom_primary_host=bool(self._explicit_manifest_url),
        )

        last_err = ""
        fetched_manifest: dict[str, Any] | None = None
        used_mirror = False

        for url, via_mirror, cand_hosts in candidates:
            per_cand_timeout = min(float(timeout), 8.0) if len(candidates) > 1 else float(timeout)
            try:
                raw_bytes = _fetch_bytes(
                    url,
                    timeout=per_cand_timeout,
                    max_bytes=MAX_MANIFEST_BYTES,
                    extra_allowed_hosts=cand_hosts,
                )
                parsed = json.loads(raw_bytes.decode("utf-8-sig"))
                fetched_manifest = validate_manifest(parsed)
                used_mirror = via_mirror
                break
            except Exception as exc:
                last_err = f"{url}: {exc}"
                continue

        if fetched_manifest is None and checked_channel == "beta" and not self._explicit_manifest_url:
            fb_manifest, fb_mirror, fb_err = self._fetch_beta_manifest_via_releases_api(
                mirror_prefix=st["mirror_url"],
                timeout=timeout,
            )
            if fb_manifest is not None:
                fetched_manifest = fb_manifest
                used_mirror = fb_mirror
            elif fb_err:
                last_err = fb_err

        if fetched_manifest is not None:
            with self._lock:
                fresh_st = self.load_state()
                if fresh_st["channel"] == checked_channel:
                    fresh_st["latest_manifest"] = fetched_manifest
                    fresh_st["last_checked_at"] = now
                    fresh_st["last_checked_iso"] = _now_iso()
                    fresh_st["last_failed_at"] = 0.0
                    fresh_st["last_error"] = ""
                    fresh_st["last_source_via_mirror"] = used_mirror
                    self.save_state(fresh_st)
            res = self.get_status()
            res["cached"] = False
            return res

        err_msg = last_err or "无法获取更新清单"
        with self._lock:
            fresh_st = self.load_state()
            if fresh_st["channel"] == checked_channel:
                fresh_st["last_error"] = err_msg
                fresh_st["last_failed_at"] = now
                self.save_state(fresh_st)
        res = self.get_status()
        res["ok"] = False
        res["cached"] = False
        res["error"] = err_msg
        return res

    def _apply_git_update(
        self,
        target_version: str,
        install: dict[str, Any],
        *,
        auto_pip: bool = False,
        channel: str = "stable",
    ) -> dict[str, Any]:
        if install.get("git_dirty"):
            raise RuntimeError("Git 工作区存在未提交改动，已拒绝自动更新。")

        prev_ver = install["version"]
        prev_server_hash = (
            sha256_text_normalized(self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs")
            if (self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs").is_file()
            else ""
        )
        prev_req_hash = (
            sha256_text_normalized(self.plugin_root / "requirements.txt")
            if (self.plugin_root / "requirements.txt").is_file()
            else ""
        )
        prev_host_hashes = self._snapshot_host_config_hashes()
        prev_collab_hashes = self._snapshot_collab_server_hashes()

        branch = install.get("git_branch") or ""
        is_prerelease = channel == "beta" or "-" in target_version
        tag = f"refs/tags/v{target_version}"
        # Fetch once, then install the exact release, even when main has moved on.
        rc, _, error = _run_git(self.plugin_root, ["fetch", "--tags", "origin"], timeout=35.0)
        if rc:
            raise RuntimeError(f"git fetch 失败: {error}")
        rc, raw, error = _run_git(self.plugin_root, ["show", f"{tag}:plugin.json"])
        if rc:
            raise RuntimeError(f"无法读取 v{target_version} 的插件清单: {error}")
        try:
            tagged_version = json.loads(raw.lstrip("\ufeff"))["version"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"v{target_version} 插件清单无效") from exc
        if tagged_version != target_version:
            raise RuntimeError(f"发布标签与插件版本不一致: {target_version} / {tagged_version}")
        if branch and branch != "HEAD" and not is_prerelease:
            rc, _, _ = _run_git(self.plugin_root, ["merge-base", "--is-ancestor", "HEAD", tag])
            if rc:
                raise RuntimeError(f"当前分支无法快进到 v{target_version}，已保留本地提交。")
            cmd = ["merge", "--ff-only", tag]
        else:
            cmd = ["checkout", "--detach", tag]
        rc, out, error = _run_git(self.plugin_root, cmd, timeout=20.0)
        if rc:
            raise RuntimeError(f"切换至 v{target_version} 失败: {error or out}")
        new_ver = get_local_version(self.plugin_root)
        if new_ver != target_version:
            raise RuntimeError(f"更新后版本不符，期望 v{target_version}，实际 v{new_ver}")
        new_server_hash = (
            sha256_text_normalized(self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs")
            if (self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs").is_file()
            else ""
        )
        new_req_hash = (
            sha256_text_normalized(self.plugin_root / "requirements.txt")
            if (self.plugin_root / "requirements.txt").is_file()
            else ""
        )
        new_host_hashes = self._snapshot_host_config_hashes()
        new_collab_hashes = self._snapshot_collab_server_hashes()
        pip_required = bool(prev_req_hash and new_req_hash and prev_req_hash != new_req_hash)
        pip_synced = False
        pip_error = ""
        if pip_required and auto_pip:
            pip_synced, pip_error = self._maybe_sync_pip()
            if pip_synced:
                pip_required = False
        return {
            "ok": True,
            "mode": "git",
            "previous_version": prev_ver,
            "new_version": new_ver,
            "backup_id": "",
            "server_mjs_changed": prev_server_hash != new_server_hash,
            "collab_server_changed": prev_collab_hashes != new_collab_hashes,
            "requires_host_reload": prev_host_hashes != new_host_hashes,
            "pip_required": pip_required,
            "pip_synced": pip_synced,
            "pip_error": pip_error,
        }

    def _snapshot_collab_server_hashes(self) -> dict[str, str]:
        out: dict[str, str] = {}
        cdir = self.plugin_root / "collab_server"
        if not cdir.is_dir():
            return out
        for p in sorted(cdir.glob("*.mjs")):
            if p.name.startswith("test_"):
                continue
            try:
                out[p.name] = sha256_text_normalized(p)
            except OSError:
                continue
        return out

    def _snapshot_host_config_hashes(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for rel in _list_existing_managed_files(self.plugin_root):
            if any(rel == p or rel.startswith(p) for p in HOST_RELOAD_PREFIXES):
                fp = self.plugin_root / rel
                if fp.is_file():
                    if rel == ".mcp.json":
                        out[rel] = _normalize_mcp_json_for_reload_hash(fp)
                    else:
                        out[rel] = sha256_text_normalized(fp)
        # Track plugin.json structural fields while ignoring pure version bumps
        pj = read_plugin_manifest(self.plugin_root)
        if pj:
            structural = {k: v for k, v in pj.items() if k != "version"}
            out["plugin.json#structural"] = sha256_bytes(
                json.dumps(structural, sort_keys=True, ensure_ascii=False).encode("utf-8")
            )
        return out

    def _maybe_sync_pip(self) -> tuple[bool, str]:
        req_file = self.plugin_root / "requirements.txt"
        if not req_file.is_file():
            return False, ""
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(req_file)],
                cwd=str(self.plugin_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if proc.returncode == 0:
                return True, ""
            return False, (proc.stderr or proc.stdout or "").strip()[-400:]
        except Exception as exc:
            return False, str(exc)

    def apply_update(
        self,
        *,
        auto_pip: bool = False,
        force: bool = False,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        if not _UPDATE_EXEC_LOCK.acquire(blocking=False):
            return {"ok": False, "error": "已有更新任务正在执行，请稍候。"}
        try:
            install = detect_install_info(self.plugin_root)
            if install["dev_protected"] and not force:
                return {
                    "ok": False,
                    "dev_protected": True,
                    "error": install["reason"] or "当前目录处于开发保护状态，已拒绝自动覆写。",
                }

            st = self.load_state()
            manifest = st.get("latest_manifest")
            if not isinstance(manifest, dict):
                chk = self.check_for_updates(force=True, timeout=min(timeout, 15.0))
                if not chk.get("ok"):
                    return {"ok": False, "error": chk.get("error") or "无法获取最新版本清单。"}
                manifest = chk.get("manifest")

            manifest = validate_manifest(manifest)
            local_ver = install["version"]
            target_ver = manifest["version"]
            if not force and not is_newer_version(target_ver, local_ver):
                return {
                    "ok": True,
                    "already_latest": True,
                    "status": self.get_status(),
                    "current_version": local_ver,
                    "new_version": local_ver,
                    "message": f"当前已是最新版本 v{local_ver}。",
                }

            # Git install path (only when worktree is clean)
            if install["mode"] == "git":
                try:
                    res = self._apply_git_update(
                        target_ver,
                        install,
                        auto_pip=auto_pip,
                        channel=manifest.get("channel") or st["channel"],
                    )
                except RuntimeError as exc:
                    return {"ok": False, "error": str(exc)}
                with self._lock:
                    fresh_st = self.load_state()
                    fresh_st["last_update"] = {
                        "from_version": res["previous_version"],
                        "to_version": res["new_version"],
                        "updated_at": _now_iso(),
                        "mode": "git",
                    }
                    fresh_st["skipped_version"] = ""
                    if res.get("requires_host_reload"):
                        fresh_st["pending_host_reload_notice"] = (
                            f"已更新至 v{res['new_version']}（含插件配置/规则变更，建议在 Antigravity 插件页开关一次或重启客户端）。"
                        )
                    self.save_state(fresh_st)
                res["notes_zh"] = manifest.get("notes_zh", "")
                res["status"] = self.get_status()
                return res

            # ---- Release zip atomic upgrade pipeline ----
            asset = manifest["asset"]
            expected_sha = asset["sha256"]
            use_fallbacks = not bool(self._explicit_manifest_url)
            trusted_manifest_hosts: set[str] = set()
            if self._explicit_manifest_url:
                m_host = (urllib.parse.urlparse(self._explicit_manifest_url).hostname or "").lower()
                if m_host:
                    trusted_manifest_hosts.add(m_host)
            # Validate direct asset URL strictly against GitHub / explicit-manifest hosts BEFORE
            # adding any mirror/fallback hosts to candidate download URLs.
            if not is_allowed_download_url(asset["url"], extra_allowed_hosts=trusted_manifest_hosts):
                return {
                    "ok": False,
                    "error": f"拒绝从不受信任的地址下载更新包：{asset['url']}",
                }
            candidates, _direct_hosts = _build_candidate_urls(
                asset["url"],
                mirror_prefix=st["mirror_url"],
                use_builtin_fallbacks=use_fallbacks,
                allow_custom_primary_host=False,
                trusted_custom_hosts=trusted_manifest_hosts,
            )

            self.staging_dir.mkdir(parents=True, exist_ok=True)
            stage_zip = self.staging_dir / f"chengmen-paper-viewer-v{target_ver}.zip"
            stage_unpacked = self.staging_dir / f"unpacked-v{target_ver}-{int(time.time())}"

            download_err = ""
            actual_sha = ""
            downloaded_from = ""
            for url, via_mirror, cand_hosts in candidates:
                per_cand_timeout = (
                    min(float(timeout), 25.0 if via_mirror else 18.0)
                    if len(candidates) > 1
                    else float(timeout)
                )
                try:
                    _nbytes, got_sha = _download_to_file(
                        url,
                        stage_zip,
                        timeout=per_cand_timeout,
                        max_bytes=MAX_ARCHIVE_BYTES,
                        extra_allowed_hosts=cand_hosts,
                    )
                    if got_sha.lower() != expected_sha.lower():
                        try:
                            stage_zip.unlink()
                        except OSError:
                            pass
                        download_err = (
                            f"SHA-256 校验失败 ({url}): 期望 {expected_sha[:12]}...，实际 {got_sha[:12]}..."
                        )
                        continue
                    actual_sha = got_sha.lower()
                    downloaded_from = url
                    break
                except Exception as exc:
                    download_err = f"{url}: {exc}"
                    continue

            if not actual_sha:
                return {"ok": False, "error": f"下载或校验更新包失败：{download_err}"}

            try:
                unpacked_root = _safe_extract_zip(stage_zip, stage_unpacked)
                new_rel_files = _preflight_validate_unpacked(unpacked_root, target_ver)

                old_managed = _list_existing_managed_files(self.plugin_root)
                new_set = set(new_rel_files)
                to_backup = sorted(old_managed | new_set)

                prev_server_hash = (
                    sha256_text_normalized(self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs")
                    if (self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs").is_file()
                    else ""
                )
                prev_req_hash = (
                    sha256_text_normalized(self.plugin_root / "requirements.txt")
                    if (self.plugin_root / "requirements.txt").is_file()
                    else ""
                )
                prev_host_hashes = self._snapshot_host_config_hashes()
                prev_collab_hashes = self._snapshot_collab_server_hashes()

                # Create snapshot backup BEFORE mutating any live file
                base_backup_id = f"v{local_ver}_{_now_stamp()}"
                backup_id = base_backup_id
                suffix_idx = 1
                while (self.backups_dir / backup_id).exists():
                    backup_id = f"{base_backup_id}_{suffix_idx}"
                    suffix_idx += 1
                backup_dir = self.backups_dir / backup_id
                backup_files_dir = backup_dir / "files"
                backup_files_dir.mkdir(parents=True, exist_ok=True)

                backed_up: list[str] = []
                for rel in to_backup:
                    src = self.plugin_root / rel
                    if src.is_file():
                        dst = backup_files_dir / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                        backed_up.append(rel)

                added_only = sorted(rel for rel in new_rel_files if rel not in set(backed_up))
                backup_meta = {
                    "backup_id": backup_id,
                    "from_version": local_ver,
                    "to_version": target_ver,
                    "created_at": _now_iso(),
                    "backed_up_files": backed_up,
                    "added_files": added_only,
                }
                _atomic_write_json(backup_dir / "backup_meta.json", backup_meta)

                # Atomic swap with automatic rollback on any failure
                written_rels: list[str] = []
                removed_rels: list[str] = []
                try:
                    for rel in new_rel_files:
                        src_new = unpacked_root / rel
                        dst_live = self.plugin_root / rel
                        payload_bytes = src_new.read_bytes()
                        if rel == ".mcp.json" and dst_live.is_file():
                            merged_mcp = _merge_customized_mcp_json(dst_live.read_bytes(), payload_bytes)
                            if merged_mcp is not None:
                                payload_bytes = merged_mcp
                        _atomic_write_bytes(dst_live, payload_bytes)
                        written_rels.append(rel)

                    # Clean stale managed files removed in the new release
                    stale_rels = sorted(old_managed - new_set)
                    for rel in stale_rels:
                        if rel == ".chengmen_install.json":
                            continue
                        fp = self.plugin_root / rel
                        if fp.is_file():
                            _unlink_with_retry(fp)
                            _prune_empty_parents(fp, self.plugin_root)
                            removed_rels.append(rel)

                    # Write/refresh release_files.json if not shipped in archive
                    if "release_files.json" not in new_set:
                        _atomic_write_json(
                            self.plugin_root / "release_files.json",
                            {
                                "version": target_ver,
                                "files": [{"path": r, "sha256": sha256_file(self.plugin_root / r)} for r in new_rel_files],
                            },
                        )

                    new_req_hash = (
                        sha256_text_normalized(self.plugin_root / "requirements.txt")
                        if (self.plugin_root / "requirements.txt").is_file()
                        else ""
                    )
                    _atomic_write_json(
                        self.plugin_root / ".chengmen_install.json",
                        {
                            "source": "release",
                            "version": target_ver,
                            "channel": manifest["channel"],
                            "installed_at": _now_iso(),
                            "asset_sha256": actual_sha,
                            "downloaded_from": downloaded_from,
                            "requirements_hash": new_req_hash,
                        },
                    )
                except Exception as swap_exc:
                    # Full rollback from backup snapshot
                    rollback_ok = True
                    rollback_err = ""
                    try:
                        backed_set = set(backed_up)
                        for rel in written_rels:
                            if rel not in backed_set:
                                fp = self.plugin_root / rel
                                if fp.is_file():
                                    _unlink_with_retry(fp)
                                    _prune_empty_parents(fp, self.plugin_root)
                        for rel in backed_up:
                            b_src = backup_files_dir / rel
                            if b_src.is_file():
                                _atomic_write_bytes(self.plugin_root / rel, b_src.read_bytes())
                    except Exception as rb_exc:
                        rollback_ok = False
                        rollback_err = str(rb_exc)
                    if rollback_ok:
                        shutil.rmtree(backup_dir, ignore_errors=True)
                    return {
                        "ok": False,
                        "rolled_back": rollback_ok,
                        "rollback_error": rollback_err,
                        "error": f"替换更新文件时发生错误，已自动回滚到 v{local_ver}：{swap_exc}",
                    }

                # Post-swap metadata & reload directives
                new_server_hash = (
                    sha256_text_normalized(self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs")
                    if (self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs").is_file()
                    else ""
                )
                new_host_hashes = self._snapshot_host_config_hashes()
                new_collab_hashes = self._snapshot_collab_server_hashes()
                server_mjs_changed = prev_server_hash != new_server_hash
                collab_server_changed = prev_collab_hashes != new_collab_hashes
                requires_host_reload = bool(
                    manifest.get("requires_host_reload") or (prev_host_hashes != new_host_hashes)
                )
                pip_required = bool(prev_req_hash and new_req_hash and prev_req_hash != new_req_hash)
                pip_synced = False
                pip_error = ""
                if pip_required and auto_pip:
                    pip_synced, pip_error = self._maybe_sync_pip()
                    if pip_synced:
                        pip_required = False

                self._prune_old_backups()

                with self._lock:
                    fresh_st = self.load_state()
                    fresh_st["last_update"] = {
                        "from_version": local_ver,
                        "to_version": target_ver,
                        "updated_at": _now_iso(),
                        "mode": "release",
                        "backup_id": backup_id,
                        "asset_sha256": actual_sha,
                    }
                    fresh_st["skipped_version"] = ""
                    if requires_host_reload:
                        fresh_st["pending_host_reload_notice"] = (
                            f"已升级至 v{target_ver}。本次更新包含插件清单/钩子/规则变更，建议在 Antigravity 插件页关闭再开启一次或重启客户端以使全部新配置生效。"
                        )
                    else:
                        fresh_st["pending_host_reload_notice"] = ""
                    self.save_state(fresh_st)

                return {
                    "ok": True,
                    "mode": "release",
                    "previous_version": local_ver,
                    "new_version": target_ver,
                    "backup_id": backup_id,
                    "files_updated": len(written_rels),
                    "files_removed": len(removed_rels),
                    "server_mjs_changed": server_mjs_changed,
                    "collab_server_changed": collab_server_changed,
                    "requires_host_reload": requires_host_reload,
                    "pip_required": pip_required,
                    "pip_synced": pip_synced,
                    "pip_error": pip_error,
                    "notes_zh": manifest.get("notes_zh", ""),
                    "status": self.get_status(),
                }
            finally:
                shutil.rmtree(stage_unpacked, ignore_errors=True)
                if stage_zip.exists():
                    try:
                        stage_zip.unlink()
                    except OSError:
                        pass
        finally:
            _UPDATE_EXEC_LOCK.release()

    def rollback_update(self, backup_id: str | None = None) -> dict[str, Any]:
        if not _UPDATE_EXEC_LOCK.acquire(blocking=False):
            return {"ok": False, "error": "已有更新任务正在执行，请稍候。"}
        try:
            install = detect_install_info(self.plugin_root)
            if install["dev_protected"]:
                return {
                    "ok": False,
                    "dev_protected": True,
                    "error": install["reason"] or "当前目录处于开发保护状态，已拒绝回滚覆写。",
                }
            if install["mode"] == "git":
                return {
                    "ok": False,
                    "error": "Git 克隆安装模式请直接使用 git checkout / git reset 回滚。",
                }

            backups = self.list_backups()
            if not backups:
                return {"ok": False, "error": "没有可回滚的历史备份。"}

            chosen = None
            if backup_id:
                for b in backups:
                    if b["backup_id"] == backup_id:
                        chosen = b
                        break
                if chosen is None:
                    return {"ok": False, "error": f"未找到指定备份：{backup_id}"}
            else:
                chosen = backups[0]

            bdir = self.backups_dir / chosen["backup_id"]
            meta = json.loads((bdir / "backup_meta.json").read_text(encoding="utf-8-sig"))
            files_dir = bdir / "files"
            backed_up = [str(r) for r in (meta.get("backed_up_files") or []) if _is_safe_rel_path(str(r))]
            added_files = [str(r) for r in (meta.get("added_files") or []) if _is_safe_rel_path(str(r))]

            cur_ver = get_local_version(self.plugin_root)
            prev_server_hash = (
                sha256_text_normalized(self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs")
                if (self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs").is_file()
                else ""
            )
            prev_collab_hashes = self._snapshot_collab_server_hashes()

            current_managed = _list_existing_managed_files(self.plugin_root)
            to_remove = (current_managed - set(backed_up)) | set(added_files)

            # Restore backed-up files BEFORE deleting newly-added orphan files so a write
            # failure cannot leave the installation stripped of live files.
            restored = 0
            try:
                for rel in backed_up:
                    src = files_dir / rel
                    if src.is_file():
                        _atomic_write_bytes(self.plugin_root / rel, src.read_bytes())
                        restored += 1

                for rel in sorted(to_remove):
                    if rel == ".chengmen_install.json":
                        continue
                    fp = self.plugin_root / rel
                    if fp.is_file():
                        _unlink_with_retry(fp)
                        _prune_empty_parents(fp, self.plugin_root)
            except Exception as rb_exc:
                return {
                    "ok": False,
                    "error": f"回滚恢复备份 {chosen['backup_id']} 失败：{rb_exc}",
                }

            restored_ver = get_local_version(self.plugin_root)
            new_server_hash = (
                sha256_text_normalized(self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs")
                if (self.plugin_root / "sidecars" / "paper_viewer" / "server.mjs").is_file()
                else ""
            )
            new_collab_hashes = self._snapshot_collab_server_hashes()

            _atomic_write_json(
                self.plugin_root / ".chengmen_install.json",
                {
                    "source": "release",
                    "version": restored_ver,
                    "installed_at": _now_iso(),
                    "rolled_back_from": cur_ver,
                    "backup_id": chosen["backup_id"],
                },
            )

            st = self.load_state()
            st["last_update"] = {
                "from_version": cur_ver,
                "to_version": restored_ver,
                "updated_at": _now_iso(),
                "mode": "rollback",
                "backup_id": chosen["backup_id"],
            }
            self.save_state(st)

            return {
                "ok": True,
                "previous_version": cur_ver,
                "new_version": restored_ver,
                "backup_id": chosen["backup_id"],
                "files_restored": restored,
                "server_mjs_changed": prev_server_hash != new_server_hash,
                "collab_server_changed": prev_collab_hashes != new_collab_hashes,
                "requires_host_reload": True,
                "status": self.get_status(),
            }
        finally:
            _UPDATE_EXEC_LOCK.release()


# =====================================================================
# CLI Entry Point
# =====================================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chengmen Paper Viewer Release Updater")
    parser.add_argument(
        "command",
        choices=("status", "check", "apply", "rollback"),
        help="Updater action",
    )
    parser.add_argument("--plugin-root", default="", help="Override plugin directory")
    parser.add_argument("--data-dir", default="", help="Override plugin data directory")
    parser.add_argument("--manifest-url", default="", help="Override manifest.json URL")
    parser.add_argument("--mirror", default=None, help="Set mirror prefix before running")
    parser.add_argument("--backup-id", default="", help="Specific backup ID for rollback")
    parser.add_argument("--force", action="store_true", help="Bypass cache or version check")
    parser.add_argument("--auto-pip", action="store_true", help="Auto-run pip install when requirements change")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    args = parser.parse_args(argv)

    upd = PaperUpdater(
        plugin_root=Path(args.plugin_root) if args.plugin_root else None,
        data_dir=Path(args.data_dir) if args.data_dir else None,
        manifest_url=args.manifest_url or None,
    )
    if args.mirror is not None:
        upd.set_config(mirror_url=args.mirror)

    if args.command == "status":
        res = upd.get_status()
    elif args.command == "check":
        res = upd.check_for_updates(force=True)
    elif args.command == "apply":
        res = upd.apply_update(auto_pip=args.auto_pip, force=args.force)
    else:
        res = upd.rollback_update(backup_id=args.backup_id or None)

    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if args.command in ("status", "check"):
            cur = res.get("current_version", "?")
            lat = res.get("latest_version") or "-"
            avail = res.get("update_available")
            print(f"Chengmen Paper Viewer v{cur} | latest: {lat} | update_available: {avail}")
            if res.get("error"):
                print(f"Error: {res['error']}", file=sys.stderr)
        elif res.get("ok"):
            print(f"OK: v{res.get('previous_version', '?')} -> v{res.get('new_version', '?')}")
        else:
            print(f"FAILED: {res.get('error', 'unknown error')}", file=sys.stderr)

    return 0 if res.get("ok", False) else 1


if __name__ == "__main__":
    raise SystemExit(main())

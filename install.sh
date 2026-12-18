#!/usr/bin/env bash
# Chengmen Paper Viewer - One-Click macOS / Linux Release Installer & Upgrader.
#
# Usage:
#   curl -fsSL https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/install.sh | bash
#   curl -fsSL ... | bash -s -- --target all --mirror https://ghfast.top/
set -euo pipefail

REPO="JiangtaoDing/chengmen-paper-viewer"
VERSION=""
CHANNEL="stable"
TARGET="antigravity"
MIRROR=""
INSTALL_DIR=""
SKIP_PIP=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="$2"; shift 2 ;;
    --channel) CHANNEL="$2"; shift 2 ;;
    --target) TARGET="$2"; shift 2 ;;
    --mirror) MIRROR="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --skip-pip) SKIP_PIP=1; shift ;;
    -h|--help)
      echo "Usage: install.sh [--target antigravity|codex|all] [--version v1.1.0] [--channel stable|beta] [--mirror https://ghfast.top/] [--install-dir PATH] [--skip-pip]"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

case "$TARGET" in
  antigravity|codex|all) ;;
  *) echo "Error: --target must be antigravity, codex, or all (got: $TARGET)" >&2; exit 1 ;;
esac

echo ""
echo "=== Chengmen Paper Viewer Installer ==="

# 1. Detect Python 3.9+
PYTHON_BIN=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; assert sys.version_info >= (3, 9)' >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "$cand")"
      break
    fi
  fi
done
if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.9+ not found on PATH." >&2
  exit 1
fi
echo "[1/5] Python: ${PYTHON_BIN}"

if [[ "$TARGET" == codex && -n "${BASH_SOURCE[0]:-}" && -z "$INSTALL_DIR$VERSION$MIRROR" && "$CHANNEL" == stable && "$SKIP_PIP" == 0 && "$REPO" == JiangtaoDing/chengmen-paper-viewer ]]; then
  native_installer="$(dirname "${BASH_SOURCE[0]}")/codex/native-sidebar/install.py"
  if [[ -f "$native_installer" ]]; then
    exec "$PYTHON_BIN" "$native_installer"
  fi
fi

if [[ "$SKIP_PIP" -eq 0 ]]; then
  if ! "$PYTHON_BIN" -c 'import pymupdf' >/dev/null 2>&1; then
    echo "      Installing required Python dependency (pymupdf)..."
    "$PYTHON_BIN" -m pip install --disable-pip-version-check "pymupdf>=1.24.0,<2.0" || \
      echo "Warning: pip install pymupdf failed. Run: pip install 'pymupdf>=1.24.0,<2.0'" >&2
  fi
fi

if [[ -n "$VERSION" ]]; then
  TAG="${VERSION#v}"
  TAG="v${TAG}"
  MANIFEST_URL="https://github.com/${REPO}/releases/download/${TAG}/manifest.json"
elif [[ "$CHANNEL" == "beta" ]]; then
  MANIFEST_URL="https://github.com/${REPO}/releases/download/beta/manifest.json"
else
  MANIFEST_URL="https://github.com/${REPO}/releases/latest/download/manifest.json"
fi

# 2-5. Use Python stdlib for mirror fallback, strict HTTPS allowlist & SHA-256 verification, safe extraction & backup
"$PYTHON_BIN" - "$MANIFEST_URL" "$MIRROR" "$TARGET" "$INSTALL_DIR" "$CHANNEL" "$PYTHON_BIN" <<'PY'
import hashlib, json, os, re, shutil, stat, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, zipfile
from pathlib import Path

MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024

manifest_url, mirror, target, explicit_install_dir, channel, python_bin = sys.argv[1:7]
home = Path.home()
agy_data_dir = home / ".gemini" / "antigravity" / "plugin_data" / "chengmen-paper-viewer"
if not agy_data_dir.parent.is_dir():
    agy_data_dir = home / ".chengmen_paper_viewer"
codex_data_dir = home / ".chengmen_paper_viewer"

allowed_hosts = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
}
fallbacks = ["https://ghfast.top/", "https://gh-proxy.com/"]

manifest_parsed = urllib.parse.urlparse(manifest_url)
is_local_test = (
    manifest_parsed.scheme == "http"
    and (manifest_parsed.hostname or "").lower() in ("127.0.0.1", "localhost")
)

def assert_allowed_asset_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and is_local_test and host in ("127.0.0.1", "localhost"):
        return
    if parsed.scheme != "https" or host not in allowed_hosts:
        raise ValueError(f"Refused untrusted asset URL in manifest.json: {url}")

def assert_url_allowed(url: str, hosts: set[str]) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and is_local_test and host in ("127.0.0.1", "localhost"):
        return
    if parsed.scheme == "https" and is_local_test and host in ("127.0.0.1", "localhost"):
        return
    if parsed.scheme != "https" or host not in hosts:
        raise ValueError(f"Refused untrusted URL: {url}")

def candidates(url: str) -> list[tuple[str, set[str]]]:
    parsed = urllib.parse.urlparse(url)
    is_gh = parsed.scheme == "https" and (parsed.hostname or "").lower() in allowed_hosts
    out: list[tuple[str, set[str]]] = []
    seen: set[str] = set()
    if mirror and is_gh:
        m = mirror.strip()
        if not m.startswith("https://"):
            raise SystemExit("Mirror URL must start with https://")
        m_host = (urllib.parse.urlparse(m).hostname or "").lower()
        c_url = m.replace("{url}", url) if "{url}" in m else (m.rstrip("/") + "/" + url)
        if c_url not in seen:
            seen.add(c_url)
            out.append((c_url, allowed_hosts | ({m_host} if m_host else set())))
    if url not in seen:
        seen.add(url)
        out.append((url, set(allowed_hosts)))
    if is_gh:
        for fb in fallbacks:
            fb_host = (urllib.parse.urlparse(fb).hostname or "").lower()
            c_url = fb.rstrip("/") + "/" + url
            if c_url not in seen:
                seen.add(c_url)
                out.append((c_url, allowed_hosts | ({fb_host} if fb_host else set())))
    return out

class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts: set[str]) -> None:
        super().__init__()
        self._hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            assert_url_allowed(resolved, self._hosts)
        except ValueError as exc:
            raise urllib.error.URLError(str(exc)) from exc
        return super().redirect_request(req, fp, code, msg, headers, resolved)

def fetch(url: str, hosts: set[str], *, timeout: float = 30.0, max_bytes: int = MAX_ARCHIVE_BYTES) -> bytes:
    assert_url_allowed(url, hosts)
    opener = urllib.request.build_opener(_SafeRedirectHandler(hosts))
    req = urllib.request.Request(url, headers={"User-Agent": "chengmen-installer/1.1"})
    with opener.open(req, timeout=timeout) as r:
        assert_url_allowed(r.geturl(), hosts)
        cl = r.headers.get("Content-Length")
        if cl and cl.isdigit() and int(cl) > max_bytes:
            raise ValueError(f"Remote asset exceeds size limit ({int(cl)} > {max_bytes} bytes)")
        chunks = []
        total = 0
        while True:
            buf = r.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError(f"Download exceeded size cap ({max_bytes} bytes)")
            chunks.append(buf)
        return b"".join(chunks)

print("[2/5] Fetching release manifest...")
manifest = None
last_err = ""
for u, cand_hosts in candidates(manifest_url):
    try:
        print(f"  -> {u}")
        obj = json.loads(fetch(u, cand_hosts, timeout=15.0, max_bytes=MAX_MANIFEST_BYTES).decode("utf-8-sig"))
        if not isinstance(obj, dict) or not obj.get("version") or not isinstance(obj.get("asset"), dict):
            raise ValueError("Malformed manifest.json")
        ver_str = str(obj.get("version") or "").strip()
        if not re.match(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$", ver_str):
            raise ValueError(f"Invalid SemVer version in manifest.json: {ver_str!r}")
        a_url = str(obj["asset"].get("url") or "").strip()
        a_sha = str(obj["asset"].get("sha256") or "").strip().lower()
        if not re.match(r"^[0-9a-f]{64}$", a_sha):
            raise ValueError("Invalid SHA-256 in manifest.json")
        assert_allowed_asset_url(a_url)
        manifest = obj
        break
    except Exception as exc:
        last_err = str(exc)
if not manifest:
    raise SystemExit(f"Failed to fetch valid manifest.json: {last_err}")

ver = str(manifest["version"]).strip()
asset_url = str(manifest["asset"]["url"]).strip()
expected_sha = str(manifest["asset"]["sha256"]).strip().lower()
chan_name = str(manifest.get("channel") or channel)
print(f"      Target Release: v{ver} ({chan_name})")

print("[3/5] Downloading release archive & verifying SHA-256...")
tmp_root = Path(tempfile.mkdtemp(prefix="chengmen_install_"))
try:
    zip_path = tmp_root / f"chengmen-paper-viewer-v{ver}.zip"
    downloaded_from = ""
    for u, cand_hosts in candidates(asset_url):
        try:
            print(f"  -> {u}")
            raw = fetch(u, cand_hosts, timeout=60.0, max_bytes=MAX_ARCHIVE_BYTES)
            actual = hashlib.sha256(raw).hexdigest().lower()
            if actual != expected_sha:
                print(f"  ! SHA-256 mismatch from {u}, trying next source...", file=sys.stderr)
                continue
            zip_path.write_bytes(raw)
            downloaded_from = u
            break
        except Exception as exc:
            last_err = str(exc)
    if not downloaded_from:
        raise SystemExit(f"Failed to download verified archive: {last_err}")
    print(f"      SHA-256 verified OK ({expected_sha[:16]}...)")

    unpacked = tmp_root / "unpacked"
    unpacked.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        total_uncompressed = 0
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise SystemExit(f"Refused symlink in archive: {info.filename}")
            rel = info.filename.replace("\\", "/").strip("/")
            if not rel or rel == ".":
                continue
            total_uncompressed += int(info.file_size or 0)
            if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                raise SystemExit("Archive exceeds maximum uncompressed size limit (200 MiB)")
            target_p = (unpacked / rel).resolve()
            if target_p != unpacked.resolve() and unpacked.resolve() not in target_p.parents:
                raise SystemExit(f"Unsafe zip path: {info.filename}")
            if info.is_dir():
                target_p.mkdir(parents=True, exist_ok=True)
            else:
                target_p.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as s, target_p.open("wb") as d:
                    shutil.copyfileobj(s, d)

    src_root = unpacked
    if not (src_root / "plugin.json").is_file():
        dirs = [p for p in unpacked.iterdir() if p.is_dir() and p.name != "__MACOSX"]
        if len(dirs) == 1 and (dirs[0] / "plugin.json").is_file():
            src_root = dirs[0]
        else:
            raise SystemExit("Archive missing plugin.json")

    new_rels = sorted(
        p.relative_to(src_root).as_posix()
        for p in src_root.rglob("*")
        if p.is_file()
    )
    new_rel_set = set(new_rels)
    if target in ("codex", "all") and not {"codex/native-sidebar/panel.py", "codex/native-sidebar/mcp_bridge.js"} <= new_rel_set:
        raise SystemExit("Archive predates native panels. Run python codex/native-sidebar/install.py from the main checkout.")

    def install_into(install_dir: Path, data_dir: Path, configure_codex: bool, target_tag: str = "default") -> None:
        install_dir = install_dir.expanduser().resolve()
        data_dir = data_dir.expanduser().resolve()
        if (install_dir / ".git").exists() or (install_dir / ".chengmen_dev_lock").exists():
            raise SystemExit(f"Refused to overwrite git/locked directory at {install_dir}. Use git pull or pass --install-dir.")

        old_ver = ""
        old_pj = install_dir / "plugin.json"
        if old_pj.is_file():
            try:
                old_ver = str(json.loads(old_pj.read_text(encoding="utf-8-sig")).get("version") or "").strip()
            except Exception:
                old_ver = ""

        old_managed = []
        old_managed_set = set()
        old_rf = install_dir / "release_files.json"
        if old_rf.is_file():
            try:
                raw_rf = json.loads(old_rf.read_text(encoding="utf-8-sig"))
                for item in (raw_rf.get("files") if isinstance(raw_rf, dict) else raw_rf) or []:
                    rp = (item.get("path") if isinstance(item, dict) else str(item)).replace("\\", "/").strip("/")
                    if rp and rp not in old_managed_set:
                        old_managed_set.add(rp)
                        old_managed.append(rp)
            except Exception:
                pass
        # Also collect legacy mcp_app/dist files removed in v1.1.3+ even on installs lacking release_files.json
        legacy_mcp_dist = install_dir / "mcp_app" / "dist"
        if legacy_mcp_dist.is_dir():
            for fp in legacy_mcp_dist.rglob("*"):
                if fp.is_file():
                    rel_l = fp.relative_to(install_dir).as_posix()
                    if rel_l not in old_managed_set:
                        old_managed_set.add(rel_l)
                        old_managed.append(rel_l)

        print(f"      Installing to {install_dir} ...")
        if install_dir.exists() and old_ver:
            base_backup_id = f"v{old_ver}_{time.strftime('%Y%m%d_%H%M%S')}_{target_tag}"
            backup_id = base_backup_id
            bk_idx = 1
            while (data_dir / "updates" / "backups" / backup_id).exists():
                backup_id = f"{base_backup_id}_{bk_idx}"
                bk_idx += 1
            bdir = data_dir / "updates" / "backups" / backup_id
            bfiles = bdir / "files"
            bfiles.mkdir(parents=True, exist_ok=True)
            backed_up = []
            for rel in sorted(new_rel_set | set(old_managed)):
                src_old = install_dir / rel
                if src_old.is_file():
                    dst_bk = bfiles / rel
                    dst_bk.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_old, dst_bk)
                    backed_up.append(rel)
            backed_set = set(backed_up)
            bmeta = {
                "backup_id": backup_id,
                "from_version": old_ver,
                "to_version": ver,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "backed_up_files": backed_up,
                "added_files": sorted(r for r in new_rels if r not in backed_set),
            }
            (bdir / "backup_meta.json").write_text(json.dumps(bmeta, indent=2) + "\n", encoding="utf-8")
            print(f"      Previous v{old_ver} backed up to {bdir}")
        install_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_root, install_dir, dirs_exist_ok=True)

        install_root_res = install_dir.resolve()
        for rel in old_managed:
            if rel not in new_rel_set and rel != ".chengmen_install.json":
                stale_fp = install_dir / rel
                if stale_fp.is_file():
                    try:
                        stale_fp.unlink()
                    except OSError:
                        pass
                    parent = stale_fp.parent
                    while parent != install_dir and parent != parent.parent:
                        try:
                            parent.resolve().relative_to(install_root_res)
                            parent.rmdir()
                        except (OSError, ValueError):
                            break
                        parent = parent.parent

        for sh_f in install_dir.glob("*.sh"):
            sh_f.chmod(0o755)

        if configure_codex:
            mcp_obj = {
                "mcpServers": {
                    "chengmen_panel": {
                        "command": python_bin,
                        "cwd": str(install_dir),
                        "args": [
                            "-X", "utf8", "-B",
                            str(install_dir / "codex" / "native-sidebar" / "panel.py"),
                        ],
                    }
                }
            }
            (install_dir / ".mcp.json").write_text(json.dumps(mcp_obj, indent=2) + "\n", encoding="utf-8")

            mp_path = install_dir.parent / "marketplace.json"
            mp_obj = {}
            if mp_path.is_file():
                try:
                    loaded = json.loads(mp_path.read_text(encoding="utf-8-sig"))
                    if isinstance(loaded, dict):
                        mp_obj = loaded
                except Exception:
                    mp_obj = {}
            plugins = [
                p for p in (mp_obj.get("plugins") or [])
                if isinstance(p, dict) and p.get("name") != "chengmen-paper-viewer"
            ]
            plugins.append({
                "name": "chengmen-paper-viewer",
                "source": {"source": "local", "path": f"./{install_dir.name}"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                "category": "Productivity",
            })
            final_mp = {
                "name": str(mp_obj.get("name") or "local-plugins"),
                "interface": mp_obj.get("interface") if isinstance(mp_obj.get("interface"), dict) else {"displayName": "Local Plugins"},
                "plugins": plugins,
            }
            mp_path.write_text(json.dumps(final_mp, indent=2) + "\n", encoding="utf-8")
            print(f"      Registered Codex plugin manifest in {mp_path}")

        stamp = {
            "source": "release",
            "version": ver,
            "channel": chan_name,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "asset_sha256": expected_sha,
            "downloaded_from": downloaded_from,
            "requirements_hash": manifest.get("requirements_hash", ""),
        }
        (install_dir / ".chengmen_install.json").write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")

        if mirror:
            data_dir.mkdir(parents=True, exist_ok=True)
            st_p = data_dir / "update_state.json"
            if not st_p.exists():
                st_p.write_text(
                    json.dumps({"schema_version": 1, "policy": "notify", "channel": chan_name, "mirror_url": mirror.rstrip("/") + "/"}, indent=2) + "\n",
                    encoding="utf-8",
                )

    print(f"[4/5] Installing release files (target={target})...")
    installed_dirs = []
    if explicit_install_dir:
        if target == "all":
            raise SystemExit("Cannot combine --install-dir with --target all. Use --target antigravity or --target codex.")
        is_codex = (target == "codex")
        p_dst = Path(explicit_install_dir).expanduser().resolve()
        install_into(p_dst, codex_data_dir if is_codex else agy_data_dir, is_codex, "codex" if is_codex else "antigravity")
        installed_dirs.append(p_dst)
    else:
        if target in ("antigravity", "all"):
            p_agy = (home / ".gemini" / "config" / "plugins" / "chengmen-paper-viewer").resolve()
            install_into(p_agy, agy_data_dir, False, "antigravity")
            installed_dirs.append(p_agy)
        if target in ("codex", "all"):
            p_cdx = (home / ".agents" / "plugins" / "chengmen-paper-viewer").resolve()
            install_into(p_cdx, codex_data_dir, True, "codex")
            installed_dirs.append(p_cdx)

    print(f"[5/5] Done! Installed Chengmen Paper Viewer v{ver}.")
    print("")
    for d in installed_dirs:
        print(f"  Plugin path : {d}")
    print("  Auto-update : Enabled (toolbar version badge -> one-click or idle auto-update)")
    if target == "codex":
        print("  Next step   : Open OpenAI Codex -> Local Plugins -> Enable Chengmen Paper Viewer")
    elif target == "all":
        print("  Next step   : Open Antigravity (UI Plugins) and/or OpenAI Codex (Local Plugins)")
    else:
        print("  Next step   : Open Antigravity -> UI Plugins -> Chengmen Paper Viewer")
    print("")
finally:
    shutil.rmtree(tmp_root, ignore_errors=True)
PY

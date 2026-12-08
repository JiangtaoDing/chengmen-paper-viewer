#!/usr/bin/env bash
# Chengmen Paper Viewer - One-Click macOS / Linux Release Installer & Upgrader.
#
# Usage:
#   curl -fsSL https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/install.sh | bash
#   curl -fsSL ... | bash -s -- --mirror https://ghfast.top/
set -euo pipefail

REPO="JiangtaoDing/chengmen-paper-viewer"
VERSION=""
CHANNEL="stable"
MIRROR=""
INSTALL_DIR="${HOME}/.gemini/config/plugins/chengmen-paper-viewer"
SKIP_PIP=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="$2"; shift 2 ;;
    --channel) CHANNEL="$2"; shift 2 ;;
    --mirror) MIRROR="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --repo) REPO="$2"; shift 2 ;;
    --skip-pip) SKIP_PIP=1; shift ;;
    -h|--help)
      echo "Usage: install.sh [--version v1.0.0] [--channel stable|beta] [--mirror https://ghfast.top/] [--install-dir PATH] [--skip-pip]"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

DATA_DIR="${HOME}/.gemini/antigravity/plugin_data/chengmen-paper-viewer"
if [[ ! -d "${HOME}/.gemini/antigravity/plugin_data" ]]; then
  DATA_DIR="${HOME}/.chengmen_paper_viewer"
fi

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

if [[ "$SKIP_PIP" -eq 0 ]]; then
  if ! "$PYTHON_BIN" -c 'import pymupdf' >/dev/null 2>&1; then
    echo "      Installing required Python dependency (pymupdf)..."
    "$PYTHON_BIN" -m pip install --disable-pip-version-check "pymupdf>=1.24.0,<2.0" || \
      echo "Warning: pip install pymupdf failed. Run: pip install 'pymupdf>=1.24.0,<2.0'" >&2
  fi
fi

# Guard against overwriting developer git worktrees
if [[ -e "${INSTALL_DIR}/.git" || -e "${INSTALL_DIR}/.chengmen_dev_lock" ]]; then
  echo "Error: Refused to overwrite git/locked directory at ${INSTALL_DIR}. Use git pull or pass --install-dir." >&2
  exit 1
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

# 2-5. Use Python stdlib for mirror fallback, strict SHA-256 verification, safe extraction & backup
"$PYTHON_BIN" - "$MANIFEST_URL" "$MIRROR" "$INSTALL_DIR" "$DATA_DIR" "$CHANNEL" <<'PY'
import hashlib, json, os, shutil, stat, sys, tempfile, time, urllib.parse, urllib.request, zipfile
from pathlib import Path

manifest_url, mirror, install_dir_s, data_dir_s, channel = sys.argv[1:6]
install_dir = Path(install_dir_s).expanduser().resolve()
data_dir = Path(data_dir_s).expanduser().resolve()
fallbacks = ["https://ghfast.top/", "https://gh-proxy.com/"]

def candidates(url: str) -> list[str]:
    out = []
    if mirror:
        m = mirror.strip()
        if not m.startswith("https://"):
            raise SystemExit("Mirror URL must start with https://")
        out.append(m.rstrip("/") + "/" + url)
    out.append(url)
    for fb in fallbacks:
        c = fb.rstrip("/") + "/" + url
        if c not in out:
            out.append(c)
    return out

def fetch(url: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "chengmen-installer/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

print("[2/5] Fetching release manifest...")
manifest = None
last_err = ""
for u in candidates(manifest_url):
    try:
        print(f"  -> {u}")
        manifest = json.loads(fetch(u, timeout=15.0).decode("utf-8-sig"))
        break
    except Exception as exc:
        last_err = str(exc)
if not isinstance(manifest, dict) or not manifest.get("version"):
    raise SystemExit(f"Failed to fetch manifest.json: {last_err}")

ver = str(manifest["version"]).strip()
asset_url = str(manifest["asset"]["url"]).strip()
expected_sha = str(manifest["asset"]["sha256"]).strip().lower()
if len(expected_sha) != 64:
    raise SystemExit("Invalid SHA-256 in manifest.json")
print(f"      Target Release: v{ver} ({manifest.get('channel', channel)})")

print("[3/5] Downloading release archive & verifying SHA-256...")
tmp_root = Path(tempfile.mkdtemp(prefix="chengmen_install_"))
try:
    zip_path = tmp_root / f"chengmen-paper-viewer-v{ver}.zip"
    downloaded_from = ""
    for u in candidates(asset_url):
        try:
            print(f"  -> {u}")
            raw = fetch(u, timeout=60.0)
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
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise SystemExit(f"Refused symlink in archive: {info.filename}")
            rel = info.filename.replace("\\", "/").strip("/")
            if not rel:
                continue
            target = (unpacked / rel).resolve()
            if target != unpacked.resolve() and unpacked.resolve() not in target.parents:
                raise SystemExit(f"Unsafe zip path: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as s, target.open("wb") as d:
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

    old_ver = ""
    old_pj = install_dir / "plugin.json"
    if old_pj.is_file():
        try:
            old_ver = str(json.loads(old_pj.read_text(encoding="utf-8-sig")).get("version") or "").strip()
        except Exception:
            old_ver = ""

    old_managed = []
    old_rf = install_dir / "release_files.json"
    if old_rf.is_file():
        try:
            raw_rf = json.loads(old_rf.read_text(encoding="utf-8-sig"))
            for item in (raw_rf.get("files") if isinstance(raw_rf, dict) else raw_rf) or []:
                rp = (item.get("path") if isinstance(item, dict) else str(item)).replace("\\", "/").strip("/")
                if rp:
                    old_managed.append(rp)
        except Exception:
            pass

    print(f"[4/5] Installing to {install_dir} ...")
    if install_dir.exists() and old_ver:
        backup_id = f"v{old_ver}_{time.strftime('%Y%m%d_%H%M%S')}"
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

    for rel in old_managed:
        if rel not in new_rel_set and rel != ".chengmen_install.json":
            stale_fp = install_dir / rel
            if stale_fp.is_file():
                try:
                    stale_fp.unlink()
                except OSError:
                    pass

    for sh_f in install_dir.glob("*.sh"):
        sh_f.chmod(0o755)

    stamp = {
        "source": "release",
        "version": ver,
        "channel": manifest.get("channel", channel),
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
                json.dumps({"schema_version": 1, "policy": "notify", "channel": channel, "mirror_url": mirror.rstrip("/") + "/"}, indent=2) + "\n",
                encoding="utf-8",
            )

    print(f"[5/5] Done! Installed Chengmen Paper Viewer v{ver}.")
    print(f"  Plugin path : {install_dir}")
    print("  Auto-update : Enabled (toolbar version badge -> one-click or idle auto-update)")
    print("  Next step   : Open Antigravity -> UI Plugins -> Chengmen Paper Viewer")
finally:
    shutil.rmtree(tmp_root, ignore_errors=True)
PY

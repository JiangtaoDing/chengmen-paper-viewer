"""Automated tests for Release packaging, update detection, atomic self-update, and rollback."""
from __future__ import annotations

import functools
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
import zipfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_release  # noqa: E402
import mcp_server  # noqa: E402
import paper_updater  # noqa: E402
import paper_viewer  # noqa: E402


def _make_minimal_plugin_tree(root: Path, version: str, *, extra_files: dict[str, str] | None = None, server_mjs_extra: str = "") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "chengmen-paper-viewer", "version": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "mcp_server.py").write_text(f'SERVER_VERSION = "{version}"\n', encoding="utf-8")
    (root / "paper_viewer.py").write_text(f'VIEWER_VERSION = "{version}"\n', encoding="utf-8")
    (root / "paper_lock.py").write_text("LOCK_OK = True\n", encoding="utf-8")
    (root / "paper_updater.py").write_text(f'UPDATER_VERSION = "{version}"\n', encoding="utf-8")
    (root / "requirements.txt").write_text("pymupdf>=1.24.0,<2.0\n", encoding="utf-8")
    sc_dir = root / "sidecars" / "paper_viewer"
    sc_dir.mkdir(parents=True, exist_ok=True)
    (sc_dir / "server.mjs").write_text(f"// server v{version}\n{server_mjs_extra}\n", encoding="utf-8")
    (sc_dir / "sidecar.json").write_text(json.dumps({"command": "node", "args": ["server.mjs"], "restart_policy": "always"}), encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class TestPaperUpdaterAndRelease(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_git_update_stops_at_release_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dest = root / "origin", root / "installed"

            def git(repo, *args):
                return subprocess.run(
                    ["git", *args], cwd=repo, check=True, capture_output=True,
                    encoding="utf-8", timeout=15,
                ).stdout.strip()

            _make_minimal_plugin_tree(src, "1.2.0")
            git(src, "init", "-b", "main")
            git(src, "config", "user.name", "Test")
            git(src, "config", "user.email", "test@example.com")
            git(src, "add", ".")
            git(src, "commit", "-m", "installed")
            git(root, "clone", str(src), str(dest))
            _make_minimal_plugin_tree(src, "1.2.1")
            git(src, "commit", "-am", "release")
            git(src, "tag", "-a", "v1.2.1", "-m", "release")
            (src / "unreleased").write_text("main only")
            git(src, "add", ".")
            git(src, "commit", "-m", "unreleased")
            git(src, "tag", "v1.2.2")  # wrong plugin version
            updater = paper_updater.PaperUpdater(plugin_root=dest, data_dir=root / "data")
            result = updater._apply_git_update("1.2.1", paper_updater.detect_install_info(dest), auto_pip=False)
            self.assertEqual(result["new_version"], "1.2.1")
            self.assertEqual(git(dest, "branch", "--show-current"), "main")
            self.assertEqual(git(dest, "rev-parse", "HEAD"), git(src, "rev-parse", "v1.2.1^{}"))
            with self.assertRaisesRegex(RuntimeError, "版本不一致"):
                updater._apply_git_update("1.2.2", paper_updater.detect_install_info(dest), auto_pip=False)
            self.assertFalse((dest / "unreleased").exists())

    def test_semver_comparison_and_validation(self) -> None:
        self.assertTrue(paper_updater.is_newer_version("1.0.0", "0.9.2"))
        self.assertTrue(paper_updater.is_newer_version("1.0.0", "1.0.0-beta.2"))
        self.assertTrue(paper_updater.is_newer_version("1.0.0-beta.2", "1.0.0-beta.1"))
        self.assertTrue(paper_updater.is_newer_version("1.0.1", "1.0.0"))
        self.assertFalse(paper_updater.is_newer_version("1.0.0", "1.0.0"))
        self.assertFalse(paper_updater.is_newer_version("0.9.2", "1.0.0"))
        self.assertFalse(paper_updater.is_newer_version("not-a-version", "1.0.0"))

    def test_url_allowlist_and_mirror_security(self) -> None:
        self.assertTrue(paper_updater.is_allowed_download_url(
            "https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/manifest.json"
        ))
        self.assertTrue(paper_updater.is_allowed_download_url(
            "https://objects.githubusercontent.com/github-production-release-asset/12345"
        ))
        self.assertFalse(paper_updater.is_allowed_download_url(
            "http://github.com/JiangtaoDing/chengmen-paper-viewer/releases/latest/download/manifest.json"
        ))
        self.assertFalse(paper_updater.is_allowed_download_url("https://evil.example.com/payload.zip"))
        with self.assertRaises(ValueError):
            paper_updater.normalize_mirror_prefix("http://insecure.mirror.example/")
        self.assertEqual(
            paper_updater.normalize_mirror_prefix("https://ghfast.top"),
            "https://ghfast.top/",
        )

    def test_zip_slip_and_symlink_and_syntax_preflight_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Zip-Slip path traversal must be rejected
            bad_slip = root / "slip.zip"
            with zipfile.ZipFile(bad_slip, "w") as zf:
                zf.writestr("../escape.py", "print('pwned')\n")
            with self.assertRaises(ValueError):
                paper_updater._safe_extract_zip(bad_slip, root / "out1")

            # 2. Symlink entry inside zip must be rejected
            bad_sym = root / "sym.zip"
            with zipfile.ZipFile(bad_sym, "w") as zf:
                zi = zipfile.ZipInfo("link.py")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "/etc/passwd")
            with self.assertRaises(ValueError):
                paper_updater._safe_extract_zip(bad_sym, root / "out2")

            # 3. Broken Python syntax must fail py_compile preflight
            bad_src = root / "bad_pkg"
            _make_minimal_plugin_tree(bad_src, "1.1.0")
            (bad_src / "paper_viewer.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                paper_updater._preflight_validate_unpacked(bad_src, "1.1.0")

    def test_dev_protection_blocks_dirty_git_and_lock_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plugin"
            _make_minimal_plugin_tree(plug, "1.0.0")

            # .chengmen_dev_lock guard
            (plug / ".chengmen_dev_lock").write_text("dev\n", encoding="utf-8")
            info = paper_updater.detect_install_info(plug)
            self.assertTrue(info["dev_protected"])
            self.assertFalse(info["can_auto_apply"])

            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=root / "data")
            res = upd.apply_update()
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("dev_protected"))

            # Clean real git repo vs dirty git repo
            if shutil.which("git"):
                (plug / ".chengmen_dev_lock").unlink()
                subprocess.run(["git", "init"], cwd=str(plug), check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(plug), check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(plug), check=True, capture_output=True)
                subprocess.run(["git", "add", "."], cwd=str(plug), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=str(plug), check=True, capture_output=True)

                clean_info = paper_updater.detect_install_info(plug)
                self.assertEqual(clean_info["mode"], "git")
                self.assertFalse(clean_info["git_dirty"])
                self.assertFalse(clean_info["dev_protected"])

                (plug / "paper_viewer.py").write_text("# dirty local edit\n", encoding="utf-8")
                dirty_info = paper_updater.detect_install_info(plug)
                self.assertTrue(dirty_info["git_dirty"])
                self.assertTrue(dirty_info["dev_protected"])

    def test_end_to_end_release_build_check_apply_rollback_and_midswap_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install_dir = root / "installed_plugin"
            data_dir = root / "plugin_data"
            src_v110 = root / "src_v110"
            dist_v110 = root / "dist_v110"

            # Seed installed v1.0.0 with a managed obsolete file AND a user custom file
            _make_minimal_plugin_tree(
                install_dir,
                "1.0.0",
                extra_files={
                    "old_obsolete.py": "OLD = 1\n",
                    "my_user_notes.txt": "KEEP_ME_FOREVER\n",
                },
            )
            (install_dir / "release_files.json").write_text(
                json.dumps({
                    "version": "1.0.0",
                    "files": [
                        {"path": "plugin.json"},
                        {"path": "mcp_server.py"},
                        {"path": "paper_viewer.py"},
                        {"path": "paper_lock.py"},
                        {"path": "paper_updater.py"},
                        {"path": "requirements.txt"},
                        {"path": "sidecars/paper_viewer/server.mjs"},
                        {"path": "sidecars/paper_viewer/sidecar.json"},
                        {"path": "old_obsolete.py"},
                    ],
                }),
                encoding="utf-8",
            )

            # Build v1.1.0 release artifact using real scripts/build_release.py
            _make_minimal_plugin_tree(
                src_v110,
                "1.1.0",
                extra_files={"rules/AGENTS.md": "# v1.1.0 rules\n"},
                server_mjs_extra="export const V110_READY = true;",
            )

            # Start local HTTP server serving dist_v110
            dist_v110.mkdir(parents=True, exist_ok=True)
            handler = functools.partial(_QuietStaticHandler, directory=str(dist_v110))
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()

            try:
                base_url = f"http://127.0.0.1:{port}"
                built = build_release.build_release(
                    repo_root=src_v110,
                    out_dir=dist_v110,
                    tag="v1.1.0",
                    notes_zh="1. 新增测试特性\n2. 修复热重载",
                    download_base_url=base_url,
                )
                self.assertTrue(built["ok"])
                self.assertTrue((dist_v110 / "manifest.json").is_file())
                self.assertTrue((dist_v110 / "SHA256SUMS.txt").is_file())

                with mock.patch.dict(os.environ, {"CHENGMEN_UPDATE_ALLOW_LOCALHOST": "1"}):
                    upd = paper_updater.PaperUpdater(
                        plugin_root=install_dir,
                        data_dir=data_dir,
                        manifest_url=f"{base_url}/manifest.json",
                    )

                    # 1. Check detects 1.0.0 -> 1.1.0
                    chk = upd.check_for_updates(force=True)
                    self.assertTrue(chk["ok"])
                    self.assertTrue(chk["update_available"])
                    self.assertEqual(chk["current_version"], "1.0.0")
                    self.assertEqual(chk["latest_version"], "1.1.0")
                    self.assertFalse(chk["should_auto_apply"])  # default policy is 'notify'

                    # 2. Second non-force check hits 6h cache
                    chk_cached = upd.check_for_updates(force=False)
                    self.assertTrue(chk_cached["cached"])

                    # 3. Switching policy to 'auto' enables should_auto_apply; skipping disables it
                    st_auto = upd.set_config(policy="auto")
                    self.assertTrue(st_auto["should_auto_apply"])
                    st_skip = upd.set_config(skipped_version="1.1.0")
                    self.assertTrue(st_skip["is_skipped"])
                    self.assertFalse(st_skip["should_auto_apply"])
                    upd.set_config(skipped_version="")

                    # 4. SHA-256 tamper detection: corrupt zip temporarily -> apply MUST fail without mutating install_dir
                    zip_file = Path(built["zip_path"])
                    orig_zip_bytes = zip_file.read_bytes()
                    zip_file.write_bytes(orig_zip_bytes + b"TAMPERED")
                    bad_apply = upd.apply_update()
                    self.assertFalse(bad_apply["ok"])
                    self.assertIn("SHA-256", bad_apply["error"])
                    self.assertEqual(paper_updater.get_local_version(install_dir), "1.0.0")
                    zip_file.write_bytes(orig_zip_bytes)

                    # 5. Mid-swap failure automatic rollback test
                    real_atomic = paper_updater._atomic_write_bytes
                    call_counter = {"n": 0}

                    def flaky_write(dst: Path, data: bytes) -> None:
                        if dst.resolve().is_relative_to(install_dir.resolve()):
                            call_counter["n"] += 1
                            if call_counter["n"] == 3:
                                raise PermissionError("Simulated AV file lock")
                        real_atomic(dst, data)

                    with mock.patch.object(paper_updater, "_atomic_write_bytes", side_effect=flaky_write):
                        fail_swap = upd.apply_update()
                    self.assertFalse(fail_swap["ok"])
                    self.assertTrue(fail_swap.get("rolled_back"))
                    self.assertEqual(paper_updater.get_local_version(install_dir), "1.0.0")
                    self.assertTrue((install_dir / "old_obsolete.py").is_file())
                    self.assertEqual((install_dir / "my_user_notes.txt").read_text(encoding="utf-8"), "KEEP_ME_FOREVER\n")

                    # 6. Clean apply succeeds, cleans obsolete file, preserves user file, flags server_mjs_changed
                    ok_apply = upd.apply_update()
                    self.assertTrue(ok_apply["ok"], ok_apply)
                    self.assertEqual(ok_apply["previous_version"], "1.0.0")
                    self.assertEqual(ok_apply["new_version"], "1.1.0")
                    self.assertTrue(ok_apply["server_mjs_changed"])
                    self.assertTrue(ok_apply["requires_host_reload"])
                    self.assertEqual(paper_updater.get_local_version(install_dir), "1.1.0")
                    self.assertFalse((install_dir / "old_obsolete.py").exists())
                    self.assertTrue((install_dir / "rules" / "AGENTS.md").is_file())
                    self.assertEqual((install_dir / "my_user_notes.txt").read_text(encoding="utf-8"), "KEEP_ME_FOREVER\n")
                    self.assertTrue((install_dir / ".chengmen_install.json").is_file())

                    # 7. One-click rollback restores 1.0.0 cleanly and removes v1.1.0-only files
                    rb = upd.rollback_update()
                    self.assertTrue(rb["ok"], rb)
                    self.assertEqual(rb["previous_version"], "1.1.0")
                    self.assertEqual(rb["new_version"], "1.0.0")
                    self.assertEqual(paper_updater.get_local_version(install_dir), "1.0.0")
                    self.assertTrue((install_dir / "old_obsolete.py").is_file())
                    self.assertFalse((install_dir / "rules" / "AGENTS.md").exists())
                    self.assertEqual((install_dir / "my_user_notes.txt").read_text(encoding="utf-8"), "KEEP_ME_FOREVER\n")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_mcp_tool_and_real_repo_release_package_and_frontend_syntax(self) -> None:
        # 1. MCP app_updater tool works end-to-end
        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.ChengmenMcpServer(Path(td) / "data", host_mode="app")
            r_st = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "app_updater", "arguments": {"action": "status"}},
            })
            assert r_st is not None
            self.assertFalse(r_st["result"]["isError"])
            sc = r_st["result"]["structuredContent"]
            self.assertEqual(sc["current_version"], paper_updater.get_local_version(REPO_ROOT))
            self.assertEqual(sc["policy"], "notify")

            r_cfg = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "app_updater", "arguments": {"action": "set_config", "policy": "auto", "mirror_url": "https://ghfast.top"}},
            })
            assert r_cfg is not None
            sc2 = r_cfg["result"]["structuredContent"]
            self.assertEqual(sc2["policy"], "auto")
            self.assertEqual(sc2["mirror_url"], "https://ghfast.top/")

            # 2. Real repository packs cleanly with scripts/build_release.py
            dist_dir = Path(td) / "dist"
            built = build_release.build_release(repo_root=REPO_ROOT, out_dir=dist_dir)
            self.assertTrue(built["ok"])
            self.assertEqual(built["version"], paper_updater.get_local_version(REPO_ROOT))
            zpath = Path(built["zip_path"])
            self.assertEqual(paper_updater.sha256_file(zpath), built["manifest"]["asset"]["sha256"])
            unpacked = paper_updater._safe_extract_zip(zpath, Path(td) / "unpacked")
            rels = paper_updater._preflight_validate_unpacked(unpacked, built["version"])
            self.assertIn("paper_updater.py", rels)
            self.assertIn("venue_refs.py", rels)
            self.assertIn("release_files.json", rels)
            self.assertFalse(any(r.startswith("mcp_app/") for r in rels))

        # 3. Frontend HTML markers + zero .innerHTML after Phase 3 + Node syntax check
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="updMenuBtn"',
            'id="updPopover"',
            'id="updApplyBtn"',
            'id="updRollbackBtn"',
            'id="updPolicySelect"',
            "function isEditorIdleForAutoUpdate(",
            "async function triggerPostUpdateReload(",
            "/_chengmen_restart",
            "info.instanceId === oldInstanceId",
            "if (!window.__CHENGMEN_RPC_TOKEN__)",
        ):
            self.assertIn(marker, html)
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        # Sidecar server.mjs includes instanceId & forced stale worker recycle
        srv_mjs_src = (REPO_ROOT / "sidecars" / "paper_viewer" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn("INSTANCE_ID", srv_mjs_src)
        self.assertIn("workerNeedsRestart", srv_mjs_src)
        self.assertIn("forceIfStale: true", srv_mjs_src)

        node_bin = shutil.which("node")
        if node_bin:
            chk_srv = subprocess.run(
                [node_bin, "--check", str(REPO_ROOT / "sidecars" / "paper_viewer" / "server.mjs")],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(chk_srv.returncode, 0, f"sidecar server.mjs syntax error:\n{chk_srv.stderr}")

    def test_v101_bugfix_regressions(self) -> None:
        # 1. P0 regression: install.ps1 & install.sh MUST have zero UTF-8 BOM and be pure ASCII
        #    so `irm ... | iex` in Windows PowerShell 5.1 and `curl ... | bash` never break.
        for name in ("install.ps1", "install.sh"):
            raw_bytes = (REPO_ROOT / name).read_bytes()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), f"{name} must not have a UTF-8 BOM")
            self.assertTrue(all(b < 128 for b in raw_bytes), f"{name} must remain pure ASCII")

        if os.name == "nt" and shutil.which("powershell"):
            ps_check = (
                "$raw = [System.IO.File]::ReadAllText((Resolve-Path 'install.ps1'), [System.Text.Encoding]::ASCII); "
                "$toks = $null; $errs = $null; "
                "[void][System.Management.Automation.Language.Parser]::ParseInput($raw, [ref]$toks, [ref]$errs); "
                "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
            )
            p = subprocess.run(["powershell", "-NoProfile", "-Command", ps_check], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=15)
            self.assertEqual(p.returncode, 0, f"install.ps1 ParseInput failed:\n{p.stdout}\n{p.stderr}")

        # 2. Standalone --port 0 restart argument rewriting
        self.assertEqual(
            paper_viewer._rewrite_restart_args(["--pdf", "main.pdf", "--port", "0"], 54321),
            ["--pdf", "main.pdf", "--port", "54321"],
        )
        self.assertEqual(
            paper_viewer._rewrite_restart_args(["--pdf", "main.pdf", "--port=0"], 54321),
            ["--pdf", "main.pdf", "--port=54321"],
        )
        self.assertEqual(
            paper_viewer._rewrite_restart_args(["--pdf", "main.pdf"], 8788),
            ["--pdf", "main.pdf", "--port", "8788"],
        )

        # 3. Channel switch clears stale cached manifest; offline failure cooldown throttles auto-retries;
        #    backup pruning keeps rollbackable backup_meta.json dirs separate from legacy pre_install dirs.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plug"
            data = root / "data"
            _make_minimal_plugin_tree(plug, "1.0.0")
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=data, manifest_url="https://127.0.0.1:1/bad.json")

            st = upd.load_state()
            st["latest_manifest"] = {"version": "1.0.9"}
            upd.save_state(st)
            st_beta = upd.set_config(channel="beta")
            self.assertIsNone(st_beta["manifest"])
            self.assertEqual(st_beta["latest_version"], "")

            # Failure cooldown test
            with mock.patch.object(paper_updater, "_fetch_bytes", side_effect=OSError("offline")):
                r_fail = upd.check_for_updates(force=True)
                self.assertFalse(r_fail["ok"])
                r_cool = upd.check_for_updates(force=False)
                self.assertTrue(r_cool.get("cooldown"))
                self.assertTrue(r_cool.get("cached"))

            # Beta channel API fallback test
            fake_beta_manifest = {
                "schema_version": 1,
                "plugin": "chengmen-paper-viewer",
                "version": "1.1.0-beta.1",
                "channel": "beta",
                "asset": {
                    "name": "chengmen-paper-viewer-v1.1.0-beta.1.zip",
                    "url": "https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.0-beta.1/chengmen-paper-viewer-v1.1.0-beta.1.zip",
                    "sha256": "a" * 64,
                    "size": 1234,
                },
            }
            fake_releases_api = [
                {
                    "tag_name": "v1.1.0-beta.1",
                    "prerelease": True,
                    "draft": False,
                    "assets": [
                        {
                            "name": "manifest.json",
                            "browser_download_url": "https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.0-beta.1/manifest.json",
                        }
                    ],
                }
            ]

            def fake_fetch(url: str, **_kw) -> bytes:
                if "/releases/download/beta/manifest.json" in url:
                    raise OSError("404 Not Found")
                if "api.github.com/repos/" in url:
                    return json.dumps(fake_releases_api).encode("utf-8")
                if "/v1.1.0-beta.1/manifest.json" in url:
                    return json.dumps(fake_beta_manifest).encode("utf-8")
                raise OSError(f"unexpected url: {url}")

            upd_beta = paper_updater.PaperUpdater(plugin_root=plug, data_dir=data)
            upd_beta.set_config(channel="beta")
            with mock.patch.object(paper_updater, "_fetch_bytes", side_effect=fake_fetch):
                r_beta = upd_beta.check_for_updates(force=True)
            self.assertTrue(r_beta["ok"])
            self.assertEqual(r_beta["latest_version"], "1.1.0-beta.1")
            self.assertTrue(r_beta["update_available"])

            # Legacy pre_install dirs MUST NOT crowd out valid backup_meta.json rollback backups
            for name in ("z_pre_install_1", "z_pre_install_2", "z_pre_install_3"):
                (upd.backups_dir / name).mkdir(parents=True, exist_ok=True)
            for idx, vname in enumerate(("v0.9.0_20260101", "v1.0.0_20260102")):
                d = upd.backups_dir / vname
                d.mkdir(parents=True, exist_ok=True)
                (d / "backup_meta.json").write_text(
                    json.dumps({"backup_id": vname, "from_version": f"1.0.{idx}", "backed_up_files": []}),
                    encoding="utf-8",
                )
            upd._prune_old_backups()
            self.assertEqual(len(upd.list_backups()), 2)

        # 4. Pure version-bump + .py change must NOT trigger requires_host_reload; structural change MUST
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plug"
            _make_minimal_plugin_tree(plug, "1.0.0")
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=root / "data")
            h1 = upd._snapshot_host_config_hashes()
            (plug / "plugin.json").write_text(json.dumps({"name": "chengmen-paper-viewer", "version": "1.0.1"}), encoding="utf-8")
            h2 = upd._snapshot_host_config_hashes()
            self.assertEqual(h1, h2, "Pure version bump must not trigger host reload")
            (plug / "hooks.json").write_text('{"x": 1}', encoding="utf-8")
            h3 = upd._snapshot_host_config_hashes()
            self.assertNotEqual(h2, h3, "Changing hooks.json must trigger host reload")

    def test_v103_crlf_normalization_http_update_routes_and_ps1_upgrade_no_nesting(self) -> None:
        # 1. CRLF vs LF text files must NOT falsely trigger pip_required / requires_host_reload / server_mjs_changed
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_lf = root / "req_lf.txt"
            f_crlf = root / "req_crlf.txt"
            f_lf.write_bytes(b"pymupdf>=1.24.0,<2.0\n# comment\n")
            f_crlf.write_bytes(b"pymupdf>=1.24.0,<2.0\r\n# comment\r\n")
            self.assertEqual(
                paper_updater.sha256_text_normalized(f_lf),
                paper_updater.sha256_text_normalized(f_crlf),
            )
            plug = root / "plug"
            _make_minimal_plugin_tree(plug, "1.0.2")
            (plug / "rules").mkdir(parents=True, exist_ok=True)
            (plug / "rules" / "AGENTS.md").write_bytes(b"line1\r\nline2\r\n")
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=root / "data")
            h_crlf = upd._snapshot_host_config_hashes()
            (plug / "rules" / "AGENTS.md").write_bytes(b"line1\nline2\n")
            h_lf = upd._snapshot_host_config_hashes()
            self.assertEqual(h_crlf, h_lf, "CRLF vs LF in rules/AGENTS.md must not trigger requires_host_reload")

        # 2. Standalone HTTP ViewerHandler.do_POST must allow /api/update and /api/restart (not 404!)
        pv_src = (REPO_ROOT / "paper_viewer.py").read_text(encoding="utf-8")
        m_post = pv_src.find("def do_POST(self):")
        self.assertGreater(m_post, 0)
        allow_snip = pv_src[m_post:m_post + 450]
        self.assertIn('"/api/update"', allow_snip)
        self.assertIn('"/api/restart"', allow_snip)

        # 3. Real Windows PowerShell 5.1 install.ps1 upgrade over an existing directory must overwrite
        #    subdirectories cleanly without creating nested sidecars/sidecars folders!
        if os.name == "nt" and shutil.which("powershell"):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                install_dir = root / "existing_plugin"
                src_v110 = root / "src_v110"
                dist_dir = root / "dist"
                _make_minimal_plugin_tree(install_dir, "1.0.0", server_mjs_extra="// OLD_SERVER_V100")
                _make_minimal_plugin_tree(src_v110, "1.1.0", server_mjs_extra="// NEW_SERVER_V110")

                dist_dir.mkdir(parents=True, exist_ok=True)
                handler = functools.partial(_QuietStaticHandler, directory=str(dist_dir))
                httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
                port = httpd.server_address[1]
                t = threading.Thread(target=httpd.serve_forever, daemon=True)
                t.start()
                try:
                    base_url = f"http://127.0.0.1:{port}"
                    build_release.build_release(
                        repo_root=src_v110,
                        out_dir=dist_dir,
                        tag="v1.1.0",
                        download_base_url=base_url,
                    )
                    # Copy install.ps1 and point ManifestUrl to local HTTP test server
                    test_ps1 = root / "install_test.ps1"
                    ps1_txt = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
                    ps1_txt = ps1_txt.replace(
                        'https://github.com/$Repo/releases/latest/download/manifest.json',
                        f'{base_url}/manifest.json',
                    )
                    test_ps1.write_text(ps1_txt, encoding="ascii")
                    proc = subprocess.run(
                        [
                            "powershell",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(test_ps1),
                            "-InstallDir",
                            str(install_dir),
                            "-SkipPip",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, f"install.ps1 upgrade failed:\n{proc.stdout}\n{proc.stderr}")
                    self.assertEqual(paper_updater.get_local_version(install_dir), "1.1.0")
                    live_srv = (install_dir / "sidecars" / "paper_viewer" / "server.mjs").read_text(encoding="utf-8")
                    self.assertIn("NEW_SERVER_V110", live_srv, "Subdirectory server.mjs was NOT updated!")
                    self.assertFalse(
                        (install_dir / "sidecars" / "sidecars").exists(),
                        "install.ps1 created nested sidecars/sidecars directory!",
                    )
                finally:
                    httpd.shutdown()
                    httpd.server_close()

    def test_v107_fast_mirror_fallback_and_collab_server_changed_flag(self) -> None:
        """Regression test for v1.0.7:
        1. Per-candidate download timeout caps direct GitHub to <=18s when mirrors exist so blackholed
           networks fail over rapidly instead of stalling 60s.
        2. apply_update accurately reports collab_server_changed=True when collab_server/*.mjs changes
           and False when unchanged.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install_dir = root / "installed"
            data_dir = root / "data"
            src_v110 = root / "src_v110"
            dist_dir = root / "dist"
            _make_minimal_plugin_tree(
                install_dir,
                "1.0.6",
                extra_files={"collab_server/server.mjs": "// collab v1.0.6\n"},
            )
            _make_minimal_plugin_tree(
                src_v110,
                "1.1.0",
                extra_files={"collab_server/server.mjs": "// collab v1.1.0 updated\n"},
            )

            build_release.build_release(
                repo_root=src_v110,
                out_dir=dist_dir,
                tag="v1.1.0",
                download_base_url="https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.0",
            )
            manifest = json.loads((dist_dir / "manifest.json").read_text(encoding="utf-8"))
            zip_bytes = (dist_dir / manifest["asset"]["name"]).read_bytes()
            zip_sha = manifest["asset"]["sha256"]

            upd = paper_updater.PaperUpdater(plugin_root=install_dir, data_dir=data_dir)
            st = upd.load_state()
            st["latest_manifest"] = manifest
            upd.save_state(st)

            observed_timeouts: list[tuple[str, float]] = []

            def fake_download(url: str, dst: Path, *, timeout: float = 60.0, **_kw: object) -> tuple[int, str]:
                observed_timeouts.append((url, timeout))
                if url.startswith("https://github.com/"):
                    raise TimeoutError("simulated GitHub direct timeout")
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(zip_bytes)
                return len(zip_bytes), zip_sha

            with mock.patch.object(paper_updater, "_download_to_file", side_effect=fake_download):
                res = upd.apply_update(timeout=60.0)

            self.assertTrue(res["ok"], f"apply_update failed: {res}")
            self.assertEqual(res["new_version"], "1.1.0")
            self.assertTrue(res["collab_server_changed"], "Expected collab_server_changed=True when server.mjs changed")
            self.assertGreaterEqual(len(observed_timeouts), 2)
            # Direct GitHub attempt must be capped at <= 18s (not 60s), mirror at <= 25s
            self.assertLessEqual(observed_timeouts[0][1], 18.0)
            self.assertLessEqual(observed_timeouts[1][1], 25.0)
            self.assertIn("ghfast.top", observed_timeouts[1][0])

            # Rollback should also detect collab_server_changed=True when reverting server.mjs
            rb = upd.rollback_update()
            self.assertTrue(rb["ok"])
            self.assertTrue(rb["collab_server_changed"])

    def test_stale_ui_version_and_hash_detection(self) -> None:
        # 1. Exact parity between paper_viewer load-time metadata and paper_updater on-disk status
        local_ver = paper_updater.get_local_version(REPO_ROOT)
        local_hash = paper_updater.get_local_ui_hash(REPO_ROOT)
        self.assertEqual(paper_viewer._VIEWER_UI_VERSION, local_ver)
        self.assertEqual(paper_viewer._VIEWER_UI_HASH, local_hash)
        self.assertEqual(len(local_hash), 12)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in local_hash))

        # 2. get_local_ui_hash normalizes CRLF vs LF and updates immediately on disk content changes
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plug"
            data = root / "data"
            _make_minimal_plugin_tree(plug, "1.0.9")
            (plug / "paper_viewer.py").write_bytes(b"print('hello')\r\n")
            h_crlf = paper_updater.get_local_ui_hash(plug)
            (plug / "paper_viewer.py").write_bytes(b"print('hello')\n")
            h_lf = paper_updater.get_local_ui_hash(plug)
            self.assertEqual(h_crlf, h_lf)
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=data)
            st1 = upd.get_status()
            self.assertEqual(st1["disk_ui_hash"], h_lf)
            (plug / "paper_viewer.py").write_bytes(b"print('updated')\n")
            st2 = upd.get_status()
            self.assertNotEqual(st2["disk_ui_hash"], h_lf)

        # 3. Rendered HTML embeds VIEWER_UI_VERSION / VIEWER_UI_HASH and stale-UI controls
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        self.assertIn(f'const VIEWER_UI_VERSION = "{local_ver}";', html)
        self.assertIn(f'const VIEWER_UI_HASH = "{local_hash}";', html)
        for marker in (
            'id="updReloadUiBtn"',
            ".upd-btn.stale-ui",
            "function computeUiStaleState(",
            "pendingReloadConfirm",
            "visibilitychange",
        ):
            self.assertIn(marker, html)
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        # 4. Sidecar server.mjs uses composite mtime+size+version fingerprint + viewer content hash
        #    with !== so pinned zip timestamps (2026-01-01) from install.ps1 never cause a reload loop
        srv_mjs = (REPO_ROOT / "sidecars" / "paper_viewer" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn("PAPER_UPDATER_PY, PLUGIN_JSON, SIDECAR_BRIDGE_JS", srv_mjs)
        self.assertIn("getWorkerCodeFingerprint", srv_mjs)
        self.assertIn("getViewerContentHash", srv_mjs)
        self.assertIn("curFp !== pyProcCodeFingerprint", srv_mjs)

        # 5. Real Node.js behavioral test of computeUiStaleState & renderUpdaterUi across all states
        node_bin = shutil.which("node")
        if node_bin:
            start_idx = html.index("function computeUiStaleState(")
            end_idx = html.index("async function runUpdaterApply(")
            js_snippet = html[start_idx:end_idx]
            harness = f"""
function makeEl() {{
  const classes = new Set();
  return {{
    textContent: '',
    title: '',
    value: '',
    disabled: false,
    style: {{}},
    classList: {{
      add(c) {{ classes.add(c); }},
      remove(c) {{ classes.delete(c); }},
      toggle(c, force) {{
        if (force === undefined) {{ if (classes.has(c)) classes.delete(c); else classes.add(c); return classes.has(c); }}
        if (force) classes.add(c); else classes.delete(c);
        return Boolean(force);
      }},
      contains(c) {{ return classes.has(c); }},
    }},
  }};
}}
function runCase(pageVer, pageHash, rpcToken, data, isMcpApp = true, stateOverrides = {{}}) {{
  const updMenuBtn = makeEl(), updBtnLabel = makeEl(), updVersionTitle = makeEl(),
        updInstallBadge = makeEl(), updStatusLine = makeEl(), updHostNoticeBox = makeEl(),
        updHostNoticeText = makeEl(), updNotesBox = makeEl(), updReloadUiBtn = makeEl(),
        updApplyBtn = makeEl(), updCheckBtn = makeEl(), updSkipBtn = makeEl(),
        updRollbackBtn = makeEl(), updPolicySelect = makeEl(), updChannelSelect = makeEl(),
        updMirrorInput = makeEl(), updMetaFooter = makeEl();
  const updaterUiState = Object.assign({{
    data: null, busy: false, hostNoticeToasted: false, lastActionError: '',
    pendingApplyConfirm: false, pendingRollbackConfirm: false,
    pendingReloadConfirm: false, pendingReloadWarnText: '',
  }}, stateOverrides || {{}});
  const window = {{ __CHENGMEN_RPC_TOKEN__: rpcToken }};
  const document = {{ activeElement: null }};
  const showToast = () => {{}};
  const IS_MCP_APP = isMcpApp;
  const VIEWER_UI_VERSION = pageVer;
  const VIEWER_UI_HASH = pageHash;
  {js_snippet}
  renderUpdaterUi(data);
  return {{
    label: updBtnLabel.textContent,
    btnTitle: updMenuBtn.title,
    title: updVersionTitle.textContent,
    status: updStatusLine.textContent,
    staleClass: updMenuBtn.classList.contains('stale-ui'),
    hasUpdClass: updMenuBtn.classList.contains('has-update'),
    reloadDisp: updReloadUiBtn.style.display,
    reloadText: updReloadUiBtn.textContent,
    applyDisp: updApplyBtn.style.display,
  }};
}}
const out = {{
  fresh: runCase('1.0.9', 'aaaaaaaaaaaa', 'tok', {{ current_version: '1.0.9', disk_ui_hash: 'aaaaaaaaaaaa', update_available: false }}),
  staleVerSidecar: runCase('1.0.8', 'aaaaaaaaaaaa', 'tok', {{ current_version: '1.0.9', disk_ui_hash: 'bbbbbbbbbbbb', update_available: false }}),
  staleVerPureMcp: runCase('1.0.8', 'aaaaaaaaaaaa', '', {{ current_version: '1.0.9', disk_ui_hash: 'bbbbbbbbbbbb', update_available: false }}),
  staleHashSameVer: runCase('1.0.9', 'aaaaaaaaaaaa', 'tok', {{ current_version: '1.0.9', disk_ui_hash: 'bbbbbbbbbbbb', update_available: false }}),
  staleHttp: runCase('1.0.8', 'aaaaaaaaaaaa', '', {{ current_version: '1.0.9', disk_ui_hash: 'bbbbbbbbbbbb', update_available: false }}, false),
  standaloneNoManifest: runCase('', 'aaaaaaaaaaaa', '', {{ current_version: '0.0.0', disk_ui_hash: 'bbbbbbbbbbbb', update_available: false }}, false),
  staleAndOnline: runCase('1.0.8', 'aaaaaaaaaaaa', 'tok', {{ current_version: '1.0.9', disk_ui_hash: 'bbbbbbbbbbbb', update_available: true, latest_version: '1.0.10', manifest: {{ notes_zh: 'Release notes' }} }}),
  pendingReload: runCase('1.0.8', 'aaaaaaaaaaaa', 'tok', {{ current_version: '1.0.9', disk_ui_hash: 'bbbbbbbbbbbb', update_available: false }}, true, {{ pendingReloadConfirm: true, pendingReloadWarnText: '⚠ 检测到有未保存的 LaTeX 修改，请在 8 秒内再次点击确认刷新。' }}),
  onlineUpdate: runCase('1.0.9', 'aaaaaaaaaaaa', 'tok', {{ current_version: '1.0.9', disk_ui_hash: 'aaaaaaaaaaaa', update_available: true, latest_version: '1.0.10' }}),
  emptyFallback: runCase('1.0.9', 'aaaaaaaaaaaa', 'tok', {{}}),
}};
console.log(JSON.stringify(out));
"""
            proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"Node test failed:\n{proc.stderr}")
            res = json.loads(proc.stdout)

            self.assertEqual(res["fresh"]["label"], "v1.0.9")
            self.assertFalse(res["fresh"]["staleClass"])
            self.assertEqual(res["fresh"]["reloadDisp"], "none")

            self.assertEqual(res["staleVerSidecar"]["label"], "↻ 刷新 v1.0.9")
            self.assertEqual(res["staleVerSidecar"]["title"], "页面 v1.0.8 → 已装 v1.0.9")
            self.assertTrue(res["staleVerSidecar"]["staleClass"])
            self.assertFalse(res["staleVerSidecar"]["hasUpdClass"])
            self.assertEqual(res["staleVerSidecar"]["reloadDisp"], "inline-flex")
            self.assertEqual(res["staleVerSidecar"]["reloadText"], "🔄 刷新至 v1.0.9")
            self.assertIn("「🔄 刷新至 v1.0.9」", res["staleVerSidecar"]["status"])

            self.assertEqual(res["staleVerPureMcp"]["label"], "⚠ 旧版 v1.0.8")
            self.assertTrue(res["staleVerPureMcp"]["staleClass"])
            self.assertEqual(res["staleVerPureMcp"]["reloadDisp"], "none")
            self.assertIn("关闭此旧标签", res["staleVerPureMcp"]["status"])
            self.assertIn("关闭此旧标签", res["staleVerPureMcp"]["btnTitle"])

            self.assertEqual(res["staleHashSameVer"]["label"], "↻ 刷新页面")
            self.assertTrue(res["staleHashSameVer"]["staleClass"])
            self.assertEqual(res["staleHashSameVer"]["reloadDisp"], "inline-flex")
            self.assertEqual(res["staleHashSameVer"]["reloadText"], "🔄 刷新加载新版界面")

            self.assertEqual(res["staleHttp"]["label"], "↻ 刷新 v1.0.9")
            self.assertEqual(res["staleHttp"]["reloadDisp"], "inline-flex")

            self.assertEqual(res["standaloneNoManifest"]["label"], "↻ 刷新页面")
            self.assertTrue(res["standaloneNoManifest"]["staleClass"])
            self.assertEqual(res["standaloneNoManifest"]["reloadDisp"], "inline-flex")

            self.assertEqual(res["staleAndOnline"]["label"], "↻ 刷新 v1.0.9")
            self.assertTrue(res["staleAndOnline"]["staleClass"])
            self.assertFalse(res["staleAndOnline"]["hasUpdClass"])
            self.assertEqual(res["staleAndOnline"]["reloadDisp"], "inline-flex")
            self.assertEqual(res["staleAndOnline"]["applyDisp"], "inline-flex")

            self.assertEqual(res["pendingReload"]["reloadText"], "⚠ 再次点击确认刷新")
            self.assertIn("未保存的 LaTeX 修改", res["pendingReload"]["status"])

            self.assertEqual(res["onlineUpdate"]["label"], "⬆ v1.0.10")
            self.assertTrue(res["onlineUpdate"]["hasUpdClass"])
            self.assertFalse(res["onlineUpdate"]["staleClass"])
            self.assertEqual(res["onlineUpdate"]["reloadDisp"], "none")
            self.assertEqual(res["onlineUpdate"]["applyDisp"], "inline-flex")

            self.assertEqual(res["emptyFallback"]["label"], "v1.0.9")
            self.assertFalse(res["emptyFallback"]["staleClass"])

    def test_v110_codex_manifests_backup_sort_h2_host_guard_and_m8_rollback(self) -> None:
        # 1. Codex manifest (.codex-plugin/plugin.json) & .mcp.json parity with root plugin.json
        root_pj = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8-sig"))
        codex_pj_path = REPO_ROOT / ".codex-plugin" / "plugin.json"
        mcp_json_path = REPO_ROOT / ".mcp.json"
        self.assertTrue(codex_pj_path.is_file(), "Missing .codex-plugin/plugin.json")
        self.assertTrue(mcp_json_path.is_file(), "Missing .mcp.json")
        codex_pj = json.loads(codex_pj_path.read_text(encoding="utf-8-sig"))
        self.assertEqual(codex_pj["name"], "chengmen-paper-viewer")
        self.assertEqual(codex_pj["version"], root_pj["version"])
        self.assertEqual(codex_pj["skills"], "./skills/")
        self.assertEqual(codex_pj["mcpServers"], "./.mcp.json")
        mcp_cfg = json.loads(mcp_json_path.read_text(encoding="utf-8-sig"))
        self.assertIn("chengmen_panel", mcp_cfg["mcpServers"])
        args = mcp_cfg["mcpServers"]["chengmen_panel"]["args"]
        self.assertEqual(args[-1], "codex/native-sidebar/panel.py")
        self.assertTrue((REPO_ROOT / args[-1]).is_file())
        self.assertTrue((REPO_ROOT / "codex/native-sidebar/mcp_bridge.js").is_file())

        # 2. H1: list_backups() and _prune_old_backups() MUST sort by created_at timestamp, NOT lexicographical dir name
        #    ('v1.0.9_...' lexicographically > 'v1.0.10_...', so lexicographical sorting broke rollback after v1.0.10!)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plug"
            data = root / "data"
            _make_minimal_plugin_tree(plug, "1.1.0")
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=data)
            b_entries = [
                ("v1.0.8_20260101_000000", "1.0.8", "1.0.9", "2026-01-01T00:00:00Z"),
                ("v1.0.9_20260102_000000", "1.0.9", "1.0.10", "2026-01-02T00:00:00Z"),
                ("v1.0.10_20260103_000000", "1.0.10", "1.1.0", "2026-01-03T00:00:00Z"),
            ]
            for bid, fv, tv, cat in b_entries:
                bd = upd.backups_dir / bid
                (bd / "files").mkdir(parents=True, exist_ok=True)
                (bd / "backup_meta.json").write_text(
                    json.dumps({
                        "backup_id": bid,
                        "from_version": fv,
                        "to_version": tv,
                        "created_at": cat,
                        "backed_up_files": [],
                    }),
                    encoding="utf-8",
                )
            ranked = upd.list_backups()
            self.assertEqual([b["backup_id"] for b in ranked], [
                "v1.0.10_20260103_000000",
                "v1.0.9_20260102_000000",
                "v1.0.8_20260101_000000",
            ])
            upd._prune_old_backups()
            remaining = [b["backup_id"] for b in upd.list_backups()]
            self.assertEqual(remaining, ["v1.0.10_20260103_000000", "v1.0.9_20260102_000000"])

        # 3. H2: Untrusted third-party asset.url in manifest MUST be rejected (not auto-whitelisted)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plug"
            data = root / "data"
            _make_minimal_plugin_tree(plug, "1.0.9")
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=data)
            st = upd.load_state()
            st["latest_manifest"] = {
                "schema_version": 1,
                "plugin": "chengmen-paper-viewer",
                "version": "1.1.0",
                "channel": "stable",
                "asset": {
                    "name": "chengmen-paper-viewer-v1.1.0.zip",
                    "url": "https://evil.attacker.invalid/chengmen-paper-viewer-v1.1.0.zip",
                    "sha256": "b" * 64,
                    "size": 100,
                },
            }
            upd.save_state(st)
            res_evil = upd.apply_update()
            self.assertFalse(res_evil["ok"])
            self.assertIn("不受信任", res_evil["error"])

        # 4. M8: rollback_update MUST respect dev_protected and remove orphan files added in later versions
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plug = root / "plug"
            data = root / "data"
            _make_minimal_plugin_tree(plug, "1.1.0", extra_files={"extra_v110_only.txt": "orphan"})
            # Add release_files.json tracking extra_v110_only.txt
            (plug / "release_files.json").write_text(
                json.dumps({"version": "1.1.0", "files": [
                    {"path": "plugin.json", "sha256": "0" * 64},
                    {"path": "extra_v110_only.txt", "sha256": "0" * 64},
                ]}),
                encoding="utf-8",
            )
            upd = paper_updater.PaperUpdater(plugin_root=plug, data_dir=data)
            bd = upd.backups_dir / "v1.0.9_20260102_000000"
            (bd / "files").mkdir(parents=True, exist_ok=True)
            (bd / "files" / "plugin.json").write_text(
                json.dumps({"name": "chengmen-paper-viewer", "version": "1.0.9"}),
                encoding="utf-8",
            )
            (bd / "backup_meta.json").write_text(
                json.dumps({
                    "backup_id": "v1.0.9_20260102_000000",
                    "from_version": "1.0.9",
                    "to_version": "1.0.10",
                    "created_at": "2026-01-02T00:00:00Z",
                    "backed_up_files": ["plugin.json"],
                    "added_files": [],
                }),
                encoding="utf-8",
            )
            # dev_lock blocks rollback
            (plug / ".chengmen_dev_lock").write_text("1", encoding="utf-8")
            rb_blocked = upd.rollback_update()
            self.assertFalse(rb_blocked["ok"])
            self.assertTrue(rb_blocked.get("dev_protected"))
            (plug / ".chengmen_dev_lock").unlink()

            # Removing dev_lock allows rollback AND cleans up extra_v110_only.txt not present in backup
            rb_ok = upd.rollback_update()
            self.assertTrue(rb_ok["ok"], f"Rollback failed: {rb_ok}")
            self.assertEqual(paper_updater.get_local_version(plug), "1.0.9")
            self.assertFalse((plug / "extra_v110_only.txt").exists(), "Orphan managed file must be removed on rollback")

        # 5. M2: .codex-plugin/plugin.json version mismatch MUST be rejected by build_release
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            dist = root / "dist"
            _make_minimal_plugin_tree(
                src,
                "1.1.0",
                extra_files={
                    ".mcp.json": '{"mcpServers":{}}\n',
                    ".codex-plugin/plugin.json": json.dumps({"name": "chengmen-paper-viewer", "version": "1.0.9"}),
                },
            )
            with self.assertRaises(ValueError):
                build_release.build_release(repo_root=src, out_dir=dist, tag="v1.1.0")
            # Matching version succeeds and ships both .mcp.json and .codex-plugin/plugin.json
            (src / ".codex-plugin" / "plugin.json").write_text(
                json.dumps({"name": "chengmen-paper-viewer", "version": "1.1.0"}),
                encoding="utf-8",
            )
            build_release.build_release(repo_root=src, out_dir=dist, tag="v1.1.0")
            manifest = json.loads((dist / "manifest.json").read_text(encoding="utf-8"))
            with zipfile.ZipFile(dist / manifest["asset"]["name"], "r") as zf:
                names = set(zf.namelist())
                self.assertIn(".mcp.json", names)
                self.assertIn(".codex-plugin/plugin.json", names)

        # 6. Codex customized .mcp.json MUST survive in-app apply_update without losing python/cwd/--data-dir
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            installed = root / "codex_plug"
            data_dir = root / "codex_data"
            src_new = root / "src_new"
            dist_dir = root / "dist"
            custom_mcp = {
                "mcpServers": {
                    "chengmen_viewer": {
                        "command": "C:/Python311/python.exe",
                        "cwd": str(installed).replace("\\", "/"),
                        "args": [
                            "-B",
                            str(installed / "mcp_server.py").replace("\\", "/"),
                            "--data-dir",
                            str(data_dir).replace("\\", "/"),
                            "--host-mode",
                            "agent",
                        ],
                    }
                }
            }
            generic_mcp = {
                "mcpServers": {
                    "chengmen_viewer": {
                        "command": "python",
                        "args": ["-B", "mcp_server.py", "--host-mode", "agent"],
                    }
                }
            }
            _make_minimal_plugin_tree(installed, "1.1.0", extra_files={".mcp.json": json.dumps(custom_mcp, indent=2)})
            _make_minimal_plugin_tree(src_new, "1.1.1", extra_files={".mcp.json": json.dumps(generic_mcp, indent=2)})
            build_release.build_release(
                repo_root=src_new,
                out_dir=dist_dir,
                tag="v1.1.1",
                download_base_url="https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.1",
            )
            mf = json.loads((dist_dir / "manifest.json").read_text(encoding="utf-8"))
            zip_bytes = (dist_dir / mf["asset"]["name"]).read_bytes()
            zip_sha = mf["asset"]["sha256"]
            upd = paper_updater.PaperUpdater(plugin_root=installed, data_dir=data_dir)
            st = upd.load_state()
            st["latest_manifest"] = mf
            upd.save_state(st)

            def _fake_dl(_url: str, dst: Path, **_kw):
                dst.write_bytes(zip_bytes)
                return len(zip_bytes), zip_sha

            with mock.patch.object(paper_updater, "_download_to_file", side_effect=_fake_dl):
                ap = upd.apply_update()
            self.assertTrue(ap["ok"], f"apply_update failed: {ap}")
            self.assertFalse(ap["requires_host_reload"], "Preserved custom .mcp.json must not cause false host reload")
            live_mcp = json.loads((installed / ".mcp.json").read_text(encoding="utf-8-sig"))
            srv_cfg = live_mcp["mcpServers"]["chengmen_viewer"]
            self.assertEqual(srv_cfg["command"], "C:/Python311/python.exe")
            self.assertEqual(srv_cfg["cwd"], str(installed).replace("\\", "/"))
            self.assertIn("--data-dir", srv_cfg["args"])
            self.assertIn("--host-mode", srv_cfg["args"])

    def test_v111_updater_security_merge_rollback_and_installer_hardening(self) -> None:
        # 1. HIGH #7: validate_manifest enforces https://, and _build_candidate_urls validates direct asset URL
        #    BEFORE custom mirror hosts and isolates per-candidate cand_hosts
        bad_http_mf = {
            "version": "1.1.1",
            "asset": {
                "name": "chengmen-paper-viewer-v1.1.1.zip",
                "url": "http://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.1/x.zip",
                "sha256": "a" * 64,
                "size": 100,
            },
        }
        with self.assertRaises(ValueError):
            paper_updater.validate_manifest(bad_http_mf)

        with tempfile.TemporaryDirectory() as td_h7:
            p_h7 = Path(td_h7) / "plug_h7"
            d_h7 = Path(td_h7) / "data_h7"
            _make_minimal_plugin_tree(p_h7, "1.1.0")
            upd_h7 = paper_updater.PaperUpdater(plugin_root=p_h7, data_dir=d_h7)
            upd_h7.set_config(mirror_url="https://evil-mirror.example.com/")
            st_h7 = upd_h7.load_state()
            st_h7["latest_manifest"] = {
                "schema_version": 1,
                "plugin": "chengmen-paper-viewer",
                "version": "1.1.1",
                "channel": "stable",
                "asset": {
                    "name": "chengmen-paper-viewer-v1.1.1.zip",
                    "url": "https://evil-mirror.example.com/chengmen-paper-viewer-v1.1.1.zip",
                    "sha256": "a" * 64,
                    "size": 100,
                },
            }
            upd_h7.save_state(st_h7)
            res_h7 = upd_h7.apply_update()
            self.assertFalse(res_h7["ok"])
            self.assertIn("不受信任", res_h7.get("error", ""))

        cands, _ = paper_updater._build_candidate_urls(
            "https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.1/a.zip",
            mirror_prefix="https://my-mirror.example.com/",
            use_builtin_fallbacks=False,
        )
        direct_cands = [c for c in cands if not c[1]]
        mirror_cands = [c for c in cands if c[1]]
        self.assertEqual(len(direct_cands), 1)
        self.assertEqual(len(mirror_cands), 1)
        self.assertNotIn("my-mirror.example.com", direct_cands[0][2])
        self.assertIn("my-mirror.example.com", mirror_cands[0][2])

        # 2. MED #15: normalize_mirror_prefix preserves {url} placeholder template
        self.assertEqual(
            paper_updater.normalize_mirror_prefix("https://mirror.example.com/fetch?u={url}"),
            "https://mirror.example.com/fetch?u={url}",
        )

        # 3. MED #16: _merge_customized_mcp_json upgrades --host-mode agent -> auto while preserving
        #    custom python/cwd/--data-dir, and _normalize_mcp_json_for_reload_hash reflects the flag change
        old_custom = json.dumps({
            "mcpServers": {
                "chengmen_viewer": {
                    "command": "C:/CustomPy/python.exe",
                    "cwd": "C:/Users/me/.agents/plugins/chengmen-paper-viewer",
                    "args": ["-B", "mcp_server.py", "--data-dir", "C:/CustomData", "--host-mode", "agent"],
                }
            }
        }).encode("utf-8")
        new_incoming = json.dumps({
            "mcpServers": {
                "chengmen_viewer": {
                    "command": "python",
                    "args": ["-B", "mcp_server.py", "--host-mode", "auto"],
                }
            }
        }).encode("utf-8")
        merged_bytes = paper_updater._merge_customized_mcp_json(old_custom, new_incoming)
        self.assertIsNotNone(merged_bytes)
        merged_cfg = json.loads(merged_bytes.decode("utf-8"))["mcpServers"]["chengmen_viewer"]
        self.assertEqual(merged_cfg["command"], "C:/CustomPy/python.exe")
        self.assertEqual(merged_cfg["cwd"], "C:/Users/me/.agents/plugins/chengmen-paper-viewer")
        self.assertIn("--data-dir", merged_cfg["args"])
        self.assertIn("C:/CustomData", merged_cfg["args"])
        self.assertIn("auto", merged_cfg["args"])
        self.assertNotIn("agent", merged_cfg["args"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_old = root / "old.mcp.json"
            p_merged = root / "merged.mcp.json"
            p_incoming = root / "incoming.mcp.json"
            p_old.write_bytes(old_custom)
            p_merged.write_bytes(merged_bytes)
            p_incoming.write_bytes(new_incoming)
            self.assertEqual(
                paper_updater._normalize_mcp_json_for_reload_hash(p_merged),
                paper_updater._normalize_mcp_json_for_reload_hash(p_incoming),
            )
            self.assertNotEqual(
                paper_updater._normalize_mcp_json_for_reload_hash(p_old),
                paper_updater._normalize_mcp_json_for_reload_hash(p_merged),
            )

            # 4. MED #19: detect_install_info fails closed when git status fails
            git_plug = root / "git_plug"
            _make_minimal_plugin_tree(git_plug, "1.1.1")
            (git_plug / ".git").mkdir()
            with mock.patch.object(paper_updater, "_run_git", side_effect=[(0, "main", ""), (128, "", "fatal: corrupt")]):
                info = paper_updater.detect_install_info(git_plug)
            self.assertTrue(info["git_dirty"])
            self.assertTrue(info["dev_protected"])
            self.assertFalse(info["can_auto_apply"])

            # 5. MED #17: rollback_update restores backed-up files BEFORE deleting added_files
            plug_rb = root / "plug_rb"
            data_rb = root / "data_rb"
            _make_minimal_plugin_tree(plug_rb, "1.1.1")
            added_f = plug_rb / "new_only_in_111.txt"
            added_f.write_text("added", encoding="utf-8")
            upd_rb = paper_updater.PaperUpdater(plugin_root=plug_rb, data_dir=data_rb)
            bid = "v1.1.0_20260101_000000"
            bdir = upd_rb.backups_dir / bid
            (bdir / "files").mkdir(parents=True, exist_ok=True)
            (bdir / "files" / "README.md").write_text("old readme", encoding="utf-8")
            (bdir / "backup_meta.json").write_text(
                json.dumps({
                    "backup_id": bid,
                    "from_version": "1.1.0",
                    "to_version": "1.1.1",
                    "created_at": "2026-01-01T00:00:00Z",
                    "backed_up_files": ["README.md"],
                    "added_files": ["new_only_in_111.txt"],
                }),
                encoding="utf-8",
            )
            call_order: list[str] = []
            orig_write = paper_updater._atomic_write_bytes
            orig_unlink = paper_updater._unlink_with_retry
            def _track_write(dst: Path, data: bytes) -> None:
                if dst.name == "README.md":
                    call_order.append("restore")
                orig_write(dst, data)
            def _track_unlink(p: Path, *a, **kw) -> None:
                if p.name == "new_only_in_111.txt":
                    call_order.append("unlink")
                orig_unlink(p, *a, **kw)
            with mock.patch.object(paper_updater, "_atomic_write_bytes", side_effect=_track_write), \
                 mock.patch.object(paper_updater, "_unlink_with_retry", side_effect=_track_unlink):
                rb_res = upd_rb.rollback_update(bid)
            self.assertTrue(rb_res["ok"], f"Rollback failed: {rb_res}")
            self.assertEqual(call_order, ["restore", "unlink"])
            self.assertEqual((plug_rb / "README.md").read_text(encoding="utf-8"), "old readme")
            self.assertFalse(added_f.exists())

            # 6. MED #18: check_for_updates does NOT overwrite concurrent set_config edits
            upd_cfg = paper_updater.PaperUpdater(plugin_root=plug_rb, data_dir=root / "data_cfg")
            mf_stub = {
                "schema_version": 1,
                "plugin": "chengmen-paper-viewer",
                "version": "1.1.1",
                "channel": "stable",
                "asset": {
                    "name": "chengmen-paper-viewer-v1.1.1.zip",
                    "url": "https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.1/chengmen-paper-viewer-v1.1.1.zip",
                    "sha256": "b" * 64,
                    "size": 100,
                },
            }
            def _race_fetch(*_a, **_kw):
                upd_cfg.set_config(channel="beta")
                return json.dumps(mf_stub).encode("utf-8")
            with mock.patch.object(paper_updater, "_fetch_bytes", side_effect=_race_fetch):
                upd_cfg.check_for_updates(force=True)
            self.assertEqual(upd_cfg.load_state()["channel"], "beta")

        # 7. MED #22: _previous_git_tag skips prerelease tags when building a stable release
        with mock.patch.object(
            build_release.subprocess,
            "run",
            return_value=mock.Mock(returncode=0, stdout="v1.1.1\nv1.1.1-beta.1\nv1.1.0-rc.1\nv1.1.0\nv1.0.9\n"),
        ):
            self.assertEqual(build_release._previous_git_tag(REPO_ROOT, "v1.1.1"), "v1.1.0")

        # 8. HIGH #8/#9 & LOW #24: installers & dev_sync.ps1 ASCII-only, no BOM, manual redirect guards & --host-mode auto
        for rel_script in ("install.ps1", "install.sh", "scripts/dev_sync.ps1"):
            raw = (REPO_ROOT / rel_script).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{rel_script} must not have UTF-8 BOM")
            self.assertTrue(all(b < 128 for b in raw), f"{rel_script} must remain pure ASCII")
        ps1_txt = (REPO_ROOT / "install.ps1").read_text(encoding="ascii")
        sh_txt = (REPO_ROOT / "install.sh").read_text(encoding="ascii")
        sync_txt = (REPO_ROOT / "scripts/dev_sync.ps1").read_text(encoding="ascii")
        self.assertIn("Invoke-SafeDownload", ps1_txt)
        self.assertIn("AllowAutoRedirect = $false", ps1_txt)
        self.assertIn("_SafeRedirectHandler", sh_txt)
        for installer in (ps1_txt, sh_txt, sync_txt):
            self.assertIn("register_codex.py", installer)
        self.assertIn("LASTEXITCODE", sync_txt)
        self.assertIn('$LegacyDirs = @("mcp_app")', sync_txt)
        self.assertIn("LegacyMcpDist", ps1_txt)
        self.assertIn("legacy_mcp_dist", sh_txt)

    def test_v113_upgrade_prunes_legacy_mcp_app_dist_with_and_without_manifest(self) -> None:
        for with_rf in (True, False):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                installed = root / "installed"
                src_new = root / "src_new"
                dist_dir = root / "dist"
                data_dir = root / "data"

                _make_minimal_plugin_tree(
                    installed,
                    "1.1.2",
                    extra_files={"mcp_app/dist/mcp_bridge.js": "// legacy bridge\n"},
                )
                if with_rf:
                    (installed / "release_files.json").write_text(
                        json.dumps({
                            "version": "1.1.2",
                            "files": [
                                {"path": "plugin.json", "sha256": "0" * 64, "size": 10},
                                {"path": "mcp_app/dist/mcp_bridge.js", "sha256": "1" * 64, "size": 17},
                            ],
                        }),
                        encoding="utf-8",
                    )
                _make_minimal_plugin_tree(src_new, "1.1.3")
                build_release.build_release(
                    repo_root=src_new,
                    out_dir=dist_dir,
                    tag="v1.1.3",
                    download_base_url="https://github.com/JiangtaoDing/chengmen-paper-viewer/releases/download/v1.1.3",
                )
                mf = json.loads((dist_dir / "manifest.json").read_text(encoding="utf-8"))
                zip_bytes = (dist_dir / mf["asset"]["name"]).read_bytes()
                zip_sha = mf["asset"]["sha256"]

                upd = paper_updater.PaperUpdater(plugin_root=installed, data_dir=data_dir)
                st = upd.load_state()
                st["latest_manifest"] = mf
                upd.save_state(st)

                def _fake_dl(_url: str, dst: Path, **_kw):
                    dst.write_bytes(zip_bytes)
                    return len(zip_bytes), zip_sha

                with mock.patch.object(paper_updater, "_download_to_file", side_effect=_fake_dl):
                    ap = upd.apply_update()
                self.assertTrue(ap["ok"], f"apply_update failed (with_rf={with_rf}): {ap}")
                self.assertFalse((installed / "mcp_app" / "dist" / "mcp_bridge.js").exists())
                self.assertFalse((installed / "mcp_app" / "dist").exists(), f"Empty mcp_app/dist/ not pruned (with_rf={with_rf})")
                self.assertFalse((installed / "mcp_app").exists(), f"Empty mcp_app/ not pruned (with_rf={with_rf})")

                # Rollback restores legacy mcp_app/dist/mcp_bridge.js cleanly
                rb = upd.rollback_update(ap["backup_id"])
                self.assertTrue(rb["ok"], f"rollback failed (with_rf={with_rf}): {rb}")
                self.assertTrue((installed / "mcp_app" / "dist" / "mcp_bridge.js").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)

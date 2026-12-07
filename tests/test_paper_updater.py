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
            srv = mcp_server.ChengmenMcpServer(Path(td) / "data")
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
        ):
            self.assertIn(marker, html)
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        node_bin = shutil.which("node")
        if node_bin:
            chk_srv = subprocess.run(
                [node_bin, "--check", str(REPO_ROOT / "sidecars" / "paper_viewer" / "server.mjs")],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(chk_srv.returncode, 0, f"sidecar server.mjs syntax error:\n{chk_srv.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

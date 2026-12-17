"""Automated tests for Chengmen Paper Viewer MCP server & plugin bundle."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pymupdf

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
import mcp_server  # noqa: E402
import paper_lock  # noqa: E402


def _make_sample_pdf(path: Path) -> None:
    doc = pymupdf.open()
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((72, 72), "Sample Research Paper Title", fontsize=16)
    p1.insert_text((72, 110), "1. Introduction", fontsize=12)
    p1.insert_text((72, 132), "Large language models accelerate scientific research.", fontsize=10)
    p1.insert_text((72, 170), "Second paragraph describes our method in detail.", fontsize=10)
    p2 = doc.new_page(width=612, height=792)
    p2.insert_text((72, 72), "2. Experiments", fontsize=12)
    p2.insert_text((72, 96), "Empirical results confirm strong accuracy gains.", fontsize=10)
    doc.save(str(path))
    doc.close()


def _make_sample_paper(root: Path, *, use_paper_viewer_dir: bool = False) -> tuple[Path, Path, Path]:
    pdf = root / "demo.pdf"
    tex = root / "demo.tex"
    _make_sample_pdf(pdf)
    tex.write_text(
        "\\documentclass{article}\n"
        "\\title{Sample Research Paper Title}\n"
        "\\begin{document}\n"
        "\\maketitle\n"
        "\\section{Introduction}\n"
        "Large language models accelerate scientific research.\n\n"
        "Second paragraph describes our method in detail.\n\n"
        "\\section{Experiments}\n"
        "Empirical results confirm strong accuracy gains.\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    zh_dir = (root / ".paper_viewer") if use_paper_viewer_dir else root
    zh_dir.mkdir(parents=True, exist_ok=True)
    zh = zh_dir / "demo_zh.json"
    zh.write_text(
        json.dumps({
            "file": "demo.pdf",
            "tex": str(tex),
            "title_zh": "示例科研论文标题",
            "items": [
                {
                    "id": "Title",
                    "page": 1,
                    "section": "标题",
                    "title": "论文标题",
                    "anchor": "Sample Research Paper Title",
                    "en_preview": "Sample Research Paper Title",
                    "zh": "示例科研论文标题",
                },
                {
                    "id": "1-P1",
                    "page": 1,
                    "section": "§1 Introduction",
                    "title": "研究引言",
                    "anchor": "1. Introduction",
                    "en_preview": "Large language models accelerate scientific research.",
                    "zh": "大语言模型加速了科学研究。",
                },
                {
                    "id": "1-P2",
                    "page": 1,
                    "section": "§1 Introduction",
                    "title": "方法概述",
                    "anchor": "Second paragraph describes",
                    "en_preview": "Second paragraph describes our method in detail.",
                    "zh": "第二段详细介绍了我们的方法。",
                },
                {
                    "id": "2-P1",
                    "page": 2,
                    "section": "§2 Experiments",
                    "title": "实验结果",
                    "anchor": "2. Experiments",
                    "en_preview": "Empirical results confirm strong accuracy gains.",
                    "zh": "实证结果确认了显著的准确率提升。",
                },
            ],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return pdf, tex, zh


class TestPluginManifestsAndAssets(unittest.TestCase):
    def test_plugin_json_schema_strict(self) -> None:
        pj = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed = {
            "name", "displayName", "version", "description", "logo",
            "suggestedPrompts", "author", "homepage", "repository", "disabled",
        }
        self.assertTrue(set(pj.keys()).issubset(allowed), f"Disallowed keys: {set(pj.keys()) - allowed}")
        self.assertEqual(pj["name"], "chengmen-paper-viewer")
        self.assertEqual(pj["displayName"], "Chengmen Paper Viewer")
        import paper_updater as pu
        self.assertTrue(pu.is_valid_semver(pj["version"]))
        self.assertEqual(mcp_server.SERVER_VERSION, pj["version"])
        self.assertEqual(pj["logo"], "assets/logo.svg")
        self.assertEqual(len(pj["suggestedPrompts"]), 3)
        self.assertTrue(all(isinstance(p, str) and p.strip() for p in pj["suggestedPrompts"]))
        self.assertTrue((REPO_ROOT / pj["logo"]).is_file())

    def test_mcp_config_and_hooks_and_bundle_files(self) -> None:
        mc = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        srv = mc["mcpServers"]["chengmen_viewer"]
        self.assertEqual(srv["command"], "python")
        self.assertEqual(srv["args"], ["-B", "${PLUGIN_ROOT}/mcp_server.py", "--data-dir", "${PLUGIN_DATA}"])

        hk = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("chengmen-paper-lock", hk)
        pre = hk["chengmen-paper-lock"]["PreToolUse"][0]
        self.assertEqual(pre["matcher"], "edit_file|write_file|run_command")
        self.assertEqual(pre["hooks"][0]["command"], "python paper_lock.py --hook")
        self.assertEqual(pre["hooks"][0]["timeout"], 10)

        logo_txt = (REPO_ROOT / "assets" / "logo.svg").read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 128 128"', logo_txt)

        rules_txt = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertFalse(rules_txt.lstrip().startswith("---"), "rules/AGENTS.md must have no YAML frontmatter")
        self.assertIn("open_paper", rules_txt)

        skill_txt = (REPO_ROOT / "skills" / "chengmen-paper-viewer" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: chengmen-paper-viewer", skill_txt)
        self.assertIn("open_paper", skill_txt)

        self.assertFalse((REPO_ROOT / "mcp_app").exists(), "Unused inline mcp_app/ directory must be removed")

        import scripts.build_release as build_release
        rel_paths = [rel for rel, _ in build_release._collect_release_files(REPO_ROOT)]
        self.assertFalse(any(p.startswith("mcp_app/") for p in rel_paths), f"Unexpected mcp_app files in release: {rel_paths}")
        self.assertIn("sidecars/paper_viewer/server.mjs", rel_paths)
        self.assertIn("sidecars/paper_viewer/sidecar_bridge.js", rel_paths)
        self.assertIn("sidecars/paper_viewer/sidecar.json", rel_paths)
        self.assertIn("paper_viewer.py", rel_paths)
        self.assertIn("start_viewer.ps1", rel_paths)

        sc_json = json.loads((REPO_ROOT / "sidecars" / "paper_viewer" / "sidecar.json").read_text(encoding="utf-8"))
        self.assertEqual(sc_json["command"], "node")
        self.assertEqual(sc_json["args"], ["server.mjs"])
        self.assertTrue(sc_json["has_web_ui"])
        self.assertEqual(sc_json["ui_config"]["views"][0]["entrypoint"], "SIDECAR_UI_ENTRYPOINT_AUX_PANE")
        self.assertEqual(sc_json["ui_config"]["views"][0]["path"], "/")
        self.assertTrue((REPO_ROOT / "sidecars" / "paper_viewer" / "server.mjs").is_file())
        self.assertTrue((REPO_ROOT / "sidecars" / "paper_viewer" / "sidecar_bridge.js").is_file())


class TestMcpServerProtocolAndTools(unittest.TestCase):
    def test_jsonrpc_handshake_list_and_notifications(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Explicit internal app worker mode (used privately by Sidecar & Collab Server)
            srv = mcp_server.ChengmenMcpServer(Path(td) / "data", host_mode="app")

            init_resp = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            })
            assert init_resp is not None
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "chengmen-paper-viewer")
            self.assertIn("tools", init_resp["result"]["capabilities"])
            self.assertIn("resources", init_resp["result"]["capabilities"])

            # Notification MUST NOT return a response
            self.assertIsNone(srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

            # Ping (including id=0)
            ping_resp = srv.handle_message({"jsonrpc": "2.0", "id": 0, "method": "ping"})
            assert ping_resp is not None
            self.assertEqual(ping_resp["id"], 0)
            self.assertEqual(ping_resp["result"], {})

            # tools/list metadata verification
            tlist = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tlist is not None
            tools = {t["name"]: t for t in tlist["result"]["tools"]}
            expected_names = {
                "open_paper", "list_paper_locks", "sync_paper_companion",
                "app_select_paper", "app_list_projects", "app_get_meta", "app_get_zh",
                "app_get_tex", "app_save_tex", "app_compile_tex",
                "app_list_files", "app_manage_file", "app_synctex", "app_git_sync",
                "app_get_venue_refs", "app_save_venue_refs", "app_search_venue_refs", "app_download_venue_ref",
                "app_comments", "app_git_history", "app_build_diff_pdf", "app_edits", "app_get_diff_page_svg", "app_lan_room", "app_collab_proxy",
                "app_get_page_svg", "app_get_page_png", "app_get_text_layer", "app_copy_clipboard",
                "app_update_locks", "app_get_state", "app_save_state", "app_updater",
            }
            self.assertEqual(set(tools.keys()), expected_names)

            # open_paper MUST NOT carry inline MCP App UI metadata (_meta.ui / resourceUri / outputTemplate)
            self.assertNotIn("_meta", tools["open_paper"])

            # Every app_* tool MUST have visibility=["app"]
            for name, td_def in tools.items():
                if name.startswith("app_"):
                    self.assertEqual(td_def["_meta"]["ui"]["visibility"], ["app"], f"{name} must be app-only")

            # resources/list & resources/templates/list NEVER advertise ui:// inline MCP App resources
            rlist = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            assert rlist is not None
            self.assertEqual(rlist["result"]["resources"], [])

            rtlist = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/templates/list"})
            assert rtlist is not None
            self.assertEqual(rtlist["result"]["resourceTemplates"], [])

            # Unknown method -> -32601; unknown tool -> -32602; unknown resource -> -32002
            err_m = srv.handle_message({"jsonrpc": "2.0", "id": 5, "method": "no/such"})
            self.assertEqual(err_m["error"]["code"], -32601)
            err_t = srv.handle_message({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "nope"}})
            self.assertEqual(err_t["error"]["code"], -32602)
            err_r = srv.handle_message({"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "ui://nope"}})
            self.assertEqual(err_r["error"]["code"], -32002)

    def test_no_inline_mcp_app_ui_exposed_to_external_hosts(self) -> None:
        """Default/auto MCP mode must never expose inline MCP App UI metadata or ui:// resources."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paper_dir = root / "paper"
            paper_dir.mkdir()
            pdf, _tex, _zh = _make_sample_paper(paper_dir, use_paper_viewer_dir=True)

            # Even when a host advertises MCP Apps extension (e.g. Antigravity), auto mode stays clean
            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="auto")
            init_resp = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "clientInfo": {"name": "antigravity", "version": "1.0.0"},
                    "capabilities": {"extensions": {"io.modelcontextprotocol/ui": {}}},
                },
            })
            assert init_resp is not None
            self.assertIn("tools", init_resp["result"]["capabilities"])
            self.assertNotIn("resources", init_resp["result"]["capabilities"])

            tlist = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tlist is not None
            tools = tlist["result"]["tools"]
            self.assertEqual([t["name"] for t in tools], ["open_paper", "list_paper_locks", "sync_paper_companion"])
            for t in tools:
                self.assertNotIn("_meta", t, f"Public tool {t['name']} must not attach inline UI _meta")

            # resources/list is empty and resources/read refuses both ui:// and internal URIs
            rlist = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            assert rlist is not None
            self.assertEqual(rlist["result"]["resources"], [])
            for uri in ("ui://chengmen/viewer.html", "chengmen://viewer.html"):
                rr = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": uri}})
                assert rr is not None
                self.assertEqual(rr["error"]["code"], -32002)

            # Internal app_* tools remain blocked in default external MCP host mode
            blocked = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "app_get_state", "arguments": {}},
            })
            assert blocked is not None
            self.assertEqual(blocked["error"]["code"], -32602)

            # Public tools (open_paper, list_paper_locks, sync_paper_companion) work & sync state.json for Sidecar
            op = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf), "jump_id": "1-P1"}},
            })
            assert op is not None
            self.assertFalse(op["result"]["isError"])
            self.assertTrue(op["result"]["structuredContent"]["has_paper"])
            self.assertEqual(op["result"]["structuredContent"]["file"], "demo.pdf")
            state_data = json.loads((root / "data" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(Path(state_data["last_pdf"]).resolve(), pdf.resolve())

            lk = srv.handle_message({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "list_paper_locks", "arguments": {}},
            })
            assert lk is not None
            self.assertFalse(lk["result"]["isError"])

            sy = srv.handle_message({
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "sync_paper_companion", "arguments": {}},
            })
            assert sy is not None
            self.assertFalse(sy["result"]["isError"])
            self.assertTrue(sy["result"]["structuredContent"]["available"])

    def test_resources_read_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = mcp_server.ChengmenMcpServer(Path(td) / "data", host_mode="app")
            # Test CHENGMEN_APP_HTML fast-iteration override
            custom_html = Path(td) / "dev_viewer.html"
            custom_html.write_text("<!doctype html><html><body>DEV_OVERRIDE</body></html>", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CHENGMEN_APP_HTML": str(custom_html)}):
                rr = srv.handle_message({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "resources/read",
                    "params": {"uri": "chengmen://viewer.html"},
                })
                assert rr is not None
                item = rr["result"]["contents"][0]
                self.assertEqual(item["mimeType"], "text/html; charset=utf-8")
                self.assertNotIn("_meta", item)
                self.assertIn("DEV_OVERRIDE", item["text"])

            # Test real render_viewer_html path with Sidecar bridge injected via CHENGMEN_BRIDGE_JS_PATH
            sidecar_bridge = REPO_ROOT / "sidecars" / "paper_viewer" / "sidecar_bridge.js"
            with mock.patch.dict(os.environ, {"CHENGMEN_APP_HTML": "", "CHENGMEN_BRIDGE_JS_PATH": str(sidecar_bridge)}):
                rr2 = srv.handle_message({
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "resources/read",
                    "params": {"uri": "chengmen://viewer.html"},
                })
                assert rr2 is not None
                item2 = rr2["result"]["contents"][0]
                html = item2["text"]
                self.assertGreater(len(html), 1000)
                self.assertLess(len(html.encode("utf-8")), mcp_server.MAX_HTML_BYTES)
                self.assertIn("__CHENGMEN_MODE__", html)
                self.assertIn("/_chengmen_rpc", html)

                # Legacy hot-upgrade alias still works strictly inside --host-mode app
                rr_legacy = srv.handle_message({
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "resources/read",
                    "params": {"uri": "ui://chengmen/viewer.html"},
                })
                assert rr_legacy is not None
                self.assertIn("__CHENGMEN_MODE__", rr_legacy["result"]["contents"][0]["text"])

    def test_end_to_end_tools_and_state_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "plugin_data"
            paper_dir = root / "paper_proj"
            paper_dir.mkdir()
            pdf, _tex, _zh = _make_sample_paper(paper_dir, use_paper_viewer_dir=True)
            srv = mcp_server.ChengmenMcpServer(data_dir, host_mode="app")

            # 1. Empty open_paper({}) with no history -> has_paper=False
            r0 = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {}},
            })
            assert r0 is not None
            self.assertFalse(r0["result"]["isError"])
            self.assertFalse(r0["result"]["structuredContent"]["has_paper"])

            # 2. open_paper with pdf_path & jump_id
            r1 = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf), "jump_id": "1-P1", "page": 1}},
            })
            assert r1 is not None
            sc1 = r1["result"]["structuredContent"]
            self.assertTrue(sc1["has_paper"])
            self.assertEqual(sc1["file"], "demo.pdf")
            self.assertEqual(sc1["jump_id"], "1-P1")
            self.assertFalse(sc1["zh_deferred"])
            self.assertTrue(sc1["zh"]["available"])
            self.assertLess(len(json.dumps(r1["result"], ensure_ascii=False).encode("utf-8")), mcp_server.MAX_OPEN_PAPER_BYTES)

            # 3. Empty open_paper({}) now restores last opened paper!
            r2 = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {}},
            })
            self.assertTrue(r2["result"]["structuredContent"]["has_paper"])
            self.assertEqual(r2["result"]["structuredContent"]["file"], "demo.pdf")

            # 4. app_get_page_svg, app_get_page_png, app_get_text_layer
            r_svg = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "app_get_page_svg", "arguments": {"page_idx": 0}},
            })
            self.assertIn("<svg", r_svg["result"]["structuredContent"]["svg"])

            r_png = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "app_get_page_png", "arguments": {"page_idx": 0, "zoom": 1.5}},
            })
            png_bytes = base64.b64decode(r_png["result"]["structuredContent"]["png_b64"])
            self.assertTrue(png_bytes.startswith(b"\x89PNG"))

            r_txt = srv.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "app_get_text_layer", "arguments": {"page_idx": 0}},
            })
            self.assertEqual(r_txt["result"]["structuredContent"]["page"], 0)
            self.assertTrue(r_txt["result"]["structuredContent"]["runs"])

            # 5. app_update_locks + list_paper_locks + sync_paper_companion
            r_lock = srv.handle_message({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "app_update_locks", "arguments": {"action": "lock", "ids": ["Title", "1-P1", "Ghost99"]}},
            })
            sc_lock = r_lock["result"]["structuredContent"]
            self.assertEqual(sorted(sc_lock["locked_ids"]), ["1-P1", "Title"])
            self.assertEqual(sc_lock["unmatched"], ["Ghost99"])
            self.assertTrue((paper_dir / ".paper_viewer" / "demo.locks.json").is_file())

            r_list = srv.handle_message({
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "list_paper_locks", "arguments": {}},
            })
            self.assertEqual(r_list["result"]["structuredContent"]["locked_count"], 2)

            r_sync = srv.handle_message({
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "sync_paper_companion", "arguments": {}},
            })
            sc_sync = r_sync["result"]["structuredContent"]
            self.assertTrue(sc_sync["available"])
            self.assertTrue(sc_sync["tex_exists"])
            self.assertEqual(sc_sync["total_items"], 4)
            self.assertGreaterEqual(sc_sync["tex_matched_count"], 3)

            # 6. app_save_state & app_get_state persistence across fresh server instance
            r_save = srv.handle_message({
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": "app_save_state", "arguments": {"ui_state": {"zoom": 1.4, "splitDir": "row"}}},
            })
            self.assertTrue(r_save["result"]["structuredContent"]["ok"])

            srv2 = mcp_server.ChengmenMcpServer(data_dir, host_mode="app")
            r_st = srv2.handle_message({
                "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                "params": {"name": "app_get_state", "arguments": {}},
            })
            self.assertEqual(r_st["result"]["structuredContent"]["ui_state"]["zoom"], 1.4)

            # 7. Path traversal rejected on `file`
            r_trav = srv.handle_message({
                "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                "params": {"name": "app_select_paper", "arguments": {"file": "../escape.pdf"}},
            })
            self.assertTrue(r_trav["result"]["isError"])

    def test_explicit_zh_without_file_field_in_multi_pdf_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "multi"
            pdir.mkdir()
            pdf1, tex1, _default_zh = _make_sample_paper(pdir, use_paper_viewer_dir=False)
            # Second PDF in same directory (triggers multi-PDF branch in resolve_zh_path_for)
            pdf2 = pdir / "appendix.pdf"
            _make_sample_pdf(pdf2)
            (pdir / "appendix_zh.json").write_text(
                json.dumps({"file": "appendix.pdf", "title_zh": "附录对照", "items": []}, ensure_ascii=False),
                encoding="utf-8",
            )

            # External explicit zh_path that intentionally omits the optional "file" field
            ext_dir = root / "ext"
            ext_dir.mkdir()
            custom_zh = ext_dir / "custom_nofile_zh.json"
            custom_zh.write_text(
                json.dumps({
                    "tex": str(tex1),
                    "title_zh": "自定义显式外部对照",
                    "items": [
                        {
                            "id": "1-P1",
                            "page": 1,
                            "section": "§1 Introduction",
                            "title": "自定义引言",
                            "anchor": "1. Introduction",
                            "en_preview": "Large language models accelerate scientific research.",
                            "zh": "来自外部显式 zh_path 的中文对照。",
                        }
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")

            # 1. open_paper MUST honor custom_zh instead of falling back to sibling demo_zh.json
            r_open = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf1), "zh_path": str(custom_zh)}},
            })
            assert r_open is not None
            sc = r_open["result"]["structuredContent"]
            self.assertEqual(Path(sc["zh_path"]).resolve(), custom_zh.resolve())
            self.assertEqual(sc["zh"]["title_zh"], "自定义显式外部对照")
            self.assertEqual([it["id"] for it in sc["zh"]["items"]], ["1-P1"])

            # 2. Follow-up app_get_zh / sync_paper_companion / app_update_locks also honor custom_zh
            r_zh = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_get_zh", "arguments": {}},
            })
            self.assertEqual(r_zh["result"]["structuredContent"]["title_zh"], "自定义显式外部对照")

            r_sync = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "sync_paper_companion", "arguments": {}},
            })
            self.assertEqual(Path(r_sync["result"]["structuredContent"]["zh_path"]).resolve(), custom_zh.resolve())

            r_lock = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "app_update_locks", "arguments": {"action": "lock", "ids": ["1-P1"]}},
            })
            self.assertEqual(r_lock["result"]["structuredContent"]["locked_ids"], ["1-P1"])

            # 3. Syntax-broken explicit zh_path surfaces parse error instead of silently falling back
            broken_zh = ext_dir / "broken_zh.json"
            broken_zh.write_text("{not valid json", encoding="utf-8")
            r_broken = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf1), "zh_path": str(broken_zh)}},
            })
            sc_b = r_broken["result"]["structuredContent"]
            self.assertFalse(sc_b["zh"]["available"])
            self.assertTrue(sc_b["zh"].get("error"))

            # 4. Switching to appendix.pdf without zh_path loads appendix_zh.json (not hijacked)
            r_app = srv.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "app_select_paper", "arguments": {"file": "appendix.pdf"}},
            })
            self.assertEqual(r_app["result"]["structuredContent"]["zh"]["title_zh"], "附录对照")

    def test_app_get_page_svg_three_tier_size_cap_and_viewer_guards(self) -> None:
        import gzip as _gzip

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf, _tex, _zh = _make_sample_paper(root)
            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })

            # Tier 1: small SVG returns raw svg under cap
            r1 = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_get_page_svg", "arguments": {"page_idx": 0}},
            })
            assert r1 is not None
            sc1 = r1["result"]["structuredContent"]
            self.assertEqual(sc1["encoding"], "svg")
            self.assertIn("<svg", sc1["svg"])

            # Tier 2: oversized compressible SVG -> lossless svg+gzip under cap
            compressible_svg = '<svg xmlns="http://www.w3.org/2000/svg">' + ("<path d='M0 0L1 1'/>" * 60000) + "</svg>"
            with mock.patch.object(mcp_server.paper_viewer, "render_page_svg_for", return_value=compressible_svg):
                r2 = srv.handle_message({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "app_get_page_svg", "arguments": {"page_idx": 0}},
                })
            assert r2 is not None
            sc2 = r2["result"]["structuredContent"]
            self.assertEqual(sc2["encoding"], "svg+gzip")
            self.assertIn("svg_gz_b64", sc2)
            self.assertLess(len(json.dumps(r2["result"]).encode("utf-8")), 950 * 1024)
            decompressed = _gzip.decompress(base64.b64decode(sc2["svg_gz_b64"])).decode("utf-8")
            self.assertEqual(decompressed, compressible_svg)

            # Tier 3: oversized incompressible SVG -> lossless chunked svg+gzip strictly under 1 MiB per call
            incompressible_b64 = base64.b64encode(os.urandom(700 * 1024)).decode("ascii")
            incompressible_svg = f'<svg xmlns="http://www.w3.org/2000/svg"><image href="data:image/png;base64,{incompressible_b64}"/></svg>'
            with mock.patch.object(mcp_server.paper_viewer, "render_page_svg_for", return_value=incompressible_svg) as mock_render:
                r3_0 = srv.handle_message({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "app_get_page_svg", "arguments": {"page_idx": 0}},
                })
                assert r3_0 is not None
                sc3_0 = r3_0["result"]["structuredContent"]
                self.assertEqual(sc3_0["encoding"], "svg+gzip+chunked")
                self.assertEqual(sc3_0["chunk_idx"], 0)
                self.assertGreaterEqual(sc3_0["total_chunks"], 2)
                self.assertTrue(sc3_0["chunk_id"])
                self.assertLess(len(json.dumps(r3_0["result"]).encode("utf-8")), 950 * 1024)

                parts = [sc3_0["svg_gz_chunk"]]
                for ci in range(1, sc3_0["total_chunks"]):
                    r3_i = srv.handle_message({
                        "jsonrpc": "2.0", "id": 40 + ci, "method": "tools/call",
                        "params": {
                            "name": "app_get_page_svg",
                            "arguments": {"page_idx": 0, "chunk_idx": ci, "chunk_id": sc3_0["chunk_id"]},
                        },
                    })
                    assert r3_i is not None
                    sc3_i = r3_i["result"]["structuredContent"]
                    self.assertEqual(sc3_i["encoding"], "svg+gzip+chunked")
                    self.assertEqual(sc3_i["chunk_idx"], ci)
                    self.assertLess(len(json.dumps(r3_i["result"]).encode("utf-8")), 950 * 1024)
                    parts.append(sc3_i["svg_gz_chunk"])

                # Cached chunk fast-path: render_page_svg_for called only once across all chunks
                self.assertEqual(mock_render.call_count, 1)
                joined_b64 = "".join(parts)
                self.assertEqual(len(joined_b64), sc3_0["total_b64_len"])
                reassembled_svg = _gzip.decompress(base64.b64decode(joined_b64)).decode("utf-8")
                self.assertEqual(reassembled_svg, incompressible_svg)

            # Tier 4: exceeds MAX_SVG_GZ_CHUNKS safety ceiling -> automatic PNG fallback strictly under 1 MiB
            with (
                mock.patch.object(mcp_server, "MAX_SVG_GZ_CHUNKS", 1),
                mock.patch.object(mcp_server.paper_viewer, "render_page_svg_for", return_value=incompressible_svg),
            ):
                r4 = srv.handle_message({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "app_get_page_svg", "arguments": {"page_idx": 0}},
                })
            assert r4 is not None
            sc4 = r4["result"]["structuredContent"]
            self.assertEqual(sc4["encoding"], "png_fallback")
            self.assertEqual(sc4["mime_type"], "image/png")
            self.assertTrue(base64.b64decode(sc4["png_b64"]).startswith(b"\x89PNG"))
            self.assertLess(len(json.dumps(r4["result"]).encode("utf-8")), 950 * 1024)

            # Viewer HTML contracts: no scrollIntoView, has overflow: clip + gzip & chunked SVG decoder
            html = mcp_server.paper_viewer.render_viewer_html(mode="mcp-app")
            self.assertNotIn(".scrollIntoView(", html)
            self.assertIn("scrollChildIntoContainer", html)
            self.assertIn("decodeGzipBase64ToBlobUrl", html)
            self.assertIn("svg+gzip+chunked", html)
            self.assertIn("overflow: clip", html)

    def test_open_paper_size_cap_sets_zh_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf, _tex, zh = _make_sample_paper(root)
            # Inflate companion JSON to > 950 KiB so open_paper MUST defer zh
            raw = json.loads(zh.read_text(encoding="utf-8"))
            raw["items"][1]["zh"] = "大" * 400_000  # ~1.2 MB in UTF-8
            zh.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

            srv = mcp_server.ChengmenMcpServer(root / "data")
            r = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })
            assert r is not None
            self.assertFalse(r["result"]["isError"])
            self.assertTrue(r["result"]["structuredContent"]["zh_deferred"])
            total_bytes = len(json.dumps(r["result"], ensure_ascii=False).encode("utf-8"))
            self.assertLess(total_bytes, mcp_server.MAX_OPEN_PAPER_BYTES)

    def test_stdio_subprocess_clean_stdout_only_jsonrpc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "pdata"
            lines = "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_paper", "arguments": {}}}),
            ]) + "\n"
            p = subprocess.run(
                [sys.executable, "-B", str(REPO_ROOT / "mcp_server.py"), "--data-dir", str(data_dir)],
                input=lines,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(p.returncode, 0, f"stderr={p.stderr}")
            out_lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
            # Exactly 4 responses (notification produced NO line!)
            self.assertEqual(len(out_lines), 4, f"Expected 4 JSON-RPC lines, got: {out_lines}")
            parsed = [json.loads(ln) for ln in out_lines]
            self.assertEqual([m["id"] for m in parsed], [1, 2, 3, 4])
            self.assertFalse(parsed[3]["result"]["structuredContent"]["has_paper"])

    def test_app_tex_read_save_gzip_and_compile_tools(self) -> None:
        import gzip as _gzip

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf, tex, _zh = _make_sample_paper(root)
            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")

            # Check app-only visibility on tools/list
            r_list = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r_list is not None
            by_name = {t["name"]: t for t in r_list["result"]["tools"]}
            for tname in ("app_get_tex", "app_save_tex", "app_compile_tex"):
                self.assertIn(tname, by_name)
                self.assertEqual(by_name[tname]["_meta"]["ui"]["visibility"], ["app"])

            # Open paper first
            srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })

            # app_get_tex
            r_tex = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_get_tex", "arguments": {}},
            })
            assert r_tex is not None
            sc_tex = r_tex["result"]["structuredContent"]
            self.assertTrue(sc_tex["available"])
            self.assertIn("\\section{Introduction}", sc_tex["content"])
            self.assertIn("1-P1", sc_tex["spans"])

            # app_save_tex updates file on disk
            updated_src = sc_tex["content"].replace("Introduction", "Introduction Revised")
            r_save = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "app_save_tex",
                    "arguments": {"content": updated_src, "expected_mtime": sc_tex["mtime"]},
                },
            })
            assert r_save is not None
            self.assertTrue(r_save["result"]["structuredContent"]["ok"])
            self.assertIn("Introduction Revised", tex.read_text(encoding="utf-8"))

            # Oversized .tex automatically compresses to json+gzip
            huge_tex = updated_src + "\n% " + ("x" * 700_000)
            tex.write_text(huge_tex, encoding="utf-8")
            r_big = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "app_get_tex", "arguments": {}},
            })
            assert r_big is not None
            sc_big = r_big["result"]["structuredContent"]
            self.assertEqual(sc_big["encoding"], "json+gzip")
            decoded = json.loads(_gzip.decompress(base64.b64decode(sc_big["tex_gz_b64"])).decode("utf-8"))
            self.assertEqual(decoded["content"], huge_tex)

            # app_compile_tex delegates to compile_tex_for cleanly
            with mock.patch.object(
                mcp_server.paper_viewer,
                "compile_tex_for",
                return_value={"ok": True, "engine": "pdflatex", "passes": 1, "elapsed_sec": 0.42, "errors": [], "warnings": []},
            ) as mock_comp:
                r_comp = srv.handle_message({
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "app_compile_tex", "arguments": {"content": updated_src, "force": True}},
                })
            assert r_comp is not None
            self.assertEqual(mock_comp.call_count, 1)
            sc_comp = r_comp["result"]["structuredContent"]
            self.assertTrue(sc_comp["ok"])
            self.assertTrue(sc_comp["saved"])

    def test_modular_input_subfiles_sync_get_save_and_path_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf, main_tex, zh = _make_sample_paper(root)
            pdir = main_tex.parent
            (pdir / "appendix").mkdir(parents=True, exist_ok=True)
            intro_tex = pdir / "1-INTRO.tex"
            app_tex = pdir / "appendix" / "A-EXTRA.tex"

            main_tex.write_text(
                "\\documentclass{article}\n"
                "\\title{Sample Research Paper Title}\n"
                "\\begin{document}\n"
                "\\maketitle\n"
                "\\input{1-INTRO}\n"
                "\\input{appendix/2-EXP}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            intro_tex.write_text(
                "% !TeX root = demo.tex\n"
                "\\section{Introduction}\n"
                "Large language models accelerate scientific research.\n\n"
                "Second paragraph describes our method in detail.\n",
                encoding="utf-8",
            )
            exp_tex = pdir / "appendix" / "2-EXP.tex"
            exp_tex.write_text(
                "% !TeX root = ../demo.tex\n"
                "\\section{Experiments}\n"
                "Empirical results confirm strong accuracy gains.\n",
                encoding="utf-8",
            )

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })

            # 1. sync_paper_companion discovers all 3 .tex files and matches spans across subfiles
            r_sync = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "sync_paper_companion", "arguments": {}},
            })
            sc_sync = r_sync["result"]["structuredContent"]
            self.assertEqual(sc_sync["subfile_count"], 3)
            self.assertEqual(sc_sync["tex_files"], ["demo.tex", "1-INTRO.tex", "appendix/2-EXP.tex"])
            self.assertEqual(sc_sync["tex_missing_ids"], [])

            # 2. Lock 1-P1 (in 1-INTRO.tex), then load 1-INTRO.tex via app_get_tex
            srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_update_locks", "arguments": {"action": "lock", "ids": ["1-P1"]}},
            })
            r_sub = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "app_get_tex", "arguments": {"tex_rel": "1-INTRO.tex"}},
            })
            sc_sub = r_sub["result"]["structuredContent"]
            self.assertEqual(sc_sub["tex_rel"], "1-INTRO.tex")
            self.assertIn("1-P1", sc_sub["spans"])
            self.assertEqual(sc_sub["item_files"]["1-P1"]["rel"], "1-INTRO.tex")
            orig_lock_start = sc_sub["spans"]["1-P1"][0]

            # 3. Human author inserts two comment lines at top of 1-INTRO.tex -> app_save_tex re-anchors lock line numbers
            edited_intro = "% Line A\n% Line B\n" + sc_sub["content"]
            r_save = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "app_save_tex",
                    "arguments": {
                        "tex_rel": "1-INTRO.tex",
                        "content": edited_intro,
                        "expected_mtime": sc_sub["mtime"],
                    },
                },
            })
            self.assertTrue(r_save["result"]["structuredContent"]["ok"])
            r_locks = srv.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "list_paper_locks", "arguments": {}},
            })
            lock_info = r_locks["result"]["structuredContent"]["locks"][0]
            self.assertEqual(lock_info["tex_rel"], "1-INTRO.tex")
            self.assertEqual(lock_info["tex_start_line"], orig_lock_start + 2)

            # 4. Path traversal outside paper directory is rejected
            r_trav = srv.handle_message({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "app_get_tex", "arguments": {"tex_rel": "../outside.tex"}},
            })
            self.assertTrue(r_trav["result"]["isError"])

    def test_sidecar_bridge_exposes_context_attach_and_chat_buttons(self) -> None:
        sb_txt = (REPO_ROOT / "sidecars" / "paper_viewer" / "sidecar_bridge.js").read_text(encoding="utf-8")
        self.assertIn("updateModelContext: true", sb_txt)
        self.assertIn("addArtifactComment", sb_txt)
        self.assertIn("startConversation", sb_txt)
        self.assertIn("toggleAuxPane", sb_txt)
        html = mcp_server.paper_viewer.render_viewer_html(mode="mcp-app")
        self.assertIn('id="texAttachBtn"', html)
        self.assertIn('id="texReviewBtn"', html)
        self.assertIn('id="texFileSelect"', html)
        self.assertIn('id="texHighlight"', html)
        self.assertIn('id="texFileTree"', html)
        self.assertIn('id="texFindBar"', html)
        self.assertIn('id="texAcPopup"', html)
        self.assertIn('id="gitMenuBtn"', html)

    def test_phase1_mcp_tools_files_synctex_and_git(self) -> None:
        import gzip as _gzip

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir()
            (pdir / "sections").mkdir()
            (pdir / "figures").mkdir()
            pdf = pdir / "main.pdf"
            _make_sample_pdf(pdf)
            (pdir / "main.tex").write_text(
                "\\documentclass{article}\n"
                "\\newcommand{\\myMethod}{KV2R}\n"
                "\\begin{document}\n"
                "\\input{sections/intro}\n"
                "\\bibliography{refs}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            (pdir / "sections" / "intro.tex").write_text(
                "\\section{Introduction}\\label{sec:intro}\n"
                "We cite \\cite{vaswani2017attention}.\n",
                encoding="utf-8",
            )
            (pdir / "refs.bib").write_text(
                "@inproceedings{vaswani2017attention,\n"
                "  title={Attention Is All You Need},\n"
                "  author={Vaswani, Ashish},\n"
                "  year={2017}\n"
                "}\n",
                encoding="utf-8",
            )
            fig_pdf = pdir / "figures" / "fig1.pdf"
            _make_sample_pdf(fig_pdf)

            # Synthetic synctex.gz for deterministic forward/inverse check
            stx_text = (
                "SyncTeX Version:1\n"
                f"Input:1:{(pdir / 'main.tex').resolve()}\n"
                f"Input:2:{(pdir / 'sections' / 'intro.tex').resolve()}\n"
                "Output:pdf\nMagnification:1000\nUnit:1\nX Offset:0\nY Offset:0\n"
                "{1\n"
                "h2,2:4736286,9472572:13107200,786432,0\n"
                "}\n"
            )
            (pdir / "main.synctex.gz").write_bytes(_gzip.compress(stx_text.encode("utf-8")))

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            r_open = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })
            self.assertFalse(r_open["result"]["isError"])

            # 1. app_list_files
            r_ls = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_list_files", "arguments": {}},
            })
            self.assertFalse(r_ls["result"]["isError"])
            sc_ls = r_ls["result"]["structuredContent"]
            rels = {f["rel"] for f in sc_ls["files"]}
            self.assertIn("main.tex", rels)
            self.assertIn("sections/intro.tex", rels)
            self.assertIn("refs.bib", rels)
            self.assertIn("figures/fig1.pdf", rels)
            self.assertNotIn("main.pdf", rels)
            self.assertEqual([c["key"] for c in sc_ls["symbols"]["citations"]], ["vaswani2017attention"])
            self.assertEqual([l["label"] for l in sc_ls["symbols"]["labels"]], ["sec:intro"])
            self.assertIn("\\myMethod", sc_ls["symbols"]["macros"])
            self.assertIn("figures/fig1.pdf", sc_ls["symbols"]["figures"])

            # 2. app_manage_file: create_file + preview_asset + traversal guard
            r_cr = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "app_manage_file",
                    "arguments": {"action": "create_file", "rel_path": "sections/method.tex"},
                },
            })
            self.assertFalse(r_cr["result"]["isError"])
            self.assertTrue((pdir / "sections" / "method.tex").is_file())
            self.assertIn("% !TeX root = ../main.tex", (pdir / "sections" / "method.tex").read_text(encoding="utf-8"))

            r_prev = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "app_manage_file",
                    "arguments": {"action": "preview_asset", "rel_path": "figures/fig1.pdf"},
                },
            })
            self.assertFalse(r_prev["result"]["isError"])
            self.assertTrue(r_prev["result"]["structuredContent"]["data_uri"].startswith("data:image/png;base64,"))

            r_bad = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "app_manage_file",
                    "arguments": {"action": "create_file", "rel_path": "../evil.tex"},
                },
            })
            self.assertTrue(r_bad["result"]["isError"])

            # 3. app_synctex forward & inverse
            r_fwd = srv.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {
                    "name": "app_synctex",
                    "arguments": {"direction": "forward", "tex_rel": "sections/intro.tex", "line": 2},
                },
            })
            sc_fwd = r_fwd["result"]["structuredContent"]
            self.assertTrue(sc_fwd["ok"])
            self.assertEqual(sc_fwd["page"], 1)
            self.assertEqual(len(sc_fwd["rect"]), 4)

            r_inv = srv.handle_message({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {
                    "name": "app_synctex",
                    "arguments": {"direction": "inverse", "page": 1, "x": 72.0, "y": 144.0},
                },
            })
            sc_inv = r_inv["result"]["structuredContent"]
            self.assertTrue(sc_inv["ok"])
            self.assertEqual(sc_inv["tex_rel"], "sections/intro.tex")
            self.assertEqual(sc_inv["line"], 2)

            # 4. app_git_sync status on non-git folder returns is_repo=False cleanly
            r_git = srv.handle_message({
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "app_git_sync", "arguments": {"action": "status"}},
            })
            self.assertFalse(r_git["result"]["isError"])
            self.assertFalse(r_git["result"]["structuredContent"]["is_repo"])

    def test_phase2_mcp_tools_comments_history_and_diff_pdf(self) -> None:
        import shutil
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir(parents=True)
            pdf, tex, _zh = _make_sample_paper(pdir, use_paper_viewer_dir=True)

            # Initialize a confined git repo inside pdir with 2 commits
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "tester@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "tester@example.com",
            }
            (pdir / ".gitignore").write_text(".paper_viewer/\n*.aux\n*.log\n", encoding="utf-8")
            subprocess.run(["git", "init"], cwd=pdir, check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "add", "demo.tex", ".gitignore"], cwd=pdir, check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "commit", "-m", "v1 baseline"], cwd=pdir, check=True, capture_output=True, env=git_env)
            rev1 = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=pdir, check=True, capture_output=True, text=True).stdout.strip()

            tex.write_text(
                tex.read_text(encoding="utf-8").replace(
                    "Large language models accelerate scientific research.",
                    "Modern foundation models dramatically accelerate empirical scientific research.",
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "demo.tex"], cwd=pdir, check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "commit", "-m", "v2 revise intro"], cwd=pdir, check=True, capture_output=True, env=git_env)

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })

            # 1. app_comments full lifecycle
            r_add = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "app_comments",
                    "arguments": {
                        "action": "create_thread",
                        "item_id": "1-P1",
                        "tex_rel": "demo.tex",
                        "line_start": 6,
                        "author": "ReviewerA",
                        "text": "Clarify scope of models.",
                    },
                },
            })
            self.assertFalse(r_add["result"]["isError"])
            tid = r_add["result"]["structuredContent"]["thread"]["id"]

            r_rep = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "app_comments",
                    "arguments": {"action": "reply", "thread_id": tid, "author": "Author", "text": "Revised in v2."},
                },
            })
            self.assertFalse(r_rep["result"]["isError"])
            self.assertEqual(len(r_rep["result"]["structuredContent"]["thread"]["messages"]), 2)

            r_res = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "app_comments", "arguments": {"action": "resolve", "thread_id": tid}},
            })
            self.assertEqual(r_res["result"]["structuredContent"]["thread"]["status"], "resolved")

            r_md = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "app_comments", "arguments": {"action": "export_markdown", "include_resolved": True}},
            })
            self.assertIn("Clarify scope of models.", r_md["result"]["structuredContent"]["markdown"])

            # 2. app_git_history timeline + compare_revs + lock-safe restore
            r_tl = srv.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "app_git_history", "arguments": {"action": "timeline", "limit": 10}},
            })
            commits = r_tl["result"]["structuredContent"]["commits"]
            self.assertGreaterEqual(len(commits), 2)

            r_cmp = srv.handle_message({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "app_git_history", "arguments": {"action": "compare_revs", "rev_a": rev1, "rev_b": "HEAD"}},
            })
            self.assertIn("foundation models", r_cmp["result"]["structuredContent"]["diff"])

            r_rst = srv.handle_message({
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "app_git_history", "arguments": {"action": "restore_file", "rev": rev1, "rel_path": "demo.tex"}},
            })
            self.assertFalse(r_rst["result"]["isError"])
            self.assertIn("Large language models accelerate", tex.read_text(encoding="utf-8"))

            # 3. app_build_diff_pdf + app_get_diff_page_svg (when pdflatex is installed)
            if shutil.which("pdflatex"):
                r_diff = srv.handle_message({
                    "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {"name": "app_build_diff_pdf", "arguments": {"rev_a": rev1, "rev_b": "HEAD"}},
                })
                self.assertFalse(r_diff["result"]["isError"], r_diff)
                sc_d = r_diff["result"]["structuredContent"]
                self.assertTrue(sc_d["ok"])
                self.assertGreaterEqual(sc_d["page_count"], 1)

                r_svg = srv.handle_message({
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "app_get_diff_page_svg", "arguments": {"page_idx": 0}},
                })
                self.assertFalse(r_svg["result"]["isError"])
                sc_svg = r_svg["result"]["structuredContent"]
                self.assertTrue(bool(sc_svg.get("svg") or sc_svg.get("svg_gz_b64")))

    def test_phase3_one_click_lan_room_start_status_stop(self) -> None:
        import shutil
        import urllib.request
        if not shutil.which("node"):
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir(parents=True)
            pdf, _tex, _zh = _make_sample_paper(pdir, use_paper_viewer_dir=True)
            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })
            try:
                r0 = srv.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "app_lan_room", "arguments": {"action": "status"}},
                })
                self.assertFalse(r0["result"]["isError"])
                self.assertFalse(r0["result"]["structuredContent"]["running"])

                r1 = srv.handle_message({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "app_lan_room", "arguments": {"action": "start", "port": 0, "host": "127.0.0.1"}},
                })
                self.assertFalse(r1["result"]["isError"], r1)
                sc1 = r1["result"]["structuredContent"]
                self.assertTrue(sc1["running"])
                self.assertGreater(sc1["port"], 0)
                self.assertTrue(sc1["local_ws_url"].startswith("ws://127.0.0.1:"))
                self.assertIn("editor", sc1["invite_links"])

                # Direct loopback fetch bypassing any host HTTP proxy
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                local_link = sc1["links_by_ip"]["127.0.0.1"]["editor"]
                with opener.open(local_link, timeout=8) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("window.__CHENGMEN_COLLAB__", resp.read().decode("utf-8"))

                # Test HTTPS-safe relay through app_collab_proxy (connect -> join -> poll -> disconnect)
                relay_url = sc1["local_api_base"] + "/relay"
                r_rel = srv.handle_message({
                    "jsonrpc": "2.0", "id": 31, "method": "tools/call",
                    "params": {
                        "name": "app_collab_proxy",
                        "arguments": {
                            "url": relay_url,
                            "method": "POST",
                            "token": sc1["owner_token"],
                            "payload": {"action": "connect", "user": "SidecarHost"},
                        },
                    },
                })
                self.assertFalse(r_rel["result"]["isError"])
                rel_data = r_rel["result"]["structuredContent"]["data"]
                self.assertTrue(rel_data["ok"])
                cid = rel_data["clientId"]
                self.assertTrue(any(m.get("type") == "welcome" for m in rel_data["messages"]))

                # Remote room /rpc via app_collab_proxy (lets Sidecar joiners load host paper with zero git clone!)
                rpc_url = f"http://127.0.0.1:{sc1['port']}/r/{sc1['room_id']}/rpc"
                r_rem = srv.handle_message({
                    "jsonrpc": "2.0", "id": 315, "method": "tools/call",
                    "params": {
                        "name": "app_collab_proxy",
                        "arguments": {
                            "url": rpc_url,
                            "method": "POST",
                            "token": sc1["owner_token"],
                            "payload": {"name": "open_paper", "arguments": {}},
                        },
                    },
                })
                self.assertFalse(r_rem["result"]["isError"])
                rem_sc = r_rem["result"]["structuredContent"]["data"]["result"]["structuredContent"]
                self.assertTrue(rem_sc.get("has_paper"))
                self.assertEqual(rem_sc.get("file"), "demo.pdf")

                # SSRF guard: arbitrary path outside /r/<id>/api/... or /r/<id>/rpc must be rejected
                r_ssrf = srv.handle_message({
                    "jsonrpc": "2.0", "id": 32, "method": "tools/call",
                    "params": {
                        "name": "app_collab_proxy",
                        "arguments": {"url": f"http://127.0.0.1:{sc1['port']}/api/rooms", "method": "GET"},
                    },
                })
                self.assertTrue(r_ssrf["result"]["isError"])

                srv.handle_message({
                    "jsonrpc": "2.0", "id": 33, "method": "tools/call",
                    "params": {
                        "name": "app_collab_proxy",
                        "arguments": {
                            "url": relay_url,
                            "method": "POST",
                            "token": sc1["owner_token"],
                            "payload": {"action": "disconnect", "clientId": cid},
                        },
                    },
                })
            finally:
                r2 = srv.handle_message({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "app_lan_room", "arguments": {"action": "stop"}},
                })
                self.assertFalse(r2["result"]["isError"])
                self.assertFalse(r2["result"]["structuredContent"]["running"])

    def test_stdio_concurrent_dispatch_not_blocked_by_slow_proxy(self) -> None:
        """Verify a hung/slow app_collab_proxy NEVER blocks resources/read (GET /) or ping in stdio server."""
        import socket
        import threading
        import time

        # Start a local TCP blackhole server that accepts TCP but stalls for 4s before replying
        stall_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        stall_srv.bind(("127.0.0.1", 0))
        stall_srv.listen(4)
        stall_port = stall_srv.getsockname()[1]
        stop_ev = threading.Event()

        def _accept_and_stall() -> None:
            stall_srv.settimeout(0.5)
            conns: list[socket.socket] = []
            try:
                while not stop_ev.is_set():
                    try:
                        c, _ = stall_srv.accept()
                        conns.append(c)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
            finally:
                for c in conns:
                    try:
                        c.close()
                    except OSError:
                        pass

        t_stall = threading.Thread(target=_accept_and_stall, daemon=True)
        t_stall.start()

        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.Popen(
                [sys.executable, "-B", str(REPO_ROOT / "mcp_server.py"), "--data-dir", td, "--host-mode", "app"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                # 1. Send slow proxy call (timeout=3s against stalled socket)
                req_slow = {
                    "jsonrpc": "2.0", "id": 101, "method": "tools/call",
                    "params": {
                        "name": "app_collab_proxy",
                        "arguments": {
                            "url": f"http://127.0.0.1:{stall_port}/r/demo/api/relay",
                            "method": "POST",
                            "payload": {"action": "poll"},
                            "timeout": 3,
                        },
                    },
                }
                # 2. Immediately send resources/read (GET /) & ping right behind it!
                req_html = {
                    "jsonrpc": "2.0", "id": 102, "method": "resources/read",
                    "params": {"uri": "chengmen://viewer.html"},
                }
                req_ping = {"jsonrpc": "2.0", "id": 103, "method": "ping"}

                t0 = time.monotonic()
                proc.stdin.write(json.dumps(req_slow) + "\n")
                proc.stdin.write(json.dumps(req_html) + "\n")
                proc.stdin.write(json.dumps(req_ping) + "\n")
                proc.stdin.flush()

                # First two responses MUST be id 102 (HTML) and id 103 (ping) in < 1.5s — NOT waiting 3s for id 101!
                first = json.loads(proc.stdout.readline())
                second = json.loads(proc.stdout.readline())
                dt_fast = time.monotonic() - t0
                self.assertEqual({first["id"], second["id"]}, {102, 103})
                self.assertLess(dt_fast, 1.8, f"Fast UI RPCs were blocked by slow proxy ({dt_fast:.2f}s)")

                # Third response is the timed-out slow proxy returning cleanly with ok=False
                third = json.loads(proc.stdout.readline())
                self.assertEqual(third["id"], 101)
                self.assertFalse(third["result"]["structuredContent"]["ok"])
            finally:
                stop_ev.set()
                try:
                    stall_srv.close()
                except OSError:
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                proc.wait(timeout=8)

    def test_v070_app_edits_and_multi_author_diff_pdf_tools(self) -> None:
        """Verify v0.7.0 app_edits (get / git_blame / clear) and multi_author app_build_diff_pdf."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir()
            pdf = pdir / "main.pdf"
            tex = pdir / "main.tex"
            _make_sample_pdf(pdf)
            tex.write_text(
                "\\documentclass{article}\n\\begin{document}\n\\section{Intro}\nBaseline alpha sentence.\n\\end{document}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-q"], cwd=str(pdir), check=True)
            subprocess.run(["git", "config", "user.name", "Alice"], cwd=str(pdir), check=True)
            subprocess.run(["git", "config", "user.email", "alice@example.com"], cwd=str(pdir), check=True)
            subprocess.run(["git", "add", "main.tex"], cwd=str(pdir), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "Alice baseline"], cwd=str(pdir), check=True)

            # Second commit by Bob adding a new line
            tex.write_text(
                "\\documentclass{article}\n\\begin{document}\n\\section{Intro}\nBaseline alpha sentence.\nBob added empirical verification.\n\\end{document}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "config", "user.name", "Bob"], cwd=str(pdir), check=True)
            subprocess.run(["git", "config", "user.email", "bob@example.com"], cwd=str(pdir), check=True)
            subprocess.run(["git", "add", "main.tex"], cwd=str(pdir), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "Bob empirical line"], cwd=str(pdir), check=True)

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            # 1. git_blame via app_edits discovers BOTH Alice and Bob with distinct colors
            r_blame = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "app_edits", "arguments": {"action": "git_blame", "pdf_path": str(pdf)}},
            })
            assert r_blame is not None and not r_blame["result"]["isError"]
            sc = r_blame["result"]["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertEqual(sc["source"], "git_blame")
            names = {a["user"] for a in sc["authors"]}
            self.assertEqual(names, {"Alice", "Bob"})
            colors = {a["color"] for a in sc["authors"]}
            self.assertEqual(len(colors), 2)

            # 2. Collab ledger persistence read & clear via app_edits
            ep = pdir / ".paper_viewer" / "main.edits.json"
            ep.parent.mkdir(parents=True, exist_ok=True)
            ep.write_text(json.dumps({
                "version": 1,
                "authorColors": {"Alice": "#6aa1ff"},
                "files": {"main.tex": {"4": {"user": "Alice", "color": "#6aa1ff", "ts": 1, "rev": 1}}},
            }), encoding="utf-8")
            r_get = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_edits", "arguments": {"action": "get", "pdf_path": str(pdf)}},
            })
            assert r_get is not None
            self.assertEqual(r_get["result"]["structuredContent"]["authors"][0]["user"], "Alice")

            r_clr = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_edits", "arguments": {"action": "clear", "pdf_path": str(pdf)}},
            })
            assert r_clr is not None
            self.assertEqual(r_clr["result"]["structuredContent"]["authors"], [])

            # 3. Multi-author Diff PDF compilation (when pdflatex is present)
            import shutil as _shutil
            if _shutil.which("pdflatex"):
                r_diff = srv.handle_message({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "app_build_diff_pdf",
                        "arguments": {
                            "pdf_path": str(pdf),
                            "rev_a": "HEAD~1",
                            "rev_b": "WORKTREE",
                            "multi_author": True,
                        },
                    },
                })
                assert r_diff is not None and not r_diff["result"]["isError"]
                dsc = r_diff["result"]["structuredContent"]
                self.assertTrue(dsc["ok"], f"multi_author diff PDF failed: {dsc}")
                self.assertTrue(dsc["multi_author"])
                self.assertEqual(dsc["diff_engine"], "python-multi-author-diff")
                self.assertTrue(any(a["user"] == "Bob" for a in dsc["authors"]))
                self.assertGreaterEqual(dsc["page_count"], 1)

    def test_v080_project_catalog_workspace_auto_switch_and_per_project_memory(self) -> None:
        """Verify v0.8.0 app_list_projects, noise filtering, per-project last paper memory & scan roots."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_container = root / "科研项目"
            proj_a = ws_container / "ProjA"
            proj_b = ws_container / "ProjB"
            empty_tool = ws_container / "ToolOnly"
            extra_container = root / "ExtraPapers"
            proj_c = extra_container / "ProjC"

            for d in (
                proj_a / "paper",
                proj_a / "ref_papers",
                proj_a / "figures",
                proj_b / "manuscript",
                proj_b / "alt_tex",
                empty_tool,
                proj_c / "paper",
            ):
                d.mkdir(parents=True, exist_ok=True)

            pdf_a = proj_a / "paper" / "main_a.pdf"
            _make_sample_pdf(pdf_a)
            (proj_a / "paper" / "main_a.tex").write_text("\\documentclass{article}\\begin{document}A\\end{document}\n", encoding="utf-8")
            _make_sample_pdf(proj_a / "ref_papers" / "noise_ref.pdf")
            _make_sample_pdf(proj_a / "figures" / "fig1_architecture.pdf")

            pdf_b1 = proj_b / "manuscript" / "main_b.pdf"
            pdf_b2 = proj_b / "alt_tex" / "v2.pdf"
            _make_sample_pdf(pdf_b1)
            (proj_b / "manuscript" / "main_b.tex").write_text("\\documentclass{article}\\begin{document}B1\\end{document}\n", encoding="utf-8")
            _make_sample_pdf(pdf_b2)
            (proj_b / "alt_tex" / "v2.tex").write_text("\\documentclass{article}\\begin{document}B2\\end{document}\n", encoding="utf-8")

            pdf_c = proj_c / "paper" / "main_c.pdf"
            _make_sample_pdf(pdf_c)
            (proj_c / "paper" / "main_c.tex").write_text("\\documentclass{article}\\begin{document}C\\end{document}\n", encoding="utf-8")

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            # 1. Open ProjA main_a.pdf then ProjB alt_tex/v2.pdf (each remembers its own last paper)
            r_open_a = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "app_select_paper", "arguments": {"pdf_path": str(pdf_a), "workspace_uris": [proj_a.as_uri()]}},
            })
            assert r_open_a is not None and not r_open_a["result"]["isError"]
            self.assertEqual(r_open_a["result"]["structuredContent"]["active_project_name"], "ProjA")

            r_open_b = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_select_paper", "arguments": {"pdf_path": str(pdf_b2), "workspace_uris": [proj_b.as_uri()]}},
            })
            assert r_open_b is not None and not r_open_b["result"]["isError"]
            self.assertEqual(r_open_b["result"]["structuredContent"]["active_project_name"], "ProjB")

            # 2. Switch workspace back to ProjA -> ProjA pinned first, noise PDFs filtered, EmptyTool excluded, recommended=main_a.pdf
            r_cat_a = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_list_projects", "arguments": {"workspace_uris": [proj_a.as_uri()], "current_pdf": str(pdf_b2)}},
            })
            assert r_cat_a is not None and not r_cat_a["result"]["isError"]
            cat_a = r_cat_a["result"]["structuredContent"]
            self.assertTrue(cat_a["ok"])
            self.assertEqual(cat_a["projects"][0]["name"], "ProjA")
            self.assertTrue(cat_a["projects"][0]["is_current_workspace"])
            proj_names = [p["name"] for p in cat_a["projects"]]
            self.assertIn("ProjB", proj_names)
            self.assertNotIn("ToolOnly", proj_names)
            a_files = [f["file"] for f in cat_a["projects"][0]["papers"]]
            self.assertEqual(a_files, ["main_a.pdf"])
            self.assertEqual(Path(cat_a["recommended_paper"]["pdf_path"]).resolve(), pdf_a.resolve())

            # 3. Switch workspace to ProjB -> recommended restores remembered v2.pdf (is_last=True)!
            r_cat_b = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "app_list_projects", "arguments": {"workspace_uris": [proj_b.as_uri()], "current_pdf": str(pdf_a)}},
            })
            assert r_cat_b is not None
            cat_b = r_cat_b["result"]["structuredContent"]
            self.assertEqual(Path(cat_b["recommended_paper"]["pdf_path"]).resolve(), pdf_b2.resolve())
            self.assertTrue(cat_b["recommended_paper"]["is_last"])

            # 4. Add & remove custom scan root
            r_add = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "app_list_projects", "arguments": {"workspace_uris": [proj_a.as_uri()], "add_root": str(extra_container)}},
            })
            assert r_add is not None and not r_add["result"]["isError"]
            self.assertIn("ProjC", [p["name"] for p in r_add["result"]["structuredContent"]["projects"]])

            r_rem = srv.handle_message({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "app_list_projects", "arguments": {"workspace_uris": [proj_a.as_uri()], "remove_root": str(extra_container)}},
            })
            assert r_rem is not None and not r_rem["result"]["isError"]
            self.assertNotIn("ProjC", [p["name"] for p in r_rem["result"]["structuredContent"]["projects"]])

    def test_v081_open_paper_restore_idempotent_and_nested_git_project_root(self) -> None:
        """Regression test for v0.8.1 modal flash-close (open_paper ping-pong) & nested paper/.git scan root bugs."""
        import paper_collab

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container = root / "科研项目"
            proj_x = container / "ProjX"
            (proj_x / ".harness").mkdir(parents=True)
            (proj_x / "paper" / ".git").mkdir(parents=True)
            (proj_x / "ref_papers").mkdir(parents=True)
            (proj_x / "03_绘图").mkdir(parents=True)
            pdf_x = proj_x / "paper" / "main.pdf"
            _make_sample_pdf(pdf_x)
            (proj_x / "paper" / "main.tex").write_text("\\documentclass{article}\\begin{document}X\\end{document}\n", encoding="utf-8")
            _make_sample_pdf(proj_x / "ref_papers" / "r1.pdf")

            # Sibling project so container has >= 2 subdirs
            proj_y = container / "ProjY"
            (proj_y / "paper").mkdir(parents=True)
            _make_sample_pdf(proj_y / "paper" / "y.pdf")

            # Fake Documents folder containing an empty workspace (must NEVER become an auto scan root!)
            docs_dir = root / "Documents"
            ws_empty = docs_dir / "EmptyWS"
            ws_other = docs_dir / "RandomNotes"
            ws_empty.mkdir(parents=True)
            ws_other.mkdir(parents=True)
            _make_sample_pdf(ws_other / "note.pdf")

            # 1. infer_project_root_for_pdf must resolve nested paper/.git to outermost ProjX
            inferred = paper_collab.infer_project_root_for_pdf(pdf_x)
            self.assertEqual(inferred.resolve(), proj_x.resolve())

            # 2. _is_safe_auto_parent_root must reject Documents AND project dirs like ProjX
            self.assertFalse(paper_collab._is_safe_auto_parent_root(docs_dir))
            self.assertFalse(paper_collab._is_safe_auto_parent_root(proj_x))
            self.assertTrue(paper_collab._is_safe_auto_parent_root(container))

            # 3. open_paper({}) restore call must NOT mutate opened_at in state.json (prevents 3.5s ping-pong loop)
            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            r1 = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf_x)}},
            })
            assert r1 is not None and not r1["result"]["isError"]
            st_before = srv.store.load()
            st_before["recent_papers"][0]["opened_at"] = "2020-01-01 00:00:00"
            srv.store._write_unlocked(st_before)

            r2 = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {}},
            })
            assert r2 is not None and not r2["result"]["isError"]
            st_after = srv.store.load()
            self.assertEqual(
                st_after["recent_papers"][0]["opened_at"],
                "2020-01-01 00:00:00",
                "Read-only open_paper({}) must NOT rewrite opened_at and trigger sidecar polling ping-pong!",
            )

            # 4. Catalog from EmptyWS under Documents must only auto-scan `container`, never Documents or ProjX
            r_cat = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_list_projects", "arguments": {"workspace_uris": [ws_empty.as_uri()]}},
            })
            assert r_cat is not None and not r_cat["result"]["isError"]
            cat = r_cat["result"]["structuredContent"]
            scan_paths = [Path(s["path"]).resolve() for s in cat["scan_roots"]]
            self.assertNotIn(docs_dir.resolve(), scan_paths)
            self.assertNotIn(proj_x.resolve(), scan_paths)
            self.assertIn(container.resolve(), scan_paths)
            proj_names = [p["name"] for p in cat["projects"]]
            self.assertNotIn("paper", proj_names)
            self.assertNotIn("ref_papers", proj_names)
            self.assertNotIn("RandomNotes", proj_names)
            self.assertIn("ProjX", proj_names)

    def test_v082_lan_room_survives_worker_hot_reload_and_reattaches(self) -> None:
        """Regression test for v0.8.2: collab_server survives mcp_server.py hot-reload under Sidecar
        and a brand-new LanRoomManager seamlessly re-attaches via lan_server.json without dropping port/tokens."""
        import os
        import shutil
        import paper_collab

        if not shutil.which("node"):
            self.skipTest("Node.js not installed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir()
            pdf = pdir / "main.pdf"
            _make_sample_pdf(pdf)
            store = root / "lan_data"

            orig_env = os.environ.get("CHENGMEN_SIDECAR_PID")
            os.environ["CHENGMEN_SIDECAR_PID"] = str(os.getpid())
            mgr1 = paper_collab.LanRoomManager()
            mgr2 = paper_collab.LanRoomManager()
            try:
                # 1. Start LAN room under worker #1 (bound to long-lived Sidecar PID)
                r1 = mgr1.start(pdf, port=0, host="127.0.0.1", data_dir=store)
                self.assertTrue(r1.get("ok"), f"start failed: {r1}")
                self.assertTrue(r1.get("running"))
                port1 = int(r1["port"])
                rid1 = r1["room_id"]
                tok1 = r1["owner_token"]
                self.assertGreater(port1, 0)
                self.assertTrue(tok1.startswith("own_"))

                mf_path = store / "lan_server.json"
                self.assertTrue(mf_path.is_file(), "lan_server.json runtime manifest must be written")
                mf = json.loads(mf_path.read_text(encoding="utf-8"))
                self.assertEqual(mf["port"], port1)
                self.assertEqual(mf["parent_pid"], os.getpid())
                pid1 = int(mf["pid"])
                self.assertTrue(paper_collab._is_pid_alive(pid1))

                # 2. Simulate mcp_server.py hot-reload: brand-new LanRoomManager #2 (no self._proc!)
                st2 = mgr2.status(pdf, data_dir=store)
                self.assertTrue(st2.get("running"), f"mgr2 failed to re-attach: {st2}")
                self.assertEqual(int(st2["port"]), port1)
                self.assertEqual(st2["room_id"], rid1)
                self.assertEqual(st2["owner_token"], tok1)

                # Calling start() on mgr2 must reuse the live room instead of respawning
                r2 = mgr2.start(pdf, port=port1, host="127.0.0.1", data_dir=store)
                self.assertTrue(r2.get("running"))
                self.assertEqual(int(r2["port"]), port1)
                self.assertEqual(r2["owner_token"], tok1)
                mf_after = json.loads(mf_path.read_text(encoding="utf-8"))
                self.assertEqual(int(mf_after["pid"]), pid1, "Must NOT respawn collab_server during re-attach")

                # 3. Verify doomed manifest (dead parent_pid) is NOT blindly re-attached
                mgr3 = paper_collab.LanRoomManager()
                dead_store = root / "dead_parent_data"
                dead_store.mkdir()
                (dead_store / "lan_server.json").write_text(
                    json.dumps({
                        "version": 1,
                        "pid": pid1,
                        "parent_pid": 99999999,
                        "host": "127.0.0.1",
                        "port": port1,
                        "admin_token": mf["admin_token"],
                        "rooms": mf["rooms"],
                        "active_pdf": mf["active_pdf"],
                    }),
                    encoding="utf-8",
                )
                st3 = mgr3.status(pdf, data_dir=dead_store)
                self.assertFalse(st3.get("running"), "Must not attach to a server bound to a dead parent Sidecar")

                # 4. Explicit stop() on detached mgr2 cleanly terminates collab_server & cleans manifest
                stop_res = mgr2.stop(data_dir=store)
                self.assertTrue(stop_res.get("ok"))
                self.assertFalse(stop_res.get("running"))
                self.assertFalse(mf_path.exists())
                self.assertFalse((store / "lan_server.pid").exists())
            finally:
                try:
                    mgr2.stop(data_dir=store)
                except Exception:
                    pass
                try:
                    mgr1.stop(data_dir=store)
                except Exception:
                    pass
                if orig_env is None:
                    os.environ.pop("CHENGMEN_SIDECAR_PID", None)
                else:
                    os.environ["CHENGMEN_SIDECAR_PID"] = orig_env

    def test_v083_reanchor_comment_thread_tool(self) -> None:
        """Regression test for v0.8.3: reanchor_thread binds an un-anchored comment to a PDF item/quote/line."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir()
            pdf = pdir / "main.pdf"
            _make_sample_pdf(pdf)

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            # 1. Create an un-anchored whole-paper comment
            r1 = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "app_comments",
                    "arguments": {
                        "action": "create_thread",
                        "pdf_path": str(pdf),
                        "author": "ReviewerA",
                        "text": "Suggested rewrite for Section 2.1.",
                    },
                },
            })
            assert r1 is not None and not r1["result"]["isError"]
            sc1 = r1["result"]["structuredContent"]
            tid = sc1["thread"]["id"]
            self.assertEqual(sc1["thread"]["item_id"], "")
            self.assertEqual(sc1["thread"]["quote"], "")

            # 2. Re-anchor the thread to 2.1-P1 + exact quote + tex line span
            r2 = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "app_comments",
                    "arguments": {
                        "action": "reanchor_thread",
                        "pdf_path": str(pdf),
                        "thread_id": tid,
                        "item_id": "2.1-P1",
                        "tex_rel": "sections/sec2.tex",
                        "line_start": 18,
                        "line_end": 22,
                        "quote": "Direct KV-cache reuse requires identical architectures.",
                    },
                },
            })
            assert r2 is not None and not r2["result"]["isError"]
            th = r2["result"]["structuredContent"]["thread"]
            self.assertEqual(th["id"], tid)
            self.assertEqual(th["item_id"], "2.1-P1")
            self.assertEqual(th["tex_rel"], "sections/sec2.tex")
            self.assertEqual(th["line_start"], 18)
            self.assertEqual(th["line_end"], 22)
            self.assertIn("Direct KV-cache reuse", th["quote"])

            # 3. Verify persistence via fresh list call
            r3 = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "app_comments", "arguments": {"action": "list", "pdf_path": str(pdf)}},
            })
            assert r3 is not None and not r3["result"]["isError"]
            listed = r3["result"]["structuredContent"]["threads"]
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["item_id"], "2.1-P1")

            # 4. Unbind via reanchor_thread with empty anchor clears item_id, tex_rel, lines & quote
            r4 = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "app_comments",
                    "arguments": {
                        "action": "reanchor_thread",
                        "pdf_path": str(pdf),
                        "thread_id": tid,
                        "item_id": "",
                        "tex_rel": "",
                        "quote": "",
                    },
                },
            })
            assert r4 is not None and not r4["result"]["isError"]
            th_un = r4["result"]["structuredContent"]["thread"]
            self.assertEqual(th_un["item_id"], "")
            self.assertEqual(th_un["tex_rel"], "")
            self.assertIsNone(th_un["line_start"])
            self.assertEqual(th_un["quote"], "")

    def test_v090_workspace_isolated_open_and_per_paper_multi_room_sharing(self) -> None:
        """Regression test for v0.9.0: KV2R & Agri windows stay isolated on their own papers,
        and sharing KV2R NEVER leaks into Agri or gets killed when closing Agri."""
        import shutil
        import paper_collab

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_kv = root / "KV2R"
            proj_ag = root / "农业论文项目"
            (proj_kv / "paper").mkdir(parents=True)
            (proj_ag / "paper").mkdir(parents=True)
            pdf_kv = proj_kv / "paper" / "kv2r_main.pdf"
            pdf_ag = proj_ag / "paper" / "agri_main.pdf"
            _make_sample_pdf(pdf_kv)
            _make_sample_pdf(pdf_ag)

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            # 1. Open KV2R in window A, then open Agri in window B (global last_pdf is now Agri)
            r_kv = srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "app_select_paper", "arguments": {"pdf_path": str(pdf_kv), "workspace_uris": [proj_kv.as_uri()]}},
            })
            assert r_kv is not None and not r_kv["result"]["isError"]
            r_ag = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_select_paper", "arguments": {"pdf_path": str(pdf_ag), "workspace_uris": [proj_ag.as_uri()]}},
            })
            assert r_ag is not None and not r_ag["result"]["isError"]

            # 2. Booting a Sidecar in KV2R with workspace_uris MUST restore KV2R's own paper (NOT Agri!)
            r_kv_boot = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"workspace_uris": [proj_kv.as_uri()]}},
            })
            assert r_kv_boot is not None and not r_kv_boot["result"]["isError"]
            self.assertEqual(Path(r_kv_boot["result"]["structuredContent"]["pdf_path"]).resolve(), pdf_kv.resolve())

            # Booting a Sidecar in Agri with workspace_uris MUST restore Agri's own paper (NOT KV2R!)
            r_ag_boot = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"workspace_uris": [proj_ag.as_uri()]}},
            })
            assert r_ag_boot is not None and not r_ag_boot["result"]["isError"]
            self.assertEqual(Path(r_ag_boot["result"]["structuredContent"]["pdf_path"]).resolve(), pdf_ag.resolve())

            # 3. Per-paper LAN room isolation: share KV2R ONLY; Agri must report running=False, server_running=True
            if not shutil.which("node"):
                return
            lan_store = root / "lan_data"
            mgr = paper_collab.LanRoomManager()
            try:
                st_start_kv = mgr.start(pdf_kv, port=0, host="127.0.0.1", data_dir=lan_store)
                self.assertTrue(st_start_kv.get("running"))
                self.assertTrue(st_start_kv.get("current_pdf_shared"))

                st_ag = mgr.status(pdf_ag, data_dir=lan_store)
                self.assertFalse(st_ag.get("running"), "Unshared Agri paper must NOT report running=True")
                self.assertTrue(st_ag.get("server_running"), "Background server serving KV2R is alive")
                self.assertFalse(st_ag.get("current_pdf_shared"))
                self.assertEqual(len(st_ag.get("shared_rooms") or []), 1)
                self.assertEqual(st_ag["shared_rooms"][0]["pdf_name"], "kv2r_main.pdf")

                # Share Agri too on the SAME server -> both shared simultaneously
                st_start_ag = mgr.start(pdf_ag, port=int(st_start_kv["port"]), host="127.0.0.1", data_dir=lan_store)
                self.assertTrue(st_start_ag.get("running"))
                self.assertEqual(int(st_start_ag["port"]), int(st_start_kv["port"]))
                self.assertEqual(len(st_start_ag.get("shared_rooms") or []), 2)

                # Stop ONLY Agri -> KV2R MUST stay shared & running!
                st_stop_ag = mgr.stop(pdf_path=pdf_ag, data_dir=lan_store)
                self.assertFalse(st_stop_ag.get("running"))
                self.assertTrue(st_stop_ag.get("server_running"))
                self.assertEqual(len(st_stop_ag.get("shared_rooms") or []), 1)
                st_kv_still = mgr.status(pdf_kv, data_dir=lan_store)
                self.assertTrue(st_kv_still.get("running"), "KV2R room must remain alive after stopping Agri")

                # Stop last room (KV2R) -> server shuts down completely
                st_stop_kv = mgr.stop(pdf_path=pdf_kv, data_dir=lan_store)
                self.assertFalse(st_stop_kv.get("running"))
                self.assertFalse(st_stop_kv.get("server_running"))
            finally:
                try:
                    mgr.stop(data_dir=lan_store)
                except Exception:
                    pass

    def test_venue_refs_mcp_tools_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir(parents=True)
            pdf, _tex, _zh = _make_sample_paper(pdir, use_paper_viewer_dir=True)

            srv = mcp_server.ChengmenMcpServer(root / "data", host_mode="app")
            srv.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })

            r_get = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "app_get_venue_refs", "arguments": {}},
            })
            self.assertFalse(r_get["result"]["isError"])
            self.assertEqual(r_get["result"]["structuredContent"]["min_ref_papers"], 12)

            r_save = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "app_save_venue_refs",
                    "arguments": {
                        "target_venue": "ICML 2027",
                        "venue_type": "conference",
                        "domain_keywords": ["KV cache", "latent reasoning"],
                        "min_ref_papers": 12,
                        "style_summary": "Benchmark against ICML Best Paper / Spotlight -> Oral.",
                        "papers": [
                            {
                                "title": "ShadowKV: KV Cache in Shadows",
                                "venue": "ICML 2025 Spotlight",
                                "tier": "Spotlight",
                                "year": 2025,
                                "selected": True,
                            }
                        ],
                    },
                },
            })
            self.assertFalse(r_save["result"]["isError"])
            sc = r_save["result"]["structuredContent"]
            self.assertEqual(sc["target_venue"], "ICML 2027")
            self.assertEqual(len(sc["papers"]), 1)
            self.assertEqual(sc["papers"][0]["tier"], "Spotlight")

            # Disallowed non-academic host must fail cleanly with isError=True
            r_bad_dl = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "app_download_venue_ref",
                    "arguments": {
                        "paper": {
                            "title": "Blocked Host",
                            "pdf_url": "https://evil.example.com/bad.pdf",
                        }
                    },
                },
            })
            self.assertTrue(r_bad_dl["result"]["isError"])

    def test_v106_stable_tokens_across_stop_restart_rotate_and_error_extraction(self) -> None:
        """Regression test for v1.0.6:
        - Stopping & reopening a LAN room preserves stable tokens so teammates never hit 403 on host restart;
        - Explicit rotate_tokens revokes old tokens;
        - collab_http_proxy extracts readable error messages (never raw Python dict repr);
        - Sidecar bridge isolates /api/relay into a dedicated fast-lane queue;
        - Viewer JS exposes WS keepalive, silent reconnect, visibility rescue & rotate button cleanly.
        """
        import shutil
        import paper_collab
        import paper_viewer

        bridge_src = (REPO_ROOT / "sidecars" / "paper_viewer" / "sidecar_bridge.js").read_text(encoding="utf-8")
        self.assertIn("MAX_CONCURRENT_RELAY_CALLS", bridge_src)
        self.assertIn("isCollabRelayControlCall", bridge_src)

        html = paper_viewer.render_viewer_html(mode="mcp-app")
        for sym in ("openCollabWebSocket", "scheduleWsReconnect", "rescueCollabConnectionNow", "collabLanRotateBtn"):
            self.assertIn(sym, html)

        if not shutil.which("node"):
            return

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            pdir.mkdir(parents=True)
            pdf = pdir / "stable_v106.pdf"
            _make_sample_pdf(pdf)
            lan_store = root / "lan_data"
            mgr = paper_collab.LanRoomManager()
            try:
                st1 = mgr.start(pdf, port=0, host="127.0.0.1", data_dir=lan_store)
                self.assertTrue(st1.get("running"))
                tok1_owner = st1["owner_token"]
                tok1_editor_link = st1["invite_links"]["editor"]
                rid1 = st1["room_id"]
                self.assertTrue((lan_store / "room_tokens_vault.json").is_file())

                # Stop room completely, then start again: tokens MUST remain identical!
                st_stop = mgr.stop(pdf_path=pdf, data_dir=lan_store)
                self.assertFalse(st_stop.get("running"))
                self.assertFalse(st_stop.get("server_running"))

                st2 = mgr.start(pdf, port=0, host="127.0.0.1", data_dir=lan_store)
                self.assertTrue(st2.get("running"))
                self.assertEqual(st2["room_id"], rid1)
                self.assertEqual(st2["owner_token"], tok1_owner, "Owner token must persist across close & reopen")
                self.assertIn(
                    tok1_editor_link.split("?token=")[1],
                    st2["invite_links"]["editor"],
                    "Editor invite token must persist across close & reopen",
                )

                # Explicit rotate_tokens revokes old token; proxy returns clean string error (not Python dict repr)
                st_rot = mgr.rotate_tokens(pdf, data_dir=lan_store)
                self.assertTrue(st_rot.get("ok"))
                self.assertTrue(st_rot.get("running"))
                self.assertNotEqual(st_rot["owner_token"], tok1_owner)

                room_api = f"http://127.0.0.1:{st_rot['port']}/r/{rid1}/api/room"
                bad_res = paper_collab.collab_http_proxy(room_api, method="GET", token=tok1_owner, timeout=5.0)
                self.assertFalse(bad_res["ok"])
                self.assertEqual(bad_res["status"], 403)
                self.assertEqual(bad_res["error"], "Forbidden: invalid or missing room token")
                self.assertNotIn("{'code'", bad_res["error"])

                good_res = paper_collab.collab_http_proxy(room_api, method="GET", token=st_rot["owner_token"], timeout=5.0)
                self.assertTrue(good_res["ok"])
                self.assertEqual(good_res["status"], 200)

                # Non-idempotent POST must NEVER be retried when IncompleteRead happens after response headers
                import http.client
                post_attempts = 0

                class _FakeResp:
                    status = 200
                    will_close = True
                    def getheader(self, _k: str) -> str:
                        return "close"
                    def read(self) -> bytes:
                        raise http.client.IncompleteRead(b"partial")

                class _FakeConn:
                    sock = None
                    def request(self, *_a: object, **_kw: object) -> None:
                        nonlocal post_attempts
                        post_attempts += 1
                    def getresponse(self) -> _FakeResp:
                        return _FakeResp()
                    def close(self) -> None:
                        pass

                with mock.patch.object(
                    paper_collab,
                    "_borrow_keepalive_conn",
                    side_effect=[(_FakeConn(), True), (_FakeConn(), False)],
                ):
                    inc_res = paper_collab.collab_http_proxy(
                        f"http://127.0.0.1:{st_rot['port']}/r/{rid1}/rpc",
                        method="POST",
                        token=st_rot["owner_token"],
                        payload={"name": "app_comments", "arguments": {"action": "create_thread"}},
                        timeout=5.0,
                    )
                    self.assertFalse(inc_res["ok"])
                    self.assertEqual(post_attempts, 1, "Non-idempotent POST must NOT retry after IncompleteRead")
            finally:
                try:
                    mgr.stop(data_dir=lan_store)
                except Exception:
                    pass

    def test_v110_codex_host_mode_gating_metadata_open_browser_m12_m13_h9(self) -> None:
        import urllib.request
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paper_dir = root / "paper"
            sub_dir = paper_dir / "sections"
            sub_dir.mkdir(parents=True)
            pdf = paper_dir / "main.pdf"
            root_tex = paper_dir / "main.tex"
            sub_tex = sub_dir / "intro.tex"
            sub_tex.write_text("\\section{Introduction}\nLocked paragraph body text.\n", encoding="utf-8")
            root_tex.write_text(
                "\\documentclass{article}\n\\begin{document}\n\\input{sections/intro}\n\\end{document}\n",
                encoding="utf-8",
            )
            doc = pymupdf.open()
            pg = doc.new_page()
            pg.insert_text((72, 72), "Introduction Locked paragraph body text.")
            doc.save(str(pdf))
            doc.close()
            zh = paper_dir / "main_zh.json"
            zh.write_text(
                json.dumps({
                    "file": "main.pdf",
                    "tex": "main.tex",
                    "title_zh": "测试",
                    "items": [{"id": "1-P1", "anchor": "Locked paragraph", "zh": "锁定段", "lines": "sections/intro.tex:L2"}],
                }),
                encoding="utf-8",
            )
            paper_lock.update_locks_for_pdf(
                pdf,
                items=[{"id": "1-P1", "anchor": "Locked paragraph", "zh": "锁定段", "lines": "sections/intro.tex:L2"}],
                action="lock",
                ids=["1-P1"],
                tex_path=root_tex,
            )

            # 1. H8 / v1.1.1 HIGH #4: --host-mode agent hides app_* tools, strips UI _meta, and exposes no UI resources
            srv_agent = mcp_server.ChengmenMcpServer(root / "data_agent", host_mode="agent")
            tlist = srv_agent.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            names = [t["name"] for t in tlist["result"]["tools"]]
            self.assertEqual(names, ["open_paper", "list_paper_locks", "sync_paper_companion"])
            op_def = tlist["result"]["tools"][0]
            self.assertNotIn("_meta", op_def)
            self.assertIn("open_browser", op_def["inputSchema"]["properties"])
            rlist_agent = srv_agent.handle_message({"jsonrpc": "2.0", "id": 101, "method": "resources/list"})
            self.assertEqual(rlist_agent["result"]["resources"], [])

            blocked = srv_agent.handle_message({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "app_update_locks", "arguments": {"action": "unlock", "ids": ["1-P1"]}},
            })
            self.assertIn("error", blocked)
            self.assertEqual(blocked["error"]["code"], -32602)

            # 2. H8 auto-detection: clientInfo.name="codex-cli" without UI extension switches to agent mode
            srv_auto = mcp_server.ChengmenMcpServer(root / "data_auto", host_mode="auto")
            srv_auto.handle_message({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "clientInfo": {"name": "openai-codex", "version": "0.1.0"},
                    "capabilities": {},
                },
            })
            auto_names = [t["name"] for t in srv_auto.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})["result"]["tools"]]
            self.assertEqual(auto_names, ["open_paper", "list_paper_locks", "sync_paper_companion"])

            # 3. H3 companion explicit_zh_path + M13 relative & \input subfile list_paper_locks
            op_res = srv_agent.handle_message({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf)}},
            })
            sc = op_res["result"]["structuredContent"]
            self.assertEqual(sc["explicit_zh_path"], "")
            self.assertTrue(sc["zh_path"].endswith("main_zh.json"))

            # Relative subfile path resolves against last_paper_dir AND finds parent main.locks.json!
            lk_sub = srv_agent.handle_message({
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "list_paper_locks", "arguments": {"pdf_path": "sections/intro.tex"}},
            })
            lk_sc = lk_sub["result"]["structuredContent"]
            self.assertEqual(lk_sc["locked_count"], 1)
            self.assertEqual(lk_sc["locked_ids"], ["1-P1"])

            # 4. H8 open_browser=True spawns & reuses a real local loopback paper_viewer.py
            op_br = srv_agent.handle_message({
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf), "open_browser": True}},
            })
            br_sc = op_br["result"]["structuredContent"]
            self.assertTrue(br_sc["browser_url"].startswith("http://127.0.0.1:"))
            self.assertFalse(br_sc["browser_reused"])
            reg = json.loads((root / "data_agent" / "browser_viewers.json").read_text(encoding="utf-8"))
            br_pid = next(iter(reg.values()))["pid"]
            try:
                with urllib.request.urlopen(f"{br_sc['browser_url']}/api/meta", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                # Second call reuses the exact same port
                op_br2 = srv_agent.handle_message({
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "open_paper", "arguments": {"pdf_path": str(pdf), "open_browser": True}},
                })
                br_sc2 = op_br2["result"]["structuredContent"]
                self.assertEqual(br_sc2["browser_url"], br_sc["browser_url"])
                self.assertTrue(br_sc2["browser_reused"])
            finally:
                for bp in list(srv_agent._browser_procs):
                    try:
                        bp.terminate()
                        bp.wait(timeout=3)
                    except Exception:
                        pass
                try:
                    os.kill(int(br_pid), 15)
                except Exception:
                    pass

            # 5. M12: SVG whose raw UTF-8 fits under MAX_PAGE_RESULT_BYTES but JSON-escaped wire size exceeds it
            #    MUST fall back from raw Tier-1 svg to compressed Tier-2 svg+gzip!
            srv_app = mcp_server.ChengmenMcpServer(root / "data_app", host_mode="app")
            tricky_svg = '<svg>' + ('"' * 600) + '</svg>'
            with mock.patch.object(mcp_server, "MAX_PAGE_RESULT_BYTES", 900), \
                 mock.patch.object(mcp_server.paper_viewer, "render_page_svg_for", return_value=tricky_svg):
                svg_res = srv_app.handle_message({
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "app_get_page_svg", "arguments": {"pdf_path": str(pdf), "page_idx": 0}},
                })
                svg_sc = svg_res["result"]["structuredContent"]
                self.assertEqual(svg_sc["encoding"], "svg+gzip", "Escaped wire-size overflow must fall back to svg+gzip")

            # 6. H9: StateStore retries transient PermissionError without wiping state
            store = mcp_server.StateStore(root / "data_h9")
            store.record_open(pdf, paper_dir, None, title_zh="H9")
            orig_read = Path.read_text
            calls = {"n": 0}
            def flaky_read(self_p: Path, *a, **kw):
                if self_p == store.state_path and calls["n"] < 2:
                    calls["n"] += 1
                    raise PermissionError("transient windows lock")
                return orig_read(self_p, *a, **kw)
            with mock.patch.object(Path, "read_text", flaky_read):
                st_loaded = store.load()
            self.assertEqual(st_loaded["last_pdf"], str(pdf.resolve()))
            self.assertEqual(calls["n"], 2)

            # 7. Internal Sidecar & Collab workers explicitly pass --host-mode app (immune to CHENGMEN_HOST_MODE=agent)
            sc_srv = (REPO_ROOT / "sidecars" / "paper_viewer" / "server.mjs").read_text(encoding="utf-8")
            cb_srv = (REPO_ROOT / "collab_server" / "server.mjs").read_text(encoding="utf-8")
            self.assertIn("'--host-mode', 'app'", sc_srv)
            self.assertIn("'--host-mode', 'app'", cb_srv)

            # 8. Multi-workspace H3 regression: switching Workspace B must NOT drop Workspace A's explicit zh_path
            sb_src = (REPO_ROOT / "sidecars" / "paper_viewer" / "sidecar_bridge.js").read_text(encoding="utf-8")
            self.assertIn("hasZhField", sb_src)
            self.assertIn("zhPath: hasZh", sb_src)

    def test_v111_host_mode_auto_cwd_resolve_corrupt_lock_and_svg_chunk_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dir_a = root / "paper_a"
            dir_b = root / "paper_b"
            dir_a.mkdir()
            dir_b.mkdir()
            pdf_a = dir_a / "a.pdf"
            pdf_b = dir_b / "rel.pdf"
            for p, txt in ((pdf_a, "Paper A body text."), (pdf_b, "Paper B body text.")):
                doc = pymupdf.open()
                pg = doc.new_page()
                pg.insert_text((72, 72), txt)
                doc.save(str(p))
                doc.close()
            (dir_a / "a.tex").write_text("\\documentclass{article}\\begin{document}A\\end{document}\n", encoding="utf-8")
            zh_custom = dir_a / "custom_a_zh.json"
            zh_custom.write_text(
                json.dumps({"file": "a.pdf", "tex": "a.tex", "title_zh": "论文A", "items": []}),
                encoding="utf-8",
            )

            # 1. Inline MCP App UI removed: host_mode='auto' ALWAYS resolves to clean agent mode
            #    (no _meta on open_paper, no ui:// resources) even if client advertises io.modelcontextprotocol/ui.
            srv_ui = mcp_server.ChengmenMcpServer(root / "data_ui", host_mode="auto")
            srv_ui.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "clientInfo": {"name": "chatgpt-desktop", "version": "1.0"},
                    "capabilities": {"extensions": {"io.modelcontextprotocol/ui": {}}},
                },
            })
            ui_tools = srv_ui.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
            self.assertEqual([t["name"] for t in ui_tools], ["open_paper", "list_paper_locks", "sync_paper_companion"])
            self.assertNotIn("_meta", ui_tools[0])
            ui_res = srv_ui.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})["result"]["resources"]
            self.assertEqual(ui_res, [])

            # Without UI extension -> agent mode also strips _meta and resources
            srv_codex = mcp_server.ChengmenMcpServer(root / "data_codex", host_mode="auto")
            srv_codex.handle_message({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "clientInfo": {"name": "codex-cli", "version": "1.0"},
                    "capabilities": {},
                },
            })
            codex_tools = srv_codex.handle_message({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})["result"]["tools"]
            self.assertEqual([t["name"] for t in codex_tools], ["open_paper", "list_paper_locks", "sync_paper_companion"])
            self.assertNotIn("_meta", codex_tools[0])
            self.assertEqual(
                srv_codex.handle_message({"jsonrpc": "2.0", "id": 6, "method": "resources/list"})["result"]["resources"],
                [],
            )

            # 2. HIGH #6 & LOW #23: CWD relative pdf_path takes precedence over stale last_paper_dir,
            #    and workspace restore preserves explicit zh_path
            ws_uri = dir_a.resolve().as_uri()
            op_a = srv_ui.handle_message({
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "open_paper",
                    "arguments": {"pdf_path": str(pdf_a), "zh_path": str(zh_custom), "workspace_uris": [ws_uri]},
                },
            })
            self.assertEqual(Path(op_a["result"]["structuredContent"]["zh_path"]).resolve(), zh_custom.resolve())

            orig_cwd = os.getcwd()
            try:
                os.chdir(dir_b)
                op_rel = srv_ui.handle_message({
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "open_paper", "arguments": {"pdf_path": "rel.pdf"}},
                })
                self.assertEqual(Path(op_rel["result"]["structuredContent"]["pdf_path"]).resolve(), pdf_b.resolve())
            finally:
                os.chdir(orig_cwd)

            # Restoring Workspace A via workspace_uris brings back explicit zh_custom
            op_restore = srv_ui.handle_message({
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "open_paper", "arguments": {"workspace_uris": [ws_uri]}},
            })
            self.assertEqual(Path(op_restore["result"]["structuredContent"]["zh_path"]).resolve(), zh_custom.resolve())

            # 3. MED #12: corrupted .locks.json MUST surface corrupted=True and warnings in list_paper_locks
            pv_dir = dir_a / ".paper_viewer"
            pv_dir.mkdir(exist_ok=True)
            (pv_dir / "a.locks.json").write_text("{corrupt json", encoding="utf-8")
            lk_res = srv_ui.handle_message({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "list_paper_locks", "arguments": {"pdf_path": str(pdf_a)}},
            })
            lk_sc = lk_res["result"]["structuredContent"]
            self.assertTrue(lk_sc.get("corrupted"), f"Expected corrupted=True, got: {lk_sc}")
            self.assertTrue(lk_sc.get("warnings"), f"Expected warnings for corrupted lock file, got: {lk_sc}")

            # 4. MED #13: app_get_page_svg_chunk rejects stale chunk_id mismatch instead of serving mismatched bytes
            big_svg = "<svg>" + ("A" * 4000) + "</svg>"
            with mock.patch.object(mcp_server.paper_viewer, "render_page_svg_for", return_value=big_svg):
                chk_res = srv_ui.handle_message({
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "app_get_page_svg_chunk",
                        "arguments": {"pdf_path": str(pdf_a), "page_idx": 0, "chunk_id": "stale_wrong_id", "chunk_idx": 0},
                    },
                })
            self.assertTrue(
                "error" in chk_res or chk_res.get("result", {}).get("isError"),
                f"Expected error on chunk_id mismatch, got: {chk_res}",
            )

            # 5. MED #11: _advisory_file_lock raises TimeoutError instead of silently yielding unlocked
            lock_p = root / "state.lock"
            lock_p.write_text("99999:0\n", encoding="ascii")
            with self.assertRaises(TimeoutError):
                with mcp_server._advisory_file_lock(lock_p, timeout=0.2, stale_sec=60.0):
                    pass

    def test_v113_clipboard_rpc_and_unhashable_resource_uri(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srv_app = mcp_server.ChengmenMcpServer(root / "data_app", host_mode="app")
            srv_agent = mcp_server.ChengmenMcpServer(root / "data_agent", host_mode="auto")

            # 1. app_copy_clipboard is exposed ONLY in --host-mode app and blocked in external auto/agent mode
            with mock.patch.object(
                mcp_server.paper_viewer,
                "copy_text_to_os_clipboard",
                return_value={"ok": True, "method": "mock"},
            ) as m_copy:
                ok_resp = srv_app.handle_message({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "app_copy_clipboard", "arguments": {"text": "2.1-P1 (sec.tex:L10)"}},
                })
                self.assertFalse(ok_resp["result"].get("isError"))
                self.assertEqual(ok_resp["result"]["structuredContent"], {"ok": True, "method": "mock"})
                m_copy.assert_called_once_with("2.1-P1 (sec.tex:L10)")

            blocked = srv_agent.handle_message({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "app_copy_clipboard", "arguments": {"text": "blocked"}},
            })
            self.assertIn("error", blocked)
            self.assertEqual(blocked["error"]["code"], -32602)

            # 2. Unhashable non-string uri in resources/read returns -32002 (NOT -32603 TypeError)
            for bad_uri in (["ui://chengmen/viewer.html"], {"uri": "chengmen://viewer.html"}, 123, None):
                bad_r = srv_app.handle_message({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "resources/read",
                    "params": {"uri": bad_uri},
                })
                self.assertEqual(bad_r["error"]["code"], -32002, f"Expected -32002 for uri={bad_uri!r}, got {bad_r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

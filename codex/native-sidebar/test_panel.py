"""Offline protocol checks using a synthetic, single-page paper."""
import base64
import gzip
import json
import tempfile
import unittest
from pathlib import Path
import pymupdf
from panel import Panel, URI, MIME, LEGACY_URI
import paper_viewer


class PanelTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.server = Panel(self.root, host_mode="app")

    def call(self, method, **params):
        return self.server.handle_message(
            dict(jsonrpc="2.0", id=1, method=method, params=params)
        )

    def test_refresh_preserves_transport(self):
        names = {t["name"]: t for t in self.call("tools/list")["result"]["tools"]}
        update = names["app_updater"]
        self.assertIn("panel_refresh", update["inputSchema"]["properties"]["action"]["enum"])
        self.assertEqual(update["_meta"]["ui"]["visibility"], ["app"])
        result = self.call("tools/call", name="app_updater", arguments={"action":"panel_refresh"})
        payload = result["result"]["structuredContent"]
        html = gzip.decompress(base64.b64decode(payload["html_gz"])).decode("utf-8")
        self.assertEqual(payload["version"], paper_viewer._VIEWER_UI_VERSION)
        self.assertIn('id="chengmen-view"', html)
        self.assertNotIn("window.__cmPanel = {", html)
        self.assertIn("window.__cmPanel = {", self.server._read_ui_html())

    def test_entrypoint(self):
        tools = self.call("tools/list")["result"]["tools"]
        opener = next(t for t in tools if t["name"] == "open_paper")
        meta = opener["_meta"]
        self.assertEqual(meta["ui"]["resourceUri"], URI)
        self.assertIn({"type": "thread"}, meta["openai/ui"]["entrypoints"])
        self.assertNotIn("open_browser", opener["inputSchema"]["properties"])
        resource = self.call("resources/read", uri=URI)["result"]["contents"][0]
        self.assertEqual(resource["mimeType"], MIME)
        self.assertIn("__CHENGMEN_MCP_BRIDGE__", resource["text"])
        self.assertIn("error", self.call("resources/read", uri="ui://other"))

    def test_chat_and_menu_share_one_native_resource(self):
        direct = Panel(self.root, host_mode="app", direct=True)
        result = direct.handle_message(
            dict(jsonrpc="2.0", id=5, method="tools/list", params={})
        )["result"]
        opener = next(t for t in result["tools"] if t["name"] == "open_paper")
        self.assertNotIn("entrypoints", opener["_meta"]["openai/ui"])
        self.assertEqual(opener["_meta"]["ui"]["resourceUri"], URI)
        self.assertEqual(
            opener["_meta"]["openai/ui"]["preferredDisplayMode"], "fullscreen"
        )
        self.test_entrypoint()

    def test_upgrade_guard(self):
        from install import standard_entry

        legacy = dict(
            command="python", args=["-B", "/tools/chengmen-paper-viewer/mcp_server.py"]
        )
        self.assertTrue(standard_entry(legacy))
        self.assertFalse(standard_entry(dict(legacy, enabled=False)))
        self.assertFalse(standard_entry(dict(legacy, env={"CUSTOM": "1"})))
        self.assertFalse(standard_entry(dict(legacy, args=["/another/mcp_server.py"])))

    def test_codex_svg_transport_is_scoped(self):
        shared = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js="")
        self.assertNotIn("codexVectorURL", shared)
        self.assertIn("URL.createObjectURL(new Blob([svgRes.svg]", shared)
        for uri in (URI, LEGACY_URI):
            item = self.call("resources/read", uri=uri)["result"]["contents"][0]
            self.assertEqual(item["uri"], uri)
            html = item["text"]
            self.assertEqual(html.count("await codexVectorURL(svgRes.svg)"), 2)
            self.assertNotIn("URL.createObjectURL(new Blob([svgRes.svg]", html)
            self.assertIn("return codexVectorURL(ab)", html)
            self.assertIn("decodeGzipBase64ToBlobUrl(fullGzB64", html)
            self.assertIn("reader.readAsDataURL(new Blob([bytes]", html)
            self.assertIn("app_get_page_png", html)
        self.assertEqual(
            shared, paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js="")
        )

    def test_recompile_sync_keeps_current_panel(self):
        tools = {t["name"]: t for t in self.call("tools/list")["result"]["tools"]}
        self.assertIn("new tab", tools["open_paper"]["description"])
        self.assertNotIn("resourceUri", tools["sync_paper_companion"].get("_meta", {}).get("ui", {}))
        pdf = self.root / "main.pdf"
        zh = self.root / "main_zh.json"
        args = {"pdf_path": str(pdf), "zh_path": str(zh)}

        def rebuild(n):
            with pymupdf.open() as doc:
                for _ in range(n):
                    doc.new_page().insert_text((60, 160), f"Revision {n} is ready.")
                pdf.write_bytes(doc.tobytes())
            item = dict(id="P1", anchor=f"Revision {n}", zh=f"第{n}版。")
            zh.write_text(json.dumps(dict(file=pdf.name, items=[item])), encoding="utf-8")

        def tool(name):
            result = self.call("tools/call", name=name, arguments=args)["result"]
            self.assertFalse(result.get("isError"), result.get("content"))
            return result["structuredContent"]

        rebuild(1)
        tool("open_paper")
        state = self.server.store.load()
        self.server._ensure_browser_viewer = lambda *a: self.fail("Launched a browser")
        self.server._handlers["open_paper"] = lambda *a: self.fail("Reopened the panel")
        for n in (2, 3, 4):
            rebuild(n)
            self.assertEqual(tool("sync_paper_companion")["pdf_matched_count"], 1)
            self.assertEqual(tool("app_get_meta")["page_count"], n)
            self.assertEqual(tool("app_get_zh")["items"][0]["zh"], f"第{n}版。")
            self.assertEqual(self.server.store.load(), state)

    def test_open(self):
        pdf = self.root / "sample.pdf"
        with pymupdf.open() as doc:
            doc.new_page().insert_text((60, 60), "Panel smoke test")
            doc.save(pdf)

        def no_browser(*args, **kwargs):
            self.fail("Unexpected browser fallback")

        self.server._ensure_browser_viewer = no_browser
        for arguments in [{"pdf_path": str(pdf), "open_browser": True}, {}]:
            result = self.call("tools/call", name="open_paper", arguments=arguments)[
                "result"
            ]
            self.assertFalse(result.get("isError"), result.get("content"))
            self.assertIn("sample.pdf", result["content"][0]["text"])
            self.assertNotIn("browser_url", result["structuredContent"])


if __name__ == "__main__":
    unittest.main()

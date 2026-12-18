"""Offline protocol checks using a synthetic, single-page paper."""
import tempfile
import unittest
from pathlib import Path
import pymupdf
from panel import Panel, URI, MIME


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

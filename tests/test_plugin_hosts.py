"""Exercise the shipped host configurations from outside the checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import mcp_server
import paper_updater
from scripts.build_release import build_release


class PluginHosts(unittest.TestCase):
    def test_panel_worker_handoff_and_failed_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_release(out_dir=root)
            with zipfile.ZipFile(next(root.glob("*.zip"))) as bundle:
                bundle.extractall(root)
            script = root / "codex/native-sidebar/panel.py"
            env = dict(os.environ, CHENGMEN_PANEL_DATA=str(root / "state"))
            with subprocess.Popen(
                [sys.executable, "-X", "utf8", "-B", str(script)],
                cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                encoding="utf-8",
            ) as proc:
                def request(method, **params):
                    packet = dict(jsonrpc="2.0", id=1, method=method, params=params)
                    proc.stdin.write(json.dumps(packet) + "\n")
                    proc.stdin.flush()
                    return json.loads(proc.stdout.readline())

                def version():
                    return request("initialize")["result"]["serverInfo"]["version"]

                def refresh():
                    return request("tools/call", name="app_updater", arguments={"action": "panel_refresh"})

                original = version()
                code = script.read_bytes()
                script.write_text("raise SystemExit(1)\n", encoding="utf-8")
                self.assertIn("error", refresh())
                self.assertEqual(version(), original)
                script.write_bytes(code)
                manifest = root / "plugin.json"
                meta = json.loads(manifest.read_text(encoding="utf-8"))
                meta["version"] = "9.9.9"
                manifest.write_text(json.dumps(meta), encoding="utf-8")
                payload = refresh()["result"]["structuredContent"]
                self.assertEqual(payload["version"], "9.9.9")
                self.assertTrue(payload["html_gz"])
                self.assertEqual(version(), "9.9.9")

    def test_packaged_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_release(out_dir=root)
            plugin = root / ".agents/plugins/chengmen-paper-viewer"
            with zipfile.ZipFile(next(root.glob("*.zip"))) as bundle:
                bundle.extractall(plugin)
            market = plugin.parent / "marketplace.json"
            other = {"name": "other", "source": {"path": "./example"}}
            market.write_text(json.dumps({"plugins": [other], "custom": True}))
            command = [sys.executable, "-B", str(plugin / "scripts/register_codex.py"),
                       str(plugin), str(root / "codex data")]
            for _ in range(2):
                subprocess.run(command, check=True, cwd=root, capture_output=True)
            catalog = json.loads(market.read_text(encoding="utf-8"))
            self.assertTrue(catalog["custom"])
            previous, entry = catalog["plugins"]
            self.assertEqual(previous, other)
            self.assertEqual(root / entry["source"]["path"], plugin)

            for filename in (".mcp.json", "mcp_config.json"):
                with self.subTest(filename=filename):
                    cfg = json.loads((plugin / filename).read_text(encoding="utf-8"))
                    panel = filename == ".mcp.json"
                    server = cfg["mcpServers"]["chengmen_panel" if panel else "chengmen_viewer"]
                    args = [arg.replace("${PLUGIN_ROOT}", str(plugin))
                               .replace("${PLUGIN_DATA}", str(root / "ag data"))
                            for arg in server["args"]]
                    env = dict(os.environ)
                    env.pop("CHENGMEN_VIEWER_UI", None)
                    env.update(server.get("env", {}))
                    if panel:
                        self.assertEqual(Path(env["CHENGMEN_PANEL_DATA"]), root / "codex data")
                    messages = [
                        ("initialize", {"protocolVersion": "2025-03-26"}),
                        ("tools/list", {}),
                        ("tools/call", {"name": "app_get_state", "arguments": {}}),
                    ]
                    payload = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
                                      for i, (m, p) in enumerate(messages))
                    proc = subprocess.run(
                        [server["command"], *args], input=payload, cwd=server.get("cwd", root),
                        env=env, encoding="utf-8", capture_output=True, timeout=30, check=True,
                    )
                    replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
                    tools = replies[1]["result"]["tools"]
                    if panel:
                        self.assertIn("resources", replies[0]["result"]["capabilities"])
                        self.assertIn("ui", tools[0]["_meta"])
                        self.assertIn("result", replies[2])
                        continue
                    self.assertNotIn("resources", replies[0]["result"]["capabilities"])
                    self.assertEqual([t["name"] for t in tools],
                                     ["open_paper", "list_paper_locks", "sync_paper_companion"])
                    self.assertEqual(replies[2]["error"]["code"], -32602)

            before = paper_updater.get_local_ui_hash(plugin)
            self.assertTrue(before)
            css = plugin / "chengmen/ui/viewer.css"
            css.write_bytes(css.read_bytes() + b"\n/* changed */")
            self.assertNotEqual(before, paper_updater.get_local_ui_hash(plugin))
            css.unlink()
            with self.assertRaisesRegex(ValueError, "viewer.css"):
                paper_updater._preflight_validate_unpacked(plugin, paper_updater.get_local_version(plugin))
            market.write_text("{invalid")
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(command, check=True, cwd=root, capture_output=True)
            self.assertEqual(market.read_text(), "{invalid")

    def test_browser_preference_is_overridable(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CHENGMEN_VIEWER_UI="browser"):
            server = mcp_server.ChengmenMcpServer(Path(tmp))
            with patch.object(server, "_build_open_result") as build:
                server._tool_open_paper({})
                build.assert_called_with({"open_browser": True}, allow_empty=True)
                server._tool_open_paper({"open_browser": False})
                build.assert_called_with({"open_browser": False}, allow_empty=True)

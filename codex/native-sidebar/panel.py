"""Codex thread panel for Chengmen. Bridge from upstream 680e01f."""
import os
import sys
import gzip
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import base64
import copy
from pathlib import Path

HERE = Path(__file__).resolve().parent


def supervise():
    """Keep the MCP transport open while switching the Python worker in place."""
    worker = None
    output_lock = threading.Lock()
    command = [sys.executable, "-X", "utf8", "-B", str(HERE / "panel.py"), "--worker"]
    if "--direct" in sys.argv:
        command.append("--direct")

    def emit(packet):
        with output_lock:
            sys.stdout.buffer.write(packet)
            sys.stdout.buffer.flush()

    def forward(child):
        # Drain in-flight replies from retiring workers without mixing JSON lines.
        with child.stdout:
            for packet in child.stdout:
                emit(packet)
        child.wait()

    def start(child):
        thread = threading.Thread(target=forward, args=(child,))
        thread.start()
        return child

    def prepare(line, request_id):
        # Only the read-only refresh request goes to the new worker before handoff.
        candidate = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            candidate.stdin.write(line)
            candidate.stdin.flush()
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    reply = pool.submit(candidate.stdout.readline).result(timeout=15)
                except TimeoutError:
                    candidate.kill()
                    raise
            message = json.loads(reply)
            data = message["result"]["structuredContent"]
            if message["id"] != request_id or not data.get("html_gz") or not data.get("version"):
                raise ValueError("Invalid panel response")
            return candidate, reply
        except Exception:
            candidate.kill()
            candidate.wait()
            candidate.stdin.close()
            candidate.stdout.close()
            raise

    try:
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
                params = msg.get("params") or {}
                refresh = ("id" in msg and msg.get("method") == "tools/call"
                           and params.get("name") == "app_updater"
                           and params.get("arguments", {}).get("action") == "panel_refresh")
            except (AttributeError, ValueError):
                refresh = False
            if refresh:
                try:
                    candidate, reply = prepare(line, msg["id"])
                except (OSError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
                    error = {"code": -32603, "message": "新版后台启动失败，已保留原连接，请稍后重试"}
                    emit((json.dumps({"jsonrpc":"2.0","id":msg["id"],"error":error}) + "\n").encode())
                    continue
                if worker is not None:
                    worker.stdin.close()
                worker = start(candidate)
                emit(reply)
                continue
            if worker is None or worker.poll() is not None:
                worker = start(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
            worker.stdin.write(line)
            worker.stdin.flush()
    finally:
        if worker is not None:
            worker.stdin.close()


if __name__ == "__main__" and "--worker" not in sys.argv:
    supervise()
    sys.exit(0)

sys.path.insert(0, str(HERE.parents[1]))
import paper_viewer
import mcp_server as cm

LEGACY_URI = "ui://chengmen/codex-panel-v115.html"
URI = "ui://chengmen/codex-panel-vector-v117.html"
TITLE = "Chengmen 论文双语阅读器"
MIME = "text/html;profile=mcp-app"
ICON = (
    "data:image/svg+xml;base64,"
    + base64.b64encode((HERE.parents[1] / "assets" / "logo.svg").read_bytes()).decode()
)
RESOURCE = dict(uri=URI, name=TITLE, mimeType=MIME)
MODES = dict(availableDisplayModes=["fullscreen"], preferredDisplayMode="fullscreen")
TOOLS = copy.deepcopy(cm.TOOL_DEFINITIONS)
for tool in TOOLS:
    if tool["name"] == "app_updater":
        tool["inputSchema"]["properties"]["action"]["enum"].append("panel_refresh")
    if tool["name"] == "open_paper":
        tool.update(
            title=TITLE,
            icons=[dict(src=ICON, mimeType="image/svg+xml")],
            description=(
                "Open a Codex side panel only when explicitly asked to open a paper. "
                "Each call can create a new tab. Never call to refresh, compile or verify. "
                "Existing panels refresh automatically. Use sync_paper_companion for validation. "
                "With no arguments resume the last paper. Verify panel visibility before reporting it open. "
                "If visibility is unknown, do not repeat the call. Ask the user to expand the app card."
            ),
            _meta={
                "ui": {"resourceUri": URI},
                "openai/ui": {"entrypoints": [{"type": "thread"}], **MODES},
            },
        )
        tool["inputSchema"]["properties"].pop("open_browser", None)


def codex_svg_html(html):
    """Use SVG image data URLs only in Codex, where img-src can exclude blob:."""
    marker = "async function decodeGzipBase64ToBlobUrl("
    helper = """
    function codexVectorURL(bytes) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(new Blob([bytes], {type: 'image/svg+xml'}));
      });
    }
    """
    # Change the decoded bytes after chunk reassembly, leaving other MIME types alone.
    html = html.replace(marker, helper + marker, 1)
    blob = "const blobUrl = URL.createObjectURL(new Blob([ab], { type: mimeType }));"
    html = html.replace(
        blob,
        "if (mimeType.startsWith('image/svg+xml')) return codexVectorURL(ab);\n      "
        + blob,
        1,
    )
    # Raw pages and diff pages. Data URLs are owned by the image element and
    # must not be kept alive in the shared viewer's object URL registry.
    raw = "URL.createObjectURL(new Blob([svgRes.svg], { type: 'image/svg+xml;charset=utf-8' }))"
    for name in ("src", "blobUrl"):
        html = html.replace(
            f"{name} = {raw};\n          activeBlobUrls.add({name});",
            f"{name} = await codexVectorURL(svgRes.svg);",
        )
    return html


class Panel(cm.ChengmenMcpServer):
    def __init__(self, *args, direct=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.direct = direct
        self.tools = copy.deepcopy(TOOLS)
        if direct:
            # Keep one manual menu item even when both servers are installed.
            opener = next(t for t in self.tools if t["name"] == "open_paper")
            opener["_meta"]["openai/ui"].pop("entrypoints")

    def _tool_app_updater(self, args):
        if args.get("action") != "panel_refresh":
            return super()._tool_app_updater(args)
        html = self._read_ui_html(refresh=True)
        payload = base64.b64encode(gzip.compress(html.encode("utf8"))).decode("ascii")
        if len(payload) > 800 * 1024:
            raise ValueError("新版界面超出面板传输上限")
        return self._tool_ok("Panel update", {
            "version": paper_viewer._VIEWER_UI_VERSION,
            "hash": paper_viewer._VIEWER_UI_HASH,
            "html_gz": payload,
        })

    @staticmethod
    def _read_ui_html(refresh=False):
        bridge = "" if refresh else (HERE / "mcp_bridge.js").read_text(encoding="utf-8")
        if not refresh:
            if not bridge.strip():
                raise RuntimeError("Missing Codex bridge")
            bridge += "\n" + (HERE / "hot_reload.js").read_text(encoding="utf8")
        html = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js=bridge)
        html = codex_svg_html(html)
        # Scope the viewer separately from the host transport. Only the last script
        # belongs to the viewer. Each mount owns its listeners, timers and observers.
        prefix, marker, body = html.rpartition("<script>")
        code, end, tail = body.rpartition("</script>")
        if not marker or not end or "const VIEWER_MODE" not in code:
            raise RuntimeError("Missing viewer entry point")
        for target in ("window", "document"):
            code = code.replace(target + ".addEventListener(", "scope.listen(" + target + ", ")
        code = code.replace("window.__CHENGMEN_MCP_BRIDGE__ || null", "scope.bridge")
        html = (prefix + '<script id="chengmen-view">window.__cmPanel.mount(scope => {\n'
                'const {setTimeout, setInterval, requestAnimationFrame, ResizeObserver, IntersectionObserver} = scope;\n'
                + code + '\nscope.disposeView = () => { fileSwitchEpoch++; revokeAllBlobUrls(); };\n'
                '});</script>' + tail)
        if not 0 < len(html.encode("utf-8")) < cm.MAX_HTML_BYTES:
            raise RuntimeError("Invalid panel resource. Run install.py again.")
        return html

    def handle_message(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "resources/read" and isinstance(params, dict):
            if params.get("uri") not in (URI, LEGACY_URI):
                return self._jsonrpc_error(msg.get("id"), -32002, "Unknown panel")
            msg = {**msg, "params": {**params, "uri": cm.INTERNAL_VIEWER_RESOURCE_URI}}
        if (
            method == "tools/call"
            and isinstance(params, dict)
            and params.get("name") == "open_paper"
        ):
            args = params.get("arguments") or {}
            if isinstance(args, dict):
                msg = {
                    **msg,
                    "params": {**params, "arguments": {**args, "open_browser": False}},
                }
        reply = super().handle_message(msg)
        if not reply or "result" not in reply:
            return reply
        result = reply["result"]
        if method == "initialize":
            result["serverInfo"].update(
                name="chengmen-direct" if self.direct else "chengmen-panel", title=TITLE
            )
        elif method == "tools/list":
            result["tools"] = self.tools
        elif method == "resources/list":
            result["resources"] = [RESOURCE]
        elif method == "resources/read":
            item = result["contents"][0]
            item.update(uri=params["uri"], mimeType=MIME, _meta={"openai/ui": MODES})
            item["text"] = (
                item["text"]
                .replace("请在 Antigravity 中通过 open_paper 打开", "请从 Codex 会话侧栏重新打开")
                .replace("切换 Antigravity 项目窗口时自动记住各自上次阅读的论文。", "选择论文后可从侧栏再次打开。")
                .replace("</head>", '<link rel="icon" href="' + ICON + '"></head>', 1)
            )
        return reply


if __name__ == "__main__":
    sys.exit(
        Panel(
            Path(os.environ.get("CHENGMEN_PANEL_DATA") or Path.home() / ".chengmen_paper_viewer"),
            host_mode="app",
            direct="--direct" in sys.argv[1:],
        ).serve_stdio()
    )

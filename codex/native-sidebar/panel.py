"""Codex thread panel for Chengmen. Bridge from upstream 680e01f."""
import os
import sys
import base64
import copy
from pathlib import Path

HERE = Path(__file__).resolve().parent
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

    @staticmethod
    def _read_ui_html():
        bridge = (HERE / "mcp_bridge.js").read_text(encoding="utf-8")
        html = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js=bridge)
        html = codex_svg_html(html)
        if not bridge.strip() or not 0 < len(html.encode("utf-8")) < cm.MAX_HTML_BYTES:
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

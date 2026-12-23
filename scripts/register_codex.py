"""Register a local Chengmen plugin for Codex from any supported installer."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def write_json(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        tmp = Path(stream.name)
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def register(plugin: Path, data_dir: Path) -> Path:
    plugin = plugin.resolve()
    folder = plugin.parent
    market = folder / "marketplace.json"
    # A personal or repository marketplace lives two levels below its root.
    root = folder.parent.parent if folder.parts[-2:] == (".agents", "plugins") else folder
    config = json.loads(market.read_text(encoding="utf-8-sig")) if market.exists() else {}
    if not isinstance(config, dict) or not isinstance(config.get("plugins", []), list):
        raise ValueError(f"Invalid marketplace structure in {market}")
    config.setdefault("name", "local-plugins")
    config.setdefault("interface", {"displayName": "Local Plugins"})
    entries = config.setdefault("plugins", [])
    name = "chengmen-paper-viewer"
    entry = next((p for p in entries if p.get("name") == name), None)
    if entry is None:
        entry = {"name": name}
        entries.append(entry)
    entry["source"] = {"source": "local", "path": "./" + plugin.relative_to(root).as_posix()}
    entry.setdefault("policy", {"installation": "AVAILABLE", "authentication": "ON_INSTALL"})
    entry.setdefault("category", "Productivity")

    mcp_path = plugin / ".mcp.json"
    mcp = json.loads(mcp_path.read_text(encoding="utf-8-sig"))
    server = mcp["mcpServers"]["chengmen_panel"]
    server.update(
        command=sys.executable,
        cwd=plugin.as_posix(),
        args=["-X", "utf8", "-B", (plugin / "codex/native-sidebar/panel.py").as_posix()],
        env={**server.get("env", {}), "CHENGMEN_PANEL_DATA": data_dir.resolve().as_posix()},
    )
    write_json(mcp_path, mcp)
    write_json(market, config)
    return market


if __name__ == "__main__":
    register(Path(sys.argv[1]), Path(sys.argv[2]))

"""Build and register an isolated Codex marketplace without changing the host plugin."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MARKET = "chengmen-sidebar"
NAME = "chengmen-paper-viewer"


def write_json(path, data):
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def prepare(home, python):
    market = home / "local-marketplaces" / MARKET
    plugin = market / "plugins" / NAME
    index = market / ".agents" / "plugins"
    index.mkdir(parents=True, exist_ok=True)
    (plugin / ".codex-plugin").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HERE / "plugin.json", plugin / ".codex-plugin" / "plugin.json")
    shutil.copyfile(ROOT / "assets" / "logo.svg", plugin / "logo.svg")
    for path in (ROOT / "skills").glob("*/SKILL.md"):
        target = plugin / "skills" / path.parent.name
        target.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target / "SKILL.md")
    server = {
        "command": str(python),
        "args": ["-X", "utf8", "-B", str(HERE / "panel.py")],
    }
    write_json(plugin / ".mcp.json", {"mcpServers": {"chengmen_panel": server}})
    entry = {
        "name": NAME,
        "source": {"source": "local", "path": "./plugins/" + NAME},
        "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        "category": "Productivity",
    }
    write_json(
        index / "marketplace.json",
        {
            "name": MARKET,
            "interface": {"displayName": "Chengmen Sidebar"},
            "plugins": [entry],
        },
    )
    return market


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--codex", default="codex", help="Codex executable with plugin support"
    )
    args = parser.parse_args()
    candidates = [shutil.which(args.codex)]
    if os.name == "nt" and args.codex == "codex":
        # Prefer the desktop CLI over older npm shims on PATH.
        ps = shutil.which("powershell.exe")
        if ps:
            result = subprocess.run(
                [
                    ps,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-AppxPackage OpenAI.Codex | Select-Object -First 1).InstallLocation",
                ],
                capture_output=True,
                text=True,
                errors="replace",
            )
            root = result.stdout.strip()
            if root:
                candidates.insert(
                    0, str(Path(root) / "app" / "resources" / "codex.exe")
                )
    for cli in candidates:
        if not cli or not Path(cli).is_file():
            continue
        probe = subprocess.run(
            [cli, "plugin", "marketplace", "add", "--help"], capture_output=True
        )
        if probe.returncode == 0 and b"marketplace add" in probe.stdout:
            break
    else:
        parser.error("Use --codex with a CLI supporting codex plugin marketplace add.")
    home = (
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        .expanduser()
        .resolve()
    )
    env_dir = home / "chengmen-sidebar" / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(env_dir)], check=True)
    python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [str(python), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")],
        check=True,
    )
    subprocess.run(
        [str(python), "-B", str(HERE / "test_panel.py")], cwd=HERE, check=True
    )
    market = prepare(home, python)
    subprocess.run([cli, "plugin", "marketplace", "add", str(market)], check=True)
    subprocess.run([cli, "plugin", "add", NAME + "@" + MARKET], check=True)
    subprocess.run([cli, "mcp", "get", "chengmen_panel"], check=True)
    print("Restart Codex and open Chengmen from the conversation panel menu.")


if __name__ == "__main__":
    main()

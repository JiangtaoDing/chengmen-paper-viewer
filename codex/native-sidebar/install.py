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
    cli = shutil.which(args.codex)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not cli or not npm:
        parser.error(
            "Install Node.js/npm and a Codex CLI with plugin support, or specify --codex."
        )
    subprocess.run(
        [cli, "plugin", "marketplace", "add", "--help"],
        check=True,
        stdout=subprocess.DEVNULL,
    )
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
        [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=HERE, check=True
    )
    subprocess.run([npm, "run", "build"], cwd=HERE, check=True)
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

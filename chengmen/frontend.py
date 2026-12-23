"""Assemble a self-contained page for HTTP and in-process Sidecar rendering."""
import json
import re
from pathlib import Path


def script_names(directory: Path) -> list[str]:
    """Keep the shared lexical scope in startup order, including after an update."""
    names = json.loads((directory / "scripts.json").read_text(encoding="utf-8"))
    if not isinstance(names, list) or not names:
        raise ValueError("Expected a non-empty array in scripts.json")
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]+[.]js", name):
            raise ValueError(f"Invalid UI script name: {name!r}")
    if len(set(names)) != len(names):
        raise ValueError("Duplicate script name in scripts.json")
    return names


def load_page(directory: Path = Path(__file__).with_name("ui")) -> str:
    def read(name: str) -> str:
        return (directory / name).read_text(encoding="utf-8")

    template = read("viewer.html")
    if template.count("__STYLE__") != 1 or template.count("__SCRIPT__") != 1:
        raise ValueError("Expected exactly one style and one script slot in viewer.html")
    return template.replace("__STYLE__", read("viewer.css")).replace(
        "__SCRIPT__", "".join(map(read, script_names(directory)))
    )

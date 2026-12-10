"""Build the Windows stdio MCP executable; no emulator or MCP tools are started."""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def keycodes(root):
    source = (root / "include/keyboard.h").read_text(encoding="utf-8")
    enum = re.search(r"enum\s+KBD_KEYS\s*\{([^}]+)\}", source, re.S)
    if not enum:
        raise ValueError("Keyboard enumeration missing")
    fields = re.sub(r"/\*.*?\*/|//[^\n]*", "", enum[1], flags=re.S).split(",")
    fields = [field.strip() for field in fields if field.strip()]
    if (
        fields[0] != "KBD_NONE"
        or fields[-1] != "KBD_LAST"
        or not all(re.fullmatch(r"KBD_\w+", f) for f in fields)
    ):
        raise ValueError("Review new keyboard enum layout before building")
    return {field[4:]: i for i, field in enumerate(fields) if 0 < i < len(fields) - 1}


def main():
    here = Path(__file__).resolve().parent
    root = here.parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=root / "bin/x64/Release SDL2")
    parser.add_argument(
        "--work", type=Path, default=Path(tempfile.gettempdir()) / "dosbox-qa-mcp-build"
    )
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    args.dist.mkdir(parents=True, exist_ok=True)
    keys = work / "keycodes.json"
    keys.write_text(json.dumps(keycodes(root)), encoding="utf-8")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--onefile",
            "--console",
            "--name",
            "dosbox-qa-mcp",
            "--distpath",
            str(args.dist.resolve()),
            "--specpath",
            str(work),
            "--workpath",
            str(work / "objects"),
            "--add-data",
            f"{keys};.",
            "--copy-metadata",
            "mcp",
            "--hidden-import",
            "anyio._backends._asyncio",
            str(here / "server.py"),
        ],
        check=True,
    )
    docs = args.dist / "qa-mcp"
    docs.mkdir(exist_ok=True)
    for name in ("README.md", "UPSTREAM-LICENSE.txt"):
        shutil.copy2(here / name, docs / name)
    for name in ("pc98-hdi", "ibm-dos"):
        target = docs / "examples" / name
        (target / "guest").mkdir(parents=True, exist_ok=True)
        shutil.copy2(here / "examples" / name / "dosbox.conf", target / "dosbox.conf")


if __name__ == "__main__":
    main()

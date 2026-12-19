#!/usr/bin/env python3
"""Recompute the Codex plugin's connection fingerprint (NOTESCTL_PLUGIN_BUILD).

Desktop hosts keep an MCP server and its UI cached until the server's launch
configuration changes. The fingerprint in plugins/notesctl/mcp.json hashes the
workspace HTML and the Python that serves it, so every change to them makes
hosts start a fresh server. Run with --write after changing any of FILES, and
commit the result with them; --check exits 1 when mcp.json is stale.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_CONFIG = ROOT / "plugins" / "notesctl" / "mcp.json"
FILES = (
    "notesctl/mcp_assets/notesctl-workspace.html",
    "notesctl/mcp/plugin.py",
    "notesctl/workspace.py",
    "notesctl/mcp/server.py",
)


def fingerprint(root: Path = ROOT) -> str:
    """First 16 hex digits of SHA-256 over FILES, concatenated in order."""

    digest = hashlib.sha256()
    for name in FILES:
        digest.update((root / name).read_bytes())
    return digest.hexdigest()[:16]


def recorded(config: Path = MCP_CONFIG) -> str:
    return json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["notesctl"]["env"]["NOTESCTL_PLUGIN_BUILD"]


def write(config: Path = MCP_CONFIG, root: Path = ROOT) -> str:
    data = json.loads(config.read_text(encoding="utf-8"))
    value = fingerprint(root)
    data["mcpServers"]["notesctl"]["env"]["NOTESCTL_PLUGIN_BUILD"] = value
    config.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="Update plugins/notesctl/mcp.json")
    mode.add_argument("--check", action="store_true", help="Exit 1 when plugins/notesctl/mcp.json is stale")
    args = parser.parse_args(argv)
    if args.write:
        print(write())
        return 0
    current = fingerprint()
    if args.check and recorded() != current:
        print(f"plugins/notesctl/mcp.json has {recorded()}; expected {current}. Run scripts/plugin_fingerprint.py --write.", file=sys.stderr)
        return 1
    print(current)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

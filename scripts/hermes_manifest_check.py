#!/usr/bin/env python3
"""Validate docs/hermes/manifest.yaml against the NotesCTL server it launches.

Spawns the manifest's command (or --bin), runs the MCP handshake and
tools/list, and checks two things the Hermes catalog pins: serverInfo.version
equals transport.version, and every tools.default_enabled name is a read-only
tool the server lists. Handshakes and listings never open the Notes store.

    python3 scripts/hermes_manifest_check.py --json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "docs" / "hermes" / "manifest.yaml"


def load_manifest(path: Path = MANIFEST) -> dict[str, Any]:
    """Read the fields this check needs from the manifest's fixed layout (no YAML dependency)."""

    fields: dict[str, Any] = {"args": [], "default_enabled": []}
    section = key = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        text = line.strip()
        if indent == 0:
            section, _, value = text.partition(":")
            key = None
            if value.strip() and not value.strip().startswith("|"):
                fields[section] = value.strip().strip('"')
            continue
        if text.startswith("- ") and key in {"args", "default_enabled"}:
            fields[key].append(text[2:].strip().strip('"'))
            continue
        name, _, value = text.partition(":")
        key = name.strip()
        if section == "transport" and key in {"type", "command", "version"}:
            fields[key] = value.strip().strip('"')
    return fields


def check(manifest: dict[str, Any], launcher: list[str]) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("notesctl_hermes_client", ROOT / "tests" / "mcp" / "client.py")
    client_module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(client_module)
    problems: list[str] = []
    with client_module.StdioMCPClient([*launcher, *manifest["args"]], default_timeout=30.0) as client:
        client.handshake()
        version = client.server_info.get("version")
        tools = {tool["name"]: tool for tool in client.list_tools().get("tools", [])}
    if version != manifest.get("version"):
        problems.append(f"serverInfo.version {version!r} does not match the pinned {manifest.get('version')!r}")
    for name in manifest["default_enabled"]:
        if name not in tools:
            problems.append(f"default_enabled tool {name} is not in tools/list")
        elif tools[name].get("annotations", {}).get("readOnlyHint") is not True:
            problems.append(f"default_enabled tool {name} is not read-only")
    return {
        "status": "ok" if not problems else "error",
        "serverVersion": version,
        "pinnedVersion": manifest.get("version"),
        "toolCount": len(tools),
        "defaultEnabled": len(manifest["default_enabled"]),
        "problems": problems,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bin", help="Launcher to spawn instead of the manifest's transport.command")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args(argv)
    manifest = load_manifest()
    launcher = args.bin or os.path.expanduser(manifest["command"])
    if not Path(launcher).is_file():
        report = {"status": "error", "problems": [f"{launcher} is not installed"]}
    else:
        report = check(manifest, [launcher])
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{report['status']}: " + ("; ".join(report["problems"]) or f"NotesCTL {report['serverVersion']} matches the pin"))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())

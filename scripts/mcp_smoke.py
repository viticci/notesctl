#!/usr/bin/env python3
"""Installed verification of `notesctl mcp serve`.

Handshake both protocol eras as an MCP Apps client, list tools, call
notesctl_doctor and notesctl_folders, and read the widget resource.
Never requires the live Apple Notes store: a synthetic store is used unless
NOTESCTL_STORE_PATH already points at a readable database.

    python3 scripts/mcp_smoke.py --json
"""

from __future__ import annotations

import argparse
import atexit
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


try:
    _fixtures = _load_module("notesctl_mcp_smoke_fixtures", ROOT / "tests" / "fixtures.py")
    _client = _load_module("notesctl_mcp_smoke_client", ROOT / "tests" / "mcp" / "client.py")
    build_basic_store = _fixtures.build_basic_store
    LEGACY_PROTOCOL_VERSION = _client.LEGACY_PROTOCOL_VERSION
    MODERN_PROTOCOL_VERSION = _client.MODERN_PROTOCOL_VERSION
    MCPClientError = _client.MCPClientError
    StdioMCPClient = _client.StdioMCPClient
    envelope_from_tool_payload = _client.envelope_from_tool_payload
    structured_content = _client.structured_content
    tools_from_list_result = _client.tools_from_list_result
except Exception as exc:  # noqa: BLE001 — scripts must not traceback on import
    if __name__ == "__main__":
        json_mode = "--json" in sys.argv
        message = f"MCP smoke cannot load the repo harness: {exc}"
        if json_mode:
            print(json.dumps({"status": "error", "message": message}, indent=2))
        else:
            print(f"mcp smoke failed: {message}", file=sys.stderr)
        raise SystemExit(1)
    raise

DEFAULT_INSTALLED = Path("~/.local/bin/notesctl").expanduser()
WIDGET_PREFIX = "ui://notesctl/widget-"  # the rest is a digest of the widget


class SmokeError(RuntimeError):
    """The MCP server did not satisfy the installed smoke contract."""


def isolate_store_env(base: dict[str, str] | None = None) -> tuple[dict[str, str], Path]:
    env = dict(base or os.environ)
    # HOME and preferences are always scratch: a supplied store's folder may be Notes' own container.
    scratch = Path(tempfile.mkdtemp(prefix="notesctl-mcp-smoke-"))
    atexit.register(shutil.rmtree, scratch, True)  # scratch, not a result
    existing = env.get("NOTESCTL_STORE_PATH")
    if existing and Path(existing).expanduser().is_file():
        store = Path(existing).expanduser()
    else:
        store = build_basic_store(scratch / "NoteStore.sqlite")
        env["NOTESCTL_STORE_PATH"] = str(store)
    home = scratch / "home"
    home.mkdir(parents=True, exist_ok=True)
    prefs = home / "Library" / "Application Support" / "NotesCTL" / "preferences.json"
    prefs.parent.mkdir(parents=True, exist_ok=True)
    if not prefs.is_file():
        prefs.write_text("{}\n", encoding="utf-8")
        prefs.chmod(0o600)
    env["HOME"] = str(home)
    env["NOTESCTL_PREFERENCES"] = str(prefs)
    env["NOTESCTL_CAPABILITY_HOST"] = "direct"
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("NOTESCTL_STORE_DIR", None)
    env.pop("NOTESCTL_READ_BROKER_SOCKET", None)
    return env, store


def resolve_serve_command(explicit: Path | None) -> list[str]:
    if explicit is not None:
        path = explicit.expanduser()
        if not path.is_file():
            raise SmokeError(f"MCP server is not installed: {path} is not an executable notesctl")
        return [str(path), "mcp", "serve"]
    if DEFAULT_INSTALLED.is_file() and os.access(DEFAULT_INSTALLED, os.X_OK):
        installed = [str(DEFAULT_INSTALLED), "mcp", "serve"]
        if _command_exposes_serve(installed[:1] + ["mcp", "--help"]):
            return installed
    uv = shutil.which("uv")
    python = sys.executable
    if uv:
        return [uv, "run", "--directory", str(ROOT), "python", "-m", "notesctl", "mcp", "serve"]
    return [python, "-m", "notesctl", "mcp", "serve"]


def _command_exposes_serve(help_argv: list[str]) -> bool:
    try:
        completed = subprocess.run(
            help_argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
            cwd=str(ROOT),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = f"{completed.stdout}\n{completed.stderr}".lower()
    if any(
        marker in text
        for marker in (
            "unknown command",
            "invalid choice",
            "unrecognized arguments",
            "no such command",
            "unknown mcp action",
        )
    ):
        return False
    return "serve" in text


def _handshake(command: list[str], env: dict[str, str], version: str) -> dict[str, Any]:
    # Negotiate MCP Apps so the widget is listed and its read can be verified.
    apps = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
    client = StdioMCPClient(command, env=env, protocol_version=version, client_capabilities=apps, default_timeout=12.0)
    try:
        client.start()
        result = client.handshake(timeout=8.0)
        listed = client.list_tools(timeout=8.0)
        tools = tools_from_list_result(listed)
        _verify_catalog(client.server_info, tools, version)
        doctor = client.call_tool("notesctl_doctor", {}, timeout=12.0)
        folders = client.call_tool("notesctl_folders", {}, timeout=12.0)
        widget = _read_widget(client)
        return {
            "protocolVersion": version,
            "handshake": result,
            "tools": [item.get("name") for item in tools if isinstance(item, dict)],
            "doctor": _summarize_call("notesctl_doctor", doctor),
            "folders": _summarize_call("notesctl_folders", folders),
            "widget": widget,
        }
    except MCPClientError as exc:
        detail = str(exc).strip() or client.stderr_text.strip()
        if _looks_uninstalled(detail) or _looks_uninstalled(client.stderr_text):
            raise SmokeError(
                "MCP server is not installed: `notesctl mcp serve` is unavailable "
                f"({detail})"
            ) from exc
        raise SmokeError(f"MCP handshake failed for {version}: {detail}") from exc
    finally:
        client.close()


def _verify_catalog(server_info: dict[str, Any], tools: list[dict[str, Any]], version: str) -> None:
    """Reject an older install, including catalog changes within one release."""
    from notesctl import VERSION
    from notesctl.mcp.catalog import TOOLS_BY_NAME

    if server_info.get("version") != VERSION:
        raise SmokeError(f"server version differs from source on {version}; rerun ./install.sh --from-source")
    names = [tool.get("name") for tool in tools]
    if len(names) != len(set(names)) or set(names) != set(TOOLS_BY_NAME):
        missing = sorted(set(TOOLS_BY_NAME) - set(names))
        extra = sorted(set(names) - set(TOOLS_BY_NAME), key=str)
        raise SmokeError(
            f"tool catalog differs from source on {version}: missing={missing}, extra={extra}; "
            "rerun ./install.sh --from-source"
        )
    for tool in tools:
        expected = TOOLS_BY_NAME[tool["name"]].descriptor()
        for field in ("inputSchema", "outputSchema", "annotations"):
            if tool.get(field) != expected[field]:
                raise SmokeError(
                    f"{tool['name']} {field} differs from source on {version}; rerun ./install.sh --from-source"
                )


def _looks_uninstalled(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "unknown command",
            "invalid choice",
            "unrecognized arguments",
            "no such command",
            "not installed",
            "no module named notesctl.mcp",
            "unknown mcp action",
            "cannot import name",
        )
    )


def _summarize_call(name: str, payload: dict[str, Any]) -> dict[str, Any]:
    if "error" in payload:
        return {"ok": False, "error": payload["error"]}
    envelope = envelope_from_tool_payload(payload)
    if envelope is None:
        structured = structured_content(payload)
        return {"ok": structured is not None, "structuredContent": structured is not None}
    return {
        "ok": bool(envelope.get("succeeded")),
        "exitCode": envelope.get("exitCode"),
        "tool": envelope.get("tool") or name,
        "truncated": envelope.get("truncated"),
    }


def _read_widget(client: StdioMCPClient) -> dict[str, Any]:
    listed = client.list_resources(timeout=5.0)
    if "error" in listed:
        return {"present": False, "reason": listed["error"]}
    resources = (listed.get("result") or {}).get("resources") or []
    match = next(
        (
            item
            for item in resources
            if isinstance(item, dict) and str(item.get("uri", "")).startswith(WIDGET_PREFIX)
        ),
        None,
    )
    if match is None:
        return {"present": False, "uri": WIDGET_PREFIX}
    read = client.read_resource(match["uri"], timeout=5.0)
    csp = _extract_csp(match, read)
    html_ok = False
    if "result" in read:
        contents = (read["result"] or {}).get("contents") or []
        if contents and isinstance(contents[0], dict):
            text = contents[0].get("text") or ""
            html_ok = "<html" in text.lower() or "<!doctype" in text.lower()
    return {
        "present": True,
        "uri": match["uri"],
        "html": html_ok,
        "csp": csp,
        "readOk": "error" not in read,
    }


def _extract_csp(resource: dict[str, Any], read_payload: dict[str, Any]) -> dict[str, Any] | None:
    candidates = []
    meta = resource.get("_meta")
    if isinstance(meta, dict):
        candidates.append(meta)
        ui = meta.get("ui")
        if isinstance(ui, dict):
            candidates.append(ui)
    if "result" in read_payload:
        contents = (read_payload["result"] or {}).get("contents") or []
        if contents and isinstance(contents[0], dict):
            content_meta = contents[0].get("_meta")
            if isinstance(content_meta, dict):
                candidates.append(content_meta)
                ui = content_meta.get("ui")
                if isinstance(ui, dict):
                    candidates.append(ui)
    for item in candidates:
        for key in ("csp", "openai/widgetCSP"):
            value = item.get(key)
            if isinstance(value, dict):
                return value
    return None


def verify(explicit_bin: Path | None = None) -> dict[str, Any]:
    env, store = isolate_store_env()
    command = resolve_serve_command(explicit_bin)
    legacy = _handshake(command, env, LEGACY_PROTOCOL_VERSION)
    modern = _handshake(command, env, MODERN_PROTOCOL_VERSION)
    if not legacy["doctor"]["ok"] or not legacy["folders"]["ok"]:
        raise SmokeError("notesctl_doctor or notesctl_folders failed on 2025-11-25")
    if not modern["doctor"]["ok"] or not modern["folders"]["ok"]:
        raise SmokeError("notesctl_doctor or notesctl_folders failed on 2026-07-28")
    for era in (legacy, modern):
        widget = era["widget"]
        if not (widget.get("present") and widget.get("html") and widget.get("readOk")):
            raise SmokeError(f"the MCP Apps widget is missing or unreadable on {era['protocolVersion']}: {widget}")
    return {
        "status": "ok",
        "command": command,
        "store": str(store),
        "eras": {
            LEGACY_PROTOCOL_VERSION: {
                "tools": legacy["tools"],
                "toolCount": len(legacy["tools"]),
                "doctor": legacy["doctor"],
                "folders": legacy["folders"],
                "widget": legacy["widget"],
            },
            MODERN_PROTOCOL_VERSION: {
                "tools": modern["tools"],
                "toolCount": len(modern["tools"]),
                "doctor": modern["doctor"],
                "folders": modern["folders"],
                "widget": modern["widget"],
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify notesctl mcp serve against a synthetic Notes store."
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument(
        "--bin",
        type=Path,
        default=None,
        help="notesctl executable (default: ~/.local/bin/notesctl, else uv run)",
    )
    args = parser.parse_args(argv)
    try:
        receipt = verify(args.bin)
    except (OSError, SmokeError) as exc:
        message = str(exc)
        if args.json:
            print(json.dumps({"status": "error", "message": message}, indent=2))
        else:
            print(f"mcp smoke failed: {message}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — never dump a traceback to operators
        message = f"mcp smoke failed: {exc}"
        if args.json:
            print(json.dumps({"status": "error", "message": message}, indent=2))
        else:
            print(message, file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        eras = receipt["eras"]
        print(
            "notesctl mcp serve smoke passed "
            f"({LEGACY_PROTOCOL_VERSION}: {eras[LEGACY_PROTOCOL_VERSION]['toolCount']} tools, "
            f"{MODERN_PROTOCOL_VERSION}: {eras[MODERN_PROTOCOL_VERSION]['toolCount']} tools)"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)

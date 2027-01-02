"""The ``notesctl mcp`` command group: serve, probe, tools, install, uninstall, status, doctor, config."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

# Keep imports light: notesctl.cli imports this module to build the parser, and the
# sealed Capability Host and Link Service archives ship without notesctl.mcp at all
# (scripts/build_capability_archive.py), so notesctl.cli degrades to no `mcp` command there.
from ..output import emit_json
from . import HTTP_DEFAULT_PORT
from .clients import CONFIG_FOR_CLIENTS, TAILSCALE_CLIENT, current_client_id


def register_mcp_command(command_parser, add_output_flags) -> argparse.ArgumentParser:
    """Attach ``notesctl mcp`` to the main CLI parser."""

    from notesctl.cli import HelpFormatter, SuggestingArgumentParser

    parser = add_output_flags(
        command_parser(
            "mcp",
            help="Connect NotesCTL to AI apps, or run the local MCP server",
            description="Connect AI apps to NotesCTL over MCP, check those connections, or run the server. With no action, it shows status.",
            epilog=(
                "Notes:\n"
                "  - The server runs each tool through the same notesctl CLI and signed\n"
                "    Capability Host as a terminal. Tools return the same JSON as\n"
                "    notesctl ... --json.\n"
                "  - Tools that edit, add to, move, or trash a note take two steps: a\n"
                "    preview returns revisionBefore, and the apply requires it. Tags,\n"
                "    checklists, pins, and attachments take one call. notesctl_run is\n"
                "    read-only until the mcp.run-writes preference is on.\n"
                "  - To shrink or hide the result widget in AI apps, run\n"
                "    notesctl config set mcp.widget compact (or off).\n"
                "  - install writes each app's config with the absolute notesctl launcher\n"
                "    path. install tailscale serves the tools to your own tailnet behind\n"
                "    a token. install codex-plugin adds the NotesCTL plugin to ChatGPT and\n"
                "    Codex and removes a plain codex entry.\n"
                "\n"
                "Examples:\n"
                "  notesctl mcp install\n"
                "  notesctl mcp install claude-code grok-build --yes\n"
                "  notesctl mcp status\n"
                "  notesctl mcp doctor --fix"
            ),
        )
    )
    sub = parser.add_subparsers(dest="mcp_action", metavar="ACTION", help="MCP action (default: status)", parser_class=SuggestingArgumentParser)
    _add_actions(sub)
    for child in sub.choices.values():
        child.formatter_class = HelpFormatter
    return parser


def _flag(parser: argparse.ArgumentParser, *names: str, dest: str | None = None, help: str) -> None:
    parser.add_argument(*names, action="store_true", default=argparse.SUPPRESS, dest=dest, help=help)


def _port(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise argparse.ArgumentTypeError("must be a port between 1 and 65535")
    return int(value)


def _client_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--client", dest="client_flags", action="append", default=argparse.SUPPRESS, metavar="CLIENT", help="Same as CLIENT; repeat it for more than one")


def _requested_clients(args: argparse.Namespace) -> list[str]:
    """The apps named by position and by --client, in that order."""

    return [*(getattr(args, "clients", None) or []), *(getattr(args, "client_flags", None) or [])]


def _add_actions(sub: argparse._SubParsersAction) -> None:
    serve = sub.add_parser(
        "serve",
        help="Run the MCP server on stdin/stdout",
        description=(
            "Speak MCP JSON-RPC on stdin/stdout. AI apps launch this themselves and it waits silently for them.\n"
            "Run in a terminal, it prints a banner and one line per request on stderr; --verbose does the same\n"
            "when an app launches it (the app's server log shows those lines). To test the server, use mcp probe.\n"
            "The mcp.widget preference (full, compact, or off) sets how apps show results."
        ),
    )
    serve.add_argument("--client", default=argparse.SUPPRESS, help="Client id recorded for this session (claude-code, grok-build, ...)")
    _flag(serve, "--verbose", help="Trace every request on stderr (also NOTESCTL_MCP_DEBUG=1); on by default in a terminal")
    _flag(serve, "--isolate", help="Run each tool in a subprocess instead of in-process")
    _flag(serve, "--http", help="Serve Streamable HTTP on loopback from mcp-http.json instead of stdio (the Tailscale service runs this)")
    _flag(serve, "--json", help="Accepted for symmetry; the stdio transport ignores it")

    probe = sub.add_parser(
        "probe",
        help="Handshake this server in-process and time one read tool",
        description="Run initialize and tools/list in-process, then time notesctl_folders. Does not touch client configs.",
    )
    _flag(probe, "--json", help="Emit JSON")
    _flag(probe, "--isolate", help="Run the sample tool in a subprocess")

    tools = sub.add_parser("tools", help="List the MCP tools", description="Print the tool catalog with titles and schemas.")
    _flag(tools, "--json", help="Emit JSON")

    install = sub.add_parser(
        "install",
        help="Connect NotesCTL to AI apps",
        description=(
            "Register the server with Claude Code, Claude Desktop (Cowork uses Desktop's servers), Codex, "
            "Grok Build (previously Cursor), Antigravity, or another known client. With no client names, every detected primary app is connected."
        ),
    )
    install.add_argument("clients", nargs="*", metavar="CLIENT", help="Client ids (claude-code, claude-desktop, codex, grok-build, antigravity, vscode, ..., codex-plugin for the NotesCTL plugin in ChatGPT, or tailscale for your other devices)")
    _client_flag(install)
    select = install.add_mutually_exclusive_group()
    _flag(select, "--all", dest="all_clients", help="Every detected primary app plus apps connected before")
    _flag(select, "--detected", help="Every detected primary app")
    _flag(install, "--yes", help="Skip the confirmation prompt")
    _flag(install, "--dry-run", dest="dry_run", help="Print the plan without writing configs or running client CLIs")
    _flag(install, "--json", help="Emit JSON")
    install.add_argument("--path", default=argparse.SUPPRESS, help="Merge into this config file instead (with --root-key for JSON)")
    install.add_argument("--root-key", dest="root_key", default=argparse.SUPPRESS, help="JSON key that holds servers (mcpServers, servers, context_servers, mcp, mcp_servers); TOML files always use [mcp_servers]")
    _flag(install, "--write-config", dest="write_config", help="Write ~/.cursor/mcp.json, the file Grok Build reads, instead of opening its install link")
    _flag(install, "--restart-claude", dest="restart_claude", help="Quit and reopen Claude Desktop after connecting it")
    install.add_argument("--port", type=int, default=argparse.SUPPRESS, help=f"Loopback port for the Tailscale endpoint (default {HTTP_DEFAULT_PORT})")
    install.add_argument("--https-port", dest="https_port", type=_port, default=argparse.SUPPRESS, metavar="PORT", help="Tailnet HTTPS port for the Tailscale endpoint, 1-65535 (default: the one in use, or 443)")

    uninstall = sub.add_parser(
        "uninstall",
        aliases=["remove"],
        help="Remove NotesCTL from AI app configs",
        description="Remove the notesctl server from the named clients, or from every recorded and detected client.",
    )
    uninstall.add_argument("clients", nargs="*", metavar="CLIENT", help="Client ids to disconnect")
    _client_flag(uninstall)
    select = uninstall.add_mutually_exclusive_group()
    _flag(select, "--all", dest="all_clients", help="Every recorded and detected client")
    _flag(select, "--detected", help="Every detected primary app")
    _flag(uninstall, "--yes", help="Skip the confirmation prompt")
    _flag(uninstall, "--dry-run", dest="dry_run", help="Show what would be removed without writing")
    _flag(uninstall, "--json", help="Emit JSON")

    status = sub.add_parser(
        "status",
        help="Show which AI apps have NotesCTL connected",
        description="Read each client's config and flag a launcher path that no longer matches the installed notesctl.",
    )
    _flag(status, "--json", help="Emit JSON")

    doctor = sub.add_parser(
        "doctor",
        help="Handshake each connected app's server and repair stale launcher paths",
        description=(
            "Spawn each configured command exactly as the app would, check that it answers initialize, "
            "and show the tail of Claude Desktop's server log. --fix rewrites stale launcher paths."
        ),
    )
    _flag(doctor, "--fix", help="Rewrite stale launcher paths to the installed notesctl")
    _flag(doctor, "--dry-run", dest="dry_run", help="With --fix, show repairs without writing")
    _flag(doctor, "--json", help="Emit JSON")

    token = sub.add_parser(
        "token",
        help="Print the Tailscale endpoint's token",
        description="Print the bearer token your other devices use, or mint a new one with --rotate (devices must reconnect).",
    )
    _flag(token, "--rotate", help="Replace the token and restart the endpoint service")
    _flag(token, "--json", help="Emit JSON")

    config = sub.add_parser(
        "config",
        help="Print a config snippet for another MCP client",
        description="Emit the JSON or TOML entry another client needs, or the commands for your other devices with --for tailscale. --copy puts it on the clipboard.",
    )
    config.add_argument("--for", dest="for_client", choices=(*CONFIG_FOR_CLIENTS, "tailscale"), metavar="CLIENT", default="generic", help="Client to format for: " + ", ".join((*CONFIG_FOR_CLIENTS, "tailscale")))
    config.add_argument("--format", dest="snippet_format", choices=("json", "toml"), default="json", help="Snippet format (default: json)")
    _flag(config, "--copy", help="Copy the snippet to the clipboard")
    _flag(config, "--json", help="Emit the snippet and its context as JSON")


def dispatch(args: argparse.Namespace) -> int:
    action = args.mcp_action or "status"
    json_mode = bool(getattr(args, "json", False) or getattr(args, "format", None) == "json")
    if action == "serve":
        return run_serve(args)
    if action == "probe":
        return run_probe(args, json_mode)
    if action == "tools":
        return run_tools(json_mode)
    if action == "status":
        return run_status(json_mode)
    if action == "doctor":
        return run_doctor(args, json_mode)
    if action == "config":
        return run_config(args, json_mode)
    if action == "token":
        return run_token(args, json_mode)
    if action == "install":
        return run_install(args, json_mode)
    return run_uninstall(args, json_mode)


def _stderr_is_terminal() -> bool:
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def _stdin_is_terminal() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _serve_banner(*, client_id: str | None, isolate: bool) -> str:
    """What a person sees when they run the stdio server in a terminal."""

    from notesctl import VERSION

    lines = [f"notesctl {VERSION} MCP server (stdio), client {client_id or 'unknown'}, tools run {'in a subprocess' if isolate else 'in-process'}."]
    if _stdin_is_terminal():
        lines += [
            "Waiting for an MCP client on standard input. Nothing is wrong: AI apps launch this",
            "command themselves and talk JSON-RPC over stdin/stdout, so by hand it just waits.",
            "  To connect an app:  notesctl mcp install",
            "  To self-test:       notesctl mcp probe",
            "  To try it here, paste one request per line, for example:",
            '    {"jsonrpc":"2.0","id":1,"method":"ping"}',
            "    "
            '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"notesctl_folders","arguments":{}}}',
            "Each request is traced below. Press Ctrl-D or Ctrl-C to stop.",
        ]
    else:
        lines.append("Serving an MCP client on standard input; each request is traced below.")
    return "\n".join(lines)


def run_serve(args: argparse.Namespace) -> int:
    from .executor import Executor
    from .server import Dispatcher, set_verbose
    from .transport_stdio import serve_stdio

    interactive = _stderr_is_terminal()
    if interactive or getattr(args, "verbose", False):
        set_verbose(True)
    if getattr(args, "http", False):
        from .http_transport import load_http_config, serve_http

        config = load_http_config()
        if config is None:
            print("No endpoint config yet. Run `notesctl mcp install tailscale` first.", file=sys.stderr)
            return 2
        return serve_http(config, isolate=bool(getattr(args, "isolate", False)))
    isolate = bool(getattr(args, "isolate", False))
    client_id = getattr(args, "client", None)
    if interactive:
        print(_serve_banner(client_id=client_id, isolate=isolate), file=sys.stderr, flush=True)
    executor = Executor(isolate=isolate)
    dispatcher = Dispatcher(executor=executor, client_id=client_id)
    try:
        status = serve_stdio(dispatcher)
    finally:
        executor.close()
    if interactive:
        print("notesctl MCP server stopped." if status == 130 else "notesctl MCP server exiting: client closed standard input.", file=sys.stderr, flush=True)
    if status == 130:
        # A tool call may still be running on a worker thread; do not wait for it after Ctrl-C.
        import os

        sys.stderr.flush()
        os._exit(130)
    return status


def run_probe(args: argparse.Namespace, json_mode: bool) -> int:
    import time

    from .executor import Executor
    from .server import Dispatcher

    executor = Executor(isolate=bool(getattr(args, "isolate", False)))
    dispatcher = Dispatcher(executor=executor)
    timing: dict[str, float] = {}

    def timed(key: str, message: dict) -> dict | None:
        started = time.perf_counter()
        response = dispatcher.handle(message)
        timing[key] = round(time.perf_counter() - started, 6)
        return response

    started = time.perf_counter()
    try:
        initialize = timed(
            "initializeSeconds",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "notesctl-probe", "version": "0"}},
            },
        )
        listed = timed("toolsListSeconds", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        sample = timed(
            "sampleToolSeconds",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "notesctl_folders", "arguments": {}}},
        )
    finally:
        executor.close()
    init_result = (initialize or {}).get("result") or {}
    tools = ((listed or {}).get("result") or {}).get("tools") or []
    sample_error: Any = None
    if not isinstance(sample, dict):
        sample_error = {"message": "no response to the sample tool call"}
    elif "error" in sample:
        sample_error = sample["error"]
    else:
        structured = (sample.get("result") or {}).get("structuredContent") or {}
        if sample["result"].get("isError") or not structured.get("succeeded", True):
            inner = structured.get("result") if isinstance(structured.get("result"), dict) else {}
            sample_error = {
                "message": inner.get("message") or (structured.get("stderr") or "").strip() or "notesctl_folders failed",
                "code": inner.get("code"),
                "exitCode": structured.get("exitCode"),
            }
    payload = {
        "status": "ok" if init_result and sample_error is None else "error",
        "protocolVersion": init_result.get("protocolVersion"),
        "toolCount": len(tools),
        "serverName": "notesctl",
        "durationSeconds": round(time.perf_counter() - started, 6),
        "timing": {**timing, "sampleTool": "notesctl_folders"},
    }
    if sample_error is not None:
        payload["sampleError"] = sample_error
    if json_mode:
        emit_json(payload)
    elif payload["status"] == "ok":
        print(f"notesctl {payload['protocolVersion']}: {payload['toolCount']} tools in {payload['durationSeconds']:.3f}s; notesctl_folders ok")
    else:
        print(
            f"notesctl {payload['protocolVersion']}: {payload['toolCount']} tools, but notesctl_folders failed: "
            f"{sample_error.get('message')}. Run `notesctl doctor`.",
            file=sys.stderr,
        )
    return 0 if payload["status"] == "ok" else 1


def run_tools(json_mode: bool) -> int:
    from .catalog import TOOLS

    tools = [tool.descriptor() for tool in TOOLS]
    if json_mode:
        emit_json({"status": "ok", "count": len(tools), "tools": tools})
    else:
        for tool in tools:
            print(f"{tool['name']}\t{tool['title']}")
    return 0


def run_status(json_mode: bool) -> int:
    from . import tailscale
    from .doctor import status_report

    payload = status_report()
    if json_mode:
        emit_json(payload)
    else:
        print(f"Launcher: {payload['launcher']}")
        for entry in payload["clients"]:
            if entry.get("error"):
                state = f"unreadable config: {entry['error']}"
            elif entry.get("stale"):
                state = "stale launcher"
            elif entry.get("disabled"):
                state = "connected, but turned off"
            elif entry["configured"]:
                state = "connected"
            elif entry["detected"]:
                state = "not connected"
            else:
                state = "not installed"
            print(f"  {entry['name']}: {state}")
            if entry.get("disabled"):
                print(f"    {entry['note']}")
        plugin = payload["codexPlugin"]
        plugin_state = "connected" if plugin["configured"] else "not connected" if plugin["available"] else "not available"
        print(f"  {plugin['name']}: {plugin_state}")
        print(f"  {tailscale.CLIENT_NAME}: {tailscale.state_text(payload['tailscale'])}")
    return 0 if payload["status"] == "ok" else 1


def run_doctor(args: argparse.Namespace, json_mode: bool) -> int:
    from . import tailscale
    from .doctor import doctor_report

    payload = doctor_report(fix=bool(getattr(args, "fix", False)), dry_run=bool(getattr(args, "dry_run", False)))
    if json_mode:
        emit_json(payload)
    elif payload["status"] == "error" and "clients" not in payload:
        print(payload["message"], file=sys.stderr)
    else:
        print(f"Launcher: {payload['launcher']}")
        for entry in payload["clients"]:
            stale = " stale" if entry.get("stale") else ""
            stale += " turned off" if entry.get("disabled") else ""
            unreadable = f" unreadable config: {entry['error']}" if entry.get("error") else ""
            print(f"  {entry['name']}: configured={entry['configured']}{stale}{unreadable}")
        for item in payload["handshake"]:
            ok = item["handshake"].get("ok")
            print(f"  handshake {item['client']}: {'ok' if ok else item['handshake'].get('error')}")
        print(f"  {tailscale.CLIENT_NAME}: {tailscale.state_text(payload['tailscale'])}")
        log = payload.get("claudeLog")
        if log and log.get("lines"):
            print(f"Claude log {log['path']}:")
            for line in log["lines"]:
                print(f"  {line}")
    return 0 if payload["status"] == "ok" else 1


def run_token(args: argparse.Namespace, json_mode: bool) -> int:
    from .http_transport import http_agent_status, load_http_config, restart_http_agent, rotate_http_token

    if getattr(args, "rotate", False):
        config = rotate_http_token()
        restarted = restart_http_agent() if http_agent_status()["loaded"] else False
        if json_mode:
            emit_json({"status": "ok", "token": config["token"], "rotated": True, "restarted": restarted})
        else:
            print(config["token"])
            print("Devices that used the old token must reconnect: notesctl mcp config --for tailscale", file=sys.stderr)
        return 0
    config = load_http_config()
    if config is None:
        return _usage_error("No token yet. Run `notesctl mcp install tailscale` first.", json_mode)
    if json_mode:
        emit_json({"status": "ok", "token": config["token"]})
    else:
        print(config["token"])
    return 0


def run_config(args: argparse.Namespace, json_mode: bool) -> int:
    from .installers import config_snippets, copy_text

    if args.for_client == "tailscale":
        from . import tailscale
        from .http_transport import load_http_config

        config = load_http_config()
        if not config or not config.get("tailscale"):
            return _usage_error("Tailscale access is not set up. Run `notesctl mcp install tailscale` first.", json_mode)
        payload = {"client": "tailscale", "url": tailscale.tailscale_url(config), "text": tailscale.snippet_text(config), **tailscale.remote_snippets(config)}
    else:
        payload = config_snippets(client_id=args.for_client, fmt=args.snippet_format)
    copied = bool(getattr(args, "copy", False)) and copy_text(payload["text"])
    payload["copied"] = copied
    if json_mode:
        emit_json(payload)
    else:
        print(payload["text"], end="" if payload["text"].endswith("\n") else "\n")
        if copied:
            print("Copied to the clipboard.")
    return 0


def _usage_error(message: str, json_mode: bool) -> int:
    if json_mode:
        emit_json({"status": "error", "code": "invalid_request", "message": message})
    else:
        print(message, file=sys.stderr)
    return 2


def run_install(args: argparse.Namespace, json_mode: bool) -> int:
    from . import installers

    dry_run = bool(getattr(args, "dry_run", False))
    requested = _requested_clients(args)
    path = getattr(args, "path", None)
    if path:
        if len(requested) > 1:
            return _usage_error("--path writes one app's entry; name one app", json_mode)
        client_id = current_client_id(requested[0]) if requested else "generic"
        target = Path(path).expanduser()
        result = installers.install_path_file(target, root_key=getattr(args, "root_key", None), client_id=client_id, dry_run=dry_run)
        payload = {
            "status": "ok",
            "action": "install",
            "dryRun": dry_run,
            "clients": [
                {
                    "client": client_id,
                    "strategy": "toml-merge" if target.suffix == ".toml" else "json-merge",
                    "configPath": str(target),
                    "command": (result.get("server") or {}).get("command"),
                    "verified": bool(result.get("written")),
                    "ok": True,
                    "diff": result.get("diff"),
                    "backup": result.get("backup"),
                    "changed": result.get("changed"),
                }
            ],
        }
    else:
        try:
            client_ids = installers.resolve_client_ids(
                requested,
                all_clients=bool(getattr(args, "all_clients", False)),
                detected=bool(getattr(args, "detected", False)) or not (requested or getattr(args, "all_clients", False)),
            )
        except ValueError as exc:
            return _usage_error(str(exc), json_mode)
        https_port = getattr(args, "https_port", None)
        if https_port is not None and TAILSCALE_CLIENT not in client_ids:
            return _usage_error("--https-port is for the Tailscale endpoint: notesctl mcp install tailscale --https-port PORT", json_mode)
        payload = installers.install_clients(
            client_ids,
            yes=bool(getattr(args, "yes", False)),
            dry_run=dry_run,
            write_config=bool(getattr(args, "write_config", False)),
            restart_claude=bool(getattr(args, "restart_claude", False)),
            port=getattr(args, "port", None),
            https_port=https_port,
        )
    if json_mode:
        emit_json(payload)
    else:
        installers.emit_install_text(payload)
    return 0 if payload["status"] == "ok" else 1


def run_uninstall(args: argparse.Namespace, json_mode: bool) -> int:
    from . import installers

    requested = _requested_clients(args)
    detected = bool(getattr(args, "detected", False))
    try:
        client_ids = installers.resolve_client_ids(requested, detected=detected) if (requested or detected) else None
    except ValueError as exc:
        return _usage_error(str(exc), json_mode)
    payload = installers.uninstall_clients(
        client_ids, yes=bool(getattr(args, "yes", False)), dry_run=bool(getattr(args, "dry_run", False))
    )
    if json_mode:
        emit_json(payload)
    else:
        installers.emit_install_text(payload)
    return 0 if payload["status"] == "ok" else 1

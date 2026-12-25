"""MCP status and doctor: stale launcher detection, handshake, and repair."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

from .. import VERSION, preferences
from . import SERVER_NAME
from . import clients as clients_mod
from . import config_writers
from . import installers
from . import launcher as launcher_mod
from . import tailscale
from .clients import CONFIG_LOCATIONS, PRIMARY_CLIENTS, STRATEGY_JSON_MERGE, STRATEGY_TOML_MERGE, spec_for

CLAUDE_LOG = Path("Library/Logs/Claude/mcp-server-notesctl.log")
HANDSHAKE_TIMEOUT = 4.0


def _configured_for_spec(spec: clients_mod.ClientSpec) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    """Where the notesctl entry is, the entry, and why a config file could not be read (so it is not "absent")."""

    unreadable: tuple[Path, str] | None = None
    for relative in spec.config_relatives:
        path = clients_mod.resolve_config(relative)
        try:
            if spec.format == "toml":
                server = config_writers.read_toml_server(path, strict=True)
            else:
                server = config_writers.read_json_server(path, root_key=spec.root_key or "mcpServers", strict=True)
        except (OSError, ValueError) as exc:
            unreadable = unreadable or (path, str(exc))
            continue
        if server is not None:
            return path, server, None
    if unreadable is not None:
        return unreadable[0], None, unreadable[1]
    path = clients_mod.config_path(spec)
    return path, None, None


def _entry_command_args(server: dict[str, Any]) -> tuple[str | None, list[str]]:
    command = server.get("command")
    args = server.get("args")
    if isinstance(command, list) and command:
        return str(command[0]), [str(item) for item in command[1:]] + [
            str(item) for item in (args or [])
        ]
    if isinstance(command, str):
        return command, [str(item) for item in (args or [])]
    return None, []


def client_status(
    client_id: str, *, launcher: Path | None = None, detected: dict[str, Any] | None = None
) -> dict[str, Any]:
    spec = spec_for(client_id)
    expected_command, expected_args = launcher_mod.server_command(client_id, launcher=launcher)
    path, server, error = _configured_for_spec(spec)
    command, args = _entry_command_args(server) if server else (None, [])
    configured = server is not None
    stale = configured and command is not None and not launcher_mod.same_command(
        {"command": command, "args": args}, expected_command, expected_args
    )
    if detected is None:
        detected = next((item for item in clients_mod.detect_clients() if item["id"] == client_id), {})
    row = {
        "client": client_id,
        "name": spec.name,
        "detected": bool(detected.get("detected")),
        "configured": configured,
        "stale": stale,
        "configPath": str(path) if path else detected.get("configPath"),
        "command": command,
        "args": args,
        "expectedCommand": expected_command,
        "expectedArgs": expected_args,
        "strategy": detected.get("strategy") or spec.default_strategy,
    }
    if error is not None:
        row["error"] = error
    if client_id == "antigravity" and server is not None and server.get("disabled") is True:
        row.update(disabled=True, note=installers.TURNED_OFF_NOTE)
    if client_id == "claude-code":
        plugin = clients_mod.claude_plugin_info()
        if plugin["configured"] and plugin["available"]:
            row.update(configured=True, plugin=plugin["plugin"], duplicateServer=server is not None,
                       stale=server is not None or plugin["version"] != VERSION,
                       command=expected_command, args=expected_args,
                       strategy=clients_mod.STRATEGY_CLAUDE_PLUGIN, configPath=plugin["configPath"])
        elif configured and plugin["available"]:
            row.update(stale=True, note="Reconnect to upgrade the legacy MCP connection to the native Claude Code plugin.")
    elif client_id == "codex" and clients_mod.detect_codex_plugin()["configured"]:
        row.update(configured=True, plugin=clients_mod.CODEX_PLUGIN_SELECTOR, duplicateServer=server is not None,
                   stale=server is not None, command=expected_command, args=expected_args,
                   strategy=clients_mod.STRATEGY_CODEX_PLUGIN)
    return row


def status_report(*, launcher: Path | None = None) -> dict[str, Any]:
    current = str(launcher or launcher_mod.launcher_path())
    detected = {str(item["id"]): item for item in clients_mod.detect_clients()}
    clients = [client_status(client_id, launcher=launcher, detected=detected.get(client_id, {})) for client_id in PRIMARY_CLIENTS]
    unreadable = any(item.get("error") for item in clients)
    stale = any(item.get("stale") for item in clients)
    return {
        "status": "error" if unreadable else "stale" if stale else "ok",
        "server": SERVER_NAME,
        "launcher": current,
        "clients": clients,
        "codexPlugin": clients_mod.detect_codex_plugin(),
        "tailscale": tailscale.overview(),
    }


def handshake(
    command: str,
    args: list[str],
    *,
    timeout: float = HANDSHAKE_TIMEOUT,
) -> dict[str, Any]:
    """Spawn the configured command verbatim and read one JSON-RPC response."""

    argv = [command, *args]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        return {"ok": False, "error": str(exc), "argv": argv}
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "notesctl-mcp-doctor", "version": "0"},
        },
    }
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            stdout, _ = proc.communicate(json.dumps(payload, separators=(",", ":")) + "\n", timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "handshake timed out", "argv": argv}
        line = next((item for item in stdout.splitlines() if item.strip()), "")
        if not line:
            return {"ok": False, "error": "empty handshake response", "argv": argv}
        message = json.loads(line)
        ok = isinstance(message, dict) and "error" not in message
        result: dict[str, Any] = {"ok": ok, "argv": argv, "response": message}
        if not ok:
            result["error"] = message.get("error") if isinstance(message, dict) else line
        return result
    except (OSError, json.JSONDecodeError, subprocess.SubprocessError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "argv": argv}
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass


def tail_claude_log(*, lines: int = 40) -> dict[str, Any] | None:
    path = clients_mod.home_dir() / CLAUDE_LOG
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"path": str(path), "error": str(exc)}
    tail = text.splitlines()[-lines:]
    return {"path": str(path), "lines": tail}


def repair_client(client_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    row = client_status(client_id)
    if not row.get("configured") or not row.get("stale"):
        return {**row, "repaired": False}
    if client_id == "claude-code" or row.get("plugin"):
        # Plugin managers own their registrations; do not create a duplicate MCP entry.
        result = installers.install_one(
            client_id,
            dry_run=dry_run,
            write_config=True,
            restart_claude=False,
            replace_stale=True,
        )
    else:
        result = _repoint_in_place(row, dry_run=dry_run)
    return {**row, "repaired": bool(result.get("ok")) and not dry_run, "install": result}


def _repoint_in_place(row: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Rewrite a stale entry's command and args in its config file; env, other keys, and added flags stay."""

    spec = spec_for(str(row["client"]))
    path = Path(str(row["configPath"]))
    command = str(row["expectedCommand"])
    args = [*row["expectedArgs"], *launcher_mod.extra_serve_args(list(row["args"]))]
    result: dict[str, Any] = {"client": spec.id, "name": spec.name, "configPath": str(path), "command": command, "args": args}
    try:
        if spec.format == "toml":
            result["strategy"] = STRATEGY_TOML_MERGE
            written = config_writers.merge_toml_server(path, command=command, args=args, dry_run=dry_run, keep_other_keys=True)
        else:
            result["strategy"] = STRATEGY_JSON_MERGE
            written = config_writers.merge_json_server(
                path,
                root_key=spec.root_key or "mcpServers",
                entry={"command": command, "args": args},
                dry_run=dry_run,
                keep_other_keys=True,
                drop_keys=spec.remote_keys,
            )
    except (OSError, ValueError) as exc:
        return {**result, "ok": False, "error": str(exc)}
    if not dry_run:
        preferences.add_mcp_client(spec.id)
    return {**result, "ok": True, "changed": written["changed"], "diff": written["diff"], "backup": written.get("backup")}


def scan_known_locations(*, launcher: Path | None = None) -> list[dict[str, Any]]:
    expected = str(launcher or launcher_mod.launcher_path())
    rows: list[dict[str, Any]] = []
    for location in CONFIG_LOCATIONS:
        path = clients_mod.resolve_config(location.relative)
        server = config_writers.configured_entry_from_file(
            path, root_key=location.root_key, kind=location.kind
        )
        if server is None:
            continue
        command, args = _entry_command_args(server)
        rows.append(
            {
                "source": location.source,
                "path": str(path),
                "rootKey": location.root_key,
                "command": command,
                "args": args,
                "stale": command != expected,
            }
        )
    return rows


def doctor_report(*, fix: bool = False, dry_run: bool = False) -> dict[str, Any]:
    try:
        launcher = launcher_mod.launcher_path()
    except (FileNotFoundError, ValueError) as exc:
        return {"status": "error", "code": "launcher_missing", "message": str(exc)}
    overview = status_report(launcher=launcher)
    repaired: list[dict[str, Any]] = []
    if fix:
        for row in overview["clients"]:
            if row.get("stale"):
                repaired.append(repair_client(str(row["client"]), dry_run=dry_run))
        overview = status_report(launcher=launcher)
    handshakes = []
    for row in overview["clients"]:
        command = row.get("command")
        args = row.get("args") or []
        if not row.get("configured") or not command:
            continue
        handshakes.append(
            {
                "client": row["client"],
                "handshake": handshake(str(command), list(args)),
            }
        )
    log = tail_claude_log()
    status = overview["status"]
    if status == "ok" and any(not item["handshake"].get("ok") for item in handshakes):
        status = "error"
    remote = overview["tailscale"]
    if status == "ok" and remote["configured"] and not remote.get("active"):
        status = "error"
    payload: dict[str, Any] = {
        "status": status,
        "launcher": str(launcher),
        "clients": overview["clients"],
        "tailscale": remote,
        "locations": scan_known_locations(launcher=launcher),
        "handshake": handshakes,
        "repaired": repaired,
    }
    if log is not None:
        payload["claudeLog"] = log
    return payload

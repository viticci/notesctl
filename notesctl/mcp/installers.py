"""Install, uninstall, and onboard helpers for NotesCTL MCP clients."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Iterator

from .. import VERSION, preferences
from ..colors import C
from . import SERVER_NAME
from . import clients as clients_mod
from .clients import (
    PRIMARY_CLIENTS,
    STRATEGY_CLAUDE_CLI,
    STRATEGY_CODEX_CLI,
    STRATEGY_DEEPLINK,
    STRATEGY_JSON_MERGE,
    STRATEGY_PRINT_COMMAND,
    STRATEGY_SNIPPET,
    STRATEGY_TOML_MERGE,
    detected_ids,
    plan_entry,
    spec_for,
    which,
)
from . import config_writers
from . import launcher as launcher_mod
from . import tailscale
from .clients import TAILSCALE_CLIENT

RunProc = Callable[..., subprocess.CompletedProcess[str]]
OpenUrl = Callable[[str], bool]

_DEFAULT_TIMEOUT = 30.0
_GROK_BUILD_POLL_ENV = "NOTESCTL_MCP_POLL_TIMEOUT"
TURNED_OFF_NOTE = (
    "NotesCTL is turned off in Antigravity. Turn it on in Antigravity's MCP settings, "
    f"or run `agy mcp enable {SERVER_NAME}`."
)
MCP_ONBOARD_GUIDANCE = (
    "Prefer dedicated notesctl_* tools once connected. Tool JSON matches "
    "notesctl ... --json. Guarded writes use preview_* then a non-empty "
    "revisionBefore then apply. mcp.run-writes defaults off. Do not "
    "hand-edit client JSON when a CLI or Grok Build's install link was used."
)


def _run(
    argv: list[str],
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    runner: RunProc | None = None,
) -> subprocess.CompletedProcess[str]:
    run = runner or subprocess.run
    try:
        return run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"{argv[0]} did not finish within {timeout:.0f} seconds")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def _open_url(url: str) -> bool:
    try:
        result = subprocess.run(
            ["open", url],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def copy_text(text: str) -> bool:
    try:
        result = subprocess.run(
            ["pbcopy"],
            input=text,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _interactive() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def _confirm(prompt: str, *, yes: bool) -> bool:
    if yes:
        return True
    if not _interactive():
        return False
    try:
        answer = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in {"", "y", "yes"}


def resolve_client_ids(
    requested: list[str] | None,
    *,
    all_clients: bool = False,
    detected: bool = False,
) -> list[str]:
    # An empty name stays and is refused below: dropping it would mean every app.
    requested = list(requested or [])
    if all_clients and requested:
        raise ValueError("pass client names or --all, not both")
    if detected and requested:
        raise ValueError("pass client names or --detected, not both")
    if all_clients and detected:
        raise ValueError("use --all or --detected, not both")
    if requested:
        ids: list[str] = []
        for item in requested:
            client_id = spec_for(item).id
            if client_id not in ids:
                ids.append(client_id)
        return ids
    found = detected_ids()
    if all_clients:
        remembered = [
            client_id
            for client_id in preferences.mcp_installed_clients()
            if client_id not in found
        ]
        # With the ChatGPT plugin on, connecting "codex" refreshes that plugin.
        if "codex" in found and clients_mod.detect_codex_plugin()["configured"]:
            remembered = [item for item in remembered if item != clients_mod.CODEX_PLUGIN_CLIENT]
        return list(found) + remembered
    return found


def _verify_cli(get_argv: list[str], *, runner: RunProc | None) -> bool:
    try:
        result = _run(get_argv, runner=runner)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def install_claude_code(
    entry: dict[str, Any],
    *,
    dry_run: bool,
    runner: RunProc | None,
    replace_stale: bool = False,
) -> dict[str, Any]:
    plugin = clients_mod.claude_plugin_info()
    if plugin["available"] and which("claude"):
        return install_claude_plugin(entry, plugin, dry_run=dry_run, runner=runner, replace_stale=replace_stale)
    launcher = str(entry["command"])
    argv = launcher_mod.claude_add_argv(launcher)
    printed = launcher_mod.claude_add_command(launcher)
    entry["printCommand"] = printed
    claude = which("claude")
    if not claude:
        entry["strategy"] = STRATEGY_PRINT_COMMAND
        entry["ok"] = True
        entry["verified"] = False
        entry["note"] = (
            "The claude CLI is not on PATH. Run this exact command after installing "
            "Claude Code; ~/.claude.json was not edited."
        )
        return entry
    argv[0] = claude
    entry["strategy"] = STRATEGY_CLAUDE_CLI
    if dry_run:
        entry["ok"] = True
        entry["dryRun"] = True
        return entry
    result = _run(argv, runner=runner)
    combined = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 and "already exists" in combined.lower():
        _run([claude, *launcher_mod.claude_remove_argv()[1:]], runner=runner)
        result = _run(argv, runner=runner)
        combined = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        entry["ok"] = False
        entry["error"] = combined.strip() or "claude mcp add failed"
        return entry
    entry["ok"] = True
    entry["verified"] = _verify_cli(
        [claude, *launcher_mod.claude_get_argv()[1:]], runner=runner
    )
    entry["note"] = (
        "Available in new Claude Code sessions; run /mcp inside an open session "
        "to reconnect."
    )
    preferences.add_mcp_client("claude-code")
    return entry


def install_claude_plugin(
    entry: dict[str, Any], plugin: dict[str, Any], *, dry_run: bool, runner: RunProc | None,
    replace_stale: bool = False,
) -> dict[str, Any]:
    """Install or refresh the bundled plugin before retiring its old MCP entry.

    An old entry that runs another installation is left alone unless
    replace_stale is set, as `mcp doctor --fix` does.
    """
    binary = which("claude")
    if not binary:
        return {**entry, "ok": False, "error": "Claude Code is needed to install its plugin."}
    configured = _configured_command("claude-code")
    if configured is not None and configured != str(entry["command"]) and not replace_stale:
        return {**entry, "ok": False, "error": "Claude Code's notesctl server points to another installation. Run notesctl mcp doctor --fix to replace it with the plugin."}
    marketplace = str(plugin["marketplace"])
    if plugin["marketplaceRegistered"] and plugin["marketplaceSource"] != marketplace:
        return {**entry, "ok": False, "error": "Claude's notesctl-local marketplace points elsewhere. Remove that marketplace before connecting this installation."}
    selector = clients_mod.CLAUDE_PLUGIN_SELECTOR
    commands = [
        [binary, "plugin", "marketplace", "update", "notesctl-local"]
        if plugin["marketplaceRegistered"] else [binary, "plugin", "marketplace", "add", marketplace],
        [binary, "plugin", "update" if plugin["installed"] else "install", selector, "--scope", "user"],
    ]
    if plugin["installed"] and not plugin["configured"]:
        commands.append([binary, "plugin", "enable", selector, "--scope", "user"])
    entry.update(strategy=clients_mod.STRATEGY_CLAUDE_PLUGIN, plugin=selector, commands=commands, configPath=plugin["configPath"])
    if dry_run:
        return {**entry, "ok": True, "dryRun": True}
    for argv in commands:
        result = _run(argv, timeout=120, runner=runner)
        if result.returncode:
            return {**entry, "ok": False, "error": (result.stderr or result.stdout or "Claude plugin installation failed").strip()}
    ready = clients_mod.claude_plugin_info()
    if not ready["configured"] or ready["version"] != VERSION:
        return {**entry, "ok": False, "verified": False, "error": "Claude did not confirm the current plugin is installed and enabled. The existing MCP connection was kept."}
    if configured is not None:
        removed = uninstall_claude_code(dict(entry), dry_run=False, runner=runner)
        if not removed["ok"]:
            return {**entry, "ok": False, "error": "The plugin is installed, but the old MCP connection could not be removed: " + str(removed.get("error", "remove failed"))}
        entry["removedDuplicate"] = True
    preferences.add_mcp_client("claude-code")
    return {**entry, "ok": True, "verified": True, "note": "Start a new Claude Code session to load the NotesCTL plugin and its Notes skill."}


def uninstall_claude_code(
    entry: dict[str, Any],
    *,
    dry_run: bool,
    runner: RunProc | None,
) -> dict[str, Any]:
    claude = which("claude")
    if not claude:
        entry["strategy"] = STRATEGY_PRINT_COMMAND
        entry["printCommand"] = " ".join(
            launcher_mod.shell_quote(item) for item in launcher_mod.claude_remove_argv()
        )
        entry["ok"] = dry_run
        entry["verified"] = False
        entry["note"] = (
            "The claude CLI is not on PATH, so NotesCTL is still in Claude Code. Run this exact "
            "command where claude works; ~/.claude.json was not edited."
        )
        if not dry_run:
            entry["error"] = entry["note"]
        return entry
    if dry_run:
        entry["ok"] = True
        entry["dryRun"] = True
        return entry
    result = _run([claude, *launcher_mod.claude_remove_argv()[1:]], runner=runner)
    entry["ok"] = result.returncode == 0 or "not found" in (
        (result.stdout or "") + (result.stderr or "")
    ).lower()
    if not entry["ok"]:
        entry["error"] = (result.stderr or result.stdout or "").strip()
        return entry
    preferences.remove_mcp_client("claude-code")
    return entry


def install_codex(
    entry: dict[str, Any],
    *,
    dry_run: bool,
    runner: RunProc | None,
) -> dict[str, Any]:
    launcher = str(entry["command"])
    args = list(entry["args"])
    path = Path(str(entry["configPath"]))
    binary = which("codex")
    if binary:
        argv = launcher_mod.codex_add_argv(launcher)
        argv[0] = binary
        entry["strategy"] = STRATEGY_CODEX_CLI
        entry["printCommand"] = launcher_mod.codex_add_command(launcher)
        if dry_run:
            entry["ok"] = True
            entry["dryRun"] = True
            return entry
        result = _run(argv, runner=runner)
        combined = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0 and "already exists" in combined.lower():
            _run([binary, *launcher_mod.codex_remove_argv()[1:]], runner=runner)
            result = _run(argv, runner=runner)
            combined = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            merged = config_writers.merge_toml_server(
                path, command=launcher, args=args, dry_run=dry_run
            )
            entry["strategy"] = STRATEGY_TOML_MERGE
            entry["ok"] = True
            entry["verified"] = False
            entry["diff"] = merged.get("diff")
            entry["note"] = (
                "codex mcp add failed; wrote [mcp_servers.notesctl] in config.toml instead. "
                + (combined.strip() or "")
            ).strip()
            preferences.add_mcp_client("codex")
            return entry
        entry["ok"] = True
        entry["verified"] = _verify_cli(
            [binary, *launcher_mod.codex_get_argv()[1:]], runner=runner
        )
        preferences.add_mcp_client("codex")
        return entry
    entry["strategy"] = STRATEGY_TOML_MERGE
    merged = config_writers.merge_toml_server(
        path, command=launcher, args=args, dry_run=dry_run
    )
    entry["ok"] = True
    entry["verified"] = not dry_run
    entry["diff"] = merged.get("diff")
    entry["backup"] = merged.get("backup")
    if not dry_run:
        preferences.add_mcp_client("codex")
    return entry


def uninstall_codex(
    entry: dict[str, Any],
    *,
    dry_run: bool,
    runner: RunProc | None,
) -> dict[str, Any]:
    binary = which("codex")
    path = Path(str(entry["configPath"]))
    if binary and dry_run:  # Codex removes its own entry, however it is written.
        entry.update(ok=True, changed=True)
        return entry
    if binary:
        _run([binary, *launcher_mod.codex_remove_argv()[1:]], runner=runner)
    # Raises if an entry is still there. The caller found one, so it is gone now, whichever step removed it.
    config_writers.remove_toml_server(path, dry_run=dry_run)
    entry.update(ok=True, changed=True)
    if not dry_run:
        preferences.remove_mcp_client("codex")
    return entry


def install_json_client(
    entry: dict[str, Any],
    *,
    dry_run: bool,
    restart_claude: bool = False,
) -> dict[str, Any]:
    spec = spec_for(str(entry["client"]))
    path = Path(str(entry["configPath"]))
    server = spec.json_entry(str(entry["command"]), list(entry["args"]))
    entry["server"] = server
    merged = config_writers.merge_json_server(
        path,
        root_key=spec.root_key or "mcpServers",
        entry=server,
        dry_run=dry_run,
        drop_keys=spec.remote_keys,
    )
    entry["ok"] = True
    entry["verified"] = not dry_run
    if merged.get("note"):
        entry["note"] = merged["note"]
    entry["diff"] = merged.get("diff")
    entry["backup"] = merged.get("backup")
    entry["changed"] = merged.get("changed")
    if str(entry["client"]) == "claude-desktop":
        entry["note"] = (
            "Quit and reopen Claude Desktop. Cowork inherits Desktop MCP servers "
            "and cannot take a custom stdio server directly."
        )
        if restart_claude and not dry_run:
            entry["restarted"] = restart_claude_desktop()
    elif spec.id == "antigravity":
        # Antigravity's own switch lives in the entry, and installing leaves it as it is.
        entry["disabled"] = merged["server"].get("disabled") is True
        entry["note"] = (
            TURNED_OFF_NOTE if entry["disabled"]
            else "Restart Antigravity, or start a new `agy` session, to load the tools."
        )
    elif spec.id == "gemini":
        entry["note"] = (
            "This is Gemini CLI. The Gemini app for Mac is separate: add NotesCTL in its settings, "
            "as docs/mcp.md describes."
        )
    if not dry_run:
        preferences.add_mcp_client(str(entry["client"]))
    return entry


def uninstall_file_client(
    entry: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Remove this notesctl from every settings file the client reads, not only its preferred one."""

    spec = spec_for(str(entry["client"]))
    ours: list[Path] = []
    # Try every file before changing the first: one that can't be edited then leaves them all alone.
    # Each pass reads a file's entry again right before removing it.
    for trial in (True,) if dry_run else (True, False):
        ours, other = [], None
        for path, command in _configured_entries(spec.id):
            if command != str(entry["command"]):
                other = other or command
                continue
            if spec.format == "toml":
                config_writers.remove_toml_server(path, dry_run=trial)
            else:
                config_writers.remove_json_server(path, root_key=spec.root_key or "mcpServers", dry_run=trial)
            ours.append(path)
        if not ours:
            return _nothing_to_remove(entry, other)
    entry.update(ok=True, changed=True, configPath=str(ours[0]))
    if not dry_run:
        preferences.remove_mcp_client(spec.id)
    return entry


def _nothing_to_remove(entry: dict[str, Any], configured: str | None) -> dict[str, Any]:
    """The row for a client that has no notesctl entry, or one that runs another notesctl."""

    note = "NotesCTL was not configured." if configured is None else (
        f"Left in place: it points at {configured}, not this notesctl. Run notesctl mcp doctor --fix to repoint it first."
    )
    entry.update(ok=True, changed=False, note=note)
    return entry


def restart_claude_desktop() -> dict[str, Any]:
    quit_result = _run(
        ["osascript", "-e", 'tell application "Claude" to quit'],
        timeout=20,
    )
    time.sleep(0.4)
    open_result = _run(["open", "-a", "Claude"], timeout=10)
    return {
        "quit": quit_result.returncode == 0,
        "opened": open_result.returncode == 0,
    }


def _grok_build_poll_timeout() -> float:
    raw = os.environ.get(_GROK_BUILD_POLL_ENV, "8")
    try:
        value = float(raw)
    except ValueError:
        return 8.0
    return max(0.0, min(value, 60.0))


def poll_grok_build_config(expected_command: str, expected_args: list[str]) -> bool:
    path = clients_mod.home_dir() / ".cursor" / "mcp.json"
    deadline = time.monotonic() + _grok_build_poll_timeout()
    while True:
        server = config_writers.read_json_server(path, root_key="mcpServers")
        if launcher_mod.same_command(server, expected_command, expected_args):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def install_grok_build(
    entry: dict[str, Any],
    *,
    dry_run: bool,
    write_config: bool,
    open_url: OpenUrl | None = None,
) -> dict[str, Any]:
    launcher = str(entry["command"])
    args = list(entry["args"])
    entry["deeplink"] = launcher_mod.grok_build_deeplink(launcher)
    entry["configJson"] = launcher_mod.grok_build_config_json(launcher)
    if write_config:
        entry["strategy"] = STRATEGY_JSON_MERGE
        return install_json_client(entry, dry_run=dry_run)
    entry["strategy"] = STRATEGY_DEEPLINK
    if dry_run:
        entry["ok"] = True
        entry["dryRun"] = True
        entry["note"] = (
            "Open the link so Grok Build asks to install the server. Global ~/.cursor/mcp.json "
            "is required for MCP Apps widgets."
        )
        return entry
    opener = open_url or _open_url
    opened = opener(str(entry["deeplink"]))
    entry["opened"] = opened
    entry["verified"] = poll_grok_build_config(launcher, args)
    entry["ok"] = True
    entry["note"] = (
        "Grok Build should ask to install the server. If it does not, "
        "rerun with --write-config to merge ~/.cursor/mcp.json directly."
    )
    if entry["verified"]:
        preferences.add_mcp_client("grok-build")
    return entry


def install_codex_plugin(*, dry_run: bool, runner: RunProc | None) -> dict[str, Any]:
    """Register the host's marketplace with Codex and install the NotesCTL plugin.

    ChatGPT for Mac and the Codex CLI share ~/.codex, so a plain `codex` MCP
    server that points at this notesctl is removed: otherwise Codex would see
    NotesCTL twice.
    """

    info = clients_mod.detect_codex_plugin()
    marketplace = str(info["marketplace"])
    binary = info.get("codex")
    entry: dict[str, Any] = {
        "client": clients_mod.CODEX_PLUGIN_CLIENT,
        "name": info["name"],
        "strategy": clients_mod.STRATEGY_CODEX_PLUGIN,
        "configPath": info["configPath"],
        "marketplace": marketplace,
        "plugin": clients_mod.CODEX_PLUGIN_SELECTOR,
        "ok": False,
        "verified": False,
    }
    if not info["available"]:
        entry["error"] = f"Not available: {info['detail']}."
        return entry
    codex = str(binary)
    previous = info.get("marketplaceSource")
    replace = previous is not None and previous != marketplace
    commands: list[list[str]] = []
    if replace:
        commands.append([codex, "plugin", "marketplace", "remove", clients_mod.CODEX_PLUGIN_MARKETPLACE])
    if previous != marketplace:
        commands.append([codex, "plugin", "marketplace", "add", marketplace])
    commands.append([codex, "plugin", "add", clients_mod.CODEX_PLUGIN_SELECTOR])
    entry["commands"] = commands
    if dry_run:
        entry.update(ok=True, dryRun=True)
        return entry
    for argv in commands:
        result = _run(argv, timeout=120, runner=runner)
        if result.returncode != 0:
            entry["error"] = ((result.stderr or "") + (result.stdout or "")).strip() or f"{' '.join(argv[1:])} failed"
            return entry
    if replace:
        entry["replacedMarketplace"] = previous
    entry["ok"] = True
    entry["verified"] = bool(clients_mod.detect_codex_plugin()["configured"])
    if not entry["verified"]:
        return {**entry, "ok": False, "error": "Codex did not confirm the plugin is enabled. The existing MCP connection was kept."}
    preferences.add_mcp_client(clients_mod.CODEX_PLUGIN_CLIENT)
    try:
        if _configured_command("codex") == str(launcher_mod.launcher_path()):
            entry["removedCodexServer"] = bool(uninstall_codex(plan_entry("codex"), dry_run=False, runner=runner)["ok"])
    except (OSError, ValueError):
        pass  # The plugin is connected either way; `mcp status` still lists the plain entry.
    entry["note"] = "Start a new conversation in ChatGPT and open Notes in the sidebar."
    return entry


def refresh_installed_plugins() -> list[dict[str, Any]]:
    """Refresh already-enabled plugin caches after replacing the installed host."""
    targets = []
    if clients_mod.detect_codex_plugin()["configured"]:
        targets.append(clients_mod.CODEX_PLUGIN_CLIENT)
    claude = clients_mod.claude_plugin_info()
    if claude["configured"] and claude["available"]:
        targets.append("claude-code")
    return [install_one(client, dry_run=False, write_config=True) for client in targets]


def _is_our_marketplace(plugin: dict[str, Any]) -> bool:
    """Whether the marketplace registered in Codex is this host's, however its path is spelled."""

    source, ours = plugin["marketplaceSource"], plugin["marketplace"]
    if not isinstance(source, str) or source == ours:
        return source == ours
    # When the host app is itself a symlink, uninstalling removes only the link, so the app it points at keeps its plugin.
    if Path(ours).parents[1].is_symlink():
        return False
    try:
        return os.path.samefile(source, ours)
    except (OSError, ValueError):
        return False


def uninstall_codex_plugin(*, dry_run: bool, runner: RunProc | None) -> dict[str, Any]:
    """Remove the NotesCTL plugin and its marketplace from Codex, unless they belong to another NotesCTL."""

    info = clients_mod.detect_codex_plugin()
    entry: dict[str, Any] = {
        "client": clients_mod.CODEX_PLUGIN_CLIENT,
        "name": info["name"],
        "strategy": clients_mod.STRATEGY_CODEX_PLUGIN,
        "ok": True,
        "changed": False,
    }
    source = info["marketplaceSource"]
    if source is not None and not _is_our_marketplace(info):
        entry.update(commands=[], note=f"Left in place: the NotesCTL plugin in Codex comes from {source}, not this NotesCTL.")
        if dry_run:
            entry["dryRun"] = True
        return entry
    binary = info.get("codex")
    commands: list[list[str]] = []
    if binary and source is not None and info["installed"]:
        commands.append([str(binary), "plugin", "remove", clients_mod.CODEX_PLUGIN_SELECTOR])
    if binary and source is not None:
        commands.append([str(binary), "plugin", "marketplace", "remove", clients_mod.CODEX_PLUGIN_MARKETPLACE])
    entry["commands"] = commands
    if not commands:
        entry["note"] = "The NotesCTL plugin was not installed."
    if dry_run:
        entry["dryRun"] = True
        return entry
    for argv in commands:
        result = _run(argv, timeout=120, runner=runner)
        if result.returncode != 0:
            entry["ok"] = False
            entry["error"] = ((result.stderr or "") + (result.stdout or "")).strip() or f"{' '.join(argv[1:])} failed"
            return entry
        entry["changed"] = True
    preferences.remove_mcp_client(clients_mod.CODEX_PLUGIN_CLIENT)
    return entry


def install_path_file(
    path: Path,
    *,
    root_key: str | None,
    client_id: str,
    dry_run: bool,
) -> dict[str, Any]:
    location = clients_mod.location_for_path(path)
    kind = location.kind if location else ("toml" if path.suffix == ".toml" else "json")
    key = root_key or (location.root_key if location else "mcpServers")
    command, args = launcher_mod.server_command(client_id)
    if kind == "toml":
        return config_writers.merge_toml_server(
            path, command=command, args=args, dry_run=dry_run
        )
    # A named app decides the entry shape; for generic, a known file decides it (OpenCode's needs a command array).
    named = spec_for(client_id) if client_id in {spec.id for spec in clients_mod.CLIENT_SPECS} else None
    spec = named if named is not None and client_id != "generic" else clients_mod.spec_for_location(location) or named
    entry = spec.json_entry(command, args) if spec is not None else {"command": command, "args": args}
    return config_writers.merge_json_server(
        path, root_key=key or "mcpServers", entry=entry, dry_run=dry_run, drop_keys=spec.remote_keys if spec else ()
    )


def _client_failure(client_id: str, exc: Exception, *, write_config: bool = False) -> dict[str, Any]:
    """A failed client's row: one unreadable config must not stop the other clients."""

    try:
        entry = plan_entry(client_id, write_config=write_config)
    except (OSError, ValueError):
        entry = {"client": client_id, "name": client_id}
    entry.update(ok=False, verified=False, error=str(exc))
    return entry


def install_one(
    client_id: str,
    *,
    dry_run: bool,
    write_config: bool = False,
    restart_claude: bool = False,
    port: int | None = None,
    https_port: int | None = None,
    runner: RunProc | None = None,
    open_url: OpenUrl | None = None,
    replace_stale: bool = False,
) -> dict[str, Any]:
    """Connect one client. replace_stale lets the Claude Code plugin replace an entry for another installation."""
    try:
        return _install_one(
            client_id,
            dry_run=dry_run,
            write_config=write_config,
            restart_claude=restart_claude,
            port=port,
            https_port=https_port,
            runner=runner,
            open_url=open_url,
            replace_stale=replace_stale,
        )
    except (OSError, ValueError) as exc:
        return _client_failure(client_id, exc, write_config=write_config)


def _install_one(
    client_id: str,
    *,
    dry_run: bool,
    write_config: bool,
    restart_claude: bool,
    port: int | None,
    https_port: int | None,
    runner: RunProc | None,
    open_url: OpenUrl | None,
    replace_stale: bool,
) -> dict[str, Any]:
    if client_id == TAILSCALE_CLIENT:
        if dry_run:
            return {"client": TAILSCALE_CLIENT, "name": tailscale.CLIENT_NAME, "strategy": TAILSCALE_CLIENT, "ok": True, "dryRun": True, "tailscale": tailscale.overview()}
        result = tailscale.install(launcher_mod.launcher_path(), port=port, new_https_port=https_port)
        if result["ok"]:
            preferences.add_mcp_client(TAILSCALE_CLIENT)
        return result
    if client_id == clients_mod.CODEX_PLUGIN_CLIENT:
        return install_codex_plugin(dry_run=dry_run, runner=runner)
    entry = plan_entry(client_id, write_config=write_config)
    strategy = str(entry["strategy"])
    if client_id == "claude-code":
        return install_claude_code(entry, dry_run=dry_run, runner=runner, replace_stale=replace_stale)
    if client_id == "codex":
        if clients_mod.detect_codex_plugin()["configured"]:
            return install_codex_plugin(dry_run=dry_run, runner=runner)
        return install_codex(entry, dry_run=dry_run, runner=runner)
    if client_id == "grok-build":
        return install_grok_build(entry, dry_run=dry_run, write_config=write_config, open_url=open_url)
    if strategy == STRATEGY_SNIPPET:
        entry["ok"] = True
        entry["snippets"] = config_snippets()
        entry["verified"] = False
        return entry
    if spec_for(client_id).format == "toml":
        merged = config_writers.merge_toml_server(
            Path(str(entry["configPath"])), command=str(entry["command"]), args=list(entry["args"]), dry_run=dry_run
        )
        entry["ok"] = True
        entry["verified"] = not dry_run
        entry["diff"] = merged.get("diff")
        if not dry_run:
            preferences.add_mcp_client(client_id)
        return entry
    return install_json_client(entry, dry_run=dry_run, restart_claude=restart_claude)


def _configured_entries(client_id: str) -> Iterator[tuple[Path, str]]:
    """Each settings file that has a notesctl entry, and the command it runs, preferred file first.

    Raises ValueError or OSError when a config file cannot be read, so it is not mistaken for absent.
    """

    spec = spec_for(client_id)
    for relative in spec.config_relatives:
        path = clients_mod.resolve_config(relative)
        if spec.format == "toml":
            server = config_writers.read_toml_server(path, strict=True)
        else:
            server = config_writers.read_json_server(path, root_key=spec.root_key or "mcpServers", strict=True)
        if server is not None:
            command = server.get("command")
            if isinstance(command, list) and command:
                command = command[0]
            if command:
                yield path, str(command)


def _configured_command(client_id: str) -> str | None:
    """The command a client's config currently runs for notesctl, or None when absent."""

    return next((command for _path, command in _configured_entries(client_id)), None)


def uninstall_one(
    client_id: str,
    *,
    dry_run: bool,
    runner: RunProc | None = None,
) -> dict[str, Any]:
    try:
        return _uninstall_one(client_id, dry_run=dry_run, runner=runner)
    except (OSError, ValueError) as exc:
        return _client_failure(client_id, exc)


def _uninstall_one(
    client_id: str,
    *,
    dry_run: bool,
    runner: RunProc | None,
) -> dict[str, Any]:
    if client_id == TAILSCALE_CLIENT:
        if dry_run:
            return {"client": TAILSCALE_CLIENT, "name": tailscale.CLIENT_NAME, "strategy": TAILSCALE_CLIENT, "ok": True, "dryRun": True}
        result = tailscale.remove()
        if result["ok"]:
            preferences.remove_mcp_client(TAILSCALE_CLIENT)
        return result
    if client_id == clients_mod.CODEX_PLUGIN_CLIENT:
        return uninstall_codex_plugin(dry_run=dry_run, runner=runner)
    entry = plan_entry(client_id)
    plugin = clients_mod.claude_plugin_info() if client_id == "claude-code" else {}
    # The plugin and its notesctl-local marketplace are this installation's only
    # when the marketplace is this host's; another one's stay, like its entries.
    if plugin and plugin["marketplaceRegistered"] and plugin["marketplaceSource"] == plugin["marketplace"]:
        binary = which("claude")
        if not binary:
            return {**entry, "ok": False, "error": "Claude Code is needed to remove its plugin."}
        commands = [[binary, "plugin", "marketplace", "remove", "notesctl-local"]]
        if plugin["installed"]:
            commands.insert(0, [binary, "plugin", "uninstall", clients_mod.CLAUDE_PLUGIN_SELECTOR, "--scope", "user"])
        if dry_run:
            return {**entry, "ok": True, "dryRun": True, "strategy": clients_mod.STRATEGY_CLAUDE_PLUGIN, "commands": commands}
        for argv in commands:
            result = _run(argv, timeout=120, runner=runner)
            if result.returncode:
                return {**entry, "ok": False, "error": (result.stderr or result.stdout).strip()}
        preferences.remove_mcp_client("claude-code")
        configured = _configured_command(client_id)
        if configured == str(entry["command"]):
            return uninstall_claude_code(entry, dry_run=False, runner=runner)
        return {**entry, "ok": True, "changed": True, "strategy": clients_mod.STRATEGY_CLAUDE_PLUGIN}
    # Only remove entries that point at this notesctl. A config that points at another
    # install (a different prefix, or a test prefix) is someone else's connection.
    if client_id in ("claude-code", "codex"):
        configured = _configured_command(client_id)
        if configured != str(entry["command"]):
            return _nothing_to_remove(entry, configured)
        remove = uninstall_claude_code if client_id == "claude-code" else uninstall_codex
        return remove(entry, dry_run=dry_run, runner=runner)
    if client_id == "generic":
        entry["ok"] = True
        entry["note"] = "Nothing to remove for generic snippets."
        return entry
    return uninstall_file_client(entry, dry_run=dry_run)


def install_clients(
    client_ids: list[str],
    *,
    yes: bool,
    dry_run: bool,
    write_config: bool = False,
    restart_claude: bool = False,
    port: int | None = None,
    https_port: int | None = None,
    runner: RunProc | None = None,
    open_url: OpenUrl | None = None,
) -> dict[str, Any]:
    if not client_ids:
        return {
            "status": "ok",
            "action": "install",
            "dryRun": dry_run,
            "clients": [],
            "message": (
                "No supported AI app was detected. Pass a client name, or run "
                "notesctl mcp config --for generic."
            ),
        }
    names = [tailscale.CLIENT_NAME if item == TAILSCALE_CLIENT else str(plan_entry(item)["name"]) for item in client_ids]
    if not dry_run and not yes and not _confirm(
        f"Connect NotesCTL to {', '.join(names)}? [Y/n] ",
        yes=yes,
    ):
        return {
            "status": "ok",
            "action": "install",
            "dryRun": True,
            "clients": [plan_entry(item, write_config=write_config) for item in client_ids],
            "message": "Cancelled. Pass --yes to install without prompting.",
        }
    results = [
        install_one(
            client_id,
            dry_run=dry_run,
            write_config=write_config,
            restart_claude=restart_claude,
            port=port,
            https_port=https_port,
            runner=runner,
            open_url=open_url,
        )
        for client_id in client_ids
    ]
    ok = all(item.get("ok") for item in results)
    return {
        "status": "ok" if ok else "error",
        "action": "install",
        "dryRun": dry_run,
        "clients": results,
    }


def uninstall_clients(
    client_ids: list[str] | None,
    *,
    yes: bool,
    dry_run: bool,
    runner: RunProc | None = None,
) -> dict[str, Any]:
    """Disconnect the named clients. None means a full uninstall; an empty list removes nothing."""

    if client_ids is None:
        remembered = preferences.mcp_installed_clients()
        configured = [item["id"] for item in clients_mod.detect_clients() if item.get("detected")]
        client_ids = list(dict.fromkeys([*remembered, *configured]))
        if not client_ids:
            client_ids = list(PRIMARY_CLIENTS)
        # A plugin or marketplace registered from this host would outlive it, even while turned off.
        plugin = clients_mod.detect_codex_plugin()
        if (
            clients_mod.CODEX_PLUGIN_CLIENT not in client_ids
            and plugin["marketplaceSource"] is not None
            and _is_our_marketplace(plugin)
        ):
            client_ids.append(clients_mod.CODEX_PLUGIN_CLIENT)
        # Only a full uninstall stops remote access; a named app leaves it running.
        if TAILSCALE_CLIENT not in client_ids and tailscale.overview()["configured"]:
            client_ids.append(TAILSCALE_CLIENT)
    if not client_ids:
        return {
            "status": "ok",
            "action": "uninstall",
            "dryRun": dry_run,
            "clients": [],
            "message": "No supported AI app was detected, so nothing was removed. Name an app, or use --all.",
        }
    if not dry_run and not yes and not _confirm(
        f"Remove NotesCTL MCP from {', '.join(client_ids)}? [Y/n] ",
        yes=yes,
    ):
        return {
            "status": "ok",
            "action": "uninstall",
            "dryRun": True,
            "clients": [plan_entry(item) for item in client_ids],
            "message": "Cancelled. Pass --yes to uninstall without prompting.",
        }
    results = [
        uninstall_one(client_id, dry_run=dry_run, runner=runner)
        for client_id in client_ids
    ]
    ok = all(item.get("ok") for item in results)
    return {
        "status": "ok" if ok else "error",
        "action": "uninstall",
        "dryRun": dry_run,
        "clients": results,
    }


def config_snippets(*, client_id: str = "generic", fmt: str = "json") -> dict[str, Any]:
    launcher = launcher_mod.launcher_path()
    command, args = launcher_mod.server_command(client_id, launcher=launcher)
    payload = {
        "client": client_id,
        "command": command,
        "args": args,
        "json": clients_mod.json_snippet(client_id, launcher=launcher),
        "toml": clients_mod.toml_snippet(client_id, launcher=launcher),
        "claude-code": launcher_mod.claude_add_command(str(launcher)),
        "codex": launcher_mod.codex_add_command(str(launcher)),
        "grokBuildDeeplink": launcher_mod.grok_build_deeplink(str(launcher)),
        "grokBuildConfig": launcher_mod.grok_build_config_json(str(launcher)),
    }
    spec = spec_for(client_id)
    payload["rootKey"] = spec.root_key
    payload["configPath"] = (
        str(clients_mod.config_path(spec)) if spec.config_relatives else None
    )
    payload["format"] = fmt
    if fmt == "toml":
        payload["text"] = payload["toml"]
    else:
        payload["text"] = json.dumps(payload["json"], indent=2, ensure_ascii=False) + "\n"
    return payload


def emit_install_text(payload: dict[str, Any]) -> None:
    action = payload.get("action") or "install"
    print(C.bold(f"NotesCTL MCP {action}"))
    if payload.get("message"):
        print(C.dim(f"  {payload['message']}"))
    for entry in payload.get("clients") or []:
        label = entry.get("name") or entry.get("client")
        if entry.get("strategy") == STRATEGY_PRINT_COMMAND and entry.get("printCommand"):
            print(f"{label}: run this exact command")
            print(f"  {entry['printCommand']}")
            if entry.get("note"):
                print(C.dim(f"  {entry['note']}"))
            continue
        mark = "OK" if entry.get("ok") else "FAIL"
        color = C.green if entry.get("ok") else C.red
        print(f"[{color(mark)}] {label}: {entry.get('strategy')}")
        if entry.get("snippetText"):
            for line in str(entry["snippetText"]).splitlines():
                print(f"  {line}")
            if entry.get("note"):
                print(C.dim(f"  {entry['note']}"))
            continue
        if entry.get("configPath"):
            print(C.dim(f"  {entry['configPath']}"))
        if entry.get("command"):
            print(C.dim(f"  {entry['command']} {' '.join(entry.get('args') or [])}"))
        if entry.get("deeplink"):
            print(C.dim(f"  {entry['deeplink']}"))
        if entry.get("diff") and entry.get("changed"):
            print(entry["diff"], end="" if str(entry["diff"]).endswith("\n") else "\n")
        if entry.get("note"):
            print(C.dim(f"  {entry['note']}"))
        if entry.get("error"):
            print(C.red(f"  {entry['error']}"))


def attach_onboard_mcp_step(
    data: dict[str, Any],
    *,
    yes: bool,
    json_mode: bool,
    window: bool = False,
) -> dict[str, Any]:
    """Onboard's last step. `window` means the setup window already offers it."""

    detected = [
        item for item in clients_mod.detect_clients() if item.get("detected")
    ]
    plan = [plan_entry(str(item["id"])) for item in detected]
    mcp: dict[str, Any] = {
        "title": "Connect your AI apps",
        "clients": plan,
        "detected": [item["id"] for item in detected],
        "guidance": MCP_ONBOARD_GUIDANCE,
    }
    if json_mode and not yes:
        mcp["status"] = "plan"
        data["mcp"] = mcp
        return data
    if window and not yes:
        mcp["status"] = "window"
        mcp["message"] = "Connect your AI apps in the NotesCTL setup window."
        data["mcp"] = mcp
        if not json_mode:
            print(C.dim(f"  {mcp['message']}"))
        return data
    if not detected:
        mcp["status"] = "none"
        mcp["message"] = (
            "No supported AI app was detected (Claude Code, Claude Desktop, "
            "Codex, Grok Build, Antigravity). Run notesctl mcp install later."
        )
        data["mcp"] = mcp
        if not json_mode:
            print()
            print(C.bold("Connect your AI apps"))
            print(C.dim(f"  {mcp['message']}"))
            print(C.dim(f"  {MCP_ONBOARD_GUIDANCE}"))
        return data
    names = [str(item.get("name") or item["id"]) for item in detected]
    strategies = [
        f"{item.get('name')}: {item.get('strategy')}" for item in plan
    ]
    if not json_mode:
        print()
        print(C.bold("Connect your AI apps"))
        for line in strategies:
            print(f"  {line}")
        print(C.dim(f"  {MCP_ONBOARD_GUIDANCE}"))
    proceed = yes or (
        not json_mode
        and _confirm(
            f"Connect NotesCTL to {', '.join(names)}? [Y/n] ",
            yes=yes,
        )
    )
    if not proceed:
        mcp["status"] = "skipped"
        mcp["message"] = "Skipped. Run notesctl mcp install later."
        data["mcp"] = mcp
        if not json_mode:
            print(C.dim(f"  {mcp['message']}"))
        return data
    result = install_clients(
        [str(item["id"]) for item in detected],
        yes=True,
        dry_run=False,
    )
    mcp["status"] = result.get("status")
    mcp["clients"] = result.get("clients")
    data["mcp"] = mcp
    if not json_mode:
        emit_install_text(result)
        print(C.dim(f"  {MCP_ONBOARD_GUIDANCE}"))
        _offer_tailscale(mcp)
    return data


def _offer_tailscale(mcp: dict[str, Any]) -> None:
    """Optional last onboarding step: serve the tools to the user's other devices. Default is no."""

    view = tailscale.overview()
    mcp["tailscale"] = view
    if not view["installed"] or view["configured"]:
        return
    print()
    print(C.bold("Your other devices (Tailscale)"))
    if not view["ready"] or not view["https"]:
        print(C.dim(f"  {tailscale.state_text(view)}"))
        return
    print(C.dim("  Tailscale is on this Mac. NotesCTL can serve the same tools to your other tailnet devices over HTTPS with a private token."))
    if not _interactive():
        print(C.dim("  Later: notesctl mcp install tailscale"))
        return
    try:
        answer = input("  Serve NotesCTL to your other devices? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer not in {"y", "yes"}:
        print(C.dim("  Skipped. Later: notesctl mcp install tailscale"))
        return
    result = install_one(TAILSCALE_CLIENT, dry_run=False)
    mcp["tailscale"] = tailscale.overview()
    emit_install_text({"action": "install", "clients": [result]})

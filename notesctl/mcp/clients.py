"""MCP client matrix, detection, and config locations."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
from typing import Callable

from . import SERVER_NAME

# Official install strategies for the first-class apps. Other clients use
# a snippet plus an atomic merge into a known config file.
STRATEGY_CLAUDE_CLI = "claude-cli"
STRATEGY_PRINT_COMMAND = "print-command"
STRATEGY_JSON_MERGE = "json-merge"
STRATEGY_TOML_MERGE = "toml-merge"
STRATEGY_CODEX_CLI = "codex-cli"
STRATEGY_DEEPLINK = "deeplink"
STRATEGY_SNIPPET = "snippet"
STRATEGY_TAILSCALE = "tailscale"
STRATEGY_CODEX_PLUGIN = "codex-plugin"

# The NotesCTL plugin for ChatGPT and Codex. The installed Capability Host
# carries its marketplace in Contents/Resources; `codex plugin` registers it.
CODEX_PLUGIN_CLIENT = "codex-plugin"
CODEX_PLUGIN_MARKETPLACE = "notesctl-local"
CODEX_PLUGIN_SELECTOR = "notesctl@notesctl-local"
CLAUDE_PLUGIN_SELECTOR = "notesctl@notesctl-local"
STRATEGY_CLAUDE_PLUGIN = "claude-plugin"

PRIMARY_CLIENTS = ("claude-code", "claude-desktop", "codex", "grok-build", "antigravity")
CONFIG_FOR_CLIENTS = (
    "vscode",
    "zed",
    "windsurf",
    "gemini",
    "lmstudio",
    "xcode",
    "opencode",
    "cline",
    "grok",
    "generic",
)
TAILSCALE_CLIENT = "tailscale"
# Cursor became Grok Build. The app kept its ~/.cursor folder and cursor:// links,
# and entries and commands that use the old name keep working.
RENAMED_CLIENTS = {"cursor": "grok-build"}
KNOWN_CLIENTS = PRIMARY_CLIENTS + CONFIG_FOR_CLIENTS + (CODEX_PLUGIN_CLIENT, TAILSCALE_CLIENT)


@dataclass(frozen=True)
class ConfigLocation:
    """One on-disk MCP config file."""

    relative: str
    source: str
    kind: str  # json | toml | jsonc
    root_key: str | None


# Where each app keeps its MCP servers, and under which key.
CONFIG_LOCATIONS: tuple[ConfigLocation, ...] = (
    ConfigLocation(".codex/config.toml", "codex", "toml", "mcp_servers"),
    ConfigLocation(
        "Library/Application Support/Claude/claude_desktop_config.json",
        "claude_desktop",
        "json",
        "mcpServers",
    ),
    ConfigLocation(".mcp.json", "claude_code", "json", "mcpServers"),
    ConfigLocation(".claude.json", "claude_code", "json", "mcpServers"),
    ConfigLocation(".cursor/mcp.json", "grok-build", "json", "mcpServers"),
    ConfigLocation(".lmstudio/mcp.json", "lmstudio", "json", "mcpServers"),
    ConfigLocation(
        "Library/Developer/Xcode/CodingAssistant/mcp-servers.json",
        "xcode",
        "json",
        "mcpServers",
    ),
    ConfigLocation(".grok/config.toml", "grok", "toml", "mcp_servers"),
    ConfigLocation(".config/grok/config.toml", "grok", "toml", "mcp_servers"),
    ConfigLocation(".config/opencode/opencode.json", "opencode", "json", "mcp"),
    ConfigLocation(".config/opencode/opencode.jsonc", "opencode", "jsonc", "mcp"),
    ConfigLocation(
        "Library/Application Support/Code/User/mcp.json",
        "vscode",
        "json",
        "servers",
    ),
    ConfigLocation(
        "Library/Application Support/Code - Insiders/User/mcp.json",
        "vscode",
        "json",
        "servers",
    ),
    ConfigLocation(".codeium/windsurf/mcp_config.json", "windsurf", "json", "mcpServers"),
    ConfigLocation(".config/zed/settings.json", "zed", "json", "context_servers"),
    ConfigLocation(".gemini/settings.json", "gemini", "json", "mcpServers"),
    ConfigLocation(".gemini/config/mcp_config.json", "antigravity", "json", "mcpServers"),
    ConfigLocation(".copilot/mcp-config.json", "copilot", "json", "mcpServers"),
    ConfigLocation(
        ".cline/data/settings/cline_mcp_settings.json",
        "cline",
        "json",
        "mcpServers",
    ),
    ConfigLocation(".cline/mcp.json", "cline", "json", "mcpServers"),
    ConfigLocation(
        "Library/Application Support/Code/User/globalStorage/"
        "saoudrizwan.claude-dev/settings/cline_mcp_settings.json",
        "cline",
        "json",
        "mcpServers",
    ),
)


@dataclass(frozen=True)
class ClientSpec:
    id: str
    name: str
    default_strategy: str
    source: str
    root_key: str | None
    format: str
    config_relatives: tuple[str, ...]
    extra_json_fields: tuple[tuple[str, object], ...] = ()
    command_array: bool = False  # OpenCode: one "command" array holds the arguments too
    remote_keys: tuple[str, ...] = ()  # what a remote server's entry holds; dropped when NotesCTL writes a local one

    def json_entry(self, command: str, args: list[str]) -> dict[str, object]:
        """The server object this client's JSON config expects."""

        entry: dict[str, object] = (
            {"command": [command, *args]} if self.command_array else {"command": command, "args": list(args)}
        )
        entry.update(self.extra_json_fields)
        return entry


CLIENT_SPECS: tuple[ClientSpec, ...] = (
    ClientSpec(
        "claude-code",
        "Claude Code",
        STRATEGY_CLAUDE_CLI,
        "claude_code",
        "mcpServers",
        "json",
        (".claude.json",),
    ),
    ClientSpec(
        "claude-desktop",
        "Claude Desktop and Cowork",
        STRATEGY_JSON_MERGE,
        "claude_desktop",
        "mcpServers",
        "json",
        ("Library/Application Support/Claude/claude_desktop_config.json",),
    ),
    ClientSpec(
        "codex",
        "Codex",
        STRATEGY_CODEX_CLI,
        "codex",
        "mcp_servers",
        "toml",
        (".codex/config.toml",),
    ),
    ClientSpec(
        "grok-build",
        "Grok Build",
        STRATEGY_DEEPLINK,
        "grok-build",
        "mcpServers",
        "json",
        (".cursor/mcp.json",),
    ),
    # The Antigravity app, its IDE, and the `agy` command read this one file. It does not
    # connect the Gemini app for Mac, which has its own steps (docs/mcp.md).
    ClientSpec(
        "antigravity",
        "Antigravity",
        STRATEGY_JSON_MERGE,
        "antigravity",
        "mcpServers",
        "json",
        (".gemini/config/mcp_config.json",),
        remote_keys=("serverUrl", "url", "headers"),
    ),
    ClientSpec(
        "vscode",
        "Visual Studio Code",
        STRATEGY_JSON_MERGE,
        "vscode",
        "servers",
        "json",
        ("Library/Application Support/Code/User/mcp.json",),
        extra_json_fields=(("type", "stdio"),),
    ),
    ClientSpec(
        "zed",
        "Zed",
        STRATEGY_JSON_MERGE,
        "zed",
        "context_servers",
        "json",
        (".config/zed/settings.json",),
        extra_json_fields=(("source", "custom"),),
    ),
    ClientSpec(
        "windsurf",
        "Windsurf",
        STRATEGY_JSON_MERGE,
        "windsurf",
        "mcpServers",
        "json",
        (".codeium/windsurf/mcp_config.json",),
    ),
    ClientSpec(
        "gemini",
        "Gemini CLI",
        STRATEGY_JSON_MERGE,
        "gemini",
        "mcpServers",
        "json",
        (".gemini/settings.json",),
    ),
    ClientSpec(
        "lmstudio",
        "LM Studio",
        STRATEGY_JSON_MERGE,
        "lmstudio",
        "mcpServers",
        "json",
        (".lmstudio/mcp.json",),
    ),
    ClientSpec(
        "xcode",
        "Xcode Coding Assistant",
        STRATEGY_JSON_MERGE,
        "xcode",
        "mcpServers",
        "json",
        ("Library/Developer/Xcode/CodingAssistant/mcp-servers.json",),
    ),
    ClientSpec(
        "opencode",
        "OpenCode",
        STRATEGY_JSON_MERGE,
        "opencode",
        "mcp",
        "json",
        (".config/opencode/opencode.json",),
        extra_json_fields=(("type", "local"),),
        command_array=True,
    ),
    ClientSpec(
        "cline",
        "Cline",
        STRATEGY_JSON_MERGE,
        "cline",
        "mcpServers",
        "json",
        (
            ".cline/data/settings/cline_mcp_settings.json",
            ".cline/mcp.json",
            "Library/Application Support/Code/User/globalStorage/"
            "saoudrizwan.claude-dev/settings/cline_mcp_settings.json",
        ),
    ),
    ClientSpec(
        "grok",
        "Grok Build in Terminal",
        STRATEGY_TOML_MERGE,
        "grok",
        "mcp_servers",
        "toml",
        (".grok/config.toml", ".config/grok/config.toml"),
    ),
    ClientSpec(
        "generic",
        "Other MCP clients",
        STRATEGY_SNIPPET,
        "generic",
        "mcpServers",
        "json",
        (),
    ),
    # Not a config file: `codex plugin` registers the plugin in ~/.codex/config.toml.
    ClientSpec(
        CODEX_PLUGIN_CLIENT,
        "NotesCTL in ChatGPT",
        STRATEGY_CODEX_PLUGIN,
        CODEX_PLUGIN_CLIENT,
        None,
        "toml",
        (),
    ),
    # Not a config file: the HTTPS endpoint on the user's tailnet (mcp/tailscale.py).
    ClientSpec(
        TAILSCALE_CLIENT,
        "Your other devices (Tailscale)",
        STRATEGY_TAILSCALE,
        "tailscale",
        None,
        "json",
        (),
    ),
)

_BY_ID = {spec.id: spec for spec in CLIENT_SPECS}


def home_dir() -> Path:
    return Path.home()


def claude_config_dir() -> Path:
    """Claude Code's settings folder.

    The claude command honors CLAUDE_CONFIG_DIR. NotesCTL has to look where
    that command reads and writes, or it reports one profile and changes
    another.
    """

    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override).expanduser() if override else home_dir() / ".claude"


def codex_config_path() -> Path:
    """The config.toml the codex command reads and writes, which CODEX_HOME moves out of ~/.codex."""

    override = os.environ.get("CODEX_HOME")
    return (Path(override) if override else home_dir() / ".codex") / "config.toml"


def resolve_config(relative: str) -> Path:
    """A client config file's path. Claude Code moves .claude.json into CLAUDE_CONFIG_DIR when that is set."""

    if relative == ".codex/config.toml":
        return codex_config_path()
    if relative == ".claude.json" and os.environ.get("CLAUDE_CONFIG_DIR"):
        return claude_config_dir() / relative
    return home_dir() / relative


def which(name: str) -> str | None:
    return shutil.which(name)


def application_roots() -> tuple[Path, ...]:
    """App bundles GUI hosts look for. Tests replace this to ignore /Applications."""

    return (Path("/Applications"), home_dir() / "Applications")


def app_exists(*relatives: str) -> Path | None:
    for root in application_roots():
        for relative in relatives:
            path = root / relative
            if path.is_dir():
                return path
    return None


def current_client_id(client_id: str) -> str:
    """The client's id today, for a name an app had before it was renamed."""

    return RENAMED_CLIENTS.get(client_id, client_id)


def spec_for(client_id: str) -> ClientSpec:
    spec = _BY_ID.get(current_client_id(client_id))
    if spec is None:
        known = ", ".join(KNOWN_CLIENTS)
        raise ValueError(f"unknown MCP client '{client_id}'; known clients: {known}")
    return spec


def config_path(spec: ClientSpec, *, index: int = 0) -> Path | None:
    if not spec.config_relatives:
        return None
    return resolve_config(spec.config_relatives[index])


def spec_for_location(location: ConfigLocation | None) -> ClientSpec | None:
    """The client whose config file this is, so a merge writes the entry shape that client reads."""

    if location is None:
        return None
    return next((spec for spec in CLIENT_SPECS if spec.source == location.source), None)


def location_for_path(path: Path) -> ConfigLocation | None:
    resolved = path.expanduser()
    home = home_dir()
    try:
        relative = resolved.resolve().relative_to(home.resolve()).as_posix()
    except (OSError, ValueError):
        relative = resolved.as_posix()
        if relative.startswith(str(home)):
            relative = relative[len(str(home)) :].lstrip("/")
    for location in CONFIG_LOCATIONS:
        if relative == location.relative or resolved.as_posix().endswith(
            "/" + location.relative
        ):
            return location
    return None


def detect_claude_code() -> dict[str, object]:
    claude = which("claude")
    plugin = claude_plugin_info()
    return {
        "id": "claude-code",
        "name": "Claude Code",
        "detected": bool(claude),
        "detail": claude or "claude CLI not on PATH",
        "strategy": (STRATEGY_CLAUDE_PLUGIN if plugin["available"] else STRATEGY_CLAUDE_CLI) if claude else STRATEGY_PRINT_COMMAND,
        "configPath": str(resolve_config(".claude.json")),
    }


def detect_claude_desktop() -> dict[str, object]:
    app = app_exists("Claude.app")
    path = home_dir() / "Library/Application Support/Claude/claude_desktop_config.json"
    return {
        "id": "claude-desktop",
        "name": "Claude Desktop and Cowork",
        "detected": app is not None,
        "detail": str(app) if app else "Claude.app not found",
        "strategy": STRATEGY_JSON_MERGE,
        "configPath": str(path),
        "note": (
            "Restart Claude Desktop after install. Cowork inherits Desktop MCP "
            "servers; Cowork cannot take a custom stdio server directly."
        ),
    }


def detect_codex() -> dict[str, object]:
    binary = which("codex")
    app = app_exists("Codex.app")
    detected = bool(binary) or app is not None
    strategy = STRATEGY_CODEX_CLI if binary else STRATEGY_TOML_MERGE
    return {
        "id": "codex",
        "name": "Codex",
        "detected": detected,
        "detail": binary or (str(app) if app else "codex CLI not on PATH"),
        "strategy": strategy,
        "configPath": str(codex_config_path()),
    }


def detect_grok_build() -> dict[str, object]:
    app = app_exists("Grok Build.app", "Cursor.app")
    cursor_home = home_dir() / ".cursor"
    detected = app is not None or cursor_home.is_dir()
    if app is not None:
        detail = str(app)
    elif cursor_home.is_dir():
        detail = str(cursor_home)
    else:
        detail = "Grok Build.app not found"
    return {
        "id": "grok-build",
        "name": "Grok Build",
        "detected": detected,
        "detail": detail,
        "strategy": STRATEGY_DEEPLINK,
        "configPath": str(cursor_home / "mcp.json"),
        "note": "Global ~/.cursor/mcp.json is required for MCP Apps widgets.",
    }


def detect_antigravity() -> dict[str, object]:
    """Antigravity by its command or its own folders. Gemini CLI has a ~/.gemini too, so that alone is not enough."""

    gemini = home_dir() / ".gemini"
    folders = (path for path in (gemini / "antigravity", gemini / "antigravity-cli") if path.is_dir())
    found = which("agy") or next((str(path) for path in folders), None)
    return {
        "id": "antigravity",
        "name": "Antigravity",
        "detected": found is not None,
        "detail": found or "agy command not on PATH",
        "strategy": STRATEGY_JSON_MERGE,
        "configPath": str(gemini / "config/mcp_config.json"),
    }


def codex_binary() -> str | None:
    """The codex command: PATH first, then the copy inside ChatGPT for Mac."""

    found = which("codex")
    if found:
        return found
    app = app_exists("ChatGPT.app")
    if app is not None:
        bundled = app / "Contents/Resources/codex-cli/bin/codex"
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return str(bundled)
    return None


def codex_plugin_marketplace() -> Path:
    """Both client marketplaces live inside the installed Capability Host."""

    from ..capability_host import app_path

    return app_path() / "Contents/Resources"


def claude_plugin_info() -> dict[str, object]:
    """Read the user-scoped Claude plugin registration and its installed cache."""
    home = claude_config_dir()
    documents = {}
    for name in ("settings.json", "plugins/installed_plugins.json", "plugins/known_marketplaces.json"):
        try:
            value = json.loads((home / name).read_text(encoding="utf-8-sig"))
            documents[name] = value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            documents[name] = {}
    registrations = documents["plugins/installed_plugins.json"].get("plugins", {})
    records = registrations.get(CLAUDE_PLUGIN_SELECTOR, []) if isinstance(registrations, dict) else []
    record = next((item for item in records if isinstance(item, dict) and item.get("scope") == "user"), {}) if isinstance(records, list) else {}
    cache = Path(str(record.get("installPath", "")))
    installed = bool(record) and cache.is_absolute() and (cache / ".mcp.json").is_file()
    enabled = documents["settings.json"].get("enabledPlugins", {})
    configured = installed and isinstance(enabled, dict) and enabled.get(CLAUDE_PLUGIN_SELECTOR) is True
    registered = documents["plugins/known_marketplaces.json"].get("notesctl-local", {})
    source = registered.get("source", {}) if isinstance(registered, dict) else {}
    marketplace = codex_plugin_marketplace()
    from .launcher import launcher_path

    try:
        standard_install = launcher_path() == home_dir() / ".local/bin/notesctl"
    except (OSError, ValueError):
        standard_install = False
    return {
        "available": standard_install and (marketplace / ".claude-plugin/marketplace.json").is_file(),
        "installed": installed,
        "configured": configured,
        "plugin": CLAUDE_PLUGIN_SELECTOR,
        "version": record.get("version"),
        "marketplace": str(marketplace),
        "marketplaceSource": source.get("path") if isinstance(source, dict) else None,
        "marketplaceRegistered": bool(registered),
        "configPath": str(home / "settings.json"),
    }


def _codex_config() -> dict[str, object]:
    import tomllib

    try:
        return tomllib.loads(codex_config_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def detect_codex_plugin() -> dict[str, object]:
    """Whether the ChatGPT plugin can be installed, and whether it is.

    It is offered only when the installed host carries the marketplace and a
    codex command exists to register it.
    """

    marketplace = codex_plugin_marketplace()
    has_marketplace = (marketplace / ".agents/plugins/marketplace.json").is_file()
    binary = codex_binary()
    config = _codex_config()
    marketplaces = config.get("marketplaces")
    registered = marketplaces.get(CODEX_PLUGIN_MARKETPLACE) if isinstance(marketplaces, dict) else None
    plugins = config.get("plugins")
    plugin = plugins.get(CODEX_PLUGIN_SELECTOR) if isinstance(plugins, dict) else None
    configured = isinstance(plugin, dict) and plugin.get("enabled", True) is not False and registered is not None
    if not has_marketplace:
        detail = f"{marketplace} has no plugin marketplace"
    elif binary is None:
        detail = "codex command not found; install ChatGPT for Mac"
    else:
        detail = binary
    return {
        "id": CODEX_PLUGIN_CLIENT,
        "name": "NotesCTL in ChatGPT",
        "detected": has_marketplace and binary is not None,
        "available": has_marketplace and binary is not None,
        "configured": configured,
        "installed": isinstance(plugin, dict),  # also when it is turned off in Codex
        "detail": detail,
        "strategy": STRATEGY_CODEX_PLUGIN,
        "configPath": str(codex_config_path()),
        "marketplace": str(marketplace),
        "marketplaceSource": registered.get("source") if isinstance(registered, dict) else None,
        "codex": binary,
    }


_DETECTORS: dict[str, Callable[[], dict[str, object]]] = {
    "claude-code": detect_claude_code,
    "claude-desktop": detect_claude_desktop,
    "codex": detect_codex,
    "grok-build": detect_grok_build,
    "antigravity": detect_antigravity,
    CODEX_PLUGIN_CLIENT: detect_codex_plugin,
}


def detect_clients(*, primary_only: bool = True) -> list[dict[str, object]]:
    ids = PRIMARY_CLIENTS if primary_only else KNOWN_CLIENTS
    results: list[dict[str, object]] = []
    for client_id in ids:
        detector = _DETECTORS.get(client_id)
        if detector is not None:
            results.append(detector())
            continue
        spec = spec_for(client_id)
        path = config_path(spec)
        results.append(
            {
                "id": spec.id,
                "name": spec.name,
                "detected": bool(path and path.exists()),
                "detail": str(path) if path else spec.name,
                "strategy": spec.default_strategy,
                "configPath": str(path) if path else None,
            }
        )
    return results


def detected_ids() -> list[str]:
    return [str(item["id"]) for item in detect_clients() if item.get("detected")]


def plan_entry(
    client_id: str,
    *,
    launcher: Path | None = None,
    write_config: bool = False,
) -> dict[str, object]:
    """Build one install-plan row with strategy, configPath, command."""

    from .launcher import server_command, server_entry

    detected = {item["id"]: item for item in detect_clients(primary_only=False)}
    info = detected.get(client_id)
    spec = spec_for(client_id) if client_id in _BY_ID else None
    command, args = server_command(client_id, launcher=launcher)
    if info is None and spec is not None:
        path = config_path(spec)
        info = {
            "id": spec.id,
            "name": spec.name,
            "detected": False,
            "strategy": spec.default_strategy,
            "configPath": str(path) if path else None,
        }
    if info is None:
        raise ValueError(f"unknown MCP client '{client_id}'")
    strategy = str(info.get("strategy") or STRATEGY_SNIPPET)
    if client_id == "grok-build" and write_config:
        strategy = STRATEGY_JSON_MERGE
    if client_id == "claude-code" and not which("claude"):
        strategy = STRATEGY_PRINT_COMMAND
    if client_id == "codex" and not which("codex"):
        strategy = STRATEGY_TOML_MERGE
    entry = {
        "client": client_id,
        "name": info.get("name") or client_id,
        "detected": bool(info.get("detected")),
        "strategy": strategy,
        "configPath": info.get("configPath"),
        "command": command,
        "args": args,
        "verified": False,
        "ok": False,
        "server": server_entry(client_id, launcher=launcher),
    }
    if info.get("note"):
        entry["note"] = info["note"]
    if info.get("detail"):
        entry["detail"] = info["detail"]
    return entry


def json_snippet(client_id: str, *, launcher: Path | None = None) -> dict[str, object]:
    from .launcher import server_command

    spec = spec_for(client_id) if client_id in _BY_ID else spec_for("generic")
    root_key = spec.root_key or "mcpServers"
    return {root_key: {SERVER_NAME: spec.json_entry(*server_command(client_id, launcher=launcher))}}


def toml_snippet(client_id: str, *, launcher: Path | None = None) -> str:
    from .config_writers import render_notesctl_toml_table
    from .launcher import server_command

    return render_notesctl_toml_table(*server_command(client_id, launcher=launcher))

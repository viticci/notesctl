"""Serve the MCP endpoint to the user's other devices over Tailscale.

``notesctl mcp install tailscale`` mints a token, installs the LaunchAgent that
runs ``notesctl mcp serve --http`` on loopback, and mounts it at
``https://<mac>.<tailnet>.ts.net/notesctl`` with Tailscale Serve, on HTTPS port
443 or the one given with ``--https-port``. Tailscale terminates HTTPS and only
tailnet devices can reach it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .. import preferences, resilient_links, tailnet
from . import SERVER_NAME
from .http_transport import (
    HTTP_DEFAULT_PORT,
    ensure_http_config,
    http_agent_status,
    http_config_path,
    http_health,
    install_http_agent,
    load_http_config,
    remove_http_agent,
    save_http_config,
)

MOUNT_PATH = f"/{SERVER_NAME}"
DEFAULT_HTTPS_PORT = 443
TOKEN_ENV = "NOTESCTL_MCP_TOKEN"
CLIENT_ID = "tailscale"
CLIENT_NAME = "Your other devices (Tailscale)"


def _target(config: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{config.get('port', HTTP_DEFAULT_PORT)}"


def _settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """The Tailscale part of the endpoint config, or {} when remote access is off."""

    value = config.get("tailscale") if isinstance(config, dict) else None
    return value if isinstance(value, dict) else {}


def https_port(config: dict[str, Any] | None) -> int:
    """The tailnet port in use. Setups from before 1.3.0 have none recorded and use 443."""

    port = _settings(config).get("httpsPort")
    return port if type(port) is int and 1 <= port <= 65535 else DEFAULT_HTTPS_PORT


def configured_https_port() -> int | None:
    """The tailnet port of the MCP endpoint, or None when remote access is off."""

    config = load_http_config()
    return https_port(config) if _settings(config) else None


def tailscale_url(config: dict[str, Any] | None) -> str | None:
    settings = _settings(config)
    if not settings.get("hostname"):
        return None
    port = https_port(config)
    host = settings["hostname"] if port == DEFAULT_HTTPS_PORT else f"{settings['hostname']}:{port}"
    return f"https://{host}{settings.get('path') or MOUNT_PATH}"


def _serves(target: str, port: int) -> bool:
    return (tailnet.mount_target(MOUNT_PATH, https_port=port, strict=True) or "").rstrip("/") == target


def _stop_serving(targets: set[str], port: int) -> tuple[bool, bool]:
    """Remove our own mount on ``port``. Returns whether there was one, and whether it is surely gone now."""

    found = False
    try:
        if any(_serves(target, port) for target in targets):
            found = True
            tailnet.withdraw_path(path=MOUNT_PATH, https_port=port)
        return found, not (found and any(_serves(target, port) for target in targets))
    except tailnet.TailnetError:
        return found, False


def install(launcher: Path, *, port: int | None = None, new_https_port: int | None = None) -> dict[str, Any]:
    """Expose the MCP server to the tailnet: token, LaunchAgent, and Serve mount.

    Without ``new_https_port`` the tailnet port in use stays. With a different
    one, the new address has to work before the old one goes.
    """

    status = tailnet.tailscale_status()
    entry: dict[str, Any] = {"client": CLIENT_ID, "name": CLIENT_NAME, "strategy": CLIENT_ID}
    if not status["installed"]:
        return {**entry, "ok": False, "error": f"Tailscale is not installed on this Mac. Install it from {tailnet.TAILSCALE_DOWNLOAD_URL}, sign in, then rerun."}
    if not status["ready"] or not status["dnsName"]:
        return {**entry, "ok": False, "error": "Tailscale is installed but not connected. Open Tailscale, sign in, then rerun."}
    if not status["https"]:
        return {
            **entry,
            "ok": False,
            "error": "This tailnet has no HTTPS certificate for this Mac. Enable MagicDNS and HTTPS certificates in the Tailscale admin console (DNS page), then rerun.",
        }
    saved = load_http_config()
    old_port = https_port(saved)
    serve_port = new_https_port or old_port
    taken = {
        preferences.get(preferences.TAILNET_EDITOR_PORT): "the template editor (tailnet.editor-port)",
        resilient_links.DEFAULT_HTTPS_PORT: "paragraph links",
    }
    if serve_port in taken:
        return {**entry, "ok": False, "error": f"Port {serve_port} is for {taken[serve_port]}. Choose another --https-port."}
    if serve_port not in {DEFAULT_HTTPS_PORT, old_port}:
        # It could be the template editor, published by hand: pages on one port share browser storage.
        try:
            occupant = tailnet.serve_routes(strict=True).get(serve_port)
        except tailnet.TailnetError as exc:
            return {**entry, "ok": False, "error": str(exc)}
        if occupant:
            return {**entry, "ok": False, "error": f"Port {serve_port} already serves {occupant}. Choose another --https-port."}
    config = ensure_http_config(port=port)
    config["tailscale"] = {"hostname": status["dnsName"], "ips": status["ips"], "path": MOUNT_PATH, "httpsPort": serve_port}
    save_http_config(config)
    previous = _target(saved) if saved else None

    def keep_old_ports() -> None:
        # The route normally still points at the old port. With the new one saved,
        # a retry would take that route for another program's and refuse it.
        old = {**config, "port": saved.get("port", HTTP_DEFAULT_PORT) if saved else config["port"]}
        old["tailscale"] = {**config["tailscale"], "httpsPort": old_port}
        save_http_config(old)
        if old["port"] != config["port"]:
            install_http_agent(launcher)

    agent = install_http_agent(launcher)
    if not agent["ok"]:
        keep_old_ports()
        return {**entry, "ok": False, "error": f"Could not start the endpoint service: {agent['error']}"}
    try:
        tailnet.publish_path(path=MOUNT_PATH, target=_target(config), https_port=serve_port, previous=previous)
    except tailnet.TailnetError as exc:
        keep_old_ports()
        return {**entry, "ok": False, "error": str(exc), "agent": agent}
    health = http_health(config)
    for _ in range(20):
        if health["ok"]:
            break
        time.sleep(0.25)
        health = http_health(config)
    if serve_port != old_port and _settings(saved):
        try:
            works = health["ok"] and _serves(_target(config), serve_port)
        except tailnet.TailnetError:
            works = False
        if not works:
            _stop_serving({_target(config)}, serve_port)
            keep_old_ports()
            return {**entry, "ok": False, "error": f"The endpoint did not answer on port {serve_port}, so it stays on port {old_port}.", "agent": agent}
        _found, gone = _stop_serving({_target(config), previous or _target(config)}, old_port)
        if not gone:
            return {
                **entry,
                "ok": False,
                "url": tailscale_url(config),
                "error": f"NotesCTL now answers at {tailscale_url(config)}, but Tailscale did not confirm that it stopped serving "
                f"port {old_port}. Run 'tailscale serve --https={old_port} --set-path={MOUNT_PATH} off'.",
            }
    return {
        **entry,
        "ok": True,
        "verified": bool(health["ok"]),
        "url": tailscale_url(config),
        "port": config["port"],
        "httpsPort": serve_port,
        "token": config["token"],
        "health": health,
        "agent": agent,
        "snippets": remote_snippets(config),
        "snippetText": snippet_text(config),
        "note": "Devices on your tailnet can now connect with the token. Reprint the commands with `notesctl mcp config --for tailscale`.",
    }


def remove() -> dict[str, Any]:
    """Stop serving. The token stays so reconnecting later keeps existing devices working.

    While an endpoint is set up, Tailscale must confirm that the route is gone.
    No answer is not "nothing is served", so then the settings and the service stay.
    """

    entry: dict[str, Any] = {"client": CLIENT_ID, "name": CLIENT_NAME, "strategy": CLIENT_ID}
    config = load_http_config()
    withdrawn = False
    if config and tailnet.tailscale_path():
        withdrawn, confirmed = _stop_serving({_target(config)}, https_port(config))
        if not confirmed and config.get("tailscale"):
            return {
                **entry,
                "ok": False,
                "changed": False,
                "error": f"Tailscale did not confirm that it stopped serving {MOUNT_PATH}, so remote access may still be on "
                "and its settings were kept. Open Tailscale, then run `notesctl mcp uninstall tailscale` again. "
                f"If you deleted Tailscale, delete {http_config_path()} first.",
            }
    agent = remove_http_agent()
    if config and "tailscale" in config:
        config.pop("tailscale", None)
        save_http_config(config)
    return {
        **entry,
        "ok": True,
        "changed": withdrawn or agent["removed"],
        "note": "The token stays in mcp-http.json so reconnecting later keeps existing devices working; delete that file to discard it.",
    }


def overview() -> dict[str, Any]:
    """Detection plus current endpoint state, for status, doctor, and onboarding."""

    status = tailnet.tailscale_status()
    config = load_http_config()
    configured = bool(config and config.get("tailscale"))
    result: dict[str, Any] = {
        "installed": status["installed"],
        "ready": status.get("ready", False),
        "hostname": status.get("dnsName"),
        "https": status.get("https", False),
        "configured": configured,
        "url": tailscale_url(config),
        "port": config.get("port") if config else None,
        "httpsPort": https_port(config),
    }
    if configured and config is not None:
        agent = http_agent_status()
        served = status["installed"] and tailnet.mount_target(MOUNT_PATH, https_port=https_port(config)) == _target(config)
        health = http_health(config)
        result.update(agentRunning=agent["running"], served=served, healthy=health["ok"], active=agent["running"] and served and health["ok"])
    return result


def remote_snippets(config: dict[str, Any]) -> dict[str, str]:
    """Ready-to-paste connection commands for devices on the tailnet."""

    url = tailscale_url(config) or f"{_target(config)}/"
    token = config["token"]
    desktop = {
        "mcpServers": {
            SERVER_NAME: {
                "command": "npx",
                "args": ["-y", "mcp-remote", url, "--header", "Authorization:${AUTH_HEADER}"],
                "env": {"AUTH_HEADER": f"Bearer {token}"},
            }
        }
    }
    return {
        "url": url,
        "token": token,
        "claude-code": f'claude mcp add --transport http --scope user {SERVER_NAME} {url} --header "Authorization: Bearer {token}"',
        "codex": f"export {TOKEN_ENV}={token}   # add to ~/.zshrc\ncodex mcp add {SERVER_NAME} --url {url} --bearer-token-env-var {TOKEN_ENV}",
        "claude-desktop": json.dumps(desktop, indent=2),
        "json": json.dumps({"mcpServers": {SERVER_NAME: {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2),
        "curl": f"curl -s {url}/health",
    }


def snippet_text(config: dict[str, Any]) -> str:
    snippets = remote_snippets(config)
    desktop = "\n".join("  " + line for line in snippets["claude-desktop"].splitlines())
    codex = snippets["codex"].replace("\n", "\n  ")
    return (
        f"Endpoint: {snippets['url']}\n"
        f"Token: {snippets['token']}\n\n"
        f"Claude Code on another device:\n  {snippets['claude-code']}\n\n"
        f"Codex on another device:\n  {codex}\n\n"
        f"Claude Desktop on another device (needs Node for mcp-remote):\n{desktop}\n\n"
        f"Health check (no token):\n  {snippets['curl']}\n"
    )


def state_text(view: dict[str, Any]) -> str:
    """One line for `mcp status`."""

    if not view["installed"]:
        return "Tailscale not installed"
    if view["configured"]:
        if view.get("active"):
            return f"serving at {view['url']}"
        missing = []
        if not view.get("agentRunning"):
            missing.append("service not running")
        if not view.get("served"):
            missing.append("Serve mount missing")
        if not view.get("healthy"):
            missing.append("not answering")
        return "configured but not serving (" + ", ".join(missing) + "); run notesctl mcp install tailscale to repair"
    if not view["ready"]:
        return "Tailscale installed but not connected"
    if not view["https"]:
        return "available once MagicDNS and HTTPS certificates are enabled for the tailnet"
    return "available; run notesctl mcp install tailscale"

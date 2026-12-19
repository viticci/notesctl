"""Serve the MCP endpoint to the user's other devices over Tailscale.

``notesctl mcp install tailscale`` mints a token, installs the LaunchAgent that
runs ``notesctl mcp serve --http`` on loopback, and mounts it at
``https://<mac>.<tailnet>.ts.net/notesctl`` with Tailscale Serve. Tailscale
terminates HTTPS and only tailnet devices can reach it.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .. import tailnet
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
TOKEN_ENV = "NOTESCTL_MCP_TOKEN"
CLIENT_ID = "tailscale"
CLIENT_NAME = "Your other devices (Tailscale)"


def _target(config: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{config.get('port', HTTP_DEFAULT_PORT)}"


def tailscale_url(config: dict[str, Any] | None) -> str | None:
    tailscale = config.get("tailscale") if isinstance(config, dict) and isinstance(config.get("tailscale"), dict) else None
    if not tailscale or not tailscale.get("hostname"):
        return None
    return f"https://{tailscale['hostname']}{tailscale.get('path') or MOUNT_PATH}"


def _serves(target: str) -> bool:
    return (tailnet.mount_target(MOUNT_PATH, strict=True) or "").rstrip("/") == target


def install(launcher: Path, *, port: int | None = None) -> dict[str, Any]:
    """Expose the MCP server to the tailnet: token, LaunchAgent, and Serve mount."""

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
    config = ensure_http_config(port=port)
    config["tailscale"] = {"hostname": status["dnsName"], "ips": status["ips"], "path": MOUNT_PATH}
    save_http_config(config)
    previous = _target(saved) if saved else None

    def keep_old_port() -> None:
        # The route normally still points at the old port. With the new one saved,
        # a retry would take that route for another program's and refuse it.
        if previous and previous != _target(config):
            save_http_config({**config, "port": saved.get("port", HTTP_DEFAULT_PORT)})
            install_http_agent(launcher)

    agent = install_http_agent(launcher)
    if not agent["ok"]:
        keep_old_port()
        return {**entry, "ok": False, "error": f"Could not start the endpoint service: {agent['error']}"}
    try:
        tailnet.publish_path(path=MOUNT_PATH, target=_target(config), previous=previous)
    except tailnet.TailnetError as exc:
        keep_old_port()
        return {**entry, "ok": False, "error": str(exc), "agent": agent}
    health = http_health(config)
    for _ in range(20):
        if health["ok"]:
            break
        time.sleep(0.25)
        health = http_health(config)
    return {
        **entry,
        "ok": True,
        "verified": bool(health["ok"]),
        "url": tailscale_url(config),
        "port": config["port"],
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
        try:
            if _serves(_target(config)):
                tailnet.withdraw_path(path=MOUNT_PATH)
                withdrawn = True
            confirmed = not (withdrawn and _serves(_target(config)))
        except tailnet.TailnetError:
            confirmed = False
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
    }
    if configured and config is not None:
        agent = http_agent_status()
        served = status["installed"] and tailnet.mount_target(MOUNT_PATH) == _target(config)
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

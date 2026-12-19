"""Bring NotesCTL's background services up on the user's tailnet.

NotesCTL has two background services:

* the **paragraph-link resolver**, which repairs and opens resilient paragraph
  links, and
* the **template editor**, the local web app for building Markdown export
  templates.

Both listen on loopback only. The ``tailnet.auto-serve`` preference keeps both
of them published to the user's own tailnet through Tailscale Serve, so other
devices they own can reach them over HTTPS. Nothing here ever uses Funnel, so
nothing is ever exposed to the public internet.

Ownership differs between the two, and that is deliberate. The editor service
exists only because the preference asked for it, so turning the preference off
stops it. The resolver has its own explicit lifecycle through ``paragraph-link
setup`` and ``paragraph-link disable``; the preference only ever starts it, and
never turns it off behind the user's back.
"""

from __future__ import annotations

import http.client
import os
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import launch_agents, preferences, resilient_links, tailnet, template_editor
from .paragraph_links import ParagraphLinkError


EDITOR_LABEL = template_editor.EDITOR_LABEL
READY_TIMEOUT = 8.0
REMOTE_TIMEOUT = 10.0


class ServiceError(RuntimeError):
    """A NotesCTL background service could not be started or stopped."""


def _health(url: str, timeout: float = 2.0) -> bool:
    try:
        with urlopen(Request(url, headers={"User-Agent": "NotesCTL/health"}), timeout=timeout) as response:
            return response.status == 200
    except (OSError, TypeError, ValueError, URLError, http.client.HTTPException):
        # HTTPException covers a listener that does not speak HTTP.
        return False


def editor_launch_agent_path() -> Path:
    override = os.environ.get("NOTESCTL_EDITOR_LAUNCH_AGENT")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/LaunchAgents" / f"{EDITOR_LABEL}.plist"


def _editor_target() -> str:
    return f"http://127.0.0.1:{template_editor.DEFAULT_SERVICE_PORT}"


def editor_status() -> dict:
    """Report the template editor service without changing anything."""

    state = tailnet.tailscale_status()
    https_port = preferences.get(preferences.TAILNET_EDITOR_PORT)
    agent = editor_launch_agent_path()
    agent_loaded = launch_agents.is_loaded(EDITOR_LABEL, agent)
    active = template_editor.active_marker_path().is_file()
    local_ready = _health(f"{_editor_target()}/health")
    published = tailnet.route_target(https_port) == _editor_target()
    dns_name = state.get("dnsName")
    origin = tailnet.base_url(dns_name, https_port) if dns_name else None
    return {
        "available": bool(active and agent_loaded and local_ready and published and origin),
        "active": active,
        "origin": origin,
        "httpsPort": https_port,
        "loopbackPort": template_editor.DEFAULT_SERVICE_PORT,
        "published": published,
        "localEditorReady": local_ready,
        "tailscale": state,
        "launchAgent": {
            "path": str(agent),
            "installed": agent.is_file(),
            "loaded": agent_loaded,
        },
    }


def editor_service_url(template: str | None = None) -> str:
    """Return the tokenized editor URL, opening a saved template if named.

    Treat the result as a credential.
    """

    state = editor_status()
    if not state["origin"]:
        raise ServiceError("Tailscale is not ready, so the editor has no tailnet URL yet")
    if not state["available"]:
        raise ServiceError(
            "the editor service is unavailable; enable it with "
            "notesctl config set tailnet.auto-serve true"
        )
    token = template_editor.service_token(create=False)
    if not token:
        raise ServiceError("the editor service has no stored token; enable it first")
    query = "?" + urlencode({"template": template}) if template else ""
    return f"{state['origin']}/{query}#token={token}"


def enable_editor() -> dict:
    """Start the always-on editor and publish it on the tailnet."""

    state = tailnet.tailscale_status()
    if not state.get("installed"):
        raise ServiceError(
            "Tailscale is required to publish the template editor; install it from "
            + tailnet.TAILSCALE_DOWNLOAD_URL
        )
    if not state.get("ready") or not state.get("dnsName"):
        raise ServiceError("Open Tailscale and sign in before publishing the template editor")

    https_port = preferences.get(preferences.TAILNET_EDITOR_PORT)
    template_editor.service_token()
    launch_agents.write_marker(template_editor.active_marker_path(), True)
    try:
        launch_agents.bootstrap(EDITOR_LABEL, editor_launch_agent_path())
        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline:
            if _health(f"{_editor_target()}/health"):
                break
            time.sleep(0.2)
        else:
            raise ServiceError("the local template editor did not become ready")
        tailnet.publish(https_port=https_port, target=_editor_target())
        origin = tailnet.base_url(state["dnsName"], https_port)
        deadline = time.monotonic() + REMOTE_TIMEOUT
        while time.monotonic() < deadline:
            if _health(f"{origin}/health", timeout=3):
                return {**editor_status(), "status": "enabled"}
            time.sleep(0.3)
        raise ServiceError(
            "Tailscale HTTPS was configured, but the editor did not answer on the tailnet"
        )
    except (ServiceError, launch_agents.LaunchAgentError, tailnet.TailnetError) as exc:
        disable_editor()
        raise ServiceError(str(exc)) from exc


def disable_editor(*, https_port: int | None = None) -> dict:
    """Stop the editor service and remove its tailnet route.

    Teardown is as careful as publishing: a port is only withdrawn when it
    still points at this editor. Otherwise `config set` could quietly delete a
    Serve route belonging to something else entirely. When launchd runs the
    editor from another installation's plist, such as the installed one while
    NOTESCTL_EDITOR_LAUNCH_AGENT points at a scratch path, that job, its route,
    and the marker it watches all stay as they are.

    Turning our own editor off also deletes its stored token, so the URL a
    user shared stops working and the next start mints a new one.
    """

    marker = template_editor.active_marker_path()
    foreign = launch_agents.foreign_record(EDITOR_LABEL, editor_launch_agent_path())
    if foreign is not None:
        if not launch_agents.record_watches(foreign, marker):
            launch_agents.write_marker(marker, False)
        return {
            "status": "unchanged",
            "available": False,
            "reason": "another NotesCTL installation runs the editor",
        }
    launch_agents.write_marker(marker, False)
    port = https_port if https_port is not None else preferences.get(preferences.TAILNET_EDITOR_PORT)
    if tailnet.route_target(port) == _editor_target():
        tailnet.withdraw(https_port=port)
    if launch_agents.is_loaded(EDITOR_LABEL, editor_launch_agent_path()):
        launch_agents.bootout(EDITOR_LABEL)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _health(f"{_editor_target()}/health"):
            break
        time.sleep(0.1)
    template_editor.token_path().unlink(missing_ok=True)
    return {"status": "disabled", "available": False, "localEditorReady": False}


def withdraw_owned_routes(
    *, resolver: bool = True, editor: bool = True, editor_port: int | None = None
) -> dict:
    """Withdraw NotesCTL's own tailnet routes and nothing else.

    Uninstall runs this while the package still exists, so Tailscale is found
    the same way publishing found it. Each port loses only its "/" route, and
    only while that route still proxies the resolver or the editor. Another
    service's route and other path mounts on the same port stay published.
    Uninstall turns `resolver` or `editor` off when another install's job
    serves that route. Best effort: it never raises.
    """

    port = (
        editor_port
        if editor_port is not None
        else preferences.get(preferences.TAILNET_EDITOR_PORT)
    )
    return {
        "resolver": resolver
        and tailnet.withdraw_owned(
            https_port=resilient_links.DEFAULT_HTTPS_PORT,
            target=resilient_links.resolver_target(),
        ),
        "editor": editor
        and tailnet.withdraw_owned(https_port=port, target=_editor_target()),
    }


def ensure_resolver() -> dict:
    """Start the resolver when the preference asks for it and it can run.

    Missing prerequisites are reported, never raised: a preference should not
    turn an unrelated command into a failure.
    """

    current = resilient_links.status()
    if current.get("available"):
        return {"action": "already_running", "available": True}
    if not current.get("tailscale", {}).get("ready"):
        return {"action": "blocked", "available": False, "reason": "tailscale_not_ready"}
    if not current.get("capabilityHost", {}).get("ready"):
        return {
            "action": "blocked",
            "available": False,
            "reason": "capability_host_unavailable",
        }
    if not current.get("linkService", {}).get("available"):
        return {"action": "blocked", "available": False, "reason": "link_service_unavailable"}
    if not current.get("launchAgent", {}).get("installed"):
        return {"action": "blocked", "available": False, "reason": "launch_agent_missing"}
    try:
        resilient_links.enable()
    except ParagraphLinkError as exc:
        return {"action": "failed", "available": False, "reason": str(exc)}
    return {"action": "started", "available": True}


def apply_preferences() -> dict:
    """Reconcile both services with the current preferences."""

    auto_serve = preferences.get(preferences.TAILNET_AUTO_SERVE)
    if not auto_serve:
        return {
            "status": "ok",
            "autoServe": False,
            "editor": disable_editor(),
            "resolver": {"action": "unchanged", "reason": "resolver keeps its own explicit lifecycle"},
        }
    state = tailnet.tailscale_status()
    if not state.get("ready"):
        return {
            "status": "waiting",
            "autoServe": True,
            "editor": {"action": "blocked", "reason": "tailscale_not_ready"},
            "resolver": {"action": "blocked", "reason": "tailscale_not_ready"},
            "tailscale": state,
        }
    editor = editor_status()
    if editor["available"]:
        editor_result = {**editor, "status": "already_running"}
    else:
        editor_result = enable_editor()
    return {
        "status": "ok",
        "autoServe": True,
        "editor": editor_result,
        "resolver": ensure_resolver(),
    }


def status() -> dict:
    """One combined view of both services, for `config status` and doctor."""

    return {
        "status": "ok",
        "preferences": preferences.read(),
        "editor": editor_status(),
        "resolver": resilient_links.status(),
    }

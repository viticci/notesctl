"""Optional Tailscale delivery for self-healing paragraph links."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import launch_agents, read_broker, tailnet, url_handler
from .paragraph_links import ParagraphLinkError, canonical_uuid

# Re-exported so callers and tests keep one import site for Tailscale state.
from .tailnet import TAILSCALE_DOWNLOAD_URL, TailnetError, tailscale_path, tailscale_status  # noqa: F401


CONFIG_VERSION = 1
CONFIG_LIMIT = 64 * 1024
DEFAULT_LOOPBACK_PORT = 9391
DEFAULT_HTTPS_PORT = 9390
RESOLVER_LABEL = "net.macstories.notesctl.resolver"


def config_path() -> Path:
    override = os.environ.get("NOTESCTL_RESILIENT_LINKS_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/Application Support/NotesCTL/resilient-links.json"


def active_marker_path() -> Path:
    override = os.environ.get("NOTESCTL_RESOLVER_ACTIVE_MARKER")
    if override:
        return Path(override).expanduser()
    return config_path().with_name("resolver-active")


def _set_active(active: bool) -> None:
    launch_agents.write_marker(active_marker_path(), active)


def launch_agent_path() -> Path:
    override = os.environ.get("NOTESCTL_RESOLVER_LAUNCH_AGENT")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/LaunchAgents" / f"{RESOLVER_LABEL}.plist"


def _validated_config(payload: object) -> dict:
    if not isinstance(payload, dict) or type(payload.get("version")) is not int:
        return {}
    if payload["version"] != CONFIG_VERSION or not isinstance(payload.get("enabled"), bool):
        return {}

    dns_name = payload.get("dnsName")
    base_url = payload.get("baseUrl")
    loopback_port = payload.get("loopbackPort")
    https_port = payload.get("httpsPort")
    if (
        not isinstance(dns_name, str)
        or not dns_name
        or len(dns_name) > 253
        or any(character.isspace() or character in "/:@" for character in dns_name)
        or not isinstance(base_url, str)
        or not base_url
        or len(base_url) > 2048
        or type(loopback_port) is not int
        or not 1 <= loopback_port <= 65535
        or type(https_port) is not int
        or not 1 <= https_port <= 65535
    ):
        return {}
    try:
        parsed = urlsplit(base_url)
        parsed_port = parsed.port
    except ValueError:
        return {}
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or parsed_port != https_port
        or parsed.hostname.rstrip(".").casefold() != dns_name.rstrip(".").casefold()
    ):
        return {}
    return {
        "version": CONFIG_VERSION,
        "enabled": payload["enabled"],
        "baseUrl": base_url.rstrip("/"),
        "dnsName": dns_name.rstrip("."),
        "loopbackPort": loopback_port,
        "httpsPort": https_port,
    }


def _read_config() -> dict:
    try:
        raw = config_path().read_bytes()
        if len(raw) > CONFIG_LIMIT:
            return {}
        payload = json.loads(raw.decode("utf-8"))
    except (
        FileNotFoundError,
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
    ):
        return {}
    return _validated_config(payload)


def _write_config(payload: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    validated = _validated_config(payload)
    if not validated:
        raise ParagraphLinkError("refusing to write an invalid resilient-links configuration")
    encoded = (json.dumps(validated, indent=2, sort_keys=True) + "\n").encode()
    if len(encoded) > CONFIG_LIMIT:
        raise ParagraphLinkError("resilient-links configuration exceeds its safety limit")
    fd, temporary = tempfile.mkstemp(prefix=".resilient-links.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _agent_loaded() -> bool:
    return launch_agents.is_loaded(RESOLVER_LABEL, launch_agent_path())


def _health(url: str, timeout: float = 2.0) -> bool:
    try:
        with urlopen(Request(url, headers={"User-Agent": "NotesCTL/health"}), timeout=timeout) as response:
            return response.status == 200
    except (OSError, TypeError, ValueError, URLError, http.client.HTTPException):
        # HTTPException covers a listener that does not speak HTTP.
        return False


def capability_host_status() -> dict:
    """Return the narrow host readiness needed for paragraph-link healing."""

    host = read_broker.status(timeout=5, full=False)
    return {
        "available": bool(host.get("available")),
        "ready": bool(host.get("ready")),
        "protocolVersion": host.get("protocolVersion"),
        "expectedProtocolVersion": host.get("expectedProtocolVersion"),
        "socket": host.get("socket"),
        "launchAgent": host.get("launchAgent"),
        "error": host.get("error"),
    }


def status(*, check_remote: bool = False) -> dict:
    config = _read_config()
    tailscale = tailscale_status()
    capability_host = capability_host_status()
    link_service = url_handler.status()
    agent = launch_agent_path()
    loopback_port = config.get("loopbackPort", DEFAULT_LOOPBACK_PORT)
    https_port = config.get("httpsPort", DEFAULT_HTTPS_PORT)
    base_url = config.get("baseUrl")
    local_ready = _health(f"http://127.0.0.1:{loopback_port}/health")
    remote_ready = _health(f"{base_url}/health", timeout=4) if check_remote and base_url else None
    configured = config.get("enabled") is True
    active = active_marker_path().is_file()
    agent_loaded = _agent_loaded()
    ready = bool(
        configured
        and active
        and tailscale.get("ready")
        and capability_host.get("ready")
        and link_service.get("available")
        and agent_loaded
        and local_ready
    )
    if check_remote:
        ready = bool(ready and remote_ready)
    return {
        "status": "ok" if ready else "setup_required",
        "available": ready,
        "configured": configured,
        "active": active,
        "baseUrl": base_url,
        "loopbackPort": loopback_port,
        "httpsPort": https_port,
        "tailscale": tailscale,
        "capabilityHost": capability_host,
        "linkService": link_service,
        "resolverExecutable": link_service.get("resolverExecutable"),
        "resolverExecutableReady": bool(
            link_service.get("resolverExecutableReady")
        ),
        "launchAgent": {
            "path": str(agent),
            "installed": agent.is_file(),
            "loaded": agent_loaded,
        },
        "localResolverReady": local_ready,
        "remoteResolverReady": remote_ready,
    }


def resilient_url(anchor_id: str, *, config: dict | None = None) -> str:
    payload = _validated_config(config) if config is not None else _read_config()
    base_url = payload.get("baseUrl", "")
    if payload.get("enabled") is not True:
        raise ParagraphLinkError(
            "resilient paragraph links are not set up; run 'notesctl paragraph-link setup'"
        )
    anchor = canonical_uuid(anchor_id, label="anchor ID")
    return f"{base_url}/paragraph/{anchor}"


def resolver_target(loopback_port: int = DEFAULT_LOOPBACK_PORT) -> str:
    return f"http://127.0.0.1:{loopback_port}"


def _withdraw_route(
    https_port: int = DEFAULT_HTTPS_PORT,
    loopback_port: int = DEFAULT_LOOPBACK_PORT,
) -> None:
    # Withdraw only the resolver's own route. Another service or the user may
    # serve this port, which is why a setup can fail in the first place.
    tailnet.withdraw_owned(
        https_port=https_port, target=resolver_target(loopback_port)
    )


def _bootstrap_agent() -> None:
    try:
        launch_agents.bootstrap(RESOLVER_LABEL, launch_agent_path())
    except launch_agents.LaunchAgentError as exc:
        raise ParagraphLinkError(str(exc)) from exc


def enable() -> dict:
    tailscale = tailscale_status()
    if not tailscale.get("installed"):
        raise ParagraphLinkError("Tailscale is required for resilient links; install it from tailscale.com/download/mac")
    if not tailscale.get("ready"):
        raise ParagraphLinkError("Open Tailscale and sign in before enabling resilient links")
    capability_host = capability_host_status()
    if not capability_host.get("ready"):
        raise ParagraphLinkError(
            "NotesCTL Capability Host is not ready; run 'notesctl doctor --json'"
        )
    link_service = url_handler.status()
    if not link_service.get("available"):
        raise ParagraphLinkError(
            "NotesCTL Link Service is not ready; run 'notesctl url-handler --json'"
        )
    _set_active(True)
    try:
        return _enable_active_resolver(tailscale)
    except Exception:
        _set_active(False)
        try:
            config_path().unlink()
        except FileNotFoundError:
            pass
        _withdraw_route()
        subprocess.run(
            ["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{RESOLVER_LABEL}"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        raise


def _enable_active_resolver(tailscale: dict) -> dict:
    _bootstrap_agent()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if _health(f"http://127.0.0.1:{DEFAULT_LOOPBACK_PORT}/health"):
            break
        time.sleep(0.2)
    else:
        raise ParagraphLinkError("the local resilient-link resolver did not become ready")

    try:
        tailnet.publish(https_port=DEFAULT_HTTPS_PORT, target=resolver_target())
    except TailnetError as exc:
        raise ParagraphLinkError(str(exc)) from exc
    base_url = tailnet.base_url(tailscale["dnsName"], DEFAULT_HTTPS_PORT)
    payload = {
        "version": CONFIG_VERSION,
        "enabled": True,
        "baseUrl": base_url,
        "dnsName": tailscale["dnsName"],
        "loopbackPort": DEFAULT_LOOPBACK_PORT,
        "httpsPort": DEFAULT_HTTPS_PORT,
    }
    _write_config(payload)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if _health(f"{base_url}/health", timeout=3):
            result = status(check_remote=True)
            if result.get("available"):
                return {**result, "status": "enabled"}
        time.sleep(0.3)
    try:
        config_path().unlink()
    except FileNotFoundError:
        pass
    _withdraw_route()
    raise ParagraphLinkError("Tailscale HTTPS was configured, but its private endpoint did not become reachable")


def disable() -> dict:
    config = _read_config()
    _set_active(False)
    _withdraw_route(
        config.get("httpsPort", DEFAULT_HTTPS_PORT),
        config.get("loopbackPort", DEFAULT_LOOPBACK_PORT),
    )
    subprocess.run(
        ["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{RESOLVER_LABEL}"],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    try:
        config_path().unlink()
    except FileNotFoundError:
        pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _health(
            f"http://127.0.0.1:{config.get('loopbackPort', DEFAULT_LOOPBACK_PORT)}/health"
        ):
            return {"status": "disabled", "available": False, "localResolverReady": False}
        time.sleep(0.1)
    raise ParagraphLinkError("the resilient-link resolver did not stop cleanly")

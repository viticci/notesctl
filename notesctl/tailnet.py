"""Tailscale Serve plumbing shared by NotesCTL's local services.

NotesCTL runs two loopback HTTP services: the paragraph-link resolver and the
Markdown template editor. Neither one ever listens on a public interface. When
the user opts in, Tailscale Serve publishes a loopback port to that user's own
tailnet over HTTPS, so their other devices can reach it without exposing
anything to the internet. Funnel (public exposure) is never used.

This module owns every Tailscale invocation so both services share one
audited surface.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download/mac"
STATUS_LIMIT = 1024 * 1024
SERVE_TIMEOUT = 20
WITHDRAW_TIMEOUT = 15


class TailnetError(RuntimeError):
    """A Tailscale Serve operation could not be completed."""


def _valid_port(port: object) -> int:
    if type(port) is not int or not 1 <= port <= 65535:
        raise TailnetError(f"invalid tailnet HTTPS port: {port!r}")
    return port


def tailscale_path() -> Path | None:
    override = os.environ.get("NOTESCTL_TAILSCALE_PATH")
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_file() else None
    found = shutil.which("tailscale")
    if found:
        return Path(found)
    # os.path.isfile: a folder this account cannot read is "not there", not an error.
    for candidate in (
        Path("/usr/local/bin/tailscale"),
        Path("/opt/homebrew/bin/tailscale"),
        Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def _run_tailscale(arguments: list[str], *, timeout: int) -> subprocess.CompletedProcess | None:
    binary = tailscale_path()
    if not binary:
        return None
    try:
        return subprocess.run(
            [str(binary), *arguments],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _bounded_json(proc: subprocess.CompletedProcess | None) -> dict:
    payload = _read_json(proc)
    return payload if isinstance(payload, dict) else {}


def _read_json(proc: subprocess.CompletedProcess | None) -> object:
    """Parse a tool's JSON output, or return ``_UNREADABLE`` when it failed."""

    if proc is None or proc.returncode != 0:
        return _UNREADABLE
    stdout = proc.stdout if isinstance(proc.stdout, str) else ""
    if len(stdout.encode("utf-8")) > STATUS_LIMIT:
        return _UNREADABLE
    try:
        return json.loads(stdout)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        return _UNREADABLE


_UNREADABLE = object()


def _serve_status(*, strict: bool = False) -> dict:
    """Read ``tailscale serve status --json``.

    Lookups and teardown treat an unreadable status as "nothing published".
    Publishing passes ``strict``: a failed or timed-out status says nothing
    about the port, and ``serve --bg`` would replace whatever the user has
    there, so it raises instead.
    """

    proc = _run_tailscale(["serve", "status", "--json"], timeout=8)
    if proc is not None and proc.returncode == 0 and not str(proc.stdout or "").strip():
        return {}  # A clean exit with no output: nothing is published.
    payload = _read_json(proc)
    if payload is _UNREADABLE and strict:
        raise TailnetError(
            "could not read Tailscale Serve status, so NotesCTL cannot tell "
            "whether the port is free; check that Tailscale is running and retry"
        )
    # Tailscale prints `null` or `{}` when nothing is published.
    return payload if isinstance(payload, dict) else {}


def tailscale_status() -> dict:
    """Describe whether Tailscale is installed and signed in.

    Readiness is `BackendState == "Running"` plus a tailnet name. `Self.Online`
    is reported but deliberately not part of the gate: it flaps to false on a
    node that is demonstrably serving traffic, and refusing to publish then
    produces a misleading "sign in" error. Reachability is proven where it
    matters, by the callers' HTTPS health check. A present `Online` of an
    unexpected type still fails closed, because that means an unfamiliar
    payload shape.
    """

    binary = tailscale_path()
    if not binary:
        return {
            "installed": False,
            "ready": False,
            "state": "not_installed",
            "downloadUrl": TAILSCALE_DOWNLOAD_URL,
        }
    payload = _bounded_json(_run_tailscale(["status", "--json"], timeout=8))
    self_info = payload.get("Self") if isinstance(payload.get("Self"), dict) else {}
    raw_dns_name = self_info.get("DNSName")
    dns_name = raw_dns_name.rstrip(".") if isinstance(raw_dns_name, str) else ""
    raw_backend = payload.get("BackendState")
    backend = raw_backend if isinstance(raw_backend, str) and raw_backend else "Unknown"
    raw_online = self_info.get("Online")
    known_shape = raw_online is None or isinstance(raw_online, bool)
    online = raw_online if isinstance(raw_online, bool) else known_shape
    ready = backend == "Running" and bool(dns_name) and known_shape
    raw_ips = self_info.get("TailscaleIPs")
    ips = [ip for ip in raw_ips if isinstance(ip, str)] if isinstance(raw_ips, list) else []
    cert_domains = payload.get("CertDomains")
    tailnet = payload.get("CurrentTailnet") if isinstance(payload.get("CurrentTailnet"), dict) else {}
    return {
        "installed": True,
        "path": str(binary),
        "ready": ready,
        "state": "ready" if ready else "needs_sign_in",
        "backendState": backend,
        "online": online,
        "dnsName": dns_name or None,
        "ips": ips,
        "magicDNS": bool(tailnet.get("MagicDNSEnabled")),
        # Serve can only terminate HTTPS when the tailnet issues a certificate for this Mac.
        "https": bool(dns_name and isinstance(cert_domains, list) and dns_name in cert_domains),
        "downloadUrl": TAILSCALE_DOWNLOAD_URL,
    }


TCP_FORWARD = "a TCP forward to "


def _describe_handler(handlers: dict, mount: str) -> str:
    """Describe what the handler at ``mount`` serves, or "" when there is none."""

    handler = handlers.get(mount)
    if not isinstance(handler, dict):
        return ""
    proxy = handler.get("Proxy")
    if isinstance(proxy, str) and proxy:
        return proxy
    path = handler.get("Path")
    if isinstance(path, str) and path:
        return f"files from {path}"
    text = handler.get("Text")
    if isinstance(text, str) and text:
        return "static text"
    # Any other non-empty handler still owns the mount.
    return "another Serve handler" if any(handler.values()) else ""


def serve_routes(*, strict: bool = False) -> dict[int, str]:
    """Map each published HTTPS port to what its "/" route serves.

    A proxy maps to its loopback target. A file, text, or other "/" handler,
    and a TCP forward, map to a short description, so no caller mistakes the
    port for a free one. ``tailscale serve status --json`` keys its ``Web``
    section by ``host:port``, and omits the port for the default 443 route.
    ``strict`` raises when the status cannot be read (see ``_serve_status``).
    """

    payload = _serve_status(strict=strict)
    routes: dict[int, str] = {}
    web = payload.get("Web")
    for key, value in (web.items() if isinstance(web, dict) else ()):
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        _, separator, raw_port = key.rpartition(":")
        if not separator:
            port = 443  # `serve status` omits the port for the default route.
        elif raw_port.isdecimal():
            port = int(raw_port)
        else:
            continue
        handlers = value.get("Handlers")
        if not isinstance(handlers, dict):
            continue
        routes[port] = _describe_handler(handlers, "/") or routes.get(port, "")
    tcp = payload.get("TCP")
    for key, value in (tcp.items() if isinstance(tcp, dict) else ()):
        if not isinstance(key, str) or not key.isdecimal() or not isinstance(value, dict):
            continue
        forward = value.get("TCPForward")
        if isinstance(forward, str) and forward and not routes.get(int(key)):
            routes[int(key)] = TCP_FORWARD + forward
    return routes


def route_target(https_port: int) -> str | None:
    """Return the loopback target already published on ``https_port``."""

    return serve_routes().get(_valid_port(https_port))


def publish(*, https_port: int, target: str) -> None:
    """Publish a loopback target on the tailnet over HTTPS.

    Raises ``TailnetError`` when Tailscale is missing, when its Serve status
    cannot be read, when another service already owns the port, or when
    Tailscale rejects the route.
    """

    port = _valid_port(https_port)
    parsed = urlsplit(target)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise TailnetError(f"refusing to publish a non-loopback target: {target}")
    if not tailscale_path():
        raise TailnetError(
            "Tailscale is not installed; install it from " + TAILSCALE_DOWNLOAD_URL
        )
    existing = serve_routes(strict=True).get(port)
    if existing and existing.rstrip("/") != target.rstrip("/"):
        listener = "tcp" if existing.startswith(TCP_FORWARD) else "https"
        raise TailnetError(
            f"tailnet HTTPS port {port} already serves {existing}; "
            f"choose another port, or clear that route with "
            f"'tailscale serve --{listener}={port} off'"
        )
    proc = _run_tailscale(
        ["serve", "--bg", "--yes", f"--https={port}", target],
        timeout=SERVE_TIMEOUT,
    )
    if proc is None:
        raise TailnetError("could not run the tailscale command")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "tailscale serve failed").strip()
        raise TailnetError(f"could not configure Tailscale Serve: {detail}")


def withdraw(*, https_port: int) -> None:
    """Remove the "/" route on a port. Best effort: teardown must never raise.

    ``--set-path=/`` keeps other path mounts on the same port. Without it,
    ``off`` removes every handler on the port.
    """

    try:
        port = _valid_port(https_port)
    except TailnetError:
        return
    _run_tailscale(
        ["serve", "--yes", f"--https={port}", "--set-path=/", "off"],
        timeout=WITHDRAW_TIMEOUT,
    )


def withdraw_owned(*, https_port: int, target: str) -> bool:
    """Remove the "/" route on a port only while it still proxies ``target``.

    A route that belongs to another service or to the user stays published.
    Best effort: it never raises. Returns whether a withdrawal was attempted.
    """

    try:
        existing = route_target(https_port)
    except TailnetError:
        return False
    if not existing or existing.rstrip("/") != target.rstrip("/"):
        return False
    withdraw(https_port=https_port)
    return True


def base_url(dns_name: str, https_port: int) -> str:
    port = _valid_port(https_port)
    return f"https://{dns_name.rstrip('.')}:{port}"


# ── Path mounts ──────────────────────────────────────────────────────────────
#
# The MCP endpoint is mounted under a path, by default on HTTPS port 443, the
# way RemCTL mounts /remctl, so several local servers share one hostname.


def _port_of(host_and_port: str) -> str:
    """The port in a Serve status key. Port 443 can be left out."""

    return host_and_port.rpartition(":")[2] if ":" in host_and_port else "443"


def _mounted(status: dict, path: str, https_port: int) -> str | None:
    """What ``path`` serves: the address it forwards to, or a description of fixed content.

    Tailscale keeps a folder under the path with a slash at the end, and drops
    it when the path is set without one, so both spellings count.
    """

    web = status.get("Web")
    for key, value in (web.items() if isinstance(web, dict) else ()):
        if not isinstance(key, str) or not isinstance(value, dict) or _port_of(key) != str(https_port):
            continue
        handlers = value.get("Handlers")
        if not isinstance(handlers, dict):
            continue
        served = _describe_handler(handlers, path) or _describe_handler(handlers, path + "/")
        if served:
            return served
    return None


def mount_target(path: str, *, https_port: int = 443, strict: bool = False) -> str | None:
    """Return what is mounted at ``path`` on ``https_port``, or None."""

    return _mounted(_serve_status(strict=strict), path, https_port)


def publish_path(*, path: str, target: str, https_port: int = 443, previous: str | None = None) -> None:
    """Mount a loopback target at ``path`` on one of the tailnet's HTTPS ports.

    ``previous`` is our own earlier target, which a loopback port change replaces.
    Raises ``TailnetError`` when Tailscale is missing, when its Serve status
    cannot be read, when Funnel makes the port public, when the path already
    serves something else, or when Tailscale rejects the route.
    """

    port = _valid_port(https_port)
    parsed = urlsplit(target)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise TailnetError(f"refusing to publish a non-loopback target: {target}")
    if not path.startswith("/") or len(path) < 2:
        raise TailnetError(f"invalid mount path: {path!r}")
    if not tailscale_path():
        raise TailnetError("Tailscale is not installed; install it from " + TAILSCALE_DOWNLOAD_URL)
    status = _serve_status(strict=True)
    funnel = status.get("AllowFunnel")
    if isinstance(funnel, dict) and any(public and _port_of(str(key)) == str(port) for key, public in funnel.items()):
        raise TailnetError(
            f"Tailscale Funnel makes port {port} public, and NotesCTL is only for your own devices; "
            "turn Funnel off for that port, or choose another one with --https-port"
        )
    existing = _mounted(status, path, port)
    if existing and existing.rstrip("/") not in {target.rstrip("/"), (previous or target).rstrip("/")}:
        raise TailnetError(
            f"{path} on the tailnet already serves {existing}; clear it with "
            f"'tailscale serve --https={port} --set-path={path} off'"
        )
    proc = _run_tailscale(
        ["serve", "--bg", "--yes", f"--https={port}", f"--set-path={path}", target],
        timeout=SERVE_TIMEOUT,
    )
    if proc is None:
        raise TailnetError("could not run the tailscale command")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "tailscale serve failed").strip()
        lowered = detail.lower()
        if "https" in lowered or "cert" in lowered or "magicdns" in lowered:
            detail += " Enable MagicDNS and HTTPS certificates for your tailnet in the Tailscale admin console (DNS page), then retry."
        raise TailnetError(f"could not configure Tailscale Serve: {detail}")


def withdraw_path(*, path: str, https_port: int = 443) -> None:
    """Remove a path mount. Best effort: teardown must never raise."""

    if not path.startswith("/") or len(path) < 2:
        return
    _run_tailscale(["serve", "--yes", f"--https={https_port}", f"--set-path={path}", "off"], timeout=WITHDRAW_TIMEOUT)

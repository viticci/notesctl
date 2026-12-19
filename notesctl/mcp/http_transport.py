"""Streamable HTTP transport for the NotesCTL MCP server, plus its endpoint config and LaunchAgent.

The endpoint listens on loopback only. Tailscale Serve puts it on the user's
tailnet over HTTPS (see tailscale.py); nothing here is reachable from the
public internet. Every request needs the bearer token from mcp-http.json.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import http.client
import http.server
import json
import os
import plistlib
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from .. import launch_agents, preferences
from ..read_broker import client_disconnected
from . import HTTP_DEFAULT_PORT, SERVER_NAME
from .attachments import MAX_ATTACHMENT_BYTES
from .jsonrpc import (
    HEADER_MISMATCH,
    INVALID_PARAMS,
    INVALID_REQUEST,
    MAX_MESSAGE_BYTES,
    METHOD_NOT_FOUND,
    MISSING_CLIENT_CAPABILITY,
    PARSE_ERROR,
    SERVER_BUSY,
    UNSUPPORTED_PROTOCOL_VERSION,
    JsonRpcError,
    encode,
    error_response,
    is_notification,
    parse_line,
)
from .protocol import LATEST_LEGACY_VERSION, LEGACY_VERSIONS, MODERN_VERSION, PROTOCOL_VERSION_META, SERVER_INFO
from .protocol import CLIENT_CAPABILITIES_META
from .server import Dispatcher, batch_error, debug, initialize_allows_batch, log_to, notice
from .uploads import UPLOAD_PATH, Uploads

HTTP_MAX_BODY = MAX_MESSAGE_BYTES
HTTP_HEALTH_PATH = "/health"
HTTP_MAX_SESSIONS = 64  # legacy sessions kept per process; the least recently used is evicted beyond this
HTTP_MAX_WORKERS = 16
HTTP_IO_DEADLINE = 5.0
# A 64 MiB file from a phone on a slow link takes minutes, so an upload gets longer than a request.
UPLOAD_IDLE_TIMEOUT = 30.0
UPLOAD_DEADLINE = 15 * 60.0
# The body field each method's Mcp-Name header repeats.
NAME_FIELDS = {
    "tools/call": "name", "prompts/get": "name", "resources/read": "uri",
    "tasks/get": "taskId", "tasks/update": "taskId", "tasks/cancel": "taskId",
}
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SUPPORTED_VERSIONS = (MODERN_VERSION, *LEGACY_VERSIONS)

HTTP_CONFIG_FILENAME = "mcp-http.json"
HTTP_AGENT_LABEL = "net.macstories.notesctl.mcp-http"


# ── Request helpers ──────────────────────────────────────────────────────────


def host_of(value: str | None) -> str:
    """Lowercased host without port, for Origin and Host validation."""

    if not value:
        return ""
    candidate = value.strip()
    if "://" in candidate:
        try:
            candidate = urllib.parse.urlsplit(candidate).netloc
        except ValueError:
            return ""
    if candidate.startswith("["):
        return candidate.split("]")[0].lstrip("[").lower()
    if candidate.count(":") == 1:
        return candidate.rsplit(":", 1)[0].lower()
    return candidate.lower()


def _decode_header_value(value: str) -> str:
    """Undo the Base64 sentinel a client uses for non-ASCII header values."""

    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[len("=?base64?") : -2], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return value
    return value


def _http_status_for_error(code: int) -> int:
    if code == METHOD_NOT_FOUND:
        return 404
    if code in (
        INVALID_PARAMS, HEADER_MISMATCH, MISSING_CLIENT_CAPABILITY, UNSUPPORTED_PROTOCOL_VERSION, INVALID_REQUEST, PARSE_ERROR,
    ):
        return 400
    return 500


class HTTPError(Exception):
    def __init__(self, status: int, code: int, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class MCPHTTPHandler(http.server.BaseHTTPRequestHandler):
    """One request in, one response out; dual-era like the stdio loop.

    Modern requests carry the ``_meta`` envelope and mirror it in the
    ``MCP-Protocol-Version``, ``Mcp-Method``, and ``Mcp-Name`` headers, which
    are validated against the body. Legacy clients get an ``Mcp-Session-Id``
    on ``initialize`` and their own dispatcher for the session. GET is 405
    because no server-initiated stream is offered. PUT receives a file a tool
    call asked for (see uploads.py). Any path is accepted so a
    reverse proxy may mount the endpoint wherever it likes.
    """

    server_version = "notesctl-mcp"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def _expire_request(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def handle_one_request(self) -> None:
        # A socket idle timeout alone can be reset indefinitely by a slow drip.
        self._header_deadline = threading.Timer(self.endpoint.request_io_deadline, self._expire_request)
        self._header_deadline.daemon = True
        self._header_deadline.start()
        try:
            super().handle_one_request()
        except (OSError, ValueError):
            self.close_connection = True
        finally:
            self._header_deadline.cancel()

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            self._header_deadline.cancel()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - BaseHTTPRequestHandler API
        debug("http " + re.sub(r"/uploads/[^ ]+", "/uploads/...", format % args))  # an upload address is a secret

    @property
    def endpoint(self) -> "MCPHTTPServer":
        return self.server  # type: ignore[return-value]

    # -- responses ------------------------------------------------------------

    def _send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        body = b"" if payload is None else encode(payload).encode("utf-8")
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_error(self, status: int, code: int, message: str, *, request_id: Any = None, data: Any = None, headers: dict[str, str] | None = None) -> None:
        self._send_json(status, error_response(request_id, code, message, data=data), headers)

    # -- gate -----------------------------------------------------------------

    def _gate(self, *, authenticate: bool = True) -> bool:
        origin = self.headers.get("Origin")
        allowed = self.endpoint.allowed_hosts
        if origin is not None:
            try:
                parsed = urllib.parse.urlsplit(origin)
                valid_origin = (parsed.scheme in {"http", "https"} and parsed.hostname in allowed
                                and parsed.username is None and parsed.password is None
                                and not parsed.path and not parsed.query and not parsed.fragment)
                _ = parsed.port
            except ValueError:
                valid_origin = False
            if not valid_origin or len(self.headers.get_all("Origin", [])) != 1:
                self.close_connection = True
                self._send_error(403, INVALID_REQUEST, "Origin not allowed")
                return False
        host = host_of(self.headers.get("Host"))
        if host not in allowed or len(self.headers.get_all("Host", [])) != 1:
            self.close_connection = True
            self._send_error(403, INVALID_REQUEST, "Host not allowed")
            return False
        if not authenticate:
            return True
        scheme, _, credential = self.headers.get("Authorization", "").strip().partition(" ")
        # Compare bytes: compare_digest raises on non-ASCII str, and header values are latin-1 decoded.
        presented = credential.strip().encode("utf-8", "surrogateescape")
        if (len(self.headers.get_all("Authorization", [])) != 1 or scheme.lower() != "bearer"
                or not secrets.compare_digest(presented, self.endpoint.token.encode("utf-8"))):
            self.close_connection = True
            self._send_error(401, INVALID_REQUEST, "Authentication required", headers={"WWW-Authenticate": f'Bearer realm="{SERVER_NAME}"'})
            return False
        return True

    def _body_length(self, limit: int = HTTP_MAX_BODY) -> int:
        """Reject ambiguous framing before reading or dispatching anything."""
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            self.close_connection = True
            raise HTTPError(400, INVALID_REQUEST, "Ambiguous or unsupported request framing")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            raise HTTPError(400, INVALID_REQUEST, "Invalid Content-Length") from None
        if length < 0:
            self.close_connection = True
            raise HTTPError(400, INVALID_REQUEST, "Invalid Content-Length")
        if length > limit:
            self.close_connection = True
            raise HTTPError(413, INVALID_REQUEST, "Request body too large")
        return length

    @contextlib.contextmanager
    def _deadline(self, seconds: float) -> Iterator[None]:
        """Drop the connection if the body is not read in time."""

        timer = threading.Timer(seconds, self._expire_request)
        timer.daemon = True
        timer.start()
        try:
            yield
        finally:
            timer.cancel()

    def _read_body(self, length: int) -> bytes:
        # A file inside the call makes a 4 MiB request, so a large body gets time for a 400 kbit/s link.
        with self._deadline(max(self.endpoint.request_io_deadline, length / 50_000)):
            data = self.rfile.read(length) if length else b""
        if len(data) != length:
            self.close_connection = True
            raise HTTPError(400, INVALID_REQUEST, "Incomplete request body")
        return data

    # -- verbs ----------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.headers.get("Content-Length") not in (None, "0") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "" or path == HTTP_HEALTH_PATH or path.endswith("/" + HTTP_HEALTH_PATH.lstrip("/")):
            if self._gate(authenticate=False):
                self._send_json(200, {"ok": True, "name": SERVER_NAME, "version": SERVER_INFO["version"], "transport": "streamable-http", "protocolVersions": list(SUPPORTED_VERSIONS)})
            return
        if self._gate():
            self._send_error(405, INVALID_REQUEST, "This endpoint offers no server-initiated stream; use POST", headers={"Allow": "POST, DELETE"})

    def do_DELETE(self) -> None:  # noqa: N802
        if self.headers.get("Content-Length") not in (None, "0") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
        if not self._gate():
            return
        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            self._send_json(405, None, {"Allow": "POST"})
            return
        self._send_json(200 if self.endpoint.drop_session(session_id) else 404, None)

    def do_PUT(self) -> None:  # noqa: N802
        """Receive the file a tool call asked for, at the address that call named."""

        self.close_connection = True  # a refused upload leaves its body unread
        if not self._gate():
            return
        target = UPLOAD_PATH.match(self.path)
        if target is None:
            self._send_error(404, INVALID_REQUEST, "Not an upload address")
            return
        try:
            length = self._body_length(MAX_ATTACHMENT_BYTES)
        except HTTPError as exc:
            self._send_error(exc.status, exc.code, str(exc))
            return
        self.connection.settimeout(UPLOAD_IDLE_TIMEOUT)
        with self._deadline(UPLOAD_DEADLINE):
            status, message = self.endpoint.uploads.receive(target.group(1), length, self.rfile)
        self._send_json(status, {"ok": status < 300, "message": message})

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = self._body_length()
            if not self._gate():
                return
            raw = self._read_body(length)
        except HTTPError as exc:
            self._send_error(exc.status, exc.code, str(exc))
            return
        try:
            message = parse_line(raw.decode("utf-8"))
        except (JsonRpcError, UnicodeDecodeError):
            self._send_error(400, PARSE_ERROR, "Parse error")
            return
        if self._is_modern(message):
            self._handle_modern(message)
        else:
            self._handle_legacy(message)

    # -- eras -----------------------------------------------------------------

    def _is_modern(self, message: Any) -> bool:
        if self.headers.get("MCP-Protocol-Version") == MODERN_VERSION:
            return True
        if not isinstance(message, dict):
            return False
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        return isinstance(meta, dict) and (PROTOCOL_VERSION_META in meta or CLIENT_CAPABILITIES_META in meta)

    def _check_modern_headers(self, message: dict[str, Any]) -> None:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        header_version = self.headers.get("MCP-Protocol-Version")
        if header_version is None:
            raise HTTPError(400, HEADER_MISMATCH, "Header mismatch: MCP-Protocol-Version header is required")
        body_version = meta.get(PROTOCOL_VERSION_META)
        if header_version != body_version:
            raise HTTPError(400, HEADER_MISMATCH, f"Header mismatch: MCP-Protocol-Version header {header_version!r} does not match the body's {body_version!r}")
        method = message.get("method")
        header_method = self.headers.get("Mcp-Method")
        if header_method is None:
            raise HTTPError(400, HEADER_MISMATCH, "Header mismatch: Mcp-Method header is required")
        if header_method != method:
            raise HTTPError(400, HEADER_MISMATCH, f"Header mismatch: Mcp-Method header {header_method!r} does not match the body's {method!r}")
        if method in NAME_FIELDS:
            body_name = params.get(NAME_FIELDS[method])
            header_name = self.headers.get("Mcp-Name")
            if header_name is None:
                raise HTTPError(400, HEADER_MISMATCH, "Header mismatch: Mcp-Name header is required")
            if _decode_header_value(header_name) != body_name:
                raise HTTPError(400, HEADER_MISMATCH, f"Header mismatch: Mcp-Name header {header_name!r} does not match the body's {body_name!r}")

    def _handle_modern(self, message: Any) -> None:
        if not isinstance(message, dict):
            self._send_error(400, INVALID_REQUEST, "Modern MCP requests are single JSON-RPC objects")
            return
        try:
            self._check_modern_headers(message)
        except HTTPError as exc:
            self._send_error(exc.status, exc.code, str(exc), request_id=message.get("id"))
            return
        headers = {"MCP-Protocol-Version": MODERN_VERSION}
        response = self.endpoint.stateless.handle(message, disconnected=partial(client_disconnected, self.connection))
        if response is None:
            self._send_json(202, None, headers)
            return
        status = _http_status_for_error(response["error"]["code"]) if "error" in response else 200
        self._send_json(status, response, headers)

    def _handle_legacy(self, message: Any) -> None:
        header_version = self.headers.get("MCP-Protocol-Version")
        if header_version and header_version not in SUPPORTED_VERSIONS:
            self._send_error(400, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version", data={"supported": list(LEGACY_VERSIONS), "requested": header_version})
            return
        headers: dict[str, str] = {}
        session_id = self.headers.get("Mcp-Session-Id")
        if message == []:
            self._send_error(400, INVALID_REQUEST, "Invalid Request: empty batch")
            return
        # An initialize, alone or in a batch, starts its own session, so it never
        # changes the dispatcher that session-less clients share.
        items = message if isinstance(message, list) else [message]
        if any(isinstance(item, dict) and item.get("method") == "initialize" for item in items):
            # A refused batch must not leave a session behind or reset a live one.
            if isinstance(message, list) and not initialize_allows_batch(message):
                self._send_json(400, batch_error(), headers)
                return
            session_id, dispatcher = self.endpoint.new_session(session_id)
            headers["Mcp-Session-Id"] = session_id
        elif session_id:
            dispatcher = self.endpoint.session(session_id)
            if dispatcher is None:
                self._send_error(404, INVALID_REQUEST, "Session not found; send initialize again")
                return
        else:
            dispatcher = self.endpoint.anonymous
        if isinstance(message, list):
            if not dispatcher.batch_allowed(message):
                self._send_json(400, batch_error(), headers)
                return
            responses = [item for item in map(dispatcher.handle, message) if item is not None]
            headers["MCP-Protocol-Version"] = dispatcher.legacy_version or LATEST_LEGACY_VERSION
            self._send_json(200 if responses else 202, responses or None, headers)
            return
        response = dispatcher.handle(message)
        headers["MCP-Protocol-Version"] = dispatcher.legacy_version or LATEST_LEGACY_VERSION
        if response is None or (isinstance(message, dict) and is_notification(message)):
            self._send_json(202, None, headers)
            return
        self._send_json(200, response, headers)


class MCPHTTPServer(http.server.ThreadingHTTPServer):
    """The loopback endpoint: one shared executor, one dispatcher per legacy session."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], *, token: str, allowed_hosts: frozenset[str] = LOOPBACK_HOSTS, executor: Any = None,
                 max_workers: int = HTTP_MAX_WORKERS, request_io_deadline: float = HTTP_IO_DEADLINE):
        if address[0] not in {"127.0.0.1", "localhost"}:
            raise ValueError("The MCP endpoint must bind to 127.0.0.1")
        if not token or max_workers < 1 or request_io_deadline <= 0:
            raise ValueError("The MCP endpoint needs a token and positive request limits")
        self.request_io_deadline = request_io_deadline
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        address = ("127.0.0.1", address[1])
        super().__init__(address, MCPHTTPHandler)
        from .executor import Executor

        self.token = token
        self.allowed_hosts = allowed_hosts
        self.executor = executor or Executor()
        # Every client without a session shares these two, and request ids are unique only per
        # client, so a cancellation cannot be matched to a request; legacy sessions track them.
        self.uploads = Uploads(out_of_band=True)
        self.stateless = Dispatcher(executor=self.executor, client_id="http", track_cancellations=False, uploads=self.uploads)
        self.anonymous = Dispatcher(executor=self.executor, client_id="http", track_cancellations=False)
        self._sessions: dict[str, tuple[Dispatcher, float]] = {}
        self._lock = threading.Lock()

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        request, address = super().get_request()
        request.settimeout(self.request_io_deadline)
        return request, address

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if not self._worker_slots.acquire(blocking=False):
            body = encode(error_response(None, SERVER_BUSY)).encode("utf-8")
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                                b"Connection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()

    def server_close(self) -> None:
        super().server_close()
        self.uploads.close()

    def new_session(self, existing_id: str | None = None) -> tuple[str, Dispatcher]:
        """Start a legacy session. A re-sent initialize with a live session id reuses that session."""

        with self._lock:
            if existing_id and existing_id in self._sessions:
                dispatcher = Dispatcher(executor=self.executor, client_id="http")
                self._sessions[existing_id] = (dispatcher, time.monotonic())
                return existing_id, dispatcher
            session_id = uuid.uuid4().hex
            dispatcher = Dispatcher(executor=self.executor, client_id="http")
            self._sessions[session_id] = (dispatcher, time.monotonic())
            while len(self._sessions) > HTTP_MAX_SESSIONS:
                oldest = min(self._sessions, key=lambda key: self._sessions[key][1])
                del self._sessions[oldest]
        return session_id, dispatcher

    def session(self, session_id: str) -> Dispatcher | None:
        with self._lock:
            entry = self._sessions.get(session_id)
            if entry is None:
                return None
            dispatcher = entry[0]
            self._sessions[session_id] = (dispatcher, time.monotonic())
            return dispatcher

    def drop_session(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None


def serve_http(config: dict[str, Any], *, isolate: bool = False) -> int:
    """Run the endpoint from mcp-http.json until the process is stopped."""

    from .executor import Executor

    host = str(config.get("host") or "127.0.0.1")
    port = int(config.get("port") or HTTP_DEFAULT_PORT)
    httpd = MCPHTTPServer((host, port), token=str(config["token"]), allowed_hosts=allowed_hosts_for(config), executor=Executor(isolate=isolate))
    log_to(sys.stderr)  # before any in-process tool call swaps sys.stderr for its own buffer
    notice(f"notesctl {SERVER_INFO['version']} streamable HTTP endpoint on http://{host}:{port}/ (bearer token required); Ctrl-C stops it")
    try:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            notice("interrupted; stopping")
        finally:
            httpd.server_close()
            httpd.executor.close()
        notice("endpoint stopped")
        return 0
    finally:
        log_to(None)


# ── Endpoint config and token ────────────────────────────────────────────────


def http_config_path() -> Path:
    return preferences.path().parent / HTTP_CONFIG_FILENAME


def load_http_config(path: Path | None = None) -> dict[str, Any] | None:
    path = path or http_config_path()
    try:
        with path.open("rb") as handle:
            raw = handle.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return None
        value = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("token"), str) and value["token"] else None


def save_http_config(config: dict[str, Any], path: Path | None = None) -> Path:
    """Publish a complete private config; a failed write must preserve its token."""

    path = path or http_config_path()
    data = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise OSError(errno.ELOOP, "MCP endpoint config must not be a symlink", str(path))
    fd, staging = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
    finally:
        try:
            os.unlink(staging)
        except FileNotFoundError:
            pass
    return path


def ensure_http_config(*, port: int | None = None, path: Path | None = None) -> dict[str, Any]:
    """Load the endpoint config, creating it with a fresh token when missing."""

    path = path or http_config_path()
    config = load_http_config(path)
    if config is None and path.exists():
        raise ValueError(f"Invalid MCP endpoint config: {path}. Repair it before reconnecting; its token was preserved.")
    config = config or {
        "version": 1,
        "host": "127.0.0.1",
        "port": port or HTTP_DEFAULT_PORT,
        "token": secrets.token_urlsafe(32),
        "createdAt": datetime.now().isoformat(timespec="seconds"),
    }
    if port is not None:
        config["port"] = port
    config.setdefault("host", "127.0.0.1")
    config.setdefault("port", HTTP_DEFAULT_PORT)
    save_http_config(config, path)
    return config


def rotate_http_token(path: Path | None = None) -> dict[str, Any]:
    config = ensure_http_config(path=path)
    config["token"] = secrets.token_urlsafe(32)
    config["rotatedAt"] = datetime.now().isoformat(timespec="seconds")
    save_http_config(config, path)
    return config


def allowed_hosts_for(config: dict[str, Any]) -> frozenset[str]:
    """Loopback plus this Mac's Tailscale name and addresses, so Host and Origin checks pass through Serve."""

    hosts = set(LOOPBACK_HOSTS)
    tailscale = config.get("tailscale") if isinstance(config.get("tailscale"), dict) else {}
    if tailscale.get("hostname"):
        hosts.add(str(tailscale["hostname"]).lower())
    hosts.update(str(ip).lower() for ip in tailscale.get("ips") or [])
    hosts.update(str(extra).lower() for extra in config.get("allowedHosts") or [])
    return frozenset(hosts)


def http_health(config: dict[str, Any], *, timeout: float = 2.0) -> dict[str, Any]:
    url = f"http://{config.get('host', '127.0.0.1')}:{config.get('port', HTTP_DEFAULT_PORT)}{HTTP_HEALTH_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - loopback only
            payload = json.loads(response.read(64 * 1024).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("name") != SERVER_NAME:
            raise ValueError("The listener is not a NotesCTL MCP endpoint")
        return {"ok": payload.get("ok") is True, "version": payload.get("version"), "url": url}
    except (urllib.error.URLError, OSError, ValueError, RecursionError, http.client.HTTPException) as exc:
        return {"ok": False, "url": url, "error": str(getattr(exc, "reason", exc))}


# ── LaunchAgent ──────────────────────────────────────────────────────────────


def http_agent_plist_path() -> Path:
    directory = os.environ.get("NOTESCTL_LAUNCH_AGENT_DIR")
    base = Path(directory).expanduser() if directory else Path.home() / "Library" / "LaunchAgents"
    return base / f"{HTTP_AGENT_LABEL}.plist"


def http_agent_log_path() -> Path:
    return Path.home() / "Library" / "Logs" / "NotesCTL" / "mcp-http.log"


def http_agent_plist(launcher: Path) -> dict[str, Any]:
    # Interactive: every request is a person waiting on a tool call. Background
    # would run the endpoint at darwinbg priority with throttled CPU and I/O and
    # coalesced timers, which made each call several times slower. Idle, the
    # endpoint only waits on its socket, so the class costs nothing then.
    return {
        "Label": HTTP_AGENT_LABEL,
        "ProgramArguments": [str(launcher), "mcp", "serve", "--http"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        "EnvironmentVariables": {"NO_COLOR": "1", "PATH": "/usr/local/bin:/usr/bin:/bin"},
        "StandardOutPath": str(http_agent_log_path()),
        "StandardErrorPath": str(http_agent_log_path()),
    }


def http_agent_status() -> dict[str, Any]:
    plist = http_agent_plist_path()
    status = {"label": HTTP_AGENT_LABEL, "plist": str(plist), "installed": plist.is_file(), "loaded": False, "running": False}
    try:
        result = subprocess.run(["/bin/launchctl", "print", f"{launch_agents.domain()}/{HTTP_AGENT_LABEL}"], capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return status
    if result.returncode == 0:
        status["loaded"] = True
        status["running"] = "pid = " in result.stdout
    return status


def install_http_agent(launcher: Path) -> dict[str, Any]:
    plist = http_agent_plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    http_agent_log_path().parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(http_agent_plist(launcher), sort_keys=False))
    plist.chmod(0o644)
    try:
        launch_agents.bootstrap(HTTP_AGENT_LABEL, plist)
    except launch_agents.LaunchAgentError as exc:
        return {"ok": False, "error": str(exc), "plist": str(plist)}
    return {"ok": True, "plist": str(plist)}


def remove_http_agent() -> dict[str, Any]:
    plist = http_agent_plist_path()
    launch_agents.bootout(HTTP_AGENT_LABEL)
    existed = plist.is_file()
    if existed:
        plist.unlink()
    return {"ok": True, "plist": str(plist), "removed": existed}


def restart_http_agent() -> bool:
    try:
        result = subprocess.run(["/bin/launchctl", "kickstart", "-k", f"{launch_agents.domain()}/{HTTP_AGENT_LABEL}"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0

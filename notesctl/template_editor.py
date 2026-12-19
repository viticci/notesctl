"""HTTP server for the Markdown template editor.

The editor always listens on loopback. Tailscale Serve can publish that
loopback port to the user's own tailnet over HTTPS, which is the only way the
editor is ever reachable from another device. The bearer token stays required
on every API call in both modes.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import signal
import socket
import stat
import tempfile
import threading
import time
import webbrowser
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from .template_schema import (
    SCHEMA_VERSION,
    STANDARD_TEMPLATE_NAME,
    TemplateValidationError,
    standard_template,
    validate_template,
)
from .template_store import MAX_TEMPLATE_BYTES, TemplateStore, TemplateStoreError, validate_template_name


EDITOR_HOST = "127.0.0.1"
EDITOR_LABEL = "net.macstories.notesctl.editor"
DEFAULT_SERVICE_PORT = 9393
TOKEN_HEADER = "X-NotesCTL-Token"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/assets/style.css": ("style.css", "text/css; charset=utf-8"),
}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}
_INVALID_JSON_BODY = object()
DEFAULT_MAX_HTTP_WORKERS = 16
REQUEST_IO_DEADLINE_SECONDS = 5.0


def _server_busy_response() -> bytes:
    body = (
        json.dumps(
            {
                "status": "error",
                "code": "server_busy",
                "message": "The template editor has reached its concurrent request limit",
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    return (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
        + body
    )


def support_dir() -> Path:
    override = os.environ.get("NOTESCTL_EDITOR_SUPPORT_DIR")
    if override:
        return Path(override).expanduser()
    # A custom-prefix install pins its marker; the token belongs beside it.
    marker = os.environ.get("NOTESCTL_EDITOR_ACTIVE_MARKER")
    if marker:
        return Path(marker).expanduser().parent
    return Path.home() / "Library/Application Support/NotesCTL"


def token_path() -> Path:
    return support_dir() / "editor-token"


def active_marker_path() -> Path:
    override = os.environ.get("NOTESCTL_EDITOR_ACTIVE_MARKER")
    if override:
        return Path(override).expanduser()
    return support_dir() / "editor-active"


def _write_private(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def rotate_service_token() -> str:
    """Mint and store a new long-lived token for the editor service."""

    token = secrets.token_urlsafe(32)
    _write_private(token_path(), token + "\n")
    return token


def service_token(*, create: bool = True) -> str | None:
    """Read the stored service token, replacing an unsafe or missing one.

    The persistent service cannot mint a token per run: the URL a user keeps on
    another device has to stay valid. A token readable by anyone but its owner
    is treated as compromised and rotated.
    """

    target = token_path()
    try:
        info = target.stat()
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO) or info.st_uid != os.getuid():
            return rotate_service_token() if create else None
        token = target.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError, UnicodeError):
        return rotate_service_token() if create else None
    if not token or len(token) < 32:
        return rotate_service_token() if create else None
    return token


class TemplateEditorServer(ThreadingHTTPServer):
    daemon_threads = True
    # A restart may take over the port while old connections finish closing.
    # A second live editor is still refused.
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        store: TemplateStore,
        token: str,
        idle_timeout: int,
        initial_template: dict[str, Any] | None,
        initial_name: str | None,
        public_origin: str | None = None,
        max_workers: int = DEFAULT_MAX_HTTP_WORKERS,
        request_io_deadline: float = REQUEST_IO_DEADLINE_SECONDS,
    ):
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        if request_io_deadline <= 0:
            raise ValueError("request_io_deadline must be positive")
        self.template_store = store
        self.editor_token = token
        self.idle_timeout = idle_timeout
        self.initial_template = initial_template
        self.initial_name = initial_name
        self.public_origin = public_origin.rstrip("/") if public_origin else None
        self.last_activity = time.monotonic()
        self.closed_by_api = False
        self.max_workers = max_workers
        self.request_io_deadline = request_io_deadline
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        # Only a foreground run owns its own lifetime. The always-on service is
        # owned by the tailnet.auto-serve preference, so its web UI must not be
        # able to stop it behind the preference's back.
        self.allow_shutdown = True
        super().__init__(address, TemplateEditorHandler)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        request, client_address = super().get_request()
        request.settimeout(self.request_io_deadline)
        return request, client_address

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if not self._worker_slots.acquire(blocking=False):
            try:
                request.sendall(_server_busy_response())
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_slots.release()
            raise

    def process_request_thread(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()

    def server_bind(self) -> None:
        """Bind loopback without a reverse-DNS lookup.

        ``HTTPServer.server_bind`` calls ``socket.getfqdn`` even for a numeric
        loopback address. A broken or slow local resolver can therefore hang a
        fully local editor before it prints its URL. We already know and enforce
        the only valid host, so use the underlying TCP bind directly.
        """

        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    @property
    def origin(self) -> str:
        return f"http://{EDITOR_HOST}:{self.server_port}"

    @property
    def _query(self) -> str:
        if self.initial_name:
            return "?" + urlencode({"template": self.initial_name})
        if self.initial_template is not None:
            return "?initial=1"
        return ""

    @property
    def local_url(self) -> str:
        return f"{self.origin}/{self._query}#token={self.editor_token}"

    @property
    def tailnet_url(self) -> str | None:
        if not self.public_origin:
            return None
        return f"{self.public_origin}/{self._query}#token={self.editor_token}"

    @property
    def editor_url(self) -> str:
        """The URL worth handing to a person: the tailnet one when published."""

        return self.tailnet_url or self.local_url

    def allowed_hosts(self) -> set[str]:
        hosts = {f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"}
        if self.public_origin:
            parsed = urlsplit(self.public_origin)
            if parsed.hostname:
                hosts.add(parsed.netloc.lower())
                if parsed.port in (None, 443):
                    hosts.add(parsed.hostname.lower())
        return hosts

    def allowed_origins(self) -> set[str]:
        origins = {
            f"http://127.0.0.1:{self.server_port}",
            f"http://localhost:{self.server_port}",
        }
        if self.public_origin:
            origins.add(self.public_origin.lower())
            # Browsers serialize an Origin without its default port, so a
            # route published as https://host:443 arrives as https://host.
            parsed = urlsplit(self.public_origin)
            if parsed.hostname and parsed.port in (None, 443):
                origins.add(f"https://{parsed.hostname.lower()}")
        return origins

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def start_idle_monitor(self) -> threading.Thread | None:
        if self.idle_timeout <= 0:
            return None

        def monitor() -> None:
            interval = min(5.0, max(0.25, self.idle_timeout / 4))
            while True:
                time.sleep(interval)
                if time.monotonic() - self.last_activity >= self.idle_timeout:
                    self.shutdown()
                    return

        thread = threading.Thread(target=monitor, name="notesctl-template-editor-idle", daemon=True)
        thread.start()
        return thread


class TemplateEditorHandler(BaseHTTPRequestHandler):
    server: TemplateEditorServer
    protocol_version = "HTTP/1.1"

    def _expire_request(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def handle_one_request(self) -> None:
        # Bound the entire request-line/header phase as well as idle socket
        # reads. Otherwise a peer can retain a finite worker with a slow drip.
        self._header_deadline = threading.Timer(
            self.server.request_io_deadline,
            self._expire_request,
        )
        self._header_deadline.daemon = True
        self._header_deadline.start()
        try:
            super().handle_one_request()
        finally:
            self._header_deadline.cancel()

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            self._header_deadline.cancel()

    def log_message(self, _format: str, *_args: object) -> None:
        # Request URLs can contain state useful to the editor; never leak them
        # into stdout/stderr where a JSON-mode caller expects one clean object.
        return

    def _send_bytes(self, status: int, data: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_json(self, status: int, payload: Any) -> None:
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8")

    def _error(self, status: int, code: str, message: str, **extra: Any) -> None:
        self._send_json(status, {"status": "error", "code": code, "message": message, **extra})

    def _request_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts():
            self._error(HTTPStatus.FORBIDDEN, "invalid_host", "Host is not allowed")
            return False
        origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
        if origin and origin not in self.server.allowed_origins():
            self._error(HTTPStatus.FORBIDDEN, "invalid_origin", "Origin is not allowed")
            return False
        return True

    def _api_authorized(self) -> bool:
        provided = self.headers.get(TOKEN_HEADER) or ""
        # Compare bytes: compare_digest raises TypeError for a non-ASCII str,
        # which would drop the connection instead of answering 401.
        if not hmac.compare_digest(provided.encode("utf-8"), self.server.editor_token.encode("utf-8")):
            self._error(HTTPStatus.UNAUTHORIZED, "unauthorized", f"Missing or invalid {TOKEN_HEADER}")
            return False
        return True

    def _prepare(self, *, api: bool) -> bool:
        if not self._request_allowed():
            return False
        if api and not self._api_authorized():
            return False
        self.server.touch()
        return True

    def _read_json(self) -> Any:
        if self.headers.get("Transfer-Encoding"):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_request", "chunked request bodies are not accepted")
            return _INVALID_JSON_BODY
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._error(HTTPStatus.LENGTH_REQUIRED, "length_required", "Content-Length is required")
            return _INVALID_JSON_BODY
        try:
            length = int(raw_length)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_request", "Content-Length is invalid")
            return _INVALID_JSON_BODY
        if length < 0 or length > MAX_TEMPLATE_BYTES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large", "request body exceeds 256 KiB")
            return _INVALID_JSON_BODY
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "invalid_content_type", "Content-Type must be application/json")
            return _INVALID_JSON_BODY
        body_deadline = threading.Timer(
            self.server.request_io_deadline,
            self._expire_request,
        )
        body_deadline.daemon = True
        body_deadline.start()
        try:
            data = self.rfile.read(length)
        finally:
            body_deadline.cancel()
        if len(data) != length:
            return _INVALID_JSON_BODY
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_json", "Request body is not valid UTF-8 JSON")
            return _INVALID_JSON_BODY
        except RecursionError:
            self._send_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                TemplateValidationError.nesting().to_json(),
            )
            return _INVALID_JSON_BODY

    @staticmethod
    def _template_from_body(body: Any) -> Any:
        if isinstance(body, dict) and "template" in body:
            return body["template"]
        return body

    @staticmethod
    def _save_request_from_body(body: Any) -> tuple[Any, bool]:
        if not isinstance(body, dict) or "template" not in body:
            return body, False
        force = body.get("force", False)
        if type(force) is not bool:
            raise TemplateStoreError("force must be a boolean", code="invalid_request")
        return body["template"], force

    def _handle_exception(self, exc: Exception) -> None:
        if isinstance(exc, TemplateValidationError):
            self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, exc.to_json())
        elif isinstance(exc, TemplateStoreError):
            status = {
                "template_not_found": HTTPStatus.NOT_FOUND,
                "template_exists": HTTPStatus.CONFLICT,
            }.get(exc.code, HTTPStatus.BAD_REQUEST)
            self._send_json(status, exc.to_json())
        else:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", "The editor could not complete the request")

    def do_HEAD(self) -> None:  # noqa: N802
        if urlsplit(self.path).path == "/health":
            if self._request_allowed():
                self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        self._serve_static()

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/health":
            # Readiness only, and deliberately not an activity ping: polling
            # health must never keep an idle editor alive.
            if self._request_allowed():
                self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        if path in STATIC_FILES:
            self._serve_static()
            return
        if not path.startswith("/api/") or not self._prepare(api=True):
            if not path.startswith("/api/"):
                self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
            return
        try:
            if path == "/api/templates":
                self._send_json(HTTPStatus.OK, {"status": "ok", "templates": self.server.template_store.list()})
                return
            if path == "/api/bootstrap":
                from .template_render import render_sample_template

                # The page can ask for any saved template by name, which is how
                # the always-on service, started without one, opens yours.
                requested = parse_qs(urlsplit(self.path).query).get("template", [None])[0]
                name = requested or self.server.initial_name
                if name == STANDARD_TEMPLATE_NAME:
                    name, current = None, standard_template()
                elif name:
                    current = self.server.template_store.load(name)
                elif self.server.initial_template is not None:
                    current = self.server.initial_template
                else:
                    current = standard_template()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "template": current,
                        "standardTemplate": standard_template(),
                        "templates": self.server.template_store.list(),
                        "sample": render_sample_template(current),
                        "initialName": name,
                    },
                )
                return
            if path == "/api/initial":
                self._send_json(
                    HTTPStatus.OK,
                    {"status": "ok", "name": self.server.initial_name, "template": self.server.initial_template},
                )
                return
            prefix = "/api/templates/"
            if path.startswith(prefix):
                name = unquote(path[len(prefix) :])
                validate_template_name(name)
                self._send_json(
                    HTTPStatus.OK,
                    {"status": "ok", "name": name, "template": self.server.template_store.load(name)},
                )
                return
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
        except Exception as exc:  # converted to a bounded JSON response
            self._handle_exception(exc)

    def _serve_static(self) -> None:
        if not self._request_allowed():
            return
        path = urlsplit(self.path).path
        entry = STATIC_FILES.get(path)
        if not entry:
            # Resolve the route before counting it as activity, so polling a
            # path that does not exist cannot hold an idle editor open.
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
            return
        self.server.touch()
        filename, content_type = entry
        asset = files("notesctl").joinpath("template_editor_assets", filename)
        try:
            data = asset.read_bytes()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "asset_not_found", f"Editor asset is missing: {filename}")
            return
        self._send_bytes(HTTPStatus.OK, data, content_type)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if not path.startswith("/api/"):
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
            return
        if not self._prepare(api=True):
            return
        if path == "/api/shutdown":
            if not self.server.allow_shutdown:
                # BaseServer.shutdown() deadlocks unless serve_forever() is
                # running, and launchd would restart the service anyway.
                self._error(
                    HTTPStatus.CONFLICT,
                    "service_managed",
                    "This editor runs as the always-on service. Stop it with: "
                    "notesctl config set tailnet.auto-serve false",
                )
                return
            self.server.closed_by_api = True
            self._send_json(HTTPStatus.OK, {"status": "ok", "shutdown": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        body = self._read_json()
        if body is _INVALID_JSON_BODY:
            return
        try:
            if path == "/api/validate":
                normalized = validate_template(self._template_from_body(body))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "valid": True,
                        "schemaVersion": SCHEMA_VERSION,
                        "warnings": [],
                        "template": normalized,
                    },
                )
                return
            if path == "/api/render":
                from .template_render import render_sample_template

                result = render_sample_template(self._template_from_body(body))
                self._send_json(HTTPStatus.OK, {"status": "ok", **result})
                return
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
        except Exception as exc:
            self._handle_exception(exc)

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        prefix = "/api/templates/"
        if not path.startswith(prefix) or not self._prepare(api=True):
            if not path.startswith(prefix):
                self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
            return
        body = self._read_json()
        if body is _INVALID_JSON_BODY:
            return
        try:
            name = unquote(path[len(prefix) :])
            validate_template_name(name)
            template, force = self._save_request_from_body(body)
            result = self.server.template_store.save(name, template, force=force)
            self._send_json(HTTPStatus.OK, result)
        except Exception as exc:
            self._handle_exception(exc)

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        prefix = "/api/templates/"
        if not path.startswith(prefix) or not self._prepare(api=True):
            if not path.startswith(prefix):
                self._error(HTTPStatus.NOT_FOUND, "not_found", "Route not found")
            return
        try:
            name = unquote(path[len(prefix) :])
            validate_template_name(name)
            self._send_json(HTTPStatus.OK, self.server.template_store.delete(name))
        except Exception as exc:
            self._handle_exception(exc)


def create_editor_server(
    *,
    port: int = 0,
    idle_timeout: int = 1800,
    store: TemplateStore | None = None,
    token: str | None = None,
    initial_template: dict[str, Any] | None = None,
    initial_name: str | None = None,
    public_origin: str | None = None,
    max_workers: int = DEFAULT_MAX_HTTP_WORKERS,
    request_io_deadline: float = REQUEST_IO_DEADLINE_SECONDS,
) -> TemplateEditorServer:
    if not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("editor port must be between 0 and 65535")
    if not isinstance(idle_timeout, int) or idle_timeout < 0:
        raise ValueError("editor idle timeout must be a non-negative integer")
    if public_origin is not None:
        parsed = urlsplit(public_origin)
        if parsed.scheme != "https" or not parsed.hostname or parsed.path not in {"", "/"}:
            raise ValueError("editor public origin must be an https origin without a path")
    if initial_template is not None:
        initial_template = validate_template(initial_template)
    if initial_name is not None:
        validate_template_name(initial_name)
    return TemplateEditorServer(
        (EDITOR_HOST, port),
        store=store or TemplateStore(),
        token=token or secrets.token_urlsafe(32),
        idle_timeout=idle_timeout,
        initial_template=initial_template,
        initial_name=initial_name,
        public_origin=public_origin,
        max_workers=max_workers,
        request_io_deadline=request_io_deadline,
    )


@contextmanager
def _interrupt_on_termination():
    """Turn SIGTERM/SIGHUP into the same clean stop as Control-C.

    Without this, `kill` or a closed terminal ends the process outright and the
    published Serve route survives its own server, pointing at a dead port.
    """

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    previous = {}
    for number in (signal.SIGTERM, signal.SIGHUP):
        try:
            previous[number] = signal.signal(number, stop)
        except ValueError:
            # Only the main thread can install handlers; callers embedding the
            # server elsewhere keep their own lifecycle.
            pass
    try:
        yield
    finally:
        for number, handler in previous.items():
            try:
                signal.signal(number, handler)
            except ValueError:
                pass


def run_editor(
    *,
    port: int = 0,
    idle_timeout: int = 1800,
    open_browser: bool = True,
    json_output: bool = False,
    store: TemplateStore | None = None,
    initial_template: dict[str, Any] | None = None,
    initial_name: str | None = None,
    tailnet_port: int | None = None,
) -> int:
    """Run the editor in the foreground until it idles out or is interrupted.

    ``tailnet_port`` publishes this run on the tailnet for its lifetime and
    withdraws the route on exit. The always-on service is a separate thing:
    see ``notesctl config set tailnet.auto-serve true``.
    """

    from . import tailnet as tailnet_mod

    public_origin = None
    if tailnet_port == 443:
        # On 443 the editor would share its origin, and its stored token, with every path mount.
        raise tailnet_mod.TailnetError("the editor cannot be published on port 443; choose a port of its own")
    if tailnet_port is not None:
        state = tailnet_mod.tailscale_status()
        if not state.get("ready") or not state.get("dnsName"):
            raise tailnet_mod.TailnetError(
                "Tailscale is not ready; open Tailscale and sign in before publishing the editor"
            )
        public_origin = tailnet_mod.base_url(state["dnsName"], tailnet_port)

    server = create_editor_server(
        port=port,
        idle_timeout=idle_timeout,
        store=store,
        initial_template=initial_template,
        initial_name=initial_name,
        public_origin=public_origin,
    )
    published = False
    try:
        if tailnet_port is not None:
            tailnet_mod.publish(https_port=tailnet_port, target=server.origin)
            published = True
        opened = False
        if open_browser:
            try:
                # The browser lives on this Mac, so always hand it the loopback URL.
                opened = bool(webbrowser.open(server.local_url))
            except Exception:
                opened = False
        startup = {
            "status": "ready",
            "url": server.editor_url,
            "localUrl": server.local_url,
            "tailnetUrl": server.tailnet_url,
            "port": server.server_port,
            "pid": os.getpid(),
            "browserOpened": opened,
        }
        if json_output:
            print(json.dumps(startup, ensure_ascii=False, separators=(",", ":")), flush=True)
        else:
            print(f"Template editor: {server.local_url}", flush=True)
            if server.tailnet_url:
                print(f"On your tailnet: {server.tailnet_url}", flush=True)
            if not open_browser:
                print("Open that URL in a browser. Press Control-C to stop.", flush=True)
        server.start_idle_monitor()
        with _interrupt_on_termination():
            try:
                server.serve_forever(poll_interval=0.1)
            except KeyboardInterrupt:
                pass
    finally:
        if published and tailnet_port is not None:
            tailnet_mod.withdraw(https_port=tailnet_port)
        server.server_close()
    return 0


ORIGIN_RETRY_SECONDS = 30


def resolve_public_origin():
    """Return this machine's tailnet origin for the editor, or None."""

    from . import preferences, tailnet as tailnet_mod

    state = tailnet_mod.tailscale_status()
    if not state.get("ready") or not state.get("dnsName"):
        return None
    return tailnet_mod.base_url(state["dnsName"], preferences.get(preferences.TAILNET_EDITOR_PORT))


def run_service(*, port: int = DEFAULT_SERVICE_PORT, public_origin: str | None = None) -> int:
    """Serve the editor for the LaunchAgent until its active marker is removed.

    The service has no idle timeout and a stored token, because the URL a user
    keeps on another device has to stay valid across days and reboots.

    launchd starts this at login, which can be before Tailscale is up. Without
    a tailnet origin the Host check would reject every tailnet request, so keep
    looking for one until it appears rather than serving loopback-only forever.
    """

    server = create_editor_server(
        port=port,
        idle_timeout=0,
        token=service_token(),
        public_origin=public_origin,
    )
    server.allow_shutdown = False
    server.timeout = 0.2
    next_origin_check = time.monotonic() + ORIGIN_RETRY_SECONDS
    try:
        while active_marker_path().is_file():
            server.handle_request()
            if server.public_origin is None and time.monotonic() >= next_origin_check:
                next_origin_check = time.monotonic() + ORIGIN_RETRY_SECONDS
                found = resolve_public_origin()
                if found:
                    server.public_origin = found.rstrip("/")
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="notesctl-editor")
    parser.add_argument("--port", type=int, default=DEFAULT_SERVICE_PORT)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    return run_service(port=args.port, public_origin=resolve_public_origin())


if __name__ == "__main__":
    raise SystemExit(main())

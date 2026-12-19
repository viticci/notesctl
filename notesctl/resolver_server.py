"""Loopback resolver served privately through Tailscale Serve."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import socket
import subprocess
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pathlib import Path
from urllib.parse import urlsplit

from .link_service_runtime import LinkParagraphService
from .paragraph_links import ParagraphLinkBusyError, ParagraphLinkError


PARAGRAPH_PATH = re.compile(
    r"^/paragraph/([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[1-5][0-9A-Fa-f]{3}-"
    r"[89ABab][0-9A-Fa-f]{3}-[0-9A-Fa-f]{12})$"
)
RESOLVE_SETTLE_SECONDS = 1.25
NORMAL_OPEN_DELAY_MS = 450
HEALED_OPEN_DELAY_MS = 3500
DEFAULT_LOOPBACK_PORT = 9391
DEFAULT_MAX_HTTP_WORKERS = 16
REQUEST_IO_DEADLINE_SECONDS = 5.0


def _error_json(code: str, message: str) -> bytes:
    return (
        json.dumps(
            {"status": "error", "code": code, "message": message},
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def active_marker_path() -> Path:
    override = os.environ.get("NOTESCTL_RESOLVER_ACTIVE_MARKER")
    if override:
        return Path(override).expanduser()
    return (
        Path.home()
        / "Library/Application Support/NotesCTL/resolver-active"
    )


def landing_page(payload: dict) -> bytes:
    direct_url = str(payload["directUrl"])
    note_url = str(payload["noteUrl"])
    healed = bool(payload.get("healed"))
    delay_ms = HEALED_OPEN_DELAY_MS if healed else NORMAL_OPEN_DELAY_MS
    heading = "Paragraph link repaired" if healed else "Opening Apple Notes"
    detail = (
        "NotesCTL found the paragraph again and refreshed its private anchor. "
        "Apple Notes needs a moment to ingest and sync the repair."
        if healed
        else "NotesCTL resolved the current paragraph on your Mac."
    )
    escaped = html.escape(direct_url, quote=True)
    escaped_note = html.escape(note_url, quote=True)
    encoded = json.dumps(direct_url).replace("<", "\\u003c")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{heading}</title><style>
:root{{color-scheme:light dark;font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif}}
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;background:linear-gradient(160deg,#fff8d7,#fff 48%,#fff3ba)}}
.card{{width:min(480px,100%);padding:34px;border:1px solid rgba(120,90,0,.14);border-radius:28px;background:rgba(255,255,255,.82);box-shadow:0 24px 70px rgba(89,62,0,.16);text-align:center;backdrop-filter:blur(24px)}}
.icon{{width:74px;height:74px;margin:auto;display:grid;place-items:center;border-radius:20px;background:linear-gradient(#ffd74f,#f1ae00);color:#4b3100;font-size:36px;box-shadow:inset 0 1px rgba(255,255,255,.7)}}
h1{{font-size:26px;margin:22px 0 8px}}p{{color:#6b6558;line-height:1.45;margin:0 0 18px}}a,button{{display:block;width:100%;padding:14px 18px;border:0;border-radius:13px;background:#f4b400;color:#241700;text-decoration:none;font:inherit;font-weight:700;cursor:pointer;-webkit-appearance:none;appearance:none}}.secondary{{margin-top:10px;background:#f5f1e6;color:#4d3800;box-shadow:inset 0 0 0 1px rgba(120,90,0,.12)}}button{{margin-top:10px}}small{{display:block;color:#918a7c;margin-top:18px;line-height:1.4}}
@media(prefers-color-scheme:dark){{body{{background:linear-gradient(160deg,#302a16,#151515 52%,#28200d)}}.card{{background:rgba(35,35,32,.88);border-color:#514725}}p,small{{color:#aaa394}}.secondary{{background:#393525;color:#ffe49a;box-shadow:inset 0 0 0 1px rgba(255,215,79,.32)}}}}
</style></head><body><main class="card"><div class="icon">↗</div><h1>{heading}</h1>
<p>{detail}</p><a id="open" href="{escaped}">Open exact paragraph</a>
<a class="secondary" href="{escaped_note}">Open note instead</a>
<button class="secondary" id="retry" type="button">Resolve again</button>
<small id="status">The exact paragraph will open automatically. If Notes says “Section Unavailable,” return here and choose Resolve again.</small></main>
<script>
const direct={encoded}, key="notesctl-open:"+location.pathname, delay={delay_ms};
const status=document.getElementById("status");
document.getElementById("retry").onclick=()=>{{sessionStorage.removeItem(key);location.reload()}};
if(sessionStorage.getItem(key)){{
  status.textContent="Notes did not confirm the paragraph. Wait for Notes to finish syncing, then choose Resolve again—or open the note without targeting a paragraph.";
}}else{{
  sessionStorage.setItem(key,"1");
  setTimeout(()=>{{window.location.href=direct}},delay);
}}
</script></body></html>""".encode()


def error_page(*, unavailable: bool) -> bytes:
    heading = "Paragraph unavailable" if unavailable else "Resolver temporarily unavailable"
    detail = (
        "NotesCTL could not identify this paragraph safely. Open the note on your Mac, let it finish saving, then try again."
        if unavailable
        else "The NotesCTL Link Service could not finish this request. Try again in a moment."
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{heading}</title></head>
<body style="font-family:-apple-system,sans-serif;max-width:34rem;margin:12vh auto;padding:24px;line-height:1.45"><h1>{heading}</h1><p>{detail}</p><button onclick="location.reload()" style="font:inherit;padding:12px 18px">Try again</button></body></html>""".encode()


def notify_repair() -> None:
    script = (
        'display notification "The same resilient URL is ready. Try it again if Notes is still syncing." '
        'with title "NotesCTL repaired a paragraph link"'
    )
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


class ResolverServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        max_workers: int = DEFAULT_MAX_HTTP_WORKERS,
        request_io_deadline: float = REQUEST_IO_DEADLINE_SECONDS,
    ):
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        if request_io_deadline <= 0:
            raise ValueError("request_io_deadline must be positive")
        self.max_workers = max_workers
        self.request_io_deadline = request_io_deadline
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        super().__init__(server_address, handler_class)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        request, client_address = super().get_request()
        request.settimeout(self.request_io_deadline)
        return request, client_address

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if not self._worker_slots.acquire(blocking=False):
            body = _error_json(
                "server_busy",
                "The resolver has reached its concurrent request limit",
            )
            response = (
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Cache-Control: no-store\r\nConnection: close\r\n\r\n"
                + body
            )
            try:
                request.sendall(response)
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


class Handler(BaseHTTPRequestHandler):
    server_version = "NotesCTLResolver"

    server: ResolverServer

    def _expire_request(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def handle_one_request(self) -> None:
        # The socket timeout bounds idle reads. This timer also bounds the
        # complete request-line/header phase, so a slow drip cannot retain one
        # of the finite worker slots indefinitely.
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

    def log_message(self, _format: str, *args) -> None:
        return

    def _headers(self, status: HTTPStatus, content_type: str, length: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self._headers(status, content_type, len(body))
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:
        if self.path == "/health":
            self._send(HTTPStatus.OK, b"", "application/json")
        else:
            self._send(HTTPStatus.NOT_FOUND, b"", "text/plain; charset=utf-8")

    def _host_allowed(self) -> bool:
        """Accept loopback and Tailscale Serve names only.

        This refuses DNS-rebinding pages, whose requests carry their own host
        name. Tailscale Serve passes the tailnet name, which always ends in
        ``.ts.net``.
        """

        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_port
        if host in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return True
        try:
            hostname = urlsplit(f"//{host}").hostname or ""
        except ValueError:
            return False
        return hostname.endswith(".ts.net")

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send(HTTPStatus.OK, b'{"status":"ok"}\n', "application/json")
            return
        match = PARAGRAPH_PATH.fullmatch(self.path)
        if not match:
            self._send(HTTPStatus.NOT_FOUND, b"Not found\n", "text/plain; charset=utf-8")
            return
        if not self._host_allowed():
            self._send(
                HTTPStatus.FORBIDDEN,
                _error_json("invalid_host", "Host is not allowed"),
                "application/json; charset=utf-8",
            )
            return
        try:
            payload = LinkParagraphService().heal(
                match.group(1),
                settle_seconds=RESOLVE_SETTLE_SECONDS,
                wait_for_operation=False,
            )
            if payload.get("healed"):
                notify_repair()
            body = landing_page(payload)
            self._send(HTTPStatus.OK, body, "text/html; charset=utf-8")
        except ParagraphLinkBusyError:
            self._send(
                HTTPStatus.TOO_MANY_REQUESTS,
                _error_json(
                    "paragraph_heal_in_progress",
                    "This paragraph is already being resolved",
                ),
                "application/json; charset=utf-8",
            )
        except ParagraphLinkError:
            self._send(
                HTTPStatus.NOT_FOUND,
                error_page(unavailable=True),
                "text/html; charset=utf-8",
            )
        except Exception:
            self._send(
                HTTPStatus.SERVICE_UNAVAILABLE,
                error_page(unavailable=False),
                "text/html; charset=utf-8",
            )

    def do_POST(self) -> None:
        self._send(HTTPStatus.METHOD_NOT_ALLOWED, b"Method not allowed\n", "text/plain; charset=utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=DEFAULT_LOOPBACK_PORT)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    server = ResolverServer(("127.0.0.1", args.port), Handler)
    server.timeout = 0.2
    try:
        while active_marker_path().is_file():
            server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Newline-delimited JSON-RPC over stdin/stdout.

Requests are answered by a small worker pool so a slow tool call never blocks
ping or tools/list; the executor still runs CLI commands one at a time.
Responses are written whole, under one lock, one per line.
"""

from __future__ import annotations

import io
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TextIO

from .jsonrpc import INVALID_REQUEST, MAX_MESSAGE_BYTES, SERVER_BUSY, JsonRpcError, encode, error_response, is_notification
from .jsonrpc import parse_line
from .server import Dispatcher, batch_error, debug, describe, log_to

# These handlers never enter the serialized CLI executor. Keep them on the
# reader so four queued tool calls cannot make the client think we are dead.
_INLINE_METHODS = frozenset({
    "initialize", "ping", "server/discover", "tools/list", "resources/list",
    "resources/templates/list", "prompts/list", "prompts/get", "skills/list", "skills/get",
    "tasks/get", "tasks/update", "tasks/cancel",
})
MAX_PENDING_REQUESTS = 32

class _StdoutSink:
    """Swallows stray writes so they cannot corrupt the frame stream."""

    encoding = "utf-8"
    errors = "replace"

    def write(self, data: str) -> int:
        return len(data)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def hijack_stdout() -> TextIO:
    """Move the real fd 1 to a private stream and point process stdout at /dev/null.

    The in-process CLI, and anything it imports, may print. Only the returned
    stream reaches the MCP client.
    """

    rpc_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)
    sys.stdout = _StdoutSink()
    return os.fdopen(rpc_fd, "w", encoding="utf-8", buffering=1)


def serve_stdio(
    dispatcher: Dispatcher,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    max_workers: int = 4,
) -> int:
    """Run the request loop until stdin closes. Pass streams to drive the loop in tests."""

    if stdout is None:
        stdout = hijack_stdout()
    if stdin is None:
        stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="surrogateescape")
    write_lock = threading.Lock()
    client_gone = threading.Event()

    def send(payload: Any) -> None:
        if payload is None or client_gone.is_set():
            return
        try:
            with write_lock:
                stdout.write(encode(payload) + "\n")
                stdout.flush()
        except (BrokenPipeError, ConnectionResetError, ValueError):
            # The client closed its end; stop answering and let the read loop see EOF.
            if not client_gone.is_set():
                client_gone.set()
                debug("client closed stdout; dropping further responses")

    def answer(message: Any) -> None:
        started = time.perf_counter()
        response = dispatcher.handle(message)
        if response is not None:
            result = response.get("result")
            outcome = "error" if "error" in response else "tool failed" if isinstance(result, dict) and result.get("isError") else "ok"
            debug(f"done {describe(message)}: {outcome} in {time.perf_counter() - started:.3f}s")
        send(response)

    def answer_batch(batch: list[Any]) -> None:
        started = time.perf_counter()
        responses = [response for response in map(dispatcher.handle, batch) if response is not None]
        debug(f"done batch of {len(batch)}: {len(responses)} responses in {time.perf_counter() - started:.3f}s")
        send(responses or None)

    pool = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="notesctl-mcp-rpc")
    pending = threading.BoundedSemaphore(MAX_PENDING_REQUESTS)

    def submit(function, message: Any) -> None:
        if not pending.acquire(blocking=False):
            send(error_response(message.get("id") if isinstance(message, dict) else None, SERVER_BUSY))
            return
        try:
            future = pool.submit(function, message)
        except Exception:
            pending.release()
            raise
        future.add_done_callback(lambda _: pending.release())

    interrupted = False
    log_to(sys.stderr)  # before any in-process tool call swaps sys.stderr for its own buffer
    try:
        try:
            for line in iter(lambda: stdin.readline(MAX_MESSAGE_BYTES + 1), ""):
                if client_gone.is_set():
                    break
                if len(line) > MAX_MESSAGE_BYTES:
                    # Discard the remainder in bounded pieces, then resume framing.
                    while line and not line.endswith("\n"):
                        line = stdin.readline(MAX_MESSAGE_BYTES + 1)
                    send(error_response(None, INVALID_REQUEST, "Request message too large"))
                    continue
                if not line.strip():
                    continue
                try:
                    payload = parse_line(line)
                except JsonRpcError as exc:
                    debug(f"parse error: {line.strip()[:120]!r}")
                    send(error_response(None, exc.code, str(exc)))
                    continue
                if isinstance(payload, list):
                    if not dispatcher.batch_allowed(payload):
                        send(batch_error())
                    elif payload:
                        submit(answer_batch, payload)
                    else:
                        send(error_response(None, INVALID_REQUEST))
                elif not isinstance(payload, dict):
                    send(error_response(None, INVALID_REQUEST))
                elif is_notification(payload) or (
                    isinstance(payload.get("method"), str) and payload["method"] in _INLINE_METHODS
                ):
                    # Inline: a cancellation must not queue behind the request it targets, and
                    # everything after initialize must see the negotiated session.
                    answer(payload)
                else:
                    submit(answer, payload)
        except KeyboardInterrupt:
            interrupted = True
            debug("interrupted; stopping")
            return 130
        finally:
            dispatcher.client_gone()
            # After Ctrl-C do not wait for a tool call that may never return; the caller exits the process.
            pool.shutdown(wait=not interrupted, cancel_futures=interrupted)
        debug("client closed stdin; server exiting" if client_gone.is_set() else "stdin closed; server exiting")
        return 0
    finally:
        log_to(None)

"""Stdio JSON-RPC MCP client for the NotesCTL test harness and smoke script.

Dual-era: `initialize` for the 2024-11-05 through 2025-11-25 revisions, and
`server/discover` with per-request `_meta` for 2026-07-28. One line per
message, as the stdio transport specifies.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
from typing import Any, Mapping

LEGACY_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MODERN_PROTOCOL_VERSION = "2026-07-28"
ALL_PROTOCOL_VERSIONS = (*LEGACY_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSION)
LEGACY_PROTOCOL_VERSION = "2025-11-25"

PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo"
CLIENT_CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"

CLIENT_INFO = {"name": "notesctl-mcp-harness", "version": "1.0"}
ENVELOPE_KEYS = ("tool", "exitCode", "succeeded", "result", "stdout", "stderr", "durationSeconds", "truncated")


class MCPClientError(RuntimeError):
    """A JSON-RPC or transport failure talking to an MCP server."""


class MCPTimeoutError(MCPClientError):
    """No matching JSON-RPC response arrived before the deadline."""


class StdioMCPClient:
    """Spawns an MCP server and talks JSON-RPC over its stdin/stdout."""

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        protocol_version: str = LEGACY_PROTOCOL_VERSION,
        client_capabilities: Mapping[str, Any] | None = None,
        default_timeout: float = 15.0,
    ) -> None:
        self.command = command
        self.env = env
        self.protocol_version = protocol_version
        self.client_capabilities = dict(client_capabilities or {})
        self.default_timeout = default_timeout
        self.negotiated_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._request_id = 0
        self._pending: dict[str | int, queue.Queue[Any]] = {}
        self._stderr_chunks: list[bytes] = []

    @property
    def modern(self) -> bool:
        return self.protocol_version == MODERN_PROTOCOL_VERSION

    @property
    def stderr_text(self) -> str:
        return b"".join(self._stderr_chunks).decode("utf-8", errors="replace")

    def __enter__(self) -> StdioMCPClient:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        environment = os.environ.copy()
        if self.env:
            environment.update(self.env)
        environment.setdefault("PYTHONUNBUFFERED", "1")
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            start_new_session=True,
            bufsize=0,
        )
        threading.Thread(target=self._read_stdout, name="mcp-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="mcp-stderr", daemon=True).start()

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=1.0)
        self._fail_pending(MCPClientError("MCP server process closed"))
        self._proc = None

    # ── handshake ────────────────────────────────────────────────────────

    def handshake(self, timeout: float | None = None) -> dict[str, Any]:
        self.start()
        if self.modern:
            result = _require_result(self.request("server/discover", {}, timeout=timeout), "server/discover")
            self.server_info = (result.get("_meta") or {}).get("io.modelcontextprotocol/serverInfo") or {}
            self.negotiated_version = MODERN_PROTOCOL_VERSION
            return result
        payload = self.request(
            "initialize",
            {"protocolVersion": self.protocol_version, "capabilities": self.client_capabilities, "clientInfo": CLIENT_INFO},
            timeout=timeout,
        )
        result = _require_result(payload, "initialize")
        self.negotiated_version = result.get("protocolVersion")
        self.server_info = result.get("serverInfo") or {}
        self.notify("notifications/initialized", {})
        return result

    # ── requests ─────────────────────────────────────────────────────────

    def list_tools(self, timeout: float | None = None) -> dict[str, Any]:
        return _require_result(self.request("tools/list", {}, timeout=timeout), "tools/list")

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": dict(arguments or {})}, timeout=timeout)

    def list_resources(self, timeout: float | None = None) -> dict[str, Any]:
        return self.request("resources/list", {}, timeout=timeout)

    def read_resource(self, uri: str, timeout: float | None = None) -> dict[str, Any]:
        return self.request("resources/read", {"uri": uri}, timeout=timeout)

    def list_prompts(self, timeout: float | None = None) -> dict[str, Any]:
        return self.request("prompts/list", {}, timeout=timeout)

    def complete(self, ref: Mapping[str, Any], argument: Mapping[str, Any], timeout: float | None = None) -> dict[str, Any]:
        return self.request("completion/complete", {"ref": dict(ref), "argument": dict(argument)}, timeout=timeout)

    def request(self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        self.start()
        self._raise_if_dead()
        with self._lock:
            request_id = self._next_id()
            waiter: queue.Queue[Any] = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        self._write(self._body(method, params, request_id))
        return self._wait(waiter, timeout, request_id)

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        self._write(self._body(method, params, None))

    # ── plumbing ─────────────────────────────────────────────────────────

    def _body(self, method: str, params: Mapping[str, Any] | None, request_id: int | None) -> dict[str, Any]:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": dict(params or {})}
        if request_id is not None:
            body["id"] = request_id
        if self.modern:
            meta = dict(body["params"].get("_meta") or {})
            meta.update(
                {
                    PROTOCOL_VERSION_META_KEY: self.protocol_version,
                    CLIENT_INFO_META_KEY: CLIENT_INFO,
                    CLIENT_CAPABILITIES_META_KEY: self.client_capabilities,
                }
            )
            body["params"]["_meta"] = meta
        return body

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _write(self, payload: Any) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise MCPClientError("MCP server is not running")
        try:
            os.write(proc.stdin.fileno(), json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        except OSError as exc:
            raise MCPClientError(f"MCP server stdin closed while writing: {self.stderr_text.strip() or exc}") from exc

    def _wait(self, waiter: queue.Queue[Any], timeout: float | None, request_id: int) -> dict[str, Any]:
        seconds = self.default_timeout if timeout is None else timeout
        try:
            message = waiter.get(timeout=seconds)
        except queue.Empty as exc:
            with self._lock:
                self._pending.pop(request_id, None)
            self._raise_if_dead()
            raise MCPTimeoutError(f"Timed out after {seconds:.1f}s waiting for JSON-RPC id {request_id}") from exc
        if isinstance(message, MCPClientError):
            raise message
        return message

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        buffer = bytearray()
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                buffer.extend(chunk)
                while (newline := buffer.find(b"\n")) >= 0:
                    raw = bytes(buffer[:newline]).strip()
                    del buffer[: newline + 1]
                    if raw:
                        self._dispatch(json.loads(raw.decode("utf-8")))
        except (OSError, ValueError) as exc:
            self._fail_pending(MCPClientError(f"MCP stdout reader failed: {exc}"))
        finally:
            self._fail_pending(MCPClientError("MCP server closed stdout"))

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while chunk := os.read(proc.stderr.fileno(), 65536):
                self._stderr_chunks.append(chunk)
        except OSError:
            return

    def _dispatch(self, message: Any) -> None:
        items = message if isinstance(message, list) else [message]
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            with self._lock:
                waiter = self._pending.pop(item["id"], None)
            if waiter is not None:
                waiter.put(item)

    def _fail_pending(self, error: MCPClientError) -> None:
        with self._lock:
            waiters = list(self._pending.values())
            self._pending.clear()
        for waiter in waiters:
            try:
                waiter.put_nowait(error)
            except queue.Full:
                pass

    def _raise_if_dead(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is not None:
            raise MCPClientError(f"MCP server exited: {self.stderr_text.strip() or f'exit {proc.returncode}'}")


def _require_result(payload: dict[str, Any], method: str) -> dict[str, Any]:
    if "error" in payload:
        raise MCPClientError(f"{method} failed: {payload['error']}")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise MCPClientError(f"{method} returned no result object")
    return result


def tools_from_list_result(result: dict[str, Any]) -> list[dict[str, Any]]:
    tools = result.get("tools")
    return list(tools) if isinstance(tools, list) else []


def structured_content(payload: dict[str, Any]) -> dict[str, Any] | None:
    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent")
    return structured if isinstance(structured, dict) else None


def envelope_from_tool_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    structured = structured_content(payload)
    if structured is not None and all(key in structured for key in ENVELOPE_KEYS):
        return structured
    return None

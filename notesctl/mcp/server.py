"""Transport-agnostic MCP dispatcher: one JSON-RPC request in, one response out."""

from __future__ import annotations

import os
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, TextIO

from . import TASKS_EXTENSION
from .apps_metadata import result_ui_meta, tool_ui_meta, widget_mode
from .catalog import TOOLS, TOOLS_BY_NAME, ToolSpec
from .completions import complete
from .executor import Executor, RequestCancelled
from .jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    JsonRpcError,
    error_response,
    is_notification,
    result_response,
    validate_request,
)
from .protocol import (
    BATCH_LEGACY_VERSIONS,
    LATEST_LEGACY_VERSION,
    SERVER_INFO,
    SERVER_INFO_WITH_ICON,
    SERVER_INSTRUCTIONS,
    TASK_METHODS,
    ProtocolContext,
    context_for_message,
    missing_capability,
    server_capabilities,
    wrap_result,
)
from .prompts import PROMPTS, get_prompt
from .resources import RESOURCE_TEMPLATES, list_resources, read_resource
from .results import envelope, text_content, with_ui_hints
from .schema import validate_arguments
from .skills import SKILL_URI_PREFIX, get_skill, list_skills, read_skill_file
from .tasks import TaskStore
from .uploads import UploadError, Uploads

_verbose = os.environ.get("NOTESCTL_MCP_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}
_log_stream: TextIO | None = None
# How many cancelled request ids a dispatcher remembers. A cancellation can name
# a request that already finished, so the oldest are forgotten past this.
CANCELLED_IDS_KEPT = 256


def set_verbose(enabled: bool) -> None:
    """Turn the stderr trace on or off. ``notesctl mcp serve`` enables it for --verbose and for a terminal."""

    global _verbose
    _verbose = bool(enabled)


def verbose() -> bool:
    return _verbose


def log_to(stream: TextIO | None) -> None:
    """Send trace and notice lines to ``stream``; None means whatever sys.stderr is when a line is written.

    Transports pass the process's stderr before they serve. An in-process tool call
    swaps sys.stderr for its own buffer while it runs, and a line another thread
    writes meanwhile belongs in the server log, not in that tool's result.
    """

    global _log_stream
    _log_stream = stream


def _log(message: str) -> None:
    stream = _log_stream if _log_stream is not None else sys.stderr
    try:
        stream.write(f"[notesctl mcp] {message}\n")
        stream.flush()
    except (OSError, ValueError):
        pass


def debug(message: str) -> None:
    """Per-request trace on stderr when verbose; MCP hosts show stderr in their server logs."""

    if _verbose:
        _log(message)


def notice(message: str) -> None:
    """A line the operator should always see on stderr: service start, stop, and failures."""

    _log(message)


def describe(message: Any) -> str:
    """One short label for a decoded request: ``id method`` plus the tool or resource it names."""

    if not isinstance(message, dict):
        return "batch" if isinstance(message, list) else "invalid"
    method = message.get("method")
    if not isinstance(method, str):
        return "invalid"
    label = f"{message.get('id', '-')} {method}"
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    target = params.get("name") if method in {"tools/call", "prompts/get"} else params.get("uri") if method == "resources/read" else None
    return f"{label} {target}" if isinstance(target, str) and target else label


def _cancel_key(request_id: Any) -> tuple[str, Any] | None:
    """A request id as a set key; 1 and "1" are different ids, and true is not an id."""

    if isinstance(request_id, str):
        return ("string", request_id)
    if isinstance(request_id, (int, float)) and not isinstance(request_id, bool):
        return ("number", request_id)
    return None


class Dispatcher:
    """Handles one decoded JSON-RPC request or notification. Safe to call from several threads.

    ``notifications/cancelled`` drops the request it names: a tool call still waiting
    for the executor never runs, and no response is sent. Request ids are only
    unique per client, so a dispatcher shared by several clients passes
    ``track_cancellations=False``. ``uploads`` is what the transport can do with a
    file an app sends; by default it arrives inside the call.
    """

    def __init__(
        self,
        *,
        executor: Executor | None = None,
        client_id: str | None = None,
        track_cancellations: bool = True,
        uploads: Uploads | None = None,
    ):
        self.executor = executor or Executor()
        self.uploads = uploads or Uploads(out_of_band=False)
        self.tasks = TaskStore()
        self.client_id = client_id
        self.legacy_version: str | None = None
        self.legacy_capabilities: dict[str, Any] = {}
        self._track_cancellations = track_cancellations
        self._cancelled: OrderedDict[tuple[str, Any], None] = OrderedDict()
        self._cancelled_lock = threading.Lock()
        # The Codex desktop plugin (plugins/notesctl/mcp.json) sets NOTESCTL_PLUGIN=1.
        # Without it nothing below changes: no extra tools, resources, or metadata.
        self.plugin = None
        self.instructions = SERVER_INSTRUCTIONS
        if os.environ.get("NOTESCTL_PLUGIN") == "1":
            from .plugin import INSTRUCTIONS, Plugin

            self.plugin = Plugin(self)
            self.instructions = INSTRUCTIONS

    def handle(self, message: Any, *, disconnected: Callable[[], bool] | None = None) -> dict[str, Any] | None:
        """Answer one message; ``disconnected`` says whether the client that sent it has hung up, which cancels it."""

        response = self._handle(message, disconnected)
        if isinstance(response, dict) and self._forget_cancelled(response.get("id")):
            debug(f"request {response.get('id')} was cancelled; dropping its response")
            return None
        return response

    def client_gone(self) -> None:
        """Stop work whose result nobody can collect now. A change already being saved still finishes."""

        self.tasks.close()
        self.executor.stop_long_reads()

    def _note_cancelled(self, params: Any) -> None:
        key = _cancel_key(params.get("requestId")) if isinstance(params, dict) else None
        if key is None or not self._track_cancellations:
            return
        with self._cancelled_lock:
            self._cancelled[key] = None
            self._cancelled.move_to_end(key)
            while len(self._cancelled) > CANCELLED_IDS_KEPT:
                self._cancelled.popitem(last=False)

    def _is_cancelled(self, request_id: Any) -> bool:
        key = _cancel_key(request_id)
        with self._cancelled_lock:
            return key is not None and key in self._cancelled

    def cancellation(self, context: ProtocolContext, request_id: Any) -> Callable[[], bool]:
        """A check for whether the app has taken this request back, by a notification or by hanging up."""

        return lambda: self._is_cancelled(request_id) or context.disconnected()

    def _forget_cancelled(self, request_id: Any) -> bool:
        """Whether the request was cancelled; if so its id is forgotten, since it is answered now."""

        key = _cancel_key(request_id)
        with self._cancelled_lock:
            if key is None or key not in self._cancelled:
                return False
            del self._cancelled[key]
            return True

    def _handle(self, message: Any, disconnected: Callable[[], bool] | None) -> dict[str, Any] | None:
        try:
            request = validate_request(message)
        except JsonRpcError as exc:
            if isinstance(message, dict) and is_notification(message):
                return None
            return error_response(exc.request_id, exc.code, str(exc), data=exc.data)
        request_id = request.get("id")
        method = request["method"]
        notification = is_notification(request)
        if notification and method == "notifications/cancelled":
            self._note_cancelled(request.get("params"))
        try:
            context = context_for_message(
                request, legacy_version=self.legacy_version, legacy_capabilities=self.legacy_capabilities
            )
            if disconnected is not None:
                context.disconnected = disconnected
            if notification:
                debug(f"notification {method}")
                return None
            debug(f"request {request_id} {method}")
            result = self._dispatch(method, request, context)
        except JsonRpcError as exc:
            if notification:
                return None
            return error_response(request_id, exc.code, str(exc), data=exc.data)
        except RequestCancelled:
            self._forget_cancelled(request_id)
            debug(f"request {request_id} was cancelled before it ran; no response")
            return None
        except Exception as exc:  # noqa: BLE001 — protocol boundary
            debug(f"internal error: {exc!r}")
            return error_response(request_id, INTERNAL_ERROR, str(exc) or "Internal error")
        return result_response(request_id, wrap_result(result, context))

    def batch_allowed(self, messages: list[Any]) -> bool:
        """JSON-RPC batches exist only in the 2024-11-05 and 2025-03-26 revisions."""

        return self.legacy_version in BATCH_LEGACY_VERSIONS or initialize_allows_batch(messages)

    def _dispatch(self, method: str, request: dict[str, Any], context: ProtocolContext) -> dict[str, Any]:
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        if method == "initialize":
            if context.is_modern:
                raise JsonRpcError(
                    METHOD_NOT_FOUND,
                    "initialize is a legacy method; use per-request _meta with server/discover.",
                    data={"supported": [context.version]},
                )
            self.legacy_version = context.version
            self.legacy_capabilities = context.client_capabilities
            debug(f"legacy client {self.client_id or '?'} negotiated {context.version}")
            return {
                "protocolVersion": context.version,
                "capabilities": self._capabilities(modern=False),
                "serverInfo": SERVER_INFO_WITH_ICON if context.version == LATEST_LEGACY_VERSION else SERVER_INFO,
                "instructions": self.instructions,
            }
        if method == "server/discover":
            return {
                "supportedVersions": [context.version],
                "capabilities": self._capabilities(modern=True),
                "instructions": self.instructions,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            ui_meta = tool_ui_meta(apps=context.apps, legacy_aliases=context.legacy_aliases, mode=widget_mode())
            tools = []
            for spec in TOOLS:
                entry = spec.descriptor(files=context.files is not None)
                if self.plugin:
                    entry["inputSchema"] = self.plugin.compact_schema(entry["inputSchema"])
                if ui_meta:
                    entry["_meta"] = ui_meta
                tools.append(entry)
            if self.plugin:
                tools.extend(self.plugin.descriptors())
            return {"tools": tools}
        if method == "tools/call":
            return self._tools_call(params, context, request.get("id"))
        if method == "resources/list":
            resources = list_resources(apps=context.apps, mode=widget_mode())
            if self.plugin:
                resources.extend(self.plugin.resources())
            return {"resources": resources}
        if method == "resources/templates/list":
            return {"resourceTemplates": RESOURCE_TEMPLATES}
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                raise JsonRpcError(INVALID_PARAMS, "resources/read requires uri")
            if context.is_modern and uri.startswith(SKILL_URI_PREFIX):
                return read_skill_file(uri)
            if self.plugin and self.plugin.owns_resource(uri):
                return self.plugin.read_resource(uri)
            return read_resource(uri, executor=self.executor, mode=widget_mode())
        if method == "prompts/list":
            return {"prompts": PROMPTS}
        if method == "prompts/get":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise JsonRpcError(INVALID_PARAMS, "prompts/get requires name")
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            return get_prompt(name, arguments)
        if method == "completion/complete":
            return complete(params, executor=self.executor)
        # These extensions are defined for 2026-07-28; legacy sessions get -32601 below.
        if method in TASK_METHODS and context.is_modern:
            return self._task(method, params.get("taskId"), context)
        if method == "skills/list" and context.is_modern:
            return list_skills()
        if method == "skills/get" and context.is_modern:
            return get_skill(params.get("uri"))
        raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    def _capabilities(self, *, modern: bool) -> dict[str, Any]:
        # The ChatGPT workspace is an MCP App of its own and stays on with the widget off.
        apps = self.plugin is not None or widget_mode() != "off"
        capabilities = server_capabilities(modern=modern, files=self.uploads.settings, apps=apps)
        return self.plugin.extend_capabilities(capabilities) if self.plugin else capabilities

    def _task(self, method: str, task_id: Any, context: ProtocolContext) -> dict[str, Any]:
        if not context.tasks:
            raise missing_capability(TASKS_EXTENSION, {})
        if method == "tasks/get":
            return self.tasks.get(task_id)
        if method == "tasks/cancel":
            self.tasks.cancel(task_id)
        else:
            self.tasks.check(task_id)  # NotesCTL tasks never ask for input, so an update changes nothing
        return {}

    def _tools_call(self, params: dict[str, Any], context: ProtocolContext, request_id: Any = None) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise JsonRpcError(INVALID_PARAMS, "tools/call requires name")
        if self.plugin and self.plugin.owns_tool(name):
            return self.plugin.call(name, params.get("arguments"), context, request_id)
        spec = TOOLS_BY_NAME.get(name)
        if spec is None:
            raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {name}", data={"availableTools": list(TOOLS_BY_NAME)})
        arguments = validate_arguments(spec.input_schema, params.get("arguments"))
        request_state = params.get("requestState")
        if spec.stages_file or request_state is not None:
            # Before any task exists: the client must send a file's bytes and repeat the call first.
            try:
                arguments, upload_request = self.uploads.resolve(name, arguments, request_state, context)
            except UploadError as exc:
                refusal = envelope(tool=name, exit_code=1, stdout="", stderr=str(exc), duration_seconds=0.0)
                return self._tool_result(spec, refusal, context)
            if upload_request is not None:
                return upload_request

        def run(cancelled: Callable[[], bool]) -> dict[str, Any]:
            return self._tool_result(spec, self.executor.call_tool(spec, arguments, cancelled=cancelled), context)

        request_cancelled = self.cancellation(context, request_id)
        if not context.tasks:
            return run(request_cancelled)
        return self.tasks.call(spec.title, lambda cancelled: wrap_result(run(cancelled), context), request_cancelled=request_cancelled)

    @staticmethod
    def _tool_result(spec: ToolSpec, payload: dict[str, Any], context: ProtocolContext) -> dict[str, Any]:
        meta = result_ui_meta(spec, apps=context.apps, legacy_aliases=context.legacy_aliases, mode=widget_mode())
        structured = with_ui_hints(payload, profile=spec.profile, meta=meta)
        result: dict[str, Any] = {
            "content": [{"type": "text", "text": text_content(structured)}],
            "structuredContent": structured,
            "isError": not payload["succeeded"],
        }
        if meta:
            result["_meta"] = meta
        return result


def initialize_allows_batch(messages: list[Any]) -> bool:
    """Whether a batch's own initialize asks for a revision that has batches.

    This is the whole rule for a session that does not exist yet, so the HTTP
    transport can refuse a batch before it creates or resets a session. Every
    initialize in the batch must agree: the last one sets the session's
    revision, so one that names a revision without batches refuses them all.
    """

    versions = [
        (item.get("params") if isinstance(item.get("params"), dict) else {}).get("protocolVersion")
        for item in messages
        if isinstance(item, dict) and item.get("method") == "initialize"
    ]
    return bool(versions) and all(version in BATCH_LEGACY_VERSIONS for version in versions)


def batch_error() -> dict[str, Any]:
    return error_response(None, INVALID_REQUEST, "JSON-RPC batches are not accepted for this protocol version")

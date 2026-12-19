"""JSON-RPC 2.0 message helpers. Framing lives in the stdio transport."""

from __future__ import annotations

import json
import math
from typing import Any

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_BUSY = -32000
# Room for a 3 MiB file as base64 (4 MiB of text) plus the rest of its request.
MAX_MESSAGE_BYTES = 5 * 1024 * 1024
MAX_JSON_DEPTH = 64
HEADER_MISMATCH = -32020  # a mirrored HTTP header disagrees with the body
MISSING_CLIENT_CAPABILITY = -32021  # the request needs an extension the client did not declare
UNSUPPORTED_PROTOCOL_VERSION = -32022

_ERROR_MESSAGES = {
    PARSE_ERROR: "Parse error",
    INVALID_REQUEST: "Invalid Request",
    METHOD_NOT_FOUND: "Method not found",
    INVALID_PARAMS: "Invalid params",
    INTERNAL_ERROR: "Internal error",
    SERVER_BUSY: "Server busy; retry when outstanding requests finish",
    HEADER_MISMATCH: "Header mismatch",
    MISSING_CLIENT_CAPABILITY: "Missing required client capability",
    UNSUPPORTED_PROTOCOL_VERSION: "Unsupported protocol version",
}


class JsonRpcError(Exception):
    """An error the dispatcher returns to the client as a JSON-RPC error object."""

    def __init__(self, code: int, message: str | None = None, *, data: Any = None, request_id: Any = None):
        super().__init__(message or _ERROR_MESSAGES.get(code, "Error"))
        self.code = code
        self.data = data
        self.request_id = request_id


def encode(message: Any) -> str:
    """Serialize one message on a single line, as the stdio transport requires."""

    # Escaping also keeps an unpaired surrogate from killing the UTF-8 writer.
    return json.dumps(message, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def result_response(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error_response(request_id: Any, code: int, message: str | None = None, *, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message or _ERROR_MESSAGES.get(code, "Error")}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def is_notification(message: dict[str, Any]) -> bool:
    """A message without an ``id`` member. An explicit ``"id": null`` is still a request."""

    return "id" not in message


def parse_line(line: str) -> Any:
    """Decode one stdin line into a JSON-RPC object or a batch array."""

    try:
        if len(line.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise ValueError("message too large")
        value = json.loads(line, parse_constant=_invalid_number, parse_float=_finite_float)
        _check_json_depth(value)
        return value
    except (ValueError, RecursionError, UnicodeError) as exc:
        raise JsonRpcError(PARSE_ERROR) from exc


def _invalid_number(value: str) -> Any:
    raise ValueError(f"Invalid JSON number: {value}")


def _check_json_depth(value: Any) -> None:
    """Bound nested tool objects independently of Python's recursion limit."""

    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > MAX_JSON_DEPTH:
            raise ValueError("JSON nesting is too deep")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON number is out of range")
    return number


def validate_request(message: Any) -> dict[str, Any]:
    """Return the message when it is a well-formed request or notification; raise otherwise."""

    if not isinstance(message, dict):
        raise JsonRpcError(INVALID_REQUEST)
    request_id = message.get("id")
    if request_id is not None and (
        isinstance(request_id, bool)
        or not isinstance(request_id, (str, int, float))
        or (isinstance(request_id, float) and not math.isfinite(request_id))
    ):
        raise JsonRpcError(INVALID_REQUEST)
    if message.get("jsonrpc") != "2.0":
        raise JsonRpcError(INVALID_REQUEST, request_id=request_id)
    method = message.get("method")
    if not isinstance(method, str) or not method:
        raise JsonRpcError(INVALID_REQUEST, request_id=request_id)
    params = message.get("params")
    if params is not None and not isinstance(params, dict):
        raise JsonRpcError(INVALID_REQUEST, request_id=request_id)
    return message

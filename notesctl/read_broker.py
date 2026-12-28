"""The NotesCTL Capability Host: runs TCC-protected Apple Notes work for local clients.

It runs inside the signed NotesCTL Capability Host app. Same-user clients
connect through a private Unix-domain socket and may invoke the protected
NotesCTL command surface. A request carries parser-validated arguments, bounded
standard input, and file descriptors the client opened itself; it cannot choose
a program, environment, interpreter, working directory, or Notes store.

The module and its LaunchAgent label keep the name ``read_broker``, from when
the host only served reads.
"""

from __future__ import annotations

import base64
import array
import contextlib
import functools
import io
import json
import os
import re
import select
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from .runtime import DEFAULT_STORE_DIR, resolve_store_path
from .host_capabilities import (
    CAPABILITY_ENV,
    MAX_CAPABILITY_FDS,
    CapabilityBundle,
    CapabilityError,
    validate_received,
)
from .output_capabilities import (
    OUTPUT_CAPABILITY_ENV,
    OutputTransformationTooLarge,
    finalize_output_receipts,
    output_environment,
    project_output_receipt_size,
    substitute_output_receipts,
    validate_output_metadata,
)
from .protocol_contract import HOST_PROTOCOL_VERSION
from .sealed_runtime import (
    REQUIREMENT_FAILED as SEALED_REQUIREMENT_FAILED,
    verify_sealed_app,
)


PROTOCOL_VERSION = HOST_PROTOCOL_VERSION
LAUNCH_AGENT_LABEL = "net.macstories.notesctl.read-broker"
MAX_STDIN_BYTES = 8 * 1024 * 1024
MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_RESPONSE_BYTES = 192 * 1024 * 1024
MAX_COMMAND_OUTPUT_BYTES = 128 * 1024 * 1024
# The host hands argv to the child CLI through execve, where macOS ARG_MAX
# (1 MiB) bounds argv plus the environment. These limits admit every
# documented inline input: 64 KiB MCP blocks and operations, 65,536-character
# Markdown (up to 256 KiB of UTF-8), 128 checklist items, and 100 batch items
# in 40 KiB. They still leave about 256 KiB for the child's environment, whose
# capability claims are bounded to a few KiB, and for the argv pointers.
MAX_ARGUMENTS = 1024
MAX_ARGUMENT_ITEM_BYTES = 256 * 1024
MAX_ARGUMENT_BYTES = 768 * 1024
COMMAND_TIMEOUT_SECONDS = 900.0
SOCKET_TIMEOUT_SECONDS = 5.0
MAX_CLIENT_WORKERS = 16
PROCESS_TERM_GRACE_SECONDS = 1.0
CLIENT_RESPONSE_GRACE_SECONDS = 5.0
TRANSCRIPTION_WAIT_SECONDS = 45.0  # less than the minute many AI apps wait for a tool
ACTIVE_ENV = "NOTESCTL_READ_BROKER_ACTIVE"
CAPABILITY_ACTIVE_ENV = "NOTESCTL_CAPABILITY_HOST_ACTIVE"
MODE_ENV = "NOTESCTL_CAPABILITY_HOST"
SOCKET_ENV = "NOTESCTL_READ_BROKER_SOCKET"
AGENT_ENV = "NOTESCTL_READ_BROKER_LAUNCH_AGENT"
ARCHIVE_FD_ENV = "NOTESCTL_CAPABILITY_ARCHIVE_FD"
BUNDLED_PYTHON = "Contents/MacOS/NotesCTL Python Runtime"
HOST_CDHASH_ENV = "NOTESCTL_CAPABILITY_HOST_CDHASH"
RUNTIME_ENV = "NOTESCTL_CAPABILITY_RUNTIME"
CAPABILITY_HOST_APP_ENV = "NOTESCTL_CAPABILITY_HOST_APP"
SEALED_RUNTIME_PATHS = {
    "NOTESCTL_BRIDGE_PATH": ("bin", "notesctl-bridge"),
    "NOTESCTL_PRIVATE_PATH": ("bin", "notesctl-private"),
    "NOTESCTL_TRANSCRIBE_PATH": ("bin", "notesctl-transcribe"),
    "NOTESCTL_PENCILKIT_PATH": ("bin", "notesctl-pencilkit"),
    "NOTESCTL_PAPER_PATH": ("bin", "notesctl-paper"),
    "NOTESCTL_PAPERKIT_DECODE_PATH": ("bin", "notesctl-paperkit-decode"),
    "NOTESCTL_PAPERKIT_CREATE_PATH": ("bin", "notesctl-paperkit-create"),
}

_COMMAND_LOCK = threading.Lock()
_TRANSCRIBING = threading.Event()  # the command holding the lock is a live transcription
_CLIENT_SLOTS = threading.BoundedSemaphore(MAX_CLIENT_WORKERS)
_ACTIVE_PROCESSES_LOCK = threading.Lock()
_ACTIVE_PROCESSES: set[subprocess.Popen[bytes]] = set()
_SERVICE_STOPPING = threading.Event()

# These commands do not need access to Notes data or privileged macOS services.
# Paragraph-link orchestration is also local and uses one narrow native RPC.
# Every other parser command is deliberately hosted. A release test proves that
# every top-level command belongs to exactly one side of this split.
LOCAL_COMMANDS = frozenset(
    {
        "completion",
        "config",
        "doctor",
        "help",
        "mcp",
        "onboard",
        "permissions",
        "template",
        "url-handler",
    }
)
PARAGRAPH_LINK_HOSTED_ACTIONS = frozenset()
PARAGRAPH_LINK_LOCAL_ACTIONS = frozenset(
    {
        "create",
        "heal",
        "resolve",
        "open",
        "setup",
        "status",
        "disable",
        "list",
        "show",
        "delete",
    }
)
PARAGRAPH_LINK_NATIVE_OPERATION = "paragraphLinkNative"
PAPER_ANALYSIS_DEST = "analyze_svg"
PAPER_HOSTED_MODES = frozenset({"author", "read"})
PAPER_LOCAL_MODES = frozenset({"analyze-svg"})
PERMISSION_KINDS = frozenset({"automation", "speechRecognition"})
PRIVATE_CONTRACT_COMMANDS = frozenset(
    {
        "batch",
        "attach",
        "capabilities",
        "compose",
        "edit",
        "pin",
        "unpin",
        "add-tag",
        "remove-tag",
        "checklist",
        "check",
        "uncheck",
        "link",
        "link-section",
        "rename",
        "rmfolder",
        "add-table",
        "highlight",
        "smart-folder",
        "sync-nudge",
    }
)
PRIVATE_OPTIONAL_COMMANDS = frozenset(
    {"create", "import-markdown", "move", "delete", "mkfolder"}
)


class ReadBrokerError(RuntimeError):
    """The capability-host request was rejected or could not complete safely."""

    def __init__(self, message: str, *, code: str = "read_broker_unavailable"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class HostedRuntime:
    """Immutable identity inherited from the already-running Swift host."""

    archive_fd: int
    expected_cdhash: str
    runtime: Path
    app: Path


_DispatchResult = TypeVar("_DispatchResult")


def socket_path() -> Path:
    override = os.environ.get(SOCKET_ENV)
    if override:
        return Path(override).expanduser()
    return (
        Path.home()
        / "Library/Application Support/NotesCTL/read-broker.sock"
    )


def launch_agent_path() -> Path:
    override = os.environ.get(AGENT_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library/LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def _mode() -> str:
    return os.environ.get(MODE_ENV, "").strip().casefold()


def force_requested() -> bool:
    return _mode() == "force"


def disabled() -> bool:
    return _mode() in {
        "0",
        "false",
        "off",
        "direct",
        "disabled",
    }


def is_namespace_allowed(args: Any) -> bool:
    """Return whether parsed CLI arguments belong in the capability host."""

    command = getattr(args, "command", None)
    if not isinstance(command, str) or command in LOCAL_COMMANDS:
        return False
    if command == "paragraph-link":
        return getattr(args, "paragraph_action", None) in PARAGRAPH_LINK_HOSTED_ACTIONS
    if command == "paper":
        return getattr(args, PAPER_ANALYSIS_DEST, None) is None
    return True


def _partial_command_scope(parser: Any) -> dict[str, Any]:
    top_level = next(
        action
        for action in parser._actions
        if getattr(action, "dest", None) == "command"
        and isinstance(getattr(action, "choices", None), dict)
    )
    paragraph_parser = top_level.choices["paragraph-link"]
    paragraph_actions = next(
        action
        for action in paragraph_parser._actions
        if getattr(action, "dest", None) == "paragraph_action"
        and isinstance(getattr(action, "choices", None), dict)
    )
    parser_actions = set(paragraph_actions.choices)
    classified = PARAGRAPH_LINK_HOSTED_ACTIONS | PARAGRAPH_LINK_LOCAL_ACTIONS
    if parser_actions != classified or PARAGRAPH_LINK_HOSTED_ACTIONS & PARAGRAPH_LINK_LOCAL_ACTIONS:
        raise ReadBrokerError(
            "Capability Host paragraph-link action scope is incomplete",
            code="broker_command_scope_invalid",
        )
    paper_parser = top_level.choices["paper"]
    paper_analysis = next(
        (
            action
            for action in paper_parser._actions
            if getattr(action, "dest", None) == PAPER_ANALYSIS_DEST
        ),
        None,
    )
    if paper_analysis is None or tuple(paper_analysis.option_strings) != (
        "--analyze-svg",
    ):
        raise ReadBrokerError(
            "Capability Host Paper mode scope is incomplete",
            code="broker_command_scope_invalid",
        )
    return {
        "paragraph-link": {
            "hostedActions": sorted(PARAGRAPH_LINK_HOSTED_ACTIONS),
            "localActions": sorted(PARAGRAPH_LINK_LOCAL_ACTIONS),
            "actionCount": len(parser_actions),
        },
        "paper": {
            "selectorDest": PAPER_ANALYSIS_DEST,
            "hostedModes": sorted(PAPER_HOSTED_MODES),
            "localModes": sorted(PAPER_LOCAL_MODES),
            "modeCount": len(PAPER_HOSTED_MODES | PAPER_LOCAL_MODES),
        },
    }


def _namespace_requires_private_contract(args: Any) -> bool:
    """Return whether hosted execution can reach the private helper."""

    command = getattr(args, "command", None)
    if command in PRIVATE_CONTRACT_COMMANDS:
        return True
    if command in PRIVATE_OPTIONAL_COMMANDS:
        return bool(getattr(args, "private", False))
    if command == "paper":
        return bool(
            getattr(args, "from_svg", None) is not None
            or getattr(args, "drawing_json", None) is not None
        )
    if command == "transcribe":
        return bool(getattr(args, "stored", False))
    return False


def _private_contract_request() -> dict[str, Any]:
    from . import private

    return {
        "version": private.PRIVATE_PROTOCOL_VERSION,
        "requiredActions": sorted(private.REQUIRED_PRIVATE_ACTIONS),
    }


def _validate_requested_private_contract(value: object) -> None:
    """Require an exact caller/host private contract before native dispatch."""

    from . import private

    if not isinstance(value, dict) or set(value) != {"version", "requiredActions"}:
        raise ReadBrokerError(
            "Capability Host private contract is missing or malformed",
            code="private_protocol_mismatch",
        )
    version = value.get("version")
    actions = value.get("requiredActions")
    if (
        isinstance(version, bool)
        or version != private.PRIVATE_PROTOCOL_VERSION
        or not isinstance(actions, list)
        or actions != sorted(private.REQUIRED_PRIVATE_ACTIONS)
    ):
        raise ReadBrokerError(
            "This caller's deep-write contract does not match the installed "
            "Capability Host. Restart the app or terminal that runs NotesCTL; if "
            "the error persists, reinstall NotesCTL.",
            code="private_protocol_mismatch",
        )


def _validated_host_private_protocol(value: object) -> dict:
    from . import private

    return private.validate_protocol_contract(value)


def can_fallback_for_store(args: Any) -> bool:
    """Return whether this command may use the host for the live Notes store."""

    if disabled() or os.environ.get(ACTIVE_ENV) == "1" or os.environ.get(CAPABILITY_ACTIVE_ENV) == "1":
        return False
    if os.environ.get("NOTESCTL_STORE_PATH") or os.environ.get("NOTESCTL_STORE_DIR"):
        return False
    expected = (DEFAULT_STORE_DIR / "NoteStore.sqlite").expanduser().absolute()
    return is_namespace_allowed(args) and resolve_store_path().absolute() == expected


def routing_available() -> bool:
    """Return whether a secure host socket exists for automatic routing."""

    return bool(_socket_metadata(socket_path()).get("secure"))


def paragraph_native_host_eligible() -> bool:
    """Return whether paragraph native work targets the default live store."""

    if (
        disabled()
        or os.environ.get(ACTIVE_ENV) == "1"
        or os.environ.get(CAPABILITY_ACTIVE_ENV) == "1"
    ):
        return False
    if os.environ.get("NOTESCTL_STORE_PATH") or os.environ.get("NOTESCTL_STORE_DIR"):
        return False
    expected = (DEFAULT_STORE_DIR / "NoteStore.sqlite").expanduser().absolute()
    return resolve_store_path().absolute() == expected


def paragraph_native_routing_available() -> bool:
    """Return whether eligible paragraph native work has a secure host socket."""

    return paragraph_native_host_eligible() and routing_available()


def _socket_metadata(path: Path) -> dict[str, Any]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        return {
            "path": str(path),
            "exists": False,
            "secure": False,
            "error": str(exc),
        }
    mode = stat.S_IMODE(metadata.st_mode)
    is_socket = stat.S_ISSOCK(metadata.st_mode)
    secure = is_socket and metadata.st_uid == os.getuid() and mode == 0o600
    return {
        "path": str(path),
        "exists": True,
        "isSocket": is_socket,
        "ownerUid": metadata.st_uid,
        "mode": f"{mode:04o}",
        "secure": secure,
    }


def _recv_exact(connection: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise ReadBrokerError(
                "Capability Host closed the connection early",
                code="invalid_broker_response",
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _send_frame(
    connection: socket.socket,
    payload: dict[str, Any],
    *,
    limit: int,
) -> None:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(encoded) > limit:
        raise ReadBrokerError(
            "Capability Host response exceeds the supported size",
            code="broker_output_too_large",
        )
    connection.sendall(struct.pack("!I", len(encoded)) + encoded)


def _send_request_frame(
    connection: socket.socket,
    payload: dict[str, Any],
    capabilities: CapabilityBundle,
) -> None:
    """Send one request, attaching rights to the first stream bytes only."""

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        raise ReadBrokerError(
            "Capability Host request exceeds the supported size",
            code="invalid_broker_request",
        )
    framed = struct.pack("!I", len(encoded)) + encoded
    ancillary = []
    if capabilities.fds:
        rights = array.array("i", capabilities.fds)
        ancillary = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)]
    sent = connection.sendmsg([framed], ancillary)
    if sent <= 0:
        raise ReadBrokerError("could not send Capability Host request")
    if sent < len(framed):
        connection.sendall(framed[sent:])


def _recv_request_frame(connection: socket.socket) -> tuple[dict[str, Any], CapabilityBundle]:
    """Receive a request and all rights attached to its first stream bytes."""

    control_size = socket.CMSG_SPACE(MAX_CAPABILITY_FDS * array.array("i").itemsize)
    first, ancillary, flags, _address = connection.recvmsg(4, control_size)
    received_fds: list[int] = []
    try:
        # recvmsg installs the returned rights even when its control buffer is
        # truncated. Own every returned descriptor before any rejection path.
        unexpected_control = False
        for level, kind, data in ancillary:
            if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
                unexpected_control = True
                continue
            rights = array.array("i")
            usable = len(data) - (len(data) % rights.itemsize)
            rights.frombytes(data[:usable])
            received_fds.extend(rights)
            unexpected_control |= usable != len(data)
        for fd in received_fds:
            os.set_inheritable(fd, False)
        if not first:
            raise ReadBrokerError(
                "Capability Host closed the connection early",
                code="invalid_broker_request",
            )
        if flags & getattr(socket, "MSG_CTRUNC", 0):
            raise ReadBrokerError(
                "Capability Host capability control data was truncated",
                code="invalid_broker_request",
            )
        if unexpected_control:
            raise ReadBrokerError(
                "Capability Host received unexpected control data",
                code="invalid_broker_request",
            )
        if len(received_fds) > MAX_CAPABILITY_FDS:
            raise ReadBrokerError(
                "Capability Host received too many descriptors",
                code="invalid_broker_request",
            )
        header = first + _recv_exact(connection, 4 - len(first))
        payload = _read_payload(connection, header, limit=MAX_REQUEST_BYTES)
        validating_fds, received_fds = received_fds, []
        try:
            capabilities = validate_received(payload.get("capabilities", []), validating_fds)
        except (CapabilityError, OSError) as exc:
            raise ReadBrokerError(str(exc), code="invalid_broker_request") from exc
        return payload, capabilities
    finally:
        for fd in received_fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _recv_frame(connection: socket.socket, *, limit: int) -> dict[str, Any]:
    return _read_payload(connection, _recv_exact(connection, 4), limit=limit)


def _read_payload(connection: socket.socket, header: bytes, *, limit: int) -> dict[str, Any]:
    """The JSON object that follows a frame's length ``header``."""

    (length,) = struct.unpack("!I", header)
    if length == 0 or length > limit:
        raise ReadBrokerError(
            "Capability Host frame has an invalid size",
            code="invalid_broker_request",
        )
    raw = _recv_exact(connection, length)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ReadBrokerError(
            "Capability Host frame is not valid JSON",
            code="invalid_broker_request",
        ) from exc
    if not isinstance(payload, dict):
        raise ReadBrokerError(
            "Capability Host frame must be a JSON object",
            code="invalid_broker_request",
        )
    return payload


def _request(
    payload: dict[str, Any],
    *,
    timeout: float,
    capabilities: CapabilityBundle | None = None,
) -> dict[str, Any]:
    bundle = capabilities or CapabilityBundle()
    path = socket_path()
    metadata = _socket_metadata(path)
    if not metadata.get("secure"):
        bundle.close()
        raise ReadBrokerError(
            "Capability Host socket is unavailable or has unsafe permissions"
        )
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(path))
            payload = {
                **payload,
                "capabilities": bundle.metadata,
                "outputCapabilities": bundle.output_metadata,
            }
            _send_request_frame(connection, payload, bundle)
            response = _recv_frame(connection, limit=MAX_RESPONSE_BYTES)
    except (OSError, TimeoutError) as exc:
        raise ReadBrokerError(f"could not reach Capability Host: {exc}") from exc
    finally:
        bundle.close()
    if response.get("protocolVersion") != PROTOCOL_VERSION:
        raise ReadBrokerError(
            "Capability Host protocol does not match this CLI",
            code="read_broker_protocol_mismatch",
        )
    if response.get("status") != "ok":
        message = response.get("message")
        code = response.get("code")
        raise ReadBrokerError(
            message if isinstance(message, str) and message else "Capability Host rejected the request",
            code=code if isinstance(code, str) and code else "read_broker_error",
        )
    return response


def _looks_like_json_document(payload: bytes) -> bool:
    return payload.lstrip()[:1] in (b"{", b"[")


def _write_bytes(stream: Any, payload: bytes) -> None:
    binary = getattr(stream, "buffer", None)
    if binary is not None:
        binary.write(payload)
        binary.flush()
        return
    stream.write(payload.decode("utf-8", errors="replace"))
    stream.flush()


def _namespace_consumes_stdin(args: Any) -> bool:
    """Return whether this parsed command can use implicit standard input."""

    command = getattr(args, "command", None)
    if command == "compose":
        return getattr(args, "file", None) is None and getattr(args, "blocks", None) is None
    if command == "edit":
        return not any(
            getattr(args, name, None) is not None
            for name in (
                "old",
                "new",
                "file",
                "operations",
                "insert_after",
                "insert_after_style",
                "blocks",
                "blocks_file",
            )
        )
    if command == "import-markdown":
        return getattr(args, "file", None) is None and getattr(args, "text", None) is None
    return False


def _read_client_stdin(args: Any) -> bytes:
    if not _namespace_consumes_stdin(args):
        return b""
    try:
        if sys.stdin.isatty():
            return b""
    except (AttributeError, OSError):
        return b""
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    try:
        payload = stream.read(MAX_STDIN_BYTES + 1)
    except OSError:
        return b""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if len(payload) > MAX_STDIN_BYTES:
        raise ReadBrokerError(
            "capability host standard input exceeds 8 MiB",
            code="broker_input_too_large",
        )
    return payload


def execute(
    argv: list[str],
    *,
    timeout: float = COMMAND_TIMEOUT_SECONDS + 5,
    capabilities: CapabilityBundle | None = None,
) -> int:
    """Execute one hosted NotesCTL command and reproduce its raw output."""

    bundle = capabilities or CapabilityBundle()
    output_receipts = list(bundle.output_receipts)
    try:
        _validated, parsed_args = _validated_argv(argv)
        requires_private_contract = _namespace_requires_private_contract(parsed_args)
        json_mode = bool(
            getattr(parsed_args, "json", False)
            or getattr(parsed_args, "format", "plain") == "json"
        )
        stdin = _read_client_stdin(parsed_args)
    except BaseException:
        finalize_output_receipts(output_receipts, success=False)
        bundle.close()
        raise
    finalized = False
    try:
        try:
            request = {
                "protocolVersion": PROTOCOL_VERSION,
                "operation": "run",
                "argv": argv,
                "stdinBase64": base64.b64encode(stdin).decode("ascii"),
                "queueBudgetSeconds": timeout,
            }
            if requires_private_contract:
                # The host refuses the run unless this contract is exactly its
                # own, and the hosted command checks the helper's handshake
                # before it writes. No separate status round trip is needed.
                request["privateContract"] = _private_contract_request()
            response = _request(
                request,
                timeout=timeout,
                capabilities=bundle,
            )
        finally:
            bundle.close()
        exit_code = response.get("exitCode")
        stdout_value = response.get("stdoutBase64")
        stderr_value = response.get("stderrBase64")
        if (
            type(exit_code) is not int
            or not isinstance(stdout_value, str)
            or not isinstance(stderr_value, str)
        ):
            raise ReadBrokerError(
                "Capability Host returned a malformed command result",
                code="invalid_broker_response",
            )
        try:
            stdout = base64.b64decode(stdout_value, validate=True)
            stderr = base64.b64decode(stderr_value, validate=True)
        except (ValueError, TypeError) as exc:
            raise ReadBrokerError(
                "Capability Host returned malformed output",
                code="invalid_broker_response",
            ) from exc
        if len(stdout) + len(stderr) > MAX_COMMAND_OUTPUT_BYTES:
            raise ReadBrokerError(
                "Capability Host returned too much output",
                code="broker_output_too_large",
            )
        host_success = exit_code == 0
        # stderr is a text stream: warnings and diagnostics are not JSON even in
        # --json mode. Only a JSON-shaped stderr (a structured error document)
        # gets the JSON-aware substitution, which is what keeps a hostile display
        # path from injecting keys into a document a caller will parse.
        stderr_json_mode = json_mode and _looks_like_json_document(stderr)
        try:
            transformed_stdout_size = project_output_receipt_size(
                stdout,
                output_receipts,
                json_mode=json_mode,
            )
            transformed_stderr_size = project_output_receipt_size(
                stderr,
                output_receipts,
                json_mode=stderr_json_mode,
            )
            if (
                transformed_stdout_size + transformed_stderr_size
                > MAX_COMMAND_OUTPUT_BYTES
            ):
                raise OutputTransformationTooLarge(
                    "Capability Host output exceeds the transformation limit"
                )
            stdout = substitute_output_receipts(
                stdout,
                output_receipts,
                json_mode=json_mode,
                max_bytes=transformed_stdout_size,
            )
            stderr = substitute_output_receipts(
                stderr,
                output_receipts,
                json_mode=stderr_json_mode,
                max_bytes=transformed_stderr_size,
            )
        except OutputTransformationTooLarge as exc:
            raise ReadBrokerError(
                str(exc),
                code="broker_output_too_large",
            ) from exc
        except CapabilityError as exc:
            raise ReadBrokerError(
                str(exc),
                code="invalid_broker_response",
            ) from exc
        if len(stdout) + len(stderr) > MAX_COMMAND_OUTPUT_BYTES:
            raise ReadBrokerError(
                "Capability Host returned too much transformed output",
                code="broker_output_too_large",
            )
        finalize_output_receipts(output_receipts, success=host_success)
        finalized = True
        _write_bytes(sys.stdout, stdout)
        _write_bytes(sys.stderr, stderr)
        return exit_code
    finally:
        if not finalized:
            finalize_output_receipts(output_receipts, success=False)
        bundle.close()


def execute_paragraph_link_native(
    request: dict[str, Any],
    *,
    timeout: float = 50.0,
) -> dict[str, Any]:
    """Run one narrow native paragraph-link transaction in the signed host."""

    response = _request(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "operation": PARAGRAPH_LINK_NATIVE_OPERATION,
            "paragraphLinkRequest": request,
            "queueBudgetSeconds": timeout,
            "privateContract": _private_contract_request(),
        },
        timeout=timeout,
    )
    if set(response) != {
        "protocolVersion",
        "status",
        "paragraphLinkResult",
    }:
        raise ReadBrokerError(
            "Capability Host returned a malformed paragraph-link result",
            code="invalid_broker_response",
        )
    from .paragraph_link_native import unwrap_envelope

    return unwrap_envelope(response["paragraphLinkResult"])


def request_permission(kind: str) -> dict[str, Any]:
    """Request one macOS grant from the responsible signed host process."""

    if kind not in PERMISSION_KINDS:
        raise ValueError(f"unsupported capability-host permission: {kind}")
    response = _request(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "operation": "requestPermission",
            "permission": kind,
        },
        timeout=305,
    )
    permission = response.get("permission")
    if not isinstance(permission, dict):
        raise ReadBrokerError(
            "capability host returned malformed permission status",
            code="invalid_broker_response",
        )
    return permission


def permission_status() -> dict[str, Any]:
    """Read the signed host's macOS permission state without prompting."""

    response = _request(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "operation": "permissionStatus",
        },
        timeout=10,
    )
    permission = response.get("permission")
    if not isinstance(permission, dict):
        raise ReadBrokerError(
            "capability host returned malformed permission status",
            code="invalid_broker_response",
        )
    return permission


RESTART_HOST_WAIT_SECONDS = 10.0
RESTART_HOST_PERMISSION_KEYS = ("fullDiskAccess", "automation", "speechRecognition")


def restart_host(*, wait_seconds: float = RESTART_HOST_WAIT_SECONDS) -> dict[str, Any]:
    """Restart the Capability Host LaunchAgent so macOS re-reads its TCC grants.

    TCC attributes Full Disk Access to the running LaunchAgent process, so a host
    that started before the grant keeps reporting a stale denial until it is
    restarted. This kickstarts the agent, then polls until the new host answers a
    permission status request. It runs client-side only and never raises on a
    launchctl failure; the result carries ``status``, ``restarted``, the fresh
    permission values, and ``error`` when something went wrong.
    """

    from . import launch_agents

    if os.environ.get(CAPABILITY_ACTIVE_ENV) == "1":
        return {
            "status": "error",
            "restarted": False,
            "error": (
                "restart-host must run from a client process, not inside the "
                "Capability Host"
            ),
        }
    target = f"{launch_agents.domain()}/{LAUNCH_AGENT_LABEL}"
    try:
        proc = subprocess.run(
            ["/bin/launchctl", "kickstart", "-k", target],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": "error",
            "restarted": False,
            "error": f"launchctl kickstart failed: {exc}",
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return {
            "status": "error",
            "restarted": False,
            "error": f"launchctl kickstart failed: {detail}",
        }
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            permissions = permission_status()
        except ReadBrokerError as exc:
            if time.monotonic() >= deadline:
                return {
                    "status": "error",
                    "restarted": True,
                    "error": f"Capability Host did not answer after restart: {exc}",
                }
            time.sleep(0.25)
            continue
        return {
            "status": "ok",
            "restarted": True,
            **{key: permissions.get(key) for key in RESTART_HOST_PERMISSION_KEYS},
            **(
                {"fullDiskAccessScope": permissions["fullDiskAccessScope"]}
                if permissions.get("fullDiskAccessScope")
                else {}
            ),
        }


def _launch_agent_status() -> dict[str, Any]:
    import plistlib

    from . import capability_host, launch_agents

    path = launch_agent_path()
    payload: dict[str, Any] = {}
    try:
        loaded = plistlib.loads(path.read_bytes())
        if isinstance(loaded, dict):
            payload = loaded
    except (OSError, plistlib.InvalidFileException):
        pass
    arguments = payload.get("ProgramArguments")
    app_executable = (
        capability_host.app_path()
        / "Contents/MacOS/NotesCTL Capability Host"
    )
    configured = bool(
        payload.get("Label") == LAUNCH_AGENT_LABEL
        and payload.get("RunAtLoad") is True
        and payload.get("KeepAlive") is True
        and arguments
        == [
            str(app_executable),
            "--run-read-broker",
            "--socket",
            str(socket_path()),
        ]
    )
    return {
        "path": str(path),
        "installed": path.is_file(),
        "configured": configured,
        "loaded": configured and launch_agents.is_loaded(LAUNCH_AGENT_LABEL, path),
    }


def _host_status_response(*, timeout: float) -> dict[str, Any]:
    return _request(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "operation": "status",
        },
        timeout=timeout,
    )


def hosted_private_capabilities(*, timeout: float = 20.0) -> dict[str, Any]:
    """Return host capabilities under this caller's private contract."""

    from . import private

    response = _host_status_response(timeout=timeout)
    contract = _validated_host_private_protocol(response.get("privateProtocol"))
    if not contract.get("compatible"):
        return private.unavailable_capabilities(
            "protocol_incompatible",
            error=contract.get("error", "private helper protocol is incompatible"),
        )
    native = response.get("privateCapabilities")
    if not isinstance(native, dict) or not isinstance(
        native.get("frameworkLoaded"), bool
    ) or not isinstance(native.get("contextInitialized"), bool):
        return private.unavailable_capabilities("invalid_capabilities_response")
    payload = dict(native)
    runtime = private.runtime_os()
    payload["available"] = native["contextInitialized"]
    payload["runtimeOS"] = runtime
    payload["features"] = private.feature_matrix(
        core_available=payload["available"],
        runtime=runtime,
        supported_actions=contract.get("supportedActions"),
        native_capabilities=native,
    )
    return payload


def write_helpers_ready(host: dict[str, Any]) -> bool:
    private_protocol = host.get("privateProtocol")
    capabilities = host.get("privateCapabilities")
    bridge_protocol = host.get("bridgeProtocol")
    return (
        isinstance(private_protocol, dict)
        and private_protocol.get("compatible") is True
        and isinstance(capabilities, dict)
        and capabilities.get("available") is True
        and isinstance(bridge_protocol, dict)
        and bridge_protocol.get("compatible") is True
    )


def status(*, timeout: float = 20.0, full: bool = True) -> dict[str, Any]:
    """Inspect the installed host and perform content-free capability probes."""

    socket_info = _socket_metadata(socket_path())
    agent_info = _launch_agent_status()
    response: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    if socket_info.get("secure"):
        try:
            response = (
                _host_status_response(timeout=timeout)
                if full
                else _request(
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "operation": "ping",
                    },
                    timeout=timeout,
                )
            )
        except ReadBrokerError as exc:
            error = str(exc)
            error_code = exc.code
    store = response.get("store") if isinstance(response, dict) else None
    private_capabilities = (
        response.get("privateCapabilities") if isinstance(response, dict) else None
    )
    raw_private_protocol = (
        response.get("privateProtocol") if isinstance(response, dict) else None
    )
    private_protocol = (
        _validated_host_private_protocol(raw_private_protocol)
        if full and response is not None
        else None
    )
    if private_protocol is not None and not private_protocol.get("compatible"):
        from . import private

        private_capabilities = private.unavailable_capabilities(
            "protocol_incompatible",
            error=private_protocol.get(
                "error", "private helper protocol is incompatible"
            ),
        )
    bridge_protocol = (
        response.get("bridgeProtocol") if isinstance(response, dict) else None
    )
    permissions = response.get("permissions") if isinstance(response, dict) else None
    command_scope = response.get("commandScope") if isinstance(response, dict) else None
    protocol_ok = bool(response)
    ready = bool(
        protocol_ok
        and isinstance(store, dict)
        and store.get("readable") is True
        and store.get("schemaOk") is True
    )
    helpers = {
        "privateCapabilities": private_capabilities,
        "privateProtocol": private_protocol,
        "bridgeProtocol": bridge_protocol,
    }
    permission_values = permissions if isinstance(permissions, dict) else {}
    full_ready = bool(
        ready
        and write_helpers_ready(helpers)
        and permission_values.get("fullDiskAccess") == "authorized"
        and permission_values.get("automation") == "authorized"
        and permission_values.get("speechRecognition") == "authorized"
    )
    return {
        "status": "ok" if ready else "error",
        "available": protocol_ok,
        "ready": ready,
        "fullReady": full_ready,
        "protocolVersion": (
            response.get("protocolVersion") if response else None
        ),
        "expectedProtocolVersion": PROTOCOL_VERSION,
        "name": "NotesCTL Capability Host",
        "scope": "complete-protected-cli",
        "commandScope": command_scope,
        "supportsStdin": bool(response and response.get("supportsStdin")),
        "supportsWorkingDirectory": bool(
            response and response.get("supportsWorkingDirectory")
        ),
        "socket": socket_info,
        "launchAgent": agent_info,
        "store": store,
        **helpers,
        "permissions": permissions,
        "error": error,
        "errorCode": error_code,
    }


def _peer_uid(connection: socket.socket) -> int:
    if sys.platform == "darwin":
        local_peercred = getattr(socket, "LOCAL_PEERCRED", 1)
        raw = connection.getsockopt(0, local_peercred, 128)
        if len(raw) < 8:
            raise ReadBrokerError(
                "Capability Host could not authenticate the client",
                code="peer_authentication_failed",
            )
        version, uid = struct.unpack_from("=II", raw)
        if version != 0:
            raise ReadBrokerError(
                "Capability Host received unsupported peer credentials",
                code="peer_authentication_failed",
            )
        return uid
    peercred = getattr(socket, "SO_PEERCRED", None)
    if peercred is not None:
        raw = connection.getsockopt(socket.SOL_SOCKET, peercred, 12)
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid
    raise ReadBrokerError(
        "Capability Host cannot authenticate Unix peers on this platform",
        code="peer_authentication_failed",
    )


def _validated_argv(value: Any) -> tuple[list[str], Any]:
    if not isinstance(value, list) or not value:
        raise ReadBrokerError(
            "Capability Host requires a bounded argument array",
            code="invalid_broker_request",
        )
    if len(value) > MAX_ARGUMENTS:
        raise ReadBrokerError(
            f"Capability Host arguments exceed the {MAX_ARGUMENTS}-argument limit "
            f"({len(value)} arguments)",
            code="broker_input_too_large",
        )
    total = 0
    for index, item in enumerate(value):
        # An empty string is an ordinary value, as in ``edit --new ""``.
        if not isinstance(item, str) or "\0" in item:
            raise ReadBrokerError(
                f"Capability Host argument {index} is not a NUL-free string",
                code="invalid_broker_request",
            )
        try:
            size = len(item.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ReadBrokerError(
                f"Capability Host argument {index} is not valid UTF-8",
                code="invalid_broker_request",
            ) from exc
        if size > MAX_ARGUMENT_ITEM_BYTES:
            raise ReadBrokerError(
                f"Capability Host argument {index} is {size} bytes, over the "
                f"{MAX_ARGUMENT_ITEM_BYTES}-byte limit for one argument",
                code="broker_input_too_large",
            )
        total += size
    if total > MAX_ARGUMENT_BYTES:
        raise ReadBrokerError(
            f"Capability Host arguments total {total} bytes, over the "
            f"{MAX_ARGUMENT_BYTES}-byte limit for all arguments",
            code="broker_input_too_large",
        )
    from .cli import parse_command_line

    parse_output = io.StringIO()
    try:
        with contextlib.redirect_stdout(parse_output), contextlib.redirect_stderr(
            parse_output
        ):
            args = parse_command_line(value)
    except SystemExit as exc:
        raise ReadBrokerError(
            "Capability Host arguments do not match a supported command",
            code="invalid_broker_request",
        ) from exc
    if not is_namespace_allowed(args):
        raise ReadBrokerError(
            "capability host does not run caller-local commands or modes",
            code="broker_command_denied",
        )
    if getattr(args, "command", None) == "export" and getattr(
        args, "template", None
    ) is not None:
        raise ReadBrokerError(
            "hosted export --template requires a caller-materialized --template-file capability",
            code="broker_command_denied",
        )
    from .output_capability_plan import validate_hosted_output_arguments

    try:
        validate_hosted_output_arguments(args)
    except ValueError as exc:
        raise ReadBrokerError(str(exc), code="invalid_broker_request") from exc
    return list(value), args


def _validated_stdin(value: Any) -> bytes:
    if not isinstance(value, str):
        raise ReadBrokerError(
            "capability host standard input is malformed",
            code="invalid_broker_request",
        )
    try:
        payload = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise ReadBrokerError(
            "capability host standard input is malformed",
            code="invalid_broker_request",
        ) from exc
    if len(payload) > MAX_STDIN_BYTES:
        raise ReadBrokerError(
            "capability host standard input exceeds 8 MiB",
            code="broker_input_too_large",
        )
    return payload


def _service_environment(
    broker_socket: Path,
    hosted_runtime: HostedRuntime,
    capabilities: CapabilityBundle | None = None,
    *,
    scratch_directory: Path = Path("/private/tmp"),
) -> dict[str, str]:
    inherited = os.environ
    environment = {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        ACTIVE_ENV: "1",
        CAPABILITY_ACTIVE_ENV: "1",
        SOCKET_ENV: str(broker_socket),
        "TMPDIR": str(scratch_directory),
        ARCHIVE_FD_ENV: str(hosted_runtime.archive_fd),
        HOST_CDHASH_ENV: hosted_runtime.expected_cdhash,
        RUNTIME_ENV: str(hosted_runtime.runtime),
        CAPABILITY_HOST_APP_ENV: str(hosted_runtime.app),
    }
    for key in ("LANG", "LC_ALL", "USER", "LOGNAME"):
        value = inherited.get(key)
        if value:
            environment[key] = value
    for key, relative_path in SEALED_RUNTIME_PATHS.items():
        environment[key] = str(hosted_runtime.runtime.joinpath(*relative_path))
    if capabilities is not None and capabilities.descriptors:
        environment[CAPABILITY_ENV] = json.dumps(
            capabilities.descriptors,
            sort_keys=True,
            separators=(",", ":"),
        )
    if capabilities is not None and capabilities.output_metadata:
        environment[OUTPUT_CAPABILITY_ENV] = output_environment(
            capabilities.output_metadata
        )
    return environment


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Terminate the request's complete process group, then kill stragglers."""

    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (PermissionError, ProcessLookupError):
        pass
    time.sleep(PROCESS_TERM_GRACE_SECONDS)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (PermissionError, ProcessLookupError):
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _sealed_app_for_runtime(runtime: Path) -> Path:
    resources = runtime.parent
    contents = resources.parent
    app = contents.parent
    if (
        runtime.name != "CapabilityRuntime"
        or resources.name != "Resources"
        or contents.name != "Contents"
        or app.suffix != ".app"
    ):
        raise ReadBrokerError(
            "Capability Host runtime is outside a sealed app bundle",
            code="broker_launch_failed",
        )
    return app


def _hosted_runtime_from_environment() -> HostedRuntime:
    """Validate the archive descriptor and identity supplied by the Swift host."""

    if os.environ.get(CAPABILITY_ACTIVE_ENV) != "1":
        raise ReadBrokerError(
            "Capability Host active identity is invalid",
            code="broker_launch_failed",
        )
    try:
        archive_fd = int(os.environ[ARCHIVE_FD_ENV])
        archive_metadata = os.fstat(archive_fd)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise ReadBrokerError(
            "Capability Host archive descriptor is invalid",
            code="broker_launch_failed",
        ) from exc
    if (
        archive_fd < 3
        or not stat.S_ISREG(archive_metadata.st_mode)
        or archive_metadata.st_nlink != 0
    ):
        raise ReadBrokerError(
            "Capability Host archive descriptor is invalid",
            code="broker_launch_failed",
        )
    expected_cdhash = os.environ.get(HOST_CDHASH_ENV, "")
    if re.fullmatch(r"[0-9a-f]{40}", expected_cdhash) is None:
        raise ReadBrokerError(
            "Capability Host identity is invalid",
            code="broker_launch_failed",
        )
    runtime = Path(os.environ.get(RUNTIME_ENV, ""))
    try:
        metadata = runtime.lstat()
        resolved = runtime.resolve(strict=True)
    except OSError as exc:
        raise ReadBrokerError(
            "Capability Host sealed working directory is unavailable",
            code="broker_launch_failed",
        ) from exc
    if (
        not runtime.is_absolute()
        or not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or resolved != runtime.absolute()
    ):
        raise ReadBrokerError(
            "Capability Host sealed working directory is unsafe",
            code="broker_launch_failed",
        )
    app = _sealed_app_for_runtime(resolved)
    if os.environ.get(CAPABILITY_HOST_APP_ENV) != str(app):
        raise ReadBrokerError(
            "Capability Host app identity is invalid",
            code="broker_launch_failed",
        )
    return HostedRuntime(
        archive_fd=archive_fd,
        expected_cdhash=expected_cdhash,
        runtime=resolved,
        app=app,
    )


def _verify_sealed_bundle(hosted_runtime: HostedRuntime) -> None:
    """Require the installed bundle to retain the running host's exact CDHash.

    One in-process Security.framework check performs codesign's deep, strict
    validation and requires the CDHash of that same validated code.
    """

    try:
        status = verify_sealed_app(hosted_runtime.app, hosted_runtime.expected_cdhash)
    except (OSError, ValueError) as exc:
        raise ReadBrokerError(
            "Capability Host could not verify its sealed runtime",
            code="broker_launch_failed",
        ) from exc
    if status == SEALED_REQUIREMENT_FAILED:
        raise ReadBrokerError(
            "Capability Host identity changed after launch",
            code="broker_launch_failed",
        )
    if status != 0:
        raise ReadBrokerError(
            "Capability Host sealed runtime failed signature verification",
            code="broker_launch_failed",
        )


def _bind_hosted_runtime(hosted_runtime: HostedRuntime) -> None:
    """Pin every native lookup to the bundle that owns the running host."""

    os.environ[CAPABILITY_ACTIVE_ENV] = "1"
    os.environ[RUNTIME_ENV] = str(hosted_runtime.runtime)
    os.environ[HOST_CDHASH_ENV] = hosted_runtime.expected_cdhash
    os.environ[CAPABILITY_HOST_APP_ENV] = str(hosted_runtime.app)
    for key, relative_path in SEALED_RUNTIME_PATHS.items():
        os.environ[key] = str(hosted_runtime.runtime.joinpath(*relative_path))


def _guarded_dispatch(
    hosted_runtime: HostedRuntime | None,
    action: Callable[[HostedRuntime], _DispatchResult],
) -> _DispatchResult:
    """Run one protected effect only under the current sealed host identity."""

    if hosted_runtime is None:
        raise ReadBrokerError(
            "Capability Host runtime identity is unavailable",
            code="broker_launch_failed",
        )
    _bind_hosted_runtime(hosted_runtime)
    _verify_sealed_bundle(hosted_runtime)
    return action(hosted_runtime)


def _private_scratch_directory() -> Path:
    try:
        scratch = Path(tempfile.mkdtemp(prefix="notesctl-host-", dir="/private/tmp"))
        os.chmod(scratch, 0o700)
        metadata = scratch.lstat()
    except OSError as exc:
        raise ReadBrokerError(
            "Capability Host could not create private scratch space",
            code="broker_launch_failed",
        ) from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        shutil.rmtree(scratch, ignore_errors=True)
        raise ReadBrokerError(
            "Capability Host private scratch space is unsafe",
            code="broker_launch_failed",
        )
    return scratch


@contextlib.contextmanager
def _archive_for_child(hosted_runtime: HostedRuntime) -> Iterator[int]:
    """The archive descriptor one new CLI process loads its code from.

    The app's own Python launcher ignores it and unpacks its signed archive again
    for every process. A plain Python, which a source build made with
    NOTESCTL_CAPABILITY_PYTHON uses, loads from the descriptor it gets. Every
    /dev/fd open of one descriptor shares one read position, so two processes
    loading at once would read each other's bytes. That one gets its own copy, read
    from the descriptor the host already runs from and never from a path.
    """

    if Path(sys.executable) == hosted_runtime.app / BUNDLED_PYTHON:
        yield hosted_runtime.archive_fd
        return
    descriptor, name = tempfile.mkstemp(prefix="notesctl-python-archive.", dir="/private/tmp")
    try:
        os.unlink(name)
        size = os.fstat(hosted_runtime.archive_fd).st_size
        offset = 0
        while offset < size:
            # pread leaves the host's own read position alone.
            chunk = os.pread(hosted_runtime.archive_fd, size - offset, offset)
            if not chunk:
                raise OSError("the NotesCTL archive ended early")
            written = os.write(descriptor, chunk)
            if not written:
                raise OSError("could not copy the NotesCTL archive")
            offset += written
        os.lseek(descriptor, 0, os.SEEK_SET)
        yield descriptor
    finally:
        os.close(descriptor)


def _spawn_cli(
    arguments: list[str],
    *,
    hosted_runtime: HostedRuntime,
    environment: dict[str, str],
    stdin: int,
    capability_fds: tuple[int, ...] = (),
) -> subprocess.Popen[bytes]:
    with _archive_for_child(hosted_runtime) as archive_fd:
        return subprocess.Popen(
            [sys.executable, "-I", "-S", f"/dev/fd/{archive_fd}", *arguments],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=hosted_runtime.runtime,
            env={**environment, ARCHIVE_FD_ENV: str(archive_fd)},
            start_new_session=True,
            pass_fds=tuple(dict.fromkeys((archive_fd, *capability_fds))),
        )


class ReadyProcess:
    """One CLI process that has finished its imports and waits for a command.

    Starting Python and importing NotesCTL is most of a short command's time, so
    the host does it ahead. The process starts like any other CLI process, with
    the host's own fixed environment. It holds no client data, open file, or
    database, runs one command, and exits. If the host dies it reads the end of
    its input and exits too. Callers hold the command lock.
    """

    def __init__(self, hosted_runtime: HostedRuntime, broker_socket: Path) -> None:
        self._hosted_runtime = hosted_runtime
        self._environment = _service_environment(broker_socket, hosted_runtime)
        self._process: subprocess.Popen[bytes] | None = None

    def start(self, *, just_checked: bool = False) -> None:
        """Start the process unless one is waiting. Without one, a command starts its own.

        The sealed app is checked first, unless the current command's check just passed.
        """

        if _SERVICE_STOPPING.is_set() or (self._process and self._process.poll() is None):
            return
        with contextlib.suppress(OSError, ReadBrokerError):
            if not just_checked:
                _verify_sealed_bundle(self._hosted_runtime)
            self._process = _spawn_cli(
                ["ready"],
                hosted_runtime=self._hosted_runtime,
                environment=self._environment,
                stdin=subprocess.PIPE,
            )

    def take(self) -> subprocess.Popen[bytes] | None:
        process, self._process = self._process, None
        return process if process is not None and process.poll() is None else None

    def stop(self) -> None:
        if self._process is not None:
            self._process.kill()  # it has done nothing yet


def run_ready_command(_arguments: list[str]) -> int:
    """Be a ReadyProcess: import, wait for one command on standard input, and run it."""

    from . import cli

    cli.prepare()
    header = sys.stdin.buffer.read(4)
    if len(header) != 4:
        return 0  # the host is gone
    command = json.loads(sys.stdin.buffer.read(*struct.unpack("!I", header)))
    os.environ["TMPDIR"] = command["scratch"]
    if hasattr(time, "tzset"):
        time.tzset()  # the Mac may have changed time zone since this process started
    sys.argv = ["notesctl", *command["argv"]]
    cli.run_and_exit()


def _run_cli(
    argv: list[str],
    *,
    hosted_runtime: HostedRuntime,
    broker_socket: Path,
    stdin: bytes,
    timeout: float = COMMAND_TIMEOUT_SECONDS,
    capabilities: CapabilityBundle | None = None,
    abandoned: Callable[[], bool] | None = None,
    ready: ReadyProcess | None = None,
) -> tuple[int, bytes, bytes]:
    """Run one NotesCTL command. ``abandoned`` says whether to stop a command that only reads.

    A command with open files from the client always gets a new process.
    """

    if _SERVICE_STOPPING.is_set():
        raise ReadBrokerError(
            "Capability Host is stopping",
            code="read_broker_unavailable",
        )
    scratch = _private_scratch_directory()
    capability_fds = capabilities.fds if capabilities is not None else ()
    process = ready.take() if ready is not None and not capability_fds else None
    try:
        if process is not None:
            command = json.dumps({"argv": argv, "scratch": str(scratch)}).encode("utf-8")
            stdin = struct.pack("!I", len(command)) + command + stdin
        else:
            process = _spawn_cli(
                ["cli", *argv],
                hosted_runtime=hosted_runtime,
                environment=_service_environment(
                    broker_socket,
                    hosted_runtime,
                    capabilities,
                    scratch_directory=scratch,
                ),
                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                capability_fds=capability_fds,
            )
    except OSError as exc:
        shutil.rmtree(scratch, ignore_errors=True)
        raise ReadBrokerError(
            f"Capability Host could not start NotesCTL: {exc}",
            code="broker_launch_failed",
        ) from exc
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    try:
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_fd = process.stdout.fileno()
        stderr_fd = process.stderr.fileno()
        output = {stdout_fd: bytearray(), stderr_fd: bytearray()}
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        stdin_view = memoryview(stdin)
        stdin_offset = 0
        stdin_fd = process.stdin.fileno() if process.stdin is not None else None
        if process.stdin is not None:
            selector.register(process.stdin, selectors.EVENT_WRITE)
        with _ACTIVE_PROCESSES_LOCK:
            _ACTIVE_PROCESSES.add(process)
        deadline = time.monotonic() + timeout
    except BaseException:
        _terminate(process)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if _SERVICE_STOPPING.is_set():
                raise ReadBrokerError(
                    "Capability Host is stopping",
                    code="read_broker_unavailable",
                )
            if remaining <= 0:
                raise ReadBrokerError(
                    "Capability Host command timed out",
                    code="broker_command_timeout",
                )
            if abandoned is not None and abandoned():
                raise ReadBrokerError(
                    "Capability Host client disconnected",
                    code="broker_client_disconnected",
                )
            events = selector.select(min(remaining, 0.5))
            for key, mask in events:
                if stdin_fd is not None and key.fd == stdin_fd:
                    if mask & selectors.EVENT_WRITE:
                        try:
                            written = os.write(
                                key.fd,
                                stdin_view[stdin_offset : stdin_offset + 64 * 1024],
                            )
                            stdin_offset += written
                        except BrokenPipeError:
                            stdin_offset = len(stdin_view)
                        if stdin_offset >= len(stdin_view):
                            selector.unregister(process.stdin)
                            process.stdin.close()
                            if ready is not None:
                                ready.start(just_checked=True)
                    continue
                chunk = os.read(key.fd, 64 * 1024)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output[key.fd].extend(chunk)
                if sum(len(item) for item in output.values()) > MAX_COMMAND_OUTPUT_BYTES:
                    raise ReadBrokerError(
                        "The result is too large to send back. Ask for less with --limit, "
                        "--folder, or one note, or write to a file with --output if the "
                        "command has it.",
                        code="broker_output_too_large",
                    )
        remaining = max(0.0, deadline - time.monotonic())
        return_code = process.wait(timeout=remaining)
    except BaseException:
        # SIGTERM becomes SystemExit in the service process. Kill the active
        # CLI before propagating it so launchd upgrades cannot orphan a read.
        _terminate(process)
        raise
    finally:
        with _ACTIVE_PROCESSES_LOCK:
            _ACTIVE_PROCESSES.discard(process)
        selector.close()
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        process.stdout.close()
        process.stderr.close()
        shutil.rmtree(scratch, ignore_errors=True)
        if ready is not None:
            ready.start()
    return return_code, bytes(output[stdout_fd]), bytes(output[stderr_fd])


def _error_response(error: Exception) -> dict[str, Any]:
    if isinstance(error, ReadBrokerError):
        code = error.code
        message = str(error)
    else:
        code = "read_broker_error"
        message = "Capability Host could not complete the request"
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "status": "error",
        "code": code,
        "message": message,
    }


def _validate_request_schema(request: dict[str, Any]) -> None:
    operation = request.get("operation")
    common = {"protocolVersion", "operation", "capabilities", "outputCapabilities"}
    allowed = {
        "run": common
        | {"argv", "stdinBase64", "queueBudgetSeconds", "privateContract"},
        "status": common,
        "ping": common,
        "requestPermission": common | {"permission"},
        "permissionStatus": common,
        PARAGRAPH_LINK_NATIVE_OPERATION: common
        | {"paragraphLinkRequest", "queueBudgetSeconds", "privateContract"},
    }.get(operation, common)
    required = {"protocolVersion", "operation"}
    if operation == "run":
        required |= {"argv", "stdinBase64", "queueBudgetSeconds"}
    elif operation == PARAGRAPH_LINK_NATIVE_OPERATION:
        required |= {"paragraphLinkRequest", "queueBudgetSeconds"}
    missing = required - set(request)
    unexpected = set(request) - allowed
    if missing or unexpected:
        raise ReadBrokerError(
            "Capability Host request schema is invalid",
            code="invalid_broker_request",
        )


def _wait_for_command_lock(deadline: float, client_connection: socket.socket | None) -> None:
    """Take the command lock, or refuse the request, which then has not run."""

    queued = time.monotonic()
    while not _COMMAND_LOCK.acquire(timeout=0.05):
        if time.monotonic() >= deadline:
            raise ReadBrokerError(
                "Capability Host request expired before dispatch",
                code="broker_request_expired",
            )
        # An app that gives up on a write retries it, and the one still waiting here would run too.
        if _TRANSCRIBING.is_set() and time.monotonic() - queued >= TRANSCRIPTION_WAIT_SECONDS:
            raise ReadBrokerError(
                "NotesCTL is busy transcribing a recording, so this command did not run and changed nothing. "
                "Try again when the transcription ends.",
                code="broker_busy",
            )
        if client_connection is not None and client_disconnected(client_connection):
            raise ReadBrokerError(
                "Capability Host client disconnected before dispatch",
                code="broker_client_disconnected",
            )


def _handle_request(
    request: dict[str, Any],
    *,
    broker_socket: Path,
    hosted_runtime: HostedRuntime | None = None,
    client_connection: socket.socket | None = None,
    capabilities: CapabilityBundle | None = None,
    ready: ReadyProcess | None = None,
) -> dict[str, Any]:
    if request.get("protocolVersion") != PROTOCOL_VERSION:
        raise ReadBrokerError(
            "Capability Host protocol mismatch",
            code="read_broker_protocol_mismatch",
        )
    _validate_request_schema(request)
    operation = request.get("operation")
    if operation != "run" and capabilities is not None and capabilities.descriptors:
        raise ReadBrokerError(
            "Capability Host operation received unexpected descriptors",
            code="invalid_broker_request",
        )
    if operation != "run" and request.get("outputCapabilities") not in (None, []):
        raise ReadBrokerError(
            "Capability Host operation received unexpected output capabilities",
            code="invalid_broker_request",
        )
    if operation == PARAGRAPH_LINK_NATIVE_OPERATION:
        expected_keys = {
            "protocolVersion",
            "operation",
            "paragraphLinkRequest",
            "queueBudgetSeconds",
            "privateContract",
            "capabilities",
            "outputCapabilities",
        }
        if set(request) != expected_keys:
            raise ReadBrokerError(
                "Capability Host paragraph-link request has unexpected fields",
                code="invalid_broker_request",
            )
        _validate_requested_private_contract(request.get("privateContract"))
        budget = request["queueBudgetSeconds"]
        if (
            not isinstance(budget, (int, float))
            or isinstance(budget, bool)
            or not 0 < float(budget) <= 65
        ):
            raise ReadBrokerError(
                "Capability Host paragraph-link queue budget is invalid",
                code="invalid_broker_request",
            )
        deadline = time.monotonic() + float(budget)
        _wait_for_command_lock(deadline, client_connection)
        try:
            if _SERVICE_STOPPING.is_set():
                raise ReadBrokerError(
                    "Capability Host is stopping",
                    code="read_broker_unavailable",
                )
            from .paragraph_link_native import execute_envelope

            def verify_protected_effect() -> None:
                _guarded_dispatch(hosted_runtime, lambda _runtime: None)

            result = _guarded_dispatch(
                hosted_runtime,
                lambda _runtime: execute_envelope(
                    request["paragraphLinkRequest"],
                    before_protected_effect=verify_protected_effect,
                ),
            )
        finally:
            _COMMAND_LOCK.release()
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "status": "ok",
            "paragraphLinkResult": result,
        }
    if operation in {"status", "ping"}:
        from .store import NotesStore

        store = _guarded_dispatch(
            hosted_runtime,
            lambda _runtime: NotesStore(resolve_store_path()).status().to_json(),
        )
        if operation == "ping":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "status": "ok",
                "store": store,
            }
        from . import bridge, capability_host, private

        private_protocol = _guarded_dispatch(
            hosted_runtime,
            lambda _runtime: private.probe_protocol_version(),
        )
        private_capabilities = _guarded_dispatch(
            hosted_runtime,
            lambda _runtime: private.capabilities(),
        )
        bridge_protocol = _guarded_dispatch(
            hosted_runtime,
            lambda _runtime: bridge.probe_protocol_version(),
        )
        permissions = _guarded_dispatch(
            hosted_runtime,
            lambda _runtime: capability_host.permission_status(),
        )
        from .cli import shared_parser

        parser = shared_parser()
        subparsers = next(
            action
            for action in parser._actions
            if hasattr(action, "choices") and isinstance(action.choices, dict)
        )
        commands = sorted(set(subparsers.choices) - LOCAL_COMMANDS)
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "status": "ok",
            "store": store,
            "privateCapabilities": private_capabilities,
            "privateProtocol": private_protocol,
            "bridgeProtocol": bridge_protocol,
            "permissions": permissions,
            "commandScope": {
                "commands": commands,
                "count": len(commands),
                "localCommands": sorted(LOCAL_COMMANDS),
                "partialCommands": _partial_command_scope(parser),
            },
            "supportsStdin": True,
            "supportsWorkingDirectory": False,
        }
    if operation == "requestPermission":
        from . import capability_host

        permission = request.get("permission")
        if permission not in PERMISSION_KINDS:
            raise ReadBrokerError(
                "capability host permission request is invalid",
                code="invalid_broker_request",
            )
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "status": "ok",
            "permission": _guarded_dispatch(
                hosted_runtime,
                lambda _runtime: capability_host.request_permission(permission),
            ),
        }
    if operation == "permissionStatus":
        from . import capability_host

        return {
            "protocolVersion": PROTOCOL_VERSION,
            "status": "ok",
            "permission": _guarded_dispatch(
                hosted_runtime,
                lambda _runtime: capability_host.permission_status(),
            ),
        }
    if operation != "run":
        raise ReadBrokerError(
            "Capability Host operation is not supported",
            code="invalid_broker_request",
        )
    argv, parsed_args = _validated_argv(request.get("argv"))
    requires_private_contract = _namespace_requires_private_contract(parsed_args)
    if requires_private_contract:
        _validate_requested_private_contract(request.get("privateContract"))
    elif "privateContract" in request:
        raise ReadBrokerError(
            "Capability Host received an unnecessary private contract",
            code="invalid_broker_request",
        )
    if capabilities is None:
        capabilities = CapabilityBundle()
    try:
        capabilities.output_metadata = validate_output_metadata(
            request.get("outputCapabilities", []),
            capabilities,
        )
    except (CapabilityError, OSError) as exc:
        raise ReadBrokerError(str(exc), code="invalid_broker_request") from exc
    stdin = _validated_stdin(request.get("stdinBase64"))
    budget = request.get("queueBudgetSeconds", COMMAND_TIMEOUT_SECONDS + 5)
    if (
        not isinstance(budget, (int, float))
        or isinstance(budget, bool)
        or not 0 < budget <= COMMAND_TIMEOUT_SECONDS + 5
    ):
        raise ReadBrokerError(
            "Capability Host queue budget is invalid",
            code="invalid_broker_request",
        )
    queue_deadline = time.monotonic() + float(budget)
    _wait_for_command_lock(queue_deadline, client_connection)
    try:
        if time.monotonic() >= queue_deadline:
            raise ReadBrokerError(
                "Capability Host request expired before dispatch",
                code="broker_request_expired",
            )
        if client_connection is not None and client_disconnected(client_connection):
            raise ReadBrokerError(
                "Capability Host client disconnected before dispatch",
                code="broker_client_disconnected",
            )
        command_budget = min(
            COMMAND_TIMEOUT_SECONDS,
            queue_deadline - time.monotonic() - CLIENT_RESPONSE_GRACE_SECONDS,
        )
        if command_budget <= 0:
            raise ReadBrokerError(
                "Capability Host request expired before dispatch",
                code="broker_request_expired",
            )
        # Transcription can hold the command lock for minutes and changes nothing, so
        # it ends with its caller. Anything else finishes: it may be saving a note.
        abandoned = None
        if client_connection is not None and parsed_args.command == "transcribe" and not parsed_args.stored:
            abandoned = functools.partial(client_disconnected, client_connection)
            _TRANSCRIBING.set()
        return_code, stdout, stderr = _guarded_dispatch(
            hosted_runtime,
            lambda runtime: _run_cli(
                argv,
                hosted_runtime=runtime,
                broker_socket=broker_socket,
                stdin=stdin,
                timeout=command_budget,
                capabilities=capabilities,
                abandoned=abandoned,
                ready=ready,
            ),
        )
    finally:
        _TRANSCRIBING.clear()
        _COMMAND_LOCK.release()
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": return_code,
        "stdoutBase64": base64.b64encode(stdout).decode("ascii"),
        "stderrBase64": base64.b64encode(stderr).decode("ascii"),
    }


def client_disconnected(connection: socket.socket) -> bool:
    """Check for an orderly peer close without consuming request bytes."""

    try:
        readable, _, _ = select.select([connection], [], [], 0)
        return bool(readable) and connection.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _submit_connection(
    executor: Any,
    connection: socket.socket,
    handler: Any,
) -> bool:
    """Authenticate and admit one connection without growing an unbounded queue."""

    try:
        if _peer_uid(connection) != os.getuid():
            raise ReadBrokerError(
                "Capability Host client belongs to another user",
                code="peer_authentication_failed",
            )
    except (OSError, ReadBrokerError) as exc:
        try:
            _send_frame(connection, _error_response(exc), limit=MAX_RESPONSE_BYTES)
        except (OSError, ReadBrokerError):
            pass
        connection.close()
        return False
    if _SERVICE_STOPPING.is_set() or not _CLIENT_SLOTS.acquire(blocking=False):
        error = ReadBrokerError(
            "Capability Host is busy",
            code="broker_busy",
        )
        try:
            _send_frame(connection, _error_response(error), limit=MAX_RESPONSE_BYTES)
        except (OSError, ReadBrokerError):
            pass
        connection.close()
        return False

    def admitted() -> None:
        try:
            handler(connection)
        finally:
            _CLIENT_SLOTS.release()

    try:
        executor.submit(admitted)
    except BaseException:
        _CLIENT_SLOTS.release()
        connection.close()
        raise
    return True


def _prepare_socket(path: Path) -> socket.socket:
    if sys.platform == "darwin" and len(os.fsencode(path)) > 103:
        raise ReadBrokerError(
            "Capability Host socket path exceeds macOS's 103-byte limit",
            code="unsafe_broker_path",
        )
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_metadata = parent.lstat()
    if (
        not stat.S_ISDIR(parent_metadata.st_mode)
        or parent_metadata.st_uid != os.getuid()
    ):
        raise ReadBrokerError(
            "Capability Host directory is not owned by the current user",
            code="unsafe_broker_path",
        )
    os.chmod(parent, 0o700)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
            raise ReadBrokerError(
                "Capability Host socket path is occupied by an unsafe file",
                code="unsafe_broker_path",
            )
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(path))
        except OSError:
            path.unlink()
        else:
            raise ReadBrokerError(
                "Capability Host is already running",
                code="read_broker_already_running",
            )
        finally:
            probe.close()
    previous_umask = os.umask(0o077)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(8)
    except Exception:
        listener.close()
        raise
    finally:
        os.umask(previous_umask)
    return listener


def serve(*, broker_socket: Path) -> None:
    import concurrent.futures

    from . import store  # noqa: F401 - loaded now, so the first status check doesn't wait for it

    hosted_runtime = _hosted_runtime_from_environment()
    listener = _prepare_socket(broker_socket)
    previous_handlers = {
        handled_signal: signal.getsignal(handled_signal)
        for handled_signal in (signal.SIGTERM, signal.SIGINT)
    }

    def stop_service(_signum, _frame):
        _SERVICE_STOPPING.set()
        with _ACTIVE_PROCESSES_LOCK:
            active = list(_ACTIVE_PROCESSES)
        for process in active:
            _terminate(process)
        raise SystemExit(0)

    for handled_signal in previous_handlers:
        signal.signal(handled_signal, stop_service)
    def handle_connection(connection: socket.socket) -> None:
        with connection:
            connection.settimeout(SOCKET_TIMEOUT_SECONDS)
            capabilities: CapabilityBundle | None = None
            try:
                request, capabilities = _recv_request_frame(connection)
                response = _handle_request(
                    request,
                    hosted_runtime=hosted_runtime,
                    broker_socket=broker_socket,
                    client_connection=connection,
                    capabilities=capabilities,
                    ready=ready,
                )
            except Exception as exc:  # keep the service alive after bad clients
                response = _error_response(exc)
            finally:
                if capabilities is not None:
                    capabilities.close()
            try:
                _send_frame(connection, response, limit=MAX_RESPONSE_BYTES)
            except (OSError, ReadBrokerError):
                pass

    _SERVICE_STOPPING.clear()
    ready = ReadyProcess(hosted_runtime, broker_socket)
    ready.start()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CLIENT_WORKERS)
    try:
        while True:
            connection, _address = listener.accept()
            _submit_connection(executor, connection, handle_connection)
    finally:
        _SERVICE_STOPPING.set()
        ready.stop()
        executor.shutdown(wait=False, cancel_futures=True)
        for handled_signal, previous in previous_handlers.items():
            signal.signal(handled_signal, previous)
        listener.close()
        try:
            metadata = broker_socket.lstat()
            if stat.S_ISSOCK(metadata.st_mode) and metadata.st_uid == os.getuid():
                broker_socket.unlink()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run the local NotesCTL Capability Host")
    parser.add_argument("--socket", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        serve(
            broker_socket=args.socket.expanduser(),
        )
    except (OSError, ReadBrokerError) as exc:
        print(f"notesctl Capability Host failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Glue to the compiled `notesctl-bridge` helper (public Notes writes).

The bridge performs writes through Notes.app scripting. This module prefers the
compiled Swift helper (subprocess + JSON, per docs/bridge-contract.md). Plain
note creation alone falls back to inline `osascript` when the helper is absent;
the rest of the public write surface requires the helper.
"""

from __future__ import annotations

import html
import json
import os
import subprocess
from dataclasses import dataclass, field

from .protocol_contract import check_handshake
from .runtime import resolve_binary_path
from .sealed_runtime import hosted_execution_required, run_bundled_native

BRIDGE_PROTOCOL_VERSION = 2
REQUIRED_BRIDGE_ACTIONS = frozenset(
    {
        "append_html",
        "append_note",
        "create_folder",
        "create_note",
        "create_note_html",
        "delete_note",
        "default_location",
        "selection",
        "reveal_object",
        "move_note",
        "prepend_note",
    }
)
BRIDGE_SUCCESS_STATUSES = frozenset({"ok", "created", "updated", "deleted", "planned"})
BRIDGE_WRITE_ACTIONS = frozenset(
    {
        "append_html",
        "append_note",
        "create_folder",
        "create_note",
        "create_note_html",
        "delete_note",
        "move_note",
        "prepend_note",
    }
)
DEFAULT_AUTOMATION_TIMEOUT = 12
MIN_AUTOMATION_TIMEOUT = 1
MAX_AUTOMATION_TIMEOUT = 120
MAX_REQUEST_BYTES = 1_048_576

_protocol_probe_cache: dict | None = None


class BridgeError(RuntimeError):
    def __init__(self, message: str, *, code: str = "bridge_error", response: dict | None = None):
        super().__init__(message)
        self.code = code
        self.response = response or {}



@dataclass
class BridgeResult:
    status: str
    message: str
    data: dict = field(default_factory=dict)


def bridge_path():
    return resolve_binary_path(__file__, "notesctl-bridge", "NOTESCTL_BRIDGE_PATH")


def bridge_available() -> bool:
    path = bridge_path()
    return bool(path and path.is_file() and os.access(path, os.X_OK))


def _format_seconds(value: float) -> str:
    return f"{value:g}"


def _validate_timeout(timeout: int | float) -> float:
    if isinstance(timeout, bool):
        raise BridgeError("Timeout must be a number of seconds")
    try:
        seconds = float(timeout)
    except (TypeError, ValueError) as exc:
        raise BridgeError("Timeout must be a number of seconds") from exc
    if seconds < MIN_AUTOMATION_TIMEOUT:
        raise BridgeError(f"Timeout must be at least {MIN_AUTOMATION_TIMEOUT}s")
    if seconds > MAX_AUTOMATION_TIMEOUT:
        raise BridgeError(f"Timeout must be at most {MAX_AUTOMATION_TIMEOUT}s")
    return seconds


def _automation_error(message: str) -> str:
    lowered = message.casefold()
    if "-1743" in message or "not authorized" in lowered or "not authorised" in lowered:
        return (
            f"{message}\n"
            "Run 'notesctl onboard' to grant Notes Automation to the Capability Host. "
            "Intentional direct mode needs the calling process's Automation grant."
        )
    return message


def html_body(title: str, body: str) -> str:
    title_html = f"<h1>{html.escape(title)}</h1>"
    paragraphs = []
    for chunk in body.split("\n\n"):
        escaped = html.escape(chunk).replace("\n", "<br>")
        if escaped:
            paragraphs.append(f"<p>{escaped}</p>")
    return title_html + "".join(paragraphs)


def _outcome_unknown(payload: dict, message: str) -> BridgeError:
    """An error raised after the helper may have run its write.

    Notes can still save after a timeout, a crash, or an unreadable reply. A
    write action that is not a dry run says so with ``indeterminate``, so a
    caller inspects the note instead of retrying into a duplicate.
    """

    if payload.get("action") not in BRIDGE_WRITE_ACTIONS or payload.get("dryRun") is True:
        return BridgeError(message)
    return BridgeError(
        message,
        response={
            "status": "error",
            "code": "bridge_error",
            "message": message,
            "indeterminate": True,
        },
    )


def _bridge_call_raw(payload: dict, timeout: float) -> dict:
    if not isinstance(payload, dict):
        raise BridgeError("notesctl-bridge request must be a JSON object")
    path = bridge_path()
    if not path or not bridge_available():
        raise BridgeError(
            "notesctl-bridge helper is not installed or executable. Run ./install.sh."
        )
    try:
        request_json = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise BridgeError(f"notesctl-bridge request is not valid JSON: {exc}") from exc
    if len(request_json.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise BridgeError(
            f"notesctl-bridge request exceeds the {MAX_REQUEST_BYTES}-byte limit"
        )
    try:
        proc = run_bundled_native(
            [str(path)],
            expected_target="bin/notesctl-bridge",
            input=request_json,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise _outcome_unknown(
            payload, f"Notes automation timed out after {_format_seconds(timeout)}s"
        ) from exc
    except OSError as exc:
        detail = exc.strerror or str(exc)
        raise BridgeError(f"could not execute notesctl-bridge: {detail}") from exc
    stdout = (proc.stdout or "").strip()
    if not stdout:
        raise _outcome_unknown(
            payload, (proc.stderr or "notesctl-bridge produced no output").strip()
        )
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise _outcome_unknown(
            payload, f"notesctl-bridge returned invalid JSON: {stdout[:200]}"
        ) from exc
    if not isinstance(data, dict):
        raise _outcome_unknown(
            payload, "notesctl-bridge returned a JSON value that is not an object"
        )
    status = data.get("status")
    if proc.returncode != 0 and status != "error":
        raise _outcome_unknown(
            payload, "notesctl-bridge returned success JSON with a nonzero exit status"
        )
    if status == "error":
        code = data.get("code")
        message = data.get("message")
        if (
            proc.returncode == 0
            or not isinstance(code, str)
            or not code
            or not isinstance(message, str)
            or not message
        ):
            raise BridgeError("notesctl-bridge returned a malformed error response")
        data = {**data, "message": _automation_error(message)}
        raise BridgeError(data["message"], code=code, response=data)
    if not isinstance(status, str) or status not in BRIDGE_SUCCESS_STATUSES:
        raise BridgeError(
            f"notesctl-bridge returned an unrecognized success status: {status!r}"
        )
    return data


def probe_protocol_version(timeout: float = 5) -> dict:
    global _protocol_probe_cache
    if _protocol_probe_cache is not None:
        return _protocol_probe_cache
    try:
        data = _bridge_call_raw({"action": "protocol_version"}, timeout)
    except BridgeError as exc:
        result = {
            "ok": False,
            "reachable": False,
            "compatible": False,
            "version": None,
            "supportedActions": None,
            "error": str(exc),
        }
    else:
        version = data.get("protocolVersion")
        supported_actions, error = check_handshake(
            version,
            data.get("supportedActions"),
            expected_version=BRIDGE_PROTOCOL_VERSION,
            required_actions=REQUIRED_BRIDGE_ACTIONS,
        )
        if data.get("status") != "ok":
            error = "protocol_version must return status 'ok'"
        compatible = error is None
        result = {
            "ok": compatible,
            "reachable": True,
            "compatible": compatible,
            "version": version,
            "supportedActions": supported_actions,
        }
        if error:
            result["error"] = error
    _protocol_probe_cache = result
    return result


def reset_probe_cache() -> None:
    global _protocol_probe_cache
    _protocol_probe_cache = None


def require_bridge(timeout: float = 5) -> None:
    if not bridge_available():
        raise BridgeError(
            "notesctl-bridge helper is not installed or executable. Run ./install.sh.",
            code="helper_unavailable",
        )
    probe = probe_protocol_version(timeout=timeout)
    if not probe.get("reachable"):
        raise BridgeError(
            "notesctl-bridge protocol handshake failed: "
            f"{probe.get('error', 'no response')}",
            code="helper_unavailable",
        )
    if not probe.get("compatible"):
        raise BridgeError(
            "notesctl-bridge protocol is incompatible: "
            f"{probe.get('error', 'unsupported helper contract')}. "
            "Reinstall with ./install.sh.",
            code="helper_unavailable",
        )


def _bridge_call(payload: dict, timeout: float) -> dict:
    require_bridge(timeout=min(timeout, 5))
    return _bridge_call_raw(payload, timeout)


def _require_action_status(data: dict, *, action: str, expected: str) -> None:
    status = data.get("status")
    if status != expected:
        raise BridgeError(
            f"notesctl-bridge action {action!r} returned status {status!r}; "
            f"expected {expected!r}"
        )


def _require_created_note_id(data: dict, *, action: str) -> str:
    _require_action_status(data, action=action, expected="created")
    note_id = data.get("noteId")
    if not isinstance(note_id, str) or not note_id.strip():
        raise BridgeError(
            f"notesctl-bridge action {action!r} returned no usable noteId"
        )
    return note_id


def _run_osascript(script: str, timeout: int | float, arguments: tuple[str, ...] = ()) -> str:
    timeout = _validate_timeout(timeout)
    try:
        proc = subprocess.run(
            ["osascript", "-e", script, *arguments],
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # Only note creation runs here, and Notes may still save the note.
        raise _outcome_unknown(
            {"action": "create_note"},
            f"Notes automation timed out after {_format_seconds(timeout)}s",
        ) from exc
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "Notes automation failed").strip()
        raise BridgeError(_automation_error(message))
    return proc.stdout.strip()


def _osascript_create(title: str, body: str, folder: str | None, timeout: float) -> str:
    # Title comes ONLY from the <h1> in the HTML body. Passing name: as well
    # makes Notes insert a second title line (duplicated-title bug). The body and
    # folder travel as run arguments, so no text needs AppleScript escaping.
    if folder:
        script = (
            "on run argv\n"
            "  set noteBody to item 1 of argv\n"
            "  set folderName to item 2 of argv\n"
            '  tell application "Notes"\n'
            "    considering case\n"
            "      set candidates to every folder whose name is folderName\n"
            "    end considering\n"
            '    if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; '
            'use the private path with an exact folder identifier"\n'
            "    set newNote to make new note at (item 1 of candidates) with properties {body:noteBody}\n"
            "    return id of newNote\n"
            "  end tell\n"
            "end run"
        )
        return _run_osascript(script, timeout, (html_body(title, body), folder))
    script = (
        "on run argv\n"
        "  set noteBody to item 1 of argv\n"
        '  tell application "Notes"\n'
        "    set newNote to make new note with properties {body:noteBody}\n"
        "    return id of newNote\n"
        "  end tell\n"
        "end run"
    )
    return _run_osascript(script, timeout, (html_body(title, body),))


def create_note(
    title: str,
    body: str,
    folder: str | None = None,
    timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
) -> BridgeResult:
    if not title.strip():
        raise BridgeError("Title is required")
    seconds = _validate_timeout(timeout)
    if bridge_available() or hosted_execution_required():
        payload = {"action": "create_note", "title": title, "body": body}
        if folder:
            payload["folder"] = folder
        data = _bridge_call(payload, seconds)
        identifier = _require_created_note_id(data, action="create_note")
        return BridgeResult(
            "ok", "created", {"automationId": identifier, "via": "bridge"}
        )
    identifier = _osascript_create(title, body, folder, seconds)
    if not isinstance(identifier, str) or not identifier.strip():
        raise BridgeError("Notes automation returned no usable note ID after create")
    return BridgeResult(
        "ok", "created", {"automationId": identifier, "via": "osascript"}
    )


def move_note(
    note_id: str, folder: str, timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
    *, dry_run: bool = False, if_revision: str | None = None, unguarded: bool = False,
) -> BridgeResult:
    if dry_run or if_revision is not None:
        return _reviewed_mutation({"action": "move_note", "id": note_id, "folder": folder}, timeout, dry_run, if_revision, unguarded)
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError("move requires the notesctl-bridge helper. Run ./install.sh.")
    data = _bridge_call(
        {"action": "move_note", "id": note_id, "folder": folder}, seconds
    )
    _require_action_status(data, action="move_note", expected="updated")
    return BridgeResult("ok", "updated", {"via": "bridge"})


def delete_note(
    note_id: str, timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
    *, dry_run: bool = False, if_revision: str | None = None, unguarded: bool = False,
) -> BridgeResult:
    if dry_run or if_revision is not None:
        return _reviewed_mutation({"action": "delete_note", "id": note_id}, timeout, dry_run, if_revision, unguarded)
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError(
            "delete requires the notesctl-bridge helper. Run ./install.sh."
        )
    data = _bridge_call({"action": "delete_note", "id": note_id}, seconds)
    _require_action_status(data, action="delete_note", expected="deleted")
    return BridgeResult("ok", "deleted", {"via": "bridge"})


def append_note(
    text: str,
    note_id: str | None = None,
    title: str | None = None,
    timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
    *, dry_run: bool = False, if_revision: str | None = None, unguarded: bool = False,
) -> BridgeResult:
    if dry_run or if_revision is not None:
        return _reviewed_mutation({"action": "append_note", "id": note_id, "title": title, "text": text}, timeout, dry_run, if_revision, unguarded)
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError(
            "append requires the notesctl-bridge helper. Run ./install.sh."
        )
    payload: dict = {"action": "append_note", "text": text}
    if note_id:
        payload["id"] = note_id
    elif title:
        payload["title"] = title
    else:
        raise BridgeError("append requires either a note id or a title")
    data = _bridge_call(payload, seconds)
    _require_action_status(data, action="append_note", expected="updated")
    return BridgeResult("ok", "updated", {"via": "bridge"})


def create_folder(
    name: str,
    account: str | None = None,
    timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
) -> BridgeResult:
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError(
            "create-folder requires the notesctl-bridge helper. Run ./install.sh."
        )
    payload: dict = {"action": "create_folder", "name": name}
    if account:
        payload["account"] = account
    data = _bridge_call(payload, seconds)
    _require_action_status(data, action="create_folder", expected="created")
    return BridgeResult("ok", "created", {"via": "bridge"})


def prepend_note(
    text: str,
    note_id: str | None = None,
    title: str | None = None,
    timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
    *, dry_run: bool = False, if_revision: str | None = None, unguarded: bool = False,
) -> BridgeResult:
    if dry_run or if_revision is not None:
        return _reviewed_mutation({"action": "prepend_note", "id": note_id, "title": title, "text": text}, timeout, dry_run, if_revision, unguarded)
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError(
            "prepend requires the notesctl-bridge helper. Run ./install.sh."
        )
    payload: dict = {"action": "prepend_note", "text": text}
    if note_id:
        payload["id"] = note_id
    elif title:
        payload["title"] = title
    else:
        raise BridgeError("prepend requires either a note id or a title")
    data = _bridge_call(payload, seconds)
    _require_action_status(data, action="prepend_note", expected="updated")
    return BridgeResult("ok", "updated", {"via": "bridge"})


def create_note_html(
    title: str,
    body_html: str,
    folder: str | None = None,
    timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
) -> BridgeResult:
    if not title.strip():
        raise BridgeError("Title is required")
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError(
            "import-markdown requires the notesctl-bridge helper. Run ./install.sh."
        )
    payload: dict = {"action": "create_note_html", "title": title, "html": body_html}
    if folder:
        payload["folder"] = folder
    data = _bridge_call(payload, seconds)
    identifier = _require_created_note_id(data, action="create_note_html")
    return BridgeResult("ok", "created", {"automationId": identifier, "via": "bridge"})


def append_html(
    body_html: str,
    note_id: str | None = None,
    title: str | None = None,
    timeout: int | float = DEFAULT_AUTOMATION_TIMEOUT,
    *, dry_run: bool = False, if_revision: str | None = None, unguarded: bool = False,
) -> BridgeResult:
    if dry_run or if_revision is not None:
        return _reviewed_mutation({"action": "append_html", "id": note_id, "title": title, "html": body_html}, timeout, dry_run, if_revision, unguarded)
    seconds = _validate_timeout(timeout)
    if not bridge_available():
        raise BridgeError(
            "import-markdown requires the notesctl-bridge helper. Run ./install.sh."
        )
    payload: dict = {"action": "append_html", "html": body_html}
    if note_id:
        payload["id"] = note_id
    elif title:
        payload["title"] = title
    else:
        raise BridgeError("append requires either a note id or a title")
    data = _bridge_call(payload, seconds)
    _require_action_status(data, action="append_html", expected="updated")
    return BridgeResult("ok", "updated", {"via": "bridge"})


def ui_command(action: str, **fields) -> dict:
    """Run one bounded, path-free Notes UI operation through the signed bridge."""
    if action not in {"selection", "default_location", "reveal_object"}:
        raise ValueError("Unsupported Notes UI action")
    data = _bridge_call({"action": action, **fields}, DEFAULT_AUTOMATION_TIMEOUT)
    _require_action_status(data, action=action, expected="ok")
    return data


def _reviewed_mutation(payload: dict, timeout: float, dry_run: bool, revision: str | None, unguarded: bool) -> BridgeResult:
    if unguarded:
        raise BridgeError("Unguarded mode cannot carry revision preconditions", code="invalid_request")
    payload = {key: value for key, value in payload.items() if value is not None}
    payload["dryRun"] = dry_run
    if revision is not None:
        payload["ifRevision"] = revision
    expected = "planned" if dry_run else "deleted" if payload["action"] == "delete_note" else "updated"
    try:
        data = _bridge_call(payload, _validate_timeout(timeout))
        _require_action_status(data, action=payload["action"], expected=expected)
    except BridgeError as exc:
        # A structured helper error says itself whether its write script ran. A
        # timeout, a crash, or an unreadable reply leaves the outcome unknown.
        helper_reported = exc.response.get("status") == "error"
        uncertain = exc.response.get("indeterminate") is True if helper_reported else True
        refused = exc.code in {"revision_conflict", "unsupported_note", "invalid_request", "not_authorized", "helper_unavailable"}
        if not dry_run and uncertain and not refused:
            exc.response = {"status": "error", "code": exc.code, "message": str(exc), **exc.response, "indeterminate": True}
        raise
    return BridgeResult(expected, expected, {key: value for key, value in data.items() if key != "status"})

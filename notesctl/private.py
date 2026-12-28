"""Glue to the compiled `notesctl-private` helper (NotesShared deep writes).

Deep writes are gated behind an explicit deep-write command or `--private`, a
protocol-version handshake, and the helper's own fixed action whitelist. This
module never mutates SQLite and never runs arbitrary selectors; it only shuttles
bounded JSON to the helper.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .protocol_contract import (
    PRIVATE_PROTOCOL_VERSION,
    REQUIRED_PRIVATE_ACTIONS,
    check_handshake,
)
from .runtime import DEFAULT_STORE_DIR, resolve_binary_path, resolve_store_path
from .sealed_runtime import run_bundled_native

PRIVATE_SUCCESS_STATUSES = frozenset(
    {"ok", "created", "updated", "deleted", "planned"}
)
DEFAULT_TIMEOUT = 30
# The helper stops fetching rich link previews after this many seconds per
# call (kLinkPreviewBudgetSeconds in notesctl-private.m); the caller adds it to
# its timeout so a slow site leaves a bare link instead of a killed write.
LINK_PREVIEW_BUDGET_SECONDS = 40
# Helper actions that never change a note. Any other action that is not a dry
# run may have saved before an unreadable or malformed response came back.
READ_ONLY_PRIVATE_ACTIONS = frozenset(
    {"capabilities", "dump_attributes", "get_transcript", "list_paragraphs", "protocol_version"}
)
MAX_INPUT_BYTES = 1_048_576
MAX_REQUEST_BYTES = 8 * 1_048_576
GOLDEN_GATE_MAJOR_VERSION = 27
GOLDEN_GATE_VERSION = "27.0"

_protocol_probe_cache: dict | None = None


class PrivateError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "private_error",
        details: object | None = None,
        response: dict | None = None,
        indeterminate: bool = False,
    ) -> None:
        self.message = message
        self.code = code
        self.details = details
        self.response = dict(response or {})
        self.indeterminate = indeterminate
        rendered = f"{message} [{code}]" if code != "private_error" else message
        super().__init__(rendered)

    def to_json(self) -> dict:
        payload = {
            "status": "error",
            "code": self.code,
            "message": self.message,
        }
        if self.details is not None:
            payload["details"] = self.details
        for key, value in self.response.items():
            if key not in {"status", "code", "message", "details", "indeterminate"}:
                payload[key] = value
        if self.indeterminate:
            payload["indeterminate"] = True
        return payload


class PrivateTimeoutError(PrivateError):
    def __init__(self, timeout: int) -> None:
        super().__init__(
            f"notesctl-private timed out after {timeout}s",
            code="timeout",
            indeterminate=True,
        )


@dataclass
class PrivateResult:
    status: str
    data: dict


def private_path():
    return resolve_binary_path(__file__, "notesctl-private", "NOTESCTL_PRIVATE_PATH")


def private_available() -> bool:
    path = private_path()
    return bool(path and path.is_file() and os.access(path, os.X_OK))


def runtime_os() -> dict:
    """Return the runtime OS identity used by per-feature diagnostics."""
    import platform

    is_macos = sys.platform == "darwin"
    version = platform.mac_ver()[0] if is_macos else platform.release()
    major_version: int | None = None
    if version:
        try:
            major_version = int(version.split(".", 1)[0])
        except ValueError:
            pass
    return {
        "name": "macOS" if is_macos else platform.system(),
        "version": version or None,
        "majorVersion": major_version,
    }


def _installed_executable(path: Path | None) -> bool:
    return bool(path and path.is_file() and os.access(path, os.X_OK))


def _feature_helpers() -> dict[str, bool]:
    from .paper import paperkit_decode_path

    return {
        "notesctl-private": private_available(),
        "notesctl-paperkit-decode": _installed_executable(paperkit_decode_path()),
        "notesctl-paperkit-create": _installed_executable(
            resolve_binary_path(
                __file__,
                "notesctl-paperkit-create",
                "NOTESCTL_PAPERKIT_CREATE_PATH",
            )
        ),
    }


def feature_matrix(
    *,
    core_available: bool,
    runtime: dict | None = None,
    helper_availability: dict[str, bool] | None = None,
    supported_actions: object = None,
    native_capabilities: object = None,
) -> dict[str, dict]:
    """Describe effective OS, helper, action, context, and native-API readiness."""
    runtime = dict(runtime or runtime_os())
    helpers = dict(_feature_helpers() if helper_availability is None else helper_availability)
    is_macos = runtime.get("name") == "macOS"
    major_version = runtime.get("majorVersion")
    action_set = (
        {action for action in supported_actions if isinstance(action, str)}
        if isinstance(supported_actions, (list, tuple, set, frozenset))
        else set()
    )
    native_probes = native_capabilities if isinstance(native_capabilities, dict) else {}

    definitions = {
        "coreDeepWrites": {
            "minimum": None,
            "helpers": ["notesctl-private"],
            "actions": [],
            "needsCore": True,
        },
        "paragraphLinks": {
            "minimum": None,
            "helpers": ["notesctl-private"],
            "actions": [],
            "needsCore": True,
        },
        "paperRasterRead": {
            "minimum": None,
            "helpers": [],
            "actions": [],
            "needsCore": False,
        },
        "nativeTags": {
            "minimum": None,
            "helpers": ["notesctl-private"],
            "actions": ["add_tags", "remove_tags"],
            "nativeProbe": "nativeTags",
            "needsCore": True,
        },
        "smartFolders": {
            "minimum": None,
            "helpers": ["notesctl-private"],
            "actions": ["create_smart_folder", "delete_smart_folder"],
            "nativeProbe": "smartFolders",
            "needsCore": True,
        },
        "sectionLinkChips": {
            "minimum": GOLDEN_GATE_MAJOR_VERSION,
            "helpers": ["notesctl-private"],
            "actions": [],
            "needsCore": True,
        },
        "paperVectorDecode": {
            "minimum": GOLDEN_GATE_MAJOR_VERSION,
            "helpers": ["notesctl-paperkit-decode"],
            "actions": [],
            "needsCore": False,
        },
        "paperSVGAnalysis": {
            "minimum": None,
            "helpers": [],
            "actions": [],
            "needsCore": False,
        },
        "paperAuthoring": {
            "minimum": GOLDEN_GATE_MAJOR_VERSION,
            "helpers": ["notesctl-private", "notesctl-paperkit-create"],
            "actions": ["add_paper"],
            "needsCore": True,
        },
    }
    features: dict[str, dict] = {}
    for name, definition in definitions.items():
        minimum = definition["minimum"]
        os_supported = bool(
            is_macos
            and (
                minimum is None
                or (isinstance(major_version, int) and major_version >= minimum)
            )
        )
        required_helpers = list(definition["helpers"])
        missing_helpers = [
            helper for helper in required_helpers if helpers.get(helper) is not True
        ]
        required_actions = list(definition["actions"])
        missing_actions = [
            action for action in required_actions if action not in action_set
        ]
        native_probe_name = definition.get("nativeProbe")
        native_probe = (
            native_probes.get(native_probe_name) if native_probe_name else None
        )
        native_ready = bool(
            native_probe_name is None
            or (
                isinstance(native_probe, dict)
                and native_probe.get("available") is True
            )
        )
        available = bool(
            os_supported
            and not missing_helpers
            and not missing_actions
            and native_ready
            and (core_available or not definition["needsCore"])
        )
        reason = None
        if not is_macos:
            reason = "unsupported_platform"
        elif minimum is not None and not isinstance(major_version, int):
            reason = "unknown_os_version"
        elif minimum is not None and major_version < minimum:
            reason = "requires_macos_27"
        elif missing_helpers:
            reason = "helper_not_installed"
        elif missing_actions:
            reason = "unsupported_helper_action"
        elif definition["needsCore"] and not core_available:
            reason = "private_context_unavailable"
        elif not native_ready:
            reason = "private_api_unavailable"
        features[name] = {
            "available": available,
            "osSupported": os_supported,
            "minimumMacOSVersion": (
                GOLDEN_GATE_VERSION if minimum == GOLDEN_GATE_MAJOR_VERSION else None
            ),
            "requiredHelpers": required_helpers,
            "missingHelpers": missing_helpers,
            "requiredActions": required_actions,
            "missingActions": missing_actions,
            "reason": reason,
        }
    return features


def unavailable_capabilities(reason: str, *, error: str | None = None) -> dict:
    runtime = runtime_os()
    payload = {
        "available": False,
        "reason": reason,
        "runtimeOS": runtime,
        "features": feature_matrix(core_available=False, runtime=runtime),
    }
    if error is not None:
        payload["error"] = error
    return payload


def validate_protocol_contract(value: object) -> dict:
    """Recompute helper compatibility against this Python caller's contract.

    A Capability Host status response may come from an older embedded Python
    archive. Its ``compatible`` Boolean is therefore evidence about that
    archive, not about the client making the request. Ignore the asserted
    Boolean and validate the version plus complete action vocabulary locally.
    """

    if not isinstance(value, dict):
        return {
            "ok": False,
            "reachable": False,
            "compatible": False,
            "version": None,
            "supportedActions": None,
            "supportedActionsScope": "protocol",
            "error": "private protocol response must be an object",
        }

    reachable = value.get("reachable") is True
    version = value.get("version")
    supported_actions, error = check_handshake(
        version,
        value.get("supportedActions"),
        expected_version=PRIVATE_PROTOCOL_VERSION,
        required_actions=REQUIRED_PRIVATE_ACTIONS,
    )
    if not reachable:
        original_error = value.get("error")
        error = (
            original_error
            if isinstance(original_error, str) and original_error
            else "private helper protocol is unreachable"
        )

    compatible = error is None
    result = {
        "ok": compatible,
        "reachable": reachable,
        "compatible": compatible,
        "version": version,
        "supportedActions": supported_actions,
        "supportedActionsScope": "protocol",
    }
    if error is not None:
        result["error"] = error
    return result


def _helper_environment(passed_fds: tuple[int, ...]) -> dict[str, str]:
    """Build the helper's environment.

    When the CLI reads an alternate database (NOTESCTL_STORE_PATH or
    NOTESCTL_STORE_DIR), the helper gets that same database as its explicit
    copy store. Otherwise a deep write would land in the live Notes library
    while every read came from somewhere else.
    """
    env = {
        **os.environ,
        "NOTESCTL_PRIVATE_CAPABILITY_FDS": ",".join(str(descriptor) for descriptor in passed_fds),
    }
    store = resolve_store_path()
    if not env.get("NOTESCTL_PRIVATE_STORE") and store.absolute() != (DEFAULT_STORE_DIR / "NoteStore.sqlite").absolute():
        env["NOTESCTL_PRIVATE_STORE"] = str(store)
    return env


def private_call_result(payload: dict, timeout: int = DEFAULT_TIMEOUT) -> PrivateResult:
    if not isinstance(payload, dict):
        raise PrivateError(
            "notesctl-private request must be a JSON object",
            code="invalid_request",
        )
    path = private_path()
    if not path or not private_available():
        raise PrivateError(
            "notesctl-private helper is not installed or executable. "
            "Run ./install.sh to reinstall NotesCTL, then retry with --private.",
            code="helper_unavailable",
        )
    from .capability_consumer import rewrite_for_subprocess

    helper_payload, passed_fds = rewrite_for_subprocess(payload)
    try:
        request_json = json.dumps(
            helper_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        for descriptor in passed_fds:
            os.close(descriptor)
        raise PrivateError(
            f"notesctl-private request is not valid JSON: {exc}",
            code="invalid_request",
        ) from exc
    request_bytes = len(request_json.encode("utf-8"))
    if request_bytes > MAX_REQUEST_BYTES:
        for descriptor in passed_fds:
            os.close(descriptor)
        raise PrivateError(
            f"notesctl-private request exceeds the {MAX_REQUEST_BYTES}-byte limit"
        )
    try:
        try:
            proc = run_bundled_native(
                [str(path)],
                expected_target="bin/notesctl-private",
                input=request_json,
                capture_output=True,
                text=True,
                timeout=timeout,
                pass_fds=passed_fds,
                env=_helper_environment(passed_fds),
            )
        finally:
            for descriptor in passed_fds:
                os.close(descriptor)
    except subprocess.TimeoutExpired as exc:
        raise PrivateTimeoutError(timeout) from exc
    except OSError as exc:
        detail = exc.strerror or str(exc)
        raise PrivateError(
            f"could not execute notesctl-private: {detail}",
            code="helper_unavailable",
        ) from exc
    may_have_written = (
        payload.get("action") not in READ_ONLY_PRIVATE_ACTIONS and payload.get("dryRun") is not True
    )
    stdout = (proc.stdout or "").strip()
    if not stdout:
        message = (proc.stderr or "notesctl-private produced no output").strip()
        raise PrivateError(
            message,
            code="invalid_helper_response",
            indeterminate=may_have_written,
            details={"returnCode": proc.returncode},
        )
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise PrivateError(
            f"notesctl-private returned invalid JSON: {stdout[:200]}",
            code="invalid_helper_response",
            indeterminate=may_have_written,
            details={"returnCode": proc.returncode},
        ) from exc
    if not isinstance(data, dict):
        raise PrivateError(
            "notesctl-private returned a JSON value that is not an object",
            code="invalid_helper_response",
            indeterminate=may_have_written,
            details={"returnCode": proc.returncode},
        )
    status = data.get("status")
    if proc.returncode != 0 and status != "error":
        raise PrivateError(
            "notesctl-private returned success JSON with a nonzero exit status",
            code="invalid_helper_response",
            indeterminate=may_have_written,
            details={"returnCode": proc.returncode, "helperStatus": status},
        )
    if status == "error":
        code = data.get("code")
        message = data.get("message")
        indeterminate = data.get("indeterminate", False)
        if (
            proc.returncode == 0
            or not isinstance(code, str)
            or not code
            or not isinstance(message, str)
            or not message
            or not isinstance(indeterminate, bool)
        ):
            raise PrivateError(
                "notesctl-private returned a malformed error response",
                code="invalid_helper_response",
                indeterminate=may_have_written,
                details={"returnCode": proc.returncode},
            )
        raise PrivateError(
            message,
            code=code,
            details=data.get("details"),
            response=data,
            indeterminate=indeterminate,
        )
    if not isinstance(status, str) or status not in PRIVATE_SUCCESS_STATUSES:
        raise PrivateError(
            "notesctl-private returned an unrecognized success status",
            code="invalid_helper_response",
            indeterminate=may_have_written,
            details={"returnCode": proc.returncode, "helperStatus": status},
        )
    return PrivateResult(status=status, data=data)


def probe_protocol_version(timeout: int = 5) -> dict:
    global _protocol_probe_cache
    if _protocol_probe_cache is not None:
        return _protocol_probe_cache
    try:
        res = private_call_result({"action": "protocol_version"}, timeout=timeout)
    except PrivateError as exc:
        result = validate_protocol_contract({"reachable": False, "error": str(exc)})
    else:
        result = validate_protocol_contract(
            {
                "reachable": True,
                "version": res.data.get("protocolVersion"),
                "supportedActions": res.data.get("supportedActions"),
            }
        )
        if res.status != "ok":
            result.update(ok=False, compatible=False)
            result["error"] = "protocol_version must return status 'ok'"
    _protocol_probe_cache = result
    return result


def reset_probe_cache() -> None:
    global _protocol_probe_cache
    _protocol_probe_cache = None


def require_private(enabled: bool) -> None:
    """Raise unless deep writes are allowed and the helper handshake matches."""
    if not enabled:
        raise PrivateError(
            "This operation needs the private NotesShared write path. Re-run with --private "
            "to enable it (writes go through the audited notesctl-private helper)."
        )
    # All deep writes route through the compiled helper's Core Data context, so
    # the protocol handshake always applies. Python never replaces note bodies.
    if not private_available():
        raise PrivateError(
            "notesctl-private helper is not installed or executable. "
            "Run ./install.sh to reinstall NotesCTL."
        )
    probe = probe_protocol_version()
    if not probe.get("reachable"):
        raise PrivateError(
            f"notesctl-private protocol handshake failed: {probe.get('error', 'no version')}"
        )
    if not probe.get("compatible"):
        raise PrivateError(
            "notesctl-private protocol is incompatible: "
            f"{probe.get('error', 'unsupported helper contract')}. "
            "Reinstall with ./install.sh."
        )


def capabilities(timeout: int = 10) -> dict:
    """Honest probe of whether deep writes are possible in this process context."""
    if not private_available():
        return unavailable_capabilities("helper_not_installed")
    probe = probe_protocol_version(timeout=min(timeout, 5))
    if not probe.get("compatible"):
        return unavailable_capabilities(
            "protocol_incompatible",
            error=probe.get("error", "private helper protocol is incompatible"),
        )
    try:
        res = private_call_result({"action": "capabilities"}, timeout=timeout)
    except PrivateError as exc:
        return unavailable_capabilities(str(exc))
    payload = dict(res.data)
    if not isinstance(payload.get("frameworkLoaded"), bool) or not isinstance(
        payload.get("contextInitialized"), bool
    ):
        return unavailable_capabilities("invalid_capabilities_response")
    payload["available"] = payload["contextInitialized"]
    payload["runtimeOS"] = runtime_os()
    payload["features"] = feature_matrix(
        core_available=payload["available"],
        runtime=payload["runtimeOS"],
        supported_actions=probe.get("supportedActions"),
        native_capabilities=payload,
    )
    return payload

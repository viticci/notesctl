import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path

from . import (
    bridge,
    link_setup,
    preferences,
    private,
    read_broker,
    resilient_links,
    services,
    url_handler,
)
from .permissions import full_disk_access_steps, permissions_path
from .runtime import current_runner, notes_app_path, private_folders, resolve_binary_path, resolve_store_path
from .store import NotesStore

PRIVATE_FRAMEWORK_NAMES = ("NotesSupport", "NotesShared", "NotesEditor", "NotesHTML")
WRITE_ACTION_VERBS = (
    "add",
    "append",
    "apply",
    "change",
    "create",
    "delete",
    "insert",
    "move",
    "pin",
    "remove",
    "rename",
    "replace",
    "set",
    "start",
    "update",
)
BUILD_REPORT_FILENAME = ".notesctl-build-report.json"
BUILD_REPORT_LIMIT = 64 * 1024
PAPERKIT_HELPER_REASONS = frozenset(
    {
        "compile_failed",
        "no_compatible_toolchain",
        "runtime_self_test_failed",
        "source_missing",
        "swiftc_not_found",
        "toolchain_probe_failed",
    }
)


def _command_status(command: list[str], timeout: int = 4) -> dict:
    if not shutil.which(command[0]):
        return {"ok": False, "error": f"{command[0]} not found"}
    try:
        proc = subprocess.run(command, text=True, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {timeout}s"}
    return {
        "ok": proc.returncode == 0,
        "exitCode": proc.returncode,
        "stdout": proc.stdout.strip()[:500],
        "stderr": proc.stderr.strip()[:500],
    }


def _load_metadata_payload(path: Path) -> dict:
    raw = path.read_bytes()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = plistlib.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("metadata payload is not an object")
    return payload


def _load_json_file(path: Path) -> dict | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _optional_bounded_string(value: object, *, limit: int = 4096) -> bool:
    return value is None or (
        isinstance(value, str)
        and len(value) <= limit
        and "\0" not in value
        and "\r" not in value
        and "\n" not in value
    )


def _valid_paperkit_toolchain_details(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "developerDir",
        "xcodeVersion",
        "sdkVersion",
        "sdkPath",
        "compiler",
        "apiProbe",
    }:
        return False
    compiler = value["compiler"]
    probe = value["apiProbe"]
    return bool(
        _optional_bounded_string(value["developerDir"])
        and _optional_bounded_string(value["xcodeVersion"], limit=256)
        and _optional_bounded_string(value["sdkVersion"], limit=256)
        and _optional_bounded_string(value["sdkPath"])
        and isinstance(compiler, list)
        and 1 <= len(compiler) <= 8
        and all(
            isinstance(argument, str)
            and 0 < len(argument) <= 4096
            and "\0" not in argument
            and "\r" not in argument
            and "\n" not in argument
            for argument in compiler
        )
        and isinstance(probe, dict)
        and set(probe) == {"status", "reason", "exitCode"}
        and probe["status"] in {"passed", "failed"}
        and probe["reason"] in {None, "required_paperkit_api_unavailable"}
        and type(probe["exitCode"]) is int
    )


def _valid_paperkit_toolchain(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "schemaVersion",
        "requiredAPIs",
        "selection",
        "reason",
        "active",
        "selected",
    }:
        return False
    selection = value["selection"]
    active = value["active"]
    selected = value["selected"]
    if selection not in {"active", "alternate", "none"}:
        return False
    if active is not None and not _valid_paperkit_toolchain_details(active):
        return False
    if selected is not None and not _valid_paperkit_toolchain_details(selected):
        return False
    if (
        value["schemaVersion"] != 1
        or value["requiredAPIs"]
        != ["ShapeMarkup", "Markup", "PaperMarkup.subelements"]
    ):
        return False
    if selection == "none":
        reason = value["reason"]
        if reason not in {
            "no_compatible_toolchain",
            "swiftc_not_found",
            "toolchain_probe_failed",
        } or selected is not None:
            return False
        if reason == "no_compatible_toolchain":
            return bool(active and active["apiProbe"]["status"] == "failed")
        return active is None
    if value["reason"] is not None or selected is None:
        return False
    if selected["apiProbe"]["status"] != "passed":
        return False
    if selection == "active":
        return active is not None and selected == active
    return bool(active and active["apiProbe"]["status"] == "failed")


def _valid_paperkit_helper_build(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != {
        "status",
        "reason",
        "toolchain",
        "selfTest",
    }:
        return False
    self_test = value["selfTest"]
    if not isinstance(self_test, dict) or set(self_test) != {"status", "reason"}:
        return False
    if (
        value["status"] not in {"built", "omitted"}
        or value["reason"] not in {None, *PAPERKIT_HELPER_REASONS}
        or value["toolchain"] not in {"active", "alternate", "none"}
    ):
        return False
    if value["status"] == "built":
        return bool(
            value["reason"] is None
            and (
                self_test == {"status": "passed", "reason": None}
                or self_test
                == {"status": "skipped", "reason": "requires_macos_27_runtime"}
            )
        )
    if value["reason"] == "runtime_self_test_failed":
        return self_test == {
            "status": "failed",
            "reason": "runtime_self_test_failed",
        }
    return self_test == {"status": "skipped", "reason": "helper_not_built"}


def _load_build_report(path: Path | None = None) -> dict | None:
    reports = [folder / BUILD_REPORT_FILENAME for folder in private_folders()]
    report_path = path or next((report for report in reports if report.is_file()), reports[-1])
    try:
        if report_path.stat().st_size > BUILD_REPORT_LIMIT:
            return None
        payload = json.loads(report_path.read_text(encoding="utf-8"))
    except (
        FileNotFoundError,
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        RecursionError,
    ):
        return None
    if not isinstance(payload, dict) or set(payload) != {"schemaVersion", "paperkit"}:
        return None
    paperkit = payload["paperkit"]
    if (
        payload["schemaVersion"] != 1
        or not isinstance(paperkit, dict)
        or set(paperkit) != {"toolchain", "helpers"}
        or not _valid_paperkit_toolchain(paperkit["toolchain"])
    ):
        return None
    helpers = paperkit["helpers"]
    if (
        not isinstance(helpers, dict)
        or set(helpers) != {"decode", "create"}
        or not all(_valid_paperkit_helper_build(value) for value in helpers.values())
    ):
        return None
    return payload


def _paperkit_build_hint(label: str, build: dict) -> str:
    reason = build.get("reason")
    if reason == "no_compatible_toolchain":
        return (
            f"Install Xcode 27 or newer with the macOS 27 SDK, then run "
            f"./install.sh --from-source to compile {label}."
        )
    if reason == "compile_failed":
        return (
            f"The selected toolchain exposes the required PaperKit APIs, but {label} "
            "did not compile. Rerun ./install.sh --from-source and inspect its compiler error."
        )
    if reason == "runtime_self_test_failed":
        return (
            f"{label} compiled but could not load on this macOS runtime. Update macOS "
            "or Xcode, then run ./install.sh --from-source again."
        )
    if reason == "toolchain_probe_failed":
        return f"The PaperKit toolchain probe failed. Rerun ./install.sh --from-source to compile {label}."
    if reason == "source_missing":
        return f"The NotesCTL source distribution is incomplete; restore {label} and rerun ./install.sh --from-source."
    if reason == "swiftc_not_found":
        return f"Install Xcode command-line tools, then run ./install.sh --from-source to compile {label}."
    return f"Run ./install.sh --from-source to compile {label}."


def _localized_key(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return None
    key = value.get("key")
    return key if isinstance(key, str) else None


def _is_write_action(action_key: object, title: str, type_name: object) -> bool:
    values = (str(action_key).casefold(), title.casefold(), str(type_name or "").casefold())
    return any(value.startswith(WRITE_ACTION_VERBS) for value in values)


def app_intents_metadata() -> dict:
    metadata_dir = notes_app_path() / "Contents/Resources/Metadata.appintents"
    path = metadata_dir / "extract.actionsdata"
    version = _load_json_file(metadata_dir / "version.json")
    if not path.exists():
        return {"path": str(path), "exists": False, "version": version, "actionCount": 0, "actions": [], "writeActionCandidates": []}
    try:
        payload = _load_metadata_payload(path)
    except Exception:
        # plistlib raises ExpatError and others for a damaged file; doctor
        # reports the metadata as unreadable instead of crashing.
        return {"path": str(path), "exists": True, "version": version, "actionCount": 0, "actions": [], "writeActionCandidates": []}
    names = []
    write_candidates = []
    actions = payload.get("actions", {})
    if not isinstance(actions, dict):
        actions = {}
    for action_key, value in actions.items():
        if not isinstance(value, dict):
            continue
        title = _localized_key(value.get("title")) or str(action_key)
        names.append(title)
        if _is_write_action(action_key, title, value.get("fullyQualifiedTypeName")):
            write_candidates.append(
                {
                    "key": action_key,
                    "title": title,
                    "identifier": value.get("identifier"),
                    "type": value.get("fullyQualifiedTypeName"),
                }
            )
    return {
        "path": str(path),
        "exists": True,
        "version": version,
        "actionCount": len(actions),
        "actions": sorted(names),
        "writeActionCandidates": sorted(write_candidates, key=lambda item: item["title"]),
    }


def private_frameworks_metadata() -> dict:
    frameworks = {
        name: Path(f"/System/Library/PrivateFrameworks/{name}.framework").exists()
        for name in PRIVATE_FRAMEWORK_NAMES
    }
    return {
        "available": all(frameworks.values()),
        "frameworks": frameworks,
        "backsDeepWrites": True,
        "guidance": "NotesShared backs the notesctl-private deep-write path (used behind --private). Public writes use notesctl-bridge / Notes automation.",
    }


def _helper_status(path, label: str, *, executable: bool = True) -> dict:
    if not path:
        return {"installed": False, "path": None, "hint": f"Run ./install.sh to reinstall {label}."}
    path = Path(path)
    installed = path.is_file() and (not executable or os.access(path, os.X_OK))
    return {
        "installed": installed,
        "path": str(path),
        "hint": None if installed else f"Run ./install.sh to reinstall {label}.",
    }


def _private_companion_path(
    name: str,
    env_name: str,
) -> Path | None:
    """Mirror the companion lookup used by notesctl-private."""
    override = os.environ.get(env_name)
    if override:
        return Path(override).expanduser()

    private_path = private.private_path()
    *configured, default = private_folders()
    candidates = [folder / name for folder in configured]
    if private_path:
        candidates.append(Path(private_path).parent / name)
    candidates.append(default / name)
    return next((path for path in candidates if path.is_file()), None)


def _effective_store_status(status, read_broker_info: dict) -> dict:
    direct_store = status.to_json()
    broker_store = read_broker_info.get("store")
    using_read_broker = bool(
        not status.schema_ok
        and read_broker_info.get("ready") is True
        and isinstance(broker_store, dict)
        and broker_store.get("schemaOk") is True
    )
    effective_store = dict(broker_store) if using_read_broker else direct_store
    effective_store["directReadable"] = bool(
        getattr(status, "readable", direct_store.get("readable", False))
    )
    effective_store["viaCapabilityHost"] = using_read_broker
    return effective_store


def full_disk_access_hint() -> str:
    """Shown when the running host can't read the Notes store."""
    return (
        f"The Capability Host can't read your notes. {full_disk_access_steps()} If it's "
        "already on, turn it off and on again (after an update the switch can show on "
        "although macOS no longer applies it), or remove it with the minus button and "
        "add it again. Then run 'notesctl permissions restart-host'."
    )


def _capability_host_report(read_broker_info: dict) -> dict:
    """Combine broker readiness with the exact permission-bearing app identity."""

    report = {
        **read_broker_info,
        **url_handler.capability_host_status(),
    }
    permissions = read_broker_info.get("permissions")
    if (
        isinstance(permissions, dict)
        and permissions.get("fullDiskAccess") != "authorized"
    ):
        report["hint"] = full_disk_access_hint()
    return report


def _runtime_feature_report(
    *,
    private_caps: dict,
    private_ready: bool,
    private_protocol_compatible: bool,
    paperkit_decode_installed: bool,
    paperkit_create_installed: bool,
    supported_actions: object = None,
) -> tuple[dict, dict]:
    runtime_os = (
        dict(private_caps["runtimeOS"])
        if isinstance(private_caps.get("runtimeOS"), dict)
        else private.runtime_os()
    )
    hosted_features = private_caps.get("features")
    expected_features = {
        "coreDeepWrites",
        "paragraphLinks",
        "paperRasterRead",
        "paperSVGAnalysis",
        "nativeTags",
        "smartFolders",
        "sectionLinkChips",
        "paperVectorDecode",
        "paperAuthoring",
    }
    action_set = (
        {action for action in supported_actions if isinstance(action, str)}
        if isinstance(supported_actions, (list, tuple, set, frozenset))
        else set()
    )
    native_probe_ready = all(
        isinstance(private_caps.get(name), dict)
        and private_caps[name].get("available") is True
        for name in ("nativeTags", "smartFolders")
    )
    if (
        isinstance(hosted_features, dict)
        and set(hosted_features) == expected_features
        and {"add_tags", "remove_tags", "create_smart_folder"} <= action_set
        and native_probe_ready
    ):
        return runtime_os, dict(hosted_features)
    return runtime_os, private.feature_matrix(
        core_available=private_ready,
        runtime=runtime_os,
        helper_availability={
            "notesctl-private": private_protocol_compatible,
            "notesctl-paperkit-decode": paperkit_decode_installed,
            "notesctl-paperkit-create": paperkit_create_installed,
        },
        supported_actions=supported_actions,
        native_capabilities=private_caps,
    )


def _host_summary(host: dict) -> dict:
    raw = host.get("permissions")
    raw = raw if isinstance(raw, dict) else {}

    # A stopped Notes.app or an unreachable host cannot confirm a grant.
    def granted(key: str) -> bool | None:
        value = raw.get(key)
        if value in ("authorized", "denied", "restricted", "notDetermined"):
            return value == "authorized"
        return None

    permissions = {
        key: granted(key) for key in ("fullDiskAccess", "automation", "speechRecognition")
    }
    summary = {
        "ready": host["ready"],
        "fullReady": host["fullReady"],
        "permissions": permissions,
    }
    if permissions["fullDiskAccess"] and raw.get("fullDiskAccessScope"):
        summary["fullDiskAccessScope"] = raw["fullDiskAccessScope"]
    if host["fullReady"]:
        return summary
    if not host["available"]:
        if not host["installed"]:
            hint = "Install NotesCTL to set up the Capability Host."
        elif host.get("errorCode") == "read_broker_protocol_mismatch":
            hint = f"{host['error']}. Rerun ./install.sh from the NotesCTL folder."
        elif host.get("errorCode") == "broker_busy":
            hint = f"{host['error']}. Try again when current commands finish."
        elif host.get("error"):
            hint = f"{host['error']}. Run notesctl doctor --verbose --json for details."
        else:
            hint = "Run notesctl permissions restart-host."
    elif permissions["fullDiskAccess"] is False:
        hint = (
            f"{full_disk_access_steps()} If it's already on, turn it off and on. "
            "Then run notesctl permissions restart-host."
        )
    elif not host["ready"]:
        hint = "Run notesctl doctor --verbose --json to check the Notes store."
    elif raw.get("automation") == "targetNotRunning":
        hint = "Open Notes and run notesctl doctor again to check Automation."
    elif permissions["automation"] is False:
        hint = "Run notesctl onboard to grant Notes Automation."
    elif not read_broker.write_helpers_ready(host):
        hint = "Write helpers aren't ready. Run notesctl doctor --verbose --json."
    elif permissions["speechRecognition"] is False:
        hint = "For transcription, grant Speech Recognition with notesctl onboard."
    else:
        hint = "Run notesctl doctor --verbose --json to check helpers and permissions."
    summary["hint"] = hint
    return summary


def run_doctor(*, verbose: bool = True) -> dict:
    store = NotesStore(resolve_store_path())
    status = store.status()
    read_broker_info = read_broker.status()
    capability_host_info = _capability_host_report(read_broker_info)
    effective_store = _effective_store_status(status, read_broker_info)
    schema_status = "ok" if effective_store.get("schemaOk") is True else "error"
    if not verbose:
        return {"status": schema_status, "capabilityHost": _host_summary(capability_host_info)}

    # The broker error code selects the short hint. Keep the full report unchanged.
    capability_host_info.pop("errorCode", None)
    private_framework_report = private_frameworks_metadata()
    build_report = _load_build_report()
    paperkit_build = build_report["paperkit"] if build_report is not None else None

    bridge_info = _helper_status(bridge.bridge_path(), "notesctl-bridge")
    private_info = _helper_status(private.private_path(), "notesctl-private")
    permissions_info = _helper_status(permissions_path(), "notesctl-permissions")
    transcribe_info = _helper_status(
        resolve_binary_path(__file__, "notesctl-transcribe", "NOTESCTL_TRANSCRIBE_PATH"), "notesctl-transcribe"
    )
    pencilkit_info = _helper_status(
        resolve_binary_path(__file__, "notesctl-pencilkit", "NOTESCTL_PENCILKIT_PATH"), "notesctl-pencilkit"
    )
    paper_info = _helper_status(
        resolve_binary_path(__file__, "notesctl-paper", "NOTESCTL_PAPER_PATH"), "notesctl-paper"
    )
    paperkit_decode_info = _helper_status(
        resolve_binary_path(__file__, "notesctl-paperkit-decode", "NOTESCTL_PAPERKIT_DECODE_PATH"),
        "notesctl-paperkit-decode",
    )
    paperkit_create_info = _helper_status(
        _private_companion_path("notesctl-paperkit-create", "NOTESCTL_PAPERKIT_CREATE_PATH"),
        "notesctl-paperkit-create",
    )
    if paperkit_build is not None:
        decode_build = paperkit_build["helpers"]["decode"]
        create_build = paperkit_build["helpers"]["create"]
        paperkit_decode_info["build"] = decode_build
        paperkit_create_info["build"] = create_build
        if not paperkit_decode_info["installed"]:
            paperkit_decode_info["hint"] = _paperkit_build_hint(
                "notesctl-paperkit-decode", decode_build
            )
        if not paperkit_create_info["installed"]:
            paperkit_create_info["hint"] = _paperkit_build_hint(
                "notesctl-paperkit-create", create_build
            )

    bridge_probe = (
        bridge.probe_protocol_version()
        if bridge_info["installed"]
        else {
            "ok": False,
            "reachable": False,
            "compatible": False,
            "version": None,
            "supportedActions": None,
            "error": "helper_not_installed",
        }
    )
    bridge_info["protocol"] = {
        "ok": bool(bridge_probe.get("compatible")),
        "reachable": bool(bridge_probe.get("reachable")),
        "compatible": bool(bridge_probe.get("compatible")),
        "version": bridge_probe.get("version"),
        "expected": bridge.BRIDGE_PROTOCOL_VERSION,
        "supportedActions": bridge_probe.get("supportedActions"),
        "supportedActionsScope": "protocol",
    }
    if bridge_probe.get("error"):
        bridge_info["protocol"]["error"] = bridge_probe["error"]
    bridge_info["ready"] = bool(bridge_probe.get("compatible"))

    host_private_probe = read_broker_info.get("privateProtocol")
    host_private_caps = read_broker_info.get("privateCapabilities")
    using_capability_host = bool(
        read_broker_info.get("ready")
        and isinstance(host_private_probe, dict)
        and isinstance(host_private_caps, dict)
    )
    if using_capability_host:
        private_probe = private.validate_protocol_contract(host_private_probe)
        if private_probe.get("compatible"):
            private_caps = host_private_caps
        else:
            private_caps = private.unavailable_capabilities(
                "protocol_incompatible",
                error=private_probe.get(
                    "error", "private helper protocol is incompatible"
                ),
            )
    elif private_info["installed"]:
        private_probe = private.probe_protocol_version()
        private_caps = private.capabilities()
    else:
        private_probe = {
            "ok": False,
            "reachable": False,
            "compatible": False,
            "version": None,
            "supportedActions": None,
            "error": "helper_not_installed",
        }
        private_caps = {"available": False, "reason": "helper_not_installed"}
    if using_capability_host:
        capability_host_info["privateProtocol"] = private_probe
        capability_host_info["privateCapabilities"] = private_caps
        if not private_probe.get("compatible"):
            capability_host_info["fullReady"] = False
    private_info["protocol"] = {
        "ok": bool(private_probe.get("compatible")),
        "reachable": bool(private_probe.get("reachable")),
        "compatible": bool(private_probe.get("compatible")),
        "version": private_probe.get("version"),
        "expected": private.PRIVATE_PROTOCOL_VERSION,
        "supportedActions": private_probe.get("supportedActions"),
        "supportedActionsScope": "protocol",
    }
    if private_probe.get("error"):
        private_info["protocol"]["error"] = private_probe["error"]
    private_info["viaCapabilityHost"] = using_capability_host
    private_info["ready"] = bool(
        private_probe.get("compatible") and private_caps.get("available")
    )
    runtime_os, features = _runtime_feature_report(
        private_caps=private_caps,
        private_ready=private_info["ready"],
        private_protocol_compatible=bool(private_probe.get("compatible")),
        paperkit_decode_installed=paperkit_decode_info["installed"],
        paperkit_create_installed=paperkit_create_info["installed"],
        supported_actions=private_probe.get("supportedActions"),
    )
    link_service_info = url_handler.status()
    resilient_links_info = resilient_links.status()
    resilient_links_info["setupApp"] = _helper_status(
        link_setup.helper_path(), "NotesCTL Resilient Links.app"
    )

    return {
        "status": schema_status,
        "runner": current_runner(),
        "notesApp": {
            "path": str(notes_app_path()),
            "exists": notes_app_path().exists(),
        },
        "store": effective_store,
        "capabilityHost": capability_host_info,
        "helpers": {
            "bridge": bridge_info,
            "private": private_info,
            "permissions": permissions_info,
            "transcribe": transcribe_info,
            "pencilkit": pencilkit_info,
            "paper": paper_info,
            "paperkitDecode": paperkit_decode_info,
            "paperkitCreate": paperkit_create_info,
        },
        "helperBuild": paperkit_build,
        "runtimeOS": runtime_os,
        "features": features,
        "privateCapabilities": private_caps,
        "linkService": link_service_info,
        "urlHandler": link_service_info,
        "resilientLinks": resilient_links_info,
        "preferences": preferences.read(),
        "templateEditorService": services.editor_status(),
        "tools": {
            "osascript": _command_status(["osascript", "-e", "return \"ok\""]),
            "open": {"ok": shutil.which("open") is not None},
            "shortcuts": {"ok": shutil.which("shortcuts") is not None},
            "swiftc": {"ok": shutil.which("swiftc") is not None},
            "clang": {"ok": shutil.which("clang") is not None},
        },
        "privateFrameworks": private_framework_report["frameworks"],
        "privateFrameworkReport": private_framework_report,
        "appIntents": app_intents_metadata(),
        "guidance": [
            "The signed NotesCTL Capability Host gives every same-user local agent the complete protected CLI without granting permissions to each agent runtime.",
            "Grant Full Disk Access, Apple Notes Automation, and Speech Recognition once to NotesCTL Capability Host.app through 'notesctl onboard'.",
            "NotesCTL Link Service.app is unprivileged; it owns notesctl:// and the resolver but does not need direct Notes access.",
            "Deep writes (pinning, sub-folders, tables, private variants) run notesctl-private inside the signed capability host.",
            "Set NOTESCTL_CAPABILITY_HOST=direct only for an intentional direct-process test; custom store paths always bypass the live host.",
            "NotesCTL never writes directly to NoteStore.sqlite.",
        ],
    }

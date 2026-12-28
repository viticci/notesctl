import json
from pathlib import Path

import pytest

from notesctl import doctor


def test_broken_write_helper_takes_priority_over_optional_speech():
    host = {
        "available": True,
        "ready": True,
        "fullReady": False,
        "permissions": {
            "fullDiskAccess": "authorized",
            "automation": "authorized",
            "speechRecognition": "denied",
        },
        "privateProtocol": {"compatible": True},
        "privateCapabilities": {"available": False},
        "bridgeProtocol": {"compatible": True},
    }
    hint = doctor._host_summary(host)["hint"]
    assert "Write helpers" in hint and "--verbose" in hint
    host["privateCapabilities"]["available"] = True
    assert "Speech Recognition" in doctor._host_summary(host)["hint"]
    host["bridgeProtocol"]["compatible"] = False
    assert doctor._host_summary(host)["hint"] == hint


@pytest.mark.parametrize(("code", "reason", "action"), [
    ("broker_busy", "Capability Host is busy", "try again"),
    ("read_broker_protocol_mismatch", "Capability Host protocol does not match this CLI", "./install.sh"),
])
def test_host_error_hint_preserves_reason_and_avoids_restart(monkeypatch, code, reason, action):
    def reject(*, timeout):
        raise doctor.read_broker.ReadBrokerError(reason, code=code)

    monkeypatch.setattr(doctor.read_broker, "_socket_metadata", lambda path: {"secure": True})
    monkeypatch.setattr(doctor.read_broker, "_launch_agent_status", lambda: {})
    monkeypatch.setattr(doctor.read_broker, "_host_status_response", reject)
    hint = doctor._host_summary({**doctor.read_broker.status(), "installed": True})["hint"]
    assert reason in hint
    assert action in hint.lower()
    assert "restart-host" not in hint


def _paperkit_build_report(
    *, decode_status: str = "built", decode_reason: str | None = None
) -> dict:
    toolchain = {
        "schemaVersion": 1,
        "requiredAPIs": ["ShapeMarkup", "Markup", "PaperMarkup.subelements"],
        "selection": "active",
        "reason": None,
        "active": {
            "developerDir": "/Applications/Xcode.app/Contents/Developer",
            "xcodeVersion": "Xcode 27.0",
            "sdkVersion": "27.0",
            "sdkPath": "/Applications/Xcode.app/SDKs/MacOSX27.sdk",
            "compiler": ["/usr/bin/swiftc"],
            "apiProbe": {"status": "passed", "reason": None, "exitCode": 0},
        },
        "selected": {
            "developerDir": "/Applications/Xcode.app/Contents/Developer",
            "xcodeVersion": "Xcode 27.0",
            "sdkVersion": "27.0",
            "sdkPath": "/Applications/Xcode.app/SDKs/MacOSX27.sdk",
            "compiler": ["/usr/bin/swiftc"],
            "apiProbe": {"status": "passed", "reason": None, "exitCode": 0},
        },
    }
    decode_self_test = (
        {"status": "passed", "reason": None}
        if decode_status == "built"
        else {"status": "skipped", "reason": "helper_not_built"}
    )
    return {
        "schemaVersion": 1,
        "paperkit": {
            "toolchain": toolchain,
            "helpers": {
                "decode": {
                    "status": decode_status,
                    "reason": decode_reason,
                    "toolchain": "active",
                    "selfTest": decode_self_test,
                },
                "create": {
                    "status": "built",
                    "reason": None,
                    "toolchain": "active",
                    "selfTest": {"status": "passed", "reason": None},
                },
            },
        },
    }


class _StoreStatus:
    schema_ok = True

    def to_json(self):
        return {
            "path": "/tmp/NoteStore.sqlite",
            "readable": True,
            "schemaOk": True,
        }


class _Store:
    def __init__(self, _path):
        pass

    def status(self):
        return _StoreStatus()


class _BlockedStoreStatus:
    schema_ok = False
    readable = False

    def to_json(self):
        return {
            "path": "/tmp/NoteStore.sqlite",
            "readable": False,
            "schemaOk": False,
        }


def test_doctor_uses_broker_store_without_claiming_direct_access():
    effective = doctor._effective_store_status(
        _BlockedStoreStatus(),
        {
            "ready": True,
            "store": {
                "path": "/tmp/NoteStore.sqlite",
                "readable": True,
                "schemaOk": True,
            },
        },
    )

    assert effective == {
        "path": "/tmp/NoteStore.sqlite",
        "readable": True,
        "schemaOk": True,
        "directReadable": False,
        "viaCapabilityHost": True,
    }


def test_doctor_keeps_direct_failure_when_broker_is_not_ready():
    effective = doctor._effective_store_status(
        _BlockedStoreStatus(),
        {"ready": False, "store": None},
    )

    assert effective["readable"] is False
    assert effective["schemaOk"] is False
    assert effective["directReadable"] is False
    assert "viaReadBroker" not in effective
    assert effective["viaCapabilityHost"] is False


def _executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    ("protocol_probe", "expected_ready"),
    [
        (
            {
                "ok": True,
                "reachable": True,
                "compatible": True,
                "version": doctor.private.PRIVATE_PROTOCOL_VERSION,
                "supportedActions": sorted(doctor.private.REQUIRED_PRIVATE_ACTIONS),
            },
            True,
        ),
        (
            {
                "ok": False,
                "reachable": True,
                "compatible": False,
                "version": doctor.private.PRIVATE_PROTOCOL_VERSION - 1,
                "supportedActions": ["capabilities", "protocol_version"],
                "error": "protocol mismatch",
            },
            False,
        ),
        (
            {
                "ok": True,
                "reachable": True,
                "compatible": True,
                "version": doctor.private.PRIVATE_PROTOCOL_VERSION - 1,
                "supportedActions": sorted(
                    doctor.private.REQUIRED_PRIVATE_ACTIONS
                ),
            },
            False,
        ),
    ],
)
def test_doctor_reports_every_helper_used_by_current_features(
    tmp_path, monkeypatch, protocol_probe, expected_ready
):
    binaries = {
        name: _executable(tmp_path / name)
        for name in (
            "notesctl-bridge",
            "notesctl-private",
            "notesctl-permissions",
            "notesctl-transcribe",
            "notesctl-pencilkit",
            "notesctl-paper",
            "notesctl-paperkit-decode",
            "notesctl-paperkit-create",
        )
    }
    monkeypatch.setattr(doctor, "NotesStore", _Store)
    monkeypatch.setattr(doctor, "resolve_store_path", lambda: Path("/tmp/NoteStore.sqlite"))
    monkeypatch.setattr(doctor.bridge, "bridge_path", lambda: binaries["notesctl-bridge"])
    monkeypatch.setattr(doctor.private, "private_path", lambda: binaries["notesctl-private"])
    monkeypatch.setattr(doctor, "permissions_path", lambda: binaries["notesctl-permissions"])
    monkeypatch.setattr(
        doctor,
        "resolve_binary_path",
        lambda _caller, name, _env: binaries[name],
    )
    monkeypatch.setenv("NOTESCTL_PAPERKIT_CREATE_PATH", str(binaries["notesctl-paperkit-create"]))
    monkeypatch.setattr(
        doctor.private, "probe_protocol_version", lambda: protocol_probe
    )
    bridge_probe = {
        "ok": True,
        "reachable": True,
        "compatible": True,
        "version": doctor.bridge.BRIDGE_PROTOCOL_VERSION,
        "supportedActions": sorted(doctor.bridge.REQUIRED_BRIDGE_ACTIONS),
    }
    monkeypatch.setattr(
        doctor.bridge, "probe_protocol_version", lambda: bridge_probe
    )
    monkeypatch.setattr(doctor.private, "capabilities", lambda: {"available": True})
    monkeypatch.setattr(
        doctor,
        "private_frameworks_metadata",
        lambda: {"frameworks": {}, "available": True},
    )
    monkeypatch.setattr(doctor, "app_intents_metadata", lambda: {})
    monkeypatch.setattr(doctor, "_command_status", lambda *_args, **_kwargs: {"ok": True})
    monkeypatch.setattr(
        doctor.url_handler,
        "status",
        lambda: {
            "available": True,
            "appPath": "/tmp/NotesCTL Link Service.app",
            "bundleIdentifier": "net.macstories.notesctl.link-service",
            "unprivileged": True,
        },
    )
    monkeypatch.setattr(
        doctor.url_handler,
        "capability_host_status",
        lambda: {
            "appPath": "/tmp/NotesCTL Capability Host.app",
            "bundleIdentifier": "net.macstories.notesctl.url-handler",
            "identityReady": True,
        },
    )
    monkeypatch.setattr(
        doctor.read_broker,
        "status",
        lambda: {
            "available": True,
            "ready": True,
            "fullReady": True,
            "permissions": {
                "fullDiskAccess": "authorized",
                "automation": "authorized",
                "speechRecognition": "authorized",
            },
            "store": _StoreStatus().to_json(),
            "privateProtocol": protocol_probe,
            "privateCapabilities": {
                "available": True,
                "frameworkLoaded": True,
                "contextInitialized": True,
            },
        },
    )
    monkeypatch.setattr(doctor.resilient_links, "status", lambda: {"available": False})
    monkeypatch.setattr(doctor.link_setup, "helper_path", lambda: binaries["notesctl-permissions"])
    build_report = _paperkit_build_report()
    monkeypatch.setattr(doctor, "_load_build_report", lambda: build_report)

    report = doctor.run_doctor()

    assert report["capabilityHost"]["appPath"] == "/tmp/NotesCTL Capability Host.app"
    assert "readBroker" not in report
    assert report["capabilityHost"]["fullReady"] is expected_ready
    assert report["capabilityHost"]["permissions"]["fullDiskAccess"] == "authorized"
    assert report["linkService"] == report["urlHandler"]
    assert report["linkService"]["appPath"] == "/tmp/NotesCTL Link Service.app"
    assert report["linkService"]["unprivileged"] is True
    assert "permissions" not in report["linkService"]

    assert set(report["helpers"]) == {
        "bridge",
        "private",
        "permissions",
        "transcribe",
        "pencilkit",
        "paper",
        "paperkitDecode",
        "paperkitCreate",
    }
    assert all(helper["installed"] for helper in report["helpers"].values())
    assert report["helperBuild"] == build_report["paperkit"]
    assert report["helpers"]["paperkitDecode"]["build"] == build_report["paperkit"][
        "helpers"
    ]["decode"]
    assert report["helpers"]["paperkitCreate"]["build"] == build_report["paperkit"][
        "helpers"
    ]["create"]
    assert report["resilientLinks"]["setupApp"]["installed"] is True
    bridge_report = report["helpers"]["bridge"]
    assert bridge_report["ready"] is True
    assert bridge_report["protocol"] == {
        "ok": True,
        "reachable": True,
        "compatible": True,
        "version": doctor.bridge.BRIDGE_PROTOCOL_VERSION,
        "expected": doctor.bridge.BRIDGE_PROTOCOL_VERSION,
        "supportedActions": bridge_probe["supportedActions"],
        "supportedActionsScope": "protocol",
    }
    private_report = report["helpers"]["private"]
    assert private_report["ready"] is expected_ready
    assert private_report["protocol"]["ok"] is expected_ready
    assert private_report["protocol"]["reachable"] is True
    assert private_report["protocol"]["compatible"] is expected_ready
    assert private_report["protocol"]["supportedActions"] == protocol_probe["supportedActions"]
    assert private_report["protocol"]["supportedActionsScope"] == "protocol"
    if expected_ready:
        assert "error" not in private_report["protocol"]
    else:
        assert "protocol mismatch" in private_report["protocol"]["error"]
        assert report["capabilityHost"]["privateCapabilities"]["available"] is False
        assert report["capabilityHost"]["privateCapabilities"]["reason"] == (
            "protocol_incompatible"
        )


def test_helper_status_requires_executable_binary_but_not_executable_library(tmp_path):
    binary = tmp_path / "helper"
    binary.touch()
    library = tmp_path / "helper.dylib"
    library.touch()

    assert doctor._helper_status(binary, "helper")["installed"] is False
    assert doctor._helper_status(library, "helper.dylib", executable=False)["installed"] is True


def test_doctor_loads_a_bounded_valid_build_report(tmp_path):
    path = tmp_path / doctor.BUILD_REPORT_FILENAME
    payload = _paperkit_build_report()
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert doctor._load_build_report(path) == payload


@pytest.mark.parametrize(
    "payload",
    [
        {"schemaVersion": 0, "paperkit": {}},
        {"schemaVersion": 1, "paperkit": {"toolchain": {}, "helpers": {}}},
        [],
    ],
)
def test_doctor_ignores_old_or_invalid_build_reports(tmp_path, payload):
    path = tmp_path / doctor.BUILD_REPORT_FILENAME
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert doctor._load_build_report(path) is None


def test_doctor_ignores_absent_malformed_and_oversized_build_reports(tmp_path):
    path = tmp_path / doctor.BUILD_REPORT_FILENAME
    assert doctor._load_build_report(path) is None

    path.write_text("not json", encoding="utf-8")
    assert doctor._load_build_report(path) is None

    path.write_bytes(b"{" + b"x" * doctor.BUILD_REPORT_LIMIT + b"}")
    assert doctor._load_build_report(path) is None


@pytest.mark.parametrize("invalid_part", ["selection", "self_test"])
def test_doctor_rejects_inconsistent_build_report_states(tmp_path, invalid_part):
    path = tmp_path / doctor.BUILD_REPORT_FILENAME
    payload = _paperkit_build_report()
    if invalid_part == "selection":
        payload["paperkit"]["toolchain"]["selection"] = "alternate"
    else:
        payload["paperkit"]["helpers"]["decode"]["selfTest"] = {
            "status": "failed",
            "reason": "runtime_self_test_failed",
        }
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert doctor._load_build_report(path) is None


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "no_compatible_toolchain",
            "Install Xcode 27 or newer with the macOS 27 SDK, then run "
            "./install.sh --from-source to compile notesctl-paperkit-decode.",
        ),
        (
            "compile_failed",
            "The selected toolchain exposes the required PaperKit APIs, but "
            "notesctl-paperkit-decode did not compile. Rerun ./install.sh --from-source and inspect "
            "its compiler error.",
        ),
        (
            "runtime_self_test_failed",
            "notesctl-paperkit-decode compiled but could not load on this macOS runtime. "
            "Update macOS or Xcode, then run ./install.sh --from-source again.",
        ),
    ],
)
def test_doctor_reports_an_exact_paperkit_omission_hint(reason, expected):
    assert (
        doctor._paperkit_build_hint(
            "notesctl-paperkit-decode", {"reason": reason}
        )
        == expected
    )


def test_tahoe_doctor_features_do_not_require_golden_gate_helpers(monkeypatch):
    monkeypatch.setattr(
        doctor.private,
        "runtime_os",
        lambda: {"name": "macOS", "version": "26.2", "majorVersion": 26},
    )

    runtime, features = doctor._runtime_feature_report(
        private_caps={
            "available": True,
            "nativeTags": {"available": True, "reason": None},
            "smartFolders": {"available": True, "reason": None},
        },
        private_ready=True,
        private_protocol_compatible=True,
        paperkit_decode_installed=False,
        paperkit_create_installed=False,
        supported_actions=sorted(doctor.private.REQUIRED_PRIVATE_ACTIONS),
    )

    assert runtime == {"name": "macOS", "version": "26.2", "majorVersion": 26}
    assert features["coreDeepWrites"]["available"] is True
    assert features["paragraphLinks"]["available"] is True
    assert features["paperRasterRead"]["available"] is True
    assert features["paperSVGAnalysis"] == {
        "available": True,
        "osSupported": True,
        "minimumMacOSVersion": None,
        "requiredHelpers": [],
        "missingHelpers": [],
        "requiredActions": [],
        "missingActions": [],
        "reason": None,
    }
    assert features["nativeTags"]["available"] is True
    assert features["smartFolders"]["available"] is True
    assert features["sectionLinkChips"]["reason"] == "requires_macos_27"
    assert features["paperVectorDecode"]["reason"] == "requires_macos_27"
    assert features["paperVectorDecode"]["missingHelpers"] == [
        "notesctl-paperkit-decode"
    ]
    assert features["paperAuthoring"]["reason"] == "requires_macos_27"


def test_doctor_svg_analysis_is_independent_of_notes_private_context(monkeypatch):
    monkeypatch.setattr(
        doctor.private,
        "runtime_os",
        lambda: {"name": "macOS", "version": "26.2", "majorVersion": 26},
    )

    _, features = doctor._runtime_feature_report(
        private_caps={"available": False, "reason": "helper_not_installed"},
        private_ready=False,
        private_protocol_compatible=False,
        paperkit_decode_installed=False,
        paperkit_create_installed=False,
        supported_actions=None,
    )

    assert features["paperSVGAnalysis"]["available"] is True
    assert features["paperSVGAnalysis"]["requiredHelpers"] == []
    assert features["paperSVGAnalysis"]["requiredActions"] == []
    assert features["paperSVGAnalysis"]["reason"] is None
    assert features["coreDeepWrites"]["available"] is False


def test_golden_gate_doctor_requires_add_paper_action_for_authoring(monkeypatch):
    monkeypatch.setattr(
        doctor.private,
        "runtime_os",
        lambda: {"name": "macOS", "version": "27.0", "majorVersion": 27},
    )
    actions_without_authoring = sorted(
        doctor.private.REQUIRED_PRIVATE_ACTIONS - {"add_paper"}
    )

    _, features = doctor._runtime_feature_report(
        private_caps={
            "available": True,
            "nativeTags": {"available": True, "reason": None},
            "smartFolders": {"available": True, "reason": None},
        },
        private_ready=True,
        private_protocol_compatible=True,
        paperkit_decode_installed=True,
        paperkit_create_installed=True,
        supported_actions=actions_without_authoring,
    )

    assert features["paperSVGAnalysis"]["available"] is True
    assert features["paperAuthoring"]["available"] is False
    assert features["paperAuthoring"]["requiredActions"] == ["add_paper"]
    assert features["paperAuthoring"]["missingActions"] == ["add_paper"]
    assert features["paperAuthoring"]["reason"] == "unsupported_helper_action"


def test_doctor_preserves_hosted_runtime_feature_matrix():
    runtime = {"name": "macOS", "version": "27.0", "majorVersion": 27}
    hosted = {
        name: {"available": name == "paperRasterRead"}
        for name in (
            "coreDeepWrites",
            "paragraphLinks",
            "paperRasterRead",
            "paperSVGAnalysis",
            "nativeTags",
            "smartFolders",
            "sectionLinkChips",
            "paperVectorDecode",
            "paperAuthoring",
        )
    }

    reported_runtime, reported_features = doctor._runtime_feature_report(
        private_caps={
            "available": False,
            "runtimeOS": runtime,
            "features": hosted,
            "nativeTags": {"available": True, "reason": None},
            "smartFolders": {"available": True, "reason": None},
        },
        private_ready=False,
        private_protocol_compatible=False,
        paperkit_decode_installed=False,
        paperkit_create_installed=False,
        supported_actions=sorted(doctor.private.REQUIRED_PRIVATE_ACTIONS),
    )

    assert reported_runtime == runtime
    assert reported_features == hosted


def test_doctor_recomputes_hosted_features_when_action_contract_is_incomplete():
    runtime = {"name": "macOS", "version": "26.2", "majorVersion": 26}
    hosted = {
        name: {"available": True}
        for name in (
            "coreDeepWrites",
            "paragraphLinks",
            "paperRasterRead",
            "paperSVGAnalysis",
            "nativeTags",
            "smartFolders",
            "sectionLinkChips",
            "paperVectorDecode",
            "paperAuthoring",
        )
    }

    _, features = doctor._runtime_feature_report(
        private_caps={
            "available": True,
            "runtimeOS": runtime,
            "features": hosted,
            "nativeTags": {"available": True, "reason": None},
            "smartFolders": {"available": True, "reason": None},
        },
        private_ready=True,
        private_protocol_compatible=True,
        paperkit_decode_installed=False,
        paperkit_create_installed=False,
        supported_actions=["add_tags", "remove_tags"],
    )

    assert features["nativeTags"]["available"] is True
    assert features["smartFolders"]["available"] is False
    assert features["smartFolders"]["reason"] == "unsupported_helper_action"


def test_private_companion_honors_custom_install_directory(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = _executable(bin_dir / "notesctl-paperkit-create")
    monkeypatch.setenv("NOTESCTL_BIN_DIR", str(bin_dir))
    monkeypatch.delenv("NOTESCTL_PAPERKIT_CREATE_PATH", raising=False)
    monkeypatch.setattr(doctor.private, "private_path", lambda: None)

    assert doctor._private_companion_path(
        "notesctl-paperkit-create", "NOTESCTL_PAPERKIT_CREATE_PATH"
    ) == executable


@pytest.mark.parametrize("full_disk_access", ["denied", "notDetermined"])
def test_capability_host_report_hints_restart_when_full_disk_access_is_stale(
    monkeypatch, full_disk_access
):
    monkeypatch.setattr(
        doctor.url_handler,
        "capability_host_status",
        lambda: {"appPath": "/tmp/NotesCTL Capability Host.app"},
    )

    report = doctor._capability_host_report(
        {
            "available": True,
            "ready": True,
            "permissions": {
                "fullDiskAccess": full_disk_access,
                "automation": "authorized",
                "speechRecognition": "authorized",
            },
        }
    )

    assert report["hint"] == doctor.full_disk_access_hint()
    assert "notesctl permissions restart-host" in report["hint"]
    assert report["appPath"] == "/tmp/NotesCTL Capability Host.app"


@pytest.mark.parametrize(
    "read_broker_info",
    [
        {"available": True, "permissions": {"fullDiskAccess": "authorized"}},
        {"available": False, "permissions": None, "error": "not running"},
    ],
)
def test_capability_host_report_omits_restart_hint_when_it_does_not_apply(
    monkeypatch, read_broker_info
):
    monkeypatch.setattr(doctor.url_handler, "capability_host_status", lambda: {})

    report = doctor._capability_host_report(read_broker_info)

    assert "hint" not in report

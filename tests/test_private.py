import json
import subprocess
from pathlib import Path

import pytest

from notesctl import private as private_mod
from notesctl.private import PrivateError, PrivateTimeoutError

SUPPORTED_ACTIONS = sorted(private_mod.REQUIRED_PRIVATE_ACTIONS)


def test_protocol_contract_ignores_stale_compatible_claim():
    result = private_mod.validate_protocol_contract(
        {
            "ok": True,
            "reachable": True,
            "compatible": True,
            "version": private_mod.PRIVATE_PROTOCOL_VERSION - 1,
            "supportedActions": SUPPORTED_ACTIONS,
        }
    )

    assert result["compatible"] is False
    assert "protocol mismatch" in result["error"]


def test_protocol_contract_accepts_current_version_and_complete_actions():
    result = private_mod.validate_protocol_contract(
        {
            "ok": False,
            "reachable": True,
            "compatible": False,
            "version": private_mod.PRIVATE_PROTOCOL_VERSION,
            "supportedActions": SUPPORTED_ACTIONS,
        }
    )

    assert result["compatible"] is True
    assert result["ok"] is True
    assert "error" not in result


def test_protocol_contract_rejects_current_version_with_missing_action():
    result = private_mod.validate_protocol_contract(
        {
            "ok": True,
            "reachable": True,
            "compatible": True,
            "version": private_mod.PRIVATE_PROTOCOL_VERSION,
            "supportedActions": SUPPORTED_ACTIONS[:-1],
        }
    )

    assert result["compatible"] is False
    assert "missing required action" in result["error"]


@pytest.fixture(autouse=True)
def clear_probe_cache():
    private_mod.reset_probe_cache()
    yield
    private_mod.reset_probe_cache()


def _fake_helper(monkeypatch, responses):
    """Patch the helper subprocess to return canned JSON keyed by action."""
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        payload = json.loads(input)
        action = payload["action"]
        body, code = responses[action]
        return subprocess.CompletedProcess(command, code, stdout=json.dumps(body), stderr="")

    monkeypatch.setattr("notesctl.private.subprocess.run", fake_run)


def test_require_private_needs_flag():
    with pytest.raises(PrivateError, match="--private"):
        private_mod.require_private(False)


def test_require_private_missing_helper(monkeypatch):
    monkeypatch.setattr(private_mod, "private_available", lambda: False)
    with pytest.raises(PrivateError, match="not installed"):
        private_mod.require_private(True)


def test_private_available_requires_executable_file(tmp_path, monkeypatch):
    helper = tmp_path / "notesctl-private"
    helper.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(private_mod, "private_path", lambda: helper)

    assert private_mod.private_available() is False
    helper.chmod(0o755)
    assert private_mod.private_available() is True


def test_require_private_protocol_mismatch(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "ok",
                    "protocolVersion": 999,
                    "supportedActions": SUPPORTED_ACTIONS,
                },
                0,
            )
        },
    )
    with pytest.raises(PrivateError, match="protocol mismatch"):
        private_mod.require_private(True)


def test_protocol_v19_refuses_old_v18_before_any_mutation_dispatch(monkeypatch):
    actions: list[str] = []
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        action = json.loads(input)["action"]
        actions.append(action)
        if action != "protocol_version":
            pytest.fail(f"old helper received mutation action {action}")
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "status": "ok",
                    "protocolVersion": 18,
                    "supportedActions": SUPPORTED_ACTIONS,
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(private_mod.subprocess, "run", fake_run)

    with pytest.raises(PrivateError, match="helper v18, expected v21"):
        private_mod.require_private(True)
    assert actions == ["protocol_version"]


@pytest.mark.parametrize(
    ("variable", "value", "expected"),
    [
        ("NOTESCTL_STORE_PATH", "{tmp}/Demo.sqlite", "{tmp}/Demo.sqlite"),
        ("NOTESCTL_STORE_DIR", "{tmp}", "{tmp}/NoteStore.sqlite"),
        (None, None, None),
    ],
    ids=["store-path", "store-dir", "live-library"],
)
def test_the_helper_writes_to_the_database_the_cli_reads(
    monkeypatch, tmp_path, variable, value, expected
):
    for name in ("NOTESCTL_STORE_PATH", "NOTESCTL_STORE_DIR", "NOTESCTL_PRIVATE_STORE"):
        monkeypatch.delenv(name, raising=False)
    if variable:
        monkeypatch.setenv(variable, value.format(tmp=tmp_path))

    env = private_mod._helper_environment(())

    assert env.get("NOTESCTL_PRIVATE_STORE") == (
        expected.format(tmp=tmp_path) if expected else None
    )


def test_require_private_ok(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "ok",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION,
                    "supportedActions": SUPPORTED_ACTIONS,
                },
                0,
            )
        },
    )
    private_mod.require_private(True)  # should not raise


def test_protocol_probe_retains_canonical_supported_actions(monkeypatch):
    supported_actions = [*SUPPORTED_ACTIONS, "z_future"]
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "ok",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION,
                    "supportedActions": supported_actions,
                },
                0,
            )
        },
    )

    assert private_mod.probe_protocol_version() == {
        "ok": True,
        "reachable": True,
        "compatible": True,
        "version": private_mod.PRIVATE_PROTOCOL_VERSION,
        "supportedActions": supported_actions,
        "supportedActionsScope": "protocol",
    }


@pytest.mark.parametrize(
    ("supported_actions", "expected_error"),
    [
        (None, "must be a sorted array"),
        ("edit_note", "must be a sorted array"),
        (["", "edit_note"], "non-empty action names"),
        ([" edit_note"], "non-empty action names"),
        (["edit_note", 42], "non-empty action names"),
        (["edit_note", "edit_note"], "must not contain duplicates"),
        (["protocol_version", "edit_note"], "must be sorted"),
        (["edit_note"], "missing required action"),
        (["capabilities", "protocol_version"], "missing required action"),
    ],
)
def test_require_private_rejects_incompatible_supported_actions(
    monkeypatch,
    supported_actions,
    expected_error,
):
    response = {"status": "ok", "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION}
    if supported_actions is not None:
        response["supportedActions"] = supported_actions
    _fake_helper(monkeypatch, {"protocol_version": (response, 0)})

    with pytest.raises(PrivateError, match=expected_error) as error:
        private_mod.require_private(True)
    assert "Reinstall with ./install.sh" in str(error.value)
    probe = private_mod.probe_protocol_version()
    assert probe["reachable"] is True
    assert probe["compatible"] is False
    assert probe["ok"] is False


def test_protocol_probe_marks_transport_failure_unreachable(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {"status": "error", "code": "internal_error", "message": "boom"},
                1,
            )
        },
    )
    probe = private_mod.probe_protocol_version()
    assert probe["reachable"] is False
    assert probe["compatible"] is False
    assert probe["ok"] is False
    assert probe["supportedActions"] is None
    assert "boom" in probe["error"]


def test_protocol_probe_requires_ok_status(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "updated",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION,
                    "supportedActions": SUPPORTED_ACTIONS,
                },
                0,
            )
        },
    )
    probe = private_mod.probe_protocol_version()
    assert probe["reachable"] is True
    assert probe["compatible"] is False
    assert probe["error"] == "protocol_version must return status 'ok'"


def test_private_call_error_status(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "set_pinned": (
                {
                    "status": "error",
                    "code": "context_unavailable",
                    "message": "no ctx",
                    "details": {"reason": "denied"},
                },
                1,
            )
        },
    )
    with pytest.raises(PrivateError, match=r"no ctx \[context_unavailable\]") as error:
        private_mod.private_call_result({"action": "set_pinned", "identifier": "x", "pinned": True})
    assert error.value.to_json() == {
        "status": "error",
        "code": "context_unavailable",
        "message": "no ctx",
        "details": {"reason": "denied"},
    }


@pytest.mark.parametrize(
    "response",
    [
        {"status": "error", "message": "missing code"},
        {"status": "error", "code": "bad", "message": ""},
        {
            "status": "error",
            "code": "bad",
            "message": "failed",
            "indeterminate": "false",
        },
    ],
)
def test_private_call_rejects_malformed_error_response(monkeypatch, response):
    _fake_helper(monkeypatch, {"edit_note": (response, 1)})

    with pytest.raises(PrivateError, match="malformed error response") as error:
        private_mod.private_call_result({"action": "edit_note"})
    assert error.value.code == "invalid_helper_response"


def test_private_call_success(monkeypatch):
    _fake_helper(monkeypatch, {"set_pinned": ({"status": "updated"}, 0)})
    result = private_mod.private_call_result({"action": "set_pinned", "identifier": "x", "pinned": True})
    assert result.status == "updated"


def test_private_call_rejects_unrecognized_success_status(monkeypatch):
    _fake_helper(monkeypatch, {"set_pinned": ({"status": "banana"}, 0)})
    with pytest.raises(PrivateError, match="unrecognized success status") as error:
        private_mod.private_call_result(
            {"action": "set_pinned", "identifier": "x", "pinned": True}
        )
    assert error.value.code == "invalid_helper_response"
    assert error.value.details == {"returnCode": 0, "helperStatus": "banana"}


def test_private_transport_is_compact_and_preserves_unicode(monkeypatch):
    captured = {}
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        captured["input"] = input
        return subprocess.CompletedProcess(
            command, 0, stdout='{"status":"updated"}', stderr=""
        )

    monkeypatch.setattr("notesctl.private.subprocess.run", fake_run)
    private_mod.private_call_result({"action": "edit_note", "text": "café"})
    assert captured["input"] == '{"action":"edit_note","text":"café"}'


def test_private_timeout_is_structured_and_indeterminate(monkeypatch):
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("notesctl-private", 7)

    monkeypatch.setattr("notesctl.private.subprocess.run", fake_run)
    with pytest.raises(PrivateTimeoutError) as error:
        private_mod.private_call_result({"action": "edit_note"}, timeout=7)
    assert error.value.to_json() == {
        "status": "error",
        "code": "timeout",
        "message": "notesctl-private timed out after 7s",
        "indeterminate": True,
    }


def test_private_rejects_success_json_with_nonzero_exit(monkeypatch):
    _fake_helper(
        monkeypatch,
        {"edit_note": ({"status": "updated", "identifier": "note"}, 1)},
    )
    with pytest.raises(PrivateError, match="nonzero exit status") as error:
        private_mod.private_call_result({"action": "edit_note"})
    assert error.value.code == "invalid_helper_response"
    assert error.value.details == {"returnCode": 1, "helperStatus": "updated"}


@pytest.mark.parametrize(
    ("payload", "indeterminate"),
    [
        ({"action": "edit_note", "identifier": "x"}, True),
        ({"action": "compose_note", "mode": "create"}, True),
        ({"action": "edit_note", "identifier": "x", "dryRun": True}, False),
        ({"action": "list_paragraphs", "identifier": "x"}, False),
        ({"action": "protocol_version"}, False),
    ],
    ids=["edit", "create", "dry-run", "read", "probe"],
)
@pytest.mark.parametrize(
    ("stdout", "return_code"),
    [("", -11), ('{"status":"upda', 0), ('{"status":"updated"}', 1)],
    ids=["crash", "truncated", "nonzero"],
)
def test_unreadable_helper_response_to_a_write_is_indeterminate(
    monkeypatch, payload, indeterminate, stdout, return_code
):
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)
    monkeypatch.setattr(
        "notesctl.private.subprocess.run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, return_code, stdout=stdout, stderr=""
        ),
    )
    with pytest.raises(PrivateError) as error:
        private_mod.private_call_result(payload)
    assert error.value.code == "invalid_helper_response"
    assert error.value.indeterminate is indeterminate
    assert ("indeterminate" in error.value.to_json()) is indeterminate


def test_private_call_rejects_oversized_request_before_subprocess(monkeypatch):
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def forbidden_run(*_args, **_kwargs):
        raise AssertionError("oversized request reached the helper")

    monkeypatch.setattr("notesctl.private.subprocess.run", forbidden_run)
    with pytest.raises(PrivateError, match="byte limit"):
        private_mod.private_call_result(
            {"action": "add_paper", "svg": "x" * private_mod.MAX_REQUEST_BYTES}
        )


def test_add_section_link_passthrough_without_copy_store(monkeypatch):
    """On the real store, add_section_link must reach the helper unchanged."""
    captured = {}
    monkeypatch.delenv("NOTESCTL_PRIVATE_STORE", raising=False)
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        captured["payload"] = json.loads(input)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "status": "updated",
                    "target": "T",
                    "section": "S",
                    "paragraphId": "P",
                    "token": "applenotes://showNote?identifier=T&paragraphID=P",
                    "uuidMinted": True,
                }
            ),
            stderr="",
        )

    monkeypatch.setattr("notesctl.private.subprocess.run", fake_run)
    result = private_mod.private_call_result(
        {
            "action": "add_section_link",
            "identifier": "source-id",
            "target": "target-id",
            "heading": "Hello",
        }
    )
    assert captured["payload"]["action"] == "add_section_link"
    assert captured["payload"]["heading"] == "Hello"
    assert result.data["uuidMinted"] is True


def test_highlight_text_passthrough_without_copy_store(monkeypatch):
    captured = {}
    monkeypatch.delenv("NOTESCTL_PRIVATE_STORE", raising=False)
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        captured["payload"] = json.loads(input)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({"status": "updated", "highlight": "Mint"}),
            stderr="",
        )

    monkeypatch.setattr("notesctl.private.subprocess.run", fake_run)
    result = private_mod.private_call_result(
        {"action": "highlight_text", "identifier": "note-1", "color": "Mint", "match": "hi"}
    )
    assert captured["payload"]["action"] == "highlight_text"
    assert captured["payload"]["color"] == "Mint"
    assert "noteData" not in captured["payload"]
    assert result.status == "updated"


def test_add_link_passthrough_without_copy_store(monkeypatch):
    captured = {}
    monkeypatch.delenv("NOTESCTL_PRIVATE_STORE", raising=False)
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        captured["payload"] = json.loads(input)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({"status": "updated", "linkMode": "raw"}),
            stderr="",
        )

    monkeypatch.setattr("notesctl.private.subprocess.run", fake_run)
    result = private_mod.private_call_result(
        {
            "action": "add_link",
            "identifier": "note-1",
            "url": "https://example.com",
            "linkMode": "raw",
        }
    )
    assert captured["payload"]["action"] == "add_link"
    assert "noteData" not in captured["payload"]
    assert result.status == "updated"


def test_capabilities_helper_missing(monkeypatch):
    monkeypatch.setattr(private_mod, "private_available", lambda: False)
    caps = private_mod.capabilities()
    assert caps["available"] is False
    assert caps["reason"] == "helper_not_installed"
    assert caps["features"]["coreDeepWrites"]["available"] is False
    assert caps["features"]["coreDeepWrites"]["reason"] == "helper_not_installed"
    assert caps["features"]["paperRasterRead"]["requiredHelpers"] == []
    assert caps["features"]["nativeTags"]["available"] is False
    assert caps["features"]["smartFolders"]["available"] is False


def test_capabilities_context_unavailable(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "ok",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION,
                    "supportedActions": SUPPORTED_ACTIONS,
                },
                0,
            ),
            "capabilities": (
                {
                    "status": "ok",
                    "frameworkLoaded": True,
                    "contextInitialized": False,
                },
                0,
            ),
        },
    )
    caps = private_mod.capabilities()
    assert caps["available"] is False
    assert caps["frameworkLoaded"] is True
    assert caps["features"]["nativeTags"]["available"] is False
    assert caps["features"]["smartFolders"]["available"] is False


def test_capabilities_consumes_live_tag_and_smart_folder_private_api_probes(
    monkeypatch,
):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "ok",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION,
                    "supportedActions": SUPPORTED_ACTIONS,
                },
                0,
            ),
            "capabilities": (
                {
                    "status": "ok",
                    "frameworkLoaded": True,
                    "contextInitialized": True,
                    "nativeTags": {"available": True, "reason": None},
                    "smartFolders": {"available": True, "reason": None},
                },
                0,
            ),
        },
    )

    caps = private_mod.capabilities()

    assert caps["available"] is True
    assert caps["features"]["nativeTags"]["available"] is True
    assert caps["features"]["nativeTags"]["requiredActions"] == [
        "add_tags",
        "remove_tags",
    ]
    assert caps["features"]["smartFolders"]["available"] is True
    assert caps["features"]["smartFolders"]["requiredActions"] == [
        "create_smart_folder",
        "delete_smart_folder",
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {
            "action": "add_checklist",
            "identifier": "note-1",
            "items": ["one", "two"],
            "checked": [False, True],
        },
        {
            "action": "set_checklist_item",
            "identifier": "note-1",
            "index": 1,
            "done": True,
        },
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native",
            "blocks": [
                {
                    "type": "checklist",
                    "items": [{"text": "done", "checked": True}],
                }
            ],
        },
    ],
)
def test_copy_store_actions_reach_native_helper_without_python_translation(
    monkeypatch, payload
):
    captured = []
    monkeypatch.setenv("NOTESCTL_PRIVATE_STORE", "/tmp/copy/NoteStore.sqlite")
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        captured.append(json.loads(input))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout='{"status":"updated"}',
            stderr="",
        )

    monkeypatch.setattr(private_mod.subprocess, "run", fake_run)

    assert private_mod.private_call_result(payload).status == "updated"
    assert captured == [payload]
    assert "noteData" not in captured[0]


def test_private_call_wraps_launch_oserror(monkeypatch):
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fail_run(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(private_mod.subprocess, "run", fail_run)
    with pytest.raises(PrivateError, match="could not execute.*Permission denied") as error:
        private_mod.private_call_result({"action": "edit_note"})
    assert error.value.code == "helper_unavailable"


def test_private_call_rejects_non_object_response(monkeypatch):
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)
    monkeypatch.setattr(
        private_mod.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, stdout="[]", stderr=""
        ),
    )

    with pytest.raises(PrivateError, match="not an object") as error:
        private_mod.private_call_result({"action": "edit_note"})
    assert error.value.code == "invalid_helper_response"


def test_capabilities_refuses_incompatible_protocol_without_capability_call(
    monkeypatch,
):
    actions = []
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        action = json.loads(input)["action"]
        actions.append(action)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "status": "ok",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION + 1,
                    "supportedActions": SUPPORTED_ACTIONS,
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(private_mod.subprocess, "run", fake_run)

    caps = private_mod.capabilities()
    assert caps["available"] is False
    assert caps["reason"] == "protocol_incompatible"
    assert "protocol mismatch" in caps["error"]
    assert actions == ["protocol_version"]


def test_capabilities_rejects_malformed_boolean_fields(monkeypatch):
    _fake_helper(
        monkeypatch,
        {
            "protocol_version": (
                {
                    "status": "ok",
                    "protocolVersion": private_mod.PRIVATE_PROTOCOL_VERSION,
                    "supportedActions": SUPPORTED_ACTIONS,
                },
                0,
            ),
            "capabilities": (
                {
                    "status": "ok",
                    "frameworkLoaded": "yes",
                    "contextInitialized": 1,
                },
                0,
            ),
        },
    )

    caps = private_mod.capabilities()
    assert caps["available"] is False
    assert caps["reason"] == "invalid_capabilities_response"
    assert set(caps["features"]) == {
        "coreDeepWrites",
        "paragraphLinks",
        "paperRasterRead",
        "nativeTags",
        "smartFolders",
        "sectionLinkChips",
        "paperVectorDecode",
        "paperSVGAnalysis",
        "paperAuthoring",
    }


def test_tahoe_feature_matrix_keeps_core_paragraph_and_raster_support():
    features = private_mod.feature_matrix(
        core_available=True,
        runtime={"name": "macOS", "version": "26.2", "majorVersion": 26},
        helper_availability={
            "notesctl-private": True,
            "notesctl-paperkit-decode": False,
            "notesctl-paperkit-create": False,
        },
        supported_actions=SUPPORTED_ACTIONS,
        native_capabilities={
            "nativeTags": {"available": True, "reason": None},
            "smartFolders": {"available": True, "reason": None},
        },
    )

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
    assert features["nativeTags"]["minimumMacOSVersion"] is None
    assert features["smartFolders"]["available"] is True
    assert features["smartFolders"]["minimumMacOSVersion"] is None
    for name in ("sectionLinkChips", "paperVectorDecode", "paperAuthoring"):
        assert features[name]["available"] is False
        assert features[name]["osSupported"] is False
        assert features[name]["minimumMacOSVersion"] == "27.0"
        assert features[name]["reason"] == "requires_macos_27"


def test_golden_gate_feature_matrix_reports_missing_optional_helpers():
    features = private_mod.feature_matrix(
        core_available=True,
        runtime={"name": "macOS", "version": "27.0", "majorVersion": 27},
        helper_availability={
            "notesctl-private": True,
            "notesctl-paperkit-decode": False,
            "notesctl-paperkit-create": False,
        },
        supported_actions=SUPPORTED_ACTIONS,
        native_capabilities={
            "nativeTags": {"available": True, "reason": None},
            "smartFolders": {"available": True, "reason": None},
        },
    )

    assert features["sectionLinkChips"]["available"] is True
    assert features["paperVectorDecode"] == {
        "available": False,
        "osSupported": True,
        "minimumMacOSVersion": "27.0",
        "requiredHelpers": ["notesctl-paperkit-decode"],
        "missingHelpers": ["notesctl-paperkit-decode"],
        "requiredActions": [],
        "missingActions": [],
        "reason": "helper_not_installed",
    }
    assert features["paperAuthoring"]["missingHelpers"] == [
        "notesctl-paperkit-create"
    ]
    assert features["paperAuthoring"]["requiredActions"] == ["add_paper"]
    assert features["paperAuthoring"]["reason"] == "helper_not_installed"


def test_native_tags_and_smart_folders_require_their_protocol_actions():
    helpers = {
        "notesctl-private": True,
        "notesctl-paperkit-decode": False,
        "notesctl-paperkit-create": False,
    }
    runtime = {"name": "macOS", "version": "26.2", "majorVersion": 26}
    native_capabilities = {
        "nativeTags": {"available": True, "reason": None},
        "smartFolders": {"available": True, "reason": None},
    }

    no_tag_remove = private_mod.feature_matrix(
        core_available=True,
        runtime=runtime,
        helper_availability=helpers,
        supported_actions=[
            "add_tags",
            "create_smart_folder",
            "delete_smart_folder",
        ],
        native_capabilities=native_capabilities,
    )
    assert no_tag_remove["nativeTags"]["available"] is False
    assert no_tag_remove["nativeTags"]["requiredActions"] == [
        "add_tags",
        "remove_tags",
    ]
    assert no_tag_remove["nativeTags"]["missingActions"] == ["remove_tags"]
    assert no_tag_remove["nativeTags"]["reason"] == "unsupported_helper_action"
    assert no_tag_remove["smartFolders"]["available"] is True

    no_smart_folder = private_mod.feature_matrix(
        core_available=True,
        runtime=runtime,
        helper_availability=helpers,
        supported_actions=["add_tags", "remove_tags"],
        native_capabilities=native_capabilities,
    )
    assert no_smart_folder["nativeTags"]["available"] is True
    assert no_smart_folder["smartFolders"]["available"] is False
    assert no_smart_folder["smartFolders"]["requiredActions"] == [
        "create_smart_folder",
        "delete_smart_folder",
    ]
    assert no_smart_folder["smartFolders"]["missingActions"] == [
        "create_smart_folder",
        "delete_smart_folder",
    ]
    assert no_smart_folder["smartFolders"]["reason"] == (
        "unsupported_helper_action"
    )


def test_native_tags_and_smart_folders_fail_closed_without_live_private_api_probes():
    features = private_mod.feature_matrix(
        core_available=True,
        runtime={"name": "macOS", "version": "27.0", "majorVersion": 27},
        helper_availability={
            "notesctl-private": True,
            "notesctl-paperkit-decode": True,
            "notesctl-paperkit-create": True,
        },
        supported_actions=SUPPORTED_ACTIONS,
        native_capabilities={
            "nativeTags": {
                "available": False,
                "reason": "ICHashtag factory is unavailable",
            }
        },
    )

    assert features["nativeTags"]["available"] is False
    assert features["nativeTags"]["reason"] == "private_api_unavailable"
    assert features["smartFolders"]["available"] is False
    assert features["smartFolders"]["reason"] == "private_api_unavailable"

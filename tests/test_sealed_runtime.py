from __future__ import annotations

import json
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from notesctl import sealed_runtime
from notesctl import bridge, capability_host, cli, paper, pencilkit, private
from scripts import build_capability_archive


def _signed_runtime(tmp_path: Path) -> tuple[Path, Path, str]:
    app = tmp_path / "NotesCTL Test.app"
    executable = app / sealed_runtime.HOST_EXECUTABLE
    helper = app / "Contents/Resources/CapabilityRuntime/bin/notesctl-bridge"
    executable.parent.mkdir(parents=True)
    helper.parent.mkdir(parents=True)
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "net.macstories.notesctl.test-sealed-runtime",
                "CFBundleExecutable": "NotesCTL Capability Host",
                "CFBundlePackageType": "APPL",
            }
        )
    )
    subprocess.run(
        ["/usr/bin/xcrun", "clang", "-x", "c", "-", "-o", str(executable)],
        input="int main(void) { return 0; }\n",
        capture_output=True,
        check=True,
        text=True,
    )
    shutil.copyfile("/usr/bin/true", helper)
    executable.chmod(0o755)
    helper.chmod(0o755)
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)],
        capture_output=True,
        check=True,
    )
    displayed = subprocess.run(
        ["/usr/bin/codesign", "--display", "--verbose=4", str(app)],
        capture_output=True,
        check=True,
    )
    match = re.search(rb"(?:^|\n)CDHash=([0-9A-Fa-f]{40})(?:\n|$)", displayed.stderr)
    assert match is not None
    return helper, app / "Contents/Resources/CapabilityRuntime", match.group(1).decode().lower()


def _activate(monkeypatch: pytest.MonkeyPatch, runtime: Path, cdhash: str) -> None:
    monkeypatch.setenv(sealed_runtime.ACTIVE_ENV, "1")
    monkeypatch.setenv(sealed_runtime.RUNTIME_ENV, str(runtime))
    monkeypatch.setenv(sealed_runtime.HOST_CDHASH_ENV, cdhash)
    monkeypatch.setenv(
        sealed_runtime.HOST_APP_ENV,
        str(runtime.parent.parent.parent),
    )


def test_direct_mode_preserves_the_existing_launch_contract(monkeypatch, tmp_path):
    for key in (
        sealed_runtime.ACTIVE_ENV,
        sealed_runtime.RUNTIME_ENV,
        sealed_runtime.HOST_CDHASH_ENV,
    ):
        monkeypatch.delenv(key, raising=False)
    marker = tmp_path / "outside-runtime"
    shutil.copyfile("/usr/bin/true", marker)
    marker.chmod(0o755)

    result = sealed_runtime.run_bundled_native(
        [str(marker)], expected_target="bin/notesctl-bridge", check=False
    )

    assert result.returncode == 0


def test_direct_mode_allows_the_ordinary_host_app_override(monkeypatch, tmp_path):
    for key in (
        sealed_runtime.ACTIVE_ENV,
        sealed_runtime.RUNTIME_ENV,
        sealed_runtime.HOST_CDHASH_ENV,
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(sealed_runtime.HOST_APP_ENV, str(tmp_path / "Selected.app"))
    marker = tmp_path / "outside-runtime"
    shutil.copyfile("/usr/bin/true", marker)
    marker.chmod(0o755)

    result = sealed_runtime.run_bundled_native(
        [str(marker)], expected_target="bin/notesctl-bridge", check=False
    )

    assert result.returncode == 0


@pytest.mark.parametrize(
    "missing",
    [
        sealed_runtime.ACTIVE_ENV,
        sealed_runtime.RUNTIME_ENV,
        sealed_runtime.HOST_CDHASH_ENV,
        sealed_runtime.HOST_APP_ENV,
    ],
)
def test_partial_hosted_environment_fails_closed(monkeypatch, tmp_path, missing):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    environment = {
        sealed_runtime.ACTIVE_ENV: "1",
        sealed_runtime.RUNTIME_ENV: str(runtime),
        sealed_runtime.HOST_CDHASH_ENV: cdhash,
        sealed_runtime.HOST_APP_ENV: str(runtime.parent.parent.parent),
    }
    for key, value in environment.items():
        if key == missing:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)

    with pytest.raises(OSError, match="environment is incomplete"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )


def test_inactive_hosted_environment_fails_closed(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)
    monkeypatch.setenv(sealed_runtime.ACTIVE_ENV, "0")

    with pytest.raises(OSError, match="environment is incomplete"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )


def test_untouched_signed_runtime_allows_repeated_helper_calls(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)

    first = sealed_runtime.run_bundled_native(
        [str(helper)], expected_target="bin/notesctl-bridge", check=False
    )
    second = sealed_runtime.run_bundled_native(
        [str(helper)], expected_target="bin/notesctl-bridge", check=False
    )

    assert first.returncode == second.returncode == 0


def test_untouched_signed_runtime_allows_the_exact_host_executable(
    monkeypatch, tmp_path
):
    _helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)
    host = runtime.parent.parent.parent / sealed_runtime.HOST_EXECUTABLE

    result = sealed_runtime.run_bundled_native(
        [str(host)], expected_target="host-executable", check=False
    )

    assert result.returncode == 0


def test_modified_runtime_fails_before_the_second_helper_call(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)
    assert sealed_runtime.run_bundled_native(
        [str(helper)], expected_target="bin/notesctl-bridge", check=False
    ).returncode == 0
    shutil.copyfile("/usr/bin/false", helper)
    helper.chmod(0o755)

    with pytest.raises(OSError, match="identity changed"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )


def test_in_process_check_matches_codesign_verification(tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    app = runtime.parent.parent.parent

    def codesign(expected: str) -> int:
        return subprocess.run(
            ["/usr/bin/codesign", "--verify", "--deep", "--strict",
             "-R", f'=cdhash H"{expected}"', str(app)],
            capture_output=True,
        ).returncode

    assert sealed_runtime.verify_sealed_app(app, cdhash) == 0 == codesign(cdhash)
    assert sealed_runtime.verify_sealed_app(app, "0" * 40) == sealed_runtime.REQUIREMENT_FAILED
    assert codesign("0" * 40) == 3
    shutil.copyfile("/usr/bin/false", helper)
    status = sealed_runtime.verify_sealed_app(app, cdhash)
    assert status not in {0, sealed_runtime.REQUIREMENT_FAILED}
    assert codesign(cdhash) == 1


def test_resigned_runtime_cannot_replace_the_launch_identity(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)
    shutil.copyfile("/usr/bin/false", helper)
    helper.chmod(0o755)
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(runtime.parent.parent.parent)],
        capture_output=True,
        check=True,
    )

    with pytest.raises(OSError, match="identity changed"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )


def test_hosted_launch_rejects_noncanonical_or_unallowlisted_targets(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)

    with pytest.raises(OSError, match="does not match"):
        sealed_runtime.run_bundled_native(
            [f"{helper.parent}/./{helper.name}"],
            expected_target="bin/notesctl-bridge",
            check=False,
        )
    with pytest.raises(OSError, match="not allowlisted"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/not-a-helper", check=False
        )


def test_hosted_launch_requires_the_exact_canonical_app_and_runtime(
    monkeypatch, tmp_path
):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)
    monkeypatch.setenv(
        sealed_runtime.HOST_APP_ENV,
        str(tmp_path / "Other.app"),
    )
    with pytest.raises(OSError, match="app path is inconsistent"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )

    monkeypatch.setenv(
        sealed_runtime.HOST_APP_ENV,
        str(runtime.parent.parent.parent),
    )
    monkeypatch.setenv(
        sealed_runtime.RUNTIME_ENV,
        f"{runtime.parent}/./{runtime.name}",
    )
    with pytest.raises(OSError, match="runtime path is invalid"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )


def test_hosted_launch_rejects_shell_and_executable_overrides(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)

    for launch_override in ({"shell": True}, {"executable": "/usr/bin/false"}):
        with pytest.raises(OSError, match="cannot override its executable"):
            sealed_runtime.run_bundled_native(
                [str(helper)],
                expected_target="bin/notesctl-bridge",
                check=False,
                **launch_override,
            )


def test_hosted_launch_freezes_the_verified_command(monkeypatch, tmp_path):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)
    command = [str(helper)]
    original_verify = sealed_runtime._verify_app

    def mutate_after_command_validation(app, expected_cdhash):
        command[0] = "/usr/bin/false"
        original_verify(app, expected_cdhash)

    monkeypatch.setattr(sealed_runtime, "_verify_app", mutate_after_command_validation)

    result = sealed_runtime.run_bundled_native(
        command,
        expected_target="bin/notesctl-bridge",
        check=False,
    )

    assert result.returncode == 0


def test_hosted_launch_rechecks_environment_and_target_after_app_verification(
    monkeypatch, tmp_path
):
    helper, runtime, cdhash = _signed_runtime(tmp_path)
    _activate(monkeypatch, runtime, cdhash)

    def replace_target(_app, _expected_cdhash):
        shutil.copyfile("/usr/bin/false", helper)
        helper.chmod(0o755)

    monkeypatch.setattr(sealed_runtime, "_verify_app", replace_target)
    with pytest.raises(OSError, match="changed during verification"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )

    helper, runtime, cdhash = _signed_runtime(tmp_path / "environment")
    _activate(monkeypatch, runtime, cdhash)

    def replace_environment(_app, _expected_cdhash):
        monkeypatch.setenv(sealed_runtime.HOST_APP_ENV, str(tmp_path / "Other.app"))

    monkeypatch.setattr(sealed_runtime, "_verify_app", replace_environment)
    with pytest.raises(OSError, match="app path is inconsistent"):
        sealed_runtime.run_bundled_native(
            [str(helper)], expected_target="bin/notesctl-bridge", check=False
        )


def test_bridge_rechecks_the_protocol_probe_and_following_effect(monkeypatch, tmp_path):
    helper = tmp_path / "notesctl-bridge"
    helper.touch(mode=0o755)
    monkeypatch.setattr(bridge, "bridge_path", lambda: helper)
    monkeypatch.setattr(bridge, "bridge_available", lambda: True)
    bridge.reset_probe_cache()
    targets = []

    def fake_run(command, *, expected_target, **_kwargs):
        targets.append((command, expected_target))
        if len(targets) == 1:
            payload = {
                "status": "ok",
                "protocolVersion": bridge.BRIDGE_PROTOCOL_VERSION,
                "supportedActions": sorted(bridge.REQUIRED_BRIDGE_ACTIONS),
            }
        else:
            payload = {"status": "created", "noteId": "x-coredata://note"}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(bridge, "run_bundled_native", fake_run)
    result = bridge.create_note("Title", "Body")

    assert result.data["automationId"] == "x-coredata://note"
    assert [target for _, target in targets] == [
        "bin/notesctl-bridge",
        "bin/notesctl-bridge",
    ]


def test_hosted_create_never_falls_back_to_osascript_when_bridge_is_missing(
    monkeypatch, tmp_path
):
    runtime = (
        tmp_path
        / "NotesCTL Test.app"
        / "Contents"
        / "Resources"
        / "CapabilityRuntime"
    )
    _activate(monkeypatch, runtime, "0" * 40)
    monkeypatch.setattr(bridge, "bridge_available", lambda: False)
    monkeypatch.setattr(
        bridge,
        "_run_osascript",
        lambda *_args, **_kwargs: pytest.fail("hosted create used osascript"),
    )

    with pytest.raises(bridge.BridgeError, match="helper is not installed"):
        bridge.create_note("Title", "Body")


def test_private_rechecks_the_protocol_probe_and_following_effect(monkeypatch, tmp_path):
    helper = tmp_path / "notesctl-private"
    helper.touch(mode=0o755)
    monkeypatch.setattr(private, "private_path", lambda: helper)
    monkeypatch.setattr(private, "private_available", lambda: True)
    private.reset_probe_cache()
    targets = []

    def fake_run(command, *, expected_target, **_kwargs):
        targets.append(expected_target)
        payload = (
            {
                "status": "ok",
                "protocolVersion": private.PRIVATE_PROTOCOL_VERSION,
                "supportedActions": sorted(private.REQUIRED_PRIVATE_ACTIONS),
            }
            if len(targets) == 1
            else {"status": "ok"}
        )
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(payload),
            stderr="",
        )

    monkeypatch.setattr(private, "run_bundled_native", fake_run)
    private.require_private(True)
    private.private_call_result({"action": "capabilities"})

    assert targets == ["bin/notesctl-private", "bin/notesctl-private"]


def test_paper_decoder_and_fallback_each_use_the_guard(monkeypatch, tmp_path):
    decoder = tmp_path / "notesctl-paperkit-decode"
    legacy = tmp_path / "notesctl-paper"
    decoder.touch(mode=0o755)
    legacy.touch(mode=0o755)
    monkeypatch.setattr(paper, "paperkit_decode_path", lambda: decoder)
    monkeypatch.setattr(paper, "legacy_helper_path", lambda: legacy)
    targets = []

    def fake_run(command, *, expected_target, **_kwargs):
        targets.append(expected_target)
        if expected_target == "bin/notesctl-paperkit-decode":
            return subprocess.CompletedProcess(command, 1, stdout=b"", stderr=b"")
        output = Path(command[-1])
        output.write_bytes(b'{"strokes":[]}')
        return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(paper, "run_bundled_native", fake_run)
    assert paper._run_paperkit_decode(tmp_path, "attachment") is None
    paper._run_legacy_paper_helper("decode", tmp_path, 1)

    assert targets == ["bin/notesctl-paperkit-decode", "bin/notesctl-paper"]


def test_pencilkit_decode_uses_the_guard(monkeypatch, tmp_path):
    helper = tmp_path / "notesctl-pencilkit"
    helper.touch(mode=0o755)
    monkeypatch.setattr(pencilkit, "helper_path", lambda: helper)
    targets = []

    def fake_run(command, *, expected_target, **_kwargs):
        targets.append(expected_target)
        Path(command[-1]).write_bytes(b"output")
        return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(pencilkit, "run_bundled_native", fake_run)
    pencilkit._run(b"one", 1)

    assert targets == ["bin/notesctl-pencilkit"]


def test_permission_app_launch_uses_the_host_executable_guard(monkeypatch, tmp_path):
    executable = tmp_path / capability_host.EXECUTABLE_NAME
    executable.touch(mode=0o755)
    monkeypatch.setattr(capability_host, "executable_path", lambda: executable)
    calls = []

    def fake_run(command, *, expected_target, **_kwargs):
        calls.append((command, expected_target))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({"status": "ok"}),
            stderr="",
        )

    monkeypatch.setattr(capability_host, "run_bundled_native", fake_run)

    assert capability_host.permission_status()["status"] == "ok"
    assert calls == [
        ([str(executable), "--permission-status"], "host-executable")
    ]


@pytest.mark.parametrize(
    ("macos_27_3", "fda", "control_exists", "control_readable", "scope"),
    [
        (True, "authorized", True, True, "full"),
        (True, "authorized", True, False, "folders"),
        (True, "authorized", False, False, None),
        (True, "denied", True, False, None),
        # Before 27.3 there is no Choose Folders, so access is always full.
        (False, "authorized", True, False, "full"),
    ],
)
def test_permission_status_reports_how_the_host_reads_notes(
    monkeypatch, tmp_path, macos_27_3, fda, control_exists, control_readable, scope
):
    # A Choose Folders grant for the Notes folder can't open Notes' app container.
    control = tmp_path / "com.apple.Notes"
    if control_exists:
        control.mkdir()
    monkeypatch.setattr(capability_host, "choose_folders_available", lambda: macos_27_3)
    monkeypatch.setattr(capability_host, "SCOPE_CONTROL", control)
    monkeypatch.setattr(capability_host.os, "access", lambda path, mode: control_readable)
    monkeypatch.setattr(
        capability_host,
        "_permission_command",
        lambda *_args, **_kwargs: {"status": "ok", "fullDiskAccess": fda},
    )

    assert capability_host.permission_status().get("fullDiskAccessScope") == scope


def test_permission_status_keeps_access_when_the_control_folder_is_unsearchable(
    monkeypatch, tmp_path
):
    # Path.exists raises PermissionError here; the status must still report access.
    containers = tmp_path / "Containers"
    (containers / "com.apple.Notes").mkdir(parents=True)
    containers.chmod(0)
    try:
        monkeypatch.setattr(capability_host, "choose_folders_available", lambda: True)
        monkeypatch.setattr(capability_host, "SCOPE_CONTROL", containers / "com.apple.Notes")
        monkeypatch.setattr(
            capability_host,
            "_permission_command",
            lambda *_args, **_kwargs: {"status": "ok", "fullDiskAccess": "authorized"},
        )
        status = capability_host.permission_status()
    finally:
        containers.chmod(0o755)
    assert status["fullDiskAccess"] == "authorized"
    assert "fullDiskAccessScope" not in status


def test_transcribe_rechecks_every_audio_item(monkeypatch, tmp_path, capsys):
    helper = tmp_path / "notesctl-transcribe"
    helper.touch(mode=0o755)
    monkeypatch.setattr(cli, "resolve_binary_path", lambda *_args: helper)
    targets = []

    def fake_run(command, *, expected_target, **_kwargs):
        targets.append(expected_target)
        return subprocess.CompletedProcess(
            command, 0, stdout='{"status":"ok","transcript":"text"}', stderr=""
        )

    monkeypatch.setattr(sealed_runtime, "run_bundled_native", fake_run)

    class Store:
        def get_note(self, _identifier):
            return {
                "id": 1,
                "attachments": [
                    {"kind": "audio", "identifier": "a", "paths": ["/a"]},
                    {"kind": "audio", "identifier": "b", "paths": ["/b"]},
                ],
            }

    args = SimpleNamespace(note_id="1", stored=False, locale="en-US", json=True)
    assert cli.run_transcribe(Store(), args) == 0
    capsys.readouterr()
    assert targets == ["bin/notesctl-transcribe", "bin/notesctl-transcribe"]


def test_sealed_runtime_is_host_only_in_role_archives():
    module = "notesctl.sealed_runtime"

    assert module in build_capability_archive.PACKAGE_MODULES
    assert module in build_capability_archive.HOST_MODULES
    assert module not in build_capability_archive.LINK_SERVICE_MODULES
    assert module in build_capability_archive.LINK_SERVICE_FORBIDDEN_MODULES

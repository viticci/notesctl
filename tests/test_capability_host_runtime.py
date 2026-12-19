from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import pwd
import shutil
import subprocess
import sys
import tempfile
import time

import pytest


ROOT = Path(__file__).parents[1]
BUILDER = ROOT / "scripts/build_capability_archive.py"
HOST_SOURCE = ROOT / "notesctl-url-handler.swift"
HOST_INFO = ROOT / "notesctl-url-handler-Info.plist"
LINK_INFO = ROOT / "notesctl-link-service-Info.plist"
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Capability Host")


def _archive(tmp_path: Path, role: str) -> Path:
    archive = tmp_path / f"{role}.pyz"
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(BUILDER),
            "--role",
            role,
            "--package-dir",
            str(ROOT / "notesctl"),
            "--output",
            str(archive),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return archive


def _signed_host(
    tmp_path: Path,
    *,
    testing: bool = False,
    socket_path: Path | None = None,
    python_resource: str | None = None,
    socket_resource: str | None = None,
) -> tuple[Path, Path]:
    archive = _archive(tmp_path, "host")
    app = tmp_path / "NotesCTL Host.app"
    executable = app / "Contents/MacOS/NotesCTL Capability Host"
    resources = app / "Contents/Resources"
    runtime = resources / "CapabilityRuntime"
    executable.parent.mkdir(parents=True)
    (runtime / "bin").mkdir(parents=True)
    (runtime / "lib").mkdir()
    shutil.copy2(HOST_INFO, app / "Contents/Info.plist")
    (resources / "notesctl-capability-python-path").write_text(
        (python_resource or str(Path(sys.executable).resolve())) + "\n",
        encoding="utf-8",
    )
    socket_path = socket_path or tmp_path / "broker.sock"
    (resources / "notesctl-read-broker-socket-path").write_text(
        (socket_resource or str(socket_path)) + "\n",
        encoding="utf-8",
    )
    if python_resource == "bundled":
        runner = executable.parent / "NotesCTL Python Runtime"
        runner.write_text("#!/bin/sh\nexit 70\n", encoding="utf-8")
        runner.chmod(0o755)
    command = [
        "/usr/bin/xcrun",
        "swiftc",
        "-O",
        "-framework",
        "Foundation",
        "-framework",
        "AppKit",
        "-framework",
        "CoreServices",
        "-framework",
        "Speech",
        "-framework",
        "Security",
    ]
    if testing:
        command += ["-D", "NOTESCTL_TESTING"]
    command += ["-D", "CAPABILITY_HOST"]
    command += [
        "-Xlinker",
        "-sectcreate",
        "-Xlinker",
        "__TEXT",
        "-Xlinker",
        "__nctl_pyz",
        "-Xlinker",
        str(archive),
        "-o",
        str(executable),
        str(HOST_SOURCE),
    ]
    subprocess.run(command, check=True, capture_output=True, text=True)
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
        check=True,
        capture_output=True,
        text=True,
    )
    return app, socket_path


def _signed_link_service(tmp_path: Path) -> Path:
    archive = _archive(tmp_path, "link-service")
    app = tmp_path / "NotesCTL Link Service.app"
    executable = app / "Contents/MacOS/NotesCTL Link Service"
    resources = app / "Contents/Resources"
    executable.parent.mkdir(parents=True)
    resources.mkdir()
    shutil.copy2(LINK_INFO, app / "Contents/Info.plist")
    (resources / "notesctl-capability-python-path").write_text(
        str(Path(sys.executable).resolve()) + "\n", encoding="utf-8"
    )
    (resources / "notesctl-read-broker-socket-path").write_text(
        str(tmp_path / "broker.sock") + "\n", encoding="utf-8"
    )
    (resources / "notesctl-resolver-active-marker-path").write_text(
        str(tmp_path / "resolver-active") + "\n", encoding="utf-8"
    )
    subprocess.run(
        [
            "/usr/bin/xcrun",
            "swiftc",
            "-O",
            "-D",
            "LINK_SERVICE",
            "-framework",
            "Foundation",
            "-framework",
            "AppKit",
            "-framework",
            "CoreServices",
            "-framework",
            "Security",
            "-Xlinker",
            "-sectcreate",
            "-Xlinker",
            "__TEXT",
            "-Xlinker",
            "__nctl_pyz",
            "-Xlinker",
            str(archive),
            "-o",
            str(executable),
            str(HOST_SOURCE),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)],
        check=True,
        capture_output=True,
        text=True,
    )
    return app


def _cdhash(app: Path) -> str:
    result = subprocess.run(
        ["/usr/bin/codesign", "--display", "--verbose=4", str(app)],
        check=True,
        capture_output=True,
        text=True,
    )
    return next(
        line.removeprefix("CDHash=")
        for line in result.stderr.splitlines()
        if line.startswith("CDHash=")
    )


def _wait_for_path(path: Path, process: subprocess.Popen[bytes]) -> None:
    for _ in range(500):
        if path.exists():
            return
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            detail = (stderr or stdout or b"").decode("utf-8", errors="replace")
            raise AssertionError(
                f"host exited before readiness: {process.returncode}: {detail}"
            )
        time.sleep(0.01)
    raise AssertionError("host did not reach the verification barrier")


def _verification_barrier(tmp_path: Path) -> tuple[Path, subprocess.Popen[bytes], Path]:
    app, _socket = _signed_host(tmp_path, testing=True)
    executable = app / "Contents/MacOS/NotesCTL Capability Host"
    ready = tmp_path / "ready"
    resume = tmp_path / "resume"
    process = subprocess.Popen(
        [str(executable), "--test-verify-running-host", str(ready), str(resume)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_for_path(ready, process)
    return app, process, resume


def test_signed_host_runs_embedded_archive_from_unlinked_fd(tmp_path):
    with tempfile.TemporaryDirectory(prefix="nctl-host-", dir="/private/tmp") as short:
        socket_path = Path(short) / "broker.sock"
        app, socket_path = _signed_host(
            tmp_path, testing=True, socket_path=socket_path
        )
        executable = app / "Contents/MacOS/NotesCTL Capability Host"
        process = subprocess.Popen(
            [str(executable), "--run-read-broker", "--socket", str(socket_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        _wait_for_path(socket_path, process)
        assert process.poll() is None
        process.terminate()
        assert process.wait(timeout=10) in {0, 128 + 15}


def test_running_host_cdhash_accepts_its_original_signed_bundle(tmp_path):
    _app, process, resume = _verification_barrier(tmp_path)
    resume.write_text("continue", encoding="utf-8")
    assert process.wait(timeout=10) == 0


def test_running_host_cdhash_rejects_post_start_resource_tamper(tmp_path):
    app, process, resume = _verification_barrier(tmp_path)
    (app / "Contents/Resources/tampered").write_text("changed", encoding="utf-8")
    resume.write_text("continue", encoding="utf-8")
    assert process.wait(timeout=10) == 65


def test_running_host_cdhash_rejects_a_valid_post_start_resign(tmp_path):
    app, process, resume = _verification_barrier(tmp_path)
    (app / "Contents/Resources/resigned").write_text("new generation", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)],
        check=True,
        capture_output=True,
        text=True,
    )
    resume.write_text("continue", encoding="utf-8")
    assert process.wait(timeout=10) == 65


def test_signed_apps_have_distinct_roles_identities_and_scheme_ownership(tmp_path):
    host, _socket = _signed_host(tmp_path / "host")
    link = _signed_link_service(tmp_path / "link")
    host_info = plistlib.loads((host / "Contents/Info.plist").read_bytes())
    link_info = plistlib.loads((link / "Contents/Info.plist").read_bytes())

    assert host_info["CFBundleIdentifier"] == "net.macstories.notesctl.url-handler"
    assert "CFBundleURLTypes" not in host_info
    assert link_info["CFBundleIdentifier"] == "net.macstories.notesctl.link-service"
    assert link_info["CFBundleURLTypes"][0]["CFBundleURLSchemes"] == ["notesctl"]
    assert _cdhash(host) != _cdhash(link)

    host_executable = host / "Contents/MacOS/NotesCTL Capability Host"
    link_executable = link / "Contents/MacOS/NotesCTL Link Service"
    assert subprocess.run(
        [str(host_executable), "--run-resolver", "--port", "9391"], check=False
    ).returncode == 64
    assert subprocess.run(
        [str(link_executable), "--permission-status"], check=False
    ).returncode == 64

    host_strings = subprocess.run(
        ["/usr/bin/strings", str(host_executable)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    link_strings = subprocess.run(
        ["/usr/bin/strings", str(link_executable)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "--run-resolver" not in host_strings
    assert "notesctl://" not in host_strings
    assert "NOTESCTL_CAPABILITY_HOST_ACTIVE" in host_strings
    assert "NOTESCTL_CAPABILITY_HOST_APP" in host_strings
    assert "CapabilityRuntime" not in link_strings
    assert "group.com.apple.notes" not in link_strings
    assert "NOTESCTL_CAPABILITY_HOST_ACTIVE" not in link_strings
    assert "NOTESCTL_CAPABILITY_HOST_APP" not in link_strings


def test_host_expands_sealed_path_sentinels_from_the_account_home(tmp_path):
    app, _socket = _signed_host(
        tmp_path, testing=True, python_resource="bundled", socket_resource="portable-user"
    )
    executable = app / "Contents/MacOS/NotesCTL Capability Host"
    # The sentinel follows the account record, never a caller-supplied HOME.
    result = subprocess.run(
        [str(executable), "--test-resolved-resources"],
        env={**os.environ, "HOME": str(tmp_path / "other-home")},
        check=True,
        capture_output=True,
        text=True,
    )
    resolved = json.loads(result.stdout)
    account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)

    assert resolved["python"] == str(app.resolve() / "Contents/MacOS/NotesCTL Python Runtime")
    assert resolved["socket"] == str(
        account_home / "Library/Application Support/NotesCTL/read-broker.sock"
    )
    assert resolved["marker"] == ""


def test_host_refuses_to_start_with_a_caller_chosen_home(tmp_path):
    app, _socket = _signed_host(
        tmp_path, testing=True, python_resource="bundled", socket_resource="portable-user"
    )
    executable = app / "Contents/MacOS/NotesCTL Capability Host"
    # CFFIXED_USER_HOME moves Foundation's home folder even in a signed build.
    result = subprocess.run(
        [str(executable), "--test-resolved-resources"],
        env={**os.environ, "CFFIXED_USER_HOME": str(tmp_path / "other-home")},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 64
    assert result.stdout == ""

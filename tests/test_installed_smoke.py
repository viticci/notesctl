from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path

import pytest

from notesctl import VERSION
from notesctl import private as private_mod
from notesctl.cli import build_parser
from notesctl.private import PRIVATE_PROTOCOL_VERSION
from notesctl.read_broker import (
    LOCAL_COMMANDS,
    PAPER_ANALYSIS_DEST,
    PAPER_HOSTED_MODES,
    PAPER_LOCAL_MODES,
    PARAGRAPH_LINK_HOSTED_ACTIONS,
    PARAGRAPH_LINK_LOCAL_ACTIONS,
    PROTOCOL_VERSION,
)
from scripts import installed_smoke


HOST_BUNDLE_ID = "net.macstories.notesctl.url-handler"
LINK_BUNDLE_ID = "net.macstories.notesctl.link-service"


def _write_executable(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)


def _polyglot_source(source: str) -> str:
    python = str(Path(sys.executable).resolve())
    pieces: list[str] = []
    plain: list[str] = []
    for character in python:
        if character in {"'", "\\"}:
            if plain:
                pieces.append("'" + "".join(plain) + "'")
                plain.clear()
            pieces.append('"\'"' if character == "'" else '"\\\\"')
        else:
            plain.append(character)
    if plain:
        pieces.append("'" + "".join(plain) + "'")
    quoted_python = "".join(pieces)
    return f'#!/bin/sh\n"exec" {quoted_python} "-I" "-S" "$0" "$@"\n' + source


def _fake_apps(tmp_path: Path) -> tuple[Path, Path]:
    host = tmp_path / "Applications" / "NotesCTL Capability Host.app"
    link = tmp_path / "Applications" / "NotesCTL Link Service.app"
    host_executable = host / "Contents/MacOS/NotesCTL Capability Host"
    link_executable = link / "Contents/MacOS/NotesCTL Link Service"
    _write_executable(host_executable, "#!/bin/sh\nexit 0\n")
    _write_executable(link_executable, "#!/bin/sh\nexit 0\n")
    for app, identifier, schemes in (
        (host, HOST_BUNDLE_ID, []),
        (
            link,
            LINK_BUNDLE_ID,
            [
                {
                    "CFBundleURLName": LINK_BUNDLE_ID,
                    "CFBundleURLSchemes": ["notesctl"],
                }
            ],
        ),
    ):
        info = {
            "CFBundleIdentifier": identifier,
            "CFBundleExecutable": (
                "NotesCTL Capability Host" if app == host else "NotesCTL Link Service"
            ),
        }
        if schemes:
            info["CFBundleURLTypes"] = schemes
        info_path = app / "Contents/Info.plist"
        info_path.parent.mkdir(parents=True, exist_ok=True)
        info_path.write_bytes(plistlib.dumps(info))

    host_runtime = host / "Contents/Resources/capability-runtime.json"
    host_runtime.parent.mkdir(parents=True, exist_ok=True)
    (host / "Contents/Resources/CapabilityRuntime/bin").mkdir(parents=True)
    host_runtime.write_text(
        json.dumps(
            {
                "version": 4,
                "role": "capability-host",
                "python": sys.executable,
                "pythonRuntime": "embedded-pyc-archive",
                "archiveSection": "__TEXT,__nctl_pyz",
                "runtime": "CapabilityRuntime",
                "capabilityHostAppPath": host.name,
                "capabilityHostBundleIdentifier": HOST_BUNDLE_ID,
                "linkServiceAppPath": link.name,
                "linkServiceBundleIdentifier": LINK_BUNDLE_ID,
                "resolverExecutable": str(link_executable.relative_to(link.parent)),
                "helpers": ["notesctl-bridge", "notesctl-private"],
            }
        ),
        encoding="utf-8",
    )
    link_runtime = link / "Contents/Resources/link-runtime.json"
    link_runtime.parent.mkdir(parents=True, exist_ok=True)
    link_runtime.write_text(
        json.dumps(
            {
                "version": 2,
                "role": "unprivileged-link-service",
                "python": sys.executable,
                "archiveSection": "__TEXT,__nctl_pyz",
                "bundleIdentifier": LINK_BUNDLE_ID,
                "resolverExecutable": str(link_executable.relative_to(link.parent)),
                "unprivileged": True,
            }
        ),
        encoding="utf-8",
    )
    return host, link


@pytest.fixture(autouse=True)
def _simulate_native_verification_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codesign = tmp_path / "tools/codesign"
    otool = tmp_path / "tools/otool"
    _write_executable(
        codesign,
        """#!/usr/bin/env python3
import os
import sys

app = sys.argv[-1]
role = "link" if "Link Service.app" in app else "host"
if sys.argv[1:4] == ["--verify", "--deep", "--strict"]:
    raise SystemExit(1 if os.environ.get("NOTESCTL_SMOKE_BAD_SIGNATURE") == role else 0)
if sys.argv[1:3] == ["--display", "--verbose=4"]:
    if os.environ.get("NOTESCTL_SMOKE_MISSING_CDHASH") == role:
        print("Identifier=notesctl", file=sys.stderr)
        raise SystemExit(0)
    value = "a" * 40 if role == "host" else "b" * 40
    if os.environ.get("NOTESCTL_SMOKE_SAME_CDHASH") == "1":
        value = "a" * 40
    print("CDHash=" + value, file=sys.stderr)
    raise SystemExit(0)
raise SystemExit(64)
""",
    )
    _write_executable(
        otool,
        """#!/usr/bin/env python3
import os
import sys

role = "link" if "Link Service" in sys.argv[-1] else "host"
if os.environ.get("NOTESCTL_SMOKE_MISSING_SECTION") != role:
    print("  sectname __nctl_pyz")
    print("   segname __TEXT")
""",
    )
    monkeypatch.setattr(installed_smoke, "CODESIGN", codesign)
    monkeypatch.setattr(installed_smoke, "OTOOL", otool)


def _command_scope() -> dict:
    parser = build_parser()
    subparsers = next(
        action
        for action in parser._actions
        if hasattr(action, "choices") and isinstance(action.choices, dict)
    )
    commands = sorted(set(subparsers.choices) - LOCAL_COMMANDS)
    return {
        "commands": commands,
        "count": len(commands),
        "localCommands": sorted(LOCAL_COMMANDS),
        "partialCommands": {
            "paragraph-link": {
                "hostedActions": sorted(PARAGRAPH_LINK_HOSTED_ACTIONS),
                "localActions": sorted(PARAGRAPH_LINK_LOCAL_ACTIONS),
                "actionCount": len(
                    PARAGRAPH_LINK_HOSTED_ACTIONS | PARAGRAPH_LINK_LOCAL_ACTIONS
                ),
            },
            "paper": {
                "selectorDest": PAPER_ANALYSIS_DEST,
                "hostedModes": sorted(PAPER_HOSTED_MODES),
                "localModes": sorted(PAPER_LOCAL_MODES),
                "modeCount": len(PAPER_HOSTED_MODES | PAPER_LOCAL_MODES),
            },
        },
    }


def _capabilities_payload(major_version: int = 27) -> dict:
    requirements = {
        "coreDeepWrites": (None, ["notesctl-private"], []),
        "paragraphLinks": (None, ["notesctl-private"], []),
        "paperRasterRead": (None, [], []),
        "nativeTags": (
            None,
            ["notesctl-private"],
            ["add_tags", "remove_tags"],
        ),
        "smartFolders": (
            None,
            ["notesctl-private"],
            ["create_smart_folder", "delete_smart_folder"],
        ),
        "sectionLinkChips": (27, ["notesctl-private"], []),
        "paperVectorDecode": (27, ["notesctl-paperkit-decode"], []),
        "paperSVGAnalysis": (None, [], []),
        "paperAuthoring": (
            27,
            ["notesctl-private", "notesctl-paperkit-create"],
            ["add_paper"],
        ),
    }
    features = {}
    for name, (minimum, helpers, actions) in requirements.items():
        os_supported = minimum is None or major_version >= minimum
        missing_helpers = []
        if not os_supported:
            missing_helpers = [
                helper
                for helper in helpers
                if helper in {"notesctl-paperkit-decode", "notesctl-paperkit-create"}
            ]
        features[name] = {
            "available": os_supported,
            "osSupported": os_supported,
            "minimumMacOSVersion": "27.0" if minimum == 27 else None,
            "requiredHelpers": helpers,
            "missingHelpers": missing_helpers,
            "requiredActions": actions,
            "missingActions": [],
            "reason": None if os_supported else "requires_macos_27",
        }
    return {
        "status": "ok",
        "available": True,
        "runtimeOS": {
            "name": "macOS",
            "version": f"{major_version}.0",
            "majorVersion": major_version,
        },
        "features": features,
    }


@pytest.mark.parametrize("major_version", [26, 27])
def test_installed_smoke_feature_contract_matches_product_matrix(
    major_version: int,
) -> None:
    runtime = {
        "name": "macOS",
        "version": f"{major_version}.0",
        "majorVersion": major_version,
    }
    features = private_mod.feature_matrix(
        core_available=True,
        runtime=runtime,
        helper_availability={
            "notesctl-private": True,
            "notesctl-paperkit-decode": major_version >= 27,
            "notesctl-paperkit-create": major_version >= 27,
        },
        supported_actions=private_mod.REQUIRED_PRIVATE_ACTIONS,
        native_capabilities={
            "nativeTags": {"available": True},
            "smartFolders": {"available": True},
        },
    )

    assert installed_smoke._validate_feature_matrix(
        {
            "runtimeOS": runtime,
            "features": features,
        }
    ) == (
        major_version,
        "golden-gate" if major_version >= 27 else "tahoe",
    )


def test_installed_smoke_rejects_unhashable_feature_lists_as_malformed() -> None:
    capabilities = _capabilities_payload()
    capabilities["features"]["paperSVGAnalysis"]["missingHelpers"] = [{}]

    with pytest.raises(
        installed_smoke.SmokeError,
        match="reported malformed paperSVGAnalysis metadata",
    ):
        installed_smoke._validate_feature_matrix(capabilities)


def test_installed_smoke_rejects_inconsistent_runtime_version() -> None:
    capabilities = _capabilities_payload()
    capabilities["runtimeOS"]["version"] = "26.9"

    with pytest.raises(
        installed_smoke.SmokeError,
        match="reported an invalid macOS version",
    ):
        installed_smoke._validate_feature_matrix(capabilities)


def _fake_cli(tmp_path: Path) -> tuple[Path, Path]:
    script = tmp_path / "notesctl"
    log = tmp_path / "calls.jsonl"
    host, link = _fake_apps(tmp_path)
    host_executable = host / "Contents/MacOS/NotesCTL Capability Host"
    link_executable = link / "Contents/MacOS/NotesCTL Link Service"
    command_scope = json.dumps(_command_scope(), sort_keys=True)
    default_capabilities = json.dumps(_capabilities_payload(), sort_keys=True)
    link_runtime = {
        "ready": True,
        "version": 1,
        "role": "unprivileged-link-service",
        "archiveSection": "__TEXT,__nctl_pyz",
        "bundleIdentifier": LINK_BUNDLE_ID,
        "resolverExecutable": str(link_executable),
        "unprivileged": True,
    }
    link_status = {
        "status": "ok",
        "available": True,
        "name": "NotesCTL Link Service",
        "role": "link-service",
        "unprivileged": True,
        "appPath": str(link),
        "bundleIdentifier": LINK_BUNDLE_ID,
        "expectedBundleIdentifier": LINK_BUNDLE_ID,
        "schemes": ["notesctl"],
        "executable": str(link_executable),
        "executableReady": True,
        "resolverExecutable": str(link_executable),
        "resolverExecutableReady": True,
        "runtime": link_runtime,
        "urlOwnership": {
            "scheme": "notesctl",
            "role": "link-service",
            "appPath": str(link),
            "bundleIdentifier": LINK_BUNDLE_ID,
            "declared": True,
            "registered": True,
            "ready": True,
        },
        "registered": True,
        "registrationError": None,
    }
    script.write_text(
        _polyglot_source(
            """\
import hashlib
import json
import os
import sys
from pathlib import Path

LINK_STATUS = json.loads(__LINK_STATUS__)

with open(os.environ["NOTESCTL_SMOKE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args == ["--version"]:
    print("notesctl __VERSION__")
elif args == ["doctor", "--verbose", "--json"]:
    print(json.dumps({
        "status": "ok",
        "capabilityHost": {
            "available": True,
            "ready": True,
            "fullReady": True,
            "protocolVersion": __CAPABILITY_PROTOCOL__,
            "scope": "complete-protected-cli",
            "commandScope": __COMMAND_SCOPE__,
            "supportsStdin": True,
            "supportsWorkingDirectory": False,
            "launchAgent": {"configured": True, "loaded": True},
            "name": "NotesCTL Capability Host",
            "role": "capability-host",
            "appPath": __HOST_APP__,
            "bundleIdentifier": "net.macstories.notesctl.url-handler",
            "expectedBundleIdentifier": "net.macstories.notesctl.url-handler",
            "executable": __HOST_EXECUTABLE__,
            "executableReady": True,
            "installed": True,
            "identityReady": True,
            "permissionTarget": True,
        },
        "linkService": LINK_STATUS,
        "helpers": {
            "bridge": {"ready": True, "protocol": {"version": 2}},
            "private": {"ready": True, "protocol": {"version": __PRIVATE_PROTOCOL__}},
        },
    }))
elif args == ["url-handler", "--json"]:
    print(os.environ.get("NOTESCTL_SMOKE_LINK_STATUS", json.dumps(LINK_STATUS)))
elif args == ["capabilities", "--json"]:
    print(os.environ.get(
        "NOTESCTL_SMOKE_CAPABILITIES",
        __DEFAULT_CAPABILITIES__,
    ))
elif len(args) == 4 and args[:2] == ["paper", "--analyze-svg"] and args[3] == "--json":
    expected_environment = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONHOME": "/nonexistent/notesctl-hostile-python-home",
        "PYTHONPATH": "/nonexistent/notesctl-hostile-python-path",
        "NOTESCTL_CAPABILITY_HOST": "force",
    }
    if any(os.environ.get(key) != value for key, value in expected_environment.items()):
        raise SystemExit(65)
    broker_socket = os.environ.get("NOTESCTL_READ_BROKER_SOCKET")
    if not broker_socket or Path(broker_socket).exists():
        raise SystemExit(65)
    if os.environ.get("NOTESCTL_SMOKE_SVG_MODE") == "transport-fail":
        raise SystemExit(70)
    source = Path(args[2]).read_bytes()
    source_hash = hashlib.sha256(source).hexdigest()
    if os.environ.get("NOTESCTL_SMOKE_SVG_MODE") == "wrong-source":
        source_hash = "0" * 64
    analysis = {
        "analysisDigest": "sha256:" + hashlib.sha256(b"analysis\\0" + source).hexdigest(),
        "canonicalNormalizedBytes": 256,
        "classification": "safe",
        "counts": {
            "inputBytes": {"max": 1048576, "used": len(source)},
            "points": {"max": 100000, "used": 2},
            "strokes": {"max": 4096, "used": 1},
        },
        "defaultWriteAllowed": True,
        "importable": True,
        "issues": [],
        "issuesTruncated": False,
        "limits": {},
        "requiredLosses": [],
        "schemaVersion": 1,
        "source": {"bytes": len(source), "sha256": source_hash},
    }
    print(json.dumps({
        "status": "ok",
        "analysis": analysis,
        "analysisDigest": analysis["analysisDigest"],
        "requiredLosses": [],
        "importable": True,
        "defaultWriteAllowed": True,
        "canonicalNormalizedBytes": analysis["canonicalNormalizedBytes"],
        "classification": "safe",
    }))
elif len(args) == 8 and args[:5] == [
    "export", "--limit", "0", "--export-format", "markdown"
] and args[5] == "--output" and args[7] == "--json":
    if os.environ.get("NOTESCTL_CAPABILITY_HOST") != "force":
        raise SystemExit(65)
    mode = os.environ.get("NOTESCTL_SMOKE_OUTPUT_MODE", "ok")
    if mode == "transport-fail":
        raise SystemExit(70)
    output = Path(args[6])
    if mode != "file-missing":
        output.write_bytes(b"unexpected" if mode == "file-nonempty" else b"")
    print(json.dumps({"format": "markdown", "count": 0, "output": str(output)}))
elif len(args) == 6 and args[:3] == ["attachments", "--note-id", "0"] and args[3] == "--export-dir" and args[5] == "--json":
    if os.environ.get("NOTESCTL_CAPABILITY_HOST") != "force":
        raise SystemExit(65)
    mode = os.environ.get("NOTESCTL_SMOKE_OUTPUT_MODE", "ok")
    if mode == "transport-fail":
        raise SystemExit(70)
    output = Path(args[4])
    if mode != "directory-missing":
        output.mkdir()
        if mode == "directory-nonempty":
            (output / "unexpected").write_text("unexpected", encoding="utf-8")
    print("[]")
elif len(args) == 8 and args[:3] == ["export", "--note", "0"] and args[3:5] == ["--export-format", "markdown"] and args[5] == "--output" and args[7] == "--json":
    if os.environ.get("NOTESCTL_CAPABILITY_HOST") != "force":
        raise SystemExit(65)
    if os.environ.get("NOTESCTL_SMOKE_OUTPUT_MODE") == "invalid-created":
        Path(args[6]).write_bytes(b"partial")
    raise SystemExit(66)
elif args == ["recent", "--limit", "1", "--json"]:
    print(os.environ["NOTESCTL_SMOKE_RECENT"])
elif len(args) == 3 and args[0] == "show" and args[2] == "--json":
    print(os.environ.get(
        "NOTESCTL_SMOKE_SHOW",
        json.dumps({"uuid": args[1], "title": "Read only"}),
    ))
else:
    print(json.dumps({"error": args}), file=sys.stderr)
    raise SystemExit(64)
""".replace("__VERSION__", VERSION)
            .replace("__PRIVATE_PROTOCOL__", str(PRIVATE_PROTOCOL_VERSION))
            .replace("__CAPABILITY_PROTOCOL__", str(PROTOCOL_VERSION))
            .replace("__COMMAND_SCOPE__", command_scope)
            .replace("__DEFAULT_CAPABILITIES__", repr(default_capabilities))
            .replace("__LINK_STATUS__", repr(json.dumps(link_status)))
            .replace("__HOST_APP__", repr(str(host)))
            .replace("__HOST_EXECUTABLE__", repr(str(host_executable)))
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    for name in ("notesctl-editor",):
        _write_executable(
            script.with_name(name),
            _polyglot_source(
                "import argparse\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.parse_args()\n"
            ),
        )
    for name in ("notectl", "notes", "applenotes", "nctl"):
        script.with_name(name).symlink_to("notesctl")
    library_dir = tmp_path / "share/notesctl"
    library_dir.mkdir(parents=True)
    script.with_name(".notesctl-lib-dir").write_text(
        f"{library_dir}\n", encoding="utf-8"
    )
    return script, log


def test_installed_smoke_uses_only_documented_read_commands(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", json.dumps([{"uuid": "NOTE-UUID"}]))

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    output = capsys.readouterr().out
    payload = json.loads(output)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert code == 0
    assert payload["status"] == "ok"
    assert payload["privateProtocol"] == PRIVATE_PROTOCOL_VERSION
    assert payload["capabilityHostProtocol"] == PROTOCOL_VERSION
    assert payload["capabilityHostProtocol"] == PROTOCOL_VERSION
    assert payload["capabilityHostAutoStart"] is True
    assert payload["capabilityHostScope"] == "complete-protected-cli"
    assert payload["capabilityHostCommandCount"] == _command_scope()["count"]
    assert payload["capabilityHostLocalCommands"] == sorted(LOCAL_COMMANDS)
    assert (
        payload["capabilityHostPartialCommands"] == _command_scope()["partialCommands"]
    )
    assert payload["capabilityHostRole"] == "capability-host"
    assert payload["linkServiceRole"] == "link-service"
    assert payload["linkServiceReady"] is True
    assert payload["linkServiceUnprivileged"] is True
    assert payload["strictSignaturesVerified"] is True
    assert payload["distinctCDHashesVerified"] is True
    assert payload["embeddedArchivesVerified"] is True
    assert payload["runtimeRolesVerified"] is True
    assert payload["retiredPaperKitLibraryAbsent"] is True
    assert payload["descriptorOutputTransportVerified"] is True
    assert payload["capabilityFeatureCount"] == 9
    assert payload["capabilityFeaturePlatform"] == "golden-gate"
    assert payload["capabilityRuntimeMajorVersion"] == 27
    assert payload["svgAnalysisCallerLocal"] is True
    assert payload["recentShape"] == "array"
    assert payload["showVerified"] is True
    assert "showReference" not in payload
    assert "NOTE-UUID" not in output
    assert "a" * 40 not in output
    assert "b" * 40 not in output
    assert str(tmp_path / "Applications") not in output
    assert calls[:6] == [["--version"]] * 6
    assert calls[6:9] == [
        ["doctor", "--verbose", "--json"],
        ["url-handler", "--json"],
        ["capabilities", "--json"],
    ]
    assert calls[9][:2] == ["paper", "--analyze-svg"]
    assert calls[9][-1] == "--json"
    assert calls[10][:6] == [
        "export",
        "--limit",
        "0",
        "--export-format",
        "markdown",
        "--output",
    ]
    assert calls[10][-1] == "--json"
    assert calls[11][:4] == ["attachments", "--note-id", "0", "--export-dir"]
    assert calls[11][-1] == "--json"
    assert calls[12][:6] == [
        "export",
        "--note",
        "0",
        "--export-format",
        "markdown",
        "--output",
    ]
    assert calls[12][-1] == "--json"
    assert calls[13:] == [
        ["recent", "--limit", "1", "--json"],
        ["show", "NOTE-UUID", "--json"],
    ]
    assert not any(
        "notesctl-installed-smoke-" in value
        for value in payload.values()
        if isinstance(value, str)
    )


def test_installed_smoke_derives_and_verifies_the_pinned_client_python(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(["--cli", str(cli), "--json"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["python"] == str(
        Path(sys.executable).resolve()
    )

    unexpected = tmp_path / "unexpected-python"
    unexpected.write_bytes(Path(sys.executable).read_bytes())
    unexpected.chmod(0o755)
    code = installed_smoke.main(
        ["--python", str(unexpected), "--cli", str(cli), "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "installed launchers pin" in payload["message"]


def test_installed_smoke_cleans_its_descriptor_probe_scratch(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    real_temporary_directory = installed_smoke.tempfile.TemporaryDirectory

    def temporary_directory(*, prefix: str):
        return real_temporary_directory(prefix=prefix, dir=scratch_root)

    monkeypatch.setattr(
        installed_smoke.tempfile, "TemporaryDirectory", temporary_directory
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert list(scratch_root.iterdir()) == []


def test_installed_smoke_fails_when_link_service_is_missing(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    link_executable = (
        tmp_path
        / "Applications/NotesCTL Link Service.app/Contents/MacOS/NotesCTL Link Service"
    )
    link_executable.unlink()
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "Link Service executable is missing or unsafe"
    )


def test_installed_smoke_rejects_tampered_link_service_status(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv(
        "NOTESCTL_SMOKE_LINK_STATUS",
        json.dumps({"status": "ok", "available": True, "role": "capability-host"}),
    )

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "Link Service is not ready: invalid role"
    )


def test_installed_smoke_rejects_tampered_link_runtime_role(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    runtime_path = (
        tmp_path
        / "Applications/NotesCTL Link Service.app/Contents/Resources/link-runtime.json"
    )
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    runtime["role"] = "capability-host"
    runtime_path.write_text(json.dumps(runtime), encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "Link Service runtime metadata has an incorrect role"
    )


def test_installed_smoke_rejects_tampered_link_bundle_identifier(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    info_path = tmp_path / "Applications/NotesCTL Link Service.app/Contents/Info.plist"
    info = plistlib.loads(info_path.read_bytes())
    info["CFBundleIdentifier"] = HOST_BUNDLE_ID
    info_path.write_bytes(plistlib.dumps(info))
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "Link Service Info.plist has an incorrect bundle identifier"
    )


@pytest.mark.parametrize("role", ["host", "link"])
def test_installed_smoke_requires_strict_signatures(
    tmp_path: Path, monkeypatch, capsys, role: str
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_BAD_SIGNATURE", role)

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    label = "Capability Host" if role == "host" else "Link Service"
    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        f"{label} failed strict code-signature verification"
    )


def test_installed_smoke_requires_distinct_cdhashes(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_SAME_CDHASH", "1")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "Capability Host and Link Service CDHashes are not distinct"
    )


@pytest.mark.parametrize("role", ["host", "link"])
def test_installed_smoke_requires_nonempty_cdhashes(
    tmp_path: Path, monkeypatch, capsys, role: str
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_MISSING_CDHASH", role)

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    label = "Capability Host" if role == "host" else "Link Service"
    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        f"{label} code signature has no valid CDHash"
    )


@pytest.mark.parametrize("role", ["host", "link"])
def test_installed_smoke_requires_both_embedded_archives(
    tmp_path: Path, monkeypatch, capsys, role: str
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_MISSING_SECTION", role)

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    label = "Capability Host" if role == "host" else "Link Service"
    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        f"{label} is missing the sealed Python archive section"
    )


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        (
            "transport-fail",
            "exact-file descriptor output failed through the Capability Host",
        ),
        (
            "file-missing",
            "exact-file descriptor output was not materialized safely",
        ),
        (
            "file-nonempty",
            "exact-file descriptor output was not materialized safely",
        ),
        (
            "directory-missing",
            "directory descriptor output was not materialized safely",
        ),
        (
            "directory-nonempty",
            "directory descriptor output was not materialized safely",
        ),
        (
            "invalid-created",
            "invalid-note descriptor output left a destination artifact",
        ),
    ],
)
def test_installed_smoke_rejects_broken_descriptor_transport(
    tmp_path: Path, monkeypatch, capsys, mode: str, message: str
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_OUTPUT_MODE", mode)

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"status": "error", "message": message}
    assert "notesctl-installed-smoke-" not in payload["message"]


def test_installed_smoke_rejects_an_object_recent_shape(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", json.dumps({"notes": []}))

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["status"] == "error"
    assert "top-level array" in payload["message"]


@pytest.mark.parametrize("row", [{}, {"id": True}, {"uuid": "   "}])
def test_installed_smoke_rejects_invalid_recent_references(
    tmp_path: Path, monkeypatch, capsys, row
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", json.dumps([row]))

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == "recent row omitted both uuid and id"


def test_installed_smoke_requires_capabilities_status_ok(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv(
        "NOTESCTL_SMOKE_CAPABILITIES",
        json.dumps({"status": "error", "available": True}),
    )

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == "private capabilities are unavailable"


def test_installed_smoke_accepts_tahoe_feature_gates(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv(
        "NOTESCTL_SMOKE_CAPABILITIES",
        json.dumps(_capabilities_payload(26)),
    )

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["capabilityFeatureCount"] == 9
    assert payload["capabilityFeaturePlatform"] == "tahoe"
    assert payload["capabilityRuntimeMajorVersion"] == 26


def test_installed_smoke_requires_all_nine_capability_features(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    capabilities = _capabilities_payload()
    capabilities["features"].pop("paperSVGAnalysis")
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_CAPABILITIES", json.dumps(capabilities))

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == "capabilities feature inventory is incomplete"


def test_installed_smoke_requires_golden_gate_features_available(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    capabilities = _capabilities_payload()
    capabilities["features"]["paperAuthoring"].update(
        {
            "available": False,
            "missingHelpers": ["notesctl-paperkit-create"],
            "reason": "helper_not_installed",
        }
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_CAPABILITIES", json.dumps(capabilities))

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == (
        "capabilities did not report paperAuthoring available on macOS 27"
    )


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("transport-fail", "caller-local SVG analysis failed"),
        ("wrong-source", "caller-local SVG analysis returned an invalid receipt"),
    ],
)
def test_installed_smoke_rejects_broken_caller_local_svg_analysis(
    tmp_path: Path, monkeypatch, capsys, mode: str, message: str
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")
    monkeypatch.setenv("NOTESCTL_SMOKE_SVG_MODE", mode)

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == message
    assert "notesctl-installed-smoke-svg-" not in payload["message"]


@pytest.mark.parametrize("location", ["public", "sealed"])
def test_installed_smoke_rejects_retired_paperkit_library(
    tmp_path: Path, monkeypatch, capsys, location: str
) -> None:
    cli, log = _fake_cli(tmp_path)
    if location == "public":
        library_dir = Path(
            cli.with_name(".notesctl-lib-dir").read_text(encoding="utf-8").strip()
        )
        retired = library_dir / installed_smoke.RETIRED_PAPERKIT_LIBRARY
    else:
        retired = (
            tmp_path
            / "Applications/NotesCTL Capability Host.app/Contents/Resources"
            / "CapabilityRuntime/lib"
            / installed_smoke.RETIRED_PAPERKIT_LIBRARY
        )
    retired.parent.mkdir(parents=True, exist_ok=True)
    retired.write_bytes(b"retired")
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == (
        f"retired PaperKit authoring library remains in the {location} install"
    )


def test_installed_smoke_requires_ready_read_broker(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    source = cli.read_text(encoding="utf-8")
    cli.write_text(
        source.replace(
            f'"available": True,\n            "ready": True,\n            "fullReady": True,\n            "protocolVersion": {PROTOCOL_VERSION},',
            '"available": False,\n            "ready": False,\n            "fullReady": False,\n            "protocolVersion": None,',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == "doctor did not report the capability host ready"


def test_installed_smoke_requires_full_ready_read_broker(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    cli.write_text(
        cli.read_text(encoding="utf-8").replace(
            '"fullReady": True,', '"fullReady": False,'
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "doctor did not report the capability host ready"
    )


def test_installed_smoke_rejects_legacy_working_directory_support(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    cli.write_text(
        cli.read_text(encoding="utf-8").replace(
            '"supportsWorkingDirectory": False,',
            '"supportsWorkingDirectory": True,',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == (
        "doctor did not report the capability host ready"
    )


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda scope: (
                scope["commands"].pop(),
                scope.__setitem__("count", len(scope["commands"])),
            ),
            "doctor reported an incomplete capability host command scope",
        ),
        (
            lambda scope: (
                scope["commands"].append("invented-command"),
                scope["commands"].sort(),
                scope.__setitem__("count", len(scope["commands"])),
            ),
            "doctor reported an incomplete capability host command scope",
        ),
        (
            lambda scope: scope.__setitem__("count", scope["count"] + 1),
            "doctor reported invalid capability host command count",
        ),
        (
            lambda scope: scope.__setitem__("localCommands", ["doctor", 7]),
            "doctor reported malformed capability host localCommands",
        ),
        (
            lambda scope: scope.__setitem__("partialCommands", {}),
            "doctor reported an incorrect partial command scope",
        ),
        (
            lambda scope: scope["partialCommands"]["paragraph-link"].__setitem__(
                "actionCount", 9
            ),
            "doctor reported an incorrect partial command scope",
        ),
        (
            lambda scope: scope["partialCommands"]["paragraph-link"][
                "hostedActions"
            ].append("setup"),
            "doctor reported an incorrect partial command scope",
        ),
        (
            lambda scope: scope["partialCommands"]["paper"].__setitem__(
                "selectorDest", "from_svg"
            ),
            "doctor reported an incorrect partial command scope",
        ),
        (
            lambda scope: scope["partialCommands"]["paper"]["hostedModes"].append(
                "analyze-svg"
            ),
            "doctor reported an incorrect partial command scope",
        ),
        (
            lambda scope: scope["partialCommands"]["paper"].__setitem__(
                "localModes", []
            ),
            "doctor reported an incorrect partial command scope",
        ),
        (
            lambda scope: scope["partialCommands"]["paper"].__setitem__("modeCount", 2),
            "doctor reported an incorrect partial command scope",
        ),
    ],
)
def test_installed_smoke_rejects_invalid_command_scope(
    tmp_path: Path, monkeypatch, capsys, mutate, message
) -> None:
    cli, log = _fake_cli(tmp_path)
    scope = _command_scope()
    mutate(scope)
    source = cli.read_text(encoding="utf-8")
    start = source.index('"commandScope": ') + len('"commandScope": ')
    end = source.index(',\n            "supportsStdin"', start)
    cli.write_text(
        source[:start] + repr(scope) + source[end:],
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    assert code == 1
    assert json.loads(capsys.readouterr().out)["message"] == message


def test_installed_smoke_requires_loaded_read_broker_agent(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    source = cli.read_text(encoding="utf-8")
    cli.write_text(
        source.replace(
            '"launchAgent": {"configured": True, "loaded": True},',
            '"launchAgent": {"configured": True, "loaded": False},',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["message"] == (
        "doctor did not report the capability host auto-start ready"
    )


def test_installed_smoke_rejects_malformed_protocol_data_without_traceback(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, _log = _fake_cli(tmp_path)
    source = cli.read_text(encoding="utf-8")
    cli.write_text(
        source.replace(
            '"bridge": {"ready": True, "protocol": {"version": 2}},',
            '"bridge": {"ready": True, "protocol": None},',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload == {
        "status": "error",
        "message": "doctor reported malformed bridge protocol data",
    }


def test_installed_smoke_rejects_protocol_version_mismatch(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, _log = _fake_cli(tmp_path)
    source = cli.read_text(encoding="utf-8")
    cli.write_text(
        source.replace(
            f'"private": {{"ready": True, "protocol": {{"version": {PRIVATE_PROTOCOL_VERSION}}}}},',
            '"private": {"ready": True, "protocol": {"version": 6}},',
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload == {
        "status": "error",
        "message": (
            f"doctor reported private protocol 6; expected {PRIVATE_PROTOCOL_VERSION}"
        ),
    }


def test_installed_smoke_reports_false_when_no_note_is_available(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv("NOTESCTL_SMOKE_RECENT", "[]")

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert code == 0
    assert payload["showVerified"] is False
    assert "showReference" not in payload
    assert calls[-1] == ["recent", "--limit", "1", "--json"]


def test_installed_smoke_rejects_show_for_a_different_note(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli, log = _fake_cli(tmp_path)
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))
    monkeypatch.setenv(
        "NOTESCTL_SMOKE_RECENT",
        json.dumps([{"uuid": "EXPECTED-NOTE"}]),
    )
    monkeypatch.setenv(
        "NOTESCTL_SMOKE_SHOW",
        json.dumps({"uuid": "DIFFERENT-NOTE"}),
    )

    code = installed_smoke.main(
        ["--python", sys.executable, "--cli", str(cli), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload == {
        "status": "error",
        "message": "show --json returned a different note",
    }


def test_installed_smoke_rejects_excessively_nested_json(monkeypatch) -> None:
    monkeypatch.setattr(installed_smoke, "_run", lambda _command: "{}")

    def reject_depth(_raw: str):
        raise RecursionError

    monkeypatch.setattr(installed_smoke.json, "loads", reject_depth)

    with pytest.raises(
        installed_smoke.SmokeError,
        match="doctor returned excessively nested JSON",
    ):
        installed_smoke._json(["notesctl", "doctor", "--verbose", "--json"], label="doctor")


def test_installed_smoke_rejects_invalid_json(monkeypatch) -> None:
    monkeypatch.setattr(installed_smoke, "_run", lambda _command: "not json")

    with pytest.raises(installed_smoke.SmokeError, match="returned invalid JSON"):
        installed_smoke._json(["notesctl", "doctor", "--verbose", "--json"], label="doctor")


def _layout_install(tmp_path: Path, *, socket: str = "portable-user") -> Path:
    cli, _log = _fake_cli(tmp_path)
    host = tmp_path / "Applications" / "NotesCTL Capability Host.app"
    link = tmp_path / "Applications" / "NotesCTL Link Service.app"
    cli.with_name(".notesctl-url-handler-app").write_text(f"{host}\n", encoding="utf-8")
    cli.with_name(".notesctl-link-service-app").write_text(f"{link}\n", encoding="utf-8")
    for app, resources in (
        (host, ("notesctl-read-broker-socket-path",)),
        (link, ("notesctl-read-broker-socket-path", "notesctl-resolver-active-marker-path")),
    ):
        for resource in resources:
            (app / "Contents/Resources" / resource).write_text(f"{socket}\n", encoding="utf-8")
    return cli


def test_layout_only_smoke_verifies_an_install_without_its_host(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli = _layout_install(tmp_path)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(log))

    assert installed_smoke.main(["--layout-only", "--cli", str(cli), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)

    assert result["layoutOnly"] is True
    assert set(result["sealedPathResources"].values()) == {"portable-user"}
    # Only launcher --version ran: no doctor, capabilities, or Notes reads.
    calls = {tuple(json.loads(line)) for line in log.read_text(encoding="utf-8").splitlines()}
    assert calls == {("--version",)}


def test_layout_only_smoke_rejects_a_relative_sealed_path_resource(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cli = _layout_install(tmp_path, socket="Library/read-broker.sock")
    monkeypatch.setenv("NOTESCTL_SMOKE_LOG", str(tmp_path / "calls.jsonl"))

    assert installed_smoke.main(["--layout-only", "--cli", str(cli), "--json"]) == 1
    message = json.loads(capsys.readouterr().out)["message"]
    assert "invalid notesctl-read-broker-socket-path" in message


def test_installed_smoke_rejects_absolute_paths_in_sealed_runtime_metadata(tmp_path: Path) -> None:
    host, link = _fake_apps(tmp_path)
    metadata = host / "Contents/Resources/capability-runtime.json"
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    # An absolute path names one account's install; format 4 stays relative.
    metadata.write_text(json.dumps({**payload, "linkServiceAppPath": str(link)}), encoding="utf-8")

    with pytest.raises(installed_smoke.SmokeError, match="incorrect linkServiceAppPath"):
        installed_smoke._validate_host_runtime(
            app=host,
            executable=host / "Contents/MacOS/NotesCTL Capability Host",
            link_app=link,
            link_executable=link / "Contents/MacOS/NotesCTL Link Service",
        )

#!/usr/bin/env python3
"""Read-only verification of the installed NotesCTL surface.

This intentionally calls the public CLI only. It never invokes a helper
directly and never plans or applies a mutation.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import plistlib
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from notesctl.bridge import BRIDGE_PROTOCOL_VERSION  # noqa: E402
from notesctl import capability_host, url_handler  # noqa: E402
from notesctl.cli import build_parser  # noqa: E402
from notesctl.private import PRIVATE_PROTOCOL_VERSION  # noqa: E402
from notesctl.read_broker import (  # noqa: E402
    LOCAL_COMMANDS,
    PAPER_ANALYSIS_DEST,
    PAPER_HOSTED_MODES,
    PAPER_LOCAL_MODES,
    PARAGRAPH_LINK_HOSTED_ACTIONS,
    PARAGRAPH_LINK_LOCAL_ACTIONS,
    PROTOCOL_VERSION as CAPABILITY_PROTOCOL_VERSION,
)

DEFAULT_CLI = Path("~/.local/bin/notesctl").expanduser()
CODESIGN = Path("/usr/bin/codesign")
OTOOL = Path("/usr/bin/otool")
ARCHIVE_SECTION = "__TEXT,__nctl_pyz"
CAPABILITY_RUNTIME_FILENAME = "capability-runtime.json"
CAPABILITY_RUNTIME_VERSION = 4
OUTPUT_CAPABILITY_PROTOCOL_VERSION = 5
RUNTIME_METADATA_LIMIT = 64 * 1024
_CDHASH_PATTERN = re.compile(r"(?m)^CDHash=([0-9a-fA-F]{40})$")
_SHA256_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_MACOS_VERSION_PATTERN = re.compile(r"^([0-9]+)(?:\.[0-9]+)*$")
RETIRED_PAPERKIT_LIBRARY = "libnotesctl-paperkit-create.dylib"
GOLDEN_GATE_MAJOR_VERSION = 27
FEATURE_REQUIREMENTS = {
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
    "sectionLinkChips": (GOLDEN_GATE_MAJOR_VERSION, ["notesctl-private"], []),
    "paperVectorDecode": (
        GOLDEN_GATE_MAJOR_VERSION,
        ["notesctl-paperkit-decode"],
        [],
    ),
    "paperSVGAnalysis": (None, [], []),
    "paperAuthoring": (
        GOLDEN_GATE_MAJOR_VERSION,
        ["notesctl-private", "notesctl-paperkit-create"],
        ["add_paper"],
    ),
}
FEATURE_FIELDS = frozenset(
    {
        "available",
        "osSupported",
        "minimumMacOSVersion",
        "requiredHelpers",
        "missingHelpers",
        "requiredActions",
        "missingActions",
        "reason",
    }
)
_SVG_SMOKE_SOURCE = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10" '
    b'viewBox="0 0 20 10"><path d="M2 2 L18 8" fill="none" '
    b'stroke="#123456" stroke-width="2" stroke-linecap="round" '
    b'stroke-linejoin="round"/></svg>'
)
EDITOR_LAUNCHER = "NotesCTL Editor"
# A short name that belongs to another program stays with it.
CLI_ALIASES = ("notes", "nctl")


class SmokeError(RuntimeError):
    """The installed read surface did not satisfy its contract."""


def _expected_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def _process(
    command: list[str],
    *,
    timeout: float = 120.0,
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=environment,
    )


def _run(
    command: list[str],
    *,
    timeout: float = 120.0,
    environment: dict[str, str] | None = None,
) -> str:
    proc = _process(command, timeout=timeout, environment=environment)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "no output").strip()
        raise SmokeError(f"command exited {proc.returncode}: {detail[:500]}")
    return proc.stdout


def _hostile_launcher_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONHOME": "/nonexistent/notesctl-hostile-python-home",
            "PYTHONPATH": "/nonexistent/notesctl-hostile-python-path",
        }
    )
    return environment


def _polyglot_quote(value: str) -> str:
    pieces: list[str] = []
    plain: list[str] = []

    def flush_plain() -> None:
        if plain:
            pieces.append("'" + "".join(plain) + "'")
            plain.clear()

    for character in value:
        if character == "'":
            flush_plain()
            pieces.append('"\'"')
        elif character == "\\":
            flush_plain()
            pieces.append('"\\\\"')
        else:
            plain.append(character)
    flush_plain()
    return "".join(pieces)


def _pinned_launcher_python(launcher: Path) -> Path:
    try:
        with launcher.open(encoding="utf-8", newline="") as handle:
            shebang = handle.readline().removesuffix("\n")
            command = handle.readline().removesuffix("\n")
    except (OSError, UnicodeError) as exc:
        raise SmokeError(f"installed launcher cannot be read: {launcher}") from exc
    if shebang != "#!/bin/sh":
        raise SmokeError(
            f"installed launcher has an invalid polyglot shebang: {launcher}"
        )
    try:
        arguments = shlex.split(command, posix=True)
    except ValueError as exc:
        raise SmokeError(
            f"installed launcher has invalid shell quoting: {launcher}"
        ) from exc
    if (
        len(arguments) != 6
        or arguments[:1] != ["exec"]
        or arguments[2:]
        != [
            "-I",
            "-S",
            "$0",
            "$@",
        ]
    ):
        raise SmokeError(
            f"installed launcher has an invalid interpreter contract: {launcher}"
        )
    pinned = arguments[1]
    expected_command = f'"exec" {_polyglot_quote(pinned)} "-I" "-S" "$0" "$@"'
    try:
        canonical = os.path.realpath(pinned)
    except (OSError, ValueError) as exc:
        raise SmokeError(
            f"installed launcher has an invalid interpreter path: {launcher}"
        ) from exc
    if (
        command != expected_command
        or not Path(pinned).is_absolute()
        or pinned != canonical
        or pinned != pinned.strip()
    ):
        raise SmokeError(
            f"installed launcher has a non-canonical interpreter line: {launcher}"
        )
    return Path(pinned)


def _private_dir(cli: Path) -> Path:
    """NotesCTL's private folder, from the path install.sh wrote into the command."""
    try:
        match = re.search(r"^INSTALLED_LIBRARY = (.+)$", cli.read_text(encoding="utf-8"), re.MULTILINE)
        private = Path(ast.literal_eval(match.group(1))) if match else None
    except (OSError, UnicodeError, ValueError, SyntaxError, TypeError) as exc:
        raise SmokeError(f"installed launcher names no private folder: {cli}") from exc
    if private is None or not private.is_absolute() or private.is_symlink() or not private.is_dir():
        raise SmokeError("NotesCTL's private folder is missing or unsafe")
    return private


def _validate_installed_launchers(
    cli: Path,
    *,
    expected_version: str,
    expected_python: Path | None,
) -> Path:
    bin_dir = cli.parent
    canonical_cli = bin_dir / "notesctl"
    if cli.resolve() != canonical_cli.resolve():
        raise SmokeError(
            "installed CLI does not resolve to the canonical notesctl launcher"
        )
    environment = _hostile_launcher_environment()
    pinned_python: Path | None = None

    for launcher in (canonical_cli, _private_dir(canonical_cli) / EDITOR_LAUNCHER):
        name = launcher.name
        if launcher.is_symlink() or not launcher.is_file():
            raise SmokeError(f"installed launcher is missing or unsafe: {launcher}")
        if not os.access(launcher, os.X_OK):
            raise SmokeError(f"installed launcher is not executable: {launcher}")
        launcher_python = _pinned_launcher_python(launcher)
        if pinned_python is None:
            pinned_python = launcher_python
        elif launcher_python != pinned_python:
            raise SmokeError("installed launchers do not share one pinned interpreter")
        arguments = ["--version"] if name == "notesctl" else ["--help"]
        output = _run([str(launcher), *arguments], environment=environment)
        if name == "notesctl" and output.strip() != f"notesctl {expected_version}":
            raise SmokeError("canonical launcher returned the wrong version")

    for name in CLI_ALIASES:
        alias = bin_dir / name
        if not alias.exists() and not alias.is_symlink():
            raise SmokeError(f"installed alias is missing: {alias}")
        if not alias.is_symlink() or alias.readlink() != Path("notesctl"):
            continue
        output = _run([str(alias), "--version"], environment=environment)
        if output.strip() != f"notesctl {expected_version}":
            raise SmokeError(f"installed alias returned the wrong version: {alias}")

    if pinned_python is None:
        raise SmokeError("installed launcher inventory is empty")
    if expected_python is not None:
        expected = Path(os.path.realpath(expected_python))
        if pinned_python != expected:
            raise SmokeError(
                f"installed launchers pin {pinned_python}, expected {expected}"
            )
    if not pinned_python.is_file() or not os.access(pinned_python, os.X_OK):
        raise SmokeError(f"pinned Python interpreter is unavailable: {pinned_python}")
    return pinned_python


def _json(
    command: list[str],
    *,
    label: str,
    environment: dict[str, str] | None = None,
    sanitized_failure: str | None = None,
) -> Any:
    if sanitized_failure is not None:
        try:
            proc = _process(command, environment=environment)
        except subprocess.TimeoutExpired as exc:
            raise SmokeError(f"{label} timed out") from exc
        if proc.returncode != 0:
            raise SmokeError(sanitized_failure)
        raw = proc.stdout
    elif environment is None:
        raw = _run(command)
    else:
        raw = _run(command, environment=environment)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SmokeError(f"{label} returned invalid JSON: {exc}") from exc
    except RecursionError as exc:
        raise SmokeError(f"{label} returned excessively nested JSON") from exc


def _helper_protocol_version(
    helpers: dict[str, Any], *, name: str, expected: int
) -> int:
    helper = helpers.get(name)
    if not isinstance(helper, dict) or helper.get("ready") is not True:
        raise SmokeError(f"doctor did not report {name} ready")
    protocol = helper.get("protocol")
    if not isinstance(protocol, dict):
        raise SmokeError(f"doctor reported malformed {name} protocol data")
    version = protocol.get("version")
    if type(version) is not int:
        raise SmokeError(f"doctor reported malformed {name} protocol version")
    if version != expected:
        raise SmokeError(
            f"doctor reported {name} protocol {version}; expected {expected}"
        )
    return version


def _expected_command_scope() -> tuple[list[str], list[str], dict[str, Any]]:
    parser = build_parser()
    subparsers = next(
        action
        for action in parser._actions
        if hasattr(action, "choices") and isinstance(action.choices, dict)
    )
    paragraph_actions = sorted(
        PARAGRAPH_LINK_HOSTED_ACTIONS | PARAGRAPH_LINK_LOCAL_ACTIONS
    )
    partial_commands = {
        "paragraph-link": {
            "hostedActions": sorted(PARAGRAPH_LINK_HOSTED_ACTIONS),
            "localActions": sorted(PARAGRAPH_LINK_LOCAL_ACTIONS),
            "actionCount": len(paragraph_actions),
        },
        "paper": {
            "selectorDest": PAPER_ANALYSIS_DEST,
            "hostedModes": sorted(PAPER_HOSTED_MODES),
            "localModes": sorted(PAPER_LOCAL_MODES),
            "modeCount": len(PAPER_HOSTED_MODES | PAPER_LOCAL_MODES),
        },
    }
    return (
        sorted(set(subparsers.choices) - LOCAL_COMMANDS),
        sorted(LOCAL_COMMANDS),
        partial_commands,
    )


def _validated_command_scope(
    value: object,
) -> tuple[list[str], list[str], dict[str, Any]]:
    if not isinstance(value, dict):
        raise SmokeError("doctor reported malformed capability host command scope")
    commands = value.get("commands")
    local_commands = value.get("localCommands")
    partial_commands = value.get("partialCommands")
    count = value.get("count")
    for label, items in (("commands", commands), ("localCommands", local_commands)):
        if (
            not isinstance(items, list)
            or any(
                not isinstance(item, str) or not item or item != item.strip()
                for item in items
            )
            or items != sorted(set(items))
        ):
            raise SmokeError(f"doctor reported malformed capability host {label}")
    if type(count) is not int or count != len(commands):
        raise SmokeError("doctor reported invalid capability host command count")
    expected_commands, expected_local, expected_partial = _expected_command_scope()
    if commands != expected_commands:
        raise SmokeError("doctor reported an incomplete capability host command scope")
    if local_commands != expected_local:
        raise SmokeError("doctor reported an incorrect local command scope")
    if partial_commands != expected_partial:
        raise SmokeError("doctor reported an incorrect partial command scope")
    return commands, local_commands, partial_commands


def _path_from_status(status_payload: dict[str, Any], *, key: str, label: str) -> Path:
    raw = status_payload.get(key)
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise SmokeError(f"{label} reported an invalid {key}")
    path = Path(raw)
    if not path.is_absolute():
        raise SmokeError(f"{label} reported a non-absolute {key}")
    return path


def _read_plist(path: Path, *, label: str) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file():
            raise SmokeError(f"{label} Info.plist is missing or unsafe")
        payload = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException) as exc:
        raise SmokeError(f"{label} Info.plist is invalid") from exc
    if not isinstance(payload, dict):
        raise SmokeError(f"{label} Info.plist is not a dictionary")
    return payload


def _read_runtime_metadata(path: Path, *, label: str) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file():
            raise SmokeError(f"{label} runtime metadata is missing or unsafe")
        if path.stat().st_size > RUNTIME_METADATA_LIMIT:
            raise SmokeError(f"{label} runtime metadata exceeds its safety limit")
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SmokeError(f"{label} runtime metadata is invalid") from exc
    if not isinstance(payload, dict):
        raise SmokeError(f"{label} runtime metadata is not an object")
    return payload


def _validate_app_identity(
    status_payload: dict[str, Any],
    *,
    label: str,
    role: str,
    bundle_identifier: str,
    executable_name: str,
) -> tuple[Path, Path]:
    if status_payload.get("role") != role:
        raise SmokeError(f"{label} reported an incorrect role")
    if (
        status_payload.get("bundleIdentifier") != bundle_identifier
        or status_payload.get("expectedBundleIdentifier") != bundle_identifier
    ):
        raise SmokeError(f"{label} reported an incorrect bundle identifier")
    app = _path_from_status(status_payload, key="appPath", label=label)
    executable = _path_from_status(status_payload, key="executable", label=label)
    expected_executable = app / "Contents/MacOS" / executable_name
    if executable != expected_executable:
        raise SmokeError(f"{label} reported an incorrect executable identity")
    if app.is_symlink() or not app.is_dir():
        raise SmokeError(f"{label} app bundle is missing or unsafe")
    if executable.is_symlink() or not executable.is_file():
        raise SmokeError(f"{label} executable is missing or unsafe")
    if not os.access(executable, os.X_OK):
        raise SmokeError(f"{label} executable is not executable")
    info = _read_plist(app / "Contents/Info.plist", label=label)
    if info.get("CFBundleIdentifier") != bundle_identifier:
        raise SmokeError(f"{label} Info.plist has an incorrect bundle identifier")
    schemes = {
        scheme
        for entry in info.get("CFBundleURLTypes", [])
        if isinstance(entry, dict)
        for scheme in entry.get("CFBundleURLSchemes", [])
        if isinstance(scheme, str)
    }
    if role == "link-service" and "notesctl" not in schemes:
        raise SmokeError("Link Service Info.plist does not own notesctl URLs")
    if role == "capability-host" and "notesctl" in schemes:
        raise SmokeError("Capability Host Info.plist still owns notesctl URLs")
    return app, executable


def _strict_signature_and_cdhash(app: Path, *, label: str) -> str:
    verified = _process(
        [str(CODESIGN), "--verify", "--deep", "--strict", str(app)],
        timeout=30,
    )
    if verified.returncode != 0:
        raise SmokeError(f"{label} failed strict code-signature verification")
    displayed = _process(
        [str(CODESIGN), "--display", "--verbose=4", str(app)],
        timeout=30,
    )
    if displayed.returncode != 0:
        raise SmokeError(f"{label} code-signature identity is unavailable")
    match = _CDHASH_PATTERN.search(displayed.stderr + "\n" + displayed.stdout)
    if match is None:
        raise SmokeError(f"{label} code signature has no valid CDHash")
    return match.group(1).lower()


def _verify_archive_section(executable: Path, *, label: str) -> None:
    inspected = _process([str(OTOOL), "-l", str(executable)], timeout=30)
    if inspected.returncode != 0:
        raise SmokeError(f"{label} embedded archive could not be inspected")
    if (
        re.search(
            r"(?m)^\s*sectname __nctl_pyz\s*$\n^\s*segname __TEXT\s*$",
            inspected.stdout,
        )
        is None
    ):
        raise SmokeError(f"{label} is missing the sealed Python archive section")


def _validate_bundled_python(app: Path, python: object) -> None:
    runner = app / "Contents/MacOS/NotesCTL Python Runtime"
    # "bundled" names the fixed runtime inside the app itself.
    if python != "bundled":
        raise SmokeError("Bundled Python entry point is outside its app")
    _verify_archive_section(runner, label="Fixed Python runtime")
    result = _process([str(runner), "--runtime-info"], timeout=30)
    if result.returncode != 0:
        raise SmokeError("Bundled Python diagnostic failed")
    try:
        info = json.loads(result.stdout)
        lock = json.loads((app / "Contents/Resources/Python/runtime.json").read_text())
        paths = info["paths"]
        valid = (
            info["kind"] == "bundled-cpython"
            and info["version"] == lock["version"]
            and info["isolated"] is True
            and bool(paths)
            and all(Path(path).resolve().is_relative_to((app / "Contents/Resources/Python").resolve()) for path in paths)
        )
    except (KeyError, TypeError, ValueError, OSError):
        valid = False
    if not valid:
        raise SmokeError("Bundled Python version or isolated library paths changed")


def _validate_host_runtime(
    *, app: Path, executable: Path, link_app: Path, link_executable: Path
) -> str:
    payload = _read_runtime_metadata(
        app / "Contents/Resources" / CAPABILITY_RUNTIME_FILENAME,
        label="Capability Host",
    )
    expected = {
        "version": CAPABILITY_RUNTIME_VERSION,
        "role": "capability-host",
        "archiveSection": ARCHIVE_SECTION,
        "runtime": "CapabilityRuntime",
        "capabilityHostBundleIdentifier": capability_host.BUNDLE_ID,
        "linkServiceBundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise SmokeError(f"Capability Host runtime metadata has an incorrect {key}")
    # Format 4 stores paths relative to the folder that holds the apps.
    for key, value in (
        ("capabilityHostAppPath", app),
        ("linkServiceAppPath", link_app),
        ("resolverExecutable", link_executable),
    ):
        if url_handler.runtime_metadata_path(app, payload.get(key)) != value:
            raise SmokeError(f"Capability Host runtime metadata has an incorrect {key}")
    helpers = payload.get("helpers")
    if (
        not isinstance(helpers, list)
        or "notesctl-private" not in helpers
        or "notesctl-pasteboard" in helpers
    ):
        raise SmokeError("Capability Host runtime metadata has unsafe helpers")
    if executable != app / "Contents/MacOS" / capability_host.EXECUTABLE_NAME:
        raise SmokeError("Capability Host runtime executable identity changed")
    runtime_python = payload.get("python")
    if (
        not isinstance(runtime_python, str)
        or not runtime_python
        or "\0" in runtime_python
        or not (runtime_python == "bundled" or Path(runtime_python).is_absolute())
    ):
        raise SmokeError("Capability Host runtime metadata has an invalid python")
    if payload.get("pythonRuntime") == "bundled-cpython":
        _validate_bundled_python(app, runtime_python)
    elif payload.get("pythonRuntime") != "embedded-pyc-archive":
        raise SmokeError("Capability Host has an unknown Python runtime")
    return runtime_python


def _validate_link_runtime(
    *, app: Path, executable: Path, expected_python: str
) -> None:
    payload = _read_runtime_metadata(
        app / "Contents/Resources" / url_handler.LINK_RUNTIME_FILENAME,
        label="Link Service",
    )
    expected = {
        "version": url_handler.LINK_RUNTIME_VERSION,
        "role": "unprivileged-link-service",
        "archiveSection": ARCHIVE_SECTION,
        "bundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
        "unprivileged": True,
    }
    for key, value in expected.items():
        if payload.get(key) != value:
            raise SmokeError(f"Link Service runtime metadata has an incorrect {key}")
    if url_handler.runtime_metadata_path(app, payload.get("resolverExecutable")) != executable:
        raise SmokeError("Link Service runtime metadata has an incorrect resolverExecutable")
    if payload.get("pythonRuntime") == "bundled-cpython":
        _validate_bundled_python(app, payload.get("python"))
    elif payload.get("python") != expected_python:
        raise SmokeError("Link Service runtime metadata has an incorrect python")


def _validate_feature_matrix(capabilities: dict[str, Any]) -> tuple[int, str]:
    runtime = capabilities.get("runtimeOS")
    if not isinstance(runtime, dict) or runtime.get("name") != "macOS":
        raise SmokeError("capabilities reported an invalid runtime OS")
    major_version = runtime.get("majorVersion")
    version = runtime.get("version")
    version_match = (
        _MACOS_VERSION_PATTERN.fullmatch(version) if isinstance(version, str) else None
    )
    if (
        type(major_version) is not int
        or major_version < 26
        or version_match is None
        or int(version_match.group(1)) != major_version
    ):
        raise SmokeError("capabilities reported an invalid macOS version")

    features = capabilities.get("features")
    if not isinstance(features, dict) or set(features) != set(FEATURE_REQUIREMENTS):
        raise SmokeError("capabilities feature inventory is incomplete")

    for name, (
        minimum,
        required_helpers,
        required_actions,
    ) in FEATURE_REQUIREMENTS.items():
        feature = features.get(name)
        if not isinstance(feature, dict) or set(feature) != FEATURE_FIELDS:
            raise SmokeError(f"capabilities reported malformed {name} metadata")
        if (
            type(feature.get("available")) is not bool
            or type(feature.get("osSupported")) is not bool
            or feature.get("requiredHelpers") != required_helpers
            or feature.get("requiredActions") != required_actions
        ):
            raise SmokeError(f"capabilities reported malformed {name} metadata")

        missing_helpers = feature.get("missingHelpers")
        missing_actions = feature.get("missingActions")
        if (
            not isinstance(missing_helpers, list)
            or any(not isinstance(helper, str) for helper in missing_helpers)
            or len(missing_helpers) != len(set(missing_helpers))
            or any(helper not in required_helpers for helper in missing_helpers)
            or not isinstance(missing_actions, list)
            or any(not isinstance(action, str) for action in missing_actions)
            or len(missing_actions) != len(set(missing_actions))
            or any(action not in required_actions for action in missing_actions)
        ):
            raise SmokeError(f"capabilities reported malformed {name} metadata")
        if "notesctl-private" in missing_helpers or missing_actions:
            raise SmokeError(f"capabilities reported incomplete {name} support")

        expected_minimum = "27.0" if minimum == GOLDEN_GATE_MAJOR_VERSION else None
        os_supported = minimum is None or major_version >= minimum
        if feature.get("minimumMacOSVersion") != expected_minimum:
            raise SmokeError(f"capabilities reported malformed {name} metadata")
        if os_supported:
            if (
                feature.get("available") is not True
                or feature.get("osSupported") is not True
                or missing_helpers
                or feature.get("reason") is not None
            ):
                raise SmokeError(
                    f"capabilities did not report {name} available on macOS {major_version}"
                )
        elif (
            feature.get("available") is not False
            or feature.get("osSupported") is not False
            or feature.get("reason") != "requires_macos_27"
        ):
            raise SmokeError(
                f"capabilities did not gate {name} on macOS {major_version}"
            )

    platform = "golden-gate" if major_version >= GOLDEN_GATE_MAJOR_VERSION else "tahoe"
    return major_version, platform


def _verify_retired_paperkit_library_absent(cli: Path, host_app: Path) -> None:
    public_library = _private_dir(cli) / RETIRED_PAPERKIT_LIBRARY
    if public_library.exists() or public_library.is_symlink():
        raise SmokeError(
            "retired PaperKit authoring library remains in the public install"
        )

    sealed_runtime = host_app / "Contents/Resources/CapabilityRuntime"
    if sealed_runtime.is_symlink() or not sealed_runtime.is_dir():
        raise SmokeError("Capability Host sealed runtime is missing or unsafe")
    if any(sealed_runtime.rglob(RETIRED_PAPERKIT_LIBRARY)):
        raise SmokeError(
            "retired PaperKit authoring library remains in the sealed install"
        )


def _probe_svg_analysis(base: list[str]) -> None:
    environment = _hostile_launcher_environment()
    environment["NOTESCTL_CAPABILITY_HOST"] = "force"
    with tempfile.TemporaryDirectory(prefix="notesctl-installed-smoke-svg-") as raw:
        scratch = Path(raw)
        source = scratch / "probe.svg"
        source.write_bytes(_SVG_SMOKE_SOURCE)
        environment["NOTESCTL_READ_BROKER_SOCKET"] = str(
            scratch / "host-must-not-be-contacted.sock"
        )
        receipt = _json(
            [*base, "paper", "--analyze-svg", str(source), "--json"],
            label="caller-local SVG analysis probe",
            environment=environment,
            sanitized_failure="caller-local SVG analysis failed",
        )

    if not isinstance(receipt, dict) or receipt.get("status") != "ok":
        raise SmokeError("caller-local SVG analysis returned an invalid receipt")
    analysis = receipt.get("analysis")
    if not isinstance(analysis, dict):
        raise SmokeError("caller-local SVG analysis returned an invalid receipt")
    expected_source_hash = hashlib.sha256(_SVG_SMOKE_SOURCE).hexdigest()
    digest = analysis.get("analysisDigest")
    source_receipt = analysis.get("source")
    counts = analysis.get("counts")
    normalized_bytes = analysis.get("canonicalNormalizedBytes")
    if (
        not isinstance(digest, str)
        or _SHA256_DIGEST_PATTERN.fullmatch(digest) is None
        or analysis.get("schemaVersion") != 1
        or analysis.get("classification") != "safe"
        or analysis.get("importable") is not True
        or analysis.get("defaultWriteAllowed") is not True
        or analysis.get("requiredLosses") != []
        or analysis.get("issues") != []
        or analysis.get("issuesTruncated") is not False
        or type(normalized_bytes) is not int
        or normalized_bytes < 1
        or normalized_bytes > 8 * 1024 * 1024
        or not isinstance(source_receipt, dict)
        or source_receipt.get("bytes") != len(_SVG_SMOKE_SOURCE)
        or source_receipt.get("sha256") != expected_source_hash
        or "drawing" in analysis
        or "drawing" in receipt
        or not isinstance(counts, dict)
    ):
        raise SmokeError("caller-local SVG analysis returned an invalid receipt")
    input_bytes = counts.get("inputBytes")
    strokes = counts.get("strokes")
    points = counts.get("points")
    if (
        not isinstance(input_bytes, dict)
        or input_bytes.get("used") != len(_SVG_SMOKE_SOURCE)
        or not isinstance(strokes, dict)
        or type(strokes.get("used")) is not int
        or strokes.get("used") < 1
        or not isinstance(points, dict)
        or type(points.get("used")) is not int
        or points.get("used") < 2
    ):
        raise SmokeError("caller-local SVG analysis returned invalid work counts")
    for key in (
        "analysisDigest",
        "requiredLosses",
        "importable",
        "defaultWriteAllowed",
        "canonicalNormalizedBytes",
        "classification",
    ):
        if receipt.get(key) != analysis.get(key):
            raise SmokeError("caller-local SVG analysis returned inconsistent metadata")


def _validate_link_service_readiness(
    doctor_link: object, link_status: object
) -> dict[str, Any]:
    if not isinstance(doctor_link, dict) or not isinstance(link_status, dict):
        raise SmokeError("Link Service status is missing")
    required = {
        "status": "ok",
        "available": True,
        "role": "link-service",
        "unprivileged": True,
        "bundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
        "expectedBundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
        "executableReady": True,
        "resolverExecutableReady": True,
        "registered": True,
    }
    for key, value in required.items():
        if link_status.get(key) != value:
            raise SmokeError(f"Link Service is not ready: invalid {key}")
        if doctor_link.get(key) != value:
            raise SmokeError(f"doctor reported inconsistent Link Service {key}")
    if doctor_link.get("appPath") != link_status.get("appPath"):
        raise SmokeError("doctor reported a different Link Service app")
    runtime = link_status.get("runtime")
    ownership = link_status.get("urlOwnership")
    if not isinstance(runtime, dict) or runtime.get("ready") is not True:
        raise SmokeError("Link Service runtime is not ready")
    if (
        not isinstance(ownership, dict)
        or ownership.get("scheme") != "notesctl"
        or ownership.get("role") != "link-service"
        or ownership.get("ready") is not True
    ):
        raise SmokeError("Link Service does not own notesctl URLs")
    if runtime != doctor_link.get("runtime"):
        raise SmokeError("doctor reported different Link Service runtime metadata")
    return link_status


def _is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _probe_output_transport(base: list[str]) -> None:
    environment = os.environ.copy()
    environment["NOTESCTL_CAPABILITY_HOST"] = "force"
    with tempfile.TemporaryDirectory(prefix="notesctl-installed-smoke-") as raw:
        scratch = Path(raw)
        exact_output = scratch / "zero-note.md"
        exported = _json(
            [
                *base,
                "export",
                "--limit",
                "0",
                "--export-format",
                "markdown",
                "--output",
                str(exact_output),
                "--json",
            ],
            label="zero-note exact-file output probe",
            environment=environment,
            sanitized_failure=(
                "exact-file descriptor output failed through the Capability Host"
            ),
        )
        if (
            not isinstance(exported, dict)
            or exported.get("format") != "markdown"
            or exported.get("count") != 0
            or exported.get("output") != str(exact_output)
        ):
            raise SmokeError("exact-file output probe returned an invalid receipt")
        if not _is_regular_file(exact_output) or exact_output.stat().st_size != 0:
            raise SmokeError("exact-file descriptor output was not materialized safely")

        asset_output = scratch / "zero-note-assets"
        attachments = _json(
            [
                *base,
                "attachments",
                "--note-id",
                "0",
                "--export-dir",
                str(asset_output),
                "--json",
            ],
            label="zero-note directory output probe",
            environment=environment,
            sanitized_failure=(
                "directory descriptor output failed through the Capability Host"
            ),
        )
        if attachments != []:
            raise SmokeError("directory output probe returned unexpected attachments")
        if (
            asset_output.is_symlink()
            or not asset_output.is_dir()
            or any(asset_output.iterdir())
        ):
            raise SmokeError("directory descriptor output was not materialized safely")

        failed_output = scratch / "invalid-note.md"
        try:
            failed = _process(
                [
                    *base,
                    "export",
                    "--note",
                    "0",
                    "--export-format",
                    "markdown",
                    "--output",
                    str(failed_output),
                    "--json",
                ],
                environment=environment,
            )
        except subprocess.TimeoutExpired as exc:
            raise SmokeError("invalid-note descriptor output probe timed out") from exc
        if failed.returncode == 0:
            raise SmokeError(
                "invalid-note descriptor output probe unexpectedly succeeded"
            )
        if failed_output.exists() or failed_output.is_symlink():
            raise SmokeError(
                "invalid-note descriptor output left a destination artifact"
            )
        unexpected = {
            entry.name
            for entry in scratch.iterdir()
            if entry not in {exact_output, asset_output}
        }
        if unexpected:
            raise SmokeError("invalid-note descriptor output left staging artifacts")


def _installed_app(cli: Path, marker: str, *, role: str, bundle_identifier: str, executable_name: str) -> dict[str, Any]:
    """Describe an installed app from the launcher's marker and its Info.plist."""
    marker_path = _private_dir(cli) / marker
    try:
        raw = marker_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise SmokeError(f"installed app marker {marker} is missing") from exc
    app = Path(raw)
    info = _read_plist(app / "Contents/Info.plist", label=role)
    return {
        "role": role,
        "appPath": str(app),
        "executable": str(app / "Contents/MacOS" / executable_name),
        "bundleIdentifier": info.get("CFBundleIdentifier"),
        "expectedBundleIdentifier": bundle_identifier,
    }


def verify_layout(*, python: Path | None, cli: Path) -> dict[str, Any]:
    """Verify an installed generation without starting its Capability Host.

    A simulated install (NOTESCTL_SKIP_LAUNCHSERVICES=1) never loads its
    services, so the live doctor and Notes reads of verify_installed cannot
    run. This checks what can be checked offline: launchers and aliases, app
    identities, sealed runtime metadata and sentinels, embedded archives,
    strict signatures with distinct CDHashes, and the retired library.
    """
    if not cli.is_file():
        raise SmokeError(f"NotesCTL launcher does not exist: {cli}")
    expected = _expected_version()
    pinned_python = _validate_installed_launchers(
        cli, expected_version=expected, expected_python=python
    )
    host_app, host_executable = _validate_app_identity(
        _installed_app(
            cli,
            ".notesctl-url-handler-app",
            role="capability-host",
            bundle_identifier=capability_host.BUNDLE_ID,
            executable_name=capability_host.EXECUTABLE_NAME,
        ),
        label="Capability Host",
        role="capability-host",
        bundle_identifier=capability_host.BUNDLE_ID,
        executable_name=capability_host.EXECUTABLE_NAME,
    )
    link_app, link_executable = _validate_app_identity(
        _installed_app(
            cli,
            ".notesctl-link-service-app",
            role="link-service",
            bundle_identifier=url_handler.LINK_SERVICE_BUNDLE_ID,
            executable_name=url_handler.LINK_SERVICE_EXECUTABLE_NAME,
        ),
        label="Link Service",
        role="link-service",
        bundle_identifier=url_handler.LINK_SERVICE_BUNDLE_ID,
        executable_name=url_handler.LINK_SERVICE_EXECUTABLE_NAME,
    )
    if host_app == link_app:
        raise SmokeError("Capability Host and Link Service identities are not split")
    runtime_python = _validate_host_runtime(
        app=host_app,
        executable=host_executable,
        link_app=link_app,
        link_executable=link_executable,
    )
    _validate_link_runtime(app=link_app, executable=link_executable, expected_python=runtime_python)
    sentinels = {}
    for app, resource in (
        (host_app, "notesctl-read-broker-socket-path"),
        (link_app, "notesctl-read-broker-socket-path"),
        (link_app, "notesctl-resolver-active-marker-path"),
    ):
        try:
            value = (app / "Contents/Resources" / resource).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            raise SmokeError(f"{app.name} is missing {resource}") from exc
        if value != "portable-user" and not Path(value).is_absolute():
            raise SmokeError(f"{app.name} has an invalid {resource}")
        sentinels[f"{app.name}/{resource}"] = value
    _verify_retired_paperkit_library_absent(cli, host_app)
    _verify_archive_section(host_executable, label="Capability Host")
    _verify_archive_section(link_executable, label="Link Service")
    host_cdhash = _strict_signature_and_cdhash(host_app, label="Capability Host")
    link_cdhash = _strict_signature_and_cdhash(link_app, label="Link Service")
    if host_cdhash == link_cdhash:
        raise SmokeError("Capability Host and Link Service CDHashes are not distinct")
    return {
        "status": "ok",
        "layoutOnly": True,
        "version": expected,
        "cli": str(cli),
        "python": str(pinned_python),
        "capabilityHost": str(host_app),
        "linkService": str(link_app),
        "pythonRuntime": runtime_python,
        "sealedPathResources": sentinels,
        "strictSignaturesVerified": True,
        "distinctCDHashesVerified": True,
        "embeddedArchivesVerified": True,
        "runtimeRolesVerified": True,
        "retiredPaperKitLibraryAbsent": True,
    }


def verify_installed(*, python: Path | None, cli: Path) -> dict[str, Any]:
    if python is not None and not python.is_file():
        raise SmokeError(f"Python interpreter does not exist: {python}")
    if not cli.is_file():
        raise SmokeError(f"NotesCTL launcher does not exist: {cli}")
    if CAPABILITY_PROTOCOL_VERSION != OUTPUT_CAPABILITY_PROTOCOL_VERSION:
        raise SmokeError(
            "installed smoke requires capability protocol 5 output descriptors"
        )

    expected = _expected_version()
    pinned_python = _validate_installed_launchers(
        cli,
        expected_version=expected,
        expected_python=python,
    )
    base = [str(cli)]
    version = _run([*base, "--version"]).strip()
    if version != f"notesctl {expected}":
        raise SmokeError(f"expected notesctl {expected}, got {version!r}")

    doctor = _json([*base, "doctor", "--verbose", "--json"], label="doctor")
    if not isinstance(doctor, dict) or doctor.get("status") != "ok":
        raise SmokeError("doctor did not report status=ok")
    broker = doctor.get("capabilityHost")
    if (
        not isinstance(broker, dict)
        or broker.get("available") is not True
        or broker.get("ready") is not True
        or broker.get("fullReady") is not True
        or broker.get("protocolVersion") != CAPABILITY_PROTOCOL_VERSION
        or broker.get("scope") != "complete-protected-cli"
        or broker.get("supportsStdin") is not True
        or broker.get("supportsWorkingDirectory") is not False
    ):
        raise SmokeError("doctor did not report the capability host ready")
    hosted_commands, local_commands, partial_commands = _validated_command_scope(
        broker.get("commandScope")
    )
    broker_agent = broker.get("launchAgent")
    if (
        not isinstance(broker_agent, dict)
        or broker_agent.get("configured") is not True
        or broker_agent.get("loaded") is not True
    ):
        raise SmokeError("doctor did not report the capability host auto-start ready")

    host_app, host_executable = _validate_app_identity(
        broker,
        label="Capability Host",
        role="capability-host",
        bundle_identifier=capability_host.BUNDLE_ID,
        executable_name=capability_host.EXECUTABLE_NAME,
    )
    link_status = _validate_link_service_readiness(
        doctor.get("linkService"),
        _json([*base, "url-handler", "--json"], label="url-handler"),
    )
    link_app, link_executable = _validate_app_identity(
        link_status,
        label="Link Service",
        role="link-service",
        bundle_identifier=url_handler.LINK_SERVICE_BUNDLE_ID,
        executable_name=url_handler.LINK_SERVICE_EXECUTABLE_NAME,
    )
    if host_app == link_app or host_executable == link_executable:
        raise SmokeError("Capability Host and Link Service identities are not split")

    runtime_python = _validate_host_runtime(
        app=host_app,
        executable=host_executable,
        link_app=link_app,
        link_executable=link_executable,
    )
    _validate_link_runtime(
        app=link_app,
        executable=link_executable,
        expected_python=runtime_python,
    )
    _verify_retired_paperkit_library_absent(cli, host_app)
    _verify_archive_section(host_executable, label="Capability Host")
    _verify_archive_section(link_executable, label="Link Service")
    host_cdhash = _strict_signature_and_cdhash(host_app, label="Capability Host")
    link_cdhash = _strict_signature_and_cdhash(link_app, label="Link Service")
    if host_cdhash == link_cdhash:
        raise SmokeError("Capability Host and Link Service CDHashes are not distinct")

    helpers = doctor.get("helpers")
    if not isinstance(helpers, dict):
        raise SmokeError("doctor omitted helper status")
    bridge_protocol = _helper_protocol_version(
        helpers, name="bridge", expected=BRIDGE_PROTOCOL_VERSION
    )
    private_protocol = _helper_protocol_version(
        helpers, name="private", expected=PRIVATE_PROTOCOL_VERSION
    )

    capabilities = _json([*base, "capabilities", "--json"], label="capabilities")
    if (
        not isinstance(capabilities, dict)
        or capabilities.get("status") != "ok"
        or capabilities.get("available") is not True
    ):
        raise SmokeError("private capabilities are unavailable")
    runtime_major, feature_platform = _validate_feature_matrix(capabilities)

    _probe_svg_analysis(base)

    _probe_output_transport(base)

    recent = _json([*base, "recent", "--limit", "1", "--json"], label="recent")
    if not isinstance(recent, list):
        raise SmokeError("recent --json must return a top-level array")

    show_verified = False
    if recent:
        row = recent[0]
        if not isinstance(row, dict):
            raise SmokeError("recent returned a non-object row")
        raw_reference = row.get("uuid") or row.get("id")
        valid_reference = (
            isinstance(raw_reference, str) and bool(raw_reference.strip())
        ) or (type(raw_reference) is int and raw_reference > 0)
        if not valid_reference:
            raise SmokeError("recent row omitted both uuid and id")
        show_reference = str(raw_reference)
        shown = _json([*base, "show", show_reference, "--json"], label="show")
        if not isinstance(shown, dict):
            raise SmokeError("show --json must return one object")
        shown_reference = shown.get("uuid") or shown.get("id")
        if str(shown_reference) != show_reference:
            raise SmokeError("show --json returned a different note")
        show_verified = True

    return {
        "status": "ok",
        "version": expected,
        "cli": str(cli),
        "python": str(pinned_python),
        "bridgeProtocol": bridge_protocol,
        "privateProtocol": private_protocol,
        "capabilityHostProtocol": CAPABILITY_PROTOCOL_VERSION,
        "capabilityHostAutoStart": True,
        "capabilityHostScope": broker.get("scope"),
        "capabilityHostCommandCount": len(hosted_commands),
        "capabilityHostLocalCommands": local_commands,
        "capabilityHostPartialCommands": partial_commands,
        "capabilityHostRole": "capability-host",
        "linkServiceRole": "link-service",
        "linkServiceReady": True,
        "linkServiceUnprivileged": True,
        "strictSignaturesVerified": True,
        "distinctCDHashesVerified": True,
        "embeddedArchivesVerified": True,
        "runtimeRolesVerified": True,
        "retiredPaperKitLibraryAbsent": True,
        "descriptorOutputTransportVerified": True,
        "capabilitiesAvailable": True,
        "capabilityFeatureCount": len(FEATURE_REQUIREMENTS),
        "capabilityFeaturePlatform": feature_platform,
        "capabilityRuntimeMajorVersion": runtime_major,
        "svgAnalysisCallerLocal": True,
        "recentShape": "array",
        "showVerified": show_verified,
        "readOnly": True,
    }


def _run_mcp_smoke() -> dict[str, Any]:
    script = ROOT / "scripts" / "mcp_smoke.py"
    if not script.is_file():
        raise SmokeError("scripts/mcp_smoke.py is missing")
    completed = subprocess.run(
        [sys.executable, str(script), "--json"],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    if completed.returncode != 0:
        try:
            payload = json.loads(completed.stdout)
            message = str(payload.get("message") or completed.stderr.strip())
        except json.JSONDecodeError:
            message = completed.stderr.strip() or completed.stdout.strip()
        raise SmokeError(f"mcp smoke failed: {message}")
    payload = json.loads(completed.stdout)
    if not isinstance(payload, dict):
        raise SmokeError("mcp smoke returned a non-object receipt")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Verify the installed NotesCTL split app identities, signatures, sealed "
            "runtimes, retired-library absence, descriptor output transport, exact "
            "feature matrix, caller-local SVG analysis, recent array shape, and one "
            "show read without mutating Notes."
        )
    )
    parser.add_argument("--cli", type=Path, default=DEFAULT_CLI)
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help=(
            "Expected Python interpreter pinned by the installed launchers "
            "(default: derive it from the launchers)"
        ),
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Also run scripts/mcp_smoke.py when that script exists.",
    )
    parser.add_argument(
        "--layout-only",
        action="store_true",
        help=(
            "Verify the installed files and signatures without the running "
            "Capability Host (for simulated installs)."
        ),
    )
    args = parser.parse_args(argv)

    try:
        verify = verify_layout if args.layout_only else verify_installed
        result = verify(
            python=args.python.expanduser() if args.python is not None else None,
            cli=args.cli.expanduser(),
        )
        if args.mcp:
            result["mcp"] = _run_mcp_smoke()
    except (OSError, SmokeError, subprocess.TimeoutExpired) as exc:
        if args.json:
            print(json.dumps({"status": "error", "message": str(exc)}, indent=2))
        else:
            print(f"installed smoke failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    elif args.layout_only:
        print(f"installed NotesCTL layout is valid (version {result['version']})")
    else:
        print(
            "installed NotesCTL is healthy and read-only smoke passed "
            f"(version {result['version']}, protocols "
            f"{result['bridgeProtocol']}/{result['privateProtocol']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Select a developer toolchain that exposes NotesCTL's PaperKit API floor."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


SCHEMA_VERSION = 1
REQUIRED_APIS = ("ShapeMarkup", "Markup", "PaperMarkup.subelements")
PROBE_SOURCE = """\
import PaperKit

@available(macOS 27.0, *)
private func notesctlPaperKitAPIProbe(
    markup: PaperMarkup,
    element: any Markup,
    shape: ShapeMarkup
) {
    _ = markup.subelements
    _ = element
    _ = shape
}
"""


def _run(
    command: list[str], *, environment: dict[str, str], timeout: float = 30
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def _first_line(value: str, *, limit: int = 256) -> str | None:
    line = next((line.strip() for line in value.splitlines() if line.strip()), "")
    return line[:limit] or None


def _developer_dir(environment: dict[str, str]) -> str | None:
    explicit = environment.get("DEVELOPER_DIR")
    if explicit:
        return str(Path(explicit).expanduser())
    selector = shutil.which("xcode-select", path=environment.get("PATH"))
    if not selector:
        return None
    result = _run([selector, "-p"], environment=environment)
    return _first_line(result.stdout) if result.returncode == 0 else None


DEFAULT_XCODE_ROOTS = (Path("/Applications"), Path.home() / "Applications")


def _candidate_developer_dirs(environment: dict[str, str]) -> list[str]:
    """List other Xcode copies in /Applications and ~/Applications.

    Spotlight is never asked: it would also offer an Xcode another account
    planted in a shared folder such as /Users/Shared.
    """
    applications: set[Path] = set()
    configured_roots = environment.get("NOTESCTL_XCODE_SEARCH_ROOTS")
    roots = (
        [Path(value).expanduser() for value in configured_roots.split(os.pathsep) if value]
        if configured_roots is not None
        else DEFAULT_XCODE_ROOTS
    )
    for root in roots:
        if root.is_dir():
            applications.update(root.glob("Xcode*.app"))

    candidates = {
        str(app / "Contents/Developer")
        for app in applications
        if app.name.startswith("Xcode")
        and app.suffix == ".app"
        and (app / "Contents/Developer").is_dir()
    }
    return sorted(candidates, key=lambda value: (value.casefold(), value))


# Apple signs Xcode as one sealed bundle. Checking the seal, with --deep for
# the frameworks and plug-ins nested inside it, covers every file
# the build can run or load from it: xcodebuild, the compiler and linker, the
# libraries they load, and any xcrun planted beside them.
XCODE_REQUIREMENT = '-R=anchor apple and identifier "com.apple.dt.Xcode"'
# A full Xcode takes about ten seconds to check on an M5 Ultra.
XCODE_VERIFY_TIMEOUT = 300


# The probe's APIs need this macOS SDK or later.
PROBE_SDK_MAJOR = 27
SDK_SETTINGS = "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk/SDKSettings.json"


def _sdk_major(developer_dir: str) -> int | None:
    """Read the macOS SDK's major version from this Xcode without running it.

    The seal check takes seconds per Xcode, and build machines often keep
    many, so Xcodes whose SDK can't pass the probe are skipped first.
    """
    try:
        with open(Path(developer_dir) / SDK_SETTINGS, "rb") as handle:
            settings = json.loads(handle.read(1024 * 1024))
        return int(str(settings["Version"]).split(".", 1)[0])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _apple_signed(developer_dir: str, environment: dict[str, str]) -> bool:
    """Return whether this Xcode is Apple's, with its seal intact.

    A changed, added, or missing file anywhere in the app fails the check, so
    a planted copy can't borrow signed tools and swap the libraries they load.
    """
    codesign = shutil.which("codesign", path=environment.get("PATH"))
    if not codesign:
        return False
    developer = Path(developer_dir)
    if developer.name != "Developer" or developer.parent.name != "Contents":
        return False
    bundle = developer.parent.parent
    if bundle.suffix != ".app":
        return False
    result = _run(
        [codesign, "--verify", "--strict", "--deep", XCODE_REQUIREMENT, str(bundle)],
        environment=environment,
        timeout=XCODE_VERIFY_TIMEOUT,
    )
    return result.returncode == 0


def _toolchain_details(
    *,
    developer_dir: str | None,
    compiler: list[str],
    environment: dict[str, str],
) -> dict[str, object]:
    selected_environment = dict(environment)
    if developer_dir:
        selected_environment["DEVELOPER_DIR"] = developer_dir

    xcrun = shutil.which("xcrun", path=selected_environment.get("PATH"))
    sdk_version = None
    sdk_path = None
    if xcrun:
        sdk_version_result = _run(
            [xcrun, "--sdk", "macosx", "--show-sdk-version"],
            environment=selected_environment,
        )
        sdk_path_result = _run(
            [xcrun, "--sdk", "macosx", "--show-sdk-path"],
            environment=selected_environment,
        )
        if sdk_version_result.returncode == 0:
            sdk_version = _first_line(sdk_version_result.stdout)
        if sdk_path_result.returncode == 0:
            sdk_path = _first_line(sdk_path_result.stdout, limit=4096)

    xcode_version = None
    xcodebuild = shutil.which("xcodebuild", path=selected_environment.get("PATH"))
    if xcodebuild:
        version_result = _run([xcodebuild, "-version"], environment=selected_environment)
        if version_result.returncode == 0:
            xcode_version = _first_line(version_result.stdout)

    return {
        "developerDir": developer_dir,
        "xcodeVersion": xcode_version,
        "sdkVersion": sdk_version,
        "sdkPath": sdk_path,
        "compiler": compiler,
    }


def _probe(
    *,
    target: str,
    developer_dir: str | None,
    compiler: list[str],
    environment: dict[str, str],
) -> dict[str, object]:
    selected_environment = dict(environment)
    if developer_dir:
        selected_environment["DEVELOPER_DIR"] = developer_dir
    with tempfile.TemporaryDirectory(prefix="notesctl-paperkit-probe.") as directory:
        source = Path(directory) / "PaperKitAPIProbe.swift"
        module = Path(directory) / "NotesCTLPaperKitProbe.swiftmodule"
        source.write_text(PROBE_SOURCE, encoding="utf-8")
        result = _run(
            [
                *compiler,
                "-target",
                target,
                "-emit-module",
                "-parse-as-library",
                "-module-name",
                "NotesCTLPaperKitProbe",
                "-framework",
                "PaperKit",
                "-o",
                str(module),
                str(source),
            ],
            environment=selected_environment,
        )
    passed = result.returncode == 0
    return {
        "status": "passed" if passed else "failed",
        "reason": None if passed else "required_paperkit_api_unavailable",
        "exitCode": result.returncode,
    }


def select_toolchain(*, target: str, environment: dict[str, str]) -> dict[str, object]:
    active_compiler_path = shutil.which("swiftc", path=environment.get("PATH"))
    active_developer_dir = _developer_dir(environment)
    if not active_compiler_path:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "requiredAPIs": list(REQUIRED_APIS),
            "selection": "none",
            "reason": "swiftc_not_found",
            "active": None,
            "selected": None,
        }

    active_compiler = [active_compiler_path]
    active = _toolchain_details(
        developer_dir=active_developer_dir,
        compiler=active_compiler,
        environment=environment,
    )
    active["apiProbe"] = _probe(
        target=target,
        developer_dir=active_developer_dir,
        compiler=active_compiler,
        environment=environment,
    )
    if active["apiProbe"]["status"] == "passed":
        return {
            "schemaVersion": SCHEMA_VERSION,
            "requiredAPIs": list(REQUIRED_APIS),
            "selection": "active",
            "reason": None,
            "active": active,
            "selected": active,
        }

    xcrun = shutil.which("xcrun", path=environment.get("PATH"))
    if xcrun:
        active_resolved = (
            str(Path(active_developer_dir).resolve()) if active_developer_dir else None
        )
        for candidate in _candidate_developer_dirs(environment):
            if active_resolved and str(Path(candidate).resolve()) == active_resolved:
                continue
            if (_sdk_major(candidate) or 0) < PROBE_SDK_MAJOR:
                continue
            if not _apple_signed(candidate, environment):
                continue
            compiler = [xcrun, "--sdk", "macosx", "swiftc"]
            details = _toolchain_details(
                developer_dir=candidate,
                compiler=compiler,
                environment=environment,
            )
            details["apiProbe"] = _probe(
                target=target,
                developer_dir=candidate,
                compiler=compiler,
                environment=environment,
            )
            if details["apiProbe"]["status"] == "passed":
                return {
                    "schemaVersion": SCHEMA_VERSION,
                    "requiredAPIs": list(REQUIRED_APIS),
                    "selection": "alternate",
                    "reason": None,
                    "active": active,
                    "selected": details,
                }

    return {
        "schemaVersion": SCHEMA_VERSION,
        "requiredAPIs": list(REQUIRED_APIS),
        "selection": "none",
        "reason": "no_compatible_toolchain",
        "active": active,
        "selected": None,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    payload = select_toolchain(target=args.target, environment=dict(os.environ))
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > 64 * 1024:
        raise SystemExit("PaperKit toolchain report exceeds 64 KiB")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_name(args.output.name + ".tmp")
    temporary.write_text(encoded, encoding="utf-8")
    os.replace(temporary, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

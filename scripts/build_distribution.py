#!/usr/bin/env python3
"""Build the signed "Install NotesCTL.app" that the notarized disk image ships.

    python3 scripts/build_distribution.py --release \\
        --identity "Developer ID Application: Federico Viticci (4W35M4UN6R)" \\
        --output dist/1.0.0

Steps: preflight (identity and team, clean git tree, arm64, a PaperKit-capable
toolchain), scripts/build_payload.sh --release --portable, a payload audit
(no per-user paths in sealed resources; every Mach-O arm64, hardened, signed
by Developer ID with a secure timestamp, with exactly the expected
entitlements and minimum macOS), then scripts/build_installer_app.sh with the
payload, signing the installer last, a strict verification against the
publisher requirement, and build-receipt.json. scripts/notarize_distribution.sh
takes the output folder from there.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEAM_ID = "4W35M4UN6R"
INSTALLER_NAME = "Install NotesCTL.app"
INSTALLER_ID = "net.macstories.notesctl.installer"
PUBLISHER = (
    "anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists "
    f'and certificate leaf[subject.OU] = "{TEAM_ID}"'
)
APPLE_EVENTS = {"com.apple.security.automation.apple-events": True}
APPS = {
    "NotesCTL Capability Host.app": "net.macstories.notesctl.url-handler",
    "NotesCTL Link Service.app": "net.macstories.notesctl.link-service",
    "NotesCTL Resilient Links.app": "net.macstories.notesctl.link-setup",
}
PAPERKIT_HELPERS = frozenset({"notesctl-paperkit-decode", "notesctl-paperkit-create"})
# build_payload.sh only warns when one of these does not compile.
HELPERS = ("notesctl-bridge", "notesctl-paper", "notesctl-pasteboard", "notesctl-pencilkit",
           "notesctl-permissions", "notesctl-private", "notesctl-transcribe")
MACH_MAGIC = {
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}


class BuildError(RuntimeError):
    """The release build or its audit failed."""


def run(*args: object, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run([str(arg) for arg in args], capture_output=True, text=True, cwd=cwd)
    if check and result.returncode:
        raise BuildError(f"{' '.join(str(arg) for arg in args[:3])} failed: {(result.stderr or result.stdout).strip()[:2000]}")
    return result


def is_macho(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return handle.read(4) in MACH_MAGIC


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- Preflight ---------------------------------------------------------------


def preflight(identity: str, *, allow_dirty: bool) -> dict:
    if platform.machine() != "arm64":
        raise BuildError("the release is built on and for Apple silicon (arm64)")
    match = re.search(r"\(([A-Z0-9]{10})\)$", identity)
    if not identity.startswith("Developer ID Application:") or not match or match.group(1) != TEAM_ID:
        raise BuildError(f"--identity must be a Developer ID Application identity for team {TEAM_ID}")
    identities = run("/usr/bin/security", "find-identity", "-v", "-p", "codesigning").stdout
    if f'"{identity}"' not in identities:
        raise BuildError(f"the keychain has no valid signing identity named {identity!r}")
    status = run("git", "status", "--porcelain", cwd=ROOT).stdout
    commit = run("git", "rev-parse", "HEAD", cwd=ROOT).stdout.strip()
    if status.strip() and not allow_dirty:
        raise BuildError("the git tree has uncommitted changes; commit them or pass --allow-dirty for a trial build")
    with tempfile.TemporaryDirectory(prefix="notesctl-paperkit-") as scratch:
        report = Path(scratch) / "toolchain.json"
        run(sys.executable, "-I", "-S", ROOT / "scripts/paperkit_toolchain.py",
            "--target", "arm64-apple-macosx27.0", "--output", report, check=False)
        try:
            selection = json.loads(report.read_text(encoding="utf-8")).get("selection")
        except (OSError, ValueError):
            selection = None
    if selection not in {"active", "alternate"}:
        raise BuildError("no installed Xcode exposes the PaperKit APIs; install Xcode 27 or newer")
    return {"commit": commit, "dirty": bool(status.strip())}


# --- Payload audit -----------------------------------------------------------


def signature(path: Path) -> str:
    return run("codesign", "-dvvv", path).stderr


def entitlements(path: Path) -> dict:
    output = subprocess.run(
        ["codesign", "-d", "--entitlements", "-", "--xml", str(path)],
        capture_output=True,
        check=True,
    ).stdout
    return plistlib.loads(output) if output.strip() else {}


def minimum_os(path: Path) -> str | None:
    listing = run("/usr/bin/otool", "-l", path).stdout
    in_build_version = False
    for line in listing.splitlines():
        fields = line.split()
        if fields[:1] == ["cmd"]:
            in_build_version = fields[1:2] == ["LC_BUILD_VERSION"]
        elif in_build_version and fields[:1] == ["minos"]:
            return fields[1]
    return None


def audit_payload(payload: Path) -> list[str]:
    """Return every release-contract violation in a built payload."""
    problems: list[str] = []
    apps = payload / "prebuilt/apps"
    for name in APPS:
        if not (apps / name).is_dir():
            problems.append(f"missing {name}")
        for icon in ("Assets.car", "NotesCTL.icns"):
            if not (apps / name / "Contents/Resources" / icon).is_file():
                problems.append(f"{name} is missing its icon ({icon})")
    # Sealed bundles cannot be patched per account, so nothing inside them
    # may name one person's home folder.
    for path in sorted(apps.rglob("*")):
        if path.is_file() and not path.is_symlink() and b"/Users/" in path.read_bytes():
            problems.append(f"per-user path in sealed resource {path.relative_to(payload)}")
    host_bin = apps / "NotesCTL Capability Host.app/Contents/Resources/CapabilityRuntime/bin"
    host_executable = apps / "NotesCTL Capability Host.app/Contents/MacOS/NotesCTL Capability Host"
    ours = {host_executable}
    for app in APPS:
        ours.update((apps / app / "Contents/MacOS").glob("*"))
    ours.update(host_bin.glob("*"))
    ours.update((payload / "prebuilt/bin").glob("notesctl-*"))
    code = sorted(path for path in payload.rglob("*") if is_macho(path))
    if not code:
        problems.append("the payload contains no Mach-O code")
    for path in code:
        relative = path.relative_to(payload)
        details = signature(path)
        if "flags=0x10000(runtime)" not in details:
            problems.append(f"{relative}: hardened runtime is off")
        if "Authority=Developer ID Application:" not in details or f"TeamIdentifier={TEAM_ID}" not in details:
            problems.append(f"{relative}: not signed by Developer ID team {TEAM_ID}")
        if not re.search(r"(?m)^Timestamp=", details):
            problems.append(f"{relative}: no secure timestamp")
        archs = run("/usr/bin/lipo", "-archs", path).stdout.split()
        if archs != ["arm64"]:
            problems.append(f"{relative}: architectures {archs}, expected arm64 only")
        expected = APPLE_EVENTS if path == host_executable or path.name == "notesctl-bridge" else {}
        actual = entitlements(path)
        if actual != expected:
            problems.append(f"{relative}: entitlements {actual}, expected {expected}")
        if path in ours:
            minos = minimum_os(path)
            wanted = "27.0" if path.name in PAPERKIT_HELPERS else "26.0"
            if minos != wanted:
                problems.append(f"{relative}: minimum macOS {minos}, expected {wanted}")
    for name, identifier in APPS.items():
        app = apps / name
        if app.is_dir():
            verified = run("codesign", "--verify", "--deep", "--strict", "-R",
                           f'=identifier "{identifier}" and {PUBLISHER}', app, check=False)
            if verified.returncode:
                problems.append(f"{name}: {verified.stderr.strip()}")
    for helper in HELPERS:
        if not (payload / "prebuilt/bin" / helper).is_file():
            problems.append(f"{helper} was not built; see the compiler errors above")
    report = json.loads((payload / "prebuilt/bin/.notesctl-build-report.json").read_text(encoding="utf-8"))
    for helper, status in report["paperkit"]["helpers"].items():
        if status.get("status") != "built":
            problems.append(f"PaperKit {helper} helper was not built ({status.get('reason')})")
    for helper in PAPERKIT_HELPERS:
        if not (host_bin / helper).is_file():
            problems.append(f"{helper} is missing from the Capability Host")
    return problems


def cdhash(path: Path) -> str:
    match = re.search(r"(?m)^CDHash=([0-9a-f]{40})$", signature(path))
    if not match:
        raise BuildError(f"no CDHash for {path}")
    return match.group(1)


def receipt(output: Path, installer: Path, payload: Path, source: dict, identity: str) -> dict:
    distribution = json.loads((payload / "distribution.json").read_text(encoding="utf-8"))
    code = {
        str(path.relative_to(payload)): cdhash(path)
        for path in sorted(payload.glob("prebuilt/apps/*.app"))
    }
    code.update(
        {
            str(path.relative_to(payload)): cdhash(path)
            for path in sorted(payload.rglob("*"))
            if is_macho(path) and "prebuilt/apps" not in str(path.relative_to(payload))
        }
    )
    xcode = run("xcodebuild", "-version", check=False).stdout.split("\n", 1)[0].strip()
    return {
        "format": 1,
        "version": distribution["version"],
        "architecture": distribution["architecture"],
        "minimumMacOS": distribution["minimumMacOS"],
        "pythonVersion": distribution.get("pythonVersion"),
        "commit": source["commit"],
        "dirty": source["dirty"],
        "identity": identity,
        "teamID": TEAM_ID,
        "buildMacOS": platform.mac_ver()[0],
        "xcode": xcode,
        "installer": {
            "path": installer.name,
            "cdhash": cdhash(installer),
            "executableSHA256": sha256(installer / "Contents/MacOS/Install NotesCTL"),
        },
        "code": {f"Payload/{name}": value for name, value in code.items()},
    }


def build(output: Path, identity: str, *, allow_dirty: bool) -> Path:
    output = output.absolute()
    if output.exists():
        raise BuildError(f"output already exists; choose a new folder: {output}")
    source = preflight(identity, allow_dirty=allow_dirty)
    output.mkdir(parents=True)
    payload = output / ".payload"
    environment = {key: value for key, value in os.environ.items() if not key.startswith("NOTESCTL_")}
    environment.pop("PREFIX", None)
    built = subprocess.run(
        ["/bin/sh", str(ROOT / "scripts/build_payload.sh"), "--output", str(payload),
         "--identity", identity, "--release", "--portable"],
        env=environment,
    )
    if built.returncode:
        raise BuildError("scripts/build_payload.sh failed")
    problems = audit_payload(payload)
    if problems:
        raise BuildError("the payload failed its release audit:\n  " + "\n  ".join(problems))
    run("/bin/sh", ROOT / "scripts/build_installer_app.sh", output, "--payload", payload)
    installer = output / INSTALLER_NAME
    # Sign the installer last: its payload's code is already signed, and --deep
    # would re-sign it with the installer's options.
    run("codesign", "--force", "--options", "runtime", "--timestamp", "--sign", identity, installer)
    run("codesign", "--verify", "--deep", "--strict", "-R",
        f'=identifier "{INSTALLER_ID}" and {PUBLISHER}', installer)
    staged_payload = installer / "Contents/Resources/Payload"
    (output / "build-receipt.json").write_text(
        json.dumps(receipt(output, installer, staged_payload, source, identity), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    shutil.rmtree(payload)
    return installer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", action="store_true", required=True,
                        help="Build the Developer ID release (the only supported mode)")
    parser.add_argument("--identity", required=True, help="Developer ID Application identity")
    parser.add_argument("--output", required=True, type=Path, help="New output folder")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow uncommitted changes (trial builds)")
    args = parser.parse_args(argv)
    try:
        installer = build(args.output, args.identity, allow_dirty=args.allow_dirty)
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(installer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

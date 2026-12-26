#!/usr/bin/env python3
"""Sign a NotesCTL payload inside out, one piece of code at a time.

scripts/build_payload.sh runs this after it assembles a payload directory.
Each app is signed leaves first (Python extension modules and sealed helpers
in Contents/Resources, then Contents/Frameworks, then the extra executables in
Contents/MacOS), and the bundle last. --deep is never used for signing: it
would re-sign nested code with the bundle's options and entitlements.

Every identity gets the hardened runtime, so macOS ignores DYLD_* variables in
every build, including ad-hoc and self-signed local ones. notesctl-bridge,
notesctl-private, and the Capability Host's main executable carry
com.apple.security.automation.apple-events. Identities without a Team ID
(ad hoc, the local certificate, another self-signed one) also give the Python
interpreters com.apple.security.cs.disable-library-validation: library
validation would otherwise reject their bundled libpython and extension
modules, which share no Team ID with them. That entitlement does not re-enable
DYLD_INSERT_LIBRARIES.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_signing  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ENTITLEMENTS = ROOT / "notesctl-apple-events.entitlements"
HOST_APP = "NotesCTL Capability Host.app"
HOST_BUNDLE_ID = "net.macstories.notesctl.url-handler"
ENTITLED_HELPERS = frozenset({"notesctl-bridge", "notesctl-private"})
# The fixed Python entry point inside the Capability Host and Link Service.
APP_PYTHON = "NotesCTL Python Runtime"
LIBRARY_VALIDATION_OFF = {"com.apple.security.cs.disable-library-validation": True}
APPLE_ISSUED_PREFIXES = (
    "Developer ID Application:",
    "Apple Development:",
    "Apple Distribution:",
    "Mac Developer:",
)
MACH_MAGIC = {
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}
_IDENTITY_LINE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"(.+)"\s*$')


@dataclass(frozen=True)
class Signing:
    identity: str
    kind: str  # developer-id, apple, local, certificate, or ad-hoc
    name: str | None = None
    keychain: str | None = None
    # A generated plist with LIBRARY_VALIDATION_OFF; set only without a Team ID.
    library_entitlements: Path | None = None

    @property
    def apple_issued(self) -> bool:
        return self.kind in {"developer-id", "apple"}

    @property
    def team_id(self) -> str | None:
        match = re.search(r"\(([A-Z0-9]{10})\)$", self.name or "")
        return match.group(1) if match and self.apple_issued else None


def run(*args: object) -> subprocess.CompletedProcess[str]:
    result = subprocess.run([str(arg) for arg in args], capture_output=True, text=True)
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(f"ERROR: {' '.join(str(arg) for arg in args[:2])} failed for {args[-1]}")
    return result


def is_macho(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return handle.read(4) in MACH_MAGIC


def identity_name(identity: str, keychain: str | None = None) -> str | None:
    """Return the certificate name for an identity given by name or SHA-1."""
    if not re.fullmatch(r"[0-9A-Fa-f]{40}", identity):
        return identity
    command = ["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"]
    if keychain:
        command.append(keychain)
    listing = subprocess.run(command, capture_output=True, text=True).stdout
    for line in listing.splitlines():
        match = _IDENTITY_LINE.match(line)
        if match and match.group(1) == identity.upper():
            return match.group(2)
    return None


def resolve_signing(identity: str, signing_directory: Path) -> Signing:
    if identity == "-":
        return Signing("-", "ad-hoc")
    recorded = local_signing.recorded_identity(signing_directory)
    if identity == "local" or (recorded is not None and identity.upper() == recorded):
        value = local_signing.identity(signing_directory)
        return Signing(value["identity"], "local", local_signing.COMMON_NAME, value["keychain"])
    name = identity_name(identity)
    if name and name.startswith("Developer ID Application:"):
        kind = "developer-id"
    elif name and name.startswith(APPLE_ISSUED_PREFIXES):
        kind = "apple"
    else:
        kind = "certificate"
    return Signing(identity, kind, name)


def sign(
    path: Path,
    signing: Signing,
    *,
    release: bool,
    identifier: str | None = None,
    entitled: bool = False,
    python: bool = False,
) -> None:
    """Sign one file or bundle with the hardened runtime.

    entitled adds the Apple Events entitlement; python marks an interpreter
    that loads the bundled libpython and extension modules, which needs
    library validation off when the identity has no Team ID.
    """
    command: list[object] = ["codesign", "--force", "--sign", signing.identity]
    if signing.keychain:
        command += ["--keychain", signing.keychain]
    command += ["--options", "runtime"]
    command.append("--timestamp" if release else "--timestamp=none")
    if identifier:
        command += ["--identifier", identifier]
    if entitled:
        command += ["--entitlements", ENTITLEMENTS]
    elif python and signing.library_entitlements:
        command += ["--entitlements", signing.library_entitlements]
    command.append(path)
    run(*command)


def helper_identifier(path: Path) -> str:
    return "net.macstories.notesctl." + path.name.removeprefix("notesctl-")


def clean(payload: Path) -> None:
    """Drop bytecode caches, Finder metadata, and extended attributes."""
    for cache in sorted(payload.rglob("__pycache__"), reverse=True):
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache)
    for path in list(payload.rglob("*")):
        if path.name == ".DS_Store" or path.name.startswith("._"):
            if path.is_file() or path.is_symlink():
                path.unlink()
    run("/usr/bin/xattr", "-cr", payload)


def sign_app(app: Path, signing: Signing, *, release: bool) -> None:
    contents = app / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    host = info.get("CFBundleIdentifier") == HOST_BUNDLE_ID
    helpers = contents / "Resources/CapabilityRuntime/bin"
    for path in sorted((contents / "Resources").rglob("*")):
        if not is_macho(path):
            continue
        sealed_helper = path.parent == helpers
        sign(
            path,
            signing,
            release=release,
            identifier=helper_identifier(path) if sealed_helper else None,
            entitled=sealed_helper and path.name in ENTITLED_HELPERS,
        )
    frameworks = contents / "Frameworks"
    if frameworks.is_dir():
        for path in sorted(frameworks.iterdir()):
            if is_macho(path):
                sign(path, signing, release=release)
    for path in sorted((contents / "MacOS").iterdir()):
        if path.name != info.get("CFBundleExecutable") and is_macho(path):
            sign(path, signing, release=release, python=path.name == APP_PYTHON)
    sign(app, signing, release=release, entitled=host)


def sign_client_helpers(payload: Path, signing: Signing, *, release: bool) -> None:
    """Sign the helpers published to NotesCTL's private folder.

    A helper the Capability Host also seals is replaced by that already-signed
    copy, so both places hold byte-identical code. The rest (the pasteboard and
    permissions helpers) are signed here. Build fixtures that stand in shell
    scripts for helpers are signed as files too, so install.sh verifies them.
    """
    sealed = payload / "prebuilt/apps" / HOST_APP / "Contents/Resources/CapabilityRuntime/bin"
    client = payload / "prebuilt/bin"
    if not client.is_dir():
        return
    for path in sorted(client.iterdir()):
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        twin = sealed / path.name
        if is_macho(twin):
            shutil.copy2(twin, path)
            continue
        sign(
            path,
            signing,
            release=release,
            identifier=helper_identifier(path),
            entitled=path.name in ENTITLED_HELPERS,
        )


def links_libpython(path: Path) -> bool:
    linked = run("/usr/bin/otool", "-L", path).stdout
    return "libpython" in linked


def sign_cli_runtime(payload: Path, signing: Signing, *, release: bool) -> None:
    runtime = payload / "prebuilt/runtime"
    if not runtime.is_dir():
        return
    series = json.loads((runtime / "runtime.json").read_text(encoding="utf-8"))["series"]
    python = runtime / "bin" / f"python{series}"
    library = runtime / "lib" / f"libpython{series}.dylib"
    modules = sorted(path for path in (runtime / "lib").rglob("*.so") if is_macho(path))
    # python-build-standalone links the interpreter statically. Ship the
    # shared library only when something in the runtime still loads it.
    if library.exists() and not any(links_libpython(path) for path in (python, *modules)):
        library.unlink()
    for path in modules:
        sign(path, signing, release=release)
    if library.exists():
        sign(library, signing, release=release)
    sign(python, signing, release=release, python=True)


def sign_payload(payload: Path, signing: Signing, *, release: bool) -> None:
    if release and signing.kind != "developer-id":
        raise SystemExit("ERROR: a release payload needs a Developer ID Application identity.")
    clean(payload)
    apps = payload / "prebuilt/apps"
    with contextlib.ExitStack() as stack:
        if signing.keychain:
            stack.enter_context(local_signing.on_search_list(signing.keychain))
        if not signing.apple_issued:
            scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="notesctl-sign-")))
            entitlements = scratch / "python.entitlements"
            entitlements.write_bytes(plistlib.dumps(LIBRARY_VALIDATION_OFF))
            signing = replace(signing, library_entitlements=entitlements)
        for app in sorted(apps.glob("*.app")):
            sign_app(app, signing, release=release)
        sign_client_helpers(payload, signing, release=release)
        sign_cli_runtime(payload, signing, release=release)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--payload", required=True, type=Path)
    parser.add_argument("--identity", required=True, help='"-" for ad hoc, "local", or a keychain identity')
    parser.add_argument("--signing-directory", type=Path, default=local_signing.DEFAULT_DIRECTORY)
    parser.add_argument("--release", action="store_true", help="Require Developer ID and secure timestamps")
    parser.add_argument("--report", type=Path, help="Write the effective signing identity as JSON")
    args = parser.parse_args(argv)

    signing = resolve_signing(args.identity, args.signing_directory)
    try:
        sign_payload(args.payload.resolve(), signing, release=args.release)
    finally:
        # The local identity's keychain is unlocked only for this run.
        if signing.kind == "local" and signing.keychain:
            local_signing.lock(signing.keychain)
    if args.report:
        args.report.write_text(
            json.dumps(
                {
                    "kind": signing.kind,
                    "identity": signing.identity,
                    "name": signing.name,
                    "hardenedRuntime": True,
                    "teamID": signing.team_id,
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

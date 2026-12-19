#!/usr/bin/env python3
"""Keep a private local code-signing identity without Apple account enrollment.

A source build signed ad hoc gets a new code identity on every rebuild, and
macOS then stops applying the Full Disk Access grant it shows as on. This
creates one self-signed code-signing certificate, once, in its own owner-only
keychain under ~/Library/Application Support/NotesCTL Signing, and reuses it
for every later build so the signed apps keep one designated requirement.

The keychain stays locked and off the user's search list except while
signing (see on_search_list and lock). Its unlock password is never written to
disk: it lives in a login-keychain password item that trusts no app, so
reading it asks the user each time. The private key trusts only codesign;
without -T it would trust /usr/bin/security instead, which could export it
with no prompt. Nothing contacts Apple. Ported from RemCTL's
scripts/local_signing.py.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile

COMMON_NAME = "NotesCTL Signing"
# The login-keychain item that holds the signing keychain's password. Its
# account is the signing keychain's path, so each signing folder has its own.
PASSWORD_SERVICE = "NotesCTL Signing"
# Tests keep that item in a scratch keychain that trusts /usr/bin/security, so a
# test run never writes to the login keychain or waits on a prompt.
TEST_PASSWORD_KEYCHAIN_ENV = "NOTESCTL_TEST_SIGNING_PASSWORD_KEYCHAIN"
DEFAULT_DIRECTORY = Path.home() / "Library/Application Support/NotesCTL Signing"


def run(*args: str) -> bytes:
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        # Commands can contain the keychain password. Never include argv in errors.
        raise RuntimeError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def private_file(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError(f"Expected an owner-only regular file: {path}")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(descriptor)


def recorded_identity(directory: Path) -> str | None:
    """Return the certificate SHA-1 an existing identity recorded, if any."""
    try:
        value = json.loads(private_file(directory.expanduser().absolute() / "identity.json"))
    except (OSError, ValueError):
        return None
    identity = value.get("identity") if isinstance(value, dict) else None
    return identity if isinstance(identity, str) and len(identity) == 40 else None


def _password_keychain() -> list[str]:
    test_keychain = os.environ.get(TEST_PASSWORD_KEYCHAIN_ENV)
    return [test_keychain] if test_keychain else []


def _store_password(keychain: Path, password: str) -> None:
    # -T "" trusts no app, so every later read asks the user for permission.
    trusted = "/usr/bin/security" if _password_keychain() else ""
    run("/usr/bin/security", "add-generic-password", "-U", "-a", str(keychain), "-s", PASSWORD_SERVICE,
        "-l", f"{COMMON_NAME} keychain", "-T", trusted, "-w", password, *_password_keychain())


def _stored_password(keychain: Path) -> str:
    try:
        output = run("/usr/bin/security", "find-generic-password", "-a", str(keychain), "-s", PASSWORD_SERVICE, "-w",
                     *_password_keychain())
    except RuntimeError as exc:
        raise ValueError(
            f"The password for {keychain} is not in your login keychain (item \"{PASSWORD_SERVICE}\"), "
            "or reading it was denied. Restore it rather than changing the app identity."
        ) from exc
    return output.decode().rstrip("\n")


def _migrate_password_file(password_file: Path, keychain: Path) -> str | None:
    """Move a password file left by an older build into the login keychain."""
    if not password_file.exists() and not password_file.is_symlink():
        return None
    password = private_file(password_file).decode()
    _store_password(keychain, password)
    password_file.unlink()
    return password


def identity(directory: Path) -> dict[str, str]:
    """Create once, then fail closed if any part of the identity is lost.

    Leaves the signing keychain unlocked; call lock() once signing is done.
    """
    directory = directory.expanduser().absolute()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.lstat()
    if directory.resolve() != directory or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(f"Signing directory must be canonical and owner-only: {directory}")
    marker = directory / "identity.json"
    password_file = directory / "password"
    keychain = directory / "identity.keychain-db"
    if marker.exists():
        value = json.loads(private_file(marker))
        if not keychain.is_file() or keychain.is_symlink():
            raise ValueError("Local signing keychain is missing; restore it rather than changing the app identity")
        if value.get("keychain") != str(keychain) or len(value.get("identity", "")) != 40:
            raise ValueError("Invalid local signing identity")
        password = _migrate_password_file(password_file, keychain) or _stored_password(keychain)
        run("/usr/bin/security", "unlock-keychain", "-p", password, str(keychain))
        try:
            certificate = run("/usr/bin/security", "find-certificate", "-c", COMMON_NAME, "-p", str(keychain))
            actual = subprocess.run(["/usr/bin/openssl", "x509", "-outform", "DER"], input=certificate, capture_output=True, check=True).stdout
            if hashlib.sha1(actual).hexdigest().upper() != value["identity"]:
                raise ValueError("Local signing certificate changed; restore the preserved identity")
        except BaseException:
            lock(str(keychain))
            raise
        return value
    if any(directory.iterdir()):
        raise ValueError(f"Incomplete signing identity at {directory}; restore it or inspect it before starting over")
    password = secrets.token_hex(32)
    search_list = run("/usr/bin/security", "list-keychains", "-d", "user")
    with tempfile.TemporaryDirectory(prefix="notesctl-certificate-") as temporary:
        root = Path(temporary)
        key, certificate, archive = (root / name for name in ("key.pem", "certificate.pem", "identity.p12"))
        run("/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(certificate), "-days", "3650",
            "-subj", f"/CN={COMMON_NAME}/", "-addext", "extendedKeyUsage=codeSigning",
            "-addext", "keyUsage=digitalSignature")
        run("/usr/bin/openssl", "pkcs12", "-export", "-inkey", str(key), "-in", str(certificate),
            "-out", str(archive), "-passout", "pass:" + password)
        der = run("/usr/bin/openssl", "x509", "-in", str(certificate), "-outform", "DER")
        # Save the password before the keychain exists, so a keychain is never
        # left behind with no way to unlock it.
        _store_password(keychain, password)
        run("/usr/bin/security", "create-keychain", "-p", password, str(keychain))
        # Keep incomplete state for diagnosis rather than silently issuing a new key.
        run("/usr/bin/security", "unlock-keychain", "-p", password, str(keychain))
        run("/usr/bin/security", "import", str(archive), "-k", str(keychain), "-P", password, "-T", "/usr/bin/codesign")
        value = {"identity": hashlib.sha1(der).hexdigest().upper(), "keychain": str(keychain)}
        with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(json.dumps(value) + "\n")
        if run("/usr/bin/security", "list-keychains", "-d", "user") != search_list:
            raise RuntimeError("Creating the isolated keychain unexpectedly changed the search list")
    return value


def lock(keychain: str) -> None:
    """Lock the signing keychain, so its key cannot sign until the next build."""
    run("/usr/bin/security", "lock-keychain", keychain)


def _search_list() -> list[str]:
    output = run("/usr/bin/security", "list-keychains", "-d", "user").decode()
    return [line.strip().strip('"') for line in output.splitlines() if line.strip()]


@contextlib.contextmanager
def on_search_list(keychain: str):
    """Keep the keychain on the user's search list while signing, then restore it.

    macOS 26's codesign ignores --keychain when it looks up an identity and only
    finds identities on the search list; macOS 27 honors --keychain. The list is
    put back exactly as it was, even when signing fails.
    """
    before = _search_list()
    if keychain in before:
        yield
        return
    run("/usr/bin/security", "list-keychains", "-d", "user", "-s", *before, keychain)
    try:
        yield
    finally:
        run("/usr/bin/security", "list-keychains", "-d", "user", "-s", *before)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args()
    value = identity(args.directory)
    lock(value["keychain"])
    print(json.dumps(value))


if __name__ == "__main__":
    main()

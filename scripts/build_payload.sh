#!/bin/sh
# Build a NotesCTL payload: compile every helper, assemble and sign the apps,
# and stage the files that install.sh publishes. Nothing outside --output is
# written, except the persistent local signing identity when one is requested.
#
#   scripts/build_payload.sh --output DIR [--identity ID] [--signing-directory DIR]
#                            [--release] [--portable]
#
# ./install.sh --from-source runs this into a temporary folder and then installs the result;
# scripts/build_distribution.py runs it for the notarized release, and wraps
# the payload in "Install NotesCTL.app".
#
# Payload layout:
#   install.sh, uninstall.sh, distribution.json, bin/ (source launchers),
#   notesctl/ (the package), notesctl-*-launchagent.plist (templates),
#   prebuilt/runtime   the signed CLI runtime (managed Python only)
#   prebuilt/bin       signed helpers and the build report for the private folder
#   prebuilt/apps      the signed Capability Host, Link Service, Resilient Links
#
# A payload whose apps may be installed by any account (--portable, or a build
# for the account's own home) stores sentinels in its sealed resources instead
# of paths: "bundled" and "portable-user". A build for a custom PREFIX keeps
# absolute paths for that prefix.
set -eu

SOURCE_DIR=$(CDPATH= cd "$(dirname "$0")/.." && pwd)

usage() {
  cat <<'EOF'
Usage: scripts/build_payload.sh --output DIR [options]

Options:
  --output DIR              New payload folder (must not exist)
  --identity ID             Signing identity: "-" (ad hoc, default), "local"
                            (the persistent NotesCTL Signing certificate), or a
                            keychain identity name or SHA-1
  --signing-directory DIR   Folder of the local signing certificate
                            (default: ~/Library/Application Support/NotesCTL Signing)
  --release                 Developer ID signing with secure timestamps
  --portable                Always store account-independent sentinels
EOF
}

OUTPUT=
SIGN_IDENTITY=-
SIGNING_DIRECTORY="${NOTESCTL_SIGNING_DIRECTORY:-$HOME/Library/Application Support/NotesCTL Signing}"
RELEASE=0
FORCE_PORTABLE=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --output) [ "$#" -ge 2 ] || { usage >&2; exit 2; }; OUTPUT=$2; shift 2 ;;
    --identity) [ "$#" -ge 2 ] || { usage >&2; exit 2; }; SIGN_IDENTITY=$2; shift 2 ;;
    --signing-directory) [ "$#" -ge 2 ] || { usage >&2; exit 2; }; SIGNING_DIRECTORY=$2; shift 2 ;;
    --release) RELEASE=1; shift ;;
    --portable) FORCE_PORTABLE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
[ -n "$OUTPUT" ] || { usage >&2; exit 2; }
[ -n "$SIGN_IDENTITY" ] || SIGN_IDENTITY=-

PREFIX="${PREFIX:-$HOME}"
BIN_DIR="${NOTESCTL_BIN_DIR:-$PREFIX/.local/bin}"
READ_BROKER_SOCKET="$PREFIX/Library/Application Support/NotesCTL/read-broker.sock"
RESOLVER_ACTIVE="$PREFIX/Library/Application Support/NotesCTL/resolver-active"
HOST_APP_NAME="NotesCTL Capability Host.app"
LINK_SERVICE_APP_NAME="NotesCTL Link Service.app"
LINK_SETUP_APP_NAME="NotesCTL Resilient Links.app"
BUILD_REPORT_NAME=".notesctl-build-report.json"

# Fail before touching the destination. NotesCTL cannot run on other platforms,
# and every installed Python launcher must preserve one validated interpreter.
SYSTEM_NAME=$(uname -s 2>/dev/null || true)
if [ "$SYSTEM_NAME" != "Darwin" ]; then
  printf 'ERROR: notesctl supports macOS only (found %s).\n' "${SYSTEM_NAME:-unknown}" >&2
  exit 1
fi

# A newer SDK otherwise stamps its host OS as the minimum supported release.
# Keep the ordinary native surface compatible with Tahoe while allowing the
# macOS 27-only PaperKit vector helpers to use their actual API floor. Derive
# the architecture instead of baking in the architecture of a release machine.
NATIVE_ARCH=$(uname -m 2>/dev/null || true)
case "$NATIVE_ARCH" in
  arm64|x86_64) ;;
  *)
    printf 'ERROR: notesctl requires a native arm64 or x86_64 compiler target (found %s).\n' "${NATIVE_ARCH:-unknown}" >&2
    exit 1
    ;;
esac
COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"
PAPERKIT_MACOS_TARGET="$NATIVE_ARCH-apple-macosx27.0"

# The default build owns its runtime. An explicit external interpreter remains
# available for administrators and the isolated installer test fixtures.
MANAGED_PYTHON=1
CAPABILITY_SIMULATION=0
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" = "1" ] && [ "$PREFIX" != "$HOME" ]; then
  CAPABILITY_SIMULATION=1
fi
NOTESCTL_BOOTSTRAP_DIR=
OUTPUT_CREATED=0
WORK_DIR=
cleanup_build() {
  [ "$MANAGED_PYTHON" -eq 0 ] || notesctl_cleanup_bootstrap
  [ -z "$WORK_DIR" ] || rm -rf "$WORK_DIR"
}
trap 'build_exit=$?; cleanup_build; if [ "$build_exit" -ne 0 ] && [ "$OUTPUT_CREATED" -eq 1 ]; then rm -rf "$OUTPUT"; fi; exit "$build_exit"' 0
if [ -n "${NOTESCTL_CAPABILITY_PYTHON:-}" ]; then
  MANAGED_PYTHON=0
fi
if [ "$MANAGED_PYTHON" -eq 1 ]; then
  # Check the developer tools before the runtime download. /usr/bin/swiftc and
  # /usr/bin/clang exist as xcode-select shims even when the tools are absent,
  # so only xcrun can prove that the helpers can be built.
  if ! xcode-select -p >/dev/null 2>&1 || ! xcrun --find swiftc >/dev/null 2>&1 || \
      ! xcrun --find clang >/dev/null 2>&1; then
    printf 'ERROR: the Apple Command Line Tools are required to build NotesCTL. Run xcode-select --install, finish the Apple installer, then run this installer again. Nothing was installed.\n' >&2
    exit 1
  fi
  . "$SOURCE_DIR/scripts/bootstrap_python.sh"
  notesctl_bootstrap_python
  CAPABILITY_PYTHON_PATH="$PYTHON_PATH"
else
# A working PATH Python keeps its existing role. If it is missing or too old,
# also try Python.org directly: installing its package need not change PATH.
validate_cli_python() {
  cli_python_path=$("$1" -I -S -c '
import os
import stat
import sys

if sys.version_info < (3, 13):
    raise SystemExit(1)
resolved = os.path.realpath(sys.executable)
try:
    metadata = os.stat(resolved)
except OSError:
    raise SystemExit(1)
if (
    not os.path.isabs(resolved)
    or not stat.S_ISREG(metadata.st_mode)
    or not os.access(resolved, os.X_OK)
    or "\r" in resolved
    or "\n" in resolved
    or resolved != resolved.strip()
):
    raise SystemExit(1)
print(resolved)
' 2>/dev/null || true)
  if [ -z "$cli_python_path" ] || ! "$cli_python_path" -I -S -c '
import os
import stat
import sys

expected = sys.argv[1]
resolved = os.path.realpath(sys.executable)
try:
    metadata = os.stat(resolved)
except OSError:
    raise SystemExit(1)
raise SystemExit(
    0
    if (
        sys.version_info >= (3, 13)
        and resolved == expected
        and os.path.isabs(resolved)
        and stat.S_ISREG(metadata.st_mode)
        and os.access(resolved, os.X_OK)
    )
    else 1
)
' "$cli_python_path" >/dev/null 2>&1; then
    return 1
  fi
  printf '%s\n' "$cli_python_path"
}

PYTHON_COMMAND=$(command -v python3 2>/dev/null || true)
PYTHON_PATH=
for cli_python_candidate in \
  "$PYTHON_COMMAND" \
  /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/Current/bin/python3
do
  if [ -n "$cli_python_candidate" ] && [ -x "$cli_python_candidate" ] && \
      PYTHON_PATH=$(validate_cli_python "$cli_python_candidate"); then
    break
  fi
done
if [ -z "$PYTHON_PATH" ]; then
  if [ -n "$PYTHON_COMMAND" ]; then
    printf 'ERROR: Python 3.13 or newer is required. Could not run a supported interpreter from PATH (%s) or the standard Python.org framework paths.\n' "$PYTHON_COMMAND" >&2
  else
    printf 'ERROR: Python 3.13 or newer is required, but python3 was not found in PATH or the standard Python.org framework paths.\n' >&2
  fi
  exit 1
fi

# The signed host must not inherit executable code from an unprivileged user.
# Every interpreter and isolated-import path component must be root-owned,
# world-non-writable, and free of extended ACLs. Group write is safe only for
# macOS's root-only wheel group (GID 0); staff, admin, and every other group
# remain untrusted. The sealed app resources provide the inner Python boundary.
CAPABILITY_PYTHON_PATH=
validate_capability_python() {
  "$PYTHON_PATH" -I -S - "$1" "$CAPABILITY_SIMULATION" <<'PY'
import grp
import os
import pwd
import stat
import subprocess
import sys


rejection_reason = None


def reject(reason: str) -> bool:
    global rejection_reason
    if rejection_reason is None:
        rejection_reason = reason
    return False


def root_only_wheel() -> bool:
    # Check the installing process's actual credentials, not only directory
    # records. Primary, effective, and supplementary GID 0 each confer write
    # access to a root:wheel 0775 component.
    installer_user_has_gid_zero = 0 in {
        os.getgid(),
        os.getegid(),
        *os.getgroups(),
    }
    if installer_user_has_gid_zero:
        return False
    try:
        wheel = grp.getgrgid(0)
        root = pwd.getpwuid(0)
    except KeyError:
        return False
    if wheel.gr_name != "wheel" or wheel.gr_gid != 0 or root.pw_gid != 0:
        return False
    try:
        if any(pwd.getpwnam(name).pw_uid != 0 for name in wheel.gr_mem):
            return False
    except KeyError:
        return False
    return not any(
        account.pw_gid == 0 and account.pw_uid != 0
        for account in pwd.getpwall()
    )


def path_has_no_extended_acl(path: str) -> bool:
    try:
        result = subprocess.run(
            ["/bin/ls", "-lde", path],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    # macOS ls -e prints one additional numbered line per ACL entry. Reject
    # every extended ACL, including deny-only ACLs, so this check stays simple
    # and fail-closed rather than trying to interpret effective permissions.
    return result.returncode == 0 and len(result.stdout.splitlines()) == 1


wheel_is_root_only = root_only_wheel()


def component_is_protected(path: str, metadata: os.stat_result) -> bool:
    mode = stat.S_IMODE(metadata.st_mode)
    if metadata.st_uid != 0:
        return reject(f"{path!r} is owned by UID {metadata.st_uid}, not root")
    if mode & 0o002:
        return reject(f"{path!r} is world-writable (mode {mode:04o})")
    if mode & 0o020 and not (metadata.st_gid == 0 and wheel_is_root_only):
        return reject(f"{path!r} is group-writable by GID {metadata.st_gid}, which is not verified root-only wheel")
    if not path_has_no_extended_acl(path):
        return reject(f"{path!r} has an extended ACL or its ACL could not be inspected")
    return True


def tree_is_protected(path: str) -> bool:
    current = os.path.realpath(path)
    while True:
        try:
            metadata = os.stat(current)
        except OSError as exc:
            return reject(f"cannot inspect {current!r}: {exc.strerror}")
        if not component_is_protected(current, metadata):
            return False
        parent = os.path.dirname(current)
        if parent == current:
            return True
        current = parent


def import_path_is_protected(path: str) -> bool:
    current = os.path.realpath(path)
    while True:
        try:
            os.stat(current)
        except FileNotFoundError:
            parent = os.path.dirname(current)
            if parent == current:
                return reject(f"no existing ancestor for import path {path!r}")
            current = parent
            continue
        except OSError as exc:
            return reject(f"cannot inspect import path {current!r}: {exc.strerror}")
        return tree_is_protected(current)


candidate, simulation = sys.argv[1:]
resolved = os.path.realpath(candidate)
valid = (
    os.path.isabs(candidate)
    and resolved == resolved.strip()
    and "\r" not in resolved
    and "\n" not in resolved
    and os.path.isfile(resolved)
    and os.access(resolved, os.X_OK)
)
if not valid:
    reject("the path must name an existing executable with a safe absolute filename")
if valid and simulation != "1":
    valid = tree_is_protected(resolved)
if valid:
    check = r'''import os, sys
if sys.version_info < (3, 13):
    raise SystemExit(1)
for entry in sys.path:
    if entry:
        os.write(1, os.fsencode(os.path.realpath(entry)) + b"\0")
'''
    try:
        result = subprocess.run(
            [resolved, "-I", "-S", "-c", check],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        reject(f"could not start the isolated Python 3.13+ check ({type(exc).__name__})")
    else:
        if result.returncode != 0 or not result.stdout.endswith(b"\0"):
            reject("the isolated Python 3.13+ startup/import-path check failed")
        else:
            raw_imported_paths = result.stdout[:-1].split(b"\0")
            imported_paths = {os.fsdecode(raw_path) for raw_path in raw_imported_paths}
            if imported_paths and all(
                os.path.isabs(path)
                and "\r" not in path
                and "\n" not in path
                and (simulation == "1" or import_path_is_protected(path))
                for path in sorted(imported_paths)
            ):
                print(resolved)
                raise SystemExit(0)
            reject("the isolated Python import paths are invalid or not protected")
print(f"Rejected permission-app Python {candidate!r}: {rejection_reason or 'interpreter path is not protected'}.", file=sys.stderr)
raise SystemExit(1)
PY
}

if [ -n "${NOTESCTL_CAPABILITY_PYTHON:-}" ]; then
  # An explicit choice must pass as-is; never silently replace it.
  CAPABILITY_PYTHON_PATH=$(validate_capability_python "$NOTESCTL_CAPABILITY_PYTHON") || CAPABILITY_PYTHON_PATH=
else
  for capability_candidate in \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    /usr/local/bin/python3.13 \
    /opt/homebrew/bin/python3.13 \
    "$PYTHON_PATH"
  do
    if [ -x "$capability_candidate" ] && \
        CAPABILITY_PYTHON_PATH=$(validate_capability_python "$capability_candidate"); then
      break
    fi
  done
fi
if [ -z "$CAPABILITY_PYTHON_PATH" ]; then
  if [ -n "${NOTESCTL_CAPABILITY_PYTHON:-}" ]; then
    # 1.x installers told people to set this variable. A leftover setting must
    # not read like the old permission bug that the private runtime fixed.
    printf 'ERROR: NOTESCTL_CAPABILITY_PYTHON is set, so this installer did not use its own private Python. That override requires a protected root-owned Python 3.13+; world-writable paths, extended ACLs, and group-write access outside root-only wheel are refused. Standard Homebrew and Python.org installations do not qualify. To install normally, run unset NOTESCTL_CAPABILITY_PYTHON, remove it from your shell startup files (such as ~/.zshrc or ~/.zprofile), and run ./install.sh --from-source again. Nothing was installed.\n' >&2
  else
    printf 'ERROR: Capability Host requires a protected root-owned Python 3.13+; world-writable paths, extended ACLs, and group-write access outside root-only wheel are refused. Set NOTESCTL_CAPABILITY_PYTHON to a compliant interpreter.\n' >&2
  fi
  exit 1
fi
printf 'Python for commands: %s\n' "$PYTHON_PATH"
printf 'Python for permission apps: %s\n' "$CAPABILITY_PYTHON_PATH"

fi

for required_path in \
  "$SOURCE_DIR/notesctl" \
  "$SOURCE_DIR/install.sh" \
  "$SOURCE_DIR/uninstall.sh" \
  "$SOURCE_DIR/bin/notesctl" \
  "$SOURCE_DIR/bin/notesctl-editor" \
  "$SOURCE_DIR/notesctl-bridge.swift" \
  "$SOURCE_DIR/notesctl-permissions.swift" \
  "$SOURCE_DIR/notesctl-permissions-Info.plist" \
  "$SOURCE_DIR/notesctl-pasteboard.swift" \
  "$SOURCE_DIR/notesctl-transcribe.swift" \
  "$SOURCE_DIR/notesctl-url-handler.swift" \
  "$SOURCE_DIR/scripts/build_capability_archive.py" \
  "$SOURCE_DIR/scripts/paperkit_toolchain.py" \
  "$SOURCE_DIR/scripts/bootstrap_python.sh" \
  "$SOURCE_DIR/scripts/python-runtime.json" \
  "$SOURCE_DIR/scripts/prepare_python_runtime.py" \
  "$SOURCE_DIR/scripts/sign_payload.py" \
  "$SOURCE_DIR/scripts/local_signing.py" \
  "$SOURCE_DIR/notesctl-python-runtime.c" \
  "$SOURCE_DIR/notesctl-apple-events.entitlements" \
  "$SOURCE_DIR/notesctl-url-handler-Info.plist" \
  "$SOURCE_DIR/notesctl-link-service-Info.plist" \
  "$SOURCE_DIR/notesctl-link-setup.swift" \
  "$SOURCE_DIR/notesctl-link-setup-Info.plist" \
  "$SOURCE_DIR/notesctl-resolver-launchagent.plist" \
  "$SOURCE_DIR/notesctl-read-broker-launchagent.plist" \
  "$SOURCE_DIR/notesctl-editor-launchagent.plist" \
  "$SOURCE_DIR/notesctl-private.m" \
  "$SOURCE_DIR/notesctl-pencilkit.m" \
  "$SOURCE_DIR/notesctl-paper.m" \
  "$SOURCE_DIR/notesctl-paperkit-decode.swift" \
  "$SOURCE_DIR/notesctl-paperkit-create.swift" \
  "$SOURCE_DIR/notesctl-paperkit-create-main.swift" \
  "$SOURCE_DIR/notesctl-pencilkit-Info.plist" \
  "$SOURCE_DIR/.agents/plugins/marketplace.json" \
  "$SOURCE_DIR/plugins/notesctl" \
  "$SOURCE_DIR/.claude-plugin/marketplace.json" \
  "$SOURCE_DIR/plugins/claude-code"
do
  if [ ! -e "$required_path" ]; then
    printf 'ERROR: incomplete notesctl source distribution; missing %s.\n' "$required_path" >&2
    exit 1
  fi
done

# A payload for the account's own home works for any account: its sealed
# resources name sentinels, not this account's paths. Foundation resolves them
# from the account record, so the comparison uses that record, not $HOME.
ACCOUNT_HOME=$(/usr/bin/dscl . -read "/Users/$(/usr/bin/id -un)" NFSHomeDirectory 2>/dev/null | sed -n 's/^NFSHomeDirectory: //p')
LAYOUT=prefix
if [ "$FORCE_PORTABLE" -eq 1 ] || { [ -n "$ACCOUNT_HOME" ] && [ "$PREFIX" = "$ACCOUNT_HOME" ] && \
    [ "$BIN_DIR" = "$ACCOUNT_HOME/.local/bin" ]; }; then
  LAYOUT=portable
fi
if [ "$LAYOUT" = portable ]; then
  SOCKET_RESOURCE=portable-user
  MARKER_RESOURCE=portable-user
  CLI_RESOURCE=portable-user
else
  SOCKET_RESOURCE=$READ_BROKER_SOCKET
  MARKER_RESOURCE=$RESOLVER_ACTIVE
  CLI_RESOURCE="$BIN_DIR/notesctl"
fi
if [ "$MANAGED_PYTHON" -eq 1 ]; then
  PYTHON_RESOURCE=bundled
  PYTHON_RUNTIME_KIND=bundled-cpython
else
  PYTHON_RESOURCE=$CAPABILITY_PYTHON_PATH
  PYTHON_RUNTIME_KIND=embedded-pyc-archive
fi

case "$OUTPUT" in
  /*) ;;
  *) OUTPUT="$PWD/$OUTPUT" ;;
esac
if [ -e "$OUTPUT" ] || [ -L "$OUTPUT" ]; then
  printf 'ERROR: payload output already exists; choose a new folder: %s\n' "$OUTPUT" >&2
  exit 1
fi
mkdir -p "$OUTPUT"
OUTPUT_CREATED=1
WORK_DIR="$OUTPUT/.work"
PREBUILT="$OUTPUT/prebuilt"
STAGED_BIN_DIR="$PREBUILT/bin"
APPS_DIR="$PREBUILT/apps"
mkdir -p "$WORK_DIR" "$STAGED_BIN_DIR" "$APPS_DIR"
HOST_BUILD_APP="$APPS_DIR/$HOST_APP_NAME"
LINK_SERVICE_BUILD_APP="$APPS_DIR/$LINK_SERVICE_APP_NAME"
LINK_SETUP_BUILD_APP="$APPS_DIR/$LINK_SETUP_APP_NAME"

stage_helper() {
  compiled_path=$1
  helper_name=$2
  chmod 0755 "$compiled_path"
  mv -f "$compiled_path" "$STAGED_BIN_DIR/$helper_name"
}

# The apps show the NotesCTL icon: the setup window, the Dock, and the Full
# Disk Access tile all use the Capability Host's. Icons are cosmetic: actool
# ships with Xcode (not the Command Line Tools), and a simulated build skips it.
ICON_DIR=
if [ "$CAPABILITY_SIMULATION" -eq 0 ] && [ -d "$SOURCE_DIR/assets/NotesCTL.icon" ] && \
    xcrun --find actool >/dev/null 2>&1; then
  ICON_DIR="$WORK_DIR/icon"
  mkdir -p "$ICON_DIR"
  if ! xcrun actool "$SOURCE_DIR/assets/NotesCTL.icon" --compile "$ICON_DIR" \
      --platform macosx --minimum-deployment-target 26.0 --app-icon NotesCTL \
      --output-partial-info-plist "$WORK_DIR/icon.plist" >/dev/null; then
    printf 'WARNING: could not compile the NotesCTL icon; the apps will use the generic icon.\n' >&2
    ICON_DIR=
  fi
fi
install_app_icon() {
  [ -z "$ICON_DIR" ] || cp "$ICON_DIR/Assets.car" "$ICON_DIR/NotesCTL.icns" "$1/Contents/Resources/"
}

# --- Python package, launchers, installers, and LaunchAgent templates ---
cp -R "$SOURCE_DIR/notesctl" "$OUTPUT/notesctl"
find "$OUTPUT/notesctl" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
# Finder .DS_Store files and AppleDouble "._" companions (exFAT, FAT, SMB) are
# not package content; drop them from the staged copy.
find "$OUTPUT/notesctl" -type f \( -name .DS_Store -o -name '._*' \) -exec rm -f {} + 2>/dev/null || true
mkdir -p "$OUTPUT/bin"
for launcher in notesctl notesctl-editor
do
  install -m 0755 "$SOURCE_DIR/bin/$launcher" "$OUTPUT/bin/$launcher"
done
install -m 0755 "$SOURCE_DIR/install.sh" "$OUTPUT/install.sh"
install -m 0755 "$SOURCE_DIR/uninstall.sh" "$OUTPUT/uninstall.sh"
for template in \
  notesctl-read-broker-launchagent.plist \
  notesctl-resolver-launchagent.plist \
  notesctl-editor-launchagent.plist
do
  install -m 0644 "$SOURCE_DIR/$template" "$OUTPUT/$template"
done
if [ "$MANAGED_PYTHON" -eq 1 ]; then
  "$PYTHON_PATH" -I -S "$SOURCE_DIR/scripts/prepare_python_runtime.py" \
    --source "$NOTESCTL_RUNTIME_SOURCE" --destination "$PREBUILT/runtime"
fi

# Compile each role archive with the exact Python version that will execute
# it. Both the Swift host and the fixed C entry point embed this pyc-only archive.
# The managed app library is sealed by the app signature, separate from the CLI.
CAPABILITY_ARCHIVE="$WORK_DIR/notesctl-capability-runtime.pyz"
LINK_SERVICE_ARCHIVE="$WORK_DIR/notesctl-link-service-runtime.pyz"
if ! "$CAPABILITY_PYTHON_PATH" -I -S "$SOURCE_DIR/scripts/build_capability_archive.py" \
    --role host --package-dir "$SOURCE_DIR/notesctl" --output "$CAPABILITY_ARCHIVE"; then
  printf 'ERROR: failed to build the embedded Capability Host Python archive; the existing host was preserved.\n' >&2
  exit 1
fi
if ! "$CAPABILITY_PYTHON_PATH" -I -S "$SOURCE_DIR/scripts/build_capability_archive.py" \
    --role link-service --package-dir "$SOURCE_DIR/notesctl" --output "$LINK_SERVICE_ARCHIVE"; then
  printf 'ERROR: failed to build the embedded Link Service Python archive; the existing services were preserved.\n' >&2
  exit 1
fi
chmod 0644 "$CAPABILITY_ARCHIVE"
chmod 0644 "$LINK_SERVICE_ARCHIVE"

PAPERKIT_TOOLCHAIN_REPORT="$WORK_DIR/paperkit-toolchain.json"
PAPERKIT_SELECTION=none
PAPERKIT_SELECTION_REASON=swiftc_not_found
PAPERKIT_SELECTED_DEVELOPER_DIR=
PAPERKIT_ACTIVE_XCODE=
PAPERKIT_ACTIVE_SDK=
PAPERKIT_SELECTED_XCODE=
PAPERKIT_SELECTED_SDK=
PAPERKIT_DECODE_STATUS=omitted
PAPERKIT_DECODE_REASON=swiftc_not_found
PAPERKIT_DECODE_TOOLCHAIN=none
PAPERKIT_DECODE_SELF_TEST=skipped
PAPERKIT_DECODE_SELF_TEST_REASON=helper_not_built
PAPERKIT_CREATE_STATUS=omitted
PAPERKIT_CREATE_REASON=swiftc_not_found
PAPERKIT_CREATE_TOOLCHAIN=none
PAPERKIT_CREATE_SELF_TEST=skipped
PAPERKIT_CREATE_SELF_TEST_REASON=helper_not_built

if command -v swiftc >/dev/null 2>&1; then
  if "$PYTHON_PATH" -I -S "$SOURCE_DIR/scripts/paperkit_toolchain.py" \
      --target "$PAPERKIT_MACOS_TARGET" --output "$PAPERKIT_TOOLCHAIN_REPORT"; then
    PAPERKIT_SELECTION=$("$PYTHON_PATH" -I -S -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["selection"])' "$PAPERKIT_TOOLCHAIN_REPORT")
    PAPERKIT_SELECTION_REASON=$("$PYTHON_PATH" -I -S -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("reason") or "")' "$PAPERKIT_TOOLCHAIN_REPORT")
    PAPERKIT_SELECTED_DEVELOPER_DIR=$("$PYTHON_PATH" -I -S -c 'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")).get("selected") or {}; print(p.get("developerDir") or "")' "$PAPERKIT_TOOLCHAIN_REPORT")
    PAPERKIT_ACTIVE_XCODE=$("$PYTHON_PATH" -I -S -c 'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")).get("active") or {}; print(p.get("xcodeVersion") or "unknown")' "$PAPERKIT_TOOLCHAIN_REPORT")
    PAPERKIT_ACTIVE_SDK=$("$PYTHON_PATH" -I -S -c 'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")).get("active") or {}; print(p.get("sdkVersion") or "unknown")' "$PAPERKIT_TOOLCHAIN_REPORT")
    PAPERKIT_SELECTED_XCODE=$("$PYTHON_PATH" -I -S -c 'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")).get("selected") or {}; print(p.get("xcodeVersion") or "unknown")' "$PAPERKIT_TOOLCHAIN_REPORT")
    PAPERKIT_SELECTED_SDK=$("$PYTHON_PATH" -I -S -c 'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")).get("selected") or {}; print(p.get("sdkVersion") or "unknown")' "$PAPERKIT_TOOLCHAIN_REPORT")
  else
    PAPERKIT_SELECTION_REASON=toolchain_probe_failed
    "$PYTHON_PATH" -I -S - "$PAPERKIT_TOOLCHAIN_REPORT" <<'PY'
import json
import sys

with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump({
        "schemaVersion": 1,
        "requiredAPIs": ["ShapeMarkup", "Markup", "PaperMarkup.subelements"],
        "selection": "none",
        "reason": "toolchain_probe_failed",
        "active": None,
        "selected": None,
    }, handle, sort_keys=True)
    handle.write("\n")
PY
  fi
fi

paperkit_swiftc() {
  if [ "$PAPERKIT_SELECTION" = "alternate" ]; then
    DEVELOPER_DIR="$PAPERKIT_SELECTED_DEVELOPER_DIR" xcrun --sdk macosx swiftc "$@"
  else
    swiftc "$@"
  fi
}

RUNTIME_OS_MAJOR=$(sw_vers -productVersion 2>/dev/null | awk -F. '{print $1}' || true)
case "$RUNTIME_OS_MAJOR" in
  ''|*[!0-9]*) RUNTIME_OS_MAJOR=0 ;;
esac

paperkit_runtime_self_test() {
  helper_path=$1
  helper_name=$2
  if [ "$RUNTIME_OS_MAJOR" -lt 27 ] && [ "${NOTESCTL_TEST_PAPERKIT_SELF_TEST:-0}" != "1" ]; then
    return 2
  fi
  if [ "$CAPABILITY_SIMULATION" = "1" ] && [ "${NOTESCTL_TEST_PAPERKIT_SELF_TEST:-0}" != "1" ]; then
    return 2
  fi
  "$PYTHON_PATH" -I -S - "$helper_path" "$helper_name" <<'PY'
import json
import math
import os
import signal
import subprocess
import sys
import time

helper_path, helper_name = sys.argv[1:]
try:
    timeout_seconds = float(
        os.environ.get("NOTESCTL_TEST_PAPERKIT_SELF_TEST_TIMEOUT", "15")
    )
except ValueError:
    raise SystemExit(1)
if not math.isfinite(timeout_seconds) or not 0.05 <= timeout_seconds <= 15:
    raise SystemExit(1)


def signal_process_group(process: subprocess.Popen[bytes], value: int) -> None:
    try:
        os.killpg(process.pid, value)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.send_signal(value)
        except ProcessLookupError:
            pass


def terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    signal_process_group(process, signal.SIGTERM)
    # Do not reap the group leader before the final kill: its unreaped PID
    # keeps the process-group ID reserved throughout the TERM grace period.
    time.sleep(min(1.0, timeout_seconds))
    signal_process_group(process, signal.SIGKILL)
    process.communicate()


try:
    process = subprocess.Popen(
        [helper_path, "--self-test"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
except OSError:
    raise SystemExit(1)
try:
    output, _ = process.communicate(timeout=timeout_seconds)
except subprocess.TimeoutExpired:
    terminate_process_group(process)
    print(
        f"WARNING: {helper_name} self-test timed out after "
        f"{timeout_seconds:g} seconds.",
        file=sys.stderr,
    )
    raise SystemExit(1)
if process.returncode != 0 or len(output) > 4096:
    raise SystemExit(1)
try:
    payload = json.loads(output.decode("utf-8"))
except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
    raise SystemExit(1)
raise SystemExit(0 if payload == {"status": "ok", "selfTest": True} else 1)
PY
}

# --- Public write helper (Swift, AppleScript -> Notes.app) ---
if command -v swiftc >/dev/null 2>&1; then
  if swiftc -target "$COMMON_MACOS_TARGET" -O -framework Foundation -o "$WORK_DIR/notesctl-bridge" "$SOURCE_DIR/notesctl-bridge.swift"; then
    stage_helper "$WORK_DIR/notesctl-bridge" notesctl-bridge
    printf 'Compiled notesctl-bridge\n'
  else
    printf 'WARNING: failed to compile notesctl-bridge; it will be omitted from the new generation, so plain create will fall back to osascript and other public writes will be unavailable.\n' >&2
  fi
  # --- Setup window (SwiftUI) ---
  if swiftc -target "$COMMON_MACOS_TARGET" -O -framework SwiftUI -framework AppKit -framework Security \
      -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$SOURCE_DIR/notesctl-permissions-Info.plist" \
      -o "$WORK_DIR/notesctl-permissions" "$SOURCE_DIR/notesctl-permissions.swift"; then
    stage_helper "$WORK_DIR/notesctl-permissions" notesctl-permissions
    printf 'Compiled notesctl-permissions\n'
  else
    printf 'WARNING: failed to compile notesctl-permissions; it will be omitted from the new generation and onboarding will fall back to System Settings.\n' >&2
  fi
  # Pasteboard access must remain in the unprivileged caller process. Never
  # copy this helper into the Full Disk Access CapabilityRuntime bundle.
  if swiftc -target "$COMMON_MACOS_TARGET" -O -framework Foundation -framework AppKit -framework UniformTypeIdentifiers \
      -o "$WORK_DIR/notesctl-pasteboard" "$SOURCE_DIR/notesctl-pasteboard.swift"; then
    stage_helper "$WORK_DIR/notesctl-pasteboard" notesctl-pasteboard
    printf 'Compiled unprivileged notesctl-pasteboard\n'
  else
    printf 'ERROR: failed to compile the unprivileged pasteboard helper; the existing generation was preserved.\n' >&2
    exit 1
  fi
  # --- Optional resilient-link onboarding app ---
  if swiftc -target "$COMMON_MACOS_TARGET" -O -framework Foundation -framework AppKit \
      -o "$WORK_DIR/notesctl-link-setup" "$SOURCE_DIR/notesctl-link-setup.swift"; then
    mkdir -p "$LINK_SETUP_BUILD_APP/Contents/MacOS" "$LINK_SETUP_BUILD_APP/Contents/Resources"
    install -m 0755 "$WORK_DIR/notesctl-link-setup" "$LINK_SETUP_BUILD_APP/Contents/MacOS/NotesCTL Resilient Links"
    cp "$SOURCE_DIR/notesctl-link-setup-Info.plist" "$LINK_SETUP_BUILD_APP/Contents/Info.plist"
    install_app_icon "$LINK_SETUP_BUILD_APP"
    printf '%s\n' "$CLI_RESOURCE" > "$LINK_SETUP_BUILD_APP/Contents/Resources/notesctl-cli-path"
    printf 'Staged NotesCTL Resilient Links\n'
  else
    printf 'WARNING: failed to compile notesctl-link-setup; the Resilient Links onboarding app will be omitted from the new generation.\n' >&2
  fi
  # --- Offline transcription helper (Speech framework) ---
  if swiftc -target "$COMMON_MACOS_TARGET" -O -framework Foundation -framework AVFoundation -framework Speech -o "$WORK_DIR/notesctl-transcribe" "$SOURCE_DIR/notesctl-transcribe.swift"; then
    stage_helper "$WORK_DIR/notesctl-transcribe" notesctl-transcribe
    printf 'Compiled notesctl-transcribe\n'
  else
    printf 'WARNING: failed to compile notesctl-transcribe; it will be omitted from the new generation and offline transcription will be unavailable.\n' >&2
  fi
  # --- Broker-only Full Disk Access Capability Host ---
  if swiftc -target "$COMMON_MACOS_TARGET" -O -D CAPABILITY_HOST -framework Foundation -framework AppKit -framework CoreServices -framework Speech \
      -framework Security \
      -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __nctl_pyz -Xlinker "$CAPABILITY_ARCHIVE" \
      -o "$WORK_DIR/notesctl-capability-host" "$SOURCE_DIR/notesctl-url-handler.swift"; then
    mkdir -p "$HOST_BUILD_APP/Contents/MacOS" "$HOST_BUILD_APP/Contents/Resources"
    install -m 0755 "$WORK_DIR/notesctl-capability-host" "$HOST_BUILD_APP/Contents/MacOS/NotesCTL Capability Host"
    cp "$SOURCE_DIR/notesctl-url-handler-Info.plist" "$HOST_BUILD_APP/Contents/Info.plist"
    install_app_icon "$HOST_BUILD_APP"
    printf '%s\n' "$SOCKET_RESOURCE" > "$HOST_BUILD_APP/Contents/Resources/notesctl-read-broker-socket-path"
  else
    printf 'ERROR: failed to compile the sealed NotesCTL Capability Host; the existing host was preserved.\n' >&2
    exit 1
  fi
  # --- Unprivileged notesctl:// URL router and loopback resolver ---
  if swiftc -target "$COMMON_MACOS_TARGET" -O -D LINK_SERVICE -framework Foundation -framework AppKit -framework CoreServices \
      -framework Security \
      -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __nctl_pyz -Xlinker "$LINK_SERVICE_ARCHIVE" \
      -o "$WORK_DIR/notesctl-link-service" "$SOURCE_DIR/notesctl-url-handler.swift"; then
    mkdir -p "$LINK_SERVICE_BUILD_APP/Contents/MacOS" "$LINK_SERVICE_BUILD_APP/Contents/Resources"
    install -m 0755 "$WORK_DIR/notesctl-link-service" "$LINK_SERVICE_BUILD_APP/Contents/MacOS/NotesCTL Link Service"
    cp "$SOURCE_DIR/notesctl-link-service-Info.plist" "$LINK_SERVICE_BUILD_APP/Contents/Info.plist"
    install_app_icon "$LINK_SERVICE_BUILD_APP"
    printf '%s\n' "$SOCKET_RESOURCE" > "$LINK_SERVICE_BUILD_APP/Contents/Resources/notesctl-read-broker-socket-path"
    printf '%s\n' "$MARKER_RESOURCE" > "$LINK_SERVICE_BUILD_APP/Contents/Resources/notesctl-resolver-active-marker-path"
  else
    printf 'ERROR: failed to compile the unprivileged NotesCTL Link Service; the existing services were preserved.\n' >&2
    exit 1
  fi
  # --- PaperKit decoder (full-fidelity PKStroke decode + typed-shape handling + exact PDF-vector fallback) ---
  PAPERKIT_DECODE_REASON=$PAPERKIT_SELECTION_REASON
  PAPERKIT_DECODE_TOOLCHAIN=$PAPERKIT_SELECTION
  if [ -f "$SOURCE_DIR/notesctl-paperkit-decode.swift" ] && [ "$PAPERKIT_SELECTION" != "none" ] && \
      paperkit_swiftc -target "$PAPERKIT_MACOS_TARGET" -O \
      -framework Foundation -framework AppKit -framework CoreData -framework PaperKit -framework PencilKit \
      -Xlinker -F -Xlinker /System/Library/PrivateFrameworks \
      -Xlinker -framework -Xlinker Coherence \
      -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$SOURCE_DIR/notesctl-pencilkit-Info.plist" \
      -o "$WORK_DIR/notesctl-paperkit-decode" "$SOURCE_DIR/notesctl-paperkit-decode.swift"; then
    PAPERKIT_DECODE_REASON=
    if paperkit_runtime_self_test "$WORK_DIR/notesctl-paperkit-decode" notesctl-paperkit-decode; then
      PAPERKIT_DECODE_SELF_TEST=passed
      PAPERKIT_DECODE_SELF_TEST_REASON=
      PAPERKIT_DECODE_STATUS=built
      stage_helper "$WORK_DIR/notesctl-paperkit-decode" notesctl-paperkit-decode
      printf 'Compiled notesctl-paperkit-decode\n'
    else
      self_test_status=$?
      if [ "$self_test_status" -eq 2 ]; then
        PAPERKIT_DECODE_SELF_TEST=skipped
        PAPERKIT_DECODE_SELF_TEST_REASON=requires_macos_27_runtime
        PAPERKIT_DECODE_STATUS=built
        stage_helper "$WORK_DIR/notesctl-paperkit-decode" notesctl-paperkit-decode
        printf 'Compiled notesctl-paperkit-decode\n'
      else
        PAPERKIT_DECODE_SELF_TEST=failed
        PAPERKIT_DECODE_SELF_TEST_REASON=runtime_self_test_failed
        PAPERKIT_DECODE_REASON=runtime_self_test_failed
        rm -f "$WORK_DIR/notesctl-paperkit-decode"
      fi
    fi
  else
    if [ "$PAPERKIT_SELECTION" != "none" ] && [ ! -f "$SOURCE_DIR/notesctl-paperkit-decode.swift" ]; then
      PAPERKIT_DECODE_REASON=source_missing
    elif [ "$PAPERKIT_SELECTION" != "none" ]; then
      PAPERKIT_DECODE_REASON=compile_failed
    fi
  fi
  # --- PaperKit drawing creator (all 8 inks, opacity, bounded shape-to-stroke fallback) ---
  PAPERKIT_CREATE_REASON=
  if [ "$PAPERKIT_SELECTION" = "none" ]; then
    PAPERKIT_CREATE_TOOLCHAIN=active
  else
    PAPERKIT_CREATE_TOOLCHAIN=$PAPERKIT_SELECTION
  fi
  if [ -f "$SOURCE_DIR/notesctl-paperkit-create.swift" ] && paperkit_swiftc -target "$PAPERKIT_MACOS_TARGET" -O \
      -framework Foundation -framework AppKit -framework PencilKit -framework PaperKit \
      -Xlinker -F -Xlinker /System/Library/PrivateFrameworks \
      -Xlinker -framework -Xlinker Coherence \
      -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$SOURCE_DIR/notesctl-pencilkit-Info.plist" \
      -o "$WORK_DIR/notesctl-paperkit-create" "$SOURCE_DIR/notesctl-paperkit-create.swift" "$SOURCE_DIR/notesctl-paperkit-create-main.swift"; then
    if paperkit_runtime_self_test "$WORK_DIR/notesctl-paperkit-create" notesctl-paperkit-create; then
      PAPERKIT_CREATE_SELF_TEST=passed
      PAPERKIT_CREATE_SELF_TEST_REASON=
      PAPERKIT_CREATE_STATUS=built
      stage_helper "$WORK_DIR/notesctl-paperkit-create" notesctl-paperkit-create
      printf 'Compiled notesctl-paperkit-create\n'
    else
      self_test_status=$?
      if [ "$self_test_status" -eq 2 ]; then
        PAPERKIT_CREATE_SELF_TEST=skipped
        PAPERKIT_CREATE_SELF_TEST_REASON=requires_macos_27_runtime
        PAPERKIT_CREATE_STATUS=built
        stage_helper "$WORK_DIR/notesctl-paperkit-create" notesctl-paperkit-create
        printf 'Compiled notesctl-paperkit-create\n'
      else
        PAPERKIT_CREATE_SELF_TEST=failed
        PAPERKIT_CREATE_SELF_TEST_REASON=runtime_self_test_failed
        PAPERKIT_CREATE_REASON=runtime_self_test_failed
        rm -f "$WORK_DIR/notesctl-paperkit-create"
      fi
    fi
  else
    if [ ! -f "$SOURCE_DIR/notesctl-paperkit-create.swift" ]; then
      PAPERKIT_CREATE_REASON=source_missing
    else
      PAPERKIT_CREATE_REASON=compile_failed
    fi
  fi
else
  printf 'ERROR: swiftc is required to build the sealed NotesCTL Capability Host; the existing host was preserved.\n' >&2
  exit 1
fi

if [ "$PAPERKIT_SELECTION" = "alternate" ]; then
  printf 'The selected developer tools use %s with the macOS %s SDK.\n' "$PAPERKIT_ACTIVE_XCODE" "$PAPERKIT_ACTIVE_SDK"
  printf 'Using %s with the macOS %s SDK at %s for PaperKit builds only.\n' \
    "$PAPERKIT_SELECTED_XCODE" "$PAPERKIT_SELECTED_SDK" "$PAPERKIT_SELECTED_DEVELOPER_DIR"
  printf 'The global Xcode selection was not changed.\n'
fi
paperkit_omission_hint() {
  helper_name=$1
  reason=$2
  case "$reason" in
    no_compatible_toolchain)
      printf '%s was omitted because no installed developer toolchain exposes the required PaperKit APIs. Install Xcode 27 or newer with the macOS 27 SDK, then run ./install.sh --from-source again.\n' "$helper_name" >&2
      ;;
    compile_failed)
      printf '%s was omitted because its full source build failed. Rerun ./install.sh --from-source and inspect the compiler error.\n' "$helper_name" >&2
      ;;
    runtime_self_test_failed)
      printf '%s was omitted because it compiled but could not load on this macOS runtime. Update macOS or Xcode, then run ./install.sh --from-source again.\n' "$helper_name" >&2
      ;;
    toolchain_probe_failed)
      printf '%s was omitted because the PaperKit toolchain probe failed. Rerun ./install.sh --from-source and inspect the probe error.\n' "$helper_name" >&2
      ;;
    source_missing)
      printf '%s was omitted because its source file is missing. Restore the complete NotesCTL source distribution, then run ./install.sh --from-source again.\n' "$helper_name" >&2
      ;;
    swiftc_not_found)
      printf '%s was omitted because swiftc is unavailable. Install Xcode command-line tools, then run ./install.sh --from-source again.\n' "$helper_name" >&2
      ;;
  esac
}

if [ "$PAPERKIT_DECODE_STATUS" != "built" ]; then
  printf 'PaperKit vector decoding was omitted. Raster Paper previews and SVG import preflight remain available.\n' >&2
  paperkit_omission_hint notesctl-paperkit-decode "$PAPERKIT_DECODE_REASON"
fi
if [ "$PAPERKIT_CREATE_STATUS" != "built" ]; then
  paperkit_omission_hint notesctl-paperkit-create "$PAPERKIT_CREATE_REASON"
fi

"$PYTHON_PATH" -I -S - "$PAPERKIT_TOOLCHAIN_REPORT" "$STAGED_BIN_DIR/$BUILD_REPORT_NAME" \
  "$PAPERKIT_DECODE_STATUS" "$PAPERKIT_DECODE_REASON" "$PAPERKIT_DECODE_TOOLCHAIN" \
  "$PAPERKIT_DECODE_SELF_TEST" "$PAPERKIT_DECODE_SELF_TEST_REASON" \
  "$PAPERKIT_CREATE_STATUS" "$PAPERKIT_CREATE_REASON" "$PAPERKIT_CREATE_TOOLCHAIN" \
  "$PAPERKIT_CREATE_SELF_TEST" "$PAPERKIT_CREATE_SELF_TEST_REASON" <<'PY'
import json
import os
import sys

(
    toolchain_path,
    destination,
    decode_status,
    decode_reason,
    decode_toolchain,
    decode_self_test,
    decode_self_test_reason,
    create_status,
    create_reason,
    create_toolchain,
    create_self_test,
    create_self_test_reason,
) = sys.argv[1:]
with open(toolchain_path, encoding="utf-8") as handle:
    toolchain = json.load(handle)
payload = {
    "schemaVersion": 1,
    "paperkit": {
        "toolchain": toolchain,
        "helpers": {
            "decode": {
                "status": decode_status,
                "reason": decode_reason or None,
                "toolchain": decode_toolchain,
                "selfTest": {
                    "status": decode_self_test,
                    "reason": decode_self_test_reason or None,
                },
            },
            "create": {
                "status": create_status,
                "reason": create_reason or None,
                "toolchain": create_toolchain,
                "selfTest": {
                    "status": create_self_test,
                    "reason": create_self_test_reason or None,
                },
            },
        },
    },
}
encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
if len(encoded.encode("utf-8")) > 64 * 1024:
    raise SystemExit("NotesCTL build report exceeds 64 KiB")
descriptor = os.open(
    destination,
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
    0o644,
)
with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
    handle.write(encoded)
PY

# --- Deep write helper (ObjC, NotesShared via runtime dlopen) ---
if command -v clang >/dev/null 2>&1; then
  if clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O -framework Foundation -framework AppKit -framework CoreData -framework LinkPresentation -framework PencilKit -framework PaperKit -framework Security -sectcreate __TEXT __info_plist "$SOURCE_DIR/notesctl-pencilkit-Info.plist" -o "$WORK_DIR/notesctl-private" "$SOURCE_DIR/notesctl-private.m"; then
    stage_helper "$WORK_DIR/notesctl-private" notesctl-private
    printf 'Compiled notesctl-private\n'
  else
    printf 'WARNING: failed to compile notesctl-private; it will be omitted from the new generation and deep --private writes will be unavailable.\n' >&2
  fi
  # --- PencilKit helper (drawing decode/create). Needs an embedded Info.plist
  #     with a CFBundleIdentifier or PKReplicaManager crashes in CFPreferences. ---
  if clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O -framework Foundation -framework AppKit -framework PencilKit \
      -sectcreate __TEXT __info_plist "$SOURCE_DIR/notesctl-pencilkit-Info.plist" \
      -o "$WORK_DIR/notesctl-pencilkit" "$SOURCE_DIR/notesctl-pencilkit.m"; then
    stage_helper "$WORK_DIR/notesctl-pencilkit" notesctl-pencilkit
    printf 'Compiled notesctl-pencilkit\n'
  else
    printf 'WARNING: failed to compile notesctl-pencilkit; it will be omitted from the new generation and classic drawing decode/create will be unavailable.\n' >&2
  fi
  if [ -f "$SOURCE_DIR/notesctl-paper.m" ] && clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O -framework Foundation -framework AppKit -framework PencilKit -framework PaperKit \
      -sectcreate __TEXT __info_plist "$SOURCE_DIR/notesctl-pencilkit-Info.plist" -lsqlite3 \
      -o "$WORK_DIR/notesctl-paper" "$SOURCE_DIR/notesctl-paper.m"; then
    stage_helper "$WORK_DIR/notesctl-paper" notesctl-paper
    printf 'Compiled notesctl-paper\n'
  else
    printf 'WARNING: failed to compile notesctl-paper; it will be omitted from the new generation and Paper decode will fall back to raster only.\n' >&2
  fi
else
  printf 'WARNING: clang not found; notesctl-private, notesctl-pencilkit, and notesctl-paper will be omitted from the new generation.\n' >&2
fi

# A permission app contains a fixed entry point, never a general Python command.
stage_app_python() {
  runtime_app=$1
  runtime_payload=$2
  "$PYTHON_PATH" -I -S "$SOURCE_DIR/scripts/prepare_python_runtime.py" \
    --source "$NOTESCTL_RUNTIME_SOURCE" --destination "$runtime_app" --app
  clang -target "$COMMON_MACOS_TARGET" -O -Wall -Wextra -Werror \
    -I "$NOTESCTL_RUNTIME_SOURCE/include/python$NOTESCTL_RUNTIME_SERIES" \
    -L "$NOTESCTL_RUNTIME_SOURCE/lib" "-lpython$NOTESCTL_RUNTIME_SERIES" \
    -framework CoreFoundation -framework Security \
    -Wl,-rpath,@executable_path/../Frameworks \
    -sectcreate __TEXT __nctl_pyz "$runtime_payload" \
    -o "$runtime_app/Contents/MacOS/NotesCTL Python Runtime" \
    "$SOURCE_DIR/notesctl-python-runtime.c"
}

if [ "$MANAGED_PYTHON" -eq 1 ]; then
  stage_app_python "$HOST_BUILD_APP" "$CAPABILITY_ARCHIVE"
  stage_app_python "$LINK_SERVICE_BUILD_APP" "$LINK_SERVICE_ARCHIVE"
fi
printf '%s\n' "$PYTHON_RESOURCE" > "$LINK_SERVICE_BUILD_APP/Contents/Resources/notesctl-capability-python-path"
printf '%s\n' "$PYTHON_RESOURCE" > "$HOST_BUILD_APP/Contents/Resources/notesctl-capability-python-path"
CAPABILITY_RUNTIME="$HOST_BUILD_APP/Contents/Resources/CapabilityRuntime"
mkdir -p "$CAPABILITY_RUNTIME/bin"
for capability_helper in notesctl-bridge notesctl-private notesctl-transcribe notesctl-pencilkit notesctl-paper notesctl-paperkit-decode notesctl-paperkit-create
do
  if [ -x "$STAGED_BIN_DIR/$capability_helper" ]; then
    install -m 0755 "$STAGED_BIN_DIR/$capability_helper" "$CAPABILITY_RUNTIME/bin/$capability_helper"
  fi
done
# The sealed runtime metadata names paths relative to the folder that holds the
# apps, so the same signed bundle is valid in every account (format 4).
"$PYTHON_PATH" -I -S - "$HOST_BUILD_APP/Contents/Resources/capability-runtime.json" "$PYTHON_RESOURCE" "$CAPABILITY_RUNTIME" "$HOST_APP_NAME" "$LINK_SERVICE_APP_NAME" "$PYTHON_RUNTIME_KIND" <<'PY'
import json
import os
import sys

destination, python, runtime, host_app, link_app, python_kind = sys.argv[1:]
helpers = sorted(os.listdir(os.path.join(runtime, "bin")))
with open(destination, "w", encoding="utf-8") as handle:
    json.dump({
        "version": 4,
        "role": "capability-host",
        "python": python,
        "pythonRuntime": python_kind,
        "archiveSection": "__TEXT,__nctl_pyz",
        "runtime": "CapabilityRuntime",
        "capabilityHostAppPath": host_app,
        "capabilityHostBundleIdentifier": "net.macstories.notesctl.url-handler",
        "linkServiceAppPath": link_app,
        "linkServiceBundleIdentifier": "net.macstories.notesctl.link-service",
        "resolverExecutable": link_app + "/Contents/MacOS/NotesCTL Link Service",
        "helpers": helpers,
    }, handle, sort_keys=True)
    handle.write("\n")
PY
"$PYTHON_PATH" -I -S - "$LINK_SERVICE_BUILD_APP/Contents/Resources/link-runtime.json" "$PYTHON_RESOURCE" "$LINK_SERVICE_APP_NAME" "$PYTHON_RUNTIME_KIND" <<'PY'
import json
import sys

destination, python, app, python_kind = sys.argv[1:]
with open(destination, "w", encoding="utf-8") as handle:
    json.dump({
        "version": 2,
        "role": "unprivileged-link-service",
        "python": python,
        "pythonRuntime": python_kind,
        "archiveSection": "__TEXT,__nctl_pyz",
        "bundleIdentifier": "net.macstories.notesctl.link-service",
        "resolverExecutable": app + "/Contents/MacOS/NotesCTL Link Service",
        "unprivileged": True,
    }, handle, sort_keys=True)
    handle.write("\n")
PY
# The host carries the Codex plugin marketplace, so
#   codex plugin marketplace add "<host>/Contents/Resources"
# installs the plugin that matches this exact build.
mkdir -p "$HOST_BUILD_APP/Contents/Resources/.agents/plugins" "$HOST_BUILD_APP/Contents/Resources/plugins"
cp "$SOURCE_DIR/.agents/plugins/marketplace.json" "$HOST_BUILD_APP/Contents/Resources/.agents/plugins/marketplace.json"
cp -R "$SOURCE_DIR/plugins/notesctl" "$HOST_BUILD_APP/Contents/Resources/plugins/notesctl"
mkdir -p "$HOST_BUILD_APP/Contents/Resources/.claude-plugin"
cp "$SOURCE_DIR/.claude-plugin/marketplace.json" "$HOST_BUILD_APP/Contents/Resources/.claude-plugin/marketplace.json"
cp -R "$SOURCE_DIR/plugins/claude-code" "$HOST_BUILD_APP/Contents/Resources/plugins/claude-code"

# --- Sign inside out, then prove each app is sealed ---
SIGN_REPORT="$WORK_DIR/signing.json"
set -- --payload "$OUTPUT" --identity "$SIGN_IDENTITY" --signing-directory "$SIGNING_DIRECTORY" --report "$SIGN_REPORT"
[ "$RELEASE" -eq 0 ] || set -- "$@" --release
if ! "$PYTHON_PATH" -I -S "$SOURCE_DIR/scripts/sign_payload.py" "$@"; then
  if [ "$SIGN_IDENTITY" = "-" ]; then
    printf 'ERROR: could not ad-hoc seal the NotesCTL Capability Host.\n' >&2
  else
    printf 'ERROR: stable Capability Host signing failed; the existing host was not replaced.\n' >&2
  fi
  exit 4
fi
for built_app in "$HOST_BUILD_APP" "$LINK_SERVICE_BUILD_APP" "$LINK_SETUP_BUILD_APP"
do
  [ -d "$built_app" ] || continue
  if ! codesign --verify --deep --strict "$built_app" >/dev/null 2>&1; then
    printf 'ERROR: strict verification of %s failed.\n' "$(basename "$built_app")" >&2
    exit 1
  fi
done
if [ "$MANAGED_PYTHON" -eq 1 ]; then
  "$HOST_BUILD_APP/Contents/MacOS/NotesCTL Python Runtime" --runtime-info >/dev/null
  "$LINK_SERVICE_BUILD_APP/Contents/MacOS/NotesCTL Python Runtime" --runtime-info >/dev/null
  "$PREBUILT/runtime/bin/python$NOTESCTL_RUNTIME_SERIES" -I -S -c \
    'import ctypes, sqlite3, ssl, urllib.request, xml.etree.ElementTree; assert ssl.create_default_context().get_ca_certs()'
fi

# --- distribution.json: what install.sh needs to know about this payload ---
"$PYTHON_PATH" -I -S - "$OUTPUT/distribution.json" "$SIGN_REPORT" "$SOURCE_DIR/notesctl/__init__.py" \
  "$NATIVE_ARCH" "$LAYOUT" "$PREFIX" "$BIN_DIR" "$PYTHON_RUNTIME_KIND" "$PYTHON_PATH" \
  "${NOTESCTL_RUNTIME_SERIES:-}" "${NOTESCTL_RUNTIME_VERSION:-}" <<'PY'
import json
import re
import sys

(
    destination, report, package_init, architecture, layout, prefix, bin_dir,
    runtime_kind, cli_python, series, python_version,
) = sys.argv[1:]
with open(report, encoding="utf-8") as handle:
    signing = json.load(handle)
with open(package_init, encoding="utf-8") as handle:
    version = re.search(r'^VERSION = "([^"]+)"', handle.read(), re.M).group(1)
# plutil reads this file in install.sh before any Python runs, and plutil
# cannot represent JSON null: absent keys mean "not applicable".
payload = {
    "format": 1,
    "version": version,
    "architecture": architecture,
    "minimumMacOS": "26.0",
    "layout": layout,
    "pythonRuntime": "bundled-cpython" if runtime_kind == "bundled-cpython" else "external",
    "signing": signing["kind"],
    "signingIdentity": signing["identity"],
    "hardenedRuntime": signing["hardenedRuntime"],
}
if layout == "prefix":
    payload["prefix"] = prefix
    payload["binDir"] = bin_dir
if runtime_kind == "bundled-cpython":
    payload["pythonSeries"] = series
    payload["pythonVersion"] = python_version
else:
    payload["cliPython"] = cli_python
if signing.get("teamID"):
    payload["teamID"] = signing["teamID"]
with open(destination, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
rm -rf "$WORK_DIR"
WORK_DIR=
printf 'Built NotesCTL payload -> %s\n' "$OUTPUT"

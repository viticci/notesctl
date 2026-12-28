#!/bin/sh
# Install NotesCTL for this account. Everything stays in user space, and nothing
# needs sudo: the commands go into ~/.local/bin, the apps into ~/Applications, the
# background jobs into ~/Library/LaunchAgents, and everything else into
# ~/Library/Application Support/NotesCTL/Client. Before 1.2.0 that last part was
# spread over ~/.local/bin and ~/.local/share/notesctl; an upgrade moves it.
#
#   ./install.sh                  Download the latest release with
#                                 scripts/download_release.sh, then install it.
#   ./install.sh --from-source    Build this checkout with scripts/build_payload.sh
#                                 into a temporary folder, then install that payload.
#   ./install.sh --prebuilt APP   Verify "Install NotesCTL.app" and install its payload.
#
# All of them share one transaction: stage the new generation beside its
# destinations, stop the running services once, publish every path with
# rollback, then start the services and probe the Capability Host.
set -eu

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Downloads the latest signed release and installs it, unless you choose
--from-source or --prebuilt.

Options:
  --from-source         Build this checkout instead, signed with your own certificate
  --prebuilt APP        Install the payload of a verified "Install NotesCTL.app"
  --allow-local-build   With --prebuilt, accept a locally signed (not notarized) installer
  --migrate-signing     Accept a new signing identity; macOS permissions must be granted again
  --add-to-path         Add ~/.local/bin to PATH in your login shell's profile
  --dry-run             Build or verify and stage everything, then stop before installing
  --print-bin-dir       Print the folder the commands go into, and exit
  -h, --help            Show this help

Environment:
  PREFIX                       Install root (default: $HOME); another one needs --from-source
  NOTESCTL_BIN_DIR             Folder for the commands (default: ~/.local/bin). An upgrade
                               keeps the folder an earlier install chose
  NOTESCTL_CODESIGN_IDENTITY   Signing identity for --from-source; "-" signs ad hoc
  NOTESCTL_SIGNING_DIRECTORY   Folder of the free local signing certificate
                               (default: ~/Library/Application Support/NotesCTL Signing)
  NOTESCTL_PROGRESS=1          Print "@@notesctl step|error" lines for scripted callers
EOF
}

PREBUILT_APP=
FROM_SOURCE=0
ALLOW_LOCAL_BUILD=0
MIGRATE_SIGNING=0
ADD_TO_PATH=0
DRY_RUN=0
PRINT_BIN_DIR=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --prebuilt)
      [ "$#" -ge 2 ] && [ -n "$2" ] || { printf 'ERROR: --prebuilt needs the path of Install NotesCTL.app.\n' >&2; exit 2; }
      PREBUILT_APP=$2
      shift 2
      ;;
    --from-source) FROM_SOURCE=1; shift ;;
    --allow-local-build) ALLOW_LOCAL_BUILD=1; shift ;;
    --migrate-signing) MIGRATE_SIGNING=1; shift ;;
    --add-to-path) ADD_TO_PATH=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --print-bin-dir) PRINT_BIN_DIR=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'ERROR: unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
if [ "$ALLOW_LOCAL_BUILD" -eq 1 ] && [ -z "$PREBUILT_APP" ]; then
  printf 'ERROR: --allow-local-build applies only to --prebuilt.\n' >&2
  exit 2
fi
if [ "$FROM_SOURCE" -eq 1 ] && [ -n "$PREBUILT_APP" ]; then
  printf 'ERROR: choose --from-source or --prebuilt, not both.\n' >&2
  exit 2
fi

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd -P)

# Every notesctl launcher since 1.0 names this variable. A command that does not
# is someone else's.
is_our_launcher() {
  [ -f "$1" ] && grep -q NOTESCTL_LIB_DIR "$1" 2>/dev/null
}

# The account's own home, from its directory record rather than $HOME.
ACCOUNT_HOME=$(/usr/bin/dscl . -read "/Users/$(/usr/bin/id -un)" NFSHomeDirectory 2>/dev/null | sed -n 's/^NFSHomeDirectory: //p' || true)

# When nothing in the environment says where to install, an upgrade stays where
# the earlier install is. FOUND_* are its folders, each empty when it is the
# default one. A record that names a host app that is not there (a migrated
# account, say) is not used.
RUNTIME_PATHS_NAME=.notesctl-runtime-paths.json
FOUND_PREFIX=
FOUND_BIN=
FOUND_LIB=
FOUND_APPS=
FOUND_AGENTS=
adopt_install() {
  is_our_launcher "$1/notesctl" || return 1
  found_command=$(/usr/bin/readlink -f "$1/notesctl") || return 1
  FOUND_BIN=${found_command%/*}
  # The launcher names the private folder. Before 1.2.0 its files were beside it,
  # with the library's folder in .notesctl-lib-dir. A checkout has neither.
  found_private=$(sed -n "s/^INSTALLED_LIBRARY = ['\"]\(.*\)['\"]\$/\1/p" "$found_command")
  FOUND_LIB=$found_private
  if [ -z "$found_private" ]; then
    [ -f "$FOUND_BIN/.notesctl-lib-dir" ] || { FOUND_BIN=; return 1; }
    found_private=$FOUND_BIN
    FOUND_LIB=$(sed -n '1p' "$FOUND_BIN/.notesctl-lib-dir")
  fi
  recorded_path() {
    /usr/bin/plutil -extract "paths.$1" raw -o - "$found_private/$RUNTIME_PATHS_NAME" 2>/dev/null || true
  }
  found_host=$(recorded_path NOTESCTL_CAPABILITY_HOST_APP)
  if [ -d "$found_host" ]; then
    FOUND_APPS=${found_host%/*}
    found_agent=$(recorded_path NOTESCTL_READ_BROKER_LAUNCH_AGENT)
    FOUND_AGENTS=${found_agent%/*}
    found_preferences=$(recorded_path NOTESCTL_PREFERENCES)
    case "$found_preferences" in
      /*"/Library/Application Support/NotesCTL/preferences.json")
        FOUND_PREFIX=${found_preferences%"/Library/Application Support/NotesCTL/preferences.json"}
        ;;
    esac
  fi
  # ~/.local/share/notesctl was the default before 1.2.0, not a choice, so it moves.
  { [ -f "$FOUND_LIB/notesctl/cli.py" ] && ! [ "$FOUND_LIB" -ef "${FOUND_PREFIX:-$HOME}/.local/share/notesctl" ]; } || FOUND_LIB=
  ! [ "$FOUND_BIN" -ef "${FOUND_PREFIX:-$HOME}/.local/bin" ] || FOUND_BIN=
}
find_existing_install() {
  # The editor's job is installed always, and names a file beside the others.
  editor_program=$(/usr/bin/plutil -extract ProgramArguments.0 raw -o - \
    "$HOME/Library/LaunchAgents/net.macstories.notesctl.editor.plist" 2>/dev/null) || editor_program=
  case "$editor_program" in
    /*"/NotesCTL Editor")
      editor_bin=$(/usr/bin/plutil -extract binDir raw -o - "${editor_program%/*}/$RUNTIME_PATHS_NAME" 2>/dev/null) || editor_bin=
      ;;
    /*/notesctl-editor) editor_bin=${editor_program%/*} ;;
    *) editor_bin= ;;
  esac
  adopt_install "$editor_bin" && return 0
  # An install with its own PREFIX keeps its jobs there; its command may be linked or on PATH.
  # With another account's or a test's HOME, PATH can lead to someone else's install.
  path_separators=$IFS
  IFS=:
  set -f
  for path_folder in "$HOME/.local/bin" ${PATH:-}
  do
    case "$path_folder" in
      "$HOME"/*) ;;
      /*) [ "$HOME" = "$ACCOUNT_HOME" ] || continue ;;
      *) continue ;;
    esac
    ! adopt_install "$path_folder" || break
  done
  set +f
  IFS=$path_separators
}
if [ -z "${PREFIX:-}${NOTESCTL_BIN_DIR:-}${NOTESCTL_LIB_DIR:-}${NOTESCTL_APP_DIR:-}${NOTESCTL_LAUNCH_AGENT_DIR:-}" ]; then
  find_existing_install
fi
PREFIX="${PREFIX:-${FOUND_PREFIX:-$HOME}}"
BIN_DIR="${NOTESCTL_BIN_DIR:-${FOUND_BIN:-$PREFIX/.local/bin}}"
if [ "$PRINT_BIN_DIR" -eq 1 ]; then
  printf '%s\n' "$BIN_DIR"
  exit 0
fi
# NotesCTL's private folder: the package, its Python, the helpers, the settings
# files the installer writes, and uninstall.sh.
LIB_DIR="${NOTESCTL_LIB_DIR:-${FOUND_LIB:-$PREFIX/Library/Application Support/NotesCTL/Client}}"
# Short names for the command. `notectl` and `applenotes` were installed before
# 1.2.0: an upgrade keeps them working, and a new install does not add them.
CLI_ALIASES="notes nctl"
OLD_CLI_ALIASES="notectl applenotes"
ALIAS_BACKUP_DIR="$LIB_DIR/alias-backups"
APP_DIR="${NOTESCTL_APP_DIR:-${FOUND_APPS:-$PREFIX/Applications}}"
# The folder was "NotesCTL URL Handler.app" before 1.0. The bundle identifier
# and LaunchAgent labels did not change, so macOS keeps the existing grants.
CAPABILITY_HOST_APP="$APP_DIR/NotesCTL Capability Host.app"
LEGACY_HOST_APP="$APP_DIR/NotesCTL URL Handler.app"
LINK_SERVICE_APP="$APP_DIR/NotesCTL Link Service.app"
LINK_SETUP_APP="$APP_DIR/NotesCTL Resilient Links.app"
SIGNING_IDENTITY_FILE="$LIB_DIR/.notesctl-url-handler-signing-identity"
[ -f "$SIGNING_IDENTITY_FILE" ] || [ ! -f "$BIN_DIR/.notesctl-url-handler-signing-identity" ] || \
  SIGNING_IDENTITY_FILE="$BIN_DIR/.notesctl-url-handler-signing-identity"
LAUNCH_AGENT_DIR="${NOTESCTL_LAUNCH_AGENT_DIR:-${FOUND_AGENTS:-$PREFIX/Library/LaunchAgents}}"
# Earlier versions registered the Link Service at every login with this job.
# macOS remembers the registration, so an upgrade removes the job.
URL_HANDLER_AGENT_LABEL="net.macstories.notesctl.url-handler-registration"
URL_HANDLER_AGENT="$LAUNCH_AGENT_DIR/$URL_HANDLER_AGENT_LABEL.plist"
RESOLVER_AGENT_LABEL="net.macstories.notesctl.resolver"
RESOLVER_AGENT="$LAUNCH_AGENT_DIR/$RESOLVER_AGENT_LABEL.plist"
READ_BROKER_AGENT_LABEL="net.macstories.notesctl.read-broker"
READ_BROKER_AGENT="$LAUNCH_AGENT_DIR/$READ_BROKER_AGENT_LABEL.plist"
EDITOR_AGENT_LABEL="net.macstories.notesctl.editor"
EDITOR_AGENT="$LAUNCH_AGENT_DIR/$EDITOR_AGENT_LABEL.plist"
RESILIENT_CONFIG="$PREFIX/Library/Application Support/NotesCTL/resilient-links.json"
RESOLVER_ACTIVE="$PREFIX/Library/Application Support/NotesCTL/resolver-active"
READ_BROKER_SOCKET="$PREFIX/Library/Application Support/NotesCTL/read-broker.sock"
EDITOR_ACTIVE="$PREFIX/Library/Application Support/NotesCTL/editor-active"
PREFERENCES_FILE="$PREFIX/Library/Application Support/NotesCTL/preferences.json"
LSREGISTER=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
INSTALLER_APP_NAME="Install NotesCTL.app"
INSTALLER_IDENTIFIER="net.macstories.notesctl.installer"
# Developer ID Application certificates issued to MacStories (team 4W35M4UN6R).
RELEASE_PUBLISHER='anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate leaf[subject.OU] = "4W35M4UN6R"'
PATH_MARKER='# Added by NotesCTL (install.sh --add-to-path)'

# --- Progress for scripted callers ---
# With NOTESCTL_PROGRESS=1, stdout also carries "@@notesctl step <id> start|done"
# for verify, prepare, stop, install, start, and check (in that order), and one
# "@@notesctl error <code> <message>" line before a failing exit.
PROGRESS=0
[ "${NOTESCTL_PROGRESS:-0}" != "1" ] || PROGRESS=1
STEP_PROGRESS=$PROGRESS
CURRENT_STEP=
ERROR_REPORTED=0
progress() {
  [ "$PROGRESS" -eq 0 ] || printf '@@notesctl %s\n' "$*"
}
step() {
  if [ "$STEP_PROGRESS" -eq 1 ]; then
    [ -z "$CURRENT_STEP" ] || progress step "$CURRENT_STEP" done
    progress step "$1" start
  fi
  CURRENT_STEP=$1
}
fail_with() {
  fail_status=$1
  fail_code=$2
  shift 2
  ERROR_REPORTED=1
  progress error "$fail_code" "$*"
  printf 'ERROR: %s\n' "$*" >&2
  exit "$fail_status"
}
fail() {
  fail_with 1 "$@"
}

# A simulated install writes only below a temporary prefix or home and never
# talks to launchd or LaunchServices; tests and CI use it. Nothing it installs
# can run as this account, so it may also accept an ad-hoc local installer.
SIMULATION=0
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" = "1" ] && { [ "$PREFIX" != "$HOME" ] || \
    { [ -n "$ACCOUNT_HOME" ] && [ "$HOME" != "$ACCOUNT_HOME" ]; }; }; then
  SIMULATION=1
fi

PAYLOAD_DIR=
PAYLOAD_WORK=
PREBUILT_PAYLOAD=
if [ -n "$PREBUILT_APP" ]; then
  case "$PREBUILT_APP" in
    /*) ;;
    *) PREBUILT_APP="$PWD/$PREBUILT_APP" ;;
  esac
  if [ -d "$PREBUILT_APP" ]; then
    PREBUILT_APP=$(CDPATH= cd "$PREBUILT_APP" && pwd -P)
    PREBUILT_PAYLOAD="$PREBUILT_APP/Contents/Resources/Payload"
  fi
  # The payload's own install.sh reports the steps; a checkout's install.sh
  # verifies the installer and hands over to it, reporting only its errors.
  if [ "$SCRIPT_DIR" != "$PREBUILT_PAYLOAD" ]; then
    STEP_PROGRESS=0
  fi
elif [ "$FROM_SOURCE" -eq 0 ]; then
  STEP_PROGRESS=0
fi

step verify
SYSTEM_NAME=$(uname -s 2>/dev/null || true)
if [ "$SYSTEM_NAME" != "Darwin" ]; then
  fail unsupported_platform "notesctl supports macOS only (found ${SYSTEM_NAME:-unknown})."
fi
NATIVE_ARCH=$(uname -m 2>/dev/null || true)
case "$NATIVE_ARCH" in
  arm64|x86_64) ;;
  *) fail unsupported_architecture "notesctl requires an arm64 or x86_64 Mac (found ${NATIVE_ARCH:-unknown})." ;;
esac


# Reads one value from the payload's distribution.json. plutil needs no payload
# code, so this also works before anything is copied from a disk image.
distribution_value() {
  /usr/bin/plutil -extract "$1" raw -o - "$PAYLOAD_DIR/distribution.json" 2>/dev/null
}

# version_at_least ACTUAL MINIMUM compares major.minor macOS versions.
version_at_least() {
  awk -v actual="$1" -v minimum="$2" 'BEGIN {
    split(actual, a, "."); split(minimum, m, ".")
    if (a[1] + 0 != m[1] + 0) exit !(a[1] + 0 > m[1] + 0)
    exit !(a[2] + 0 >= m[2] + 0)
  }'
}

# Everything this installer creates is removed on exit. After the old services
# stop and before the new ones start, a failure or Control-C restarts the prior
# jobs and markers from whatever generation the destinations hold.
BIN_BUILD_DIR=
LIB_BUILD_DIR=
APP_BUILD_DIR=
BIN_DIR_CREATED=0
LIB_DIR_CREATED=0
SERVICES_QUIESCED=0
cleanup_install() {
  if [ "$SERVICES_QUIESCED" -eq 1 ]; then
    restore_old_services || true
  fi
  [ -z "$BIN_BUILD_DIR" ] || rm -rf "$BIN_BUILD_DIR"
  [ -z "$LIB_BUILD_DIR" ] || rm -rf "$LIB_BUILD_DIR"
  [ -z "$APP_BUILD_DIR" ] || rm -rf "$APP_BUILD_DIR"
  [ -z "$PAYLOAD_WORK" ] || rm -rf "$PAYLOAD_WORK"
  # Folders a stopped first install leaves empty. rmdir refuses any other.
  [ "$LIB_DIR_CREATED" -eq 0 ] || rmdir "$LIB_DIR" 2>/dev/null || true
  [ "$BIN_DIR_CREATED" -eq 0 ] || rmdir "$BIN_DIR" 2>/dev/null || true
}
finish_install() {
  # A closing window can send HUP twice, and people press Control-C twice.
  trap '' HUP INT TERM
  if [ "$1" -eq 130 ] || [ "$1" -eq 143 ]; then
    ERROR_REPORTED=1
    if [ -n "$LIB_BUILD_DIR" ] && [ -e "$LIB_BUILD_DIR/committed" ]; then
      stop_message="Stopped, but the new NotesCTL is already in place. Run the installer again to finish."
    else
      stop_message="Stopped. Nothing was installed, and an earlier NotesCTL is as it was."
    fi
    progress error interrupted "$stop_message"
    printf '\n%s\n' "$stop_message" >&2
  fi
  cleanup_install
  if [ "$1" -ne 0 ] && [ "$ERROR_REPORTED" -eq 0 ]; then
    progress error "${CURRENT_STEP:-install}_failed" "The ${CURRENT_STEP:-install} step failed; see the messages above."
  fi
}
trap 'install_exit=$?; finish_install "$install_exit"; exit "$install_exit"' 0
# Closing the Terminal window, Control-C, and kill. Each waits for the running
# step, then cleans up. Without its own trap, a signal between two steps would
# reach the exit trap with the last step's status, 0, and look like a success.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# The notesctl launcher replaces only a NotesCTL launcher. A folder there (a
# checkout cloned into ~/.local/bin, say) would be deleted with its contents.
if [ -d "$BIN_DIR/notesctl" ] && [ ! -L "$BIN_DIR/notesctl" ]; then
  fail launcher_conflict "$BIN_DIR/notesctl is a folder, and installing would delete it. Move it somewhere else, then run the installer again."
fi
if { [ -e "$BIN_DIR/notesctl" ] || [ -L "$BIN_DIR/notesctl" ]; } && ! is_our_launcher "$BIN_DIR/notesctl"; then
  fail launcher_conflict "$BIN_DIR/notesctl is not NotesCTL's command, so nothing was changed. Move or rename it, then run the installer again."
fi

# Say what the download can't do before downloading it.
if [ -z "$PREBUILT_APP" ] && [ "$FROM_SOURCE" -eq 0 ]; then
  [ -f "$SCRIPT_DIR/scripts/download_release.sh" ] || \
    fail source_incomplete "incomplete notesctl source distribution; missing $SCRIPT_DIR/scripts/download_release.sh."
  [ "$NATIVE_ARCH" = arm64 ] || \
    fail download_architecture "The download needs a Mac with Apple silicon. Build NotesCTL on this Mac with ./install.sh --from-source."
  for build_setting in NOTESCTL_CODESIGN_IDENTITY NOTESCTL_SIGNING_DIRECTORY NOTESCTL_CAPABILITY_PYTHON
  do
    eval "build_value=\${$build_setting:-}"
    [ -z "$build_value" ] || \
      fail build_setting "$build_setting applies only to your own build. Add --from-source, or unset it to install the release."
  done
  [ "$PREFIX" = "$HOME" ] || \
    fail prefix_not_home "The download installs into your home folder, not $PREFIX. For another folder, run ./install.sh --from-source."
  [ -z "${NOTESCTL_BIN_DIR:-}" ] || [ "$BIN_DIR" = "$HOME/.local/bin" ] || \
    fail bin_dir_custom "The download installs commands into ~/.local/bin, not $BIN_DIR. For another folder, run ./install.sh --from-source."
  set --
  [ "$MIGRATE_SIGNING" -eq 0 ] || set -- "$@" --migrate-signing
  [ "$ADD_TO_PATH" -eq 0 ] || set -- "$@" --add-to-path
  [ "$DRY_RUN" -eq 0 ] || set -- "$@" --dry-run
  trap - 0
  exec /bin/bash "$SCRIPT_DIR/scripts/download_release.sh" "$@"
fi

if [ -n "$PREBUILT_APP" ]; then
  [ -d "$PREBUILT_APP" ] || fail prebuilt_missing "No installer app at $PREBUILT_APP."
  [ "$(basename "$PREBUILT_APP")" = "$INSTALLER_APP_NAME" ] || \
    fail prebuilt_name "The installer must be named \"$INSTALLER_APP_NAME\" (found $(basename "$PREBUILT_APP"))."
  if [ "$ALLOW_LOCAL_BUILD" -eq 1 ]; then
    codesign --verify --deep --strict -R "=identifier \"$INSTALLER_IDENTIFIER\"" "$PREBUILT_APP" >/dev/null 2>&1 || \
      fail prebuilt_signature "The local installer's signature is invalid."
    installer_signature=$(codesign -dvvv "$PREBUILT_APP" 2>&1 || true)
    # A certificate keeps one designated requirement across builds, so macOS
    # keeps its permissions; an ad-hoc signature changes with every build.
    case "$installer_signature" in
      *"Signature=adhoc"*)
        [ "$SIMULATION" -eq 1 ] || fail prebuilt_ad_hoc "A local installer needs a certificate signature, not an ad-hoc one."
        ;;
      *"Authority="*) ;;
      *)
        [ "$SIMULATION" -eq 1 ] || fail prebuilt_unsigned "A local installer needs a certificate signature."
        ;;
    esac
  else
    codesign --verify --deep --strict -R "=identifier \"$INSTALLER_IDENTIFIER\" and $RELEASE_PUBLISHER" \
      "$PREBUILT_APP" >/dev/null 2>&1 || \
      fail prebuilt_signature "This installer is not signed by NotesCTL's publisher (Developer ID, team 4W35M4UN6R). Download NotesCTL again."
    # The stapled notarization ticket lets Gatekeeper answer offline.
    spctl --assess --type execute "$PREBUILT_APP" >/dev/null 2>&1 || \
      fail prebuilt_not_notarized "macOS did not accept this installer as notarized. Download NotesCTL again."
  fi
  PAYLOAD_DIR=$PREBUILT_PAYLOAD
  { [ -f "$PAYLOAD_DIR/install.sh" ] && [ -f "$PAYLOAD_DIR/distribution.json" ]; } || \
    fail prebuilt_incomplete "The installer app has no NotesCTL payload."
  [ "$(distribution_value format || true)" = "1" ] || \
    fail distribution_unsupported "This installer's payload format is not supported."
  payload_architecture=$(distribution_value architecture || true)
  [ "$payload_architecture" = "$NATIVE_ARCH" ] || \
    fail distribution_architecture "This NotesCTL is built for ${payload_architecture:-another architecture}; this Mac is $NATIVE_ARCH."
  minimum_macos=$(distribution_value minimumMacOS || true)
  current_macos=$(sw_vers -productVersion 2>/dev/null || true)
  version_at_least "${current_macos:-0}" "${minimum_macos:-999}" || \
    fail distribution_macos "NotesCTL needs macOS ${minimum_macos:-a newer version} or later (this Mac runs ${current_macos:-an unknown version})."
  [ "$(distribution_value layout || true)" = portable ] || \
    fail distribution_layout "This payload was built for one install location; an installer app needs a portable payload."
  # Continue with the payload's own installer, so its logic matches its files.
  if [ "$SCRIPT_DIR" != "$PAYLOAD_DIR" ]; then
    set --
    [ "$ALLOW_LOCAL_BUILD" -eq 0 ] || set -- "$@" --allow-local-build
    [ "$MIGRATE_SIGNING" -eq 0 ] || set -- "$@" --migrate-signing
    [ "$ADD_TO_PATH" -eq 0 ] || set -- "$@" --add-to-path
    [ "$DRY_RUN" -eq 0 ] || set -- "$@" --dry-run
    trap - 0
    exec /bin/sh "$PAYLOAD_DIR/install.sh" --prebuilt "$PREBUILT_APP" "$@"
  fi
  [ "$PREFIX" = "$HOME" ] || [ -z "$FOUND_PREFIX" ] || \
    fail prefix_not_home "NotesCTL is already installed in $PREFIX, and this installer works only in your home folder. Update that copy from its source code with ./install.sh --from-source, or remove it first with $LIB_DIR/uninstall.sh."
  [ "$PREFIX" = "$HOME" ] || fail prefix_not_home "An installer app installs into your home folder; unset PREFIX (it is $PREFIX)."
  [ -z "${NOTESCTL_BIN_DIR:-}" ] || [ "$BIN_DIR" = "$HOME/.local/bin" ] || \
    fail bin_dir_custom "An installer app installs commands into ~/.local/bin; unset NOTESCTL_BIN_DIR."
  if [ "$(distribution_value pythonRuntime || true)" != bundled-cpython ] && [ "$ALLOW_LOCAL_BUILD" -eq 0 ]; then
    fail distribution_runtime "A release payload must bundle its own Python."
  fi
  step prepare
else
  [ -f "$SCRIPT_DIR/scripts/build_payload.sh" ] || \
    fail source_incomplete "incomplete notesctl source distribution; missing $SCRIPT_DIR/scripts/build_payload.sh."
  step prepare
  SIGNING_DIRECTORY="${NOTESCTL_SIGNING_DIRECTORY:-$HOME/Library/Application Support/NotesCTL Signing}"
  # A stable identity keeps macOS permissions across rebuilds: an explicit
  # NOTESCTL_CODESIGN_IDENTITY, then the remembered one, then the free local
  # certificate. A simulation never creates that certificate in the real
  # ~/Library; it signs ad hoc unless NOTESCTL_SIGNING_DIRECTORY is set.
  BUILD_IDENTITY="${NOTESCTL_CODESIGN_IDENTITY:-}"
  BUILD_IDENTITY_REMEMBERED=0
  REMEMBER_IDENTITY=1
  if [ -z "$BUILD_IDENTITY" ] && [ -f "$SIGNING_IDENTITY_FILE" ] && [ ! -L "$SIGNING_IDENTITY_FILE" ]; then
    BUILD_IDENTITY=$(sed -n '1p' "$SIGNING_IDENTITY_FILE")
    BUILD_IDENTITY_REMEMBERED=1
  fi
  if [ -z "$BUILD_IDENTITY" ]; then
    if [ "$SIMULATION" -eq 1 ] && [ -z "${NOTESCTL_SIGNING_DIRECTORY:-}" ]; then
      BUILD_IDENTITY=-
      REMEMBER_IDENTITY=0
    else
      BUILD_IDENTITY=local
    fi
  fi
  payload_parent=${TMPDIR:-/private/tmp}
  PAYLOAD_WORK=$(mktemp -d "${payload_parent%/}/notesctl-payload.XXXXXX")
  PAYLOAD_DIR="$PAYLOAD_WORK/payload"
  build_status=0
  PREFIX="$PREFIX" NOTESCTL_BIN_DIR="$BIN_DIR" sh "$SCRIPT_DIR/scripts/build_payload.sh" --output "$PAYLOAD_DIR" \
    --identity "$BUILD_IDENTITY" --signing-directory "$SIGNING_DIRECTORY" || build_status=$?
  if [ "$build_status" -eq 4 ]; then
    if [ "$BUILD_IDENTITY_REMEMBERED" -eq 1 ]; then
      printf 'The signing identity "%s" is remembered in %s; rerun with NOTESCTL_CODESIGN_IDENTITY=<identity>, or NOTESCTL_CODESIGN_IDENTITY=- for ad-hoc signing.\n' \
        "$BUILD_IDENTITY" "$SIGNING_IDENTITY_FILE" >&2
    else
      printf 'Rerun with NOTESCTL_CODESIGN_IDENTITY=<identity>, or NOTESCTL_CODESIGN_IDENTITY=- for ad-hoc signing.\n' >&2
    fi
    fail signing_failed "Signing failed, so nothing was installed."
  elif [ "$build_status" -ne 0 ]; then
    fail build_failed "The build failed, so nothing was installed."
  fi
  if [ "$(distribution_value layout || true)" = prefix ] && \
      { [ "$(distribution_value prefix || true)" != "$PREFIX" ] || [ "$(distribution_value binDir || true)" != "$BIN_DIR" ]; }; then
    fail payload_mismatch "The payload was built for a different install location."
  fi
fi
PYTHON_RUNTIME=$(distribution_value pythonRuntime || true)
PAYLOAD_SIGNING=$(distribution_value signing || true)
RUNTIME_SERIES=
EXTERNAL_PYTHON=
case "$PYTHON_RUNTIME" in
  bundled-cpython)
    RUNTIME_SERIES=$(distribution_value pythonSeries || true)
    case "$RUNTIME_SERIES" in
      3.[0-9]|3.[0-9][0-9]) ;;
      *) fail distribution_runtime "The payload names an invalid Python series." ;;
    esac
    ;;
  external)
    EXTERNAL_PYTHON=$(distribution_value cliPython || true)
    [ -n "$EXTERNAL_PYTHON" ] && [ -x "$EXTERNAL_PYTHON" ] || \
      fail distribution_runtime "The payload's Python is unavailable: ${EXTERNAL_PYTHON:-none}."
    ;;
  *) fail distribution_runtime "The payload names an unknown Python runtime." ;;
esac

is_notesctl_alias() {
  alias_path=$1
  [ -L "$alias_path" ] || return 1
  alias_target=$(readlink "$alias_path")
  [ "$alias_target" = "notesctl" ] || [ "$alias_target" = "$BIN_DIR/notesctl" ]
}

# A folder can have a runtime or an uninstall.sh of its own. Our package, the
# copy of it that a stopped install set aside, or our record says it is NotesCTL's.
holds_our_library() {
  [ -f "$1/notesctl/cli.py" ] || [ -f "$1/notesctl.notesctl-transaction-backup/cli.py" ] || [ -f "$1/.notesctl-runtime-paths.json" ]
}

# What an install from before 1.2.0 left behind: private files among the commands
# (marked by .notesctl-lib-dir, or by a launcher without its library's path), and
# the folder that marker names.
OLD_LIB_DIR=$(sed -n '1p' "$BIN_DIR/.notesctl-lib-dir" 2>/dev/null) || OLD_LIB_DIR=
OLD_COMMANDS_FOLDER=
if [ -f "$BIN_DIR/.notesctl-lib-dir" ] || \
    { is_our_launcher "$BIN_DIR/notesctl" && ! grep -q '^INSTALLED_LIBRARY = ' "$BIN_DIR/notesctl"; }; then
  OLD_COMMANDS_FOLDER=$BIN_DIR
fi
case "$OLD_LIB_DIR" in
  /*) ;;
  *) OLD_LIB_DIR="$PREFIX/.local/share/notesctl" ;;
esac
if [ "$OLD_LIB_DIR" -ef "$LIB_DIR" ] || [ "$OLD_LIB_DIR" = "$LIB_DIR" ] || \
    ! holds_our_library "$OLD_LIB_DIR"; then
  OLD_LIB_DIR=
fi
if ! holds_our_library "$LIB_DIR"; then
  for other_item in notesctl runtime uninstall.sh "NotesCTL Editor" "NotesCTL Setup" notesctl-bridge notesctl-pasteboard \
    notesctl-transcribe notesctl-private notesctl-pencilkit notesctl-paper notesctl-paperkit-decode notesctl-paperkit-create \
    .notesctl-runtime-paths.json .notesctl-build-report.json .notesctl-url-handler-app \
    .notesctl-link-service-app .notesctl-link-setup-app .notesctl-url-handler-signing-identity
  do
    { [ ! -e "$LIB_DIR/$other_item" ] && [ ! -L "$LIB_DIR/$other_item" ]; } || \
      fail library_not_ours "$LIB_DIR has a $other_item that NotesCTL did not put there, so nothing was changed. Move it somewhere else, then run the installer again."
  done
fi

[ -d "$BIN_DIR" ] || BIN_DIR_CREATED=1
[ -d "$LIB_DIR" ] || LIB_DIR_CREATED=1
for install_folder in "$BIN_DIR" "$LIB_DIR" "$APP_DIR"
do
  { mkdir -p "$install_folder" 2>/dev/null && [ -w "$install_folder" ]; } || \
    fail folder_not_writable "NotesCTL can't write to $install_folder, so nothing was changed. Check that folder's permissions, then run the installer again."
done

# Job labels are shared by every NotesCTL install on this account. A job is
# this install's only when launchd loaded it from this install's plist, so a
# custom-PREFIX install never stops or restarts another install's services.
job_is_ours() {
  launchctl print "gui/$(id -u)/$1" 2>/dev/null | sed 's/^[[:space:]]*//' | grep -Fqx "path = $2"
}

stop_read_broker_agent() {
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && ! command -v launchctl >/dev/null 2>&1; then
    printf 'ERROR: cannot prove the Capability Host is stopped because launchctl is unavailable.\n' >&2
    return 1
  fi
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && job_is_ours "$READ_BROKER_AGENT_LABEL" "$READ_BROKER_AGENT"; then
    launchctl bootout "gui/$(id -u)/$READ_BROKER_AGENT_LABEL" >/dev/null 2>&1 || true
    broker_wait=0
    while launchctl print "gui/$(id -u)/$READ_BROKER_AGENT_LABEL" >/dev/null 2>&1 && [ "$broker_wait" -lt 50 ]; do
      sleep 0.1
      broker_wait=$((broker_wait + 1))
    done
    if launchctl print "gui/$(id -u)/$READ_BROKER_AGENT_LABEL" >/dev/null 2>&1; then
      printf 'ERROR: the Capability Host did not stop; the installed generation was not replaced.\n' >&2
      return 1
    fi
  fi
  rm -f "$READ_BROKER_SOCKET"
}

stop_resolver_agent() {
  resolver_marker_was_present=0
  [ ! -e "$RESOLVER_ACTIVE" ] || resolver_marker_was_present=1
  rm -f "$RESOLVER_ACTIVE"
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && ! command -v launchctl >/dev/null 2>&1; then
    [ "$resolver_marker_was_present" -eq 0 ] || (umask 077 && printf 'active\n' > "$RESOLVER_ACTIVE")
    printf 'ERROR: cannot prove the resolver is stopped because launchctl is unavailable.\n' >&2
    return 1
  fi
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && job_is_ours "$RESOLVER_AGENT_LABEL" "$RESOLVER_AGENT"; then
    launchctl bootout "gui/$(id -u)/$RESOLVER_AGENT_LABEL" >/dev/null 2>&1 || true
    resolver_wait=0
    while launchctl print "gui/$(id -u)/$RESOLVER_AGENT_LABEL" >/dev/null 2>&1 && [ "$resolver_wait" -lt 50 ]; do
      sleep 0.1
      resolver_wait=$((resolver_wait + 1))
    done
    if launchctl print "gui/$(id -u)/$RESOLVER_AGENT_LABEL" >/dev/null 2>&1; then
      [ "$resolver_marker_was_present" -eq 0 ] || (umask 077 && printf 'active\n' > "$RESOLVER_ACTIVE")
      printf 'ERROR: the resolver did not stop; the installed generation was not replaced.\n' >&2
      return 1
    fi
  fi
}

stop_editor_agent() {
  editor_marker_was_present=0
  [ ! -e "$EDITOR_ACTIVE" ] || editor_marker_was_present=1
  rm -f "$EDITOR_ACTIVE"
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && ! command -v launchctl >/dev/null 2>&1; then
    [ "$editor_marker_was_present" -eq 0 ] || (umask 077 && printf 'active\n' > "$EDITOR_ACTIVE")
    printf 'ERROR: cannot prove the editor is stopped because launchctl is unavailable.\n' >&2
    return 1
  fi
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && job_is_ours "$EDITOR_AGENT_LABEL" "$EDITOR_AGENT"; then
    launchctl bootout "gui/$(id -u)/$EDITOR_AGENT_LABEL" >/dev/null 2>&1 || true
    editor_wait=0
    while launchctl print "gui/$(id -u)/$EDITOR_AGENT_LABEL" >/dev/null 2>&1 && [ "$editor_wait" -lt 50 ]; do
      sleep 0.1
      editor_wait=$((editor_wait + 1))
    done
    if launchctl print "gui/$(id -u)/$EDITOR_AGENT_LABEL" >/dev/null 2>&1; then
      [ "$editor_marker_was_present" -eq 0 ] || (umask 077 && printf 'active\n' > "$EDITOR_ACTIVE")
      printf 'ERROR: the editor did not stop; the installed generation was not replaced.\n' >&2
      return 1
    fi
  fi
}

# A name that belongs to something else stays with it.
install_cli_alias() {
  alias_path="$BIN_DIR/$1"
  if is_notesctl_alias "$alias_path"; then
    INSTALLED_ALIASES="$INSTALLED_ALIASES $1"
  elif [ -e "$alias_path" ] || [ -L "$alias_path" ]; then
    printf 'Left %s alone: it belongs to something else. Use notesctl instead of %s.\n' "$alias_path" "$1"
  else
    ln -s "notesctl" "$alias_path"
    INSTALLED_ALIASES="$INSTALLED_ALIASES $1"
  fi
}

# --add-to-path appends two lines to the login shell's profile: a marker
# comment and the PATH line. uninstall.sh removes exactly that pair.
add_bin_dir_to_path() {
  login_shell=${NOTESCTL_TEST_LOGIN_SHELL:-$(/usr/bin/dscl . -read "/Users/$(/usr/bin/id -un)" UserShell 2>/dev/null | sed -n 's/^UserShell: //p' || true)}
  if [ "$PREFIX" = "$HOME" ] && [ "$BIN_DIR" = "$HOME/.local/bin" ]; then
    path_entry='$HOME/.local/bin'
  else
    case "$BIN_DIR" in
      *[\"\$\`\\]*)
        printf 'WARNING: --add-to-path cannot quote %s safely; add it to PATH yourself.\n' "$BIN_DIR" >&2
        return 0
        ;;
    esac
    path_entry=$BIN_DIR
  fi
  case "${login_shell##*/}" in
    zsh) profile="${ZDOTDIR:-$HOME}/.zprofile"; path_line="export PATH=\"$path_entry:\$PATH\"" ;;
    bash)
      # Bash reads only the first of these that exists, so a new one could hide the user's.
      for profile in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile" "$HOME/.bash_profile"; do
        [ ! -e "$profile" ] || break
      done
      path_line="export PATH=\"$path_entry:\$PATH\""
      ;;
    fish) profile="$HOME/.config/fish/conf.d/notesctl.fish"; path_line="fish_add_path --global \"$path_entry\"" ;;
    # Any other POSIX login shell reads ~/.profile.
    *) profile="$HOME/.profile"; path_line="export PATH=\"$path_entry:\$PATH\"" ;;
  esac
  case ":${PATH:-}:" in
    *":$BIN_DIR:"*)
      printf '%s is already on PATH.\n' "$BIN_DIR"
      return 0
      ;;
  esac
  if [ -f "$profile" ] && { grep -qxF "$PATH_MARKER" "$profile" || grep -qF "$path_entry" "$profile" || \
      grep -qF "$BIN_DIR" "$profile"; }; then
    printf '%s already adds %s to PATH.\n' "$profile" "$BIN_DIR"
    return 0
  fi
  mkdir -p "$(dirname "$profile")"
  {
    if [ -s "$profile" ] && [ -n "$(tail -c 1 "$profile")" ]; then
      printf '\n'
    fi
    printf '%s\n%s\n' "$PATH_MARKER" "$path_line"
  } >> "$profile"
  printf 'Added %s to PATH in %s; open a new terminal window to use it.\n' "$BIN_DIR" "$profile"
}

# --- Stage the new generation next to its destinations ---
BIN_BUILD_DIR=$(mktemp -d "$BIN_DIR/.notesctl-build.XXXXXX")
LIB_BUILD_DIR=$(mktemp -d "$LIB_DIR/.notesctl-build.XXXXXX")
APP_BUILD_DIR=$(mktemp -d "$APP_DIR/.notesctl-build.XXXXXX")
STAGED_PRIVATE_DIR="$LIB_BUILD_DIR/private"
mkdir -p "$STAGED_PRIVATE_DIR"
STAGED_HOST_APP="$APP_BUILD_DIR/NotesCTL Capability Host.app"
STAGED_LINK_SERVICE_APP="$APP_BUILD_DIR/NotesCTL Link Service.app"
STAGED_LINK_SETUP_APP="$APP_BUILD_DIR/NotesCTL Resilient Links.app"
BUILD_REPORT_NAME=".notesctl-build-report.json"

# ditto --noqtn keeps a download's quarantine off the staged copies. Nothing
# runs from the payload itself, which may be on a read-only disk image.
/usr/bin/ditto --noqtn "$PAYLOAD_DIR/notesctl" "$LIB_BUILD_DIR/notesctl"
find "$LIB_BUILD_DIR/notesctl" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$LIB_BUILD_DIR/notesctl" -type f \( -name .DS_Store -o -name '._*' \) -exec rm -f {} + 2>/dev/null || true
for payload_app in "$PAYLOAD_DIR/prebuilt/apps/"*.app
do
  [ -d "$payload_app" ] || continue
  /usr/bin/ditto --noqtn "$payload_app" "$APP_BUILD_DIR/$(basename "$payload_app")"
done
for payload_helper in "$PAYLOAD_DIR/prebuilt/bin/"* "$PAYLOAD_DIR/prebuilt/bin/$BUILD_REPORT_NAME"
do
  [ -f "$payload_helper" ] && [ ! -L "$payload_helper" ] || continue
  /usr/bin/ditto --noqtn "$payload_helper" "$STAGED_PRIVATE_DIR/$(basename "$payload_helper")"
done
/usr/bin/ditto --noqtn "$PAYLOAD_DIR/uninstall.sh" "$LIB_BUILD_DIR/uninstall.sh"
chmod 0755 "$LIB_BUILD_DIR/uninstall.sh"
if [ "$PYTHON_RUNTIME" = bundled-cpython ]; then
  [ -d "$PAYLOAD_DIR/prebuilt/runtime" ] || fail payload_incomplete "The payload has no command-line Python runtime."
  /usr/bin/ditto --noqtn "$PAYLOAD_DIR/prebuilt/runtime" "$LIB_BUILD_DIR/runtime"
fi
{ [ -d "$STAGED_HOST_APP" ] && [ -d "$STAGED_LINK_SERVICE_APP" ]; } || \
  fail payload_incomplete "The payload has no Capability Host or Link Service."
# ditto --noqtn skips a disk image's inherited quarantine but keeps a file's
# own attribute. The verified generation must not carry either.
for staged_root in "$LIB_BUILD_DIR" "$APP_BUILD_DIR" "$STAGED_PRIVATE_DIR"
do
  /usr/bin/xattr -dr com.apple.quarantine "$staged_root" 2>/dev/null || true
done

# Re-verify every staged app and helper. A release installer must be signed
# by NotesCTL's publisher down to each helper, not only as a whole.
REQUIRE_RELEASE_SIGNATURE=0
[ -z "$PREBUILT_APP" ] || [ "$ALLOW_LOCAL_BUILD" -eq 1 ] || REQUIRE_RELEASE_SIGNATURE=1
verify_staged_code() {
  staged_path=$1
  staged_identifier=$2
  if [ "$REQUIRE_RELEASE_SIGNATURE" -eq 1 ]; then
    codesign --verify --deep --strict -R "=identifier \"$staged_identifier\" and $RELEASE_PUBLISHER" \
      "$staged_path" >/dev/null 2>&1
  else
    codesign --verify --deep --strict "$staged_path" >/dev/null 2>&1
  fi
}
verify_staged_code "$STAGED_HOST_APP" net.macstories.notesctl.url-handler || \
  fail staged_signature "The staged Capability Host failed code-signature verification."
verify_staged_code "$STAGED_LINK_SERVICE_APP" net.macstories.notesctl.link-service || \
  fail staged_signature "The staged Link Service failed code-signature verification."
if [ -d "$STAGED_LINK_SETUP_APP" ]; then
  verify_staged_code "$STAGED_LINK_SETUP_APP" net.macstories.notesctl.link-setup || \
    fail staged_signature "The staged Resilient Links app failed code-signature verification."
fi
for staged_helper in "$STAGED_PRIVATE_DIR"/notesctl-*
do
  [ -f "$staged_helper" ] || continue
  staged_name=$(basename "$staged_helper")
  verify_staged_code "$staged_helper" "net.macstories.notesctl.${staged_name#notesctl-}" || \
    fail staged_signature "The staged helper $staged_name failed code-signature verification."
done
if [ "$PYTHON_RUNTIME" = bundled-cpython ]; then
  STAGED_CLI_PYTHON="$LIB_BUILD_DIR/runtime/bin/python$RUNTIME_SERIES"
  if [ "$REQUIRE_RELEASE_SIGNATURE" -eq 1 ]; then
    codesign --verify --strict -R "=$RELEASE_PUBLISHER" "$STAGED_CLI_PYTHON" >/dev/null 2>&1 || \
      fail staged_signature "The staged command-line Python is not signed by NotesCTL's publisher."
  else
    codesign --verify --strict "$STAGED_CLI_PYTHON" >/dev/null 2>&1 || \
      fail staged_signature "The staged command-line Python failed code-signature verification."
  fi
  for staged_app in "$STAGED_HOST_APP" "$STAGED_LINK_SERVICE_APP"
  do
    "$staged_app/Contents/MacOS/NotesCTL Python Runtime" --runtime-info >/dev/null 2>&1 || \
      fail runtime_probe "The staged $(basename "$staged_app") could not start its bundled Python."
  done
  "$STAGED_CLI_PYTHON" -I -S -c \
    'import ctypes, sqlite3, ssl, urllib.request, xml.etree.ElementTree; assert ssl.create_default_context().get_ca_certs()' || \
    fail runtime_probe "The staged command-line Python could not start."
  # The installer's own Python runs from a private copy: the staged runtime
  # is renamed into place while the publish transaction runs.
  /usr/bin/ditto --noqtn "$LIB_BUILD_DIR/runtime" "$LIB_BUILD_DIR/installer-runtime"
  PYTHON_PATH="$LIB_BUILD_DIR/installer-runtime/bin/python$RUNTIME_SERIES"
  # Resolve only the installation root. An old runtime may contain symlinks that
  # the new generation replaces, so it must not influence the pinned executable.
  CLI_PYTHON_PATH=$("$PYTHON_PATH" -I -S -c \
    'import os,sys; print(os.path.join(os.path.realpath(sys.argv[1]), "runtime", "bin", "python" + sys.argv[2]))' \
    "$LIB_DIR" "$RUNTIME_SERIES")
else
  PYTHON_PATH=$EXTERNAL_PYTHON
  CLI_PYTHON_PATH=$EXTERNAL_PYTHON
fi

# Source launchers remain ordinary Python scripts for checkout and sdist use.
# Installed launchers are two-language files: /bin/sh executes the exact
# canonical Python validated above, while Python parses the same line as inert
# adjacent string literals before continuing with the original source. This
# removes all runtime PATH dependence without introducing another mutable
# bootstrap. Permission apps use their own fixed entry points.
# The command also carries the private folder's path, so ~/.local/bin holds no
# file but the command itself.
stage_python_launcher() {
  "$PYTHON_PATH" -I -S - "$PAYLOAD_DIR/bin/$1" "$2" "$CLI_PYTHON_PATH" "$LIB_DIR" <<'PY'
import os
import sys

source_path, destination_path, python_path, library = sys.argv[1:]
with open(source_path, "r", encoding="utf-8", newline="") as handle:
    source = handle.read()
shebang, separator, body = source.partition("\n")
if shebang != "#!/usr/bin/env python3" or separator != "\n":
    raise SystemExit(f"{source_path} has an invalid source launcher shebang")
if (
    not os.path.isabs(python_path)
    or "\r" in python_path
    or "\n" in python_path
    or python_path != python_path.strip()
):
    raise SystemExit("validated Python path cannot be encoded safely")

def quote_polyglot_string(value):
    pieces = []
    plain = []

    def flush_plain():
        if plain:
            pieces.append("'" + "".join(plain) + "'")
            plain.clear()

    for character in value:
        if character == "'":
            flush_plain()
            pieces.append('"\'"')
        elif character == "\\":
            flush_plain()
            # The two source backslashes become one in both /bin/sh and
            # Python, avoiding Python escape sequences without changing argv.
            pieces.append('"\\\\"')
        else:
            plain.append(character)
    flush_plain()
    return "".join(pieces)

quoted_python = quote_polyglot_string(python_path)
prelude = (
    "#!/bin/sh\n"
    f'"exec" {quoted_python} "-I" "-S" "$0" "$@"\n'
)
placeholder = '\nINSTALLED_LIBRARY = ""\n'
if os.path.basename(destination_path) == "notesctl" and body.count(placeholder) != 1:
    raise SystemExit(f"{source_path} has no place for the library path")
installed = prelude + body.replace(placeholder, f"\nINSTALLED_LIBRARY = {os.path.abspath(library)!r}\n")
compile(installed, destination_path, "exec")
descriptor = os.open(
    destination_path,
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
    0o755,
)
try:
    # os.open's creation mode is filtered by the caller's umask. Launchers are
    # public executables, so set the final mode on the already-open file before
    # it can enter the publish transaction.
    os.fchmod(descriptor, 0o755)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
        descriptor = -1
        handle.write(installed)
except Exception:
    if descriptor >= 0:
        os.close(descriptor)
    try:
        os.unlink(destination_path)
    except OSError:
        pass
    raise
PY
}
stage_python_launcher notesctl "$BIN_BUILD_DIR/notesctl"
# macOS shows these two file names to people: the editor's in the notice about
# background items, the setup window's in the Dock.
stage_python_launcher notesctl-editor "$STAGED_PRIVATE_DIR/NotesCTL Editor"
[ ! -f "$STAGED_PRIVATE_DIR/notesctl-permissions" ] || \
  mv "$STAGED_PRIVATE_DIR/notesctl-permissions" "$STAGED_PRIVATE_DIR/NotesCTL Setup"
BIN_DIR_CHOSEN=0
[ "$BIN_DIR" = "$PREFIX/.local/bin" ] || BIN_DIR_CHOSEN=1
"$PYTHON_PATH" -I -S - "$STAGED_PRIVATE_DIR/$RUNTIME_PATHS_NAME" "$BIN_DIR" "$BIN_DIR_CHOSEN" "$LINK_SETUP_APP" "$RESILIENT_CONFIG" \
  "$RESOLVER_ACTIVE" "$RESOLVER_AGENT" "$CAPABILITY_HOST_APP" "$LINK_SERVICE_APP" \
  "$EDITOR_ACTIVE" "$EDITOR_AGENT" "$PREFERENCES_FILE" \
  "$READ_BROKER_AGENT" "$READ_BROKER_SOCKET" <<'PY'
import json
import os
import sys

(
    destination,
    bin_dir,
    bin_dir_chosen,
    link_setup_app,
    resilient_config,
    resolver_active,
    resolver_agent,
    capability_host_app,
    link_service_app,
    editor_active,
    editor_agent,
    preferences_file,
    read_broker_agent,
    read_broker_socket,
) = sys.argv[1:]

def absolute(path):
    return os.path.abspath(os.path.expanduser(path))

payload = {
    "version": 3,
    "binDir": absolute(bin_dir),
    "binDirChosen": bin_dir_chosen == "1",
    "paths": {
        "NOTESCTL_EDITOR_ACTIVE_MARKER": absolute(editor_active),
        "NOTESCTL_EDITOR_LAUNCH_AGENT": absolute(editor_agent),
        "NOTESCTL_LINK_SETUP_PATH": absolute(
            os.path.join(
                link_setup_app,
                "Contents/MacOS/NotesCTL Resilient Links",
            )
        ),
        "NOTESCTL_PREFERENCES": absolute(preferences_file),
        "NOTESCTL_READ_BROKER_LAUNCH_AGENT": absolute(read_broker_agent),
        "NOTESCTL_READ_BROKER_SOCKET": absolute(read_broker_socket),
        "NOTESCTL_RESILIENT_LINKS_CONFIG": absolute(resilient_config),
        "NOTESCTL_RESOLVER_ACTIVE_MARKER": absolute(resolver_active),
        "NOTESCTL_RESOLVER_LAUNCH_AGENT": absolute(resolver_agent),
        "NOTESCTL_CAPABILITY_HOST_APP": absolute(capability_host_app),
        "NOTESCTL_LINK_SERVICE_APP": absolute(link_service_app),
        "NOTESCTL_URL_HANDLER_APP": absolute(link_service_app),
    },
}
with open(destination, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
chmod 0644 "$STAGED_PRIVATE_DIR/$RUNTIME_PATHS_NAME"
printf '%s\n' "$CAPABILITY_HOST_APP" > "$STAGED_PRIVATE_DIR/.notesctl-url-handler-app"
printf '%s\n' "$LINK_SERVICE_APP" > "$STAGED_PRIVATE_DIR/.notesctl-link-service-app"
STAGED_LINK_SETUP=-
if [ -d "$STAGED_LINK_SETUP_APP" ]; then
  STAGED_LINK_SETUP=$STAGED_LINK_SETUP_APP
  printf '%s\n' "$LINK_SETUP_APP" > "$STAGED_PRIVATE_DIR/.notesctl-link-setup-app"
fi
# A source build remembers its identity so the next build signs the same way.
# An installer app's identity is its publisher's; remembering it would make a
# later source build fail to find that certificate.
if [ -z "$PREBUILT_APP" ] && [ "$REMEMBER_IDENTITY" -eq 1 ]; then
  remembered_identity=$(distribution_value signingIdentity || true)
  (umask 077 && printf '%s\n' "$remembered_identity" > "$STAGED_PRIVATE_DIR/.notesctl-url-handler-signing-identity")
fi
printf 'Staged notesctl launcher for %s\n' "$BIN_DIR/notesctl"

# Commands that an earlier NotesCTL moved aside for its own short names. They
# stay available to the uninstaller, which puts them back.
STAGED_ALIAS_BACKUPS=-
if [ -n "$OLD_LIB_DIR" ] && [ -d "$OLD_LIB_DIR/alias-backups" ]; then
  if [ -e "$ALIAS_BACKUP_DIR" ]; then
    printf 'Left %s in place: %s already exists.\n' "$OLD_LIB_DIR/alias-backups" "$ALIAS_BACKUP_DIR" >&2
  else
    STAGED_ALIAS_BACKUPS="$LIB_BUILD_DIR/alias-backups"
    cp -Rp "$OLD_LIB_DIR/alias-backups" "$STAGED_ALIAS_BACKUPS"
  fi
fi

STAGED_AGENT_DIR="$APP_BUILD_DIR/LaunchAgents"
mkdir -p "$STAGED_AGENT_DIR"
"$PYTHON_PATH" -I -S - "$PAYLOAD_DIR" "$STAGED_AGENT_DIR" "$CAPABILITY_HOST_APP" "$LINK_SERVICE_APP" "$READ_BROKER_SOCKET" "$RESOLVER_ACTIVE" "$EDITOR_ACTIVE" "$LIB_DIR/NotesCTL Editor" <<'PY'
import plistlib, sys
from pathlib import Path
source, out, host_app, link_app, sock, resolver_marker, editor_marker, editor = sys.argv[1:]
source, out = Path(source), Path(out)
host = str(Path(host_app) / "Contents/MacOS/NotesCTL Capability Host")
link = str(Path(link_app) / "Contents/MacOS/NotesCTL Link Service")
specs = (
    ("notesctl-read-broker-launchagent.plist", "net.macstories.notesctl.read-broker.plist", lambda p: p.__setitem__("ProgramArguments", [host, "--run-read-broker", "--socket", sock])),
    ("notesctl-resolver-launchagent.plist", "net.macstories.notesctl.resolver.plist", lambda p: (p["ProgramArguments"].__setitem__(0, link), p["KeepAlive"].__setitem__("PathState", {resolver_marker: True}))),
    ("notesctl-editor-launchagent.plist", "net.macstories.notesctl.editor.plist", lambda p: (p["ProgramArguments"].__setitem__(0, editor), p["KeepAlive"].__setitem__("PathState", {editor_marker: True}))),
)
for template, name, update in specs:
    with (source / template).open("rb") as handle: payload = plistlib.load(handle)
    if (
        template == "notesctl-read-broker-launchagent.plist"
        and payload.get("ProgramArguments")
        != ["__NOTESCTL_HANDLER__", "--run-read-broker", "--socket", "__NOTESCTL_READ_BROKER_SOCKET__"]
    ):
        raise SystemExit("Capability Host LaunchAgent template has an invalid argument contract")
    if (
        template == "notesctl-editor-launchagent.plist"
        and payload.get("ProgramArguments")
        != ["__NOTESCTL_EDITOR__", "--port", "9393"]
    ):
        raise SystemExit("editor LaunchAgent template has an invalid ProgramArguments contract")
    update(payload)
    with (out / name).open("wb") as handle: plistlib.dump(payload, handle, sort_keys=False)
    # open() honors the caller's umask (002 gives 0664), and launchd refuses a
    # group- or world-writable job file.
    (out / name).chmod(0o644)
PY

# A new signing identity makes macOS drop the host's permissions. Refuse it
# unless the user asked for it; an ad-hoc old host has no identity to keep.
designated_requirement() {
  codesign -d -r- "$1" 2>&1 | sed -n 's/^[# ]*designated => //p' | sed -n '1p'
}
INSTALLED_HOST=
for installed_candidate in "$CAPABILITY_HOST_APP" "$LEGACY_HOST_APP"
do
  if [ -d "$installed_candidate" ] && [ ! -L "$installed_candidate" ]; then
    INSTALLED_HOST=$installed_candidate
    break
  fi
done
if [ -n "$INSTALLED_HOST" ]; then
  old_requirement=$(designated_requirement "$INSTALLED_HOST" || true)
  new_requirement=$(designated_requirement "$STAGED_HOST_APP" || true)
  case "$old_requirement" in
    ''|cdhash*) ;;
    *)
      if [ "$old_requirement" != "$new_requirement" ]; then
        if [ "$MIGRATE_SIGNING" -eq 1 ]; then
          printf 'Signing identity changes with --migrate-signing: after this install, grant NotesCTL Capability Host its macOS permissions again (notesctl onboard).\n' >&2
        else
          fail_with 3 signing_identity_changed "The new Capability Host is signed by a different identity than the installed one, and macOS would stop applying its permissions. Rerun with --migrate-signing to accept that, then grant the permissions again."
        fi
      fi
      ;;
  esac
fi
# An ad-hoc signature changes with each build. macOS can keep showing an
# earlier Full Disk Access switch as on without applying it to the new host.
HOST_RESIGNED_AD_HOC=0
if [ "$PAYLOAD_SIGNING" = ad-hoc ] && [ -n "$INSTALLED_HOST" ]; then
  HOST_RESIGNED_AD_HOC=1
fi

RESOLVER_ENABLED=0
[ ! -f "$RESILIENT_CONFIG" ] || ! grep -q '"enabled"[[:space:]]*:[[:space:]]*true' "$RESILIENT_CONFIG" || RESOLVER_ENABLED=1
EDITOR_ENABLED=0
[ ! -f "$PREFERENCES_FILE" ] || ! grep -q '"tailnet.auto-serve"[[:space:]]*:[[:space:]]*true' "$PREFERENCES_FILE" || EDITOR_ENABLED=1

if [ "$DRY_RUN" -eq 1 ]; then
  [ "$STEP_PROGRESS" -eq 0 ] || progress step prepare done
  CURRENT_STEP=
  printf 'Dry run: the new generation was built, verified, and staged; nothing was installed.\n'
  exit 0
fi

# --- Quiesce once, then publish one journaled generation ---
# Everything is staged and every signed app has passed strict verification.
# The Python transaction restores every old destination in reverse order
# after any injected or real failure.
step stop
BROKER_WAS_LOADED=0
RESOLVER_WAS_LOADED=0
EDITOR_WAS_LOADED=0
URL_HANDLER_WAS_LOADED=0
RESOLVER_MARKER_WAS_PRESENT=0
EDITOR_MARKER_WAS_PRESENT=0
[ ! -e "$RESOLVER_ACTIVE" ] || RESOLVER_MARKER_WAS_PRESENT=1
[ ! -e "$EDITOR_ACTIVE" ] || EDITOR_MARKER_WAS_PRESENT=1
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ]; then
  command -v launchctl >/dev/null 2>&1 || fail launchctl_unavailable "cannot quiesce NotesCTL services because launchctl is unavailable."
  ! job_is_ours "$READ_BROKER_AGENT_LABEL" "$READ_BROKER_AGENT" || BROKER_WAS_LOADED=1
  ! job_is_ours "$RESOLVER_AGENT_LABEL" "$RESOLVER_AGENT" || RESOLVER_WAS_LOADED=1
  ! job_is_ours "$EDITOR_AGENT_LABEL" "$EDITOR_AGENT" || EDITOR_WAS_LOADED=1
  ! job_is_ours "$URL_HANDLER_AGENT_LABEL" "$URL_HANDLER_AGENT" || URL_HANDLER_WAS_LOADED=1
fi
restore_old_services() {
  SERVICES_QUIESCED=0
  [ "$RESOLVER_MARKER_WAS_PRESENT" -eq 0 ] || (umask 077 && printf 'active\n' > "$RESOLVER_ACTIVE")
  [ "$EDITOR_MARKER_WAS_PRESENT" -eq 0 ] || (umask 077 && printf 'active\n' > "$EDITOR_ACTIVE")
  [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" = "1" ] || {
    [ "$URL_HANDLER_WAS_LOADED" -eq 0 ] || launchctl bootstrap "gui/$(id -u)" "$URL_HANDLER_AGENT" >/dev/null 2>&1 || true
    [ "$BROKER_WAS_LOADED" -eq 0 ] || launchctl bootstrap "gui/$(id -u)" "$READ_BROKER_AGENT" >/dev/null 2>&1 || true
    [ "$RESOLVER_WAS_LOADED" -eq 0 ] || launchctl bootstrap "gui/$(id -u)" "$RESOLVER_AGENT" >/dev/null 2>&1 || true
    [ "$EDITOR_WAS_LOADED" -eq 0 ] || launchctl bootstrap "gui/$(id -u)" "$EDITOR_AGENT" >/dev/null 2>&1 || true
  }
}
SERVICES_QUIESCED=1
stop_read_broker_agent || fail services_did_not_stop "The Capability Host did not stop; nothing was replaced."
stop_resolver_agent || fail services_did_not_stop "The resolver did not stop; nothing was replaced."
stop_editor_agent || fail services_did_not_stop "The template editor did not stop; nothing was replaced."
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && job_is_ours "$URL_HANDLER_AGENT_LABEL" "$URL_HANDLER_AGENT"; then
  launchctl bootout "gui/$(id -u)/$URL_HANDLER_AGENT_LABEL" >/dev/null 2>&1 || true
  url_wait=0
  while launchctl print "gui/$(id -u)/$URL_HANDLER_AGENT_LABEL" >/dev/null 2>&1 && [ "$url_wait" -lt 50 ]; do
    sleep 0.1
    url_wait=$((url_wait + 1))
  done
  if launchctl print "gui/$(id -u)/$URL_HANDLER_AGENT_LABEL" >/dev/null 2>&1; then
    fail services_did_not_stop "the URL-handler registration job did not stop; the installed generation was not replaced."
  fi
fi

step install
if ! "$PYTHON_PATH" -I -S - "$LIB_BUILD_DIR" "$LIB_DIR" "$BIN_BUILD_DIR/notesctl" "$BIN_DIR/notesctl" \
  "$STAGED_HOST_APP" "$CAPABILITY_HOST_APP" \
  "$STAGED_LINK_SERVICE_APP" "$LINK_SERVICE_APP" \
  "$STAGED_LINK_SETUP" "$LINK_SETUP_APP" \
  "$STAGED_AGENT_DIR" "$LAUNCH_AGENT_DIR" "$STAGED_ALIAS_BACKUPS" \
  "$LEGACY_HOST_APP" "$URL_HANDLER_AGENT" "${OLD_COMMANDS_FOLDER:--}" "${OLD_LIB_DIR:--}" <<'PY'
import os
import shutil
import signal
import sys
from pathlib import Path

# A closed Terminal window must not stop the swap halfway.
signal.signal(signal.SIGHUP, signal.SIG_IGN)


def terminated(_number, _frame):
    raise KeyboardInterrupt("terminated")


# kill undoes the swap the same way Control-C does.
signal.signal(signal.SIGTERM, terminated)
staged_lib, lib_dst, launcher, launcher_dst, app, app_dst, service, service_dst, link, link_dst, staged_agents, agent_dst, alias_backups, legacy_app, retired_agent, old_commands, old_lib = (
    None if value == "-" else Path(value) for value in sys.argv[1:]
)
helpers = ("notesctl-bridge", "notesctl-pasteboard", "notesctl-transcribe", "notesctl-private", "notesctl-pencilkit", "notesctl-paper", "notesctl-paperkit-decode", "notesctl-paperkit-create")
records = (".notesctl-runtime-paths.json", ".notesctl-build-report.json", ".notesctl-link-setup-app", ".notesctl-url-handler-app", ".notesctl-link-service-app", ".notesctl-url-handler-signing-identity")
# (new file or None, destination). A destination with no new file is removed when
# this generation commits.
pairs = [(staged_lib / "notesctl", lib_dst / "notesctl"), (app, app_dst), (service, service_dst), (link, link_dst)]
for name in (*helpers, "NotesCTL Editor", "NotesCTL Setup", *records):
    source = staged_lib / "private" / name
    pairs.append((source if source.exists() else None, lib_dst / name))
runtime = staged_lib / "runtime"
pairs.append((runtime if runtime.exists() else None, lib_dst / "runtime"))
pairs.append((staged_lib / "uninstall.sh", lib_dst / "uninstall.sh"))
# An unsafe authoring library that builds before 1.0 installed.
pairs.append((None, lib_dst / "libnotesctl-paperkit-create.dylib"))
if alias_backups is not None:
    pairs.append((alias_backups, lib_dst / "alias-backups"))
# The host folder was renamed; the old one leaves with this generation and a
# rollback restores it together with the LaunchAgent that points into it.
pairs.append((None, legacy_app))
# The login job of earlier versions leaves the same way.
pairs.append((None, retired_agent))
for source in sorted(staged_agents.iterdir()):
    pairs.append((source, agent_dst / source.name))
pairs.append((launcher, launcher_dst))
# Before 1.2.0 the private files were among the commands. The last three names
# are programs that even older builds installed.
if old_commands is not None:
    for name in (*helpers, "notesctl-editor", "notesctl-permissions", ".notesctl-lib-dir", *records, "notesctl-link-setup", "notesctl-resolver", "notesctl-read-broker"):
        old = old_commands / name
        if old.is_symlink() or not old.is_dir():
            pairs.append((None, old))
if old_lib is not None:
    names = ["notesctl", "runtime", "uninstall.sh", "libnotesctl-paperkit-create.dylib"]
    pairs += [(None, old_lib / name) for name in (*names, *(["alias-backups"] if alias_backups else []))]


def transaction_backup(destination):
    return destination.with_name(destination.name + ".notesctl-transaction-backup")


# A backup left by an earlier install may be the only copy of a previous file.
# Name every one before anything moves, and keep them all.
stale = [
    backup
    for backup in (transaction_backup(destination) for _source, destination in pairs)
    if backup.exists() or backup.is_symlink()
]
if stale:
    print("ERROR: an earlier NotesCTL install left these transaction backups, so nothing was replaced:", file=sys.stderr)
    for backup in stale:
        print(f"  {backup}", file=sys.stderr)
    print(
        "Each one is the previous copy of the same path without the "
        ".notesctl-transaction-backup suffix. If that path exists, delete the backup "
        "or move it to the Trash; if it is missing, rename the backup back to that "
        "path. Then run the installer again.",
        file=sys.stderr,
    )
    raise SystemExit(1)
# A signal waits while a file moves and is written down, so the rollback below
# never misses one. It arrives as soon as the step is complete.
stops = {signal.SIGINT, signal.SIGTERM}
applied = []
fail_at = int(os.environ.get("NOTESCTL_TEST_PUBLISH_FAIL_AT", "0") or 0)
try:
    for index, (source, destination) in enumerate(pairs, 1):
        destination.parent.mkdir(parents=True, exist_ok=True)
        backup = transaction_backup(destination)
        if backup.exists() or backup.is_symlink():
            raise OSError(f"unfinished NotesCTL transaction backup exists: {backup}")
        existed = destination.exists() or destination.is_symlink()
        signal.pthread_sigmask(signal.SIG_BLOCK, stops)
        if existed:
            os.replace(destination, backup)
        applied.append((destination, backup, existed))
        signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)
        if fail_at == index:
            raise OSError("injected NotesCTL publish failure")
        if source is not None:
            os.replace(source, destination)
    signal.pthread_sigmask(signal.SIG_BLOCK, stops)
    (staged_lib / "committed").touch()
except BaseException:
    # Roll back after any failure, Control-C (KeyboardInterrupt) included. A
    # second Control-C must not stop that halfway.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)
    for destination, backup, existed in reversed(applied):
        if destination.exists() or destination.is_symlink():
            shutil.rmtree(destination) if destination.is_dir() and not destination.is_symlink() else destination.unlink()
        if existed and (backup.exists() or backup.is_symlink()):
            os.replace(backup, destination)
    raise
# The new generation is in place, so a signal no longer rolls back.
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)
cleanup_fail_at = int(os.environ.get("NOTESCTL_TEST_BACKUP_CLEANUP_FAIL_AT", "0") or 0)
for index, (_destination, backup, existed) in enumerate(applied, 1):
    if not existed:
        continue
    try:
        if cleanup_fail_at == index:
            raise OSError("injected NotesCTL backup cleanup failure")
        shutil.rmtree(backup) if backup.is_dir() and not backup.is_symlink() else backup.unlink()
    except OSError as exc:
        print(f"WARNING: committed NotesCTL generation but could not remove transaction backup {backup}: {exc}", file=sys.stderr)
# Stage folders of an installer that was killed before it could clean up.
for folder in filter(None, (old_commands, old_lib)):
    for stage in folder.glob(".notesctl-build.??????"):
        shutil.rmtree(stage, ignore_errors=True)
if old_lib is not None:
    try:
        (old_lib / ".DS_Store").unlink(missing_ok=True)
        old_lib.rmdir()
    except OSError:
        if old_lib.is_dir():
            kept = ", ".join(sorted(entry.name for entry in old_lib.iterdir())) or "it is a link"
            print(f"Left {old_lib} in place, because NotesCTL did not put everything there: {kept}.", file=sys.stderr)
PY
then
  fail publish_failed "Installing the new generation failed; the previous one was restored."
fi
INSTALLED_ALIASES=
for cli_alias in $CLI_ALIASES
do
  install_cli_alias "$cli_alias"
done
for cli_alias in $OLD_CLI_ALIASES
do
  ! is_notesctl_alias "$BIN_DIR/$cli_alias" || INSTALLED_ALIASES="$INSTALLED_ALIASES $cli_alias"
done
printf 'Installed aliases:%s\n' "${INSTALLED_ALIASES:- none}"
if [ -n "$OLD_COMMANDS_FOLDER$OLD_LIB_DIR" ]; then
  printf 'Moved NotesCTL'"'"'s own files into %s. The commands in %s work as before.\n' "$LIB_DIR" "$BIN_DIR"
fi
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && [ -x "$LSREGISTER" ]; then
  "$LSREGISTER" -u "$CAPABILITY_HOST_APP" >/dev/null 2>&1 || true
  "$LSREGISTER" -u "$LEGACY_HOST_APP" >/dev/null 2>&1 || true
  "$LSREGISTER" -f "$LINK_SERVICE_APP" >/dev/null 2>&1 || printf 'WARNING: could not register NotesCTL Link Service.app with LaunchServices.\n' >&2
fi
[ "$ADD_TO_PATH" -eq 0 ] || add_bin_dir_to_path

step start
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ]; then
  launchctl bootstrap "gui/$(id -u)" "$READ_BROKER_AGENT" >/dev/null 2>&1 || printf 'WARNING: could not start the Capability Host.\n' >&2
  if [ "$RESOLVER_ENABLED" -eq 1 ]; then
    (umask 077 && printf 'active\n' > "$RESOLVER_ACTIVE")
    launchctl bootstrap "gui/$(id -u)" "$RESOLVER_AGENT" >/dev/null 2>&1 || printf 'WARNING: could not start the resolver.\n' >&2
  fi
  if [ "$EDITOR_ENABLED" -eq 1 ]; then
    (umask 077 && printf 'active\n' > "$EDITOR_ACTIVE")
    launchctl bootstrap "gui/$(id -u)" "$EDITOR_AGENT" >/dev/null 2>&1 || printf 'WARNING: could not start the editor.\n' >&2
  fi
fi
SERVICES_QUIESCED=0
printf 'Installed always-on NotesCTL Capability Host LaunchAgent -> %s\n' "$READ_BROKER_AGENT"
printf 'Installed optional resilient-link resolver LaunchAgent -> %s\n' "$RESOLVER_AGENT"

# The template editor never reads the Notes database, so its service runs from
# the plain launcher instead of the Full Disk Access Capability Host app.
printf 'Installed optional template editor LaunchAgent -> %s\n' "$EDITOR_AGENT"

# The MCP endpoint service (notesctl mcp install tailscale) runs the launcher
# that was just replaced; restart it so it serves the new code.
MCP_HTTP_AGENT_LABEL="net.macstories.notesctl.mcp-http"
MCP_HTTP_AGENT="$LAUNCH_AGENT_DIR/$MCP_HTTP_AGENT_LABEL.plist"
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && command -v launchctl >/dev/null 2>&1 \
   && job_is_ours "$MCP_HTTP_AGENT_LABEL" "$MCP_HTTP_AGENT"; then
  launchctl kickstart -k "gui/$(id -u)/$MCP_HTTP_AGENT_LABEL" >/dev/null 2>&1 || true
  printf 'Restarted the MCP endpoint service for your other devices.\n'
fi

step check
"$BIN_DIR/notesctl" --version >/dev/null || fail launcher_failed "The installed notesctl command did not start."
# The host starts at login and on bootstrap. Prove it answers its local
# protocol ping; this needs no macOS permission and never reads Notes.
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ]; then
  if ! "$PYTHON_PATH" -I -S - "$LIB_DIR" "$BIN_DIR" "$CAPABILITY_HOST_APP" \
    "$READ_BROKER_AGENT" "$READ_BROKER_SOCKET" <<'PY'
import os
import sys
import time

library, bin_dir, app, agent, broker_socket = sys.argv[1:]
sys.path.insert(0, library)
os.environ.update(
    {
        "NOTESCTL_BIN_DIR": bin_dir,
        "NOTESCTL_LIB_DIR": library,
        "NOTESCTL_CAPABILITY_HOST_APP": app,
        "NOTESCTL_READ_BROKER_LAUNCH_AGENT": agent,
        "NOTESCTL_READ_BROKER_SOCKET": broker_socket,
    }
)
from notesctl import read_broker

deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    if read_broker.status(timeout=0.5, full=False).get("available") is True:
        raise SystemExit(0)
    time.sleep(0.2)
raise SystemExit(1)
PY
  then
    fail host_not_responding "NotesCTL was installed, but the Capability Host did not answer its local protocol probe. Run notesctl doctor --verbose for details."
  fi
fi
# An updated host carries updated plugin assets. Refresh only connections the
# user already enabled; a missing client is reported without undoing the install.
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ]; then
  if ! "$PYTHON_PATH" -I -S - "$LIB_DIR" "$BIN_DIR" "$CAPABILITY_HOST_APP" <<'PYTHON'
import os
import sys
library, bin_dir, app = sys.argv[1:]
sys.path.insert(0, library)
os.environ.update(NOTESCTL_BIN_DIR=bin_dir, NOTESCTL_LIB_DIR=library, NOTESCTL_CAPABILITY_HOST_APP=app)
os.environ["PATH"] = os.pathsep.join([bin_dir, "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")])
from notesctl.mcp.installers import refresh_installed_plugins
for result in refresh_installed_plugins():
    client = result["client"]
    if result.get("ok") and result.get("verified"):
        print(f"Updated {client} plugin. Start a new conversation to load it.")
    else:
        print(f"WARNING: {client} plugin could not be refreshed: {result.get('error', 'not verified')}. Run notesctl mcp install {client} --yes to retry.", file=sys.stderr)
PYTHON
  then
    printf 'WARNING: AI plugin refresh failed. Run notesctl mcp status to check your connections.\n' >&2
  fi
fi

if [ "$HOST_RESIGNED_AD_HOC" -eq 1 ]; then
  printf 'The Capability Host was re-signed ad hoc. If notesctl doctor shows "Full Disk Access: no", turn NotesCTL Capability Host off and on again in System Settings > Privacy & Security > Full Disk Access, then run notesctl permissions restart-host.\n'
fi

case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    if [ "$ADD_TO_PATH" -eq 0 ]; then
      printf '\nAdd notesctl to your PATH (or rerun with --add-to-path):\n'
      printf '  export PATH="%s:$PATH"\n' "$BIN_DIR"
    fi
    ;;
esac

printf '\nNext steps:\n'
printf '  %s/notesctl --version\n' "$BIN_DIR"
printf '  %s/notesctl onboard\n' "$BIN_DIR"
printf '  %s/notesctl mcp install      connect Claude, Codex, Grok Build, Antigravity, and other AI apps\n' "$BIN_DIR"
printf '  %s/notesctl mcp status       see which apps are connected\n' "$BIN_DIR"
printf '  %s/notesctl mcp install tailscale   optional: serve to your other devices over Tailscale\n' "$BIN_DIR"
printf '  %s/notesctl doctor --json    check readiness and permissions (add --verbose for the full report)\n' "$BIN_DIR"
printf '  %s/notesctl capabilities --json\n' "$BIN_DIR"
printf '  %s/notesctl url-handler --json\n' "$BIN_DIR"
[ "$STEP_PROGRESS" -eq 0 ] || progress step check done
CURRENT_STEP=

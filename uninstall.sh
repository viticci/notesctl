#!/bin/sh
# Remove NotesCTL from this account. install.sh publishes a copy at
# ~/Library/Application Support/NotesCTL/Client/uninstall.sh. It also removes an
# install from before 1.2.0, which kept its files in ~/.local/bin and
# ~/.local/share/notesctl. Saved templates, the paragraph-link registry, and the
# local signing certificate in ~/Library/Application Support/NotesCTL Signing
# stay: a later build needs that certificate to keep macOS permissions.
set -eu

# The installed copy reads its folders from the record beside it, so it removes
# its own install, wherever that is. The environment wins when it names a folder.
SELF_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
recorded_path() {
  /usr/bin/plutil -extract "$1" raw -o - "$2/.notesctl-runtime-paths.json" 2>/dev/null || true
}
if [ -z "${PREFIX:-}${NOTESCTL_LIB_DIR:-}" ] && [ -f "$SELF_DIR/.notesctl-runtime-paths.json" ]; then
  NOTESCTL_LIB_DIR=$SELF_DIR
  recorded_preferences=$(recorded_path paths.NOTESCTL_PREFERENCES "$SELF_DIR")
  case "$recorded_preferences" in
    /*"/Library/Application Support/NotesCTL/preferences.json")
      PREFIX=${recorded_preferences%"/Library/Application Support/NotesCTL/preferences.json"}
      ;;
  esac
fi
PREFIX="${PREFIX:-$HOME}"
LIB_DIR="${NOTESCTL_LIB_DIR:-$PREFIX/Library/Application Support/NotesCTL/Client}"
RECORDED_BIN_DIR=$(recorded_path binDir "$LIB_DIR")
BIN_DIR="${NOTESCTL_BIN_DIR:-${RECORDED_BIN_DIR:-$PREFIX/.local/bin}}"
RECORDED_HOST=$(recorded_path paths.NOTESCTL_CAPABILITY_HOST_APP "$LIB_DIR")
RECORDED_APP_DIR=${RECORDED_HOST%/*}
APP_DIR="${NOTESCTL_APP_DIR:-${RECORDED_APP_DIR:-$PREFIX/Applications}}"
CLI_ALIASES="notectl notes applenotes nctl"
# The library folder of an install from before 1.2.0.
OLD_LIB_DIR=$(sed -n '1p' "$BIN_DIR/.notesctl-lib-dir" 2>/dev/null) || OLD_LIB_DIR=
[ -n "$OLD_LIB_DIR" ] || OLD_LIB_DIR="$PREFIX/.local/share/notesctl"
CAPABILITY_HOST_APP="$APP_DIR/NotesCTL Capability Host.app"
# The Capability Host folder before 1.0.
LEGACY_HOST_APP="$APP_DIR/NotesCTL URL Handler.app"
LINK_SERVICE_APP="$APP_DIR/NotesCTL Link Service.app"
LINK_SETUP_APP="$APP_DIR/NotesCTL Resilient Links.app"
RECORDED_AGENT=$(recorded_path paths.NOTESCTL_READ_BROKER_LAUNCH_AGENT "$LIB_DIR")
RECORDED_AGENT_DIR=${RECORDED_AGENT%/*}
LAUNCH_AGENT_DIR="${NOTESCTL_LAUNCH_AGENT_DIR:-${RECORDED_AGENT_DIR:-$PREFIX/Library/LaunchAgents}}"
# Only earlier versions installed this job.
URL_HANDLER_AGENT_LABEL="net.macstories.notesctl.url-handler-registration"
URL_HANDLER_AGENT="$LAUNCH_AGENT_DIR/$URL_HANDLER_AGENT_LABEL.plist"
RESOLVER_AGENT_LABEL="net.macstories.notesctl.resolver"
RESOLVER_AGENT="$LAUNCH_AGENT_DIR/$RESOLVER_AGENT_LABEL.plist"
READ_BROKER_AGENT_LABEL="net.macstories.notesctl.read-broker"
READ_BROKER_AGENT="$LAUNCH_AGENT_DIR/$READ_BROKER_AGENT_LABEL.plist"
READ_BROKER_SOCKET="$PREFIX/Library/Application Support/NotesCTL/read-broker.sock"
RESILIENT_CONFIG="$PREFIX/Library/Application Support/NotesCTL/resilient-links.json"
RESOLVER_ACTIVE="$PREFIX/Library/Application Support/NotesCTL/resolver-active"
EDITOR_AGENT_LABEL="net.macstories.notesctl.editor"
EDITOR_AGENT="$LAUNCH_AGENT_DIR/$EDITOR_AGENT_LABEL.plist"
EDITOR_ACTIVE="$PREFIX/Library/Application Support/NotesCTL/editor-active"
EDITOR_TOKEN="$PREFIX/Library/Application Support/NotesCTL/editor-token"
MCP_HTTP_AGENT_LABEL="net.macstories.notesctl.mcp-http"
MCP_HTTP_AGENT="$LAUNCH_AGENT_DIR/$MCP_HTTP_AGENT_LABEL.plist"
MCP_HTTP_CONFIG="$PREFIX/Library/Application Support/NotesCTL/mcp-http.json"
MCP_HTTP_LOG="$PREFIX/Library/Logs/NotesCTL/mcp-http.log"
PREFERENCES_FILE="$PREFIX/Library/Application Support/NotesCTL/preferences.json"
# The ChatGPT workspace's state. Its saved searches (searches.json) stay.
WORKSPACE_STATE="$PREFIX/Library/Application Support/NotesCTL/desktop"
PATH_MARKER='# Added by NotesCTL (install.sh --add-to-path)'

# Every notesctl launcher since 1.0 names this variable; another command does not.
is_our_launcher() {
  [ -f "$BIN_DIR/notesctl" ] && grep -q NOTESCTL_LIB_DIR "$BIN_DIR/notesctl" 2>/dev/null
}

# A folder can have a runtime or an uninstall.sh of its own. Our package, the
# copy of it that a stopped install set aside, or our record says it is NotesCTL's.
holds_our_library() {
  [ -f "$1/notesctl/cli.py" ] || [ -f "$1/notesctl.notesctl-transaction-backup/cli.py" ] || [ -f "$1/.notesctl-runtime-paths.json" ]
}
# Nothing in another folder is read, moved, or removed: the steps below look in
# one that macOS keeps empty instead.
SHOWN_LIB_DIR=$LIB_DIR
holds_our_library "$LIB_DIR" || LIB_DIR=/var/empty/notesctl
holds_our_library "$OLD_LIB_DIR" || OLD_LIB_DIR=/var/empty/notesctl

# Check every folder first. Stopping halfway would leave a command without its app.
# must_be_writable FOLDER FILE...: only when one of our files is in it.
must_be_writable() {
  checked_folder=$1
  shift
  for checked_file in "$@"
  do
    if { [ -e "$checked_file" ] || [ -L "$checked_file" ]; } && [ ! -w "$checked_folder" ]; then
      printf 'Nothing was removed, because NotesCTL has files in %s and that folder is read-only for you. Check its permissions, then uninstall again.\n' "$checked_folder" >&2
      exit 1
    fi
  done
}
! is_our_launcher || must_be_writable "$BIN_DIR" "$BIN_DIR/notesctl"
must_be_writable "$BIN_DIR" "$BIN_DIR/.notesctl-lib-dir"
for checked_library in "$LIB_DIR" "$OLD_LIB_DIR"
do
  must_be_writable "$checked_library" "$checked_library/notesctl" "$checked_library/uninstall.sh"
done
must_be_writable "$APP_DIR" "$CAPABILITY_HOST_APP" "$LEGACY_HOST_APP" "$LINK_SERVICE_APP" "$LINK_SETUP_APP"
must_be_writable "$LAUNCH_AGENT_DIR" "$READ_BROKER_AGENT" "$RESOLVER_AGENT" "$EDITOR_AGENT" "$URL_HANDLER_AGENT" "$MCP_HTTP_AGENT"
must_be_writable "$PREFIX/Library/Application Support/NotesCTL" "$PREFERENCES_FILE" "$EDITOR_TOKEN" "$READ_BROKER_SOCKET"
must_be_writable "$WORKSPACE_STATE" "$WORKSPACE_STATE/settings.json" "$WORKSPACE_STATE/operations.json" "$WORKSPACE_STATE/state.lock"
must_be_writable "${MCP_HTTP_LOG%/*}" "$MCP_HTTP_LOG"
# Folders that go away whole need every folder inside them to be writable too.
for removed_folder in "$CAPABILITY_HOST_APP" "$LEGACY_HOST_APP" "$LINK_SERVICE_APP" "$LINK_SETUP_APP" \
  "$LIB_DIR/notesctl" "$LIB_DIR/runtime" "$LIB_DIR/alias-backups" \
  "$OLD_LIB_DIR/notesctl" "$OLD_LIB_DIR/runtime" "$OLD_LIB_DIR/alias-backups"
do
  closed_folder=$(find "$removed_folder" "$removed_folder.notesctl-transaction-backup" -type d -exec sh -c 'for folder do [ -w "$folder" ] || printf "%s\n" "$folder"; done' sh {} + 2>/dev/null | sed -n 1p)
  [ -z "$closed_folder" ] || must_be_writable "$closed_folder" "$closed_folder"
done

# A Python for the steps below: NotesCTL's own, or whatever the Mac has.
find_python() {
  for found_python in "$LIB_DIR/runtime/bin/python3" "$OLD_LIB_DIR/runtime/bin/python3"
  do
    [ ! -x "$found_python" ] || { printf '%s\n' "$found_python"; return 0; }
  done
  command -v python3 || true
}

# Job labels are shared by every NotesCTL install on this account; act only on
# a job launchd loaded from this install's plist. Another install's job (a
# custom PREFIX, a test sandbox) keeps running and keeps its files.
# FOREIGN_JOBS lists those labels, for the tailnet routes below.
FOREIGN_JOBS=
stop_and_wait_job() {
  job_label=$1
  job_name=$2
  job_plist=$3
  if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" = "1" ]; then
    return 0
  fi
  if ! command -v launchctl >/dev/null 2>&1; then
    printf 'ERROR: cannot prove %s is stopped because launchctl is unavailable; no NotesCTL runtime files were removed.\n' "$job_name" >&2
    return 1
  fi
  job="gui/$(id -u)/$job_label"
  launchctl print "$job" >/dev/null 2>&1 || return 0
  if ! launchctl print "$job" 2>/dev/null | sed 's/^[[:space:]]*//' | grep -Fqx "path = $job_plist"; then
    printf 'Left the %s running: another NotesCTL install loaded it.\n' "$job_name"
    FOREIGN_JOBS="$FOREIGN_JOBS $job_label "
    return 0
  fi
  launchctl bootout "$job" >/dev/null 2>&1 || true
  wait_count=0
  while launchctl print "$job" >/dev/null 2>&1 && [ "$wait_count" -lt 100 ]; do
    sleep 0.1
    wait_count=$((wait_count + 1))
  done
  if launchctl print "$job" >/dev/null 2>&1; then
    printf 'ERROR: %s did not stop within 10 seconds; no NotesCTL runtime files were removed.\n' "$job_name" >&2
    return 1
  fi
}

# Stop serving other devices first, while the command and its settings exist.
# When Tailscale does not confirm it, the route would outlive both. A command
# that no longer runs cannot remove it, so it does not hold the uninstall back.
if grep -q '"tailscale"' "$MCP_HTTP_CONFIG" 2>/dev/null && is_our_launcher && "$BIN_DIR/notesctl" --version >/dev/null 2>&1; then
  if ! REMOTE_OUTPUT=$("$BIN_DIR/notesctl" mcp uninstall tailscale --yes 2>&1); then
    printf '%s\n' "$REMOTE_OUTPUT" >&2
    printf 'Nothing was uninstalled, because remote access through Tailscale could not be turned off. Open Tailscale, then uninstall again. If you deleted Tailscale, delete %s first.\n' "$MCP_HTTP_CONFIG" >&2
    exit 1
  fi
fi

# Stop every process which can execute or reference installed files before the
# first alias, package, helper, app, socket, or preference is removed.
stop_and_wait_job "$READ_BROKER_AGENT_LABEL" "Capability Host" "$READ_BROKER_AGENT"
stop_and_wait_job "$RESOLVER_AGENT_LABEL" "resilient-link resolver" "$RESOLVER_AGENT"
stop_and_wait_job "$EDITOR_AGENT_LABEL" "template editor" "$EDITOR_AGENT"
stop_and_wait_job "$URL_HANDLER_AGENT_LABEL" "URL-handler registration job" "$URL_HANDLER_AGENT"
stop_and_wait_job "$MCP_HTTP_AGENT_LABEL" "MCP endpoint service" "$MCP_HTTP_AGENT"

# Disconnect AI apps whose MCP config points at this launcher, while it still
# exists. Entries that point at another NotesCTL install are left alone. This
# includes the NotesCTL plugin in Codex and Claude Code when its marketplace is
# this host's.
# A missing or older launcher is not a failure.
LAUNCHER_PRESENT=0
{ [ ! -x "$BIN_DIR/notesctl" ] || ! is_our_launcher; } || LAUNCHER_PRESENT=1
if [ "$LAUNCHER_PRESENT" -eq 1 ]; then
  if "$BIN_DIR/notesctl" mcp uninstall --all --yes >/dev/null 2>&1; then
    printf 'Disconnected AI apps that pointed at this NotesCTL launcher.\n'
  else
    printf 'Could not disconnect every AI app; run `notesctl mcp status` after reinstalling if one still lists NotesCTL.\n'
  fi
else
  printf 'NotesCTL launcher was missing; AI app MCP configs may still list it.\n'
fi

# Without the launcher, remove the plugin marketplace from Codex or Claude Code
# directly, and only when it points inside a host this uninstall removes; a
# marketplace added from a checkout is not ours to remove.
remove_plugin_marketplace() {
  plugin_client=$1
  command -v "$plugin_client" >/dev/null 2>&1 || return 0
  plugin_python=$(find_python)
  [ -n "$plugin_python" ] || return 0
  marketplaces=$("$plugin_client" plugin marketplace list --json 2>/dev/null) || return 0
  # Prints "ours" when removing one of the hosts named as arguments takes the
  # notesctl-local marketplace with it. Files are compared, not path text, so
  # "..", a symlinked folder, or another capitalization cannot fool it.
  marketplace_owner=$(printf '%s' "$marketplaces" | "$plugin_python" -I -S -c '
import json
import os
import sys


def same(left, right, follow):
    try:
        stat = os.stat if follow else os.lstat
        return os.path.samestat(stat(left), stat(right))
    except OSError:
        return False


def ancestors(path):
    while True:
        yield path
        parent = os.path.dirname(path)
        if parent == path:
            return
        path = parent


def follows(path, link, depth=0):
    """Whether resolving `path` passes through the symlink `link`."""
    current = os.sep
    for part in path.split(os.sep):
        if part in ("", "."):
            continue
        if part == "..":
            current = os.path.dirname(current)
            continue
        step = os.path.join(current, part)
        if os.path.islink(step):
            if same(step, link, False):
                return True
            target = os.path.join(current, os.readlink(step))
            if depth < 40 and follows(target, link, depth + 1):
                return True
            step = os.path.realpath(step)
        current = step
    return False


def removed_with(root, host):
    if not os.path.lexists(host):
        # The host is already gone, so there is no file to compare: a path
        # that names a place inside it is a registration left behind. One that
        # leads nowhere may also differ from the host in capitalization.
        root_path, host = os.path.realpath(root), os.path.realpath(host)
        if not os.path.exists(root_path):
            root_path, host = root_path.casefold(), host.casefold()
        return root_path == host or root_path.startswith(host + os.sep)
    if os.path.islink(host):
        # Only the link goes; its target stays. The marketplace is lost only
        # when its path, as registered, is reached through that link.
        return follows(root, host)
    return any(same(step, host, True) for step in ancestors(os.path.realpath(root)))


try:
    payload = json.load(sys.stdin)
except ValueError:
    raise SystemExit(0)
# Codex wraps its list and names the folder "root"; Claude Code prints a bare
# list and names it "path".
entries = payload.get("marketplaces") if isinstance(payload, dict) else payload
for entry in entries if isinstance(entries, list) else []:
    if isinstance(entry, dict) and entry.get("name") == "notesctl-local":
        root = entry.get("root", entry.get("path"))
        if isinstance(root, str) and os.path.isabs(root):
            if any(removed_with(root, host) for host in sys.argv[1:]):
                print("ours")
        break
' "$CAPABILITY_HOST_APP" "$LEGACY_HOST_APP" 2>/dev/null) || return 0
  [ "$marketplace_owner" = ours ] || return 0
  if [ "$plugin_client" = claude ]; then
    claude plugin uninstall notesctl@notesctl-local --scope user >/dev/null 2>&1 || true
    plugin_client_name='Claude Code'
  else
    codex plugin remove notesctl@notesctl-local >/dev/null 2>&1 || true
    plugin_client_name='Codex'
  fi
  "$plugin_client" plugin marketplace remove notesctl-local >/dev/null 2>&1 || true
  printf 'Removed the NotesCTL plugin marketplace from %s.\n' "$plugin_client_name"
}
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && [ "$LAUNCHER_PRESENT" -eq 0 ]; then
  remove_plugin_marketplace codex
  remove_plugin_marketplace claude
fi

# Withdraw NotesCTL's tailnet routes while the package still exists. It finds
# Tailscale the way publishing did (NOTESCTL_TAILSCALE_PATH, PATH, Homebrew, or
# the Tailscale app) and removes only a "/" route that still points at the
# resolver or the editor, so other Serve routes and path mounts stay published.
# Like the jobs above, a route stays when another install loaded that service:
# its resolver or editor uses the same ports and keeps serving that route.
owns_job() {
  case "$FOREIGN_JOBS" in *" $1 "*) printf 0 ;; *) printf 1 ;; esac
}
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ]; then
  UNINSTALL_PYTHON=$(find_python)
  PACKAGE_DIR=$LIB_DIR
  [ -f "$PACKAGE_DIR/notesctl/services.py" ] || PACKAGE_DIR=$OLD_LIB_DIR
  if [ -n "$UNINSTALL_PYTHON" ] && [ -f "$PACKAGE_DIR/notesctl/services.py" ]; then
    NOTESCTL_PREFERENCES="$PREFERENCES_FILE" "$UNINSTALL_PYTHON" -I -S -c '
import sys
sys.path.insert(0, sys.argv[1])
from notesctl.services import withdraw_owned_routes
withdraw_owned_routes(resolver=sys.argv[2] == "1", editor=sys.argv[3] == "1")
' "$PACKAGE_DIR" "$(owns_job "$RESOLVER_AGENT_LABEL")" "$(owns_job "$EDITOR_AGENT_LABEL")" >/dev/null 2>&1 || true
  fi
fi

remove_transaction_backup() {
  # The installer creates only this exact sibling path for one known
  # destination. Do not scan for similarly named user files.
  rm -rf "$1.notesctl-transaction-backup"
}

is_notesctl_alias() {
  alias_path=$1
  [ -L "$alias_path" ] || return 1
  alias_target=$(readlink "$alias_path")
  [ "$alias_target" = "notesctl" ] || [ "$alias_target" = "$BIN_DIR/notesctl" ]
}

for cli_alias in $CLI_ALIASES
do
  alias_path="$BIN_DIR/$cli_alias"
  if is_notesctl_alias "$alias_path"; then
    rm -f "$alias_path"
  fi
  # A command that an earlier NotesCTL moved aside for its own goes back.
  for backup_path in "$LIB_DIR/alias-backups/$cli_alias" "$OLD_LIB_DIR/alias-backups/$cli_alias"
  do
    if ! { [ -e "$alias_path" ] || [ -L "$alias_path" ]; } && \
       { [ -e "$backup_path" ] || [ -L "$backup_path" ]; }; then
      mv "$backup_path" "$alias_path"
    fi
  done
done

# remove_file PATH removes one file or link this install put there, and a
# transaction backup of it. A folder with that name is someone else's.
remove_file() {
  if [ -d "$1" ] && [ ! -L "$1" ]; then
    printf 'Left in place: %s is a folder, not a NotesCTL file.\n' "$1"
    return 0
  fi
  rm -f "$1"
  remove_transaction_backup "$1"
}

if [ -e "$BIN_DIR/notesctl" ] && [ ! -d "$BIN_DIR/notesctl" ] && ! is_our_launcher; then
  printf 'Left in place: %s is not NotesCTL'"'"'s command.\n' "$BIN_DIR/notesctl"
else
  remove_file "$BIN_DIR/notesctl"
fi
# The private folder holds these files. Before 1.2.0 they were among the commands.
for private_file in \
  notesctl-bridge \
  notesctl-private \
  notesctl-pasteboard \
  notesctl-transcribe \
  notesctl-pencilkit \
  notesctl-paper \
  notesctl-paperkit-decode \
  notesctl-paperkit-create \
  .notesctl-url-handler-app \
  .notesctl-link-service-app \
  .notesctl-url-handler-signing-identity \
  .notesctl-link-setup-app \
  .notesctl-runtime-paths.json \
  .notesctl-build-report.json
do
  remove_file "$LIB_DIR/$private_file"
  remove_file "$BIN_DIR/$private_file"
done
remove_file "$LIB_DIR/NotesCTL Editor"
remove_file "$LIB_DIR/NotesCTL Setup"
for old_file in notesctl-permissions notesctl-editor notesctl-link-setup notesctl-resolver notesctl-read-broker .notesctl-lib-dir
do
  remove_file "$BIN_DIR/$old_file"
done
rm -f "$READ_BROKER_AGENT" "$READ_BROKER_SOCKET"
remove_transaction_backup "$READ_BROKER_AGENT"
rm -f "$RESOLVER_AGENT" "$RESILIENT_CONFIG" "$RESOLVER_ACTIVE"
remove_transaction_backup "$RESOLVER_AGENT"
rm -f "$EDITOR_AGENT" "$EDITOR_ACTIVE" "$EDITOR_TOKEN" "$PREFERENCES_FILE"
rm -f "$MCP_HTTP_AGENT" "$MCP_HTTP_CONFIG" "$MCP_HTTP_LOG"
# operations.json holds the results of recent changes, which include note text.
rm -f "$WORKSPACE_STATE/settings.json" "$WORKSPACE_STATE/operations.json" "$WORKSPACE_STATE/state.lock"
remove_transaction_backup "$EDITOR_AGENT"
rm -f "$URL_HANDLER_AGENT"
remove_transaction_backup "$URL_HANDLER_AGENT"
LSREGISTER=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
if [ "${NOTESCTL_SKIP_LAUNCHSERVICES:-0}" != "1" ] && [ -x "$LSREGISTER" ] && [ -d "$LINK_SERVICE_APP" ]; then
  "$LSREGISTER" -u "$LINK_SERVICE_APP" >/dev/null 2>&1 || true
fi
rm -rf "$CAPABILITY_HOST_APP"
remove_transaction_backup "$CAPABILITY_HOST_APP"
rm -rf "$LEGACY_HOST_APP"
remove_transaction_backup "$LEGACY_HOST_APP"
rm -rf "$LINK_SERVICE_APP"
remove_transaction_backup "$LINK_SERVICE_APP"
rm -rf "$LINK_SETUP_APP"
remove_transaction_backup "$LINK_SETUP_APP"

# install.sh --add-to-path appended the marker comment and one PATH line.
# Remove exactly that pair, and only when the line names this installation.
# Other tools share the folder and rely on the same line, so it stays while
# anything is left there. Check only now: NotesCTL's own files are gone, and the
# commands its aliases replaced are back.
if [ "$PREFIX" = "$HOME" ] && [ "$BIN_DIR" = "$HOME/.local/bin" ]; then
  PATH_ENTRY='$HOME/.local/bin'
else
  PATH_ENTRY=$BIN_DIR
fi
# -H looks inside a folder that is itself a link, such as one into dotfiles.
OTHER_COMMANDS=$(find -H "$BIN_DIR" -mindepth 1 -maxdepth 1 ! -name .DS_Store 2>/dev/null || true)
PATH_KEPT_IN=''
keep_path_line() {
  PATH_KEPT_IN="${PATH_KEPT_IN:+$PATH_KEPT_IN and }$1"
}
remove_path_block() {
  profile=$1
  path_line=$2
  { [ -f "$profile" ] && [ ! -L "$profile" ] && grep -qxF "$PATH_MARKER" "$profile"; } || return 0
  profile_copy=$(mktemp "$profile.notesctl.XXXXXX")
  awk -v marker="$PATH_MARKER" -v expected="$path_line" '
    held { held = 0; if ($0 == expected) next; print marker }
    $0 == marker { held = 1; next }
    { print }
    END { if (held) print marker }
  ' "$profile" > "$profile_copy"
  if [ -z "$OTHER_COMMANDS" ]; then
    # Rewrite in place so the profile keeps its owner, mode, and links.
    cat "$profile_copy" > "$profile"
  elif ! cmp -s "$profile_copy" "$profile"; then
    keep_path_line "$profile"
  fi
  rm -f "$profile_copy"
}
# All of them: the login shell and ZDOTDIR can change after an install.
if [ -n "${ZDOTDIR:-}" ] && ! [ "$ZDOTDIR" -ef "$HOME" ]; then
  remove_path_block "$ZDOTDIR/.zprofile" "export PATH=\"$PATH_ENTRY:\$PATH\""
fi
for profile_name in .zprofile .bash_profile .bash_login .profile; do
  remove_path_block "$HOME/$profile_name" "export PATH=\"$PATH_ENTRY:\$PATH\""
done
FISH_PATH_FILE="$HOME/.config/fish/conf.d/notesctl.fish"
if [ -f "$FISH_PATH_FILE" ] && [ ! -L "$FISH_PATH_FILE" ] && \
    [ "$(cat "$FISH_PATH_FILE")" = "$(printf '%s\nfish_add_path --global "%s"' "$PATH_MARKER" "$PATH_ENTRY")" ]; then
  if [ -z "$OTHER_COMMANDS" ]; then
    rm -f "$FISH_PATH_FILE"
  else
    keep_path_line "$FISH_PATH_FILE"
  fi
fi

# This may be the published copy of this script; sh keeps reading it after
# the path is removed.
for library_dir in "$LIB_DIR" "$OLD_LIB_DIR"
do
  # The package goes last: it is what says that the rest is ours.
  for library_item in runtime uninstall.sh libnotesctl-paperkit-create.dylib notesctl
  do
    rm -rf "$library_dir/$library_item"
    remove_transaction_backup "$library_dir/$library_item"
  done
  rmdir "$library_dir/alias-backups" 2>/dev/null || true
  [ ! -d "$library_dir" ] || rm -f "$library_dir/.DS_Store" 2>/dev/null || true
  if [ -d "$library_dir" ] && ! rmdir "$library_dir" 2>/dev/null; then
    printf 'Left %s in place, because it has files NotesCTL did not put there.\n' "$library_dir"
  fi
done
printf 'Removed notesctl files from %s, %s, %s, and %s\n' "$BIN_DIR" "$SHOWN_LIB_DIR" "$APP_DIR" "$LAUNCH_AGENT_DIR"
printf 'Removed preferences, the editor token, and resilient-link configuration; preserved saved Markdown templates, saved searches, and the paragraph-link registry.\n'
if [ -n "$PATH_KEPT_IN" ]; then
  printf 'Kept %s on your PATH (the line in %s), because other commands are still in that folder.\n' "$BIN_DIR" "$PATH_KEPT_IN"
fi

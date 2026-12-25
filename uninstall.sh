#!/bin/sh
# Remove NotesCTL from this account. install.sh publishes a copy at
# ~/.local/share/notesctl/uninstall.sh. Saved templates, the paragraph-link
# registry, and the local signing certificate in
# ~/Library/Application Support/NotesCTL Signing stay: a later build needs
# that certificate to keep macOS permissions.
set -eu

PREFIX="${PREFIX:-$HOME}"
BIN_DIR="${NOTESCTL_BIN_DIR:-$PREFIX/.local/bin}"
LIB_DIR="${NOTESCTL_LIB_DIR:-$PREFIX/.local/share/notesctl}"
CLI_ALIASES="notectl notes applenotes nctl"
ALIAS_BACKUP_DIR="$LIB_DIR/alias-backups"
APP_DIR="${NOTESCTL_APP_DIR:-$PREFIX/Applications}"
CAPABILITY_HOST_APP="$APP_DIR/NotesCTL Capability Host.app"
# The Capability Host folder before 1.0.
LEGACY_HOST_APP="$APP_DIR/NotesCTL URL Handler.app"
LINK_SERVICE_APP="$APP_DIR/NotesCTL Link Service.app"
LINK_SETUP_APP="$APP_DIR/NotesCTL Resilient Links.app"
LAUNCH_AGENT_DIR="${NOTESCTL_LAUNCH_AGENT_DIR:-$PREFIX/Library/LaunchAgents}"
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
if grep -q '"tailscale"' "$MCP_HTTP_CONFIG" 2>/dev/null && "$BIN_DIR/notesctl" --version >/dev/null 2>&1; then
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
{ [ ! -f "$BIN_DIR/notesctl" ] || [ ! -x "$BIN_DIR/notesctl" ]; } || LAUNCHER_PRESENT=1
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
  plugin_python="$LIB_DIR/runtime/bin/python3"
  [ -x "$plugin_python" ] || plugin_python=$(command -v python3 || true)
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
  UNINSTALL_PYTHON="$LIB_DIR/runtime/bin/python3"
  [ -x "$UNINSTALL_PYTHON" ] || UNINSTALL_PYTHON=$(command -v python3 || true)
  if [ -n "$UNINSTALL_PYTHON" ] && [ -f "$LIB_DIR/notesctl/services.py" ]; then
    NOTESCTL_PREFERENCES="$PREFERENCES_FILE" "$UNINSTALL_PYTHON" -I -S -c '
import sys
sys.path.insert(0, sys.argv[1])
from notesctl.services import withdraw_owned_routes
withdraw_owned_routes(resolver=sys.argv[2] == "1", editor=sys.argv[3] == "1")
' "$LIB_DIR" "$(owns_job "$RESOLVER_AGENT_LABEL")" "$(owns_job "$EDITOR_AGENT_LABEL")" >/dev/null 2>&1 || true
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
  backup_path="$ALIAS_BACKUP_DIR/$cli_alias"
  if is_notesctl_alias "$alias_path"; then
    rm -f "$alias_path"
  fi
  if ! { [ -e "$alias_path" ] || [ -L "$alias_path" ]; } && \
     { [ -e "$backup_path" ] || [ -L "$backup_path" ]; }; then
    mv "$backup_path" "$alias_path"
  fi
done
rmdir "$ALIAS_BACKUP_DIR" 2>/dev/null || true

for executable in \
  notesctl \
  notesctl-bridge \
  notesctl-private \
  notesctl-permissions \
  notesctl-pasteboard \
  notesctl-link-setup \
  notesctl-resolver \
  notesctl-read-broker \
  notesctl-editor \
  notesctl-transcribe \
  notesctl-pencilkit \
  notesctl-paper \
  notesctl-paperkit-decode \
  notesctl-paperkit-create
do
  if [ -d "$BIN_DIR/$executable" ] && [ ! -L "$BIN_DIR/$executable" ]; then
    printf 'Left in place: %s is a folder, not a NotesCTL command.\n' "$BIN_DIR/$executable"
    continue
  fi
  rm -f "$BIN_DIR/$executable"
  remove_transaction_backup "$BIN_DIR/$executable"
done
rm -f "$BIN_DIR/.notesctl-lib-dir"
remove_transaction_backup "$BIN_DIR/.notesctl-lib-dir"
rm -f "$BIN_DIR/.notesctl-url-handler-app"
remove_transaction_backup "$BIN_DIR/.notesctl-url-handler-app"
rm -f "$BIN_DIR/.notesctl-link-service-app"
remove_transaction_backup "$BIN_DIR/.notesctl-link-service-app"
rm -f "$BIN_DIR/.notesctl-url-handler-signing-identity"
remove_transaction_backup "$BIN_DIR/.notesctl-url-handler-signing-identity"
rm -f "$BIN_DIR/.notesctl-link-setup-app"
remove_transaction_backup "$BIN_DIR/.notesctl-link-setup-app"
rm -f "$BIN_DIR/.notesctl-runtime-paths.json"
remove_transaction_backup "$BIN_DIR/.notesctl-runtime-paths.json"
rm -f "$BIN_DIR/.notesctl-build-report.json"
remove_transaction_backup "$BIN_DIR/.notesctl-build-report.json"
rm -rf "$LIB_DIR/notesctl"
remove_transaction_backup "$LIB_DIR/notesctl"
# Migration cleanup for NotesCTL versions that installed the retired unsafe
# experimental PaperKit authoring dylib. Current releases never install it.
rm -f "$LIB_DIR/libnotesctl-paperkit-create.dylib"
remove_transaction_backup "$LIB_DIR/libnotesctl-paperkit-create.dylib"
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
rm -rf "$LIB_DIR/runtime"
remove_transaction_backup "$LIB_DIR/runtime"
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
rm -f "$LIB_DIR/uninstall.sh"
remove_transaction_backup "$LIB_DIR/uninstall.sh"
printf 'Removed notesctl files from %s, %s, %s, and %s\n' "$BIN_DIR" "$LIB_DIR" "$APP_DIR" "$LAUNCH_AGENT_DIR"
printf 'Removed preferences, the editor token, and resilient-link configuration; preserved saved Markdown templates, saved searches, and the paragraph-link registry.\n'
if [ -n "$PATH_KEPT_IN" ]; then
  printf 'Kept %s on your PATH (the line in %s), because other commands are still in that folder.\n' "$BIN_DIR" "$PATH_KEPT_IN"
fi

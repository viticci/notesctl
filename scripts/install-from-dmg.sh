#!/bin/bash
# Terminal setup launched only after the signed app verifies its whole bundle.
set -euo pipefail
[[ $# == 1 ]] || { echo "Open Install NotesCTL from its disk image." >&2; exit 2; }
APP="$1"
INSTALL="$APP/Contents/Resources/Payload/install.sh"
LOG="$HOME/Library/Logs/NotesCTL/installer.log"
mkdir -p "$(dirname "$LOG")"
printf '\nInstall NotesCTL\n\nThe command and its background services install in your home folder.\n'
printf 'Setup will then help you grant permissions and connect your AI apps.\n\n'
ARGS=(--prebuilt "$APP")
# An upgrade keeps the folder an earlier install chose for the command.
BIN_DIR="$(/bin/sh "$INSTALL" --print-bin-dir)"
# Nothing to ask when this Terminal already finds the command, or its folder.
if [[ ":$PATH:" != *":$BIN_DIR:"* && ! "$(command -v notesctl || true)" -ef "$BIN_DIR/notesctl" ]]; then
    read -r -p "Add notesctl to Terminal's PATH? [Y/n] " answer || exit 1
    case "$answer" in n|N|no|No) ;; *) ARGS+=(--add-to-path) ;; esac
fi

install_payload() {
    /bin/sh "$INSTALL" "${ARGS[@]}" 2>&1 | /usr/bin/tee -a "$LOG"
    return "${PIPESTATUS[0]}"
}

status=0
install_payload || status=$?
if [[ $status == 3 ]]; then
    printf '\nThis build uses a different signing identity. macOS may require you to grant NotesCTL permissions again.\n'
    read -r -p "Install it and renew permissions? [y/N] " answer || answer=n
    case "$answer" in
        y|Y|yes|Yes)
            ARGS+=(--migrate-signing)
            status=0
            install_payload || status=$?
            ;;
        *) echo "Installation canceled. The existing version is unchanged." ;;
    esac
fi
if [[ $status == 0 ]]; then
    echo "NotesCTL is installed. Opening setup…"
    "$BIN_DIR/notesctl" onboard || status=$?
else
    printf '\nInstallation stopped (exit %s). Log: %s\n' "$status" "$LOG"
fi
read -r -p "Press Return to close this window." || true
exit "$status"

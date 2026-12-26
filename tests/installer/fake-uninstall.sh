#!/bin/sh
# The uninstaller fake-payload.sh installs: removes only the fake install in a temporary HOME.
set -eu
case "$HOME" in
  /tmp/*|/private/tmp/*|/private/var/folders/*|"${TMPDIR:-/nonexistent}"*) ;;
  *) echo "The fake uninstaller only runs with HOME set to a temporary folder." >&2; exit 1 ;;
esac
sleep 1
rm -rf "$HOME/.local/bin/notesctl" "$HOME/Applications/NotesCTL Capability Host.app" "$HOME/.fake-notesctl"
rm -rf "$HOME/Library/Application Support/NotesCTL/Client"
echo "Removed the fake NotesCTL from $HOME"

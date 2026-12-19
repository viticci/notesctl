#!/bin/sh
# Usage: run-fake-setup.sh /path/to/notesctl-permissions [app arguments...]
set -eu
[ $# -ge 1 ] || { echo "Usage: $0 SETUP_EXECUTABLE [app arguments...]" >&2; exit 2; }
APP=$1
shift
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export HOME=${NOTESCTL_FAKE_HOME:-$(mktemp -d /tmp/notesctl-fake-home.XXXXXX)}
/bin/sh "$HERE/fake-payload.sh"
printf 'HOME=%s\n' "$HOME"
exec "$APP" --cli "$HOME/.local/bin/notesctl" --host "$HOME/Applications/NotesCTL Capability Host.app" --ai-apps "$@"

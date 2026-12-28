#!/bin/bash
# Download the latest NotesCTL release and install it. install.sh runs this when
# it gets neither --from-source nor --prebuilt, and passes its options on.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
URL="https://github.com/viticci/notesctl/releases/latest/download/NotesCTL-arm64.dmg"
PUBLISHER='anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate leaf[subject.OU] = "4W35M4UN6R"'

fail() {
    [[ "${NOTESCTL_PROGRESS:-0}" != 1 ]] || printf '@@notesctl error %s %s\n' "$1" "$2"
    printf 'ERROR: %s\n' "$2" >&2
    exit 1
}

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/notesctl-download.XXXXXX")"
MOUNT="$STAGE/mounted"
mkdir "$MOUNT"
cleanup() {
    trap '' HUP INT TERM # a second Control-C must not stop the cleanup
    /usr/bin/hdiutil detach "$MOUNT" -quiet >/dev/null 2>&1 || true
    rm -rf -- "$STAGE" 2>/dev/null || true
}
trap 'status=$?; cleanup; exit "$status"' EXIT
# With a trap, bash waits for the installer before it cleans up. The installer
# runs from the mounted image, and rolls back from there when it is stopped.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

echo "Downloading the latest NotesCTL release..."
/usr/bin/curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --tlsv1.2 "$URL" -o "$STAGE/NotesCTL.dmg" || \
    fail download_failed "The download failed, so nothing was installed. Check your internet connection, or build this checkout with ./install.sh --from-source."
# The image is signed with the same Developer ID as the app inside. Check that
# before macOS reads the image; install.sh then checks the app itself.
/usr/bin/codesign --verify --strict -R "=$PUBLISHER" "$STAGE/NotesCTL.dmg" || \
    fail download_signature "The download is not signed by NotesCTL's publisher, so nothing was installed."
/usr/bin/hdiutil attach "$STAGE/NotesCTL.dmg" -readonly -nobrowse -mountpoint "$MOUNT" -quiet || \
    fail download_unreadable "macOS could not open the downloaded disk image, so nothing was installed."

status=0
/bin/sh "$ROOT/install.sh" --prebuilt "$MOUNT/Install NotesCTL.app" "$@" || status=$?
if [[ $status == 3 ]]; then
    echo "If you built the installed NotesCTL yourself and want to keep building it, run ./install.sh --from-source instead." >&2
fi
exit "$status"

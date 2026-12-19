#!/bin/sh
# Build "Install NotesCTL.app", the app a person opens from the release disk image.
#
# Usage: scripts/build_installer_app.sh OUTDIR [--payload DIR]
#
# Compiles the small Terminal launcher, adds notesctl-installer-Info.plist and the icon from
# assets/NotesCTL.icon, copies DIR to Contents/Resources/Payload when given
# (DIR must hold install.sh at its root and be signed already), and signs the
# app with the hardened runtime: with NOTESCTL_CODESIGN_IDENTITY when set,
# ad hoc otherwise. Prints the app's path.
set -eu

usage() {
  printf 'Usage: %s OUTDIR [--payload DIR]\n' "$0" >&2
  exit 2
}

[ $# -ge 1 ] || usage
OUT_DIR=$1
shift
PAYLOAD=""
while [ $# -gt 0 ]; do
  case "$1" in
    --payload)
      [ $# -ge 2 ] || usage
      PAYLOAD=$2
      shift 2
      ;;
    *) usage ;;
  esac
done

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
APP="$OUT_DIR/Install NotesCTL.app"
NATIVE_ARCH=$(uname -m)
COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/notesctl-installer.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

if [ -n "$PAYLOAD" ] && [ ! -f "$PAYLOAD/install.sh" ]; then
  printf 'ERROR: %s has no install.sh at its root.\n' "$PAYLOAD" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

swiftc -target "$COMMON_MACOS_TARGET" -O \
  -framework AppKit \
  -o "$APP/Contents/MacOS/Install NotesCTL" "$ROOT/notesctl-installer.swift"
cp "$ROOT/notesctl-installer-Info.plist" "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"
cp "$ROOT/scripts/install-from-dmg.sh" "$APP/Contents/Resources/install-from-dmg.sh"
xcrun actool "$ROOT/assets/NotesCTL.icon" \
  --compile "$APP/Contents/Resources" \
  --platform macosx --minimum-deployment-target 26.0 \
  --app-icon NotesCTL \
  --output-partial-info-plist "$WORK/icon.plist" >/dev/null

if [ -n "$PAYLOAD" ]; then
  ditto "$PAYLOAD" "$APP/Contents/Resources/Payload"
fi

IDENTITY=${NOTESCTL_CODESIGN_IDENTITY:--}
if [ "$IDENTITY" = "-" ]; then
  codesign --force --options runtime --sign - "$APP"
else
  codesign --force --options runtime --timestamp --sign "$IDENTITY" "$APP"
fi
codesign --verify --strict "$APP"
printf '%s\n' "$APP"

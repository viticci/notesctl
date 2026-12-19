#!/bin/bash
# Notarize a built "Install NotesCTL.app" and produce the verified downloadable
# disk image. Mirrors RemCTL's scripts/notarize_distribution.sh.
#
#   scripts/notarize_distribution.sh BUILD_DIRECTORY KEYCHAIN_PROFILE|--asc
#
# BUILD_DIRECTORY is the output of scripts/build_distribution.py. --asc uses
# the asc CLI's existing authentication; any other value names a notarytool
# keychain profile. Writes NotesCTL-<arch>.dmg and its .sha256 beside the app.
set -euo pipefail
if [[ $# != 2 ]]; then
    echo "Usage: scripts/notarize_distribution.sh BUILD_DIRECTORY KEYCHAIN_PROFILE|--asc" >&2
    exit 2
fi
BUILD="$(cd "$1" && pwd -P)"
PROFILE="$2"
INSTALLER="$BUILD/Install NotesCTL.app"
PUBLISHER='anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate leaf[subject.OU] = "4W35M4UN6R"'
/usr/bin/codesign --verify --deep --strict -R "=identifier \"net.macstories.notesctl.installer\" and $PUBLISHER" "$INSTALLER"
[[ "$(/usr/bin/codesign -dvvv "$INSTALLER" 2>&1)" == *"flags=0x10000(runtime)"* ]] || { echo "Hardened runtime is required." >&2; exit 1; }
# Sign the disk image with the same certificate as its app. Notarization alone
# does not give an unsigned DMG a Gatekeeper-verifiable publisher signature.
CERTIFICATES="$(mktemp -d "$BUILD/notarization-certificates.XXXXXX")"
/usr/bin/codesign --display --extract-certificates="$CERTIFICATES/certificate-" "$INSTALLER"
IDENTITY="$(/usr/bin/shasum -a 1 "$CERTIFICATES/certificate-0" | /usr/bin/awk '{print $1}')"
rm -rf "$CERTIFICATES"
ARCH="$(/usr/bin/plutil -extract architecture raw -o - "$INSTALLER/Contents/Resources/Payload/distribution.json")"
case "$ARCH" in arm64|x86_64) ;; *) echo "Invalid release architecture" >&2; exit 1 ;; esac
DMG="$BUILD/NotesCTL-$ARCH.dmg"
[[ ! -e "$DMG" ]] || { echo "Output already exists: $DMG" >&2; exit 1; }

# Reads a field from a notary JSON result: asc wraps it as data.attributes,
# notarytool prints it at the top level.
result_field() {
    /usr/bin/plutil -extract "data.attributes.$2" raw -o - "$1" 2>/dev/null ||
        /usr/bin/plutil -extract "data.$2" raw -o - "$1" 2>/dev/null ||
        /usr/bin/plutil -extract "$2" raw -o - "$1" 2>/dev/null || true
}
submit() {
    local archive="$1" label="$2" result="$BUILD/notarization-$2.json" status id
    if [[ "$PROFILE" == "--asc" ]]; then
        asc notarization submit --file "$archive" --wait --output json > "$result" || true
    else
        /usr/bin/xcrun notarytool submit "$archive" --keychain-profile "$PROFILE" --wait --output-format json > "$result" || true
    fi
    status="$(result_field "$result" status)"
    id="$(/usr/bin/plutil -extract data.id raw -o - "$result" 2>/dev/null || result_field "$result" id)"
    echo "Notarization $label submission ${id:-unknown}: ${status:-Unknown}"
    if [[ "$status" != "Accepted" ]]; then
        if [[ -n "$id" ]]; then
            if [[ "$PROFILE" == "--asc" ]]; then
                asc notarization log --id "$id" > "$BUILD/notarization-$label-log.json" || true
            else
                /usr/bin/xcrun notarytool log "$id" --keychain-profile "$PROFILE" > "$BUILD/notarization-$label-log.json" || true
            fi
        fi
        echo "Notarization was not accepted (${status:-Unknown}); inspect $result and its log." >&2
        return 1
    fi
}

# Notarize and staple the installer first, so its ticket is inside the image.
/usr/bin/ditto -c -k --keepParent "$INSTALLER" "$BUILD/notarization.zip"
submit "$BUILD/notarization.zip" app
/usr/bin/xcrun stapler staple "$INSTALLER"
/usr/bin/xcrun stapler validate "$INSTALLER"

# The disk image holds only the installer; it copies everything else.
IMAGE_ROOT="$(mktemp -d "$BUILD/dmg-payload.XXXXXX")"
/usr/bin/ditto "$INSTALLER" "$IMAGE_ROOT/Install NotesCTL.app"
/usr/bin/hdiutil create -volname NotesCTL -srcfolder "$IMAGE_ROOT" -format UDZO "$DMG"
rm -rf "$IMAGE_ROOT"
/usr/bin/codesign --sign "$IDENTITY" --timestamp "$DMG"
/usr/bin/codesign --verify --strict -R "=$PUBLISHER" "$DMG"
submit "$DMG" dmg
/usr/bin/xcrun stapler staple "$DMG"
/usr/bin/xcrun stapler validate "$DMG"
/usr/sbin/spctl --assess --type execute "$INSTALLER"
/usr/sbin/spctl --assess --type open --context context:primary-signature "$DMG"
(cd "$BUILD" && /usr/bin/shasum -a 256 "$(basename "$DMG")" > "$(basename "$DMG").sha256")
echo "Notarized release ready: $DMG"

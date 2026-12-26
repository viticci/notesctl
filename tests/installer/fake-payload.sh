#!/bin/sh
# Prepare an isolated home for the native setup UI, never the real installation.
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bundle=${1:-}
case "$HOME" in
  /tmp/*|/private/tmp/*|/private/var/folders/*) ;;
  *) echo "The fake setup requires a temporary HOME." >&2; exit 1 ;;
esac
mkdir -p "$HOME/.local/bin" "$HOME/Library/Application Support/NotesCTL/Client" "$HOME/.fake-notesctl"
cp "$HERE/fake-notesctl.sh" "$HOME/.local/bin/notesctl"
chmod 755 "$HOME/.local/bin/notesctl"
cp "$HERE/fake-uninstall.sh" "$HOME/Library/Application Support/NotesCTL/Client/uninstall.sh"
host="$HOME/Applications/NotesCTL Capability Host.app"
mkdir -p "$host/Contents/MacOS" "$host/Contents/Resources/.agents/plugins"
cat > "$host/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleIdentifier</key>
	<string>net.macstories.notesctl.url-handler</string>
	<key>CFBundleName</key>
	<string>NotesCTL Capability Host</string>
	<key>CFBundleExecutable</key>
	<string>NotesCTL Capability Host</string>
	<key>CFBundleIconFile</key>
	<string>NotesCTL</string>
	<key>CFBundleIconName</key>
	<string>NotesCTL</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
</dict>
</plist>
PLIST
printf '#!/bin/sh\nexit 0\n' > "$host/Contents/MacOS/NotesCTL Capability Host"
chmod 755 "$host/Contents/MacOS/NotesCTL Capability Host"
for icon in NotesCTL.icns Assets.car; do
  if [ -n "$bundle" ] && [ -f "$bundle/Contents/Resources/$icon" ]; then
    cp "$bundle/Contents/Resources/$icon" "$host/Contents/Resources/"
  fi
done
printf '{"name":"notesctl-local","plugins":[]}\n' > "$host/Contents/Resources/.agents/plugins/marketplace.json"

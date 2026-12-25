// The disk image's signed entry point opens the verified installer in Terminal,
// following RemCTL's installer. Permissions and AI apps use notesctl onboard.
import AppKit
import Foundation

let requirement = #"=identifier "net.macstories.notesctl.installer" and anchor apple generic and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate leaf[subject.OU] = "4W35M4UN6R""#

func quoted(_ value: String) -> String {
    "'" + value.replacingOccurrences(of: "'", with: #"'\''"#) + "'"
}

func stop(_ message: String) -> Never {
    NSApp.activate(ignoringOtherApps: true)
    let alert = NSAlert()
    alert.messageText = "NotesCTL can't be installed"
    alert.informativeText = message
    alert.runModal()
    exit(1)
}

let application = NSApplication.shared
application.setActivationPolicy(.accessory)
let bundle = Bundle.main.bundleURL
let bootstrap = bundle.appendingPathComponent("Contents/Resources/install-from-dmg.sh")
guard FileManager.default.isReadableFile(atPath: bootstrap.path) else {
    stop("This copy is incomplete. Download NotesCTL again from github.com/viticci/notesctl.")
}

// The payload is inside this app, so it remains available under App Translocation.
// Verify the complete bundle before executing any script it carries.
let launcher = FileManager.default.temporaryDirectory
    .appendingPathComponent("Install NotesCTL \(UUID().uuidString).command")
let account = NSUserName()
let script = """
#!/bin/bash
set -euo pipefail
rm -f "$0"
APP=\(quoted(bundle.path))
if ! /usr/bin/codesign --verify --deep --strict -R \(quoted(requirement)) "$APP"; then
    echo "This copy of NotesCTL could not be verified. Nothing was installed."
    read -r -p "Press Return to close." || true
    exit 1
fi
exec /usr/bin/env -i HOME=\(quoted(NSHomeDirectory())) USER=\(quoted(account)) LOGNAME=\(quoted(account)) \\
    TMPDIR=\(quoted(NSTemporaryDirectory())) LANG=en_US.UTF-8 PATH=/usr/bin:/bin:/usr/sbin:/sbin \\
    ${ZDOTDIR:+"ZDOTDIR=$ZDOTDIR"} \\
    /bin/bash "$APP/Contents/Resources/install-from-dmg.sh" "$APP"

"""
do {
    try script.write(to: launcher, atomically: true, encoding: .utf8)
    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: launcher.path)
} catch {
    stop("Could not prepare the installer: \(error.localizedDescription)")
}

guard let terminal = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.apple.Terminal") else {
    stop("Terminal isn't available on this Mac.")
}
NSWorkspace.shared.open([launcher], withApplicationAt: terminal, configuration: NSWorkspace.OpenConfiguration()) { _, error in
    DispatchQueue.main.async {
        if let error { stop("Could not open Terminal: \(error.localizedDescription)") }
        exit(0)
    }
}
application.run()

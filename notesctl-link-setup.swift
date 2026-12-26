import AppKit
import Foundation

private enum Palette {
    static let yellow = NSColor(calibratedRed: 0.98, green: 0.70, blue: 0.03, alpha: 1)
    static let warm = NSColor(calibratedRed: 1.0, green: 0.84, blue: 0.26, alpha: 1)
    static let ink = NSColor(calibratedRed: 0.20, green: 0.13, blue: 0.02, alpha: 1)
}

private struct Options {
    var cliPath: String?
    var printArgs = false
}

private func resourceText(_ name: String) -> String? {
    guard let url = Bundle.main.url(forResource: name, withExtension: nil),
          let value = try? String(contentsOf: url, encoding: .utf8)
    else { return nil }
    let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

private func safeEnvironment() -> [String: String] {
    let inherited = ProcessInfo.processInfo.environment
    var environment = [
        "HOME": FileManager.default.homeDirectoryForCurrentUser.path,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    ]
    for key in ["LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME"] {
        if let value = inherited[key] { environment[key] = value }
    }
    return environment
}

private func parseOptions() -> Options {
    var options = Options()
    let args = Array(CommandLine.arguments.dropFirst())
    var index = 0
    while index < args.count {
        switch args[index] {
        case "--cli" where index + 1 < args.count:
            options.cliPath = args[index + 1]
            index += 2
        case "--print-args":
            options.printArgs = true
            index += 1
        default:
            index += 1
        }
    }
    return options
}

private func textLabel(
    _ value: String,
    size: CGFloat,
    weight: NSFont.Weight = .regular,
    color: NSColor = .labelColor,
    lines: Int = 0
) -> NSTextField {
    let field = NSTextField(labelWithString: value)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.maximumNumberOfLines = lines
    field.lineBreakMode = .byWordWrapping
    field.translatesAutoresizingMaskIntoConstraints = false
    return field
}

private final class GradientHeader: NSView {
    private let gradient = CAGradientLayer()

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = 22
        layer?.masksToBounds = true
        gradient.colors = [
            NSColor(calibratedRed: 1.0, green: 0.91, blue: 0.46, alpha: 1).cgColor,
            Palette.yellow.cgColor,
        ]
        gradient.startPoint = CGPoint(x: 0.1, y: 1)
        gradient.endPoint = CGPoint(x: 0.9, y: 0)
        layer?.addSublayer(gradient)
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }
    override func layout() { super.layout(); gradient.frame = bounds }
}

private final class CardView: NSView {
    init(accent: NSColor? = nil) {
        super.init(frame: .zero)
        translatesAutoresizingMaskIntoConstraints = false
        wantsLayer = true
        layer?.cornerRadius = 15
        layer?.borderWidth = accent == nil ? 1 : 1.5
        layer?.borderColor = (accent ?? .separatorColor).withAlphaComponent(0.55).cgColor
        layer?.backgroundColor = NSColor.controlBackgroundColor.withAlphaComponent(0.82).cgColor
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }
}

private final class SetupButton: NSButton {
    private let handler: () -> Void
    init(_ title: String, primary: Bool = false, handler: @escaping () -> Void) {
        self.handler = handler
        super.init(frame: .zero)
        self.title = title
        bezelStyle = .rounded
        target = self
        action = #selector(trigger)
        if primary {
            bezelColor = Palette.yellow
            contentTintColor = Palette.ink
            font = .systemFont(ofSize: 13, weight: .semibold)
        }
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }
    @objc private func trigger() { handler() }
}

private final class AppDelegate: NSObject, NSApplicationDelegate {
    private let options: Options
    private var window: NSWindow?
    private var actionButton: SetupButton!
    private var checkButton: SetupButton!
    private var cancelButton: SetupButton!
    private let tailscaleStatus = textLabel("Checking…", size: 13, weight: .semibold)
    private let notesAccessStatus = textLabel("Checking…", size: 13, weight: .semibold)
    private let resolverStatus = textLabel("Not configured", size: 13, weight: .semibold)
    private let detailStatus = textLabel("Checking this Mac and its Tailscale connection.", size: 12, color: .secondaryLabelColor, lines: 3)
    private let endpointField = textLabel("", size: 11, weight: .medium, color: .secondaryLabelColor, lines: 2)
    private var latestStatus: [String: Any] = [:]
    private(set) var exitCode: Int32 = 2

    init(options: Options) { self.options = options }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        buildWindow()
        refresh()
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    // -terminate: exits with status 0 itself and never returns to app.run(),
    // so the exit(delegate.exitCode) after it never ran and "Not Now" looked
    // like a completed setup. Report the outcome here instead.
    func applicationWillTerminate(_ notification: Notification) { exit(exitCode) }

    private func symbol(_ name: String, size: CGFloat, color: NSColor) -> NSImageView {
        let image = NSImage(systemSymbolName: name, accessibilityDescription: nil) ?? NSImage(size: .zero)
        let view = NSImageView(image: image)
        view.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: size, weight: .medium)
        view.contentTintColor = color
        view.translatesAutoresizingMaskIntoConstraints = false
        return view
    }

    private func comparisonCard(
        symbolName: String,
        title: String,
        badge: String,
        body: String,
        accent: NSColor? = nil
    ) -> NSView {
        let card = CardView(accent: accent)
        let icon = symbol(symbolName, size: 24, color: accent ?? .secondaryLabelColor)
        let titleField = textLabel(title, size: 15, weight: .semibold)
        let badgeField = textLabel(badge, size: 11, weight: .semibold, color: accent ?? .secondaryLabelColor)
        let bodyField = textLabel(body, size: 12, color: .secondaryLabelColor, lines: 4)
        let head = NSStackView(views: [titleField, badgeField])
        head.orientation = .vertical
        head.alignment = .leading
        head.spacing = 2
        let row = NSStackView(views: [icon, head])
        row.orientation = .horizontal
        row.alignment = .centerY
        row.spacing = 11
        let stack = NSStackView(views: [row, bodyField])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 16),
            stack.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -16),
            stack.topAnchor.constraint(equalTo: card.topAnchor, constant: 16),
            stack.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: -16),
            icon.widthAnchor.constraint(equalToConstant: 30), icon.heightAnchor.constraint(equalToConstant: 30),
            card.heightAnchor.constraint(greaterThanOrEqualToConstant: 142),
        ])
        return card
    }

    private func statusRow(symbolName: String, title: String, subtitle: String, status: NSTextField) -> NSView {
        let card = CardView()
        let icon = symbol(symbolName, size: 18, color: Palette.yellow)
        let titleField = textLabel(title, size: 13, weight: .semibold)
        let subtitleField = textLabel(subtitle, size: 11, color: .secondaryLabelColor, lines: 2)
        let textStack = NSStackView(views: [titleField, subtitleField])
        textStack.orientation = .vertical; textStack.alignment = .leading; textStack.spacing = 2
        status.alignment = .right
        let stack = NSStackView(views: [icon, textStack, status])
        stack.orientation = .horizontal; stack.alignment = .centerY; stack.spacing = 11
        stack.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14),
            stack.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14),
            stack.topAnchor.constraint(equalTo: card.topAnchor, constant: 12),
            stack.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: -12),
            icon.widthAnchor.constraint(equalToConstant: 26), icon.heightAnchor.constraint(equalToConstant: 26),
            card.heightAnchor.constraint(greaterThanOrEqualToConstant: 70),
        ])
        return card
    }

    private func buildWindow() {
        let root = NSView(); root.translatesAutoresizingMaskIntoConstraints = false
        let header = GradientHeader(); header.translatesAutoresizingMaskIntoConstraints = false
        let headerIcon = symbol("link.badge.plus", size: 42, color: Palette.ink)
        let title = textLabel("Resilient Paragraph Links", size: 27, weight: .bold, color: Palette.ink)
        title.alignment = .center
        let subtitle = textLabel(
            "Open the same paragraph from iPhone, iPad, or Mac—even after the note changes.",
            size: 14, color: Palette.ink.withAlphaComponent(0.78), lines: 2
        )
        subtitle.alignment = .center
        let headerStack = NSStackView(views: [headerIcon, title, subtitle])
        headerStack.orientation = .vertical; headerStack.alignment = .centerX; headerStack.spacing = 8
        headerStack.translatesAutoresizingMaskIntoConstraints = false
        header.addSubview(headerStack)
        NSLayoutConstraint.activate([
            headerStack.centerXAnchor.constraint(equalTo: header.centerXAnchor),
            headerStack.centerYAnchor.constraint(equalTo: header.centerYAnchor),
            headerStack.leadingAnchor.constraint(greaterThanOrEqualTo: header.leadingAnchor, constant: 30),
            headerStack.trailingAnchor.constraint(lessThanOrEqualTo: header.trailingAnchor, constant: -30),
            headerIcon.widthAnchor.constraint(equalToConstant: 58), headerIcon.heightAnchor.constraint(equalToConstant: 58),
            header.heightAnchor.constraint(equalToConstant: 206),
        ])

        let apple = comparisonCard(
            symbolName: "note.text", title: "Apple Notes Link", badge: "NO SETUP",
            body: "Works on every Apple device immediately. It points directly to today’s paragraph ID and may stop working if Notes rewrites that paragraph."
        )
        let resilient = comparisonCard(
            symbolName: "arrow.triangle.2.circlepath", title: "Resilient Link", badge: "YOU CHOSE THIS",
            body: "Uses your Mac to find and safely repair the paragraph before opening Apple Notes. Your link stays private inside your Tailscale network.", accent: Palette.yellow
        )
        let comparison = NSStackView(views: [apple, resilient])
        comparison.orientation = .horizontal; comparison.distribution = .fillEqually; comparison.spacing = 12

        let tailscaleRow = statusRow(
            symbolName: "lock.shield", title: "1. Private device network",
            subtitle: "Tailscale connects only your approved devices.", status: tailscaleStatus
        )
        let resolverRow = statusRow(
            symbolName: "externaldrive.badge.checkmark", title: "2. Apple Notes access",
            subtitle: "The separate NotesCTL Capability Host needs Full Disk Access to heal paragraphs.", status: notesAccessStatus
        )
        let deliveryRow = statusRow(
            symbolName: "desktopcomputer", title: "3. Private link service",
            subtitle: "Runs locally on this Mac; note text is never placed in the URL.", status: resolverStatus
        )

        endpointField.isHidden = true
        detailStatus.alignment = .center
        endpointField.alignment = .center
        let detailStack = NSStackView(views: [detailStatus, endpointField])
        detailStack.orientation = .vertical; detailStack.alignment = .centerX; detailStack.spacing = 5
        detailStack.translatesAutoresizingMaskIntoConstraints = false
        let detailHolder = NSView(); detailHolder.translatesAutoresizingMaskIntoConstraints = false
        detailHolder.addSubview(detailStack)
        NSLayoutConstraint.activate([
            detailStack.centerXAnchor.constraint(equalTo: detailHolder.centerXAnchor),
            detailStack.topAnchor.constraint(equalTo: detailHolder.topAnchor),
            detailStack.bottomAnchor.constraint(equalTo: detailHolder.bottomAnchor),
            detailStack.leadingAnchor.constraint(greaterThanOrEqualTo: detailHolder.leadingAnchor, constant: 16),
            detailStack.trailingAnchor.constraint(lessThanOrEqualTo: detailHolder.trailingAnchor, constant: -16),
        ])
        actionButton = SetupButton("Enable Resilient Links", primary: true) { [weak self] in self?.primaryAction() }
        actionButton.keyEquivalent = "\r"
        checkButton = SetupButton("Check Again") { [weak self] in self?.refresh() }
        cancelButton = SetupButton("Not Now") { [weak self] in self?.finish(code: 2) }
        let buttons = NSStackView(views: [actionButton, checkButton, cancelButton])
        buttons.orientation = .horizontal; buttons.alignment = .centerY; buttons.spacing = 8
        let buttonHolder = NSView(); buttonHolder.translatesAutoresizingMaskIntoConstraints = false
        buttons.translatesAutoresizingMaskIntoConstraints = false; buttonHolder.addSubview(buttons)
        NSLayoutConstraint.activate([
            buttons.centerXAnchor.constraint(equalTo: buttonHolder.centerXAnchor),
            buttons.topAnchor.constraint(equalTo: buttonHolder.topAnchor),
            buttons.bottomAnchor.constraint(equalTo: buttonHolder.bottomAnchor),
        ])

        let privacy = textLabel(
            "Private by design · Tailscale Serve is available only to your tailnet · Your Mac must be online to heal a link",
            size: 11, color: .tertiaryLabelColor, lines: 2
        )
        privacy.alignment = .center

        let main = NSStackView(views: [header, comparison, tailscaleRow, resolverRow, deliveryRow, detailHolder, buttonHolder, privacy])
        main.orientation = .vertical; main.alignment = .width; main.spacing = 13
        main.translatesAutoresizingMaskIntoConstraints = false; root.addSubview(main)
        NSLayoutConstraint.activate([
            main.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 24),
            main.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -24),
            main.topAnchor.constraint(equalTo: root.topAnchor, constant: 24),
            main.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -20),
        ])

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 720, height: 800),
            styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false
        )
        window.title = "NotesCTL Resilient Links"
        window.contentView = root; window.center(); window.makeKeyAndOrderFront(nil)
        self.window = window
    }

    private func runCLI(_ arguments: [String]) -> (Int32, [String: Any], String) {
        guard let cli = options.cliPath,
              FileManager.default.isExecutableFile(atPath: cli)
        else {
            return (2, [:], "The NotesCTL launcher was not found. Run ./install.sh and try again.")
        }
        let process = Process(); process.executableURL = URL(fileURLWithPath: cli)
        process.arguments = ["--json"] + arguments
        process.environment = safeEnvironment()
        process.standardInput = FileHandle.nullDevice
        let output = Pipe(); process.standardOutput = output; process.standardError = output
        do {
            try process.run(); let data = output.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
            let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
            let message = (object["message"] as? String) ?? String(data: data, encoding: .utf8) ?? "Unknown error"
            return (process.terminationStatus, object, message.trimmingCharacters(in: .whitespacesAndNewlines))
        } catch { return (2, [:], error.localizedDescription) }
    }

    private func refresh() {
        actionButton.isEnabled = false; checkButton.isEnabled = false
        detailStatus.stringValue = "Checking this Mac and its Tailscale connection…"
        DispatchQueue.global(qos: .userInitiated).async {
            let result = self.runCLI(["paragraph-link", "status"])
            DispatchQueue.main.async {
                self.latestStatus = result.1
                self.applyStatus()
                self.checkButton.isEnabled = true
            }
        }
    }

    private func applyStatus() {
        let tailscale = latestStatus["tailscale"] as? [String: Any] ?? [:]
        let installed = tailscale["installed"] as? Bool ?? false
        let tailscaleReady = tailscale["ready"] as? Bool ?? false
        let capabilityHost = latestStatus["capabilityHost"] as? [String: Any] ?? [:]
        let notesAccessReady = capabilityHost["ready"] as? Bool ?? false
        let configured = latestStatus["configured"] as? Bool ?? false
        let available = latestStatus["available"] as? Bool ?? false
        if !installed {
            tailscaleStatus.stringValue = "Not installed"; tailscaleStatus.textColor = .systemOrange
            notesAccessStatus.stringValue = notesAccessReady ? "✓ Granted" : "Required"
            notesAccessStatus.textColor = notesAccessReady ? .systemGreen : .systemOrange
            resolverStatus.stringValue = "Waiting for Tailscale"; resolverStatus.textColor = .secondaryLabelColor
            detailStatus.stringValue = "Install Tailscale, connect this Mac and your Apple devices, then return here."
            actionButton.title = "Download Tailscale"; actionButton.isEnabled = true
        } else if !tailscaleReady {
            tailscaleStatus.stringValue = "Sign-in required"; tailscaleStatus.textColor = .systemOrange
            notesAccessStatus.stringValue = notesAccessReady ? "✓ Granted" : "Required"
            notesAccessStatus.textColor = notesAccessReady ? .systemGreen : .systemOrange
            resolverStatus.stringValue = "Waiting for Tailscale"; resolverStatus.textColor = .secondaryLabelColor
            detailStatus.stringValue = "Open Tailscale and sign in. NotesCTL will check again when you return."
            actionButton.title = "Open Tailscale"; actionButton.isEnabled = true
        } else if !notesAccessReady {
            tailscaleStatus.stringValue = "✓ Connected"; tailscaleStatus.textColor = .systemGreen
            notesAccessStatus.stringValue = "Required"; notesAccessStatus.textColor = .systemOrange
            resolverStatus.stringValue = "Waiting for access"; resolverStatus.textColor = .secondaryLabelColor
            detailStatus.stringValue = "Grant Full Disk Access to NotesCTL Capability Host, then return and click Check Again."
            actionButton.title = "Grant Notes Access"; actionButton.isEnabled = true
        } else if available {
            tailscaleStatus.stringValue = "✓ Connected"; tailscaleStatus.textColor = .systemGreen
            notesAccessStatus.stringValue = "✓ Granted"; notesAccessStatus.textColor = .systemGreen
            resolverStatus.stringValue = "✓ Ready"; resolverStatus.textColor = .systemGreen
            detailStatus.stringValue = "Resilient links are ready on iPhone, iPad, and Mac."
            endpointField.stringValue = latestStatus["baseUrl"] as? String ?? ""
            endpointField.isHidden = false
            actionButton.title = "Done"; actionButton.isEnabled = true
            cancelButton.isHidden = true
        } else {
            tailscaleStatus.stringValue = "✓ Connected"; tailscaleStatus.textColor = .systemGreen
            notesAccessStatus.stringValue = "✓ Granted"; notesAccessStatus.textColor = .systemGreen
            resolverStatus.stringValue = configured ? "Needs repair" : "Ready to enable"
            resolverStatus.textColor = configured ? .systemOrange : .secondaryLabelColor
            detailStatus.stringValue = "NotesCTL will start a private resolver and publish it only inside your tailnet."
            actionButton.title = configured ? "Repair Setup" : "Enable Resilient Links"
            actionButton.isEnabled = true
        }
    }

    private func primaryAction() {
        let tailscale = latestStatus["tailscale"] as? [String: Any] ?? [:]
        if !(tailscale["installed"] as? Bool ?? false) {
            NSWorkspace.shared.open(URL(string: "https://tailscale.com/download/mac")!)
            return
        }
        if !(tailscale["ready"] as? Bool ?? false) {
            let appURL = URL(fileURLWithPath: "/Applications/Tailscale.app")
            NSWorkspace.shared.openApplication(at: appURL, configuration: .init())
            return
        }
        let capabilityHost = latestStatus["capabilityHost"] as? [String: Any] ?? [:]
        if !(capabilityHost["ready"] as? Bool ?? false) {
            DispatchQueue.global(qos: .userInitiated).async {
                _ = self.runCLI(["permissions", "full-disk-access"])
            }
            detailStatus.stringValue = "In the permissions window, add NotesCTL Capability Host to Full Disk Access, then click Check Again."
            return
        }
        if latestStatus["available"] as? Bool ?? false { finish(code: 0); return }
        actionButton.isEnabled = false; checkButton.isEnabled = false; cancelButton.isEnabled = false
        actionButton.title = "Enabling…"; detailStatus.stringValue = "Starting the local resolver and configuring private HTTPS delivery…"
        DispatchQueue.global(qos: .userInitiated).async {
            let result = self.runCLI(["paragraph-link", "setup", "--enable", "--no-ui"])
            DispatchQueue.main.async {
                self.cancelButton.isEnabled = true; self.checkButton.isEnabled = true
                if result.0 == 0 {
                    self.latestStatus = result.1; self.applyStatus()
                } else {
                    self.detailStatus.stringValue = result.2
                    self.detailStatus.textColor = .systemRed
                    self.actionButton.title = "Try Again"; self.actionButton.isEnabled = true
                }
            }
        }
    }

    private func finish(code: Int32) { exitCode = code; NSApp.terminate(nil) }
}

private let options: Options = {
    var parsed = parseOptions()
    if parsed.cliPath == nil {
        // A signed release cannot name one account's home, so it stores
        // "portable-user" and the launcher is found in ~/.local/bin. Source
        // builds with a custom PREFIX keep the absolute launcher path.
        // The installer records the commands folder when someone chose another.
        let configured = resourceText("notesctl-cli-path")
        let home = FileManager.default.homeDirectoryForCurrentUser
        let record = home.appendingPathComponent(
            "Library/Application Support/NotesCTL/Client/.notesctl-runtime-paths.json")
        let installed = (try? Data(contentsOf: record))
            .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["binDir"] as? String
        parsed.cliPath = configured == nil || configured == "portable-user"
            ? (installed ?? home.appendingPathComponent(".local/bin").path) + "/notesctl"
            : configured
    }
    return parsed
}()
if options.printArgs {
    print("cli: \(options.cliPath ?? "")")
    exit(0)
}
private let app = NSApplication.shared
private let delegate = AppDelegate(options: options)
app.delegate = delegate
app.run()
exit(delegate.exitCode)

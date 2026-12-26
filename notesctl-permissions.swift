// NotesCTL setup: permissions, AI app connections, and uninstall.
// Every permission request goes through the installed CLI to the signed host.

import AppKit
import SwiftUI

let notesCTLVersion = "1.2.0"
let guideURL = URL(string: "https://github.com/viticci/notesctl")!
let chatGPTBundleID = "com.openai.codex"

let usageText = """
notesctl-permissions: the NotesCTL setup window

Usage:
  notesctl-permissions [--cli <path>] [--host <app>] [--ai-apps]

Options:
  --cli <path>   Installed notesctl launcher (default ~/.local/bin/notesctl)
  --host <app>   NotesCTL Capability Host app (default ~/Applications/NotesCTL Capability Host.app)
  --ai-apps      Also offer to connect AI apps
  --help, -h     Show this help and exit
"""

// MARK: - Launch options

/// Which screens to show and where NotesCTL lives.
struct LaunchOptions {
    var home: URL
    var cli: URL
    var host: URL
    var showsAIApps: Bool

    static func current() -> LaunchOptions {
        let environment = ProcessInfo.processInfo.environment
        let arguments = Array(CommandLine.arguments.dropFirst())
        func value(after flag: String) -> String? {
            guard let index = arguments.firstIndex(of: flag), index + 1 < arguments.count else { return nil }
            return arguments[index + 1]
        }
        let homePath = environment["HOME"].flatMap { $0.isEmpty ? nil : $0 } ?? NSHomeDirectory()
        let home = URL(fileURLWithPath: homePath, isDirectory: true)
        return LaunchOptions(
            home: home,
            cli: value(after: "--cli").map { URL(fileURLWithPath: $0) }
                ?? home.appendingPathComponent(".local/bin/notesctl"),
            host: value(after: "--host").map { URL(fileURLWithPath: $0) }
                ?? home.appendingPathComponent("Applications/NotesCTL Capability Host.app"),
            showsAIApps: arguments.contains("--ai-apps")
        )
    }

    /// The installer puts it beside this program, in NotesCTL's private folder.
    var uninstaller: URL {
        let installed = home.appendingPathComponent("Library/Application Support/NotesCTL/Client/uninstall.sh")
        guard let folder = Bundle.main.executableURL?.resolvingSymlinksInPath().deletingLastPathComponent() else {
            return installed
        }
        let beside = folder.appendingPathComponent("uninstall.sh")
        return FileManager.default.fileExists(atPath: beside.path) ? beside : installed
    }
}

// MARK: - Running commands

struct CommandResult {
    var status: Int32
    var output: String
    var errorOutput: String
    /// Set when the program could not start or ran past its time limit.
    var failure: String?

    var json: [String: Any]? {
        guard let data = output.data(using: .utf8) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    /// The most useful one-line explanation of a failed command.
    var problem: String {
        if let failure { return failure }
        if let message = json?["message"] as? String, !message.isEmpty { return message }
        if let message = json?["error"] as? String, !message.isEmpty { return message }
        let text = errorOutput.trimmingCharacters(in: .whitespacesAndNewlines)
        if let last = text.split(separator: "\n").last { return String(last) }
        return "It stopped with exit status \(status)."
    }
}

/// Collects standard output and error concurrently without filling either pipe.
private final class OutputCollector: @unchecked Sendable {
    private let lock = NSLock()
    private var output = Data()
    private var errorOutput = Data()
    func append(_ data: Data, isError: Bool) {
        lock.lock()
        defer { lock.unlock() }
        if isError { errorOutput.append(data); return }
        output.append(data)

    }

    func finish() -> (String, String) {
        lock.lock()
        defer { lock.unlock() }
        return (String(decoding: output, as: UTF8.self), String(decoding: errorOutput, as: UTF8.self))
    }
}

enum Command {
    /// Runs a program to completion on the calling thread with a bounded wait.
    static func runBlocking(
        _ executable: String,
        _ arguments: [String],
        environment: [String: String],
        timeout: TimeInterval
    ) -> CommandResult {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        let outputPipe = Pipe()
        let errorPipe = Pipe()
        process.standardOutput = outputPipe
        process.standardError = errorPipe
        let exited = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in exited.signal() }
        do {
            try process.run()
        } catch {
            return CommandResult(status: -1, output: "", errorOutput: "", failure: "Couldn't start \(executable): \(error.localizedDescription)")
        }
        let collector = OutputCollector()
        let drained = DispatchGroup()
        for (pipe, isError) in [(outputPipe, false), (errorPipe, true)] {
            drained.enter()
            pipe.fileHandleForReading.readabilityHandler = { handle in
                let data = handle.availableData
                if data.isEmpty {
                    handle.readabilityHandler = nil
                    drained.leave()
                } else {
                    collector.append(data, isError: isError)
                }
            }
        }
        var failure: String?
        if exited.wait(timeout: .now() + timeout) == .timedOut {
            failure = "It didn't finish within \(Int(timeout)) seconds."
            process.terminate()
            if exited.wait(timeout: .now() + 5) == .timedOut {
                kill(process.processIdentifier, SIGKILL)
                _ = exited.wait(timeout: .now() + 5)
            }
        }
        // A background process the child started may keep the pipe open; don't wait for it.
        if drained.wait(timeout: .now() + 2) == .timedOut {
            outputPipe.fileHandleForReading.readabilityHandler = nil
            errorPipe.fileHandleForReading.readabilityHandler = nil
        }
        let (output, errorOutput) = collector.finish()
        return CommandResult(status: process.terminationStatus, output: output, errorOutput: errorOutput, failure: failure)
    }

    static func run(
        _ executable: String,
        _ arguments: [String],
        environment: [String: String],
        timeout: TimeInterval
    ) async -> CommandResult {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(returning: runBlocking(executable, arguments, environment: environment, timeout: timeout))
            }
        }
    }
}

/// The environment every child gets: only the variables setup needs.
func baseEnvironment(home: URL) -> [String: String] {
    let inherited = ProcessInfo.processInfo.environment
    var environment = [
        "HOME": home.path,
        "USER": inherited["USER"] ?? NSUserName(),
        "LOGNAME": inherited["LOGNAME"] ?? NSUserName(),
        "TMPDIR": inherited["TMPDIR"] ?? NSTemporaryDirectory(),
        "LANG": inherited["LANG"] ?? "en_US.UTF-8",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    ]
    // Where the codex command keeps its settings, when that isn't ~/.codex.
    environment["CODEX_HOME"] = inherited["CODEX_HOME"]
    return environment
}

/// PATH for commands that must find AI apps' own CLIs (claude, codex). Apps
/// opened from Finder get a minimal PATH, so add the usual folders and the
/// login shell's PATH.
@MainActor final class SearchPath {
    static let shared = SearchPath()
    private var task: Task<String, Never>?

    func value(home: URL) async -> String {
        if let task { return await task.value }
        let task = Task.detached { SearchPath.resolve(home: home) }
        self.task = task
        return await task.value
    }

    nonisolated static func resolve(home: URL) -> String {
        var entries = [
            home.appendingPathComponent(".local/bin").path,
            "/opt/homebrew/bin",
            "/usr/local/bin",
            home.appendingPathComponent("bin").path,
            "/usr/bin",
            "/bin",
        ]
        var shell = ProcessInfo.processInfo.environment["SHELL"] ?? ""
        if shell.isEmpty, let entry = getpwuid(getuid()), let raw = entry.pointee.pw_shell {
            shell = String(cString: raw)
        }
        if !shell.isEmpty {
            let marker = "__NOTESCTL_PATH__"
            let result = Command.runBlocking(
                shell,
                ["-lc", "printf '\\n\(marker)%s\\n' \"$PATH\""],
                environment: baseEnvironment(home: home),
                timeout: 3
            )
            if result.failure == nil,
               let line = result.output.split(separator: "\n").last(where: { $0.hasPrefix(marker) }) {
                entries += line.dropFirst(marker.count).split(separator: ":").map(String.init)
            }
        }
        entries += ["/usr/sbin", "/sbin"]
        var seen = Set<String>()
        return entries.filter { !$0.isEmpty && seen.insert($0).inserted }.joined(separator: ":")
    }
}

/// Runs the installed notesctl so every request reaches the Capability Host.
struct NotesCTL {
    let executable: URL
    let home: URL
    let log: InstallerLog

    @MainActor
    func run(_ arguments: [String], timeout: TimeInterval, extendedPath: Bool = false, logged: Bool = true) async -> CommandResult {
        var environment = baseEnvironment(home: home)
        environment["NOTESCTL_CAPABILITY_HOST"] = "force"
        if extendedPath { environment["PATH"] = await SearchPath.shared.value(home: home) }
        if logged { log.write("$ notesctl " + arguments.joined(separator: " ")) }
        let result = await Command.run(executable.path, arguments, environment: environment, timeout: timeout)
        if logged {
            for text in [result.output, result.errorOutput, result.failure ?? ""] where !text.isEmpty {
                log.write(text.trimmingCharacters(in: .newlines))
            }
            log.write("(exit \(result.status))")
        }
        return result
    }
}

/// Appends to ~/Library/Logs/NotesCTL/installer.log.
@MainActor final class InstallerLog {
    let url: URL
    private var handle: FileHandle?

    init(home: URL) {
        url = home.appendingPathComponent("Library/Logs/NotesCTL/installer.log")
    }

    func write(_ text: String) {
        if handle == nil {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            if !FileManager.default.fileExists(atPath: url.path) {
                FileManager.default.createFile(atPath: url.path, contents: nil)
            }
            handle = try? FileHandle(forWritingTo: url)
            _ = try? handle?.seekToEnd()
        }
        try? handle?.write(contentsOf: Data((text + "\n").utf8))
    }

    func section(_ title: String) {
        write("\n=== \(ISO8601DateFormatter().string(from: Date())) \(title)")
    }
}

// MARK: - Small helpers

func copyToPasteboard(_ text: String) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(text, forType: .string)
}

/// Opens a pane of System Settings > Privacy & Security. On macOS 27.3,
/// Privacy_AllFiles stops at Privacy & Security with the Full Disk Access row in view.
func openPrivacySettings(_ anchor: String) {
    for raw in [
        "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?\(anchor)",
        "x-apple.systempreferences:com.apple.preference.security?\(anchor)",
    ] {
        if let url = URL(string: raw), NSWorkspace.shared.open(url) { return }
    }
}

func applicationIcon(bundleID: String) -> NSImage? {
    guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) else { return nil }
    return NSWorkspace.shared.icon(forFile: url.path)
}

extension Color {
    /// NotesCTL gold: #E3A500 in light appearance, #FFD60A in dark.
    static let notesGold = Color(nsColor: NSColor(name: "NotesCTLGold") { appearance in
        appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
            ? NSColor(srgbRed: 1.0, green: 214 / 255, blue: 10 / 255, alpha: 1)
            : NSColor(srgbRed: 227 / 255, green: 165 / 255, blue: 0, alpha: 1)
    })

    /// Gold for small text, darker in light appearance so it stays readable.
    static let notesGoldText = Color(nsColor: NSColor(name: "NotesCTLGoldText") { appearance in
        appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
            ? NSColor(srgbRed: 1.0, green: 214 / 255, blue: 10 / 255, alpha: 1)
            : NSColor(srgbRed: 0.60, green: 0.42, blue: 0, alpha: 1)
    })

    /// Label color on a gold button: white on #E3A500, near-black on #FFD60A.
    static let onGold = Color(nsColor: NSColor(name: "NotesCTLOnGold") { appearance in
        appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
            ? NSColor(white: 0.1, alpha: 1)
            : NSColor.white
    })
}

// MARK: - Steps

enum Step: String, CaseIterable, Identifiable {
    case permissions, aiApps, done

    var id: String { rawValue }

    var title: String {
        switch self {
        case .permissions: "Permissions"
        case .aiApps: "AI Apps"
        case .done: "Done"
        }
    }
}

/// How a setup step looks in the sidebar.
enum Mark: Equatable {
    case pending, current, working, done, failed
}

// MARK: - Permissions

/// One macOS permission as the host reports it.
enum Grant: Equatable {
    case unknown, needed, allowed, denied

    /// Nil when the value says nothing new (for example, Notes isn't running).
    init?(hostValue: Any?) {
        switch hostValue as? String {
        case "authorized": self = .allowed
        case "denied", "restricted": self = .denied
        case "notDetermined": self = .needed
        default: return nil
        }
    }
}

@MainActor @Observable final class PermissionsModel {
    private(set) var fullDiskAccess: Grant = .unknown
    private(set) var automation: Grant = .unknown
    private(set) var speech: Grant = .unknown
    private(set) var requestingAutomation = false
    private(set) var requestingSpeech = false
    private(set) var restarting = false
    private(set) var showsToggleHint = false
    /// The host reads Notes through a Choose Folders grant, not full Full Disk Access.
    private(set) var notesFolderOnly = false
    private(set) var hostProblem: String?

    @ObservationIgnored let cli: NotesCTL
    @ObservationIgnored let host: URL
    @ObservationIgnored var isVisible = false
    @ObservationIgnored weak var window: NSWindow?
    @ObservationIgnored private var timer: Timer?
    @ObservationIgnored private var checking = false
    @ObservationIgnored private var leftWindow = false

    init(cli: NotesCTL, host: URL) {
        self.cli = cli
        self.host = host
    }

    var hostName: String { host.deletingPathExtension().lastPathComponent }

    /// Starts checking; polls every two seconds while the window is key.
    func begin() {
        isVisible = true
        Task { await check() }
        guard timer == nil else { return }
        timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
    }

    func end() {
        isVisible = false
        timer?.invalidate()
        timer = nil
    }

    /// True while a restart or a permission request is in flight.
    var isBusy: Bool { restarting || requestingAutomation || requestingSpeech }
    private var isQuiet: Bool { !isBusy }

    private func tick() {
        guard isVisible, window?.isKeyWindow == true, isQuiet else { return }
        Task { await check() }
    }

    func check() async {
        guard !checking else { return }
        checking = true
        defer { checking = false }
        let result = await cli.run(["permissions", "status", "--json"], timeout: 20, logged: false)
        apply(result)
    }

    func windowResignedKey() {
        if isQuiet { leftWindow = true }
    }

    /// macOS applies a new Full Disk Access grant only to a freshly started host,
    /// so coming back to the window while it's still needed restarts the host.
    func windowBecameKey() {
        defer { leftWindow = false }
        guard leftWindow, isVisible, fullDiskAccess != .allowed, isQuiet else { return }
        Task { await restartHostAndCheck() }
    }

    func checkAgain() {
        Task { await restartHostAndCheck() }
    }

    func restartHostAndCheck() async {
        guard isQuiet else { return }
        restarting = true
        let result = await cli.run(["permissions", "restart-host", "--json"], timeout: 45)
        restarting = false
        if result.json?["fullDiskAccess"] != nil {
            apply(result)
        } else {
            hostProblem = "NotesCTL Capability Host didn't restart. \(result.problem)"
            await check()
        }
        if fullDiskAccess != .allowed { showsToggleHint = true }
    }

    func openFullDiskAccess() {
        openPrivacySettings("Privacy_AllFiles")
    }

    func requestAutomation() {
        guard !requestingAutomation else { return }
        requestingAutomation = true
        Task {
            let result = await cli.run(["permissions", "automation", "--json"], timeout: 320)
            requestingAutomation = false
            apply(result)
        }
    }

    func requestSpeech() {
        guard !requestingSpeech else { return }
        requestingSpeech = true
        Task {
            let result = await cli.run(["permissions", "speech-recognition", "--json"], timeout: 320)
            requestingSpeech = false
            apply(result)
        }
    }

    private func apply(_ result: CommandResult) {
        guard let json = result.json, json["fullDiskAccess"] != nil else {
            hostProblem = FileManager.default.isExecutableFile(atPath: cli.executable.path)
                ? "NotesCTL Capability Host isn't answering. Check Again restarts it."
                : "notesctl isn't installed at \(cli.executable.path)."
            if fullDiskAccess == .unknown { fullDiskAccess = .needed }
            if automation == .unknown { automation = .needed }
            if speech == .unknown { speech = .needed }
            return
        }
        hostProblem = nil
        fullDiskAccess = json["fullDiskAccess"] as? String == "authorized" ? .allowed : .needed
        notesFolderOnly = fullDiskAccess == .allowed && json["fullDiskAccessScope"] as? String == "folders"
        if fullDiskAccess == .allowed { showsToggleHint = false }
        automation = Grant(hostValue: json["automation"]) ?? (automation == .unknown ? .needed : automation)
        speech = Grant(hostValue: json["speechRecognition"]) ?? (speech == .unknown ? .needed : speech)
    }
}

// MARK: - AI apps

struct AIApp: Identifiable, Equatable {
    enum Outcome: Equatable {
        case none, working, connected(String?), disconnected, failed(String)
    }

    let id: String
    var name: String
    var detail: String
    var bundleID: String?
    var recommended = false
    var configured: Bool
    var stale: Bool
    /// Connected, but switched off in the app itself. Only Antigravity reports it.
    var turnedOff = false
    var isOn: Bool
    var outcome: Outcome = .none

    static let order = ["codex-plugin", "claude-desktop", "claude-code", "codex", "grok-build", "antigravity"]
}

@MainActor @Observable final class AIAppsModel {
    enum Phase: Equatable { case idle, loading, ready, applying }

    private(set) var phase: Phase = .idle
    private(set) var apps: [AIApp] = []
    private(set) var loadProblem: String?

    @ObservationIgnored let cli: NotesCTL
    @ObservationIgnored var onFinished: () -> Void = {}

    init(cli: NotesCTL) { self.cli = cli }

    var isApplying: Bool { phase == .applying }
    var pluginOn: Bool { apps.contains { $0.id == "codex-plugin" && $0.isOn } }
    var pluginConnected: Bool { apps.contains { $0.id == "codex-plugin" && $0.configured } }
    var connectedNames: [String] { apps.filter { $0.configured && $0.id != "codex-plugin" }.map(\.name) }

    /// The plain Codex server is never added next to the plugin: both live in ~/.codex.
    func isCovered(_ app: AIApp) -> Bool { app.id == "codex" && pluginOn }

    var installs: [String] {
        apps.filter { $0.isOn && !isCovered($0) && (!$0.configured || $0.stale) }.map(\.id)
    }

    var removals: [String] {
        apps.filter { !$0.isOn && !isCovered($0) && $0.configured }.map(\.id)
    }

    var primaryTitle: String {
        switch (installs.isEmpty, removals.isEmpty) {
        case (true, true): "Continue"
        case (false, true): "Connect"
        case (true, false): "Disconnect"
        case (false, false): "Apply Changes"
        }
    }

    func setOn(_ id: String, _ isOn: Bool) {
        guard let index = apps.firstIndex(where: { $0.id == id }) else { return }
        apps[index].isOn = isOn
        apps[index].outcome = .none
    }

    func load() {
        guard phase == .idle else { return }
        phase = .loading
        Task {
            let result = await cli.run(["mcp", "status", "--json"], timeout: 60, extendedPath: true)
            guard let json = result.json, let clients = json["clients"] as? [[String: Any]] else {
                loadProblem = "NotesCTL couldn't check your AI apps. \(result.problem)"
                phase = .ready
                return
            }
            var found: [AIApp] = []
            if let plugin = json["codexPlugin"] as? [String: Any], plugin["available"] as? Bool == true {
                let configured = plugin["configured"] as? Bool == true
                found.append(AIApp(
                    id: "codex-plugin",
                    name: "NotesCTL in ChatGPT",
                    detail: "Browse and search your notes in ChatGPT's sidebar.",
                    bundleID: chatGPTBundleID,
                    recommended: true,
                    configured: configured,
                    stale: false,
                    isOn: configured || NSWorkspace.shared.urlForApplication(withBundleIdentifier: chatGPTBundleID) != nil
                ))
            }
            for client in clients {
                guard let id = client["client"] as? String else { continue }
                let detected = client["detected"] as? Bool == true
                let configured = client["configured"] as? Bool == true
                guard detected || configured else { continue }
                var app = AIApp(
                    id: id,
                    name: client["name"] as? String ?? id,
                    detail: "",
                    configured: configured,
                    stale: client["stale"] as? Bool == true,
                    isOn: true
                )
                switch id {
                case "claude-desktop":
                    app.name = "Claude"
                    app.detail = "Claude for Mac, including Cowork."
                    app.bundleID = "com.anthropic.claudefordesktop"
                case "claude-code":
                    app.detail = "Native plugin with Notes tools and a Notes skill."
                case "codex":
                    app.name = "Codex CLI"
                    app.detail = "The codex command in Terminal."
                case "grok-build":
                    app.detail = "Previously Cursor. Also covers grok in Terminal."
                    app.bundleID = "com.todesktop.230313mzl4w4u92"
                case "antigravity":
                    app.detail = "The app and the agy command in Terminal."
                    app.bundleID = "com.google.antigravity"
                    app.turnedOff = client["disabled"] as? Bool == true
                default:
                    break
                }
                found.append(app)
            }
            apps = found.sorted {
                (AIApp.order.firstIndex(of: $0.id) ?? AIApp.order.count) < (AIApp.order.firstIndex(of: $1.id) ?? AIApp.order.count)
            }
            phase = .ready
        }
    }

    func apply() {
        let installs = installs
        let removals = removals
        guard !installs.isEmpty || !removals.isEmpty else {
            onFinished()
            return
        }
        phase = .applying
        for index in apps.indices where installs.contains(apps[index].id) || removals.contains(apps[index].id) {
            apps[index].outcome = .working
        }
        Task {
            var failed = false
            if !installs.isEmpty {
                var arguments = ["mcp", "install"] + installs + ["--yes", "--json"]
                // Write Grok Build's config directly instead of opening its install link.
                if installs.contains("grok-build") { arguments.append("--write-config") }
                let result = await cli.run(arguments, timeout: 300, extendedPath: true)
                failed = record(result, ids: installs, installing: true) || failed
            }
            if !removals.isEmpty {
                let result = await cli.run(["mcp", "uninstall"] + removals + ["--yes", "--json"], timeout: 300, extendedPath: true)
                failed = record(result, ids: removals, installing: false) || failed
            }
            phase = .ready
            if !failed {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { MainActor.assumeIsolated { self.onFinished() } }
            }
        }
    }

    private func connectedNote(_ id: String, turnedOff: Bool) -> String? {
        switch id {
        case "claude-desktop": "Quit and reopen Claude to use it."
        case "antigravity": turnedOff ? "Turn it on in Antigravity's MCP settings." : "Restart Antigravity to use it."
        default: nil
        }
    }

    /// Updates rows from `mcp install|uninstall --json`; true when any failed.
    private func record(_ result: CommandResult, ids: [String], installing: Bool) -> Bool {
        let entries = (result.json?["clients"] as? [[String: Any]]) ?? []
        var failed = false
        for id in ids {
            guard let index = apps.firstIndex(where: { $0.id == id }) else { continue }
            let entry = entries.first { $0["client"] as? String == id }
            guard let entry, entry["ok"] as? Bool == true else {
                let message = (entry?["error"] as? String).flatMap { $0.split(separator: "\n").first.map(String.init) } ?? result.problem
                apps[index].outcome = .failed(message)
                failed = true
                continue
            }
            if installing {
                apps[index].configured = true
                apps[index].stale = false
                apps[index].outcome = .connected(connectedNote(id, turnedOff: entry["disabled"] as? Bool == true))
                if entry["removedCodexServer"] as? Bool == true, let codex = apps.firstIndex(where: { $0.id == "codex" }) {
                    apps[codex].configured = false
                }
            } else {
                apps[index].configured = false
                apps[index].outcome = .disconnected
            }
        }
        return failed
    }
}

// MARK: - App model

@MainActor @Observable final class AppModel {
    enum Uninstall: Equatable {
        case idle, confirming, running, finished, failed(String)
    }

    let options: LaunchOptions
    let steps: [Step]
    private(set) var current: Step
    private(set) var completed: Set<Step> = []
    var uninstall: Uninstall = .idle

    @ObservationIgnored let log: InstallerLog
    @ObservationIgnored let permissions: PermissionsModel
    @ObservationIgnored let aiApps: AIAppsModel?
    @ObservationIgnored let icon: NSImage

    init(options: LaunchOptions) {
        self.options = options
        let log = InstallerLog(home: options.home)
        self.log = log
        let cli = NotesCTL(executable: options.cli, home: options.home, log: log)
        var steps: [Step] = []
        steps.append(.permissions)
        if options.showsAIApps { steps.append(.aiApps) }
        steps.append(.done)
        self.steps = steps
        current = steps[0]
        permissions = PermissionsModel(cli: cli, host: options.host)
        aiApps = options.showsAIApps ? AIAppsModel(cli: cli) : nil
        if FileManager.default.fileExists(atPath: options.host.path) {
            icon = NSWorkspace.shared.icon(forFile: options.host.path)
        } else {
            icon = NSApp.applicationIconImage ?? NSImage(size: NSSize(width: 64, height: 64))
        }
        aiApps?.onFinished = { [weak self] in self?.finish(.aiApps) }
    }

    func begin() {
        log.section("NotesCTL setup opened")
        show(steps[0])
    }

    var isBusy: Bool {
        aiApps?.isApplying == true || uninstall == .running
    }

    func mark(for step: Step) -> Mark {
        if completed.contains(step) { return .done }
        guard step == current else { return .pending }
        let working = step == .aiApps && aiApps?.isApplying == true
        return working ? .working : .current
    }

    /// Moves past `step`. `done` is false when the user skipped it.
    func finish(_ step: Step, done: Bool = true) {
        if done { completed.insert(step) } else { completed.remove(step) }
        guard let index = steps.firstIndex(of: step), index + 1 < steps.count else { return }
        show(steps[index + 1])
    }

    func show(_ step: Step) {
        current = step
        if step == .permissions { permissions.begin() } else { permissions.end() }
        if step == .aiApps { aiApps?.load() }
        if step == .done { completed.insert(.done) } else { completed.remove(.done) }
    }

    // Uninstall

    var canUninstall: Bool {
        !isBusy && FileManager.default.fileExists(atPath: options.uninstaller.path)
    }

    func runUninstall() {
        uninstall = .running
        permissions.end()
        log.section("Uninstall")
        let script = options.uninstaller.path
        Task {
            // The uninstaller disconnects AI apps through their own CLIs
            // (claude, codex), so it needs the same search path as the AI apps step.
            var environment = baseEnvironment(home: options.home)
            environment["PATH"] = await SearchPath.shared.value(home: options.home)
            let result = await Command.run("/bin/sh", [script], environment: environment, timeout: 300)
            for text in [result.output, result.errorOutput, result.failure ?? ""] where !text.isEmpty {
                log.write(text.trimmingCharacters(in: .newlines))
            }
            log.write("(exit \(result.status))")
            uninstall = result.status == 0 && result.failure == nil ? .finished : .failed(result.problem)
        }
    }

    func uninstallAcknowledged() {
        let removed = uninstall == .finished
        uninstall = .idle
        guard removed else {
            if current == .permissions { permissions.begin() }
            return
        }
        NSApp.terminate(nil)
    }
}

// MARK: - Shared views

/// A screen: large title, one or two sentences, content, and a bottom bar.
struct Screen<Content: View, Leading: View, Trailing: View>: View {
    let title: String
    let message: String?
    let content: Content
    let leading: Leading
    let trailing: Trailing

    init(
        _ title: String,
        message: String? = nil,
        @ViewBuilder content: () -> Content,
        @ViewBuilder leading: () -> Leading,
        @ViewBuilder trailing: () -> Trailing
    ) {
        self.title = title
        self.message = message
        self.content = content()
        self.leading = leading()
        self.trailing = trailing()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(title)
                .font(.system(size: 26, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
            if let message {
                Text(message)
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, 8)
            }
            content
                .padding(.top, 22)
            Spacer(minLength: 12)
            HStack(spacing: 8) {
                leading
                Spacer(minLength: 12)
                trailing
            }
        }
        .padding(EdgeInsets(top: 52, leading: 32, bottom: 20, trailing: 32))
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}

struct PrimaryButton: View {
    let title: String
    var isEnabled = true
    let action: () -> Void
    @Environment(\.controlActiveState) private var activeState

    init(_ title: String, isEnabled: Bool = true, action: @escaping () -> Void) {
        self.title = title
        self.isEnabled = isEnabled
        self.action = action
    }

    var body: some View {
        Button(action: action) {
            // The label color only matters on gold, which shows in the key window when
            // enabled; otherwise the system's own gray button keeps its label color.
            if isEnabled && activeState == .key {
                Text(title).foregroundStyle(Color.onGold).frame(minWidth: 64)
            } else {
                Text(title).frame(minWidth: 64)
            }
        }
        .buttonStyle(.borderedProminent)
        // Gold marks the primary action and toggles that are on; other buttons stay neutral.
        .tint(Color.notesGold)
        .controlSize(.large)
        .keyboardShortcut(.defaultAction)
        .disabled(!isEnabled)
    }
}

struct SecondaryButton: View {
    let title: String
    let action: () -> Void

    init(_ title: String, action: @escaping () -> Void) {
        self.title = title
        self.action = action
    }

    var body: some View {
        Button(title, action: action)
            .controlSize(.large)
    }
}

struct MarkGlyph: View {
    let mark: Mark

    var body: some View {
        Group {
            switch mark {
            case .pending:
                Image(systemName: "circle").foregroundStyle(.tertiary)
            case .current:
                Image(systemName: "circle.inset.filled").foregroundStyle(Color.notesGold)
            case .working:
                ProgressView().controlSize(.small).scaleEffect(0.8)
            case .done:
                Image(systemName: "checkmark.circle.fill").foregroundStyle(Color.notesGold)
            case .failed:
                Image(systemName: "exclamationmark.circle.fill").foregroundStyle(.red)
            }
        }
        .font(.system(size: 15))
        .frame(width: 18, height: 18)
    }
}

/// A rounded group, like a section in System Settings.
struct Card<Content: View>: View {
    let content: Content

    init(@ViewBuilder content: () -> Content) { self.content = content() }

    var body: some View {
        content
            .background {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color(nsColor: .quaternarySystemFill))
            }
    }
}

/// A white SF Symbol on a gray rounded square, like System Settings' privacy icons.
struct SymbolTile: View {
    let symbol: String
    var color: Color = Color(nsColor: .systemGray)

    var body: some View {
        RoundedRectangle(cornerRadius: 7, style: .continuous)
            .fill(color)
            .frame(width: 30, height: 30)
            .overlay {
                Image(systemName: symbol)
                    .font(.system(size: 15, weight: .medium))
                    .foregroundStyle(.white)
            }
            .accessibilityHidden(true)
    }
}

// MARK: - Sidebar

struct SidebarView: View {
    let model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Image(nsImage: model.icon)
                .resizable()
                .interpolation(.high)
                .frame(width: 64, height: 64)
                .accessibilityHidden(true)
            Text("NotesCTL")
                .font(.system(size: 17, weight: .semibold))
                .padding(.top, 10)
            Text("Version \(notesCTLVersion)")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 13) {
                ForEach(model.steps) { step in
                    let mark = model.mark(for: step)
                    HStack(spacing: 9) {
                        MarkGlyph(mark: mark)
                        Text(step.title)
                            .font(.system(size: 13, weight: step == model.current ? .semibold : .regular))
                            .foregroundStyle(mark == .pending ? .secondary : .primary)
                    }
                    .accessibilityElement(children: .combine)
                }
            }
            .padding(.top, 30)
            Spacer(minLength: 0)
        }
        .padding(EdgeInsets(top: 54, leading: 26, bottom: 20, trailing: 16))
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}

/// The translucent sidebar material.
struct SidebarBackground: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = .sidebar
        view.blendingMode = .behindWindow
        view.state = .followsWindowActiveState
        return view
    }

    func updateNSView(_ view: NSVisualEffectView, context: Context) {}
}

// MARK: - Permissions screen

struct PermissionsScreen: View {
    let model: AppModel
    let permissions: PermissionsModel

    var body: some View {
        Screen(
            "Give NotesCTL access",
            message: "NotesCTL Capability Host holds these for notesctl and your AI apps."
        ) {
            VStack(alignment: .leading, spacing: 8) {
                fullDiskAccess
                PermissionRow(
                    symbol: "gearshape.2.fill",
                    title: "Automation for Notes",
                    requirement: "Required",
                    detail: "Lets NotesCTL create and edit notes through the Notes app.",
                    grant: permissions.automation,
                    isRequesting: permissions.requestingAutomation
                ) {
                    requestButton(permissions.automation, isRequesting: permissions.requestingAutomation,
                                  pane: "Privacy_Automation") { permissions.requestAutomation() }
                }
                PermissionRow(
                    symbol: "waveform",
                    title: "Speech Recognition",
                    requirement: "Optional",
                    detail: "Transcribes recordings in your notes, on this Mac.",
                    grant: permissions.speech,
                    isRequesting: permissions.requestingSpeech
                ) {
                    requestButton(permissions.speech, isRequesting: permissions.requestingSpeech,
                                  pane: "Privacy_SpeechRecognition") { permissions.requestSpeech() }
                }
                if let problem = permissions.hostProblem {
                    Label(problem, systemImage: "exclamationmark.triangle")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .padding(.top, 2)
                }
            }
        } leading: {
            if permissions.fullDiskAccess != .allowed {
                SecondaryButton("Skip for Now") { model.finish(.permissions, done: false) }
            }
        } trailing: {
            PrimaryButton("Continue", isEnabled: permissions.fullDiskAccess == .allowed) {
                model.finish(.permissions)
            }
        }
    }

    /// macOS 27.3 can limit Full Disk Access to chosen folders.
    private static let chooseFoldersAvailable = ProcessInfo.processInfo.isOperatingSystemAtLeast(
        OperatingSystemVersion(majorVersion: 27, minorVersion: 3, patchVersion: 0)
    )
    private static let notesFolder = "~/Library/Group Containers/group.com.apple.notes"

    private var fullDiskAccessDetail: String {
        if permissions.notesFolderOnly {
            return "Lets NotesCTL read your notes. It has the Notes folder through Choose Folders, which is all it needs."
        }
        if Self.chooseFoldersAvailable {
            return "Lets NotesCTL read your notes. Add it to Full Disk Access (if it's already listed, "
                + "remove it with − first), click Choose Folders, then + in its sheet, and pick the Notes folder. "
                + "Or click Bypass System Protections, OK for each item, and Turn On Full Disk Access for full access."
        }
        return "Lets NotesCTL read your notes. macOS doesn't ask for this one, so you add it yourself."
    }

    private var fullDiskAccess: some View {
        PermissionRow(
            symbol: "internaldrive.fill",
            title: "Full Disk Access",
            requirement: "Required",
            detail: fullDiskAccessDetail,
            grant: permissions.restarting ? .unknown : permissions.fullDiskAccess,
            isRequesting: false
        ) {
            EmptyView()
        } extra: {
            if permissions.fullDiskAccess != .allowed {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 10) {
                        HostDragTile(host: permissions.host, name: permissions.hostName)
                        Spacer(minLength: 8)
                        VStack(alignment: .trailing, spacing: 6) {
                            Button("Open Full Disk Access") { permissions.openFullDiskAccess() }
                            if Self.chooseFoldersAvailable {
                                // Pasted with Command-Shift-G in the Choose Folders picker.
                                Button("Copy Notes Folder Path") {
                                    copyToPasteboard((Self.notesFolder as NSString).expandingTildeInPath)
                                }
                            }
                            Button("Check Again") { permissions.checkAgain() }
                                .disabled(permissions.isBusy)
                        }
                    }
                    if permissions.showsToggleHint {
                        HStack(alignment: .firstTextBaseline, spacing: 6) {
                            Image(systemName: "info.circle")
                            Text("If \(permissions.hostName) is already on in the list, turn it off and on again.")
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                    }
                }
                .padding(.leading, 42)
            }
        }
    }

    @ViewBuilder
    private func requestButton(_ grant: Grant, isRequesting: Bool, pane: String, request: @escaping () -> Void) -> some View {
        switch grant {
        case .allowed, .unknown:
            EmptyView()
        case .denied:
            Button("Open Settings") { openPrivacySettings(pane) }
        case .needed:
            Button("Allow…", action: request).disabled(isRequesting)
        }
    }
}

struct PermissionRow<Action: View, Extra: View>: View {
    let symbol: String
    let title: String
    let requirement: String
    let detail: String
    let grant: Grant
    let isRequesting: Bool
    let action: Action
    let extra: Extra

    init(
        symbol: String, title: String, requirement: String, detail: String, grant: Grant, isRequesting: Bool,
        @ViewBuilder action: () -> Action,
        @ViewBuilder extra: () -> Extra = { EmptyView() }
    ) {
        self.symbol = symbol
        self.title = title
        self.requirement = requirement
        self.detail = detail
        self.grant = grant
        self.isRequesting = isRequesting
        self.action = action()
        self.extra = extra()
    }

    var body: some View {
        Card {
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .top, spacing: 12) {
                    SymbolTile(symbol: symbol)
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(alignment: .firstTextBaseline, spacing: 6) {
                            Text(title).font(.system(size: 13, weight: .semibold))
                            Text(requirement).font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                        Text(detail)
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 8)
                    VStack(alignment: .trailing, spacing: 6) {
                        status.frame(height: 16)
                        action
                    }
                }
                extra
            }
            .padding(12)
        }
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder private var status: some View {
        if isRequesting || grant == .unknown {
            ProgressView().controlSize(.small)
        } else {
            switch grant {
            case .allowed:
                Label("Allowed", systemImage: "checkmark.circle.fill")
                    .labelStyle(StatusLabelStyle(color: .green))
            case .denied:
                Label("Denied", systemImage: "xmark.circle.fill")
                    .labelStyle(StatusLabelStyle(color: .red))
            default:
                Text("Needed").font(.system(size: 12)).foregroundStyle(.secondary)
            }
        }
    }
}

struct StatusLabelStyle: LabelStyle {
    let color: Color

    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 4) {
            configuration.icon.foregroundStyle(color)
            configuration.title.foregroundStyle(.secondary)
        }
        .font(.system(size: 12))
    }
}

/// The Capability Host, ready to drag into the Full Disk Access list.
struct HostDragTile: View {
    let host: URL
    let name: String

    var body: some View {
        HStack(spacing: 8) {
            Image(nsImage: NSWorkspace.shared.icon(forFile: host.path))
                .resizable()
                .frame(width: 32, height: 32)
            VStack(alignment: .leading, spacing: 1) {
                Text(name).font(.system(size: 12, weight: .medium))
                Text("Drag this into the list").font(.system(size: 11)).foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 6)
        .padding(.leading, 8)
        .padding(.trailing, 12)
        .background {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .fill(Color(nsColor: .controlBackgroundColor))
        }
        .overlay {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(Color(nsColor: .separatorColor), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
        }
        .overlay { FileDragSource(url: host) }
        .help("Drag into System Settings > Privacy & Security > Full Disk Access. Clicking also copies its path.")
        .accessibilityElement(children: .combine)
    }
}

/// An invisible AppKit drag source: SwiftUI's drags don't reliably land in the
/// Full Disk Access list, a plain file URL does.
struct FileDragSource: NSViewRepresentable {
    let url: URL

    func makeNSView(context: Context) -> DragSourceView {
        let view = DragSourceView()
        view.url = url
        return view
    }

    func updateNSView(_ view: DragSourceView, context: Context) { view.url = url }
}

final class DragSourceView: NSView, NSDraggingSource {
    var url: URL?

    override var mouseDownCanMoveWindow: Bool { false }

    override func resetCursorRects() {
        addCursorRect(bounds, cursor: .openHand)
    }

    override func mouseDown(with event: NSEvent) {
        guard let url else { return }
        // The copied path helps with Command-Shift-G in the file picker.
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(url.path, forType: .string)
        let icon = NSWorkspace.shared.icon(forFile: url.path)
        icon.size = NSSize(width: 64, height: 64)
        let point = convert(event.locationInWindow, from: nil)
        let item = NSDraggingItem(pasteboardWriter: url as NSURL)
        item.setDraggingFrame(NSRect(x: point.x - 32, y: point.y - 32, width: 64, height: 64), contents: icon)
        beginDraggingSession(with: [item], event: event, source: self)
    }

    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        .copy
    }
}

// MARK: - AI Apps screen

struct AIAppsScreen: View {
    let model: AppModel
    let apps: AIAppsModel

    var body: some View {
        Screen(
            "Use NotesCTL in your AI apps",
            message: "Each app gets NotesCTL's tools. None of them needs its own macOS permission."
        ) {
            switch apps.phase {
            case .idle, .loading:
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Looking for AI apps…").font(.system(size: 13)).foregroundStyle(.secondary)
                }
            case .ready, .applying:
                if apps.apps.isEmpty {
                    Text(apps.loadProblem ?? "No supported AI apps were found on this Mac. You can connect one later with notesctl mcp install.")
                        .font(.system(size: 13))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                } else {
                    Card {
                        VStack(spacing: 0) {
                            ForEach(apps.apps) { app in
                                if app.id != apps.apps.first?.id {
                                    Divider().padding(.leading, 56)
                                }
                                AIAppRow(app: app, isCovered: apps.isCovered(app), isEnabled: !apps.isApplying) { isOn in
                                    apps.setOn(app.id, isOn)
                                }
                            }
                        }
                    }
                }
            }
        } leading: {
            SecondaryButton("Skip for Now") { model.finish(.aiApps, done: false) }
                .disabled(apps.isApplying)
        } trailing: {
            PrimaryButton(apps.primaryTitle, isEnabled: apps.phase == .ready) { apps.apply() }
        }
    }
}

struct AIAppRow: View {
    let app: AIApp
    let isCovered: Bool
    let isEnabled: Bool
    let setOn: (Bool) -> Void

    var body: some View {
        HStack(spacing: 12) {
            AppIconView(bundleID: app.bundleID)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(app.name).font(.system(size: 13, weight: .semibold))
                    if app.recommended {
                        Text("Recommended")
                            .font(.system(size: 10, weight: .semibold))
                            .foregroundStyle(Color.notesGoldText)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 1)
                            .background { Capsule().fill(Color.notesGold.opacity(0.16)) }
                    }
                }
                detail
                    .font(.system(size: 12))
                    .lineLimit(2)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 8)
            outcomeGlyph
            Toggle("Connect \(app.name)", isOn: Binding(get: { app.isOn && !isCovered }, set: setOn))
                .toggleStyle(.switch)
                .tint(Color.notesGold)
                .labelsHidden()
                .controlSize(.small)
                .disabled(!isEnabled || isCovered)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
    }

    @ViewBuilder private var detail: some View {
        switch app.outcome {
        case .failed(let message):
            Text(message).foregroundStyle(.red)
        case .connected(let note):
            Text(note.map { "Connected. \($0)" } ?? "Connected.").foregroundStyle(.secondary)
        case .disconnected:
            Text("Disconnected.").foregroundStyle(.secondary)
        default:
            if isCovered {
                Text("Included with NotesCTL in ChatGPT.").foregroundStyle(.secondary)
            } else if app.stale {
                Text("Connected to an older NotesCTL. Turn on to update it.").foregroundStyle(.secondary)
            } else if app.turnedOff {
                Text("Connected, but turned off in \(app.name)'s MCP settings.").foregroundStyle(.secondary)
            } else if app.configured {
                Text("Connected.").foregroundStyle(.secondary)
            } else {
                Text(app.detail).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder private var outcomeGlyph: some View {
        switch app.outcome {
        case .working:
            ProgressView().controlSize(.small)
        case .connected:
            Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
        case .failed:
            Image(systemName: "exclamationmark.circle.fill").foregroundStyle(.red)
        default:
            EmptyView()
        }
    }
}

/// An app's real icon, or Terminal's for command-line tools.
struct AppIconView: View {
    let bundleID: String?

    var body: some View {
        Image(nsImage: bundleID.flatMap(applicationIcon(bundleID:))
            ?? applicationIcon(bundleID: "com.apple.Terminal")
            ?? NSImage(size: NSSize(width: 32, height: 32)))
            .resizable()
            .frame(width: 32, height: 32)
            .accessibilityHidden(true)
    }
}

// MARK: - Done screen

struct DoneScreen: View {
    let model: AppModel
    @State private var copied = false

    private var ready: Bool { model.permissions.fullDiskAccess == .allowed }

    private var command: String {
        let options = model.options
        let executable = options.cli == options.home.appendingPathComponent(".local/bin/notesctl")
            ? "notesctl"
            : "'" + options.cli.path.replacingOccurrences(of: "'", with: "'\\''") + "'"
        return executable + " recent --limit 5"
    }

    var body: some View {
        Screen(
            ready ? "NotesCTL is ready" : "Almost done",
            message: ready
                ? "Here's where to start."
                : "NotesCTL can't read your notes until NotesCTL Capability Host has Full Disk Access."
        ) {
            VStack(alignment: .leading, spacing: 18) {
                if !ready {
                    DoneItem(symbol: "internaldrive", title: "Give NotesCTL Full Disk Access",
                             detail: "Go back to Permissions, or run notesctl onboard later.") {
                        Button("Go Back") { model.show(.permissions) }
                    }
                }
                if model.aiApps?.pluginConnected == true {
                    DoneItem(symbol: "sidebar.left", title: "Open Notes in ChatGPT's sidebar",
                             detail: "Start a new chat, then choose Notes in the sidebar.") {
                        Button("Open ChatGPT") { openChatGPT() }
                    }
                } else if let names = model.aiApps?.connectedNames, !names.isEmpty {
                    DoneItem(symbol: "bubble.left.and.bubble.right", title: "Ask your AI apps about your notes",
                             detail: "Start a new conversation in \(names.formatted(.list(type: .and))).") {
                        EmptyView()
                    }
                }
                DoneItem(symbol: "terminal", title: "Try it in Terminal",
                         detail: "Open a new Terminal window and run:") {
                    EmptyView()
                } below: {
                    HStack(spacing: 8) {
                        Text(command)
                            .font(.system(size: 12, design: .monospaced))
                            .textSelection(.enabled)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 5)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background {
                                RoundedRectangle(cornerRadius: 6, style: .continuous)
                                    .fill(Color(nsColor: .quaternarySystemFill))
                            }
                        Button(copied ? "Copied" : "Copy") {
                            copyToPasteboard(command)
                            copied = true
                        }
                    }
                }
                DoneItem(symbol: "book", title: "Read the guide",
                         detail: "Commands, examples, and tips for your AI apps.") {
                    Button("Open Guide") { NSWorkspace.shared.open(guideURL) }
                }
            }
        } leading: {
            EmptyView()
        } trailing: {
            PrimaryButton("Done") { NSApp.terminate(nil) }
        }
    }

    private func openChatGPT() {
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: chatGPTBundleID) else { return }
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration())
    }
}

struct DoneItem<Action: View, Below: View>: View {
    let symbol: String
    let title: String
    let detail: String
    let action: Action
    let below: Below

    init(symbol: String, title: String, detail: String,
         @ViewBuilder action: () -> Action,
         @ViewBuilder below: () -> Below = { EmptyView() }) {
        self.symbol = symbol
        self.title = title
        self.detail = detail
        self.action = action()
        self.below = below()
    }

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: symbol)
                .font(.system(size: 18))
                .foregroundStyle(Color.notesGold)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 6) {
                HStack(alignment: .center, spacing: 8) {
                    VStack(alignment: .leading, spacing: 1) {
                        Text(title).font(.system(size: 13, weight: .semibold))
                        Text(detail).font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 8)
                    action
                }
                below
            }
        }
    }
}

// MARK: - Root

struct RootView: View {
    let model: AppModel

    var body: some View {
        HStack(spacing: 0) {
            SidebarView(model: model)
                .frame(width: 220)
                .frame(maxHeight: .infinity)
                .background { SidebarBackground() }
            Divider()
            screen
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .overlay {
                    if model.uninstall == .running {
                        ZStack {
                            Rectangle().fill(.background.opacity(0.85))
                            VStack(spacing: 10) {
                                ProgressView()
                                Text("Removing NotesCTL…").font(.system(size: 13)).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
        }
        .frame(width: 760, height: 540)
        .ignoresSafeArea()
        .alert("Uninstall NotesCTL?", isPresented: uninstallBinding(.confirming)) {
            Button("Uninstall", role: .destructive) { model.runUninstall() }
            Button("Cancel", role: .cancel) { model.uninstall = .idle }
        } message: {
            Text("This removes the notesctl command, NotesCTL Capability Host and its background services, and NotesCTL's settings, and disconnects NotesCTL from your AI apps. Your notes, saved Markdown templates, and paragraph links stay.")
        }
        .alert(uninstallResultTitle, isPresented: uninstallResultBinding) {
            Button("OK") { model.uninstallAcknowledged() }
        } message: {
            if case .failed(let message) = model.uninstall {
                Text("\(message) The log is in ~/Library/Logs/NotesCTL/installer.log.")
            } else {
                Text("To remove NotesCTL Capability Host from Full Disk Access too, select it in System Settings and click the minus button.")
            }
        }
    }

    @ViewBuilder private var screen: some View {
        switch model.current {
        case .permissions:
            PermissionsScreen(model: model, permissions: model.permissions)
        case .aiApps:
            if let apps = model.aiApps { AIAppsScreen(model: model, apps: apps) }
        case .done:
            DoneScreen(model: model)
        }
    }

    private func uninstallBinding(_ stage: AppModel.Uninstall) -> Binding<Bool> {
        Binding(get: { model.uninstall == stage }, set: { if !$0 && model.uninstall == stage { model.uninstall = .idle } })
    }

    private var uninstallResultTitle: String {
        if case .failed = model.uninstall { return "NotesCTL couldn't be removed completely" }
        return "NotesCTL was removed"
    }

    private var uninstallResultBinding: Binding<Bool> {
        Binding(
            get: {
                switch model.uninstall {
                case .finished, .failed: true
                default: false
                }
            },
            set: { _ in }
        )
    }
}

// MARK: - App delegate

@MainActor final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuItemValidation {
    private let options = LaunchOptions.current()
    private var model: AppModel!
    private var window: NSWindow!
    private var keyMonitor: Any?

    private let appName = "NotesCTL"

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        // `-AppleInterfaceStyle Dark|Light` on the command line previews one appearance.
        let arguments = CommandLine.arguments
        if let index = arguments.firstIndex(of: "-AppleInterfaceStyle"), index + 1 < arguments.count {
            NSApp.appearance = NSAppearance(named: arguments[index + 1] == "Dark" ? .darkAqua : .aqua)
        }
        model = AppModel(options: options)
        NSApp.applicationIconImage = model.icon
        NSApp.mainMenu = makeMainMenu()

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 760, height: 540),
            styleMask: [.titled, .closable, .miniaturizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        window.title = "NotesCTL Setup"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isMovableByWindowBackground = true
        window.delegate = self
        // The content runs under the transparent title bar, so the frame is the
        // whole 760 x 540; the hosting view must not grow the window by a title bar.
        let hostingView = NSHostingView(rootView: RootView(model: model))
        hostingView.sizingOptions = []
        window.contentView = hostingView
        window.setFrame(NSRect(x: 0, y: 0, width: 760, height: 540), display: false)
        window.center()
        model.permissions.window = window
        window.makeKeyAndOrderFront(nil)

        // Escape closes the window, like ⌘W, unless a sheet is up or work is running.
        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self, event.keyCode == 53, event.window === self.window, self.window.attachedSheet == nil else {
                return event
            }
            self.window.performClose(nil)
            return nil
        }
        model.begin()
        trackBusy()
        if ProcessInfo.processInfo.environment["NOTESCTL_SETUP_BACKGROUND"] != "1" {
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    /// Disables the close button while connecting or uninstalling.
    private func trackBusy() {
        let busy = withObservationTracking {
            model.isBusy
        } onChange: { [weak self] in
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.trackBusy() } }
        }
        window.standardWindowButton(.closeButton)?.isEnabled = !busy
    }

    // Closing the only window ends the app: it has no other window to return to.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        model?.isBusy == true ? .terminateCancel : .terminateNow
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if model.isBusy { NSSound.beep() }
        return !model.isBusy
    }

    func windowDidBecomeKey(_ notification: Notification) { model?.permissions.windowBecameKey() }
    func windowDidResignKey(_ notification: Notification) { model?.permissions.windowResignedKey() }

    func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        switch menuItem.action {
        case #selector(uninstall(_:)): model.canUninstall && model.uninstall == .idle
        case #selector(quit(_:)), #selector(closeWindow(_:)): !model.isBusy
        default: true
        }
    }

    @objc func showAbout(_ sender: Any?) {
        NSApp.orderFrontStandardAboutPanel(options: [
            .applicationName: "NotesCTL",
            .applicationVersion: notesCTLVersion,
            .version: "",
            .applicationIcon: model.icon,
        ])
    }

    @objc func uninstall(_ sender: Any?) { model.uninstall = .confirming }
    @objc func quit(_ sender: Any?) { NSApp.terminate(sender) }
    @objc func closeWindow(_ sender: Any?) { window.performClose(sender) }

    private func makeMainMenu() -> NSMenu {
        let main = NSMenu()
        func submenu(_ title: String, _ items: [NSMenuItem]) -> NSMenu {
            let menu = NSMenu(title: title)
            items.forEach(menu.addItem)
            let holder = NSMenuItem()
            holder.submenu = menu
            main.addItem(holder)
            return menu
        }
        func item(_ title: String, _ action: Selector, _ key: String = "", target: AnyObject? = nil,
                  modifiers: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.target = target
            item.keyEquivalentModifierMask = modifiers
            return item
        }
        _ = submenu(appName, [
            item("About NotesCTL", #selector(showAbout(_:)), target: self),
            .separator(),
            item("Uninstall NotesCTL…", #selector(uninstall(_:)), target: self),
            .separator(),
            item("Hide \(appName)", #selector(NSApplication.hide(_:)), "h"),
            item("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", modifiers: [.command, .option]),
            item("Show All", #selector(NSApplication.unhideAllApplications(_:))),
            .separator(),
            item("Quit \(appName)", #selector(quit(_:)), "q", target: self),
        ])
        _ = submenu("Edit", [
            item("Copy", #selector(NSText.copy(_:)), "c"),
            item("Select All", #selector(NSText.selectAll(_:)), "a"),
        ])
        let windowMenu = submenu("Window", [
            item("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
            item("Close", #selector(closeWindow(_:)), "w", target: self),
        ])
        NSApp.windowsMenu = windowMenu
        return main
    }
}

// MARK: - Entry

if CommandLine.arguments.contains("--help") || CommandLine.arguments.contains("-h") {
    print(usageText)
    exit(0)
}

MainActor.assumeIsolated {
    let application = NSApplication.shared
    let delegate = AppDelegate()
    application.delegate = delegate
    withExtendedLifetime(delegate) { application.run() }
}

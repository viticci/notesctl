import AppKit
import CoreServices
import Darwin
import Foundation
import MachO
import Security
import Speech

private let archiveDescriptor: Int32 = 198
private let archiveFDEnvironment = "NOTESCTL_CAPABILITY_ARCHIVE_FD"
private let hostCDHashEnvironment = "NOTESCTL_CAPABILITY_HOST_CDHASH"
private let runtimeEnvironment = "NOTESCTL_CAPABILITY_RUNTIME"
// A sealed bundle cannot be patched per account, so a release stores these
// sentinels instead of one person's paths: "bundled" names the Python runtime
// inside this app, and "portable-user" derives the path from the account's
// home folder. Source builds with a custom PREFIX keep absolute paths.
private let bundledSentinel = "bundled"
private let portableUserSentinel = "portable-user"
#if CAPABILITY_HOST
private let hostActiveEnvironment = "NOTESCTL_CAPABILITY_HOST_ACTIVE"
private let hostAppEnvironment = "NOTESCTL_CAPABILITY_HOST_APP"
#endif
#if LINK_SERVICE
private let expectedScheme = "notesctl"
private let expectedHost = "paragraph"
private let maxLogBytes: UInt64 = 1_048_576
private let brokerSocketEnvironment = "NOTESCTL_READ_BROKER_SOCKET"
private let resolverMarkerEnvironment = "NOTESCTL_RESOLVER_ACTIVE_MARKER"
#endif

/// The account's home folder, from the user database. Foundation's
/// homeDirectoryForCurrentUser obeys CFFIXED_USER_HOME, which whoever starts
/// this app could set to move the socket and the Notes database it opens.
private let accountHome: URL = {
    guard let entry = getpwuid(getuid()), let directory = entry.pointee.pw_dir else { exit(78) }
    return URL(fileURLWithPath: String(cString: directory), isDirectory: true)
}()

/// The account's private temporary folder, which a caller cannot choose.
private func accountTemporaryDirectory() -> String? {
    var buffer = [CChar](repeating: 0, count: Int(PATH_MAX))
    guard confstr(_CS_DARWIN_USER_TEMP_DIR, &buffer, buffer.count) > 0 else { return nil }
    return String(cString: buffer)
}

private struct VerifiedHost {
    let cdHash: String
    let runtimePath: String?
    let appPath: String
}

private func signingCDHash(_ code: SecStaticCode) -> Data? {
    var information: CFDictionary?
    guard SecCodeCopySigningInformation(
        code,
        SecCSFlags(rawValue: kSecCSSigningInformation),
        &information
    ) == errSecSuccess,
          let information,
          let value = (information as NSDictionary)[kSecCodeInfoUnique] as? Data,
          value.count == 20
    else { return nil }
    return value
}

private func runningCDHash() -> Data? {
    var dynamicCode: SecCode?
    guard SecCodeCopySelf([], &dynamicCode) == errSecSuccess,
          let dynamicCode
    else { return nil }
    // Security.framework documents that signing-information APIs accept a
    // dynamic SecCode and bind it to the already-running process identity.
    let dynamicAsStatic = unsafeBitCast(dynamicCode, to: SecStaticCode.self)
    return signingCDHash(dynamicAsStatic)
}

private let launchedCDHash = runningCDHash()

private func canonicalPath(_ url: URL) -> String? {
    url.withUnsafeFileSystemRepresentation { suppliedPath in
        guard let suppliedPath, let resolvedPath = Darwin.realpath(suppliedPath, nil)
        else { return nil }
        defer { free(resolvedPath) }
        return String(cString: resolvedPath)
    }
}

private func verifiedRunningHost() -> VerifiedHost? {
    guard let runningHash = launchedCDHash,
          let canonicalAppPath = canonicalPath(Bundle.main.bundleURL)
    else { return nil }
    let canonicalApp = URL(fileURLWithPath: canonicalAppPath, isDirectory: true)
    var staticCode: SecStaticCode?
    guard SecStaticCodeCreateWithPath(
        canonicalApp as CFURL,
        [],
        &staticCode
    ) == errSecSuccess, let staticCode else { return nil }
    let validationFlags = SecCSFlags(rawValue:
        kSecCSCheckAllArchitectures | kSecCSStrictValidate | kSecCSCheckNestedCode
    )
    guard SecStaticCodeCheckValidity(staticCode, validationFlags, nil) == errSecSuccess,
          signingCDHash(staticCode) == runningHash,
          let resourceURL = Bundle.main.resourceURL,
          let resourcePath = canonicalPath(resourceURL)
    else { return nil }
#if CAPABILITY_HOST
    let runtimeURL = URL(fileURLWithPath: resourcePath, isDirectory: true)
        .appendingPathComponent("CapabilityRuntime", isDirectory: true)
    guard let canonicalRuntimePath = canonicalPath(runtimeURL) else { return nil }
    var isDirectory: ObjCBool = false
    guard FileManager.default.fileExists(atPath: canonicalRuntimePath, isDirectory: &isDirectory),
          isDirectory.boolValue
    else { return nil }
    let runtimePath: String? = canonicalRuntimePath
#else
    let runtimePath: String? = nil
#endif
    return VerifiedHost(
        cdHash: runningHash.map { String(format: "%02x", $0) }.joined(),
        runtimePath: runtimePath,
        appPath: canonicalAppPath
    )
}

private func safeEnvironment(for host: VerifiedHost) -> [String: String] {
    let inherited = ProcessInfo.processInfo.environment
    var environment = [
        "HOME": accountHome.path,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        archiveFDEnvironment: String(archiveDescriptor),
        hostCDHashEnvironment: host.cdHash,
    ]
    if let runtimePath = host.runtimePath {
        environment[runtimeEnvironment] = runtimePath
    }
#if CAPABILITY_HOST
    environment[hostActiveEnvironment] = "1"
    environment[hostAppEnvironment] = host.appPath
#endif
#if LINK_SERVICE
    if let socketPath = expandedPath(
        resourceText("notesctl-read-broker-socket-path"),
        accountSupportName: "read-broker.sock"
    ) {
        environment[brokerSocketEnvironment] = socketPath
    }
    if let markerPath = expandedPath(
        resourceText("notesctl-resolver-active-marker-path"),
        accountSupportName: "resolver-active"
    ) {
        environment[resolverMarkerEnvironment] = markerPath
    }
#endif
    if let temporary = accountTemporaryDirectory() {
        environment["TMPDIR"] = temporary
    }
    for key in ["LANG", "LC_ALL", "USER", "LOGNAME"] {
        if let value = inherited[key] { environment[key] = value }
    }
    return environment
}

#if CAPABILITY_HOST
private func canReadNotesStore() -> Bool {
    let store = accountHome
        .appendingPathComponent("Library/Group Containers/group.com.apple.notes/NoteStore.sqlite")
    do {
        let handle = try FileHandle(forReadingFrom: store)
        defer { try? handle.close() }
        _ = try handle.read(upToCount: 1)
        return true
    } catch {
        return false
    }
}

private func speechAuthorizationStatus() -> String {
    switch SFSpeechRecognizer.authorizationStatus() {
    case .authorized: return "authorized"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "notDetermined"
    @unknown default: return "unknown"
    }
}

private func notesIsRunning() -> Bool {
    !NSRunningApplication.runningApplications(
        withBundleIdentifier: "com.apple.Notes"
    ).isEmpty
}

@discardableResult
private func launchNotesWithoutActivation() -> Bool {
    guard let url = NSWorkspace.shared.urlForApplication(
        withBundleIdentifier: "com.apple.Notes"
    ) else { return false }
    let configuration = NSWorkspace.OpenConfiguration()
    configuration.activates = false
    configuration.createsNewApplicationInstance = false
    let semaphore = DispatchSemaphore(value: 0)
    var launched = false
    NSWorkspace.shared.openApplication(at: url, configuration: configuration) {
        application, _error in
        launched = application != nil
        semaphore.signal()
    }
    guard semaphore.wait(timeout: .now() + 10) == .success else { return false }
    return launched
}

private func waitForNotesToRun(timeout: TimeInterval = 5) -> Bool {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if notesIsRunning() { return true }
        Thread.sleep(forTimeInterval: 0.1)
    }
    return notesIsRunning()
}

private func automationAuthorizationStatus(askUser: Bool) -> String {
    if !notesIsRunning() {
        guard askUser, launchNotesWithoutActivation(), waitForNotesToRun() else {
            return "targetNotRunning"
        }
    }
    let target = NSAppleEventDescriptor(bundleIdentifier: "com.apple.Notes")
    let result = AEDeterminePermissionToAutomateTarget(
        target.aeDesc,
        typeWildCard,
        typeWildCard,
        askUser
    )
    switch result {
    case noErr: return "authorized"
    case OSStatus(errAEEventWouldRequireUserConsent): return "notDetermined"
    case OSStatus(errAEEventNotPermitted): return "denied"
    case OSStatus(procNotFound): return "targetNotRunning"
    default: return "error:\(result)"
    }
}

private func emitPermissionStatus(automation: String? = nil, speech: String? = nil) {
    let payload: [String: Any] = [
        "status": "ok",
        "fullDiskAccess": canReadNotesStore() ? "authorized" : "denied",
        "automation": automation ?? automationAuthorizationStatus(askUser: false),
        "speechRecognition": speech ?? speechAuthorizationStatus(),
        "automationTarget": "com.apple.Notes",
    ]
    guard JSONSerialization.isValidJSONObject(payload),
          let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
          let output = String(data: data, encoding: .utf8)
    else { exit(70) }
    print(output)
}

private func requestSpeechAuthorization() -> String {
    if SFSpeechRecognizer.authorizationStatus() != .notDetermined {
        return speechAuthorizationStatus()
    }
    let semaphore = DispatchSemaphore(value: 0)
    var result = "unknown"
    SFSpeechRecognizer.requestAuthorization { status in
        switch status {
        case .authorized: result = "authorized"
        case .denied: result = "denied"
        case .restricted: result = "restricted"
        case .notDetermined: result = "notDetermined"
        @unknown default: result = "unknown"
        }
        semaphore.signal()
    }
    if semaphore.wait(timeout: .now() + 300) == .timedOut {
        return "timedOut"
    }
    return result
}
#endif

// CFFIXED_USER_HOME would move Foundation's home folder (and its preferences)
// to a folder the caller chose; refuse to run with it.
if ProcessInfo.processInfo.environment["CFFIXED_USER_HOME"] != nil {
    exit(64)
}

let initialArguments = Array(CommandLine.arguments.dropFirst())
#if CAPABILITY_HOST
if initialArguments == ["--probe-full-disk-access"] {
    exit(canReadNotesStore() ? 0 : 2)
}
if initialArguments == ["--permission-status"] {
    emitPermissionStatus()
    exit(0)
}
if initialArguments == ["--request-automation"] {
    let status = automationAuthorizationStatus(askUser: true)
    emitPermissionStatus(automation: status)
    exit(status == "authorized" ? 0 : 2)
}
if initialArguments == ["--request-speech-recognition"] {
    let status = requestSpeechAuthorization()
    emitPermissionStatus(speech: status)
    exit(status == "authorized" ? 0 : 2)
}
#endif
#if LINK_SERVICE
if [
    "--probe-full-disk-access",
    "--permission-status",
    "--request-automation",
    "--request-speech-recognition",
    "--run-read-broker",
].contains(initialArguments.first ?? "") {
    exit(64)
}
#endif
#if NOTESCTL_TESTING
if initialArguments.count == 3,
   initialArguments[0] == "--test-verify-running-host" {
    let ready = URL(fileURLWithPath: initialArguments[1])
    let resume = URL(fileURLWithPath: initialArguments[2])
    try? Data("ready".utf8).write(to: ready, options: .atomic)
    let deadline = Date().addingTimeInterval(10)
    while Date() < deadline && !FileManager.default.fileExists(atPath: resume.path) {
        Thread.sleep(forTimeInterval: 0.01)
    }
    guard FileManager.default.fileExists(atPath: resume.path) else { exit(70) }
    exit(verifiedRunningHost() == nil ? 65 : 0)
}
#endif

private func embeddedArchive() -> UnsafeRawBufferPointer? {
    guard let header = _dyld_get_image_header(0) else { return nil }
    let header64 = UnsafeRawPointer(header).assumingMemoryBound(to: mach_header_64.self)
    var size: UInt = 0
    guard let bytes = getsectiondata(header64, "__TEXT", "__nctl_pyz", &size), size > 0
    else { return nil }
    return UnsafeRawBufferPointer(start: bytes, count: Int(size))
}

private func materializeArchive() -> Int32? {
    guard let archive = embeddedArchive(), let base = archive.baseAddress else { return nil }
    var template = Array("/private/tmp/notesctl-runtime.XXXXXX".utf8CString)
    var descriptor = template.withUnsafeMutableBufferPointer { buffer -> Int32 in
        guard let name = buffer.baseAddress else { return -1 }
        let result = mkstemp(name)
        if result >= 0 { _ = unlink(name) }
        return result
    }
    guard descriptor >= 0 else { return nil }
    if descriptor == archiveDescriptor {
        let moved = fcntl(descriptor, F_DUPFD_CLOEXEC, archiveDescriptor + 1)
        close(descriptor)
        descriptor = moved
    }
    guard descriptor >= 0,
          fchmod(descriptor, 0o600) == 0,
          fcntl(descriptor, F_SETFD, FD_CLOEXEC) == 0
    else {
        if descriptor >= 0 { close(descriptor) }
        return nil
    }
    var offset = 0
    while offset < archive.count {
        let count = write(descriptor, base.advanced(by: offset), archive.count - offset)
        if count < 0 && errno == EINTR { continue }
        guard count > 0 else {
            close(descriptor)
            return nil
        }
        offset += count
    }
    var metadata = stat()
    guard lseek(descriptor, 0, SEEK_SET) == 0,
          fstat(descriptor, &metadata) == 0,
          (metadata.st_mode & S_IFMT) == S_IFREG,
          metadata.st_nlink == 0,
          metadata.st_size == archive.count
    else {
        close(descriptor)
        return nil
    }
    return descriptor
}

private func spawnArchivedPython(
    pythonPath: String,
    host: VerifiedHost,
    arguments: [String]
) -> pid_t? {
    guard let archive = materializeArchive() else { return nil }
    defer { close(archive) }
    var actions: posix_spawn_file_actions_t? = nil
    var attributes: posix_spawnattr_t? = nil
    guard posix_spawn_file_actions_init(&actions) == 0,
          posix_spawnattr_init(&attributes) == 0
    else { return nil }
    defer {
        posix_spawn_file_actions_destroy(&actions)
        posix_spawnattr_destroy(&attributes)
    }
    var streamActionsReady = true
#if NOTESCTL_TESTING
    streamActionsReady = posix_spawn_file_actions_adddup2(
        &actions, STDIN_FILENO, STDIN_FILENO
    ) == 0 && posix_spawn_file_actions_adddup2(
        &actions, STDOUT_FILENO, STDOUT_FILENO
    ) == 0 && posix_spawn_file_actions_adddup2(
        &actions, STDERR_FILENO, STDERR_FILENO
    ) == 0
#else
    streamActionsReady = posix_spawn_file_actions_addopen(
        &actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0
    ) == 0 && posix_spawn_file_actions_addopen(
        &actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0
    ) == 0 && posix_spawn_file_actions_addopen(
        &actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0
    ) == 0
#endif
    guard streamActionsReady,
          posix_spawn_file_actions_adddup2(&actions, archive, archiveDescriptor) == 0,
          posix_spawn_file_actions_addclose(&actions, archive) == 0
    else { return nil }
    let flags = Int16(POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETPGROUP)
    guard posix_spawnattr_setflags(&attributes, flags) == 0,
          posix_spawnattr_setpgroup(&attributes, 0) == 0
    else { return nil }

    let argumentStrings = [
        pythonPath, "-I", "-S", "/dev/fd/\(archiveDescriptor)",
    ] + arguments
    let environmentStrings = safeEnvironment(for: host)
        .map { "\($0.key)=\($0.value)" }
        .sorted()
    let argumentPointers = argumentStrings.map { strdup($0)! }
    let environmentPointers = environmentStrings.map { strdup($0)! }
    defer {
        argumentPointers.forEach { free($0) }
        environmentPointers.forEach { free($0) }
    }
    var argv: [UnsafeMutablePointer<CChar>?] = argumentPointers.map(Optional.some) + [nil]
    var envp: [UnsafeMutablePointer<CChar>?] = environmentPointers.map(Optional.some) + [nil]
    var pid: pid_t = 0
    let spawnResult = argv.withUnsafeMutableBufferPointer { argvBuffer in
        envp.withUnsafeMutableBufferPointer { envBuffer in
            posix_spawn(
                &pid,
                pythonPath,
                &actions,
                &attributes,
                argvBuffer.baseAddress!,
                envBuffer.baseAddress!
            )
        }
    }
    return spawnResult == 0 ? pid : nil
}

private func waitForChild(_ pid: pid_t) -> Int32 {
    var status: Int32 = 0
    while waitpid(pid, &status, 0) < 0 {
        if errno == EINTR { continue }
        return 70
    }
    let signalNumber = status & 0x7f
    if signalNumber == 0 { return (status >> 8) & 0xff }
    return 128 + signalNumber
}

private func runPythonService(
    pythonPath: String,
    host: VerifiedHost,
    launcherArguments: [String]
) -> Never {
    guard let pid = spawnArchivedPython(
        pythonPath: pythonPath,
        host: host,
        arguments: launcherArguments
    ) else { exit(70) }
    signal(SIGTERM, SIG_IGN)
    signal(SIGINT, SIG_IGN)
    let terminationSignal = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global())
    let interruptSignal = DispatchSource.makeSignalSource(signal: SIGINT, queue: .global())
    terminationSignal.setEventHandler { _ = kill(-pid, SIGTERM) }
    interruptSignal.setEventHandler { _ = kill(-pid, SIGINT) }
    terminationSignal.resume()
    interruptSignal.resume()
    let status = waitForChild(pid)
    terminationSignal.cancel()
    interruptSignal.cancel()
    exit(status)
}

private func resourceText(_ name: String) -> String? {
    guard let url = Bundle.main.url(forResource: name, withExtension: nil),
          let value = try? String(contentsOf: url, encoding: .utf8)
    else { return nil }
    let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

/// Expands "portable-user" to ~/Library/Application Support/NotesCTL/<name>,
/// with the home folder from the account record, never $HOME.
private func expandedPath(_ value: String?, accountSupportName: String) -> String? {
    guard let value else { return nil }
    guard value == portableUserSentinel else { return value }
    return accountHome
        .appendingPathComponent("Library/Application Support/NotesCTL", isDirectory: true)
        .appendingPathComponent(accountSupportName)
        .path
}

/// Expands "bundled" to the fixed runtime inside the verified app itself.
private func resolvedPython(_ value: String?, appPath: String) -> String? {
    guard let value else { return nil }
    let path = value == bundledSentinel
        ? URL(fileURLWithPath: appPath, isDirectory: true)
            .appendingPathComponent("Contents/MacOS/NotesCTL Python Runtime").path
        : value
    return FileManager.default.isExecutableFile(atPath: path) ? path : nil
}

#if LINK_SERVICE
private func runResolver(arguments: [String]) -> Never {
    guard let host = verifiedRunningHost(),
          arguments == ["--run-resolver", "--port", "9391"],
          let pythonPath = resolvedPython(
              resourceText("notesctl-capability-python-path"), appPath: host.appPath
          )
    else { exit(64) }
    runPythonService(
        pythonPath: pythonPath,
        host: host,
        launcherArguments: ["resolver", "--port", "9391"]
    )
}
#endif

#if CAPABILITY_HOST
private func runReadBroker(arguments: [String]) -> Never {
    guard let host = verifiedRunningHost(),
          let socketPath = expandedPath(
              resourceText("notesctl-read-broker-socket-path"),
              accountSupportName: "read-broker.sock"
          ),
          arguments == ["--run-read-broker", "--socket", socketPath],
          let pythonPath = resolvedPython(
              resourceText("notesctl-capability-python-path"), appPath: host.appPath
          )
    else { exit(64) }
    runPythonService(
        pythonPath: pythonPath,
        host: host,
        launcherArguments: ["broker", "--socket", socketPath]
    )
}
#endif

#if NOTESCTL_TESTING
// Prints how this build expands its sealed path resources; never runs Python.
if initialArguments == ["--test-resolved-resources"] {
    let appPath = canonicalPath(Bundle.main.bundleURL) ?? Bundle.main.bundlePath
    let payload: [String: String] = [
        "python": resolvedPython(
            resourceText("notesctl-capability-python-path"), appPath: appPath
        ) ?? "",
        "socket": expandedPath(
            resourceText("notesctl-read-broker-socket-path"),
            accountSupportName: "read-broker.sock"
        ) ?? "",
        "marker": expandedPath(
            resourceText("notesctl-resolver-active-marker-path"),
            accountSupportName: "resolver-active"
        ) ?? "",
    ]
    guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
    else { exit(70) }
    FileHandle.standardOutput.write(data)
    exit(0)
}
#endif

let commandArguments = Array(CommandLine.arguments.dropFirst())
#if LINK_SERVICE
if commandArguments.first == "--run-resolver" {
    runResolver(arguments: commandArguments)
}
#endif
#if CAPABILITY_HOST
if commandArguments.first == "--run-read-broker" {
    runReadBroker(arguments: commandArguments)
}
exit(64)
#endif

#if LINK_SERVICE
private func validAnchor(from url: URL) -> String? {
    guard url.scheme?.lowercased() == expectedScheme,
          url.host?.lowercased() == expectedHost,
          url.user == nil,
          url.password == nil,
          url.port == nil,
          url.query == nil,
          url.fragment == nil
    else { return nil }
    let components = url.pathComponents.filter { $0 != "/" }
    guard components.count == 1,
          let uuid = UUID(uuidString: components[0])
    else { return nil }
    return uuid.uuidString.uppercased()
}

private func appendLog(anchor: String, exitCode: Int32, category: String) {
    let logs = accountHome
        .appendingPathComponent("Library/Logs/NotesCTL", isDirectory: true)
    try? FileManager.default.createDirectory(
        at: logs,
        withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700]
    )
    let logURL = logs.appendingPathComponent("url-handler.log")
    let timestamp = ISO8601DateFormatter().string(from: Date())
    let line = "\(timestamp) anchor=\(anchor) exit=\(exitCode) category=\(category)\n"
    guard let data = line.data(using: .utf8) else { return }
    let size = (try? logURL.resourceValues(forKeys: [.fileSizeKey]).fileSize).map(UInt64.init) ?? 0
    if !FileManager.default.fileExists(atPath: logURL.path) || size >= maxLogBytes {
        FileManager.default.createFile(
            atPath: logURL.path,
            contents: data,
            attributes: [.posixPermissions: 0o600]
        )
        return
    }
    guard let handle = try? FileHandle(forWritingTo: logURL) else { return }
    defer { try? handle.close() }
    do {
        try handle.seekToEnd()
        try handle.write(contentsOf: data)
    } catch {
        return
    }
}

final class URLHandlerDelegate: NSObject, NSApplicationDelegate {
    private var pending = 0
    private var receivedURL = false

    func applicationWillFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.prohibited)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
            guard let self, !self.receivedURL, self.pending == 0 else { return }
            NSApp.terminate(nil)
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        receivedURL = true
        for url in urls {
            handle(url)
        }
        // -terminate: exits at once, so decide only after every URL in this
        // batch had its turn; a bad first URL used to drop the rest.
        if pending == 0 { NSApp.terminate(nil) }
    }

    private func handle(_ url: URL) {
        guard let host = verifiedRunningHost(),
              let anchor = validAnchor(from: url),
              let pythonPath = resolvedPython(
                  resourceText("notesctl-capability-python-path"), appPath: host.appPath
              )
        else {
            NSSound.beep()
            return
        }

        guard let pid = spawnArchivedPython(
            pythonPath: pythonPath,
            host: host,
            arguments: ["url", anchor]
        ) else {
            appendLog(anchor: anchor, exitCode: -1, category: "launch_failed")
            NSSound.beep()
            return
        }
        pending += 1
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let status = waitForChild(pid)
            appendLog(
                anchor: anchor,
                exitCode: status,
                category: status == 0 ? "ok" : "cli_failed"
            )
            DispatchQueue.main.async {
                guard let self else { return }
                self.pending -= 1
                if self.pending == 0 {
                    NSApp.terminate(nil)
                }
            }
        }
    }
}

let app = NSApplication.shared
let delegate = URLHandlerDelegate()
app.delegate = delegate
app.run()
#endif

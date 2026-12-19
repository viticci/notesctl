import AVFoundation
import Foundation
import Speech

// MARK: - JSON output

private func emit(_ object: [String: Any], exitCode: Int32) -> Never {
    guard JSONSerialization.isValidJSONObject(object),
          let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]),
          let line = String(data: data, encoding: .utf8)
    else {
        fputs("{\"status\":\"error\",\"code\":\"transcription_failed\",\"message\":\"Failed to encode response\"}\n", stderr)
        exit(1)
    }
    print(line)
    exit(exitCode)
}

private func emitSuccess(transcript: String, locale: String) -> Never {
    emit(["status": "ok", "transcript": transcript, "locale": locale], exitCode: 0)
}

// MARK: - Errors

private enum TranscribeFailure: Error {
    case badArgs(String)
    case fileNotFound(String)
    case unsupportedAudio(String)
    case assetUnavailable(String)
    case transcriptionFailed(String)
    case timedOut
}

// MARK: - Args

private struct ParsedArgs {
    let audioPath: String
    let localeID: String
}

private func printUsage() {
    print(
        """
        notesctl-transcribe — on-device audio transcription for NotesCTL

        Usage:
          notesctl-transcribe <audio-file-path> [--locale <BCP-47>]

        Options:
          --locale <BCP-47>   Locale for transcription (default: en-US)
          --help, -h            Show this help

        Output:
          Success (exit 0): {"status":"ok","transcript":"...","locale":"en-US"}
          Failure (exit 1): {"status":"error","code":"<code>","message":"..."}

        Error codes:
          bad_args, file_not_found, unsupported_audio, asset_unavailable, transcription_failed
        """
    )
}

private func parseArgs(_ arguments: [String]) throws -> ParsedArgs? {
    var localeID = "en-US"
    var audioPath: String?
    var index = 1

    while index < arguments.count {
        let arg = arguments[index]
        switch arg {
        case "--help", "-h":
            return nil
        case "--locale":
            index += 1
            guard index < arguments.count else {
                throw TranscribeFailure.badArgs("Missing value for --locale")
            }
            localeID = arguments[index]
        default:
            if arg.hasPrefix("-") {
                throw TranscribeFailure.badArgs("Unknown option: \(arg)")
            }
            if audioPath != nil {
                throw TranscribeFailure.badArgs("Unexpected argument: \(arg)")
            }
            audioPath = arg
        }
        index += 1
    }

    guard let audioPath else {
        throw TranscribeFailure.badArgs("Missing audio file path")
    }
    return ParsedArgs(audioPath: audioPath, localeID: localeID)
}

// MARK: - Timeout

/// Lets exactly one of the operation and its timer resume the caller.
private final class ResumeGate: @unchecked Sendable {
    private let lock = NSLock()
    private var claimed = false

    func claim() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if claimed { return false }
        claimed = true
        return true
    }
}

/// Run `operation`, or fail with `.timedOut` after `seconds`. The timeout
/// returns at once: a task group waits for its cancelled children, so Speech
/// work that ignores cancellation, or a stalled speech service, used to hold
/// the helper past its own limit until the caller killed it. The caller emits
/// the result and exits, which ends any work still running.
private func withTimeout<T: Sendable>(
    seconds: Double,
    operation: @escaping @Sendable () async throws -> T
) async throws -> T {
    let gate = ResumeGate()
    return try await withCheckedThrowingContinuation { continuation in
        let work = Task {
            do {
                let value = try await operation()
                if gate.claim() { continuation.resume(returning: value) }
            } catch {
                if gate.claim() { continuation.resume(throwing: error) }
            }
        }
        Task {
            try? await Task.sleep(nanoseconds: UInt64(max(0, seconds) * 1_000_000_000))
            if gate.claim() {
                work.cancel()
                continuation.resume(throwing: TranscribeFailure.timedOut)
            }
        }
    }
}

// MARK: - Asset provisioning

private func ensureSpeechAssets(for transcriber: SpeechTranscriber, localeID: String) async throws {
    let status = await AssetInventory.status(forModules: [transcriber])
    switch status {
    case .installed:
        return
    case .unsupported:
        throw TranscribeFailure.assetUnavailable("Speech assets are not supported for locale \(localeID)")
    case .supported, .downloading:
        guard let request = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) else {
            let refreshed = await AssetInventory.status(forModules: [transcriber])
            if refreshed == .installed {
                return
            }
            throw TranscribeFailure.assetUnavailable("Speech language assets are not installed for locale \(localeID)")
        }
        do {
            try await withTimeout(seconds: 45) {
                try await request.downloadAndInstall()
            }
        } catch TranscribeFailure.timedOut {
            throw TranscribeFailure.assetUnavailable("Timed out installing speech assets for locale \(localeID)")
        } catch let failure as TranscribeFailure {
            throw failure
        } catch {
            throw TranscribeFailure.assetUnavailable("Could not install speech assets for locale \(localeID): \(error.localizedDescription)")
        }
        // Transcription needs installed assets; .supported only means downloadable.
        let refreshed = await AssetInventory.status(forModules: [transcriber])
        guard refreshed == .installed else {
            throw TranscribeFailure.assetUnavailable("Speech language assets remain unavailable for locale \(localeID)")
        }
    @unknown default:
        throw TranscribeFailure.assetUnavailable("Unknown speech asset status for locale \(localeID)")
    }
}

// MARK: - Speech API

private func transcribeWithSpeechAnalyzer(fileURL: URL, localeID: String) async throws -> String {
    let locale = Locale(identifier: localeID)
    let transcriber = SpeechTranscriber(locale: locale, preset: .transcription)

    guard SpeechTranscriber.isAvailable else {
        throw TranscribeFailure.assetUnavailable("SpeechTranscriber is not available on this system")
    }

    try await ensureSpeechAssets(for: transcriber, localeID: localeID)

    let audioFile: AVAudioFile
    do {
        audioFile = try AVAudioFile(forReading: fileURL)
    } catch {
        throw TranscribeFailure.unsupportedAudio("Could not read audio file: \(error.localizedDescription)")
    }

    let durationSeconds = Double(audioFile.length) / audioFile.fileFormat.sampleRate
    let timeoutSeconds = min(600, max(60, durationSeconds * 8 + 30))

    return try await withTimeout(seconds: timeoutSeconds) {
        let analyzer = SpeechAnalyzer(modules: [transcriber])

        let collector = Task { () throws -> String in
            var segments: [String] = []
            for try await result in transcriber.results {
                if result.isFinal {
                    let chunk = String(result.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                    if !chunk.isEmpty {
                        segments.append(chunk)
                    }
                }
            }
            return segments.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
        }

        do {
            _ = try await analyzer.analyzeSequence(from: audioFile)
            try await analyzer.finalizeAndFinishThroughEndOfInput()
        } catch {
            await analyzer.cancelAndFinishNow()
            collector.cancel()
            throw TranscribeFailure.transcriptionFailed(error.localizedDescription)
        }

        do {
            return try await collector.value
        } catch {
            if error is CancellationError {
                throw TranscribeFailure.transcriptionFailed("Transcription was cancelled")
            }
            throw TranscribeFailure.transcriptionFailed(error.localizedDescription)
        }
    }
}

// MARK: - Dispatch

private func runTranscription(audioPath: String, localeID: String) async throws -> String {
    let fileURL = URL(fileURLWithPath: audioPath)

    var isDirectory: ObjCBool = false
    guard FileManager.default.fileExists(atPath: audioPath, isDirectory: &isDirectory), !isDirectory.boolValue else {
        throw TranscribeFailure.fileNotFound("Audio file not found: \(audioPath)")
    }

    return try await transcribeWithSpeechAnalyzer(fileURL: fileURL, localeID: localeID)
}

private func failureCodeAndMessage(for error: Error) -> (String, String) {
    if let failure = error as? TranscribeFailure {
        switch failure {
        case .badArgs(let message):
            return ("bad_args", message)
        case .fileNotFound(let message):
            return ("file_not_found", message)
        case .unsupportedAudio(let message):
            return ("unsupported_audio", message)
        case .assetUnavailable(let message):
            return ("asset_unavailable", message)
        case .transcriptionFailed(let message):
            return ("transcription_failed", message)
        case .timedOut:
            return ("transcription_failed", "Transcription timed out")
        }
    }
    return ("transcription_failed", error.localizedDescription)
}

// MARK: - Entry

let semaphore = DispatchSemaphore(value: 0)
var exitStatus: Int32 = 0

Task {
    defer { semaphore.signal() }

    do {
        guard let parsed = try parseArgs(CommandLine.arguments) else {
            printUsage()
            exitStatus = 0
            return
        }

        let transcript = try await runTranscription(audioPath: parsed.audioPath, localeID: parsed.localeID)
        emitSuccess(transcript: transcript, locale: parsed.localeID)
    } catch {
        let (code, message) = failureCodeAndMessage(for: error)
        emit(["status": "error", "code": code, "message": message], exitCode: 1)
    }
}

semaphore.wait()
exit(exitStatus)

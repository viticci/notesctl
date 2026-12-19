"""Source-level regressions for notesctl-transcribe.swift speech asset setup."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


SOURCE = (Path(__file__).parents[1] / "notesctl-transcribe.swift").read_text(encoding="utf-8")


def _function_body(signature: str) -> str:
    start = SOURCE.index(signature)
    opening_brace = SOURCE.index("{", start)
    depth = 0
    for index in range(opening_brace, len(SOURCE)):
        if SOURCE[index] == "{":
            depth += 1
        elif SOURCE[index] == "}":
            depth -= 1
            if depth == 0:
                return SOURCE[opening_brace + 1 : index]
    raise AssertionError(f"unterminated function: {signature}")


def test_asset_download_timeout_and_incomplete_install_report_asset_unavailable():
    provisioning = _function_body("private func ensureSpeechAssets(")
    download = provisioning[provisioning.index("request.downloadAndInstall()") :]
    timeout = download.index("catch TranscribeFailure.timedOut {")

    # The download timeout is an asset failure, not transcription_failed, so it
    # must be caught before the generic TranscribeFailure passthrough.
    assert timeout < download.index("catch let failure as TranscribeFailure {")
    assert download.index("throw TranscribeFailure.assetUnavailable(", timeout) < download.index(
        "catch let failure as TranscribeFailure {"
    )
    # Transcription needs installed assets; .supported only means downloadable.
    assert "guard refreshed == .installed else {" in download
    assert "refreshed == .supported" not in provisioning


_TIMEOUT_HARNESS = r"""
// An operation that ignores cancellation, like Speech work that keeps
// analyzing buffered audio, or a service that never answers.
func stubborn() async -> Int {
    await withCheckedContinuation { continuation in
        DispatchQueue.global().asyncAfter(deadline: .now() + 4) { continuation.resume(returning: 7) }
    }
}

let semaphore = DispatchSemaphore(value: 0)
var status: Int32 = 1
Task {
    defer { semaphore.signal() }
    let quick = try? await withTimeout(seconds: 5) { 3 }
    let start = Date()
    do {
        _ = try await withTimeout(seconds: 0.5) { await stubborn() }
    } catch TranscribeFailure.timedOut {
        let elapsed = Date().timeIntervalSince(start)
        print("timed out after \(elapsed)")
        status = quick == 3 && elapsed < 2 ? 0 : 1
    } catch {
        print("unexpected: \(error)")
    }
}
semaphore.wait()
exit(status)
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="the transcriber is macOS-only")
def test_timeout_returns_without_waiting_for_the_operation(tmp_path):
    # A task group waits for its cancelled children, so a timeout over work
    # that ignores cancellation only fired once that work had finished, and a
    # stalled speech service held the helper until the caller killed it.
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is unavailable")
    failure_start = SOURCE.index("private enum TranscribeFailure")
    failure = SOURCE[failure_start : SOURCE.index("\n}\n", failure_start) + 3]
    timeout = SOURCE[SOURCE.index("// MARK: - Timeout") : SOURCE.index("// MARK: - Asset provisioning")]
    harness = tmp_path / "timeout.swift"
    harness.write_text("import Foundation\n" + failure + timeout + _TIMEOUT_HARNESS, encoding="utf-8")
    binary = tmp_path / "timeout"
    subprocess.run([swiftc, "-O", "-o", binary, harness], check=True)
    result = subprocess.run([binary], capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr

# notesctl-transcribe

`notesctl-transcribe` is a small Swift program that turns one audio file into
text on this Mac with Apple's Speech framework. `notesctl transcribe` runs it
once for each audio attachment in a note. You do not normally run it yourself.

## Requirements

- macOS 26 or later. The helper has no path for earlier releases. NotesCTL is
  tested on macOS Tahoe 26.2 and macOS Golden Gate 27.0.
- Speech Recognition permission for the process that runs the helper. In a
  normal install that is the Capability Host, the signed NotesCTL app that
  holds its macOS permissions, so one grant covers every local agent.
- No Full Disk Access for the helper itself: it reads only the path it is
  given. Finding a recording inside the protected Notes store does need Full
  Disk Access. The Capability Host has it in a normal install. Direct mode, where
  the CLI runs without the Capability Host, needs it on the calling process.
- No network for recognition: audio never leaves the Mac. The first run for a
  locale may download that locale's speech model once.

## Build

`install.sh --from-source` builds the helper. The equivalent manual build:

```bash
NATIVE_ARCH=$(uname -m)
COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"

swiftc -target "$COMMON_MACOS_TARGET" -O \
  -framework Foundation -framework AVFoundation -framework Speech \
  -o notesctl-transcribe notesctl-transcribe.swift
```

## Usage

```bash
notesctl-transcribe <audio-file-path> [--locale <BCP-47>]
notesctl-transcribe --help
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--locale` | `en-US` | BCP-47 locale for recognition |
| `--help`, `-h` | | Print usage and exit 0 |

## Output

The helper prints one JSON object with sorted keys.

Success, exit 0:

```json
{"locale":"en-US","status":"ok","transcript":"hello world"}
```

Failure, exit 1:

```json
{"code":"file_not_found","message":"Audio file not found: /path/to/missing.m4a","status":"error"}
```

| Code | Meaning |
| --- | --- |
| `bad_args` | Missing path, unknown option, extra argument, or `--locale` without a value |
| `file_not_found` | The path does not exist or is a directory |
| `unsupported_audio` | The file exists but cannot be opened as audio |
| `asset_unavailable` | The locale's speech model is unsupported or could not be installed, or on-device recognition is unavailable |
| `transcription_failed` | Recognition failed or ran past its time limit |

## How it transcribes

The helper uses `SpeechAnalyzer` with a `SpeechTranscriber` (`.transcription`
preset):

1. Check `AssetInventory` for the locale's speech model. If it is missing, call
   `downloadAndInstall()` and wait up to 45 seconds. Anything other than
   `installed` afterward is `asset_unavailable`.
2. Open the file with `AVAudioFile` (`unsupported_audio` on failure).
3. Run `analyzeSequence(from:)`, collect the final results, and call
   `finalizeAndFinishThroughEndOfInput()`.
4. Give up after 8 × the audio's duration plus 30 seconds, clamped to 60–600
   seconds (`transcription_failed`).

## How NotesCTL calls it

`notesctl transcribe <note-id-or-uuid>`:

1. Finds every audio attachment in the note, which covers voice recordings and
   audio files such as MP3, and the local file for each. A note with no audio
   attachment is an error.
2. Runs the helper once per attachment with a 600-second process timeout.
3. Returns one result per attachment. `status: "ok"` (exit 0) means every
   attachment succeeded. `partial` means some did and `error` means none did;
   both exit 1.

A per-attachment error carries a helper code from the table above, with the
helper's exit status as `returnCode`, or one of these NotesCTL codes:

| Code | Meaning |
| --- | --- |
| `asset_unavailable` | The recording's file is not on this Mac (`no asset file on disk`) |
| `transcription_timeout` | The helper ran past 600 seconds |
| `helper_launch_failed` | The helper could not start |
| `invalid_helper_response` | The helper printed empty, malformed, or non-object JSON, or a success without a transcript |

```json
{
  "status": "partial",
  "noteId": 123,
  "transcripts": [
    {"status": "ok", "attachment": "<uuid-1>", "transcript": "Hello"},
    {"status": "error", "attachment": "<uuid-2>", "code": "asset_unavailable", "message": "no asset file on disk"}
  ]
}
```

In a normal install, the Capability Host finds each recording and runs the
helper itself, so the recording's path never crosses over from the caller. The
host runs only its own copy at `CapabilityRuntime/bin/notesctl-transcribe`
and verifies its bundle before each launch; see
[sealed native-child execution](architecture.md#sealed-native-child-execution).
Direct mode checks only that the installed helper is an executable file.

Recognition changes nothing, so the host stops it when the caller disconnects,
for example after Control-C in Terminal or a cancelled AI-app request. AI apps
reach it through [`notesctl_transcribe_audio`](mcp.md#transcription).

### Stored transcripts

`notesctl transcribe <note-id-or-uuid> --stored --json` reads the transcript
Notes already made instead of running recognition. It goes through
[`notesctl-private`](private-helper.md#get_transcript), the helper that reads
and writes Notes through Apple's private frameworks, and selects that route
automatically; the helper must be installed. It needs the same Full Disk Access
as above. The result is `{noteId, transcripts}`, with no top-level
`ok`/`partial`/`error` status.

## Smoke test

Run these next to the helper you built:

```bash
./notesctl-transcribe --help
./notesctl-transcribe /nonexistent.m4a   # file_not_found

# Optional live test
say -o /tmp/s.aiff "hello world"
afconvert /tmp/s.aiff /tmp/s.m4a -d aac
./notesctl-transcribe /tmp/s.m4a --locale en-US
```

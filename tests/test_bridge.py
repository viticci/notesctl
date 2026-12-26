import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from notesctl import bridge as bridge_mod
from notesctl.bridge import BridgeError, create_note, html_body

SUPPORTED_ACTIONS = sorted(bridge_mod.REQUIRED_BRIDGE_ACTIONS)


@pytest.fixture(autouse=True)
def force_osascript(monkeypatch):
    # Default: no compiled helper, so create_note uses the osascript fallback.
    bridge_mod.reset_probe_cache()
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: None)
    yield
    bridge_mod.reset_probe_cache()


def test_create_note_requires_title():
    with pytest.raises(BridgeError):
        create_note("", "body")


def test_bridge_available_requires_executable_file(tmp_path, monkeypatch):
    helper = tmp_path / "notesctl-bridge"
    helper.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: helper)

    assert bridge_mod.bridge_available() is False
    helper.chmod(0o755)
    assert bridge_mod.bridge_available() is True


def test_create_note_rejects_too_short_timeout(monkeypatch):
    def fail_run(*_args, **_kwargs):
        raise AssertionError("subprocess should not run")

    monkeypatch.setattr("notesctl.bridge.subprocess.run", fail_run)
    with pytest.raises(BridgeError, match="at least 1s"):
        create_note("Title", "body", timeout=0)


def test_create_note_passes_timeout_to_osascript(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="note-id\n", stderr="")

    monkeypatch.setattr("notesctl.bridge.subprocess.run", fake_run)

    result = create_note("Title", "body", timeout=2)

    assert result.data["automationId"] == "note-id"
    assert result.data["via"] == "osascript"
    assert calls[0][0][:2] == ["osascript", "-e"]
    assert calls[0][1]["timeout"] == 2
    assert calls[0][1]["check"] is False


def test_create_note_rejects_empty_osascript_identifier(monkeypatch):
    monkeypatch.setattr(bridge_mod, "_run_osascript", lambda *_args, **_kwargs: "")

    with pytest.raises(BridgeError, match="no usable note ID"):
        create_note("Title", "body")


def test_create_note_reports_automation_permission_denial(monkeypatch):
    def fake_run(command, **_kwargs):
        return subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="Not authorized to send Apple events to Notes. (-1743)",
        )

    monkeypatch.setattr("notesctl.bridge.subprocess.run", fake_run)

    with pytest.raises(BridgeError, match="notesctl onboard"):
        create_note("Title", "body")


def _version_reply(command) -> subprocess.CompletedProcess:
    reply = {
        "status": "ok",
        "protocolVersion": bridge_mod.BRIDGE_PROTOCOL_VERSION,
        "supportedActions": SUPPORTED_ACTIONS,
    }
    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(reply), stderr="")


def test_create_note_uses_bridge_when_available(monkeypatch):
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))

    def fake_run(command, input=None, **kwargs):
        payload = json.loads(input)
        if payload["action"] == "protocol_version":
            return _version_reply(command)
        assert payload["action"] == "create_note"
        assert payload["title"] == "Hello"
        return subprocess.CompletedProcess(
            command,
            0,
            stdout='{"status":"created","noteId":"x-coredata://abc"}',
            stderr="",
        )

    monkeypatch.setattr("notesctl.bridge.subprocess.run", fake_run)
    result = create_note("Hello", "body")
    assert result.data["via"] == "bridge"
    assert result.data["automationId"] == "x-coredata://abc"


def test_bridge_reports_error_status(monkeypatch):

    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))

    def fake_run(command, input=None, **kwargs):
        payload = json.loads(input)
        if payload["action"] == "protocol_version":
            return _version_reply(command)
        return subprocess.CompletedProcess(
            command,
            1,
            stdout='{"status":"error","code":"not_authorized","message":"Not authorized (-1743)"}',
            stderr="",
        )

    monkeypatch.setattr("notesctl.bridge.subprocess.run", fake_run)
    with pytest.raises(BridgeError, match="notesctl onboard"):
        create_note("Hello", "body")


CHECKED = {"automationId": "NOTE-ID", "modified": 800000000.5, "losses": []}


@pytest.mark.parametrize("action", ["append_note", "prepend_note", "append_html"])
def test_rewrite_sends_the_original_content_and_always_carries_a_revision(monkeypatch, action):
    """The Swift bridge owns HTML escaping, and it never rewrites a note that
    changed after NotesCTL checked its stored content."""
    calls = []
    content = '<p>literal markup</p> & "quotes"\nsecond line\n\nlast paragraph'

    def respond(payload, _timeout):
        calls.append(payload)
        return {"status": "planned" if payload["dryRun"] else "updated", "revisionBefore": "r1"}

    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "_bridge_call", respond)

    result = bridge_mod.rewrite_note(action, content, CHECKED, 7)

    field = "html" if action == "append_html" else "text"
    shared = {"action": action, "id": "NOTE-ID", "checkedModified": 800000000.5, field: content}
    assert calls == [{**shared, "dryRun": True}, {**shared, "dryRun": False, "ifRevision": "r1"}]
    assert result.status == "updated"


@pytest.mark.parametrize(
    ("invoke", "response", "action", "expected"),
    [
        (
            lambda: bridge_mod.create_note("Title", "body"),
            {"status": "updated", "noteId": "note-id"},
            "create_note",
            "created",
        ),
        (
            lambda: bridge_mod.create_note_html("Title", "<p>body</p>"),
            {"status": "updated", "noteId": "note-id"},
            "create_note_html",
            "created",
        ),
        (
            lambda: bridge_mod.move_note("note-id", "Archive"),
            {"status": "created"},
            "move_note",
            "updated",
        ),
        (
            lambda: bridge_mod.delete_note("note-id"),
            {"status": "updated"},
            "delete_note",
            "deleted",
        ),
        (
            lambda: bridge_mod.rewrite_note("append_note", "body", CHECKED, if_revision="r1"),
            {"status": "created"},
            "append_note",
            "updated",
        ),
        (
            lambda: bridge_mod.rewrite_note("prepend_note", "body", CHECKED, if_revision="r1"),
            {"status": "created"},
            "prepend_note",
            "updated",
        ),
        (
            lambda: bridge_mod.rewrite_note("append_html", "body", CHECKED, if_revision="r1"),
            {"status": "created"},
            "append_html",
            "updated",
        ),
        (
            lambda: bridge_mod.create_folder("Folder"),
            {"status": "updated"},
            "create_folder",
            "created",
        ),
    ],
)
def test_bridge_actions_reject_mismatched_success_status(
    monkeypatch, invoke, response, action, expected
):
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "_bridge_call", lambda *_args, **_kwargs: response)

    with pytest.raises(
        BridgeError,
        match=rf"action '{action}'.*expected '{expected}'",
    ):
        invoke()


@pytest.mark.parametrize("note_id", [None, "", "   ", 42, []])
@pytest.mark.parametrize(
    ("invoke", "action"),
    [
        (lambda: bridge_mod.create_note("Title", "body"), "create_note"),
        (
            lambda: bridge_mod.create_note_html("Title", "<p>body</p>"),
            "create_note_html",
        ),
    ],
)
def test_bridge_create_requires_nonempty_string_note_id(
    monkeypatch, invoke, action, note_id
):
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(
        bridge_mod,
        "_bridge_call",
        lambda *_args, **_kwargs: {"status": "created", "noteId": note_id},
    )

    with pytest.raises(
        BridgeError,
        match=rf"action '{action}'.*no usable noteId",
    ):
        invoke()


def test_html_body_escapes_text_and_keeps_blank_lines_and_spaces():
    assert html_body("<Title>", "first\n  two  spaces\n\n\na\tb\n<script>\n") == (
        "<h1>&lt;Title&gt;</h1><div>first</div><div>&nbsp;&nbsp;two &nbsp;spaces</div>"
        "<div><br></div><div><br></div>"
        '<div>a<span style="white-space:pre">\t</span>b</div><div>&lt;script&gt;</div>'
    )


def test_osascript_create_omits_name_property(monkeypatch):
    """Regression: passing name: alongside an <h1> body makes Notes insert the
    title twice. The title must come only from the <h1> in the body HTML."""
    from notesctl.bridge import _osascript_create

    captured = {}

    def fake_run_osascript(script, timeout, arguments=()):
        captured["script"] = script
        captured["arguments"] = arguments
        return "note-id-1"

    monkeypatch.setattr("notesctl.bridge._run_osascript", fake_run_osascript)
    result = _osascript_create("My Title", "body text", None, 10)
    assert result == "note-id-1"
    assert "name:" not in captured["script"]
    assert "<h1>My Title</h1>" in captured["arguments"][0]


def test_osascript_create_passes_text_as_arguments_not_escaped_literals(monkeypatch):
    """AppleScript rejects JSON \\u escapes, so non-ASCII text travels as run arguments."""
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return subprocess.CompletedProcess(command, 0, stdout="note-id-2\n", stderr="")

    monkeypatch.setattr(bridge_mod.subprocess, "run", fake_run)
    assert bridge_mod._osascript_create("Café ☕️", "Grüße\x0c会议", "Réunions", 10) == "note-id-2"
    command = captured["command"]
    script = command[2]
    assert command[:2] == ["osascript", "-e"] and "\\u" not in script
    assert "Café ☕️" in command[3] and "Grüße" in command[3] and command[4] == "Réunions"
    assert "set folderName to item 2 of argv" in script and "count of candidates" in script


def _install_fake_bridge(monkeypatch, responder):
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))

    def fake_run(command, input=None, **kwargs):
        return responder(command, json.loads(input), kwargs)

    monkeypatch.setattr(bridge_mod.subprocess, "run", fake_run)


def _protocol_response(**overrides):
    response = {
        "status": "ok",
        "protocolVersion": bridge_mod.BRIDGE_PROTOCOL_VERSION,
        "supportedActions": SUPPORTED_ACTIONS,
    }
    response.update(overrides)
    return response


def test_bridge_protocol_handshake_is_cached_before_mutations(monkeypatch):
    actions = []

    def responder(command, payload, _kwargs):
        actions.append(payload["action"])
        body = (
            _protocol_response()
            if payload["action"] == "protocol_version"
            else {"status": "updated"}
        )
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(body), stderr=""
        )

    _install_fake_bridge(monkeypatch, responder)

    bridge_mod.rewrite_note("append_note", "one", CHECKED, if_revision="r1")
    bridge_mod.rewrite_note("append_note", "two", CHECKED, if_revision="r2")

    assert actions == ["protocol_version", "append_note", "append_note"]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_protocol_response(protocolVersion=99), "protocol mismatch"),
        (_protocol_response(supportedActions=["append_note"]), "missing required"),
        (
            _protocol_response(supportedActions=list(reversed(SUPPORTED_ACTIONS))),
            "must be sorted",
        ),
        (_protocol_response(supportedActions=None), "sorted array"),
    ],
)
def test_bridge_protocol_mismatch_fails_before_mutation(monkeypatch, response, message):
    actions = []

    def responder(command, payload, _kwargs):
        actions.append(payload["action"])
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(response), stderr=""
        )

    _install_fake_bridge(monkeypatch, responder)

    with pytest.raises(BridgeError, match=message):
        bridge_mod.delete_note("note-1")
    assert actions == ["protocol_version"]


def test_bridge_rejects_non_object_and_nonzero_success_responses(monkeypatch):
    responses = iter(
        [
            subprocess.CompletedProcess([], 0, stdout="[]", stderr=""),
            subprocess.CompletedProcess(
                [], 1, stdout='{"status":"updated"}', stderr=""
            ),
        ]
    )
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))
    monkeypatch.setattr(
        bridge_mod.subprocess, "run", lambda *_args, **_kwargs: next(responses)
    )

    with pytest.raises(BridgeError, match="not an object"):
        bridge_mod._bridge_call_raw({"action": "protocol_version"}, 5)
    with pytest.raises(BridgeError, match="nonzero exit status"):
        bridge_mod._bridge_call_raw({"action": "append_note"}, 5)


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_timed_out_bridge_write_is_marked_indeterminate(monkeypatch, dry_run):
    # Notes can still save after the timeout; a retry would duplicate the note.
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))

    def time_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    monkeypatch.setattr(bridge_mod.subprocess, "run", time_out)
    payload = {"action": "create_note", "title": "T", "body": "B"}
    if dry_run:
        payload["dryRun"] = True

    with pytest.raises(BridgeError, match="timed out") as caught:
        bridge_mod._bridge_call_raw(payload, 5)

    assert (caught.value.response.get("indeterminate") is True) is not dry_run


def test_bridge_wraps_launch_oserror(monkeypatch):
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))

    def fail_run(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(bridge_mod.subprocess, "run", fail_run)
    with pytest.raises(BridgeError, match="could not execute.*Permission denied"):
        bridge_mod._bridge_call_raw({"action": "protocol_version"}, 5)


def test_bridge_rejects_oversized_request_before_subprocess(monkeypatch):
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    monkeypatch.setattr(bridge_mod, "bridge_path", lambda: Path("/tmp/notesctl-bridge"))
    monkeypatch.setattr(
        bridge_mod.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("oversized request reached helper")
        ),
    )

    with pytest.raises(BridgeError, match="byte limit"):
        bridge_mod._bridge_call_raw(
            {"action": "append_note", "text": "x" * bridge_mod.MAX_REQUEST_BYTES},
            5,
        )


_LITERAL_HARNESS = r"""
var controls = ""
for code in 0..<0x20 { controls.unicodeScalars.append(Unicode.Scalar(UInt8(code))) }
controls.unicodeScalars.append(Unicode.Scalar(UInt8(0x7F)))
var log = ""
for index in 0..<2300 { log += "\u{1B}[32mline \(index)\u{1B}[0m\n" }
let cases = [
    "a" + controls + "b\"c\\d\r\ne",
    log,
    "Caf\u{E9} \u{201C}quoted\u{201D} \u{AB}chevrons\u{BB} \u{AC} \u{2028} \u{1F938}",
]
for value in cases {
    var error: NSDictionary?
    let result = NSAppleScript(source: "return " + appleScriptStringLiteral(value))?
        .executeAndReturnError(&error)
    guard error == nil, result?.stringValue == value else {
        print("failed: \(String(describing: error))")
        exit(1)
    }
}
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript is macOS-only")
def test_applescript_literal_round_trips_control_characters(tmp_path):
    # Joining each control character in as `& (character id N) &` overflowed
    # the AppleScript compiler's stack (-2706) at a few thousand of them, so a
    # colored log failed every write. The harness compiles the real function
    # and runs `return <literal>` in-process; it sends no Apple Events.
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is unavailable")
    source = (Path(__file__).parents[1] / "notesctl-bridge.swift").read_text(encoding="utf-8")
    start = source.index("private func appleScriptStringLiteral(")
    function = source[start : source.index("\n}\n", start) + 3]
    harness = tmp_path / "literal.swift"
    harness.write_text("import Foundation\n" + function + _LITERAL_HARNESS, encoding="utf-8")
    binary = tmp_path / "literal"
    subprocess.run([swiftc, "-O", "-o", binary, harness], check=True)
    result = subprocess.run([binary], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


_COMPARABLE_HARNESS = r"""
let expectations: [(String, String)] = [
    ("a&#x27;b", "a'b"),
    ("&amp;#60;", "<"),
    // Notes returns named entities without their semicolon.
    ("R&ampD &ltb&gt &quothi&quot;", "R&D <b> \"hi\""),
    ("R&amp;D &lt;b&gt; &quot;hi&quot;;", "R&D <b> \"hi\""),
    ("&#xD83D; &#99999999999;", "&#xD83D; &#99999999999;"),
    ("<p>Caf\u{E9}</p>  <p>&#x1F938;</p>", "Caf\u{E9} \u{1F938}"),
]
for (input, expected) in expectations where comparableText(input) != expected {
    print("wrong: \(input) -> \(comparableText(input))")
    exit(1)
}
// 840 KB with 60,000 numeric entities and non-ASCII text: a few hundredths
// of a second when linear, about a minute when each entity re-walks it.
let text = String(repeating: "Caff\u{E8} dell&#x27;amico &amp; l&#x27;altro, ", count: 30_000)
let start = Date()
_ = comparableText(text)
let elapsed = Date().timeIntervalSince(start)
if elapsed > 5 {
    print("slow: \(elapsed)")
    exit(1)
}
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="the bridge is macOS-only")
def test_comparable_text_decodes_entities_in_linear_time(tmp_path):
    # Verification of a large apostrophe-heavy public write replaced each
    # numeric entity in place, re-walking the whole non-ASCII string each
    # time, and could outlast the caller's timeout after the write committed.
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is unavailable")
    source = (Path(__file__).parents[1] / "notesctl-bridge.swift").read_text(encoding="utf-8")
    start = source.index("private func comparableText(")
    function = source[start : source.index("\n}\n", start) + 3]
    harness = tmp_path / "comparable.swift"
    harness.write_text("import Foundation\n" + function + _COMPARABLE_HARNESS, encoding="utf-8")
    binary = tmp_path / "comparable"
    subprocess.run([swiftc, "-O", "-o", binary, harness], check=True)
    result = subprocess.run([binary], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr

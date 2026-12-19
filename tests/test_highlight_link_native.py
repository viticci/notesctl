"""Native highlight + inline link routing and protobuf expectations."""

from __future__ import annotations

import json


from notesctl import cli
from notesctl import private as private_mod
from notesctl.notes_proto import decode_note
from tests.proto_builders import build_attribute_run, build_note_store_proto


def test_highlight_cli_routes_to_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult("updated", {"highlight": "Mint", "match": "hello"})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(["--json", "--private", "highlight", "note-1", "Mint", "--match", "hello"])
    assert rc == 0
    assert calls == [
        {"action": "highlight_text", "identifier": "note-1", "color": "Mint", "match": "hello"}
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "updated"
    assert out["highlight"] == "Mint"


def test_link_raw_cli_routes_to_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult("updated", {"linkMode": "raw", "url": "https://example.com"})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(
        ["--json", "--private", "link", "https://example.com", "--id", "note-1", "--mode", "raw"]
    )
    assert rc == 0
    assert calls[0]["action"] == "add_link"
    assert calls[0]["linkMode"] == "raw"
    assert calls[0]["url"] == "https://example.com"


def test_link_hyperlink_cli_routes_to_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult("updated", {"linkMode": "hyperlink", "text": "Apple"})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(
        [
            "--json",
            "--private",
            "link",
            "https://apple.com",
            "--id",
            "note-1",
            "--mode",
            "hyperlink",
            "--text",
            "Apple",
        ]
    )
    assert rc == 0
    assert calls[0] == {
        "action": "add_link",
        "identifier": "note-1",
        "url": "https://apple.com",
        "linkMode": "hyperlink",
        "text": "Apple",
    }


def test_link_note_mode_routes_the_target_note_to_the_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: (
            calls.append(payload) or private_mod.PrivateResult("updated", {"linkMode": "note"})
        ),
    )
    target = "8f0c1a2b-1111-4222-8333-444455556666"

    rc = cli.main(
        ["--json", "--private", "link", "--mode", "note", "--to", target, "--id", "note-1",
         "--after-match", "Related"]
    )

    assert rc == 0
    assert calls == [
        {
            "action": "add_link",
            "identifier": "note-1",
            "linkMode": "note",
            "target": target,
            "afterMatch": "Related",
        }
    ]


def test_link_hyperlink_can_target_one_exact_paragraph(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: (
            calls.append(payload)
            or private_mod.PrivateResult("updated", {"placement": "afterMatch"})
        ),
    )

    rc = cli.main(
        [
            "--json",
            "--private",
            "link",
            "x-apple-reminderkit://REMCDReminder/example",
            "--id",
            "note-1",
            "--mode",
            "hyperlink",
            "--text",
            " ↗︎ Reminder",
            "--after-match",
            "Try Halo app on iOS again",
        ]
    )

    assert rc == 0
    assert calls[0]["afterMatch"] == "Try Halo app on iOS again"
    assert calls[0]["text"] == " ↗︎ Reminder"
    assert json.loads(capsys.readouterr().out)["placement"] == "afterMatch"


def test_highlight_protobuf_field_14_matches_ttemphasis_codes():
    """Decoder highlight names align with TTEmphasis values 1–5 used by the helper."""
    mapping = {1: "Purple", 2: "Pink", 3: "Orange", 4: "Mint", 5: "Blue"}
    for code, name in mapping.items():
        note = decode_note(build_note_store_proto("x", [build_attribute_run(1, highlight=code)]))
        assert note.blocks[0]["runs"][0]["highlight"] == name

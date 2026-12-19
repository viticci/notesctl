"""Native tag mutation routing and protobuf shape expectations."""

from __future__ import annotations

import json


from notesctl import cli
from notesctl import private as private_mod
from notesctl.notes_proto import ATTACHMENT_CHAR, decode_note
from tests.proto_builders import build_attribute_run, build_note_store_proto
from notesctl.store import HASHTAG_UTI


def test_add_tag_cli_routes_to_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult("updated", {"identifier": "note-1", "tags": ["work"]})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(["--json", "--private", "add-tag", "note-1", "work", "projectx"])
    assert rc == 0
    assert calls == [{"action": "add_tags", "identifier": "note-1", "tags": ["work", "projectx"]}]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "updated"
    assert out["tags"] == ["work"]


def test_remove_tag_cli_routes_to_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult("updated", {"identifier": "note-1", "removed": ["work"]})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(["--json", "--private", "remove-tag", "note-1", "#work"])
    assert rc == 0
    assert calls == [{"action": "remove_tags", "identifier": "note-1", "tags": ["work"]}]


def test_hashtag_token_run_matches_fixture_protobuf():
    token_id = "INLINE-TAG-ID"
    text = f"Body line\n{ATTACHMENT_CHAR} "
    runs = [
        build_attribute_run(len("Body line\n"), style_type=None),
        build_attribute_run(1, attachment_id=token_id, attachment_uti=HASHTAG_UTI),
        build_attribute_run(1, style_type=None),
    ]
    note = decode_note(build_note_store_proto(text, runs))
    assert note.token_runs == [{"offset": len("Body line\n"), "uti": HASHTAG_UTI, "identifier": token_id}]

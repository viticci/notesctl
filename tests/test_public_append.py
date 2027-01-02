"""Public append, prepend, and import-markdown --append-* rebuild the whole note from HTML.

Notes.app drops what its HTML cannot hold, so these commands must refuse any note
that holds more than the measured safe set, and leave it alone.
"""

import gzip
import json

import pytest

from fixtures import StoreBuilder
from notesctl import bridge as bridge_mod
from notesctl import cli
import notesctl.notes_proto as notes_proto
from proto_builders import build_attribute_run, build_note_store_proto, encode_varint_field

STORE_ID = "683E6138-0000-4037-AE26-D9114C5A4617"
TAG_UTI = "com.apple.notes.inlinetextattachment.hashtag"
CREATED = 700_000_000.0


def body(*runs):
    """A stored note body from ``(text, formatting)`` runs."""
    text = "".join(run for run, _ in runs)
    blobs = [build_attribute_run(len(run.encode("utf-16-le")) // 2, **style) for run, style in runs]
    return gzip.compress(build_note_store_proto(text, blobs))


# What public create stores: a bold 24-point first line, then body text.
PLAIN = body(("Shopping\n", {"bold": True, "font_size": 24.0}), ("Milk\nEggs", {}))
RICH = body(
    ("Shopping\n", {"bold": True, "font_size": 24.0}),
    ("Milk\n", {"style_type": 103, "checklist_done": True}),
    ("Eggs\n", {"style_type": 103, "checklist_done": False}),
    ("\ufffc", {"attachment_id": "TAG-1", "attachment_uti": TAG_UTI}),
)


@pytest.fixture
def note(tmp_path, monkeypatch):
    """Store one note and record every request that reaches Notes.app."""

    def make(blob):
        builder = StoreBuilder(tmp_path / "NoteStore.sqlite")
        account = builder.add_account(identifier="acct-1")
        folder = builder.add_folder("Notes", account, identifier="folder-notes")
        pk = builder.add_note("Shopping", folder, account, body=blob, identifier="NOTE-UUID", modified=CREATED)
        builder.conn.execute("CREATE TABLE Z_METADATA (Z_UUID TEXT)")
        builder.conn.execute("INSERT INTO Z_METADATA VALUES (?)", (STORE_ID,))
        builder.close()
        monkeypatch.setenv("NOTESCTL_STORE_PATH", str(tmp_path / "NoteStore.sqlite"))
        return f"x-coredata://{STORE_ID}/ICNote/p{pk}"

    sent = []

    def bridge_call(payload, timeout):
        sent.append(payload)
        return {"status": "planned" if payload.get("dryRun") else "updated", "revisionBefore": "automation-v1:aa"}

    monkeypatch.setattr(bridge_mod, "_bridge_call", bridge_call)
    monkeypatch.setattr(bridge_mod, "bridge_available", lambda: True)
    make.sent = sent
    return make


COMMANDS = {
    "append": ["append", "--text", "More", "--id"],
    "prepend": ["prepend", "--text", "More", "--id"],
    "import": ["import-markdown", "--text", "More", "--append-to"],
    "append-title": ["append", "--text", "More", "--title"],
    "import-title": ["import-markdown", "--text", "More", "--append-title"],
}
STEPS = {"plan": ["--dry-run"], "apply": ["--if-revision", "automation-v1:aa"], "unguarded": ["--unguarded"]}
CASES = [
    (command, step)
    for command in COMMANDS
    for step in STEPS
    if step == "unguarded" or not command.endswith("-title")
]


@pytest.mark.parametrize(("command", "step"), CASES)
def test_a_note_with_a_checklist_and_a_tag_is_refused_before_notes_sees_it(command, step, note, capsys):
    target = "Shopping" if command.endswith("-title") else note(RICH)
    if command.endswith("-title"):
        note(RICH)

    assert cli.main([*COMMANDS[command], target, *STEPS[step], "--json"]) == 1

    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "unsupported_note"
    assert "checklist" in error["message"] and "tags" in error["message"]
    assert "compose --mode" in error["message"] and "NOTE-UUID" in error["message"]
    assert note.sent == []


@pytest.mark.parametrize(("command", "step"), CASES)
def test_a_plain_note_is_still_written(command, step, note, capsys):
    automation_id = note(PLAIN)
    target = "Shopping" if command.endswith("-title") else automation_id

    assert cli.main([*COMMANDS[command], target, *STEPS[step], "--json"]) == 0

    assert json.loads(capsys.readouterr().out)["status"] == ("planned" if step == "plan" else "updated")
    # Every request names the exact note and the modification date that was checked,
    # so the helper can refuse when Notes holds newer, unsaved changes.
    assert note.sent and all(
        request["id"] == automation_id and request["checkedModified"] == pytest.approx(CREATED - 978_307_200)
        for request in note.sent
    )


@pytest.mark.parametrize(
    ("runs", "named"),
    [
        ([("A", {"style_type": 0})], "Title"),
        ([("A", {"style_type": 1})], "Heading"),
        ([("A", {"style_type": 4})], "monospaced"),
        ([("A", {"style_type": 77})], "does not recognize"),
        ([("A", {"style_type": 100, "indent": 1})], "indent"),
        ([("A", {"block_quote": True})], "quote"),
        ([("A", {"alignment": 1})], "alignment"),
        ([("A", {"highlight": 9})], "highlight"),
        ([("A", {"superscript": 1})], "superscript"),
        ([("\ufffc", {"attachment_uti": "com.apple.notes.inlinetextattachment.link"})], "note links"),
        ([("\ufffc", {"attachment_uti": "com.apple.notes.inlinetextattachment.dividerline"})], "divider"),
        ([("\ufffc", {"attachment_uti": "public.jpeg"})], "attachments"),
        ([("a\u00a0b", {})], "special spaces"),
        ([('let s = "hi";', {})], "semicolon"),
        ([("one", {"bold": True}), ("\u2028two", {})], "line break"),
        ([("one ", {"style_type": 100}), ("two", {"style_type": 100, "bold": True}), ("\n", {"style_type": 100})], "line break"),
    ],
)
def test_each_unsafe_feature_is_named(runs, named):
    assert any(named in loss for loss in notes_proto.html_rewrite_losses(body(("T\n", {}), *runs)))


def test_unreadable_and_unknown_content_is_refused_not_guessed():
    unknown_field = build_attribute_run(2) + encode_varint_field(15, 1)
    for blob in (None, b"", b"\x1f\x8bbroken", gzip.compress(build_note_store_proto("Hi", [unknown_field])),
                 gzip.compress(build_note_store_proto("Hi there", [build_attribute_run(2)]))):
        assert notes_proto.html_rewrite_losses(blob)


def test_formatting_that_notes_rebuilds_is_allowed():
    assert notes_proto.html_rewrite_losses(PLAIN) == []
    assert notes_proto.html_rewrite_losses(
        body(
            ("👩‍👩‍👧 emoji ", {}),
            ("mix", {"bold": True, "italic": True, "underlined": True, "strikethrough": True}),
            (" z\t  tab\n", {}),
            ("site", {"link": "https://example.com/"}),
            ("\none", {}),
            ("\u2028two\n\n", {}),
            ("b\n", {"style_type": 100}),
            ("n", {"style_type": 102}),
        )
    ) == []


@pytest.mark.parametrize("command", ["import", "import-title"])
def test_appending_markdown_takes_line_breaks(command, note):
    automation_id = note(PLAIN)
    target = "Shopping" if command.endswith("-title") else automation_id
    argv = ["import-markdown", "--text", "one\ntwo", COMMANDS[command][-1], target, "--unguarded", "--json"]

    assert cli.main([*argv, "--line-breaks", "soft"]) == 0

    assert note.sent[-1]["html"] == "<p>one\u2028two</p>"

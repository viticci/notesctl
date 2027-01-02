"""notesctl_show returns valid JSON for a note of any length."""

from __future__ import annotations

import gzip
import json

import pytest

from notesctl.mcp.catalog import TOOLS_BY_NAME
from notesctl.mcp.executor import Executor
from notesctl.mcp.schema import validate_arguments
from notesctl.store import NotesStore
from tests.fixtures import StoreBuilder
from tests.proto_builders import build_attribute_run, build_note_store_proto

SHOW = TOOLS_BY_NAME["notesctl_show"]


def _body(runs: list[tuple[str, dict]]) -> bytes:
    text = "".join(part for part, _ in runs)
    blobs = [build_attribute_run(len(part.encode("utf-16-le")) // 2, **style) for part, style in runs]
    return gzip.compress(build_note_store_proto(text, blobs))


def _lines(count: int, line: str) -> bytes:
    return _body([(line.format(n=n) + "\n", {"style_type": 3}) for n in range(count)])


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    builder = StoreBuilder(tmp_path_factory.mktemp("long") / "NoteStore.sqlite")
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    links = []
    for n in range(200):
        links += [(f"Link {n}", {"style_type": 3, "link": f"https://example.com/articles/{n}/a-fairly-long-address"}),
                  ("\n", {"style_type": 3})]
    bodies = {
        "short": _lines(3, "Short line {n}"),
        # The note from issue #11.
        "reported": _lines(150, "Line {n:03d}: the quick brown fox jumps over the lazy dog again."),
        "links": _body(links),
        "huge": _lines(1500, "Paragraph {n}: caffè \"quoted\" ☕ and more words to fill the page."),
        "one-line": _body([("é" * 60_000, {"style_type": 3})]),
    }
    for name, body in bodies.items():
        builder.add_note(name, folder, account, body=body, identifier=f"note-{name}")
    builder.commit()
    builder.close()
    return builder.path


@pytest.fixture
def call(store, monkeypatch):
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(store))
    executor = Executor()

    def run(tool="notesctl_show", **arguments):
        spec = TOOLS_BY_NAME[tool]
        payload = executor.call_tool(spec, validate_arguments(spec.input_schema, arguments))
        assert payload["succeeded"] and not payload["truncated"] and payload["stdout"] == ""
        assert len(json.dumps(payload["result"], ensure_ascii=False, separators=(",", ":")).encode()) <= 48_000
        return payload["result"]

    yield run
    executor.close()


def _whole(store, name):
    with NotesStore(store) as opened:
        return opened.get_note(f"note-{name}")


def test_a_short_note_is_unchanged(call):
    note = call(note_id="note-short")
    assert "blocks" in note and "body" in note
    assert "omittedFields" not in note and "page" not in note


@pytest.mark.parametrize("name, dropped", [("reported", "body"), ("links", "blocks")])
def test_a_long_note_keeps_its_markdown_and_names_what_was_left_out(call, store, name, dropped):
    whole = _whole(store, name)
    assert len(json.dumps(whole)) > 48_000
    note = call(note_id=f"note-{name}")
    assert note["identifier"] == f"note-{name}" and note["folderIdentifier"] == "folder-notes"
    assert note["markdown"] == whole["markdown"]
    assert dropped in note["omittedFields"]
    assert set(note["omittedFields"]) == set(whole) - set(note)
    assert "page" not in note


def test_markdown_format_leaves_out_the_other_copies(call, store):
    note = call(note_id="note-short", format="markdown")
    assert note["markdown"] == _whole(store, "short")["markdown"]
    assert note["identifier"] == "note-short" and note["folderIdentifier"] == "folder-notes"
    assert not {"blocks", "body", "decodedStrings", "page"} & set(note)


@pytest.mark.parametrize("name", ["huge", "one-line"])
def test_text_over_the_limit_reads_in_full_page_by_page(call, store, name):
    whole = _whole(store, name)["markdown"]
    assert len(whole.encode()) > 48_000
    note = call(note_id=f"note-{name}")
    pages = [note["markdown"]]
    assert note["page"]["offset"] == 0 and note["page"]["totalLength"] == len(whole)
    if name == "huge":
        assert pages[0].endswith("\n")
    while note["page"]["nextOffset"] is not None:
        note = call(note_id=f"note-{name}", offset=note["page"]["nextOffset"])
        assert note["identifier"] == f"note-{name}"
        pages.append(note["markdown"])
    assert "".join(pages) == whole


def test_an_offset_past_the_end_is_an_empty_last_page(call):
    note = call(note_id="note-short", offset=10_000)
    assert note["markdown"] == "" and note["page"]["nextOffset"] is None


def test_run_returns_valid_json_for_a_long_note_too(call, store):
    note = call("notesctl_run", args=["show", "note-reported"])
    assert note["markdown"] == _whole(store, "reported")["markdown"] and note["omittedFields"]
    exported = call("notesctl_run", args=["export", "--note", "note-reported"])
    assert exported["notes"][0]["markdown"] == note["markdown"]
    for export_format in ("markdown", "html"):
        exported = call("notesctl_run", args=["export", "--note", "note-huge", "--export-format", export_format])
        assert exported["format"] == export_format and exported[export_format]
        assert "notesctl_show" in exported["hint"]

"""Regressions for the NotesShared helper, run against a throwaway store.

Each test gets a brand-new Notes database that NotesShared itself creates,
seeded with one account. Nothing here reads or changes anyone's Notes library.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.server
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from notesctl.notes_proto import (
    ATTACHMENT_CHAR,
    LIST_STYLES,
    _extract_note_text_and_runs,
    _note_blob_from_payload,
    _runs_covering_text,
    parse_fields,
)
from notesctl.private import PRIVATE_PROTOCOL_VERSION, REQUIRED_PRIVATE_ACTIONS
from tests.proto_builders import (
    decode_note_runs,
)
from notesctl.store import ENTITY, NotesStore
from notesctl.table_decode import decode_table


_HELPER_VALUE = os.environ.get("NOTESCTL_PRIVATE_TEST_HELPER")
HELPER = Path(_HELPER_VALUE).resolve() if _HELPER_VALUE else None
LIVE_STORE = Path.home() / "Library/Group Containers/group.com.apple.notes/NoteStore.sqlite"
LINK_UTI = "com.apple.notes.inlinetextattachment.link"
HASHTAG_UTI = "com.apple.notes.inlinetextattachment.hashtag"

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Apple Notes integration requires macOS")

# Native section links, divider lines, and Paper drawings arrived in macOS 27
# (Golden Gate). On macOS 26 the helper refuses section links and Paper, and
# draws a divider as a blank line.
GOLDEN_GATE = int((platform.mac_ver()[0] or "0").split(".")[0]) >= 27
needs_golden_gate = pytest.mark.skipif(
    not GOLDEN_GATE, reason="needs macOS 27 section links, divider lines, or Paper"
)


def _binary_json(
    binary: Path,
    payload: dict,
    env: dict[str, str],
    *,
    pass_fds: tuple[int, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], dict]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        pass_fds=pass_fds,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, proc.stderr
    try:
        result = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        pytest.fail(f"helper returned invalid JSON: {proc.stdout!r} ({exc})")
    assert isinstance(result, dict)
    return proc, result


def _helper_json(payload: dict, env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], dict]:
    assert HELPER is not None, "NOTESCTL_PRIVATE_TEST_HELPER must be explicit"
    return _binary_json(HELPER, payload, env)


@dataclass(frozen=True)
class CopyStoreHarness:
    path: Path
    env: dict[str, str]
    fixture_helper: Path

    def call(self, payload: dict) -> dict:
        proc, result = _helper_json(payload, self.env)
        assert proc.returncode == 0, result
        assert result.get("status") != "error", result
        return result

    def make_native_fixture(self, payload: dict) -> dict:
        proc, result = _binary_json(self.fixture_helper, payload, self.env)
        assert proc.returncode == 0, result
        assert result.get("status") != "error", result
        return result


@pytest.fixture(scope="session")
def native_fixture_helper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    build_dir = tmp_path_factory.mktemp("native-fixture-helper")
    binary = build_dir / "native-fixture-helper"
    root = Path(__file__).resolve().parents[1]
    command = [
        "clang",
        "-fobjc-arc",
        "-Wall",
        "-Wextra",
        "-O",
        "-framework",
        "Foundation",
        "-framework",
        "AppKit",
        "-framework",
        "CoreData",
        "-framework",
        "LinkPresentation",
        "-framework",
        "PencilKit",
        "-framework",
        "PaperKit",
        "-framework",
        "Security",
        "-sectcreate",
        "__TEXT",
        "__info_plist",
        str(root / "notesctl-pencilkit-Info.plist"),
        "-o",
        str(binary),
        str(root / "tests/native_fixture_helper.m"),
    ]
    proc = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert binary.is_file() and os.access(binary, os.X_OK)
    return binary


@pytest.fixture
def copy_store(
    tmp_path: Path, native_fixture_helper: Path
) -> CopyStoreHarness:
    """A new Notes database with one account and the tags the suite assumes."""
    if HELPER is None or not HELPER.is_file() or not os.access(HELPER, os.X_OK):
        pytest.skip(
            "NOTESCTL_PRIVATE_TEST_HELPER must point to a freshly compiled helper"
        )
    # NotesShared builds its whole schema in an empty file.
    path = tmp_path / "NoteStore.sqlite"
    path.touch()
    env = {
        **os.environ,
        "NOTESCTL_PRIVATE_STORE": str(path),
        "NOTESCTL_STORE_PATH": str(path),
        "NOTESCTL_PRIVATE_PATH": str(HELPER),
    }
    harness = CopyStoreHarness(path=path, env=env, fixture_helper=native_fixture_helper)
    harness.make_native_fixture({"action": "seed_store"})
    seed_note = harness.call(
        {"action": "create_note", "title": "Seed note", "body": "Seed body"}
    )
    harness.call(
        {
            "action": "add_tags",
            "identifier": seed_note["identifier"],
            "tags": ["coding", "research"],
        }
    )
    return harness


def _inline_link_rows(path: Path, note_identifier: str) -> list[dict]:
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(ZICCLOUDSYNCINGOBJECT)")}
        required = {
            "ZIDENTIFIER",
            "ZNOTE1",
            "ZTYPEUTI1",
            "ZTOKENCONTENTIDENTIFIER",
            "ZMARKEDFORDELETION",
        }
        if not required.issubset(columns):
            pytest.skip(f"copied Notes schema lacks inline-link columns: {sorted(required - columns)}")
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT a.ZIDENTIFIER AS identifier,
                   a.ZTOKENCONTENTIDENTIFIER AS token,
                   COALESCE(a.ZMARKEDFORDELETION, 0) AS deleted
            FROM ZICCLOUDSYNCINGOBJECT AS a
            JOIN ZICCLOUDSYNCINGOBJECT AS n ON n.Z_PK = a.ZNOTE1
            WHERE n.ZIDENTIFIER = ? AND a.ZTYPEUTI1 = ?
            ORDER BY a.Z_PK
            """,
            (note_identifier, LINK_UTI),
        ).fetchall()
    return [dict(row) for row in rows]


def _inline_hashtag_rows(path: Path, note_identifier: str) -> list[dict]:
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT a.ZIDENTIFIER AS identifier,
                   a.ZALTTEXT AS alt_text,
                   a.ZTOKENCONTENTIDENTIFIER AS token,
                   COALESCE(a.ZMARKEDFORDELETION, 0) AS deleted
            FROM ZICCLOUDSYNCINGOBJECT AS a
            JOIN ZICCLOUDSYNCINGOBJECT AS n ON n.Z_PK = a.ZNOTE1
            WHERE n.ZIDENTIFIER = ? AND a.ZTYPEUTI1 = ?
            ORDER BY a.Z_PK
            """,
            (note_identifier, HASHTAG_UTI),
        ).fetchall()
    return [dict(row) for row in rows]


def _folder_snapshot(path: Path, identifier: str) -> dict:
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], identifier),
        ).fetchone()
    assert row is not None, identifier
    return dict(row)


def _active_account_and_folder(path: Path) -> dict:
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(ZICCLOUDSYNCINGOBJECT)")}
        required = {
            "ZACCOUNT8",
            "ZIDENTIFIER",
            "ZMARKEDFORDELETION",
            "ZNAME",
            "ZTITLE2",
        }
        if not required.issubset(columns):
            pytest.skip(f"copied Notes schema lacks account/folder columns: {sorted(required - columns)}")
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT account.Z_PK AS account_pk,
                   account.ZIDENTIFIER AS account_identifier,
                   account.ZNAME AS account_name,
                   folder.Z_PK AS folder_pk,
                   folder.ZIDENTIFIER AS folder_identifier,
                   folder.ZTITLE2 AS folder_title
            FROM ZICCLOUDSYNCINGOBJECT AS account
            JOIN ZICCLOUDSYNCINGOBJECT AS folder ON folder.ZACCOUNT8 = account.Z_PK
            WHERE account.Z_ENT = ? AND folder.Z_ENT = ?
              AND COALESCE(account.ZMARKEDFORDELETION, 0) = 0
              AND COALESCE(folder.ZMARKEDFORDELETION, 0) = 0
              AND account.ZIDENTIFIER IS NOT NULL
              AND account.ZNAME IS NOT NULL
              AND folder.ZIDENTIFIER IS NOT NULL
              AND folder.ZTITLE2 IS NOT NULL
            ORDER BY CASE WHEN folder.ZTITLE2 = 'Notes' THEN 0 ELSE 1 END,
                     account.Z_PK,
                     folder.Z_PK
            LIMIT 1
            """,
            (ENTITY["account"], ENTITY["folder"]),
        ).fetchone()
    assert row is not None, "the seeded store has no account with a folder"
    return dict(row)


def _created_note_location(path: Path, note_identifier: str) -> dict:
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT note.ZACCOUNT7 AS note_account_pk,
                   note.ZFOLDER AS folder_pk,
                   folder.ZACCOUNT8 AS folder_account_pk,
                   folder.ZIDENTIFIER AS folder_identifier,
                   folder.ZTITLE2 AS folder_title,
                   account.ZIDENTIFIER AS account_identifier,
                   account.ZNAME AS account_name
            FROM ZICCLOUDSYNCINGOBJECT AS note
            JOIN ZICCLOUDSYNCINGOBJECT AS folder ON folder.Z_PK = note.ZFOLDER
            JOIN ZICCLOUDSYNCINGOBJECT AS account ON account.Z_PK = note.ZACCOUNT7
            WHERE note.Z_ENT = ? AND note.ZIDENTIFIER = ?
            LIMIT 1
            """,
            (ENTITY["note"], note_identifier),
        ).fetchone()
    assert row is not None, note_identifier
    return dict(row)


def _note_data_blob(path: Path, note_identifier: str) -> bytes:
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            """
            SELECT data.ZDATA
            FROM ZICCLOUDSYNCINGOBJECT AS note
            JOIN ZICNOTEDATA AS data ON data.Z_PK = note.ZNOTEDATA
            WHERE note.Z_ENT = ? AND note.ZIDENTIFIER = ?
            LIMIT 1
            """,
            (ENTITY["note"], note_identifier),
        ).fetchone()
    assert row is not None and row[0], note_identifier
    return row[0]


def test_create_note_rejects_unknown_account_and_honors_valid_account_folder_scope(
    copy_store: CopyStoreHarness,
):
    selected = _active_account_and_folder(copy_store.path)
    unknown_title = f"Unknown account must fail {uuid.uuid4()}"
    proc, rejected = _helper_json(
        {
            "action": "create_note",
            "title": unknown_title,
            "account": f"missing-account-{uuid.uuid4()}",
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected.get("status") == "error"
    assert rejected.get("code") == "invalid_request"
    assert "account" in rejected.get("message", "").casefold()
    with sqlite3.connect(copy_store.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT = ? AND ZTITLE1 = ?",
            (ENTITY["note"], unknown_title),
        ).fetchone()[0] == 0

    cases = [
        ("default-by-account-name", {"account": selected["account_name"]}, None),
        (
            "folder-by-title-and-account-id",
            {"account": selected["account_identifier"], "folder": selected["folder_title"]},
            selected["folder_pk"],
        ),
        (
            "folder-by-id-and-account-name",
            {"account": selected["account_name"], "folder": selected["folder_identifier"]},
            selected["folder_pk"],
        ),
    ]
    for label, selectors, expected_folder_pk in cases:
        created = copy_store.call(
            {
                "action": "create_note",
                "title": f"Account-scoped {label} {uuid.uuid4()}",
                **selectors,
            }
        )
        location = _created_note_location(copy_store.path, created["identifier"])
        assert location["note_account_pk"] == selected["account_pk"]
        assert location["folder_account_pk"] == selected["account_pk"]
        assert location["account_identifier"] == selected["account_identifier"]
        assert location["account_name"] == selected["account_name"]
        if expected_folder_pk is not None:
            assert location["folder_pk"] == expected_folder_pk


@needs_golden_gate
def test_section_heading_search_skips_matching_body_paragraph(copy_store: CopyStoreHarness):
    source = copy_store.call({"action": "create_note", "title": "Heading selector source", "body": "Body"})
    heading = "Unique Real Heading"
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Heading selector target",
            "blocks": [
                {"type": "body", "text": f"Body mentions {heading} before the heading."},
                {"type": "heading", "text": heading},
            ],
        }
    )

    linked = copy_store.call(
        {
            "action": "add_section_link",
            "identifier": source["identifier"],
            "target": target["identifier"],
            "heading": heading,
        }
    )
    assert linked["section"] == heading

    target_uuid = uuid.UUID(linked["paragraphId"]).bytes
    text, runs = decode_note_runs(_note_data_blob(copy_store.path, target["identifier"]))
    offset = 0
    uuid_runs = []
    for run in runs:
        segment = text[offset : offset + run.length]
        offset += run.length
        if run.paragraph_uuid == target_uuid:
            uuid_runs.append((run.style_type, segment.strip()))
    assert uuid_runs == [(1, heading)]


@needs_golden_gate
def test_clear_existing_section_links_preserves_ordinary_note_link(copy_store: CopyStoreHarness):
    source = copy_store.call({"action": "create_note", "title": "Section-link source", "body": "Body"})
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Section-link target",
            "blocks": [{"type": "heading", "text": "Target Heading"}],
        }
    )
    source_id = source["identifier"]
    target_id = target["identifier"]

    ordinary_token = copy_store.call(
        {"action": "add_link", "linkMode": "note", "identifier": source_id, "target": target_id}
    )["token"]
    ordinary_inline_id = _inline_link_rows(copy_store.path, source_id)[0]["identifier"]

    copy_store.call(
        {
            "action": "add_section_link",
            "identifier": source_id,
            "target": target_id,
            "heading": "Target Heading",
            "position": "end",
        }
    )
    before = _inline_link_rows(copy_store.path, source_id)
    old_sections = [row for row in before if "paragraphID=" in (row["token"] or "") and not row["deleted"]]
    assert len(old_sections) == 1, before
    assert next(row for row in before if row["identifier"] == ordinary_inline_id)["deleted"] == 0

    copy_store.call(
        {
            "action": "add_section_link",
            "identifier": source_id,
            "target": target_id,
            "heading": "Target Heading",
            "position": "belowTitle",
            "clearExistingSectionLinks": True,
        }
    )

    after = _inline_link_rows(copy_store.path, source_id)
    ordinary = next(row for row in after if row["identifier"] == ordinary_inline_id)
    assert ordinary["deleted"] == 0, after
    old_section_ids = {row["identifier"] for row in old_sections}
    assert all(
        row["deleted"] == 1
        for row in after
        if row["identifier"] in old_section_ids
    ), after
    active_sections = [row for row in after if "paragraphID=" in (row["token"] or "") and not row["deleted"]]
    assert len(active_sections) == 1, after
    assert active_sections[0]["identifier"] not in old_section_ids

    with NotesStore(copy_store.path) as store:
        decoded = store.get_note(source_id)
    assert any(link["kind"] == "note" and link["url"] == ordinary_token for link in decoded["links"])
    assert sum(link["kind"] == "section" for link in decoded["links"]) == 1


@needs_golden_gate
def test_clear_existing_section_links_coalesces_adjacent_end_link_ranges(
    copy_store: CopyStoreHarness,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Repeated section-link source",
            "blocks": [
                {"type": "body", "text": "Body before"},
                {"type": "body", "text": "Body after"},
            ],
        }
    )
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Repeated section-link target",
            "blocks": [{"type": "heading", "text": "Target Heading"}],
        }
    )
    source_id = source["identifier"]
    target_id = target["identifier"]

    for _ in range(3):
        copy_store.call(
            {
                "action": "add_section_link",
                "identifier": source_id,
                "target": target_id,
                "heading": "Target Heading",
                "position": "end",
            }
        )

    before = _inline_link_rows(copy_store.path, source_id)
    old_sections = [row for row in before if "paragraphID=" in (row["token"] or "") and not row["deleted"]]
    assert len(old_sections) == 3, before
    with NotesStore(copy_store.path) as store:
        decoded_before = store.get_note(source_id)
    assert decoded_before["body"] == (
        "Repeated section-link source\nBody before\nBody after\n"
        "[attachment]\n[attachment]\n[attachment]"
    )

    copy_store.call(
        {
            "action": "add_section_link",
            "identifier": source_id,
            "target": target_id,
            "heading": "Target Heading",
            "position": "belowTitle",
            "clearExistingSectionLinks": True,
        }
    )

    after = _inline_link_rows(copy_store.path, source_id)
    old_section_ids = {row["identifier"] for row in old_sections}
    assert all(
        row["deleted"] == 1
        for row in after
        if row["identifier"] in old_section_ids
    ), after
    active_sections = [row for row in after if "paragraphID=" in (row["token"] or "") and not row["deleted"]]
    assert len(active_sections) == 1, after
    assert active_sections[0]["identifier"] not in old_section_ids

    with NotesStore(copy_store.path) as store:
        decoded_after = store.get_note(source_id)
    assert decoded_after["body"] == (
        "Repeated section-link source\n[attachment]\nBody before\nBody after"
    )
    assert sum(link["kind"] == "section" for link in decoded_after["links"]) == 1


def test_compose_inline_links_and_combined_run_formatting_round_trip(copy_store: CopyStoreHarness):
    raw_url = "https://example.com/raw"
    hyper_url = "https://example.com/hyper"
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "blocks": [
                {"type": "title", "runs": [{"text": "Styled Title", "bold": True}]},
                {"type": "heading", "runs": [{"text": "Styled Heading", "italic": True}]},
                {
                    "type": "subheading",
                    "runs": [{"text": "Styled Subheading", "bold": True, "italic": True}],
                },
                {
                    "type": "body",
                    "runs": [
                        {
                            "text": "Coexisting Style",
                            "bold": True,
                            "italic": True,
                            "highlight": "Mint",
                        }
                    ],
                },
                {"type": "link", "url": raw_url, "linkMode": "raw"},
                {"type": "link", "url": hyper_url, "linkMode": "hyperlink", "text": "Hyper Label"},
            ],
        }
    )
    assert created.get("warnings") == []

    with NotesStore(copy_store.path) as store:
        decoded = store.get_note(created["identifier"])

    blocks = [block for block in decoded["blocks"] if block.get("text")]
    assert [(block["style"], block["text"]) for block in blocks] == [
        ("title", "Styled Title"),
        ("heading", "Styled Heading"),
        ("subheading", "Styled Subheading"),
        ("body", "Coexisting Style"),
        ("body", raw_url),
        ("body", "Hyper Label"),
    ]

    title_run, heading_run, subheading_run, body_run = [blocks[index]["runs"][0] for index in range(4)]
    assert title_run.get("bold") is True
    assert heading_run.get("italic") is True
    assert subheading_run.get("bold") is True and subheading_run.get("italic") is True
    assert body_run.get("bold") is True
    assert body_run.get("italic") is True
    assert body_run.get("highlight") == "Mint"

    inline_links = [link for link in decoded["links"] if link["kind"] == "inline"]
    assert [(link["url"], link["title"]) for link in inline_links] == [
        (raw_url, raw_url),
        (hyper_url, "Hyper Label"),
    ]
    assert not [link for link in decoded["links"] if link["kind"] == "card"]
    assert decoded["attachments"] == []


def test_compose_native_utf16_offsets_survive_emoji_across_block_boundaries(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "blocks": [
                {
                    "type": "title",
                    "runs": [{"text": "Ti🤸tle", "bold": True}],
                },
                {
                    "type": "body",
                    "runs": [
                        {"text": "before 🎉 ", "italic": True},
                        {"text": "after", "bold": True},
                    ],
                },
                {
                    "type": "checklist",
                    "items": [
                        {"text": "done 🤸", "checked": True},
                        {"text": "todo 🎉", "checked": False},
                    ],
                },
            ],
        }
    )

    with NotesStore(copy_store.path) as store:
        decoded = store.get_note(created["identifier"])

    blocks = [block for block in decoded["blocks"] if block.get("text")]
    assert [(block["style"], block["text"]) for block in blocks] == [
        ("title", "Ti🤸tle"),
        ("body", "before 🎉 after"),
        ("checklist", "done 🤸"),
        ("checklist", "todo 🎉"),
    ]
    title_run = blocks[0]["runs"][0]
    body_runs = blocks[1]["runs"]
    assert title_run["text"] == "Ti🤸tle" and title_run.get("bold") is True
    assert [(run["text"], run.get("italic"), run.get("bold")) for run in body_runs] == [
        ("before 🎉 ", True, None),
        ("after", None, True),
    ]
    assert [block.get("checked") for block in blocks[2:]] == [True, False]


def test_note_link_mode_adds_a_whole_note_link_chip(copy_store: CopyStoreHarness):
    target = copy_store.call({"action": "create_note", "title": "Target", "body": "T body"})["identifier"]
    source = copy_store.call(
        {"action": "create_note", "title": "Source", "body": "Related\nLast line"}
    )["identifier"]
    token = f"applenotes://showNote?identifier={target}"

    at_end = copy_store.call(
        {"action": "add_link", "linkMode": "note", "identifier": source, "target": target.lower()}
    )
    in_paragraph = copy_store.call(
        {
            "action": "add_link",
            "linkMode": "note",
            "identifier": source,
            "target": target,
            "afterMatch": "Related",
        }
    )

    assert (at_end["placement"], at_end["token"], at_end["title"]) == ("end", token, "Target")
    assert in_paragraph["placement"] == "afterMatch"
    assert [row["token"] for row in _inline_link_rows(copy_store.path, source)] == [
        token,
        token,
    ]
    with NotesStore(copy_store.path) as store:
        note = store.get_note(source)
    assert note["links"] == [{"url": token, "title": "Target", "kind": "note", "targetNote": target}]
    # One chip ends the "Related" paragraph; the other is a paragraph of its own.
    assert [block["text"] for block in note["blocks"]] == [
        "Source",
        "RelatedTarget",
        "Last line",
        "Target",
    ]
    chip = note["blocks"][1]["runs"][-1]
    assert (chip["text"], chip["link"], chip["attachmentMarker"]) == ("Target", token, True)


def test_after_match_takes_a_paragraph_as_show_displays_its_chip_and_tag(copy_store: CopyStoreHarness):
    target = copy_store.call({"action": "create_note", "title": "Plan [Draft", "body": "T"})["identifier"]
    source = copy_store.call({"action": "create_note", "title": "Source", "body": "Read\nTagged"})["identifier"]
    link = {"action": "add_link", "linkMode": "note", "identifier": source, "target": target}
    copy_store.call({**link, "afterMatch": "Read"})
    copy_store.call({"action": "add_tags", "identifier": source, "tags": ["idea"]})
    with NotesStore(copy_store.path) as store:
        shown = [block["text"] for block in store.get_note(source)["blocks"]]
    chip_paragraph, tag_paragraph = shown[1], shown[-1]
    assert chip_paragraph == "ReadPlan [Draft" and "#idea" in tag_paragraph
    # The exact blocks[].text, chip title and #tag included, is a valid anchor.
    for paragraph in (chip_paragraph, tag_paragraph):
        assert copy_store.call({**link, "afterMatch": paragraph})["placement"] == "afterMatch"


def test_after_match_reads_the_title_of_a_chip_the_notes_link_editor_wrote(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call({"action": "create_note", "title": "Plan", "body": "T"})["identifier"]
    source = copy_store.call({"action": "create_note", "title": "Source", "body": "Read"})["identifier"]
    link = {"action": "add_link", "linkMode": "note", "identifier": source, "target": target}
    copy_store.call({**link, "afterMatch": "Read"})
    # Notes' own link editor spells the target in lower case and stores no text.
    with sqlite3.connect(copy_store.path) as conn:
        conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZTOKENCONTENTIDENTIFIER = ?, ZALTTEXT = NULL "
            "WHERE ZTYPEUTI1 = ?",
            (f"applenotes:note/{target.lower()}?ownerIdentifier=_owner", LINK_UTI),
        )
    with NotesStore(copy_store.path) as store:
        shown = store.get_note(source)["blocks"][1]["text"]

    assert shown == "ReadPlan"
    assert copy_store.call({**link, "afterMatch": shown})["placement"] == "afterMatch"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"target": "00000000-0000-4000-8000-000000000000"}, "target note not found"),
        ({"target": "not-a-uuid"}, "target must be a UUID"),
        ({}, "target must be a non-empty UUID string"),
        ({"target": "SELF", "url": "https://example.com"}, "url is not valid with linkMode note"),
    ],
)
def test_note_link_mode_refuses_a_bad_request_and_writes_nothing(
    copy_store: CopyStoreHarness, extra: dict, message: str
):
    source = copy_store.call({"action": "create_note", "title": "Source", "body": "Body"})["identifier"]
    payload = {"action": "add_link", "linkMode": "note", "identifier": source, **extra}
    if payload.get("target") == "SELF":
        payload["target"] = source

    _, result = _helper_json(payload, copy_store.env)

    assert (result["status"], result["code"], result["message"]) == (
        "error",
        "invalid_request",
        message,
    )
    assert _inline_link_rows(copy_store.path, source) == []


def test_compose_note_link_run_places_chips_inside_paragraphs(copy_store: CopyStoreHarness):
    first = copy_store.call({"action": "create_note", "title": "First", "body": "x"})["identifier"]
    second = copy_store.call({"action": "create_note", "title": "Second", "body": "y"})["identifier"]

    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Index",
            "blocks": [
                {
                    "type": "body",
                    "runs": [
                        {"text": "Read "},
                        {"noteLink": first},
                        {"text": " then ", "bold": True},
                        {"noteLink": first},
                        {"noteLink": second},
                        {"text": "."},
                    ],
                },
                {"type": "bulleted", "items": [{"text": "", "runs": [{"noteLink": second}]}, "plain"]},
            ],
        }
    )
    appended = copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": created["identifier"],
            "blocks": [{"type": "quote", "runs": [{"text": "Also "}, {"noteLink": first}]}],
        }
    )

    assert appended["status"] == "updated"
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    assert [(block["style"], block["text"]) for block in note["blocks"]] == [
        ("title", "Index"),
        ("body", "Read First then FirstSecond."),
        ("bulleted", "Second"),
        ("bulleted", "plain"),
        ("body", "Also First"),
    ]
    assert note["blocks"][4]["blockQuote"] is True
    assert [
        (run["text"], run.get("link"), run.get("bold")) for run in note["blocks"][1]["runs"]
    ] == [
        ("Read ", None, None),
        ("First", f"applenotes://showNote?identifier={first}", None),
        (" then ", None, True),
        ("First", f"applenotes://showNote?identifier={first}", None),
        ("Second", f"applenotes://showNote?identifier={second}", None),
        (".", None, None),
    ]
    # Every chip is its own attachment record, even two to the same note.
    assert len(_inline_link_rows(copy_store.path, created["identifier"])) == 5


def test_compose_writes_list_starts_levels_and_raised_text(copy_store: CopyStoreHarness):
    created = copy_store.call({
        "action": "compose_note",
        "mode": "create",
        "title": "Lists",
        "blocks": [
            {"type": "numbered", "start": 4, "items": [
                {"text": "four"},
                {"text": "nested", "indent": 1},
                {"text": "", "runs": [{"text": "x"}, {"text": "2", "superscript": 1}, {"text": "i", "superscript": -1}]},
            ]},
        ],
    })
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    assert note["markdown"] == "# Lists\n4. four\n   1. nested\n5. x<sup>2</sup><sub>i</sub>"


def test_compose_note_link_run_checks_the_target_before_creating_a_note(
    copy_store: CopyStoreHarness,
):
    with NotesStore(copy_store.path) as store:
        before = {note["identifier"] for note in store.notes(limit=50)}

    _, result = _helper_json(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Never created",
            "blocks": [
                {
                    "type": "body",
                    "runs": [{"text": "x"}, {"noteLink": "00000000-0000-4000-8000-000000000000"}],
                }
            ],
        },
        copy_store.env,
    )

    assert (result["code"], result["message"]) == ("invalid_request", "noteLink target note not found")
    with NotesStore(copy_store.path) as store:
        assert {note["identifier"] for note in store.notes(limit=50)} == before


def test_note_link_runs_are_refused_by_writes_that_cannot_make_a_chip(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call({"action": "create_note", "title": "Target", "body": "x"})["identifier"]
    source = copy_store.call({"action": "create_note", "title": "Source", "body": "Body"})["identifier"]

    _, preserving = _helper_json(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": source,
            "preserveAttachments": True,
            "dryRun": True,
            "blocks": [{"type": "body", "runs": [{"noteLink": target}]}],
        },
        copy_store.env,
    )
    _, edit = _helper_json(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": source,
            "dryRun": True,
            "operations": [
                {
                    "id": "chip",
                    "op": "replace",
                    "selector": {"kind": "text", "text": "Body", "scope": "body"},
                    "replacement": {"runs": [{"noteLink": target}]},
                    "expectedCount": 1,
                }
            ],
        },
        copy_store.env,
    )

    assert preserving["message"] == (
        "Attachment-preserving compose does not accept noteLink runs; use link --mode note"
    )
    assert edit["message"] == (
        "replacement runs cannot hold a noteLink run; use compose or link --mode note"
    )
    assert _inline_link_rows(copy_store.path, source) == []


def test_paragraph_uuid_assignment_preserves_existing_inline_link(copy_store: CopyStoreHarness):
    reminder_url = f"x-apple-reminderkit://REMCDReminder/{uuid.uuid4()}"
    created = copy_store.call(
        {"action": "create_note", "title": "Paragraph UUID rich text", "body": "Target line"}
    )
    note_id = created["identifier"]
    copy_store.call(
        {
            "action": "add_link",
            "identifier": note_id,
            "url": reminder_url,
            "linkMode": "hyperlink",
            "text": " ↗︎ Reminder",
            "afterMatch": "Target line",
        }
    )
    listed = copy_store.call({"action": "list_paragraphs", "identifier": note_id})
    target = next(item for item in listed["paragraphs"] if item["text"].startswith("Target line"))

    assigned = copy_store.call(
        {
            "action": "set_paragraph_uuid",
            "identifier": note_id,
            "paragraphIndex": target["index"],
            "expectedText": target["text"],
            "paragraphId": str(uuid.uuid4()).upper(),
        }
    )

    assert assigned["changed"] is True
    with NotesStore(copy_store.path) as store:
        decoded = store.get_note(note_id)
    assert any(
        link["kind"] == "inline"
        and link["url"] == reminder_url
        and link["title"] == " ↗︎ Reminder"
        for link in decoded["links"]
    ), decoded["links"]
    target_block = next(block for block in decoded["blocks"] if block["text"].startswith("Target line"))
    assert any(run.get("link") == reminder_url for run in target_block["runs"])


def test_a_missing_copy_store_is_refused_before_it_is_opened(tmp_path: Path):
    missing = tmp_path / "must-not-be-opened.sqlite"
    env = {
        **os.environ,
        "NOTESCTL_PRIVATE_STORE": str(missing),
        "NOTESCTL_STORE_PATH": str(missing),
    }
    proc, rejected = _helper_json({"action": "create_note", "title": "Nowhere"}, env)
    assert proc.returncode != 0
    assert rejected["code"] == "invalid_request"
    assert "existing copy-store file" in rejected["message"]
    assert not missing.exists()


def test_a_write_follows_a_symlink_to_a_copy_store(copy_store: CopyStoreHarness, tmp_path: Path):
    created = copy_store.call({"action": "create_note", "title": "Symlink target", "body": "Before"})
    store_link = tmp_path / "linked-copy.sqlite"
    store_link.symlink_to(copy_store.path)
    env = {
        **copy_store.env,
        "NOTESCTL_PRIVATE_STORE": str(store_link),
        "NOTESCTL_STORE_PATH": str(store_link),
    }
    proc, result = _helper_json(
        {"action": "append_rich", "identifier": created["identifier"], "markdown": "After"}, env
    )
    assert proc.returncode == 0, result
    assert result["status"] == "updated"
    with NotesStore(copy_store.path) as store:
        assert store.get_note(created["identifier"])["body"] == "Symlink target\nBefore\nAfter"


def test_the_read_override_alone_keeps_a_write_inside_that_store(
    copy_store: CopyStoreHarness, tmp_path: Path
):
    env = {
        name: value
        for name, value in copy_store.env.items()
        if name != "NOTESCTL_PRIVATE_STORE"
    }
    proc, created = _helper_json(
        {"action": "create_note", "title": "Read override only", "body": "Body"}, env
    )
    assert proc.returncode == 0, created
    payload_file = tmp_path / "payload.txt"
    payload_file.write_bytes(b"attachment bytes\n")
    proc, attached = _helper_json(
        {
            "action": "add_attachment",
            "identifier": created["identifier"],
            "filePath": str(payload_file),
            "filename": payload_file.name,
        },
        env,
    )
    assert proc.returncode == 0, attached

    # The note and its file both live under the alternate store, not the
    # Notes library of whoever runs the tests.
    stored = [
        path
        for path in (copy_store.path.parent / "Accounts").rglob(payload_file.name)
        if path.is_file()
    ]
    assert [path.read_bytes() for path in stored] == [b"attachment bytes\n"]


def test_every_mutation_rejects_a_live_store_alias_before_context_initialization(
    copy_store: CopyStoreHarness, tmp_path: Path
):
    if not LIVE_STORE.exists():
        pytest.skip("this Mac has no Notes library to guard")
    store_link = tmp_path / "live-store-generic.sqlite"
    store_link.symlink_to(LIVE_STORE)
    env = {
        **copy_store.env,
        "NOTESCTL_PRIVATE_STORE": str(store_link),
        # A different legacy path must never weaken the explicit private-store guard.
        "NOTESCTL_STORE_PATH": str(copy_store.path),
    }
    title = f"Must never be created {uuid.uuid4()}"
    proc, rejected = _helper_json(
        {"action": "create_note", "title": title, "body": "guard first"}, env
    )
    assert proc.returncode != 0
    assert rejected["code"] == "invalid_request"
    assert "refuses the live Apple Notes store" in rejected["message"]
    with sqlite3.connect(copy_store.path) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT = ? AND ZTITLE1 = ?",
            (ENTITY["note"], title),
        ).fetchone()[0]
    assert count == 0


def _edit_payload(
    note_identifier: str,
    *,
    text: str,
    replacement: dict,
    expected_count: int = 1,
    scope: str = "body",
    dry_run: bool = False,
    if_revision: str | None = None,
) -> dict:
    payload: dict = {
        "action": "edit_note",
        "schemaVersion": 1,
        "identifier": note_identifier,
        "dryRun": dry_run,
        "operations": [
            {
                "id": "test-operation",
                "op": "replace",
                "selector": {"kind": "text", "text": text, "scope": scope},
                "replacement": replacement,
                "expectedCount": expected_count,
            }
        ],
    }
    if if_revision is not None:
        payload["ifRevision"] = if_revision
    return payload


def _raw_note_modification_date(path: Path, identifier: str) -> object:
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT ZMODIFICATIONDATE1 FROM ZICCLOUDSYNCINGOBJECT "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["note"], identifier),
        ).fetchone()
    assert row is not None
    return row[0]


def _guarded_note_snapshot(path: Path, identifier: str) -> dict:
    with NotesStore(path) as store:
        note = store.get_note(identifier)
        trashed = identifier in {row["identifier"] for row in store.trash()}
    return {
        "body": note["body"],
        "pinned": note["pinned"],
        "folder": _created_note_location(path, identifier)["folder_identifier"],
        "modified": _raw_note_modification_date(path, identifier),
        "trashed": trashed,
    }


def _raw_note_transaction_snapshot(path: Path, identifier: str) -> dict:
    """Capture the full target-note, cloud-state, and note-data rows."""
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        note = conn.execute(
            "SELECT * FROM ZICCLOUDSYNCINGOBJECT "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["note"], identifier),
        ).fetchone()
        assert note is not None
        assert {"Z_OPT", "ZFOLDERMODIFICATIONDATE", "ZCLOUDSTATE"}.issubset(
            note.keys()
        )

        cloud_state_pk = note["ZCLOUDSTATE"]
        assert cloud_state_pk is not None
        cloud_state = conn.execute(
            "SELECT * FROM ZICCLOUDSTATE WHERE Z_PK=?", (cloud_state_pk,)
        ).fetchone()
        assert cloud_state is not None
        assert {
            "Z_OPT",
            "ZCURRENTLOCALVERSION",
            "ZLATESTVERSIONSYNCEDTOCLOUD",
        }.issubset(cloud_state.keys())

        note_data_pk = note["ZNOTEDATA"]
        assert note_data_pk is not None
        note_data = conn.execute(
            "SELECT * FROM ZICNOTEDATA WHERE Z_PK=?", (note_data_pk,)
        ).fetchone()
        assert note_data is not None

    return {
        "note": dict(note),
        "cloudState": dict(cloud_state),
        "noteData": dict(note_data),
    }


def test_direct_folder_guard_mismatch_is_zero_mutation_across_single_note_actions(
    copy_store: CopyStoreHarness,
):
    destination = copy_store.call(
        {"action": "create_folder", "title": f"Guard destination {uuid.uuid4()}"}
    )
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Direct folder guard",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )
    note_id = created["identifier"]
    wrong_folder = str(uuid.uuid4()).upper()
    payloads = [
        {"action": "set_pinned", "identifier": note_id, "pinned": True},
        {"action": "set_pinned", "identifier": note_id, "pinned": False},
        {
            "action": "move_note",
            "identifier": note_id,
            "folder": destination["identifier"],
        },
        {"action": "add_tags", "identifier": note_id, "tags": ["blocked"]},
        {"action": "remove_tags", "identifier": note_id, "tags": ["blocked"]},
        {
            "action": "add_checklist",
            "identifier": note_id,
            "items": ["Blocked"],
        },
        {
            "action": "set_checklist_item",
            "identifier": note_id,
            "index": 0,
            "done": True,
        },
        {"action": "add_table", "identifier": note_id},
        {
            "action": "add_link",
            "identifier": note_id,
            "url": "https://example.com/blocked",
            "mode": "raw",
        },
        {
            "action": "add_url_attachment",
            "identifier": note_id,
            "url": "https://example.com/blocked-card",
        },
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": note_id,
            "blocks": [{"type": "body", "text": "Blocked append"}],
        },
        _edit_payload(
            note_id,
            text="Before",
            replacement={"text": "Blocked edit"},
        ),
        {
            "action": "highlight_text",
            "identifier": note_id,
            "color": "Blue",
            "match": "Before",
        },
        {"action": "delete_note", "identifier": note_id},
    ]

    for payload in payloads:
        before = _guarded_note_snapshot(copy_store.path, note_id)
        proc, rejected = _helper_json(
            {**payload, "ifFolderIdentifier": wrong_folder},
            copy_store.env,
        )
        assert proc.returncode != 0, payload["action"]
        assert rejected["status"] == "error", payload["action"]
        assert rejected["code"] == "revision_conflict", payload["action"]
        assert _guarded_note_snapshot(copy_store.path, note_id) == before


def test_direct_folder_guard_rejects_missing_trashed_and_folderless_notes(
    copy_store: CopyStoreHarness,
):
    folder = copy_store.call(
        {"action": "create_folder", "title": f"Guard states {uuid.uuid4()}"}
    )["identifier"]
    missing = str(uuid.uuid4()).upper()
    proc, rejected = _helper_json(
        {
            "action": "set_pinned",
            "identifier": missing,
            "pinned": True,
            "ifFolderIdentifier": folder,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"

    trashed = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Trashed folder guard",
            "folder": folder,
            "blocks": [{"type": "body", "text": "Source body"}],
        }
    )["identifier"]
    copy_store.call({"action": "delete_note", "identifier": trashed})
    proc, rejected = _helper_json(
        {
            "action": "set_pinned",
            "identifier": trashed,
            "pinned": True,
            "ifFolderIdentifier": folder,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    with NotesStore(copy_store.path) as store:
        assert trashed in {row["identifier"] for row in store.trash()}

    folderless = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Folderless folder guard",
            "folder": folder,
            "blocks": [{"type": "body", "text": "Inactive"}],
        }
    )["identifier"]
    _raw_clear_note_folder(copy_store.path, folderless)
    modified = _raw_note_modification_date(copy_store.path, folderless)
    proc, rejected = _helper_json(
        {
            "action": "set_pinned",
            "identifier": folderless,
            "pinned": True,
            "ifFolderIdentifier": folder,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    assert _raw_note_modification_date(copy_store.path, folderless) == modified


def test_direct_folder_guard_accepts_default_cloudkit_identifier(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": "Default folder identifier guard",
            "folder": "DefaultFolder-CloudKit",
        }
    )["identifier"]
    assert _created_note_location(copy_store.path, note_id)["folder_identifier"] == (
        "DefaultFolder-CloudKit"
    )

    result = copy_store.call(
        {
            "action": "add_tags",
            "identifier": note_id,
            "tags": ["Coding"],
            "ifFolderIdentifier": "DefaultFolder-CloudKit",
        }
    )

    assert result["status"] == "updated"
    assert result["changed"] is True
    assert result["placement"] == "end"
    assert result["placementVerified"] is True

    guarded_create = copy_store.call(
        {
            "action": "create_note",
            "title": "Default folder full-scope create",
            "folder": "DefaultFolder-CloudKit",
            "scopeGuard": {
                "notes": [],
                "folders": ["DefaultFolder-CloudKit"],
                "forbiddenFolderIdentifiers": [],
            },
        }
    )
    assert _created_note_location(
        copy_store.path, guarded_create["identifier"]
    )["folder_identifier"] == "DefaultFolder-CloudKit"

    source_folder = copy_store.call(
        {"action": "create_folder", "title": f"Default guard source {uuid.uuid4()}"}
    )["identifier"]
    moving = copy_store.call(
        {
            "action": "create_note",
            "title": "Default folder full-scope move",
            "folder": source_folder,
        }
    )["identifier"]
    moved = copy_store.call(
        {
            "action": "move_note",
            "identifier": moving,
            "folder": "DefaultFolder-CloudKit",
            "scopeGuard": {
                "notes": [
                    {
                        "identifier": moving,
                        "expectedFolderIdentifier": source_folder,
                    }
                ],
                "folders": ["DefaultFolder-CloudKit"],
                "forbiddenFolderIdentifiers": [],
            },
        }
    )
    assert moved["status"] == "updated"
    assert _created_note_location(copy_store.path, moving)["folder_identifier"] == (
        "DefaultFolder-CloudKit"
    )


def test_guarded_lowercase_folder_uuid_never_falls_back_to_colliding_title(
    copy_store: CopyStoreHarness,
):
    destination = copy_store.call(
        {"action": "create_folder", "title": f"Canonical target {uuid.uuid4()}"}
    )["identifier"]
    destination_lower = destination.lower()
    collision = copy_store.call(
        {"action": "create_folder", "title": destination_lower}
    )["identifier"]
    source = copy_store.call(
        {"action": "create_folder", "title": f"Canonical source {uuid.uuid4()}"}
    )["identifier"]
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": "Guarded canonical folder resolution",
            "folder": source,
        }
    )["identifier"]

    result = copy_store.call(
        {
            "action": "move_note",
            "identifier": note_id,
            "folder": destination_lower,
            "scopeGuard": {
                "notes": [
                    {
                        "identifier": note_id,
                        "expectedFolderIdentifier": source,
                    }
                ],
                "folders": [destination_lower],
                "forbiddenFolderIdentifiers": [],
            },
        }
    )

    assert result["status"] == "updated"
    actual = _created_note_location(copy_store.path, note_id)["folder_identifier"]
    assert actual == destination
    assert actual != collision


def test_multi_note_scope_requires_exact_folder_coverage_for_every_target(
    copy_store: CopyStoreHarness,
):
    folder = copy_store.call(
        {"action": "create_folder", "title": f"Multi-note guard {uuid.uuid4()}"}
    )["identifier"]
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Multi-note source",
            "folder": folder,
            "blocks": [{"type": "body", "text": "Keep source"}],
        }
    )["identifier"]
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Multi-note target",
            "folder": folder,
            "blocks": [{"type": "body", "text": "Keep target"}],
        }
    )["identifier"]
    before_source = _guarded_note_snapshot(copy_store.path, source)
    before_target = _guarded_note_snapshot(copy_store.path, target)
    base = {
        "action": "delete_note",
        "identifier": source,
        "guardIdentifier": target,
    }

    proc, rejected = _helper_json(
        {
            **base,
            "scopeGuard": {
                "notes": [
                    {
                        "identifier": source,
                        "expectedFolderIdentifier": folder,
                    }
                ],
                "folders": [],
                "forbiddenFolderIdentifiers": [],
            },
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "scope_conflict"

    proc, rejected = _helper_json(
        {
            **base,
            "scopeGuard": {
                "notes": [
                    {
                        "identifier": source,
                        "expectedFolderIdentifier": folder,
                    },
                    {
                        "identifier": target,
                        "expectedFolderIdentifier": str(uuid.uuid4()).upper(),
                    },
                ],
                "folders": [],
                "forbiddenFolderIdentifiers": [],
            },
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    assert _guarded_note_snapshot(copy_store.path, source) == before_source
    assert _guarded_note_snapshot(copy_store.path, target) == before_target


def test_full_scope_forbidden_ancestry_blocks_create_move_and_folder_operations(
    copy_store: CopyStoreHarness,
):
    root = copy_store.call(
        {"action": "create_folder", "title": f"Off-limits root {uuid.uuid4()}"}
    )
    child = copy_store.call(
        {
            "action": "create_folder",
            "title": f"Off-limits child {uuid.uuid4()}",
            "parent": root["identifier"],
        }
    )
    safe = copy_store.call(
        {"action": "create_folder", "title": f"Safe root {uuid.uuid4()}"}
    )
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Safe guarded source",
            "folder": safe["identifier"],
            "blocks": [{"type": "body", "text": "Stay safe"}],
        }
    )["identifier"]
    before_note = _guarded_note_snapshot(copy_store.path, note_id)
    forbidden = [root["identifier"]]
    child_guard = {
        "notes": [],
        "folders": [child["identifier"]],
        "forbiddenFolderIdentifiers": forbidden,
    }
    failed_note_titles = [
        f"Blocked create {uuid.uuid4()}",
        f"Blocked compose {uuid.uuid4()}",
    ]
    failed_folder_title = f"Blocked folder {uuid.uuid4()}"
    renamed_title = f"Blocked rename {uuid.uuid4()}"
    expected_note_folder = before_note["folder"]
    note_guard = {
        "notes": [
            {
                "identifier": note_id,
                "expectedFolderIdentifier": expected_note_folder,
            }
        ],
        "folders": [child["identifier"]],
        "forbiddenFolderIdentifiers": forbidden,
    }
    cases = [
        {
            "action": "create_note",
            "title": failed_note_titles[0],
            "folder": child["identifier"],
            "scopeGuard": child_guard,
        },
        {
            "action": "compose_note",
            "mode": "create",
            "title": failed_note_titles[1],
            "folder": child["identifier"],
            "blocks": [{"type": "body", "text": "Blocked"}],
            "scopeGuard": child_guard,
        },
        {
            "action": "move_note",
            "identifier": note_id,
            "folder": child["identifier"],
            "scopeGuard": note_guard,
        },
        {
            "action": "create_folder",
            "title": failed_folder_title,
            "parent": child["identifier"],
            "scopeGuard": child_guard,
        },
        {
            "action": "rename_folder",
            "identifier": child["identifier"],
            "title": renamed_title,
            "scopeGuard": child_guard,
        },
    ]

    for payload in cases:
        proc, rejected = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0, payload["action"]
        assert rejected["status"] == "error", payload["action"]
        assert rejected["code"] == "scope_conflict", payload["action"]

    assert _guarded_note_snapshot(copy_store.path, note_id) == before_note
    with NotesStore(copy_store.path) as store:
        note_titles = {row["title"] for row in store.notes(limit=5000)}
        folders = store.folders()
    assert not note_titles.intersection(failed_note_titles)
    assert failed_folder_title not in {folder["name"] for folder in folders}
    child_after = next(
        folder for folder in folders if folder["identifier"] == child["identifier"]
    )
    root_after = next(
        folder for folder in folders if folder["identifier"] == root["identifier"]
    )
    assert child_after["name"] != renamed_title
    assert child_after["parentId"] == root_after["id"]


def test_full_scope_requires_exact_destination_identifiers(
    copy_store: CopyStoreHarness,
):
    folder_title = f"Exact destination {uuid.uuid4()}"
    folder = copy_store.call(
        {"action": "create_folder", "title": folder_title}
    )["identifier"]
    guard = {
        "notes": [],
        "folders": [folder],
        "forbiddenFolderIdentifiers": [],
    }
    failed_titles = [
        f"Named destination blocked {uuid.uuid4()}",
        f"Default destination blocked {uuid.uuid4()}",
    ]
    cases = [
        (
            {
                "action": "create_note",
                "title": failed_titles[0],
                "folder": folder_title,
                "scopeGuard": guard,
            },
            "scope_conflict",
        ),
        (
            {
                "action": "compose_note",
                "mode": "create",
                "title": failed_titles[1],
                "blocks": [{"type": "body", "text": "No default lookup"}],
                "scopeGuard": guard,
            },
            "invalid_request",
        ),
    ]
    for payload, expected_code in cases:
        proc, rejected = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert rejected["code"] == expected_code
        assert "folder" in rejected["message"].lower()

    with NotesStore(copy_store.path) as store:
        titles = {row["title"] for row in store.notes(limit=5000)}
    assert not titles.intersection(failed_titles)


def test_full_scope_rolls_back_when_folder_is_reparented_before_save(
    copy_store: CopyStoreHarness,
):
    off_limits = copy_store.call(
        {"action": "create_folder", "title": f"Barrier off-limits {uuid.uuid4()}"}
    )["identifier"]
    safe = copy_store.call(
        {"action": "create_folder", "title": f"Barrier safe {uuid.uuid4()}"}
    )["identifier"]
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Barrier scope source",
            "folder": safe,
            "blocks": [{"type": "body", "text": "Before barrier"}],
        }
    )["identifier"]
    guarded = {
        "action": "compose_note",
        "mode": "append",
        "identifier": note_id,
        "blocks": [{"type": "body", "text": "Must roll back"}],
    }
    plan = copy_store.call({**guarded, "dryRun": True})
    before = _raw_note_transaction_snapshot(copy_store.path, note_id)
    barrier = copy_store.path.parent / "scope-folder-save"
    ready = Path(f"{barrier}.ready")
    release = Path(f"{barrier}.release")
    process = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_COMPOSE_SAVE_BARRIER": str(barrier),
        },
    )
    assert process.stdin is not None
    process.stdin.write(
        json.dumps(
            {
                **guarded,
                "ifRevision": plan["revisionBefore"],
                "scopeGuard": {
                    "notes": [
                        {
                            "identifier": note_id,
                            "expectedFolderIdentifier": safe,
                        }
                    ],
                    "folders": [],
                    "forbiddenFolderIdentifiers": [off_limits],
                },
            }
        )
    )
    process.stdin.close()

    deadline = time.monotonic() + 10
    while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        stdout = process.stdout.read() if process.stdout is not None else ""
        stderr = process.stderr.read() if process.stderr is not None else ""
        pytest.fail(
            f"guarded writer did not reach scope save barrier: "
            f"rc={process.returncode}, stdout={stdout!r}, stderr={stderr!r}"
        )

    with sqlite3.connect(copy_store.path) as conn:
        off_limits_pk = conn.execute(
            "SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], off_limits),
        ).fetchone()[0]
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT "
            "SET ZPARENT=?, Z_OPT=Z_OPT+1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (off_limits_pk, ENTITY["folder"], safe),
        )
        assert changed.rowcount == 1
        conn.commit()

    release.write_text("release\n", encoding="utf-8")
    process.wait(timeout=20)
    assert process.stdout is not None
    lines = [line for line in process.stdout.read().splitlines() if line.strip()]
    assert lines
    rejected = json.loads(lines[-1])
    assert process.returncode != 0
    assert rejected["code"] == "scope_conflict"
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before
    assert "Must roll back" not in _body_of(copy_store.path, note_id)


def test_full_scope_move_rolls_back_when_destination_is_reparented_before_save(
    copy_store: CopyStoreHarness,
):
    off_limits = copy_store.call(
        {"action": "create_folder", "title": f"Move off-limits {uuid.uuid4()}"}
    )["identifier"]
    source = copy_store.call(
        {"action": "create_folder", "title": f"Move source {uuid.uuid4()}"}
    )["identifier"]
    destination = copy_store.call(
        {"action": "create_folder", "title": f"Move destination {uuid.uuid4()}"}
    )["identifier"]
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Move destination barrier",
            "folder": source,
            "blocks": [{"type": "body", "text": "Stay in source"}],
        }
    )["identifier"]
    before = _raw_note_transaction_snapshot(copy_store.path, note_id)
    barrier = copy_store.path.parent / "scope-destination-save"
    ready = Path(f"{barrier}.ready")
    release = Path(f"{barrier}.release")
    process = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_SCOPE_SAVE_BARRIER": str(barrier),
        },
    )
    assert process.stdin is not None
    process.stdin.write(
        json.dumps(
            {
                "action": "move_note",
                "identifier": note_id,
                "folder": destination,
                "scopeGuard": {
                    "notes": [
                        {
                            "identifier": note_id,
                            "expectedFolderIdentifier": source,
                        }
                    ],
                    "folders": [destination],
                    "forbiddenFolderIdentifiers": [off_limits],
                },
            }
        )
    )
    process.stdin.close()

    deadline = time.monotonic() + 10
    while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        stdout = process.stdout.read() if process.stdout is not None else ""
        stderr = process.stderr.read() if process.stderr is not None else ""
        pytest.fail(
            f"guarded move did not reach scope save barrier: "
            f"rc={process.returncode}, stdout={stdout!r}, stderr={stderr!r}"
        )

    with sqlite3.connect(copy_store.path) as conn:
        off_limits_pk = conn.execute(
            "SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], off_limits),
        ).fetchone()[0]
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT "
            "SET ZPARENT=?, Z_OPT=Z_OPT+1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (off_limits_pk, ENTITY["folder"], destination),
        )
        assert changed.rowcount == 1
        conn.commit()

    release.write_text("release\n", encoding="utf-8")
    process.wait(timeout=20)
    assert process.stdout is not None
    lines = [line for line in process.stdout.read().splitlines() if line.strip()]
    assert lines
    rejected = json.loads(lines[-1])
    assert process.returncode != 0
    assert rejected["code"] == "scope_conflict"
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before


def test_full_scope_allows_guarded_saves_outside_forbidden_root(
    copy_store: CopyStoreHarness,
):
    off_limits = copy_store.call(
        {"action": "create_folder", "title": f"Other off-limits root {uuid.uuid4()}"}
    )
    safe = copy_store.call(
        {"action": "create_folder", "title": f"Other safe root {uuid.uuid4()}"}
    )
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Allowed scope guard",
            "folder": safe["identifier"],
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    expected_folder = _created_note_location(copy_store.path, note_id)[
        "folder_identifier"
    ]
    direct = copy_store.call(
        {
            "action": "set_pinned",
            "identifier": note_id,
            "pinned": True,
            "ifFolderIdentifier": expected_folder,
        }
    )
    assert direct["changed"] is True
    assert direct["pinned"] is True

    plan_payload = _edit_payload(
        note_id,
        text="Before",
        replacement={"text": "After"},
        dry_run=True,
    )
    plan = copy_store.call(plan_payload)
    guarded = {
        **plan_payload,
        "dryRun": False,
        "ifRevision": plan["revisionBefore"],
        "scopeGuard": {
            "notes": [
                {
                    "identifier": note_id,
                    "expectedFolderIdentifier": expected_folder,
                }
            ],
            "folders": [],
            "forbiddenFolderIdentifiers": [off_limits["identifier"]],
        },
    }
    applied = copy_store.call(guarded)
    assert applied["status"] == "updated"
    assert applied["changed"] is True
    assert _body_of(copy_store.path, note_id) == "Allowed scope guard\nAfter"


def test_scope_guarded_compose_create_commits_before_preview_metadata_save(
    copy_store: CopyStoreHarness,
):
    off_limits = copy_store.call(
        {"action": "create_folder", "title": f"Preview off-limits {uuid.uuid4()}"}
    )["identifier"]
    safe = copy_store.call(
        {"action": "create_folder", "title": f"Preview safe {uuid.uuid4()}"}
    )["identifier"]
    barrier = copy_store.path.parent / "compose-preview-save"
    ready = Path(f"{barrier}.ready")
    release = Path(f"{barrier}.release")
    process = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_COMPOSE_PREVIEW_SAVE_BARRIER": str(barrier),
        },
    )
    assert process.stdin is not None
    process.stdin.write(
        json.dumps(
            {
                "action": "compose_note",
                "mode": "create",
                "title": "Guarded create survives stale preview",
                "folder": safe,
                "blocks": [
                    {"type": "body", "text": "Body committed before preview"},
                    {"type": "link", "url": "https://example.invalid/guarded-create"},
                ],
                "scopeGuard": {
                    "notes": [],
                    "folders": [safe],
                    "forbiddenFolderIdentifiers": [off_limits],
                },
            }
        )
    )
    process.stdin.close()

    deadline = time.monotonic() + 10
    while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        stdout = process.stdout.read() if process.stdout is not None else ""
        stderr = process.stderr.read() if process.stderr is not None else ""
        pytest.fail(
            f"guarded create did not reach preview-save barrier: "
            f"rc={process.returncode}, stdout={stdout!r}, stderr={stderr!r}"
        )

    with sqlite3.connect(copy_store.path) as conn:
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET Z_OPT=Z_OPT+1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], safe),
        )
        assert changed.rowcount == 1
        conn.commit()

    release.write_text("release\n", encoding="utf-8")
    process.wait(timeout=20)
    assert process.stdout is not None
    lines = [line for line in process.stdout.read().splitlines() if line.strip()]
    assert lines
    result = json.loads(lines[-1])
    assert process.returncode == 0, result
    assert result["status"] == "created"
    assert "rich link preview could not be persisted" in " ".join(result["warnings"])
    note_id = result["identifier"]
    assert _created_note_location(copy_store.path, note_id)["folder_identifier"] == safe
    assert _body_of(copy_store.path, note_id).startswith(
        "Guarded create survives stale preview\nBody committed before preview"
    )


def _raw_set_system_paper(path: Path, identifier: str, value: bool) -> None:
    """Reclassify one note only inside the disposable copied store."""
    with sqlite3.connect(path) as conn:
        cursor = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZISSYSTEMPAPER=? "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (int(value), ENTITY["note"], identifier),
        )
        assert cursor.rowcount == 1
        conn.commit()


def _raw_clear_note_folder(path: Path, identifier: str) -> None:
    """Make one copied-store note inactive without touching the live store."""
    with sqlite3.connect(path) as conn:
        cursor = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZFOLDER=NULL "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["note"], identifier),
        )
        assert cursor.rowcount == 1
        conn.commit()


def test_edit_note_revision_is_stable_across_processes_and_apply_verifies(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit revision",
            "blocks": [{"type": "body", "text": "Alpha body"}],
        }
    )
    note_id = created["identifier"]
    payload = _edit_payload(
        note_id,
        text="Alpha body",
        replacement={"text": "Beta body"},
        dry_run=True,
    )
    first_plan = copy_store.call(payload)
    assert first_plan["status"] == "planned"
    assert first_plan["wouldChange"] is True
    assert first_plan["matchedCount"] == 1

    second_plan = copy_store.call({**payload, "ifRevision": first_plan["revisionBefore"]})
    assert second_plan["revisionBefore"] == first_plan["revisionBefore"]

    applied = copy_store.call(
        {**payload, "dryRun": False, "ifRevision": first_plan["revisionBefore"]}
    )
    assert applied["status"] == "updated"
    assert applied["changed"] is True
    assert applied["revisionAfter"] != applied["revisionBefore"]

    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["body"] == "Native edit revision\nBeta body"


def test_delete_dry_run_returns_the_exact_edit_revision_without_mutation(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native delete revision",
            "blocks": [{"type": "body", "text": "Same body"}],
        }
    )
    note_id = created["identifier"]
    before_modified = _raw_note_modification_date(copy_store.path, note_id)

    delete_plan = copy_store.call(
        {"action": "delete_note", "identifier": note_id, "dryRun": True}
    )
    edit_plan = copy_store.call(
        _edit_payload(
            note_id,
            text="Same body",
            replacement={"text": "Same body"},
            dry_run=True,
        )
    )

    assert delete_plan["status"] == "planned"
    assert delete_plan["dryRun"] is True
    assert delete_plan["wouldTrash"] is True
    assert delete_plan["revisionBefore"] == edit_plan["revisionBefore"]
    assert _raw_note_modification_date(copy_store.path, note_id) == before_modified
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == "Native delete revision\nSame body"


def test_delete_with_stale_revision_is_zero_mutation_and_note_stays_active(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native stale delete",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )
    note_id = created["identifier"]
    planned = copy_store.call(
        {"action": "delete_note", "identifier": note_id, "dryRun": True}
    )
    copy_store.call(
        _edit_payload(
            note_id,
            text="Before",
            replacement={"text": "After"},
            dry_run=False,
            if_revision=planned["revisionBefore"],
        )
    )
    modified_after_edit = _raw_note_modification_date(copy_store.path, note_id)

    proc, refused = _helper_json(
        {
            "action": "delete_note",
            "identifier": note_id,
            "ifRevision": planned["revisionBefore"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["status"] == "error"
    assert refused["code"] == "revision_conflict"
    assert _raw_note_modification_date(copy_store.path, note_id) == modified_after_edit
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == "Native stale delete\nAfter"
        assert note_id not in {row["identifier"] for row in store.trash()}


def test_delete_with_matching_revision_moves_note_to_recently_deleted(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded delete",
            "blocks": [{"type": "body", "text": "Delete me"}],
        }
    )
    note_id = created["identifier"]
    planned = copy_store.call(
        {"action": "delete_note", "identifier": note_id, "dryRun": True}
    )
    deleted = copy_store.call(
        {
            "action": "delete_note",
            "identifier": note_id,
            "ifRevision": planned["revisionBefore"],
        }
    )
    assert deleted["status"] == "deleted"
    assert deleted["trashed"] is True
    assert deleted["revisionBefore"] == planned["revisionBefore"]
    with NotesStore(copy_store.path) as store:
        assert note_id in {row["identifier"] for row in store.trash()}


def test_delete_revision_changes_when_the_note_moves_folders(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native moved delete guard",
            "blocks": [{"type": "body", "text": "Keep after a move"}],
        }
    )
    note_id = created["identifier"]
    before_move = copy_store.call(
        {"action": "delete_note", "identifier": note_id, "dryRun": True}
    )
    folder = copy_store.call(
        {"action": "create_folder", "title": f"Delete CAS {uuid.uuid4()}"}
    )
    copy_store.call(
        {
            "action": "move_note",
            "identifier": note_id,
            "folder": folder["identifier"],
        }
    )
    after_move = copy_store.call(
        {"action": "delete_note", "identifier": note_id, "dryRun": True}
    )

    assert after_move["revisionBefore"] != before_move["revisionBefore"]
    proc, refused = _helper_json(
        {
            "action": "delete_note",
            "identifier": note_id,
            "ifRevision": before_move["revisionBefore"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "revision_conflict"
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == (
            "Native moved delete guard\nKeep after a move"
        )
        assert note_id not in {row["identifier"] for row in store.trash()}


def test_guarded_delete_refuses_a_note_that_is_already_in_trash(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded trash refusal",
            "blocks": [{"type": "body", "text": "Already deleted"}],
        }
    )
    note_id = created["identifier"]
    copy_store.call({"action": "delete_note", "identifier": note_id})

    proc, refused = _helper_json(
        {"action": "delete_note", "identifier": note_id, "dryRun": True},
        copy_store.env,
    )

    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "deleted or trashed" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert note_id in {row["identifier"] for row in store.trash()}


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        pytest.param({"dryRun": "true"}, "dryRun must be a boolean", id="dry-run-type"),
        pytest.param({"ifRevision": True}, "ifRevision must be a string", id="revision-type"),
        pytest.param({"ifRevision": ""}, "ifRevision must not be empty", id="empty-revision"),
        pytest.param({"surprise": True}, "unknown field", id="unknown-field"),
    ],
)
def test_delete_rejects_malformed_guard_requests_without_mutation(
    copy_store: CopyStoreHarness,
    extra: dict,
    message: str,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native malformed delete guard",
            "blocks": [{"type": "body", "text": "Keep me"}],
        }
    )
    note_id = created["identifier"]
    before_modified = _raw_note_modification_date(copy_store.path, note_id)

    proc, refused = _helper_json(
        {"action": "delete_note", "identifier": note_id, **extra},
        copy_store.env,
    )

    assert proc.returncode != 0
    assert refused["status"] == "error"
    assert refused["code"] == "invalid_request"
    assert message in refused["message"]
    assert _raw_note_modification_date(copy_store.path, note_id) == before_modified
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == (
            "Native malformed delete guard\nKeep me"
        )
        assert note_id not in {row["identifier"] for row in store.trash()}


def test_dual_guarded_delete_requires_the_target_revision_at_native_apply(
    copy_store: CopyStoreHarness,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native dual guard source",
            "blocks": [{"type": "body", "text": "Do not lose me"}],
        }
    )["identifier"]
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native dual guard target",
            "blocks": [{"type": "body", "text": "Copied payload"}],
        }
    )["identifier"]
    plan = copy_store.call(
        {
            "action": "delete_note",
            "identifier": source,
            "guardIdentifier": target,
            "dryRun": True,
        }
    )
    assert plan["guardIdentifier"] == target
    assert plan["guardRevisionBefore"].startswith("sha256:")

    target_plan = copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "blocks": [{"type": "body", "text": "Changed after proof"}],
            "dryRun": True,
        }
    )
    copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "blocks": [{"type": "body", "text": "Changed after proof"}],
            "ifRevision": target_plan["revisionBefore"],
        }
    )

    proc, refused = _helper_json(
        {
            "action": "delete_note",
            "identifier": source,
            "ifRevision": plan["revisionBefore"],
            "guardIdentifier": target,
            "ifGuardRevision": plan["guardRevisionBefore"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "revision_conflict"
    assert "Guard note revision changed" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert store.get_note(source)["body"] == (
            "Native dual guard source\nDo not lose me"
        )
        assert source not in {row["identifier"] for row in store.trash()}


def test_dual_guarded_delete_rechecks_quick_note_classification_before_source_mutation(
    copy_store: CopyStoreHarness,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native Quick race source",
            "blocks": [{"type": "body", "text": "Keep source"}],
        }
    )["identifier"]
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native Quick race target",
            "blocks": [{"type": "body", "text": "Copied source"}],
        }
    )["identifier"]
    plan = copy_store.call(
        {
            "action": "delete_note",
            "identifier": source,
            "guardIdentifier": target,
            "dryRun": True,
        }
    )
    _raw_set_system_paper(copy_store.path, target, True)

    proc, refused = _helper_json(
        {
            "action": "delete_note",
            "identifier": source,
            "ifRevision": plan["revisionBefore"],
            "guardIdentifier": target,
            "ifGuardRevision": plan["guardRevisionBefore"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "Quick Note" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert store.get_note(source)["body"] == (
            "Native Quick race source\nKeep source"
        )
        assert source not in {row["identifier"] for row in store.trash()}


def test_dual_guarded_delete_with_both_matching_revisions_trashes_only_source(
    copy_store: CopyStoreHarness,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native matched source",
            "blocks": [{"type": "body", "text": "Source text"}],
        }
    )["identifier"]
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native matched target",
            "blocks": [{"type": "body", "text": "Keep target"}],
        }
    )["identifier"]
    plan = copy_store.call(
        {
            "action": "delete_note",
            "identifier": source,
            "guardIdentifier": target,
            "dryRun": True,
        }
    )
    deleted = copy_store.call(
        {
            "action": "delete_note",
            "identifier": source,
            "ifRevision": plan["revisionBefore"],
            "guardIdentifier": target,
            "ifGuardRevision": plan["guardRevisionBefore"],
        }
    )
    assert deleted["status"] == "deleted"
    assert deleted["guardRevisionBefore"] == plan["guardRevisionBefore"]
    with NotesStore(copy_store.path) as store:
        assert source in {row["identifier"] for row in store.trash()}
        assert store.get_note(target)["body"] == (
            "Native matched target\nKeep target"
        )


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"guardIdentifier": "target"}, "requires both ifRevision and ifGuardRevision"),
        ({"ifGuardRevision": "sha256:r"}, "requires guardIdentifier"),
        ({"guardIdentifier": ""}, "guardIdentifier must not be empty"),
        ({"guardIdentifier": True}, "guardIdentifier must be a string"),
        ({"ifGuardRevision": ""}, "ifGuardRevision must not be empty"),
        ({"ifGuardRevision": True}, "ifGuardRevision must be a string"),
    ],
)
def test_delete_rejects_partial_dual_guard_fields_without_mutation(
    copy_store: CopyStoreHarness,
    extra: dict,
    message: str,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": f"Native partial guard {uuid.uuid4()}",
            "blocks": [{"type": "body", "text": "Keep me"}],
        }
    )["identifier"]
    proc, refused = _helper_json(
        {"action": "delete_note", "identifier": source, **extra},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert message in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert source not in {row["identifier"] for row in store.trash()}


def test_guarded_delete_and_edit_reject_folderless_inactive_notes(
    copy_store: CopyStoreHarness,
):
    folderless_source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native folderless guarded source",
            "blocks": [{"type": "body", "text": "Keep source"}],
        }
    )["identifier"]
    active_source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native active guarded source",
            "blocks": [{"type": "body", "text": "Keep active source"}],
        }
    )["identifier"]
    folderless_guard = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native folderless guarded target",
            "blocks": [{"type": "body", "text": "Invisible target"}],
        }
    )["identifier"]
    folderless_edit = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native folderless edit target",
            "blocks": [{"type": "body", "text": "Keep edit target"}],
        }
    )["identifier"]
    folderless_compose = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native folderless compose target",
            "blocks": [{"type": "body", "text": "Keep compose target"}],
        }
    )["identifier"]
    for identifier in (
        folderless_source,
        folderless_guard,
        folderless_edit,
        folderless_compose,
    ):
        _raw_clear_note_folder(copy_store.path, identifier)

    requests = [
        {
            "action": "delete_note",
            "identifier": folderless_source,
            "dryRun": True,
        },
        {
            "action": "delete_note",
            "identifier": active_source,
            "guardIdentifier": folderless_guard,
            "dryRun": True,
        },
        _edit_payload(
            folderless_edit,
            text="Keep edit target",
            replacement={"text": "Must not land"},
            dry_run=True,
        ),
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": folderless_compose,
            "blocks": [{"type": "body", "text": "Must not land"}],
            "dryRun": True,
        },
    ]
    for request in requests:
        proc, refused = _helper_json(request, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "unsupported_note"
        assert "no folder" in refused["message"]

    with NotesStore(copy_store.path) as store:
        assert active_source not in {row["identifier"] for row in store.trash()}


def test_reviewed_writes_work_on_a_note_whose_paragraphs_have_no_stored_ids(
    copy_store: CopyStoreHarness,
):
    # Notes last saved before paragraph IDs existed carry none, and NotesShared
    # invents new ones on every load. The revision must not change with them.
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native old note",
            "blocks": [
                {"type": "heading", "text": "Old heading"},
                {"type": "body", "text": "Before"},
            ],
        }
    )["identifier"]
    copy_store.make_native_fixture(
        {"action": "clear_paragraph_uuid", "identifier": note_id, "heading": "Old heading"}
    )

    edit = _edit_payload(note_id, text="Before", replacement={"text": "Edited"})
    plan = copy_store.call({**edit, "dryRun": True})
    assert copy_store.call({**edit, "dryRun": True})["revisionBefore"] == plan["revisionBefore"]
    copy_store.call({**edit, "ifRevision": plan["revisionBefore"]})
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == "Native old note\nOld heading\nEdited"


def _shared_note(
    copy_store: CopyStoreHarness,
    title: str,
    *,
    read_only: bool = False,
    through_folder: bool = False,
) -> str:
    """Create a note and share it, or the new folder that holds it, in the test store."""
    create = {
        "action": "compose_note",
        "mode": "create",
        "title": title,
        "blocks": [{"type": "body", "text": "Before"}],
    }
    if through_folder:
        create["folder"] = copy_store.call(
            {"action": "create_folder", "title": f"{title} folder"}
        )["identifier"]
    identifier = copy_store.call(create)["identifier"]
    copy_store.make_native_fixture(
        {
            "action": "share_note",
            "identifier": identifier,
            "readOnly": read_only,
            "folder": through_folder,
        }
    )
    return identifier


@pytest.mark.parametrize("through_folder", [False, True])
def test_shared_note_takes_reviewed_text_edits_but_no_move_or_delete(
    copy_store: CopyStoreHarness, through_folder: bool
):
    title = "Native shared note"
    note_id = _shared_note(copy_store, title, through_folder=through_folder)
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["isShared"] is True

    edit = _edit_payload(note_id, text="Before", replacement={"text": "Edited"})
    plan = copy_store.call({**edit, "dryRun": True})
    assert plan["status"] == "planned"
    copy_store.call({**edit, "ifRevision": plan["revisionBefore"]})

    append = {
        "action": "compose_note",
        "mode": "append",
        "identifier": note_id,
        "blocks": [{"type": "body", "text": "Appended"}],
    }
    plan = copy_store.call({**append, "dryRun": True})
    copy_store.call({**append, "ifRevision": plan["revisionBefore"]})
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == f"{title}\nEdited\nAppended"

    folder = copy_store.call({"action": "create_folder", "title": "Private destination"})
    move = {"action": "move_note", "identifier": note_id, "folder": folder["identifier"]}
    delete = {"action": "delete_note", "identifier": note_id}
    # Reviewed or not, a shared note stays where it is.
    for request in ({**delete, "dryRun": True}, delete, {**move, "dryRun": True}, move):
        proc, refused = _helper_json(request, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "unsupported_note"
        assert "move or delete a shared note" in refused["message"]


def test_private_note_cannot_move_into_a_shared_folder(copy_store: CopyStoreHarness):
    shared = _shared_note(copy_store, "Native shared folder note", through_folder=True)
    with NotesStore(copy_store.path) as store:
        shared_folder = store.get_note(shared)["folderIdentifier"]
    private = copy_store.call(
        {"action": "create_note", "title": "Native private note", "body": "Mine"}
    )["identifier"]

    move = {"action": "move_note", "identifier": private, "folder": shared_folder}
    for request in ({**move, "dryRun": True}, move):
        proc, refused = _helper_json(request, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "unsupported_note"
        assert "into a shared folder" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert store.get_note(private)["isShared"] is False


def test_view_only_shared_note_refuses_text_writes(copy_store: CopyStoreHarness):
    note_id = _shared_note(copy_store, "Native view-only note", read_only=True)
    append = {
        "action": "compose_note",
        "mode": "append",
        "identifier": note_id,
        "blocks": [{"type": "body", "text": "Must not land"}],
    }
    for request in (
        _edit_payload(note_id, text="Before", replacement={"text": "Must not land"}, dry_run=True),
        {**append, "dryRun": True},
        append,
        {"action": "add_checklist", "identifier": note_id, "items": ["Must not land"]},
    ):
        proc, refused = _helper_json(request, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "unsupported_note"
        assert "only view" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == "Native view-only note\nBefore"


def test_view_only_shared_folder_is_not_a_destination(copy_store: CopyStoreHarness):
    inside = _shared_note(
        copy_store, "Native view-only folder note", read_only=True, through_folder=True
    )
    with NotesStore(copy_store.path) as store:
        folder = store.get_note(inside)["folderIdentifier"]
    for request in (
        {"action": "create_note", "title": "Must not land", "body": "x", "folder": folder},
        {"action": "create_folder", "title": "Must not land", "parent": folder},
    ):
        proc, refused = _helper_json(request, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "unsupported_folder"
        assert "only view" in refused["message"]


def test_shared_note_text_write_names_the_account_user_as_author(
    copy_store: CopyStoreHarness,
):
    user = "_notesctl_test_user"

    def append(note_id: str, text: str) -> dict:
        copy_store.call(
            {
                "action": "compose_note",
                "mode": "append",
                "identifier": note_id,
                "blocks": [{"type": "body", "text": text}],
            }
        )
        read = copy_store.make_native_fixture({"action": "note_authors", "identifier": note_id})
        assert read["needsPush"] is True
        return next(run for run in read["runs"] if text in run["text"])

    shared = _shared_note(copy_store, "Native authored note")
    copy_store.make_native_fixture(
        {"action": "note_authors", "identifier": shared, "userRecordName": user}
    )
    written = append(shared, "From NotesCTL")
    assert written["userID"] == user
    assert written["timestampsTrusted"] is True

    # The same holds for a note shared through its folder and a reviewed edit.
    in_folder = _shared_note(copy_store, "Native authored folder note", through_folder=True)
    edit = _edit_payload(in_folder, text="Before", replacement={"text": "Edited by NotesCTL"})
    plan = copy_store.call({**edit, "dryRun": True})
    copy_store.call({**edit, "ifRevision": plan["revisionBefore"]})
    read = copy_store.make_native_fixture({"action": "note_authors", "identifier": in_folder})
    assert next(run for run in read["runs"] if "Edited by" in run["text"])["userID"] == user

    # A note nobody shares keeps no record of this writer.
    plain = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native unshared note",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    assert append(plain, "From NotesCTL")["userID"] != user

    # Nor does a shared note whose writer record is full.
    copy_store.make_native_fixture(
        {"action": "note_authors", "identifier": shared, "fillWriters": 500}
    )
    assert append(shared, "Past the limit")["userID"] != user


@pytest.mark.parametrize("attachment_role", ["source", "guard"])
def test_guarded_delete_refuses_attachment_payloads_it_cannot_fingerprint(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
    attachment_role: str,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": f"Native attachment guard source {attachment_role}",
            "blocks": [{"type": "body", "text": "Keep source"}],
        }
    )["identifier"]
    guard = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": f"Native attachment guard target {attachment_role}",
            "blocks": [{"type": "body", "text": "Copied source"}],
        }
    )["identifier"]
    payload_file = tmp_path / f"{attachment_role}.txt"
    payload_file.write_bytes(b"payload whose bytes must never be ignored\n")
    attached_note = source if attachment_role == "source" else guard
    copy_store.call(
        {
            "action": "add_attachment",
            "identifier": attached_note,
            "filePath": str(payload_file),
            "filename": payload_file.name,
        }
    )

    proc, refused = _helper_json(
        {
            "action": "delete_note",
            "identifier": source,
            "guardIdentifier": guard,
            "dryRun": True,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "attachment-free" in refused["message"]
    assert "not fingerprinted" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert source not in {row["identifier"] for row in store.trash()}


def test_guarded_compose_dry_run_stages_no_attachment_and_apply_is_revision_cas(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded compose target",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    attachment = tmp_path / "guarded-compose.txt"
    attachment.write_text("zero staging during planning", encoding="utf-8")
    payload = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "requireNonSystemPaper": True,
        "blocks": [
            {"type": "body", "text": "After"},
            {"type": "attachment", "file": str(attachment)},
        ],
    }
    before_modified = _raw_note_modification_date(copy_store.path, target)
    with NotesStore(copy_store.path) as store:
        before = store.get_note(target)
        before_attachment_count = before["attachmentCount"]
        before_body = before["body"]

    plan = copy_store.call({**payload, "dryRun": True})
    assert plan["status"] == "planned"
    assert plan["requiredNonSystemPaper"] is True
    assert plan["revisionBefore"].startswith("sha256:")
    assert _raw_note_modification_date(copy_store.path, target) == before_modified
    with NotesStore(copy_store.path) as store:
        after_plan = store.get_note(target)
        assert after_plan["body"] == before_body
        assert after_plan["attachmentCount"] == before_attachment_count

    applied = copy_store.call(
        {**payload, "ifRevision": plan["revisionBefore"]}
    )
    assert applied["status"] == "updated"
    assert applied["revisionBefore"] == plan["revisionBefore"]
    with NotesStore(copy_store.path) as store:
        after_apply = store.get_note(target)
        assert "After" in after_apply["body"]
        assert after_apply["attachmentCount"] == before_attachment_count + 1


def test_guarded_compose_refuses_a_target_with_unfingerprinted_attachment_payloads(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded compose attachment target",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    payload_file = tmp_path / "existing.txt"
    payload_file.write_bytes(b"existing attachment payload\n")
    copy_store.call(
        {
            "action": "add_attachment",
            "identifier": target,
            "filePath": str(payload_file),
            "filename": payload_file.name,
        }
    )

    proc, refused = _helper_json(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "blocks": [{"type": "body", "text": "Must not land"}],
            "dryRun": True,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "attachment-free" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert "Must not land" not in store.get_note(target)["body"]


def _attachment_preserving_compose_fixture(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
) -> tuple[str, bytes]:
    image_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    image = tmp_path / f"attachment-safe-{uuid.uuid4().hex}.png"
    image.write_bytes(image_bytes)
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native attachment-preserving compose target",
            "blocks": [
                {"type": "heading", "text": "Summary"},
                {"type": "body", "text": "Before classification"},
                {
                    "type": "table",
                    "rows": [["Item", "Status"], ["Draft", "Open"]],
                },
                {"type": "attachment", "file": str(image)},
            ],
        }
    )
    return created["identifier"], image_bytes


def test_reviewed_relocation_preserves_native_table_and_original_image(
    copy_store: CopyStoreHarness, tmp_path: Path,
):
    target, image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    destination = copy_store.call({"action": "create_folder", "title": f"Reviewed move {uuid.uuid4()}"})["identifier"]
    before = _guarded_note_snapshot(copy_store.path, target)
    move = {"action": "move_note", "identifier": target, "folder": destination}
    planned = copy_store.call({**move, "dryRun": True})
    assert planned["revisionBefore"].startswith("relocation-v1:")
    assert _guarded_note_snapshot(copy_store.path, target) == before
    applied = copy_store.call({**move, "ifRevision": planned["revisionBefore"], "ifFolderIdentifier": planned["folderIdentifier"]})
    assert applied["folderIdentifier"] == destination
    assert applied["persisted"] is applied["locationVerified"] is applied["attachmentsPreserved"] is True
    no_op_before = _guarded_note_snapshot(copy_store.path, target)
    no_op_plan = copy_store.call({**move, "dryRun": True})
    assert no_op_plan["wouldMove"] is False
    no_op = copy_store.call({**move, "ifRevision": no_op_plan["revisionBefore"]})
    assert no_op["status"] == "ok"
    assert no_op["changed"] is no_op["committed"] is False
    assert _guarded_note_snapshot(copy_store.path, target) == no_op_before
    with NotesStore(copy_store.path) as store:
        moved = store.get_note(target)
        assert moved["body"] == before["body"]
        assert moved["attachmentCount"] == 2
        assert any(Path(path).read_bytes() == image_bytes for item in moved["attachments"] for path in item["assetPaths"])
    delete = {"action": "delete_note", "identifier": target, "preserveAttachments": True}
    plan = copy_store.call({**delete, "dryRun": True})
    trashed = copy_store.call({**delete, "ifRevision": plan["revisionBefore"], "ifFolderIdentifier": destination})
    assert trashed["status"] == "deleted"
    assert trashed["persisted"] is trashed["locationVerified"] is trashed["attachmentsPreserved"] is True
    with NotesStore(copy_store.path) as store:
        assert target in {note["identifier"] for note in store.trash()}


def test_reviewed_relocation_accepts_attachments_not_downloaded_to_this_mac(
    copy_store: CopyStoreHarness, tmp_path: Path,
):
    # iCloud can leave a table's data or an image's file off this Mac. A move or
    # trash changes only the folder, so it still plans, applies, and verifies.
    # Compose rebuilds the note from those payloads, so it still refuses.
    target, image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    with sqlite3.connect(copy_store.path) as conn:
        assert conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZMERGEABLEDATA1 = NULL "
            "WHERE ZTYPEUTI = 'com.apple.notes.table'"
        ).rowcount == 1
    compose = {
        "action": "compose_note", "mode": "append", "identifier": target, "preserveAttachments": True,
        "dryRun": True, "blocks": [{"type": "body", "text": "Must not land"}],
    }
    proc, refused = _helper_json(compose, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "no stable native mergeable payload" in refused["message"]
    with NotesStore(copy_store.path) as store:
        image = next(Path(path) for item in store.get_note(target)["attachments"] for path in item["assetPaths"] if Path(path).read_bytes() == image_bytes)
    image.unlink()

    destination = copy_store.call({"action": "create_folder", "title": f"Payloadless move {uuid.uuid4()}"})["identifier"]
    move = {"action": "move_note", "identifier": target, "folder": destination}
    planned = copy_store.call({**move, "dryRun": True})
    applied = copy_store.call({**move, "ifRevision": planned["revisionBefore"], "ifFolderIdentifier": planned["folderIdentifier"]})
    assert applied["folderIdentifier"] == destination
    assert applied["persisted"] is applied["locationVerified"] is applied["attachmentsPreserved"] is True
    with NotesStore(copy_store.path) as store:
        assert store.get_note(target)["attachmentCount"] == 2
    delete = {"action": "delete_note", "identifier": target, "preserveAttachments": True}
    plan = copy_store.call({**delete, "dryRun": True})
    trashed = copy_store.call({**delete, "ifRevision": plan["revisionBefore"], "ifFolderIdentifier": destination})
    assert trashed["persisted"] is trashed["locationVerified"] is trashed["attachmentsPreserved"] is True
    with NotesStore(copy_store.path) as store:
        assert target in {note["identifier"] for note in store.trash()}


def test_reviewed_relocation_refuses_changed_attachment_bytes_before_save(
    copy_store: CopyStoreHarness, tmp_path: Path,
):
    target, image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    payload = {"action": "delete_note", "identifier": target, "preserveAttachments": True}
    plan = copy_store.call({**payload, "dryRun": True})
    with NotesStore(copy_store.path) as store:
        image = next(Path(path) for item in store.get_note(target)["attachments"] for path in item["assetPaths"] if Path(path).read_bytes() == image_bytes)
    image.write_bytes(image_bytes + b"concurrent replacement")
    before = _guarded_note_snapshot(copy_store.path, target)
    proc, result = _helper_json({**payload, "ifRevision": plan["revisionBefore"]}, copy_store.env)
    assert proc.returncode != 0
    assert result["code"] == "revision_conflict"
    assert _guarded_note_snapshot(copy_store.path, target) == before


def test_reviewed_markdown_append_detects_stale_note_and_verifies_native_body(copy_store: CopyStoreHarness):
    target = copy_store.call({"action": "compose_note", "mode": "create", "title": "Reviewed Markdown", "blocks": [{"type": "body", "text": "Before"}]})["identifier"]
    payload = {"action": "append_rich", "identifier": target, "markdown": "## Later\n\n- [ ] task"}
    before = _guarded_note_snapshot(copy_store.path, target)
    plan = copy_store.call({**payload, "dryRun": True})
    assert _guarded_note_snapshot(copy_store.path, target) == before
    applied = copy_store.call({**payload, "ifRevision": plan["revisionBefore"]})
    assert applied["persisted"] is True
    with NotesStore(copy_store.path) as store:
        note = store.get_note(target)
        assert "Later" in note["body"]
        assert any(block["style"] == "checklist" for block in note["blocks"])
    proc, refused = _helper_json({**payload, "ifRevision": plan["revisionBefore"]}, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "revision_conflict"


def test_attachment_preserving_compose_appends_text_to_image_and_table_exactly(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target, image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    with NotesStore(copy_store.path) as store:
        before = store.get_note(target)
        before_mergeable = {
            attachment["identifier"]: hashlib.sha256(
                store.attachment_mergeable_data(attachment["id"]) or b""
            ).hexdigest()
            for attachment in before["attachments"]
        }
    assert before["attachmentCount"] == 2
    assert any(
        Path(path).read_bytes() == image_bytes
        for attachment in before["attachments"]
        for path in attachment["paths"]
    )

    payload = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "preserveAttachments": True,
        "requireNonSystemPaper": True,
        "insertBefore": {
            "kind": "text",
            "text": "Summary",
            "scope": "body",
            "match": "equals",
            "occurrence": 1,
            "expectedCount": 1,
            "expectedStyle": "heading",
        },
        "blocks": [
            {"type": "heading", "text": "Next steps"},
            {"type": "subheading", "text": "This week"},
            {
                "type": "link",
                "linkMode": "hyperlink",
                "url": "https://example.com/week",
                "text": "Extra text",
            },
        ],
    }
    plan = copy_store.call({**payload, "dryRun": True})
    assert plan["status"] == "planned"
    assert plan["preserveAttachments"] is True
    assert plan["preservedAttachmentCount"] == 2
    assert plan["attachmentSnapshotDigest"].startswith("sha256:")
    assert plan["placementVerified"] is True

    applied = copy_store.call(
        {
            **payload,
            "ifRevision": plan["revisionBefore"],
            "ifAttachmentSnapshotDigest": plan["attachmentSnapshotDigest"],
        }
    )
    assert applied["status"] == "updated"
    assert applied["attachmentsPreserved"] is True
    assert applied["preservedAttachmentCount"] == 2
    assert applied["revisionAfter"].startswith("sha256:")
    assert applied["placementVerified"] is True

    with NotesStore(copy_store.path) as store:
        after = store.get_note(target)
        after_mergeable = {
            attachment["identifier"]: hashlib.sha256(
                store.attachment_mergeable_data(attachment["id"]) or b""
            ).hexdigest()
            for attachment in after["attachments"]
        }
    assert after["attachments"] == before["attachments"]
    assert after_mergeable == before_mergeable
    assert after["body"].count("Next steps") == 1
    assert after["body"].index("Next steps") < after["body"].index("Summary")
    assert "This week" in after["body"]
    assert "Extra text" in after["body"]
    assert any(
        Path(path).read_bytes() == image_bytes
        for attachment in after["attachments"]
        for path in attachment["paths"]
    )


def test_attachment_preserving_insert_before_requires_the_exact_heading_shape(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target, _image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    proc, refused = _helper_json(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "preserveAttachments": True,
            "insertBefore": {
                "kind": "text",
                "text": "Summary",
                "scope": "body",
                "match": "equals",
                "occurrence": 1,
                "expectedCount": 2,
                "expectedStyle": "heading",
            },
            "dryRun": True,
            "blocks": [{"type": "heading", "text": "Must not land"}],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "selector_conflict"
    with NotesStore(copy_store.path) as store:
        assert "Must not land" not in store.get_note(target)["body"]


def test_attachment_preserving_compose_refuses_asset_change_after_plan(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target, image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    payload = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "preserveAttachments": True,
        "blocks": [{"type": "heading", "text": "Must not land"}],
    }
    plan = copy_store.call({**payload, "dryRun": True})
    with NotesStore(copy_store.path) as store:
        note = store.get_note(target)
    image_path = next(
        Path(path)
        for attachment in note["attachments"]
        for path in attachment["paths"]
        if Path(path).read_bytes() == image_bytes
    )
    image_path.write_bytes(image_bytes + b"changed after plan")

    proc, refused = _helper_json(
        {
            **payload,
            "ifRevision": plan["revisionBefore"],
            "ifAttachmentSnapshotDigest": plan["attachmentSnapshotDigest"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "attachment_conflict"
    with NotesStore(copy_store.path) as store:
        assert "Must not land" not in store.get_note(target)["body"]


@pytest.mark.parametrize(
    ("action", "code"),
    [
        ("compose_note", "attachment_conflict"),
        ("delete_note", "revision_conflict"),
        ("move_note", "revision_conflict"),
    ],
)
def test_a_table_changed_after_the_plan_blocks_the_apply(
    copy_store: CopyStoreHarness, tmp_path: Path, action: str, code: str
):
    target, _image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    payload = {"action": action, "identifier": target}
    if action == "move_note":
        payload["folder"] = copy_store.call({"action": "create_folder", "title": "Elsewhere"})["identifier"]
    else:
        payload["preserveAttachments"] = True
    if action == "compose_note":
        payload |= {"mode": "append", "blocks": [{"type": "body", "text": "Must not land"}]}
    plan = copy_store.call({**payload, "dryRun": True})
    guards = {"ifRevision": plan["revisionBefore"]}
    if action == "compose_note":
        guards["ifAttachmentSnapshotDigest"] = plan["attachmentSnapshotDigest"]
    with sqlite3.connect(copy_store.path) as conn:
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET Z_OPT = Z_OPT + 1, "
            "ZMERGEABLEDATA1 = CAST(ZMERGEABLEDATA1 || x'A5' AS BLOB) "
            "WHERE ZTYPEUTI = 'com.apple.notes.table'"
        ).rowcount
    assert changed == 1
    before = _guarded_note_snapshot(copy_store.path, target)

    proc, refused = _helper_json({**payload, **guards}, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == code
    assert _guarded_note_snapshot(copy_store.path, target) == before


def test_attachment_preserving_compose_refuses_incoming_rich_attachment_block(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target, _image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    proc, refused = _helper_json(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "preserveAttachments": True,
            "dryRun": True,
            "blocks": [{"type": "link", "url": "https://example.com/card"}],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert "rich link cards" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert "example.com/card" not in store.get_note(target)["body"]


def test_attachment_preserving_compose_reports_postread_failure_as_committed(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target, _image_bytes = _attachment_preserving_compose_fixture(copy_store, tmp_path)
    payload = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "preserveAttachments": True,
        "blocks": [{"type": "heading", "text": "Committed once"}],
    }
    plan = copy_store.call({**payload, "dryRun": True})
    proc, failed = _helper_json(
        {
            **payload,
            "ifRevision": plan["revisionBefore"],
            "ifAttachmentSnapshotDigest": plan["attachmentSnapshotDigest"],
        },
        {
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_COMPOSE_PRESERVE_FAIL_POSTREAD": "1",
        },
    )
    assert proc.returncode != 0
    assert failed["code"] == "verification_failed"
    assert failed["committed"] is True
    assert failed["indeterminate"] is True
    with NotesStore(copy_store.path) as store:
        assert store.get_note(target)["body"].count("Committed once") == 1


def test_guarded_compose_conflict_does_not_overwrite_a_concurrent_writer(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded compose conflict",
            "blocks": [{"type": "body", "text": "Base"}],
        }
    )["identifier"]
    guarded = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "blocks": [{"type": "body", "text": "Guarded writer A"}],
    }
    plan = copy_store.call({**guarded, "dryRun": True})
    barrier = copy_store.path.parent / "compose-save"
    ready = Path(f"{barrier}.ready")
    release = Path(f"{barrier}.release")
    guarded_env = {
        **copy_store.env,
        "NOTESCTL_PRIVATE_TEST_COMPOSE_SAVE_BARRIER": str(barrier),
    }
    process = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=guarded_env,
    )
    assert process.stdin is not None
    process.stdin.write(json.dumps({**guarded, "ifRevision": plan["revisionBefore"]}))
    process.stdin.close()

    deadline = time.monotonic() + 10
    while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        stdout = process.stdout.read() if process.stdout is not None else ""
        stderr = process.stderr.read() if process.stderr is not None else ""
        pytest.fail(
            f"guarded writer did not reach save barrier: "
            f"rc={process.returncode}, stdout={stdout!r}, stderr={stderr!r}"
        )

    concurrent = copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "blocks": [{"type": "body", "text": "Concurrent writer B"}],
        }
    )
    assert concurrent["status"] == "updated"
    release.write_text("release\n", encoding="utf-8")
    process.wait(timeout=20)
    assert process.stdout is not None
    lines = [line for line in process.stdout.read().splitlines() if line.strip()]
    assert lines
    refused = json.loads(lines[-1])
    assert process.returncode != 0
    assert refused["code"] == "revision_conflict"

    with NotesStore(copy_store.path) as store:
        body = store.get_note(target)["body"]
    assert "Concurrent writer B" in body
    assert "Guarded writer A" not in body


@pytest.mark.parametrize(
    "guard_field",
    [{"dryRun": False}, {"requireNonSystemPaper": False}],
)
def test_compose_create_rejects_guard_field_presence_even_when_false(
    copy_store: CopyStoreHarness,
    guard_field: dict,
):
    title = f"Must not create guarded false {uuid.uuid4()}"
    proc, refused = _helper_json(
        {
            "action": "compose_note",
            "mode": "create",
            "title": title,
            "blocks": [{"type": "body", "text": "Must not exist"}],
            **guard_field,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    with NotesStore(copy_store.path) as store:
        assert not [row for row in store.search(title) if row["title"] == title]


def test_guarded_compose_refuses_stale_or_quick_target_before_mutation(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded compose race",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    payload = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "requireNonSystemPaper": True,
        "blocks": [{"type": "body", "text": "Must not land"}],
    }
    plan = copy_store.call({**payload, "dryRun": True})
    _raw_set_system_paper(copy_store.path, target, True)

    standalone_proc, standalone_refused = _helper_json(
        {
            **payload,
            "requireNonSystemPaper": True,
        },
        copy_store.env,
    )
    assert standalone_proc.returncode != 0
    assert standalone_refused["code"] == "unsupported_note"

    proc, refused = _helper_json(
        {**payload, "ifRevision": plan["revisionBefore"]},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "Quick Note" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert "Must not land" not in store.get_note(target)["body"]


def test_guarded_edit_refuses_system_paper_before_planning(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded edit Quick target",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    _raw_set_system_paper(copy_store.path, target, True)
    proc, refused = _helper_json(
        _edit_payload(
            target,
            text="Before",
            replacement={"text": "Must not land"},
            dry_run=True,
        ) | {"requireNonSystemPaper": True},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "Quick Note" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert "Must not land" not in store.get_note(target)["body"]


def test_guarded_edit_dry_run_refuses_unfingerprinted_attachment_payloads(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded edit attachment target",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    payload_file = tmp_path / "edit-existing.txt"
    payload_file.write_bytes(b"existing edit attachment payload\n")
    copy_store.call(
        {
            "action": "add_attachment",
            "identifier": target,
            "filePath": str(payload_file),
            "filename": payload_file.name,
        }
    )

    proc, refused = _helper_json(
        _edit_payload(
            target,
            text="Before",
            replacement={"text": "Must not land"},
            dry_run=True,
        ),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "attachment-free" in refused["message"]
    with NotesStore(copy_store.path) as store:
        assert "Must not land" not in store.get_note(target)["body"]


@needs_golden_gate
def test_guarded_workflows_accept_and_fingerprint_native_tags(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded edit tagged target",
            "blocks": [{"type": "body", "text": "Before"}, {"type": "divider"}],
        }
    )["identifier"]
    copy_store.call({"action": "add_tags", "identifier": target, "tags": ["guarded"]})

    plan = copy_store.call(
        _edit_payload(target, text="Before", replacement={"text": "After"}, dry_run=True)
    )
    assert plan["status"] == "planned"
    revision = plan["revisionBefore"]

    # A tag change is a revision change even though the plain text is the same.
    copy_store.call({"action": "add_tags", "identifier": target, "tags": ["second"]})
    proc, stale = _helper_json(
        _edit_payload(target, text="Before", replacement={"text": "After"}, if_revision=revision),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert stale["code"] == "revision_conflict"

    fresh = copy_store.call(
        _edit_payload(target, text="Before", replacement={"text": "After"}, dry_run=True)
    )
    applied = copy_store.call(
        _edit_payload(
            target, text="Before", replacement={"text": "After"}, if_revision=fresh["revisionBefore"]
        )
    )
    assert applied["status"] == "updated"
    with NotesStore(copy_store.path) as store:
        note = store.get_note(target)
    assert "After" in note["body"]
    assert note["tags"] == ["guarded", "second"]
    assert [run["uti"] for run in note["tokenRuns"]].count(HASHTAG_UTI) == 2
    assert "---" in note["markdown"] and "#guarded" in note["markdown"]

    # Guarded append and guarded delete plan on the same tagged note.
    appended = copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": target,
            "blocks": [{"type": "body", "text": "Appended"}],
            "dryRun": True,
        }
    )
    assert appended["status"] == "planned"
    trash_plan = copy_store.call({"action": "delete_note", "identifier": target, "dryRun": True})
    assert trash_plan["status"] == "planned"

    # A guarded whole-body Markdown replace would discard the token glyphs.
    proc, refused = _helper_json(
        {
            "action": "set_rich_body",
            "identifier": target,
            "mode": "replace",
            "markdown": "Replaced",
            "dryRun": True,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "discard native tags" in refused["message"]


def test_add_checklist_starts_a_new_paragraph_after_an_open_body_line(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist after open paragraph",
            "blocks": [{"type": "body", "text": "Intro"}],
        }
    )["identifier"]
    copy_store.call({"action": "add_tags", "identifier": target, "tags": ["pill"]})
    copy_store.call({"action": "add_checklist", "identifier": target, "items": ["alpha", "beta"]})

    with NotesStore(copy_store.path) as store:
        blocks = store.get_note(target)["blocks"]
    styles = [(block["style"], block["text"].strip()) for block in blocks]
    assert ("checklist", "alpha") in styles and ("checklist", "beta") in styles
    assert not any(text.endswith("alpha") and style != "checklist" for style, text in styles)

    ticked = copy_store.call(
        {"action": "set_checklist_item", "identifier": target, "match": "alpha", "done": True}
    )
    assert ticked["status"] == "updated" and ticked["index"] == 0
    by_index = copy_store.call(
        {"action": "set_checklist_item", "identifier": target, "index": 1, "done": True}
    )
    assert by_index["persistedDone"] is True


def test_guarded_edit_apply_refuses_an_attachment_added_after_planning(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native guarded edit attachment race",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    edit = _edit_payload(
        target,
        text="Before",
        replacement={"text": "Must not land"},
        dry_run=True,
    )
    plan = copy_store.call(edit)
    payload_file = tmp_path / "edit-race.txt"
    payload_file.write_bytes(b"attachment added after guarded edit planning\n")
    copy_store.call(
        {
            "action": "add_attachment",
            "identifier": target,
            "filePath": str(payload_file),
            "filename": payload_file.name,
        }
    )

    proc, refused = _helper_json(
        {
            **edit,
            "dryRun": False,
            "ifRevision": plan["revisionBefore"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "attachment-free" in refused["message"]
    with NotesStore(copy_store.path) as store:
        note = store.get_note(target)
    assert "Must not land" not in note["body"]
    assert note["attachmentCount"] == 1


def test_explicitly_unguarded_edit_remains_available_with_existing_attachments(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native unguarded attachment edit",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    payload_file = tmp_path / "edit-unguarded.txt"
    payload_file.write_bytes(b"unguarded compatibility payload\n")
    copy_store.call(
        {
            "action": "add_attachment",
            "identifier": target,
            "filePath": str(payload_file),
            "filename": payload_file.name,
        }
    )

    result = copy_store.call(
        _edit_payload(
            target,
            text="Before",
            replacement={"text": "After"},
        )
    )
    assert result["status"] == "updated"
    with NotesStore(copy_store.path) as store:
        note = store.get_note(target)
    assert "After" in note["body"]
    assert note["attachmentCount"] == 1


def test_guarded_compose_and_edit_remain_available_on_quick_notes_without_policy(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native explicit Quick policy",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    _raw_set_system_paper(copy_store.path, target, True)

    append = {
        "action": "compose_note",
        "mode": "append",
        "identifier": target,
        "blocks": [{"type": "body", "text": "Allowed append"}],
    }
    append_plan = copy_store.call({**append, "dryRun": True})
    assert append_plan["requiredNonSystemPaper"] is False
    copy_store.call({**append, "ifRevision": append_plan["revisionBefore"]})

    edit_plan = copy_store.call(
        _edit_payload(
            target,
            text="Allowed append",
            replacement={"text": "Allowed edit"},
            dry_run=True,
        )
    )
    copy_store.call(
        _edit_payload(
            target,
            text="Allowed append",
            replacement={"text": "Allowed edit"},
            if_revision=edit_plan["revisionBefore"],
        )
    )
    with NotesStore(copy_store.path) as store:
        body = store.get_note(target)["body"]
        assert "Allowed append" not in body
        assert "Allowed edit" in body


def test_edit_note_identical_plain_text_is_semantic_noop(copy_store: CopyStoreHarness):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit no-op",
            "blocks": [{"type": "body", "text": "Same body"}],
        }
    )
    note_id = created["identifier"]
    before_modified = _raw_note_modification_date(copy_store.path, note_id)
    planned = copy_store.call(
        _edit_payload(
            note_id,
            text="Same body",
            replacement={"text": "Same body"},
            dry_run=True,
        )
    )
    assert planned["wouldChange"] is False

    result = copy_store.call(
        _edit_payload(
            note_id,
            text="Same body",
            replacement={"text": "Same body"},
            if_revision=planned["revisionBefore"],
        )
    )
    assert result["status"] == "ok"
    assert result["outcome"] == "unchanged"
    assert result["changed"] is False
    assert _raw_note_modification_date(copy_store.path, note_id) == before_modified


def test_edit_note_explicit_runs_replace_mixed_inline_attributes(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit mixed runs",
            "blocks": [
                {
                    "type": "body",
                    "runs": [
                        {"text": "Mixed ", "bold": True},
                        {"text": "source", "italic": True, "highlight": "Mint"},
                    ],
                }
            ],
        }
    )
    note_id = created["identifier"]
    result = copy_store.call(
        _edit_payload(
            note_id,
            text="Mixed source",
            replacement={
                "runs": [{"text": "Explicit", "bold": True, "underline": True}]
            },
        )
    )
    assert result["status"] == "updated"
    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    body_block = next(block for block in note["blocks"] if block.get("text") == "Explicit")
    run = body_block["runs"][0]
    assert run.get("bold") is True
    assert run.get("underlined") is True
    assert not run.get("highlight")


def test_edit_note_rejects_partial_text_block_replacement_before_mutation(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit partial block",
            "blocks": [{"type": "body", "text": "prefix target suffix"}],
        }
    )
    note_id = created["identifier"]
    proc, result = _helper_json(
        _edit_payload(
            note_id,
            text="target",
            replacement={"blocks": [{"type": "body", "text": "replacement"}]},
        ),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert result["code"] == "incompatible_selection", result
    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["body"] == "Native edit partial block\nprefix target suffix"


def test_edit_note_rejects_non_title_block_for_title_selector(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Protected title",
            "blocks": [{"type": "body", "text": "Body remains"}],
        }
    )
    note_id = created["identifier"]
    proc, result = _helper_json(
        _edit_payload(
            note_id,
            text="Protected title",
            scope="title",
            replacement={"blocks": [{"type": "body", "text": "Wrong style"}]},
        ),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert result["code"] == "title_invariant"
    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["title"] == "Protected title"


def test_edit_note_native_file_guard_rejects_symlink_on_dry_run(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    source = tmp_path / "source.txt"
    source.write_text("attachment", encoding="utf-8")
    symlink = tmp_path / "source-link.txt"
    symlink.symlink_to(source)
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit file guard",
            "blocks": [{"type": "body", "text": "Replace whole paragraph"}],
        }
    )
    note_id = created["identifier"]
    proc, result = _helper_json(
        _edit_payload(
            note_id,
            text="Replace whole paragraph",
            replacement={
                "blocks": [{"type": "attachment", "file": str(symlink)}]
            },
            dry_run=True,
        ),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert result["code"] == "invalid_request"
    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["body"] == "Native edit file guard\nReplace whole paragraph"


def test_edit_note_native_file_guard_rejects_fifo_without_blocking(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    fifo = tmp_path / "source.fifo"
    os.mkfifo(fifo)
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit FIFO guard",
            "blocks": [{"type": "body", "text": "Replace whole paragraph"}],
        }
    )
    proc, result = _helper_json(
        _edit_payload(
            created["identifier"],
            text="Replace whole paragraph",
            replacement={"blocks": [{"type": "attachment", "file": str(fifo)}]},
            dry_run=True,
        ),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert result["code"] == "invalid_request"
    assert "regular file" in result["message"]


def test_edit_note_table_round_trip_and_attachment_tombstone(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit table",
            "blocks": [{"type": "body", "text": "Replace with table"}],
        }
    )
    note_id = created["identifier"]
    table_result = copy_store.call(
        _edit_payload(
            note_id,
            text="Replace with table",
            replacement={
                "blocks": [{"type": "table", "rows": [["A", "B"], ["1", "2"]]}]
            },
        )
    )
    assert table_result["status"] == "updated"
    assert table_result["createdAttachmentCount"] == 1
    table_id = table_result["createdAttachmentIdentifiers"][0]

    with NotesStore(copy_store.path) as store:
        with_table = store.get_note(note_id)
    table_attachment = next(
        attachment
        for attachment in with_table["attachments"]
        if attachment["identifier"] == table_id
    )
    table_uti = table_attachment["uti"]
    proc, replaced = _helper_json(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": note_id,
            "dryRun": False,
            # Attachment replacement remains available through the explicit
            # unguarded compatibility path. Guarded revisions deliberately
            # reject notes whose attachment payload bytes are not fingerprinted.
            "operations": [
                {
                    "op": "replace",
                    "selector": {
                        "kind": "attachment",
                        "identifier": table_id,
                        "expectedUti": table_uti,
                    },
                    "replacement": {
                        "blocks": [{"type": "body", "text": "Table replaced"}]
                    },
                    "expectedCount": 1,
                }
            ],
        },
        copy_store.env,
    )
    assert proc.returncode == 0, replaced
    assert replaced["status"] == "updated"
    assert replaced["removedAttachmentIdentifiers"] == [table_id]
    with NotesStore(copy_store.path) as store:
        after = store.get_note(note_id)
    assert after["body"] == "Native edit table\nTable replaced"
    assert not [
        attachment
        for attachment in after["attachments"]
        if attachment["identifier"] == table_id
    ]


def test_edit_note_expected_count_defaults_to_one_for_direct_helper_calls(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit count default",
            "blocks": [{"type": "body", "text": "Default count source"}],
        }
    )
    payload = _edit_payload(
        created["identifier"],
        text="Default count source",
        replacement={"text": "Default count target"},
        dry_run=True,
    )
    payload["operations"][0].pop("expectedCount")
    planned = copy_store.call(payload)
    assert planned["status"] == "planned"
    assert planned["matchedCount"] == 1
    assert planned["operations"][0]["expectedCount"] == 1


def test_edit_note_title_and_body_block_invariants_are_enforced(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit invariant title",
            "blocks": [{"type": "body", "text": "Invariant body"}],
        }
    )
    note_id = created["identifier"]
    invalid_payloads = [
        _edit_payload(
            note_id,
            text="Native edit invariant title",
            scope="title",
            replacement={"text": ""},
        ),
        _edit_payload(
            note_id,
            text="Invariant body",
            replacement={
                "blocks": [{"type": "title", "text": "Promoted body"}]
            },
        ),
    ]
    for payload in invalid_payloads:
        proc, result = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert result["code"] == "title_invariant"
    # What the workspace sends, and shows, when someone clears the title.
    cleared = _edit_payload(note_id, text="Native edit invariant title", scope="title", replacement={"blocks": []})
    assert "title can't be empty" in _helper_json(cleared, copy_store.env)[1]["message"]
    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["title"] == "Native edit invariant title"
    assert note["body"] == "Native edit invariant title\nInvariant body"

    copy_store.call(
        _edit_payload(
            note_id,
            text="Native edit invariant title",
            scope="title",
            replacement={
                "blocks": [{"type": "title", "text": "Replaced native title"}]
            },
        )
    )
    with NotesStore(copy_store.path) as store:
        replaced = store.get_note(note_id)
    assert replaced["title"] == "Replaced native title"
    assert replaced["body"] == "Replaced native title\nInvariant body"


def test_compose_prepend_preserves_a_title_only_note_and_rejects_new_titles(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {"action": "create_note", "title": "Title only before prepend", "body": ""}
    )
    note_id = created["identifier"]
    copy_store.call(
        {
            "action": "compose_note",
            "mode": "prepend",
            "identifier": note_id,
            "blocks": [{"type": "body", "text": "Prepended body"}],
        }
    )
    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["title"] == "Title only before prepend"
    assert note["body"] == "Title only before prepend\nPrepended body"
    assert [(block["style"], block["text"]) for block in note["blocks"]] == [
        ("title", "Title only before prepend"),
        ("body", "Prepended body"),
    ]

    for mode in ("prepend", "append"):
        proc, rejected = _helper_json(
            {
                "action": "compose_note",
                "mode": mode,
                "identifier": note_id,
                "blocks": [{"type": "title", "text": "Second title"}],
            },
            copy_store.env,
        )
        assert proc.returncode != 0
        assert rejected["code"] == "title_invariant"
    with NotesStore(copy_store.path) as store:
        unchanged = store.get_note(note_id)
    assert unchanged["body"] == "Title only before prepend\nPrepended body"


def test_edit_whole_paragraph_blocks_replace_and_delete_without_ghost_rows(
    copy_store: CopyStoreHarness,
):
    replaced = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Paragraph terminator replace",
            "blocks": [
                {"type": "body", "text": "Before"},
                {"type": "heading", "text": "Replace me"},
                {"type": "body", "text": "After"},
            ],
        }
    )
    copy_store.call(
        _text_edit(
            replaced["identifier"],
            text="Replace me",
            match="equals",
            replacement={
                "blocks": [
                    {"type": "subheading", "text": "Replacement one"},
                    {"type": "body", "text": "Replacement two"},
                ]
            },
            dry_run=False,
        )
    )
    with NotesStore(copy_store.path) as store:
        note = store.get_note(replaced["identifier"])
    assert note["body"] == (
        "Paragraph terminator replace\nBefore\nReplacement one\nReplacement two\nAfter"
    )
    assert [(block["style"], block["text"]) for block in note["blocks"]] == [
        ("title", "Paragraph terminator replace"),
        ("body", "Before"),
        ("subheading", "Replacement one"),
        ("body", "Replacement two"),
        ("body", "After"),
    ]

    deleted = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Paragraph terminator delete",
            "blocks": [
                {"type": "body", "text": "Before"},
                {"type": "heading", "text": "Delete me"},
                {"type": "body", "text": "After"},
            ],
        }
    )
    copy_store.call(
        _text_edit(
            deleted["identifier"],
            text="Delete me",
            match="equals",
            replacement={"blocks": []},
            dry_run=False,
        )
    )
    with NotesStore(copy_store.path) as store:
        note = store.get_note(deleted["identifier"])
    assert note["body"] == "Paragraph terminator delete\nBefore\nAfter"
    assert [(block["style"], block["text"]) for block in note["blocks"]] == [
        ("title", "Paragraph terminator delete"),
        ("body", "Before"),
        ("body", "After"),
    ]


def test_direct_helper_title_block_rules_fail_before_creating_a_note(
    copy_store: CopyStoreHarness,
):
    cases = [
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Explicit title",
            "blocks": [{"type": "title", "text": "Duplicate title"}],
        },
        {
            "action": "compose_note",
            "mode": "create",
            "blocks": [
                {"type": "body", "text": "Body first"},
                {"type": "title", "text": "Late title"},
            ],
        },
        {
            "action": "compose_note",
            "mode": "create",
            "blocks": [{"type": "title", "runs": [{"text": ""}]}],
        },
    ]
    for payload in cases:
        proc, rejected = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert rejected["code"] == "title_invariant"


def test_native_boolean_fields_reject_numbers_and_pin_readback_is_idempotent(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {"action": "create_note", "title": "Native boolean validation", "body": "Body"}
    )
    note_id = created["identifier"]
    invalid_payloads = [
        {"action": "set_pinned", "identifier": note_id, "pinned": 1},
        {
            "action": "add_checklist",
            "identifier": note_id,
            "items": ["One"],
            "checked": [1],
        },
        {
            "action": "set_checklist_item",
            "identifier": note_id,
            "index": 0,
            "done": 1,
        },
        {
            "action": "add_attachment",
            "identifier": note_id,
            "fromPasteboard": 1,
        },
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Invalid numeric inline style",
            "blocks": [
                {"type": "body", "runs": [{"text": "Body", "bold": 1}]}
            ],
        },
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Invalid numeric pasteboard",
            "blocks": [{"type": "attachment", "pasteboard": 1}],
        },
    ]
    if GOLDEN_GATE:
        invalid_payloads.append(
            {
                "action": "add_section_link",
                "identifier": note_id,
                "target": note_id,
                "clearExistingSectionLinks": 1,
            }
        )
    for payload in invalid_payloads:
        proc, rejected = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert rejected["code"] == "invalid_request"
        assert "boolean" in rejected["message"]

    first = copy_store.call(
        {"action": "set_pinned", "identifier": note_id, "pinned": True}
    )
    assert first["pinned"] is True
    second = copy_store.call(
        {"action": "set_pinned", "identifier": note_id, "pinned": True}
    )
    assert second == {
        "status": "ok",
        "changed": False,
        "pinned": True,
    }
    restored = copy_store.call(
        {"action": "set_pinned", "identifier": note_id, "pinned": False}
    )
    assert restored["pinned"] is False


@needs_golden_gate
def test_edit_note_rejects_semantic_inline_attachment_selector(
    copy_store: CopyStoreHarness,
):
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Inline attachment edit source",
            "blocks": [{"type": "body", "text": "Source body"}],
        }
    )
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Inline attachment edit target",
            "blocks": [{"type": "heading", "text": "Target heading"}],
        }
    )
    copy_store.call(
        {
            "action": "add_section_link",
            "identifier": source["identifier"],
            "target": target["identifier"],
            "heading": "Target heading",
        }
    )
    inline = next(
        row
        for row in _inline_link_rows(copy_store.path, source["identifier"])
        if not row["deleted"] and "paragraphID=" in (row["token"] or "")
    )
    proc, result = _helper_json(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": source["identifier"],
            "operations": [
                {
                    "op": "replace",
                    "selector": {
                        "kind": "attachment",
                        "identifier": inline["identifier"],
                        "expectedUti": LINK_UTI,
                    },
                    "replacement": {"blocks": []},
                    "expectedCount": 1,
                }
            ],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert result["code"] == "unsupported_attachment"


def test_edit_note_nonempty_attachment_block_guard_precedes_native_range_check():
    source = (
        Path(__file__).resolve().parents[1] / "notesctl-private.m"
    ).read_text(encoding="utf-8")
    start = source.index("static NSArray<NSDictionary *> *editResolveAttachmentSelector")
    end = source.index("static NSArray<NSDictionary *> *editResolveSelector", start)
    resolver = source[start:end]
    guard = resolver.index(
        "A non-empty attachment block replacement requires a glyph-only paragraph"
    )
    native_range_check = resolver.index("@selector(rangeForAttachment:)")
    assert guard < native_range_check


@pytest.mark.parametrize(
    ("block", "selector"),
    [
        (
            {"type": "body", "text": "Semantic body"},
            {"text": "Semantic body", "scope": "body"},
        ),
        (
            {"type": "checklist", "items": ["Semantic item"], "checked": [True]},
            {"text": "Semantic item", "scope": "body"},
        ),
    ],
)
def test_edit_note_identical_text_blocks_are_semantic_noops(
    copy_store: CopyStoreHarness,
    block: dict,
    selector: dict,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit block no-op",
            "blocks": [block],
        }
    )
    note_id = created["identifier"]
    before_modified = _raw_note_modification_date(copy_store.path, note_id)
    payload = _edit_payload(
        note_id,
        text=selector["text"],
        scope=selector["scope"],
        replacement={"blocks": [block]},
        dry_run=True,
    )
    planned = copy_store.call(payload)
    assert planned["wouldChange"] is False
    result = copy_store.call(
        {**payload, "dryRun": False, "ifRevision": planned["revisionBefore"]}
    )
    assert result["status"] == "ok"
    assert result["outcome"] == "unchanged"
    assert _raw_note_modification_date(copy_store.path, note_id) == before_modified


def _native_attachment_with_bytes(path: Path, note_identifier: str, expected: bytes) -> dict:
    with NotesStore(path) as store:
        attachments = store.get_note(note_identifier)["attachments"]
    matching = [
        attachment
        for attachment in attachments
        if any(Path(candidate).read_bytes() == expected for candidate in attachment["paths"])
    ]
    assert len(matching) == 1, attachments
    attachment = matching[0]
    assert attachment["uti"] == "public.plain-text"
    assert attachment["fileSize"] == len(expected)
    assert attachment["mediaId"] is not None
    assert attachment["mediaIdentifier"]
    return attachment


def _native_media_filename(path: Path, attachment_identifier: str) -> str | None:
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            """
            SELECT media.ZFILENAME
            FROM ZICCLOUDSYNCINGOBJECT AS attachment
            JOIN ZICCLOUDSYNCINGOBJECT AS media ON media.Z_PK = attachment.ZMEDIA
            WHERE attachment.ZIDENTIFIER = ?
            LIMIT 1
            """,
            (attachment_identifier,),
        ).fetchone()
    assert row is not None
    return row[0]


def _native_edit_staging_directories() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("notesctl-edit-*"))


def _copy_store_asset_snapshot(path: Path) -> dict[str, str]:
    root = path.parent
    snapshot: dict[str, str] = {}
    for candidate in root.rglob("*"):
        if not candidate.is_file() or candidate.name.startswith(path.name):
            continue
        relative = str(candidate.relative_to(root))
        snapshot[relative] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    return snapshot


def _native_entity_counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(path) as conn:
        return {
            kind: conn.execute(
                "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
                (ENTITY[kind],),
            ).fetchone()[0]
            for kind in ("note", "attachment", "media")
        }


def test_rich_title_import_never_collides_and_identifier_modes_are_exact(
    copy_store: CopyStoreHarness,
):
    source_folder = copy_store.call(
        {"action": "create_folder", "title": f"Rich source {uuid.uuid4()}"}
    )["identifier"]
    target_folder = copy_store.call(
        {"action": "create_folder", "title": f"Rich target {uuid.uuid4()}"}
    )["identifier"]
    title = f"Rich collision {uuid.uuid4()}"
    source = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": title,
            "folder": source_folder,
            "blocks": [{"type": "body", "text": "Original source body"}],
        }
    )
    source_id = source["identifier"]
    source_before = _raw_note_transaction_snapshot(copy_store.path, source_id)

    first = copy_store.call(
        {
            "action": "set_rich_body",
            "title": title,
            "folder": target_folder,
            "markdown": "# Imported heading\n\nImported **body**.",
            "scopeGuard": {
                "notes": [],
                "folders": [target_folder],
                "forbiddenFolderIdentifiers": [],
            },
        }
    )
    assert first["status"] == "created"
    assert first["created"] is True
    assert first["persisted"] is True
    assert first["folderIdentifier"] == target_folder
    assert first["identifier"] != source_id
    assert _created_note_location(copy_store.path, first["identifier"])[
        "folder_identifier"
    ] == target_folder
    assert _raw_note_transaction_snapshot(copy_store.path, source_id) == source_before

    first_before = _raw_note_transaction_snapshot(
        copy_store.path, first["identifier"]
    )
    second = copy_store.call(
        {
            "action": "set_rich_body",
            "title": title,
            "folder": target_folder,
            "markdown": "Second same-folder import.",
        }
    )
    assert second["status"] == "created"
    assert second["created"] is True
    assert second["identifier"] not in {source_id, first["identifier"]}
    assert _created_note_location(copy_store.path, second["identifier"])[
        "folder_identifier"
    ] == target_folder
    assert _raw_note_transaction_snapshot(copy_store.path, source_id) == source_before
    assert (
        _raw_note_transaction_snapshot(copy_store.path, first["identifier"])
        == first_before
    )

    updated = copy_store.call(
        {
            "action": "set_rich_body",
            "identifier": second["identifier"],
            "markdown": "Exact identifier replacement.",
        }
    )
    assert updated["status"] == "updated"
    assert updated["created"] is False
    assert updated["identifier"] == second["identifier"]

    rejected_before = _raw_note_transaction_snapshot(
        copy_store.path, first["identifier"]
    )
    proc, rejected = _helper_json(
        {
            "action": "append_rich",
            "title": title,
            "markdown": "Must not resolve by title.",
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "invalid_request"
    assert "exact note identifier" in rejected["message"]
    assert (
        _raw_note_transaction_snapshot(copy_store.path, first["identifier"])
        == rejected_before
    )


def test_private_markdown_reconstructs_native_paragraphs_and_tasks(
    copy_store: CopyStoreHarness,
):
    title = f"Markdown structure {uuid.uuid4()}"
    markdown = """# Heading

## Second level

### Third level

#### Fourth level

First body.

Second **bold** body.

- bullet one
- bullet two

1. numbered one
2. numbered two

- [ ] open task
- [x] done task

> quote one
>
> quote two

```
let x = 1
let y = 2
```
"""
    created = copy_store.call(
        {"action": "set_rich_body", "title": title, "markdown": markdown}
    )
    assert created["status"] == "created"
    assert created["created"] is True
    assert created["persisted"] is True

    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    # The native title must end with its own paragraph break; the block view
    # splits on style changes and would hide a glued "TitleHeading".
    assert note["body"].startswith(f"{title}\nHeading\n\nSecond level\n")
    blocks = [block for block in note["blocks"] if block.get("text")]
    # Heading levels are the inverse of the Markdown export: # -> title,
    # ## -> heading, ### and deeper -> subheading.
    assert [(block["style"], block["text"]) for block in blocks] == [
        ("title", title),
        ("title", "Heading"),
        ("heading", "Second level"),
        ("subheading", "Third level"),
        ("subheading", "Fourth level"),
        ("body", "First body."),
        ("body", "Second bold body."),
        ("bulleted", "bullet one"),
        ("bulleted", "bullet two"),
        ("numbered", "numbered one"),
        ("numbered", "numbered two"),
        ("checklist", "open task"),
        ("checklist", "done task"),
        ("body", "quote one"),
        ("body", "quote two"),
        ("monospaced", "let x = 1"),
        ("monospaced", "let y = 2"),
    ]
    assert [block.get("checked") for block in blocks[11:13]] == [False, True]
    assert all(block["blockQuote"] for block in blocks[13:15])
    assert blocks[6]["runs"][1].get("bold") is True


def test_compose_keeps_blank_blocks_at_the_start(copy_store: CopyStoreHarness):
    # A blank first block was dropped, so the text sat right under the title.
    blocks = [{"type": "body", "text": text} for text in ("", "One", "", "Two")]
    note = copy_store.call({"action": "compose_note", "mode": "create", "title": "Blank", "blocks": blocks})["identifier"]
    copy_store.call({"action": "compose_note", "mode": "append", "identifier": note, "blocks": blocks})
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note)["body"] == "Blank\n\nOne\n\nTwo\n\nOne\n\nTwo"


def test_private_markdown_keeps_every_blank_line_except_inside_a_list(copy_store: CopyStoreHarness):
    # Notes puts no space around headings or paragraphs, so a note without
    # blank lines reads as one packed block.
    markdown = """
Intro

## First

One **bold**
tail


Two
## Tight
1. a

2. b

- [x] c

> q1
>
> q2

| t |
| --- |
| 1 |

End:
- d

***
Tight divider


[link]: https://example.com

---

Last

    code
    >

```
fence
```

---
After code
"""
    created = copy_store.call({"action": "set_rich_body", "title": "Spacing", "markdown": markdown})
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    divider = "[attachment]" if GOLDEN_GATE else "\u2e3b"  # Notes on macOS 26 has no divider line
    assert note["body"].split("\n") == [
        "Spacing", "", "Intro", "", "First", "", "One bold tail", "", "", "Two", "Tight",
        "a", "b", "", "c", "", "q1", "", "q2", "", "[attachment]", "", "End:", "d",
        "", divider, "Tight divider", "", "", "", divider, "", "Last", "", "code", ">", "", "fence", "", divider, "After code",
    ]
    assert note["markdown"].count("\n---\n") == 3
    assert "1. a\n2. b" in note["markdown"]
    # The blank line inside a quote belongs to it, so the quote stays in one piece.
    with sqlite3.connect(copy_store.path) as conn:
        payload = gzip.decompress(conn.execute(
            "SELECT ZDATA FROM ZICNOTEDATA WHERE Z_PK=(SELECT ZNOTEDATA FROM ZICCLOUDSYNCINGOBJECT WHERE ZIDENTIFIER=?)",
            (created["identifier"],),
        ).fetchone()[0])
    text, runs = _extract_note_text_and_runs(_note_blob_from_payload(payload))
    quoted = "".join(part for part, run in _runs_covering_text(text, runs) if run and run.block_quote)
    assert quoted == "q1\n\nq2\n"


def test_exported_markdown_imports_with_the_same_blank_lines(copy_store: CopyStoreHarness):
    markdown = "\nOne\n\n\nTwo\n\n- a\n- b\n\n\n\n## Head\n\n1. c\n\n```\nd\n\n\ne\n```\n\n\n- [x] f\n\nEnd"

    def imported(source: str) -> dict:
        note = copy_store.call({"action": "set_rich_body", "title": "Round trip", "markdown": source})
        with NotesStore(copy_store.path) as store:
            return store.get_note(note["identifier"])

    first = imported(markdown)
    assert first["markdown"] == f"# Round trip\n{markdown}"
    second = imported(first["markdown"].removeprefix("# Round trip\n"))
    assert second["body"] == first["body"]


def test_private_markdown_keeps_literal_marks(copy_store: CopyStoreHarness):
    markdown = r"""\=\=a\=\= \==b== un==believ==able [\<u>c\</u>](https://example.com/a_(b)?q\=\=) `\=\=` \\==d==

a==1&&b==2, f(a==1,b=='x')

| \=\=e\=\= |
| --- |

```
\=\=f==
```"""
    created = copy_store.call({"action": "set_rich_body", "title": "Literal", "markdown": markdown})
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    first, code_like, _table, code = [block for block in note["blocks"][1:]]
    assert first["text"] == r"==a== ==b== unbelievable <u>c</u> \=\= \d"
    assert [run["text"] for run in first["runs"] if run.get("highlight")] == ["believ", "d"]
    assert [run["link"] for run in first["runs"] if run.get("link")] == ["https://example.com/a_(b)?q=="]
    assert code_like["text"] == "a==1&&b==2, f(a==1,b=='x')"
    assert "==e==" in note["markdown"]
    assert code["text"] == r"\=\=f=="


def test_exported_markdown_imports_with_the_same_formatting(copy_store: CopyStoreHarness):
    markdown = """
==See== **==this==**, <u>under</u> x<sup>2</sup> H<sub>2</sub>O [**New** post](https://example.com/a)

---

4. four
5. five

1) other

   7. deep

- a

* b

> one
>
> two

un<u>**real**</u> a == b, x==1 or y==2, x<mark>1 & 2</mark>y"""

    def imported(source: str) -> dict:
        note = copy_store.call({"action": "set_rich_body", "title": "Marks", "markdown": source})
        with NotesStore(copy_store.path) as store:
            return store.get_note(note["identifier"])

    first = imported(markdown)
    assert first["markdown"] == f"# Marks\n{markdown}"
    runs = [run for block in first["blocks"] for run in block["runs"]]
    assert {"text": "New", "bold": True, "link": "https://example.com/a"} in runs
    assert {"text": "See", "highlight": "Purple"} in runs
    assert [block["listStart"] for block in first["blocks"] if "listStart" in block] == [4, 7]
    second = imported(first["markdown"].removeprefix("# Marks\n"))

    def content(note: dict) -> list:  # each note has its own divider, so leave out its ID
        return [[block["style"], block["lineBreaksBefore"], block["indent"], block["blockQuote"], block.get("listStart"),
                 [{key: run[key] for key in run if key != "attachmentIdentifier"} for run in block["runs"]]]
                for block in note["blocks"]]

    assert content(second) == content(first)


@pytest.mark.parametrize("route", ["create", "append"])
def test_private_markdown_keeps_nested_lists_and_tables(route, copy_store: CopyStoreHarness):
    markdown = """- one
  - two
    - three
- four

1. first
   - inner
     1. deep
2. second

- [x] done
  - [ ] nested open

| Name | Site |
| --- | ---: |
| **Alice** \\| Bob | [home](https://example.com/) |
| | last |

After
"""
    if route == "create":
        created = copy_store.call({"action": "set_rich_body", "title": "Structure", "markdown": markdown})
    else:
        created = copy_store.call(
            {"action": "compose_note", "mode": "create", "title": "Structure",
             "blocks": [{"type": "body", "text": "Before"}]}
        )
        payload = {"action": "append_rich", "identifier": created["identifier"], "markdown": markdown}
        plan = copy_store.call({**payload, "dryRun": True})
        assert copy_store.call({**payload, "ifRevision": plan["revisionBefore"]})["persisted"] is True

    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
        attachment = note["attachments"][-1]
        table = decode_table(store.attachment_mergeable_data(attachment["id"]))["rows"]
    listed = [(b["style"], b["indent"], b["text"], b.get("checked")) for b in note["blocks"] if b["style"] in LIST_STYLES]
    assert listed == [
        ("bulleted", 0, "one", None),
        ("bulleted", 1, "two", None),
        ("bulleted", 2, "three", None),
        ("bulleted", 0, "four", None),
        ("numbered", 0, "first", None),
        ("bulleted", 1, "inner", None),
        ("numbered", 2, "deep", None),
        ("numbered", 0, "second", None),
        ("checklist", 0, "done", True),
        ("checklist", 1, "nested open", False),
    ]
    assert table == [["Name", "Site"], ["Alice | Bob", "home"], ["", "last"]]
    assert note["body"].endswith("nested open\n\n[attachment]\n\nAfter")


def test_append_rich_starts_a_new_paragraph_after_existing_content(
    copy_store: CopyStoreHarness,
):
    title = f"Rich append {uuid.uuid4()}"
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": title,
            "blocks": [{"type": "body", "text": "Existing last paragraph"}],
        }
    )
    appended = copy_store.call(
        {
            "action": "append_rich",
            "identifier": created["identifier"],
            "markdown": "## Appended heading\n\nAppended body.",
        }
    )
    assert appended["status"] == "updated"

    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    assert note["body"].endswith(
        "Existing last paragraph\nAppended heading\n\nAppended body."
    )
    blocks = [block for block in note["blocks"] if block.get("text")]
    assert [(block["style"], block["text"]) for block in blocks[-3:]] == [
        ("body", "Existing last paragraph"),
        ("heading", "Appended heading"),
        ("body", "Appended body."),
    ]


def test_add_attachment_title_always_creates_without_touching_collisions(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    folder = copy_store.call(
        {"action": "create_folder", "title": f"Attachment target {uuid.uuid4()}"}
    )["identifier"]
    title = f"Attachment collision {uuid.uuid4()}"
    collision = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": title,
            "folder": folder,
            "blocks": [{"type": "body", "text": "Do not touch this note"}],
        }
    )
    collision_before = _raw_note_transaction_snapshot(
        copy_store.path, collision["identifier"]
    )
    payload_bytes = b"attachment title create bytes\n"
    source = tmp_path / "attachment-source.txt"
    source.write_bytes(payload_bytes)

    created = copy_store.call(
        {
            "action": "add_attachment",
            "title": title,
            "folder": folder,
            "filePath": str(source),
            "filename": "created-by-title.txt",
        }
    )
    assert created["status"] == "created"
    assert created["created"] is True
    assert created["persisted"] is True
    assert created["identifier"] != collision["identifier"]
    assert created["folderIdentifier"] == folder
    assert _created_note_location(copy_store.path, created["identifier"])[
        "folder_identifier"
    ] == folder
    assert (
        _raw_note_transaction_snapshot(copy_store.path, collision["identifier"])
        == collision_before
    )
    attachment = _native_attachment_with_bytes(
        copy_store.path, created["identifier"], payload_bytes
    )
    assert _native_media_filename(
        copy_store.path, attachment["identifier"]
    ) == "created-by-title.txt"


def test_url_attachment_title_creation_returns_created_and_never_collides(
    copy_store: CopyStoreHarness,
):
    folder = copy_store.call(
        {"action": "create_folder", "title": f"URL title target {uuid.uuid4()}"}
    )["identifier"]
    title = f"URL title collision {uuid.uuid4()}"
    collision = copy_store.call(
        {
            "action": "create_note",
            "title": title,
            "body": "Existing collision must stay untouched",
            "folder": folder,
        }
    )
    collision_before = _raw_note_transaction_snapshot(
        copy_store.path, collision["identifier"]
    )

    created = copy_store.call(
        {
            "action": "add_url_attachment",
            "title": title,
            "folder": folder,
            "url": "https://example.com/",
        }
    )
    assert created["status"] == "created"
    assert created["created"] is True
    assert created["persisted"] is True
    assert created["identifier"] != collision["identifier"]
    assert created["folderIdentifier"] == folder
    assert _created_note_location(copy_store.path, created["identifier"])[
        "folder_identifier"
    ] == folder
    assert (
        _raw_note_transaction_snapshot(copy_store.path, collision["identifier"])
        == collision_before
    )

    updated = copy_store.call(
        {
            "action": "add_url_attachment",
            "identifier": created["identifier"],
            "url": "https://example.org/",
        }
    )
    assert updated["status"] == "updated"
    assert updated["created"] is False
    assert updated["identifier"] == created["identifier"]


def test_rich_link_refuses_local_hosts_and_never_fetches_them(
    copy_store: CopyStoreHarness,
):
    """A rich card downloads its page from this Mac, so local hosts are refused."""
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib hook name
            hits.append(self.path)
            body = b"<html><head><title>INTERNAL-ONLY</title></head></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    note_id = copy_store.call(
        {"action": "create_note", "title": "Local link target", "body": "Anchor"}
    )["identifier"]
    local_urls = [
        f"http://127.0.0.1:{port}/admin",
        f"http://localhost:{port}/admin",
        f"http://localhost.:{port}/admin",
        f"http://2130706433:{port}/admin",
        f"http://0x7f.1:{port}/admin",
        f"http://[::1]:{port}/admin",
        f"http://[::ffff:127.0.0.1]:{port}/admin",
        "http://192.168.1.1/status",
        "http://169.254.169.254/latest",
        "http://printer.local/",
        "http://my-mac.tailnet.ts.net/",
        "http://intranet/",
        "http://router.home.arpa/",
        "http://metadata.internal/",
        "http://127.0.0.1%2e/",
        "http://example.com%2e/",
    ]
    try:
        for url in local_urls:
            proc, refused = _helper_json(
                {"action": "add_url_attachment", "identifier": note_id, "url": url},
                copy_store.env,
            )
            assert proc.returncode != 0 and refused["code"] == "invalid_request", (url, refused)

            proc, edited = _helper_json(
                _edit_payload(
                    note_id,
                    text="Anchor",
                    replacement={"blocks": [{"type": "link", "url": url}]},
                ),
                copy_store.env,
            )
            assert proc.returncode != 0 and edited["code"] == "invalid_request", (url, edited)

        proc, composed = _helper_json(
            {
                "action": "compose_note",
                "mode": "append",
                "identifier": note_id,
                "blocks": [{"type": "link", "url": url} for url in local_urls],
            },
            copy_store.env,
        )
        assert proc.returncode != 0 and composed["code"] == "invalid_request", composed
    finally:
        server.shutdown()
        server.server_close()
    assert hits == []
    assert _body_of(copy_store.path, note_id) == "Local link target\nAnchor"


@pytest.mark.parametrize("url", ["https://münchen.invalid/", "https://xn--mnchen-3ya.invalid/"])
def test_rich_link_accepts_international_domain_names(copy_store: CopyStoreHarness, url: str):
    """Foundation re-encodes these hosts with escapes; the escape check must read the typed host."""
    note_id = copy_store.call(
        {"action": "create_note", "title": "Rich link IDN", "body": "Anchor"}
    )["identifier"]

    added = copy_store.call({"action": "add_url_attachment", "identifier": note_id, "url": url})

    assert added["status"] == "updated", added


@pytest.mark.parametrize("writer", ["add_url_attachment", "compose_note"])
def test_unguarded_rich_link_commits_body_before_preview_fetch(
    copy_store: CopyStoreHarness,
    writer: str,
):
    """An edit saved while a rich-link preview downloads must survive it."""
    note_id = copy_store.call(
        {"action": "create_note", "title": "Preview race", "body": "original body"}
    )["identifier"]
    url = "https://example.invalid/slow-preview"
    payload = (
        {"action": "add_url_attachment", "identifier": note_id, "url": url}
        if writer == "add_url_attachment"
        else {
            "action": "compose_note",
            "mode": "append",
            "identifier": note_id,
            "blocks": [{"type": "link", "url": url}],
        }
    )
    barrier = copy_store.path.parent / "link-preview-fetch"
    ready = Path(f"{barrier}.ready")
    release = Path(f"{barrier}.release")
    process = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_LINK_PREVIEW_FETCH_BARRIER": str(barrier),
        },
    )
    assert process.stdin is not None
    process.stdin.write(json.dumps(payload))
    process.stdin.close()
    deadline = time.monotonic() + 10
    while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        process.kill()
        process.wait(timeout=5)
        pytest.fail(f"{writer} never reached the preview fetch barrier")

    concurrent = copy_store.call(
        {"action": "append_rich", "identifier": note_id, "markdown": "CONCURRENT EDIT LINE"}
    )
    assert concurrent["status"] == "updated"
    release.write_text("release\n", encoding="utf-8")
    process.wait(timeout=20)
    assert process.stdout is not None
    lines = [line for line in process.stdout.read().splitlines() if line.strip()]
    result = json.loads(lines[-1])
    assert process.returncode == 0, result
    assert result["status"] == "updated"

    body = _body_of(copy_store.path, note_id)
    assert body == "Preview race\noriginal body\n[attachment]\nCONCURRENT EDIT LINE"


@pytest.mark.parametrize(
    ("filename", "stored"),
    [
        ("standalone-inherited.txt", "standalone-inherited.txt"),
        # Notes drops these characters from every attachment name.
        ('.a "quoted" 50%: name?.txt', "a quoted 50 name.txt"),
    ],
)
def test_standalone_attachment_inherited_fd_persists_exact_media_and_cleans_staging(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
    filename: str,
    stored: str,
):
    assert HELPER is not None
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Standalone inherited FD {uuid.uuid4()}",
            "body": "Body before attachment",
        }
    )
    payload_bytes = b"standalone inherited descriptor bytes\n"
    source = tmp_path / "standalone-source.txt"
    source.write_bytes(payload_bytes)
    descriptor = os.open(source, os.O_RDONLY)
    before_staging = _native_edit_staging_directories()
    try:
        proc, result = _binary_json(
            HELPER,
            {
                "action": "add_attachment",
                "identifier": created["identifier"],
                "filePath": f"/dev/fd/{descriptor}",
                "filename": filename,
                "uti": "public.plain-text",
            },
            {
                **copy_store.env,
                "NOTESCTL_PRIVATE_CAPABILITY_FDS": str(descriptor),
            },
            pass_fds=(descriptor,),
        )
    finally:
        os.close(descriptor)

    assert proc.returncode == 0, result
    assert result["status"] == "updated"
    assert result["created"] is False
    assert result["typeUTI"] == "public.plain-text"
    assert result["filename"] == stored
    assert result["fileSize"] == len(payload_bytes)
    assert result["sha256"] == (
        "sha256:" + hashlib.sha256(payload_bytes).hexdigest()
    )
    attachment = _native_attachment_with_bytes(
        copy_store.path, created["identifier"], payload_bytes
    )
    assert attachment["identifier"] == result["attachmentIdentifier"]
    assert _native_media_filename(
        copy_store.path, attachment["identifier"]
    ) == stored
    assert _native_edit_staging_directories() == before_staging


def test_standalone_attachment_extensionless_uses_detected_type_and_rejects_explicit_mismatch(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Standalone extensionless {uuid.uuid4()}",
            "body": "Body before attachment",
        }
    )
    note_id = created["identifier"]
    payload_bytes = b"extensionless attachment bytes"
    source = tmp_path / "extensionless-source"
    source.write_bytes(payload_bytes)
    before_staging = _native_edit_staging_directories()

    attached = copy_store.call(
        {
            "action": "add_attachment",
            "identifier": note_id,
            "filePath": str(source),
            "filename": "extensionless",
        }
    )
    assert attached["status"] == "updated"
    assert attached["typeUTI"]
    assert attached["typeUTI"] != "public.plain-text"
    assert attached["filename"] == "extensionless"
    with NotesStore(copy_store.path) as store:
        attachments = store.get_note(note_id)["attachments"]
    matching = [
        attachment
        for attachment in attachments
        if attachment["identifier"] == attached["attachmentIdentifier"]
    ]
    assert len(matching) == 1
    assert matching[0]["uti"] == attached["typeUTI"]
    assert matching[0]["fileSize"] == len(payload_bytes)
    assert matching[0]["mediaId"] is not None
    assert any(
        Path(candidate).read_bytes() == payload_bytes
        for candidate in matching[0]["paths"]
    )
    assert _native_edit_staging_directories() == before_staging

    before_rejection = _raw_note_transaction_snapshot(copy_store.path, note_id)
    proc, rejected = _helper_json(
        {
            "action": "add_attachment",
            "identifier": note_id,
            "filePath": str(source),
            "filename": "still-extensionless",
            "uti": "public.plain-text",
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["status"] == "error"
    assert rejected["code"] == "invalid_request"
    assert "uti does not match" in rejected["message"]
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_rejection
    assert _native_edit_staging_directories() == before_staging


def test_compose_inherited_fd_persists_exact_file_media_and_cleans_staging(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    assert HELPER is not None
    payload_bytes = b"hosted compose inherited descriptor bytes\n"
    source = tmp_path / "hosted-source.txt"
    source.write_bytes(payload_bytes)
    descriptor = os.open(source, os.O_RDONLY)
    before_staging = _native_edit_staging_directories()
    try:
        env = {
            **copy_store.env,
            "NOTESCTL_PRIVATE_CAPABILITY_FDS": str(descriptor),
        }
        proc, created = _binary_json(
            HELPER,
            {
                "action": "compose_note",
                "mode": "create",
                "title": f"Inherited FD compose {uuid.uuid4()}",
                "blocks": [
                    {"type": "body", "text": "Body before file"},
                    {
                        "type": "attachment",
                        "filePath": f"/dev/fd/{descriptor}",
                        "filename": "inherited.txt",
                        "uti": "public.plain-text",
                    },
                ],
            },
            env,
            pass_fds=(descriptor,),
        )
    finally:
        os.close(descriptor)

    assert proc.returncode == 0, created
    assert created["status"] == "created"
    assert created["warnings"] == []
    assert created["fileAttachmentsVerified"] == 1
    attachment = _native_attachment_with_bytes(
        copy_store.path, created["identifier"], payload_bytes
    )
    assert _native_media_filename(
        copy_store.path, attachment["identifier"]
    ) == "inherited.txt"
    assert _native_edit_staging_directories() == before_staging


def test_compose_second_file_failure_rolls_back_first_media_and_staging(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    assert HELPER is not None
    payload_bytes = b"first compose attachment must roll back\n"
    source = tmp_path / "first-source.txt"
    source.write_bytes(payload_bytes)
    descriptor = os.open(source, os.O_RDONLY)
    before_assets = _copy_store_asset_snapshot(copy_store.path)
    before_counts = _native_entity_counts(copy_store.path)
    before_staging = _native_edit_staging_directories()
    title = f"Compose rollback {uuid.uuid4()}"
    try:
        proc, rejected = _binary_json(
            HELPER,
            {
                "action": "compose_note",
                "mode": "create",
                "title": title,
                "blocks": [
                    {
                        "type": "attachment",
                        "filePath": f"/dev/fd/{descriptor}",
                        "filename": "first.txt",
                        "uti": "public.plain-text",
                    },
                    {
                        "type": "attachment",
                        "filePath": str(tmp_path / "missing.txt"),
                        "filename": "missing.txt",
                        "uti": "public.plain-text",
                    },
                ],
            },
            {
                **copy_store.env,
                "NOTESCTL_PRIVATE_CAPABILITY_FDS": str(descriptor),
            },
            pass_fds=(descriptor,),
        )
    finally:
        os.close(descriptor)

    assert proc.returncode != 0
    assert rejected["status"] == "error"
    assert rejected["code"] == "materialization_failed"
    with sqlite3.connect(copy_store.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT "
            "WHERE Z_ENT=? AND ZTITLE1=?",
            (ENTITY["note"], title),
        ).fetchone()[0] == 0
    assert _native_entity_counts(copy_store.path) == before_counts
    assert _copy_store_asset_snapshot(copy_store.path) == before_assets
    assert _native_edit_staging_directories() == before_staging


@pytest.mark.parametrize(
    ("label", "second_block", "extra_env", "message_fragment"),
    [
        (
            "invalid checklist",
            {
                "type": "checklist",
                "items": ["bad"],
                "checked": ["not-a-bool"],
            },
            {},
            "booleans",
        ),
        (
            "unreadable pasteboard",
            {"type": "attachment", "pasteboard": True},
            {"NOTESCTL_PRIVATE_TEST_EMPTY_PASTEBOARD": "1"},
            "Pasteboard is empty",
        ),
    ],
)
def test_compose_preflight_failure_after_file_block_has_zero_store_delta(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
    label: str,
    second_block: dict,
    extra_env: dict[str, str],
    message_fragment: str,
):
    assert HELPER is not None
    source = tmp_path / f"preflight-{label.replace(' ', '-')}.txt"
    source.write_bytes(b"preflight must prevent native media creation\n")
    descriptor = os.open(source, os.O_RDONLY)
    before_assets = _copy_store_asset_snapshot(copy_store.path)
    before_counts = _native_entity_counts(copy_store.path)
    before_staging = _native_edit_staging_directories()
    title = f"Compose preflight {label} {uuid.uuid4()}"
    try:
        proc, rejected = _binary_json(
            HELPER,
            {
                "action": "compose_note",
                "mode": "create",
                "title": title,
                "blocks": [
                    {
                        "type": "attachment",
                        "filePath": f"/dev/fd/{descriptor}",
                        "filename": "first.txt",
                        "uti": "public.plain-text",
                    },
                    second_block,
                ],
            },
            {
                **copy_store.env,
                "NOTESCTL_PRIVATE_CAPABILITY_FDS": str(descriptor),
                **extra_env,
            },
            pass_fds=(descriptor,),
        )
    finally:
        os.close(descriptor)

    assert proc.returncode != 0
    assert rejected["status"] == "error"
    assert rejected["code"] == "invalid_request"
    assert message_fragment in rejected["message"]
    with sqlite3.connect(copy_store.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT "
            "WHERE Z_ENT=? AND ZTITLE1=?",
            (ENTITY["note"], title),
        ).fetchone()[0] == 0
    assert _native_entity_counts(copy_store.path) == before_counts
    assert _copy_store_asset_snapshot(copy_store.path) == before_assets
    assert _native_edit_staging_directories() == before_staging


def test_add_attachment_persists_one_glyph_exact_bytes_and_ignores_legacy_store_dir(
    copy_store: CopyStoreHarness,
):
    payload_bytes = b"standalone native attachment exact bytes\n"
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Standalone attachment verification",
            "blocks": [{"type": "body", "text": "Body before attachment"}],
        }
    )
    with tempfile.TemporaryDirectory(prefix="notesctl-attachment-source-") as source_dir:
        source = Path(source_dir) / "source.txt"
        source.write_bytes(payload_bytes)
        env = {
            **copy_store.env,
            # This legacy variable used to outrank NOTESCTL_PRIVATE_STORE for
            # attachment assets. It now has no authority at all.
            "NOTESCTL_STORE_DIR": source_dir,
        }
        proc, result = _helper_json(
            {
                "action": "add_attachment",
                "identifier": created["identifier"],
                "filePath": str(source),
                "filename": "persisted.txt",
            },
            env,
        )
        assert proc.returncode == 0, result
        assert result["status"] == "updated"
        assert result["glyphCount"] == 1
        assert result["fileSize"] == len(payload_bytes)
        assert result["sha256"] == (
            "sha256:" + hashlib.sha256(payload_bytes).hexdigest()
        )
        assert result["filename"] == "persisted.txt"
        assert result["assetPaths"]
        copy_root = copy_store.path.parent.resolve()
        for raw_path in result["assetPaths"]:
            asset = Path(raw_path).resolve(strict=True)
            assert os.path.commonpath([copy_root, asset]) == str(copy_root)
            assert asset.read_bytes() == payload_bytes

    text, _ = decode_note_runs(
        _note_data_blob(copy_store.path, created["identifier"])
    )
    assert text.count(ATTACHMENT_CHAR) == 1
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    matching = [
        attachment
        for attachment in note["attachments"]
        if attachment["identifier"] == result["attachmentIdentifier"]
    ]
    assert len(matching) == 1
    assert matching[0]["fileSize"] == len(payload_bytes)
    assert any(Path(path).read_bytes() == payload_bytes for path in matching[0]["paths"])


def test_edit_note_file_attachment_persists_exact_bytes_and_cleans_staging(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    payload_bytes = b"native staged attachment bytes 34!"
    assert len(payload_bytes) == 34
    source = tmp_path / "verified-source.txt"
    source.write_bytes(payload_bytes)
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native staged attachment",
            "blocks": [{"type": "body", "text": "Replace with verified file"}],
        }
    )
    before_staging = _native_edit_staging_directories()
    result = copy_store.call(
        _edit_payload(
            created["identifier"],
            text="Replace with verified file",
            replacement={
                "blocks": [
                    {
                        "type": "attachment",
                        "file": str(source),
                        "filename": "verified-copy.txt",
                    }
                ]
            },
        )
    )
    assert result["status"] == "updated"
    assert _native_edit_staging_directories() == before_staging
    attachment = _native_attachment_with_bytes(
        copy_store.path, created["identifier"], payload_bytes
    )
    assert _native_media_filename(
        copy_store.path, attachment["identifier"]
    ) == "verified-copy.txt"


def test_edit_note_file_to_file_replacement_verifies_new_media_before_tombstone(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    old_bytes = b"old native file bytes"
    new_bytes = b"new native file bytes with exact payload"
    old_source = tmp_path / "old-source.txt"
    new_source = tmp_path / "new-source.txt"
    old_source.write_bytes(old_bytes)
    new_source.write_bytes(new_bytes)
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native file replacement",
            "blocks": [{"type": "body", "text": "Create old native file"}],
        }
    )
    copy_store.call(
        _edit_payload(
            created["identifier"],
            text="Create old native file",
            replacement={
                "blocks": [
                    {
                        "type": "attachment",
                        "file": str(old_source),
                        "filename": "old-source.txt",
                    }
                ]
            },
        )
    )
    old_attachment = _native_attachment_with_bytes(
        copy_store.path, created["identifier"], old_bytes
    )
    result = copy_store.call(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": created["identifier"],
            "operations": [
                {
                    "op": "replace",
                    "selector": {
                        "kind": "attachment",
                        "identifier": old_attachment["identifier"],
                        "expectedUti": old_attachment["uti"],
                    },
                    "replacement": {
                        "blocks": [
                            {
                                "type": "attachment",
                                "file": str(new_source),
                                "filename": "new-source.txt",
                            }
                        ]
                    },
                    "expectedCount": 1,
                }
            ],
        }
    )
    assert result["removedAttachmentIdentifiers"] == [old_attachment["identifier"]]
    new_attachment = _native_attachment_with_bytes(
        copy_store.path, created["identifier"], new_bytes
    )
    assert _native_media_filename(
        copy_store.path, new_attachment["identifier"]
    ) == "new-source.txt"
    assert new_attachment["identifier"] != old_attachment["identifier"]


def test_edit_note_materialization_failure_rolls_back_and_cleans_staging(
    copy_store: CopyStoreHarness,
    tmp_path: Path,
):
    source = tmp_path / "rollback-source.txt"
    source.write_text("rollback attachment bytes", encoding="utf-8")
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native edit rollback",
            "blocks": [{"type": "body", "text": "Rollback body"}],
        }
    )
    before_staging = _native_edit_staging_directories()
    env = {
        **copy_store.env,
        "NOTESCTL_EDIT_TEST_FAIL_AFTER_MATERIALIZATION": "1",
    }
    proc, result = _helper_json(
        _edit_payload(
            created["identifier"],
            text="Rollback body",
            replacement={
                "blocks": [{"type": "attachment", "file": str(source)}]
            },
        ),
        env,
    )
    assert proc.returncode != 0
    assert result["code"] == "materialization_failed"
    assert "after it has been removed from its context" not in proc.stderr
    assert _native_edit_staging_directories() == before_staging
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    assert note["body"] == "Native edit rollback\nRollback body"
    assert note["attachments"] == []


def test_edit_note_post_save_exception_is_reported_as_committed_indeterminate(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native post-save boundary",
            "blocks": [{"type": "body", "text": "Before committed exception"}],
        }
    )
    env = {
        **copy_store.env,
        "NOTESCTL_EDIT_TEST_THROW_AFTER_SAVE": "1",
    }
    proc, result = _helper_json(
        _edit_payload(
            created["identifier"],
            text="Before committed exception",
            replacement={"text": "After committed exception"},
        ),
        env,
    )
    assert proc.returncode != 0
    assert result["code"] == "verification_failed"
    assert result["committed"] is True
    assert result["indeterminate"] is True
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    assert note["body"] == (
        "Native post-save boundary\nAfter committed exception"
    )


# --- text selector match modes and occurrence -------------------------------

# A line that is only `Photos` collides with the same word in the note's prose,
# and two identical paragraphs cannot be told apart by count.
_HAZARD_BLOCKS = [
    {"type": "body", "text": "Photos is the app I use most, and Photos sync keeps my Photos library in order."},
    {"type": "body", "text": "When Photos breaks, Photos support says to restart Photos before blaming Photos."},
    {"type": "body", "text": "Photos, Photos, Photos -- Photoshop is not Photos, but Photos beats Photos."},
    {"type": "body", "text": "Photos"},
    {"type": "body", "text": "Shortcuts"},
    {"type": "body", "text": "Duplicate row"},
    {"type": "body", "text": "Duplicate row"},
]

# "Photos" as a substring across the prose, the bare row, and "Photoshop".
_HAZARD_SUBSTRING_HITS = 15


def _hazard_note(copy_store: CopyStoreHarness, title: str) -> str:
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": title,
            "blocks": _HAZARD_BLOCKS,
        }
    )
    return created["identifier"]


def _text_edit(
    note_identifier: str,
    *,
    text: str,
    replacement: dict,
    expected_count: int = 1,
    match: str | None = None,
    occurrence: int | None = None,
    dry_run: bool = True,
    if_revision: str | None = None,
) -> dict:
    selector: dict = {"kind": "text", "text": text, "scope": "body"}
    if match is not None:
        selector["match"] = match
    if occurrence is not None:
        selector["occurrence"] = occurrence
    payload: dict = {
        "action": "edit_note",
        "schemaVersion": 1,
        "identifier": note_identifier,
        "dryRun": dry_run,
        "operations": [
            {
                "op": "replace",
                "selector": selector,
                "replacement": replacement,
                "expectedCount": expected_count,
            }
        ],
    }
    if if_revision is not None:
        payload["ifRevision"] = if_revision
    return payload


def _body_of(path: Path, note_identifier: str) -> str:
    with NotesStore(path) as store:
        return store.get_note(note_identifier)["body"]


def test_edit_text_substring_mode_is_unchanged_by_the_new_match_key(
    copy_store: CopyStoreHarness,
):
    """Omitting `match` and naming `match: "substring"` must be indistinguishable."""
    note_id = _hazard_note(copy_store, "Selector substring parity")

    _, omitted = _helper_json(
        _text_edit(note_id, text="Photos", replacement={"text": "X"}, expected_count=2),
        copy_store.env,
    )
    _, explicit = _helper_json(
        _text_edit(
            note_id,
            text="Photos",
            replacement={"text": "X"},
            expected_count=2,
            match="substring",
        ),
        copy_store.env,
    )
    assert omitted["status"] == "error"
    assert omitted["code"] == "selector_conflict"
    # The message names both counts, so a person can see why nothing matched.
    assert omitted["message"] == (
        f"text selector expected 2 matches but found {_HAZARD_SUBSTRING_HITS}"
    )
    assert explicit == omitted

    # And it still succeeds at the true substring count.
    _, planned = _helper_json(
        _text_edit(
            note_id,
            text="Photos",
            replacement={"text": "X"},
            expected_count=_HAZARD_SUBSTRING_HITS,
        ),
        copy_store.env,
    )
    assert planned["status"] == "planned"
    assert planned["matchedCount"] == _HAZARD_SUBSTRING_HITS
    # A caller that never mentioned `match` gets no `match` back.
    assert "match" not in planned["operations"][0]


def test_edit_text_equals_mode_isolates_a_paragraph_that_collides_with_prose(
    copy_store: CopyStoreHarness,
):
    note_id = _hazard_note(copy_store, "Selector equals isolation")

    _, planned = _helper_json(
        _text_edit(
            note_id, text="Photos", replacement={"text": "X"}, match="equals"
        ),
        copy_store.env,
    )
    assert planned["status"] == "planned", planned
    assert planned["matchedCount"] == 1
    assert planned["operations"][0]["match"] == "equals"

    # Equality mode selects the whole paragraph, so a block replacement, which
    # can delete the paragraph, is legal.
    _, block_planned = _helper_json(
        _text_edit(note_id, text="Photos", replacement={"blocks": []}, match="equals"),
        copy_store.env,
    )
    assert block_planned["status"] == "planned", block_planned

    _, applied = _helper_json(
        _text_edit(
            note_id,
            text="Photos",
            replacement={"text": "REPLACED ROW"},
            match="equals",
            dry_run=False,
            if_revision=planned["revisionBefore"],
        ),
        copy_store.env,
    )
    assert applied["status"] == "updated", applied

    paragraphs = _body_of(copy_store.path, note_id).split("\n")
    assert "REPLACED ROW" in paragraphs
    # Every prose mention of Photos survived untouched.
    assert paragraphs.count("Photos") == 0
    assert any("Photoshop is not Photos" in line for line in paragraphs)
    assert sum(line.count("Photos") for line in paragraphs) == _HAZARD_SUBSTRING_HITS - 1


def test_edit_miss_names_the_scope_that_holds_the_text(copy_store: CopyStoreHarness):
    note_id = copy_store.call({"action": "create_note", "title": "Quarterly plan", "body": "Ship it"})["identifier"]

    def attempt(text: str, scope: str) -> dict:
        payload = _edit_payload(note_id, text=text, replacement={"text": "X"}, scope=scope, dry_run=True)
        return _helper_json(payload, copy_store.env)[1]

    missed = attempt("Quarterly", "body")
    assert missed["code"] == "selector_conflict"
    assert missed["message"] == (
        'text selector expected 1 matches but found 0 in the body, but the text is in the title (1 match). '
        'Use scope "title" or "all"'
    )
    assert attempt("Quarterly", "title")["status"] == "planned"
    assert 'Use scope "body" or "all"' in attempt("Ship", "title")["message"]
    assert attempt("Nowhere", "body")["message"] == "text selector expected 1 matches but found 0"


def test_edit_text_equals_mode_still_honors_expected_count(
    copy_store: CopyStoreHarness,
):
    """expectedCount keeps its safety role: ambiguity fails loudly in equals mode."""
    note_id = _hazard_note(copy_store, "Selector equals ambiguity")

    _, ambiguous = _helper_json(
        _text_edit(
            note_id, text="Duplicate row", replacement={"text": "X"}, match="equals"
        ),
        copy_store.env,
    )
    assert ambiguous["status"] == "error"
    assert ambiguous["code"] == "selector_conflict"
    assert ambiguous["message"] == "text selector expected 1 matches but found 2"

    _, overstated = _helper_json(
        _text_edit(
            note_id,
            text="Photos",
            replacement={"text": "X"},
            expected_count=2,
            match="equals",
        ),
        copy_store.env,
    )
    assert overstated["status"] == "error"
    assert overstated["code"] == "selector_conflict"
    assert overstated["message"] == "text selector expected 2 matches but found 1"


def test_edit_text_occurrence_addresses_one_of_two_identical_paragraphs(
    copy_store: CopyStoreHarness,
):
    """Deleting one of two identical paragraphs is impossible at any count without this."""
    note_id = _hazard_note(copy_store, "Selector occurrence identical")

    _, planned = _helper_json(
        _text_edit(
            note_id,
            text="Duplicate row",
            replacement={"text": "SECOND ONLY"},
            expected_count=2,
            match="equals",
            occurrence=2,
        ),
        copy_store.env,
    )
    assert planned["status"] == "planned", planned
    # Two candidates were verified; exactly one became a target.
    assert planned["operations"][0]["expectedCount"] == 2
    assert planned["matchedCount"] == 1
    assert planned["operations"][0]["occurrence"] == 2

    _, applied = _helper_json(
        _text_edit(
            note_id,
            text="Duplicate row",
            replacement={"text": "SECOND ONLY"},
            expected_count=2,
            match="equals",
            occurrence=2,
            dry_run=False,
            if_revision=planned["revisionBefore"],
        ),
        copy_store.env,
    )
    assert applied["status"] == "updated", applied

    paragraphs = _body_of(copy_store.path, note_id).split("\n")
    assert paragraphs.count("Duplicate row") == 1
    assert paragraphs.count("SECOND ONLY") == 1
    assert paragraphs.index("Duplicate row") < paragraphs.index("SECOND ONLY")


def test_edit_text_occurrence_cannot_exceed_expected_count(
    copy_store: CopyStoreHarness,
):
    """occurrence narrows a verified match set; it never lowers what must be there."""
    note_id = _hazard_note(copy_store, "Selector occurrence bound")

    _, rejected = _helper_json(
        _text_edit(
            note_id,
            text="Duplicate row",
            replacement={"text": "X"},
            expected_count=1,
            match="equals",
            occurrence=2,
        ),
        copy_store.env,
    )
    assert rejected["status"] == "error"
    assert rejected["code"] == "invalid_request"
    assert "occurrence cannot exceed expectedCount" in rejected["message"]


def test_edit_multi_operation_selectors_resolve_against_the_pre_edit_document(
    copy_store: CopyStoreHarness,
):
    """Every selector in a batch resolves against the pre-edit document.

    Operation 2 selects `Photos`, which operation 1 is about to create a second
    copy of.  If selectors resolved incrementally, operation 2 would see two
    matches and its expectedCount of 1 would fail.  It must see the pre-edit
    document, where there is exactly one.
    """
    note_id = _hazard_note(copy_store, "Selector pre-edit resolution")

    payload = {
        "action": "edit_note",
        "schemaVersion": 1,
        "identifier": note_id,
        "dryRun": False,
        "operations": [
            {
                "op": "replace",
                "selector": {
                    "kind": "text",
                    "text": "Shortcuts",
                    "scope": "body",
                    "match": "equals",
                },
                "replacement": {"text": "Photos"},
                "expectedCount": 1,
            },
            {
                "op": "replace",
                "selector": {
                    "kind": "text",
                    "text": "Photos",
                    "scope": "body",
                    "match": "equals",
                },
                "replacement": {"text": "Apps"},
                "expectedCount": 1,
            },
        ],
    }
    _, applied = _helper_json(payload, copy_store.env)
    assert applied["status"] == "updated", applied
    assert applied["matchedCount"] == 2

    paragraphs = _body_of(copy_store.path, note_id).split("\n")
    # Operation 1's new `Photos` row survived: operation 2 never saw it.
    assert paragraphs.count("Photos") == 1
    assert paragraphs.count("Apps") == 1
    assert "Shortcuts" not in paragraphs
    assert paragraphs.index("Apps") < paragraphs.index("Photos")


# --- blank paragraph selector -----------------------------------------------

def _blank_row_note(copy_store: CopyStoreHarness, title: str) -> str:
    markers = ("__BLANK_HEADING_A__", "__BLANK_HEADING_B__", "__BLANK_CHECKLIST__")
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": title,
            "blocks": [
                {"type": "body", "text": "Prose row"},
                {"type": "heading", "text": markers[0]},
                {"type": "heading", "text": markers[1]},
                {
                    "type": "checklist",
                    "items": [markers[2], "Packed", "Shipped"],
                    "checked": [False, False, True],
                },
                {"type": "heading", "text": "Keeper"},
            ],
        }
    )
    note_identifier = created["identifier"]
    # Produce the blank rows through the native mergeable-string editor.
    copy_store.call(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": note_identifier,
            "operations": [
                {
                    "op": "replace",
                    "selector": {
                        "kind": "text",
                        "text": marker,
                        "scope": "body",
                        "match": "equals",
                    },
                    "replacement": {"text": ""},
                    "expectedCount": 1,
                }
                for marker in markers
            ],
        }
    )
    attributes = copy_store.call(
        {"action": "dump_attributes", "identifier": note_identifier}
    )
    assert attributes["runs"], "native fixture has no readable attributed content"
    listed = copy_store.call(
        {"action": "list_paragraphs", "identifier": note_identifier}
    )
    visible = {paragraph["text"] for paragraph in listed["paragraphs"]}
    assert {title, "Prose row", "Packed", "Shipped", "Keeper"}.issubset(visible)
    assert not set(markers) & visible
    return note_identifier


def _blank_edit(
    note_identifier: str,
    *,
    style: str,
    expected_count: int = 1,
    occurrence: int | None = None,
    dry_run: bool = True,
    if_revision: str | None = None,
    replacement: dict | None = None,
) -> dict:
    selector: dict = {"kind": "blank", "style": style}
    if occurrence is not None:
        selector["occurrence"] = occurrence
    payload: dict = {
        "action": "edit_note",
        "schemaVersion": 1,
        "identifier": note_identifier,
        "dryRun": dry_run,
        "operations": [
            {
                "op": "replace",
                "selector": selector,
                "replacement": replacement if replacement is not None else {"blocks": []},
                "expectedCount": expected_count,
            }
        ],
    }
    if if_revision is not None:
        payload["ifRevision"] = if_revision
    return payload


def test_edit_blank_selector_reaches_paragraphs_no_literal_can_name(
    copy_store: CopyStoreHarness,
):
    note_id = _blank_row_note(copy_store, "Blank selector headings")

    _, planned = _helper_json(
        _blank_edit(note_id, style="heading", expected_count=2), copy_store.env
    )
    assert planned["status"] == "planned", planned
    assert planned["matchedCount"] == 2
    assert planned["operations"][0]["selectorKind"] == "blank"
    assert planned["operations"][0]["style"] == "heading"
    assert planned["wouldChange"] is True

    _, applied = _helper_json(
        _blank_edit(
            note_id,
            style="heading",
            expected_count=2,
            dry_run=False,
            if_revision=planned["revisionBefore"],
        ),
        copy_store.env,
    )
    assert applied["status"] == "updated", applied

    paragraphs = _body_of(copy_store.path, note_id).split("\n")
    # The rows are gone, not merely emptied -- and the styled rows that carry
    # text are untouched.
    assert "Keeper" in paragraphs
    assert "Packed" in paragraphs and "Shipped" in paragraphs
    assert paragraphs.count("") == 1  # only the blank checklist row is left


def test_edit_blank_selector_never_matches_a_review_card_row(
    copy_store: CopyStoreHarness,
):
    """`Packed` and `Shipped` are checklist rows with text; they are not blank."""
    note_id = _blank_row_note(copy_store, "Blank selector note")

    _, planned = _helper_json(
        _blank_edit(note_id, style="checklist", expected_count=1), copy_store.env
    )
    assert planned["status"] == "planned", planned
    assert planned["matchedCount"] == 1

    _, applied = _helper_json(
        _blank_edit(
            note_id,
            style="checklist",
            expected_count=1,
            dry_run=False,
            if_revision=planned["revisionBefore"],
        ),
        copy_store.env,
    )
    assert applied["status"] == "updated", applied

    paragraphs = _body_of(copy_store.path, note_id).split("\n")
    assert "Packed" in paragraphs
    assert "Shipped" in paragraphs


def test_edit_blank_selector_expected_count_covers_every_blank_of_that_style(
    copy_store: CopyStoreHarness,
):
    note_id = _blank_row_note(copy_store, "Blank selector count guard")

    _, understated = _helper_json(
        _blank_edit(note_id, style="heading", expected_count=1), copy_store.env
    )
    assert understated["status"] == "error"
    assert understated["code"] == "selector_conflict"
    assert understated["message"] == "blank selector expected 1 matches but found 2"

    _, overstated = _helper_json(
        _blank_edit(note_id, style="checklist", expected_count=2), copy_store.env
    )
    assert overstated["status"] == "error"
    assert overstated["code"] == "selector_conflict"
    assert overstated["message"] == "blank selector expected 2 matches but found 1"

    # A style with no blank rows at all is a miss, never a silent no-op.
    _, absent = _helper_json(
        _blank_edit(note_id, style="numbered", expected_count=1), copy_store.env
    )
    assert absent["code"] == "selector_conflict"
    assert absent["message"] == "blank selector expected 1 matches but found 0"


def test_edit_blank_selector_occurrence_picks_one_of_several(
    copy_store: CopyStoreHarness,
):
    note_id = _blank_row_note(copy_store, "Blank selector occurrence")

    _, planned = _helper_json(
        _blank_edit(note_id, style="heading", expected_count=2, occurrence=2),
        copy_store.env,
    )
    assert planned["status"] == "planned", planned
    assert planned["operations"][0]["expectedCount"] == 2
    assert planned["operations"][0]["occurrence"] == 2
    assert planned["matchedCount"] == 1

    _, applied = _helper_json(
        _blank_edit(
            note_id,
            style="heading",
            expected_count=2,
            occurrence=2,
            dry_run=False,
            if_revision=planned["revisionBefore"],
        ),
        copy_store.env,
    )
    assert applied["status"] == "updated", applied
    assert _body_of(copy_store.path, note_id).split("\n").count("") == 2

    _, rejected = _helper_json(
        _blank_edit(note_id, style="heading", expected_count=1, occurrence=2),
        copy_store.env,
    )
    assert rejected["code"] == "invalid_request"
    assert "occurrence cannot exceed expectedCount" in rejected["message"]


def test_edit_blank_selector_refuses_anything_but_deletion(
    copy_store: CopyStoreHarness,
):
    note_id = _blank_row_note(copy_store, "Blank selector delete only")

    for replacement in (
        {"text": "Filled in"},
        {"runs": [{"text": "Filled in"}]},
        {"blocks": [{"type": "heading", "text": "Filled in"}]},
    ):
        _, rejected = _helper_json(
            _blank_edit(
                note_id, style="heading", expected_count=2, replacement=replacement
            ),
            copy_store.env,
        )
        assert rejected["status"] == "error", rejected
        assert rejected["code"] == "incompatible_selection"
        assert "empty replacement.blocks" in rejected["message"]


def test_edit_blank_selector_rejects_an_unstyled_or_unknown_style(
    copy_store: CopyStoreHarness,
):
    note_id = _blank_row_note(copy_store, "Blank selector style guard")

    for style in ("body", "title", "code", "", "anything"):
        _, rejected = _helper_json(
            _blank_edit(note_id, style=style, expected_count=1), copy_store.env
        )
        assert rejected["status"] == "error", rejected
        assert rejected["code"] == "invalid_request"
        assert "blank selector style must be" in rejected["message"]


def _insert_payload(note_id: str, selector: dict, blocks: list[dict], **overrides) -> dict:
    payload = {
        "action": "edit_note",
        "schemaVersion": 1,
        "identifier": note_id,
        "dryRun": False,
        "operations": [
            {
                "op": "insert_after",
                "selector": selector,
                "replacement": {"blocks": blocks},
                "expectedCount": overrides.pop("expected_count", 1),
            }
        ],
    }
    payload.update(overrides)
    return payload


def test_insert_after_text_anchor_lands_directly_below_and_keeps_the_anchor(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Insert after heading",
            "blocks": [
                {"type": "heading", "text": "Screenshots"},
                {"type": "body", "text": "Tail paragraph"},
            ],
        }
    )
    note_id = created["identifier"]
    result = copy_store.call(
        _insert_payload(
            note_id,
            {"kind": "text", "text": "Screenshots", "match": "equals", "scope": "body"},
            [{"type": "body", "text": "Inserted line"}],
        )
    )
    assert result["status"] == "updated"
    assert result["changed"] is True
    assert result["operations"][0]["op"] == "insert_after"

    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["body"] == (
        "Insert after heading\nScreenshots\nInserted line\nTail paragraph"
    )
    styles = [(block["style"], block["text"]) for block in note["blocks"]]
    # The anchor keeps its own style; the inserted paragraph keeps the style it
    # was written with; the paragraph that followed is untouched.
    assert ("heading", "Screenshots") in styles
    assert ("body", "Inserted line") in styles
    assert ("body", "Tail paragraph") in styles


def test_insert_after_styled_anchor_addresses_a_heading_by_position(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Insert after styled",
            "blocks": [
                {"type": "subheading", "text": "First"},
                {"type": "body", "text": "Alpha"},
                {"type": "subheading", "text": "Second"},
                {"type": "body", "text": "Beta"},
            ],
        }
    )
    note_id = created["identifier"]
    result = copy_store.call(
        _insert_payload(
            note_id,
            {"kind": "styled", "style": "subheading", "occurrence": 2},
            [{"type": "body", "text": "Under second"}],
            expected_count=2,
        )
    )
    assert result["status"] == "updated"
    assert result["operations"][0]["selectorKind"] == "styled"
    assert result["operations"][0]["style"] == "subheading"

    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    assert note["body"] == (
        "Insert after styled\nFirst\nAlpha\nSecond\nUnder second\nBeta"
    )


def test_insert_after_the_last_paragraph_keeps_the_anchor_style(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Insert at the end",
            "blocks": [{"type": "heading", "text": "Trailing heading"}],
        }
    )
    note_id = created["identifier"]
    copy_store.call(
        _insert_payload(
            note_id,
            {"kind": "styled", "style": "heading", "occurrence": 1},
            [{"type": "body", "text": "After the end"}],
        )
    )

    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    styles = {block["text"]: block["style"] for block in note["blocks"]}
    # Appending a bare separator would have stripped the heading's style: the
    # anchor's terminator is what carries it.
    assert styles["Trailing heading"] == "heading"
    assert styles["After the end"] == "body"


def test_insert_after_styled_selector_is_rejected_for_replace(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Styled replace guard",
            "blocks": [{"type": "heading", "text": "Guarded"}],
        }
    )
    proc, rejected = _helper_json(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": created["identifier"],
            "dryRun": True,
            "operations": [
                {
                    "op": "replace",
                    "selector": {"kind": "styled", "style": "heading"},
                    "replacement": {"blocks": []},
                    "expectedCount": 1,
                }
            ],
        },
        copy_store.env,
    )
    assert proc.returncode != 0 or rejected["status"] == "error"
    assert rejected["code"] == "incompatible_selection"
    assert "insert_after" in rejected["message"]


def test_insert_after_selector_conflict_reports_the_real_count(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Insert count guard",
            "blocks": [
                {"type": "subheading", "text": "One"},
                {"type": "subheading", "text": "Two"},
            ],
        }
    )
    proc, rejected = _helper_json(
        _insert_payload(
            created["identifier"],
            {"kind": "styled", "style": "subheading", "occurrence": 1},
            [{"type": "body", "text": "Nope"}],
            expected_count=1,
        ),
        copy_store.env,
    )
    assert proc.returncode != 0 or rejected["status"] == "error"
    assert rejected["code"] == "selector_conflict"
    assert "expected 1 matches but found 2" in rejected["message"]


def _chip_headed_note(copy_store: CopyStoreHarness) -> tuple[str, str]:
    """Seed four subheadings, one of them a lone chip token.

    The third subheading holds nothing but an inline attachment token, so its
    visible text ("Screenshots") lives in the chip and its decoded text is the
    glyph alone.
    """
    created = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Chip note",
            "blocks": [
                {"type": "subheading", "text": "Sources"},
                {"type": "subheading", "text": "Screenshots"},
                {"type": "subheading", "text": "__NATIVE_CHIP__"},
                {"type": "subheading", "text": "Features"},
                {"type": "body", "text": "Tail"},
            ],
        }
    )
    note_id = created["identifier"]
    fixture = copy_store.make_native_fixture(
        {
            "identifier": note_id,
            "placeholder": "__NATIVE_CHIP__",
        }
    )
    chip_id = fixture["attachmentIdentifier"]
    attributes = copy_store.call(
        {"action": "dump_attributes", "identifier": note_id}
    )
    assert any(
        "NSAttachment" in run.get("attributes", {}) for run in attributes["runs"]
    ), "native fixture has no readable inline attachment run"
    listed = copy_store.call({"action": "list_paragraphs", "identifier": note_id})
    visible = {paragraph["text"] for paragraph in listed["paragraphs"]}
    assert {"Chip note", "Sources", "Screenshots", "Features", "Tail"}.issubset(
        visible
    )
    assert "__NATIVE_CHIP__" not in visible
    return note_id, chip_id


def test_styled_selector_counts_a_token_only_subheading(copy_store: CopyStoreHarness):
    note_id, _ = _chip_headed_note(copy_store)

    result = copy_store.call(
        _insert_payload(
            note_id,
            {"kind": "styled", "style": "subheading", "occurrence": 3},
            [{"type": "body", "text": "Under the chip"}],
            expected_count=4,
        )
    )
    # Four subheadings, and the chip-only row is one of them: counting only the
    # rows with quotable text would report three and fail the whole edit. This
    # uses the explicit unguarded path because guarded revisions fail closed on
    # notes with attachment payloads that are not fingerprinted.
    assert result["status"] == "updated"
    assert result["operations"][0]["expectedCount"] == 4
    assert result["matchedCount"] == 1


def test_insert_after_lands_below_the_token_only_subheading(copy_store: CopyStoreHarness):
    note_id, _ = _chip_headed_note(copy_store)

    result = copy_store.call(
        _insert_payload(
            note_id,
            {"kind": "styled", "style": "subheading", "occurrence": 3},
            [{"type": "body", "text": "Under the chip"}],
            expected_count=4,
        )
    )
    assert result["status"] == "updated"

    with NotesStore(copy_store.path) as store:
        note = store.get_note(note_id)
    blocks = note["blocks"]
    # The chip row is the paragraph whose only run is the attachment glyph;
    # its text reads as the chip's label, the way Notes shows it.
    chip_index = next(
        index
        for index, block in enumerate(blocks)
        if [run.get("attachmentMarker") for run in block.get("runs", [])] == [True]
    )
    assert blocks[chip_index + 1]["text"] == "Under the chip"
    # The anchor keeps its style and its chip; only a paragraph was added.
    styles = [(block["style"], block["text"]) for block in blocks]
    assert blocks[chip_index]["style"] == "subheading"
    assert ("body", "Under the chip") in styles
    assert ("subheading", "Features") in styles


def test_styled_count_mismatch_still_fails_closed_with_the_chip_counted(
    copy_store: CopyStoreHarness,
):
    note_id, _ = _chip_headed_note(copy_store)

    proc, rejected = _helper_json(
        _insert_payload(
            note_id,
            {"kind": "styled", "style": "subheading", "occurrence": 1},
            [{"type": "body", "text": "Nope"}],
            expected_count=3,
        ),
        copy_store.env,
    )
    assert proc.returncode != 0 or rejected["status"] == "error"
    assert rejected["code"] == "selector_conflict"
    assert "expected 3 matches but found 4" in rejected["message"]


def test_a_tag_with_a_space_is_refused_with_a_message_that_says_so(copy_store: CopyStoreHarness):
    note_id = copy_store.call({"action": "create_note", "title": f"Spaced tag {uuid.uuid4()}", "body": "Body"})["identifier"]
    proc, refused = _helper_json({"action": "add_tags", "identifier": note_id, "tags": ["two words"]}, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert "cannot contain spaces" in refused["message"]


def test_add_tags_deduplicates_requests_places_at_end_and_is_retry_safe(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Native tag idempotency {uuid.uuid4()}",
            "body": "Body before tags",
        }
    )
    note_id = created["identifier"]
    first = copy_store.call(
        {
            "action": "add_tags",
            "identifier": note_id,
            "tags": ["Coding", "#coding", "Research", "RESEARCH"],
        }
    )
    assert first == {
        **first,
        "status": "updated",
        "identifier": note_id,
        "tags": ["coding", "research"],
        "changed": True,
        "added": ["coding", "research"],
        "repaired": [],
        "alreadyPresent": [],
        "placement": "end",
        "persisted": True,
        "persistedTags": ["coding", "research"],
        "tagOccurrences": {"coding": 1, "research": 1},
        "duplicateTags": [],
        "placementVerified": True,
        "tokenIdentifiers": {"coding": "CODING", "research": "RESEARCH"},
        "tokenIdentifiersVerified": True,
        "nativeTagQueryVerified": True,
    }

    rows = [row for row in _inline_hashtag_rows(copy_store.path, note_id) if not row["deleted"]]
    assert {row["token"] for row in rows} == {"CODING", "RESEARCH"}
    token_by_id = {row["identifier"].casefold(): row["token"] for row in rows}
    text, runs = decode_note_runs(_note_data_blob(copy_store.path, note_id))
    offset = 0
    hashtag_runs: list[tuple[int, str]] = []
    for run in runs:
        if run.attachment_uti == HASHTAG_UTI:
            hashtag_runs.append(
                (offset, token_by_id[run.attachment_id.casefold()])
            )
        offset += run.length
    assert [tag for _, tag in hashtag_runs] == ["CODING", "RESEARCH"]
    suffix = text[hashtag_runs[0][0] :]
    assert all(character.isspace() or character == ATTACHMENT_CHAR for character in suffix)

    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)
    retried = copy_store.call(
        {
            "action": "add_tags",
            "identifier": note_id,
            "tags": ["coding", "research", "coding"],
        }
    )
    assert retried["status"] == "updated"
    assert retried["changed"] is False
    assert retried["added"] == []
    assert retried["repaired"] == []
    assert retried["alreadyPresent"] == ["coding", "research"]
    assert retried["placementVerified"] is True
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
    assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows

    mixed_note = copy_store.call(
        {
            "action": "create_note",
            "title": f"Native tag mixed retry {uuid.uuid4()}",
            "body": "Body before mixed retry",
        }
    )["identifier"]
    copy_store.call(
        {"action": "add_tags", "identifier": mixed_note, "tags": ["coding"]}
    )
    mixed = copy_store.call(
        {
            "action": "add_tags",
            "identifier": mixed_note,
            "tags": ["coding", "research", "coding"],
        }
    )
    assert mixed["changed"] is True
    assert mixed["added"] == ["research"]
    assert mixed["repaired"] == []
    assert mixed["alreadyPresent"] == ["coding"]
    assert mixed["persistedTags"] == ["coding", "research"]
    assert mixed["tagOccurrences"] == {"coding": 1, "research": 1}
    assert mixed["duplicateTags"] == []
    assert mixed["placementVerified"] is True
    assert mixed["nativeTagQueryVerified"] is True


def test_add_tags_repairs_legacy_tokens_in_place_and_remove_handles_both_forms(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Legacy hashtag repair {uuid.uuid4()}",
            "body": "Body before tags",
        }
    )
    note_id = created["identifier"]
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    body_before = _note_data_blob(copy_store.path, note_id)
    fixture = copy_store.make_native_fixture(
        {
            "action": "legacy_hashtag_token",
            "identifier": note_id,
            "tag": "coding",
        }
    )
    assert fixture["changed"] == 1
    legacy_rows = [
        row
        for row in _inline_hashtag_rows(copy_store.path, note_id)
        if not row["deleted"]
    ]
    assert [row["token"] for row in legacy_rows] == ["coding"]

    repaired = copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["Coding"]}
    )
    assert repaired["changed"] is True
    assert repaired["added"] == []
    assert repaired["repaired"] == ["coding"]
    assert repaired["alreadyPresent"] == ["coding"]
    assert repaired["tokenIdentifiers"] == {"coding": "CODING"}
    assert repaired["tokenIdentifiersVerified"] is True
    assert repaired["nativeTagQueryVerified"] is True
    assert _note_data_blob(copy_store.path, note_id) == body_before
    canonical_rows = [
        row
        for row in _inline_hashtag_rows(copy_store.path, note_id)
        if not row["deleted"]
    ]
    assert [row["token"] for row in canonical_rows] == ["CODING"]

    retried = copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    assert retried["changed"] is False
    assert retried["repaired"] == []

    copy_store.make_native_fixture(
        {
            "action": "legacy_hashtag_token",
            "identifier": note_id,
            "tag": "coding",
        }
    )
    removed = copy_store.call(
        {"action": "remove_tags", "identifier": note_id, "tags": ["coding"]}
    )
    assert removed["removed"] == ["coding"]
    assert not [
        row
        for row in _inline_hashtag_rows(copy_store.path, note_id)
        if not row["deleted"]
    ]


def test_add_tags_retry_fails_closed_after_trailing_content_drift(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Tag placement drift {uuid.uuid4()}",
            "body": "Body",
        }
    )
    note_id = created["identifier"]
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": note_id,
            "blocks": [{"type": "body", "text": "Trailing drift"}],
        }
    )
    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)

    proc, rejected = _helper_json(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["status"] == "error"
    assert rejected["code"] == "verification_failed"
    assert "not at the end" in rejected["message"]
    assert "committed" not in rejected
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
    assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows

    proc, mixed = _helper_json(
        {
            "action": "add_tags",
            "identifier": note_id,
            "tags": ["coding", "research"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert mixed["code"] == "verification_failed"
    assert "committed" not in mixed
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
    assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows


def test_add_tags_distinguishes_committed_and_noop_verification_failures(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Tag committed verification failure {uuid.uuid4()}",
            "body": "Body",
        }
    )
    note_id = created["identifier"]
    failing_env = {
        **copy_store.env,
        "NOTESCTL_PRIVATE_TEST_TAG_VERIFY_FAILURE": "1",
    }
    proc, committed = _helper_json(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]},
        failing_env,
    )
    assert proc.returncode != 0
    assert committed["code"] == "verification_failed"
    assert committed["committed"] is True
    assert committed["indeterminate"] is True

    recovered = copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    assert recovered["changed"] is False
    assert recovered["persistedTags"] == ["coding"]
    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)

    proc, noop = _helper_json(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]},
        failing_env,
    )
    assert proc.returncode != 0
    assert noop["code"] == "verification_failed"
    assert "committed" not in noop
    assert "indeterminate" not in noop
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
    assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows


def test_add_tags_reports_terminal_historical_duplicates_without_removing_them(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_note",
            "title": f"Historical tag duplicates {uuid.uuid4()}",
            "body": "Body",
        }
    )
    note_id = created["identifier"]
    copy_store.make_native_fixture(
        {
            "action": "duplicate_hashtag",
            "identifier": note_id,
            "tag": "coding",
            "count": 2,
        }
    )
    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)
    result = copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    assert result["changed"] is False
    assert result["repaired"] == []
    assert result["alreadyPresent"] == ["coding"]
    assert result["tagOccurrences"] == {"coding": 2}
    assert result["duplicateTags"] == ["coding"]
    assert result["placementVerified"] is True
    assert result["nativeTagQueryVerified"] is True
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
    assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows


def test_add_tags_uses_apples_exact_unicode_and_punctuation_identities(
    copy_store: CopyStoreHarness,
):
    suffix = uuid.uuid4().hex[:8]
    requested = [
        f"foo-bar-{suffix}",
        f"foo.bar.{suffix}",
        f"résumé-{suffix}",
        f"Straße-{suffix}",
        f"👨\u200d💻-{suffix}",
    ]
    expected_tokens = {
        requested[0]: f"FOO-BAR-{suffix.upper()}",
        requested[1]: f"FOO.BAR.{suffix.upper()}",
        requested[2]: f"RÉSUMÉ-{suffix.upper()}",
        requested[3]: f"STRASSE-{suffix.upper()}",
        requested[4]: f"👨\u200d💻-{suffix.upper()}",
    }
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Native tag identity {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    result = copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": requested}
    )
    assert result["tags"] == requested
    assert result["added"] == requested
    assert result["tokenIdentifiers"] == expected_tokens
    assert result["tokenIdentifiersVerified"] is True
    assert result["nativeTagQueryVerified"] is True
    active_rows = [
        row
        for row in _inline_hashtag_rows(copy_store.path, note_id)
        if not row["deleted"]
    ]
    assert {row["alt_text"]: row["token"] for row in active_rows} == {
        f"#{display}": token for display, token in expected_tokens.items()
    }


def test_add_tags_never_reinterprets_lossy_legacy_aliases(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Lossy aliases {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    aliases = ["foobar", "rsum", "strae"]
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": aliases}
    )
    for alias in aliases:
        copy_store.make_native_fixture(
            {
                "action": "legacy_hashtag_token",
                "identifier": note_id,
                "tag": alias,
            }
        )

    requested = ["foo-bar", "foo.bar", "résumé", "Straße"]
    result = copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": requested}
    )
    assert result["added"] == requested
    assert result["repaired"] == []
    active = [
        (row["alt_text"], row["token"])
        for row in _inline_hashtag_rows(copy_store.path, note_id)
        if not row["deleted"]
    ]
    assert ("#foobar", "foobar") in active
    assert ("#rsum", "rsum") in active
    assert ("#strae", "strae") in active
    assert ("#foo-bar", "FOO-BAR") in active
    assert ("#foo.bar", "FOO.BAR") in active
    assert ("#résumé", "RÉSUMÉ") in active
    assert ("#Straße", "STRASSE") in active


def test_tag_mutations_reject_nonexact_legacy_tokens_before_editing(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Malformed legacy token {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    copy_store.make_native_fixture(
        {
            "action": "set_hashtag_metadata",
            "identifier": note_id,
            "tag": "coding",
            "token": "CoDiNg",
        }
    )
    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)
    for action in ("add_tags", "remove_tags"):
        proc, rejected = _helper_json(
            {"action": action, "identifier": note_id, "tags": ["coding"]},
            copy_store.env,
        )
        assert proc.returncode != 0
        assert rejected["code"] == "verification_failed"
        assert "unrelated token identifier" in rejected["message"]
        assert "committed" not in rejected
        assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
        assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows


def test_remove_tags_absent_is_a_fresh_verified_noop(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Absent tag no-op {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)
    result = copy_store.call(
        {
            "action": "remove_tags",
            "identifier": note_id,
            "tags": ["definitely_absent"],
        }
    )
    assert result == {
        **result,
        "status": "ok",
        "identifier": note_id,
        "tags": ["definitely_absent"],
        "tokenIdentifiers": {"definitely_absent": "DEFINITELY_ABSENT"},
        "changed": False,
        "removed": [],
        "alreadyAbsent": ["definitely_absent"],
        "removedOccurrences": {"definitely_absent": 0},
        "tagOccurrences": {"definitely_absent": 0},
        "placement": "preserved",
        "reordered": False,
        "persisted": True,
        "removalVerified": True,
        "nativeTagQueryExcluded": True,
    }
    assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
    assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows


def test_remove_tags_reports_actual_duplicate_and_absent_counts(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Mixed tag removal {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    copy_store.make_native_fixture(
        {
            "action": "duplicate_hashtag",
            "identifier": note_id,
            "tag": "coding",
            "count": 2,
        }
    )
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["research"]}
    )
    result = copy_store.call(
        {
            "action": "remove_tags",
            "identifier": note_id,
            "tags": ["coding", "definitely_absent"],
        }
    )
    assert result["status"] == "updated"
    assert result["changed"] is True
    assert result["removed"] == ["coding"]
    assert result["alreadyAbsent"] == ["definitely_absent"]
    assert result["removedOccurrences"] == {
        "coding": 2,
        "definitely_absent": 0,
    }
    assert result["tagOccurrences"] == {
        "coding": 0,
        "definitely_absent": 0,
    }
    assert result["removalVerified"] is True
    assert result["nativeTagQueryExcluded"] is True
    active_rows = [
        row
        for row in _inline_hashtag_rows(copy_store.path, note_id)
        if not row["deleted"]
    ]
    assert [(row["alt_text"], row["token"]) for row in active_rows] == [
        ("#research", "RESEARCH")
    ]


@pytest.mark.parametrize(
    "style_following_space",
    [False, True],
    ids=["unstyled-space", "styled-space"],
)
def test_remove_tags_deletes_only_glyph_and_preserves_adjacent_text(
    copy_store: CopyStoreHarness,
    style_following_space: bool,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Tag text ownership {uuid.uuid4()}",
            "body": "Body before the tag",
        }
    )["identifier"]
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    if style_following_space:
        copy_store.make_native_fixture(
            {
                "action": "style_hashtag_following_space",
                "identifier": note_id,
                "tag": "coding",
            }
        )
    before_text, _ = decode_note_runs(_note_data_blob(copy_store.path, note_id))
    assert before_text.count(ATTACHMENT_CHAR) == 1
    assert f"{ATTACHMENT_CHAR} " in before_text

    removed = copy_store.call(
        {"action": "remove_tags", "identifier": note_id, "tags": ["coding"]}
    )
    assert removed["removed"] == ["coding"]
    after_text, _ = decode_note_runs(_note_data_blob(copy_store.path, note_id))
    assert after_text == before_text.replace(ATTACHMENT_CHAR, "")


@pytest.mark.parametrize(
    "fixture_action",
    ["duplicate_hashtag_backing_identifier", "cross_account_hashtag_backing"],
    ids=["duplicate-backing-id", "cross-account-backing"],
)
def test_tag_mutations_reject_non_bijective_or_cross_account_backings(
    copy_store: CopyStoreHarness,
    fixture_action: str,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Tag backing ownership {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    copy_store.call(
        {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
    )
    copy_store.make_native_fixture(
        {
            "action": fixture_action,
            "identifier": note_id,
            "tag": "coding",
        }
    )
    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    before_rows = _inline_hashtag_rows(copy_store.path, note_id)

    for action in ("add_tags", "remove_tags"):
        proc, rejected = _helper_json(
            {"action": action, "identifier": note_id, "tags": ["coding"]},
            copy_store.env,
        )
        assert proc.returncode != 0
        assert rejected["code"] == "verification_failed"
        assert "committed" not in rejected
        assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note
        assert _inline_hashtag_rows(copy_store.path, note_id) == before_rows


@pytest.mark.parametrize("action", ["add_tags", "remove_tags"])
def test_tag_post_save_exceptions_are_committed_and_indeterminate(
    copy_store: CopyStoreHarness,
    action: str,
):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Tag post-save exception {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    if action == "remove_tags":
        copy_store.call(
            {"action": "add_tags", "identifier": note_id, "tags": ["coding"]}
        )
    proc, rejected = _helper_json(
        {"action": action, "identifier": note_id, "tags": ["coding"]},
        {
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_TAG_THROW_AFTER_SAVE": "1",
        },
    )
    assert proc.returncode != 0
    assert rejected["code"] == "verification_failed"
    assert rejected["committed"] is True
    assert rejected["indeterminate"] is True

    recovered = copy_store.call(
        {"action": "remove_tags", "identifier": note_id, "tags": ["coding"]}
    )
    if action == "add_tags":
        assert recovered["removed"] == ["coding"]
    else:
        assert recovered["changed"] is False
        assert recovered["alreadyAbsent"] == ["coding"]


def test_tag_request_bounds_fail_before_mutation(copy_store: CopyStoreHarness):
    note_id = copy_store.call(
        {
            "action": "create_note",
            "title": f"Tag request bounds {uuid.uuid4()}",
            "body": "Body",
        }
    )["identifier"]
    exact = [f"missing_tag_{index}" for index in range(128)]
    accepted = copy_store.call(
        {"action": "remove_tags", "identifier": note_id, "tags": exact}
    )
    assert accepted["changed"] is False
    assert len(accepted["alreadyAbsent"]) == 128

    before_note = _raw_note_transaction_snapshot(copy_store.path, note_id)
    for tags in (
        [*exact, "one_too_many"],
        ["x" * 1025],
        ["control\u0001character"],
    ):
        proc, rejected = _helper_json(
            {"action": "add_tags", "identifier": note_id, "tags": tags},
            copy_store.env,
        )
        assert proc.returncode != 0
        assert rejected["code"] == "invalid_request"
        assert "committed" not in rejected
        assert _raw_note_transaction_snapshot(copy_store.path, note_id) == before_note

    exact_length = copy_store.call(
        {
            "action": "remove_tags",
            "identifier": note_id,
            "tags": ["x" * 1024],
        }
    )
    assert exact_length["changed"] is False


def test_create_smart_folder_is_exact_destination_idempotent_and_conflict_safe(
    copy_store: CopyStoreHarness,
):
    parent_a = copy_store.call(
        {"action": "create_folder", "title": f"Smart parent A {uuid.uuid4()}"}
    )
    parent_b = copy_store.call(
        {"action": "create_folder", "title": f"Smart parent B {uuid.uuid4()}"}
    )
    title = f"Coding smart folder {uuid.uuid4()}"
    query_a = '{"type":{"and":[{"tag":"coding"}]},"entity":"note"}'
    requested_canonical = '{"entity":"note","type":{"and":[{"tag":"coding"}]}}'
    canonical = (
        '{"entity":"note","type":{"and":[{"deleted":false},'
        '{"and":[{"tag":"CODING"}]}]}}'
    )
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "parent": parent_a["identifier"],
            "queryJSON": query_a,
        }
    )
    assert created["status"] == "created"
    assert created["changed"] is True
    assert created["existing"] is False
    assert created["queryJSON"] == canonical
    assert created["queryJSON"].count('"deleted":false') == 1
    assert created["requestedQueryJSON"] == requested_canonical
    assert created["queryNormalized"] is True
    assert created["outerDeletedWrapperAdded"] is True
    assert created["filterCount"] == 1
    assert created["nativeQueryValidated"] is True
    assert created["nativeMinimumSupportedVersion"] >= 7
    assert created["repaired"] is False
    assert [tag["standardizedContent"] for tag in created["resolvedTags"]] == [
        "CODING"
    ]
    assert set(created["resolvedTags"][0]) == {
        "requested",
        "standardizedContent",
        "displayText",
        "identifier",
    }
    assert created["resolvedTags"][0]["requested"] == "coding"
    assert created["folderType"] == 2
    assert created["persisted"] is True
    assert created["durabilityVerified"] is True
    assert created["titleDurability"] == "stamped"
    assert created["parentIdentifier"] == parent_a["identifier"]
    assert created["parentDurability"] == "stamped"

    before = _folder_snapshot(copy_store.path, created["identifier"])
    retried = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "parent": parent_a["identifier"],
            "queryJSON": canonical,
        }
    )
    assert retried["status"] == "ok"
    assert retried["identifier"] == created["identifier"]
    assert retried["changed"] is False
    assert retried["existing"] is True
    assert retried["queryNormalized"] is False
    assert retried["outerDeletedWrapperAdded"] is False
    assert retried["repaired"] is False
    assert _folder_snapshot(copy_store.path, created["identifier"]) == before

    proc, conflict = _helper_json(
        {
            "action": "create_smart_folder",
            "title": title,
            "parent": parent_a["identifier"],
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"research"}]}}',
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert conflict["code"] == "conflict"
    assert _folder_snapshot(copy_store.path, created["identifier"]) == before

    elsewhere = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "parent": parent_b["identifier"],
            "queryJSON": query_a,
        }
    )
    assert elsewhere["status"] == "created"
    assert elsewhere["identifier"] != created["identifier"]
    assert elsewhere["parentIdentifier"] == parent_b["identifier"]

    root = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "queryJSON": query_a,
        }
    )
    assert root["status"] == "created"
    assert root["identifier"] not in {
        created["identifier"],
        elsewhere["identifier"],
    }
    assert "parentIdentifier" not in root
    root_retry = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "queryJSON": canonical,
        }
    )
    assert root_retry["status"] == "ok"
    assert root_retry["identifier"] == root["identifier"]
    assert root_retry["changed"] is False


def test_create_smart_folder_rejects_conflicting_type_and_invalid_query_without_mutation(
    copy_store: CopyStoreHarness,
):
    title = f"Ordinary folder conflict {uuid.uuid4()}"
    ordinary = copy_store.call({"action": "create_folder", "title": title})
    before = _folder_snapshot(copy_store.path, ordinary["identifier"])
    proc, conflict = _helper_json(
        {
            "action": "create_smart_folder",
            "title": title,
            "queryJSON": '{"entity":"note"}',
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert conflict["code"] == "invalid_request"
    assert _folder_snapshot(copy_store.path, ordinary["identifier"]) == before

    with sqlite3.connect(copy_store.path) as conn:
        folder_count_before = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    proc, invalid = _helper_json(
        {
            "action": "create_smart_folder",
            "title": f"Invalid smart query {uuid.uuid4()}",
            "queryJSON": "[]",
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert invalid["code"] == "invalid_request"
    with sqlite3.connect(copy_store.path) as conn:
        folder_count_after = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    assert folder_count_after == folder_count_before


def test_create_smart_folder_native_canonicalizes_other_supported_filters(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {"action": "create_folder", "title": f"Smart filter target {uuid.uuid4()}"}
    )
    query = json.dumps(
        {
            "entity": "note",
            "type": {
                "and": [
                    {"and": [{"tagged": True}, {"deleted": False}]},
                    {
                        "creationDateRelativeRange": {
                            "type": 6,
                            "customAmount": 3,
                            "customUnit": 4,
                        }
                    },
                    {"attachmentSection": 1},
                    {"pinned": False},
                    {"or": [{"folder": target["identifier"]}]},
                ]
            },
        },
        separators=(",", ":"),
    )
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Other smart filters {uuid.uuid4()}",
            "queryJSON": query,
        }
    )
    assert created["nativeQueryValidated"] is True
    assert created["filterCount"] == 5
    assert created["queryNormalized"] is True
    persisted = json.loads(created["queryJSON"])
    assert "tagged" in created["queryJSON"]
    assert '"customUnit":4' in created["queryJSON"]
    assert target["identifier"] in created["queryJSON"]

    with NotesStore(copy_store.path) as store:
        folder = next(
            item
            for item in store.folders()
            if item["identifier"] == created["identifier"]
        )
    assert folder["smartQuery"] == persisted
    by_type = {item["type"]: item for item in folder["filters"]}
    assert by_type["tagged"]["value"] is True
    assert by_type["creationDateRelativeRange"] == {
        "type": "creationDateRelativeRange",
        "value": "custom",
        "rangeType": 6,
        "customAmount": 3,
        "customUnit": 4,
        "customUnitName": "years",
    }
    assert by_type["attachmentSection"]["name"] == "Photo&Video"
    assert by_type["pinned"]["value"] is False
    assert by_type["folder"]["value"] == target["identifier"]


@pytest.mark.parametrize(
    "body",
    [
        {"tag": "notesctl-tag-that-does-not-exist"},
        {"attachmentSection": 99},
        {
            "creationDateRelativeRange": {
                "type": 6,
                "customAmount": 3,
                "customUnit": 5,
            }
        },
        {"folder": "NOTESCTL-FOLDER-THAT-DOES-NOT-EXIST"},
        {"mentionParticipant": "notesctl-participant-that-does-not-exist"},
        {"and": [{"tag": "coding"}, {"passwordProtected": True}]},
    ],
    ids=[
        "missing-tag",
        "invalid-attachment-section",
        "invalid-custom-date-unit",
        "missing-folder",
        "missing-participant",
        "locked-tag-incompatibility",
    ],
)
def test_create_smart_folder_rejects_unresolved_or_incompatible_filters_without_mutation(
    copy_store: CopyStoreHarness,
    body: dict,
):
    with sqlite3.connect(copy_store.path) as conn:
        before = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    proc, rejected = _helper_json(
        {
            "action": "create_smart_folder",
            "title": f"Rejected smart filter {uuid.uuid4()}",
            "queryJSON": json.dumps(
                {"entity": "note", "type": body},
                separators=(",", ":"),
            ),
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "invalid_request"
    with sqlite3.connect(copy_store.path) as conn:
        after = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    assert after == before


def test_create_smart_folder_rejects_hostile_depth_without_mutation(
    copy_store: CopyStoreHarness,
):
    body: dict = {"attachment": True}
    for _ in range(80):
        body = {"and": [body]}

    with sqlite3.connect(copy_store.path) as conn:
        before = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    proc, rejected = _helper_json(
        {
            "action": "create_smart_folder",
            "title": f"Rejected deep smart filter {uuid.uuid4()}",
            "queryJSON": json.dumps(
                {"entity": "note", "type": body},
                separators=(",", ":"),
            ),
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "invalid_request"
    assert "complexity limit" in rejected["message"]
    with sqlite3.connect(copy_store.path) as conn:
        after = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    assert after == before


def test_guarded_smart_folder_repair_rejects_a_missing_target_without_creation(
    copy_store: CopyStoreHarness,
):
    with sqlite3.connect(copy_store.path) as conn:
        before = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    current = '{"entity":"note","type":{"and":[{"tag":"CODING"}]}}'
    proc, rejected = _helper_json(
        {
            "action": "create_smart_folder",
            "title": f"Missing guarded smart folder {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
            "repairExisting": True,
            "ifCurrentQueryJSON": current,
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    assert "no longer exists" in rejected["message"]
    with sqlite3.connect(copy_store.path) as conn:
        after = conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
            (ENTITY["folder"],),
        ).fetchone()[0]
    assert after == before


def test_guarded_smart_folder_repair_fixes_a_lowercase_tag_query_in_place(
    copy_store: CopyStoreHarness,
):
    title = f"Repair lowercase tag {uuid.uuid4()}"
    desired = '{"entity":"note","type":{"and":[{"tag":"coding"}]}}'
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "queryJSON": desired,
        }
    )
    broken = (
        '{"entity":"note","type":{"and":[{"deleted":false},'
        '{"and":[{"and":[{"deleted":false},'
        '{"and":[{"tag":"coding"}]}]}]}]}}'
    )
    with sqlite3.connect(copy_store.path) as conn:
        conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZSMARTFOLDERQUERYJSON=? "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (broken, ENTITY["folder"], created["identifier"]),
        )
        conn.commit()
    broken_snapshot = _folder_snapshot(copy_store.path, created["identifier"])

    proc, stale = _helper_json(
        {
            "action": "create_smart_folder",
            "title": title,
            "queryJSON": desired,
            "repairExisting": True,
            "ifCurrentQueryJSON": (
                '{"entity":"note","type":{"and":[{"deleted":false},'
                '{"and":[{"tag":"research"}]}]}}'
            ),
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert stale["code"] == "revision_conflict"
    assert _folder_snapshot(copy_store.path, created["identifier"]) == broken_snapshot

    repaired = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": title,
            "queryJSON": desired,
            "repairExisting": True,
            "ifCurrentQueryJSON": broken,
        }
    )
    assert repaired["status"] == "updated"
    assert repaired["identifier"] == created["identifier"]
    assert repaired["changed"] is True
    assert repaired["existing"] is True
    assert repaired["repaired"] is True
    assert repaired["previousQueryJSON"] == broken
    assert repaired["nativeQueryValidated"] is True
    assert '"tag":"CODING"' in repaired["queryJSON"]
    assert repaired["queryJSON"] == created["queryJSON"]
    assert repaired["queryJSON"].count('"deleted":false') == 1
    final_snapshot = _folder_snapshot(copy_store.path, created["identifier"])
    assert final_snapshot["Z_PK"] == broken_snapshot["Z_PK"]
    assert final_snapshot["ZSMARTFOLDERQUERYJSON"] == repaired["queryJSON"]
    with NotesStore(copy_store.path) as store:
        folder = next(
            item
            for item in store.folders()
            if item["identifier"] == created["identifier"]
        )
    tag_filter = next(item for item in folder["filters"] if item["type"] == "tag")
    assert tag_filter["value"] == "CODING"


def test_create_smart_folder_reports_committed_verification_failure_and_recovers(
    copy_store: CopyStoreHarness,
):
    title = f"Smart committed verification failure {uuid.uuid4()}"
    payload = {
        "action": "create_smart_folder",
        "title": title,
        "queryJSON": '{"entity":"note","type":{"and":[{"tag":"research"}]}}',
    }
    failing_env = {
        **copy_store.env,
        "NOTESCTL_PRIVATE_TEST_SMART_FOLDER_VERIFY_FAILURE": "1",
    }
    proc, committed = _helper_json(payload, failing_env)
    assert proc.returncode != 0
    assert committed["code"] == "verification_failed"
    assert committed["committed"] is True
    assert committed["indeterminate"] is True
    assert committed["identifier"]

    recovered = copy_store.call(payload)
    assert recovered["status"] == "ok"
    assert recovered["identifier"] == committed["identifier"]
    assert recovered["changed"] is False
    assert recovered["existing"] is True
    assert recovered["persisted"] is True


def test_smart_folder_is_rejected_as_every_physical_write_destination(
    copy_store: CopyStoreHarness,
):
    smart = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Virtual destination {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    source = copy_store.call(
        {
            "action": "create_note",
            "title": f"Move source {uuid.uuid4()}",
            "body": "Must not move",
        }
    )
    before_folder = _folder_snapshot(copy_store.path, smart["identifier"])
    before_note = _raw_note_transaction_snapshot(
        copy_store.path, source["identifier"]
    )
    with sqlite3.connect(copy_store.path) as conn:
        before_counts = tuple(
            conn.execute(
                "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
                (entity,),
            ).fetchone()[0]
            for entity in (ENTITY["note"], ENTITY["folder"])
        )

    payloads = [
        {
            "action": "create_note",
            "title": f"Rejected note {uuid.uuid4()}",
            "folder": smart["identifier"],
        },
        {
            "action": "move_note",
            "identifier": source["identifier"],
            "folder": smart["identifier"],
        },
        {
            "action": "create_folder",
            "title": f"Rejected child {uuid.uuid4()}",
            "parent": smart["identifier"],
        },
        {
            "action": "create_smart_folder",
            "title": f"Rejected smart child {uuid.uuid4()}",
            "parent": smart["identifier"],
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        },
        {
            "action": "compose_note",
            "mode": "create",
            "title": f"Rejected compose {uuid.uuid4()}",
            "folder": smart["identifier"],
            "blocks": [{"type": "body", "text": "Must not be created"}],
        },
    ]
    for payload in payloads:
        proc, rejected = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert rejected["code"] == "unsupported_folder"
        assert "physical" in rejected["message"]
        assert "committed" not in rejected

    assert _folder_snapshot(copy_store.path, smart["identifier"]) == before_folder
    assert _raw_note_transaction_snapshot(
        copy_store.path, source["identifier"]
    ) == before_note
    with sqlite3.connect(copy_store.path) as conn:
        after_counts = tuple(
            conn.execute(
                "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=?",
                (entity,),
            ).fetchone()[0]
            for entity in (ENTITY["note"], ENTITY["folder"])
        )
    assert after_counts == before_counts


def _smart_folder_delete_payload(
    created: dict,
    *,
    dry_run: bool,
    revision: str | None = None,
) -> dict:
    payload = {
        "action": "delete_smart_folder",
        "identifier": created["identifier"],
        "ifTitle": created["title"],
        "ifCurrentQueryJSON": created["queryJSON"],
        "ifAccountIdentifier": created["accountIdentifier"],
        "ifParentIdentifier": created.get("parentIdentifier"),
        "dryRun": dry_run,
    }
    if revision is not None:
        payload["ifRevision"] = revision
    return payload


def test_delete_smart_folder_requires_exact_plan_and_fresh_tombstone_proof(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete smart folder {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    before = _folder_snapshot(copy_store.path, created["identifier"])
    plan = copy_store.call(_smart_folder_delete_payload(created, dry_run=True))
    assert plan == {
        **plan,
        "status": "planned",
        "dryRun": True,
        "committed": False,
        "wouldDelete": True,
        "identifier": created["identifier"],
        "title": created["title"],
        "queryJSON": created["queryJSON"],
        "accountIdentifier": created["accountIdentifier"],
        "parentIdentifier": None,
        "folderType": 2,
        "childFolderCount": 0,
        "physicalNoteCount": 0,
    }
    assert plan["revisionBefore"]
    assert _folder_snapshot(copy_store.path, created["identifier"]) == before
    planned = _sync_state(copy_store.path, "folder", created["identifier"])

    deleted = copy_store.call(
        _smart_folder_delete_payload(
            created,
            dry_run=False,
            revision=plan["revisionBefore"],
        )
    )
    tombstone = _sync_state(copy_store.path, "folder", created["identifier"])
    assert tombstone["local_version"] > planned["local_version"]
    assert deleted["status"] == "deleted"
    assert deleted["changed"] is True
    assert deleted["dryRun"] is False
    assert deleted["committed"] is True
    assert deleted["persisted"] is True
    assert deleted["tombstoneVerified"] is True
    assert deleted["revisionBefore"] == plan["revisionBefore"]
    assert deleted["childFolderCount"] == 0
    assert deleted["physicalNoteCount"] == 0
    assert isinstance(deleted["pushScheduled"], bool)
    assert deleted["pushState"] in {"queued", "stranded", "not-needed", "unknown"}
    assert _folder_snapshot(copy_store.path, created["identifier"])[
        "ZMARKEDFORDELETION"
    ] == 1

    proc, stale = _helper_json(
        _smart_folder_delete_payload(created, dry_run=True),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert stale["code"] == "revision_conflict"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("ifTitle", "Wrong title"),
        (
            "ifCurrentQueryJSON",
            '{"entity":"note","type":{"and":[{"tag":"research"}]}}',
        ),
        ("ifAccountIdentifier", "00000000-0000-0000-0000-000000000001"),
        ("ifParentIdentifier", "00000000-0000-0000-0000-000000000002"),
    ],
)
def test_delete_smart_folder_rejects_stale_exact_guards_without_mutation(
    copy_store: CopyStoreHarness,
    field: str,
    replacement: str,
):
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete guard {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    payload = _smart_folder_delete_payload(created, dry_run=True)
    payload[field] = replacement
    before = _folder_snapshot(copy_store.path, created["identifier"])
    proc, rejected = _helper_json(payload, copy_store.env)
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    assert _folder_snapshot(copy_store.path, created["identifier"]) == before


def test_delete_smart_folder_refuses_non_smart_children_and_physical_notes(
    copy_store: CopyStoreHarness,
):
    smart = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete refusal source {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    ordinary_title = f"Not smart {uuid.uuid4()}"
    ordinary = copy_store.call(
        {"action": "create_folder", "title": ordinary_title}
    )
    ordinary_payload = {
        **_smart_folder_delete_payload(smart, dry_run=True),
        "identifier": ordinary["identifier"],
        "ifTitle": ordinary_title,
    }
    before_ordinary = _folder_snapshot(copy_store.path, ordinary["identifier"])
    proc, rejected = _helper_json(ordinary_payload, copy_store.env)
    assert proc.returncode != 0
    assert rejected["code"] == "unsupported_folder"
    assert _folder_snapshot(copy_store.path, ordinary["identifier"]) == before_ordinary

    child_target = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete child target {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    child = copy_store.call(
        {"action": "create_folder", "title": f"Physical child {uuid.uuid4()}"}
    )
    with sqlite3.connect(copy_store.path) as conn:
        target_pk = conn.execute(
            "SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], child_target["identifier"]),
        ).fetchone()[0]
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZPARENT=?, Z_OPT=Z_OPT+1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (target_pk, ENTITY["folder"], child["identifier"]),
        )
        assert changed.rowcount == 1
        conn.commit()
    before_child_target = _folder_snapshot(
        copy_store.path, child_target["identifier"]
    )
    proc, rejected = _helper_json(
        _smart_folder_delete_payload(child_target, dry_run=True),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "unsafe_folder"
    assert "child" in rejected["message"]
    assert _folder_snapshot(
        copy_store.path, child_target["identifier"]
    ) == before_child_target

    note_target = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete note target {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    note = copy_store.call(
        {
            "action": "create_note",
            "title": f"Physical relation {uuid.uuid4()}",
            "body": "Disposable copied-store note",
        }
    )
    with sqlite3.connect(copy_store.path) as conn:
        target_pk = conn.execute(
            "SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], note_target["identifier"]),
        ).fetchone()[0]
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZFOLDER=?, Z_OPT=Z_OPT+1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (target_pk, ENTITY["note"], note["identifier"]),
        )
        assert changed.rowcount == 1
        conn.commit()
    before_note_target = _folder_snapshot(copy_store.path, note_target["identifier"])
    proc, rejected = _helper_json(
        _smart_folder_delete_payload(note_target, dry_run=True),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "unsafe_folder"
    assert "physical note" in rejected["message"]
    assert _folder_snapshot(copy_store.path, note_target["identifier"]) == before_note_target


def test_delete_smart_folder_reports_committed_verification_failure(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete verification failure {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    plan = copy_store.call(_smart_folder_delete_payload(created, dry_run=True))
    failing_env = {
        **copy_store.env,
        "NOTESCTL_PRIVATE_TEST_SMART_FOLDER_DELETE_VERIFY_FAILURE": "1",
    }
    proc, committed = _helper_json(
        _smart_folder_delete_payload(
            created,
            dry_run=False,
            revision=plan["revisionBefore"],
        ),
        failing_env,
    )
    assert proc.returncode != 0
    assert committed["code"] == "verification_failed"
    assert committed["committed"] is True
    assert committed["indeterminate"] is True
    assert _folder_snapshot(copy_store.path, created["identifier"])[
        "ZMARKEDFORDELETION"
    ] == 1


def test_delete_smart_folder_post_save_exception_is_committed_and_indeterminate(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete post-save exception {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    plan = copy_store.call(_smart_folder_delete_payload(created, dry_run=True))
    proc, committed = _helper_json(
        _smart_folder_delete_payload(
            created,
            dry_run=False,
            revision=plan["revisionBefore"],
        ),
        {
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_SMART_FOLDER_DELETE_THROW_AFTER_SAVE": "1",
        },
    )
    assert proc.returncode != 0
    assert committed["code"] == "verification_failed"
    assert committed["committed"] is True
    assert committed["indeterminate"] is True
    assert _folder_snapshot(copy_store.path, created["identifier"])[
        "ZMARKEDFORDELETION"
    ] == 1


def _start_at_save_barrier(
    copy_store: CopyStoreHarness, payload: dict, name: str, failure: str
) -> tuple[subprocess.Popen, Path]:
    """Start a helper that stops just before its save, and return it with the file that lets it go on."""
    barrier = copy_store.path.parent / name
    ready = Path(f"{barrier}.ready")
    delayed = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **copy_store.env,
            "NOTESCTL_PRIVATE_TEST_SCOPE_SAVE_BARRIER": str(barrier),
        },
    )
    assert delayed.stdin is not None
    delayed.stdin.write(json.dumps(payload))
    delayed.stdin.close()

    deadline = time.monotonic() + 10
    while not ready.is_file() and delayed.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        if delayed.poll() is None:
            delayed.kill()
            delayed.wait(timeout=5)
        stdout = delayed.stdout.read() if delayed.stdout is not None else ""
        stderr = delayed.stderr.read() if delayed.stderr is not None else ""
        pytest.fail(f"{failure}: rc={delayed.returncode}, stdout={stdout!r}, stderr={stderr!r}")
    return delayed, Path(f"{barrier}.release")


def test_delete_smart_folder_concurrent_notesctl_write_cannot_break_emptiness(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete race target {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    plan = copy_store.call(_smart_folder_delete_payload(created, dry_run=True))
    payload = _smart_folder_delete_payload(
        created,
        dry_run=False,
        revision=plan["revisionBefore"],
    )
    delayed, release = _start_at_save_barrier(
        copy_store, payload, "smart-folder-delete-save", "guarded smart-folder delete did not reach scope save barrier"
    )

    proc, rejected = _helper_json(
        {
            "action": "create_note",
            "title": f"Rejected race note {uuid.uuid4()}",
            "folder": created["identifier"],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "unsupported_folder"
    release.write_text("release\n", encoding="utf-8")
    # Drain both pipes while waiting: Core Data diagnostics can fill stderr and
    # block an otherwise completed helper before its final receipt is written.
    delayed.stdin = None
    try:
        stdout, _stderr = delayed.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        delayed.kill()
        delayed.communicate(timeout=5)
        raise
    lines = [line for line in stdout.splitlines() if line.strip()]
    assert lines
    deleted = json.loads(lines[-1])
    assert delayed.returncode == 0, deleted
    assert deleted["status"] == "deleted"
    assert deleted["tombstoneVerified"] is True
    assert _folder_snapshot(copy_store.path, created["identifier"])[
        "ZMARKEDFORDELETION"
    ] == 1


def test_delete_smart_folder_malformed_post_save_relation_is_truthful(
    copy_store: CopyStoreHarness,
):
    created = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": f"Delete malformed relation {uuid.uuid4()}",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    child = copy_store.call(
        {"action": "create_folder", "title": f"Race child {uuid.uuid4()}"}
    )
    plan = copy_store.call(_smart_folder_delete_payload(created, dry_run=True))
    payload = _smart_folder_delete_payload(
        created,
        dry_run=False,
        revision=plan["revisionBefore"],
    )
    delayed, release = _start_at_save_barrier(
        copy_store, payload, "smart-folder-delete-malformed", "smart-folder delete did not reach malformed-relation barrier"
    )

    with sqlite3.connect(copy_store.path) as conn:
        target_pk = conn.execute(
            "SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["folder"], created["identifier"]),
        ).fetchone()[0]
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT "
            "SET ZPARENT=?, ZIDENTIFIER=NULL, Z_OPT=Z_OPT+1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (target_pk, ENTITY["folder"], child["identifier"]),
        )
        assert changed.rowcount == 1
        conn.commit()
    release.write_text("release\n", encoding="utf-8")
    delayed.wait(timeout=20)
    assert delayed.stdout is not None
    lines = [line for line in delayed.stdout.read().splitlines() if line.strip()]
    assert lines
    rejected = json.loads(lines[-1])
    assert delayed.returncode != 0
    assert rejected["code"] == "verification_failed"
    assert rejected["committed"] is True
    assert rejected["indeterminate"] is True
    assert _folder_snapshot(copy_store.path, created["identifier"])[
        "ZMARKEDFORDELETION"
    ] == 1


def test_guarded_smart_folder_concurrent_retry_rolls_back_the_loser(
    copy_store: CopyStoreHarness,
):
    parent = copy_store.call(
        {"action": "create_folder", "title": f"Smart race parent {uuid.uuid4()}"}
    )
    title = f"Smart race {uuid.uuid4()}"
    payload = {
        "action": "create_smart_folder",
        "title": title,
        "parent": parent["identifier"],
        "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        "scopeGuard": {
            "notes": [],
            "folders": [parent["identifier"]],
            "forbiddenFolderIdentifiers": [],
        },
    }
    delayed, release = _start_at_save_barrier(
        copy_store, payload, "smart-folder-save", "guarded smart-folder writer did not reach scope save barrier"
    )

    winner = copy_store.call(payload)
    assert winner["status"] == "created"
    release.write_text("release\n", encoding="utf-8")
    delayed.wait(timeout=20)
    assert delayed.stdout is not None
    lines = [line for line in delayed.stdout.read().splitlines() if line.strip()]
    assert lines
    loser = json.loads(lines[-1])
    assert delayed.returncode != 0
    assert loser["code"] == "scope_conflict"

    retry = copy_store.call(payload)
    assert retry["status"] == "ok"
    assert retry["identifier"] == winner["identifier"]
    assert retry["changed"] is False
    with NotesStore(copy_store.path) as store:
        folders = store.folders()
    parent_row = next(
        row for row in folders if row["identifier"] == parent["identifier"]
    )
    matches = [
        row
        for row in folders
        if row["name"] == title and row["parentId"] == parent_row["id"]
    ]
    assert [row["identifier"] for row in matches] == [winner["identifier"]]


def _block_states(path: Path, note_id: str) -> list[tuple[str, str, bool | None]]:
    with NotesStore(path) as store:
        blocks = store.get_note(note_id)["blocks"]
    return [
        (block["style"], block["text"].strip(), block.get("checked"))
        for block in blocks
    ]


def test_checklist_replace_swaps_whole_items_where_the_old_list_was(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist replace in place",
            "blocks": [
                {"type": "body", "text": "Intro"},
                {"type": "checklist", "items": ["old one", "old two"]},
                {"type": "body", "text": "Outro"},
            ],
        }
    )["identifier"]
    before = _block_states(copy_store.path, target)
    start = before.index(("checklist", "old one", False))
    assert before[start + 1] == ("checklist", "old two", False)

    copy_store.call(
        {
            "action": "add_checklist",
            "identifier": target,
            "mode": "replace",
            "items": ["new one", "new two", "new three"],
            "checked": [True, False, False],
        }
    )

    assert _block_states(copy_store.path, target) == (
        before[:start]
        + [
            ("checklist", "new one", True),
            ("checklist", "new two", False),
            ("checklist", "new three", False),
        ]
        + before[start + 2:]
    )


def test_set_checklist_item_prefers_the_exact_item_and_refuses_ambiguous_matches(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist exact match",
            "blocks": [
                {
                    "type": "checklist",
                    "items": ["alpha", "alpha beta", "gamma one", "gamma two"],
                }
            ],
        }
    )["identifier"]

    exact = copy_store.call(
        {"action": "set_checklist_item", "identifier": target, "match": "alpha", "done": True}
    )
    assert exact["index"] == 0
    assert exact["persistedDone"] is True
    items = [entry for entry in _block_states(copy_store.path, target) if entry[0] == "checklist"]
    assert items == [
        ("checklist", "alpha", True),
        ("checklist", "alpha beta", False),
        ("checklist", "gamma one", False),
        ("checklist", "gamma two", False),
    ]

    unticked = copy_store.call(
        {"action": "set_checklist_item", "identifier": target, "index": 0, "done": False}
    )
    assert unticked["index"] == 0
    assert unticked["persistedDone"] is False

    before = _guarded_note_snapshot(copy_store.path, target)
    proc, refused = _helper_json(
        {"action": "set_checklist_item", "identifier": target, "match": "gamma", "done": True},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "ambiguous_paragraph"
    assert _guarded_note_snapshot(copy_store.path, target) == before


def test_set_checklist_item_counts_a_soft_line_break_as_one_row(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist soft line break",
            "blocks": [{"type": "checklist", "items": ["Milk", "Eggs", "Dup", "Dup"]}],
        }
    )["identifier"]
    copy_store.call(
        _text_edit(target, text="Milk", replacement={"text": "Milk\u2028whole"}, dry_run=False)
    )

    def ticked() -> list[tuple[str, bool]]:
        return [(text, done) for style, text, done in _block_states(copy_store.path, target) if style == "checklist"]

    assert ticked() == [("Milk\nwhole", False), ("Eggs", False), ("Dup", False), ("Dup", False)]
    tick = {"action": "set_checklist_item", "identifier": target, "done": True}
    copy_store.call({**tick, "index": 2, "expectText": "Dup"})
    assert ticked() == [("Milk\nwhole", False), ("Eggs", False), ("Dup", True), ("Dup", False)]
    copy_store.call({**tick, "match": "milk\nWHOLE"})
    copy_store.call({**tick, "index": 0, "expectText": "Milk\nwhole", "done": False})
    copy_store.call({**tick, "index": 1, "expectText": "Eggs"})
    assert ticked() == [("Milk\nwhole", False), ("Eggs", True), ("Dup", True), ("Dup", False)]

    proc, refused = _helper_json({**tick, "index": 0, "expectText": "Milk"}, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "conflict"


def test_a_markdown_hard_break_stays_inside_its_list_item(copy_store: CopyStoreHarness):
    target = copy_store.call(
        {
            "action": "set_rich_body",
            "title": "Native hard break",
            "markdown": "- [x] Milk  \n  whole\n- [ ] Eggs\n\n```\none\ntwo\n```\n",
        }
    )["identifier"]
    assert _block_states(copy_store.path, target)[1:] == [
        ("checklist", "Milk\nwhole", True),
        ("checklist", "Eggs", False),
        ("monospaced", "one", None),
        ("monospaced", "two", None),
    ]


def _cli(copy_store: CopyStoreHarness, monkeypatch, capsys):
    """Run the CLI against the harness store and return what it prints."""
    from notesctl import cli, private

    for name in ("NOTESCTL_PRIVATE_STORE", "NOTESCTL_STORE_PATH", "NOTESCTL_PRIVATE_PATH"):
        monkeypatch.setenv(name, copy_store.env[name])
    private.reset_probe_cache()

    def run(*argv: str) -> str:
        capsys.readouterr()
        assert cli.main(list(argv)) == 0, capsys.readouterr()
        return capsys.readouterr().out

    return run


def _stored_blocks(path: Path, note_id: str) -> list[tuple]:
    with NotesStore(path) as store:
        blocks = store.get_note(note_id)["blocks"]
    return [(b["style"], b["text"], b["lineBreaksBefore"], b["blockQuote"], b.get("runs")) for b in blocks]


def test_soft_line_breaks_survive_export_and_import(copy_store: CopyStoreHarness, monkeypatch, capsys):
    blank = {"type": "body", "text": ""}
    blocks = [
        blank,
        {"type": "body", "text": "12 Via Roma\u202800100 Roma"},
        blank,
        {"type": "body", "runs": [{"text": "bold\u2028lines", "bold": True}, {"text": "\u2028"},
                                  {"text": "marked\u2028too", "highlight": "Purple"}]},
        blank,
        {"type": "quote", "text": "quoted\u2028lines"},
        blank,
        {"type": "bulleted", "items": ["item\u2028lines", "next"]},
        blank,
        {"type": "checklist", "items": ["task"]},
    ]
    original = copy_store.call({"action": "compose_note", "mode": "create", "title": "Breaks", "blocks": blocks})["identifier"]
    copy_store.call(_text_edit(original, text="task", replacement={"text": "task\u2028lines"}, dry_run=False))
    run = _cli(copy_store, monkeypatch, capsys)

    exported = run("show", original, "--markdown")
    assert "12 Via Roma  \n00100 Roma" in exported
    copy = json.loads(run("--private", "import-markdown", "--title", "Breaks", "--text", exported, "--json"))["identifier"]

    stored = _stored_blocks(copy_store.path, original)
    assert ("body", "12 Via Roma\n00100 Roma", 2, False) in [block[:4] for block in stored]
    assert _stored_blocks(copy_store.path, copy) == stored


def test_line_breaks_chooses_what_a_plain_newline_becomes(copy_store: CopyStoreHarness, monkeypatch, capsys):
    run = _cli(copy_store, monkeypatch, capsys)
    fixed = "```\ncode  \nmore\\\n```\n\n| a | b |\n| - | - |\n| c | d\\ |\n\n- item\n  wraps"
    markdown = f"one\ntwo  \nthree\\\nfour\\\\\nfive\\\n\n\n> six\n> seven\n\n{fixed}"
    expected = {
        None: ["one two\nthree\nfour\\ five\\", "six seven"],
        "space": ["one two\nthree\nfour\\ five\\", "six seven"],
        "soft": ["one\ntwo\nthree\nfour\\\nfive\\", "six\nseven"],
        "paragraph": ["one", "two\nthree\nfour\\", "five\\", "six", "seven"],
    }
    for mode, texts in expected.items():
        command = ["--private", "import-markdown", "--text", markdown, "--json"]
        if mode:
            command += ["--line-breaks", mode]
        created = json.loads(run(*command, "--title", "Modes"))["identifier"]
        target = copy_store.call({"action": "create_note", "title": "Target", "body": "Before"})["identifier"]
        plan = json.loads(run(*command, "--append-to", target, "--dry-run"))
        run(*command, "--append-to", target, "--if-revision", plan["revisionBefore"])

        stored = _stored_blocks(copy_store.path, created)[1:]
        assert [text for _, text, *_ in stored[: len(texts)]] == texts, mode
        assert [quoted for _, _, _, quoted, _ in stored[: len(texts)]] == [t.startswith(("six", "seven")) for t in texts]
        assert stored[texts.index(next(t for t in texts if t.startswith("six")))][2] == 3  # both blank lines stay
        assert [block[:2] for block in stored[len(texts):]] == [
            ("monospaced", "code  "), ("monospaced", "more\\"), ("body", ATTACHMENT_CHAR), ("bulleted", "item wraps"),
        ]
        assert [block[:2] for block in _stored_blocks(copy_store.path, target)[2:]] == [block[:2] for block in stored]
        with NotesStore(copy_store.path) as store:
            attachment = store.get_note(created)["attachments"][0]
            assert decode_table(store.attachment_mergeable_data(attachment["id"]))["rows"] == [["a", "b"], ["c", "d\\"]]

    proc, refused = _helper_json(
        {"action": "set_rich_body", "title": "Modes", "markdown": "a", "lineBreaks": "hard"}, copy_store.env
    )
    assert proc.returncode != 0 and refused["code"] == "invalid_request"


def _resize_style_runs(store_path: Path, target: str, old: list[int], new: list[int]) -> None:
    """Move the borders between the style runs below the title, so that a line
    ending carries the style of the paragraph next to it."""

    raw = gzip.decompress(_note_data_blob(store_path, target))
    runs = parse_fields(_note_blob_from_payload(raw))[5][1:]
    assert [run[:2] for run in runs] == [bytes([8, length]) for length in old]
    before = b"".join(bytes([0x2A, len(run)]) + run for run in runs)
    after = b"".join(bytes([0x2A, len(run), 8, length]) + run[2:] for run, length in zip(runs, new, strict=True))
    assert raw.count(before) == 1
    with sqlite3.connect(store_path) as conn:
        conn.execute(
            "UPDATE ZICNOTEDATA SET ZDATA=? WHERE Z_PK=(SELECT ZNOTEDATA FROM ZICCLOUDSYNCINGOBJECT WHERE ZIDENTIFIER=?)",
            (gzip.compress(raw.replace(before, after)), target),
        )


def test_set_checklist_item_counts_rows_by_the_style_show_reads(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist mixed line ending",
            "blocks": [{"type": "body", "text": "Intro"}, {"type": "checklist", "items": ["Buy milk", "Eggs"]}],
        }
    )["identifier"]
    # The line ending after "Intro" now carries the checklist style of the next row.
    _resize_style_runs(copy_store.path, target, [6, 9, 4], [5, 10, 4])
    shown = [("title", "Native checklist mixed line ending", None), ("body", "Intro", None)]
    assert _block_states(copy_store.path, target) == shown + [("checklist", "Buy milk", False), ("checklist", "Eggs", False)]

    copy_store.call({"action": "set_checklist_item", "identifier": target, "index": 0, "done": True})

    assert _block_states(copy_store.path, target) == shown + [("checklist", "Buy milk", True), ("checklist", "Eggs", False)]


def test_checklist_replace_removes_exactly_the_rows_show_reads(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist replace",
            "blocks": [
                {"type": "body", "text": "Intro"},
                {"type": "checklist", "items": ["Buy milk", "Eggs"]},
                {"type": "body", "text": "Outro"},
            ],
        }
    )["identifier"]
    # The line ending after "Intro" now looks like a checklist row, and the one
    # after "Eggs" looks like plain text.
    _resize_style_runs(copy_store.path, target, [6, 9, 5, 5], [5, 10, 4, 6])

    copy_store.call({"action": "add_checklist", "identifier": target, "items": ["New one"], "mode": "replace"})

    assert _block_states(copy_store.path, target)[1:] == [
        ("body", "Intro", None),
        ("checklist", "New one", False),
        ("body", "Outro", None),
    ]


def test_set_checklist_item_compares_the_text_around_a_chip(
    copy_store: CopyStoreHarness,
):
    plan = copy_store.call({"action": "create_note", "title": "Plan", "body": "T"})["identifier"]
    chip = {"noteLink": plan}
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Native checklist chip row",
            "blocks": [
                {
                    "type": "checklist",
                    "items": [{"text": "Eggs"}, {"text": "", "runs": [{"text": "Read "}, chip, {"text": " today"}]}],
                }
            ],
        }
    )["identifier"]
    tick = {"action": "set_checklist_item", "identifier": target, "index": 1, "done": True}
    for other in ("Eggs", "Read Plan", "See Plan today", "Read today"):
        proc, refused = _helper_json({**tick, "expectText": other}, copy_store.env)
        assert proc.returncode != 0, other
        assert refused["code"] == "conflict"
    assert _block_states(copy_store.path, target)[2] == ("checklist", "Read Plan today", False)
    assert copy_store.call({**tick, "expectText": "Read Plan today"})["persistedDone"] is True


def test_reviewed_markdown_append_with_inline_formatting_verifies(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Reviewed inline Markdown",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    payload = {
        "action": "append_rich",
        "identifier": target,
        "markdown": (
            "Plain **bold** and *italic* and ~~struck~~ and `code` "
            "and [a link](https://example.com/docs)."
        ),
    }
    plan = copy_store.call({**payload, "dryRun": True})
    applied = copy_store.call({**payload, "ifRevision": plan["revisionBefore"]})
    assert applied["persisted"] is True
    with NotesStore(copy_store.path) as store:
        body = store.get_note(target)["body"]
    assert "bold" in body and "struck" in body and "a link" in body


def test_rich_markdown_prepend_lands_below_the_title(copy_store: CopyStoreHarness):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Rich prepend target",
            "blocks": [{"type": "body", "text": "Existing"}],
        }
    )["identifier"]
    copy_store.call(
        {
            "action": "append_rich",
            "identifier": target,
            "mode": "prepend",
            "markdown": "Prepended **line**",
        }
    )
    with NotesStore(copy_store.path) as store:
        note = store.get_note(target)
    assert note["title"] == "Rich prepend target"
    lines = [line for line in note["body"].split("\n") if line.strip()]
    assert lines[:3] == ["Rich prepend target", "Prepended line", "Existing"]


def test_create_folder_refuses_a_name_a_sibling_already_has(copy_store: CopyStoreHarness):
    title = f"Archive {uuid.uuid4()}"
    parent = copy_store.call({"action": "create_folder", "title": f"Archive parent {uuid.uuid4()}"})["identifier"]
    for request in ({"action": "create_folder", "title": title}, {"action": "create_folder", "title": title, "parent": parent}):
        copy_store.call(request)  # the same name under another parent is fine
        proc, refused = _helper_json(request, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "conflict", refused
    with sqlite3.connect(copy_store.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT = ? AND ZTITLE2 = ?",
            (ENTITY["folder"], title),
        ).fetchone()[0] == 2


def test_folder_title_matching_several_folders_is_refused_without_creating(
    copy_store: CopyStoreHarness,
):
    twin = f"Twin folder {uuid.uuid4()}"
    for side in ("A", "B"):
        parent = copy_store.call(
            {"action": "create_folder", "title": f"Twin parent {side} {uuid.uuid4()}"}
        )["identifier"]
        copy_store.call({"action": "create_folder", "title": twin, "parent": parent})
    title = f"Ambiguous destination {uuid.uuid4()}"
    proc, refused = _helper_json(
        {"action": "create_note", "title": title, "body": "Body", "folder": twin},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == "ambiguous_folder"
    with sqlite3.connect(copy_store.path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT = ? AND ZTITLE1 = ?",
            (ENTITY["note"], title),
        ).fetchone()[0] == 0


def test_create_without_a_folder_lands_in_an_ordinary_folder(copy_store: CopyStoreHarness):
    created = copy_store.call(
        {"action": "create_note", "title": f"Default folder {uuid.uuid4()}", "body": "Body"}
    )
    location = _created_note_location(copy_store.path, created["identifier"])
    with sqlite3.connect(copy_store.path) as conn:
        folder_type, marked = conn.execute(
            "SELECT COALESCE(ZFOLDERTYPE, 0), COALESCE(ZMARKEDFORDELETION, 0) "
            "FROM ZICCLOUDSYNCINGOBJECT WHERE Z_PK = ?",
            (location["folder_pk"],),
        ).fetchone()
    assert folder_type == 0
    assert marked == 0
    assert location["folder_account_pk"] == location["note_account_pk"]


def _note_with_an_unidentified_heading(copy_store: CopyStoreHarness) -> str:
    """A note whose heading stores no paragraph ID, as older notes have."""
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Paragraph ID target",
            "blocks": [
                {"type": "heading", "text": "Old heading"},
                {"type": "body", "text": "Body text"},
            ],
        }
    )["identifier"]
    copy_store.make_native_fixture(
        {"action": "clear_paragraph_uuid", "identifier": target, "heading": "Old heading"}
    )
    return target


def _listed_heading(copy_store: CopyStoreHarness, target: str) -> dict:
    listed = copy_store.call({"action": "list_paragraphs", "identifier": target})
    return next(item for item in listed["paragraphs"] if item["text"] == "Old heading")


def test_a_paragraph_id_that_is_not_stored_is_never_reported(copy_store: CopyStoreHarness):
    target = _note_with_an_unidentified_heading(copy_store)

    # NotesShared invents a new ID for the heading on every load. None of
    # them is in the note, so a link built from one would point at nothing.
    heading = _listed_heading(copy_store, target)
    assert "paragraphId" not in heading

    assigned = copy_store.call(
        {
            "action": "set_paragraph_uuid",
            "identifier": target,
            "paragraphIndex": heading["index"],
            "expectedText": "Old heading",
        }
    )
    assert assigned["changed"] is True
    assert assigned["previousParagraphId"] is None
    assert _listed_heading(copy_store, target)["paragraphId"] == assigned["paragraphId"]


@needs_golden_gate
def test_a_section_link_stores_the_heading_id_it_points_to(copy_store: CopyStoreHarness):
    target = _note_with_an_unidentified_heading(copy_store)

    links = []
    for title in ("First source", "Second source"):
        source = copy_store.call({"action": "create_note", "title": title, "body": "Body"})
        links.append(
            copy_store.call(
                {
                    "action": "add_section_link",
                    "identifier": source["identifier"],
                    "target": target,
                    "heading": "Old heading",
                }
            )
        )
    assert [link["uuidMinted"] for link in links] == [True, False]
    assert (
        links[0]["paragraphId"]
        == links[1]["paragraphId"]
        == _listed_heading(copy_store, target)["paragraphId"]
    )


def test_native_body_writers_refuse_a_note_in_recently_deleted(
    copy_store: CopyStoreHarness,
):
    target = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Trashed body writer target",
            "blocks": [
                {"type": "heading", "text": "Trashed section"},
                {"type": "body", "text": "Body text"},
            ],
        }
    )["identifier"]
    # A heading with no paragraph UUID: linking to it would mint one.
    copy_store.make_native_fixture(
        {"action": "clear_paragraph_uuid", "identifier": target, "heading": "Trashed section"}
    )
    source = copy_store.call(
        {"action": "create_note", "title": "Active section-link source", "body": "Body"}
    )["identifier"]
    copy_store.call({"action": "delete_note", "identifier": target})
    before = _guarded_note_snapshot(copy_store.path, target)
    source_before = _guarded_note_snapshot(copy_store.path, source)
    assert before["trashed"] is True
    payloads = [
        {"action": "add_checklist", "identifier": target, "items": ["late"]},
        {"action": "add_table", "identifier": target, "rows": [["a", "b"]]},
        {"action": "highlight_text", "identifier": target, "color": "Mint", "match": "Body"},
        {"action": "add_tags", "identifier": target, "tags": ["late"]},
        {"action": "append_rich", "identifier": target, "markdown": "late"},
        {"action": "set_rich_body", "identifier": target, "markdown": "late"},
    ]
    if GOLDEN_GATE:
        payloads.append(
            {
                "action": "add_section_link",
                "identifier": source,
                "target": target,
                "heading": "Trashed section",
            }
        )
    for payload in payloads:
        proc, refused = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0, payload
        assert refused["code"] == "unsupported_note", (payload, refused)
    assert _guarded_note_snapshot(copy_store.path, target) == before
    assert _guarded_note_snapshot(copy_store.path, source) == source_before


def test_protocol_version_lists_exactly_the_actions_python_requires(
    copy_store: CopyStoreHarness,
):
    reported = copy_store.call({"action": "protocol_version"})
    assert reported["protocolVersion"] == PRIVATE_PROTOCOL_VERSION
    assert reported["supportedActionsScope"] == "protocol"
    assert reported["supportedActions"] == sorted(REQUIRED_PRIVATE_ACTIONS)


def test_capabilities_reports_tags_and_smart_folders_available(
    copy_store: CopyStoreHarness,
):
    # The CLI turns these features off when a probe fails, so a probe that
    # asks for an API that does not exist would disable them for everyone.
    reported = copy_store.call({"action": "capabilities"})
    assert reported["contextInitialized"] is True
    assert reported["nativeTags"] == {"available": True, "reason": None}
    assert reported["smartFolders"] == {"available": True, "reason": None}


def _missing_store_env(copy_store: CopyStoreHarness, tmp_path: Path) -> dict[str, str]:
    """An environment whose store does not exist: opening it is itself an error."""
    return {**copy_store.env, "NOTESCTL_PRIVATE_STORE": str(tmp_path / "missing.sqlite")}


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "add_section_link"},
        {"action": "add_paper", "drawing": {"strokes": []}},
    ],
    ids=["add_section_link", "add_paper"],
)
def test_macos_27_actions_are_refused_on_macos_26_before_the_store_is_opened(
    copy_store: CopyStoreHarness, tmp_path: Path, payload: dict
):
    proc, refused = _helper_json(payload, _missing_store_env(copy_store, tmp_path))
    assert proc.returncode != 0
    if GOLDEN_GATE:
        assert "existing copy-store file" in refused["message"]
    else:
        assert refused["code"] == "unsupported_os"
        assert "macOS 27" in refused["message"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        pytest.param({"svg": "<svg/>"}, "raw svg is not supported", id="raw-svg"),
        pytest.param({}, "add_paper requires drawing", id="no-drawing"),
        pytest.param({"drawing": "M 0 0"}, "drawing must be an object", id="drawing-type"),
    ],
)
def test_add_paper_accepts_only_a_drawing_object_and_says_so_before_opening_the_store(
    copy_store: CopyStoreHarness, tmp_path: Path, source: dict, message: str
):
    proc, refused = _helper_json(
        {"action": "add_paper", "title": "Never created", **source},
        _missing_store_env(copy_store, tmp_path),
    )
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert message in refused["message"]


_PAPER_STROKE = {
    "inkType": "com.apple.ink.pen",
    "color": {"red": 0, "green": 0, "blue": 0, "alpha": 1},
    "width": 2,
    "opacity": 1,
    "points": [{"x": 10, "y": 10}, {"x": 20, "y": 20}],
}


def _paper_env(copy_store: CopyStoreHarness, tmp_path: Path) -> dict[str, str]:
    """An environment where the helper finds no drawing child and draws strokes itself.

    The helper looks for the child beside itself and under the home folder, so
    this points the home folder at an empty one.
    """
    assert HELPER is not None
    if (HELPER.parent / "notesctl-paperkit-create").exists():
        pytest.skip("a drawing child sits beside the helper under test")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        name: value
        for name, value in copy_store.env.items()
        if not name.startswith("NOTESCTL_CAPABILITY_")
        and name != "NOTESCTL_PAPERKIT_CREATE_PATH"
    }
    env["CFFIXED_USER_HOME"] = str(home)
    return env


def _note_count_titled(path: Path, title: str) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT = ? AND ZTITLE1 = ?",
            (ENTITY["note"], title),
        ).fetchone()[0]


@needs_golden_gate
def test_add_paper_by_title_creates_a_note_holding_one_paper_drawing(
    copy_store: CopyStoreHarness, tmp_path: Path
):
    title = f"Paper by title {uuid.uuid4()}"
    proc, created = _helper_json(
        {"action": "add_paper", "title": title, "drawing": {"strokes": [_PAPER_STROKE]}},
        _paper_env(copy_store, tmp_path),
    )
    assert proc.returncode == 0, created
    assert created == {
        **created,
        "status": "created",
        "created": True,
        "persisted": True,
        "typeUTI": "com.apple.paper",
        "strokeCount": 1,
        "shapeCount": 0,
    }
    location = _created_note_location(copy_store.path, created["identifier"])
    assert created["folderIdentifier"] == location["folder_identifier"]
    assert created["accountIdentifier"] == location["account_identifier"]
    # The drawing's files are written inside the test store.
    bundle = Path(created["bundlePath"]).resolve()
    assert bundle.is_dir()
    assert copy_store.path.parent.resolve() in bundle.parents
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    assert note["title"] == title
    assert [attachment["uti"] for attachment in note["attachments"]] == ["com.apple.paper"]


@needs_golden_gate
def test_the_paperkit_decoder_reads_a_drawing_from_the_store_copy_it_was_written_to(
    copy_store: CopyStoreHarness,
):
    # The decoder is a macOS 27 build that CI does not make; build it beside the helper.
    assert HELPER is not None
    decoder = HELPER.parent / "notesctl-paperkit-decode"
    if not decoder.exists():
        pytest.skip("build notesctl-paperkit-decode beside the helper under test")
    proc, created = _helper_json(
        # Strokes alone: the real drawing child and the helper both accept no "shapes".
        {"action": "add_paper", "title": f"Paper read back {uuid.uuid4()}", "drawing": {"strokes": [_PAPER_STROKE]}},
        copy_store.env,
    )
    assert proc.returncode == 0, created
    request = {
        "action": "decode_paper",
        "bundlePath": created["bundlePath"],
        "attachmentId": created["attachmentIdentifier"],
        "storePath": str(copy_store.path),
    }
    _proc, decoded = _binary_json(decoder, request, copy_store.env)
    # NotesShared looks for the bundle in the live Notes container unless the
    # decoder points it at the copy, as the helper did when it wrote the drawing.
    assert decoded["status"] == "ok", decoded
    assert decoded["strokeCount"] == 1


@needs_golden_gate
@pytest.mark.parametrize(
    ("drawing", "code"),
    [
        pytest.param(
            {"strokes": [{**_PAPER_STROKE, "inkType": "com.apple.ink.laser"}]},
            "invalid_request",
            id="unknown-ink",
        ),
        pytest.param(
            {"strokes": [{**_PAPER_STROKE, "opacity": 2}]},
            "invalid_request",
            id="opacity-out-of-range",
        ),
        pytest.param(
            {
                "strokes": [_PAPER_STROKE],
                "shapes": [{"shape": "rectangle", "frame": [0, 0, 10, 10]}],
            },
            "paperkit_helper_unavailable",
            id="shapes-need-the-child",
        ),
        pytest.param({"strokes": [_PAPER_STROKE], "shapes": None}, "invalid_request", id="shapes-null"),
        pytest.param({"strokes": "bad"}, "invalid_request", id="strokes-not-an-array"),
    ],
)
def test_add_paper_without_the_drawing_child_refuses_what_it_cannot_draw(
    copy_store: CopyStoreHarness, tmp_path: Path, drawing: dict, code: str
):
    title = f"Paper never created {uuid.uuid4()}"
    proc, refused = _helper_json(
        {"action": "add_paper", "title": title, "drawing": drawing},
        _paper_env(copy_store, tmp_path),
    )
    assert proc.returncode != 0
    assert refused["code"] == code
    assert _note_count_titled(copy_store.path, title) == 0


@needs_golden_gate
@pytest.mark.parametrize(
    ("child_script", "code"),
    [
        pytest.param("exit 3", "paperkit_helper_failed", id="child-fails"),
        pytest.param("echo not-json", "paperkit_output_invalid", id="output-not-json"),
        pytest.param(
            """echo '{"status":"error","code":"invalid_drawing"}'""",
            "invalid_request",
            id="child-rejects-drawing",
        ),
        pytest.param("""echo '{"status":"ok"}'""", "paperkit_output_invalid", id="empty-result"),
        pytest.param(
            "head -c 70000 /dev/zero >&2", "paperkit_output_too_large", id="stderr-over-64-kib"
        ),
    ],
)
def test_add_paper_creates_no_note_when_the_drawing_child_fails(
    copy_store: CopyStoreHarness, tmp_path: Path, child_script: str, code: str
):
    child = tmp_path / "paperkit-create"
    child.write_text(f"#!/bin/sh\ncat >/dev/null\n{child_script}\n", encoding="utf-8")
    child.chmod(0o755)
    env = {
        name: value
        for name, value in copy_store.env.items()
        if not name.startswith("NOTESCTL_CAPABILITY_")
    }
    env["NOTESCTL_PAPERKIT_CREATE_PATH"] = str(child)
    title = f"Paper never created {uuid.uuid4()}"
    proc, refused = _helper_json(
        {"action": "add_paper", "title": title, "drawing": {"strokes": [_PAPER_STROKE]}}, env
    )
    assert proc.returncode != 0
    assert refused["code"] == code
    assert _note_count_titled(copy_store.path, title) == 0


@needs_golden_gate
def test_attachment_preserving_compose_locks_the_paper_drawing_files(
    copy_store: CopyStoreHarness, tmp_path: Path
):
    proc, created = _helper_json(
        {"action": "add_paper", "title": "Paper lock", "drawing": {"strokes": [_PAPER_STROKE]}},
        _paper_env(copy_store, tmp_path),
    )
    assert proc.returncode == 0, created
    payload = {
        "action": "compose_note",
        "mode": "append",
        "identifier": created["identifier"],
        "preserveAttachments": True,
        "blocks": [{"type": "body", "text": "After the drawing"}],
    }
    plan = copy_store.call({**payload, "dryRun": True})
    assert plan["preservedAttachmentCount"] == 1
    # The same files give the same digest on every read.
    assert (
        copy_store.call({**payload, "dryRun": True})["attachmentSnapshotDigest"]
        == plan["attachmentSnapshotDigest"]
    )
    apply = {
        **payload,
        "ifRevision": plan["revisionBefore"],
        "ifAttachmentSnapshotDigest": plan["attachmentSnapshotDigest"],
    }

    bundle = Path(created["bundlePath"])
    database = bundle / "Database/data.sqlite3"
    original = database.read_bytes()
    database.write_bytes(original + b"changed after plan")
    proc, refused = _helper_json(apply, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "attachment_conflict"

    database.write_bytes(original)
    applied = copy_store.call(apply)
    assert applied["attachmentsPreserved"] is True
    assert applied["preservedAttachmentCount"] == 1

    # A drawing whose files cannot be read is never treated as unchanged.
    bundle.rename(bundle.with_suffix(".gone"))
    proc, refused = _helper_json({**payload, "dryRun": True}, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "unsupported_note"
    assert "no readable Paper bundle bytes" in refused["message"]


def _sync_state(path: Path, entity: str, identifier: str) -> dict:
    """The fields CloudKit sync reads for one note or folder."""
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT object.ZFOLDERMODIFICATIONDATE AS folder_date,
                   object.ZPARENTMODIFICATIONDATE AS parent_date,
                   object.ZDATEFORLASTTITLEMODIFICATION AS title_date,
                   object.ZMARKEDFORDELETION AS purge_flag,
                   state.ZCURRENTLOCALVERSION AS local_version,
                   state.ZLATESTVERSIONSYNCEDTOCLOUD AS synced_version
            FROM ZICCLOUDSYNCINGOBJECT AS object
            JOIN ZICCLOUDSTATE AS state ON state.Z_PK = object.ZCLOUDSTATE
            WHERE object.Z_ENT = ? AND object.ZIDENTIFIER = ?
            """,
            (ENTITY[entity], identifier),
        ).fetchone()
    assert row is not None, identifier
    return dict(row)


def _assert_folder_push_report(result: dict) -> None:
    """A folder write says whether a running Notes.app will pick it up."""
    running = result["notesAppRunning"]
    assert isinstance(running, bool)
    assert result["pushScheduled"] is (not running)
    assert result["pushState"] == ("stranded" if running else "queued")
    assert len(result["warnings"]) == (1 if running else 0)


def test_folder_writes_stamp_the_sync_dates_and_wait_to_upload(
    copy_store: CopyStoreHarness,
):
    # Notes syncs a folder's parent and title as last-writer-wins fields. A
    # write that leaves their dates empty loses to the first copy the server
    # sends back, and one that leaves the change count alone never uploads.
    parent = copy_store.call({"action": "create_folder", "title": "Sync parent"})
    child = copy_store.call(
        {"action": "create_folder", "title": "Sync child", "parent": parent["identifier"]}
    )
    assert child["parentDurability"] == "stamped"
    _assert_folder_push_report(child)
    created = _sync_state(copy_store.path, "folder", child["identifier"])
    assert created["parent_date"] is not None
    assert created["local_version"] > created["synced_version"]

    renamed = copy_store.call(
        {"action": "rename_folder", "identifier": child["identifier"], "title": "Sync child renamed"}
    )
    assert renamed["titleDurability"] == "stamped"
    _assert_folder_push_report(renamed)
    after_rename = _sync_state(copy_store.path, "folder", child["identifier"])
    assert after_rename["title_date"] is not None
    assert after_rename["local_version"] > created["local_version"]


def test_note_writes_raise_the_change_count_so_they_upload(
    copy_store: CopyStoreHarness, tmp_path: Path
):
    folder = copy_store.call({"action": "create_folder", "title": "Sync destination"})
    note_id = copy_store.call(
        {"action": "create_note", "title": "Sync note", "body": "Body"}
    )["identifier"]
    payload_file = tmp_path / "sync.txt"
    payload_file.write_bytes(b"attachment bytes\n")
    writes = [
        {"action": "set_pinned", "identifier": note_id, "pinned": True},
        {"action": "add_checklist", "identifier": note_id, "items": ["item"]},
        {
            "action": "add_attachment",
            "identifier": note_id,
            "filePath": str(payload_file),
            "filename": payload_file.name,
        },
        {"action": "move_note", "identifier": note_id, "folder": folder["identifier"]},
    ]
    for payload in writes:
        before = _sync_state(copy_store.path, "note", note_id)
        result = copy_store.call(payload)
        after = _sync_state(copy_store.path, "note", note_id)
        assert after["local_version"] > before["local_version"], payload["action"]

    # A move also restamps the date that decides which folder wins on sync.
    assert result["folderDurability"] == "stamped"
    assert after["folder_date"] > before["folder_date"]


def test_guarded_writes_return_a_receipt_sync_status_can_check(copy_store: CopyStoreHarness):
    def notesctl(*argv: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "notesctl", *argv, "--json"],
            cwd=Path(__file__).resolve().parents[1], env=copy_store.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return json.loads(proc.stdout)

    folder = copy_store.call({"action": "create_folder", "title": "Receipts"})["identifier"]
    note_id = copy_store.call({"action": "create_note", "title": "Receipt", "body": "Body"})["identifier"]
    table = json.dumps([{"type": "table", "rows": [["a", "b"]]}])
    writes = [
        ("--private", "edit", note_id, "--old", "Body", "--new", "Edited"),
        ("--private", "compose", "--mode", "append", "--id", note_id, "--blocks", table),
        ("--private", "move", note_id, "--folder", folder),
        ("--private", "delete", note_id, "--preserve-attachments"),
    ]
    for write in writes:
        revision = notesctl(*write, "--dry-run")["revisionBefore"]
        receipt = notesctl(*write, "--if-revision", revision)["syncReceipt"]
        report = notesctl("sync-status", "--receipt", receipt)
        assert (report["state"], report["reason"]) == ("pending", "awaiting_upload"), write
        assert report["targetVersion"] == _sync_state(copy_store.path, "note", note_id)["local_version"]
    assert report["pendingAttachments"] == 1


@pytest.mark.skipif(not GOLDEN_GATE, reason="asks Notes.app on macOS 27 only")
@pytest.mark.parametrize("case", ["plain", "no permission", "shared"])
def test_a_saved_note_change_asks_a_running_notes_to_upload_it(
    copy_store: CopyStoreHarness, tmp_path: Path, case: str,
):
    # Notes keeps the copy of a note it last uploaded, so without a request it
    # drops the next helper write as already uploaded until it restarts. Notes
    # may take in the change at any moment, so the request goes out on both
    # sides of the save. A refused request never fails the write.
    if case == "shared":
        note_id = _shared_note(copy_store, "Sync ask")
    else:
        note_id = copy_store.call(
            {"action": "create_note", "title": "Sync ask", "body": "Body"}
        )["identifier"]
    log = tmp_path / "notes.json"
    result = copy_store.make_native_fixture({
        "action": "compose_while_notes_runs",
        "identifier": note_id,
        "log": str(log),
        "sendStatus": -1744 if case == "no permission" else 0,  # consent would be needed
        "request": {
            "action": "compose_note",
            "mode": "append",
            "identifier": note_id,
            "blocks": [{"type": "body", "text": "Added line"}],
        },
    })

    assert result["status"] == "updated"
    state = (result["pushScheduled"], result["pushState"])
    assert state == ((True, "queued") if case == "plain" else (False, "stranded"))
    seen = json.loads(log.read_text())
    if case == "shared":
        assert seen == ["saved"]
    else:
        asked, saved, asked_again = seen
        assert (saved, asked) == ("saved", asked_again)
        assert asked.startswith("x-coredata://") and "/ICNote/p" in asked


def test_delete_note_restamps_the_trash_move_and_can_be_repeated(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {"action": "create_note", "title": "Sync delete", "body": "Body"}
    )["identifier"]
    before = _sync_state(copy_store.path, "note", note_id)

    deleted = copy_store.call({"action": "delete_note", "identifier": note_id})
    assert deleted["trashed"] is True
    assert deleted["syncDurability"] == "stamped"
    assert deleted["repairedPurgeFlag"] is False
    assert deleted["pushState"] in {"queued", "stranded"}
    assert deleted["pushScheduled"] is (deleted["pushState"] == "queued")
    trashed = _sync_state(copy_store.path, "note", note_id)
    assert trashed["folder_date"] > before["folder_date"]
    assert trashed["local_version"] > before["local_version"]

    # A second delete still marks the note changed, so it can upload a trash
    # move that an earlier run saved but never sent.
    copy_store.call({"action": "delete_note", "identifier": note_id})
    again = _sync_state(copy_store.path, "note", note_id)
    assert again["local_version"] > trashed["local_version"]


def test_delete_note_repairs_a_note_left_with_only_the_purge_flag(
    copy_store: CopyStoreHarness,
):
    # Old releases set the purge flag and left the note in its folder: it
    # vanished on this Mac and stayed on every other device.
    note_id = copy_store.call(
        {"action": "create_note", "title": "Stranded delete", "body": "Body"}
    )["identifier"]
    with sqlite3.connect(copy_store.path) as conn:
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZMARKEDFORDELETION=1 "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["note"], note_id),
        )
        assert changed.rowcount == 1
        conn.commit()

    repaired = copy_store.call({"action": "delete_note", "identifier": note_id})
    assert repaired["repairedPurgeFlag"] is True
    assert repaired["trashed"] is True
    assert _sync_state(copy_store.path, "note", note_id)["purge_flag"] == 0
    with NotesStore(copy_store.path) as store:
        assert note_id in {row["identifier"] for row in store.trash()}


def test_a_highlight_and_both_link_kinds_read_back_through_the_cli(copy_store: CopyStoreHarness):
    note_id = copy_store.call(
        {"action": "create_note", "title": "Highlight and links", "body": "PUSHTEST disposable body"}
    )["identifier"]
    copy_store.call(
        {"action": "highlight_text", "identifier": note_id, "color": "Orange", "match": "PUSHTEST"}
    )
    copy_store.call(
        {"action": "add_link", "identifier": note_id, "url": "https://example.com/raw", "linkMode": "raw"}
    )
    copy_store.call(
        {
            "action": "add_link",
            "identifier": note_id,
            "url": "https://apple.com",
            "linkMode": "hyperlink",
            "text": "Apple",
        }
    )

    with NotesStore(copy_store.path) as store:
        decoded = store.get_note(note_id)
    highlights = {
        run["highlight"]
        for block in decoded["blocks"]
        for run in block.get("runs", [])
        if run.get("highlight")
    }
    assert highlights == {"Orange"}
    assert {"https://example.com/raw", "https://apple.com"} <= {link["url"] for link in decoded["links"]}


def _hold_at_scope_save(
    copy_store: CopyStoreHarness, payload: dict, name: str
) -> tuple[subprocess.Popen[str], Path]:
    """Start a guarded write and return once it waits just before its save."""
    barrier = copy_store.path.parent / name
    process = subprocess.Popen(
        [str(HELPER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={**copy_store.env, "NOTESCTL_PRIVATE_TEST_SCOPE_SAVE_BARRIER": str(barrier)},
    )
    assert process.stdin is not None
    process.stdin.write(json.dumps(payload))
    process.stdin.close()
    ready = Path(f"{barrier}.ready")
    deadline = time.monotonic() + 10
    while not ready.is_file() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    if not ready.is_file():
        process.kill()
        process.wait(timeout=5)
        pytest.fail(f"{payload['action']} did not reach the save barrier")
    return process, Path(f"{barrier}.release")


def _release_held_save(process: subprocess.Popen[str], release: Path) -> dict:
    """Let a held write save, and return its last line of JSON."""
    release.write_text("release\n", encoding="utf-8")
    assert process.stdout is not None
    lines = [line for line in process.stdout.read().splitlines() if line.strip()]
    process.wait(timeout=20)
    assert lines
    return json.loads(lines[-1])


def test_guarded_delete_loses_to_a_note_edit_made_before_its_save(
    copy_store: CopyStoreHarness,
):
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Delete race",
            "blocks": [{"type": "body", "text": "Before"}],
        }
    )["identifier"]
    plan = copy_store.call({"action": "delete_note", "identifier": note_id, "dryRun": True})
    process, release = _hold_at_scope_save(
        copy_store,
        {"action": "delete_note", "identifier": note_id, "ifRevision": plan["revisionBefore"]},
        "delete-race",
    )
    copy_store.call(_edit_payload(note_id, text="Before", replacement={"text": "After"}))

    refused = _release_held_save(process, release)
    assert process.returncode != 0
    assert refused["code"] == "revision_conflict"
    with NotesStore(copy_store.path) as store:
        assert store.get_note(note_id)["body"] == "Delete race\nAfter"
        assert note_id not in {row["identifier"] for row in store.trash()}


def test_guarded_delete_loses_to_a_guard_note_edit_made_before_its_save(
    copy_store: CopyStoreHarness,
):
    source, guard = (
        copy_store.call(
            {
                "action": "compose_note",
                "mode": "create",
                "title": title,
                "blocks": [{"type": "body", "text": "Before"}],
            }
        )["identifier"]
        for title in ("Race source", "Race guard")
    )
    delete = {"action": "delete_note", "identifier": source, "guardIdentifier": guard}
    plan = copy_store.call({**delete, "dryRun": True})
    process, release = _hold_at_scope_save(
        copy_store,
        {
            **delete,
            "ifRevision": plan["revisionBefore"],
            "ifGuardRevision": plan["guardRevisionBefore"],
        },
        "guard-race",
    )
    copy_store.call(_edit_payload(guard, text="Before", replacement={"text": "After"}))

    refused = _release_held_save(process, release)
    assert process.returncode != 0
    assert refused["code"] == "revision_conflict"
    with NotesStore(copy_store.path) as store:
        assert source not in {row["identifier"] for row in store.trash()}


def test_a_store_file_swapped_during_a_save_is_reported(copy_store: CopyStoreHarness):
    # The helper checks which file it validated before and after each save, so
    # a store path that now names another file cannot pass as the write target.
    note_id = copy_store.call(
        {"action": "create_note", "title": "Store swap", "body": "Body"}
    )["identifier"]
    plan = copy_store.call({"action": "delete_note", "identifier": note_id, "dryRun": True})
    process, release = _hold_at_scope_save(
        copy_store,
        {"action": "delete_note", "identifier": note_id, "ifRevision": plan["revisionBefore"]},
        "store-swap",
    )
    moved = copy_store.path.with_name("moved.sqlite")
    copy_store.path.rename(moved)
    copy_store.path.write_bytes(moved.read_bytes())

    refused = _release_held_save(process, release)
    assert process.returncode != 0
    assert refused["code"] == "store_changed"


def test_attachment_files_cannot_leave_the_store_through_the_account_folder(
    copy_store: CopyStoreHarness, tmp_path_factory: pytest.TempPathFactory
):
    note_id = copy_store.call(
        {"action": "create_note", "title": "Contained attachment", "body": "Body"}
    )["identifier"]
    account = _active_account_and_folder(copy_store.path)["account_identifier"]
    outside = tmp_path_factory.mktemp("outside-the-store")
    payload_file = outside.parent / f"{outside.name}.txt"
    payload_file.write_bytes(b"attachment bytes\n")
    attach = {
        "action": "add_attachment",
        "identifier": note_id,
        "filePath": str(payload_file),
        "filename": payload_file.name,
    }

    # The account's folder is a link that points out of the store.
    accounts = copy_store.path.parent / "Accounts"
    accounts.mkdir()
    (accounts / account).symlink_to(outside)
    proc, refused = _helper_json(attach, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert "escapes the Accounts root" in refused["message"]
    assert list(outside.iterdir()) == []
    (accounts / account).unlink()

    # The database names an account whose identifier climbs out of the store.
    with sqlite3.connect(copy_store.path) as conn:
        changed = conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZIDENTIFIER='../escape' "
            "WHERE Z_ENT=? AND ZIDENTIFIER=?",
            (ENTITY["account"], account),
        )
        assert changed.rowcount == 1
        conn.commit()
    proc, refused = _helper_json(attach, copy_store.env)
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert "not a safe path component" in refused["message"]
    assert not (copy_store.path.parent / "escape").exists()


@pytest.mark.parametrize(
    "rows",
    [[["x"]] * 1001, [["x"] * 101] * 100],
    ids=["over-1000-rows", "over-10000-cells"],
)
def test_add_table_refuses_a_table_over_the_size_limit(
    copy_store: CopyStoreHarness, rows: list
):
    note_id = copy_store.call(
        {"action": "create_note", "title": "Table limit", "body": "Body"}
    )["identifier"]
    before = _guarded_note_snapshot(copy_store.path, note_id)
    proc, refused = _helper_json(
        {"action": "add_table", "identifier": note_id, "rows": rows}, copy_store.env
    )
    assert proc.returncode != 0
    assert refused["code"] == "invalid_request"
    assert "safety limit" in refused["message"]
    assert _guarded_note_snapshot(copy_store.path, note_id) == before


def test_quote_blocks_stay_quoted_to_the_end_of_each_paragraph(
    copy_store: CopyStoreHarness,
):
    # A quote is a body paragraph with a quote level. The level has to cover
    # the paragraph's line break too, or readers see the quote end early.
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Quoted",
            "blocks": [
                {"type": "quote", "text": "first quote"},
                {"type": "quote", "text": "second quote"},
            ],
        }
    )["identifier"]
    # Appending closes the last quote with a line break of its own.
    copy_store.call(
        {
            "action": "compose_note",
            "mode": "append",
            "identifier": note_id,
            "blocks": [{"type": "body", "text": "plain after"}],
        }
    )
    text, runs = decode_note_runs(_note_data_blob(copy_store.path, note_id))
    assert text == "Quoted\nfirst quote\nsecond quote\nplain after"
    quoted = ""
    offset = 0
    for run in runs:
        if run.block_quote:
            quoted += text[offset : offset + run.length]
        offset += run.length
    assert quoted == "first quote\nsecond quote\n"


@pytest.mark.parametrize(
    ("operations", "code", "message"),
    [
        pytest.param(
            [{"op": "insert_after", "selector": {"kind": "text", "text": "Anchor"}, "blocks": []}],
            "incompatible_selection",
            "insert_after requires a non-empty replacement.blocks array",
            id="nothing-to-insert",
        ),
        pytest.param(
            [
                {
                    "op": "insert_after",
                    "selector": {"kind": "text", "text": "Anchor"},
                    "blocks": [{"type": "title", "text": "Second title"}],
                }
            ],
            "title_invariant",
            "insert_after cannot introduce a title block",
            id="title-block",
        ),
        pytest.param(
            [
                {
                    "op": "insert_after",
                    "selector": {"kind": "attachment", "identifier": "ANY"},
                    "blocks": [{"type": "body", "text": "New"}],
                }
            ],
            "incompatible_selection",
            "attachment selectors are not anchors",
            id="attachment-anchor",
        ),
        pytest.param(
            [
                {
                    "op": "insert_after",
                    "selector": {"kind": "text", "text": "Anchor"},
                    "blocks": [{"type": "body", "text": text}],
                }
                for text in ("First", "Second")
            ],
            "overlapping_operations",
            "insert at the same point twice",
            id="same-anchor-twice",
        ),
        pytest.param(
            [
                {
                    "op": "append",
                    "selector": {"kind": "text", "text": "Anchor"},
                    "blocks": [{"type": "body", "text": "New"}],
                }
            ],
            "invalid_request",
            "operation op must be",
            id="unknown-op",
        ),
        pytest.param(
            [{"op": "replace", "selector": {"kind": "paragraph"}, "blocks": []}],
            "invalid_request",
            "selector kind must be text, blank, styled, or attachment",
            id="unknown-selector",
        ),
    ],
)
def test_edit_refuses_operations_that_name_no_valid_insert_or_selector(
    copy_store: CopyStoreHarness, operations: list[dict], code: str, message: str
):
    note_id = copy_store.call(
        {
            "action": "compose_note",
            "mode": "create",
            "title": "Insert refusals",
            "blocks": [{"type": "heading", "text": "Anchor"}],
        }
    )["identifier"]
    before = _guarded_note_snapshot(copy_store.path, note_id)
    proc, refused = _helper_json(
        {
            "action": "edit_note",
            "schemaVersion": 1,
            "identifier": note_id,
            "dryRun": False,
            "operations": [
                {
                    "op": operation["op"],
                    "selector": operation["selector"],
                    "replacement": {"blocks": operation["blocks"]},
                    "expectedCount": 1,
                }
                for operation in operations
            ],
        },
        copy_store.env,
    )
    assert proc.returncode != 0
    assert refused["code"] == code
    assert message in refused["message"]
    assert _guarded_note_snapshot(copy_store.path, note_id) == before


def _folder_delete_payload(
    copy_store: CopyStoreHarness,
    identifier: str,
    title: str,
    *,
    parent: str | None = None,
    dry_run: bool = True,
    revision: str | None = None,
) -> dict:
    payload = {
        "action": "delete_folder",
        "identifier": identifier,
        "ifTitle": title,
        "ifAccountIdentifier": _active_account_and_folder(copy_store.path)[
            "account_identifier"
        ],
        "ifParentIdentifier": parent,
        "dryRun": dry_run,
    }
    if revision is not None:
        payload["ifRevision"] = revision
    return payload


def test_delete_folder_plans_then_tombstones_an_empty_folder(
    copy_store: CopyStoreHarness,
):
    title = f"Delete folder {uuid.uuid4()}"
    folder_id = copy_store.call({"action": "create_folder", "title": title})["identifier"]
    before = _folder_snapshot(copy_store.path, folder_id)

    plan = copy_store.call(_folder_delete_payload(copy_store, folder_id, title))
    assert plan == {
        **plan,
        "status": "planned",
        "dryRun": True,
        "committed": False,
        "wouldDelete": True,
        "identifier": folder_id,
        "title": title,
        "parentIdentifier": None,
        "folderType": 0,
        "childFolderCount": 0,
        "physicalNoteCount": 0,
    }
    assert isinstance(plan["notesAppRunning"], bool)
    assert _folder_snapshot(copy_store.path, folder_id) == before
    planned = _sync_state(copy_store.path, "folder", folder_id)

    deleted = copy_store.call(
        _folder_delete_payload(
            copy_store, folder_id, title, dry_run=False, revision=plan["revisionBefore"]
        )
    )
    assert deleted == {
        **deleted,
        "status": "deleted",
        "changed": True,
        "dryRun": False,
        "committed": True,
        "persisted": True,
        "tombstoneVerified": True,
        "revisionBefore": plan["revisionBefore"],
        "identifier": folder_id,
        "title": title,
        "parentIdentifier": None,
        "folderType": 0,
        "childFolderCount": 0,
        "physicalNoteCount": 0,
    }
    _assert_folder_push_report(deleted)
    tombstone = _sync_state(copy_store.path, "folder", folder_id)
    assert tombstone["purge_flag"] == 1
    assert tombstone["local_version"] > planned["local_version"]

    proc, gone = _helper_json(
        _folder_delete_payload(copy_store, folder_id, title), copy_store.env
    )
    assert proc.returncode != 0
    assert gone["code"] == "revision_conflict"


def test_delete_folder_refuses_protected_and_non_empty_folders(
    copy_store: CopyStoreHarness,
):
    smart = copy_store.call(
        {
            "action": "create_smart_folder",
            "title": "Smart, not ordinary",
            "queryJSON": '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        }
    )
    default = _active_account_and_folder(copy_store.path)
    with sqlite3.connect(copy_store.path) as conn:
        trash_id, trash_title = conn.execute(
            "SELECT ZIDENTIFIER, ZTITLE2 FROM ZICCLOUDSYNCINGOBJECT "
            "WHERE Z_ENT=? AND ZFOLDERTYPE=1",
            (ENTITY["folder"],),
        ).fetchone()
    for identifier, title, reason in [
        (trash_id, trash_title, "Recently Deleted"),
        (default["folder_identifier"], default["folder_title"], "default"),
        (smart["identifier"], smart["title"], "use smart-folder delete"),
    ]:
        before = _folder_snapshot(copy_store.path, identifier)
        proc, refused = _helper_json(
            _folder_delete_payload(copy_store, identifier, title), copy_store.env
        )
        assert proc.returncode != 0, identifier
        assert refused["code"] == "invalid_request", refused
        assert reason in refused["message"]
        assert _folder_snapshot(copy_store.path, identifier) == before

    parent = copy_store.call({"action": "create_folder", "title": "Has a child"})["identifier"]
    child = copy_store.call(
        {"action": "create_folder", "title": "Has a note", "parent": parent}
    )["identifier"]
    note_id = copy_store.call(
        {"action": "create_note", "title": "Kept note", "body": "Body", "folder": child}
    )["identifier"]
    for payload, reason in [
        (_folder_delete_payload(copy_store, parent, "Has a child"), "1 child folder(s)"),
        (_folder_delete_payload(copy_store, child, "Has a note", parent=parent), "1 note(s)"),
    ]:
        proc, refused = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == "unsafe_folder", refused
        assert reason in refused["message"]

    # Content the user already deleted no longer holds a folder back.
    copy_store.call({"action": "delete_note", "identifier": note_id})
    child_plan = copy_store.call(
        _folder_delete_payload(copy_store, child, "Has a note", parent=parent)
    )
    copy_store.call(
        _folder_delete_payload(
            copy_store,
            child,
            "Has a note",
            parent=parent,
            dry_run=False,
            revision=child_plan["revisionBefore"],
        )
    )
    assert copy_store.call(_folder_delete_payload(copy_store, parent, "Has a child"))[
        "status"
    ] == "planned"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("ifTitle", "Wrong title"),
        ("ifAccountIdentifier", "00000000-0000-0000-0000-000000000001"),
        ("ifParentIdentifier", "00000000-0000-0000-0000-000000000002"),
    ],
)
def test_delete_folder_rejects_stale_exact_guards_without_mutation(
    copy_store: CopyStoreHarness, field: str, replacement: str
):
    title = f"Delete guard {uuid.uuid4()}"
    folder_id = copy_store.call({"action": "create_folder", "title": title})["identifier"]
    before = _folder_snapshot(copy_store.path, folder_id)
    proc, rejected = _helper_json(
        {**_folder_delete_payload(copy_store, folder_id, title), field: replacement},
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    assert _folder_snapshot(copy_store.path, folder_id) == before


def test_delete_folder_refuses_a_plan_made_before_the_folder_changed(
    copy_store: CopyStoreHarness,
):
    folder_id = copy_store.call({"action": "create_folder", "title": "Planned name"})[
        "identifier"
    ]
    plan = copy_store.call(_folder_delete_payload(copy_store, folder_id, "Planned name"))
    copy_store.call({"action": "rename_folder", "identifier": folder_id, "title": "New name"})

    proc, rejected = _helper_json(
        _folder_delete_payload(
            copy_store, folder_id, "New name", dry_run=False, revision=plan["revisionBefore"]
        ),
        copy_store.env,
    )
    assert proc.returncode != 0
    assert rejected["code"] == "revision_conflict"
    assert "revision changed after the dry-run" in rejected["message"]
    assert _folder_snapshot(copy_store.path, folder_id)["ZMARKEDFORDELETION"] == 0


@pytest.mark.parametrize(
    "hook",
    [
        "NOTESCTL_PRIVATE_TEST_FOLDER_DELETE_VERIFY_FAILURE",
        "NOTESCTL_PRIVATE_TEST_FOLDER_DELETE_THROW_AFTER_SAVE",
    ],
    ids=["read-back-fails", "read-back-throws"],
)
def test_delete_folder_reports_a_failed_read_back_as_committed(
    copy_store: CopyStoreHarness, hook: str
):
    title = f"Delete read-back {uuid.uuid4()}"
    folder_id = copy_store.call({"action": "create_folder", "title": title})["identifier"]
    plan = copy_store.call(_folder_delete_payload(copy_store, folder_id, title))
    proc, committed = _helper_json(
        _folder_delete_payload(
            copy_store, folder_id, title, dry_run=False, revision=plan["revisionBefore"]
        ),
        {**copy_store.env, hook: "1"},
    )
    assert proc.returncode != 0
    assert committed["code"] == "verification_failed"
    assert committed["committed"] is True
    assert committed["indeterminate"] is True
    assert committed["identifier"] == folder_id
    assert _folder_snapshot(copy_store.path, folder_id)["ZMARKEDFORDELETION"] == 1


@pytest.mark.parametrize(
    ("action", "kind"),
    [("delete_folder", "folder"), ("delete_smart_folder", "smart folder")],
)
def test_folder_delete_requests_are_checked_before_any_folder_is_read(
    copy_store: CopyStoreHarness, action: str, kind: str
):
    complete = {
        "action": action,
        "identifier": str(uuid.uuid4()).upper(),
        "ifTitle": "Any title",
        "ifAccountIdentifier": "ANY-ACCOUNT",
        "ifParentIdentifier": None,
        "dryRun": True,
    }
    if action == "delete_smart_folder":
        complete["ifCurrentQueryJSON"] = '{"entity":"note","type":{"and":[{"tag":"coding"}]}}'

    def without(field: str) -> dict:
        return {name: value for name, value in complete.items() if name != field}

    cases = [
        (without("ifTitle"), "ifTitle is required"),
        (without("ifAccountIdentifier"), "ifAccountIdentifier is required"),
        (
            without("ifParentIdentifier"),
            f"ifParentIdentifier is required and must be null for an account-root {kind}",
        ),
        (
            {**complete, "ifParentIdentifier": ""},
            "ifParentIdentifier must be a stable identifier or null",
        ),
        (without("dryRun"), f"{action} requires explicit dryRun true or false"),
        ({**complete, "dryRun": 1}, f"{action} requires explicit dryRun true or false"),
        (
            {**complete, "ifRevision": "sha256:any"},
            "ifRevision is apply-only; remove it from the dry-run",
        ),
        (
            {**complete, "dryRun": False},
            f"{action} apply requires ifRevision from a matching dry-run",
        ),
        ({**complete, "force": True}, f"{action} request contains unknown field 'force'"),
    ]
    if action == "delete_smart_folder":
        cases.append((without("ifCurrentQueryJSON"), "ifCurrentQueryJSON is required"))
    for payload, message in cases:
        proc, refused = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0, payload
        assert refused == {"status": "error", "code": "invalid_request", "message": message}

    # A complete request for a folder that does not exist: a plan says so, and
    # an apply treats it as a folder that changed since its plan.
    for payload, code in [
        (complete, "invalid_request"),
        ({**complete, "dryRun": False, "ifRevision": "sha256:any"}, "revision_conflict"),
    ]:
        proc, refused = _helper_json(payload, copy_store.env)
        assert proc.returncode != 0
        assert refused["code"] == code
        assert "delete target no longer exists" in refused["message"]


def test_links_to_schemes_notes_may_not_use_are_never_written(copy_store: CopyStoreHarness):
    """A click on shortcuts:, smb:, or javascript: runs or mounts something; such links stay out of notes."""

    created = copy_store.call(
        {
            "action": "set_rich_body",
            "title": "Scheme check",
            "markdown": "[Run](shortcuts://run-shortcut?name=x) [Mount](smb://h/s) [Site](https://example.com)",
        }
    )
    with NotesStore(copy_store.path) as store:
        note = store.get_note(created["identifier"])
    links = {run.get("link") for block in note["blocks"] for run in block.get("runs", []) if run.get("link")}
    assert links == {"https://example.com"}

    for url in ("shortcuts://run-shortcut?name=x", "smb://h/s", "x-apple.systempreferences:com.apple.x"):
        proc, refused = _helper_json(
            {"action": "add_link", "identifier": created["identifier"], "url": url, "linkMode": "raw"},
            copy_store.env,
        )
        assert proc.returncode != 0 and refused["code"] == "invalid_request", (url, refused)

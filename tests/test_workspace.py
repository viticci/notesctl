"""The desktop workspace's host-side reads (notesctl/workspace.py) against synthetic stores."""

from __future__ import annotations

import gzip
import json
import os
import struct
import zlib
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from notesctl import read_broker, workspace
from notesctl.cli import main
from notesctl.notes_proto import ATTACHMENT_CHAR
from tests.proto_builders import build_attribute_run, build_note_store_proto
from notesctl.store import NotesStore
from tests.proto_builders import encode_table
from tests.fixtures import StoreBuilder, build_basic_store


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\xff\xcc\x00" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _noon(days_ago: int) -> float:
    return datetime.combine(date.today() - timedelta(days=days_ago), time(12)).timestamp()


def _run(path: Path, request: dict) -> dict:
    with NotesStore(path) as store:
        return workspace.execute(store, request)


def _error(path: Path, request: dict) -> workspace.WorkspaceError:
    with pytest.raises(workspace.WorkspaceError) as info:
        _run(path, request)
    return info.value


def _all_pages(path: Path, request: dict) -> list[dict]:
    rows, cursor = [], None
    for _ in range(100):
        page = _run(path, {**request, **({"cursor": cursor} if cursor else {})})
        rows.extend(page["items"])
        cursor = page["nextCursor"]
        if cursor is None:
            return rows
    raise AssertionError("pagination did not finish")


def _checklist_body(items: list[tuple[str, bool]]) -> bytes:
    text = "\n".join(item for item, _done in items)
    runs = [
        build_attribute_run(len(item) + (1 if index < len(items) - 1 else 0), style_type=103, checklist_done=done)
        for index, (item, done) in enumerate(items)
    ]
    return gzip.compress(build_note_store_proto(text, runs))


# ── bootstrap ────────────────────────────────────────────────────────────────


@pytest.fixture
def dated_store(tmp_path: Path) -> Path:
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    trash = builder.add_folder("Recently Deleted", account, folder_type=1, identifier="folder-trash")
    builder.add_folder("Smart", account, folder_type=2, identifier="smart-1", smart_query_json=json.dumps({"type": {"pinned": True}}))
    today = builder.add_note("Today", folder, account, body="today", created=_noon(3), modified=_noon(0), pinned=1)
    builder.add_note("This week", folder, account, body="week", created=_noon(40), modified=_noon(3), has_checklist=1)
    old = builder.add_note("Old", folder, account, body="old", created=_noon(400), modified=_noon(30), is_shared=1)
    builder.add_note("Quick", folder, account, body="quick", created=_noon(3), modified=_noon(30), system_paper=1)
    builder.add_note("Locked", folder, account, body="x", created=_noon(3), modified=_noon(30), password_protected=1)
    builder.add_note("Trashed", trash, account, body="gone", created=_noon(3), modified=_noon(0))
    builder.add_note("Tombstone", trash, account, body="gone", created=_noon(3), modified=_noon(0), marked_for_deletion=1)
    builder.add_attachment(today, identifier="att-today")
    builder.add_tag("Work")
    builder.add_tag("Home")
    builder.add_inline_hashtag(today, "Work")
    builder.add_inline_hashtag(old, "Work")
    builder.close()
    return path


def test_bootstrap_counts_every_sidebar_view_without_decoding_bodies(dated_store, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("bootstrap must not decode note bodies")

    monkeypatch.setattr("notesctl.store.decode_note_data", refuse)
    monkeypatch.setattr("notesctl.store.decode_note", refuse)
    monkeypatch.setattr(workspace, "decode_note", refuse)
    result = _run(dated_store, {"operation": "bootstrap"})

    # Like Notes, All and the folder counts leave out the Quick Note; it has its own view.
    assert result["counts"] == {
        "all": 4, "pinned": 1, "today": 1, "week": 2, "checklists": 1, "attachments": 1,
        "locked": 1, "deleted": 1, "quick": 1, "shared": 1,
    }
    assert result["tags"] == [{"name": "Home", "count": 0}, {"name": "Work", "count": 2}]
    assert [account["identifier"] for account in result["accounts"]] == ["acct-1"]
    folders = {folder["name"]: folder for folder in result["folders"]}
    assert folders["Notes"]["noteCount"] == 4
    assert folders["Recently Deleted"]["kind"] == "trash"
    assert folders["Smart"]["noteCount"] is None


def test_bootstrap_activity_covers_53_weeks_from_a_monday_by_local_day(dated_store):
    activity = _run(dated_store, {"operation": "bootstrap"})["activity"]
    start, end = date.fromisoformat(activity["start"]), date.fromisoformat(activity["end"])

    assert start.weekday() == 0 and end == date.today()
    assert (end - start).days + 1 == len(activity["created"]) == len(activity["modified"])
    assert 52 * 7 < len(activity["created"]) <= 53 * 7
    three_days_ago = (date.today() - timedelta(days=3) - start).days
    # Notes Notes.app lists only: created three days ago are Today and Locked; the
    # Quick Note and the trashed notes are out.
    assert activity["created"][three_days_ago] == 2
    assert activity["modified"][-1] == 1 and activity["modified"][three_days_ago] == 1
    assert sum(activity["created"]) == 3  # "Old" was created before the window


def test_bootstrap_shows_what_notes_shows(tmp_path):
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    notes = builder.add_folder("Notes", account, identifier="folder-notes")
    builder.add_folder("New Folder", account, identifier="placeholder", needs_initial_fetch=1)
    builder.add_folder("Hidden", account, folder_type=3, identifier="hidden")
    shared = builder.add_folder("Family", account, identifier="family", share_data=b"share")
    inside = builder.add_folder("Trips", account, parent_id=shared, identifier="trips")
    builder.add_note("Mine", notes, account, body="mine")
    builder.add_note("Shared note", notes, account, body="s", share_data=b"share")
    builder.add_note("Groceries", shared, account, body="g")
    builder.add_note("Rome", inside, account, body="r")
    builder.add_note("2 + 2", notes, account, body="m", host_application="com.apple.calculator")
    builder.add_note("Call", notes, account, body="c", host_application="com.apple.mobilephone")
    builder.add_note("Not downloaded", notes, account, body="n", needs_initial_fetch=1)
    builder.close()

    result = _run(path, {"operation": "bootstrap"})
    folders = {folder["identifier"]: folder for folder in result["folders"]}

    assert set(folders) == {"folder-notes", "family", "trips"}
    assert folders["family"]["isShared"] and folders["trips"]["isShared"] and not folders["folder-notes"]["isShared"]
    assert [folders[key]["noteCount"] for key in ("folder-notes", "family", "trips")] == [2, 1, 1]
    assert result["counts"]["all"] == 4
    assert result["counts"]["shared"] == 3
    shared_titles = {row["title"] for row in _run(path, {"operation": "list", "view": "shared"})["items"]}
    assert shared_titles == {"Shared note", "Groceries", "Rome"}


# ── list ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def crowded_store(tmp_path: Path) -> Path:
    """25 notes, most sharing one of three timestamps, so a page boundary splits ties."""

    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    for index in range(25):
        stamp = 1_700_000_000 + (index % 3) * 60
        title = f"Note {chr(ord('A') + (index * 7) % 25)}"
        body = f"{title} {'match' if index % 2 else 'other'}"
        builder.add_note(title, folder, account, body=body, created=stamp - index, modified=stamp, identifier=f"n-{index:02d}")
    builder.close()
    return path


@pytest.mark.parametrize("sort", ["modified", "created", "title"])
def test_list_pages_reach_every_row_exactly_once_in_a_stable_order(crowded_store, sort):
    rows = _all_pages(crowded_store, {"operation": "list", "view": "all", "sort": sort, "limit": 7})
    identifiers = [row["identifier"] for row in rows]

    assert len(identifiers) == 25 == len(set(identifiers))
    assert identifiers == [row["identifier"] for row in _run(crowded_store, {"operation": "list", "view": "all", "sort": sort, "limit": 200})["items"]]
    if sort == "modified":
        keys = [(row["modified"], row["id"]) for row in rows]
        assert keys == sorted(keys, reverse=True)


def test_search_pages_resume_where_the_scan_stopped_and_report_coverage(crowded_store, monkeypatch):
    monkeypatch.setattr(workspace, "SEARCH_BATCH", 4)
    rows = _all_pages(crowded_store, {"operation": "list", "view": "search", "query": "body:match", "limit": 5})
    assert sorted(row["identifier"] for row in rows) == [f"n-{index:02d}" for index in range(1, 25, 2)]

    first = _run(crowded_store, {"operation": "list", "view": "search", "query": "body:match", "limit": 5})
    assert first["coverage"]["candidateNotes"] == 25
    assert first["coverage"]["stopReason"] == "result_limit" and first["coverage"]["returnedNotes"] == 5

    monkeypatch.setattr(workspace, "SEARCH_SCAN_LIMIT", 6)
    capped = _run(crowded_store, {"operation": "list", "view": "search", "query": "body:match", "limit": 50})
    assert capped["coverage"]["stopReason"] == "scan_limit" and capped["coverage"]["unexaminedNotes"] == 19
    rows = _all_pages(crowded_store, {"operation": "list", "view": "search", "query": "body:match", "limit": 50})
    assert len(rows) == 12 == len({row["identifier"] for row in rows})


def test_list_rows_carry_tags_thumbs_and_checklist_progress(tmp_path):
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    image_body = gzip.compress(build_note_store_proto(
        f"Trip {ATTACHMENT_CHAR}",
        [build_attribute_run(5), build_attribute_run(1, attachment_id="IMG-1", attachment_uti="public.jpeg")],
    ))
    trip = builder.add_note("Trip", folder, account, body=image_body)
    builder.add_attachment(trip, identifier="IMG-1", uti="public.jpeg")
    builder.add_preview_asset("acct-1", "IMG-1", asset_bytes=_png(4, 4))
    bare = builder.add_note("Bare image", folder, account, body="no preview")
    builder.add_attachment(bare, identifier="IMG-2", uti="public.jpeg")
    link = builder.add_note("Link", folder, account, body="card")
    builder.add_attachment(link, identifier="CARD-1", uti="public.url", url="https://example.com", filename="")
    builder.add_preview_asset("acct-1", "CARD-1", layout="flat", extension=".png", asset_bytes=_png(4, 4))
    builder.add_note("Tasks", folder, account, body=_checklist_body([("Milk", True), ("Eggs", False), ("Bread", True)]), has_checklist=1)
    builder.add_tag("Travel")
    builder.add_inline_hashtag(trip, "Travel")
    builder.close()

    rows = {row["title"]: row for row in _run(path, {"operation": "list", "view": "all"})["items"]}

    assert rows["Trip"]["thumb"] == "IMG-1" and rows["Trip"]["tags"] == ["Travel"]
    assert rows["Bare image"]["thumb"] is None
    assert rows["Link"]["thumb"] == "CARD-1"
    assert rows["Tasks"]["checklist"] == {"done": 2, "total": 3}
    assert "checklist" not in rows["Trip"]
    assert {"id", "identifier", "folderIdentifier", "modifiedCheckpoint", "deepLink", "isLocked"} <= set(rows["Trip"])


def test_list_views_select_the_documented_rows(dated_store):
    def titles(**request):
        return {row["title"] for row in _run(dated_store, {"operation": "list", **request})["items"]}

    assert titles(view="pinned") == {"Today"}
    assert titles(view="today") == {"Today"}
    assert titles(view="week") == {"Today", "This week"}
    assert titles(view="quick") == {"Quick"}
    assert titles(view="locked") == {"Locked"}
    assert titles(view="shared") == {"Old"}
    assert titles(view="attachments") == {"Today"}
    assert titles(view="deleted") == {"Trashed"}
    assert titles(view="tag", tag="#work") == {"Today", "Old"}
    # The Quick Note appears only in its own view, as in Notes.
    assert titles(view="day", day=(date.today() - timedelta(days=3)).isoformat(), field="created") == {"Today", "Locked"}
    trash = next(folder for folder in _run(dated_store, {"operation": "bootstrap"})["folders"] if folder["kind"] == "trash")
    deleted = _run(dated_store, {"operation": "list", "view": "folder", "folderId": trash["id"]})["items"]
    assert [row["title"] for row in deleted] == ["Trashed"] and deleted[0]["deleted"] is True


def test_requests_are_validated_strictly(dated_store):
    assert _error(dated_store, {"operation": "drop"}).code == "unknown_operation"
    assert _error(dated_store, {"operation": "bootstrap", "extra": 1}).code == "unknown_key"
    assert _error(dated_store, {"operation": "list", "view": "all", "folderId": 1}).code == "unknown_key"
    assert _error(dated_store, {"operation": "list", "view": "all", "cursor": "v1:t:3"}).code == "invalid_cursor"
    assert _error(dated_store, {"operation": "list", "view": "all", "limit": 201}).code == "invalid_request"
    assert _error(dated_store, {"operation": "list", "view": "search", "query": "has:nothing"}).code == "invalid_query"
    assert _error(dated_store, {"operation": "detail", "identifier": "missing"}).code == "note_not_found"
    with pytest.raises(workspace.WorkspaceError, match="repeats key"):
        workspace.parse_request('{"operation":"bootstrap","operation":"list"}')
    with pytest.raises(workspace.WorkspaceError) as oversize:
        workspace.parse_request(json.dumps({"operation": "mentions", "query": "x" * workspace.MAX_REQUEST_BYTES}))
    assert oversize.value.code == "request_too_large"


def test_cli_errors_use_the_normal_json_error_shape(dated_store, monkeypatch, capsys):
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(dated_store))
    assert main(["workspace", "--request", '{"operation":"nope"}', "--json"]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["status"] == "error" and error["code"] == "unknown_operation"

    assert main(["workspace", "--request", '{"operation":"list","view":"pinned"}', "--json"]) == 0
    assert [row["title"] for row in json.loads(capsys.readouterr().out)["items"]] == ["Today"]


def test_capability_host_accepts_a_bounded_request_and_rejects_an_oversized_one():
    request = json.dumps({"operation": "list", "view": "all"})
    argv, args = read_broker._validated_argv(["workspace", "--request", request, "--json"])
    assert args.command == "workspace" and read_broker.is_namespace_allowed(args)

    oversized = json.dumps({"operation": "mentions", "query": "x" * (64 * 1024)})
    with pytest.raises(read_broker.ReadBrokerError) as info:
        read_broker._validated_argv(["workspace", "--request", oversized, "--json"])
    assert info.value.code == "invalid_broker_request"


# ── smart folders ────────────────────────────────────────────────────────────


def _smart_store(tmp_path: Path, query: dict) -> tuple[Path, int]:
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    other_account = builder.add_account(name="On My Mac", identifier="acct-2")
    other_folder = builder.add_folder("Local", other_account, identifier="folder-local")
    smart = builder.add_folder("Smart", account, folder_type=2, identifier="smart-1", smart_query_json=json.dumps(query))
    work = builder.add_note("Pinned work", folder, account, body="work", pinned=1)
    builder.add_note("Locked", folder, account, body="x", password_protected=1)
    builder.add_note("Plain", folder, account, body="plain")
    builder.add_note("Pinned elsewhere", other_folder, other_account, body="other", pinned=1)
    builder.add_tag("work")
    builder.add_inline_hashtag(work, "work")
    builder.close()
    return path, smart


def test_smart_folders_keep_nested_grouping_and_their_account(tmp_path):
    query = {"type": {"and": [{"deleted": False}, {"or": [{"pinned": True}, {"passwordProtected": True}]}, {"not": {"tag": "work"}}]}}
    path, smart = _smart_store(tmp_path, query)

    page = _run(path, {"operation": "list", "view": "smart", "folderId": smart})

    assert page["query"] == 'account:"iCloud" AND ((pinned:true OR locked:true) AND (NOT tag:"work"))'
    assert [row["title"] for row in page["items"]] == ["Locked"]
    assert page["coverage"]["scanComplete"] is True


def test_smart_counts_match_the_smart_folder_lists(tmp_path):
    path, smart = _smart_store(tmp_path, {"type": {"pinned": True}})
    page = _run(path, {"operation": "list", "view": "smart", "folderId": smart})

    assert _run(path, {"operation": "smartCounts"}) == {"items": [{"folderId": smart, "count": len(page["items"])}]}
    (tmp_path / "unsupported").mkdir()
    unsupported, smart = _smart_store(tmp_path / "unsupported", {"type": {"mention": True}})
    assert _run(unsupported, {"operation": "smartCounts"}) == {"items": [{"folderId": smart, "count": None}]}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({"type": {"checklistCompleted": True}}, 'account:"iCloud" AND checklist:done'),
        ({"type": {"attachmentSection": 1}}, 'account:"iCloud" AND (has:image OR has:video)'),
        ({"type": {"folder": "folder-notes"}}, 'account:"iCloud" AND folder:"Notes"'),
        ({"type": {"modificationDateRelativeRange": {"type": 0}}}, f'account:"iCloud" AND modified:{date.today().isoformat()}'),
        (
            {"type": {"creationDateRelativeRange": {"type": 6, "customAmount": 2, "customUnit": 2}}},
            f'account:"iCloud" AND created:>={(date.today() - timedelta(days=14)).isoformat()}',
        ),
        ({"type": {"and": [{"deleted": False}]}}, 'account:"iCloud"'),
    ],
)
def test_smart_folder_filters_translate_to_boolean_queries(tmp_path, query, expected):
    path, smart = _smart_store(tmp_path, query)
    assert _run(path, {"operation": "list", "view": "smart", "folderId": smart})["query"] == expected


@pytest.mark.parametrize(
    "query",
    [
        {"type": {"mention": True}},
        {"type": {"tagged": True}},
        {"type": {"attachmentSection": 6}},
        {"type": {"modificationDateRelativeRange": {"type": 6, "customAmount": 3, "customUnit": 0}}},
        {"type": {"and": [{"pinned": True}, {"someFutureFilter": 1}]}},
        {"type": {"deleted": True}},
    ],
)
def test_smart_folders_with_inexpressible_filters_are_refused(tmp_path, query):
    path, smart = _smart_store(tmp_path, query)
    assert _error(path, {"operation": "list", "view": "smart", "folderId": smart}).code == "smart_folder_unsupported"


# ── detail ───────────────────────────────────────────────────────────────────


@pytest.fixture
def rich_store(tmp_path: Path) -> Path:
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    builder.conn.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZMERGEABLEDATA1 BLOB")
    builder.conn.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZSUMMARY TEXT")
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    chip = "C0FFEE00-0000-4000-8000-000000000001"
    text = f"Plan\nGroceries\nMilk\n\nBuy {ATTACHMENT_CHAR} eggs\nDetails"
    runs = [
        build_attribute_run(5, style_type=0),
        build_attribute_run(10, style_type=1),
        build_attribute_run(5, style_type=103, checklist_done=True),
        build_attribute_run(1, style_type=103, checklist_done=False),
        # A hashtag chip carries no paragraph style; the item stays one block.
        build_attribute_run(4, style_type=103, checklist_done=False),
        build_attribute_run(1, attachment_id=chip, attachment_uti="com.apple.notes.inlinetextattachment.hashtag"),
        build_attribute_run(6, style_type=103, checklist_done=False),
        build_attribute_run(7, style_type=2),
    ]
    target = builder.add_note(
        "Plan", folder, account, body=gzip.compress(build_note_store_proto(text, runs)),
        identifier="11111111-1111-4111-8111-111111111111", has_checklist=1,
    )
    builder.add_inline_hashtag(target, "errands", identifier=chip)
    builder.add_attachment_with_asset(target, "acct-1", identifier="IMG-1", filename="photo.png", asset_bytes=_png(2, 2))
    builder.add_preview_asset("acct-1", "IMG-1", asset_bytes=_png(4, 4))
    card = builder.add_attachment(target, identifier="CARD-1", uti="public.url", url="https://example.com/a", filename="")
    builder.conn.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZTITLE1='Example', ZSUMMARY='A page' WHERE Z_PK=?", (card,))
    table = builder.add_attachment(target, identifier="TABLE-1", uti="com.apple.notes.table", filename="")
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZMERGEABLEDATA1=? WHERE Z_PK=?", (encode_table([["a", "b"], ["c", "d"]]), table)
    )
    linker = builder.add_note("Links here", folder, account, body="see plan", identifier="note-linker")
    builder.add_inline_token(
        linker, uti="com.apple.notes.inlinetextattachment.link", alt_text="Plan",
        token="applenotes://showNote?identifier=11111111-1111-4111-8111-111111111111", identifier="inline-link-1",
    )
    carder = builder.add_note("Card here", folder, account, body="card", identifier="note-carder")
    builder.add_attachment(carder, identifier="CARD-2", uti="public.url", url="applenotes:note/11111111-1111-4111-8111-111111111111")
    builder.add_note("Unrelated", folder, account, body="nothing", identifier="note-unrelated")
    builder.close()
    return path


def test_detail_adds_outline_checklists_tables_cards_and_backlinks_without_host_paths(rich_store):
    note = _run(rich_store, {"operation": "detail", "identifier": "11111111-1111-4111-8111-111111111111"})

    text = json.dumps(note)
    assert str(rich_store.parent) not in text
    stack = [note]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            assert not set(value) & workspace.HOST_PATH_KEYS
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    assert note["outline"] == [
        {"level": 1, "text": "Plan", "blockIndex": 0},
        {"level": 2, "text": "Groceries", "blockIndex": 1},
        {"level": 3, "text": "Details", "blockIndex": 5},
    ]
    # Native check --index counts every checklist paragraph, the empty one included.
    assert [(item["index"], item["text"], item["checked"], item["blockIndex"]) for item in note["checklistItems"]] == [
        (0, "Milk", True, 2), (1, "", False, 3), (2, "Buy #errands eggs", False, 4),
    ]
    assert all(note["blocks"][item["blockIndex"]]["style"] == "checklist" for item in note["checklistItems"])
    assert note["tables"]["TABLE-1"]["rows"] == [["a", "b"], ["c", "d"]]
    assert note["linkCards"]["CARD-1"] == {"url": "https://example.com/a", "title": "Example", "summary": "A page", "hasPreview": False}
    attachments = {item["identifier"]: item for item in note["attachments"]}
    assert attachments["IMG-1"]["hasPreview"] is True and attachments["IMG-1"]["children"] == []
    assert {"identifier", "kind", "uti", "filename", "fileSize", "hasPreview", "children"} <= set(attachments["IMG-1"])
    assert sorted(link["identifier"] for link in note["backlinks"]) == ["note-carder", "note-linker"]
    assert note["revisionHint"] == note["modifiedCheckpoint"]
    assert note["blocks"] and note["markdown"]


# ── images and attachments ───────────────────────────────────────────────────


@pytest.fixture
def image_store(tmp_path: Path) -> Path:
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Notes", account, identifier="folder-notes")
    note = builder.add_note("Photos", folder, account, body="photos")
    builder.add_attachment_with_asset(note, "acct-1", identifier="PNG-1", filename="big.png", asset_bytes=_png(640, 480))
    for size, name in (((1024, 768), "1024"), ((320, 240), "320"), ((96, 64), "96")):
        builder.add_preview_asset("acct-1", "PNG-1", size=size, asset_bytes=_png(*size), generation=f"1_{name}")
    builder.add_attachment_with_asset(note, "acct-1", identifier="HEIC-1", filename="photo.heic", uti="public.heic", asset_bytes=b"\x00\x00\x00\x18ftypheic")
    builder.add_preview_asset("acct-1", "HEIC-1", size=(200, 200), asset_bytes=_png(200, 200))
    builder.add_attachment(note, identifier="ESCAPE-1", uti="public.png")
    locked = builder.add_note("Secret", folder, account, body="x", password_protected=1)
    builder.add_attachment_with_asset(locked, "acct-1", identifier="LOCKED-1", filename="s.png", asset_bytes=_png(2, 2))
    builder.close()
    outside = tmp_path / "outside.png"
    outside.write_bytes(_png(300, 300))
    previews = path.parent / "Accounts" / "acct-1" / "Previews"
    os.symlink(outside, previews / "ESCAPE-1-1-300x300-0.png")
    return path


def test_images_pick_sizes_prefer_web_originals_and_never_leave_the_account_root(image_store):
    small = _run(image_store, {"operation": "images", "identifiers": ["PNG-1", "HEIC-1", "ESCAPE-1", "LOCKED-1", "NOPE"], "size": "small"})
    assert set(small["items"]) == {"PNG-1", "HEIC-1"} and small["omitted"] == []
    assert (small["items"]["PNG-1"]["width"], small["items"]["PNG-1"]["height"]) == (320, 240)

    large = _run(image_store, {"operation": "images", "identifiers": ["PNG-1", "HEIC-1", "ESCAPE-1"], "size": "large"})
    assert (large["items"]["PNG-1"]["width"], large["items"]["PNG-1"]["height"]) == (640, 480)
    # A HEIC original is not shown in a webview; its preview stands in.
    assert large["items"]["HEIC-1"]["mimeType"] == "image/png" and large["items"]["HEIC-1"]["width"] == 200
    assert "ESCAPE-1" not in large["items"]


def test_images_stay_under_the_response_budget(image_store, monkeypatch):
    first = _run(image_store, {"operation": "images", "identifiers": ["HEIC-1"], "size": "small"})
    monkeypatch.setattr(workspace, "IMAGE_RESPONSE_BUDGET", len(first["items"]["HEIC-1"]["data"]) + 10)
    capped = _run(image_store, {"operation": "images", "identifiers": ["HEIC-1", "PNG-1"], "size": "large"})
    assert list(capped["items"]) == ["HEIC-1"] and capped["omitted"] == ["PNG-1"]


def test_attachment_returns_one_original_and_refuses_locked_or_oversized(image_store, monkeypatch):
    original = _run(image_store, {"operation": "attachment", "identifier": "PNG-1"})
    assert original["filename"] == "big.png" and original["mimeType"] == "image/png"
    assert original["data"].startswith("iVBORw0KGgo")
    assert _error(image_store, {"operation": "attachment", "identifier": "LOCKED-1"}).code == "attachment_unavailable"
    monkeypatch.setattr(workspace, "MAX_ATTACHMENT_BYTES", 10)
    assert _error(image_store, {"operation": "attachment", "identifier": "PNG-1"}).code == "attachment_too_large"


# ── mentions and export ──────────────────────────────────────────────────────


def test_mentions_match_titles_ignoring_case_and_accents_then_folders(tmp_path):
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="acct-1")
    folder = builder.add_folder("Café Folder", account, identifier="folder-cafe")
    builder.add_note("Café plans", folder, account, body="x", identifier="n-cafe", modified=1_700_000_100)
    builder.add_note("Best CAFE list", folder, account, body="x", identifier="n-list", modified=1_700_000_200)
    builder.add_note("Unrelated", folder, account, body="x", identifier="n-other")
    builder.close()

    items = _run(path, {"operation": "mentions", "query": "cafe"})["items"]

    assert [item["uri"] for item in items] == ["notesctl://note/n-cafe", "notesctl://note/n-list", "notesctl://folder/folder-cafe"]
    assert items[0] == {
        "type": "resource_link", "uri": "notesctl://note/n-cafe", "name": "Café plans",
        "mimeType": "application/json", "description": "Café Folder",
    }


def test_export_renders_markdown_html_and_path_free_json(tmp_path):
    path = build_basic_store(tmp_path / "NoteStore.sqlite")
    markdown = _run(path, {"operation": "export", "identifiers": ["note-Welcome", "note-Roadmap"], "format": "markdown"})
    assert markdown["count"] == 2 and markdown["content"].startswith("# Welcome") and "\n---\n" in markdown["content"]

    exported = _run(path, {"operation": "export", "identifiers": ["note-Welcome"], "format": "json"})
    assert exported["title"] == "Welcome" and str(tmp_path) not in exported["content"]
    assert json.loads(exported["content"])["notes"][0]["identifier"] == "note-Welcome"

    folders = {folder["name"]: folder["id"] for folder in _run(path, {"operation": "bootstrap"})["folders"]}
    html = _run(path, {"operation": "export", "folderId": folders["Projects"], "format": "html"})
    assert html["title"] == "Projects" and html["count"] == 1 and "<!DOCTYPE html>" in html["content"]
    assert _error(path, {"operation": "export", "format": "json"}).code == "invalid_request"

import gzip
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from notesctl.host_capabilities import CapabilityBundle
from notesctl.notes_proto import ATTACHMENT_CHAR, decode_note
from tests.proto_builders import build_attribute_run, build_note_store_proto
from notesctl.output_capabilities import (
    HOST_ACTIVE_ENV,
    OUTPUT_CAPABILITY_ENV,
    authorize_output_directory,
    finalize_output_receipts,
    output_environment,
    substitute_output_receipts,
    validate_output_metadata,
)
from notesctl.store import (
    APPLE_EPOCH,
    LAST_VIEWED_UNSET,
    NotesStore,
    NotesStoreError,
    classify_attachment_kind,
    has_attachment_kind,
    has_drawing,
    parse_since,
    select_first_image,
)
from tests.fixtures import StoreBuilder, build_basic_store


@pytest.mark.parametrize("directory", ["Notes #1", "Notes?mode=rw&x=", "Notes%20Archive"])
def test_database_path_is_literal_and_read_only(tmp_path, directory):
    root = tmp_path / directory
    root.mkdir()
    path = build_basic_store(root / "NoteStore.sqlite")
    with NotesStore(path) as store:
        assert store.status().schema_ok is True
        assert store.notes(limit=1)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            store.conn.execute("CREATE TABLE should_not_exist(value)")


def test_bad_schema_does_not_leave_a_connection_open(tmp_path):
    path = tmp_path / "bad.sqlite"
    sqlite3.connect(path).close()
    store = NotesStore(path)
    with pytest.raises(NotesStoreError, match="Unsupported Notes schema"):
        store.open()
    assert store.conn is None


def field(num, wire):
    return bytes([(num << 3) | wire])


def varint(value):
    out = []
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def bytes_field(num, value):
    return field(num, 2) + varint(len(value)) + value


def make_fixture(path: Path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER PRIMARY KEY, Z_NAME VARCHAR, Z_SUPER INTEGER, Z_MAX INTEGER);
        CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB);
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
          Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZMARKEDFORDELETION INTEGER, ZIDENTIFIER VARCHAR,
          ZNAME VARCHAR, ZACCOUNTNAMEFORACCOUNTLISTSORTING VARCHAR, ZDISPLAYTEXT VARCHAR, ZSTANDARDIZEDCONTENT VARCHAR,
          ZTITLE2 VARCHAR, ZPARENT INTEGER, ZACCOUNT8 INTEGER, ZFOLDERTYPE INTEGER, ZSMARTFOLDERQUERYJSON VARCHAR,
          ZFOLDER INTEGER, ZACCOUNT7 INTEGER, ZCREATIONDATE3 FLOAT, ZMODIFICATIONDATE1 FLOAT, ZISPINNED INTEGER,
          ZHASCHECKLIST INTEGER, ZHASEMPHASIS INTEGER, ZISSYSTEMPAPER INTEGER, ZFALLBACKTITLE VARCHAR,
          ZSNIPPET VARCHAR, ZNOTEDATA INTEGER, ZNOTE INTEGER, ZMEDIA INTEGER, ZFILENAME VARCHAR,
          ZTITLE1 VARCHAR, ZTYPEUTI VARCHAR, ZURLSTRING VARCHAR, ZFILESIZE INTEGER
        );
        """
    )
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZIDENTIFIER,ZNAME) VALUES (3,14,'ACC','iCloud')")
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZIDENTIFIER,ZTITLE2,ZACCOUNT8,ZFOLDERTYPE) VALUES (1,15,'FOL','Notes',3,0)")
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZIDENTIFIER,ZTITLE2,ZACCOUNT8,ZFOLDERTYPE) VALUES (1234,15,'NUM','123',3,0)")
    body = gzip.compress(bytes_field(3, bytes_field(2, b"Hello\n\nWorld")))
    conn.execute("INSERT INTO ZICNOTEDATA (Z_PK,ZNOTE,ZDATA) VALUES (10,20,?)", (body,))
    conn.execute(
        """
        INSERT INTO ZICCLOUDSYNCINGOBJECT
        (Z_PK,Z_ENT,ZIDENTIFIER,ZFOLDER,ZACCOUNT7,ZCREATIONDATE3,ZMODIFICATIONDATE1,ZISPINNED,ZHASCHECKLIST,ZHASEMPHASIS,ZISSYSTEMPAPER,ZFALLBACKTITLE,ZNOTEDATA)
        VALUES (20,12,'NOTE',1,3,1,2,0,0,0,0,'Hello',10)
        """
    )
    conn.commit()
    conn.close()


def make_drift_fixture(path: Path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER PRIMARY KEY, Z_NAME VARCHAR);
        CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZDATA BLOB);
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (
          Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZIDENTIFIER VARCHAR, ZNAME VARCHAR,
          ZTITLE2 VARCHAR, ZFOLDER INTEGER, ZACCOUNT7 INTEGER, ZNOTEDATA INTEGER, ZNOTE INTEGER
        );
        """
    )
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZIDENTIFIER,ZNAME) VALUES (3,14,'ACC','iCloud')")
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZIDENTIFIER,ZTITLE2) VALUES (1,15,'FOL','Notes')")
    body = gzip.compress(bytes_field(3, bytes_field(2, b"Decoded Title\n\nDecoded body")))
    conn.execute("INSERT INTO ZICNOTEDATA (Z_PK,ZDATA) VALUES (10,?)", (body,))
    conn.execute(
        """
        INSERT INTO ZICCLOUDSYNCINGOBJECT
        (Z_PK,Z_ENT,ZIDENTIFIER,ZFOLDER,ZACCOUNT7,ZNOTEDATA)
        VALUES (20,12,'NOTE',1,3,10)
        """
    )
    conn.commit()
    conn.close()


def test_notes_reads_fixture(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    make_fixture(db)
    with NotesStore(db) as store:
        notes = store.notes()
        assert notes[0]["title"] == "Hello"
        assert notes[0]["folder"] == "Notes"
        note = store.get_note(20)
        assert note["body"] == "Hello\n\nWorld"


def _since_store(tmp_path, *notes):
    builder = StoreBuilder(tmp_path / "NoteStore.sqlite")
    account = builder.add_account()
    folder = builder.add_folder("Notes", account)
    for title, modified in notes:
        builder.add_note(title, folder, account, modified=modified)
    builder.commit()
    builder.close()
    return builder.path


def test_parse_since_applies_apple_epoch_offset():
    aware = datetime(2023, 6, 1, 12, 0, tzinfo=timezone.utc)
    assert parse_since("2023-06-01T12:00:00+00:00") == aware.timestamp() - APPLE_EPOCH


def test_notes_since_filters_by_modification_date(tmp_path):
    db = _since_store(tmp_path, ("Old", 1_500_000_000.0), ("New", 1_700_000_000.0))
    with NotesStore(db) as store:
        cutoff = datetime.fromtimestamp(1_600_000_000, timezone.utc).isoformat()
        assert [n["title"] for n in store.notes(since=cutoff)] == ["New"]
        assert [n["title"] for n in store.notes(since=datetime.fromtimestamp(1_400_000_000, timezone.utc).isoformat())] == [
            "New",
            "Old",
        ]


def test_notes_since_is_strictly_greater_than(tmp_path):
    modified = 1_650_000_000.0
    db = _since_store(tmp_path, ("Edge", modified))
    with NotesStore(db) as store:
        exactly = datetime.fromtimestamp(modified, timezone.utc).isoformat()
        assert store.notes(since=exactly) == []
        just_before = datetime.fromtimestamp(modified - 1, timezone.utc).isoformat()
        assert [n["title"] for n in store.notes(since=just_before)] == ["Edge"]


def test_notes_since_round_trips_fractional_modified_checkpoint(tmp_path):
    modified = 1_700_000_100.0000002
    later = math.nextafter(modified, math.inf)
    db = _since_store(tmp_path, ("Checkpoint", modified), ("Later", later))
    with NotesStore(db) as store:
        rows = {note["title"]: note for note in store.notes()}
        checkpoint = rows["Checkpoint"]["modifiedCheckpoint"]

        # Both values are below datetime's microsecond precision. The display
        # timestamp is intentionally human-readable; the Apple-double token is
        # the exact incremental-read boundary.
        assert rows["Checkpoint"]["modified"] == rows["Later"]["modified"]
        assert checkpoint.startswith("apple:")
        assert float.fromhex(checkpoint.removeprefix("apple:")) == parse_since(checkpoint)
        assert [note["title"] for note in store.notes(since=checkpoint)] == ["Later"]


def test_notes_since_accepts_timezone_aware_strings(tmp_path):
    # 2023-06-01T00:00:00Z
    modified = 1_685_577_600.0
    db = _since_store(tmp_path, ("Zoned", modified))
    with NotesStore(db) as store:
        # Same instant expressed in UTC-5: boundary, so excluded.
        assert store.notes(since="2023-05-31T19:00:00-05:00") == []
        assert [n["title"] for n in store.notes(since="2023-05-31T18:59:59-05:00")] == ["Zoned"]


def test_notes_since_rejects_invalid_strings(tmp_path):
    db = _since_store(tmp_path, ("Any", 1_700_000_000.0))
    with NotesStore(db) as store:
        with pytest.raises(ValueError, match="ISO-8601"):
            store.notes(since="not-a-date")
        with pytest.raises(ValueError, match="checkpoint"):
            store.notes(since="apple:not-a-float")
        with pytest.raises(ValueError, match="checkpoint"):
            store.notes(since="apple:inf")


def _page_all(store, limit, **kwargs):
    """Follow changeCursor from start until an empty page; return every row seen."""
    rows, cursor = [], "start"
    for _ in range(100):
        page = store.notes(limit=limit, changed_after=cursor, **kwargs)
        if not page:
            return rows
        rows.extend(page)
        cursor = page[-1]["changeCursor"]
    raise AssertionError("paging did not reach an empty page")


def test_changed_after_pages_through_identical_timestamps_without_gaps(tmp_path):
    tied = 1_700_000_100.0000002
    db = _since_store(
        tmp_path,
        ("Late", tied + 50),
        ("Tie A", tied),
        ("Early", tied - 50),
        ("Tie B", tied),
        ("Tie C", tied),
        ("Tie D", tied),
        ("Earliest", tied - 100),
    )
    with NotesStore(db) as store:
        expected = ["Earliest", "Early", "Tie A", "Tie B", "Tie C", "Tie D", "Late"]
        for limit in (1, 2, 3, 7):
            titles = [row["title"] for row in _page_all(store, limit)]
            assert titles == expected
        # Ordinary browsing keeps its newest-first shape and adds no cursor.
        assert store.notes()[0]["title"] == "Late"
        assert "changeCursor" not in store.notes()[0]


def test_changed_after_timestamp_bounds_exclude_the_boundary(tmp_path):
    tied = 1_650_000_000.0
    db = _since_store(tmp_path, ("A", tied), ("B", tied), ("After", tied + 1))
    with NotesStore(db) as store:
        first = store.notes(limit=1, changed_after="start")[0]
        # A modifiedCheckpoint or ISO value has no tie breaker, so every row at
        # exactly that time is excluded, as with --since.
        assert [row["title"] for row in store.notes(changed_after=first["modifiedCheckpoint"])] == ["After"]
        iso = datetime.fromtimestamp(tied, timezone.utc).isoformat()
        assert [row["title"] for row in store.notes(changed_after=iso)] == ["After"]
        # The change cursor keeps the tied row that has not been seen yet.
        assert [row["title"] for row in store.notes(changed_after=first["changeCursor"])] == ["B", "After"]


def test_changed_after_scopes_folder_and_deleted_rows(tmp_path):
    builder = StoreBuilder(tmp_path / "NoteStore.sqlite")
    account = builder.add_account()
    notes = builder.add_folder("Notes", account)
    work = builder.add_folder("Work", account)
    builder.add_note("Kept", notes, account, modified=1_700_000_000.0)
    builder.add_note("Work item", work, account, modified=1_700_000_001.0)
    builder.add_note("Trashed", notes, account, modified=1_700_000_002.0, marked_for_deletion=1)
    builder.commit()
    builder.close()
    with NotesStore(builder.path) as store:
        assert [row["title"] for row in _page_all(store, 1)] == ["Kept", "Work item"]
        assert [row["title"] for row in _page_all(store, 1, folder="Work")] == ["Work item"]
        assert [row["title"] for row in _page_all(store, 1, include_deleted=True)] == ["Kept", "Work item", "Trashed"]


def test_changed_after_rejects_malformed_cursors_and_since(tmp_path):
    db = _since_store(tmp_path, ("Any", 1_700_000_000.0))
    with NotesStore(db) as store:
        for bad in ("notesctl-changes-v1:0x1p+0", "notesctl-changes-v1:zz:1", "notesctl-changes-v1:nan:1", "notesctl-changes-v1:0x1p+0:-1"):
            with pytest.raises(ValueError, match="change cursor"):
                store.notes(changed_after=bad)
        with pytest.raises(ValueError, match="ISO-8601"):
            store.notes(changed_after="yesterday")
        with pytest.raises(ValueError, match="not both"):
            store.notes(since="2026-01-01", changed_after="start")


def test_optional_columns_can_drift_without_breaking_detail_reads(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    make_drift_fixture(db)
    with NotesStore(db) as store:
        assert store.status().schema_ok is True
        notes = store.notes()
        assert notes[0]["title"] == "Untitled"
        note = store.get_note(20)
        assert note["title"] == "Decoded Title"
        assert note["titleSource"] == "decoded"
        assert note["body"] == "Decoded Title\n\nDecoded body"


def test_search_decodes_body_without_loading_attachments(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    make_fixture(db)
    with NotesStore(db) as store:
        def fail_attachments(*_args, **_kwargs):
            raise AssertionError("search should not load attachments for every candidate")

        store.attachments = fail_attachments
        matches = store.search("World")
        assert [match["id"] for match in matches] == [20]
        assert matches[0]["matchedIn"] == ["body"]
        assert "wordCount" not in matches[0]
        assert "charCount" not in matches[0]
        assert matches[0]["bodyPreview"]
        assert matches[0]["textDecoded"] is True
        assert matches[0]["folderIdentifier"] == "FOL"

        counted = store.search("World", word_counts=True)
        assert counted[0]["wordCount"] > 0
        assert counted[0]["charCount"] > 0


def test_numeric_folder_name_wins_over_numeric_id(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    make_fixture(db)
    with NotesStore(db) as store:
        assert store.resolve_folder("123")["identifier"] == "NUM"
        assert store.resolve_folder("1")["identifier"] == "FOL"
        listed = store.notes()
        assert listed[0]["folderIdentifier"] == "FOL"
        assert store.get_note("NOTE")["folderIdentifier"] == "FOL"


@pytest.fixture
def basic_store_db(tmp_path):
    return build_basic_store(tmp_path / "NoteStore.sqlite")


def test_folders_include_path(basic_store_db):
    with NotesStore(basic_store_db) as store:
        folders = {folder["name"]: folder for folder in store.folders()}
        assert folders["Notes"]["path"] == "Notes"
        assert folders["Projects"]["path"] == "Projects"
        assert folders["Sub"]["path"] == "Projects/Sub"


def test_folder_tree_nested_children(basic_store_db):
    with NotesStore(basic_store_db) as store:
        tree = store.folder_tree()
        projects = next(node for node in tree if node["name"] == "Projects")
        assert projects["path"] == "Projects"
        assert len(projects["children"]) == 1
        assert projects["children"][0]["name"] == "Sub"
        assert projects["children"][0]["path"] == "Projects/Sub"
        assert projects["children"][0]["children"] == []


def test_note_tags_from_inline_hashtags(basic_store_db):
    with NotesStore(basic_store_db) as store:
        roadmap = next(note for note in store.notes(limit=100) if note["title"] == "Roadmap")
        groceries = next(note for note in store.notes(limit=100) if note["title"] == "Groceries")
        assert store.note_tags(roadmap["id"]) == ["work"]
        assert store.note_tags(groceries["id"]) == ["personal"]


def test_get_note_includes_tags_and_rich_content(basic_store_db):
    with NotesStore(basic_store_db) as store:
        note = store.get_note(next(n["id"] for n in store.notes(limit=100) if n["title"] == "Roadmap"))
        assert note["tags"] == ["work"]
        assert "blocks" in note
        assert "links" in note
        assert "markdown" in note
        assert isinstance(note["blocks"], list)
        assert isinstance(note["links"], list)
        assert "Ship NotesCTL v1" in note["markdown"]


def test_get_note_enriches_inline_token_runs_from_attachment_rows(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-tokens")
    folder = builder.add_folder("Notes", account)
    hashtag_id = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
    mention_id = "B2C3D4E5-F6A7-8901-BCDE-F12345678901"
    link_id = "C3D4E5F6-A7B8-9012-CDEF-123456789012"
    hashtag_uti = "com.apple.notes.inlinetextattachment.hashtag"
    mention_uti = "com.apple.notes.inlinetextattachment.mention"
    link_uti = "com.apple.notes.inlinetextattachment.link"
    text = f"{ATTACHMENT_CHAR} {ATTACHMENT_CHAR} {ATTACHMENT_CHAR}"
    runs = [
        build_attribute_run(1, attachment_id=hashtag_id, attachment_uti=hashtag_uti),
        build_attribute_run(1),
        build_attribute_run(1, attachment_id=mention_id, attachment_uti=mention_uti),
        build_attribute_run(1),
        build_attribute_run(1, attachment_id=link_id, attachment_uti=link_uti),
    ]
    payload = gzip.compress(build_note_store_proto(text, runs))
    note_id = builder.add_note("Tokens", folder, account, body=payload)
    builder.add_inline_token(
        note_id,
        uti=hashtag_uti,
        alt_text="#notesctl",
        token="notesctl",
        identifier=hashtag_id,
    )
    builder.add_inline_token(
        note_id,
        uti=mention_uti,
        alt_text="@Editor",
        token="contact-federico",
        identifier=mention_id,
    )
    builder.add_inline_token(
        note_id,
        uti=link_uti,
        alt_text="Export section",
        token="applenotes://showNote?identifier=NOTE-ID&paragraphID=SECTION-ID",
        identifier=link_id,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        tokens = store.get_note(note_id)["tokenRuns"]

    assert [token["offset"] for token in tokens] == [0, 2, 4]
    assert tokens[0]["altText"] == "#notesctl"
    assert tokens[0]["tokenContentIdentifier"] == "notesctl"
    assert tokens[1]["altText"] == "@Editor"
    assert tokens[1]["tokenContentIdentifier"] == "contact-federico"
    assert tokens[2]["altText"] == "Export section"
    assert tokens[2]["tokenContentIdentifier"].startswith("applenotes://showNote?")


def test_get_note_nests_gallery_children_in_deterministic_order(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-gallery")
    folder = builder.add_folder("Notes", account)
    note_id = builder.add_note("Gallery", folder, account, body="Gallery")
    gallery_id = builder.add_attachment(
        note_id,
        uti="com.apple.notes.gallery",
        filename="",
        identifier="GALLERY",
        file_size=0,
    )
    first_id, _ = builder.add_attachment_with_asset(
        note_id,
        "acct-gallery",
        uti="public.jpeg",
        filename="first.jpg",
        identifier="GALLERY-FIRST",
        parent_attachment_id=gallery_id,
    )
    second_id, _ = builder.add_attachment_with_asset(
        note_id,
        "acct-gallery",
        uti="public.png",
        filename="second.png",
        identifier="GALLERY-SECOND",
        parent_attachment_id=gallery_id,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        top_level = store.attachments(note_id=note_id)
        flat = store.attachments(note_id=note_id, include_children=True)
        listed_note = next(note for note in store.notes() if note["id"] == note_id)
        shown_note = store.get_note(note_id)
        nested = shown_note["attachments"]

    assert [item["identifier"] for item in top_level] == ["GALLERY"]
    assert {item["identifier"] for item in flat} == {"GALLERY", "GALLERY-FIRST", "GALLERY-SECOND"}
    assert len(nested) == 1
    assert nested[0]["identifier"] == "GALLERY"
    assert [item["id"] for item in nested[0]["children"]] == [first_id, second_id]
    assert [item["parentAttachmentId"] for item in nested[0]["children"]] == [gallery_id, gallery_id]
    assert listed_note["attachmentCount"] == 1
    assert shown_note["attachmentCount"] == 1


def test_get_note_rich_blocks_from_protobuf(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-rich")
    folder = builder.add_folder("Notes", acct)
    payload = gzip.compress(build_note_store_proto("Alpha\nBeta", []))
    note_id = builder.add_note("Rich", folder, acct, body=payload)
    builder.commit()
    builder.close()
    with NotesStore(db) as store:
        note = store.get_note(note_id)
        assert note["blocks"] == decode_note(payload).blocks
        assert "Alpha" in note["markdown"]


def test_get_note_reuses_one_decode_for_text_and_links(tmp_path, monkeypatch):
    from notesctl import protobuf_text
    from notesctl import store as store_module

    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-reuse")
    folder = builder.add_folder("Notes", account)
    text = "Alpha #work\nRead this"
    payload = gzip.compress(build_note_store_proto(text, [
        build_attribute_run(12, style_type=1),
        build_attribute_run(9, link="https://example.com"),
    ]))
    note_id = builder.add_note("Rich", folder, account, body=payload)
    builder.add_tag("work")
    builder.close()
    calls = []

    def counted(blob, **kwargs):
        calls.append(blob)
        return decode_note(blob, **kwargs)

    monkeypatch.setattr(store_module, "decode_note", counted)
    monkeypatch.setattr(protobuf_text, "decode_note", counted)
    with NotesStore(db) as store:
        note = store.get_note(note_id)
        assert len(calls) == 1
        assert note["body"] == text
        assert note["tags"] == [], "plain #work text is not a tag pill"
        assert note["links"][0]["url"] == "https://example.com"
        assert note["blocks"][0]["style"] == "heading"
        assert store.note_tags(note_id) == note["tags"]
        assert store.note_links(note_id) == note["links"]
        calls.clear()
        assert [item["id"] for item in store.search_query("body:Alpha AND NOT checklist:open")] == [note_id]
        assert len(calls) == 1


def test_get_note_renders_hashtag_and_mention_tokens_as_their_text(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account(identifier="acct-labels")
    folder = builder.add_folder("Notes", account)
    hashtag_id = "A1B2C3D4-E5F6-7890-ABCD-EF1234567890"
    mention_id = "B2C3D4E5-F6A7-8901-BCDE-F12345678901"
    divider_id = "D4E5F6A7-B8C9-0123-DEF1-234567890123"
    hashtag_uti = "com.apple.notes.inlinetextattachment.hashtag"
    mention_uti = "com.apple.notes.inlinetextattachment.mention"
    divider_uti = "com.apple.notes.inlinetextattachment.dividerline"
    text = f"Tagged {ATTACHMENT_CHAR} for {ATTACHMENT_CHAR}\n{ATTACHMENT_CHAR}\nEnd"
    runs = [
        build_attribute_run(7),
        build_attribute_run(1, attachment_id=hashtag_id, attachment_uti=hashtag_uti),
        build_attribute_run(5),
        build_attribute_run(1, attachment_id=mention_id, attachment_uti=mention_uti),
        build_attribute_run(1),
        build_attribute_run(1, attachment_id=divider_id, attachment_uti=divider_uti),
        build_attribute_run(4),
    ]
    payload = gzip.compress(build_note_store_proto(text, runs))
    note_id = builder.add_note("Labels", folder, account, body=payload)
    builder.add_inline_token(note_id, uti=hashtag_uti, alt_text="#notesctl", token="notesctl", identifier=hashtag_id)
    builder.add_inline_token(note_id, uti=mention_uti, alt_text="@Editor", token="contact-editor", identifier=mention_id)
    builder.add_inline_token(note_id, uti=divider_uti, alt_text="", token="", identifier=divider_id)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        note = store.get_note(note_id)

    # A reader sees the tag and the mention, not an anonymous "[attachment]".
    assert note["blocks"][0]["text"] == "Tagged #notesctl for @Editor"
    runs = note["blocks"][0]["runs"]
    assert [run["text"] for run in runs] == ["Tagged ", "#notesctl", " for ", "@Editor"]
    assert runs[1]["attachmentMarker"] is True and runs[1]["attachmentIdentifier"] == hashtag_id
    assert "Tagged #notesctl for @Editor" in note["markdown"]
    assert "[attachment]" not in note["markdown"]
    # A divider has no text of its own and still renders as a rule.
    assert "\n---\n" in note["markdown"]
    # The raw token runs are untouched.
    assert note["tokenRuns"][0]["altText"] == "#notesctl"
    assert note["attachmentCount"] == 0


def test_attachments_accepts_a_note_uuid(basic_store_db):
    with NotesStore(basic_store_db) as store:
        welcome = next(note for note in store.notes(limit=100) if note["title"] == "Welcome")
        by_id = store.attachments(welcome["id"])
        by_uuid = store.attachments(welcome["identifier"])
        assert by_id and by_id == by_uuid
        assert store.attachments(str(welcome["id"])) == by_id
        assert store.attachments(999_999) == []
        assert store.attachments("00000000-0000-0000-0000-000000000000") == []


def test_plain_hash_text_is_not_a_tag_even_when_the_account_has_that_tag(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-scan")
    folder = builder.add_folder("Notes", acct)
    builder.add_tag("personal")
    note_id = builder.add_note("Scan Me", folder, acct, body="Remember #personal tasks")
    builder.commit()
    builder.close()
    with NotesStore(db) as store:
        # Notes tags a note only with a tag pill; text that looks like one is prose.
        assert store.note_tags(note_id) == []
        assert store.get_note(note_id)["tags"] == []


def test_search_matches_title_and_reports_matched_in(basic_store_db):
    with NotesStore(basic_store_db) as store:
        matches = store.search("Roadmap")
        assert len(matches) == 1
        assert matches[0]["title"] == "Roadmap"
        assert matches[0]["matchedIn"] == ["title"]


def test_find_notes_by_exact_title_is_literal_case_insensitive_and_folder_aware(
    basic_store_db,
):
    with NotesStore(basic_store_db) as store:
        matches = store.find_notes_by_exact_title("roadmap")
        assert [note["title"] for note in matches] == ["Roadmap"]
        assert store.find_notes_by_exact_title("Road", folder="Projects") == []
        assert [
            note["title"]
            for note in store.find_notes_by_exact_title("Roadmap", folder="Projects")
        ] == ["Roadmap"]


def test_find_notes_by_exact_title_scopes_the_folder_before_the_scan_cap(tmp_path):
    # With the folder applied after the scan, a folder's older note fell
    # outside the newest scan_limit rows of the whole library and was missed.
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-exact-title")
    notes_folder = builder.add_folder("Notes", acct)
    archive = builder.add_folder("Archive", acct)
    target = builder.add_note("Budget", archive, acct, body="Budget\nOld", modified=1_700_000_000.0)
    builder.add_note("Newer", notes_folder, acct, body="Newer", modified=1_700_000_900.0)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        matches = store.find_notes_by_exact_title("Budget", folder="Archive", scan_limit=1)
    assert [note["id"] for note in matches] == [target]


def test_cut_off_persisted_title_reads_as_the_full_first_line(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-long-title")
    folder = builder.add_folder("Notes", acct)
    full = "Quarterly planning notes for the MacStories Weekly and monthly newsletter"
    payload = gzip.compress(build_note_store_proto(f"{full}\nBody", []))
    note_id = builder.add_note(full, folder, acct, body=payload)
    # Notes persists a longer computed title as its first 67 characters + U+2026.
    cut_off = full[:67] + "…"
    builder.conn.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZTITLE1=? WHERE Z_PK=?", (cut_off, note_id))
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        assert store.get_note(note_id)["title"] == full
        assert [note["title"] for note in store.find_notes_by_exact_title(full)] == [full]
        # The cut-off form that list views still show resolves as well.
        assert [note["id"] for note in store.find_notes_by_exact_title(cut_off)] == [note_id]
        assert [note["id"] for note in store.search_query("title:newsletter")] == [note_id]


def test_attachment_placeholder_is_neither_searched_nor_counted(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-photo")
    folder = builder.add_folder("Notes", acct)
    text = f"Holiday\nBeach day {ATTACHMENT_CHAR}\n"
    runs = [
        build_attribute_run(len("Holiday\n"), style_type=0),
        build_attribute_run(len("Beach day ")),
        build_attribute_run(1, attachment_id="IMG-1", attachment_uti="public.jpeg"),
        build_attribute_run(1),
    ]
    note_id = builder.add_note(
        "Holiday", folder, acct, body=gzip.compress(build_note_store_proto(text, runs))
    )
    builder.add_attachment(note_id, identifier="IMG-1")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        note = store.get_note(note_id)
        # "[attachment]" is only how the body displays the photo.
        assert note["body"] == "Holiday\nBeach day [attachment]"
        assert note["wordCount"] == 3
        assert note["charCount"] == len("Holiday\nBeach day")
        assert store.search("attachment") == []
        assert store.search_query("attachment") == []
        assert [match["id"] for match in store.search_query("words:=3")] == [note_id]


def test_search_filters_by_folder(basic_store_db):
    with NotesStore(basic_store_db) as store:
        matches = store.search("Ship", folder="Projects")
        assert [match["title"] for match in matches] == ["Roadmap"]
        assert store.search("Welcome", folder="Projects") == []


def test_folder_and_account_filters_take_the_identifiers_read_results_carry(basic_store_db):
    with NotesStore(basic_store_db) as store:
        assert [match["title"] for match in store.search("Ship", folder="folder-projects")] == ["Roadmap"]
        assert {note["title"] for note in store.notes(folder="folder-projects")} == {"Roadmap"}
        by_name = {note["title"] for note in store.search_query('account:"iCloud" AND title:Roadmap')}
        assert by_name == {"Roadmap"}
        assert {note["title"] for note in store.search_query("account:acct-1 AND title:Roadmap")} == by_name
        assert {note["title"] for note in store.search_query("folder:folder-projects")} == {"Roadmap"}


def test_active_note_lists_and_searches_exclude_recently_deleted(basic_store_db):
    with NotesStore(basic_store_db) as store:
        active_titles = {note["title"] for note in store.notes(limit=100)}
        assert "Recently Deleted Item" not in active_titles
        assert "Deleted Draft" not in active_titles

        all_titles = {
            note["title"] for note in store.notes(limit=100, include_deleted=True)
        }
        assert "Recently Deleted Item" in all_titles
        assert "Deleted Draft" in all_titles

        assert store.search("Recently Deleted Item") == []
        assert store.search_query('title:"Recently Deleted Item"') == []


def test_search_does_not_raise_when_body_empty(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account()
    folder = builder.add_folder("Notes", acct)
    builder.add_note("Title Only", folder, acct, body=None, snippet="preview")
    builder.commit()
    builder.close()
    with NotesStore(db) as store:
        matches = store.search("Title")
        assert matches[0]["matchedIn"] == ["title"]


def test_export_attachment_copies_asset_file(basic_store_db, tmp_path):
    with NotesStore(basic_store_db) as store:
        attachments = store.attachments()
        welcome_att = next(att for att in attachments if att["filename"] == "hello.jpg")
        dest = tmp_path / "exports"
        exported = store.export_attachment(welcome_att["id"], dest)
        assert exported is not None
        exported_path = Path(exported)
        assert exported_path.exists()
        assert exported_path.read_bytes() == b"welcome-image-bytes"


def test_direct_attachment_export_suffixes_instead_of_replacing(basic_store_db, tmp_path):
    with NotesStore(basic_store_db) as store:
        welcome_att = next(att for att in store.attachments() if att["filename"] == "hello.jpg")
        dest = tmp_path / "exports"
        first = Path(store.export_attachment(welcome_att["id"], dest))
        first.write_bytes(b"edited copy")
        second = Path(store.export_attachment(welcome_att["id"], dest))
    assert first.name == "hello.jpg" and second.name == "hello-2.jpg"
    assert first.read_bytes() == b"edited copy"
    assert second.read_bytes() == b"welcome-image-bytes"


def test_hosted_attachment_export_suffixes_instead_of_replacing(
    basic_store_db,
    tmp_path,
    monkeypatch,
):
    destination = tmp_path / "exports"
    bundle = CapabilityBundle()
    token, _display = authorize_output_directory(bundle, str(destination))
    validated = validate_output_metadata(bundle.output_metadata, bundle)
    monkeypatch.setenv(OUTPUT_CAPABILITY_ENV, output_environment(validated))
    monkeypatch.setenv(HOST_ACTIVE_ENV, "1")
    existing = destination / "hello.jpg"
    existing.write_bytes(b"existing")

    with NotesStore(basic_store_db) as store:
        attachment = next(
            item for item in store.attachments() if item["filename"] == "hello.jpg"
        )
        exported = store.export_attachment(attachment["id"], token)

    finalize_output_receipts(bundle.output_receipts, success=True)
    bundle.close()
    assert existing.read_bytes() == b"existing"
    assert exported is not None
    assert substitute_output_receipts(
        exported.encode(),
        bundle.output_receipts,
    ).decode() == str(destination / "hello-2.jpg")
    assert (destination / "hello-2.jpg").read_bytes() == b"welcome-image-bytes"


def test_export_attachment_prefers_the_asset_over_its_own_preview(tmp_path):
    """A thumbnail is never the thing a caller asked to export."""
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-export-pref")
    note_id = builder.add_note("Photo", folder, acct, body="Photo")
    att_pk, _asset = builder.add_attachment_with_asset(
        note_id,
        "acct-export-pref",
        uti="public.jpeg",
        filename="photo.jpg",
        identifier="PHOTO-WITH-PREVIEW",
        media_identifier="media-photo",
        asset_bytes=b"real-asset-bytes",
        layout="modern",
    )
    preview = builder.add_preview_asset(
        "acct-export-pref", "PHOTO-WITH-PREVIEW", asset_bytes=b"thumbnail-bytes"
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        attachment = next(
            att for att in store.attachments(note_id=note_id)
            if att["identifier"] == "PHOTO-WITH-PREVIEW"
        )
        assert str(preview) in attachment["paths"]
        exported = store.export_attachment(att_pk, tmp_path / "out")

    assert exported is not None
    assert Path(exported).read_bytes() == b"real-asset-bytes"


def test_export_attachment_copies_exactly_the_named_source_path(tmp_path):
    """An explicit source is copied verbatim; a foreign path is not exportable."""
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-export-src")
    note_id = builder.add_note("Photo", folder, acct, body="Photo")
    att_pk, _asset = builder.add_attachment_with_asset(
        note_id,
        "acct-export-src",
        uti="public.jpeg",
        filename="photo.jpg",
        identifier="SOURCED",
        media_identifier="media-sourced",
        asset_bytes=b"real-asset-bytes",
        layout="modern",
    )
    preview = builder.add_preview_asset(
        "acct-export-src", "SOURCED", asset_bytes=b"thumbnail-bytes"
    )
    builder.commit()
    builder.close()

    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not-this-attachments-file")

    with NotesStore(db) as store:
        chose_preview = store.export_attachment(
            att_pk, tmp_path / "named", source_path=str(preview)
        )
        assert Path(chose_preview).read_bytes() == b"thumbnail-bytes"
        assert Path(chose_preview).name == "photo.png"
        # A path this attachment does not own is refused rather than copied.
        assert store.export_attachment(att_pk, tmp_path / "named", source_path=str(outside)) is None


def test_export_attachment_preview_suffix_stays_within_one_name(tmp_path):
    """A 255-byte stored name plus a preview's .png still fits one file name (R10)."""
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-export-long")
    note_id = builder.add_note("Photo", folder, acct, body="Photo")
    att_pk, _asset = builder.add_attachment_with_asset(
        note_id,
        "acct-export-long",
        filename="a" * 255,
        identifier="LONG-NAME",
    )
    preview = builder.add_preview_asset("acct-export-long", "LONG-NAME")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        exported = store.export_attachment(att_pk, tmp_path / "out", source_path=str(preview))

    assert exported is not None
    assert Path(exported).suffix == ".png"
    assert len(Path(exported).name.encode()) <= 255


def test_export_attachment_numbers_a_full_length_name_within_one_name(tmp_path):
    """A second copy of a 255-byte name gets a shorter numbered name, not ENAMETOOLONG."""
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-export-twice")
    note_id = builder.add_note("Photo", folder, acct, body="Photo")
    att_pk, _asset = builder.add_attachment_with_asset(
        note_id, "acct-export-twice", filename="a" * 251 + ".png", identifier="TWICE"
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        first = store.export_attachment(att_pk, tmp_path / "out")
        second = store.export_attachment(att_pk, tmp_path / "out")

    assert first is not None and second is not None and first != second
    assert Path(second).name.endswith("-2.png")
    assert len(Path(second).name.encode()) <= 255


def test_export_attachment_returns_none_without_asset(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-missing")
    folder = builder.add_folder("Notes", acct)
    note_id = builder.add_note("No Asset", folder, acct)
    att_id = builder.add_attachment(note_id, identifier="missing-att")
    builder.commit()
    builder.close()
    with NotesStore(db) as store:
        assert store.export_attachment(att_id, tmp_path / "out") is None


def test_export_attachment_resolves_gallery_images_within_the_note(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-export-gallery")
    body = _body_with_attachments(ATTACHMENT_CHAR, [("GALLERY", "com.apple.notes.gallery")])
    note_id = builder.add_note("Gallery", folder, acct, body=body)
    other_note = builder.add_note("Other", folder, acct, body="Other")
    gallery_pk = builder.add_attachment(
        note_id, uti="com.apple.notes.gallery", filename="", identifier="GALLERY", file_size=0
    )
    image_pk, _asset = builder.add_attachment_with_asset(
        note_id,
        "acct-export-gallery",
        uti="public.jpeg",
        filename="one.jpg",
        identifier="GALLERY-ONE",
        media_identifier="media-gallery-one",
        asset_bytes=b"gallery-image-bytes",
        layout="modern",
        parent_attachment_id=gallery_pk,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        # A gallery image is a child row, hidden from the attachment list.
        assert image_pk not in [item["id"] for item in store.attachments(note_id=note_id)]
        exported = store.export_attachment(image_pk, tmp_path / "out", note_id=note_id)
        assert Path(exported).read_bytes() == b"gallery-image-bytes"
        # The lookup is limited to the named note.
        assert store.export_attachment(image_pk, tmp_path / "elsewhere", note_id=other_note) is None


def test_stats_include_pinned_smart_and_checklist_counts(basic_store_db):
    with NotesStore(basic_store_db) as store:
        stats = store.stats()
        assert stats["pinnedNotes"] == 1
        assert stats["smartFolders"] == 1
        assert stats["checklistNotes"] == 1
        assert stats["notes"] == 7
        assert stats["tags"] == 2


def test_stats_pinned_count_matches_the_active_pinned_listing(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-stats")
    trash = builder.add_folder("Trash", acct, folder_type=1, identifier="folder-stats-trash")
    builder.add_note("Active pin", folder, acct, pinned=1)
    builder.add_note("Trash pin", trash, acct, pinned=1)
    builder.add_note("Tombstoned pin", folder, acct, pinned=1, marked_for_deletion=1)
    builder.add_note("Folderless pin", None, acct, pinned=1)
    builder.add_note("Cloud pin", folder, acct, pinned=1, needs_fetch=1)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        pinned = store.pinned()
        stats = store.stats()

    assert [note["title"] for note in pinned] == ["Active pin"]
    assert stats["pinnedNotes"] == len(pinned) == 1


def test_quick_notes_returns_system_paper_notes(basic_store_db):
    with NotesStore(basic_store_db) as store:
        quick = store.quick_notes()
        assert [note["title"] for note in quick] == ["Quick Scratch"]
        assert quick[0]["isSystemPaper"] is True


def test_quick_notes_excludes_notes_in_the_trash_folder(tmp_path):
    """A quick note dragged to Recently Deleted is not yet marked for deletion.

    The trash *folder* and the deletion *mark* are two different states (see
    ``trash()``), and a listing of live notes must exclude both.
    """
    db = tmp_path / "trashed-quick.sqlite"
    b = StoreBuilder(db)
    acct = b.add_account("iCloud")
    notes_folder = b.add_folder("Notes", acct, identifier="folder-notes")
    trash = b.add_folder("Trash", acct, folder_type=1, identifier="folder-trash2")
    b.add_note("Live quick note", notes_folder, acct, system_paper=1)
    b.add_note("Trashed quick note", trash, acct, system_paper=1)
    b.add_note("Pinned in trash", trash, acct, pinned=1)
    b.commit()
    b.close()
    with NotesStore(db) as store:
        assert [n["title"] for n in store.quick_notes()] == ["Live quick note"]
        assert [n["title"] for n in store.pinned()] == []


def test_trash_hides_tombstoned_notes_by_default(basic_store_db):
    with NotesStore(basic_store_db) as store:
        trashed = store.trash()
        assert len(trashed) == 1
        assert trashed[0]["title"] == "Recently Deleted Item"
        assert trashed[0]["deleted"] is True
        assert trashed[0]["folder"] == "Trash"
        assert "tombstoned" not in trashed[0]


def test_trash_include_tombstoned_shows_hidden_rows(basic_store_db):
    with NotesStore(basic_store_db) as store:
        trashed = store.trash(include_tombstoned=True)
        titles = {note["title"] for note in trashed}
        assert "Recently Deleted Item" in titles
        assert "Deleted Draft" in titles
        tombstoned = [note for note in trashed if note.get("tombstoned")]
        assert len(tombstoned) == 1
        assert tombstoned[0]["title"] == "Deleted Draft"


def test_locked_notes_metadata_without_body_decode(basic_store_db):
    with NotesStore(basic_store_db) as store:
        locked = store.locked_notes()
        assert len(locked) == 1
        assert locked[0]["title"] == "Secrets"
        assert locked[0]["isLocked"] is True
        assert locked[0]["passwordHint"] == "hint123"
        assert "body" not in locked[0]


def test_note_links_merges_inline_and_card_attachments(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-links")
    folder = builder.add_folder("Notes", acct)
    link_run = build_attribute_run(11, link="https://inline.example/a")
    payload = gzip.compress(build_note_store_proto("Visit inline", [link_run]))
    note_id = builder.add_note("Links", folder, acct, body=payload)
    builder.add_attachment(
        note_id,
        uti="public.url",
        identifier="card-link",
        url="https://card.example/b",
        filename="",
    )
    builder.commit()
    builder.close()
    with NotesStore(db) as store:
        links = store.note_links(note_id)
        assert len(links) == 2
        kinds = {link["kind"] for link in links}
        assert kinds == {"inline", "card"}
        urls = {link["url"] for link in links}
        assert urls == {"https://inline.example/a", "https://card.example/b"}


def test_get_note_links_include_card_attachment(basic_store_db):
    with NotesStore(basic_store_db) as store:
        welcome = store.get_note(next(n["id"] for n in store.notes(limit=100) if n["title"] == "Welcome"))
        urls = {link["url"] for link in welcome["links"]}
        assert "https://example.com/welcome" in urls
        card = next(link for link in welcome["links"] if link["kind"] == "card")
        assert card["title"]


def test_account_links_sql_attachments(basic_store_db):
    with NotesStore(basic_store_db) as store:
        links = store.account_links()
        assert any(link["url"] == "https://example.com/welcome" for link in links)
        welcome_link = next(link for link in links if link["url"] == "https://example.com/welcome")
        assert welcome_link["noteTitle"] == "Welcome"
        assert welcome_link["folder"] == "Notes"
        assert welcome_link["account"] == "iCloud"


def test_account_links_filters_by_folder(basic_store_db):
    with NotesStore(basic_store_db) as store:
        notes_links = store.account_links(folder="Notes")
        assert {link["url"] for link in notes_links} == {"https://example.com/welcome"}
        links = store.account_links(folder="Projects")
        assert links == []


def test_account_links_include_inline(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account()
    folder = builder.add_folder("Notes", acct)
    link_run = build_attribute_run(8, link="https://inline-only.example")
    payload = gzip.compress(build_note_store_proto("Go inline", [link_run]))
    builder.add_note("Inline Only", folder, acct, body=payload)
    builder.commit()
    builder.close()
    with NotesStore(db) as store:
        sql_only = store.account_links()
        assert sql_only == []
        with_inline = store.account_links(include_inline=True)
        assert len(with_inline) == 1
        assert with_inline[0]["url"] == "https://inline-only.example"


def test_links_read_note_link_chips_per_note_and_across_the_account(tmp_path):
    """A note-link chip is an inline attachment, so the link-card query never sees it."""
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account()
    folder = builder.add_folder("Notes", acct)
    target = "11111111-1111-4111-8111-111111111111"
    builder.add_note("Renamed plan", folder, acct, identifier=target)
    chip_id = "F1E2D3C4-B5A6-4789-9ABC-DEF012345678"
    chip_uti = "com.apple.notes.inlinetextattachment.link"
    text = f"See {ATTACHMENT_CHAR} first"
    runs = [
        build_attribute_run(4),
        build_attribute_run(1, attachment_id=chip_id, attachment_uti=chip_uti),
        build_attribute_run(6),
    ]
    source = builder.add_note(
        "Source", folder, acct, body=gzip.compress(build_note_store_proto(text, runs))
    )
    # The form the Notes link editor writes: lower-case UUID, an owner query.
    token = f"applenotes:note/{target.lower()}?ownerIdentifier=_owner"
    builder.add_inline_token(source, uti=chip_uti, alt_text="Old plan", token=token, identifier=chip_id)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        per_note = store.note_links(source)
        across = store.account_links()
        note = store.get_note(source)

    # links reads the target's current title, as the chip shows it, not the stored "Old plan".
    assert per_note == [{"url": token, "title": "Renamed plan", "kind": "note", "targetNote": target}]
    assert [(row["kind"], row["targetNote"], row["noteTitle"]) for row in across] == [
        ("note", target, "Source")
    ]
    # The chip reads as the target's current title and carries its address.
    chip = note["blocks"][0]["runs"][1]
    assert note["blocks"][0]["text"] == "See Renamed plan first"
    assert (chip["text"], chip["link"], chip["attachmentMarker"]) == ("Renamed plan", token, True)
    assert f"[Renamed plan]({token})" in note["markdown"]


def test_a_note_opens_by_its_identifier_in_another_case(tmp_path):
    # links reports applenotes:note/<lowercase> targets upper-cased; an older note may store lower case.
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account()
    folder = builder.add_folder("Notes", acct)
    stored = "8f0c1a2b-1111-4222-8333-444455556666"
    builder.add_note("Lower-case note", folder, acct, identifier=stored)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        assert store.get_note(stored.upper())["identifier"] == stored
        assert store.get_note(stored)["title"] == "Lower-case note"
        assert store.first_image(stored.upper()) is None  # resolves the note, which has no image


def test_a_note_link_chip_shows_one_title_in_links_show_and_both_exports(tmp_path):
    """Current title first, then the stored text, then the address, on every surface."""
    from notesctl.html_export import render_note_html
    from notesctl.template_render import render_template_export

    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account()
    folder = builder.add_folder("Notes", acct)
    target = "11111111-1111-4111-8111-111111111111"
    builder.add_note("Renamed plan", folder, acct, identifier=target)
    stale_id, unnamed_id = "F1E2D3C4-B5A6-4789-9ABC-DEF012345678", "A1E2D3C4-B5A6-4789-9ABC-DEF012345678"
    chip_uti = "com.apple.notes.inlinetextattachment.link"
    text = f"See {ATTACHMENT_CHAR} and {ATTACHMENT_CHAR}"
    runs = [
        build_attribute_run(4),
        build_attribute_run(1, attachment_id=stale_id, attachment_uti=chip_uti),
        build_attribute_run(5),
        build_attribute_run(1, attachment_id=unnamed_id, attachment_uti=chip_uti),
    ]
    source = builder.add_note("Source", folder, acct, body=gzip.compress(build_note_store_proto(text, runs)))
    stale = f"applenotes://showNote?identifier={target}"
    # A chip Notes wrote stores no text; this one points at a note that is gone.
    gone = "applenotes:note/22222222-2222-4222-8222-222222222222?ownerIdentifier=_owner"
    builder.add_inline_token(source, uti=chip_uti, alt_text="Old plan", token=stale, identifier=stale_id)
    builder.add_inline_token(source, uti=chip_uti, alt_text=None, token=gone, identifier=unnamed_id)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        note = store.get_note(source)
        titles = {row["url"]: row["title"] for row in store.note_links(source)}
        across = {row["url"]: row["title"] for row in store.account_links()}
        exported = render_template_export(store, [note], {"schemaVersion": 1, "name": "t", "extends": "standard-markdown"})
    expected = {stale: "Renamed plan", gone: gone}
    assert titles == across == {row["url"]: row["title"] for row in note["links"]} == expected
    page = render_note_html(note, embed_assets=False)
    assert ">Renamed plan</a>" in page and f">{gone}</a>" in page and "Old plan" not in page
    assert f"[Renamed plan]({stale})" in exported["markdown"] and "Old plan" not in exported["markdown"]


def test_account_links_filters_cards_and_inline_by_account_identifier_and_active_state(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(name="Work", identifier="acct-work")
    folder = builder.add_folder("Notes", acct)
    trash = builder.add_folder("Trash", acct, folder_type=1, identifier="folder-links-trash")

    def add_link_note(title, folder_id, slug, *, marked_for_deletion=0):
        inline_url = f"https://inline.example/{slug}"
        card_url = f"https://card.example/{slug}"
        text = f"Read {slug}"
        payload = gzip.compress(
            build_note_store_proto(text, [build_attribute_run(len(text), link=inline_url)])
        )
        note_id = builder.add_note(
            title,
            folder_id,
            acct,
            body=payload,
            marked_for_deletion=marked_for_deletion,
        )
        builder.add_attachment(
            note_id,
            uti="public.url",
            identifier=f"card-{slug}",
            url=card_url,
            filename="",
        )

    add_link_note("Active links", folder, "active")
    add_link_note("Trash links", trash, "trash")
    add_link_note("Tombstoned links", folder, "tombstone", marked_for_deletion=1)
    add_link_note("Folderless links", None, "folderless")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        by_name = store.account_links(account="Work", folder="Notes", include_inline=True)
        by_identifier = store.account_links(account="acct-work", folder="Notes", include_inline=True)
        unknown = store.account_links(account="missing", include_inline=True)

    expected = {"https://inline.example/active", "https://card.example/active"}
    assert {link["url"] for link in by_name} == expected
    assert {link["url"] for link in by_identifier} == expected
    assert unknown == []


def test_scoped_inline_link_scan_reaches_older_notes_and_uses_the_note_title(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    main_account = builder.add_account(name="iCloud", identifier="acct-main")
    archive_account = builder.add_account(name="Archive Account", identifier="acct-archive")
    notes_folder = builder.add_folder("Notes", main_account)
    archive = builder.add_folder("Archive", archive_account)
    text = "See the old spec"
    payload = gzip.compress(
        build_note_store_proto(text, [build_attribute_run(len(text), link="https://inline.example/spec")])
    )
    archived = builder.add_note("Old spec", archive, archive_account, body=payload, modified=1_600_000_000.0)
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZTITLE1=? WHERE Z_PK=?", ("Old spec (2020)", archived)
    )
    builder.add_attachment(archived, uti="public.url", identifier="card-spec", url="https://card.example/spec", filename="")
    # 500 newer notes elsewhere once filled the whole library-wide inline scan.
    for index in range(500):
        builder.add_note(f"Newer {index}", notes_folder, main_account, modified=1_700_000_000.0 + index)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        by_folder = store.account_links(folder="Archive", include_inline=True)
        by_account = store.account_links(account="acct-archive", include_inline=True)

    expected = {
        ("https://inline.example/spec", "Old spec (2020)"),
        ("https://card.example/spec", "Old spec (2020)"),
    }
    assert {(link["url"], link["noteTitle"]) for link in by_folder} == expected
    assert {(link["url"], link["noteTitle"]) for link in by_account} == expected


def test_account_links_uses_attachment_account_and_sort_name_fallback(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    builder.add_account(name="Other", identifier="acct-other")
    acct = builder.add_account(name="placeholder", identifier="acct-card")
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT "
        "SET ZNAME=NULL, ZACCOUNTNAMEFORACCOUNTLISTSORTING='Local Notes' WHERE Z_PK=?",
        (acct,),
    )
    folder = builder.add_folder("Notes", acct)
    note_id = builder.add_note("Attachment-owned", folder, None)
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="attachment-owned-card",
        url="https://attachment-account.example",
        account_id=acct,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        by_name = store.account_links(account="Local Notes")
        by_identifier = store.account_links(account="acct-card")
        wrong_account = store.account_links(account="acct-other")

    assert len(by_name) == len(by_identifier) == 1
    assert by_name[0]["url"] == "https://attachment-account.example"
    assert by_name[0]["account"] == "Local Notes"
    assert by_name[0]["accountIdentifier"] == "acct-card"
    assert by_identifier == by_name
    assert wrong_account == []


def test_folder_and_note_rows_use_the_account_sort_name_when_the_name_is_missing(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    builder.add_account(name="iCloud", identifier="acct-icloud")
    local = builder.add_account(name="placeholder", identifier="acct-local")
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT "
        "SET ZNAME=NULL, ZACCOUNTNAMEFORACCOUNTLISTSORTING='On My Mac' WHERE Z_PK=?",
        (local,),
    )
    folder = builder.add_folder("Projects", local)
    builder.add_note("Local plan", folder, local)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        projects = next(item for item in store.folders() if item["name"] == "Projects")
        note = next(item for item in store.notes() if item["title"] == "Local plan")
        names = {account["identifier"]: account["name"] for account in store.accounts()}

    assert names["acct-local"] == "On My Mac"
    assert projects["account"] == "On My Mac"
    assert projects["accountIdentifier"] == "acct-local"
    assert note["account"] == "On My Mac"


def test_smart_folder_decodes_query_filters(basic_store_db):
    with NotesStore(basic_store_db) as store:
        recent = next(folder for folder in store.folders() if folder["name"] == "Recent")
        assert recent["match"] == "all"
        types = {flt["type"] for flt in recent["filters"]}
        assert types == {"checklistCompleted", "tag"}
        tag_filter = next(flt for flt in recent["filters"] if flt["type"] == "tag")
        assert tag_filter["value"] == "work"


def test_decode_smart_query_or_match(basic_store_db):
    with NotesStore(basic_store_db) as store:
        decoded = store.decode_smart_query(
            {
                "entity": "note",
                "type": {"and": [{"deleted": False}, {"or": [{"pinned": True}, {"tag": "personal"}]}]},
            }
        )
        assert decoded["match"] == "any"
        assert len(decoded["filters"]) == 2


def test_decode_smart_query_none_match(basic_store_db):
    with NotesStore(basic_store_db) as store:
        decoded = store.decode_smart_query(
            {
                "entity": "note",
                "type": {"and": [{"deleted": False}, {"not": {"or": [{"tag": "spam"}]}}]},
            }
        )
        assert decoded["match"] == "none"
        assert decoded["filters"][0]["type"] == "tag"
        assert decoded["filters"][0]["excluded"] is True


def test_decode_native_tag_group_hides_internal_deleted_and_preserves_operator(
    basic_store_db,
):
    with NotesStore(basic_store_db) as store:
        decoded = store.decode_smart_query(
            {
                "entity": "note",
                "type": {
                    "and": [
                        {"deleted": False},
                        {
                            "and": [
                                {
                                    "and": [
                                        {"deleted": False},
                                        {
                                            "or": [
                                                {"tag": "work"},
                                                {"not": {"tag": "personal"}},
                                            ]
                                        },
                                    ]
                                }
                            ]
                        },
                    ]
                },
            }
        )
    assert decoded["match"] == "all"
    assert decoded["filters"] == [
        {"type": "tag", "value": "work", "tagMatch": "any"},
        {
            "type": "tag",
            "value": "personal",
            "excluded": True,
            "tagMatch": "any",
        },
    ]


def test_decode_smart_query_supports_any_tag_custom_date_and_participants(
    basic_store_db,
):
    with NotesStore(basic_store_db) as store:
        decoded = store.decode_smart_query(
            {
                "entity": "note",
                "type": {
                    "and": [
                        {"deleted": False},
                        {
                            "and": [
                                {"and": [{"tagged": True}, {"deleted": False}]},
                                {
                                    "creationDateRelativeRange": {
                                        "type": 6,
                                        "customAmount": 3,
                                        "customUnit": 2,
                                    }
                                },
                                {"sharedParticipant": "shared-user"},
                                {"mentionParticipant": "mentioned-user"},
                                {"mention": True},
                            ]
                        },
                    ]
                },
            }
        )
    assert decoded["filters"] == [
        {"type": "tagged", "value": True, "tagMatch": "all"},
        {
            "type": "creationDateRelativeRange",
            "value": "custom",
            "rangeType": 6,
            "customAmount": 3,
            "customUnit": 2,
            "customUnitName": "weeks",
        },
        {"type": "sharedParticipant", "value": "shared-user"},
        {"type": "mentionParticipant", "value": "mentioned-user"},
        {"type": "mention", "value": True},
    ]


def test_decode_smart_query_relative_and_absolute_dates(basic_store_db):
    with NotesStore(basic_store_db) as store:
        decoded = store.decode_smart_query(
            {
                "entity": "note",
                "type": {
                    "and": [
                        {"deleted": False},
                        {
                            "and": [
                                {"modificationDateRelativeRange": {"type": 2}},
                                {"creationDateRange": {"fromDate": 100.0, "toDate": 200.0}},
                            ]
                        },
                    ]
                },
            }
        )
        rel = next(flt for flt in decoded["filters"] if flt["type"] == "modificationDateRelativeRange")
        assert rel["value"] == "last7Days"
        absolute = next(flt for flt in decoded["filters"] if flt["type"] == "creationDateRange")
        assert absolute["from"] is not None
        assert absolute["to"] is not None


def test_get_note_richer_metadata(basic_store_db):
    with NotesStore(basic_store_db) as store:
        note = store.get_note(next(n["id"] for n in store.notes(limit=100) if n["title"] == "Welcome"))
        assert note["deepLink"].startswith("applenotes://showNote?identifier=")
        assert "charCount" in note
        assert "wordCount" in note
        assert note["charCount"] > 0


def test_attachment_kind_classification(basic_store_db):
    with NotesStore(basic_store_db) as store:
        attachments = {att["identifier"]: att for att in store.attachments()}
        assert attachments["att-welcome"]["kind"] == "image"
        assert attachments["att-link-card"]["kind"] == "url"
        assert attachments["att-audio"]["kind"] == "audio"


def test_paper_attachment_classifies_as_drawing():
    assert classify_attachment_kind("com.apple.paper") == "drawing"


@pytest.mark.parametrize(
    ("uti", "kind"),
    [
        ("com.apple.quicktime-movie", "video"),
        ("com.compuserve.gif", "image"),
        ("public.tiff", "image"),
        ("public.mp3", "audio"),
    ],
)
def test_common_media_utis_classify_by_what_they_are(uti, kind):
    # An iPhone video, a GIF, a TIFF, and an MP3 name their kind nowhere in
    # the UTI; classified as "other" they escaped has:video, has:image, and
    # firstImage, and HTML export linked them instead of embedding them.
    assert classify_attachment_kind(uti) == kind


def test_audio_attachment_asset_path_modern_layout(basic_store_db):
    with NotesStore(basic_store_db) as store:
        audio = next(att for att in store.attachments() if att["identifier"] == "att-audio")
        assert audio["paths"]
        assert any(path.endswith("memo.m4a") for path in audio["paths"])
        m4a_path = next(path for path in audio["paths"] if path.endswith("memo.m4a"))
        assert Path(m4a_path).read_bytes() == b"fake-audio-bytes"


def test_notes_list_includes_deep_link(basic_store_db):
    with NotesStore(basic_store_db) as store:
        note = next(n for n in store.notes(limit=100) if n["title"] == "Welcome")
        assert note["deepLink"].startswith("applenotes://showNote?identifier=")


# ── Preview assets, first image, and derived note fields ─────────────────────


def _attachment_note_store(tmp_path, *, account="acct-visual"):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier=account)
    folder = builder.add_folder("Notes", acct)
    return db, builder, acct, folder


def _body_with_attachments(text: str, identifiers: list[tuple[str, str]]) -> bytes:
    """A gzipped note payload whose runs name attachments in document order."""
    runs = [build_attribute_run(1, attachment_id=identifier, attachment_uti=uti) for identifier, uti in identifiers]
    return gzip.compress(build_note_store_proto(text, runs))


def test_attachments_split_rendered_preview_from_the_asset_itself(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-preview")
    note_id = builder.add_note("Link note", folder, acct, body="Read this")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="LINK-CARD",
        url="https://example.com/story",
        file_size=0,
    )
    preview = builder.add_preview_asset("acct-preview", "LINK-CARD")
    _, asset = builder.add_attachment_with_asset(
        note_id,
        "acct-preview",
        uti="public.jpeg",
        filename="photo.jpg",
        identifier="PHOTO",
        media_identifier="media-photo",
        layout="modern",
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        by_identifier = {att["identifier"]: att for att in store.attachments(note_id=note_id)}

    card = by_identifier["LINK-CARD"]
    assert card["previewPath"] == str(preview)
    assert card["assetPaths"] == []
    assert str(preview) in card["paths"]

    photo = by_identifier["PHOTO"]
    assert photo["previewPath"] is None
    assert photo["assetPaths"] == [str(asset)]


def test_note_links_card_rows_carry_attachment_id_and_preview(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-cards")
    note_id = builder.add_note("Cards", folder, acct, body="Cards")
    card_pk = builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="CARD-ONE",
        url="https://example.com/one",
        file_size=0,
    )
    preview = builder.add_preview_asset("acct-cards", "CARD-ONE")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="CARD-TWO",
        url="https://example.com/two",
        file_size=0,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        cards = {link["url"]: link for link in store.note_links(note_id) if link["kind"] == "card"}

    assert cards["https://example.com/one"]["attachmentId"] == card_pk
    assert cards["https://example.com/one"]["previewPath"] == str(preview)
    # The key is always present, so consumers never have to guess.
    assert cards["https://example.com/two"]["previewPath"] is None


def test_first_image_follows_body_order_not_row_order(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-order")
    body = _body_with_attachments(
        f"{ATTACHMENT_CHAR}{ATTACHMENT_CHAR}",
        [("SECOND-ROW", "public.png"), ("FIRST-ROW", "public.jpeg")],
    )
    note_id = builder.add_note("Ordered", folder, acct, body=body)
    builder.add_attachment_with_asset(
        note_id,
        "acct-order",
        uti="public.jpeg",
        filename="early.jpg",
        identifier="FIRST-ROW",
        media_identifier="media-early",
        layout="modern",
    )
    builder.add_attachment_with_asset(
        note_id,
        "acct-order",
        uti="public.png",
        filename="late.png",
        identifier="SECOND-ROW",
        media_identifier="media-late",
        layout="modern",
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        first = store.first_image(note_id)
        from_note = store.get_note(note_id)["firstImage"]

    # SECOND-ROW has the higher Z_PK but comes first in the body.
    assert first["identifier"] == "SECOND-ROW"
    assert first["kind"] == "image"
    assert first["uti"] == "public.png"
    assert first["path"].endswith("late.png")
    assert first["previewPath"] is None
    assert from_note == first


def test_first_image_does_not_skip_an_undownloaded_lead_image(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-missing-lead")
    body = _body_with_attachments(
        f"{ATTACHMENT_CHAR}{ATTACHMENT_CHAR}",
        [("MISSING", "public.jpeg"), ("DOWNLOADED", "public.png")],
    )
    note_id = builder.add_note("Missing lead", folder, acct, body=body)
    builder.add_attachment(
        note_id,
        uti="public.jpeg",
        filename="lead.jpg",
        identifier="MISSING",
    )
    builder.add_attachment_with_asset(
        note_id,
        "acct-missing-lead",
        uti="public.png",
        filename="second.png",
        identifier="DOWNLOADED",
        layout="modern",
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        first = store.first_image(note_id)

    assert first["identifier"] == "MISSING"
    assert first["path"] is None


def test_first_image_descends_into_gallery_children(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-gallery-first")
    body = _body_with_attachments(ATTACHMENT_CHAR, [("GALLERY", "com.apple.notes.gallery")])
    note_id = builder.add_note("Gallery", folder, acct, body=body)
    gallery_pk = builder.add_attachment(
        note_id,
        uti="com.apple.notes.gallery",
        filename="",
        identifier="GALLERY",
        file_size=0,
    )
    builder.add_attachment_with_asset(
        note_id,
        "acct-gallery-first",
        uti="public.jpeg",
        filename="one.jpg",
        identifier="GALLERY-ONE",
        media_identifier="media-gallery-one",
        layout="modern",
        parent_attachment_id=gallery_pk,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        first = store.first_image(note_id)

    assert first["identifier"] == "GALLERY-ONE"
    assert first["path"].endswith("one.jpg")


def test_first_image_falls_back_to_a_drawing_then_reports_none(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-fallback")
    drawing_body = _body_with_attachments(
        f"{ATTACHMENT_CHAR}{ATTACHMENT_CHAR}",
        [("DOC", "com.adobe.pdf"), ("SKETCH", "com.apple.paper")],
    )
    drawing_note = builder.add_note("Sketchbook", folder, acct, body=drawing_body)
    builder.add_attachment(drawing_note, uti="com.adobe.pdf", filename="doc.pdf", identifier="DOC")
    builder.add_attachment(drawing_note, uti="com.apple.paper", filename="", identifier="SKETCH")
    text_note = builder.add_note("Just words", folder, acct, body="No pictures here")
    builder.add_attachment(text_note, uti="com.adobe.pdf", filename="paper.pdf", identifier="ONLY-PDF")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        assert store.first_image(drawing_note)["identifier"] == "SKETCH"
        assert store.first_image(drawing_note)["kind"] == "drawing"
        assert store.first_image(text_note) is None


def test_first_image_raises_for_a_missing_note(basic_store_db):
    with NotesStore(basic_store_db) as store:
        with pytest.raises(NotesStoreError):
            store.first_image(999999)


def test_get_note_reports_checklist_counts_and_drawing(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-derived")
    runs = [
        build_attribute_run(5, style_type=103, checklist_done=True),
        build_attribute_run(4, style_type=103, checklist_done=False),
    ]
    body = gzip.compress(build_note_store_proto("Done\nTodo", runs))
    note_id = builder.add_note("Tasks", folder, acct, body=body, has_checklist=1)
    builder.add_attachment(note_id, uti="com.apple.drawing.2", filename="", identifier="SKETCH")
    plain_note = builder.add_note("Plain", folder, acct, body="Nothing to check")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        note = store.get_note(note_id)
        plain = store.get_note(plain_note)

    assert note["checklistTotal"] == 2
    assert note["checklistDone"] == 1
    assert note["hasChecklist"] is True
    assert note["hasDrawing"] is True
    assert plain["checklistTotal"] == 0
    assert plain["checklistDone"] == 0
    assert plain["hasDrawing"] is False


def test_paperkit_scans_and_pdfs_are_not_drawings(tmp_path):
    # com.apple.paper.doc.scan and .pdf share the com.apple.paper prefix, but
    # they are a scanned document and a PDF, not a drawing.
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-paper-docs")
    scan_note = builder.add_note("Receipt", folder, acct, body="Scanned receipt")
    builder.add_attachment(scan_note, uti="com.apple.paper.doc.scan", filename="", identifier="DOC-SCAN")
    builder.add_attachment(scan_note, uti="com.apple.paper.doc.pdf", filename="a.pdf", identifier="DOC-PDF")
    sketch_note = builder.add_note("Sketch", folder, acct, body="A drawing")
    builder.add_attachment(sketch_note, uti="com.apple.paper", filename="", identifier="PAPER")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        assert store.get_note(scan_note)["hasDrawing"] is False
        assert [note["title"] for note in store.search_query("has:drawing")] == ["Sketch"]


def test_word_counts_are_opt_in_on_listings(basic_store_db):
    with NotesStore(basic_store_db) as store:
        default_rows = store.notes(limit=100)
        counted = store.notes(limit=100, word_counts=True)
        quick = store.quick_notes(word_counts=True)
        pinned = store.pinned(word_counts=True)
        queried = store.search_query("title:Welcome", word_counts=True)

    assert all("wordCount" not in note for note in default_rows)
    welcome = next(note for note in counted if note["title"] == "Welcome")
    assert welcome["wordCount"] == 5
    assert welcome["charCount"] > 0
    assert all("wordCount" in note for note in quick)
    assert all("wordCount" in note for note in pinned)
    assert queried[0]["wordCount"] == 5


def test_word_counts_distinguish_empty_bodies_from_unknown_bodies(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-counts")
    empty_id = builder.add_note("Empty", folder, acct, body=None)
    locked_id = builder.add_note(
        "Locked",
        folder,
        acct,
        body="encrypted stand-in",
        password_protected=1,
    )
    cloud_id = builder.add_note("Cloud placeholder", folder, acct, body=None, needs_fetch=1)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        default_rows = {note["id"]: note for note in store.notes()}
        counted = {note["id"]: note for note in store.notes(word_counts=True)}
        shown = {note_id: store.get_note(note_id) for note_id in (empty_id, locked_id, cloud_id)}
        zero_word_matches = {note["id"] for note in store.search_query("words:=0")}

    assert all("wordCount" not in note for note in default_rows.values())
    assert counted[empty_id]["wordCount"] == 0
    assert counted[empty_id]["charCount"] == 0
    assert shown[empty_id]["wordCount"] == 0
    for note_id in (locked_id, cloud_id):
        assert counted[note_id]["wordCount"] is None
        assert counted[note_id]["charCount"] is None
        assert shown[note_id]["wordCount"] is None
    assert zero_word_matches == {empty_id}


def test_last_viewed_normalizes_the_core_data_unset_sentinel(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-viewed")
    sentinel_id = builder.add_note(
        "Never viewed sentinel",
        folder,
        acct,
        last_viewed=LAST_VIEWED_UNSET + APPLE_EPOCH,
    )
    null_id = builder.add_note("Never viewed null", folder, acct)
    viewed_at = 1_700_000_050.25
    viewed_id = builder.add_note("Viewed", folder, acct, last_viewed=viewed_at)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        listed = {note["id"]: note for note in store.notes()}
        shown = {note_id: store.get_note(note_id) for note_id in (sentinel_id, null_id, viewed_id)}

    for note_id in (sentinel_id, null_id):
        assert listed[note_id]["lastViewed"] is None
        assert shown[note_id]["lastViewed"] is None
    assert ".250000" in listed[viewed_id]["lastViewed"]
    assert datetime.fromisoformat(listed[viewed_id]["lastViewed"]).timestamp() == pytest.approx(viewed_at)


def test_last_viewed_malformed_values_fail_closed(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-bad-viewed")
    malformed_id = builder.add_note("Malformed viewed date", folder, acct)
    infinite_id = builder.add_note("Infinite viewed date", folder, acct)
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZLASTVIEWEDMODIFICATIONDATE=? WHERE Z_PK=?",
        ("not-a-number", malformed_id),
    )
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZLASTVIEWEDMODIFICATIONDATE=? WHERE Z_PK=?",
        (float("inf"), infinite_id),
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        listed = {note["id"]: note for note in store.notes()}
        shown = {
            malformed_id: store.get_note(malformed_id),
            infinite_id: store.get_note(infinite_id),
        }

    for note_id in (malformed_id, infinite_id):
        assert listed[note_id]["lastViewed"] is None
        assert shown[note_id]["lastViewed"] is None


def test_attachment_tree_consumers_handle_deep_nesting_without_recursion(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-deep-tree")
    note_id = builder.add_note("Deep attachment tree", folder, acct)
    parent_id = None
    image_id = None
    for depth in range(1_200):
        if depth == 1_198:
            uti = "com.apple.paper"
        elif depth == 1_199:
            uti = "public.jpeg"
        else:
            uti = "com.apple.notes.gallery"
        parent_id = builder.add_attachment(
            note_id,
            uti=uti,
            filename="",
            identifier=f"deep-{depth}",
            parent_attachment_id=parent_id,
        )
        if depth == 1_199:
            image_id = parent_id
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        tree = store._note_attachments(note_id)

    assert has_attachment_kind(tree, "image") is True
    assert has_drawing(tree) is True
    assert select_first_image([], tree)["attachmentId"] == image_id


def test_attachment_tree_consumers_are_cycle_safe_and_bounded(monkeypatch):
    first = {"id": 1, "kind": "other", "children": []}
    second = {"id": 2, "kind": "drawing", "uti": "com.apple.paper", "children": [first]}
    first["children"].append(second)

    assert has_attachment_kind([first], "drawing") is True
    assert has_attachment_kind([first], "pdf") is False
    assert has_drawing([first]) is True
    assert select_first_image([], [first])["attachmentId"] == 2

    from notesctl import store as store_mod

    third = {"id": 3, "kind": "other", "children": []}
    second["kind"] = "other"
    second["uti"] = ""
    second["children"] = [third]
    monkeypatch.setattr(store_mod, "MAX_ATTACHMENT_TREE_NODES", 2)
    with pytest.raises(NotesStoreError, match="node limit"):
        has_attachment_kind([first], "pdf")
    with pytest.raises(NotesStoreError, match="node limit"):
        has_drawing([first])
    with pytest.raises(NotesStoreError, match="node limit"):
        select_first_image([], [first])


def test_note_attachment_nesting_promotes_parent_cycles_and_orphans(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-bad-tree")
    note_id = builder.add_note("Malformed attachment parents", folder, acct)
    first_id = builder.add_attachment(
        note_id,
        uti="com.apple.notes.gallery",
        identifier="cycle-a",
        filename="",
    )
    second_id = builder.add_attachment(
        note_id,
        uti="public.jpeg",
        identifier="cycle-b",
        filename="",
        parent_attachment_id=first_id,
    )
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZPARENTATTACHMENT=? WHERE Z_PK=?",
        (second_id, first_id),
    )
    orphan_id = builder.add_attachment(
        note_id,
        uti="com.adobe.pdf",
        identifier="orphan",
        filename="",
        parent_attachment_id=999_999,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        tree = store._note_attachments(note_id)
        assert [note["id"] for note in store.search_query("has:image AND has:pdf")] == [note_id]

    assert {item["id"] for item in tree} == {first_id, second_id, orphan_id}
    assert all("children" not in item for item in tree)
    assert has_attachment_kind(tree, "image") is True
    assert has_attachment_kind(tree, "pdf") is True


def test_search_query_attachment_facets_descend_into_container_children(tmp_path, monkeypatch):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-query-gallery")
    note_id = builder.add_note("Gallery children", folder, acct, body="Gallery")
    gallery_id = builder.add_attachment(
        note_id,
        uti="com.apple.notes.gallery",
        filename="",
        identifier="QUERY-GALLERY",
    )
    builder.add_attachment(
        note_id,
        uti="public.jpeg",
        filename="child.jpg",
        identifier="QUERY-IMAGE",
        parent_attachment_id=gallery_id,
    )
    builder.add_attachment(
        note_id,
        uti="com.apple.paper",
        filename="",
        identifier="QUERY-DRAWING",
        parent_attachment_id=gallery_id,
    )
    deleted_id = builder.add_attachment(note_id, uti="com.adobe.pdf", identifier="QUERY-DELETED")
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZMARKEDFORDELETION=1 WHERE Z_PK=?", (deleted_id,)
    )
    builder.commit()
    builder.close()

    def fail_asset_lookup(*_args, **_kwargs):
        raise AssertionError("attachment facets must not inspect asset files")

    monkeypatch.setattr("notesctl.store.preview_asset_paths", fail_asset_lookup)
    monkeypatch.setattr("notesctl.store.candidate_asset_paths", fail_asset_lookup)
    with NotesStore(db) as store:
        image_matches = store.search_query("has:image AND has:attachment")
        drawing_matches = store.search_query("has:drawing")
        assert store.search_query("has:pdf") == []
        monkeypatch.setattr("notesctl.store.MAX_ATTACHMENT_TREE_NODES", 2)
        with pytest.raises(NotesStoreError, match="node limit"):
            store.search_query("has:attachment")

    assert [note["title"] for note in image_matches] == ["Gallery children"]
    assert [note["title"] for note in drawing_matches] == ["Gallery children"]


def test_search_query_supports_attachment_kind_and_state_facets(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-query")
    photo_note = builder.add_note("Photo note", folder, acct, body="one two three")
    builder.add_attachment(photo_note, uti="public.jpeg", filename="a.jpg", identifier="Q-PHOTO")
    pdf_note = builder.add_note("Paper note", folder, acct, body="word " * 12, is_shared=1)
    builder.add_attachment(pdf_note, uti="com.adobe.pdf", filename="a.pdf", identifier="Q-PDF")
    open_body = gzip.compress(
        build_note_store_proto(
            "Done\nTodo",
            [
                build_attribute_run(5, style_type=103, checklist_done=True),
                build_attribute_run(4, style_type=103, checklist_done=False),
            ],
        )
    )
    builder.add_note("Open list", folder, acct, body=open_body, has_checklist=1)
    done_body = gzip.compress(
        build_note_store_proto("Done", [build_attribute_run(4, style_type=103, checklist_done=True)])
    )
    builder.add_note("Closed list", folder, acct, body=done_body, has_checklist=1, system_paper=1)
    builder.commit()
    builder.close()

    def titles(query: str) -> set[str]:
        with NotesStore(db) as store:
            return {note["title"] for note in store.search_query(query, limit=50)}

    assert titles("has:image") == {"Photo note"}
    assert titles("has:pdf") == {"Paper note"}
    assert titles("has:image OR has:pdf") == {"Photo note", "Paper note"}
    assert titles("shared") == {"Paper note"}
    assert titles("quicknote") == {"Closed list"}
    assert titles("checklist:open") == {"Open list"}
    assert titles("checklist:done") == {"Closed list"}
    assert titles("words:>5") == {"Paper note"}
    assert titles("words:<5") == {"Photo note", "Open list", "Closed list"}


def test_card_preview_reaches_the_html_export(tmp_path):
    from notesctl.html_export import HTMLAsset, render_note_html

    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-html")
    note_id = builder.add_note("Linked", folder, acct, body="Read this")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="HTML-CARD",
        url="https://example.com/story",
        file_size=0,
    )
    preview = builder.add_preview_asset("acct-html", "HTML-CARD")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        note = store.get_note(note_id)

    seen: list[HTMLAsset] = []

    def resolve(asset: HTMLAsset) -> str:
        seen.append(asset)
        return "linked.assets/Preview.png"

    rendered = render_note_html(
        note,
        embed_assets=False,
        asset_resolver=resolve,
    )
    assert '<div class="link-card-thumb">' in rendered
    assert 'src="linked.assets/Preview.png"' in rendered
    assert str(preview) not in rendered
    assert [asset.source_path for asset in seen] == [Path(preview)]
    # The live entry named after the attachment is an extensionless directory;
    # the path that reaches the exporter is the image inside it.
    entry = Path(preview).parent.parent
    assert not entry.suffix and entry.is_dir()
    assert Path(preview).name == "Preview.png"
    assert "data:image/png;base64," in render_note_html(note, embed_assets=True)


def test_preview_matching_accepts_extensionless_and_image_suffixes(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-suffix")
    note_id = builder.add_note("Card", folder, acct, body="Card")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="SUFFIX-CARD",
        url="https://example.com/suffix",
        file_size=0,
    )
    # The live shape: an extensionless directory holding the image.
    bare = builder.add_preview_asset("acct-suffix", "SUFFIX-CARD", size=(1024, 576))
    # A top-level sibling that is not an image must never be taken for a preview.
    junk = bare.parent.parent.with_name("SUFFIX-CARD-1-1024x576-0.plist")
    junk.write_bytes(b"<plist/>")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        card = next(att for att in store.attachments(note_id=note_id) if att["identifier"] == "SUFFIX-CARD")
        link = next(link for link in store.note_links(note_id) if link["kind"] == "card")

    assert card["previewPath"] == str(bare)
    assert str(junk) not in card["paths"]
    assert link["previewPath"] == str(bare)


def test_preview_prefers_the_largest_rendition(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-sizes")
    note_id = builder.add_note("Sizes", folder, acct, body="Sizes")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="SIZED",
        url="https://example.com/sized",
        file_size=0,
    )
    small = builder.add_preview_asset("acct-sizes", "SIZED", size=(200, 200), extension=".png")
    large = builder.add_preview_asset("acct-sizes", "SIZED", size=(1024, 576), index=2)
    tiny = builder.add_preview_asset("acct-sizes", "SIZED", size=(64, 64), index=3)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        card = next(att for att in store.attachments(note_id=note_id) if att["identifier"] == "SIZED")

    assert card["previewPath"] == str(large)
    assert set(card["paths"]) == {str(small), str(large), str(tiny)}
    assert card["assetPaths"] == []


def test_preview_asset_paths_orders_by_pixel_area_then_name(tmp_path):
    from notesctl.store import preview_asset_paths

    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-order-preview")
    note_id = builder.add_note("Ordered previews", folder, acct, body="x")
    builder.add_attachment(note_id, uti="public.url", filename="", identifier="P", url="https://e.example")
    medium = builder.add_preview_asset("acct-order-preview", "P", size=(300, 300))
    largest = builder.add_preview_asset("acct-order-preview", "P", size=(800, 600), index=2)
    unsized = builder.add_preview_asset("acct-order-preview", "P", size=None, extension=".png")
    builder.commit()
    builder.close()

    found = preview_asset_paths(db.parent, "acct-order-preview", "P")
    assert [str(path) for path in found] == [str(largest), str(medium), str(unsized)]
    # An identifier with no previews, and a bad account, both stay empty.
    assert preview_asset_paths(db.parent, "acct-order-preview", "MISSING") == []
    assert preview_asset_paths(db.parent, "../escape", "P") == []


def test_preview_asset_paths_fail_closed_on_unbounded_directories(tmp_path, monkeypatch):
    from notesctl import store as store_mod

    db, builder, _acct, _folder = _attachment_note_store(
        tmp_path, account="acct-preview-limit"
    )
    builder.commit()
    builder.close()
    preview_dir = db.parent / "Accounts" / "acct-preview-limit" / "Previews"
    preview_dir.mkdir(parents=True)
    for index in range(3):
        (preview_dir / f"P-{index}-200x200-0.png").write_bytes(b"preview")

    monkeypatch.setattr(store_mod, "MAX_PREVIEW_DIRECTORY_ENTRIES", 2)
    assert store_mod.preview_asset_paths(db.parent, "acct-preview-limit", "P") == []

    for path in preview_dir.iterdir():
        path.unlink()
    bundle = preview_dir / "P-0-200x200-0"
    bundle.mkdir()
    for index in range(3):
        child = bundle / f"{index}_child"
        child.mkdir()
        (child / "Preview.png").write_bytes(b"preview")
    monkeypatch.setattr(store_mod, "MAX_PREVIEW_DIRECTORY_ENTRIES", 10)
    monkeypatch.setattr(store_mod, "MAX_PREVIEW_BUNDLE_ENTRIES", 2)
    assert store_mod.preview_asset_paths(db.parent, "acct-preview-limit", "P") == []


# ── Attachment → account resolution ──────────────────────────────────────────


def _card_note_store(tmp_path, *, account_on_note, account_on_attachment, accounts=1):
    """A URL-card note whose account key sits where the caller asks."""
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-resolve")
    for extra in range(accounts - 1):
        builder.add_account(name=f"Other {extra}", identifier=f"acct-other-{extra}")
    folder = builder.add_folder("Notes", acct)
    note_id = builder.add_note("Card", folder, acct if account_on_note else None, body="Card")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier="RESOLVE-CARD",
        url="https://example.com/resolve",
        file_size=0,
        account_id=acct if account_on_attachment else None,
    )
    preview = builder.add_preview_asset("acct-resolve", "RESOLVE-CARD")
    builder.commit()
    builder.close()
    return db, note_id, preview


def test_attachment_account_resolves_from_the_attachments_own_column(tmp_path):
    # The live shape: ICAttachment keeps its account in ZACCOUNT1 while the
    # note's ZACCOUNT7 is empty. Naming one column per entity resolved NULL
    # here, so no asset root was computed and every path came back empty.
    db, note_id, preview = _card_note_store(
        tmp_path, account_on_note=False, account_on_attachment=True
    )
    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]
        link = next(link for link in store.note_links(note_id) if link["kind"] == "card")
    assert att["previewPath"] == str(preview)
    assert link["previewPath"] == str(preview)


def test_attachment_account_still_resolves_through_its_note(tmp_path):
    db, note_id, preview = _card_note_store(
        tmp_path, account_on_note=True, account_on_attachment=False
    )
    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]
    assert att["previewPath"] == str(preview)


def test_attachment_account_falls_back_to_the_only_account(tmp_path):
    db, note_id, preview = _card_note_store(
        tmp_path, account_on_note=False, account_on_attachment=False
    )
    with NotesStore(db) as store:
        assert store.sole_account_identifier() == "acct-resolve"
        att = store.attachments(note_id=note_id)[0]
    assert att["previewPath"] == str(preview)


def test_account_fallback_stays_silent_with_more_than_one_account(tmp_path):
    db, note_id, _ = _card_note_store(
        tmp_path, account_on_note=False, account_on_attachment=False, accounts=2
    )
    with NotesStore(db) as store:
        assert store.sole_account_identifier() is None
        att = store.attachments(note_id=note_id)[0]
    # Guessing between two accounts would be worse than reporting nothing.
    assert att["previewPath"] is None
    assert att["paths"] == []


def test_account_columns_are_every_key_and_never_the_sorting_name(basic_store_db):
    with NotesStore(basic_store_db) as store:
        columns = store._account_columns()
    assert "ZACCOUNT1" in columns
    assert "ZACCOUNT7" in columns
    assert "ZACCOUNT8" in columns
    assert "ZACCOUNTNAMEFORACCOUNTLISTSORTING" not in columns
    assert columns == sorted(columns, key=lambda column: int(column[len("ZACCOUNT"):] or 0))


def test_chip_only_subheading_decodes_without_any_text_to_quote(tmp_path):
    """A subheading's visible text can live entirely in an inline chip.

    The paragraph then holds only the U+FFFC attachment glyph, so its decoded
    text is empty. No literal can address it, and the helper's blank
    matcher refuses any paragraph carrying that glyph, on purpose. Style plus
    occurrence is the only handle such a paragraph has.
    """
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-chip")
    chip_id = "F1E2D3C4-B5A6-4789-9ABC-DEF012345678"
    chip_uti = "com.apple.notes.inlinetextattachment.link"
    text = f"Chapter\nIntro\n{ATTACHMENT_CHAR}\nAfter"
    runs = [
        build_attribute_run(8, style_type=0),
        build_attribute_run(6, style_type=2),
        build_attribute_run(1, style_type=2, attachment_id=chip_id, attachment_uti=chip_uti),
        build_attribute_run(1, style_type=2),
        build_attribute_run(5),
    ]
    note_id = builder.add_note("Chapter", folder, acct, body=gzip.compress(build_note_store_proto(text, runs)))
    builder.add_inline_token(
        note_id,
        uti=chip_uti,
        alt_text="Screenshots",
        token="applenotes://showNote?identifier=OTHER-NOTE",
        identifier=chip_id,
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        blocks = store.get_note(note_id)["blocks"]

    from notesctl import editing

    subheadings = [block for block in blocks if block["style"] == "subheading"]
    # The second subheading is the chip row. It reads as "Screenshots", the
    # way Notes shows it, but that text lives on the chip and not in the body:
    # the paragraph's only run is the attachment glyph.
    assert [block["text"] for block in subheadings] == ["Intro", "Screenshots"]
    assert [run.get("attachmentMarker") for run in subheadings[1]["runs"]] == [True]
    # And the glyph itself is not a literal a selector may quote, so no text
    # selector can ever address this paragraph.
    with pytest.raises(ValueError, match="U\\+FFFC attachment glyph"):
        editing.build_edit_payload(
            "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            old=ATTACHMENT_CHAR,
            new="Screenshots",
        )


def test_styled_anchor_addresses_the_chip_subheading_by_position():
    from notesctl import editing

    payload = editing.build_edit_payload(
        "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        insert_after_style="subheading",
        blocks_json='[{"type": "body", "text": "Shot list"}]',
        occurrence=2,
        expected_count=2,
    )
    assert payload["operations"][0]["selector"] == {
        "kind": "styled",
        "style": "subheading",
        "occurrence": 2,
    }


# ── Preview bundles ──────────────────────────────────────────────────────────


def _preview_card_store(tmp_path, account="acct-bundle", identifier="BUNDLE-CARD"):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier=account)
    folder = builder.add_folder("Notes", acct)
    note_id = builder.add_note("Card", folder, acct, body="Card")
    builder.add_attachment(
        note_id,
        uti="public.url",
        filename="",
        identifier=identifier,
        url="https://example.com/bundle",
        file_size=0,
        account_id=acct,
    )
    return db, builder, note_id


def test_preview_bundle_resolves_to_the_image_inside_it(tmp_path):
    # The live shape: Previews/<id>-1-1024x576-0/1_<uuid>/Preview.png, where
    # the entry named after the attachment is a directory, not a file.
    db, builder, note_id = _preview_card_store(tmp_path)
    inner = builder.add_preview_asset("acct-bundle", "BUNDLE-CARD")
    builder.commit()
    builder.close()

    entry = inner.parent.parent
    assert entry.is_dir() and not entry.is_file()

    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]
        link = next(link for link in store.note_links(note_id) if link["kind"] == "card")

    assert att["previewPath"] == str(inner)
    assert att["paths"] == [str(inner)]
    assert att["assetPaths"] == []
    assert link["previewPath"] == str(inner)
    # Never the directory.
    assert att["previewPath"] != str(entry)


def test_preview_bundle_without_preview_png_takes_the_first_image(tmp_path):
    db, builder, note_id = _preview_card_store(tmp_path, account="acct-alt", identifier="ALT-CARD")
    alternate = builder.add_preview_asset(
        "acct-alt", "ALT-CARD", filename="Thumbnail.jpg"
    )
    # A non-image sibling inside the bundle must be ignored.
    (alternate.parent / "metadata.plist").write_bytes(b"<plist/>")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]
    assert att["previewPath"] == str(alternate)


def test_largest_bundle_beats_a_smaller_flat_png(tmp_path):
    db, builder, note_id = _preview_card_store(tmp_path, account="acct-mixed", identifier="MIXED-CARD")
    small = builder.add_preview_asset(
        "acct-mixed", "MIXED-CARD", size=(200, 200), extension=".png", layout="flat"
    )
    large = builder.add_preview_asset("acct-mixed", "MIXED-CARD", size=(1024, 576), index=2)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]

    # Area comes from the top-level entry name; the path is the file inside it.
    assert att["previewPath"] == str(large)
    assert large.name == "Preview.png"
    assert set(att["paths"]) == {str(large), str(small)}


def test_preview_bundle_symlink_escaping_the_account_root_is_rejected(tmp_path):
    db, builder, note_id = _preview_card_store(tmp_path, account="acct-escape", identifier="ESCAPE-CARD")
    inner = builder.add_preview_asset("acct-escape", "ESCAPE-CARD")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not-yours")
    generation = inner.parent
    inner.unlink()
    (generation / "Preview.png").symlink_to(outside)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]

    assert att["previewPath"] is None
    assert att["paths"] == []


def test_preview_bundle_walk_stops_below_two_levels(tmp_path):
    db, builder, note_id = _preview_card_store(tmp_path, account="acct-deep", identifier="DEEP-CARD")
    inner = builder.add_preview_asset("acct-deep", "DEEP-CARD")
    buried = inner.parent / "nested" / "deeper" / "Preview.png"
    buried.parent.mkdir(parents=True)
    buried.write_bytes(b"too-deep")
    inner.unlink()
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        att = store.attachments(note_id=note_id)[0]

    # Only <entry>/<generation>/<file> is walked; anything deeper is not a
    # rendition Notes writes, and an unbounded walk is not worth the risk.
    assert att["previewPath"] is None


def test_folderless_rows_never_reach_any_listing(tmp_path):
    """A note with no folder is invisible in Notes.app, so it is invisible here.

    A live account carried 104 of these: ZISSYSTEMPAPER=1, no folder, no title,
    real note data. Every guard in the active-note predicate passed them by
    accident — a missing folder join leaves each folder column NULL and every
    COALESCE default benign.
    """
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-phantom")
    folder = builder.add_folder("Notes", acct)
    builder.add_note("Real Quick Note", folder, acct, body="Kept", system_paper=1)
    builder.add_note("Real Pinned", folder, acct, body="Kept too", pinned=1)
    builder.add_note("Real Note", folder, acct, body="Ordinary")
    # The phantom: system paper and pinned, real note data, no folder, no title.
    phantom = builder.add_note(
        "",
        None,
        acct,
        body="Artifact body",
        system_paper=1,
        pinned=1,
        identifier="note-phantom",
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        quick = {note["title"] for note in store.quick_notes()}
        pinned = {note["title"] for note in store.pinned()}
        listed = {note["title"] for note in store.notes(limit=100)}
        searched = {note["title"] for note in store.search("")}
        queried = {note["title"] for note in store.search_query("quicknote")}
        exact = store.find_notes_by_exact_title("Untitled")
        ids = {note["id"] for note in store.notes(limit=100)}

    assert quick == {"Real Quick Note"}
    assert pinned == {"Real Pinned"}
    assert "Untitled" not in listed
    assert "Untitled" not in searched
    assert queried == {"Real Quick Note"}
    assert exact == []
    assert phantom not in ids


# ── Note → account resolution ────────────────────────────────────────────────


def _note_store_with_account_on(tmp_path, column):
    """A locked note whose account key sits on ``column`` instead of ZACCOUNT7."""
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(name="Work iCloud", identifier="acct-locked")
    folder = builder.add_folder("Secrets", acct)
    builder.add_note(
        "Passport scan",
        folder,
        acct,
        password_protected=1,
        password_hint="the usual",
        account_column=column,
    )
    builder.add_note("Open note", folder, acct, body="readable", account_column=column)
    builder.commit()
    builder.close()
    return db


def test_locked_notes_resolve_their_account_from_any_column(tmp_path):
    """`locked` joined the account through ZACCOUNT7 by name, like the attachment
    queries did before f2ab7c5. Apple's per-entity numbering is not stable, so a
    named column resolves NULL on a schema that moved it and every locked note
    reports the default account name instead of its real one."""
    db = _note_store_with_account_on(tmp_path, "ZACCOUNT1")
    with NotesStore(db) as store:
        locked = store.locked_notes()

    assert len(locked) == 1
    assert locked[0]["title"] == "Passport scan"
    assert locked[0]["isLocked"] is True
    assert locked[0]["passwordHint"] == "the usual"
    assert locked[0]["account"] == "Work iCloud"
    assert locked[0]["accountId"] is not None


def test_every_note_listing_resolves_its_account_from_any_column(tmp_path):
    """The same named-column join sat on `notes`, `get_note`, and the account-wide
    link query, so the fix is the class rather than the one site that was found."""
    db = _note_store_with_account_on(tmp_path, "ZACCOUNT1")
    with NotesStore(db) as store:
        listed = next(note for note in store.notes(limit=10) if note["title"] == "Open note")
        shown = store.get_note(listed["id"])
        folder = store.folders()[0]

    assert listed["account"] == "Work iCloud"
    assert shown["account"] == "Work iCloud"
    # Folders carried the same guess on ZACCOUNT8.
    assert folder["account"] == "Work iCloud"


def test_note_account_still_resolves_from_the_usual_column(tmp_path):
    db = _note_store_with_account_on(tmp_path, "ZACCOUNT7")
    with NotesStore(db) as store:
        assert store.locked_notes()[0]["account"] == "Work iCloud"
        assert store.notes(limit=10)[0]["account"] == "Work iCloud"


def test_locked_notes_deliberately_report_trashed_and_folderless_rows(tmp_path):
    """Documented behavior, not an oversight: a locked note's existence is the
    answer, so `locked` reports one that every other listing hides."""
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct = builder.add_account(identifier="acct-locked-edge")
    folder = builder.add_folder("Notes", acct)
    trash = builder.add_folder("Recently Deleted", acct, folder_type=1)
    builder.add_note("Trashed secret", trash, acct, password_protected=1)
    builder.add_note("Homeless secret", None, acct, password_protected=1)
    builder.add_note("Filed secret", folder, acct, password_protected=1)
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        locked = {note["title"]: note for note in store.locked_notes()}
        listed = {note["title"] for note in store.notes(limit=100)}

    assert set(locked) == {"Trashed secret", "Homeless secret", "Filed secret"}
    # `folder` is how a caller tells them apart.
    assert locked["Trashed secret"]["folder"] == "Recently Deleted"
    assert locked["Homeless secret"]["folder"] is None
    # Every ordinary listing still hides both.
    assert listed == {"Filed secret"}


def test_folders_and_sharing_match_notes(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account = builder.add_account()
    notes = builder.add_folder("Notes", account)
    builder.add_folder("New Folder", account, identifier="placeholder", needs_initial_fetch=1)
    builder.add_folder("Hidden", account, folder_type=3, identifier="hidden")
    shared = builder.add_folder("Family", account, share_data=b"share")
    inside = builder.add_folder("Trips", account, parent_id=shared)
    builder.add_note("Mine", notes, account, body="mine")
    builder.add_note("Quick", notes, account, body="q", system_paper=1)
    builder.add_note("Not downloaded", notes, account, body="n", needs_initial_fetch=1)
    builder.add_note("Rome", inside, account, body="r")
    builder.close()

    with NotesStore(db) as store:
        folders = {folder["name"]: folder for folder in store.folders()}
        rows = {row["title"]: row for row in store.notes(limit=10)}
        assert {folder["identifier"] for folder in store.folders(include_deleted=True)} >= {"placeholder", "hidden"}

    assert set(folders) == {"Notes", "Family", "Trips"}
    assert folders["Notes"]["noteCount"] == 1  # Notes counts neither Quick Notes nor undownloaded notes
    assert folders["Trips"]["isShared"] and not folders["Notes"]["isShared"]
    assert rows["Rome"]["isShared"] and not rows["Mine"]["isShared"]


def test_locked_note_body_and_files_are_never_read(tmp_path):
    """Readable text under the locked flag still never leaves the store."""
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-vault")
    locked_id = builder.add_note(
        "Vault", folder, acct, body="secret phrase", password_protected=1
    )
    att_pk, _asset = builder.add_attachment_with_asset(
        locked_id, "acct-vault", identifier="att-vault", asset_bytes=b"secret file"
    )
    builder.conn.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZMERGEABLEDATA1 BLOB")
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZMERGEABLEDATA1=? WHERE Z_PK=?", (b"table", att_pk)
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        shown = store.get_note(locked_id)
        found = store.search_report("secret")["notes"]
        listed = store.notes(word_counts=True)
        attachments = store.attachments(note_id=locked_id)
        exported = store.export_attachment(att_pk, tmp_path / "out")
        mergeable = store.attachment_mergeable_data(att_pk)

    assert "secret" not in json.dumps([shown, listed])
    assert found == []
    assert attachments[0]["paths"] == [] and attachments[0]["assetPaths"] == []
    assert exported is None
    assert mergeable is None


def test_locked_note_gallery_child_is_never_read(tmp_path):
    """A gallery child has no note of its own; its parent's lock still applies (R12)."""
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-vault")
    locked_id = builder.add_note("Vault", folder, acct, body="secret", password_protected=1)
    gallery = builder.add_attachment(
        locked_id, identifier="vault-gallery", uti="com.apple.notes.gallery"
    )
    child, _asset = builder.add_attachment_with_asset(
        locked_id,
        "acct-vault",
        identifier="vault-child",
        asset_bytes=b"secret scan",
        parent_attachment_id=gallery,
    )
    builder.conn.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZMERGEABLEDATA1 BLOB")
    builder.conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZNOTE=NULL, ZMERGEABLEDATA1=? WHERE Z_PK=?",
        (b"scan data", child),
    )
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        [listed] = [
            att for att in store.attachments(include_children=True) if att["id"] == child
        ]
        assert listed["paths"] == []
        assert store.export_attachment(child, tmp_path / "out") is None
        assert store.attachment_mergeable_data(child) is None


def test_counts_are_unknown_when_a_non_empty_body_fails_to_decode(tmp_path):
    db, builder, acct, folder = _attachment_note_store(tmp_path, account="acct-broken")
    broken_id = builder.add_note("Broken", folder, acct, body=b"\x1f\x8bnot gzip")
    builder.commit()
    builder.close()

    with NotesStore(db) as store:
        listed = {note["id"]: note for note in store.notes(word_counts=True)}
        shown = store.get_note(broken_id)

    assert listed[broken_id]["charCount"] is None
    assert listed[broken_id]["wordCount"] is None
    assert shown["charCount"] is None

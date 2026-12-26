"""Regression tests for adversarial-review findings."""

import gzip
import json
import sqlite3
from pathlib import Path

import pytest

from notesctl import cli
from notesctl import notes_proto
from notesctl.colors import safe_display
from notesctl.notes_proto import MAX_DECODED_BYTES, _safe_gunzip, decode_note
from notesctl.output import emit_table
from notesctl.store import NotesStore, candidate_asset_paths
from tests.proto_builders import encode_table
from tests.fixtures import _fake_note_protobuf


def _add_note_with_body(store_path, pk, title, raw_body: bytes):
    conn = sqlite3.connect(store_path)
    conn.execute(
        "INSERT INTO ZICNOTEDATA (Z_PK, Z_ENT, ZNOTE, ZDATA) VALUES (?,?,?,?)",
        (pk, 12, pk, raw_body),
    )
    conn.execute(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, Z_ENT, ZFALLBACKTITLE, ZFOLDER, ZACCOUNT7, ZNOTEDATA, ZMARKEDFORDELETION) "
        "VALUES (?,?,?,?,?,?,?)",
        (pk, 12, title, 2, 1, pk, 0),
    )
    conn.commit()
    conn.close()


def test_huge_note_id_is_clean_error(basic_store, capsys):
    # OverflowError from an out-of-range bind must be a clean error + exit 1.
    rc = cli.main(["--json", "show", "99999999999999999999999"])
    assert rc == 1
    import json

    assert "message" in json.loads(capsys.readouterr().out)


def test_huge_limit_is_clean_error(basic_store, capsys):
    rc = cli.main(["--json", "notes", "--limit", "99999999999999999999"])
    assert rc == 1


def test_cyclic_folder_parent_does_not_recurse(basic_store):
    conn = sqlite3.connect(basic_store)
    conn.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZPARENT=Z_PK WHERE Z_ENT=15 AND ZTITLE2='Projects'")
    conn.commit()
    conn.close()
    with NotesStore() as store:
        folders = store.folders()  # must not raise RecursionError
        projects = next(f for f in folders if f["name"] == "Projects")
        assert projects["path"] == "Projects"


def test_folder_parent_loop_stays_in_the_tree(basic_store):
    # Projects -> Sub -> Projects: no root reaches the loop, so both folders
    # used to vanish from folders --tree while the flat list still had them.
    conn = sqlite3.connect(basic_store)
    conn.execute(
        "UPDATE ZICCLOUDSYNCINGOBJECT SET ZPARENT="
        "(SELECT Z_PK FROM ZICCLOUDSYNCINGOBJECT WHERE Z_ENT=15 AND ZTITLE2='Sub') "
        "WHERE Z_ENT=15 AND ZTITLE2='Projects'"
    )
    conn.commit()
    conn.close()
    with NotesStore() as store:
        roots = [node["name"] for node in store.folder_tree()]
    assert {"Projects", "Sub"} <= set(roots)


def _add_table_attachment(store_path, note_pk, rows):
    conn = sqlite3.connect(store_path)
    conn.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZMERGEABLEDATA1 BLOB")
    conn.execute(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, Z_ENT, ZNOTE, ZIDENTIFIER, ZTYPEUTI, ZMERGEABLEDATA1, ZMARKEDFORDELETION) "
        "VALUES (?,?,?,?,?,?,?)",
        (note_pk + 1, 5, note_pk, "TABLE-EVIL", "com.apple.notes.table", encode_table(rows), 0),
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    ("argv", "visible"),
    [
        (["show", "900"], "EVIL"),
        (["show", "--markdown", "900"], "EVIL"),
        (["table", "900"], "cell"),
        (["export", "--note", "900", "--template", "standard-markdown"], "EVIL"),
        (["export", "--note", "900", "--export-format", "html"], "EVIL"),
    ],
    ids=["show", "show-markdown", "table", "template-export", "html-export"],
)
def test_show_strips_terminal_escapes(basic_store, capsys, argv, visible):
    payload = gzip.compress(_fake_note_protobuf("EVIL\x1b]0;pwn\x07X"))
    _add_note_with_body(basic_store, 900, "Evil", payload)
    _add_table_attachment(basic_store, 900, [["\x1b]0;pwn\x07cell", "ok"], ["row", "\x1b[2Jend"]])
    assert cli.main(["--no-color", *argv]) == 0
    out = capsys.readouterr().out
    assert visible in out
    assert "\x1b" not in out
    assert "\x07" not in out


def test_table_cells_cannot_forge_or_reorder_rows(capsys):
    emit_table(
        [{"id": 1, "title": "a\rb\u202ec"}, {"id": 2, "title": "x\n9  forged\ty\u200b\u2066z"}],
        [("id", "ID"), ("title", "Title")],
    )
    lines = capsys.readouterr().out.splitlines()
    out = "\n".join(lines)
    assert len(lines) == 4  # header, rule, and exactly one line per row
    assert "a b" in lines[2] and "c" in lines[2]
    for control in ("\r", "\t", "\u202e", "\u200b", "\u2066"):
        assert control not in out
    # Multi-line note text elsewhere keeps its line breaks.
    assert safe_display("one\ntwo\r\n") == "one\ntwo\r\n"


def test_export_attachment_no_path_traversal(basic_store, tmp_path, monkeypatch):
    # Attachment whose filename tries to escape dest_dir must be confined.
    store_dir = tmp_path / "storedir"
    (store_dir / "Accounts" / "acct-1" / "Media").mkdir(parents=True)
    asset = store_dir / "Accounts" / "acct-1" / "Media" / "att-evil"
    asset.write_bytes(b"data")

    conn = sqlite3.connect(basic_store)
    conn.execute(
        "INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, Z_ENT, ZNOTE, ZIDENTIFIER, ZFILENAME, ZTYPEUTI, ZMARKEDFORDELETION) "
        "VALUES (950, 5, 7, 'att-evil', '../../../../tmp/PWNED', 'public.data', 0)",
    )
    conn.commit()
    conn.close()

    # Point the store dir so candidate_asset_paths finds the asset.
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(store_dir / "NoteStore.sqlite"))
    # Rebuild a store db at the new location by copying the fixture db.
    import shutil

    shutil.copy(basic_store, store_dir / "NoteStore.sqlite")

    out_dir = tmp_path / "out"
    with NotesStore() as store:
        written = store.export_attachment("att-evil", out_dir)
    assert written is not None
    # Written file must live inside out_dir, not outside via traversal.
    exported = Path(written).resolve()
    assert exported.is_relative_to(out_dir.resolve())
    assert exported.read_bytes() == b"data"
    assert (tmp_path / "PWNED").exists() is False


def test_candidate_asset_paths_keeps_legitimate_assets(tmp_path):
    store_dir = tmp_path / "store"
    account_dir = store_dir / "Accounts" / "acct-1"
    media_asset = account_dir / "Media" / "media-1" / "1_UUID" / "photo.jpg"
    preview_asset = account_dir / "Previews" / "att-1-preview.png"
    media_asset.parent.mkdir(parents=True)
    preview_asset.parent.mkdir(parents=True)
    media_asset.write_bytes(b"image")
    preview_asset.write_bytes(b"preview")

    paths = candidate_asset_paths(
        store_dir,
        "acct-1",
        "att-1",
        media_identifier="media-1",
        filename="photo.jpg",
        generation="1_UUID",
        media_filename="photo.jpg",
        media_generation="1_UUID",
    )

    assert media_asset.resolve() in paths
    assert preview_asset.resolve() in paths
    assert all(path.is_relative_to(account_dir.resolve()) for path in paths)


def test_candidate_asset_paths_rejects_traversal_and_absolute_components(tmp_path):
    store_dir = tmp_path / "store"
    account_dir = store_dir / "Accounts" / "acct-1"
    account_dir.mkdir(parents=True)
    absolute = str((tmp_path / "outside" / "secret.txt").resolve())

    assert candidate_asset_paths(store_dir, "../outside", "att-1") == []
    assert candidate_asset_paths(store_dir, "..", "att-1") == []
    assert candidate_asset_paths(store_dir, absolute, "att-1") == []
    assert candidate_asset_paths(store_dir, "acct-1", "../outside") == []
    assert candidate_asset_paths(store_dir, "acct-1", "..") == []
    assert candidate_asset_paths(store_dir, "acct-1", absolute) == []

    cases = [
        candidate_asset_paths(
            store_dir,
            "acct-1",
            None,
            media_identifier="../outside",
            media_filename="secret.txt",
        ),
        candidate_asset_paths(
            store_dir,
            "acct-1",
            None,
            media_identifier="..",
            media_filename="secret.txt",
        ),
        candidate_asset_paths(
            store_dir,
            "acct-1",
            None,
            media_identifier=absolute,
            media_filename="secret.txt",
        ),
        candidate_asset_paths(store_dir, "acct-1", "att-1", filename="../../secret.txt"),
        candidate_asset_paths(store_dir, "acct-1", "att-1", filename=".."),
        candidate_asset_paths(store_dir, "acct-1", "att-1", filename=absolute),
        candidate_asset_paths(store_dir, "acct-1", "att-1", generation="../outside"),
        candidate_asset_paths(
            store_dir,
            "acct-1",
            "att-1",
            media_identifier="media-1",
            media_filename="../../secret.txt",
            media_generation="../outside",
        ),
        candidate_asset_paths(
            store_dir,
            "acct-1",
            "att-1",
            media_identifier="media-1",
            media_filename=absolute,
        ),
    ]

    for paths in cases:
        assert all(path.is_relative_to(account_dir.resolve()) for path in paths)
        assert Path(absolute) not in paths


def test_candidate_asset_paths_does_not_expand_identifier_globs(tmp_path):
    store_dir = tmp_path / "store"
    preview = store_dir / "Accounts" / "acct-1" / "Previews" / "unrelated.png"
    preview.parent.mkdir(parents=True)
    preview.write_bytes(b"preview")

    paths = candidate_asset_paths(store_dir, "acct-1", "*")

    assert preview.resolve() not in paths


def test_candidate_asset_paths_rejects_symlink_escapes(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")

    accounts_link_store = tmp_path / "accounts-link-store"
    accounts_link_store.mkdir()
    (accounts_link_store / "Accounts").symlink_to(outside, target_is_directory=True)
    assert candidate_asset_paths(accounts_link_store, "acct-1", "att-1") == []

    account_link_store = tmp_path / "account-link-store"
    accounts_dir = account_link_store / "Accounts"
    accounts_dir.mkdir(parents=True)
    (accounts_dir / "acct-1").symlink_to(outside, target_is_directory=True)
    assert candidate_asset_paths(account_link_store, "acct-1", "att-1") == []

    store_dir = tmp_path / "nested-link-store"
    account_dir = store_dir / "Accounts" / "acct-1"
    media_dir = account_dir / "Media"
    media_dir.mkdir(parents=True)
    (media_dir / "media-1").symlink_to(outside, target_is_directory=True)
    direct_link = media_dir / "direct-link"
    direct_link.symlink_to(outside / "secret.txt")

    media_paths = candidate_asset_paths(
        store_dir,
        "acct-1",
        None,
        media_identifier="media-1",
        media_filename="secret.txt",
    )
    direct_paths = candidate_asset_paths(store_dir, "acct-1", "direct-link")

    assert outside.resolve() not in media_paths
    assert (outside / "secret.txt").resolve() not in media_paths
    assert (outside / "secret.txt").resolve() not in direct_paths
    assert all(path.is_relative_to(account_dir.resolve()) for path in media_paths + direct_paths)


def test_search_limit_zero_returns_empty(basic_store):
    with NotesStore() as store:
        assert store.search("milk", limit=0) == []


def test_safe_gunzip_rejects_zip_bomb():
    bomb = gzip.compress(b"\x00" * (MAX_DECODED_BYTES + 10))
    with pytest.raises(ValueError):
        _safe_gunzip(bomb)


def test_safe_gunzip_caps_raw_and_incomplete_payloads(monkeypatch):
    monkeypatch.setattr(notes_proto, "MAX_DECODED_BYTES", 16)

    with pytest.raises(ValueError, match="maximum decoded size"):
        _safe_gunzip(b"x" * 17)
    with pytest.raises(ValueError, match="complete gzip stream"):
        _safe_gunzip(gzip.compress(b"small")[:-2])


def test_parse_fields_caps_object_amplification(monkeypatch):
    monkeypatch.setattr(notes_proto, "MAX_PROTO_FIELD_VALUES", 2)

    with pytest.raises(ValueError, match="too many field values"):
        notes_proto.parse_fields(b"\x08\x01" * 3)


def test_decode_note_survives_zip_bomb():
    bomb = gzip.compress(b"\x00" * (MAX_DECODED_BYTES + 10))
    # decode_note swallows the ValueError and returns an empty note, never OOMs.
    note = decode_note(bomb)
    assert note.plain_text == ""


def test_decode_note_survives_malformed_bytes():
    for junk in [b"\x1f\x8b\x08bad", b"\xff\xff\xff", b"\x12\xff", bytes(range(32))]:
        note = decode_note(junk)
        assert isinstance(note.plain_text, str)


def test_out_of_range_timestamp_is_clean(basic_store):
    conn = sqlite3.connect(basic_store)
    conn.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZMODIFICATIONDATE1=1e19 WHERE Z_ENT=12")
    conn.commit()
    conn.close()
    with NotesStore() as store:
        notes = store.notes()  # must not raise OverflowError
        assert all(n["modified"] is None for n in notes)


def test_export_html_bad_output_path_clean_error(basic_store, capsys):
    from notesctl.cli import main

    rc = main(["--json", "export", "--export-format", "html", "--output", "/nonexistent-dir-xyz/out.html"])
    assert rc == 1
    assert "message" in json.loads(capsys.readouterr().out)


def test_import_markdown_missing_input_clean_error(basic_store, capsys, monkeypatch):
    from notesctl.cli import main

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = main(["--json", "import-markdown", "--title", "X"])
    assert rc == 1
    assert "message" in json.loads(capsys.readouterr().out)


def test_smart_query_malformed_section_no_crash(basic_store):
    with NotesStore() as store:
        decoded = store.decode_smart_query({"type": {"and": [{"deleted": False}, {"and": [{"attachmentSection": {"x": 1}}]}]}})
        assert "filters" in decoded  # did not raise


def test_smart_query_deep_nesting_no_recursion():
    from tests.fixtures import build_basic_store
    import tempfile
    from pathlib import Path

    path = build_basic_store(Path(tempfile.mkdtemp()) / "NoteStore.sqlite")
    import os

    os.environ["NOTESCTL_STORE_PATH"] = str(path)
    nested: dict = {"and": [{"attachment": True}]}
    for _ in range(5000):
        nested = {"and": [nested]}
    with NotesStore() as store:
        decoded = store.decode_smart_query({"type": {"and": [{"deleted": False}, nested]}})
        assert "filters" in decoded  # did not RecursionError


def test_html_export_blocks_javascript_url():
    from notesctl import html_export

    note = {
        "title": "T",
        "blocks": [{"type": "body", "runs": [{"text": "click", "link": "javascript:alert(1)"}]}],
        "links": [{"url": "javascript:evil()", "title": "bad", "kind": "card"}],
        "attachments": [],
    }
    html = html_export.render_note_html(note)
    assert "javascript:" not in html


def test_html_export_allows_https():
    from notesctl import html_export

    note = {
        "title": "T",
        "blocks": [{"type": "body", "runs": [{"text": "ok", "link": "https://example.com"}]}],
        "attachments": [],
    }
    html = html_export.render_note_html(note)
    assert 'href="https://example.com"' in html


def test_deep_folder_chain_no_recursion_error(tmp_path, monkeypatch):
    from tests.fixtures import StoreBuilder

    path = tmp_path / "NoteStore.sqlite"
    b = StoreBuilder(path)
    acct = b.add_account()
    parent = None
    for i in range(3000):
        parent = b.add_folder(f"F{i}", acct, parent_id=parent)
    b.commit()
    b.close()
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(path))
    with NotesStore() as store:
        folders = store.folders()  # must not raise RecursionError
        tree = store.folder_tree()
    assert len(folders) == 3000
    assert tree  # renders without blowing the stack
    # emit_folder_tree must also be iterative
    from notesctl.cli import emit_folder_tree

    emit_folder_tree(tree)

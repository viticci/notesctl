"""Tests for com.apple.paper bundle path resolution and raster SVG fallback."""

from __future__ import annotations

import base64
import json
import sqlite3
import struct
import zlib
from pathlib import Path

import pytest

from notesctl import paper
from notesctl.store import NotesStore
from tests.fixtures import StoreBuilder


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _png_bytes(width: int = 4, height: int = 6) -> bytes:
    """Return a minimal valid RGBA PNG."""
    raw = b"".join(
        b"\x00" + (b"\x00\x00\x00\xff" * width) for _ in range(height)
    )
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def _png_file(path: Path, width: int = 4, height: int = 6) -> None:
    path.write_bytes(_png_bytes(width, height))


def test_paper_bundle_path():
    store_dir = Path("/tmp/store")
    path = paper.paper_bundle_path(store_dir, "ACCT", "ATT")
    assert path == store_dir.resolve() / "Accounts/ACCT/Paper/Bundles/ATT.bundle"


@pytest.mark.parametrize("component", ["..", "../outside", "/tmp/outside", "bad/name", "bad\x00name"])
def test_paper_paths_reject_unsafe_store_components(tmp_path, component):
    store_dir = tmp_path / "group"

    assert paper.paper_bundle_path(store_dir, component, "ATT") is None
    assert paper.paper_bundle_path(store_dir, "ACCT", component) is None
    assert paper.resolve_fallback_image(store_dir, component, "ATT") is None
    assert paper.resolve_fallback_image(store_dir, "ACCT", component) is None


def test_paper_paths_reject_account_and_fallback_symlink_escapes(tmp_path):
    store_dir = tmp_path / "group"
    accounts = store_dir / "Accounts"
    outside = tmp_path / "outside"
    outside.mkdir()
    accounts.mkdir(parents=True)
    (accounts / "ACCT").symlink_to(outside, target_is_directory=True)

    assert paper.paper_bundle_path(store_dir, "ACCT", "ATT") is None
    assert paper.resolve_fallback_image(store_dir, "ACCT", "ATT") is None

    (accounts / "ACCT").unlink()
    account = accounts / "ACCT"
    account.mkdir()
    fallback_root = account / "FallbackImages"
    fallback_root.mkdir()
    (fallback_root / "ATT").symlink_to(outside, target_is_directory=True)

    assert paper.resolve_fallback_image(store_dir, "ACCT", "ATT") is None


def test_resolve_fallback_image_globs_generation_dir(tmp_path):
    store_dir = tmp_path / "group"
    att = "33333333-3333-4333-8333-333333333333"
    gen = store_dir / "Accounts" / "ACCT" / "FallbackImages" / att / "3_UUID"
    gen.mkdir(parents=True)
    png = gen / "FallbackImage.png"
    _png_file(png, 1536, 1862)

    found = paper.resolve_fallback_image(store_dir, "ACCT", att)
    assert found == png
    assert paper.png_dimensions(found) == (1536, 1862)


@pytest.mark.parametrize("directory", ["ordinary", "Notes #1?archive"])
def test_read_bundle_sqlite_meta_counts_crdt_rows(tmp_path, directory):
    tmp_path = tmp_path / directory
    tmp_path.mkdir()
    bundle = tmp_path / "ATT.bundle"
    db_dir = bundle / "Database"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "data.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE Reference (Id BLOB PRIMARY KEY, Data BLOB)")
    conn.execute("INSERT INTO Reference VALUES (?, ?)", (b"id1", b"crdt\x00\x01"))
    conn.execute("INSERT INTO Reference VALUES (?, ?)", (b"id2", b"other"))
    conn.commit()
    conn.close()

    meta = paper.read_bundle_sqlite_meta(bundle)
    assert meta["databaseExists"] is True
    assert meta["referenceCount"] == 2
    assert meta["crdtReferenceCount"] == 1
    assert meta["largestReferenceBytes"] == len(b"crdt\x00\x01")


def test_read_bundle_sqlite_meta_accepts_live_sized_reference_inventory(tmp_path):
    bundle = tmp_path / "ATT.bundle"
    db_dir = bundle / "Database"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "data.sqlite3"
    live_reference_count = 13_091
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE Reference (Id BLOB PRIMARY KEY, Data BLOB)")
    conn.executemany(
        "INSERT INTO Reference VALUES (?, ?)",
        (
            (index.to_bytes(4, "big"), b"crdt")
            for index in range(live_reference_count)
        ),
    )
    conn.commit()
    conn.close()

    meta = paper.read_bundle_sqlite_meta(bundle)

    assert paper.MAX_BUNDLE_REFERENCE_ROWS > live_reference_count
    assert meta["referenceCount"] == live_reference_count
    assert meta["crdtReferenceCount"] == live_reference_count


def test_read_bundle_sqlite_meta_accepts_exact_reference_cap_and_rejects_cap_plus_one(
    tmp_path,
):
    bundle = tmp_path / "ATT.bundle"
    db_dir = bundle / "Database"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "data.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE Reference (Id BLOB PRIMARY KEY, Data BLOB)")
    conn.executemany(
        "INSERT INTO Reference VALUES (?, ?)",
        (
            (index.to_bytes(4, "big"), b"crdt")
            for index in range(paper.MAX_BUNDLE_REFERENCE_ROWS + 1)
        ),
    )
    conn.commit()
    conn.close()

    with pytest.raises(paper.PaperError, match="reference limit"):
        paper.read_bundle_sqlite_meta(bundle)

    conn = sqlite3.connect(db_path)
    conn.execute(
        "DELETE FROM Reference WHERE Id = ?",
        (paper.MAX_BUNDLE_REFERENCE_ROWS.to_bytes(4, "big"),),
    )
    conn.commit()
    conn.close()

    meta = paper.read_bundle_sqlite_meta(bundle)
    assert paper.MAX_BUNDLE_REFERENCE_ROWS == 4 * 4_096 + 3
    assert meta["referenceCount"] == paper.MAX_BUNDLE_REFERENCE_ROWS


def test_read_bundle_sqlite_meta_accepts_exact_asset_cap_and_rejects_cap_plus_one(
    tmp_path,
):
    bundle = tmp_path / "ATT.bundle"
    db_dir = bundle / "Database"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "data.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE Assets (Id INTEGER PRIMARY KEY)")
    conn.executemany(
        "INSERT INTO Assets VALUES (?)",
        ((index,) for index in range(paper.MAX_BUNDLE_ASSET_ROWS + 1)),
    )
    conn.commit()
    conn.close()

    with pytest.raises(paper.PaperError, match="asset limit"):
        paper.read_bundle_sqlite_meta(bundle)

    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM Assets WHERE Id = ?", (paper.MAX_BUNDLE_ASSET_ROWS,))
    conn.commit()
    conn.close()

    meta = paper.read_bundle_sqlite_meta(bundle)
    assert paper.MAX_BUNDLE_ASSET_ROWS == 10_000
    assert meta["assetCount"] == paper.MAX_BUNDLE_ASSET_ROWS


@pytest.mark.parametrize(
    ("strokes", "expected_decode"),
    [
        ([{"points": [{"x": 1, "y": 2}]}], "strokes-only"),
        ([], "raster-fallback"),
    ],
)
def test_tahoe_skips_golden_gate_decoder_and_reaches_legacy_paths(
    tmp_path, monkeypatch, strokes, expected_decode
):
    bundle = tmp_path / "ATT.bundle"
    bundle.mkdir()
    legacy_calls = []
    monkeypatch.setattr(paper, "_runtime_macos_major", lambda: 26)
    monkeypatch.setattr(
        paper,
        "paperkit_decode_path",
        lambda: tmp_path / "notesctl-paperkit-decode",
    )
    monkeypatch.setattr(
        paper,
        "_run_paperkit_decode",
        lambda *_args, **_kwargs: pytest.fail(
            "Tahoe dispatched the Golden Gate PaperKit decoder"
        ),
    )
    monkeypatch.setattr(paper, "legacy_helper_path", lambda: tmp_path / "notesctl-paper")

    def run_legacy(*_args, **_kwargs):
        legacy_calls.append(True)
        return (
            json.dumps(
                {
                    "strokeCount": len(strokes),
                    "strokes": strokes,
                    "vectorDecode": "working" if strokes else "raster-fallback",
                }
            ).encode("utf-8"),
            "",
        )

    monkeypatch.setattr(paper, "_run_legacy_paper_helper", run_legacy)

    recovered = paper.try_vector_decode(bundle, "ATT")

    assert legacy_calls == [True]
    assert recovered is not None
    assert recovered["strokeCount"] == len(strokes)
    assert recovered["vectorDecode"] == expected_decode
    assert recovered["decodePath"] == "legacy-pkdrawing-reference"
    assert recovered["bestEffort"] is True


def test_paperkit_decode_gate_matches_feature_matrix_minimum():
    from notesctl.private import GOLDEN_GATE_MAJOR_VERSION

    assert paper.PAPERKIT_MINIMUM_MACOS_MAJOR == GOLDEN_GATE_MAJOR_VERSION


def test_golden_gate_uses_full_decoder_without_legacy_best_effort_marker(
    tmp_path, monkeypatch
):
    bundle = tmp_path / "ATT.bundle"
    bundle.mkdir()
    calls = []
    monkeypatch.setattr(paper, "_runtime_macos_major", lambda: 27)
    monkeypatch.setattr(
        paper,
        "paperkit_decode_path",
        lambda: tmp_path / "notesctl-paperkit-decode",
    )

    def run_full(*_args, **_kwargs):
        calls.append(True)
        return {
            "status": "ok",
            "decodePath": "Coherence.CRDataStoreBundle.readPaper + PaperMarkup(model:)",
            "vectorDecode": "strokes-only",
            "elements": [{"type": "stroke", "points": []}],
            "strokeCount": 1,
            "shapeCount": 0,
            "elementCount": 1,
        }

    monkeypatch.setattr(paper, "_run_paperkit_decode", run_full)
    monkeypatch.setattr(
        paper,
        "_run_legacy_paper_helper",
        lambda *_args, **_kwargs: pytest.fail(
            "Golden Gate full decode fell through to the legacy helper"
        ),
    )

    recovered = paper.try_vector_decode(bundle, "ATT")

    assert calls == [True]
    assert recovered is not None
    assert recovered["strokeCount"] == 1
    assert recovered["decodePath"].startswith("Coherence.CRDataStoreBundle")
    assert "bestEffort" not in recovered


def test_paperkit_decoder_launch_error_is_optional(tmp_path, monkeypatch):
    bundle = tmp_path / "ATT.bundle"
    bundle.mkdir()
    helper = tmp_path / "notesctl-paperkit-decode"
    helper.touch()
    monkeypatch.setattr(paper, "paperkit_decode_path", lambda: helper)

    def launch_error(*_args, **_kwargs):
        raise OSError("macOS cannot launch this optional decoder")

    monkeypatch.setattr(paper, "run_bundled_native", launch_error)

    assert paper._run_paperkit_decode(bundle, "ATT") is None


def test_legacy_pkdrawing_recovery_normalizes_old_helper_status(
    tmp_path, monkeypatch
):
    bundle = tmp_path / "ATT.bundle"
    bundle.mkdir()
    monkeypatch.setattr(paper, "legacy_helper_path", lambda: tmp_path / "notesctl-paper")
    monkeypatch.setattr(
        paper,
        "_run_legacy_paper_helper",
        lambda *_args, **_kwargs: (
            json.dumps(
                {
                    "strokeCount": 1,
                    "strokes": [{"points": [{"x": 1, "y": 2}]}],
                    "vectorDecode": "working",
                }
            ).encode("utf-8"),
            "",
        ),
    )

    recovered = paper.try_vector_decode(bundle)

    assert recovered is not None
    assert recovered["strokeCount"] == 1
    assert recovered["vectorDecode"] == "strokes-only"
    assert recovered["decodePath"] == "legacy-pkdrawing-reference"
    assert recovered["bestEffort"] is True


def test_paper_attachment_receipt_preserves_legacy_recovery_contract(
    tmp_path, monkeypatch
):
    store_dir = tmp_path / "group"
    store_path = store_dir / "NoteStore.sqlite"
    store_path.parent.mkdir()
    store_path.write_bytes(b"")
    bundle = paper.paper_bundle_path(store_dir, "ACCT", "ATT")
    assert bundle is not None
    database = bundle / "Database/data.sqlite3"
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE Reference (Id BLOB PRIMARY KEY, Data BLOB)")
    connection.commit()
    connection.close()
    monkeypatch.setattr(
        paper,
        "try_vector_decode",
        lambda *_args, **_kwargs: {
            "strokeCount": 1,
            "strokes": [{"points": [{"x": 1, "y": 2}]}],
            "vectorDecode": "strokes-only",
            "decodePath": "legacy-pkdrawing-reference",
            "bestEffort": True,
        },
    )

    class Store:
        path = store_path

        def accounts(self):
            return [{"id": 1, "identifier": "ACCT"}]

    decoded = paper.decode_paper_attachment(
        Store(),
        {"id": 1, "identifier": "ATT", "accountId": 1, "uti": paper.PAPER_UTI},
    )

    assert decoded["vectorDecode"] == "strokes-only"
    assert decoded["decodePath"] == "legacy-pkdrawing-reference"
    assert decoded["bestEffort"] is True


def test_an_undecodable_bundle_is_not_reported_as_missing(tmp_path, monkeypatch):
    store_dir = tmp_path / "group"
    database = paper.paper_bundle_path(store_dir, "ACCT", "ATT") / "Database/data.sqlite3"
    database.parent.mkdir(parents=True)
    sqlite3.connect(database).close()
    monkeypatch.setattr(paper, "try_vector_decode", lambda *_args, **_kwargs: None)

    class Store:
        path = store_dir / "NoteStore.sqlite"

        def accounts(self):
            return [{"id": 1, "identifier": "ACCT"}]

    with pytest.raises(paper.PaperError, match="could not decode the drawing in its paper bundle"):
        paper.decode_paper_attachment(Store(), {"id": 1, "identifier": "ATT", "accountId": 1, "uti": paper.PAPER_UTI})


def test_note_papers_are_decoded_in_body_order(monkeypatch):
    def marker(identifier):
        run = {
            "text": "[attachment]",
            "attachmentMarker": True,
            "attachmentIdentifier": identifier,
            "attachmentUti": paper.PAPER_UTI,
        }
        return {"style": "body", "text": "\N{OBJECT REPLACEMENT CHARACTER}", "runs": [run]}

    class Store:
        def get_note(self, _note_id):
            return {
                "id": 1,
                "identifier": "NOTE",
                "accountId": 1,
                "blocks": [marker("TOP"), marker("BOTTOM")],
                # NotesStore lists attachment relationships newest first.
                "attachments": [
                    {"id": 30, "identifier": "NO-GLYPH", "uti": paper.PAPER_UTI},
                    {"id": 20, "identifier": "BOTTOM", "uti": paper.PAPER_UTI},
                    {"id": 10, "identifier": "TOP", "uti": paper.PAPER_UTI},
                ],
            }

        def accounts(self):
            return [{"id": 1, "identifier": "ACCT"}]

    monkeypatch.setattr(
        paper,
        "decode_paper_attachment",
        lambda _store, attachment, **_kwargs: {"attachmentIdentifier": attachment["identifier"]},
    )

    drawings = paper.decode_note_papers(Store(), 1)["drawings"]

    assert [drawing["attachmentIdentifier"] for drawing in drawings] == ["TOP", "BOTTOM", "NO-GLYPH"]


def test_paper_bundle_database_symlink_never_opens_or_reaches_native_helper(
    tmp_path, monkeypatch
):
    store_dir = tmp_path / "group"
    bundle = store_dir / "Accounts/ACCT/Paper/Bundles/ATT.bundle"
    database_dir = bundle / "Database"
    database_dir.mkdir(parents=True)
    sentinel = tmp_path / "caller-sentinel.sqlite3"
    sentinel.write_bytes(b"caller-owned-not-sqlite")
    (database_dir / "data.sqlite3").symlink_to(sentinel)
    fallback = store_dir / "Accounts/ACCT/FallbackImages/ATT/1/FallbackImage.png"
    fallback.parent.mkdir(parents=True)
    _png_file(fallback)
    dispatched = []
    monkeypatch.setattr(
        paper,
        "try_vector_decode",
        lambda *args, **kwargs: dispatched.append((args, kwargs)),
    )

    class Store:
        path = store_dir / "NoteStore.sqlite"

        def accounts(self):
            return [{"id": 1, "identifier": "ACCT"}]

    meta = paper.read_bundle_sqlite_meta(bundle)
    assert meta["databaseExists"] is False
    assert meta["databasePath"] is None
    decoded = paper.decode_paper_attachment(
        Store(),
        {"id": 1, "identifier": "ATT", "accountId": 1, "uti": paper.PAPER_UTI},
    )
    assert decoded["fallbackImagePath"] == str(fallback)
    assert dispatched == []


def test_read_bundle_sqlite_meta_caps_reference_and_asset_rows(tmp_path, monkeypatch):
    bundle = tmp_path / "ATT.bundle"
    db_dir = bundle / "Database"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "data.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE Reference (Id BLOB PRIMARY KEY, Data BLOB)")
    conn.execute("CREATE TABLE Assets (Id INTEGER PRIMARY KEY)")
    conn.executemany("INSERT INTO Reference VALUES (?, ?)", [(bytes([i]), b"crdt") for i in range(3)])
    conn.executemany("INSERT INTO Assets VALUES (?)", [(i,) for i in range(3)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(paper, "MAX_BUNDLE_REFERENCE_ROWS", 2)
    monkeypatch.setattr(paper, "MAX_BUNDLE_ASSET_ROWS", 2)

    with pytest.raises(paper.PaperError, match="reference limit"):
        paper.read_bundle_sqlite_meta(bundle)

    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM Reference WHERE Id = ?", (bytes([2]),))
    conn.commit()
    conn.close()
    with pytest.raises(paper.PaperError, match="asset limit"):
        paper.read_bundle_sqlite_meta(bundle)


def test_raster_svg_embeds_fallback_image(tmp_path):
    png = tmp_path / "FallbackImage.png"
    _png_file(png, 8, 10)
    svg = paper.raster_svg(png, 8, 10)
    assert svg.startswith("<svg ")
    assert 'data:image/png;base64,' in svg
    assert 'width="8"' in svg
    assert 'height="10"' in svg


def test_raster_fallback_rejects_oversized_dimensions_and_file(tmp_path, monkeypatch):
    png = tmp_path / "FallbackImage.png"
    _png_file(png, 8, 10)

    assert paper.png_dimensions(png) == (8, 10)
    with pytest.raises(paper.PaperError, match="dimensions"):
        paper.raster_svg(png, paper.MAX_RASTER_AXIS + 1, 10)

    monkeypatch.setattr(paper, "MAX_FALLBACK_IMAGE_BYTES", 8)
    with pytest.raises(paper.PaperError, match="byte limit"):
        paper.raster_svg(png, 8, 10)


def test_png_dimensions_rejects_oversized_header(tmp_path):
    png = tmp_path / "oversized.png"
    _png_file(png, paper.MAX_RASTER_AXIS + 1, 1)

    assert paper.png_dimensions(png) is None


def test_export_decoded_png_prefers_valid_vector_render(tmp_path):
    rendered = tmp_path / "rendered-source.png"
    fallback = tmp_path / "fallback.png"
    destination = tmp_path / "out.png"
    _png_file(rendered, 7, 9)
    _png_file(fallback, 2, 3)

    written = paper.export_decoded_png(
        {
            "pngBase64": base64.b64encode(rendered.read_bytes()).decode("ascii"),
            "fallbackImagePath": str(fallback),
        },
        destination,
    )

    assert written == destination
    assert paper.png_dimensions(destination) == (7, 9)


def test_export_decoded_png_rejects_invalid_or_oversized_payload(tmp_path, monkeypatch):
    destination = tmp_path / "out.png"
    with pytest.raises(paper.PaperError, match="valid base64"):
        paper.export_decoded_png({"pngBase64": "not base64!"}, destination)
    assert not destination.exists()

    truncated_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
    with pytest.raises(paper.PaperError, match="not a PNG"):
        paper.export_decoded_png(
            {"pngBase64": base64.b64encode(truncated_png).decode("ascii")},
            destination,
        )
    assert not destination.exists()

    rendered = tmp_path / "rendered-source.png"
    _png_file(rendered, 7, 9)
    monkeypatch.setattr(paper, "MAX_FALLBACK_IMAGE_BYTES", 8)
    with pytest.raises(paper.PaperError, match="byte limit"):
        paper.export_decoded_png(
            {"pngBase64": base64.b64encode(rendered.read_bytes()).decode("ascii")},
            destination,
        )
    assert not destination.exists()


def test_export_decoded_png_rejects_oversized_base64_before_decode(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "MAX_FALLBACK_IMAGE_BYTES", 8)

    def unexpected_decode(*_args, **_kwargs):
        raise AssertionError("oversized base64 reached the decoder")

    monkeypatch.setattr(paper.base64, "b64decode", unexpected_decode)
    with pytest.raises(paper.PaperError, match="byte limit"):
        paper.export_decoded_png({"pngBase64": "A" * 13}, tmp_path / "out.png")


@pytest.mark.parametrize("payload", [False, 0, [], {}, b""])
def test_export_decoded_png_rejects_non_string_payloads(tmp_path, payload):
    fallback = tmp_path / "fallback.png"
    _png_file(fallback)

    with pytest.raises(paper.PaperError, match="base64 text"):
        paper.export_decoded_png(
            {"pngBase64": payload, "fallbackImagePath": str(fallback)},
            tmp_path / "out.png",
        )


@pytest.mark.parametrize(
    ("width", "height"),
    [
        (paper.MAX_RASTER_AXIS + 1, 1),
        (1, paper.MAX_RASTER_AXIS + 1),
        (paper.MAX_RASTER_AXIS, paper.MAX_RASTER_AXIS),
    ],
)
def test_export_decoded_png_rejects_dimension_bombs(tmp_path, width, height):
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    payload = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(b"\x00"))
        + _png_chunk(b"IEND", b"")
    )

    with pytest.raises(paper.PaperError, match="dimensions"):
        paper.export_decoded_png(
            {"pngBase64": base64.b64encode(payload).decode("ascii")},
            tmp_path / "out.png",
        )


def test_export_decoded_png_rejects_malformed_chunk_structure(tmp_path):
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    ihdr = _png_chunk(b"IHDR", ihdr_data)
    idat = _png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\xff"))
    iend = _png_chunk(b"IEND", b"")
    bad_crc = bytearray(ihdr)
    bad_crc[-1] ^= 0x01
    malformed = [
        signature + _png_chunk(b"tEXt", b"x") + ihdr + idat + iend,
        signature + bytes(bad_crc) + idat + iend,
        signature + ihdr + ihdr + idat + iend,
        signature + ihdr + iend,
        signature + ihdr + idat,
        signature + ihdr + idat + iend + b"trailing",
    ]

    for index, payload in enumerate(malformed):
        destination = tmp_path / f"out-{index}.png"
        with pytest.raises(paper.PaperError, match="not a PNG"):
            paper.export_decoded_png(
                {"pngBase64": base64.b64encode(payload).decode("ascii")},
                destination,
            )
        assert not destination.exists()


def test_decode_paper_attachment_uses_fallback_when_no_bundle(tmp_path):
    att_id = "PAPER-ATT-1"
    acct_id = "ACCT-1"
    store_dir = tmp_path / "group"
    gen = store_dir / "Accounts" / acct_id / "FallbackImages" / att_id / "1_GEN"
    gen.mkdir(parents=True)
    png = gen / "FallbackImage.png"
    _png_file(png, 12, 14)

    class _Store:
        path = store_dir / "NoteStore.sqlite"

        def accounts(self):
            return [{"id": 1, "identifier": acct_id}]

    attachment = {
        "id": 9001,
        "identifier": att_id,
        "noteId": 42,
        "uti": paper.PAPER_UTI,
        "accountId": 1,
    }
    decoded = paper.decode_paper_attachment(_Store(), attachment, account_identifier=acct_id)

    assert decoded["fallbackImagePath"] == str(png)
    assert decoded["size"] == {"width": 12, "height": 14}
    assert decoded["vectorDecode"] == "raster-fallback"
    assert decoded["strokeCount"] == 0
    assert decoded["strokes"] == []


def test_decode_paper_attachment_resolves_renumbered_note_account(tmp_path):
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    acct_id = "ACCT-RENAMED-COLUMN"
    acct = builder.add_account(identifier=acct_id)
    folder = builder.add_folder("Notes", acct)
    note_id = builder.add_note(
        "Paper account",
        folder,
        acct,
        account_column="ZACCOUNT8",
    )
    att_id = "PAPER-RENAMED-COLUMN"
    attachment_id = builder.add_attachment(
        note_id,
        uti=paper.PAPER_UTI,
        filename="",
        identifier=att_id,
    )
    fallback = (
        db.parent
        / "Accounts"
        / acct_id
        / "FallbackImages"
        / att_id
        / "1_GEN"
        / "FallbackImage.png"
    )
    fallback.parent.mkdir(parents=True)
    _png_file(fallback, 11, 13)
    builder.commit()
    builder.close()

    # Omit accountId to exercise Paper's note-row fallback. The account key is
    # deliberately not on the historically hard-coded ZACCOUNT7 column.
    attachment = {
        "id": attachment_id,
        "identifier": att_id,
        "noteId": note_id,
        "uti": paper.PAPER_UTI,
    }
    with NotesStore(db) as store:
        decoded = paper.decode_paper_attachment(store, attachment)

    assert decoded["accountIdentifier"] == acct_id
    assert decoded["fallbackImagePath"] == str(fallback)
    assert decoded["size"] == {"width": 11, "height": 13}


def test_python_and_decoder_svg_producers_agree_on_byte_scale_colors():
    """drawing_svg.py and the PaperKit decoder both emit rgba() with 0..255
    channels, so svg_import reads either back as the same stroke color."""
    from notesctl import svg_import
    from notesctl.drawing_svg import drawing_to_svg

    color = {"red": 239, "green": 87, "blue": 0, "alpha": 1.0}
    svg = drawing_to_svg(
        {"strokes": [{"color": color, "width": 2, "points": [{"x": 0, "y": 0}, {"x": 5, "y": 5}]}]}
    )
    python_css = svg.split('stroke="', 1)[1].split('"', 1)[0]
    decoder_css = "rgba(239,87,0,1.0000)"

    assert python_css == "rgba(239,87,0,1.0)"
    assert (
        svg_import._parse_color(python_css, (0, 0, 0, 1.0))
        == svg_import._parse_color(decoder_css, (0, 0, 0, 1.0))
        == (239, 87, 0, 1.0)
    )


_BLACK = {"red": 0, "green": 0, "blue": 0, "alpha": 1.0}


def _svg_points(plan) -> list[list[tuple[float, float]]]:
    return [
        [(point["x"], point["y"]) for point in stroke["points"]]
        for stroke in plan.drawing["strokes"]
    ]


def test_drawing_svg_is_sized_to_its_strokes_and_reimports_unclipped():
    import xml.etree.ElementTree as ET

    from notesctl import svg_import
    from notesctl.drawing_svg import drawing_to_svg

    svg = drawing_to_svg(
        {
            "strokes": [
                {"color": _BLACK, "width": 4, "points": [{"x": -20, "y": 10}, {"x": 500, "y": 300}]},
                # A tap exports as a zero-length path and reimports as a dot.
                {"color": _BLACK, "width": 2, "points": [{"x": 60, "y": 30}, {"x": 60, "y": 30}]},
            ]
        }
    )
    root = ET.fromstring(svg)
    plan = svg_import.analyze_svg(svg)

    # The viewBox covers every point plus half its stroke width at 1:1 scale.
    assert root.get("viewBox") == "-22 8 524 294"
    assert (root.get("width"), root.get("height")) == ("524", "294")
    assert plan.classification == "safe"
    assert plan.analysis["issues"] == []
    assert _svg_points(plan) == [
        [(2, 2), (522, 292)],
        [(82, 22), (82 + svg_import.ZERO_LENGTH_DOT_OFFSET, 22)],
    ]


def test_several_drawing_svgs_join_into_one_well_formed_document():
    import xml.etree.ElementTree as ET

    from notesctl import svg_import
    from notesctl.drawing_svg import drawing_to_svg, join_svg_documents

    first = drawing_to_svg(
        {"strokes": [{"color": _BLACK, "width": 2, "points": [{"x": 0, "y": 0}, {"x": 100, "y": 50}]}]}
    )
    second = drawing_to_svg(
        {"strokes": [{"color": _BLACK, "width": 2, "points": [{"x": 10, "y": 10}, {"x": 40, "y": 70}]}]}
    )
    joined = join_svg_documents([first, second])
    root = ET.fromstring(joined)
    namespace = "{http://www.w3.org/2000/svg}"

    assert (root.get("width"), root.get("height"), root.get("viewBox")) == (
        "102",
        "130",
        "0 0 102 130",
    )
    assert [group.get("transform") for group in root.findall(f"{namespace}g")] == [
        "translate(0 0)",
        "translate(0 68)",
    ]
    assert len(root.findall(f"{namespace}g/{namespace}svg")) == 2
    plan = svg_import.analyze_svg(joined)
    assert plan.classification == "safe"
    assert _svg_points(plan) == [[(1, 1), (101, 51)], [(1, 69), (31, 129)]]
    assert join_svg_documents([first]) == first
    assert join_svg_documents([]) == ""


def test_paperkit_stroke_transforms_move_points_and_scale_widths(tmp_path, monkeypatch):
    bundle = tmp_path / "ATT.bundle"
    bundle.mkdir()
    element = {
        "type": "stroke",
        "ink": "pen",
        "color": [0, 0, 0, 1],
        "width": 3,
        "points": [{"x": 0, "y": 0, "size": 2}, {"x": 10, "y": 5, "size": 4}],
        "transform": [1, 0, 0, 1, 100, 50],
    }
    monkeypatch.setattr(paper, "_runtime_macos_major", lambda: 27)
    monkeypatch.setattr(paper, "paperkit_decode_path", lambda: tmp_path / "notesctl-paperkit-decode")
    monkeypatch.setattr(
        paper,
        "_run_paperkit_decode",
        lambda *_args, **_kwargs: {"status": "ok", "elements": [element]},
    )

    recovered = paper.try_vector_decode(bundle, "ATT")
    translated = recovered["strokes"][0]
    rotated = paper._element_to_legacy_stroke({**element, "transform": [0, 2, -2, 0, 0, 0]})
    identity = paper._element_to_legacy_stroke({**element, "transform": [1, 0, 0, 1, 0, 0]})

    assert [(point["x"], point["y"]) for point in translated["points"]] == [(100, 50), (110, 55)]
    assert [point["width"] for point in translated["points"]] == [2, 4]
    assert "M 100.0 50.0 L 110.0 55.0" in paper.paper_drawing_to_svg(recovered)
    # A 90-degree rotation with scale 2 turns the path and doubles its widths.
    assert [(point["x"], point["y"]) for point in rotated["points"]] == [(0, 0), (-10, 20)]
    assert [point["width"] for point in rotated["points"]] == [4, 8]
    assert rotated["width"] == 6
    assert identity["points"] == paper._element_to_legacy_stroke({**element, "transform": None})["points"]
    assert identity["points"][1] == {"x": 10, "y": 5, "width": 4, "opacity": 1, "force": None}

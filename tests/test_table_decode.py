"""Round-trip tests for table_decode using the MergableDataProto encoder in proto_builders.

Field-number assumptions (from apple_cloud_notes_parser proto/notestore.proto;
not live-verified against Notes DB):
- MergableDataProto.mergable_data_object = 2
- MergableDataObject.version = 2, mergeable_data_object_data = 3
- MergeableDataObjectData: entry = 3, key_item = 4, type_item = 5, uuid_item = 6
- MergeableDataObjectEntry: dictionary = 6, note = 10, custom_map = 13, ordered_set = 16
- MergeableDataObjectMap: type = 1, map_entry = 3
- MapEntry: key = 1, value (ObjectID) = 2
- ObjectID: unsigned_integer_value = 2, string_value = 4, object_index = 6
- OrderedSet: ordering = 1, elements = 2
- OrderedSetOrdering: array = 1, contents = 2
- OrderedSetOrderingArray: contents (Note) = 1, attachment = 2
- OrderedSetOrderingArrayAttachment: index = 1, uuid = 2
- Dictionary.element = 1; DictionaryElement key/value = 1/2
"""

from __future__ import annotations

import hashlib
import uuid

from notesctl.table_decode import ICTABLE_TYPE, decode_table, table_to_markdown
from tests.proto_builders import encode_table


def test_the_shared_encoder_still_writes_the_documented_format(monkeypatch):
    # The encoder and the decoder share ICTABLE_TYPE, so a wrong value would still
    # round-trip. The digest is of bytes from an encoder that did not share it.
    assert ICTABLE_TYPE == "com.apple.notes.ICTable"
    numbers = iter(range(1, 99))
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(numbers)))
    blob = encode_table([["A1", "B1"], ["A2", "B2"]], gzipped=False)
    assert hashlib.sha256(blob).hexdigest() == (
        "31fa8c0b6f991f6588eedfb04f167bc51fe3ad5b6f62203bb355f9af359f039a"
    )


def test_decode_table_none_and_invalid():
    assert decode_table(None) is None
    assert decode_table(b"") is None
    assert decode_table(b"not-a-protobuf") is None
    assert decode_table(b"\x1f\x8b\x08\x00" + b"bad") is None


def test_round_trip_2x2():
    cells = [["A1", "B1"], ["A2", "B2"]]
    blob = encode_table(cells, gzipped=False)
    result = decode_table(blob)
    assert result == {"rows": cells, "rowCount": 2, "columnCount": 2}


def test_round_trip_gzipped():
    cells = [["Header A", "Header B"], ["1", "2"], ["3", "4"]]
    blob = encode_table(cells)
    result = decode_table(blob)
    assert result == {"rows": cells, "rowCount": 3, "columnCount": 2}


def test_round_trip_sparse_cells():
    cells = [["only", ""], ["", ""]]
    blob = encode_table(cells, gzipped=False)
    result = decode_table(blob)
    assert result is not None
    assert result["rows"] == cells
    assert result["rowCount"] == 2
    assert result["columnCount"] == 2


def test_table_to_markdown_empty():
    assert table_to_markdown({}) == ""
    assert table_to_markdown({"rows": []}) == ""


def test_table_to_markdown_gfm():
    table = {
        "rows": [["Name", "Score"], ["Alice", "10"], ["Bob", "8"]],
        "rowCount": 3,
        "columnCount": 2,
    }
    md = table_to_markdown(table)
    assert md == (
        "| Name | Score |\n"
        "| --- | --- |\n"
        "| Alice | 10 |\n"
        "| Bob | 8 |"
    )


def test_table_to_markdown_escapes_pipes():
    table = {"rows": [["a|b", "ok"]], "rowCount": 1, "columnCount": 2}
    md = table_to_markdown(table)
    assert r"a\|b" in md


def test_round_trip_then_markdown():
    cells = [["Col1", "Col2"], ["x", "y"]]
    result = decode_table(encode_table(cells, gzipped=False))
    assert result is not None
    md = table_to_markdown(result)
    assert "Col1" in md
    assert "| x | y |" in md

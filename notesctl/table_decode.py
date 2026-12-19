"""Decode Apple Notes embedded table attachments from MergableDataProto blobs.

Wire format follows threeplanetssoftware/apple_cloud_notes_parser proto/notestore.proto
and AppleNotesEmbeddedTable.rb (crRows/crColumns OrderedSets + cellColumns dictionary).
"""

from __future__ import annotations

from notesctl.notes_proto import (
    _decode_utf8,
    _first_bytes,
    _first_varint,
    _normalize_line_endings,
    _plain_text_from_raw,
    _safe_gunzip,
    parse_fields,
)

ICTABLE_TYPE = "com.apple.notes.ICTable"

# Tables are expanded into a dense Python matrix during decoding. Keep both
# axes and the resulting cell count bounded before allocating that matrix.
MAX_TABLE_DIMENSION = 1_000
MAX_TABLE_CELLS = 10_000
# Many cells can point at the same stored text, so the decoded total can far
# exceed the blob. A table whose cell text adds up past this is refused.
MAX_TABLE_TEXT_CHARS = 4 * 1024 * 1024

def _table_dimensions_allowed(row_count: int, col_count: int) -> bool:
    return (
        0 < row_count <= MAX_TABLE_DIMENSION
        and 0 < col_count <= MAX_TABLE_DIMENSION
        and row_count <= MAX_TABLE_CELLS // col_count
    )


def decode_table(blob: bytes | None) -> dict | None:
    """Decode a table attachment blob (gzip or raw MergableDataProto).

    Returns ``{"rows": [[cellText, ...], ...], "rowCount": R, "columnCount": C}``
    or ``None`` on any failure, including cell text past ``MAX_TABLE_TEXT_CHARS``.
    """
    if not blob:
        return None
    try:
        raw = _safe_gunzip(blob)
        return _decode_mergable_data(raw)
    except Exception:
        return None


def table_to_markdown(table: dict) -> str:
    """Render a decoded table dict as a GitHub-flavored Markdown table."""
    rows = table.get("rows")
    if not rows:
        return ""

    ncol = max((len(row) for row in rows), default=0)
    if ncol == 0:
        return ""
    if not _table_dimensions_allowed(len(rows), ncol):
        return ""

    lines: list[str] = []
    header = list(rows[0]) + [""] * (ncol - len(rows[0]))
    lines.append("| " + " | ".join(_md_cell(cell) for cell in header) + " |")
    lines.append("| " + " | ".join("---" for _ in range(ncol)) + " |")
    for row in rows[1:]:
        padded = list(row) + [""] * (ncol - len(row))
        lines.append("| " + " | ".join(_md_cell(cell) for cell in padded) + " |")
    return "\n".join(lines)


def _md_cell(text: object) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _decode_mergable_data(raw: bytes) -> dict | None:
    top = parse_fields(raw)
    mergable_object = _first_bytes(top, 2)
    if mergable_object is None:
        return None

    obj_fields = parse_fields(mergable_object)
    data_blob = _first_bytes(obj_fields, 3)
    if data_blob is None:
        return None

    data_fields = parse_fields(data_blob)
    key_items = [_decode_key_item(item) for item in data_fields.get(4, []) if isinstance(item, bytes)]
    type_items = [_decode_key_item(item) for item in data_fields.get(5, []) if isinstance(item, bytes)]
    uuid_items = [item for item in data_fields.get(6, []) if isinstance(item, bytes)]
    objects = [item for item in data_fields.get(3, []) if isinstance(item, bytes)]

    if not key_items or not type_items or not objects:
        return None

    root_map = _find_ictable_map(objects, type_items)
    if root_map is None:
        return None

    row_indices: dict[int, int] = {}
    col_indices: dict[int, int] = {}
    row_count = 0
    col_count = 0
    cell_columns_obj: bytes | None = None

    map_fields = parse_fields(root_map)
    for entry_blob in map_fields.get(3, []):
        if not isinstance(entry_blob, bytes):
            continue
        entry_fields = parse_fields(entry_blob)
        key_idx = _first_varint(entry_fields, 1)
        value_oid = _first_bytes(entry_fields, 2)
        if key_idx is None or key_idx >= len(key_items) or value_oid is None:
            continue
        obj_idx = _first_varint(parse_fields(value_oid), 6)
        if obj_idx is None or obj_idx < 0 or obj_idx >= len(objects):
            continue

        key_name = key_items[key_idx]
        target = objects[obj_idx]
        if key_name == "crRows":
            row_indices, row_count = _parse_ordered_set_locations(target, uuid_items, objects)
        elif key_name == "crColumns":
            col_indices, col_count = _parse_ordered_set_locations(target, uuid_items, objects)
        elif key_name == "cellColumns":
            cell_columns_obj = target

    if not _table_dimensions_allowed(row_count, col_count) or cell_columns_obj is None:
        return None

    table = [["" for _ in range(col_count)] for _ in range(row_count)]
    _fill_cells(cell_columns_obj, objects, row_indices, col_indices, table)

    return {"rows": table, "rowCount": row_count, "columnCount": col_count}


def _decode_key_item(blob: bytes) -> str:
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _find_ictable_map(objects: list[bytes], type_items: list[str]) -> bytes | None:
    for obj in objects:
        custom_map = _first_bytes(parse_fields(obj), 13)
        if custom_map is None:
            continue
        type_idx = _first_varint(parse_fields(custom_map), 1)
        if type_idx is None or type_idx >= len(type_items):
            continue
        if type_items[type_idx] == ICTABLE_TYPE:
            return custom_map
    return None


def _uuid_index_from_object(obj: bytes) -> int | None:
    custom_map = _first_bytes(parse_fields(obj), 13)
    if custom_map is None:
        return None
    for entry_blob in parse_fields(custom_map).get(3, []):
        if not isinstance(entry_blob, bytes):
            continue
        value_oid = _first_bytes(parse_fields(entry_blob), 2)
        if value_oid is None:
            continue
        uuid_index = _first_varint(parse_fields(value_oid), 2)
        if uuid_index is not None:
            return uuid_index
    return None


def _uuid_index_from_oid(oid_blob: bytes, objects: list[bytes]) -> int | None:
    obj_idx = _first_varint(parse_fields(oid_blob), 6)
    if obj_idx is None or obj_idx < 0 or obj_idx >= len(objects):
        return None
    return _uuid_index_from_object(objects[obj_idx])


def _parse_ordered_set_locations(
    entry: bytes,
    uuid_items: list[bytes],
    objects: list[bytes],
) -> tuple[dict[int, int], int]:
    ordered_set = _first_bytes(parse_fields(entry), 16)
    if ordered_set is None:
        return {}, 0

    ordering = _first_bytes(parse_fields(ordered_set), 1)
    if ordering is None:
        return {}, 0

    ordering_fields = parse_fields(ordering)
    array_blob = _first_bytes(ordering_fields, 1)
    if array_blob is None:
        return {}, 0

    attachment_uuids: list[bytes] = []

    for att_blob in parse_fields(array_blob).get(2, []):
        if not isinstance(att_blob, bytes):
            continue
        uuid_blob = _first_bytes(parse_fields(att_blob), 2)
        if uuid_blob is None:
            continue
        attachment_uuids.append(uuid_blob)
        if len(attachment_uuids) > MAX_TABLE_DIMENSION:
            return {}, MAX_TABLE_DIMENSION + 1

    wanted_uuids = set(attachment_uuids)
    uuid_lookup: dict[bytes, int] = {}
    for uuid_index, uuid_blob in enumerate(uuid_items):
        if uuid_blob in wanted_uuids:
            uuid_lookup.setdefault(uuid_blob, uuid_index)

    indices: dict[int, int] = {}
    ordering_uuids: list[int] = []
    for uuid_blob in attachment_uuids:
        uuid_index = uuid_lookup.get(uuid_blob)
        if uuid_index is None:
            continue
        ordering_uuids.append(uuid_index)
        indices[uuid_index] = len(ordering_uuids) - 1

    contents_blob = _first_bytes(ordering_fields, 2)
    if contents_blob:
        for elem_blob in parse_fields(contents_blob).get(1, []):
            if not isinstance(elem_blob, bytes):
                continue
            elem_fields = parse_fields(elem_blob)
            key_oid = _first_bytes(elem_fields, 1)
            val_oid = _first_bytes(elem_fields, 2)
            if key_oid is None or val_oid is None:
                continue
            key_ui = _uuid_index_from_oid(key_oid, objects)
            val_ui = _uuid_index_from_oid(val_oid, objects)
            if key_ui is None or val_ui is None:
                continue
            if key_ui in indices:
                indices[val_ui] = indices[key_ui]

    return indices, len(ordering_uuids)


def _fill_cells(
    cell_columns_entry: bytes,
    objects: list[bytes],
    row_indices: dict[int, int],
    col_indices: dict[int, int],
    table: list[list[str]],
) -> None:
    """Write each cell's text into ``table``; raise ValueError past the text budget."""
    total_chars = 0
    # Each stored object is decoded once, however many cells point at it.
    texts: dict[int, str] = {}
    dict_blob = _first_bytes(parse_fields(cell_columns_entry), 6)
    if dict_blob is None:
        return

    for col_elem in parse_fields(dict_blob).get(1, []):
        if not isinstance(col_elem, bytes):
            continue
        col_fields = parse_fields(col_elem)
        col_key_oid = _first_bytes(col_fields, 1)
        col_val_oid = _first_bytes(col_fields, 2)
        if col_key_oid is None or col_val_oid is None:
            continue

        col_ui = _uuid_index_from_oid(col_key_oid, objects)
        if col_ui is None:
            continue
        col_pos = col_indices.get(col_ui)
        if col_pos is None or col_pos < 0 or col_pos >= len(table[0]):
            continue

        row_dict_idx = _first_varint(parse_fields(col_val_oid), 6)
        if row_dict_idx is None or row_dict_idx < 0 or row_dict_idx >= len(objects):
            continue

        row_dict_blob = _first_bytes(parse_fields(objects[row_dict_idx]), 6)
        if row_dict_blob is None:
            continue

        for row_elem in parse_fields(row_dict_blob).get(1, []):
            if not isinstance(row_elem, bytes):
                continue
            row_fields = parse_fields(row_elem)
            row_key_oid = _first_bytes(row_fields, 1)
            row_val_oid = _first_bytes(row_fields, 2)
            if row_key_oid is None or row_val_oid is None:
                continue

            row_ui = _uuid_index_from_oid(row_key_oid, objects)
            if row_ui is None:
                continue
            row_pos = row_indices.get(row_ui)
            if row_pos is None or row_pos < 0 or row_pos >= len(table):
                continue

            cell_idx = _first_varint(parse_fields(row_val_oid), 6)
            if cell_idx is None or cell_idx < 0 or cell_idx >= len(objects):
                continue

            text = texts.get(cell_idx)
            if text is None:
                note_blob = _first_bytes(parse_fields(objects[cell_idx]), 10)
                text = "" if note_blob is None else _decode_cell_text(note_blob)
                texts[cell_idx] = text
            total_chars += len(text)
            if total_chars > MAX_TABLE_TEXT_CHARS:
                raise ValueError("table cell text exceeds the size limit")
            table[row_pos][col_pos] = text


def _decode_cell_text(note_blob: bytes) -> str:
    """Return a cell's plain text from its raw Note message.

    A cell is never gzip-decompressed or rendered into blocks: only the text
    field is read, so its size is bounded by the table blob it came from.
    """
    text_blob = _first_bytes(parse_fields(note_blob), 2)
    text = _decode_utf8(text_blob) if text_blob is not None else None
    if not text:
        return ""
    text = _normalize_line_endings(text)
    return _plain_text_from_raw(text) or text.strip()

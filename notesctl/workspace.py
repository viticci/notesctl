"""Bounded, read-only reads for the NotesCTL desktop workspace plugin.

The plugin's MCP server runs ``notesctl workspace --request JSON --json``. Like
``show``, the command runs inside the signed Capability Host when one is
installed, opens the Notes store read-only, and answers exactly one request:

* ``bootstrap``: accounts, folders, tags, sidebar counts, and a 53-week
  activity grid, without decoding any note body.
* ``smartCounts``: each smart folder's note count, from one pass over the notes.
* ``list``: one page of note rows for a view, with an opaque cursor.
* ``detail``: one note as ``show --json`` returns it, plus an outline, tables,
  link cards, backlinks, and checklist items.
* ``images``: base64 previews or originals for attachment thumbnails.
* ``mentions``: note and folder resource links for an ``@`` picker.
* ``attachment``: one downloaded original, for "Save to Downloads".
* ``export``: rendered Markdown, HTML, or JSON for up to 500 notes.

Files inside the Notes store (``path``, ``paths``, ``assetPaths``,
``previewPath``) never leave this module: responses carry attachment
identifiers and bytes instead.
"""

from __future__ import annotations

import base64
import json
import math
import mimetypes
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .notes_proto import decode_note
from .search_query import QueryError, parse_query
from .table_decode import decode_table
from .store import (
    APPLE_EPOCH,
    ENTITY,
    HASHTAG_UTI,
    MAX_PREVIEW_DIRECTORY_ENTRIES,
    PREVIEW_IMAGE_SUFFIXES,
    NotesStore,
    NotesStoreError,
    _iter_attachment_tree,
    _parse_note_link_token,
    account_asset_root,
    candidate_asset_paths,
    checklist_counts,
    classify_attachment_kind,
    confined_path,
    first_line,
    preview_asset_paths,
    select_first_image,
)

MAX_REQUEST_BYTES = 64 * 1024
DEFAULT_PAGE = 60
MAX_PAGE = 200
SEARCH_SCAN_LIMIT = NotesStore.MAX_SEARCH_SCAN
SEARCH_BATCH = 250
ACTIVITY_WEEKS = 53
MAX_IMAGE_IDENTIFIERS = 24
IMAGE_RESPONSE_BUDGET = 6 * 1024 * 1024  # base64 characters across one images response
MAX_IMAGE_FILE_BYTES = 8 * 1024 * 1024
MAX_SMALL_ORIGINAL_BYTES = 2 * 1024 * 1024
SMALL_MIN_SIDE = 160
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
MAX_EXPORT_NOTES = 500
MAX_EXPORT_BYTES = 96 * 1024 * 1024
MENTION_NOTES = 20
MENTION_FOLDERS = 8
MAX_BACKLINKS = 100

HOST_PATH_KEYS = frozenset({"path", "paths", "assetPaths", "previewPath"})
VIEWS = frozenset(
    {
        "all", "pinned", "today", "week", "checklists", "attachments", "folder", "smart", "tag",
        "search", "day", "deleted", "quick", "locked", "shared",
    }
)
VIEW_KEYS = {"folder": {"folderId"}, "smart": {"folderId"}, "tag": {"tag"}, "search": {"query"}, "day": {"day", "field"}}
LIST_KEYS = {"view", "folderId", "tag", "query", "day", "field", "sort", "limit", "cursor"}
OPERATION_KEYS = {
    "bootstrap": set(),
    "smartCounts": set(),
    "list": LIST_KEYS,
    "detail": {"identifier"},
    "images": {"identifiers", "size"},
    "mentions": {"query"},
    "attachment": {"identifier"},
    "export": {"identifiers", "folderId", "format", "template"},
}
SORT_COLUMNS = {"modified": ("ZMODIFICATIONDATE1", "m"), "created": ("ZCREATIONDATE3", "c")}
OUTLINE_LEVELS = {"title": 1, "heading": 2, "subheading": 3}
# Apple's smart-folder attachment sections, as NotesCTL Boolean facets. Section 6
# (Documents) also covers files NotesCTL classifies as "other", so it has none.
SECTION_QUERIES = {
    1: "(has:image OR has:video)",
    2: "has:drawing",
    3: "has:map",
    4: "has:url",
    5: "has:audio",
    7: "has:scan",
}
SMART_BOOLEAN_FACETS = {
    "checklist": "has:checklist",
    "checklistInProgress": "checklist:open",
    "checklistCompleted": "checklist:done",
    "attachment": "has:attachment",
}
SMART_FLAGS = {"pinned": "pinned", "quickNotes": "quicknote", "locked": "locked", "shared": "shared"}
PREVIEW_ENTRY_RE = re.compile(r"(.+?)-\d+-\d+x\d+-\d+")
PREVIEW_SIZE_RE = re.compile(r"-(\d+)x(\d+)-")
WEB_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


class WorkspaceError(ValueError):
    """A request the workspace refuses; ``code`` becomes the CLI's JSON error code."""

    def __init__(self, message: str, *, code: str = "invalid_request"):
        super().__init__(message)
        self.code = code


# ── Entry points ─────────────────────────────────────────────────────────────


def run_workspace_command(args: Any) -> int:
    """``notesctl workspace --request JSON``: print one compact JSON response."""

    request = parse_request(args.request)
    with NotesStore() as store:
        result = execute(store, request)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


def request_argument(value: str) -> str:
    """argparse type for ``--request``: the Capability Host accepts at most 64 KiB."""

    import argparse

    if len(value.encode("utf-8", "surrogatepass")) > MAX_REQUEST_BYTES:
        raise argparse.ArgumentTypeError(f"workspace request exceeds {MAX_REQUEST_BYTES} bytes")
    return value


def parse_request(text: str) -> dict:
    """Decode one request object; duplicate keys and non-finite numbers are refused."""

    if len(text.encode("utf-8", "surrogatepass")) > MAX_REQUEST_BYTES:
        raise WorkspaceError(f"workspace request exceeds {MAX_REQUEST_BYTES} bytes", code="request_too_large")

    def pairs(items: list[tuple[str, Any]]) -> dict:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise WorkspaceError(f"workspace request repeats key {key!r}")
            result[key] = value
        return result

    def constant(name: str) -> Any:
        raise WorkspaceError(f"workspace request contains {name}")

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise WorkspaceError("workspace request must be one JSON object") from exc
    if not isinstance(value, dict):
        raise WorkspaceError("workspace request must be one JSON object")
    return value


def execute(store: NotesStore, request: dict) -> dict:
    """Validate and answer one request from a single read snapshot."""

    operation = request.get("operation")
    if not isinstance(operation, str) or operation not in OPERATION_KEYS:
        raise WorkspaceError(
            f"unknown workspace operation {operation!r}; choose from {', '.join(sorted(OPERATION_KEYS))}",
            code="unknown_operation",
        )
    unknown = sorted(set(request) - OPERATION_KEYS[operation] - {"operation"})
    if unknown:
        raise WorkspaceError(f"{operation} does not accept {', '.join(unknown)}", code="unknown_key")
    handler = {
        "bootstrap": _bootstrap,
        "smartCounts": _smart_counts,
        "list": _list,
        "detail": _detail,
        "images": _images,
        "mentions": _mentions,
        "attachment": _attachment,
        "export": _export,
    }[operation]
    assert store.conn is not None
    # Counts, pages, and cursors must describe one state of the store.
    store.conn.execute("SAVEPOINT notesctl_workspace")
    try:
        return handler(store, request)
    finally:
        store.conn.execute("RELEASE notesctl_workspace")


# ── Validation helpers ───────────────────────────────────────────────────────


def _integer(request: dict, key: str, *, minimum: int, maximum: int, default: int | None = None) -> int:
    value = request.get(key, default)
    if value is None:
        raise WorkspaceError(f"{key} is required")
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise WorkspaceError(f"{key} must be an integer from {minimum} to {maximum}")
    return value


def _string(request: dict, key: str, *, max_length: int, default: str | None = None, choices: set[str] | None = None) -> str:
    value = request.get(key, default)
    if value is None:
        raise WorkspaceError(f"{key} is required")
    if not isinstance(value, str) or len(value) > max_length or "\x00" in value:
        raise WorkspaceError(f"{key} must be a string of at most {max_length} characters")
    if choices is not None and value not in choices:
        raise WorkspaceError(f"{key} must be one of: {', '.join(sorted(choices))}")
    return value


def _note_reference(request: dict) -> str:
    value = request.get("identifier")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    if not isinstance(value, str) or not value.strip() or len(value) > 128 or "\x00" in value:
        raise WorkspaceError("identifier must be a note UUID or numeric id")
    return value.strip()


def _identifier_list(request: dict, key: str, *, maximum: int) -> list[str]:
    value = request.get(key)
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise WorkspaceError(f"{key} must list 1 to {maximum} identifiers")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 128 or "\x00" in item:
            raise WorkspaceError(f"{key} must contain identifier strings")
        if item not in result:
            result.append(item.strip())
    return result


def _local_timestamp(day: date) -> float:
    """Apple seconds at local midnight starting ``day``."""

    return datetime.combine(day, time()).timestamp() - APPLE_EPOCH


def _local_date(value: Any) -> date | None:
    try:
        return datetime.fromtimestamp(float(value) + APPLE_EPOCH).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _fold(text: str) -> str:
    """Case- and diacritic-insensitive comparison key."""

    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold()


# ── SQL building blocks ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Scope:
    """A set of note rows: extra WHERE SQL (after ``n.Z_ENT=?``) and its parameters."""

    where: str
    params: tuple = ()
    having: str = ""


def _ref(store: NotesStore, alias: str, column: str, default: str = "NULL") -> str:
    return store._object_ref(alias, column, default)


def _active(store: NotesStore, *, include_quick_notes: bool = False) -> str:
    """Notes the workspace lists: exactly the ones Notes.app shows."""
    return (
        f"AND {store._active_note('n', 'f')} "
        f"AND {store._note_shown_in_notes('n', include_quick_notes=include_quick_notes)}"
    )


def _shared(store: NotesStore) -> str:
    """Shared via iCloud on its own or through its folder, as Notes' Shared view counts."""
    folders = sorted(store._shared_folders())
    in_folder = f" OR {_ref(store, 'n', 'ZFOLDER')} IN ({','.join(str(int(item)) for item in folders)})" if folders else ""
    return (
        f"(COALESCE({_ref(store, 'n', 'ZISSHARED', '0')},0)=1 "
        f"OR {_ref(store, 'n', 'ZSERVERSHAREDATA')} IS NOT NULL{in_folder})"
    )


def _sort_key(store: NotesStore, sort: str) -> str:
    if sort == "title":
        return (
            f"COALESCE(NULLIF({_ref(store, 'n', 'ZTITLE1')},''), NULLIF({_ref(store, 'n', 'ZFALLBACKTITLE')},''), "
            f"{_ref(store, 'n', 'ZSNIPPET')}, '')"
        )
    return f"COALESCE({_ref(store, 'n', SORT_COLUMNS[sort][0], '0.0')}, 0.0)"


def _from_clause(store: NotesStore) -> str:
    return f"""
        FROM ZICCLOUDSYNCINGOBJECT n
        LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={_ref(store, 'n', 'ZFOLDER')}
        LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={store._account_ref('n')}
        LEFT JOIN ZICNOTEDATA d ON d.Z_PK={_ref(store, 'n', 'ZNOTEDATA')}
        LEFT JOIN ZICCLOUDSYNCINGOBJECT att ON {_ref(store, 'att', 'ZNOTE')} = n.Z_PK
            AND att.Z_ENT=?
            AND {store._not_deleted('att')}
            AND {store._top_level_attachment('att')}
    """


@dataclass(frozen=True)
class Position:
    """Where a page starts: after a (sort key, Z_PK) pair, or after ``offset`` title-sorted rows."""

    key: float | None = None
    pk: int | None = None
    offset: int = 0


def _parse_cursor(cursor: str | None, sort: str) -> Position:
    if cursor is None:
        return Position()
    parts = cursor.split(":")
    try:
        if sort == "title" and len(parts) == 3 and parts[:2] == ["v1", "t"]:
            offset = int(parts[2])
            if 0 <= offset <= 10_000_000:
                return Position(offset=offset)
        elif sort != "title" and len(parts) == 4 and parts[:2] == ["v1", SORT_COLUMNS[sort][1]]:
            key = float.fromhex(parts[2])
            pk = int(parts[3])
            if math.isfinite(key) and pk >= 0:
                return Position(key=key, pk=pk)
    except (ValueError, OverflowError):
        pass
    raise WorkspaceError("cursor does not belong to this view and sort; start again without a cursor", code="invalid_cursor")


def _cursor_after(row: Any, sort: str, position: Position, consumed: int) -> tuple[Position, str]:
    if sort == "title":
        offset = position.offset + consumed
        return Position(offset=offset), f"v1:t:{offset}"
    key = float(row["sort_key"] or 0.0)
    return Position(key=key, pk=int(row["Z_PK"])), f"v1:{SORT_COLUMNS[sort][1]}:{key.hex()}:{int(row['Z_PK'])}"


def _page(
    store: NotesStore,
    scope: Scope,
    *,
    sort: str,
    position: Position,
    limit: int,
) -> list[Any]:
    """Rows of ``scope`` after ``position``, newest first (title: A to Z), with a Z_PK tiebreak.

    Bodies are never selected here: under GROUP BY and ORDER BY, SQLite would
    read every candidate's body to return one page. ``_note_data`` loads the
    few a page needs.
    """

    key = _sort_key(store, sort)
    params: list[Any] = [ENTITY["attachment"], ENTITY["note"], *scope.params]
    after = ""
    if sort == "title":
        order = f"{key} COLLATE NOCASE ASC, n.Z_PK ASC"
        tail = "LIMIT ? OFFSET ?"
        tail_params = [limit, position.offset]
    else:
        order = f"{key} DESC, n.Z_PK DESC"
        if position.key is not None:
            after = f"AND ({key} < ? OR ({key} = ? AND n.Z_PK < ?))"
            params.extend([position.key, position.key, position.pk])
        tail = "LIMIT ?"
        tail_params = [limit]
    return store._rows(
        f"""
        SELECT {store._note_select_columns(include_data=False)},
               COUNT(att.Z_PK) AS attachment_count,
               {key} AS sort_key
        {_from_clause(store)}
        WHERE n.Z_ENT=? {scope.where} {after}
        GROUP BY n.Z_PK
        {scope.having}
        ORDER BY {order}
        {tail}
        """,
        (*params, *tail_params),
    )


def _note_data(store: NotesStore, pks: list[int]) -> dict[int, bytes]:
    """Compressed note bodies for exactly these rows."""

    if not pks:
        return {}
    rows = store._rows(
        f"""
        SELECT n.Z_PK AS pk, {store._note_body_ref()} AS data
        FROM ZICCLOUDSYNCINGOBJECT n
        LEFT JOIN ZICNOTEDATA d ON d.Z_PK={_ref(store, 'n', 'ZNOTEDATA')}
        WHERE n.Z_PK IN ({_in_clause(pks)})
        """,
        tuple(pks),
    )
    return {int(row["pk"]): row["data"] for row in rows if row["data"] is not None}


def _count(store: NotesStore, scope: Scope, *, sort: str | None = None, position: Position | None = None) -> int:
    """Rows in ``scope``, or only those after ``position`` for the given sort."""

    params: list[Any] = [ENTITY["attachment"], ENTITY["note"], *scope.params]
    after = ""
    if sort is not None and position is not None and sort != "title" and position.key is not None:
        key = _sort_key(store, sort)
        after = f"AND ({key} < ? OR ({key} = ? AND n.Z_PK < ?))"
        params.extend([position.key, position.key, position.pk])
    rows = store._rows(
        f"SELECT COUNT(*) AS count FROM (SELECT n.Z_PK {_from_clause(store)} "
        f"WHERE n.Z_ENT=? {scope.where} {after} GROUP BY n.Z_PK {scope.having})",
        tuple(params),
    )
    total = int(rows[0]["count"]) if rows else 0
    if sort == "title" and position is not None:
        return max(0, total - position.offset)
    return total


# ── bootstrap ────────────────────────────────────────────────────────────────


def _bootstrap(store: NotesStore, _request: dict) -> dict:
    now = datetime.now().astimezone()
    today = now.date()
    accounts = [{"id": item["id"], "identifier": item["identifier"], "name": item["name"]} for item in store.accounts()]
    folders = store.folders()
    for folder in folders:
        # A smart folder holds no notes of its own; counting its matches means
        # decoding bodies, which bootstrap never does.
        if folder.get("kind") == "smartFolder":
            folder["noteCount"] = None
    return {
        "accounts": accounts,
        "folders": folders,
        "tags": _tag_counts(store),
        "counts": _counts(store, today),
        "activity": _activity(store, today),
        "generatedAt": now.isoformat(timespec="seconds"),
    }


def _smart_counts(store: NotesStore, _request: dict) -> dict:
    """Count every smart folder's notes in one pass, for the sidebar.

    The workspace asks for this after bootstrap, so the first paint never
    waits on reading note bodies. A folder whose filters can't be shown, or a
    library past the scan budget, counts as None.
    """

    nodes: dict[int, Any] = {}
    counts: dict[int, int | None] = {}
    for folder in store.folders():
        if folder.get("kind") != "smartFolder":
            continue
        counts[folder["id"]] = None
        try:
            nodes[folder["id"]] = parse_query(smart_folder_query(store, folder))
        except (WorkspaceError, QueryError):
            continue
    tallies = dict.fromkeys(nodes, 0)
    scope = Scope(_active(store))
    position, scanned = Position(), 0
    while nodes and scanned < SEARCH_SCAN_LIMIT:
        page = _page(store, scope, sort="modified", position=position, limit=SEARCH_BATCH)
        bodies = _note_data(store, [int(row["Z_PK"]) for row in page])
        for row in page:
            view = store._note_view({**dict(row), "note_data": bodies.get(int(row["Z_PK"]))})
            for folder_id, node in nodes.items():
                tallies[folder_id] += bool(node.evaluate(view))
        scanned += len(page)
        if len(page) < SEARCH_BATCH:
            counts.update(tallies)
            break
        position = _cursor_after(page[-1], "modified", position, len(page))[0]
    return {"items": [{"folderId": folder_id, "count": count} for folder_id, count in counts.items()]}


def _counts(store: NotesStore, today: date) -> dict:
    ref = lambda column, default="0": _ref(store, "n", column, default)  # noqa: E731
    flag = lambda column: f"COALESCE({ref(column)},0)=1"  # noqa: E731
    modified = f"COALESCE({ref('ZMODIFICATIONDATE1', '0.0')}, 0.0)"
    has_attachment = (
        f"EXISTS (SELECT 1 FROM ZICCLOUDSYNCINGOBJECT att WHERE {_ref(store, 'att', 'ZNOTE')} = n.Z_PK "
        f"AND att.Z_ENT=? AND {store._not_deleted('att')} AND {store._top_level_attachment('att')})"
    )
    pinned = (
        f"{flag('ZISPINNED')} AND COALESCE({ref('ZNEEDSTOBEFETCHEDFROMCLOUD')},0)=0 "
        f"AND COALESCE({ref('ZNEEDSINITIALFETCHFROMCLOUD')},0)=0"
    )
    row = store._rows(
        f"""
        SELECT COUNT(*) AS all_notes,
               COALESCE(SUM(CASE WHEN {pinned} THEN 1 ELSE 0 END),0) AS pinned,
               COALESCE(SUM(CASE WHEN {modified} >= ? THEN 1 ELSE 0 END),0) AS today,
               COALESCE(SUM(CASE WHEN {modified} >= ? THEN 1 ELSE 0 END),0) AS week,
               COALESCE(SUM(CASE WHEN {flag('ZHASCHECKLIST')} THEN 1 ELSE 0 END),0) AS checklists,
               COALESCE(SUM(CASE WHEN {has_attachment} THEN 1 ELSE 0 END),0) AS attachments,
               COALESCE(SUM(CASE WHEN {flag('ZISPASSWORDPROTECTED')} THEN 1 ELSE 0 END),0) AS locked,
               COALESCE(SUM(CASE WHEN {_shared(store)} THEN 1 ELSE 0 END),0) AS shared
        FROM ZICCLOUDSYNCINGOBJECT n
        LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={_ref(store, 'n', 'ZFOLDER')}
        WHERE n.Z_ENT=? {_active(store)}
        """,
        (
            _local_timestamp(today),
            _local_timestamp(today - timedelta(days=6)),
            ENTITY["attachment"],
            ENTITY["note"],
        ),
    )[0]
    deleted = _count(store, _deleted_scope(store))
    quick = _count(store, Scope(f"{_active(store, include_quick_notes=True)} AND COALESCE({ref('ZISSYSTEMPAPER')},0)=1"))
    return {
        "all": row["all_notes"],
        "pinned": row["pinned"],
        "today": row["today"],
        "week": row["week"],
        "checklists": row["checklists"],
        "attachments": row["attachments"],
        "locked": row["locked"],
        "deleted": deleted,
        "quick": quick,
        "shared": row["shared"],
    }


def _activity(store: NotesStore, today: date) -> dict:
    """Per-day created and last-modified counts for the 53 weeks ending today, from a Monday."""

    start = today - timedelta(days=today.weekday()) - timedelta(weeks=ACTIVITY_WEEKS - 1)
    days = (today - start).days + 1
    created = [0] * days
    modified = [0] * days
    since = _local_timestamp(start)
    rows = store._rows(
        f"""
        SELECT {_ref(store, 'n', 'ZCREATIONDATE3')} AS created,
               {_ref(store, 'n', 'ZMODIFICATIONDATE1')} AS modified
        FROM ZICCLOUDSYNCINGOBJECT n
        LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={_ref(store, 'n', 'ZFOLDER')}
        WHERE n.Z_ENT=? {_active(store)}
          AND (COALESCE({_ref(store, 'n', 'ZCREATIONDATE3')}, -1e18) >= ?
               OR COALESCE({_ref(store, 'n', 'ZMODIFICATIONDATE1')}, -1e18) >= ?)
        """,
        (ENTITY["note"], since, since),
    )
    for row in rows:
        for column, bucket in (("created", created), ("modified", modified)):
            day = _local_date(row[column]) if row[column] is not None else None
            if day is not None and start <= day <= today:
                bucket[(day - start).days] += 1
    return {"start": start.isoformat(), "end": today.isoformat(), "created": created, "modified": modified}


def _tag_counts(store: NotesStore) -> list[dict]:
    names: dict[str, str] = {}
    for tag in store.tags():
        name = str(tag.get("name") or "").lstrip("#")
        if name:
            names.setdefault(name.casefold(), name)
    notes: dict[str, set[int]] = {}
    if {"ZNOTE1", "ZTYPEUTI1"} <= store._table_columns("ZICCLOUDSYNCINGOBJECT"):
        known = store._known_tag_names()
        rows = store._rows(
            f"""
            SELECT {_ref(store, 'tag', 'ZALTTEXT')} AS alt_text,
                   {_ref(store, 'tag', 'ZTOKENCONTENTIDENTIFIER')} AS token,
                   n.Z_PK AS note_pk
            FROM ZICCLOUDSYNCINGOBJECT tag
            JOIN ZICCLOUDSYNCINGOBJECT n ON n.Z_PK={_ref(store, 'tag', 'ZNOTE1')}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={_ref(store, 'n', 'ZFOLDER')}
            WHERE {_ref(store, 'tag', 'ZTYPEUTI1')}=? AND {store._not_deleted('tag')}
              AND n.Z_ENT=? {_active(store)}
            """,
            (HASHTAG_UTI, ENTITY["note"]),
        )
        for row in rows:
            name = _tag_display(row["alt_text"], row["token"], known)
            if name:
                names.setdefault(name.casefold(), name)
                notes.setdefault(name.casefold(), set()).add(int(row["note_pk"]))
    return [
        {"name": names[key], "count": len(notes.get(key, ()))}
        for key in sorted(names, key=lambda item: (names[item].casefold(), names[item]))
    ]


def _tag_display(alt_text: Any, token: Any, known: dict[str, str]) -> str:
    display = str(alt_text or "")
    if display.startswith("#"):
        display = display[1:]
    if not display and token:
        display = known.get(str(token).casefold(), str(token))
    return display


# ── list ─────────────────────────────────────────────────────────────────────


def _deleted_scope(store: NotesStore, folder_id: int | None = None) -> Scope:
    where = (
        f"AND COALESCE({_ref(store, 'f', 'ZFOLDERTYPE', '0')},0)=1 "
        f"AND COALESCE({_ref(store, 'n', 'ZMARKEDFORDELETION', '0')},0)=0"
    )
    if folder_id is None:
        return Scope(where)
    return Scope(where + f" AND {_ref(store, 'n', 'ZFOLDER')}=?", (folder_id,))


def _folder(store: NotesStore, folder_id: int) -> dict:
    folder = next((item for item in store.folders() if item["id"] == folder_id), None)
    if folder is None:
        raise WorkspaceError(f"No folder has id {folder_id}", code="folder_not_found")
    return folder


def _list(store: NotesStore, request: dict) -> dict:
    view = _string(request, "view", max_length=32, choices=set(VIEWS))
    allowed = VIEW_KEYS.get(view, set()) | {"view", "sort", "limit", "cursor"}
    irrelevant = sorted(set(request) - allowed - {"operation"})
    if irrelevant:
        raise WorkspaceError(f"view {view} does not use {', '.join(irrelevant)}", code="unknown_key")
    sort = _string(request, "sort", max_length=16, default="modified", choices={"modified", "created", "title"})
    limit = _integer(request, "limit", minimum=1, maximum=MAX_PAGE, default=DEFAULT_PAGE)
    cursor = request.get("cursor")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 512):
        raise WorkspaceError("cursor must be the nextCursor string from the previous page", code="invalid_cursor")
    position = _parse_cursor(cursor, sort)

    deleted = view == "deleted"
    query: str | None = None
    ref = lambda column, default="0": _ref(store, "n", column, default)  # noqa: E731
    today = datetime.now().date()
    if view in {"folder", "smart"}:
        folder = _folder(store, _integer(request, "folderId", minimum=0, maximum=2**53))
        if folder["kind"] == "smartFolder":
            query = smart_folder_query(store, folder)
            scope = Scope(_active(store))
        elif folder["kind"] == "trash":
            if view == "smart":
                raise WorkspaceError(f"Folder {folder['id']} is not a smart folder", code="not_smart_folder")
            deleted = True
            scope = _deleted_scope(store, folder["id"])
        elif view == "smart":
            raise WorkspaceError(f"Folder {folder['id']} is not a smart folder", code="not_smart_folder")
        else:
            scope = Scope(f"{_active(store)} AND {ref('ZFOLDER', 'NULL')}=?", (folder["id"],))
    elif view == "tag":
        tag = _string(request, "tag", max_length=256).strip().lstrip("#")
        if not tag or '"' in tag:
            raise WorkspaceError("tag must be a tag name without double quotes")
        query = f'tag:"{tag}"'
        scope = Scope(_active(store))
    elif view == "search":
        query = _string(request, "query", max_length=4096)
        if not query.strip():
            raise WorkspaceError("query must not be empty")
        scope = Scope(_active(store))
    elif view == "day":
        raw = _string(request, "day", max_length=10)
        field = _string(request, "field", max_length=16, default="modified", choices={"created", "modified"})
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            raise WorkspaceError("day must be YYYY-MM-DD")
        try:
            day = date.fromisoformat(raw)
        except ValueError as exc:
            raise WorkspaceError("day must be a real YYYY-MM-DD date") from exc
        column = "ZCREATIONDATE3" if field == "created" else "ZMODIFICATIONDATE1"
        scope = Scope(
            f"{_active(store)} AND {ref(column, 'NULL')} >= ? AND {ref(column, 'NULL')} < ?",
            (_local_timestamp(day), _local_timestamp(day + timedelta(days=1))),
        )
    elif view == "deleted":
        scope = _deleted_scope(store)
    elif view == "pinned":
        scope = Scope(
            f"{_active(store)} AND COALESCE({ref('ZISPINNED')},0)=1 "
            f"AND COALESCE({ref('ZNEEDSTOBEFETCHEDFROMCLOUD')},0)=0 "
            f"AND COALESCE({ref('ZNEEDSINITIALFETCHFROMCLOUD')},0)=0"
        )
    elif view in {"today", "week"}:
        start = today if view == "today" else today - timedelta(days=6)
        scope = Scope(f"{_active(store)} AND COALESCE({ref('ZMODIFICATIONDATE1', '0.0')},0.0) >= ?", (_local_timestamp(start),))
    elif view == "attachments":
        scope = Scope(_active(store), having="HAVING COUNT(att.Z_PK) > 0")
    else:
        if view == "quick":
            scope = Scope(f"{_active(store, include_quick_notes=True)} AND COALESCE({ref('ZISSYSTEMPAPER')},0)=1")
        elif view == "shared":
            scope = Scope(f"{_active(store)} AND {_shared(store)}")
        else:
            column = {"all": None, "checklists": "ZHASCHECKLIST", "locked": "ZISPASSWORDPROTECTED"}[view]
            scope = Scope(_active(store) + (f" AND COALESCE({ref(column)},0)=1" if column else ""))

    if query is not None:
        rows, next_cursor, coverage = _search_page(store, scope, query, sort=sort, position=position, limit=limit)
        result = {"items": _items(store, rows, deleted=deleted), "nextCursor": next_cursor, "coverage": coverage}
        if view == "smart" or view == "folder":
            result["query"] = query
        return result
    rows = _page(store, scope, sort=sort, position=position, limit=limit + 1)
    next_cursor = _cursor_after(rows[limit - 1], sort, position, limit)[1] if len(rows) > limit else None
    return {"items": _items(store, rows[:limit], deleted=deleted), "nextCursor": next_cursor}


def _search_page(
    store: NotesStore, scope: Scope, query: str, *, sort: str, position: Position, limit: int
) -> tuple[list[Any], str | None, dict]:
    """Evaluate a Boolean query over ``scope`` in sort order, scanning at most 10,000 candidates.

    The cursor records the scan position, so the next page resumes where this
    one stopped, whether it stopped for a full page or for the scan budget.
    """

    try:
        node = parse_query(query)
    except QueryError as exc:
        raise WorkspaceError(f"invalid query: {exc}", code="invalid_query") from exc
    matches: list[tuple[Any, Position, str]] = []
    scanned = unavailable = 0
    current, current_cursor = position, None
    exhausted = False
    while len(matches) <= limit and scanned < SEARCH_SCAN_LIMIT:
        batch = min(SEARCH_BATCH, SEARCH_SCAN_LIMIT - scanned)
        page = _page(store, scope, sort=sort, position=current, limit=batch)
        bodies = _note_data(store, [int(row["Z_PK"]) for row in page])
        # Boolean evaluation reads bodies lazily from row["note_data"].
        rows = [{**dict(row), "note_data": bodies.get(int(row["Z_PK"]))} for row in page]
        start = current
        for index, row in enumerate(rows, start=1):
            scanned += 1
            unavailable += not store._body_is_known(row)
            current, current_cursor = _cursor_after(row, sort, start, index)
            if node.evaluate(store._note_view(row)):
                matches.append((row, current, current_cursor))
                if len(matches) > limit:
                    break
        if len(rows) < batch and len(matches) <= limit:
            exhausted = True
            break
    if len(matches) > limit:
        stop, next_position, next_cursor = "result_limit", matches[limit - 1][1], matches[limit - 1][2]
    elif exhausted:
        stop, next_position, next_cursor = "complete", None, None
    else:
        stop, next_position, next_cursor = "scan_limit", current, current_cursor
    remaining = _count(store, scope, sort=sort, position=next_position) if next_position is not None else 0
    coverage = {
        "candidateNotes": _count(store, scope),
        "scannedNotes": scanned,
        "unexaminedNotes": remaining,
        "returnedNotes": min(len(matches), limit),
        "scanLimit": SEARCH_SCAN_LIMIT,
        "resultLimit": limit,
        "scanComplete": next_cursor is None,
        "stopReason": stop,
        "bodyUnavailableNotes": unavailable,
        "scope": "active-local-notes",
        "order": "title-ascending" if sort == "title" else f"{sort}-descending",
    }
    return [row for row, _position, _cursor in matches[:limit]], next_cursor, coverage


def _items(store: NotesStore, rows: list[Any], *, deleted: bool = False) -> list[dict]:
    """List rows in NotesStore's shape plus tags, thumb, and checklist progress."""

    notes = [store._note_from_row(row, include_body=False, decode_body=False) for row in rows]
    if not notes:
        return notes
    pks = [int(row["Z_PK"]) for row in rows]
    tags = _inline_tags(store, pks)
    # Only unlocked notes with attachments (for body order) or checklists are decoded.
    unlocked = [row for row in rows if not row["ZISPASSWORDPROTECTED"]]
    wanted = [int(row["Z_PK"]) for row in unlocked if row["attachment_count"] or row["ZHASCHECKLIST"]]
    bodies = {int(row["Z_PK"]): row["note_data"] for row in rows if row["note_data"] is not None}
    bodies.update(_note_data(store, [pk for pk in wanted if pk not in bodies]))
    decoded = {pk: decode_note(bodies[pk]) for pk in wanted if pk in bodies}
    thumbs = _thumbs(
        store, [(int(row["Z_PK"]), decoded.get(int(row["Z_PK"]))) for row in unlocked if row["attachment_count"]]
    )
    for row, note in zip(rows, notes):
        pk = int(row["Z_PK"])
        if deleted:
            note["deleted"] = True
        note["tags"] = tags.get(pk, [])
        note["thumb"] = thumbs.get(pk)
        if row["ZHASCHECKLIST"] and pk in decoded:
            total, done = checklist_counts(decoded[pk].blocks)
            if total:
                note["checklist"] = {"done": done, "total": total}
    return notes


def _in_clause(values: list[Any]) -> str:
    return ", ".join("?" for _ in values)


def _inline_tags(store: NotesStore, pks: list[int]) -> dict[int, list[str]]:
    """Tag names from inline hashtag rows: a tag is a native pill, never plain "#word" text."""

    if not pks or not {"ZNOTE1", "ZTYPEUTI1"} <= store._table_columns("ZICCLOUDSYNCINGOBJECT"):
        return {}
    rows = store._rows(
        f"""
        SELECT {_ref(store, 'tag', 'ZNOTE1')} AS note_pk,
               {_ref(store, 'tag', 'ZALTTEXT')} AS alt_text,
               {_ref(store, 'tag', 'ZTOKENCONTENTIDENTIFIER')} AS token
        FROM ZICCLOUDSYNCINGOBJECT tag
        WHERE {_ref(store, 'tag', 'ZNOTE1')} IN ({_in_clause(pks)})
          AND {_ref(store, 'tag', 'ZTYPEUTI1')}=? AND {store._not_deleted('tag')}
        ORDER BY tag.Z_PK
        """,
        (*pks, HASHTAG_UTI),
    )
    known: dict[str, str] | None = None
    result: dict[int, list[str]] = {}
    seen: dict[int, set[str]] = {}
    for row in rows:
        if not row["alt_text"] and known is None:
            known = store._known_tag_names()
        name = _tag_display(row["alt_text"], row["token"], known or {})
        pk = int(row["note_pk"])
        if name and name.casefold() not in seen.setdefault(pk, set()):
            seen[pk].add(name.casefold())
            result.setdefault(pk, []).append(name)
    return result


def _thumbs(store: NotesStore, notes: list[tuple[int, Any]]) -> dict[int, str]:
    """The lead visual attachment of each note, when Notes has rendered a preview for it."""

    if not notes:
        return {}
    pks = [pk for pk, _decoded in notes]
    rows = store._rows(
        f"""
        SELECT att.Z_PK AS id,
               {_ref(store, 'att', 'ZIDENTIFIER')} AS identifier,
               {_ref(store, 'att', 'ZNOTE')} AS note_pk,
               {_ref(store, 'att', 'ZPARENTATTACHMENT')} AS parent_id,
               {_ref(store, 'att', 'ZTYPEUTI')} AS uti,
               {_ref(store, 'account', 'ZIDENTIFIER')} AS account_identifier
        FROM ZICCLOUDSYNCINGOBJECT att
        LEFT JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={_ref(store, 'att', 'ZNOTE')}
        LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={store._account_ref('att', 'note')}
        WHERE att.Z_ENT=? AND {store._not_deleted('att')} AND {_ref(store, 'att', 'ZNOTE')} IN ({_in_clause(pks)})
        ORDER BY att.Z_PK
        """,
        (ENTITY["attachment"], *pks),
    )
    by_note: dict[int, list[dict]] = {}
    for row in rows:
        if not row["identifier"]:
            continue
        by_note.setdefault(int(row["note_pk"]), []).append(
            {
                "id": row["id"],
                "identifier": row["identifier"],
                "parentAttachmentId": row["parent_id"],
                "uti": row["uti"],
                "kind": classify_attachment_kind(row["uti"]),
                "account": row["account_identifier"] or store.sole_account_identifier(),
            }
        )
    previews: dict[str | None, set[str] | None] = {}
    result: dict[int, str] = {}
    for pk, decoded in notes:
        items = by_note.get(pk)
        if not items:
            continue
        by_id = {item["id"]: item for item in items}
        roots = []
        for item in items:
            parent = by_id.get(item["parentAttachmentId"])
            if parent is None or parent is item:
                roots.append(item)
            else:
                parent.setdefault("children", []).append(item)
        order = list(decoded.attachment_identifiers) if decoded is not None else []
        lead = select_first_image(order, roots) or _first_document(order, roots)
        if not lead:
            continue
        chosen = next((item for item in items if item["identifier"] == lead["identifier"]), None)
        if chosen is None:
            continue
        account = chosen["account"]
        if account not in previews:
            previews[account] = _preview_owners(store.path.parent, account)
        owners = previews[account]
        has_preview = (
            chosen["identifier"].casefold() in owners
            if owners is not None
            else bool(preview_asset_paths(store.path.parent, account, chosen["identifier"]))
        )
        if has_preview:
            result[pk] = chosen["identifier"]
    return result


def _first_document(order: list[str], roots: list[dict]) -> dict | None:
    """The first PDF or link card in body order, for notes without an image, scan, or drawing."""

    by_identifier = {str(item["identifier"]).casefold(): item for item in roots}
    ordered = [by_identifier[key] for key in (str(value).casefold() for value in order) if key in by_identifier]
    if not ordered:
        ordered = sorted(roots, key=lambda item: int(item.get("id") or 0))
    for item in _iter_attachment_tree(ordered, sort_children=True):
        if item.get("kind") in {"pdf", "url"}:
            return item
    return None


def _preview_owners(store_dir: Path, account_identifier: str | None) -> set[str] | None:
    """Attachment identifiers with an entry in the account's Previews folder, from one listing.

    Returns None when the folder is too large to list here, so callers fall
    back to the exact per-attachment lookup.
    """

    root = account_asset_root(store_dir, account_identifier)
    if root is None:
        return set()
    directory = confined_path(root / "Previews", root)
    if directory is None or not directory.is_dir():
        return set()
    owners: set[str] = set()
    try:
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries, start=1):
                if count > MAX_PREVIEW_DIRECTORY_ENTRIES:
                    return None
                owner = _preview_owner(entry.name)
                if owner:
                    owners.add(owner)
    except OSError:
        return set()
    return owners


def _preview_owner(name: str) -> str | None:
    suffix = Path(name).suffix.casefold()
    base = name
    if suffix:
        if suffix not in PREVIEW_IMAGE_SUFFIXES:
            return None
        base = name[: -len(suffix)]
    match = PREVIEW_ENTRY_RE.fullmatch(base)
    owner = match.group(1) if match else base
    return owner.casefold() if owner else None


# ── Smart folders ────────────────────────────────────────────────────────────


def smart_folder_query(store: NotesStore, folder: dict) -> str:
    """Translate a smart folder's stored query into NotesCTL Boolean syntax.

    The stored JSON tree is translated rather than the flattened ``filters``
    list, which loses nested and/or grouping. Any filter without an exact
    Boolean equivalent refuses the whole folder with ``smart_folder_unsupported``
    instead of widening or narrowing its results. The folder's account is part
    of the query, as in Notes.app.
    """

    raw = folder.get("smartQuery")
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), dict):
        raise _unsupported(folder, "its stored query is not readable")
    names = store._folder_name_by_identifier()
    folders = store.folders()
    expression = _smart_node(store, folder, raw["type"], names, folders, depth=0)
    account = str(folder.get("account") or "")
    same_name = [item for item in store.accounts() if str(item["name"]).casefold() == account.casefold()]
    if not account or '"' in account or len(same_name) != 1:
        raise _unsupported(folder, "its account cannot be named exactly")
    scope = f'account:"{account}"'
    return f"{scope} AND {expression}" if expression else scope


def _unsupported(folder: dict, reason: str) -> WorkspaceError:
    return WorkspaceError(
        f"Smart folder {folder.get('name')!r} cannot be shown here: {reason}.",
        code="smart_folder_unsupported",
    )


def _smart_node(store: NotesStore, folder: dict, node: Any, names: dict, folders: list[dict], *, depth: int) -> str | None:
    """One stored clause as Boolean syntax; None means "no constraint"."""

    if depth > 40:
        raise _unsupported(folder, "its query is nested too deeply")
    if not isinstance(node, dict) or not node:
        raise _unsupported(folder, "it has an unreadable clause")
    parts: list[str] = []
    for key, value in node.items():
        if key in {"and", "or"}:
            if not isinstance(value, list):
                raise _unsupported(folder, f"its {key} clause is not a list")
            children = [_smart_node(store, folder, child, names, folders, depth=depth + 1) for child in value]
            terms = [child for child in children if child]
            if key == "or" and len(terms) != len(children):
                raise _unsupported(folder, "an any-of clause contains an unconditional branch")
            if not terms:
                if key == "or":
                    raise _unsupported(folder, "an any-of clause is empty")
                continue
            parts.append(terms[0] if len(terms) == 1 else "(" + f" {key.upper()} ".join(terms) + ")")
        elif key == "not":
            child = _smart_node(store, folder, value, names, folders, depth=depth + 1)
            if not child:
                raise _unsupported(folder, "it excludes every note")
            parts.append(f"(NOT {child})")
        elif key == "deleted":
            if value is not False:
                raise _unsupported(folder, "it matches deleted notes")
        else:
            entry = store._map_smart_filter(key, value, names, account_id=folder.get("accountId"))
            if entry is None or "raw" in entry:
                raise _unsupported(folder, f"the {key} filter has no NotesCTL equivalent")
            parts.append(_smart_term(folder, entry, folders))
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else "(" + " AND ".join(parts) + ")"


def _smart_term(folder: dict, entry: dict, folders: list[dict]) -> str:
    kind = entry.get("type")
    value = entry.get("value")
    if kind in SMART_BOOLEAN_FACETS:
        term = SMART_BOOLEAN_FACETS[kind]
        return term if value else f"(NOT {term})"
    if kind in SMART_FLAGS:
        return f"{SMART_FLAGS[kind]}:{'true' if value else 'false'}"
    if kind == "tag":
        name = str(entry.get("name") or value or "")
        if not name or '"' in name:
            raise _unsupported(folder, "a tag filter names a tag NotesCTL cannot quote")
        return f'tag:"{name}"'
    if kind == "folder":
        name = entry.get("name")
        matching = [item for item in folders if str(item.get("name")).casefold() == str(name or "").casefold()]
        if not name or '"' in name or len(matching) != 1:
            raise _unsupported(folder, "a folder filter names a folder NotesCTL cannot match by name alone")
        return f'folder:"{name}"'
    if kind == "attachmentSection":
        query = SECTION_QUERIES.get(value) if isinstance(value, int) else None
        if query is None:
            raise _unsupported(folder, f"the {entry.get('name') or 'attachment'} section has no NotesCTL facet")
        return query
    if kind in {"creationDateRelativeRange", "modificationDateRelativeRange"}:
        field = "created" if kind.startswith("creation") else "modified"
        return _relative_date_term(folder, field, entry)
    if kind in {"creationDateRange", "modificationDateRange"}:
        field = "created" if kind.startswith("creation") else "modified"
        bounds = []
        for key, operator in (("from", ">="), ("to", "<=")):
            if entry.get(key):
                try:
                    bounds.append(f"{field}:{operator}{datetime.fromisoformat(entry[key]).date().isoformat()}")
                except ValueError as exc:
                    raise _unsupported(folder, "a date range is unreadable") from exc
        if not bounds:
            raise _unsupported(folder, "a date range has no bounds")
        return bounds[0] if len(bounds) == 1 else f"({' AND '.join(bounds)})"
    raise _unsupported(folder, f"the {kind} filter has no NotesCTL equivalent")


def _months_before(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    next_month = date(year + (month == 12), month % 12 + 1, 1)
    return date(year, month, min(day.day, (next_month - timedelta(days=1)).day))


def _relative_date_term(folder: dict, field: str, entry: dict) -> str:
    """Relative ranges at day granularity: "last N days" starts N days before today."""

    today = datetime.now().date()
    name = entry.get("value")
    if name == "today":
        return f"{field}:{today.isoformat()}"
    if name == "yesterday":
        return f"{field}:{(today - timedelta(days=1)).isoformat()}"
    fixed = {"last7Days": ("days", 7), "last30Days": ("days", 30), "last3Months": ("months", 3), "last12Months": ("months", 12)}
    if name in fixed:
        unit, amount = fixed[name]
    elif name == "custom":
        unit, amount = entry.get("customUnitName"), entry.get("customAmount")
        if unit == "weeks":
            unit, amount = "days", int(amount) * 7
        elif unit == "years":
            unit, amount = "months", int(amount) * 12
        if unit not in {"days", "months"} or not isinstance(amount, int) or not 0 <= amount <= 100_000:
            raise _unsupported(folder, "a relative date uses hours or an unknown unit")
    else:
        raise _unsupported(folder, "a relative date range is unknown")
    try:
        start = today - timedelta(days=amount) if unit == "days" else _months_before(today, amount)
    except (OverflowError, ValueError) as exc:
        raise _unsupported(folder, "a relative date range is out of range") from exc
    return f"{field}:>={start.isoformat()}"


# ── detail ───────────────────────────────────────────────────────────────────


def _get_note(store: NotesStore, reference: str) -> dict:
    try:
        return store.get_note(reference)
    except NotesStoreError as exc:
        if str(exc).startswith("No active note found"):
            raise WorkspaceError(f"No note matches {reference}", code="note_not_found") from exc
        raise


def _detail(store: NotesStore, request: dict) -> dict:
    note = _get_note(store, _note_reference(request))
    blocks = note.get("blocks") or []
    attachments = note.get("attachments") or []
    tables: dict[str, dict] = {}
    cards: list[dict] = []
    for item in _iter_attachment_tree(attachments):
        # A preview on disk is decided before paths are stripped below.
        item["hasPreview"] = bool(item.get("previewPath"))
        item.setdefault("children", [])
        if item.get("kind") == "table" and item.get("identifier"):
            blob = store.attachment_mergeable_data(item["id"])
            decoded = decode_table(blob) if blob else None
            if decoded:
                tables[item["identifier"]] = decoded
        elif item.get("kind") == "url" and item.get("identifier"):
            cards.append(item)
    note["outline"] = [
        {"level": OUTLINE_LEVELS[block["style"]], "text": block.get("text") or "", "blockIndex": index}
        for index, block in enumerate(blocks)
        if isinstance(block, dict) and block.get("style") in OUTLINE_LEVELS and str(block.get("text") or "").strip()
    ]
    note["checklistItems"] = _checklist_items(blocks)
    note["tables"] = tables
    note["linkCards"] = _link_cards(store, cards)
    note["backlinks"] = _backlinks(store, note)
    note["revisionHint"] = note.get("modifiedCheckpoint")
    return strip_host_paths(note)


def _checklist_items(blocks: list[Any]) -> list[dict]:
    """Checklist items numbered the way native ``check --index`` counts them.

    Every checklist paragraph in body order takes the next index, empty ones
    included, and ``blockIndex`` points at its block in ``blocks``.
    """

    items = []
    for position, block in enumerate(blocks):
        if not isinstance(block, dict) or "checklist" not in (block.get("style"), block.get("type")):
            continue
        items.append(
            {
                "index": len(items),
                "text": block.get("text") or "",
                "checked": block.get("checked") is True,
                "blockIndex": position,
            }
        )
    return items


def _link_cards(store: NotesStore, cards: list[dict]) -> dict[str, dict]:
    if not cards:
        return {}
    identifiers = [item["identifier"] for item in cards]
    rows = store._rows(
        f"""
        SELECT {_ref(store, 'att', 'ZIDENTIFIER')} AS identifier,
               {_ref(store, 'att', 'ZTITLE1')} AS title,
               {_ref(store, 'att', 'ZSUMMARY')} AS summary
        FROM ZICCLOUDSYNCINGOBJECT att
        WHERE att.Z_ENT=? AND {_ref(store, 'att', 'ZIDENTIFIER')} IN ({_in_clause(identifiers)})
        """,
        (ENTITY["attachment"], *identifiers),
    )
    stored = {row["identifier"]: row for row in rows}
    result = {}
    for item in cards:
        row = stored.get(item["identifier"])
        url = item.get("url") or ""
        card = {
            "url": url,
            "title": (row["title"] if row is not None else None) or item.get("filename") or url,
            "hasPreview": item.get("hasPreview", False),
        }
        if row is not None and row["summary"]:
            card["summary"] = row["summary"]
        result[item["identifier"]] = card
    return result


def _links_to(url: str, identifier: str) -> bool:
    if not url or not identifier:
        return False
    target = _parse_note_link_token(url).get("targetNote")
    if target:
        return str(target).casefold() == identifier.casefold()
    lowered = url.casefold()
    return lowered.startswith(("applenotes:", "notes:", "mobilenotes:")) and identifier.casefold() in lowered


def _backlinks(store: NotesStore, note: dict) -> list[dict]:
    """Other active notes that hold a native link or link card to this note."""

    identifier = str(note.get("identifier") or "")
    if not identifier:
        return []
    sources: set[int] = set()
    for link in store.account_links():
        if _links_to(str(link.get("url") or ""), identifier):
            sources.add(int(link["noteId"]))
    if {"ZNOTE1", "ZTYPEUTI1", "ZTOKENCONTENTIDENTIFIER"} <= store._table_columns("ZICCLOUDSYNCINGOBJECT"):
        rows = store._rows(
            f"""
            SELECT {_ref(store, 'a', 'ZNOTE1')} AS note_pk,
                   {_ref(store, 'a', 'ZTOKENCONTENTIDENTIFIER')} AS token
            FROM ZICCLOUDSYNCINGOBJECT a
            WHERE a.Z_ENT=? AND {_ref(store, 'a', 'ZTYPEUTI1')}=? AND {store._not_deleted('a')}
              AND {_ref(store, 'a', 'ZTOKENCONTENTIDENTIFIER')} LIKE ?
            """,
            (ENTITY["inline_attachment"], "com.apple.notes.inlinetextattachment.link", f"%{identifier}%"),
        )
        for row in rows:
            if row["note_pk"] is not None and _links_to(str(row["token"] or ""), identifier):
                sources.add(int(row["note_pk"]))
    sources.discard(int(note["id"]))
    if not sources:
        return []
    pks = sorted(sources)[: MAX_BACKLINKS * 4]
    scope = Scope(f"{_active(store)} AND n.Z_PK IN ({_in_clause(pks)})", tuple(pks))
    rows = _page(store, scope, sort="modified", position=Position(), limit=MAX_BACKLINKS)
    result = []
    for row in rows:
        source = store._note_from_row(row, include_body=False, decode_body=False)
        result.append({key: source.get(key) for key in ("id", "identifier", "title", "folder", "modified")})
    return result


def strip_host_paths(value: Any) -> Any:
    """Drop Notes-store file paths at any depth; they must not leave the Capability Host."""

    if isinstance(value, dict):
        return {key: strip_host_paths(item) for key, item in value.items() if key not in HOST_PATH_KEYS}
    if isinstance(value, list):
        return [strip_host_paths(item) for item in value]
    return value


# ── Attachment files ─────────────────────────────────────────────────────────


@dataclass
class AttachmentFiles:
    identifier: str
    filename: str | None
    root: Path
    previews: list[Path]
    originals: list[Path]


def _attachment_files(store: NotesStore, identifiers: list[str]) -> dict[str, AttachmentFiles]:
    """Resolve downloaded files for attachments of active, unlocked notes, confined to their account."""

    rows = store._rows(
        f"""
        SELECT {_ref(store, 'att', 'ZIDENTIFIER')} AS identifier,
               {_ref(store, 'att', 'ZFILENAME')} AS filename,
               {_ref(store, 'att', 'ZTITLE1')} AS title,
               {_ref(store, 'att', 'ZGENERATION', '1')} AS generation,
               {_ref(store, 'media', 'ZIDENTIFIER')} AS media_identifier,
               {_ref(store, 'media', 'ZFILENAME')} AS media_filename,
               {_ref(store, 'media', 'ZGENERATION1')} AS media_generation,
               {_ref(store, 'account', 'ZIDENTIFIER')} AS account_identifier
        FROM ZICCLOUDSYNCINGOBJECT att
        JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={_ref(store, 'att', 'ZNOTE')}
        LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={store._account_ref('att', 'note')}
        LEFT JOIN ZICCLOUDSYNCINGOBJECT media ON media.Z_PK={_ref(store, 'att', 'ZMEDIA')}
        WHERE att.Z_ENT=? AND {store._not_deleted('att')}
          AND note.Z_ENT=? AND {store._not_deleted('note')}
          AND COALESCE({_ref(store, 'note', 'ZISPASSWORDPROTECTED', '0')},0)=0
          AND {_ref(store, 'att', 'ZIDENTIFIER')} IN ({_in_clause(identifiers)})
        """,
        (ENTITY["attachment"], ENTITY["note"], *identifiers),
    )
    store_dir = store.path.parent
    result: dict[str, AttachmentFiles] = {}
    for row in rows:
        identifier = row["identifier"]
        account = row["account_identifier"] or store.sole_account_identifier()
        root = account_asset_root(store_dir, account)
        if root is None or identifier in result:
            continue
        previews = preview_asset_paths(store_dir, account, identifier)
        paths = candidate_asset_paths(
            store_dir,
            account,
            identifier,
            media_identifier=row["media_identifier"],
            filename=row["filename"],
            generation=str(row["generation"]) if row["generation"] is not None else "1",
            media_filename=row["media_filename"],
            media_generation=str(row["media_generation"]) if row["media_generation"] is not None else None,
            previews=previews,
        )
        preview_names = {str(path) for path in previews}
        originals = [path for path in paths if str(path) not in preview_names and path.is_file()]
        result[identifier] = AttachmentFiles(
            identifier=identifier,
            filename=row["filename"] or row["media_filename"] or row["title"],
            root=root,
            previews=[path for path in previews if path.is_file()],
            originals=originals,
        )
    return result


def _read_confined(path: Path, root: Path, max_bytes: int) -> bytes | None:
    """Read a regular file inside ``root`` without following a final symlink; None past ``max_bytes``."""

    resolved = confined_path(path, root)
    if resolved is None:
        return None
    try:
        descriptor = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        chunks = []
        size = 0
        while chunk := os.read(descriptor, min(1024 * 1024, max_bytes + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
            if size > max_bytes:
                return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def image_info(data: bytes) -> tuple[str | None, int | None, int | None]:
    """MIME type and pixel size from an image header; only web-displayable types are named."""

    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return "image/png", int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return "image/gif", int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            return "image/webp", int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        if chunk == b"VP8 " and len(data) >= 30:
            return "image/webp", int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
        if chunk == b"VP8L" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            return "image/webp", (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        return "image/webp", None, None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", *_jpeg_size(data)
    return None, None, None


def _jpeg_size(data: bytes) -> tuple[int | None, int | None]:
    index = 2
    for _ in range(4096):
        if index + 9 > len(data) or data[index] != 0xFF:
            return None, None
        marker = data[index + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = int.from_bytes(data[index + 2 : index + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[index + 7 : index + 9], "big"), int.from_bytes(data[index + 5 : index + 7], "big")
        if length < 2:
            return None, None
        index += 2 + length
    return None, None


def _preview_size(path: Path, root: Path) -> tuple[int, int] | None:
    """Pixel size from the ``-WxH-`` token of the preview's entry under Previews."""

    previews = confined_path(root / "Previews", root)
    try:
        entry = path.relative_to(previews).parts[0] if previews is not None else path.name
    except ValueError:
        entry = path.name
    matches = PREVIEW_SIZE_RE.findall(entry + "-")
    if not matches:
        return None
    width, height = matches[-1]
    return int(width), int(height)


def _images(store: NotesStore, request: dict) -> dict:
    identifiers = _identifier_list(request, "identifiers", maximum=MAX_IMAGE_IDENTIFIERS)
    size = _string(request, "size", max_length=8, default="small", choices={"small", "large"})
    files = _attachment_files(store, identifiers)
    items: dict[str, dict] = {}
    omitted: list[str] = []
    used = 0
    for identifier in identifiers:
        entry = files.get(identifier)
        if entry is None:
            continue
        image = _choose_image(entry, size)
        if image is None:
            continue
        data, mime, width, height = image
        encoded = base64.b64encode(data).decode("ascii")
        if used + len(encoded) > IMAGE_RESPONSE_BUDGET:
            omitted.append(identifier)
            continue
        used += len(encoded)
        item: dict[str, Any] = {"mimeType": mime, "data": encoded}
        if width and height:
            item.update(width=width, height=height)
        items[identifier] = item
    return {"items": items, "omitted": omitted}


def _choose_image(entry: AttachmentFiles, size: str) -> tuple[bytes, str, int | None, int | None] | None:
    """Pick the first readable web image in this size's order of preference."""

    sized = [(path, _preview_size(path, entry.root)) for path in entry.previews]
    if size == "small":
        fitting = sorted(
            (item for item in sized if item[1] and min(item[1]) >= SMALL_MIN_SIDE),
            key=lambda item: item[1][0] * item[1][1],
        )
        rest = [item for item in sized if item not in fitting]
        candidates = [(path, MAX_IMAGE_FILE_BYTES) for path, _size in fitting + rest]
        candidates += [(path, MAX_SMALL_ORIGINAL_BYTES) for path in entry.originals]
    else:
        # Previews arrive largest first; an original web image beats any of them.
        candidates = [(path, MAX_IMAGE_FILE_BYTES) for path in entry.originals]
        candidates += [(path, MAX_IMAGE_FILE_BYTES) for path, _size in sized]
    for path, limit in candidates:
        size_on_disk = _file_size(path)
        if size_on_disk is None or size_on_disk > limit:
            continue
        data = _read_confined(path, entry.root, limit)
        if data is None:
            continue
        mime, width, height = image_info(data)
        if mime in WEB_IMAGE_TYPES:
            return data, mime, width, height
    return None


def _attachment(store: NotesStore, request: dict) -> dict:
    identifier = _string(request, "identifier", max_length=128).strip()
    if not identifier:
        raise WorkspaceError("identifier is required")
    entry = _attachment_files(store, [identifier]).get(identifier)
    if entry is None or not entry.originals:
        raise WorkspaceError(
            "This attachment's original file is not downloaded on this Mac. Open the note in Notes to download it.",
            code="attachment_unavailable",
        )
    source = entry.originals[0]
    size = _file_size(source)
    if size is None or size > MAX_ATTACHMENT_BYTES:
        raise WorkspaceError("Attachments larger than 50 MiB cannot be saved from the workspace.", code="attachment_too_large")
    data = _read_confined(source, entry.root, MAX_ATTACHMENT_BYTES)
    if data is None:
        raise WorkspaceError("The attachment's file could not be read safely.", code="attachment_unavailable")
    filename = os.path.basename(str(entry.filename or "")) or source.name
    if filename in {".", ".."}:
        filename = source.name
    mime = mimetypes.guess_type(filename)[0] or image_info(data)[0] or "application/octet-stream"
    return {"mimeType": mime, "filename": filename, "data": base64.b64encode(data).decode("ascii")}


# ── mentions ─────────────────────────────────────────────────────────────────


def _mentions(store: NotesStore, request: dict) -> dict:
    needle = _fold(_string(request, "query", max_length=512, default="").strip())
    rows = store._rows(
        f"""
        SELECT {_ref(store, 'n', 'ZIDENTIFIER')} AS identifier,
               {_ref(store, 'n', 'ZTITLE1')} AS title,
               {_ref(store, 'n', 'ZFALLBACKTITLE')} AS fallback,
               {_ref(store, 'n', 'ZSNIPPET')} AS snippet,
               {_ref(store, 'f', 'ZTITLE2')} AS folder
        FROM ZICCLOUDSYNCINGOBJECT n
        LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={_ref(store, 'n', 'ZFOLDER')}
        WHERE n.Z_ENT=? {_active(store)}
        ORDER BY COALESCE({_ref(store, 'n', 'ZMODIFICATIONDATE1', '0.0')}, 0.0) DESC, n.Z_PK DESC
        """,
        (ENTITY["note"],),
    )
    prefix: list[dict] = []
    contains: list[dict] = []
    for row in rows:
        if not row["identifier"]:
            continue
        title = row["title"] or row["fallback"] or (first_line(row["snippet"]) if row["snippet"] else None) or "Untitled"
        folded = _fold(title)
        if needle and needle not in folded:
            continue
        bucket = prefix if folded.startswith(needle) else contains
        if len(bucket) < MENTION_NOTES:
            bucket.append(
                {
                    "type": "resource_link",
                    "uri": f"notesctl://note/{row['identifier']}",
                    "name": title,
                    "mimeType": "application/json",
                    "description": row["folder"] or "Notes",
                }
            )
        if len(prefix) >= MENTION_NOTES:
            break
    items = (prefix + contains)[:MENTION_NOTES]
    folders = []
    for folder in store.folders():
        if folder.get("kind") not in {"folder", "smartFolder"} or not folder.get("identifier"):
            continue
        if needle and needle not in _fold(str(folder.get("name") or "")):
            continue
        folders.append(
            {
                "type": "resource_link",
                "uri": f"notesctl://folder/{folder['identifier']}",
                "name": folder["name"],
                "mimeType": "application/json",
                "description": "Smart folder" if folder["kind"] == "smartFolder" else "Notes folder",
            }
        )
        if len(folders) >= MENTION_FOLDERS:
            break
    return {"items": items + folders}


# ── export ───────────────────────────────────────────────────────────────────


def _export(store: NotesStore, request: dict) -> dict:
    """Render notes with the ``export`` command's renderers or a Markdown template, for the plugin to save in Downloads."""

    fmt = _string(request, "format", max_length=16, choices={"markdown", "html", "json"})
    if ("identifiers" in request) == ("folderId" in request):
        raise WorkspaceError("export needs identifiers or folderId, not both")
    template = request.get("template")
    if template is not None and fmt != "markdown":
        raise WorkspaceError("Only Markdown exports use a template")
    if "identifiers" in request:
        references = _identifier_list(request, "identifiers", maximum=MAX_EXPORT_NOTES)
        notes = [_get_note(store, reference) for reference in references]
        title = notes[0]["title"] if len(notes) == 1 else "Notes Export"
    else:
        folder = _folder(store, _integer(request, "folderId", minimum=0, maximum=2**53))
        if folder["kind"] != "folder":
            raise WorkspaceError("Only a regular folder can be exported by folderId", code="unsupported_folder")
        scope = Scope(f"{_active(store)} AND {_ref(store, 'n', 'ZFOLDER')}=?", (folder["id"],))
        rows = _page(store, scope, sort="modified", position=Position(), limit=MAX_EXPORT_NOTES)
        notes = [store.get_note(int(row["Z_PK"])) for row in rows]
        title = folder["name"]
    if fmt == "markdown" and template is not None:
        # The plugin loaded and checked the template; check it again before rendering.
        from .template_render import render_template_export
        from .template_schema import TemplateValidationError, validate_template

        try:
            checked = validate_template(template)
        except TemplateValidationError as exc:
            raise WorkspaceError("The export template is invalid", code=exc.code) from exc
        # The plugin saves only the Markdown file, so leave attachment files out
        # rather than link to paths inside the Notes library.
        checked["assets"]["mode"] = "omit"
        content = render_template_export(store, notes, checked)["markdown"]
    elif fmt == "markdown":
        from .cli import render_markdown_export

        content = render_markdown_export(notes)
    elif fmt == "html":
        from .html_export import render_notes_html

        content = render_notes_html(notes, store=store, embed_assets=True, title=title)
    else:
        payload = {"format": "json", "count": len(notes), "notes": strip_host_paths(notes)}
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if len(content.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise WorkspaceError("This export is larger than 96 MiB; export fewer notes at a time.", code="export_too_large")
    return {"format": fmt, "count": len(notes), "title": title, "content": content}

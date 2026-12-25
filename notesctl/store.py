import base64
import hashlib
import json
import itertools
import math
import os
import re
import shutil
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .notes_proto import (
    ATTACHMENT_CHAR,
    INLINE_TOKEN_UTI_PREFIX,
    TABLE_UTI,
    DecodedNote,
    decode_note,
    html_rewrite_losses,
)
from .protobuf_text import DecodedNoteData, decode_note_data
from .runtime import resolve_store_path
from .search_query import ATTACHMENT_KIND_FACETS, NoteView, parse_query
from .table_decode import decode_table, table_to_markdown
from .word_count import count_words


APPLE_EPOCH = 978307200
APPLE_CHECKPOINT_PREFIX = "apple:"
CHANGE_CURSOR_PREFIX = "notesctl-changes-v1:"
# Notes' Core Data model makes lastViewedModificationDate non-optional and
# uses this 1983 value as its "never viewed" default. It is not user data.
LAST_VIEWED_UNSET = -541_228_980.0
REQUIRED_TABLES = {"ZICCLOUDSYNCINGOBJECT", "ZICNOTEDATA", "Z_PRIMARYKEY"}
REQUIRED_COLUMNS = {
    "ZICCLOUDSYNCINGOBJECT": {"Z_PK", "Z_ENT"},
    "ZICNOTEDATA": {"Z_PK"},
    "Z_PRIMARYKEY": {"Z_ENT"},
}
ENTITY = {
    "account": 14,
    "folder": 15,
    "note": 12,
    "attachment": 5,
    "inline_attachment": 9,
    "media": 11,
    "hashtag": 8,
}
HASHTAG_UTI = "com.apple.notes.inlinetextattachment.hashtag"
MENTION_UTI = "com.apple.notes.inlinetextattachment.mention"
# Note and section link chips: an inline attachment whose token is a Notes address.
NOTE_LINK_UTI = "com.apple.notes.inlinetextattachment.link"


def _inline_token_labels(
    token_metadata: dict[str, dict[str, str]],
    note_titles: dict[str, str] | None = None,
) -> dict[str, str]:
    """Map hashtag, mention, and link-chip token identifiers to the text a reader should see.

    Apple stores the visible text of an inline token on the inline attachment
    record, not in the note body, so ``show`` would otherwise render each one
    as ``[attachment]``. A whole-note link chip reads as its target's current
    title (``note_titles``, keyed by upper-case note UUID), the way Notes draws
    it; the stored text is only the title at the time the link was made.
    """
    labels: dict[str, str] = {}
    for identifier, entry in token_metadata.items():
        uti = str(entry.get("uti") or "")
        alt_text = str(entry.get("altText") or "").strip()
        token = str(entry.get("tokenContentIdentifier") or "")
        if uti == NOTE_LINK_UTI and token:
            alt_text = _note_link_title(token, alt_text, note_titles or {})
        elif uti not in (HASHTAG_UTI, MENTION_UTI, NOTE_LINK_UTI):
            continue
        if alt_text:
            labels[identifier] = alt_text
    return labels


def _inline_token_links(token_metadata: dict[str, dict[str, str]]) -> dict[str, str]:
    """Map each link-chip token identifier to the Notes address it opens."""
    return {
        identifier: str(entry["tokenContentIdentifier"])
        for identifier, entry in token_metadata.items()
        if entry.get("uti") == NOTE_LINK_UTI and entry.get("tokenContentIdentifier")
    }
LINK_UTIS = frozenset({"public.url", "com.apple.notes.inlinetextattachment.link"})
# ZACCOUNT, ZACCOUNT1 … ZACCOUNT8: the per-entity account foreign keys. The
# text column ZACCOUNTNAMEFORACCOUNTLISTSORTING deliberately does not match.
ACCOUNT_COLUMN_RE = re.compile(r"ZACCOUNT\d*")
ATTACHMENT_SECTION_NAMES = {
    1: "Photo&Video",
    2: "Drawing",
    3: "Map",
    4: "Website",
    5: "Audio",
    6: "Document",
    7: "Scan",
}
RELATIVE_DATE_NAMES = {
    0: "today",
    1: "yesterday",
    2: "last7Days",
    3: "last30Days",
    4: "last3Months",
    5: "last12Months",
}
CUSTOM_RELATIVE_DATE_UNITS = {
    0: "hours",
    1: "days",
    2: "weeks",
    3: "months",
    4: "years",
}
# What a note "looks like" when something visual has to stand in for it. Images
# come first; a scan or a drawing is the honest second choice, because a
# hand-drawn page is still the picture of that note.
VISUAL_ATTACHMENT_KINDS = ("image", "scan", "drawing")
# Image UTIs whose names do not contain "image".
IMAGE_UTIS = frozenset(
    {"public.tiff", "public.heif", "com.compuserve.gif", "org.webmproject.webp", "com.microsoft.bmp"}
)
# Rendered previews are usually extensionless (e.g.
# "<uuid>-1-1024x576-0"); when one does carry a suffix it is an image.
PREVIEW_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".heic", ".heif", ".gif", ".tiff", ".webp"})
PREVIEW_SIZE_RE = re.compile(r"(\d+)x(\d+)")
# A rendition is usually a directory bundle: <entry>/<n>_<uuid>/Preview.png.
PREVIEW_BUNDLE_FILENAME = "Preview.png"
MAX_PREVIEW_DIRECTORY_ENTRIES = 100_000
MAX_PREVIEW_BUNDLE_ENTRIES = 10_000
MAX_ATTACHMENT_TREE_NODES = 100_000


class NotesStoreError(RuntimeError):
    pass


class NotesStoreAccessError(NotesStoreError):
    """The current TCC-responsible process cannot open the Notes store."""

    pass


def apple_date(value: float | int | None) -> str | None:
    if value is None:
        return None
    try:
        # ``auto`` preserves display-level fractional seconds while keeping the
        # historical second-only representation for integral values. Python
        # datetimes stop at microseconds, so exact incremental reads use the
        # separate ``modifiedCheckpoint`` token emitted with each note.
        return datetime.fromtimestamp(float(value) + APPLE_EPOCH, timezone.utc).astimezone().isoformat(timespec="auto")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def apple_checkpoint(value: float | int | None) -> str | None:
    """Return a lossless, versionable checkpoint for one stored NSDate double."""
    try:
        raw = float(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None
    if raw is None or not math.isfinite(raw):
        return None
    return f"{APPLE_CHECKPOINT_PREFIX}{raw.hex()}"


def change_cursor(value: float | int | None, pk: int) -> str:
    """Return the incremental position of one note row: exact timestamp, then row id.

    A missing modification date sorts as Apple time zero, the same key the
    incremental query orders by.
    """
    try:
        raw = float(value) if value is not None else 0.0
    except (TypeError, ValueError, OverflowError):
        raw = 0.0
    return f"{CHANGE_CURSOR_PREFIX}{raw.hex()}:{int(pk)}"


def parse_change_cursor(value: str) -> tuple[float | None, int | None]:
    """Parse a ``--changed-after`` value into an exclusive (timestamp, row id) bound.

    ``start`` returns ``(None, None)``: no lower bound. A change cursor returns
    both parts; rows after it have a later timestamp, or the same timestamp and
    a larger row id. A ``modifiedCheckpoint`` or ISO-8601 value returns only a
    timestamp, and every row at exactly that timestamp is excluded, as with
    ``--since``.
    """
    text = str(value).strip()
    if text == "start":
        return None, None
    if text.startswith(CHANGE_CURSOR_PREFIX):
        timestamp_text, separator, pk_text = text[len(CHANGE_CURSOR_PREFIX) :].rpartition(":")
        try:
            if not separator or not pk_text.isdigit():
                raise ValueError
            timestamp = float.fromhex(timestamp_text)
            pk = int(pk_text)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid change cursor: {value!r}. Pass a changeCursor from a prior row unchanged") from exc
        if math.isnan(timestamp):
            raise ValueError(f"Invalid change cursor: {value!r}. Pass a changeCursor from a prior row unchanged")
        return timestamp, pk
    return parse_since(text), None


def parse_since(value: str) -> float:
    """Convert an exact Notes checkpoint or ISO-8601 value to Apple seconds.

    Naive inputs are interpreted as local time; timezone-aware inputs are
    honored as given.
    """
    text = str(value)
    if text.startswith(APPLE_CHECKPOINT_PREFIX):
        try:
            checkpoint = float.fromhex(text[len(APPLE_CHECKPOINT_PREFIX) :])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid Notes checkpoint: {value!r}") from exc
        if not math.isfinite(checkpoint):
            raise ValueError(f"Invalid Notes checkpoint: {value!r}")
        return checkpoint
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid since value: {value!r}. Use an ISO-8601 date or datetime, "
            "e.g. 2026-08-01 or 2026-08-01T09:30:00+02:00"
        ) from exc
    # datetime.timestamp() treats naive values as local time, which matches
    # how apple_date renders stored timestamps back out.
    return parsed.timestamp() - APPLE_EPOCH


@dataclass
class StoreStatus:
    path: Path
    exists: bool
    readable: bool
    schema_ok: bool
    tables: list[str]
    error: str | None = None

    def to_json(self) -> dict:
        return {
            "path": str(self.path),
            "exists": self.exists,
            "readable": self.readable,
            "schemaOk": self.schema_ok,
            "tables": self.tables,
            "error": self.error,
        }


class NotesStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or resolve_store_path()).expanduser()
        self.conn: sqlite3.Connection | None = None
        self._columns_cache: dict[str, set[str]] = {}
        self._shared_folder_cache: set[int] | None = None

    def __enter__(self) -> "NotesStore":
        self.open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def open(self) -> None:
        if not self.path.exists():
            raise NotesStoreError(f"Notes database not found: {self.path}")
        if not os.access(self.path, os.R_OK):
            raise NotesStoreAccessError(
                f"Notes database is not readable from this process: {self.path}"
            )
        uri = self.path.absolute().as_uri() + "?mode=ro"
        try:
            self.conn = sqlite3.connect(uri, uri=True)
            self.conn.row_factory = sqlite3.Row
            self.validate_schema()
        except NotesStoreError:
            self.close()
            raise
        except sqlite3.Error as exc:
            self.close()
            raise NotesStoreError(f"Unable to read Notes database: {exc}") from exc

    def close(self) -> None:
        if self.conn:
            self.conn.close()
            self.conn = None

    def status(self) -> StoreStatus:
        tables: list[str] = []
        error = None
        schema_ok = False
        readable = os.access(self.path, os.R_OK)
        if self.path.exists() and readable:
            try:
                conn = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True)
                try:
                    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    tables = sorted(row[0] for row in rows)
                    schema_ok = REQUIRED_TABLES.issubset(set(tables))
                    if schema_ok:
                        for table, required_columns in REQUIRED_COLUMNS.items():
                            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                            if not required_columns.issubset(columns):
                                schema_ok = False
                                break
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                error = str(exc)
        return StoreStatus(self.path, self.path.exists(), readable, schema_ok, tables, error)

    def validate_schema(self) -> None:
        assert self.conn is not None
        tables = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing = sorted(REQUIRED_TABLES - tables)
        if missing:
            raise NotesStoreError(f"Unsupported Notes schema; missing tables: {', '.join(missing)}")
        missing_columns = []
        for table, required_columns in REQUIRED_COLUMNS.items():
            columns = self._table_columns(table)
            missing_columns.extend(f"{table}.{column}" for column in sorted(required_columns - columns))
        if missing_columns:
            raise NotesStoreError(f"Unsupported Notes schema; missing columns: {', '.join(missing_columns)}")

    def _rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        assert self.conn is not None
        try:
            return list(self.conn.execute(sql, params))
        except (sqlite3.Error, OverflowError, ValueError) as exc:
            raise NotesStoreError(f"Unable to query Notes database: {exc}") from exc

    def _table_columns(self, table: str) -> set[str]:
        assert self.conn is not None
        if table not in self._columns_cache:
            self._columns_cache[table] = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        return self._columns_cache[table]

    def _column_ref(self, table: str, alias: str, column: str, default: str = "NULL") -> str:
        if column in self._table_columns(table):
            return f"{alias}.{column}" if alias else column
        return default

    def _object_ref(self, alias: str, column: str, default: str = "NULL") -> str:
        return self._column_ref("ZICCLOUDSYNCINGOBJECT", alias, column, default)

    def _data_ref(self, alias: str, column: str, default: str = "NULL") -> str:
        return self._column_ref("ZICNOTEDATA", alias, column, default)

    def _note_body_ref(self, note_alias: str = "n", data_alias: str = "d") -> str:
        """SQL for a note's compressed body, or NULL when the note is locked.

        A password-protected note's body is never read, so no listing,
        search, link scan, or export can decode it, whatever the row holds.
        """
        locked = self._object_ref(note_alias, "ZISPASSWORDPROTECTED", "0")
        body = self._data_ref(data_alias, "ZDATA")
        return f"CASE WHEN COALESCE({locked},0)=1 THEN NULL ELSE {body} END"

    def _attachment_lock_sql(self) -> tuple[str, str]:
        """Joins and a SQL test for an attachment ``att`` of a locked note.

        The query must already join ``att``'s own note as ``note``. A gallery
        child has no ZNOTE; it belongs to its parent attachment's note, so
        that parent and its note count too.
        """
        joins = f"""
            LEFT JOIN ZICCLOUDSYNCINGOBJECT lock_parent
                ON lock_parent.Z_PK={self._object_ref("att", "ZPARENTATTACHMENT")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT lock_note
                ON lock_note.Z_PK={self._object_ref("lock_parent", "ZNOTE")}"""
        test = " OR ".join(
            f"COALESCE({self._object_ref(alias, 'ZISPASSWORDPROTECTED', '0')},0)=1"
            for alias in ("note", "att", "lock_parent", "lock_note")
        )
        return joins, f"({test})"

    def _account_columns(self) -> list[str]:
        """Every ``ZACCOUNT``/``ZACCOUNT<n>`` foreign key on the object table.

        ZICCLOUDSYNCINGOBJECT is one Core Data class table, so each entity
        keeps its account reference in its *own* column: notes use ZACCOUNT7,
        folders ZACCOUNT8, attachments ZACCOUNT1 on this schema — and the
        numbering is not stable across macOS releases. Naming one column per
        entity is therefore a guess that silently resolves to NULL when Apple
        renumbers; callers COALESCE over all of them instead. The text column
        ZACCOUNTNAMEFORACCOUNTLISTSORTING is excluded: it is not a key.
        """
        columns = [
            column
            for column in self._table_columns("ZICCLOUDSYNCINGOBJECT")
            if ACCOUNT_COLUMN_RE.fullmatch(column)
        ]
        return sorted(columns, key=lambda column: int(column[len("ZACCOUNT"):] or 0))

    def _account_ref(self, *aliases: str) -> str:
        """SQL for the first populated account key across ``aliases``.

        Alias order is preference order: an attachment's own account key wins,
        and its note's stands in when the row does not carry one.
        """
        refs = [f"{alias}.{column}" for alias in aliases for column in self._account_columns()]
        if not refs:
            return "NULL"
        if len(refs) == 1:
            return refs[0]
        return f"COALESCE({', '.join(refs)})"

    def sole_account_identifier(self) -> str | None:
        """The account identifier when the library has exactly one account.

        Last resort for a row whose account key is missing entirely: with one
        account there is nothing to get wrong, and asset paths hang off the
        account directory.
        """
        cached = getattr(self, "_sole_account_cache", ...)
        if cached is not ...:
            return cached
        accounts = self.accounts()
        identifier = accounts[0]["identifier"] if len(accounts) == 1 else None
        self._sole_account_cache = identifier
        return identifier

    def _select_object_col(self, alias: str, column: str, default: str = "NULL", output: str | None = None) -> str:
        return f"{self._object_ref(alias, column, default)} AS {output or column}"

    def _not_deleted(self, alias: str) -> str:
        return f"COALESCE({self._object_ref(alias, 'ZMARKEDFORDELETION', '0')},0)=0"

    def _top_level_attachment(self, alias: str = "att") -> str:
        """SQL predicate for attachment rows Notes.app presents as objects.

        Child rows back galleries, recordings, and other containers. Counting
        the parent and its children reports one recording twice and a gallery
        once more than its visible items, while ``attachments()`` deliberately
        hides those children. Keep list metadata on the same logical surface.
        """
        if "ZPARENTATTACHMENT" not in self._table_columns("ZICCLOUDSYNCINGOBJECT"):
            return "1=1"
        return f"{alias}.ZPARENTATTACHMENT IS NULL"

    def _active_note(self, note_alias: str = "n", folder_alias: str = "f") -> str:
        """SQL predicate for notes visible outside Notes.app's Recently Deleted.

        A note with no folder is not one of them. Such rows exist in quantity
        on a real library — a live account carried 104 folderless
        ``ZISSYSTEMPAPER`` rows with null titles — and every check here passes
        them by accident, because a missing folder join makes each folder
        column NULL and every COALESCE default benign. They are invisible in
        Notes.app, so they are invisible here.
        """
        folder_type = self._object_ref(folder_alias, "ZFOLDERTYPE", "0")
        return (
            f"{self._not_deleted(note_alias)} "
            f"AND {self._not_deleted(folder_alias)} "
            f"AND {self._object_ref(note_alias, 'ZFOLDER')} IS NOT NULL "
            f"AND COALESCE({folder_type},0)<>1"
        )

    def _note_shown_in_notes(self, note_alias: str = "n", *, include_quick_notes: bool = False) -> str:
        """SQL predicate for notes that Notes.app itself lists.

        Mirrors NotesShared's ``predicateForVisibleNotes...``: Notes hides
        notes still waiting for their first iCloud download, Quick Notes
        (outside the Quick Notes view), Math Notes, and call recordings.
        Combine it with ``_active_note``, which handles deletion and folders.
        """
        host = self._object_ref(note_alias, "ZHOSTAPPLICATIONIDENTIFIER")
        quick = "" if include_quick_notes else f" AND COALESCE({self._object_ref(note_alias, 'ZISSYSTEMPAPER', '0')},0)=0"
        return (
            f"COALESCE({self._object_ref(note_alias, 'ZNEEDSINITIALFETCHFROMCLOUD', '0')},0)=0{quick} "
            f"AND ({host} IS NULL OR {host} NOT IN "
            "('com.apple.greyparrot','com.apple.calculator','com.apple.mobilephone'))"
        )

    def _shared_folders(self) -> set[int]:
        """Folders shared via iCloud: their own share, or a shared ancestor's."""
        if self._shared_folder_cache is None:
            rows = self._rows(
                f"""
                SELECT f.Z_PK, {self._object_ref("f", "ZPARENT")} AS parent,
                       {self._object_ref("f", "ZSERVERSHAREDATA")} IS NOT NULL AS own_share
                FROM ZICCLOUDSYNCINGOBJECT f WHERE f.Z_ENT=?
                """,
                (ENTITY["folder"],),
            )
            parents = {row["Z_PK"]: row["parent"] for row in rows}
            shared = {row["Z_PK"] for row in rows if row["own_share"]}
            result: set[int] = set()
            for folder_id in parents:
                seen: set[int] = set()
                current: int | None = folder_id
                while current is not None and current not in seen:
                    if current in shared or current in result:
                        result.add(folder_id)
                        break
                    seen.add(current)
                    current = parents.get(current)
            self._shared_folder_cache = result
        return self._shared_folder_cache

    def _note_is_shared(self, row: sqlite3.Row) -> bool:
        """A note is shared on its own or because its folder is shared, as in Notes."""
        keys = row.keys()
        if "ZISSHARED" in keys and row["ZISSHARED"]:
            return True
        if "note_share" in keys and row["note_share"]:
            return True
        return row["ZFOLDER"] in self._shared_folders() if "ZFOLDER" in keys else False

    def _note_select_columns(self, *, include_data: bool = True) -> str:
        """Skip compressed bodies when the caller needs only note metadata."""
        return f"""
                   n.Z_PK,
                   {self._select_object_col("n", "ZIDENTIFIER")},
                   {self._select_object_col("n", "ZFOLDER")},
                   {self._account_ref("n")} AS ZACCOUNT7,
                   {self._select_object_col("n", "ZCREATIONDATE3")},
                   {self._select_object_col("n", "ZMODIFICATIONDATE1", "0")},
                   {self._select_object_col("n", "ZISPINNED", "0")},
                   {self._select_object_col("n", "ZHASCHECKLIST", "0")},
                   {self._select_object_col("n", "ZHASEMPHASIS", "0")},
                   {self._select_object_col("n", "ZISSYSTEMPAPER", "0")},
                   {self._select_object_col("n", "ZMARKEDFORDELETION", "0")},
                   {self._select_object_col("n", "ZISPASSWORDPROTECTED", "0")},
                   {self._select_object_col("n", "ZISSHARED", "0")},
                   {self._object_ref("n", "ZSERVERSHAREDATA")} IS NOT NULL AS note_share,
                   {self._select_object_col("n", "ZNEEDSTOBEFETCHEDFROMCLOUD", "0")},
                   {self._select_object_col("n", "ZNEEDSINITIALFETCHFROMCLOUD", "0")},
                   {self._select_object_col("n", "ZLASTVIEWEDMODIFICATIONDATE")},
                   {self._select_object_col("n", "ZTITLE1")},
                   {self._select_object_col("n", "ZFALLBACKTITLE")},
                   {self._select_object_col("n", "ZSNIPPET")},
                   {self._select_object_col("n", "ZNOTEDATA")},
                   {self._object_ref("f", "ZTITLE2")} AS folder_title,
                   {self._object_ref("f", "ZIDENTIFIER")} AS folder_identifier,
                   {self._object_ref("f", "ZFOLDERTYPE", "0")} AS folder_type,
                   COALESCE({self._object_ref("account", "ZNAME")}, {self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")}) AS account_name,
                   {self._object_ref("account", "ZIDENTIFIER")} AS account_identifier,
                   {self._note_body_ref() if include_data else "NULL"} AS note_data
        """

    def accounts(self) -> list[dict]:
        name_expr = self._object_ref("account", "ZNAME")
        sort_name_expr = self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")
        deleted_expr = self._not_deleted("account")
        rows = self._rows(
            f"""
            SELECT account.Z_PK,
                   {self._select_object_col("account", "ZIDENTIFIER")},
                   {self._select_object_col("account", "ZNAME")},
                   {self._select_object_col("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")}
            FROM ZICCLOUDSYNCINGOBJECT account
            WHERE account.Z_ENT=? AND {deleted_expr}
            ORDER BY COALESCE({name_expr}, {sort_name_expr}, {self._object_ref("account", "ZIDENTIFIER")}, account.Z_PK)
            """,
            (ENTITY["account"],),
        )
        return [
            {
                "id": row["Z_PK"],
                "identifier": row["ZIDENTIFIER"],
                "name": row["ZNAME"] or row["ZACCOUNTNAMEFORACCOUNTLISTSORTING"] or "iCloud",
            }
            for row in rows
        ]

    def folders(self, include_deleted: bool = False) -> list[dict]:
        """Folders as Notes.app lists them, with Notes.app's note counts.

        Like NotesShared's ``predicateForVisibleFolders``, this leaves out
        folders still waiting for their first iCloud download (placeholders
        that read "New Folder" and hold nothing) and hidden note containers
        (folder type 3). ``noteCount`` counts the notes Notes itself shows:
        Quick Notes count only in Recently Deleted.
        ``include_deleted`` returns every folder row.
        """
        folder_deleted_expr = self._not_deleted("f")
        folder_shown_expr = (
            f"COALESCE({self._object_ref('f', 'ZNEEDSINITIALFETCHFROMCLOUD', '0')},0)=0 "
            f"AND COALESCE({self._object_ref('f', 'ZFOLDERTYPE', '0')},0)<>3"
        )
        note_deleted_expr = self._not_deleted("note")
        folder_type_expr = self._object_ref("f", "ZFOLDERTYPE", "CAST(0 AS INTEGER)")
        folder_title_expr = self._object_ref("f", "ZTITLE2")
        rows = self._rows(
            f"""
            SELECT f.Z_PK,
                   {self._select_object_col("f", "ZIDENTIFIER")},
                   {self._select_object_col("f", "ZTITLE2")},
                   {self._select_object_col("f", "ZPARENT")},
                   {self._account_ref("f")} AS ZACCOUNT8,
                   {self._select_object_col("f", "ZFOLDERTYPE", "0")},
                   {self._select_object_col("f", "ZSMARTFOLDERQUERYJSON")},
                   {self._object_ref("parent", "ZTITLE2")} AS parent_title,
                   {self._object_ref("parent", "ZIDENTIFIER")} AS parent_identifier,
                   COALESCE({self._object_ref("account", "ZNAME")}, {self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")}) AS account_name,
                   {self._object_ref("account", "ZIDENTIFIER")} AS account_identifier,
                   COUNT(note.Z_PK) AS note_count
            FROM ZICCLOUDSYNCINGOBJECT f
            LEFT JOIN ZICCLOUDSYNCINGOBJECT parent ON parent.Z_PK={self._object_ref("f", "ZPARENT")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("f")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT note ON {self._object_ref("note", "ZFOLDER")} = f.Z_PK
                AND note.Z_ENT=?
                AND {note_deleted_expr}
                AND {self._note_shown_in_notes("note", include_quick_notes=True)}
                AND (COALESCE({folder_type_expr},0)=1 OR COALESCE({self._object_ref("note", "ZISSYSTEMPAPER", "0")},0)=0)
            WHERE f.Z_ENT=? AND (? OR ({folder_deleted_expr} AND {folder_shown_expr}))
            GROUP BY f.Z_PK
            ORDER BY {folder_type_expr}, COALESCE({folder_title_expr}, {self._object_ref("f", "ZIDENTIFIER")}, f.Z_PK)
            """,
            (ENTITY["note"], ENTITY["folder"], 1 if include_deleted else 0),
        )
        folders = [self._folder_from_row(row) for row in rows]
        paths = self._folder_paths(folders)
        shared = self._shared_folders()
        for folder in folders:
            folder["path"] = paths.get(folder["id"], folder["name"])
            folder["isShared"] = folder["id"] in shared
        return folders

    def folder_tree(self, include_deleted: bool = False) -> list[dict]:
        flat = self.folders(include_deleted=include_deleted)
        nodes = {folder["id"]: {**folder, "children": []} for folder in flat}
        # A malformed store can hold a self-parented folder or an A -> B -> A
        # loop, which no root reaches. Those folders become roots instead of
        # vanishing from the tree with everything below them.
        parents = {
            folder["id"]: folder["parentId"]
            for folder in flat
            if folder["parentId"] in nodes and folder["parentId"] != folder["id"]
        }
        cycle_ids = _parent_cycle_members(parents)
        roots: list[dict] = []
        for folder in flat:
            node = nodes[folder["id"]]
            if folder["id"] in parents and folder["id"] not in cycle_ids:
                nodes[folder["parentId"]]["children"].append(node)
            else:
                roots.append(node)
        return roots

    def _folder_paths(self, folders: list[dict]) -> dict[int, str]:
        by_id = {folder["id"]: folder for folder in folders}
        paths: dict[int, str] = {}

        def path_for(folder_id: int) -> str:
            # Iterative walk up the parent chain (no recursion) with a cycle guard,
            # so deep or cyclic folder trees can't blow the stack.
            chain: list[str] = []
            seen: set[int] = set()
            current = folder_id
            while current in by_id and current not in seen:
                seen.add(current)
                folder = by_id[current]
                chain.append(folder["name"])
                parent_id = folder["parentId"]
                if not parent_id or parent_id == current or parent_id not in by_id:
                    break
                if parent_id in paths:
                    chain.append(paths[parent_id])
                    break
                current = parent_id
            return "/".join(reversed(chain))

        for folder_id in by_id:
            paths[folder_id] = path_for(folder_id)
        return paths

    def _folder_from_row(self, row: sqlite3.Row) -> dict:
        kind = "folder"
        if row["ZFOLDERTYPE"] == 1:
            kind = "trash"
        elif row["ZFOLDERTYPE"] == 2:
            kind = "smartFolder"
        query = None
        decoded_query: dict[str, Any] = {"match": "all", "filters": []}
        if row["ZSMARTFOLDERQUERYJSON"]:
            try:
                query = json.loads(row["ZSMARTFOLDERQUERYJSON"])
                decoded_query = self.decode_smart_query(
                    query, account_id=row["ZACCOUNT8"]
                )
            except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                query = row["ZSMARTFOLDERQUERYJSON"]
                decoded_query = {"match": "all", "filters": [{"raw": query}]}
        folder = {
            "id": row["Z_PK"],
            "identifier": row["ZIDENTIFIER"],
            "name": row["ZTITLE2"] or "Untitled",
            "kind": kind,
            "folderType": row["ZFOLDERTYPE"],
            "parentId": row["ZPARENT"],
            "parent": row["parent_title"],
            # Stable identifiers for the rmfolder / smart-folder guards; the
            # numeric parentId / accountId above are Core Data row keys.
            "parentIdentifier": row["parent_identifier"],
            "accountId": row["ZACCOUNT8"],
            "account": row["account_name"] or "iCloud",
            "accountIdentifier": row["account_identifier"],
            "noteCount": row["note_count"],
            "smartQuery": query,
            "match": decoded_query["match"],
            "filters": decoded_query["filters"],
        }
        return folder

    def decode_smart_query(
        self, query_json: Any, *, account_id: int | None = None
    ) -> dict:
        if query_json is None:
            return {"match": "all", "filters": []}
        if isinstance(query_json, str):
            try:
                query_json = json.loads(query_json)
            except json.JSONDecodeError:
                return {"match": "all", "filters": [{"raw": query_json}]}
        if not isinstance(query_json, dict):
            return {"match": "all", "filters": [{"raw": query_json}]}

        type_obj = query_json.get("type")
        if not isinstance(type_obj, dict):
            return {"match": "all", "filters": []}

        inner_clauses: list[Any] = []
        outer_and = type_obj.get("and")
        if isinstance(outer_and, list):
            for clause in outer_and:
                if isinstance(clause, dict) and "deleted" in clause:
                    continue
                inner_clauses.append(clause)
        else:
            inner_clauses = [type_obj]

        match = "all"
        filters: list[dict] = []
        if len(inner_clauses) == 1 and isinstance(inner_clauses[0], dict):
            inner = inner_clauses[0]
            if "and" in inner:
                match = "all"
                filters = self._decode_smart_clauses(
                    inner["and"], account_id=account_id
                )
            elif "or" in inner:
                match = "any"
                filters = self._decode_smart_clauses(
                    inner["or"], account_id=account_id
                )
            elif "not" in inner and isinstance(inner["not"], dict):
                not_inner = inner["not"]
                if "or" in not_inner:
                    match = "none"
                    filters = self._decode_smart_clauses(
                        not_inner["or"], excluded=True, account_id=account_id
                    )
                else:
                    filters = self._decode_smart_clauses(
                        [not_inner], excluded=True, account_id=account_id
                    )
            else:
                filters = self._decode_smart_clauses(
                    [inner], account_id=account_id
                )
        elif inner_clauses:
            match = "all"
            for clause in inner_clauses:
                filters.extend(
                    self._decode_smart_clauses(
                        [clause], account_id=account_id
                    )
                )
        return {"match": match, "filters": filters}

    def _decode_smart_clauses(
        self,
        clauses: Any,
        *,
        excluded: bool = False,
        depth: int = 0,
        account_id: int | None = None,
    ) -> list[dict]:
        if depth > 40:
            return [{"raw": clauses}]
        if not isinstance(clauses, list):
            return self._decode_smart_clauses(
                [clauses],
                excluded=excluded,
                depth=depth,
                account_id=account_id,
            )
        filters: list[dict] = []
        for clause in clauses:
            filters.extend(
                self._decode_smart_clause(
                    clause,
                    excluded=excluded,
                    depth=depth + 1,
                    account_id=account_id,
                )
            )
        return filters

    def _decode_smart_clause(
        self,
        clause: Any,
        *,
        excluded: bool = False,
        depth: int = 0,
        account_id: int | None = None,
    ) -> list[dict]:
        if depth > 40:
            return [{"raw": clause}]
        if not isinstance(clause, dict):
            return [{"raw": clause}]
        if "not" in clause and isinstance(clause["not"], dict):
            not_inner = clause["not"]
            if "or" in not_inner:
                return self._decode_smart_clauses(
                    not_inner["or"],
                    excluded=True,
                    depth=depth + 1,
                    account_id=account_id,
                )
            return self._decode_smart_clauses(
                [not_inner],
                excluded=True,
                depth=depth + 1,
                account_id=account_id,
            )
        if "or" in clause and len(clause) == 1:
            entries = self._decode_smart_clauses(
                clause["or"],
                excluded=excluded,
                depth=depth + 1,
                account_id=account_id,
            )
            if self._smart_tag_filter_tree(clause):
                for entry in entries:
                    if entry.get("type") in {"tag", "tagged"}:
                        entry.setdefault("tagMatch", "any")
            return entries
        if "and" in clause and len(clause) == 1:
            entries = self._decode_smart_clauses(
                clause["and"],
                excluded=excluded,
                depth=depth + 1,
                account_id=account_id,
            )
            if self._smart_tag_filter_tree(clause):
                for entry in entries:
                    if entry.get("type") in {"tag", "tagged"}:
                        entry.setdefault("tagMatch", "all")
            return entries

        folder_names = self._folder_name_by_identifier()
        filters: list[dict] = []
        for key, value in clause.items():
            entry = self._map_smart_filter(
                key, value, folder_names, account_id=account_id
            )
            if entry is None:
                filters.append({"raw": {key: value}})
                continue
            if excluded:
                entry["excluded"] = True
            if entry.get("type") != "deleted":
                filters.append(entry)
        return filters

    @classmethod
    def _smart_tag_filter_tree(cls, node: Any, *, depth: int = 0) -> bool:
        if depth > 40:
            return False
        if isinstance(node, list):
            return bool(node) and all(
                cls._smart_tag_filter_tree(item, depth=depth + 1) for item in node
            )
        if not isinstance(node, dict) or not node:
            return False
        for key, value in node.items():
            if key in {"tag", "tagged", "deleted"}:
                continue
            if key in {"and", "or", "not"} and cls._smart_tag_filter_tree(
                value, depth=depth + 1
            ):
                continue
            return False
        return True

    def _folder_name_by_identifier(self) -> dict[str, str]:
        cache = getattr(self, "_folder_name_cache", None)
        if cache is not None:
            return cache
        rows = self._rows(
            f"""
            SELECT {self._object_ref("f", "ZIDENTIFIER")} AS identifier,
                   {self._object_ref("f", "ZTITLE2")} AS title
            FROM ZICCLOUDSYNCINGOBJECT f
            WHERE f.Z_ENT=?
            """,
            (ENTITY["folder"],),
        )
        self._folder_name_cache = {
            row["identifier"]: row["title"] or "Untitled"
            for row in rows
            if row["identifier"]
        }
        return self._folder_name_cache

    def _smart_tag_name(
        self, standardized: str, account_id: int | None
    ) -> str | None:
        cache = getattr(self, "_smart_tag_name_cache", None)
        if cache is None:
            rows = self._rows(
                f"""
                SELECT {self._account_ref("tag")} AS account_id,
                       {self._object_ref("tag", "ZSTANDARDIZEDCONTENT")} AS standardized,
                       {self._object_ref("tag", "ZDISPLAYTEXT")} AS display_text
                FROM ZICCLOUDSYNCINGOBJECT tag
                WHERE tag.Z_ENT=? AND {self._not_deleted("tag")}
                """,
                (ENTITY["hashtag"],),
            )
            cache = {
                (row["account_id"], str(row["standardized"])): row["display_text"]
                for row in rows
                if row["standardized"] and row["display_text"]
            }
            self._smart_tag_name_cache = cache
        if account_id is not None:
            return cache.get((account_id, standardized))
        matches = {
            name
            for (candidate_account, candidate), name in cache.items()
            if candidate == standardized and candidate_account is not None
        }
        return next(iter(matches)) if len(matches) == 1 else None

    def _map_smart_filter(
        self,
        key: str,
        value: Any,
        folder_names: dict[str, str],
        *,
        account_id: int | None = None,
    ) -> dict | None:
        if key == "checklist":
            return {"type": "checklist", "value": bool(value)}
        if key == "checklistInProgress":
            return {"type": "checklistInProgress", "value": bool(value)}
        if key == "checklistCompleted":
            return {"type": "checklistCompleted", "value": bool(value)}
        if key == "attachment":
            return {"type": "attachment", "value": bool(value)}
        if key == "attachmentSection":
            try:
                section = int(value)
            except (TypeError, ValueError):
                return {"type": "attachmentSection", "raw": value}
            return {"type": "attachmentSection", "value": section, "name": ATTACHMENT_SECTION_NAMES.get(section, f"section{section}")}
        if key == "pinned":
            return {"type": "pinned", "value": bool(value)}
        if key == "systemPaper":
            return {"type": "quickNotes", "value": bool(value)}
        if key == "passwordProtected":
            return {"type": "locked", "value": bool(value)}
        if key == "shared":
            return {"type": "shared", "value": bool(value)}
        if key == "mention":
            return {"type": "mention", "value": bool(value)}
        if key == "sharedParticipant":
            return {"type": "sharedParticipant", "value": str(value)}
        if key == "mentionParticipant":
            return {"type": "mentionParticipant", "value": str(value)}
        if key == "tagged":
            return {"type": "tagged", "value": bool(value)}
        if key == "deleted":
            return {"type": "deleted", "value": bool(value)}
        if key == "tag":
            standardized = str(value)
            entry = {"type": "tag", "value": standardized}
            name = self._smart_tag_name(standardized, account_id)
            if name:
                entry["name"] = name
            return entry
        if key == "folder":
            folder_id = str(value)
            entry: dict[str, Any] = {"type": "folder", "value": folder_id}
            if folder_id in folder_names:
                entry["name"] = folder_names[folder_id]
            return entry
        if key in ("creationDateRelativeRange", "modificationDateRelativeRange"):
            if isinstance(value, dict):
                try:
                    range_type = int(value.get("type", 0))
                except (TypeError, ValueError):
                    return {"type": key, "raw": value}
                if range_type == 6:
                    try:
                        amount = int(value["customAmount"])
                        unit = int(value["customUnit"])
                    except (KeyError, TypeError, ValueError):
                        return {"type": key, "raw": value}
                    return {
                        "type": key,
                        "value": "custom",
                        "rangeType": 6,
                        "customAmount": amount,
                        "customUnit": unit,
                        "customUnitName": CUSTOM_RELATIVE_DATE_UNITS.get(
                            unit, f"unit{unit}"
                        ),
                    }
                return {
                    "type": key,
                    "value": RELATIVE_DATE_NAMES.get(range_type, f"type{range_type}"),
                    "rangeType": range_type,
                }
            return {"type": key, "value": value}
        if key in ("creationDateRange", "modificationDateRange"):
            if isinstance(value, dict):
                return {
                    "type": key,
                    "from": apple_date(value.get("fromDate")),
                    "to": apple_date(value.get("toDate")),
                }
            return {"type": key, "value": value}
        return None

    def resolve_folder(self, name_or_id: str | None) -> dict | None:
        """Find one folder by exact name, exact identifier, numeric id, or case-insensitive name, in that order."""
        if not name_or_id:
            return None
        folders = self.folders()
        exact = [folder for folder in folders if folder["name"] == name_or_id]
        by_identifier = [folder for folder in folders if folder.get("identifier") == name_or_id]
        if exact:
            matches = exact
        elif by_identifier:
            matches = by_identifier
        elif name_or_id.isdigit():
            matches = [folder for folder in folders if folder["id"] == int(name_or_id)]
        else:
            matches = [folder for folder in folders if folder["name"].casefold() == name_or_id.casefold()]
        if not matches:
            raise NotesStoreError(f"No Notes folder found: {name_or_id}")
        if len(matches) > 1:
            ids = ", ".join(f'{folder["name"]} ({folder["id"]})' for folder in matches)
            raise NotesStoreError(f"Ambiguous folder target: {name_or_id}. Pass the numeric folder ID to --folder. Matches: {ids}")
        return matches[0]

    def notes(
        self,
        limit: int = 25,
        folder: str | None = None,
        include_deleted: bool = False,
        *,
        since: "str | datetime | None" = None,
        changed_after: str | None = None,
        word_counts: bool = False,
    ) -> list[dict]:
        """List notes by modification date.

        The default lists newest first. ``changed_after`` switches to
        incremental order: oldest first by exact stored timestamp, then row id,
        strictly after the bound that ``parse_change_cursor`` reads, with a
        ``changeCursor`` on every row. Passing the last row's cursor back
        reaches every row of an unchanged store in pages of ``limit``, even
        when many rows share a timestamp.

        ``word_counts=True`` decodes each row's body so results carry
        ``wordCount``/``charCount`` and a decoded ``bodyPreview``. That is one
        gunzip plus a protobuf scan per note, so it stays opt-in and the
        default listing path never pays for it.
        """
        if since is not None and changed_after is not None:
            raise ValueError("Use either since or changed_after, not both")
        folder_row = self.resolve_folder(folder) if folder else None
        folder_ref = self._object_ref("n", "ZFOLDER")
        params: list[Any] = [ENTITY["note"]]
        folder_clause = ""
        if folder_row:
            folder_clause = f"AND {folder_ref}=?"
            params.append(folder_row["id"])
        deleted_clause = "" if include_deleted else f"AND {self._active_note('n', 'f')}"
        modified = self._object_ref("n", "ZMODIFICATIONDATE1", "CAST(0 AS REAL)")
        since_clause = ""
        order = f"{modified} DESC"
        if since is not None:
            since_clause = f"AND {modified} > ?"
            params.append(parse_since(since))
        elif changed_after is not None:
            timestamp, after_pk = parse_change_cursor(changed_after)
            key = f"COALESCE({modified}, 0.0)"
            if timestamp is not None and after_pk is None:
                since_clause = f"AND {key} > ?"
                params.append(timestamp)
            elif timestamp is not None:
                since_clause = f"AND ({key} > ? OR ({key} = ? AND n.Z_PK > ?))"
                params.extend([timestamp, timestamp, after_pk])
            order = f"{key} ASC, n.Z_PK ASC"
        params.append(limit)
        rows = self._rows(
            f"""
            SELECT {self._note_select_columns(include_data=word_counts)},
                   COUNT(att.Z_PK) AS attachment_count
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={folder_ref}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("n")}
            LEFT JOIN ZICNOTEDATA d ON d.Z_PK={self._object_ref("n", "ZNOTEDATA")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT att ON {self._object_ref("att", "ZNOTE")} = n.Z_PK
                AND att.Z_ENT=?
                AND {self._not_deleted("att")}
                AND {self._top_level_attachment("att")}
            WHERE n.Z_ENT=? {deleted_clause} {folder_clause} {since_clause}
            GROUP BY n.Z_PK
            ORDER BY {order}
            LIMIT ?
            """,
            (ENTITY["attachment"], *params),
        )
        notes = [self._note_from_row(row, include_body=False, decode_body=word_counts) for row in rows]
        if changed_after is not None:
            for note, row in zip(notes, rows):
                note["changeCursor"] = change_cursor(row["ZMODIFICATIONDATE1"], row["Z_PK"])
        return notes

    def pinned(self, limit: int = 100, *, word_counts: bool = False) -> list[dict]:
        rows = self._note_rows(
            f"""
            AND COALESCE({self._object_ref('n', 'ZISPINNED', '0')},0)=1
            AND {self._active_note('n', 'f')}
            AND COALESCE({self._object_ref('n', 'ZNEEDSTOBEFETCHEDFROMCLOUD', '0')},0)=0
            AND COALESCE({self._object_ref('n', 'ZNEEDSINITIALFETCHFROMCLOUD', '0')},0)=0
            """,
            (limit,),
            include_data=word_counts,
        )
        return [self._note_from_row(row, include_body=False, decode_body=word_counts) for row in rows]

    def quick_notes(self, limit: int = 100, *, word_counts: bool = False) -> list[dict]:
        rows = self._note_rows(
            f"""
            AND COALESCE({self._object_ref('n', 'ZISSYSTEMPAPER', '0')},0)=1
            AND {self._active_note('n', 'f')}
            """,
            (limit,),
            include_data=word_counts,
        )
        return [self._note_from_row(row, include_body=False, decode_body=word_counts) for row in rows]

    def trash(self, limit: int = 100, include_tombstoned: bool = False) -> list[dict]:
        folder_type_expr = self._object_ref("f", "ZFOLDERTYPE", "0")
        marked_expr = self._object_ref("n", "ZMARKEDFORDELETION", "0")
        if include_tombstoned:
            where_extra = f"""
            AND (
                COALESCE({folder_type_expr},0)=1
                OR COALESCE({marked_expr},0)=1
            )
            """
        else:
            where_extra = f"""
            AND COALESCE({folder_type_expr},0)=1
            AND COALESCE({marked_expr},0)=0
            """
        rows = self._note_rows(where_extra, (limit,), include_data=False)
        notes = []
        for row in rows:
            note = self._note_from_row(row, include_body=False, decode_body=False)
            note["deleted"] = bool(row["ZMARKEDFORDELETION"]) or int(row["folder_type"] or 0) == 1
            note["folder"] = row["folder_title"]
            if include_tombstoned:
                note["tombstoned"] = bool(row["ZMARKEDFORDELETION"])
            notes.append(note)
        return notes

    def locked_notes(self) -> list[dict]:
        """Every password-protected note, including trashed and folderless ones.

        The missing deletion and folder guards here are deliberate, not an
        oversight to repair: a locked note is the one row whose *existence* is
        the answer. Someone asking what is password-protected is inventorying
        material they cannot read, often to find something they have lost, and a
        note that has been trashed or has fallen out of its folder is exactly the
        one worth surfacing. Every other listing hides those rows because they
        are noise; here they are the point. A caller can still tell which is
        which: rows carry `folder`, so a trashed note names Recently Deleted and
        a folderless one reports none.
        """
        password_hint_expr = self._object_ref("n", "ZPASSWORDHINT")
        rows = self._rows(
            f"""
            SELECT n.Z_PK,
                   {self._select_object_col("n", "ZIDENTIFIER")},
                   {self._select_object_col("n", "ZFOLDER")},
                   {self._account_ref("n")} AS ZACCOUNT7,
                   {self._select_object_col("n", "ZCREATIONDATE3")},
                   {self._select_object_col("n", "ZMODIFICATIONDATE1", "0")},
                   {self._select_object_col("n", "ZISPINNED", "0")},
                   {self._select_object_col("n", "ZHASCHECKLIST", "0")},
                   {self._select_object_col("n", "ZHASEMPHASIS", "0")},
                   {self._select_object_col("n", "ZISSYSTEMPAPER", "0")},
                   {self._select_object_col("n", "ZMARKEDFORDELETION", "0")},
                   {self._select_object_col("n", "ZISPASSWORDPROTECTED", "0")},
                   {self._select_object_col("n", "ZISSHARED", "0")},
                   {self._select_object_col("n", "ZNEEDSTOBEFETCHEDFROMCLOUD", "0")},
                   {self._select_object_col("n", "ZNEEDSINITIALFETCHFROMCLOUD", "0")},
                   {self._select_object_col("n", "ZLASTVIEWEDMODIFICATIONDATE")},
                   {self._select_object_col("n", "ZTITLE1")},
                   {self._select_object_col("n", "ZFALLBACKTITLE")},
                   {self._select_object_col("n", "ZSNIPPET")},
                   {password_hint_expr} AS password_hint,
                   {self._object_ref("f", "ZTITLE2")} AS folder_title,
                   {self._object_ref("f", "ZIDENTIFIER")} AS folder_identifier,
                   {self._object_ref("f", "ZFOLDERTYPE", "0")} AS folder_type,
                   COALESCE({self._object_ref("account", "ZNAME")}, {self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")}) AS account_name,
                   0 AS attachment_count,
                   NULL AS note_data
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={self._object_ref("n", "ZFOLDER")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("n")}
            WHERE n.Z_ENT=? AND COALESCE({self._object_ref("n", "ZISPASSWORDPROTECTED", "0")},0)=1
            ORDER BY {self._object_ref("n", "ZMODIFICATIONDATE1", "CAST(0 AS REAL)")} DESC
            """,
            (ENTITY["note"],),
        )
        notes = []
        for row in rows:
            note = self._note_from_row(row, include_body=False, decode_body=False)
            note["isLocked"] = True
            if row["password_hint"]:
                note["passwordHint"] = row["password_hint"]
            notes.append(note)
        return notes

    def note_links(self, note_id: int | str, *, decoded: DecodedNote | None = None) -> list[dict]:
        note_pk = self._resolve_note_pk(note_id)
        if note_pk is None:
            return []
        links: list[dict] = []
        seen: set[tuple[str, str]] = set()

        if decoded is None:
            rows = self._rows(
                f"""
                SELECT {self._note_body_ref()} AS note_data
                FROM ZICCLOUDSYNCINGOBJECT n
                LEFT JOIN ZICNOTEDATA d ON d.Z_PK={self._object_ref("n", "ZNOTEDATA")}
                WHERE n.Z_PK=?
                LIMIT 1
                """,
                (note_pk,),
            )
            decoded = decode_note(rows[0]["note_data"] if rows else None)
        for link in decoded.links:
            url = link.get("url") or ""
            title = link.get("text") or url
            key = (url, "inline")
            if url and key not in seen:
                seen.add(key)
                links.append({"url": url, "title": title, "kind": "inline"})

        uti_placeholders = ", ".join("?" for _ in LINK_UTIS)
        att_rows = self._rows(
            f"""
            SELECT att.Z_PK AS attachment_id,
                   {self._object_ref("att", "ZIDENTIFIER")} AS attachment_identifier,
                   {self._object_ref("att", "ZURLSTRING")} AS url,
                   {self._object_ref("att", "ZTITLE1")} AS title,
                   {self._object_ref("att", "ZFILENAME")} AS filename,
                   {self._object_ref("att", "ZTYPEUTI")} AS uti,
                   {self._object_ref("account", "ZIDENTIFIER")} AS account_identifier
            FROM ZICCLOUDSYNCINGOBJECT att
            LEFT JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={self._object_ref("att", "ZNOTE")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("att", "note")}
            WHERE att.Z_ENT=? AND {self._object_ref("att", "ZNOTE")}=?
              AND {self._not_deleted("att")}
              AND (
                    {self._object_ref("att", "ZURLSTRING")} IS NOT NULL
                    OR {self._object_ref("att", "ZTYPEUTI")} IN ({uti_placeholders})
                  )
            """,
            (ENTITY["attachment"], note_pk, *LINK_UTIS),
        )
        store_dir = self.path.parent
        for row in att_rows:
            url = row["url"] or ""
            if not url:
                continue
            title = row["title"] or row["filename"] or url
            key = (url, "card")
            if key not in seen:
                seen.add(key)
                previews = preview_asset_paths(
                    store_dir,
                    row["account_identifier"] or self.sole_account_identifier(),
                    row["attachment_identifier"],
                )
                links.append(
                    {
                        "url": url,
                        "title": title,
                        "kind": "card",
                        "attachmentId": row["attachment_id"],
                        "previewPath": next((str(path) for path in previews if path.is_file()), None),
                    }
                )

        # Inline note/section links (macOS 27 "Copy Link to Note/Section"):
        # stored as inline text attachments with an applenotes:// token.
        inline_rows = self._rows(
            f"""
            SELECT {self._object_ref("a", "ZALTTEXT")} AS alt,
                   {self._object_ref("a", "ZTOKENCONTENTIDENTIFIER")} AS token
            FROM ZICCLOUDSYNCINGOBJECT a
            WHERE a.Z_ENT=? AND {self._object_ref("a", "ZNOTE1")}=?
              AND {self._object_ref("a", "ZTYPEUTI1")}=?
              AND {self._not_deleted("a")}
            """,
            (ENTITY["inline_attachment"], note_pk, NOTE_LINK_UTI),
        )
        titles = self._linked_note_titles(row["token"] for row in inline_rows)
        for row in inline_rows:
            token = row["token"] or ""
            if not token:
                continue
            entry = _note_link_entry(token, row["alt"], titles)
            key = (token, entry["kind"])
            if key in seen:
                continue
            seen.add(key)
            links.append(entry)
        return links

    def account_links(
        self,
        account: str | None = None,
        folder: str | None = None,
        include_inline: bool = False,
    ) -> list[dict]:
        folder_row = self.resolve_folder(folder) if folder else None
        accounts = self.accounts()
        accounts_by_id = {int(item["id"]): item for item in accounts}
        account_ids: set[int] | None = None
        if account:
            account_ids = {
                int(item["id"])
                for item in accounts
                if item["name"] == account or item["identifier"] == account
            }
            if not account_ids:
                return []
        account_clause = ""
        folder_clause = ""
        account_params: list[Any] = []
        folder_params: list[Any] = []
        if account_ids is not None:
            account_placeholders = ", ".join("?" for _ in account_ids)
            account_clause = (
                f"AND {self._account_ref('att', 'note')} IN ({account_placeholders})"
            )
            account_params.extend(sorted(account_ids))
        if folder_row:
            folder_clause = f"AND {self._object_ref('note', 'ZFOLDER')}=?"
            folder_params.append(folder_row["id"])

        uti_placeholders = ", ".join("?" for _ in LINK_UTIS)
        # Placeholder order follows the SQL: entity IDs, UTIs, account, folder.
        params: list[Any] = [
            ENTITY["attachment"],
            ENTITY["note"],
            *LINK_UTIS,
            *account_params,
            *folder_params,
        ]
        rows = self._rows(
            f"""
            SELECT {self._object_ref("att", "ZURLSTRING")} AS url,
                   {self._object_ref("att", "ZTITLE1")} AS title,
                   {self._object_ref("att", "ZFILENAME")} AS filename,
                   note.Z_PK AS note_id,
                   {self._object_ref("note", "ZIDENTIFIER")} AS note_identifier,
                   {self._object_ref("note", "ZTITLE1")} AS note_title,
                   {self._object_ref("note", "ZFALLBACKTITLE")} AS note_fallback_title,
                   {self._object_ref("note", "ZCREATIONDATE3")} AS created,
                   {self._object_ref("f", "ZTITLE2")} AS folder_title,
                   COALESCE({self._object_ref("account", "ZNAME")}, {self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")}) AS account_name,
                   {self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")} AS account_sort_name,
                   {self._object_ref("account", "ZIDENTIFIER")} AS account_identifier
            FROM ZICCLOUDSYNCINGOBJECT att
            JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={self._object_ref("att", "ZNOTE")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={self._object_ref("note", "ZFOLDER")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("att", "note")}
            WHERE att.Z_ENT=? AND note.Z_ENT=? AND {self._not_deleted("att")}
              AND {self._active_note("note", "f")}
              AND (
                    {self._object_ref("att", "ZURLSTRING")} IS NOT NULL
                    OR {self._object_ref("att", "ZTYPEUTI")} IN ({uti_placeholders})
                  )
              {account_clause} {folder_clause}
            ORDER BY att.Z_PK DESC
            """,
            tuple(params),
        )
        links: list[dict] = []
        seen: set[tuple[str, str, int]] = set()
        for row in rows:
            url = row["url"] or ""
            if not url:
                continue
            title = row["title"] or row["filename"] or url
            key = (url, title, row["note_id"])
            if key in seen:
                continue
            seen.add(key)
            links.append(
                {
                    "url": url,
                    "title": title,
                    "kind": "card",
                    "noteId": row["note_id"],
                    "noteIdentifier": row["note_identifier"],
                    "noteTitle": row["note_title"] or row["note_fallback_title"] or "Untitled",
                    "folder": row["folder_title"],
                    "account": row["account_name"] or row["account_sort_name"] or "iCloud",
                    "accountIdentifier": row["account_identifier"],
                    "created": apple_date(row["created"]),
                }
            )
        note_account_clause = ""
        if account_ids is not None:
            note_account_clause = (
                f"AND {self._account_ref('note')} IN ({account_placeholders})"
            )
        links.extend(
            self._account_note_links(
                note_account_clause, folder_clause, (*account_params, *folder_params)
            )
        )

        if include_inline:
            # Scope the SQL itself: filtering the library's newest notes after
            # the row limit silently missed older notes in the folder or
            # account. A scoped scan reads every note in scope; only the
            # unscoped library-wide scan keeps its 500-note cap.
            inline_clause = f"AND {self._active_note('n', 'f')}"
            inline_params: list[Any] = []
            if folder_row:
                inline_clause += f" AND {self._object_ref('n', 'ZFOLDER')}=?"
                inline_params.append(folder_row["id"])
            if account_ids is not None:
                inline_clause += f" AND {self._account_ref('n')} IN ({', '.join('?' for _ in account_ids)})"
                inline_params.extend(sorted(account_ids))
            scoped = folder_row is not None or account_ids is not None
            note_rows = self._note_rows(inline_clause, (*inline_params, -1 if scoped else 500))
            for row in note_rows:
                if not row["note_data"]:
                    continue
                decoded = decode_note(row["note_data"])
                for link in decoded.links:
                    url = link.get("url") or ""
                    if not url:
                        continue
                    title = link.get("text") or url
                    key = (url, title, row["Z_PK"])
                    if key in seen:
                        continue
                    seen.add(key)
                    account_info = accounts_by_id.get(row["ZACCOUNT7"])
                    links.append(
                        {
                            "url": url,
                            "title": title,
                            "kind": "inline",
                            "noteId": row["Z_PK"],
                            "noteIdentifier": row["ZIDENTIFIER"],
                            "noteTitle": row["ZTITLE1"] or row["ZFALLBACKTITLE"] or title,
                            "folder": row["folder_title"],
                            "account": (
                                account_info["name"]
                                if account_info is not None
                                else row["account_name"] or "iCloud"
                            ),
                            "accountIdentifier": (
                                account_info["identifier"] if account_info is not None else None
                            ),
                            "created": apple_date(row["ZCREATIONDATE3"]),
                        }
                    )
        return links

    def _account_note_links(
        self, account_clause: str, folder_clause: str, params: tuple[Any, ...]
    ) -> list[dict]:
        """Note and section link chips in active notes, newest first.

        These are inline attachments, a different record type from link cards,
        so the card query never sees them.
        """
        if not {"ZNOTE1", "ZTYPEUTI1", "ZTOKENCONTENTIDENTIFIER"} <= self._table_columns(
            "ZICCLOUDSYNCINGOBJECT"
        ):
            return []
        rows = self._rows(
            f"""
            SELECT {self._object_ref("att", "ZALTTEXT")} AS alt,
                   {self._object_ref("att", "ZTOKENCONTENTIDENTIFIER")} AS token,
                   note.Z_PK AS note_id,
                   {self._object_ref("note", "ZIDENTIFIER")} AS note_identifier,
                   {self._object_ref("note", "ZTITLE1")} AS note_title,
                   {self._object_ref("note", "ZFALLBACKTITLE")} AS note_fallback_title,
                   {self._object_ref("note", "ZCREATIONDATE3")} AS created,
                   {self._object_ref("f", "ZTITLE2")} AS folder_title,
                   COALESCE({self._object_ref("account", "ZNAME")}, {self._object_ref("account", "ZACCOUNTNAMEFORACCOUNTLISTSORTING")}) AS account_name,
                   {self._object_ref("account", "ZIDENTIFIER")} AS account_identifier
            FROM ZICCLOUDSYNCINGOBJECT att
            JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={self._object_ref("att", "ZNOTE1")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={self._object_ref("note", "ZFOLDER")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("note")}
            WHERE att.Z_ENT=? AND note.Z_ENT=? AND {self._object_ref("att", "ZTYPEUTI1")}=?
              AND {self._not_deleted("att")}
              AND {self._active_note("note", "f")}
              {account_clause} {folder_clause}
            ORDER BY att.Z_PK DESC
            """,
            (ENTITY["inline_attachment"], ENTITY["note"], NOTE_LINK_UTI, *params),
        )
        links: list[dict] = []
        seen: set[tuple[str, int]] = set()
        titles = self._linked_note_titles(row["token"] for row in rows)
        for row in rows:
            token = row["token"] or ""
            if not token or (token, row["note_id"]) in seen:
                continue
            seen.add((token, row["note_id"]))
            links.append(
                {
                    **_note_link_entry(token, row["alt"], titles),
                    "noteId": row["note_id"],
                    "noteIdentifier": row["note_identifier"],
                    "noteTitle": row["note_title"] or row["note_fallback_title"] or "Untitled",
                    "folder": row["folder_title"],
                    "account": row["account_name"] or "iCloud",
                    "accountIdentifier": row["account_identifier"],
                    "created": apple_date(row["created"]),
                }
            )
        return links

    def smart_folders(self) -> list[dict]:
        return [folder for folder in self.folders() if folder["kind"] == "smartFolder"]

    def _note_rows(
        self, extra_clause: str, extra_params: tuple[Any, ...], *, include_data: bool = True
    ) -> list[sqlite3.Row]:
        folder_ref = self._object_ref("n", "ZFOLDER")
        return self._rows(
            f"""
            SELECT {self._note_select_columns(include_data=include_data)},
                   COUNT(att.Z_PK) AS attachment_count
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={folder_ref}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("n")}
            LEFT JOIN ZICNOTEDATA d ON d.Z_PK={self._object_ref("n", "ZNOTEDATA")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT att ON {self._object_ref("att", "ZNOTE")} = n.Z_PK
                AND att.Z_ENT=?
                AND {self._not_deleted("att")}
                AND {self._top_level_attachment("att")}
            WHERE n.Z_ENT=? {extra_clause}
            GROUP BY n.Z_PK
            ORDER BY {self._object_ref("n", "ZMODIFICATIONDATE1", "CAST(0 AS REAL)")} DESC
            LIMIT ?
            """,
            (ENTITY["attachment"], ENTITY["note"], *extra_params),
        )

    @staticmethod
    def _body_is_known(row: sqlite3.Row) -> bool:
        """Whether an empty decode means an empty note rather than unknown text."""
        keys = row.keys()
        if "ZISPASSWORDPROTECTED" in keys and bool(row["ZISPASSWORDPROTECTED"]):
            return False
        return not any(
            bool(row[key])
            for key in ("ZNEEDSTOBEFETCHEDFROMCLOUD", "ZNEEDSINITIALFETCHFROMCLOUD")
            if key in keys
        )

    def _note_from_row(
        self,
        row: sqlite3.Row,
        include_body: bool,
        decode_body: bool = True,
        decoded: DecodedNoteData | None = None,
    ) -> dict:
        body_decoded = decoded is not None or decode_body or include_body
        if decoded is None and body_decoded:
            decoded = decode_note_data(row["note_data"], strings=include_body)
        body = decoded.text if decoded else ""
        # ZTITLE1 is Notes' authoritative computed title; prefer it so list views
        # (recent/notes/folders) match `show`, which decodes the body. Fall back to
        # ZFALLBACKTITLE, decoded first line, snippet, then Untitled.
        title_source = "title"
        title = row["ZTITLE1"]
        if title and decoded:
            title = complete_cut_off_title(title, body)
        if not title:
            title = row["ZFALLBACKTITLE"]
            title_source = "fallback"
        if not title and body:
            title = first_line(body)
            title_source = "decoded"
        if not title and row["ZSNIPPET"]:
            title = first_line(row["ZSNIPPET"])
            title_source = "snippet"
        if not title:
            title = "Untitled"
            title_source = "missing"
        folder_keys = row.keys()
        folder_identifier = row["folder_identifier"] if "folder_identifier" in folder_keys else None
        note = {
            "id": row["Z_PK"],
            "identifier": row["ZIDENTIFIER"],
            "title": title,
            "titleSource": title_source,
            "folderId": row["ZFOLDER"],
            "folder": row["folder_title"],
            "folderIdentifier": folder_identifier,
            "accountId": row["ZACCOUNT7"],
            "account": row["account_name"] or "iCloud",
            "created": apple_date(row["ZCREATIONDATE3"]),
            "modified": apple_date(row["ZMODIFICATIONDATE1"]),
            "modifiedCheckpoint": apple_checkpoint(row["ZMODIFICATIONDATE1"]),
            "pinned": bool(row["ZISPINNED"]),
            "hasChecklist": bool(row["ZHASCHECKLIST"]),
            "hasEmphasis": bool(row["ZHASEMPHASIS"]),
            "isSystemPaper": bool(row["ZISSYSTEMPAPER"]),
            "attachmentCount": row["attachment_count"],
            "bodyPreview": preview(body or row["ZSNIPPET"] or ""),
            "textDecoded": bool(body),
        }
        self._enrich_note_metadata(
            note,
            row,
            # Counts skip attachment glyphs, which ``body`` shows as "[attachment]".
            decoded.search_text if decoded else "",
            body_decoded=body_decoded,
            # A body that failed to decode has unknown length, not zero.
            body_known=self._body_is_known(row) and not (decoded and decoded.decode_failed),
        )
        if include_body:
            note["body"] = body
            note["decodedStrings"] = decoded.strings if decoded else []
        return note

    def _enrich_note_metadata(
        self,
        note: dict,
        row: sqlite3.Row,
        body: str = "",
        *,
        body_decoded: bool = False,
        body_known: bool = True,
    ) -> None:
        identifier = row["ZIDENTIFIER"]
        if identifier:
            note["deepLink"] = f"applenotes://showNote?identifier={identifier}"
        if "ZISSHARED" in row.keys() or "note_share" in row.keys():
            note["isShared"] = self._note_is_shared(row)
        if "ZISPASSWORDPROTECTED" in row.keys():
            note["isLocked"] = bool(row["ZISPASSWORDPROTECTED"])
        if "ZLASTVIEWEDMODIFICATIONDATE" in row.keys():
            raw_last_viewed = row["ZLASTVIEWEDMODIFICATIONDATE"]
            try:
                normalized_last_viewed = (
                    float(raw_last_viewed) if raw_last_viewed is not None else None
                )
            except (TypeError, ValueError, OverflowError):
                normalized_last_viewed = None
            note["lastViewed"] = (
                None
                if normalized_last_viewed is None
                or not math.isfinite(normalized_last_viewed)
                or normalized_last_viewed == LAST_VIEWED_UNSET
                else apple_date(normalized_last_viewed)
            )
        if body_decoded:
            note["charCount"] = len(body) if body_known else None
            note["wordCount"] = count_words(body) if body_known else None

    def get_note(self, note_id: int | str) -> dict:
        folder_ref = self._object_ref("n", "ZFOLDER")
        rows = self._rows(
            f"""
            SELECT {self._note_select_columns()},
                   COUNT(att.Z_PK) AS attachment_count
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={folder_ref}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("n")}
            LEFT JOIN ZICNOTEDATA d ON d.Z_PK={self._object_ref("n", "ZNOTEDATA")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT att ON {self._object_ref("att", "ZNOTE")} = n.Z_PK
                AND att.Z_ENT=?
                AND {self._not_deleted("att")}
                AND {self._top_level_attachment("att")}
            WHERE n.Z_ENT=? AND n.Z_PK=?
            GROUP BY n.Z_PK
            LIMIT 1
            """,
            (ENTITY["attachment"], ENTITY["note"], self._resolve_note_pk(note_id) or -1),
        )
        if not rows:
            raise NotesStoreError(f"No active note found: {note_id}")
        token_metadata = self._inline_token_metadata(int(rows[0]["Z_PK"]))
        token_labels = _inline_token_labels(
            token_metadata,
            self._linked_note_titles(
                entry.get("tokenContentIdentifier")
                for entry in token_metadata.values()
                if entry.get("uti") == NOTE_LINK_UTI
            ),
        )
        attachments = self._note_attachments(int(rows[0]["Z_PK"]))
        decoded = decode_note(
            rows[0]["note_data"],
            token_labels=token_labels,
            token_links=_inline_token_links(token_metadata),
            tables={
                str(item["identifier"]).casefold(): table_to_markdown(
                    decode_table(self.attachment_mergeable_data(item["id"])) or {}
                )
                for item in attachments
                if item.get("uti") == TABLE_UTI and item.get("identifier")
            },
        )
        note = self._note_from_row(
            rows[0], include_body=True,
            decoded=decode_note_data(rows[0]["note_data"], note=decoded, strings=True),
        )
        note["blocks"] = decoded.blocks
        token_runs: list[dict] = []
        for raw_token in decoded.token_runs:
            token = dict(raw_token)
            identifier = str(token.get("identifier") or "").casefold()
            if identifier and identifier in token_metadata:
                token.update(token_metadata[identifier])
            # What the reader shows; altText stays the stored text.
            if identifier in token_labels:
                token["displayText"] = token_labels[identifier]
            token_runs.append(token)
        note["tokenRuns"] = token_runs
        note["links"] = self.note_links(note["id"], decoded=decoded)
        note["markdown"] = decoded.markdown
        note["tags"] = self.note_tags(note["id"])
        note["attachments"] = attachments
        # Derived from data this call already decoded and fetched: free here,
        # and the reason these fields live on `show`/get_note rather than on
        # list rows, which never decode a body.
        total, done = checklist_counts(decoded.blocks)
        note["checklistTotal"] = total
        note["checklistDone"] = done
        note["hasDrawing"] = has_drawing(note["attachments"])
        note["firstImage"] = select_first_image(decoded.attachment_identifiers, note["attachments"])
        return note

    def first_image(self, note_id: int | str) -> dict | None:
        """Return the note's lead visual, or ``None`` when it has none.

        See :func:`select_first_image` for the ordering rules. Raises
        :class:`NotesStoreError` when the note itself cannot be found, so a
        missing note never reads as "this note has no image".
        """
        note_pk = self._resolve_note_pk(note_id)
        if note_pk is None:
            raise NotesStoreError(f"No active note found: {note_id}")
        rows = self._rows(
            f"""
            SELECT {self._note_body_ref()} AS note_data
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICNOTEDATA d ON d.Z_PK={self._object_ref("n", "ZNOTEDATA")}
            WHERE n.Z_PK=?
            LIMIT 1
            """,
            (note_pk,),
        )
        note_data = rows[0]["note_data"] if rows else None
        identifiers = decode_note(note_data).attachment_identifiers if note_data else []
        return select_first_image(identifiers, self._note_attachments(note_pk))

    def _linked_note_titles(self, tokens: Iterable[str | None]) -> dict[str, str]:
        """Current titles of the active notes these note-link tokens point to, by upper-case UUID."""
        targets = {
            str(_parse_note_link_token(str(token or "")).get("targetNote") or "").upper()
            for token in tokens
        }
        targets.discard("")
        if not targets:
            return {}
        ordered = sorted(targets)
        identifier = self._object_ref("n", "ZIDENTIFIER")
        rows = self._rows(
            f"""
            SELECT {identifier} AS identifier,
                   COALESCE({self._object_ref("n", "ZTITLE1")}, {self._object_ref("n", "ZFALLBACKTITLE")}) AS title
            FROM ZICCLOUDSYNCINGOBJECT n
            WHERE n.Z_ENT=? AND {self._not_deleted("n")}
              AND UPPER({identifier}) IN ({", ".join("?" for _ in ordered)})
            """,
            (ENTITY["note"], *ordered),
        )
        return {str(row["identifier"]).upper(): str(row["title"]) for row in rows if row["title"]}

    def _inline_token_metadata(self, note_pk: int) -> dict[str, dict[str, str]]:
        """Return display text and payload for protobuf inline-token runs.

        The body protobuf stores only a token row's UUID and UTI. User-visible
        hashtag/mention text and Notes-link targets live on the corresponding
        inline-attachment Core Data row.
        """

        columns = self._table_columns("ZICCLOUDSYNCINGOBJECT")
        if not {"ZNOTE1", "ZTYPEUTI1", "ZIDENTIFIER"}.issubset(columns):
            return {}
        rows = self._rows(
            f"""
            SELECT {self._object_ref("token", "ZIDENTIFIER")} AS identifier,
                   {self._object_ref("token", "ZTYPEUTI1")} AS uti,
                   {self._object_ref("token", "ZALTTEXT")} AS alt_text,
                   {self._object_ref("token", "ZTOKENCONTENTIDENTIFIER")} AS token_content_identifier
            FROM ZICCLOUDSYNCINGOBJECT token
            WHERE token.Z_ENT=?
              AND {self._object_ref("token", "ZNOTE1")}=?
              AND {self._object_ref("token", "ZTYPEUTI1")} LIKE ?
              AND {self._not_deleted("token")}
            ORDER BY token.Z_PK
            """,
            (ENTITY["inline_attachment"], note_pk, f"{INLINE_TOKEN_UTI_PREFIX}%"),
        )
        metadata: dict[str, dict[str, str]] = {}
        for row in rows:
            identifier = str(row["identifier"] or "")
            if not identifier:
                continue
            entry = {"uti": str(row["uti"] or "")}
            if row["alt_text"] is not None:
                entry["altText"] = str(row["alt_text"])
            if row["token_content_identifier"] is not None:
                entry["tokenContentIdentifier"] = str(row["token_content_identifier"])
            metadata[identifier.casefold()] = entry
        return metadata

    def note_tags(self, note_id: int | str) -> list[str]:
        """The note's native tags. Plain "#word" text is not a tag, in Notes or here."""
        note_pk = self._resolve_note_pk(note_id)
        if note_pk is None:
            return []
        return self._tags_from_inline_hashtags(note_pk)

    def _resolve_note_pk(self, note_id: int | str) -> int | None:
        """The active note with this numeric id or identifier.

        An exact match wins. Otherwise one identifier that differs only in case
        matches, since a link can spell the UUID in another case than the store.
        """
        identifier = self._object_ref("n", "ZIDENTIFIER")
        active = f"n.Z_ENT=? AND {self._not_deleted('n')}"
        rows = self._rows(
            f"SELECT n.Z_PK FROM ZICCLOUDSYNCINGOBJECT n WHERE {active} AND (n.Z_PK=? OR {identifier}=?) LIMIT 1",
            (ENTITY["note"], int(note_id) if str(note_id).isdigit() else -1, str(note_id)),
        )
        if not rows:
            rows = self._rows(
                f"SELECT n.Z_PK FROM ZICCLOUDSYNCINGOBJECT n WHERE {active} AND UPPER({identifier})=UPPER(?) LIMIT 2",
                (ENTITY["note"], str(note_id)),
            )
            if len(rows) != 1:
                return None
        return int(rows[0]["Z_PK"])

    def _tags_from_inline_hashtags(self, note_pk: int) -> list[str]:
        if "ZNOTE1" not in self._table_columns("ZICCLOUDSYNCINGOBJECT"):
            return []
        uti_expr = self._object_ref("tag", "ZTYPEUTI1")
        alt_expr = self._object_ref("tag", "ZALTTEXT")
        token_expr = self._object_ref("tag", "ZTOKENCONTENTIDENTIFIER")
        rows = self._rows(
            f"""
            SELECT {alt_expr} AS alt_text,
                   {token_expr} AS token
            FROM ZICCLOUDSYNCINGOBJECT tag
            WHERE {self._object_ref("tag", "ZNOTE1")}=?
              AND {uti_expr}=?
              AND {self._not_deleted("tag")}
            ORDER BY tag.Z_PK
            """,
            (note_pk, HASHTAG_UTI),
        )
        if not rows:
            return []
        known = self._known_tag_names()
        tags: list[str] = []
        seen: set[str] = set()
        for row in rows:
            display = row["alt_text"] or ""
            if display.startswith("#"):
                display = display[1:]
            if not display and row["token"]:
                display = known.get(str(row["token"]).casefold(), row["token"])
            normalized = display.casefold()
            if display and normalized not in seen:
                seen.add(normalized)
                tags.append(display)
        return tags

    def _known_tag_names(self) -> dict[str, str]:
        known: dict[str, str] = {}
        for tag in self.tags():
            name = tag.get("name") or ""
            if not name:
                continue
            known[name.casefold()] = name
            standardized = tag.get("standardized")
            if standardized:
                known[str(standardized).casefold()] = name
        return known

    def find_notes_by_exact_title(
        self,
        title: str,
        *,
        folder: str | None = None,
        limit: int = 25,
        scan_limit: int = 10_000,
    ) -> list[dict]:
        """Return active notes whose displayed title equals ``title``.

        This is intentionally separate from the query language: human-facing
        note resolution needs literal titles, including punctuation that would
        otherwise need query escaping.
        """
        wanted = str(title).strip().casefold()
        if not wanted or limit <= 0 or scan_limit <= 0:
            return []
        folder_row = self.resolve_folder(folder) if folder else None
        clause = f"AND {self._active_note('n', 'f')}"
        params: tuple[Any, ...] = ()
        if folder_row:
            # Scope the SQL before the scan cap: filtering the library's newest
            # rows afterwards missed older notes in the folder.
            clause += f" AND {self._object_ref('n', 'ZFOLDER')}=?"
            params = (folder_row["id"],)
        rows = self._note_rows(clause, (*params, scan_limit))
        matches: list[dict] = []
        for row in rows:
            # A cut-off ZTITLE1 stands for the body's first line. Decode only
            # those candidates, and only when the wanted title could match;
            # the cut-off form that list views show still resolves too.
            stored = row["ZTITLE1"]
            decode = is_cut_off_title(stored) and wanted.startswith(stored[:-1].casefold())
            note = self._note_from_row(row, include_body=False, decode_body=decode)
            titles = {str(note["title"]).strip().casefold()}
            if decode:
                titles.add(stored.strip().casefold())
                # Decoded for the title alone; keep the list-row shape.
                note.pop("wordCount", None)
                note.pop("charCount", None)
            if wanted not in titles:
                continue
            note.pop("decodedStrings", None)
            matches.append(note)
            if len(matches) >= limit:
                break
        return matches

    DEFAULT_QUERY_SCAN = 5000
    MAX_SEARCH_SCAN = 10000

    def search(
        self, query: str, limit: int = 25, folder: str | None = None,
        *, word_counts: bool = False, scan_limit: int = 500,
    ) -> list[dict]:
        """Keep the historical list API; the CLI also exposes its coverage report."""
        return self.search_report(
            query, limit=limit, folder=folder, word_counts=word_counts,
            scan_limit=scan_limit,
        )["notes"]

    def search_query(
        self, query: str, limit: int = 25, scan_limit: int | None = None,
        folder: str | None = None, *, word_counts: bool = False,
    ) -> list[dict]:
        """Evaluate Boolean syntax with lazy body/attachment decoding."""
        return self.search_report(
            query, structured=True, limit=limit, scan_limit=scan_limit,
            folder=folder, word_counts=word_counts,
        )["notes"]

    def search_report(
        self, query: str, *, structured: bool = False, limit: int = 25,
        scan_limit: int | None = None, folder: str | None = None,
        word_counts: bool = False,
    ) -> dict:
        """Report the exact local search coverage from one SQLite read snapshot.

        Folder scoping precedes the scan cap. A result cap stops evaluation, so
        unexamined candidates are disclosed rather than claimed as nonmatches.
        Neither an exhausted scan nor a decoded title proves every body is on disk.
        """
        node = parse_query(query) if structured else None
        cap = self.DEFAULT_QUERY_SCAN if scan_limit is None else scan_limit
        if isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= self.MAX_SEARCH_SCAN:
            raise ValueError(f"scan limit must be between 0 and {self.MAX_SEARCH_SCAN}")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("result limit must be a non-negative integer")
        lowered = query.casefold()
        assert self.conn is not None
        # The savepoint is read-only and nests safely inside a caller's read transaction.
        self.conn.execute("SAVEPOINT notesctl_search")
        try:
            folder_row = self.resolve_folder(folder) if folder else None
            clause = f"AND {self._active_note('n', 'f')}"
            params: tuple = ()
            if folder_row:
                clause += f" AND {self._object_ref('n', 'ZFOLDER')}=?"
                params = (folder_row["id"],)
            total = self._rows(
                f"SELECT COUNT(*) AS count FROM ZICCLOUDSYNCINGOBJECT n "
                f"LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={self._object_ref('n', 'ZFOLDER')} "
                f"WHERE n.Z_ENT=? {clause}", (ENTITY["note"], *params),
            )[0]["count"]
            rows = self._note_rows(clause, (*params, cap)) if cap and limit else []
            matches: list[dict] = []
            scanned = unavailable = 0
            for row in rows:
                scanned += 1
                unavailable += not self._body_is_known(row)
                if node is not None:
                    if not node.evaluate(self._note_view(row)):
                        continue
                    note = self._note_from_row(row, include_body=False, decode_body=word_counts)
                else:
                    decoded = decode_note_data(row["note_data"])
                    note = self._note_from_row(row, include_body=True, decoded=decoded)
                    matched_in = []
                    if lowered in note["title"].casefold():
                        matched_in.append("title")
                    # The note's own text, not its "[attachment]" placeholders.
                    if lowered in decoded.search_text.casefold():
                        matched_in.append("body")
                    if not matched_in:
                        continue
                    note.pop("body", None)
                    if not word_counts:
                        note.pop("wordCount", None)
                        note.pop("charCount", None)
                    note["matchedIn"] = matched_in
                note.pop("decodedStrings", None)
                matches.append(note)
                if len(matches) >= limit:
                    break
            complete = scanned == total
            reason = "complete" if complete else "result_limit" if len(matches) >= limit else "scan_limit"
            coverage = {
                "candidateNotes": total, "scannedNotes": scanned,
                "unexaminedNotes": total - scanned, "returnedNotes": len(matches),
                "scanLimit": cap, "resultLimit": limit, "scanComplete": complete,
                "stopReason": reason, "bodyUnavailableNotes": unavailable,
                "scope": "active-local-notes", "order": "modified-descending",
            }
            warnings = []
            if not complete:
                warnings.append(
                    f"Search examined {scanned} of {total} local candidates ({reason}); "
                    "unexamined notes may contain matches. Increase --limit or --scan-limit/--all."
                )
            if unavailable:
                warnings.append(f"{unavailable} examined note bodies are locked or not fully downloaded.")
            return {"status": "ok", "notes": matches, "coverage": coverage, "warnings": warnings}
        finally:
            self.conn.execute("RELEASE notesctl_search")

    def _note_view(self, row: sqlite3.Row) -> "NoteView":
        """Build a note view whose costly fields load only when evaluated."""
        pk = row["Z_PK"]
        note_data = row["note_data"]
        body_known = self._body_is_known(row)
        decoded_cache: DecodedNote | None = None

        def decoded() -> DecodedNote:
            nonlocal decoded_cache
            if decoded_cache is None:
                decoded_cache = decode_note(note_data)
            return decoded_cache

        def decoded_body() -> str:
            # Text predicates and word counts skip attachment glyphs, which the
            # display text spells "[attachment]".
            note = decoded()
            return note.text.replace(ATTACHMENT_CHAR, "").strip() if note.plain_text else ""

        def title() -> str:
            stored = row["ZTITLE1"]
            if is_cut_off_title(stored):
                stored = complete_cut_off_title(stored, decoded().plain_text)
            return (
                stored
                or row["ZFALLBACKTITLE"]
                or first_line(decoded().plain_text)
                or (first_line(row["ZSNIPPET"]) if row["ZSNIPPET"] else None)
                or ""
            )

        # Facets need only types, including child, orphan, and cyclic rows.
        # Asset discovery and tree construction belong to attachment reads.
        att_cache: dict[str, list[dict]] = {}

        def atts() -> list[dict]:
            if "v" not in att_cache:
                rows = self._rows(
                    f"""
                    SELECT {self._object_ref("att", "ZTYPEUTI")} AS uti
                    FROM ZICCLOUDSYNCINGOBJECT att
                    WHERE att.Z_ENT=? AND {self._not_deleted("att")}
                      AND {self._object_ref("att", "ZNOTE")}=?
                    LIMIT ?
                    """,
                    (ENTITY["attachment"], pk, MAX_ATTACHMENT_TREE_NODES + 1),
                )
                if len(rows) > MAX_ATTACHMENT_TREE_NODES:
                    raise NotesStoreError(
                        f"Attachment tree exceeds the {MAX_ATTACHMENT_TREE_NODES}-node limit"
                    )
                att_cache["v"] = [
                    {"uti": item["uti"], "kind": classify_attachment_kind(item["uti"])}
                    for item in rows
                ]
            return att_cache["v"]

        providers: dict[str, object] = {
            "title": title,
            "body": decoded_body,
            "folder": row["folder_title"] or "",
            "folder_identifier": row["folder_identifier"] or "",
            "account": row["account_name"] or "iCloud",
            "account_identifier": row["account_identifier"] or "",
            "tags": lambda: self.note_tags(pk),
            "pinned": bool(row["ZISPINNED"]),
            "locked": bool(row["ZISPASSWORDPROTECTED"]) if "ZISPASSWORDPROTECTED" in row.keys() else False,
            "has_checklist": bool(row["ZHASCHECKLIST"]),
            "has_attachment": lambda: bool(atts()),
            "has_link": lambda: bool(self.note_links(pk)),
            "has_drawing": lambda: has_drawing(atts()),
            "shared": self._note_is_shared(row),
            "quicknote": bool(row["ZISSYSTEMPAPER"]),
            "checklist_done": lambda: _all_checklist_done(decoded().blocks),
            "checklist_open": lambda: _any_checklist_open(decoded().blocks),
            # Locked and cloud-incomplete bodies are unknown, not empty. The
            # numeric evaluator already treats None as a non-match.
            "words": lambda: (
                count_words(decoded_body())
                if body_known and not decoded().decode_failed
                else None
            ),
            "created": lambda: apple_date(row["ZCREATIONDATE3"]),
            "modified": lambda: apple_date(row["ZMODIFICATIONDATE1"]),
        }
        # has:image / has:pdf / has:audio / … — one facet per attachment kind
        # NotesCTL classifies, so the query vocabulary and the attachment
        # vocabulary can never drift apart.
        for facet in ATTACHMENT_KIND_FACETS:
            providers[f"has_{facet}"] = lambda kind=facet: has_attachment_kind(atts(), kind)
        return NoteView(providers)

    def attachments(self, note_id: int | str | None = None, include_children: bool = False) -> list[dict]:
        params: list[Any] = [ENTITY["attachment"]]
        clause = ""
        if note_id is not None:
            # An unknown id or UUID has no attachments; keep the historical
            # empty result for both id domains.
            note_pk = self._resolve_note_pk(note_id)
            if note_pk is None:
                return []
            clause = f"AND {self._object_ref('att', 'ZNOTE')}=?"
            params.append(note_pk)
        # Notes represents some attachments (audio recordings, gallery items, table
        # cells) as a parent container with child sub-attachments. The child rows
        # carry ZPARENTATTACHMENT and are not shown as separate attachments in the
        # app, so exclude them by default to avoid double-counting (e.g. one voice
        # recording appearing as two audio attachments).
        if not include_children and "ZPARENTATTACHMENT" in self._table_columns("ZICCLOUDSYNCINGOBJECT"):
            clause += " AND att.ZPARENTATTACHMENT IS NULL"
        lock_joins, lock_test = self._attachment_lock_sql()
        rows = self._rows(
            f"""
            SELECT att.Z_PK,
                   {self._select_object_col("att", "ZIDENTIFIER")},
                   {self._select_object_col("att", "ZNOTE")},
                   {self._select_object_col("att", "ZPARENTATTACHMENT")},
                   {self._select_object_col("att", "ZMEDIA")},
                   {self._select_object_col("att", "ZFILENAME")},
                   {self._select_object_col("att", "ZTITLE1")},
                   {self._select_object_col("att", "ZTYPEUTI")},
                   {self._select_object_col("att", "ZURLSTRING")},
                   {self._select_object_col("att", "ZFILESIZE")},
                   {self._select_object_col("att", "ZGENERATION", "1")},
                   {lock_test} AS locked,
                   {self._object_ref("note", "ZIDENTIFIER")} AS note_identifier,
                   {self._object_ref("f", "ZTITLE2")} AS folder_title,
                   {self._account_ref("att", "note")} AS account_pk,
                   {self._object_ref("account", "ZIDENTIFIER")} AS account_identifier,
                   {self._object_ref("media", "ZIDENTIFIER")} AS media_identifier,
                   {self._object_ref("media", "ZFILENAME")} AS media_filename,
                   {self._object_ref("media", "ZGENERATION1")} AS media_generation
            FROM ZICCLOUDSYNCINGOBJECT att
            LEFT JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={self._object_ref("att", "ZNOTE")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={self._object_ref("note", "ZFOLDER")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={self._account_ref("att", "note")}
            LEFT JOIN ZICCLOUDSYNCINGOBJECT media ON media.Z_PK={self._object_ref("att", "ZMEDIA")}
            {lock_joins}
            WHERE att.Z_ENT=? AND {self._not_deleted("att")} {clause}
            ORDER BY att.Z_PK DESC
            """,
            tuple(params),
        )
        store_dir = self.path.parent
        attachments = []
        for row in rows:
            account_identifier = row["account_identifier"] or self.sole_account_identifier()
            previews = preview_asset_paths(store_dir, account_identifier, row["ZIDENTIFIER"])
            paths = candidate_asset_paths(
                store_dir,
                account_identifier,
                row["ZIDENTIFIER"],
                media_identifier=row["media_identifier"],
                filename=row["ZFILENAME"],
                generation=str(row["ZGENERATION"]) if row["ZGENERATION"] is not None else "1",
                media_filename=row["media_filename"],
                media_generation=str(row["media_generation"]) if row["media_generation"] is not None else None,
                previews=previews,
            )
            uti = row["ZTYPEUTI"]
            preview_names = {str(path) for path in previews}
            # A locked note's files are never offered: with no paths, export,
            # HTML export, fetch, and transcribe have nothing to copy or read.
            existing = [] if row["locked"] else [str(path) for path in paths if path.is_file()]
            attachments.append(
                {
                    "id": row["Z_PK"],
                    "identifier": row["ZIDENTIFIER"],
                    "noteId": row["ZNOTE"],
                    "parentAttachmentId": row["ZPARENTATTACHMENT"],
                    "noteIdentifier": row["note_identifier"],
                    "folder": row["folder_title"],
                    "accountId": row["account_pk"],
                    "uti": uti,
                    "kind": classify_attachment_kind(uti),
                    # Shared PDFs and files often name only their media record.
                    "filename": row["ZFILENAME"] or row["ZTITLE1"] or row["media_filename"],
                    "url": row["ZURLSTRING"],
                    "fileSize": row["ZFILESIZE"],
                    "mediaId": row["ZMEDIA"],
                    "mediaIdentifier": row["media_identifier"],
                    # ``paths`` stays the historical everything-on-disk list;
                    # assetPaths/previewPath split it so renderers can tell a
                    # rich-link thumbnail from the attachment's own file.
                    "paths": existing,
                    "assetPaths": [path for path in existing if path not in preview_names],
                    "previewPath": next((path for path in existing if path in preview_names), None),
                }
            )
        return attachments

    def _note_attachments(self, note_id: int) -> list[dict]:
        """Return note attachments with container children nested once.

        ``attachments()`` intentionally hides child rows by default because
        callers normally want Notes.app's top-level attachment count. Rich note
        exports need the children, though: gallery parents have no asset of
        their own and their image files live on ``ZPARENTATTACHMENT`` rows.
        Nesting preserves the public top-level shape while making those assets
        available to renderers without counting or placing them twice.
        """

        attachments = self.attachments(note_id=note_id, include_children=True)
        if len(attachments) > MAX_ATTACHMENT_TREE_NODES:
            raise NotesStoreError(
                f"Attachment tree exceeds the {MAX_ATTACHMENT_TREE_NODES}-node limit"
            )
        by_id = {item["id"]: item for item in attachments if item.get("id") is not None}
        for item in attachments:
            item.pop("children", None)

        # A malformed store can contain A -> B -> A parent cycles. Promote
        # their members to roots so they remain visible without constructing a
        # cyclic Python object graph.
        parent_by_id: dict[int, int] = {}
        for item in attachments:
            item_id = item.get("id")
            parent_id = item.get("parentAttachmentId")
            if (
                isinstance(item_id, int)
                and isinstance(parent_id, int)
                and parent_id in by_id
                and parent_id != item_id
            ):
                parent_by_id[item_id] = parent_id
        cycle_ids = _parent_cycle_members(parent_by_id)

        roots: list[dict] = []
        for item in attachments:
            item_id = item.get("id")
            parent_id = item.get("parentAttachmentId")
            parent = by_id.get(parent_id) if parent_id is not None else None
            if parent is None or parent is item or item_id in cycle_ids:
                roots.append(item)
                continue
            parent.setdefault("children", []).append(item)

        for item in attachments:
            children = item.get("children")
            if isinstance(children, list):
                children.sort(key=lambda child: int(child.get("id") or 0))
        return roots

    def tags(self) -> list[dict]:
        display_expr = self._object_ref("tag", "ZDISPLAYTEXT")
        standardized_expr = self._object_ref("tag", "ZSTANDARDIZEDCONTENT")
        name_expr = self._object_ref("tag", "ZNAME")
        rows = self._rows(
            f"""
            SELECT tag.Z_PK,
                   {self._select_object_col("tag", "ZIDENTIFIER")},
                   {self._select_object_col("tag", "ZDISPLAYTEXT")},
                   {self._select_object_col("tag", "ZSTANDARDIZEDCONTENT")},
                   {self._select_object_col("tag", "ZNAME")}
            FROM ZICCLOUDSYNCINGOBJECT tag
            WHERE tag.Z_ENT=? AND {self._not_deleted("tag")}
            ORDER BY COALESCE({display_expr}, {standardized_expr}, {name_expr}, tag.Z_PK)
            """,
            (ENTITY["hashtag"],),
        )
        return [
            {
                "id": row["Z_PK"],
                "identifier": row["ZIDENTIFIER"],
                "name": row["ZDISPLAYTEXT"] or row["ZSTANDARDIZEDCONTENT"] or row["ZNAME"],
                "standardized": row["ZSTANDARDIZEDCONTENT"],
            }
            for row in rows
        ]

    def export_notes(self, folder: str | None = None, limit: int = 1000) -> list[dict]:
        return [self.get_note(note["id"]) for note in self.notes(limit=limit, folder=folder)]

    def export_attachment(
        self,
        attachment_id: int | str,
        dest_dir: str | Path,
        *,
        source_path: str | Path | None = None,
        note_id: int | str | None = None,
    ) -> str | None:
        """Copy one attachment's file into ``dest_dir``; return the copy's path.

        The attachment's own file wins over a rendered thumbnail: ``paths``
        holds both, and a caller asking to export an attachment means the
        attachment, not the 200x200 preview Notes drew of it. Only when there is
        no asset on disk does a preview stand in — which is why the
        ``--first-image`` path labels what it got.

        ``source_path`` names exactly which of the attachment's files to copy,
        for a caller that already resolved one and must not have a second
        resolution disagree with the first. It is checked against this
        attachment's own known paths, never copied blind: an arbitrary path from
        outside is not exportable through here.

        Container children resolve too: a gallery has no file of its own, and
        its images live on child rows. ``note_id`` limits the lookup to that
        note's attachments.
        """
        from .output_capabilities import (
            bounded_output_name,
            resolve_output_directory,
            safe_export_name,
        )

        output_directory = resolve_output_directory(str(dest_dir))
        dest = None if output_directory is not None else Path(dest_dir)
        if dest is not None:
            dest.mkdir(parents=True, exist_ok=True)
        attachments = self.attachments(note_id=note_id, include_children=True)
        if str(attachment_id).isdigit():
            matches = [item for item in attachments if item["id"] == int(attachment_id)]
        else:
            matches = [item for item in attachments if item["identifier"] == str(attachment_id)]
        if not matches:
            return None
        attachment = matches[0]
        known = attachment.get("paths", [])
        if source_path is not None:
            if str(source_path) not in known:
                return None
            candidates = [str(source_path)]
        else:
            # assetPaths first, so a downloaded asset always beats its thumbnail.
            candidates = [*attachment.get("assetPaths", []), *known]
        source_paths = [Path(path) for path in candidates if Path(path).exists()]
        if not source_paths:
            return None
        source = source_paths[0]
        is_preview = str(source) == attachment.get("previewPath")
        raw_name = attachment.get("filename") or source.name
        if is_preview and not attachment.get("filename"):
            # ``Preview.png`` is shared by every modern preview bundle. Prefer
            # the attachment's opaque unique name to avoid immediate clashes.
            raw_name = attachment.get("identifier") or source.name
        # Never let a stored filename escape dest_dir or land as a dotfile,
        # option-like, or disguised name (see safe_export_name).
        filename = safe_export_name(str(raw_name), fallback=safe_export_name(source.name))
        if is_preview:
            # A PNG thumbnail copied under an unavailable JPEG asset's name is
            # still PNG bytes. Preserve the useful stem but tell the truth in
            # the suffix; extensionless previews stay extensionless. Re-bound
            # the name, since the new suffix can push it past 255 bytes.
            stem = Path(filename).stem or attachment.get("identifier") or "preview"
            filename = bounded_output_name(f"{stem}{source.suffix}")
        if output_directory is not None:
            try:
                return output_directory.write_file(
                    filename,
                    source=source,
                    reserve=True,
                )
            finally:
                output_directory.close()
        assert dest is not None
        return str(_copy_without_replacing(source, dest, filename))

    def attachment_mergeable_data(self, attachment_id: int | str) -> bytes | None:
        """Return the raw ZMERGEABLEDATA1 blob for an attachment (tables/drawings/galleries)."""
        column = None
        for candidate in ("ZMERGEABLEDATA1", "ZMERGEABLEDATA"):
            if candidate in self._table_columns("ZICCLOUDSYNCINGOBJECT"):
                column = candidate
                break
        if not column:
            return None
        if str(attachment_id).isdigit():
            clause, value = "att.Z_PK=?", int(attachment_id)
        else:
            clause, value = f"{self._object_ref('att', 'ZIDENTIFIER')}=?", str(attachment_id)
        # A locked note's tables, drawings and gallery children are not read.
        lock_joins, lock_test = self._attachment_lock_sql()
        rows = self._rows(
            f"""
            SELECT att.{column} AS blob
            FROM ZICCLOUDSYNCINGOBJECT att
            LEFT JOIN ZICCLOUDSYNCINGOBJECT note ON note.Z_PK={self._object_ref("att", "ZNOTE")}
            {lock_joins}
            WHERE att.Z_ENT=? AND {clause} AND NOT {lock_test}
            LIMIT 1
            """,
            (ENTITY["attachment"], value),
        )
        if not rows:
            return None
        blob = rows[0]["blob"]
        return bytes(blob) if blob is not None else None

    def scripting_object(self, kind: str, identifier: str) -> dict:
        """Translate exact native identifiers and verified store URIs, never titles."""
        classes = {"note": "ICNote", "folder": "ICFolder", "account": "ICAccount", "attachment": "ICAttachment"}
        if kind not in classes:
            raise ValueError("Unsupported Notes object kind")
        if "Z_UUID" not in self._table_columns("Z_METADATA"):
            raise NotesStoreError("The Notes store does not expose its scripting identity")
        metadata = self._rows("SELECT Z_UUID FROM Z_METADATA LIMIT 2")
        if len(metadata) != 1 or not re.fullmatch(r"[0-9A-Fa-f-]{36}", str(metadata[0]["Z_UUID"])):
            raise NotesStoreError("The Notes store has no unique scripting identity")
        store_uuid = metadata[0]["Z_UUID"]
        ref = str(identifier)
        if ref.startswith("x-coredata:"):
            matched = re.fullmatch(r"x-coredata://([0-9A-Fa-f-]{36})/([A-Za-z]+)/p([0-9]+)", ref)
            if not matched or matched[1].casefold() != store_uuid.casefold() or matched[2] != classes[kind]:
                raise ValueError("Scripting identifier does not belong to this Notes store and object kind")
            ref = matched[3]
        rows = self._rows(
            f"SELECT object.Z_PK AS id, object.ZIDENTIFIER AS identifier, "
            f"{self._object_ref('object', 'ZNOTE')} AS noteId FROM ZICCLOUDSYNCINGOBJECT object "
            f"WHERE object.Z_ENT=? AND {self._not_deleted('object')} "
            "AND (object.Z_PK=? OR object.ZIDENTIFIER=?) LIMIT 2",
            (ENTITY[kind], int(ref) if ref.isdigit() else -1, ref),
        )
        if len(rows) != 1:
            raise ValueError(f"Exact {kind} identifier was not found or is ambiguous")
        item = dict(rows[0])
        item["automationId"] = f"x-coredata://{store_uuid}/{classes[kind]}/p{item['id']}"
        return item

    def html_rewrite_check(self, ref: str) -> dict:
        """Say whether Notes.app may rebuild this note's body from HTML.

        ``modified`` is the stored modification date as Notes writes it, so the
        bridge can refuse when Notes holds a newer body than the one read here.
        """
        note = self.scripting_object("note", ref)
        rows = self._rows(
            f"SELECT {self._object_ref('n', 'ZMODIFICATIONDATE1')} AS modified, {self._note_body_ref()} AS body, "
            f"{self._object_ref('n', 'ZISPASSWORDPROTECTED')} AS locked "
            f"FROM ZICCLOUDSYNCINGOBJECT n LEFT JOIN ZICNOTEDATA d ON d.Z_PK={self._object_ref('n', 'ZNOTEDATA')} "
            "WHERE n.Z_PK=?",
            (note["id"],),
        )
        return {
            "automationId": note["automationId"],
            "identifier": note["identifier"],
            "modified": rows[0]["modified"],
            "locked": bool(rows[0]["locked"]),
            "losses": html_rewrite_losses(rows[0]["body"]),
        }

    def sync_status(self) -> dict:
        """Observe local CloudKit counters without starting Notes or scheduling sync.

        Preview images are left out: Notes never uploads one as its own record
        (it rides inside its attachment's record), so its counters never catch up.
        """
        result = {
            "status": "ok", "state": "unknown", "pendingUpload": None,
            "unclassifiedCloudStates": None, "recentLocalActivity": None,
            "secondsSinceLocalChange": None, "uploadVerified": False,
            "downloadVerified": False, "warnings": [],
        }
        wal = self.path.with_name(self.path.name + "-wal")
        try:
            modified = max(self.path.stat().st_mtime, wal.stat().st_mtime) if wal.exists() else self.path.stat().st_mtime
            age = max(0.0, time.time() - modified)
            result["secondsSinceLocalChange"] = round(age, 3)
            result["recentLocalActivity"] = age < 5
        except OSError:
            result["warnings"].append("Local database activity could not be inspected.")
        needed = {"Z_PK", "ZCURRENTLOCALVERSION", "ZLATESTVERSIONSYNCEDTOCLOUD"}
        if not needed.issubset(self._table_columns("ZICCLOUDSTATE")) or "ZCLOUDSTATE" not in self._table_columns("ZICCLOUDSYNCINGOBJECT"):
            result["warnings"].append("This Notes schema does not expose the required cloud counters.")
            return result
        try:
            comparable = (
                "typeof(state.ZCURRENTLOCALVERSION) IN ('integer','real') AND "
                "typeof(state.ZLATESTVERSIONSYNCEDTOCLOUD) IN ('integer','real') AND "
                "state.ZCURRENTLOCALVERSION >= 0 AND state.ZLATESTVERSIONSYNCEDTOCLOUD >= 0"
            )
            counts = self._rows(
                f"SELECT COALESCE(SUM(CASE WHEN ({comparable}) AND state.ZCURRENTLOCALVERSION > "
                "state.ZLATESTVERSIONSYNCEDTOCLOUD THEN 1 ELSE 0 END),0) AS pending, "
                f"COALESCE(SUM(CASE WHEN ({comparable}) THEN 0 ELSE 1 END),0) AS unknown "
                "FROM ZICCLOUDSTATE state WHERE EXISTS (SELECT 1 FROM ZICCLOUDSYNCINGOBJECT object "
                "WHERE object.ZCLOUDSTATE=state.Z_PK AND (object.Z_ENT IS NULL OR object.Z_ENT NOT IN "
                "(SELECT Z_ENT FROM Z_PRIMARYKEY WHERE Z_NAME='ICAttachmentPreviewImage')))"
            )[0]
        except NotesStoreError:
            result["warnings"].append("Cloud counters could not be read; sync state is unknown.")
            return result
        result["pendingUpload"] = counts["pending"]
        result["unclassifiedCloudStates"] = counts["unknown"]
        result["state"] = (
            "pending" if counts["pending"] else "unknown" if counts["unknown"]
            else "local_activity" if result["recentLocalActivity"]
            else "no_pending_observed" if result["recentLocalActivity"] is False else "unknown"
        )
        if counts["pending"]:
            result["warnings"].append(f"{counts['pending']} cloud objects have local changes pending upload.")
        if counts["unknown"]:
            result["warnings"].append(f"{counts['unknown']} cloud objects lack comparable version counters.")
        return result

    def fetch_attachment(
        self, note_id: int | str, attachment_identifier: str, *, max_bytes: int = 8 * 1024 * 1024,
    ) -> dict:
        """Return one exact original payload, with a digest and no protected paths.

        Never substitute a thumbnail or choose among multiple original assets.
        Pin every directory and the file through descriptors, cap before reading,
        and verify bytes and the attachment relationship have not changed.
        """
        if type(max_bytes) is not int or not 1 <= max_bytes <= 25 * 1024 * 1024:
            raise ValueError("max bytes must be between 1 and 26214400")
        note = self.get_note(note_id)
        if note.get("isLocked"):
            raise ValueError("Locked-note attachments are unavailable")
        items = self.attachments(note_id=note["id"], include_children=True)
        matches = [item for item in items if item["identifier"] == attachment_identifier]
        if len(matches) != 1:
            raise ValueError("Attachment identifier must identify exactly one attachment in this note")
        item = matches[0]
        sources = item.get("assetPaths") or []
        if len(sources) != 1:
            raise ValueError("Attachment has no unique downloaded original file; use attachments/export for multi-file assets")
        root = self.path.parent.resolve()
        try:
            parts = Path(sources[0]).relative_to(root).parts
        except ValueError as exc:
            raise ValueError("Attachment source is outside the Notes store") from exc
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Invalid attachment source")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptor = None
        try:
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("Attachment original is not a regular file")
            if before.st_size > max_bytes:
                raise ValueError(f"Attachment exceeds {max_bytes} bytes; use attachments --export-dir")
            chunks = []
            size = 0
            while chunk := os.read(descriptor, min(65536, max_bytes + 1 - size)):
                chunks.append(chunk)
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("Attachment grew beyond the byte limit while reading")
            after = os.fstat(descriptor)
            def signature(info):
                return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            current = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
            if signature(before) != signature(after) or signature(after) != signature(current) or size != before.st_size:
                raise ValueError("Attachment changed while reading; fetch it again")
            fresh = [entry for entry in self.attachments(note_id=note["id"], include_children=True) if entry["identifier"] == attachment_identifier]
            if len(fresh) != 1 or fresh[0] != item:
                raise ValueError("Attachment relationship changed while reading; fetch it again")
            data = b"".join(chunks)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            os.close(directory)
        return {
            "status": "ok", "noteIdentifier": note["identifier"],
            "attachmentIdentifier": item["identifier"], "kind": item["kind"],
            "uti": item["uti"], "filename": item.get("filename") or Path(sources[0]).name,
            "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "encoding": "base64", "data": base64.b64encode(data).decode("ascii"),
            "original": True,
        }

    def stats(self) -> dict:
        rows = self._rows(
            f"SELECT Z_ENT, COUNT(*) AS count FROM ZICCLOUDSYNCINGOBJECT WHERE {self._not_deleted('ZICCLOUDSYNCINGOBJECT')} GROUP BY Z_ENT"
        )
        counts = {str(row["Z_ENT"]): row["count"] for row in rows}
        pinned_rows = self._rows(
            f"""
            SELECT COUNT(*) AS count
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK={self._object_ref("n", "ZFOLDER")}
            WHERE n.Z_ENT=? AND {self._active_note("n", "f")}
              AND COALESCE({self._object_ref("n", "ZISPINNED", "0")},0)=1
              AND COALESCE({self._object_ref("n", "ZNEEDSTOBEFETCHEDFROMCLOUD", "0")},0)=0
              AND COALESCE({self._object_ref("n", "ZNEEDSINITIALFETCHFROMCLOUD", "0")},0)=0
            """,
            (ENTITY["note"],),
        )
        smart_rows = self._rows(
            f"""
            SELECT COUNT(*) AS count
            FROM ZICCLOUDSYNCINGOBJECT f
            WHERE f.Z_ENT=? AND {self._not_deleted("f")}
              AND COALESCE({self._object_ref("f", "ZFOLDERTYPE", "0")},0)=2
            """,
            (ENTITY["folder"],),
        )
        checklist_rows = self._rows(
            f"""
            SELECT COUNT(*) AS count
            FROM ZICCLOUDSYNCINGOBJECT n
            WHERE n.Z_ENT=? AND {self._not_deleted("n")}
              AND COALESCE({self._object_ref("n", "ZHASCHECKLIST", "0")},0)=1
            """,
            (ENTITY["note"],),
        )
        return {
            "store": str(self.path),
            "accounts": counts.get(str(ENTITY["account"]), 0),
            "folders": counts.get(str(ENTITY["folder"]), 0),
            "notes": counts.get(str(ENTITY["note"]), 0),
            "attachments": counts.get(str(ENTITY["attachment"]), 0),
            "media": counts.get(str(ENTITY["media"]), 0),
            "tags": counts.get(str(ENTITY["hashtag"]), 0),
            "pinnedNotes": pinned_rows[0]["count"] if pinned_rows else 0,
            "smartFolders": smart_rows[0]["count"] if smart_rows else 0,
            "checklistNotes": checklist_rows[0]["count"] if checklist_rows else 0,
        }


def _copy_without_replacing(source: Path, directory: Path, filename: str) -> Path:
    """Copy into the first free name (``a.png``, ``a-2.png``, ...), as hosted exports do.

    Two attachments often share a name like ``image.png``; replacing the first
    copy would silently lose it.
    """
    from .output_capabilities import numbered_output_name

    counter = 1
    while True:
        candidate = directory / (filename if counter == 1 else numbered_output_name(filename, counter))
        try:
            with source.open("rb") as incoming, candidate.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
        except FileExistsError:
            counter += 1
            continue
        shutil.copystat(source, candidate)
        return candidate


# Notes writes a note link in two shapes. NotesShared builds
# ``applenotes://showNote?identifier=<UUID>``; the Notes link editor on macOS 27
# writes ``applenotes:note/<lowercase uuid>?ownerIdentifier=<owner>``.
_NOTE_PATH_LINK_RE = re.compile(
    r"^(?:applenotes|notes|mobilenotes):(?://)?note/"
    r"([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})(?:[/?#]|$)",
    re.IGNORECASE,
)


def _note_link_title(token: str, alt_text: str | None, titles: dict[str, str]) -> str:
    """What a link chip shows: a note link's current target title, else the stored text, else the address.

    ``titles`` maps upper-case note UUIDs to current titles (``_linked_note_titles``).
    A section chip shows its stored heading text.
    """
    info = _parse_note_link_token(token)
    target = str(info.get("targetNote") or "").upper()
    current = titles.get(target, "") if target and not info.get("paragraphId") else ""
    return current.strip() or str(alt_text or "").strip() or token


def _note_link_entry(token: str, alt_text: str | None, titles: dict[str, str]) -> dict:
    """The ``links`` row for one note or section link chip."""
    info = _parse_note_link_token(token)
    entry = {
        "url": token,
        "title": _note_link_title(token, alt_text, titles),
        "kind": "section" if info.get("paragraphId") else "note",
        "targetNote": info.get("targetNote"),
    }
    if info.get("paragraphId"):
        entry["paragraphId"] = info["paragraphId"]
        entry["section"] = alt_text
    return entry


def _parse_note_link_token(token: str) -> dict:
    """Parse a Notes link token into ``{"targetNote": uuid, "paragraphId": uuid|None}``.

    Reads ``applenotes://showNote?identifier=<uuid>[&paragraphID=<uuid>]`` and
    ``applenotes:note/<uuid>[?ownerIdentifier=...]``. The second shape spells
    the UUID in lower case, so it is returned upper-cased, the way note
    identifiers are stored.
    """
    from urllib.parse import parse_qs, urlparse

    result: dict = {"targetNote": None, "paragraphId": None}
    try:
        parsed = urlparse(token)
        query = parse_qs(parsed.query)
    except ValueError:
        return result
    identifier = query.get("identifier")
    paragraph = query.get("paragraphID") or query.get("paragraphId")
    if identifier:
        result["targetNote"] = identifier[0]
    else:
        match = _NOTE_PATH_LINK_RE.match(token)
        if match:
            result["targetNote"] = match.group(1).upper()
    if paragraph:
        result["paragraphId"] = paragraph[0]
    return result


def _parent_cycle_members(parent_by_id: dict[int, int]) -> set[int]:
    """Ids on a parent cycle (A -> B -> A), found in linear time."""
    cycle_ids: set[int] = set()
    processed: set[int] = set()
    for start in parent_by_id:
        if start in processed:
            continue
        trail: list[int] = []
        positions: dict[int, int] = {}
        current = start
        while current in parent_by_id and current not in processed:
            if current in positions:
                cycle_ids.update(trail[positions[current] :])
                break
            positions[current] = len(trail)
            trail.append(current)
            current = parent_by_id[current]
        processed.update(trail)
    return cycle_ids


def checklist_counts(blocks: list[dict]) -> tuple[int, int]:
    """Return ``(total, done)`` checklist items across decoded note blocks."""
    total = 0
    done = 0
    for block in blocks:
        if isinstance(block, dict) and block.get("style") == "checklist":
            total += 1
            if block.get("checked"):
                done += 1
    return total, done


def _all_checklist_done(blocks: list[dict]) -> bool:
    """True when a note has checklist items and every one of them is checked."""
    total, done = checklist_counts(blocks)
    return total > 0 and done == total


def _any_checklist_open(blocks: list[dict]) -> bool:
    """True when a note has at least one unchecked checklist item."""
    total, done = checklist_counts(blocks)
    return total > done


def _iter_attachment_tree(attachments: list[dict], *, sort_children: bool = False):
    """Walk nested attachments without recursion, cycles, or unbounded work."""
    stack = [iter(attachments)]
    seen: set[int] = set()
    visited = 0
    while stack:
        try:
            item = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if not isinstance(item, dict):
            continue
        marker = id(item)
        if marker in seen:
            continue
        seen.add(marker)
        visited += 1
        if visited > MAX_ATTACHMENT_TREE_NODES:
            raise NotesStoreError(
                f"Attachment tree exceeds the {MAX_ATTACHMENT_TREE_NODES}-node limit"
            )
        yield item
        children = item.get("children")
        if isinstance(children, (list, tuple)) and children:
            if len(children) > MAX_ATTACHMENT_TREE_NODES:
                raise NotesStoreError(
                    f"Attachment tree exceeds the {MAX_ATTACHMENT_TREE_NODES}-node limit"
                )
            ordered = (
                sorted(
                    (entry for entry in children if isinstance(entry, dict)),
                    key=lambda entry: int(entry.get("id") or 0),
                )
                if sort_children
                else children
            )
            stack.append(iter(ordered))


def has_drawing(attachments: list[dict]) -> bool:
    """True when the note carries a classic drawing or a PaperKit drawing.

    PaperKit scans and PDFs (``com.apple.paper.doc.scan`` and
    ``com.apple.paper.doc.pdf``) share the ``com.apple.paper`` prefix but are
    documents, so the UTI is classified rather than prefix-matched.
    """
    for item in _iter_attachment_tree(attachments):
        if item.get("kind") == "drawing" or classify_attachment_kind(item.get("uti")) == "drawing":
            return True
    return False


def has_attachment_kind(attachments: list[dict], kind: str) -> bool:
    """True when a top-level attachment or any container child has ``kind``."""
    for item in _iter_attachment_tree(attachments):
        if item.get("kind") == kind:
            return True
    return False


def _attachment_asset_path(item: dict) -> str | None:
    for key in ("assetPaths", "paths"):
        paths = item.get(key) or []
        if paths:
            return str(paths[0])
    return None


def select_first_image(identifiers: list[str], attachments: list[dict]) -> dict | None:
    """Pick the note's lead visual: the first image in *body* order.

    ``identifiers`` is the body's attachment order
    (:attr:`~notesctl.notes_proto.DecodedNote.attachment_identifiers`);
    ``attachments`` is the nested top-level list from
    :meth:`NotesStore._note_attachments`. A container attachment (a gallery)
    holds no asset of its own, so its children are considered immediately
    after it in their stable id order. Plain images win; when a note has none,
    the first scan or drawing stands in. Within a kind, an attachment whose
    local asset state never changes that order: the first image remains the
    first image even when its ``path`` is null.

    When the body carries no attachment order at all — an undecodable or
    empty payload — attachments fall back to id order, which is creation
    order and the closest available proxy for document order.
    """

    by_identifier: dict[str, dict] = {}
    for item in attachments:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("identifier") or "").casefold()
        if identifier and identifier not in by_identifier:
            by_identifier[identifier] = item

    ordered_roots: list[dict] = []
    for identifier in identifiers:
        item = by_identifier.get(str(identifier).casefold())
        if item is not None:
            ordered_roots.append(item)
    if not ordered_roots:
        ordered_roots = sorted(
            (item for item in attachments if isinstance(item, dict)),
            key=lambda entry: int(entry.get("id") or 0),
        )
    candidates = list(_iter_attachment_tree(ordered_roots, sort_children=True))

    for kinds in (("image",), VISUAL_ATTACHMENT_KINDS):
        matches = [item for item in candidates if item.get("kind") in kinds]
        if not matches:
            continue
        chosen = matches[0]
        return {
            "attachmentId": chosen.get("id"),
            "identifier": chosen.get("identifier"),
            "path": _attachment_asset_path(chosen),
            "previewPath": chosen.get("previewPath"),
            "uti": chosen.get("uti"),
            "kind": chosen.get("kind"),
        }
    return None


def attachments_in_body_order(note: dict) -> list[dict]:
    """A ``get_note`` result's top-level attachments in body order.

    ``get_note`` lists attachments newest first, so a command that walks them
    (two tables, two drawings) would otherwise report the last one first.
    Attachments with no glyph in the body follow in creation order.
    """
    positions: dict[str, int] = {}
    for block in note.get("blocks") or []:
        for run in block.get("runs") or []:
            identifier = str(run.get("attachmentIdentifier") or "").casefold()
            if identifier:
                positions.setdefault(identifier, len(positions))
    return sorted(
        note.get("attachments") or [],
        key=lambda item: (
            positions.get(str(item.get("identifier") or "").casefold(), len(positions)),
            int(item.get("id") or 0),
        ),
    )


def first_line(text: str) -> str | None:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:160]
    return None


# Notes stores a computed title longer than 67 characters in ZTITLE1 as its
# first 67 characters plus U+2026. The note's first line holds the whole title.
ZTITLE_CUTOFF = 67


def is_cut_off_title(title: object) -> bool:
    return isinstance(title, str) and len(title) == ZTITLE_CUTOFF + 1 and title.endswith("\u2026")


def complete_cut_off_title(title: str, body: str) -> str:
    """Return the body's first line when ``title`` is its cut-off ZTITLE1 form."""
    if not is_cut_off_title(title):
        return title
    line = first_line(body)
    if line and len(line) > ZTITLE_CUTOFF and line.startswith(title[:-1]):
        return line
    return title


def preview(text: str, limit: int = 180) -> str:
    cleaned = " ".join(text.split())
    return cleaned[:limit] + ("..." if len(cleaned) > limit else "")


def classify_attachment_kind(uti: str | None) -> str:
    if not uti:
        return "other"
    lowered = uti.casefold()
    if lowered in LINK_UTIS or lowered.startswith("public.url"):
        return "url"
    if "audio" in lowered or lowered == "public.mp3":
        return "audio"
    # An iPhone video is com.apple.quicktime-movie, which never says "video".
    if "video" in lowered or "movie" in lowered or lowered.startswith("public.mpeg") or lowered == "public.avi":
        return "video"
    if "pdf" in lowered or lowered == "com.adobe.pdf":
        return "pdf"
    if lowered == "com.apple.paper" or "drawing" in lowered or "pencilkit" in lowered:
        return "drawing"
    if "scan" in lowered:
        return "scan"
    if "table" in lowered or "mergable" in lowered:
        return "table"
    if "map" in lowered:
        return "map"
    if "image" in lowered or lowered in IMAGE_UTIS or lowered.startswith(("public.jpeg", "public.png", "public.heic")):
        return "image"
    return "other"


def safe_path_component(value: str | None) -> str | None:
    """Return one literal path component, rejecting stored traversal data."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    component = Path(value)
    if component.is_absolute() or len(component.parts) != 1 or component.name != value:
        return None
    if value in {".", ".."}:
        return None
    return value


def confined_path(path: Path, root: Path) -> Path | None:
    """Resolve symlinks and keep a path inside a canonical root."""
    try:
        resolved = path.resolve(strict=False)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved


def account_asset_root(store_dir: Path, account_identifier: str | None) -> Path | None:
    """Return a canonical Notes account asset root for a stored identifier."""
    safe_account_identifier = safe_path_component(account_identifier)
    if safe_account_identifier is None:
        return None
    try:
        store_root = store_dir.resolve(strict=False)
        accounts_root = (store_root / "Accounts").resolve(strict=False)
        accounts_root.relative_to(store_root)
    except (OSError, RuntimeError, ValueError):
        return None
    return confined_path(accounts_root / safe_account_identifier, accounts_root)


def _is_preview_name(path: Path, attachment_identifier: str) -> bool:
    """True for a Previews entry belonging to ``attachment_identifier``.

    Extensionless names are the norm here — and such an entry is usually a
    *directory* — so the suffix test only rejects non-image extensions (a stray
    ``.plist`` or ``.json``), never absence, and a directory is a candidate.
    """
    if not path.name.startswith(attachment_identifier):
        return False
    suffix = path.suffix.casefold()
    if suffix and suffix not in PREVIEW_IMAGE_SUFFIXES:
        return False
    try:
        return path.is_file() or path.is_dir()
    except OSError:
        return False


def _preview_file_in_bundle(bundle: Path, account_dir: Path) -> Path | None:
    """Resolve the image inside a preview bundle directory.

    Modern Notes writes a rendition as a directory, not a file:
    ``<attachment-id>-<n>-<W>x<H>-<n>/<n>_<uuid>/Preview.png``. Exactly those
    two levels are walked, and every step is re-confined to the account root,
    so a symlink planted inside a bundle cannot lead the reader out of it.
    """
    candidates: list[Path] = []
    children = _bounded_directory_entries(bundle, MAX_PREVIEW_BUNDLE_ENTRIES)
    if children is None:
        return None
    visited = len(children)
    for child in children:
        confined_child = confined_path(child, account_dir)
        if confined_child is None:
            continue
        if confined_child.is_file():
            candidates.append(confined_child)
            continue
        if not confined_child.is_dir():
            continue
        remaining = MAX_PREVIEW_BUNDLE_ENTRIES - visited
        if remaining < 1:
            return None
        grandchildren = _bounded_directory_entries(confined_child, remaining)
        if grandchildren is None:
            return None
        visited += len(grandchildren)
        for grandchild in grandchildren:
            confined_grandchild = confined_path(grandchild, account_dir)
            if confined_grandchild is not None and confined_grandchild.is_file():
                candidates.append(confined_grandchild)
    exact = next((path for path in candidates if path.name == PREVIEW_BUNDLE_FILENAME), None)
    if exact is not None:
        return exact
    return next(
        (path for path in candidates if path.suffix.casefold() in PREVIEW_IMAGE_SUFFIXES),
        None,
    )


def _bounded_directory_entries(directory: Path, limit: int) -> list[Path] | None:
    """Return sorted children, or fail closed when a directory is unbounded."""
    try:
        entries = list(itertools.islice(directory.iterdir(), limit + 1))
    except OSError:
        return None
    if len(entries) > limit:
        return None
    return sorted(entries)


def _preview_pixel_area(name: str) -> int:
    """Pixel area from a preview's ``-WxH-`` token; 0 when it carries none.

    The last such token wins: the identifier prefix comes first and the size
    sits near the end of the name.
    """
    matches = list(PREVIEW_SIZE_RE.finditer(name))
    if not matches:
        return 0
    width, height = matches[-1].groups()
    return int(width) * int(height)


def preview_asset_paths(
    store_dir: Path,
    account_identifier: str | None,
    attachment_identifier: str | None,
) -> list[Path]:
    """Return the rendered preview *files* for one attachment, largest first.

    Notes renders thumbnails for link cards and some documents under
    ``Accounts/<account>/Previews/<attachment-identifier>-<n>-<W>x<H>-<n>``,
    in two shapes:

    * a **bundle directory** holding ``<n>_<uuid>/Preview.png`` — the common
      form on a live library, and easy to miss because the entry named after
      the attachment is not a file at all;
    * a flat file, sometimes with a ``.png`` suffix and often with none.

    Either way the returned path is the image file, never the directory. These
    renditions are *about* the attachment rather than the attachment itself,
    which is why callers keep them apart from the real asset. One attachment
    usually has several, so they are ordered by the pixel area parsed from the
    top-level entry's ``-WxH-`` token (1024x576 beats 200x200), then by name,
    and callers wanting a single preview take the first.
    """
    account_dir = account_asset_root(store_dir, account_identifier)
    att_id = safe_path_component(attachment_identifier)
    if account_dir is None or att_id is None:
        return []
    preview_dir = confined_path(account_dir / "Previews", account_dir)
    if preview_dir is None or not preview_dir.is_dir():
        return []
    entries = _bounded_directory_entries(preview_dir, MAX_PREVIEW_DIRECTORY_ENTRIES)
    if entries is None:
        return []
    found = sorted(
        (path for path in entries if _is_preview_name(path, att_id)),
        key=lambda path: (-_preview_pixel_area(path.name), path.name),
    )
    previews: list[Path] = []
    for path in found:
        confined = confined_path(path, account_dir)
        if confined is None:
            continue
        if confined.is_file():
            previews.append(confined)
            continue
        inner = _preview_file_in_bundle(confined, account_dir)
        if inner is not None:
            previews.append(inner)
    return previews


def candidate_asset_paths(
    store_dir: Path,
    account_identifier: str | None,
    attachment_identifier: str | None,
    *,
    media_identifier: str | None = None,
    filename: str | None = None,
    generation: str | None = "1",
    media_filename: str | None = None,
    media_generation: str | None = None,
    previews: list[Path] | None = None,
) -> list[Path]:
    """Every on-disk path this attachment could occupy, previews included.

    Pass ``previews`` when the caller already listed them (see
    :func:`preview_asset_paths`) so the Previews directory is read once per
    attachment rather than twice.
    """
    account_dir = account_asset_root(store_dir, account_identifier)
    if account_dir is None:
        return []

    candidates: list[Path] = []
    att_id = safe_path_component(attachment_identifier)
    explicit_media_id = safe_path_component(media_identifier)
    media_id = explicit_media_id or att_id
    safe_filename = safe_path_component(filename)
    safe_generation = safe_path_component(generation)
    safe_media_filename = safe_path_component(media_filename)
    safe_media_generation = safe_path_component(media_generation)

    # Media assets (images, audio recordings, etc.) live at
    # Media/<media-id>/<media-generation>/<media-filename>, where the media row
    # carries its own filename (e.g. recording.m4a) and generation (e.g. 1_UUID).
    if explicit_media_id and safe_media_filename:
        media_base = account_dir / "Media" / explicit_media_id
        if safe_media_generation:
            candidates.append(media_base / safe_media_generation / safe_media_filename)
        candidates.append(media_base / safe_media_filename)

    if att_id:
        candidates.extend(
            [
                account_dir / "FallbackPDFs" / att_id,
                account_dir / "FallbackImages" / att_id,
                account_dir / "Media" / att_id,
            ]
        )
        for ext in ("jpg", "png"):
            candidates.append(account_dir / "FallbackImages" / att_id / f"FallbackImage.{ext}")
            if safe_generation:
                candidates.append(account_dir / "FallbackImages" / att_id / safe_generation / f"FallbackImage.{ext}")
        candidates.append(account_dir / "FallbackPDFs" / att_id / "FallbackPDF.pdf")
        if safe_generation:
            candidates.append(account_dir / "FallbackPDFs" / att_id / safe_generation / "FallbackPDF.pdf")
        candidates.extend(
            previews
            if previews is not None
            else preview_asset_paths(store_dir, account_identifier, attachment_identifier)
        )

    if media_id:
        candidates.append(account_dir / "Media" / media_id)
        if safe_filename:
            candidates.append(account_dir / "Media" / media_id / safe_filename)
            if safe_generation:
                candidates.append(account_dir / "Media" / media_id / safe_generation / safe_filename)

    seen: set[str] = set()
    unique: list[Path] = []
    for path in candidates:
        confined = confined_path(path, account_dir)
        if confined is None:
            continue
        key = str(confined)
        if key not in seen:
            seen.add(key)
            unique.append(confined)
    return unique

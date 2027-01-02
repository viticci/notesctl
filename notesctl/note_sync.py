"""Whether one note, or one guarded deep write, has reached iCloud as far as this Mac can see.

Everything here reads the local Notes database. Nothing starts Notes.app or asks
for a sync, and no state says that another device has the change.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .notes_proto import TABLE_UTI, decode_note
from .runtime import resolve_store_path
from .store import ENTITY, NotesStore, NotesStoreError
from .table_decode import decode_table

RECEIPT_PREFIX = "notesctl-sync-v1:"
MAX_RECEIPT_CHARS = 1024
POLL_SECONDS = 0.5
ICLOUD_ACCOUNT_TYPE = 1  # -[ICAccount isInICloudAccount] compares accountType with 1
MAX_SERVER_RECORD_BYTES = 1_048_576

_REQUIRED_COLUMNS = {
    "ZICCLOUDSTATE": {"Z_PK", "ZCURRENTLOCALVERSION", "ZLATESTVERSIONSYNCEDTOCLOUD", "ZINCLOUD"},
    "ZICNOTEDATA": {"Z_PK", "ZDATA"},
    "ZICCLOUDSYNCINGOBJECT": {
        "ZIDENTIFIER", "ZCLOUDSTATE", "ZSERVERRECORDDATA", "ZISSHAREDIRTY", "ZSERVERSHAREDATA",
        "ZACCOUNTTYPE", "ZFOLDER", "ZNOTEDATA", "ZMARKEDFORDELETION", "ZISPASSWORDPROTECTED",
        "ZNEEDSINITIALFETCHFROMCLOUD", "ZNEEDSTOBEFETCHEDFROMCLOUD",
        "ZNOTE", "ZNOTE1", "ZMEDIA", "ZTYPEUTI", "ZTYPEUTI1", "ZMERGEABLEDATA1",
        "ZALTTEXT", "ZTOKENCONTENTIDENTIFIER",
    },
}

# Every outcome: reason -> (state, explanation).
OUTCOMES = {
    "local_account": (
        "saved_locally",
        "The note is saved on this Mac. Its account does not sync with iCloud, so it is never uploaded.",
    ),
    "awaiting_upload": ("pending", "The change is saved on this Mac and waits for Notes.app to upload it."),
    "awaiting_attachments": (
        "pending",
        "The note's text is uploaded. Some of its attachments, tables, or tags still wait for upload.",
    ),
    "no_pending_changes": (
        "upload_observed",
        "This Mac has a server record for the note and no local change waiting for upload.",
    ),
    "server_revision_changed": (
        "upload_observed",
        "This Mac recorded that iCloud accepted this version, and the note's content is unchanged since the write.",
    ),
    "unsupported_schema": ("unknown", "This Notes database does not have the sync fields NotesCTL reads."),
    "unreadable_store": ("unknown", "The sync fields could not be read."),
    "note_not_found": ("unknown", "The note in this receipt is no longer on this Mac."),
    "no_cloud_state": ("unknown", "The note has no readable account or sync counters."),
    "download_incomplete": ("unknown", "Notes.app has not finished downloading this note."),
    "not_known_to_server": ("unknown", "No change is waiting, but this Mac has no server record that iCloud knows."),
    "unreadable_server_record": ("unknown", "The server record stored for this note could not be read."),
    "version_went_back": ("unknown", "The note's local version is older than the receipt's. The receipt may come from another Mac."),
    "content_unreadable": ("unknown", "The note's content can't be read, so it can't be compared with the receipt."),
    "content_changed": (
        "unknown",
        "The note's content or folder changed after this write, so this Mac can't tell whether the write was uploaded.",
    ),
    "server_revision_unchanged": (
        "unknown",
        "The counters say this version was uploaded, but the server revision is the same as before the write.",
    ),
}

SHARE_DIRTY_WARNING = (
    "Notes has marked this note's sharing details as changed. That flag is separate from the note's content "
    "and can stay set for a long time, so it does not decide the state."
)


@dataclass(frozen=True)
class Receipt:
    """What a guarded deep write left behind, and the server revision before it."""

    identifier: str
    version: int
    server_before: str | None  # None: the note had never been uploaded
    content: str

    def encode(self) -> str:
        raw = json.dumps([self.identifier, self.version, self.server_before, self.content], separators=(",", ":"))
        return RECEIPT_PREFIX + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, text: str) -> "Receipt":
        try:
            if len(text) > MAX_RECEIPT_CHARS or not text.startswith(RECEIPT_PREFIX):
                raise ValueError
            body = text[len(RECEIPT_PREFIX):]
            identifier, version, server_before, content = json.loads(
                base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
            )
            if not (
                isinstance(identifier, str) and 0 < len(identifier) <= 256
                and _is_counter(version)
                and (server_before is None or _is_digest(server_before))
                and _is_digest(content)
            ):
                raise ValueError
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError("Invalid sync receipt. Pass the syncReceipt from a write's result unchanged") from exc
        return cls(identifier, version, server_before, content)


@dataclass(frozen=True)
class Observation:
    """One consistent read of a note's sync fields."""

    identifier: str
    icloud: bool | None
    local: int | None
    uploaded: int | None
    downloading: bool
    server: str | None  # digest of the server revision, only for a record iCloud knows
    server_unreadable: bool
    pending_attachments: int
    shared: bool
    share_dirty: bool
    content: str | None


def _is_counter(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def _digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _server_revision(identifier: str, blob: object) -> str | None:
    """Digest of the ETag in an archived CloudKit record, or None when iCloud doesn't know the record.

    Only the ETag counts. Notes rewrites other fields of the archive for the same
    revision, so a hash of the whole blob could change without an upload.
    Raises ValueError when the archive has an unexpected shape.
    """
    if not isinstance(blob, bytes) or len(blob) > MAX_SERVER_RECORD_BYTES or not blob.startswith(b"bplist"):
        raise ValueError("not an archived record")
    try:
        archive = plistlib.loads(blob)
        objects = archive["$objects"]

        def field(name: str) -> object:
            value = archive["$top"][name]
            return objects[value.data] if isinstance(value, plistlib.UID) else value

        known, etag = field("KnownToServer"), field("ETag")
    except Exception as exc:  # plistlib raises many types for a damaged archive
        raise ValueError("unreadable record") from exc
    if not isinstance(known, bool):
        raise ValueError("unreadable record")
    if not known:
        return None
    if not isinstance(etag, str) or not etag or etag == "$null":
        raise ValueError("record without an ETag")
    # ETags are three or four characters, so bind the digest to the note.
    return _digest([identifier, etag])


def _merged_runs(runs: list[dict]) -> list[dict]:
    """Join neighbors with the same formatting: where Notes splits a run is not content."""
    merged: list[dict] = []
    for run in runs:
        last = merged[-1] if merged else None
        if last is not None and not run.get("attachmentMarker") and {**last, "text": ""} == {**run, "text": ""}:
            last["text"] += run["text"]
        else:
            merged.append(dict(run))
    return merged


def _content_digest(store: NotesStore, row: sqlite3.Row, children: list[sqlite3.Row]) -> str | None:
    """Digest of what a reader sees and where the note is.

    Built from decoded blocks, so paragraph UUIDs, which Notes can mint again on
    load, and sync bookkeeping stay out. The pin is left out too: it syncs in a
    record of its own.
    """
    if row["locked"] or not row["body"]:
        return None
    decoded = decode_note(row["body"])
    if decoded.decode_failed or not decoded.text:
        return None
    referenced = {str(token["identifier"]).casefold() for token in decoded.token_runs}
    referenced |= {str(identifier).casefold() for identifier in decoded.attachment_identifiers}
    tokens = {
        key: [entry.get("tokenContentIdentifier"), entry.get("altText")]
        for key, entry in store._inline_token_metadata(row["pk"]).items()
        if key in referenced
    }
    tables = {}
    for child in children:
        key = str(child["identifier"] or "").casefold()
        if child["uti"] == TABLE_UTI and key in referenced:
            table = decode_table(child["table"])
            if table is None:
                return None
            tables[key] = table["rows"]
    blocks = [{**block, "runs": _merged_runs(block.get("runs", []))} for block in decoded.blocks]
    return _digest({"folder": row["folder"], "text": decoded.text, "blocks": blocks, "tokens": tokens, "tables": tables})


def _schema_supported(store: NotesStore) -> bool:
    return all(columns <= store._table_columns(table) for table, columns in _REQUIRED_COLUMNS.items())


def _find(store: NotesStore, identifier: str) -> int | None:
    rows = store._rows(
        f"SELECT n.Z_PK FROM ZICCLOUDSYNCINGOBJECT n WHERE n.Z_ENT=? AND n.ZIDENTIFIER=? AND {store._not_deleted('n')} LIMIT 2",
        (ENTITY["note"], identifier),
    )
    return rows[0]["Z_PK"] if len(rows) == 1 else None


@contextlib.contextmanager
def _snapshot(store: NotesStore):
    """One read transaction, ended before the caller sleeps so the next read is fresh."""
    assert store.conn is not None
    store.conn.execute("BEGIN")
    try:
        yield
    finally:
        store.conn.execute("ROLLBACK")


def _observe(store: NotesStore, pk: int, *, content: bool) -> Observation:
    with _snapshot(store):
        row = store._rows(
            f"""
            SELECT n.Z_PK AS pk, n.ZIDENTIFIER AS identifier, n.ZFOLDER,
                   COALESCE(n.ZISPASSWORDPROTECTED,0) AS locked,
                   COALESCE(n.ZISSHAREDIRTY,0) AS share_dirty,
                   n.ZSERVERSHAREDATA IS NOT NULL AS note_share,
                   COALESCE(n.ZNEEDSINITIALFETCHFROMCLOUD,0) OR COALESCE(n.ZNEEDSTOBEFETCHEDFROMCLOUD,0) AS downloading,
                   n.ZSERVERRECORDDATA AS record,
                   f.ZIDENTIFIER AS folder, account.ZACCOUNTTYPE AS account_type,
                   state.ZCURRENTLOCALVERSION AS local, state.ZLATESTVERSIONSYNCEDTOCLOUD AS uploaded,
                   state.ZINCLOUD AS in_cloud,
                   {store._note_body_ref() if content else "NULL"} AS body
            FROM ZICCLOUDSYNCINGOBJECT n
            LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK=n.ZFOLDER
            LEFT JOIN ZICCLOUDSYNCINGOBJECT account ON account.Z_PK={store._account_ref("n", "f")}
            LEFT JOIN ZICCLOUDSTATE state ON state.Z_PK=n.ZCLOUDSTATE
            LEFT JOIN ZICNOTEDATA d ON d.Z_PK=n.ZNOTEDATA
            WHERE n.Z_PK=?
            """,
            (pk,),
        )[0]
        # Tables, files, and tags upload as records of their own, and a file's bytes as one more.
        children = store._rows(
            f"""
            SELECT c.ZIDENTIFIER AS identifier, c.ZTYPEUTI AS uti,
                   CASE WHEN ? AND c.ZTYPEUTI=? AND COALESCE(c.ZISPASSWORDPROTECTED,0)=0 THEN c.ZMERGEABLEDATA1 END AS "table",
                   COALESCE(state.ZCURRENTLOCALVERSION > state.ZLATESTVERSIONSYNCEDTOCLOUD, 0)
                   OR COALESCE(file.ZCURRENTLOCALVERSION > file.ZLATESTVERSIONSYNCEDTOCLOUD, 0) AS pending
            FROM ZICCLOUDSYNCINGOBJECT c
            LEFT JOIN ZICCLOUDSTATE state ON state.Z_PK=c.ZCLOUDSTATE
            LEFT JOIN ZICCLOUDSYNCINGOBJECT media ON media.Z_PK=c.ZMEDIA
            LEFT JOIN ZICCLOUDSTATE file ON file.Z_PK=media.ZCLOUDSTATE
            WHERE ((c.Z_ENT=? AND c.ZNOTE=?) OR (c.Z_ENT=? AND c.ZNOTE1=?)) AND {store._not_deleted("c")}
            """,
            (content and not row["locked"], TABLE_UTI, ENTITY["attachment"], pk, ENTITY["inline_attachment"], pk),
        )
        digest = _content_digest(store, row, children) if content else None
        shared = store._note_is_shared(row)

    identifier = str(row["identifier"] or "")
    server, unreadable = None, False
    if row["record"] is not None:
        try:
            server = _server_revision(identifier, row["record"])
        except ValueError:
            unreadable = True
    counted = _is_counter(row["local"]) and _is_counter(row["uploaded"]) and row["uploaded"] <= row["local"]
    return Observation(
        identifier=identifier,
        icloud=row["account_type"] == ICLOUD_ACCOUNT_TYPE if isinstance(row["account_type"], int) else None,
        local=row["local"] if counted else None,
        uploaded=row["uploaded"] if counted else None,
        downloading=bool(row["downloading"]),
        server=server if row["in_cloud"] == 1 else None,
        server_unreadable=unreadable,
        pending_attachments=sum(1 for child in children if child["pending"]),
        shared=shared,
        share_dirty=bool(row["share_dirty"]),
        content=digest,
    )


def classify(seen: Observation, receipt: Receipt | None = None) -> str:
    """The reason, a key of OUTCOMES, for one observation."""
    if seen.icloud is None or (seen.icloud and seen.local is None):
        return "no_cloud_state"
    if seen.icloud and seen.downloading:
        return "download_incomplete"
    if receipt is not None:
        if seen.icloud and seen.local < receipt.version:
            return "version_went_back"
        if seen.content is None:
            return "content_unreadable"
        if seen.content != receipt.content:
            return "content_changed"
    if not seen.icloud:
        return "local_account"
    if seen.uploaded < (receipt.version if receipt else seen.local):
        return "awaiting_upload"
    if seen.server_unreadable:
        return "unreadable_server_record"
    if seen.server is None:
        return "not_known_to_server"
    if receipt is not None and seen.server == receipt.server_before:
        return "server_revision_unchanged"
    if seen.pending_attachments:
        return "awaiting_attachments"
    return "server_revision_changed" if receipt else "no_pending_changes"


def _read(store: NotesStore, note: str | None, receipt: Receipt | None) -> tuple[str | None, Observation | None]:
    """The reason and the observation behind it. No reason means ``note`` names no note."""
    try:
        if not _schema_supported(store):
            return "unsupported_schema", None
        pk = _find(store, receipt.identifier) if receipt else store._resolve_note_pk(note)
        if pk is None:
            return ("note_not_found" if receipt else None), None
        seen = _observe(store, pk, content=receipt is not None)
    except (NotesStoreError, sqlite3.Error):
        return "unreadable_store", None
    return classify(seen, receipt), seen


def _report(store: NotesStore, note: str | None, receipt: Receipt | None) -> dict:
    reason, seen = _read(store, note, receipt)
    if reason is None:
        raise NotesStoreError(f"No active note found: {note}")
    state, message = OUTCOMES[reason]
    report = {
        "status": "ok",
        "scope": "receipt" if receipt else "note",
        "identifier": seen.identifier if seen else receipt.identifier if receipt else None,
        "state": state,
        "reason": reason,
        "message": message,
        "localVersion": seen.local if seen else None,
        "uploadedVersion": seen.uploaded if seen else None,
        "targetVersion": receipt.version if receipt else seen.local if seen else None,
        "serverRevisionDigest": seen.server if seen else None,
        "pendingAttachments": seen.pending_attachments if seen else None,
        "shared": seen.shared if seen else None,
        "shareDirty": seen.share_dirty if seen else None,
    }
    if receipt is not None:
        report["serverRevisionBeforeDigest"] = receipt.server_before
        report["contentDigest"] = seen.content if seen else None
        report["contentMatches"] = seen.content == receipt.content if seen and seen.content else None
    report["warnings"] = [SHARE_DIRTY_WARNING] if seen and seen.share_dirty else []
    return report


def observe(store: NotesStore, *, note: str | None = None, receipt: Receipt | None = None, wait: float = 0) -> dict:
    """Report one note's or one receipt's sync state, waiting up to ``wait`` seconds while it is pending."""
    started = time.monotonic()
    report = _report(store, note, receipt)
    while report["state"] == "pending":
        remaining = wait - (time.monotonic() - started)
        if remaining <= 0:
            break
        time.sleep(min(POLL_SECONDS, remaining))
        report = _report(store, note, receipt)
    report["waitedSeconds"] = round(time.monotonic() - started, 1) if wait else 0
    report["timedOut"] = bool(wait) and report["state"] == "pending"
    return report


def before_write(payload: dict) -> Observation | None:
    """The note's state before a guarded write, or None when no receipt can be made."""
    identifier = payload.get("identifier")
    if not payload.get("ifRevision") or payload.get("dryRun") or not isinstance(identifier, str):
        return None
    try:
        # A helper pointed at another database writes somewhere this store can't see.
        helper_store = os.environ.get("NOTESCTL_PRIVATE_STORE")
        if helper_store and Path(helper_store).resolve() != resolve_store_path().resolve():
            return None
        with NotesStore() as store:
            if not _schema_supported(store):
                return None
            pk = _find(store, identifier)
            seen = _observe(store, pk, content=False) if pk is not None else None
    except Exception:  # noqa: BLE001 - a receipt is optional and must never stop a write
        return None
    if seen is None or seen.icloud is None or seen.server_unreadable or seen.local is None:
        return None
    return seen


def after_write(before: Observation | None, result: dict) -> str | None:
    """The receipt for a write that saved a change, or None."""
    # The helper adds pushState only when it saved something.
    if before is None or result.get("pushState") not in ("queued", "stranded"):
        return None
    try:
        with NotesStore() as store:
            pk = _find(store, before.identifier)
            if pk is None:
                return None
            after = _observe(store, pk, content=True)
        if after.content is None or after.local is None:
            return None
        if after.icloud and after.local <= before.local:
            return None
        receipt = Receipt(after.identifier, after.local, before.server, after.content).encode()
        return receipt if len(receipt) <= MAX_RECEIPT_CHARS else None
    except Exception:  # noqa: BLE001 - the write is saved; report it even without a receipt
        return None

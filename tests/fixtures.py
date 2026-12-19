"""Synthetic NoteStore.sqlite builder for tests.

Never touch the live Notes database in tests. Build a minimal but realistic
CoreData-shaped store in a temp directory and point NotesStore at it.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path

from notesctl.store import ENTITY

APPLE_EPOCH = 978307200


def _apple_ts(unix_ts: float) -> float:
    return float(unix_ts) - APPLE_EPOCH


# Columns modeled on the real ZICCLOUDSYNCINGOBJECT superset used by NotesCTL.
_OBJECT_COLUMNS = [
    ("Z_PK", "INTEGER PRIMARY KEY"),
    ("Z_ENT", "INTEGER"),
    ("Z_OPT", "INTEGER"),
    ("ZIDENTIFIER", "TEXT"),
    ("ZNAME", "TEXT"),
    ("ZACCOUNTNAMEFORACCOUNTLISTSORTING", "TEXT"),
    ("ZTITLE1", "TEXT"),
    ("ZTITLE2", "TEXT"),
    ("ZFALLBACKTITLE", "TEXT"),
    ("ZSNIPPET", "TEXT"),
    ("ZFOLDER", "INTEGER"),
    ("ZPARENT", "INTEGER"),
    # Notes keep their account in ZACCOUNT7, folders in ZACCOUNT8, and
    # attachments in ZACCOUNT1 — the live per-entity split NotesCTL has to
    # resolve without naming one column per entity.
    ("ZACCOUNT1", "INTEGER"),
    ("ZACCOUNT7", "INTEGER"),
    ("ZACCOUNT8", "INTEGER"),
    ("ZNOTE", "INTEGER"),
    ("ZPARENTATTACHMENT", "INTEGER"),
    ("ZNOTEDATA", "INTEGER"),
    ("ZMEDIA", "INTEGER"),
    ("ZFOLDERTYPE", "INTEGER"),
    ("ZSMARTFOLDERQUERYJSON", "TEXT"),
    ("ZISPINNED", "INTEGER"),
    ("ZHASCHECKLIST", "INTEGER"),
    ("ZHASEMPHASIS", "INTEGER"),
    ("ZISSYSTEMPAPER", "INTEGER"),
    ("ZMARKEDFORDELETION", "INTEGER"),
    ("ZNEEDSTOBEFETCHEDFROMCLOUD", "INTEGER"),
    ("ZNEEDSINITIALFETCHFROMCLOUD", "INTEGER"),
    ("ZCREATIONDATE3", "REAL"),
    ("ZMODIFICATIONDATE1", "REAL"),
    ("ZFILENAME", "TEXT"),
    ("ZTYPEUTI", "TEXT"),
    ("ZURLSTRING", "TEXT"),
    ("ZFILESIZE", "INTEGER"),
    ("ZDISPLAYTEXT", "TEXT"),
    ("ZSTANDARDIZEDCONTENT", "TEXT"),
    ("ZNOTE1", "INTEGER"),
    ("ZTYPEUTI1", "TEXT"),
    ("ZALTTEXT", "TEXT"),
    ("ZTOKENCONTENTIDENTIFIER", "TEXT"),
    ("ZISPASSWORDPROTECTED", "INTEGER"),
    ("ZPASSWORDHINT", "TEXT"),
    ("ZISSHARED", "INTEGER"),
    ("ZSERVERSHAREDATA", "BLOB"),
    ("ZHOSTAPPLICATIONIDENTIFIER", "TEXT"),
    ("ZLASTVIEWEDMODIFICATIONDATE", "REAL"),
    ("ZGENERATION", "INTEGER"),
]


class StoreBuilder:
    """Assemble a synthetic NoteStore.sqlite for read-path tests."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path)
        self._pk = 0
        self._build_schema()

    def _build_schema(self) -> None:
        cols = ", ".join(f"{name} {decl}" for name, decl in _OBJECT_COLUMNS)
        self.conn.execute(f"CREATE TABLE ZICCLOUDSYNCINGOBJECT ({cols})")
        self.conn.execute(
            "CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, Z_OPT INTEGER, "
            "ZNOTE INTEGER, ZDATA BLOB, ZCRYPTOTAG BLOB)"
        )
        self.conn.execute(
            "CREATE TABLE Z_PRIMARYKEY (Z_ENT INTEGER PRIMARY KEY, Z_NAME TEXT, Z_SUPER INTEGER, Z_MAX INTEGER)"
        )
        for name, ent in ENTITY.items():
            self.conn.execute(
                "INSERT INTO Z_PRIMARYKEY (Z_ENT, Z_NAME, Z_SUPER, Z_MAX) VALUES (?,?,?,?)",
                (ent, name.title(), 0, 0),
            )
        self.conn.commit()

    def _next_pk(self) -> int:
        self._pk += 1
        return self._pk

    def _insert_object(self, ent: int, **fields) -> int:
        pk = self._next_pk()
        columns = ["Z_PK", "Z_ENT"]
        values: list = [pk, ent]
        for key, value in fields.items():
            columns.append(key)
            values.append(value)
        placeholders = ", ".join("?" for _ in columns)
        self.conn.execute(
            f"INSERT INTO ZICCLOUDSYNCINGOBJECT ({', '.join(columns)}) VALUES ({placeholders})",
            values,
        )
        return pk

    def add_account(self, name: str = "iCloud", identifier: str = "acct-1") -> int:
        return self._insert_object(ENTITY["account"], ZNAME=name, ZIDENTIFIER=identifier, ZMARKEDFORDELETION=0)

    def add_folder(
        self,
        title: str,
        account_id: int,
        parent_id: int | None = None,
        folder_type: int = 0,
        identifier: str | None = None,
        smart_query_json: str | None = None,
        marked_for_deletion: int = 0,
        needs_initial_fetch: int = 0,
        share_data: bytes | None = None,
    ) -> int:
        return self._insert_object(
            ENTITY["folder"],
            ZTITLE2=title,
            ZACCOUNT8=account_id,
            ZPARENT=parent_id,
            ZFOLDERTYPE=folder_type,
            ZIDENTIFIER=identifier or f"folder-{title}",
            ZSMARTFOLDERQUERYJSON=smart_query_json,
            ZMARKEDFORDELETION=marked_for_deletion,
            ZNEEDSINITIALFETCHFROMCLOUD=needs_initial_fetch,
            ZSERVERSHAREDATA=share_data,
        )

    def add_note(
        self,
        title: str,
        folder_id: int | None,
        account_id: int | None,
        body: bytes | str | None = None,
        pinned: int = 0,
        created: float = 1_700_000_000.0,
        modified: float = 1_700_000_100.0,
        identifier: str | None = None,
        marked_for_deletion: int = 0,
        has_checklist: int = 0,
        snippet: str | None = None,
        system_paper: int = 0,
        password_protected: int = 0,
        password_hint: str | None = None,
        is_shared: int = 0,
        last_viewed: float | None = None,
        needs_fetch: int = 0,
        needs_initial_fetch: int = 0,
        share_data: bytes | None = None,
        host_application: str | None = None,
        account_column: str = "ZACCOUNT7",
    ) -> int:
        """Insert a note row.

        ``account_column`` places the account foreign key on a column other than
        the ZACCOUNT7 this schema uses for notes. Apple's numbering is not stable
        across macOS releases, so a reader that names one column is guessing;
        this lets a test move the key and prove the reader still finds it.
        """
        note_data_pk = None
        if body is not None:
            blob = body if isinstance(body, bytes) else gzip.compress(_fake_note_protobuf(body))
            note_data_pk = self._next_pk()
            self.conn.execute(
                "INSERT INTO ZICNOTEDATA (Z_PK, Z_ENT, ZNOTE, ZDATA) VALUES (?,?,?,?)",
                (note_data_pk, ENTITY["note"], None, blob),
            )
        note_pk = self._insert_object(
            ENTITY["note"],
            ZFALLBACKTITLE=title,
            ZFOLDER=folder_id,
            ZNOTEDATA=note_data_pk,
            ZISPINNED=pinned,
            ZHASCHECKLIST=has_checklist,
            ZCREATIONDATE3=_apple_ts(created),
            ZMODIFICATIONDATE1=_apple_ts(modified),
            ZIDENTIFIER=identifier or f"note-{title}",
            ZMARKEDFORDELETION=marked_for_deletion,
            ZSNIPPET=snippet,
            ZISSYSTEMPAPER=system_paper,
            ZISPASSWORDPROTECTED=password_protected,
            ZPASSWORDHINT=password_hint,
            ZISSHARED=is_shared,
            ZLASTVIEWEDMODIFICATIONDATE=_apple_ts(last_viewed) if last_viewed is not None else None,
            ZNEEDSTOBEFETCHEDFROMCLOUD=needs_fetch,
            ZNEEDSINITIALFETCHFROMCLOUD=needs_initial_fetch,
            ZSERVERSHAREDATA=share_data,
            ZHOSTAPPLICATIONIDENTIFIER=host_application,
            **{account_column: account_id},
        )
        if note_data_pk is not None:
            self.conn.execute("UPDATE ZICNOTEDATA SET ZNOTE=? WHERE Z_PK=?", (note_pk, note_data_pk))
        return note_pk

    def add_media(self, identifier: str | None = None) -> int:
        return self._insert_object(
            ENTITY["media"],
            ZIDENTIFIER=identifier or f"media-{self._pk + 1}",
            ZMARKEDFORDELETION=0,
        )

    def add_attachment(
        self,
        note_id: int,
        uti: str = "public.jpeg",
        filename: str = "image.jpg",
        identifier: str | None = None,
        file_size: int = 1024,
        url: str | None = None,
        media_id: int | None = None,
        generation: int = 1,
        parent_attachment_id: int | None = None,
        account_id: int | None = None,
    ) -> int:
        return self._insert_object(
            ENTITY["attachment"],
            ZACCOUNT1=account_id,
            ZNOTE=note_id,
            ZTYPEUTI=uti,
            ZFILENAME=filename,
            ZIDENTIFIER=identifier or f"att-{note_id}",
            ZFILESIZE=file_size,
            ZURLSTRING=url,
            ZMEDIA=media_id,
            ZGENERATION=generation,
            ZPARENTATTACHMENT=parent_attachment_id,
            ZMARKEDFORDELETION=0,
        )

    def add_tag(self, display: str, identifier: str | None = None) -> int:
        return self._insert_object(
            ENTITY["hashtag"],
            ZDISPLAYTEXT=display,
            ZSTANDARDIZEDCONTENT=display.lower(),
            ZIDENTIFIER=identifier or f"tag-{display}",
            ZMARKEDFORDELETION=0,
        )

    def add_inline_hashtag(
        self,
        note_id: int,
        display: str,
        token: str | None = None,
        identifier: str | None = None,
    ) -> int:
        token_value = token or display.upper()
        alt_text = display if display.startswith("#") else f"#{display}"
        return self.add_inline_token(
            note_id,
            uti="com.apple.notes.inlinetextattachment.hashtag",
            alt_text=alt_text,
            token=token_value,
            identifier=identifier or f"inline-tag-{note_id}-{display}",
        )

    def add_inline_token(
        self,
        note_id: int,
        *,
        uti: str,
        alt_text: str,
        token: str,
        identifier: str,
    ) -> int:
        return self._insert_object(
            ENTITY["inline_attachment"],
            ZNOTE1=note_id,
            ZTYPEUTI1=uti,
            ZALTTEXT=alt_text,
            ZTOKENCONTENTIDENTIFIER=token,
            ZIDENTIFIER=identifier,
            ZMARKEDFORDELETION=0,
        )

    def add_attachment_with_asset(
        self,
        note_id: int,
        account_identifier: str,
        *,
        uti: str = "public.jpeg",
        filename: str = "image.jpg",
        identifier: str | None = None,
        file_size: int = 1024,
        asset_bytes: bytes = b"fake-image-bytes",
        media_identifier: str | None = None,
        generation: int = 1,
        layout: str = "legacy",
        parent_attachment_id: int | None = None,
        account_id: int | None = None,
    ) -> tuple[int, Path]:
        att_id = identifier or f"att-{note_id}"
        media_id = media_identifier or att_id
        media_pk = self.add_media(identifier=media_id)
        attachment_pk = self.add_attachment(
            note_id,
            uti=uti,
            filename=filename,
            identifier=att_id,
            file_size=file_size,
            media_id=media_pk,
            generation=generation,
            parent_attachment_id=parent_attachment_id,
            account_id=account_id,
        )
        if layout == "legacy":
            media_path = self.path.parent / "Accounts" / account_identifier / "Media" / att_id
            media_path.parent.mkdir(parents=True, exist_ok=True)
            media_path.write_bytes(asset_bytes)
            return attachment_pk, media_path
        media_path = (
            self.path.parent
            / "Accounts"
            / account_identifier
            / "Media"
            / media_id
            / str(generation)
            / filename
        )
        media_path.parent.mkdir(parents=True, exist_ok=True)
        media_path.write_bytes(asset_bytes)
        return attachment_pk, media_path

    def add_preview_asset(
        self,
        account_identifier: str,
        attachment_identifier: str,
        *,
        asset_bytes: bytes = b"fake-preview-png",
        size: tuple[int, int] | None = (1024, 576),
        extension: str = "",
        index: int = 1,
        layout: str = "bundle",
        generation: str = "1_F6A38637-887B-441A-8989-65CD76F25FB6",
        filename: str = "Preview.png",
    ) -> Path:
        """Write the thumbnail Notes renders for a link card or document.

        A live entry is named ``<identifier>-1-1024x576-0`` with **no
        extension**, and that entry is a *directory* holding
        ``<n>_<uuid>/Preview.png`` (``layout="bundle"``, the default).
        ``layout="flat"`` writes the older single-file form; pass
        ``extension=".png"`` for its suffixed variant, or ``size=None`` for a
        bare identifier name.

        Returns the image FILE either way, never the bundle directory.
        """
        name = attachment_identifier
        if size is not None:
            name += f"-{index}-{size[0]}x{size[1]}-0"
        entry = (
            self.path.parent
            / "Accounts"
            / account_identifier
            / "Previews"
            / f"{name}{extension}"
        )
        preview = entry if layout == "flat" else entry / generation / filename
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_bytes(asset_bytes)
        return preview

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


def _fake_note_protobuf(text: str) -> bytes:
    """Minimal protobuf-ish payload whose length-delimited field 2 carries note text.

    Shaped so the heuristic decoder and a real AttributeRun decoder can both find
    the note string, without depending on the exact Apple wire format.
    """
    encoded = text.encode("utf-8")
    # field 2, wire type 2 (length-delimited): tag = (2 << 3) | 2 = 0x12
    out = bytearray([0x12])
    length = len(encoded)
    while True:
        byte = length & 0x7F
        length >>= 7
        if length:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    out.extend(encoded)
    return bytes(out)


def build_basic_store(path: Path) -> Path:
    """A small, representative store used across read-path tests."""
    smart_query = json.dumps(
        {
            "entity": "note",
            "type": {
                "and": [
                    {"deleted": False},
                    {"and": [{"checklistCompleted": True}, {"tag": "work"}]},
                ]
            },
        }
    )
    b = StoreBuilder(path)
    acct = b.add_account(identifier="acct-1")
    notes_folder = b.add_folder("Notes", acct, identifier="folder-notes")
    projects = b.add_folder("Projects", acct, identifier="folder-projects")
    b.add_folder("Sub", acct, parent_id=projects, identifier="folder-sub")
    b.add_folder(
        "Recent",
        acct,
        folder_type=2,
        smart_query_json=smart_query,
        identifier="smart-1",
    )
    n1 = b.add_note("Welcome", notes_folder, acct, body="Welcome to NotesCTL\nSecond line", pinned=1)
    groceries = b.add_note("Groceries", notes_folder, acct, body="Milk\nEggs\nBread", has_checklist=1)
    roadmap = b.add_note("Roadmap", projects, acct, body="Ship NotesCTL v1\nTagged with #personal")
    b.add_inline_hashtag(roadmap, "work", token="WORK")
    b.add_inline_hashtag(groceries, "personal", token="PERSONAL")
    b.add_attachment_with_asset(
        n1,
        "acct-1",
        uti="public.jpeg",
        filename="hello.jpg",
        identifier="att-welcome",
        asset_bytes=b"welcome-image-bytes",
        layout="legacy",
    )
    b.add_attachment(
        n1,
        uti="public.url",
        filename="",
        identifier="att-link-card",
        url="https://example.com/welcome",
        file_size=0,
    )
    trash_folder = b.add_folder("Trash", acct, folder_type=1, identifier="folder-trash")
    b.add_note(
        "Recently Deleted Item",
        trash_folder,
        acct,
        body="Still visible",
        marked_for_deletion=0,
        identifier="note-trash-visible",
    )
    b.add_note(
        "Quick Scratch",
        notes_folder,
        acct,
        body="A quick note",
        system_paper=1,
        modified=1_700_000_500.0,
        identifier="note-quick",
    )
    b.add_note(
        "Deleted Draft",
        trash_folder,
        acct,
        body="Gone",
        marked_for_deletion=1,
        identifier="note-trash",
    )
    b.add_note(
        "Secrets",
        notes_folder,
        acct,
        body="encrypted-body-should-not-decode",
        password_protected=1,
        password_hint="hint123",
        identifier="note-locked",
    )
    voice_note = b.add_note("Voice Memo", notes_folder, acct, body="Recording attached", identifier="note-voice")
    b.add_attachment_with_asset(
        voice_note,
        "acct-1",
        uti="com.apple.m4a-audio",
        filename="memo.m4a",
        identifier="att-audio",
        media_identifier="media-audio-1",
        asset_bytes=b"fake-audio-bytes",
        layout="modern",
    )
    b.add_tag("work")
    b.add_tag("personal")
    b.commit()
    b.close()
    return path

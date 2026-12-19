from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path

import pytest

from notesctl import cli
from notesctl.store import NotesStore
from tests.fixtures import StoreBuilder


def _malicious_store(tmp_path: Path, field: str, value: str) -> tuple[Path, int]:
    db = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(db)
    account_identifier = value if field == "account" else "ACCT"
    account = builder.add_account(identifier=account_identifier)
    folder = builder.add_folder("Notes", account)
    note = builder.add_note("Hostile asset", folder, account, body="audio")
    media = builder.add_media(identifier=value if field == "media" else "MEDIA")
    attachment = builder.add_attachment(
        note,
        uti="public.audio",
        filename=value if field == "filename" else "audio.m4a",
        identifier=value if field == "attachment" else "ATT",
        media_id=media,
        generation=1,
    )
    if field == "generation":
        builder.conn.execute(
            "UPDATE ZICCLOUDSYNCINGOBJECT SET ZGENERATION=? WHERE Z_PK=?",
            (value, attachment),
        )
    if field == "media_filename":
        column = "ZFILENAME"
        builder.conn.execute(
            f"UPDATE ZICCLOUDSYNCINGOBJECT SET {column}=? WHERE Z_PK=?",
            (value, media),
        )
    builder.commit()
    builder.close()
    return db, note


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("account", "../caller"),
        ("account", "/tmp/caller"),
        ("attachment", "../caller"),
        ("attachment", "/tmp/caller"),
        ("media", "../caller"),
        ("media", "/tmp/caller"),
        ("filename", "../sentinel.m4a"),
        ("filename", "/tmp/sentinel.m4a"),
        ("generation", "../caller"),
        ("media_filename", "../sentinel.m4a"),
    ],
)
def test_database_path_components_never_produce_asset_paths(tmp_path, field, value):
    db, note = _malicious_store(tmp_path, field, value)
    with NotesStore(db) as store:
        attachment = store.attachments(note_id=note)[0]
    assert attachment["paths"] == []
    assert attachment["assetPaths"] == []
    assert attachment["previewPath"] is None


def test_symlinked_audio_never_reaches_transcription_helper_argv(
    tmp_path, monkeypatch, capsys
):
    db, note = _malicious_store(tmp_path, "media", "MEDIA")
    media = tmp_path / "Accounts/ACCT/Media/MEDIA/1/audio.m4a"
    media.parent.mkdir(parents=True)
    sentinel = tmp_path / "caller-sentinel.m4a"
    sentinel.write_bytes(b"caller-owned-audio")
    media.symlink_to(sentinel)
    helper = tmp_path / "notesctl-transcribe"
    helper.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    helper.chmod(0o755)
    dispatched = []
    monkeypatch.setattr(cli, "resolve_binary_path", lambda *_args: helper)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda argv, **kwargs: dispatched.append(argv),
    )

    with NotesStore(db) as store:
        code = cli.run_transcribe(
            store,
            Namespace(note_id=str(note), stored=False, locale="en-US", json=True),
        )

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["transcripts"][0]["code"] == "asset_unavailable"
    assert dispatched == []
    assert str(sentinel) not in json.dumps(payload)

"""Staging rules for the MCP attachment tools: what may be read, and what the CLI receives."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
from pathlib import Path

import pytest

from notesctl.mcp import attachments
from notesctl.mcp.attachments import staged_attachment
from notesctl.mcp.jsonrpc import JsonRpcError


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({"version": 1, "mcp.attach-roots": [str(allowed)]}), encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(prefs))
    return allowed


def _rejected(arguments: dict, message: str) -> None:
    with pytest.raises(JsonRpcError) as caught:
        with staged_attachment(arguments):
            pass
    assert message in str(caught.value)


def test_mac_path_is_copied_privately_and_removed(root: Path) -> None:
    source = root / "Sub" / "scan.pdf"
    source.parent.mkdir()
    source.write_bytes(b"%PDF scan")
    with staged_attachment({"mac_path": str(source)}) as staged:
        copy = Path(staged["path"])
        assert copy.read_bytes() == b"%PDF scan" and copy != source
        assert oct(copy.stat().st_mode & 0o777) == "0o600"
        assert staged["filename"] == "scan.pdf"
    assert not copy.exists() and source.exists()


def test_upload_needs_a_filename_and_valid_bounded_base64(root: Path, monkeypatch) -> None:
    encoded = base64.b64encode(b"hello").decode()
    with staged_attachment({"data_base64": encoded, "filename": "hello.txt", "uti": "public.plain-text"}) as staged:
        assert Path(staged["path"]).read_bytes() == b"hello"
    _rejected({"data_base64": encoded}, "needs filename")
    _rejected({"data_base64": "not base64!", "filename": "a.txt"}, "not valid base64")
    _rejected({"data_base64": encoded, "filename": "../a.txt"}, "one safe filename")
    _rejected({"data_base64": "", "filename": "a.txt"}, "empty")
    monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", 4)
    _rejected({"data_base64": encoded, "filename": "a.txt"}, "upload limit")


def test_exactly_one_source(root: Path) -> None:
    _rejected({}, "exactly one file source")
    _rejected({"mac_path": str(root / "x"), "data_base64": "eA==", "filename": "x"}, "exactly one file source")


def test_mac_path_refuses_hidden_escaping_oversized_and_changing_files(root: Path, tmp_path: Path, monkeypatch) -> None:
    (root / "Sub").mkdir()
    hidden = root / ".private" / "key.txt"
    hidden.parent.mkdir()
    hidden.write_text("secret")
    _rejected({"mac_path": str(hidden)}, "hidden")

    # A symlinked parent folder that leads outside the allowed folders is judged by where the file really is.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "doc.txt").write_text("outside")
    (root / "shortcut").symlink_to(outside)
    _rejected({"mac_path": str(root / "shortcut" / "doc.txt")}, "outside the folders")
    # A path outside them gets the same answer whether or not it exists, so it reveals nothing.
    _rejected({"mac_path": str(outside / "missing.txt")}, "outside the folders")
    _rejected({"mac_path": str(root / "Sub")}, "regular file")

    big = root / "big.bin"
    big.write_bytes(b"12345")
    monkeypatch.setattr(attachments, "MAX_ATTACHMENT_BYTES", 4)
    _rejected({"mac_path": str(big)}, "attachment limit")
    monkeypatch.setattr(attachments, "MAX_ATTACHMENT_BYTES", 64)

    real_fstat = os.fstat
    calls = []

    def growing_fstat(descriptor: int) -> os.stat_result:
        calls.append(descriptor)
        result = real_fstat(descriptor)
        if len(calls) == 2:  # the check after reading sees a different file
            values = list(result)
            values[6] += 1  # st_size
            return os.stat_result(values)
        return result

    monkeypatch.setattr(attachments.os, "fstat", growing_fstat)
    _rejected({"mac_path": str(big)}, "changed while it was being read")


def test_a_copy_left_by_a_killed_server_is_removed_after_a_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    old, recent = tmp_path / "notesctl-mcp-attach-old", tmp_path / "notesctl-mcp-attach-recent"
    for directory in (old, recent):
        directory.mkdir()
        (directory / "attachment").write_bytes(b"x")
    os.utime(old, (0, 0))
    with staged_attachment({"data_base64": base64.b64encode(b"hello").decode(), "filename": "hello.txt"}):
        assert not old.exists() and recent.exists()


def test_mac_path_gives_up_when_macos_is_waiting_for_an_answer(root: Path, monkeypatch) -> None:
    file = root / "photo.png"
    file.write_bytes(b"picture")
    answered, closed = threading.Event(), threading.Event()
    real_open, real_close = os.open, os.close
    late: list[int] = []

    def blocking_open(path, flags, *args, **kwargs):
        if path != str(file):
            return real_open(path, flags, *args, **kwargs)
        answered.wait(10)
        late.append(real_open(path, flags, *args, **kwargs))
        return late[-1]

    def recording_close(descriptor):
        real_close(descriptor)
        if descriptor in late:
            closed.set()

    monkeypatch.setattr(attachments.os, "open", blocking_open)
    monkeypatch.setattr(attachments.os, "close", recording_close)
    monkeypatch.setattr(attachments, "OPEN_TIMEOUT", 0.2)

    # The body never runs, so nothing is written, however late the answer comes.
    _rejected({"mac_path": str(file)}, "Click Allow there, then try again")
    answered.set()
    assert closed.wait(10)


def test_mac_path_checks_the_open_file_within_the_same_deadline(root: Path, monkeypatch) -> None:
    file = root / "photo.png"
    file.write_bytes(b"picture")
    real_open, answered, folders = os.open, threading.Event(), []

    def second_folder_open_blocks(path, *args, **kwargs):
        if path == str(root):
            folders.append(path)
            if len(folders) == 2:
                answered.wait(10)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(attachments.os, "open", second_folder_open_blocks)
    monkeypatch.setattr(attachments, "OPEN_TIMEOUT", 0.2)
    _rejected({"mac_path": str(file)}, "Click Allow there, then try again")
    answered.set()


@pytest.mark.parametrize("linked", [False, True])
def test_mac_path_opens_only_the_allowed_folder_the_file_is_in(root: Path, tmp_path: Path, monkeypatch, linked) -> None:
    # Opening a folder is what makes macOS ask about it, so one attach must not touch the others.
    others = [tmp_path / name for name in ("first", "last")]
    for folder in others:
        folder.mkdir()
    (root / "photo.png").write_bytes(b"picture")
    if linked:
        (tmp_path / "Media").symlink_to(root)
        root = tmp_path / "Media"
    monkeypatch.setattr(attachments.preferences, "get", lambda _key: [str(others[0]), str(root), str(others[1])])
    file = root / "photo.png"
    opened: list[str] = []
    real_open = os.open
    monkeypatch.setattr(attachments.os, "open", lambda path, *args, **kw: opened.append(str(path)) or real_open(path, *args, **kw))

    with staged_attachment({"mac_path": str(file)}):
        pass
    assert str(root) in opened
    assert not {str(folder) for folder in others} & set(opened)

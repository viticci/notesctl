from __future__ import annotations

import json
import os

import pytest

from notesctl import cli, compose, private
from notesctl.capability_consumer import resolve_file_uri, rewrite_for_subprocess
from notesctl.capability_plan import CAPABILITY_URI_PREFIX
from notesctl.host_capabilities import CAPABILITY_ENV, CapabilityError
from notesctl.input_io import read_bounded_utf8_file


def test_resolver_duplicates_only_mapped_regular_file(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    descriptor = os.open(source, os.O_RDONLY)
    opaque = "a" * 32
    monkeypatch.setenv(CAPABILITY_ENV, json.dumps({opaque: descriptor}))
    duplicate = resolve_file_uri(CAPABILITY_URI_PREFIX + opaque)
    try:
        assert duplicate is not None
        assert duplicate != descriptor
        assert os.read(duplicate, 7) == b"payload"
    finally:
        os.close(duplicate)
        os.close(descriptor)


def test_resolver_rejects_unmapped_and_malformed_capabilities(monkeypatch):
    monkeypatch.setenv(CAPABILITY_ENV, "{}")
    with pytest.raises(CapabilityError, match="missing"):
        resolve_file_uri(CAPABILITY_URI_PREFIX + "b" * 32)
    monkeypatch.setenv(CAPABILITY_ENV, '{"bad": 4}')
    with pytest.raises(CapabilityError, match="malformed"):
        resolve_file_uri(CAPABILITY_URI_PREFIX + "bad")


def test_recursive_subprocess_rewrite_returns_inherited_fd(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    descriptor = os.open(source, os.O_RDONLY)
    opaque = "c" * 32
    monkeypatch.setenv(CAPABILITY_ENV, json.dumps({opaque: descriptor}))
    rewritten, passed = rewrite_for_subprocess(
        {"blocks": [{"type": "attachment", "file": CAPABILITY_URI_PREFIX + opaque}]}
    )
    try:
        assert rewritten["blocks"][0]["file"] == f"/dev/fd/{passed[0]}"
        assert os.read(passed[0], 7) == b"payload"
    finally:
        for inherited in passed:
            os.close(inherited)
        os.close(descriptor)


def test_capability_like_user_text_is_never_rewritten(monkeypatch):
    monkeypatch.setenv(CAPABILITY_ENV, "{}")
    literal = CAPABILITY_URI_PREFIX + "d" * 32
    rewritten, passed = rewrite_for_subprocess(
        {"title": literal, "blocks": [{"type": "body", "text": literal}]}
    )
    assert rewritten == {
        "title": literal,
        "blocks": [{"type": "body", "text": literal}],
    }
    assert passed == ()


def test_private_helper_receives_capability_fd_through_pass_fds(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    descriptor = os.open(source, os.O_RDONLY)
    opaque = "e" * 32
    monkeypatch.setenv(CAPABILITY_ENV, json.dumps({opaque: descriptor}))
    helper = tmp_path / "notesctl-private"
    helper.write_text("helper", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setattr(private, "private_path", lambda: helper)
    monkeypatch.setattr(private, "private_available", lambda: True)

    def fake_run(_argv, **kwargs):
        passed = kwargs["pass_fds"]
        assert len(passed) == 1
        assert os.pread(passed[0], 7, 0) == b"payload"
        request = json.loads(kwargs["input"])
        assert request["filePath"] == f"/dev/fd/{passed[0]}"
        assert kwargs["env"]["NOTESCTL_PRIVATE_CAPABILITY_FDS"] == str(passed[0])
        return __import__("subprocess").CompletedProcess(
            _argv, 0, stdout='{"status":"ok"}', stderr=""
        )

    monkeypatch.setattr(private.subprocess, "run", fake_run)
    try:
        result = private.private_call_result(
            {"action": "add_attachment", "filePath": CAPABILITY_URI_PREFIX + opaque}
        )
        assert result.status == "ok"
    finally:
        os.close(descriptor)


def test_raw_hosted_file_path_fails_before_open(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_text("payload", encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    monkeypatch.setenv(CAPABILITY_ENV, "{}")
    with pytest.raises(ValueError, match="caller-provided file capability"):
        read_bounded_utf8_file(str(source), label="test input", max_bytes=100)


def test_raw_broker_nested_attachment_path_fails_closed(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    monkeypatch.setenv(CAPABILITY_ENV, "{}")
    with pytest.raises(ValueError, match="caller-provided file capability"):
        compose.normalize_blocks([{"type": "attachment", "file": str(source)}])


def test_raw_host_child_cli_rejects_nested_path_before_private_dispatch(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    monkeypatch.setenv(CAPABILITY_ENV, "{}")
    dispatched = []
    monkeypatch.setattr(
        private,
        "private_call_result",
        lambda _payload: dispatched.append(True),
    )
    code = cli.main(
        [
            "compose",
            "--mode",
            "create",
            "--title",
            "Blocked",
            "--blocks",
            json.dumps([{"type": "attachment", "file": str(source)}]),
            "--json",
        ]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out)["code"] == "invalid_request"
    assert dispatched == []

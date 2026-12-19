import json
from argparse import Namespace

import pytest

from notesctl import compose
from notesctl.capability_plan import plan_explicit_input_files
from notesctl.pasteboard_client import PasteboardItem
from notesctl.url_policy import validate_note_url


@pytest.mark.parametrize(
    "value",
    [
        "file:///tmp/x",
        "data:text/plain,x",
        "relative/path",
        "bare local",
        "javascript:x",
        "http:///missing",
    ],
)
def test_url_policy_rejects_local_and_malformed_urls(value):
    with pytest.raises(ValueError):
        validate_note_url(value)


def test_rich_links_accept_only_http_https():
    with pytest.raises(ValueError, match="http or https"):
        compose.normalize_blocks([{"type": "link", "url": "mailto:a@example.com"}])
    assert compose.normalize_blocks([{"type": "link", "url": "https://example.com"}])


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9393/",
        "http://192.168.1.1/status",
        "http://169.254.169.254/latest",
        "http://[::1]/",
        "http://localhost/",
        "http://LOCALHOST./",
        "http://router/",
        "http://printer.local/",
        "https://mac.tail0000.ts.net/notesctl",
        "http://2130706433/",
        "http://0x7f.1/",
        "http://user@10.0.0.1/",
    ],
)
def test_rich_links_refuse_ip_and_local_network_hosts(url):
    # Building the card downloads the page from this Mac.
    with pytest.raises(ValueError, match="public host"):
        compose.normalize_blocks([{"type": "link", "url": url}])
    plain = compose.normalize_blocks([{"type": "link", "url": url, "linkMode": "raw"}])
    assert plain[0]["url"] == url


@pytest.mark.parametrize(
    "url",
    [
        "shortcuts://run-shortcut?name=x",
        "x-apple.systempreferences:com.apple.preference.security",
        "smb://attacker.example/share",
        "vnc://attacker.example",
        "applescript://com.apple.scripteditor?action=new",
    ],
)
def test_note_links_refuse_schemes_that_run_or_mount_something(url):
    with pytest.raises(ValueError, match="not allowed"):
        validate_note_url(url)


def test_note_links_accept_web_mail_phone_and_notes_schemes():
    for url in (
        "https://example.com",
        "mailto:a@example.com",
        "tel:+390000000",
        "applenotes:note/0A1B2C3D-0000-4000-8000-000000000042",
        "notesctl://note/0A1B2C3D-0000-4000-8000-000000000042",
    ):
        assert validate_note_url(url) == url


def test_inline_run_uses_shared_url_policy():
    with pytest.raises(ValueError):
        compose.normalize_blocks(
            [{"type": "body", "runs": [{"text": "x", "link": "file:///tmp/x"}]}]
        )


@pytest.mark.parametrize(
    "filename", ["", ".", "..", "a/b", "a\\b", "bad\0name", "x" * 256]
)
def test_attachment_filename_is_one_safe_leaf(filename):
    with pytest.raises(ValueError):
        compose.normalize_blocks(
            [{"type": "attachment", "file": "/tmp/x", "filename": filename}]
        )


def test_one_pasteboard_snapshot_is_reused_for_all_blocks(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "notesctl.capability_plan.read_pasteboard",
        lambda: (
            calls.append(1)
            or PasteboardItem(filename="x.bin", uti="public.data", data=b"x")
        ),
    )
    blocks = [{"type": "attachment", "pasteboard": True}] * 2
    argv, bundle = plan_explicit_input_files(
        ["compose", "--blocks", json.dumps(blocks)],
        Namespace(command="compose", blocks=json.dumps(blocks), file=None),
    )
    try:
        assert len(calls) == 1
        assert "pasteboard" not in " ".join(argv)
    finally:
        bundle.close()


def test_utf8_readers_drop_one_leading_byte_order_mark(tmp_path):
    import io

    from notesctl.input_io import read_bounded_utf8_file, read_bounded_utf8_stream

    source = tmp_path / "plan.md"
    source.write_bytes("﻿# Trip Plan\n\nDay 1\n".encode())
    assert read_bounded_utf8_file(str(source), label="test", max_bytes=100) == "# Trip Plan\n\nDay 1\n"
    assert (
        read_bounded_utf8_stream(io.BytesIO(source.read_bytes()), label="test", max_bytes=100)
        == "# Trip Plan\n\nDay 1\n"
    )
    assert read_bounded_utf8_stream(io.StringIO("﻿[1]"), label="test", max_bytes=100) == "[1]"
    # Only the first mark is an encoding signature; a second one is content.
    assert read_bounded_utf8_stream(io.StringIO("﻿﻿x"), label="test", max_bytes=100) == "﻿x"

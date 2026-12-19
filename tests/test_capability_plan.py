from __future__ import annotations

import json
import io
import fcntl
import os
from argparse import Namespace

import pytest

from notesctl.capability_plan import (
    CAPABILITY_URI_PREFIX,
    MAX_JSON_INPUT_BYTES,
    plan_explicit_input_files,
)
from notesctl.template_schema import standard_template
from notesctl.template_store import TemplateStore


class _Pipe:
    def __init__(self, payload: bytes):
        self.buffer = io.BytesIO(payload)

    @staticmethod
    def isatty():
        return False

    def read(self, size=-1):
        return self.buffer.read(size)


@pytest.mark.parametrize(
    ("command", "option", "contents"),
    [
        ("import-markdown", "--file", b"# body"),
        ("paper", "--from-svg", b"<svg/>"),
        ("paper", "--drawing-json", b"{}"),
        ("attach", "--file", b"binary\x00data"),
        ("export", "--template-file", b"{}"),
    ],
)
def test_explicit_file_inputs_become_opaque_capabilities(
    tmp_path, command, option, contents
):
    source = tmp_path / "source"
    source.write_bytes(contents)
    argv, bundle = plan_explicit_input_files(
        [command, option, str(source), "--json"], Namespace(command=command)
    )
    try:
        assert argv[2].startswith(CAPABILITY_URI_PREFIX)
        assert str(source) not in argv
        assert len(bundle.fds) == 1
        assert os.pread(bundle.fds[0], len(contents), 0) == contents
    finally:
        bundle.close()


def test_nested_compose_attachment_is_opened_and_preserves_filename(tmp_path):
    attachment = tmp_path / "Report.pdf"
    attachment.write_bytes(b"PDF")
    document = tmp_path / "compose.json"
    document.write_text(
        json.dumps(
            {
                "mode": "create",
                "title": "Test",
                "blocks": [{"type": "attachment", "file": str(attachment)}],
            }
        ),
        encoding="utf-8",
    )

    argv, bundle = plan_explicit_input_files(
        ["compose", "--file", str(document), "--json"], Namespace(command="compose")
    )
    try:
        assert len(bundle.fds) == 2
        normalized = json.loads(os.pread(bundle.fds[-1], MAX_JSON_INPUT_BYTES, 0))
        block = normalized["blocks"][0]
        assert block["file"].startswith(CAPABILITY_URI_PREFIX)
        assert block["filename"] == "Report.pdf"
    finally:
        bundle.close()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_explicit_inputs_reject_symlinks_and_fifos(tmp_path, kind):
    source = tmp_path / "source"
    source.write_text("x", encoding="utf-8")
    candidate = tmp_path / kind
    if kind == "symlink":
        candidate.symlink_to(source)
    else:
        os.mkfifo(candidate)
    with pytest.raises(ValueError, match="regular non-symlink"):
        plan_explicit_input_files(
            ["attach", "--file", str(candidate)], Namespace(command="attach")
        )


def test_json_source_is_bounded_before_host_dispatch(tmp_path):
    source = tmp_path / "large.json"
    source.write_bytes(b" " * (MAX_JSON_INPUT_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        plan_explicit_input_files(
            ["compose", "--file", str(source)], Namespace(command="compose")
        )


def test_open_descriptor_survives_source_rename(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"original")
    argv, bundle = plan_explicit_input_files(
        ["attach", "--file", str(source)], Namespace(command="attach")
    )
    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"replacement")
    replacement.replace(source)
    try:
        assert argv[2].startswith(CAPABILITY_URI_PREFIX)
        assert os.pread(bundle.fds[0], 32, 0) == b"original"
    finally:
        bundle.close()


def test_repeated_attach_file_options_freeze_only_the_parser_selected_source(
    tmp_path,
):
    first = tmp_path / "first.bin"
    second = tmp_path / "second.bin"
    first.write_bytes(b"first")
    second.write_bytes(b"second")

    argv, bundle = plan_explicit_input_files(
        [
            "attach",
            "--file",
            str(first),
            f"--file={second}",
            "--id",
            "NOTE",
        ],
        Namespace(command="attach", from_pasteboard=False),
    )
    try:
        assert str(first) not in argv
        assert str(second) not in argv
        assert argv.count("--file") == 1
        assert os.pread(bundle.fds[0], 32, 0) == b"second"
    finally:
        bundle.close()


def test_nested_attachment_capability_count_is_bounded(tmp_path):
    attachment = tmp_path / "attachment"
    attachment.write_bytes(b"x")
    blocks = [{"type": "attachment", "file": str(attachment)} for _ in range(129)]
    with pytest.raises(ValueError, match="too many capability"):
        plan_explicit_input_files(
            ["compose", "--blocks", json.dumps(blocks)],
            Namespace(command="compose"),
        )


@pytest.mark.parametrize("command", ["compose", "edit"])
def test_piped_document_nested_attachment_becomes_capability(
    tmp_path, monkeypatch, command
):
    attachment = tmp_path / "Piped.bin"
    attachment.write_bytes(b"original")
    if command == "compose":
        document = {
            "mode": "create",
            "title": "Piped",
            "blocks": [{"type": "attachment", "file": str(attachment)}],
        }
        args = Namespace(command=command, file=None, blocks=None)
        argv = [command, "--json"]
    else:
        document = {
            "schemaVersion": 1,
            "operations": [
                {
                    "selector": {"kind": "text", "text": "old"},
                    "replacement": {
                        "blocks": [{"type": "attachment", "file": str(attachment)}]
                    },
                    "expectedCount": 1,
                }
            ],
        }
        args = Namespace(command=command)
        argv = [command, "00000000-0000-4000-8000-000000000000", "--json"]
    monkeypatch.setattr(
        "notesctl.capability_plan.sys.stdin", _Pipe(json.dumps(document).encode())
    )
    rewritten, bundle = plan_explicit_input_files(argv, args)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"changed")
    replacement.replace(attachment)
    try:
        assert "--file" in rewritten
        assert rewritten[-1].startswith(CAPABILITY_URI_PREFIX)
        assert len(bundle.fds) == 2
        assert os.pread(bundle.fds[0], 32, 0) == b"original"
        normalized = json.loads(os.pread(bundle.fds[-1], MAX_JSON_INPUT_BYTES, 0))
        blocks = (
            normalized.get("blocks")
            or normalized["operations"][0]["replacement"]["blocks"]
        )
        assert blocks[0]["file"].startswith(CAPABILITY_URI_PREFIX)
        assert blocks[0]["filename"] == "Piped.bin"
    finally:
        bundle.close()


@pytest.mark.parametrize("payload", [b"{bad", b" " * (MAX_JSON_INPUT_BYTES + 1)])
def test_piped_document_rejects_malformed_and_oversized_input(monkeypatch, payload):
    monkeypatch.setattr("notesctl.capability_plan.sys.stdin", _Pipe(payload))
    with pytest.raises(ValueError):
        plan_explicit_input_files(
            ["compose", "--json"], Namespace(command="compose", file=None, blocks=None)
        )


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_piped_nested_attachment_rejects_unsafe_file(tmp_path, monkeypatch, kind):
    target = tmp_path / "target"
    target.write_bytes(b"x")
    source = tmp_path / kind
    if kind == "symlink":
        source.symlink_to(target)
    else:
        os.mkfifo(source)
    document = {"blocks": [{"type": "attachment", "file": str(source)}]}
    monkeypatch.setattr(
        "notesctl.capability_plan.sys.stdin", _Pipe(json.dumps(document).encode())
    )
    with pytest.raises(ValueError, match="regular non-symlink"):
        plan_explicit_input_files(
            ["compose", "--json"], Namespace(command="compose", file=None, blocks=None)
        )


def test_export_template_dash_is_materialized_client_side(monkeypatch):
    template = b'{"schemaVersion":1}'
    monkeypatch.setattr("notesctl.capability_plan.sys.stdin", _Pipe(template))
    argv, bundle = plan_explicit_input_files(
        ["export", "--template-file", "-", "--note", "1"],
        Namespace(command="export"),
    )
    try:
        value = argv[argv.index("--template-file") + 1]
        assert value.startswith(CAPABILITY_URI_PREFIX)
        materialized = json.loads(os.pread(bundle.fds[0], MAX_JSON_INPUT_BYTES, 0))
        assert materialized["schemaVersion"] == 1
        assert materialized["name"] == "standard-markdown"
        assert materialized["rules"]["attachment.image"]["mode"] == "pattern"
    finally:
        bundle.close()


def test_named_export_template_is_validated_and_materialized_before_host(
    tmp_path, monkeypatch
):
    template_dir = tmp_path / "templates"
    monkeypatch.setenv("NOTESCTL_TEMPLATE_DIR", str(template_dir))
    saved = standard_template()
    saved["description"] = "caller copy"
    TemplateStore(template_dir).save("editorial", saved)

    argv, bundle = plan_explicit_input_files(
        ["export", "--template", "editorial", "--note", "1"],
        Namespace(command="export", template="editorial", template_file=None),
    )
    try:
        assert "--template" not in argv
        token = argv[argv.index("--template-file") + 1]
        assert token.startswith(CAPABILITY_URI_PREFIX)
        materialized = json.loads(os.pread(bundle.fds[0], MAX_JSON_INPUT_BYTES, 0))
        assert materialized["name"] == "editorial"
        assert materialized["description"] == "caller copy"
        assert fcntl.fcntl(bundle.fds[0], fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
    finally:
        bundle.close()


def test_named_template_materializer_never_treats_template_keys_as_attachments(
    monkeypatch
):
    hostile_shape = {
        "schemaVersion": 1,
        "type": "attachment",
        "file": "/tmp/must-not-open",
    }
    monkeypatch.setattr(
        "notesctl.capability_plan.TemplateStore.load",
        lambda _self, _name: hostile_shape,
    )
    monkeypatch.setattr(
        "notesctl.capability_plan.validate_template",
        lambda value: dict(value),
    )
    monkeypatch.setattr(
        "notesctl.capability_plan._add_path",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("template key was treated as an attachment path")
        ),
    )

    argv, bundle = plan_explicit_input_files(
        ["export", "--template", "editorial", "--note", "1"],
        Namespace(command="export", template="editorial", template_file=None),
    )
    try:
        materialized = json.loads(os.pread(bundle.fds[0], MAX_JSON_INPUT_BYTES, 0))
        assert materialized["file"] == "/tmp/must-not-open"
        assert argv[argv.index("--template-file") + 1].startswith(
            CAPABILITY_URI_PREFIX
        )
    finally:
        bundle.close()

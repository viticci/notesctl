from __future__ import annotations

import base64
import json
import os
from argparse import Namespace

import pytest

from notesctl import cli, compose
from notesctl.capability_plan import CAPABILITY_URI_PREFIX, plan_explicit_input_files
from notesctl.host_capabilities import CAPABILITY_ENV
from notesctl.pasteboard_client import PasteboardClientError, read_pasteboard


@pytest.mark.parametrize(
    "pasteboard_flags",
    [
        ["--from-pasteboard"],
        ["--from-pasteboard", "--from-pasteboard"],
    ],
)
def test_binary_pasteboard_attach_becomes_file_capability(
    monkeypatch, pasteboard_flags
):
    payload = b"\x00\xffbinary"
    monkeypatch.setattr(
        "notesctl.pasteboard_client.resolve_binary_path",
        lambda *_args: __import__("pathlib").Path("/bin/echo"),
    )
    monkeypatch.setattr(
        "notesctl.pasteboard_client._run_bounded",
        lambda *_args: (
            0,
            json.dumps(
                {
                    "status": "ok",
                    "kind": "data",
                    "dataBase64": base64.b64encode(payload).decode(),
                    "filename": "image.png",
                    "uti": "public.png",
                }
            ).encode(),
            b"",
        ),
    )
    argv, bundle = plan_explicit_input_files(
        ["attach", *pasteboard_flags, "--id", "NOTE"],
        Namespace(command="attach", from_pasteboard=True),
    )
    try:
        assert not any("--from-pasteboard".startswith(item) for item in argv)
        assert argv[argv.index("--file") + 1].startswith(CAPABILITY_URI_PREFIX)
        assert argv[argv.index("--filename") + 1] == "image.png"
        # The helper derives the UTI from the staged file name.
        assert "--uti" not in argv
        assert os.pread(bundle.fds[0], 100, 0) == payload
    finally:
        bundle.close()


def test_implicit_long_option_abbreviations_are_rejected(capsys):
    assert (
        cli.main(
            [
                "--private",
                "attach",
                "--from-p",
                "--id",
                "00000000-0000-4000-8000-000000000000",
                "--json",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["code"] == "usage_error"


@pytest.mark.parametrize("source", ["blocks", "file", "stdin"])
def test_nested_compose_pasteboard_is_rewritten(monkeypatch, tmp_path, source):
    monkeypatch.setattr(
        "notesctl.capability_plan.read_pasteboard",
        lambda: __import__(
            "notesctl.pasteboard_client", fromlist=["PasteboardItem"]
        ).PasteboardItem(filename="clip.bin", uti="public.data", data=b"clip"),
    )
    block = {"type": "attachment", "pasteboard": True}
    args = Namespace(command="compose", file=None, blocks=None)
    if source == "blocks":
        argv = ["compose", "--blocks", json.dumps([block])]
        args.blocks = argv[-1]
    elif source == "file":
        document = tmp_path / "doc.json"
        document.write_text(json.dumps({"blocks": [block]}), encoding="utf-8")
        argv = ["compose", "--file", str(document)]
        args.file = str(document)
    else:

        class Pipe:
            def isatty(self):
                return False

            def read(self, _size=-1):
                value, self.value = (
                    getattr(self, "value", json.dumps({"blocks": [block]})),
                    "",
                )
                return value

        monkeypatch.setattr("notesctl.capability_plan.sys.stdin", Pipe())
        argv = ["compose"]
    rewritten, bundle = plan_explicit_input_files(argv, args)
    try:
        assert len(bundle.fds) >= 1
        assert all("pasteboard" not in item for item in rewritten)
    finally:
        bundle.close()


def _pasteboard_item(kind, tmp_path):
    from notesctl.pasteboard_client import PasteboardItem

    if kind == "finder-file":
        report = tmp_path / "Report.pdf"
        report.write_bytes(b"%PDF-1.7\n")
        return PasteboardItem(
            filename="Report.pdf", uti="public.file-url", file_path=str(report)
        )
    return PasteboardItem(
        filename="pasteboard.txt", uti="public.utf8-plain-text", data=b"copied text"
    )


@pytest.mark.parametrize("kind", ["finder-file", "copied-text"])
def test_hosted_attach_leaves_the_pasteboard_uti_to_the_helper(
    monkeypatch, tmp_path, kind
):
    item = _pasteboard_item(kind, tmp_path)
    monkeypatch.setattr("notesctl.capability_plan.read_pasteboard", lambda: item)
    argv, bundle = plan_explicit_input_files(
        ["attach", "--from-pasteboard", "--id", "NOTE"],
        Namespace(command="attach", from_pasteboard=True),
    )
    try:
        # The helper refuses a requested UTI that differs from the one it
        # derives from the staged file, such as com.adobe.pdf for Report.pdf.
        assert "--uti" not in argv
        assert item.uti not in argv
        assert argv[argv.index("--filename") + 1] == item.filename
        assert argv[argv.index("--file") + 1].startswith(CAPABILITY_URI_PREFIX)
    finally:
        bundle.close()


@pytest.mark.parametrize("kind", ["finder-file", "copied-text"])
def test_hosted_compose_leaves_the_pasteboard_uti_to_the_helper(
    monkeypatch, tmp_path, kind
):
    item = _pasteboard_item(kind, tmp_path)
    monkeypatch.setattr("notesctl.capability_plan.read_pasteboard", lambda: item)
    blocks = json.dumps(
        [
            {"type": "attachment", "pasteboard": True},
            {"type": "attachment", "pasteboard": True, "uti": "com.example.chosen"},
        ]
    )
    argv, bundle = plan_explicit_input_files(
        ["compose", "--blocks", blocks],
        Namespace(command="compose", file=None, blocks=blocks),
    )
    try:
        planned_text = argv[argv.index("--blocks") + 1]
        planned = json.loads(planned_text)
        assert item.uti not in planned_text
        assert "uti" not in planned[0]
        assert planned[1]["uti"] == "com.example.chosen"
        for block in planned:
            assert block["filename"] == item.filename
            assert block["file"].startswith(CAPABILITY_URI_PREFIX)
            assert "pasteboard" not in block
    finally:
        bundle.close()


@pytest.mark.parametrize("key", ["file", "filePath"])
def test_hosted_compose_refuses_file_and_pasteboard_before_reading_it(
    monkeypatch, tmp_path, key
):
    named = tmp_path / "a.pdf"
    named.write_bytes(b"%PDF-1.7\n")

    def unexpected():
        pytest.fail("the pasteboard was read for a block that also names a file")

    monkeypatch.setattr("notesctl.capability_plan.read_pasteboard", unexpected)
    block = {"type": "attachment", key: str(named), "pasteboard": True}
    blocks = json.dumps([block])
    refusal = "requires exactly one of non-empty 'file' or 'pasteboard': true"
    with pytest.raises(ValueError, match=refusal):
        plan_explicit_input_files(
            ["compose", "--blocks", blocks],
            Namespace(command="compose", file=None, blocks=blocks),
        )
    if key == "file":
        # Direct mode refuses the same block.
        with pytest.raises(ValueError, match=refusal):
            compose.normalize_blocks([block])


@pytest.mark.parametrize("source", ["blocks", "blocks-file", "file", "stdin"])
def test_edit_pasteboard_inputs_fail_before_read_capability_or_host_dispatch(
    monkeypatch, tmp_path, capsys, source
):
    note_id = "00000000-0000-4000-8000-000000000000"
    block = {"type": "attachment", "pasteboard": True}
    document = {
        "schemaVersion": 1,
        "operations": [
            {
                "op": "insert_after",
                "selector": {
                    "kind": "text",
                    "text": "Anchor",
                    "scope": "body",
                },
                "replacement": {"blocks": [block]},
                "expectedCount": 1,
            }
        ],
    }
    argv = ["--private", "edit", note_id]
    if source == "blocks":
        argv.extend(["--insert-after", "Anchor", "--blocks", json.dumps([block])])
    elif source == "blocks-file":
        blocks_file = tmp_path / "blocks.json"
        blocks_file.write_text(json.dumps([block]), encoding="utf-8")
        argv.extend(
            ["--insert-after", "Anchor", "--blocks-file", str(blocks_file)]
        )
    elif source == "file":
        document_file = tmp_path / "edit.json"
        document_file.write_text(json.dumps(document), encoding="utf-8")
        argv.extend(["--file", str(document_file)])
    else:

        class Pipe:
            def __init__(self, value):
                self.value = value

            @staticmethod
            def isatty():
                return False

            def read(self, _size=-1):
                value, self.value = self.value, ""
                return value

        monkeypatch.setattr(cli.sys, "stdin", Pipe(json.dumps(document)))
    argv.append("--json")

    def unexpected(*_args, **_kwargs):
        pytest.fail("edit pasteboard input crossed the client validation boundary")

    monkeypatch.setattr("notesctl.capability_plan.read_pasteboard", unexpected)
    monkeypatch.setattr("notesctl.capability_plan.CapabilityBundle.add", unexpected)
    monkeypatch.setattr(cli.read_broker_mod, "can_fallback_for_store", lambda _args: True)
    monkeypatch.setattr(cli.read_broker_mod, "force_requested", lambda: True)
    monkeypatch.setattr(cli.read_broker_mod, "execute", unexpected)
    monkeypatch.setattr(cli.private_mod, "require_private", unexpected)
    monkeypatch.setattr(cli.private_mod, "private_call_result", unexpected)

    assert cli.main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "invalid_request"
    assert payload["message"] == (
        "edit attachment blocks do not support pasteboard input"
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        json.dumps(
            {
                "status": "ok",
                "kind": "data",
                "dataBase64": "!!!",
                "filename": "x",
                "uti": "u",
            }
        ).encode(),
    ],
)
def test_hostile_helper_output_is_rejected(monkeypatch, payload):
    monkeypatch.setattr(
        "notesctl.pasteboard_client.resolve_binary_path",
        lambda *_: __import__("pathlib").Path("/bin/echo"),
    )
    monkeypatch.setattr(
        "notesctl.pasteboard_client._run_bounded",
        lambda *_a: (0, payload, b""),
    )
    with pytest.raises(PasteboardClientError):
        read_pasteboard()


def test_oversized_decoded_pasteboard_data_is_rejected(monkeypatch):
    payload = {
        "status": "ok",
        "kind": "data",
        "dataBase64": base64.b64encode(b"x" * (8 * 1024 * 1024 + 1)).decode(),
        "filename": "x.bin",
        "uti": "public.data",
    }
    monkeypatch.setattr(
        "notesctl.pasteboard_client.resolve_binary_path",
        lambda *_: __import__("pathlib").Path("/bin/echo"),
    )
    monkeypatch.setattr(
        "notesctl.pasteboard_client._run_bounded",
        lambda *_a: (0, json.dumps(payload).encode(), b""),
    )
    with pytest.raises(PasteboardClientError, match="exceeds"):
        read_pasteboard()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_pasteboard_file_url_rejects_unsafe_targets(monkeypatch, tmp_path, kind):
    target = tmp_path / "target"
    target.write_bytes(b"x")
    path = tmp_path / kind
    path.symlink_to(target) if kind == "symlink" else os.mkfifo(path)
    monkeypatch.setattr(
        "notesctl.capability_plan.read_pasteboard",
        lambda: __import__(
            "notesctl.pasteboard_client", fromlist=["PasteboardItem"]
        ).PasteboardItem(filename="x", uti="public.data", file_path=str(path)),
    )
    with pytest.raises(ValueError, match="regular non-symlink"):
        plan_explicit_input_files(
            ["attach", "--from-pasteboard"],
            Namespace(command="attach", from_pasteboard=True),
        )


def test_raw_hosted_pasteboard_inputs_fail_closed(monkeypatch, capsys):
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    with pytest.raises(ValueError, match="hosted pasteboard"):
        compose.normalize_blocks([{"type": "attachment", "pasteboard": True}])


@pytest.mark.parametrize("source", ["pasteboard", "file", "file-inline"])
def test_raw_hosted_attach_inputs_fail_before_private_dispatch(
    monkeypatch, tmp_path, capsys, source
):
    raw_file = tmp_path / "attachment.bin"
    raw_file.write_bytes(b"attachment")
    if source == "pasteboard":
        source_arguments = ["--from-pasteboard"]
    elif source == "file-inline":
        source_arguments = [f"--file={raw_file}"]
    else:
        source_arguments = ["--file", str(raw_file)]
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    dispatched = []

    def unexpected_dispatch(*_args, **_kwargs):
        dispatched.append(True)
        pytest.fail("raw hosted attachment reached the private helper")

    monkeypatch.setattr(cli.private_mod, "require_private", unexpected_dispatch)
    monkeypatch.setattr(cli.private_mod, "private_call_result", unexpected_dispatch)
    code = cli.main(
        [
            "--private",
            "attach",
            *source_arguments,
            "--id",
            "00000000-0000-4000-8000-000000000000",
            "--json",
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "invalid_request"
    assert "caller-provided file capability" in payload["message"]
    assert dispatched == []


def test_hosted_attach_file_capability_still_reaches_private_dispatch(
    monkeypatch, tmp_path, capsys
):
    token = CAPABILITY_URI_PREFIX + "a" * 32
    source = tmp_path / "attachment.bin"
    source.write_bytes(b"attachment")
    descriptor = os.open(source, os.O_RDONLY)
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    monkeypatch.setenv(CAPABILITY_ENV, json.dumps({"a" * 32: descriptor}))
    calls = []
    monkeypatch.setattr(
        cli.private_mod,
        "require_private",
        lambda enabled: calls.append(("require", enabled)),
    )

    def dispatch(payload):
        calls.append(("dispatch", payload))
        return cli.private_mod.PrivateResult("updated", {})

    monkeypatch.setattr(cli.private_mod, "private_call_result", dispatch)

    try:
        assert (
            cli.main(
                [
                    "--private",
                    "attach",
                    "--file",
                    token,
                    "--id",
                    "00000000-0000-4000-8000-000000000000",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["status"] == "updated"
        assert calls == [
            ("require", True),
            (
                "dispatch",
                {
                    "action": "add_attachment",
                    "filePath": token,
                    "identifier": "00000000-0000-4000-8000-000000000000",
                },
            ),
        ]
    finally:
        os.close(descriptor)


@pytest.mark.parametrize(
    "token",
    [CAPABILITY_URI_PREFIX + "bad", CAPABILITY_URI_PREFIX + "b" * 32],
)
def test_invalid_hosted_attach_capabilities_fail_before_private_dispatch(
    monkeypatch, capsys, token
):
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_ACTIVE", "1")
    monkeypatch.setenv(CAPABILITY_ENV, "{}")
    dispatched = []

    def unexpected_dispatch(*_args, **_kwargs):
        dispatched.append(True)
        pytest.fail("invalid hosted capability reached the private helper")

    monkeypatch.setattr(cli.private_mod, "require_private", unexpected_dispatch)
    monkeypatch.setattr(cli.private_mod, "private_call_result", unexpected_dispatch)

    assert (
        cli.main(
            [
                "--private",
                "attach",
                "--file",
                token,
                "--id",
                "00000000-0000-4000-8000-000000000000",
                "--json",
            ]
        )
        == 1
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "invalid_request"
    assert "capability" in payload["message"]
    assert dispatched == []


@pytest.mark.parametrize(
    ("source_arguments", "expected_source"),
    [
        (["--from-pasteboard"], {"fromPasteboard": True}),
        (["--file", "relative.bin"], {"filePath": "relative.bin"}),
    ],
)
def test_direct_attach_raw_sources_still_reach_private_dispatch(
    monkeypatch, tmp_path, source_arguments, expected_source
):
    monkeypatch.chdir(tmp_path)
    if source_arguments[0] == "--file":
        (tmp_path / source_arguments[1]).write_bytes(b"attachment")
        expected_source = {"filePath": str(tmp_path / source_arguments[1])}
    calls = []
    monkeypatch.setattr(cli.private_mod, "require_private", lambda enabled: None)

    def dispatch(payload):
        calls.append(payload)
        return cli.private_mod.PrivateResult("updated", {})

    monkeypatch.setattr(cli.private_mod, "private_call_result", dispatch)

    assert (
        cli.main(
            [
                "--private",
                "attach",
                *source_arguments,
                "--id",
                "00000000-0000-4000-8000-000000000000",
                "--json",
            ]
        )
        == 0
    )
    assert calls == [
        {
            "action": "add_attachment",
            "identifier": "00000000-0000-4000-8000-000000000000",
            **expected_source,
        }
    ]


def test_attach_uti_override_wins_over_pasteboard_metadata(monkeypatch):
    monkeypatch.setattr(
        "notesctl.capability_plan.read_pasteboard",
        lambda: __import__(
            "notesctl.pasteboard_client", fromlist=["PasteboardItem"]
        ).PasteboardItem(filename="clip.bin", uti="public.data", data=b"clip"),
    )
    argv, bundle = plan_explicit_input_files(
        ["attach", "--from-pasteboard", "--uti", "public.png"],
        Namespace(command="attach", from_pasteboard=True),
    )
    try:
        assert argv.count("--uti") == 1
        assert argv[argv.index("--uti") + 1] == "public.png"
    finally:
        bundle.close()


@pytest.mark.parametrize("uti", ["", "bad\0uti", "x" * 513])
def test_attach_uti_parser_contract_rejects_invalid_values(uti):
    args = cli.build_parser().parse_args(
        ["--private", "attach", "--file", "/tmp/file", "--id", "NOTE", "--uti", uti]
    )
    with pytest.raises(ValueError, match="attach --uti"):
        cli._validate_write_arguments(args, True)


def test_attach_help_exposes_public_uti_option():
    parser = cli.build_parser()
    attach = next(
        action
        for action in parser._actions
        if isinstance(action, __import__("argparse")._SubParsersAction)
    ).choices["attach"]
    assert "--uti" in attach.format_help()

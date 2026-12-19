from __future__ import annotations

import base64
import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest

from notesctl import paragraph_link_native, read_broker
from notesctl.capability_consumer import rewrite_for_subprocess
from notesctl.capability_plan import plan_explicit_input_files
from notesctl.cli import build_parser
from notesctl.compose import normalize_blocks
from notesctl.host_capabilities import (
    CAPABILITY_ENV,
    CAPABILITY_URI_PREFIX,
    CapabilityBundle,
)
from notesctl.output_capabilities import (
    OUTPUT_CAPABILITY_ENV,
    finalize_output_receipts,
    validate_output_metadata,
)
from notesctl.output_capability_plan import plan_output_destinations
from notesctl.paragraph_links import ParagraphLinkError, parse_anchor_ref
from notesctl.pasteboard_client import PasteboardItem
from notesctl.url_policy import validate_note_url
from tests.capability_policy import (
    CALLER_PATH_ENVIRONMENT,
    HOST_REPLACED_PATH_ENVIRONMENT,
)


class _Pipe:
    def __init__(self, payload: bytes):
        self.buffer = io.BytesIO(payload)

    @staticmethod
    def isatty() -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self.buffer.read(size)


def _archived_runtime(tmp_path: Path, source: str) -> read_broker.HostedRuntime:
    app = tmp_path / "Sealed.app"
    runtime = app / "Contents/Resources/CapabilityRuntime"
    runtime.mkdir(parents=True)
    archive = tmp_path / "runtime.pyz"
    main = (
        "import sys\n"
        "if sys.argv[1] != 'cli': raise SystemExit(64)\n"
        "sys.argv = ['notesctl', *sys.argv[2:]]\n"
        + source
    )
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("__main__.py", main)
    descriptor = os.open(archive, os.O_RDONLY)
    archive.unlink()
    return read_broker.HostedRuntime(
        archive_fd=descriptor,
        expected_cdhash="0" * 40,
        runtime=runtime,
        app=app,
    )


def _path_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spelling: str,
    leaf: str,
) -> tuple[str, Path]:
    root = tmp_path / "caller-root"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(root))
    target = root / "CALLER_PATH_SENTINEL" / leaf
    target.parent.mkdir()
    if spelling == "absolute":
        return str(target), target
    if spelling == "relative":
        return f"CALLER_PATH_SENTINEL/{leaf}", target
    if spelling == "tilde":
        return f"~/CALLER_PATH_SENTINEL/{leaf}", target
    raise AssertionError(spelling)


def _all_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {
            key for child in value.values() for key in _all_keys(child)
        }
    if isinstance(value, list):
        return {key for child in value for key in _all_keys(child)}
    return set()


def _assert_no_caller_path(value: Any, raw: str, absolute: Path) -> None:
    rendered = json.dumps(value, sort_keys=True, default=str)
    assert raw not in rendered
    assert str(absolute) not in rendered


def _capture_request(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    bundle: CapabilityBundle,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    class FakeSocket:
        def __enter__(self) -> FakeSocket:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def settimeout(self, _timeout: float) -> None:
            return None

        def connect(self, _path: str) -> None:
            return None

    monkeypatch.setattr(read_broker, "_socket_metadata", lambda _path: {"secure": True})
    monkeypatch.setattr(read_broker.socket, "socket", lambda *_args: FakeSocket())

    def capture(
        _connection: FakeSocket,
        request: dict[str, Any],
        _capabilities: CapabilityBundle,
    ) -> None:
        captured.update(request)

    monkeypatch.setattr(read_broker, "_send_request_frame", capture)
    monkeypatch.setattr(
        read_broker,
        "_recv_frame",
        lambda *_args, **_kwargs: {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "status": "ok",
        },
    )
    read_broker._request(payload, timeout=1, capabilities=bundle)
    return captured


def _run_payload(argv: list[str], *, stdin: bytes = b"") -> dict[str, Any]:
    return {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": "run",
        "argv": argv,
        "stdinBase64": base64.b64encode(stdin).decode("ascii"),
        "queueBudgetSeconds": 1,
    }


@pytest.mark.parametrize("spelling", ["absolute", "relative", "tilde"])
@pytest.mark.parametrize(
    ("command", "before", "option", "contents"),
    [
        ("compose", [], "--file", b'{"mode":"create","title":"x","blocks":[]}'),
        (
            "edit",
            ["00000000-0000-4000-8000-000000000000"],
            "--file",
            b'{"schemaVersion":1,"operations":[]}',
        ),
        ("edit", ["00000000-0000-4000-8000-000000000000"], "--blocks-file", b"[]"),
        ("import-markdown", [], "--file", b"# body"),
        ("attach", [], "--file", b"attachment"),
        ("paper", ["1"], "--from-svg", b"<svg/>"),
        ("paper", ["1"], "--drawing-json", b"{}"),
        ("export", ["--note", "1"], "--template-file", b'{"schemaVersion":1}'),
    ],
)
def test_direct_input_path_spellings_never_cross_capability_protocol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spelling: str,
    command: str,
    before: list[str],
    option: str,
    contents: bytes,
) -> None:
    raw, absolute = _path_case(tmp_path, monkeypatch, spelling, "payload")
    absolute.write_bytes(contents)
    argv = [command, *before, option, raw, "--json"]
    args = build_parser().parse_args(argv)

    rewritten, bundle = plan_explicit_input_files(argv, args)
    request = _capture_request(monkeypatch, _run_payload(rewritten), bundle)

    _assert_no_caller_path(rewritten, raw, absolute)
    _assert_no_caller_path(request, raw, absolute)
    assert {"cwd", "displayPath", "createdPaths", "PWD"}.isdisjoint(_all_keys(request))


@pytest.mark.parametrize("spelling", ["absolute", "relative", "tilde"])
@pytest.mark.parametrize("command", ["compose", "edit"])
def test_nested_json_paths_become_capabilities_before_helper_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spelling: str,
    command: str,
) -> None:
    raw, absolute = _path_case(tmp_path, monkeypatch, spelling, "nested.bin")
    absolute.write_bytes(b"nested")
    block = {"type": "attachment", "file": raw}
    if command == "compose":
        argv = ["compose", "--blocks", json.dumps([block])]
        option = "--blocks"
    else:
        operations = [
            {
                "selector": {"kind": "text", "text": "old"},
                "replacement": {"blocks": [block]},
                "expectedCount": 1,
            }
        ]
        argv = [
            "edit",
            "00000000-0000-4000-8000-000000000000",
            "--operations",
            json.dumps(operations),
        ]
        option = "--operations"
    args = build_parser().parse_args(argv)
    rewritten, bundle = plan_explicit_input_files(argv, args)
    try:
        normalized = json.loads(rewritten[rewritten.index(option) + 1])
        monkeypatch.setenv(
            CAPABILITY_ENV,
            json.dumps(bundle.descriptors, sort_keys=True, separators=(",", ":")),
        )
        helper_payload, passed_fds = rewrite_for_subprocess(normalized)
        try:
            _assert_no_caller_path(rewritten, raw, absolute)
            _assert_no_caller_path(helper_payload, raw, absolute)
            assert "/dev/fd/" in json.dumps(helper_payload)
        finally:
            for descriptor in passed_fds:
                os.close(descriptor)
        request = _capture_request(monkeypatch, _run_payload(rewritten), bundle)
        _assert_no_caller_path(request, raw, absolute)
    finally:
        bundle.close()


def test_path_bearing_stdin_is_consumed_client_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, absolute = _path_case(tmp_path, monkeypatch, "absolute", "stdin.bin")
    absolute.write_bytes(b"stdin attachment")
    document = {
        "mode": "create",
        "title": "stdin",
        "blocks": [{"type": "attachment", "file": raw}],
    }
    monkeypatch.setattr(
        "notesctl.capability_plan.sys.stdin",
        _Pipe(json.dumps(document).encode()),
    )
    rewritten, bundle = plan_explicit_input_files(
        ["compose", "--json"],
        build_parser().parse_args(["compose", "--json"]),
    )
    request = _capture_request(monkeypatch, _run_payload(rewritten), bundle)

    assert rewritten[-2] == "--file"
    assert rewritten[-1].startswith(CAPABILITY_URI_PREFIX)
    assert request["stdinBase64"] == ""
    _assert_no_caller_path(request, raw, absolute)


def test_pasteboard_file_path_is_client_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, absolute = _path_case(tmp_path, monkeypatch, "absolute", "pasteboard.bin")
    absolute.write_bytes(b"pasteboard")
    monkeypatch.setattr(
        "notesctl.capability_plan.read_pasteboard",
        lambda: PasteboardItem(
            filename="pasteboard.bin",
            uti="public.data",
            file_path=raw,
        ),
    )
    argv = ["attach", "--from-pasteboard", "--id", "NOTE"]
    rewritten, bundle = plan_explicit_input_files(argv, build_parser().parse_args(argv))
    request = _capture_request(monkeypatch, _run_payload(rewritten), bundle)

    assert "--from-pasteboard" not in rewritten
    _assert_no_caller_path(request, raw, absolute)


@pytest.mark.parametrize("spelling", ["absolute", "relative", "tilde"])
@pytest.mark.parametrize(
    "case",
    [
        "attachments-directory",
        "paper-file",
        "export-file",
        "export-assets-directory",
        "export-implicit-assets-tree",
    ],
)
def test_output_path_spellings_and_client_receipts_never_cross_capability_protocol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spelling: str,
    case: str,
) -> None:
    leaf = "destination" if "directory" in case else "destination.md"
    raw, absolute = _path_case(tmp_path, monkeypatch, spelling, leaf)
    if case == "attachments-directory":
        argv = ["attachments", "--export-dir", raw]
    elif case == "paper-file":
        argv = ["paper", "1", "--png", raw]
    elif case == "export-file":
        argv = [
            "export",
            "--note",
            "1",
            "--export-format",
            "markdown",
            "--output",
            raw,
        ]
    elif case == "export-assets-directory":
        argv = [
            "export",
            "--note",
            "1",
            "--template",
            "standard-markdown",
            "--assets-dir",
            raw,
        ]
    else:
        argv = [
            "export",
            "--note",
            "1",
            "--template",
            "standard-markdown",
            "--output",
            raw,
        ]

    bundle = CapabilityBundle()
    receipts: list[dict[str, Any]] = []
    try:
        rewritten = plan_output_destinations(
            argv, build_parser().parse_args(argv), bundle
        )
        receipts = list(bundle.output_receipts)
        request = _capture_request(monkeypatch, _run_payload(rewritten), bundle)

        _assert_no_caller_path(rewritten, raw, absolute)
        _assert_no_caller_path(request, raw, absolute)
        assert {"cwd", "displayPath", "createdPaths", "PWD"}.isdisjoint(
            _all_keys(request)
        )
        assert receipts
        assert any("displayPath" in receipt for receipt in receipts)
    finally:
        bundle.close()
        finalize_output_receipts(receipts, success=False)


def test_hosted_output_environment_uses_only_synthetic_display_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "CALLER_OUTPUT_SENTINEL" / "note.md"
    argv = [
        "export",
        "--note",
        "1",
        "--template",
        "standard-markdown",
        "--output",
        str(destination),
    ]
    bundle = CapabilityBundle()
    hosted_runtime = _archived_runtime(tmp_path, "raise SystemExit(0)\n")
    try:
        plan_output_destinations(argv, build_parser().parse_args(argv), bundle)
        validated = validate_output_metadata(bundle.output_metadata, bundle)
        bundle.output_metadata = validated
        environment = read_broker._service_environment(
            Path("/private/tmp/notesctl-broker.sock"), hosted_runtime, bundle
        )
        mapping = json.loads(environment[OUTPUT_CAPABILITY_ENV])

        assert str(destination) not in json.dumps(environment)
        assert "createdPaths" not in json.dumps(environment)
        assert all(
            item["displayPath"].startswith("/__notesctl_output__/")
            for item in mapping.values()
        )
    finally:
        os.close(hosted_runtime.archive_fd)
        bundle.close()
        finalize_output_receipts(bundle.output_receipts, success=False)


def test_service_environment_drops_every_caller_path_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = "/CALLER_ENV_PATH_SENTINEL"
    for key in CALLER_PATH_ENVIRONMENT:
        monkeypatch.setenv(key, sentinel)
    for key in HOST_REPLACED_PATH_ENVIRONMENT:
        monkeypatch.setenv(key, sentinel)
    hosted_runtime = _archived_runtime(tmp_path, "raise SystemExit(0)\n")
    try:
        environment = read_broker._service_environment(
            Path("/private/tmp/notesctl-broker.sock"),
            hosted_runtime,
            scratch_directory=Path("/private/tmp/notesctl-private-scratch"),
        )
    finally:
        os.close(hosted_runtime.archive_fd)

    sealed_keys = set(read_broker.SEALED_RUNTIME_PATHS)
    assert (CALLER_PATH_ENVIRONMENT - sealed_keys).isdisjoint(environment)
    assert sealed_keys <= environment.keys()
    assert environment[read_broker.SOCKET_ENV] == "/private/tmp/notesctl-broker.sock"
    assert sentinel not in json.dumps(environment)


def test_protocol_request_has_no_cwd_or_pwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller_cwd = tmp_path / "CALLER_CWD_SENTINEL"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)
    monkeypatch.setenv("PWD", str(caller_cwd))

    request = _capture_request(
        monkeypatch,
        _run_payload(["show", "1", "--json"]),
        CapabilityBundle(),
    )

    assert {"cwd", "PWD"}.isdisjoint(_all_keys(request))
    assert str(caller_cwd) not in json.dumps(request)


def test_spawned_child_uses_sealed_fixed_cwd_and_no_pwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller_cwd = tmp_path / "CALLER_CWD_SENTINEL"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)
    monkeypatch.setenv("PWD", str(caller_cwd))

    hosted_runtime = _archived_runtime(
        tmp_path,
        "import json, os, sys\n"
        "print(json.dumps({'cwd': os.getcwd(), 'hasPwd': 'PWD' in os.environ, "
        "'argv': sys.argv[1:], 'environment': dict(os.environ)}))\n",
    )
    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", lambda _path: None)

    try:
        code, stdout, stderr = read_broker._run_cli(
            ["show", "1", "--json"],
            hosted_runtime=hosted_runtime,
            broker_socket=Path("/private/tmp/notesctl-broker.sock"),
            stdin=b"",
            timeout=5,
        )
    finally:
        os.close(hosted_runtime.archive_fd)
    result = json.loads(stdout)

    assert code == 0
    assert stderr == b""
    assert result["cwd"] == str(hosted_runtime.runtime)
    assert result["hasPwd"] is False
    assert str(caller_cwd) not in json.dumps(result)


@pytest.mark.parametrize("runtime_kind", ["missing", "symlink"])
def test_host_fails_closed_without_safe_fixed_cwd(
    tmp_path: Path, runtime_kind: str
) -> None:
    resources = tmp_path / "Sealed.app" / "Contents" / "Resources"
    resources.mkdir(parents=True)
    archive = tmp_path / "runtime.pyz"
    archive.write_bytes(b"archive")
    descriptor = os.open(archive, os.O_RDONLY)
    archive.unlink()
    if runtime_kind == "symlink":
        caller_directory = tmp_path / "CALLER_CWD_SENTINEL"
        caller_directory.mkdir()
        (resources / "CapabilityRuntime").symlink_to(
            caller_directory, target_is_directory=True
        )

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv(read_broker.CAPABILITY_ACTIVE_ENV, "1")
        monkeypatch.setenv(read_broker.ARCHIVE_FD_ENV, str(descriptor))
        monkeypatch.setenv(read_broker.HOST_CDHASH_ENV, "0" * 40)
        monkeypatch.setenv(
            read_broker.RUNTIME_ENV,
            str(resources / "CapabilityRuntime"),
        )
        monkeypatch.setenv(
            read_broker.CAPABILITY_HOST_APP_ENV,
            str(resources.parent.parent),
        )
        with pytest.raises(read_broker.ReadBrokerError, match="working directory"):
            read_broker._hosted_runtime_from_environment()
    finally:
        monkeypatch.undo()
        os.close(descriptor)


@pytest.mark.parametrize(
    "url",
    [
        "file:///CALLER_URL_SENTINEL/private.txt",
        "data:text/plain,CALLER_URL_SENTINEL",
        "javascript:CALLER_URL_SENTINEL",
        "filesystem:https://example.com/CALLER_URL_SENTINEL",
    ],
)
def test_local_resource_urls_are_rejected_on_direct_and_nested_surfaces(
    url: str,
) -> None:
    with pytest.raises(ValueError, match="non-local URL"):
        validate_note_url(url, label="link URL")
    with pytest.raises(ValueError):
        normalize_blocks([{"type": "link", "url": url}])
    with pytest.raises(ValueError):
        normalize_blocks([{"type": "body", "runs": [{"text": "x", "link": url}]}])


def test_paragraph_anchor_surface_rejects_file_urls() -> None:
    with pytest.raises(ParagraphLinkError, match="stable paragraph URLs"):
        parse_anchor_ref("file:///CALLER_ANCHOR_SENTINEL")


def test_paragraph_native_operation_never_receives_registry_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_path = "/CALLER_PARAGRAPH_REGISTRY_SENTINEL/anchors.json"
    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", registry_path)
    native_request = {
        "schemaVersion": paragraph_link_native.SCHEMA_VERSION,
        "action": "create",
        "noteRef": "A note title",
        "folder": None,
        "selector": {"kind": "contains", "text": "paragraph text"},
        "occurrence": None,
        "label": None,
        "linkType": "apple",
        "existingAnchors": [],
    }
    request = _capture_request(
        monkeypatch,
        {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "operation": read_broker.PARAGRAPH_LINK_NATIVE_OPERATION,
            "paragraphLinkRequest": native_request,
            "queueBudgetSeconds": 1,
            "privateContract": read_broker._private_contract_request(),
        },
        CapabilityBundle(),
    )

    assert registry_path not in json.dumps(request)
    assert {"cwd", "displayPath", "createdPaths", "PWD"}.isdisjoint(_all_keys(request))
    with pytest.raises(ParagraphLinkError, match="supported schema"):
        paragraph_link_native.execute_request(
            {**native_request, "registryPath": registry_path},
            before_protected_effect=lambda: None,
        )

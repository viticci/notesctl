from __future__ import annotations

import concurrent.futures
import io
import json
import os
import plistlib
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from notesctl import cli, paragraph_link_native, private as private_mod, read_broker
from notesctl.store import NotesStoreAccessError
from tests.fixtures import build_basic_store

_VERIFY_SEALED_BUNDLE = read_broker._verify_sealed_bundle


def _private_protocol(*, version: int, compatible: bool = True) -> dict:
    return {
        "ok": compatible,
        "reachable": True,
        "compatible": compatible,
        "version": version,
        "supportedActions": sorted(private_mod.REQUIRED_PRIVATE_ACTIONS),
        "supportedActionsScope": "protocol",
    }


def _host_status(*, version: int, compatible: bool = True) -> dict:
    return {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "store": {"readable": True, "schemaOk": True},
        "privateProtocol": _private_protocol(
            version=version,
            compatible=compatible,
        ),
        "privateCapabilities": {
            "available": True,
            "frameworkLoaded": True,
            "contextInitialized": True,
        },
        "bridgeProtocol": {"compatible": True},
        "permissions": {
            "fullDiskAccess": "authorized",
            "automation": "authorized",
            "speechRecognition": "authorized",
        },
    }


@pytest.fixture(autouse=True)
def _stub_sealed_bundle_verification(monkeypatch):
    bound_keys = (
        read_broker.CAPABILITY_ACTIVE_ENV,
        read_broker.RUNTIME_ENV,
        read_broker.HOST_CDHASH_ENV,
        read_broker.CAPABILITY_HOST_APP_ENV,
        *read_broker.SEALED_RUNTIME_PATHS,
    )
    original = {key: os.environ.get(key) for key in bound_keys}
    for key in bound_keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", lambda _path: None)
    yield
    for key, value in original.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _wait_for_socket(path: Path, process: subprocess.Popen[str]) -> None:
    for _ in range(100):
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(
                f"broker exited {process.returncode}: {stderr or stdout}"
            )
        try:
            metadata = path.stat()
        except OSError:
            time.sleep(0.02)
            continue
        if metadata.st_mode & 0o170000 == 0o140000:
            return
        time.sleep(0.02)
    raise AssertionError("broker did not create its socket")


def _fake_hosted_runtime(tmp_path: Path, source: str, setup: str = "") -> read_broker.HostedRuntime:
    app = tmp_path / "NotesCTL Test.app"
    resources = app / "Contents/Resources"
    runtime = resources / "CapabilityRuntime"
    (runtime / "bin").mkdir(parents=True)
    archive = tmp_path / f"runtime-{time.monotonic_ns()}.pyz"
    main = (
        "import json, struct, sys\n"
        + setup
        + "if sys.argv[1] == 'ready':\n"
        "    header = sys.stdin.buffer.read(4)\n"
        "    if not header: raise SystemExit(0)\n"
        "    command = json.loads(sys.stdin.buffer.read(*struct.unpack('!I', header)))\n"
        "    sys.argv[1:] = ['cli', *command['argv']]\n"
        + "if sys.argv[1] != 'cli': raise SystemExit(64)\n"
        "sys.argv = ['notesctl', *sys.argv[2:]]\n"
        + source
    )
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("__main__.py", main)
    archive_fd = os.open(archive, os.O_RDONLY)
    archive.unlink()
    executable = app / "Contents/MacOS/NotesCTL Test"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "net.macstories.notesctl.test-host",
                "CFBundleExecutable": "NotesCTL Test",
                "CFBundlePackageType": "APPL",
            }
        )
    )
    subprocess.run(
        ["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)],
        check=True,
        capture_output=True,
    )
    identity = subprocess.run(
        ["/usr/bin/codesign", "--display", "--verbose=4", str(app)],
        check=True,
        capture_output=True,
    ).stderr.decode()
    cdhash = next(
        line.removeprefix("CDHash=")
        for line in identity.splitlines()
        if line.startswith("CDHash=")
    )
    return read_broker.HostedRuntime(
        archive_fd=archive_fd,
        expected_cdhash=cdhash,
        runtime=runtime.resolve(),
        app=app,
    )


def _stub_hosted_runtime(tmp_path: Path) -> read_broker.HostedRuntime:
    return read_broker.HostedRuntime(
        archive_fd=-1,
        expected_cdhash="0" * 40,
        runtime=tmp_path / "CapabilityRuntime",
        app=tmp_path / "NotesCTL Test.app",
    )


def _activate_hosted_runtime(
    monkeypatch: pytest.MonkeyPatch,
    hosted_runtime: read_broker.HostedRuntime,
) -> None:
    monkeypatch.setenv(read_broker.CAPABILITY_ACTIVE_ENV, "1")
    monkeypatch.setenv(
        read_broker.ARCHIVE_FD_ENV, str(hosted_runtime.archive_fd)
    )
    monkeypatch.setenv(
        read_broker.HOST_CDHASH_ENV, hosted_runtime.expected_cdhash
    )
    monkeypatch.setenv(read_broker.RUNTIME_ENV, str(hosted_runtime.runtime))
    monkeypatch.setenv(
        read_broker.CAPABILITY_HOST_APP_ENV, str(hosted_runtime.app)
    )


def test_hosted_runtime_requires_the_complete_swift_host_identity(
    tmp_path, monkeypatch
):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    _activate_hosted_runtime(monkeypatch, hosted_runtime)
    try:
        assert read_broker._hosted_runtime_from_environment() == hosted_runtime
    finally:
        os.close(hosted_runtime.archive_fd)


@pytest.mark.parametrize(
    ("key", "replacement"),
    [
        (read_broker.CAPABILITY_ACTIVE_ENV, None),
        (read_broker.CAPABILITY_ACTIVE_ENV, "0"),
        (read_broker.CAPABILITY_HOST_APP_ENV, None),
        (read_broker.CAPABILITY_HOST_APP_ENV, "/tmp/replaced.app"),
    ],
    ids=["missing-active", "inactive", "missing-app", "wrong-app"],
)
def test_hosted_runtime_rejects_incomplete_or_mismatched_swift_identity(
    tmp_path, monkeypatch, key, replacement
):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    _activate_hosted_runtime(monkeypatch, hosted_runtime)
    if replacement is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, replacement)
    try:
        with pytest.raises(read_broker.ReadBrokerError) as error:
            read_broker._hosted_runtime_from_environment()
    finally:
        os.close(hosted_runtime.archive_fd)

    assert error.value.code == "broker_launch_failed"


def test_hosted_runtime_rejects_a_symlink_alias_for_the_verified_app(
    tmp_path, monkeypatch
):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    alias = tmp_path / "Host Alias.app"
    alias.symlink_to(hosted_runtime.app, target_is_directory=True)
    _activate_hosted_runtime(monkeypatch, hosted_runtime)
    monkeypatch.setenv(read_broker.CAPABILITY_HOST_APP_ENV, str(alias))
    try:
        with pytest.raises(read_broker.ReadBrokerError) as error:
            read_broker._hosted_runtime_from_environment()
    finally:
        os.close(hosted_runtime.archive_fd)

    assert error.value.code == "broker_launch_failed"


@pytest.fixture
def running_broker(tmp_path, monkeypatch):
    store = build_basic_store(tmp_path / "NoteStore.sqlite")
    hosted_runtime = _fake_hosted_runtime(
        tmp_path,
        """\
import json
import time

if sys.argv[1:] == ["stats", "--json"]:
    print(json.dumps({"status": "ok", "through": "broker"}))
    raise SystemExit(0)
if sys.argv[1:] == ["stats", "--json", "--no-color"]:
    time.sleep(0.4)
    print(json.dumps({"status": "ok", "through": "slow-broker"}))
    raise SystemExit(0)
print(json.dumps({"status": "error", "argv": sys.argv[1:]}))
raise SystemExit(7)
""",
    )
    with tempfile.TemporaryDirectory(prefix="nctl-broker-", dir="/tmp") as short_tmp:
        broker_socket = Path(short_tmp) / "private" / "broker.sock"
        environment = os.environ.copy()
        environment["NOTESCTL_STORE_PATH"] = str(store)
        environment[read_broker.ARCHIVE_FD_ENV] = str(hosted_runtime.archive_fd)
        environment[read_broker.HOST_CDHASH_ENV] = hosted_runtime.expected_cdhash
        environment[read_broker.RUNTIME_ENV] = str(hosted_runtime.runtime)
        environment[read_broker.CAPABILITY_ACTIVE_ENV] = "1"
        environment[read_broker.CAPABILITY_HOST_APP_ENV] = str(hosted_runtime.app)
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "notesctl.read_broker",
                "--socket",
                str(broker_socket),
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            pass_fds=(hosted_runtime.archive_fd,),
        )
        _wait_for_socket(broker_socket, process)
        monkeypatch.setenv(read_broker.SOCKET_ENV, str(broker_socket))
        try:
            yield broker_socket, process
        finally:
            process.terminate()
            process.wait(timeout=5)
            os.close(hosted_runtime.archive_fd)
            assert not broker_socket.exists()


def test_broker_serves_status_and_exact_cli_output(running_broker, capsys):
    broker_socket, _process = running_broker
    metadata = broker_socket.stat()
    assert metadata.st_uid == os.getuid()
    assert metadata.st_mode & 0o777 == 0o600
    assert broker_socket.parent.stat().st_mode & 0o777 == 0o700

    status = read_broker.status()
    assert status["available"] is True
    assert status["ready"] is True
    assert status["protocolVersion"] == read_broker.PROTOCOL_VERSION
    assert status["supportsWorkingDirectory"] is False
    assert status["store"]["readable"] is True
    assert status["store"]["schemaOk"] is True

    assert read_broker.execute(["stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "ok",
        "through": "broker",
    }


def test_status_recomputes_stale_host_private_claims(monkeypatch):
    stale = _host_status(version=18, compatible=True)
    monkeypatch.setattr(read_broker, "_socket_metadata", lambda _path: {"secure": True})
    monkeypatch.setattr(read_broker, "_launch_agent_status", lambda: {})
    monkeypatch.setattr(read_broker, "_request", lambda *_args, **_kwargs: stale)

    result = read_broker.status()

    assert result["ready"] is True
    assert result["fullReady"] is False
    assert result["privateProtocol"]["version"] == 18
    assert result["privateProtocol"]["compatible"] is False
    assert "expected v21" in result["privateProtocol"]["error"]
    assert result["privateCapabilities"]["available"] is False
    assert result["privateCapabilities"]["reason"] == "protocol_incompatible"


def test_hosted_capabilities_reject_stale_host_claims(monkeypatch):
    monkeypatch.setattr(
        read_broker,
        "_host_status_response",
        lambda *, timeout: _host_status(version=18, compatible=True),
    )

    result = read_broker.hosted_private_capabilities()

    assert result["available"] is False
    assert result["reason"] == "protocol_incompatible"
    assert "expected v21" in result["error"]
    assert result["features"]["coreDeepWrites"]["available"] is False
    assert result["features"]["paragraphLinks"]["available"] is False
    assert result["features"]["paperSVGAnalysis"]["available"] is True


def test_hosted_capabilities_accept_current_host_contract(monkeypatch):
    monkeypatch.setattr(
        private_mod,
        "_feature_helpers",
        lambda: {"notesctl-private": True},
    )
    monkeypatch.setattr(
        read_broker,
        "_host_status_response",
        lambda *, timeout: _host_status(
            version=private_mod.PRIVATE_PROTOCOL_VERSION,
            compatible=False,
        ),
    )

    result = read_broker.hosted_private_capabilities()

    assert result["available"] is True
    assert result["features"]["coreDeepWrites"]["available"] is True
    assert result["features"]["paragraphLinks"]["available"] is True


def test_private_write_sends_its_contract_in_one_request(monkeypatch):
    requests = []

    def fake_request(payload, *, timeout, capabilities=None):
        requests.append(payload)
        return {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "status": "ok",
            "exitCode": 0,
            "stdoutBase64": "",
            "stderrBase64": "",
        }

    monkeypatch.setattr(read_broker, "_request", fake_request)

    assert (
        read_broker.execute(
            ["--private", "create", "--title", "Contract test", "--json"]
        )
        == 0
    )
    # One round trip: the host checks the contract carried by the run itself.
    assert [request["operation"] for request in requests] == ["run"]
    assert requests[0]["privateContract"] == {
        "version": private_mod.PRIVATE_PROTOCOL_VERSION,
        "requiredActions": sorted(private_mod.REQUIRED_PRIVATE_ACTIONS),
    }


@pytest.mark.parametrize(
    ("stream_name", "exit_code"),
    [("stdoutBase64", 0), ("stderrBase64", 1)],
)
def test_client_substitutes_adversarial_paths_as_json_values_only(
    stream_name,
    exit_code,
    monkeypatch,
    capsys,
):
    import base64

    placeholder = "/__notesctl_output__/receipt/result.md"
    display_path = '/tmp/result\" , \"injected\": true, \"x\":\"\\\n\t雪.md'
    payload = json.dumps(
        {
            "status": "ok" if exit_code == 0 else "error",
            "output": placeholder,
            "nested": [placeholder + ".copy", {"path": placeholder}],
        },
        ensure_ascii=False,
    ).encode()
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": exit_code,
        "stdoutBase64": "",
        "stderrBase64": "",
    }
    response[stream_name] = base64.b64encode(payload).decode("ascii")

    class Bundle:
        output_receipts = [
            {
                "id": "receipt",
                "displayPath": display_path,
                "placeholder": placeholder,
            }
        ]

        @staticmethod
        def close():
            return None

    monkeypatch.setattr(
        read_broker,
        "_request",
        lambda *_args, **_kwargs: response,
    )
    monkeypatch.setattr(read_broker, "finalize_output_receipts", lambda *_args, **_kwargs: None)

    assert read_broker.execute(["stats", "--json"], capabilities=Bundle()) == exit_code
    captured = capsys.readouterr()
    rendered = json.loads(captured.out if stream_name == "stdoutBase64" else captured.err)
    assert set(rendered) == {"status", "output", "nested"}
    assert "injected" not in rendered
    assert rendered["output"] == display_path
    assert rendered["nested"] == [
        display_path + ".copy",
        {"path": display_path},
    ]
    assert (captured.err if stream_name == "stdoutBase64" else captured.out) == ""


@pytest.mark.parametrize(
    ("stream_name", "exit_code", "payload"),
    [
        ("stdoutBase64", 0, b'{"output":'),
        ("stderrBase64", 1, b'{"output":'),
        ("stdoutBase64", 0, b'{"output":"\xff"}'),
        ("stderrBase64", 1, b'{"output":"\xff"}'),
        ("stdoutBase64", 0, b'{"value":NaN}'),
        ("stderrBase64", 1, b'{"value":Infinity}'),
    ],
)
def test_client_never_falls_back_to_raw_substitution_for_malformed_json(
    stream_name,
    exit_code,
    payload,
    monkeypatch,
    capsys,
):
    import base64

    placeholder = "/__notesctl_output__/receipt/result.md"
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": exit_code,
        "stdoutBase64": "",
        "stderrBase64": "",
    }
    response[stream_name] = base64.b64encode(payload).decode("ascii")

    class Bundle:
        output_receipts = [
            {
                "id": "receipt",
                "displayPath": '/tmp/evil\" , \"injected\": true',
                "placeholder": placeholder,
            }
        ]

        @staticmethod
        def close():
            return None

    monkeypatch.setattr(
        read_broker,
        "_request",
        lambda *_args, **_kwargs: response,
    )
    finalizations = []
    monkeypatch.setattr(
        read_broker,
        "finalize_output_receipts",
        lambda _receipts, *, success: finalizations.append(success),
    )

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker.execute(["stats", "--json"], capabilities=Bundle())
    assert error.value.code == "invalid_broker_response"
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert finalizations == [False]


def test_json_mode_passes_plain_text_stderr_warnings_through(monkeypatch, capsys):
    """`search --json` prints sync warnings to stderr; they are text, not JSON."""

    import base64

    stdout = b"[]\n"
    stderr = b"warning: 326 cloud objects have local changes pending upload.\n"
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": 0,
        "stdoutBase64": base64.b64encode(stdout).decode("ascii"),
        "stderrBase64": base64.b64encode(stderr).decode("ascii"),
    }

    class Bundle:
        output_receipts = []

        @staticmethod
        def close():
            return None

    finalizations = []
    monkeypatch.setattr(read_broker, "_request", lambda *_args, **_kwargs: response)
    monkeypatch.setattr(
        read_broker,
        "finalize_output_receipts",
        lambda _receipts, *, success: finalizations.append(success),
    )

    assert read_broker.execute(["search", "Welcome", "--json"], capabilities=Bundle()) == 0
    captured = capsys.readouterr()
    assert captured.out == "[]\n"
    assert captured.err == stderr.decode()
    assert finalizations == [True]


def test_transformed_error_stderr_budget_fails_before_receipt_commit(
    monkeypatch,
    capsys,
):
    import base64

    placeholder = "/__notesctl_output__/receipt/result.md"
    stdout = b"{}\n"
    stderr = json.dumps({"status": "error", "output": placeholder}).encode()
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": 1,
        "stdoutBase64": base64.b64encode(stdout).decode("ascii"),
        "stderrBase64": base64.b64encode(stderr).decode("ascii"),
    }

    class Bundle:
        output_receipts = [
            {
                "id": "receipt",
                "displayPath": "/tmp/" + ("x" * 200),
                "placeholder": placeholder,
            }
        ]

        @staticmethod
        def close():
            return None

    finalizations = []
    monkeypatch.setattr(read_broker, "_request", lambda *_args, **_kwargs: response)
    monkeypatch.setattr(
        read_broker,
        "finalize_output_receipts",
        lambda _receipts, *, success: finalizations.append(success),
    )
    monkeypatch.setattr(
        read_broker,
        "MAX_COMMAND_OUTPUT_BYTES",
        len(stdout) + len(stderr) + 10,
    )

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker.execute(["stats", "--json"], capabilities=Bundle())
    assert error.value.code == "broker_output_too_large"
    assert finalizations == [False]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_combined_projection_allows_stdout_expansion_when_stderr_shrinks(
    monkeypatch,
    capsys,
):
    import base64

    stdout_placeholder = "/__notesctl_output__/stdout"
    stderr_placeholder = "/__notesctl_output__/stderr"
    expanded_stdout = "/tmp/" + ("x" * 75)
    shrunk_stderr = "/x"
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": 0,
        "stdoutBase64": base64.b64encode(stdout_placeholder.encode()).decode("ascii"),
        "stderrBase64": base64.b64encode(stderr_placeholder.encode()).decode("ascii"),
    }

    class Bundle:
        output_receipts = [
            {
                "id": "stdout",
                "displayPath": expanded_stdout,
                "placeholder": stdout_placeholder,
            },
            {
                "id": "stderr",
                "displayPath": shrunk_stderr,
                "placeholder": stderr_placeholder,
            },
        ]

        @staticmethod
        def close():
            return None

    finalizations = []
    monkeypatch.setattr(read_broker, "_request", lambda *_args, **_kwargs: response)
    monkeypatch.setattr(
        read_broker,
        "finalize_output_receipts",
        lambda _receipts, *, success: finalizations.append(success),
    )
    monkeypatch.setattr(
        read_broker,
        "MAX_COMMAND_OUTPUT_BYTES",
        len(expanded_stdout.encode()) + len(shrunk_stderr.encode()),
    )

    assert read_broker.execute(["stats"], capabilities=Bundle()) == 0
    captured = capsys.readouterr()
    assert captured.out == expanded_stdout
    assert captured.err == shrunk_stderr
    assert finalizations == [True]


def test_malformed_json_cleans_real_staged_output_before_commit(tmp_path, monkeypatch):
    import base64

    from notesctl.host_capabilities import CapabilityBundle
    from notesctl.output_capabilities import authorize_output_file

    target = tmp_path / "result.md"
    bundle = CapabilityBundle()
    authorize_output_file(bundle, str(target), create_parents=False)
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": 0,
        "stdoutBase64": base64.b64encode(b'{"output":').decode("ascii"),
        "stderrBase64": "",
    }
    monkeypatch.setattr(read_broker, "_request", lambda *_args, **_kwargs: response)

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker.execute(["stats", "--json"], capabilities=bundle)
    assert error.value.code == "invalid_broker_response"
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("argv", "expected_json_mode"),
    [
        (["stats"], False),
        (["stats", "--json"], True),
        (["--json", "stats"], True),
        (["stats", "--format", "json"], True),
        (["--format", "json", "stats"], True),
        (["stats", "--format=json"], True),
        (["--format=json", "stats"], True),
        (["export", "--export-format", "json"], False),
    ],
)
def test_client_derives_receipt_json_mode_from_machine_output_flags(
    argv,
    expected_json_mode,
    monkeypatch,
):
    response = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "status": "ok",
        "exitCode": 0,
        "stdoutBase64": "",
        "stderrBase64": "",
    }
    projections = []
    substitutions = []

    def project(payload, _receipts, *, json_mode=False):
        projections.append((json_mode, payload))
        return len(payload)

    def substitute(payload, _receipts, *, json_mode=False, max_bytes=None):
        substitutions.append((json_mode, max_bytes, payload))
        return payload

    monkeypatch.setattr(read_broker, "_request", lambda *_args, **_kwargs: response)
    monkeypatch.setattr(read_broker, "project_output_receipt_size", project)
    monkeypatch.setattr(read_broker, "substitute_output_receipts", substitute)

    assert read_broker.execute(argv) == 0
    # stdout follows the output flags; an empty stderr is text, never JSON.
    assert projections == [(expected_json_mode, b""), (False, b"")]
    assert substitutions == [(expected_json_mode, 0, b""), (False, 0, b"")]


def test_live_broker_ping_remains_responsive_during_a_blocked_command(
    running_broker,
):
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": "run",
        "argv": ["stats", "--json", "--no-color"],
        "stdinBase64": "",
        "queueBudgetSeconds": 7,
    }
    result = []
    worker = threading.Thread(
        target=lambda: result.append(read_broker._request(request, timeout=7))
    )
    worker.start()
    time.sleep(0.1)

    started = time.monotonic()
    ping = read_broker._request(
        {"protocolVersion": read_broker.PROTOCOL_VERSION, "operation": "ping"},
        timeout=1,
    )
    elapsed = time.monotonic() - started
    worker.join(timeout=2)

    assert ping["status"] == "ok"
    assert ping["store"]["readable"] is True
    assert elapsed < 0.2
    assert result[0]["exitCode"] == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["doctor"],
        ["onboard"],
        ["permissions", "full-disk-access"],
        ["permissions", "restart-host"],
        ["config", "show"],
        ["template", "list"],
        ["url-handler"],
        ["help"],
        ["completion", "zsh"],
        ["mcp", "status", "--json"],
        ["paper", "--analyze-svg", "/tmp/in.svg"],
        ["paragraph-link", "setup"],
        ["paragraph-link", "status"],
        ["paragraph-link", "disable"],
        ["paragraph-link", "list"],
        ["paragraph-link", "create", "1", "paragraph text", "--json"],
        ["paragraph-link", "heal", "00000000-0000-0000-0000-000000000001", "--json"],
        ["paragraph-link", "resolve", "00000000-0000-0000-0000-000000000001", "--json"],
        ["paragraph-link", "open", "00000000-0000-0000-0000-000000000001", "--json"],
        ["paragraph-link", "show", "00000000-0000-0000-0000-000000000001"],
        ["paragraph-link", "delete", "00000000-0000-0000-0000-000000000001"],
    ],
)
def test_host_denies_only_local_setup_and_diagnostic_commands(argv):
    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._validated_argv(argv)
    assert error.value.code in {"broker_command_denied", "invalid_broker_request"}


@pytest.mark.parametrize(
    "argv",
    [
        ["accounts", "--json"],
        ["notes", "--limit", "1", "--json"],
        ["show", "1", "--json"],
        ["search", "hello", "--json"],
        ["attachments", "--note-id", "1", "--json"],
        ["open", "1", "--json"],
        ["table", "1", "--json"],
        ["drawing", "1", "--json"],
        ["paper", "1", "--svg", "--json"],
        ["stats", "--json"],
        ["create", "--title", "Hosted"],
        ["open", "1", "--launch"],
        ["paper", "1", "--from-svg", "/tmp/in.svg"],
        ["transcribe", "1"],
        ["export", "--limit", "1000"],
        ["--private", "stats"],
    ],
)
def test_host_accepts_reads_writes_private_media_and_exports(argv):
    parsed, args = read_broker._validated_argv(argv)
    assert parsed == argv
    assert read_broker.is_namespace_allowed(args) is True


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["stats", "--json"], False),
        (["--private", "stats", "--json"], False),
        (["create", "--title", "Public"], False),
        (["--private", "create", "--title", "Private"], True),
        (["compose", "--blocks", "[]"], True),
        (["paper", "1", "--svg"], False),
        (["paper", "1", "--from-svg", "/tmp/in.svg"], True),
        (["transcribe", "1"], False),
        (["transcribe", "1", "--stored"], True),
        (["sync-nudge"], True),
        (["sync-push"], False),
    ],
)
def test_private_contract_classifier(argv, expected):
    _parsed, args = read_broker._validated_argv(argv)
    assert read_broker._namespace_requires_private_contract(args) is expected


_LIMIT_NOTE = "11111111-2222-4333-8444-555555555555"


def _batch_items(count: int) -> str:
    return json.dumps(
        [
            {
                "identifier": f"{index:08X}-0000-4000-8000-000000000000",
                "ifRevision": "relocation-v1:" + "ab" * 32,
                "ifFolderIdentifier": f"{index:08X}-1111-4111-8111-111111111111",
            }
            for index in range(count)
        ],
        separators=(",", ":"),
    )


@pytest.mark.parametrize(
    "argv",
    [
        [
            "compose", "--mode", "create", "--title", "Long", "--blocks",
            json.dumps([{"type": "body", "text": "x" * (60 * 1024)}]),
        ],
        ["import-markdown", "--text", "日" * 65536, "--title", "Long"],
        [
            "--private", "edit", _LIMIT_NOTE, "--old", "Duplicate row", "--new", "",
            "--match", "equals", "--expected-count", "2", "--occurrence", "2",
            "--dry-run", "--require-non-system-paper", "--json",
        ],
        [
            "--private", "batch", "move", "--folder", _LIMIT_NOTE,
            "--items", _batch_items(100), "--json",
        ],
        [
            "--private", "checklist", "--if-folder-identifier", "F", "--",
            _LIMIT_NOTE, *[f"item {index}" for index in range(130)],
        ],
    ],
    ids=[
        "compose-60-KiB-blocks",
        "markdown-65536-three-byte-characters",
        "edit-empty-new",
        "batch-100-items",
        "checklist-130-items",
    ],
)
def test_host_argv_limits_admit_documented_inline_inputs(argv):
    parsed, _args = read_broker._validated_argv(argv)

    assert parsed == argv


def test_host_argv_limit_errors_name_the_limit_that_was_hit():
    oversized = "x" * (read_broker.MAX_ARGUMENT_ITEM_BYTES + 1)
    with pytest.raises(read_broker.ReadBrokerError) as item_error:
        read_broker._validated_argv(
            ["import-markdown", "--text", oversized, "--title", "Long"]
        )
    assert item_error.value.code == "broker_input_too_large"
    assert str(item_error.value) == (
        f"Capability Host argument 2 is {len(oversized)} bytes, over the "
        f"{read_broker.MAX_ARGUMENT_ITEM_BYTES}-byte limit for one argument"
    )

    largest = "y" * read_broker.MAX_ARGUMENT_ITEM_BYTES
    with pytest.raises(read_broker.ReadBrokerError) as total_error:
        read_broker._validated_argv(["search", "--", largest, largest, largest, largest])
    assert total_error.value.code == "broker_input_too_large"
    assert f"over the {read_broker.MAX_ARGUMENT_BYTES}-byte limit for all arguments" in str(
        total_error.value
    )

    with pytest.raises(read_broker.ReadBrokerError) as count_error:
        read_broker._validated_argv(
            ["search", "--", *["word"] * read_broker.MAX_ARGUMENTS]
        )
    assert count_error.value.code == "broker_input_too_large"
    assert f"{read_broker.MAX_ARGUMENTS}-argument limit" in str(count_error.value)

    # Content problems keep a distinct code and name the offending argument.
    for argv, message in (
        (["search", "a\0b"], "argument 1 is not a NUL-free string"),
        (["search", 7], "argument 1 is not a NUL-free string"),
        (["search", "\udc80"], "argument 1 is not valid UTF-8"),
    ):
        with pytest.raises(read_broker.ReadBrokerError, match=message) as content_error:
            read_broker._validated_argv(argv)
        assert content_error.value.code == "invalid_broker_request"


def test_forced_routing_sends_large_inline_blocks_to_the_host(monkeypatch, capsys):
    monkeypatch.setenv(read_broker.MODE_ENV, "force")
    monkeypatch.delenv("NOTESCTL_STORE_PATH", raising=False)
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    requests = []

    def fake_request(payload, *, timeout, capabilities=None):
        requests.append(payload)
        if payload["operation"] == "status":
            return _host_status(version=private_mod.PRIVATE_PROTOCOL_VERSION)
        return {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "status": "ok",
            "exitCode": 0,
            "stdoutBase64": "",
            "stderrBase64": "",
        }

    monkeypatch.setattr(read_broker, "_request", fake_request)
    blocks = [{"type": "body", "text": "Meeting notes. " * 400} for _ in range(8)]

    assert cli.main(
        ["--json", "compose", "--mode", "create", "--title", "Weekly sync",
         "--blocks", json.dumps(blocks)]
    ) == 0

    run = requests[-1]
    assert run["operation"] == "run"
    assert json.loads(run["argv"][run["argv"].index("--blocks") + 1]) == blocks
    assert capsys.readouterr().out == ""


def _stale_contract(**changes):
    return {**read_broker._private_contract_request(), **changes}


@pytest.mark.parametrize(
    "contract",
    [
        None,
        _stale_contract(version=read_broker._private_contract_request()["version"] - 1),
        _stale_contract(requiredActions=["protocol_version"]),
    ],
    ids=["missing", "older-version", "different-actions"],
)
def test_host_rejects_private_run_without_current_contract_before_dispatch(
    tmp_path, monkeypatch, contract
):
    launched = []
    monkeypatch.setattr(
        read_broker,
        "_run_cli",
        lambda *_args, **_kwargs: launched.append(True) or (0, b"", b""),
    )
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": "run",
        "argv": ["--private", "create", "--title", "Private"],
        "stdinBase64": "",
        "queueBudgetSeconds": 7,
    }
    if contract is not None:
        request["privateContract"] = contract

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._handle_request(
            request,
            broker_socket=tmp_path / "unused.sock",
            hosted_runtime=object(),
        )

    assert error.value.code == "private_protocol_mismatch"
    assert launched == []


def test_host_accepts_private_run_with_current_contract(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(
        read_broker,
        "_guarded_dispatch",
        lambda runtime, action: action(runtime),
    )
    monkeypatch.setattr(
        read_broker,
        "_run_cli",
        lambda *_args, **_kwargs: launched.append(True) or (0, b"", b""),
    )
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": "run",
        "argv": ["--private", "create", "--title", "Private"],
        "stdinBase64": "",
        "queueBudgetSeconds": 7,
        "privateContract": read_broker._private_contract_request(),
    }

    response = read_broker._handle_request(
        request,
        broker_socket=tmp_path / "unused.sock",
        hosted_runtime=object(),
    )

    assert response["status"] == "ok"
    assert launched == [True]


@pytest.mark.parametrize(
    "argv",
    [
        ["attachments", "--note-id", "1", "--export-dir", "/tmp/out"],
        ["paper", "1", "--png", "/tmp/out.png"],
        ["export", "--export-format", "markdown", "--output", "/tmp/out.md"],
    ],
)
def test_host_rejects_raw_output_paths(argv):
    with pytest.raises(read_broker.ReadBrokerError, match="output capability"):
        read_broker._validated_argv(argv)


def test_host_rejects_named_template_before_template_store_access(monkeypatch):
    monkeypatch.setattr(
        "notesctl.template_store.TemplateStore.load",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("host attempted mutable template access")
        ),
    )
    with pytest.raises(read_broker.ReadBrokerError, match="materialized") as error:
        read_broker._validated_argv(
            ["export", "--template", "standard-markdown", "--json"]
        )
    assert error.value.code == "broker_command_denied"


def test_paragraph_native_custom_store_never_routes_to_installed_host(
    tmp_path, monkeypatch
):
    custom_store = tmp_path / "NoteStore.sqlite"
    custom_store.write_bytes(b"synthetic")
    monkeypatch.delenv(read_broker.MODE_ENV, raising=False)
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(custom_store))
    monkeypatch.setattr(read_broker, "routing_available", lambda: True)
    hosted = []
    monkeypatch.setattr(
        read_broker,
        "execute_paragraph_link_native",
        lambda _request: hosted.append(1),
    )
    monkeypatch.setattr(
        paragraph_link_native,
        "execute_envelope",
        lambda request: {"schemaVersion": 1, "ok": True, "result": request},
    )

    request = {"sentinel": "custom-store"}
    assert cli._execute_paragraph_link_native(request) == request
    assert read_broker.paragraph_native_routing_available() is False
    monkeypatch.setenv(read_broker.MODE_ENV, "force")
    assert cli._execute_paragraph_link_native(request) == request
    assert hosted == []


def test_every_cli_command_is_explicitly_local_or_hosted():
    import argparse

    parser = cli.build_parser()
    subparsers = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    commands = set(subparsers.choices)
    assert read_broker.LOCAL_COMMANDS == {
        "completion",
        "config",
        "doctor",
        "help",
        "mcp",
        "onboard",
        "permissions",
        "template",
        "url-handler",
    }
    assert commands > read_broker.LOCAL_COMMANDS
    assert not (commands - read_broker.LOCAL_COMMANDS) & read_broker.LOCAL_COMMANDS


def test_mcp_is_caller_local():
    import argparse

    assert read_broker.is_namespace_allowed(argparse.Namespace(command="mcp")) is False


def test_only_paper_svg_analysis_is_caller_local():
    assert (
        read_broker.is_namespace_allowed(
            SimpleNamespace(command="paper", analyze_svg="/tmp/in.svg")
        )
        is False
    )
    for namespace in (
        SimpleNamespace(command="paper", analyze_svg=None, note_id="1"),
        SimpleNamespace(command="paper", analyze_svg=None, from_svg="/tmp/in.svg"),
        SimpleNamespace(command="paper", analyze_svg=None, drawing_json="/tmp/in.json"),
    ):
        assert read_broker.is_namespace_allowed(namespace) is True


def test_paper_command_scope_exposes_local_analysis_and_hosted_modes():
    scope = read_broker._partial_command_scope(cli.build_parser())["paper"]

    assert scope == {
        "selectorDest": "analyze_svg",
        "hostedModes": ["author", "read"],
        "localModes": ["analyze-svg"],
        "modeCount": 3,
    }


def test_every_paragraph_link_action_is_explicitly_local_or_hosted():
    import argparse

    parser = cli.build_parser()
    scope = read_broker._partial_command_scope(parser)["paragraph-link"]
    top = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    paragraph_parser = top.choices["paragraph-link"]
    actions = next(
        action
        for action in paragraph_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    parser_actions = set(actions.choices)

    assert parser_actions == (
        read_broker.PARAGRAPH_LINK_HOSTED_ACTIONS
        | read_broker.PARAGRAPH_LINK_LOCAL_ACTIONS
    )
    assert not (
        read_broker.PARAGRAPH_LINK_HOSTED_ACTIONS
        & read_broker.PARAGRAPH_LINK_LOCAL_ACTIONS
    )
    assert scope == {
        "hostedActions": [],
        "localActions": [
            "create",
            "delete",
            "disable",
            "heal",
            "list",
            "open",
            "resolve",
            "setup",
            "show",
            "status",
        ],
        "actionCount": 10,
    }


@pytest.mark.parametrize(
    "action,tail",
    [
        ("setup", []),
        ("status", []),
        ("disable", []),
        ("list", []),
        ("show", ["00000000-0000-0000-0000-000000000001"]),
        ("delete", ["00000000-0000-0000-0000-000000000001"]),
        ("create", ["1", "paragraph text"]),
        ("heal", ["00000000-0000-0000-0000-000000000001"]),
        ("resolve", ["00000000-0000-0000-0000-000000000001"]),
        ("open", ["00000000-0000-0000-0000-000000000001"]),
    ],
)
def test_raw_broker_denies_local_paragraph_link_actions(action, tail):
    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._validated_argv(["paragraph-link", action, *tail])
    assert error.value.code == "broker_command_denied"


def test_peer_uid_uses_darwin_local_credentials(monkeypatch):
    class Connection:
        def getsockopt(self, level, option, size):
            assert (level, option, size) == (0, 1, 128)
            return b"\0\0\0\0" + os.getuid().to_bytes(4, sys.byteorder) + b"\0" * 8

    monkeypatch.setattr(read_broker.sys, "platform", "darwin")
    monkeypatch.setattr(read_broker.socket, "LOCAL_PEERCRED", 1, raising=False)
    assert read_broker._peer_uid(Connection()) == os.getuid()


def test_broker_rejects_protocol_mismatch_before_dispatch(tmp_path):
    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._handle_request(
            {"protocolVersion": 999, "operation": "run", "argv": ["stats"]},
            broker_socket=tmp_path / "unused.sock",
        )
    assert error.value.code == "read_broker_protocol_mismatch"


def test_client_and_status_fail_closed_for_stale_capability_host(monkeypatch):
    sent = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def settimeout(self, _timeout):
            return None

        def connect(self, _path):
            return None

    monkeypatch.setattr(
        read_broker,
        "_socket_metadata",
        lambda _path: {"secure": True},
    )
    monkeypatch.setattr(read_broker, "_launch_agent_status", lambda: {})
    monkeypatch.setattr(read_broker.socket, "socket", lambda *_args: Connection())
    monkeypatch.setattr(
        read_broker,
        "_send_request_frame",
        lambda _connection, payload, _bundle: sent.append(payload),
    )
    monkeypatch.setattr(
        read_broker,
        "_recv_frame",
        lambda *_args, **_kwargs: {
            "protocolVersion": read_broker.PROTOCOL_VERSION - 1,
            "status": "ok",
            "store": {"readable": True, "schemaOk": True},
        },
    )

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._request(
            {
                "protocolVersion": read_broker.PROTOCOL_VERSION,
                "operation": "ping",
            },
            timeout=1,
        )
    assert error.value.code == "read_broker_protocol_mismatch"

    status = read_broker.status(timeout=1, full=False)
    assert status["available"] is False
    assert status["ready"] is False
    assert status["protocolVersion"] is None
    assert status["expectedProtocolVersion"] == read_broker.PROTOCOL_VERSION
    assert "does not match this CLI" in status["error"]
    assert all(
        request["protocolVersion"] == read_broker.PROTOCOL_VERSION
        for request in sent
    )


def test_permission_requests_are_executed_inside_the_host(tmp_path, monkeypatch):
    from notesctl import capability_host

    monkeypatch.setattr(
        capability_host,
        "request_permission",
        lambda kind: {kind: "authorized", "status": "ok"},
    )
    response = read_broker._handle_request(
        {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "operation": "requestPermission",
            "permission": "automation",
        },
        broker_socket=tmp_path / "unused.sock",
        hosted_runtime=_stub_hosted_runtime(tmp_path),
    )
    assert response["permission"]["automation"] == "authorized"


def test_permission_client_rejects_unknown_permission(monkeypatch):
    with pytest.raises(ValueError, match="unsupported"):
        read_broker.request_permission("camera")


def test_frame_reader_rejects_oversized_payload_before_reading_body():
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        right.sendall((read_broker.MAX_REQUEST_BYTES + 1).to_bytes(4, "big"))
        with pytest.raises(read_broker.ReadBrokerError) as error:
            read_broker._recv_frame(left, limit=read_broker.MAX_REQUEST_BYTES)
        assert error.value.code == "invalid_broker_request"
    finally:
        left.close()
        right.close()


def test_spawned_cli_environment_drops_caller_overrides_and_secrets(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NOTESCTL_STORE_PATH", "/protected/other.sqlite")
    monkeypatch.setenv("PYTHONPATH", "/tmp/injected")
    monkeypatch.setenv("NOTESCTL_PRIVATE_PATH", "/tmp/injected-helper")
    monkeypatch.setenv("EXAMPLE_SECRET", "do-not-forward")
    monkeypatch.setenv("TMPDIR", "/attacker/controlled")

    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    environment = read_broker._service_environment(
        tmp_path / "broker.sock", hosted_runtime
    )

    assert environment[read_broker.ACTIVE_ENV] == "1"
    assert environment[read_broker.SOCKET_ENV] == str(tmp_path / "broker.sock")
    assert environment["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert environment["TMPDIR"] == "/private/tmp"
    assert environment[read_broker.ARCHIVE_FD_ENV] == str(hosted_runtime.archive_fd)
    assert environment[read_broker.HOST_CDHASH_ENV] == hosted_runtime.expected_cdhash
    assert environment[read_broker.RUNTIME_ENV] == str(hosted_runtime.runtime)
    assert environment[read_broker.CAPABILITY_HOST_APP_ENV] == str(hosted_runtime.app)
    assert "PWD" not in environment
    assert "NOTESCTL_STORE_PATH" not in environment
    assert environment["NOTESCTL_PRIVATE_PATH"] == str(
        hosted_runtime.runtime / "bin/notesctl-private"
    )
    assert "NOTESCTL_PASTEBOARD_PATH" not in environment
    assert "PYTHONPATH" not in environment
    assert "EXAMPLE_SECRET" not in environment


def test_spawned_cli_receives_bounded_stdin_fixed_cwd_and_private_tmpdir(tmp_path):
    hosted_runtime = _fake_hosted_runtime(
        tmp_path,
        """\
import json
import os
tmpdir = os.environ["TMPDIR"]
print(json.dumps({
    "cwd": os.getcwd(),
    "stdin": sys.stdin.read(),
    "argv": sys.argv[1:],
    "tmpdir": tmpdir,
    "tmpMode": oct(os.stat(tmpdir).st_mode & 0o777),
    "hasPwd": "PWD" in os.environ,
}))
""",
    )
    cwd = tmp_path / "workspace"
    cwd.mkdir()

    code, stdout, stderr = read_broker._run_cli(
        ["compose", "--stdin", "--json"],
        hosted_runtime=hosted_runtime,
        broker_socket=tmp_path / "broker.sock",
        stdin=b'{"title":"Hosted"}',
    )

    assert code == 0
    assert stderr == b""
    result = json.loads(stdout)
    assert result == {
        "cwd": str(hosted_runtime.runtime),
        "stdin": '{"title":"Hosted"}',
        "argv": ["compose", "--stdin", "--json"],
        "tmpdir": result["tmpdir"],
        "tmpMode": "0o700",
        "hasPwd": False,
    }
    assert result["tmpdir"].startswith("/private/tmp/notesctl-host-")
    assert not Path(result["tmpdir"]).exists()


def test_changing_client_cwd_does_not_change_hosted_child_cwd(tmp_path, monkeypatch):
    hosted_runtime = _fake_hosted_runtime(
        tmp_path,
        "import os\nprint(os.getcwd())\n",
    )
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    monkeypatch.chdir(hostile)

    code, stdout, stderr = read_broker._run_cli(
        ["stats", "--json"],
        hosted_runtime=hosted_runtime,
        broker_socket=tmp_path / "broker.sock",
        stdin=b"",
        timeout=5,
    )

    assert code == 0
    assert stderr == b""
    assert stdout.decode().strip() == str(hosted_runtime.runtime)


def test_spawned_cli_reenters_through_isolated_archive(tmp_path):
    hosted_runtime = _fake_hosted_runtime(
        tmp_path,
        """\
import json
print(json.dumps({
    "isolated": sys.flags.isolated,
    "noSite": sys.flags.no_site,
    "argv": sys.argv[1:],
}))
""",
    )

    code, stdout, stderr = read_broker._run_cli(
        ["stats", "--json"],
        hosted_runtime=hosted_runtime,
        broker_socket=tmp_path / "broker.sock",
        stdin=b"",
        timeout=5,
    )

    assert code == 0
    assert stderr == b""
    assert json.loads(stdout) == {
        "isolated": 1,
        "noSite": 1,
        "argv": ["stats", "--json"],
    }


_REPORT = """\
import json, os
def report():
    print(json.dumps({
        "pid": os.getpid(), "argv": sys.argv, "stdin": sys.stdin.read(), "tmpdir": os.environ["TMPDIR"],
        "tmpMode": oct(os.stat(os.environ["TMPDIR"]).st_mode & 0o777),
    }))
    return 3
"""
# The archive's real "ready" mode, with the CLI's own main() replaced by the report above.
_READY_SETUP = _REPORT + """\
if sys.argv[1] == 'ready':
    sys.path.insert(0, %r)
    from notesctl import cli, read_broker
    cli.main = report
    raise SystemExit(read_broker.run_ready_command([]))
""" % str(Path(__file__).parents[1])


@pytest.fixture
def ready(tmp_path):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(report())\n", _READY_SETUP)
    waiting = read_broker.ReadyProcess(hosted_runtime, tmp_path / "broker.sock")

    def run(argv, **options):
        code, stdout, stderr = read_broker._run_cli(
            argv, hosted_runtime=hosted_runtime, broker_socket=tmp_path / "broker.sock",
            ready=waiting, timeout=30, **{"stdin": b"", **options},
        )
        assert (code, stderr) == (3, b"")
        return json.loads(stdout)

    yield SimpleNamespace(waiting=waiting, run=run)
    left = waiting.take()
    if left is not None:
        # Closing its input is all it takes to end one that got no command.
        assert left.communicate(timeout=30) == (b"", b"")
        assert left.returncode == 0


def test_a_ready_process_runs_one_command_and_is_replaced(ready):
    ready.waiting.start()
    first, again = ready.waiting._process, ready.waiting.start()
    assert ready.waiting._process is first and again is None

    seen = ready.run(["compose", "--stdin", "--json"], stdin="{\"title\":\"Caffè\"}".encode())

    scratch = seen["tmpdir"]
    assert seen == {
        "pid": first.pid, "argv": ["notesctl", "compose", "--stdin", "--json"],
        "stdin": "{\"title\":\"Caffè\"}", "tmpdir": scratch, "tmpMode": "0o700",
    }
    assert scratch.startswith("/private/tmp/notesctl-host-") and not Path(scratch).exists()
    second = ready.waiting._process
    assert second.pid != first.pid and second.poll() is None
    assert ready.run(["stats"])["pid"] == second.pid


def test_a_dead_ready_process_never_loses_the_command(ready):
    ready.waiting.start()
    dead = ready.waiting._process
    dead.kill()
    dead.wait()

    assert ready.run(["stats"])["pid"] != dead.pid
    assert ready.waiting._process.poll() is None


# Each process moves to its own place in the archive, waits there, then reads.
_HOLD_PLACE = """\
handle = open(sys.argv[0], 'rb', buffering=0)
handle.seek(int(sys.argv[2]))
print('there', flush=True)
sys.stdin.readline()
print(handle.tell(), handle.read(8).hex(), flush=True)
"""


@pytest.mark.parametrize("mode", ["cli", "ready"])
def test_overlapping_starts_keep_their_own_place_in_the_archive(tmp_path, mode):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "", _HOLD_PLACE + "raise SystemExit(0)\n")
    archive = os.pread(hosted_runtime.archive_fd, 1 << 20, 0)
    environment = read_broker._service_environment(tmp_path / "broker.sock", hosted_runtime)
    started = []
    os.lseek(hosted_runtime.archive_fd, 21, os.SEEK_SET)
    try:
        # Both are inside the archive at once: the second moves after the first has, before it reads.
        for place in ("30", "7"):
            process = read_broker._spawn_cli(
                [mode, place], hosted_runtime=hosted_runtime, environment=environment, stdin=subprocess.PIPE
            )
            started.append(process)
            assert process.stdout.readline() == b"there\n"
        for process, place in zip(started, (30, 7)):
            stdout, stderr = process.communicate(b"\n", timeout=30)
            assert (stdout.decode().split(), stderr) == ([str(place), archive[place : place + 8].hex()], b"")
        assert os.lseek(hosted_runtime.archive_fd, 0, os.SEEK_CUR) == 21  # the host's own place too
    finally:
        for process in started:
            process.kill()
            process.wait()
        os.close(hosted_runtime.archive_fd)


def test_only_the_apps_own_launcher_gets_the_hosts_descriptor(monkeypatch, tmp_path):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "")
    # The app's launcher accepts only the fixed /dev/fd/198 and unpacks its own archive.
    monkeypatch.setattr(sys, "executable", str(hosted_runtime.app / "Contents/MacOS/NotesCTL Python Runtime"))
    with read_broker._archive_for_child(hosted_runtime) as descriptor:
        assert descriptor == hosted_runtime.archive_fd
    # Any other Python loads from what it gets, whatever its name.
    monkeypatch.setattr(sys, "executable", str(tmp_path / "NotesCTL Python Runtime"))
    with read_broker._archive_for_child(hosted_runtime) as descriptor:
        assert descriptor != hosted_runtime.archive_fd
    os.close(hosted_runtime.archive_fd)


def test_run_ready_command_tolerates_missing_time_tzset(monkeypatch, tmp_path):
    payload = json.dumps({"argv": ["recent", "--limit", "5"], "scratch": str(tmp_path)}).encode()
    stdin = SimpleNamespace(buffer=io.BytesIO(struct.pack("!I", len(payload)) + payload))
    called: list[list[str]] = []

    def fake_run_and_exit() -> None:
        called.append(list(sys.argv))
        raise SystemExit(0)

    monkeypatch.setattr(read_broker.sys, "stdin", stdin)
    monkeypatch.setattr(read_broker.sys, "argv", ["notesctl"])
    monkeypatch.delattr(read_broker.time, "tzset", raising=False)
    monkeypatch.setattr(cli, "prepare", lambda: None)
    monkeypatch.setattr(cli, "run_and_exit", fake_run_and_exit)

    with pytest.raises(SystemExit) as exc:
        read_broker.run_ready_command([])

    assert exc.value.code == 0
    assert called == [["notesctl", "recent", "--limit", "5"]]


def test_client_files_never_reach_the_ready_process(ready, tmp_path):
    waiting = SimpleNamespace(poll=lambda: None)
    ready.waiting._process = waiting
    (tmp_path / "input.json").write_text("{}")
    capabilities = read_broker.CapabilityBundle()
    with open(tmp_path / "input.json", "rb") as handle:
        capabilities.add(handle.fileno(), kind="file", access="read")
    with capabilities:
        assert ready.run(["stats"], capabilities=capabilities)["argv"] == ["notesctl", "stats"]
    assert ready.waiting.take() is waiting


def test_hosted_runtime_uses_exact_sealed_app_layout(tmp_path):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    assert read_broker._sealed_app_for_runtime(hosted_runtime.runtime) == hosted_runtime.app
    with pytest.raises(read_broker.ReadBrokerError, match="outside a sealed app"):
        read_broker._sealed_app_for_runtime(tmp_path / "CapabilityRuntime")


def test_post_start_signature_failure_blocks_cli_spawn(tmp_path, monkeypatch):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    verification_calls = []

    def fail_verification(app, expected_cdhash):
        verification_calls.append((app, expected_cdhash))
        return -67061  # errSecCSSignatureFailed

    launched = []
    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", _VERIFY_SEALED_BUNDLE)
    monkeypatch.setattr(read_broker, "verify_sealed_app", fail_verification)
    monkeypatch.setattr(
        read_broker.subprocess,
        "Popen",
        lambda *args, **kwargs: launched.append((args, kwargs)),
    )

    with pytest.raises(read_broker.ReadBrokerError, match="signature verification"):
        read_broker._handle_request(
            {
                "protocolVersion": read_broker.PROTOCOL_VERSION,
                "operation": "run",
                "argv": ["stats", "--json"],
                "stdinBase64": "",
                "queueBudgetSeconds": 7,
            },
            broker_socket=tmp_path / "broker.sock",
            hosted_runtime=hosted_runtime,
            ready=SimpleNamespace(take=lambda: launched.append("ready"), start=lambda: launched.append("start")),
        )

    # The process that waits for the next command is not started either.
    read_broker.ReadyProcess(hosted_runtime, tmp_path / "broker.sock").start()

    assert launched == []
    assert verification_calls == [(hosted_runtime.app, hosted_runtime.expected_cdhash)] * 2


@pytest.mark.parametrize("resign", [False, True], ids=["tamper", "resign"])
def test_native_operation_rejects_post_start_bundle_change(
    tmp_path, monkeypatch, resign
):
    from notesctl import paragraph_link_native

    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    changed_resource = hosted_runtime.runtime.parent / "changed-after-launch"
    changed_resource.write_text("changed", encoding="utf-8")
    if resign:
        subprocess.run(
            [
                "/usr/bin/codesign",
                "--force",
                "--deep",
                "--sign",
                "-",
                str(hosted_runtime.app),
            ],
            check=True,
            capture_output=True,
        )
    executed = []
    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", _VERIFY_SEALED_BUNDLE)
    monkeypatch.setattr(
        paragraph_link_native,
        "execute_envelope",
        lambda _request: executed.append(True),
    )
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": read_broker.PARAGRAPH_LINK_NATIVE_OPERATION,
        "paragraphLinkRequest": {"schemaVersion": 1, "action": "heal"},
        "queueBudgetSeconds": 5,
        "privateContract": read_broker._private_contract_request(),
        "capabilities": [],
        "outputCapabilities": [],
    }

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._handle_request(
            request,
            broker_socket=tmp_path / "broker.sock",
            hosted_runtime=hosted_runtime,
        )

    assert error.value.code == "broker_launch_failed"
    assert executed == []


@pytest.mark.parametrize("resign", [False, True], ids=["tamper", "resign"])
def test_native_settle_reverifies_before_private_helper_spawn(
    tmp_path, monkeypatch, resign
):
    from notesctl import paragraph_link_native
    from notesctl import private

    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    helper = hosted_runtime.runtime / "bin/notesctl-private"
    spawned = []

    def replace_helper_during_settle(_seconds):
        helper.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
        helper.chmod(0o755)
        if resign:
            subprocess.run(
                [
                    "/usr/bin/codesign",
                    "--force",
                    "--deep",
                    "--sign",
                    "-",
                    str(hosted_runtime.app),
                ],
                check=True,
                capture_output=True,
            )

    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", _VERIFY_SEALED_BUNDLE)
    monkeypatch.setattr(private, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private,
        "private_call_result",
        lambda *_args, **_kwargs: spawned.append(True),
    )
    monkeypatch.setattr(
        paragraph_link_native.time,
        "sleep",
        replace_helper_during_settle,
    )
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": read_broker.PARAGRAPH_LINK_NATIVE_OPERATION,
        "paragraphLinkRequest": {
            "schemaVersion": 1,
            "action": "heal",
            "anchor": {
                "id": "33333333-3333-4333-8333-333333333333",
                "noteIdentifier": "11111111-1111-4111-8111-111111111111",
                "paragraphId": "22222222-2222-4222-8222-222222222222",
                "paragraphIndex": 1,
                "style": 3,
                "text": "Target paragraph",
                "normalizedText": "target paragraph",
                "previousNormalizedText": "title",
                "nextNormalizedText": "",
                "label": None,
                "createdAt": "2026-08-26T00:00:00Z",
                "updatedAt": "2026-08-26T00:00:00Z",
                "revision": 1,
            },
            "settleSeconds": 10,
        },
        "queueBudgetSeconds": 15,
        "privateContract": read_broker._private_contract_request(),
        "capabilities": [],
        "outputCapabilities": [],
    }

    try:
        with pytest.raises(read_broker.ReadBrokerError) as error:
            read_broker._handle_request(
                request,
                broker_socket=tmp_path / "broker.sock",
                hosted_runtime=hosted_runtime,
            )
    finally:
        os.close(hosted_runtime.archive_fd)

    assert error.value.code == "broker_launch_failed"
    assert spawned == []


@pytest.mark.parametrize("resign", [False, True], ids=["tamper", "resign"])
@pytest.mark.parametrize(
    ("operation", "relative_target"),
    [
        ("status", "Contents/Resources/CapabilityRuntime/bin/notesctl-private"),
        ("status", "Contents/Resources/CapabilityRuntime/bin/notesctl-bridge"),
        ("status", "Contents/MacOS/NotesCTL Test"),
        ("requestPermission", "Contents/MacOS/NotesCTL Test"),
        ("permissionStatus", "Contents/MacOS/NotesCTL Test"),
    ],
    ids=[
        "status-private",
        "status-bridge",
        "status-host",
        "request-permission",
        "permission-status",
    ],
)
def test_protected_dispatch_rejects_replaced_bundle_code(
    tmp_path, monkeypatch, resign, operation, relative_target
):
    from notesctl import bridge, capability_host, private

    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    target = hosted_runtime.app / relative_target
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
    target.chmod(0o755)
    if resign:
        subprocess.run(
            [
                "/usr/bin/codesign",
                "--force",
                "--deep",
                "--sign",
                "-",
                str(hosted_runtime.app),
            ],
            check=True,
            capture_output=True,
        )

    executed = []

    def protected_store_path():
        executed.append("store")
        return tmp_path / "NoteStore.sqlite"

    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", _VERIFY_SEALED_BUNDLE)
    monkeypatch.setattr(read_broker, "resolve_store_path", protected_store_path)
    monkeypatch.setattr(
        private,
        "probe_protocol_version",
        lambda: executed.append("private-protocol") or {},
    )
    monkeypatch.setattr(
        private,
        "capabilities",
        lambda: executed.append("private-capabilities") or {},
    )
    monkeypatch.setattr(
        bridge,
        "probe_protocol_version",
        lambda: executed.append("bridge-protocol") or {},
    )
    monkeypatch.setattr(
        capability_host,
        "permission_status",
        lambda: executed.append("permission-status") or {},
    )
    monkeypatch.setattr(
        capability_host,
        "request_permission",
        lambda _kind: executed.append("request-permission") or {},
    )
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": operation,
    }
    if operation == "requestPermission":
        request["permission"] = "automation"

    try:
        with pytest.raises(read_broker.ReadBrokerError) as error:
            read_broker._handle_request(
                request,
                broker_socket=tmp_path / "broker.sock",
                hosted_runtime=hosted_runtime,
            )
    finally:
        os.close(hosted_runtime.archive_fd)

    assert error.value.code == "broker_launch_failed"
    assert executed == []


def test_ping_verifies_the_host_without_executing_native_helpers(
    tmp_path, monkeypatch
):
    from notesctl import bridge, capability_host, private

    store = build_basic_store(tmp_path / "NoteStore.sqlite")
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(store))
    verified = []
    monkeypatch.setattr(
        read_broker,
        "_verify_sealed_bundle",
        lambda runtime: verified.append(runtime),
    )

    def unexpected_helper(*_args, **_kwargs):
        raise AssertionError("ping executed a native helper")

    monkeypatch.setattr(private, "probe_protocol_version", unexpected_helper)
    monkeypatch.setattr(private, "capabilities", unexpected_helper)
    monkeypatch.setattr(bridge, "probe_protocol_version", unexpected_helper)
    monkeypatch.setattr(capability_host, "permission_status", unexpected_helper)
    runtime = _stub_hosted_runtime(tmp_path)

    response = read_broker._handle_request(
        {"protocolVersion": read_broker.PROTOCOL_VERSION, "operation": "ping"},
        broker_socket=tmp_path / "broker.sock",
        hosted_runtime=runtime,
    )

    assert response["store"]["readable"] is True
    assert verified == [runtime]


def test_guarded_dispatch_binds_every_native_path_to_the_running_bundle(
    tmp_path, monkeypatch
):
    runtime = _stub_hosted_runtime(tmp_path)
    monkeypatch.setenv(read_broker.RUNTIME_ENV, "/tmp/replaced-runtime")
    monkeypatch.setenv(read_broker.HOST_CDHASH_ENV, "f" * 40)
    monkeypatch.setenv(read_broker.CAPABILITY_HOST_APP_ENV, "/tmp/replaced.app")
    for key in read_broker.SEALED_RUNTIME_PATHS:
        monkeypatch.setenv(key, "/tmp/replaced-helper")

    environment = read_broker._guarded_dispatch(
        runtime,
        lambda _runtime: {
            read_broker.CAPABILITY_ACTIVE_ENV: os.environ[
                read_broker.CAPABILITY_ACTIVE_ENV
            ],
            read_broker.RUNTIME_ENV: os.environ[read_broker.RUNTIME_ENV],
            read_broker.HOST_CDHASH_ENV: os.environ[read_broker.HOST_CDHASH_ENV],
            read_broker.CAPABILITY_HOST_APP_ENV: os.environ[
                read_broker.CAPABILITY_HOST_APP_ENV
            ],
            **{
                key: os.environ[key]
                for key in read_broker.SEALED_RUNTIME_PATHS
            },
        },
    )

    assert environment[read_broker.CAPABILITY_ACTIVE_ENV] == "1"
    assert environment[read_broker.RUNTIME_ENV] == str(runtime.runtime)
    assert environment[read_broker.HOST_CDHASH_ENV] == runtime.expected_cdhash
    assert environment[read_broker.CAPABILITY_HOST_APP_ENV] == str(runtime.app)
    for key, relative_path in read_broker.SEALED_RUNTIME_PATHS.items():
        assert environment[key] == str(runtime.runtime.joinpath(*relative_path))


def test_full_status_reverifies_before_each_native_probe(tmp_path, monkeypatch):
    from notesctl import bridge, capability_host, private

    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    store = build_basic_store(tmp_path / "NoteStore.sqlite")
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(store))
    executed = []

    def replace_bridge_after_private_probe():
        executed.append("private-capabilities")
        replacement = hosted_runtime.runtime / "bin/notesctl-bridge"
        replacement.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
        replacement.chmod(0o755)
        return {}

    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", _VERIFY_SEALED_BUNDLE)
    monkeypatch.setattr(
        private,
        "probe_protocol_version",
        lambda: executed.append("private-protocol") or {},
    )
    monkeypatch.setattr(private, "capabilities", replace_bridge_after_private_probe)
    monkeypatch.setattr(
        bridge,
        "probe_protocol_version",
        lambda: executed.append("bridge-protocol") or {},
    )
    monkeypatch.setattr(
        capability_host,
        "permission_status",
        lambda: executed.append("permission-status") or {},
    )

    try:
        with pytest.raises(read_broker.ReadBrokerError) as error:
            read_broker._handle_request(
                {
                    "protocolVersion": read_broker.PROTOCOL_VERSION,
                    "operation": "status",
                },
                broker_socket=tmp_path / "broker.sock",
                hosted_runtime=hosted_runtime,
            )
    finally:
        os.close(hosted_runtime.archive_fd)

    assert error.value.code == "broker_launch_failed"
    assert executed == ["private-protocol", "private-capabilities"]


def test_timeout_terminates_the_complete_cli_process_group(tmp_path, monkeypatch):
    marker = tmp_path / "orphan-child-ran"
    hosted_runtime = _fake_hosted_runtime(
        tmp_path,
        """\
import subprocess
import time

subprocess.Popen([
    sys.executable,
    "-c",
    "import pathlib,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "time.sleep(0.3); pathlib.Path(%r).write_text('orphan')",
])
time.sleep(30)
""" % str(marker),
    )
    monkeypatch.setattr(read_broker, "PROCESS_TERM_GRACE_SECONDS", 0.05)

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._run_cli(
            ["stats", "--json"],
            hosted_runtime=hosted_runtime,
            broker_socket=tmp_path / "broker.sock",
            stdin=b"",
            timeout=0.05,
        )
    assert error.value.code == "broker_command_timeout"
    time.sleep(0.4)
    assert not marker.exists()


def test_timeout_kills_descendant_after_cli_parent_has_already_exited(
    tmp_path, monkeypatch
):
    marker = tmp_path / "parent-exited-child-ran"
    ready = tmp_path / "parent-exited-child-ready"
    hosted_runtime = _fake_hosted_runtime(
        tmp_path,
        """\
import pathlib
import subprocess
import time

subprocess.Popen([
    sys.executable,
    "-c",
    "import pathlib,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "pathlib.Path(%r).write_text('ready'); time.sleep(0.3); "
    "pathlib.Path(%r).write_text('orphan')",
])
ready = pathlib.Path(%r)
while not ready.exists():
    time.sleep(0.005)
""" % (str(ready), str(marker), str(ready)),
    )
    monkeypatch.setattr(read_broker, "PROCESS_TERM_GRACE_SECONDS", 0.05)

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._run_cli(
            ["stats", "--json"],
            hosted_runtime=hosted_runtime,
            broker_socket=tmp_path / "broker.sock",
            stdin=b"",
            timeout=0.05,
        )
    assert error.value.code == "broker_command_timeout"
    time.sleep(0.4)
    assert not marker.exists()


def test_connection_admission_is_bounded_and_rejects_excess_clients(monkeypatch):
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=read_broker.MAX_CLIENT_WORKERS
    )
    slots = threading.BoundedSemaphore(read_broker.MAX_CLIENT_WORKERS)
    monkeypatch.setattr(read_broker, "_CLIENT_SLOTS", slots)
    release = threading.Event()
    started = []
    started_lock = threading.Lock()

    def slow_handler(connection):
        with started_lock:
            started.append(connection.fileno())
        release.wait(timeout=2)
        connection.close()

    submitted = []
    clients = []
    for _ in range(read_broker.MAX_CLIENT_WORKERS):
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        clients.append(client)
        submitted.append(server)
        assert read_broker._submit_connection(executor, server, slow_handler)

    deadline = time.monotonic() + 1
    while len(started) < read_broker.MAX_CLIENT_WORKERS and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(started) == read_broker.MAX_CLIENT_WORKERS

    rejected = []
    for _ in range(5):
        client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        assert not read_broker._submit_connection(
            executor, server, lambda _socket: None
        )
        response = read_broker._recv_frame(
            client, limit=read_broker.MAX_RESPONSE_BYTES
        )
        rejected.append(response["code"])
        assert server.fileno() == -1
        client.close()

    assert rejected == ["broker_busy"] * 5
    release.set()
    executor.shutdown(wait=True)
    assert all(connection.fileno() == -1 for connection in submitted)
    for connection in clients:
        connection.close()


def test_stopping_service_refuses_to_spawn_a_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(read_broker, "_SERVICE_STOPPING", threading.Event())
    read_broker._SERVICE_STOPPING.set()
    launched = []
    monkeypatch.setattr(
        read_broker.subprocess,
        "Popen",
        lambda *args, **kwargs: launched.append((args, kwargs)),
    )

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._run_cli(
            ["stats", "--json"],
            hosted_runtime=read_broker.HostedRuntime(
                archive_fd=-1,
                expected_cdhash="a" * 40,
                runtime=tmp_path,
                app=tmp_path / "Unused.app",
            ),
            broker_socket=tmp_path / "broker.sock",
            stdin=b"",
        )
    assert error.value.code == "read_broker_unavailable"
    assert launched == []


def test_spawn_failure_removes_private_scratch(tmp_path, monkeypatch):
    hosted_runtime = _fake_hosted_runtime(tmp_path, "raise SystemExit(0)\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.setattr(read_broker, "_private_scratch_directory", lambda: scratch)
    monkeypatch.setattr(
        read_broker.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("launch failed")),
    )

    with pytest.raises(read_broker.ReadBrokerError, match="could not start"):
        read_broker._run_cli(
            ["stats", "--json"],
            hosted_runtime=hosted_runtime,
            broker_socket=tmp_path / "broker.sock",
            stdin=b"",
        )
    assert not scratch.exists()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["stats", "--json"], b""),
        (["compose", "--json"], b"\xff\x00bytes"),
        (["edit", "note-id", "--json"], b"\xff\x00bytes"),
        (["import-markdown", "--json"], b"\xff\x00bytes"),
        (["compose", "--blocks", "[]", "--json"], b""),
        (["edit", "note-id", "--old", "a", "--new", "b", "--json"], b""),
        (["import-markdown", "--text", "body", "--json"], b""),
    ],
)
def test_client_reads_stdin_only_for_parser_states_that_consume_it(
    argv, expected, monkeypatch
):
    class Input:
        buffer = __import__("io").BytesIO(b"\xff\x00bytes")

        @staticmethod
        def isatty():
            return False

    captured = {}
    monkeypatch.setattr(read_broker.sys, "stdin", Input())

    def fake_request(payload, timeout, capabilities=None):
        if payload["operation"] == "status":
            return _host_status(
                version=private_mod.PRIVATE_PROTOCOL_VERSION,
                compatible=True,
            )
        captured.update(payload)
        return {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "status": "ok",
            "exitCode": 0,
            "stdoutBase64": "",
            "stderrBase64": "",
        }

    monkeypatch.setattr(
        read_broker,
        "_request",
        fake_request,
    )

    assert read_broker.execute(argv) == 0
    assert __import__("base64").b64decode(captured["stdinBase64"]) == expected
    assert "cwd" not in captured


def _run_request(tmp_path, *, budget, connection=None, argv=("stats", "--json")):
    _, parsed = read_broker._validated_argv(list(argv))
    needs_contract = read_broker._namespace_requires_private_contract(parsed)
    return read_broker._handle_request(
        {
            "protocolVersion": read_broker.PROTOCOL_VERSION,
            "operation": "run",
            "argv": list(argv),
            "stdinBase64": "",
            "queueBudgetSeconds": budget,
            **({"privateContract": read_broker._private_contract_request()} if needs_contract else {}),
        },
        broker_socket=tmp_path / "unused.sock",
        hosted_runtime=_stub_hosted_runtime(tmp_path),
        client_connection=connection,
    )


def test_expired_queued_request_is_rejected_before_cli_dispatch(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(read_broker, "_run_cli", lambda *args, **kwargs: launched.append(1))
    monkeypatch.setattr(read_broker, "CLIENT_RESPONSE_GRACE_SECONDS", 0)
    assert read_broker._COMMAND_LOCK.acquire(timeout=1)
    try:
        with pytest.raises(read_broker.ReadBrokerError) as error:
            _run_request(tmp_path, budget=0.06)
    finally:
        read_broker._COMMAND_LOCK.release()
    assert error.value.code == "broker_request_expired"
    assert launched == []


def test_a_command_waiting_behind_a_transcription_is_refused_without_running(tmp_path, monkeypatch):
    ran = []
    release, started = threading.Event(), threading.Event()

    def run(argv, **_kwargs):
        ran.append(argv[0])
        started.set()
        assert release.wait(5)
        return 0, b"", b""

    monkeypatch.setattr(read_broker, "_run_cli", run)
    monkeypatch.setattr(read_broker, "TRANSCRIPTION_WAIT_SECONDS", 0.1)
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    transcription = threading.Thread(
        target=_run_request, args=(tmp_path,), kwargs={"budget": 30, "connection": server, "argv": ("transcribe", "1", "--json")}
    )
    transcription.start()
    try:
        assert started.wait(5)
        with pytest.raises(read_broker.ReadBrokerError) as error:
            _run_request(tmp_path, budget=30)
    finally:
        release.set()
        transcription.join(5)
        client.close()
        server.close()
    assert error.value.code == "broker_busy" and ran == ["transcribe"]
    assert _run_request(tmp_path, budget=30)["exitCode"] == 0  # and the next command runs again


def test_disconnected_queued_request_never_starts(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(read_broker, "_run_cli", lambda *args, **kwargs: launched.append(1))
    monkeypatch.setattr(read_broker, "CLIENT_RESPONSE_GRACE_SECONDS", 0)
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    assert read_broker._COMMAND_LOCK.acquire(timeout=1)
    result = []

    def queued_request():
        try:
            _run_request(tmp_path, budget=1, connection=server)
        except read_broker.ReadBrokerError as error:
            result.append(error.code)

    worker = threading.Thread(target=queued_request)
    worker.start()
    time.sleep(0.05)
    client.close()
    worker.join(timeout=1)
    read_broker._COMMAND_LOCK.release()
    server.close()

    assert not worker.is_alive()
    assert result == ["broker_client_disconnected"]
    assert launched == []


@pytest.mark.parametrize(
    ("argv", "stops"),
    [
        (["transcribe", "1", "--json"], True),
        (["transcribe", "1", "--stored", "--json"], False),
        (["--private", "pin", "0A1B2C3D-0000-4000-8000-000000000042", "--json"], False),
    ],
)
def test_only_live_transcription_stops_when_its_client_leaves(tmp_path, monkeypatch, argv, stops):
    # A write may be half way through saving a note, so it always finishes.
    given = {}
    monkeypatch.setattr(read_broker, "_run_cli", lambda *_args, **kwargs: given.update(kwargs) or (0, b"", b""))
    monkeypatch.setattr(read_broker, "CLIENT_RESPONSE_GRACE_SECONDS", 0)
    client, server = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    _run_request(tmp_path, budget=5, connection=server, argv=argv)
    abandoned = given["abandoned"]
    assert (abandoned is not None) is stops
    if stops:
        assert abandoned() is False
        client.close()
        assert abandoned() is True
    client.close()
    server.close()


def test_an_abandoned_command_is_terminated(tmp_path, monkeypatch):
    monkeypatch.setattr(read_broker, "PROCESS_TERM_GRACE_SECONDS", 0.05)
    started = time.monotonic()
    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._run_cli(
            ["transcribe", "1", "--json"],
            hosted_runtime=_fake_hosted_runtime(tmp_path, "import time\ntime.sleep(30)\n"),
            broker_socket=tmp_path / "broker.sock",
            stdin=b"",
            abandoned=lambda: True,
        )
    assert error.value.code == "broker_client_disconnected"
    assert time.monotonic() - started < 5


def test_ping_remains_responsive_while_a_command_waits_for_dispatch(
    tmp_path, monkeypatch
):
    store = build_basic_store(tmp_path / "NoteStore.sqlite")
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(store))
    monkeypatch.setattr(read_broker, "CLIENT_RESPONSE_GRACE_SECONDS", 0)
    monkeypatch.setattr(
        read_broker,
        "_run_cli",
        lambda *_args, **_kwargs: (0, b"", b""),
    )
    assert read_broker._COMMAND_LOCK.acquire(timeout=1)
    result = []

    def queued_request():
        try:
            _run_request(tmp_path, budget=0.5)
        except read_broker.ReadBrokerError as error:
            result.append(error.code)

    worker = threading.Thread(target=queued_request)
    worker.start()
    started = time.monotonic()
    response = read_broker._handle_request(
        {"protocolVersion": read_broker.PROTOCOL_VERSION, "operation": "ping"},
        broker_socket=tmp_path / "unused.sock",
        hosted_runtime=_stub_hosted_runtime(tmp_path),
    )
    elapsed = time.monotonic() - started
    read_broker._COMMAND_LOCK.release()
    worker.join(timeout=1)

    assert response["status"] == "ok"
    assert response["store"]["readable"] is True
    assert elapsed < 0.2


def test_host_rejects_cwd_and_oversized_stdin(tmp_path):
    with pytest.raises(read_broker.ReadBrokerError) as schema_error:
        read_broker._handle_request(
            {
                "protocolVersion": read_broker.PROTOCOL_VERSION,
                "operation": "run",
                "argv": ["stats", "--json"],
                "stdinBase64": "",
                "queueBudgetSeconds": 10,
                "cwd": str(tmp_path),
            },
            broker_socket=tmp_path / "unused.sock",
        )
    assert schema_error.value.code == "invalid_broker_request"
    with pytest.raises(read_broker.ReadBrokerError) as unknown_error:
        read_broker._handle_request(
            {
                "protocolVersion": read_broker.PROTOCOL_VERSION,
                "operation": "ping",
                "invented": True,
            },
            broker_socket=tmp_path / "unused.sock",
        )
    assert unknown_error.value.code == "invalid_broker_request"
    oversized = b"x" * (read_broker.MAX_STDIN_BYTES + 1)
    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._validated_stdin(
            __import__("base64").b64encode(oversized).decode("ascii")
        )
    assert error.value.code == "broker_input_too_large"


def test_client_rejects_a_world_readable_socket(tmp_path, monkeypatch):
    with tempfile.TemporaryDirectory(prefix="nctl-socket-", dir="/tmp") as short_tmp:
        broker_socket = Path(short_tmp) / "broker.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(broker_socket))
            broker_socket.chmod(0o666)
            monkeypatch.setenv(read_broker.SOCKET_ENV, str(broker_socket))
            with pytest.raises(read_broker.ReadBrokerError, match="unsafe permissions"):
                read_broker._request(
                    {"protocolVersion": 1, "operation": "status"}, timeout=0.1
                )
        finally:
            listener.close()


def test_unreachable_host_leaves_no_output_proof_files(tmp_path, monkeypatch):
    from argparse import Namespace

    from notesctl.host_capabilities import CapabilityBundle
    from notesctl.output_capability_plan import plan_output_destinations

    destination = tmp_path / "exports"
    destination.mkdir()
    with tempfile.TemporaryDirectory(prefix="nctl-socket-", dir="/tmp") as short_tmp:
        # A crashed host leaves its socket file behind with nobody listening.
        broker_socket = Path(short_tmp) / "broker.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(broker_socket))
        broker_socket.chmod(0o600)
        listener.close()
        monkeypatch.setenv(read_broker.SOCKET_ENV, str(broker_socket))
        bundle = CapabilityBundle()
        argv = plan_output_destinations(
            ["attachments", "--export-dir", str(destination), "--json"],
            Namespace(command="attachments"),
            bundle,
        )
        with pytest.raises(read_broker.ReadBrokerError, match="could not reach"):
            read_broker.execute(argv, capabilities=bundle)

    assert list(destination.iterdir()) == []


def test_server_rejects_a_socket_path_that_macos_cannot_bind(tmp_path, monkeypatch):
    monkeypatch.setattr(read_broker.sys, "platform", "darwin")
    too_long = tmp_path / ("x" * 104)
    with pytest.raises(read_broker.ReadBrokerError, match="103-byte limit"):
        read_broker._prepare_socket(too_long)


def test_cli_falls_back_only_after_direct_tcc_access_failure(monkeypatch, capsys):
    calls = []
    monkeypatch.delenv("NOTESCTL_STORE_PATH", raising=False)
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    monkeypatch.delenv(read_broker.MODE_ENV, raising=False)
    monkeypatch.setattr(
        cli,
        "run_command",
        lambda _args: (_ for _ in ()).throw(
            NotesStoreAccessError("Notes database is not readable from this process")
        ),
    )
    monkeypatch.setattr(
        read_broker,
        "execute",
        lambda argv, capabilities=None: calls.append(argv) or 0,
    )

    assert cli.main(["stats", "--json"]) == 0
    assert calls == [["stats", "--json"]]
    assert capsys.readouterr().out == ""


def test_cli_hosts_a_read_with_a_file_side_effect(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.delenv("NOTESCTL_STORE_PATH", raising=False)
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    monkeypatch.delenv(read_broker.MODE_ENV, raising=False)
    def fake_execute(argv, capabilities=None):
        from notesctl.output_capabilities import finalize_output_receipts

        calls.append((argv, list(capabilities.output_metadata)))
        finalize_output_receipts(capabilities.output_receipts, success=True)
        capabilities.close()
        return 0

    monkeypatch.setattr(read_broker, "execute", fake_execute)
    monkeypatch.setattr(read_broker, "routing_available", lambda: True)

    argv = [
        "attachments",
        "--note-id",
        "1",
        "--export-dir",
        str(tmp_path / "out"),
        "--json",
    ]
    assert cli.main(argv) == 0
    hosted_argv, metadata = calls[0]
    assert hosted_argv != argv
    assert hosted_argv[4].startswith("notesctl-output-capability:")
    assert str(tmp_path) not in json.dumps(metadata)
    assert (tmp_path / "out").is_dir()
    assert capsys.readouterr().out == ""


def test_cli_capabilities_uses_current_caller_validation(monkeypatch, capsys):
    stale = private_mod.unavailable_capabilities(
        "protocol_incompatible",
        error="protocol mismatch: helper v19, expected v21",
    )
    monkeypatch.delenv("NOTESCTL_STORE_PATH", raising=False)
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    monkeypatch.delenv(read_broker.MODE_ENV, raising=False)
    monkeypatch.setattr(read_broker, "routing_available", lambda: True)
    monkeypatch.setattr(
        read_broker,
        "hosted_private_capabilities",
        lambda: stale,
    )
    monkeypatch.setattr(
        read_broker,
        "execute",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("capabilities reached stale embedded CLI")
        ),
    )

    assert cli.main(["capabilities", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["available"] is False
    assert result["reason"] == "protocol_incompatible"
    assert "expected v21" in result["error"]


def test_forced_broker_mode_reports_broker_failures(monkeypatch, capsys):
    monkeypatch.setenv(read_broker.MODE_ENV, "force")
    monkeypatch.delenv("NOTESCTL_STORE_PATH", raising=False)
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    monkeypatch.setattr(
        read_broker,
        "execute",
        lambda _argv, capabilities=None: (_ for _ in ()).throw(
            read_broker.ReadBrokerError("not running")
        ),
    )

    assert cli.main(["stats", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "read_broker_unavailable"


def _fake_kickstart(calls, *, returncode=0, stderr=""):
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, returncode, stdout="", stderr=stderr)

    return run


def test_restart_host_kickstarts_agent_and_reports_fresh_permissions(monkeypatch):
    calls = []
    monkeypatch.setattr(read_broker.subprocess, "run", _fake_kickstart(calls))
    monkeypatch.setattr(read_broker.os, "getuid", lambda: 501)
    monkeypatch.setattr(
        read_broker,
        "permission_status",
        lambda: {
            "fullDiskAccess": "authorized",
            "automation": "authorized",
            "speechRecognition": "denied",
        },
    )

    result = read_broker.restart_host()

    assert result == {
        "status": "ok",
        "restarted": True,
        "fullDiskAccess": "authorized",
        "automation": "authorized",
        "speechRecognition": "denied",
    }
    argv, kwargs = calls[0]
    assert argv == [
        "/bin/launchctl",
        "kickstart",
        "-k",
        f"gui/501/{read_broker.LAUNCH_AGENT_LABEL}",
    ]
    assert kwargs["timeout"] > 0
    assert kwargs["check"] is False


def test_restart_host_waits_for_the_new_host_socket(monkeypatch):
    monkeypatch.setattr(read_broker.subprocess, "run", _fake_kickstart([]))
    monkeypatch.setattr(read_broker.time, "sleep", lambda _seconds: None)
    attempts = []

    def flaky_permission_status():
        attempts.append(1)
        if len(attempts) < 3:
            raise read_broker.ReadBrokerError("could not reach Capability Host")
        return {"fullDiskAccess": "authorized"}

    monkeypatch.setattr(read_broker, "permission_status", flaky_permission_status)

    result = read_broker.restart_host()

    assert result["status"] == "ok"
    assert result["restarted"] is True
    assert result["fullDiskAccess"] == "authorized"
    assert result["automation"] is None
    assert len(attempts) == 3


def test_restart_host_reports_when_the_host_never_answers(monkeypatch):
    monkeypatch.setattr(read_broker.subprocess, "run", _fake_kickstart([]))
    monkeypatch.setattr(
        read_broker,
        "permission_status",
        lambda: (_ for _ in ()).throw(read_broker.ReadBrokerError("socket missing")),
    )

    result = read_broker.restart_host(wait_seconds=0)

    assert result["status"] == "error"
    assert result["restarted"] is True
    assert "did not answer after restart" in result["error"]
    assert "socket missing" in result["error"]


def test_restart_host_reports_launchctl_failure_without_raising(monkeypatch):
    monkeypatch.setattr(
        read_broker.subprocess,
        "run",
        _fake_kickstart([], returncode=113, stderr="Could not find service"),
    )
    monkeypatch.setattr(
        read_broker,
        "permission_status",
        lambda: (_ for _ in ()).throw(AssertionError("must not poll after failure")),
    )

    result = read_broker.restart_host()

    assert result == {
        "status": "error",
        "restarted": False,
        "error": "launchctl kickstart failed: Could not find service",
    }


def test_restart_host_reports_launchctl_timeout_without_raising(monkeypatch):
    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(read_broker.subprocess, "run", timed_out)

    result = read_broker.restart_host()

    assert result["status"] == "error"
    assert result["restarted"] is False
    assert result["error"].startswith("launchctl kickstart failed:")


def test_restart_host_refuses_to_run_inside_the_capability_host(monkeypatch):
    monkeypatch.setenv(read_broker.CAPABILITY_ACTIVE_ENV, "1")
    monkeypatch.setattr(
        read_broker.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("launchctl must not run inside the host")
        ),
    )

    result = read_broker.restart_host()

    assert result["status"] == "error"
    assert result["restarted"] is False
    assert "inside the Capability Host" in result["error"]

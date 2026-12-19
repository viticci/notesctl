from __future__ import annotations

import json
import array
import os
import socket
import zipfile
from pathlib import Path
import pytest

from notesctl import read_broker
from notesctl.host_capabilities import CAPABILITY_ENV, CapabilityBundle


@pytest.fixture(autouse=True)
def _stub_sealed_bundle_verification(monkeypatch):
    monkeypatch.setattr(read_broker, "_verify_sealed_bundle", lambda _path: None)


def _payload(bundle: CapabilityBundle) -> dict:
    return {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": "ping",
        "capabilities": bundle.metadata,
    }


def _archived_runtime(tmp_path: Path, source: str) -> read_broker.HostedRuntime:
    app = tmp_path / "NotesCTL Test.app"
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


def test_rights_round_trip_binds_opaque_id_and_closes_cleanly(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"capability")
    original = os.open(source, os.O_RDONLY)
    bundle = CapabilityBundle()
    capability_id = bundle.add(original, kind="file", access="read")
    os.close(original)
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        read_broker._send_request_frame(right, _payload(bundle), bundle)
        request, received = read_broker._recv_request_frame(left)
        assert request["capabilities"] == bundle.metadata
        assert set(received.descriptors) == {capability_id}
        assert os.read(received.descriptors[capability_id], 10) == b"capability"
        received_fd = received.descriptors[capability_id]
        received.close()
        with pytest.raises(OSError):
            os.fstat(received_fd)
    finally:
        bundle.close()
        left.close()
        right.close()


def test_zero_descriptor_request_remains_supported():
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    bundle = CapabilityBundle()
    try:
        read_broker._send_request_frame(right, _payload(bundle), bundle)
        request, received = read_broker._recv_request_frame(left)
        assert request["capabilities"] == []
        assert received.fds == ()
        received.close()
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("bad_control", ["truncated", "unknown", "empty"])
def test_rejected_control_data_closes_every_received_descriptor(bad_control):
    descriptor = os.open(os.devnull, os.O_RDONLY)

    class Connection:
        def recvmsg(self, *args):
            rights = (socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [descriptor]).tobytes())
            ancillary = [(0, 0, b"")] if bad_control == "unknown" else []
            return (b"" if bad_control == "empty" else b"\x00"), ancillary + [rights], socket.MSG_CTRUNC if bad_control == "truncated" else 0, None

    try:
        with pytest.raises(read_broker.ReadBrokerError):
            read_broker._recv_request_frame(Connection())
        with pytest.raises(OSError):
            os.fstat(descriptor)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def test_malformed_capability_is_closed_once(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"x")
    descriptor = os.open(source, os.O_RDONLY)
    info = os.fstat(descriptor)
    body = json.dumps({"capabilities": [{"id": "a" * 32, "kind": [], "access": "read", "device": info.st_dev, "inode": info.st_ino}]}).encode()
    closes = []
    close = os.close

    def record_close(fd):
        closes.append(fd)
        return close(fd)

    class Connection:
        def recvmsg(self, *args):
            return len(body).to_bytes(4, "big"), [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [descriptor]).tobytes())], 0, None

        def recv(self, size):
            return body

    monkeypatch.setattr(os, "close", record_close)
    with pytest.raises(read_broker.ReadBrokerError):
        read_broker._recv_request_frame(Connection())
    assert closes.count(descriptor) == 1


def test_partial_sendmsg_sends_remainder_without_repeating_rights():
    class PartialConnection:
        def __init__(self):
            self.first = b""
            self.remainder = b""
            self.ancillary = None

        def sendmsg(self, buffers, ancillary):
            framed = b"".join(buffers)
            self.first = framed[:2]
            self.ancillary = ancillary
            return 2

        def sendall(self, payload):
            self.remainder = payload

    connection = PartialConnection()
    bundle = CapabilityBundle()
    read_broker._send_request_frame(connection, _payload(bundle), bundle)
    framed = connection.first + connection.remainder
    size = int.from_bytes(framed[:4], "big")
    assert (
        json.loads(framed[4 : 4 + size])["protocolVersion"]
        == read_broker.PROTOCOL_VERSION
    )
    assert connection.ancillary == []


@pytest.mark.parametrize("mutation", ["missing", "extra", "duplicate", "kind", "identity", "access"])
def test_received_capability_metadata_must_match_rights(tmp_path, mutation):
    source = tmp_path / "source"
    source.write_bytes(b"x")
    original = os.open(source, os.O_RDONLY)
    bundle = CapabilityBundle()
    bundle.add(original, kind="file", access="read")
    os.close(original)
    metadata = [dict(bundle.metadata[0])]
    sent_fds = list(bundle.fds)
    if mutation == "missing":
        sent_fds = []
    elif mutation == "extra":
        sent_fds.append(os.dup(sent_fds[0]))
    elif mutation == "duplicate":
        metadata.append(dict(metadata[0]))
        sent_fds.append(os.dup(sent_fds[0]))
    elif mutation == "kind":
        metadata[0]["kind"] = "directory"
    elif mutation == "identity":
        metadata[0]["inode"] += 1
    elif mutation == "access":
        metadata[0]["access"] = "write"

    from notesctl.host_capabilities import CapabilityError, validate_received

    duplicates = [fd for fd in sent_fds if fd not in bundle.fds]
    try:
        with pytest.raises(CapabilityError):
            validate_received(metadata, sent_fds)
        for fd in sent_fds:
            with pytest.raises(OSError):
                os.fstat(fd)
    finally:
        # validate_received owns all sent_fds, including duplicates.
        for fd in duplicates:
            try:
                os.close(fd)
            except OSError:
                pass
        for capability_id, fd in list(bundle.descriptors.items()):
            if fd in sent_fds:
                bundle.descriptors.pop(capability_id)
        bundle.close()


def test_run_cli_inherits_only_bundle_fds_and_maps_opaque_ids(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"child-readable")
    original = os.open(source, os.O_RDONLY)
    bundle = CapabilityBundle()
    capability_id = bundle.add(original, kind="file", access="read")
    os.close(original)
    hosted_runtime = _archived_runtime(
        tmp_path,
        """import json, os, sys
mapping = json.loads(os.environ['NOTESCTL_HOST_CAPABILITIES'])
fd = mapping[next(iter(mapping))]
print(json.dumps({'mapping': mapping, 'data': os.read(fd, 100).decode()}))
""",
    )
    try:
        code, stdout, stderr = read_broker._run_cli(
            [],
            hosted_runtime=hosted_runtime,
            broker_socket=tmp_path / "broker.sock",
            stdin=b"",
            timeout=5,
            capabilities=bundle,
        )
    finally:
        os.close(hosted_runtime.archive_fd)
        bundle.close()
    assert code == 0
    assert stderr == b""
    result = json.loads(stdout)
    assert result["data"] == "child-readable"
    assert set(result["mapping"]) == {capability_id}
    empty_runtime = read_broker.HostedRuntime(
        archive_fd=99,
        expected_cdhash="0" * 40,
        runtime=tmp_path / "Empty.app/Contents/Resources/CapabilityRuntime",
        app=tmp_path / "Empty.app",
    )
    assert CAPABILITY_ENV not in read_broker._service_environment(
        tmp_path / "broker.sock", empty_runtime
    )


def test_directory_capability_rejects_regular_file(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"x")
    fd = os.open(source, os.O_RDONLY)
    try:
        with pytest.raises(ValueError, match="wrong type"):
            CapabilityBundle().add(fd, kind="directory", access="read")
    finally:
        os.close(fd)


def test_fifo_capability_is_rejected(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(ValueError, match="wrong type"):
            CapabilityBundle().add(fd, kind="file", access="read")
    finally:
        os.close(fd)

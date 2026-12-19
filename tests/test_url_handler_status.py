import json
import plistlib

from notesctl import capability_host, resilient_links, url_handler


def _app(path, *, bundle_identifier: str, executable_name: str):
    contents = path / "Contents"
    executable = contents / "MacOS" / executable_name
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": bundle_identifier})
    )
    return executable


def test_split_markers_keep_legacy_host_and_new_link_service_distinct(
    tmp_path, monkeypatch
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    host = tmp_path / "Applications/NotesCTL Capability Host.app"
    link_service = tmp_path / "Applications/NotesCTL Link Service.app"
    (bin_dir / ".notesctl-url-handler-app").write_text(
        f"{host}\n", encoding="utf-8"
    )
    (bin_dir / ".notesctl-link-service-app").write_text(
        f"{link_service}\n", encoding="utf-8"
    )
    monkeypatch.setenv("NOTESCTL_BIN_DIR", str(bin_dir))
    monkeypatch.setenv("NOTESCTL_URL_HANDLER_APP", str(link_service))

    assert url_handler.capability_host_app_path() == host
    assert url_handler.app_path() == link_service


def test_old_url_handler_override_remains_a_host_only_migration_read(
    tmp_path, monkeypatch
):
    old_host = tmp_path / "NotesCTL URL Handler.app"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NOTESCTL_URL_HANDLER_APP", str(old_host))
    monkeypatch.delenv("NOTESCTL_CAPABILITY_HOST_APP", raising=False)
    monkeypatch.delenv("NOTESCTL_LINK_SERVICE_APP", raising=False)
    monkeypatch.delenv("NOTESCTL_BIN_DIR", raising=False)

    assert url_handler.capability_host_app_path() == old_host
    assert url_handler.app_path() == (
        tmp_path / "Applications/NotesCTL Link Service.app"
    )


def test_canonical_split_overrides_win_over_legacy_aliases(tmp_path, monkeypatch):
    host = tmp_path / "host.app"
    link_service = tmp_path / "link.app"
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_APP", str(host))
    monkeypatch.setenv("NOTESCTL_LINK_SERVICE_APP", str(link_service))
    monkeypatch.setenv("NOTESCTL_URL_HANDLER_APP", str(tmp_path / "legacy.app"))

    assert url_handler.capability_host_app_path() == host
    assert url_handler.app_path() == link_service


def test_capability_host_status_reports_only_the_permission_target(
    tmp_path, monkeypatch
):
    host = tmp_path / "NotesCTL Capability Host.app"
    executable = _app(
        host,
        bundle_identifier=url_handler.CAPABILITY_HOST_BUNDLE_ID,
        executable_name=capability_host.EXECUTABLE_NAME,
    )
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST_APP", str(host))

    result = url_handler.capability_host_status()

    assert result["role"] == "capability-host"
    assert result["appPath"] == str(host)
    assert result["bundleIdentifier"] == url_handler.CAPABILITY_HOST_BUNDLE_ID
    assert result["executable"] == str(executable)
    assert result["identityReady"] is True
    assert result["permissionTarget"] is True
    assert "schemes" not in result
    assert "resolverExecutable" not in result


def test_resilient_link_host_status_is_a_permission_free_readiness_ping(monkeypatch):
    calls = []

    def broker_status(**kwargs):
        calls.append(kwargs)
        return {
            "available": True,
            "ready": True,
            "protocolVersion": resilient_links.read_broker.PROTOCOL_VERSION,
            "expectedProtocolVersion": resilient_links.read_broker.PROTOCOL_VERSION,
            "socket": {"secure": True},
            "launchAgent": {"loaded": True},
            "permissions": {"fullDiskAccess": "authorized"},
            "error": None,
        }

    monkeypatch.setattr(resilient_links.read_broker, "status", broker_status)

    result = resilient_links.capability_host_status()

    assert calls == [{"timeout": 5, "full": False}]
    assert result["ready"] is True
    assert "permissions" not in result


def test_link_runtime_rejects_a_resolver_identity_mismatch(tmp_path):
    app = tmp_path / "NotesCTL Link Service.app"
    executable = _app(
        app,
        bundle_identifier=url_handler.LINK_SERVICE_BUNDLE_ID,
        executable_name=url_handler.LINK_SERVICE_EXECUTABLE_NAME,
    )
    runtime = app / "Contents/Resources" / url_handler.LINK_RUNTIME_FILENAME
    runtime.parent.mkdir()
    runtime.write_text(
        """{
          "version": 2,
          "role": "unprivileged-link-service",
          "archiveSection": "__TEXT,__nctl_pyz",
          "bundleIdentifier": "net.macstories.notesctl.link-service",
          "resolverExecutable": "/another/install/NotesCTL Link Service",
          "unprivileged": true
        }""",
        encoding="utf-8",
    )

    result = url_handler._link_runtime_status(app, executable)

    assert result["ready"] is False
    assert result["resolverExecutable"] != str(executable)


def test_link_runtime_resolves_its_resolver_relative_to_the_app_folder(tmp_path):
    app = tmp_path / "Applications/NotesCTL Link Service.app"
    executable = _app(
        app,
        bundle_identifier=url_handler.LINK_SERVICE_BUNDLE_ID,
        executable_name=url_handler.LINK_SERVICE_EXECUTABLE_NAME,
    )
    runtime = app / "Contents/Resources" / url_handler.LINK_RUNTIME_FILENAME
    runtime.parent.mkdir()
    payload = {
        "version": url_handler.LINK_RUNTIME_VERSION,
        "role": "unprivileged-link-service",
        "archiveSection": "__TEXT,__nctl_pyz",
        "bundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
        "resolverExecutable": "NotesCTL Link Service.app/Contents/MacOS/NotesCTL Link Service",
        "unprivileged": True,
    }
    runtime.write_text(json.dumps(payload), encoding="utf-8")
    assert url_handler._link_runtime_status(app, executable)["ready"] is True

    # An absolute or escaping path is never trusted, even when it names the app.
    for value in (str(executable), "../Applications/NotesCTL Link Service.app/Contents/MacOS/NotesCTL Link Service"):
        runtime.write_text(json.dumps({**payload, "resolverExecutable": value}), encoding="utf-8")
        assert url_handler._link_runtime_status(app, executable)["ready"] is False

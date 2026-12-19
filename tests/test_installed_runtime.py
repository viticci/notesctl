import json
import os

from notesctl import installed_runtime


def test_installed_runtime_applies_only_absolute_allowlisted_paths(tmp_path, monkeypatch):
    manifest = tmp_path / installed_runtime.RUNTIME_PATHS_FILENAME
    explicit = tmp_path / "explicit-config.json"
    pinned = tmp_path / "pinned-config.json"
    capability_host = tmp_path / "NotesCTL Capability Host.app"
    link_service = tmp_path / "NotesCTL Link Service.app"
    manifest.write_text(
        json.dumps(
            {
                "version": installed_runtime.RUNTIME_PATHS_VERSION,
                "paths": {
                    "NOTESCTL_RESILIENT_LINKS_CONFIG": str(pinned),
                    "NOTESCTL_CAPABILITY_HOST_APP": str(capability_host),
                    "NOTESCTL_LINK_SERVICE_APP": str(link_service),
                    "NOTESCTL_URL_HANDLER_APP": str(link_service),
                    "NOTESCTL_RESOLVER_LAUNCH_AGENT": "relative/agent.plist",
                    "PATH": "/hostile/bin",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_RESILIENT_LINKS_CONFIG", str(explicit))
    original_path = os.environ.get("PATH")

    configured = installed_runtime.configure_installed_runtime(tmp_path)

    assert configured == {
        "NOTESCTL_RESILIENT_LINKS_CONFIG": str(explicit),
        "NOTESCTL_CAPABILITY_HOST_APP": str(capability_host),
        "NOTESCTL_LINK_SERVICE_APP": str(link_service),
        "NOTESCTL_URL_HANDLER_APP": str(link_service),
    }
    assert os.environ["NOTESCTL_RESILIENT_LINKS_CONFIG"] == str(explicit)
    assert os.environ["NOTESCTL_CAPABILITY_HOST_APP"] == str(capability_host)
    assert os.environ["NOTESCTL_LINK_SERVICE_APP"] == str(link_service)
    assert os.environ["NOTESCTL_URL_HANDLER_APP"] == str(link_service)
    assert "NOTESCTL_RESOLVER_LAUNCH_AGENT" not in os.environ
    assert os.environ.get("PATH") == original_path

    # configure_installed_runtime intentionally writes directly to os.environ;
    # remove its additions so this unit test cannot leak paths into later tests.
    for key in configured:
        os.environ.pop(key, None)


def test_installed_runtime_ignores_malformed_or_recursive_manifest(tmp_path):
    manifest = tmp_path / installed_runtime.RUNTIME_PATHS_FILENAME
    manifest.write_text("[" * 1100 + "0" + "]" * 1100, encoding="utf-8")

    assert installed_runtime.configure_installed_runtime(tmp_path) == {}

    manifest.write_bytes(b"x" * (installed_runtime.RUNTIME_PATHS_LIMIT + 1))
    assert installed_runtime.configure_installed_runtime(tmp_path) == {}


def test_installed_runtime_reads_legacy_v1_paths_for_migration(tmp_path, monkeypatch):
    manifest = tmp_path / installed_runtime.RUNTIME_PATHS_FILENAME
    old_host = tmp_path / "NotesCTL URL Handler.app"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "paths": {"NOTESCTL_URL_HANDLER_APP": str(old_host)},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("NOTESCTL_URL_HANDLER_APP", raising=False)

    configured = installed_runtime.configure_installed_runtime(tmp_path)

    assert configured == {"NOTESCTL_URL_HANDLER_APP": str(old_host)}
    os.environ.pop("NOTESCTL_URL_HANDLER_APP", None)

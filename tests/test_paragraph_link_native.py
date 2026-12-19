from __future__ import annotations

import os
import threading

import pytest

from notesctl import launch_agents, link_setup, paragraph_link_native, paragraph_links
from notesctl import private as private_mod
from notesctl import read_broker, resilient_links, tailnet
from notesctl.private import PrivateResult


NOTE_ID = "11111111-1111-4111-8111-111111111111"
PARAGRAPH_ID = "22222222-2222-4222-8222-222222222222"
ANCHOR_ID = "33333333-3333-4333-8333-333333333333"


def direct_effect_guard() -> None:
    pass


def anchor() -> dict:
    return {
        "id": ANCHOR_ID,
        "noteIdentifier": NOTE_ID,
        "noteTitle": "Test",
        "paragraphId": PARAGRAPH_ID,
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
    }


def heal_request() -> dict:
    return {
        "schemaVersion": paragraph_link_native.SCHEMA_VERSION,
        "action": "heal",
        "anchor": anchor(),
        "settleSeconds": 0.0,
    }


def create_request() -> dict:
    return {
        "schemaVersion": paragraph_link_native.SCHEMA_VERSION,
        "action": "create",
        "noteRef": "42",
        "folder": None,
        "selector": {"kind": "match", "text": "Target paragraph"},
        "occurrence": None,
        "label": None,
        "linkType": "resilient",
        "existingAnchors": [],
    }


class FakeNotesStore:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get_note(self, note_ref):
        assert note_ref == "42"
        return {"identifier": NOTE_ID, "title": "Test"}


def fake_private(payload, timeout=30):
    assert timeout == 30
    if payload["action"] == "list_paragraphs":
        return PrivateResult(
            "ok",
            {
                "status": "ok",
                "paragraphs": [
                    {
                        "index": 0,
                        "text": "Title",
                        "style": 0,
                        "paragraphId": "44444444-4444-4444-8444-444444444444",
                    },
                    {
                        "index": 1,
                        "text": "Target paragraph",
                        "style": 3,
                        "paragraphId": PARAGRAPH_ID,
                    },
                ],
            },
        )
    raise AssertionError(f"unexpected private action: {payload['action']}")


def _disable_every_non_native_surface(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("host attempted executable, network, or service orchestration")

    monkeypatch.setattr(resilient_links, "status", forbidden)
    monkeypatch.setattr(resilient_links, "enable", forbidden)
    monkeypatch.setattr(link_setup, "launch", forbidden)
    monkeypatch.setattr(tailnet, "tailscale_status", forbidden)
    monkeypatch.setattr(launch_agents, "bootstrap", forbidden)
    monkeypatch.setattr(paragraph_links.subprocess, "run", forbidden)


def test_native_heal_never_reads_registry_or_runs_services(
    tmp_path, monkeypatch
):
    hostile_registry = tmp_path / "paragraph-links.json"
    hostile_registry.write_text("hostile registry", encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", str(hostile_registry))
    _disable_every_non_native_surface(monkeypatch)
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(private_mod, "private_call_result", fake_private)

    result = paragraph_link_native.execute_request(
        heal_request(),
        before_protected_effect=direct_effect_guard,
    )

    assert result["result"]["status"] == "resolved"
    assert hostile_registry.read_text(encoding="utf-8") == "hostile registry"


def test_native_create_never_opens_setup_app_tailscale_or_launchagent(
    tmp_path, monkeypatch
):
    executed = tmp_path / "executed"
    fake_setup = tmp_path / "Fake Setup.app/Contents/MacOS/NotesCTL Resilient Links"
    fake_setup.parent.mkdir(parents=True)
    fake_setup.write_text(
        f"#!/bin/sh\nprintf executed > {executed}\n",
        encoding="utf-8",
    )
    fake_setup.chmod(0o755)
    fake_tailscale = tmp_path / "tailscale"
    fake_tailscale.write_text(
        f"#!/bin/sh\nprintf tailscale > {executed}\n",
        encoding="utf-8",
    )
    fake_tailscale.chmod(0o755)
    active_marker = tmp_path / "resolver-active"
    launch_agent = tmp_path / "resolver.plist"
    launch_agent.write_text("hostile LaunchAgent", encoding="utf-8")
    monkeypatch.setenv("NOTESCTL_LINK_SETUP_PATH", str(fake_setup))
    monkeypatch.setenv("NOTESCTL_TAILSCALE_PATH", str(fake_tailscale))
    monkeypatch.setenv("NOTESCTL_RESOLVER_ACTIVE_MARKER", str(active_marker))
    monkeypatch.setenv("NOTESCTL_RESOLVER_LAUNCH_AGENT", str(launch_agent))
    _disable_every_non_native_surface(monkeypatch)
    monkeypatch.setattr(paragraph_link_native, "NotesStore", FakeNotesStore)
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(private_mod, "private_call_result", fake_private)

    result = paragraph_link_native.execute_request(
        create_request(),
        before_protected_effect=direct_effect_guard,
    )

    assert result["result"]["status"] == "created"
    assert result["record"]["noteIdentifier"] == NOTE_ID
    assert not executed.exists()
    assert not active_marker.exists()
    assert launch_agent.read_text(encoding="utf-8") == "hostile LaunchAgent"


def test_native_request_rejects_forgeable_preflight_marker_before_notes_access(
    monkeypatch
):
    calls = []
    monkeypatch.setattr(paragraph_link_native, "NotesStore", lambda: calls.append(1))
    request = {**create_request(), "preflightComplete": True}

    envelope = paragraph_link_native.execute_envelope(
        request,
        before_protected_effect=direct_effect_guard,
    )

    assert envelope["ok"] is False
    assert "schema" in envelope["error"]["payload"]["message"]
    assert calls == []


def test_raw_broker_paragraph_argv_cannot_launch_hosted_cli(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(
        read_broker,
        "_run_cli",
        lambda *_args, **_kwargs: launched.append(1),
    )
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": "run",
        "argv": ["paragraph-link", "create", "42", "Target paragraph"],
        "stdinBase64": "",
        "queueBudgetSeconds": 5,
        "capabilities": [],
        "outputCapabilities": [],
    }

    with pytest.raises(read_broker.ReadBrokerError) as error:
        read_broker._handle_request(
            request,
            broker_socket=tmp_path / "unused.sock",
        )

    assert error.value.code == "broker_command_denied"
    assert launched == []


def test_narrow_broker_operation_returns_explicit_native_envelope(
    tmp_path, monkeypatch
):
    for key in (
        read_broker.CAPABILITY_ACTIVE_ENV,
        read_broker.RUNTIME_ENV,
        read_broker.HOST_CDHASH_ENV,
        read_broker.CAPABILITY_HOST_APP_ENV,
        *read_broker.SEALED_RUNTIME_PATHS,
    ):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    hosted_runtime = read_broker.HostedRuntime(
        archive_fd=198,
        expected_cdhash="a" * 40,
        runtime=tmp_path,
        app=tmp_path / "NotesCTL Test.app",
    )
    verified = []
    monkeypatch.setattr(
        read_broker,
        "_verify_sealed_bundle",
        lambda runtime: verified.append(runtime),
    )
    monkeypatch.setattr(
        paragraph_link_native,
        "execute_envelope",
        lambda request, *, before_protected_effect: {
            "schemaVersion": 1,
            "ok": True,
            "result": {
                "echo": request,
                "guarded": before_protected_effect is not None,
            },
        },
    )
    monkeypatch.setattr(read_broker, "_SERVICE_STOPPING", threading.Event())
    monkeypatch.setattr(read_broker, "_COMMAND_LOCK", threading.Lock())
    request = {
        "protocolVersion": read_broker.PROTOCOL_VERSION,
        "operation": read_broker.PARAGRAPH_LINK_NATIVE_OPERATION,
        "paragraphLinkRequest": heal_request(),
        "queueBudgetSeconds": 5,
        "privateContract": read_broker._private_contract_request(),
        "capabilities": [],
        "outputCapabilities": [],
    }

    response = read_broker._handle_request(
        request,
        broker_socket=tmp_path / "unused.sock",
        hosted_runtime=hosted_runtime,
    )

    assert response["paragraphLinkResult"]["result"] == {
        "echo": heal_request(),
        "guarded": True,
    }
    assert verified == [hosted_runtime]


def test_heal_reuses_a_candidates_existing_unique_paragraph_id(monkeypatch):
    # The anchor's own ID is gone; its text now matches a paragraph whose ID
    # another link uses. Heal must adopt that ID, not overwrite it.
    other_link_id = "55555555-5555-4555-8555-555555555555"
    calls = []

    def private_call(payload, timeout=30):
        calls.append(payload["action"])
        if payload["action"] == "list_paragraphs":
            return PrivateResult(
                "ok",
                {
                    "paragraphs": [
                        {"index": 0, "text": "Title", "style": 0, "paragraphId": None},
                        {
                            "index": 1,
                            "text": "Target paragraph",
                            "style": 3,
                            "paragraphId": other_link_id,
                        },
                    ]
                },
            )
        raise AssertionError(f"unexpected private action: {payload['action']}")

    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(private_mod, "private_call_result", private_call)

    result = paragraph_link_native.execute_request(
        heal_request(),
        before_protected_effect=direct_effect_guard,
    )

    assert "set_paragraph_uuid" not in calls
    assert result["result"]["status"] == "healed"
    assert result["record"]["paragraphId"] == other_link_id

import argparse
import json
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from notesctl import cli
from notesctl import paragraph_link_native
from notesctl import paragraph_links as links
from notesctl import private as private_mod
from notesctl import resilient_links
from notesctl import url_handler


NOTE_ID = "11111111-1111-4111-8111-111111111111"
SHARED_ID = "22222222-2222-4222-8222-222222222222"
UNIQUE_ID = "33333333-3333-4333-8333-333333333333"
ANCHOR_ID = "44444444-4444-4444-8444-444444444444"


def paragraph(index, text, paragraph_id=None, style=3):
    item = {"index": index, "text": text, "style": style}
    if paragraph_id:
        item["paragraphId"] = paragraph_id
    return item


class FakePrivate:
    def __init__(self, paragraphs):
        self.paragraphs = [dict(item) for item in paragraphs]
        self.calls = []

    def __call__(self, payload, timeout=30):
        self.calls.append(dict(payload))
        if payload["action"] == "list_paragraphs":
            return private_mod.PrivateResult(
                "ok", {"status": "ok", "identifier": NOTE_ID, "paragraphs": self.paragraphs}
            )
        if payload["action"] == "set_paragraph_uuid":
            target = next(
                (item for item in self.paragraphs if item["index"] == payload["paragraphIndex"]),
                None,
            )
            assert target is not None
            assert target["text"] == payload["expectedText"]
            previous = target.get("paragraphId")
            target["paragraphId"] = payload["paragraphId"]
            return private_mod.PrivateResult(
                "updated",
                {
                    "status": "updated",
                    "identifier": NOTE_ID,
                    "paragraphId": payload["paragraphId"],
                    "previousParagraphId": previous,
                    "paragraphIndex": target["index"],
                    "text": target["text"],
                    "style": target["style"],
                },
            )
        raise AssertionError(payload)


class FakeNotesStore:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get_note(self, _note_ref):
        return {"identifier": NOTE_ID, "title": "Test"}


class NativeLinks:
    """Create and heal through the shipped native transaction, as the CLI does."""

    def __init__(self, tmp_path, monkeypatch, fake):
        self.store = links.AnchorStore(tmp_path / "paragraph-links.json")
        monkeypatch.setattr(paragraph_link_native, "NotesStore", FakeNotesStore)
        monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
        monkeypatch.setattr(private_mod, "private_call_result", fake)

    def create(self, *, match=None, contains=None, occurrence=None, label=None):
        kind = "match" if match is not None else "contains"
        transaction = paragraph_link_native.execute_request(
            {
                "schemaVersion": paragraph_link_native.SCHEMA_VERSION,
                "action": "create",
                "noteRef": "42",
                "folder": None,
                "selector": {"kind": kind, "text": match if kind == "match" else contains},
                "occurrence": occurrence,
                "label": label,
                "linkType": "resilient",
                "existingAnchors": self.store.list(),
            }
        )
        if transaction["result"]["status"] == "created":
            self.store.save(transaction["record"])
        return transaction["result"]

    def heal(self, anchor_ref, **options):
        return links.heal_anchor(
            self.store, anchor_ref, paragraph_link_native.execute_request, **options
        )


def test_stable_url_round_trip_is_strict():
    url = links.stable_url(ANCHOR_ID)

    assert url == f"notesctl://paragraph/{ANCHOR_ID}"
    assert links.parse_anchor_ref(url) == ANCHOR_ID
    assert links.parse_anchor_ref(ANCHOR_ID.lower()) == ANCHOR_ID

    for invalid in (
        "notesctl://other/44444444-4444-4444-8444-444444444444",
        "notesctl://paragraph/44444444-4444-4444-8444-444444444444?x=1",
        "notesctl://paragraph/44444444-4444-4444-8444-444444444444/extra",
        "https://paragraph/44444444-4444-4444-8444-444444444444",
        "not-a-uuid",
    ):
        with pytest.raises(links.ParagraphLinkError):
            links.parse_anchor_ref(invalid)


def test_registry_is_atomic_private_and_preserves_records(tmp_path):
    store = links.AnchorStore(tmp_path / "nested" / "paragraph-links.json")
    record = {
        "id": ANCHOR_ID,
        "noteIdentifier": NOTE_ID,
        "paragraphId": UNIQUE_ID,
        "paragraphIndex": 1,
        "text": "Target",
    }

    store.save(record)

    assert store.get(ANCHOR_ID)["text"] == "Target"
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert not list(store.path.parent.glob(".paragraph-links.*.tmp"))
    assert store.delete(ANCHOR_ID)["id"] == ANCHOR_ID
    assert store.list() == []


def test_registry_rejects_invalid_or_oversized_payload(tmp_path):
    path = tmp_path / "paragraph-links.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(links.ParagraphLinkError, match="version"):
        links.AnchorStore(path).list()

    path.write_bytes(b"x" * (links.MAX_REGISTRY_BYTES + 1))
    with pytest.raises(links.ParagraphLinkError, match="safety limit"):
        links.AnchorStore(path).list()


def test_registry_rejects_deep_json_and_non_object_records(tmp_path):
    path = tmp_path / "paragraph-links.json"
    path.write_text(
        '{"version":1,"anchors":' + "[" * 10_000 + "]" * 10_000 + "}",
        encoding="utf-8",
    )
    with pytest.raises(links.ParagraphLinkError, match="nesting limit"):
        links.AnchorStore(path).list()

    path.write_text(
        json.dumps({"version": 1, "anchors": {ANCHOR_ID: 1}}),
        encoding="utf-8",
    )
    with pytest.raises(links.ParagraphLinkError, match="must be an object"):
        links.AnchorStore(path).list()


def test_cli_corrupt_registry_uses_the_json_error_contract(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "paragraph-links.json"
    path.write_text(
        json.dumps({"version": 1, "anchors": {ANCHOR_ID: 1}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", str(path))

    assert cli.main(["paragraph-link", "list", "--json"]) == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert "must be an object" in payload["message"]
    assert captured.err == ""


def test_create_mints_unique_uuid_when_body_style_uuid_is_shared(tmp_path, monkeypatch):
    fake = FakePrivate(
        [
            paragraph(0, "Title", UNIQUE_ID, style=0),
            paragraph(1, "Target body line", SHARED_ID),
            paragraph(2, "Another body line", SHARED_ID),
        ]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    result = service.create(match="Target body line", label="Target")

    assert result["status"] == "created"
    assert result["paragraphId"] not in {SHARED_ID, UNIQUE_ID}
    assert result["stableUrl"].startswith("notesctl://paragraph/")
    assert result["directUrl"] == links.direct_url(NOTE_ID, result["paragraphId"])
    set_calls = [call for call in fake.calls if call["action"] == "set_paragraph_uuid"]
    assert len(set_calls) == 1


def test_create_is_idempotent_for_same_paragraph(tmp_path, monkeypatch):
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    first = service.create(match="Target")
    second = service.create(match="Target")

    assert second["status"] == "existing"
    assert second["anchorId"] == first["anchorId"]
    assert second["paragraphId"] == first["paragraphId"]


def test_create_selects_requested_duplicate_occurrence(tmp_path, monkeypatch):
    fake = FakePrivate(
        [
            paragraph(0, "Title", UNIQUE_ID, style=0),
            paragraph(1, "Repeated", SHARED_ID),
            paragraph(2, "Divider", SHARED_ID),
            paragraph(3, "Repeated", SHARED_ID),
        ]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    result = service.create(match="Repeated", occurrence=2)

    assert result["paragraphIndex"] == 3


def test_create_selects_unique_paragraph_fragment_and_stores_full_text(tmp_path, monkeypatch):
    fake = FakePrivate(
        [
            paragraph(0, "Title", UNIQUE_ID, style=0),
            paragraph(1, "A much longer target paragraph for people", SHARED_ID),
            paragraph(2, "Something else", SHARED_ID),
        ]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    result = service.create(contains="longer target")

    assert result["paragraphIndex"] == 1
    assert result["text"] == "A much longer target paragraph for people"
    assert result["matchMethod"] == "text_fragment"


def test_create_fragment_fails_closed_when_multiple_paragraphs_match(tmp_path, monkeypatch):
    fake = FakePrivate(
        [
            paragraph(0, "Title", UNIQUE_ID, style=0),
            paragraph(1, "Repeated fragment one", SHARED_ID),
            paragraph(2, "Repeated fragment two", SHARED_ID),
        ]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    with pytest.raises(links.ParagraphLinkError, match="matched 2 paragraphs"):
        service.create(contains="Repeated fragment")

    selected = service.create(contains="Repeated fragment", occurrence=2)
    assert selected["paragraphIndex"] == 2


def test_create_missing_fragment_returns_human_correction(tmp_path, monkeypatch):
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    with pytest.raises(
        links.ParagraphLinkError,
        match="No paragraph contains 'Missing'.*different unique snippet",
    ):
        service.create(contains="Missing")


@pytest.mark.parametrize("context_repeats", [1, 64])
def test_heal_repairs_one_character_edit_using_text_and_context(tmp_path, monkeypatch, context_repeats):
    fake = FakePrivate(
        [
            paragraph(0, "Title", UNIQUE_ID, style=0),
            paragraph(1, "Before " * context_repeats, SHARED_ID),
            paragraph(2, "Target body line", SHARED_ID),
            paragraph(3, "After " * context_repeats, SHARED_ID),
        ]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)
    created = service.create(match="Target body line")
    old_id = created["paragraphId"]

    fake.paragraphs[2]["text"] = "Target body line!"
    fake.paragraphs[2]["paragraphId"] = SHARED_ID
    healed = service.heal(created["anchorId"])

    assert healed["status"] == "healed"
    assert healed["healed"] is True
    assert healed["matchMethod"] == "fuzzy_context"
    assert healed["previousParagraphId"] == old_id
    assert healed["paragraphId"] not in {old_id, SHARED_ID}
    assert healed["text"] == "Target body line!"
    assert healed["revision"] == 2


def test_heal_can_wait_for_notes_to_flush_before_reading(tmp_path, monkeypatch):
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )
    slept = []
    service = NativeLinks(tmp_path, monkeypatch, fake)
    monkeypatch.setattr(paragraph_link_native.time, "sleep", slept.append)
    created = service.create(match="Target")

    result = service.heal(created["anchorId"], settle_seconds=1.25)

    assert result["healed"] is False
    assert slept == [1.25]
    assert result["noteUrl"] == f"applenotes://showNote?identifier={NOTE_ID}"
    with pytest.raises(links.ParagraphLinkError, match="settle_seconds"):
        service.heal(created["anchorId"], settle_seconds=11)


def test_resolve_by_live_uuid_updates_text_without_reassigning(tmp_path, monkeypatch):
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Heading", SHARED_ID, style=1)]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)
    created = service.create(match="Heading")
    call_count = len(fake.calls)

    fake.paragraphs[1]["text"] = "Renamed Heading"
    resolved = service.heal(created["anchorId"])

    assert resolved["status"] == "resolved"
    assert resolved["healed"] is False
    assert resolved["matchMethod"] == "paragraph_id"
    assert resolved["text"] == "Renamed Heading"
    assert not [
        call for call in fake.calls[call_count:] if call["action"] == "set_paragraph_uuid"
    ]


@pytest.mark.parametrize("target", ["Repeated target", "Repeated target " * 200])
def test_heal_fails_closed_when_duplicate_candidates_are_ambiguous(tmp_path, monkeypatch, target):
    store = links.AnchorStore(tmp_path / "paragraph-links.json")
    store.save(
        {
            "id": ANCHOR_ID,
            "noteIdentifier": NOTE_ID,
            "noteTitle": "Test",
            "paragraphId": UNIQUE_ID,
            "paragraphIndex": 2,
            "style": 3,
            "text": target,
            "normalizedText": links.normalize_text(target),
            "previousNormalizedText": "",
            "nextNormalizedText": "",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
            "revision": 1,
        }
    )
    fake = FakePrivate(
        [
            paragraph(0, target, SHARED_ID),
            paragraph(1, "Middle", SHARED_ID),
            paragraph(2, target, SHARED_ID),
        ]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)

    with pytest.raises(links.ParagraphLinkError, match="ambiguous"):
        service.heal(ANCHOR_ID)

    assert not [call for call in fake.calls if call["action"] == "set_paragraph_uuid"]


def test_open_heals_then_refreshes_note_before_fresh_direct_url(tmp_path, monkeypatch):
    opened = []
    slept = []
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)
    monkeypatch.setattr(links, "open_url", opened.append)
    monkeypatch.setattr(links.time, "sleep", slept.append)
    created = service.create(match="Target")

    fake.paragraphs[1]["text"] = "Target!"
    fake.paragraphs[1]["paragraphId"] = ANCHOR_ID
    result = links.open_healed(service.heal(created["stableUrl"]))

    assert result["status"] == "opened"
    assert result["launched"] is True
    assert opened == [
        f"applenotes://showNote?identifier={NOTE_ID}",
        result["directUrl"],
    ]
    assert slept == [links.HEALED_OPEN_SETTLE_SECONDS]
    assert result["paragraphId"] in result["directUrl"]


def test_open_resolved_anchor_skips_refresh_delay(tmp_path, monkeypatch):
    opened = []
    slept = []
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )
    service = NativeLinks(tmp_path, monkeypatch, fake)
    monkeypatch.setattr(links, "open_url", opened.append)
    monkeypatch.setattr(links.time, "sleep", slept.append)
    created = service.create(match="Target")

    result = links.open_healed(service.heal(created["anchorId"]))

    assert result["healed"] is False
    assert opened == [result["directUrl"]]
    assert slept == []


def test_cli_create_routes_note_resolution_helper_and_registry(
    tmp_path, monkeypatch, capsys
):
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )

    class FakeNotesStore:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get_note(self, note_ref):
            assert note_ref == "42"
            return {"identifier": NOTE_ID, "title": "Test"}

    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", str(tmp_path / "links.json"))
    monkeypatch.setattr(paragraph_link_native, "NotesStore", FakeNotesStore)
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(private_mod, "private_call_result", fake)

    rc = cli.main(
        [
            "--private",
            "paragraph-link",
            "create",
            "42",
            "--match",
            "Target",
            "--json",
        ]
    )

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "created"
    assert payload["linkType"] == "apple"
    assert payload["selectedUrl"].startswith("applenotes://showNote?")
    assert payload["anchorId"] is None


def test_cli_resilient_create_uses_configured_https_delivery(tmp_path, monkeypatch, capsys):
    fake = FakePrivate(
        [paragraph(0, "Title", UNIQUE_ID, style=0), paragraph(1, "Target", SHARED_ID)]
    )

    class FakeNotesStore:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def get_note(self, _note_ref): return {"identifier": NOTE_ID, "title": "Test"}

    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", str(tmp_path / "links.json"))
    monkeypatch.setattr(paragraph_link_native, "NotesStore", FakeNotesStore)
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(private_mod, "private_call_result", fake)
    monkeypatch.setattr(resilient_links, "status", lambda **_kwargs: {"available": True})
    monkeypatch.setattr(
        resilient_links,
        "resilient_url",
        lambda anchor: f"https://mac.example/paragraph/{anchor}",
    )

    rc = cli.main([
        "--private", "paragraph-link", "create", "42", "--match", "Target",
        "--link-type", "resilient", "--json",
    ])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["linkType"] == "resilient"
    assert payload["selectedUrl"].startswith("https://mac.example/paragraph/")
    assert payload["localUrl"].startswith("notesctl://paragraph/")
    assert payload["appleUrl"].startswith("applenotes://showNote?")


def test_cli_simplified_create_accepts_title_fragment_and_resilient_shortcut(
    tmp_path, monkeypatch, capsys
):
    fake = FakePrivate(
        [
            paragraph(0, "Siri AI and the Trickle-Up", UNIQUE_ID, style=0),
            paragraph(
                1,
                "If you, like me, are a heavy Claude or ChatGPT user but are curious",
                SHARED_ID,
            ),
        ]
    )
    private_checks = []

    class FakeNotesStore:
        def __enter__(self): return self
        def __exit__(self, *_args): return False

        def get_note(self, note_ref):
            if note_ref == "Siri AI and the Trickle-Up":
                raise cli.NotesStoreError(f"No active note found: {note_ref}")
            assert note_ref == 42
            return {"identifier": NOTE_ID, "title": "Siri AI and the Trickle-Up"}

        def find_notes_by_exact_title(self, title, *, folder=None):
            assert title == "Siri AI and the Trickle-Up"
            assert folder is None
            return [{"id": 42, "folder": "Articles"}]

    monkeypatch.setenv("NOTESCTL_PARAGRAPH_LINK_STORE", str(tmp_path / "links.json"))
    monkeypatch.setattr(paragraph_link_native, "NotesStore", FakeNotesStore)
    monkeypatch.setattr(private_mod, "require_private", private_checks.append)
    monkeypatch.setattr(private_mod, "private_call_result", fake)
    monkeypatch.setattr(resilient_links, "status", lambda **_kwargs: {"available": True})
    monkeypatch.setattr(
        resilient_links,
        "resilient_url",
        lambda anchor: f"https://mac.example/paragraph/{anchor}",
    )

    rc = cli.main(
        [
            "paragraph-link",
            "create",
            "Siri AI and the Trickle-Up",
            "If you, like me, are a heavy Claude or ChatGPT user",
            "--resilient",
            "--json",
        ]
    )

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["linkType"] == "resilient"
    assert payload["text"].endswith("but are curious")
    assert payload["matchMethod"] == "text_fragment"
    assert private_checks == [True]


def test_cli_title_resolution_error_explains_required_title_or_identifier():
    class FakeNotesStore:
        def get_note(self, note_ref):
            raise cli.NotesStoreError(f"No active note found: {note_ref}")

        def find_notes_by_exact_title(self, _title, *, folder=None):
            assert folder is None
            return []

    with pytest.raises(
        cli.NotesStoreError,
        match="Pass the complete title, or use a numeric note ID/UUID",
    ):
        paragraph_link_native._resolve_note(
            FakeNotesStore(),
            "Missing Note",
            folder=None,
            before_protected_effect=lambda: None,
        )


def test_cli_title_resolution_fails_closed_on_duplicate_titles():
    class FakeNotesStore:
        def get_note(self, note_ref):
            raise cli.NotesStoreError(f"No active note found: {note_ref}")

        def find_notes_by_exact_title(self, _title, *, folder=None):
            assert folder is None
            return [
                {"id": 41, "folder": "Articles"},
                {"id": 42, "folder": "Archive"},
            ]

    with pytest.raises(
        cli.NotesStoreError,
        match=r"Multiple active notes.*41 \(Articles\).*42 \(Archive\).*--folder",
    ):
        paragraph_link_native._resolve_note(
            FakeNotesStore(),
            "Duplicate title",
            folder=None,
            before_protected_effect=lambda: None,
        )


def test_cli_requires_one_clear_paragraph_selector():
    empty = argparse.Namespace(paragraph=None, contains=None, match=None)
    duplicated = argparse.Namespace(paragraph="Snippet", contains="Other", match=None)

    with pytest.raises(ValueError, match="provide exactly one paragraph selector"):
        cli._paragraph_create_selector(empty)
    with pytest.raises(ValueError, match="provide exactly one paragraph selector"):
        cli._paragraph_create_selector(duplicated)


def test_url_handler_status_validates_bundle_scheme_resources_and_registration(
    tmp_path, monkeypatch
):
    app = tmp_path / "NotesCTL Link Service.app"
    contents = app / "Contents"
    resources = contents / "Resources"
    executable = contents / "MacOS" / "NotesCTL Link Service"
    executable.parent.mkdir(parents=True)
    resources.mkdir()
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    (resources / url_handler.LINK_RUNTIME_FILENAME).write_text(
        json.dumps(
            {
                "version": url_handler.LINK_RUNTIME_VERSION,
                "role": "unprivileged-link-service",
                "archiveSection": "__TEXT,__nctl_pyz",
                "bundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
                "resolverExecutable": "NotesCTL Link Service.app/Contents/MacOS/NotesCTL Link Service",
                "unprivileged": True,
            }
        ),
        encoding="utf-8",
    )
    (contents / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": url_handler.LINK_SERVICE_BUNDLE_ID,
                "CFBundleURLTypes": [{"CFBundleURLSchemes": ["notesctl"]}],
            }
        )
    )
    monkeypatch.setenv("NOTESCTL_LINK_SERVICE_APP", str(app))
    monkeypatch.setattr(
        url_handler.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, f"{app}\n", ""),
    )

    result = url_handler.status()

    assert result["status"] == "ok"
    assert result["available"] is True
    assert result["registered"] is True
    assert result["schemes"] == ["notesctl"]
    assert result["appPath"] == str(app)
    assert result["bundleIdentifier"] == "net.macstories.notesctl.link-service"
    assert result["resolverExecutable"] == str(executable)
    assert result["resolverExecutableReady"] is True
    assert result["urlOwnership"]["declared"] is True
    assert result["urlOwnership"]["registered"] is True
    assert result["urlOwnership"]["ready"] is True
    assert result["unprivileged"] is True
    assert result["runtime"]["ready"] is True
    assert "launchAgent" not in result

    def status_when(handler) -> dict:
        monkeypatch.setattr(url_handler, "scheme_handler", handler)
        return url_handler.status()

    def no_answer(_scheme: str) -> None:
        raise subprocess.TimeoutExpired("osascript", 5)

    # The app is in place, but macOS has forgotten it, or opens the links with something else.
    forgotten = status_when(lambda _scheme: None)
    assert (forgotten["status"], forgotten["registered"]) == ("error", False)
    assert "no app" in forgotten["registrationError"]
    other = status_when(lambda _scheme: Path("/Applications/Other.app"))
    assert (other["status"], other["registered"]) == ("error", False)
    assert "/Applications/Other.app" in other["registrationError"]
    # A question macOS did not answer is not a broken link service.
    unknown = status_when(no_answer)
    assert (unknown["status"], unknown["registered"]) == ("ok", None)
    assert unknown["registrationError"]


@pytest.mark.skipif(sys.platform != "darwin", reason="asks Launch Services")
def test_the_handler_question_tells_a_known_scheme_from_an_unknown_one():
    assert url_handler.scheme_handler("https").suffix == ".app"
    assert url_handler.scheme_handler("notesctl-no-such-scheme") is None


def test_private_helper_and_handler_sources_expose_only_bounded_anchor_actions():
    root = Path(__file__).parents[1]
    helper = (root / "notesctl-private.m").read_text(encoding="utf-8")
    handler = (root / "notesctl-url-handler.swift").read_text(encoding="utf-8")

    assert (
        f"NOTESCTL_PRIVATE_PROTOCOL_VERSION {private_mod.PRIVATE_PROTOCOL_VERSION}" in helper
    )
    assert "privateAllowedActions(void)" in helper
    assert '@"supportedActions": supportedActions' in helper
    assert 'isEqualToString:@"list_paragraphs"' in helper
    assert 'isEqualToString:@"set_paragraph_uuid"' in helper
    assert '@"list_paragraphs",' in helper
    assert '@"set_paragraph_uuid",' in helper
    assert "expectedText" in helper and "paragraph_changed" in helper
    assert "enumerateAttributesInRange:range" in helper
    assert "addEntriesFromDictionary:attributes" in helper
    assert "spawnArchivedPython(" in handler
    assert "runReadBroker(arguments:" in handler
    assert '"--run-read-broker", "--socket", socketPath' in handler
    assert 'resourceText("notesctl-read-broker-path")' not in handler
    assert 'getsectiondata(header64, "__TEXT", "__nctl_pyz"' in handler
    assert '#if LINK_SERVICE' in handler
    assert 'arguments: ["url", anchor]' in handler
    assert 'resourceText("notesctl-read-broker-socket-path")' in handler
    assert 'arguments: ["url", anchor]' in handler
    assert "ProcessInfo.processInfo.environment" in handler
    assert 'STDIN_FILENO, "/dev/null", O_RDONLY' in handler
    assert 'STDOUT_FILENO, "/dev/null", O_WRONLY' in handler
    assert 'STDERR_FILENO, "/dev/null", O_WRONLY' in handler
    assert "maxLogBytes" in handler
    assert "DispatchSource.makeSignalSource" in handler
    assert "kill(-pid, SIGTERM)" in handler
    assert "kill(-pid, SIGINT)" in handler
    assert "process.terminate()" not in handler
    assert "Pipe()" not in handler
    assert "shell" not in handler.casefold()


def test_link_service_handles_every_url_in_a_batch_before_quitting():
    # -terminate: exits at once. Quitting inside handle(_:) after a bad first
    # URL dropped every later URL delivered in the same callback.
    handler = (Path(__file__).parents[1] / "notesctl-url-handler.swift").read_text(
        encoding="utf-8"
    )
    open_urls = handler[handler.index("func application(_ application: NSApplication, open urls: [URL])") :]
    open_urls = open_urls[: open_urls.index("private func handle(_ url: URL)")]
    assert open_urls.index("handle(url)") < open_urls.index(
        "if pending == 0 { NSApp.terminate(nil) }"
    )
    handle = handler[handler.index("private func handle(_ url: URL)") :]
    handle = handle[: handle.index("pending += 1")]
    assert "NSApp.terminate" not in handle

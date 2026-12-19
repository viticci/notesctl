"""Read coverage, exact originals, and independently guarded batch outcomes."""

import base64
import hashlib
import json
import os
import sqlite3
from uuid import UUID

import pytest

from notesctl import bridge, cli, private
from notesctl.store import NotesStore
from tests.fixtures import StoreBuilder


@pytest.fixture
def context_store(tmp_path):
    path = tmp_path / "NoteStore.sqlite"
    builder = StoreBuilder(path)
    account = builder.add_account(identifier="ACCOUNT")
    folder = builder.add_folder("Archive", account, identifier="FOLDER")
    other = builder.add_folder("Other", account)
    target = builder.add_note("Old target", folder, account, body="needle", modified=1000)
    for index in range(510):
        builder.add_note(f"Recent {index}", other, account, body="other text", modified=2000 + index)
    builder.add_note("Unavailable", folder, account, needs_fetch=1)
    payload = b"\x00original bytes\xff\x80"
    _, asset = builder.add_attachment_with_asset(
        target, "ACCOUNT", identifier="ATTACHMENT", filename="original.bin", asset_bytes=payload,
    )
    builder.commit()
    builder.close()
    return path, target, asset, payload


def test_plain_search_reaches_older_notes_and_discloses_scope(context_store):
    path, target, *_ = context_store
    with NotesStore(path) as store:
        report = store.search_report("needle")
        limited = store.search_report("needle", scan_limit=500)
        scoped = store.search_report("needle", scan_limit=2, folder="Archive")
    assert [note["id"] for note in report["notes"]] == [target]
    assert report["coverage"]["scannedNotes"] == 512
    assert report["coverage"]["scanComplete"] is True
    assert report["coverage"]["bodyUnavailableNotes"] == 1
    assert limited["notes"] == []
    assert limited["coverage"]["unexaminedNotes"] == 12
    assert limited["coverage"]["stopReason"] == "scan_limit"
    assert scoped["coverage"]["candidateNotes"] == 2
    assert scoped["notes"][0]["id"] == target


def test_search_result_limit_and_json_array_remain_explicit(context_store, monkeypatch, capsys):
    path, *_ = context_store
    class FixtureStore(NotesStore):
        def __init__(self):
            super().__init__(path)
    monkeypatch.setattr(cli, "NotesStore", FixtureStore)
    assert cli.main(["search", "Recent", "--limit", "1", "--json"]) == 0
    captured = capsys.readouterr()
    assert len(json.loads(captured.out)) == 1
    assert "result_limit" in captured.err
    assert cli.main(["search", "--query", 'title:Recent', "--limit", "1", "--report"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["coverage"]["stopReason"] == "result_limit"
    assert result["coverage"]["scannedNotes"] < result["coverage"]["candidateNotes"]
    assert result["sync"]["uploadVerified"] is False


@pytest.mark.parametrize(("values", "pending", "unknown", "state"), [
    ([(2, 1), (1, 1)], 1, 0, "pending"),
    ([(1, 1)], 0, 0, "no_pending_observed"),
    ([(None, 1), ("future-format", 1)], 0, 2, "unknown"),
])
def test_sync_status_distinguishes_zero_unknown_and_orphan_counters(context_store, values, pending, unknown, state):
    path, target, *_ = context_store
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZCLOUDSTATE INTEGER")
        connection.execute("CREATE TABLE ZICCLOUDSTATE (Z_PK INTEGER, ZCURRENTLOCALVERSION, ZLATESTVERSIONSYNCEDTOCLOUD)")
        for index, counters in enumerate(values, 1):
            connection.execute("INSERT INTO ZICCLOUDSTATE VALUES (?,?,?)", (index, *counters))
            connection.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZCLOUDSTATE=? WHERE Z_PK=?", (index, index))
        connection.execute("INSERT INTO ZICCLOUDSTATE VALUES (999,999,0)")
    os.utime(path, (1, 1))
    with NotesStore(path) as store:
        report = store.sync_status()
    assert report["pendingUpload"] == pending
    assert report["unclassifiedCloudStates"] == unknown
    assert report["state"] == state
    assert report["uploadVerified"] is report["downloadVerified"] is False


@pytest.mark.parametrize(("note_pending", "pending", "state"), [
    (False, 0, "no_pending_observed"),
    (True, 1, "pending"),
])
def test_sync_status_ignores_preview_images_notes_never_uploads(context_store, note_pending, pending, state):
    path, target, *_ = context_store
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN ZCLOUDSTATE INTEGER")
        connection.execute("CREATE TABLE ZICCLOUDSTATE (Z_PK INTEGER, ZCURRENTLOCALVERSION, ZLATESTVERSIONSYNCEDTOCLOUD)")
        connection.execute("INSERT INTO Z_PRIMARYKEY (Z_ENT, Z_NAME, Z_SUPER, Z_MAX) VALUES (6, 'ICAttachmentPreviewImage', 0, 0)")
        connection.execute("INSERT INTO ZICCLOUDSTATE VALUES (1, 1, 0)")
        connection.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK, Z_ENT, ZCLOUDSTATE) VALUES (99999, 6, 1)")
        connection.execute("INSERT INTO ZICCLOUDSTATE VALUES (2, ?, 1)", (2 if note_pending else 1,))
        connection.execute("UPDATE ZICCLOUDSYNCINGOBJECT SET ZCLOUDSTATE=2 WHERE Z_PK=?", (target,))
    os.utime(path, (1, 1))
    with NotesStore(path) as store:
        report = store.sync_status()
    assert (report["pendingUpload"], report["state"]) == (pending, state)


def test_sync_status_unsupported_schema_is_unknown(context_store):
    with NotesStore(context_store[0]) as store:
        report = store.sync_status()
    assert report["pendingUpload"] is None
    assert report["state"] == "unknown"


def test_fetch_attachment_proves_original_bytes_and_never_returns_paths(context_store):
    path, target, _, original = context_store
    with NotesStore(path) as store:
        report = store.fetch_attachment(target, "ATTACHMENT", max_bytes=len(original))
        with pytest.raises(ValueError, match="exceeds"):
            store.fetch_attachment(target, "ATTACHMENT", max_bytes=len(original) - 1)
        with pytest.raises(ValueError, match="exactly one"):
            store.fetch_attachment(target, "MISSING")
    assert base64.b64decode(report["data"], validate=True) == original
    assert report["sha256"] == hashlib.sha256(original).hexdigest()
    assert report["filename"] == "original.bin"
    assert str(path.parent) not in json.dumps(report)


def test_fetch_attachment_refuses_symlinks_and_preview_substitution(context_store, tmp_path):
    path, target, asset, original = context_store
    alternate = tmp_path / "alternate.bin"
    alternate.write_bytes(original)
    asset.unlink()
    asset.symlink_to(alternate)
    with NotesStore(path) as store:
        with pytest.raises((OSError, ValueError)):
            store.fetch_attachment(target, "ATTACHMENT")
        asset.unlink()
        with pytest.raises(ValueError, match="no unique downloaded original"):
            store.fetch_attachment(target, "ATTACHMENT")


def test_scripting_ids_bind_the_local_store_and_object_class(context_store):
    path, target, *_ = context_store
    store_id = "12345678-1234-1234-1234-123456789012"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE Z_METADATA (Z_UUID TEXT)")
        connection.execute("INSERT INTO Z_METADATA VALUES (?)", (store_id,))
    with NotesStore(path) as store:
        result = store.scripting_object("note", str(target))
        assert result["automationId"] == f"x-coredata://{store_id}/ICNote/p{target}"
        assert store.scripting_object("note", result["automationId"])["id"] == target
        with pytest.raises(ValueError, match="object kind"):
            store.scripting_object("folder", result["automationId"])
        with pytest.raises(ValueError, match="Notes store"):
            store.scripting_object("note", result["automationId"].replace(store_id, str(UUID(int=1))))


@pytest.mark.parametrize("argv", [
    ["append", "--id", "EXACT", "--text", "hello"],
    ["prepend", "--id", "EXACT", "--text", "hello"],
    ["delete", "EXACT"],
    ["--private", "move", "EXACT", "--folder", "FOLDER"],
    ["--private", "edit", "00000000-0000-0000-0000-000000000001", "--old", "one", "--new", "two"],
    ["compose", "--mode", "append", "--id", "00000000-0000-0000-0000-000000000001", "--blocks", '[{"type":"body","text":"hello"}]'],
])
def test_existing_note_cli_requires_a_reviewed_revision(argv, monkeypatch, capsys):
    monkeypatch.setattr(private, "private_call_result", lambda *a, **kw: pytest.fail("unexpected write"))
    assert cli.main(["--json", *argv]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "revision_required"


@pytest.mark.parametrize("flags", [["--dry-run"], ["--if-revision", "automation-v1:review"]])
def test_public_delete_forwards_review_and_conflict_details(flags, monkeypatch, capsys):
    def call(identifier, timeout, **options):
        assert identifier == "EXACT"
        assert options["dry_run"] == (flags == ["--dry-run"])
        raise bridge.BridgeError("changed", code="revision_conflict", response={"status": "error", "code": "revision_conflict", "message": "changed"})
    monkeypatch.setattr(bridge, "delete_note", call)
    assert cli.main(["delete", "EXACT", *flags, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "revision_conflict"


def test_public_reviewed_transport_failure_is_indeterminate_only_at_apply(monkeypatch):
    def lost_reply(*args):
        raise bridge.BridgeError("helper reply lost")
    monkeypatch.setattr(bridge, "_bridge_call", lost_reply)
    with pytest.raises(bridge.BridgeError) as applied:
        bridge.delete_note("EXACT", if_revision="reviewed")
    assert applied.value.response["indeterminate"] is True
    with pytest.raises(bridge.BridgeError) as planned:
        bridge.delete_note("EXACT", dry_run=True)
    assert "indeterminate" not in planned.value.response


def test_selection_keeps_automation_context_when_native_mapping_is_unavailable(monkeypatch, capsys):
    from notesctl.store import NotesStoreError

    monkeypatch.setattr(bridge, "ui_command", lambda action: {"status": "ok", "notesAppRunning": True, "notes": [{"automationId": "EXACT", "title": "Visible note"}]})
    def unavailable():
        raise NotesStoreError("unavailable")
    monkeypatch.setattr(cli, "NotesStore", unavailable)
    assert cli.main(["selection", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["notes"][0]["automationId"] == "EXACT"
    assert result["notes"][0]["identifier"] is None
    assert result["notes"][0]["id"] is None
    assert result["notes"][0]["nativeIdentityResolved"] is False


def test_context_does_not_open_the_store_when_notes_is_closed(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "ui_command", lambda action: {"status": "ok", "notesAppRunning": False})
    monkeypatch.setattr(cli, "NotesStore", lambda: pytest.fail("store opened"))
    assert cli.main(["default-location", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["notesAppRunning"] is False


def _batch_items(count=3, *, reviewed=True):
    return [{"identifier": str(UUID(int=index)), **({"ifRevision": f"revision-{index}", "ifFolderIdentifier": "FOLDER"} if reviewed else {})} for index in range(1, count + 1)]


@pytest.mark.parametrize("error", [private.PrivateTimeoutError(30), private.PrivateError("crashed", code="invalid_helper_response")])
def test_batch_stops_after_uncertain_write_without_retry(error, monkeypatch, capsys):
    calls = []
    def call(payload, timeout):
        calls.append(payload)
        if len(calls) == 2:
            raise error
        return private.PrivateResult("deleted", {"persisted": True, "locationVerified": True, "attachmentsPreserved": True})
    monkeypatch.setattr(private, "require_private", lambda enabled: None)
    monkeypatch.setattr(private, "private_call_result", call)
    assert cli.main(["--private", "batch", "delete", "--items", json.dumps(_batch_items()), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert [item["status"] for item in report["results"]] == ["deleted", "error", "skipped"]
    assert report["results"][1]["indeterminate"] is True
    assert len(calls) == 2
    assert all(payload["preserveAttachments"] for payload in calls)
    assert report["atomic"] is False


def test_batch_plan_returns_reusable_items_and_per_item_rejections(monkeypatch, capsys):
    calls = []
    def call(payload, timeout):
        calls.append(payload)
        if len(calls) == 2:
            raise private.PrivateError("not active", code="unsupported_note")
        return private.PrivateResult("planned", {"revisionBefore": "reviewed", "folderIdentifier": "FOLDER"})
    monkeypatch.setattr(private, "require_private", lambda enabled: None)
    monkeypatch.setattr(private, "private_call_result", call)
    assert cli.main(["--private", "batch", "delete", "--items", json.dumps(_batch_items(reviewed=False)), "--dry-run", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert len(calls) == 3
    assert [item["status"] for item in report["results"]] == ["planned", "error", "planned"]
    assert len(report["items"]) == 2
    assert report["items"][0]["ifRevision"] == "reviewed"
    assert report["items"][0]["ifFolderIdentifier"] == "FOLDER"


@pytest.mark.parametrize("items", [_batch_items(2, reviewed=False), _batch_items(1) * 2, [*_batch_items(1), {"identifier": "not-a-uuid"}], [{**_batch_items(1)[0], "file": "/tmp/secret"}]])
def test_batch_validates_every_item_before_dispatch(items, monkeypatch, capsys):
    monkeypatch.setattr(private, "require_private", lambda *a: pytest.fail("dispatch reached"))
    assert cli.main(["--private", "batch", "delete", "--items", json.dumps(items), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"


def test_batch_never_starts_an_item_without_its_full_call_time(monkeypatch, capsys):
    clock = [1000.0]
    timeouts = []
    def call(payload, timeout):
        timeouts.append(timeout)
        clock[0] += 1.6
        return private.PrivateResult("deleted", {"persisted": True, "locationVerified": True, "attachmentsPreserved": True})
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(private, "require_private", lambda enabled: None)
    monkeypatch.setattr(private, "private_call_result", call)
    assert cli.main(["--private", "batch", "delete", "--items", json.dumps(_batch_items(7)), "--timeout", "5", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert timeouts == [5]
    assert [item["status"] for item in report["results"]] == ["deleted", *["skipped"] * 6]
    assert {item.get("code") for item in report["results"][1:]} == {"batch_deadline"}
    assert not any(item.get("indeterminate") for item in report["results"])


def test_a_batch_budget_of_30_seconds_or_less_still_starts_the_first_item(monkeypatch, capsys):
    # A real clock moves between setting the deadline and checking the first item.
    ticks = iter(range(10_000))
    monkeypatch.setattr(cli.time, "monotonic", lambda: 1000.0 + next(ticks) / 1000)
    timeouts = []
    def call(payload, timeout):
        timeouts.append(timeout)
        return private.PrivateResult("planned", {"revisionBefore": "reviewed", "folderIdentifier": "FOLDER"})
    monkeypatch.setattr(private, "require_private", lambda enabled: None)
    monkeypatch.setattr(private, "private_call_result", call)
    argv = ["--private", "batch", "delete", "--items", json.dumps(_batch_items(1, reviewed=False)), "--dry-run", "--timeout", "30", "--json"]
    assert cli.main(argv) == 0
    assert timeouts == [30]
    assert json.loads(capsys.readouterr().out)["status"] == "planned"

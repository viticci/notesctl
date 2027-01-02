"""Sync status for one note and for one guarded deep write."""

import gzip
import json
import plistlib
import sqlite3
import subprocess
import types

import pytest

from notesctl import cli, note_sync, private
from notesctl.notes_proto import TABLE_UTI
from tests.fixtures import StoreBuilder
from tests.proto_builders import build_attribute_run, build_note_store_proto, encode_table

NOTE = "0A1B2C3D-0000-4000-8000-000000000042"
EDIT = ["--private", "edit", NOTE, "--old", "one", "--new", "two", "--if-revision", "r1"]


def body(text, *, uuid=b"\x01" * 16, split=False):
    lengths = [2, len(text) - 2] if split else [len(text)]
    runs = [build_attribute_run(n, style_type=103, checklist_done=False, checklist_uuid=uuid, section_uuid=uuid) for n in lengths]
    return gzip.compress(build_note_store_proto(text, runs))


def server_record(etag, *, known=True, host="a"):
    """The shape Notes stores: CloudKit system fields at the top of a keyed archive."""
    return plistlib.dumps({
        "$archiver": "NSKeyedArchiver", "$version": 100000,
        "$objects": ["$null", etag, host],
        "$top": {"ETag": plistlib.UID(1), "KnownToServer": known, "DisplayedHostname": plistlib.UID(2)},
    }, fmt=plistlib.FMT_BINARY)


class Library:
    def __init__(self, path, capsys):
        self.path, self.capsys = path, capsys
        builder = StoreBuilder(path)
        self.account = builder.add_account(identifier="ACCOUNT")
        self.folder = builder.add_folder("Notes", self.account, identifier="FOLDER")
        self.trash = builder.add_folder("Recently Deleted", self.account, folder_type=1, identifier="TRASH")
        self.note = builder.add_note("Secret title", self.folder, self.account, body=body("one line"), identifier=NOTE)
        self.table = builder.add_attachment(self.note, uti=TABLE_UTI, identifier="TABLE")
        self.media = builder.add_media()
        for column in ("ZCLOUDSTATE INTEGER", "ZSERVERRECORDDATA BLOB", "ZISSHAREDIRTY INTEGER",
                       "ZACCOUNTTYPE INTEGER", "ZMERGEABLEDATA1 BLOB"):
            builder.conn.execute(f"ALTER TABLE ZICCLOUDSYNCINGOBJECT ADD COLUMN {column}")
        builder.conn.execute(
            "CREATE TABLE ZICCLOUDSTATE (Z_PK INTEGER PRIMARY KEY, ZCURRENTLOCALVERSION, ZLATESTVERSIONSYNCEDTOCLOUD, ZINCLOUD)"
        )
        builder.close()
        self.set(self.account, ZACCOUNTTYPE=1)
        self.set(self.note, ZCLOUDSTATE=1, ZSERVERRECORDDATA=server_record("etag-one"))
        self.sql("INSERT INTO ZICCLOUDSTATE VALUES (1, 4, 4, 1)")
        self.writes = lambda: self.edit("two line")
        self.result = {"status": "updated", "pushState": "queued", "pushScheduled": True}

    def sql(self, query, *params):
        with sqlite3.connect(self.path) as connection:
            connection.execute(query, params)
        connection.close()

    def set(self, pk, **columns):
        self.sql(f"UPDATE ZICCLOUDSYNCINGOBJECT SET {', '.join(f'{c}=?' for c in columns)} WHERE Z_PK=?", *columns.values(), pk)

    def counters(self, local, uploaded, in_cloud=1):
        self.sql("UPDATE ZICCLOUDSTATE SET ZCURRENTLOCALVERSION=?, ZLATESTVERSIONSYNCEDTOCLOUD=?, ZINCLOUD=? WHERE Z_PK=1",
                 local, uploaded, in_cloud)

    def content(self, blob):
        self.sql("UPDATE ZICNOTEDATA SET ZDATA=?", blob)

    def edit(self, text):
        self.content(body(text))
        self.counters(6, 4)

    def upload(self, etag="etag-two"):
        self.counters(6, 6)
        self.set(self.note, ZSERVERRECORDDATA=server_record(etag))

    def helper(self, payload, timeout=30):
        if not payload.get("dryRun"):
            self.writes()
        return private.PrivateResult(self.result["status"], dict(self.result))

    def run(self, *argv, code=0):
        assert cli.main([*argv, "--json"]) == code
        return json.loads(self.capsys.readouterr().out)

    def receipt(self, argv=EDIT):
        return self.run(*argv)["syncReceipt"]

    def status(self, *argv):
        return self.run("sync-status", *argv)

    def outcome(self, *argv):
        report = self.status(*argv)
        return report["state"], report["reason"]


@pytest.fixture
def library(tmp_path, monkeypatch, capsys):
    library = Library(tmp_path / "NoteStore.sqlite", capsys)
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(library.path))
    monkeypatch.delenv("NOTESCTL_PRIVATE_STORE", raising=False)
    monkeypatch.setattr(private, "require_private", lambda enabled: None)
    monkeypatch.setattr(private, "private_call_result", library.helper)
    return library


@pytest.fixture
def clock(monkeypatch):
    """A clock that moves only when the wait sleeps, and runs ``during`` on each sleep."""
    clock = types.SimpleNamespace(now=0.0, sleeps=0, during=lambda: None)

    def sleep(seconds):
        clock.now += seconds
        clock.sleeps += 1
        clock.during()

    monkeypatch.setattr(note_sync, "time", types.SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


def test_a_receipt_goes_from_pending_to_upload_observed(library):
    receipt = library.receipt()
    pending = library.status("--receipt", receipt)
    assert (pending["state"], pending["reason"]) == ("pending", "awaiting_upload")
    assert (pending["identifier"], pending["localVersion"], pending["uploadedVersion"], pending["targetVersion"]) == (NOTE, 6, 4, 6)

    library.upload()
    done = library.status("--receipt", receipt)
    assert (done["state"], done["reason"]) == ("upload_observed", "server_revision_changed")
    assert done["contentMatches"] is True
    assert done["serverRevisionDigest"].startswith("sha256:")
    assert done["serverRevisionDigest"] != done["serverRevisionBeforeDigest"]
    shown = json.dumps(done) + receipt
    assert not any(secret in shown for secret in ("etag-", "two line", "Secret title"))


def test_one_note_reports_its_own_state(library):
    assert library.outcome("--note", NOTE) == ("upload_observed", "no_pending_changes")
    assert library.outcome("--note", str(library.note)) == ("upload_observed", "no_pending_changes")
    # A note downloaded from another device has both counters at zero.
    library.counters(0, 0)
    assert library.outcome("--note", NOTE) == ("upload_observed", "no_pending_changes")
    library.counters(5, 4)
    assert library.outcome("--note", NOTE) == ("pending", "awaiting_upload")
    assert library.run("sync-status", "--note", "missing", code=1)["code"] == "notes_store_error"


def test_a_note_outside_icloud_is_saved_locally(library, clock):
    library.set(library.account, ZACCOUNTTYPE=3)
    library.set(library.note, ZSERVERRECORDDATA=None)
    receipt = library.receipt()
    for target in (("--note", NOTE), ("--receipt", receipt)):
        report = library.status(*target, "--wait", "10")
        assert (report["state"], report["reason"], report["timedOut"]) == ("saved_locally", "local_account", False)
    assert clock.sleeps == 0


def test_a_first_upload_counts_as_a_changed_revision(library):
    library.set(library.note, ZSERVERRECORDDATA=None)
    library.counters(4, 0, 0)
    receipt = library.receipt()
    library.upload()
    report = library.status("--receipt", receipt)
    assert (report["state"], report["serverRevisionBeforeDigest"]) == ("upload_observed", None)


def test_bookkeeping_after_the_write_is_not_a_conflict(library):
    receipt = library.receipt()
    # Notes mints new paragraph UUIDs, splits a run, bumps the counter, and pins.
    library.content(body("two line", uuid=b"\x02" * 16, split=True))
    library.set(library.note, ZISPINNED=1, ZMODIFICATIONDATE1=5.0, ZSERVERRECORDDATA=server_record("etag-two"))
    library.counters(7, 6)
    assert library.outcome("--receipt", receipt) == ("upload_observed", "server_revision_changed")
    assert library.outcome("--note", NOTE) == ("pending", "awaiting_upload")


@pytest.mark.parametrize("uploaded", [False, True])
def test_a_later_edit_makes_the_receipt_unknown(library, clock, uploaded):
    receipt = library.receipt()
    if uploaded:
        library.upload()
    library.content(body("someone else"))
    report = library.status("--receipt", receipt, "--wait", "10")
    assert (report["state"], report["reason"], report["contentMatches"]) == ("unknown", "content_changed", False)
    assert clock.sleeps == 0


def test_a_later_table_edit_or_move_is_a_conflict(library):
    table_body = gzip.compress(build_note_store_proto("￼", [build_attribute_run(1, attachment_id="TABLE", attachment_uti=TABLE_UTI)]))
    library.set(library.table, ZMERGEABLEDATA1=encode_table([["a", "b"]]))
    library.writes = lambda: (library.content(table_body), library.counters(6, 4))
    receipt = library.receipt()
    library.upload()
    assert library.outcome("--receipt", receipt)[0] == "upload_observed"
    library.set(library.table, ZMERGEABLEDATA1=encode_table([["a", "c"]]))
    assert library.outcome("--receipt", receipt) == ("unknown", "content_changed")
    library.set(library.table, ZMERGEABLEDATA1=encode_table([["a", "b"]]))
    library.set(library.note, ZFOLDER=library.trash)
    assert library.outcome("--receipt", receipt) == ("unknown", "content_changed")


def test_matching_counters_alone_are_not_an_upload(library):
    receipt = library.receipt()
    library.counters(6, 6)
    # The same ETag in a rewritten archive is the same revision.
    library.set(library.note, ZSERVERRECORDDATA=server_record("etag-one", host="b"))
    assert library.outcome("--receipt", receipt) == ("unknown", "server_revision_unchanged")
    library.set(library.note, ZSERVERRECORDDATA=server_record("etag-two", known=False))
    assert library.outcome("--receipt", receipt) == ("unknown", "not_known_to_server")
    library.set(library.note, ZSERVERRECORDDATA=server_record("etag-two"))
    library.counters(6, 6, 0)
    assert library.outcome("--receipt", receipt) == ("unknown", "not_known_to_server")
    library.counters(6, 6)
    library.set(library.note, ZSERVERRECORDDATA=b"bplist00 damaged")
    assert library.outcome("--receipt", receipt) == ("unknown", "unreadable_server_record")


def test_an_attachment_still_waiting_keeps_the_note_pending(library):
    receipt = library.receipt()
    library.upload()
    library.sql("INSERT INTO ZICCLOUDSTATE VALUES (2, 1, 0, 0)")
    library.set(library.table, ZCLOUDSTATE=2)
    report = library.status("--receipt", receipt)
    assert (report["state"], report["reason"], report["pendingAttachments"]) == ("pending", "awaiting_attachments", 1)
    # The same when only the file behind the attachment waits.
    library.set(library.table, ZCLOUDSTATE=None, ZMEDIA=library.media)
    library.set(library.media, ZCLOUDSTATE=2)
    assert library.outcome("--receipt", receipt) == ("pending", "awaiting_attachments")


def test_share_dirty_is_reported_beside_the_state(library):
    library.set(library.note, ZSERVERSHAREDATA=b"share", ZISSHAREDIRTY=1)
    report = library.status("--note", NOTE)
    assert (report["state"], report["shared"], report["shareDirty"]) == ("upload_observed", True, True)
    assert len(report["warnings"]) == 1
    receipt = library.receipt()
    assert library.status("--receipt", receipt)["shareDirty"] is True
    library.set(library.note, ZISSHAREDIRTY=0)
    report = library.status("--note", NOTE)
    assert (report["shareDirty"], report["warnings"]) == (False, [])


@pytest.mark.parametrize("change", [
    "ALTER TABLE ZICCLOUDSTATE DROP COLUMN ZINCLOUD",
    "ALTER TABLE ZICCLOUDSYNCINGOBJECT DROP COLUMN ZISSHAREDIRTY",
    "DROP TABLE ZICCLOUDSTATE",
])
def test_missing_schema_is_unknown_and_never_fails_a_write(library, change):
    receipt = library.receipt()
    library.sql(change)
    assert library.outcome("--note", NOTE) == ("unknown", "unsupported_schema")
    assert library.outcome("--receipt", receipt) == ("unknown", "unsupported_schema")
    library.writes = lambda: None
    assert library.run(*EDIT) == library.result


def test_incomplete_evidence_is_unknown(library):
    receipt = library.receipt()
    library.counters(3, 3)
    assert library.outcome("--receipt", receipt) == ("unknown", "version_went_back")
    library.counters(None, 3)
    assert library.outcome("--note", NOTE) == ("unknown", "no_cloud_state")
    library.counters(6, 6)
    library.set(library.note, ZNEEDSTOBEFETCHEDFROMCLOUD=1)
    assert library.outcome("--note", NOTE) == ("unknown", "download_incomplete")
    library.set(library.note, ZNEEDSTOBEFETCHEDFROMCLOUD=0, ZISPASSWORDPROTECTED=1)
    assert library.outcome("--receipt", receipt) == ("unknown", "content_unreadable")
    library.set(library.note, ZMARKEDFORDELETION=1)
    assert library.outcome("--receipt", receipt) == ("unknown", "note_not_found")


def test_wait_returns_as_soon_as_the_upload_lands(library, clock):
    receipt = library.receipt()
    clock.during = lambda: library.upload() if clock.sleeps == 3 else None
    report = library.status("--receipt", receipt, "--wait", "20")
    assert (report["state"], report["timedOut"], report["waitedSeconds"]) == ("upload_observed", False, 1.5)


def test_offline_stays_pending_until_the_wait_ends(library, clock, monkeypatch):
    receipt = library.receipt()
    # Waiting only reads: no helper, no Notes.app.
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("sync-status started a process"))
    monkeypatch.setattr(private, "private_call_result", lambda *a, **k: pytest.fail("sync-status called the helper"))
    report = library.status("--receipt", receipt, "--wait", "7")
    assert (report["state"], report["reason"], report["timedOut"], report["waitedSeconds"]) == ("pending", "awaiting_upload", True, 7.0)
    assert library.status("--note", NOTE)["timedOut"] is False


@pytest.mark.parametrize("argv", [
    ["--private", "compose", "--mode", "append", "--id", NOTE, "--blocks", '[{"type":"body","text":"x"}]'],
    ["--private", "import-markdown", "--append-to", NOTE, "--text", "x"],
    ["--private", "move", NOTE, "--folder", "TRASH"],
    ["--private", "delete", NOTE],
])
def test_every_guarded_single_note_write_returns_a_receipt(library, argv):
    library.writes = lambda: (library.set(library.note, ZFOLDER=library.trash), library.counters(6, 4))
    receipt = library.receipt([*argv, "--if-revision", "r1"])
    library.upload()
    assert library.outcome("--receipt", receipt) == ("upload_observed", "server_revision_changed")


def test_writes_without_a_guarded_change_return_no_receipt(library):
    assert "syncReceipt" not in library.run(*EDIT[:-2], "--dry-run")
    assert "syncReceipt" not in library.run(*EDIT[:-2], "--unguarded")
    library.counters(4, 4)
    library.writes = lambda: None
    library.result = {"status": "ok", "changed": False}
    assert "syncReceipt" not in library.run(*EDIT)
    library.writes = lambda: library.edit("three")
    library.result = {"status": "deleted", "pushState": "queued", "persisted": True,
                      "locationVerified": True, "attachmentsPreserved": True}
    items = json.dumps([{"identifier": NOTE, "ifRevision": "r1", "ifFolderIdentifier": "FOLDER"}])
    assert "syncReceipt" not in library.run("--private", "batch", "delete", "--items", items)["results"][0]


def test_a_receipt_that_cannot_be_built_never_fails_the_write(library):
    library.writes = lambda: (library.content(b"\x1f\x8b damaged"), library.counters(6, 4))
    assert library.run(*EDIT) == library.result


def test_text_output_shows_the_receipt_and_the_state(library, capsys):
    assert cli.main([*EDIT, "--no-color"]) == 0
    receipt = capsys.readouterr().out.split("syncReceipt: ")[1].strip()
    library.upload()
    assert cli.main(["sync-status", "--receipt", receipt]) == 0
    out = capsys.readouterr().out
    assert "upload_observed" in out and "another device" in out


@pytest.mark.parametrize(("argv", "code"), [
    (["--wait", "5"], "invalid_request"),
    (["--note", NOTE, "--wait", "31"], "usage_error"),
    (["--note", NOTE, "--receipt", "x"], "usage_error"),
    (["--receipt", "x"], "invalid_request"),
    (["--receipt", "notesctl-sync-v1:W10"], "invalid_request"),
])
def test_bad_arguments_are_refused(library, argv, code):
    assert library.run("sync-status", *argv, code=2 if code == "usage_error" else 1)["code"] == code


def test_the_library_wide_report_is_unchanged(library):
    assert set(library.status()) == {
        "status", "state", "pendingUpload", "unclassifiedCloudStates", "recentLocalActivity",
        "secondsSinceLocalChange", "uploadVerified", "downloadVerified", "warnings",
    }

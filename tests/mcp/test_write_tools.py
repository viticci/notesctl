"""The attachment, attachment-preserving append, batch, and paging tools through a real stdio MCP client.

A fake notesctl-private (tests/mcp/fake_private_helper.py) records every
request and answers from a scenario, so these tests see exactly what reached
the native boundary and never touch Notes.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from notesctl.mcp.catalog import TOOLS_BY_NAME
from notesctl.mcp.plugin import MUTATION_TOOLS
from tests.fixtures import StoreBuilder
from tests.mcp.client import StdioMCPClient
from tests.mcp.contract import mcp_serve_argv
from tests.proto_builders import build_attribute_run, build_note_store_proto

REPO = Path(__file__).resolve().parents[2]
NOTE = "0A1B2C3D-0000-4000-8000-000000000042"
NOTES = [f"{index:08X}-1CAE-43E3-8A28-566EE44FA2AE" for index in range(1, 5)]
FOLDER = "folder-notes"


@pytest.fixture
def helper(tmp_path: Path, mcp_env: dict[str, str]):
    """Return run(scenario) -> (client, log reader); the client uses the fake helper."""

    script = tmp_path / "notesctl-private"
    script.write_text(
        f"#!{sys.executable}\nimport runpy, sys\nsys.path.insert(0, {str(REPO)!r})\n"
        "runpy.run_module('tests.mcp.fake_private_helper', run_name='__main__')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    log = tmp_path / "helper.log"
    roots = tmp_path / "allowed"
    roots.mkdir()
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({"version": 1, "mcp.attach-roots": [str(roots)]}), encoding="utf-8")
    clients: list[StdioMCPClient] = []

    def start(scenario: dict | None = None, **extra_env: str) -> StdioMCPClient:
        env = {
            **mcp_env,
            "NOTESCTL_PRIVATE_PATH": str(script),
            # A public write must never find the installed bridge and reach Notes.app.
            "NOTESCTL_BRIDGE_PATH": str(tmp_path / "no-bridge"),
            "NOTESCTL_PREFERENCES": str(prefs),
            "FAKE_PRIVATE_LOG": str(log),
            "FAKE_PRIVATE_SCENARIO": json.dumps(scenario or {}),
            **extra_env,
        }
        client = StdioMCPClient(mcp_serve_argv(), env=env, default_timeout=30.0)
        client.handshake()
        clients.append(client)
        return client

    def requests() -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    start.requests = requests
    start.roots = roots
    yield start
    for client in clients:
        client.close()


def _writes(requests: list[dict]) -> list[dict]:
    return [request for request in requests if request["action"] != "protocol_version"]


def _structured(response: dict) -> dict:
    assert "result" in response, response
    return response["result"]["structuredContent"]


def test_attach_file_uploads_bytes_and_returns_verified_identifiers(helper) -> None:
    client = helper()
    data = b"%PDF-1.4 disposable fixture\n"
    response = client.call_tool(
        "notesctl_attach_file",
        {"note_uuid": NOTE, "folder_identifier": FOLDER, "data_base64": base64.b64encode(data).decode(), "filename": "report.pdf"},
    )
    structured = _structured(response)
    assert structured["succeeded"], structured
    result = structured["result"]
    assert result["identifier"] == NOTE and result["attachmentIdentifier"] == "ATTACHMENT-1"
    assert result["sha256"] == hashlib.sha256(data).hexdigest() and result["fileSize"] == len(data)
    assert "assetPaths" not in result  # store paths stay on this Mac
    [request] = _writes(helper.requests())
    assert request["action"] == "add_attachment" and request["identifier"] == NOTE
    assert request["ifFolderIdentifier"] == FOLDER and request["filename"] == "report.pdf"
    assert not Path(request["filePath"]).exists()  # the private copy is removed after the call


def test_attach_file_reads_mac_path_only_inside_allowed_folders(helper, tmp_path: Path) -> None:
    client = helper()
    allowed = helper.roots / "photo.png"
    allowed.write_bytes(b"\x89PNG fixture")
    outside = tmp_path / "secret.txt"
    outside.write_text("not for notes")
    link = helper.roots / "link.txt"
    link.symlink_to(outside)

    ok = _structured(client.call_tool("notesctl_attach_file", {"note_uuid": NOTE, "folder_identifier": FOLDER, "mac_path": str(allowed)}))
    assert ok["succeeded"] and ok["result"]["filename"] == "photo.png"
    for path, message in ((outside, "outside the folders"), (link, "symbolic link"), ("photo.png", "absolute path")):
        response = client.call_tool("notesctl_attach_file", {"note_uuid": NOTE, "folder_identifier": FOLDER, "mac_path": str(path)})
        assert response["error"]["code"] == -32602 and message in response["error"]["message"]
    assert len(_writes(helper.requests())) == 1  # refused files never reached the helper


def test_create_with_attachment_reports_the_created_note_when_verification_fails(helper) -> None:
    client = helper({
        "add_attachment": {
            "status": "error", "code": "verification_failed", "message": "Saved attachment bytes do not match",
            "identifier": NOTE, "attachmentIdentifier": "ATTACHMENT-9", "committed": True, "indeterminate": True,
        }
    })
    response = client.call_tool(
        "notesctl_create_with_attachment",
        {"title": "-Starts with a dash", "data_base64": base64.b64encode(b"x").decode(), "filename": "a.txt"},
    )
    assert response["result"]["isError"] is True
    result = _structured(response)["result"]
    assert result["identifier"] == NOTE and result["indeterminate"] is True
    [request] = _writes(helper.requests())
    assert request["title"] == "-Starts with a dash" and "identifier" not in request


def test_preserved_append_round_trips_one_revision_token(helper) -> None:
    client = helper()
    blocks = [{"type": "body", "text": "Appended after the table and file"}]
    base = {"note_uuid": NOTE, "folder_identifier": FOLDER, "position": "append", "blocks": blocks}
    preview = _structured(client.call_tool("notesctl_preview_add_content", {**base, "preserve_attachments": True}))
    token = preview["result"]["revisionBefore"]
    assert token.startswith("attachments-v1:")
    applied = _structured(client.call_tool("notesctl_add_content", {**base, "revision_before": token}))
    assert applied["succeeded"], applied
    plan, apply = _writes(helper.requests())
    assert plan["dryRun"] is True and plan["preserveAttachments"] is True
    assert apply["preserveAttachments"] is True
    # The real helper prefixes both values with "sha256:"; the token must still split back.
    assert apply["ifRevision"] == "sha256:" + "a" * 64
    assert apply["ifAttachmentSnapshotDigest"] == "sha256:" + "b" * 64


def test_batch_receipts_separate_changed_refused_uncertain_and_unattempted(helper) -> None:
    stale, uncertain, never = NOTES[1], NOTES[2], NOTES[3]
    client = helper({
        f"move_note:{stale}:apply": {"status": "error", "code": "revision_conflict", "message": "Note changed since the move plan"},
        f"move_note:{uncertain}:apply": {"crash": True},
    })
    notes = [{"identifier": identifier, "folderIdentifier": FOLDER} for identifier in NOTES]
    preview = _structured(client.call_tool("notesctl_preview_batch", {"operation": "move", "notes": notes, "folder": "folder-projects"}))
    assert preview["succeeded"], preview
    items = preview["result"]["items"]
    assert [item["identifier"] for item in items] == [identifier.upper() for identifier in NOTES]

    applied = _structured(client.call_tool("notesctl_apply_batch", {"operation": "move", "items": items, "folder": "folder-projects"}))
    report = applied["result"]
    assert applied["succeeded"] is False and report["status"] == "partial" and report["atomic"] is False
    by_note = {row["identifier"]: row for row in report["results"]}
    assert by_note[NOTES[0]]["status"] == "updated"
    assert by_note[stale]["code"] == "revision_conflict"
    assert by_note[uncertain]["indeterminate"] is True
    assert by_note[never] == {"identifier": never, "status": "skipped", "code": "prior_item_indeterminate"}
    applied_ids = [request["identifier"] for request in _writes(helper.requests()) if not request.get("dryRun")]
    assert applied_ids == [NOTES[0], stale, uncertain]  # the last note was never attempted


def test_a_full_batch_hands_every_item_to_apply_and_reports_every_note(helper) -> None:
    """100 notes with receipts shaped like the native helper's must survive the result size limit."""

    notes = [f"{index:08X}-2C4E-4D6A-9B1F-3E5A7C9D0B2F" for index in range(100)]
    source, revision = "4B8E1C2A-7D3F-4E6B-A1C9-5F2D8E0B3A7C", "relocation-v1:" + "0" * 64
    client = helper({
        "delete_note:plan": {
            "status": "planned", "dryRun": True, "identifier": "X", "revisionBefore": revision,
            "wouldTrash": True, "folderIdentifier": source, "preserveAttachments": True,
        },
        "delete_note:apply": {
            "status": "deleted", "trashed": True, "syncDurability": "stamped", "repairedPurgeFlag": False,
            "pushScheduled": True, "pushState": "scheduled", "revisionBefore": revision, "persisted": True,
            "attachmentsPreserved": True, "folderIdentifier": "TrashFolder-CloudKit", "locationVerified": True,
            "attachmentSnapshotDigest": "1" * 64, "committed": True,
        },
    })
    targets = [{"identifier": identifier, "folderIdentifier": source} for identifier in notes]
    preview = _structured(client.call_tool("notesctl_preview_batch", {"operation": "trash", "notes": targets}))
    assert preview["succeeded"] and preview["truncated"] is False, preview["stdout"][-200:]
    items = preview["result"]["items"]
    assert [item["identifier"] for item in items] == notes

    applied = _structured(client.call_tool("notesctl_apply_batch", {"operation": "trash", "items": items}))
    assert applied["succeeded"] and applied["truncated"] is False, applied["stdout"][-200:]
    assert [row["identifier"] for row in applied["result"]["results"]] == notes
    assert all(row["status"] == "deleted" for row in applied["result"]["results"])


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"operation": "move", "notes": [{"identifier": NOTE, "folderIdentifier": FOLDER}]}, "folder is required for move"),
        ({"operation": "trash", "notes": [{"identifier": NOTE, "folderIdentifier": FOLDER}], "folder": FOLDER}, "not allowed for trash"),
        ({"operation": "trash", "notes": [{"identifier": "42", "folderIdentifier": FOLDER}]}, "exact note UUID"),
        ({"operation": "trash", "notes": [{"identifier": NOTE, "folderIdentifier": FOLDER}] * 2}, "each note may appear once"),
        ({"operation": "trash", "notes": [{"identifier": NOTE}]}, "must have exactly"),
    ],
)
def test_batch_rejects_malformed_targets_before_any_helper_call(helper, arguments: dict, message: str) -> None:
    client = helper()
    response = client.call_tool("notesctl_preview_batch", arguments)
    assert response["error"]["code"] == -32602 and message in response["error"]["message"]
    assert helper.requests() == []


def test_recent_changed_after_pages_the_whole_store_through_mcp(helper) -> None:
    client = helper()
    everything = _structured(client.call_tool("notesctl_recent", {"limit": 100}))["result"]
    seen, cursor = [], "start"
    while True:
        page = _structured(client.call_tool("notesctl_recent", {"limit": 1, "changed_after": cursor}))["result"]
        if not page:
            break
        seen.extend(row["identifier"] for row in page)
        cursor = page[-1]["changeCursor"]
    assert sorted(seen) == sorted(row["identifier"] for row in everything) and len(seen) == len(set(seen))
    both = client.call_tool("notesctl_recent", {"since": "2020-01-01", "changed_after": "start"})
    assert both["error"]["code"] == -32602


# Prints every call ui/src/writes.ts builds, as [tool, arguments] pairs, for
# sample notes. Apply calls get a preview result shaped like the real one.
WORKSPACE_CALLS = """
import * as w from %(writes)s;
const note = (n, extra = {}) => ({ id: n, identifier: `0000000${n}-1CAE-43E3-8A28-566EE44FA2AE`, title: `Note ${n}`,
  folder: "Notes", folderId: 1, folderIdentifier: "folder-notes", pinned: false, ...extra });
const [one, two] = [note(1), note(2)];
const folder = { id: 3, identifier: "folder-projects", name: "Projects", accountId: 1 };
const account = { id: 1, identifier: "account-icloud", name: "iCloud" };
const revision = "sha256:" + "a".repeat(64);
const reviewed = { revisionBefore: revision, items: [one, two].map((item) =>
  ({ identifier: item.identifier, ifRevision: revision, ifFolderIdentifier: item.folderIdentifier })) };
const both = (calls, preview = reviewed) => [calls.preview, calls.apply(preview)];
const repeated = { ...one, blocks: [{ style: "title", text: "Note 1" }, { style: "body", text: "same" }, { style: "body", text: "same" }] };
const soft = { ...one, blocks: [{ style: "checklist", text: "Milk\\nwhole" }] };
const blocks = [{ type: "body", text: "More" }];
console.log(JSON.stringify([
  w.checkCall(one, 0, "", true), w.checkCall(one, 0, "", false), w.pinCall(one), w.pinCall({ ...one, pinned: true }),
  w.tagCall(one, "ideas", true), w.tagCall(one, "ideas", false),
  ...both(w.editCalls(repeated, 2, "changed")), ...both(w.editCalls(repeated, 2, "")), ...both(w.editCalls(soft, 0, "Milk\\noat")),
  ...both(w.addContentCalls(one, blocks, "append", false)),
  ...both(w.addContentCalls(one, blocks, "prepend", true), { revisionBefore: `attachments-v1:${revision}|sha256:${"b".repeat(64)}` }),
  ...both(w.trashCalls([one])), ...both(w.trashCalls([one, two])),
  ...both(w.moveCalls([one], folder)), ...both(w.moveCalls([one, two], folder)),
  w.createNoteCall("New", "Body", folder, ""), w.createNoteCall("New", "", undefined, "Notes"),
  w.createFolderCall(account, "Projects"),
]));
"""


def test_every_workspace_write_call_is_accepted_by_its_tool(helper, tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    writes = json.dumps((REPO / "ui" / "src" / "writes.ts").as_uri())
    script = WORKSPACE_CALLS % {"writes": writes}
    completed = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    calls = json.loads(completed.stdout)
    # Clearing a paragraph removes it, as the review says, instead of leaving an empty row.
    edits = [arguments["operations"][0]["replacement"] for tool, arguments in calls if tool == "notesctl_preview_edit"]
    # A line break inside a paragraph goes back as U+2028, the way Notes stores it.
    assert edits == [{"text": "changed"}, {"blocks": []}, {"text": "Milk\u2028oat"}]
    # A note made with only a title stays empty below it.
    created = [arguments["markdown"] for tool, arguments in calls if tool == "notesctl_import_markdown"]
    assert created == ["Body", ""]
    problems = []
    for tool, arguments in calls:
        assert tool in MUTATION_TOOLS, tool
        # The workspace writes through the guarded private path, which resolves exact identifiers.
        if "private" in TOOLS_BY_NAME[tool].input_schema["properties"] and arguments.get("private") is not True:
            problems.append((tool, "must pass private: true"))
        if str(arguments.get("folder", "")).isdigit():
            problems.append((tool, "folder must be a name or identifier, not a numeric id"))
    assert problems == []
    # Checking an empty item by index reads the note first, so it needs one.
    store = StoreBuilder(tmp_path / "NoteStore.sqlite")
    account = store.add_account("iCloud")
    body = gzip.compress(build_note_store_proto("\n", [build_attribute_run(1, style_type=103, checklist_done=False)]))
    store.add_note("Note 1", store.add_folder("Notes", account, identifier=FOLDER), account, body=body, identifier=NOTES[0])
    store.add_folder("Projects", account, identifier="folder-projects")
    store.close()
    client = helper(NOTESCTL_STORE_PATH=str(tmp_path / "NoteStore.sqlite"))
    for tool, arguments in calls:
        response = client.call_tool(tool, arguments)
        if "error" in response:
            problems.append((tool, response["error"]["message"]))
        elif response["result"]["isError"]:
            problems.append((tool, _structured(response)["result"]))
    assert problems == []

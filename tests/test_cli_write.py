import io
import json
import subprocess
from pathlib import Path
from uuid import UUID

import pytest
from notesctl import bridge as bridge_mod
from notesctl import cli
from notesctl import private as private_mod
from notesctl.bridge import BridgeResult

PAPER_NOTE_UUID = "00000000-0000-0000-0000-000000000001"


def test_pin_requires_private(capsys):
    rc = cli.main(["--json", "pin", "note-uuid"])
    assert rc == 1
    assert "message" in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("probe", "expected"),
    [
        ({"ok": True, "reachable": True, "compatible": True}, True),
        ({"ok": False, "reachable": True, "compatible": False}, False),
        ({"ok": False, "reachable": False, "compatible": False}, False),
        ({"ok": True, "reachable": True}, False),
    ],
)
def test_private_ready_requires_explicit_protocol_compatibility(
    monkeypatch, probe, expected
):
    monkeypatch.setattr(private_mod, "private_available", lambda: True)
    monkeypatch.setattr(private_mod, "probe_protocol_version", lambda: probe)
    assert cli.private_ready() is expected


@pytest.mark.parametrize("helper_version", [14, 18], ids=["v14", "v18"])
@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "--private", "add-tag", "note-uuid", "Coding"],
        [
            "--json",
            "--private",
            "smart-folder",
            "create",
            "Coding",
            "--query-json",
            '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
        ],
    ],
    ids=["tag", "smart-folder"],
)
def test_outdated_protocol_helper_is_rejected_before_tag_or_smart_folder_dispatch(
    argv, helper_version, monkeypatch, capsys
):
    actions: list[str] = []
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        action = json.loads(input)["action"]
        actions.append(action)
        if action != "protocol_version":
            pytest.fail(f"protocol-{helper_version} helper received private action {action}")
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "status": "ok",
                    "protocolVersion": helper_version,
                    "supportedActions": sorted(private_mod.REQUIRED_PRIVATE_ACTIONS),
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(private_mod.subprocess, "run", fake_run)
    private_mod.reset_probe_cache()
    try:
        assert cli.main(argv) == 1
        result = json.loads(capsys.readouterr().out)
        assert f"helper v{helper_version}, expected v21" in result["message"]
        assert actions == ["protocol_version"]
    finally:
        private_mod.reset_probe_cache()


def test_protocol_21_helper_accepts_tag_and_smart_folder_dispatch(monkeypatch, capsys):
    actions: list[str] = []
    monkeypatch.setattr(private_mod, "private_path", lambda: Path(__file__))
    monkeypatch.setattr(private_mod, "private_available", lambda: True)

    def fake_run(command, input=None, **kwargs):
        action = json.loads(input)["action"]
        actions.append(action)
        if action == "protocol_version":
            response = {
                "status": "ok",
                "protocolVersion": 21,
                "supportedActions": sorted(private_mod.REQUIRED_PRIVATE_ACTIONS),
            }
        elif action == "add_tags":
            response = {"status": "updated", "persisted": True}
        elif action == "create_smart_folder":
            response = {"status": "created", "persisted": True}
        else:
            pytest.fail(f"unexpected private action {action}")
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(response), stderr=""
        )

    monkeypatch.setattr(private_mod.subprocess, "run", fake_run)
    private_mod.reset_probe_cache()
    try:
        assert cli.main(["--json", "--private", "add-tag", "note-uuid", "Coding"]) == 0
        assert json.loads(capsys.readouterr().out)["persisted"] is True
        assert (
            cli.main(
                [
                    "--json",
                    "--private",
                    "smart-folder",
                    "create",
                    "Coding",
                    "--query-json",
                    '{"entity":"note","type":{"and":[{"tag":"coding"}]}}',
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["persisted"] is True
        assert actions == ["protocol_version", "add_tags", "create_smart_folder"]
    finally:
        private_mod.reset_probe_cache()


def test_smart_folder_guarded_repair_forwards_exact_current_query(
    monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(
            status="updated",
            data={"changed": True, "repaired": True},
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    desired = '{"entity":"note","type":{"and":[{"tag":"coding"}]}}'
    current = (
        '{"entity":"note","type":{"and":[{"deleted":false},'
        '{"and":[{"tag":"coding"}]}]}}'
    )
    rc = cli.main(
        [
            "--json",
            "--private",
            "smart-folder",
            "create",
            "Coding",
            "--query-json",
            desired,
            "--repair-existing",
            "--if-current-query-json",
            current,
        ]
    )
    assert rc == 0
    assert calls == [
        {
            "action": "create_smart_folder",
            "title": "Coding",
            "queryJSON": desired,
            "repairExisting": True,
            "ifCurrentQueryJSON": current,
        }
    ]
    assert json.loads(capsys.readouterr().out)["repaired"] is True


@pytest.mark.parametrize(
    ("destination_args", "expected_parent"),
    [
        (["--if-root"], None),
        (["--if-parent-identifier", "parent-id"], "parent-id"),
    ],
)
def test_smart_folder_delete_forwards_exact_plan_and_apply_guards(
    destination_args, expected_parent, monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(
            status="planned" if payload["dryRun"] else "deleted",
            data={"revisionBefore": "revision-1"},
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    query = '{"entity":"note","type":{"and":[{"tag":"CODING"}]}}'
    common = [
        "--json",
        "--private",
        "smart-folder",
        "delete",
        "folder-id",
        "--if-title",
        "Probe",
        "--if-current-query-json",
        query,
        "--if-account-identifier",
        "account-id",
        *destination_args,
    ]
    assert cli.main([*common, "--dry-run"]) == 0
    capsys.readouterr()
    assert cli.main([*common, "--if-revision", "revision-1"]) == 0
    capsys.readouterr()
    expected = {
        "action": "delete_smart_folder",
        "identifier": "folder-id",
        "ifTitle": "Probe",
        "ifCurrentQueryJSON": query,
        "ifAccountIdentifier": "account-id",
        "ifParentIdentifier": expected_parent,
    }
    assert calls == [
        {**expected, "dryRun": True},
        {**expected, "dryRun": False, "ifRevision": "revision-1"},
    ]


@pytest.mark.parametrize(
    ("destination_args", "expected_parent"),
    [
        (["--if-root"], None),
        (["--if-parent-identifier", "parent-id"], "parent-id"),
    ],
    ids=["root", "parent"],
)
def test_rmfolder_forwards_exact_plan_and_apply_guards(
    destination_args, expected_parent, monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        if payload["dryRun"]:
            return private_mod.PrivateResult(
                status="planned",
                data={
                    "dryRun": True,
                    "committed": False,
                    "wouldDelete": True,
                    "identifier": "folder-id",
                    "title": "Old Folder",
                    "accountIdentifier": "account-id",
                    "parentIdentifier": expected_parent,
                    "childFolderCount": 0,
                    "physicalNoteCount": 0,
                    "revisionBefore": "revision-1",
                },
            )
        return private_mod.PrivateResult(
            status="deleted",
            data={"committed": True, "tombstoneVerified": True, "warnings": []},
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    common = [
        "--json",
        "--private",
        "rmfolder",
        "folder-id",
        "--if-title",
        "Old Folder",
        "--if-account-identifier",
        "account-id",
        *destination_args,
    ]
    assert cli.main([*common, "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["status"] == "planned"
    assert plan["dryRun"] is True
    assert plan["committed"] is False
    assert plan["wouldDelete"] is True
    assert plan["revisionBefore"] == "revision-1"
    assert plan["childFolderCount"] == 0
    assert plan["physicalNoteCount"] == 0

    assert cli.main([*common, "--if-revision", "revision-1"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "deleted"
    assert applied["tombstoneVerified"] is True

    expected = {
        "action": "delete_folder",
        "identifier": "folder-id",
        "ifTitle": "Old Folder",
        "ifAccountIdentifier": "account-id",
        "ifParentIdentifier": expected_parent,
    }
    assert calls == [
        {**expected, "dryRun": True},
        {**expected, "dryRun": False, "ifRevision": "revision-1"},
    ]


def test_rmfolder_requires_private(monkeypatch, capsys):
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, **_kwargs: pytest.fail("non-private rmfolder must not dispatch"),
    )
    rc = cli.main(
        [
            "--json",
            "rmfolder",
            "folder-id",
            "--if-title",
            "Old Folder",
            "--if-account-identifier",
            "account-id",
            "--if-root",
            "--dry-run",
        ]
    )
    assert rc == 1
    assert "--private" in json.loads(capsys.readouterr().out)["message"]


def test_rmfolder_parent_and_root_guards_are_exclusive_and_required(capsys):
    base = [
        "--json",
        "--private",
        "rmfolder",
        "folder-id",
        "--if-title",
        "Old Folder",
        "--if-account-identifier",
        "account-id",
        "--dry-run",
    ]
    assert cli.main([*base, "--if-root", "--if-parent-identifier", "parent-id"]) != 0
    both = json.loads(capsys.readouterr().out)
    assert both["code"] == "usage_error"
    assert "not allowed with argument" in both["message"]

    assert cli.main(base) != 0
    neither = json.loads(capsys.readouterr().out)
    assert neither["code"] == "usage_error"
    assert "--if-parent-identifier" in neither["message"]
    assert "--if-root" in neither["message"]


def test_rmfolder_text_mode_prints_helper_warning(monkeypatch, capsys):
    warning = (
        "Folder tombstoned in the Notes store, but a running Notes.app may keep "
        "showing it until it relaunches."
    )
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, **_kwargs: private_mod.PrivateResult(
            "deleted",
            {
                "identifier": "folder-id",
                "committed": True,
                "tombstoneVerified": True,
                "pushScheduled": False,
                "pushState": "stranded",
                "notesAppRunning": True,
                "warnings": [warning],
            },
        ),
    )
    assert (
        cli.main(
            [
                "--private",
                "rmfolder",
                "folder-id",
                "--if-title",
                "Old Folder",
                "--if-account-identifier",
                "account-id",
                "--if-root",
                "--if-revision",
                "revision-1",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "deleted: folder-id" in captured.out
    assert f"warning: {warning}" in captured.err


def test_pin_routes_to_private(monkeypatch, capsys):
    calls = []

    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(status="updated", data={})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(["--json", "--private", "pin", "note-uuid"])
    assert rc == 0
    assert calls == [{"action": "set_pinned", "identifier": "note-uuid", "pinned": True}]
    assert json.loads(capsys.readouterr().out)["status"] == "updated"


def test_unpin_sets_pinned_false(monkeypatch):
    captured = {}
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        captured["p"] = payload
        return private_mod.PrivateResult("updated", {})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    assert cli.main(["--private", "unpin", "note-uuid"]) == 0
    assert captured["p"]["pinned"] is False


def test_create_routes_to_bridge_by_default(monkeypatch, capsys):
    seen = {}

    def fake_create(title, body, folder, timeout):
        seen.update(title=title, body=body, folder=folder)
        return BridgeResult("ok", "created", {"automationId": "id-1", "via": "bridge"})

    monkeypatch.setattr(bridge_mod, "create_note", fake_create)
    rc = cli.main(["--json", "create", "--title", "Hi", "--body", "There"])
    assert rc == 0
    assert seen == {"title": "Hi", "body": "There", "folder": None}
    assert json.loads(capsys.readouterr().out)["automationId"] == "id-1"


def test_create_private_routes_to_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult("created", {"identifier": "uuid-9"})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(
        [
            "--json",
            "--private",
            "create",
            "--title",
            "Hi",
            "--folder",
            "Work",
            "--account",
            "iCloud",
        ]
    )
    assert rc == 0
    assert calls[0]["action"] == "create_note"
    assert calls[0]["folder"] == "Work"
    assert calls[0]["account"] == "iCloud"
    assert json.loads(capsys.readouterr().out)["identifier"] == "uuid-9"


@pytest.mark.parametrize(
    "command_args",
    [
        ["create", "--title", "Hi"],
        ["import-markdown", "--text", "Body", "--title", "Hi"],
        ["move", "note-uuid", "--folder", "Work", "--unguarded"],
        ["delete", "note-uuid", "--unguarded"],
        ["mkfolder", "Work"],
    ],
)
@pytest.mark.parametrize(("timeout_args", "expected"), [([], 30), (["--timeout", "7"], 7)])
def test_dual_route_private_commands_forward_route_specific_timeout(
    command_args,
    timeout_args,
    expected,
    monkeypatch,
    capsys,
):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: (
            calls.append((payload, timeout))
            or private_mod.PrivateResult("updated", {})
        ),
    )

    assert cli.main(["--json", "--private", *command_args, *timeout_args]) == 0
    assert calls[0][1] == expected
    assert json.loads(capsys.readouterr().out)["status"] == "updated"


def test_private_delete_dry_run_and_revision_route_to_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(
            "planned" if payload.get("dryRun") else "deleted",
            {"revisionBefore": "sha256:revision"},
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    assert (
        cli.main(
            [
                "--json",
                "--private",
                "delete",
                "note-uuid",
                "--dry-run",
            ]
        )
        == 0
    )
    planned_output = json.loads(capsys.readouterr().out)
    assert (
        cli.main(
            [
                "--json",
                "--private",
                "delete",
                "note-uuid",
                "--if-revision",
                "sha256:revision",
            ]
        )
        == 0
    )
    deleted_output = json.loads(capsys.readouterr().out)
    assert calls == [
        {"action": "delete_note", "identifier": "note-uuid", "dryRun": True},
        {
            "action": "delete_note",
            "identifier": "note-uuid",
            "ifRevision": "sha256:revision",
        },
    ]
    assert planned_output["status"] == "planned"
    assert deleted_output["status"] == "deleted"


def test_private_delete_dual_guard_routes_exact_handshake_to_helper(
    monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(
            "planned" if payload.get("dryRun") else "deleted",
            {
                "revisionBefore": "sha256:source",
                "guardIdentifier": "target-uuid",
                "guardRevisionBefore": "sha256:target",
            },
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    plan = [
        "--json",
        "--private",
        "delete",
        "source-uuid",
        "--guard-note",
        "target-uuid",
        "--dry-run",
    ]
    apply = [
        "--json",
        "--private",
        "delete",
        "source-uuid",
        "--if-revision",
        "sha256:source",
        "--guard-note",
        "target-uuid",
        "--if-guard-revision",
        "sha256:target",
    ]

    assert cli.main(plan) == 0
    capsys.readouterr()
    assert cli.main(apply) == 0
    assert calls == [
        {
            "action": "delete_note",
            "identifier": "source-uuid",
            "guardIdentifier": "target-uuid",
            "dryRun": True,
        },
        {
            "action": "delete_note",
            "identifier": "source-uuid",
            "ifRevision": "sha256:source",
            "guardIdentifier": "target-uuid",
            "ifGuardRevision": "sha256:target",
        },
    ]


@pytest.mark.parametrize(
    ("flag", "message"),
    [
        (["--guard-note", "target"], "delete --guard-note requires --private"),
        (
            ["--if-guard-revision", "sha256:target"],
            "delete --if-guard-revision requires --private",
        ),
    ],
)
def test_public_delete_rejects_private_revision_flags(
    monkeypatch, capsys, flag, message
):
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda *_args, **_kwargs: pytest.fail("public delete bridge was called"),
    )
    assert cli.main(["--json", "delete", "automation-id", *flag]) == 1
    assert message in json.loads(capsys.readouterr().out)["message"]


def test_private_delete_rejects_empty_revision_before_helper(monkeypatch, capsys):
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda *_args, **_kwargs: pytest.fail("helper was called"),
    )
    assert (
        cli.main(
            [
                "--json",
                "--private",
                "delete",
                "note-uuid",
                "--if-revision",
                "",
            ]
        )
        == 1
    )
    assert "delete --if-revision cannot be empty" in json.loads(
        capsys.readouterr().out
    )["message"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["--guard-note", "target"],
            "guard-note apply requires both --if-revision and --if-guard-revision",
        ),
        (
            ["--if-revision", "sha256:source", "--if-guard-revision", "sha256:target"],
            "--if-guard-revision requires --guard-note",
        ),
        (
            ["--guard-note", "source"],
            "--guard-note must identify a different note",
        ),
        (
            ["--guard-note", "target", "--if-guard-revision", ""],
            "--if-guard-revision cannot be empty",
        ),
    ],
)
def test_private_delete_rejects_partial_or_invalid_dual_guards_before_helper(
    monkeypatch, capsys, args, message
):
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda *_args, **_kwargs: pytest.fail("helper was called"),
    )
    assert cli.main(["--json", "--private", "delete", "source", *args]) == 1
    assert message in json.loads(capsys.readouterr().out)["message"]


INVALID_ARGUMENT_CASES = [
    pytest.param(
        ["--json", "create", "--title", "Hi", "--account", "iCloud"],
        "create --account requires --private",
        id="public-create-account",
    ),
    pytest.param(
        ["--json", "append", "--text", "x", "--id", "ID", "--title", "T"],
        "append requires exactly one target",
        id="append-both-targets",
    ),
    pytest.param(
        ["--json", "append", "--text", "x"],
        "append requires exactly one target",
        id="append-no-target",
    ),
    pytest.param(
        ["--json", "--private", "append", "--text", "x", "--id", "ID"],
        "append is public-only",
        id="private-append",
    ),
    pytest.param(
        ["--json", "prepend", "--text", "x", "--id", "ID", "--title", "T"],
        "prepend requires exactly one target",
        id="prepend-both-targets",
    ),
    pytest.param(
        ["--json", "prepend", "--text", "x"],
        "prepend requires exactly one target",
        id="prepend-no-target",
    ),
    pytest.param(
        ["--json", "--private", "prepend", "--text", "x", "--id", "ID"],
        "prepend is public-only",
        id="private-prepend",
    ),
    pytest.param(
        ["--json", "--private", "attach", "--file", "/tmp/a", "--from-pasteboard", "--id", "UUID"],
        "attach requires exactly one source",
        id="attach-both-sources",
    ),
    pytest.param(
        ["--json", "--private", "attach", "--id", "UUID"],
        "attach requires exactly one source",
        id="attach-no-source",
    ),
    pytest.param(
        ["--json", "--private", "attach", "--file", "/tmp/a", "--id", "UUID", "--title", "T"],
        "attach requires exactly one target",
        id="attach-both-targets",
    ),
    pytest.param(
        ["--json", "--private", "attach", "--file", "/tmp/a"],
        "attach requires exactly one target",
        id="attach-no-target",
    ),
    pytest.param(
        ["--json", "--private", "attach", "--file", "/tmp/a", "--id", "UUID", "--folder", "Work"],
        "attach --folder is only valid with --title",
        id="attach-folder-with-existing-note",
    ),
    pytest.param(
        ["--json", "--private", "check", "UUID", "--index", "0", "--match", "x"],
        "check requires exactly one selector",
        id="check-both-selectors",
    ),
    pytest.param(
        ["--json", "--private", "check", "UUID"],
        "check requires exactly one selector",
        id="check-no-selector",
    ),
    pytest.param(
        ["--json", "--private", "uncheck", "UUID", "--index", "0", "--match", "x"],
        "uncheck requires exactly one selector",
        id="uncheck-both-selectors",
    ),
    pytest.param(
        ["--json", "--private", "uncheck", "UUID"],
        "uncheck requires exactly one selector",
        id="uncheck-no-selector",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com", "--id", "UUID", "--title", "T"],
        "link requires exactly one target",
        id="link-both-targets",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com"],
        "link requires exactly one target",
        id="link-no-target",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com", "--title", "T", "--mode", "raw"],
        "link --mode raw requires --id",
        id="raw-link-cannot-create-note",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com", "--id", "UUID", "--mode", "hyperlink"],
        "link --mode hyperlink requires --text",
        id="hyperlink-needs-display-text",
    ),
    pytest.param(
        ["--json", "--private", "link", "--mode", "note", "--id", "UUID"],
        "link --mode note requires --to",
        id="note-link-needs-a-target",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com", "--mode", "note",
         "--to", "8f0c1a2b-1111-4222-8333-444455556666", "--id", "UUID"],
        "link --mode note takes --to NOTE_UUID, not a URL",
        id="note-link-takes-no-url",
    ),
    pytest.param(
        ["--json", "--private", "link", "--mode", "note", "--to", "Plan", "--id", "UUID"],
        "link --to must be a note UUID",
        id="note-link-target-is-a-uuid",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com", "--id", "UUID",
         "--to", "8f0c1a2b-1111-4222-8333-444455556666"],
        "link --to is only valid with --mode note",
        id="to-needs-note-mode",
    ),
    pytest.param(
        ["--json", "--private", "link", "--id", "UUID"],
        "link requires a URL",
        id="link-needs-a-url",
    ),
    pytest.param(
        ["--json", "--private", "link", "https://example.com", "--id", "UUID", "--folder", "Work"],
        "link --folder is only valid with --title",
        id="link-folder-with-existing-note",
    ),
    pytest.param(
        [
            "--json",
            "--private",
            "link-section",
            "SOURCE-UUID",
            "--heading",
            "Overview",
            "--paragraph-id",
            "PARAGRAPH-UUID",
        ],
        "link-section accepts at most one target selector",
        id="link-section-heading-and-paragraph",
    ),
    pytest.param(
        ["--json", "import-markdown", "--file", "missing.md", "--text", "body", "--title", "T"],
        "import-markdown accepts at most one explicit input source",
        id="import-both-explicit-sources",
    ),
    pytest.param(
        ["--json", "import-markdown", "--title", "T"],
        "import-markdown requires --file, --text, or piped stdin",
        id="import-no-source",
    ),
    pytest.param(
        [
            "--json",
            "import-markdown",
            "--text",
            "body",
            "--append-to",
            "ID",
            "--append-title",
            "T",
        ],
        "import-markdown accepts at most one append target",
        id="import-both-append-targets",
    ),
    pytest.param(
        ["--json", "--private", "import-markdown", "--text", "body", "--append-title", "T"],
        "import-markdown --append-title is public-only",
        id="private-import-append-title",
    ),
    pytest.param(
        ["--json", "import-markdown", "--text", "body", "--title", "New", "--append-to", "ID"],
        "import-markdown accepts at most one destination",
        id="import-create-and-append-destinations",
    ),
    pytest.param(
        ["--json", "import-markdown", "--text", "body", "--append-to", "ID", "--folder", "Work"],
        "import-markdown --folder is only valid when creating",
        id="import-folder-with-append",
    ),
    pytest.param(
        [
            "--json",
            "--private",
            "smart-folder",
            "create",
            "Recent",
            "--query-json",
            "{}",
            "--account",
            "A",
            "--parent",
            "P",
        ],
        "smart-folder accepts at most one destination selector",
        id="smart-folder-account-and-parent",
    ),
    pytest.param(
        [
            "--json",
            "--private",
            "smart-folder",
            "create",
            "Coding",
            "--query-json",
            "{}",
            "--repair-existing",
        ],
        "smart-folder --repair-existing and --if-current-query-json must be provided together",
        id="smart-folder-repair-without-current-query",
    ),
    pytest.param(
        [
            "--json",
            "--private",
            "smart-folder",
            "create",
            "Coding",
            "--query-json",
            "{}",
            "--if-current-query-json",
            "{}",
        ],
        "smart-folder --repair-existing and --if-current-query-json must be provided together",
        id="smart-folder-current-query-without-repair",
    ),
    pytest.param(
        [
            "--json",
            "--private",
            "smart-folder",
            "create",
            "Coding",
            "--query-json",
            "{}",
            "--repair-existing",
            "--if-current-query-json",
            "[]",
        ],
        "smart-folder --if-current-query-json must be a JSON object",
        id="smart-folder-current-query-must-be-object",
    ),
    pytest.param(
        [
            "--json", "--private", "smart-folder", "delete", "folder-id",
            "--if-title", "Probe", "--if-current-query-json", "{}",
            "--if-account-identifier", "account-id", "--if-root",
        ],
        "smart-folder delete apply requires --if-revision from a matching dry-run",
        id="smart-folder-delete-apply-needs-revision",
    ),
    pytest.param(
        [
            "--json", "--private", "smart-folder", "delete", "folder-id",
            "--if-title", "Probe", "--if-current-query-json", "{}",
            "--if-account-identifier", "account-id", "--if-root", "--dry-run",
            "--if-revision", "stale",
        ],
        "smart-folder delete --if-revision is apply-only; remove --dry-run",
        id="smart-folder-delete-plan-rejects-revision",
    ),
    pytest.param(
        [
            "--json", "--private", "smart-folder", "delete", "folder-id",
            "--if-title", "Probe", "--if-current-query-json", "[]",
            "--if-account-identifier", "account-id", "--if-root", "--dry-run",
        ],
        "smart-folder delete --if-current-query-json must be a JSON object",
        id="smart-folder-delete-query-must-be-object",
    ),
    pytest.param(
        [
            "--json", "--private", "rmfolder", "folder-id",
            "--if-title", "Old Folder", "--if-account-identifier", "account-id",
            "--if-root",
        ],
        "rmfolder apply requires --if-revision from a matching dry-run",
        id="rmfolder-apply-needs-revision",
    ),
    pytest.param(
        [
            "--json", "--private", "rmfolder", "folder-id",
            "--if-title", "Old Folder", "--if-account-identifier", "account-id",
            "--if-root", "--dry-run", "--if-revision", "revision-1",
        ],
        "rmfolder --if-revision is apply-only; remove --dry-run",
        id="rmfolder-plan-rejects-revision",
    ),
]


@pytest.mark.parametrize(("argv", "expected_message"), INVALID_ARGUMENT_CASES)
def test_invalid_argument_combinations_are_structured_and_side_effect_free(
    argv,
    expected_message,
    monkeypatch,
    capsys,
):
    def forbidden_call(*_args, **_kwargs):
        raise AssertionError("invalid input reached a bridge or private-helper call")

    for name in ("create_note", "append_note", "prepend_note", "append_html", "create_note_html"):
        monkeypatch.setattr(bridge_mod, name, forbidden_call)
    monkeypatch.setattr(private_mod, "require_private", forbidden_call)
    monkeypatch.setattr(private_mod, "private_call_result", forbidden_call)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(""))

    assert cli.main(argv) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["code"] == "invalid_request"
    assert expected_message in payload["message"]


def test_private_import_markdown_create_removes_matching_leading_h1(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload) or private_mod.PrivateResult("created", {}),
    )

    rc = cli.main(
        [
            "--json",
            "--private",
            "import-markdown",
            "--text",
            "# Exported Note\r\n\r\nBody",
            "--title",
            "Exported Note",
            "--folder",
            "Imports",
        ]
    )

    assert rc == 0
    assert calls == [
        {
            "action": "set_rich_body",
            "title": "Exported Note",
            "markdown": "Body",
            "folder": "Imports",
        }
    ]
    assert json.loads(capsys.readouterr().out)["status"] == "created"


def test_private_import_markdown_append_preserves_matching_leading_h1(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload) or private_mod.PrivateResult("updated", {}),
    )

    rc = cli.main(
        [
            "--json",
            "--private",
            "import-markdown", "--unguarded",
            "--text",
            "# Existing Note\n\nBody",
            "--append-to",
            "NOTE-UUID",
        ]
    )

    assert rc == 0
    assert calls == [
        {
            "action": "append_rich",
            "identifier": "NOTE-UUID",
            "markdown": "# Existing Note\n\nBody",
        }
    ]
    assert json.loads(capsys.readouterr().out)["status"] == "updated"


def test_public_import_markdown_create_removes_matching_leading_h1(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        bridge_mod,
        "create_note_html",
        lambda title, body, folder, timeout: calls.append((title, body, folder, timeout))
        or BridgeResult("created", "", {}),
    )

    rc = cli.main(
        [
            "--json",
            "import-markdown",
            "--text",
            "# Exported Note\r\n\r\nBody",
            "--title",
            "Exported Note",
            "--folder",
            "Imports",
        ]
    )

    assert rc == 0
    assert calls == [("Exported Note", "<p>Body</p>", "Imports", 12)]
    assert json.loads(capsys.readouterr().out)["status"] == "created"


def test_public_import_markdown_create_preserves_different_leading_h1(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(
        bridge_mod,
        "create_note_html",
        lambda title, body, folder, timeout: calls.append((title, body))
        or BridgeResult("created", "", {}),
    )

    rc = cli.main(
        [
            "--json",
            "import-markdown",
            "--text",
            "# Body Heading\n\nBody",
            "--title",
            "Note Title",
        ]
    )

    assert rc == 0
    assert calls == [("Note Title", "<h1>Body Heading</h1><p>Body</p>")]
    assert json.loads(capsys.readouterr().out)["status"] == "created"


@pytest.mark.parametrize(
    ("target_args", "expected_target"),
    [
        (["--append-to", "NOTE-UUID"], ("NOTE-UUID", None)),
        (["--append-title", "Existing Note"], (None, "Existing Note")),
    ],
    ids=["uuid", "title"],
)
def test_public_import_markdown_append_preserves_every_body(
    target_args, expected_target, monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(
        bridge_mod,
        "append_html",
        lambda body, note_id, title, timeout, **options: calls.append((body, note_id, title, timeout))
        or BridgeResult("updated", "", {}),
    )

    rc = cli.main(
        [
            "--json",
            "import-markdown", "--unguarded",
            "--text",
            "# Existing Note\n\nBody",
            *target_args,
        ]
    )

    assert rc == 0
    assert calls == [
        ("<h1>Existing Note</h1><p>Body</p>", *expected_target, 12)
    ]
    assert json.loads(capsys.readouterr().out)["status"] == "updated"


def test_private_mkfolder_prints_helper_warnings_in_text_mode(monkeypatch, capsys):
    # The helper warns when Notes.app is running and will not show the new
    # folder. Text mode must surface that warning after the status line; the
    # exit code stays 0 because the folder was saved.
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    warning = (
        "Folder saved, but a running Notes.app does not show helper-created "
        "folders until it relaunches."
    )
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: private_mod.PrivateResult(
            "created",
            {
                "identifier": "folder-1",
                "pushScheduled": False,
                "pushState": "stranded",
                "notesAppRunning": True,
                "warnings": [warning],
            },
        ),
    )

    assert cli.main(["--private", "mkfolder", "Work"]) == 0
    captured = capsys.readouterr()
    assert "created: folder-1" in captured.out
    assert f"warning: {warning}" in captured.err

    # No warnings means no extra lines.
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: private_mod.PrivateResult(
            "created", {"identifier": "folder-2", "warnings": []}
        ),
    )
    assert cli.main(["--private", "mkfolder", "Work"]) == 0
    captured = capsys.readouterr()
    assert "created: folder-2" in captured.out
    assert "warning" not in captured.err


def test_mkfolder_parent_without_private_errors(capsys):
    rc = cli.main(["--json", "mkfolder", "Sub", "--parent", "abc"])
    assert rc == 1
    assert "parent" in json.loads(capsys.readouterr().out)["message"].lower()


def test_private_mkfolder_surfaces_parent_durability(monkeypatch, capsys):
    # The helper reports whether it stamped the CloudKit parent timestamp; that
    # field has to reach the caller so nesting durability stays auditable.
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: private_mod.PrivateResult(
            "created", {"identifier": "FOLDER-UUID", "parentDurability": "stamped"}
        ),
    )

    rc = cli.main(["--json", "--private", "mkfolder", "Sub", "--parent", "PARENT-UUID"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "created"
    assert payload["parentDurability"] == "stamped"


def test_private_move_surfaces_folder_durability(monkeypatch, capsys):
    # The helper reports whether it restamped the CloudKit folder timestamp on
    # a move; that field has to reach the caller so move durability stays
    # auditable, same as mkfolder's parentDurability.
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: private_mod.PrivateResult(
            "updated", {"folderDurability": "stamped"}
        ),
    )

    rc = cli.main(["--json", "--private", "move", "--unguarded", "NOTE-UUID", "--folder", "Archive"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "updated"
    assert payload["folderDurability"] == "stamped"


def test_private_rename_surfaces_title_durability(monkeypatch, capsys):
    # The helper reports whether it stamped the CloudKit title timestamp on a
    # rename; that field has to reach the caller so rename durability stays
    # auditable, same as mkfolder's parentDurability and move's folderDurability.
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: private_mod.PrivateResult(
            "updated", {"titleDurability": "stamped"}
        ),
    )

    rc = cli.main(["--json", "--private", "rename", "FOLDER-UUID", "Renamed"])

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "updated"
    assert payload["titleDurability"] == "stamped"


def test_paper_from_svg_requires_private(capsys, tmp_path):
    svg = tmp_path / "d.svg"
    svg.write_text("<svg></svg>")
    rc = cli.main(["--json", "paper", PAPER_NOTE_UUID, "--from-svg", str(svg)])
    assert rc == 1
    assert "message" in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("flag", "suffix"),
    [("--from-svg", ".svg"), ("--drawing-json", ".json")],
)
def test_paper_creation_rejects_oversized_input_file(
    flag, suffix, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda *_args, **_kwargs: pytest.fail("oversized input reached the helper"),
    )
    source = tmp_path / f"oversized{suffix}"
    source.write_bytes(b"x" * (private_mod.MAX_INPUT_BYTES + 1))

    rc = cli.main(["--json", "--private", "paper", PAPER_NOTE_UUID, flag, str(source)])

    assert rc == 1
    assert "byte input limit" in json.loads(capsys.readouterr().out)["message"]


def test_paper_drawing_json_routes_to_helper(monkeypatch, capsys, tmp_path):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(
            "updated",
            {"attachmentIdentifier": "att-1", "strokeCount": 3, "shapeCount": 1, "shapePersistence": "stroke-fallback"},
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)

    spec = {
        "strokes": [
            {"inkType": "com.apple.ink.marker", "color": {"red": 255, "green": 0, "blue": 0, "alpha": 1}, "width": 12, "opacity": 0.5, "points": [{"x": 0, "y": 0}, {"x": 10, "y": 5}]}
        ],
        "shapes": [{"shape": "star", "frame": [0, 0, 40, 40], "fillColor": {"red": 240, "green": 190, "blue": 0, "alpha": 1}}],
    }
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(spec))

    rc = cli.main(["--json", "--private", "paper", PAPER_NOTE_UUID, "--drawing-json", str(spec_file)])
    assert rc == 0
    assert calls[0]["action"] == "add_paper"
    assert calls[0]["identifier"] == PAPER_NOTE_UUID
    assert calls[0]["drawing"]["strokes"][0]["inkType"] == "com.apple.ink.marker"
    assert calls[0]["drawing"]["shapes"][0]["shape"] == "star"
    assert json.loads(capsys.readouterr().out)["attachmentIdentifier"] == "att-1"


def test_paper_drawing_json_accepts_wrapped_spec(monkeypatch, capsys, tmp_path):
    """A file may wrap the spec under a top-level 'drawing' key; both forms work."""
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload) or private_mod.PrivateResult("updated", {}),
    )

    spec_file = tmp_path / "wrapped.json"
    spec_file.write_text(json.dumps({"drawing": {"strokes": [], "shapes": []}}))

    rc = cli.main(["--private", "paper", PAPER_NOTE_UUID, "--drawing-json", str(spec_file)])
    assert rc == 0
    assert calls[0]["drawing"] == {"strokes": [], "shapes": []}


def test_link_section_routes_to_private(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload)
        or private_mod.PrivateResult(
            "updated",
            {
                "target": "TARGET-UUID",
                "section": "Results",
                "paragraphId": "PARA-UUID",
                "token": "applenotes://showNote?identifier=TARGET-UUID&paragraphID=PARA-UUID",
            },
        ),
    )
    rc = cli.main(
        [
            "--json",
            "--private",
            "link-section",
            "SOURCE-UUID",
            "--to",
            "TARGET-UUID",
            "--heading",
            "Results",
        ]
    )
    assert rc == 0
    assert calls == [
        {
            "action": "add_section_link",
            "identifier": "SOURCE-UUID",
            "target": "TARGET-UUID",
            "heading": "Results",
        }
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "updated"
    assert out["section"] == "Results"
    assert out["paragraphId"] == "PARA-UUID"


def test_link_section_can_target_below_title_and_clear_existing(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload)
        or private_mod.PrivateResult("updated", {"section": "Results", "paragraphId": "PARA-UUID"}),
    )

    rc = cli.main(
        [
            "--json",
            "--private",
            "link-section",
            "SOURCE-UUID",
            "--heading",
            "Results",
            "--position",
            "below-title",
            "--clear-existing-section-links",
        ]
    )
    assert rc == 0
    assert calls == [
        {
            "action": "add_section_link",
            "identifier": "SOURCE-UUID",
            "target": "SOURCE-UUID",
            "heading": "Results",
            "position": "belowTitle",
            "clearExistingSectionLinks": True,
        }
    ]
    assert json.loads(capsys.readouterr().out)["paragraphId"] == "PARA-UUID"


SYNC_NUDGE_UUID = UUID("12345678-1234-5678-1234-567812345678")
SYNC_NUDGE_TITLE = "sync-nudge 12345678123456781234567812345678"


def _install_sync_nudge_store(monkeypatch, snapshots):
    class FakeStore:
        enters = 0

        def __enter__(self):
            index = min(type(self).enters, len(snapshots) - 1)
            type(self).enters += 1
            self.snapshot = snapshots[index]
            return self

        def __exit__(self, *args):
            return False

        def find_notes_by_exact_title(self, title, limit=2):
            assert title == SYNC_NUDGE_TITLE
            assert limit == 2
            return list(self.snapshot.get("active", []))

        def trash(self, limit=100):
            assert limit == cli.SYNC_NUDGE_TRASH_LIMIT
            return list(self.snapshot.get("trash", []))

    monkeypatch.setattr(cli, "NotesStore", FakeStore)
    return FakeStore


def test_sync_nudge_help_documents_verified_recoverable_cleanup(capsys):
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["sync-nudge", "--help"])
    assert exc_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "The note is never purged" in help_text
    assert "only once the note is seen in Recently Deleted" in help_text
    assert "may move that exact note to Recently Deleted through the private helper" in help_text


@pytest.mark.parametrize(
    "state",
    ["trashed", "active", "not_found", "ambiguous", "unverified"],
)
def test_sync_nudge_cleanup_shape_is_stable(state):
    payload = cli._sync_nudge_cleanup_payload(
        state,
        identifier="uuid-nudge",
        trash_method="public",
        private_fallback_attempted=True,
    )
    assert list(payload) == [
        "state",
        "trashVerified",
        "trashMethod",
        "identifier",
        "privateFallbackAttempted",
    ]
    assert payload["trashVerified"] is (state == "trashed")
    assert payload["trashMethod"] == ("public" if state == "trashed" else None)


def test_sync_nudge_verifies_public_delete_in_trash(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)

    def fake_create(title, body, folder, timeout):
        calls.append(("create", title, body, folder))
        return BridgeResult("ok", "created", {"automationId": "as-id-1", "via": "bridge"})

    def fake_delete(note_id, timeout):
        calls.append(("delete", note_id))
        return BridgeResult("ok", "deleted", {"via": "bridge"})

    monkeypatch.setattr(bridge_mod, "create_note", fake_create)
    monkeypatch.setattr(bridge_mod, "delete_note", fake_delete)
    _install_sync_nudge_store(
        monkeypatch,
        [{"trash": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-nudge"}]}],
    )
    monkeypatch.setattr(
        cli,
        "private_ready",
        lambda: pytest.fail("private fallback checked after public trash verification"),
    )

    rc = cli.main(["--json", "sync-nudge", "--wait", "0"])
    assert rc == 0
    assert calls == [
        ("create", SYNC_NUDGE_TITLE, ".", None),
        ("delete", "as-id-1"),
    ]
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "status": "nudged",
        "created": "as-id-1",
        "cleanup": {
            "state": "trashed",
            "trashVerified": True,
            "trashMethod": "public",
            "identifier": "uuid-nudge",
            "privateFallbackAttempted": False,
        },
        "warnings": [],
    }


def test_sync_nudge_fails_closed_when_create_returns_no_id(monkeypatch, capsys):
    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda *_args, **_kwargs: BridgeResult("ok", "created", {"via": "bridge"}),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda *_args, **_kwargs: pytest.fail("missing Automation ID reached delete"),
    )

    assert cli.main(["--json", "sync-nudge", "--wait", "0"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == "bridge_error"
    assert "returned no Automation ID" in payload["message"]


def test_sync_nudge_deletes_the_created_note_when_wait_is_interrupted(monkeypatch):
    deleted = []
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)
    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda *_args, **_kwargs: BridgeResult(
            "ok", "created", {"automationId": "as-id-cleanup", "via": "bridge"}
        ),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda note_id, timeout: deleted.append((note_id, timeout)),
    )
    _install_sync_nudge_store(
        monkeypatch,
        [{"trash": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-cleanup"}]}],
    )
    monkeypatch.setattr(
        cli.time,
        "sleep",
        lambda _seconds: (_ for _ in ()).throw(RuntimeError("interrupted")),
    )

    args = cli.build_parser().parse_args(["sync-nudge", "--wait", "1"])
    with pytest.raises(RuntimeError, match="interrupted"):
        cli.run_sync_nudge(args)
    assert deleted == [("as-id-cleanup", 12)]


def test_sync_nudge_uses_exact_uuid_private_fallback_for_active_orphan(
    monkeypatch, capsys
):
    private_calls = []
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)
    monkeypatch.setattr(cli, "SYNC_NUDGE_POLL_ATTEMPTS", 1)

    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda title, body, folder, timeout: BridgeResult("ok", "created", {"automationId": "as-id-2", "via": "bridge"}),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda note_id, timeout: BridgeResult("ok", "deleted", {"via": "bridge"}),
    )
    monkeypatch.setattr(cli, "private_ready", lambda: True)

    def fake_private_call(payload, timeout=30):
        private_calls.append((payload, timeout))
        return private_mod.PrivateResult("deleted", {"trashed": True})

    monkeypatch.setattr(private_mod, "private_call_result", fake_private_call)
    _install_sync_nudge_store(
        monkeypatch,
        [
            {"active": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-nudge"}]},
            {"trash": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-nudge"}]},
        ],
    )

    rc = cli.main(["--json", "sync-nudge", "--wait", "0"])
    assert rc == 0
    assert private_calls == [
        ({"action": "delete_note", "identifier": "uuid-nudge"}, 12)
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["cleanup"] == {
        "state": "trashed",
        "trashVerified": True,
        "trashMethod": "privateFallback",
        "identifier": "uuid-nudge",
        "privateFallbackAttempted": True,
    }
    assert out["warnings"] == []


def test_sync_nudge_private_fallback_failure_reports_active_orphan(
    monkeypatch, capsys
):
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)
    monkeypatch.setattr(cli, "SYNC_NUDGE_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda title, body, folder, timeout: BridgeResult(
            "ok", "created", {"automationId": "as-id-3", "via": "bridge"}
        ),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda note_id, timeout: BridgeResult("ok", "deleted", {"via": "bridge"}),
    )
    monkeypatch.setattr(cli, "private_ready", lambda: True)
    _install_sync_nudge_store(
        monkeypatch,
        [{"active": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-nudge"}]}],
    )
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: (_ for _ in ()).throw(
            private_mod.PrivateError("protected context unavailable")
        ),
    )

    rc = cli.main(["--json", "sync-nudge", "--wait", "0"])

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cleanup"] == {
        "state": "active",
        "trashVerified": False,
        "trashMethod": None,
        "identifier": "uuid-nudge",
        "privateFallbackAttempted": True,
    }
    assert out["warnings"] == [
        "sync-nudge private trash fallback failed: protected context unavailable",
        "sync-nudge temporary note remains active; delete it manually",
    ]


def test_sync_nudge_active_orphan_without_private_helper_is_honest(
    monkeypatch, capsys
):
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)
    monkeypatch.setattr(cli, "SYNC_NUDGE_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda *_args, **_kwargs: BridgeResult(
            "ok", "created", {"automationId": "as-id-active", "via": "bridge"}
        ),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda *_args, **_kwargs: BridgeResult("ok", "deleted", {"via": "bridge"}),
    )
    monkeypatch.setattr(cli, "private_ready", lambda: False)
    _install_sync_nudge_store(
        monkeypatch,
        [{"active": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-active"}]}],
    )

    assert cli.main(["--json", "sync-nudge", "--wait", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cleanup"] == {
        "state": "active",
        "trashVerified": False,
        "trashMethod": None,
        "identifier": "uuid-active",
        "privateFallbackAttempted": False,
    }
    assert out["warnings"] == [
        "sync-nudge temporary note remains active; delete it manually"
    ]


def test_sync_nudge_public_delete_error_can_still_verify_trash(monkeypatch, capsys):
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)
    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda *_args, **_kwargs: BridgeResult(
            "ok", "created", {"automationId": "as-id-timeout", "via": "bridge"}
        ),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            bridge_mod.BridgeError("Notes automation timed out after 1s")
        ),
    )
    _install_sync_nudge_store(
        monkeypatch,
        [{"trash": [{"title": SYNC_NUDGE_TITLE, "identifier": "uuid-timeout"}]}],
    )

    assert cli.main(["--json", "sync-nudge", "--wait", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cleanup"]["state"] == "trashed"
    assert out["cleanup"]["trashVerified"] is True
    assert out["warnings"] == [
        "sync-nudge public cleanup reported an error: Notes automation timed out after 1s"
    ]


def test_sync_nudge_refuses_private_fallback_for_ambiguous_title(
    monkeypatch, capsys
):
    monkeypatch.setattr(cli, "uuid4", lambda: SYNC_NUDGE_UUID)
    monkeypatch.setattr(cli, "SYNC_NUDGE_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(
        bridge_mod,
        "create_note",
        lambda *_args, **_kwargs: BridgeResult(
            "ok", "created", {"automationId": "as-id-ambiguous", "via": "bridge"}
        ),
    )
    monkeypatch.setattr(
        bridge_mod,
        "delete_note",
        lambda *_args, **_kwargs: BridgeResult("ok", "deleted", {"via": "bridge"}),
    )
    monkeypatch.setattr(
        cli,
        "private_ready",
        lambda: pytest.fail("ambiguous cleanup reached private fallback"),
    )
    _install_sync_nudge_store(
        monkeypatch,
        [
            {
                "active": [
                    {"title": SYNC_NUDGE_TITLE, "identifier": "uuid-one"},
                    {"title": SYNC_NUDGE_TITLE, "identifier": "uuid-two"},
                ]
            }
        ],
    )

    assert cli.main(["--json", "sync-nudge", "--wait", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cleanup"] == {
        "state": "ambiguous",
        "trashVerified": False,
        "trashMethod": None,
        "identifier": None,
        "privateFallbackAttempted": False,
    }
    assert "multiple notes" in out["warnings"][0]


def test_sync_push_restarts_notes_so_its_launch_full_sync_sweeps(monkeypatch, capsys):
    # Notes.app only sweeps eligible-but-unregistered objects during the full
    # sync it runs at launch, so restarting it is the one flush trigger an
    # unentitled caller has. Quit must go through Automation (clean termination),
    # never a signal.
    calls: list[list[str]] = []
    running = {"value": True}

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[:2] == ["/usr/bin/pgrep", "-x"]:
            result = _Result()
            result.returncode = 0 if running["value"] else 1
            return result
        if argv[0] == "/usr/bin/osascript":
            running["value"] = False
        if argv[0] == "/usr/bin/open":
            running["value"] = True
        return _Result()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)

    rc = cli.main(["--json", "sync-push"])
    assert rc == 0

    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "scheduled"
    assert out["sweepStarted"] is True
    assert out["uploadVerified"] is False
    assert out["notesWasRunning"] is True
    assert out["notesRestarted"] is True
    assert out["warnings"] == []

    programs = [argv[0] for argv in calls]
    assert "/usr/bin/osascript" in programs, "quit must go through Automation"
    assert "/usr/bin/open" in programs, "Notes.app must be relaunched"
    assert programs.index("/usr/bin/osascript") < programs.index("/usr/bin/open")
    # A signal-based kill would skip Notes' termination path and risk a save.
    assert not any("kill" in program for program in programs)


def test_sync_push_only_launches_when_notes_is_not_running(monkeypatch, capsys):
    calls: list[list[str]] = []
    running = {"value": False}

    class _Result:
        returncode = 1
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        result = _Result()
        if argv[:2] == ["/usr/bin/pgrep", "-x"]:
            result.returncode = 0 if running["value"] else 1
        if argv[0] == "/usr/bin/open":
            result.returncode = 0
            running["value"] = True
        return result

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)

    rc = cli.main(["--json", "sync-push"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "scheduled"
    assert out["sweepStarted"] is True
    assert out["uploadVerified"] is False
    assert out["notesWasRunning"] is False
    assert out["notesRestarted"] is False
    # Nothing to quit, so no Automation call at all.
    assert not any(argv[0] == "/usr/bin/osascript" for argv in calls)


LINK_TIMEOUT_NOTE = "00000000-0000-0000-0000-00000000000A"
RICH_LINK_TIMEOUT = private_mod.DEFAULT_TIMEOUT + private_mod.LINK_PREVIEW_BUDGET_SECONDS


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["compose", "--title", "Links", "--blocks", '[{"type":"link","url":"https://example.com"}]'],
            RICH_LINK_TIMEOUT,
        ),
        (
            [
                "compose",
                "--title",
                "Links",
                "--blocks",
                '[{"type":"link","url":"https://example.com","linkMode":"raw"}]',
            ],
            private_mod.DEFAULT_TIMEOUT,
        ),
        (["compose", "--title", "Plain", "--blocks", '["Hello"]'], private_mod.DEFAULT_TIMEOUT),
        (
            [
                "compose",
                "--title",
                "Links",
                "--blocks",
                '[{"type":"link","url":"https://example.com"}]',
                "--timeout",
                "120",
            ],
            120,
        ),
        (["link", "https://example.com", "--title", "Card"], RICH_LINK_TIMEOUT),
        (["link", "https://example.com", "--title", "Card", "--timeout", "120"], 120),
        (
            ["link", "https://example.com", "--id", LINK_TIMEOUT_NOTE, "--mode", "raw"],
            private_mod.DEFAULT_TIMEOUT,
        ),
    ],
    ids=[
        "compose-rich",
        "compose-raw",
        "compose-text",
        "compose-explicit",
        "link-rich",
        "link-explicit",
        "link-raw",
    ],
)
def test_rich_link_writes_leave_room_for_the_preview_fetch(argv, expected, monkeypatch, capsys):
    timeouts = []
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)

    def fake_call(payload, timeout=30):
        timeouts.append(timeout)
        return private_mod.PrivateResult("created", {"identifier": LINK_TIMEOUT_NOTE})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    assert cli.main(["--json", "--private", *argv]) == 0, capsys.readouterr()
    capsys.readouterr()
    assert timeouts == [expected]


def test_edit_with_a_rich_link_block_leaves_room_for_the_preview_fetch(monkeypatch, capsys):
    timeouts = []
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)

    def fake_call(payload, timeout=30):
        timeouts.append(timeout)
        return private_mod.PrivateResult("updated", {"identifier": LINK_TIMEOUT_NOTE})

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    base = [
        "--json",
        "--private",
        "edit",
        LINK_TIMEOUT_NOTE,
        "--insert-after",
        "Anchor",
        "--blocks",
        '[{"type":"link","url":"https://example.com"}]',
        "--if-revision",
        "revision-1",
    ]
    assert cli.main(base) == 0, capsys.readouterr()
    assert cli.main([*base, "--timeout", "120"]) == 0, capsys.readouterr()
    capsys.readouterr()
    assert timeouts == [RICH_LINK_TIMEOUT, 120]


def test_text_mode_dry_run_prints_the_values_the_apply_step_needs(monkeypatch, capsys):
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: private_mod.PrivateResult(
            "planned",
            {
                "identifier": LINK_TIMEOUT_NOTE,
                "revisionBefore": "rev-abc",
                "folderIdentifier": "folder-1",
                "attachmentSnapshotDigest": "digest-9",
                "guardRevisionBefore": "guard-2",
                "preview": {"before": "long"},
                "dryRun": True,
            },
        ),
    )
    rc = cli.main(
        [
            "--private",
            "--no-color",
            "edit",
            LINK_TIMEOUT_NOTE,
            "--old",
            "a",
            "--new",
            "b",
            "--dry-run",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert f"planned: {LINK_TIMEOUT_NOTE}" in out
    assert "revisionBefore: rev-abc" in out
    assert "folderIdentifier: folder-1" in out
    assert "attachmentSnapshotDigest: digest-9" in out
    assert "guardRevisionBefore: guard-2" in out
    assert "preview" not in out and "dryRun" not in out


@pytest.mark.parametrize(
    ("error", "hinted"),
    [
        (private_mod.PrivateError("killed", code="timeout", indeterminate=True), True),
        (
            private_mod.PrivateError(
                "verify failed", code="verification_failed", response={"committed": True}
            ),
            True,
        ),
        (private_mod.PrivateError("stale", code="revision_conflict"), False),
        (
            bridge_mod.BridgeError(
                "lost", code="bridge_error", response={"status": "error", "indeterminate": True}
            ),
            True,
        ),
        (bridge_mod.BridgeError("refused", code="invalid_request"), False),
    ],
    ids=["private-timeout", "private-committed", "private-refused", "bridge-lost", "bridge-refused"],
)
def test_text_mode_errors_say_when_a_write_may_have_landed(error, hinted, monkeypatch, capsys):
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)

    def fail(payload, timeout=30):
        raise error

    monkeypatch.setattr(private_mod, "private_call_result", fail)
    rc = cli.main(
        [
            "--private",
            "--no-color",
            "edit",
            LINK_TIMEOUT_NOTE,
            "--old",
            "a",
            "--new",
            "b",
            "--if-revision",
            "rev-abc",
        ]
    )
    err = capsys.readouterr().err
    assert rc == 1
    assert ("inspect the note before retrying" in err) is hinted


def test_add_table_refuses_object_cells_and_sends_cell_text(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda _enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload)
        or private_mod.PrivateResult("updated", {"identifier": LINK_TIMEOUT_NOTE}),
    )
    rc = cli.main(
        [
            "--json",
            "--private",
            "add-table",
            LINK_TIMEOUT_NOTE,
            "--rows",
            '[["Item","Meta"],["Milk",{"qty":2}]]',
        ]
    )
    refused = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert refused["code"] == "invalid_request"
    assert "cells must be scalar JSON values" in refused["message"]
    assert calls == []

    rc = cli.main(
        [
            "--json",
            "--private",
            "add-table",
            LINK_TIMEOUT_NOTE,
            "--rows",
            '[["Item","Count","Note"],["Milk",2,null]]',
        ]
    )
    capsys.readouterr()
    assert rc == 0
    assert calls[0]["rows"] == [["Item", "Count", "Note"], ["Milk", "2", ""]]


def test_check_by_index_refuses_when_the_item_text_changed(monkeypatch, capsys):
    # A widget saw [milk, eggs]; "butter" was added on top since, so index 1 is now "milk".
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)
    monkeypatch.setattr(
        private_mod,
        "private_call_result",
        lambda payload, timeout=30: calls.append(payload) or private_mod.PrivateResult(status="updated", data={}),
    )

    class Store:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_note(self, identifier):
            return {"blocks": [{"style": "title", "text": "Groceries"}] + [
                {"style": "checklist", "text": text, "checked": False} for text in ("butter", "milk", "eggs")
            ]}

    monkeypatch.setattr(cli, "NotesStore", Store)
    stale = ["--json", "--private", "check", "UUID", "--index", "1", "--expect-text", "eggs"]
    assert cli.main(stale) != 0
    assert "conflict" in capsys.readouterr().out
    assert calls == []

    assert cli.main(["--json", "--private", "check", "UUID", "--index", "2", "--expect-text", "eggs"]) == 0
    assert calls == [
        {"action": "set_checklist_item", "identifier": "UUID", "done": True, "index": 2, "expectText": "eggs"}
    ]

    # An index alone carries the text `show` numbered, so the helper can refuse another row.
    assert cli.main(["--json", "--private", "uncheck", "UUID", "--index", "1"]) == 0
    assert calls[1:] == [
        {"action": "set_checklist_item", "identifier": "UUID", "done": False, "index": 1, "expectText": "milk"}
    ]
    assert cli.main(["--json", "--private", "check", "UUID", "--index", "3"]) != 0
    assert len(calls) == 2

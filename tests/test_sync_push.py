"""sync-push --verify-folder: saved, adopted by Notes.app, and uploaded stay separate."""

import json

import pytest

from notesctl import cli


FOLDER_ID = "8F1B2C3D-0000-4000-8000-00000000AAAA"
NESTED_ID = "8F1B2C3D-0000-4000-8000-00000000BBBB"

FOLDERS = [
    {
        "identifier": FOLDER_ID,
        "name": "Agent Inbox",
        "kind": "folder",
        "parent": None,
        "account": "iCloud",
    },
    {
        "identifier": NESTED_ID,
        "name": "Drafts",
        "kind": "folder",
        "parent": "Agent Inbox",
        "account": "iCloud",
    },
    {
        "identifier": "8F1B2C3D-0000-4000-8000-00000000CCCC",
        "name": "Smart",
        "kind": "smartFolder",
        "parent": None,
        "account": "iCloud",
    },
]


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeStore:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def folders(self, include_deleted=False):
        return [dict(folder) for folder in FOLDERS]


@pytest.fixture
def notes_env(monkeypatch):
    """Fake pgrep/osascript/open so the test never touches the real Notes.app.

    ``counts`` is the "<flat>,<nested>" string the verification script returns;
    ``calls`` records every subprocess argv in order.
    """
    state = {"running": True, "counts": "0,0", "calls": []}

    def fake_run(argv, **kwargs):
        state["calls"].append(list(argv))
        if argv[:2] == ["/usr/bin/pgrep", "-x"]:
            return _Result(0 if state["running"] else 1)
        if argv[0] == "/usr/bin/osascript":
            if argv[2].endswith("to quit"):
                state["running"] = False
                return _Result()
            return _Result(stdout=state["counts"] + "\n")
        if argv[0] == "/usr/bin/open":
            state["running"] = True
            return _Result()
        raise AssertionError(f"unexpected subprocess: {argv}")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(cli, "NotesStore", _FakeStore)
    return state


def _verify_scripts(state):
    return [
        argv[2]
        for argv in state["calls"]
        if argv[0] == "/usr/bin/osascript" and not argv[2].endswith("to quit")
    ]


def test_adopted_folder_reports_scheduled_with_separate_states(notes_env, capsys):
    notes_env["counts"] = "1,0"

    rc = cli.main(["--json", "sync-push", "--verify-folder", FOLDER_ID])
    assert rc == 0

    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "scheduled"
    assert out["sweepStarted"] is True
    assert out["uploadVerified"] is False
    assert out["notesWasRunning"] is True
    assert out["notesRestarted"] is True
    assert out["warnings"] == []
    assert out["folderVerification"] == [
        {
            "identifier": FOLDER_ID,
            "name": "Agent Inbox",
            "account": "iCloud",
            "parent": None,
            "saved": True,
            "adoptedByNotes": True,
            "parentVerified": None,
            "uploadVerified": False,
        }
    ]

    # Verification runs only after the relaunch, never before the quit.
    programs = [argv[0] for argv in notes_env["calls"]]
    quit_index = next(
        i for i, argv in enumerate(notes_env["calls"]) if argv[0] == "/usr/bin/osascript"
    )
    open_index = programs.index("/usr/bin/open")
    verify_indexes = [
        i
        for i, argv in enumerate(notes_env["calls"])
        if argv[0] == "/usr/bin/osascript" and not argv[2].endswith("to quit")
    ]
    assert quit_index < open_index < min(verify_indexes)


def test_folder_not_adopted_after_timeout_fails_verification(notes_env, capsys):
    notes_env["counts"] = "0,0"

    rc = cli.main(["--json", "sync-push", "--timeout", "3", "--verify-folder", FOLDER_ID])
    assert rc == 1

    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "verification_failed"
    assert out["sweepStarted"] is True
    assert out["uploadVerified"] is False
    entry = out["folderVerification"][0]
    assert entry["saved"] is True
    assert entry["adoptedByNotes"] is False
    assert entry["uploadVerified"] is False
    assert len(out["warnings"]) == 1
    assert "Agent Inbox" in out["warnings"][0]
    assert FOLDER_ID in out["warnings"][0]
    # Polled repeatedly (2 attempts per second) instead of giving up at once.
    assert len(_verify_scripts(notes_env)) == 6


def test_unknown_identifier_fails_before_notes_is_quit(notes_env, capsys):
    rc = cli.main(["--json", "sync-push", "--verify-folder", "NOPE-0000"])
    assert rc == 1

    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "error"
    assert out["code"] == "invalid_request"
    assert "NOPE-0000" in out["message"]
    assert not any(argv[0] == "/usr/bin/osascript" for argv in notes_env["calls"])
    assert not any(argv[0] == "/usr/bin/open" for argv in notes_env["calls"])


def test_smart_folder_identifier_is_not_an_active_folder(notes_env, capsys):
    rc = cli.main(["--json", "sync-push", "--verify-folder", "8F1B2C3D-0000-4000-8000-00000000CCCC"])
    assert rc == 1
    assert json.loads(capsys.readouterr().out)["code"] == "invalid_request"
    assert not any(argv[0] == "/usr/bin/osascript" for argv in notes_env["calls"])


def test_nested_folder_reports_parent_verification(notes_env, capsys):
    notes_env["counts"] = "1,1"

    rc = cli.main(["--json", "sync-push", "--verify-folder", NESTED_ID])
    assert rc == 0
    entry = json.loads(capsys.readouterr().out)["folderVerification"][0]
    assert entry["parent"] == "Agent Inbox"
    assert entry["adoptedByNotes"] is True
    assert entry["parentVerified"] is True

    script = _verify_scripts(notes_env)[0]
    assert 'whose name is "Agent Inbox"' in script
    assert "every folder of parentFolder" in script


def test_nested_folder_adopted_but_parent_unverified_says_so(notes_env, capsys):
    notes_env["counts"] = "1,0"

    rc = cli.main(["sync-push", "--no-color", "--verify-folder", NESTED_ID])
    assert rc == 0
    captured = capsys.readouterr()
    assert "parent placement not verified" in captured.out


def test_applescript_literal_escapes_quotes_and_backslashes():
    literal = cli._applescript_string_literal('Q4 "Plans" \\ Backup')
    assert literal == '"Q4 \\"Plans\\" \\\\ Backup"'
    # Slashes and non-ASCII pass through, like the Swift bridge's helper.
    assert cli._applescript_string_literal("a/b é") == '"a/b é"'

    script = cli._verify_folder_script('Q4 "Plans" \\ Backup', "iCloud", None)
    assert 'tell application id "com.apple.Notes"' in script
    assert "considering case" in script
    assert 'whose name is "Q4 \\"Plans\\" \\\\ Backup"' in script
    assert 'first account whose name is "iCloud"' in script


def test_text_mode_prints_one_line_per_folder(notes_env, capsys):
    notes_env["counts"] = "1,0"

    rc = cli.main(
        ["sync-push", "--no-color", "--verify-folder", FOLDER_ID, "--verify-folder", NESTED_ID]
    )
    assert rc == 0

    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0] == "Restarted Notes.app and started its launch-time sync sweep."
    assert lines[1] == "Upload is not verified; verify the change on another device."
    folder_lines = [line for line in lines if line.startswith("Folder ")]
    assert len(folder_lines) == 2
    assert folder_lines[0] == (
        f"Folder 'Agent Inbox' ({FOLDER_ID}) in account 'iCloud': "
        "saved locally, adopted by Notes.app, upload not verified"
    )
    assert folder_lines[1].startswith(f"Folder 'Drafts' ({NESTED_ID}) in account 'iCloud' under 'Agent Inbox':")
    assert captured.err == ""


def test_text_mode_warns_when_not_adopted(notes_env, capsys):
    notes_env["counts"] = "0,0"

    rc = cli.main(["sync-push", "--no-color", "--timeout", "1", "--verify-folder", FOLDER_ID])
    assert rc == 1

    captured = capsys.readouterr()
    assert "NOT adopted by Notes.app" in captured.out
    assert captured.err.startswith("warning: folder 'Agent Inbox'")


def test_plain_sync_push_payload_is_unchanged(notes_env, capsys):
    rc = cli.main(["--json", "sync-push"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "status": "scheduled",
        "sweepStarted": True,
        "uploadVerified": False,
        "notesWasRunning": True,
        "notesRestarted": True,
        "warnings": [],
    }
    assert _verify_scripts(notes_env) == []

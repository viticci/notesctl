from __future__ import annotations

import plistlib
import subprocess

from notesctl import launch_agents


def test_bootstrap_waits_for_a_booted_out_job_to_leave_launchd(tmp_path, monkeypatch):
    plist = tmp_path / "net.macstories.notesctl.editor.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    # launchd can keep listing a job for a moment after bootout returns. A
    # bootstrap in that window fails, which is why install.sh waits too.
    state = {"lingering_prints": 0, "commands": []}

    def fake_run(command, **_kwargs):
        verb = command[1]
        state["commands"].append(verb)
        returncode = 0
        stderr = ""
        if verb == "bootout":
            state["lingering_prints"] = 3
        elif verb == "print":
            if state["lingering_prints"]:
                state["lingering_prints"] -= 1
            else:
                returncode = 113
        elif verb == "bootstrap" and state["lingering_prints"]:
            returncode = 5
            stderr = "Bootstrap failed: 5: Input/output error"
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    monkeypatch.setattr(launch_agents.subprocess, "run", fake_run)
    monkeypatch.setattr(launch_agents.time, "sleep", lambda _seconds: None)

    launch_agents.bootstrap("net.macstories.notesctl.editor", plist)

    assert state["commands"][0] == "bootout"
    assert state["commands"][-1] == "bootstrap"


def test_a_job_loaded_from_another_plist_is_foreign_not_ours(tmp_path, monkeypatch):
    label = "net.macstories.notesctl.editor"
    plist = tmp_path / f"{label}.plist"
    plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/scratch/bin/notesctl-editor"]}))
    record = {"text": None}

    def fake_run(command, **_kwargs):
        text = record["text"]
        return subprocess.CompletedProcess(command, 113 if text is None else 0, text or "", "")

    monkeypatch.setattr(launch_agents.subprocess, "run", fake_run)

    # No job under the label: nothing to own, nothing foreign.
    assert not launch_agents.is_loaded(label, plist)
    assert launch_agents.foreign_record(label, plist) is None

    record["text"] = f"path = {plist}\nprogram = /scratch/bin/notesctl-editor\n"
    assert launch_agents.is_loaded(label, plist)
    assert launch_agents.foreign_record(label, plist) is None

    record["text"] = "path = /installed/editor.plist\nprogram = /installed/bin/notesctl-editor\n"
    assert not launch_agents.is_loaded(label, plist)
    assert launch_agents.foreign_record(label, plist) == record["text"]

    # A longer path that starts with ours belongs to someone else.
    record["text"] = f"path = {plist}.other\nprogram = /scratch/bin/notesctl-editor-other\n"
    assert not launch_agents.is_loaded(label, plist)
    assert launch_agents.foreign_record(label, plist) == record["text"]


def test_a_record_watches_a_marker_by_any_spelling_of_its_path(tmp_path):
    support = tmp_path / "support"
    support.mkdir()
    marker = support / "editor-active"
    marker.write_text("")
    (tmp_path / "same-support").symlink_to(support)
    spellings = [tmp_path / "same-support/editor-active"]
    # A case-insensitive disk reaches the same file through other capitals.
    if (tmp_path / "SUPPORT").exists():
        spellings.append(tmp_path / "SUPPORT/editor-active")

    for spelling in spellings:
        assert launch_agents.record_watches(f'"PathState" => {{\n\t"{spelling}" => true\n}}\n', marker)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "editor-active").write_text("")
    assert not launch_agents.record_watches(f'\t"{spellings[0]}" => true\n', other / "editor-active")

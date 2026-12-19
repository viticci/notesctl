#!/usr/bin/env python3
"""Manual live smoke test for NotesCTL.

This maintainer harness intentionally imports NotesCTL's direct library surface
and bypasses the installed Capability Host. Run it ONLY on a Mac where this
process has Full Disk Access and, for writes, Notes Automation. It exercises
real reads and, with --write, a guarded create/delete round-trip on a throwaway
note. Use scripts/installed_smoke.py to test the normal hosted CLI route.

    python3 scripts/live_smoke.py            # read-only probes
    python3 scripts/live_smoke.py --write    # also create + delete a test note

Never run this in CI; it touches the real Notes store and can sync via iCloud.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from notesctl import private as private_mod  # noqa: E402
from notesctl.bridge import create_note, delete_note  # noqa: E402
from notesctl.doctor import run_doctor  # noqa: E402
from notesctl.store import NotesStore, NotesStoreError  # noqa: E402


def _line(label: str, value: object) -> None:
    print(f"  {label}: {value}")


def read_probes() -> bool:
    print("Reads:")
    try:
        with NotesStore() as store:
            folders = store.folders()
            notes = store.notes(limit=5)
            tags = store.tags()
            _line("folders", len(folders))
            _line("recent notes sampled", len(notes))
            _line("pinned", len(store.pinned()))
            _line("tags", len(tags))
            _line("stats", store.stats())
        return True
    except NotesStoreError as exc:
        _line("ERROR", exc)
        print("  -> This direct harness bypasses Capability Host; grant this process FDA or use scripts/installed_smoke.py.")
        return False


def capability_probe() -> None:
    print("Deep write capability:")
    caps = private_mod.capabilities()
    for key, value in caps.items():
        _line(key, value)


def _wait_for_exact_title(title: str, expected_count: int, timeout: float = 10) -> list[dict]:
    """Wait for Notes.app's asynchronous write to reach the SQLite read surface."""
    deadline = time.monotonic() + timeout
    matches: list[dict] = []
    while True:
        with NotesStore() as store:
            matches = store.find_notes_by_exact_title(title, limit=2)
        if len(matches) == expected_count or time.monotonic() >= deadline:
            return matches
        time.sleep(0.5)


def write_round_trip() -> None:
    print("Write round-trip (create -> read back -> delete via bridge):")
    # Notes.app truncates long Automation-created titles. Keep this unique title
    # short so exact readback also proves that cleanup targets the same note.
    title = f"NotesCTL smoke {uuid4().hex[:16]}"
    note_id = None
    try:
        res = create_note(title, "Created by scripts/live_smoke.py")
        note_id = res.data.get("automationId")
        if not note_id:
            raise RuntimeError("bridge create returned no Automation ID")
        _line("created", note_id)

        # Notes.app commits Automation writes asynchronously. Prove that the
        # new note reaches the same read surface users and agents consume.
        matches = _wait_for_exact_title(title, 1)
        if len(matches) != 1:
            raise RuntimeError(
                f"created note did not become uniquely readable within 10s (matches: {len(matches)})"
            )
        _line("read back", matches[0].get("identifier") or matches[0].get("id"))
    finally:
        if note_id:
            delete_note(note_id)
            _line("deleted", note_id)
            matches = _wait_for_exact_title(title, 0)
            if matches:
                raise RuntimeError(
                    "deleted note remained on the active read surface after 10s "
                    f"(matches: {len(matches)}, Automation ID: {note_id})"
                )


def main() -> int:
    parser = argparse.ArgumentParser(description="NotesCTL live smoke test")
    parser.add_argument("--write", action="store_true", help="Also run a create/delete round-trip")
    args = parser.parse_args()

    doctor = run_doctor()
    print(f"Doctor status: {doctor['status']}")

    ok = read_probes()
    capability_probe()
    if args.write:
        if not ok:
            print("Skipping writes because reads failed.")
            return 1
        write_round_trip()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

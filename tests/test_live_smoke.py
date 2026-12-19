from types import SimpleNamespace

import pytest

from scripts import live_smoke


class _Store:
    match_sets: list[list[dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def find_notes_by_exact_title(self, _title, limit=2):
        assert limit == 2
        if len(self.match_sets) > 1:
            return self.match_sets.pop(0)
        return self.match_sets[0]


def test_write_round_trip_reads_back_and_always_deletes(monkeypatch):
    deleted = []
    created = []
    _Store.match_sets = [[{"identifier": "NOTE-UUID"}], []]
    monkeypatch.setattr(
        live_smoke,
        "create_note",
        lambda title, body: created.append((title, body))
        or SimpleNamespace(data={"automationId": "AUTO-ID"}),
    )
    monkeypatch.setattr(live_smoke, "NotesStore", _Store)
    monkeypatch.setattr(live_smoke, "delete_note", lambda note_id: deleted.append(note_id))

    live_smoke.write_round_trip()

    assert deleted == ["AUTO-ID"]
    assert created[0][0].startswith("NotesCTL smoke ")
    assert len(created[0][0]) <= 32


def test_write_round_trip_deletes_when_readback_fails(monkeypatch):
    deleted = []
    _Store.match_sets = [[], []]
    ticks = iter((0.0, 0.0, 11.0, 11.0))
    monkeypatch.setattr(
        live_smoke, "create_note", lambda *_args, **_kwargs: SimpleNamespace(data={"automationId": "AUTO-ID"})
    )
    monkeypatch.setattr(live_smoke, "NotesStore", _Store)
    monkeypatch.setattr(live_smoke.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(live_smoke, "delete_note", lambda note_id: deleted.append(note_id))

    with pytest.raises(RuntimeError, match="did not become uniquely readable"):
        live_smoke.write_round_trip()

    assert deleted == ["AUTO-ID"]


def test_write_round_trip_fails_when_delete_never_reaches_read_surface(monkeypatch):
    _Store.match_sets = [
        [{"identifier": "NOTE-UUID"}],
        [{"identifier": "NOTE-UUID"}],
    ]
    ticks = iter((0.0, 0.0, 0.0, 11.0))
    monkeypatch.setattr(
        live_smoke,
        "create_note",
        lambda *_args, **_kwargs: SimpleNamespace(data={"automationId": "AUTO-ID"}),
    )
    monkeypatch.setattr(live_smoke, "NotesStore", _Store)
    monkeypatch.setattr(live_smoke, "delete_note", lambda _note_id: None)
    monkeypatch.setattr(live_smoke.time, "monotonic", lambda: next(ticks))

    with pytest.raises(RuntimeError, match="remained on the active read surface"):
        live_smoke.write_round_trip()

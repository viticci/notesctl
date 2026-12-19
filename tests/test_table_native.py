"""Native table routing: add_table reaches the helper's ICTable CRDT path."""

from __future__ import annotations

import json

import pytest

from notesctl import cli
from notesctl import private as private_mod


@pytest.fixture(autouse=True)
def clear_probe_cache():
    private_mod.reset_probe_cache()
    yield
    private_mod.reset_probe_cache()


def test_add_table_cli_routes_rows_to_native_helper(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(private_mod, "require_private", lambda enabled: None)

    def fake_call(payload, timeout=30):
        calls.append(payload)
        return private_mod.PrivateResult(
            "updated",
            {
                "identifier": "note-1",
                "attachmentIdentifier": "ATT-1",
                "rowCount": 2,
                "columnCount": 2,
                "cellsWritten": True,
            },
        )

    monkeypatch.setattr(private_mod, "private_call_result", fake_call)
    rc = cli.main(["--json", "--private", "add-table", "note-1", "--rows", '[["A","B"],["1","2"]]'])
    assert rc == 0
    assert calls == [{"action": "add_table", "identifier": "note-1", "rows": [["A", "B"], ["1", "2"]]}]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "updated"
    assert out["cellsWritten"] is True
    assert out["rowCount"] == 2

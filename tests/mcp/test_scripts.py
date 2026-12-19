"""The installed MCP smoke script reports a missing server cleanly."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_mcp_smoke_json_exits_cleanly_when_the_server_is_missing(tmp_path: Path, mcp_env: dict[str, str]) -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "mcp_smoke.py"), "--json", "--bin", str(tmp_path / "missing-notesctl")],
        check=False,
        capture_output=True,
        text=True,
        env=mcp_env,
        cwd=str(ROOT),
        timeout=20,
    )
    assert completed.returncode != 0
    assert "Traceback" not in completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["status"] == "error" and "not installed" in payload["message"]


def _hermes_manifest():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import hermes_manifest_check
    finally:
        sys.path.pop(0)
    return hermes_manifest_check


def test_hermes_manifest_pins_this_release_and_a_read_only_default_surface() -> None:
    from notesctl import VERSION
    from notesctl.mcp.catalog import TOOLS_BY_NAME

    manifest = _hermes_manifest().load_manifest()
    assert manifest["name"] == "notesctl" and manifest["manifest_version"] == "1"
    assert manifest["type"] == "stdio" and manifest["command"] == "~/.local/bin/notesctl"
    assert manifest["args"] == ["mcp", "serve", "--client", "hermes"]
    # Move the pin with each release, after scripts/hermes_manifest_check.py passes on the installed build.
    assert manifest["version"] == VERSION
    enabled = manifest["default_enabled"]
    assert enabled and len(set(enabled)) == len(enabled)
    for name in enabled:
        assert TOOLS_BY_NAME[name].read_only and not name.startswith("notesctl_preview_"), name


def test_hermes_manifest_check_accepts_the_source_server(tmp_path: Path, mcp_env: dict[str, str]) -> None:
    launcher = tmp_path / "notesctl"
    launcher.write_text(f"#!/bin/sh\nexec {sys.executable} -m notesctl \"$@\"\n", encoding="utf-8")
    launcher.chmod(0o755)
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "hermes_manifest_check.py"), "--json", "--bin", str(launcher)],
        check=False, capture_output=True, text=True, env={**mcp_env, "PYTHONPATH": str(ROOT)}, cwd=str(ROOT), timeout=60,
    )
    report = json.loads(completed.stdout)
    assert completed.returncode == 0, report
    assert report["problems"] == [] and report["toolCount"] == 36


def test_mcp_smoke_never_writes_next_to_a_supplied_store(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("notesctl_smoke_store_env", ROOT / "scripts/mcp_smoke.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    # A supplied store may be the live one inside Notes' group container: only the store is used.
    container = tmp_path / "group.com.apple.notes"
    container.mkdir()
    store = container / "NoteStore.sqlite"
    store.write_bytes(b"")
    env, used = smoke.isolate_store_env({"NOTESCTL_STORE_PATH": str(store)})
    assert used == store and sorted(item.name for item in container.iterdir()) == ["NoteStore.sqlite"]
    assert not Path(env["HOME"]).is_relative_to(container)


def test_mcp_smoke_rejects_stale_catalog_with_the_same_version() -> None:
    import copy
    import importlib.util

    import pytest

    from notesctl import VERSION
    from notesctl.mcp.catalog import TOOLS

    spec = importlib.util.spec_from_file_location("notesctl_smoke_under_test", ROOT / "scripts/mcp_smoke.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    tools = [tool.descriptor() for tool in TOOLS]
    for era in (smoke.LEGACY_PROTOCOL_VERSION, smoke.MODERN_PROTOCOL_VERSION):
        smoke._verify_catalog({"version": VERSION}, tools, era)
        with pytest.raises(smoke.SmokeError, match="server version differs"):
            smoke._verify_catalog({"version": "0.0.0"}, tools, era)
        with pytest.raises(smoke.SmokeError, match="tool catalog differs"):
            smoke._verify_catalog({"version": VERSION}, tools[:-1], era)
        changed = copy.deepcopy(tools)
        changed[0]["inputSchema"]["properties"]["obsolete"] = {"type": "string"}
        with pytest.raises(smoke.SmokeError, match="inputSchema differs"):
            smoke._verify_catalog({"version": VERSION}, changed, era)

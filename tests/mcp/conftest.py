"""Fixtures for the NotesCTL MCP tests.

Every test runs against an isolated HOME, preferences file, and a synthetic
NoteStore; the live Apple Notes database is never opened. Widget tests keep
the real HOME so Chrome can use its profile.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from notesctl.store import NotesStore
from tests.fixtures import build_basic_store
from tests.mcp.client import ALL_PROTOCOL_VERSIONS, StdioMCPClient
from tests.mcp.contract import mcp_serve_argv

CHROME_PATH = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mcp_widget: MCP widget tests that need a local Chrome binary")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if CHROME_PATH.exists():
        return
    skip_chrome = pytest.mark.skip(reason="Chrome is not installed; skip MCP widget tests")
    for item in items:
        if item.get_closest_marker("mcp_widget") is not None:
            item.add_marker(skip_chrome)


@pytest.fixture(scope="session")
def mcp_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    home = tmp_path_factory.mktemp("mcp-home")
    (home / "Library" / "Application Support" / "NotesCTL").mkdir(parents=True)
    return home


@pytest.fixture(scope="session")
def mcp_store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_basic_store(tmp_path_factory.mktemp("mcp-store") / "NoteStore.sqlite")


@pytest.fixture(scope="session")
def mcp_preferences(mcp_home: Path) -> Path:
    path = mcp_home / "Library" / "Application Support" / "NotesCTL" / "preferences.json"
    path.write_text("{}\n", encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture(scope="session")
def mcp_note_refs(mcp_store: Path) -> dict[str, str]:
    with NotesStore(mcp_store) as store:
        notes = store.notes(limit=100)
    welcome = next(note for note in notes if note["title"] == "Welcome")
    return {
        "id": str(welcome["id"]),
        "identifier": str(welcome["identifier"] or welcome["id"]),
        "title": str(welcome["title"]),
    }


@pytest.fixture(scope="session")
def mcp_env(mcp_home: Path, mcp_store: Path, mcp_preferences: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(mcp_home)
    env["NOTESCTL_STORE_PATH"] = str(mcp_store)
    env["NOTESCTL_PREFERENCES"] = str(mcp_preferences)
    env["NOTESCTL_CAPABILITY_HOST"] = "direct"
    env["PYTHONUNBUFFERED"] = "1"
    for key in ("NOTESCTL_STORE_DIR", "NOTESCTL_READ_BROKER_SOCKET"):
        env.pop(key, None)
    return env


@pytest.fixture(autouse=True)
def isolate_mcp_process_env(
    request: pytest.FixtureRequest,
    mcp_home: Path,
    mcp_store: Path,
    mcp_preferences: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(mcp_store))
    monkeypatch.setenv("NOTESCTL_PREFERENCES", str(mcp_preferences))
    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST", "direct")
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    if request.node.get_closest_marker("mcp_widget") is None:
        monkeypatch.setenv("HOME", str(mcp_home))


@pytest.fixture(scope="session")
def live_mcp_clients(mcp_env: dict[str, str]):
    """One spawned `notesctl mcp serve` per protocol version, handshaken and ready."""

    clients: dict[str, StdioMCPClient] = {}
    try:
        for version in ALL_PROTOCOL_VERSIONS:
            client = StdioMCPClient(mcp_serve_argv(), env=mcp_env, protocol_version=version, default_timeout=12.0)
            client.start()
            client.handshake(timeout=8.0)
            clients[version] = client
        yield clients
    finally:
        for client in clients.values():
            client.close()

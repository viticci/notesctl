import socket
import sys
import threading
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from notesctl import tailnet  # noqa: E402
from tests.fixtures import build_basic_store  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_tailscale(monkeypatch):
    """Keep the suite away from the developer's own tailnet.

    Serve teardown is best effort by design, so an unpatched test would happily
    run `tailscale serve ... off` against real routes on a maintainer's Mac.
    Tests that exercise Serve patch this back to a fake binary themselves; a
    patch inside the test body runs after this fixture and wins.
    """

    monkeypatch.setattr(tailnet, "tailscale_path", lambda: None)


@pytest.fixture(autouse=True)
def isolated_preferences(tmp_path_factory, monkeypatch):
    """Never read or write the developer's real preferences file."""

    monkeypatch.setenv(
        "NOTESCTL_PREFERENCES",
        str(tmp_path_factory.getbasetemp() / "preferences" / uuid4().hex / "preferences.json"),
    )


@pytest.fixture(autouse=True)
def isolate_installed_capability_host(monkeypatch):
    """Keep unit tests from dispatching into the developer's live Notes host."""

    monkeypatch.setenv("NOTESCTL_CAPABILITY_HOST", "direct")


@pytest.fixture(autouse=True)
def default_claude_profile(monkeypatch):
    """Ignore the Claude Code profile of whoever (or whatever agent) runs the suite."""

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.fixture
def basic_store(tmp_path, monkeypatch):
    path = build_basic_store(tmp_path / "NoteStore.sqlite")
    monkeypatch.setenv("NOTESCTL_STORE_PATH", str(path))
    monkeypatch.delenv("NOTESCTL_STORE_DIR", raising=False)
    return path


@pytest.fixture
def banner_port():
    """A local port whose listener answers one connection with an SSH banner, not HTTP."""

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def answer_with_a_banner():
            connection, _address = listener.accept()
            with connection:
                connection.recv(1024)
                connection.sendall(b"SSH-2.0-OpenSSH_9.8\r\n")

        thread = threading.Thread(target=answer_with_a_banner, daemon=True)
        thread.start()
        yield listener.getsockname()[1]
        thread.join(timeout=5)

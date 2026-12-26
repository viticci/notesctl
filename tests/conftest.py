import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The whole suite runs in a home of its own, with no installed NotesCTL on PATH,
# so nothing here can find or change the one its developer uses. uv keeps its
# downloads, which some builds need.
_HOME = Path.home()
os.environ.setdefault("UV_CACHE_DIR", str(_HOME / ".cache/uv"))
os.environ.setdefault("UV_PYTHON_INSTALL_DIR", str(_HOME / ".local/share/uv/python"))
SUITE_HOME = Path(tempfile.mkdtemp(prefix="notesctl-suite-home-")).resolve()
(SUITE_HOME / "Library/Preferences").mkdir(parents=True)  # macOS keeps the keychain search list there
os.environ["HOME"] = str(SUITE_HOME)
os.environ["PATH"] = os.pathsep.join(
    folder for folder in os.environ.get("PATH", "").split(os.pathsep)
    if folder and not os.path.lexists(os.path.join(folder, "notesctl"))
)
for _name in ("ZDOTDIR", "PREFIX", "NOTESCTL_BIN_DIR", "NOTESCTL_LIB_DIR", "NOTESCTL_APP_DIR", "NOTESCTL_LAUNCH_AGENT_DIR"):
    os.environ.pop(_name, None)

from notesctl import tailnet  # noqa: E402
from tests.fixtures import build_basic_store  # noqa: E402


def pytest_unconfigure() -> None:
    shutil.rmtree(SUITE_HOME, ignore_errors=True)


def _refuse_a_real_install(command, env) -> None:
    """Raise when an install or uninstall script would write outside the temporary folder."""

    words = [command] if isinstance(command, (str, os.PathLike)) else list(command)
    if not any(os.fsdecode(word).endswith("install.sh") for word in words):
        return
    env = os.environ if env is None else env
    temporary = [os.path.realpath(folder) for folder in (tempfile.gettempdir(), "/tmp")]
    for name in ("HOME", "ZDOTDIR", "PREFIX", "NOTESCTL_BIN_DIR", "NOTESCTL_LIB_DIR", "NOTESCTL_APP_DIR", "NOTESCTL_LAUNCH_AGENT_DIR"):
        value = env.get(name)
        if value and not any(os.path.realpath(value).startswith(folder + os.sep) for folder in temporary):
            raise RuntimeError(f"A test would install into {name}={value}, which is not a temporary folder")


@pytest.fixture(autouse=True)
def no_real_install(monkeypatch):
    start = subprocess.Popen.__init__

    def guarded(self, args, *rest, **options):
        _refuse_a_real_install(args, options.get("env"))
        start(self, args, *rest, **options)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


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

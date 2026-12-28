"""Plain ./install.sh downloads the signed release. No test here uses the network."""

import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_release_surface import ROOT, VERSION, _executable, _prebuilt_env, build_local_installer


@pytest.fixture(scope="module")
def installer(tmp_path_factory) -> Path:
    return build_local_installer(tmp_path_factory)


@pytest.fixture
def checkout(tmp_path, installer):
    """A checkout whose download step calls stand-ins for curl, codesign, and hdiutil."""

    env, home, _state = _prebuilt_env(tmp_path, ())
    env["NOTESCTL_SKIP_LAUNCHSERVICES"] = "1"
    env["NOTESCTL_TEST_LOGIN_SHELL"] = "/bin/zsh"
    for name in ("NOTESCTL_CAPABILITY_PYTHON", "NOTESCTL_CODESIGN_IDENTITY", "NOTESCTL_SIGNING_DIRECTORY"):
        env.pop(name, None)
    folder, tools, temporary = tmp_path / "checkout", tmp_path / "tools", tmp_path / "temporary"
    for path in (folder / "scripts", tools, temporary):
        path.mkdir(parents=True)
    env["TMPDIR"] = str(temporary)
    shutil.copy(ROOT / "install.sh", folder)
    script = (ROOT / "scripts/download_release.sh").read_text(encoding="utf-8")
    for name in ("curl", "codesign", "hdiutil"):
        assert f"/usr/bin/{name}" in script
        script = script.replace(f"/usr/bin/{name}", str(tools / name))
    # The test installer is signed on this Mac, not notarized.
    assert '"$MOUNT/Install NotesCTL.app"' in script
    script = script.replace('"$MOUNT/Install NotesCTL.app"', '"$MOUNT/Install NotesCTL.app" --allow-local-build')
    _executable(folder / "scripts/download_release.sh", script)
    _executable(tools / "curl", f'#!/bin/sh\necho "$@" >> {tools}/log\nfor last; do :; done\necho image > "$last"\n')
    _executable(tools / "codesign", "#!/bin/sh\n")
    _executable(
        tools / "hdiutil",
        f'#!/bin/sh\necho "hdiutil $1" >> {tools}/log\n[ "$1" = attach ] || exit 0\n'
        f'while [ "$1" != -mountpoint ]; do shift; done\n/usr/bin/ditto "{installer}" "$2/Install NotesCTL.app"\n',
    )

    def install(*arguments, **settings):
        return subprocess.run(
            ["/bin/sh", str(folder / "install.sh"), *arguments],
            capture_output=True, text=True, env={**env, **settings}, timeout=120,
        )

    install.folder, install.tools, install.temporary, install.env, install.home = folder, tools, temporary, env, home
    return install


def log(checkout) -> str:
    path = checkout.tools / "log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_plain_install_downloads_and_installs_the_release(checkout):
    result = checkout("--add-to-path")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "https://github.com/viticci/notesctl/releases/latest/download/NotesCTL-arm64.dmg" in log(checkout)
    private = checkout.home / "Library/Application Support/NotesCTL/Client"
    assert f'VERSION = "{VERSION}"' in (private / "notesctl/__init__.py").read_text(encoding="utf-8")
    assert (checkout.home / ".zprofile").exists(), "options reach the release's own installer"
    assert log(checkout).endswith("hdiutil detach\n") and list(checkout.temporary.iterdir()) == []


@pytest.mark.parametrize(
    ("tool", "code"),
    [("curl", "download_failed"), ("codesign", "download_signature"), ("hdiutil", "download_unreadable")],
)
def test_a_bad_download_installs_nothing(checkout, tool, code):
    _executable(checkout.tools / tool, "#!/bin/sh\nexit 1\n")
    result = checkout(NOTESCTL_PROGRESS="1")

    assert result.returncode == 1
    assert [line.split()[2] for line in result.stdout.splitlines() if line.startswith("@@notesctl")] == [code]
    assert "nothing was installed" in result.stderr
    assert "attach" not in log(checkout), "macOS opens only an image that NotesCTL's publisher signed"
    assert not (checkout.home / ".local").exists() and list(checkout.temporary.iterdir()) == []


def test_a_build_of_your_own_is_pointed_back_to_from_source(checkout):
    (checkout.folder / "install.sh").write_text(
        (ROOT / "install.sh").read_text(encoding="utf-8").replace("PREBUILT_APP=$2\n", "exit 3\n"), encoding="utf-8"
    )
    result = checkout()
    assert result.returncode == 3 and "./install.sh --from-source" in result.stderr


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"NOTESCTL_CODESIGN_IDENTITY": "-"}, "NOTESCTL_CODESIGN_IDENTITY applies only to your own build. Add --from-source"),
        ({"PREFIX": "elsewhere"}, "For another folder, run ./install.sh --from-source"),
        ({"NOTESCTL_BIN_DIR": "elsewhere"}, "For another folder, run ./install.sh --from-source"),
        ({"machine": "x86_64"}, "The download needs a Mac with Apple silicon"),
    ],
)
def test_what_only_a_build_can_do_stops_before_the_download(checkout, tmp_path, settings, message):
    settings = {name: str(tmp_path / value) if value == "elsewhere" else value for name, value in settings.items()}
    if machine := settings.pop("machine", None):
        _executable(Path(checkout.env["PATH"].split(":")[0]) / "uname", f'#!/bin/sh\n[ "$1" = -m ] && echo {machine} || echo Darwin\n')
    result = checkout(**settings)
    assert result.returncode == 1 and message in result.stderr
    assert log(checkout) == ""


def test_from_source_and_prebuilt_exclude_each_other(checkout):
    result = checkout("--from-source", "--prebuilt", "/x")
    assert result.returncode == 2 and "not both" in result.stderr


def test_stopping_twice_still_cleans_up(checkout):
    def wait_for(name):
        deadline = time.monotonic() + 30
        while not (checkout.tools / name).exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    _executable(checkout.tools / "curl", f"#!/bin/sh\ntouch {checkout.tools}/downloading\nsleep 2\n")
    _executable(checkout.tools / "hdiutil", f"#!/bin/sh\ntouch {checkout.tools}/detaching\nsleep 1\n")
    running = subprocess.Popen(
        ["/bin/sh", str(checkout.folder / "install.sh")], env=checkout.env, stderr=subprocess.DEVNULL
    )
    for name in ("downloading", "detaching"):
        wait_for(name)
        running.send_signal(signal.SIGTERM)
    assert running.wait(timeout=30) == 143
    assert list(checkout.temporary.iterdir()) == [] and not (checkout.home / ".local").exists()

"""The notarized distribution: --prebuilt installs, signing, PATH, and uninstall.

Installs here run in a temporary home. Each one either simulates (the
NOTESCTL_SKIP_LAUNCHSERVICES mode, which never talks to launchd) or stops
before it would publish, so nothing reaches the real account.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import plistlib
import pty
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_release_surface import (
    ROOT,
    _executable,
    _fake_installer_env,
    _prebuilt_env,
    build_local_installer,
)

STEPS = ("verify", "prepare", "stop", "install", "start", "check")


@pytest.fixture(scope="module")
def local_installer(tmp_path_factory) -> Path:
    return build_local_installer(tmp_path_factory)
PATH_MARKER = "# Added by NotesCTL (install.sh --add-to-path)"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"notesctl_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _progress(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith("@@notesctl ")]


def _install(installer: Path, env: dict[str, str], *arguments: str, payload_copy: bool = False):
    # The installer app runs its payload's own install.sh; a checkout's
    # install.sh verifies the app and hands over to that same script.
    script = installer / "Contents/Resources/Payload/install.sh" if payload_copy else ROOT / "install.sh"
    return subprocess.run(
        ["/bin/sh", str(script), "--prebuilt", str(installer), *arguments],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def _simulated_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    env, home, _state = _prebuilt_env(tmp_path, ())
    env["NOTESCTL_SKIP_LAUNCHSERVICES"] = "1"
    return env, home


@pytest.fixture
def signed_installer(tmp_path, local_installer) -> Path:
    """A private ad-hoc signed copy of the local installer."""
    copy = tmp_path / "dist" / "Install NotesCTL.app"
    # ditto keeps the extended attributes that hold the stand-in helpers' signatures.
    subprocess.run(["/usr/bin/ditto", str(local_installer), str(copy)], check=True)
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(copy)], check=True, capture_output=True)
    return copy


# --- --prebuilt verification -------------------------------------------------


def test_simulated_prebuilt_install_reports_every_step_in_order(tmp_path, signed_installer):
    env, home = _simulated_env(tmp_path)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    (fake_bin / "codesign").unlink()
    # Files on a downloaded disk image carry the download's quarantine.
    payload = signed_installer / "Contents/Resources/Payload"
    for downloaded in (payload / "uninstall.sh", payload / "prebuilt/bin/notesctl-bridge", payload / "notesctl/cli.py"):
        subprocess.run(
            ["/usr/bin/xattr", "-w", "com.apple.quarantine", "0081;6abd98f4;Safari;", str(downloaded)],
            check=True,
        )

    result = _install(signed_installer, env, "--allow-local-build", payload_copy=True)

    assert result.returncode == 0, result.stderr
    assert _progress(result.stdout) == [
        f"@@notesctl step {step} {state}" for step in STEPS for state in ("start", "done")
    ]
    bin_dir = home / ".local/bin"
    assert (bin_dir / "notesctl").is_file()
    assert (home / "Applications/NotesCTL Capability Host.app").is_dir()
    # An installer's identity is its publisher's; a source build must not reuse it.
    assert not (home / "Library/Application Support/NotesCTL/Client/.notesctl-url-handler-signing-identity").exists()
    host_resources = home / "Applications/NotesCTL Capability Host.app/Contents/Resources"
    assert (host_resources / "notesctl-read-broker-socket-path").read_text().strip() == "portable-user"
    attributes = subprocess.run(["/usr/bin/xattr", "-lr", str(home)], capture_output=True, check=True).stdout
    assert b"com.apple.quarantine" not in attributes


def test_checkout_installer_hands_over_to_the_payload_without_duplicate_steps(tmp_path, signed_installer):
    env, _home = _simulated_env(tmp_path)
    (Path(env["PATH"].split(":", 1)[0]) / "codesign").unlink()

    result = _install(signed_installer, env, "--allow-local-build")

    assert result.returncode == 0, result.stderr
    assert _progress(result.stdout).count("@@notesctl step verify start") == 1


@pytest.mark.parametrize(
    ("change", "code", "message"),
    [
        ("rename", "prebuilt_name", 'must be named "Install NotesCTL.app"'),
        ("bad-signature", "prebuilt_signature", "not signed by NotesCTL's publisher"),
        ("not-notarized", "prebuilt_not_notarized", "did not accept this installer as notarized"),
    ],
)
def test_prebuilt_rejects_an_unverified_installer_before_writing(tmp_path, local_installer, change, code, message):
    env, home, _state = _prebuilt_env(tmp_path, ())
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    installer = tmp_path / ("NotesCTL.app" if change == "rename" else "Install NotesCTL.app")
    shutil.copytree(local_installer, installer, symlinks=True)
    _executable(fake_bin / "codesign", f"#!/bin/sh\nexit {1 if change == 'bad-signature' else 0}\n")
    _executable(fake_bin / "spctl", "#!/bin/sh\nexit 3\n")

    result = _install(installer, env)

    assert result.returncode == 1
    assert message in result.stderr
    assert any(line.startswith(f"@@notesctl error {code} ") for line in _progress(result.stdout))
    assert not (home / ".local").exists()
    assert not (home / "Applications").exists()


def test_installer_refuses_to_replace_a_folder_named_notesctl(tmp_path, signed_installer):
    env, home = _simulated_env(tmp_path)
    (Path(env["PATH"].split(":", 1)[0]) / "codesign").unlink()
    work = home / ".local/bin/notesctl/work.txt"
    work.parent.mkdir(parents=True)
    work.write_text("uncommitted")

    result = _install(signed_installer, env, "--allow-local-build", payload_copy=True)

    assert work.is_file()
    assert result.returncode == 1
    assert "@@notesctl error launcher_conflict " in result.stdout


def test_a_closed_terminal_window_leaves_no_transaction_backup(tmp_path, signed_installer):
    env, home = _simulated_env(tmp_path)
    (Path(env["PATH"].split(":", 1)[0]) / "codesign").unlink()
    runtime = home / ".local/share/notesctl/runtime"
    runtime.mkdir(parents=True)
    for index in range(5000):  # an old runtime that takes a moment to delete
        (runtime / f"{index}.py").touch()
    (runtime.parent / "notesctl").mkdir()
    (runtime.parent / "notesctl/cli.py").touch()
    script = signed_installer / "Contents/Resources/Payload/install.sh"
    # A real terminal that another process owns, as login does in Terminal.
    # Closing it signals the installer and also breaks its output.
    command = ["/bin/sh", str(script), "--prebuilt", str(signed_installer), "--allow-local-build"]
    pid, terminal = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, "-c", f"import subprocess; subprocess.run({command!r})"], env)
    backup = runtime.with_name("runtime.notesctl-transaction-backup")
    deadline = time.monotonic() + 60
    while not backup.exists() and time.monotonic() < deadline:
        if select.select([terminal], [], [], 0.001)[0] and not os.read(terminal, 65536):
            break
    assert backup.exists()

    os.close(terminal)
    os.waitpid(pid, 0)

    # The installer outlives its window for a moment, to finish or undo the step.
    while subprocess.run(["/usr/bin/pgrep", "-f", str(script)], capture_output=True).returncode == 0:
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert list(home.rglob("*.notesctl-transaction-backup")) == []


@pytest.mark.parametrize("number", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_a_second_signal_does_not_cut_the_installer_cleanup_short(tmp_path, signed_installer, number):
    """A closing window can send HUP twice, and people press Control-C twice."""
    env, home = _simulated_env(tmp_path)
    (Path(env["PATH"].split(":", 1)[0]) / "codesign").unlink()
    script = signed_installer / "Contents/Resources/Payload/install.sh"
    process = subprocess.Popen(
        ["/bin/sh", str(script), "--prebuilt", str(signed_installer), "--allow-local-build"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    deadline = time.monotonic() + 60
    while not list(home.glob("Applications/.notesctl-build.*/*")) and time.monotonic() < deadline:
        time.sleep(0.001)
    while process.poll() is None and time.monotonic() < deadline:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, number)
        time.sleep(0.003)

    assert process.wait(1) != 0
    assert list(home.rglob(".notesctl-build.*")) == []


@pytest.mark.parametrize("executable", ["notesctl", "notesctl-private"])
def test_uninstall_keeps_a_folder_with_a_command_name_and_finishes(tmp_path, executable):
    env, home = _simulated_env(tmp_path)
    work = home / ".local/bin" / executable / "work.txt"
    work.parent.mkdir(parents=True)
    work.write_text("uncommitted")
    installed = home / "Library/Application Support/NotesCTL/Client/uninstall.sh"
    (installed.parent / "notesctl").mkdir(parents=True)
    (installed.parent / "notesctl/cli.py").touch()
    installed.touch()

    result = subprocess.run(["/bin/sh", str(ROOT / "uninstall.sh")], env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert work.is_file() and not installed.exists()
    assert f"{work.parent} is a folder" in result.stdout


def test_uninstall_stops_when_remote_access_cannot_be_removed(tmp_path):
    env, home = _simulated_env(tmp_path)
    launcher = home / ".local/bin/notesctl"
    launcher.parent.mkdir(parents=True)
    launcher.write_text('#!/bin/sh\n# NOTESCTL_LIB_DIR\ncase "$*" in\n  --version) ;;\n  "mcp uninstall tailscale --yes") echo "no answer"; exit 1 ;;\nesac\n')
    launcher.chmod(0o755)
    config = home / "Library/Application Support/NotesCTL/mcp-http.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"tailscale": {}}')
    uninstall = ["/bin/sh", str(ROOT / "uninstall.sh")]

    stopped = subprocess.run(uninstall, env=env, capture_output=True, text=True)

    assert stopped.returncode == 1
    # The setup window shows only the last line.
    last = stopped.stderr.splitlines()[-1]
    assert "no answer" in stopped.stderr and "Open Tailscale" in last and f"delete {config} first" in last
    assert launcher.is_file() and config.is_file()

    # A command that no longer runs cannot hold the uninstall back.
    launcher.write_text("#!/bin/sh\n# NOTESCTL_LIB_DIR\nexit 1\n")
    assert subprocess.run(uninstall, env=env, capture_output=True).returncode == 0
    assert not launcher.exists() and not config.exists()


def test_local_installer_needs_a_certificate_outside_simulation(tmp_path, local_installer):
    env, home, _state = _prebuilt_env(tmp_path, ())
    _executable(
        Path(env["PATH"].split(":", 1)[0]) / "codesign",
        "#!/bin/sh\n[ \"${1:-}\" != -dvvv ] || printf 'Signature=adhoc\\n' >&2\nexit 0\n",
    )

    result = _install(local_installer, env, "--allow-local-build")

    assert result.returncode == 1
    assert "@@notesctl error prebuilt_ad_hoc" in result.stdout
    assert not (home / ".local").exists()


def test_prebuilt_installs_only_into_the_home_folder(tmp_path, local_installer):
    env, _home = _simulated_env(tmp_path)
    env["PREFIX"] = str(tmp_path / "elsewhere")

    result = _install(local_installer, env, "--allow-local-build")

    assert result.returncode == 1
    assert "@@notesctl error prefix_not_home" in result.stdout
    assert not (tmp_path / "elsewhere").exists()


# --- Signing continuity --------------------------------------------------------


def _requirement_codesign(fake_bin: Path, installed: str, staged: str) -> None:
    # Staged apps live in ~/Applications/.notesctl-build.*; installed apps do not.
    _executable(
        fake_bin / "codesign",
        "#!/bin/sh\n"
        "[ \"${1:-}\" = -d ] && [ \"${2:-}\" = -r- ] || exit 0\n"
        "case \"$3\" in\n"
        f"  */.notesctl-build.*) printf '%s\\n' {shlex.quote('designated => ' + staged)} ;;\n"
        f"  *) printf '%s\\n' {shlex.quote(installed)} ;;\n"
        "esac\n",
    )


@pytest.mark.parametrize("old_name", ["NotesCTL Capability Host.app", "NotesCTL URL Handler.app"])
def test_a_new_signing_identity_needs_migrate_signing(tmp_path, local_installer, old_name):
    env, home = _simulated_env(tmp_path)
    old_host = home / "Applications" / old_name
    (old_host / "Contents").mkdir(parents=True)
    (old_host / "old-generation").write_text("old\n", encoding="utf-8")
    _requirement_codesign(
        Path(env["PATH"].split(":", 1)[0]),
        'designated => identifier "net.macstories.notesctl.url-handler" and certificate leaf = H"1111111111111111111111111111111111111111"',
        'identifier "net.macstories.notesctl.url-handler" and anchor apple generic and certificate leaf[subject.OU] = "4W35M4UN6R"',
    )

    refused = _install(local_installer, env, "--allow-local-build")

    assert refused.returncode == 3
    assert "@@notesctl error signing_identity_changed" in refused.stdout
    assert (old_host / "old-generation").read_text(encoding="utf-8") == "old\n"
    assert not (home / ".local/bin/notesctl").exists()

    migrated = _install(local_installer, env, "--allow-local-build", "--migrate-signing")

    assert migrated.returncode == 0, migrated.stderr
    assert "grant NotesCTL Capability Host its macOS permissions again" in migrated.stderr
    assert (home / "Applications/NotesCTL Capability Host.app/Contents/Info.plist").is_file()
    assert not (home / "Applications/NotesCTL URL Handler.app").exists()


def test_an_ad_hoc_old_host_has_no_identity_to_keep(tmp_path, local_installer):
    env, home = _simulated_env(tmp_path)
    (home / "Applications/NotesCTL URL Handler.app/Contents").mkdir(parents=True)
    _requirement_codesign(
        Path(env["PATH"].split(":", 1)[0]),
        '# designated => cdhash H"2222222222222222222222222222222222222222"',
        'identifier "net.macstories.notesctl.url-handler" and anchor apple generic',
    )

    result = _install(local_installer, env, "--allow-local-build")

    assert result.returncode == 0, result.stderr


def test_local_certificate_signs_source_builds_and_is_remembered(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new\\n' > \"$output\"\n"
    env, _bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    signing = tmp_path / "NotesCTL Signing"
    env["NOTESCTL_SIGNING_DIRECTORY"] = str(signing)
    host = tmp_path / "prefix/Applications/NotesCTL Capability Host.app"
    # The signing password goes to a scratch keychain, never the login keychain.
    password_keychain = tmp_path / "passwords.keychain-db"
    for verb in ("create-keychain", "unlock-keychain"):
        subprocess.run(["/usr/bin/security", verb, "-p", "test", str(password_keychain)], check=True, capture_output=True)
    env["NOTESCTL_TEST_SIGNING_PASSWORD_KEYCHAIN"] = str(password_keychain)
    # An account always has a keychain on its search list. The suite's own home has none.
    subprocess.run(["/usr/bin/security", "list-keychains", "-d", "user", "-s", str(password_keychain)], check=True)

    def install() -> str:
        result = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--from-source"], capture_output=True, text=True, env=env, timeout=300,
        )
        assert result.returncode == 0, result.stderr
        return subprocess.run(
            ["/usr/bin/codesign", "-d", "-r-", str(host)], capture_output=True, text=True, check=True,
        ).stdout

    search_list = subprocess.run(["/usr/bin/security", "list-keychains", "-d", "user"], capture_output=True, text=True).stdout
    first = install()
    assert not (signing / "password").exists()
    # Signing borrows a spot on the search list (macOS 26 needs it) and gives it back.
    assert subprocess.run(["/usr/bin/security", "list-keychains", "-d", "user"], capture_output=True, text=True).stdout == search_list
    identity = json.loads((signing / "identity.json").read_text(encoding="utf-8"))["identity"]
    assert (lib_dir / ".notesctl-url-handler-signing-identity").read_text() == f"{identity}\n"
    assert f'certificate leaf = H"{identity.lower()}"' in first
    # The next build reuses the same certificate, so the requirement holds and
    # the continuity check passes without --migrate-signing.
    assert install() == first
    assert json.loads((signing / "identity.json").read_text(encoding="utf-8"))["identity"] == identity


def test_a_failed_source_build_reports_its_step_and_error(tmp_path):
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, "#!/bin/sh\nexit 1\n")
    env["NOTESCTL_PROGRESS"] = "1"

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"], capture_output=True, text=True, env=env, timeout=300,
    )

    assert result.returncode == 1
    assert _progress(result.stdout) == [
        "@@notesctl step verify start",
        "@@notesctl step verify done",
        "@@notesctl step prepare start",
        "@@notesctl error build_failed The build failed, so nothing was installed.",
    ]
    assert not (tmp_path / "prefix").exists()


# --- --dry-run ---------------------------------------------------------------


def test_dry_run_builds_and_verifies_without_installing(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new\\n' > \"$output\"\n"
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source", "--dry-run"], capture_output=True, text=True, env=env, timeout=300,
    )

    assert result.returncode == 0, result.stderr
    assert "nothing was installed" in result.stdout
    assert not (bin_dir / "notesctl").exists()
    assert not (lib_dir / "notesctl").exists()
    assert not list((tmp_path / "prefix/Applications").iterdir())


# --- --add-to-path and uninstall -------------------------------------------------


PATH_PROFILES = pytest.mark.parametrize(
    ("shell", "profile", "line"),
    [
        ("/bin/zsh", ".zprofile", 'export PATH="$HOME/.local/bin:$PATH"'),
        ("/bin/bash", ".bash_profile", 'export PATH="$HOME/.local/bin:$PATH"'),
        ("/bin/sh", ".profile", 'export PATH="$HOME/.local/bin:$PATH"'),
        ("/opt/homebrew/bin/fish", ".config/fish/conf.d/notesctl.fish", 'fish_add_path --global "$HOME/.local/bin"'),
    ],
)


@PATH_PROFILES
def test_add_to_path_appends_one_block_that_uninstall_removes(tmp_path, local_installer, shell, profile, line):
    env, home = _simulated_env(tmp_path)
    env["NOTESCTL_TEST_LOGIN_SHELL"] = shell
    profile_path = home / profile
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    if not profile.endswith(".fish"):
        profile_path.write_text("export EDITOR=vi", encoding="utf-8")

    for _ in range(2):
        result = _install(local_installer, env, "--allow-local-build", "--add-to-path")
        assert result.returncode == 0, result.stderr

    content = profile_path.read_text(encoding="utf-8")
    assert content.count(PATH_MARKER) == 1
    assert f"{PATH_MARKER}\n{line}\n" in content
    if not profile.endswith(".fish"):
        assert content.startswith("export EDITOR=vi\n")

    # Finder's own file is not a command, so it doesn't keep the line.
    (home / ".local/bin/.DS_Store").touch()
    uninstaller = home / "Library/Application Support/NotesCTL/Client/uninstall.sh"
    removed = subprocess.run(["/bin/sh", str(uninstaller)], capture_output=True, text=True, env=env)

    assert removed.returncode == 0, removed.stderr
    assert "on your PATH" not in removed.stdout
    if profile.endswith(".fish"):
        assert not profile_path.exists()
    else:
        assert profile_path.read_text(encoding="utf-8") == "export EDITOR=vi\n"
    assert not uninstaller.exists()
    assert not (home / "Applications/NotesCTL Capability Host.app").exists()


@pytest.mark.parametrize(
    ("shell", "existing", "profile"),
    [
        # Bash reads only the first of its three files, so a new .bash_profile hid the user's.
        ("/bin/bash", (".profile",), ".profile"),
        ("/bin/bash", (".bash_login", ".profile"), ".bash_login"),
        # zsh with ZDOTDIR set never reads ~/.zprofile.
        ("/bin/zsh", (), "zsh config/.zprofile"),
    ],
)
def test_add_to_path_writes_the_file_the_login_shell_reads(tmp_path, local_installer, shell, existing, profile):
    env, home = _simulated_env(tmp_path)
    env["NOTESCTL_TEST_LOGIN_SHELL"] = shell
    login = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    if shell == "/bin/zsh":
        env["ZDOTDIR"] = login["ZDOTDIR"] = str(home / "zsh config")
    home.mkdir(parents=True, exist_ok=True)
    for name in existing:
        (home / name).write_text(f"export SETTINGS={name}\n", encoding="utf-8")

    result = _install(local_installer, env, "--allow-local-build", "--add-to-path")

    assert result.returncode == 0, result.stderr
    assert not (home / ".bash_profile").exists() and not (home / ".zprofile").exists()
    found = subprocess.run([shell, "-lc", 'command -v notesctl; echo "$SETTINGS"'], capture_output=True, text=True, env=login)
    assert found.stdout == f"{home}/.local/bin/notesctl\n{existing[0] if existing else ''}\n"

    uninstaller = home / "Library/Application Support/NotesCTL/Client/uninstall.sh"
    removed = subprocess.run(["/bin/sh", str(uninstaller)], capture_output=True, text=True, env=env)

    assert removed.returncode == 0, removed.stderr
    assert (home / profile).read_text(encoding="utf-8") == (f"export SETTINGS={existing[0]}\n" if existing else "")


@PATH_PROFILES
def test_uninstall_keeps_the_path_line_while_another_command_needs_it(tmp_path, local_installer, shell, profile, line):
    env, home = _simulated_env(tmp_path)
    env["NOTESCTL_TEST_LOGIN_SHELL"] = shell
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    # `notes` is one of NotesCTL's short names. This one belongs to something
    # else, so it stays.
    (bin_dir / "notes").write_text("#!/bin/sh\necho still here\n", encoding="utf-8")
    (bin_dir / "notes").chmod(0o755)
    result = _install(local_installer, env, "--allow-local-build", "--add-to-path")
    assert result.returncode == 0, result.stderr
    assert (bin_dir / "notes").is_file() and not (bin_dir / "notes").is_symlink()
    assert f"Left {bin_dir / 'notes'} alone" in result.stdout

    uninstaller = home / "Library/Application Support/NotesCTL/Client/uninstall.sh"
    removed = subprocess.run(["/bin/sh", str(uninstaller)], capture_output=True, text=True, env=env)

    assert removed.returncode == 0, removed.stderr
    assert [path.name for path in bin_dir.iterdir()] == ["notes"]
    assert (home / profile).read_text(encoding="utf-8").endswith(f"{PATH_MARKER}\n{line}\n")
    assert removed.stdout.count("on your PATH") == 1
    assert f"{home / profile}), because other commands are still in that folder" in removed.stdout
    if not profile.endswith(".fish"):
        login = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        found = subprocess.run([shell, "-lc", "notes"], capture_output=True, text=True, env=login)
        assert found.stdout == "still here\n", found.stderr


def test_add_to_path_leaves_a_profile_that_already_has_the_folder(tmp_path, local_installer):
    env, home = _simulated_env(tmp_path)
    env["NOTESCTL_TEST_LOGIN_SHELL"] = "/bin/zsh"
    original = 'export PATH="$HOME/.local/bin:$PATH"\n'
    (home / ".zprofile").parent.mkdir(parents=True, exist_ok=True)
    (home / ".zprofile").write_text(original, encoding="utf-8")

    result = _install(local_installer, env, "--allow-local-build", "--add-to-path")

    assert result.returncode == 0, result.stderr
    assert (home / ".zprofile").read_text(encoding="utf-8") == original


def _plugin_cleanup(tmp_path: Path, client: str, marketplace_root: str) -> list[str]:
    """Run uninstall.sh's launcher-less plugin cleanup against a fake `codex` or `claude`."""
    uninstall = (ROOT / "uninstall.sh").read_text(encoding="utf-8")

    def function(name: str) -> str:
        start = uninstall.index(f"\n{name}() {{")
        return uninstall[start : uninstall.index("\n}\n", start) + 3]

    applications = tmp_path / "Applications"
    log = tmp_path / f"{client}.log"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    # Each app prints its own shape: Codex a wrapped list with "root", Claude Code a bare list with "path".
    if client == "codex":
        listing = json.dumps({"marketplaces": [
            {"name": "personal", "root": str(tmp_path)},
            {"name": "notesctl-local", "root": marketplace_root},
        ]})
    else:
        listing = json.dumps([
            {"name": "personal", "source": "directory", "path": str(tmp_path)},
            {"name": "notesctl-local", "source": "directory", "path": marketplace_root},
        ])
    _executable(
        fake_bin / client,
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
        f"[ \"$*\" != 'plugin marketplace list --json' ] || printf '%s\\n' {shlex.quote(listing)}\n",
    )
    (fake_bin / "python3").symlink_to(sys.executable)
    script = tmp_path / "cleanup.sh"
    script.write_text(
        "#!/bin/sh\nset -eu\n"
        f"LIB_DIR={shlex.quote(str(tmp_path / 'lib'))}\n"
        f"OLD_LIB_DIR={shlex.quote(str(tmp_path / 'old-lib'))}\n"
        f"CAPABILITY_HOST_APP={shlex.quote(str(applications / 'NotesCTL Capability Host.app'))}\n"
        f"LEGACY_HOST_APP={shlex.quote(str(applications / 'NotesCTL URL Handler.app'))}\n"
        + function("find_python")
        + function("remove_plugin_marketplace")
        + f"remove_plugin_marketplace {client}\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["/bin/sh", str(script)],
        check=True,
        env={**os.environ, "PATH": f"{fake_bin}:/usr/bin:/bin"},
        capture_output=True,
    )
    return log.read_text(encoding="utf-8").splitlines()


PLUGIN_REMOVALS = {
    "codex": "plugin remove notesctl@notesctl-local",
    "claude": "plugin uninstall notesctl@notesctl-local --scope user",
}


@pytest.mark.parametrize("client", ["codex", "claude"])
@pytest.mark.parametrize("host", ["NotesCTL Capability Host.app", "NotesCTL URL Handler.app"])
def test_uninstall_removes_the_plugin_marketplace_inside_its_host(tmp_path, host, client):
    root = str(tmp_path / "Applications" / host / "Contents/Resources")

    assert _plugin_cleanup(tmp_path, client, root) == [
        "plugin marketplace list --json",
        PLUGIN_REMOVALS[client],
        "plugin marketplace remove notesctl-local",
    ]


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_uninstall_keeps_a_plugin_marketplace_added_from_a_checkout(tmp_path, client):
    assert _plugin_cleanup(tmp_path, client, str(tmp_path / "Projects/notesctl")) == [
        "plugin marketplace list --json",
    ]


def _plugin_removed(tmp_path: Path, client: str, marketplace_root: Path, name: str) -> bool:
    (tmp_path / name).mkdir()
    for shared in ("Applications", "Apps", "Elsewhere", "Second"):
        if (tmp_path / shared).exists() or (tmp_path / shared).is_symlink():
            (tmp_path / name / shared).symlink_to(tmp_path / shared)
    log = _plugin_cleanup(tmp_path / name, client, str(marketplace_root))
    removed = ["plugin marketplace list --json", PLUGIN_REMOVALS[client], "plugin marketplace remove notesctl-local"]
    # Either both removals ran, or the app was only asked for its list.
    assert log in (removed, removed[:1]), log
    return log == removed


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_uninstall_judges_a_plugin_marketplace_by_the_files_its_path_reaches(tmp_path, client):
    host = tmp_path / "Applications/NotesCTL Capability Host.app"
    (host / "Contents/Resources").mkdir(parents=True)
    (tmp_path / "Applications/checkout").mkdir()
    (tmp_path / "Apps").symlink_to(tmp_path / "Applications")

    # A path that only starts inside the host leads to a checkout, which stays.
    assert not _plugin_removed(tmp_path, client, host / "../checkout", "dotdot")
    # The host reached through a symlinked folder, or spelled in another case
    # on a case-insensitive disk, is still the host being removed.
    assert _plugin_removed(tmp_path, client, tmp_path / "Apps" / host.name / "Contents/Resources", "aliased")
    lowercase = tmp_path / "Applications" / host.name.lower() / "Contents/Resources"
    if lowercase.exists():
        assert _plugin_removed(tmp_path, client, lowercase, "lowercase")


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_uninstall_keeps_a_marketplace_in_the_host_its_app_symlink_points_at(tmp_path, client):
    # Removing a symlinked app removes the link, so the host behind it survives.
    other = tmp_path / "Elsewhere/NotesCTL Capability Host.app"
    (other / "Contents/Resources").mkdir(parents=True)
    (tmp_path / "Applications").mkdir()
    link = tmp_path / "Applications/NotesCTL Capability Host.app"
    link.symlink_to(other)

    assert not _plugin_removed(tmp_path, client, other / "Contents/Resources", "direct")
    # Registered through the link, the path stops working once the link is gone.
    assert _plugin_removed(tmp_path, client, link / "Contents/Resources", "through-link")
    # So does a path that reaches the link through a second one.
    (tmp_path / "Second").symlink_to(link)
    assert _plugin_removed(tmp_path, client, tmp_path / "Second/Contents/Resources", "through-two-links")


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_uninstall_clears_a_marketplace_left_behind_by_a_host_that_is_gone(tmp_path, client):
    (tmp_path / "Applications").mkdir()
    gone = tmp_path / "Applications/notesctl capability host.app/Contents/Resources"

    # Nothing is at the registered path any more, whatever capitals it used.
    assert _plugin_removed(tmp_path, client, gone, "left-behind")


# --- scripts/sign_payload.py -------------------------------------------------------

MACHO = b"\xcf\xfa\xed\xfe" + bytes(60)


def _macho(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(MACHO + path.name.encode())
    path.chmod(0o755)
    return path


def _fake_payload(root: Path, *, runtime_links_libpython: bool = False) -> Path:
    apps = root / "prebuilt/apps"
    host = apps / "NotesCTL Capability Host.app/Contents"
    host.mkdir(parents=True)
    (host / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "net.macstories.notesctl.url-handler",
        "CFBundleExecutable": "NotesCTL Capability Host",
    }))
    _macho(host / "MacOS/NotesCTL Capability Host")
    _macho(host / "MacOS/NotesCTL Python Runtime")
    _macho(host / "Frameworks/libpython3.13.dylib")
    _macho(host / "Resources/Python/lib/python3.13/lib-dynload/_ssl.so")
    for helper in ("notesctl-bridge", "notesctl-private"):
        _macho(host / "Resources/CapabilityRuntime/bin" / helper)
    (host / "Resources/capability-runtime.json").write_text("{}\n")
    client = root / "prebuilt/bin"
    for helper in ("notesctl-bridge", "notesctl-private", "notesctl-pasteboard"):
        _macho(client / helper)
    (client / ".notesctl-build-report.json").write_text("{}\n")
    runtime = root / "prebuilt/runtime"
    _macho(runtime / "bin/python3.13")
    _macho(runtime / "lib/libpython3.13.dylib")
    _macho(runtime / "lib/python3.13/lib-dynload/_json.so")
    (runtime / "runtime.json").write_text('{"series": "3.13"}\n')
    (root / "notesctl/__pycache__").mkdir(parents=True)
    (root / "notesctl/.DS_Store").write_bytes(b"finder")
    return root


def _signing_calls(monkeypatch, sign_payload, *, libpython_linked: bool = False) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(*args):
        command = [str(arg) for arg in args]
        calls.append(command)
        stdout = ""
        if command[0] == "/usr/bin/otool":
            stdout = "@rpath/libpython3.13.dylib\n" if libpython_linked else "/usr/lib/libSystem.B.dylib\n"
        if command[0] == "codesign":
            # A signature changes the file, as codesign would.
            Path(command[-1]).is_file() and Path(command[-1]).open("ab").write(b"signed")
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(sign_payload, "run", run)
    return calls


def test_release_signing_is_inside_out_hardened_and_entitles_only_apple_events(tmp_path, monkeypatch):
    sign_payload = _load_script("sign_payload")
    payload = _fake_payload(tmp_path / "payload")
    calls = _signing_calls(monkeypatch, sign_payload)
    identity = "Developer ID Application: Federico Viticci (4W35M4UN6R)"
    report = tmp_path / "report.json"

    assert sign_payload.main([
        "--payload", str(payload), "--identity", identity, "--release", "--report", str(report),
        "--signing-directory", str(tmp_path / "no-local-identity"),
    ]) == 0

    signed = [call for call in calls if call[0] == "codesign"]
    order = [Path(call[-1]).relative_to(payload).as_posix() for call in signed]
    host = "prebuilt/apps/NotesCTL Capability Host.app"
    # Leaves, then Frameworks, then extra executables, then the bundle.
    assert order.index(f"{host}/Contents/Resources/CapabilityRuntime/bin/notesctl-bridge") < order.index(
        f"{host}/Contents/Frameworks/libpython3.13.dylib"
    ) < order.index(f"{host}/Contents/MacOS/NotesCTL Python Runtime") < order.index(host)
    for call in signed:
        assert call[1:4] == ["--force", "--sign", identity]
        assert "--deep" not in call
        assert "--options" in call and call[call.index("--options") + 1] == "runtime"
        assert "--timestamp" in call
        entitled = "--entitlements" in call
        assert entitled == call[-1].endswith(("/notesctl-bridge", "/notesctl-private", host))
    identifiers = {Path(call[-1]).name: call[call.index("--identifier") + 1] for call in signed if "--identifier" in call}
    assert identifiers == {
        "notesctl-bridge": "net.macstories.notesctl.bridge",
        "notesctl-private": "net.macstories.notesctl.private",
        "notesctl-pasteboard": "net.macstories.notesctl.pasteboard",
    }
    # Helpers the host already seals are copied, not signed a second time.
    sealed = payload / host / "Contents/Resources/CapabilityRuntime/bin"
    assert (payload / "prebuilt/bin/notesctl-bridge").read_bytes() == (sealed / "notesctl-bridge").read_bytes()
    assert sum(call[-1].endswith("prebuilt/bin/notesctl-bridge") for call in signed) == 0
    # The CLI interpreter is statically linked, so its shared library is dropped.
    assert not (payload / "prebuilt/runtime/lib/libpython3.13.dylib").exists()
    assert not (payload / "notesctl/__pycache__").exists()
    assert not (payload / "notesctl/.DS_Store").exists()
    assert json.loads(report.read_text()) == {
        "hardenedRuntime": True, "identity": identity, "kind": "developer-id",
        "name": identity, "teamID": "4W35M4UN6R",
    }


def test_ad_hoc_signing_is_hardened_and_lets_only_python_load_unteamed_libraries(tmp_path, monkeypatch):
    sign_payload = _load_script("sign_payload")
    payload = _fake_payload(tmp_path / "payload")
    calls = _signing_calls(monkeypatch, sign_payload, libpython_linked=True)
    record = sign_payload.run
    entitlements: dict[str, dict] = {}

    def run(*args):
        # The generated entitlement file is gone after main returns; read it here.
        command = [str(arg) for arg in args]
        if "--entitlements" in command:
            plist = Path(command[command.index("--entitlements") + 1])
            entitlements[Path(command[-1]).name] = plistlib.loads(plist.read_bytes())
        return record(*args)

    monkeypatch.setattr(sign_payload, "run", run)

    assert sign_payload.main(["--payload", str(payload), "--identity", "-",
                              "--signing-directory", str(tmp_path / "none")]) == 0

    signed = [call for call in calls if call[0] == "codesign"]
    # The hardened runtime makes macOS ignore DYLD_INSERT_LIBRARIES in every build.
    assert all(call[call.index("--options") + 1] == "runtime" for call in signed)
    assert all("--timestamp=none" in call for call in signed)
    library_validation_off = {"com.apple.security.cs.disable-library-validation": True}
    apple_events = {"com.apple.security.automation.apple-events": True}
    assert entitlements == {
        "NotesCTL Python Runtime": library_validation_off,
        "python3.13": library_validation_off,
        "notesctl-bridge": apple_events,
        "notesctl-private": apple_events,
        "NotesCTL Capability Host.app": apple_events,
    }
    assert (payload / "prebuilt/runtime/lib/libpython3.13.dylib").exists()


def test_local_signing_locks_its_keychain_even_when_signing_fails(tmp_path, monkeypatch):
    sign_payload = _load_script("sign_payload")
    payload = _fake_payload(tmp_path / "payload")
    local_signing = sign_payload.local_signing
    keychain = str(tmp_path / "signing/identity.keychain-db")
    locked: list[str] = []
    monkeypatch.setattr(local_signing, "identity", lambda _directory: {"identity": "A" * 40, "keychain": keychain})
    monkeypatch.setattr(local_signing, "on_search_list", lambda _keychain: contextlib.nullcontext())
    monkeypatch.setattr(local_signing, "lock", locked.append)

    def run(*args):
        if str(args[0]) == "codesign":
            raise SystemExit("ERROR: codesign failed")
        return subprocess.CompletedProcess([str(arg) for arg in args], 0, "", "")

    monkeypatch.setattr(sign_payload, "run", run)

    with pytest.raises(SystemExit, match="codesign failed"):
        sign_payload.main(["--payload", str(payload), "--identity", "local",
                           "--signing-directory", str(tmp_path / "signing")])
    assert locked == [keychain]


class FakeSecurity:
    """Stands in for /usr/bin/security; the login keychain is a dictionary."""

    def __init__(self, local_signing, certificate: bytes = b""):
        self.real_run = local_signing.run
        self.items: dict[str, str] = {}
        self.unlocked: list[str] = []
        self.certificate = certificate
        self.calls: list[list[str]] = []

    def __call__(self, *args: str) -> bytes:
        if args[0] != "/usr/bin/security":
            return self.real_run(*args)
        command = list(args[1:])
        self.calls.append(command)
        verb = command[0]
        if verb == "list-keychains":
            return b'    "/Users/test/Library/Keychains/login.keychain-db"\n'
        if verb == "add-generic-password":
            assert command[command.index("-T") + 1] == ""
            self.items[command[command.index("-a") + 1]] = command[command.index("-w") + 1]
        elif verb == "find-generic-password":
            account = command[command.index("-a") + 1]
            if account not in self.items:
                raise RuntimeError("The specified item could not be found in the keychain.")
            return self.items[account].encode() + b"\n"
        elif verb == "create-keychain":
            Path(command[-1]).write_bytes(b"keychain")
        elif verb == "unlock-keychain":
            assert command[command.index("-p") + 1] == self.items[command[-1]]
            self.unlocked.append(command[-1])
        elif verb == "find-certificate":
            return self.certificate
        return b""


def test_local_signing_never_writes_its_keychain_password_to_disk(tmp_path, monkeypatch):
    local_signing = _load_script("local_signing")
    monkeypatch.delenv(local_signing.TEST_PASSWORD_KEYCHAIN_ENV, raising=False)
    security = FakeSecurity(local_signing)
    monkeypatch.setattr(local_signing, "run", security)
    directory = tmp_path / "NotesCTL Signing"

    value = local_signing.identity(directory)

    keychain = str(directory / "identity.keychain-db")
    password = security.items[keychain]
    assert value["keychain"] == keychain
    assert security.unlocked == [keychain]
    assert ["import"] == [call[0] for call in security.calls if call[0] == "import"]
    on_disk = [path for path in tmp_path.rglob("*") if path.is_file() and password.encode() in path.read_bytes()]
    assert on_disk == []


def test_local_signing_moves_an_old_password_file_into_the_login_keychain(tmp_path, monkeypatch):
    local_signing = _load_script("local_signing")
    monkeypatch.delenv(local_signing.TEST_PASSWORD_KEYCHAIN_ENV, raising=False)
    certificate = subprocess.run(
        ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "/dev/null",
         "-days", "1", "-subj", "/CN=NotesCTL Signing/"],
        check=True, capture_output=True,
    ).stdout
    der = subprocess.run(["/usr/bin/openssl", "x509", "-outform", "DER"], input=certificate,
                         check=True, capture_output=True).stdout
    directory = tmp_path / "NotesCTL Signing"
    directory.mkdir(mode=0o700)
    keychain = directory / "identity.keychain-db"
    keychain.write_bytes(b"keychain")
    value = {"identity": hashlib.sha1(der).hexdigest().upper(), "keychain": str(keychain)}
    for name, text in (("identity.json", json.dumps(value)), ("password", "old-password")):
        (directory / name).write_text(text)
        (directory / name).chmod(0o600)
    security = FakeSecurity(local_signing, certificate)
    monkeypatch.setattr(local_signing, "run", security)

    assert local_signing.identity(directory) == value

    assert not (directory / "password").exists()
    assert security.items == {str(keychain): "old-password"}
    assert security.unlocked == [str(keychain)]
    # Later builds read the password from the login keychain item.
    assert local_signing.identity(directory) == value
    assert security.unlocked == [str(keychain), str(keychain)]


def test_release_signing_requires_developer_id(tmp_path, monkeypatch):
    sign_payload = _load_script("sign_payload")
    payload = _fake_payload(tmp_path / "payload")
    _signing_calls(monkeypatch, sign_payload)

    with pytest.raises(SystemExit, match="Developer ID Application"):
        sign_payload.main(["--payload", str(payload), "--identity", "Apple Development: X (ABCDE12345)",
                           "--release", "--signing-directory", str(tmp_path / "none")])


def test_a_release_without_a_helper_that_failed_to_compile_fails_its_audit(tmp_path):
    build_distribution = _load_script("build_distribution")
    bin_dir = tmp_path / "prebuilt/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / ".notesctl-build-report.json").write_text('{"paperkit": {"helpers": {}}}')
    for name in ("bridge", "paper", "pasteboard", "pencilkit", "permissions", "transcribe"):
        (bin_dir / f"notesctl-{name}").touch()

    missing = [problem for problem in build_distribution.audit_payload(tmp_path) if "was not built" in problem]

    assert missing == ["notesctl-private was not built; see the compiler errors above"]


def test_build_distribution_refuses_an_identity_outside_the_team(tmp_path):
    build_distribution = _load_script("build_distribution")
    output = tmp_path / "dist"

    code = build_distribution.main([
        "--release", "--identity", "Developer ID Application: Someone Else (ABCDE12345)",
        "--output", str(output), "--allow-dirty",
    ])

    assert code == 1
    assert not output.exists()

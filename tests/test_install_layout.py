"""Where an install puts its files, and what an upgrade does with an older layout.

Only commands belong in the commands folder. NotesCTL's own files live in one
private folder. Every install here runs in a temporary home and never talks to
launchd.
"""

from __future__ import annotations

import json
import plistlib
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from tests.test_release_surface import (
    JOBS,
    OLD_LIBRARY,
    OUR_LAUNCHER,
    PRIVATE_FOLDER,
    PRIVATE_HELPERS,
    PRIVATE_RECORDS,
    ROOT,
    _executable,
    _fake_installer_env,
    _prebuilt_env,
    _tree,
    _write,
    build_local_installer,
)

SUPPORT = "Library/Application Support/NotesCTL"


@pytest.fixture(scope="module")
def installer(tmp_path_factory) -> Path:
    return build_local_installer(tmp_path_factory)


@pytest.fixture
def account(tmp_path) -> tuple[Path, dict[str, str]]:
    env, home, _state = _prebuilt_env(tmp_path, ())
    env["NOTESCTL_SKIP_LAUNCHSERVICES"] = "1"
    for name in ("NOTESCTL_BIN_DIR", "NOTESCTL_LIB_DIR", "NOTESCTL_APP_DIR", "NOTESCTL_LAUNCH_AGENT_DIR"):
        env.pop(name, None)
    home.mkdir(parents=True)
    return home, env


def _install(installer: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = installer / "Contents/Resources/Payload/install.sh"
    return subprocess.run(
        ["/bin/sh", str(script), "--prebuilt", str(installer), "--allow-local-build"],
        capture_output=True, text=True, env=env, timeout=120,
    )


def _old_install(
    home: Path, bin_dir: Path | None = None, lib_dir: Path | None = None, *,
    prefix: Path | None = None, app_dir: Path | None = None,
) -> Path:
    """The files 1.1.2 leaves, in its folders or the ones someone chose."""
    prefix = prefix or home
    bin_dir = bin_dir or prefix / ".local/bin"
    lib_dir = lib_dir or prefix / OLD_LIBRARY
    app_dir = app_dir or prefix / "Applications"
    agents = prefix / "Library/LaunchAgents"
    _write(lib_dir, ("notesctl/cli.py", "runtime/bin/python3", "uninstall.sh"), "old\n")
    _write(bin_dir, (*PRIVATE_HELPERS, *PRIVATE_RECORDS, "notesctl-editor", "notesctl-permissions"), "old\n")
    _executable(bin_dir / "notesctl", f"#!/bin/sh\n{OUR_LAUNCHER}echo old\n")
    (bin_dir / ".notesctl-lib-dir").write_text(f"{lib_dir}\n", encoding="utf-8")
    (bin_dir / ".notesctl-runtime-paths.json").write_text(json.dumps({"version": 3, "paths": {
        "NOTESCTL_CAPABILITY_HOST_APP": str(app_dir / "NotesCTL Capability Host.app"),
        "NOTESCTL_PREFERENCES": str(prefix / SUPPORT / "preferences.json"),
        "NOTESCTL_READ_BROKER_LAUNCH_AGENT": str(agents / "net.macstories.notesctl.read-broker.plist"),
    }}), encoding="utf-8")
    for name in ("notes", "nctl", "notectl", "applenotes"):
        (bin_dir / name).symlink_to("notesctl")
    _write(app_dir, ("NotesCTL Capability Host.app/generation",), "old\n")
    _write(agents, JOBS, "old\n")
    (agents / JOBS[0]).write_bytes(plistlib.dumps({"ProgramArguments": [str(bin_dir / "notesctl-editor"), "--port", "9393"]}))
    _write(prefix / SUPPORT, ("preferences.json", "editor-token", "templates/mine.json"), "mine\n")
    return bin_dir


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def _assert_new_layout(home: Path, bin_dir: Path, lib_dir: Path, commands: list[str]) -> None:
    assert _names(bin_dir) == sorted(commands)
    assert {"notesctl", "runtime", "uninstall.sh", "NotesCTL Editor", "notesctl-bridge"} & set(_names(lib_dir)) >= {
        "notesctl", "uninstall.sh", "NotesCTL Editor"
    }
    editor = plistlib.loads((home / "Library/LaunchAgents" / JOBS[0]).read_bytes())
    assert editor["Label"] == "net.macstories.notesctl.editor"
    assert editor["ProgramArguments"] == [str(lib_dir / "NotesCTL Editor"), "--port", "9393"]
    version = subprocess.run(
        [str(bin_dir / "notesctl"), "--version"], capture_output=True, text=True, env={"HOME": str(home), "PATH": "/usr/bin:/bin"}
    )
    assert version.stdout.startswith("notesctl "), version.stderr
    assert not list(home.rglob(".notesctl-build.*")) and not list(home.rglob("*.notesctl-transaction-backup"))


def test_a_new_install_puts_only_commands_in_the_commands_folder(account, installer):
    home, env = account

    result = _install(installer, env)

    assert result.returncode == 0, result.stderr
    _assert_new_layout(home, home / ".local/bin", home / PRIVATE_FOLDER, ["notesctl", "notes", "nctl"])
    assert not (home / ".local/share").exists()
    assert "Moved" not in result.stdout


def test_an_upgrade_moves_the_private_files_and_keeps_every_command_and_setting(account, installer):
    home, env = account
    bin_dir = _old_install(home)
    # A command 1.0 moved aside for its own short name, and a stage left by a killed installer.
    _write(home / OLD_LIBRARY, ("alias-backups/notes",), "theirs\n")
    _write(bin_dir, (".notesctl-build.abc123/notesctl", "other-tool"), "x\n")

    result = _install(installer, env)

    assert result.returncode == 0, result.stderr
    private = home / PRIVATE_FOLDER
    _assert_new_layout(home, bin_dir, private, ["notesctl", "notes", "nctl", "notectl", "applenotes", "other-tool"])
    assert not (home / OLD_LIBRARY).exists()
    assert (private / "alias-backups/notes").read_text() == "theirs\n"
    assert f"Moved NotesCTL's own files into {private}. The commands in {bin_dir} work as before." in result.stdout
    for name in ("preferences.json", "editor-token", "templates/mine.json"):
        assert (home / SUPPORT / name).read_text() == "mine\n"

    again = _install(installer, env)

    assert again.returncode == 0 and "Moved" not in again.stdout
    removed = subprocess.run(["/bin/sh", str(private / "uninstall.sh")], capture_output=True, text=True, env=env)

    assert removed.returncode == 0, removed.stderr
    # The command that was moved aside is back; what the user made stays.
    assert _names(bin_dir) == ["notes", "other-tool"] and (bin_dir / "notes").read_text() == "theirs\n"
    assert not private.exists() and not (home / OLD_LIBRARY).exists()
    assert (home / SUPPORT / "templates/mine.json").is_file()
    assert _names(home / "Library/LaunchAgents") == [] and _names(home / "Applications") == []


def test_an_upgrade_keeps_the_folders_someone_chose(account, installer):
    home, env = account
    bin_dir, lib_dir, app_dir = home / "bin", home / "tools/notesctl-files", home / "tools/Apps"
    _old_install(home, bin_dir, lib_dir, app_dir=app_dir)

    # The second upgrade reads the folders from the new record, not the old marker.
    for _ in range(2):
        result = _install(installer, env)
        assert result.returncode == 0, result.stderr
        _assert_new_layout(home, bin_dir, lib_dir, ["notesctl", "notes", "nctl", "notectl", "applenotes"])
        assert not (home / ".local").exists() and not (home / PRIVATE_FOLDER).exists()
        assert (app_dir / "NotesCTL Capability Host.app/Contents").is_dir()
        assert not (home / "Applications").exists()

    removed = subprocess.run(["/bin/sh", str(lib_dir / "uninstall.sh")], capture_output=True, text=True, env=env)

    assert removed.returncode == 0, removed.stderr
    assert _names(bin_dir) == [] and not lib_dir.exists() and _names(app_dir) == []


@pytest.mark.parametrize("found_through", ["link", "path"])
def test_an_installer_app_does_not_add_a_second_copy_beside_one_with_its_own_prefix(account, installer, found_through):
    home, env = account
    prefix = home / "tools"
    bin_dir = _old_install(home, prefix=prefix, app_dir=home / "tools/Apps")
    if found_through == "link":
        (home / ".local/bin").mkdir(parents=True)
        (home / ".local/bin/notesctl").symlink_to(bin_dir / "notesctl")
    else:
        env["PATH"] += f":{bin_dir}"
    before = _tree(home)

    result = _install(installer, env)

    assert result.returncode == 1
    assert f"@@notesctl error prefix_not_home NotesCTL is already installed in {prefix}" in result.stdout
    assert _tree(home) == before


def test_a_record_from_another_account_is_not_followed(account, installer, tmp_path):
    """Migration Assistant can give the same files a new home folder."""
    home, env = account
    _old_install(home)
    record = home / ".local/bin/.notesctl-runtime-paths.json"
    record.write_text(record.read_text().replace(str(home), str(tmp_path / "old-home")))
    (home / "Library/LaunchAgents" / JOBS[0]).write_bytes(
        plistlib.dumps({"ProgramArguments": [str(tmp_path / "old-home/.local/bin/notesctl-editor")]})
    )

    result = _install(installer, env)

    assert result.returncode == 0, result.stderr
    _assert_new_layout(home, home / ".local/bin", home / PRIVATE_FOLDER, ["notesctl", "notes", "nctl", "notectl", "applenotes"])
    assert not (tmp_path / "old-home").exists()


@pytest.mark.parametrize("folder", [
    ".local/bin", "Applications", "Library/LaunchAgents", PRIVATE_FOLDER, f"{PRIVATE_FOLDER}/notesctl/mcp",
    f"{PRIVATE_FOLDER}/alias-backups", f"{SUPPORT}/desktop",
])
def test_uninstall_checks_every_folder_before_it_removes_anything(account, installer, folder):
    home, env = account
    assert _install(installer, env).returncode == 0
    _write(home, (f"{PRIVATE_FOLDER}/alias-backups/notes", f"{SUPPORT}/desktop/settings.json"), "mine\n")
    before = _tree(home)
    (home / folder).chmod(0o555)

    try:
        result = subprocess.run(
            ["/bin/sh", str(home / PRIVATE_FOLDER / "uninstall.sh")], capture_output=True, text=True, env=env
        )
    finally:
        (home / folder).chmod(0o755)

    assert result.returncode == 1
    assert "Nothing was removed" in result.stderr.splitlines()[-1] and str(home / folder) in result.stderr
    assert _tree(home) == before


@pytest.mark.parametrize("shape", ["command", "folder", "same-folder"])
def test_an_upgrade_follows_links_between_command_folders(account, installer, shape):
    home, env = account
    linked = home / ".local/bin"
    linked.parent.mkdir()
    if shape == "command":  # ~/.local/bin/notesctl -> ~/bin/notesctl
        bin_dir = _old_install(home, home / "bin")
        linked.mkdir()
        (linked / "notesctl").symlink_to(bin_dir / "notesctl")
        (home / "Library/LaunchAgents" / JOBS[0]).unlink()
    elif shape == "folder":  # ~/.local/bin -> ~/bin
        (home / "bin").mkdir()
        linked.symlink_to(home / "bin")
        bin_dir = _old_install(home)
    else:  # ~/bin -> ~/.local/bin
        bin_dir = _old_install(home)
        (home / "bin").symlink_to(linked)

    result = _install(installer, env)

    assert result.returncode == 0, result.stderr
    _assert_new_layout(home, bin_dir, home / PRIVATE_FOLDER, ["notesctl", "notes", "nctl", "notectl", "applenotes"])
    assert linked.is_symlink() == (shape == "folder")
    for folder in (home / "bin", linked):
        version = subprocess.run([str(folder / "notesctl"), "--version"], capture_output=True, text=True, env=env)
        assert version.stdout.startswith("notesctl "), version.stderr


def test_a_command_or_file_that_is_not_ours_is_left_alone(account, installer):
    home, env = account
    bin_dir = _old_install(home)
    (bin_dir / "notes").unlink()
    _write(bin_dir, ("notes",), "theirs\n")
    _write(home / OLD_LIBRARY, ("my-notes.txt",), "theirs\n")

    result = _install(installer, env)

    assert result.returncode == 0, result.stderr
    _assert_new_layout(home, bin_dir, home / PRIVATE_FOLDER, ["notesctl", "notes", "nctl", "notectl", "applenotes"])
    assert (bin_dir / "notes").read_text() == "theirs\n"
    assert f"Left {bin_dir / 'notes'} alone" in result.stdout
    assert _names(home / OLD_LIBRARY) == ["my-notes.txt"]
    assert f"Left {home / OLD_LIBRARY} in place" in result.stderr


@pytest.mark.parametrize("how", ["old-record", "linked-private-folder", "named-like-the-editor", "named-like-a-record"])
def test_a_folder_that_only_looks_like_our_library_is_left_alone(account, installer, how):
    home, env = account
    theirs = home / "theirs"
    _write(theirs, (
        "runtime/mine", "uninstall.sh", "NotesCTL Editor/work.txt", "alias-backups/notes", ".DS_Store",
    ) if "named-like" not in how else (f"{'NotesCTL Editor' if 'editor' in how else '.notesctl-build-report.json'}/work.txt",), "theirs\n")
    before = _tree(theirs)
    if how == "old-record":
        bin_dir = _old_install(home)
        (bin_dir / ".notesctl-lib-dir").write_text(f"{theirs}\n", encoding="utf-8")
        assert _install(installer, env).returncode == 0
        assert _tree(theirs) == before
        (bin_dir / ".notesctl-lib-dir").write_text(f"{theirs}\n", encoding="utf-8")
    else:
        (home / SUPPORT).mkdir(parents=True)
        (home / PRIVATE_FOLDER).symlink_to(theirs)
        result = _install(installer, env)
        assert result.returncode == 1 and "@@notesctl error library_not_ours" in result.stdout
        assert _tree(theirs) == before

    removed = subprocess.run(["/bin/sh", str(ROOT / "uninstall.sh")], capture_output=True, text=True, env=env)

    assert removed.returncode == 0, removed.stderr
    assert _tree(theirs) == before


def test_a_leftover_that_cannot_be_removed_does_not_undo_a_finished_upgrade(account, installer):
    home, env = account
    bin_dir = _old_install(home)
    locked = home / OLD_LIBRARY / ".DS_Store"
    locked.write_text("finder\n", encoding="utf-8")
    subprocess.run(["/usr/bin/chflags", "uchg", str(locked)], check=True)
    try:
        result = _install(installer, env)
    finally:
        subprocess.run(["/usr/bin/chflags", "nouchg", str(locked)], check=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "restored" not in result.stderr and f"Left {home / OLD_LIBRARY} in place" in result.stderr
    _assert_new_layout(home, bin_dir, home / PRIVATE_FOLDER, ["notesctl", "notes", "nctl", "notectl", "applenotes"])


def test_a_source_upgrade_finds_an_install_with_its_own_prefix(tmp_path):
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, "#!/bin/sh\nfor last; do :; done\nwhile [ \"$1\" != -o ]; do shift; done\nprintf new > \"$2\"\n")
    home = tmp_path / "home"
    prefix = home / "my tools"
    bin_dir = _old_install(home, prefix=prefix)
    env.pop("PREFIX")
    env["HOME"] = str(home)
    env["PATH"] += f":{bin_dir}"

    result = subprocess.run(["/bin/sh", str(ROOT / "install.sh"), "--from-source"], capture_output=True, text=True, env=env, timeout=120)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (prefix / PRIVATE_FOLDER / "notesctl/cli.py").is_file() and not (prefix / OLD_LIBRARY).exists()
    assert not (home / ".local").exists() and not (home / PRIVATE_FOLDER).exists()


@pytest.mark.parametrize("problem", ["foreign", "foreign-link", "unwritable"])
def test_an_install_that_cannot_place_its_command_changes_nothing(account, installer, problem):
    home, env = account
    bin_dir = _old_install(home)
    command = bin_dir / "notesctl"
    if problem == "unwritable":
        bin_dir.chmod(0o555)
        error = f"folder_not_writable NotesCTL can't write to {bin_dir}"
    else:
        command.unlink()
        _write(home, ("theirs/notesctl",), "#!/bin/sh\necho theirs\n")
        if problem == "foreign":
            shutil.copy(home / "theirs/notesctl", command)
        else:
            command.symlink_to(home / "theirs/notesctl")
        error = f"launcher_conflict {command} is not NotesCTL's command, so nothing was changed"
    before = _tree(home)

    try:
        result = _install(installer, env)
    finally:
        bin_dir.chmod(0o755)

    assert result.returncode == 1
    assert f"@@notesctl error {error}" in result.stdout
    assert _tree(home) == before


@pytest.mark.parametrize(("number", "status"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_stopped_install_reports_it_and_puts_the_old_one_back(tmp_path, account, installer, number, status):
    """A signal that arrives between two steps used to look like a success."""
    home, env = account
    _old_install(home)
    marker = home / SUPPORT / "editor-active"
    marker.write_text("active\n", encoding="utf-8")
    before = _tree(home)
    # Signal only the installer, right after its last service stops. The step itself succeeds.
    _executable(
        Path(env["PATH"].split(":", 1)[0]) / "rm",
        f'#!/bin/sh\n/bin/rm "$@" || exit\n[ "$*" != "-f {marker}" ] || kill -{int(number)} "$PPID"\n',
    )

    result = _install(installer, env)

    assert result.returncode == status
    assert "@@notesctl error interrupted Stopped. Nothing was installed" in result.stdout
    assert _tree(home) == before


def test_a_folder_on_path_that_nobody_may_open_is_skipped(account, installer):
    # /usr/local/bin belongs to root and is closed to everyone else on some Macs.
    home, env = account
    closed = home / "closed"
    closed.mkdir()
    (closed / "notesctl").write_text("not for you\n", encoding="utf-8")
    closed.chmod(0)
    env["PATH"] = f"{closed}:{env['PATH']}"
    try:
        for _run in ("install", "upgrade"):
            result = _install(installer, env)
            assert result.returncode == 0, result.stdout + result.stderr
            assert "ermission denied" not in result.stdout + result.stderr
        command = home / ".local/bin/notesctl"
        for arguments in (["--version"], ["mcp", "status", "--json"], ["mcp", "install", "--all", "--dry-run", "--json"]):
            ran = subprocess.run([str(command), *arguments], capture_output=True, text=True, env=env, timeout=60)
            assert "ermission denied" not in ran.stdout + ran.stderr, arguments
            assert "Traceback" not in ran.stderr, arguments
        assert _names(home / ".local/bin") == ["nctl", "notes", "notesctl"]
        removed = subprocess.run(
            ["/bin/sh", str(home / PRIVATE_FOLDER / "uninstall.sh")], capture_output=True, text=True, env=env
        )
        assert removed.returncode == 0, removed.stdout + removed.stderr
    finally:
        closed.chmod(0o700)


def test_the_suite_refuses_to_install_outside_a_temporary_folder(account):
    _home, env = account
    for name in ("HOME", "ZDOTDIR", "PREFIX", "NOTESCTL_LAUNCH_AGENT_DIR"):
        with pytest.raises(RuntimeError, match="not a temporary folder"):
            subprocess.run(["/bin/sh", "/nonexistent/install.sh"], env={**env, name: "/Users/Shared/notesctl-guard"})

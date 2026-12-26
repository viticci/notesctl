"""Exercise the real Terminal bootstrap with an isolated, fake payload."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize(
    "outcome,answers,code,calls,path,migrated",
    [
        (0, "\n\n", 0, 1, True, False),
        (0, "n\n\n", 0, 1, False, False),
        (1, "y\n\n", 1, 1, True, False),
        (3, "y\nn\n\n", 3, 1, True, False),
        (3, "n\ny\n\n", 0, 2, False, True),
    ],
)
def test_bootstrap_preserves_choices_and_only_opens_setup_after_success(tmp_path, outcome, answers, code, calls, path, migrated):
    app = tmp_path / "A user's Install NotesCTL.app"
    payload = app / "Contents/Resources/Payload/install.sh"
    payload.parent.mkdir(parents=True)
    payload.write_text('''#!/bin/sh
[ "$1" != --print-bin-dir ] || { printf '%s\\n' "$HOME/.local/bin"; exit 0; }
printf '%s\\n' "$@" >> "$HOME/arguments"
echo call >> "$HOME/calls"
case " $* " in *" --migrate-signing "*) exit 0 ;; esac
exit "$TEST_OUTCOME"
''')
    binary = tmp_path / ".local/bin/notesctl"
    binary.parent.mkdir(parents=True)
    binary.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$HOME/setup"\n')
    binary.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts/install-from-dmg.sh"), str(app)],
        input=answers, text=True, capture_output=True,
        env={**os.environ, "HOME": str(tmp_path), "TEST_OUTCOME": str(outcome), "PATH": "/usr/bin:/bin"}, timeout=10,
    )
    assert result.returncode == code, result.stdout + result.stderr
    args = (tmp_path / "arguments").read_text().splitlines()
    assert str(app) in args
    assert ("--add-to-path" in args) == path
    assert ("--migrate-signing" in args) == migrated
    assert len((tmp_path / "calls").read_text().splitlines()) == calls
    assert (tmp_path / "setup").exists() == (code == 0)
    if code == 0:
        assert (tmp_path / "setup").read_text() == "onboard\n"


def _app_with_commands_in(tmp_path: Path, bin_dir: Path) -> Path:
    payload = tmp_path / "Install NotesCTL.app/Contents/Resources/Payload/install.sh"
    payload.parent.mkdir(parents=True)
    payload.write_text(
        f"#!/bin/sh\n[ \"$1\" != --print-bin-dir ] || {{ echo '{bin_dir}'; exit 0; }}\n"
        'printf "%s\\n" "$@" > "$HOME/arguments"\n'
    )
    bin_dir.mkdir(parents=True)
    (bin_dir / "notesctl").write_text('#!/bin/sh\necho "$0" > "$HOME/setup"\n')
    (bin_dir / "notesctl").chmod(0o755)
    return tmp_path / "Install NotesCTL.app"


@pytest.mark.parametrize("found_through", ["folder", "link"])
def test_bootstrap_does_not_ask_about_path_when_the_command_already_works(tmp_path, found_through):
    bin_dir = tmp_path / "my commands"
    app = _app_with_commands_in(tmp_path, bin_dir)
    folder = bin_dir
    if found_through == "link":
        folder = tmp_path / "links"
        folder.mkdir()
        (folder / "notesctl").symlink_to(bin_dir / "notesctl")

    result = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts/install-from-dmg.sh"), str(app)],
        input="\n", text=True, capture_output=True, timeout=10,
        env={**os.environ, "HOME": str(tmp_path), "PATH": f"{folder}:/usr/bin:/bin"},
    )

    assert result.returncode == 0, result.stderr
    assert "--add-to-path" not in (tmp_path / "arguments").read_text()
    # Setup opens from the folder the installer names, not always ~/.local/bin.
    assert (tmp_path / "setup").read_text() == f"{bin_dir}/notesctl\n"


def test_bootstrap_eof_does_not_install(tmp_path):
    app = _app_with_commands_in(tmp_path, tmp_path / "bin")
    result = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts/install-from-dmg.sh"), str(app)],
        input="", text=True, capture_output=True, timeout=10,
        env={**os.environ, "HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert not (tmp_path / "arguments").exists()
    assert result.returncode == 1
    assert "Installation stopped" not in result.stdout

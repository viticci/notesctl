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
        env={**os.environ, "HOME": str(tmp_path), "TEST_OUTCOME": str(outcome)}, timeout=10,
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


def test_bootstrap_eof_does_not_install(tmp_path):
    result = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts/install-from-dmg.sh"), "/missing.app"],
        input="", text=True, capture_output=True, env={**os.environ, "HOME": str(tmp_path)}, timeout=10,
    )
    assert result.returncode == 1
    assert "Installation stopped" not in result.stdout

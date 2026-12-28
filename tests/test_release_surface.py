import importlib.util
import json
import os
import plistlib
import pwd
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
from importlib.resources import files
from pathlib import Path

from notesctl import VERSION
from notesctl.runtime import resolve_binary_path
from tests.fixtures import build_basic_store


ROOT = Path(__file__).parents[1]
CLIENT_LAUNCHERS = ("notesctl", "notesctl-editor")
# Installed by earlier builds; an upgrade must remove them.
RETIRED_LAUNCHERS = ("notesctl-resolver", "notesctl-read-broker")
CLI_ALIASES = ("notes", "nctl")
# Installed before 1.2.0. An upgrade keeps them; a new install has neither.
OLD_CLI_ALIASES = ("notectl", "applenotes")
PRIVATE_FOLDER = "Library/Application Support/NotesCTL/Client"
OLD_LIBRARY = ".local/share/notesctl"
# What tells the installer that a launcher is NotesCTL's own.
OUR_LAUNCHER = "# NOTESCTL_LIB_DIR\n"
INSTALLER_SOURCE_FILES = (
    "install.sh",
    "uninstall.sh",
    "bin/notesctl",
    "bin/notesctl-editor",
    "notesctl-bridge.swift",
    "notesctl-private.m",
    "notesctl-permissions.swift",
    "notesctl-permissions-Info.plist",
    "notesctl-pasteboard.swift",
    "notesctl-transcribe.swift",
    "notesctl-url-handler.swift",
    "notesctl-python-runtime.c",
    "scripts/bootstrap_python.sh",
    "scripts/python-runtime.json",
    "scripts/prepare_python_runtime.py",
    "scripts/build_capability_archive.py",
    "scripts/paperkit_toolchain.py",
    "scripts/build_payload.sh",
    "scripts/download_release.sh",
    "scripts/sign_payload.py",
    "scripts/local_signing.py",
    "notesctl-apple-events.entitlements",
    "notesctl-url-handler-Info.plist",
    "notesctl-link-service-Info.plist",
    "notesctl-link-setup.swift",
    "notesctl-link-setup-Info.plist",
    "notesctl-resolver-launchagent.plist",
    "notesctl-read-broker-launchagent.plist",
    "notesctl-editor-launchagent.plist",
    "notesctl-pencilkit.m",
    "notesctl-paper.m",
    "notesctl-paperkit-decode.swift",
    "notesctl-paperkit-create.swift",
    "notesctl-paperkit-create-main.swift",
    "notesctl-pencilkit-Info.plist",
)


BUILD_PAYLOAD = ROOT / "scripts/build_payload.sh"


def _build_source() -> str:
    return BUILD_PAYLOAD.read_text(encoding="utf-8")


def _executable(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path


def _polyglot_quote(value: str) -> str:
    pieces: list[str] = []
    plain: list[str] = []

    def flush_plain() -> None:
        if plain:
            pieces.append("'" + "".join(plain) + "'")
            plain.clear()

    for character in value:
        if character == "'":
            flush_plain()
            pieces.append('"\'"')
        elif character == "\\":
            flush_plain()
            pieces.append('"\\\\"')
        else:
            plain.append(character)
    flush_plain()
    return "".join(pieces)


def _capability_python_validator_source() -> str:
    build = _build_source()
    start = build.index("import grp\n", build.index("CAPABILITY_PYTHON_PATH="))
    end = build.index("\nPY\n}", start)
    return build[start:end]


def _python_preflight(tmp_path: Path, *, replacements: dict[str, str] | None = None) -> Path:
    """Run the real build preflight without compiling, signing, or writing."""
    source = _build_source().split("\nfor required_path in \\\n", 1)[0]
    source = source.replace("MANAGED_PYTHON=1", "MANAGED_PYTHON=0")
    source = source.replace('[ -n "$OUTPUT" ] || { usage >&2; exit 2; }\n', "")
    substitutions = {}
    for index, (original, replacement) in enumerate((replacements or {}).items()):
        marker = f"__PREFLIGHT_REPLACEMENT_{index}__"
        source = source.replace(original, marker)
        substitutions[marker] = replacement
    # Keep interpreter discovery independent of Python installations on the test Mac.
    source = source.replace(
        "/Library/Frameworks/Python.framework/Versions/",
        f"{tmp_path}/missing-framework/Versions/",
    ).replace("/usr/local/bin/python3.13", f"{tmp_path}/missing-local-python")
    source = source.replace("/opt/homebrew/bin/python3.13", f"{tmp_path}/missing-brew-python")
    for marker, replacement in substitutions.items():
        source = source.replace(marker, replacement)
    source += '\nprintf "SELECTED_CLI=%s\\nSELECTED_HOST=%s\\n" "$PYTHON_PATH" "$CAPABILITY_PYTHON_PATH"\n'
    return _executable(tmp_path / "python-preflight.sh", source)


@pytest.mark.parametrize("rejection", ["ownership", "imports"])
def test_python_selection_tries_next_candidate_after_protection_failure(tmp_path, rejection):
    env, bin_dir, _lib_dir = _fake_installer_env(tmp_path, "#!/bin/sh\nexit 1\n")
    env["NOTESCTL_SKIP_LAUNCHSERVICES"] = "0"
    env.pop("NOTESCTL_CAPABILITY_PYTHON", None)
    good_python = str(Path(sys.executable).resolve())
    rejected = _executable(
        tmp_path / "unprotected-python",
        f"#!/bin/sh\nexec {shlex.quote(good_python)} \"$@\"\n"
        if rejection == "ownership" else "#!/bin/sh\nprintf '/unprotected/python-library\\0'\n",
    )
    policy = (
        f"tree_is_protected = lambda path: path == {good_python!r}\n"
        "import_path_is_protected = lambda path: True\n"
        if rejection == "ownership" else
        "tree_is_protected = lambda path: True\n"
        "import_path_is_protected = lambda path: path != '/unprotected/python-library'\n"
    )
    script = _python_preflight(tmp_path, replacements={
        "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3": str(rejected),
        "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3": good_python,
        "candidate, simulation = sys.argv[1:]": (
            # Test selection independently of the CI user's filesystem ownership.
            policy + "candidate, simulation = sys.argv[1:]"
        ),
    })

    result = subprocess.run(["/bin/sh", str(script)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr
    assert f"SELECTED_HOST={good_python}" in result.stdout
    assert f"Rejected permission-app Python {str(rejected)!r}:" in result.stderr
    assert not bin_dir.parent.parent.exists()


@pytest.mark.parametrize("path_python", ["missing", "old"])
def test_python_selection_finds_framework_when_path_python_is_unusable(tmp_path, path_python):
    env, bin_dir, _lib_dir = _fake_installer_env(tmp_path, "#!/bin/sh\nexit 1\n")
    fake_bin = Path(env["PATH"].split(":")[0])
    _executable(fake_bin / "python3", "#!/bin/sh\necho 'Python 3.12.9' >&2\nexit 1\n")
    if path_python == "missing":
        (fake_bin / "python3").unlink()
        # No /usr/bin fallback: only the read-only preflight's shell utilities.
        (fake_bin / "dirname").symlink_to("/usr/bin/dirname")
        env["PATH"] = str(fake_bin)
    good_python = str(Path(sys.executable).resolve())
    env["NOTESCTL_CAPABILITY_PYTHON"] = good_python
    script = _python_preflight(tmp_path, replacements={
        "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3": good_python,
    })

    result = subprocess.run(["/bin/sh", str(script)], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr
    assert f"SELECTED_CLI={good_python}" in result.stdout
    assert not bin_dir.parent.parent.exists()


def _capability_python_policy() -> dict[str, object]:
    source = _capability_python_validator_source()
    definitions = source[: source.index("candidate, simulation = sys.argv[1:]")]
    namespace: dict[str, object] = {}
    exec(compile(definitions, "<capability-python-policy>", "exec"), namespace)
    return namespace


def _assert_installed_client_launchers(
    bin_dir: Path,
    lib_dir: Path,
    *,
    expected_python: Path,
    hostile_cwd: Path,
) -> None:
    expected_line = (
        f'"exec" {_polyglot_quote(str(expected_python))} '
        '"-I" "-S" "$0" "$@"'
    )
    hostile_cwd.mkdir(parents=True, exist_ok=True)
    environment = {
        "HOME": str(hostile_cwd / "unrelated home"),
        "NOTESCTL_LIB_DIR": str(hostile_cwd / "wrong library"),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONHOME": str(hostile_cwd / "hostile python home"),
        "PYTHONPATH": str(hostile_cwd / "hostile python path"),
        "PYTHONSTARTUP": str(hostile_cwd / "hostile startup.py"),
    }

    for name in CLIENT_LAUNCHERS:
        launcher = bin_dir / name if name == "notesctl" else lib_dir / "NotesCTL Editor"
        assert launcher.is_file() and not launcher.is_symlink()
        assert stat.S_IMODE(launcher.stat().st_mode) == 0o755
        lines = launcher.read_text(encoding="utf-8").splitlines()
        assert lines[:2] == ["#!/bin/sh", expected_line]
        compile("\n".join(lines) + "\n", str(launcher), "exec")
        arguments = ["--version"] if name == "notesctl" else ["--help"]
        result = subprocess.run(
            [str(launcher), *arguments],
            cwd=hostile_cwd,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"
        if name == "notesctl":
            assert result.stdout.strip() == f"notesctl {VERSION}"

    for name in CLI_ALIASES:
        alias = bin_dir / name
        assert alias.is_symlink() and alias.readlink() == Path("notesctl")
        result = subprocess.run(
            [str(alias), "--version"],
            cwd=hostile_cwd,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"
        assert result.stdout.strip() == f"notesctl {VERSION}"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"notesctl_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _fake_installer_env(
    tmp_path: Path,
    compiler_source: str,
    *,
    native_arch: str = "arm64",
    paths_with_spaces: bool = False,
    python_directory_name: str | None = None,
) -> tuple[dict[str, str], Path, Path]:
    assert native_arch in {"arm64", "x86_64"}
    fake_bin = tmp_path / (
        python_directory_name
        if python_directory_name is not None
        else "fake compiler bin" if paths_with_spaces else "fake-bin"
    )
    fake_bin.mkdir()
    xcode_search_root = tmp_path / "xcode-search"
    xcode_search_root.mkdir()
    _executable(
        fake_bin / "uname",
        "#!/bin/sh\n"
        "case ${1:-} in\n"
        "  -s) printf 'Darwin\\n' ;;\n"
        f"  -m) printf '{native_arch}\\n' ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
    )
    real_python = Path(sys.executable).resolve()
    if python_directory_name is None:
        _executable(
            fake_bin / "python3",
            "#!/bin/sh\n"
            "if [ \"${1:-}\" = \"--version\" ]; then printf 'Python 3.13.0\\n'; fi\n"
            f"exec {shlex.quote(str(real_python))} \"$@\"\n",
        )
        expected_python = real_python
    else:
        shutil.copyfile(real_python, fake_bin / "python3")
        (fake_bin / "python3").chmod(0o755)
        (fake_bin.parent / "pyvenv.cfg").write_text(
            f"home = {Path(sys.base_prefix) / 'bin'}\n"
            "include-system-site-packages = false\n"
            f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
            encoding="utf-8",
        )
        expected_python = (fake_bin / "python3").resolve()
    _executable(fake_bin / "swiftc", compiler_source)
    _executable(fake_bin / "clang", compiler_source)
    prefix = tmp_path / ("prefix with spaces" if paths_with_spaces else "prefix")
    bin_dir = prefix / ".local" / "bin"
    lib_dir = prefix / PRIVATE_FOLDER
    env = os.environ.copy()
    env.pop("NOTESCTL_BIN_DIR", None)
    env.pop("NOTESCTL_LIB_DIR", None)
    env.update(
        {
            "PREFIX": str(prefix),
            "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "NOTESCTL_SKIP_LAUNCHSERVICES": "1",
            "NOTESCTL_TEST_EXPECTED_CLIENT_PYTHON": str(expected_python),
            "NOTESCTL_CAPABILITY_PYTHON": str(expected_python),
            "NOTESCTL_XCODE_SEARCH_ROOTS": str(xcode_search_root),
        }
    )
    return env, bin_dir, lib_dir


def _recording_compiler_source() -> str:
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        "{\n"
        "  printf '%s\\0' \"${0##*/}\" \"$@\"\n"
        "  printf '\\0'\n"
        "} >> \"${NOTESCTL_TEST_COMPILER_LOG:?}\"\n"
        "for argument in \"$@\"; do\n"
        "  if [ -n \"${NOTESCTL_TEST_FAIL_TARGET:-}\" ] && "
        "[ \"$argument\" = \"$NOTESCTL_TEST_FAIL_TARGET\" ]; then\n"
        "    exit 1\n"
        "  fi\n"
        "done\n"
        "output=\n"
        "previous=\n"
        "for argument in \"$@\"; do\n"
        "  if [ \"$previous\" = -o ]; then output=$argument; fi\n"
        "  previous=$argument\n"
        "done\n"
        "if [ -n \"$output\" ]; then\n"
        "  printf '#!/bin/sh\\nexit 0\\n' > \"$output\"\n"
        "  chmod 0755 \"$output\"\n"
        "fi\n"
    )


def _compiler_invocations(path: Path) -> list[list[str]]:
    return [
        [argument.decode("utf-8") for argument in record.split(b"\0")]
        for record in path.read_bytes().split(b"\0\0")
        if record
    ]


# Each state file holds the plist launchd loaded the job from, which `print`
# reports as "path = <plist>" the way launchctl does.
FAKE_LAUNCHCTL = (
    "#!/bin/sh\n"
    "set -eu\n"
    "state=${NOTESCTL_TEST_LAUNCHCTL_STATE_DIR:?}\n"
    "case ${1:-} in\n"
    "  print) label=${2##*/}; [ -e \"$state/$label\" ]; printf '%s = {\\n\\tpath = %s\\n}\\n' \"$2\" \"$(cat \"$state/$label\")\" ;;\n"
    "  bootout) label=${2##*/}; rm -f \"$state/$label\" ;;\n"
    "  bootstrap) plist=$3; label=${plist##*/}; label=${label%.plist}; printf '%s\\n' \"$plist\" > \"$state/$label\" ;;\n"
    "  *) exit 2 ;;\n"
    "esac\n"
)


def _enable_fake_launch_services(
    tmp_path: Path, env: dict[str, str], labels: tuple[str, ...]
) -> Path:
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    state_dir = tmp_path / "launchctl-state"
    state_dir.mkdir()
    agents = Path(env.get("PREFIX") or env["HOME"]) / "Library/LaunchAgents"
    for label in labels:
        (state_dir / label).write_text(f"{agents / label}.plist\n", encoding="utf-8")
    _executable(fake_bin / "launchctl", FAKE_LAUNCHCTL)
    _executable(
        fake_bin / "codesign",
        "#!/bin/sh\n"
        "[ \"${1:-}\" != -dvvv ] || printf 'Authority=NotesCTL Test Certificate\\n' >&2\n"
        "exit 0\n",
    )
    env["NOTESCTL_SKIP_LAUNCHSERVICES"] = "0"
    env["NOTESCTL_TEST_LAUNCHCTL_STATE_DIR"] = str(state_dir)
    return state_dir


# Every file that states the release version, with the pattern that finds it.
# A release bumps all of them; `uv lock` and `npm run build --prefix ui`
# refresh the lockfile and the built workspace.
VERSION_SOURCES = {
    "pyproject.toml": r'^version = "([^"]+)"',
    "uv.lock": r'name = "notesctl"\nversion = "([^"]+)"',
    "notesctl-permissions.swift": r'let notesCTLVersion = "([^"]+)"',
    "notesctl-url-handler-Info.plist": r"CFBundleShortVersionString</key>\s*<string>([^<]+)<",
    "notesctl-link-service-Info.plist": r"CFBundleShortVersionString</key>\s*<string>([^<]+)<",
    "notesctl-link-setup-Info.plist": r"CFBundleShortVersionString</key>\s*<string>([^<]+)<",
    "notesctl-pencilkit-Info.plist": r"CFBundleShortVersionString</key>\s*<string>([^<]+)<",
    "notesctl-installer-Info.plist": r"CFBundleShortVersionString</key>\s*<string>([^<]+)<",
    "plugins/notesctl/plugin.json": r'"version": "([^"]+)"',
    "plugins/claude-code/.claude-plugin/plugin.json": r'"version": "([^"]+)"',
    "docs/hermes/manifest.yaml": r'^  version: "([^"]+)"',
    "ui/package.json": r'"version": "([^"]+)"',
    "ui/package-lock.json": r'"version": "([^"]+)"',
    "ui/src/bridge.ts": r'name: "NotesCTL", version: "([^"]+)"',
    "notesctl/mcp_assets/notesctl-workspace.html": r'name:"NotesCTL",version:"([^"]+)"',
}


def test_every_version_string_matches_the_release():
    stated = {}
    for relative_path, pattern in VERSION_SOURCES.items():
        match = re.search(pattern, (ROOT / relative_path).read_text(encoding="utf-8"), re.MULTILINE)
        stated[relative_path] = match.group(1) if match else None

    assert stated == dict.fromkeys(VERSION_SOURCES, VERSION)


def test_common_native_apps_declare_the_tahoe_minimum():
    for relative_path in (
        "notesctl-link-setup-Info.plist",
        "notesctl-url-handler-Info.plist",
        "notesctl-link-service-Info.plist",
    ):
        with (ROOT / relative_path).open("rb") as handle:
            payload = plistlib.load(handle)
        assert payload["LSMinimumSystemVersion"] == "26.0"


def test_the_setup_window_embeds_its_menu_bar_name_and_no_identifier():
    # With an identifier, macOS could take the helper for a different program than before.
    with (ROOT / "notesctl-permissions-Info.plist").open("rb") as handle:
        assert plistlib.load(handle) == {"CFBundleName": "NotesCTL"}
    assert '__info_plist -Xlinker "$SOURCE_DIR/notesctl-permissions-Info.plist"' in _build_source()


def test_documentation_states_the_current_private_helper_protocol_version():
    """The version sentences must track the code, not the last person to notice.

    The protocol is repeated across user and agent documentation. A reader
    pairing a client against a stale number would build the wrong handshake,
    so assert every normative mention. The helper's own `#define` is checked
    too: Python and the compiled helper must agree or every deep write fails.
    """
    from notesctl.private import PRIVATE_PROTOCOL_VERSION

    version = str(PRIVATE_PROTOCOL_VERSION)

    helper_source = (ROOT / "notesctl-private.m").read_text(encoding="utf-8")
    assert f"#define NOTESCTL_PRIVATE_PROTOCOL_VERSION {version}" in helper_source

    private_doc = (ROOT / "docs" / "private-helper.md").read_text(encoding="utf-8")
    assert f"Protocol version: **{version}**" in private_doc
    assert f'"protocolVersion": {version},' in private_doc

    commands_doc = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
    assert f"protocol-version-{version} handshake" in commands_doc

    architecture_doc = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    assert f"protocol-version-{version} handshake" in architecture_doc

    research_doc = (ROOT / "docs" / "research.md").read_text(encoding="utf-8")
    assert f"protocol-version-{version} handshake" in research_doc

    for relative_path in ("docs/install.md", "SKILL.md"):
        text = (ROOT / relative_path).read_text(encoding="utf-8")
        assert f"(currently {version})" in text


def test_private_helper_handshake_example_tracks_the_complete_action_contract():
    from notesctl.bridge import BRIDGE_PROTOCOL_VERSION, REQUIRED_BRIDGE_ACTIONS
    from notesctl.private import PRIVATE_PROTOCOL_VERSION, REQUIRED_PRIVATE_ACTIONS

    documentation = (ROOT / "docs/private-helper.md").read_text(encoding="utf-8")
    example = documentation.split("**Success response** (exit 0)\n\n```json\n", 1)[1].split(
        "\n```", 1
    )[0]
    payload = json.loads(example)
    assert payload["supportedActions"] == sorted(REQUIRED_PRIVATE_ACTIONS)

    commands = (ROOT / "docs/commands.md").read_text(encoding="utf-8")
    skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
    permissions = (ROOT / "docs/permissions.md").read_text(encoding="utf-8")
    public_contract = f"public protocol {BRIDGE_PROTOCOL_VERSION} with all {len(REQUIRED_BRIDGE_ACTIONS)} bridge actions"
    private_contract = (
        f"private protocol {PRIVATE_PROTOCOL_VERSION} with all "
        f"{len(REQUIRED_PRIVATE_ACTIONS)} private actions"
    )
    for text in (commands, skill, permissions):
        normalized = " ".join(text.split())
        assert public_contract in normalized
        assert private_contract in normalized


def test_entry_point_documentation_names_every_installed_cli_alias():
    documents = [ROOT / name for name in ("README.md", "SKILL.md", "docs/install.md", "docs/commands.md")]
    for document in documents:
        text = document.read_text(encoding="utf-8")
        assert set(CLI_ALIASES) <= set(
            re.findall(r"`([a-z]+)`", text)
        ), document


def test_template_editor_assets_are_package_data():
    asset_dir = files("notesctl").joinpath("template_editor_assets")
    assert {asset.name for asset in asset_dir.iterdir()} >= {"index.html", "app.js", "style.css"}


def test_source_launchers_remain_directly_executable_with_supported_python(tmp_path):
    python_bin = tmp_path / "python-bin"
    python_bin.mkdir()
    (python_bin / "python3").symlink_to(Path(sys.executable).resolve())
    environment = {
        "HOME": str(tmp_path / "home"),
        "NOTESCTL_LIB_DIR": str(ROOT),
        "PATH": f"{python_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
    }

    for name in CLIENT_LAUNCHERS:
        launcher = ROOT / "bin" / name
        assert stat.S_IMODE(launcher.stat().st_mode) == 0o755
        arguments = ["--version"] if name == "notesctl" else ["--help"]
        result = subprocess.run(
            [str(launcher), *arguments],
            cwd=tmp_path,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"
        if name == "notesctl":
            assert result.stdout.strip() == f"notesctl {VERSION}"


def _assert_installed_package_matches_source(lib_dir: Path) -> None:
    source_root = ROOT / "notesctl"
    installed_root = lib_dir / "notesctl"

    def inventory(root: Path) -> dict[Path, bytes]:
        return {
            path.relative_to(root): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file()
            and "__pycache__" not in path.parts
            and path.suffix != ".pyc"
            # Finder metadata in a checkout is not package content.
            and path.name != ".DS_Store"
            and not path.name.startswith("._")
        }

    source = inventory(source_root)
    installed = inventory(installed_root)
    assert installed.keys() == source.keys()
    assert installed == source
    svg_source = installed[Path("svg_import.py")]
    for exported_constant in (
        b"MAX_PATH_SEGMENTS",
        b"MAX_DASH_WORK",
        b"MAX_SCAN_WORK",
    ):
        assert exported_constant in svg_source


def test_installer_rejects_old_python_without_creating_destination(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python3"
    fake_python.write_text(
        "#!/bin/sh\n"
        "if [ \"${1:-}\" = \"--version\" ]; then echo 'Python 3.12.9'; fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env["PREFIX"] = str(prefix)
    env["PATH"] = f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"

    result = subprocess.run(
        ["/bin/sh", str(_python_preflight(tmp_path))],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "Python 3.13 or newer is required" in result.stderr
    assert not prefix.exists()


def test_installer_rejects_missing_python_without_creating_destination(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "dirname").symlink_to("/usr/bin/dirname")
    _executable(
        fake_bin / "uname",
        "#!/bin/sh\n"
        "case ${1:-} in\n"
        "  -s) printf 'Darwin\\n' ;;\n"
        "  -m) printf 'arm64\\n' ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
    )
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env.update({"PREFIX": str(prefix), "PATH": str(fake_bin)})

    result = subprocess.run(
        ["/bin/sh", str(_python_preflight(tmp_path))],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "python3 was not found" in result.stderr
    assert not prefix.exists()


def test_installer_rejects_an_unsafe_canonical_python_path_before_writing(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    _executable(
        fake_bin / "uname",
        "#!/bin/sh\n"
        "case ${1:-} in\n"
        "  -s) printf 'Darwin\\n' ;;\n"
        "  -m) printf 'arm64\\n' ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
    )
    real_python = Path(sys.executable).resolve()
    unsafe_python = fake_bin / "validated-python "
    shutil.copyfile(real_python, unsafe_python)
    unsafe_python.chmod(0o755)
    (fake_bin.parent / "pyvenv.cfg").write_text(
        f"home = {Path(sys.base_prefix) / 'bin'}\n"
        "include-system-site-packages = false\n"
        f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
        encoding="utf-8",
    )
    probe = subprocess.run(
        [str(unsafe_python), "-I", "-S", "-c", "import sys; print(sys.executable)"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout == f"{unsafe_python}\n"
    _executable(
        fake_bin / "python3",
        f"#!/bin/sh\nexec {shlex.quote(str(unsafe_python))} \"$@\"\n",
    )
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env.update(
        {
            "PREFIX": str(prefix),
            "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        }
    )

    result = subprocess.run(
        ["/bin/sh", str(_python_preflight(tmp_path))],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "Python 3.13 or newer is required" in result.stderr
    assert not prefix.exists()


def test_installer_rejects_non_macos_without_creating_destination(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uname = fake_bin / "uname"
    fake_uname.write_text("#!/bin/sh\nprintf 'Linux\\n'\n", encoding="utf-8")
    fake_uname.chmod(0o755)
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env["PREFIX"] = str(prefix)
    env["PATH"] = f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "notesctl supports macOS only (found Linux)" in result.stderr
    assert not prefix.exists()


def test_capability_python_group_write_is_limited_to_root_only_wheel():
    policy = _capability_python_policy()
    protected = policy["component_is_protected"]
    assert callable(protected)
    no_acl = policy["path_has_no_extended_acl"]
    assert callable(no_acl)

    wheel_directory = Path("/")
    assert no_acl(str(wheel_directory))
    root_wheel = SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o775)
    root_staff = SimpleNamespace(st_uid=0, st_gid=20, st_mode=stat.S_IFDIR | 0o775)
    root_admin = SimpleNamespace(st_uid=0, st_gid=80, st_mode=stat.S_IFDIR | 0o775)
    world_writable = SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o777)
    user_owned = SimpleNamespace(
        st_uid=os.getuid(), st_gid=0, st_mode=stat.S_IFDIR | 0o775
    )

    assert protected(str(wheel_directory), root_wheel)
    assert not protected(str(wheel_directory), root_staff)
    assert not protected(str(wheel_directory), root_admin)
    assert not protected(str(wheel_directory), world_writable)
    if os.getuid() != 0:
        assert not protected(str(wheel_directory), user_owned)


@pytest.mark.parametrize(
    ("primary_gid", "effective_gid", "supplementary_gids"),
    ((0, 20, []), (20, 0, []), (20, 20, [12, 0, 80])),
)
def test_capability_python_rejects_installer_with_any_gid_zero_membership(
    monkeypatch, primary_gid, effective_gid, supplementary_gids
):
    policy = _capability_python_policy()
    policy_os = policy["os"]
    monkeypatch.setattr(policy_os, "getgid", lambda: primary_gid)
    monkeypatch.setattr(policy_os, "getegid", lambda: effective_gid)
    monkeypatch.setattr(policy_os, "getgroups", lambda: supplementary_gids)

    assert not policy["root_only_wheel"]()


def test_missing_capability_python_import_path_validates_existing_ancestor(tmp_path):
    policy = _capability_python_policy()
    existing = tmp_path / "existing"
    existing.mkdir()
    missing = existing / "future" / "python313.zip"
    checked: list[str] = []

    def record_tree(path):
        checked.append(path)
        return True

    policy["tree_is_protected"] = record_tree

    assert policy["import_path_is_protected"](str(missing))
    assert checked == [str(existing.resolve())]
    validator = _capability_python_validator_source()
    candidate_check = validator.split("check = r'''", 1)[1].split("'''", 1)[0]
    assert "os.path.exists(entry)" not in candidate_check


def test_capability_python_policy_rejects_extended_acl(tmp_path):
    policy = _capability_python_policy()
    protected = policy["component_is_protected"]
    assert callable(protected)
    path = tmp_path / "acl-component"
    path.touch()
    result = subprocess.run(
        [
            "/bin/chmod",
            "+a",
            f"{pwd.getpwuid(os.getuid()).pw_name} allow write",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"macOS ACL setup unavailable: {result.stderr.strip()}")
    root_wheel = SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFREG | 0o775)

    assert not protected(str(path), root_wheel)


def test_live_prefix_rejects_user_owned_capability_python_before_writing(tmp_path):
    python_bin = tmp_path / "client-python-bin"
    python_bin.mkdir()
    (python_bin / "python3").symlink_to(Path(sys.executable).resolve())
    fake_python = _executable(
        tmp_path / "user-python",
        "#!/bin/sh\nexec /usr/bin/python3 \"$@\"\n",
    )
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env.update(
        {
            "PREFIX": str(prefix),
            "HOME": str(prefix),
            "NOTESCTL_CAPABILITY_PYTHON": str(fake_python),
            "PATH": f"{python_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        }
    )

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "requires a protected root-owned Python" in result.stderr
    assert f"Rejected permission-app Python {str(fake_python)!r}:" in result.stderr
    assert "is owned by UID" in result.stderr
    # A leftover override from the 1.x advice must name itself and its remedy.
    assert "NOTESCTL_CAPABILITY_PYTHON is set, so this installer did not use its own private Python" in result.stderr
    assert "run unset NOTESCTL_CAPABILITY_PYTHON" in result.stderr
    assert "Set NOTESCTL_CAPABILITY_PYTHON to a compliant interpreter" not in result.stderr
    assert not prefix.exists()


def test_html_sidecar_is_declared_as_a_host_only_archive_module():
    builder_path = ROOT / "scripts/build_capability_archive.py"
    spec = importlib.util.spec_from_file_location(
        "notesctl_release_archive_builder",
        builder_path,
    )
    assert spec is not None and spec.loader is not None
    builder = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = builder
    spec.loader.exec_module(builder)

    module = "notesctl.html_sidecar"
    assert module in builder.PACKAGE_MODULES
    assert module in builder.HOST_MODULES
    assert module not in builder.LINK_SERVICE_MODULES
    assert module in builder.LINK_SERVICE_FORBIDDEN_MODULES


def test_stable_signing_failure_preserves_existing_host(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new helper\\n' > \"$output\"\n"
    env, bin_dir, _lib_dir = _fake_installer_env(tmp_path, compiler)
    fake_codesign = Path(env["PATH"].split(":", 1)[0]) / "codesign"
    _executable(fake_codesign, "#!/bin/sh\nexit 1\n")
    env["NOTESCTL_CODESIGN_IDENTITY"] = "Stable Test Identity"
    prefix = tmp_path / "prefix"
    old_app = prefix / "Applications/NotesCTL Capability Host.app"
    old_app.mkdir(parents=True)
    (old_app / "old-generation").write_text("old host\n", encoding="utf-8")
    bin_dir.mkdir(parents=True)
    old_launcher = bin_dir / "notesctl"
    old_launcher.write_text(f"{OUR_LAUNCHER}old launcher\n", encoding="utf-8")

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert "stable Capability Host signing failed" in result.stderr
    assert (old_app / "old-generation").read_text(encoding="utf-8") == "old host\n"
    assert old_launcher.read_text(encoding="utf-8") == f"{OUR_LAUNCHER}old launcher\n"


def test_broken_remembered_identity_shows_codesign_reason_and_both_overrides(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new helper\\n' > \"$output\"\n"
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    env.pop("NOTESCTL_CODESIGN_IDENTITY", None)
    identity = "Apple Development: Test Person (TEAMID1234)"
    # Only ad-hoc signing works: the remembered identity matches two keychain
    # certificates, which codesign explains on stderr.
    _executable(
        Path(env["PATH"].split(":", 1)[0]) / "codesign",
        "#!/bin/sh\n"
        "[ \"$1\" = --verify ] && exit 0\n"
        "identity=\n"
        "previous=\n"
        "for argument in \"$@\"; do [ \"$previous\" != --sign ] || identity=$argument; previous=$argument; done\n"
        "[ -n \"$identity\" ] || exit 0\n"
        "[ \"$identity\" = - ] && exit 0\n"
        "printf '%s: ambiguous (matches two certificates in login.keychain-db)\\n' \"$identity\" >&2\n"
        "exit 1\n",
    )
    old_app = tmp_path / "prefix/Applications/NotesCTL Capability Host.app"
    old_app.mkdir(parents=True)
    (old_app / "old-generation").write_text("old host\n", encoding="utf-8")
    bin_dir.mkdir(parents=True)
    remembered = bin_dir / ".notesctl-url-handler-signing-identity"
    (bin_dir / ".notesctl-lib-dir").touch()
    remembered.write_text(f"{identity}\n", encoding="utf-8")

    failed = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert failed.returncode != 0
    assert f"{identity}: ambiguous (matches two certificates" in failed.stderr
    assert "stable Capability Host signing failed" in failed.stderr
    assert f'"{identity}" is remembered in {remembered};' in failed.stderr
    assert "rerun with NOTESCTL_CODESIGN_IDENTITY=<identity>," in failed.stderr
    assert "or NOTESCTL_CODESIGN_IDENTITY=- for ad-hoc signing" in failed.stderr
    assert (old_app / "old-generation").read_text(encoding="utf-8") == "old host\n"
    assert remembered.read_text(encoding="utf-8") == f"{identity}\n"

    # The documented override recovers, and later runs remember it instead.
    recovered = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env={**env, "NOTESCTL_CODESIGN_IDENTITY": "-"},
    )

    assert recovered.returncode == 0, recovered.stderr
    assert not (old_app / "old-generation").exists()
    assert not remembered.exists()
    assert (lib_dir / remembered.name).read_text(encoding="utf-8") == "-\n"


def test_ad_hoc_upgrade_prints_how_to_renew_full_disk_access(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new helper\\n' > \"$output\"\n"
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, compiler)
    env.pop("NOTESCTL_CODESIGN_IDENTITY", None)
    _executable(Path(env["PATH"].split(":", 1)[0]) / "codesign", "#!/bin/sh\nexit 0\n")
    renewal = "turn NotesCTL Capability Host off and on again"

    def install(**overrides: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
            check=False,
            capture_output=True,
            text=True,
            env={**env, **overrides},
        )
        assert result.returncode == 0, result.stderr
        return result

    first = install()
    upgrade = install()
    stable = install(NOTESCTL_CODESIGN_IDENTITY="Stable Test Identity")

    # A first install gets its grant from onboard; a stable identity keeps it.
    assert renewal not in first.stdout
    assert renewal in upgrade.stdout
    assert "then run notesctl permissions restart-host" in upgrade.stdout
    assert renewal not in stable.stdout


def test_uninstall_proves_all_jobs_quiescent_before_first_runtime_delete():
    uninstall = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
    first_delete = uninstall.index('rm -f "$alias_path"')
    for label in (
        "$READ_BROKER_AGENT_LABEL",
        "$RESOLVER_AGENT_LABEL",
        "$EDITOR_AGENT_LABEL",
        "$URL_HANDLER_AGENT_LABEL",
    ):
        assert uninstall.index(f'stop_and_wait_job "{label}"') < first_delete
    function = uninstall[uninstall.index("stop_and_wait_job()") : first_delete]
    assert 'while launchctl print "$job"' in function
    assert "no NotesCTL runtime files were removed" in function


def test_public_bridge_source_advertises_the_python_action_contract():
    from notesctl.bridge import BRIDGE_PROTOCOL_VERSION, REQUIRED_BRIDGE_ACTIONS

    source = (ROOT / "notesctl-bridge.swift").read_text(encoding="utf-8")
    version = re.search(r"private let protocolVersion = (\d+)", source)
    action_array = re.search(
        r"private let supportedActions = \[(.*?)\n\]",
        source,
        re.DOTALL,
    )

    assert version and int(version.group(1)) == BRIDGE_PROTOCOL_VERSION
    assert action_array
    actions = re.findall(r'"([a-z_]+)"', action_array.group(1))
    assert actions == sorted(REQUIRED_BRIDGE_ACTIONS)
    assert '"supportedActions": supportedActions' in source
    assert "set theNote to note id \\(idLiteral)" in source
    # An unguarded delete moves the note into its own account's trash only.
    assert 'set trashFolders to every folder of a whose name is "Recently Deleted"' in source
    assert "move theNote to item 1 of trashFolders" in source
    assert "first folder whose name is" not in source


def test_installer_publishes_complete_native_outputs_from_temporary_paths(tmp_path):
    compiler = (
        "#!/bin/sh\n"
        "output=\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-o\" ]; then shift; output=$1; fi\n"
        "  shift\n"
        "done\n"
        "[ -n \"$output\" ] || exit 2\n"
        "printf 'fresh helper\\n' > \"$output\"\n"
    )
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    bin_dir.mkdir(parents=True)
    (bin_dir / ".notesctl-lib-dir").write_text("\n", encoding="utf-8")
    legacy_link_setup = bin_dir / "notesctl-link-setup"
    legacy_link_setup.write_text("stale helper\n", encoding="utf-8")
    for retired in RETIRED_LAUNCHERS:
        (bin_dir / retired).write_text("launcher from an earlier build\n", encoding="utf-8")
    # The host folder before 1.0 leaves with the new generation.
    legacy_host = tmp_path / "prefix" / "Applications" / "NotesCTL URL Handler.app"
    (legacy_host / "Contents").mkdir(parents=True)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert not legacy_host.exists()
    _assert_installed_package_matches_source(lib_dir)
    expected_python = Path(env["NOTESCTL_TEST_EXPECTED_CLIENT_PYTHON"])
    _assert_installed_client_launchers(
        bin_dir,
        lib_dir,
        expected_python=expected_python,
        hostile_cwd=tmp_path / "hostile working directory",
    )
    for alias in CLI_ALIASES:
        assert (bin_dir / alias).is_symlink()
        assert (bin_dir / alias).readlink() == Path("notesctl")
    assert {path.name for path in bin_dir.iterdir()} == {"notesctl", *CLI_ALIASES}
    assert not legacy_link_setup.exists()
    assert not any((bin_dir / retired).exists() for retired in RETIRED_LAUNCHERS)
    for name in (
        "notesctl-bridge",
        "NotesCTL Setup",
        "notesctl-pasteboard",
        "notesctl-transcribe",
        "notesctl-paperkit-decode",
        "notesctl-paperkit-create",
        "notesctl-private",
        "notesctl-pencilkit",
        "notesctl-paper",
    ):
        assert (lib_dir / name).read_text(encoding="utf-8") == "fresh helper\n"
    assert not (lib_dir / "libnotesctl-paperkit-create.dylib").exists()
    handler = tmp_path / "prefix" / "Applications" / "NotesCTL Capability Host.app"
    link_service = tmp_path / "prefix" / "Applications" / "NotesCTL Link Service.app"
    assert (handler / "Contents/MacOS/NotesCTL Capability Host").read_text(encoding="utf-8") == "fresh helper\n"
    assert (link_service / "Contents/MacOS/NotesCTL Link Service").read_text(encoding="utf-8") == "fresh helper\n"
    assert (handler / "Contents/Info.plist").is_file()
    assert (link_service / "Contents/Info.plist").is_file()
    with (handler / "Contents/Info.plist").open("rb") as handle:
        host_info = plistlib.load(handle)
    with (link_service / "Contents/Info.plist").open("rb") as handle:
        link_info = plistlib.load(handle)
    assert "CFBundleURLTypes" not in host_info
    assert link_info["CFBundleURLTypes"][0]["CFBundleURLSchemes"] == ["notesctl"]
    sealed = handler / "Contents/Resources/CapabilityRuntime"
    assert not (handler / "Contents/Resources/notesctl-cli-path").exists()
    assert not (sealed / "bin/notesctl").exists()
    assert not (sealed / "bin/notesctl-pasteboard").exists()
    assert not list((handler / "Contents/Resources").rglob("*.py"))
    assert (sealed / "bin/notesctl-private").is_file()
    assert not (sealed / "lib").exists()
    assert not (handler / "Contents/Resources/notesctl-python-path").exists()
    assert (handler / "Contents/Resources/notesctl-capability-python-path").is_file()
    # Sealed runtime metadata names apps relative to their folder (format 4).
    host_runtime = json.loads(
        (handler / "Contents/Resources/capability-runtime.json").read_text(encoding="utf-8")
    )
    assert host_runtime["version"] == 4
    assert host_runtime["linkServiceAppPath"] == "NotesCTL Link Service.app"
    assert host_runtime["resolverExecutable"] == (
        "NotesCTL Link Service.app/Contents/MacOS/NotesCTL Link Service"
    )
    # The host carries the Codex plugin marketplace for this exact build.
    marketplace = handler / "Contents/Resources/.agents/plugins/marketplace.json"
    assert marketplace.read_bytes() == (ROOT / ".agents/plugins/marketplace.json").read_bytes()
    assert (handler / "Contents/Resources/plugins/notesctl/mcp.json").read_bytes() == (
        ROOT / "plugins/notesctl/mcp.json"
    ).read_bytes()
    uninstaller = lib_dir / "uninstall.sh"
    assert uninstaller.read_bytes() == (ROOT / "uninstall.sh").read_bytes()
    assert stat.S_IMODE(uninstaller.stat().st_mode) == 0o755
    assert not (handler / "Contents/Resources/notesctl-resolver-path").exists()
    assert not (handler / "Contents/Resources/notesctl-read-broker-path").exists()
    assert (lib_dir / ".notesctl-url-handler-app").read_text(encoding="utf-8").strip() == str(handler)
    assert (lib_dir / ".notesctl-link-service-app").read_text(encoding="utf-8").strip() == str(link_service)
    setup_app = tmp_path / "prefix" / "Applications" / "NotesCTL Resilient Links.app"
    assert (setup_app / "Contents/MacOS/NotesCTL Resilient Links").read_text(encoding="utf-8") == "fresh helper\n"
    assert (setup_app / "Contents/Info.plist").is_file()
    assert (setup_app / "Contents/Resources/notesctl-cli-path").read_text(encoding="utf-8").strip() == str(bin_dir / "notesctl")
    assert not (setup_app / "Contents/Resources/notesctl-python-path").exists()
    assert (lib_dir / ".notesctl-link-setup-app").read_text(encoding="utf-8").strip() == str(setup_app)
    resolver_agent = tmp_path / "prefix" / "Library" / "LaunchAgents" / "net.macstories.notesctl.resolver.plist"
    resolver_payload = plistlib.loads(resolver_agent.read_bytes())
    assert resolver_payload["ProgramArguments"] == [
        str(link_service / "Contents/MacOS/NotesCTL Link Service"),
        "--run-resolver",
        "--port",
        "9391",
    ]
    resolver_marker = tmp_path / "prefix" / "Library" / "Application Support" / "NotesCTL" / "resolver-active"
    assert "RunAtLoad" not in resolver_payload
    assert resolver_payload["KeepAlive"] == {
        "PathState": {str(resolver_marker): True}
    }
    support_dir = tmp_path / "prefix" / "Library" / "Application Support" / "NotesCTL"
    broker_socket = support_dir / "read-broker.sock"
    assert (
        handler / "Contents/Resources/notesctl-read-broker-socket-path"
    ).read_text(encoding="utf-8").strip() == str(broker_socket)
    broker_agent = (
        tmp_path
        / "prefix"
        / "Library"
        / "LaunchAgents"
        / "net.macstories.notesctl.read-broker.plist"
    )
    broker_payload = plistlib.loads(broker_agent.read_bytes())
    assert broker_payload["ProgramArguments"] == [
        str(handler / "Contents/MacOS/NotesCTL Capability Host"),
        "--run-read-broker",
        "--socket",
        str(broker_socket),
    ]
    assert broker_payload["RunAtLoad"] is True
    assert broker_payload["KeepAlive"] is True
    assert broker_payload["Umask"] == 0o77
    editor_agent = tmp_path / "prefix" / "Library" / "LaunchAgents" / "net.macstories.notesctl.editor.plist"
    editor_payload = plistlib.loads(editor_agent.read_bytes())
    # launchd executes the installed polyglot launcher, which owns the one
    # validated ordinary-client interpreter identity.
    assert editor_payload["ProgramArguments"] == [
        str(lib_dir / "NotesCTL Editor"),
        "--port",
        "9393",
    ]
    editor_marker = support_dir / "editor-active"
    assert "RunAtLoad" not in editor_payload
    assert editor_payload["KeepAlive"] == {"PathState": {str(editor_marker): True}}
    # The editor never reads the Notes database, so it must not run from the
    # Full Disk Access URL-handler app.
    assert str(handler) not in editor_payload["ProgramArguments"][0]
    assert not editor_marker.exists()
    runtime_paths = json.loads(
        (lib_dir / ".notesctl-runtime-paths.json").read_text(encoding="utf-8")
    )
    assert runtime_paths == {
        "version": 3,
        "binDir": str(bin_dir),
        "binDirChosen": False,
        "paths": {
            "NOTESCTL_CAPABILITY_HOST_APP": str(handler),
            "NOTESCTL_EDITOR_ACTIVE_MARKER": str(editor_marker),
            "NOTESCTL_EDITOR_LAUNCH_AGENT": str(editor_agent),
            "NOTESCTL_PREFERENCES": str(support_dir / "preferences.json"),
            "NOTESCTL_READ_BROKER_LAUNCH_AGENT": str(broker_agent),
            "NOTESCTL_READ_BROKER_SOCKET": str(broker_socket),
            "NOTESCTL_LINK_SETUP_PATH": str(
                setup_app / "Contents/MacOS/NotesCTL Resilient Links"
            ),
            "NOTESCTL_LINK_SERVICE_APP": str(link_service),
            "NOTESCTL_RESILIENT_LINKS_CONFIG": str(
                tmp_path
                / "prefix"
                / "Library"
                / "Application Support"
                / "NotesCTL"
                / "resilient-links.json"
            ),
            "NOTESCTL_RESOLVER_ACTIVE_MARKER": str(resolver_marker),
            "NOTESCTL_RESOLVER_LAUNCH_AGENT": str(resolver_agent),
            "NOTESCTL_URL_HANDLER_APP": str(link_service),
        },
    }
    assert not resolver_marker.exists()
    assert not list(bin_dir.glob(".notesctl-build.*"))
    assert not list(lib_dir.glob(".notesctl-build.*"))


def test_installed_launchers_quote_a_hostile_python_path_and_fail_closed(tmp_path):
    compiler = (
        "#!/bin/sh\n"
        "output=\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-o\" ]; then shift; output=$1; fi\n"
        "  shift\n"
        "done\n"
        "[ -n \"$output\" ] || exit 2\n"
        "printf 'fresh helper\\n' > \"$output\"\n"
    )
    python_directory = "Python Runtime's $cash `ticks` \\ Unicode π"
    env, bin_dir, lib_dir = _fake_installer_env(
        tmp_path,
        compiler,
        python_directory_name=python_directory,
    )

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        preexec_fn=lambda: os.umask(0o077),
    )

    assert result.returncode == 0, result.stderr
    expected_python = Path(env["NOTESCTL_TEST_EXPECTED_CLIENT_PYTHON"])
    hostile_cwd = tmp_path / "hostile cwd's $value `command` \\ π"
    _assert_installed_client_launchers(
        bin_dir,
        lib_dir,
        expected_python=expected_python,
        hostile_cwd=hostile_cwd,
    )

    environment = os.environ.copy()
    environment.update(
        {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONHOME": str(tmp_path / "missing home"),
            "PYTHONPATH": str(tmp_path / "missing path"),
        }
    )
    saved_python = expected_python.with_name("saved-python")
    expected_python.rename(saved_python)
    try:
        missing = subprocess.run(
            [str(bin_dir / "notesctl"), "--version"],
            cwd=hostile_cwd,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert missing.returncode != 0
        assert f"notesctl {VERSION}" not in missing.stdout
    finally:
        saved_python.rename(expected_python)

    expected_python.rename(saved_python)
    try:
        _executable(expected_python, "#!/bin/sh\nexit 86\n")
        replaced = subprocess.run(
            [str(bin_dir / "notesctl"), "--version"],
            cwd=hostile_cwd,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert replaced.returncode == 86
        assert f"notesctl {VERSION}" not in replaced.stdout
    finally:
        expected_python.unlink()
        saved_python.rename(expected_python)


def test_installer_passes_x86_64_targets_through_paths_with_spaces(tmp_path):
    compiler_log = tmp_path / "compiler-invocations.bin"
    env, _bin_dir, _lib_dir = _fake_installer_env(
        tmp_path,
        _recording_compiler_source(),
        native_arch="x86_64",
        paths_with_spaces=True,
    )
    env["NOTESCTL_TEST_COMPILER_LOG"] = str(compiler_log)
    # install.sh builds into a temporary folder before it installs.
    temporary = tmp_path / "temporary files"
    temporary.mkdir()
    env["TMPDIR"] = str(temporary)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    invocations = _compiler_invocations(compiler_log)
    probes = [invocation for invocation in invocations if "-emit-module" in invocation]
    builds = [invocation for invocation in invocations if "-emit-module" not in invocation]
    assert len(probes) == 1
    by_target: dict[str, list[list[str]]] = {}
    for invocation in builds:
        target_index = invocation.index("-target")
        by_target.setdefault(invocation[target_index + 1], []).append(invocation)
        output_index = invocation.index("-o")
        assert str(temporary) in invocation[output_index + 1]

    common = by_target["x86_64-apple-macosx26.0"]
    paperkit = by_target["x86_64-apple-macosx27.0"]
    assert len(builds) == 12
    assert len(common) == 10
    assert len(paperkit) == 2
    assert {
        Path(invocation[invocation.index("-o") + 1]).name for invocation in common
    } == {
        "notesctl-bridge",
        "notesctl-permissions",
        "notesctl-pasteboard",
        "notesctl-link-setup",
        "notesctl-transcribe",
        "notesctl-capability-host",
        "notesctl-link-service",
        "notesctl-private",
        "notesctl-pencilkit",
        "notesctl-paper",
    }
    assert {
        Path(invocation[invocation.index("-o") + 1]).name for invocation in paperkit
    } == {
        "notesctl-paperkit-decode",
        "notesctl-paperkit-create",
    }


def test_tahoe_install_omits_failed_golden_gate_vector_helpers(tmp_path):
    compiler_log = tmp_path / "compiler-invocations.bin"
    env, bin_dir, lib_dir = _fake_installer_env(
        tmp_path,
        _recording_compiler_source(),
    )
    env["NOTESCTL_TEST_COMPILER_LOG"] = str(compiler_log)
    env["NOTESCTL_TEST_FAIL_TARGET"] = "arm64-apple-macosx27.0"
    prefix = bin_dir.parents[1]
    handler = prefix / "Applications/NotesCTL Capability Host.app"
    old_runtime = handler / "Contents/Resources/CapabilityRuntime"
    stale_vectors = (
        bin_dir / "notesctl-paperkit-decode",
        bin_dir / "notesctl-paperkit-create",
        lib_dir / "libnotesctl-paperkit-create.dylib",
        old_runtime / "bin/notesctl-paperkit-decode",
        old_runtime / "bin/notesctl-paperkit-create",
        old_runtime / "lib/libnotesctl-paperkit-create.dylib",
    )
    for stale in stale_vectors:
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("stale vector artifact\n", encoding="utf-8")

    (bin_dir / ".notesctl-lib-dir").touch()

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    invocations = _compiler_invocations(compiler_log)
    targets = [invocation[invocation.index("-target") + 1] for invocation in invocations]
    assert targets.count("arm64-apple-macosx26.0") == 10
    assert targets.count("arm64-apple-macosx27.0") == 2
    assert "no installed developer toolchain exposes the required PaperKit APIs" in result.stderr
    assert "notesctl-paperkit-create was omitted because its full source build failed" in result.stderr
    assert all(not stale.exists() for stale in stale_vectors[:3])

    sealed_runtime = handler / "Contents/Resources/CapabilityRuntime"
    assert (sealed_runtime / "bin/notesctl-paper").is_file()
    assert (sealed_runtime / "bin/notesctl-private").is_file()
    assert not (sealed_runtime / "bin/notesctl-paperkit-decode").exists()
    assert not (sealed_runtime / "bin/notesctl-paperkit-create").exists()
    assert not (sealed_runtime / "lib/libnotesctl-paperkit-create.dylib").exists()
    build_report = json.loads(
        (lib_dir / ".notesctl-build-report.json").read_text(encoding="utf-8")
    )
    assert build_report["paperkit"]["toolchain"]["selection"] == "none"
    assert build_report["paperkit"]["helpers"]["decode"]["reason"] == (
        "no_compatible_toolchain"
    )
    assert build_report["paperkit"]["helpers"]["create"]["reason"] == (
        "compile_failed"
    )


def test_installer_uses_compatible_alternate_xcode_only_for_paperkit(tmp_path):
    compiler_log = tmp_path / "compiler-invocations.bin"
    xcode_select_log = tmp_path / "xcode-select.log"
    compiler = (
        "#!/bin/sh\n"
        "set -eu\n"
        "{ printf '%s\\0' \"${0##*/}\" \"$@\"; printf '\\0'; } "
        '>> "${NOTESCTL_TEST_COMPILER_LOG:?}"\n'
        "output=\n"
        "emit_module=0\n"
        "previous=\n"
        "for argument in \"$@\"; do\n"
        "  [ \"$argument\" != -emit-module ] || emit_module=1\n"
        "  [ \"$previous\" != -o ] || output=$argument\n"
        "  previous=$argument\n"
        "done\n"
        "if [ \"$emit_module\" -eq 1 ] && "
        '[ "${DEVELOPER_DIR:-}" != "${NOTESCTL_TEST_ALTERNATE_DEVELOPER_DIR:?}" ]; then exit 1; fi\n'
        "if [ \"$emit_module\" -eq 0 ] && "
        '[ "${DEVELOPER_DIR:-}" = "${NOTESCTL_TEST_ALTERNATE_DEVELOPER_DIR:?}" ]; then\n'
        '  case "$*" in *notesctl-paperkit-decode.swift*|*notesctl-paperkit-create.swift*) ;; *) exit 91 ;; esac\n'
        "fi\n"
        "if [ -n \"$output\" ]; then printf '#!/bin/sh\\nexit 0\\n' > \"$output\"; chmod 0755 \"$output\"; fi\n"
    )
    env, _bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    fake_bin = Path(env["PATH"].split(":", 1)[0])
    xcode_root = Path(env["NOTESCTL_XCODE_SEARCH_ROOTS"])
    alternate = xcode_root / "Xcode 27 Beta.app/Contents/Developer"
    (alternate / "usr/bin").mkdir(parents=True)
    _fake_sdk(alternate)
    env["NOTESCTL_TEST_ALTERNATE_DEVELOPER_DIR"] = str(alternate)
    env["NOTESCTL_TEST_COMPILER_LOG"] = str(compiler_log)
    env["NOTESCTL_TEST_XCODE_SELECT_LOG"] = str(xcode_select_log)
    env.pop("DEVELOPER_DIR", None)
    _executable(
        fake_bin / "xcode-select",
        "#!/bin/sh\n"
        "printf '%s\\n' \"$*\" >> \"${NOTESCTL_TEST_XCODE_SELECT_LOG:?}\"\n"
        "[ \"$#\" -eq 1 ] && [ \"$1\" = -p ] || exit 97\n"
        "printf '/Applications/Xcode 26.app/Contents/Developer\\n'\n",
    )
    _executable(
        fake_bin / "xcodebuild",
        "#!/bin/sh\n"
        'case ${DEVELOPER_DIR:-} in *Xcode\\ 27*) printf "Xcode 27.0\\n" ;; *) printf "Xcode 26.3\\n" ;; esac\n',
    )
    # The alternate Xcode passes the Apple-signature check; everything else
    # reaches the real codesign.
    _executable(
        fake_bin / "codesign",
        "#!/bin/sh\n"
        'case "$*" in *" ${NOTESCTL_TEST_ALTERNATE_DEVELOPER_DIR%/Contents/Developer}") exit 0 ;; esac\n'
        'exec /usr/bin/codesign "$@"\n',
    )
    _executable(
        fake_bin / "xcrun",
        "#!/bin/sh\n"
        "set -eu\n"
        "case \"$*\" in\n"
        '  *--show-sdk-version*) case ${DEVELOPER_DIR:-} in *Xcode\\ 27*) printf "27.0\\n" ;; *) printf "26.2\\n" ;; esac ;;\n'
        '  *--show-sdk-path*) printf "%s/SDKs/MacOSX.sdk\\n" "${DEVELOPER_DIR:-/Applications/Xcode 26.app/Contents/Developer}" ;;\n'
        '  "--sdk macosx swiftc"*) shift 3; exec "$(dirname "$0")/swiftc" "$@" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
    )

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(
        (lib_dir / ".notesctl-build-report.json").read_text(encoding="utf-8")
    )["paperkit"]
    assert report["toolchain"]["selection"] == "alternate"
    assert report["toolchain"]["selected"]["developerDir"] == str(alternate)
    assert report["helpers"]["decode"]["status"] == "built"
    assert report["helpers"]["decode"]["toolchain"] == "alternate"
    assert report["helpers"]["create"]["status"] == "built"
    assert xcode_select_log.read_text(encoding="utf-8").splitlines() == ["-p"]
    assert "The global Xcode selection was not changed." in result.stdout


def _fake_sdk(developer_dir: Path, version: str = "27.0") -> None:
    """Give a fake Xcode the macOS SDK settings file the toolchain reads first."""
    settings = developer_dir / "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk/SDKSettings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"Version": version}), encoding="utf-8")


@pytest.mark.parametrize("sdk", ["26.2", None])
def test_paperkit_toolchain_skips_an_older_sdk_before_its_slow_seal_check(tmp_path, sdk):
    toolchain = _load_script("paperkit_toolchain")
    older = tmp_path / "apps/Xcode-26.app/Contents/Developer"
    (older / "usr/bin").mkdir(parents=True)
    if sdk:
        _fake_sdk(older, sdk)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _executable(fake_bin / "xcrun", "#!/bin/sh\nexit 1\n")
    _executable(fake_bin / "swiftc", "#!/bin/sh\nexit 1\n")
    calls = tmp_path / "codesign-calls"
    _executable(fake_bin / "codesign", f"#!/bin/sh\n/usr/bin/touch {shlex.quote(str(calls))}\nexit 0\n")
    environment = {"PATH": str(fake_bin), "NOTESCTL_XCODE_SEARCH_ROOTS": str(tmp_path / "apps")}

    report = toolchain.select_toolchain(target="arm64-apple-macosx27.0", environment=environment)

    assert report["selection"] == "none"
    assert not calls.exists()


def test_paperkit_toolchain_checks_the_seal_of_the_whole_xcode(tmp_path):
    """Signed tools alone prove nothing: a copy can swap the libraries they load."""
    toolchain = _load_script("paperkit_toolchain")
    marker = tmp_path / "planted-xcrun-ran"
    planted = tmp_path / "apps/Xcode.app"
    (planted / "Contents/Developer/usr/bin").mkdir(parents=True)
    _fake_sdk(planted / "Contents/Developer")
    _executable(planted / "Contents/Developer/usr/bin/xcrun", f"#!/bin/sh\n/usr/bin/touch {shlex.quote(str(marker))}\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _executable(fake_bin / "xcrun", '#!/bin/sh\nexec "$DEVELOPER_DIR/usr/bin/xcrun" "$@"\n')
    _executable(fake_bin / "swiftc", "#!/bin/sh\nexit 1\n")
    calls = tmp_path / "codesign-calls"
    _executable(fake_bin / "codesign", f'#!/bin/sh\nprintf "%s\\n" "$@" >> {shlex.quote(str(calls))}\nexit 1\n')
    environment = {"PATH": str(fake_bin), "NOTESCTL_XCODE_SEARCH_ROOTS": str(tmp_path / "apps")}

    report = toolchain.select_toolchain(target="arm64-apple-macosx27.0", environment=environment)

    assert report["selection"] == "none"
    assert not marker.exists()
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "--verify",
        "--strict",
        "--deep",
        '-R=anchor apple and identifier "com.apple.dt.Xcode"',
        str(planted),
    ]


@pytest.mark.parametrize("found_by", ["spotlight", "search-root"])
def test_paperkit_toolchain_never_runs_an_xcode_apple_did_not_sign(tmp_path, monkeypatch, found_by):
    toolchain = _load_script("paperkit_toolchain")
    marker = tmp_path / "planted-xcrun-ran"
    planted = tmp_path / "Shared/Xcode.app"
    (planted / "Contents/Developer/usr/bin").mkdir(parents=True)
    _fake_sdk(planted / "Contents/Developer")
    _executable(planted / "Contents/Developer/usr/bin/xcrun", f"#!/bin/sh\n/usr/bin/touch {shlex.quote(str(marker))}\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # Like /usr/bin/xcrun, the shim runs the tools of DEVELOPER_DIR.
    _executable(fake_bin / "xcrun", '#!/bin/sh\nexec "$DEVELOPER_DIR/usr/bin/xcrun" "$@"\n')
    _executable(fake_bin / "swiftc", "#!/bin/sh\nexit 1\n")
    _executable(fake_bin / "mdfind", f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(str(planted))}\n")
    (fake_bin / "codesign").symlink_to("/usr/bin/codesign")
    environment = {"PATH": str(fake_bin)}
    if found_by == "search-root":
        environment["NOTESCTL_XCODE_SEARCH_ROOTS"] = str(planted.parent)
    else:
        # Only Spotlight could offer the planted copy; keep the real folders out.
        monkeypatch.setattr(toolchain, "DEFAULT_XCODE_ROOTS", ())

    report = toolchain.select_toolchain(target="arm64-apple-macosx27.0", environment=environment)

    assert report["selection"] == "none"
    assert not marker.exists()


def test_installer_omits_helper_when_runtime_self_test_fails(tmp_path):
    compiler = (
        "#!/bin/sh\n"
        "set -eu\n"
        "output=\n"
        "previous=\n"
        "for argument in \"$@\"; do [ \"$previous\" != -o ] || output=$argument; previous=$argument; done\n"
        "[ -n \"$output\" ] || exit 2\n"
        "case ${output##*/} in\n"
        "  notesctl-paperkit-decode) printf '#!/bin/sh\\nexit 1\\n' > \"$output\" ;;\n"
        "  notesctl-paperkit-create) printf '#!/bin/sh\\nprintf '\"'\"'{\"status\":\"ok\",\"selfTest\":true}\\n'\"'\"'\\n' > \"$output\" ;;\n"
        "  *) printf '#!/bin/sh\\nexit 0\\n' > \"$output\" ;;\n"
        "esac\n"
        "chmod 0755 \"$output\"\n"
    )
    env, _bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    env["NOTESCTL_TEST_PAPERKIT_SELF_TEST"] = "1"

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(
        (lib_dir / ".notesctl-build-report.json").read_text(encoding="utf-8")
    )["paperkit"]["helpers"]
    assert report["decode"] == {
        "reason": "runtime_self_test_failed",
        "selfTest": {"reason": "runtime_self_test_failed", "status": "failed"},
        "status": "omitted",
        "toolchain": "active",
    }
    assert report["create"]["status"] == "built"
    assert report["create"]["selfTest"] == {"reason": None, "status": "passed"}
    assert not (lib_dir / "notesctl-paperkit-decode").exists()
    assert (lib_dir / "notesctl-paperkit-create").exists()


def test_installer_times_out_and_reaps_a_hung_paperkit_self_test(tmp_path):
    helper_pid = tmp_path / "hung-helper.pid"
    child_pid = tmp_path / "hung-child.pid"
    hung_helper = _executable(
        tmp_path / "hung-paperkit-helper",
        "#!/bin/sh\n"
        "printf '%s\\n' \"$$\" > \"${NOTESCTL_TEST_HUNG_HELPER_PID:?}\"\n"
        "(trap '' TERM; exec >/dev/null 2>&1; while :; do sleep 1; done) &\n"
        "printf '%s\\n' \"$!\" > \"${NOTESCTL_TEST_HUNG_CHILD_PID:?}\"\n"
        "while :; do sleep 1; done\n",
    )
    successful_helper = _executable(
        tmp_path / "successful-paperkit-helper",
        "#!/bin/sh\nprintf '{\"status\":\"ok\",\"selfTest\":true}\\n'\n",
    )
    compiler = (
        "#!/bin/sh\n"
        "set -eu\n"
        "output=\n"
        "previous=\n"
        "for argument in \"$@\"; do [ \"$previous\" != -o ] || output=$argument; previous=$argument; done\n"
        "[ -n \"$output\" ] || exit 2\n"
        "case ${output##*/} in\n"
        "  notesctl-paperkit-decode) cp \"${NOTESCTL_TEST_HUNG_HELPER:?}\" \"$output\" ;;\n"
        "  notesctl-paperkit-create) cp \"${NOTESCTL_TEST_SUCCESSFUL_HELPER:?}\" \"$output\" ;;\n"
        "  *) printf '#!/bin/sh\\nexit 0\\n' > \"$output\" ;;\n"
        "esac\n"
        "chmod 0755 \"$output\"\n"
    )
    env, _bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    env.update(
        {
            "NOTESCTL_TEST_PAPERKIT_SELF_TEST": "1",
            "NOTESCTL_TEST_PAPERKIT_SELF_TEST_TIMEOUT": "0.5",
            "NOTESCTL_TEST_HUNG_HELPER_PID": str(helper_pid),
            "NOTESCTL_TEST_HUNG_CHILD_PID": str(child_pid),
            "NOTESCTL_TEST_HUNG_HELPER": str(hung_helper),
            "NOTESCTL_TEST_SUCCESSFUL_HELPER": str(successful_helper),
        }
    )

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "self-test timed out after 0.5 seconds" in result.stderr
    report = json.loads(
        (lib_dir / ".notesctl-build-report.json").read_text(encoding="utf-8")
    )["paperkit"]["helpers"]
    assert report["decode"] == {
        "reason": "runtime_self_test_failed",
        "selfTest": {"reason": "runtime_self_test_failed", "status": "failed"},
        "status": "omitted",
        "toolchain": "active",
    }
    assert report["create"]["status"] == "built"
    assert not (lib_dir / "notesctl-paperkit-decode").exists()
    for pid_file in (helper_pid, child_pid):
        pid = int(pid_file.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_custom_prefix_installed_cli_uses_its_own_link_assets_at_runtime(tmp_path):
    compiler = (
        "#!/bin/sh\n"
        "output=\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-o\" ]; then shift; output=$1; fi\n"
        "  shift\n"
        "done\n"
        "[ -n \"$output\" ] || exit 2\n"
        "printf 'fresh helper\\n' > \"$output\"\n"
    )
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    install_result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert install_result.returncode == 0, install_result.stderr

    prefix = tmp_path / "prefix"
    wrong_home = tmp_path / "unrelated-home"
    store = build_basic_store(tmp_path / "NoteStore.sqlite")
    runtime_env = os.environ.copy()
    for key in (
        "NOTESCTL_LINK_SETUP_PATH",
        "NOTESCTL_RESILIENT_LINKS_CONFIG",
        "NOTESCTL_RESOLVER_ACTIVE_MARKER",
        "NOTESCTL_RESOLVER_LAUNCH_AGENT",
        "NOTESCTL_CAPABILITY_HOST_APP",
        "NOTESCTL_LINK_SERVICE_APP",
        "NOTESCTL_URL_HANDLER_APP",
    ):
        runtime_env.pop(key, None)
    runtime_env.update(
        {
            "HOME": str(wrong_home),
            "NOTESCTL_STORE_PATH": str(store),
            "PATH": env["PATH"],
        }
    )

    status_result = subprocess.run(
        [str(bin_dir / "notesctl"), "paragraph-link", "status", "--json"],
        check=False,
        capture_output=True,
        text=True,
        env=runtime_env,
    )
    assert status_result.returncode == 1, status_result.stderr
    status = json.loads(status_result.stdout)
    assert status["launchAgent"] == {
        "path": str(
            prefix / "Library/LaunchAgents/net.macstories.notesctl.resolver.plist"
        ),
        "installed": True,
        "loaded": False,
    }
    assert status["capabilityHost"]["ready"] is False
    assert status["linkService"]["appPath"] == str(
        prefix / "Applications/NotesCTL Link Service.app"
    )
    assert status["linkService"]["unprivileged"] is True
    assert "permissions" not in status["linkService"]

    handler_result = subprocess.run(
        [str(bin_dir / "notesctl"), "url-handler", "--json"],
        check=False,
        capture_output=True,
        text=True,
        env=runtime_env,
    )
    handler = json.loads(handler_result.stdout)
    assert handler_result.returncode == (0 if handler["available"] else 1), handler_result.stderr
    assert handler["appPath"] == str(prefix / "Applications/NotesCTL Link Service.app")
    assert handler["role"] == "link-service"
    assert handler["unprivileged"] is True

    for name in ("notesctl-bridge", "notesctl-private"):
        (lib_dir / name).chmod(0o644)
    doctor_result = subprocess.run(
        [str(bin_dir / "notesctl"), "doctor", "--verbose", "--json"],
        check=False,
        capture_output=True,
        text=True,
        env=runtime_env,
    )
    assert doctor_result.returncode == 0, doctor_result.stderr
    doctor = json.loads(doctor_result.stdout)
    assert doctor["status"] == "ok"
    assert doctor["resilientLinks"]["launchAgent"]["path"] == status["launchAgent"]["path"]
    assert doctor["resilientLinks"]["setupApp"] == {
        "installed": True,
        "path": str(
            prefix
            / "Applications/NotesCTL Resilient Links.app/Contents/MacOS/NotesCTL Resilient Links"
        ),
        "hint": None,
    }
    assert doctor["urlHandler"]["appPath"] == handler["appPath"]
    assert doctor["linkService"]["appPath"] == handler["appPath"]
    assert doctor["capabilityHost"]["appPath"] == str(
        prefix / "Applications/NotesCTL Capability Host.app"
    )
    assert str(wrong_home) not in json.dumps(
        {"doctor": doctor["resilientLinks"], "handler": handler}
    )


def test_installer_removes_stale_native_outputs_when_compilers_fail(tmp_path):
    compiler = (
        "#!/bin/sh\n"
        "output=\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = -o ]; then shift; output=$1; fi\n"
        "  shift\n"
        "done\n"
        "case $output in\n"
        "  *notesctl-bridge|*notesctl-permissions|*notesctl-link-setup|*notesctl-transcribe|"
        "*notesctl-paperkit-decode|*notesctl-paperkit-create|*notesctl-private|"
        "*notesctl-pencilkit|*notesctl-paper) exit 1 ;;\n"
        "esac\n"
        "printf 'fresh required component\\n' > \"$output\"\n"
    )
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    prefix = tmp_path / "prefix"
    legacy_host = prefix / "Applications" / "NotesCTL URL Handler.app"
    handler_app = prefix / "Applications" / "NotesCTL Capability Host.app"
    setup_app = prefix / "Applications" / "NotesCTL Resilient Links.app"
    launch_agents = prefix / "Library" / "LaunchAgents"
    url_agent = launch_agents / "net.macstories.notesctl.url-handler-registration.plist"
    resolver_agent = launch_agents / "net.macstories.notesctl.resolver.plist"
    resolver_marker = (
        prefix / "Library" / "Application Support" / "NotesCTL" / "resolver-active"
    )
    legacy_host.mkdir(parents=True)
    (legacy_host / "old-generation").write_text("old host\n", encoding="utf-8")
    setup_app.mkdir(parents=True)
    (setup_app / "old-generation").write_text("old setup\n", encoding="utf-8")
    launch_agents.mkdir(parents=True)
    resolver_marker.parent.mkdir(parents=True, exist_ok=True)
    (bin_dir / ".notesctl-lib-dir").touch()
    url_agent.write_text("stale agent\n", encoding="utf-8")
    resolver_agent.write_text("stale agent\n", encoding="utf-8")
    resolver_marker.write_text("active\n", encoding="utf-8")
    stale = [
        *(bin_dir / name for name in (
            "notesctl-bridge",
            "notesctl-permissions",
            "notesctl-transcribe",
            "notesctl-paperkit-decode",
            "notesctl-paperkit-create",
            "notesctl-private",
            "notesctl-pencilkit",
            "notesctl-paper",
        )),
        lib_dir / "libnotesctl-paperkit-create.dylib",
    ]
    for path in stale:
        path.write_text("stale helper\n", encoding="utf-8")

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "notesctl-bridge; it will be omitted from the new generation" in result.stderr
    assert "notesctl-permissions; it will be omitted from the new generation" in result.stderr
    assert "Resilient Links onboarding app will be omitted from the new generation" in result.stderr
    assert "notesctl-transcribe; it will be omitted from the new generation" in result.stderr
    assert "notesctl-private; it will be omitted from the new generation" in result.stderr
    assert all(not path.exists() for path in stale)
    assert handler_app.exists()
    assert not legacy_host.exists()
    assert not setup_app.exists()
    assert not url_agent.exists()
    assert resolver_agent.exists()
    assert not resolver_marker.exists()
    assert not list(bin_dir.glob(".notesctl-build.*"))
    assert not list(lib_dir.glob(".notesctl-build.*"))


# The steps of an upgrade from 1.1.2's layout, in order: the private folder's
# files and the apps, the jobs, the launcher, then the old files that leave.
LAUNCHER_PAIR = 29
PUBLISH_PAIRS = 53


def build_local_installer(tmp_path_factory) -> Path:
    """An ad-hoc portable payload from the fake toolchain, in Install NotesCTL.app."""
    root = tmp_path_factory.mktemp("local-installer")
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new\\n' > \"$output\"\n"
    env, _bin_dir, _lib_dir = _fake_installer_env(root, compiler)
    payload = root / "payload"
    subprocess.run(
        ["/bin/sh", str(BUILD_PAYLOAD), "--output", str(payload), "--portable"],
        check=True, capture_output=True, text=True, env=env,
    )
    subprocess.run(
        ["/bin/sh", str(ROOT / "scripts/build_installer_app.sh"), str(root / "dist"), "--payload", str(payload)],
        check=True, capture_output=True, text=True, env=env,
    )
    return root / "dist" / "Install NotesCTL.app"


@pytest.fixture(scope="module")
def local_installer(tmp_path_factory) -> Path:
    return build_local_installer(tmp_path_factory)


def _prebuilt_env(tmp_path: Path, labels: tuple[str, ...]) -> tuple[dict[str, str], Path, Path]:
    """Install into a temporary home with a fake launchd and a certificate signature."""
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, "#!/bin/sh\nexit 1\n")
    home = tmp_path / "prefix"
    env.pop("PREFIX")
    env.pop("ZDOTDIR", None)  # --add-to-path would write the real .zprofile
    env["HOME"] = str(home)
    env["NOTESCTL_PROGRESS"] = "1"
    state = _enable_fake_launch_services(tmp_path, env, labels)
    return env, home, state


@pytest.mark.parametrize("fail_at", (1, LAUNCHER_PAIR, PUBLISH_PAIRS))
def test_publish_failure_restores_the_complete_old_generation(tmp_path, fail_at, local_installer):
    labels = (
        "net.macstories.notesctl.read-broker",
        "net.macstories.notesctl.resolver",
        "net.macstories.notesctl.editor",
        "net.macstories.notesctl.url-handler-registration",
    )
    env, prefix, launchctl_state = _prebuilt_env(tmp_path, labels)
    lib_dir = prefix / ".local/share/notesctl"
    bin_dir = prefix / ".local/bin"
    old_package = lib_dir / "notesctl"
    old_package.mkdir(parents=True)
    (old_package / "old-generation").write_text("old\n", encoding="utf-8")
    (old_package / "cli.py").touch()
    old_runtime = lib_dir / "runtime"
    old_runtime.mkdir()
    (old_runtime / "old-generation").write_text("old runtime\n", encoding="utf-8")
    old_uninstaller = lib_dir / "uninstall.sh"
    old_uninstaller.write_text("old uninstaller\n", encoding="utf-8")
    bin_dir.mkdir(parents=True, exist_ok=True)
    old_launchers = {
        bin_dir / name: f"{OUR_LAUNCHER}old {name} launcher\n"
        for name in (*CLIENT_LAUNCHERS, *RETIRED_LAUNCHERS)
    }
    for old_launcher, content in old_launchers.items():
        old_launcher.write_text(content, encoding="utf-8")
    (bin_dir / ".notesctl-lib-dir").write_text(f"{lib_dir}\n", encoding="utf-8")
    applications = prefix / "Applications"
    old_apps = tuple(
        applications / name
        for name in (
            "NotesCTL Capability Host.app",
            "NotesCTL URL Handler.app",
            "NotesCTL Link Service.app",
            "NotesCTL Resilient Links.app",
        )
    )
    for old_app in old_apps:
        old_app.mkdir(parents=True)
        (old_app / "old-generation").write_text("old\n", encoding="utf-8")
    agents = prefix / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    old_agents = tuple(agents / f"{label}.plist" for label in labels)
    for old_agent in old_agents:
        old_agent.write_text("old reloadable agent\n", encoding="utf-8")
    support = prefix / "Library/Application Support/NotesCTL"
    support.mkdir(parents=True)
    markers = (support / "resolver-active", support / "editor-active")
    for marker in markers:
        marker.write_text("active\n", encoding="utf-8")
    env["NOTESCTL_TEST_PUBLISH_FAIL_AT"] = str(fail_at)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--prebuilt", str(local_installer), "--allow-local-build"],
        capture_output=True, text=True, env=env,
    )

    assert result.returncode != 0
    # The run reached the transaction and failed inside it.
    assert "injected NotesCTL publish failure" in result.stderr
    assert "@@notesctl step install start" in result.stdout
    assert "@@notesctl error publish_failed" in result.stdout
    assert (old_package / "old-generation").read_text(encoding="utf-8") == "old\n"
    assert (old_runtime / "old-generation").read_text(encoding="utf-8") == "old runtime\n"
    assert old_uninstaller.read_text(encoding="utf-8") == "old uninstaller\n"
    for old_launcher, content in old_launchers.items():
        assert old_launcher.read_text(encoding="utf-8") == content
    for old_app in old_apps:
        assert (old_app / "old-generation").read_text(encoding="utf-8") == "old\n"
    for old_agent in old_agents:
        assert old_agent.read_text(encoding="utf-8") == "old reloadable agent\n"
    assert all((launchctl_state / label).exists() for label in labels)
    assert all(marker.read_text(encoding="utf-8") == "active\n" for marker in markers)
    assert not list(prefix.rglob("*.notesctl-transaction-backup"))
    assert not list(prefix.rglob(".notesctl-build.*"))
    assert not (prefix / PRIVATE_FOLDER).exists()


def test_upgrade_retires_the_link_registration_job(tmp_path, local_installer):
    label = "net.macstories.notesctl.url-handler-registration"
    env, prefix, launchctl_state = _prebuilt_env(tmp_path, (label,))
    agents = prefix / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    (agents / f"{label}.plist").write_text("old job\n", encoding="utf-8")

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--prebuilt", str(local_installer), "--allow-local-build"],
        capture_output=True, text=True, env=env,
    )

    # The stand-in for launchd starts no Capability Host, so only that last check fails.
    assert "@@notesctl error host_not_responding" in result.stdout
    assert [job.name for job in launchctl_state.iterdir()] == ["net.macstories.notesctl.read-broker"]
    assert not (agents / f"{label}.plist").exists()
    assert not list(prefix.rglob("*.notesctl-transaction-backup"))


def test_control_c_after_quiesce_restores_the_prior_service_markers(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new\\n' > \"$output\"\n"
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, compiler)
    support = tmp_path / "prefix/Library/Application Support/NotesCTL"
    support.mkdir(parents=True)
    markers = (support / "resolver-active", support / "editor-active")
    for marker in markers:
        marker.write_text("active\n", encoding="utf-8")
    # Press Control-C, as a terminal would, right after the last service is
    # quiesced: the whole foreground process group receives SIGINT.
    _executable(
        Path(env["PATH"].split(":", 1)[0]) / "rm",
        "#!/bin/sh\n"
        "/bin/rm \"$@\" || exit\n"
        "for argument in \"$@\"; do\n"
        "  if [ \"$argument\" = \"$NOTESCTL_TEST_INTERRUPT_AFTER_REMOVING\" ]; then\n"
        "    kill -INT 0\n"
        "    sleep 5\n"
        "  fi\n"
        "done\n",
    )
    env["NOTESCTL_TEST_INTERRUPT_AFTER_REMOVING"] = str(markers[1])

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        capture_output=True,
        text=True,
        env=env,
        start_new_session=True,
        timeout=120,
    )

    assert result.returncode != 0
    assert "Installed aliases" not in result.stdout
    assert all(marker.read_text(encoding="utf-8") == "active\n" for marker in markers)


def _publish_transaction_source() -> str:
    install = (ROOT / "install.sh").read_text(encoding="utf-8")
    arguments = install.index("staged_lib, lib_dst, launcher, launcher_dst,")
    start = install.rindex("<<'PY'\n", 0, arguments) + len("<<'PY'\n")
    return install[start : install.index("\nPY\n", start) + 1]


def _tree(root: Path) -> dict[str, str | None]:
    return {
        str(path.relative_to(root)): f"-> {path.readlink()}" if path.is_symlink()
        else path.read_bytes().decode(errors="replace") if path.is_file() else None
        for path in root.rglob("*")
    }


def _write(root: Path, names: tuple[str, ...], text: str) -> None:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")


PRIVATE_HELPERS = tuple(
    f"notesctl-{name}"
    for name in ("bridge", "pasteboard", "transcribe", "private", "pencilkit", "paper", "paperkit-decode", "paperkit-create")
)
PRIVATE_RECORDS = (
    ".notesctl-runtime-paths.json", ".notesctl-build-report.json", ".notesctl-link-setup-app",
    ".notesctl-url-handler-app", ".notesctl-link-service-app",
)
APPS = ("NotesCTL Capability Host.app", "NotesCTL Link Service.app", "NotesCTL Resilient Links.app")
JOBS = tuple(f"net.macstories.notesctl.{name}.plist" for name in ("editor", "read-broker", "resolver"))


def _transaction_stage(root: Path) -> tuple[Path, list[str]]:
    """A home with 1.1.2's layout, and the new generation staged next to it."""
    stage, home = root / "stage", root / "home"
    library = home / OLD_LIBRARY
    _write(stage / "lib", ("notesctl/cli.py", "runtime/bin/python3", "uninstall.sh"), "new\n")
    _write(stage / "lib/private", (*PRIVATE_HELPERS, *PRIVATE_RECORDS, "NotesCTL Editor", "NotesCTL Setup"), "new\n")
    _write(stage, ("notesctl", *(f"{app}/generation" for app in APPS), *(f"jobs/{job}" for job in JOBS)), "new\n")
    _write(library, ("notesctl/cli.py", "runtime/bin/python3", "uninstall.sh"), "old\n")
    _write(home / ".local/bin", (
        "notesctl", *PRIVATE_HELPERS, *PRIVATE_RECORDS, "notesctl-editor", "notesctl-permissions", ".notesctl-lib-dir",
    ), "old\n")
    _write(home / "Applications", tuple(f"{app}/generation" for app in (*APPS, "NotesCTL URL Handler.app")), "old\n")
    _write(home / "Library/LaunchAgents", (*JOBS, "retired.plist"), "old\n")
    _write(home / "Library/Application Support/NotesCTL", ("preferences.json",), "old\n")
    (home / PRIVATE_FOLDER).mkdir(parents=True)
    arguments = [
        stage / "lib", home / PRIVATE_FOLDER, stage / "notesctl", home / ".local/bin/notesctl",
        *(path for app in APPS for path in (stage / app, home / "Applications" / app)),
        stage / "jobs", home / "Library/LaunchAgents", "-",
        home / "Applications/NotesCTL URL Handler.app", home / "Library/LaunchAgents/retired.plist",
        home / ".local/bin", library,
    ]
    return home, [str(value) for value in arguments]


def test_an_interrupted_upgrade_puts_the_old_layout_back_from_every_step(tmp_path):
    """Control-C or kill just before and just after each rename of the swap."""
    transaction = tmp_path / "publish-transaction.py"
    transaction.write_text(_publish_transaction_source(), encoding="utf-8")
    driver = (
        "import os, signal, sys\n"
        "real_replace = os.replace\n"
        "path, interrupt_at, number, late = sys.argv.pop(1), int(sys.argv.pop(1)), int(sys.argv.pop(1)), sys.argv.pop(1)\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
        "calls = 0\n"
        "def interrupted_replace(source, destination):\n"
        "    global calls\n"
        "    calls += 1\n"
        "    if calls == interrupt_at and late == 'before':\n"
        "        os.kill(os.getpid(), number)\n"
        "    real_replace(source, destination)\n"
        "    if calls == interrupt_at and late == 'after':\n"
        "        os.kill(os.getpid(), number)\n"
        "os.replace = interrupted_replace\n"
        "exec(compile(open(path, encoding='utf-8').read(), path, 'exec'), {'__name__': '__main__'})\n"
        "print(calls)\n"
    )

    def run(name: str, interrupt_at: int, number: int = signal.SIGINT, when: str = "before") -> tuple[Path, dict, subprocess.CompletedProcess]:
        home, arguments = _transaction_stage(tmp_path / name)
        before = _tree(home)
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", driver, str(transaction), str(interrupt_at), str(int(number)), when, *arguments],
            capture_output=True, text=True, timeout=30,
        )
        return home, before, result

    home, _before, result = run("uninterrupted", 0)
    assert result.returncode == 0, result.stderr
    renames = int(result.stdout)
    assert sorted(path.name for path in (home / ".local/bin").iterdir()) == ["notesctl"]
    assert not (home / OLD_LIBRARY).exists()
    assert set(_tree(home).values()) == {"new\n", "old\n", None}
    assert [name for name, text in _tree(home).items() if text == "old\n"] == [
        "Library/Application Support/NotesCTL/preferences.json"
    ]

    for step in range(1, renames + 1):
        number = signal.SIGTERM if step % 2 else signal.SIGINT
        for when in ("before", "after"):
            home, before, result = run(f"step-{step}-{when}", step, number, when)
            assert result.returncode != 0, (step, when)
            assert _tree(home) == before, (step, number, when)


def test_backup_cleanup_failure_keeps_committed_generation_and_recovery_copy(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new\\n' > \"$output\"\n"
    env, bin_dir, _lib_dir = _fake_installer_env(tmp_path, compiler)
    bin_dir.mkdir(parents=True)
    old_launcher = bin_dir / "notesctl"
    old_launcher.write_text(f"{OUR_LAUNCHER}old launcher\n", encoding="utf-8")
    env["NOTESCTL_TEST_BACKUP_CLEANUP_FAIL_AT"] = str(LAUNCHER_PAIR)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    assert old_launcher.read_text(encoding="utf-8") != f"{OUR_LAUNCHER}old launcher\n"
    backup = bin_dir / "notesctl.notesctl-transaction-backup"
    assert backup.read_text(encoding="utf-8") == f"{OUR_LAUNCHER}old launcher\n"
    assert "committed NotesCTL generation but could not remove transaction backup" in result.stderr


def test_stale_transaction_backup_fails_closed_without_erasing_it(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new\\n' > \"$output\"\n"
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    # Reach the publish transaction on every platform.
    _executable(Path(env["PATH"].split(":", 1)[0]) / "codesign", "#!/bin/sh\nexit 0\n")
    bin_dir.mkdir(parents=True)
    old_launcher = bin_dir / "notesctl"
    old_launcher.write_text(f"{OUR_LAUNCHER}old launcher\n", encoding="utf-8")
    stale = bin_dir / "notesctl.notesctl-transaction-backup"
    stale.write_text("recovery generation\n", encoding="utf-8")
    old_package = lib_dir / "notesctl"
    old_package.mkdir(parents=True)
    (old_package / "old-generation").write_text("old package\n", encoding="utf-8")
    (old_package / "cli.py").touch()
    stale_app = tmp_path / "prefix/Applications/NotesCTL Link Service.app.notesctl-transaction-backup"
    stale_app.mkdir(parents=True)
    (stale_app / "old-generation").write_text("recovery app\n", encoding="utf-8")

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert old_launcher.read_text(encoding="utf-8") == f"{OUR_LAUNCHER}old launcher\n"
    assert stale.read_text(encoding="utf-8") == "recovery generation\n"
    assert (old_package / "old-generation").read_text(encoding="utf-8") == "old package\n"
    assert (stale_app / "old-generation").read_text(encoding="utf-8") == "recovery app\n"
    # A plain error names every backup and the safe way to clear it.
    assert "Traceback" not in result.stderr
    assert "ERROR: an earlier NotesCTL install left these transaction backups" in result.stderr
    assert f"  {stale}\n" in result.stderr
    assert f"  {stale_app}\n" in result.stderr
    normalized = " ".join(result.stderr.split())
    assert "If that path exists, delete the backup or move it to the Trash" in normalized
    assert "if it is missing, rename the backup back to that path" in normalized


def test_failure_before_publish_preserves_aliases_and_optional_old_generation(tmp_path):
    env, bin_dir, lib_dir = _fake_installer_env(tmp_path, "#!/bin/sh\nexit 1\n")
    prefix = tmp_path / "prefix"
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    old_alias_target = bin_dir / "old-notes"
    old_alias_target.write_text("old alias target\n", encoding="utf-8")
    (bin_dir / "notes").symlink_to(old_alias_target.name)
    old_optional = bin_dir / "notesctl-paperkit-decode"
    old_optional.write_text("old optional helper\n", encoding="utf-8")
    old_setup = prefix / "Applications/NotesCTL Resilient Links.app"
    old_setup.mkdir(parents=True)
    (old_setup / "old-generation").write_text("old app\n", encoding="utf-8")

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode != 0
    assert (bin_dir / "notes").is_symlink()
    assert (bin_dir / "notes").readlink() == Path(old_alias_target.name)
    assert old_optional.read_text(encoding="utf-8") == "old optional helper\n"
    assert (old_setup / "old-generation").read_text(encoding="utf-8") == "old app\n"


def test_upgrade_preserves_all_user_owned_notesctl_state(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new helper\\n' > \"$output\"\n"
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, compiler)
    support = tmp_path / "prefix/Library/Application Support/NotesCTL"
    templates = support / "templates"
    templates.mkdir(parents=True)
    state = {
        templates / "custom.json": "{\"name\":\"custom\"}\n",
        support / "paragraph-links.json": '{"version":1,"anchors":{"kept":{}}}\n',
        support / "preferences.json": '{"tailnet.auto-serve":false}\n',
        support / "editor-token": "preserved-token\n",
    }
    for path, value in state.items():
        path.write_text(value, encoding="utf-8")
        if path.name == "editor-token":
            path.chmod(0o600)

    subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    for path, value in state.items():
        assert path.read_text(encoding="utf-8") == value
    assert stat.S_IMODE((support / "editor-token").stat().st_mode) == 0o600


def test_installer_publishes_launch_agents_launchd_accepts_under_umask_002(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new helper\\n' > \"$output\"\n"
    env, _bin_dir, _lib_dir = _fake_installer_env(tmp_path, compiler)
    _executable(Path(env["PATH"].split(":", 1)[0]) / "codesign", "#!/bin/sh\nexit 0\n")

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        preexec_fn=lambda: os.umask(0o002),
    )

    assert result.returncode == 0, result.stderr
    agents = sorted((tmp_path / "prefix/Library/LaunchAgents").glob("*.plist"))
    assert [agent.name for agent in agents] == [
        "net.macstories.notesctl.editor.plist",
        "net.macstories.notesctl.read-broker.plist",
        "net.macstories.notesctl.resolver.plist",
    ]
    # launchd refuses to load a job file that its group or others can write.
    assert {agent.name: stat.S_IMODE(agent.stat().st_mode) for agent in agents} == {
        agent.name: 0o644 for agent in agents
    }


def test_installer_ignores_finder_metadata_in_the_unpacked_folder(tmp_path):
    compiler = "#!/bin/sh\noutput=\nwhile [ \"$#\" -gt 0 ]; do if [ \"$1\" = -o ]; then shift; output=$1; fi; shift; done\nprintf 'new helper\\n' > \"$output\"\n"
    env, _bin_dir, lib_dir = _fake_installer_env(tmp_path, compiler)
    _executable(Path(env["PATH"].split(":", 1)[0]) / "codesign", "#!/bin/sh\nexit 0\n")
    source = tmp_path / "NotesCTL folder"
    for relative_path in INSTALLER_SOURCE_FILES:
        (source / relative_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative_path, source / relative_path)
    shutil.copytree(
        ROOT / "notesctl", source / "notesctl", ignore=shutil.ignore_patterns("__pycache__")
    )
    for plugin_path in (".agents", ".claude-plugin", "plugins"):
        shutil.copytree(ROOT / plugin_path, source / plugin_path)
    # Browsing the folder in Finder, or unpacking it on exFAT, FAT, or SMB.
    for relative_path in (
        ".DS_Store",
        "._install.sh",
        "notesctl/.DS_Store",
        "notesctl/._cli.py",
        "notesctl/._template_editor_assets",
        "notesctl/template_editor_assets/.DS_Store",
        "notesctl/template_editor_assets/._app.js",
        "notesctl/mcp/._server.py",
    ):
        (source / relative_path).write_bytes(b"\x00\x05\x16\x07Finder metadata")

    result = subprocess.run(
        ["/bin/sh", str(source / "install.sh"), "--from-source"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    _assert_installed_package_matches_source(lib_dir)
    assert not [
        path
        for path in (lib_dir / "notesctl").rglob("*")
        if path.name == ".DS_Store" or path.name.startswith("._")
    ]


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS code signing")
def test_signed_capability_host_rejects_a_tampered_sealed_resource(tmp_path):
    env = os.environ.copy()
    prefix = tmp_path / "prefix"
    actual_prefix = tmp_path / "actual-prefix"
    actual_prefix.mkdir()
    prefix.symlink_to(actual_prefix, target_is_directory=True)
    env.pop("NOTESCTL_CAPABILITY_PYTHON", None)
    env.update(
        {
            "PREFIX": str(prefix),
            "HOME": str(prefix),
            "NOTESCTL_SKIP_LAUNCHSERVICES": "1",
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONHOME": "/invalid/notesctl-python-home",
            "PYTHONPATH": "/invalid/notesctl-python-path",
            "LC_ALL": "C",
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "ascii",
        }
    )
    subprocess.run(
        ["/bin/sh", str(ROOT / "install.sh"), "--from-source"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=240,
    )
    app = prefix / "Applications/NotesCTL Capability Host.app"
    _assert_installed_client_launchers(
        prefix / ".local/bin",
        prefix / PRIVATE_FOLDER,
        expected_python=(prefix / PRIVATE_FOLDER / "runtime/bin/python3").resolve(),
        hostile_cwd=tmp_path / "unrelated command folder",
    )
    cli = prefix / ".local/bin/notesctl"
    result = subprocess.run([str(cli), "--version"], env=env, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == f"notesctl {VERSION}"
    for name in ("NotesCTL Capability Host.app", "NotesCTL Link Service.app"):
        runtime_app = prefix / "Applications" / name
        runner = runtime_app / "Contents/MacOS/NotesCTL Python Runtime"
        info = subprocess.run([str(runner), "--runtime-info"], env=env, capture_output=True, text=True, check=True)
        payload = json.loads(info.stdout)
        assert payload["kind"] == "bundled-cpython"
        assert payload["isolated"] is True
        assert payload["utf8Mode"] is True
        assert payload["filesystemEncoding"] == "utf-8"
        assert payload["stdioEncoding"] == ["utf-8"] * 3
        assert all(Path(p).is_relative_to(runtime_app.resolve()) for p in payload["paths"])
        rejected = subprocess.run([str(runner), "-c", "raise SystemExit(99)"], env=env, capture_output=True)
        assert rejected.returncode == 70
        assert not (runtime_app / "Contents/Resources/Python/bin").exists()
    # The unprivileged role executes its own embedded archive without trusting
    # any descriptor supplied by the caller. This never accesses Apple Notes.
    link = prefix / "Applications/NotesCTL Link Service.app"
    signed = subprocess.run(["/usr/bin/codesign", "-d", "--verbose=4", str(link)], capture_output=True, text=True, check=True)
    cdhash = re.search(r"CDHash=([a-f0-9]{40})", signed.stderr).group(1)
    result = subprocess.run(
        [str(link / "Contents/MacOS/NotesCTL Python Runtime"), "-I", "-S", "/dev/fd/198", "resolver", "--help"],
        env={**env, "NOTESCTL_CAPABILITY_HOST_CDHASH": cdhash}, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
    runtime = app / "Contents/Resources/capability-runtime.json"
    with runtime.open("a", encoding="utf-8") as handle:
        handle.write(" \n")
    socket_path = prefix / "Library/Application Support/NotesCTL/read-broker.sock"
    result = subprocess.run(
        [
            str(app / "Contents/MacOS/NotesCTL Capability Host"),
            "--run-read-broker",
            "--socket",
            str(socket_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 64
    assert not socket_path.exists()
    diagnostic = subprocess.run([str(app / "Contents/MacOS/NotesCTL Python Runtime"), "--runtime-info"], capture_output=True)
    assert diagnostic.returncode == 70
    stdlib = link / "Contents/Resources/Python/lib/python313.zip"
    with stdlib.open("ab") as handle:
        handle.write(b"tampered")
    rejected = subprocess.run(
        [str(link / "Contents/MacOS/NotesCTL Python Runtime"), "--runtime-info"], capture_output=True,
    )
    assert rejected.returncode == 70


    subprocess.run(["/bin/sh", str(ROOT / "uninstall.sh")], env=env, check=True, capture_output=True)
    assert not (prefix / PRIVATE_FOLDER).exists()


def test_runtime_resolves_helpers_from_custom_bin_without_path_lookup(tmp_path, monkeypatch):
    bin_dir = tmp_path / "custom-bin"
    bin_dir.mkdir()
    helper = _executable(bin_dir / "notesctl-private", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("NOTESCTL_BIN_DIR", str(bin_dir))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    resolved = resolve_binary_path(__file__, "notesctl-private", "NOTESCTL_PRIVATE_PATH")

    assert resolved == helper


def test_source_manifest_contains_full_native_installer_surface():
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    repository_assets = {
        path.name
        for path in ROOT.iterdir()
        if path.is_file()
        and path.suffix in {".m", ".plist", ".swift", ".c"}
    }
    repository_assets.update(
        {
            "install.sh",
            "uninstall.sh",
            "notesctl-apple-events.entitlements",
            "scripts/build_payload.sh",
            "scripts/download_release.sh",
            "scripts/sign_payload.py",
            "scripts/local_signing.py",
            "scripts/build_capability_archive.py",
            "scripts/paperkit_toolchain.py",
            "scripts/bootstrap_python.sh",
            "scripts/python-runtime.json",
            "scripts/prepare_python_runtime.py",
            "bin/notesctl",
            "bin/notesctl-editor",
        }
    )

    release_sources = ("notesctl-installer.swift", "notesctl-installer-Info.plist")
    assert set(INSTALLER_SOURCE_FILES + release_sources) == repository_assets

    for relative_path in INSTALLER_SOURCE_FILES + release_sources:
        if relative_path.startswith("scripts/"):
            assert "recursive-include scripts *.py" in manifest
        else:
            assert f"include {relative_path}" in manifest

    assert "recursive-include plugins *" in manifest
    assert "include .agents/plugins/marketplace.json" in manifest
    assert "recursive-include docs *.txt" not in manifest
    assert "recursive-include examples *.md *.json" in manifest
    assert "recursive-include tests *.py *.m" in manifest
    assert "recursive-include bin *" not in manifest
    assert "classdump" not in manifest
    assert "notesshared-methods.txt" not in manifest
    assert "docs/notesshared-classes.txt" not in manifest


def test_uninstall_removes_owned_files_and_preserves_user_templates(tmp_path):
    prefix = tmp_path / "prefix"
    bin_dir = prefix / ".local" / "bin"
    lib_dir = prefix / ".local" / "share" / "notesctl"
    package_dir = lib_dir / "notesctl"
    template_dir = prefix / "Library" / "Application Support" / "NotesCTL" / "templates"
    paragraph_link_store = prefix / "Library" / "Application Support" / "NotesCTL" / "paragraph-links.json"
    resilient_config = prefix / "Library" / "Application Support" / "NotesCTL" / "resilient-links.json"
    resolver_marker = prefix / "Library" / "Application Support" / "NotesCTL" / "resolver-active"
    handler_app = prefix / "Applications" / "NotesCTL Capability Host.app"
    legacy_host = prefix / "Applications" / "NotesCTL URL Handler.app"
    link_service_app = prefix / "Applications" / "NotesCTL Link Service.app"
    setup_app = prefix / "Applications" / "NotesCTL Resilient Links.app"
    handler_agent = prefix / "Library" / "LaunchAgents" / "net.macstories.notesctl.url-handler-registration.plist"
    resolver_agent = prefix / "Library" / "LaunchAgents" / "net.macstories.notesctl.resolver.plist"
    broker_agent = prefix / "Library" / "LaunchAgents" / "net.macstories.notesctl.read-broker.plist"
    editor_agent = prefix / "Library" / "LaunchAgents" / "net.macstories.notesctl.editor.plist"
    broker_socket = (
        prefix
        / "Library"
        / "Application Support"
        / "NotesCTL"
        / "read-broker.sock"
    )
    executables = {
        "notesctl",
        "notesctl-bridge",
        "notesctl-private",
        "notesctl-permissions",
        "notesctl-pasteboard",
        "notesctl-link-setup",
        "notesctl-read-broker",
        "notesctl-transcribe",
        "notesctl-pencilkit",
        "notesctl-paper",
        "notesctl-paperkit-decode",
        "notesctl-paperkit-create",
    }
    aliases = {"notectl", "notes", "applenotes", "nctl"}

    bin_dir.mkdir(parents=True)
    package_dir.mkdir(parents=True)
    (package_dir / "cli.py").touch()
    template_dir.mkdir(parents=True)
    handler_app.mkdir(parents=True)
    legacy_host.mkdir(parents=True)
    link_service_app.mkdir(parents=True)
    setup_app.mkdir(parents=True)
    (lib_dir / "uninstall.sh").parent.mkdir(parents=True, exist_ok=True)
    (lib_dir / "uninstall.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    handler_agent.parent.mkdir(parents=True)
    handler_agent.touch()
    resolver_agent.touch()
    broker_agent.touch()
    editor_agent.touch()
    broker_socket.touch()
    for executable in executables:
        (bin_dir / executable).touch()
    (bin_dir / "notesctl").write_text(OUR_LAUNCHER, encoding="utf-8")
    legacy_notes = bin_dir / "legacy-notes"
    legacy_notes.touch()
    for alias in aliases:
        (bin_dir / alias).symlink_to("notesctl")
    alias_backups = lib_dir / "alias-backups"
    alias_backups.mkdir(parents=True)
    (alias_backups / "notes").symlink_to("legacy-notes")
    (bin_dir / ".notesctl-lib-dir").touch()
    (bin_dir / ".notesctl-url-handler-app").write_text(f"{handler_app}\n", encoding="utf-8")
    (bin_dir / ".notesctl-build-report.json").write_text("{}\n", encoding="utf-8")
    (bin_dir / "unrelated-tool").touch()
    (package_dir / "__init__.py").touch()
    (lib_dir / "libnotesctl-paperkit-create.dylib").touch()
    (lib_dir / "unrelated-library").touch()
    saved_template = template_dir / "macstories.json"
    saved_template.write_text("{}\n", encoding="utf-8")
    paragraph_link_store.write_text('{"version":1,"anchors":{}}\n', encoding="utf-8")
    resilient_config.write_text('{"version":1,"enabled":true}\n', encoding="utf-8")
    resolver_marker.write_text("active\n", encoding="utf-8")
    publish_destinations = {
        package_dir,
        handler_app,
        link_service_app,
        setup_app,
        *(bin_dir / name for name in (
            "notesctl",
            "notesctl-link-setup",
            "notesctl-resolver",
            "notesctl-read-broker",
            "notesctl-editor",
            "notesctl-bridge",
            "notesctl-permissions",
            "notesctl-pasteboard",
            "notesctl-transcribe",
            "notesctl-private",
            "notesctl-pencilkit",
            "notesctl-paper",
            "notesctl-paperkit-decode",
            "notesctl-paperkit-create",
            ".notesctl-lib-dir",
            ".notesctl-runtime-paths.json",
            ".notesctl-build-report.json",
            ".notesctl-link-setup-app",
            ".notesctl-url-handler-app",
            ".notesctl-link-service-app",
            ".notesctl-url-handler-signing-identity",
        )),
        lib_dir / "libnotesctl-paperkit-create.dylib",
        handler_agent,
        resolver_agent,
        broker_agent,
        editor_agent,
    }
    transaction_backups = {
        destination.with_name(destination.name + ".notesctl-transaction-backup")
        for destination in publish_destinations
    }
    for backup in transaction_backups:
        backup.parent.mkdir(parents=True, exist_ok=True)
        if backup.name.endswith(".app.notesctl-transaction-backup") or backup == package_dir.with_name(
            "notesctl.notesctl-transaction-backup"
        ):
            backup.mkdir(exist_ok=True)
            (backup / "old-generation").write_text("old\n", encoding="utf-8")
        else:
            backup.write_text("old\n", encoding="utf-8")
    foreign_backups = {
        bin_dir / "custom.notesctl-transaction-backup",
        bin_dir / "notesctl.notesctl-transaction-backup.keep",
        template_dir / "macstories.json.notesctl-transaction-backup",
        paragraph_link_store.with_name(
            "paragraph-links.json.notesctl-transaction-backup"
        ),
    }
    for backup in foreign_backups:
        backup.write_text("preserve\n", encoding="utf-8")

    env = os.environ.copy()
    env.pop("NOTESCTL_BIN_DIR", None)
    env.pop("NOTESCTL_LIB_DIR", None)
    env.update(
        {
            "PREFIX": str(prefix),
            "HOME": str(prefix),
            "NOTESCTL_SKIP_LAUNCHSERVICES": "1",
        }
    )
    result = subprocess.run(
        ["/bin/sh", str(ROOT / "uninstall.sh")],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    assert "Removed preferences, the editor token, and resilient-link configuration" in result.stdout
    assert "preserved saved Markdown templates, saved searches, and the paragraph-link registry" in result.stdout

    assert all(not (bin_dir / executable).exists() for executable in executables)
    assert all(not (bin_dir / alias).is_symlink() for alias in aliases - {"notes"})
    assert (bin_dir / "notes").is_symlink()
    assert (bin_dir / "notes").readlink() == Path("legacy-notes")
    assert not alias_backups.exists()
    assert not (bin_dir / ".notesctl-lib-dir").exists()
    assert not (bin_dir / ".notesctl-url-handler-app").exists()
    assert not (bin_dir / ".notesctl-runtime-paths.json").exists()
    assert not (bin_dir / ".notesctl-build-report.json").exists()
    assert not package_dir.exists()
    assert not (lib_dir / "libnotesctl-paperkit-create.dylib").exists()
    assert (bin_dir / "unrelated-tool").exists()
    assert (lib_dir / "unrelated-library").exists()
    assert saved_template.read_text(encoding="utf-8") == "{}\n"
    assert paragraph_link_store.is_file()
    assert all(not backup.exists() for backup in transaction_backups)
    assert all(backup.read_text(encoding="utf-8") == "preserve\n" for backup in foreign_backups)
    assert not handler_app.exists()
    assert not legacy_host.exists()
    assert not (lib_dir / "uninstall.sh").exists()
    assert not link_service_app.exists()
    assert not setup_app.exists()
    assert not handler_agent.exists()
    assert not resolver_agent.exists()
    assert not broker_agent.exists()
    assert not editor_agent.exists()
    assert not broker_socket.exists()
    assert not resilient_config.exists()
    assert not resolver_marker.exists()


def test_uninstall_stops_only_the_jobs_this_install_loaded(tmp_path):
    prefix = tmp_path / "custom-prefix"
    prefix.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    _executable(fake_bin / "launchctl", FAKE_LAUNCHCTL)
    state = tmp_path / "launchctl-state"
    state.mkdir()
    # The real install, loaded from the account's own LaunchAgents folder.
    real_agents = tmp_path / "real-home/Library/LaunchAgents"
    for label in ("read-broker", "resolver", "editor", "url-handler-registration", "mcp-http"):
        (state / f"net.macstories.notesctl.{label}").write_text(
            f"{real_agents}/net.macstories.notesctl.{label}.plist\n", encoding="utf-8"
        )
    # This install's own editor.
    ours = prefix / "Library/LaunchAgents/net.macstories.notesctl.editor.plist"
    (state / "net.macstories.notesctl.editor").write_text(f"{ours}\n", encoding="utf-8")
    # The package is present, so uninstall reaches the tailnet routes. Both
    # the real install's resolver (9390) and this install's editor (9392) are
    # published.
    lib_dir = prefix / ".local/share/notesctl"
    shutil.copytree(ROOT / "notesctl", lib_dir / "notesctl")
    (lib_dir / "runtime/bin").mkdir(parents=True)
    (lib_dir / "runtime/bin/python3").symlink_to(sys.executable)
    tailscale_log = tmp_path / "tailscale.log"
    routes = {
        "Web": {
            "mac.tailnet.ts.net:9390": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9391"}}},
            "mac.tailnet.ts.net:9392": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9393"}}},
        }
    }
    tailscale = _executable(
        tmp_path / "tailscale",
        "#!/bin/sh\n"
        f'printf \'%s\\n\' "$*" >> {shlex.quote(str(tailscale_log))}\n'
        f'[ "$*" != "serve status --json" ] || printf \'%s\\n\' {shlex.quote(json.dumps(routes))}\n',
    )
    env = {
        **os.environ,
        "PREFIX": str(prefix),
        "HOME": str(prefix),
        "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        "NOTESCTL_SKIP_LAUNCHSERVICES": "0",
        "NOTESCTL_TEST_LAUNCHCTL_STATE_DIR": str(state),
        "NOTESCTL_TAILSCALE_PATH": str(tailscale),
    }
    for name in ("NOTESCTL_BIN_DIR", "NOTESCTL_LIB_DIR", "NOTESCTL_APP_DIR", "NOTESCTL_LAUNCH_AGENT_DIR"):
        env.pop(name, None)

    result = subprocess.run(
        ["/bin/sh", str(ROOT / "uninstall.sh")], capture_output=True, text=True, env=env, check=True
    )

    assert sorted(path.name for path in state.iterdir()) == [
        "net.macstories.notesctl.mcp-http",
        "net.macstories.notesctl.read-broker",
        "net.macstories.notesctl.resolver",
        "net.macstories.notesctl.url-handler-registration",
    ]
    assert "Left the Capability Host running: another NotesCTL install loaded it." in result.stdout
    withdrawn = [line for line in tailscale_log.read_text(encoding="utf-8").splitlines() if line.endswith(" off")]
    assert withdrawn == ["serve --yes --https=9392 --set-path=/ off"]


def test_git_does_not_track_prebuilt_native_helpers():
    if not (ROOT / ".git").exists():
        return

    result = subprocess.run(
        ["git", "ls-files"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    tracked = {
        relative_path
        for relative_path in result.stdout.splitlines()
        if (ROOT / relative_path).exists()
    }
    helper_binaries = {
        "notesctl-bridge",
        "notesctl-paper",
        "notesctl-paperkit-create",
        "notesctl-paperkit-decode",
        "notesctl-pencilkit",
        "notesctl-permissions",
        "notesctl-pasteboard",
        "notesctl-private",
        "notesctl-transcribe",
        "libnotesctl-paperkit-create.dylib",
    }

    assert tracked.isdisjoint(helper_binaries)


def test_old_system_python_gets_the_source_launcher_guard_not_an_annotation_crash():
    python = Path("/usr/bin/python3")
    if not python.is_file():
        pytest.skip("system Python is unavailable")
    version = subprocess.run(
        [str(python), "-c", "import sys; print(sys.version_info[:2] < (3, 13))"],
        check=True,
        capture_output=True,
        text=True,
    )
    if version.stdout.strip() != "True":
        pytest.skip("system Python is new enough")

    result = subprocess.run(
        [str(python), str(ROOT / "bin/notesctl"), "--version"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "notesctl requires Python 3.13 or newer" in result.stderr
    assert "TypeError" not in result.stderr

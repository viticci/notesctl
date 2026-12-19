"""Download integrity checks must precede runtime extraction or execution."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]


def _executable(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_bootstrap_rejects_corrupt_cache_and_download_before_extraction(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    lock = json.loads((ROOT / "scripts/python-runtime.json").read_text())
    lock["architectures"]["arm64"]["sha256"] = "0" * 64
    (scripts / "python-runtime.json").write_text(json.dumps(lock))
    cache = tmp_path / "Library/Caches/NotesCTL"
    cache.mkdir(parents=True)
    (cache / f"python-{lock['version']}-arm64.tar.gz").write_bytes(b"corrupt cache")
    downloaded = tmp_path / "downloaded"
    extracted = tmp_path / "extracted"
    downloader = tmp_path / "curl"
    downloader.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {shlex.quote(str(downloaded))}\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = --output ]; then printf 'corrupt download' > \"$2\"; exit 0; fi\n"
        "  shift\n"
        "done\nexit 1\n"
    )
    downloader.chmod(0o755)
    unpacker = tmp_path / "tar"
    unpacker.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(extracted))}\nexit 99\n")
    unpacker.chmod(0o755)
    # Read the lock the way `plutil -extract KEYPATH raw -o - FILE` does, so the
    # check also runs where macOS plutil is unavailable.
    property_reader = _executable(
        tmp_path / "plutil",
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} -I -S -c '\n"
        "import json, sys\n"
        "value = json.load(open(sys.argv[2], encoding=\"utf-8\"))\n"
        "for key in sys.argv[1].split(\".\"):\n"
        "    value = value[key]\n"
        "print(value)\n"
        "' \"$2\" \"$6\"\n",
    )
    private_tmp = tmp_path / "private-tmp"
    private_tmp.mkdir()
    bootstrap = (ROOT / "scripts/bootstrap_python.sh").read_text()
    # Redirect the script's own /private/tmp/ first: on macOS tmp_path itself
    # can live under /private/tmp, so doing it last would rewrite the fakes.
    bootstrap = bootstrap.replace("/private/tmp/", f"{private_tmp}/")
    bootstrap = bootstrap.replace("/usr/bin/curl", shlex.quote(str(downloader)))
    bootstrap = bootstrap.replace("/usr/bin/tar", shlex.quote(str(unpacker)))
    bootstrap = bootstrap.replace("/usr/bin/plutil", shlex.quote(str(property_reader)))
    script = tmp_path / "test-bootstrap.sh"
    script.write_text(
        "#!/bin/sh\nset -eu\n"
        f"SOURCE_DIR={shlex.quote(str(tmp_path))}\nNATIVE_ARCH=arm64\n"
        + bootstrap
        + "\ntrap 'exit_code=$?; notesctl_cleanup_bootstrap; exit \"$exit_code\"' 0\n"
        + "notesctl_bootstrap_python\n"
    )
    result = subprocess.run(
        ["/bin/sh", str(script)],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0
    assert "checksum did not match" in result.stderr
    assert downloaded.exists()
    assert not extracted.exists()
    assert not (tmp_path / ".local").exists()
    assert not list(private_tmp.iterdir())

    # A slow link must be able to finish the download: only a stall aborts it,
    # while retries and the checksum above stay in force.
    arguments = downloaded.read_text(encoding="utf-8").splitlines()
    assert "--max-time" not in arguments
    speed_limit = arguments.index("--speed-limit")
    assert arguments[speed_limit : speed_limit + 4] == [
        "--speed-limit", "10240", "--speed-time", "60",
    ]
    assert arguments[arguments.index("--retry") + 1] == "2"
    assert arguments[arguments.index("--proto") + 1] == "=https"
    assert arguments[arguments.index("--proto-redir") + 1] == "=https"
    assert "--fail" in arguments
    assert arguments[-1] == lock["architectures"]["arm64"]["url"]


def _managed_install_source(tmp_path: Path) -> tuple[Path, Path]:
    """Copy the payload builder beside a bootstrap stand-in that records being sourced."""
    source = tmp_path / "source"
    (source / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/build_payload.sh", source / "scripts/build_payload.sh")
    bootstrap_marker = tmp_path / "runtime-bootstrap-started"
    (source / "scripts/bootstrap_python.sh").write_text(
        "notesctl_bootstrap_python() {\n"
        f"  touch {shlex.quote(str(bootstrap_marker))}\n"
        "  return 1\n"
        "}\n"
        "notesctl_cleanup_bootstrap() { :; }\n",
        encoding="utf-8",
    )
    return source / "scripts/build_payload.sh", bootstrap_marker


@pytest.mark.parametrize("missing", ["developer-directory", "swiftc", "clang", None])
def test_managed_install_checks_developer_tools_before_the_runtime_download(
    tmp_path, missing
):
    installer, bootstrap_marker = _managed_install_source(tmp_path)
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
    # /usr/bin/swiftc and /usr/bin/clang are xcode-select shims that exist even
    # without the Command Line Tools; xcode-select and xcrun tell the truth.
    _executable(
        fake_bin / "xcode-select",
        "#!/bin/sh\n"
        + (
            "printf 'xcode-select: error: unable to get active developer directory\\n' >&2\n"
            "exit 2\n"
            if missing == "developer-directory"
            else "[ \"$*\" = -p ] || exit 97\n"
            "printf '/Library/Developer/CommandLineTools\\n'\n"
        ),
    )
    _executable(
        fake_bin / "xcrun",
        "#!/bin/sh\n"
        "[ \"$#\" -eq 2 ] && [ \"$1\" = --find ] || exit 97\n"
        f"[ \"$2\" != {shlex.quote(str(missing))} ] || exit 1\n"
        "printf '/Library/Developer/CommandLineTools/usr/bin/%s\\n' \"$2\"\n",
    )
    prefix = tmp_path / "prefix"
    environment = os.environ.copy()
    environment.pop("NOTESCTL_CAPABILITY_PYTHON", None)
    environment.update(
        {
            "HOME": str(tmp_path / "home"),
            "PREFIX": str(prefix),
            "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        }
    )

    payload = tmp_path / "payload"
    result = subprocess.run(
        ["/bin/sh", str(installer), "--output", str(payload)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert not prefix.exists()
    assert not payload.exists()
    if missing is None:
        assert bootstrap_marker.exists()
        assert "Command Line Tools" not in result.stderr
    else:
        assert not bootstrap_marker.exists()
        assert "ERROR: the Apple Command Line Tools are required" in result.stderr
        assert "xcode-select --install" in result.stderr


def test_staged_stdlib_imports_bytecode_and_keeps_source(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "prepare_python_runtime", ROOT / "scripts/prepare_python_runtime.py"
    )
    staging = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(staging)
    series = f"{sys.version_info.major}.{sys.version_info.minor}"
    source = tmp_path / "source"
    stdlib = source / "lib" / f"python{series}"
    (stdlib / "lib-dynload").mkdir(parents=True)
    (stdlib / "LICENSE.txt").write_text("license\n", encoding="utf-8")
    (stdlib / "stagedprobe.py").write_text("VALUE = 42\n", encoding="utf-8")
    (source / "lib" / f"libpython{series}.dylib").write_bytes(b"")
    (source / "bin").mkdir()
    (source / "bin" / f"python{series}").write_bytes(b"")

    staging.stage_runtime(source, tmp_path / "runtime", app=False, series=series)

    # Python never caches bytecode for a zip, so the staged pyc is what spares
    # every CLI call and host request from recompiling the stdlib.
    stdlib_zip = tmp_path / "runtime/lib" / f"python{series.replace('.', '')}.zip"
    probe = subprocess.run(
        [
            sys.executable, "-I", "-S", "-B", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import stagedprobe; "
            "print(stagedprobe.VALUE, stagedprobe.__file__.endswith('.pyc'), "
            "repr(stagedprobe.__loader__.get_source('stagedprobe')))",
            str(stdlib_zip),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.split(" ", 2) == ["42", "True", "'VALUE = 42\\n'\n"]

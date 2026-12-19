#!/usr/bin/env python3
"""Stage a relocatable CLI runtime or the libraries for a fixed app runner."""

import argparse
import importlib._bootstrap_external
import importlib.util
import json
import shutil
import sys
import zipfile
from pathlib import Path


def _bytecode(source: bytes, name: str) -> bytes | None:
    """Compile one stdlib module to an unchecked hash-based pyc, or None."""
    try:
        code = compile(source, name, "exec", dont_inherit=True, optimize=0)
    except SyntaxError:
        return None
    return bytes(
        importlib._bootstrap_external._code_to_hash_pyc(  # type: ignore[attr-defined]
            code, importlib.util.source_hash(source), checked=False
        )
    )


def stage_runtime(source: Path, destination: Path, *, app: bool, series: str) -> None:
    """Keep stdlib imports private and omit tools that installed NotesCTL never uses."""
    home = destination / "Contents/Resources/Python" if app else destination
    library = home / "lib"
    library.mkdir(parents=True)
    stdlib = source / "lib" / f"python{series}"
    excluded = {"site-packages", "ensurepip", "__pycache__", "test", "tkinter", "idlelib", "turtledemo"}
    # Python never writes bytecode into a zip, so a source-only stdlib is
    # recompiled on every start: about 300 ms for each CLI call and each
    # Capability Host request. The installer runs this script with the
    # runtime's own interpreter, so it can add matching bytecode beside the
    # sources; any other interpreter leaves the stdlib source-only.
    compile_bytecode = f"{sys.version_info.major}.{sys.version_info.minor}" == series
    # Stored ZIP entries need no extension module during Python's early startup.
    with zipfile.ZipFile(library / f"python{series.replace('.', '')}.zip", "w") as archive:
        for item in sorted(stdlib.rglob("*")):
            relative = item.relative_to(stdlib)
            if set(relative.parts) & excluded or relative.parts[0] == "lib-dynload":
                continue
            if item.is_file():
                name = relative.as_posix()
                archive.write(item, name)
                if compile_bytecode and item.suffix == ".py":
                    bytecode = _bytecode(item.read_bytes(), name)
                    if bytecode is not None:
                        entry = zipfile.ZipInfo.from_file(item, name + "c")
                        archive.writestr(entry, bytecode)
    shutil.copytree(
        stdlib / "lib-dynload", library / f"python{series}" / "lib-dynload",
        ignore=shutil.ignore_patterns("_tkinter*"),
    )
    frameworks = destination / "Contents/Frameworks" if app else library
    frameworks.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / "lib" / f"libpython{series}.dylib", frameworks)
    shutil.copy2(stdlib / "LICENSE.txt", home / "LICENSE.txt")
    if not app:
        (home / "bin").mkdir()
        shutil.copy2(source / "bin" / f"python{series}", home / "bin")
        (home / "bin/python3").symlink_to(f"python{series}")
    shutil.copytree(Path(__file__).with_name("python-licenses"), home / "licenses")
    lock = Path(__file__).with_name("python-runtime.json")
    (home / "runtime.json").write_text(lock.read_text(encoding="utf-8"), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--app", action="store_true")
    args = parser.parse_args()
    lock = json.loads(Path(__file__).with_name("python-runtime.json").read_text())
    stage_runtime(args.source, args.destination, app=args.app, series=lock["series"])


if __name__ == "__main__":
    main()

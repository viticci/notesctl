from __future__ import annotations

from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).parents[1]
BUILDER = ROOT / "scripts/build_capability_archive.py"


def _load_builder():
    spec = importlib.util.spec_from_file_location("notesctl_archive_builder", BUILDER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


builder = _load_builder()


def test_svg_analyzer_is_host_only_in_role_archives():
    module = "notesctl.svg_import"

    assert module in builder.PACKAGE_MODULES
    assert module in builder.HOST_MODULES
    assert module not in builder.LINK_SERVICE_MODULES
    assert module in builder.LINK_SERVICE_FORBIDDEN_MODULES


def test_workspace_reads_are_host_modules_and_the_plugin_is_not(tmp_path):
    # `notesctl workspace` runs in the Capability Host; the plugin serving it is MCP-side only.
    assert "notesctl.workspace" in builder.HOST_MODULES
    assert "notesctl.mcp.plugin" in builder.HOST_FORBIDDEN_MODULES
    assert "notesctl.mcp.plugin" in builder.LINK_SERVICE_FORBIDDEN_MODULES
    archive = tmp_path / "host.pyz"
    builder.build_archive(ROOT / "notesctl", archive, role="host")
    with zipfile.ZipFile(archive) as opened:
        names = set(opened.namelist())
    assert "notesctl/workspace.pyc" in names and "notesctl/mcp/plugin.pyc" not in names


def _minimal_package(tmp_path: Path) -> Path:
    package = tmp_path / "source/notesctl"
    assets = package / "fixture_assets"
    assets.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "from .cli import main\nraise SystemExit(main())\n",
        encoding="utf-8",
    )
    (package / "cli.py").write_text(
        """\
import importlib.resources
import json
import os
import sys

def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["help"]:
        print("fixture help")
        return 0
    if arguments[:1] != ["probe"]:
        return 2
    print(json.dumps({
        "arguments": arguments[1:],
        "stdin": sys.stdin.read(),
        "resource": importlib.resources.files("notesctl")
            .joinpath("fixture_assets", "index.html").read_text(),
        "privateHelper": os.environ.get("NOTESCTL_PRIVATE_PATH"),
        "pasteboardHelper": os.environ.get("NOTESCTL_PASTEBOARD_PATH"),
        "permissionsHelper": os.environ.get("NOTESCTL_PERMISSIONS_PATH"),
        "hostIdentity": {
            "active": os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE"),
            "runtime": os.environ.get("NOTESCTL_CAPABILITY_RUNTIME"),
            "cdhash": os.environ.get("NOTESCTL_CAPABILITY_HOST_CDHASH"),
            "app": os.environ.get("NOTESCTL_CAPABILITY_HOST_APP"),
        },
    }, sort_keys=True))
    return 0
""",
        encoding="utf-8",
    )
    (package / "read_broker.py").write_text(
        """\
import json
import os
import subprocess
import sys

def main(arguments):
    if arguments == ["--help"]:
        print("fixture broker help")
        return 0
    archive_fd = int(os.environ["NOTESCTL_CAPABILITY_ARCHIVE_FD"])
    archive_path = f"/dev/fd/{archive_fd}"
    broker_stdin = sys.stdin.read()
    children = []
    for index in range(8):
        result = subprocess.run(
            [sys.executable, "-I", "-S", archive_path, "cli", "probe", str(index)],
            input=f"child-stdin-{index}",
            text=True,
            capture_output=True,
            env=os.environ.copy(),
            pass_fds=(archive_fd,),
            check=False,
        )
        children.append({
            "returncode": result.returncode,
            "stderr": result.stderr,
            "payload": json.loads(result.stdout),
        })
    print(json.dumps({
        "arguments": arguments,
        "stdin": broker_stdin,
        "children": children,
    }, sort_keys=True))
    return 0
""",
        encoding="utf-8",
    )
    (package / "resolver_server.py").write_text(
        """\
import argparse

def main(arguments):
    parser = argparse.ArgumentParser(prog="fixture resolver")
    parser.parse_args(arguments)
    return 0
""",
        encoding="utf-8",
    )
    (package / "link_service_runtime.py").write_text(
        """\
def main(arguments):
    if len(arguments) != 1:
        raise SystemExit("fixture URL entry requires one anchor")
    print(arguments[0])
    return 0
""",
        encoding="utf-8",
    )
    (assets / "index.html").write_text("sealed-resource", encoding="utf-8")
    return package


def _fixture_manifests():
    declared_modules = frozenset(
        {
            "notesctl",
            "notesctl.__main__",
            "notesctl.cli",
            "notesctl.link_service_runtime",
            "notesctl.read_broker",
            "notesctl.resolver_server",
        }
    )
    declared_resources = frozenset({"fixture_assets/index.html"})
    host_modules = frozenset(
        {
            "notesctl",
            "notesctl.__main__",
            "notesctl.cli",
            "notesctl.read_broker",
        }
    )
    link_modules = frozenset(
        {
            "notesctl",
            "notesctl.link_service_runtime",
            "notesctl.resolver_server",
        }
    )
    host = builder.ArchiveManifest(
        role="host",
        entries=(
            builder.EntryPoint("broker", "notesctl.read_broker"),
            builder.EntryPoint("cli", "notesctl.__main__", run_as_module=True),
        ),
        modules=host_modules,
        resources=declared_resources,
        declared_modules=declared_modules,
        declared_resources=declared_resources,
        forbidden_modules=link_modules - {"notesctl"},
    )
    link = builder.ArchiveManifest(
        role="link-service",
        entries=(
            builder.EntryPoint("resolver", "notesctl.resolver_server"),
            builder.EntryPoint("url", "notesctl.link_service_runtime"),
        ),
        modules=link_modules,
        resources=frozenset(),
        declared_modules=declared_modules,
        declared_resources=declared_resources,
        forbidden_modules=host_modules - {"notesctl"},
    )
    return host, link


def _build_custom(package: Path, output: Path, manifest) -> None:
    builder.build_archive(package, output, manifest=manifest)


def _build_role(role: str, output: Path) -> None:
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(BUILDER),
            "--role",
            role,
            "--package-dir",
            str(ROOT / "notesctl"),
            "--output",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def _runtime_environment(role: str, runtime: Path, archive_fd: int) -> dict[str, str]:
    environment = {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "NOTESCTL_CAPABILITY_ARCHIVE_FD": str(archive_fd),
        "NOTESCTL_CAPABILITY_HOST_CDHASH": "a" * 40,
    }
    if role == "host":
        environment["NOTESCTL_CAPABILITY_HOST_ACTIVE"] = "1"
        environment["NOTESCTL_CAPABILITY_RUNTIME"] = str(runtime.resolve())
        environment["NOTESCTL_CAPABILITY_HOST_APP"] = str(
            runtime.resolve().parent.parent.parent
        )
    return environment


def _run_unlinked(
    archive: Path,
    *,
    role: str,
    runtime: Path,
    commands: list[list[str]],
    inputs: list[str] | None = None,
    python: str | Path | None = None,
) -> list[subprocess.CompletedProcess[str]]:
    archive_fd = os.open(archive, os.O_RDONLY | os.O_CLOEXEC)
    archive.unlink()
    try:
        results = []
        for index, arguments in enumerate(commands):
            results.append(
                subprocess.run(
                    [
                        str(python or sys.executable),
                        "-I",
                        "-S",
                        f"/dev/fd/{archive_fd}",
                        *arguments,
                    ],
                    input=(inputs or [""] * len(commands))[index],
                    text=True,
                    capture_output=True,
                    env=_runtime_environment(role, runtime, archive_fd),
                    pass_fds=(archive_fd,),
                    check=False,
                )
            )
        return results
    finally:
        os.close(archive_fd)


def _runtime(tmp_path: Path) -> Path:
    runtime = (
        tmp_path
        / "NotesCTL Capability Host.app"
        / "Contents/Resources/CapabilityRuntime"
    )
    (runtime / "bin").mkdir(parents=True)
    (runtime / "lib").mkdir()
    return runtime


@pytest.mark.parametrize(
    "missing",
    [
        "NOTESCTL_CAPABILITY_HOST_ACTIVE",
        "NOTESCTL_CAPABILITY_RUNTIME",
        "NOTESCTL_CAPABILITY_HOST_CDHASH",
        "NOTESCTL_CAPABILITY_HOST_APP",
    ],
)
def test_host_archive_rejects_an_incomplete_host_environment(tmp_path, missing):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    archive = tmp_path / "host.pyz"
    _build_custom(package, archive, host)
    runtime = _runtime(tmp_path)
    archive_fd = os.open(archive, os.O_RDONLY | os.O_CLOEXEC)
    archive.unlink()
    environment = _runtime_environment("host", runtime, archive_fd)
    environment.pop(missing)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                f"/dev/fd/{archive_fd}",
                "broker",
                "--help",
            ],
            text=True,
            capture_output=True,
            env=environment,
            pass_fds=(archive_fd,),
            check=False,
        )
    finally:
        os.close(archive_fd)

    assert result.returncode != 0
    assert "sealed capability host" in result.stderr


def test_host_archive_rejects_noncanonical_runtime_or_mismatched_app(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    runtime = _runtime(tmp_path)

    for replacement in ("runtime", "app", "runtime-symlink", "app-symlink"):
        archive = tmp_path / f"host-{replacement}.pyz"
        _build_custom(package, archive, host)
        archive_fd = os.open(archive, os.O_RDONLY | os.O_CLOEXEC)
        archive.unlink()
        environment = _runtime_environment("host", runtime, archive_fd)
        if replacement == "runtime":
            environment["NOTESCTL_CAPABILITY_RUNTIME"] = (
                f"{runtime.parent}/./{runtime.name}"
            )
        elif replacement == "app":
            environment["NOTESCTL_CAPABILITY_HOST_APP"] = str(
                tmp_path / "Other.app"
            )
        elif replacement == "runtime-symlink":
            alias = tmp_path / "CapabilityRuntime-alias"
            alias.symlink_to(runtime, target_is_directory=True)
            environment["NOTESCTL_CAPABILITY_RUNTIME"] = str(alias)
        else:
            alias = tmp_path / "NotesCTL Alias.app"
            alias.symlink_to(runtime.parent.parent.parent, target_is_directory=True)
            environment["NOTESCTL_CAPABILITY_RUNTIME"] = str(
                alias / "Contents/Resources/CapabilityRuntime"
            )
            environment["NOTESCTL_CAPABILITY_HOST_APP"] = str(alias)
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    f"/dev/fd/{archive_fd}",
                    "broker",
                    "--help",
                ],
                text=True,
                capture_output=True,
                env=environment,
                pass_fds=(archive_fd,),
                check=False,
            )
        finally:
            os.close(archive_fd)

        assert result.returncode != 0
        assert "sealed" in result.stderr


def _archive_names(manifest) -> set[str]:
    return {"__main__.pyc"} | {
        str(builder._module_path(module)) + "c" for module in manifest.modules
    } | {f"notesctl/{resource}" for resource in manifest.resources}


def test_custom_archive_is_deterministic_sourceless_and_preserves_resources(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    first = tmp_path / "first.pyz"
    second = tmp_path / "second.pyz"
    _build_custom(package, first, host)
    _build_custom(package, second, host)

    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert set(names) == _archive_names(host)
        assert "notesctl/fixture_assets/index.html" in names
        assert not any(name.endswith(".py") for name in names)
        assert not any("__pycache__" in name for name in names)
        assert archive.read("__main__.pyc").startswith(importlib.util.MAGIC_NUMBER)
        assert archive.read("notesctl/cli.pyc").startswith(importlib.util.MAGIC_NUMBER)
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())
        assert all((info.external_attr >> 16) & 0o777 == 0o644 for info in archive.infolist())


def test_threads_can_import_from_the_descriptor_archive_at_once(tmp_path):
    # Every open of /dev/fd/N shares one file offset, so two threads importing
    # different modules at once must not interleave zipimport's seek and read.
    import secrets

    package = tmp_path / "source/notesctl"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    lazy = [f"lazy_{index:02d}" for index in range(24)]
    for name in lazy:
        (package / f"{name}.py").write_text(
            f"PAYLOAD = {secrets.token_hex(32 * 1024)!r}\n", encoding="utf-8"
        )
    (package / "read_broker.py").write_text(
        """\
import importlib
import threading

def main(arguments):
    names = [f"notesctl.lazy_{index:02d}" for index in range(24)]
    barrier = threading.Barrier(len(names))
    errors = []

    def load(name):
        barrier.wait()
        try:
            importlib.import_module(name)
        except Exception as exc:
            errors.append(f"{name}: {exc!r}")

    threads = [threading.Thread(target=load, args=(name,)) for name in names]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    print("\\n".join(errors))
    return 1 if errors else 0
""",
        encoding="utf-8",
    )
    modules = frozenset(
        {"notesctl", "notesctl.read_broker", *(f"notesctl.{name}" for name in lazy)}
    )
    manifest = builder.ArchiveManifest(
        role="host",
        entries=(builder.EntryPoint("broker", "notesctl.read_broker"),),
        modules=modules,
        resources=frozenset(),
        declared_modules=modules,
        declared_resources=frozenset(),
        forbidden_modules=frozenset(),
    )
    archive = tmp_path / "threaded.pyz"
    _build_custom(package, archive, manifest)

    results = _run_unlinked(
        archive,
        role="host",
        runtime=_runtime(tmp_path),
        commands=[["broker"]] * 8,
    )

    assert [(result.returncode, result.stdout.strip()) for result in results] == [
        (0, "")
    ] * 8, [result.stdout + result.stderr for result in results]


def test_host_archive_preserves_stdin_resources_and_repeated_children(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    archive = tmp_path / "runtime.pyz"
    _build_custom(package, archive, host)
    runtime = _runtime(tmp_path)

    (result,) = _run_unlinked(
        archive,
        role="host",
        runtime=runtime,
        commands=[["broker", "--socket", "/private/tmp/test.sock"]],
        inputs=["broker-stdin"],
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["stdin"] == "broker-stdin"
    assert payload["arguments"] == ["--socket", "/private/tmp/test.sock"]
    assert len(payload["children"]) == 8
    for index, child in enumerate(payload["children"]):
        assert child["returncode"] == 0
        assert child["stderr"] == ""
        assert child["payload"] == {
            "arguments": [str(index)],
            "stdin": f"child-stdin-{index}",
            "resource": "sealed-resource",
            "privateHelper": str(runtime / "bin/notesctl-private"),
            "pasteboardHelper": None,
            "permissionsHelper": None,
            "hostIdentity": {
                "active": "1",
                "runtime": str(runtime),
                "cdhash": "a" * 40,
                "app": str(runtime.parent.parent.parent),
            },
        }


def test_link_archive_has_no_native_runtime_binding_and_rejects_host_modes(tmp_path):
    package = _minimal_package(tmp_path)
    _host, link = _fixture_manifests()
    archive = tmp_path / "link.pyz"
    _build_custom(package, archive, link)
    with zipfile.ZipFile(archive) as bundle:
        main = bundle.read("__main__.pyc")
        assert b"NOTESCTL_CAPABILITY_HOST_ACTIVE" not in main
        assert b"NOTESCTL_CAPABILITY_HOST_APP" not in main
        assert b"NOTESCTL_CAPABILITY_RUNTIME" not in main
        assert b"NOTESCTL_PRIVATE_PATH" not in main
        assert b"notesctl-private" not in main

    resolver, url_entry, rejected = _run_unlinked(
        archive,
        role="link-service",
        runtime=_runtime(tmp_path),
        commands=[["resolver", "--help"], ["url", "ANCHOR"], ["broker", "--help"]],
    )
    assert resolver.returncode == 0
    assert "usage:" in resolver.stdout
    assert url_entry.returncode == 0
    assert url_entry.stdout.strip() == "ANCHOR"
    assert rejected.returncode != 0
    assert "unknown sealed link-service archive mode" in rejected.stderr


def test_host_archive_rejects_link_service_modes(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    archive = tmp_path / "host.pyz"
    _build_custom(package, archive, host)
    (result,) = _run_unlinked(
        archive,
        role="host",
        runtime=_runtime(tmp_path),
        commands=[["resolver", "--help"]],
    )
    assert result.returncode != 0
    assert "unknown sealed host archive mode" in result.stderr


def test_archive_refuses_a_still_linked_file(tmp_path):
    package = _minimal_package(tmp_path)
    _host, link = _fixture_manifests()
    archive = tmp_path / "runtime.pyz"
    _build_custom(package, archive, link)
    archive_fd = os.open(archive, os.O_RDONLY | os.O_CLOEXEC)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", f"/dev/fd/{archive_fd}", "resolver", "--help"],
            text=True,
            capture_output=True,
            env=_runtime_environment("link-service", tmp_path, archive_fd),
            pass_fds=(archive_fd,),
            check=False,
        )
    finally:
        os.close(archive_fd)

    assert result.returncode != 0
    assert "archive file is invalid" in result.stderr


def test_builder_rejects_undeclared_new_module_and_resource(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    (package / "surprise.py").write_text("VALUE = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="undeclared Python modules: notesctl.surprise"):
        _build_custom(package, tmp_path / "module.pyz", host)

    (package / "surprise.py").unlink()
    (package / "surprise.dat").write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="undeclared resources: surprise.dat"):
        _build_custom(package, tmp_path / "resource.pyz", host)


def test_builder_ignores_finder_and_appledouble_metadata(tmp_path):
    # Browsing the unpacked folder in Finder, or extracting it onto exFAT, FAT,
    # or SMB, adds these files. They must not block or enter either archive.
    package = tmp_path / "unpacked/notesctl"
    shutil.copytree(
        ROOT / "notesctl", package, ignore=shutil.ignore_patterns("__pycache__")
    )
    metadata = (
        package / ".DS_Store",
        package / "template_editor_assets/.DS_Store",
        package / "._cli.py",
        package / "._template_editor_assets",
        package / "template_editor_assets/._app.js",
        package / "mcp/._catalog.py",
    )
    for path in metadata:
        path.write_bytes(b"\x00\x05\x16\x07Finder metadata")

    for role in ("host", "link-service"):
        clean = tmp_path / f"{role}-clean.pyz"
        with_metadata = tmp_path / f"{role}-with-metadata.pyz"
        builder.build_archive(ROOT / "notesctl", clean, role=role)
        builder.build_archive(package, with_metadata, role=role)

        assert with_metadata.read_bytes() == clean.read_bytes()
        with zipfile.ZipFile(with_metadata) as archive:
            names = set(archive.namelist())
        assert names == _archive_names(builder.MANIFESTS[role])
        assert not any(
            name.rsplit("/", 1)[-1] == ".DS_Store"
            or name.rsplit("/", 1)[-1].startswith("._")
            for name in names
        )


def test_builder_rejects_missing_transitive_and_forbidden_imports(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    cli = package / "cli.py"
    original = cli.read_text(encoding="utf-8")
    cli.write_text("from .resolver_server import main as resolver_main\n" + original, encoding="utf-8")

    not_forbidden = replace(host, forbidden_modules=frozenset())
    with pytest.raises(ValueError, match="missing transitive import.*notesctl.cli.*notesctl.resolver_server"):
        _build_custom(package, tmp_path / "missing.pyz", not_forbidden)
    with pytest.raises(ValueError, match="forbidden notesctl.resolver_server"):
        _build_custom(package, tmp_path / "forbidden.pyz", host)


def test_builder_rejects_selected_forbidden_module(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    invalid = replace(host, modules=host.modules | {"notesctl.resolver_server"})
    with pytest.raises(ValueError, match="selects forbidden modules: notesctl.resolver_server"):
        _build_custom(package, tmp_path / "invalid.pyz", invalid)


def test_builder_rejects_source_symlinks_and_symlinked_package_root(tmp_path):
    package = _minimal_package(tmp_path)
    host, _link = _fixture_manifests()
    (package / "fixture_assets/alias").symlink_to(package / "fixture_assets/index.html")
    with pytest.raises(ValueError, match="cannot contain a symlink"):
        _build_custom(package, tmp_path / "linked-source.pyz", host)

    alias = tmp_path / "notesctl"
    alias.symlink_to(package, target_is_directory=True)
    with pytest.raises(ValueError, match="must not be a symlink"):
        _build_custom(alias, tmp_path / "linked-root.pyz", host)


def test_archive_rejects_a_different_python_runtime(tmp_path):
    candidates = [
        Path("/opt/homebrew/bin/python3.13"),
        Path("/opt/homebrew/bin/python3.14"),
        Path("/usr/bin/python3"),
    ]
    current_tag = sys.implementation.cache_tag
    wrong_python = None
    for candidate in candidates:
        if not candidate.is_file():
            continue
        probe = subprocess.run(
            [str(candidate), "-c", "import sys; print(sys.implementation.cache_tag)"],
            text=True,
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip() != current_tag:
            wrong_python = candidate
            break
    if wrong_python is None:
        pytest.skip("no second CPython bytecode runtime is installed")

    package = _minimal_package(tmp_path)
    _host, link = _fixture_manifests()
    archive = tmp_path / "runtime.pyz"
    _build_custom(package, archive, link)
    (result,) = _run_unlinked(
        archive,
        role="link-service",
        runtime=tmp_path,
        commands=[["resolver", "--help"]],
        python=wrong_python,
    )
    assert result.returncode != 0
    assert any(
        message in result.stderr
        for message in (
            "runtime does not match",
            "bad magic number",
            "can't find '__main__' module",
        )
    )


def test_real_role_manifests_are_exact_sourceless_and_forbidden_free(tmp_path):
    host_archive = tmp_path / "host.pyz"
    link_archive = tmp_path / "link.pyz"
    _build_role("host", host_archive)
    _build_role("link-service", link_archive)

    for role, path in (("host", host_archive), ("link-service", link_archive)):
        manifest = builder.MANIFESTS[role]
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            assert names == _archive_names(manifest)
            assert not any(name.endswith(".py") for name in names)
            assert not any("__pycache__" in name for name in names)
            forbidden = {
                str(builder._module_path(module)) + "c"
                for module in manifest.forbidden_modules
            }
            assert names.isdisjoint(forbidden)

    assert host_archive.read_bytes() != link_archive.read_bytes()


def test_real_host_and_link_archives_smoke_only_their_role(tmp_path):
    host_archive = tmp_path / "host.pyz"
    link_archive = tmp_path / "link.pyz"
    _build_role("host", host_archive)
    _build_role("link-service", link_archive)
    runtime = _runtime(tmp_path)

    cli_help, broker_help, host_rejects_link = _run_unlinked(
        host_archive,
        role="host",
        runtime=runtime,
        commands=[["cli", "help", "--json"], ["broker", "--help"], ["resolver", "--help"]],
    )
    assert cli_help.returncode == 0, cli_help.stderr
    assert json.loads(cli_help.stdout)["status"] == "ok"
    assert broker_help.returncode == 0, broker_help.stderr
    assert "Capability Host" in broker_help.stdout
    assert host_rejects_link.returncode != 0
    assert "unknown sealed host archive mode" in host_rejects_link.stderr

    resolver_help, url_entry, link_rejects_host = _run_unlinked(
        link_archive,
        role="link-service",
        runtime=runtime,
        commands=[["resolver", "--help"], ["url"], ["broker", "--help"]],
    )
    assert resolver_help.returncode == 0, resolver_help.stderr
    assert "usage:" in resolver_help.stdout
    assert url_entry.returncode != 0
    assert "requires one paragraph anchor" in url_entry.stderr
    assert link_rejects_host.returncode != 0
    assert "unknown sealed link-service archive mode" in link_rejects_host.stderr

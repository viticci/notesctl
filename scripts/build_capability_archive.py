#!/usr/bin/env python3
"""Build one role-confined sourceless Python archive for NotesCTL's apps."""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
import importlib._bootstrap_external
import importlib.util
from pathlib import Path, PurePosixPath
import sys
import zipfile


@dataclass(frozen=True)
class EntryPoint:
    """One command exposed by an archive's generated ``__main__``."""

    mode: str
    module: str
    callable_name: str = "main"
    run_as_module: bool = False


@dataclass(frozen=True)
class ArchiveManifest:
    """Complete package inventory and selected files for one archive role."""

    role: str
    entries: tuple[EntryPoint, ...]
    modules: frozenset[str]
    resources: frozenset[str]
    declared_modules: frozenset[str]
    declared_resources: frozenset[str]
    forbidden_modules: frozenset[str]
    allowed_lazy_externals: frozenset[tuple[str, str]] = frozenset()


# This is deliberately exhaustive. Adding a Python module or package resource
# requires an explicit classification before either signed app can be rebuilt.
PACKAGE_MODULES = frozenset(
    {
        "notesctl",
        "notesctl.__main__",
        "notesctl.attachment_policy",
        "notesctl.bridge",
        "notesctl.capability_consumer",
        "notesctl.capability_host",
        "notesctl.capability_plan",
        "notesctl.cli",
        "notesctl.colors",
        "notesctl.compose",
        "notesctl.doctor",
        "notesctl.drawing_svg",
        "notesctl.editing",
        "notesctl.host_capabilities",
        "notesctl.html_export",
        "notesctl.html_sidecar",
        "notesctl.input_io",
        "notesctl.installed_runtime",
        "notesctl.launch_agents",
        "notesctl.link_service_runtime",
        "notesctl.link_setup",
        "notesctl.markdown_html",
        "notesctl.notes_proto",
        "notesctl.output",
        "notesctl.output_capabilities",
        "notesctl.output_capability_plan",
        "notesctl.paper",
        "notesctl.paragraph_link_core",
        "notesctl.paragraph_link_native",
        "notesctl.paragraph_links",
        "notesctl.pasteboard_client",
        "notesctl.pencilkit",
        "notesctl.permissions",
        "notesctl.preferences",
        "notesctl.private",
        "notesctl.protocol_contract",
        "notesctl.protobuf_text",
        "notesctl.read_broker",
        "notesctl.resilient_links",
        "notesctl.resolver_server",
        "notesctl.runtime",
        "notesctl.search_query",
        "notesctl.sealed_runtime",
        "notesctl.services",
        "notesctl.store",
        "notesctl.svg_import",
        "notesctl.table_decode",
        "notesctl.tailnet",
        "notesctl.template_editor",
        "notesctl.template_codec",
        "notesctl.template_render",
        "notesctl.template_schema",
        "notesctl.template_store",
        "notesctl.url_handler",
        "notesctl.url_policy",
        "notesctl.word_count",
        "notesctl.workspace",
        "notesctl.mcp",
        "notesctl.mcp.apps_metadata",
        "notesctl.mcp.attachments",
        "notesctl.mcp.catalog",
        "notesctl.mcp.cli",
        "notesctl.mcp.clients",
        "notesctl.mcp.completions",
        "notesctl.mcp.config_writers",
        "notesctl.mcp.doctor",
        "notesctl.mcp.executor",
        "notesctl.mcp.http_transport",
        "notesctl.mcp.installers",
        "notesctl.mcp.jsonrpc",
        "notesctl.mcp.launcher",
        "notesctl.mcp.plugin",
        "notesctl.mcp.prompts",
        "notesctl.mcp.protocol",
        "notesctl.mcp.resources",
        "notesctl.mcp.results",
        "notesctl.mcp.schema",
        "notesctl.mcp.server",
        "notesctl.mcp.skills",
        "notesctl.mcp.tailscale",
        "notesctl.mcp.tasks",
        "notesctl.mcp.transport_stdio",
        "notesctl.mcp.ui_actions",
        "notesctl.mcp.uploads",
    }
)
PACKAGE_RESOURCES = frozenset(
    {
        "template_editor_assets/app.js",
        "template_editor_assets/index.html",
        "template_editor_assets/style.css",
        "mcp_assets/THIRD_PARTY_LICENSES.txt",
        "mcp_assets/icon-64.png",
        "mcp_assets/notesctl-widget.html",
        "mcp_assets/notesctl-workspace.html",
        "mcp_assets/skills/notes/SKILL.md",
    }
)


HOST_MODULES = frozenset(
    {
        "notesctl",
        "notesctl.__main__",
        "notesctl.attachment_policy",
        "notesctl.bridge",
        "notesctl.capability_consumer",
        "notesctl.capability_host",
        "notesctl.cli",
        "notesctl.colors",
        "notesctl.compose",
        "notesctl.drawing_svg",
        "notesctl.editing",
        "notesctl.host_capabilities",
        "notesctl.html_export",
        "notesctl.html_sidecar",
        "notesctl.input_io",
        "notesctl.launch_agents",
        "notesctl.markdown_html",
        "notesctl.notes_proto",
        "notesctl.output",
        "notesctl.output_capabilities",
        "notesctl.output_capability_plan",
        "notesctl.paper",
        "notesctl.paragraph_link_core",
        "notesctl.paragraph_link_native",
        "notesctl.pencilkit",
        "notesctl.private",
        "notesctl.protocol_contract",
        "notesctl.protobuf_text",
        "notesctl.read_broker",
        "notesctl.runtime",
        "notesctl.search_query",
        "notesctl.sealed_runtime",
        "notesctl.store",
        "notesctl.svg_import",
        "notesctl.table_decode",
        "notesctl.template_codec",
        "notesctl.template_render",
        "notesctl.template_schema",
        "notesctl.url_policy",
        "notesctl.word_count",
        "notesctl.workspace",
    }
)
HOST_FORBIDDEN_MODULES = frozenset(
    {
        "notesctl.capability_plan",
        "notesctl.doctor",
        "notesctl.installed_runtime",
        "notesctl.link_service_runtime",
        "notesctl.link_setup",
        "notesctl.paragraph_links",
        "notesctl.pasteboard_client",
        "notesctl.permissions",
        "notesctl.preferences",
        "notesctl.resilient_links",
        "notesctl.resolver_server",
        "notesctl.services",
        "notesctl.tailnet",
        "notesctl.template_editor",
        "notesctl.template_store",
        "notesctl.url_handler",
        "notesctl.mcp",
        "notesctl.mcp.cli",
        "notesctl.mcp.completions",
        "notesctl.mcp.catalog",
        "notesctl.mcp.executor",
        "notesctl.mcp.jsonrpc",
        "notesctl.mcp.prompts",
        "notesctl.mcp.protocol",
        "notesctl.mcp.resources",
        "notesctl.mcp.results",
        "notesctl.mcp.schema",
        "notesctl.mcp.server",
        "notesctl.mcp.transport_stdio",
        "notesctl.mcp.apps_metadata",
        "notesctl.mcp.attachments",
        "notesctl.mcp.ui_actions",
        "notesctl.mcp.clients",
        "notesctl.mcp.installers",
        "notesctl.mcp.config_writers",
        "notesctl.mcp.doctor",
        "notesctl.mcp.launcher",
        "notesctl.mcp.http_transport",
        "notesctl.mcp.plugin",
        "notesctl.mcp.skills",
        "notesctl.mcp.tailscale",
        "notesctl.mcp.tasks",
        "notesctl.mcp.uploads",
    }
)


LINK_SERVICE_MODULES = frozenset(
    {
        "notesctl",
        "notesctl.link_service_runtime",
        "notesctl.paragraph_link_core",
        "notesctl.paragraph_links",
        "notesctl.protocol_contract",
        "notesctl.resolver_server",
    }
)
LINK_SERVICE_FORBIDDEN_MODULES = frozenset(
    {
        "notesctl.bridge",
        "notesctl.capability_consumer",
        "notesctl.capability_host",
        "notesctl.capability_plan",
        "notesctl.cli",
        "notesctl.compose",
        "notesctl.doctor",
        "notesctl.editing",
        "notesctl.host_capabilities",
        "notesctl.html_sidecar",
        "notesctl.output_capabilities",
        "notesctl.output_capability_plan",
        "notesctl.paper",
        "notesctl.paragraph_link_native",
        "notesctl.pasteboard_client",
        "notesctl.pencilkit",
        "notesctl.permissions",
        "notesctl.private",
        "notesctl.read_broker",
        "notesctl.runtime",
        "notesctl.sealed_runtime",
        "notesctl.store",
        "notesctl.svg_import",
        "notesctl.table_decode",
        "notesctl.template_render",
        "notesctl.word_count",
        "notesctl.workspace",
        "notesctl.mcp",
        "notesctl.mcp.cli",
        "notesctl.mcp.completions",
        "notesctl.mcp.catalog",
        "notesctl.mcp.executor",
        "notesctl.mcp.jsonrpc",
        "notesctl.mcp.prompts",
        "notesctl.mcp.protocol",
        "notesctl.mcp.resources",
        "notesctl.mcp.results",
        "notesctl.mcp.schema",
        "notesctl.mcp.server",
        "notesctl.mcp.transport_stdio",
        "notesctl.mcp.apps_metadata",
        "notesctl.mcp.attachments",
        "notesctl.mcp.ui_actions",
        "notesctl.mcp.clients",
        "notesctl.mcp.installers",
        "notesctl.mcp.config_writers",
        "notesctl.mcp.doctor",
        "notesctl.mcp.launcher",
        "notesctl.mcp.http_transport",
        "notesctl.mcp.plugin",
        "notesctl.mcp.skills",
        "notesctl.mcp.tailscale",
        "notesctl.mcp.tasks",
        "notesctl.mcp.uploads",
    }
)


MANIFESTS = {
    "host": ArchiveManifest(
        role="host",
        entries=(
            EntryPoint("broker", "notesctl.read_broker"),
            EntryPoint("cli", "notesctl.__main__", run_as_module=True),
        ),
        modules=HOST_MODULES,
        resources=frozenset(),
        declared_modules=PACKAGE_MODULES,
        declared_resources=PACKAGE_RESOURCES,
        forbidden_modules=HOST_FORBIDDEN_MODULES,
        allowed_lazy_externals=frozenset(
            {
                ("notesctl.cli", "notesctl.capability_plan"),
                ("notesctl.cli", "notesctl.doctor"),
                ("notesctl.cli", "notesctl.link_setup"),
                ("notesctl.cli", "notesctl.paragraph_links"),
                ("notesctl.cli", "notesctl.permissions"),
                ("notesctl.cli", "notesctl.preferences"),
                ("notesctl.cli", "notesctl.resilient_links"),
                ("notesctl.cli", "notesctl.services"),
                ("notesctl.cli", "notesctl.template_editor"),
                ("notesctl.cli", "notesctl.template_store"),
                ("notesctl.cli", "notesctl.url_handler"),
                ("notesctl.cli", "notesctl.mcp.cli"),
                ("notesctl.cli", "notesctl.mcp.installers"),
            }
        ),
    ),
    "link-service": ArchiveManifest(
        role="link-service",
        entries=(
            EntryPoint("resolver", "notesctl.resolver_server"),
            EntryPoint("url", "notesctl.link_service_runtime"),
        ),
        modules=LINK_SERVICE_MODULES,
        resources=frozenset(),
        declared_modules=PACKAGE_MODULES,
        declared_resources=PACKAGE_RESOURCES,
        forbidden_modules=LINK_SERVICE_FORBIDDEN_MODULES,
    ),
}


_ARCHIVE_MAIN = r'''from __future__ import annotations

import importlib.util
import os
import re
__OPTIONAL_IMPORTS__
import stat
import sys
import threading
import zipimport


ARCHIVE_ROLE = __ARCHIVE_ROLE__
ARCHIVE_FD_ENV = "NOTESCTL_CAPABILITY_ARCHIVE_FD"
HOST_CDHASH_ENV = "NOTESCTL_CAPABILITY_HOST_CDHASH"
BUILD_PYTHON_VERSION = __BUILD_PYTHON_VERSION__
BUILD_CACHE_TAG = __BUILD_CACHE_TAG__
BUILD_MAGIC_NUMBER = __BUILD_MAGIC_NUMBER__


def _sealed_runtime() -> int:
    if (
        tuple(sys.version_info[:3]) != BUILD_PYTHON_VERSION
        or sys.implementation.cache_tag != BUILD_CACHE_TAG
        or importlib.util.MAGIC_NUMBER != BUILD_MAGIC_NUMBER
    ):
        raise SystemExit("sealed capability archive Python runtime does not match")
    try:
        archive_fd = int(os.environ[ARCHIVE_FD_ENV])
    except (KeyError, TypeError, ValueError):
        raise SystemExit("sealed capability archive descriptor is missing") from None
    archive_path = f"/dev/fd/{archive_fd}"
    try:
        metadata = os.fstat(archive_fd)
    except OSError:
        raise SystemExit("sealed capability archive descriptor is unavailable") from None
    if archive_fd < 3:
        raise SystemExit("sealed capability archive descriptor is invalid")
    if sys.argv[0] != archive_path:
        raise SystemExit("sealed capability archive launch path is invalid")
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 0:
        raise SystemExit("sealed capability archive file is invalid")

    expected_cdhash = os.environ.get(HOST_CDHASH_ENV, "")
    if re.fullmatch(r"[0-9a-f]{40}", expected_cdhash) is None:
        raise SystemExit("sealed capability host identity is invalid")
__RUNTIME_SETUP__
    return archive_fd


def _serialize_archive_reads() -> None:
    # This archive is read through /dev/fd/N, and every open of that path
    # shares one file offset. zipimport seeks and then reads for each module,
    # so threads importing different modules at once could read each other's
    # bytes. One lock keeps each seek and read together.
    lock = threading.RLock()
    read_data = zipimport._get_data
    read_directory = zipimport._read_directory

    def serialized_data(archive, toc_entry):
        with lock:
            return read_data(archive, toc_entry)

    def serialized_directory(archive):
        with lock:
            return read_directory(archive)

    zipimport._get_data = serialized_data
    zipimport._read_directory = serialized_directory


def main() -> int:
    _serialize_archive_reads()
    _sealed_runtime()
    if len(sys.argv) < 2:
        raise SystemExit(f"sealed {ARCHIVE_ROLE} archive requires a mode")
    mode, arguments = sys.argv[1], sys.argv[2:]
__ENTRY_DISPATCH__
    raise SystemExit(f"unknown sealed {ARCHIVE_ROLE} archive mode")


if __name__ == "__main__":
    raise SystemExit(main())
'''


_HOST_RUNTIME_SETUP = r'''
    if os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") != "1":
        raise SystemExit("sealed capability host environment is incomplete")
    supplied_runtime = os.environ.get("NOTESCTL_CAPABILITY_RUNTIME", "")
    supplied_app = os.environ.get("NOTESCTL_CAPABILITY_HOST_APP", "")
    if not os.path.isabs(supplied_runtime) or not os.path.isabs(supplied_app):
        raise SystemExit("sealed capability host environment is incomplete")
    runtime = os.path.realpath(supplied_runtime)
    if runtime != supplied_runtime:
        raise SystemExit("sealed native capability runtime path is invalid")
    if not os.path.isdir(runtime):
        raise SystemExit("sealed native capability runtime is unavailable")
    resources = os.path.dirname(runtime)
    contents = os.path.dirname(resources)
    app = os.path.dirname(contents)
    if (
        os.path.basename(runtime) != "CapabilityRuntime"
        or os.path.basename(resources) != "Resources"
        or os.path.basename(contents) != "Contents"
        or not app.endswith(".app")
        or supplied_app != app
        or os.path.realpath(supplied_app) != supplied_app
        or not os.path.isdir(supplied_app)
    ):
        raise SystemExit("sealed capability host app path is inconsistent")
    helpers = os.path.join(runtime, "bin")
    if not os.path.isdir(helpers):
        raise SystemExit("sealed native capability runtime is incomplete")
    os.environ.update(
        {
            "NOTESCTL_CAPABILITY_HOST_ACTIVE": "1",
            "NOTESCTL_CAPABILITY_RUNTIME": runtime,
            "NOTESCTL_CAPABILITY_HOST_CDHASH": expected_cdhash,
            "NOTESCTL_CAPABILITY_HOST_APP": app,
            "NOTESCTL_BIN_DIR": helpers,
            "NOTESCTL_BRIDGE_PATH": os.path.join(helpers, "notesctl-bridge"),
            "NOTESCTL_PRIVATE_PATH": os.path.join(helpers, "notesctl-private"),
            "NOTESCTL_TRANSCRIBE_PATH": os.path.join(helpers, "notesctl-transcribe"),
            "NOTESCTL_PENCILKIT_PATH": os.path.join(helpers, "notesctl-pencilkit"),
            "NOTESCTL_PAPER_PATH": os.path.join(helpers, "notesctl-paper"),
            "NOTESCTL_PAPERKIT_DECODE_PATH": os.path.join(
                helpers, "notesctl-paperkit-decode"
            ),
            "NOTESCTL_PAPERKIT_CREATE_PATH": os.path.join(
                helpers, "notesctl-paperkit-create"
            ),
        }
    )'''


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=tuple(MANIFESTS), required=True)
    parser.add_argument("--package-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def _pyc_bytes(source: bytes, logical_name: str) -> bytes:
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Python source is not UTF-8: {logical_name}") from exc
    code = compile(text, logical_name, "exec", dont_inherit=True, optimize=0)
    return bytes(
        importlib._bootstrap_external._code_to_hash_pyc(  # type: ignore[attr-defined]
            code,
            importlib.util.source_hash(source),
            checked=False,
        )
    )


def _dispatch_source(manifest: ArchiveManifest) -> str:
    lines: list[str] = []
    for entry in manifest.entries:
        lines.append(f"    if mode == {entry.mode!r}:")
        if entry.run_as_module:
            lines.extend(
                [
                    '        sys.argv = ["notesctl", *arguments]',
                    f"        runpy.run_module({entry.module.rsplit('.', 1)[0]!r}, run_name='__main__')",
                    "        return 0",
                ]
            )
        else:
            lines.extend(
                [
                    f"        from {entry.module} import {entry.callable_name} as entry",
                    "        return entry(arguments)",
                ]
            )
    return "\n".join(lines)


def _archive_main_source(manifest: ArchiveManifest) -> bytes:
    source = _ARCHIVE_MAIN
    source = source.replace("__ARCHIVE_ROLE__", repr(manifest.role))
    source = source.replace(
        "__BUILD_PYTHON_VERSION__", repr(tuple(sys.version_info[:3]))
    )
    source = source.replace("__BUILD_CACHE_TAG__", repr(sys.implementation.cache_tag))
    source = source.replace("__BUILD_MAGIC_NUMBER__", repr(importlib.util.MAGIC_NUMBER))
    source = source.replace(
        "__OPTIONAL_IMPORTS__",
        "import runpy" if any(entry.run_as_module for entry in manifest.entries) else "",
    )
    source = source.replace(
        "__RUNTIME_SETUP__",
        _HOST_RUNTIME_SETUP if manifest.role == "host" else "",
    )
    source = source.replace("__ENTRY_DISPATCH__", _dispatch_source(manifest))
    return source.encode("utf-8")


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    return info


def _module_path(module: str) -> PurePosixPath:
    parts = module.split(".")
    if len(parts) == 1:
        return PurePosixPath(parts[0]) / "__init__.py"
    return PurePosixPath(*parts).with_suffix(".py")


def _module_name(relative: PurePosixPath) -> str:
    if relative.name == "__init__.py":
        return ".".join(relative.parent.parts)
    return ".".join(relative.with_suffix("").parts)


def _is_finder_metadata(name: str) -> bool:
    # Finder writes .DS_Store, and copies on exFAT, FAT, or SMB volumes gain
    # AppleDouble "._" companions. Neither is package content.
    return name == ".DS_Store" or name.startswith("._")


def _package_inventory(package_dir: Path) -> tuple[set[str], set[str]]:
    modules: set[str] = set()
    resources: set[str] = set()
    for path in sorted(package_dir.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"package archive cannot contain a symlink: {path}")
        if (
            not path.is_file()
            or "__pycache__" in path.parts
            or path.suffix == ".pyc"
            or _is_finder_metadata(path.name)
        ):
            continue
        relative = PurePosixPath(path.relative_to(package_dir).as_posix())
        if path.suffix == ".py":
            modules.add(_module_name(PurePosixPath(package_dir.name) / relative))
        else:
            resources.add(str(relative))
    return modules, resources


class _ImportCollector(ast.NodeVisitor):
    def __init__(self, importer: str, package_modules: frozenset[str]):
        self.importer = importer
        self.package_modules = package_modules
        self.scope_depth = 0
        self.imports: list[tuple[str, bool]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scope_depth += 1
        self.generic_visit(node)
        self.scope_depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.scope_depth += 1
        self.generic_visit(node)
        self.scope_depth -= 1

    def _record(self, target: str) -> None:
        if target in self.package_modules:
            self.imports.append((target, self.scope_depth > 0))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "notesctl" or alias.name.startswith("notesctl."):
                self._record(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            package = self.importer if self.importer == "notesctl" else self.importer.rsplit(".", 1)[0]
            for _ in range(node.level - 1):
                package = package.rsplit(".", 1)[0]
            base = f"{package}.{node.module}" if node.module else package
        else:
            base = node.module or ""
        if not (base == "notesctl" or base.startswith("notesctl.")):
            return
        if base in self.package_modules:
            self._record(base)
        if node.module is None or base == "notesctl":
            for alias in node.names:
                self._record(f"{base}.{alias.name}")


def _validate_manifest(manifest: ArchiveManifest) -> None:
    if not manifest.role or not manifest.entries:
        raise ValueError("archive manifest requires a role and entry points")
    modes = [entry.mode for entry in manifest.entries]
    if len(modes) != len(set(modes)):
        raise ValueError(f"archive manifest {manifest.role} repeats an entry mode")
    if not manifest.modules <= manifest.declared_modules:
        raise ValueError(f"archive manifest {manifest.role} has undeclared selected modules")
    if not manifest.resources <= manifest.declared_resources:
        raise ValueError(f"archive manifest {manifest.role} has undeclared selected resources")
    overlap = manifest.modules & manifest.forbidden_modules
    if overlap:
        raise ValueError(
            f"archive manifest {manifest.role} selects forbidden modules: {', '.join(sorted(overlap))}"
        )
    for entry in manifest.entries:
        if entry.module not in manifest.modules:
            raise ValueError(
                f"archive manifest {manifest.role} entry {entry.mode} is not included: {entry.module}"
            )


def _validate_import_closure(package_dir: Path, manifest: ArchiveManifest) -> None:
    for importer in sorted(manifest.modules):
        relative = _module_path(importer)
        path = package_dir.parent / Path(str(relative))
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Python source is not UTF-8: {relative}") from exc
        try:
            tree = ast.parse(source, filename=str(relative))
        except SyntaxError as exc:
            raise ValueError(f"could not parse selected module {relative}: {exc}") from exc
        collector = _ImportCollector(importer, manifest.declared_modules)
        collector.visit(tree)
        for target, lazy in collector.imports:
            if target in manifest.modules:
                continue
            edge = (importer, target)
            if lazy and edge in manifest.allowed_lazy_externals:
                continue
            location = "function-local" if lazy else "module-scope"
            role_note = " forbidden" if target in manifest.forbidden_modules else ""
            raise ValueError(
                f"{manifest.role} archive has missing transitive import: "
                f"{importer} ->{role_note} {target} ({location})"
            )


def _validated_package_dir(package_dir: Path) -> Path:
    if package_dir.is_symlink():
        raise ValueError("--package-dir must not be a symlink")
    package_dir = package_dir.resolve(strict=True)
    if package_dir.name != "notesctl" or not (package_dir / "__init__.py").is_file():
        raise ValueError("--package-dir must be the NotesCTL Python package")
    return package_dir


def build_archive(
    package_dir: Path,
    output: Path,
    *,
    role: str | None = None,
    manifest: ArchiveManifest | None = None,
) -> None:
    if (role is None) == (manifest is None):
        raise ValueError("choose exactly one archive role or explicit manifest")
    if manifest is None:
        try:
            manifest = MANIFESTS[str(role)]
        except KeyError as exc:
            raise ValueError(f"unknown capability archive role: {role}") from exc
    _validate_manifest(manifest)
    package_dir = _validated_package_dir(package_dir)
    if output.exists() or output.is_symlink():
        raise ValueError("archive output already exists")

    actual_modules, actual_resources = _package_inventory(package_dir)
    undeclared_modules = actual_modules - manifest.declared_modules
    undeclared_resources = actual_resources - manifest.declared_resources
    missing_modules = manifest.declared_modules - actual_modules
    missing_resources = manifest.declared_resources - actual_resources
    if undeclared_modules:
        raise ValueError(
            f"package contains undeclared Python modules: {', '.join(sorted(undeclared_modules))}"
        )
    if undeclared_resources:
        raise ValueError(
            f"package contains undeclared resources: {', '.join(sorted(undeclared_resources))}"
        )
    if missing_modules:
        raise ValueError(
            f"package is missing declared Python modules: {', '.join(sorted(missing_modules))}"
        )
    if missing_resources:
        raise ValueError(
            f"package is missing declared resources: {', '.join(sorted(missing_resources))}"
        )
    _validate_import_closure(package_dir, manifest)

    entries: list[tuple[str, bytes]] = [
        ("__main__.pyc", _pyc_bytes(_archive_main_source(manifest), "__main__.py"))
    ]
    for module in sorted(manifest.modules):
        source_relative = _module_path(module)
        source_path = package_dir.parent / Path(str(source_relative))
        archive_name = str(source_relative) + "c"
        entries.append(
            (archive_name, _pyc_bytes(source_path.read_bytes(), str(source_relative)))
        )
    for resource in sorted(manifest.resources):
        relative = PurePosixPath(resource)
        source_path = package_dir / Path(str(relative))
        entries.append((str(PurePosixPath(package_dir.name) / relative), source_path.read_bytes()))

    names = [name for name, _payload in entries]
    if len(names) != len(set(names)):
        raise ValueError("archive manifest produced duplicate entries")
    if any(name.endswith(".py") or "__pycache__" in PurePosixPath(name).parts for name in names):
        raise ValueError("archive manifest leaked Python source or cache paths")
    forbidden_paths = {
        str(_module_path(module)) + "c" for module in manifest.forbidden_modules
    }
    leaked_forbidden = sorted(set(names) & forbidden_paths)
    if leaked_forbidden:
        raise ValueError(
            f"{manifest.role} archive contains forbidden modules: {', '.join(leaked_forbidden)}"
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        output,
        mode="x",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for name, payload in entries:
            archive.writestr(_zip_info(name), payload)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if sys.implementation.name != "cpython" or sys.version_info < (3, 13):
        raise SystemExit("Capability archive builds require CPython 3.13 or newer")
    try:
        build_archive(args.package_dir, args.output, role=args.role)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"could not build {args.role} archive: {exc}") from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

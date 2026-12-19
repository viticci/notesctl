import ast
import json
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).parents[1]
HOST_FORBIDDEN = {
    "capability_plan",
    "doctor",
    "launch_agents",
    "link_service_runtime",
    "link_setup",
    "paragraph_links",
    "pasteboard_client",
    "permissions",
    "preferences",
    "resilient_links",
    "resolver_server",
    "services",
    "tailnet",
    "template_editor",
    "template_store",
    "url_handler",
}
LINK_FORBIDDEN = {
    "bridge",
    "capability_consumer",
    "capability_host",
    "compose",
    "editing",
    "host_capabilities",
    "input_io",
    "installed_runtime",
    "paragraph_link_native",
    "permissions",
    "private",
    "read_broker",
    "runtime",
    "store",
}


def _isolated_package_imports(statement: str) -> set[str]:
    script = (
        "import json,sys\n"
        f"{statement}\n"
        "print(json.dumps(sorted(name.removeprefix('notesctl.') "
        "for name in sys.modules if name.startswith('notesctl.'))))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return set(json.loads(result.stdout))


def _top_level_relative_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        if node.module:
            imports.add(node.module)
        else:
            imports.update(alias.name for alias in node.names)
    return imports


def test_paragraph_link_core_has_only_pure_standard_library_imports():
    path = ROOT / "notesctl/paragraph_link_core.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert node.module is not None
            imported_roots.add(node.module.split(".", 1)[0])
    assert imported_roots <= {
        "__future__",
        "datetime",
        "difflib",
        "json",
        "re",
        "unicodedata",
        "urllib",
        "uuid",
    }


def test_native_paragraph_import_closure_excludes_client_role_modules():
    loaded = _isolated_package_imports(
        "from notesctl import paragraph_link_native"
    )

    assert {"paragraph_link_core", "paragraph_link_native", "private", "store"} <= loaded
    assert (HOST_FORBIDDEN | {"input_io"}).isdisjoint(loaded)
    assert _top_level_relative_imports(
        ROOT / "notesctl/paragraph_link_native.py"
    ) == {"paragraph_link_core", "private", "store"}


def test_link_service_import_closure_excludes_privileged_role_modules():
    loaded = _isolated_package_imports(
        "from notesctl import link_service_runtime"
    )

    assert {"link_service_runtime", "paragraph_link_core", "paragraph_links"} <= loaded
    assert LINK_FORBIDDEN.isdisjoint(loaded)
    assert "private" not in _top_level_relative_imports(
        ROOT / "notesctl/paragraph_links.py"
    )


def test_build_parser_does_not_import_client_only_host_forbidden_modules():
    loaded = _isolated_package_imports(
        "from notesctl import cli; cli.build_parser()"
    )

    assert HOST_FORBIDDEN.isdisjoint(loaded)

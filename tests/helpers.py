"""Small builders that several test files share. Each call returns a fresh value."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

from notesctl import read_broker


def function_body(source: str, signature: str) -> str:
    """The text between a function's braces, for checks on native source."""
    start = source.index(signature)
    opening_brace = source.index("{", start)
    depth = 0
    for index in range(opening_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[opening_brace + 1 : index]
    raise AssertionError(f"unterminated function: {signature}")


def write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def attachment_marker(identifier: str, uti: str) -> dict:
    """A note block that holds only an attachment."""
    return {
        "style": "body",
        "text": "\ufffc",
        "runs": [
            {
                "text": "[attachment]",
                "attachmentMarker": True,
                "attachmentIdentifier": identifier,
                "attachmentUti": uti,
            }
        ],
    }


def png_attachment(source: Path) -> dict:
    return {
        "id": 11,
        "identifier": "IMAGE",
        "kind": "image",
        "uti": "public.png",
        "filename": "source.png",
        "paths": [str(source)],
    }


def photo_attachments(source: Path) -> list[dict]:
    """One photo, with the asset paths that a direct HTML export copies from."""
    return [
        {
            "id": 1,
            "identifier": "PHOTO",
            "kind": "image",
            "uti": "public.png",
            "filename": source.name,
            "assetPaths": [str(source)],
            "paths": [str(source)],
        }
    ]


def highlight_template(description: str) -> dict:
    return {
        "schemaVersion": 1,
        "extends": "standard-markdown",
        "description": description,
        "rules": {
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[info_box]",
                "after": "[/info_box]",
            }
        },
    }


def archived_runtime(tmp_path: Path, source: str, app_name: str) -> read_broker.HostedRuntime:
    """A sealed runtime whose archive is already unlinked and stays open by descriptor."""
    app = tmp_path / app_name
    runtime = app / "Contents/Resources/CapabilityRuntime"
    runtime.mkdir(parents=True)
    archive = tmp_path / "runtime.pyz"
    main = (
        "import sys\n"
        "if sys.argv[1] != 'cli': raise SystemExit(64)\n"
        "sys.argv = ['notesctl', *sys.argv[2:]]\n"
        + source
    )
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("__main__.py", main)
    descriptor = os.open(archive, os.O_RDONLY)
    archive.unlink()
    return read_broker.HostedRuntime(
        archive_fd=descriptor,
        expected_cdhash="0" * 40,
        runtime=runtime,
        app=app,
    )

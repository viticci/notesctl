from __future__ import annotations

import json
import re
from pathlib import Path

from notesctl.compose import parse_compose_input
from notesctl.editing import build_edit_payload
from notesctl.store import NotesStore


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")


def _documentation_markdown_files() -> list[Path]:
    return [
        ROOT / "README.md",
        ROOT / "SKILL.md",
        ROOT / "SECURITY.md",
        ROOT / "CONTRIBUTING.md",
        *sorted((ROOT / "docs").rglob("*.md")),
        *sorted(EXAMPLES.rglob("*.md")),
    ]


def test_compose_example_is_accepted_by_production_validator() -> None:
    payload = parse_compose_input(
        doc_json=(EXAMPLES / "compose.json").read_text(),
        blocks_json=None,
        stdin_text=None,
        flags={},
    )

    assert payload["action"] == "compose_note"
    assert payload["mode"] == "create"
    assert payload["title"] == "Weekly Review"
    assert payload["blocks"][2]["items"][0]["checked"] is True


def test_edit_example_is_safe_and_accepted_by_production_validator() -> None:
    payload = build_edit_payload(
        "11111111-1111-4111-8111-111111111111",
        document_json=(EXAMPLES / "edit.json").read_text(),
    )

    assert payload["action"] == "edit_note"
    assert payload["schemaVersion"] == 1
    assert payload["dryRun"] is True
    assert [operation["op"] for operation in payload["operations"]] == [
        "replace",
        "insert_after",
    ]


def test_smart_folder_example_decodes_to_documented_filters() -> None:
    query = json.loads((EXAMPLES / "smart-folder.json").read_text())
    store = NotesStore.__new__(NotesStore)
    store._folder_name_cache = {}

    decoded = store.decode_smart_query(query)

    assert decoded["match"] == "all"
    assert decoded["filters"] == [
        {"type": "pinned", "value": True},
        {"type": "attachmentSection", "value": 1, "name": "Photo&Video"},
    ]


def test_every_documented_json_fence_is_valid_json() -> None:
    failures: list[str] = []
    for path in _documentation_markdown_files():
        lines = path.read_text(encoding="utf-8").splitlines()
        opening_line: int | None = None
        payload: list[str] = []
        for line_number, line in enumerate(lines, start=1):
            marker = line.strip()
            if opening_line is None:
                if marker == "```json":
                    opening_line = line_number
                    payload = []
                continue
            if marker != "```":
                payload.append(line)
                continue
            try:
                json.loads("\n".join(payload))
            except json.JSONDecodeError as exc:
                failures.append(
                    f"{path.relative_to(ROOT)}:{opening_line}: {exc.msg} "
                    f"(JSON line {exc.lineno}, column {exc.colno})"
                )
            opening_line = None
            payload = []
        if opening_line is not None:
            failures.append(
                f"{path.relative_to(ROOT)}:{opening_line}: unclosed JSON fence"
            )

    assert failures == []


def test_local_markdown_links_resolve() -> None:
    markdown_files = _documentation_markdown_files()
    missing: list[str] = []
    heading_cache: dict[Path, set[str]] = {}

    def headings(markdown_path: Path) -> set[str]:
        if markdown_path not in heading_cache:
            anchors: set[str] = set()
            for heading_line in markdown_path.read_text().splitlines():
                match = HEADING_RE.match(heading_line)
                if match is None:
                    continue
                title = match.group(1).replace("`", "").strip().lower()
                title = re.sub(r"[^\w\- ]", "", title)
                anchors.add(re.sub(r"\s+", "-", title))
            heading_cache[markdown_path] = anchors
        return heading_cache[markdown_path]

    for path in markdown_files:
        in_fence = False
        for line_number, line in enumerate(path.read_text().splitlines(), start=1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for raw_target in MARKDOWN_LINK_RE.findall(line):
                target = raw_target.strip().split(maxsplit=1)[0].strip("<>")
                if "{{" in target:
                    continue
                if target.startswith(
                    ("http://", "https://", "mailto:", "notesctl://", "applenotes://")
                ):
                    continue
                relative_path, separator, anchor = target.partition("#")
                linked_path = (
                    path if not relative_path else (path.parent / relative_path).resolve()
                )
                if not linked_path.exists():
                    missing.append(f"{path.relative_to(ROOT)}:{line_number}: {target}")
                    continue
                if separator and anchor and linked_path.suffix == ".md":
                    if anchor not in headings(linked_path):
                        missing.append(
                            f"{path.relative_to(ROOT)}:{line_number}: missing anchor {target}"
                        )
        if in_fence:
            missing.append(f"{path.relative_to(ROOT)}: unclosed fenced code block")

    assert missing == []


def _fenced_notesctl_commands(text: str):
    inside = False
    pending: list[str] = []
    for raw in text.splitlines():
        if raw.lstrip().startswith("```"):
            inside = not inside
            pending = []
            continue
        if not inside:
            continue
        line = raw.strip()
        if line.endswith("\\"):
            pending.append(line[:-1])
            continue
        command = " ".join([*pending, line])
        pending = []
        if "notesctl " in command and not command.startswith("#"):
            yield command[command.index("notesctl ") :]


def test_documented_existing_note_writes_use_the_reviewed_form() -> None:
    """Every copied example must pass the CLI's plan-then-apply requirement."""
    import contextlib
    import io
    import shlex

    from notesctl.cli import build_parser

    parser = build_parser()
    unguarded = []
    checked = 0
    for path in _documentation_markdown_files():
        for command in _fenced_notesctl_commands(path.read_text(encoding="utf-8")):
            command = re.split(r"\s(?:\||&&|;|<|>|2>)\s", command)[0]
            try:
                tokens = shlex.split(command, comments=True)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
                    io.StringIO()
                ):
                    args = parser.parse_args(tokens[1:])
            except (ValueError, SystemExit):
                continue
            reviewed = args.command in {"append", "prepend", "move", "delete", "edit"}
            reviewed = reviewed or (
                args.command == "import-markdown"
                and (getattr(args, "append_ref", None) or getattr(args, "append_title", None))
            )
            reviewed = reviewed or (
                args.command == "compose" and getattr(args, "mode", None) not in {None, "create"}
            )
            if not reviewed:
                continue
            checked += 1
            document = ROOT / str(getattr(args, "file", None) or "missing")
            if document.is_file() and document.suffix == ".json":
                # A documented JSON document can carry its own review fields.
                fields = json.loads(document.read_text(encoding="utf-8"))
                if fields.get("dryRun") is True or fields.get("ifRevision"):
                    continue
            if not (
                getattr(args, "dry_run", False)
                or getattr(args, "if_revision", None)
                or getattr(args, "unguarded", False)
            ):
                unguarded.append(f"{path.relative_to(ROOT)}: {command}")
    assert checked > 20
    assert unguarded == []

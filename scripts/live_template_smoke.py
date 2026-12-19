#!/usr/bin/env python3
"""Destructive, self-cleaning live smoke test for Markdown templates.

The default mode is a dry run.  ``--execute`` is required before this script
will create anything in Apple Notes.  A live run creates exactly twenty notes
with a unique prefix, saves one unique template, exports and verifies each
note, and removes its notes/template/temp directory in a ``finally`` block.

All product operations go through the NotesCTL CLI.  ``compose`` and ``export``
are invoked without ``--private``; the flag is used only for the PaperKit write
and note cleanup.  Mutations are never blindly retried.  If a mutation returns
an ambiguous result, the harness inspects the read side so cleanup can still
target only objects owned by this run, then fails the run.

Examples:

    python3 scripts/live_template_smoke.py --dry-run
    python3 scripts/live_template_smoke.py --execute --account "iCloud" --folder "Notes" --json

Never run this in CI.  ``--execute`` touches the real Notes database and those
changes may briefly sync through iCloud before cleanup completes.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlsplit


EXPECTED_NOTE_COUNT = 20
BLUE_SHORTCODE = "[callout]**QA16 Blue advisory**[/callout]"
RICH_IMAGE_URL = "https://example.com/qa17-image.PNG?variant=smoke#preview"
RICH_IMAGE_CAPTION = "QA17 image caption"
# Live macOS 27 Notes behavior observed on 2026-07-10: a 72-character title
# was exposed by ZTITLE1 as its first 67 characters plus U+2026.  New harness
# titles stay below a more conservative 64-character ceiling.  The observed
# 68-character form remains accepted narrowly so interrupted older runs can be
# identified and cleaned safely.
NOTES_COMPUTED_TITLE_LENGTH = 68
SAFE_LIVE_TITLE_LENGTH = 64

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_HASHED_ASSET_RE = re.compile(r"-[0-9a-f]{8}(?:-\d+)?(?=\.[^.]+$)")
_MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "YAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
_TRIANGLE_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" width="180" height="140" viewBox="0 0 180 140">
  <path d="M 20 120 L 90 20 L 160 120 Z" fill="none" stroke="#3366ff" stroke-width="8"/>
</svg>
"""

_CASE_OWNERSHIP_MARKERS: dict[int, tuple[str, ...]] = {
    1: ("QA01 Before divider", "QA01 After divider"),
    2: ("QA02 Heading", "QA02 Body"),
    3: ("QA03 Subheading", "QA03 Body"),
    4: ("QA04 Bold bullet", "QA04 Plain bullet"),
    5: ("QA05 First", "QA05 Second"),
    6: ("QA06 First", "QA06 Second", "QA06 Third"),
    7: ("QA07 Done", "QA07 Open"),
    8: ("QA08 Bold quote",),
    9: ("const qa09 = true;",),
    10: ("QA10 Bold", "QA10 Italic", "QA10 Underline", "QA10 Strike", "QA10 BoldItalic"),
    11: ("QA11 Blue text", "QA11 Combined", "https://example.com/qa11"),
    12: ("QA12 Purple",),
    13: ("QA13 Pink",),
    14: ("QA14 Orange",),
    15: ("QA15 Mint",),
    16: ("QA16 Blue advisory",),
    17: (
        "QA17 inline",
        "https://example.com/qa17-inline",
        "https://example.com/qa17-rich",
        "https://example.com/qa17-raw",
        "https://example.com/qa17-hyperlink",
        RICH_IMAGE_URL,
        RICH_IMAGE_CAPTION,
    ),
    18: ("QA18 Attachments",),
    19: (),
    20: ("QA20 PaperKit triangle",),
}


class SmokeFailure(RuntimeError):
    """A failed precondition, command, or verification."""


@dataclass(frozen=True)
class RunIdentity:
    run_id: str
    prefix: str
    template_slug: str


@dataclass
class NoteCase:
    number: int
    name: str
    blocks: list[dict[str, Any]]
    expected_fragments: tuple[str, ...]
    expected_compose_warnings: tuple[str, ...] = ()
    expected_urls: tuple[str, ...] = ()
    forbidden_fragments: tuple[str, ...] = ()

    def title(self, prefix: str) -> str:
        return f"{prefix} {self.number:02d} {self.name}"


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    payload: Any
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def failure_text(self) -> str:
        if isinstance(self.payload, dict):
            message = self.payload.get("message") or self.payload.get("code")
            if message:
                return str(message)
        return self.stderr.strip() or self.stdout.strip() or f"exit {self.returncode}"


@dataclass
class CreatedNote:
    case: NoteCase
    title: str
    identifier: str
    numeric_id: int

    def as_json(self) -> dict[str, Any]:
        return {
            "number": self.case.number,
            "title": self.title,
            "uuid": self.identifier,
            "id": self.numeric_id,
        }


@dataclass
class CleanupState:
    delete_attempts: int = 0
    deleted_responses: int = 0
    notes_verified_absent: bool = False
    template_delete_attempted: bool = False
    template_verified_absent: bool = False
    temp_removed: bool = False
    unknown_prefix_hits: list[dict[str, str]] = field(default_factory=list)
    unverified_candidates: list[dict[str, str]] = field(default_factory=list)
    command_warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "deleteAttempts": self.delete_attempts,
            "deletedResponses": self.deleted_responses,
            "notesVerifiedAbsent": self.notes_verified_absent,
            "templateDeleteAttempted": self.template_delete_attempted,
            "templateVerifiedAbsent": self.template_verified_absent,
            "tempRemoved": self.temp_removed,
            "unknownPrefixHits": self.unknown_prefix_hits,
            "unverifiedCandidates": self.unverified_candidates,
            "commandWarnings": self.command_warnings,
            "errors": self.errors,
        }


def new_run_identity(*, stamp: str | None = None, token: str | None = None) -> RunIdentity:
    """Return a collision-resistant run prefix and valid template slug."""

    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    token = (token or uuid.uuid4().hex[:10]).lower()
    if not re.fullmatch(r"[0-9A-Za-z]+", stamp):
        raise ValueError("stamp must be alphanumeric")
    if not re.fullmatch(r"[0-9a-f]{6,32}", token):
        raise ValueError("token must contain 6-32 lowercase hex characters")
    run_id = f"{stamp}-{token}"
    return RunIdentity(
        run_id=run_id,
        prefix=f"NotesCTL QA {run_id}",
        template_slug=f"live-smoke-{stamp.lower()}-{token}",
    )


def displayed_title_matches_expected(displayed: str, expected: str) -> bool:
    """Match an exact title or Notes' one observed computed-title truncation.

    This intentionally does not accept arbitrary prefixes ending in an
    ellipsis.  Only the exact 68-character shape produced by Notes for a title
    longer than 68 characters is compatible.
    """

    if displayed == expected:
        return True
    return (
        len(expected) > NOTES_COMPUTED_TITLE_LENGTH
        and len(displayed) == NOTES_COMPUTED_TITLE_LENGTH
        and displayed.endswith("…")
        and displayed == expected[: NOTES_COMPUTED_TITLE_LENGTH - 1] + "…"
    )


def note_has_expected_title_structure(note: dict[str, Any], expected: str) -> bool:
    """Require the full requested title in decoded note content.

    ZTITLE1 may be shortened for display, but compose stores the full title as
    the first title paragraph in the mergeable body.  UUID plus this full
    structural title is the ownership/readiness proof.
    """

    displayed = str(note.get("title") or "")
    if not displayed_title_matches_expected(displayed, expected):
        return False

    blocks = [item for item in note.get("blocks") or [] if isinstance(item, dict)]
    for block in blocks:
        kind = str(block.get("type") or block.get("style") or "")
        if kind != "title":
            continue
        text = block.get("text")
        if text is None and isinstance(block.get("runs"), list):
            text = "".join(
                str(run.get("text") or "")
                for run in block["runs"]
                if isinstance(run, dict)
            )
        if str(text or "") == expected:
            return True

    body = str(note.get("body") or "")
    return body.split("\n", 1)[0] == expected


def smoke_template(identity: RunIdentity) -> dict[str, Any]:
    """The portable template saved by a live run."""

    return {
        "schemaVersion": 1,
        "name": identity.template_slug,
        "description": f"NotesCTL live template smoke {identity.run_id}",
        "extends": "standard-markdown",
        "options": {
            "richLinkImages": True,
            "richLinkImageCaption": "followingItalicParagraph",
        },
        # Formatters are applied inner-to-outer.  Highlight must be last so the
        # required Blue shortcode wraps Markdown emphasis rather than vice versa.
        "inlineOrder": [
            "superscript",
            "subscript",
            "strikethrough",
            "underline",
            "italic",
            "bold",
            "color",
            "link",
            "highlight",
        ],
        "rules": {
            "block.dashed": {
                "mode": "wrap",
                "before": "~ ",
                "after": "",
                "join": "line",
            },
            "inline.color": {
                "mode": "pattern",
                "value": "[color={{color}}]{{content}}[/color]",
            },
            "inline.highlight.blue": {
                "mode": "wrap",
                "before": "[callout]",
                "after": "[/callout]",
            },
        },
    }


def write_local_fixtures(temp_dir: Path) -> dict[str, Path]:
    """Create the two local-only fixtures needed by cases 18 and 20."""

    if not _PYPROJECT.is_file():
        raise SmokeFailure(f"fixture source is missing: {_PYPROJECT}")
    image = temp_dir / "qa18-image.png"
    image.write_bytes(_ONE_PIXEL_PNG)
    triangle = temp_dir / "qa20-triangle.svg"
    triangle.write_text(_TRIANGLE_SVG, encoding="utf-8")
    return {"image": image, "file": _PYPROJECT, "triangle": triangle}


def build_matrix(fixtures: dict[str, Path]) -> list[NoteCase]:
    """Build the canonical twenty-note live matrix."""

    cases = [
        NoteCase(
            1,
            "body-divider-body",
            [
                {"type": "body", "text": "QA01 Before divider"},
                {"type": "divider"},
                {"type": "body", "text": "QA01 After divider"},
            ],
            ("QA01 Before divider", "QA01 After divider"),
        ),
        NoteCase(
            2,
            "heading",
            [
                {"type": "heading", "text": "QA02 Heading"},
                {"type": "body", "text": "QA02 Body"},
            ],
            ("## QA02 Heading", "QA02 Body"),
        ),
        NoteCase(
            3,
            "subheading",
            [
                {"type": "subheading", "text": "QA03 Subheading"},
                {"type": "body", "text": "QA03 Body"},
            ],
            ("### QA03 Subheading", "QA03 Body"),
        ),
        NoteCase(
            4,
            "bulleted",
            [
                {
                    "type": "bulleted",
                    "items": [
                        {
                            "text": "QA04 Bold bullet",
                            "runs": [
                                {"text": "QA04 Bold", "bold": True},
                                {"text": " bullet"},
                            ],
                        },
                        "QA04 Plain bullet",
                    ],
                }
            ],
            ("- **QA04 Bold** bullet\n- QA04 Plain bullet",),
        ),
        NoteCase(
            5,
            "dashed-custom",
            [{"type": "dashed", "items": ["QA05 First", "QA05 Second"]}],
            ("~ QA05 First\n~ QA05 Second",),
        ),
        NoteCase(
            6,
            "numbered",
            [{"type": "numbered", "items": ["QA06 First", "QA06 Second", "QA06 Third"]}],
            ("1. QA06 First\n2. QA06 Second\n3. QA06 Third",),
        ),
        NoteCase(
            7,
            "checklist",
            [{"type": "checklist", "items": ["QA07 Done", "QA07 Open"], "checked": [True, False]}],
            ("- [x] QA07 Done\n- [ ] QA07 Open",),
        ),
        NoteCase(
            8,
            "quote",
            [
                {
                    "type": "quote",
                    "runs": [{"text": "QA08 Bold quote", "bold": True}],
                }
            ],
            ("> **QA08 Bold quote**",),
        ),
        NoteCase(
            9,
            "code",
            [{"type": "code", "text": "const qa09 = true;"}],
            ("```\nconst qa09 = true;\n```",),
        ),
        NoteCase(
            10,
            "inline-formats",
            [
                {
                    "type": "body",
                    "runs": [
                        {"text": "QA10 Bold", "bold": True},
                        {"text": " | "},
                        {"text": "QA10 Italic", "italic": True},
                        {"text": " | "},
                        {"text": "QA10 Underline", "underline": True},
                        {"text": " | "},
                        {"text": "QA10 Strike", "strikethrough": True},
                        {"text": " | "},
                        {"text": "QA10 BoldItalic", "bold": True, "italic": True},
                    ],
                }
            ],
            (
                "**QA10 Bold**",
                "*QA10 Italic*",
                "<u>QA10 Underline</u>",
                "~~QA10 Strike~~",
                "***QA10 BoldItalic***",
            ),
        ),
        NoteCase(
            11,
            "color-combined",
            [
                {
                    "type": "body",
                    "runs": [
                        {"text": "QA11 Blue text", "color": "#3366FF"},
                        {"text": " | "},
                        {
                            "text": "QA11 Combined",
                            "bold": True,
                            "italic": True,
                            "underline": True,
                            "strikethrough": True,
                            "link": "https://example.com/qa11",
                        },
                    ],
                }
            ],
            (
                "[color=#3366FF]QA11 Blue text[/color]",
                "[***<u>~~QA11 Combined~~</u>***](https://example.com/qa11)",
            ),
            expected_urls=("https://example.com/qa11",),
        ),
        NoteCase(
            12,
            "highlight-purple",
            [{"type": "body", "runs": [{"text": "QA12 Purple", "highlight": "Purple"}]}],
            ("==QA12 Purple==",),
        ),
        NoteCase(
            13,
            "highlight-pink",
            [{"type": "body", "runs": [{"text": "QA13 Pink", "highlight": "Pink"}]}],
            ("==QA13 Pink==",),
        ),
        NoteCase(
            14,
            "highlight-orange",
            [{"type": "body", "runs": [{"text": "QA14 Orange", "highlight": "Orange"}]}],
            ("==QA14 Orange==",),
        ),
        NoteCase(
            15,
            "highlight-mint",
            [{"type": "body", "runs": [{"text": "QA15 Mint", "highlight": "Mint"}]}],
            ("==QA15 Mint==",),
        ),
        NoteCase(
            16,
            "highlight-blue-bold",
            [
                {
                    "type": "body",
                    "runs": [
                        {
                            "text": "QA16 Blue advisory",
                            "highlight": "Blue",
                            "bold": True,
                        }
                    ],
                }
            ],
            (BLUE_SHORTCODE,),
        ),
        NoteCase(
            17,
            "links",
            [
                {
                    "type": "body",
                    "runs": [
                        {
                            "text": "QA17 inline",
                            "link": "https://example.com/qa17-inline",
                        }
                    ],
                },
                {"type": "link", "url": "https://example.com/qa17-rich", "linkMode": "rich"},
                {"type": "link", "url": "https://example.com/qa17-raw", "linkMode": "raw"},
                {
                    "type": "link",
                    "url": "https://example.com/qa17-hyperlink",
                    "linkMode": "hyperlink",
                    "text": "QA17 hyperlink",
                },
                {"type": "link", "url": RICH_IMAGE_URL, "linkMode": "rich"},
                {
                    "type": "body",
                    "runs": [{"text": RICH_IMAGE_CAPTION, "italic": True}],
                },
            ],
            (
                "[QA17 inline](https://example.com/qa17-inline)",
                "QA17 hyperlink",
                f"![{RICH_IMAGE_CAPTION}]({RICH_IMAGE_URL})",
            ),
            expected_urls=(
                "https://example.com/qa17-inline",
                "https://example.com/qa17-rich",
                "https://example.com/qa17-raw",
                "https://example.com/qa17-hyperlink",
                RICH_IMAGE_URL,
            ),
            forbidden_fragments=(f"*{RICH_IMAGE_CAPTION}*",),
        ),
        NoteCase(
            18,
            "attachments",
            [
                {"type": "body", "text": "QA18 Attachments"},
                {"type": "attachment", "file": str(fixtures["image"])},
                {
                    "type": "attachment",
                    "file": str(fixtures["file"]),
                    "filename": "pyproject.toml",
                },
            ],
            ("QA18 Attachments",),
        ),
        NoteCase(
            19,
            "table",
            [
                {
                    "type": "table",
                    "rows": [
                        ["Feature", "Status"],
                        ["Templates", "Pass"],
                        ["Assets", "Pass"],
                    ],
                }
            ],
            (
                "| Feature | Status |\n"
                "| --- | --- |\n"
                "| Templates | Pass |\n"
                "| Assets | Pass |",
            ),
        ),
        NoteCase(
            20,
            "paperkit",
            [{"type": "body", "text": "QA20 PaperKit triangle"}],
            ("QA20 PaperKit triangle",),
        ),
    ]
    if [case.number for case in cases] != list(range(1, EXPECTED_NOTE_COUNT + 1)):
        raise AssertionError("live matrix must contain cases 01 through 20 exactly once")
    return cases


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def markdown_hrefs(markdown: str) -> list[str]:
    return [match.group(1) for match in _MARKDOWN_LINK_RE.finditer(markdown)]


def local_markdown_assets(markdown: str, output_path: Path) -> list[Path]:
    """Resolve local Markdown link targets without accepting URL schemes."""

    paths: list[Path] = []
    for href in markdown_hrefs(markdown):
        split = urlsplit(href)
        if split.scheme or split.netloc:
            continue
        if split.query or split.fragment:
            raise SmokeFailure(f"asset link unexpectedly contains query/fragment: {href}")
        decoded = unquote(split.path)
        candidate = Path(decoded)
        if not candidate.is_absolute():
            candidate = output_path.parent / candidate
        paths.append(candidate.resolve())
    return paths


def verify_hashed_asset_name(path: Path) -> None:
    if not _HASHED_ASSET_RE.search(path.name):
        raise SmokeFailure(f"asset filename is missing its stable identity hash: {path.name}")


def verify_svg(path: Path) -> None:
    """Require a readable XML document whose root element is SVG."""

    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise SmokeFailure(f"generated drawing is not valid SVG XML: {path}: {exc}") from exc
    if root.tag.rsplit("}", 1)[-1].casefold() != "svg":
        raise SmokeFailure(f"generated drawing root is not <svg>: {path}")


def verify_markdown_case(case: NoteCase, title: str, markdown: str) -> None:
    """Verify the non-asset portion of one exported Markdown document."""

    title_line = f"# {title}"
    if markdown.splitlines().count(title_line) != 1:
        raise SmokeFailure(f"case {case.number:02d}: title was not exported exactly once")
    if "\ufffc" in markdown or "[attachment]" in markdown.casefold():
        raise SmokeFailure(f"case {case.number:02d}: unresolved attachment marker remains")
    for fragment in case.expected_fragments:
        if fragment not in markdown:
            raise SmokeFailure(f"case {case.number:02d}: missing Markdown fragment {fragment!r}")
    for url in case.expected_urls:
        if url not in markdown:
            raise SmokeFailure(f"case {case.number:02d}: missing URL {url}")
    for fragment in case.forbidden_fragments:
        if fragment in markdown:
            raise SmokeFailure(f"case {case.number:02d}: forbidden Markdown fragment {fragment!r}")
    if case.number == 1 and "QA01 Before divider\n\n---\n\nQA01 After divider" not in markdown:
        raise SmokeFailure("case 01: native divider or its paragraph breaks were not exported")
    if case.number == 16:
        if markdown.count("[callout]") != 1 or markdown.count("[/callout]") != 1:
            raise SmokeFailure("case 16: Blue shortcode wrappers were not emitted exactly once")
        wrong = "**[callout]QA16 Blue advisory[/callout]**"
        if wrong in markdown or BLUE_SHORTCODE not in markdown:
            raise SmokeFailure("case 16: Blue shortcode and bold precedence is wrong")


def verify_attachment_export(
    *,
    markdown: str,
    output_path: Path,
    assets_dir: Path,
    payload_assets: Iterable[str],
    sources: dict[str, Path],
) -> list[Path]:
    """Verify case 18 links, hashed names, payload inventory, and bytes."""

    linked = local_markdown_assets(markdown, output_path)
    if len(linked) != 2:
        raise SmokeFailure(f"case 18: expected two local Markdown assets, found {len(linked)}")
    root = assets_dir.resolve()
    for path in linked:
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise SmokeFailure(f"case 18: asset link escaped --assets-dir: {path}") from exc
        if not path.is_file():
            raise SmokeFailure(f"case 18: linked asset does not exist: {path}")
        verify_hashed_asset_name(path)
    reported = {Path(value).resolve() for value in payload_assets}
    if reported != set(linked):
        raise SmokeFailure("case 18: renderer asset inventory does not match Markdown links")

    expected_by_suffix = {
        ".png": sha256_file(sources["image"]),
        ".toml": sha256_file(sources["file"]),
    }
    actual_by_suffix = {path.suffix.casefold(): sha256_file(path) for path in linked}
    if actual_by_suffix != expected_by_suffix:
        raise SmokeFailure(
            f"case 18: copied asset hashes differ: expected {expected_by_suffix}, got {actual_by_suffix}"
        )
    if not re.search(r"!\[[^\]]*\]\([^)]*\.png\)", markdown):
        raise SmokeFailure("case 18: PNG was not emitted as an embedded Markdown image")
    return linked


def verify_paper_export(
    *,
    markdown: str,
    output_path: Path,
    assets_dir: Path,
    payload_assets: Iterable[str],
) -> Path:
    """Verify case 20's Markdown link and generated SVG XML."""

    linked = local_markdown_assets(markdown, output_path)
    svgs = [path for path in linked if path.suffix.casefold() == ".svg"]
    if len(svgs) != 1:
        raise SmokeFailure(f"case 20: expected one SVG link, found {len(svgs)}")
    path = svgs[0]
    try:
        path.relative_to(assets_dir.resolve())
    except ValueError as exc:
        raise SmokeFailure(f"case 20: SVG link escaped --assets-dir: {path}") from exc
    if not path.is_file():
        raise SmokeFailure(f"case 20: linked SVG does not exist: {path}")
    verify_hashed_asset_name(path)
    verify_svg(path)
    reported = {Path(value).resolve() for value in payload_assets}
    if reported != {path}:
        raise SmokeFailure("case 20: renderer asset inventory does not match the SVG link")
    return path


def exact_owned_notes(
    results: Iterable[dict[str, Any]],
    *,
    prefix: str,
    expected_titles: set[str],
    known_identifiers: dict[str, str] | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Partition search hits into run-owned titles and unsafe surprises.

    A UUID returned by compose is authoritative.  Without a known UUID, the
    title must be exact or match the single constrained Notes truncation shape;
    callers must still inspect the full decoded title before deleting a newly
    discovered identifier.
    """

    owned: dict[str, list[str]] = {}
    unexpected: list[str] = []
    title_by_identifier = {
        identifier.casefold(): title
        for title, identifier in (known_identifiers or {}).items()
        if identifier
    }
    for item in results:
        title = str(item.get("title") or "")
        if not title.startswith(prefix):
            continue
        identifier = str(item.get("identifier") or "")
        if not identifier:
            unexpected.append(title or "<untitled>")
            continue
        known_title = title_by_identifier.get(identifier.casefold())
        if known_title is not None:
            owned.setdefault(known_title, []).append(identifier)
            continue
        candidates = [
            expected
            for expected in expected_titles
            if displayed_title_matches_expected(title, expected)
        ]
        if len(candidates) != 1:
            unexpected.append(title or "<untitled>")
            continue
        owned.setdefault(candidates[0], []).append(identifier)
    return owned, unexpected


def verify_safe_title_budget(identity: RunIdentity, cases: Iterable[NoteCase]) -> None:
    oversized = [
        case.title(identity.prefix)
        for case in cases
        if len(case.title(identity.prefix)) > SAFE_LIVE_TITLE_LENGTH
    ]
    if oversized:
        raise SmokeFailure(
            f"live matrix title exceeds the {SAFE_LIVE_TITLE_LENGTH}-character safety limit: "
            f"{oversized[0]!r}"
        )


class NotesCTL:
    """Small JSON subprocess adapter for the public NotesCTL CLI."""

    def __init__(self, command: list[str], *, timeout: float, verbose: bool = False):
        if not command:
            raise ValueError("NotesCTL command cannot be empty")
        self.command = command
        self.timeout = timeout
        self.verbose = verbose

    def run(
        self,
        args: list[str],
        *,
        input_value: Any | None = None,
        allow_failure: bool = False,
    ) -> CommandResult:
        argv = [*self.command, "--json", *args]
        if self.verbose:
            print(f"$ {shlex.join(argv)}", file=sys.stderr, flush=True)
        input_text = None if input_value is None else json.dumps(input_value, ensure_ascii=False)
        try:
            proc = subprocess.run(
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if not allow_failure:
                raise SmokeFailure(
                    f"command timed out after {self.timeout:g}s; mutation was not retried: {shlex.join(argv)}"
                ) from exc
            # Mutating callers use allow_failure specifically so they can inspect
            # state after an ambiguous timeout.  Return a failed result and let
            # the caller perform that read-only inspection; never issue the
            # mutation again.
            return CommandResult(
                tuple(argv),
                124,
                None,
                "",
                f"timed out after {self.timeout:g}s; mutation was not retried",
            )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        payload: Any = None
        if stdout:
            try:
                payload = json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise SmokeFailure(
                    f"NotesCTL returned non-JSON output for {shlex.join(argv)}: {stdout[:300]}"
                ) from exc
        result = CommandResult(tuple(argv), proc.returncode, payload, stdout, stderr)
        if not allow_failure and not result.ok:
            raise SmokeFailure(f"{shlex.join(argv)} failed: {result.failure_text()}")
        if result.ok and payload is None:
            raise SmokeFailure(f"{shlex.join(argv)} succeeded without JSON output")
        return result


class LiveTemplateHarness:
    def __init__(
        self,
        *,
        cli: NotesCTL,
        identity: RunIdentity,
        temp_dir: Path,
        fixtures: dict[str, Path],
        cases: list[NoteCase],
        poll_timeout: float,
        poll_interval: float,
        verbose: bool,
        account_selector: str | None = None,
        folder_selector: str | None = None,
    ):
        self.cli = cli
        self.identity = identity
        self.temp_dir = temp_dir
        self.fixtures = fixtures
        self.cases = cases
        self.poll_timeout = poll_timeout
        self.poll_interval = poll_interval
        self.verbose = verbose
        self.account_selector = account_selector
        self.folder_selector = folder_selector
        self.template = smoke_template(identity)
        verify_safe_title_budget(identity, cases)
        self.expected_titles = {case.title(identity.prefix) for case in cases}
        self.created: list[CreatedNote] = []
        # A compose response only nominates a candidate.  It becomes deletable
        # after a full `show UUID` ownership/readiness verification.
        self.candidate_identifiers: dict[str, str] = {}
        self.verified_owned: dict[str, CreatedNote] = {}
        self.exports: list[dict[str, Any]] = []
        self.template_owned = False
        self.compose_attempted = False
        self.expected_account_id: int | None = None
        self.expected_folder_id: int | None = None
        self.started_at = datetime.now(timezone.utc)

    def log(self, message: str) -> None:
        if self.verbose:
            print(message, file=sys.stderr, flush=True)

    def _sleep(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(self.poll_interval, remaining))

    def _search_prefix(self, *, allow_failure: bool = False) -> CommandResult:
        return self.cli.run(
            ["search", self.identity.prefix, "--limit", "100"],
            allow_failure=allow_failure,
        )

    def _poll(
        self,
        description: str,
        probe: Callable[[], Any | None],
    ) -> Any:
        deadline = time.monotonic() + self.poll_timeout
        while True:
            # Probe functions represent transient state with None.  A
            # SmokeFailure is terminal (for example, an ownership collision)
            # and must never be swallowed into a generic timeout.
            value = probe()
            if value is not None:
                return value
            if time.monotonic() >= deadline:
                raise SmokeFailure(f"timed out waiting for {description}")
            self._sleep(deadline)

    def preflight(self) -> None:
        self.log("Preflight: private helper, destination, and collision checks")
        if not self.account_selector or not self.folder_selector:
            raise SmokeFailure(
                "live execution requires explicit account and folder selectors"
            )
        caps = self.cli.run(["capabilities"]).payload
        if not isinstance(caps, dict) or caps.get("available") is not True:
            reason = caps.get("reason") if isinstance(caps, dict) else caps
            raise SmokeFailure(f"private capabilities are unavailable: {reason}")

        accounts = self.cli.run(["accounts"]).payload
        account_matches = [
            item
            for item in accounts
            if isinstance(item, dict)
            and self.account_selector in {item.get("identifier"), item.get("name")}
        ] if isinstance(accounts, list) else []
        if len(account_matches) != 1:
            raise SmokeFailure(
                f"account selector must match exactly one account: {self.account_selector!r}"
            )
        account = account_matches[0]
        account_id = account.get("id")
        if isinstance(account_id, bool) or not isinstance(account_id, int) or account_id <= 0:
            raise SmokeFailure("target account did not expose a valid numeric ID")
        self.expected_account_id = account_id

        folders = self.cli.run(["folders"]).payload
        folder_matches = [
            item
            for item in folders
            if isinstance(item, dict)
            and self.folder_selector in {item.get("identifier"), item.get("name")}
            and item.get("accountId") == self.expected_account_id
        ] if isinstance(folders, list) else []
        if len(folder_matches) != 1:
            raise SmokeFailure(
                "folder selector must match exactly one folder in the selected account: "
                f"{self.folder_selector!r}"
            )
        folder = folder_matches[0]
        folder_id = folder.get("id")
        if isinstance(folder_id, bool) or not isinstance(folder_id, int) or folder_id <= 0:
            raise SmokeFailure("target folder did not expose a valid numeric ID")
        if folder.get("accountId") != self.expected_account_id:
            raise SmokeFailure("target folder does not belong to the expected account")
        self.expected_folder_id = folder_id

        existing = self._search_prefix().payload
        if not isinstance(existing, list):
            raise SmokeFailure("prefix collision check did not return a JSON array")
        if existing:
            raise SmokeFailure(f"unique run prefix already matches {len(existing)} note(s)")

        shown = self.cli.run(
            ["template", "show", self.identity.template_slug],
            allow_failure=True,
        )
        if shown.ok:
            raise SmokeFailure(f"unique template slug already exists: {self.identity.template_slug}")
        if not isinstance(shown.payload, dict) or shown.payload.get("code") != "template_not_found":
            raise SmokeFailure(
                f"could not prove the unique template slug is unused: {shown.failure_text()}"
            )

        validated = self.cli.run(
            ["template", "validate", "--file", "-"],
            input_value=self.template,
        ).payload
        if not isinstance(validated, dict) or validated.get("valid") is not True:
            raise SmokeFailure("template validation did not return valid=true")

    def save_template(self) -> None:
        self.log(f"Saving template {self.identity.template_slug}")
        result = self.cli.run(
            ["template", "save", self.identity.template_slug, "--file", "-"],
            input_value=self.template,
            allow_failure=True,
        )
        if (
            result.ok
            and isinstance(result.payload, dict)
            and result.payload.get("status") == "created"
            and result.payload.get("name") == self.identity.template_slug
        ):
            self.template_owned = True
            return

        # Inspect once after any ambiguous or malformed response so the finally
        # block can remove a save that actually landed.  Never reissue the save.
        shown = self.cli.run(
            ["template", "show", self.identity.template_slug],
            allow_failure=True,
        )
        if shown.ok and shown.payload == self.template:
            self.template_owned = True
        detail = result.failure_text() if not result.ok else repr(result.payload)
        raise SmokeFailure(f"template save returned ambiguously and was not retried: {detail}")

    def _note_ready(self, case: NoteCase, note: dict[str, Any]) -> bool:
        encoded = json.dumps(note, ensure_ascii=False)
        markers = _CASE_OWNERSHIP_MARKERS.get(case.number)
        if markers is None or not all(marker in encoded for marker in markers):
            return False
        attachments = [item for item in note.get("attachments") or [] if isinstance(item, dict)]
        if case.number == 17:
            return all(url in encoded for url in case.expected_urls)
        if case.number == 18:
            file_attachments = [item for item in attachments if item.get("kind") in {"image", "other"}]
            return len(file_attachments) >= 2 and all(
                any(Path(path).is_file() for path in item.get("paths") or [])
                for item in file_attachments[:2]
            )
        if case.number == 19:
            return any(item.get("kind") == "table" for item in attachments)
        return True

    @staticmethod
    def _parse_timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _note_created_in_run(self, note: dict[str, Any]) -> bool:
        created = self._parse_timestamp(note.get("created"))
        if created is None:
            return False
        lower = self.started_at - timedelta(minutes=2)
        upper = datetime.now(timezone.utc) + timedelta(minutes=2)
        return lower <= created <= upper

    def _verified_snapshot(
        self,
        *,
        note: dict[str, Any],
        identifier: str,
        title: str,
        case: NoteCase,
        extra_ready: Callable[[dict[str, Any]], bool] | None,
    ) -> bool:
        if str(note.get("identifier") or "").casefold() != identifier.casefold():
            return False
        if not note_has_expected_title_structure(note, title):
            return False
        numeric_id = note.get("id")
        if isinstance(numeric_id, bool) or not isinstance(numeric_id, int) or numeric_id <= 0:
            return False
        if self.expected_account_id is None or note.get("accountId") != self.expected_account_id:
            return False
        if self.expected_folder_id is None or note.get("folderId") != self.expected_folder_id:
            return False
        if not self._note_created_in_run(note):
            return False
        if not self._note_ready(case, note):
            return False
        if extra_ready is not None and not extra_ready(note):
            return False
        return True

    def poll_note(
        self,
        *,
        identifier: str,
        title: str,
        case: NoteCase,
        extra_ready: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        def probe() -> dict[str, Any] | None:
            result = self.cli.run(["show", identifier], allow_failure=True)
            if not result.ok or not isinstance(result.payload, dict):
                return None
            note = result.payload
            if not self._verified_snapshot(
                note=note,
                identifier=identifier,
                title=title,
                case=case,
                extra_ready=extra_ready,
            ):
                return None
            return note

        return self._poll(f"case {case.number:02d} UUID/numeric ID/readiness", probe)

    def _inspect_ambiguous_compose(self, case: NoteCase, title: str) -> None:
        """Recover ownership only; an ambiguous compose still fails the run."""

        def probe() -> str | None:
            result = self._search_prefix(allow_failure=True)
            if not result.ok or not isinstance(result.payload, list):
                return None
            owned, unexpected = exact_owned_notes(
                result.payload,
                prefix=self.identity.prefix,
                expected_titles={title},
                known_identifiers={
                    known_title: note.identifier
                    for known_title, note in self.verified_owned.items()
                },
            )
            if unexpected:
                raise SmokeFailure(f"unexpected prefix match after ambiguous compose: {unexpected}")
            matches = owned.get(title, [])
            if len(matches) > 1:
                raise SmokeFailure(f"ambiguous compose created duplicate title {title!r}")
            if not matches:
                return None
            return matches[0]

        identifier = self._poll(f"state inspection after ambiguous compose for {title}", probe)
        self.candidate_identifiers[title] = identifier
        note = self.poll_note(identifier=identifier, title=title, case=case)
        self.verified_owned[title] = CreatedNote(case, title, identifier, int(note["id"]))

    def compose_case(self, case: NoteCase) -> CreatedNote:
        title = case.title(self.identity.prefix)
        document = {
            "mode": "create",
            "title": title,
            "account": self.account_selector,
            "folder": self.folder_selector,
            "blocks": case.blocks,
        }
        self.log(f"[{case.number:02d}/20] compose {case.name}")
        self.compose_attempted = True
        result = self.cli.run(["compose"], input_value=document, allow_failure=True)
        if not result.ok:
            self._inspect_ambiguous_compose(case, title)
            raise SmokeFailure(
                f"case {case.number:02d}: compose failed and was not retried: {result.failure_text()}"
            )
        payload = result.payload
        if not isinstance(payload, dict) or payload.get("status") != "created":
            self._inspect_ambiguous_compose(case, title)
            raise SmokeFailure(f"case {case.number:02d}: unexpected compose result: {payload}")
        identifier = str(payload.get("identifier") or "")
        if not identifier:
            self._inspect_ambiguous_compose(case, title)
            raise SmokeFailure(f"case {case.number:02d}: compose returned no UUID")
        self.candidate_identifiers[title] = identifier
        if payload.get("blocksApplied") != len(case.blocks):
            raise SmokeFailure(
                f"case {case.number:02d}: expected {len(case.blocks)} blocksApplied, "
                f"got {payload.get('blocksApplied')}"
            )
        warnings = tuple(payload.get("warnings") or [])
        if warnings != case.expected_compose_warnings:
            raise SmokeFailure(
                f"case {case.number:02d}: compose warnings differ: "
                f"expected {case.expected_compose_warnings}, got {warnings}"
            )
        note = self.poll_note(identifier=identifier, title=title, case=case)
        created = CreatedNote(case, title, identifier, int(note["id"]))
        self.verified_owned[title] = created
        self._assert_no_prefix_collisions()
        self.created.append(created)
        return created

    def _assert_no_prefix_collisions(self) -> None:
        result = self._search_prefix(allow_failure=True)
        if not result.ok or not isinstance(result.payload, list):
            raise SmokeFailure(f"could not audit the unique run prefix: {result.failure_text()}")
        verified = {
            note.identifier.casefold()
            for note in self.verified_owned.values()
            if note.identifier
        }
        unknown = [
            {
                "title": str(item.get("title") or ""),
                "uuid": str(item.get("identifier") or ""),
            }
            for item in result.payload
            if isinstance(item, dict)
            and str(item.get("identifier") or "").casefold() not in verified
        ]
        if unknown:
            raise SmokeFailure(f"run-prefix collision detected; unknown notes were not claimed: {unknown}")

    def add_paper(self, created: CreatedNote) -> None:
        self.log("[20/20] add PaperKit triangle (explicit private path)")
        result = self.cli.run(
            [
                "--private",
                "paper",
                created.identifier,
                "--from-svg",
                str(self.fixtures["triangle"]),
            ],
            allow_failure=True,
        )
        if not result.ok:
            # Do not retry; poll below only so cleanup/export cannot misidentify it.
            try:
                self.poll_note(
                    identifier=created.identifier,
                    title=created.title,
                    case=created.case,
                    extra_ready=lambda note: any(
                        item.get("uti") == "com.apple.paper"
                        for item in note.get("attachments") or []
                        if isinstance(item, dict)
                    ),
                )
            except SmokeFailure:
                pass
            raise SmokeFailure(f"case 20: PaperKit mutation failed and was not retried: {result.failure_text()}")
        payload = result.payload
        if not isinstance(payload, dict) or payload.get("status") != "updated":
            raise SmokeFailure(f"case 20: unexpected PaperKit result: {payload}")
        if payload.get("identifier") != created.identifier:
            raise SmokeFailure("case 20: PaperKit response targeted the wrong UUID")
        if payload.get("format") != "paper" or payload.get("typeUTI") != "com.apple.paper":
            raise SmokeFailure(f"case 20: live PaperKit creation fell back: {payload}")
        attachment_id = str(payload.get("attachmentIdentifier") or "")
        if not attachment_id:
            raise SmokeFailure("case 20: PaperKit response returned no attachment UUID")

        def ready(note: dict[str, Any]) -> bool:
            return any(
                item.get("uti") == "com.apple.paper"
                and str(item.get("identifier") or "").casefold() == attachment_id.casefold()
                for item in note.get("attachments") or []
                if isinstance(item, dict)
            )

        self.poll_note(
            identifier=created.identifier,
            title=created.title,
            case=created.case,
            extra_ready=ready,
        )

    def export_case(self, created: CreatedNote) -> None:
        number = created.case.number
        output_path = self.temp_dir / f"{number:02d}.md"
        assets_dir = self.temp_dir / f"{number:02d}.assets"
        self.log(f"[{number:02d}/20] export and verify")
        result = self.cli.run(
            [
                "export",
                "--note",
                created.identifier,
                "--template",
                self.identity.template_slug,
                "--output",
                str(output_path),
                "--assets-dir",
                str(assets_dir),
            ],
            allow_failure=True,
        )
        if not result.ok:
            raise SmokeFailure(
                f"case {number:02d}: export failed and was not retried: {result.failure_text()}"
            )
        payload = result.payload
        if not isinstance(payload, dict):
            raise SmokeFailure(f"case {number:02d}: export did not return a JSON object")
        if payload.get("status") != "ok" or payload.get("format") != "markdown" or payload.get("count") != 1:
            raise SmokeFailure(f"case {number:02d}: unexpected export result: {payload}")
        if payload.get("template") != self.identity.template_slug:
            raise SmokeFailure(f"case {number:02d}: renderer reported the wrong template")
        warnings = payload.get("warnings") or []
        if warnings:
            raise SmokeFailure(f"case {number:02d}: export warnings were not empty: {warnings}")
        if not output_path.is_file():
            raise SmokeFailure(f"case {number:02d}: Markdown output was not written")
        markdown = output_path.read_text(encoding="utf-8")
        # With --output the CLI intentionally omits the potentially large
        # Markdown string from its JSON envelope.  The written file is the
        # authoritative artifact and is verified directly below.
        if "markdown" in payload:
            raise SmokeFailure(f"case {number:02d}: --output unexpectedly returned inline Markdown")
        reported_output = payload.get("output")
        if not reported_output or Path(str(reported_output)).resolve() != output_path.resolve():
            raise SmokeFailure(f"case {number:02d}: renderer reported the wrong output path")
        verify_markdown_case(created.case, created.title, markdown)

        verified_assets: list[Path] = []
        payload_assets = payload.get("assets") or []
        if number == 18:
            verified_assets = verify_attachment_export(
                markdown=markdown,
                output_path=output_path,
                assets_dir=assets_dir,
                payload_assets=payload_assets,
                sources=self.fixtures,
            )
        elif number == 20:
            verified_assets = [
                verify_paper_export(
                    markdown=markdown,
                    output_path=output_path,
                    assets_dir=assets_dir,
                    payload_assets=payload_assets,
                )
            ]
        elif payload_assets:
            raise SmokeFailure(f"case {number:02d}: unexpected exported assets: {payload_assets}")

        self.exports.append(
            {
                "number": number,
                "output": str(output_path),
                "markdownSha256": sha256_file(output_path),
                "assets": [
                    {"path": str(path), "sha256": sha256_file(path)} for path in verified_assets
                ],
            }
        )

    def run(self) -> None:
        self.preflight()
        self.save_template()
        for case in self.cases:
            created = self.compose_case(case)
            if case.number == 20:
                self.add_paper(created)
            self.export_case(created)
        if len(self.created) != EXPECTED_NOTE_COUNT or len(self.exports) != EXPECTED_NOTE_COUNT:
            raise SmokeFailure("the live run did not create and export all twenty cases")
        if [item.case.number for item in self.created] != list(range(1, 21)):
            raise SmokeFailure("created note order differs from the canonical matrix")

    def _promote_ready_candidates_for_cleanup(self, cleanup: CleanupState) -> None:
        cases_by_title = {case.title(self.identity.prefix): case for case in self.cases}
        for title, identifier in self.candidate_identifiers.items():
            if title in self.verified_owned:
                continue
            case = cases_by_title.get(title)
            result = self.cli.run(["show", identifier], allow_failure=True)
            note = result.payload if result.ok and isinstance(result.payload, dict) else None
            if case is not None and note is not None and self._verified_snapshot(
                note=note,
                identifier=identifier,
                title=title,
                case=case,
                extra_ready=None,
            ):
                self.verified_owned[title] = CreatedNote(case, title, identifier, int(note["id"]))
                continue
            cleanup.unverified_candidates.append({"title": title, "uuid": identifier})

    @staticmethod
    def _note_not_found(result: CommandResult, identifier: str) -> bool:
        if result.ok or not isinstance(result.payload, dict):
            return False
        message = str(result.payload.get("message") or "")
        return message.casefold() == f"No active note found: {identifier}".casefold()

    @staticmethod
    def _note_is_trashed(result: CommandResult, identifier: str) -> bool:
        """Treat an exact UUID now in Recently Deleted as absent from active notes."""
        if not result.ok or not isinstance(result.payload, dict):
            return False
        returned = str(result.payload.get("identifier") or "")
        folder = str(result.payload.get("folder") or "")
        return (
            returned.casefold() == identifier.casefold()
            and folder.casefold() == "Recently Deleted".casefold()
        )

    def _poll_verified_absent(self, identifiers: list[str]) -> bool:
        pending = {identifier.casefold(): identifier for identifier in identifiers}

        def probe() -> bool | None:
            for key, identifier in list(pending.items()):
                result = self.cli.run(["show", identifier], allow_failure=True)
                if self._note_not_found(result, identifier) or self._note_is_trashed(
                    result, identifier
                ):
                    pending.pop(key, None)
            return True if not pending else None

        if not pending:
            return True
        try:
            return bool(self._poll("every verified-owned UUID to disappear", probe))
        except SmokeFailure:
            return False

    def _report_unknown_prefix_hits(
        self,
        cleanup: CleanupState,
        verified_identifiers: set[str],
    ) -> None:
        result = self._search_prefix(allow_failure=True)
        if not result.ok or not isinstance(result.payload, list):
            cleanup.errors.append(f"cleanup prefix audit failed: {result.failure_text()}")
            return
        known = {identifier.casefold() for identifier in verified_identifiers}
        for item in result.payload:
            if not isinstance(item, dict):
                continue
            identifier = str(item.get("identifier") or "")
            if identifier and identifier.casefold() in known:
                continue
            cleanup.unknown_prefix_hits.append(
                {"title": str(item.get("title") or ""), "uuid": identifier}
            )
        if cleanup.unknown_prefix_hits:
            cleanup.errors.append(
                "unknown run-prefix notes were left untouched: "
                + repr(cleanup.unknown_prefix_hits)
            )

    def cleanup_notes(self, cleanup: CleanupState) -> None:
        if not self.compose_attempted and not self.candidate_identifiers and not self.verified_owned:
            cleanup.notes_verified_absent = True
            return
        self.log("Cleanup: delete only UUIDs proven owned by `show`")
        self._promote_ready_candidates_for_cleanup(cleanup)
        identifiers = list(
            dict.fromkeys(
                note.identifier
                for note in self.verified_owned.values()
                if note.identifier
            )
        )

        for identifier in identifiers:
            cleanup.delete_attempts += 1
            result = self.cli.run(
                ["--private", "delete", identifier],
                allow_failure=True,
            )
            if result.ok and isinstance(result.payload, dict) and result.payload.get("status") == "deleted":
                cleanup.deleted_responses += 1
            else:
                cleanup.command_warnings.append(
                    f"delete {identifier} returned ambiguously and was not retried: {result.failure_text()}"
                )

        cleanup.notes_verified_absent = self._poll_verified_absent(identifiers)
        if not cleanup.notes_verified_absent:
            cleanup.errors.append("verified-owned UUIDs were not proven absent after cleanup")
        self._report_unknown_prefix_hits(cleanup, set(identifiers))

    def cleanup_template(self, cleanup: CleanupState) -> None:
        if not self.template_owned:
            return
        self.log(f"Cleanup: delete template {self.identity.template_slug}")
        shown = self.cli.run(
            ["template", "show", self.identity.template_slug],
            allow_failure=True,
        )
        if not shown.ok:
            if isinstance(shown.payload, dict) and shown.payload.get("code") == "template_not_found":
                cleanup.template_verified_absent = True
            else:
                cleanup.errors.append(
                    "could not inspect run-owned template before cleanup: "
                    + shown.failure_text()
                )
            return
        if shown.payload != self.template:
            cleanup.errors.append("refused to delete template because stored JSON no longer matches this run")
            return
        cleanup.template_delete_attempted = True
        result = self.cli.run(
            ["template", "delete", self.identity.template_slug],
            allow_failure=True,
        )
        if not result.ok:
            cleanup.command_warnings.append(
                f"template delete returned ambiguously and was not retried: {result.failure_text()}"
            )

        def probe() -> bool | None:
            current = self.cli.run(
                ["template", "show", self.identity.template_slug],
                allow_failure=True,
            )
            if current.ok:
                return None
            if isinstance(current.payload, dict) and current.payload.get("code") == "template_not_found":
                return True
            # Any non-zero result means it is not currently readable, but only
            # template_not_found is strong enough cleanup evidence.
            return None

        try:
            cleanup.template_verified_absent = bool(
                self._poll("the run-owned template to disappear", probe)
            )
        except SmokeFailure:
            cleanup.errors.append("run-owned template was not verified absent after cleanup")

    def cleanup(self) -> CleanupState:
        state = CleanupState()
        try:
            self.cleanup_notes(state)
        except Exception as exc:  # cleanup must continue to the template
            state.errors.append(f"note cleanup crashed: {exc}")
        try:
            self.cleanup_template(state)
        except Exception as exc:
            state.errors.append(f"template cleanup crashed: {exc}")
        return state


def default_cli_command() -> list[str]:
    configured = os.environ.get("NOTESCTL_COMMAND")
    if configured:
        command = shlex.split(configured)
        if command:
            return command
    return [sys.executable, "-m", "notesctl"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dry-run or execute the guarded 20-note live Markdown-template smoke matrix.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        epilog=(
            "The default is --dry-run. --execute creates real iCloud Notes, then "
            "deletes exactly the unique run-owned notes and template in a finally block."
        ),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Run against the live Notes store (destructive, self-cleaning)",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the exact plan without invoking NotesCTL (the default)",
    )
    parser.add_argument("--json", action="store_true", help="Emit one machine-readable result object")
    parser.add_argument(
        "--notesctl-command",
        metavar="COMMAND",
        help="CLI command prefix; shell quoting is parsed, or set NOTESCTL_COMMAND",
    )
    parser.add_argument(
        "--poll-timeout",
        type=float,
        default=60.0,
        help="Maximum seconds to wait for each read-side verification",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Seconds between read-only verification probes",
    )
    parser.add_argument(
        "--command-timeout",
        type=float,
        default=120.0,
        help="Maximum seconds for one NotesCTL process; timed-out mutations are never retried",
    )
    parser.add_argument(
        "--temp-root",
        type=Path,
        help="Parent for the unique temporary directory (removed even on failure)",
    )
    parser.add_argument(
        "--account",
        default=os.environ.get("NOTESCTL_SMOKE_ACCOUNT"),
        help="Exact account name or identifier for live execution (or NOTESCTL_SMOKE_ACCOUNT)",
    )
    parser.add_argument(
        "--folder",
        default=os.environ.get("NOTESCTL_SMOKE_FOLDER"),
        help="Exact folder name or identifier for live execution (or NOTESCTL_SMOKE_FOLDER)",
    )
    parser.add_argument("--verbose", action="store_true", help="Print progress and CLI argv to stderr")
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    for name in ("poll_timeout", "poll_interval", "command_timeout"):
        if getattr(args, name) <= 0:
            parser.error(f"--{name.replace('_', '-')} must be greater than zero")
    if args.poll_interval > args.poll_timeout:
        parser.error("--poll-interval cannot exceed --poll-timeout")
    if args.temp_root is not None and not args.temp_root.is_dir():
        parser.error("--temp-root must be an existing directory")
    if args.execute and (not args.account or not args.folder):
        parser.error(
            "--execute requires --account and --folder (or NOTESCTL_SMOKE_ACCOUNT/NOTESCTL_SMOKE_FOLDER)"
        )


def dry_run_payload(
    identity: RunIdentity,
    temp_dir: Path,
    cases: list[NoteCase],
    cli_command: list[str],
) -> dict[str, Any]:
    return {
        "status": "dry-run",
        "runId": identity.run_id,
        "prefix": identity.prefix,
        "template": identity.template_slug,
        "tempDir": str(temp_dir),
        "notes": [
            {
                "number": case.number,
                "title": case.title(identity.prefix),
                "blocks": [block["type"] for block in case.blocks],
            }
            for case in cases
        ],
        "operations": {
            "publicCli": ["compose x20", "export x20"],
            "explicitPrivate": ["paper --from-svg x1", "delete x20 in finally"],
            "template": ["validate", "save unique slug", "delete in finally"],
            "classicDrawing": "synthetic renderer tests only; live helper does not support creation",
        },
        "cliCommand": cli_command,
        "willInvokeNotesCTL": False,
        "willMutateNotes": False,
    }


def emit_result(payload: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return
    status = payload["status"]
    print(f"Status: {status}")
    print(f"Run: {payload['runId']}")
    print(f"Prefix: {payload['prefix']}")
    print(f"Template: {payload['template']}")
    if status == "dry-run":
        print("Apple Notes changes: none (NotesCTL was not invoked)")
        print("Matrix:")
        for item in payload["notes"]:
            print(f"  {item['number']:02d}. {item['title']} [{', '.join(item['blocks'])}]")
        print("Run again with --execute to perform the guarded live round-trip.")
        return
    print(f"Created/exported: {len(payload.get('created', []))}/{EXPECTED_NOTE_COUNT}")
    cleanup = payload.get("cleanup") or {}
    print(
        "Cleanup: "
        f"{cleanup.get('deleteAttempts', 0)} note delete attempts; "
        f"notes absent={cleanup.get('notesVerifiedAbsent')}; "
        f"template absent={cleanup.get('templateVerifiedAbsent')}; "
        f"temp removed={cleanup.get('tempRemoved')}"
    )
    if payload.get("error"):
        print(f"Error: {payload['error']}", file=sys.stderr)
    for item in cleanup.get("errors") or []:
        print(f"Cleanup error: {item}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    identity = new_run_identity()
    cli_command = (
        shlex.split(args.notesctl_command)
        if args.notesctl_command is not None
        else default_cli_command()
    )
    if not cli_command:
        parser.error("--notesctl-command cannot be empty")

    temp_dir = Path(
        tempfile.mkdtemp(
            prefix=f"notesctl-template-smoke-{identity.run_id.lower()}-",
            dir=args.temp_root,
        )
    ).resolve()
    cleanup = CleanupState()
    payload: dict[str, Any]
    harness: LiveTemplateHarness | None = None
    primary_error: str | None = None
    try:
        fixtures = write_local_fixtures(temp_dir)
        cases = build_matrix(fixtures)
        verify_safe_title_budget(identity, cases)
        if not args.execute:
            payload = dry_run_payload(identity, temp_dir, cases, cli_command)
        else:
            cli = NotesCTL(cli_command, timeout=args.command_timeout, verbose=args.verbose)
            harness = LiveTemplateHarness(
                cli=cli,
                identity=identity,
                temp_dir=temp_dir,
                fixtures=fixtures,
                cases=cases,
                poll_timeout=args.poll_timeout,
                poll_interval=args.poll_interval,
                verbose=args.verbose,
                account_selector=args.account,
                folder_selector=args.folder,
            )
            try:
                harness.run()
            except KeyboardInterrupt:
                primary_error = "interrupted; cleanup still ran"
            except Exception as exc:
                primary_error = str(exc)
            finally:
                cleanup = harness.cleanup()
            payload = {
                "status": "ok" if primary_error is None and not cleanup.errors else "error",
                "runId": identity.run_id,
                "prefix": identity.prefix,
                "template": identity.template_slug,
                "tempDir": str(temp_dir),
                "created": [item.as_json() for item in harness.created],
                "exports": list(harness.exports),
                "cleanup": cleanup.as_json(),
            }
            if primary_error:
                payload["error"] = primary_error
    except KeyboardInterrupt:
        payload = {
            "status": "error",
            "runId": identity.run_id,
            "prefix": identity.prefix,
            "template": identity.template_slug,
            "tempDir": str(temp_dir),
            "error": "interrupted before live harness initialization",
            "cleanup": cleanup.as_json(),
        }
    except Exception as exc:
        payload = {
            "status": "error",
            "runId": identity.run_id,
            "prefix": identity.prefix,
            "template": identity.template_slug,
            "tempDir": str(temp_dir),
            "error": str(exc),
            "cleanup": cleanup.as_json(),
        }
    finally:
        try:
            shutil.rmtree(temp_dir)
            cleanup.temp_removed = not temp_dir.exists()
        except OSError as exc:
            cleanup.errors.append(f"could not remove temporary directory: {exc}")
        if "cleanup" in payload:
            payload["cleanup"] = cleanup.as_json()
        else:
            payload["tempRemoved"] = cleanup.temp_removed

    if payload.get("status") == "ok" and cleanup.errors:
        payload["status"] = "error"
    emit_result(payload, json_output=args.json)
    return 0 if payload["status"] in {"ok", "dry-run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())

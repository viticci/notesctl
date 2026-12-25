"""Safe, deterministic Markdown rendering for NotesCTL export templates."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from . import paper, pencilkit, table_decode
from .drawing_svg import drawing_to_svg
from .notes_proto import (
    GALLERY_UTI,
    HEADING_STYLES,
    FormatLayer,
    ListLayout,
    _is_divider_block,
    blocks_with_breaks,
    code_fence,
    format_runs,
    indent_paragraph,
    merge_code_blocks,
)
from .output_capabilities import (
    MAX_OUTPUT_NAME_BYTES,
    OutputDirectory,
    resolve_output_directory,
    resolve_output_file,
    safe_export_name,
)
from .template_schema import validate_template


_TOKEN_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9]*)\s*\}\}")
# Text that template rules may add on top of the notes' own text in one export.
# A rule can repeat {{content}} and rules nest, so without a cap a small
# template could multiply a note into gigabytes.
MAX_TEMPLATE_GROWTH_CHARS = 64 * 1024 * 1024
_RAW_ATTACHMENT_MARKER_RE = re.compile(r"\ufffc")
_DECODED_ATTACHMENT_MARKER_RE = re.compile(r"\[attachment\]|\ufffc")
_INLINE_TOKEN_PREFIX = "com.apple.notes.inlinetextattachment."
# The formats whose Markdown marks follow the rules for emphasis.
_EMPHASIS_FORMATTERS = frozenset({"bold", "italic", "strikethrough", "highlight"})
_LIST_KINDS = frozenset({"bulleted", "dashed", "numbered", "checklist"})
# A CommonMark list marker and the spaces after it: the width a nested item
# must be indented by to sit under its parent item's text.
_LIST_MARKER_RE = re.compile(r"(?:[-+*]|\d{1,9}[.)]) {1,4}")
_RICH_LINK_IMAGE_SUFFIXES = (
    ".apng",
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".ico",
    ".jfif",
    ".jpeg",
    ".jpg",
    ".jxl",
    ".png",
    ".svg",
    ".svgz",
    ".tif",
    ".tiff",
    ".webp",
)


def _widen_code_fence(before: str, after: str, content: str) -> tuple[str, str]:
    """Lengthen a backtick fence so no backtick run in the code can close it."""
    opening = re.match(r"`{3,}", before)
    closing = re.search(r"`{3,}$", after)
    fence = code_fence(content)
    if opening is None or closing is None or len(fence) <= min(len(opening.group()), len(closing.group())):
        return before, after
    return fence + before[opening.end() :], after[: closing.start()] + fence


def render_template_export(
    store,
    notes: list[dict],
    template: dict,
    *,
    output_path=None,
    assets_dir=None,
) -> dict:
    """Render *notes* with a validated template and optionally write the result.

    The return value is intentionally CLI-friendly: Markdown is always returned,
    asset entries are absolute paths that were written or referenced, warnings
    are structured objects, and ``output`` is present only when a file was
    requested.
    """

    renderer = _TemplateRenderer(
        store,
        validate_template(template),
        output_path=output_path,
        assets_dir=assets_dir,
    )
    try:
        markdown = renderer.render(notes)
        result: dict[str, Any] = {
            "markdown": markdown,
            "assets": renderer.assets,
            "warnings": renderer.warnings,
            "count": len(notes),
            "template": renderer.template.get("name") or "standard-markdown",
        }
        if renderer.output_path is not None:
            if renderer.output_target is not None:
                renderer.output_target.write_text(markdown)
            else:
                renderer.output_path.parent.mkdir(parents=True, exist_ok=True)
                renderer.output_path.write_text(markdown, encoding="utf-8")
            result["output"] = str(renderer.output_path)
        return result
    finally:
        renderer.close()


def render_sample_template(template: dict) -> dict:
    """Render a comprehensive in-memory preview without a store or file writes."""

    normalized = validate_template(template)
    sample_note = {
        "id": 42,
        "identifier": "SAMPLE-NOTE-UUID",
        "title": "Template Preview",
        "folder": "Samples",
        "account": "iCloud",
        "created": "2026-07-10T10:00:00+02:00",
        "modified": "2026-07-10T10:05:00+02:00",
        "tags": ["preview", "notesctl"],
        "blocks": [
            {"style": "title", "text": "Template Preview", "runs": [{"text": "Template Preview"}]},
            {"style": "heading", "text": "Blocks", "runs": [{"text": "Blocks"}]},
            {
                "style": "body",
                "text": "Bold, italic, underline, strike, color, link, and blue highlight.",
                "runs": [
                    {"text": "Bold", "bold": True},
                    {"text": ", "},
                    {"text": "italic", "italic": True},
                    {"text": ", "},
                    {"text": "underline", "underlined": True},
                    {"text": ", "},
                    {"text": "strike", "strikethrough": True},
                    {"text": ", "},
                    {"text": "color", "color": "#3366FF"},
                    {"text": ", "},
                    {"text": "link", "link": "https://example.com"},
                    {"text": ", and "},
                    {"text": "blue highlight", "highlight": "Blue", "bold": True},
                    {"text": "."},
                ],
            },
            {
                "style": "body",
                "text": "A quoted paragraph",
                "runs": [{"text": "A quoted paragraph"}],
                "blockQuote": True,
            },
            {"style": "bulleted", "text": "Bulleted item", "runs": [{"text": "Bulleted item"}]},
            {"style": "dashed", "text": "Dashed item", "runs": [{"text": "Dashed item"}]},
            {"style": "numbered", "text": "Numbered item", "runs": [{"text": "Numbered item"}]},
            {"style": "checklist", "text": "Completed", "checked": True, "runs": [{"text": "Completed"}]},
            {"style": "checklist", "text": "Open", "checked": False, "runs": [{"text": "Open"}]},
            {"style": "monospaced", "text": "let preview = true", "runs": [{"text": "let preview = true"}]},
            {
                "style": "body",
                "text": "x2 and H2O",
                "runs": [
                    {"text": "x"},
                    {"text": "2", "superscript": 1},
                    {"text": " and H"},
                    {"text": "2", "superscript": -1},
                    {"text": "O"},
                ],
            },
            {
                "style": "body",
                "text": "\ufffc",
                "lineBreaksBefore": 1,
                "alignment": "left",
                "indent": 0,
                "blockQuote": False,
                "runs": [
                    {
                        "text": "[attachment]",
                        "attachmentMarker": True,
                        "attachmentIdentifier": "SAMPLE-RICH-LINK-IMAGE",
                        "attachmentUti": "public.url",
                    }
                ],
            },
            {
                "style": "body",
                "text": "A rich-link image caption",
                "lineBreaksBefore": 1,
                "alignment": "left",
                "indent": 0,
                "blockQuote": False,
                "runs": [
                    {"text": "A rich-link ", "italic": True},
                    {"text": "image caption", "italic": True},
                ],
            },
        ],
        "attachments": [
            {
                "identifier": "SAMPLE-RICH-LINK-IMAGE",
                "kind": "url",
                "uti": "public.url",
                "title": "Rich-link preview image",
                "url": "https://example.com/template-preview.png?size=large#preview",
            },
            {
                "identifier": "SAMPLE-IMAGE",
                "kind": "image",
                "uti": "public.png",
                "filename": "sample image.png",
                "__samplePath": "sample-assets/sample image.png",
            },
            {
                "identifier": "SAMPLE-TABLE",
                "kind": "table",
                "uti": "com.apple.notes.table",
                "__sampleContent": "| Feature | Status |\n| --- | --- |\n| Templates | Ready |",
            },
            {
                "identifier": "SAMPLE-DRAWING",
                "kind": "drawing",
                "uti": "com.apple.paper",
                "filename": "sample drawing.svg",
                "__samplePath": "sample-assets/sample drawing.svg",
            },
            {
                "identifier": "SAMPLE-FILE",
                "kind": "pdf",
                "uti": "com.adobe.pdf",
                "filename": "sample.pdf",
                "__samplePath": "sample-assets/sample.pdf",
            },
        ],
    }
    renderer = _TemplateRenderer(None, normalized, sample_mode=True)
    markdown = renderer.render([sample_note])
    return {
        "markdown": markdown,
        "assets": [],
        "warnings": [],
        "count": 1,
        "template": normalized.get("name") or "standard-markdown",
        # The editor renders this same fixture as its Notes-side preview, so
        # both sides of "what this element becomes" describe one note.
        "note": sample_note,
    }


class _TemplateRenderer:
    def __init__(
        self,
        store,
        template: dict,
        *,
        output_path=None,
        assets_dir=None,
        sample_mode: bool = False,
    ) -> None:
        self.store = store
        self.template = template
        self.output_target = (
            resolve_output_file(str(output_path)) if output_path is not None else None
        )
        if self.output_target is not None:
            # This is a display label already resolved by the unprivileged
            # client.  Never resolve or open it in the protected process.
            self.output_path = Path(self.output_target.display_path)
        else:
            self.output_path = Path(output_path).expanduser().resolve() if output_path is not None else None
        # Keep the lexical path so a symlink supplied as the assets root can be
        # rejected before any write. Resolving here would erase that evidence.
        self.assets_target = (
            resolve_output_directory(str(assets_dir)) if assets_dir is not None else None
        )
        self._assets_target_cache: dict[str, OutputDirectory] = {}
        self._hosted_outputs = self.output_target is not None or self.assets_target is not None
        self.explicit_assets_dir = (
            None
            if self.assets_target is not None
            else Path(assets_dir).expanduser().absolute()
            if assets_dir is not None
            else None
        )
        self.sample_mode = sample_mode
        self.assets: list[str] = []
        self.warnings: list[dict[str, Any]] = []
        self._asset_set: set[str] = set()
        self._reserved_destinations: set[str] = set()
        self._attachments: list[dict] = []
        self._attachment_by_identifier: dict[str, dict] = {}
        self._token_by_identifier: dict[str, dict] = {}
        self._rich_link_image_captions: dict[str, str] = {}
        self._placed: set[str] = set()
        self._note: dict = {}
        self._growth = 0  # characters added by rules so far; see MAX_TEMPLATE_GROWTH_CHARS

    def close(self) -> None:
        if self.output_target is not None:
            self.output_target.close()
            self.output_target = None
        for target in self._assets_target_cache.values():
            target.close()
        self._assets_target_cache.clear()
        if self.assets_target is not None:
            self.assets_target.close()
            self.assets_target = None

    @property
    def export_stem(self) -> str:
        return self.output_path.stem if self.output_path is not None else "notesctl-export"

    def render(self, notes: list[dict]) -> str:
        parts: list[str] = []
        for index, note in enumerate(notes):
            if index:
                # A separator introduces the following note, so note-scoped
                # placeholders resolve against that note at each boundary.
                self._note = note
                parts.append(
                    self._apply_rule(
                        "document.separator",
                        "",
                        self._context(note, content=""),
                    )
                )
            parts.append(self._render_note(note))
        markdown = "".join(parts)
        if markdown and not markdown.endswith("\n"):
            markdown += "\n"
        return markdown

    def _render_note(self, note: dict) -> str:
        self._note = note
        self._attachments = self._creation_order(
            [item for item in (note.get("attachments") or []) if isinstance(item, dict)]
        )
        all_attachments = self._flatten_attachments(self._attachments)
        self._attachment_by_identifier = {
            str(item.get("identifier")).casefold(): item
            for item in all_attachments
            if item.get("identifier")
        }
        self._token_by_identifier = {
            str(item.get("identifier")).casefold(): item
            for item in (note.get("tokenRuns") or [])
            if isinstance(item, dict) and item.get("identifier")
        }
        self._placed = set()

        blocks = [dict(block) for block in (note.get("blocks") or []) if isinstance(block, dict)]
        if not blocks:
            body = str(note.get("body") or note.get("markdown") or "")
            title = str(note.get("title") or "")
            if title and body.startswith(title + "\n"):
                body = body[len(title) + 1 :]
            if body:
                blocks.append({"style": "body", "text": body})
        if self.template.get("options", {}).get("titleFallback", True):
            has_title = any(self._block_kind(block) == "title" for block in blocks)
            title = str(note.get("title") or "")
            first_content_block = next(
                (block for block in blocks if self._block_plain_text(block).strip()),
                None,
            )
            title_is_first_paragraph = bool(
                first_content_block and self._block_matches_title(first_content_block, title)
            )
            if title and not has_title and not title_is_first_paragraph:
                blocks.insert(0, {"style": "title", "text": title, "runs": [{"text": title}]})

        body = self._render_blocks(blocks)
        trailing: list[str] = []
        for attachment in self._attachments:
            key = self._attachment_key(attachment)
            if key in self._placed or self._is_token_attachment(attachment):
                continue
            self._placed.add(key)
            rendered = self._render_attachment(attachment)
            if rendered:
                trailing.append(rendered)
        if trailing:
            body = self._join_sections([body, *trailing], "\n\n")

        context = self._context(note, content="")
        header = self._apply_rule("document.header", "", context)
        footer = self._apply_rule("document.footer", "", context)
        return f"{header}{body}{footer}"

    def _render_blocks(self, blocks: list[dict]) -> str:
        out = ""
        previous: tuple[str, str, bool] | None = None  # join, group, and whether it is a list item
        skipped = 0  # line breaks around paragraphs that rendered to nothing
        # Notes keeps each code line as its own monospaced paragraph.
        blocks = merge_code_blocks(blocks)
        self._rich_link_image_captions, consumed_blocks = self._pair_rich_link_image_captions(blocks)
        consumed = {id(blocks[index]) for index in consumed_blocks}
        positions = {id(block): index + 1 for index, block in enumerate(blocks)}
        layout = ListLayout()
        for block, breaks, quote_continues in blocks_with_breaks(blocks):
            if id(block) in consumed:
                continue
            kind = self._block_kind(block)
            after_list = previous is not None and previous[2]
            index = positions[id(block)]
            is_list = kind in _LIST_KINDS and not _is_divider_block(block)
            place = layout.place(block, breaks) if is_list else None
            if place is None:
                layout.close()
            elif kind == "numbered":
                index = place.number

            rule_id = self._block_rule_id(kind, block)
            if _is_divider_block(block):
                # A divider line is a thematic break, as in the decoder's
                # Markdown. It has no template rule of its own.
                output, join, group = "---", "paragraph", "divider"
            else:
                output, join, group = self._render_block(block, kind, rule_id, index, layout)
            if block.get("blockQuote") or kind == "quote":
                if not is_list:
                    output = indent_paragraph(output, 0)
                quote_context = self._context(block, content=output, index=index)
                output = self._apply_rule("paragraph.quote", output, quote_context)
                join = str(self.template["rules"]["paragraph.quote"].get("join") or "paragraph")
                group = "quote"
            if not output:
                # Its line goes, and the wider of the gaps around it stays.
                skipped = max(skipped, breaks)
                continue
            if place is not None:
                output = "\n".join(" " * place.column + line if line else line for line in output.split("\n"))
            else:
                output = indent_paragraph(output, block.get("indent"), after_list=after_list)

            if previous is not None:
                same_line_group = previous[0] == join == "line" and previous[1] == group
                same_line_group = same_line_group and not (place and place.needs_blank)
                blank = max(breaks - 1, skipped - 1, 0 if same_line_group else 1)
                gap = self._quote_gap(block) if quote_continues and not skipped else ""
                out += "\n" + f"{gap}\n" * blank
            out += output
            previous, skipped = (join, group, is_list), 0
        return out

    def _render_block(self, block: dict, kind: str, rule_id: str, index: int, layout: ListLayout) -> tuple[str, str, str]:
        """Apply a block's own rule; returns the output, its join, and its line group."""
        inline = self._code_text(block) if kind == "code" else self._render_block_content(block)
        # A soft line break is a Markdown hard break, or a space in a heading, which is one line.
        # A paragraph that also holds an image or table keeps the plain line feed around it.
        soft_break = kind != "code" and "\n" in self._block_plain_text(block) and self._is_text_only(block)
        if soft_break:
            inline = inline.strip("\n").replace("\n", " " if kind in HEADING_STYLES else "  \n")
        if kind in _LIST_KINDS:
            inline = inline.lstrip(" \t")  # spaces would move the column nested items line up with
        context = self._context(block, content=inline, index=index, checked=bool(block.get("checked")))
        output = self._apply_rule(rule_id, inline, context)
        join = str(self.template["rules"][rule_id].get("join") or "paragraph")
        if kind not in _LIST_KINDS:
            return output, join, rule_id
        marker = _LIST_MARKER_RE.match(output)
        width = len(marker.group()) if marker else 2
        layout.set_width(block, width)
        return output.replace("\n", "\n" + " " * width) if soft_break else output, join, kind

    def _quote_gap(self, block: dict) -> str:
        """A blank line inside a quote. Only a prefix rule can mark one."""
        if self.template["rules"]["paragraph.quote"]["mode"] != "linePrefix":
            return ""
        return self._apply_rule("paragraph.quote", "", self._context(block, content="")).rstrip()

    def _pair_rich_link_image_captions(
        self,
        blocks: list[dict],
    ) -> tuple[dict[str, str], set[int]]:
        options = self.template.get("options", {})
        if not options.get("richLinkImages"):
            return {}, set()
        if options.get("richLinkImageCaption") != "followingItalicParagraph":
            return {}, set()
        if self.template["rules"]["attachment.url.image"].get("mode") == "omit":
            return {}, set()

        captions: dict[str, str] = {}
        consumed: set[int] = set()
        for index in range(len(blocks) - 1):
            attachment = self._standalone_attachment_for_block(blocks[index])
            if attachment is None or not self._is_rich_link_image_attachment(attachment):
                continue
            caption = self._italic_caption_text(blocks[index + 1])
            if caption is None:
                continue
            key = self._attachment_key(attachment)
            if key in captions:
                continue
            captions[key] = caption
            consumed.add(index + 1)
        return captions, consumed

    def _standalone_attachment_for_block(self, block: dict) -> dict | None:
        if not self._is_ordinary_body_block(block):
            return None
        runs = block.get("runs")
        if not isinstance(runs, list) or not runs:
            return None

        marker_identifier = ""
        marker_count = 0
        for run in runs:
            if not isinstance(run, dict):
                return None
            text = str(run.get("text") or "")
            identifier = str(run.get("attachmentIdentifier") or "")
            is_marker = bool(run.get("attachmentMarker")) and text in {"[attachment]", "\ufffc"}
            if is_marker:
                if not identifier:
                    return None
                marker_count += 1
                marker_identifier = identifier
                continue
            if identifier or run.get("attachmentUti") or text.strip():
                return None

        block_text = self._block_plain_text(block)
        without_marker = block_text.replace("\ufffc", "", 1).replace("[attachment]", "", 1)
        if marker_count != 1 or without_marker.strip():
            return None
        return self._attachment_by_identifier.get(marker_identifier.casefold())

    def _italic_caption_text(self, block: dict) -> str | None:
        if not self._is_ordinary_body_block(block):
            return None
        line_breaks_before = block.get("lineBreaksBefore")
        if isinstance(line_breaks_before, bool) or line_breaks_before != 1:
            return None
        runs = block.get("runs")
        if not isinstance(runs, list) or not runs:
            return None

        parts: list[str] = []
        has_non_whitespace = False
        for run in runs:
            if not isinstance(run, dict):
                return None
            text = str(run.get("text") or "")
            if (
                run.get("attachmentMarker")
                or run.get("attachmentIdentifier")
                or run.get("attachmentUti")
                or "\ufffc" in text
            ):
                return None
            if text.strip():
                has_non_whitespace = True
                if not run.get("italic"):
                    return None
            parts.append(text)
        if not has_non_whitespace:
            return None
        return "".join(parts).strip()

    @classmethod
    def _is_ordinary_body_block(cls, block: dict) -> bool:
        if cls._block_kind(block) != "body" or block.get("blockQuote"):
            return False
        indent = block.get("indent", 0)
        return not isinstance(indent, bool) and indent in {None, 0}

    @staticmethod
    def _block_kind(block: dict) -> str:
        kind = str(block.get("type") or block.get("style") or "body")
        if kind == "monospaced":
            return "code"
        if kind == "paragraph":
            return "body"
        return kind

    @staticmethod
    def _block_rule_id(kind: str, block: dict) -> str:
        if kind == "quote":
            return "block.body"
        if kind == "checklist":
            state = "checked" if block.get("checked") else "unchecked"
            return f"block.checklist.{state}"
        if kind in {"title", "heading", "subheading", "body", "bulleted", "dashed", "numbered", "code"}:
            return f"block.{kind}"
        return "block.body"

    @staticmethod
    def _block_plain_text(block: dict) -> str:
        text = block.get("text")
        if text is not None:
            return str(text)
        runs = block.get("runs")
        if isinstance(runs, list):
            return "".join(str(run.get("text") or "") for run in runs if isinstance(run, dict))
        return ""

    @classmethod
    def _block_matches_title(cls, block: dict, title: str) -> bool:
        title = title.strip()
        if not title:
            return False
        block_text = cls._block_plain_text(block).strip().split("\n", 1)[0].strip()
        if block_text == title:
            return True
        # ``store.first_line`` truncates a computed Notes title to 160
        # characters. Notes' persisted ZTITLE1 uses a separate, constrained
        # form: 67 characters followed by a Unicode ellipsis. Treat only those
        # exact computed-title shapes as prefixes so an arbitrary short title
        # ending in an ellipsis cannot suppress a genuine fallback heading.
        if len(title) == 160 and block_text.startswith(title):
            return True
        ellipsis_prefix = title[:-1] if title.endswith("\u2026") else ""
        return (
            len(ellipsis_prefix) == 67
            and len(block_text) > len(ellipsis_prefix)
            and block_text.startswith(ellipsis_prefix)
        )

    @staticmethod
    def _creation_order(attachments: list[dict]) -> list[dict]:
        """Order roots oldest first, as the HTML export does.

        The Store returns attachment relationships newest first. An
        unidentified U+FFFC glyph takes the next unplaced attachment, and
        attachments with no glyph trail the body, so both need creation order;
        newest first would give a note's first glyph its last attachment.
        Roots without a numeric key keep their relative order.
        """

        def sort_key(item: tuple[int, dict]) -> tuple[int, int]:
            index, attachment = item
            attachment_id = attachment.get("id")
            if isinstance(attachment_id, int) and not isinstance(attachment_id, bool):
                return (0, attachment_id)
            return (1, index)

        return [attachment for _index, attachment in sorted(enumerate(attachments), key=sort_key)]

    @classmethod
    def _flatten_attachments(cls, attachments: list[dict]) -> list[dict]:
        flattened: list[dict] = []
        for attachment in attachments:
            flattened.append(attachment)
            children = attachment.get("children")
            if isinstance(children, list):
                flattened.extend(
                    cls._flatten_attachments([child for child in children if isinstance(child, dict)])
                )
        return flattened

    @staticmethod
    def _code_text(block: dict) -> str:
        """A code block's text as written, with no inline rules applied.

        Inside a fence, bold markers or a link around an auto-detected URL
        would read as part of the code. An attachment glyph is not code: it is
        left out, and its attachment trails the note like any unplaced one.
        """
        runs = block.get("runs")
        if not isinstance(runs, list) or not runs:
            return _RAW_ATTACHMENT_MARKER_RE.sub("", str(block.get("text") or ""))
        parts: list[str] = []
        for run in runs:
            if not isinstance(run, dict):
                continue
            text = str(run.get("text") or "")
            if run.get("attachmentMarker") and _DECODED_ATTACHMENT_MARKER_RE.fullmatch(text):
                continue
            parts.append(_RAW_ATTACHMENT_MARKER_RE.sub("", text))
        return "".join(parts)

    @staticmethod
    def _is_text_only(block: dict) -> bool:
        runs = block.get("runs") or []
        return bool(runs) and all(
            str(run.get("attachmentUti") or "").startswith(_INLINE_TOKEN_PREFIX)
            or not (run.get("attachmentMarker") or run.get("attachmentIdentifier"))
            for run in runs
        )

    def _render_block_content(self, block: dict) -> str:
        runs = block.get("runs")
        if isinstance(runs, list) and runs:
            return self._render_runs(runs)
        return self._replace_attachment_markers(str(block.get("text") or ""))

    def _render_runs(self, runs: list) -> str:
        parts: list[str] = []
        linked: list[tuple[dict, str]] = []
        for run in self._coalesce_runs(runs):
            attachment_id = run.get("attachmentIdentifier")
            attachment_uti = str(run.get("attachmentUti") or "")
            if attachment_id or attachment_uti.startswith(_INLINE_TOKEN_PREFIX):
                parts.append(self._render_text_runs(linked))
                linked = []
                if attachment_uti.startswith(_INLINE_TOKEN_PREFIX):
                    rendered = self._render_inline_token(run)
                    if rendered:
                        parts.append(rendered)
                    continue
                attachment = self._attachment_by_identifier.get(str(attachment_id).casefold())
                if attachment is None:
                    self._warn(
                        "attachment_not_found",
                        f"Inline attachment {attachment_id} was not present in note metadata",
                        attachment_identifier=str(attachment_id or ""),
                    )
                    continue
                key = self._attachment_key(attachment)
                if key in self._placed:
                    continue
                self._placed.add(key)
                rendered = self._render_attachment(attachment)
                if rendered:
                    parts.append(rendered)
                continue

            text = self._replace_attachment_markers(
                str(run.get("text") or ""),
                decoded_marker=bool(run.get("attachmentMarker")),
            )
            if not text:
                continue
            if linked and self._link_group_key(linked[-1][0]) != self._link_group_key(run):
                parts.append(self._render_text_runs(linked))
                linked = []
            linked.append((run, text))
        parts.append(self._render_text_runs(linked))
        return "".join(parts)

    def _link_group_key(self, run: dict) -> tuple | None:
        """Runs with equal keys render as one link: same target, same outer rules."""
        order = list(self.template["inlineOrder"])
        if not run.get("link") or "link" not in order:
            return None
        outer = order[order.index("link") :]
        return (
            run.get("link"),
            tuple(self._inline_rule_id(formatter, run) for formatter in outer),
            run.get("color") if "color" in outer else None,
        )

    def _render_text_runs(self, runs: list[tuple[dict, str]]) -> str:
        order = list(self.template["inlineOrder"])
        if len(runs) < 2 or self._link_group_key(runs[0][0]) is None:
            return self._format_runs(runs, order)
        # One link split across formatting runs stays one link: each run takes
        # the rules inside the link, then the link and later rules wrap them all.
        split = order.index("link")
        return self._format_runs([(runs[0][0], self._format_runs(runs, order[:split]))], order[split:])

    def _format_runs(self, runs: list[tuple[dict, str]], formatters: list[str]) -> str:
        """Apply this template's inline rules, innermost first in ``formatters``."""
        shown = [
            (run, text)
            for run, text in runs
            if not any(self._inline_rule(formatter, run).get("mode") == "omit" for formatter in formatters)
        ]
        return format_runs(shown, [self._format_layer(formatter) for formatter in reversed(formatters)])

    def _format_layer(self, formatter: str) -> FormatLayer:
        def key(run: dict) -> tuple | None:
            rule = self._inline_rule(formatter, run)
            if rule.get("mode", "plain") == "plain":
                return None
            look = str(rule)
            return look, run.get("link"), *(str(run.get(name)) for name in ("color", "highlight") if name in look)

        def wrap(run: dict, text: str) -> str:
            return self._apply_rule(str(self._inline_rule_id(formatter, run)), text, self._context(run, content=text))

        def mark(run: dict) -> str:
            rule = self._inline_rule(formatter, run)
            opening = str(rule.get("before") or rule.get("value") or "")[:1]
            return opening if formatter in _EMPHASIS_FORMATTERS and opening in {"*", "_", "~", "="} else ""

        return FormatLayer(key, wrap, mark)

    def _inline_rule(self, formatter: str, run: dict) -> dict:
        rule_id = self._inline_rule_id(formatter, run)
        return self.template["rules"][rule_id] if rule_id else {}

    def _render_inline_token(self, run: dict) -> str:
        identifier = str(run.get("attachmentIdentifier") or "")
        metadata = dict(self._token_by_identifier.get(identifier.casefold(), {}))
        uti = str(metadata.get("uti") or run.get("attachmentUti") or "")
        # displayText is the store's reading: a note link's current title, not its stored text.
        alt_text = metadata.get("displayText") or metadata.get("altText")
        token_content = str(metadata.get("tokenContentIdentifier") or "")

        if alt_text is None and not run.get("attachmentMarker"):
            raw_text = str(run.get("text") or "")
            # Older synthetic/serialized runs predate attachmentMarker but
            # still used this spelling for an identified inline token.
            if raw_text not in {"[attachment]", "\ufffc"}:
                alt_text = raw_text
        display = str(alt_text or "")

        if uti.endswith(".hashtag") and not display and token_content:
            display = f"#{token_content.lstrip('#')}"
        elif not display and token_content and not uti.endswith(".link"):
            display = token_content

        if uti.endswith(".link"):
            if not token_content:
                self._warn(
                    "inline_token_metadata_missing",
                    "Notes link token has no target URL",
                    attachment_identifier=identifier,
                )
                return display
            content = display or token_content
            context = self._context(
                metadata,
                content=content,
                url=self._markdown_url(token_content),
            )
            return self._apply_rule("inline.link", content, context)

        if display:
            return display
        self._warn(
            "inline_token_metadata_missing",
            "Inline Notes token has no display text",
            attachment_identifier=identifier,
        )
        return ""

    @staticmethod
    def _coalesce_runs(runs: list) -> list[dict]:
        out: list[dict] = []
        for raw in runs:
            if not isinstance(raw, dict):
                continue
            run = dict(raw)
            text = str(run.get("text") or "")
            run["text"] = text
            signature = {key: value for key, value in run.items() if key != "text"}
            if out:
                previous = out[-1]
                previous_signature = {key: value for key, value in previous.items() if key != "text"}
                if signature == previous_signature and not run.get("attachmentIdentifier"):
                    previous["text"] = str(previous.get("text") or "") + text
                    continue
            out.append(run)
        return out

    def _inline_rule_id(self, formatter: str, run: dict) -> str | None:
        if formatter == "superscript":
            return "inline.superscript" if run.get("superscript") == 1 else None
        if formatter == "subscript":
            return "inline.subscript" if run.get("superscript") == -1 else None
        if formatter == "highlight":
            highlight = str(run.get("highlight") or "").casefold()
            return f"inline.highlight.{highlight}" if highlight in {"purple", "pink", "orange", "mint", "blue"} else None
        if formatter == "strikethrough":
            return "inline.strikethrough" if run.get("strikethrough") or run.get("strike") else None
        if formatter == "underline":
            return "inline.underline" if run.get("underlined") or run.get("underline") else None
        if formatter in {"italic", "bold"}:
            return f"inline.{formatter}" if run.get(formatter) else None
        if formatter == "color":
            return "inline.color" if run.get("color") else None
        if formatter == "link":
            return "inline.link" if run.get("link") else None
        return None

    def _replace_attachment_markers(self, text: str, *, decoded_marker: bool = False) -> str:
        def replacement(_match: re.Match[str]) -> str:
            for attachment in self._attachments:
                key = self._attachment_key(attachment)
                if key in self._placed or self._is_token_attachment(attachment):
                    continue
                self._placed.add(key)
                return self._render_attachment(attachment)
            return ""

        # The decoder exposes a boolean proving that a standalone bracketed
        # marker came from U+FFFC. Otherwise only the raw glyph is special;
        # user-authored literal text ``[attachment]`` must remain untouched.
        marker_re = (
            _DECODED_ATTACHMENT_MARKER_RE
            if decoded_marker and text in {"[attachment]", "\ufffc"}
            else _RAW_ATTACHMENT_MARKER_RE
        )
        return marker_re.sub(replacement, text)

    def _render_attachment(self, attachment: dict, *, forced_rule_id: str | None = None) -> str:
        if self._is_token_attachment(attachment):
            return ""
        if forced_rule_id is None and self._is_gallery_attachment(attachment):
            return self._render_gallery_attachment(attachment)
        rule_id = forced_rule_id or self._attachment_rule_id(attachment)
        if self.template["rules"][rule_id].get("mode") == "omit":
            return ""
        kind = str(attachment.get("kind") or "other")
        uti = str(attachment.get("uti") or "")
        content = ""
        path = ""

        if self.sample_mode:
            content = str(attachment.get("__sampleContent") or "")
            path = self._markdown_path(str(attachment.get("__samplePath") or ""))
        elif rule_id == "attachment.table":
            blob = self._attachment_blob(attachment)
            decoded = table_decode.decode_table(blob)
            if decoded is None:
                self._warn("table_decode_failed", "Could not decode table attachment", attachment=attachment)
                return ""
            content = table_decode.table_to_markdown(decoded)
        elif rule_id.startswith("attachment.drawing."):
            if self.template.get("assets", {}).get("mode") == "omit":
                return ""
            svg = self._decode_drawing_svg(attachment, paper_drawing=rule_id.endswith(".paper"))
            if not svg:
                return ""
            target = self._write_generated_asset(attachment, svg, suffix=".svg")
            if target is None:
                return ""
            path = self._markdown_path_for_asset(target)
        elif rule_id in {"attachment.url", "attachment.url.image", "attachment.map"}:
            pass
        else:
            if self.template.get("assets", {}).get("mode") == "omit":
                return ""
            source = self._first_existing_path(attachment.get("paths"))
            if source is None:
                self._warn("missing_asset", "Attachment has no readable asset file", attachment=attachment)
                return ""
            target = self._materialize_source_asset(attachment, source)
            if target is None:
                return ""
            path = self._markdown_path_for_asset(target)

        fallback_alt = self._markdown_alt(
            str(
                attachment.get("filename")
                or attachment.get("title")
                or attachment.get("identifier")
                or kind.title()
            )
        )
        caption = self._markdown_alt(
            self._rich_link_image_captions.get(self._attachment_key(attachment), "")
        )
        alt = caption or fallback_alt
        context = self._context(
            attachment,
            content=content,
            path=path,
            alt=alt,
            caption=caption,
            filename=str(attachment.get("filename") or ""),
            kind=kind,
            uti=uti,
            url=self._markdown_url(str(attachment.get("url") or "")),
        )
        return self._apply_rule(rule_id, content, context)

    def _render_gallery_attachment(self, attachment: dict) -> str:
        if self.template.get("assets", {}).get("mode") == "omit":
            return ""
        if self.template["rules"]["attachment.image"].get("mode") == "omit":
            return ""

        raw_children = attachment.get("children")
        children = [item for item in raw_children if isinstance(item, dict)] if isinstance(raw_children, list) else []
        if not children:
            self._warn(
                "gallery_children_missing",
                "Gallery attachment has no available image children",
                attachment=attachment,
            )
            return ""

        def sort_key(item: dict) -> tuple[int, int | str]:
            identifier = item.get("id")
            if isinstance(identifier, int):
                return (0, identifier)
            return (1, str(item.get("identifier") or identifier or ""))

        rendered: list[str] = []
        for child in sorted(children, key=sort_key):
            key = self._attachment_key(child)
            if key in self._placed:
                continue
            self._placed.add(key)
            output = self._render_attachment(child, forced_rule_id="attachment.image")
            if output:
                rendered.append(output)
        join = "\n" if self.template["rules"]["attachment.image"].get("join") == "line" else "\n\n"
        return join.join(rendered)

    def _attachment_rule_id(self, attachment: dict) -> str:
        uti = str(attachment.get("uti") or "").casefold()
        kind = str(attachment.get("kind") or "other").casefold()
        if uti == "com.apple.paper":
            return "attachment.drawing.paper"
        if kind == "drawing" or "drawing" in uti or "pencilkit" in uti:
            return "attachment.drawing.classic"
        mapping = {
            "image": "attachment.image",
            "table": "attachment.table",
            "audio": "attachment.audio",
            "video": "attachment.video",
            "pdf": "attachment.pdf",
            "scan": "attachment.scan",
            "map": "attachment.map",
            "url": "attachment.url",
        }
        rule_id = mapping.get(kind, "attachment.other")
        if rule_id == "attachment.url" and self._is_rich_link_image_attachment(attachment):
            return "attachment.url.image"
        return rule_id

    def _is_rich_link_image_attachment(self, attachment: dict) -> bool:
        if not self.template.get("options", {}).get("richLinkImages"):
            return False
        if str(attachment.get("kind") or "other").casefold() != "url":
            return False
        return self._is_remote_image_url(str(attachment.get("url") or ""))

    @staticmethod
    def _is_remote_image_url(value: str) -> bool:
        try:
            parsed = urlsplit(value.strip())
            if parsed.scheme.casefold() not in {"http", "https"} or not parsed.netloc:
                return False
            # Accessing these properties performs urllib's hostname and port
            # validation and can raise for malformed bracketed hosts or ports.
            if parsed.hostname is None:
                return False
            _ = parsed.port
            path = unquote(parsed.path, errors="strict").casefold()
        except (UnicodeError, ValueError):
            return False
        return path.endswith(_RICH_LINK_IMAGE_SUFFIXES)

    def _decode_drawing_svg(self, attachment: dict, *, paper_drawing: bool) -> str | None:
        try:
            if paper_drawing:
                decoded = paper.decode_paper_attachment(self.store, attachment)
                return paper.paper_drawing_to_svg(decoded)
            blob = self._attachment_blob(attachment)
            if not blob:
                raise ValueError("drawing attachment has no mergeable data")
            return drawing_to_svg(pencilkit.decode_blob(blob))
        except Exception as exc:
            self._warn(
                "drawing_decode_failed",
                f"Could not decode drawing attachment: {exc}",
                attachment=attachment,
            )
            return None

    def _attachment_blob(self, attachment: dict) -> bytes | None:
        if self.store is None or not hasattr(self.store, "attachment_mergeable_data"):
            return None
        reference = attachment.get("id") or attachment.get("identifier")
        return self.store.attachment_mergeable_data(reference)

    def _materialize_source_asset(self, attachment: dict, source: Path) -> Path | None:
        mode = self.template.get("assets", {}).get("mode", "copy")
        if mode == "reference" or (mode == "copy" and self._assets_root() is None):
            self._record_asset(source)
            return source.resolve()
        root = self._assets_root()
        if root is None:
            return None
        target = self._destination_for(attachment, root, source.name)
        try:
            if isinstance(root, OutputDirectory):
                written = root.write_file(str(target), source=source, reserve=False)
                target = Path(written)
            else:
                self._atomic_write_asset(target, source=source)
        except OSError as exc:
            self._warn("asset_copy_failed", f"Could not copy attachment asset: {exc}", attachment=attachment)
            return None
        self._record_asset(target)
        return target

    def _write_generated_asset(self, attachment: dict, content: str, *, suffix: str) -> Path | None:
        root = self._assets_root()
        if root is None:
            self._warn(
                "assets_dir_required",
                "Generated drawing assets require --assets-dir or an output path",
                attachment=attachment,
            )
            return None
        raw_name = str(attachment.get("filename") or attachment.get("identifier") or "drawing")
        name = f"{Path(raw_name).stem or 'drawing'}{suffix}"
        target = self._destination_for(attachment, root, name)
        try:
            if isinstance(root, OutputDirectory):
                written = root.write_file(
                    str(target),
                    content=content.encode("utf-8"),
                    reserve=False,
                )
                target = Path(written)
            else:
                self._atomic_write_asset(target, content=content.encode("utf-8"))
        except OSError as exc:
            self._warn("asset_write_failed", f"Could not write generated drawing: {exc}", attachment=attachment)
            return None
        self._record_asset(target)
        return target

    def _assets_root(self) -> Path | OutputDirectory | None:
        if self.assets_target is not None and not self.assets_target.tree:
            return self.assets_target
        if self.explicit_assets_dir is not None:
            return self.explicit_assets_dir
        if self.output_path is None:
            return None
        directory = str(self.template.get("assets", {}).get("directory") or "{{exportStem}}.assets")
        directory = self._substitute(
            directory,
            self._context(self._note, exportStem=self.export_stem),
        )
        candidate = Path(directory).expanduser()
        if candidate.is_absolute():
            raise ValueError("template assets.directory must be relative to the Markdown output")
        if self.assets_target is not None:
            key = str(candidate)
            cached = self._assets_target_cache.get(key)
            if cached is None:
                cached = self.assets_target.child(key)
                self._assets_target_cache[key] = cached
            return cached
        output_parent = self.output_path.parent.resolve()
        destination = (output_parent / candidate).absolute()
        resolved = destination.resolve()
        try:
            resolved.relative_to(output_parent)
        except ValueError as exc:
            raise ValueError("template assets.directory must stay within the Markdown output directory") from exc
        return destination

    def _atomic_write_asset(
        self,
        target: Path,
        *,
        source: Path | None = None,
        content: bytes | None = None,
    ) -> None:
        """Write one asset without following an attacker-controlled target.

        The temporary file is created in the destination directory and then
        atomically renamed. ``os.replace`` replaces a raced final-component
        symlink rather than following it; a symlink already present is rejected
        so exports never unexpectedly mutate the user's directory layout.
        """

        if (source is None) == (content is None):
            raise ValueError("asset write requires exactly one source or content value")
        root = target.parent
        self._prepare_assets_root(root)
        if target.is_symlink():
            raise OSError(f"refusing to replace symlink asset destination: {target}")
        if target.exists():
            mode = target.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise OSError(f"asset destination is not a regular file: {target}")

        fd = -1
        temporary: str | None = None
        try:
            # A fixed prefix: the asset name may already use the whole
            # 255-byte component budget.
            fd, temporary = tempfile.mkstemp(prefix=".notesctl-asset-", suffix=".tmp", dir=root)
            with os.fdopen(fd, "wb", closefd=True) as output:
                fd = -1
                if source is not None:
                    with source.open("rb") as input_file:
                        shutil.copyfileobj(input_file, output)
                else:
                    output.write(content or b"")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
            temporary = None
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def _prepare_assets_root(self, root: Path) -> None:
        self._assert_safe_assets_root(root)
        root.mkdir(parents=True, exist_ok=True)
        # Recheck after mkdir so a root swapped to a symlink during creation is
        # caught before the temporary asset is opened.
        self._assert_safe_assets_root(root)

    def _assert_safe_assets_root(self, root: Path) -> None:
        if root.is_symlink():
            raise OSError(f"refusing to write through symlink assets directory: {root}")
        if root.exists() and not root.is_dir():
            raise OSError(f"assets path is not a directory: {root}")

        # Template-derived paths must remain below the resolved Markdown output
        # parent and may not traverse a symlink component. Explicit CLI paths
        # are user-authorized locations, but their final root is still checked.
        if self.explicit_assets_dir is not None or self.output_path is None:
            return
        output_parent = self.output_path.parent.resolve()
        resolved = root.resolve()
        try:
            resolved.relative_to(output_parent)
        except ValueError as exc:
            raise OSError("assets directory escaped the Markdown output directory") from exc

        current = root
        while current != output_parent:
            if current.is_symlink():
                raise OSError(f"refusing to write through symlink assets path: {current}")
            if current.exists() and not current.is_dir():
                raise OSError(f"assets path component is not a directory: {current}")
            parent = current.parent
            if parent == current:
                raise OSError("assets directory is not below the Markdown output directory")
            current = parent

    def _destination_for(
        self,
        attachment: dict,
        root: Path | OutputDirectory,
        raw_name: str,
    ) -> Path | str:
        # Same cleaning as attachment exports: no dotfiles, leading dashes,
        # control or bidi characters.
        filename = safe_export_name(raw_name)
        identity = "|".join(
            str(value or "")
            for value in (
                self._note.get("identifier"),
                attachment.get("identifier"),
                attachment.get("id"),
                raw_name,
            )
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]
        source = Path(filename)
        stem, suffix = source.stem, source.suffix
        if len(os.fsencode(suffix)) > 32:
            # Not a real extension; keep the text in the part that may shrink.
            stem, suffix = filename, ""
        candidate_name = self._fit_name(stem, f"-{digest}{suffix}")
        candidate = (
            candidate_name
            if isinstance(root, OutputDirectory)
            else root / candidate_name
        )
        counter = 2
        # The identity-based name stays stable across repeated exports. Direct
        # mode may update it; hosted create-only output rejects an existing
        # name. Only a same-run reservation collision receives a suffix.
        while str(candidate) in self._reserved_destinations:
            candidate_name = self._fit_name(stem, f"-{digest}-{counter}{suffix}")
            candidate = (
                candidate_name
                if isinstance(root, OutputDirectory)
                else root / candidate_name
            )
            counter += 1
        self._reserved_destinations.add(str(candidate))
        return candidate

    @staticmethod
    def _fit_name(stem: str, tail: str) -> str:
        """Shorten ``stem`` until ``stem + tail`` is one valid name component."""

        budget = MAX_OUTPUT_NAME_BYTES - len(os.fsencode(tail))
        while stem and len(os.fsencode(stem)) > budget:
            stem = stem[:-1]
        return f"{stem}{tail}"

    @staticmethod
    def _first_existing_path(paths) -> Path | None:
        if not isinstance(paths, list):
            return None
        for value in paths:
            path = Path(str(value)).expanduser()
            if path.is_file():
                return path
        return None

    def _markdown_path_for_asset(self, path: Path) -> str:
        style = self.template.get("assets", {}).get("pathStyle", "relative")
        absolute = (
            Path(os.path.abspath(path))
            if self._hosted_outputs
            else path.resolve()
        )
        if style == "absolute":
            raw = str(absolute)
        else:
            if self._hosted_outputs and self.output_path is None:
                raise ValueError(
                    "hosted relative asset paths require an explicit --output destination"
                )
            base = self.output_path.parent if self.output_path is not None else Path.cwd()
            raw = os.path.relpath(
                absolute,
                Path(os.path.abspath(base)) if self._hosted_outputs else base.resolve(),
            )
        return self._markdown_path(raw)

    @staticmethod
    def _markdown_path(value: str) -> str:
        return quote(value.replace(os.sep, "/"), safe="/._~-:")

    @staticmethod
    def _markdown_url(value: str) -> str:
        return quote(value.strip(), safe="/:?&=#%@+;,._~!$'*-[]")

    @staticmethod
    def _markdown_alt(value: str) -> str:
        return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace("\n", " ")

    @staticmethod
    def _is_token_attachment(attachment: dict) -> bool:
        return str(attachment.get("uti") or attachment.get("attachmentUti") or "").startswith(_INLINE_TOKEN_PREFIX)

    @staticmethod
    def _is_gallery_attachment(attachment: dict) -> bool:
        return str(attachment.get("uti") or "").casefold() == GALLERY_UTI

    @staticmethod
    def _attachment_key(attachment: dict) -> str:
        if attachment.get("identifier"):
            return f"uuid:{str(attachment['identifier']).casefold()}"
        if attachment.get("id") is not None:
            return f"id:{attachment['id']}"
        return f"object:{id(attachment)}"

    def _record_asset(self, path: Path) -> None:
        value = (
            os.path.abspath(os.path.expanduser(path))
            if self._hosted_outputs
            else str(path.expanduser().resolve())
        )
        if value not in self._asset_set:
            self._asset_set.add(value)
            self.assets.append(value)

    def _context(self, value: dict, **overrides) -> dict[str, str]:
        note = self._note or value
        tags = note.get("tags") or []
        if isinstance(tags, (list, tuple, set)):
            tags_value = ", ".join(str(item) for item in tags)
        else:
            tags_value = str(tags)
        color = value.get("color")
        if isinstance(color, dict):
            color_value = json.dumps(color, sort_keys=True, separators=(",", ":"))
        else:
            color_value = str(color or "")
        context: dict[str, Any] = {
            "content": overrides.pop("content", ""),
            "title": note.get("title") or "",
            "id": note.get("id") or "",
            "uuid": note.get("identifier") or note.get("uuid") or "",
            "folder": note.get("folder") or "",
            "account": note.get("account") or note.get("accountName") or "",
            "created": note.get("created") or "",
            "modified": note.get("modified") or "",
            "tags": tags_value,
            "index": overrides.pop("index", ""),
            "checked": str(bool(overrides.pop("checked", False))).lower(),
            "url": self._markdown_url(str(value.get("link") or value.get("url") or "")),
            "path": "",
            "alt": "",
            "caption": "",
            "filename": value.get("filename") or "",
            "kind": value.get("kind") or "",
            "uti": value.get("uti") or value.get("attachmentUti") or "",
            "color": color_value,
            "highlight": value.get("highlight") or "",
            "exportStem": self.export_stem,
        }
        context.update(overrides)
        return {key: str(item) for key, item in context.items()}

    def _apply_rule(self, rule_id: str, content: str, context: dict[str, str]) -> str:
        rule = self.template["rules"][rule_id]
        mode = rule["mode"]
        if mode == "omit":
            return ""
        if mode == "plain":
            return content
        if mode == "wrap":
            wrap_context = context | {"content": content}
            before_pattern, after_pattern = str(rule.get("before") or ""), str(rule.get("after") or "")
            self._charge_growth(
                _substituted_length(before_pattern, wrap_context) + _substituted_length(after_pattern, wrap_context)
            )
            before = self._substitute(before_pattern, wrap_context)
            after = self._substitute(after_pattern, wrap_context)
            if rule_id == "block.code":
                before, after = _widen_code_fence(before, after, content)
            return f"{before}{content}{after}"
        if mode == "linePrefix":
            prefix_pattern = str(rule.get("value") or "")
            prefix_context = context | {"content": content}
            self._charge_growth(_substituted_length(prefix_pattern, prefix_context) * (content.count("\n") + 1))
            prefix = self._substitute(prefix_pattern, prefix_context)
            return "\n".join(prefix + line for line in content.split("\n"))
        if mode == "pattern":
            pattern = str(rule.get("value") or "")
            pattern_context = context | {"content": content}
            self._charge_growth(_substituted_length(pattern, pattern_context) - len(content))
            return self._substitute(pattern, pattern_context)
        raise ValueError(f"Unsupported template rule mode: {mode}")

    def _charge_growth(self, added: int) -> None:
        """Count text a rule is about to add, and refuse the export before it passes the cap."""

        self._growth += max(0, added)
        if self._growth > MAX_TEMPLATE_GROWTH_CHARS:
            raise ValueError(
                f"template output grows past the {MAX_TEMPLATE_GROWTH_CHARS}-character limit; "
                "rules may not repeat {{content}} that many times"
            )

    @staticmethod
    def _substitute(pattern: str, context: dict[str, Any]) -> str:
        return _TOKEN_RE.sub(lambda match: str(context.get(match.group(1), "")), pattern)

    @staticmethod
    def _join_sections(parts: list[str], separator: str) -> str:
        return separator.join(part for part in parts if part)

    def _warn(
        self,
        code: str,
        message: str,
        *,
        attachment: dict | None = None,
        attachment_identifier: str | None = None,
    ) -> None:
        warning: dict[str, Any] = {"code": code, "message": message}
        note_id = self._note.get("id") or self._note.get("identifier")
        if note_id is not None:
            warning["noteId"] = note_id
        identifier = attachment_identifier or (attachment or {}).get("identifier")
        if identifier:
            warning["attachmentIdentifier"] = identifier
        self.warnings.append(warning)


def _substituted_length(pattern: str, context: dict[str, Any]) -> int:
    """Length of ``_substitute(pattern, context)``, computed without building the string."""

    length = len(pattern)
    for match in _TOKEN_RE.finditer(pattern):
        length += len(str(context.get(match.group(1), ""))) - len(match.group(0))
    return length

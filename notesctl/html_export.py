"""Standalone HTML export for Apple Notes note dicts (get_note-shaped)."""

from __future__ import annotations

import base64
import html
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

from . import paper, pencilkit, table_decode
from .drawing_svg import drawing_to_svg
from .notes_proto import (
    DIVIDER_UTI,
    GALLERY_UTI,
    TYPED_DIVIDER,
    blocks_with_breaks,
    bounded_paragraph_indent,
    merge_code_blocks,
)

MAX_EMBED_BYTES = 10 * 1024 * 1024  # ~10 MB guard for base64 embedding

UTI_MIME: dict[str, str] = {
    "public.png": "image/png",
    "public.jpeg": "image/jpeg",
    "public.heic": "image/heic",
    "public.tiff": "image/tiff",
    "public.mpeg-4": "video/mp4",
    "public.mpeg-4-audio": "audio/mp4",
    "com.apple.m4a-audio": "audio/mp4",
    "com.adobe.pdf": "application/pdf",
    "public.url": "text/html",
}

LIST_KINDS = frozenset({"bulleted", "dashed", "numbered", "checklist"})
# List kinds that nest inside one another by indent, each level with its own
# list element: a numbered step can hold bulleted details.
NESTED_LIST_TAGS = {"bulleted": ("ul", ""), "dashed": ("ul", " dashed"), "numbered": ("ol", "")}
HEADING_TAGS = {"title": "h1", "heading": "h2", "subheading": "h3"}
HIGHLIGHT_CLASSES = frozenset({"Purple", "Pink", "Orange", "Mint", "Blue"})
INLINE_TOKEN_PREFIX = "com.apple.notes.inlinetextattachment."


@dataclass(frozen=True)
class HTMLAsset:
    """One asset that a non-embedded HTML export must materialize.

    A sidecar resolver receives either ``source_path`` for an existing Notes
    asset or ``content`` for a generated drawing. It must return a portable,
    relative URL. The renderer validates that URL before adding it to HTML.
    """

    filename: str
    mime_type: str
    attachment_identifier: str | None = None
    source_path: Path | None = None
    content: bytes | None = None

    def __post_init__(self) -> None:
        if (self.source_path is None) == (self.content is None):
            raise ValueError("HTMLAsset requires exactly one source_path or content value")


HTMLAssetResolver = Callable[[HTMLAsset], str | None]


def render_note_html(
    note: dict,
    *,
    embed_assets: bool = True,
    title: str | None = None,
    store=None,
    asset_resolver: HTMLAssetResolver | None = None,
) -> str:
    """Render one note, optionally using ``store`` for native attachments.

    A non-embedded export renders assets only when ``asset_resolver`` returns a
    validated relative sidecar URL. It never references Notes source paths.
    """
    doc_title = title or note.get("title") or "Untitled"
    renderer = _HTMLRenderer(
        store=store,
        embed_assets=embed_assets,
        asset_resolver=asset_resolver,
    )
    body = renderer.render_note_body(note)
    return _wrap_document(doc_title, body, single=True)


def render_notes_html(
    notes: list[dict],
    *,
    embed_assets: bool = True,
    title: str = "NotesCTL export",
    store=None,
    asset_resolver: HTMLAssetResolver | None = None,
) -> str:
    """Render a note collection with the same asset contract as one note."""
    renderer = _HTMLRenderer(
        store=store,
        embed_assets=embed_assets,
        asset_resolver=asset_resolver,
    )
    parts: list[str] = []
    for index, note in enumerate(notes):
        if index:
            parts.append('<hr class="note-separator">')
        parts.append(renderer.render_note_article(note))
    return _wrap_document(title, "\n".join(parts), single=False)


_CONTENT_SECURITY_POLICY = "script-src 'none'; base-uri 'none'; form-action 'none'"


def _wrap_document(title: str, body_html: str, *, single: bool) -> str:
    safe_title = html.escape(title)
    body_class = "note-single" if single else "note-collection"
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        # Exports are static: no script may run, including in an embedded
        # data: frame, which inherits this policy.
        f'<meta http-equiv="Content-Security-Policy" content="{_CONTENT_SECURITY_POLICY}">\n'
        f"<title>{safe_title}</title>\n"
        f"<style>{_css()}</style>\n"
        "</head>\n"
        f'<body class="{body_class}">\n'
        f"{body_html}\n"
        "</body>\n"
        "</html>"
    )


def _block_kind(block: dict) -> str:
    kind = block.get("type") or block.get("style") or "body"
    if kind == "monospaced":
        return "code"
    if kind == "quote":
        return "quote"
    return str(kind)


def _block_style_attrs(block: dict) -> str:
    attrs: list[str] = []
    indent = bounded_paragraph_indent(block.get("indent"))
    if indent > 0:
        attrs.append(f'margin-left: {indent * 1.5}em')
    alignment = block.get("alignment")
    if alignment and alignment != "left":
        attrs.append(f"text-align: {html.escape(str(alignment))}")
    if not attrs:
        return ""
    return f' style="{"; ".join(attrs)}"'


class _HTMLRenderer:
    def __init__(
        self,
        *,
        store,
        embed_assets: bool,
        asset_resolver: HTMLAssetResolver | None,
    ) -> None:
        self.store = store
        self.embed_assets = embed_assets
        self.asset_resolver = asset_resolver
        self.note: dict = {}
        self.attachments: list[dict] = []
        self.attachment_by_identifier: dict[str, dict] = {}
        self.token_by_identifier: dict[str, dict] = {}
        self.placed: set[str] = set()
        self.rendered_card_urls: set[str] = set()

    def render_note_article(self, note: dict) -> str:
        meta_bits: list[str] = []
        if note.get("folder"):
            meta_bits.append(html.escape(str(note["folder"])))
        if note.get("modified"):
            meta_bits.append(html.escape(str(note["modified"])))
        meta = f'<p class="note-meta">{" · ".join(meta_bits)}</p>' if meta_bits else ""
        return (
            '<article class="note">\n'
            f"{meta}"
            f"{self.render_note_body(note)}\n"
            "</article>"
        )

    def render_note_body(self, note: dict) -> str:
        self._start_note(note)
        parts: list[str] = []
        blocks = note.get("blocks")
        if isinstance(blocks, list) and blocks:
            parts.append(self._render_blocks(blocks))
        elif note.get("markdown"):
            parts.append(_render_markdown_fallback(str(note["markdown"])))
        elif note.get("title"):
            parts.append(f"<p>{html.escape(str(note['title']))}</p>")

        trailing: list[str] = []
        for attachment in self._trailing_attachments():
            key = self._attachment_key(attachment)
            if key in self.placed or self._is_inline_token(attachment):
                continue
            rendered = self._render_attachment_once(attachment, inline=False)
            if rendered:
                trailing.append(rendered)
        if trailing:
            parts.extend(trailing)

        extra_cards = self._render_unmatched_link_cards()
        if extra_cards:
            parts.append(extra_cards)
        return "\n".join(part for part in parts if part)

    def _trailing_attachments(self) -> list[dict]:
        """Return unmatched roots in stable creation order.

        The Store loads attachment relationships newest-first. Numeric primary
        keys restore their creation order; roots without a numeric key retain
        their original relative order.
        """

        indexed = list(enumerate(self.attachments))

        def sort_key(item: tuple[int, dict]) -> tuple[int, int]:
            index, attachment = item
            attachment_id = attachment.get("id")
            if isinstance(attachment_id, int) and not isinstance(attachment_id, bool):
                return (0, attachment_id)
            if isinstance(attachment_id, str) and attachment_id.isdecimal():
                return (0, int(attachment_id))
            return (1, index)

        return [attachment for _index, attachment in sorted(indexed, key=sort_key)]

    def _start_note(self, note: dict) -> None:
        self.note = note
        self.attachments = [
            item for item in (note.get("attachments") or []) if isinstance(item, dict)
        ]
        flattened = self._flatten_attachments(self.attachments)
        self.attachment_by_identifier = {
            str(item.get("identifier")).casefold(): item
            for item in flattened
            if item.get("identifier")
        }
        self.token_by_identifier = {
            str(item.get("identifier")).casefold(): item
            for item in (note.get("tokenRuns") or [])
            if isinstance(item, dict) and item.get("identifier")
        }
        self.placed = set()
        self.rendered_card_urls = set()

    @classmethod
    def _flatten_attachments(cls, attachments: list[dict]) -> list[dict]:
        flattened: list[dict] = []
        stack = list(reversed(attachments))
        seen: set[int] = set()
        while stack:
            attachment = stack.pop()
            marker = id(attachment)
            if marker in seen:
                continue
            seen.add(marker)
            flattened.append(attachment)
            children = attachment.get("children")
            if isinstance(children, list):
                stack.extend(
                    reversed([child for child in children if isinstance(child, dict)])
                )
        return flattened

    def _render_blocks(self, blocks: list[dict]) -> str:
        out: list[str] = []
        # Notes keeps each code line as its own monospaced paragraph.
        blocks = merge_code_blocks([block for block in blocks if isinstance(block, dict)])
        rows = list(blocks_with_breaks(blocks))
        index = 0
        while index < len(rows):
            block, breaks, quote_continues = rows[index]
            index += 1
            if out:
                # Paragraph margins already show as one blank line.
                out.extend(['<p class="blank-line"><br></p>'] * (breaks - 2))
            kind = _block_kind(block)
            if kind in LIST_KINDS:
                group = [block]
                # A blank line ends a list, and Notes starts counting again.
                while index < len(rows) and rows[index][1] <= 1 and (
                    _block_kind(rows[index][0]) == kind
                    or (kind in NESTED_LIST_TAGS and _block_kind(rows[index][0]) in NESTED_LIST_TAGS)
                ):
                    group.append(rows[index][0])
                    index += 1
                out.append(self._render_list_group(kind, group))
                continue
            rendered = self._render_block(block)
            if quote_continues and out and out[-1].endswith("</blockquote>") and rendered.startswith("<blockquote>"):
                joined = "<br>" * breaks + rendered.removeprefix("<blockquote>")
                out[-1] = out[-1].removesuffix("</blockquote>") + joined
            else:
                out.append(rendered)
        return "\n".join(part for part in out if part)

    def _render_block(self, block: dict) -> str:
        standalone = self._render_standalone_attachment_block(block)
        if standalone is not None:
            return standalone

        kind = _block_kind(block)
        if kind == "body" and str(block.get("text") or "").strip() == TYPED_DIVIDER:
            return '<hr class="native-divider">'
        text = self._render_runs(block, inline=True)
        style = _block_style_attrs(block)
        is_quote = bool(block.get("blockQuote")) or kind == "quote"

        if kind in HEADING_TAGS:
            tag = HEADING_TAGS[kind]
            return f"<{tag}{style}>{text}</{tag}>"
        if kind == "code":
            inner = text or html.escape(str(block.get("text") or "").replace("\ufffc", ""))
            return f"<pre{style}><code>{inner}</code></pre>"
        if is_quote:
            return f"<blockquote{style}>{text or '<p></p>'}</blockquote>"
        return f"<p{style}>{text}</p>"

    def _render_standalone_attachment_block(self, block: dict) -> str | None:
        runs = block.get("runs")
        if not isinstance(runs, list) or not runs:
            return None
        marker: dict | None = None
        for run in runs:
            if not isinstance(run, dict):
                return None
            raw = str(run.get("text") or "")
            if self._is_proven_marker(run):
                if marker is not None:
                    return None
                marker = run
            elif raw.strip():
                return None
        if marker is None:
            return None
        block_text = str(block.get("text") or "")
        if block_text.replace("\ufffc", "").replace("[attachment]", "").strip():
            return None
        return self._render_marker(marker, inline=False)

    def _render_list_group(self, kind: str, items: list[dict]) -> str:
        if kind == "checklist":
            lis = []
            for item in items:
                checked = bool(item.get("checked"))
                state = " checked" if checked else ""
                text = self._render_runs(item, inline=True)
                lis.append(
                    f'<li class="checklist-item{state}">'
                    f'<span class="checkbox" aria-hidden="true"></span>'
                    f'<span class="checklist-text">{text}</span>'
                    "</li>"
                )
            return f'<ul class="checklist">{"".join(lis)}</ul>'

        # A deeper item opens a list inside the previous item, so each level
        # keeps its own list type and numbering. An indent with no parent
        # item is shown as a margin instead.
        parts: list[str] = []
        open_lists: list[tuple[int, str]] = []
        for item in items:
            item_kind = _block_kind(item)
            level = bounded_paragraph_indent(item.get("indent"))
            while open_lists and (
                open_lists[-1][0] > level
                or (open_lists[-1][0] == level and open_lists[-1][1] != item_kind)
            ):
                parts.append(f"</li></{NESTED_LIST_TAGS[open_lists.pop()[1]][0]}>")
            if open_lists and open_lists[-1][0] == level:
                parts.append("</li>")
            else:
                tag, css_class = NESTED_LIST_TAGS[item_kind]
                extra = level - (open_lists[-1][0] if open_lists else -1) - 1
                list_style = f' style="margin-left: {extra * 1.5}em"' if extra > 0 else ""
                start = item.get("listStart") if item_kind == "numbered" else None
                start_at = f' start="{start}"' if isinstance(start, int) and start > 1 else ""
                parts.append(f'<{tag} class="note-list{css_class}"{start_at}{list_style}>')
                open_lists.append((level, item_kind))
            parts.append(f"<li>{self._render_runs(item, inline=True)}")
        while open_lists:
            parts.append(f"</li></{NESTED_LIST_TAGS[open_lists.pop()[1]][0]}>")
        return "".join(parts)

    def _render_runs(self, block: dict, *, inline: bool) -> str:
        runs = block.get("runs")
        text = block.get("text") or ""
        if not isinstance(runs, list) or not runs:
            return html.escape(str(text).replace("\ufffc", ""))
        parts: list[str] = []
        for run in runs:
            if not isinstance(run, dict):
                continue
            if self._is_proven_marker(run):
                rendered = self._render_marker(run, inline=inline)
                if rendered:
                    parts.append(rendered)
                continue
            segment = html.escape(str(run.get("text") or "").replace("\ufffc", ""))
            if not segment:
                continue
            if _block_kind(block) != "code":
                segment = segment.replace("\n", "<br>")  # a soft line break
            parts.append(_wrap_run(segment, run))
        if parts:
            return "".join(parts)
        return html.escape(str(text).replace("\ufffc", "")) if "\ufffc" not in str(text) else ""

    @staticmethod
    def _is_proven_marker(run: dict) -> bool:
        if not run.get("attachmentMarker"):
            return False
        if str(run.get("text") or "") in {"[attachment]", "\ufffc"}:
            return True
        # A labeled inline token (``#tag``, ``@name``) keeps its marker flag and UTI.
        return str(run.get("attachmentUti") or "").startswith(INLINE_TOKEN_PREFIX)

    def _render_marker(self, run: dict, *, inline: bool) -> str:
        identifier = str(run.get("attachmentIdentifier") or "")
        uti = str(run.get("attachmentUti") or "")
        if uti == DIVIDER_UTI:
            return '<hr class="native-divider">'
        if uti.startswith(INLINE_TOKEN_PREFIX):
            if not identifier or identifier.casefold() not in self.token_by_identifier:
                return self._missing_attachment_placeholder(inline=inline)
            return self._render_inline_token(identifier, uti)
        if not identifier:
            return self._missing_attachment_placeholder(inline=inline)
        attachment = self.attachment_by_identifier.get(identifier.casefold())
        if attachment is None:
            return self._missing_attachment_placeholder(inline=inline)
        return self._render_attachment_once(attachment, inline=inline)

    @staticmethod
    def _missing_attachment_placeholder(*, inline: bool) -> str:
        """Keep an unresolved native attachment visible without naming it."""

        if inline:
            return '<span class="attachment unavailable inline">Attachment unavailable</span>'
        return (
            '<figure class="attachment unavailable">'
            "<figcaption>Attachment unavailable</figcaption>"
            "</figure>"
        )

    def _render_inline_token(self, identifier: str, uti: str) -> str:
        token = self.token_by_identifier.get(identifier.casefold(), {})
        # displayText is the store's reading: a note link's current title, not its stored text.
        display = str(token.get("displayText") or token.get("altText") or "")
        target = str(token.get("tokenContentIdentifier") or "")
        if uti.endswith(".hashtag") and not display and target:
            display = f"#{target.lstrip('#')}"
        elif not display and target and not uti.endswith(".link"):
            display = target
        escaped = html.escape(display)
        if uti.endswith(".link") and escaped and target:
            safe = _safe_href(target)
            if safe is not None:
                return f'<a href="{safe}" rel="noopener noreferrer">{escaped}</a>'
        return escaped

    @staticmethod
    def _attachment_key(attachment: dict) -> str:
        identifier = attachment.get("identifier")
        if identifier:
            return f"identifier:{str(identifier).casefold()}"
        attachment_id = attachment.get("id")
        if attachment_id is not None:
            return f"id:{attachment_id}"
        return f"object:{id(attachment)}"

    @staticmethod
    def _is_inline_token(attachment: dict) -> bool:
        return str(attachment.get("uti") or "").startswith(INLINE_TOKEN_PREFIX)

    @staticmethod
    def _is_gallery(attachment: dict) -> bool:
        return str(attachment.get("uti") or "").casefold() == GALLERY_UTI

    def _render_attachment_once(self, attachment: dict, *, inline: bool) -> str:
        key = self._attachment_key(attachment)
        if key in self.placed:
            return ""
        self.placed.add(key)
        if self._is_inline_token(attachment):
            return ""
        if self._is_gallery(attachment):
            return self._render_gallery(attachment, inline=inline)

        kind = str(attachment.get("kind") or "other").casefold()
        if kind == "table":
            return self._render_table(attachment)
        if kind == "drawing":
            return self._render_drawing(attachment, inline=inline)
        if kind == "url":
            return self._render_link_card_attachment(attachment)
        return self._render_media_attachment(attachment, inline=inline)

    def _render_gallery(self, attachment: dict, *, inline: bool) -> str:
        children = attachment.get("children")
        if not isinstance(children, list):
            return self._unavailable_attachment(attachment, label="Gallery")
        rendered: list[str] = []
        ordered = sorted(
            (child for child in children if isinstance(child, dict)),
            key=lambda child: int(child.get("id") or 0),
        )
        for child in ordered:
            output = self._render_attachment_once(child, inline=inline)
            if output:
                rendered.append(output)
        if not rendered:
            return self._unavailable_attachment(attachment, label="Gallery")
        wrapper = "span" if inline else "div"
        return f'<{wrapper} class="attachment gallery">{"".join(rendered)}</{wrapper}>'

    def _render_table(self, attachment: dict) -> str:
        blob = self._attachment_blob(attachment)
        decoded = table_decode.decode_table(blob)
        rows = decoded.get("rows") if isinstance(decoded, dict) else None
        if not isinstance(rows, list) or not rows:
            return self._unavailable_attachment(attachment, label="Table")
        column_count = max(
            (len(row) for row in rows if isinstance(row, list)),
            default=0,
        )
        if column_count <= 0:
            return self._unavailable_attachment(attachment, label="Table")

        normalized: list[list[object]] = []
        for raw_row in rows:
            row = list(raw_row) if isinstance(raw_row, list) else []
            row.extend([""] * (column_count - len(row)))
            normalized.append(row[:column_count])
        header = "".join(
            f'<th scope="col">{self._table_cell(cell)}</th>' for cell in normalized[0]
        )
        body_rows = "".join(
            "<tr>"
            + "".join(f"<td>{self._table_cell(cell)}</td>" for cell in row)
            + "</tr>"
            for row in normalized[1:]
        )
        body = f"<tbody>{body_rows}</tbody>" if body_rows else ""
        return (
            '<figure class="attachment table">'
            '<table class="native-table">'
            f"<thead><tr>{header}</tr></thead>{body}"
            "</table>"
            "</figure>"
        )

    @staticmethod
    def _table_cell(value: object) -> str:
        normalized = str(value).replace("\r\n", "\n").replace("\r", "\n")
        return "<br>".join(html.escape(line) for line in normalized.split("\n"))

    def _attachment_blob(self, attachment: dict) -> bytes | None:
        if self.store is None or not hasattr(self.store, "attachment_mergeable_data"):
            return None
        reference = attachment.get("id") or attachment.get("identifier")
        return self.store.attachment_mergeable_data(reference)

    def _render_drawing(self, attachment: dict, *, inline: bool) -> str:
        svg = self._decode_drawing_svg(attachment)
        alt = self._attachment_alt(attachment, fallback="Drawing")
        if svg:
            stem = Path(str(attachment.get("filename") or "")).stem
            filename = f"{stem or attachment.get('identifier') or 'drawing'}.svg"
            src = self._content_asset_src(
                svg.encode("utf-8"),
                filename=filename,
                mime_type="image/svg+xml",
                attachment=attachment,
            )
            if src is not None:
                return self._image_html(src, alt, kind="drawing", inline=inline)

        preview = self._existing_path([attachment.get("previewPath")])
        if preview is not None:
            src = self._path_asset_src(preview, attachment.get("uti"), attachment)
            if src is not None:
                return self._image_html(src, alt, kind="drawing", inline=inline)
        return self._unavailable_attachment(attachment, label=alt)

    def _decode_drawing_svg(self, attachment: dict) -> str | None:
        try:
            uti = str(attachment.get("uti") or "").casefold()
            if uti == "com.apple.paper":
                decoded = paper.decode_paper_attachment(self.store, attachment)
                return paper.paper_drawing_to_svg(decoded)
            blob = self._attachment_blob(attachment)
            if not blob:
                return None
            return drawing_to_svg(pencilkit.decode_blob(blob))
        except Exception:
            return None

    def _render_media_attachment(self, attachment: dict, *, inline: bool) -> str:
        source = self._attachment_source_path(attachment)
        if source is None:
            return self._unavailable_attachment(attachment)
        uti = str(attachment.get("uti") or "")
        kind = str(attachment.get("kind") or "other").casefold()
        src = self._path_asset_src(source, uti, attachment)
        if src is None:
            return self._unavailable_attachment(attachment)
        alt = self._attachment_alt(attachment, fallback=source.name)

        if kind == "image" or (kind == "scan" and _guess_mime(source, uti).startswith("image/")):
            return self._image_html(src, alt, kind=kind, inline=inline)
        if kind == "audio":
            mime = html.escape(_guess_mime(source, uti), quote=True)
            return (
                '<figure class="attachment audio">'
                f'<audio controls preload="metadata" src="{src}" type="{mime}"></audio>'
                "</figure>"
            )
        if kind in {"video", "scan"}:
            mime = html.escape(_guess_mime(source, uti), quote=True)
            if kind == "video":
                return (
                    '<figure class="attachment video">'
                    f'<video controls preload="metadata" src="{src}" type="{mime}"></video>'
                    "</figure>"
                )
        if kind in {"pdf", "scan"} and _is_pdf(source, uti):
            return (
                '<figure class="attachment pdf">'
                f'<iframe src="{src}" title="{alt}" class="pdf-frame"></iframe>'
                "</figure>"
            )
        wrapper = "span" if inline else "figure"
        # An embedded file downloads when clicked; it never opens as a page.
        download = (
            f' download="{html.escape(source.name, quote=True)}"'
            if src.startswith("data:")
            else ""
        )
        return (
            f'<{wrapper} class="attachment other">'
            f'<a href="{src}" class="file-link"{download}>{alt}</a>'
            f"</{wrapper}>"
        )

    def _attachment_source_path(self, attachment: dict) -> Path | None:
        asset_paths = attachment.get("assetPaths")
        if isinstance(asset_paths, list):
            return self._existing_path(asset_paths)
        return self._existing_path(attachment.get("paths"))

    @staticmethod
    def _existing_path(paths) -> Path | None:
        if not isinstance(paths, list):
            return None
        for raw in paths:
            if raw is None:
                continue
            path = Path(str(raw))
            if path.is_file():
                return path
        return None

    def _path_asset_src(self, path: Path, uti: str | None, attachment: dict) -> str | None:
        mime = _guess_mime(path, uti)
        if self.embed_assets:
            try:
                size = path.stat().st_size
                if size > MAX_EMBED_BYTES:
                    return None
                content = path.read_bytes()
            except OSError:
                return None
            return self._data_uri(content, mime)
        request = HTMLAsset(
            filename=path.name,
            mime_type=mime,
            attachment_identifier=self._attachment_identifier(attachment),
            source_path=path,
        )
        return self._resolve_sidecar(request)

    def _content_asset_src(
        self,
        content: bytes,
        *,
        filename: str,
        mime_type: str,
        attachment: dict,
    ) -> str | None:
        if self.embed_assets:
            if len(content) > MAX_EMBED_BYTES:
                return None
            return self._data_uri(content, mime_type)
        request = HTMLAsset(
            filename=filename,
            mime_type=mime_type,
            attachment_identifier=self._attachment_identifier(attachment),
            content=content,
        )
        return self._resolve_sidecar(request)

    @staticmethod
    def _data_uri(content: bytes, mime_type: str) -> str:
        encoded = base64.b64encode(content).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    def _resolve_sidecar(self, request: HTMLAsset) -> str | None:
        if self.asset_resolver is None:
            return None
        return self._portable_asset_url(self.asset_resolver(request))

    @staticmethod
    def _portable_asset_url(value: str | None) -> str | None:
        if not value or "\x00" in value or "\\" in value:
            return None
        parsed = urlparse(value)
        if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
            return None
        try:
            decoded_path = unquote(parsed.path, errors="strict")
        except (UnicodeError, ValueError):
            return None
        if (
            decoded_path.startswith("/")
            or "\\" in decoded_path
        ):
            return None
        return html.escape(value, quote=True)

    @staticmethod
    def _attachment_identifier(attachment: dict) -> str | None:
        value = attachment.get("identifier")
        return str(value) if value else None

    @staticmethod
    def _attachment_alt(attachment: dict, *, fallback: str) -> str:
        value = (
            attachment.get("filename")
            or attachment.get("title")
            or attachment.get("identifier")
            or fallback
        )
        label = str(value).replace("\x00", "")
        lowered = label.casefold()
        if lowered.startswith(("file:", "notesctl-output-capability:")):
            label = fallback
        elif Path(label).is_absolute():
            label = Path(label).name or fallback
        return html.escape(label, quote=True)

    @staticmethod
    def _image_html(src: str, alt: str, *, kind: str, inline: bool) -> str:
        wrapper = "span" if inline else "figure"
        inline_class = " inline" if inline else ""
        return (
            f'<{wrapper} class="attachment {html.escape(kind, quote=True)}{inline_class}">'
            f'<img src="{src}" alt="{alt}">'
            f"</{wrapper}>"
        )

    def _unavailable_attachment(self, attachment: dict, *, label: str | None = None) -> str:
        visible = label or self._attachment_alt(attachment, fallback="Attachment")
        return (
            '<figure class="attachment unavailable">'
            f"<figcaption>{visible} unavailable</figcaption>"
            "</figure>"
        )

    def _render_link_card_attachment(self, attachment: dict) -> str:
        url = str(attachment.get("url") or "")
        if url:
            self.rendered_card_urls.add(url)
        preview = self._existing_path([attachment.get("previewPath")])
        return self._link_card_html(
            url,
            attachment.get("title") or attachment.get("filename"),
            preview,
            attachment,
        )

    def _render_unmatched_link_cards(self) -> str:
        cards: list[str] = []
        for link in self.note.get("links") or []:
            if not isinstance(link, dict) or link.get("kind") != "card":
                continue
            url = str(link.get("url") or "")
            if not url or url in self.rendered_card_urls:
                continue
            self.rendered_card_urls.add(url)
            preview = self._existing_path([link.get("previewPath")])
            cards.append(self._link_card_html(url, link.get("title"), preview, link))
        return "\n".join(cards)

    def _link_card_html(
        self,
        url: str,
        title: object,
        preview_path: Path | None,
        attachment: dict,
    ) -> str:
        safe_url = _safe_href(url)
        display_title = html.escape(str(title or _extract_domain(url)))
        domain = html.escape(_extract_domain(url))
        thumb = ""
        if preview_path is not None:
            src = self._path_asset_src(preview_path, "public.png", attachment)
            if src is not None:
                thumb = f'<div class="link-card-thumb"><img src="{src}" alt=""></div>'
        body = (
            f"{thumb}"
            '<div class="link-card-body">'
            f'<div class="link-card-title">{display_title}</div>'
            f'<div class="link-card-domain">{domain}</div>'
            "</div>"
        )
        if safe_url is None:
            return f'<div class="link-card">{body}</div>'
        return f'<a class="link-card" href="{safe_url}" rel="noopener noreferrer">{body}</a>'


def _wrap_run(segment: str, run: dict) -> str:
    if run.get("superscript") == 1:
        segment = f"<sup>{segment}</sup>"
    elif run.get("superscript") == -1:
        segment = f"<sub>{segment}</sub>"

    color = run.get("color")
    if color and isinstance(color, str) and color.startswith("#"):
        segment = f'<span style="color: {html.escape(color)}">{segment}</span>'

    highlight = run.get("highlight")
    if highlight and highlight in HIGHLIGHT_CLASSES:
        segment = f'<mark class="hl-{highlight}">{segment}</mark>'

    if run.get("strike") or run.get("strikethrough"):
        segment = f"<s>{segment}</s>"
    if run.get("underline") or run.get("underlined"):
        segment = f"<u>{segment}</u>"
    if run.get("italic"):
        segment = f"<em>{segment}</em>"
    if run.get("bold"):
        segment = f"<strong>{segment}</strong>"

    link = run.get("link")
    if link:
        safe = _safe_href(str(link))
        if safe is not None:
            segment = f'<a href="{safe}" rel="noopener noreferrer">{segment}</a>'

    return segment


_SAFE_URL_SCHEMES = {"http", "https", "mailto", "applenotes", "tel", "ftp", "x-coredata"}


def _safe_href(url: str) -> str | None:
    """Return an escaped href only for safe schemes; None for dangerous ones.

    Blocks javascript:, data:, vbscript:, etc. so exported HTML opened from
    file:// cannot execute injected script from untrusted note content.
    """
    stripped = url.strip()
    scheme = ""
    if ":" in stripped:
        scheme = stripped.split(":", 1)[0].strip().lower()
    # Relative/anchor/scheme-less links are safe; absolute ones must be allowlisted.
    if scheme and scheme not in _SAFE_URL_SCHEMES:
        return None
    return html.escape(stripped, quote=True)


def _render_markdown_fallback(markdown: str) -> str:
    escaped = html.escape(markdown.replace("\r\n", "\n").replace("\r", "\n"))
    paragraphs = re.split(r"\n\s*\n", escaped)
    parts = []
    for para in paragraphs:
        stripped = para.strip()
        if not stripped:
            continue
        inner = stripped.replace("\n", "<br>\n")
        parts.append(f"<p>{inner}</p>")
    if parts:
        return "\n".join(parts)
    return f'<pre class="markdown-fallback">{escaped}</pre>'


def _is_pdf(path: Path, uti: str | None) -> bool:
    """Whether a file may be shown in a frame: both its type and its name say PDF.

    The type sets a data: URL's MIME type; the name decides how a browser opens
    a sidecar copy. A file named ``.html`` would otherwise run as a web page.
    """

    return (
        _guess_mime(path, uti) == "application/pdf"
        and mimetypes.guess_type(path.name)[0] == "application/pdf"
    )


def _guess_mime(path: Path, uti: str | None) -> str:
    if uti:
        mapped = UTI_MIME.get(uti.casefold() if uti.isascii() else uti)
        if not mapped:
            mapped = UTI_MIME.get(uti)
        if mapped:
            return mapped
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _extract_domain(url: str) -> str:
    try:
        parsed = urlparse(url)
        host = parsed.netloc or parsed.path
        if host.startswith("www."):
            host = host[4:]
        return host or url
    except Exception:
        return url


def _css() -> str:
    return """
:root {
  --notes-yellow: #FDB515;
  --notes-yellow-deep: #F5A800;
  --notes-yellow-light: #FFCF3F;
  --text: #1c1c1e;
  --text-muted: #6c6c70;
  --bg: #fffef8;
  --card-bg: #ffffff;
  --border: #e5e5ea;
  --blockquote-border: var(--notes-yellow);
  --link: #007aff;
}
@media (prefers-color-scheme: dark) {
  :root {
    --text: #f2f2f7;
    --text-muted: #98989d;
    --bg: #1c1c1e;
    --card-bg: #2c2c2e;
    --border: #3a3a3c;
    --link: #64b5ff;
  }
  mark.hl-Purple { background: #5e3d7a; color: #f2f2f7; }
  mark.hl-Pink { background: #7a3d5e; color: #f2f2f7; }
  mark.hl-Orange { background: #7a4d1a; color: #f2f2f7; }
  mark.hl-Mint { background: #1a5e4a; color: #f2f2f7; }
  mark.hl-Blue { background: #1a3d7a; color: #f2f2f7; }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 2rem 1.25rem;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", ui-sans-serif, system-ui, sans-serif;
  font-size: 17px;
  line-height: 1.5;
  color: var(--text);
  background: var(--bg);
}
.note-single, .note-collection {
  max-width: 720px;
  margin: 0 auto;
}
.note-meta {
  margin: 0 0 1rem;
  font-size: 0.85rem;
  color: var(--text-muted);
}
h1, h2, h3 { margin: 1.25rem 0 0.5rem; line-height: 1.25; }
h1 { font-size: 1.75rem; font-weight: 700; }
h2 { font-size: 1.35rem; font-weight: 600; }
h3 { font-size: 1.15rem; font-weight: 600; }
p { margin: 0.5rem 0; }
.blank-line { margin: 0; }
blockquote {
  margin: 0.75rem 0;
  padding: 0.25rem 0 0.25rem 1rem;
  border-left: 4px solid var(--blockquote-border);
  color: var(--text-muted);
}
pre {
  margin: 0.75rem 0;
  padding: 0.75rem 1rem;
  overflow-x: auto;
  border-radius: 8px;
  background: var(--card-bg);
  border: 1px solid var(--border);
}
code { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 0.9em; }
a { color: var(--link); }
ul.note-list, ul.checklist { margin: 0.5rem 0; padding-left: 1.5rem; }
ul.note-list.dashed { list-style-type: "– "; }
ul.checklist { list-style: none; padding-left: 0; }
.checklist-item { display: flex; align-items: flex-start; gap: 0.5rem; margin: 0.35rem 0; }
.checkbox {
  flex-shrink: 0;
  width: 1.1em;
  height: 1.1em;
  margin-top: 0.2em;
  border: 2px solid var(--notes-yellow-deep);
  border-radius: 4px;
  background: transparent;
}
.checklist-item.checked .checkbox {
  background: var(--notes-yellow);
  border-color: var(--notes-yellow-deep);
  box-shadow: inset 0 0 0 2px var(--card-bg);
}
mark.hl-Purple { background: #e8d4f8; }
mark.hl-Pink { background: #ffd6e8; }
mark.hl-Orange { background: #ffe4c4; }
mark.hl-Mint { background: #c8f0e0; }
mark.hl-Blue { background: #cce0ff; }
.attachment { margin: 1rem 0; }
.attachment.inline { display: inline; margin: 0 0.25rem; }
.attachment img, .attachment video { max-width: 100%; height: auto; border-radius: 8px; }
.attachment audio { width: 100%; }
.attachment.unavailable { color: var(--text-muted); }
.native-table { width: 100%; border-collapse: collapse; background: var(--card-bg); }
.native-table th, .native-table td { padding: 0.5rem 0.65rem; border: 1px solid var(--border); text-align: left; vertical-align: top; }
.native-table th { font-weight: 600; }
.native-divider { margin: 1rem 0; border: 0; border-top: 1px solid var(--border); }
.pdf-frame { width: 100%; min-height: 480px; border: 1px solid var(--border); border-radius: 8px; }
.link-card {
  display: flex;
  flex-direction: column;
  margin: 1rem 0;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  text-decoration: none;
  color: inherit;
  background: var(--card-bg);
  box-shadow: 0 1px 3px rgba(0,0,0,0.06);
  transition: border-color 0.15s;
}
.link-card:hover { border-color: var(--notes-yellow); }
.link-card-thumb img { display: block; width: 100%; max-height: 200px; object-fit: cover; }
.link-card-body { padding: 0.75rem 1rem; border-top: 3px solid var(--notes-yellow); }
.link-card-title { font-weight: 600; margin-bottom: 0.2rem; }
.link-card-domain { font-size: 0.85rem; color: var(--text-muted); }
.note-separator {
  margin: 2.5rem 0;
  border: none;
  border-top: 2px solid var(--notes-yellow-deep);
  opacity: 0.5;
}
.markdown-fallback {
  white-space: pre-wrap;
  word-break: break-word;
  padding: 1rem;
  border-radius: 8px;
  background: var(--card-bg);
  border: 1px solid var(--border);
}
"""

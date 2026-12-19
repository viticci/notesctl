"""Minimal, dependency-free Markdown -> HTML for the public write path.

Notes.app's AppleScript `body` accepts an HTML fragment and renders headings,
bold/italic, lists, links, and paragraphs as native rich text. This converter
covers that subset; it is intentionally small and predictable, not a full
CommonMark engine.
"""

from __future__ import annotations

import html
import re

from .url_policy import validate_note_url

_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
# Whichever starts first wins, as in CommonMark. A destination may hold one
# level of balanced parentheses (``.../wiki/Mercury_(planet)``). An image,
# ``![alt](url)``, becomes a link labeled with its alt text: Notes should not
# fetch remote images, and the ``!`` must not survive as literal text. A label
# holds no ``[``, so a long run of ``[`` is scanned once, not once per bracket.
_CODE_OR_LINK = re.compile(
    r"`(?P<code>[^`]+)`"
    r"|!?\[(?P<label>[^\[\]]+)\]\((?P<url>(?:[^()]|\([^()]*\))+)\)"
)
_HELD = re.compile(r"\x00(\d+)\x00")
_STRIKE = re.compile(r"~~(.+?)~~")
# A CommonMark fence: up to three spaces, then three or more backticks or
# tildes. A backtick fence's info string may not contain a backtick.
_FENCE_OPEN = re.compile(r"^( {0,3})(`{3,}(?=[^`]*$)|~{3,})")


def strip_matching_leading_h1(markdown: str, title: str) -> str:
    """Remove an exact leading ``# title`` that Notes will add separately.

    Matching is deliberately case-sensitive and whitespace-sensitive. This only
    removes the first line and one optional blank separator line; callers decide
    whether the operation is appropriate for their write mode.
    """
    first_line = re.match(r"([^\r\n]*)(\r\n|\r|\n|$)", markdown)
    if first_line is None or first_line.group(1) != f"# {title}":
        return markdown

    remainder = markdown[first_line.end() :]
    blank_line = re.match(r"\r\n|\r|\n", remainder)
    if blank_line:
        remainder = remainder[blank_line.end() :]
    return remainder


def _inline(text: str) -> str:
    # Code spans and links are held out while the rest is escaped and given
    # emphasis, so a URL is escaped exactly once and neither a URL nor code
    # text can grow <b>, <i>, or <s> tags. NUL marks the held places.
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        if match.group("code") is not None:
            fragment = f"<code>{html.escape(match.group('code'))}</code>"
        else:
            url = match.group("url")
            try:
                validate_note_url(url)
            except ValueError:
                # A scheme notes may not link to (shortcuts:, smb:, javascript:, a
                # relative path) stays visible as plain text, never clickable.
                fragment = f"{_inline(match.group('label'))} ({html.escape(url)})"
            else:
                fragment = f'<a href="{html.escape(url, quote=True)}">{_inline(match.group("label"))}</a>'
        held.append(fragment)
        return f"\x00{len(held) - 1}\x00"

    text = _CODE_OR_LINK.sub(hold, text.replace("\x00", "\ufffd"))
    text = html.escape(text)
    text = _BOLD.sub(r"<b>\1</b>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    text = _ITALIC.sub(r"<i>\1</i>", text)
    return _HELD.sub(lambda match: held[int(match.group(1))], text)


def markdown_to_html(markdown: str) -> str:
    """Convert a Markdown string into an HTML fragment for Notes.

    Fenced code blocks stay literal: their lines are escaped into one ``<pre>``
    and never read as headings, lists, or emphasis.
    """
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        # A final newline ends the last line; it does not start another one.
        lines.pop()
    out: list[str] = []
    list_type: str | None = None  # "ul" | "ol"
    fence: tuple[str, int, int] | None = None  # marker, length, indent
    code: list[str] = []

    def close_list() -> None:
        nonlocal list_type
        if list_type:
            out.append(f"</{list_type}>")
            list_type = None

    def close_code() -> None:
        # <br> rather than raw newlines, so the line breaks survive however
        # Notes treats whitespace inside <pre>. NUL never reaches Notes, as in
        # _inline.
        escaped = (html.escape(item.replace("\x00", "\ufffd")) for item in code)
        out.append(f"<pre>{'<br>'.join(escaped)}</pre>")
        code.clear()

    for raw in lines:
        if fence is not None:
            marker, length, indent = fence
            leading = len(raw) - len(raw.lstrip(" "))
            closing = raw[leading:].rstrip(" \t")
            if leading <= 3 and len(closing) >= length and closing == marker * len(closing):
                close_code()
                fence = None
            else:
                # CommonMark removes up to the opening fence's indentation.
                code.append(raw[min(indent, leading) :])
            continue
        opening = _FENCE_OPEN.match(raw)
        if opening:
            close_list()
            fence = (opening.group(2)[0], len(opening.group(2)), len(opening.group(1)))
            continue

        line = raw.rstrip()
        if not line.strip():
            close_list()
            continue

        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            close_list()
            level = min(len(heading.group(1)), 6)
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            continue

        checklist = re.match(r"^\s*[-*]\s+\[( |x|X)\]\s+(.*)$", line)
        if checklist:
            if list_type != "ul":
                close_list()
                out.append("<ul>")
                list_type = "ul"
            box = "\u2611 " if checklist.group(1).lower() == "x" else "\u2610 "
            out.append(f"<li>{box}{_inline(checklist.group(2))}</li>")
            continue

        bullet = re.match(r"^\s*[-*+]\s+(.*)$", line)
        if bullet:
            if list_type != "ul":
                close_list()
                out.append("<ul>")
                list_type = "ul"
            out.append(f"<li>{_inline(bullet.group(1))}</li>")
            continue

        numbered = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        if numbered:
            if list_type != "ol":
                close_list()
                out.append("<ol>")
                list_type = "ol"
            out.append(f"<li>{_inline(numbered.group(1))}</li>")
            continue

        quote = re.match(r"^>\s?(.*)$", line)
        if quote:
            close_list()
            out.append(f"<blockquote>{_inline(quote.group(1))}</blockquote>")
            continue

        close_list()
        out.append(f"<p>{_inline(line)}</p>")

    if fence is not None:
        # An unclosed fence runs to the end of the document.
        close_code()
    close_list()
    return "".join(out)

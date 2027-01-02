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
# The marks Markdown export writes for formats Markdown has no syntax for, as they
# read after HTML escaping. The rule for "==" is CommonMark's for emphasis: it
# opens before a word and closes after one, so "a == b" stays text. So does code
# such as "a==1&&b==2": two marks inside words pair only around part of a word, with
# no space or operator, and a mark before a quote or bracket ("b=='x'") counts as
# inside. Export writes <mark> for a highlight like that. After a backslash a mark is text.
_UNDERLINE = re.compile(r"(?<!\\)&lt;u&gt;((?:(?!&lt;u&gt;).)+?)&lt;/u&gt;")
_RAISED_LOWERED_OR_MARKED = re.compile(r"(?<!\\)&lt;(su[pb]|mark)&gt;((?:(?!&lt;(?:su[pb]|mark)&gt;).)+?)&lt;/\1&gt;")
_HIGHLIGHT = re.compile(
    r"(?:(?<![\w=\\])==(?=[^\s=])|(?<=\w)==(?=[\w*_~<])"
    r"(?=(?:&(?:lt|gt|quot|\#x27);|[^\s&|,;?()])+==|(?:(?!==).)+==(?!\w|&quot;|&\#x27;|[-(\[{$@“‘])))"
    r"((?:(?!==).)+)(?:(?<=[^\s=])==(?![\w=])|(?<=[\w*_~>])==(?=\w))"
)
_LIST_ITEM = re.compile(r"^(\s*)(?:([-*+])|(\d+)([.)]))\s+(.*)$")
_TASK = re.compile(r"^\[( |x|X)\]\s+(.*)$")
_TABLE_RULE_CELL = re.compile(r":?-+:?")
_RULE = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}")

# Notes' Shift-Return. Notes keeps this character from <p> and <blockquote>;
# a <br> can become a new paragraph there.
_SOFT_BREAK = "\u2028"
# What a plain newline inside a paragraph becomes. None starts a new paragraph.
_LINE_BREAKS = {"space": " ", "soft": _SOFT_BREAK, "paragraph": None}

# The same texts as the private importer in notesctl-private.m.
IMAGE_WARNING = "Images were not imported; each became its description, linked if the address allows it."
ALIGNMENT_WARNING = "Table column alignment was not kept."
FORMAT_WARNING = "Highlights, superscript, and subscript became plain text. Use --private to keep them."
START_WARNING = "A numbered list that starts at another number starts at 1. Use --private to keep its numbers."
TASK_WARNING = "Task items became plain rows with \u2610 or \u2611. Use --private for real checklists."


def markdown_below_title(markdown: str, title: str) -> str:
    """The Markdown that goes under a new note's title, after one blank line.

    An exact leading ``# title`` is dropped, because Notes adds the title
    separately, and every blank line under it stays. Matching is deliberately
    case-sensitive and whitespace-sensitive.
    """
    first_line = re.match(r"([^\r\n]*)(\r\n|\r|\n|$)", markdown)
    has_title = first_line is not None and first_line.group(1) == f"# {title}"
    if has_title:
        markdown = markdown[first_line.end() :]
    blank = re.match(r"(?:[ \t]*(?:\r\n|\r|\n))*", markdown).group()
    body = markdown[len(blank) :]
    lines = max(1, len(blank.splitlines())) if has_title else 1
    return "\n" * lines + body if body.strip() else ""


def _inline(text: str) -> str:
    # Code spans and links are held out while the rest is escaped and given
    # emphasis, so a URL is escaped exactly once and neither a URL nor code
    # text can grow <b>, <i>, or <s> tags. NUL marks the held places.
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        if match.group("code") is not None:
            fragment = f"<code>{html.escape(match.group('code').replace(_SOFT_BREAK, ' '))}</code>"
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
    text = _UNDERLINE.sub(r"<u>\1</u>", text)
    text = _RAISED_LOWERED_OR_MARKED.sub(r"\2", _HIGHLIGHT.sub(r"\1", text))
    text = _BOLD.sub(r"<b>\1</b>", text)
    text = _STRIKE.sub(r"<s>\1</s>", text)
    text = _ITALIC.sub(r"<i>\1</i>", text)
    return _HELD.sub(lambda match: held[int(match.group(1))], text)


def _table_cells(line: str) -> list[str]:
    """Split a table row on its unescaped pipes."""
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", row)]


def _without_hard_break(text: str, raw: str) -> str | None:
    """``text`` without the CommonMark hard break that ends its source line ``raw``, or None.

    A hard break is two or more spaces, or a backslash that is not escaped.
    """
    if raw.endswith("  "):
        return text
    if (len(raw) - len(raw.rstrip("\\"))) % 2:
        return text[:-1].rstrip()
    return None


def markdown_to_html(markdown: str, warnings: list[str] | None = None, line_breaks: str | None = None) -> str:
    """Convert a Markdown string into an HTML fragment for Notes.

    Fenced code blocks stay literal: their lines are escaped into one ``<pre>``
    and never read as headings, lists, or emphasis. Notes adds no space around
    paragraphs, so every blank line stays. Only those inside a list go, because
    they would restart its numbering. ``warnings`` collects what Notes cannot
    hold, once each. ``line_breaks``, a key of ``_LINE_BREAKS``, says what a
    plain newline inside a paragraph becomes; each line is its own paragraph
    by default. A hard break is always a soft line break.
    """
    plain_break = _LINE_BREAKS[line_breaks or "paragraph"]

    def warn(message: str) -> None:
        if warnings is not None and message not in warnings:
            warnings.append(message)

    def inline(text: str) -> str:
        if "![" in text and any(match[0].startswith("!") for match in _CODE_OR_LINK.finditer(text)):
            warn(IMAGE_WARNING)
        prose = html.escape(_CODE_OR_LINK.sub(lambda match: match["label"] or "", text))
        if _HIGHLIGHT.search(prose) or _RAISED_LOWERED_OR_MARKED.search(prose):
            warn(FORMAT_WARNING)
        return _inline(text)

    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[-1] == "":
        # A final newline ends the last line; it does not start another one.
        lines.pop()
    out: list[str] = []
    # Open lists, outermost first: indent, "ul" | "ol", and marker. As in
    # CommonMark, another marker starts another list.
    lists: list[tuple[int, str, str]] = []
    fence: tuple[str, int, int] | None = None  # marker, length, indent
    code: list[str] = []

    def space() -> None:
        """Keep the blank lines above the block that starts at ``index``."""
        above = index - 1
        while above >= 0 and not lines[above].strip():
            out.append("<div><br></div>")
            above -= 1

    def close_list(keep: int = 0) -> None:
        while len(lists) > keep:
            out.append(f"</li></{lists.pop()[1]}>")

    def add_item(indent: int, tag: str, marker: str, content: str) -> bool:
        """Add a list row. True when it starts a list."""
        while len(lists) > 1 and indent < lists[-1][0]:
            close_list(len(lists) - 1)
        if lists and indent < lists[-1][0] + 2:  # a sibling, not a nested item
            if lists[-1][2] == marker:
                out.append(f"</li><li>{content}")
                return False
            close_list(len(lists) - 1)
        if not lists:
            space()
        lists.append((indent, tag, marker))
        out.append(f"<{tag}><li>{content}")
        return True

    def close_code() -> None:
        # <br> rather than raw newlines, so the line breaks survive however
        # Notes treats whitespace inside <pre>. NUL never reaches Notes, as in
        # _inline.
        escaped = (html.escape(item.replace("\x00", "\ufffd")) for item in code)
        out.append(f"<pre>{'<br>'.join(escaped)}</pre>")
        code.clear()

    # The paragraph being read, converted whole so that formatting can span its
    # lines: its tag, the index of its last line, and its text in pieces.
    paragraph_tag, paragraph_end = "", -1
    paragraph: list[str] = []

    def close_paragraph() -> None:
        if paragraph:
            out.append(f"<{paragraph_tag}>{inline(''.join(paragraph))}</{paragraph_tag}>")
            paragraph.clear()

    def add_line(tag: str, text: str) -> None:
        nonlocal paragraph_tag, paragraph_end
        # An empty quoted line and a rule such as "---" stand alone.
        alone = not text.strip() or bool(_RULE.fullmatch(text))
        if paragraph and not alone and (tag, index) == (paragraph_tag, paragraph_end + 1):
            before = _without_hard_break(paragraph[-1], lines[index - 1])
            joint = plain_break if before is None else _SOFT_BREAK
            if joint is not None:
                paragraph[-1] = (paragraph[-1] if before is None else before) + joint
                paragraph.append(text.lstrip())
                paragraph_end = index
                return
        close_paragraph()
        close_list()
        space()
        if alone:
            out.append(f"<{tag}>{inline(text)}</{tag}>")
            return
        paragraph_tag, paragraph_end = tag, index
        paragraph.append(text)

    table_end = 0
    for index, raw in enumerate(lines):
        if index < table_end:
            continue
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
            close_paragraph()
            close_list()
            space()
            fence = (opening.group(2)[0], len(opening.group(2)), len(opening.group(1)))
            continue

        line = raw.rstrip()
        if not line.strip():
            continue  # a list goes on after a blank line, until other text

        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            close_paragraph()
            close_list()
            space()
            level = min(len(heading.group(1)), 6)
            out.append(f"<h{level}>{inline(heading.group(2))}</h{level}>")
            continue

        item = _LIST_ITEM.match(line)
        if item:
            close_paragraph()
            content = item[5]
            task = _TASK.match(content) if item[2] else None
            if task:
                warn(TASK_WARNING)
                content = ("\u2610 " if task[1] == " " else "\u2611 ") + task[2]
            indent, tag, marker = len(item[1].expandtabs(4)), "ul" if item[2] else "ol", item[2] or item[4]
            if add_item(indent, tag, marker, inline(content)) and tag == "ol" and int(item[3]) > 1:
                warn(START_WARNING)
            continue

        rule = _table_cells(lines[index + 1]) if "|" in line and index + 1 < len(lines) else []
        if len(rule) == len(_table_cells(line)) and all(map(_TABLE_RULE_CELL.fullmatch, rule)):
            close_paragraph()
            close_list()
            space()
            table_end = index + 2
            while table_end < len(lines) and "|" in lines[table_end]:
                table_end += 1
            rows = [_table_cells(row) for row in (line, *lines[index + 2 : table_end])]
            width = max(map(len, rows))
            out.append("<table>")
            for row in rows:
                cells = "".join(f"<td>{inline(cell)}</td>" for cell in row + [""] * (width - len(row)))
                out.append(f"<tr>{cells}</tr>")
            out.append("</table>")
            if any(cell.endswith(":") for cell in rule):
                warn(ALIGNMENT_WARNING)
            continue

        quote = re.match(r"^>\s?(.*)$", line)
        if quote:
            add_line("blockquote", quote.group(1))
            continue

        if lists and line[0].isspace():  # more text for the open list item
            previous = lines[index - 1]
            out.append(("<br>" if not previous.strip() or previous.endswith("  ") else " ") + inline(line.strip()))
            continue

        add_line("p", line)

    if fence is not None:
        # An unclosed fence runs to the end of the document.
        close_code()
    close_paragraph()
    close_list()
    return "".join(out)

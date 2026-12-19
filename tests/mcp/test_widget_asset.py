"""Widget asset: packaged, self-contained, under the size cap, and speaking the Apps protocol."""

from __future__ import annotations

import hashlib
import html.parser
import re
from importlib.resources import files
from pathlib import Path

from notesctl.mcp import apps_metadata as apps

ROOT = Path(__file__).resolve().parents[2]
WIDGET = ROOT / "notesctl" / "mcp_assets" / "notesctl-widget.html"
MAX_WIDGET_BYTES = 200 * 1024


class _AssetTagParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.external: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.external.append(values["src"] or "")
        if tag == "link" and values.get("rel") == "stylesheet":
            self.external.append(values.get("href") or "")
        if tag == "iframe":
            self.external.append(values.get("src") or "")


def test_widget_is_packaged_and_its_hash_is_pinned() -> None:
    packaged = files("notesctl").joinpath("mcp_assets", "notesctl-widget.html").read_bytes()
    on_disk = WIDGET.read_bytes()
    assert packaged == on_disk
    assert apps.widget_sha256() == hashlib.sha256(on_disk).hexdigest()
    assert apps.widget_html() == on_disk.decode("utf-8")
    assert len(on_disk) <= MAX_WIDGET_BYTES


def test_widget_is_a_single_self_contained_html_app() -> None:
    widget = WIDGET.read_text(encoding="utf-8")
    parser = _AssetTagParser()
    parser.feed(widget)
    assert widget.startswith("<!DOCTYPE html>")
    assert not parser.external
    assert re.search(r"\bfetch\s*\(", widget) is None
    assert re.search(r"\bXMLHttpRequest\s*\(", widget) is None
    assert re.search(r"\bnew\s+WebSocket\s*\(", widget) is None
    assert not re.search(r"""\b(src|href)\s*=\s*["']https?:""", widget)


def test_widget_speaks_the_apps_protocol_and_reads_notesctl_hints() -> None:
    widget = WIDGET.read_text(encoding="utf-8")
    for token in (
        '"2026-01-26"',
        '"ui/initialize"',
        '"ui/notifications/initialized"',
        '"ui/notifications/tool-input"',
        '"ui/notifications/tool-result"',
        '"ui/notifications/tool-cancelled"',
        '"ui/notifications/host-context-changed"',
        '"ui/notifications/size-changed"',
        '"ui/resource-teardown"',
        '"ui/open-link"',
        '"tools/call"',
        "event.source !== window.parent",
        "net.macstories.notesctl/ui",
        "applenotes:",
    ):
        assert token in widget, token


def test_the_widgets_built_in_note_table_matches_the_servers() -> None:
    # Claude Desktop does not pass a result's hints to the widget, so the widget
    # carries its own copy of the note table. The two must list the same columns.
    source = WIDGET.read_text(encoding="utf-8")
    block = source[source.index("const DEFAULT_NOTE_TABLE = {") :]
    block = block[: block.index("hiddenColumns")]
    built_in = []
    for line in re.findall(r"\{ key: .*? \}", block):
        column = {"key": re.search(r'key: "([^"]+)"', line).group(1), "title": re.search(r'title: "([^"]+)"', line).group(1)}
        for name in ("derive", "unit", "trueLabel", "subtitleKey"):
            found = re.search(rf'{name}: "([^"]+)"', line)
            if found:
                column[name] = found.group(1)
        for flag in ("primary", "hideWhenUniform"):
            if f"{flag}: true" in line:
                column[flag] = True
        built_in.append(column)

    served = [
        {name: value for name, value in column.items() if name != "sourceKey"}
        for column in apps.NOTE_TABLE["columns"]
    ]
    assert built_in == served

"""MCP Apps widget protocol contract. Skipped when Chrome is absent."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

import pytest

from notesctl.mcp.ui_actions import actions_for_tool

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "mcp" / "widget" / "harness.html"
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

pytestmark = pytest.mark.mcp_widget


# The harness sets data-state on #assertions once it has a verdict.
_VERDICT = re.compile(r"<output\b[^>]*\bid=\"assertions\"[^>]*\bdata-state=")


def _render_harness(**query: object) -> str:
    url = HARNESS.as_uri() + "?" + urllib.parse.urlencode(query)
    with tempfile.TemporaryDirectory(prefix="notesctl-widget-chrome-") as scratch:
        dump = Path(scratch) / "dom.html"
        log = Path(scratch) / "stderr.log"
        command = [
            str(CHROME),
            "--headless=new",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-gpu",
            # On macOS Chrome copies its whole app into a temp folder at launch and deletes
            # the copy on a normal exit. The SIGKILL below skips that, so don't make one.
            "--disable-features=MacAppCodeSignClone",
            "--no-first-run",
            "--allow-file-access-from-files",
            "--run-all-compositor-stages-before-draw",
            "--virtual-time-budget=3000",
            f"--user-data-dir={scratch}/profile",
            "--dump-dom",
            url,
        ]
        # Some Chrome versions (152) write the DOM dump and then idle instead of exiting,
        # so poll the dump for the harness verdict and kill the whole process group.
        with dump.open("wb") as out, log.open("wb") as err:
            process = subprocess.Popen(command, stdout=out, stderr=err, start_new_session=True)
        deadline = time.monotonic() + 8
        try:
            while process.poll() is None and time.monotonic() < deadline:
                stdout = dump.read_text(encoding="utf-8", errors="replace")
                if "</html>" in stdout and _VERDICT.search(stdout):
                    break
                time.sleep(0.02)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        stdout = dump.read_text(encoding="utf-8", errors="replace")
        stderr = log.read_text(encoding="utf-8", errors="replace")

    match = re.search(r"<output\b[^>]*\bid=\"assertions\"[^>]*>", stdout)
    assert match is not None, (stderr + stdout)[-3000:]
    assert 'data-state="pass"' in match.group(0), stdout[-3000:]
    return stdout


@pytest.mark.skipif(not CHROME.is_file(), reason="Google Chrome is required for widget protocol tests")
class TestMCPAppsWidgetBrowser:
    def test_core_render_and_server_tool_capability_gate(self) -> None:
        for server_tools in ("1", "0"):
            _render_harness(
                fixture="notesrows",
                serverTools=server_tools,
                openLinks="1",
            )

    def test_every_notes_fixture_renders(self) -> None:
        notes = (
            "notesrows",
            "notesdocument",
            "notestranscripts",
            "notespreview",
            "notesapplied",
            "notescheck",
            "notescheckempty",
            "notescheckraw",
            "notesapplyready",
            "notesaddready",
            "notestrashready",
            "notesopenlink",
            "notestruncated",
            "notesresultonly",
        )
        others = (
            "visibilityfallback",
            "safefallback",
            "semanticcounts",
            "hostileautokeys",
            "hostilesummarykeys",
            "curatedsafety",
            "empty",
            "error",
            "truncated",
            "artifact",
            "task",
            "multimodal",
            "protectedartifact",
        )
        for fixture in notes:
            for theme in ("light", "dark"):
                _render_harness(
                    fixture=fixture,
                    theme=theme,
                    serverTools="1",
                    openLinks="1",
                )
        for fixture in others:
            _render_harness(
                fixture=fixture,
                serverTools="1",
                openLinks="1",
            )

    def test_host_mediated_open_link(self) -> None:
        _render_harness(
            fixture="notesopenlink",
            serverTools="1",
            openLinks="1",
            exercise="link",
        )

    def test_web_link_uses_browser_navigation_without_a_host_handler(self):
        _render_harness(fixture="notesrows", serverTools="1", openLinks="0", exercise="browserlink")

    def test_applenotes_link_falls_back_when_host_blocks_non_http(self) -> None:
        _render_harness(
            fixture="notesopenlink",
            serverTools="1",
            openLinks="0",
            exercise="link",
        )

    def test_partial_host_context_is_merged_and_applied(self) -> None:
        _render_harness(
            fixture="notesrows",
            theme="dark",
            serverTools="1",
            openLinks="1",
            exercise="context",
        )

    def test_malformed_messages_and_unknown_methods_are_safe(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="malformed",
        )

    def test_cancellation_reason_is_rendered_as_text(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="cancel",
        )

    def test_view_note_uses_host_mediated_tools_call(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="action",
        )

    def test_checklist_check_uses_host_mediated_tools_call(self) -> None:
        _render_harness(
            fixture="notescheck",
            serverTools="1",
            openLinks="1",
            exercise="check",
        )

    def test_checklist_check_counts_empty_items_like_notes(self) -> None:
        # Notes' check helper numbers an empty item too: it gets no Check button,
        # and "Call mom" after it is index 2, stamped or counted.
        actions = json.dumps(actions_for_tool("notesctl_show"))
        for fixture in ("notescheckempty", "notescheckraw"):
            _render_harness(fixture=fixture, serverTools="1", openLinks="1", actions=actions)
            _render_harness(fixture=fixture, serverTools="1", openLinks="1", actions=actions, exercise="check")

    @pytest.mark.parametrize(
        ("fixture", "preview"),
        [
            ("notesapplyready", "notesctl_preview_edit"),
            ("notesaddready", "notesctl_preview_add_content"),
            ("notestrashready", "notesctl_preview_trash"),
        ],
    )
    def test_apply_sends_the_previewed_request_and_revision_before(self, fixture: str, preview: str) -> None:
        # Real receipt shapes and the server's own action declarations; the tool
        # input may reach the widget before or after the result.
        actions = json.dumps(actions_for_tool(preview))
        for tool_input in ("early", "late"):
            _render_harness(
                fixture=fixture,
                serverTools="1",
                openLinks="1",
                exercise="apply",
                actions=actions,
                toolInput=tool_input,
            )

    def test_apply_is_hidden_without_the_previewed_request(self) -> None:
        # Trash is the control: its receipt names the note and folder, so its Apply stays.
        for fixture, preview in (
            ("notesapplyready", "notesctl_preview_edit"),
            ("notesaddready", "notesctl_preview_add_content"),
            ("notestrashready", "notesctl_preview_trash"),
        ):
            _render_harness(
                fixture=fixture,
                serverTools="1",
                openLinks="1",
                actions=json.dumps(actions_for_tool(preview)),
                toolInput="none",
            )

    def test_every_json_structured_content_type_and_text_fallback_render_safely(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="jsonvalues",
        )

    def test_non_json_structured_content_is_ignored_without_losing_the_last_result(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="jsoninvalid",
        )

    def test_copy_hides_wire_fields(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="copy",
        )

    def test_copy_keeps_the_notes_own_lines(self) -> None:
        # "cat food" starts with a command name; it is still a note line, shown and copied as written.
        _render_harness(fixture="notesdocument", serverTools="1", openLinks="1", exercise="copy")

    def test_note_text_is_shown_as_written_in_every_view(self) -> None:
        # Titles, previews, folders, transcripts, and the created-note name skip the
        # diagnostic line filter; a transcript row's error message keeps it.
        for fixture in ("noteswords", "notestranscripts", "noteswordscreated"):
            _render_harness(fixture=fixture, serverTools="1", openLinks="1")

    def test_run_again_is_offered_only_for_read_tools(self) -> None:
        _render_harness(fixture="notesrows", serverTools="1", openLinks="1")
        _render_harness(fixture="notesapplied", serverTools="1", openLinks="1")

    def test_teardown_is_acknowledged(self) -> None:
        _render_harness(
            fixture="notesrows",
            serverTools="1",
            openLinks="1",
            exercise="teardown",
        )

    def test_one_page_of_a_long_note_renders_whole_and_says_so(self) -> None:
        _render_harness(fixture="notespage", serverTools="1", openLinks="1")

    def test_parsed_result_renders_without_stdout(self) -> None:
        _render_harness(
            fixture="notesresultonly",
            serverTools="1",
            openLinks="1",
        )

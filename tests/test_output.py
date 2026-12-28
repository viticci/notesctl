"""Table columns line up in the terminal's own column count, not in code points."""

import pytest

from notesctl import cli, output
from notesctl.output import clip_to_width, display_width, emit_table

# Cursor positions reported by tmux 3.7c and by Apple's Terminal on macOS 27.2 (CSI 6n).
MEASURED = [
    # text, most terminals, Apple's Terminal
    ("ab", 2, 2),
    ("日", 2, 2),
    ("Ａ", 2, 2),
    ("🎄", 2, 2),
    ("🇮🇹", 2, 2),
    ("1️⃣", 2, 2),
    ("🍽", 1, 1),
    ("🍽️", 2, 1),
    ("❤️", 2, 1),
    ("ℹ️", 2, 1),
    ("👍🏽", 2, 4),
    ("e\u0301", 1, 1),
    ("\u1112\u1161\u11ab", 2, 2),
    ("\u00ad", 1, 1),
    ("★", 1, 1),
]


@pytest.fixture(autouse=True)
def other_terminal():
    yield
    output.set_apple_terminal(False)


@pytest.mark.parametrize("apple", [False, True])
def test_display_width_matches_real_terminals(apple):
    output.set_apple_terminal(apple)
    assert {text: display_width(text) for text, *_ in MEASURED} == {
        text: in_apple if apple else in_most for text, in_most, in_apple in MEASURED
    }


@pytest.mark.parametrize("apple", [False, True])
def test_every_column_starts_at_the_same_place_after_emoji(apple, capsys):
    output.set_apple_terminal(apple)
    rows = [
        {"id": 936, "title": "🎄🛒📜 Christmas Grocery Shopping", "folder": "2026-12 Christmas 🎄🎅", "att": "@"},
        {"id": 934, "title": "🎄🍽️📜 Christmas Menu", "folder": "日本語", "att": "@"},
        {"id": 930, "title": "👍🏽 " + "🎄" * 40, "folder": "plain", "att": "@"},
    ]
    emit_table(rows, [("id", "ID"), ("title", "Title"), ("folder", "Folder"), ("att", "Att")])
    _header, rule, *lines = capsys.readouterr().out.splitlines()
    assert {display_width(line.split("@")[0]) for line in lines} == {len(rule) - len("---")}


def test_clipping_never_splits_an_emoji():
    assert clip_to_width("🍽️🍽️🍽️", 5) == "🍽️🍽️…"
    assert clip_to_width("🍽️🍽️🍽️", 4) == "🍽️…"
    assert clip_to_width("🇮🇹🇮🇹", 3) == "🇮🇹…"
    assert clip_to_width("🍽️🍽️", 4) == "🍽️🍽️"


def test_the_host_is_told_which_terminal_will_show_its_table(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.read_broker_mod, "execute", lambda argv, **_: calls.append(argv) or 0)
    for program in ("Apple_Terminal", "ghostty"):
        monkeypatch.setenv("TERM_PROGRAM", program)
        for argv in (["recent"], ["recent", "--json"]):
            cli._run_in_host(argv, cli.parse_command_line(argv))
    assert calls == [["--apple-terminal", "recent"], ["recent", "--json"], ["recent"], ["recent", "--json"]]
    assert cli.parse_command_line(calls[0]).apple_terminal is True
    assert "--apple-terminal" not in cli.build_parser().format_help()

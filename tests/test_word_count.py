"""The shared word counter behind wordCount and the words: query filter."""

from __future__ import annotations

import pytest

from notesctl import word_count
from notesctl.store import NotesStore
from notesctl.word_count import count_words
from tests.fixtures import StoreBuilder


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Ordinary text keeps the historical whitespace rule exactly,
        # including punctuation-only runs.
        ("Hello, world — it's 3.14!", 5),
        ("  one\ttwo\nthree  ", 3),
        ("", 0),
        ("我喜欢学习中文。", 4),
        ("今日はいい天気ですね。", 6),
        ("ภาษาไทยเป็นภาษาที่สวยงาม", 5),
        ("Hello世界 and more", 4),
    ],
)
def test_count_words(text: str, expected: int) -> None:
    assert count_words(text) == expected


def test_unspaced_run_counts_at_least_one_word_without_the_tokenizer(monkeypatch) -> None:
    monkeypatch.setattr(word_count, "_segment_count", lambda _run: None)
    assert count_words("我喜欢学习中文。 two words") == 3


def test_display_count_and_words_filter_agree_on_unspaced_text(tmp_path) -> None:
    builder = StoreBuilder(tmp_path / "NoteStore.sqlite")
    account = builder.add_account()
    folder = builder.add_folder("Notes", account)
    builder.add_note("日本語", folder, account, body="今日はいい天気ですね。")
    builder.commit()
    builder.close()
    with NotesStore(builder.path) as store:
        [row] = store.notes(word_counts=True)
        assert row["wordCount"] == 6
        assert [note["title"] for note in store.search_query("words:6", limit=5)] == ["日本語"]
        assert store.search_query("words:1", limit=5) == []

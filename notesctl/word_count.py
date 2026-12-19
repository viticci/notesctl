"""One word count for every row that reports or filters on words.

A word is a whitespace-separated run, which keeps ordinary English counts
exactly as before. Chinese, Japanese, Thai, Lao, Khmer, and Myanmar do not put
spaces between words, so a run holding those scripts is split at word
boundaries by Core Foundation's locale-aware tokenizer (the same ICU
dictionaries Apple Notes uses) and counted as the words found, at least one.
Only those runs reach the tokenizer; everything else costs one ``str.split``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import re
import threading

# Han (incl. extension A and compatibility ideographs), Hiragana, Katakana
# (incl. halfwidth and phonetic extensions), Thai, Lao, Myanmar, and Khmer.
_UNSPACED_SCRIPT = re.compile(
    "[฀-๿຀-໿က-႟ក-៿᧠-᧿"
    "぀-ゟ゠-ヿㇰ-ㇿ㐀-䶿一-鿿"
    "豈-﫿ｦ-ﾟ\U00020000-\U0003134f]"
)
# kCFStringTokenizerUnitWord; without a locale Core Foundation uses the
# current one, and its word unit already segments every script above.
_UNIT_WORD = 0


class _CFRange(ctypes.Structure):
    _fields_ = [("location", ctypes.c_long), ("length", ctypes.c_long)]


_tokenizer_lock = threading.Lock()
_core_foundation: ctypes.CDLL | None = None
_core_foundation_loaded = False


def _load_core_foundation() -> ctypes.CDLL | None:
    global _core_foundation, _core_foundation_loaded
    with _tokenizer_lock:
        if _core_foundation_loaded:
            return _core_foundation
        _core_foundation_loaded = True
        path = ctypes.util.find_library("CoreFoundation")
        if not path:
            return None
        try:
            library = ctypes.CDLL(path)
            library.CFStringCreateWithCharacters.restype = ctypes.c_void_p
            library.CFStringCreateWithCharacters.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long]
            library.CFStringTokenizerCreate.restype = ctypes.c_void_p
            library.CFStringTokenizerCreate.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, _CFRange, ctypes.c_ulong, ctypes.c_void_p,
            ]
            library.CFStringTokenizerAdvanceToNextToken.restype = ctypes.c_ulong
            library.CFStringTokenizerAdvanceToNextToken.argtypes = [ctypes.c_void_p]
            library.CFRelease.restype = None
            library.CFRelease.argtypes = [ctypes.c_void_p]
        except (OSError, AttributeError):
            return None
        _core_foundation = library
        return library


def _segment_count(run: str) -> int | None:
    """Words Core Foundation finds in one run, or None when the tokenizer is unavailable."""

    library = _load_core_foundation()
    if library is None:
        return None
    encoded = run.encode("utf-16-le", "surrogatepass")
    units = len(encoded) // 2
    buffer = ctypes.create_string_buffer(encoded, len(encoded))
    string = library.CFStringCreateWithCharacters(None, buffer, units)
    if not string:
        return None
    try:
        tokenizer = library.CFStringTokenizerCreate(None, string, _CFRange(0, units), _UNIT_WORD, None)
        if not tokenizer:
            return None
        try:
            words = 0
            # kCFStringTokenizerTokenNone is 0; punctuation and spaces are never tokens.
            while library.CFStringTokenizerAdvanceToNextToken(tokenizer):
                words += 1
            return words
        finally:
            library.CFRelease(tokenizer)
    finally:
        library.CFRelease(string)


def count_words(text: str) -> int:
    """Count words in decoded note text; see the module docstring for the rule."""

    count = 0
    for run in text.split():
        if _UNSPACED_SCRIPT.search(run) is None:
            count += 1
            continue
        segmented = _segment_count(run)
        count += max(1, segmented or 0)
    return count

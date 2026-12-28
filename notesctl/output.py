import json
import unicodedata

from .colors import C, safe_table_cell

MAX_CELL_COLUMNS = 48
# Terminals disagree about two kinds of emoji. Most draw "\u2708\ufe0f" (a symbol plus the
# emoji selector) in two columns and "\U0001f44d\U0001f3fd" (an emoji plus a skin tone) in two.
# Apple's Terminal gives the first one column and the second four.
_apple_terminal = False


def set_apple_terminal(enabled: bool) -> None:
    """Measure text the way Apple's Terminal draws it, or the way other terminals do."""

    global _apple_terminal
    _apple_terminal = enabled


def _is_flag_letter(text: str) -> bool:
    return len(text) == 1 and "\U0001f1e6" <= text <= "\U0001f1ff"


def _own_columns(character: str) -> int:
    category = unicodedata.category(character)
    if category in {"Mn", "Me"} or (category == "Cf" and character != "\u00ad"):
        return 0
    if "\u1160" <= character <= "\u11ff":  # Hangul vowels and finals join the letter before them.
        return 0
    if unicodedata.east_asian_width(character) in {"F", "W"}:
        return 2
    # Emoji newer than this Python's Unicode tables.
    return 2 if category == "Cn" and "\U0001f300" <= character <= "\U0001faff" else 1


def _joined_columns(piece: str, columns: int, character: str) -> int | None:
    """Columns of ``piece`` once ``character`` joins it, or None when it starts a new piece."""

    if character == "\ufe0f":
        return columns if _apple_terminal or piece.isalpha() else 2
    if character == "\u20e3" or (_is_flag_letter(piece) and _is_flag_letter(character)):
        return 2
    if "\U0001f3fb" <= character <= "\U0001f3ff" and piece[0] >= "\u261d" and not _apple_terminal:
        return 2
    return columns if _own_columns(character) == 0 else None


def _pieces(text: str) -> list[tuple[str, int]]:
    """Split text into what a terminal draws as one character, each with its columns."""

    pieces: list[tuple[str, int]] = []
    for character in text:
        joined = _joined_columns(*pieces[-1], character) if pieces else None
        if joined is None:
            pieces.append((character, _own_columns(character)))
        else:
            pieces[-1] = (pieces[-1][0] + character, joined)
    return pieces


def display_width(text: str) -> int:
    """How many terminal columns one line of text takes."""

    return len(text) if text.isascii() else sum(columns for _piece, columns in _pieces(text))


def clip_to_width(text: str, width: int) -> str:
    """Shorten text to ``width`` columns, ending in "…", without cutting an emoji in half."""

    if display_width(text) <= width:
        return text
    kept: list[str] = []
    free = max(0, width - 1)
    for piece, columns in _pieces(text):
        if columns > free:
            break
        kept.append(piece)
        free -= columns
    return "".join(kept) + "…"


def pad_to_width(text: str, width: int) -> str:
    return text + " " * (width - display_width(text))


def emit_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def emit_table(rows: list[dict], columns: list[tuple[str, str]]) -> None:
    if not rows:
        print(C.dim("No results."))
        return
    cells = [[safe_table_cell(row.get(key, "")) for key, _title in columns] for row in rows]
    widths = [
        min(max(display_width(cell) for cell in (title, *column)), MAX_CELL_COLUMNS)
        for (_key, title), column in zip(columns, zip(*cells))
    ]
    print(C.bold("  ".join(pad_to_width(title, width) for (_key, title), width in zip(columns, widths))))
    print(C.dim("  ".join("-" * width for width in widths)))
    for row in cells:
        print("  ".join(pad_to_width(clip_to_width(cell, width), width) for cell, width in zip(row, widths)))

import os
import re
import sys


CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
# safe_display keeps tab and line breaks for multi-line note text. A table cell
# must stay on its own row and in logical order: CR/LF/TAB can overwrite or
# forge rows, and bidi or zero-width controls can reorder or hide cell text.
CELL_BREAK_RE = re.compile(r"[\t\n\r]")
CELL_INVISIBLE_RE = re.compile(r"[\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


class C:
    enabled = (
        os.environ.get("NO_COLOR") is None
        and os.environ.get("TERM", "").casefold() != "dumb"
        and sys.stdout.isatty()
    )

    @classmethod
    def configure(cls, *, no_color: bool = False, stream: object | None = None) -> None:
        output = sys.stdout if stream is None else stream
        is_tty = getattr(output, "isatty", lambda: False)
        cls.enabled = (
            not no_color
            and "NO_COLOR" not in os.environ
            and os.environ.get("TERM", "").casefold() != "dumb"
            and bool(is_tty())
        )

    @staticmethod
    def _c(code: str, text: object) -> str:
        return f"\033[{code}m{text}\033[0m" if C.enabled else str(text)

    @staticmethod
    def bold(text: object) -> str:
        return C._c("1", text)

    @staticmethod
    def dim(text: object) -> str:
        return C._c("2", text)

    @staticmethod
    def red(text: object) -> str:
        return C._c("31", text)

    @staticmethod
    def green(text: object) -> str:
        return C._c("32", text)

    @staticmethod
    def yellow(text: object) -> str:
        return C._c("33", text)

    @staticmethod
    def rgb(r: int, g: int, b: int, text: object) -> str:
        return f"\033[38;2;{r};{g};{b}m{text}\033[0m" if C.enabled else str(text)


def safe_display(value: object) -> str:
    if value is None:
        return ""
    return CONTROL_RE.sub(" ", str(value))


def safe_table_cell(value: object) -> str:
    return CELL_INVISIBLE_RE.sub("", CELL_BREAK_RE.sub(" ", safe_display(value)))

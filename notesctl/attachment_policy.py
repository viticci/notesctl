"""Shared attachment metadata validation."""

from __future__ import annotations


def validate_attachment_filename(
    value: str, *, label: str = "attachment filename"
) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or any(character in value for character in ("/", "\\", "\0"))
        or len(value.encode("utf-8")) > 255
    ):
        raise ValueError(
            f"{label} must be one safe filename of at most 255 UTF-8 bytes"
        )
    return value

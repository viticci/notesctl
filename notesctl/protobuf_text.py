import re
from dataclasses import dataclass

from .notes_proto import ATTACHMENT_CHAR, MAX_DECODED_BYTES, DecodedNote, _safe_gunzip, decode_note, read_varint


CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
MAX_WALK_FIELDS = 100_000
MAX_WALKED_BYTES = MAX_DECODED_BYTES * 2
MAX_DISCOVERED_STRINGS = 10_000
MAX_DISCOVERED_STRING_BYTES = 8 * 1024 * 1024
MAX_CANDIDATE_STRING_BYTES = 1024 * 1024


@dataclass
class DecodedNoteData:
    text: str
    # Every readable string found anywhere in the payload, in order. Filled
    # only on request: collecting it walks the whole payload a second time.
    strings: list[str]
    # ``text`` shows each attachment glyph as "[attachment]" for readers.
    # Searches and word counts use this copy, which leaves attachments out.
    search_text: str = ""
    # True when a non-empty body could not be decoded; its length is unknown.
    decode_failed: bool = False


def _is_string_candidate(text: str) -> bool:
    stripped = text.strip()
    if not stripped or CONTROL_RE.search(stripped):
        return False
    printable = sum(1 for char in stripped if char.isprintable() or char in "\n\t")
    return printable / max(1, len(stripped)) > 0.85


def _walk_message(
    data: bytes,
    depth: int = 0,
    budget: dict[str, int | bool] | None = None,
) -> list[str]:
    if budget is None:
        budget = {"fields": 0, "visited": 0, "strings": 0, "stringBytes": 0, "exhausted": False}
    if depth > 8 or budget["exhausted"]:
        return []
    visited = int(budget["visited"])
    if visited + len(data) > MAX_WALKED_BYTES:
        budget["exhausted"] = True
        return []
    budget["visited"] = visited + len(data)
    offset = 0
    found: list[str] = []
    while offset < len(data):
        fields = int(budget["fields"]) + 1
        budget["fields"] = fields
        if fields > MAX_WALK_FIELDS:
            budget["exhausted"] = True
            break
        tag = read_varint(data, offset)
        if not tag:
            break
        tag_value, offset = tag
        wire = tag_value & 0x7
        if wire == 0:
            value = read_varint(data, offset)
            if not value:
                break
            _, offset = value
        elif wire == 1:
            if offset + 8 > len(data):
                break
            offset += 8
        elif wire == 2:
            length_value = read_varint(data, offset)
            if not length_value:
                break
            length, offset = length_value
            if length < 0 or offset + length > len(data):
                break
            blob = data[offset : offset + length]
            offset += length
            text = ""
            if length <= MAX_CANDIDATE_STRING_BYTES:
                try:
                    text = blob.decode("utf-8")
                except UnicodeDecodeError:
                    pass
            encoded_length = len(blob)
            if (
                _is_string_candidate(text)
                and int(budget["strings"]) < MAX_DISCOVERED_STRINGS
                and int(budget["stringBytes"]) + encoded_length <= MAX_DISCOVERED_STRING_BYTES
            ):
                found.append(text)
                budget["strings"] = int(budget["strings"]) + 1
                budget["stringBytes"] = int(budget["stringBytes"]) + encoded_length
            if length > 1 and not budget["exhausted"]:
                found.extend(_walk_message(blob, depth + 1, budget))
        elif wire == 5:
            if offset + 4 > len(data):
                break
            offset += 4
        else:
            break
    return found


def decode_note_data(
    blob: bytes | None,
    *,
    note: DecodedNote | None = None,
    strings: bool = False,
) -> DecodedNoteData:
    """Return a note's text, reusing a caller's decode of the same blob.

    ``strings=True`` also collects every readable protobuf string, which only
    a full ``show`` reports (as ``decodedStrings``).
    """
    if not blob:
        return DecodedNoteData("", [])
    try:
        raw = _safe_gunzip(blob)
        if note is None:
            note = decode_note(blob)
        found = list(dict.fromkeys(_walk_message(raw))) if strings else []
        return DecodedNoteData(
            text=note.plain_text,
            strings=found,
            search_text=note.text.replace(ATTACHMENT_CHAR, "").strip() if note.plain_text else "",
            decode_failed=note.decode_failed,
        )
    except Exception:
        return DecodedNoteData("", [], decode_failed=True)

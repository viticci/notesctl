"""Validation and normalization for structured in-place note edits."""

from __future__ import annotations

import os
import stat
import uuid
from typing import TextIO

from . import compose
from .input_io import load_user_json, read_bounded_utf8_file, read_bounded_utf8_stream
from .private import MAX_INPUT_BYTES

SCHEMA_VERSION = 1
MAX_OPERATIONS = 256
MAX_EXPECTED_COUNT = 10_000
SCOPES = ("body", "title", "all")
MATCH_MODES = ("substring", "equals")
# Paragraph styles a blank selector may name.  `body` and `title` are absent on
# purpose: a blank body paragraph is ordinary spacing that every note is full
# of, and a blank title is not a thing a note may end up with.
BLANK_STYLES = (
    "heading",
    "subheading",
    "checklist",
    "bulleted",
    "dashed",
    "numbered",
)
# A styled selector addresses a paragraph by style and position, whatever it
# holds, so it takes the same vocabulary as a blank one -- and for the same
# reason omits `body` and `title`: neither is a landmark anybody navigates by.
STYLED_STYLES = BLANK_STYLES
OPS = ("replace", "insert_after")

_DOCUMENT_KEYS = {
    "schemaVersion",
    "ifRevision",
    "ifFolderIdentifier",
    "scopeGuard",
    "dryRun",
    "requireNonSystemPaper",
    "operations",
}
_OPERATION_KEYS = {"id", "op", "selector", "replacement", "expectedCount"}
_TEXT_SELECTOR_KEYS = {"kind", "text", "scope", "match", "occurrence"}
_BLANK_SELECTOR_KEYS = {"kind", "style", "occurrence"}
_STYLED_SELECTOR_KEYS = {"kind", "style", "occurrence"}
_ATTACHMENT_SELECTOR_KEYS = {"kind", "identifier", "expectedUti"}
_REPLACEMENT_KEYS = {"text", "runs", "blocks"}
_EDIT_TEXT_BLOCK_TYPES = {"title", "heading", "subheading", "body", "quote", "code"}
_EDIT_LIST_BLOCK_TYPES = {"bulleted", "dashed", "numbered", "checklist"}
_EDIT_FORBIDDEN_TEXT = ("\r", "\n", "\uFFFC")


def read_bounded_file(path: str, *, label: str = "edit document") -> str:
    """Read one bounded UTF-8 regular file without following symlinks."""
    return read_bounded_utf8_file(
        path,
        label=label,
        max_bytes=MAX_INPUT_BYTES,
    )


def read_bounded_stream(stream: TextIO, *, label: str = "stdin edit document") -> str:
    """Read a text stream while enforcing the helper's UTF-8 byte limit."""
    return read_bounded_utf8_stream(
        stream,
        label=label,
        max_bytes=MAX_INPUT_BYTES,
    )


def build_edit_payload(
    identifier: str,
    *,
    document_json: str | None = None,
    operations_json: str | None = None,
    stdin_text: str | None = None,
    old: str | None = None,
    new: str | None = None,
    insert_after: str | None = None,
    insert_after_style: str | None = None,
    blocks_json: str | None = None,
    scope: str | None = None,
    expected_count: int | None = None,
    match: str | None = None,
    occurrence: int | None = None,
    if_revision: str | None = None,
    if_folder_identifier: str | None = None,
    scope_guard: dict | None = None,
    dry_run: bool = False,
    require_non_system_paper: bool = False,
) -> dict:
    """Build the exact ``edit_note`` helper payload from CLI or JSON input."""
    note_identifier = _normalize_note_uuid(identifier)
    shorthand_selected = old is not None or new is not None
    insert_selected = (
        insert_after is not None or insert_after_style is not None or blocks_json is not None
    )
    sources = sum(
        (
            shorthand_selected,
            insert_selected,
            document_json is not None,
            operations_json is not None,
            stdin_text is not None,
        )
    )
    if sources != 1:
        raise ValueError(
            "edit requires exactly one operation source: --old/--new, "
            "--insert-after/--insert-after-style, --file, --operations, or piped stdin"
        )

    document: dict = {}
    if insert_selected:
        operations = [
            _build_insert_operation(
                insert_after=insert_after,
                insert_after_style=insert_after_style,
                blocks_json=blocks_json,
                scope=scope,
                match=match,
                expected_count=expected_count,
                occurrence=occurrence,
            )
        ]
    elif shorthand_selected:
        if old is None or new is None:
            raise ValueError("edit shorthand requires both --old and --new")
        if not old:
            raise ValueError("edit --old cannot be empty")
        count = 1 if expected_count is None else _positive_count(expected_count, "--expected-count")
        selector: dict = {
            "kind": "text",
            "text": old,
            "scope": scope or "body",
        }
        if match is not None:
            selector["match"] = match
        if occurrence is not None:
            selector["occurrence"] = occurrence
        operations = [
            {
                "op": "replace",
                "selector": selector,
                "replacement": {"text": new},
                "expectedCount": count,
            }
        ]
    else:
        if scope is not None:
            raise ValueError("--scope is only valid with --old/--new")
        if expected_count is not None:
            raise ValueError("--expected-count is only valid with --old/--new")
        if match is not None:
            raise ValueError("--match is only valid with --old/--new")
        if occurrence is not None:
            raise ValueError("--occurrence is only valid with --old/--new")
        if operations_json is not None:
            parsed = _load_json(operations_json, "--operations")
            if not isinstance(parsed, list):
                raise ValueError("--operations must be a JSON array")
            operations = parsed
        else:
            raw = document_json if document_json is not None else stdin_text
            label = "--file document" if document_json is not None else "stdin document"
            parsed = _load_json(raw or "", label)
            if isinstance(parsed, list):
                operations = parsed
            elif isinstance(parsed, dict):
                document = parsed
                _reject_unknown(document, _DOCUMENT_KEYS, "document")
                version = document.get("schemaVersion", SCHEMA_VERSION)
                if (
                    isinstance(version, bool)
                    or not isinstance(version, int)
                    or version != SCHEMA_VERSION
                ):
                    raise ValueError(f"schemaVersion must be {SCHEMA_VERSION}")
                if "operations" not in document:
                    raise ValueError("document requires an 'operations' array")
                operations = document["operations"]
                document_if_revision = document.get("ifRevision")
                if "ifRevision" in document and (
                    not isinstance(document_if_revision, str)
                    or not document_if_revision.strip()
                ):
                    raise ValueError(
                        "document ifRevision must be a non-empty string"
                    )
                if if_revision is None:
                    if_revision = document_if_revision
                document_if_folder = document.get("ifFolderIdentifier")
                if "ifFolderIdentifier" in document and (
                    not isinstance(document_if_folder, str)
                    or not document_if_folder.strip()
                ):
                    raise ValueError(
                        "document ifFolderIdentifier must be a non-empty string"
                    )
                if if_folder_identifier is None:
                    if_folder_identifier = document_if_folder
                document_scope_guard = document.get("scopeGuard")
                if "scopeGuard" in document and not isinstance(
                    document_scope_guard, dict
                ):
                    raise ValueError("document scopeGuard must be an object")
                if scope_guard is None:
                    scope_guard = document_scope_guard
                document_dry_run = document.get("dryRun", False)
                if not isinstance(document_dry_run, bool):
                    raise ValueError("document dryRun must be a boolean")
                dry_run = dry_run or document_dry_run
                document_non_system = document.get("requireNonSystemPaper", False)
                if not isinstance(document_non_system, bool):
                    raise ValueError(
                        "document requireNonSystemPaper must be a boolean"
                    )
                require_non_system_paper = (
                    require_non_system_paper or document_non_system
                )
            else:
                raise ValueError(f"{label} must be a JSON object or operations array")

    if not isinstance(operations, list) or not operations:
        raise ValueError("operations must be a non-empty JSON array")
    if len(operations) > MAX_OPERATIONS:
        raise ValueError(f"operations exceeds the {MAX_OPERATIONS}-operation limit")
    if if_revision is not None and (
        not isinstance(if_revision, str) or not if_revision.strip()
    ):
        raise ValueError("ifRevision must be a non-empty string")
    if if_folder_identifier is not None and (
        not isinstance(if_folder_identifier, str)
        or not if_folder_identifier.strip()
    ):
        raise ValueError("ifFolderIdentifier must be a non-empty string")
    if scope_guard is not None and not isinstance(scope_guard, dict):
        raise ValueError("scopeGuard must be an object")
    if if_folder_identifier is not None and scope_guard is not None:
        raise ValueError("edit accepts scopeGuard or ifFolderIdentifier, not both")

    normalized_operations: list[dict] = []
    operation_ids: set[str] = set()
    for index, operation in enumerate(operations):
        normalized = _normalize_operation(operation, index)
        operation_id = normalized.get("id")
        if operation_id is not None:
            if operation_id in operation_ids:
                raise ValueError(f"operations[{index}].id must be unique")
            operation_ids.add(operation_id)
        normalized_operations.append(normalized)

    payload: dict = {
        "action": "edit_note",
        "schemaVersion": SCHEMA_VERSION,
        "identifier": note_identifier,
        "dryRun": bool(dry_run),
        "operations": normalized_operations,
    }
    if if_revision is not None:
        payload["ifRevision"] = if_revision
    if if_folder_identifier is not None:
        payload["ifFolderIdentifier"] = if_folder_identifier
    if scope_guard is not None:
        payload["scopeGuard"] = scope_guard
    if require_non_system_paper:
        payload["requireNonSystemPaper"] = True
    return payload


def _build_insert_operation(
    *,
    insert_after: str | None,
    insert_after_style: str | None,
    blocks_json: str | None,
    scope: str | None,
    match: str | None,
    expected_count: int | None,
    occurrence: int | None,
) -> dict:
    """Assemble one ``insert_after`` operation from the CLI shorthand."""
    if (insert_after is None) == (insert_after_style is None):
        raise ValueError(
            "edit insert requires exactly one anchor: --insert-after or --insert-after-style"
        )
    if blocks_json is None:
        raise ValueError("edit insert requires --blocks or --blocks-file")
    if scope is not None and insert_after_style is not None:
        raise ValueError("--scope is only valid with a text anchor")
    if match is not None:
        raise ValueError(
            "--match is not valid for an insert: a text anchor always matches a whole paragraph"
        )
    parsed_blocks = _load_json(blocks_json, "--blocks")
    if not isinstance(parsed_blocks, list) or not parsed_blocks:
        raise ValueError("edit insert blocks must be a non-empty JSON array")
    count = 1 if expected_count is None else _positive_count(expected_count, "--expected-count")
    if insert_after_style is not None:
        selector: dict = {"kind": "styled", "style": insert_after_style}
    else:
        if not insert_after:
            raise ValueError("edit --insert-after cannot be empty")
        # An insert anchored on a substring would land after whatever paragraph
        # happened to contain it, so the shorthand always names a whole one.
        selector = {
            "kind": "text",
            "text": insert_after,
            "scope": scope or "body",
            "match": "equals",
        }
    if occurrence is not None:
        selector["occurrence"] = occurrence
    return {
        "op": "insert_after",
        "selector": selector,
        "replacement": {"blocks": parsed_blocks},
        "expectedCount": count,
    }


def _normalize_operation(operation: object, index: int) -> dict:
    path = f"operations[{index}]"
    if not isinstance(operation, dict):
        raise ValueError(f"{path} must be an object")
    op = operation.get("op", "replace")
    if op not in OPS:
        raise ValueError(f"{path}.op must be one of {', '.join(OPS)}")
    _reject_unknown(operation, _OPERATION_KEYS, path)

    normalized: dict = {"op": op}
    if "id" in operation:
        operation_id = operation["id"]
        if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
            raise ValueError(f"{path}.id must be a non-empty string of at most 128 characters")
        normalized["id"] = operation_id

    selector = operation.get("selector")
    replacement = operation.get("replacement")
    if not isinstance(selector, dict):
        raise ValueError(f"{path}.selector must be an object")
    if not isinstance(replacement, dict):
        raise ValueError(f"{path}.replacement must be an object")

    kind = selector.get("kind")
    expected_count = _positive_count(operation.get("expectedCount", 1), f"{path}.expectedCount")
    if kind == "text":
        normalized["selector"] = _normalize_text_selector(selector, path, expected_count)
    elif kind == "blank":
        normalized["selector"] = _normalize_blank_selector(selector, path, expected_count)
    elif kind == "styled":
        normalized["selector"] = _normalize_styled_selector(selector, path, expected_count)
    elif kind == "attachment":
        if expected_count != 1:
            raise ValueError(f"{path}.expectedCount must be 1 for attachment selectors")
        normalized["selector"] = _normalize_attachment_selector(selector, path)
    else:
        raise ValueError(
            f"{path}.selector.kind must be 'text', 'blank', 'styled', or 'attachment'"
        )
    # A styled selector names a paragraph the caller cannot quote back. It may
    # anchor an insert, which touches nothing it points at, and nothing else.
    if kind == "styled" and op != "insert_after":
        raise ValueError(f"{path}.selector.kind 'styled' is only valid for op 'insert_after'")
    if op == "insert_after" and kind == "attachment":
        raise ValueError(
            f"{path}.selector.kind 'attachment' cannot anchor an insert_after; "
            "anchor a paragraph instead"
        )

    normalized_replacement = _normalize_replacement(replacement, kind, index, op=op)
    title_blocks = [
        block
        for block in normalized_replacement.get("blocks", [])
        if block.get("type") == "title"
    ]
    if title_blocks and (
        kind != "text" or normalized["selector"].get("scope") != "title"
    ):
        raise ValueError(
            f"{path}.replacement.blocks: a title block requires a text selector "
            "with scope 'title'"
        )
    normalized["replacement"] = normalized_replacement
    normalized["expectedCount"] = expected_count
    return normalized


def _normalize_text_selector(
    selector: dict, operation_path: str, expected_count: int
) -> dict:
    path = f"{operation_path}.selector"
    _reject_unknown(selector, _TEXT_SELECTOR_KEYS, path)
    text = selector.get("text")
    if not isinstance(text, str) or not text:
        raise ValueError(f"{path}.text must be a non-empty string")
    if any(character in text for character in ("\r", "\n", "\uFFFC")):
        raise ValueError(
            f"{path}.text must stay within one paragraph and cannot contain "
            "CR, LF, or the U+FFFC attachment glyph"
        )
    scope = selector.get("scope", "body")
    if scope not in SCOPES:
        raise ValueError(f"{path}.scope must be one of {', '.join(SCOPES)}")
    normalized = {"kind": "text", "text": text, "scope": scope}
    # `match` defaults to substring. `equals` matches only a paragraph whose
    # whole text is the literal.
    if "match" in selector:
        match_mode = selector["match"]
        if match_mode not in MATCH_MODES:
            raise ValueError(f"{path}.match must be one of {', '.join(MATCH_MODES)}")
        normalized["match"] = match_mode
    if "occurrence" in selector:
        occurrence = _positive_count(selector["occurrence"], f"{path}.occurrence")
        # `occurrence` picks one target out of the matches `expectedCount` already
        # vouched for; it never lowers the number of matches the document must
        # contain, so asking for the Nth of fewer than N is a request error.
        if occurrence > expected_count:
            raise ValueError(
                f"{path}.occurrence must not exceed {operation_path}.expectedCount"
            )
        normalized["occurrence"] = occurrence
    return normalized


def _normalize_blank_selector(
    selector: dict, operation_path: str, expected_count: int
) -> dict:
    """Address a paragraph that holds no text, so no literal can reach it.

    A blank paragraph has nothing to quote, which is why a text selector -- in
    either match mode -- can never name one.  The style is what the caller has
    instead of a literal, so it is required: there is no "every blank block"
    form that could match rows the caller did not mean to delete.
    """
    path = f"{operation_path}.selector"
    _reject_unknown(selector, _BLANK_SELECTOR_KEYS, path)
    style = selector.get("style")
    if style not in BLANK_STYLES:
        raise ValueError(f"{path}.style must be one of {', '.join(BLANK_STYLES)}")
    normalized = {"kind": "blank", "style": style}
    if "occurrence" in selector:
        occurrence = _positive_count(selector["occurrence"], f"{path}.occurrence")
        # Same interaction rule as the text selector: expectedCount still has to
        # equal every blank paragraph of this style in the note, and occurrence
        # only chooses among them.
        if occurrence > expected_count:
            raise ValueError(
                f"{path}.occurrence must not exceed {operation_path}.expectedCount"
            )
        normalized["occurrence"] = occurrence
    return normalized


def _normalize_styled_selector(
    selector: dict, operation_path: str, expected_count: int
) -> dict:
    """Address a paragraph by style and position, whatever it contains.

    This is the selector for an anchor nothing else can reach. A Notes
    subheading whose visible text is an inline chip decodes as empty, so no
    literal can match it, and the blank selector refuses any paragraph holding
    an attachment glyph by design. Style plus occurrence is all such a
    paragraph has -- which is why it may only anchor an insert.
    """
    path = f"{operation_path}.selector"
    _reject_unknown(selector, _STYLED_SELECTOR_KEYS, path)
    style = selector.get("style")
    if style not in STYLED_STYLES:
        raise ValueError(f"{path}.style must be one of {', '.join(STYLED_STYLES)}")
    normalized = {"kind": "styled", "style": style}
    if "occurrence" in selector:
        occurrence = _positive_count(selector["occurrence"], f"{path}.occurrence")
        # expectedCount still counts every paragraph of this style in the note;
        # occurrence only chooses which one to anchor to.
        if occurrence > expected_count:
            raise ValueError(
                f"{path}.occurrence must not exceed {operation_path}.expectedCount"
            )
        normalized["occurrence"] = occurrence
    return normalized


def _normalize_attachment_selector(selector: dict, operation_path: str) -> dict:
    path = f"{operation_path}.selector"
    _reject_unknown(selector, _ATTACHMENT_SELECTOR_KEYS, path)
    identifier = selector.get("identifier")
    if not isinstance(identifier, str) or not identifier:
        raise ValueError(f"{path}.identifier must be a non-empty string")
    normalized = {"kind": "attachment", "identifier": identifier}
    if "expectedUti" in selector:
        expected_uti = selector["expectedUti"]
        if not isinstance(expected_uti, str) or not expected_uti:
            raise ValueError(f"{path}.expectedUti must be a non-empty string")
        normalized["expectedUti"] = expected_uti
    return normalized


def _normalize_replacement(
    replacement: dict,
    selector_kind: str,
    operation_index: int,
    *,
    op: str = "replace",
) -> dict:
    path = f"operations[{operation_index}].replacement"
    _reject_unknown(replacement, _REPLACEMENT_KEYS, path)
    selected = [key for key in _REPLACEMENT_KEYS if key in replacement]
    if len(selected) != 1:
        raise ValueError(f"{path} requires exactly one of text, runs, or blocks")
    field = selected[0]
    if selector_kind == "attachment" and field != "blocks":
        raise ValueError(f"{path} must use blocks for an attachment selector")

    value = replacement[field]
    # An insert writes whole paragraphs into a zero-length range: there is no
    # existing run whose attributes text/runs could inherit, and an empty block
    # array would be a no-op wearing an edit's clothes.
    if op == "insert_after" and (field != "blocks" or not isinstance(value, list) or not value):
        raise ValueError(f"{path} must be a non-empty blocks array for insert_after")
    # A blank selector deletes and does nothing else -- when it is replacing.
    # Writing into a paragraph picked by style alone would mean trusting a
    # target the caller could not quote back, so the only legal replacement is
    # the empty block array. Anchoring an insert to it writes nothing into it.
    if selector_kind == "blank" and op != "insert_after" and (
        field != "blocks" or not isinstance(value, list) or value
    ):
        raise ValueError(
            f"{path} must be an empty blocks array for a blank selector"
        )
    if field == "text":
        if not isinstance(value, str):
            raise ValueError(f"{path}.text must be a string")
        _validate_edit_text(value, f"{path}.text")
        return {"text": value}
    if field == "runs":
        if not isinstance(value, list) or not value:
            raise ValueError(f"{path}.runs must be a non-empty array")
        try:
            runs = [compose.normalize_run(run, operation_index) for run in value]
        except ValueError as exc:
            raise ValueError(f"{path}.runs: {exc}") from exc
        if not any(run["text"] for run in runs):
            raise ValueError(f"{path}.runs must contain text")
        for run_index, run in enumerate(runs):
            _validate_edit_text(run["text"], f"{path}.runs[{run_index}].text")
        return {"runs": runs}

    if not isinstance(value, list):
        raise ValueError(f"{path}.blocks must be an array")
    try:
        blocks = compose.normalize_blocks(value)
    except ValueError as exc:
        raise ValueError(f"{path}.blocks: {exc}") from exc
    for block_index, block in enumerate(blocks):
        _validate_edit_block(block, f"{path}.blocks[{block_index}]")
    if op == "insert_after":
        for block_index, block in enumerate(blocks):
            if block.get("type") == "title":
                raise ValueError(
                    f"{path}.blocks[{block_index}]: insert_after cannot introduce a title block"
                )
    for block_index, block in enumerate(blocks):
        if block.get("type") != "attachment":
            continue
        if block.get("pasteboard"):
            raise ValueError(
                f"{path}.blocks[{block_index}]: pasteboard attachment replacements are not supported"
            )
        _validate_attachment_file(block["file"], f"{path}.blocks[{block_index}].file")
    return {"blocks": blocks}


def _validate_edit_block(block: dict, path: str) -> None:
    """Apply the helper's paragraph-boundary rules to a compose block."""
    block_type = block["type"]
    if block_type in _EDIT_TEXT_BLOCK_TYPES:
        if "text" in block:
            _validate_edit_text(block["text"], f"{path}.text")
        else:
            for run_index, run in enumerate(block["runs"]):
                _validate_edit_text(run["text"], f"{path}.runs[{run_index}].text")
        return
    if block_type in _EDIT_LIST_BLOCK_TYPES:
        for item_index, item in enumerate(block["items"]):
            item_path = f"{path}.items[{item_index}]"
            _validate_edit_text(item["text"], f"{item_path}.text")
            for run_index, run in enumerate(item.get("runs", [])):
                _validate_edit_text(run["text"], f"{item_path}.runs[{run_index}].text")
        return
    if block_type == "link" and "text" in block:
        _validate_edit_text(block["text"], f"{path}.text")


def _validate_edit_text(value: str, label: str) -> None:
    if any(character in value for character in _EDIT_FORBIDDEN_TEXT):
        raise ValueError(
            f"{label} cannot contain CR, LF, or the U+FFFC attachment glyph"
        )


def _validate_attachment_file(path: str, label: str) -> None:
    from .capability_consumer import resolve_file_uri

    descriptor = resolve_file_uri(path, access="read")
    if descriptor is not None:
        os.close(descriptor)
        return
    if os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
        raise ValueError(f"{label} requires a caller-provided file capability")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"{label} must be a readable regular file: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{label} must be a readable regular file")
    finally:
        os.close(descriptor)


def _load_json(text: str, label: str) -> object:
    if len(text.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ValueError(
            f"{label} exceeds the {MAX_INPUT_BYTES}-byte input limit"
        )
    return load_user_json(text, label=label)


def _normalize_note_uuid(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("edit NOTE_UUID must be a valid Notes UUID")
    try:
        return str(uuid.UUID(value)).upper()
    except ValueError as exc:
        raise ValueError("edit NOTE_UUID must be a valid Notes UUID") from exc


def _positive_count(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    if value > MAX_EXPECTED_COUNT:
        raise ValueError(f"{label} must be at most {MAX_EXPECTED_COUNT}")
    return value


def _reject_unknown(value: dict, allowed: set[str], path: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"{path} has unknown field(s): {', '.join(unknown)}")

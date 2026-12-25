"""Structured note authoring for `notesctl compose`.

This module is a pure spec parser/validator/normalizer: it turns a JSON
document (or a bare blocks array) plus explicit CLI flags into the exact
``compose_note`` payload that the private NotesShared helper consumes.

It performs no subprocess calls and no I/O of its own — the CLI reads any
``--file`` and passes it in as text. The one filesystem-adjacent thing it does
is expand ``~`` and resolve attachment file paths to absolute paths so the
helper receives unambiguous locations.

See docs/commands.md for the public command contract.
"""

from __future__ import annotations

import os
import re

from .attachment_policy import validate_attachment_filename
from .input_io import load_user_json
from .url_policy import validate_note_url

MODES = ("create", "append", "prepend")

_DOCUMENT_KEYS = frozenset(
    {
        "mode",
        "title",
        "folder",
        "account",
        "identifier",
        "id",
        "blocks",
        "dryRun",
        "ifRevision",
        "ifFolderIdentifier",
        "scopeGuard",
        "ifAttachmentSnapshotDigest",
        "preserveAttachments",
        "insertBefore",
        "requireNonSystemPaper",
    }
)
_DOCUMENT_STRING_FIELDS = ("title", "folder", "account", "identifier", "id")

# Canonical text/paragraph block types plus their friendly aliases.
_TYPE_ALIASES = {"paragraph": "body", "monospaced": "code"}
_TEXT_TYPES = {"title", "heading", "subheading", "body", "quote", "code"}
_LIST_TYPES = {"bulleted", "dashed", "numbered"}

_HIGHLIGHTS = {"Purple", "Pink", "Orange", "Mint", "Blue"}
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
NOTE_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
_RUN_FLAGS = ("bold", "italic", "underline", "strikethrough")
MAX_ITEM_INDENT = 16
MAX_LIST_START = 999_999_999


def parse_compose_input(
    *,
    doc_json: str | None,
    blocks_json: str | None,
    stdin_text: str | None,
    flags: dict,
) -> dict:
    """Build a normalized ``compose_note`` payload from mixed inputs.

    Inputs (any combination, resolved by precedence):
    - ``doc_json``: a full JSON document (object with mode/title/folder/account/
      blocks) or a bare JSON array of blocks, typically read from ``--file``.
    - ``blocks_json``: just the blocks array, from ``--blocks``.
    - ``stdin_text``: a document piped on stdin (object or array).
    - ``flags``: explicit CLI flags (``mode``/``title``/``folder``/``account``/
      ``id``/``dryRun``/``ifRevision``/``ifAttachmentSnapshotDigest``/
      ``preserveAttachments``/``insertBefore``/``requireNonSystemPaper``); any
      non-``None`` value overrides the matching document key.

    Returns a payload dict: ``{action, mode, blocks, [identifier|title/folder/
    account]}``. Raises ``ValueError`` with a helpful message on bad input.
    """
    flags = flags or {}

    doc: dict = {}
    blocks = None

    if blocks_json is not None:
        parsed = load_user_json(blocks_json, label="--blocks")
        if not isinstance(parsed, list):
            raise ValueError("--blocks must be a JSON array of blocks")
        blocks = parsed

    raw_doc: str | None = None
    label = "document"
    if doc_json is not None:
        raw_doc, label = doc_json, "--file document"
    elif stdin_text is not None and stdin_text.strip():
        raw_doc, label = stdin_text, "stdin document"

    if raw_doc is not None:
        parsed = load_user_json(raw_doc, label=label)
        if isinstance(parsed, list):
            if blocks is None:
                blocks = parsed
        elif isinstance(parsed, dict):
            doc = parsed
            _validate_document(doc, label)
        else:
            raise ValueError(f"{label} must be a JSON object or an array of blocks")

    if blocks is None:
        blocks = doc.get("blocks")
    if blocks is None:
        raise ValueError(
            "compose needs blocks: provide a JSON document with a 'blocks' array, "
            "pass --blocks, or pipe a document on stdin"
        )
    if not isinstance(blocks, list):
        raise ValueError("'blocks' must be a JSON array")

    def pick(flag_key: str, *doc_keys: str):
        value = flags.get(flag_key)
        if value is not None:
            return value
        for key in doc_keys:
            if key in doc:
                return doc[key]
        return None

    mode = pick("mode", "mode")
    if mode is None:
        mode = "create"
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)} (got {mode!r})")

    title = pick("title", "title")
    folder = pick("folder", "folder")
    account = pick("account", "account")
    identifier = pick("id", "identifier", "id")
    dry_run = pick("dryRun", "dryRun")
    if_revision = pick("ifRevision", "ifRevision")
    if_folder_identifier = pick("ifFolderIdentifier", "ifFolderIdentifier")
    scope_guard = pick("scopeGuard", "scopeGuard")
    if_attachment_snapshot_digest = pick(
        "ifAttachmentSnapshotDigest", "ifAttachmentSnapshotDigest"
    )
    preserve_attachments = pick("preserveAttachments", "preserveAttachments")
    insert_before = pick("insertBefore", "insertBefore")
    require_non_system_paper = pick("requireNonSystemPaper", "requireNonSystemPaper")

    normalized = normalize_blocks(blocks)

    if not normalized:
        raise ValueError("compose requires at least one block")

    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise ValueError("title must be a non-empty string")
    for field_name, value in (
        ("folder", folder),
        ("account", account),
        ("identifier", identifier),
        ("ifRevision", if_revision),
        ("ifFolderIdentifier", if_folder_identifier),
        ("ifAttachmentSnapshotDigest", if_attachment_snapshot_digest),
    ):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{field_name} must be a non-empty string")
    if dry_run is not None and not isinstance(dry_run, bool):
        raise ValueError("dryRun must be a boolean")
    if preserve_attachments is not None and not isinstance(preserve_attachments, bool):
        raise ValueError("preserveAttachments must be a boolean")
    if insert_before is not None:
        insert_before = _normalize_attachment_preserving_insert_before(insert_before)
    if require_non_system_paper is not None and not isinstance(
        require_non_system_paper, bool
    ):
        raise ValueError("requireNonSystemPaper must be a boolean")
    if scope_guard is not None and not isinstance(scope_guard, dict):
        raise ValueError("scopeGuard must be an object")
    if scope_guard is not None and if_folder_identifier is not None:
        raise ValueError("compose accepts scopeGuard or ifFolderIdentifier, not both")

    payload: dict = {"action": "compose_note", "mode": mode, "blocks": normalized}

    if mode in ("append", "prepend"):
        if normalized[0].get("type") == "title":
            raise ValueError(f"{mode} does not accept a title block")
        create_only_fields = [
            name
            for name, value in (
                ("title", title),
                ("folder", folder),
                ("account", account),
            )
            if value is not None
        ]
        if create_only_fields:
            raise ValueError(
                f"{mode} does not accept create-only fields: {', '.join(create_only_fields)}"
            )
        if not identifier:
            raise ValueError(f"{mode} requires --id (the target note identifier)")
        payload["identifier"] = identifier
        if dry_run:
            payload["dryRun"] = True
        if if_revision is not None:
            payload["ifRevision"] = if_revision
        if if_folder_identifier is not None:
            payload["ifFolderIdentifier"] = if_folder_identifier
        if scope_guard is not None:
            payload["scopeGuard"] = scope_guard
        if preserve_attachments:
            _validate_attachment_preserving_blocks(normalized)
            if insert_before is not None:
                if mode != "append":
                    raise ValueError(
                        "insertBefore is valid only for attachment-preserving append"
                    )
                payload["insertBefore"] = insert_before
            if dry_run:
                if if_attachment_snapshot_digest is not None:
                    raise ValueError(
                        "attachment-preserving compose dry-run does not accept "
                        "ifAttachmentSnapshotDigest"
                    )
            elif if_revision is None or if_attachment_snapshot_digest is None:
                raise ValueError(
                    "attachment-preserving compose apply requires both ifRevision "
                    "and ifAttachmentSnapshotDigest from an identical dry run"
                )
            payload["preserveAttachments"] = True
        elif if_attachment_snapshot_digest is not None:
            raise ValueError("ifAttachmentSnapshotDigest requires preserveAttachments")
        elif insert_before is not None:
            raise ValueError("insertBefore requires preserveAttachments")
        if if_attachment_snapshot_digest is not None:
            payload["ifAttachmentSnapshotDigest"] = if_attachment_snapshot_digest
        if require_non_system_paper:
            payload["requireNonSystemPaper"] = True
    else:  # create
        if identifier is not None:
            raise ValueError(
                "create does not accept an identifier; remove --id/identifier"
            )
        if (
            dry_run is not None
            or if_revision is not None
            or if_folder_identifier is not None
            or if_attachment_snapshot_digest is not None
            or preserve_attachments is not None
            or insert_before is not None
            or require_non_system_paper is not None
        ):
            raise ValueError(
                "create does not support dryRun/--dry-run, ifRevision/--if-revision, "
                "ifFolderIdentifier/--if-folder-identifier, "
                "ifAttachmentSnapshotDigest/--if-attachment-snapshot-digest, "
                "preserveAttachments/--preserve-attachments, "
                "insertBefore/--insert-before-heading, or "
                "requireNonSystemPaper/--require-non-system-paper"
            )
        has_title_block = bool(normalized and normalized[0].get("type") == "title")
        if title is not None and has_title_block:
            raise ValueError(
                "create accepts exactly one title source: use top-level 'title' "
                "or a leading title block, not both"
            )
        has_title = title is not None or has_title_block
        if not has_title:
            raise ValueError(
                "create requires a title: pass --title, set a 'title' key in the "
                "document, or include a leading {'type': 'title'} block"
            )
        if title is not None:
            payload["title"] = title
        if folder:
            payload["folder"] = folder
        if account:
            payload["account"] = account
        if scope_guard is not None:
            payload["scopeGuard"] = scope_guard

    return payload


def _validate_document(document: dict, label: str) -> None:
    unknown = sorted(set(document) - _DOCUMENT_KEYS)
    if unknown:
        raise ValueError(f"{label} has unknown field(s): {', '.join(unknown)}")
    if "identifier" in document and "id" in document:
        raise ValueError(f"{label} must use exactly one of 'identifier' or 'id'")

    if "mode" in document:
        mode = document["mode"]
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)} (got {mode!r})")

    for field_name in _DOCUMENT_STRING_FIELDS:
        if field_name in document:
            value = document[field_name]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

    if "blocks" in document and not isinstance(document["blocks"], list):
        raise ValueError("'blocks' must be a JSON array")
    for field_name in (
        "dryRun",
        "preserveAttachments",
        "requireNonSystemPaper",
    ):
        if field_name in document and not isinstance(document[field_name], bool):
            raise ValueError(f"{field_name} must be a boolean")
    if "ifRevision" in document:
        if_revision = document["ifRevision"]
        if not isinstance(if_revision, str) or not if_revision.strip():
            raise ValueError("ifRevision must be a non-empty string")
    if "ifFolderIdentifier" in document:
        folder_identifier = document["ifFolderIdentifier"]
        if not isinstance(folder_identifier, str) or not folder_identifier.strip():
            raise ValueError("ifFolderIdentifier must be a non-empty string")
    if "scopeGuard" in document and not isinstance(document["scopeGuard"], dict):
        raise ValueError("scopeGuard must be an object")
    if "ifAttachmentSnapshotDigest" in document:
        digest = document["ifAttachmentSnapshotDigest"]
        if not isinstance(digest, str) or not digest.strip():
            raise ValueError("ifAttachmentSnapshotDigest must be a non-empty string")
    if "insertBefore" in document and not isinstance(document["insertBefore"], dict):
        raise ValueError("insertBefore must be an object")


def _normalize_attachment_preserving_insert_before(selector: dict) -> dict:
    """Normalize the one guarded placement selector compose supports.

    This is deliberately narrower than generic edit. It can only insert before
    one exact body Heading, and only the attachment-preserving compose path may
    use it.
    """

    if not isinstance(selector, dict):
        raise ValueError("insertBefore must be an object")
    allowed = {
        "kind",
        "text",
        "scope",
        "match",
        "occurrence",
        "expectedCount",
        "expectedStyle",
    }
    unknown = sorted(set(selector) - allowed)
    if unknown:
        raise ValueError(f"insertBefore contains unknown field {unknown[0]!r}")
    required = {
        "kind": "text",
        "scope": "body",
        "match": "equals",
        "expectedStyle": "heading",
    }
    for field, expected in required.items():
        if selector.get(field) != expected:
            raise ValueError(f"insertBefore.{field} must be {expected!r}")
    text = selector.get("text")
    if (
        not isinstance(text, str)
        or not text
        or any(character in text for character in ("\r", "\n", "\ufffc"))
    ):
        raise ValueError(
            "insertBefore.text must be a non-empty paragraph literal without "
            "newlines or attachment glyphs"
        )
    occurrence = selector.get("occurrence")
    expected_count = selector.get("expectedCount")
    for field, value in (
        ("occurrence", occurrence),
        ("expectedCount", expected_count),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= 10_000
        ):
            raise ValueError(
                f"insertBefore.{field} must be an integer from 1 through 10000"
            )
    if occurrence > expected_count:
        raise ValueError("insertBefore.occurrence must not exceed expectedCount")
    return {
        "kind": "text",
        "text": text,
        "scope": "body",
        "match": "equals",
        "occurrence": occurrence,
        "expectedCount": expected_count,
        "expectedStyle": "heading",
    }


def _validate_attachment_preserving_blocks(blocks: list[dict]) -> None:
    """Keep the attachment-preserving write surface text-only.

    Existing attachments are frozen by the native helper. Incoming blocks may
    not create a divider, rich card, file, table, or any other attachment,
    because doing so would make an unchanged attachment snapshot the wrong
    postcondition.
    """

    for index, block in enumerate(blocks):
        block_type = block.get("type")
        if block_type in {"divider", "attachment", "table"}:
            raise ValueError(
                f"block {index} ({block_type}): attachment-preserving compose "
                "accepts text and inline hyperlinks only"
            )
        if block_type == "link" and block.get("linkMode", "rich") == "rich":
            raise ValueError(
                f"block {index} (link): attachment-preserving compose rejects "
                "rich link cards; use raw or hyperlink mode"
            )
        runs = list(block.get("runs") or [])
        for item in block.get("items") or []:
            if isinstance(item, dict):
                runs.extend(item.get("runs") or [])
        if any(run.get("noteLink") for run in runs):
            raise ValueError(
                f"block {index}: attachment-preserving compose does not accept "
                "noteLink runs; use link --mode note"
            )


def _normalize_block(block, index: int) -> dict:
    # Bare string shorthand: treat a lone string as a body paragraph.
    if isinstance(block, str):
        return {"type": "body", "text": block}
    if not isinstance(block, dict):
        raise ValueError(f"block {index}: must be an object or a string")

    raw_type = block.get("type")
    if not isinstance(raw_type, str) or not raw_type:
        raise ValueError(f"block {index}: 'type' must be a non-empty string")
    block_type = _TYPE_ALIASES.get(raw_type, raw_type)

    if block_type in _TEXT_TYPES:
        return _normalize_text_block(block, block_type, index)
    if block_type in _LIST_TYPES:
        return _normalize_list_block(block, block_type, index)
    if block_type == "checklist":
        return _normalize_checklist_block(block, index)
    if block_type == "divider":
        return {"type": "divider"}
    if block_type == "link":
        return _normalize_link_block(block, index)
    if block_type == "attachment":
        return _normalize_attachment_block(block, index)
    if block_type == "table":
        return _normalize_table_block(block, index)

    raise ValueError(f"block {index}: unknown block type {raw_type!r}")


def _normalize_text_block(block: dict, block_type: str, index: int) -> dict:
    out: dict = {"type": block_type}
    has_text = block.get("text") is not None
    has_runs = block.get("runs") is not None
    if has_text == has_runs:
        raise ValueError(
            f"block {index} ({block_type}): requires exactly one of 'text' or 'runs'"
        )
    if has_runs:
        out["runs"] = _normalize_runs(
            block["runs"], index, f"block {index} ({block_type})"
        )
        has_content = True
    else:
        if not isinstance(block["text"], str):
            raise ValueError(f"block {index} ({block_type}): 'text' must be a string")
        out["text"] = block["text"]
        has_content = bool(out["text"].strip())
    if block_type == "title" and (
        not has_content
        or ("runs" in out and not "".join(run["text"] for run in out["runs"]).strip())
    ):
        raise ValueError(f"block {index} (title): must contain non-empty text")
    return out


def _normalize_list_block(block: dict, block_type: str, index: int) -> dict:
    if block.get("runs") is not None:
        raise ValueError(
            f"block {index} ({block_type}): rich list content belongs in an item 'runs' array"
        )
    has_items = block.get("items") is not None
    has_text = block.get("text") is not None
    if has_items == has_text:
        raise ValueError(
            f"block {index} ({block_type}): requires exactly one of 'items' or 'text'"
        )
    items_raw = block["items"] if has_items else [block["text"]]
    if not isinstance(items_raw, list):
        raise ValueError(f"block {index} ({block_type}): 'items' must be a list")
    if not items_raw:
        raise ValueError(f"block {index} ({block_type}): 'items' must be non-empty")
    out: dict = {
        "type": block_type,
        "items": [_normalize_item(item, index) for item in items_raw],
    }
    if block.get("start") is not None:
        if block_type != "numbered":
            raise ValueError(f"block {index} ({block_type}): only a numbered list takes 'start'")
        out["start"] = _whole_number(block["start"], 1, MAX_LIST_START, f"block {index} (numbered): 'start'")
    return out


def _whole_number(value: object, minimum: int, maximum: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be a whole number from {minimum} to {maximum}")
    return value


def _normalize_checklist_block(block: dict, index: int) -> dict:
    if block.get("runs") is not None:
        raise ValueError(
            f"block {index} (checklist): rich list content belongs in an item 'runs' array"
        )
    has_items = block.get("items") is not None
    has_text = block.get("text") is not None
    if has_items == has_text:
        raise ValueError(
            f"block {index} (checklist): requires exactly one of 'items' or 'text'"
        )
    items_raw = block["items"] if has_items else [block["text"]]
    if not isinstance(items_raw, list):
        raise ValueError(f"block {index} (checklist): 'items' must be a list")
    if not items_raw:
        raise ValueError(f"block {index} (checklist): 'items' must be non-empty")

    checked_arr = block.get("checked")
    if checked_arr is not None and not isinstance(checked_arr, list):
        raise ValueError(
            f"block {index} (checklist): 'checked' must be a list of booleans"
        )
    if checked_arr is not None:
        if len(checked_arr) not in (0, len(items_raw)):
            raise ValueError(
                f"block {index} (checklist): 'checked' must be empty or match items length"
            )
        if not all(isinstance(value, bool) for value in checked_arr):
            raise ValueError(
                f"block {index} (checklist): 'checked' must contain only booleans"
            )
        if any(isinstance(item, dict) and "checked" in item for item in items_raw):
            raise ValueError(
                f"block {index} (checklist): use either top-level 'checked' "
                "or per-item 'checked', not both"
            )

    def parallel_checked(i: int) -> bool:
        if checked_arr is not None and i < len(checked_arr):
            return bool(checked_arr[i])
        return False

    items: list[dict] = []
    for i, item in enumerate(items_raw):
        if isinstance(item, str):
            items.append({"text": item, "checked": parallel_checked(i)})
        elif isinstance(item, dict):
            label = f"block {index} (checklist): item {i}"
            text, runs = _item_text_and_runs(item, index, label)
            if not isinstance(text, str):
                raise ValueError(f"{label} 'text' must be a string")
            if "checked" in item:
                if not isinstance(item["checked"], bool):
                    raise ValueError(
                        f"block {index} (checklist): item {i} 'checked' must be a boolean"
                    )
                checked = item["checked"]
            else:
                checked = parallel_checked(i)
            entry: dict = {"text": text, "checked": checked}
            if runs is not None:
                entry["runs"] = runs
                _require_runs_match_text(entry["text"], entry["runs"], label)
            if item.get("indent") is not None:
                entry["indent"] = _whole_number(item["indent"], 0, MAX_ITEM_INDENT, f"{label} 'indent'")
            items.append(entry)
        else:
            raise ValueError(
                f"block {index} (checklist): item {i} must be a string or object"
            )
    # One checklist row is one paragraph; a line break inside an item would
    # make Notes show two rows that share a single checkbox.
    for i, entry in enumerate(items):
        if any(mark in entry["text"] for mark in ("\n", "\r", "\u2028", "\u2029")):
            raise ValueError(
                f"block {index} (checklist): item {i} cannot contain CR, LF, "
                "or other line breaks; use a separate item for each row"
            )
    return {"type": "checklist", "items": items}


_LINK_MODES = ("rich", "raw", "hyperlink")


def _normalize_link_block(block: dict, index: int) -> dict:
    url = block.get("url")
    if not url or not isinstance(url, str):
        raise ValueError(f"block {index} (link): requires a 'url'")
    link_mode = block.get("linkMode")
    mode_alias = block.get("mode")
    if link_mode is not None and mode_alias is not None and link_mode != mode_alias:
        raise ValueError(f"block {index} (link): 'linkMode' and 'mode' cannot disagree")
    mode = link_mode if link_mode is not None else mode_alias
    if mode is not None:
        if not isinstance(mode, str) or mode not in _LINK_MODES:
            raise ValueError(
                f"block {index} (link): linkMode {mode!r} must be one of {', '.join(_LINK_MODES)}"
            )
    out: dict = {
        "type": "link",
        "url": validate_note_url(
            url,
            rich=(mode or "rich") == "rich",
            label=f"block {index} link URL",
        ),
    }
    if mode is not None:
        out["linkMode"] = mode
    text = block.get("text")
    if mode == "hyperlink" and (not isinstance(text, str) or not text):
        raise ValueError(
            f"block {index} (link): hyperlink mode requires non-empty 'text'"
        )
    if text is not None:
        if not isinstance(text, str):
            raise ValueError(f"block {index} (link): 'text' must be a string")
        out["text"] = text
    return out


def _normalize_attachment_block(block: dict, index: int) -> dict:
    out: dict = {"type": "attachment"}
    file_path = block.get("file")
    pasteboard = block.get("pasteboard")
    if pasteboard is not None and not isinstance(pasteboard, bool):
        raise ValueError(f"block {index} (attachment): 'pasteboard' must be a boolean")
    if file_path is not None and (not isinstance(file_path, str) or not file_path):
        raise ValueError(
            f"block {index} (attachment): 'file' must be a non-empty string"
        )
    has_file = bool(file_path)
    has_pasteboard = pasteboard is True
    if has_pasteboard and os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
        raise ValueError(
            f"block {index} (attachment): hosted pasteboard input requires a caller-provided file capability"
        )
    if has_file == has_pasteboard:
        raise ValueError(
            f"block {index} (attachment): requires exactly one of non-empty "
            "'file' or 'pasteboard': true"
        )
    if has_file:
        if file_path.startswith("notesctl-capability:"):
            out["file"] = file_path
        elif os.environ.get("NOTESCTL_CAPABILITY_HOST_ACTIVE") == "1":
            raise ValueError(
                f"block {index} (attachment): requires a caller-provided file capability"
            )
        else:
            out["file"] = os.path.abspath(os.path.expanduser(file_path))
    else:
        out["pasteboard"] = True
    filename = block.get("filename")
    if filename is not None:
        if not isinstance(filename, str) or not filename:
            raise ValueError(
                f"block {index} (attachment): 'filename' must be a non-empty string"
            )
        out["filename"] = validate_attachment_filename(
            filename, label=f"block {index} attachment filename"
        )
    uti = block.get("uti")
    if uti is not None:
        if not isinstance(uti, str) or not uti:
            raise ValueError(
                f"block {index} (attachment): 'uti' must be a non-empty string"
            )
        out["uti"] = uti
    return out


def normalize_table_rows(rows: object, label: str) -> list[list[str]]:
    """Validate table rows and turn every scalar cell into its cell text."""
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        raise ValueError(f"{label}: 'rows' must be a list of lists (rows of cells)")
    if any(isinstance(cell, (dict, list)) for row in rows for cell in row):
        raise ValueError(f"{label}: cells must be scalar JSON values")
    return [["" if cell is None else str(cell) for cell in row] for row in rows]


def _normalize_table_block(block: dict, index: int) -> dict:
    rows = normalize_table_rows(block.get("rows"), f"block {index} (table)")
    return {"type": "table", "rows": rows}


def _normalize_item(item, index: int) -> dict:
    if isinstance(item, str):
        return {"text": item}
    if isinstance(item, dict):
        label = f"block {index}: list item"
        text, runs = _item_text_and_runs(item, index, label)
        if not isinstance(text, str):
            raise ValueError(f"{label} 'text' must be a string")
        out: dict = {"text": text}
        if runs is not None:
            out["runs"] = runs
            _require_runs_match_text(out["text"], out["runs"], label)
        if item.get("indent") is not None:
            out["indent"] = _whole_number(item["indent"], 0, MAX_ITEM_INDENT, f"{label} 'indent'")
        return out
    raise ValueError(f"block {index}: list item must be a string or object")


def _item_text_and_runs(item: dict, index: int, label: str) -> tuple[object, list[dict] | None]:
    """An object list item's text and normalized runs. Runs alone stand for their joined text."""
    runs = _normalize_runs(item["runs"], index, label) if item.get("runs") is not None else None
    text = item.get("text")
    if text is None and runs is not None:
        text = "".join(run["text"] for run in runs)
    return text, runs


def _normalize_note_link_run(run: dict, index: int) -> dict:
    """A whole-note link chip: ``{"noteLink": "<note UUID>"}`` and nothing else.

    Notes draws the chip from the target note's current title, so the run
    takes no text and no formatting.
    """
    target = run["noteLink"]
    if not isinstance(target, str) or not NOTE_UUID_RE.match(target):
        raise ValueError(f"block {index}: run noteLink must be a note UUID")
    extra = sorted(key for key in run if key != "noteLink" and run[key] not in (None, "", False))
    if extra:
        raise ValueError(
            f"block {index}: a noteLink run takes no other fields ({', '.join(extra)}); "
            "Notes shows the target note's title"
        )
    return {"text": "", "noteLink": target.upper()}


def normalize_run(run, index: int = 0, *, allow_note_link: bool = False) -> dict:
    """Normalize one public compose inline run for reuse by structured editors.

    Only compose passes ``allow_note_link``: a note-link chip needs an inline
    attachment, which the paragraph editors do not create.
    """
    if isinstance(run, str):
        run = {"text": run}
    if not isinstance(run, dict):
        raise ValueError(f"block {index}: run must be a string or object")
    if run.get("noteLink") is not None:
        if not allow_note_link:
            raise ValueError(
                f"block {index}: noteLink runs work only in compose; "
                "use compose or link --mode note"
            )
        return _normalize_note_link_run(run, index)
    text = run.get("text")
    if not isinstance(text, str):
        raise ValueError(f"block {index}: run 'text' must be a string")
    out: dict = {"text": text}
    for flag in _RUN_FLAGS:
        if flag in run and not isinstance(run[flag], bool):
            raise ValueError(f"block {index}: run {flag!r} must be a boolean")
        if run.get(flag):
            out[flag] = True
    superscript = run.get("superscript")
    if superscript is not None:
        if isinstance(superscript, bool) or superscript not in (1, -1):
            raise ValueError(f"block {index}: run superscript must be 1 (raised) or -1 (lowered)")
        out["superscript"] = superscript
    highlight = run.get("highlight")
    if highlight is not None:
        if not isinstance(highlight, str) or highlight not in _HIGHLIGHTS:
            raise ValueError(
                f"block {index}: run highlight {highlight!r} is invalid; "
                f"choose from {', '.join(sorted(_HIGHLIGHTS))}"
            )
        out["highlight"] = highlight
    color = run.get("color")
    if color is not None:
        if not isinstance(color, str) or not _COLOR_RE.match(color):
            raise ValueError(f"block {index}: run color {color!r} must match #RRGGBB")
        out["color"] = color
    link = run.get("link")
    if link is not None:
        if not isinstance(link, str) or not link:
            raise ValueError(f"block {index}: run link must be a non-empty string")
        out["link"] = validate_note_url(link, label=f"block {index} run link")
    return out


def _normalize_runs(runs, index: int, label: str) -> list[dict]:
    if not isinstance(runs, list) or not runs:
        raise ValueError(f"{label}: 'runs' must be a non-empty list")
    normalized = [normalize_run(run, index, allow_note_link=True) for run in runs]
    if not any(run["text"] or run.get("noteLink") for run in normalized):
        raise ValueError(f"{label}: 'runs' must contain text")
    return normalized


def _require_runs_match_text(text: str, runs: list[dict], label: str) -> None:
    """Reject two conflicting representations of one rich list item."""
    if "".join(run["text"] for run in runs) != text:
        raise ValueError(f"{label}: 'text' must equal the concatenated run text")


def normalize_blocks(blocks: list) -> list[dict]:
    """Normalize an ordered block array and enforce document-level invariants."""
    normalized = [_normalize_block(block, index) for index, block in enumerate(blocks)]
    title_indexes = [
        index for index, block in enumerate(normalized) if block.get("type") == "title"
    ]
    if len(title_indexes) > 1:
        raise ValueError("blocks may contain at most one title block")
    if title_indexes and title_indexes[0] != 0:
        raise ValueError("a title block must be the first block")
    return normalized

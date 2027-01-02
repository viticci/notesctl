"""The MCP tool catalog: dedicated NotesCTL tools plus the notesctl_run escape hatch.

Each tool maps validated arguments to a notesctl argv. Tool JSON is the same
as ``notesctl <command> --json``; the executor adds ``--json --no-color``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from .. import preferences
from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .results import LONG_RESULT_BYTE_LIMIT, RESULT_BYTE_LIMIT, fit_note, shape_show_result, strip_local_paths
from .schema import (
    COMPACT_EDIT_OPERATION, EDIT_OPERATION, TOOL_OUTPUT_SCHEMA, array_prop, boolean_prop, integer_prop, object_schema, string_prop,
)
from .ui_actions import actions_for_tool
from .uploads import FILE_INPUT

ArgvBuilder = Callable[[dict[str, Any]], list[str]]

READ_ONLY = "readOnly"
WRITE = "write"
DESTRUCTIVE = "destructive"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    capability: str  # readOnly | write | destructive
    argv: ArgvBuilder
    idempotent: bool | None = None  # None: same as read_only
    profile: str = "noteRows"  # widget layout: noteRows | semanticResult
    stages_file: bool = False  # the executor stages the call's one file as STAGED_FILE first
    shape_result: Callable[[Any], Any] | None = None  # applied to a successful result
    shape_for_call: Callable[[dict[str, Any], Any], Any] | None = None  # the same, given the call's arguments
    result_limit: int = RESULT_BYTE_LIMIT  # larger JSON results come back as clipped text
    long_read: bool = False  # can take minutes and changes nothing: runs apart from other calls and can be stopped
    fetches_links: bool = False  # can write rich link cards, which download the page when mcp.rich-links is on

    @property
    def read_only(self) -> bool:
        return self.capability == READ_ONLY

    @property
    def destructive(self) -> bool:
        return self.capability == DESTRUCTIVE

    @property
    def actions(self) -> list[dict[str, Any]]:
        return actions_for_tool(self.name)

    def descriptor(self, *, files: bool = False) -> dict[str, Any]:
        """The tools/list entry, without widget linkage.

        A client with the Files extension (``files``) is offered ``file``, which its
        app fills in, instead of base64 the model would have to type. Others never
        see ``file``. Calls may use either, whatever was listed.
        """

        schema = self.input_schema
        if self.stages_file:
            hidden = "data_base64" if files else "file"
            schema = {**schema, "properties": {k: v for k, v in schema["properties"].items() if k != hidden}}
        idempotent = self.read_only if self.idempotent is None else self.idempotent
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "outputSchema": TOOL_OUTPUT_SCHEMA,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": idempotent,
                "openWorldHint": self.fetches_links and bool(preferences.get(preferences.MCP_RICH_LINKS)),
            },
        }


# ── Shared argument schemas ──────────────────────────────────────────────────

# Every client pays for these words on every tool that takes the argument, and
# Codex hides a plugin's tools past a size limit (see plugin.INSTRUCTIONS).
NOTE_ID = string_prop("The note's numeric `id` or UUID.", max_length=128)
NOTE_UUID = string_prop("The note's UUID: `identifier` from a read tool.", max_length=128)
FOLDER_IDENTIFIER = string_prop("The note's `folderIdentifier` from a read tool.", max_length=512)
FOLDER = string_prop("Folder display name or exact identifier.", max_length=4096)
ACCOUNT = string_prop("Account display name or exact identifier.", max_length=4096)
POSITION = string_prop("append adds after the existing body; prepend adds before it.", enum=["append", "prepend"])
BLOCKS = {
    "type": "array",
    "description": (
        "Ordered NotesCTL blocks, up to 64 KiB encoded. Each has a type: heading, subheading, body, quote, or code "
        "(text or runs), bulleted, dashed, numbered (start), or checklist (items; indent nests), divider, "
        "link (url, text), or table "
        "(rows: a list of rows of cell text). Notes adds no space between blocks: "
        "start with a blank line, {\"type\": \"body\", \"text\": \"\"}, and put one between every two blocks. "
        "No attachment blocks, and no file, "
        "path, or pasteboard input. A link is a plain hyperlink; linkMode rich, a card that downloads the page, "
        "needs the mcp.rich-links preference. To link to another note, add a run of only {\"noteLink\": "
        "\"<note UUID>\"} to a text block's runs; Notes shows that note's title."
    ),
    "minItems": 1,
    "maxItems": 250,
    "items": {"type": "object"},
}
OPERATIONS = {
    "type": "array",
    "description": "Ordered edit operations, up to 64 KiB encoded, applied together.",
    "minItems": 1,
    "maxItems": 256,
    "items": EDIT_OPERATION,
}
# An apply call repeats what its preview was given; the preview explains the format.
SAME_POSITION = {**POSITION, "description": "The preview's position."}
SAME_BLOCKS = {**BLOCKS, "description": "The preview's blocks, unchanged."}
SAME_OPERATIONS = {**OPERATIONS, "description": "The preview's operations, unchanged.", "items": COMPACT_EDIT_OPERATION}
# What the Codex plugin lists in their place; its skill has the details.
PLUGIN_SHAPES = (
    (OPERATIONS, {
        **OPERATIONS,
        "description": "Edits. Defaults: scope body, match substring. The skill explains them.",
        "items": COMPACT_EDIT_OPERATION,
    }),
    (SAME_OPERATIONS, {**SAME_OPERATIONS, "items": {"type": "object"}}),
)
TAGS = array_prop("Native tag names, with or without a leading #.", min_items=1, max_items=64)
PRESERVE_ATTACHMENTS = boolean_prop(
    "For a note with attachments: freeze and verify every existing one. Text blocks only (no divider, link, or "
    "table). revisionBefore then also carries the attachment snapshot."
)
FILE_SOURCE = {
    "mac_path": string_prop(
        "Absolute path of a file already on the Mac that runs NotesCTL, never a path on the client's device. "
        "It must be in an mcp.attach-roots folder (default ~/Desktop, ~/Documents, ~/Downloads), not in a hidden "
        "folder, and not be a symbolic link. At most 64 MiB.",
        max_length=1024,
    ),
    "data_base64": string_prop(
        "The file's bytes in base64, at most 3 MiB decoded. Needs filename.",
        max_length=4_194_304,
    ),
    "file": FILE_INPUT,
    "filename": string_prop(
        "Filename with its extension. Defaults to the file's own name.",
        max_length=255,
    ),
    "uti": string_prop("Uniform type identifier, such as com.adobe.pdf. Inferred if omitted.", max_length=512),
}
STAGED_FILE = "_staged_file"  # set by the executor, never by a client (schemas reject unknown keys)
BATCH_OPERATION = string_prop("trash moves to Recently Deleted.", enum=["move", "trash"])
BATCH_FOLDER = string_prop(
    "Destination folder identifier from notesctl_folders; move only. Same in preview and apply.",
    max_length=512,
)
BATCH_NOTES = {
    "type": "array",
    "description": (
        "Notes to change, each at most once, with both values copied from read results."
    ),
    "minItems": 1,
    "maxItems": 100,
    "items": {
        "type": "object",
        "properties": {
            "identifier": {"type": "string", "maxLength": 128},
            "folderIdentifier": {"type": "string", "maxLength": 512},
        },
        "required": ["identifier", "folderIdentifier"],
        "additionalProperties": False,
    },
}
BATCH_ITEMS = {
    "type": "array",
    "description": "The items array from notesctl_preview_batch, unchanged.",
    "minItems": 1,
    "maxItems": 100,
    "items": {
        "type": "object",
        "properties": {
            "identifier": {"type": "string", "maxLength": 128},
            "ifRevision": {"type": "string", "maxLength": 1024},
            "ifFolderIdentifier": {"type": "string", "maxLength": 512},
        },
        "required": ["identifier", "ifRevision", "ifFolderIdentifier"],
        "additionalProperties": False,
    },
}
CHECKLIST_TARGET = {
    "match": string_prop("The item whose text contains this.", max_length=4096),
    "index": integer_prop("The `index` notesctl_show puts on the item, not its place in blocks.", minimum=0),
    "expected_text": string_prop(
        "With index: the item's text as shown. The write is refused if it changed.",
        max_length=4096,
    ),
}


def _revision_before(preview_tool: str) -> dict[str, Any]:
    return string_prop(f"revisionBefore from {preview_tool}, unchanged.", min_length=1, max_length=512)


# ── argv builders ────────────────────────────────────────────────────────────


def _json_arg(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# Keys the capability planner turns into a read of a local file or the clipboard.
LOCAL_INPUT_KEYS = frozenset({"file", "filePath", "pasteboard", "fromPasteboard"})


def check_mcp_content(name: str, value: Any, *, default_links: bool = False) -> None:
    """Refuse content an MCP caller may not send; with default_links, make mode-less links plain.

    Attachments and file, path, or pasteboard keys would read a local file or the
    clipboard. A rich link card makes this Mac download the linked page, so it
    needs the mcp.rich-links preference. A link block with no mode would be a
    rich card: dedicated tools rewrite it in place as a plain hyperlink
    (default_links), and notesctl_run, which cannot rewrite argv, refuses it.
    """

    rich_allowed: bool | None = None
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            if item.get("type") == "attachment" or LOCAL_INPUT_KEYS.intersection(item):
                raise JsonRpcError(
                    INVALID_PARAMS, f"Argument {name} must not contain attachment blocks or file, path, or pasteboard input"
                )
            if item.get("type") == "link":
                mode = item.get("linkMode", item.get("mode"))
                if mode is None and default_links:
                    item["linkMode"] = "hyperlink"
                    if item.get("text") in (None, "") and isinstance(item.get("url"), str):
                        item["text"] = item["url"]
                elif mode in (None, "rich"):
                    if rich_allowed is None:
                        rich_allowed = bool(preferences.get(preferences.MCP_RICH_LINKS))
                    if not rich_allowed:
                        raise JsonRpcError(
                            INVALID_PARAMS,
                            f"Argument {name} holds a rich link, which makes this Mac download the page. Use "
                            "linkMode hyperlink or raw, or ask the user to turn on the mcp.rich-links preference.",
                        )
            stack.extend(item.values())


def _content_arg(name: str, value: Any) -> str:
    """Encode blocks or operations after check_mcp_content, before anything reads a file or the clipboard."""

    value = json.loads(_json_arg(value))  # a private copy: link blocks may be rewritten
    check_mcp_content(name, value, default_links=True)
    return _json_arg(value)


def _opt(argv: list[str], flag: str, value: Any) -> None:
    # One --flag=value item: argparse reads a separate value such as "-draft" as an unknown option.
    if value not in (None, ""):
        argv.append(f"{flag}={value}")


def _literal(*parts: str) -> ArgvBuilder:
    return lambda _arguments: list(parts)


def _search_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["search"]
    query = str(arguments.get("query") or "")
    account = arguments.get("account")
    _opt(argv, "--limit", arguments.get("limit"))
    _opt(argv, "--scan-limit", arguments.get("scan_limit"))
    _opt(argv, "--folder", arguments.get("folder"))
    if account:
        if '"' in str(account):
            # Refused rather than escaped, so the account reaches the query exactly as given.
            raise JsonRpcError(INVALID_PARAMS, "Argument account must not contain double quotes")
        wrapped = f'account:"{account}"'
        query = f"{wrapped} AND ({query})" if query else wrapped
    if query:
        argv.append(f"--query={query}")  # the = form keeps a query that starts with - as the value
    return argv


def _recent_argv(arguments: dict[str, Any]) -> list[str]:
    if arguments.get("since") and arguments.get("changed_after"):
        raise JsonRpcError(INVALID_PARAMS, "Pass since or changed_after, not both")
    argv = ["recent"]
    _opt(argv, "--limit", arguments.get("limit"))
    _opt(argv, "--folder", arguments.get("folder"))
    _opt(argv, "--since", arguments.get("since"))
    _opt(argv, "--changed-after", arguments.get("changed_after"))
    return argv


def _shape_show(arguments: dict[str, Any], result: Any) -> Any:
    return fit_note(
        shape_show_result(result),
        markdown_only=arguments.get("format") == "markdown",
        offset=arguments.get("offset"),
    )


def _attachments_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["attachments", "--note-id", str(arguments["note_id"])]
    if arguments.get("first_image"):
        argv.append("--first-image")
    return argv


def _transcribe_audio_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["transcribe", str(arguments["note_id"])]
    _opt(argv, "--locale", arguments.get("locale"))
    return argv


def _links_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["links"]
    _opt(argv, "--note-id", arguments.get("note_id"))
    _opt(argv, "--account", arguments.get("account"))
    _opt(argv, "--folder", arguments.get("folder"))
    if arguments.get("include_inline"):
        argv.append("--include-inline")
    return argv


def _sync_status_argv(arguments: dict[str, Any]) -> list[str]:
    if bool(arguments.get("note_id")) == bool(arguments.get("receipt")):
        raise JsonRpcError(INVALID_PARAMS, "Pass either note_id or receipt")
    argv = ["sync-status"]
    _opt(argv, "--note", arguments.get("note_id"))
    _opt(argv, "--receipt", arguments.get("receipt"))
    _opt(argv, "--wait", arguments.get("wait"))
    return argv


def _create_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["compose", "--mode", "create"]
    _opt(argv, "--title", arguments.get("title"))
    _opt(argv, "--folder", arguments.get("folder"))
    _opt(argv, "--account", arguments.get("account"))
    argv.extend(["--blocks", _content_arg("blocks", arguments["blocks"])])
    return argv


# An attachment-preserving compose is guarded twice natively: the note revision
# and the attachment snapshot digest. MCP returns both as one revisionBefore so
# the apply call (and the widget's Apply button) passes a single value unchanged.
# Both values look like "sha256:<hex>", so "|" (never in either) separates them.
PRESERVED_REVISION_PREFIX = "attachments-v1:"
PRESERVED_REVISION_SEPARATOR = "|"


def _combine_preserved_revision(result: Any) -> Any:
    """Fold attachmentSnapshotDigest into revisionBefore on an attachment-preserving preview."""

    if not isinstance(result, dict) or result.get("preserveAttachments") is not True:
        return result
    revision, digest = result.get("revisionBefore"), result.get("attachmentSnapshotDigest")
    if not (isinstance(revision, str) and isinstance(digest, str) and revision and digest):
        return result
    return {**result, "revisionBefore": f"{PRESERVED_REVISION_PREFIX}{revision}{PRESERVED_REVISION_SEPARATOR}{digest}"}


def _split_preserved_revision(value: str) -> tuple[str, str] | None:
    """Split a combined revisionBefore back into the note revision and the attachment digest."""

    if not value.startswith(PRESERVED_REVISION_PREFIX):
        return None
    revision, _, digest = value[len(PRESERVED_REVISION_PREFIX):].partition(PRESERVED_REVISION_SEPARATOR)
    if not revision or not digest or PRESERVED_REVISION_SEPARATOR in digest:
        raise JsonRpcError(INVALID_PARAMS, "revision_before is malformed; pass the preview's revisionBefore unchanged")
    return revision, digest


def _add_content_argv(*, dry_run: bool) -> ArgvBuilder:
    def build(arguments: dict[str, Any]) -> list[str]:
        argv = [
            "compose", "--mode", str(arguments["position"]), "--id", str(arguments["note_uuid"]),
            "--blocks", _content_arg("blocks", arguments["blocks"]),
            "--if-folder-identifier", str(arguments["folder_identifier"]), "--require-non-system-paper",
        ]
        if dry_run:
            if arguments.get("preserve_attachments"):
                argv.append("--preserve-attachments")
            argv.append("--dry-run")
            return argv
        revision = str(arguments["revision_before"])
        preserved = _split_preserved_revision(revision)
        if preserved:
            argv.extend([
                "--preserve-attachments", "--if-revision", preserved[0],
                "--if-attachment-snapshot-digest", preserved[1],
            ])
        else:
            argv.extend(["--if-revision", revision])
        return argv

    return build


def _edit_argv(*, dry_run: bool) -> ArgvBuilder:
    def build(arguments: dict[str, Any]) -> list[str]:
        argv = [
            "--private", "edit", str(arguments["note_uuid"]), "--operations", _content_arg("operations", arguments["operations"]),
            "--if-folder-identifier", str(arguments["folder_identifier"]), "--require-non-system-paper",
        ]
        if dry_run:
            argv.append("--dry-run")
        else:
            argv.extend(["--if-revision", str(arguments["revision_before"])])
        return argv

    return build


def _import_markdown_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["import-markdown", f"--text={arguments['markdown']}"]
    _opt(argv, "--title", arguments.get("title"))
    _opt(argv, "--folder", arguments.get("folder"))
    _opt(argv, "--line-breaks", arguments.get("line_breaks"))
    if arguments.get("private"):
        argv.insert(0, "--private")
    return argv


def _looks_like_uuid(value: str) -> bool:
    parts = value.strip().split("-")
    return [len(part) for part in parts] == [8, 4, 4, 4, 12] and all(
        char in "0123456789abcdefABCDEF" for part in parts for char in part
    )


def _move_argv(arguments: dict[str, Any]) -> list[str]:
    note_id = str(arguments["note_id"])
    if note_id.strip().isdigit():
        raise JsonRpcError(
            INVALID_PARAMS,
            "notesctl_move needs the note UUID (identifier in read results) or an x-coredata Automation id, not a numeric id",
        )
    argv = ["move", note_id, f"--folder={arguments['folder']}"]
    if arguments.get("private") or _looks_like_uuid(note_id):
        argv.insert(0, "--private")
        _opt(argv, "--if-folder-identifier", arguments.get("folder_identifier"))
    if arguments.get("dry_run"):
        argv.append("--dry-run")
    _opt(argv, "--if-revision", arguments.get("revision_before"))
    return argv


def _mkfolder_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["mkfolder"]
    _opt(argv, "--account", arguments.get("account"))
    if arguments.get("parent"):
        argv.insert(0, "--private")
        _opt(argv, "--parent", arguments["parent"])
    elif arguments.get("private"):
        argv.insert(0, "--private")
    # Options first, then "--": a folder name that starts with - is a name, not an option.
    return [*argv, "--", str(arguments["name"])]


def _guarded(command: str, *, items_key: str | None = None) -> ArgvBuilder:
    """Private single-note commands: ``--private <command> <uuid> [items...] --if-folder-identifier <id>``."""

    def build(arguments: dict[str, Any]) -> list[str]:
        argv = ["--private", command, "--if-folder-identifier", str(arguments["folder_identifier"])]
        if command == "checklist" and arguments.get("checked"):
            argv.append("--checked")
        if command in ("check", "uncheck"):
            _opt(argv, "--match", arguments.get("match"))
            _opt(argv, "--index", arguments.get("index"))
            _opt(argv, "--expect-text", arguments.get("expected_text"))
        # Options first, then "--": a tag or checklist item that starts with - is text, not an option.
        argv.extend(["--", str(arguments["note_uuid"])])
        if items_key:
            argv.extend(str(item) for item in arguments[items_key])
        return argv

    return build


def _trash_argv(*, dry_run: bool) -> ArgvBuilder:
    def build(arguments: dict[str, Any]) -> list[str]:
        # The attachment-aware revision covers attachment payloads too, so notes
        # with images, tables, or link cards can be trashed like any other.
        argv = [
            "--private", "delete", str(arguments["note_uuid"]),
            "--if-folder-identifier", str(arguments["folder_identifier"]), "--preserve-attachments",
        ]
        if dry_run:
            argv.append("--dry-run")
        else:
            argv.extend(["--if-revision", str(arguments["revision_before"])])
        return argv

    return build


def _staged_source(arguments: dict[str, Any]) -> list[str]:
    staged = arguments[STAGED_FILE]
    argv = ["--file", staged["path"], f"--filename={staged['filename']}"]
    if arguments.get("uti"):
        argv.append(f"--uti={arguments['uti']}")
    return argv


def _attach_file_argv(arguments: dict[str, Any]) -> list[str]:
    return [
        "--private", "attach", "--id", str(arguments["note_uuid"]),
        "--if-folder-identifier", str(arguments["folder_identifier"]), *_staged_source(arguments),
    ]


def _create_with_attachment_argv(arguments: dict[str, Any]) -> list[str]:
    argv = ["--private", "attach", f"--title={arguments['title']}"]
    if arguments.get("folder"):
        argv.append(f"--folder={arguments['folder']}")
    return [*argv, *_staged_source(arguments)]


def _batch_argv(*, dry_run: bool) -> ArgvBuilder:
    """``--private batch move|delete --items [...]``: validate every target before anything runs."""

    def build(arguments: dict[str, Any]) -> list[str]:
        operation = str(arguments["operation"])
        folder = arguments.get("folder")
        if (operation == "move") != bool(folder):
            raise JsonRpcError(INVALID_PARAMS, "folder is required for move and not allowed for trash")
        entries = arguments["notes" if dry_run else "items"]
        keys = ("identifier", "folderIdentifier") if dry_run else ("identifier", "ifRevision", "ifFolderIdentifier")
        items, seen = [], set()
        for index, entry in enumerate(entries):
            where = f"{'notes' if dry_run else 'items'}[{index}]"
            if not isinstance(entry, dict) or set(entry) != set(keys):
                raise JsonRpcError(INVALID_PARAMS, f"{where} must have exactly {', '.join(keys)}")
            if any(not isinstance(entry[key], str) or not entry[key].strip() or len(entry[key]) > 1024 for key in keys):
                raise JsonRpcError(INVALID_PARAMS, f"{where} values must be non-empty strings")
            if not _looks_like_uuid(entry["identifier"]):
                raise JsonRpcError(INVALID_PARAMS, f"{where}.identifier must be an exact note UUID")
            canonical = entry["identifier"].strip().upper()
            if canonical in seen:
                raise JsonRpcError(INVALID_PARAMS, f"{where} repeats a note; each note may appear once")
            seen.add(canonical)
            if dry_run:
                items.append({"identifier": entry["identifier"], "ifFolderIdentifier": entry["folderIdentifier"]})
            else:
                items.append(dict(entry))
        argv = ["--private", "batch", "move" if operation == "move" else "delete", "--items", _json_arg(items)]
        if folder:
            argv.extend(["--folder", str(folder)])
        if dry_run:
            argv.append("--dry-run")
        return argv

    return build


def _run_argv(arguments: dict[str, Any]) -> list[str]:
    return [str(item) for item in arguments.get("args") or []]


# ── Catalog ──────────────────────────────────────────────────────────────────

_EMPTY = object_schema({})
_NOTE_ONLY = object_schema({"note_id": NOTE_ID}, required=["note_id"])
_GUARDED_NOTE = object_schema({"note_uuid": NOTE_UUID, "folder_identifier": FOLDER_IDENTIFIER}, required=["note_uuid", "folder_identifier"])

TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        "notesctl_doctor",
        "Check NotesCTL",
        "Check host readiness, permissions, and the next repair step.",
        object_schema({"verbose": boolean_prop("Include full diagnostics.")}),
        READ_ONLY, lambda args: ["doctor", "--verbose"] if args.get("verbose") else ["doctor"],
        profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_capabilities",
        "Get NotesCTL Capabilities",
        "Report which private-API features (deep writes, native tags, smart folders) are available right now. "
        "Call it before a feature-gated write such as notesctl_add_tags.",
        _EMPTY, READ_ONLY, _literal("capabilities"), profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_accounts",
        "List Notes Accounts",
        "List Apple Notes accounts with their exact identifiers, for choosing a destination.",
        _EMPTY, READ_ONLY, _literal("accounts"), profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_folders",
        "List Notes Folders",
        "List physical and smart folders as a tree, with the exact identifiers guarded writes require.",
        _EMPTY, READ_ONLY, _literal("folders", "--tree"), profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_tags",
        "List Notes Tags",
        "List the native hashtags Apple Notes has detected.",
        _EMPTY, READ_ONLY, _literal("tags"), profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_search",
        "Find Notes",
        "Search Apple Notes with NotesCTL's query language: plain text, or Boolean queries with folder:, "
        "account:, tag:, date, and facet filters. Rows carry id, identifier, folderIdentifier, and a body preview.",
        object_schema(
            {
                "query": string_prop("Text or Boolean NotesCTL query.", max_length=4096),
                "limit": integer_prop("Maximum matches.", minimum=1, maximum=250, default=25),
                "scan_limit": integer_prop("Maximum notes to scan.", minimum=1, maximum=10_000, default=5000),
                "folder": FOLDER,
                "account": ACCOUNT,
            },
            required=["query"],
        ),
        READ_ONLY, _search_argv,
    ),
    ToolSpec(
        "notesctl_recent",
        "Get Recently Modified Notes",
        "List notes newest first, optionally only those modified after since. To page through every change, "
        "pass changed_after='start', then the last row's changeCursor: rows come oldest first, and an empty "
        "page means you are caught up. A note that syncs late with an older date is not reported.",
        object_schema(
            {
                "limit": integer_prop("Maximum notes.", minimum=1, maximum=10_000, default=25),
                "folder": FOLDER,
                "since": string_prop(
                    "ISO date/datetime, or a prior row's modifiedCheckpoint. Newest first; not a page cursor.",
                    max_length=256,
                ),
                "changed_after": string_prop(
                    "start, or the previous page's last changeCursor. Oldest first.",
                    max_length=256,
                ),
            }
        ),
        READ_ONLY, _recent_argv,
    ),
    ToolSpec(
        "notesctl_show",
        "Get Note",
        "Return one note as JSON: title, identifier, folderIdentifier, markdown, and "
        "blocks with indexed checklist items. Attachment file paths are omitted. "
        "A long note leaves out fields listed in omittedFields.",
        object_schema(
            {
                "note_id": NOTE_ID,
                "format": string_prop("markdown: only identifiers, details, and Markdown.", enum=["full", "markdown"]),
                "offset": integer_prop("page.nextOffset from the previous page of a very long note.", minimum=0),
            },
            required=["note_id"],
        ),
        READ_ONLY, lambda a: ["show", str(a["note_id"])], shape_for_call=_shape_show,
    ),
    ToolSpec(
        "notesctl_attachments",
        "List Note Attachments",
        "List one note's attachment metadata. Do not relay local file paths to the user or to other tools.",
        object_schema(
            {
                "note_id": NOTE_ID,
                "first_image": boolean_prop("Report only the note's lead image in body order."),
            },
            required=["note_id"],
        ),
        READ_ONLY, _attachments_argv, profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_links",
        "List Note Links",
        "List inline, card, native note, and section links for one note, account, or folder. "
        "include_inline also scans note bodies and is slower.",
        object_schema(
            {
                "note_id": NOTE_ID,
                "account": ACCOUNT,
                "folder": FOLDER,
                "include_inline": boolean_prop("Also scan note bodies for inline links."),
            }
        ),
        READ_ONLY, _links_argv, profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_table",
        "Get Note Tables",
        "Decode the native table attachments in one note as JSON.",
        _NOTE_ONLY, READ_ONLY, lambda a: ["table", str(a["note_id"])], profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_transcribe",
        "Get Stored Note Transcript",
        "Return the transcript Apple Notes already stored for an audio note. This does not run speech recognition.",
        _NOTE_ONLY, READ_ONLY, lambda a: ["transcribe", str(a["note_id"]), "--stored"],
    ),
    ToolSpec(
        "notesctl_transcribe_audio",
        "Transcribe Note Audio",
        "Run speech recognition on a note's audio, entirely on this Mac. Use it only when notesctl_transcribe finds "
        "no stored transcript. It can take minutes, and other NotesCTL calls wait until it ends. Needs macOS 26 and "
        "the Speech Recognition permission. Nothing is saved to the note.",
        object_schema(
            {
                "note_id": NOTE_ID,
                "locale": string_prop("Language spoken in the recording, such as it-IT. Default en-US.", max_length=64),
            },
            required=["note_id"],
        ),
        READ_ONLY, _transcribe_audio_argv, profile="semanticResult", result_limit=LONG_RESULT_BYTE_LIMIT, long_read=True,
    ),
    ToolSpec(
        "notesctl_open_link",
        "Get Note Deep Link",
        "Return the applenotes:// deep link for one note without launching Notes.",
        _NOTE_ONLY, READ_ONLY, lambda a: ["open", str(a["note_id"])], profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_sync_status",
        "Check Note Sync",
        "Say whether this Mac has uploaded a note or one write to iCloud. Pass note_id or receipt. "
        "It can't see other devices.",
        object_schema({
            "note_id": NOTE_ID,
            "receipt": string_prop("syncReceipt from a write.", max_length=1024),
            "wait": integer_prop("Seconds to wait while pending.", minimum=0, maximum=30),
        }),
        READ_ONLY, _sync_status_argv, profile="semanticResult",
    ),
    ToolSpec(
        "notesctl_create",
        "Create Note",
        "Create a note from an ordered array of NotesCTL blocks.",
        object_schema(
            {
                "title": string_prop("Title of the new note.", max_length=4096),
                "blocks": BLOCKS,
                "folder": FOLDER,
                "account": ACCOUNT,
            },
            required=["title", "blocks"],
        ),
        WRITE, _create_argv, idempotent=False, fetches_links=True,
    ),
    ToolSpec(
        "notesctl_preview_add_content",
        "Preview Adding Content to Note",
        "Validate appending or prepending blocks to a note without changing it. Returns revisionBefore for "
        "notesctl_add_content. A note with images, files, tables, drawings, or link cards fails with "
        "unsupported_note unless preserve_attachments is true.",
        object_schema(
            {
                "note_uuid": NOTE_UUID,
                "folder_identifier": FOLDER_IDENTIFIER,
                "position": POSITION,
                "blocks": BLOCKS,
                "preserve_attachments": PRESERVE_ATTACHMENTS,
            },
            required=["note_uuid", "folder_identifier", "position", "blocks"],
        ),
        READ_ONLY, _add_content_argv(dry_run=True), shape_result=_combine_preserved_revision,
    ),
    ToolSpec(
        "notesctl_add_content",
        "Add Content to Note",
        "Append or prepend blocks to a note, only if it still matches revision_before and is still in "
        "folder_identifier. After a preserve_attachments preview, every existing attachment must also be "
        "unchanged, and is verified after saving.",
        object_schema(
            {
                "note_uuid": NOTE_UUID,
                "folder_identifier": FOLDER_IDENTIFIER,
                "position": SAME_POSITION,
                "blocks": SAME_BLOCKS,
                "revision_before": _revision_before("notesctl_preview_add_content"),
            },
            required=["note_uuid", "folder_identifier", "position", "blocks", "revision_before"],
        ),
        WRITE, _add_content_argv(dry_run=False), idempotent=False, fetches_links=True,
    ),
    ToolSpec(
        "notesctl_attach_file",
        "Attach File to Note",
        "Add one file to the end of a note, if it is still in folder_identifier. Pass the file as mac_path "
        "(already on this Mac) or upload its bytes. The rest of the note is untouched. Returns the attachment "
        "identifier and the saved copy's verified sha256 and size.",
        object_schema(
            {"note_uuid": NOTE_UUID, "folder_identifier": FOLDER_IDENTIFIER, **FILE_SOURCE},
            required=["note_uuid", "folder_identifier"],
        ),
        WRITE, _attach_file_argv, idempotent=False, profile="semanticResult",
        stages_file=True, shape_result=strip_local_paths,
    ),
    ToolSpec(
        "notesctl_create_with_attachment",
        "Create Note with Attachment",
        "Create a note that holds one file, in a single save. Pass the file as mac_path (already on this Mac) "
        "or upload its bytes. If an error carries an identifier, the note exists: inspect it, because a retry "
        "would create another note.",
        object_schema(
            {
                "title": string_prop("Title of the new note.", min_length=1, max_length=4096),
                "folder": FOLDER,
                **FILE_SOURCE,
            },
            required=["title"],
        ),
        WRITE, _create_with_attachment_argv, idempotent=False, profile="semanticResult",
        stages_file=True, shape_result=strip_local_paths,
    ),
    ToolSpec(
        "notesctl_import_markdown",
        "Import Markdown Note",
        "Create a note from Markdown text. Pass private true for native checklists and the note's UUID in the "
        "result. Without it, Notes.app writes the note and task items become plain text.",
        object_schema(
            {
                "markdown": string_prop("Markdown source for one note.", max_length=65536),
                "title": string_prop("Title of the new note.", max_length=4096),
                "folder": string_prop("Folder name, or with private also its exact identifier.", max_length=4096),
                "private": boolean_prop("Use the private importer."),
                "line_breaks": string_prop("What a single newline becomes.", enum=["space", "soft", "paragraph"]),
            },
            required=["markdown", "title"],
        ),
        WRITE, _import_markdown_argv, idempotent=False,
    ),
    ToolSpec(
        "notesctl_move",
        "Move Note",
        "Move one note to a folder: call with dry_run first, then again with the returned revisionBefore as "
        "revision_before. A UUID note_id uses the guarded private path (also pass folder_identifier); an "
        "x-coredata Automation id uses Notes.app.",
        object_schema(
            {
                "note_id": string_prop(
                    "Note UUID (`identifier` in read results), or an x-coredata Automation id.",
                    max_length=128,
                ),
                "folder": string_prop("Destination folder display name or exact identifier.", max_length=4096),
                "folder_identifier": FOLDER_IDENTIFIER,
                "private": boolean_prop("Force the private path."),
                "dry_run": boolean_prop("Plan without writing."),
                "revision_before": _revision_before("a dry_run move"),
            },
            required=["note_id", "folder"],
        ),
        WRITE, _move_argv, idempotent=False,
    ),
    ToolSpec(
        "notesctl_mkfolder",
        "Create Folder",
        "Create a Notes folder. Passing parent uses the private path.",
        object_schema(
            {
                "name": string_prop("Folder name.", max_length=4096),
                "account": string_prop(
                    "Account display name, or on the private path its exact identifier.",
                    max_length=4096,
                ),
                "parent": string_prop("Parent folder display name or exact identifier.", max_length=512),
                "private": boolean_prop("Use the private path."),
            },
            required=["name"],
        ),
        WRITE, _mkfolder_argv, idempotent=False,
    ),
    ToolSpec(
        "notesctl_preview_edit",
        "Preview Note Edit",
        "Validate edit operations against a note without changing it. Returns revisionBefore for "
        "notesctl_apply_edit.",
        object_schema(
            {"note_uuid": NOTE_UUID, "folder_identifier": FOLDER_IDENTIFIER, "operations": OPERATIONS},
            required=["note_uuid", "folder_identifier", "operations"],
        ),
        READ_ONLY, _edit_argv(dry_run=True),
    ),
    ToolSpec(
        "notesctl_apply_edit",
        "Apply Note Edit",
        "Apply edit operations to a note, only if it still matches revision_before and is still in "
        "folder_identifier.",
        object_schema(
            {
                "note_uuid": NOTE_UUID,
                "folder_identifier": FOLDER_IDENTIFIER,
                "operations": SAME_OPERATIONS,
                "revision_before": _revision_before("notesctl_preview_edit"),
            },
            required=["note_uuid", "folder_identifier", "operations", "revision_before"],
        ),
        DESTRUCTIVE, _edit_argv(dry_run=False), idempotent=False, fetches_links=True,
    ),
    ToolSpec(
        "notesctl_add_tags",
        "Add Tags to Note",
        "Add native hashtags to a note. Requires features.nativeTags.available from notesctl_capabilities.",
        object_schema(
            {"note_uuid": NOTE_UUID, "folder_identifier": FOLDER_IDENTIFIER, "tags": TAGS},
            required=["note_uuid", "folder_identifier", "tags"],
        ),
        WRITE, _guarded("add-tag", items_key="tags"), idempotent=True,
    ),
    ToolSpec(
        "notesctl_remove_tags",
        "Remove Tags from Note",
        "Remove native hashtags from a note. Requires features.nativeTags.available from notesctl_capabilities.",
        object_schema(
            {"note_uuid": NOTE_UUID, "folder_identifier": FOLDER_IDENTIFIER, "tags": TAGS},
            required=["note_uuid", "folder_identifier", "tags"],
        ),
        DESTRUCTIVE, _guarded("remove-tag", items_key="tags"), idempotent=False,
    ),
    ToolSpec(
        "notesctl_checklist_add",
        "Add Checklist Items",
        "Append native checklist items to a note.",
        object_schema(
            {
                "note_uuid": NOTE_UUID,
                "folder_identifier": FOLDER_IDENTIFIER,
                "items": array_prop("Checklist item text.", min_items=1, max_items=128),
                "checked": boolean_prop("Add the items already checked."),
            },
            required=["note_uuid", "folder_identifier", "items"],
        ),
        WRITE, _guarded("checklist", items_key="items"), idempotent=False,
    ),
    ToolSpec(
        "notesctl_check",
        "Check Checklist Item",
        "Check one checklist item, by index or by matching text.",
        object_schema({**_GUARDED_NOTE["properties"], **CHECKLIST_TARGET}, required=["note_uuid", "folder_identifier"]),
        WRITE, _guarded("check"), idempotent=True,
    ),
    ToolSpec(
        "notesctl_uncheck",
        "Uncheck Checklist Item",
        "Uncheck one checklist item, by index or by matching text.",
        object_schema({**_GUARDED_NOTE["properties"], **CHECKLIST_TARGET}, required=["note_uuid", "folder_identifier"]),
        WRITE, _guarded("uncheck"), idempotent=True,
    ),
    ToolSpec("notesctl_pin", "Pin Note", "Pin one note.", _GUARDED_NOTE, WRITE, _guarded("pin"), idempotent=True),
    ToolSpec("notesctl_unpin", "Unpin Note", "Unpin one note.", _GUARDED_NOTE, WRITE, _guarded("unpin"), idempotent=True),
    ToolSpec(
        "notesctl_preview_trash",
        "Preview Moving Note to Recently Deleted",
        "Plan moving a note to Recently Deleted without changing it. Returns revisionBefore for notesctl_trash.",
        _GUARDED_NOTE, READ_ONLY, _trash_argv(dry_run=True),
    ),
    ToolSpec(
        "notesctl_trash",
        "Move Note to Recently Deleted",
        "Move a note to Recently Deleted, only if it still matches revision_before. Confirm with the user first.",
        object_schema(
            {
                "note_uuid": NOTE_UUID,
                "folder_identifier": FOLDER_IDENTIFIER,
                "revision_before": _revision_before("notesctl_preview_trash"),
            },
            required=["note_uuid", "folder_identifier", "revision_before"],
        ),
        DESTRUCTIVE, _trash_argv(dry_run=False), idempotent=False,
    ),
    ToolSpec(
        "notesctl_preview_batch",
        "Preview Moving or Trashing Notes",
        "Plan moving up to 100 notes to one folder, or to Recently Deleted, without changing anything. Returns "
        "items for notesctl_apply_batch, plus a result per note; a note that cannot be planned is reported and "
        "left out of items.",
        object_schema(
            {"operation": BATCH_OPERATION, "notes": BATCH_NOTES, "folder": BATCH_FOLDER},
            required=["operation", "notes"],
        ),
        READ_ONLY, _batch_argv(dry_run=True), profile="semanticResult", result_limit=LONG_RESULT_BYTE_LIMIT,
    ),
    ToolSpec(
        "notesctl_apply_batch",
        "Move or Trash Notes",
        "Apply a batch reviewed by notesctl_preview_batch, one note at a time; confirm with the user first. "
        "Not atomic. A note that changed since the preview is refused and the rest continue. An uncertain "
        "outcome stops the batch: later notes come back skipped with prior_item_indeterminate, unattempted.",
        object_schema(
            {"operation": BATCH_OPERATION, "items": BATCH_ITEMS, "folder": BATCH_FOLDER},
            required=["operation", "items"],
        ),
        DESTRUCTIVE, _batch_argv(dry_run=False), idempotent=False, profile="semanticResult",
        result_limit=LONG_RESULT_BYTE_LIMIT,
    ),
    ToolSpec(
        "notesctl_run",
        "Run NotesCTL Command",
        "Run any other notesctl command with exact argv items (no shell); --json is added automatically. Prefer "
        "a dedicated tool when one exists. Read-only commands always work; transcribe needs --stored. Write "
        "commands, and options that write files or drive Notes.app (export --output/--assets-dir, attachments "
        "--export-dir, paper --png/--from-svg/--drawing-json, open --launch, reveal), need the mcp.run-writes "
        "preference. Every path must be absolute and inside the mcp.attach-roots folders. Always refused: delete, "
        "edit, batch without --dry-run, rmfolder, attach, config, permissions, onboard, mcp, smart-folder, "
        "template, paragraph-link, workspace, --unguarded, checklist --replace, compose or import-markdown --file "
        "PATH (use --file - with stdin), attachment blocks, and rich links unless mcp.rich-links is on.",
        object_schema(
            {
                "args": array_prop("Exact notesctl argv items, for example [\"stats\"].", max_items=256),
                "stdin": string_prop("Text passed to notesctl's standard input.", max_length=65536),
            }
        ),
        DESTRUCTIVE, _run_argv, idempotent=False, profile="semanticResult", fetches_links=True,
    ),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {tool.name: tool for tool in TOOLS}

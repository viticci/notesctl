"""Declarative security boundary policy for the NotesCTL capability host.

This module is deliberately data-only.  It describes every CLI surface that
can name a filesystem object, carry a nested path or URL, consume caller-local
state, or select NotesCTL-owned mutable state.  Tests compare this policy with
the production parser and routing tables so a new field cannot silently cross
the signed capability protocol.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ParserFieldPolicy:
    """Security classification for one argparse destination."""

    command: str
    dest: str
    options: tuple[str, ...]
    surface: str
    owner: str
    access: str
    transport: str
    hosted: bool
    note: str

    @property
    def key(self) -> tuple[str, str]:
        return self.command, self.dest


@dataclass(frozen=True)
class PartialCommandPolicy:
    """Hosted/local split for a command whose actions have different scope."""

    command: str
    selector_dest: str
    selector_type: str
    selector_default: str | None
    hosted_actions: frozenset[str]
    local_actions: frozenset[str]
    native_transaction_actions: frozenset[str]
    app_state: str
    note: str


@dataclass(frozen=True)
class ProtocolOperationPolicy:
    """A non-CLI host operation with an exact, path-free payload schema."""

    operation: str
    payload_key: str
    actions: frozenset[str]
    owner: str
    filesystem_paths: str
    note: str


# These fields are present on many parsers and cannot select a resource.
# They are excluded from the exact per-command manifest below; any new field is
# included automatically and therefore fails the manifest test until reviewed.
UNIVERSAL_BENIGN_FIELDS = frozenset(
    {
        "command",
        "config_action",
        "format",
        "help",
        "json",
        "no_color",
        "paragraph_action",
        "private",
        "template_action",
    }
)


# Every remaining argparse destination in the current parser.  The manifest is
# intentionally exact: adding a field anywhere requires an explicit review.
EXPECTED_PARSER_FIELDS: dict[str, frozenset[str]] = {
    "<root>": frozenset({"apple_terminal", "version"}),
    "batch": frozenset({"operation", "items", "folder", "dry_run", "timeout"}),
    "add-table": frozenset(
        {"identifier", "if_folder_identifier", "rows", "scope_guard"}
    ),
    "add-tag": frozenset({"identifier", "if_folder_identifier", "scope_guard", "tags"}),
    "append": frozenset({"unguarded", "if_revision", "dry_run", "note_ref", "text", "timeout", "title"}),
    "attach": frozenset(
        {
            "file",
            "filename",
            "folder",
            "from_pasteboard",
            "if_folder_identifier",
            "note_ref",
            "scope_guard",
            "title",
            "uti",
        }
    ),
    "attachments": frozenset({"export_dir", "first_image", "note_id"}),
    "check": frozenset(
        {"expect_text", "identifier", "if_folder_identifier", "index", "match", "scope_guard"}
    ),
    "checklist": frozenset(
        {
            "checked",
            "identifier",
            "if_folder_identifier",
            "items",
            "replace",
            "scope_guard",
        }
    ),
    "compose": frozenset(
        {"unguarded",
            "account",
            "blocks",
            "dry_run",
            "file",
            "folder",
            "if_attachment_snapshot_digest",
            "if_folder_identifier",
            "if_revision",
            "insert_before_expected_count",
            "insert_before_heading",
            "insert_before_occurrence",
            "mode",
            "note_ref",
            "preserve_attachments",
            "require_non_system_paper",
            "scope_guard",
            "timeout",
            "title",
        }
    ),
    "config/get": frozenset({"name"}),
    "config/set": frozenset({"name", "value"}),
    "config/unset": frozenset({"name"}),
    "create": frozenset(
        {"account", "body", "folder", "scope_guard", "timeout", "title"}
    ),
    "delete": frozenset(
        {"preserve_attachments", "unguarded",
            "dry_run",
            "guard_note",
            "if_folder_identifier",
            "if_guard_revision",
            "if_revision",
            "note_ref",
            "scope_guard",
            "timeout",
        }
    ),
    "doctor": frozenset({"verbose"}),
    "drawing": frozenset({"note_id", "svg"}),
    "edit": frozenset(
        {"unguarded",
            "blocks",
            "blocks_file",
            "dry_run",
            "expected_count",
            "file",
            "identifier",
            "if_folder_identifier",
            "if_revision",
            "insert_after",
            "insert_after_style",
            "match",
            "new",
            "occurrence",
            "old",
            "operations",
            "require_non_system_paper",
            "scope",
            "scope_guard",
            "timeout",
        }
    ),
    "export": frozenset(
        {
            "assets_dir",
            "export_format",
            "folder",
            "limit",
            "no_embed_assets",
            "no_header",
            "note_id",
            "output",
            "template",
            "template_file",
        }
    ),
    "fetch-attachment": frozenset({"note_id", "attachment_identifier", "max_bytes"}),
    "reveal": frozenset({"identifier", "kind", "note_id", "separately"}),
    "folders": frozenset({"include_deleted", "tree"}),
    "completion": frozenset({"shell"}),
    "help": frozenset({"topic"}),
    "highlight": frozenset(
        {"color", "identifier", "if_folder_identifier", "match", "scope_guard"}
    ),
    "import-markdown": frozenset(
        {"unguarded", "if_revision", "dry_run",
            "append_ref",
            "append_title",
            "file",
            "folder",
            "if_folder_identifier",
            "line_breaks",
            "scope_guard",
            "text",
            "timeout",
            "title",
        }
    ),
    "link": frozenset(
        {
            "after_match",
            "folder",
            "if_folder_identifier",
            "link_target",
            "mode",
            "note_ref",
            "scope_guard",
            "text",
            "timeout",
            "title",
            "url",
        }
    ),
    "link-section": frozenset(
        {
            "clear_existing_section_links",
            "heading",
            "identifier",
            "if_folder_identifier",
            "paragraph_id",
            "position",
            "scope_guard",
            "target",
        }
    ),
    "links": frozenset({"account", "folder", "include_inline", "note_id"}),
    "mkfolder": frozenset({"account", "name", "parent", "scope_guard", "timeout"}),
    "move": frozenset(
        {"unguarded", "if_revision", "dry_run", "folder", "if_folder_identifier", "note_ref", "scope_guard", "timeout"}
    ),
    "mcp/config": frozenset({"copy", "for_client", "snippet_format"}),
    "mcp/doctor": frozenset({"dry_run", "fix"}),
    "mcp/install": frozenset(
        {
            "all_clients",
            "client_flags",
            "clients",
            "detected",
            "dry_run",
            "https_port",
            "path",
            "port",
            "restart_claude",
            "root_key",
            "write_config",
            "yes",
        }
    ),
    "mcp/probe": frozenset({"isolate"}),
    "mcp/remove": frozenset(
        {"all_clients", "client_flags", "clients", "detected", "dry_run", "yes"}
    ),
    "mcp/serve": frozenset({"client", "http", "isolate", "verbose"}),
    "mcp/token": frozenset({"rotate"}),
    "mcp/uninstall": frozenset(
        {"all_clients", "client_flags", "clients", "detected", "dry_run", "yes"}
    ),
    "notes": frozenset({"changed_after", "folder", "include_deleted", "limit", "since", "word_counts"}),
    "onboard": frozenset({"yes"}),
    "open": frozenset({"launch", "note_id"}),
    "paper": frozenset(
        {
            "analyze_svg",
            "allow_svg_loss",
            "drawing_json",
            "from_svg",
            "if_folder_identifier",
            "if_svg_analysis",
            "note_id",
            "png_out",
            "scope_guard",
            "svg",
        }
    ),
    "paragraph-link/create": frozenset(
        {
            "contains",
            "folder",
            "label",
            "link_type",
            "match",
            "no_onboard",
            "note_ref",
            "occurrence",
            "paragraph",
            "resilient",
        }
    ),
    "paragraph-link/delete": frozenset({"anchor"}),
    "paragraph-link/heal": frozenset({"anchor"}),
    "paragraph-link/open": frozenset({"anchor"}),
    "paragraph-link/resolve": frozenset({"anchor"}),
    "paragraph-link/setup": frozenset({"enable", "no_ui"}),
    "paragraph-link/show": frozenset({"anchor"}),
    "permissions": frozenset({"target"}),
    "pin": frozenset({"identifier", "if_folder_identifier", "scope_guard"}),
    "pinned": frozenset({"limit", "word_counts"}),
    "prepend": frozenset({"unguarded", "if_revision", "dry_run", "note_ref", "text", "timeout", "title"}),
    "quick-notes": frozenset({"limit", "word_counts"}),
    "recent": frozenset({"changed_after", "folder", "include_deleted", "limit", "since", "word_counts"}),
    "remove-tag": frozenset(
        {"identifier", "if_folder_identifier", "scope_guard", "tags"}
    ),
    "rename": frozenset({"identifier", "scope_guard", "title"}),
    "rmfolder": frozenset(
        {
            "dry_run",
            "identifier",
            "if_account_identifier",
            "if_parent_identifier",
            "if_revision",
            "if_root",
            "if_title",
        }
    ),
    "search": frozenset(
        {
            "all",
            "folder",
            "limit",
            "query",
            "scan_limit",
            "structured_query",
            "word_counts", "report",
        }
    ),
    "show": frozenset({"markdown", "note_id", "wrap"}),
    "smart-folder/create": frozenset(
        {
            "account",
            "if_current_query_json",
            "parent",
            "query_json",
            "repair_existing",
            "scope_guard",
            "title",
        }
    ),
    "smart-folder/delete": frozenset(
        {
            "dry_run",
            "identifier",
            "if_account_identifier",
            "if_current_query_json",
            "if_parent_identifier",
            "if_revision",
            "if_root",
            "if_title",
        }
    ),
    "sync-nudge": frozenset({"timeout", "wait"}),
    "sync-push": frozenset({"timeout", "verify_folders"}),
    "sync-status": frozenset({"note_id", "receipt", "wait"}),
    "table": frozenset({"note_id"}),
    "template/delete": frozenset({"name"}),
    "template/editor": frozenset(
        {
            "editor_template",
            "file",
            "idle_timeout",
            "no_open",
            "port",
            "service_url",
            "tailnet",
            "tailnet_port",
        }
    ),
    "template/save": frozenset({"file", "force", "name"}),
    "template/show": frozenset({"name"}),
    "template/validate": frozenset({"file", "name"}),
    "transcribe": frozenset({"locale", "note_id", "stored"}),
    "trash": frozenset({"all", "limit"}),
    "uncheck": frozenset(
        {"expect_text", "identifier", "if_folder_identifier", "index", "match", "scope_guard"}
    ),
    "unpin": frozenset({"identifier", "if_folder_identifier", "scope_guard"}),
    "workspace": frozenset({"request"}),
}


PARSER_FIELD_POLICIES = (
    ParserFieldPolicy(
        "batch", "items", ("--items",), "structured-inline-input",
        "caller", "authorize", "bounded-protocol-argument", True,
        "At most 100 exact note UUIDs with revision and folder guards; no nested paths or URLs.",
    ),
    ParserFieldPolicy(
        "workspace", "request", ("--request",), "structured-inline-input",
        "caller", "read", "bounded-protocol-argument", True,
        "At most 64 KiB of JSON naming one read-only workspace operation; values are identifiers and filters, never paths.",
    ),
    ParserFieldPolicy(
        "attach",
        "file",
        ("--file",),
        "file-input",
        "caller",
        "read",
        "client-file-capability",
        True,
        "Exact attachment source opened by the caller.",
    ),
    ParserFieldPolicy(
        "attach",
        "from_pasteboard",
        ("--from-pasteboard",),
        "pasteboard",
        "caller",
        "read",
        "client-pasteboard-to-file-capability",
        True,
        "Pasteboard is read before dispatch; the host receives only bytes by descriptor.",
    ),
    ParserFieldPolicy(
        "attach",
        "filename",
        ("--filename",),
        "path-component",
        "caller",
        "metadata",
        "validated-component",
        True,
        "Logical attachment filename; separators and traversal are rejected.",
    ),
    ParserFieldPolicy(
        "attach",
        "uti",
        ("--uti",),
        "type-identifier",
        "caller",
        "metadata",
        "bounded-inert-string",
        True,
        "Uniform Type Identifier metadata; it is never resolved as a path.",
    ),
    ParserFieldPolicy(
        "attachments",
        "export_dir",
        ("--export-dir",),
        "directory-output",
        "caller",
        "create-children",
        "client-directory-capability",
        True,
        "Existing or client-created exact export directory.",
    ),
    ParserFieldPolicy(
        "compose",
        "file",
        ("--file",),
        "structured-file-input",
        "caller",
        "read",
        "client-json-capability",
        True,
        "JSON is normalized client-side, including nested attachment paths.",
    ),
    ParserFieldPolicy(
        "compose",
        "blocks",
        ("--blocks",),
        "structured-inline-input",
        "caller",
        "read",
        "client-normalized-json",
        True,
        "Inline JSON is normalized client-side before transport.",
    ),
    ParserFieldPolicy(
        "edit",
        "file",
        ("--file",),
        "structured-file-input",
        "caller",
        "read",
        "client-json-capability",
        True,
        "Edit document normalized into an anonymous descriptor.",
    ),
    ParserFieldPolicy(
        "edit",
        "blocks",
        ("--blocks",),
        "structured-inline-input",
        "caller",
        "read",
        "client-normalized-json",
        True,
        "Inline replacement blocks normalized client-side.",
    ),
    ParserFieldPolicy(
        "edit",
        "blocks_file",
        ("--blocks-file",),
        "structured-file-input",
        "caller",
        "read",
        "client-json-capability",
        True,
        "Block array normalized into an anonymous descriptor.",
    ),
    ParserFieldPolicy(
        "edit",
        "operations",
        ("--operations",),
        "structured-inline-input",
        "caller",
        "read",
        "client-normalized-json",
        True,
        "Operations and nested replacement blocks normalized client-side.",
    ),
    ParserFieldPolicy(
        "export",
        "output",
        ("--output",),
        "file-output",
        "caller",
        "write",
        "client-file-capability",
        True,
        "Client owns staging, atomic replacement, and the display receipt.",
    ),
    ParserFieldPolicy(
        "export",
        "template",
        ("--template",),
        "saved-template",
        "notesctl-app-state",
        "read",
        "fixed-host-app-state-name",
        True,
        "Validated slug selects NotesCTL's fixed template store, never a path.",
    ),
    ParserFieldPolicy(
        "export",
        "template_file",
        ("--template-file",),
        "structured-file-input",
        "caller",
        "read",
        "client-json-capability",
        True,
        "Portable template bytes are descriptor-backed; '-' is consumed by the client.",
    ),
    ParserFieldPolicy(
        "export",
        "assets_dir",
        ("--assets-dir",),
        "directory-output",
        "caller",
        "create-children",
        "client-directory-capability",
        True,
        "Template assets use a directory descriptor and validated relative components.",
    ),
    ParserFieldPolicy(
        "import-markdown",
        "file",
        ("--file",),
        "file-input",
        "caller",
        "read",
        "client-file-capability",
        True,
        "Markdown source opened by the caller.",
    ),
    ParserFieldPolicy(
        "link",
        "url",
        (),
        "url",
        "caller",
        "embed",
        "validated-non-local-url",
        True,
        "file/data/javascript and other local or active schemes are rejected.",
    ),
    ParserFieldPolicy(
        "paper",
        "analyze_svg",
        ("--analyze-svg",),
        "file-input",
        "caller",
        "read",
        "local-file-only",
        False,
        "Caller-owned SVG source is parsed locally and never enters the Capability Host.",
    ),
    ParserFieldPolicy(
        "paper",
        "png_out",
        ("--png",),
        "file-output",
        "caller",
        "write",
        "client-file-capability",
        True,
        "Exact PNG output staged and finalized by the client.",
    ),
    ParserFieldPolicy(
        "paper",
        "from_svg",
        ("--from-svg",),
        "file-input",
        "caller",
        "read",
        "client-file-capability",
        True,
        "SVG source opened by the caller.",
    ),
    ParserFieldPolicy(
        "paper",
        "drawing_json",
        ("--drawing-json",),
        "file-input",
        "caller",
        "read",
        "client-file-capability",
        True,
        "Drawing JSON source opened by the caller.",
    ),
    ParserFieldPolicy(
        "paper",
        "if_svg_analysis",
        ("--if-svg-analysis",),
        "structured-inline-input",
        "caller",
        "compare",
        "bounded-protocol-argument",
        True,
        "Exact analysis digest binds hosted authoring to a prior local decision.",
    ),
    ParserFieldPolicy(
        "paper",
        "allow_svg_loss",
        ("--allow-svg-loss",),
        "structured-inline-input",
        "caller",
        "authorize",
        "bounded-protocol-argument",
        True,
        "Enumerated loss modes authorize only the current digest-bound SVG plan.",
    ),
    ParserFieldPolicy(
        "template/editor",
        "editor_template",
        ("--template",),
        "saved-template",
        "notesctl-app-state",
        "read",
        "local-app-state-name",
        False,
        "Local editor reads the fixed NotesCTL template store.",
    ),
    ParserFieldPolicy(
        "template/editor",
        "file",
        ("--file",),
        "structured-file-input",
        "caller",
        "read",
        "local-file-or-stdin",
        False,
        "Local-only editor input.",
    ),
    ParserFieldPolicy(
        "template/editor",
        "service_url",
        ("--service-url",),
        "credential-url-output",
        "notesctl-app-state",
        "read",
        "local-app-state",
        False,
        "Reads the local editor service URL and token; no caller URL is accepted.",
    ),
    ParserFieldPolicy(
        "template/save",
        "name",
        (),
        "saved-template",
        "notesctl-app-state",
        "write",
        "local-app-state-name",
        False,
        "Validated slug beneath the fixed NotesCTL template directory.",
    ),
    ParserFieldPolicy(
        "template/save",
        "file",
        ("--file",),
        "structured-file-input",
        "caller",
        "read",
        "local-file-or-stdin",
        False,
        "Local-only template input.",
    ),
    ParserFieldPolicy(
        "template/show",
        "name",
        (),
        "saved-template",
        "notesctl-app-state",
        "read",
        "local-app-state-name",
        False,
        "Validated app-owned template slug.",
    ),
    ParserFieldPolicy(
        "template/validate",
        "name",
        (),
        "saved-template",
        "notesctl-app-state",
        "read",
        "local-app-state-name",
        False,
        "Validated app-owned template slug.",
    ),
    ParserFieldPolicy(
        "template/validate",
        "file",
        ("--file",),
        "structured-file-input",
        "caller",
        "read",
        "local-file-or-stdin",
        False,
        "Local-only template input.",
    ),
    ParserFieldPolicy(
        "template/delete",
        "name",
        (),
        "saved-template",
        "notesctl-app-state",
        "delete",
        "local-app-state-name",
        False,
        "Validated slug beneath the fixed NotesCTL template directory.",
    ),
    ParserFieldPolicy(
        "paragraph-link/heal",
        "anchor",
        (),
        "app-url-or-id",
        "notesctl-app-state",
        "readwrite",
        "local-anchor-to-native-envelope",
        False,
        "The local client resolves the registry record; only validated inert JSON enters the native transaction.",
    ),
    ParserFieldPolicy(
        "paragraph-link/resolve",
        "anchor",
        (),
        "app-url-or-id",
        "notesctl-app-state",
        "readwrite",
        "local-anchor-to-native-envelope",
        False,
        "The local client resolves the registry record; only validated inert JSON enters the native transaction.",
    ),
    ParserFieldPolicy(
        "paragraph-link/open",
        "anchor",
        (),
        "app-url-or-id",
        "notesctl-app-state",
        "readwrite",
        "local-anchor-to-native-envelope",
        False,
        "The local client heals through native JSON, then launches the returned URL outside the host.",
    ),
    ParserFieldPolicy(
        "paragraph-link/show",
        "anchor",
        (),
        "app-url-or-id",
        "notesctl-app-state",
        "read",
        "local-validated-anchor-id",
        False,
        "Local registry lookup by validated anchor ID.",
    ),
    ParserFieldPolicy(
        "paragraph-link/delete",
        "anchor",
        (),
        "app-url-or-id",
        "notesctl-app-state",
        "delete",
        "local-validated-anchor-id",
        False,
        "Local registry deletion by validated anchor ID.",
    ),
    ParserFieldPolicy(
        "mcp/install",
        "path",
        ("--path",),
        "file-output",
        "caller",
        "readwrite",
        "local-file-only",
        False,
        "Atomic-merge target for a caller-owned MCP config; never enters the Capability Host.",
    ),
)


PARTIAL_COMMAND_POLICIES = (
    PartialCommandPolicy(
        command="paragraph-link",
        selector_dest="paragraph_action",
        selector_type="subparser-choice",
        selector_default=None,
        hosted_actions=frozenset(),
        local_actions=frozenset(
            {
                "create",
                "heal",
                "resolve",
                "open",
                "setup",
                "status",
                "disable",
                "list",
                "show",
                "delete",
            }
        ),
        native_transaction_actions=frozenset({"create", "heal", "resolve", "open"}),
        app_state="paragraph-link-registry",
        note="Every CLI action is local. Four actions may call the separate, path-free native transaction after local registry work.",
    ),
    PartialCommandPolicy(
        command="paper",
        selector_dest="analyze_svg",
        selector_type="option-presence",
        selector_default="hosted",
        hosted_actions=frozenset({"author", "read"}),
        local_actions=frozenset({"analyze-svg"}),
        native_transaction_actions=frozenset(),
        app_state="none",
        note="The presence of --analyze-svg selects caller-local analysis; its absence leaves every Paper read and authoring mode hosted.",
    ),
)


PROTOCOL_OPERATION_POLICIES = (
    ProtocolOperationPolicy(
        operation="paragraphLinkNative",
        payload_key="paragraphLinkRequest",
        actions=frozenset({"create", "heal"}),
        owner="client-orchestrated-inert-json",
        filesystem_paths="forbidden",
        note="The host reads Notes and calls the private helper; it never opens the registry, launches URLs, or reads caller paths.",
    ),
)


# Caller path overrides supported by direct/test execution.  None may be copied
# into a current Capability Host request or the hosted child's environment.
CALLER_PATH_ENVIRONMENT = frozenset(
    {
        "NOTESCTL_APP_DIR",
        "NOTESCTL_BIN_DIR",
        "NOTESCTL_BRIDGE_PATH",
        "NOTESCTL_EDITOR_ACTIVE_MARKER",
        "NOTESCTL_EDITOR_LAUNCH_AGENT",
        "NOTESCTL_EDITOR_SUPPORT_DIR",
        "NOTESCTL_LIB_DIR",
        "NOTESCTL_LINK_SETUP_PATH",
        "NOTESCTL_PAPERKIT_CREATE_PATH",
        "NOTESCTL_PAPERKIT_DECODE_PATH",
        "NOTESCTL_PAPER_PATH",
        "NOTESCTL_PARAGRAPH_LINK_STORE",
        "NOTESCTL_PASTEBOARD_PATH",
        "NOTESCTL_PENCILKIT_PATH",
        "NOTESCTL_PERMISSIONS_PATH",
        "NOTESCTL_PREFERENCES",
        "NOTESCTL_PRIVATE_PATH",
        "NOTESCTL_READ_BROKER_LAUNCH_AGENT",
        "NOTESCTL_RESOLVER_ACTIVE_MARKER",
        "NOTESCTL_RESOLVER_LAUNCH_AGENT",
        "NOTESCTL_RESILIENT_LINKS_CONFIG",
        "NOTESCTL_STORE_DIR",
        "NOTESCTL_STORE_PATH",
        "NOTESCTL_TAILSCALE_PATH",
        "NOTESCTL_TEMPLATE_DIR",
        "NOTESCTL_TRANSCRIBE_PATH",
        "NOTESCTL_URL_HANDLER_APP",
        "PWD",
    }
)


# The client may select a broker socket, but that string is used only to choose
# the peer.  The signed service replaces it with its own listening socket when
# constructing the child environment.
HOST_REPLACED_PATH_ENVIRONMENT = frozenset({"NOTESCTL_READ_BROKER_SOCKET"})



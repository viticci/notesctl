"""Helper protocol contract shared by NotesCTL's confined runtime roles."""

from __future__ import annotations


HOST_PROTOCOL_VERSION = 5
PRIVATE_PROTOCOL_VERSION = 21
REQUIRED_PRIVATE_ACTIONS = frozenset(
    {
        "add_attachment",
        "add_checklist",
        "add_link",
        "add_paper",
        "add_section_link",
        "add_table",
        "add_tags",
        "add_url_attachment",
        "append_rich",
        "capabilities",
        "compose_note",
        "create_folder",
        "create_note",
        "create_smart_folder",
        "delete_folder",
        "delete_note",
        "delete_smart_folder",
        "dump_attributes",
        "edit_note",
        "get_transcript",
        "highlight_text",
        "list_paragraphs",
        "move_note",
        "remove_tags",
        "rename_folder",
        "set_checklist_item",
        "set_paragraph_uuid",
        "set_pinned",
        "set_rich_body",
    }
)


def validated_supported_actions(value: object) -> tuple[list[str] | None, str | None]:
    """Return a helper's action list, or the reason the list is malformed."""
    if not isinstance(value, list):
        return None, "supportedActions must be a sorted array of unique non-empty strings"
    if any(
        not isinstance(action, str) or not action or action != action.strip()
        for action in value
    ):
        return None, "supportedActions must contain only non-empty action names"
    if len(value) != len(set(value)):
        return None, "supportedActions must not contain duplicates"
    if value != sorted(value):
        return None, "supportedActions must be sorted"
    return list(value), None


def check_handshake(
    version: object,
    supported_actions: object,
    *,
    expected_version: int,
    required_actions: frozenset[str],
) -> tuple[list[str] | None, str | None]:
    """Check one helper's ``protocol_version`` answer against a caller's contract.

    Returns the helper's validated action list and the first problem found:
    a wrong version, a malformed list, or a missing required action.
    """
    actions, actions_error = validated_supported_actions(supported_actions)
    if isinstance(version, bool) or not isinstance(version, int):
        return actions, "protocolVersion must be an integer"
    if version != expected_version:
        return actions, f"protocol mismatch: helper v{version}, expected v{expected_version}"
    if actions_error:
        return actions, actions_error
    missing = sorted(required_actions - set(actions or []))
    if missing:
        return actions, "supportedActions is missing required action(s): " + ", ".join(missing)
    return actions, None

"""Narrow native transaction for client-orchestrated paragraph links.

This module is the only paragraph-link work allowed inside the Capability Host.
It reads Notes, asks the compiled private helper to inspect or assign paragraph
UUIDs, and returns inert JSON. It never reads the mutable anchor registry,
checks services, invokes Tailscale, opens setup UI, or launches a URL.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable

from . import private as private_mod
from .paragraph_link_core import (
    MAX_ANCHORS,
    MAX_PARAGRAPH_TEXT,
    NATIVE_SCHEMA_VERSION,
    ParagraphLinkError,
    _anchor_payload,
    _find_candidate,
    _paragraphs_from_result,
    _validated_anchor_record,
    apple_link_payload,
    canonical_uuid,
    find_existing_anchor,
    needs_unique_assignment,
    record_from_paragraph,
    select_for_create,
    verified_unique_paragraph,
)
from .private import PrivateError
from .store import NotesStore, NotesStoreError


SCHEMA_VERSION = NATIVE_SCHEMA_VERSION
MAX_NOTE_REFERENCE = 4096
ANCHOR_FIELDS = frozenset(
    {
        "id",
        "noteIdentifier",
        "noteTitle",
        "paragraphId",
        "paragraphIndex",
        "style",
        "text",
        "normalizedText",
        "previousNormalizedText",
        "nextNormalizedText",
        "label",
        "createdAt",
        "updatedAt",
        "revision",
    }
)
CREATE_KEYS = frozenset(
    {
        "schemaVersion",
        "action",
        "noteRef",
        "folder",
        "selector",
        "occurrence",
        "label",
        "linkType",
        "existingAnchors",
    }
)
HEAL_KEYS = frozenset(
    {
        "schemaVersion",
        "action",
        "anchor",
        "settleSeconds",
    }
)
ProtectedEffectGuard = Callable[[], None]


def _direct_effect_guard() -> None:
    """Direct source-tree execution carries only the caller's own authority."""


def _require_exact_object(
    value: object,
    *,
    keys: frozenset[str],
    label: str,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ParagraphLinkError(f"{label} does not match the supported schema")
    return dict(value)


def _bounded_optional_text(
    value: object,
    *,
    label: str,
    maximum: int,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or "\0" in value or len(value) > maximum:
        raise ParagraphLinkError(f"{label} is invalid")
    return value


def _validated_anchor(value: object, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value).issubset(ANCHOR_FIELDS):
        raise ParagraphLinkError(f"{label} does not match the supported anchor schema")
    key, record = _validated_anchor_record(value.get("id"), value)
    if key != record["id"]:
        raise ParagraphLinkError(f"{label} has inconsistent identifiers")
    return record


def _validated_anchors(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ParagraphLinkError("existingAnchors must be an array")
    if len(value) > MAX_ANCHORS:
        raise ParagraphLinkError("paragraph-link anchor input exceeds its limit")
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        record = _validated_anchor(item, label=f"existingAnchors[{index}]")
        if record["id"] in seen:
            raise ParagraphLinkError(
                f"paragraph-link anchor input duplicates {record['id']}"
            )
        seen.add(record["id"])
        records.append(record)
    return sorted(records, key=lambda record: record["id"])


def _resolve_note(
    notes_store: NotesStore,
    note_ref: str,
    *,
    folder: str | None,
    before_protected_effect: ProtectedEffectGuard,
) -> dict:
    before_protected_effect()
    try:
        return notes_store.get_note(note_ref)
    except NotesStoreError as exc:
        if not str(exc).startswith("No active note found:"):
            raise

    before_protected_effect()
    matches = notes_store.find_notes_by_exact_title(note_ref, folder=folder)
    if not matches:
        qualifier = f" in folder {folder!r}" if folder else ""
        raise NotesStoreError(
            f"No active note has the title {note_ref!r}{qualifier}. "
            "Pass the complete title, or use a numeric note ID/UUID."
        )
    if len(matches) > 1:
        choices = ", ".join(
            f"{note['id']} ({note.get('folder') or 'no folder'})" for note in matches
        )
        raise NotesStoreError(
            f"Multiple active notes have the title {note_ref!r}: {choices}. "
            "Pass a note ID/UUID or add --folder."
        )
    before_protected_effect()
    return notes_store.get_note(matches[0]["id"])


def _paragraphs(
    note_identifier: str,
    *,
    before_protected_effect: ProtectedEffectGuard,
) -> list[dict]:
    before_protected_effect()
    result = private_mod.private_call_result(
        {"action": "list_paragraphs", "identifier": note_identifier}
    )
    return _paragraphs_from_result(result.data)


def _assign(
    note_identifier: str,
    paragraph: dict,
    paragraph_id: str | None = None,
    *,
    before_protected_effect: ProtectedEffectGuard,
) -> dict:
    assigned = paragraph_id or str(uuid.uuid4()).upper()
    before_protected_effect()
    result = private_mod.private_call_result(
        {
            "action": "set_paragraph_uuid",
            "identifier": note_identifier,
            "paragraphIndex": paragraph["index"],
            "expectedText": paragraph["text"],
            "paragraphId": assigned,
        }
    )
    actual = canonical_uuid(result.data.get("paragraphId"), label="paragraph ID")
    if actual != canonical_uuid(assigned, label="paragraph ID"):
        raise ParagraphLinkError("paragraph UUID verification failed")
    return {**paragraph, "paragraphId": actual}


def _ensure_unique_paragraph(
    note_identifier: str,
    paragraph: dict,
    paragraphs: list[dict],
    *,
    failure: str,
    before_protected_effect: ProtectedEffectGuard,
) -> tuple[dict, list[dict]]:
    if not needs_unique_assignment(paragraph, paragraphs):
        return paragraph, paragraphs
    assigned = _assign(
        note_identifier,
        paragraph,
        before_protected_effect=before_protected_effect,
    )
    refreshed = _paragraphs(
        note_identifier,
        before_protected_effect=before_protected_effect,
    )
    verified = verified_unique_paragraph(
        refreshed,
        assigned["paragraphId"],
        failure=failure,
    )
    return verified, refreshed


def _execute_create(
    request: dict[str, Any],
    *,
    before_protected_effect: ProtectedEffectGuard,
) -> dict[str, Any]:
    note_ref = _bounded_optional_text(
        request["noteRef"],
        label="noteRef",
        maximum=MAX_NOTE_REFERENCE,
    )
    assert note_ref is not None
    folder = _bounded_optional_text(
        request["folder"],
        label="folder",
        maximum=MAX_NOTE_REFERENCE,
    )
    selector = _require_exact_object(
        request["selector"],
        keys=frozenset({"kind", "text"}),
        label="selector",
    )
    kind = selector["kind"]
    text = _bounded_optional_text(
        selector["text"],
        label="selector text",
        maximum=MAX_PARAGRAPH_TEXT,
    )
    if kind not in {"contains", "match"} or text is None:
        raise ParagraphLinkError("selector does not match the supported schema")
    occurrence = request["occurrence"]
    if occurrence is not None and (
        type(occurrence) is not int or occurrence < 1 or occurrence > 1_000_000
    ):
        raise ParagraphLinkError("occurrence must be a positive integer")
    label = _bounded_optional_text(
        request["label"],
        label="label",
        maximum=MAX_PARAGRAPH_TEXT,
    )
    link_type = request["linkType"]
    if link_type not in {"apple", "resilient"}:
        raise ParagraphLinkError("linkType must be apple or resilient")
    existing = _validated_anchors(request["existingAnchors"])
    if link_type == "apple" and (existing or label is not None):
        raise ParagraphLinkError(
            "Apple paragraph links cannot include registry anchors or a label"
        )

    before_protected_effect()
    with NotesStore() as notes_store:
        note = _resolve_note(
            notes_store,
            note_ref,
            folder=folder,
            before_protected_effect=before_protected_effect,
        )
    before_protected_effect()
    private_mod.require_private(True)
    note_identifier = canonical_uuid(
        note["identifier"], label="note identifier"
    )
    paragraphs = _paragraphs(
        note_identifier,
        before_protected_effect=before_protected_effect,
    )
    paragraph, selection_method = select_for_create(
        paragraphs,
        match=text if kind == "match" else None,
        contains=text if kind == "contains" else None,
        occurrence=occurrence,
    )
    if link_type == "apple":
        paragraph, _paragraphs_after = _ensure_unique_paragraph(
            note_identifier,
            paragraph,
            paragraphs,
            failure="new paragraph UUID did not persist uniquely",
            before_protected_effect=before_protected_effect,
        )
        payload = apple_link_payload(
            note_identifier, note.get("title"), paragraph
        )
        record = None
    else:
        record = find_existing_anchor(existing, note_identifier, paragraph)
        if record is not None:
            payload = _anchor_payload(
                record,
                status="existing",
                healed=False,
                method="existing_anchor",
                score=1.0,
            )
        else:
            paragraph, paragraphs = _ensure_unique_paragraph(
                note_identifier,
                paragraph,
                paragraphs,
                failure="new paragraph UUID did not persist uniquely",
                before_protected_effect=before_protected_effect,
            )
            record = record_from_paragraph(
                anchor_id=str(uuid.uuid4()).upper(),
                note_identifier=note_identifier,
                note_title=note.get("title"),
                paragraph=paragraph,
                paragraphs=paragraphs,
                label=label,
            )
            payload = _anchor_payload(
                record,
                status="created",
                healed=False,
                method=selection_method,
                score=1.0,
            )
    return {
        "schemaVersion": SCHEMA_VERSION,
        "action": "create",
        "result": payload,
        "record": record,
    }


def _execute_heal(
    request: dict[str, Any],
    *,
    before_protected_effect: ProtectedEffectGuard,
) -> dict[str, Any]:
    anchor = _validated_anchor(request["anchor"], label="anchor")
    settle = request["settleSeconds"]
    if (
        not isinstance(settle, (int, float))
        or isinstance(settle, bool)
        or not 0 <= float(settle) <= 10
    ):
        raise ParagraphLinkError("settleSeconds must be between 0 and 10")
    before_protected_effect()
    private_mod.require_private(True)
    if settle:
        time.sleep(float(settle))
    paragraphs = _paragraphs(
        anchor["noteIdentifier"],
        before_protected_effect=before_protected_effect,
    )
    paragraph, method, score = _find_candidate(anchor, paragraphs)
    healed = method != "paragraph_id"
    previous_paragraph_id = anchor.get("paragraphId")
    if healed:
        # Reuse the candidate's own unique ID: another link may depend on it.
        # Write a new ID only when the paragraph has none or shares one.
        paragraph, paragraphs = _ensure_unique_paragraph(
            anchor["noteIdentifier"],
            paragraph,
            paragraphs,
            failure="healed paragraph UUID did not persist uniquely",
            before_protected_effect=before_protected_effect,
        )
    record = record_from_paragraph(
        anchor_id=anchor["id"],
        note_identifier=anchor["noteIdentifier"],
        note_title=anchor.get("noteTitle"),
        paragraph=paragraph,
        paragraphs=paragraphs,
        label=anchor.get("label"),
        created_at=anchor.get("createdAt"),
        revision=int(anchor.get("revision", 1)) + (1 if healed else 0),
    )
    payload = _anchor_payload(
        record,
        status="healed" if healed else "resolved",
        healed=healed,
        method=method,
        score=score,
    )
    if healed:
        payload["previousParagraphId"] = previous_paragraph_id
    return {
        "schemaVersion": SCHEMA_VERSION,
        "action": "heal",
        "result": payload,
        "record": record,
    }


def execute_request(
    value: object,
    *,
    before_protected_effect: ProtectedEffectGuard = _direct_effect_guard,
) -> dict[str, Any]:
    """Execute one exact native request without mutable client-side state."""

    if not isinstance(value, dict) or value.get("schemaVersion") != SCHEMA_VERSION:
        raise ParagraphLinkError("native paragraph-link request has an invalid version")
    action = value.get("action")
    if action == "create":
        return _execute_create(
            _require_exact_object(
                value,
                keys=CREATE_KEYS,
                label="native paragraph-link create request",
            ),
            before_protected_effect=before_protected_effect,
        )
    if action == "heal":
        return _execute_heal(
            _require_exact_object(
                value,
                keys=HEAL_KEYS,
                label="native paragraph-link heal request",
            ),
            before_protected_effect=before_protected_effect,
        )
    raise ParagraphLinkError("native paragraph-link action is not supported")


def execute_envelope(
    value: object,
    *,
    before_protected_effect: ProtectedEffectGuard = _direct_effect_guard,
) -> dict[str, Any]:
    """Return a JSON envelope that preserves the public error domain."""

    try:
        result = execute_request(
            value,
            before_protected_effect=before_protected_effect,
        )
    except PrivateError as exc:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "ok": False,
            "error": {"domain": "private", "payload": exc.to_json()},
        }
    except NotesStoreError as exc:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "ok": False,
            "error": {
                "domain": "notesStore",
                "payload": {
                    "status": "error",
                    "code": "notes_store_error",
                    "message": str(exc),
                },
            },
        }
    except ParagraphLinkError as exc:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "ok": False,
            "error": {
                "domain": "paragraphLink",
                "payload": {
                    "status": "error",
                    "code": "invalid_request",
                    "message": str(exc),
                },
            },
        }
    return {"schemaVersion": SCHEMA_VERSION, "ok": True, "result": result}


def unwrap_envelope(value: object) -> dict[str, Any]:
    """Validate a host envelope and restore its typed public exception."""

    if not isinstance(value, dict) or value.get("schemaVersion") != SCHEMA_VERSION:
        raise ParagraphLinkError("Capability Host returned an invalid paragraph-link result")
    if value.get("ok") is True and set(value) == {"schemaVersion", "ok", "result"}:
        result = value["result"]
        if not isinstance(result, dict):
            raise ParagraphLinkError(
                "Capability Host returned an invalid paragraph-link result"
            )
        return result
    if value.get("ok") is not False or set(value) != {"schemaVersion", "ok", "error"}:
        raise ParagraphLinkError("Capability Host returned an invalid paragraph-link result")
    error = value["error"]
    if not isinstance(error, dict) or set(error) != {"domain", "payload"}:
        raise ParagraphLinkError("Capability Host returned an invalid paragraph-link error")
    payload = error["payload"]
    if not isinstance(payload, dict):
        raise ParagraphLinkError("Capability Host returned an invalid paragraph-link error")
    message = payload.get("message")
    code = payload.get("code")
    if not isinstance(message, str) or not message or not isinstance(code, str) or not code:
        raise ParagraphLinkError("Capability Host returned an invalid paragraph-link error")
    if error["domain"] == "private":
        raise PrivateError(
            message,
            code=code,
            details=payload.get("details"),
            response=payload,
            indeterminate=payload.get("indeterminate") is True,
        )
    if error["domain"] == "notesStore":
        raise NotesStoreError(message)
    if error["domain"] == "paragraphLink":
        raise ParagraphLinkError(message)
    raise ParagraphLinkError("Capability Host returned an invalid paragraph-link error")

"""Pure validation and matching for Apple Notes paragraph links.

This module is shared by the privileged native transaction and the ordinary
client. It has no filesystem, subprocess, network, registry, or URL-opening
dependencies.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from difflib import SequenceMatcher
from urllib.parse import urlparse


SCHEMA_VERSION = 1
# Version of the create/heal request and result exchanged with the Capability Host.
NATIVE_SCHEMA_VERSION = 1
MAX_ANCHORS = 10_000
MAX_PARAGRAPH_TEXT = 100_000
MAX_JSON_DEPTH = 64
STABLE_SCHEME = "notesctl"
STABLE_HOST = "paragraph"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)


class ParagraphLinkError(ValueError):
    """A safe, user-facing paragraph-link failure."""


class _NonFiniteJSONNumber(ValueError):
    """Internal marker for JSON constants forbidden by RFC 8259."""


def _reject_non_finite_json_number(value: str) -> None:
    raise _NonFiniteJSONNumber(f"non-finite number {value!r}")


def load_bounded_json(text: str, *, label: str) -> object:
    """Decode inert JSON with the same bounded nesting contract as the CLI."""

    try:
        value = json.loads(text, parse_constant=_reject_non_finite_json_number)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    except _NonFiniteJSONNumber as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        raise ValueError(
            f"{label} exceeds the {MAX_JSON_DEPTH}-level JSON nesting limit"
        ) from exc

    stack: list[tuple[object, int]] = [(value, 1)]
    seen: set[int] = set()
    while stack:
        item, depth = stack.pop()
        if not isinstance(item, (dict, list)):
            continue
        if depth > MAX_JSON_DEPTH:
            raise ValueError(
                f"{label} exceeds the {MAX_JSON_DEPTH}-level JSON nesting limit"
            )
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        children = item.values() if isinstance(item, dict) else item
        stack.extend((child, depth + 1) for child in children)
    return value


def canonical_uuid(value: object, *, label: str) -> str:
    raw = str(value or "").strip()
    if not UUID_RE.fullmatch(raw):
        raise ParagraphLinkError(f"{label} is not a valid UUID")
    return str(uuid.UUID(raw)).upper()


def _validated_anchor_record(anchor_key: object, value: object) -> tuple[str, dict]:
    """Validate one anchor before either role can consume it."""

    try:
        key = canonical_uuid(anchor_key, label="registry anchor ID")
    except ParagraphLinkError as exc:
        raise ParagraphLinkError(
            "paragraph-link registry has an invalid anchor ID"
        ) from exc
    if not isinstance(value, dict):
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} must be an object"
        )

    record = dict(value)
    try:
        record_id = canonical_uuid(record.get("id"), label="registry record ID")
        note_identifier = canonical_uuid(
            record.get("noteIdentifier"), label="registry note identifier"
        )
        paragraph_id = canonical_uuid(
            record.get("paragraphId"), label="registry paragraph ID"
        )
    except ParagraphLinkError as exc:
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} has invalid identifiers"
        ) from exc
    if record_id != key:
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} does not match its record ID"
        )

    paragraph_index = record.get("paragraphIndex")
    if (
        isinstance(paragraph_index, bool)
        or not isinstance(paragraph_index, int)
        or paragraph_index < 0
    ):
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} has an invalid paragraph index"
        )
    text = record.get("text")
    if not isinstance(text, str) or not text or len(text) > MAX_PARAGRAPH_TEXT:
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} has invalid paragraph text"
        )

    if "style" in record and (
        isinstance(record["style"], bool) or not isinstance(record["style"], int)
    ):
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} has an invalid paragraph style"
        )
    if "revision" in record and (
        isinstance(record["revision"], bool)
        or not isinstance(record["revision"], int)
        or record["revision"] < 1
    ):
        raise ParagraphLinkError(
            f"paragraph-link registry anchor {key} has an invalid revision"
        )
    for field in (
        "noteTitle",
        "normalizedText",
        "previousNormalizedText",
        "nextNormalizedText",
        "label",
        "createdAt",
        "updatedAt",
    ):
        field_value = record.get(field)
        if field_value is not None and (
            not isinstance(field_value, str)
            or len(field_value) > MAX_PARAGRAPH_TEXT
        ):
            raise ParagraphLinkError(
                f"paragraph-link registry anchor {key} has an invalid {field} field"
            )

    record.update(
        {
            "id": record_id,
            "noteIdentifier": note_identifier,
            "paragraphId": paragraph_id,
        }
    )
    return key, record


def normalize_text(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).replace("\ufffc", "")
    return " ".join(text.split()).casefold()


def stable_url(anchor_id: str) -> str:
    anchor = canonical_uuid(anchor_id, label="anchor ID")
    return f"{STABLE_SCHEME}://{STABLE_HOST}/{anchor}"


def direct_url(note_identifier: str, paragraph_id: str) -> str:
    note = canonical_uuid(note_identifier, label="note identifier")
    paragraph = canonical_uuid(paragraph_id, label="paragraph ID")
    return f"applenotes://showNote?identifier={note}&paragraphID={paragraph}"


def parse_anchor_ref(value: str) -> str:
    raw = str(value or "").strip()
    if "://" not in raw:
        return canonical_uuid(raw, label="anchor ID")
    parsed = urlparse(raw)
    if (
        parsed.scheme.casefold() != STABLE_SCHEME
        or parsed.netloc.casefold() != STABLE_HOST
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ParagraphLinkError(
            f"stable paragraph URLs must use "
            f"{STABLE_SCHEME}://{STABLE_HOST}/<anchor-id>"
        )
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 1:
        raise ParagraphLinkError(
            f"stable paragraph URLs must use "
            f"{STABLE_SCHEME}://{STABLE_HOST}/<anchor-id>"
        )
    return canonical_uuid(parts[0], label="anchor ID")


def _paragraphs_from_result(data: dict) -> list[dict]:
    raw = data.get("paragraphs")
    if not isinstance(raw, list):
        raise ParagraphLinkError("notesctl-private returned an invalid paragraph list")
    paragraphs: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "")
        if not text or len(text) > MAX_PARAGRAPH_TEXT:
            continue
        try:
            index = int(item.get("index"))
            style = int(item.get("style"))
        except (TypeError, ValueError):
            continue
        paragraph_id = item.get("paragraphId")
        if paragraph_id:
            try:
                paragraph_id = canonical_uuid(paragraph_id, label="paragraph ID")
            except ParagraphLinkError:
                paragraph_id = None
        paragraphs.append(
            {
                "index": index,
                "text": text,
                "normalizedText": normalize_text(text),
                "style": style,
                "paragraphId": paragraph_id,
            }
        )
    if not paragraphs:
        raise ParagraphLinkError("target note has no non-empty paragraphs")
    return paragraphs


def select_for_create(
    paragraphs: list[dict],
    *,
    match: str | None,
    contains: str | None,
    occurrence: int | None,
) -> tuple[dict, str]:
    if (match is None) == (contains is None):
        raise ParagraphLinkError(
            "choose exactly one paragraph selector: --match or a text snippet"
        )
    if occurrence is not None and occurrence < 1:
        raise ParagraphLinkError("occurrence must be at least 1")

    selector = match if match is not None else contains
    wanted = normalize_text(selector)
    if not wanted:
        raise ParagraphLinkError("paragraph selector must contain visible text")

    if match is not None:
        matches = [item for item in paragraphs if item["normalizedText"] == wanted]
        match_label = "exact"
        method = "exact_text"
    else:
        matches = [item for item in paragraphs if wanted in item["normalizedText"]]
        match_label = "containing"
        method = "text_fragment"
        if occurrence is None and len(matches) > 1:
            raise ParagraphLinkError(
                f"paragraph snippet matched {len(matches)} paragraphs; use a "
                "longer snippet or pass --occurrence"
            )

    if not matches:
        supplied = str(selector).strip()
        preview = supplied if len(supplied) <= 120 else supplied[:117] + "..."
        if match is not None:
            raise ParagraphLinkError(
                f"No paragraph exactly matches {preview!r}. Pass the complete "
                "paragraph, or use a positional snippet/--contains instead."
            )
        raise ParagraphLinkError(
            f"No paragraph contains {preview!r}. Check the text or use a "
            "different unique snippet from that paragraph."
        )

    selected_occurrence = occurrence or 1
    if selected_occurrence > len(matches):
        raise ParagraphLinkError(
            f"paragraph match occurrence {selected_occurrence} was not found; "
            f"found {len(matches)} {match_label} match(es)"
        )
    return matches[selected_occurrence - 1], method


def find_existing_anchor(
    records: list[dict], note_identifier: str, paragraph: dict
) -> dict | None:
    for existing in records:
        if existing.get("noteIdentifier") != note_identifier:
            continue
        same_uuid = bool(paragraph.get("paragraphId")) and existing.get(
            "paragraphId"
        ) == paragraph.get("paragraphId")
        same_fingerprint = (
            existing.get("paragraphIndex") == paragraph["index"]
            and existing.get("normalizedText") == paragraph["normalizedText"]
        )
        if same_uuid or same_fingerprint:
            return existing
    return None


def needs_unique_assignment(paragraph: dict, paragraphs: list[dict]) -> bool:
    paragraph_id = paragraph.get("paragraphId")
    matches = sum(
        1
        for item in paragraphs
        if paragraph_id and item.get("paragraphId") == paragraph_id
    )
    return not paragraph_id or matches != 1


def verified_unique_paragraph(
    paragraphs: list[dict], paragraph_id: object, *, failure: str
) -> dict:
    wanted = canonical_uuid(paragraph_id, label="paragraph ID")
    verified = [item for item in paragraphs if item.get("paragraphId") == wanted]
    if len(verified) != 1:
        raise ParagraphLinkError(failure)
    return verified[0]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def record_from_paragraph(
    *,
    anchor_id: str,
    note_identifier: str,
    note_title: str | None,
    paragraph: dict,
    paragraphs: list[dict],
    label: str | None,
    created_at: str | None = None,
    revision: int = 1,
) -> dict:
    position = paragraphs.index(paragraph)
    previous = paragraphs[position - 1] if position > 0 else None
    following = paragraphs[position + 1] if position + 1 < len(paragraphs) else None
    now = _now()
    return {
        "id": canonical_uuid(anchor_id, label="anchor ID"),
        "noteIdentifier": canonical_uuid(
            note_identifier, label="note identifier"
        ),
        "noteTitle": note_title,
        "paragraphId": canonical_uuid(
            paragraph.get("paragraphId"), label="paragraph ID"
        ),
        "paragraphIndex": int(paragraph["index"]),
        "style": int(paragraph["style"]),
        "text": paragraph["text"],
        "normalizedText": paragraph["normalizedText"],
        "previousNormalizedText": previous["normalizedText"] if previous else "",
        "nextNormalizedText": following["normalizedText"] if following else "",
        "label": label,
        "createdAt": created_at or now,
        "updatedAt": now,
        "revision": revision,
    }


def _ratio(left: str, right: str) -> float:
    # Exact context needs no quadratic sequence matching on repeated text.
    if left == right:
        return 1.0
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _candidate_score(
    anchor: dict, candidate: dict, paragraphs: list[dict]
) -> float:
    position = paragraphs.index(candidate)
    components: list[tuple[float, float]] = [
        (
            0.70,
            _ratio(
                str(anchor.get("normalizedText") or ""),
                candidate["normalizedText"],
            ),
        ),
        (
            0.06,
            max(
                0.0,
                1.0
                - abs(
                    int(anchor.get("paragraphIndex", 0)) - int(candidate["index"])
                )
                / max(1, len(paragraphs) - 1),
            ),
        ),
    ]
    previous = str(anchor.get("previousNormalizedText") or "")
    following = str(anchor.get("nextNormalizedText") or "")
    if previous:
        actual = paragraphs[position - 1]["normalizedText"] if position > 0 else ""
        components.append((0.12, _ratio(previous, actual)))
    if following:
        actual = (
            paragraphs[position + 1]["normalizedText"]
            if position + 1 < len(paragraphs)
            else ""
        )
        components.append((0.12, _ratio(following, actual)))
    numerator = sum(weight * value for weight, value in components)
    denominator = sum(weight for weight, _ in components)
    return numerator / denominator


def _find_candidate(
    anchor: dict, paragraphs: list[dict]
) -> tuple[dict, str, float]:
    wanted_id = str(anchor.get("paragraphId") or "").upper()
    id_matches = [item for item in paragraphs if item.get("paragraphId") == wanted_id]
    if len(id_matches) == 1:
        return id_matches[0], "paragraph_id", 1.0

    wanted_text = str(anchor.get("normalizedText") or "")
    exact = [item for item in paragraphs if item["normalizedText"] == wanted_text]
    if len(exact) == 1:
        return exact[0], "exact_text", 1.0

    pool = exact or paragraphs
    ranked = sorted(
        ((_candidate_score(anchor, item, paragraphs), item) for item in pool),
        key=lambda pair: (
            pair[0],
            -abs(pair[1]["index"] - int(anchor.get("paragraphIndex", 0))),
        ),
        reverse=True,
    )
    best_score, best = ranked[0]
    second_score = ranked[1][0] if len(ranked) > 1 else 0.0
    method = "context" if exact else "fuzzy_context"
    minimum = 0.86 if exact else 0.84
    if best_score < minimum or (
        len(ranked) > 1 and best_score - second_score < 0.08
    ):
        candidates = [
            {"index": item["index"], "text": item["text"], "score": round(score, 3)}
            for score, item in ranked[:5]
        ]
        raise ParagraphLinkError(
            "paragraph anchor is ambiguous or no longer similar enough to heal; "
            f"candidates={json.dumps(candidates, ensure_ascii=False)}"
        )
    return best, method, best_score


def _anchor_payload(
    record: dict, *, status: str, healed: bool, method: str, score: float
) -> dict:
    note_url = f"applenotes://showNote?identifier={record['noteIdentifier']}"
    return {
        "status": status,
        "anchorId": record["id"],
        "noteIdentifier": record["noteIdentifier"],
        "noteTitle": record.get("noteTitle"),
        "paragraphId": record["paragraphId"],
        "paragraphIndex": record["paragraphIndex"],
        "text": record["text"],
        "label": record.get("label"),
        "stableUrl": stable_url(record["id"]),
        "directUrl": direct_url(record["noteIdentifier"], record["paragraphId"]),
        "noteUrl": note_url,
        "healed": healed,
        "matchMethod": method,
        "confidence": round(score, 3),
        "revision": record.get("revision", 1),
    }


def apple_link_payload(
    note_identifier: str, note_title: str | None, paragraph: dict
) -> dict:
    apple_url = direct_url(note_identifier, paragraph["paragraphId"])
    return {
        "status": "created",
        "linkType": "apple",
        "selectedUrl": apple_url,
        "appleUrl": apple_url,
        "resilientUrl": None,
        "localUrl": None,
        "anchorId": None,
        "noteIdentifier": canonical_uuid(
            note_identifier, label="note identifier"
        ),
        "noteTitle": note_title,
        "paragraphId": paragraph["paragraphId"],
        "paragraphIndex": paragraph["index"],
        "text": paragraph["text"],
    }

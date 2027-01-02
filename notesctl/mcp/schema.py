"""JSON Schema helpers for tool arguments and the result envelope."""

from __future__ import annotations

import re
from typing import Any

from .. import compose, editing
from .jsonrpc import INVALID_PARAMS, JsonRpcError

# Every tool returns this shape as structuredContent (see results.envelope).
TOOL_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tool", "exitCode", "succeeded", "result", "stdout", "stderr", "durationSeconds", "truncated"],
    "properties": {
        "tool": {"type": "string"},
        "exitCode": {"type": "integer"},
        "succeeded": {"type": "boolean"},
        "result": {},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "durationSeconds": {"type": "number"},
        "truncated": {"type": "boolean"},
        "profile": {"type": "string"},
        "ui": {"type": "object"},
    },
}


def object_schema(properties: dict[str, Any], *, required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


def string_prop(
    description: str, *, max_length: int | None = None, min_length: int | None = None, enum: list[str] | None = None
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "string", "description": description}
    if min_length is not None:
        prop["minLength"] = min_length
    if max_length is not None:
        prop["maxLength"] = max_length
    if enum is not None:
        prop["enum"] = enum
    return prop


def integer_prop(
    description: str, *, minimum: int | None = None, maximum: int | None = None, default: int | None = None
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "integer", "description": description}
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    if default is not None:
        prop["default"] = default
    return prop


def boolean_prop(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


def array_prop(
    description: str,
    *,
    items: dict[str, Any] | None = None,
    min_items: int | None = None,
    max_items: int | None = None,
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "array", "description": description, "items": items or {"type": "string"}}
    if min_items is not None:
        prop["minItems"] = min_items
    if max_items is not None:
        prop["maxItems"] = max_items
    return prop


def validate_arguments(schema: dict[str, Any], arguments: Any) -> dict[str, Any]:
    """Validate tool arguments against the tool's object schema and return a normalized copy.

    Integer-like and boolean-like strings are accepted for typed properties,
    because widget actions substitute row fields as text and models sometimes
    do the same.
    """

    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise JsonRpcError(INVALID_PARAMS, "Tool arguments must be an object")
    properties = schema.get("properties") or {}
    for name in schema.get("required") or []:
        if name not in arguments:
            raise JsonRpcError(INVALID_PARAMS, f"Missing required argument: {name}")
    unknown = [key for key in arguments if key not in properties]
    if unknown:
        raise JsonRpcError(
            INVALID_PARAMS,
            f"Unknown argument: {unknown[0]}. Allowed: {', '.join(properties) or 'none'}",
        )
    return {name: _validate_value(name, properties[name], value) for name, value in arguments.items()}


def _validate_value(name: str, spec: dict[str, Any], value: Any) -> Any:
    expected = spec.get("type")
    if expected == "string":
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)  # numeric note ids arrive as integers from some models
        elif isinstance(value, float) and value.is_integer():
            value = str(int(value))
        if not isinstance(value, str):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be a string")
        if "\x00" in value:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must not contain NUL bytes")
        min_length = spec.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must not be empty")
        max_length = spec.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} is longer than {max_length} characters")
        enum = spec.get("enum")
        if isinstance(enum, list) and value not in enum:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be one of: {', '.join(enum)}")
        return value
    if expected == "integer":
        coerced = _coerce_integer(value)
        if coerced is None:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be an integer")
        _check_bounds(name, spec, coerced)
        return coerced
    if expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be a number")
        _check_bounds(name, spec, value)
        return value
    if expected == "boolean":
        coerced = _coerce_boolean(value)
        if coerced is None:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be true or false")
        return coerced
    if expected == "array":
        if not isinstance(value, list):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be an array")
        min_items = spec.get("minItems")
        max_items = spec.get("maxItems")
        if isinstance(min_items, int) and len(value) < min_items:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} needs at least {min_items} items")
        if isinstance(max_items, int) and len(value) > max_items:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} allows at most {max_items} items")
        item_spec = spec.get("items")
        if isinstance(item_spec, dict) and item_spec:
            return [_validate_value(f"{name}[{index}]", item_spec, item) for index, item in enumerate(value)]
        return value
    if expected == "object":
        if not isinstance(value, dict):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be an object")
        return value
    return value


def _coerce_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,18}", value.strip()):
        return int(value.strip())
    return None


def _coerce_boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1", "on"}:
            return True
        if lowered in {"false", "no", "0", "off"}:
            return False
    return None


def _check_bounds(name: str, spec: dict[str, Any], value: int | float) -> None:
    minimum = spec.get("minimum")
    maximum = spec.get("maximum")
    if isinstance(minimum, (int, float)) and value < minimum:
        raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be at least {minimum}")
    if isinstance(maximum, (int, float)) and value > maximum:
        raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be at most {maximum}")


# ── Edit operations ──────────────────────────────────────────────────────────
# The advertised shape of one edit operation, built from the values editing.py
# accepts. It only describes: _validate_value passes objects through and
# editing.py validates them. It stays inside the JSON Schema every supported
# client reads, with one flat object per level, one type per field, string enums
# only, and no oneOf, $ref, or closed objects. Fields that only the text kind
# takes give their default in the description, because a client that fills in
# `default` would add them to the other kinds, which refuse them.

_HIGHLIGHTS = sorted(compose._HIGHLIGHTS)
_STYLES = list(editing.BLANK_STYLES)
# The attachment kind is left out: a guarded edit, the only kind MCP sends, always refuses it.
_KINDS = ("text", "blank", "styled")


def _text(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


def _choice(values: Any, description: str, **extra: Any) -> dict[str, Any]:
    return _text(description, enum=list(values), **extra)


def _count(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "integer", "description": description, "minimum": 1, "maximum": editing.MAX_EXPECTED_COUNT, **extra}


_RUN = {
    "type": "object",
    "properties": {
        "text": _text("The run's text."),
        **{flag: {"type": "boolean"} for flag in compose._RUN_FLAGS},
        "highlight": _choice(_HIGHLIGHTS, "Highlight color."),
        "color": _text("Text color as #RRGGBB."),
        "link": _text("URL the text links to."),
        "superscript": {"type": "integer", "description": "1 raises the text, -1 lowers it."},
    },
    "required": ["text"],
}

EDIT_OPERATION = {
    "type": "object",
    "properties": {
        "op": _choice(editing.OPS, "replace changes the match; insert_after adds blocks after it.", default="replace"),
        "selector": {
            "type": "object",
            "description": "What to find. text takes text, scope, match; blank and styled take style.",
            "properties": {
                "kind": _choice(
                    _KINDS,
                    "text: exact, case-sensitive text. blank: an empty paragraph of a style; replace only "
                    "deletes it, with blocks []. styled: any paragraph of a style; insert_after only.",
                ),
                "text": _text("text kind: the literal to find, inside one paragraph."),
                "scope": _choice(editing.SCOPES, "text kind: where to look. Default body, which leaves out the title."),
                "match": _choice(
                    editing.MATCH_MODES,
                    "text kind: substring (default) counts every occurrence; equals matches a whole paragraph.",
                ),
                "style": _choice(_STYLES, "blank and styled kinds: the paragraph style."),
                "occurrence": _count("Act on only the Nth match, from 1. expectedCount still counts them all."),
            },
            "required": ["kind"],
        },
        "replacement": {
            "type": "object",
            "description": "Exactly one of text, runs, or blocks. insert_after takes blocks.",
            "properties": {
                "text": _text("Plain text. Empty deletes the match."),
                "runs": {"type": "array", "description": "Styled text, in order.", "items": _RUN},
                "blocks": {
                    "type": "array",
                    "description": (
                        "Blocks as notesctl_create takes them, without noteLink. Replacing needs a whole "
                        "paragraph; [] deletes it."
                    ),
                    "items": {"type": "object"},
                },
            },
        },
        "expectedCount": _count("Exact number of matches the selector must find.", default=1),
        "id": _text("Optional unique label."),
    },
    "required": ["selector", "replacement"],
}

# The Codex plugin has little room for schemas, and its skill holds the rest.
COMPACT_EDIT_OPERATION = {
    "type": "object",
    "properties": {
        "op": {"type": "string", "enum": list(editing.OPS), "default": "replace"},
        "selector": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(_KINDS)},
                "text": {"type": "string"},
                "scope": {"type": "string", "enum": list(editing.SCOPES)},
                "match": {"type": "string", "enum": list(editing.MATCH_MODES)},
                "style": {"type": "string", "enum": _STYLES},
                "occurrence": {"type": "integer"},
            },
            "required": ["kind"],
        },
        "replacement": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "runs": {"type": "array", "items": {"type": "object"}},
                "blocks": {"type": "array", "items": {"type": "object"}},
            },
        },
        "expectedCount": {"type": "integer", "default": 1},
    },
    "required": ["selector", "replacement"],
}

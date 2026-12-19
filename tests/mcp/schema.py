"""Minimal JSON Schema validation for MCP tool outputSchema objects."""

from __future__ import annotations

from typing import Any


def validate_jsonschema(instance: Any, schema: Any, path: str = "$") -> list[str]:
    """Return human-readable errors. An empty list means `instance` matches."""
    if not isinstance(schema, dict) or not schema:
        return []
    errors: list[str] = []
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
        return errors
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} is not in enum {schema['enum']!r}")
        return errors
    if "type" in schema and not _type_matches(instance, schema["type"]):
        errors.append(f"{path}: expected type {schema['type']!r}, got {_json_type(instance)}")
        return errors
    if "anyOf" in schema:
        nested = [validate_jsonschema(instance, option, path) for option in schema["anyOf"]]
        if nested and all(nested):
            errors.append(f"{path}: no anyOf option matched")
        return errors
    if "oneOf" in schema:
        matches = [errs for errs in (validate_jsonschema(instance, option, path) for option in schema["oneOf"]) if not errs]
        if len(matches) != 1:
            errors.append(f"{path}: expected exactly one oneOf match, got {len(matches)}")
        return errors
    if isinstance(instance, dict):
        required = schema.get("required") or []
        if isinstance(required, list):
            for key in required:
                if key not in instance:
                    errors.append(f"{path}.{key}: missing required property")
        properties = schema.get("properties") or {}
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                errors.extend(validate_jsonschema(value, properties[key], f"{path}.{key}"))
            elif additional is False:
                errors.append(f"{path}.{key}: additional property not allowed")
            elif isinstance(additional, dict):
                errors.extend(validate_jsonschema(value, additional, f"{path}.{key}"))
    if isinstance(instance, list) and "items" in schema:
        item_schema = schema["items"]
        if isinstance(item_schema, dict):
            for index, value in enumerate(instance):
                errors.extend(validate_jsonschema(value, item_schema, f"{path}[{index}]"))
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            errors.append(f"{path}: expected at least {min_items} items")
        if isinstance(max_items, int) and len(instance) > max_items:
            errors.append(f"{path}: expected at most {max_items} items")
    if isinstance(instance, str):
        min_length = schema.get("minLength")
        max_length = schema.get("maxLength")
        if isinstance(min_length, int) and len(instance) < min_length:
            errors.append(f"{path}: string shorter than minLength {min_length}")
        if isinstance(max_length, int) and len(instance) > max_length:
            errors.append(f"{path}: string longer than maxLength {max_length}")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            errors.append(f"{path}: {instance} is below minimum {minimum}")
        if isinstance(maximum, (int, float)) and instance > maximum:
            errors.append(f"{path}: {instance} is above maximum {maximum}")
    return errors


def _type_matches(instance: Any, expected: Any) -> bool:
    names = expected if isinstance(expected, list) else [expected]
    return any(_single_type_matches(instance, name) for name in names)


def _single_type_matches(instance: Any, expected: Any) -> bool:
    if expected == "object":
        return isinstance(instance, dict)
    if expected == "array":
        return isinstance(instance, list)
    if expected == "string":
        return isinstance(instance, str)
    if expected == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if expected == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if expected == "boolean":
        return isinstance(instance, bool)
    if expected == "null":
        return instance is None
    return True


def _json_type(instance: Any) -> str:
    if instance is None:
        return "null"
    if isinstance(instance, bool):
        return "boolean"
    if isinstance(instance, int):
        return "integer"
    if isinstance(instance, float):
        return "number"
    if isinstance(instance, str):
        return "string"
    if isinstance(instance, list):
        return "array"
    if isinstance(instance, dict):
        return "object"
    return type(instance).__name__

"""Pure bounded decoding for caller-provided Markdown export templates."""

from __future__ import annotations

import json
from typing import Any

from .template_schema import TemplateValidationError, validate_template


MAX_TEMPLATE_BYTES = 256 * 1024


class TemplateStoreError(ValueError):
    def __init__(self, message: str, *, code: str = "template_store_error"):
        self.code = code
        super().__init__(message)

    def to_json(self) -> dict[str, str]:
        return {"status": "error", "code": self.code, "message": str(self)}


def read_template_bytes(data: bytes, *, label: str = "template") -> dict[str, Any]:
    """Decode and validate a bounded template payload without expanding it."""
    if len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateStoreError(
            f"{label} exceeds the {MAX_TEMPLATE_BYTES}-byte limit",
            code="template_too_large",
        )
    try:
        value = json.loads(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise TemplateStoreError(f"{label} is not UTF-8", code="invalid_template") from exc
    except json.JSONDecodeError as exc:
        raise TemplateStoreError(
            f"{label} is not valid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}",
            code="invalid_template",
        ) from exc
    except RecursionError as exc:
        raise TemplateValidationError.nesting() from exc
    validate_template(value)
    return value

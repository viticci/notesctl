"""Versioned, dependency-free schema for custom Markdown export templates.

Templates are data, never executable code.  The renderer only interprets the
small set of modes declared here and performs literal replacement of
allowlisted ``{{placeholder}}`` tokens in text-bearing rule fields.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .input_io import MAX_USER_JSON_DEPTH, validate_json_nesting


SCHEMA_VERSION = 1
STANDARD_TEMPLATE_NAME = "standard-markdown"

RULE_IDS = (
    "document.header",
    "document.footer",
    "document.separator",
    "block.title",
    "block.heading",
    "block.subheading",
    "block.body",
    "block.bulleted",
    "block.dashed",
    "block.numbered",
    "block.checklist.checked",
    "block.checklist.unchecked",
    "block.code",
    "paragraph.quote",
    "inline.bold",
    "inline.italic",
    "inline.underline",
    "inline.strikethrough",
    "inline.link",
    "inline.superscript",
    "inline.subscript",
    "inline.highlight.purple",
    "inline.highlight.pink",
    "inline.highlight.orange",
    "inline.highlight.mint",
    "inline.highlight.blue",
    "inline.color",
    "attachment.image",
    "attachment.drawing.classic",
    "attachment.drawing.paper",
    "attachment.table",
    "attachment.audio",
    "attachment.video",
    "attachment.pdf",
    "attachment.scan",
    "attachment.map",
    "attachment.url.image",
    "attachment.url",
    "attachment.other",
)

RULE_MODES = frozenset({"wrap", "linePrefix", "pattern", "plain", "omit"})
RULE_JOINS = frozenset({"line", "paragraph"})
ASSET_MODES = frozenset({"copy", "reference", "omit"})
PATH_STYLES = frozenset({"relative", "absolute"})

INLINE_ORDER_VALUES = (
    "superscript",
    "subscript",
    "highlight",
    "strikethrough",
    "underline",
    "italic",
    "bold",
    "color",
    "link",
)

PLACEHOLDERS = frozenset(
    {
        "content",
        "title",
        "id",
        "uuid",
        "folder",
        "account",
        "created",
        "modified",
        "tags",
        "index",
        "checked",
        "url",
        "path",
        "alt",
        "caption",
        "filename",
        "kind",
        "uti",
        "color",
        "highlight",
        "exportStem",
    }
)

_TOP_LEVEL_KEYS = frozenset(
    {"schemaVersion", "name", "description", "extends", "assets", "inlineOrder", "rules", "options"}
)
_RULE_KEYS = frozenset({"mode", "before", "after", "value", "join", "format"})
_ASSET_KEYS = frozenset({"mode", "pathStyle", "directory"})
_OPTION_KEYS = frozenset({"titleFallback", "richLinkImages", "richLinkImageCaption"})
_RICH_LINK_IMAGE_CAPTIONS = frozenset({"none", "followingItalicParagraph"})
_TOKEN_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


class TemplateValidationError(ValueError):
    """Raised with deterministic JSON-path validation errors."""

    code = "invalid_template"

    def __init__(self, errors: list[dict[str, str]]):
        self.errors = errors
        super().__init__("Template is invalid")

    @classmethod
    def nesting(cls) -> "TemplateValidationError":
        return cls(
            [
                {
                    "path": "$",
                    "message": (
                        f"must not exceed {MAX_USER_JSON_DEPTH} levels of JSON nesting"
                    ),
                }
            ]
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "status": "error",
            "code": self.code,
            "message": str(self),
            "errors": self.errors,
        }


def _wrap(before: str, after: str = "", *, join: str | None = None) -> dict[str, Any]:
    rule: dict[str, Any] = {"mode": "wrap", "before": before, "after": after}
    if join:
        rule["join"] = join
    return rule


def _pattern(value: str, *, join: str | None = None, format: str | None = None) -> dict[str, Any]:
    rule: dict[str, Any] = {"mode": "pattern", "value": value}
    if join:
        rule["join"] = join
    if format:
        rule["format"] = format
    return rule


def standard_template() -> dict[str, Any]:
    """Return a fresh, fully expanded standard Markdown template."""

    rules: dict[str, dict[str, Any]] = {
        "document.header": _pattern(""),
        "document.footer": _pattern(""),
        "document.separator": _pattern("\n\n---\n\n"),
        "block.title": _wrap("# ", join="paragraph"),
        "block.heading": _wrap("## ", join="paragraph"),
        "block.subheading": _wrap("### ", join="paragraph"),
        "block.body": {"mode": "plain", "join": "paragraph"},
        "block.bulleted": _wrap("- ", join="line"),
        "block.dashed": _wrap("- ", join="line"),
        "block.numbered": _pattern("{{index}}. {{content}}", join="line"),
        "block.checklist.checked": _wrap("- [x] ", join="line"),
        "block.checklist.unchecked": _wrap("- [ ] ", join="line"),
        "block.code": _wrap("```\n", "\n```", join="paragraph"),
        "paragraph.quote": {"mode": "linePrefix", "value": "> ", "join": "paragraph"},
        "inline.bold": _wrap("**", "**"),
        "inline.italic": _wrap("*", "*"),
        "inline.underline": _wrap("<u>", "</u>"),
        "inline.strikethrough": _wrap("~~", "~~"),
        "inline.link": _pattern("[{{content}}]({{url}})"),
        "inline.superscript": _wrap("<sup>", "</sup>"),
        "inline.subscript": _wrap("<sub>", "</sub>"),
        "inline.highlight.purple": _wrap("==", "=="),
        "inline.highlight.pink": _wrap("==", "=="),
        "inline.highlight.orange": _wrap("==", "=="),
        "inline.highlight.mint": _wrap("==", "=="),
        "inline.highlight.blue": _wrap("==", "=="),
        "inline.color": {"mode": "plain"},
        "attachment.image": _pattern("![{{alt}}]({{path}})"),
        "attachment.drawing.classic": _pattern("![{{alt}}]({{path}})", format="svg"),
        "attachment.drawing.paper": _pattern("![{{alt}}]({{path}})", format="svg"),
        "attachment.table": {"mode": "plain", "join": "paragraph"},
        "attachment.audio": _pattern("[{{alt}}]({{path}})"),
        "attachment.video": _pattern("[{{alt}}]({{path}})"),
        "attachment.pdf": _pattern("[{{alt}}]({{path}})"),
        "attachment.scan": _pattern("![{{alt}}]({{path}})"),
        "attachment.map": _pattern("[{{alt}}]({{url}})"),
        "attachment.url.image": _pattern("![{{alt}}]({{url}})"),
        "attachment.url": _pattern("[{{alt}}]({{url}})"),
        "attachment.other": _pattern("[{{alt}}]({{path}})"),
    }
    return {
        "schemaVersion": SCHEMA_VERSION,
        "name": STANDARD_TEMPLATE_NAME,
        "description": "NotesCTL standard Markdown export",
        "extends": STANDARD_TEMPLATE_NAME,
        "assets": {
            "mode": "copy",
            "pathStyle": "relative",
            "directory": "{{exportStem}}.assets",
        },
        "inlineOrder": list(INLINE_ORDER_VALUES),
        "rules": rules,
        "options": {
            "titleFallback": True,
            "richLinkImages": False,
            "richLinkImageCaption": "none",
        },
    }


def _error(errors: list[dict[str, str]], path: str, message: str) -> None:
    errors.append({"path": path, "message": message})


def _validate_tokens(value: str, path: str, errors: list[dict[str, str]]) -> None:
    matches = list(_TOKEN_RE.finditer(value))
    for match in matches:
        name = match.group(1).strip()
        if name not in PLACEHOLDERS:
            _error(errors, path, f"unknown placeholder '{{{{{name}}}}}'")
    stripped = _TOKEN_RE.sub("", value)
    if "{{" in stripped or "}}" in stripped:
        _error(errors, path, "contains an unmatched or malformed placeholder")


def _validate_rule(rule_id: str, rule: Any, errors: list[dict[str, str]]) -> dict[str, Any] | None:
    path = f"$.rules.{rule_id}"
    if not isinstance(rule, dict):
        _error(errors, path, "must be an object")
        return None
    for key in sorted(set(rule) - _RULE_KEYS):
        _error(errors, f"{path}.{key}", "is not allowed")

    mode = rule.get("mode")
    if not isinstance(mode, str) or mode not in RULE_MODES:
        _error(errors, f"{path}.mode", f"must be one of {', '.join(sorted(RULE_MODES))}")
        return None

    allowed_for_mode = {
        "wrap": {"mode", "before", "after", "join", "format"},
        "linePrefix": {"mode", "value", "join", "format"},
        "pattern": {"mode", "value", "join", "format"},
        "plain": {"mode", "join", "format"},
        "omit": {"mode", "join", "format"},
    }[mode]
    for key in sorted(set(rule) - allowed_for_mode):
        _error(errors, f"{path}.{key}", f"is not valid for mode {mode}")

    if mode == "wrap":
        for key in ("before", "after"):
            if not isinstance(rule.get(key), str):
                _error(errors, f"{path}.{key}", "must be a string")
            else:
                _validate_tokens(rule[key], f"{path}.{key}", errors)
    elif mode in {"linePrefix", "pattern"}:
        if not isinstance(rule.get("value"), str):
            _error(errors, f"{path}.value", "must be a string")
        else:
            _validate_tokens(rule["value"], f"{path}.value", errors)

    if "join" in rule and (
        not isinstance(rule["join"], str) or rule["join"] not in RULE_JOINS
    ):
        _error(errors, f"{path}.join", "must be 'line' or 'paragraph'")
    if "format" in rule:
        if rule_id not in {"attachment.drawing.classic", "attachment.drawing.paper"}:
            _error(errors, f"{path}.format", "is only allowed for drawing attachment rules")
        elif rule["format"] != "svg":
            _error(errors, f"{path}.format", "must be 'svg'")
    return rule.copy()


def _validate_assets(value: Any, errors: list[dict[str, str]]) -> dict[str, Any] | None:
    path = "$.assets"
    if not isinstance(value, dict):
        _error(errors, path, "must be an object")
        return None
    for key in sorted(set(value) - _ASSET_KEYS):
        _error(errors, f"{path}.{key}", "is not allowed")
    asset_mode = value.get("mode")
    if not isinstance(asset_mode, str) or asset_mode not in ASSET_MODES:
        _error(errors, f"{path}.mode", "must be copy, reference, or omit")
    path_style = value.get("pathStyle")
    if not isinstance(path_style, str) or path_style not in PATH_STYLES:
        _error(errors, f"{path}.pathStyle", "must be relative or absolute")
    directory = value.get("directory")
    if not isinstance(directory, str):
        _error(errors, f"{path}.directory", "must be a string")
    else:
        _validate_tokens(directory, f"{path}.directory", errors)
        # Replace dynamic segments before checking the static path shape. The
        # renderer repeats this check after substituting real note metadata,
        # which protects placeholders such as {{title}} at export time.
        probe = _TOKEN_RE.sub("segment", directory).strip()
        candidate = Path(probe).expanduser()
        if not probe:
            _error(errors, f"{path}.directory", "must not be empty")
        elif candidate.is_absolute() or ".." in candidate.parts:
            _error(errors, f"{path}.directory", "must stay within the Markdown output directory")
    return value.copy()


def validate_template(template: Any) -> dict[str, Any]:
    """Validate *template* and return a fully normalized copy.

    ``extends: standard-markdown`` templates may contain only overrides.  The
    returned object always contains every rule required by the renderer.
    """

    errors: list[dict[str, str]] = []
    try:
        validate_json_nesting(template, label="template")
    except ValueError as exc:
        raise TemplateValidationError.nesting() from exc
    if not isinstance(template, dict):
        raise TemplateValidationError([{"path": "$", "message": "must be a JSON object"}])

    for key in sorted(set(template) - _TOP_LEVEL_KEYS):
        _error(errors, f"$.{key}", "is not allowed")

    version = template.get("schemaVersion")
    if version != SCHEMA_VERSION or isinstance(version, bool):
        _error(errors, "$.schemaVersion", f"must equal {SCHEMA_VERSION}")

    extends = template.get("extends", STANDARD_TEMPLATE_NAME)
    if extends != STANDARD_TEMPLATE_NAME:
        _error(errors, "$.extends", f"must equal {STANDARD_TEMPLATE_NAME!r}")

    for key in ("name", "description"):
        if key in template and not isinstance(template[key], str):
            _error(errors, f"$.{key}", "must be a string")
        elif isinstance(template.get(key), str) and len(template[key]) > 512:
            _error(errors, f"$.{key}", "must be at most 512 characters")

    normalized = standard_template()
    normalized["extends"] = STANDARD_TEMPLATE_NAME
    for key in ("name", "description"):
        if key in template:
            normalized[key] = template[key]

    if "assets" in template:
        if isinstance(template["assets"], dict):
            merged_assets = {**normalized["assets"], **template["assets"]}
        else:
            merged_assets = template["assets"]
        validated_assets = _validate_assets(merged_assets, errors)
        if validated_assets is not None:
            normalized["assets"] = validated_assets

    if "inlineOrder" in template:
        order = template["inlineOrder"]
        if not isinstance(order, list):
            _error(errors, "$.inlineOrder", "must be an array")
        else:
            seen: set[str] = set()
            for index, item in enumerate(order):
                item_path = f"$.inlineOrder[{index}]"
                if not isinstance(item, str) or item not in INLINE_ORDER_VALUES:
                    _error(errors, item_path, f"must be one of {', '.join(INLINE_ORDER_VALUES)}")
                elif item in seen:
                    _error(errors, item_path, "must be unique")
                else:
                    seen.add(item)
            if len(order) != len(INLINE_ORDER_VALUES) or seen != set(INLINE_ORDER_VALUES):
                _error(errors, "$.inlineOrder", "must contain every inline formatter exactly once")
            else:
                normalized["inlineOrder"] = list(order)

    if "options" in template:
        options = template["options"]
        if not isinstance(options, dict):
            _error(errors, "$.options", "must be an object")
        else:
            for key in sorted(set(options) - _OPTION_KEYS):
                _error(errors, f"$.options.{key}", "is not allowed")
            if "titleFallback" in options and not isinstance(options["titleFallback"], bool):
                _error(errors, "$.options.titleFallback", "must be a boolean")
            if isinstance(options.get("titleFallback"), bool):
                normalized["options"]["titleFallback"] = options["titleFallback"]
            if "richLinkImages" in options and not isinstance(options["richLinkImages"], bool):
                _error(errors, "$.options.richLinkImages", "must be a boolean")
            if isinstance(options.get("richLinkImages"), bool):
                normalized["options"]["richLinkImages"] = options["richLinkImages"]
            caption_mode = options.get("richLinkImageCaption")
            if "richLinkImageCaption" in options and (
                not isinstance(caption_mode, str)
                or caption_mode not in _RICH_LINK_IMAGE_CAPTIONS
            ):
                _error(
                    errors,
                    "$.options.richLinkImageCaption",
                    "must be 'none' or 'followingItalicParagraph'",
                )
            if isinstance(caption_mode, str) and caption_mode in _RICH_LINK_IMAGE_CAPTIONS:
                normalized["options"]["richLinkImageCaption"] = caption_mode

    rules = template.get("rules", {})
    if not isinstance(rules, dict):
        _error(errors, "$.rules", "must be an object")
    else:
        for rule_id in sorted(set(rules) - set(RULE_IDS)):
            _error(errors, f"$.rules.{rule_id}", "unknown rule id")
        for rule_id in RULE_IDS:
            if rule_id not in rules:
                continue
            validated = _validate_rule(rule_id, rules[rule_id], errors)
            if validated is not None:
                normalized["rules"][rule_id] = validated

    if errors:
        raise TemplateValidationError(errors)
    return normalized

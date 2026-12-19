"""SVG export for decoded PencilKit drawings."""

from __future__ import annotations

import math
import re
from typing import Any

# Vertical space between drawings stacked into one SVG document.
DRAWING_GAP = 16

_ROOT_TAG_RE = re.compile(r"<svg\b[^>]*>")
_ROOT_WIDTH_RE = re.compile(r'\swidth="(\d+(?:\.\d+)?)"')
_ROOT_HEIGHT_RE = re.compile(r'\sheight="(\d+(?:\.\d+)?)"')


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _format(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:.3f}".rstrip("0").rstrip(".")


def _stroke_box(strokes: list[dict]) -> tuple[int, int, int, int] | None:
    """Return the integer x, y, width and height covering every exported path
    and half of its stroke width, or None when no path is exported."""

    left = top = math.inf
    right = bottom = -math.inf
    for stroke in strokes:
        points = stroke.get("points") or []
        if len(points) < 2:
            continue
        radius = abs(_number(stroke.get("width", 1))) / 2
        for point in points:
            x = _number(point.get("x", 0))
            y = _number(point.get("y", 0))
            left = min(left, x - radius)
            top = min(top, y - radius)
            right = max(right, x + radius)
            bottom = max(bottom, y + radius)
    if left > right:
        return None
    x = math.floor(left)
    y = math.floor(top)
    return x, y, max(1, math.ceil(right) - x), max(1, math.ceil(bottom) - y)


def drawing_to_svg(drawing: dict) -> str:
    """Render decoded PencilKit strokes as a standalone SVG document.

    The root width, height, and viewBox cover every stroke plus half its
    width at one user unit per pixel, so viewers and svg_import keep the whole
    drawing visible instead of clipping it to a default viewport.
    """

    strokes = drawing.get("strokes") or []
    root = '<svg xmlns="http://www.w3.org/2000/svg" version="1.1"'
    box = _stroke_box(strokes)
    if box is not None:
        root += ' width="{2}" height="{3}" viewBox="{0} {1} {2} {3}"'.format(*box)
    parts = [root + ">"]
    for stroke in strokes:
        points = stroke.get("points") or []
        if len(points) < 2:
            continue
        path = "M " + " L ".join(
            f"{point.get('x', 0)} {point.get('y', 0)}" for point in points
        )
        color = stroke.get("color") or {}
        stroke_color = (
            f"rgba({color.get('red', 0)},{color.get('green', 0)},"
            f"{color.get('blue', 0)},{color.get('alpha', 1)})"
        )
        width = stroke.get("width", 1)
        parts.append(
            f'<path d="{path}" fill="none" stroke="{stroke_color}" '
            f'stroke-width="{width}" stroke-linecap="round" '
            'stroke-linejoin="round"/>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def join_svg_documents(documents: list[str]) -> str:
    """Combine standalone SVG documents into one well-formed SVG document.

    A single document is returned unchanged. Several documents are stacked
    top to bottom, DRAWING_GAP apart, each kept intact as a nested svg element
    with its own size and viewBox.
    """

    if len(documents) < 2:
        return "".join(documents)
    parts: list[str] = []
    width = 0.0
    height = 0.0
    for index, document in enumerate(documents):
        if index:
            height += DRAWING_GAP
        root = _ROOT_TAG_RE.search(document)
        tag = root.group(0) if root else ""
        document_width = _ROOT_WIDTH_RE.search(tag)
        document_height = _ROOT_HEIGHT_RE.search(tag)
        parts.append(f'<g transform="translate(0 {_format(height)})">\n{document}\n</g>')
        width = max(width, _number(document_width.group(1)) if document_width else 0.0)
        height += _number(document_height.group(1)) if document_height else 0.0
    size = f'width="{_format(width)}" height="{_format(height)}"'
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" version="1.1" {size} '
            f'viewBox="0 0 {_format(width)} {_format(height)}">',
            *parts,
            "</svg>",
        ]
    )

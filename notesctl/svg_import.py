"""Bounded, deterministic SVG-to-Paper drawing normalization.

The native Paper writer accepts a deliberately small JSON drawing language.
This module turns inert SVG text into that language without consulting the
filesystem, resolving URLs, running CSS, or depending on the input pathname.
It is an analyzer first: every visual approximation or omission is recorded in
an analysis receipt which callers can bind to an explicit user decision.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any, Iterable
from xml.etree import ElementTree as ET


MAX_SVG_BYTES = 1_048_576
MAX_SOURCE_ELEMENTS = 16_384
MAX_EXPANDED_ELEMENTS = 16_384
MAX_REFERENCE_EXPANSIONS = 8_192
# Attribute text parsed while rendering, counting a use-expanded subtree once
# per expansion. Honest files stay far below it: path commands, geometry work,
# and expanded elements bound the text that means something. It stops padding
# (whitespace, repeated transforms) from being re-parsed thousands of times.
MAX_EXPANDED_ATTRIBUTE_CHARACTERS = 32 * 1_048_576
MAX_TRAVERSAL_DEPTH = 64
MAX_REFERENCE_DEPTH = 32
MAX_OUTPUT_STROKES = 4_096
MAX_OUTPUT_POINTS = 100_000
MAX_NORMALIZED_BYTES = 8 * 1_048_576
MAX_COORDINATE = 1_000_000.0
MAX_STROKE_WIDTH = 8_192.0
MAX_PREVIEW_AXIS_PIXELS = 8_192
MAX_PREVIEW_TOTAL_PIXELS = 16 * 1_024 * 1_024
PREVIEW_SCALE = 2.0
MAX_ISSUES = 128
MAX_LOCATION_LENGTH = 240
MAX_SCAN_WORK = 5_000_000
MAX_DASH_WORK = 100_000
MAX_PATH_SEGMENTS = 100_000
FLATTEN_TOLERANCE = 0.25
FILL_BRUSH_WIDTH = 3.0
TARGET_FILL_SCANLINES = 96
MAX_FILL_BRUSH_WIDTH = 16.0
# PKStrokePath treats stroke points as uniform cubic B-spline control points.
# Matching the native shape fallback's densifyLine(step: 4), editable outlines
# keep control points at most this far apart so corners and edges stay put.
MAX_CONTROL_POINT_SPACING = 4.0
# SVG paints a zero-length subpath or dash with round or square caps as a dot.
# A dot keeps two control points this far apart so it survives normalization.
ZERO_LENGTH_DOT_OFFSET = 0.01

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
XLINK_NAMESPACE = "http://www.w3.org/1999/xlink"
XLINK_HREF = f"{{{XLINK_NAMESPACE}}}href"

_NUMBER_TEXT = r"[+-]?(?:(?:\d+(?:\.\d*)?)|(?:\.\d+))(?:[eE][+-]?\d+)?"
_NUMBER_RE = re.compile(_NUMBER_TEXT)
_LENGTH_RE = re.compile(rf"^\s*({_NUMBER_TEXT})(px|pt|pc|mm|cm|in)?\s*$", re.IGNORECASE)
_PERCENTAGE_RE = re.compile(rf"^\s*{_NUMBER_TEXT}%\s*$")
# CSS absolute units in user units (CSS pixels), where 1in = 96px = 72pt.
_ABSOLUTE_LENGTH_UNITS = {
    "px": 1.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
    "mm": 96.0 / 25.4,
    "cm": 96.0 / 2.54,
    "in": 96.0,
}
_DECLARATION_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_PROCESSING_INSTRUCTION_RE = re.compile(r"<\?(?!xml(?:\s|\?>))", re.IGNORECASE)
_START_TAG_RE = re.compile(rb"<\s*(?![!?/])(?:[A-Za-z_]|[\x80-\xff])")
_TRANSFORM_NAME_RE = re.compile(r"[A-Za-z]+")

_CONTAINERS = {"svg", "g", "a", "defs", "symbol", "use"}
_GEOMETRY = {"path", "rect", "circle", "ellipse", "line", "polyline", "polygon"}
_NON_RENDERING = {
    "title",
    "desc",
    "metadata",
    "linearGradient",
    "radialGradient",
    "stop",
    "clipPath",
    "mask",
    "pattern",
    "marker",
}
_UNSAFE_ELEMENTS = {
    "script",
    "style",
    "foreignObject",
    "iframe",
    "object",
    "embed",
    "audio",
    "video",
    "canvas",
    "animate",
    "animateMotion",
    "animateTransform",
    "set",
}
_VISUAL_MODIFIERS = {
    "clip-path",
    "mask",
    "filter",
    "marker",
    "marker-start",
    "marker-mid",
    "marker-end",
    "paint-order",
    "mix-blend-mode",
    "isolation",
    "transform-origin",
    "transform-box",
}
_STYLE_PROPERTIES = {
    "fill",
    "stroke",
    "color",
    "stroke-width",
    "opacity",
    "fill-opacity",
    "stroke-opacity",
    "fill-rule",
    "visibility",
    "display",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-miterlimit",
    "stroke-dasharray",
    "stroke-dashoffset",
    "vector-effect",
    "overflow",
}
# Inline declarations that never change editable geometry or paint. Exporters
# write them routinely (Illustrator's enable-background, rendering hints, and
# Inkscape's private -inkscape-* properties); browsers ignore them for SVG
# shapes, and the same names as presentation attributes are already ignored.
_IGNORED_STYLE_PROPERTIES = {
    "enable-background",
    "color-interpolation",
    "color-interpolation-filters",
    "color-rendering",
    "image-rendering",
    "shape-rendering",
    "text-rendering",
}

# SVG 1.1 named colours. Values are kept as hex to make the table auditable.
_NAMED_COLOR_HEX = {
    "aliceblue": "f0f8ff", "antiquewhite": "faebd7", "aqua": "00ffff",
    "aquamarine": "7fffd4", "azure": "f0ffff", "beige": "f5f5dc",
    "bisque": "ffe4c4", "black": "000000", "blanchedalmond": "ffebcd",
    "blue": "0000ff", "blueviolet": "8a2be2", "brown": "a52a2a",
    "burlywood": "deb887", "cadetblue": "5f9ea0", "chartreuse": "7fff00",
    "chocolate": "d2691e", "coral": "ff7f50", "cornflowerblue": "6495ed",
    "cornsilk": "fff8dc", "crimson": "dc143c", "cyan": "00ffff",
    "darkblue": "00008b", "darkcyan": "008b8b", "darkgoldenrod": "b8860b",
    "darkgray": "a9a9a9", "darkgreen": "006400", "darkgrey": "a9a9a9",
    "darkkhaki": "bdb76b", "darkmagenta": "8b008b", "darkolivegreen": "556b2f",
    "darkorange": "ff8c00", "darkorchid": "9932cc", "darkred": "8b0000",
    "darksalmon": "e9967a", "darkseagreen": "8fbc8f", "darkslateblue": "483d8b",
    "darkslategray": "2f4f4f", "darkslategrey": "2f4f4f", "darkturquoise": "00ced1",
    "darkviolet": "9400d3", "deeppink": "ff1493", "deepskyblue": "00bfff",
    "dimgray": "696969", "dimgrey": "696969", "dodgerblue": "1e90ff",
    "firebrick": "b22222", "floralwhite": "fffaf0", "forestgreen": "228b22",
    "fuchsia": "ff00ff", "gainsboro": "dcdcdc", "ghostwhite": "f8f8ff",
    "gold": "ffd700", "goldenrod": "daa520", "gray": "808080",
    "green": "008000", "greenyellow": "adff2f", "grey": "808080",
    "honeydew": "f0fff0", "hotpink": "ff69b4", "indianred": "cd5c5c",
    "indigo": "4b0082", "ivory": "fffff0", "khaki": "f0e68c",
    "lavender": "e6e6fa", "lavenderblush": "fff0f5", "lawngreen": "7cfc00",
    "lemonchiffon": "fffacd", "lightblue": "add8e6", "lightcoral": "f08080",
    "lightcyan": "e0ffff", "lightgoldenrodyellow": "fafad2", "lightgray": "d3d3d3",
    "lightgreen": "90ee90", "lightgrey": "d3d3d3", "lightpink": "ffb6c1",
    "lightsalmon": "ffa07a", "lightseagreen": "20b2aa", "lightskyblue": "87cefa",
    "lightslategray": "778899", "lightslategrey": "778899", "lightsteelblue": "b0c4de",
    "lightyellow": "ffffe0", "lime": "00ff00", "limegreen": "32cd32",
    "linen": "faf0e6", "magenta": "ff00ff", "maroon": "800000",
    "mediumaquamarine": "66cdaa", "mediumblue": "0000cd", "mediumorchid": "ba55d3",
    "mediumpurple": "9370db", "mediumseagreen": "3cb371", "mediumslateblue": "7b68ee",
    "mediumspringgreen": "00fa9a", "mediumturquoise": "48d1cc", "mediumvioletred": "c71585",
    "midnightblue": "191970", "mintcream": "f5fffa", "mistyrose": "ffe4e1",
    "moccasin": "ffe4b5", "navajowhite": "ffdead", "navy": "000080",
    "oldlace": "fdf5e6", "olive": "808000", "olivedrab": "6b8e23",
    "orange": "ffa500", "orangered": "ff4500", "orchid": "da70d6",
    "palegoldenrod": "eee8aa", "palegreen": "98fb98", "paleturquoise": "afeeee",
    "palevioletred": "db7093", "papayawhip": "ffefd5", "peachpuff": "ffdab9",
    "peru": "cd853f", "pink": "ffc0cb", "plum": "dda0dd",
    "powderblue": "b0e0e6", "purple": "800080", "red": "ff0000",
    "rosybrown": "bc8f8f", "royalblue": "4169e1", "saddlebrown": "8b4513",
    "salmon": "fa8072", "sandybrown": "f4a460", "seagreen": "2e8b57",
    "seashell": "fff5ee", "sienna": "a0522d", "silver": "c0c0c0",
    "skyblue": "87ceeb", "slateblue": "6a5acd", "slategray": "708090",
    "slategrey": "708090", "snow": "fffafa", "springgreen": "00ff7f",
    "steelblue": "4682b4", "tan": "d2b48c", "teal": "008080",
    "thistle": "d8bfd8", "tomato": "ff6347", "turquoise": "40e0d0",
    "violet": "ee82ee", "wheat": "f5deb3", "white": "ffffff",
    "whitesmoke": "f5f5f5", "yellow": "ffff00", "yellowgreen": "9acd32",
}

Color = tuple[int, int, int, float]
Paint = Color | str | None
Point = tuple[float, float]
Matrix = tuple[float, float, float, float, float, float]
Rect = tuple[float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
CURRENT_COLOR = "currentColor"


class SVGImportError(ValueError):
    """A typed SVG import failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message[:512]
        self.details = _bounded_details(details or {})

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "error",
            "code": self.code,
            "message": self.message,
        }
        if self.details:
            result["details"] = self.details
        return result


@dataclass(frozen=True, slots=True)
class SVGImportPlan:
    """An inert import plan suitable for CLI policy checks and JSON output."""

    _drawing_json: bytes
    _analysis_json: bytes
    _analysis_digest: str
    _required_losses: tuple[str, ...]
    importable: bool
    canonical_normalized_bytes: int
    classification: str
    default_write_allowed: bool

    @property
    def drawing(self) -> dict[str, Any]:
        return json.loads(self._drawing_json)

    @property
    def analysis(self) -> dict[str, Any]:
        return json.loads(self._analysis_json)

    @property
    def analysis_digest(self) -> str:
        return self._analysis_digest

    @property
    def required_losses(self) -> list[str]:
        return list(self._required_losses)

    @property
    def normalized_bytes(self) -> int:
        """Canonical normalized JSON byte count (not the JSON bytes themselves)."""

        return self.canonical_normalized_bytes

    def as_dict(self, *, include_drawing: bool = False) -> dict[str, Any]:
        """Return the bounded preflight receipt, excluding drawing by default."""

        result: dict[str, Any] = {
            "analysis": self.analysis,
            "analysisDigest": self.analysis_digest,
            "requiredLosses": list(self.required_losses),
            "importable": self.importable,
            "defaultWriteAllowed": self.default_write_allowed,
            "canonicalNormalizedBytes": self.canonical_normalized_bytes,
            "classification": self.classification,
        }
        if include_drawing:
            result["drawing"] = self.drawing
        return result

    def drawing_for_write(
        self,
        *,
        analysis_digest: str,
        accepted_losses: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Return the drawing only after the caller binds the exact receipt."""

        try:
            analysis = self.analysis
            drawing = self.drawing
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            raise SVGImportError(
                "invalid_svg",
                "SVG import plan integrity check failed",
                {"analysisDigest": self.analysis_digest},
            ) from None
        claimed_digest = analysis.pop("analysisDigest", None)
        computed_digest = "sha256:" + hashlib.sha256(
            _canonical_bytes({"analysis": analysis, "drawing": drawing})
        ).hexdigest()
        if computed_digest != self.analysis_digest or claimed_digest != self.analysis_digest:
            raise SVGImportError(
                "invalid_svg",
                "SVG import plan integrity check failed",
                {"analysisDigest": self.analysis_digest},
            )
        signed_losses = analysis.get("requiredLosses")
        signed_importable = analysis.get("importable")
        signed_classification = analysis.get("classification")
        signed_default_allowed = analysis.get("defaultWriteAllowed")
        signed_normalized_bytes = analysis.get("canonicalNormalizedBytes")
        cached_policy_matches = (
            isinstance(signed_losses, list)
            and all(isinstance(loss, str) for loss in signed_losses)
            and tuple(signed_losses) == self._required_losses
            and signed_importable is self.importable
            and signed_classification == self.classification
            and signed_default_allowed is self.default_write_allowed
            and signed_normalized_bytes == self.canonical_normalized_bytes
            and signed_normalized_bytes == len(self._drawing_json)
        )
        if not cached_policy_matches:
            raise SVGImportError(
                "invalid_svg",
                "SVG import plan integrity check failed",
                {"analysisDigest": self.analysis_digest},
            )
        if not signed_importable:
            raise SVGImportError(
                "unsupported_svg",
                "SVG contains no drawable content",
                {"analysisDigest": self.analysis_digest},
            )
        try:
            accepted = set(accepted_losses)
        except TypeError:
            raise SVGImportError(
                "unsupported_svg",
                "SVG import losses must exactly match the analyzed loss modes",
                {"analysisDigest": self.analysis_digest},
            ) from None
        if any(not isinstance(loss, str) for loss in accepted):
            raise SVGImportError(
                "unsupported_svg",
                "SVG import losses must exactly match the analyzed loss modes",
                {"analysisDigest": self.analysis_digest},
            )
        required = set(signed_losses)
        missing = [loss for loss in signed_losses if loss not in accepted]
        unexpected = sorted(accepted - required)
        if analysis_digest != self.analysis_digest or missing or unexpected:
            raise SVGImportError(
                "unsupported_svg",
                "SVG import losses require the exact analysis digest and exact acceptance set",
                {
                    "analysisDigest": self.analysis_digest,
                    "missingLosses": missing,
                    "unexpectedLosses": unexpected,
                    "digestMatched": analysis_digest == self.analysis_digest,
                },
            )
        return drawing


@dataclass(slots=True)
class _Style:
    fill: Paint = (0, 0, 0, 1.0)
    stroke: Paint = None
    color: Color = (0, 0, 0, 1.0)
    stroke_width: float = 1.0
    fill_opacity: float = 1.0
    stroke_opacity: float = 1.0
    opacity: float = 1.0
    fill_rule: str = "nonzero"
    visibility: str = "visible"
    display: str = "inline"
    linecap: str = "butt"
    linejoin: str = "miter"
    miterlimit: float = 4.0
    dasharray: tuple[float, ...] | None = None
    dashoffset: float = 0.0
    vector_effect: str = "none"
    overflow: str = "visible"

    def copy(self) -> _Style:
        return _Style(
            self.fill,
            self.stroke,
            self.color,
            self.stroke_width,
            self.fill_opacity,
            self.stroke_opacity,
            1.0,
            self.fill_rule,
            self.visibility,
            "inline",
            self.linecap,
            self.linejoin,
            self.miterlimit,
            self.dasharray,
            self.dashoffset,
            "none",
            "visible",
        )


@dataclass(slots=True)
class _Subpath:
    points: list[Point]
    closed: bool = False


@dataclass(slots=True)
class _Budget:
    source_elements: int = 0
    expanded_elements: int = 0
    reference_expansions: int = 0
    geometry_segments: int = 0
    path_commands: int = 0
    strokes: int = 0
    points: int = 0
    scan_work: int = 0
    dash_work: int = 0
    issue_count: int = 0


def _bounded_details(value: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return "..."
    if isinstance(value, dict):
        return {
            str(key)[:80]: _bounded_details(item, depth + 1)
            for key, item in list(value.items())[:16]
        }
    if isinstance(value, (list, tuple)):
        return [_bounded_details(item, depth + 1) for item in value[:16]]
    if isinstance(value, str):
        return value[:256]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:256]


def _fail(code: str, message: str, **details: Any) -> None:
    raise SVGImportError(code, message, details)


def _charge_geometry(budget: _Budget, count: int) -> None:
    if count > MAX_PATH_SEGMENTS - budget.geometry_segments:
        _fail(
            "svg_complexity_limit",
            "SVG geometry exceeds the cumulative segment-work limit",
            used=budget.geometry_segments + count,
            maximum=MAX_PATH_SEGMENTS,
        )
    budget.geometry_segments += count


def _local_name(name: str) -> str:
    if name.startswith("{"):
        return name.split("}", 1)[1]
    return name.split(":", 1)[-1]


def _namespace(name: str) -> str | None:
    if name.startswith("{"):
        return name[1:].split("}", 1)[0]
    return None


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _number(value: str, *, what: str, default: float | None = None) -> float:
    if value is None or not str(value).strip():
        if default is not None:
            return default
        _fail("invalid_svg", f"{what} requires a number")
    match = _LENGTH_RE.fullmatch(str(value))
    # IGNORECASE folds Unicode too: a dotless i (U+0131) matches the unit "in"
    # but lowers to a key the table lacks.
    scale = _ABSOLUTE_LENGTH_UNITS.get((match.group(2) or "px").lower()) if match else None
    if scale is None:
        _fail("invalid_svg", f"{what} must be a finite number or absolute length")
    result = float(match.group(1)) * scale
    if not math.isfinite(result) or abs(result) > MAX_COORDINATE:
        _fail("invalid_svg", f"{what} is outside the supported coordinate range")
    return result


def _viewport_length(
    value: str | None,
    *,
    what: str,
    automatic: float,
) -> float:
    if value is None or value.strip().lower() == "auto":
        return automatic
    if value.strip() == "100%":
        return automatic
    return _number(value, what=what)


def _root_viewport_size(
    element: ET.Element,
    viewbox: tuple[float, float, float, float] | None,
) -> tuple[float, float]:
    """Size the outermost viewport the way a standalone SVG image is sized.

    Missing, ``auto``, and percentage dimensions have no external CSS box
    here. A usable viewBox then supplies the intrinsic size, and one explicit
    dimension scales the other by the viewBox aspect ratio. Only a document
    without a usable viewBox falls back to the CSS default of 300 by 150.
    """

    def length(name: str) -> float:
        value = element.get(name)
        if value is not None and _PERCENTAGE_RE.match(value):
            return math.nan
        return _viewport_length(value, what=f"svg {name}", automatic=math.nan)

    width = length("width")
    height = length("height")
    if viewbox is not None and viewbox[2] > 0 and viewbox[3] > 0:
        if math.isnan(width) and math.isnan(height):
            return viewbox[2], viewbox[3]
        if math.isnan(width):
            return height * viewbox[2] / viewbox[3], height
        if math.isnan(height):
            return width, width * viewbox[3] / viewbox[2]
        return width, height
    return (
        300.0 if math.isnan(width) else width,
        150.0 if math.isnan(height) else height,
    )


def _unit_number(value: str, *, what: str, default: float) -> float:
    if value is None or not str(value).strip():
        return default
    if not re.fullmatch(rf"\s*{_NUMBER_TEXT}\s*", str(value)):
        _fail("invalid_svg", f"{what} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        _fail("invalid_svg", f"{what} must be finite")
    return result


def _opacity(value: str, *, what: str, default: float) -> float:
    text = "" if value is None else str(value).strip()
    if text.endswith("%"):
        # CSS Color 4 accepts opacity percentages, such as opacity="50%".
        if not text[:-1].strip():
            _fail("invalid_svg", f"{what} must be a finite number")
        result = _unit_number(text[:-1], what=what, default=default) / 100.0
    else:
        result = _unit_number(value, what=what, default=default)
    if result < 0.0 or result > 1.0:
        _fail("invalid_svg", f"{what} must be between 0 and 1")
    return result


def _matrix_multiply(left: Matrix, right: Matrix) -> Matrix:
    a, b, c, d, e, f = left
    g, h, i, j, k, last = right
    values = (
        a * g + c * h,
        b * g + d * h,
        a * i + c * j,
        b * i + d * j,
        a * k + c * last + e,
        b * k + d * last + f,
    )
    if any(not math.isfinite(value) or abs(value) > MAX_COORDINATE * MAX_COORDINATE for value in values):
        _fail("invalid_svg", "SVG transform is outside the supported range")
    return values


def _transform_point(matrix: Matrix, point: Point) -> Point:
    a, b, c, d, e, f = matrix
    x, y = point
    result = (a * x + c * y + e, b * x + d * y + f)
    if any(not math.isfinite(value) or abs(value) > MAX_COORDINATE for value in result):
        _fail("invalid_svg", "SVG coordinates are outside the supported range")
    return result


def _matrix_scales(matrix: Matrix) -> tuple[float, float]:
    a, b, c, d, _, _ = matrix
    trace = a * a + b * b + c * c + d * d
    det2 = (a * d - b * c) ** 2
    disc = max(0.0, trace * trace - 4.0 * det2)
    maximum = math.sqrt(max(0.0, (trace + math.sqrt(disc)) / 2.0))
    minimum = math.sqrt(max(0.0, (trace - math.sqrt(disc)) / 2.0))
    return minimum, maximum


def _intersect_rect(left: Rect | None, right: Rect) -> Rect | None:
    if left is None:
        return right
    x1 = max(left[0], right[0])
    y1 = max(left[1], right[1])
    x2 = min(left[2], right[2])
    y2 = min(left[3], right[3])
    if x2 <= x1 or y2 <= y1:
        return (x1, y1, x1, y1)
    return (x1, y1, x2, y2)


def _mapped_axis_aligned_rect(matrix: Matrix, x: float, y: float, width: float, height: float) -> Rect | None:
    a, b, c, d, _, _ = matrix
    axis_aligned = (abs(b) <= 1e-9 and abs(c) <= 1e-9) or (
        abs(a) <= 1e-9 and abs(d) <= 1e-9
    )
    if not axis_aligned:
        return None
    corners = [
        _transform_point(matrix, (x, y)),
        _transform_point(matrix, (x + width, y)),
        _transform_point(matrix, (x, y + height)),
        _transform_point(matrix, (x + width, y + height)),
    ]
    return (
        min(point[0] for point in corners),
        min(point[1] for point in corners),
        max(point[0] for point in corners),
        max(point[1] for point in corners),
    )


def _clip_segment(start: Point, end: Point, rect: Rect) -> tuple[Point, Point] | None:
    """Liang-Barsky centerline clipping against one bounded rectangle."""

    x1, y1, x2, y2 = rect
    if x2 <= x1 or y2 <= y1:
        return None
    dx, dy = end[0] - start[0], end[1] - start[1]
    lower, upper = 0.0, 1.0
    for p, q in (
        (-dx, start[0] - x1),
        (dx, x2 - start[0]),
        (-dy, start[1] - y1),
        (dy, y2 - start[1]),
    ):
        if abs(p) <= 1e-15:
            if q < 0:
                return None
            continue
        value = q / p
        if p < 0:
            lower = max(lower, value)
        else:
            upper = min(upper, value)
        if lower > upper:
            return None
    return (
        (start[0] + lower * dx, start[1] + lower * dy),
        (start[0] + upper * dx, start[1] + upper * dy),
    )


def _clip_polyline(points: list[Point], rect: Rect) -> tuple[list[list[Point]], bool]:
    if len(points) < 2:
        return [], False
    pieces: list[list[Point]] = []
    current: list[Point] | None = None
    changed = False
    for start, end in zip(points, points[1:]):
        clipped = _clip_segment(start, end, rect)
        if clipped is None:
            changed = True
            current = None
            continue
        clipped_start, clipped_end = clipped
        if clipped_start != start or clipped_end != end:
            changed = True
        if current is not None and current[-1] == clipped_start:
            current.append(clipped_end)
        else:
            current = [clipped_start, clipped_end]
            pieces.append(current)
    return pieces, changed


def _parse_transform(value: str | None) -> Matrix:
    if value is None or not value.strip():
        return IDENTITY
    pos = 0
    result = IDENTITY
    text = value
    first = True
    while pos < len(text):
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text):
            break
        if text[pos] == ",":
            if first:
                _fail("invalid_svg", "transform list cannot begin with a comma")
            pos += 1
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos >= len(text):
                break
            if text[pos] == ",":
                _fail("invalid_svg", "transform list contains a repeated comma")
        name_match = _TRANSFORM_NAME_RE.match(text, pos)
        if not name_match:
            _fail("invalid_svg", "transform contains an invalid token")
        name = name_match.group(0)
        pos = name_match.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
        if pos >= len(text) or text[pos] != "(":
            _fail("invalid_svg", f"transform {name} requires parentheses")
        end = text.find(")", pos + 1)
        if end < 0 or "(" in text[pos + 1 : end]:
            _fail("invalid_svg", f"transform {name} has malformed arguments")
        raw = text[pos + 1 : end]
        scanner = _NumberListScanner(raw, "transform")
        args = scanner.all_numbers(max_values=64)
        pos = end + 1
        lower = name.lower()
        if lower == "matrix" and len(args) == 6:
            operation = tuple(args)  # type: ignore[assignment]
        elif lower == "translate" and len(args) in {1, 2}:
            operation = (1.0, 0.0, 0.0, 1.0, args[0], args[1] if len(args) == 2 else 0.0)
        elif lower == "scale" and len(args) in {1, 2}:
            operation = (args[0], 0.0, 0.0, args[-1], 0.0, 0.0)
        elif lower == "rotate" and len(args) in {1, 3}:
            radians = math.radians(args[0])
            cosine, sine = math.cos(radians), math.sin(radians)
            rotation: Matrix = (cosine, sine, -sine, cosine, 0.0, 0.0)
            if len(args) == 3:
                cx, cy = args[1:]
                operation = _matrix_multiply(
                    _matrix_multiply((1, 0, 0, 1, cx, cy), rotation),
                    (1, 0, 0, 1, -cx, -cy),
                )
            else:
                operation = rotation
        elif lower in {"skewx", "skewy"} and len(args) == 1:
            tangent = math.tan(math.radians(args[0]))
            if not math.isfinite(tangent):
                _fail("invalid_svg", f"transform {name} is not finite")
            operation = (1, 0, tangent, 1, 0, 0) if lower == "skewx" else (1, tangent, 0, 1, 0, 0)
        else:
            _fail("invalid_svg", f"transform {name} has unsupported arguments")
        result = _matrix_multiply(result, operation)
        first = False
    return result


class _NumberListScanner:
    def __init__(self, text: str, what: str):
        self.text = text
        self.what = what
        self.pos = 0

    def all_numbers(self, *, max_values: int = MAX_OUTPUT_POINTS * 2) -> list[float]:
        values: list[float] = []
        first = True
        while True:
            while self.pos < len(self.text) and self.text[self.pos].isspace():
                self.pos += 1
            if self.pos >= len(self.text):
                break
            if not first and self.text[self.pos] == ",":
                self.pos += 1
                while self.pos < len(self.text) and self.text[self.pos].isspace():
                    self.pos += 1
                if self.pos >= len(self.text) or self.text[self.pos] == ",":
                    _fail("invalid_svg", f"{self.what} contains an empty number")
            elif first and self.text[self.pos] == ",":
                _fail("invalid_svg", f"{self.what} cannot begin with a comma")
            match = _NUMBER_RE.match(self.text, self.pos)
            if not match:
                _fail("invalid_svg", f"{self.what} contains an unsupported token")
            if len(values) >= max_values:
                _fail("svg_complexity_limit", f"{self.what} has too many numbers")
            result = float(match.group(0))
            if not math.isfinite(result) or abs(result) > MAX_COORDINATE:
                _fail("invalid_svg", f"{self.what} contains an out-of-range number")
            values.append(result)
            self.pos = match.end()
            first = False
        return values


def _parse_points(value: str, what: str) -> list[Point]:
    scanner = _NumberListScanner(value or "", what)
    values = scanner.all_numbers(max_values=MAX_OUTPUT_POINTS * 2)
    if len(values) % 2:
        _fail("invalid_svg", f"{what} must contain complete x/y pairs")
    return list(zip(values[::2], values[1::2], strict=True))


def _parse_color(value: str, current: Color) -> Color | None:
    text = value.strip().lower()
    if text == "none":
        return None
    if text == "currentcolor":
        return current
    if text == "transparent":
        return (0, 0, 0, 0.0)
    if text in _NAMED_COLOR_HEX:
        text = "#" + _NAMED_COLOR_HEX[text]
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) in {3, 4} and re.fullmatch(r"[0-9a-f]+", digits):
            parts = [int(char * 2, 16) for char in digits]
            if len(parts) == 3:
                parts.append(255)
            return (parts[0], parts[1], parts[2], parts[3] / 255.0)
        if len(digits) in {6, 8} and re.fullmatch(r"[0-9a-f]+", digits):
            parts = [int(digits[index : index + 2], 16) for index in range(0, len(digits), 2)]
            if len(parts) == 3:
                parts.append(255)
            return (parts[0], parts[1], parts[2], parts[3] / 255.0)
        _fail("invalid_svg", "SVG color has invalid hexadecimal syntax")
    match = re.fullmatch(r"(rgb|rgba)\((.*)\)", text)
    if not match:
        _fail("invalid_svg", "SVG color is not a supported named, hex, rgb, or rgba color")
    body = match.group(2).strip()
    alpha_text: str | None = None
    if "," in body:
        if "/" in body:
            _fail("invalid_svg", "comma-form SVG colors cannot use slash alpha")
        parts = [part.strip() for part in body.split(",")]
        if len(parts) == 4:
            alpha_text = parts.pop()
        if len(parts) != 3:
            _fail("invalid_svg", "SVG rgb color needs three channels")
    else:
        slash = body.split("/")
        if len(slash) > 2:
            _fail("invalid_svg", "SVG rgb color has invalid alpha syntax")
        parts = slash[0].split()
        if len(slash) == 2:
            alpha_text = slash[1].strip()
        if len(parts) != 3:
            _fail("invalid_svg", "SVG rgb color needs three channels")

    def channel(raw: str) -> int:
        if raw.endswith("%"):
            amount = _strict_float(raw[:-1], "RGB percentage")
            if not 0 <= amount <= 100:
                _fail("invalid_svg", "RGB percentage must be between 0 and 100")
            return int(round(amount * 2.55))
        amount = _strict_float(raw, "RGB channel")
        if not 0 <= amount <= 255:
            _fail("invalid_svg", "RGB channel must be between 0 and 255")
        return int(round(amount))

    alpha = 1.0
    if alpha_text is not None:
        if alpha_text.endswith("%"):
            alpha = _strict_float(alpha_text[:-1], "alpha percentage") / 100.0
        else:
            alpha = _strict_float(alpha_text, "alpha")
        if not 0 <= alpha <= 1:
            _fail("invalid_svg", "alpha must be between 0 and 1")
    rgb = [channel(part) for part in parts]
    return (rgb[0], rgb[1], rgb[2], alpha)


def _strict_float(value: str, what: str) -> float:
    if not re.fullmatch(_NUMBER_TEXT, value.strip()):
        _fail("invalid_svg", f"{what} must be a number")
    result = float(value)
    if not math.isfinite(result):
        _fail("invalid_svg", f"{what} must be finite")
    return result


def _color_dict(color: Color) -> dict[str, Any]:
    return {
        "red": color[0],
        "green": color[1],
        "blue": color[2],
        "alpha": _clean_float(color[3]),
    }


def _clean_float(value: float) -> int | float:
    if abs(value) < 0.0000000005:
        return 0
    rounded = round(value, 9)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def _parse_dasharray(value: str) -> tuple[float, ...] | None:
    if value.strip().lower() == "none":
        return None
    scanner = _NumberListScanner(value, "stroke-dasharray")
    numbers = scanner.all_numbers(max_values=1_024)
    if not numbers or any(item < 0 for item in numbers) or sum(numbers) <= 0:
        _fail("invalid_svg", "stroke-dasharray requires non-negative lengths with a positive sum")
    if len(numbers) % 2:
        numbers *= 2
    return tuple(numbers)


def _parse_viewbox(value: str | None) -> tuple[float, float, float, float] | None:
    if value is None:
        return None
    scanner = _NumberListScanner(value, "viewBox")
    numbers = scanner.all_numbers(max_values=4)
    if len(numbers) != 4 or numbers[2] < 0 or numbers[3] < 0:
        _fail("invalid_svg", "viewBox must contain x, y, non-negative width, and non-negative height")
    return (numbers[0], numbers[1], numbers[2], numbers[3])


def _viewbox_matrix(
    viewbox: tuple[float, float, float, float] | None,
    width: float,
    height: float,
    preserve: str | None,
) -> Matrix:
    if viewbox is None:
        return IDENTITY
    vx, vy, vw, vh = viewbox
    if width <= 0 or height <= 0:
        _fail("invalid_svg", "SVG viewport dimensions must be positive")
    tokens = (preserve or "xMidYMid meet").strip().split()
    if tokens and tokens[0] == "defer":
        tokens.pop(0)
    if not tokens:
        tokens = ["xMidYMid", "meet"]
    align = tokens[0]
    mode = tokens[1] if len(tokens) > 1 else "meet"
    if len(tokens) > 2 or mode not in {"meet", "slice"}:
        _fail("invalid_svg", "preserveAspectRatio is invalid")
    sx, sy = width / vw, height / vh
    if align == "none":
        return (sx, 0, 0, sy, -vx * sx, -vy * sy)
    match = re.fullmatch(r"x(Min|Mid|Max)Y(Min|Mid|Max)", align)
    if not match:
        _fail("invalid_svg", "preserveAspectRatio alignment is invalid")
    scale = min(sx, sy) if mode == "meet" else max(sx, sy)
    extra_x = width - vw * scale
    extra_y = height - vh * scale
    factors = {"Min": 0.0, "Mid": 0.5, "Max": 1.0}
    tx = factors[match.group(1)] * extra_x - vx * scale
    ty = factors[match.group(2)] * extra_y - vy * scale
    return (scale, 0, 0, scale, tx, ty)


class _PathScanner:
    def __init__(self, text: str):
        self.text = text
        self.pos = 0
        self.after_command = False

    def _skip_whitespace(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1

    def eof(self) -> bool:
        self._skip_whitespace()
        if self.pos < len(self.text) and self.text[self.pos] == ",":
            _fail("invalid_svg", "path contains a repeated, trailing, or command-adjacent comma")
        return self.pos >= len(self.text)

    def command(self) -> str | None:
        self._skip_whitespace()
        if self.pos < len(self.text) and self.text[self.pos] == ",":
            _fail("invalid_svg", "path contains a command-adjacent comma")
        if self.pos < len(self.text) and self.text[self.pos].isalpha():
            value = self.text[self.pos]
            self.pos += 1
            if value not in "MmLlHhVvCcSsQqTtAaZz":
                _fail("invalid_svg", f"path contains unsupported command {value}")
            self.after_command = True
            return value
        return None

    def _number_position(self) -> int:
        pos = self.pos
        while pos < len(self.text) and self.text[pos].isspace():
            pos += 1
        if pos < len(self.text) and self.text[pos] == ",":
            if self.after_command:
                _fail("invalid_svg", "path contains a command-adjacent comma")
            pos += 1
            while pos < len(self.text) and self.text[pos].isspace():
                pos += 1
            if pos >= len(self.text) or self.text[pos] == "," or self.text[pos].isalpha():
                _fail("invalid_svg", "path contains a repeated, trailing, or command-adjacent comma")
        return pos

    def has_number(self) -> bool:
        return _NUMBER_RE.match(self.text, self._number_position()) is not None

    def number(self) -> float:
        self.pos = self._number_position()
        match = _NUMBER_RE.match(self.text, self.pos)
        if not match:
            _fail("invalid_svg", "path command has incomplete parameters")
        self.pos = match.end()
        self.after_command = False
        value = float(match.group(0))
        if not math.isfinite(value) or abs(value) > MAX_COORDINATE:
            _fail("invalid_svg", "path coordinate is outside the supported range")
        return value

    def flag(self) -> bool:
        self.pos = self._number_position()
        if self.pos >= len(self.text) or self.text[self.pos] not in "01":
            _fail("invalid_svg", "path arc flags must be 0 or 1")
        result = self.text[self.pos] == "1"
        self.pos += 1
        self.after_command = False
        return result


def _distance_to_line(point: Point, start: Point, end: Point) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    if dx == 0 and dy == 0:
        return math.hypot(point[0] - start[0], point[1] - start[1])
    return abs(dy * point[0] - dx * point[1] + end[0] * start[1] - end[1] * start[0]) / math.hypot(dx, dy)


def _flatten_cubic(p0: Point, p1: Point, p2: Point, p3: Point, tolerance: float) -> list[Point]:
    result: list[Point] = []
    stack = [(p0, p1, p2, p3, 0)]
    while stack:
        a, b, c, d, depth = stack.pop()
        if depth >= 16 or max(_distance_to_line(b, a, d), _distance_to_line(c, a, d)) <= tolerance:
            result.append(d)
            continue
        ab = _mid(a, b)
        bc = _mid(b, c)
        cd = _mid(c, d)
        abc = _mid(ab, bc)
        bcd = _mid(bc, cd)
        middle = _mid(abc, bcd)
        stack.append((middle, bcd, cd, d, depth + 1))
        stack.append((a, ab, abc, middle, depth + 1))
        if len(stack) + len(result) > MAX_PATH_SEGMENTS:
            _fail("svg_complexity_limit", "path curve exceeds the flattening limit")
    return result


def _flatten_quadratic(p0: Point, p1: Point, p2: Point, tolerance: float) -> list[Point]:
    cubic1 = (p0[0] + 2 * (p1[0] - p0[0]) / 3, p0[1] + 2 * (p1[1] - p0[1]) / 3)
    cubic2 = (p2[0] + 2 * (p1[0] - p2[0]) / 3, p2[1] + 2 * (p1[1] - p2[1]) / 3)
    return _flatten_cubic(p0, cubic1, cubic2, p2, tolerance)


def _mid(left: Point, right: Point) -> Point:
    return ((left[0] + right[0]) / 2, (left[1] + right[1]) / 2)


def _flatten_arc(
    start: Point,
    radii: Point,
    rotation: float,
    large_arc: bool,
    sweep: bool,
    end: Point,
    tolerance: float,
) -> list[Point]:
    if start == end:
        return []
    rx, ry = abs(radii[0]), abs(radii[1])
    # Squaring subnormal radii can underflow to zero and must not leak a raw
    # ZeroDivisionError. SVG defines zero-radius arcs as straight segments; the
    # same bounded behavior is appropriate below useful floating precision.
    if rx < 1e-150 or ry < 1e-150:
        return [end]
    phi = math.radians(rotation % 360.0)
    cosine, sine = math.cos(phi), math.sin(phi)
    dx, dy = (start[0] - end[0]) / 2, (start[1] - end[1]) / 2
    x1p, y1p = cosine * dx + sine * dy, -sine * dx + cosine * dy
    scale = x1p * x1p / (rx * rx) + y1p * y1p / (ry * ry)
    if scale > 1:
        multiplier = math.sqrt(scale)
        rx *= multiplier
        ry *= multiplier
    numerator = max(0.0, rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p)
    denominator = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    factor = math.sqrt(numerator / denominator) if denominator else 0.0
    if large_arc == sweep:
        factor = -factor
    cxp = factor * rx * y1p / ry
    cyp = factor * -ry * x1p / rx
    cx = cosine * cxp - sine * cyp + (start[0] + end[0]) / 2
    cy = sine * cxp + cosine * cyp + (start[1] + end[1]) / 2

    def angle(ux: float, uy: float, vx: float, vy: float) -> float:
        size = math.hypot(ux, uy) * math.hypot(vx, vy)
        if not size:
            return 0.0
        result = math.acos(max(-1.0, min(1.0, (ux * vx + uy * vy) / size)))
        return -result if ux * vy - uy * vx < 0 else result

    ux, uy = (x1p - cxp) / rx, (y1p - cyp) / ry
    vx, vy = (-x1p - cxp) / rx, (-y1p - cyp) / ry
    theta = angle(1, 0, ux, uy)
    delta = angle(ux, uy, vx, vy)
    if sweep and delta < 0:
        delta += math.tau
    elif not sweep and delta > 0:
        delta -= math.tau
    max_radius = max(rx, ry)
    if tolerance >= max_radius:
        step = math.pi / 2
    else:
        step = 2 * math.acos(max(-1.0, min(1.0, 1 - tolerance / max_radius)))
    if step <= 0 or not math.isfinite(step):
        _fail("svg_complexity_limit", "path arc cannot meet the flattening tolerance")
    count = max(2, math.ceil(abs(delta) / step))
    if count > MAX_PATH_SEGMENTS:
        _fail("svg_complexity_limit", "path arc exceeds the flattening limit")
    points = []
    for index in range(1, count + 1):
        value = theta + delta * index / count
        x = cosine * rx * math.cos(value) - sine * ry * math.sin(value) + cx
        y = sine * rx * math.cos(value) + cosine * ry * math.sin(value) + cy
        points.append((x, y))
    points[-1] = end
    return points


def _parse_path(value: str, tolerance: float, budget: _Budget) -> list[_Subpath]:
    if not value.strip():
        return []
    lexical_commands = 0
    for _match in re.finditer(r"[MmLlHhVvCcSsQqTtAaZz]", value):
        lexical_commands += 1
        if lexical_commands > MAX_PATH_SEGMENTS:
            _fail("svg_complexity_limit", "SVG path command count exceeds the safety limit")
    scanner = _PathScanner(value)
    paths: list[_Subpath] = []
    current_points: list[Point] | None = None
    current = (0.0, 0.0)
    start = current
    previous_control: Point | None = None
    previous_draw = ""
    command: str | None = None
    first = True

    def finish() -> None:
        nonlocal current_points
        if current_points:
            paths.append(_Subpath(current_points))
        current_points = None

    def ensure() -> list[Point]:
        nonlocal current_points
        if current_points is None:
            current_points = [current]
        return current_points

    while not scanner.eof():
        budget.path_commands += 1
        if budget.path_commands > MAX_PATH_SEGMENTS:
            _fail("svg_complexity_limit", "SVG path command count exceeds the safety limit")
        explicit = scanner.command()
        if explicit is not None:
            command = explicit
        elif command is None or command in "Zz":
            _fail("invalid_svg", "path contains coordinates without a drawing command")
        if first and command not in "Mm":
            _fail("invalid_svg", "path must begin with moveto")
        first = False
        relative = command.islower()
        op = command.upper()
        origin = current

        if op == "Z":
            points = ensure()
            if points[-1] != start:
                points.append(start)
                _charge_geometry(budget, 1)
            paths.append(_Subpath(points, True))
            current_points = None
            current = start
            previous_control = None
            previous_draw = "Z"
            command = None
            continue

        def pair() -> Point:
            x, y = scanner.number(), scanner.number()
            return (x + origin[0], y + origin[1]) if relative else (x, y)

        added: list[Point]
        if op == "M":
            point = pair()
            finish()
            current_points = [point]
            current = start = point
            previous_control = None
            previous_draw = "M"
            command = "l" if relative else "L"
            continue
        if op == "L":
            end = pair()
            added = [end]
            previous_control = None
        elif op == "H":
            x = scanner.number() + (origin[0] if relative else 0)
            end = (x, origin[1])
            added = [end]
            previous_control = None
        elif op == "V":
            y = scanner.number() + (origin[1] if relative else 0)
            end = (origin[0], y)
            added = [end]
            previous_control = None
        elif op == "C":
            control1, control2, end = pair(), pair(), pair()
            added = _flatten_cubic(origin, control1, control2, end, tolerance)
            previous_control = control2
        elif op == "S":
            control2, end = pair(), pair()
            if previous_draw in {"C", "S"} and previous_control is not None:
                control1 = (2 * origin[0] - previous_control[0], 2 * origin[1] - previous_control[1])
            else:
                control1 = origin
            added = _flatten_cubic(origin, control1, control2, end, tolerance)
            previous_control = control2
        elif op == "Q":
            control1, end = pair(), pair()
            added = _flatten_quadratic(origin, control1, end, tolerance)
            previous_control = control1
        elif op == "T":
            end = pair()
            if previous_draw in {"Q", "T"} and previous_control is not None:
                control1 = (2 * origin[0] - previous_control[0], 2 * origin[1] - previous_control[1])
            else:
                control1 = origin
            added = _flatten_quadratic(origin, control1, end, tolerance)
            previous_control = control1
        elif op == "A":
            rx, ry, rotation = scanner.number(), scanner.number(), scanner.number()
            if rx < 0 or ry < 0:
                _fail("invalid_svg", "path arc radii cannot be negative")
            large, sweep = scanner.flag(), scanner.flag()
            end = pair()
            added = _flatten_arc(origin, (rx, ry), rotation, large, sweep, end, tolerance)
            previous_control = None
        else:  # pragma: no cover - scanner has already constrained commands
            _fail("invalid_svg", "path command is unsupported")
        ensure().extend(added)
        _charge_geometry(budget, len(added))
        current = end
        previous_draw = op
        if not scanner.has_number():
            # A following command is consumed by the next iteration. Any other
            # token is rejected there, rather than silently truncating the path.
            pass
    finish()
    return paths


class _Analyzer:
    def __init__(self, source: str, source_bytes: bytes, root: ET.Element):
        self.source = source
        self.source_bytes = source_bytes
        self.root = root
        self.ids: dict[str, ET.Element] = {}
        self.locations: dict[int, str] = {}
        self.issues: list[dict[str, Any]] = []
        self.required_losses: set[str] = set()
        self.budget = _Budget()
        self.strokes: list[dict[str, Any]] = []

    def analyze(self) -> SVGImportPlan:
        self._index_and_validate()
        self._validate_references()
        projected, characters = self._projected_cost(self.root, direct=True, stack=(), depth=0)
        if projected > MAX_EXPANDED_ELEMENTS:
            _fail(
                "svg_complexity_limit",
                "expanded SVG exceeds the element limit",
                used=projected,
                maximum=MAX_EXPANDED_ELEMENTS,
            )
        if characters > MAX_EXPANDED_ATTRIBUTE_CHARACTERS:
            _fail(
                "svg_complexity_limit",
                "expanded SVG attributes exceed the parsing limit",
                used=characters,
                maximum=MAX_EXPANDED_ATTRIBUTE_CHARACTERS,
            )
        self._render(self.root, _Style(), IDENTITY, 1.0, direct=True, reference_stack=(), depth=0)
        self._validate_native_bounds()
        drawing = {"strokes": self.strokes, "shapes": []}
        normalized = _canonical_bytes(drawing)
        if len(normalized) > MAX_NORMALIZED_BYTES:
            _fail(
                "normalized_drawing_too_large",
                "normalized drawing exceeds the byte limit",
                used=len(normalized),
                maximum=MAX_NORMALIZED_BYTES,
            )
        losses = [
            name
            for name in ("paint-approximation", "geometry-approximation", "drop-content")
            if name in self.required_losses
        ]
        if "drop-content" in losses or not self.strokes:
            classification = "unsupported"
        elif losses:
            classification = "lossy"
        else:
            classification = "safe"
        importable = bool(self.strokes)
        default_allowed = importable and classification == "safe"
        counts = {
            "inputBytes": {"used": len(self.source_bytes), "max": MAX_SVG_BYTES},
            "normalizedBytes": {"used": len(normalized), "max": MAX_NORMALIZED_BYTES},
            "strokes": {"used": self.budget.strokes, "max": MAX_OUTPUT_STROKES},
            "points": {"used": self.budget.points, "max": MAX_OUTPUT_POINTS},
            "elements": {"used": self.budget.source_elements, "max": MAX_SOURCE_ELEMENTS},
            "requests": {"used": self.budget.expanded_elements, "max": MAX_EXPANDED_ELEMENTS},
            "referenceExpansions": {
                "used": self.budget.reference_expansions,
                "max": MAX_REFERENCE_EXPANSIONS,
            },
            "pathCommands": {"used": self.budget.path_commands, "max": MAX_PATH_SEGMENTS},
            "geometryWork": {"used": self.budget.geometry_segments, "max": MAX_PATH_SEGMENTS},
            "scanWork": {"used": self.budget.scan_work, "max": MAX_SCAN_WORK},
            "dashWork": {"used": self.budget.dash_work, "max": MAX_DASH_WORK},
            "issues": {"used": self.budget.issue_count, "max": MAX_ISSUES},
        }
        analysis: dict[str, Any] = {
            "schemaVersion": 1,
            "classification": classification,
            "source": {
                "bytes": len(self.source_bytes),
                "sha256": hashlib.sha256(self.source_bytes).hexdigest(),
            },
            "counts": counts,
            "limits": {
                "inputBytes": MAX_SVG_BYTES,
                "normalizedBytes": MAX_NORMALIZED_BYTES,
                "strokes": MAX_OUTPUT_STROKES,
                "points": MAX_OUTPUT_POINTS,
                "elements": MAX_SOURCE_ELEMENTS,
                "requests": MAX_EXPANDED_ELEMENTS,
                "coordinateMagnitude": int(MAX_COORDINATE),
                "traversalDepth": MAX_TRAVERSAL_DEPTH,
                "referenceDepth": MAX_REFERENCE_DEPTH,
                "geometryWork": MAX_PATH_SEGMENTS,
                "scanWork": MAX_SCAN_WORK,
                "dashWork": MAX_DASH_WORK,
            },
            "requiredLosses": losses,
            "issues": self.issues,
            "issuesTruncated": self.budget.issue_count > len(self.issues),
            "canonicalNormalizedBytes": len(normalized),
            "importable": importable,
            "defaultWriteAllowed": default_allowed,
        }
        digest = "sha256:" + hashlib.sha256(
            _canonical_bytes({"analysis": analysis, "drawing": drawing})
        ).hexdigest()
        analysis["analysisDigest"] = digest
        return SVGImportPlan(
            _drawing_json=normalized,
            _analysis_json=_canonical_bytes(analysis),
            _analysis_digest=digest,
            _required_losses=tuple(losses),
            importable=importable,
            canonical_normalized_bytes=len(normalized),
            classification=classification,
            default_write_allowed=default_allowed,
        )

    def _index_and_validate(self) -> None:
        root_namespace = _namespace(self.root.tag)
        if _local_name(self.root.tag) != "svg" or root_namespace not in {None, SVG_NAMESPACE}:
            _fail("invalid_svg", "document root must be one SVG svg element")
        stack: list[tuple[ET.Element, int, str]] = [(self.root, 0, "/svg[1]")]
        while stack:
            element, depth, location = stack.pop()
            if depth > MAX_TRAVERSAL_DEPTH:
                _fail("svg_complexity_limit", "SVG nesting exceeds the traversal depth limit")
            self.budget.source_elements += 1
            if self.budget.source_elements > MAX_SOURCE_ELEMENTS:
                _fail("svg_complexity_limit", "SVG exceeds the source element limit")
            self.locations[id(element)] = location[:MAX_LOCATION_LENGTH]
            namespace = _namespace(element.tag)
            tag = _local_name(element.tag)
            if namespace not in {None, SVG_NAMESPACE}:
                # Foreign elements are inert unsupported content, except that
                # active names remain fatal regardless of namespace.
                if tag in _UNSAFE_ELEMENTS:
                    _fail("unsafe_svg", f"active SVG element {tag} is not allowed", location=location)
            if tag in _UNSAFE_ELEMENTS or tag.startswith("animate"):
                _fail("unsafe_svg", f"active SVG element {tag} is not allowed", location=location)
            for raw_name, raw_value in element.attrib.items():
                name = _local_name(raw_name).lower()
                if name.startswith("on"):
                    _fail("unsafe_svg", "SVG event-handler attributes are not allowed", location=location)
                lowered = raw_value.strip().lower()
                if name in {"href", "src"} and lowered.startswith(("javascript:", "data:", "file:", "blob:")):
                    _fail("unsafe_svg", "SVG active or embedded URLs are not allowed", location=location)
            identifier = element.get("id")
            if identifier is not None:
                identifier = identifier.strip()
                if not identifier or len(identifier) > 256:
                    _fail("svg_reference_error", "SVG id is empty or too long", location=location)
                if identifier in self.ids:
                    _fail("svg_reference_error", "SVG contains a duplicate id", id=identifier, location=location)
                self.ids[identifier] = element
            children = list(element)
            sibling_indices: list[int] = []
            counts: dict[str, int] = {}
            for child in children:
                child_name = _local_name(child.tag)
                counts[child_name] = counts.get(child_name, 0) + 1
                sibling_indices.append(counts[child_name])
            for child, sibling_index in reversed(list(zip(children, sibling_indices, strict=True))):
                child_name = _local_name(child.tag)
                child_location = f"{location}/{child_name}[{sibling_index}]"
                stack.append((child, depth + 1, child_location[:MAX_LOCATION_LENGTH]))

    def _href(self, element: ET.Element) -> str:
        modern = element.get("href")
        legacy = element.get(XLINK_HREF) or element.get("xlink:href")
        if modern and legacy and modern.strip() != legacy.strip():
            _fail("svg_reference_error", "use has conflicting href attributes", location=self._location(element))
        href = (modern or legacy or "").strip()
        if not href.startswith("#") or len(href) <= 1 or href.count("#") != 1:
            _fail("svg_reference_error", "use references must be local #id fragments", location=self._location(element))
        return href[1:]

    def _validate_references(self) -> None:
        graph: dict[str, list[str]] = {identifier: [] for identifier in self.ids}
        for identifier, element in self.ids.items():
            for child in element.iter():
                if _local_name(child.tag) == "use":
                    target = self._href(child)
                    if target not in self.ids:
                        _fail("svg_reference_error", "use references a missing id", id=target, location=self._location(child))
                    graph[identifier].append(target)
        # Count each use element once. The loop above visits a use again for
        # every ancestor that has an id, so it cannot supply the count.
        uses = 0
        for element in self.root.iter():
            if _local_name(element.tag) != "use":
                continue
            uses += 1
            target = self._href(element)
            if target not in self.ids:
                _fail("svg_reference_error", "use references a missing id", id=target, location=self._location(element))
        if uses > MAX_REFERENCE_EXPANSIONS:
            _fail("svg_complexity_limit", "SVG contains too many use references")
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(identifier: str, depth: int) -> None:
            if depth > MAX_REFERENCE_DEPTH:
                _fail("svg_complexity_limit", "SVG reference depth exceeds the limit")
            if identifier in visiting:
                _fail("svg_reference_cycle", "SVG use references contain a cycle", id=identifier)
            if identifier in visited:
                return
            visiting.add(identifier)
            for target in graph[identifier]:
                visit(target, depth + 1)
            visiting.remove(identifier)
            visited.add(identifier)

        for identifier in graph:
            visit(identifier, 0)

    def _projected_cost(
        self, element: ET.Element, *, direct: bool, stack: tuple[str, ...], depth: int
    ) -> tuple[int, int]:
        """Project rendered elements and the attribute characters they parse.

        Rendering parses every attribute of every rendered element again for
        each use expansion, so characters are what a reused subtree costs.
        """
        if depth > MAX_TRAVERSAL_DEPTH:
            return MAX_EXPANDED_ELEMENTS + 1, 0
        tag = _local_name(element.tag)
        if tag == "defs" or (direct and tag == "symbol"):
            return 0, 0
        characters = sum(len(value) for value in element.attrib.values())
        if tag == "use":
            identifier = self._href(element)
            if identifier in stack:
                _fail("svg_reference_cycle", "SVG use references contain a cycle", id=identifier)
            elements, referenced = self._projected_cost(
                self.ids[identifier], direct=False, stack=(*stack, identifier), depth=depth + 1
            )
            return 1 + elements, characters + referenced
        total = 1
        for child in element:
            elements, child_characters = self._projected_cost(child, direct=True, stack=stack, depth=depth + 1)
            total += elements
            characters += child_characters
            if total > MAX_EXPANDED_ELEMENTS or characters > MAX_EXPANDED_ATTRIBUTE_CHARACTERS:
                return total, characters
        return total, characters

    def _style(self, element: ET.Element, parent: _Style) -> tuple[_Style, set[str]]:
        style = parent.copy()
        declarations: dict[str, str] = {}
        important: set[str] = set()
        unsupported: set[str] = set()
        for key in _STYLE_PROPERTIES | _VISUAL_MODIFIERS:
            if key in element.attrib:
                declarations[key] = element.attrib[key].strip()
        inline = element.get("style")
        if inline:
            if len(inline) > 65_536:
                _fail("svg_complexity_limit", "inline SVG style exceeds the size limit")
            for item in inline.split(";"):
                if not item.strip():
                    continue
                if ":" not in item:
                    _fail("invalid_svg", "inline SVG style declaration is malformed", location=self._location(element))
                name, value = item.split(":", 1)
                name, value = name.strip().lower(), value.strip()
                is_important = value.lower().endswith("!important")
                if is_important:
                    value = value[: -len("!important")].rstrip()
                if name in _STYLE_PROPERTIES | _VISUAL_MODIFIERS:
                    if name not in important or is_important:
                        declarations[name] = value
                        if is_important:
                            important.add(name)
                elif name in _IGNORED_STYLE_PROPERTIES or name.startswith("-inkscape-"):
                    continue
                elif name.startswith("--"):
                    unsupported.add(name)
                else:
                    unsupported.add(name)
        unsupported.update(name for name in _VISUAL_MODIFIERS if declarations.get(name, "").lower() not in {"", "none", "normal"})

        def inherited(name: str, current: Any) -> str | Any:
            value = declarations.get(name)
            return current if value is None or value.strip().lower() == "inherit" else value.strip()

        color_value = inherited("color", style.color)
        if isinstance(color_value, str):
            parsed = _parse_color(color_value, style.color)
            if parsed is None:
                _fail("invalid_svg", "color cannot be none", location=self._location(element))
            style.color = parsed
        fill_value = inherited("fill", style.fill)
        if isinstance(fill_value, str):
            if fill_value.lower().startswith("url("):
                unsupported.add("fill")
            elif fill_value.lower() == "currentcolor":
                style.fill = CURRENT_COLOR
            else:
                style.fill = _parse_color(fill_value, style.color)
        stroke_value = inherited("stroke", style.stroke)
        if isinstance(stroke_value, str):
            if stroke_value.lower().startswith("url("):
                unsupported.add("stroke")
            elif stroke_value.lower() == "currentcolor":
                style.stroke = CURRENT_COLOR
            else:
                style.stroke = _parse_color(stroke_value, style.color)
        width_value = inherited("stroke-width", style.stroke_width)
        if isinstance(width_value, str):
            style.stroke_width = _number(width_value, what="stroke-width")
            if style.stroke_width < 0 or style.stroke_width > MAX_STROKE_WIDTH:
                _fail("invalid_svg", "stroke-width is outside the supported range")
        style.fill_opacity = _opacity(str(inherited("fill-opacity", style.fill_opacity)), what="fill-opacity", default=style.fill_opacity)
        style.stroke_opacity = _opacity(str(inherited("stroke-opacity", style.stroke_opacity)), what="stroke-opacity", default=style.stroke_opacity)
        style.opacity = _opacity(str(declarations.get("opacity", 1.0)), what="opacity", default=1.0)
        style.fill_rule = str(inherited("fill-rule", style.fill_rule)).lower()
        if style.fill_rule not in {"nonzero", "evenodd"}:
            _fail("invalid_svg", "fill-rule must be nonzero or evenodd")
        style.visibility = str(inherited("visibility", style.visibility)).lower()
        if style.visibility not in {"visible", "hidden", "collapse"}:
            _fail("invalid_svg", "visibility must be visible, hidden, or collapse")
        # SVG renders an element for every display value except none, so
        # values such as block or inline-block need no approximation.
        style.display = str(declarations.get("display", "inline")).lower()
        style.linecap = str(inherited("stroke-linecap", style.linecap)).lower()
        if style.linecap not in {"butt", "round", "square"}:
            _fail("invalid_svg", "stroke-linecap is invalid")
        style.linejoin = str(inherited("stroke-linejoin", style.linejoin)).lower()
        if style.linejoin not in {"miter", "miter-clip", "round", "bevel", "arcs"}:
            _fail("invalid_svg", "stroke-linejoin is invalid")
        style.miterlimit = _unit_number(str(inherited("stroke-miterlimit", style.miterlimit)), what="stroke-miterlimit", default=style.miterlimit)
        if style.miterlimit < 1:
            _fail("invalid_svg", "stroke-miterlimit must be at least 1")
        dash = inherited("stroke-dasharray", style.dasharray)
        if isinstance(dash, str):
            style.dasharray = _parse_dasharray(dash)
        offset = inherited("stroke-dashoffset", style.dashoffset)
        if isinstance(offset, str):
            style.dashoffset = _number(offset, what="stroke-dashoffset")
        vector_value = declarations.get("vector-effect")
        if vector_value is None:
            style.vector_effect = "none"
        elif vector_value.strip().lower() == "inherit":
            style.vector_effect = parent.vector_effect
        else:
            style.vector_effect = vector_value.strip().lower()
        if style.vector_effect not in {"none", "non-scaling-stroke"}:
            unsupported.add("vector-effect")
        default_overflow = "hidden" if _local_name(element.tag) in {"svg", "symbol"} else "visible"
        style.overflow = str(declarations.get("overflow", default_overflow)).lower()
        if style.overflow not in {"visible", "hidden", "clip", "scroll", "auto"}:
            unsupported.add("overflow")
        return style, unsupported

    def _render(
        self,
        element: ET.Element,
        parent_style: _Style,
        parent_matrix: Matrix,
        parent_opacity: float,
        *,
        direct: bool,
        reference_stack: tuple[str, ...],
        depth: int,
        clip_rect: Rect | None = None,
        viewport_override: tuple[float, float] | None = None,
        viewport_size: tuple[float, float] | None = None,
    ) -> None:
        if depth > MAX_TRAVERSAL_DEPTH:
            _fail("svg_complexity_limit", "expanded SVG nesting exceeds the traversal depth limit")
        self.budget.expanded_elements += 1
        if self.budget.expanded_elements > MAX_EXPANDED_ELEMENTS:
            _fail("svg_complexity_limit", "expanded SVG exceeds the element limit")
        tag = _local_name(element.tag)
        namespace = _namespace(element.tag)
        style, unsupported = self._style(element, parent_style)
        opacity = parent_opacity * style.opacity
        if style.display == "none" or opacity <= 0:
            return
        if namespace not in {None, SVG_NAMESPACE}:
            self._drop(element, f"foreign element {tag} cannot be rendered")
            return
        if unsupported:
            self._drop(element, f"unsupported visual properties: {', '.join(sorted(unsupported))}")
            return
        if tag == "defs" or (direct and tag == "symbol"):
            return
        if (
            tag in (_CONTAINERS | _GEOMETRY)
            and style.opacity != 1.0
            and (tag in _CONTAINERS or style.visibility == "visible")
        ):
            self._approximation(
                element,
                "element opacity is applied to individual editable strokes",
            )
        local_transform = _parse_transform(element.get("transform"))
        matrix = _matrix_multiply(parent_matrix, local_transform)

        if tag == "use":
            self.budget.reference_expansions += 1
            if self.budget.reference_expansions > MAX_REFERENCE_EXPANSIONS:
                _fail("svg_complexity_limit", "SVG exceeds the use expansion limit")
            identifier = self._href(element)
            if identifier in reference_stack:
                _fail("svg_reference_cycle", "SVG use references contain a cycle", id=identifier)
            x = _number(element.get("x"), what="use x", default=0.0)
            y = _number(element.get("y"), what="use y", default=0.0)
            use_matrix = _matrix_multiply(matrix, (1, 0, 0, 1, x, y))
            target = self.ids[identifier]
            target_clip = clip_rect
            target_tag = _local_name(target.tag)
            target_viewport_override: tuple[float, float] | None = None
            target_parent_viewport = viewport_size
            if target_tag == "symbol":
                target_style, _target_unsupported = self._style(target, style)
                viewbox = _parse_viewbox(target.get("viewBox"))
                parent_width = viewport_size[0] if viewport_size else 300.0
                parent_height = viewport_size[1] if viewport_size else 150.0
                automatic_width = _viewport_length(
                    target.get("width"),
                    what="symbol width",
                    automatic=parent_width,
                )
                automatic_height = _viewport_length(
                    target.get("height"),
                    what="symbol height",
                    automatic=parent_height,
                )
                width = _viewport_length(
                    element.get("width"),
                    what="use width",
                    automatic=automatic_width,
                )
                height = _viewport_length(
                    element.get("height"),
                    what="use height",
                    automatic=automatic_height,
                )
                if width <= 0 or height <= 0:
                    return
                if viewbox is not None and (viewbox[2] == 0 or viewbox[3] == 0):
                    return
                if target_style.overflow != "visible":
                    symbol_rect = _mapped_axis_aligned_rect(use_matrix, 0, 0, width, height)
                    if symbol_rect is None:
                        self._geometry_approximation(
                            element,
                            "transformed symbol viewport clipping cannot be represented exactly",
                        )
                    else:
                        target_clip = _intersect_rect(target_clip, symbol_rect)
                use_matrix = _matrix_multiply(
                    use_matrix,
                    _viewbox_matrix(viewbox, width, height, target.get("preserveAspectRatio")),
                )
                target_parent_viewport = (
                    (viewbox[2], viewbox[3]) if viewbox is not None else (width, height)
                )
            elif target_tag == "svg" and (
                element.get("width") is not None or element.get("height") is not None
            ):
                target_default_width = _viewport_length(
                    target.get("width"),
                    what="referenced svg width",
                    automatic=viewport_size[0] if viewport_size else 300.0,
                )
                target_default_height = _viewport_length(
                    target.get("height"),
                    what="referenced svg height",
                    automatic=viewport_size[1] if viewport_size else 150.0,
                )
                target_viewport_override = (
                    _viewport_length(
                        element.get("width"),
                        what="use width",
                        automatic=target_default_width,
                    ),
                    _viewport_length(
                        element.get("height"),
                        what="use height",
                        automatic=target_default_height,
                    ),
                )
                if target_viewport_override[0] <= 0 or target_viewport_override[1] <= 0:
                    return
            self._render(
                target,
                style,
                use_matrix,
                opacity,
                direct=False,
                reference_stack=(*reference_stack, identifier),
                depth=depth + 1,
                clip_rect=target_clip,
                viewport_override=target_viewport_override,
                viewport_size=target_parent_viewport,
            )
            return
        if tag in {"svg", "symbol"}:
            child_clip = clip_rect
            if tag == "svg":
                viewbox = _parse_viewbox(element.get("viewBox"))
                # The outer SVG viewport takes its intrinsic size from the
                # viewBox when dimensions are omitted (see _root_viewport_size).
                # Nested SVGs do not have an external CSS viewport here, so
                # auto sizing fills the parent viewport as in SVG 2.
                default_width = viewport_size[0] if viewport_size else 300.0
                default_height = viewport_size[1] if viewport_size else 150.0
                if viewport_override is None and element is self.root:
                    width, height = _root_viewport_size(element, viewbox)
                elif viewport_override is None:
                    width = _viewport_length(
                        element.get("width"),
                        what="svg width",
                        automatic=default_width,
                    )
                    height = _viewport_length(
                        element.get("height"),
                        what="svg height",
                        automatic=default_height,
                    )
                else:
                    width, height = viewport_override
                if width <= 0 or height <= 0:
                    _fail("invalid_svg", "SVG viewport dimensions must be positive")
                if viewbox is not None and (viewbox[2] == 0 or viewbox[3] == 0):
                    return
                x = 0.0 if element is self.root else _number(element.get("x"), what="svg x", default=0.0)
                y = 0.0 if element is self.root else _number(element.get("y"), what="svg y", default=0.0)
                if style.overflow != "visible":
                    viewport_rect = _mapped_axis_aligned_rect(matrix, x, y, width, height)
                    if viewport_rect is None:
                        self._geometry_approximation(
                            element,
                            "transformed SVG viewport clipping cannot be represented exactly",
                        )
                    else:
                        child_clip = _intersect_rect(child_clip, viewport_rect)
                    if style.overflow in {"scroll", "auto"}:
                        self._geometry_approximation(
                            element,
                            "scrollable SVG overflow is normalized to static viewport clipping",
                        )
                viewport = _matrix_multiply(
                    (1, 0, 0, 1, x, y),
                    _viewbox_matrix(viewbox, width, height, element.get("preserveAspectRatio")),
                )
                matrix = _matrix_multiply(matrix, viewport)
                child_viewport_size = (
                    (viewbox[2], viewbox[3]) if viewbox is not None else (width, height)
                )
            else:
                child_viewport_size = viewport_size
            for child in element:
                self._render(
                    child,
                    style,
                    matrix,
                    opacity,
                    direct=True,
                    reference_stack=reference_stack,
                    depth=depth + 1,
                    clip_rect=child_clip,
                    viewport_size=child_viewport_size,
                )
            return
        if tag in {"g", "a"}:
            for child in element:
                self._render(
                    child,
                    style,
                    matrix,
                    opacity,
                    direct=True,
                    reference_stack=reference_stack,
                    depth=depth + 1,
                    clip_rect=clip_rect,
                    viewport_size=viewport_size,
                )
            return
        if tag in _NON_RENDERING:
            return
        if tag not in _GEOMETRY:
            self._drop(element, f"visible element {tag} is unsupported")
            return
        if style.visibility != "visible":
            return
        _, maximum_scale = _matrix_scales(matrix)
        tolerance = FLATTEN_TOLERANCE / max(maximum_scale, 1e-9)
        paths = self._geometry(element, tag, tolerance)
        transformed = [
            _Subpath([_transform_point(matrix, point) for point in path.points], path.closed)
            for path in paths
            if path.points
        ]
        self._paint(element, transformed, style, matrix, opacity, clip_rect)

    def _geometry(self, element: ET.Element, tag: str, tolerance: float) -> list[_Subpath]:
        if tag == "path":
            return _parse_path(element.get("d") or "", tolerance, self.budget)
        if tag == "line":
            _charge_geometry(self.budget, 1)
            return [_Subpath([
                (_number(element.get("x1"), what="line x1", default=0), _number(element.get("y1"), what="line y1", default=0)),
                (_number(element.get("x2"), what="line x2", default=0), _number(element.get("y2"), what="line y2", default=0)),
            ])]
        if tag in {"polyline", "polygon"}:
            points = _parse_points(element.get("points") or "", f"{tag} points")
            if len(points) < 2:
                return []
            closed = tag == "polygon"
            if closed and points[-1] != points[0]:
                points.append(points[0])
            _charge_geometry(self.budget, len(points) - 1)
            return [_Subpath(points, closed)]
        if tag == "rect":
            x = _number(element.get("x"), what="rect x", default=0)
            y = _number(element.get("y"), what="rect y", default=0)
            width = _number(element.get("width"), what="rect width", default=0)
            height = _number(element.get("height"), what="rect height", default=0)
            if width < 0 or height < 0:
                _fail("invalid_svg", "rect dimensions cannot be negative", location=self._location(element))
            if width == 0 or height == 0:
                return []
            rx_value, ry_value = element.get("rx"), element.get("ry")
            rx = _number(rx_value, what="rect rx", default=0) if rx_value is not None else None
            ry = _number(ry_value, what="rect ry", default=0) if ry_value is not None else None
            if rx is None:
                rx = ry or 0
            if ry is None:
                ry = rx
            if rx < 0 or ry < 0:
                _fail("invalid_svg", "rect corner radii cannot be negative")
            rx, ry = min(rx, width / 2), min(ry, height / 2)
            if not rx or not ry:
                _charge_geometry(self.budget, 4)
                return [_Subpath([(x, y), (x + width, y), (x + width, y + height), (x, y + height), (x, y)], True)]
            points: list[Point] = [(x + rx, y), (x + width - rx, y)]
            corners = [
                ((x + width - rx, y + ry), -math.pi / 2, 0),
                ((x + width - rx, y + height - ry), 0, math.pi / 2),
                ((x + rx, y + height - ry), math.pi / 2, math.pi),
                ((x + rx, y + ry), math.pi, 3 * math.pi / 2),
            ]
            for index, (center, start_angle, end_angle) in enumerate(corners):
                count = _ellipse_steps(rx, ry, end_angle - start_angle, tolerance)
                for step in range(1, count + 1):
                    angle = start_angle + (end_angle - start_angle) * step / count
                    points.append((center[0] + rx * math.cos(angle), center[1] + ry * math.sin(angle)))
                if index == 0:
                    points.append((x + width, y + height - ry))
                elif index == 1:
                    points.append((x + rx, y + height))
                elif index == 2:
                    points.append((x, y + ry))
            points.append(points[0])
            _charge_geometry(self.budget, len(points) - 1)
            return [_Subpath(points, True)]
        cx = _number(element.get("cx"), what=f"{tag} cx", default=0)
        cy = _number(element.get("cy"), what=f"{tag} cy", default=0)
        if tag == "circle":
            rx = ry = _number(element.get("r"), what="circle r", default=0)
        else:
            rx = _number(element.get("rx"), what="ellipse rx", default=0)
            ry = _number(element.get("ry"), what="ellipse ry", default=0)
        if rx < 0 or ry < 0:
            _fail("invalid_svg", f"{tag} radii cannot be negative")
        if rx == 0 or ry == 0:
            return []
        count = _ellipse_steps(rx, ry, math.tau, tolerance)
        points = [(cx + rx * math.cos(math.tau * index / count), cy + ry * math.sin(math.tau * index / count)) for index in range(count)]
        points.append(points[0])
        _charge_geometry(self.budget, count)
        return [_Subpath(points, True)]

    def _paint(
        self,
        element: ET.Element,
        paths: list[_Subpath],
        style: _Style,
        matrix: Matrix,
        opacity: float,
        clip_rect: Rect | None = None,
    ) -> None:
        if not paths:
            return
        fill = style.color if style.fill == CURRENT_COLOR else style.fill
        stroke = style.color if style.stroke == CURRENT_COLOR else style.stroke
        if fill is not None and not isinstance(fill, str) and fill[3] > 0 and style.fill_opacity * opacity > 0:
            self._fill(
                element,
                paths,
                fill,
                style.fill_opacity * opacity,
                style.fill_rule,
                clip_rect,
            )
        if (
            stroke is None
            or isinstance(stroke, str)
            or stroke[3] <= 0
            or style.stroke_width <= 0
            or style.stroke_opacity * opacity <= 0
        ):
            return
        minimum_scale, maximum_scale = _matrix_scales(matrix)
        scale = 1.0 if style.vector_effect == "non-scaling-stroke" else maximum_scale
        width = style.stroke_width * scale
        if width <= 0 or width > MAX_STROKE_WIDTH:
            _fail("invalid_svg", "transformed stroke-width is outside the supported range")
        if style.vector_effect == "none" and maximum_scale > 0 and abs(maximum_scale - minimum_scale) > maximum_scale * 1e-6:
            self._geometry_approximation(
                element, "non-uniform stroke scaling is normalized to one monoline width"
            )
        if style.linecap != "round" or style.linejoin != "round":
            self._geometry_approximation(
                element, "stroke cap and join geometry is represented by editable monoline ink"
            )
        path_length_value = element.get("pathLength")
        if path_length_value is not None:
            author_length = _number(path_length_value, what="pathLength")
            if author_length <= 0:
                _fail("invalid_svg", "pathLength must be positive")
            measured_length = sum(
                math.hypot(end[0] - start[0], end[1] - start[1])
                for path in paths
                for start, end in zip(path.points, path.points[1:])
            )
            dash_scale = measured_length / author_length if measured_length else 1.0
        else:
            dash_scale = 1.0 if style.vector_effect == "non-scaling-stroke" else maximum_scale
        clipping_reported = False
        omission_reported = False
        for path in paths:
            subpath = path.points
            if len(subpath) == 1:
                if not path.closed:
                    # A subpath that is a single moveto is never stroked.
                    continue
                # "M x y Z" is a zero-length subpath, painted like "M x y h0".
                subpath = [subpath[0], subpath[0]]
            candidates = [subpath]
            if style.dasharray:
                candidates = _dash_path(
                    subpath,
                    tuple(value * dash_scale for value in style.dasharray),
                    style.dashoffset * dash_scale,
                    budget=self.budget,
                    max_pieces=MAX_OUTPUT_STROKES - self.budget.strokes,
                    max_points=MAX_OUTPUT_POINTS - self.budget.points,
                    dots=style.linecap != "butt",
                )
            for points in candidates:
                pieces = [points]
                if clip_rect is not None:
                    pieces, changed = _clip_polyline(points, clip_rect)
                    margin = width / 2.0
                    touches_clipped_edge = any(
                        point[0] < clip_rect[0] + margin
                        or point[0] > clip_rect[2] - margin
                        or point[1] < clip_rect[1] + margin
                        or point[1] > clip_rect[3] - margin
                        for point in points
                    )
                    if (changed or touches_clipped_edge) and not clipping_reported:
                        self._geometry_approximation(
                            element,
                            "viewport clipping is applied to editable stroke centerlines",
                        )
                        clipping_reported = True
                for piece in pieces:
                    if len(piece) < 2:
                        continue
                    painted = self._append_stroke(
                        piece,
                        stroke,
                        width,
                        style.stroke_opacity * opacity,
                        style,
                        fill=False,
                    )
                    if not painted and not omission_reported:
                        self._geometry_approximation(
                            element,
                            "zero-length subpaths with butt caps paint nothing and are omitted",
                        )
                        omission_reported = True

    def _fill(
        self,
        element: ET.Element,
        paths: list[_Subpath],
        color: Color,
        opacity: float,
        rule: str,
        clip_rect: Rect | None = None,
    ) -> None:
        segments: list[tuple[Point, Point]] = []
        for path in paths:
            if len(path.points) < 2:
                continue
            points = path.points
            for left, right in zip(points, points[1:]):
                if left != right:
                    segments.append((left, right))
            if points[-1] != points[0]:
                segments.append((points[-1], points[0]))
        if not segments:
            return
        min_y = min(min(left[1], right[1]) for left, right in segments)
        max_y = max(max(left[1], right[1]) for left, right in segments)
        if clip_rect is not None:
            min_y = max(min_y, clip_rect[1])
            max_y = min(max_y, clip_rect[3])
        if max_y - min_y <= 1e-9:
            return
        vertical_span = max_y - min_y
        brush_width = max(
            FILL_BRUSH_WIDTH,
            min(
                MAX_FILL_BRUSH_WIDTH,
                vertical_span / (TARGET_FILL_SCANLINES * 0.75),
            ),
        )
        scan_spacing = brush_width * 0.75
        rows = max(1, math.ceil(vertical_span / scan_spacing))
        step = vertical_span / rows
        row_ys = [min_y + (row + 0.5) * vertical_span / rows for row in range(rows)]
        # A subpath thinner than the row spacing can sit between two row centers
        # and vanish with no reported loss. Give each one a row of its own.
        for path in paths:
            if len(path.points) < 2:
                continue
            low = max(min(point[1] for point in path.points), min_y)
            high = min(max(point[1] for point in path.points), max_y)
            if high - low <= 1e-9:
                continue
            nearest = math.ceil((low - min_y) / step - 0.5)
            if not any(
                0 <= index < rows and low <= row_ys[index] < high
                for index in (nearest - 1, nearest, nearest + 1)
            ):
                row_ys.append((low + high) / 2)
        row_ys.sort()
        if len(row_ys) > MAX_OUTPUT_STROKES - self.budget.strokes:
            _fail("svg_complexity_limit", "solid fill scan conversion exceeds the stroke limit")
        scan_work = len(row_ys) * len(segments)
        if scan_work > MAX_SCAN_WORK - self.budget.scan_work:
            _fail(
                "svg_complexity_limit",
                "solid fill scan conversion exceeds the cumulative scan-work limit",
                used=self.budget.scan_work + scan_work,
                maximum=MAX_SCAN_WORK,
            )
        self.budget.scan_work += scan_work
        scanlines: list[tuple[Point, Point]] = []
        for y in row_ys:
            crossings: list[tuple[float, int]] = []
            for left, right in segments:
                y1, y2 = left[1], right[1]
                if y1 == y2 or y < min(y1, y2) or y >= max(y1, y2):
                    continue
                x = left[0] + (y - y1) * (right[0] - left[0]) / (y2 - y1)
                crossings.append((x, 1 if y2 > y1 else -1))
            crossings.sort(key=lambda item: item[0])
            if rule == "evenodd":
                intervals = [(crossings[index][0], crossings[index + 1][0]) for index in range(0, len(crossings) - 1, 2)]
            else:
                intervals = []
                winding = 0
                start: float | None = None
                index = 0
                while index < len(crossings):
                    x = crossings[index][0]
                    before = winding
                    while index < len(crossings) and abs(crossings[index][0] - x) <= 1e-9:
                        winding += crossings[index][1]
                        index += 1
                    if before == 0 and winding != 0:
                        start = x
                    elif before != 0 and winding == 0 and start is not None:
                        intervals.append((start, x))
                        start = None
            for x1, x2 in intervals:
                if clip_rect is not None:
                    x1 = max(x1, clip_rect[0])
                    x2 = min(x2, clip_rect[2])
                if x2 - x1 > 1e-9:
                    scanlines.append(((x1, y), (x2, y)))
                    if self.budget.strokes + len(scanlines) > MAX_OUTPUT_STROKES or self.budget.points + 2 * len(scanlines) > MAX_OUTPUT_POINTS:
                        _fail("svg_complexity_limit", "solid fill scan conversion exceeds drawing limits")
        if not scanlines:
            return
        self._approximation(element, "filled paint is scan-converted into solid overlapping monoline ink")
        fill_style = _Style(linecap="round", linejoin="round")
        for line in scanlines:
            self._append_stroke(
                list(line),
                color,
                brush_width,
                opacity,
                fill_style,
                fill=True,
            )

    def _append_stroke(
        self,
        points: list[Point],
        color: Color,
        width: float,
        opacity: float,
        style: _Style,
        *,
        fill: bool,
    ) -> bool:
        """Append one editable stroke; return False when SVG paints nothing.

        SVG strokes a zero-length subpath or dash as a dot with round or square
        caps and paints nothing with butt caps. Longer outlines are resampled
        into PencilKit control points by _control_points.
        """
        raw_points: list[Point] = []
        for point in points:
            if not raw_points or point != raw_points[-1]:
                raw_points.append(point)
        cleaned_points = [
            {"x": _clean_float(point[0]), "y": _clean_float(point[1])}
            for point in raw_points
        ]
        normalized_points: list[dict[str, Any]] = []
        for point in cleaned_points:
            if not normalized_points or point != normalized_points[-1]:
                normalized_points.append(point)
        if len(normalized_points) < 2 and style.linecap == "butt":
            return False
        if self.budget.strokes >= MAX_OUTPUT_STROKES:
            _fail("svg_complexity_limit", "SVG exceeds the output stroke limit")
        clean_width = _clean_float(width)
        clean_opacity = _clean_float(opacity)
        clean_alpha = _clean_float(color[3])
        if clean_width <= 0 or clean_width > MAX_STROKE_WIDTH:
            _fail("invalid_svg", "stroke width is not representable by the native drawing boundary")
        if opacity > 0 and clean_opacity <= 0:
            _fail("invalid_svg", "stroke opacity is below normalized drawing precision")
        if color[3] > 0 and clean_alpha <= 0:
            _fail("invalid_svg", "stroke color alpha is below normalized drawing precision")
        if len(normalized_points) < 2:
            anchor = normalized_points[0]
            normalized_points = [
                anchor,
                {"x": _clean_float(anchor["x"] + ZERO_LENGTH_DOT_OFFSET), "y": anchor["y"]},
            ]
        elif not fill:
            normalized_points = _control_points(
                normalized_points, MAX_OUTPUT_POINTS - self.budget.points
            )
        if len(normalized_points) > MAX_OUTPUT_POINTS - self.budget.points:
            _fail("svg_complexity_limit", "SVG exceeds the output point limit")
        stroke: dict[str, Any] = {
            "inkType": "com.apple.ink.monoline",
            "color": _color_dict(color),
            "width": clean_width,
            "opacity": clean_opacity,
            "points": normalized_points,
            "lineCap": style.linecap,
            "lineJoin": style.linejoin,
            "miterLimit": _clean_float(style.miterlimit),
        }
        if fill:
            stroke["sourcePaint"] = "fill"
        self.strokes.append(stroke)
        self.budget.strokes += 1
        self.budget.points += len(normalized_points)
        return True

    def _validate_native_bounds(self) -> None:
        if not self.strokes:
            return
        # Mirror notesctl-paperkit-create.swift validatedDrawingBounds: Paper's
        # base canvas participates in the union, each control point expands by
        # the full effective width, and the preview adds a 24-point margin.
        min_x = 0.0
        min_y = 0.0
        max_x = 800.0
        max_y = 600.0
        for stroke in self.strokes:
            radius = float(stroke["width"])
            for point in stroke["points"]:
                min_x = min(min_x, float(point["x"]) - radius)
                min_y = min(min_y, float(point["y"]) - radius)
                max_x = max(max_x, float(point["x"]) + radius)
                max_y = max(max_y, float(point["y"]) + radius)
        min_x -= 24.0
        min_y -= 24.0
        max_x += 24.0
        max_y += 24.0
        pixel_width = max(1, math.ceil((max_x - min_x) * PREVIEW_SCALE))
        pixel_height = max(1, math.ceil((max_y - min_y) * PREVIEW_SCALE))
        if pixel_width > MAX_PREVIEW_AXIS_PIXELS or pixel_height > MAX_PREVIEW_AXIS_PIXELS:
            _fail(
                "svg_complexity_limit",
                "normalized drawing exceeds the native preview axis limit",
                width=pixel_width,
                height=pixel_height,
                maximum=MAX_PREVIEW_AXIS_PIXELS,
            )
        if pixel_width * pixel_height > MAX_PREVIEW_TOTAL_PIXELS:
            _fail(
                "svg_complexity_limit",
                "normalized drawing exceeds the native preview pixel limit",
                pixels=pixel_width * pixel_height,
                maximum=MAX_PREVIEW_TOTAL_PIXELS,
            )

    def _approximation(self, element: ET.Element, message: str) -> None:
        self.required_losses.add("paint-approximation")
        self._issue("paint-approximation", "lossy", element, message)

    def _geometry_approximation(self, element: ET.Element, message: str) -> None:
        self.required_losses.add("geometry-approximation")
        self._issue("geometry-approximation", "lossy", element, message)

    def _drop(self, element: ET.Element, message: str) -> None:
        self.required_losses.add("drop-content")
        self._issue("drop-content", "unsupported", element, message)

    def _issue(self, code: str, classification: str, element: ET.Element, message: str) -> None:
        self.budget.issue_count += 1
        if len(self.issues) < MAX_ISSUES:
            self.issues.append(
                {
                    "code": code,
                    "classification": classification,
                    "location": self._location(element),
                    "message": message[:256],
                }
            )

    def _location(self, element: ET.Element) -> str:
        return self.locations.get(id(element), "/svg[1]")[:MAX_LOCATION_LENGTH]


def _ellipse_steps(rx: float, ry: float, angle: float, tolerance: float) -> int:
    radius = max(rx, ry)
    if tolerance >= radius:
        step = math.pi / 2
    else:
        step = 2 * math.acos(max(-1.0, min(1.0, 1 - tolerance / radius)))
    if step <= 0 or not math.isfinite(step):
        _fail("svg_complexity_limit", "ellipse cannot meet the flattening tolerance")
    count = max(2, math.ceil(abs(angle) / step))
    if count > MAX_PATH_SEGMENTS:
        _fail("svg_complexity_limit", "ellipse exceeds the flattening limit")
    return count


def _control_points(points: list[dict[str, Any]], available: int) -> list[dict[str, Any]]:
    """Resample one normalized polyline as PKStrokePath control points.

    PencilKit draws stroke points as a uniform cubic B-spline, which passes near
    rather than through sparse points: corners round off and long edges bow. As
    in the native shape fallback's densifyLine(step: 4), every segment is split
    into pieces no longer than MAX_CONTROL_POINT_SPACING. A vertex where the
    spline would still cut the corner by more than the flattening tolerance is
    repeated, which pins the curve to it. A two-point stroke has no corner and
    already draws its exact straight segment, so it stays unchanged.
    """

    if len(points) < 3:
        return points
    coordinates = [(float(point["x"]), float(point["y"])) for point in points]
    counts = [
        max(
            1,
            math.ceil(
                math.hypot(end[0] - start[0], end[1] - start[1]) / MAX_CONTROL_POINT_SPACING
                - 1e-9
            ),
        )
        for start, end in zip(coordinates, coordinates[1:])
    ]
    if 1 + sum(counts) > available:
        _fail("svg_complexity_limit", "SVG exceeds the output point limit")
    dense: list[tuple[Point, dict[str, Any]]] = [(coordinates[0], points[0])]
    for start, end, end_point, count in zip(coordinates, coordinates[1:], points[1:], counts):
        for index in range(1, count):
            x = start[0] + (end[0] - start[0]) * index / count
            y = start[1] + (end[1] - start[1]) * index / count
            dense.append(((x, y), {"x": _clean_float(x), "y": _clean_float(y)}))
        dense.append((end, end_point))
    result = [dense[0][1]]
    for (previous, _), (current, point), (following, _) in zip(dense, dense[1:], dense[2:]):
        result.append(point)
        # A uniform cubic B-spline passes a control point at one sixth of the
        # second difference away from it.
        bend = math.hypot(
            previous[0] - 2 * current[0] + following[0],
            previous[1] - 2 * current[1] + following[1],
        )
        if bend > 6.0 * FLATTEN_TOLERANCE:
            result.append(dict(point))
    result.append(dense[-1][1])
    return result


def _dash_path(
    points: list[Point],
    pattern: tuple[float, ...],
    offset: float,
    *,
    budget: _Budget,
    max_pieces: int,
    max_points: int,
    dots: bool = False,
) -> list[list[Point]]:
    """Split one subpath into its SVG dashes.

    With dots, which the caller sets for round and square caps, a zero-length
    dash that starts before the end of the subpath becomes a zero-length piece
    that paints a dot, unless the cap of an adjacent dash already covers it. A
    zero-length subpath paints one dot when the dash offset lands in a dash.
    """

    total = sum(pattern)
    if total <= 0 or len(points) < 2:
        return [points]
    path_length = sum(
        math.hypot(end[0] - start[0], end[1] - start[1])
        for start, end in zip(points, points[1:])
    )
    projected_cycles = path_length / total
    if not math.isfinite(projected_cycles):
        _fail("svg_complexity_limit", "stroke dash expansion exceeds the work limit")
    projected_work = math.ceil(projected_cycles) * len(pattern) + len(pattern) + len(points)
    if projected_work > MAX_DASH_WORK - budget.dash_work:
        _fail(
            "svg_complexity_limit",
            "stroke dash expansion exceeds the cumulative work limit",
            used=budget.dash_work + projected_work,
            maximum=MAX_DASH_WORK,
        )
    phase = offset % total
    pattern_index = 0

    def advance(index: int, carry: float = 0.0) -> tuple[int, float, bool]:
        crossed_dot = False
        for _ in range(len(pattern) + 1):
            length = pattern[index]
            if length > 0:
                if carry < length:
                    return index, length - carry, crossed_dot
                carry -= length
            elif index % 2 == 0 and carry <= 1e-12:
                crossed_dot = True
            index = (index + 1) % len(pattern)
        _fail("invalid_svg", "stroke dash pattern makes no positive progress")

    result: list[list[Point]] = []
    result_points = 0

    def emit(piece: list[Point]) -> None:
        nonlocal result_points
        if len(result) >= max_pieces or result_points + len(piece) > max_points:
            _fail("svg_complexity_limit", "stroke dash expansion exceeds drawing limits")
        result.append(piece)
        result_points += len(piece)

    pattern_index, remaining, crossed_dot = advance(pattern_index, phase)
    drawing = pattern_index % 2 == 0
    if dots and crossed_dot and not drawing:
        emit([points[0], points[0]])
    work = 0
    pending_dot: Point | None = None
    current: list[Point] | None = [points[0]] if drawing else None
    for start, end in zip(points, points[1:]):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = math.hypot(dx, dy)
        if length == 0:
            continue
        consumed = 0.0
        while consumed < length - 1e-12:
            work += 1
            if work > MAX_PATH_SEGMENTS:
                _fail("svg_complexity_limit", "stroke dash expansion exceeds the work limit")
            if pending_dot is not None:
                # Only a zero-length dash before the end of the subpath paints.
                emit([pending_dot, pending_dot])
                pending_dot = None
            step = min(remaining, length - consumed)
            if step <= 0:
                _fail("invalid_svg", "stroke dash expansion made no positive progress")
            consumed += step
            point = (start[0] + dx * consumed / length, start[1] + dy * consumed / length)
            if drawing:
                if current is None:
                    previous = (start[0] + dx * (consumed - step) / length, start[1] + dy * (consumed - step) / length)
                    current = [previous]
                current.append(point)
            remaining -= step
            if remaining <= 1e-12:
                ended_dash = drawing
                if drawing and current is not None and len(current) >= 2:
                    emit(current)
                    current = None
                pattern_index, remaining, crossed_dot = advance((pattern_index + 1) % len(pattern))
                drawing = pattern_index % 2 == 0
                if drawing:
                    current = [point]
                elif dots and crossed_dot and not ended_dash:
                    pending_dot = point
    if drawing and current is not None and len(current) >= 2:
        emit(current)
    elif dots and drawing and path_length <= 1e-12:
        emit([points[0], points[0]])
    budget.dash_work += work
    return result


def analyze_svg(svg_text: str) -> SVGImportPlan:
    """Analyze and normalize one UTF-8 SVG document.

    The function performs no I/O and never resolves external resources. Fatal
    syntax, safety, reference, and complexity failures raise
    :class:`SVGImportError`. Static visual losses are returned in the plan so a
    caller can require explicit acceptance of the exact analysis digest.
    """

    if not isinstance(svg_text, str):
        _fail("invalid_svg", "SVG input must be text")
    try:
        source_bytes = svg_text.encode("utf-8", "strict")
    except UnicodeEncodeError:
        _fail("invalid_svg", "SVG input is not valid UTF-8 text")
    if not source_bytes:
        _fail("invalid_svg", "SVG input is empty")
    if len(source_bytes) > MAX_SVG_BYTES:
        _fail(
            "svg_complexity_limit",
            "SVG exceeds the UTF-8 input byte limit",
            used=len(source_bytes),
            maximum=MAX_SVG_BYTES,
        )
    if b"\x00" in source_bytes:
        _fail("unsafe_svg", "SVG input contains a NUL byte")
    if _DECLARATION_RE.search(svg_text):
        _fail("unsafe_svg", "SVG DTD and entity declarations are not allowed")
    # One \s, not \s+: [^?]* also matches whitespace, and two overlapping
    # quantifiers backtrack quadratically on a long unterminated declaration.
    without_declaration = re.sub(r"^\s*<\?xml\s[^?]*\?>", "", svg_text, count=1, flags=re.IGNORECASE)
    if _PROCESSING_INSTRUCTION_RE.search(without_declaration):
        _fail("unsafe_svg", "SVG processing instructions are not allowed")
    # Bound the request before ElementTree allocates a node for every tag. This
    # lexical count intentionally over-counts harmless angle-bracket constructs.
    lexical_elements = 0
    for _match in _START_TAG_RE.finditer(source_bytes):
        lexical_elements += 1
        if lexical_elements > MAX_SOURCE_ELEMENTS:
            break
    if lexical_elements > MAX_SOURCE_ELEMENTS:
        _fail(
            "svg_complexity_limit",
            "SVG exceeds the source element limit",
            used=lexical_elements,
            maximum=MAX_SOURCE_ELEMENTS,
        )
    try:
        parser = ET.XMLParser()
        root = ET.fromstring(svg_text, parser=parser)
    except (ET.ParseError, ValueError) as exc:
        _fail("invalid_svg", "SVG is not well-formed XML", detail=str(exc)[:160])
    return _Analyzer(svg_text, source_bytes, root).analyze()


__all__ = [
    "MAX_COORDINATE",
    "MAX_EXPANDED_ELEMENTS",
    "MAX_NORMALIZED_BYTES",
    "MAX_OUTPUT_POINTS",
    "MAX_OUTPUT_STROKES",
    "MAX_SOURCE_ELEMENTS",
    "MAX_SVG_BYTES",
    "SVGImportError",
    "SVGImportPlan",
    "analyze_svg",
]

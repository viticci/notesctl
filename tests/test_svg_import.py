"""Focused contract tests for the pure-Python SVG import analyzer."""

from __future__ import annotations

import math
import time
from pathlib import Path

import pytest

import notesctl.svg_import as svg_import
from notesctl.svg_import import (
    MAX_NORMALIZED_BYTES,
    MAX_OUTPUT_POINTS,
    MAX_OUTPUT_STROKES,
    MAX_SOURCE_ELEMENTS,
    MAX_SVG_BYTES,
    SVGImportError,
    analyze_svg,
)


FIXTURES = Path(__file__).parent / "fixtures" / "svg"


@pytest.mark.parametrize(
    "name",
    [
        "accept_stroke_parrot.svg",
        "accept_nested_transforms.svg",
        "accept_inherited_current_color.svg",
        "accept_primitives_and_paths.svg",
        "accept_fill_only.svg",
        "accept_defs_use.svg",
        "accept_nonzero_viewbox_aspect_ratio.svg",
    ],
)
def test_acceptance_corpus_normalizes_to_editable_monoline_strokes(name):
    plan = analyze_svg((FIXTURES / name).read_text())

    assert plan.importable is True
    assert plan.drawing["strokes"]
    assert plan.drawing["shapes"] == []
    assert all(stroke["inkType"] == "com.apple.ink.monoline" for stroke in plan.drawing["strokes"])
    assert plan.analysis["source"]["bytes"] == len((FIXTURES / name).read_bytes())
    assert len(plan.analysis["source"]["sha256"]) == 64
    assert plan.analysis["analysisDigest"] == plan.analysis_digest
    assert plan.analysis_digest.startswith("sha256:")
    assert plan.analysis["counts"]["strokes"]["used"] <= MAX_OUTPUT_STROKES
    assert plan.analysis["counts"]["points"]["used"] <= MAX_OUTPUT_POINTS
    assert plan.analysis["counts"]["inputBytes"]["used"] == len((FIXTURES / name).read_bytes())
    assert plan.analysis["counts"]["normalizedBytes"] == {
        "used": plan.normalized_bytes,
        "max": MAX_NORMALIZED_BYTES,
    }
    assert plan.analysis["limits"]["normalizedBytes"] == MAX_NORMALIZED_BYTES
    for key, maximum in (
        ("geometryWork", svg_import.MAX_PATH_SEGMENTS),
        ("dashWork", svg_import.MAX_DASH_WORK),
        ("scanWork", svg_import.MAX_SCAN_WORK),
    ):
        assert plan.analysis["counts"][key]["max"] == maximum
        assert plan.analysis["counts"][key]["used"] <= maximum
        assert plan.analysis["limits"][key] == maximum
    assert plan.normalized_bytes == plan.canonical_normalized_bytes


def test_stroke_only_round_line_art_is_safe_and_writeable_by_default():
    plan = analyze_svg((FIXTURES / "accept_stroke_parrot.svg").read_text())

    assert plan.classification == "safe"
    assert plan.required_losses == []
    assert plan.default_write_allowed is True


def test_preflight_serialization_excludes_normalized_drawing_unless_explicit():
    plan = analyze_svg((FIXTURES / "accept_stroke_parrot.svg").read_text())

    assert "drawing" not in plan.as_dict()
    included = plan.as_dict(include_drawing=True)["drawing"]
    assert included == plan.drawing
    assert included is not plan.drawing
    assert set(plan.analysis["source"]) == {"bytes", "sha256"}


def test_fill_scan_conversion_is_explicit_solid_and_precedes_outline():
    plan = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="30" height="20">'
        '<rect x="2" y="2" width="20" height="12" fill="#12345680" '
        'fill-opacity=".5" stroke="red" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
        "</svg>"
    )

    assert plan.classification == "lossy"
    assert plan.required_losses == ["paint-approximation"]
    strokes = plan.drawing["strokes"]
    fill_strokes = [stroke for stroke in strokes if stroke.get("sourcePaint") == "fill"]
    assert fill_strokes
    assert strokes[: len(fill_strokes)] == fill_strokes
    assert all(stroke["width"] == 3 for stroke in fill_strokes)
    gaps = [
        right["points"][0]["y"] - left["points"][0]["y"]
        for left, right in zip(fill_strokes, fill_strokes[1:])
    ]
    assert gaps and max(gaps) <= 2.25
    assert fill_strokes[0]["color"] == {"red": 18, "green": 52, "blue": 86, "alpha": pytest.approx(128 / 255)}
    assert fill_strokes[0]["opacity"] == 0.5
    assert strokes[-1].get("sourcePaint") is None


def test_fill_scan_work_is_cumulative_and_rejected_before_the_next_scan_loop():
    # Each zero-width path stays below the per-fill work limit and produces no
    # strokes. Together they exceed the command-wide budget. The second fill
    # must fail before it performs another multi-million-iteration scan.
    path = "M0 0" + ("V38400V0" * 400)
    payload = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="38400">'
        f'<path d="{path}"/><path d="{path}"/>'
        "</svg>"
    )

    with pytest.raises(SVGImportError) as caught:
        analyze_svg(payload)

    assert caught.value.code == "svg_complexity_limit"
    assert caught.value.message == (
        "solid fill scan conversion exceeds the cumulative scan-work limit"
    )
    assert caught.value.details == {
        "used": 5_120_000,
        "maximum": svg_import.MAX_SCAN_WORK,
    }


def test_dash_expansion_work_is_cumulative_and_rejected_before_the_next_loop():
    # Butt caps keep the zero-length dashes invisible, so only dash work grows.
    payload = (
        '<svg xmlns="http://www.w3.org/2000/svg"><g fill="none" stroke="black" '
        'stroke-width="1" stroke-dasharray="0 .000021" stroke-linecap="butt" '
        'stroke-linejoin="round"><line x1="0" y1="0" x2="1" y2="0"/>'
        '<line x1="0" y1="0" x2="1" y2="0"/></g></svg>'
    )

    with pytest.raises(SVGImportError) as caught:
        analyze_svg(payload)

    assert caught.value.code == "svg_complexity_limit"
    assert caught.value.message == "stroke dash expansion exceeds the cumulative work limit"
    assert caught.value.details == {
        "used": 142_864,
        "maximum": svg_import.MAX_DASH_WORK,
    }


def test_referenced_primitive_geometry_is_charged_before_transform_and_clipping():
    points = "0 0 " * 1_001
    uses = '<use href="#p" x="1000"/>' * 101
    payload = (
        '<svg xmlns="http://www.w3.org/2000/svg"><defs><polyline id="p" '
        f'points="{points}" fill="none" stroke="black" stroke-linecap="round" '
        f'stroke-linejoin="round"/></defs>{uses}</svg>'
    )

    with pytest.raises(SVGImportError) as caught:
        analyze_svg(payload)

    assert caught.value.code == "svg_complexity_limit"
    assert caught.value.message == "SVG geometry exceeds the cumulative segment-work limit"
    assert caught.value.details == {
        "used": 101_000,
        "maximum": svg_import.MAX_PATH_SEGMENTS,
    }


def test_geometry_and_paint_approximations_are_distinct_and_deterministically_ordered():
    plan = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg"><g transform="scale(2 1)">'
        '<rect width="20" height="10" fill="blue" stroke="red" stroke-width="2"/>'
        "</g></svg>"
    )

    assert plan.required_losses == ["paint-approximation", "geometry-approximation"]
    assert {issue["code"] for issue in plan.analysis["issues"]} == {
        "paint-approximation",
        "geometry-approximation",
    }


@pytest.mark.parametrize(
    "name",
    [
        "reject_unsupported_text.svg",
        "reject_unsupported_image.svg",
        "reject_unsupported_gradient.svg",
        "reject_unsupported_clip.svg",
        "reject_unsupported_mask.svg",
    ],
)
def test_visible_unsupported_content_requires_drop_content(name):
    plan = analyze_svg((FIXTURES / name).read_text())

    assert plan.classification == "unsupported"
    assert "drop-content" in plan.required_losses
    assert plan.default_write_allowed is False
    assert any(issue["code"] == "drop-content" for issue in plan.analysis["issues"])
    assert all(len(issue["location"]) <= 240 for issue in plan.analysis["issues"])
    if plan.drawing["strokes"]:
        assert plan.importable is True
    else:
        assert plan.importable is False


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("reject_invalid_malformed.svg", "invalid_svg"),
        ("reject_invalid_cyclic_use.svg", "svg_reference_cycle"),
        ("reject_invalid_expansion_bomb.svg", "svg_complexity_limit"),
    ],
)
def test_invalid_corpus_raises_typed_errors(name, code):
    with pytest.raises(SVGImportError) as caught:
        analyze_svg((FIXTURES / name).read_text())

    assert caught.value.code == code
    assert caught.value.as_dict()["code"] == code


@pytest.mark.parametrize(
    "payload",
    [
        '<!DOCTYPE svg [<!ENTITY x "boom">]><svg>&x;</svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>',
        '<svg xmlns="http://www.w3.org/2000/svg"><path onclick="go()" d="M0 0L1 1"/></svg>',
        '<?xml version="1.0"?><?xml-stylesheet href="x"?><svg xmlns="http://www.w3.org/2000/svg"/>',
    ],
)
def test_active_xml_and_svg_are_fatal(payload):
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(payload)

    assert caught.value.code == "unsafe_svg"


def test_default_fill_is_black_per_svg_and_current_color_inherits():
    default = analyze_svg('<svg xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8"/></svg>')
    inherited = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" color="rgb(10 20 30 / 40%)">'
        '<g fill="currentColor"><rect width="8" height="8"/></g></svg>'
    )

    assert default.drawing["strokes"][0]["color"] == {"red": 0, "green": 0, "blue": 0, "alpha": 1}
    assert inherited.drawing["strokes"][0]["color"] == {"red": 10, "green": 20, "blue": 30, "alpha": 0.4}


def test_root_and_nested_svg_viewports_map_viewboxes_deterministically():
    root = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<line x1="0" y1="0" x2="100" y2="100" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    nested = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100" viewBox="0 0 200 100">'
        '<svg x="20" y="10" width="100" height="50" viewBox="10 20 20 10" preserveAspectRatio="none">'
        '<line x1="10" y1="20" x2="30" y2="30" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg></svg>'
    )

    # Without width and height, the root viewport takes its size from the viewBox.
    assert root.drawing["strokes"][0]["points"] == [{"x": 0, "y": 0}, {"x": 100, "y": 100}]
    assert nested.drawing["strokes"][0]["points"] == [{"x": 20, "y": 10}, {"x": 120, "y": 60}]


def test_dasharray_is_expanded_into_separate_editable_strokes():
    plan = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg"><line x2="30" stroke="black" '
        'stroke-dasharray="5 5" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )

    assert len(plan.drawing["strokes"]) == 3
    assert [stroke["points"] for stroke in plan.drawing["strokes"]] == [
        [{"x": 0, "y": 0}, {"x": 5, "y": 0}],
        [{"x": 10, "y": 0}, {"x": 15, "y": 0}],
        [{"x": 20, "y": 0}, {"x": 25, "y": 0}],
    ]


def test_use_requires_unique_existing_local_targets():
    missing = '<svg xmlns="http://www.w3.org/2000/svg"><use href="#nope"/></svg>'
    external = '<svg xmlns="http://www.w3.org/2000/svg"><use href="https://example.com/a.svg#x"/></svg>'
    duplicate = '<svg xmlns="http://www.w3.org/2000/svg"><path id="x"/><g id="x"/></svg>'

    for payload in (missing, external, duplicate):
        with pytest.raises(SVGImportError) as caught:
            analyze_svg(payload)
        assert caught.value.code == "svg_reference_error"


@pytest.mark.parametrize(
    "path",
    [
        "M0 0 L10 10 garbage",
        "M0 0 L10",
        "M0 0 A4 5 0 2 0 10 10",
        "M0 0 X4 4",
    ],
)
def test_path_parser_rejects_incomplete_or_unconsumed_tokens(path):
    payload = f'<svg xmlns="http://www.w3.org/2000/svg"><path fill="none" stroke="black" d="{path}"/></svg>'
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(payload)
    assert caught.value.code == "invalid_svg"


def test_transform_list_rejects_leading_and_repeated_commas_but_keeps_browser_accepted_forms():
    def payload(transform: str) -> str:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible">'
            f'<line transform="{transform}" x1="1" y1="2" x2="3" y2="2" '
            'fill="none" stroke="black" stroke-linecap="round" '
            'stroke-linejoin="round"/></svg>'
        )

    for transform in (",translate(10)", "translate(10),,scale(2)", "translate(10), ,scale(2)"):
        with pytest.raises(SVGImportError) as caught:
            analyze_svg(payload(transform))
        assert caught.value.code == "invalid_svg"

    trailing = analyze_svg(payload("translate(10),"))
    adjacent = analyze_svg(payload("translate(10)scale(2)"))
    assert trailing.drawing["strokes"][0]["points"] == [{"x": 11, "y": 2}, {"x": 13, "y": 2}]
    assert adjacent.drawing["strokes"][0]["points"] == [{"x": 12, "y": 4}, {"x": 16, "y": 4}]


def test_digest_is_deterministic_and_explicit_loss_acceptance_is_bound_to_it():
    payload = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
    first = analyze_svg(payload)
    second = analyze_svg(payload)

    assert first.analysis_digest == second.analysis_digest
    with pytest.raises(SVGImportError, match="exact analysis digest"):
        first.drawing_for_write(analysis_digest=first.analysis_digest, accepted_losses=[])
    with pytest.raises(SVGImportError, match="exact analysis digest"):
        first.drawing_for_write(analysis_digest="sha256:" + "0" * 64, accepted_losses=["paint-approximation"])
    authorized = first.drawing_for_write(
        analysis_digest=first.analysis_digest,
        accepted_losses=["paint-approximation"],
    )
    assert authorized == first.drawing
    assert authorized is not first.drawing


def test_write_acceptance_rejects_unreported_losses_and_deduplicates_exact_losses():
    safe = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg"><line x1="1" y1="1" '
        'x2="2" y2="2" fill="none" stroke="black" stroke-linecap="round" '
        'stroke-linejoin="round"/></svg>'
    )
    with pytest.raises(SVGImportError, match="exact acceptance set") as caught:
        safe.drawing_for_write(
            analysis_digest=safe.analysis_digest,
            accepted_losses=["drop-content"],
        )
    assert caught.value.code == "unsupported_svg"
    assert caught.value.details == {
        "analysisDigest": safe.analysis_digest,
        "missingLosses": [],
        "unexpectedLosses": ["drop-content"],
        "digestMatched": True,
    }

    lossy = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
    )
    authorized = lossy.drawing_for_write(
        analysis_digest=lossy.analysis_digest,
        accepted_losses=["paint-approximation", "paint-approximation"],
    )
    assert authorized == lossy.drawing


def test_utf8_input_byte_limit_is_exact():
    prefix = '<svg xmlns="http://www.w3.org/2000/svg"><!--'
    suffix = "--></svg>"
    exact = prefix + "x" * (MAX_SVG_BYTES - len(prefix.encode()) - len(suffix.encode())) + suffix

    plan = analyze_svg(exact)
    assert plan.analysis["source"]["bytes"] == MAX_SVG_BYTES
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(exact + " ")
    assert caught.value.code == "svg_complexity_limit"


def test_source_element_limit_is_checked_before_xml_tree_use():
    payload = '<svg xmlns="http://www.w3.org/2000/svg">' + "<g/>" * MAX_SOURCE_ELEMENTS + "</svg>"
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(payload)
    assert caught.value.code == "svg_complexity_limit"


def test_no_drawable_output_is_never_importable():
    plan = analyze_svg('<svg xmlns="http://www.w3.org/2000/svg"><defs><path id="x" d="M0 0L1 1"/></defs></svg>')

    assert plan.classification == "unsupported"
    assert plan.importable is False
    assert plan.default_write_allowed is False
    with pytest.raises(SVGImportError) as caught:
        plan.drawing_for_write(analysis_digest=plan.analysis_digest)
    assert caught.value.code == "unsupported_svg"


def test_fully_clipped_output_is_unsupported_even_when_clipping_reports_loss():
    plan = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        '<line x1="20" y1="2" x2="30" y2="2" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )

    assert plan.drawing["strokes"] == []
    assert plan.classification == "unsupported"
    assert plan.importable is False
    assert plan.default_write_allowed is False
    assert plan.required_losses == ["geometry-approximation"]
    assert plan.analysis["issues"][0]["classification"] == "lossy"


def test_plan_drawing_and_receipts_are_deep_isolated_and_integrity_checked():
    plan = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
        '<path fill="none" stroke="black" stroke-linecap="round" '
        'stroke-linejoin="round" d="M2 2L18 18"/></svg>'
    )
    external = plan.drawing
    external["strokes"].clear()
    included = plan.as_dict(include_drawing=True)
    included["drawing"]["strokes"].clear()

    assert len(plan.drawing["strokes"]) == 1
    assert plan.as_dict(include_drawing=True)["drawing"] is not plan.drawing
    original = plan._drawing_json
    object.__setattr__(plan, "_drawing_json", b'{"shapes":[],"strokes":[]}')
    with pytest.raises(SVGImportError, match="integrity") as caught:
        plan.drawing_for_write(analysis_digest=plan.analysis_digest)
    assert caught.value.code == "invalid_svg"
    object.__setattr__(plan, "_drawing_json", b"{")
    with pytest.raises(SVGImportError, match="integrity") as caught:
        plan.drawing_for_write(analysis_digest=plan.analysis_digest)
    assert caught.value.code == "invalid_svg"
    object.__setattr__(plan, "_drawing_json", original)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("_required_losses", ()),
        ("importable", False),
        ("canonical_normalized_bytes", 0),
        ("classification", "safe"),
        ("default_write_allowed", True),
    ],
)
def test_write_authorization_rejects_tampered_cached_policy(field, replacement):
    plan = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
    )
    object.__setattr__(plan, field, replacement)

    with pytest.raises(SVGImportError, match="integrity") as caught:
        plan.drawing_for_write(
            analysis_digest=plan.analysis_digest,
            accepted_losses=["paint-approximation"],
        )
    assert caught.value.code == "invalid_svg"


def test_current_color_resolves_at_leaf_and_use_instance_time():
    child = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" overflow="visible">'
        '<g fill="none" stroke="currentColor" color="red">'
        '<path color="blue" stroke-linecap="round" stroke-linejoin="round" d="M2 2L12 2"/>'
        '</g><g fill="currentColor" color="red">'
        '<rect color="blue" x="2" y="8" width="8" height="8"/></g></svg>'
    )
    used = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" overflow="visible">'
        '<defs><path id="inherited" fill="none" stroke="currentColor" '
        'stroke-linecap="round" stroke-linejoin="round" d="M2 2L12 2"/>'
        '<path id="owned" fill="none" color="red" stroke="currentColor" '
        'stroke-linecap="round" stroke-linejoin="round" d="M2 8L12 8"/></defs>'
        '<use href="#inherited" color="blue"/><use href="#owned" color="blue"/></svg>'
    )

    assert child.drawing["strokes"][0]["color"]["blue"] == 255
    assert next(
        stroke for stroke in child.drawing["strokes"] if stroke.get("sourcePaint")
    )["color"]["blue"] == 255
    assert [stroke["color"] for stroke in used.drawing["strokes"]] == [
        {"red": 0, "green": 0, "blue": 255, "alpha": 1},
        {"red": 255, "green": 0, "blue": 0, "alpha": 1},
    ]


def test_opacity_on_groups_and_multisubpath_leaves_requires_paint_loss():
    group = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible"><g opacity=".5" '
        'fill="none" stroke="red" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M2 2L12 12"/><path d="M2 12L12 2"/></g></svg>'
    )
    leaf = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" overflow="visible">'
        '<path opacity=".5" fill="none" stroke="red" stroke-linecap="round" '
        'stroke-linejoin="round" d="M1 1L19 19 M1 19L19 1"/></svg>'
    )

    for plan in (group, leaf):
        assert "paint-approximation" in plan.required_losses
        assert len(plan.drawing["strokes"]) == 2
        assert all(stroke["opacity"] == 0.5 for stroke in plan.drawing["strokes"])


def test_slice_nested_and_symbol_viewports_clip_centerlines_explicitly():
    sliced = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" '
        'viewBox="0 0 200 100" preserveAspectRatio="xMidYMid slice">'
        '<line x1="0" y1="0" x2="200" y2="100" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    nested = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
        '<svg x="20" y="20" width="20" height="20" viewBox="0 0 10 10">'
        '<line x1="-10" y1="5" x2="20" y2="5" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg></svg>'
    )
    symbol = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><defs>'
        '<symbol id="s" viewBox="0 0 10 10"><path d="M-10 5L20 5" fill="none" '
        'stroke="blue" stroke-linecap="round" stroke-linejoin="round"/></symbol></defs>'
        '<use href="#s" width="10" height="10"/></svg>'
    )

    assert sliced.drawing["strokes"][0]["points"] == [{"x": 0, "y": 25}, {"x": 100, "y": 75}]
    assert nested.drawing["strokes"][0]["points"] == [{"x": 20, "y": 30}, {"x": 40, "y": 30}]
    assert symbol.drawing["strokes"][0]["points"] == [{"x": 0, "y": 5}, {"x": 10, "y": 5}]
    assert all("geometry-approximation" in plan.required_losses for plan in (sliced, nested, symbol))


def test_transformed_viewport_and_nested_defs_never_silently_paint():
    rotated = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
        '<svg transform="rotate(20)" width="20" height="20" viewBox="0 0 20 20">'
        '<line x1="2" y1="2" x2="18" y2="18" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg></svg>'
    )
    nested_defs = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><defs>'
        '<g id="outer" fill="none" stroke-linecap="round" stroke-linejoin="round">'
        '<defs><path id="hidden" stroke="red" d="M2 2L10 2"/></defs>'
        '<path stroke="blue" d="M2 3L10 3"/></g></defs><use href="#outer"/></svg>'
    )

    assert "geometry-approximation" in rotated.required_losses
    assert any("viewport clipping cannot" in issue["message"] for issue in rotated.analysis["issues"])
    assert [stroke["color"]["blue"] for stroke in nested_defs.drawing["strokes"]] == [255]


def test_nested_and_use_viewport_auto_sizing_matches_svg2_defaults():
    nested = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100" viewBox="0 0 100 50">'
        '<svg viewBox="0 0 10 10" preserveAspectRatio="none" overflow="visible">'
        '<line x1="0" y1="0" x2="10" y2="10" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg></svg>'
    )
    referenced_svg = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" overflow="visible">'
        '<defs><svg id="v" width="20" height="10" viewBox="0 0 10 10" overflow="visible">'
        '<line x1="0" y1="0" x2="10" y2="10" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg></defs>'
        '<use href="#v" x="10" y="10" width="40"/></svg>'
    )
    symbol = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100" overflow="visible">'
        '<defs><symbol id="s" width="20" height="10" viewBox="0 0 10 10" overflow="visible">'
        '<line x1="0" y1="0" x2="10" y2="10" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></symbol></defs><use href="#s"/></svg>'
    )

    assert nested.drawing["strokes"][0]["points"] == [{"x": 0, "y": 0}, {"x": 200, "y": 100}]
    assert referenced_svg.drawing["strokes"][0]["points"][-1] == {"x": 35, "y": 20}
    assert symbol.drawing["strokes"][0]["points"][-1] == {"x": 15, "y": 10}


def test_path_length_dash_work_arc_underflow_and_comma_grammar_are_bounded():
    calibrated = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible">'
        '<line x1="20" y1="20" x2="120" y2="20" pathLength="10" stroke="black" '
        'stroke-dasharray="2 2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    tiny_arc = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible">'
        '<path fill="none" stroke="black" stroke-linecap="round" stroke-linejoin="round" '
        'd="M2 2A1e-300 1e-300 0 0 0 12 2"/></svg>'
    )

    assert calibrated.drawing["strokes"][0]["points"] == [{"x": 20, "y": 20}, {"x": 40, "y": 20}]
    assert tiny_arc.drawing["strokes"][0]["points"] == [{"x": 2, "y": 2}, {"x": 12, "y": 2}]
    for dash in (".000001 .000001", "1e-308 1e-308", "1e-320 1e-320"):
        payload = (
            '<svg xmlns="http://www.w3.org/2000/svg"><line x2="100" stroke="black" '
            f'stroke-dasharray="{dash}"/></svg>'
        )
        with pytest.raises(SVGImportError) as caught:
            analyze_svg(payload)
        assert caught.value.code == "svg_complexity_limit"
    for path in ("M,0 0L1 1", "M0,,0L1 1", "M0 0,L1 1", "M0 0L1 1,"):
        with pytest.raises(SVGImportError) as caught:
            analyze_svg(
                '<svg xmlns="http://www.w3.org/2000/svg"><path fill="none" '
                f'stroke="black" d="{path}"/></svg>'
            )
        assert caught.value.code == "invalid_svg"


def test_path_command_cap_counts_moveto_only_input_before_geometry_allocation():
    path = "M0 0" * 100_001
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(
            '<svg xmlns="http://www.w3.org/2000/svg"><path fill="none" stroke="black" '
            f'd="{path}"/></svg>'
        )
    assert caught.value.code == "svg_complexity_limit"


def test_adaptive_fill_is_solid_and_keeps_large_multi_fill_art_bounded():
    payload = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="1200">'
        + "".join(
            f'<rect width="1200" height="1200" fill="rgb({index * 10} 20 30)"/>'
            for index in range(12)
        )
        + "</svg>"
    )
    plan = analyze_svg(payload)
    fills = plan.drawing["strokes"]

    assert len(fills) < MAX_OUTPUT_STROKES
    assert all(stroke.get("sourcePaint") == "fill" for stroke in fills)
    by_color: dict[int, list[dict]] = {}
    for stroke in fills:
        by_color.setdefault(stroke["color"]["red"], []).append(stroke)
    for group in by_color.values():
        width = group[0]["width"]
        gaps = [
            right["points"][0]["y"] - left["points"][0]["y"]
            for left, right in zip(group, group[1:])
        ]
        assert not gaps or max(gaps) <= width * 0.75 + 1e-9


def test_noninherited_vector_effect_important_style_and_zero_viewbox():
    vector = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible"><g '
        'transform="scale(2)" vector-effect="non-scaling-stroke" fill="none" '
        'stroke="black" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<line x1="2" y1="2" x2="12" y2="2"/><line x1="2" y1="8" x2="12" y2="8" '
        'vector-effect="inherit"/></g></svg>'
    )
    important = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible"><line x1="2" y1="2" '
        'x2="12" y2="2" fill="none" style="stroke:red!important;stroke:blue" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    empty = analyze_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 0 10">'
        '<rect width="10" height="10"/></svg>'
    )

    assert [stroke["width"] for stroke in vector.drawing["strokes"]] == [4, 2]
    assert important.drawing["strokes"][0]["color"]["red"] == 255
    assert empty.importable is False


def test_flattening_and_native_preview_limits_match_the_writer_boundary():
    assert svg_import._ellipse_steps(100_000, 100_000, 6.283185307179586, 0.25) > 360
    assert svg_import.MAX_PREVIEW_TOTAL_PIXELS == 16 * 1024 * 1024
    far = (
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible"><line x1="-5000" '
        'y1="0" x2="-4990" y2="0" fill="none" stroke="black" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    too_wide = (
        '<svg xmlns="http://www.w3.org/2000/svg" overflow="visible"><line x1="2" y1="2" '
        'x2="12" y2="2" fill="none" stroke="black" stroke-width="8193"/></svg>'
    )
    for payload in (far, too_wide):
        with pytest.raises(SVGImportError) as caught:
            analyze_svg(payload)
        assert caught.value.code in {"invalid_svg", "svg_complexity_limit"}


def _decoder_rgba_css(red: int, green: int, blue: int, alpha: float) -> str:
    """Exact string notesctl-paperkit-decode.swift's rgbaCSS emits for a color
    whose normalized components are red/255, green/255, blue/255, alpha."""
    return f"rgba({red},{green},{blue},{alpha:.4f})"


@pytest.mark.parametrize(
    "rgba",
    [(239, 87, 0, 1.0), (255, 0, 0, 1.0), (255, 255, 0, 1.0)],
    ids=["notes-orange", "red", "yellow"],
)
def test_decoder_svg_colors_round_trip_through_the_color_parser(rgba):
    text = _decoder_rgba_css(*rgba)

    assert svg_import._parse_color(text, (0, 0, 0, 1.0)) == rgba


def test_decoder_svg_stroke_reimports_with_its_original_color_and_no_extra_opacity():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" viewBox="0 0 40 40">'
        '<path d="M 4.000 4.000 L 30.000 30.000" fill="none" '
        f'stroke="{_decoder_rgba_css(239, 87, 0, 1.0)}" stroke-width="3.0" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )

    stroke = analyze_svg(svg).drawing["strokes"][0]

    assert stroke["color"] == {"red": 239, "green": 87, "blue": 0, "alpha": 1.0}
    assert stroke["opacity"] == 1.0


def _svg(body: str, root: str = 'width="100" height="100"') -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" {root}>{body}</svg>'


def _stroke_points(plan) -> list[list[tuple[float, float]]]:
    return [
        [(point["x"], point["y"]) for point in stroke["points"]]
        for stroke in plan.drawing["strokes"]
    ]


@pytest.mark.parametrize(
    "geometry",
    [
        '<path d="M50 50 h0"/>',
        '<path d="M50 50 l0 0"/>',
        '<path d="M50 50 c0,0 0,0 0,0"/>',
        '<path d="M50 50 z"/>',
        '<line x1="50" y1="50" x2="50" y2="50"/>',
        '<path d="M 50 50 L 50 50"/>',
    ],
    ids=["h0", "l0", "c0", "closed-moveto", "line", "drawing-svg-tap"],
)
@pytest.mark.parametrize("cap", ["round", "square"])
def test_zero_length_subpaths_with_round_or_square_caps_paint_dots(geometry, cap):
    plan = analyze_svg(
        _svg(
            f'<g fill="none" stroke="black" stroke-width="6" stroke-linecap="{cap}" '
            f'stroke-linejoin="round">{geometry}</g>'
        )
    )

    assert plan.importable is True
    assert _stroke_points(plan) == [[(50, 50), (50 + svg_import.ZERO_LENGTH_DOT_OFFSET, 50)]]
    assert plan.drawing["strokes"][0]["width"] == 6


def test_zero_length_subpath_beside_a_line_keeps_both_marks():
    plan = analyze_svg(
        _svg(
            '<path d="M10 10 L90 10 M50 50 z" fill="none" stroke="black" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    )

    assert plan.classification == "safe"
    assert _stroke_points(plan) == [
        [(10, 10), (90, 10)],
        [(50, 50), (50 + svg_import.ZERO_LENGTH_DOT_OFFSET, 50)],
    ]


def test_zero_length_subpaths_with_butt_caps_are_reported_losses_not_failures():
    mixed = analyze_svg(
        _svg(
            '<path d="M10 10 L90 10 M50 50 h0 M60 60 z" fill="none" stroke="black" '
            'stroke-linecap="butt" stroke-linejoin="round"/>'
        )
    )
    dot_only = analyze_svg(
        _svg('<line x1="50" y1="50" x2="50" y2="50" stroke="black" stroke-linecap="butt"/>')
    )

    assert mixed.importable is True
    assert _stroke_points(mixed) == [[(10, 10), (90, 10)]]
    assert "geometry-approximation" in mixed.required_losses
    omitted = [
        issue
        for issue in mixed.analysis["issues"]
        if "zero-length subpaths with butt caps" in issue["message"]
    ]
    assert len(omitted) == 1
    assert omitted[0]["location"] == "/svg[1]/path[1]"
    assert dot_only.drawing["strokes"] == []
    assert dot_only.importable is False


def test_zero_length_dashes_with_round_caps_paint_one_dot_per_dash():
    def dashed(pattern: str, cap: str = "round") -> list[list[tuple[float, float]]]:
        return _stroke_points(
            analyze_svg(
                _svg(
                    '<line x1="10" y1="20" x2="70" y2="20" stroke="black" stroke-width="4" '
                    f'stroke-dasharray="{pattern}" stroke-linecap="{cap}" '
                    'stroke-linejoin="round"/>'
                )
            )
        )

    offset = svg_import.ZERO_LENGTH_DOT_OFFSET
    # The dot at the very end of the line lies at the path length and is not painted.
    assert dashed("0 12") == [[(x, 20), (x + offset, 20)] for x in (10, 22, 34, 46, 58)]
    assert dashed("0 12", "square") == dashed("0 12")
    assert dashed("0 12", "butt") == []
    # Zero-length dashes that touch a dash end are already covered by its cap.
    assert dashed("6 0 0 14") == [[(10, 20), (16, 20)], [(30, 20), (36, 20)], [(50, 20), (56, 20)]]
    assert dashed("6 6 0 8") == [
        [(10, 20), (16, 20)],
        [(22, 20), (22 + offset, 20)],
        [(30, 20), (36, 20)],
        [(42, 20), (42 + offset, 20)],
        [(50, 20), (56, 20)],
        [(62, 20), (62 + offset, 20)],
    ]


@pytest.mark.parametrize(
    "dimensions",
    [
        "",
        'width="100%" height="100%"',
        'width="50%" height="75%"',
        'width="auto" height="auto"',
        'width="800"',
        'height="600"',
    ],
    ids=["viewbox-only", "full-percent", "partial-percent", "auto", "width-only", "height-only"],
)
def test_root_viewbox_supplies_the_intrinsic_size_when_dimensions_are_missing(dimensions):
    body = (
        '<rect x="100" y="100" width="600" height="400" fill="none" stroke="black" '
        'stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
    )
    explicit = analyze_svg(_svg(body, 'width="800" height="600" viewBox="0 0 800 600"'))
    responsive = analyze_svg(_svg(body, f'{dimensions} viewBox="0 0 800 600"'))

    points = [point for stroke in _stroke_points(responsive) for point in stroke]
    assert responsive.classification == "safe"
    assert responsive.drawing == explicit.drawing
    assert (min(x for x, _ in points), min(y for _, y in points)) == (100, 100)
    assert (max(x for x, _ in points), max(y for _, y in points)) == (700, 500)
    assert responsive.drawing["strokes"][0]["width"] == 4


def test_root_without_viewbox_keeps_the_css_default_viewport():
    plan = analyze_svg(
        _svg(
            '<line x1="10" y1="10" x2="400" y2="10" stroke="black" '
            'stroke-linecap="round" stroke-linejoin="round"/>',
            "",
        )
    )

    assert _stroke_points(plan)[0][-1] == (300, 10)
    assert "geometry-approximation" in plan.required_losses


def test_editable_outlines_become_dense_pencilkit_control_points():
    plan = analyze_svg(
        _svg(
            '<polyline points="10 10 90 10 90 90" fill="none" stroke="black" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
            '<circle cx="50" cy="50" r="30" fill="none" stroke="black" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    )
    corner, circle = _stroke_points(plan)
    spacing = svg_import.MAX_CONTROL_POINT_SPACING

    assert plan.classification == "safe"
    assert corner[0] == (10, 10) and corner[-1] == (90, 90)
    assert all(math.dist(left, right) <= spacing for left, right in zip(corner, corner[1:]))
    # Repeating the sharp corner pins PencilKit's B-spline to it.
    assert corner.count((90, 10)) == 2
    assert len(corner) == 42
    # A gentle curve is resampled without pinned vertices.
    assert all(math.dist(left, right) <= spacing for left, right in zip(circle, circle[1:]))
    assert all(left != right for left, right in zip(circle, circle[1:]))
    assert plan.analysis["counts"]["points"]["used"] == len(corner) + len(circle)


def test_control_point_resampling_is_charged_to_the_point_budget():
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(
            _svg(
                '<polyline points="0 0 500000 0 500000 10" fill="none" stroke="black" '
                'stroke-linecap="round" stroke-linejoin="round"/>',
                'overflow="visible"',
            )
        )

    assert caught.value.code == "svg_complexity_limit"
    assert caught.value.message == "SVG exceeds the output point limit"


@pytest.mark.parametrize(
    ("root", "body", "width"),
    [
        ('width="210mm" height="297mm" viewBox="0 0 210 297"', "", 3.779527559),
        ('width="460.8pt" height="345.6pt" viewBox="0 0 460.8 345.6"', "", 1.333333333),
        ('width="1in" height="1in" viewBox="0 0 96 96"', "", 1),
        ('viewBox="0 0 100 100" style="enable-background:new 0 0 100 100;"', "", 1),
        ('viewBox="0 0 100 100" style="display:block"', "", 1),
        ('viewBox="0 0 100 100" shape-rendering="crispEdges"', "", 1),
        ('viewBox="0 0 100 100"', "-inkscape-stroke:none;", 1),
    ],
    ids=["mm", "pt", "in", "enable-background", "display-block", "rendering-hint", "inkscape"],
)
def test_exporter_units_and_ignorable_style_declarations_import(root, body, width):
    plan = analyze_svg(
        _svg(
            '<path d="M10 10 L60 10" style="fill:none;stroke:#000;stroke-width:1px;'
            f'stroke-linecap:round;stroke-linejoin:round;{body}"/>',
            root,
        )
    )

    assert plan.importable is True
    assert "drop-content" not in plan.required_losses
    assert len(plan.drawing["strokes"]) == 1
    assert plan.drawing["strokes"][0]["width"] == width


def test_percentage_opacity_is_a_css_fraction():
    plan = analyze_svg(
        _svg(
            '<path d="M10 10 L60 10" fill="none" stroke="black" stroke-opacity="50%" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
            '<g opacity="25%"><path d="M10 30 L60 30" fill="none" stroke="black" '
            'stroke-linecap="round" stroke-linejoin="round"/></g>'
        )
    )

    assert [stroke["opacity"] for stroke in plan.drawing["strokes"]] == [0.5, 0.25]
    for invalid in ("%", "150%", "50%%"):
        with pytest.raises(SVGImportError) as caught:
            analyze_svg(_svg(f'<path d="M10 10 L60 10" stroke="black" opacity="{invalid}"/>'))
        assert caught.value.code == "invalid_svg"


@pytest.mark.parametrize(
    "width",
    ["1\N{LATIN SMALL LETTER DOTLESS I}n", "1\N{LATIN CAPITAL LETTER I WITH DOT ABOVE}N"],
)
def test_unicode_case_folded_units_are_invalid_rather_than_a_crash(width):
    # IGNORECASE lets both letters match the unit "in"; lowering them does not
    # produce "in", so the unit table lookup used to raise KeyError.
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(_svg(f'<line x2="10" stroke="black" stroke-width="{width}"/>'))
    assert caught.value.code == "invalid_svg"


def test_unterminated_xml_declaration_is_rejected_in_linear_time():
    started = time.perf_counter()
    with pytest.raises(SVGImportError) as caught:
        analyze_svg("<?xml" + " " * 300_000 + _svg(""))
    assert caught.value.code == "invalid_svg"
    # The old declaration pattern backtracked quadratically: about 20 s here.
    assert time.perf_counter() - started < 2


def test_fill_subpaths_between_scan_rows_are_painted_and_reported():
    # Scan rows land near y 0.8, 2.5, and 4.2, between both thin bars, which
    # used to vanish while the receipt still said safe.
    plan = analyze_svg(
        _svg('<path d="M0 0H100V0.5H0Z M0 4.5H100V5H0Z" fill="black"/>', 'width="120" height="20"')
    )

    assert plan.classification == "lossy"
    assert plan.required_losses == ["paint-approximation"]
    assert sorted({point[1] for stroke in _stroke_points(plan) for point in stroke}) == [0.25, 4.75]


def test_use_count_is_not_multiplied_by_ancestors_with_ids():
    dot = (
        '<defs><path id="dot" d="M1 1L2 2" stroke="black" stroke-linecap="round" '
        'stroke-linejoin="round"/></defs>'
    )
    groups = "".join(f'<g id="g{index}">' for index in range(10))
    plan = analyze_svg(_svg(dot + groups + '<use href="#dot"/>' * 820 + "</g>" * 10))

    assert plan.classification == "safe"
    assert plan.analysis["counts"]["referenceExpansions"]["used"] == 820


def test_use_expansion_cannot_reparse_padding_thousands_of_times():
    # Every expansion parses the target's attributes again. Forty uses of an
    # 880 KB transform once cost about five seconds, and the element limits
    # allowed thousands.
    target = '<g id="t" transform="' + "scale(1)" * 110_000 + '"><path d="M1 1L2 2" stroke="black"/></g>'
    started = time.perf_counter()
    with pytest.raises(SVGImportError) as caught:
        analyze_svg(_svg(f"<defs>{target}</defs>" + '<use href="#t"/>' * 40))

    assert caught.value.code == "svg_complexity_limit"
    assert caught.value.details["maximum"] == svg_import.MAX_EXPANDED_ATTRIBUTE_CHARACTERS
    assert time.perf_counter() - started < 2

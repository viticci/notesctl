"""Source-level checks on the PaperKit drawing child and its parent.

tests/test_private_integration_regressions.py runs add_paper for real against
a stand-in child. These cover what that cannot reach: the real child's own
source, size and time limits, and the checks on a real child's output.
"""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).parents[1]
PRIVATE_SOURCE = (ROOT / "notesctl-private.m").read_text(encoding="utf-8")
SWIFT_SOURCE = (ROOT / "notesctl-paperkit-create.swift").read_text(encoding="utf-8")
DECODER_SOURCE = (ROOT / "notesctl-paperkit-decode.swift").read_text(encoding="utf-8")


def _function_body(source: str, signature: str) -> str:
    start = source.index(signature)
    opening_brace = source.index("{", start)
    depth = 0
    for index in range(opening_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[opening_brace + 1 : index]
    raise AssertionError(f"unterminated function: {signature}")


def test_valid_stroke_cannot_mask_an_invalid_shape():
    build = _function_body(SWIFT_SOURCE, "func build(from spec: DrawingSpec)")
    main = _function_body(SWIFT_SOURCE, "func notesctlPaperKitCreateMain() async")

    assert build.index("validatedDrawingBounds(for: spec)") < build.index(
        "var allStrokes = spec.strokes"
    )
    assert 'code: "invalid_drawing"' in main


def test_child_runtime_and_output_transport_are_bounded_and_reaped():
    call = _function_body(
        PRIVATE_SOURCE, "static NSDictionary *callPaperKitCreate(NSDictionary *drawingSpec"
    )
    reader = _function_body(PRIVATE_SOURCE, "static void paperKitReadPipe(")

    assert "kPaperKitChildTimeoutSeconds = 15.0" in PRIVATE_SOURCE
    assert "kMaxPaperKitChildStdoutBytes = 32 * 1024 * 1024" in PRIVATE_SOURCE
    assert "kMaxPaperKitChildStderrBytes = 64 * 1024" in PRIVATE_SOURCE
    assert call.count("dispatch_group_async(") == 3
    assert "kMaxPaperKitChildStdoutBytes" in call
    assert "kMaxPaperKitChildStderrBytes" in call
    assert "dispatch_semaphore_wait(terminated, deadline)" in call
    assert "kill(childPID, SIGTERM)" in call
    assert "kill(childPID, SIGKILL)" in call
    assert "[task waitUntilExit]" in call
    assert "dispatch_group_wait(ioGroup, DISPATCH_TIME_FOREVER)" in call
    assert "readDataOfLength:65536" in reader
    assert "[output appendBytes:chunk.bytes length:accepted]" in reader


def test_child_output_schema_and_artifacts_are_validated_before_use():
    validation = _function_body(
        PRIVATE_SOURCE, "static BOOL validatedPaperKitCreateResult(NSDictionary *result"
    )

    for field in (
        '[@"pkDrawingData"]',
        '[@"previewPNG"]',
        '[@"bounds"]',
        '[@"strokeCount"]',
        '[@"pointCount"]',
        '[@"shapeCount"]',
        '[@"shapePersistence"]',
    ):
        assert field in validation
    assert "kMaxPaperKitPKDrawingBytes = 8 * 1024 * 1024" in PRIVATE_SOURCE
    assert "kMaxPaperKitPreviewBytes = 16 * 1024 * 1024" in PRIVATE_SOURCE
    assert "initWithBase64EncodedString:encoded options:0" in PRIVATE_SOURCE
    assert "paperKitPNGDimensions(" in validation
    assert "previewWidth != expectedPreviewWidth" in validation
    assert "reportedStrokes != drawing.strokes.count" in validation
    assert "decodedPoints != reportedPoints" in validation
    assert "inputShapes.count != reportedShapes" in validation
    assert "CGRectContainsRect(" in validation


def test_internal_native_and_child_requests_use_the_eight_mib_plan_cap():
    assert "kMaxInputBytes = 8 * 1024 * 1024" in PRIVATE_SOURCE
    assert 'Input exceeds 8 MiB limit' in PRIVATE_SOURCE
    assert "maxRequestBytes = 8 * 1_024 * 1_024" in SWIFT_SOURCE
    assert "input exceeds 8 MiB limit" in SWIFT_SOURCE


def test_creator_self_test_is_in_memory_and_precedes_request_input():
    main = _function_body(SWIFT_SOURCE, "func notesctlPaperKitCreateMain() async")

    self_test = main.index('CommandLine.arguments[0], "--self-test"')
    build = main.index("let result = try await build(from: spec)", self_test)
    input_read = main.index("readCappedStandardInput()")
    assert self_test < build < input_read
    assert 'inkType: "com.apple.ink.monoline"' in main[self_test:input_read]
    assert "pkDrawingData?.isEmpty == false" in main[self_test:input_read]
    assert "previewPNG?.isEmpty == false" in main[self_test:input_read]


def test_decoder_self_test_loads_the_required_paperkit_api_floor():
    self_test = DECODER_SOURCE.index(
        'CommandLine.arguments == [CommandLine.arguments[0], "--self-test"]'
    )
    input_read = DECODER_SOURCE.index("let data = try readInput()", self_test)
    contract = DECODER_SOURCE[self_test:input_read]

    assert "PaperMarkup(bounds: .zero)" in contract
    assert "markup.subelements" in contract
    assert "ShapeMarkup.self" in contract
    assert 'SelfTestResponse(status: "ok", selfTest: true)' in contract


def test_effective_paperkit_shape_and_point_limits_match_parent_contract():
    assert "maxDrawingShapes = 1_000" in SWIFT_SOURCE
    assert "maxDrawingPoints = 100_000" in SWIFT_SOURCE
    assert "kMaxPaperKitShapes = 1000" in PRIVATE_SOURCE
    assert "kMaxSVGPoints = 100000" in PRIVATE_SOURCE
    assert "let effectivePointCount = max(stroke.points.count, 2)" in SWIFT_SOURCE
    assert "NSUInteger effectivePointCount = MAX(points.count, 2)" in PRIVATE_SOURCE


def test_decoder_svg_colors_use_css_byte_channels_with_single_alpha():
    """The decoder's SVG must write rgba() with 0..255 channels, as CSS and
    svg_import expect, and must not apply the stroke alpha a second time."""
    css = _function_body(DECODER_SOURCE, "private func rgbaCSS(_ rgba: [Double]?) -> String")
    svg = _function_body(DECODER_SOURCE, "private func svgFromElements(")

    assert 'rgba(%ld,%ld,%ld,%.4f)' in css
    assert "* 255).rounded()" in css
    assert css.count("min(max(") == 2
    assert "%.4f,%.4f,%.4f" not in DECODER_SOURCE
    assert "stroke-opacity=" not in svg
    # Shape element opacity is distinct from fill/stroke alpha and stays.
    assert 'attrs += " opacity=' in svg

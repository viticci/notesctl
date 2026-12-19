"""Source-level checks on the drawing decoders.

tests/test_paperkit_pdf_parser.py and tests/test_drawing_decoder_nonfinite.py
run the decoders for real. These cover what those do not reach: size budgets
that would need inputs of many megabytes, and paths that need a Paper document
written by Notes.
"""

from pathlib import Path


ROOT = Path(__file__).parents[1]
SOURCE = (ROOT / "notesctl-paperkit-decode.swift").read_text(encoding="utf-8")
LEGACY_SOURCE = (ROOT / "notesctl-paper.m").read_text(encoding="utf-8")
PENCILKIT_SOURCE = (ROOT / "notesctl-pencilkit.m").read_text(encoding="utf-8")


def _function_body(signature: str) -> str:
    start = SOURCE.index(signature)
    opening_brace = SOURCE.index("{", start)
    depth = 0
    for index in range(opening_brace, len(SOURCE)):
        if SOURCE[index] == "{":
            depth += 1
        elif SOURCE[index] == "}":
            depth -= 1
            if depth == 0:
                return SOURCE[opening_brace + 1 : index]
    raise AssertionError(f"unterminated function: {signature}")


def test_bounds_are_validated_before_element_svg_or_raster_work():
    dimensions = _function_body("private func bitmapDimensions(for bounds: CGRect)")
    decode = _function_body("private func decodePaper(request: DecodeRequest)")
    svg = _function_body("private func svgFromElements(")

    assert "bounds.origin.x.isFinite" in dimensions
    assert "bounds.width.isFinite" in dimensions
    assert "bounds.maxX.isFinite" in dimensions
    assert "rawWidth.isFinite" in dimensions
    assert dimensions.index("rawWidth.isFinite") < dimensions.index("let width = Int(rawWidth)")
    assert "width <= maxPNGPixelCount / height" in dimensions

    validation = "let outputDimensions = bitmapDimensions(for: bounds)"
    assert decode.index(validation) < decode.index("for el in markup.subelements")
    assert decode.index(validation) < decode.index("svgFromElements(")
    assert "includeSVGPaths: outputDimensions != nil" in decode
    assert "if outputDimensions != nil, #available" in decode
    assert "Int(width)" not in svg
    assert "dimensions.width" in svg


def test_pdf_shapes_are_deduplicated_against_decoded_elements_by_exact_edges():
    edges = _function_body("private func frameEdges(_ frame: [Double]?)")
    duplicate = _function_body("private func pdfShapeDuplicatesAuthoritativeElement(")
    decode = _function_body("private func decodePaper(request: DecodeRequest)")

    assert "frame[0] + frame[2]" in edges
    assert "frame[1] + frame[3]" in edges
    assert "zip(left, right).allSatisfy" in duplicate
    assert "pdfShapeDedupEdgeTolerance = 0.5" in SOURCE
    assert "let authoritativeElements = elements" in decode
    assert "authoritativeElements.contains" in decode


def test_fallback_pdf_scan_and_output_are_bounded():
    generate = _function_body("private func generateFallbackPDF(attachment: NSManagedObject)")
    parse = _function_body("private func shapesFromPDF(_ data: Data)")
    cg_path = _function_body("private func cgPathToSVG(_ path: CGPath)")
    context = SOURCE[SOURCE.index("private final class PDFParseContext") : SOURCE.index("private func shapesFromPDF")]
    decode = _function_body("private func decodePaper(request: DecodeRequest)")

    for limit in (
        "maxFallbackPDFBytes",
        "maxPDFOperators",
        "maxPDFPathPoints",
        "maxPDFPointsPerPath",
        "maxPDFShapes",
        "maxPDFSVGBytes",
    ):
        assert f"private let {limit}" in SOURCE

    assert "data.count <= maxFallbackPDFBytes ? data : nil" in generate
    assert "data.count <= maxFallbackPDFBytes" in parse
    assert "CGPDFScannerStop(scanner)" in context
    assert "operatorCount < maxPDFOperators" in context
    assert "pointCount <= maxPDFPathPoints - points.count" in context
    assert "currentPath.count <= maxPDFPointsPerPath - points.count" in context
    assert "rects.count + paths.count < maxPDFShapes" in context
    assert "pathBytes <= maxPDFSVGBytes - svgBytes" in context
    assert "segmentBytes <= maxShapeSVGBytes - byteCount" in cg_path
    assert "data.count <= maxFallbackPDFBytes ? data.base64EncodedString() : nil" in decode
    assert "components(separatedBy:" not in SOURCE
    assert "drawings.flatMap" not in SOURCE


def test_legacy_paper_decoder_has_cumulative_and_output_budgets():
    assert "NOTESCTL_MAX_REFERENCE_BYTES (16 * 1024 * 1024)" in LEGACY_SOURCE
    assert "NOTESCTL_MAX_REFERENCE_TOTAL_BYTES (32 * 1024 * 1024)" in LEGACY_SOURCE
    assert "NOTESCTL_MAX_REFERENCES_PER_STROKE 4" in LEGACY_SOURCE
    assert "NOTESCTL_MAX_METADATA_REFERENCE_ROWS 3" in LEGACY_SOURCE
    assert (
        "NOTESCTL_MAX_STROKES * NOTESCTL_MAX_REFERENCES_PER_STROKE"
        in LEGACY_SOURCE
    )
    assert "NOTESCTL_MAX_STROKES 4096" in LEGACY_SOURCE
    assert "NOTESCTL_MAX_POINTS 250000" in LEGACY_SOURCE
    assert "NOTESCTL_MAX_REFERENCE_TOTAL_BYTES - totalReferenceBytes" in LEGACY_SOURCE
    assert "totalReferenceBytes += (NSUInteger)len" in LEGACY_SOURCE
    assert "count > NOTESCTL_MAX_POINTS - totalPoints" in LEGACY_SOURCE


def test_legacy_paper_decoder_marks_partial_recovery_honestly():
    assert '@"vectorDecode": drawing.strokes.count ? @"strokes-only"' in LEGACY_SOURCE
    assert '@"decodePath": @"legacy-pkdrawing-reference"' in LEGACY_SOURCE
    assert '@"bestEffort": @YES' in LEGACY_SOURCE


def test_decoded_strokes_use_drawing_coordinates_from_every_drawing():
    markup = _function_body("private func markupFromDrawings(")
    stroke = _function_body("private func strokeJSON(from stroke: PKStroke)")
    svg = _function_body("private func svgFromElements(")

    # Every drawing contributes strokes and bounds, not only the first one.
    assert "drawings.first else" not in markup
    assert "bounds = bounds.union(drawing.bounds)" in markup
    assert "for drawing in drawings {" in markup
    assert "markup.append(contentsOf: drawing)" in markup
    # Points leave the decoder in drawing coordinates with an identity transform,
    # so consumers never apply the stroke transform twice.
    assert "let location = p.location.applying(transform)" in stroke
    assert "Double(location.x), Double(location.y), Double(p.size.width) * widthScale" in stroke
    assert "Double(p.location.x)" not in stroke
    assert "transform: affineArray(.identity)" in stroke
    # ShapeMarkup rotation is radians; SVG rotate() takes degrees.
    assert "let degrees = rot * 180.0 / Double.pi" in svg
    assert 'rotate(\\(degrees) \\(cx) \\(cy))' in svg
    assert "rotate(\\(rot)" not in svg
    for source in (LEGACY_SOURCE, PENCILKIT_SOURCE):
        assert "CGAffineTransform transform = stroke.transform;" in source
        assert "CGPointApplyAffineTransform(p.location, transform)" in source
        assert "CGFloat pointWidth = p.size.width * widthScale;" in source
        assert '@"x": @(location.x), @"y": @(location.y)' in source
        assert "@(p.location.x)" not in source

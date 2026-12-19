"""Runtime regression coverage for PaperKit creation resource limits."""

from __future__ import annotations

import platform
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]


HARNESS = r"""
import AppKit
import Foundation
import PencilKit

private func color() -> RGBA {
    RGBA(red: 0, green: 0, blue: 0, alpha: 1)
}

private func shape(
    name: String? = nil,
    frame: [Double] = [10, 10, 100, 100],
    rotation: Double? = 0,
    starPoints: Int? = nil,
    fill: Bool = false,
    stroke: Bool = true,
    cornerRadius: Double? = nil,
    sides: Int? = nil,
    innerRadius: Double? = nil,
    startLineMarker: String? = nil,
    endLineMarker: String? = nil,
    lineStart: [Double]? = nil,
    lineEnd: [Double]? = nil
) -> ShapeSpec {
    let shapeName = name ?? (starPoints == nil ? "rectangle" : "star")
    return ShapeSpec(
        shape: shapeName,
        frame: frame,
        rotation: rotation,
        fillColor: fill ? color() : nil,
        strokeColor: stroke ? color() : nil,
        lineWidth: 2,
        opacity: 1,
        cornerRadius: cornerRadius,
        sides: sides,
        starPoints: starPoints,
        innerRadius: innerRadius ?? (shapeName == "star" ? 0.4 : nil),
        startLineMarker: startLineMarker,
        endLineMarker: endLineMarker,
        lineStart: lineStart,
        lineEnd: lineEnd
    )
}

private func expectRejected(_ label: String, _ spec: DrawingSpec, containing fragment: String) {
    do {
        _ = try validatedDrawingBounds(for: spec)
        fputs("\(label): unexpectedly accepted\n", stderr)
        exit(1)
    } catch {
        guard error.localizedDescription.contains(fragment) else {
            fputs("\(label): wrong error: \(error.localizedDescription)\n", stderr)
            exit(1)
        }
    }
}

// A drawing of strokes alone needs no "shapes" key, and the reverse.
private func expectDrawingKeysOptional() {
    let strokesOnly = #"{"strokes":[{"inkType":"com.apple.ink.monoline","color":{"red":0,"green":0,"blue":0,"alpha":1},"width":2,"opacity":1,"points":[{"x":1,"y":1},{"x":2,"y":2}]}]}"#
    let shapesOnly = #"{"shapes":[{"shape":"rectangle","frame":[10,10,100,100]}]}"#
    do {
        let strokes = try JSONDecoder().decode(DrawingSpec.self, from: Data(strokesOnly.utf8))
        let shapes = try JSONDecoder().decode(DrawingSpec.self, from: Data(shapesOnly.utf8))
        guard strokes.strokes.count == 1, strokes.shapes.isEmpty,
              shapes.shapes.count == 1, shapes.strokes.isEmpty else {
            fputs("optional drawing keys: wrong counts\n", stderr)
            exit(1)
        }
    } catch {
        fputs("optional drawing keys: \(error)\n", stderr)
        exit(1)
    }
}

private func expectUnknownShapeFieldRejected() {
    let json = #"{"shape":"arrowShape","frame":[10,10,100,100],"cornerPoint":[0.5,0.5]}"#
    do {
        _ = try JSONDecoder().decode(ShapeSpec.self, from: Data(json.utf8))
        fputs("unknown shape field: unexpectedly accepted\n", stderr)
        exit(1)
    } catch {
        guard String(describing: error).contains("unsupported shape field: cornerPoint") else {
            fputs("unknown shape field: wrong error: \(error)\n", stderr)
            exit(1)
        }
    }
}

@available(macOS 27.0, *)
private func assertAsymmetricPreviewIsUpright() async {
    let red = RGBA(red: 255, green: 0, blue: 0, alpha: 1)
    let blue = RGBA(red: 0, green: 0, blue: 255, alpha: 1)
    let spec = DrawingSpec(
        strokes: [
            StrokeSpec(
                inkType: "com.apple.ink.monoline",
                color: red,
                width: 20,
                opacity: 1,
                points: [
                    PointSpec(x: 100, y: 60, width: nil, opacity: nil),
                    PointSpec(x: 300, y: 60, width: nil, opacity: nil),
                ]
            ),
            StrokeSpec(
                inkType: "com.apple.ink.monoline",
                color: blue,
                width: 20,
                opacity: 1,
                points: [
                    PointSpec(x: 100, y: 540, width: nil, opacity: nil),
                    PointSpec(x: 600, y: 540, width: nil, opacity: nil),
                ]
            ),
        ],
        shapes: []
    )
    do {
        let output = try await build(from: spec)
        guard let encoded = output.previewPNG,
              let png = Data(base64Encoded: encoded),
              let bitmap = NSBitmapImageRep(data: png) else {
            fputs("asymmetric preview: PNG decode failed\n", stderr)
            exit(1)
        }
        let bounds = try validatedDrawingBounds(for: spec)
        guard bitmap.pixelsWide == Int(ceil(bounds.width * 2)),
              bitmap.pixelsHigh == Int(ceil(bounds.height * 2)) else {
            fputs("asymmetric preview: dimensions do not cover full bounds\n", stderr)
            exit(1)
        }
        guard let background = bitmap.colorAt(x: 10, y: 10)?.usingColorSpace(.deviceRGB),
              background.redComponent > 0.98,
              background.greenComponent > 0.98,
              background.blueComponent > 0.98,
              background.alphaComponent > 0.999 else {
            fputs("asymmetric preview: background is not opaque white\n", stderr)
            exit(1)
        }
        func sampledColor(x: Double, y: Double) -> NSColor? {
            let pixelX = Int(round((x - bounds.minX) * 2))
            let pixelY = Int(round((y - bounds.minY) * 2))
            return bitmap.colorAt(x: pixelX, y: pixelY)?.usingColorSpace(.deviceRGB)
        }
        guard let top = sampledColor(x: 200, y: 60),
              top.redComponent > 0.8, top.blueComponent < 0.2,
              let bottom = sampledColor(x: 350, y: 540),
              bottom.blueComponent > 0.8, bottom.redComponent < 0.2 else {
            fputs("asymmetric preview: SVG y-down orientation was not preserved\n", stderr)
            exit(1)
        }
    } catch {
        fputs("asymmetric preview failed: \(error.localizedDescription)\n", stderr)
        exit(1)
    }
}

@available(macOS 27.0, *)
private func decodedShape(_ label: String, _ spec: ShapeSpec) async -> (OutputPayload, PKDrawing) {
    do {
        let output = try await build(from: DrawingSpec(strokes: [], shapes: [spec]))
        guard let encoded = output.pkDrawingData,
              let data = Data(base64Encoded: encoded) else {
            fputs("\(label): missing PKDrawing data\n", stderr)
            exit(1)
        }
        return (output, try PKDrawing(data: data))
    } catch {
        fputs("\(label): build failed: \(error.localizedDescription)\n", stderr)
        exit(1)
    }
}

@available(macOS 27.0, *)
private func assertPoint(
    _ point: CGPoint,
    x expectedX: Double,
    y expectedY: Double,
    label: String
) {
    guard abs(Double(point.x) - expectedX) < 0.5,
          abs(Double(point.y) - expectedY) < 0.5 else {
        fputs("\(label): got (\(point.x), \(point.y))\n", stderr)
        exit(1)
    }
}

@available(macOS 27.0, *)
private func pathContains(_ path: PKStrokePath, x: Double, y: Double) -> Bool {
    (0..<path.count).contains {
        abs(Double(path[$0].location.x) - x) < 0.5
            && abs(Double(path[$0].location.y) - y) < 0.5
    }
}

@available(macOS 27.0, *)
private func assertShapeFallbackGeometry() async {
    let (lineOutput, lineDrawing) = await decodedShape(
        "line",
        shape(
            name: "line",
            frame: [100, 100, 200, 200],
            lineStart: [120, 140],
            lineEnd: [280, 260]
        )
    )
    guard lineOutput.strokeCount == 1,
          lineDrawing.strokes.count == 1,
          lineDrawing.strokes[0].path.count == 2 else {
        fputs("line: expected one two-point stroke\n", stderr)
        exit(1)
    }
    assertPoint(lineDrawing.strokes[0].path[0].location, x: 120, y: 140, label: "line start")
    assertPoint(lineDrawing.strokes[0].path[1].location, x: 280, y: 260, label: "line end")

    let (_, rotatedLine) = await decodedShape(
        "rotated line",
        shape(
            name: "line",
            frame: [100, 100, 200, 200],
            rotation: .pi / 2,
            lineStart: [100, 200],
            lineEnd: [300, 200]
        )
    )
    assertPoint(rotatedLine.strokes[0].path[0].location, x: 200, y: 100, label: "rotated line start")
    assertPoint(rotatedLine.strokes[0].path[1].location, x: 200, y: 300, label: "rotated line end")

    let (markerOutput, markerDrawing) = await decodedShape(
        "line markers",
        shape(
            name: "line",
            frame: [100, 100, 200, 100],
            startLineMarker: "arrow",
            endLineMarker: "arrow",
            lineStart: [100, 150],
            lineEnd: [300, 150]
        )
    )
    guard markerOutput.strokeCount == 3,
          markerDrawing.strokes.count == 3,
          markerDrawing.strokes[0].path.count == 2,
          markerDrawing.strokes[1].path.count >= 4,
          markerDrawing.strokes[2].path.count >= 4,
          pathContains(markerDrawing.strokes[1].path, x: 100, y: 150),
          pathContains(markerDrawing.strokes[2].path, x: 300, y: 150) else {
        fputs("line markers: expected a line and two arrowheads\n", stderr)
        exit(1)
    }

    let (_, rectangle) = await decodedShape(
        "rectangle",
        shape(name: "rectangle", frame: [100, 100, 200, 120])
    )
    let rectanglePath = rectangle.strokes[0].path
    guard rectanglePath.count > 100,
          pathContains(rectanglePath, x: 100, y: 100),
          pathContains(rectanglePath, x: 300, y: 100),
          pathContains(rectanglePath, x: 300, y: 220),
          pathContains(rectanglePath, x: 100, y: 220) else {
        fputs("rectangle: expected four straight sampled edges\n", stderr)
        exit(1)
    }

    let (_, roundedRectangle) = await decodedShape(
        "rectangle corner radius",
        shape(name: "rectangle", frame: [100, 100, 200, 120], cornerRadius: 24)
    )
    guard roundedRectangle.strokes[0].path.count > 100,
          !pathContains(roundedRectangle.strokes[0].path, x: 100, y: 100),
          pathContains(roundedRectangle.strokes[0].path, x: 100, y: 124) else {
        fputs("rectangle corner radius: expected sampled rounded corners\n", stderr)
        exit(1)
    }

    let (_, roundedAlias) = await decodedShape(
        "rounded rectangle",
        shape(name: "roundedRectangle", frame: [100, 100, 200, 120])
    )
    guard roundedAlias.strokes[0].path.count > 100,
          !pathContains(roundedAlias.strokes[0].path, x: 100, y: 100) else {
        fputs("rounded rectangle: expected sampled rounded corners\n", stderr)
        exit(1)
    }

    let (_, ellipse) = await decodedShape(
        "ellipse",
        shape(name: "ellipse", frame: [100, 100, 200, 120])
    )
    guard ellipse.strokes[0].path.count >= 49 else {
        fputs("ellipse: expected a sampled closed curve\n", stderr)
        exit(1)
    }

    let (_, star) = await decodedShape(
        "star",
        shape(name: "star", frame: [100, 100, 200, 200], starPoints: 5)
    )
    guard star.strokes[0].path.count > 100,
          pathContains(star.strokes[0].path, x: 200, y: 100) else {
        fputs("star: expected ten alternating sampled edges\n", stderr)
        exit(1)
    }

    let (_, polygon) = await decodedShape(
        "regular polygon",
        shape(name: "regularPolygon", frame: [100, 100, 200, 200], sides: 3)
    )
    guard polygon.strokes[0].path.count > 100,
          pathContains(polygon.strokes[0].path, x: 200, y: 100) else {
        fputs("regular polygon: expected a sampled triangle\n", stderr)
        exit(1)
    }

    let (_, bubble) = await decodedShape(
        "chat bubble",
        shape(name: "chatBubble", frame: [100, 100, 200, 200])
    )
    let bubblePath = bubble.strokes[0].path
    guard bubblePath.count > 100,
          pathContains(bubblePath, x: 264, y: 300) else {
        fputs("chat bubble: expected rounded body and bottom tail\n", stderr)
        exit(1)
    }

    let (_, arrow) = await decodedShape(
        "arrow shape",
        shape(name: "arrowShape", frame: [100, 100, 200, 120])
    )
    guard arrow.strokes[0].path.count > 100,
          pathContains(arrow.strokes[0].path, x: 300, y: 160) else {
        fputs("arrow shape: expected seven sampled edges\n", stderr)
        exit(1)
    }

    let (filledOutput, _) = await decodedShape(
        "fill-only arrow",
        shape(
            name: "arrowShape",
            frame: [100, 100, 300, 160],
            fill: true,
            stroke: false
        )
    )
    guard filledOutput.strokeCount.map({ $0 > 20 }) == true,
          let previewEncoded = filledOutput.previewPNG,
          let previewData = Data(base64Encoded: previewEncoded),
          let bitmap = NSBitmapImageRep(data: previewData),
          let outputBounds = filledOutput.bounds,
          let boundsX = outputBounds["x"],
          let boundsY = outputBounds["y"] else {
        fputs("fill-only arrow: missing rendered preview\n", stderr)
        exit(1)
    }
    for logicalY in stride(from: 154.0, through: 206.0, by: 1.0) {
        let pixelX = Int(round((180 - boundsX) * 2))
        let pixelY = Int(round((logicalY - boundsY) * 2))
        guard let sampled = bitmap.colorAt(x: pixelX, y: pixelY)?.usingColorSpace(.deviceRGB),
              sampled.redComponent < 0.1,
              sampled.greenComponent < 0.1,
              sampled.blueComponent < 0.1 else {
            fputs("fill-only arrow: scanline fill contains visible gaps\n", stderr)
            exit(1)
        }
    }
}

@main
struct PaperKitLimitHarness {
    static func main() async {
        expectDrawingKeysOptional()
        expectUnknownShapeFieldRejected()
        let validStroke = StrokeSpec(
            inkType: "com.apple.ink.pen",
            color: color(),
            width: 2,
            opacity: 1,
            points: [
                PointSpec(x: 10, y: 10, width: nil, opacity: nil),
                PointSpec(x: 20, y: 20, width: nil, opacity: nil),
            ]
        )
        do {
            _ = try validatedDrawingBounds(
                for: DrawingSpec(strokes: [validStroke], shapes: [shape()])
            )
        } catch {
            fputs("valid drawing rejected: \(error.localizedDescription)\n", stderr)
            exit(1)
        }

        expectRejected(
            "malformed frame",
            DrawingSpec(strokes: [], shapes: [shape(frame: [])]),
            containing: "exactly four"
        )
        expectRejected(
            "valid stroke plus malformed shape",
            DrawingSpec(strokes: [validStroke], shapes: [shape(frame: [])]),
            containing: "exactly four"
        )

        var nonFinite = validStroke
        nonFinite.points[0].x = .infinity
        expectRejected(
            "non-finite geometry",
            DrawingSpec(strokes: [nonFinite], shapes: []),
            containing: "non-finite"
        )

        expectRejected(
            "oversized axis",
            DrawingSpec(strokes: [], shapes: [shape(frame: [0, 0, 10_000, 100])]),
            containing: "preview exceeds"
        )
        expectRejected(
            "oversized pixel count",
            DrawingSpec(strokes: [], shapes: [shape(frame: [0, 0, 3_000, 3_000])]),
            containing: "preview exceeds"
        )
        expectRejected(
            "star vertices",
            DrawingSpec(strokes: [], shapes: [shape(starPoints: 513)]),
            containing: "star points"
        )
        expectRejected(
            "shape count",
            DrawingSpec(strokes: [], shapes: Array(repeating: shape(), count: 1_001)),
            containing: "shape limit"
        )
        expectRejected(
            "unknown shape",
            DrawingSpec(strokes: [], shapes: [shape(name: "hex-ish")]),
            containing: "unsupported shape type"
        )
        expectRejected(
            "unsupported marker",
            DrawingSpec(
                strokes: [],
                shapes: [shape(name: "line", startLineMarker: "diamond")]
            ),
            containing: "unsupported line marker"
        )
        expectRejected(
            "ellipse corner radius",
            DrawingSpec(
                strokes: [],
                shapes: [shape(name: "ellipse", cornerRadius: 10)]
            ),
            containing: "ellipse does not support cornerRadius"
        )
        expectRejected(
            "incomplete line endpoints",
            DrawingSpec(
                strokes: [],
                shapes: [shape(name: "line", lineStart: [10, 10])]
            ),
            containing: "must be supplied together"
        )

        if #available(macOS 27.0, *) {
            await assertAsymmetricPreviewIsUpright()
            await assertShapeFallbackGeometry()
            do {
                _ = try await build(
                    from: DrawingSpec(
                        strokes: [],
                        shapes: [
                            shape(
                                name: "star",
                                frame: [0, 0, 2_000, 1_000],
                                starPoints: 512,
                                innerRadius: 0.1
                            )
                        ]
                    )
                )
                fputs("outline expansion: unexpectedly accepted\n", stderr)
                exit(1)
            } catch {
                guard error.localizedDescription.contains("point limit after shape fallback") else {
                    fputs("outline expansion: wrong error: \(error.localizedDescription)\n", stderr)
                    exit(1)
                }
            }
            do {
                _ = try await build(
                    from: DrawingSpec(
                        strokes: [],
                        shapes: Array(
                            repeating: shape(frame: [0, 0, 2_000, 1_000], fill: true),
                            count: 14
                        )
                    )
                )
                fputs("fallback expansion: unexpectedly accepted\n", stderr)
                exit(1)
            } catch {
                guard error.localizedDescription.contains("after shape fallback") else {
                    fputs("fallback expansion: wrong error: \(error.localizedDescription)\n", stderr)
                    exit(1)
                }
            }
        }

        print("paperkit creation limits ok")
    }
}
"""


@pytest.fixture(scope="module")
def paperkit_limit_harness(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if platform.system() != "Darwin" or shutil.which("xcrun") is None:
        pytest.skip("PaperKit limit harness requires macOS and Xcode Command Line Tools")
    sdk = subprocess.run(
        ["xcrun", "--show-sdk-path"],
        check=False,
        capture_output=True,
        text=True,
    )
    paperkit_framework = (
        Path(sdk.stdout.strip()) / "System/Library/Frameworks/PaperKit.framework"
        if sdk.returncode == 0
        else None
    )
    if paperkit_framework is None or not paperkit_framework.exists():
        pytest.skip("active macOS SDK does not provide PaperKit")
    if not Path("/System/Library/PrivateFrameworks/Coherence.framework").exists():
        pytest.skip("running macOS does not provide the Coherence private framework")

    build_dir = tmp_path_factory.mktemp("paperkit-create-limits")
    harness_source = build_dir / "PaperKitLimitHarness.swift"
    harness_source.write_text(HARNESS, encoding="utf-8")
    binary = build_dir / "paperkit-create-limits"
    result = subprocess.run(
        [
            "xcrun",
            "swiftc",
            "-Onone",
            "-framework",
            "Foundation",
            "-framework",
            "AppKit",
            "-framework",
            "PencilKit",
            "-framework",
            "PaperKit",
            "-Xlinker",
            "-F",
            "-Xlinker",
            "/System/Library/PrivateFrameworks",
            "-Xlinker",
            "-framework",
            "-Xlinker",
            "Coherence",
            "-Xlinker",
            "-sectcreate",
            "-Xlinker",
            "__TEXT",
            "-Xlinker",
            "__info_plist",
            "-Xlinker",
            str(ROOT / "notesctl-pencilkit-Info.plist"),
            "-o",
            str(binary),
            str(ROOT / "notesctl-paperkit-create.swift"),
            str(harness_source),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return binary


def test_paperkit_creation_rejects_malformed_and_amplifying_specs(
    paperkit_limit_harness: Path,
):
    result = subprocess.run(
        [str(paperkit_limit_harness)],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "paperkit creation limits ok"


def test_paperkit_preview_validates_dimensions_before_integer_conversion():
    source = (ROOT / "notesctl-paperkit-create.swift").read_text(encoding="utf-8")

    dimensions_guard = source.index("guard let dimensions = previewBitmapDimensions(for: bounds)")
    drawing_render = source.index("drawing.image(from: bounds, scale: previewScale)")
    assert dimensions_guard < drawing_render
    assert "samplesPerPixel: 4" in source
    assert "hasAlpha: true" in source
    assert source.index("NSColor.white.setFill()") < source.index("image.draw(in: pixelRect")
    assert "rawWidth.isFinite, rawHeight.isFinite" in source
    assert "width <= maxPreviewPixelCount / height" in source

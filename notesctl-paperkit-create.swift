// notesctl-paperkit-create: Build a PKDrawing and matching preview from a normalized drawing spec.
//
// Build:
//   NATIVE_ARCH=$(uname -m)
//   PAPERKIT_MACOS_TARGET="$NATIVE_ARCH-apple-macosx27.0"
//   xcrun swiftc -target "$PAPERKIT_MACOS_TARGET" -O \
//     -framework Foundation -framework AppKit -framework PencilKit -framework PaperKit \
//     -Xlinker -F -Xlinker /System/Library/PrivateFrameworks \
//     -Xlinker -framework -Xlinker Coherence \
//     -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker notesctl-pencilkit-Info.plist \
//     -o /tmp/notesctl-paperkit-create notesctl-paperkit-create.swift notesctl-paperkit-create-main.swift
//
// Usage: echo '{"drawing":{"strokes":[...],"shapes":[...]}}' | notesctl-paperkit-create

import AppKit
import Foundation
import PencilKit

struct RGBA: Codable {
    var red: Int
    var green: Int
    var blue: Int
    var alpha: Double
}

struct PointSpec: Codable {
    var x: Double
    var y: Double
    var width: Double?
    var opacity: Double?
}

struct StrokeSpec: Codable {
    var inkType: String
    var color: RGBA
    var width: Double
    var opacity: Double?
    var points: [PointSpec]
}

private struct DynamicCodingKey: CodingKey {
    let stringValue: String
    let intValue: Int?

    init?(stringValue: String) {
        self.stringValue = stringValue
        intValue = nil
    }

    init?(intValue: Int) {
        stringValue = String(intValue)
        self.intValue = intValue
    }
}

struct ShapeSpec: Codable {
    var shape: String
    var frame: [Double] // x,y,w,h
    var rotation: Double?
    var fillColor: RGBA?
    var strokeColor: RGBA?
    var lineWidth: Double?
    var opacity: Double?
    var cornerRadius: Double?
    var sides: Int?
    var starPoints: Int?
    var innerRadius: Double?
    var startLineMarker: String?
    var endLineMarker: String?
    var lineStart: [Double]?
    var lineEnd: [Double]?

    init(
        shape: String,
        frame: [Double],
        rotation: Double?,
        fillColor: RGBA?,
        strokeColor: RGBA?,
        lineWidth: Double?,
        opacity: Double?,
        cornerRadius: Double?,
        sides: Int?,
        starPoints: Int?,
        innerRadius: Double?,
        startLineMarker: String?,
        endLineMarker: String?,
        lineStart: [Double]?,
        lineEnd: [Double]?
    ) {
        self.shape = shape
        self.frame = frame
        self.rotation = rotation
        self.fillColor = fillColor
        self.strokeColor = strokeColor
        self.lineWidth = lineWidth
        self.opacity = opacity
        self.cornerRadius = cornerRadius
        self.sides = sides
        self.starPoints = starPoints
        self.innerRadius = innerRadius
        self.startLineMarker = startLineMarker
        self.endLineMarker = endLineMarker
        self.lineStart = lineStart
        self.lineEnd = lineEnd
    }

    private enum CodingKeys: String, CodingKey, CaseIterable {
        case shape
        case frame
        case rotation
        case fillColor
        case strokeColor
        case lineWidth
        case opacity
        case cornerRadius
        case sides
        case starPoints
        case innerRadius
        case startLineMarker
        case endLineMarker
        case lineStart
        case lineEnd
    }

    init(from decoder: Decoder) throws {
        let dynamic = try decoder.container(keyedBy: DynamicCodingKey.self)
        let allowed = Set(CodingKeys.allCases.map(\.rawValue))
        if let unknown = dynamic.allKeys.first(where: { !allowed.contains($0.stringValue) }) {
            throw DecodingError.dataCorruptedError(
                forKey: unknown,
                in: dynamic,
                debugDescription: "unsupported shape field: \(unknown.stringValue)"
            )
        }

        let values = try decoder.container(keyedBy: CodingKeys.self)
        shape = try values.decode(String.self, forKey: .shape)
        frame = try values.decode([Double].self, forKey: .frame)
        rotation = try values.decodeIfPresent(Double.self, forKey: .rotation)
        fillColor = try values.decodeIfPresent(RGBA.self, forKey: .fillColor)
        strokeColor = try values.decodeIfPresent(RGBA.self, forKey: .strokeColor)
        lineWidth = try values.decodeIfPresent(Double.self, forKey: .lineWidth)
        opacity = try values.decodeIfPresent(Double.self, forKey: .opacity)
        cornerRadius = try values.decodeIfPresent(Double.self, forKey: .cornerRadius)
        sides = try values.decodeIfPresent(Int.self, forKey: .sides)
        starPoints = try values.decodeIfPresent(Int.self, forKey: .starPoints)
        innerRadius = try values.decodeIfPresent(Double.self, forKey: .innerRadius)
        startLineMarker = try values.decodeIfPresent(String.self, forKey: .startLineMarker)
        endLineMarker = try values.decodeIfPresent(String.self, forKey: .endLineMarker)
        lineStart = try values.decodeIfPresent([Double].self, forKey: .lineStart)
        lineEnd = try values.decodeIfPresent([Double].self, forKey: .lineEnd)
    }
}

struct DrawingSpec: Codable {
    var strokes: [StrokeSpec]
    var shapes: [ShapeSpec]

    init(strokes: [StrokeSpec], shapes: [ShapeSpec]) {
        self.strokes = strokes
        self.shapes = shapes
    }

    // Either key may be left out: a drawing of strokes alone needs no
    // "shapes": []. A drawing with neither is still refused as empty.
    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        strokes = try values.decodeIfPresent([StrokeSpec].self, forKey: .strokes) ?? []
        shapes = try values.decodeIfPresent([ShapeSpec].self, forKey: .shapes) ?? []
    }
}

struct InputPayload: Codable {
    var drawing: DrawingSpec?
}

private let maxDrawingStrokes = 4_096
private let maxDrawingShapes = 1_000
private let maxDrawingPoints = 100_000
private let maxShapeVertices = 512
private let maxPreviewDimension = 8_192
private let maxPreviewPixelCount = 16 * 1_024 * 1_024
private let maxPKDrawingBytes = 8 * 1_024 * 1_024
private let maxPreviewBytes = 16 * 1_024 * 1_024
private let previewScale: CGFloat = 2
private let maxGeometryWidth = Double(maxPreviewDimension)
private let supportedInkTypes: Set<String> = [
    "com.apple.ink.pen",
    "com.apple.ink.pencil",
    "com.apple.ink.marker",
    "com.apple.ink.monoline",
    "com.apple.ink.fountainPen",
    "com.apple.ink.watercolor",
    "com.apple.ink.crayon",
    "com.apple.ink.reed",
]
private let supportedShapeTypes: Set<String> = [
    "rectangle",
    "roundedRectangle",
    "ellipse",
    "line",
    "star",
    "regularPolygon",
    "chatBubble",
    "arrowShape",
]

private struct DrawingSpecLimitError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

private func drawingSpecError(_ message: String) -> DrawingSpecLimitError {
    DrawingSpecLimitError(message: message)
}

private func finiteOptional(_ value: Double?) -> Bool {
    value.map(\.isFinite) ?? true
}

private func validUnitInterval(_ value: Double?) -> Bool {
    guard let value else { return true }
    return value.isFinite && (0...1).contains(value)
}

private func validColor(_ color: RGBA?) -> Bool {
    guard let color else { return true }
    return (0...255).contains(color.red)
        && (0...255).contains(color.green)
        && (0...255).contains(color.blue)
        && validUnitInterval(color.alpha)
}

private func hasLineMetadata(_ shape: ShapeSpec) -> Bool {
    shape.lineStart != nil || shape.lineEnd != nil
        || shape.startLineMarker != nil || shape.endLineMarker != nil
}

private func validateShapeSemantics(_ shape: ShapeSpec) throws {
    guard supportedShapeTypes.contains(shape.shape) else {
        throw drawingSpecError("unsupported shape type: \(shape.shape)")
    }

    func reject(_ condition: Bool, _ field: String) throws {
        if condition {
            throw drawingSpecError("\(shape.shape) does not support \(field)")
        }
    }

    switch shape.shape {
    case "rectangle":
        try reject(shape.sides != nil, "sides")
        try reject(shape.starPoints != nil, "starPoints")
        try reject(shape.innerRadius != nil, "innerRadius")
        try reject(hasLineMetadata(shape), "line endpoint or marker fields")
        if let radius = shape.cornerRadius {
            let maximum = min(shape.frame[2], shape.frame[3]) / 2
            guard radius <= maximum else {
                throw drawingSpecError("rectangle cornerRadius exceeds half its shortest side")
            }
        }
    case "roundedRectangle":
        try reject(shape.sides != nil, "sides")
        try reject(shape.starPoints != nil, "starPoints")
        try reject(shape.innerRadius != nil, "innerRadius")
        try reject(hasLineMetadata(shape), "line endpoint or marker fields")
        if let radius = shape.cornerRadius {
            let maximum = min(shape.frame[2], shape.frame[3]) / 2
            guard radius <= maximum else {
                throw drawingSpecError("roundedRectangle cornerRadius exceeds half its shortest side")
            }
        }
    case "ellipse":
        try reject(shape.cornerRadius != nil, "cornerRadius")
        try reject(shape.sides != nil, "sides")
        try reject(shape.starPoints != nil, "starPoints")
        try reject(shape.innerRadius != nil, "innerRadius")
        try reject(hasLineMetadata(shape), "line endpoint or marker fields")
    case "line":
        try reject(shape.fillColor != nil, "fillColor")
        try reject(shape.cornerRadius != nil, "cornerRadius")
        try reject(shape.sides != nil, "sides")
        try reject(shape.starPoints != nil, "starPoints")
        try reject(shape.innerRadius != nil, "innerRadius")
        guard (shape.lineStart == nil) == (shape.lineEnd == nil) else {
            throw drawingSpecError("lineStart and lineEnd must be supplied together")
        }
        for marker in [shape.startLineMarker, shape.endLineMarker].compactMap({ $0 }) {
            guard marker == "none" || marker == "arrow" else {
                throw drawingSpecError("unsupported line marker: \(marker)")
            }
        }
        if let start = shape.lineStart, let end = shape.lineEnd,
           start[0] == end[0], start[1] == end[1] {
            throw drawingSpecError("lineStart and lineEnd must identify distinct points")
        }
    case "star":
        try reject(shape.cornerRadius != nil, "cornerRadius")
        try reject(shape.sides != nil, "sides")
        try reject(hasLineMetadata(shape), "line endpoint or marker fields")
    case "regularPolygon":
        try reject(shape.cornerRadius != nil, "cornerRadius")
        try reject(shape.starPoints != nil, "starPoints")
        try reject(shape.innerRadius != nil, "innerRadius")
        try reject(hasLineMetadata(shape), "line endpoint or marker fields")
    case "chatBubble", "arrowShape":
        try reject(shape.cornerRadius != nil, "cornerRadius")
        try reject(shape.sides != nil, "sides")
        try reject(shape.starPoints != nil, "starPoints")
        try reject(shape.innerRadius != nil, "innerRadius")
        try reject(hasLineMetadata(shape), "line endpoint or marker fields")
    default:
        preconditionFailure("supported shape was not handled")
    }
}

private func rotatedBounds(
    _ rect: CGRect,
    angle: Double,
    around explicitCenter: CGPoint? = nil
) -> CGRect? {
    guard angle.isFinite else { return nil }
    if angle == 0 { return rect }
    let center = explicitCenter ?? CGPoint(x: rect.midX, y: rect.midY)
    let cosine = cos(angle)
    let sine = sin(angle)
    var result = CGRect.null
    for point in [
        CGPoint(x: rect.minX, y: rect.minY),
        CGPoint(x: rect.maxX, y: rect.minY),
        CGPoint(x: rect.maxX, y: rect.maxY),
        CGPoint(x: rect.minX, y: rect.maxY),
    ] {
        let dx = Double(point.x - center.x)
        let dy = Double(point.y - center.y)
        let transformed = CGPoint(
            x: center.x + CGFloat(dx * cosine - dy * sine),
            y: center.y + CGFloat(dx * sine + dy * cosine)
        )
        guard transformed.x.isFinite, transformed.y.isFinite else { return nil }
        result = result.union(CGRect(origin: transformed, size: .zero))
    }
    return result
}

private func previewBitmapDimensions(for bounds: CGRect) -> (width: Int, height: Int)? {
    let rawWidth = ceil(bounds.width * previewScale)
    let rawHeight = ceil(bounds.height * previewScale)
    guard rawWidth.isFinite, rawHeight.isFinite,
          rawWidth > 0, rawHeight > 0,
          rawWidth <= CGFloat(maxPreviewDimension),
          rawHeight <= CGFloat(maxPreviewDimension) else {
        return nil
    }
    let width = max(Int(rawWidth), 64)
    let height = max(Int(rawHeight), 64)
    guard width <= maxPreviewPixelCount / height else { return nil }
    return (width, height)
}

/// Validate all user-controlled geometry before PaperKit or CGContext sees it.
/// The returned bounds are the same bounds used for native markup and preview output.
func validatedDrawingBounds(for spec: DrawingSpec) throws -> CGRect {
    guard spec.strokes.count <= maxDrawingStrokes else {
        throw drawingSpecError("drawing exceeds the \(maxDrawingStrokes)-stroke limit")
    }
    guard spec.shapes.count <= maxDrawingShapes else {
        throw drawingSpecError("drawing exceeds the \(maxDrawingShapes)-shape limit")
    }

    guard !spec.strokes.isEmpty || !spec.shapes.isEmpty else {
        throw drawingSpecError("drawing must contain at least one stroke or shape")
    }

    var pointCount = 0
    var bounds = CGRect(x: 0, y: 0, width: 800, height: 600)
    for stroke in spec.strokes {
        guard !stroke.points.isEmpty,
              supportedInkTypes.contains(stroke.inkType),
              stroke.width.isFinite, stroke.width > 0, stroke.width <= maxGeometryWidth,
              validUnitInterval(stroke.opacity), validColor(stroke.color) else {
            throw drawingSpecError("drawing contains non-finite or invalid stroke values")
        }
        let effectivePointCount = max(stroke.points.count, 2)
        guard pointCount <= maxDrawingPoints - effectivePointCount else {
            throw drawingSpecError("drawing exceeds the \(maxDrawingPoints)-point limit")
        }
        pointCount += effectivePointCount
        for point in stroke.points {
            guard point.x.isFinite, point.y.isFinite,
                  finiteOptional(point.width), validUnitInterval(point.opacity),
                  (point.width ?? stroke.width) > 0,
                  (point.width ?? stroke.width) <= maxGeometryWidth else {
                throw drawingSpecError("drawing contains non-finite or invalid point geometry")
            }
            let effectiveWidth = point.width ?? stroke.width
            let pointBounds = CGRect(
                x: point.x - effectiveWidth,
                y: point.y - effectiveWidth,
                width: effectiveWidth * 2,
                height: effectiveWidth * 2
            )
            guard pointBounds.origin.x.isFinite, pointBounds.origin.y.isFinite,
                  pointBounds.width.isFinite, pointBounds.height.isFinite else {
                throw drawingSpecError("drawing geometry is too large")
            }
            bounds = bounds.union(pointBounds)
        }
    }

    for shape in spec.shapes {
        guard shape.frame.count == 4 else {
            throw drawingSpecError("shape frame must contain exactly four numbers")
        }
        let x = shape.frame[0]
        let y = shape.frame[1]
        let width = shape.frame[2]
        let height = shape.frame[3]
        let dimensionsAreValid = shape.shape == "line"
            ? (width >= 0 && height >= 0 && (width > 0 || height > 0))
            : (width > 0 && height > 0)
        guard x.isFinite, y.isFinite, width.isFinite, height.isFinite,
              dimensionsAreValid,
              finiteOptional(shape.rotation), validUnitInterval(shape.opacity),
              finiteOptional(shape.cornerRadius), finiteOptional(shape.innerRadius),
              finiteOptional(shape.lineWidth),
              (shape.lineWidth ?? 1) > 0,
              (shape.lineWidth ?? 1) <= maxGeometryWidth,
              validColor(shape.fillColor), validColor(shape.strokeColor) else {
            throw drawingSpecError("drawing contains non-finite or invalid shape geometry")
        }
        if let innerRadius = shape.innerRadius, !(0...1).contains(innerRadius) {
            throw drawingSpecError("shape inner radius must be between 0 and 1")
        }
        if let cornerRadius = shape.cornerRadius,
           (cornerRadius < 0 || cornerRadius > maxGeometryWidth) {
            throw drawingSpecError("shape corner radius is outside the supported range")
        }
        if let sides = shape.sides, !(3...maxShapeVertices).contains(sides) {
            throw drawingSpecError("shape sides must be between 3 and \(maxShapeVertices)")
        }
        if let starPoints = shape.starPoints, !(3...maxShapeVertices).contains(starPoints) {
            throw drawingSpecError("star points must be between 3 and \(maxShapeVertices)")
        }
        for line in [shape.lineStart, shape.lineEnd].compactMap({ $0 }) {
            guard line.count == 2, line.allSatisfy(\.isFinite) else {
                throw drawingSpecError("shape line endpoints must contain two finite numbers")
            }
        }
        try validateShapeSemantics(shape)
        let shapeLineWidth = shape.lineWidth ?? 1
        var rawShapeBounds = CGRect(x: x, y: y, width: max(width, 1), height: max(height, 1))
        if shape.shape == "line", let start = shape.lineStart, let end = shape.lineEnd {
            let minX = min(start[0], end[0])
            let minY = min(start[1], end[1])
            rawShapeBounds = CGRect(
                x: minX,
                y: minY,
                width: max(abs(end[0] - start[0]), 1),
                height: max(abs(end[1] - start[1]), 1)
            )
        }
        let shapeCenter = CGPoint(x: x + width / 2, y: y + height / 2)
        let markerExtent: Double
        if shape.shape == "line",
           shape.startLineMarker == "arrow" || shape.endLineMarker == "arrow" {
            markerExtent = max(8, shapeLineWidth * 4)
        } else {
            markerExtent = 0
        }
        rawShapeBounds = rawShapeBounds.insetBy(dx: -markerExtent, dy: -markerExtent)
        guard let rotatedShapeBounds = rotatedBounds(
            rawShapeBounds,
            angle: shape.rotation ?? 0,
            around: shape.shape == "line" ? shapeCenter : nil
        ) else {
            throw drawingSpecError("drawing contains non-finite or invalid shape rotation")
        }
        let shapeBounds = rotatedShapeBounds.insetBy(
            dx: -shapeLineWidth,
            dy: -shapeLineWidth
        )
        guard shapeBounds.maxX.isFinite, shapeBounds.maxY.isFinite else {
            throw drawingSpecError("drawing geometry is too large")
        }
        bounds = bounds.union(shapeBounds)
    }

    bounds = bounds.insetBy(dx: -24, dy: -24)
    guard bounds.origin.x.isFinite, bounds.origin.y.isFinite,
          previewBitmapDimensions(for: bounds) != nil else {
        throw drawingSpecError("drawing preview exceeds the \(maxPreviewDimension)-pixel axis or \(maxPreviewPixelCount)-pixel limit")
    }
    return bounds
}

struct OutputPayload: Codable {
    var status: String
    var code: String?
    var message: String?
    var pkDrawingData: String?
    var previewPNG: String?
    var bounds: [String: Double]?
    var strokeCount: Int?
    var pointCount: Int?
    var shapeCount: Int?
    var shapePersistence: String?
    var warnings: [String]?
}

private struct SelfTestPayload: Codable {
    var status: String
    var selfTest: Bool
}

private func emitSelfTest(_ payload: SelfTestPayload) {
    let encoder = JSONEncoder()
    guard let data = try? encoder.encode(payload),
          let line = String(data: data, encoding: .utf8) else {
        print("{\"status\":\"error\",\"selfTest\":false}")
        return
    }
    print(line)
}

@available(macOS 27.0, *)
func nsColor(_ rgba: RGBA) -> NSColor {
    NSColor(srgbRed: CGFloat(rgba.red) / 255.0, green: CGFloat(rgba.green) / 255.0,
            blue: CGFloat(rgba.blue) / 255.0, alpha: CGFloat(rgba.alpha))
}

func inkTypeFromIdentifier(_ name: String) -> PKInkingTool.InkType {
    switch name {
    case "com.apple.ink.pencil": return .pencil
    case "com.apple.ink.marker": return .marker
    case "com.apple.ink.monoline": return .monoline
    case "com.apple.ink.fountainPen": return .fountainPen
    case "com.apple.ink.watercolor": return .watercolor
    case "com.apple.ink.crayon": return .crayon
    case "com.apple.ink.reed": return .reed
    default: return .pen
    }
}

func densifyLine(_ x1: Double, _ y1: Double, _ x2: Double, _ y2: Double, step: Double = 4.0) -> [PointSpec] {
    let dx = x2 - x1, dy = y2 - y1
    let dist = max(1.0, (dx * dx + dy * dy).squareRoot())
    let n = max(2, Int(ceil(dist / step)))
    return (0..<n).map { i in
        let t = Double(i) / Double(n - 1)
        return PointSpec(x: x1 + dx * t, y: y1 + dy * t, width: nil, opacity: nil)
    }
}

@available(macOS 27.0, *)
func pkStroke(from spec: StrokeSpec) -> PKStroke {
    let ink = PKInk(inkTypeFromIdentifier(spec.inkType), color: nsColor(spec.color))
    let ptOpacity = CGFloat(spec.opacity ?? spec.color.alpha)
    let now = Date()
    var cps: [PKStrokePoint] = []
    let count = spec.points.count
    for (i, pt) in spec.points.enumerated() {
        let t = count > 1 ? Double(i) / Double(count - 1) : 0
        let w = CGFloat(pt.width ?? spec.width)
        let op = CGFloat(pt.opacity ?? ptOpacity)
        cps.append(PKStrokePoint(location: CGPoint(x: pt.x, y: pt.y), timeOffset: t, size: CGSize(width: w, height: w),
                                 opacity: op, force: 1, azimuth: 0, altitude: .pi / 2))
    }
    if cps.count == 1 { cps.append(cps[0]) }
    let path = PKStrokePath(controlPoints: cps, creationDate: now)
    return PKStroke(ink: ink, path: path)
}

@available(macOS 27.0, *)
private struct FallbackBudget {
    var strokes: Int
    var points: Int
}

@available(macOS 27.0, *)
private func shapeFallbackStrokes(_ spec: ShapeSpec, budget: inout FallbackBudget) throws -> [StrokeSpec] {
    let x = spec.frame[0], y = spec.frame[1], w = spec.frame[2], h = spec.frame[3]
    let strokeRGBA = spec.strokeColor ?? RGBA(red: 0, green: 0, blue: 0, alpha: 1)
    let lw = spec.lineWidth ?? 2
    let shapeOpacity = spec.opacity ?? 1
    let rotation = spec.rotation ?? 0
    let centerX = x + w / 2
    let centerY = y + h / 2
    var out: [StrokeSpec] = []

    func point(_ px: Double, _ py: Double) -> PointSpec {
        PointSpec(x: px, y: py, width: nil, opacity: nil)
    }

    func rotated(_ points: [PointSpec]) -> [PointSpec] {
        guard rotation != 0 else { return points }
        let cosine = cos(rotation)
        let sine = sin(rotation)
        return points.map { input in
            let dx = input.x - centerX
            let dy = input.y - centerY
            return PointSpec(
                x: centerX + dx * cosine - dy * sine,
                y: centerY + dx * sine + dy * cosine,
                width: input.width,
                opacity: input.opacity
            )
        }
    }

    func lineStroke(_ points: [PointSpec], color: RGBA, width: Double) -> StrokeSpec {
        StrokeSpec(
            inkType: "com.apple.ink.monoline",
            color: color,
            width: width,
            opacity: shapeOpacity,
            points: rotated(points)
        )
    }

    func appendStroke(_ stroke: StrokeSpec) throws {
        guard budget.strokes < maxDrawingStrokes else {
            throw drawingSpecError("drawing exceeds the \(maxDrawingStrokes)-stroke limit after shape fallback")
        }
        let effectivePointCount = max(stroke.points.count, 2)
        guard budget.points <= maxDrawingPoints - effectivePointCount else {
            throw drawingSpecError("drawing exceeds the \(maxDrawingPoints)-point limit after shape fallback")
        }
        budget.strokes += 1
        budget.points += effectivePointCount
        out.append(stroke)
    }

    func appendOutline(_ vertices: [PointSpec], color: RGBA, width: Double) throws {
        guard vertices.count >= 2 else { return }
        var sampled: [PointSpec] = []
        for index in vertices.indices {
            let first = vertices[index]
            let second = vertices[(index + 1) % vertices.count]
            // Repeating each corner at the next segment boundary prevents
            // PKStrokePath's interpolation from bowing long polygon edges.
            let segment = densifyLine(first.x, first.y, second.x, second.y, step: 4)
            guard segment.count <= maxDrawingPoints - budget.points - sampled.count else {
                throw drawingSpecError(
                    "drawing exceeds the \(maxDrawingPoints)-point limit after shape fallback"
                )
            }
            sampled.append(contentsOf: segment)
        }
        try appendStroke(lineStroke(sampled, color: color, width: width))
    }

    // PencilKit has no closed fill primitive. Horizontal monoline spans use the
    // even-odd rule, so concave stars, arrows, and speech bubbles remain filled
    // without creating an unbounded number of control points.
    func appendFill(_ vertices: [PointSpec], color: RGBA) throws {
        guard vertices.count >= 3 else { return }
        let minimumY = vertices.map(\.y).min() ?? 0
        let maximumY = vertices.map(\.y).max() ?? 0
        // PK monoline renders below roughly four logical points with visible
        // antialiasing gaps between adjacent spans, so fills use that minimum
        // regardless of the independent outline width.
        let fillWidth = max(4, lw)
        let step = max(0.75, fillWidth * 0.75)
        let verticalInset = min(fillWidth / 2, (maximumY - minimumY) / 2)
        var scanY = minimumY + verticalInset
        let lastScanY = maximumY - verticalInset
        while scanY <= lastScanY {
            var intersections: [Double] = []
            for index in vertices.indices {
                let first = vertices[index]
                let second = vertices[(index + 1) % vertices.count]
                let crosses = (first.y <= scanY && second.y > scanY)
                    || (second.y <= scanY && first.y > scanY)
                if crosses {
                    let fraction = (scanY - first.y) / (second.y - first.y)
                    intersections.append(first.x + (second.x - first.x) * fraction)
                }
            }
            intersections.sort()
            var index = 0
            while index + 1 < intersections.count {
                let start = intersections[index]
                let end = intersections[index + 1]
                let horizontalInset = min(fillWidth / 2, (end - start) / 2)
                let insetStart = start + horizontalInset
                let insetEnd = end - horizontalInset
                if insetEnd > insetStart {
                    try appendStroke(
                        lineStroke(
                            [point(insetStart, scanY), point(insetEnd, scanY)],
                            color: color,
                            width: fillWidth
                        )
                    )
                }
                index += 2
            }
            scanY += step
        }
    }

    func arc(
        centerX: Double,
        centerY: Double,
        radiusX: Double,
        radiusY: Double,
        start: Double,
        end: Double,
        segments: Int
    ) -> [PointSpec] {
        (0...segments).map { index in
            let fraction = Double(index) / Double(segments)
            let angle = start + (end - start) * fraction
            return point(
                centerX + cos(angle) * radiusX,
                centerY + sin(angle) * radiusY
            )
        }
    }

    func roundedRectangleVertices(radius requestedRadius: Double) -> [PointSpec] {
        let radius = min(requestedRadius, min(w, h) / 2)
        guard radius > 0 else {
            return [point(x, y), point(x + w, y), point(x + w, y + h), point(x, y + h)]
        }
        let quarterLength = Double.pi * radius / 2
        let segments = min(32, max(4, Int(ceil(quarterLength / 4))))
        return arc(
            centerX: x + radius, centerY: y + radius,
            radiusX: radius, radiusY: radius,
            start: .pi, end: .pi * 1.5, segments: segments
        ) + arc(
            centerX: x + w - radius, centerY: y + radius,
            radiusX: radius, radiusY: radius,
            start: -.pi / 2, end: 0, segments: segments
        ) + arc(
            centerX: x + w - radius, centerY: y + h - radius,
            radiusX: radius, radiusY: radius,
            start: 0, end: .pi / 2, segments: segments
        ) + arc(
            centerX: x + radius, centerY: y + h - radius,
            radiusX: radius, radiusY: radius,
            start: .pi / 2, end: .pi, segments: segments
        )
    }

    func ellipseVertices() -> [PointSpec] {
        let radiusX = w / 2
        let radiusY = h / 2
        let circumference = 2 * Double.pi * sqrt((radiusX * radiusX + radiusY * radiusY) / 2)
        let segments = min(maxShapeVertices, max(48, Int(ceil(circumference / 4))))
        return (0..<segments).map { index in
            let angle = Double(index) / Double(segments) * 2 * Double.pi
            return point(centerX + cos(angle) * radiusX, centerY + sin(angle) * radiusY)
        }
    }

    func regularPolygonVertices(sides: Int) -> [PointSpec] {
        (0..<sides).map { index in
            let angle = Double(index) / Double(sides) * 2 * Double.pi - Double.pi / 2
            return point(centerX + cos(angle) * w / 2, centerY + sin(angle) * h / 2)
        }
    }

    func starVertices(points: Int) -> [PointSpec] {
        let inner = spec.innerRadius ?? 0.4
        return (0..<(points * 2)).map { index in
            let angle = Double(index) / Double(points * 2) * 2 * Double.pi - Double.pi / 2
            let radius = index.isMultiple(of: 2) ? 1.0 : inner
            return point(
                centerX + cos(angle) * w / 2 * radius,
                centerY + sin(angle) * h / 2 * radius
            )
        }
    }

    func chatBubbleVertices() -> [PointSpec] {
        let bodyHeight = h * 0.78
        let bodyBottom = y + bodyHeight
        let radius = min(w, bodyHeight) * 0.14
        let quarterLength = Double.pi * radius / 2
        let segments = min(24, max(4, Int(ceil(quarterLength / 4))))
        return arc(
            centerX: x + radius, centerY: y + radius,
            radiusX: radius, radiusY: radius,
            start: .pi, end: .pi * 1.5, segments: segments
        ) + arc(
            centerX: x + w - radius, centerY: y + radius,
            radiusX: radius, radiusY: radius,
            start: -.pi / 2, end: 0, segments: segments
        ) + arc(
            centerX: x + w - radius, centerY: bodyBottom - radius,
            radiusX: radius, radiusY: radius,
            start: 0, end: .pi / 2, segments: segments
        ) + [
            point(x + w * 0.72, bodyBottom),
            point(x + w * 0.82, y + h),
            point(x + w * 0.52, bodyBottom),
        ] + arc(
            centerX: x + radius, centerY: bodyBottom - radius,
            radiusX: radius, radiusY: radius,
            start: .pi / 2, end: .pi, segments: segments
        )
    }

    func arrowShapeVertices() -> [PointSpec] {
        [
            point(x, y + h * 0.30),
            point(x + w * 0.58, y + h * 0.30),
            point(x + w * 0.58, y),
            point(x + w, y + h * 0.50),
            point(x + w * 0.58, y + h),
            point(x + w * 0.58, y + h * 0.70),
            point(x, y + h * 0.70),
        ]
    }

    func appendClosedShape(_ vertices: [PointSpec]) throws {
        if let fillColor = spec.fillColor {
            try appendFill(vertices, color: fillColor)
        }
        let outlineColor: RGBA?
        if let explicitColor = spec.strokeColor {
            outlineColor = explicitColor
        } else if let fillColor = spec.fillColor {
            // A same-color boundary hides monoline scanline caps without
            // inventing a visible outline when the shape is fill-only.
            outlineColor = fillColor
        } else {
            outlineColor = strokeRGBA
        }
        if let outlineColor {
            let outlineWidth = spec.strokeColor == nil && spec.fillColor != nil
                ? max(4, lw)
                : lw
            try appendOutline(vertices, color: outlineColor, width: outlineWidth)
        }
    }

    func appendArrowMarker(tip: PointSpec, toward: PointSpec) throws {
        let dx = toward.x - tip.x
        let dy = toward.y - tip.y
        let length = hypot(dx, dy)
        let markerLength = min(max(8, lw * 4), length * 0.35)
        let unitX = dx / length
        let unitY = dy / length
        let baseX = tip.x + unitX * markerLength
        let baseY = tip.y + unitY * markerLength
        let wing = markerLength * 0.55
        let firstWing = point(baseX - unitY * wing, baseY + unitX * wing)
        let secondWing = point(baseX + unitY * wing, baseY - unitX * wing)
        let markerPoints = densifyLine(firstWing.x, firstWing.y, tip.x, tip.y, step: 4)
            + densifyLine(tip.x, tip.y, secondWing.x, secondWing.y, step: 4)
        try appendStroke(lineStroke(markerPoints, color: strokeRGBA, width: lw))
    }

    switch spec.shape {
    case "rectangle", "roundedRectangle":
        let defaultRadius = spec.shape == "roundedRectangle" ? min(w, h) * 0.2 : 0
        try appendClosedShape(roundedRectangleVertices(radius: spec.cornerRadius ?? defaultRadius))
    case "ellipse":
        try appendClosedShape(ellipseVertices())
    case "line":
        let startValues = spec.lineStart ?? [x, y]
        let endValues = spec.lineEnd ?? [x + w, y + h]
        let start = point(startValues[0], startValues[1])
        let end = point(endValues[0], endValues[1])
        try appendStroke(lineStroke([start, end], color: strokeRGBA, width: lw))
        if spec.startLineMarker == "arrow" {
            try appendArrowMarker(tip: start, toward: end)
        }
        if spec.endLineMarker == "arrow" {
            try appendArrowMarker(tip: end, toward: start)
        }
    case "star":
        try appendClosedShape(starVertices(points: spec.starPoints ?? 5))
    case "regularPolygon":
        try appendClosedShape(regularPolygonVertices(sides: spec.sides ?? 6))
    case "chatBubble":
        try appendClosedShape(chatBubbleVertices())
    case "arrowShape":
        try appendClosedShape(arrowShapeVertices())
    default:
        preconditionFailure("validated shape type was not handled")
    }
    return out
}

@available(macOS 27.0, *)
func renderPreview(_ drawing: PKDrawing, bounds: CGRect) throws -> Data {
    guard let dimensions = previewBitmapDimensions(for: bounds) else {
        throw drawingSpecError("drawing preview exceeds the \(maxPreviewDimension)-pixel axis or \(maxPreviewPixelCount)-pixel limit")
    }
    let image = drawing.image(from: bounds, scale: previewScale)
    let bitmap = image.representations.compactMap { $0 as? NSBitmapImageRep }.first
        ?? image.tiffRepresentation.flatMap(NSBitmapImageRep.init(data:))
    guard let bitmap,
          bitmap.pixelsWide == dimensions.width,
          bitmap.pixelsHigh == dimensions.height else {
        throw NSError(domain: "notesctl", code: 1, userInfo: [NSLocalizedDescriptionKey: "PKDrawing preview dimensions did not match bounds"])
    }

    guard let opaqueBitmap = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: dimensions.width,
        pixelsHigh: dimensions.height,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ), let context = NSGraphicsContext(bitmapImageRep: opaqueBitmap) else {
        throw NSError(domain: "notesctl", code: 2, userInfo: [NSLocalizedDescriptionKey: "Preview bitmap allocation failed"])
    }
    let pixelRect = CGRect(x: 0, y: 0, width: dimensions.width, height: dimensions.height)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = context
    NSColor.white.setFill()
    pixelRect.fill()
    image.draw(in: pixelRect, from: .zero, operation: .sourceOver, fraction: 1)
    context.flushGraphics()
    NSGraphicsContext.restoreGraphicsState()

    guard let png = opaqueBitmap.representation(using: .png, properties: [:]) else {
        throw NSError(domain: "notesctl", code: 2, userInfo: [NSLocalizedDescriptionKey: "PNG encode failed"])
    }
    return png
}

@available(macOS 27.0, *)
func build(from spec: DrawingSpec) async throws -> OutputPayload {
    _ = try validatedDrawingBounds(for: spec)
    var warnings: [String] = []
    var allStrokes = spec.strokes
    var fallbackBudget = FallbackBudget(
        strokes: spec.strokes.count,
        points: spec.strokes.reduce(0) { $0 + max($1.points.count, 2) }
    )
    if !spec.shapes.isEmpty {
        warnings.append("Shapes were converted to PencilKit strokes for persistence.")
        for shape in spec.shapes {
            allStrokes.append(contentsOf: try shapeFallbackStrokes(shape, budget: &fallbackBudget))
        }
    }

    let persistedSpec = DrawingSpec(strokes: allStrokes, shapes: [])
    let bounds = try validatedDrawingBounds(for: persistedSpec)
    let pkStrokes = allStrokes.map { pkStroke(from: $0) }
    let pkDrawing = PKDrawing(strokes: pkStrokes)
    let pkDrawingData = pkDrawing.dataRepresentation()
    guard pkDrawingData.count <= maxPKDrawingBytes else {
        throw drawingSpecError("encoded PKDrawing exceeds the \(maxPKDrawingBytes)-byte limit")
    }
    let preview = try renderPreview(pkDrawing, bounds: bounds)
    guard preview.count <= maxPreviewBytes else {
        throw drawingSpecError("encoded preview exceeds the \(maxPreviewBytes)-byte limit")
    }

    return OutputPayload(
        status: "ok",
        code: nil,
        message: nil,
        pkDrawingData: pkDrawingData.base64EncodedString(),
        previewPNG: preview.base64EncodedString(),
        bounds: ["x": bounds.origin.x, "y": bounds.origin.y, "width": bounds.size.width, "height": bounds.size.height],
        strokeCount: allStrokes.count,
        pointCount: pkStrokes.reduce(0) { $0 + $1.path.count },
        shapeCount: spec.shapes.count,
        shapePersistence: spec.shapes.isEmpty ? "n/a" : "stroke-fallback",
        warnings: warnings.isEmpty ? nil : warnings
    )
}

func emit(_ payload: OutputPayload) {
    let enc = JSONEncoder()
    if let data = try? enc.encode(payload), let s = String(data: data, encoding: .utf8) {
        print(s)
    } else {
        print("{\"status\":\"error\",\"message\":\"encode failed\"}")
    }
}

private func failurePayload(code: String, message: String) -> OutputPayload {
    OutputPayload(
        status: "error",
        code: code,
        message: message,
        pkDrawingData: nil,
        previewPNG: nil,
        bounds: nil,
        strokeCount: nil,
        pointCount: nil,
        shapeCount: nil,
        shapePersistence: nil,
        warnings: nil
    )
}

private let maxRequestBytes = 8 * 1_024 * 1_024

private func readCappedStandardInput() -> Data? {
    let handle = FileHandle.standardInput
    var data = Data()
    while true {
        let chunk = handle.readData(ofLength: 65_536)
        if chunk.isEmpty { return data }
        if data.count + chunk.count > maxRequestBytes { return nil }
        data.append(chunk)
    }
}

func notesctlPaperKitCreateMain() async {
    guard #available(macOS 27.0, *) else {
        emit(failurePayload(code: "paperkit_unavailable", message: "macOS 27 PaperKit required"))
        return
    }
    if CommandLine.arguments == [CommandLine.arguments[0], "--self-test"] {
        do {
            let spec = DrawingSpec(
                strokes: [
                    StrokeSpec(
                        inkType: "com.apple.ink.monoline",
                        color: RGBA(red: 0, green: 0, blue: 0, alpha: 1),
                        width: 2,
                        opacity: 1,
                        points: [
                            PointSpec(x: 1, y: 1, width: nil, opacity: nil),
                            PointSpec(x: 2, y: 2, width: nil, opacity: nil),
                        ]
                    )
                ],
                shapes: []
            )
            let result = try await build(from: spec)
            let passed = result.status == "ok"
                && result.pkDrawingData?.isEmpty == false
                && result.previewPNG?.isEmpty == false
            emitSelfTest(SelfTestPayload(status: passed ? "ok" : "error", selfTest: passed))
        } catch {
            emitSelfTest(SelfTestPayload(status: "error", selfTest: false))
        }
        return
    }
    guard let inputData = readCappedStandardInput() else {
        emit(failurePayload(code: "invalid_drawing", message: "input exceeds 8 MiB limit"))
        return
    }
    guard let payload = try? JSONDecoder().decode(InputPayload.self, from: inputData) else {
        emit(failurePayload(code: "invalid_drawing", message: "invalid JSON input"))
        return
    }

    do {
        guard let spec = payload.drawing else {
            emit(failurePayload(code: "invalid_drawing", message: "drawing required"))
            return
        }
        let out = try await build(from: spec)
        emit(out)
    } catch let error as DrawingSpecLimitError {
        emit(failurePayload(code: "invalid_drawing", message: error.localizedDescription))
    } catch {
        emit(failurePayload(code: "paperkit_render_failed", message: "PaperKit could not render the drawing"))
    }
}

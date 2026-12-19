import AppKit
import CoreData
import CoreGraphics
import Foundation
import PaperKit
import PencilKit

private let maxRequestBytes = 1_048_576
private let maxDecodedElements = 10_000
private let maxStrokePoints = 100_000
private let maxTotalStrokePoints = 250_000
private let maxFallbackPDFBytes = 16 * 1_024 * 1_024
private let maxPDFOperators = 100_000
private let maxPDFPathPoints = 100_000
private let maxPDFPointsPerPath = 10_000
private let maxPDFShapes = 10_000
private let maxPDFSVGBytes = 4 * 1_024 * 1_024
private let maxShapeTextBytes = 256 * 1_024
private let maxShapeSVGBytes = 1 * 1_024 * 1_024

// MARK: - NotesShared runtime bridge (ObjC helpers via dlopen)

private final class NotesBridge: NSObject {}

private enum NotesRuntime {
    static func load() {
        _ = dlopen("/System/Library/PrivateFrameworks/NotesShared.framework/NotesShared", RTLD_NOW)
        _ = dlopen("/System/Library/PrivateFrameworks/Coherence.framework/Coherence", RTLD_NOW)
    }

    static func classNamed(_ name: String) -> NSObject.Type? {
        NSClassFromString(name) as? NSObject.Type
    }

    static func callClass1(_ cls: NSObject.Type, _ selector: String, _ arg: AnyObject) -> AnyObject? {
        let sel = NSSelectorFromString(selector)
        guard cls.responds(to: sel) else { return nil }
        let result = cls.perform(sel, with: arg)
        return result?.takeUnretainedValue()
    }

    static func callInstance0(_ obj: NSObject, _ selector: String) -> AnyObject? {
        let sel = NSSelectorFromString(selector)
        guard obj.responds(to: sel) else { return nil }
        let result = obj.perform(sel)
        return result?.takeUnretainedValue()
    }

    static func allocInit(_ cls: NSObject.Type, _ initSel: String, _ arg: AnyObject) -> NSObject? {
        guard let raw = cls.perform(NSSelectorFromString("alloc"))?.takeUnretainedValue() as? NSObject else { return nil }
        let sel = NSSelectorFromString(initSel)
        guard raw.responds(to: sel) else { return nil }
        return raw.perform(sel, with: arg)?.takeUnretainedValue() as? NSObject
    }
}

// MARK: - Coherence / PaperKit internal entry points (linker symbols)

@_silgen_name("$s9Coherence17CRDataStoreBundleC8PaperKitAD0E0VRszrlE04readE0_3urlAA7CapsuleVyAFGAA9CRContextC_10Foundation3URLVtKFZ")
private func coherenceReadPaperBundle(_ context: NSObject, _ url: URL) throws -> Any

@_silgen_name("$s8PaperKit0A6MarkupV5modelAC9Coherence7CapsuleVyAA0A0VG_tcfC")
private func paperMarkupFromModel(_ capsule: Any) -> PaperMarkup

// MARK: - JSON IO

private struct DecodeRequest: Decodable {
    let action: String
    let bundlePath: String?
    let storePath: String?
    let attachmentId: String?
    let output: String?
}

private struct SelfTestResponse: Encodable {
    let status: String
    let selfTest: Bool
}

private struct RGBA: Encodable {
    let r: Double
    let g: Double
    let b: Double
    let a: Double
}

private struct PointJSON: Encodable {
    let x: Double
    let y: Double
    let size: Double
    let opacity: Double
    let force: Double?
    let azimuth: Double?
    let altitude: Double?
}

private struct StrokeJSON: Encodable {
    let type: String = "stroke"
    let ink: String
    let color: [Double]
    let width: Double
    let points: [PointJSON]
    let transform: [Double]?
}

private struct ShapeJSON: Encodable {
    let type: String = "shape"
    let shape: String
    let params: [String: AnyCodable]
    let frame: [Double]
    let rotation: Double
    let fill: [Double]?
    let stroke: [Double]?
    let lineWidth: Double
    let opacity: Double
    let text: String
    let startLineMarker: String?
    let endLineMarker: String?
    let svgPath: String?
}

private struct ElementJSON: Encodable {
    let type: String
    let ink: String?
    let color: [Double]?
    let width: Double?
    let points: [PointJSON]?
    let transform: [Double]?
    let shape: String?
    let params: [String: AnyCodable]?
    let frame: [Double]?
    let rotation: Double?
    let fill: [Double]?
    let stroke: [Double]?
    let lineWidth: Double?
    let opacity: Double?
    let text: String?
    let startLineMarker: String?
    let endLineMarker: String?
    let svgPath: String?
    let source: String?
}

private struct DecodeResponse: Encodable {
    let status: String
    let decodePath: String
    let vectorDecode: String
    let attachmentIdentifier: String?
    let bundlePath: String?
    let bounds: [Double]?
    let elementCount: Int
    let strokeCount: Int
    let shapeCount: Int
    let elements: [ElementJSON]
    let inks: [String]
    let svg: String?
    let pngBase64: String?
    let pdfBase64: String?
    let pdfVector: Bool?
    let message: String?
}

private struct AnyCodable: Encodable {
    private let value: Any

    init(_ value: Any) {
        self.value = value
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch value {
        case let v as String:
            try container.encode(v)
        case let v as Int:
            try container.encode(v)
        case let v as Double:
            try container.encode(v)
        case let v as Bool:
            try container.encode(v)
        case let v as [Double]:
            try container.encode(v)
        case let v as [String: Any]:
            try container.encode(v.mapValues { AnyCodable($0) })
        default:
            try container.encode(String(describing: value))
        }
    }
}

// MARK: - Core Data bootstrap

private func resolveStorePath(_ override: String?) -> URL {
    if let override, !override.isEmpty {
        return URL(fileURLWithPath: NSString(string: override).expandingTildeInPath)
    }
    let env = ProcessInfo.processInfo.environment
    if let path = env["NOTESCTL_PRIVATE_STORE"] ?? env["NOTESCTL_STORE_PATH"], !path.isEmpty {
        return URL(fileURLWithPath: NSString(string: path).expandingTildeInPath)
    }
    return liveStoreURL()
}

private func liveStoreURL() -> URL {
    FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Group Containers/group.com.apple.notes/NoteStore.sqlite")
}

// A copied Notes store keeps its Paper bundles and fallback images beside it,
// under Accounts/<account>/. NotesShared finds those folders from the live
// Notes container, so for a copy this points ICAccount's folders at the copy,
// as notesctl-private does when it writes one. Otherwise the decoder reads the
// live library's drawing, or none at all.
private func redirectAccountFolders(toCopyAt storeURL: URL) {
    let live = liveStoreURL().resolvingSymlinksInPath().standardizedFileURL
    guard storeURL.resolvingSymlinksInPath().standardizedFileURL != live,
          let account = NSClassFromString("ICAccount") else { return }
    let accounts = storeURL.deletingLastPathComponent().appendingPathComponent("Accounts", isDirectory: true)
    let folders = [
        ("accountFilesDirectoryURL", ""), ("systemPaperDirectoryURL", "Paper"),
        ("systemPaperBundlesDirectoryURL", "Paper/Bundles"), ("fallbackImageDirectoryURL", "FallbackImages"),
    ]
    for (selector, suffix) in folders {
        guard let method = class_getInstanceMethod(account, NSSelectorFromString(selector)) else { continue }
        let folder: @convention(block) (NSObject) -> NSURL = { object in
            // An identifier that is not one plain path component resolves nowhere.
            guard let identifier = object.value(forKey: "identifier") as? String,
                  !identifier.isEmpty, identifier != ".", identifier != "..", !identifier.contains("/") else {
                return accounts as NSURL
            }
            let root = accounts.appendingPathComponent(identifier, isDirectory: true)
            return (suffix.isEmpty ? root : root.appendingPathComponent(suffix, isDirectory: true)) as NSURL
        }
        method_setImplementation(method, imp_implementationWithBlock(folder))
    }
}

private func notesManagedObjectModel() -> NSManagedObjectModel? {
    let momURL = URL(fileURLWithPath: "/System/Library/PrivateFrameworks/NotesShared.framework/Resources/NoteData.mom")
    return NSManagedObjectModel(contentsOf: momURL)
}

private func buildReadOnlyContext(storeURL: URL) throws -> NSManagedObjectContext {
    guard let model = notesManagedObjectModel() else {
        throw NSError(domain: "notesctl-paperkit-decode", code: 2, userInfo: [NSLocalizedDescriptionKey: "Could not load NoteData.mom"])
    }
    guard FileManager.default.fileExists(atPath: storeURL.path) else {
        throw NSError(domain: "notesctl-paperkit-decode", code: 3, userInfo: [NSLocalizedDescriptionKey: "Store not found: \(storeURL.path)"])
    }
    let psc = NSPersistentStoreCoordinator(managedObjectModel: model)
    try psc.addPersistentStore(
        ofType: NSSQLiteStoreType,
        configurationName: nil,
        at: storeURL,
        options: [NSReadOnlyPersistentStoreOption: true]
    )
    let moc = NSManagedObjectContext(concurrencyType: .mainQueueConcurrencyType)
    moc.persistentStoreCoordinator = psc
    return moc
}

private func fetchAttachment(moc: NSManagedObjectContext, identifier: String) throws -> NSManagedObject {
    let req = NSFetchRequest<NSManagedObject>(entityName: "ICCloudSyncingObject")
    req.predicate = NSPredicate(format: "identifier == %@", identifier)
    req.fetchLimit = 1
    guard let row = try moc.fetch(req).first else {
        throw NSError(domain: "notesctl-paperkit-decode", code: 4, userInfo: [NSLocalizedDescriptionKey: "Attachment not found: \(identifier)"])
    }
    return row
}

// MARK: - Color / geometry helpers

private func rgbaArray(from color: NSColor) -> [Double] {
    let c = color.usingColorSpace(.sRGB) ?? color
    return [
        Double(c.redComponent),
        Double(c.greenComponent),
        Double(c.blueComponent),
        Double(c.alphaComponent),
    ]
}

private func rgbaArray(from cgColor: CGColor?) -> [Double]? {
    guard let cgColor, let ns = NSColor(cgColor: cgColor) else { return nil }
    return rgbaArray(from: ns)
}

private func inkName(_ raw: String) -> String {
    if raw.hasPrefix("com.apple.ink.") {
        return String(raw.dropFirst("com.apple.ink.".count))
    }
    return raw
}

private func rectArray(_ rect: CGRect) -> [Double] {
    [Double(rect.origin.x), Double(rect.origin.y), Double(rect.width), Double(rect.height)]
}

private func affineArray(_ t: CGAffineTransform) -> [Double] {
    [Double(t.a), Double(t.b), Double(t.c), Double(t.d), Double(t.tx), Double(t.ty)]
}

private func lineMarkerName(_ marker: ShapeMarkup.LineMarker) -> String {
    switch marker {
    case .none: return "none"
    case .arrow: return "arrow"
    @unknown default: return "none"
    }
}

private func shapeDescription(_ shape: ShapeMarkup.Shape) -> (name: String, params: [String: Any]) {
    switch shape {
    case .rectangle(let rect):
        return ("rectangle", ["cornerRadius": Double(rect.cornerRadius ?? 0)])
    case .ellipse:
        return ("ellipse", [:])
    case .line(let line):
        return (
            "line",
            [
                "start": [Double(line.start.x), Double(line.start.y)],
                "control": line.control.map { [Double($0.x), Double($0.y)] } as Any,
                "end": [Double(line.end.x), Double(line.end.y)],
            ]
        )
    case .chatBubble(let bubble):
        return (
            "chatBubble",
            [
                "tailLocation": [Double(bubble.tailLocation.x), Double(bubble.tailLocation.y)],
                "tailAngle": Double(bubble.tailAngle),
            ]
        )
    case .regularPolygon(let poly):
        return ("regularPolygon", ["sides": poly.sides])
    case .star(let star):
        return ("star", ["points": star.points, "innerRadius": Double(star.innerRadius)])
    case .arrowShape(let arrow):
        return ("arrowShape", ["cornerPoint": [Double(arrow.cornerPoint.x), Double(arrow.cornerPoint.y)]])
    @unknown default:
        return ("unknown", [:])
    }
}

private func cgPathToSVG(_ path: CGPath) -> String {
    var d = ""
    var byteCount = 0
    var exceeded = false
    path.applyWithBlock { element in
        guard !exceeded else { return }
        let pts = element.pointee.points
        let segment: String
        switch element.pointee.type {
        case .moveToPoint:
            segment = String(format: "M %.4f %.4f ", pts[0].x, pts[0].y)
        case .addLineToPoint:
            segment = String(format: "L %.4f %.4f ", pts[0].x, pts[0].y)
        case .addQuadCurveToPoint:
            segment = String(format: "Q %.4f %.4f %.4f %.4f ", pts[0].x, pts[0].y, pts[1].x, pts[1].y)
        case .addCurveToPoint:
            segment = String(format: "C %.4f %.4f %.4f %.4f %.4f %.4f ", pts[0].x, pts[0].y, pts[1].x, pts[1].y, pts[2].x, pts[2].y)
        case .closeSubpath:
            segment = "Z "
        @unknown default:
            return
        }
        let lower = segment.lowercased()
        let segmentBytes = segment.utf8.count
        guard !lower.contains("nan"), !lower.contains("inf"),
              segmentBytes <= maxShapeSVGBytes - byteCount else {
            exceeded = true
            d.removeAll(keepingCapacity: false)
            return
        }
        byteCount += segmentBytes
        d.append(segment)
    }
    return exceeded ? "" : d.trimmingCharacters(in: .whitespaces)
}

// MARK: - Decode paths

private enum DecodePath: String {
    case notesSharedDrawingsHelper = "ICSystemPaperDrawingsHelper.drawingsForAttachment"
    case coherenceReadPaper = "Coherence.CRDataStoreBundle.readPaper + PaperMarkup(model:)"
    case notesSharedFallbackPDF = "ICAttachmentPaperBundleModel.generateFallbackPDFDataForAttachment"
    case strokesOnlyMarkup = "PaperMarkup.append(PKDrawing) strokes-only fallback"
}

private enum ElementSource: String {
    case semantic = "semantic"
    case pdfVector = "pdf-vector"
}

private func drawingsFromAttachment(_ attachment: NSManagedObject) -> [PKDrawing] {
    guard let helper = NotesRuntime.classNamed("ICSystemPaperDrawingsHelper") else { return [] }
    guard let value = NotesRuntime.callClass1(helper, "drawingsForAttachment:", attachment) else { return [] }
    if let drawings = value as? [PKDrawing] {
        return drawings
    }
    if let drawing = value as? PKDrawing {
        return [drawing]
    }
    if let array = value as? NSArray {
        return array.compactMap { $0 as? PKDrawing }
    }
    return []
}

// MARK: - NotesShared fallback PDF (vector path when available)

private func generateFallbackPDF(attachment: NSManagedObject) -> Data? {
    if let bundleModel = NotesRuntime.classNamed("ICAttachmentPaperBundleModel"),
       let data = NotesRuntime.callClass1(bundleModel, "generateFallbackPDFDataForAttachment:", attachment) as? Data,
       !data.isEmpty {
        return data.count <= maxFallbackPDFBytes ? data : nil
    }
    if let docClass = NotesRuntime.classNamed("_TtC11NotesShared21ICSystemPaperDocument"),
       let doc = NotesRuntime.allocInit(docClass, "initWithPaperAttachment:", attachment),
       let data = NotesRuntime.callInstance0(doc, "toFallbackPDFData") as? Data,
       !data.isEmpty {
        return data.count <= maxFallbackPDFBytes ? data : nil
    }
    return nil
}

private func countOccurrences(of needle: String, in text: String, limit: Int) -> Int {
    guard !needle.isEmpty, limit > 0 else { return 0 }
    var count = 0
    var lowerBound = text.startIndex
    while count < limit, lowerBound < text.endIndex,
          let range = text.range(of: needle, range: lowerBound..<text.endIndex) {
        count += 1
        lowerBound = range.upperBound
    }
    return count
}

private func pdfLooksVector(_ data: Data) -> Bool {
    guard data.count <= maxFallbackPDFBytes else { return false }
    let text = String(decoding: data, as: UTF8.self)
    let images = countOccurrences(of: "/Image", in: text, limit: maxPDFOperators)
    var pathOps = 0
    for token in [
        " m\n", " l\n", " c\n", " re\n", " f\n", " F\n", " f*\n", " S\n", " s\n",
        " B\n", " B*\n", " b\n", " b*\n", " rg\n", " RG\n",
    ] {
        pathOps += countOccurrences(of: token, in: text, limit: maxPDFOperators - pathOps)
        if pathOps >= maxPDFOperators { break }
    }
    return pathOps > images && pathOps >= 4
}

private final class PDFParseContext {
    var currentPath: [CGPoint] = []
    var currentPathParts: [String] = []
    var currentSubpathStart: CGPoint?
    var currentSubpathClosed = false
    var exactRect: CGRect?
    var paths: [(d: String, frame: CGRect, stroke: [Double]?, fill: [Double]?, lineWidth: Double, closed: Bool)] = []
    var strokeRGBA: [Double] = [0, 0, 0, 1]
    var fillRGBA: [Double] = [0, 0, 0, 1]
    var lineWidth: Double = 1
    var rects: [(CGRect, stroke: [Double]?, fill: [Double]?, lineWidth: Double)] = []
    var operatorCount = 0
    var pointCount = 0
    var svgBytes = 0
    var exhausted = false
    var unsupportedGeometry = false

    private func stop(_ scanner: CGPDFScannerRef) -> Bool {
        exhausted = true
        discardPath(keepingCapacity: false)
        CGPDFScannerStop(scanner)
        return false
    }

    func beginOperator(_ scanner: CGPDFScannerRef) -> Bool {
        guard !exhausted, operatorCount < maxPDFOperators else { return stop(scanner) }
        operatorCount += 1
        return true
    }

    func rejectUnsupportedGeometry(_ scanner: CGPDFScannerRef) {
        unsupportedGeometry = true
        discardPath(keepingCapacity: false)
        CGPDFScannerStop(scanner)
    }

    private func appendPathPoints(_ points: [CGPoint], scanner: CGPDFScannerRef) -> Bool {
        guard pointCount <= maxPDFPathPoints - points.count,
              currentPath.count <= maxPDFPointsPerPath - points.count else {
            return stop(scanner)
        }
        pointCount += points.count
        currentPath.append(contentsOf: points)
        return true
    }

    private func validPoint(_ point: CGPoint) -> Bool {
        guard point.x.isFinite, point.y.isFinite,
              abs(point.x) <= 1_000_000, abs(point.y) <= 1_000_000 else {
            return false
        }
        return true
    }

    func beginSubpath(_ point: CGPoint, scanner: CGPDFScannerRef) -> Bool {
        guard validPoint(point) else { return true }
        guard appendPathPoints([point], scanner: scanner) else { return false }
        currentPathParts.append(String(format: "M %.3f %.3f ", point.x, point.y))
        currentSubpathStart = point
        currentSubpathClosed = false
        exactRect = nil
        return true
    }

    func appendLine(_ point: CGPoint, scanner: CGPDFScannerRef) -> Bool {
        guard currentSubpathStart != nil, validPoint(point) else { return true }
        guard appendPathPoints([point], scanner: scanner) else { return false }
        currentPathParts.append(String(format: "L %.3f %.3f ", point.x, point.y))
        currentSubpathClosed = false
        exactRect = nil
        return true
    }

    func appendRect(_ rawRect: CGRect, scanner: CGPDFScannerRef) -> Bool {
        let rect = rawRect.standardized
        guard rect.origin.x.isFinite, rect.origin.y.isFinite,
              rect.width.isFinite, rect.height.isFinite,
              abs(rect.origin.x) <= 1_000_000, abs(rect.origin.y) <= 1_000_000,
              abs(rect.width) <= 1_000_000, abs(rect.height) <= 1_000_000 else {
            return true
        }
        let points = [
            CGPoint(x: rect.minX, y: rect.minY),
            CGPoint(x: rect.maxX, y: rect.minY),
            CGPoint(x: rect.maxX, y: rect.maxY),
            CGPoint(x: rect.minX, y: rect.maxY),
        ]
        guard points.allSatisfy(validPoint) else { return true }
        guard appendPathPoints(points, scanner: scanner) else { return false }
        let wasEmpty = currentPathParts.isEmpty
        currentPathParts.append(String(format: "M %.3f %.3f ", points[0].x, points[0].y))
        for point in points.dropFirst() {
            currentPathParts.append(String(format: "L %.3f %.3f ", point.x, point.y))
        }
        currentPathParts.append("Z ")
        currentSubpathStart = points[0]
        currentSubpathClosed = true
        exactRect = wasEmpty ? rect : nil
        return true
    }

    func closeCurrentSubpath() {
        guard currentSubpathStart != nil, !currentSubpathClosed else { return }
        currentPathParts.append("Z ")
        currentSubpathClosed = true
        exactRect = nil
    }

    func discardPath(keepingCapacity: Bool = true) {
        currentPath.removeAll(keepingCapacity: keepingCapacity)
        currentPathParts.removeAll(keepingCapacity: keepingCapacity)
        currentSubpathStart = nil
        currentSubpathClosed = false
        exactRect = nil
    }

    func paintPath(close: Bool, fill: Bool, stroke: Bool, scanner: CGPDFScannerRef) -> Bool {
        guard !currentPathParts.isEmpty else { return true }
        if close { closeCurrentSubpath() }
        guard fill || stroke else {
            discardPath()
            return true
        }
        guard rects.count + paths.count < maxPDFShapes else { return stop(scanner) }
        let strokeColor = stroke ? strokeRGBA : nil
        let fillColor = fill ? fillRGBA : nil
        if let rect = exactRect {
            rects.append((rect, strokeColor, fillColor, lineWidth))
        } else {
            let d = currentPathParts.joined().trimmingCharacters(in: .whitespaces)
            let pathBytes = d.utf8.count
            guard pathBytes <= maxPDFSVGBytes - svgBytes else { return stop(scanner) }
            var minX = currentPath[0].x
            var maxX = minX
            var minY = currentPath[0].y
            var maxY = minY
            for point in currentPath.dropFirst() {
                minX = min(minX, point.x)
                maxX = max(maxX, point.x)
                minY = min(minY, point.y)
                maxY = max(maxY, point.y)
            }
            svgBytes += pathBytes
            paths.append((
                d,
                CGRect(x: minX, y: minY, width: maxX - minX, height: maxY - minY),
                strokeColor,
                fillColor,
                lineWidth,
                currentSubpathClosed
            ))
        }
        discardPath()
        return true
    }
}

private func shapesFromPDF(_ data: Data) -> [ShapeJSON] {
    guard data.count <= maxFallbackPDFBytes, pdfLooksVector(data),
          let provider = CGDataProvider(data: data as CFData),
          let doc = CGPDFDocument(provider),
          let page = doc.page(at: 1) else { return [] }

    let ctx = PDFParseContext()
    let table = CGPDFOperatorTableCreate()!
    let info = Unmanaged.passUnretained(ctx).toOpaque()

    let moveCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        // Operands are `x y m`; the scanner pops the last one first.
        var x: CGPDFReal = 0, y: CGPDFReal = 0
        guard CGPDFScannerPopNumber(scanner, &y), CGPDFScannerPopNumber(scanner, &x) else { return }
        _ = ctx.beginSubpath(CGPoint(x: x, y: y), scanner: scanner)
    }
    let lineCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        // Operands are `x y l`; the scanner pops the last one first.
        var x: CGPDFReal = 0, y: CGPDFReal = 0
        guard CGPDFScannerPopNumber(scanner, &y), CGPDFScannerPopNumber(scanner, &x) else { return }
        _ = ctx.appendLine(CGPoint(x: x, y: y), scanner: scanner)
    }
    let rectCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        var x: CGPDFReal = 0, y: CGPDFReal = 0, w: CGPDFReal = 0, h: CGPDFReal = 0
        guard CGPDFScannerPopNumber(scanner, &h), CGPDFScannerPopNumber(scanner, &w),
              CGPDFScannerPopNumber(scanner, &y), CGPDFScannerPopNumber(scanner, &x) else { return }
        _ = ctx.appendRect(CGRect(x: x, y: y, width: w, height: h), scanner: scanner)
    }
    let fillRGBCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        var b: CGPDFReal = 0, g: CGPDFReal = 0, r: CGPDFReal = 0
        guard CGPDFScannerPopNumber(scanner, &b), CGPDFScannerPopNumber(scanner, &g),
              CGPDFScannerPopNumber(scanner, &r) else { return }
        let values = [Double(r), Double(g), Double(b)]
        if values.allSatisfy({ $0.isFinite && (0...1).contains($0) }) {
            ctx.fillRGBA = values + [1]
        }
    }
    let strokeRGBCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        var b: CGPDFReal = 0, g: CGPDFReal = 0, r: CGPDFReal = 0
        guard CGPDFScannerPopNumber(scanner, &b), CGPDFScannerPopNumber(scanner, &g),
              CGPDFScannerPopNumber(scanner, &r) else { return }
        let values = [Double(r), Double(g), Double(b)]
        if values.allSatisfy({ $0.isFinite && (0...1).contains($0) }) {
            ctx.strokeRGBA = values + [1]
        }
    }
    let widthCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        var lw: CGPDFReal = 0
        guard CGPDFScannerPopNumber(scanner, &lw) else { return }
        let value = Double(lw)
        if value.isFinite, value > 0, value <= 10_000 { ctx.lineWidth = value }
    }
    let fillCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        _ = ctx.paintPath(close: false, fill: true, stroke: false, scanner: scanner)
    }
    let strokeCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        _ = ctx.paintPath(close: false, fill: false, stroke: true, scanner: scanner)
    }
    let closeStrokeCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        _ = ctx.paintPath(close: true, fill: false, stroke: true, scanner: scanner)
    }
    let fillStrokeCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        _ = ctx.paintPath(close: false, fill: true, stroke: true, scanner: scanner)
    }
    let closeFillStrokeCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        _ = ctx.paintPath(close: true, fill: true, stroke: true, scanner: scanner)
    }
    let closePathCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        ctx.closeCurrentSubpath()
    }
    let discardPathCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        guard ctx.beginOperator(scanner) else { return }
        ctx.discardPath()
    }
    let unsupportedGeometryCallback: @convention(c) (CGPDFScannerRef, UnsafeMutableRawPointer?) -> Void = { scanner, info in
        guard let info else { return }
        let ctx = Unmanaged<PDFParseContext>.fromOpaque(info).takeUnretainedValue()
        ctx.rejectUnsupportedGeometry(scanner)
    }

    CGPDFOperatorTableSetCallback(table, "m", moveCallback)
    CGPDFOperatorTableSetCallback(table, "l", lineCallback)
    CGPDFOperatorTableSetCallback(table, "re", rectCallback)
    CGPDFOperatorTableSetCallback(table, "h", closePathCallback)
    CGPDFOperatorTableSetCallback(table, "rg", fillRGBCallback)
    CGPDFOperatorTableSetCallback(table, "RG", strokeRGBCallback)
    CGPDFOperatorTableSetCallback(table, "w", widthCallback)
    CGPDFOperatorTableSetCallback(table, "f", fillCallback)
    CGPDFOperatorTableSetCallback(table, "F", fillCallback)
    CGPDFOperatorTableSetCallback(table, "f*", fillCallback)
    CGPDFOperatorTableSetCallback(table, "S", strokeCallback)
    CGPDFOperatorTableSetCallback(table, "s", closeStrokeCallback)
    CGPDFOperatorTableSetCallback(table, "B", fillStrokeCallback)
    CGPDFOperatorTableSetCallback(table, "B*", fillStrokeCallback)
    CGPDFOperatorTableSetCallback(table, "b", closeFillStrokeCallback)
    CGPDFOperatorTableSetCallback(table, "b*", closeFillStrokeCallback)
    CGPDFOperatorTableSetCallback(table, "n", discardPathCallback)
    CGPDFOperatorTableSetCallback(table, "W", unsupportedGeometryCallback)
    CGPDFOperatorTableSetCallback(table, "W*", unsupportedGeometryCallback)
    CGPDFOperatorTableSetCallback(table, "cm", unsupportedGeometryCallback)
    CGPDFOperatorTableSetCallback(table, "c", unsupportedGeometryCallback)
    CGPDFOperatorTableSetCallback(table, "v", unsupportedGeometryCallback)
    CGPDFOperatorTableSetCallback(table, "y", unsupportedGeometryCallback)

    let stream = CGPDFContentStreamCreateWithPage(page)
    let scanner = CGPDFScannerCreate(stream, table, info)
    CGPDFScannerScan(scanner)
    CGPDFScannerRelease(scanner)
    CGPDFContentStreamRelease(stream)
    CGPDFOperatorTableRelease(table)

    guard !ctx.exhausted, !ctx.unsupportedGeometry else { return [] }

    var shapes: [ShapeJSON] = []
    for r in ctx.rects {
        if shapes.count >= maxPDFShapes { break }
        shapes.append(
            ShapeJSON(
                shape: "rectangle",
                params: ["source": AnyCodable(ElementSource.pdfVector.rawValue)],
                frame: rectArray(r.0),
                rotation: 0,
                fill: r.fill,
                stroke: r.stroke,
                lineWidth: r.lineWidth,
                opacity: 1,
                text: "",
                startLineMarker: nil,
                endLineMarker: nil,
                svgPath: cgPathToSVG(CGPath(rect: r.0, transform: nil))
            )
        )
    }
    for p in ctx.paths {
        if shapes.count >= maxPDFShapes { break }
        shapes.append(
            ShapeJSON(
                shape: "path",
                params: ["source": AnyCodable(ElementSource.pdfVector.rawValue), "svgPath": AnyCodable(p.d)],
                frame: rectArray(p.frame),
                rotation: 0,
                fill: p.fill,
                stroke: p.stroke,
                lineWidth: p.lineWidth,
                opacity: 1,
                text: "",
                startLineMarker: nil,
                endLineMarker: nil,
                svgPath: p.d
            )
        )
    }
    return shapes
}

private let pdfShapeDedupEdgeTolerance = 0.5

private func frameEdges(_ frame: [Double]?) -> [Double]? {
    guard let frame, frame.count == 4, frame.allSatisfy(\.isFinite) else { return nil }
    let x2 = frame[0] + frame[2]
    let y2 = frame[1] + frame[3]
    guard x2.isFinite, y2.isFinite else { return nil }
    return [min(frame[0], x2), min(frame[1], y2), max(frame[0], x2), max(frame[1], y2)]
}

private func pdfShapeDuplicatesAuthoritativeElement(_ shape: ShapeJSON, element: ElementJSON) -> Bool {
    guard element.type == "shape", element.shape == shape.shape,
          let left = frameEdges(element.frame), let right = frameEdges(shape.frame) else {
        return false
    }
    guard zip(left, right).allSatisfy({ abs($0.0 - $0.1) <= pdfShapeDedupEdgeTolerance }) else {
        return false
    }
    if shape.shape == "path" {
        return element.svgPath == shape.svgPath
    }
    return true
}

#if NOTESCTL_PDF_TESTING
func notesctlDecodePDFForTesting(_ data: Data) throws -> Data {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    return try encoder.encode(shapesFromPDF(data))
}
#endif

private func elementFromShapeJSON(_ s: ShapeJSON, source: String) -> ElementJSON {
    ElementJSON(
        type: s.type,
        ink: nil,
        color: nil,
        width: nil,
        points: nil,
        transform: nil,
        shape: s.shape,
        params: s.params,
        frame: s.frame,
        rotation: s.rotation,
        fill: s.fill,
        stroke: s.stroke,
        lineWidth: s.lineWidth,
        opacity: s.opacity,
        text: s.text,
        startLineMarker: s.startLineMarker,
        endLineMarker: s.endLineMarker,
        svgPath: s.svgPath,
        source: source
    )
}

private func markupFromDocumentCoherence(attachment: NSManagedObject, bundleURL: URL) -> (PaperMarkup, DecodePath)? {
    // NOTE: coherenceReadPaperBundle / paperMarkupFromModel crash when invoked via
    // @_silgen_name from an external swiftc binary (generic metadata / ABI). Verified
    // separately: canDisplayPaper works, but readPaper/paperBundle segfault. Shapes
    // require in-process Coherence module linkage (not available from plain swiftc).
    _ = attachment
    _ = bundleURL
    return nil
}

private func markupFromDrawings(_ drawings: [PKDrawing]) -> PaperMarkup? {
    // A Paper attachment can hold several drawings; keep the strokes of each.
    guard var bounds = drawings.first?.bounds else { return nil }
    for drawing in drawings.dropFirst() {
        bounds = bounds.union(drawing.bounds)
    }
    var markup = PaperMarkup(bounds: bounds)
    for drawing in drawings {
        markup.append(contentsOf: drawing)
    }
    return markup
}

private func strokeJSON(from stroke: PKStroke) -> StrokeJSON? {
    guard stroke.path.count <= maxStrokePoints else { return nil }
    let c = stroke.ink.color.usingColorSpace(.sRGB) ?? stroke.ink.color
    let color = rgbaArray(from: c)
    // Path locations are local to the stroke. Emit drawing coordinates, with
    // the stroke transform applied and an identity transform in the JSON, so
    // SVG, PNG, and Python consumers all place the stroke where Notes does.
    let transform = stroke.transform
    let widthScale = Double(abs(transform.a * transform.d - transform.b * transform.c)).squareRoot()
    guard color.allSatisfy(\.isFinite), affineArray(transform).allSatisfy(\.isFinite),
          widthScale.isFinite else { return nil }
    var points: [PointJSON] = []
    var widthSum = 0.0
    for i in 0..<stroke.path.count {
        let p = stroke.path[i]
        let location = p.location.applying(transform)
        let values = [
            Double(location.x), Double(location.y), Double(p.size.width) * widthScale,
            Double(p.opacity), Double(p.force), Double(p.azimuth), Double(p.altitude),
        ]
        guard values.allSatisfy(\.isFinite) else { return nil }
        widthSum += values[2]
        guard widthSum.isFinite else { return nil }
        points.append(
            PointJSON(
                x: values[0],
                y: values[1],
                size: values[2],
                opacity: values[3],
                force: values[4],
                azimuth: values[5],
                altitude: values[6]
            )
        )
    }
    let avgWidth = points.isEmpty ? 1.0 : widthSum / Double(points.count)
    return StrokeJSON(
        ink: inkName(stroke.ink.inkType.rawValue),
        color: color,
        width: avgWidth,
        points: points,
        transform: affineArray(.identity)
    )
}

private func shapeJSON(from shape: ShapeMarkup, includeSVGPath: Bool) -> ShapeJSON? {
    let desc = shapeDescription(shape.shape)
    var params: [String: AnyCodable] = [:]
    for (k, v) in desc.params { params[k] = AnyCodable(v) }
    let frame = rectArray(shape.frame)
    let rotation = Double(shape.rotation)
    let fill = rgbaArray(from: shape.fillColor)
    let stroke = rgbaArray(from: shape.strokeColor)
    let lineWidth = Double(shape.lineWidth)
    let opacity = Double(shape.opacity)
    let text = String(shape.attributedText.characters)
    guard frame.allSatisfy(\.isFinite), rotation.isFinite,
          fill?.allSatisfy(\.isFinite) ?? true,
          stroke?.allSatisfy(\.isFinite) ?? true,
          lineWidth.isFinite, opacity.isFinite,
          text.utf8.count <= maxShapeTextBytes else {
        return nil
    }
    let svgPath = includeSVGPath ? cgPathToSVG(shape.shape.path) : nil
    guard svgPath?.utf8.count ?? 0 <= maxShapeSVGBytes else { return nil }
    return ShapeJSON(
        shape: desc.name,
        params: params,
        frame: frame,
        rotation: rotation,
        fill: fill,
        stroke: stroke,
        lineWidth: lineWidth,
        opacity: opacity,
        text: text,
        startLineMarker: lineMarkerName(shape.startLineMarker),
        endLineMarker: lineMarkerName(shape.endLineMarker),
        svgPath: svgPath
    )
}

private func elementJSON(from element: any Markup, includeSVGPaths: Bool) -> ElementJSON? {
    if let stroke = element as? PKStroke {
        guard let s = strokeJSON(from: stroke) else { return nil }
        return ElementJSON(
            type: s.type,
            ink: s.ink,
            color: s.color,
            width: s.width,
            points: s.points,
            transform: s.transform,
            shape: nil,
            params: nil,
            frame: nil,
            rotation: nil,
            fill: nil,
            stroke: nil,
            lineWidth: nil,
            opacity: nil,
            text: nil,
            startLineMarker: nil,
            endLineMarker: nil,
            svgPath: nil,
            source: ElementSource.semantic.rawValue
        )
    }
    if let shape = element as? ShapeMarkup {
        guard let s = shapeJSON(from: shape, includeSVGPath: includeSVGPaths) else { return nil }
        return ElementJSON(
            type: s.type,
            ink: nil,
            color: nil,
            width: nil,
            points: nil,
            transform: nil,
            shape: s.shape,
            params: s.params,
            frame: s.frame,
            rotation: s.rotation,
            fill: s.fill,
            stroke: s.stroke,
            lineWidth: s.lineWidth,
            opacity: s.opacity,
            text: s.text,
            startLineMarker: s.startLineMarker,
            endLineMarker: s.endLineMarker,
            svgPath: s.svgPath,
            source: ElementSource.semantic.rawValue
        )
    }
    return nil
}

/// Format a normalized 0..1 RGBA array as a CSS `rgba()` color. CSS numeric
/// channels are 0..255, so red/green/blue are scaled to bytes; alpha stays 0..1.
/// This must match `drawing_svg.py` and round-trip through `svg_import.py`.
private func rgbaCSS(_ rgba: [Double]?) -> String {
    guard let rgba, rgba.count >= 4 else { return "none" }
    let bytes = rgba[0..<3].map { Int((min(max($0, 0), 1) * 255).rounded()) }
    let alpha = min(max(rgba[3], 0), 1)
    return String(format: "rgba(%ld,%ld,%ld,%.4f)", bytes[0], bytes[1], bytes[2], alpha)
}

private func svgFromElements(
    _ elements: [ElementJSON],
    bounds: CGRect,
    dimensions: (width: Int, height: Int)
) -> String {
    let width = max(bounds.width, 1)
    let height = max(bounds.height, 1)
    var parts: [String] = []
    parts.append(
        "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"\(dimensions.width)\" height=\"\(dimensions.height)\" viewBox=\"\(bounds.origin.x) \(bounds.origin.y) \(width) \(height)\">"
    )
    for el in elements {
        if el.type == "stroke", let points = el.points, points.count >= 2 {
            let d = points.map { String(format: "%.3f %.3f", $0.x, $0.y) }.joined(separator: " L ")
            // The stroke alpha already lives in the rgba() color; a separate
            // stroke-opacity would apply it a second time on re-import.
            let stroke = rgbaCSS(el.color)
            let width = el.width ?? 1.0
            let attrs = "fill=\"none\" stroke=\"\(stroke)\" stroke-width=\"\(width)\" stroke-linecap=\"round\" stroke-linejoin=\"round\""
            parts.append("<path d=\"M \(d)\" \(attrs)/>")
        } else if el.type == "shape", let path = el.svgPath, !path.isEmpty {
            let fill = rgbaCSS(el.fill)
            let stroke = rgbaCSS(el.stroke)
            let lw = el.lineWidth ?? 0
            let opacity = el.opacity ?? 1.0
            var attrs = "d=\"\(path)\""
            if fill != "none" { attrs += " fill=\"\(fill)\"" } else { attrs += " fill=\"none\"" }
            if stroke != "none", lw > 0 {
                attrs += " stroke=\"\(stroke)\" stroke-width=\"\(lw)\""
            } else if el.shape == "ellipse", fill == "none" {
                attrs += " stroke=\"rgba(0,0,0,1)\" stroke-width=\"\(max(lw,2))\""
            }
            if opacity < 0.999 { attrs += " opacity=\"\(opacity)\"" }
            if let rot = el.rotation, abs(rot) > 0.001, let frame = el.frame, frame.count == 4 {
                let cx = frame[0] + frame[2] / 2.0
                let cy = frame[1] + frame[3] / 2.0
                // ShapeMarkup rotation is in radians; SVG rotate() takes degrees.
                let degrees = rot * 180.0 / Double.pi
                parts.append("<g transform=\"rotate(\(degrees) \(cx) \(cy))\"><path \(attrs)/></g>")
            } else {
                parts.append("<path \(attrs)/>")
            }
        }
    }
    parts.append("</svg>")
    return parts.joined(separator: "\n")
}

// CGContext allocates four bytes per pixel. These limits keep raster previews
// below roughly 64 MiB while leaving ample room for normal Notes drawings.
private let maxPNGDimension = 8_192
private let maxPNGPixelCount = 16 * 1_024 * 1_024

private func bitmapDimensions(for bounds: CGRect) -> (width: Int, height: Int)? {
    guard bounds.origin.x.isFinite, bounds.origin.y.isFinite,
          bounds.width.isFinite, bounds.height.isFinite,
          bounds.width >= 0, bounds.height >= 0,
          bounds.maxX.isFinite, bounds.maxY.isFinite else {
        return nil
    }
    let rawWidth = ceil(max(bounds.width, 1))
    let rawHeight = ceil(max(bounds.height, 1))
    guard rawWidth.isFinite, rawHeight.isFinite,
          rawWidth <= CGFloat(maxPNGDimension), rawHeight <= CGFloat(maxPNGDimension) else {
        return nil
    }
    let width = Int(rawWidth)
    let height = Int(rawHeight)
    guard width > 0, height > 0, width <= maxPNGPixelCount / height else { return nil }
    return (width, height)
}

@available(macOS 27.0, *)
private func renderPNG(markup: PaperMarkup, bounds: CGRect, shapes: [ElementJSON]) async -> Data? {
    guard let dimensions = bitmapDimensions(for: bounds) else { return nil }
    let width = dimensions.width
    let height = dimensions.height
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(
        data: nil,
        width: width,
        height: height,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else { return nil }
    ctx.setFillColor(CGColor(srgbRed: 1, green: 1, blue: 1, alpha: 1))
    ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
    await markup.draw(in: ctx, frame: CGRect(x: 0, y: 0, width: width, height: height))
    for shape in shapes where shape.type == "shape" {
        guard let frame = shape.frame, frame.count == 4 else { continue }
        let rect = CGRect(x: frame[0], y: frame[1], width: frame[2], height: frame[3])
        if let fill = shape.fill, fill.count >= 4 {
            ctx.setFillColor(CGColor(srgbRed: fill[0], green: fill[1], blue: fill[2], alpha: fill[3] * (shape.opacity ?? 1)))
            if shape.shape == "ellipse" {
                ctx.fillEllipse(in: rect)
            } else {
                ctx.fill(rect)
            }
        }
        if let stroke = shape.stroke, stroke.count >= 4, let lw = shape.lineWidth, lw > 0 {
            ctx.setStrokeColor(CGColor(srgbRed: stroke[0], green: stroke[1], blue: stroke[2], alpha: stroke[3]))
            ctx.setLineWidth(lw)
            if shape.shape == "ellipse" {
                ctx.strokeEllipse(in: rect)
            } else {
                ctx.stroke(rect)
            }
        } else if shape.shape == "ellipse", shape.fill == nil {
            ctx.setStrokeColor(CGColor(srgbRed: 0, green: 0, blue: 0, alpha: 1))
            ctx.setLineWidth(CGFloat(shape.lineWidth ?? 2))
            ctx.strokeEllipse(in: rect)
        }
    }
    guard let image = ctx.makeImage() else { return nil }
    let rep = NSBitmapImageRep(cgImage: image)
    return rep.representation(using: .png, properties: [:])
}

// MARK: - Main decode

private func decodePaper(request: DecodeRequest) throws -> DecodeResponse {
    NotesRuntime.load()

    guard let attachmentId = request.attachmentId, !attachmentId.isEmpty else {
        throw NSError(domain: "notesctl-paperkit-decode", code: 1, userInfo: [NSLocalizedDescriptionKey: "attachmentId is required"])
    }

    let bundlePath = request.bundlePath.map { NSString(string: $0).expandingTildeInPath }
    let bundleURL: URL?
    if let bundlePath {
        bundleURL = URL(fileURLWithPath: bundlePath, isDirectory: true)
    } else {
        bundleURL = nil
    }

    var decodePath = DecodePath.notesSharedDrawingsHelper.rawValue
    var vectorDecode = "partial"
    var message: String? = nil
    var markup: PaperMarkup?
    var drawings: [PKDrawing] = []
    var attachment: NSManagedObject?
    var pdfData: Data?
    var pdfVector = false

    if #available(macOS 27.0, *) {
        let storeURL = resolveStorePath(request.storePath)
        redirectAccountFolders(toCopyAt: storeURL)
        let moc = try buildReadOnlyContext(storeURL: storeURL)
        attachment = try fetchAttachment(moc: moc, identifier: attachmentId)

        if let attachment {
            pdfData = generateFallbackPDF(attachment: attachment)
            if let pdfData, !pdfData.isEmpty {
                pdfVector = pdfLooksVector(pdfData)
                if pdfVector {
                    decodePath = DecodePath.notesSharedFallbackPDF.rawValue
                }
            }
        }

        if let bundleURL, let attachment {
            if let full = markupFromDocumentCoherence(attachment: attachment, bundleURL: bundleURL) {
                markup = full.0
                decodePath = full.1.rawValue
                vectorDecode = "working"
            }
        }

        if markup == nil, let attachment {
            drawings = drawingsFromAttachment(attachment)
            if let partial = markupFromDrawings(drawings) {
                markup = partial
                decodePath = DecodePath.notesSharedDrawingsHelper.rawValue
                vectorDecode = drawings.isEmpty ? "raster-fallback" : "strokes-only"
                message = "Native shapes unavailable via NotesShared drawings helper; stroke ink/color/width fidelity OK."
            }
        }
    } else {
        throw NSError(domain: "notesctl-paperkit-decode", code: 5, userInfo: [NSLocalizedDescriptionKey: "macOS 27+ required for PaperKit markup decode"])
    }

    guard let markup else {
        return DecodeResponse(
            status: "error",
            decodePath: decodePath,
            vectorDecode: "raster-fallback",
            attachmentIdentifier: attachmentId,
            bundlePath: bundlePath,
            bounds: nil,
            elementCount: 0,
            strokeCount: 0,
            shapeCount: 0,
            elements: [],
            inks: [],
            svg: nil,
            pngBase64: nil,
            pdfBase64: nil,
            pdfVector: nil,
            message: "No vector markup recovered"
        )
    }

    let bounds = markup.bounds
    let outputDimensions = bitmapDimensions(for: bounds)
    if outputDimensions == nil {
        message = (message ?? "") + " Drawing bounds exceeded safe SVG/PNG output limits."
    }
    var elements: [ElementJSON] = []
    var totalStrokePoints = 0
    for el in markup.subelements {
        if elements.count >= maxDecodedElements { break }
        if let encoded = elementJSON(from: el, includeSVGPaths: outputDimensions != nil) {
            let pointCount = encoded.points?.count ?? 0
            if pointCount > maxTotalStrokePoints - totalStrokePoints { break }
            totalStrokePoints += pointCount
            elements.append(encoded)
        }
    }

    if outputDimensions != nil, let pdfData, pdfVector {
        let pdfShapes = shapesFromPDF(pdfData)
        let authoritativeElements = elements
        for s in pdfShapes {
            let duplicate = authoritativeElements.contains {
                pdfShapeDuplicatesAuthoritativeElement(s, element: $0)
            }
            if !duplicate {
                if elements.count >= maxDecodedElements { break }
                elements.append(elementFromShapeJSON(s, source: ElementSource.pdfVector.rawValue))
            }
        }
        if !pdfShapes.isEmpty {
            decodePath = DecodePath.notesSharedFallbackPDF.rawValue
        }
    } else if let pdfData, !pdfData.isEmpty {
        message = (message ?? "") + " Fallback PDF available but raster-dominated; using CRDT/semantic paths."
    } else {
        message = (message ?? "") + " generateFallbackPDFDataForAttachment returned empty for com.apple.paper (works for com.apple.paper.doc.pdf)."
    }

    // If coherence path failed but we have drawings, ensure stroke elements exist.
    if !elements.contains(where: { $0.type == "stroke" }), !drawings.isEmpty {
        fallbackDrawings: for drawing in drawings {
            for stroke in drawing.strokes {
                if elements.count >= maxDecodedElements { break fallbackDrawings }
                guard let s = strokeJSON(from: stroke) else { continue }
                if s.points.count > maxTotalStrokePoints - totalStrokePoints { break fallbackDrawings }
                totalStrokePoints += s.points.count
                elements.append(
                    ElementJSON(
                        type: s.type,
                        ink: s.ink,
                        color: s.color,
                        width: s.width,
                        points: s.points,
                        transform: s.transform,
                        shape: nil,
                        params: nil,
                        frame: nil,
                        rotation: nil,
                        fill: nil,
                        stroke: nil,
                        lineWidth: nil,
                        opacity: nil,
                        text: nil,
                        startLineMarker: nil,
                        endLineMarker: nil,
                        svgPath: nil,
                        source: ElementSource.semantic.rawValue
                    )
                )
            }
        }
    }

    let strokeCount = elements.filter { $0.type == "stroke" }.count
    let shapeCount = elements.filter { $0.type == "shape" }.count
    if shapeCount > 0, strokeCount > 0 {
        vectorDecode = "strokes+shapes"
    } else if shapeCount > 0 {
        vectorDecode = "partial"
    }
    let inks = Array(Set(elements.compactMap { $0.ink })).sorted()
    let svg = outputDimensions.map { svgFromElements(elements, bounds: bounds, dimensions: $0) }

    var pngBase64: String? = nil
    if outputDimensions != nil, #available(macOS 27.0, *) {
        let sem = DispatchSemaphore(value: 0)
        var pngData: Data?
        Task {
            pngData = await renderPNG(markup: markup, bounds: bounds, shapes: elements)
            sem.signal()
        }
        sem.wait()
        if let pngData { pngBase64 = pngData.base64EncodedString() }
    }

    let pdfBase64 = pdfData.flatMap { data in
        data.count <= maxFallbackPDFBytes ? data.base64EncodedString() : nil
    }
    let responseBounds = [bounds.origin.x, bounds.origin.y, bounds.width, bounds.height].allSatisfy(\.isFinite)
        ? rectArray(bounds)
        : nil

    return DecodeResponse(
        status: "ok",
        decodePath: decodePath,
        vectorDecode: vectorDecode,
        attachmentIdentifier: attachmentId,
        bundlePath: bundlePath,
        bounds: responseBounds,
        elementCount: elements.count,
        strokeCount: strokeCount,
        shapeCount: shapeCount,
        elements: elements,
        inks: inks,
        svg: svg,
        pngBase64: pngBase64,
        pdfBase64: pdfBase64,
        pdfVector: pdfVector ? true : (pdfData != nil ? false : nil),
        message: message
    )
}

// MARK: - Entry

private func readInput() throws -> Data {
    if CommandLine.arguments.count > 1 {
        let data = Data(CommandLine.arguments[1].utf8)
        guard data.count <= maxRequestBytes else {
            throw NSError(
                domain: "notesctl-paperkit-decode",
                code: 6,
                userInfo: [NSLocalizedDescriptionKey: "input exceeds 1 MiB limit"]
            )
        }
        return data
    }
    let handle = FileHandle.standardInput
    var data = Data()
    while true {
        let chunk = handle.readData(ofLength: 65_536)
        if chunk.isEmpty { break }
        guard data.count + chunk.count <= maxRequestBytes else {
            throw NSError(
                domain: "notesctl-paperkit-decode",
                code: 6,
                userInfo: [NSLocalizedDescriptionKey: "input exceeds 1 MiB limit"]
            )
        }
        data.append(chunk)
    }
    return data
}

private func emit<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    guard let data = try? encoder.encode(value), let line = String(data: data, encoding: .utf8) else {
        fputs("{\"status\":\"error\",\"message\":\"encode failed\"}\n", stderr)
        exit(2)
    }
    print(line)
}

#if NOTESCTL_PDF_TESTING
do {
    var input = Data()
    while true {
        let chunk = FileHandle.standardInput.readData(ofLength: 65_536)
        if chunk.isEmpty { break }
        guard input.count <= maxFallbackPDFBytes - chunk.count else {
            throw NSError(
                domain: "notesctl-paperkit-decode",
                code: 7,
                userInfo: [NSLocalizedDescriptionKey: "PDF test input exceeds safety limit"]
            )
        }
        input.append(chunk)
    }
    FileHandle.standardOutput.write(try notesctlDecodePDFForTesting(input))
} catch {
    fputs("\(error.localizedDescription)\n", stderr)
    exit(1)
}
#else
if CommandLine.arguments == [CommandLine.arguments[0], "--self-test"] {
    guard #available(macOS 27.0, *) else {
        emit(SelfTestResponse(status: "error", selfTest: false))
        exit(1)
    }
    let markup = PaperMarkup(bounds: .zero)
    _ = markup.subelements
    _ = ShapeMarkup.self
    emit(SelfTestResponse(status: "ok", selfTest: true))
    exit(0)
}
do {
    let data = try readInput()
    let request = try JSONDecoder().decode(DecodeRequest.self, from: data)
    guard request.action == "decode_paper" else {
        throw NSError(domain: "notesctl-paperkit-decode", code: 1, userInfo: [NSLocalizedDescriptionKey: "unknown action \(request.action)"])
    }
    let response = try decodePaper(request: request)
    emit(response)
} catch {
    emit(DecodeResponse(
        status: "error",
        decodePath: "",
        vectorDecode: "raster-fallback",
        attachmentIdentifier: nil,
        bundlePath: nil,
        bounds: nil,
        elementCount: 0,
        strokeCount: 0,
        shapeCount: 0,
        elements: [],
        inks: [],
        svg: nil,
        pngBase64: nil,
        pdfBase64: nil,
        pdfVector: nil,
        message: error.localizedDescription
    ))
    exit(1)
}
#endif

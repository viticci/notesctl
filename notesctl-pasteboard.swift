import AppKit
import Foundation
import UniformTypeIdentifiers

let maximumBytes = 8 * 1024 * 1024

func emit(_ value: [String: Any], code: Int32) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([0x0a]))
    exit(code)
}

let pasteboard = NSPasteboard.general
guard let types = pasteboard.types, !types.isEmpty else {
    emit(["status": "error", "code": "pasteboard_empty", "message": "Pasteboard is empty"], code: 1)
}

if let value = pasteboard.string(forType: .fileURL),
   let url = URL(string: value), url.isFileURL {
    emit([
        "status": "ok",
        "kind": "file",
        "filePath": url.path,
        "filename": url.lastPathComponent,
        "uti": NSPasteboard.PasteboardType.fileURL.rawValue,
    ], code: 0)
}

guard let pair = types.lazy.compactMap({ type in
    pasteboard.data(forType: type).map { (type, $0) }
}).first else {
    emit(["status": "error", "code": "pasteboard_unreadable", "message": "Pasteboard data is unavailable"], code: 1)
}
let (type, data) = pair
guard data.count <= maximumBytes else {
    emit(["status": "error", "code": "pasteboard_too_large", "message": "Pasteboard data exceeds 8 MiB"], code: 1)
}
emit([
    "status": "ok",
    "kind": "data",
    "dataBase64": data.base64EncodedString(),
    "filename": "pasteboard." + (UTType(type.rawValue)?.preferredFilenameExtension ?? "data"),
    "uti": type.rawValue,
], code: 0)

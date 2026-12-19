import Foundation
import CryptoKit

// MARK: - Constants

private let maxInputBytes = 1_048_576
private let protocolVersion = 2
private let supportedActions = [
    "append_html",
    "append_note",
    "create_folder",
    "create_note",
    "create_note_html",
    "default_location",
    "delete_note",
    "move_note",
    "prepend_note",
    "reveal_object",
    "selection",
]

// MARK: - IPC types

private struct Command: Decodable {
    let action: String
    let title: String?
    let body: String?
    let html: String?
    let folder: String?
    let account: String?
    let id: String?
    let text: String?
    let name: String?
    let kind: String?
    let noteId: String?
    let separately: Bool?
    let dryRun: Bool?
    let ifRevision: String?
}

private enum BridgeFailure: Error {
    case inputTooLarge
    case invalidJSON(String)
    case unknownAction(String)
    case invalidRequest(String)
    case appleScript(String, code: String)
}

// MARK: - Stdin / stdout

private func readCommand() throws -> Command {
    let data = try readStdinCapped(maxBytes: maxInputBytes)
    guard !data.isEmpty else {
        throw BridgeFailure.invalidJSON("Empty input")
    }
    do {
        return try JSONDecoder().decode(Command.self, from: data)
    } catch {
        throw BridgeFailure.invalidJSON("Invalid JSON: \(error.localizedDescription)")
    }
}

private func readStdinCapped(maxBytes: Int) throws -> Data {
    let handle = FileHandle.standardInput
    var result = Data()
    while true {
        let chunk = handle.readData(ofLength: 65_536)
        if chunk.isEmpty {
            break
        }
        if result.count + chunk.count > maxBytes {
            throw BridgeFailure.inputTooLarge
        }
        result.append(chunk)
    }
    return result
}

private func emit(_ object: [String: Any], exitCode: Int32) -> Never {
    guard JSONSerialization.isValidJSONObject(object),
          let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]),
          let line = String(data: data, encoding: .utf8)
    else {
        emitError(code: "internal_error", message: "Failed to encode response", exitCode: 1)
    }
    print(line)
    exit(exitCode)
}

private func emitError(code: String, message: String, exitCode: Int32) -> Never {
    emit(["status": "error", "code": code, "message": message], exitCode: exitCode)
}

// MARK: - Dispatch

private func handle(_ command: Command) throws -> [String: Any] {
    if ["append_note", "prepend_note", "append_html", "move_note", "delete_note"].contains(command.action),
       command.dryRun == true || command.ifRevision != nil {
        return try reviewedMutation(command)
    }
    switch command.action {
    case "protocol_version":
        return [
            "status": "ok",
            "protocolVersion": protocolVersion,
            "supportedActions": supportedActions,
        ]
    case "selection":
        return try readSelection()
    case "default_location":
        return try readDefaultLocation()
    case "reveal_object":
        return try revealObject(command)
    case "create_note":
        return try createNote(command)
    case "append_note":
        return try appendNote(command)
    case "prepend_note":
        return try prependNote(command)
    case "create_note_html":
        return try createNoteHTML(command)
    case "append_html":
        return try appendHTML(command)
    case "create_folder":
        return try createFolder(command)
    case "move_note":
        return try moveNote(command)
    case "delete_note":
        return try deleteNote(command)
    default:
        throw BridgeFailure.unknownAction(command.action)
    }
}

// MARK: - Actions

private func createNote(_ command: Command) throws -> [String: Any] {
    guard let title = command.title, !title.isEmpty else {
        throw BridgeFailure.invalidRequest("Field 'title' is required")
    }
    let body = command.body ?? ""
    // Title comes ONLY from the <h1> in the HTML body. Passing name: as well
    // makes Notes insert a second title line (duplicated-title bug).
    let html = htmlBody(title: title, body: body)
    let bodyLiteral = appleScriptStringLiteral(html)

    let script: String
    if let folder = command.folder, !folder.isEmpty {
        let folderLiteral = appleScriptStringLiteral(folder)
        if let account = command.account, !account.isEmpty {
            let accountLiteral = appleScriptStringLiteral(account)
            script = """
            tell application "Notes"
                set targetAccount to first account whose name is \(accountLiteral)
                considering case
                    set candidates to every folder of targetAccount whose name is \(folderLiteral)
                end considering
                if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; omit the folder for the default folder, or use --private with an exact folder identifier" number -2703
                set targetFolder to item 1 of candidates
                set newNote to make new note at targetFolder with properties {body:\(bodyLiteral)}
                return id of newNote
            end tell
            """
        } else {
            script = """
            tell application "Notes"
                considering case
                    set candidates to every folder whose name is \(folderLiteral)
                end considering
                if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; omit the folder for the default folder, or use --private with an exact folder identifier" number -2703
                set targetFolder to item 1 of candidates
                set newNote to make new note at targetFolder with properties {body:\(bodyLiteral)}
                return id of newNote
            end tell
            """
        }
    } else if let account = command.account, !account.isEmpty {
        let accountLiteral = appleScriptStringLiteral(account)
        script = """
        tell application "Notes"
            tell account \(accountLiteral)
                set newNote to make new note with properties {body:\(bodyLiteral)}
                return id of newNote
            end tell
        end tell
        """
    } else {
        script = """
        tell application "Notes"
            set newNote to make new note with properties {body:\(bodyLiteral)}
            return id of newNote
        end tell
        """
    }

    let noteId = try runAppleScript(script).trimmingCharacters(in: .whitespacesAndNewlines)
    guard !noteId.isEmpty else {
        throw BridgeFailure.appleScript("create_note returned empty note id", code: "applescript_error")
    }
    return ["status": "created", "noteId": noteId]
}

private func appendNote(_ command: Command) throws -> [String: Any] {
    guard let text = command.text else {
        throw BridgeFailure.invalidRequest("Field 'text' is required")
    }
    let appendHTML = htmlEscape(text).replacingOccurrences(of: "\n", with: "<br>")
    let appendLiteral = appleScriptStringLiteral(appendHTML)
    let noteRef = try noteReference(command)

    let script = """
    tell application "Notes"
        \(noteRef)
        set body of theNote to (body of theNote) & \(appendLiteral)
    end tell
    """
    _ = try runAppleScript(script)
    return ["status": "updated"]
}

private func prependNote(_ command: Command) throws -> [String: Any] {
    guard let text = command.text else {
        throw BridgeFailure.invalidRequest("Field 'text' is required")
    }
    // Keep the inserted text in its own paragraph so Notes does not fold it
    // into the leading <h1> and silently change the note title.
    let escapedText = htmlEscape(text).replacingOccurrences(of: "\n", with: "<br>")
    let insertHTML = escapedText.isEmpty ? "" : "<p>\(escapedText)</p>"
    let noteRef = try noteReference(command)

    let getScript = """
    tell application "Notes"
        \(noteRef)
        return body of theNote
    end tell
    """
    let body = try runAppleScript(getScript)
    let newBody = spliceAfterTitleBlock(body: body, insertHTML: insertHTML)
    let bodyLiteral = appleScriptStringLiteral(newBody)

    let setScript = """
    tell application "Notes"
        \(noteRef)
        set body of theNote to \(bodyLiteral)
    end tell
    """
    _ = try runAppleScript(setScript)
    return ["status": "updated"]
}

private func createNoteHTML(_ command: Command) throws -> [String: Any] {
    guard let title = command.title, !title.isEmpty else {
        throw BridgeFailure.invalidRequest("Field 'title' is required")
    }
    guard let html = command.html else {
        throw BridgeFailure.invalidRequest("Field 'html' is required")
    }
    // Title comes ONLY from the <h1> in the HTML body (see createNote).
    let noteHTML = htmlBodyWithFragment(title: title, htmlFragment: html)
    let bodyLiteral = appleScriptStringLiteral(noteHTML)

    let script: String
    if let folder = command.folder, !folder.isEmpty {
        let folderLiteral = appleScriptStringLiteral(folder)
        if let account = command.account, !account.isEmpty {
            let accountLiteral = appleScriptStringLiteral(account)
            script = """
            tell application "Notes"
                set targetAccount to first account whose name is \(accountLiteral)
                considering case
                    set candidates to every folder of targetAccount whose name is \(folderLiteral)
                end considering
                if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; omit the folder for the default folder, or use --private with an exact folder identifier" number -2703
                set targetFolder to item 1 of candidates
                set newNote to make new note at targetFolder with properties {body:\(bodyLiteral)}
                return id of newNote
            end tell
            """
        } else {
            script = """
            tell application "Notes"
                considering case
                    set candidates to every folder whose name is \(folderLiteral)
                end considering
                if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; omit the folder for the default folder, or use --private with an exact folder identifier" number -2703
                set targetFolder to item 1 of candidates
                set newNote to make new note at targetFolder with properties {body:\(bodyLiteral)}
                return id of newNote
            end tell
            """
        }
    } else if let account = command.account, !account.isEmpty {
        let accountLiteral = appleScriptStringLiteral(account)
        script = """
        tell application "Notes"
            tell account \(accountLiteral)
                set newNote to make new note with properties {body:\(bodyLiteral)}
                return id of newNote
            end tell
        end tell
        """
    } else {
        script = """
        tell application "Notes"
            set newNote to make new note with properties {body:\(bodyLiteral)}
            return id of newNote
        end tell
        """
    }

    let noteId = try runAppleScript(script).trimmingCharacters(in: .whitespacesAndNewlines)
    guard !noteId.isEmpty else {
        throw BridgeFailure.appleScript("create_note_html returned empty note id", code: "applescript_error")
    }
    return ["status": "created", "noteId": noteId]
}

private func appendHTML(_ command: Command) throws -> [String: Any] {
    guard let html = command.html else {
        throw BridgeFailure.invalidRequest("Field 'html' is required")
    }
    let appendLiteral = appleScriptStringLiteral(html)
    let noteRef = try noteReference(command)

    let script = """
    tell application "Notes"
        \(noteRef)
        set body of theNote to (body of theNote) & \(appendLiteral)
    end tell
    """
    _ = try runAppleScript(script)
    return ["status": "updated"]
}

private func noteReference(_ command: Command) throws -> String {
    if let noteId = command.id, !noteId.isEmpty {
        let idLiteral = appleScriptStringLiteral(noteId)
        return "set theNote to note id \(idLiteral)"
    }
    if let title = command.title, !title.isEmpty {
        let titleLiteral = appleScriptStringLiteral(title)
        return "set theNote to first note whose name is \(titleLiteral)"
    }
    throw BridgeFailure.invalidRequest("Field 'id' or 'title' is required")
}

private func createFolder(_ command: Command) throws -> [String: Any] {
    guard let name = command.name, !name.isEmpty else {
        throw BridgeFailure.invalidRequest("Field 'name' is required")
    }
    let nameLiteral = appleScriptStringLiteral(name)

    let script: String
    if let account = command.account, !account.isEmpty {
        let accountLiteral = appleScriptStringLiteral(account)
        script = """
        tell application "Notes"
            tell account \(accountLiteral)
                make new folder with properties {name:\(nameLiteral)}
            end tell
        end tell
        """
    } else {
        script = """
        tell application "Notes"
            tell default account
                make new folder with properties {name:\(nameLiteral)}
            end tell
        end tell
        """
    }
    _ = try runAppleScript(script)
    return ["status": "created"]
}

private func moveNote(_ command: Command) throws -> [String: Any] {
    guard let noteId = command.id, !noteId.isEmpty else {
        throw BridgeFailure.invalidRequest("Field 'id' is required")
    }
    guard let folder = command.folder, !folder.isEmpty else {
        throw BridgeFailure.invalidRequest("Field 'folder' is required")
    }
    let idLiteral = appleScriptStringLiteral(noteId)
    let folderLiteral = appleScriptStringLiteral(folder)

    let script: String
    if folder.hasPrefix("x-coredata:") {
        try validateScriptingID(folder, entity: "ICFolder")
        script = """
        tell application "Notes"
            move note id \(idLiteral) to folder id \(folderLiteral)
        end tell
        """
    } else {
        script = """
        tell application "Notes"
            set theNote to note id \(idLiteral)
            considering case
                set candidates to every folder whose name is \(folderLiteral)
            end considering
            if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; use its exact Automation ID" number -2703
            move theNote to item 1 of candidates
        end tell
        """
    }
    _ = try runAppleScript(script)
    return ["status": "updated"]
}

private func deleteNote(_ command: Command) throws -> [String: Any] {
    guard let noteId = command.id, !noteId.isEmpty else {
        throw BridgeFailure.invalidRequest("Field 'id' is required")
    }
    let idLiteral = appleScriptStringLiteral(noteId)
    let script = """
    tell application "Notes"
        set theNote to note id \(idLiteral)
        set a to container of (container of theNote)
        repeat while class of a is folder
            set a to container of a
        end repeat
        set trashFolders to every folder of a whose name is "Recently Deleted"
        if (count of trashFolders) is not 1 then error "Could not identify the account's Recently Deleted folder" number -2702
        move theNote to item 1 of trashFolders
    end tell
    """
    _ = try runAppleScript(script)
    return ["status": "deleted"]
}

// MARK: - Reviewed public mutations

/// Bind a plan to its exact target, body, location, modification date, and intent.
/// AppleScript cannot provide a Core Data transaction; final checks run again in
/// the write script, and a fresh read verifies the resulting visible text/location.
private func reviewedMutation(_ command: Command) throws -> [String: Any] {
    guard let identifier = command.id, command.title == nil else {
        throw BridgeFailure.invalidRequest("Reviewed writes require an exact note id")
    }
    try validateScriptingID(identifier, entity: "ICNote")
    if ["append_note", "prepend_note"].contains(command.action), command.text == nil {
        throw BridgeFailure.invalidRequest("text is required")
    }
    if command.action == "append_html", command.html == nil {
        throw BridgeFailure.invalidRequest("html is required")
    }
    if let revision = command.ifRevision, revision.isEmpty {
        throw BridgeFailure.invalidRequest("ifRevision cannot be empty")
    }
    let idLiteral = appleScriptStringLiteral(identifier)
    let snapshot = try runAppleScriptDescriptor("""
    tell application "Notes"
        set n to note id \(idLiteral)
        if password protected of n then error "Cannot guard a password-protected note" number -2702
        if shared of n then error "Cannot guard a shared note" number -2702
        set sourceFolder to container of n
        return {id of n, body of n, id of sourceFolder, count of attachments of n, modification date of n}
    end tell
    """)
    guard snapshot.numberOfItems == 5,
          let returnedID = snapshot.atIndex(1)?.stringValue, returnedID == identifier,
          let body = snapshot.atIndex(2)?.stringValue,
          let folderID = snapshot.atIndex(3)?.stringValue,
          let modified = snapshot.atIndex(5)?.dateValue else {
        throw BridgeFailure.invalidRequest("Notes returned an incomplete review snapshot")
    }
    let attachmentCount = snapshot.atIndex(4)?.int32Value ?? -1
    guard attachmentCount == 0 else {
        throw BridgeFailure.appleScript(
            "Reviewed public writes require an attachment-free note. Use the private native path for rich content.",
            code: "unsupported_note"
        )
    }
    guard body.utf8.count <= maxInputBytes else {
        throw BridgeFailure.inputTooLarge
    }
    var destination: String? = nil
    if command.action == "move_note" {
        guard let folder = command.folder, !folder.isEmpty else {
            throw BridgeFailure.invalidRequest("folder is required")
        }
        if folder.hasPrefix("x-coredata:") {
            try validateScriptingID(folder, entity: "ICFolder")
            destination = folder
        } else {
            destination = try runAppleScript("""
            tell application "Notes"
                considering case
                    set candidates to every folder whose name is \(appleScriptStringLiteral(folder))
                end considering
                if (count of candidates) is not 1 then error "Folder name is missing or ambiguous; use its exact Automation ID" number -2703
                return id of item 1 of candidates
            end tell
            """)
        }
    }
    let state: [String: Any] = [
        "action": command.action, "id": identifier, "body": body, "folder": folderID,
        "modified": modified.timeIntervalSinceReferenceDate, "attachments": attachmentCount,
        "text": command.text ?? "", "html": command.html ?? "", "destination": destination ?? "",
    ]
    let bytes = try JSONSerialization.data(withJSONObject: state, options: [.sortedKeys])
    let revision = "automation-v1:" + SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
    if let expected = command.ifRevision, expected != revision {
        throw BridgeFailure.appleScript("Note or requested operation changed since the review", code: "revision_conflict")
    }
    var result: [String: Any] = ["automationId": identifier, "revisionBefore": revision,
                                "folderAutomationId": folderID, "guardScope": "automation-body-location-and-intent"]
    if let destination { result["destinationAutomationId"] = destination }
    if command.dryRun == true {
        result["status"] = "planned"
        result["dryRun"] = true
        return result
    }
    guard command.ifRevision != nil else {
        throw BridgeFailure.invalidRequest("A reviewed revision is required")
    }
    var expectedBody: String? = nil
    let operation: String
    switch command.action {
    case "append_note", "prepend_note":
        guard let text = command.text else { throw BridgeFailure.invalidRequest("text is required") }
        let fragment = htmlEscape(text).replacingOccurrences(of: "\n", with: "<br>")
        expectedBody = command.action == "prepend_note"
            ? spliceAfterTitleBlock(body: body, insertHTML: "<p>\(fragment)</p>")
            : body + "<p>\(fragment)</p>"
        operation = "set body of n to \(appleScriptStringLiteral(expectedBody!))"
    case "append_html":
        guard let html = command.html else { throw BridgeFailure.invalidRequest("html is required") }
        expectedBody = body + html
        operation = "set body of n to \(appleScriptStringLiteral(expectedBody!))"
    case "move_note":
        operation = "move n to folder id \(appleScriptStringLiteral(destination!))"
    case "delete_note":
        // Keep the account identity exact. Notes 27 can accept delete without
        // moving anything, so explicitly move into this account's trash folder.
        operation = """
        set currentFolder to container of n
        set a to container of currentFolder
        repeat while class of a is folder
            set a to container of a
        end repeat
        set trashFolders to every folder of a whose name is "Recently Deleted"
        if (count of trashFolders) is not 1 then error "Could not identify the account's Recently Deleted folder" number -2702
        set trashFolder to item 1 of trashFolders
        move n to trashFolder
        """
    default:
        throw BridgeFailure.unknownAction(command.action)
    }
    let effect = """
    tell application "Notes"
        set n to note id \(idLiteral)
        if password protected of n or shared of n then error "Note safety state changed" number -2701
        if (count of attachments of n) is not 0 then error "Note gained an attachment" number -2701
        set sourceFolder to container of n
        considering case
            if body of n is not \(appleScriptStringLiteral(body)) then error "Note body changed" number -2701
            if id of sourceFolder is not \(appleScriptStringLiteral(folderID)) then error "Note moved" number -2701
        end considering
        \(operation)
        set savedFolder to container of n
        return {id of n, body of n, id of savedFolder, name of savedFolder}
    end tell
    """
    let saved: NSAppleEventDescriptor
    do {
        saved = try runAppleScriptDescriptor(effect)
    } catch BridgeFailure.appleScript(let message, let code) {
        if ["revision_conflict", "unsupported_note", "not_authorized"].contains(code) {
            throw BridgeFailure.appleScript(message, code: code)
        }
        emit(["status": "error", "code": code, "message": message,
              "automationId": identifier, "indeterminate": true], exitCode: 1)
    }
    guard saved.numberOfItems == 4, saved.atIndex(1)?.stringValue == identifier,
          let savedBody = saved.atIndex(2)?.stringValue,
          let savedFolder = saved.atIndex(3)?.stringValue else {
        emit(["status": "error", "code": "verification_failed", "message": "The write committed but its readback could not be verified",
              "automationId": identifier, "committed": true, "indeterminate": true], exitCode: 1)
    }
    let verified: Bool
    if let expectedBody {
        verified = comparableText(savedBody) == comparableText(expectedBody) && savedFolder == folderID
    } else if let destination {
        verified = savedFolder == destination && savedBody == body
    } else {
        verified = saved.atIndex(4)?.stringValue == "Recently Deleted" && savedFolder != folderID
    }
    guard verified else {
        emit(["status": "error", "code": "verification_failed", "message": "The write committed but the requested content or location could not be verified",
              "automationId": identifier, "committed": true, "indeterminate": true], exitCode: 1)
    }
    result["status"] = command.action == "delete_note" ? "deleted" : "updated"
    result["committed"] = true
    result["verifiedVisibleText"] = expectedBody != nil
    result["locationVerified"] = true
    result["folderAutomationId"] = savedFolder
    return result
}

/// Compare visible characters only; Notes owns HTML normalization and formatting.
private func comparableText(_ html: String) -> String {
    var text = html.replacingOccurrences(of: "<[^>]*>", with: " ", options: .regularExpression)
    for (entity, value) in [("&nbsp;", " "), ("&quot;", "\""), ("&#39;", "'"), ("&apos;", "'"), ("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")] {
        text = text.replacingOccurrences(of: entity, with: value)
    }
    // Decode numeric entities in one forward pass. Replacing each match in
    // place re-walked the whole string once it held any non-ASCII character,
    // so a large apostrophe-heavy append (&#x27;) could take longer to verify
    // than the caller's timeout allows, after the write had committed.
    if let pattern = try? NSRegularExpression(pattern: "&#(x[0-9a-fA-F]+|[0-9]+);") {
        let source = text as NSString
        var decoded = ""
        var cursor = 0
        for match in pattern.matches(in: text, range: NSRange(location: 0, length: source.length)) {
            decoded += source.substring(with: NSRange(location: cursor, length: match.range.location - cursor))
            let digits = source.substring(with: match.range(at: 1))
            let number = digits.hasPrefix("x") ? UInt32(digits.dropFirst(), radix: 16) : UInt32(digits)
            if let number, let scalar = UnicodeScalar(number) {
                decoded.unicodeScalars.append(scalar)
            } else {
                decoded += source.substring(with: match.range)
            }
            cursor = NSMaxRange(match.range)
        }
        decoded += source.substring(from: cursor)
        text = decoded
    }
    return text.replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression).trimmingCharacters(in: .whitespacesAndNewlines)
}

// MARK: - Notes UI context

/// Read native Apple Event lists so note titles cannot collide with delimiters.
private func readSelection() throws -> [String: Any] {
    let value = try runAppleScriptDescriptor("""
    if application "Notes" is not running then return {false, {}}
    tell application "Notes"
        set picked to selection
        if (count of picked) > 100 then error "Selection exceeds 100 notes"
        set rows to {}
        repeat with selectedNote in picked
            set n to contents of selectedNote
            set folderID to ""
            try
                set selectedFolder to container of n
                set folderID to id of selectedFolder
            end try
            set end of rows to {id of n, name of n, folderID}
        end repeat
        return {true, rows}
    end tell
    """)
    guard value.numberOfItems == 2, let rows = value.atIndex(2) else {
        throw BridgeFailure.invalidRequest("Notes returned an invalid selection")
    }
    var notes: [[String: Any]] = []
    if rows.numberOfItems > 100 {
        throw BridgeFailure.invalidRequest("Selection exceeds 100 notes")
    }
    if rows.numberOfItems > 0 {
        for index in 1...rows.numberOfItems {
            guard let row = rows.atIndex(index), row.numberOfItems == 3,
                  let identifier = row.atIndex(1)?.stringValue,
                  let title = row.atIndex(2)?.stringValue,
                  let folder = row.atIndex(3)?.stringValue else {
                throw BridgeFailure.invalidRequest("Notes returned an invalid selected note")
            }
            notes.append(["automationId": identifier, "title": title, "folderAutomationId": folder.isEmpty ? NSNull() : folder as Any])
        }
    }
    return ["status": "ok", "notesAppRunning": value.atIndex(1)?.booleanValue ?? false, "notes": notes]
}

private func readDefaultLocation() throws -> [String: Any] {
    let value = try runAppleScriptDescriptor("""
    if application "Notes" is not running then return {false, {}}
    tell application "Notes"
        set a to default account
        set f to default folder of a
        return {true, {id of a, name of a, id of f, name of f}}
    end tell
    """)
    guard value.numberOfItems == 2 else {
        throw BridgeFailure.invalidRequest("Notes returned an invalid default location")
    }
    if value.atIndex(1)?.booleanValue != true {
        return ["status": "ok", "notesAppRunning": false]
    }
    guard let row = value.atIndex(2), row.numberOfItems == 4,
          let account = row.atIndex(1)?.stringValue, let accountName = row.atIndex(2)?.stringValue,
          let folder = row.atIndex(3)?.stringValue, let folderName = row.atIndex(4)?.stringValue else {
        throw BridgeFailure.invalidRequest("Notes returned an invalid default location")
    }
    return ["status": "ok", "notesAppRunning": true,
            "account": ["automationId": account, "name": accountName],
            "folder": ["automationId": folder, "name": folderName]]
}

private func revealObject(_ command: Command) throws -> [String: Any] {
    let classes = ["note": "ICNote", "folder": "ICFolder", "account": "ICAccount", "attachment": "ICAttachment"]
    guard let kind = command.kind, let entity = classes[kind], let identifier = command.id else {
        throw BridgeFailure.invalidRequest("reveal requires a supported kind and exact id")
    }
    try validateScriptingID(identifier, entity: entity)
    let target: String
    if kind == "attachment" {
        guard let noteID = command.noteId else {
            throw BridgeFailure.invalidRequest("Revealing an attachment requires its exact note id")
        }
        try validateScriptingID(noteID, entity: "ICNote")
        target = "attachment id \(appleScriptStringLiteral(identifier)) of note id \(appleScriptStringLiteral(noteID))"
    } else {
        guard command.noteId == nil else {
            throw BridgeFailure.invalidRequest("noteId is only valid for attachments")
        }
        target = "\(kind) id \(appleScriptStringLiteral(identifier))"
    }
    let separate = command.separately == true ? " separately true" : ""
    let shown = try runAppleScript("""
    tell application "Notes"
        set targetObject to \(target)
        show targetObject\(separate)
        return id of targetObject
    end tell
    """)
    guard shown == identifier else {
        throw BridgeFailure.appleScript("Notes did not return the requested object after reveal", code: "verification_failed")
    }
    return ["status": "ok", "kind": kind, "automationId": identifier,
            "separatelyRequested": command.separately ?? false, "accepted": true]
}

private func validateScriptingID(_ identifier: String, entity: String) throws {
    let pattern = "^x-coredata://[0-9A-Fa-f-]{36}/\(entity)/p[0-9]+$"
    guard identifier.range(of: pattern, options: .regularExpression) != nil else {
        throw BridgeFailure.invalidRequest(
            "Expected a Notes automation ID like x-coredata://<store-id>/\(entity)/p123, not a UUID or a title")
    }
}

// MARK: - AppleScript execution

/// Runs AppleScript synchronously on the calling thread.
/// The Python caller enforces a subprocess timeout (default 12s); no internal timer here.
private func runAppleScript(_ source: String) throws -> String {
    try runAppleScriptDescriptor(source).stringValue ?? ""
}

private func runAppleScriptDescriptor(_ source: String) throws -> NSAppleEventDescriptor {
    guard let script = NSAppleScript(source: source) else {
        throw BridgeFailure.appleScript("Failed to compile AppleScript", code: "applescript_error")
    }
    var errorInfo: NSDictionary?
    let descriptor = script.executeAndReturnError(&errorInfo)
    if let errorInfo {
        let message = (errorInfo[NSAppleScript.errorMessage] as? String) ?? "AppleScript execution failed"
        let number = errorInfo[NSAppleScript.errorNumber] as? Int ?? 0
        let code = appleScriptErrorCode(message: message, number: number)
        let fullMessage = number != 0 ? "\(message) (\(number))" : message
        if code == "not_authorized" {
            throw BridgeFailure.appleScript(
                "\(fullMessage). Allow NotesCTL Capability Host to control Notes in System Settings → Privacy & Security → Automation, then retry.",
                code: code
            )
        }
        throw BridgeFailure.appleScript(fullMessage, code: code)
    }
    return descriptor
}

private func appleScriptErrorCode(message: String, number: Int) -> String {
    if number == -2701 { return "revision_conflict" }
    if number == -2702 { return "unsupported_note" }
    if number == -2703 { return "invalid_request" }
    if number == -1743 {
        return "not_authorized"
    }
    let lowered = message.lowercased()
    if lowered.contains("not authorized") || lowered.contains("not authorised") {
        return "not_authorized"
    }
    return "applescript_error"
}

// MARK: - Escaping

/// Produce a safe AppleScript string literal. Only `"` and `\` need escaping:
/// every other character, control characters and NUL included, compiles and
/// reads back unchanged inside the quotes. Joining control characters in as
/// `& (character id N) &` pieces instead overflowed the AppleScript compiler's
/// stack (error -2706) at a few thousand of them, as in an ANSI-colored log.
private func appleScriptStringLiteral(_ value: String) -> String {
    var literal = "\""
    for scalar in value.unicodeScalars {
        switch scalar {
        case "\"": literal += "\\\""
        case "\\": literal += "\\\\"
        default: literal.unicodeScalars.append(scalar)
        }
    }
    return literal + "\""
}

private func htmlEscape(_ value: String) -> String {
    var result = ""
    result.reserveCapacity(value.count)
    for scalar in value.unicodeScalars {
        switch scalar {
        case "&":
            result += "&amp;"
        case "<":
            result += "&lt;"
        case ">":
            result += "&gt;"
        case "\"":
            result += "&quot;"
        case "'":
            result += "&#39;"
        default:
            result.unicodeScalars.append(scalar)
        }
    }
    return result
}

private func htmlBody(title: String, body: String) -> String {
    let titleHTML = "<h1>\(htmlEscape(title))</h1>"
    var paragraphs: [String] = []
    for chunk in body.components(separatedBy: "\n\n") {
        let escaped = htmlEscape(chunk).replacingOccurrences(of: "\n", with: "<br>")
        if !escaped.isEmpty {
            paragraphs.append("<p>\(escaped)</p>")
        }
    }
    return titleHTML + paragraphs.joined()
}

private func htmlBodyWithFragment(title: String, htmlFragment: String) -> String {
    "<h1>\(htmlEscape(title))</h1>" + htmlFragment
}

/// Return the end of the first top-level Notes block, accounting for nested
/// formatting tags and nested blocks inside it.
private func leadingBlockEnd(in body: String) -> String.Index? {
    guard let opener = try? NSRegularExpression(
        pattern: #"<(h1|div|p)\b[^>]*>"#,
        options: [.caseInsensitive]
    ),
    let first = opener.firstMatch(in: body, range: NSRange(body.startIndex..., in: body)),
    let tagRange = Range(first.range(at: 1), in: body) else {
        return nil
    }

    let tag = String(body[tagRange])
    guard let tokens = try? NSRegularExpression(
        pattern: #"</?\#(tag)\b[^>]*>"#,
        options: [.caseInsensitive]
    ) else {
        return nil
    }

    var depth = 0
    let searchRange = NSRange(location: first.range.location, length: body.utf16.count - first.range.location)
    for match in tokens.matches(in: body, range: searchRange) {
        guard let range = Range(match.range, in: body) else { continue }
        let token = body[range].lowercased()
        if token.hasPrefix("</") {
            depth -= 1
            if depth == 0 {
                return range.upperBound
            }
        } else if !token.hasSuffix("/>") {
            depth += 1
        }
    }
    return nil
}

/// Insert a complete HTML block after the leading title block.
private func spliceAfterTitleBlock(body: String, insertHTML: String) -> String {
    if let insertPoint = leadingBlockEnd(in: body) {
        return String(body[..<insertPoint]) + insertHTML + String(body[insertPoint...])
    }
    return insertHTML + body
}

// MARK: - Entry point

do {
    let command = try readCommand()
    let response = try handle(command)
    emit(response, exitCode: 0)
} catch BridgeFailure.inputTooLarge {
    emitError(code: "input_too_large", message: "Input exceeds 1 MiB limit", exitCode: 1)
} catch BridgeFailure.invalidJSON(let message) {
    emitError(code: "invalid_json", message: message, exitCode: 1)
} catch BridgeFailure.unknownAction(let action) {
    emitError(code: "unknown_action", message: "Unknown action: \(action)", exitCode: 1)
} catch BridgeFailure.invalidRequest(let message) {
    emitError(code: "invalid_request", message: message, exitCode: 1)
} catch BridgeFailure.appleScript(let message, let code) {
    emitError(code: code, message: message, exitCode: 1)
} catch {
    emitError(code: "internal_error", message: String(describing: error), exitCode: 1)
}

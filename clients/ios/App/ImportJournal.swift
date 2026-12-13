import Foundation

struct JournalItem: Codable, Identifiable {
    let id: String
    let start: Date
    let end: Date
    var state: State
    var eventIdentifier: String?
    enum State: String, Codable { case unattempted, pending, saved, unknown }
}

struct JournalBatch: Codable, Identifiable {
    let id: UUID
    let calendarID: String
    let sourceID: String
    let previewDigest: String
    let createdAt: Date
    var items: [JournalItem]
    var hasUnknown: Bool { items.contains { $0.state == .pending || $0.state == .unknown } }
}

/// Owns the sole durable client state: metadata needed to prevent blind write retries.
@MainActor final class ImportJournal {
    private(set) var batches: [JournalBatch] = []
    private let fileURL: URL

    convenience init() throws {
        let root = try FileManager.default.url(for: .applicationSupportDirectory,
                                              in: .userDomainMask, appropriateFor: nil, create: true)
            .appendingPathComponent("SatoriSchedule", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        var mutableRoot = root
        var resource = URLResourceValues()
        resource.isExcludedFromBackup = true
        try mutableRoot.setResourceValues(resource)
        try self.init(fileURL: root.appendingPathComponent("import-journal-v1.json"))
    }

    init(fileURL: URL) throws {
        self.fileURL = fileURL
        if FileManager.default.fileExists(atPath: fileURL.path) {
            let data = try Data(contentsOf: fileURL)
            guard data.count < 4 * 1_024 * 1_024 else { throw JournalError.limit }
            batches = try JSONDecoder().decode([JournalBatch].self, from: data)
            guard batches.count <= 100, batches.allSatisfy({ $0.items.count <= 100 }) else {
                throw JournalError.limit
            }
        }
    }

    func replace(_ batch: JournalBatch) throws {
        var next = batches
        if let index = next.firstIndex(where: { $0.id == batch.id }) { next[index] = batch }
        else {
            guard next.count < 100 else { throw JournalError.limit }
            next.append(batch)
        }
        let data = try JSONEncoder().encode(next)
        try data.write(to: fileURL, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        batches = next
    }

    var hasUnknown: Bool { batches.contains(where: \.hasUnknown) }
    func hasAttempted(_ fingerprint: String, calendarID: String) -> Bool {
        batches.contains { batch in
            batch.calendarID == calendarID && batch.items.contains {
                $0.id == fingerprint && $0.state != .unattempted
            }
        }
    }
    enum JournalError: Error { case limit }
}

import CoreTransferable
import Foundation
import UniformTypeIdentifiers

enum SelectedPhotoTransferError: Error {
    case empty
    case inputTooLarge
}

/// Reads the system-provided transfer file without retaining its URL or creating an app copy.
struct SelectedPhotoTransfer: Transferable {
    let data: Data

    static var transferRepresentation: some TransferRepresentation {
        FileRepresentation(importedContentType: .image) { received in
            try Task.checkCancellation()
            return try Self(contentsOf: received.file)
        }
    }

    init(contentsOf url: URL) throws {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }

        let limit = PhotoVisionPipeline.maximumInputBytes
        var buffer = Data()
        while buffer.count <= limit {
            try Task.checkCancellation()
            let remaining = limit + 1 - buffer.count
            let chunk = try handle.read(upToCount: min(64 * 1_024, remaining)) ?? Data()
            if chunk.isEmpty { break }
            buffer.append(chunk)
            guard buffer.count <= limit else { throw SelectedPhotoTransferError.inputTooLarge }
        }
        guard !buffer.isEmpty else { throw SelectedPhotoTransferError.empty }
        data = buffer
    }
}

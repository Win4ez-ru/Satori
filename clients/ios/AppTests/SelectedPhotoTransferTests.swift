import Foundation
import XCTest
@testable import Satori

final class SelectedPhotoTransferTests: XCTestCase {
    private func withTemporaryDirectory(_ test: (URL) throws -> Void) throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("selected-photo-transfer-" + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        try test(root)
    }

    private func sparseFile(in root: URL, size: UInt64) throws -> URL {
        let url = root.appendingPathComponent("synthetic-input")
        try Data().write(to: url)
        let handle = try FileHandle(forWritingTo: url)
        defer { try? handle.close() }
        try handle.truncate(atOffset: size)
        return url
    }

    func testEmptyFileIsRejected() throws {
        try withTemporaryDirectory { root in
            let url = try sparseFile(in: root, size: 0)
            XCTAssertThrowsError(try SelectedPhotoTransfer(contentsOf: url)) { error in
                guard case SelectedPhotoTransferError.empty = error else {
                    return XCTFail("Expected an empty-input rejection")
                }
            }
        }
    }

    func testExactLimitIsAccepted() throws {
        try withTemporaryDirectory { root in
            let limit = PhotoVisionPipeline.maximumInputBytes
            let url = try sparseFile(in: root, size: UInt64(limit))
            let transfer = try SelectedPhotoTransfer(contentsOf: url)
            XCTAssertEqual(transfer.data.count, limit)
        }
    }

    func testOneByteOverLimitIsRejected() throws {
        try withTemporaryDirectory { root in
            let url = try sparseFile(in: root, size: UInt64(PhotoVisionPipeline.maximumInputBytes + 1))
            XCTAssertThrowsError(try SelectedPhotoTransfer(contentsOf: url)) { error in
                guard case SelectedPhotoTransferError.inputTooLarge = error else {
                    return XCTFail("Expected an input-size rejection")
                }
            }
        }
    }

    func testSparseHugeFileIsRejectedWithoutChangingSourceOrCreatingCopies() throws {
        try withTemporaryDirectory { root in
            let size = UInt64(PhotoVisionPipeline.maximumInputBytes) * 256
            let url = try sparseFile(in: root, size: size)
            XCTAssertThrowsError(try SelectedPhotoTransfer(contentsOf: url)) { error in
                guard case SelectedPhotoTransferError.inputTooLarge = error else {
                    return XCTFail("Expected an input-size rejection")
                }
            }
            let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
            XCTAssertEqual((attributes[.size] as? NSNumber)?.uint64Value, size)
            XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: root.path), [url.lastPathComponent])
        }
    }

    func testUnreadableFileThrows() throws {
        try withTemporaryDirectory { root in
            let url = try sparseFile(in: root, size: 1)
            try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: url.path)
            defer { try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path) }
            XCTAssertThrowsError(try SelectedPhotoTransfer(contentsOf: url))
        }
    }

    func testSmallSyntheticBytesArePreservedWithoutCreatingCopies() throws {
        try withTemporaryDirectory { root in
            let url = root.appendingPathComponent("synthetic-input")
            let input = Data([0, 1, 2, 127, 255])
            try input.write(to: url)
            let transfer = try SelectedPhotoTransfer(contentsOf: url)
            XCTAssertEqual(transfer.data, input)
            XCTAssertEqual(try Data(contentsOf: url), input)
            XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: root.path), [url.lastPathComponent])
        }
    }
}

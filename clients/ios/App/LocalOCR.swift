import Foundation
import ScheduleDomain
#if canImport(UIKit)
import UIKit
#endif

enum LocalOCRError: Error { case busy }

struct LocalOCRResult: Sendable {
    let observations: [OCRTextObservation]
    let previewJPEG: Data
}

private actor LocalOCRWorker {
    private var occupied = false
    func recognize(_ data: Data, rotation: PhotoRotation) async throws -> LocalOCRResult {
        guard !occupied else { throw LocalOCRError.busy }
        occupied = true
        defer { occupied = false }
        let result = try await Task.detached(priority: .userInitiated) {
            try PhotoVisionPipeline.recognize(data: data, rotation: rotation)
        }.value
        return LocalOCRResult(observations: result.observations, previewJPEG: result.previewJPEG)
    }
}

/// One owned worker bounds even obsolete/cancelled native Vision work to one raster and request.
final class LocalOCR: Sendable {
    private let worker = LocalOCRWorker()
    func recognize(_ data: Data, rotation: PhotoRotation = .none) async throws -> LocalOCRResult {
        try await worker.recognize(data, rotation: rotation)
    }

    #if DEBUG && canImport(UIKit)
    @MainActor static func syntheticImage() -> Data {
        let renderer = UIGraphicsImageRenderer(size: CGSize(width: 1_100, height: 400))
        return renderer.pngData { context in
            UIColor.white.setFill()
            context.fill(CGRect(x: 0, y: 0, width: 1_100, height: 400))
            ("02 09:00-18:00\n04 10:00-19:00" as NSString).draw(
                at: CGPoint(x: 60, y: 80),
                withAttributes: [.font: UIFont.monospacedSystemFont(ofSize: 58, weight: .regular),
                                 .foregroundColor: UIColor.black]
            )
        }
    }

    @MainActor static func syntheticWeeklyImage() -> Data {
        let renderer = UIGraphicsImageRenderer(size: CGSize(width: 2_100, height: 700))
        return renderer.pngData { context in
            UIColor.white.setFill()
            context.fill(CGRect(x: 0, y: 0, width: 2_100, height: 700))
            for day in 0..<7 {
                let x = CGFloat(45 + day * 290)
                (String(format: "%02d.11.2026", day + 2) as NSString).draw(
                    at: CGPoint(x: x, y: 70),
                    withAttributes: [.font: UIFont.monospacedSystemFont(ofSize: 30, weight: .regular),
                                     .foregroundColor: UIColor.black]
                )
                if day.isMultiple(of: 2), day < 5 {
                    ("09:00-18:00" as NSString).draw(
                        at: CGPoint(x: x + 10, y: 210),
                        withAttributes: [.font: UIFont.monospacedSystemFont(ofSize: 32, weight: .regular),
                                         .foregroundColor: UIColor.black]
                    )
                }
            }
        }
    }
    #endif
}

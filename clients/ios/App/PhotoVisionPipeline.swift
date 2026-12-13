import CoreGraphics
import CryptoKit
import Foundation
import ImageIO
import ScheduleDomain
import Vision

enum PhotoRotation: Int, CaseIterable, Sendable {
    case none = 0
    case clockwise90 = 1
    case clockwise180 = 2
    case clockwise270 = 3
}

enum PhotoVisionPassKind: String, Sendable {
    case primary4096
    case zeroObservationRetry1536
}

struct PhotoVisionResult: Sendable {
    let observations: [OCRTextObservation]
    let previewJPEG: Data
    let inputDigest: String
    let pixelWidth: Int
    let pixelHeight: Int
    let passKind: PhotoVisionPassKind
    let recognitionPassCount: Int
}

enum PhotoVisionError: Error {
    case inputTooLarge
    case imageTooLarge
    case invalidImage
    case rasterizationFailed
    case previewFailed
    case recognitionFailed
    case outputTooLarge
    case noText(previewJPEG: Data)

    var previewJPEG: Data? {
        if case let .noText(previewJPEG) = self { return previewJPEG }
        return nil
    }
}

/// Local, bounded image normalization and OCR. Preview and observations share one canonical image.
/// Rotation is supplied by the user; recognition never chooses or changes it.
enum PhotoVisionPipeline {
    static let maximumInputBytes = 16 * 1_024 * 1_024
    static let maximumSourcePixels = 50_000_000
    static let maximumCanonicalSide = 4_096
    static let retrySide = 1_536
    static let maximumPreviewSide = 1_200
    static let maximumObservations = 1_024
    static let maximumRecognizedBytes = 64 * 1_024

    static func recognize(data: Data, rotation: PhotoRotation) throws -> PhotoVisionResult {
        guard data.count <= maximumInputBytes else { throw PhotoVisionError.inputTooLarge }
        guard !data.isEmpty,
              let source = CGImageSourceCreateWithData(data as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              CGImageSourceGetCount(source) > 0,
              let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let width = properties[kCGImagePropertyPixelWidth] as? Int,
              let height = properties[kCGImagePropertyPixelHeight] as? Int,
              width > 0, height > 0 else { throw PhotoVisionError.invalidImage }
        guard width <= 20_000, height <= 20_000,
              width <= maximumSourcePixels / height else { throw PhotoVisionError.imageTooLarge }
        guard let decoded = CGImageSourceCreateThumbnailAtIndex(source, 0, [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: maximumCanonicalSide,
            kCGImageSourceShouldCacheImmediately: true
        ] as CFDictionary) else { throw PhotoVisionError.invalidImage }
        let canonical = try raster(decoded, maximumSide: maximumCanonicalSide, rotation: rotation)
        let preview = try jpegPreview(canonical)
        var observations = try recognize(canonical)
        var passKind = PhotoVisionPassKind.primary4096
        var passes = 1
        if observations.isEmpty {
            let smaller = try raster(canonical, maximumSide: retrySide, rotation: .none)
            observations = try recognize(smaller)
            passKind = .zeroObservationRetry1536
            passes = 2
        }
        guard !observations.isEmpty else { throw PhotoVisionError.noText(previewJPEG: preview) }
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return PhotoVisionResult(observations: observations, previewJPEG: preview, inputDigest: digest,
                                 pixelWidth: canonical.width, pixelHeight: canonical.height,
                                 passKind: passKind, recognitionPassCount: passes)
    }

    private static func recognize(_ image: CGImage) throws -> [OCRTextObservation] {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["ru-RU", "en-US"]
        request.usesLanguageCorrection = false
        do { try VNImageRequestHandler(cgImage: image, orientation: .up).perform([request]) }
        catch { throw PhotoVisionError.recognitionFailed }
        let recognized = request.results ?? []
        guard recognized.count <= maximumObservations else { throw PhotoVisionError.outputTooLarge }
        var totalBytes = 0
        var observations: [OCRTextObservation] = []
        for observation in recognized {
            guard let text = observation.topCandidates(1).first?.string,
                  !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { continue }
            totalBytes += text.utf8.count
            guard totalBytes <= maximumRecognizedBytes else { throw PhotoVisionError.outputTooLarge }
            let box = observation.boundingBox
            observations.append(OCRTextObservation(text: text, x: box.minX, y: box.minY,
                                                   width: box.width, height: box.height))
        }
        return observations
    }

    private static func raster(_ image: CGImage, maximumSide: Int,
                               rotation: PhotoRotation) throws -> CGImage {
        let scale = min(1, Double(maximumSide) / Double(max(image.width, image.height)))
        let drawWidth = max(1, Int(Double(image.width) * scale))
        let drawHeight = max(1, Int(Double(image.height) * scale))
        let swapsAxes = rotation.rawValue % 2 == 1
        let width = swapsAxes ? drawHeight : drawWidth
        let height = swapsAxes ? drawWidth : drawHeight
        guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
              let context = CGContext(data: nil, width: width, height: height,
                                      bitsPerComponent: 8, bytesPerRow: width * 4, space: colorSpace,
                                      bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
            throw PhotoVisionError.rasterizationFailed
        }
        context.setFillColor(CGColor(gray: 1, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: width, height: height))
        context.interpolationQuality = .high
        context.translateBy(x: CGFloat(width) / 2, y: CGFloat(height) / 2)
        context.rotate(by: -CGFloat(rotation.rawValue) * .pi / 2)
        context.draw(image, in: CGRect(x: -CGFloat(drawWidth) / 2, y: -CGFloat(drawHeight) / 2,
                                      width: CGFloat(drawWidth), height: CGFloat(drawHeight)))
        guard let result = context.makeImage() else { throw PhotoVisionError.rasterizationFailed }
        return result
    }

    private static func jpegPreview(_ image: CGImage) throws -> Data {
        let small = try raster(image, maximumSide: maximumPreviewSide, rotation: .none)
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(output, "public.jpeg" as CFString, 1, nil) else {
            throw PhotoVisionError.previewFailed
        }
        CGImageDestinationAddImage(destination, small, [kCGImageDestinationLossyCompressionQuality: 0.8] as CFDictionary)
        guard CGImageDestinationFinalize(destination), output.length <= 2 * 1_024 * 1_024 else {
            throw PhotoVisionError.previewFailed
        }
        return output as Data
    }
}

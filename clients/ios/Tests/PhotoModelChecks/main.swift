import Foundation
import ScheduleDomain
import CoreGraphics
import ImageIO

private struct CheckFailure: Error { let message: String }

private actor DeferredOCR {
    private var continuation: CheckedContinuation<LocalOCRResult, Error>?
    private var started = false
    func run() async throws -> LocalOCRResult {
        started = true
        return try await withCheckedThrowingContinuation { continuation = $0 }
    }
    func hasStarted() -> Bool { started }
    func finish(_ result: LocalOCRResult) { continuation?.resume(returning: result); continuation = nil }
}

@main @MainActor struct PhotoModelChecks {
    private static var assertions = 0
    private static func require(_ condition: @autoclosure () -> Bool, _ message: String) throws {
        assertions += 1
        if !condition() { throw CheckFailure(message: message) }
    }
    private static let observations = [
        OCRTextObservation(text: "09:00-18:00", x: 0.02, y: 0.45, width: 0.10, height: 0.03),
        OCRTextObservation(text: "Служебная подпись", x: 0.17, y: 0.45, width: 0.08, height: 0.03)
    ]
    private static func previewJPEG() -> Data {
        let context = CGContext(data: nil, width: 16, height: 16, bitsPerComponent: 8, bytesPerRow: 64,
                                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        context.setFillColor(CGColor(gray: 1, alpha: 1))
        context.fill(CGRect(x: 0, y: 0, width: 16, height: 16))
        let data = NSMutableData()
        let destination = CGImageDestinationCreateWithData(data, "public.jpeg" as CFString, 1, nil)!
        CGImageDestinationAddImage(destination, context.makeImage()!, nil)
        precondition(CGImageDestinationFinalize(destination))
        return data as Data
    }
    private static let result = LocalOCRResult(observations: observations, previewJPEG: previewJPEG())
    private static func model(_ values: [OCRTextObservation] = observations) async -> PhotoInputModel {
        let result = LocalOCRResult(observations: values, previewJPEG: self.result.previewJPEG)
        let model = PhotoInputModel(recognizePhoto: { _, _ in result })
        model.updateScope(year: 2029, month: 3, timeZoneID: "Europe/Moscow")
        await model.recognize(Data([1]))
        model.setWeekStart("2029-03-05")
        model.parseSelection()
        return model
    }
    private static func ignoreCurrentLabels(_ model: PhotoInputModel) {
        model.ignoreDisplayedLabels(Set(model.unknownLabels.map(\.id)), token: model.actionToken)
    }
    private static func reviewAll(_ model: PhotoInputModel, except: String? = nil) {
        for date in model.dates where date != except {
            model.setDay(model.daySnapshot(date), model.rows.contains { $0.date == date } ? .shift : .noShift)
        }
    }
    static func main() async throws {
        let m = await model()
        try require(m.extraction?.issues.isEmpty == false && !m.canAdmit, "Unknown annotation must block")
        ignoreCurrentLabels(m)
        try require(m.extraction?.issues.isEmpty == true, "Explicit exact annotation decision must resolve label")
        try require(!m.canAdmit && m.confirmationProblem != nil, "Unreviewed empty columns must not become days off")
        reviewAll(m, except: m.dates.last)
        m.confirm()
        try require(!m.canAdmit, "One unreviewed relevant column must block")
        m.setDay(m.daySnapshot(m.dates.last!), .noShift)
        m.confirm()
        try require(m.canAdmit && m.approvedDraft?.shifts.count == 1, "Complete explicit review must admit one shift")
        let first = m.dates[0]
        let oldDay = m.daySnapshot(first)
        m.editTime(date: first, selectionID: m.selectionID, end: "19:00")
        try require(!m.canAdmit && m.rows[0].end == "19:00", "Time edit must revoke approval and preserve edit")
        try require(!m.status.contains("подтверждены"), "Success wording must not survive invalidation")
        m.setDay(oldDay, .shift)
        try require(m.states[0] == .unreviewed, "Stale displayed time cannot approve edited row")
        m.setDay(m.daySnapshot(first), .shift)
        m.confirm()
        try require(m.canAdmit && m.approvedDraft?.shifts[0].end == "19:00", "Live validation must admit corrected row")
        m.editTime(date: first, selectionID: m.selectionID, start: "20:00", end: "08:00")
        m.setDay(m.daySnapshot(first), .shift)
        m.confirm()
        try require(!m.canAdmit, "No implicit overnight flag")
        m.editTime(date: first, selectionID: m.selectionID, nextDay: true)
        m.setDay(m.daySnapshot(first), .shift)
        m.confirm()
        try require(m.canAdmit, "Explicit next day plus live validation must resolve night")
        m.replacePublishedRows([ShiftDraft(date: "2029-03-20", start: "09:00", end: "18:00")])
        reviewAll(m)
        m.confirm()
        try require(!m.canAdmit, "Rows outside selected seven days must block")

        let stale = await model()
        let oldIDs = Set(stale.unknownLabels.map(\.id))
        let oldLabel = stale.unknownLabels[0].id
        let oldToken = stale.actionToken
        let oldSnapshot = stale.daySnapshot(stale.dates[0])
        stale.setWeekStart("2029-03-12")
        stale.parseSelection()
        stale.ignoreLabel(oldLabel, ignored: true, token: oldToken)
        stale.ignoreDisplayedLabels(oldIDs, token: oldToken)
        stale.setDay(oldSnapshot, .noShift)
        try require(stale.ignored.isEmpty && stale.states.allSatisfy { $0 == .unreviewed }, "Old labels/day actions must not apply after date edit")
        let beforeSource = Set(stale.unknownLabels.map(\.id))
        stale.beginSource()
        await stale.recognize(Data([2]))
        stale.setWeekStart("2029-03-05")
        stale.parseSelection()
        stale.ignoreDisplayedLabels(beforeSource, token: oldToken)
        try require(stale.ignored.isEmpty && Set(stale.unknownLabels.map(\.id)) != beforeSource, "New OCR set must not reuse ignored annotation indices")

        let manual = await model([OCRTextObservation(text: "9:OO", x: 0.02, y: 0.45, width: 0.08, height: 0.03)])
        let manualOldToken = manual.actionToken
        let manualOldIDs = Set(manual.unknownLabels.map(\.id))
        manual.startManualTranscription()
        try require(manual.manualTranscription && manual.rows.isEmpty && !manual.canAdmit, "Manual transcription must begin with no admitted rows")
        manual.ignoreDisplayedLabels(manualOldIDs, token: manualOldToken)
        try require(manual.manualTranscription && manual.rows.isEmpty, "Old annotation event must not leave manual mode")
        let manualFirst = manual.dates[0]
        manual.setDay(manual.daySnapshot(manualFirst), .shift)
        try require(manual.rows.count == 1 && manual.confirmationProblem != nil, "Manual shift declaration needs full entered times")
        manual.editTime(date: manualFirst, selectionID: manual.selectionID, start: "10:00", end: "18:00")
        reviewAll(manual)
        manual.confirm()
        try require(manual.canAdmit && manual.approvedDraft?.shifts[0].start == "10:00", "Complete manual transcription may admit human-entered values")
        try require(manual.extraction?.candidates.first?.originalText == "9:OO", "Manual correction must not rewrite original OCR")

        let removal = await model()
        ignoreCurrentLabels(removal)
        removal.removeDayRow(removal.daySnapshot(removal.dates[0]))
        try require(removal.rows.isEmpty && removal.states[0] == .noShift, "Explicit local row removal must preserve no-shift decision")
        reviewAll(removal)
        removal.confirm()
        try require(!removal.canAdmit, "Empty plan must not create Calendar events")

        let noTextJPEG = result.previewJPEG
        let noText = PhotoInputModel(recognizePhoto: { _, _ in throw PhotoVisionError.noText(previewJPEG: noTextJPEG) })
        noText.updateScope(year: 2029, month: 3, timeZoneID: "Europe/Moscow")
        await noText.recognize(Data([3]))
        noText.setWeekStart("2029-03-05")
        noText.startManualTranscription()
        try require(noText.preview != nil && !noText.canAdmit && noText.states.allSatisfy { $0 == .unreviewed }, "NO_TEXT preview must not prove any absence")

        let deferred = DeferredOCR()
        let asyncModel = PhotoInputModel(recognizePhoto: { _, _ in try await deferred.run() })
        let task = Task { await asyncModel.recognize(Data([4])) }
        for _ in 0..<100 { if await deferred.hasStarted() { break }; await Task.yield() }
        try require(asyncModel.isRecognizing, "Owned request must be visible as pending")
        asyncModel.setTop(0.9)
        try require(!asyncModel.isRecognizing && !asyncModel.canAdmit, "Selection edit must clear owned spinner and approval")
        await deferred.finish(result)
        await task.value
        try require(asyncModel.preview == nil && !asyncModel.canAdmit, "Old OCR must not restore selected image or approval")
        let report: [String: Any] = ["result": "PASS", "assertions": assertions, "inputs": "authored synthetic only", "gui_probes": 0, "calendar_api_calls": 0, "actual_photo_rows_saved": 0]
        print(String(data: try JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]), encoding: .utf8)!)
    }
}

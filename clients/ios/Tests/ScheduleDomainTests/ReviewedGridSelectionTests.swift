import Foundation
import Testing
@testable import ScheduleDomain

private let reviewedRegion = NormalizedGridRegion(x: 0.1, y: 0.2, width: 0.7, height: 0.6)
private let reviewedMonth = ExplicitScheduleMonth(year: 2026, month: 11)
private let reviewedCuts = (0...7).map { 0.1 + Double($0) * 0.1 }

private func reviewedWeek(start: String = "2026-11-02") throws -> EditableWeekScope {
    try EditableWeekScope.fromExplicitWeekStart(start, columnBoundaries: reviewedCuts, timeZoneID: "Europe/Moscow")
}

private func reviewedBlock(_ column: Int, text: String = "09:00–18:00", y: Double = 0.4) -> OCRTextObservation {
    OCRTextObservation(text: text, x: 0.12 + Double(column) * 0.1, y: y, width: 0.06, height: 0.03)
}

@Test func reviewedColumnsRequireSeparateHumanConfirmation() throws {
    let scope = try reviewedWeek()
    let observations = [reviewedBlock(0), reviewedBlock(2)]
    let initial = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth)
    #expect(initial.issues.isEmpty)
    #expect(initial.validationIssues.isEmpty)
    #expect(!initial.columnsConfirmed)
    #expect(!initial.canReviewImport)
    let confirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let result = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation)
    #expect(result.columnsConfirmed)
    #expect(result.canReviewImport)
    #expect(result.draft.shifts.map(\.date) == ["2026-11-02", "2026-11-04"])
    #expect(result.candidates.map(\.originalText) == observations.map(\.text))
    #expect(result.candidates[0].sourceID == scope.sourceID)
    #expect(result.candidates[0].shiftID == result.draft.shifts[0].id)
    #expect(initial.normalizedText == result.normalizedText)
}

@Test func reviewedConfirmationInvalidatesOnAnySelectionEdit() throws {
    let original = try reviewedWeek()
    let confirmation = try original.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    var changed = original
    changed.sourceID = UUID()
    #expect(!ReviewedGridParser.parse([reviewedBlock(0)], scope: changed, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation).columnsConfirmed)
    changed = try reviewedWeek(start: "2026-11-09")
    changed.sourceID = original.sourceID
    #expect(!ReviewedGridParser.parse([reviewedBlock(0)], scope: changed, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation).columnsConfirmed)
    changed = original
    changed.columnBoundaries[1] += 0.01
    #expect(!ReviewedGridParser.parse([reviewedBlock(0)], scope: changed, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation).columnsConfirmed)
    changed = original
    changed.timeZoneID = "UTC"
    #expect(!ReviewedGridParser.parse([reviewedBlock(0)], scope: changed, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation).columnsConfirmed)
    let differentRegion = NormalizedGridRegion(x: 0.1, y: 0.25, width: 0.7, height: 0.55)
    #expect(!ReviewedGridParser.parse([reviewedBlock(0)], scope: original, region: differentRegion, month: reviewedMonth, confirmation: confirmation).columnsConfirmed)
    #expect(!ReviewedGridParser.parse([reviewedBlock(0)], scope: original, region: reviewedRegion,
                                    month: ExplicitScheduleMonth(year: 2026, month: 12), confirmation: confirmation).columnsConfirmed)
}

@Test func reviewedSelectionRejectsUnknownYearAndNonConsecutiveDates() throws {
    for start in ["02.11", "11-02", "0000-11-02", "2026-02-30", ""] {
        #expect(throws: ScheduleError.self) { try reviewedWeek(start: start) }
    }
    var scope = try reviewedWeek()
    scope.dates[3] = "2026-11-06"
    #expect(throws: ScheduleError.self) { try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth) }
    scope = try reviewedWeek()
    scope.dates.removeLast()
    #expect(throws: ScheduleError.self) { try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth) }
    #expect(throws: ScheduleError.self) {
        try reviewedWeek().confirmColumns(in: reviewedRegion, month: ExplicitScheduleMonth(year: 0, month: 11))
    }
}

@Test func reviewedROIExcludesOnlyFullyOutsideRows() throws {
    let scope = try reviewedWeek()
    let confirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let outside = OCRTextObservation(text: "12:00–20:00", x: 0.12, y: 0.05, width: 0.06, height: 0.03)
    let result = ReviewedGridParser.parse([reviewedBlock(0), outside], scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation)
    #expect(result.canReviewImport)
    #expect(result.excludedOutsideRegionCount == 1)
    #expect(result.candidates.count == 1)
    #expect(result.draft.shifts.count == 1)
}

@Test func reviewedROIBoundaryIntersectionNeverUsesCenterOnly() throws {
    let scope = try reviewedWeek()
    for block in [
        OCRTextObservation(text: "09:00–18:00", x: 0.12, y: 0.19, width: 0.06, height: 0.03),
        OCRTextObservation(text: "09:00–18:00", x: 0.12, y: 0.2, width: 0.06, height: 0.03),
        OCRTextObservation(text: "09:00–18:00", x: 0.12, y: 0.17, width: 0.06, height: 0.03),
        OCRTextObservation(text: "09:00–18:00", x: 0.09, y: 0.4, width: 0.06, height: 0.03)
    ] {
        let result = ReviewedGridParser.parse([block], scope: scope, region: reviewedRegion, month: reviewedMonth,
                                              confirmation: try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth))
        #expect(!result.canReviewImport)
        #expect(result.candidates.first?.disposition == .boundaryAmbiguous)
        #expect(!result.issues.isEmpty)
    }
}

@Test func reviewedColumnBoundaryAndInvalidGeometryBlock() throws {
    let scope = try reviewedWeek()
    let crossing = OCRTextObservation(text: "09:00–18:00", x: 0.18, y: 0.4, width: 0.06, height: 0.03)
    let result = ReviewedGridParser.parse([crossing], scope: scope, region: reviewedRegion, month: reviewedMonth)
    #expect(result.candidates.first?.disposition == .columnAmbiguous)
    #expect(!result.issues.isEmpty)
    let bad = OCRTextObservation(text: "09:00–18:00", x: .nan, y: 0.4, width: 0.06, height: 0.03)
    #expect(ReviewedGridParser.parse([bad], scope: scope, region: reviewedRegion, month: reviewedMonth).candidates.first?.disposition == .invalidBounds)
    var invalid = scope
    invalid.columnBoundaries[2] = invalid.columnBoundaries[1]
    #expect(throws: ScheduleError.self) { try invalid.confirmColumns(in: reviewedRegion, month: reviewedMonth) }
}

@Test func reviewedExplicitMonthFiltersCrossingWeek() throws {
    let scope = try reviewedWeek(start: "2026-10-26")
    let confirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let result = ReviewedGridParser.parse([reviewedBlock(0), reviewedBlock(5), reviewedBlock(6)], scope: scope,
                                          region: reviewedRegion, month: reviewedMonth, confirmation: confirmation)
    #expect(result.canReviewImport)
    #expect(result.draft.shifts.map(\.date) == ["2026-11-01"])
    #expect(result.excludedOutsideMonthCount == 2)
    #expect(result.candidates.filter { $0.disposition == .outsideMonth }.count == 2)
    #expect(result.draft.datedPlan)
}

@Test func reviewedMultipleBlocksAndUnknownLegendRemainBlocked() throws {
    let scope = try reviewedWeek()
    let confirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let multiple = ReviewedGridParser.parse([reviewedBlock(0), reviewedBlock(0, text: "18:00–22:00", y: 0.6)], scope: scope,
                                            region: reviewedRegion, month: reviewedMonth, confirmation: confirmation)
    #expect(multiple.draft.shifts.count == 2)
    #expect(!multiple.issues.isEmpty)
    #expect(!multiple.canReviewImport)
    let unknown = ReviewedGridParser.parse([reviewedBlock(0, text: "Н")], scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation)
    #expect(unknown.candidates.first?.kind == .unknownText)
    #expect(!unknown.issues.isEmpty)
    #expect(!unknown.canReviewImport)
}

@Test func reviewedUnknownAnnotationIgnoreRequiresNewBoundConfirmation() throws {
    let observations = [reviewedBlock(0), reviewedBlock(2, text: "Синтетическая подпись")]
    var scope = try reviewedWeek()
    let oldConfirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let original = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: oldConfirmation)
    #expect(!original.canReviewImport)
    scope.ignoredObservationIDs = [1]
    let changed = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: oldConfirmation)
    #expect(!changed.columnsConfirmed)
    #expect(changed.issues.isEmpty)
    let newConfirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let result = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: newConfirmation)
    #expect(result.canReviewImport)
    #expect(result.candidates[1].disposition == .ignoredByUser)
    #expect(result.candidates[1].id == original.candidates[1].id)
    #expect(result.candidates[1].originalText == observations[1].text)
}

@Test func reviewedIgnoreCannotHideTimeOrGeometryAmbiguity() throws {
    var scope = try reviewedWeek()
    scope.ignoredObservationIDs = [0]
    for observation in [reviewedBlock(0), reviewedBlock(0, text: "15:00"),
                        OCRTextObservation(text: "Подпись", x: 0.18, y: 0.4, width: 0.06, height: 0.03)] {
        let result = ReviewedGridParser.parse([observation], scope: scope, region: reviewedRegion, month: reviewedMonth,
                                              confirmation: try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth))
        #expect(!result.issues.isEmpty)
        #expect(!result.canReviewImport)
    }
}

@Test func reviewedMidnightRequiresExplicitRowCorrection() throws {
    let scope = try reviewedWeek()
    let result = ReviewedGridParser.parse([reviewedBlock(0, text: "15:00–00:00 (9)")], scope: scope, region: reviewedRegion,
                                          month: reviewedMonth, confirmation: try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth))
    #expect(result.issues.isEmpty)
    #expect(!result.validationIssues.isEmpty)
    #expect(!result.canReviewImport)
    #expect(!result.draft.shifts[0].endsNextDay)
    #expect(!result.normalizedText.contains("+1"))
    var corrected = result.draft
    corrected.shifts[0].endsNextDay = true
    #expect(try ScheduleValidator.resolve(corrected).count == 1)
}

@Test func reviewedHumanDateCorrectionNeverRewritesMachineProvenance() throws {
    let originalHeader = reviewedBlock(0, text: "2 нояб. 2025 г.", y: 0.7)
    let observations = [originalHeader, reviewedBlock(0)]
    var scope = try reviewedWeek()
    let unresolved = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth)
    #expect(!unresolved.issues.isEmpty)
    #expect(unresolved.candidates[0].originalText == "2 нояб. 2025 г.")
    scope.ignoredObservationIDs = [0]
    let confirmation = try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth)
    let corrected = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth, confirmation: confirmation)
    #expect(corrected.canReviewImport)
    #expect(corrected.draft.shifts[0].date == "2026-11-02")
    #expect(corrected.candidates[0].originalText == originalHeader.text)
    #expect(corrected.candidates[0].disposition == .ignoredByUser)
}

@Test func reviewedStaleIgnoreIndicesAndUnknownTimezoneStayClosed() throws {
    var scope = try reviewedWeek()
    scope.ignoredObservationIDs = [1]
    let result = ReviewedGridParser.parse([reviewedBlock(0)], scope: scope, region: reviewedRegion, month: reviewedMonth)
    #expect(!result.canReviewImport)
    #expect(!result.issues.isEmpty)
    scope.ignoredObservationIDs = []
    scope.timeZoneID = ""
    #expect(throws: ScheduleError.self) { try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth) }
}

@Test(arguments: ["9:OO", "2O:OO", "O9:OO", "9:ОО", "2о:оО", "I5:OO", "l5:OO", "|5:OO", "O9：OO", "9:OO–I8:OO"])
func reviewedOCRConfusableClocksCannotBeIgnoredAsLabels(_ text: String) throws {
    var scope = try reviewedWeek()
    scope.ignoredObservationIDs = [1]
    let observations = [reviewedBlock(0), reviewedBlock(2, text: text)]
    let result = ReviewedGridParser.parse(observations, scope: scope, region: reviewedRegion, month: reviewedMonth,
                                          confirmation: try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth))
    #expect(result.candidates[1].kind == .partialTime)
    #expect(result.candidates[1].disposition != .ignoredByUser)
    #expect(result.candidates[1].originalText == text)
    #expect(!result.issues.isEmpty)
    #expect(!result.canReviewImport)
    #expect(result.draft.shifts.count == 1)
}

@Test func reviewedOrdinaryColonLabelRemainsExplicitlyIgnorable() throws {
    var scope = try reviewedWeek()
    scope.ignoredObservationIDs = [1]
    let label = "Подпись: ООО"
    let result = ReviewedGridParser.parse([reviewedBlock(0), reviewedBlock(2, text: label)], scope: scope,
                                          region: reviewedRegion, month: reviewedMonth,
                                          confirmation: try scope.confirmColumns(in: reviewedRegion, month: reviewedMonth))
    #expect(result.candidates[1].kind == .unknownText)
    #expect(result.candidates[1].disposition == .ignoredByUser)
    #expect(result.canReviewImport)
}

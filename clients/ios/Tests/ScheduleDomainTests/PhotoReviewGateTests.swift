import Testing
@testable import ScheduleDomain

@Test func photoReviewStartsWithoutSourceOrApproval() {
    var gate = PhotoReviewGate()
    #expect(gate.sourceID == nil)
    #expect(gate.revisionToken == nil)
    #expect(!gate.canAdmit)
    let noSourceChange = gate.invalidateSelection()
    #expect(noSourceChange == nil)
    #expect(gate.revisionToken == nil)
}

@Test func photoReviewOCRCompletionIsOneUseAndRequiresFreshConfirmation() throws {
    var gate = PhotoReviewGate()
    let loading = gate.beginSource()
    #expect(!gate.canAdmit)
    let ocrAccepted = gate.acceptOCR(loading)
    #expect(ocrAccepted)
    let displayed = try #require(gate.revisionToken)
    #expect(displayed.sourceID == loading.sourceID)
    #expect(displayed.revision > loading.revision)
    let replayRejected = !gate.acceptOCR(loading)
    #expect(replayRejected)
    let oldConfirmationRejected = !gate.confirmSelection(loading)
    #expect(oldConfirmationRejected)
    #expect(!gate.canAdmit)
    let confirmationAccepted = gate.confirmSelection(displayed)
    #expect(confirmationAccepted)
    #expect(gate.canAdmit)
}

@Test func photoReviewSelectionEditsFenceInFlightOCR() throws {
    var gate = PhotoReviewGate()
    let old = gate.beginSource()
    let changedValue = gate.invalidateSelection()
    let changed = try #require(changedValue)
    #expect(changed != old)
    let oldOCRRejected = !gate.acceptOCR(old)
    #expect(oldOCRRejected)
    let oldConfirmationRejected = !gate.confirmSelection(old)
    #expect(oldConfirmationRejected)
    #expect(!gate.canAdmit)
    let newOCRAccepted = gate.acceptOCR(changed)
    #expect(newOCRAccepted)
    #expect(!gate.canAdmit)
}

@Test func photoReviewEverySelectionEditClearsPriorConfirmation() throws {
    var gate = PhotoReviewGate()
    let first = gate.beginSource()
    let initialConfirmationAccepted = gate.confirmSelection(first)
    #expect(initialConfirmationAccepted)
    #expect(gate.canAdmit)
    for _ in 0..<12 {
        let old = try #require(gate.revisionToken)
        let nextValue = gate.invalidateSelection()
        let next = try #require(nextValue)
        #expect(!gate.canAdmit)
        let oldConfirmationRejected = !gate.confirmSelection(old)
        #expect(oldConfirmationRejected)
        let newConfirmationAccepted = gate.confirmSelection(next)
        #expect(newConfirmationAccepted)
        #expect(gate.canAdmit)
    }
}

@Test func photoReviewNewSourceCannotReuseAnyOldCallbackOrConfirmation() {
    var gate = PhotoReviewGate()
    let old = gate.beginSource()
    let initialConfirmationAccepted = gate.confirmSelection(old)
    #expect(initialConfirmationAccepted)
    let replacement = gate.beginSource()
    #expect(replacement.sourceID != old.sourceID)
    #expect(!gate.canAdmit)
    let oldOCRRejected = !gate.acceptOCR(old)
    #expect(oldOCRRejected)
    let oldConfirmationRejected = !gate.confirmSelection(old)
    #expect(oldConfirmationRejected)
    let newConfirmationAccepted = gate.confirmSelection(replacement)
    #expect(newConfirmationAccepted)
}

@Test func photoReviewDiscardFencesImportResetAndBackgroundCallbacks() {
    var gate = PhotoReviewGate()
    let old = gate.beginSource()
    let initialConfirmationAccepted = gate.confirmSelection(old)
    #expect(initialConfirmationAccepted)
    gate.discardSource()
    #expect(gate.sourceID == nil)
    #expect(gate.revisionToken == nil)
    #expect(!gate.canAdmit)
    let oldOCRRejected = !gate.acceptOCR(old)
    #expect(oldOCRRejected)
    let oldConfirmationRejected = !gate.confirmSelection(old)
    #expect(oldConfirmationRejected)
    let new = gate.beginSource()
    #expect(new.sourceID != old.sourceID)
    #expect(!gate.canAdmit)
}

@Test func photoReviewForeignSourceCannotDisruptCurrentConfirmation() {
    var current = PhotoReviewGate()
    var foreign = PhotoReviewGate()
    let currentToken = current.beginSource()
    let foreignToken = foreign.beginSource()
    let initialConfirmationAccepted = current.confirmSelection(currentToken)
    #expect(initialConfirmationAccepted)
    let foreignOCRRejected = !current.acceptOCR(foreignToken)
    #expect(foreignOCRRejected)
    let foreignConfirmationRejected = !current.confirmSelection(foreignToken)
    #expect(foreignConfirmationRejected)
    #expect(current.canAdmit)
    #expect(current.revisionToken == currentToken)
}

@Test func photoReviewNewAdmittedObservationsInvalidateAReviewedSelection() throws {
    var gate = PhotoReviewGate()
    let token = gate.beginSource()
    let initialConfirmationAccepted = gate.confirmSelection(token)
    #expect(initialConfirmationAccepted)
    #expect(gate.canAdmit)
    let newOCRAccepted = gate.acceptOCR(token)
    #expect(newOCRAccepted)
    #expect(!gate.canAdmit)
    let oldConfirmationRejected = !gate.confirmSelection(token)
    #expect(oldConfirmationRejected)
    let replacement = try #require(gate.revisionToken)
    let newConfirmationAccepted = gate.confirmSelection(replacement)
    #expect(newConfirmationAccepted)
}

private let reviewedWeekDates = (1...7).map { "2030-04-0\($0)" }

@Test func photoReviewEmptyColumnsAreUnreviewedRatherThanDaysOff() throws {
    var states = Array(repeating: PhotoColumnDisposition.unreviewed, count: 7)
    #expect(try !PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 4))
    for index in 0..<6 { states[index] = .shift }
    #expect(try !PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 4))
    states[6] = .noShift
    #expect(try PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 4))
}

@Test func photoReviewCompletenessUsesOnlyExplicitSelectedMonth() throws {
    let dates = ["2030-03-29", "2030-03-30", "2030-03-31", "2030-04-01", "2030-04-02", "2030-04-03", "2030-04-04"]
    var states = Array(repeating: PhotoColumnDisposition.unreviewed, count: 7)
    for index in 3..<7 { states[index] = .shift }
    #expect(try PhotoReviewCompleteness.validate(dates: dates, states: states, year: 2030, month: 4))
    #expect(try !PhotoReviewCompleteness.validate(dates: dates, states: states, year: 2030, month: 3))
    #expect(try !PhotoReviewCompleteness.validate(dates: dates, states: states, year: 2030, month: 5))
}

@Test func photoReviewCompletenessRequiresExplicitResolutionOfEachRelevantDay() throws {
    var states = Array(repeating: PhotoColumnDisposition.noShift, count: 7)
    #expect(try PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 4))
    for index in 0..<7 {
        states[index] = .unreviewed
        #expect(try !PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 4))
        states[index] = .shift
    }
}

@Test(arguments: [0, 1, 6, 8])
func photoReviewCompletenessRejectsStateShapeMismatch(_ count: Int) {
    let states = Array(repeating: PhotoColumnDisposition.shift, count: count)
    #expect(throws: ScheduleError.self) {
        try PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 4)
    }
}

@Test func photoReviewCompletenessRejectsNonconsecutiveOrImpossibleDates() {
    let states = Array(repeating: PhotoColumnDisposition.shift, count: 7)
    var dates = reviewedWeekDates
    dates[3] = dates[2]
    #expect(throws: ScheduleError.self) {
        try PhotoReviewCompleteness.validate(dates: dates, states: states, year: 2030, month: 4)
    }
    dates = reviewedWeekDates
    dates[3] = "2030-02-30"
    #expect(throws: ScheduleError.self) {
        try PhotoReviewCompleteness.validate(dates: dates, states: states, year: 2030, month: 4)
    }
}

@Test func photoReviewCompletenessDoesNotInferMissingYearMonthOrDates() {
    let states = Array(repeating: PhotoColumnDisposition.shift, count: 7)
    #expect(throws: ScheduleError.self) {
        try PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 0, month: 4)
    }
    #expect(throws: ScheduleError.self) {
        try PhotoReviewCompleteness.validate(dates: reviewedWeekDates, states: states, year: 2030, month: 0)
    }
    #expect(throws: ScheduleError.self) {
        try PhotoReviewCompleteness.validate(dates: Array(reviewedWeekDates.dropLast()), states: states, year: 2030, month: 4)
    }
}

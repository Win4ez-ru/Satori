import Foundation
import ScheduleDomain
import XCTest
@testable import Satori

@MainActor final class CalendarCoordinatorTests: XCTestCase {
    func testPhotoLoadFailureEndsProgressAndKeepsImportBlocked() throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        let ticket = model.beginPhotoLoad()
        XCTAssertTrue(model.recognizing)
        model.photoLoadFailed(ticket: ticket)
        XCTAssertFalse(model.recognizing)
        XCTAssertFalse(model.isReady)
        XCTAssertTrue(model.shifts.isEmpty)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testDatedFileRowsOutsideSelectedMonthStayBlocked() throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        model.datedPlan = true
        model.shifts = [ShiftDraft(date: "2026-10-31", start: "09:00", end: "18:00")]
        XCTAssertEqual(model.year, "2026")
        XCTAssertEqual(model.month, "11")
        XCTAssertFalse(model.isReady)
        XCTAssertTrue(model.validationMessage?.contains("вне выбранного месяца") == true)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testSharedMoscowContractFingerprintGolden() throws {
        let json = #"{"schema_version":1,"time_zone":"Europe/Moscow","shifts":[{"title":"Рабочая смена","start":"2026-10-26T09:00:00+03:00","end":"2026-10-26T18:00:00+03:00"}]}"#
        let rows = try ScheduleValidator.resolve(ScheduleParser.parseJSON(Data(json.utf8)))
        XCTAssertEqual(CalendarCoordinator.fingerprint(try XCTUnwrap(rows.first)),
                       "a56d87d4ada4b1916801c710b0c0868ac7691b1393b9c0ae7c3a53c9224a210b")
    }

    private struct Fixture {
        let root: URL
        let journalURL: URL
        let gateway: FakeCalendarGateway
        let journal: ImportJournal
        let coordinator: CalendarCoordinator
    }

    private func fixture() throws -> Fixture {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let journalURL = root.appendingPathComponent("journal.json")
        let journal = try ImportJournal(fileURL: journalURL)
        let gateway = FakeCalendarGateway()
        return Fixture(root: root, journalURL: journalURL, gateway: gateway, journal: journal,
                       coordinator: CalendarCoordinator(gateway: gateway, journal: journal))
    }

    private func connect(_ coordinator: CalendarCoordinator) async {
        await coordinator.connect()
        coordinator.selectedID = "work-exact-id"
        coordinator.confirmedICloud = true
    }

    private func draft(count: Int = 1) -> ScheduleDraft {
        ScheduleDraft(year: 2026, month: 11, timeZoneID: "Europe/Moscow",
                      shifts: (1...count).map {
            ShiftDraft(date: String(format: "2026-11-%02d", $0), start: "09:00", end: "18:00")
        })
    }

    func testStartupDoesNotRequestAccessListReadOrWriteCalendar() throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        XCTAssertEqual(f.gateway.accessRequests, 0)
        XCTAssertEqual(f.gateway.catalogReads, 0)
        XCTAssertEqual(f.gateway.eventReads, 0)
        XCTAssertEqual(f.gateway.createCalls, 0)
        XCTAssertTrue(f.coordinator.choices.isEmpty)
        XCTAssertNil(f.coordinator.preview)
    }

    func testExactCalendarSelectionAndICloudConfirmationAreRequired() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await f.coordinator.connect()
        f.coordinator.confirmedICloud = true
        f.coordinator.prepare(draft())
        XCTAssertNil(f.coordinator.preview)
        f.coordinator.selectedID = "another-id"
        f.coordinator.prepare(draft())
        XCTAssertNil(f.coordinator.preview)
        f.coordinator.selectedID = "work-exact-id"
        f.coordinator.confirmedICloud = false
        f.coordinator.prepare(draft())
        XCTAssertNil(f.coordinator.preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testAcceptedImmutablePreviewIsOneUseAndRepeatDraftIsBlocked() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 1)
        XCTAssertEqual(f.journal.batches.first?.items.first?.state, .saved)
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 1)
        f.coordinator.prepare(draft())
        XCTAssertNil(f.coordinator.preview)
        XCTAssertFalse(f.coordinator.hasUnknown)
    }

    func testDraftInvalidationMakesOldPreviewUnusable() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        f.coordinator.invalidatePreview()
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
        XCTAssertTrue(f.journal.batches.isEmpty)
    }

    func testSelectionEditInvalidatesOldPreview() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        f.coordinator.selectedID = "another-id"
        XCTAssertNil(f.coordinator.preview)
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testExistingSameTitleAndInstantsBlockCreateWithoutMarker() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        let shift = try XCTUnwrap(ScheduleValidator.resolve(draft()).first)
        f.gateway.observed.append(CalendarObservation(id: "existing", title: shift.title,
                                                       start: shift.startDate, end: shift.endDate,
                                                       marker: nil))
        f.coordinator.prepare(draft())
        XCTAssertNil(f.coordinator.preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testExistingOverlapWithDifferentTitleBlocksCrossDeviceDuplicate() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        let shift = try XCTUnwrap(ScheduleValidator.resolve(draft()).first)
        f.gateway.observed.append(CalendarObservation(id: "other-title", title: "Рабочая смена",
                                                      start: shift.startDate, end: shift.endDate, marker: nil))
        f.coordinator.prepare(draft())
        XCTAssertNil(f.coordinator.preview)
        XCTAssertTrue(f.coordinator.status.contains("пересекающееся"))
        XCTAssertEqual(f.gateway.createCalls, 0)
        XCTAssertTrue(f.journal.batches.isEmpty)
    }

    func testDuplicateAppearingAfterPreviewIsRecheckedBeforeEffect() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        let shift = try XCTUnwrap(preview.shifts.first)
        f.gateway.observed.append(CalendarObservation(id: "late-existing", title: shift.title,
                                                       start: shift.startDate, end: shift.endDate,
                                                       marker: nil))
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testChangedSourceOrLostFullAccessBlocksPreviouslyAcceptedPreview() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        f.gateway.calendarAvailable = false
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
        f.gateway.calendarAvailable = true
        f.coordinator.prepare(draft())
        let second = try XCTUnwrap(f.coordinator.preview)
        f.gateway.hasFullAccess = false
        await f.coordinator.execute(second)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testOwnStoreChangeNotificationDoesNotStopBoundedBatch() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.gateway.notifyDuringCreate = true
        f.coordinator.prepare(draft(count: 3))
        let preview = try XCTUnwrap(f.coordinator.preview)
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 3)
        XCTAssertEqual(f.journal.batches.first?.items.filter { $0.state == .saved }.count, 3)
        XCTAssertFalse(f.coordinator.hasUnknown)
    }

    func testExternalStoreChangeInvalidatesPendingPreview() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        f.gateway.onDidChange?()
        XCTAssertNil(f.coordinator.preview)
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testDurablePendingIntentExistsBeforeEachNativeCreate() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        let journalURL = f.journalURL
        f.gateway.beforeCreate = { shift in
            let disk = try ImportJournal(fileURL: journalURL)
            let key = CalendarCoordinator.fingerprint(shift)
            XCTAssertTrue(disk.batches.contains { batch in
                batch.calendarID == "work-exact-id" && batch.sourceID == "icloud-exact-source" &&
                    batch.items.contains { $0.id == key && $0.state == .pending }
            })
        }
        f.coordinator.prepare(draft(count: 2))
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        XCTAssertEqual(f.gateway.createCalls, 2)
    }

    func testPartialUnknownStopsBatchAndReconcileDoesNotCreateAnything() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.gateway.failAtCreate = 2
        f.gateway.failAfterStoring = true
        f.coordinator.prepare(draft(count: 3))
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        XCTAssertEqual(f.gateway.createCalls, 2)
        XCTAssertTrue(f.coordinator.hasUnknown)
        XCTAssertEqual(f.journal.batches.first?.items.map(\.state), [.saved, .unknown, .unattempted])
        f.coordinator.prepare(draft(count: 3))
        XCTAssertNil(f.coordinator.preview)
        f.coordinator.reconcile()
        XCTAssertEqual(f.gateway.createCalls, 2)
        XCTAssertFalse(f.coordinator.hasUnknown)
        XCTAssertEqual(f.journal.batches.first?.items.map(\.state), [.saved, .saved, .unattempted])
    }

    func testUnknownSurvivesRestartAndAbsentEventRemainsBlocked() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.gateway.failAtCreate = 1
        f.coordinator.prepare(draft())
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        XCTAssertTrue(f.coordinator.hasUnknown)
        let loaded = try ImportJournal(fileURL: f.journalURL)
        let restarted = CalendarCoordinator(gateway: f.gateway, journal: loaded)
        XCTAssertTrue(restarted.hasUnknown)
        await connect(restarted)
        restarted.reconcile()
        XCTAssertTrue(restarted.hasUnknown)
        restarted.prepare(draft())
        XCTAssertNil(restarted.preview)
        XCTAssertEqual(f.gateway.createCalls, 1)
    }

    func testSuccessfulSaveWithoutFreshVisibilityStaysUnknownUntilReadOnlyReconcile() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.gateway.acknowledgeWithoutPersisting = true
        f.coordinator.prepare(draft(count: 2))
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))

        // A normal save acknowledgement alone cannot confirm a persisted event.
        XCTAssertEqual(f.gateway.createCalls, 1)
        XCTAssertTrue(f.gateway.observed.isEmpty)
        XCTAssertEqual(f.gateway.notYetVisible.count, 1)
        XCTAssertTrue(f.coordinator.hasUnknown)
        XCTAssertEqual(f.journal.batches.first?.items.map(\.state), [.unknown, .unattempted])
        f.coordinator.reconcile()
        XCTAssertTrue(f.coordinator.hasUnknown)
        f.coordinator.prepare(draft(count: 2))
        XCTAssertNil(f.coordinator.preview)
        XCTAssertEqual(f.gateway.createCalls, 1)

        // Later fresh visibility may resolve the existing intent, never replay it.
        f.gateway.observed = f.gateway.notYetVisible
        f.coordinator.reconcile()
        XCTAssertFalse(f.coordinator.hasUnknown)
        XCTAssertEqual(f.journal.batches.first?.items.map(\.state), [.saved, .unattempted])
        XCTAssertEqual(f.gateway.createCalls, 1)
    }

    func testWrongObservedInstantsCannotConfirmUnknownWrite() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.gateway.observedTimeOffset = 60
        f.coordinator.prepare(draft())
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        XCTAssertTrue(f.coordinator.hasUnknown)
        f.coordinator.reconcile()
        XCTAssertTrue(f.coordinator.hasUnknown)
        XCTAssertEqual(f.gateway.createCalls, 1)
    }

    func testDisconnectRevokesSessionWithoutClaimingOSRevocation() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        let preview = try XCTUnwrap(f.coordinator.preview)
        f.coordinator.disconnect()
        XCTAssertTrue(f.coordinator.choices.isEmpty)
        XCTAssertTrue(f.gateway.hasFullAccess)
        await f.coordinator.execute(preview)
        XCTAssertEqual(f.gateway.createCalls, 0)
    }

    func testSavedFingerprintSurvivesRestartWithoutAutomaticRetry() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.coordinator.prepare(draft())
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        f.gateway.observed = []
        let restarted = CalendarCoordinator(gateway: f.gateway,
                                            journal: try ImportJournal(fileURL: f.journalURL))
        await connect(restarted)
        restarted.prepare(draft())
        XCTAssertNil(restarted.preview)
        XCTAssertEqual(f.gateway.createCalls, 1)
    }

    func testMalformedJournalIsRejected() throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        try Data("broken".utf8).write(to: f.journalURL, options: .atomic)
        XCTAssertThrowsError(try ImportJournal(fileURL: f.journalURL))
    }

    func testSharedFingerprintAndNativeMarkerMatchPortableGolden() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        let shift = try XCTUnwrap(ScheduleValidator.resolve(draft()).first)
        let digest = "13ce6741b043fb5d4af6ef5b3895ca6a839e749284efa2787f8a93ef8436ffad"
        XCTAssertEqual(CalendarCoordinator.fingerprint(shift), digest)
        f.coordinator.prepare(draft())
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        XCTAssertEqual(f.gateway.observed.first?.marker?.absoluteString,
                       "satori-calendar://shift/v1/" + digest)
    }

    func testFingerprintUsesInstantsAndNormalizedTitleAcrossTimeZones() throws {
        var moscow = draft()
        moscow.shifts[0].title = "Cafe\u{301}"
        var utc = ScheduleDraft(year: 2026, month: 11, timeZoneID: "UTC", shifts: [
            ShiftDraft(date: "2026-11-01", start: "06:00", end: "15:00", title: "Café")
        ])
        let first = try XCTUnwrap(ScheduleValidator.resolve(moscow).first)
        let second = try XCTUnwrap(ScheduleValidator.resolve(utc).first)
        XCTAssertEqual(CalendarCoordinator.fingerprint(first), CalendarCoordinator.fingerprint(second))
        utc.shifts[0].title = "Другое событие"
        let third = try XCTUnwrap(ScheduleValidator.resolve(utc).first)
        XCTAssertNotEqual(CalendarCoordinator.fingerprint(first), CalendarCoordinator.fingerprint(third))
    }

    func testOldPhotoTicketAfterResetCannotReplaceNewDraft() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        let ticket = model.beginPhotoLoad()
        model.newDraft()
        let status = model.sourceStatus
        await model.recognize(Data([0]), ticket: ticket)
        XCTAssertEqual(model.sourceStatus, status)
        XCTAssertTrue(model.sourceText.isEmpty)
        XCTAssertTrue(model.shifts.isEmpty)
        XCTAssertFalse(model.recognizing)
    }

    func testOldPhotoTicketAfterFileImportCannotReplaceImportedPlan() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        let ticket = model.beginPhotoLoad()
        let file = f.root.appendingPathComponent("synthetic.json")
        let json = #"{"schema_version":1,"time_zone":"Europe/Moscow","shifts":[{"title":"Работа","start":"2026-11-01T09:00:00+03:00","end":"2026-11-01T18:00:00+03:00"}]}"#
        try Data(json.utf8).write(to: file, options: .atomic)
        model.importFile(file)
        XCTAssertEqual(model.shifts.count, 1)
        XCTAssertTrue(model.datedPlan)
        XCTAssertTrue(model.isReady)
        let status = model.sourceStatus
        await model.recognize(Data([0]), ticket: ticket)
        XCTAssertEqual(model.sourceStatus, status)
        XCTAssertEqual(model.shifts.count, 1)
        XCTAssertTrue(model.isReady)
        XCTAssertFalse(model.recognizing)
    }

    func testSourceEditsInvalidatePreviewAndRequireParseBeforeImport() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        model.year = "2026"
        model.month = "11"
        model.sourceText = "01 09:00-18:00"
        model.parseText()
        XCTAssertTrue(model.isReady)
        await connect(f.coordinator)
        f.coordinator.prepare(model.draft)
        XCTAssertNotNil(f.coordinator.preview)
        model.sourceText = "01 10:00-18:00"
        XCTAssertNil(f.coordinator.preview)
        XCTAssertFalse(model.isReady)
        model.parseText()
        XCTAssertTrue(model.isReady)
        XCTAssertEqual(model.shifts[0].start, "10:00")
    }

    func testTypedTimeCorrectionResolvesValidationWithoutDiscardingRowEdits() throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        model.year = "2026"
        model.month = "11"
        model.sourceText = "01 29:00-18:00"
        model.parseText()
        XCTAssertEqual(model.shifts.count, 1)
        XCTAssertFalse(model.isReady)
        model.shifts[0].start = "09:30"
        XCTAssertTrue(model.isReady)
        XCTAssertEqual(model.shifts[0].start, "09:30")
        XCTAssertEqual(model.sourceText, "01 29:00-18:00")
    }

    func testUnknownOCRLineRemainsBlockingAfterOtherRowEdits() throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        let model = ScheduleViewModel(calendar: f.coordinator)
        model.year = "2026"
        model.month = "11"
        model.sourceText = "01 09:00-18:00\n02 НЕИЗВЕСТНЫЙ"
        model.parseText()
        XCTAssertFalse(model.issues.isEmpty)
        XCTAssertFalse(model.isReady)
        model.shifts[0].start = "09:30"
        XCTAssertFalse(model.isReady)
        XCTAssertFalse(model.issues.isEmpty)
    }

    func testReconcileRejectsChangedTitleEvenWhenMarkerAndInstantsMatch() async throws {
        let f = try fixture()
        defer { try? FileManager.default.removeItem(at: f.root) }
        await connect(f.coordinator)
        f.gateway.failAtCreate = 1
        f.gateway.failAfterStoring = true
        f.coordinator.prepare(draft())
        await f.coordinator.execute(try XCTUnwrap(f.coordinator.preview))
        XCTAssertTrue(f.coordinator.hasUnknown)
        let original = try XCTUnwrap(f.gateway.observed.first)
        f.gateway.observed[0] = CalendarObservation(id: original.id, title: "Изменённое событие",
                                                   start: original.start, end: original.end,
                                                   marker: original.marker)
        f.coordinator.reconcile()
        XCTAssertTrue(f.coordinator.hasUnknown)
        XCTAssertEqual(f.gateway.createCalls, 1)
        f.gateway.observed[0] = original
        f.coordinator.reconcile()
        XCTAssertFalse(f.coordinator.hasUnknown)
        XCTAssertEqual(f.gateway.createCalls, 1)
    }
}

@MainActor private final class FakeCalendarGateway: CalendarGateway {
    var hasFullAccess = true
    var onDidChange: (() -> Void)?
    var calendarAvailable = true
    var observed: [CalendarObservation] = []
    var accessRequests = 0
    var catalogReads = 0
    var eventReads = 0
    var createCalls = 0
    var failAtCreate: Int?
    var failAfterStoring = false
    var notifyDuringCreate = false
    var acknowledgeWithoutPersisting = false
    var notYetVisible: [CalendarObservation] = []
    var observedTimeOffset: TimeInterval = 0
    var beforeCreate: ((ResolvedShift) throws -> Void)?
    let target = CalendarChoice(id: "work-exact-id", sourceID: "icloud-exact-source",
                                title: "Работа", source: "iCloud (synthetic)")

    func requestAccess() async throws -> Bool {
        accessRequests += 1
        return hasFullAccess
    }

    func calendars() -> [CalendarChoice] {
        catalogReads += 1
        return calendarAvailable ? [target] : []
    }

    func validatedCalendar(_ choice: CalendarChoice) -> Bool {
        hasFullAccess && calendarAvailable && choice.id == target.id && choice.sourceID == target.sourceID
    }

    func events(start: Date, end: Date, calendar: CalendarChoice) throws -> [CalendarObservation] {
        guard validatedCalendar(calendar) else { throw CalendarGatewayError.unavailable }
        eventReads += 1
        return observed.filter { $0.start < end && $0.end > start }
    }

    func create(_ shift: ResolvedShift, calendar: CalendarChoice, marker: URL) throws {
        guard validatedCalendar(calendar) else { throw CalendarGatewayError.unavailable }
        try beforeCreate?(shift)
        createCalls += 1
        let failing = failAtCreate == createCalls
        if failing && !failAfterStoring { throw CalendarGatewayError.unavailable }
        let event = CalendarObservation(id: "synthetic-event-\(createCalls)", title: shift.title,
                                        start: shift.startDate.addingTimeInterval(observedTimeOffset),
                                        end: shift.endDate.addingTimeInterval(observedTimeOffset), marker: marker)
        if acknowledgeWithoutPersisting { notYetVisible.append(event) }
        else { observed.append(event) }
        if notifyDuringCreate { onDidChange?() }
        if failing { throw CalendarGatewayError.unavailable }
    }
}

import EventKit
import Foundation
import ScheduleDomain

struct CalendarObservation {
    let id: String?
    let title: String
    let start: Date
    let end: Date
    let marker: URL?
}

@MainActor protocol CalendarGateway: AnyObject {
    var hasFullAccess: Bool { get }
    var onDidChange: (() -> Void)? { get set }
    func requestAccess() async throws -> Bool
    func calendars() -> [CalendarChoice]
    func validatedCalendar(_ choice: CalendarChoice) -> Bool
    func events(start: Date, end: Date, calendar: CalendarChoice) throws -> [CalendarObservation]
    func create(_ shift: ResolvedShift, calendar: CalendarChoice, marker: URL) throws
}

enum CalendarGatewayError: Error { case unavailable, resultLimit }

/// The only native Calendar writer. No update, delete, invitation or account setup API is exposed.
@MainActor final class NativeCalendarGateway: CalendarGateway {
    private let store = EKEventStore()
    private var observer: NSObjectProtocol?
    var onDidChange: (() -> Void)?

    init() {
        observer = NotificationCenter.default.addObserver(forName: .EKEventStoreChanged,
                                                         object: store, queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in self?.onDidChange?() }
        }
    }

    var hasFullAccess: Bool { EKEventStore.authorizationStatus(for: .event) == .fullAccess }

    func requestAccess() async throws -> Bool { try await store.requestFullAccessToEvents() }

    func calendars() -> [CalendarChoice] {
        guard hasFullAccess else { return [] }
        return store.calendars(for: .event).filter {
            $0.title == "Работа" && $0.allowsContentModifications && $0.source.sourceType == .calDAV
        }.map {
            CalendarChoice(id: $0.calendarIdentifier, sourceID: $0.source.sourceIdentifier,
                           title: $0.title, source: $0.source.title)
        }
    }

    private func nativeCalendar(_ choice: CalendarChoice, in eventStore: EKEventStore) -> EKCalendar? {
        guard hasFullAccess, let result = eventStore.calendar(withIdentifier: choice.id),
              result.calendarIdentifier == choice.id,
              result.source.sourceIdentifier == choice.sourceID,
              result.title == "Работа", result.allowsContentModifications,
              result.source.sourceType == .calDAV else { return nil }
        return result
    }

    func validatedCalendar(_ choice: CalendarChoice) -> Bool { nativeCalendar(choice, in: store) != nil }

    func events(start: Date, end: Date, calendar: CalendarChoice) throws -> [CalendarObservation] {
        guard hasFullAccess else { throw CalendarGatewayError.unavailable }
        // A writer's cached EKEvent is not persistence evidence. Resolve the exact target
        // and fetch through a new store for every preflight, readback and reconciliation.
        let readStore = EKEventStore()
        guard let target = nativeCalendar(calendar, in: readStore) else { throw CalendarGatewayError.unavailable }
        let predicate = readStore.predicateForEvents(withStart: start.addingTimeInterval(-1),
                                                    end: end.addingTimeInterval(1), calendars: [target])
        var result: [CalendarObservation] = []
        var exceeded = false
        var invalid = false
        readStore.enumerateEvents(matching: predicate) { event, stop in
            guard event.calendar?.calendarIdentifier == calendar.id,
                  event.calendar?.source.sourceIdentifier == calendar.sourceID,
                  let start = event.startDate, let end = event.endDate else {
                invalid = true
                stop.pointee = true
                return
            }
            guard result.count < 200 else {
                exceeded = true
                stop.pointee = true
                return
            }
            result.append(CalendarObservation(id: event.eventIdentifier, title: event.title ?? "",
                                               start: start, end: end,
                                               marker: event.url))
        }
        guard !invalid else { throw CalendarGatewayError.unavailable }
        guard !exceeded else { throw CalendarGatewayError.resultLimit }
        return result
    }

    func create(_ shift: ResolvedShift, calendar: CalendarChoice, marker: URL) throws {
        guard let target = nativeCalendar(calendar, in: store) else { throw CalendarGatewayError.unavailable }
        let event = EKEvent(eventStore: store)
        event.calendar = target
        event.title = shift.title
        event.startDate = shift.startDate
        event.endDate = shift.endDate
        event.timeZone = TimeZone(identifier: shift.timeZoneID)
        event.url = marker
        event.alarms = []
        try store.save(event, span: .thisEvent, commit: true)
    }
}

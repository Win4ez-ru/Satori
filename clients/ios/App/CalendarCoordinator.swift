import Combine
import CryptoKit
import Foundation
import ScheduleDomain

struct CalendarChoice: Identifiable {
    let id: String
    let sourceID: String
    let title: String
    let source: String
}

struct ImportPreview: Identifiable {
    let id: UUID
    let digest: String
    let calendar: CalendarChoice
    let shifts: [ResolvedShift]
    let expiresAt: Date
    let generation: Int
}

enum CalendarFailure: Error { case notConnected, changed, duplicates, conflicts, tooMany, journal, unknown }

@MainActor final class CalendarCoordinator: ObservableObject {
    @Published private(set) var choices: [CalendarChoice] = []
    @Published var selectedID = "" { didSet { invalidatePreview() } }
    @Published var confirmedICloud = false { didSet { invalidatePreview() } }
    @Published private(set) var preview: ImportPreview?
    @Published private(set) var busy = false
    @Published private(set) var status = "Календарь не подключён."
    @Published private(set) var hasUnknown = false
    private let gateway: any CalendarGateway
    private var journal: ImportJournal?
    private var generation = 0
    private var grantExpires = Date.distantPast

    init(gateway: (any CalendarGateway)? = nil, journal: ImportJournal? = nil) {
        self.gateway = gateway ?? NativeCalendarGateway()
        do {
            self.journal = try journal ?? ImportJournal()
            hasUnknown = self.journal?.hasUnknown ?? false
            if hasUnknown { status = "Есть незавершённая запись. Сначала проверь её результат." }
        } catch { status = "Журнал добавлений недоступен. Запись заблокирована." }
        self.gateway.onDidChange = { [weak self] in
            guard let self else { return }
            if !self.busy { self.invalidatePreview() }
        }
    }

    func invalidatePreview() {
        generation += 1
        preview = nil
    }

    func dismissPreview() { preview = nil }

    func connect() async {
        guard !busy else { return }
        invalidatePreview()
        let token = generation
        busy = true
        defer { busy = false }
        do {
            let granted = try await gateway.requestAccess()
            guard token == generation else { return }
            guard granted, gateway.hasFullAccess else {
                status = "Доступ не разрешён. Разреши его в настройках iPhone, если хочешь продолжить."
                return
            }
            choices = gateway.calendars()
            selectedID = ""
            confirmedICloud = false
            grantExpires = Date().addingTimeInterval(15 * 60)
            status = choices.isEmpty
                ? "Нет доступного для записи календаря «Работа» в CalDAV. Проверь iCloud в приложении «Календарь»."
                : "Выбери точный календарь «Работа» и проверь его учётную запись."
        } catch { status = "Не удалось получить доступ к календарю. Запись не выполнялась." }
    }

    func disconnect() {
        invalidatePreview()
        choices = []
        selectedID = ""
        confirmedICloud = false
        grantExpires = .distantPast
        status = "Отключено в Сатори. Системный доступ меняется в настройках iPhone."
    }

    private func calendar(_ choice: CalendarChoice) throws -> CalendarChoice {
        guard Date() < grantExpires, gateway.hasFullAccess,
              confirmedICloud, selectedID == choice.id,
              gateway.validatedCalendar(choice) else { throw CalendarFailure.notConnected }
        return choice
    }

    static func fingerprint(_ shift: ResolvedShift) -> String {
        fingerprint(title: shift.title, start: shift.startDate, end: shift.endDate)
    }

    static func fingerprint(title: String, start: Date, end: Date) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        let canonical = "satori-shift-v1\n" + formatter.string(from: start) + "\n" +
            formatter.string(from: end) + "\n" + title.precomposedStringWithCanonicalMapping
        return SHA256.hash(data: Data(canonical.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    private func marker(_ fingerprint: String) -> URL {
        URL(string: "satori-calendar://shift/v1/\(fingerprint)")!
    }

    private func events(start: Date, end: Date, calendar: CalendarChoice) throws -> [CalendarObservation] {
        let result = try gateway.events(start: start, end: end, calendar: calendar)
        guard result.count <= 200 else { throw CalendarFailure.tooMany }
        return result
    }

    private func isDuplicate(_ shift: ResolvedShift, calendar: CalendarChoice) throws -> Bool {
        let key = Self.fingerprint(shift)
        if journal?.hasAttempted(key, calendarID: calendar.id) != false { return true }
        let existing = try events(start: shift.startDate, end: shift.endDate, calendar: calendar)
        if existing.contains(where: {
            $0.marker == marker(key) || ($0.title == shift.title && $0.start == shift.startDate &&
                                      $0.end == shift.endDate)
        }) { return true }
        if existing.contains(where: { $0.start < shift.endDate && $0.end > shift.startDate }) {
            throw CalendarFailure.conflicts
        }
        return false
    }

    func prepare(_ draft: ScheduleDraft) {
        invalidatePreview()
        guard !busy, let journal, !journal.hasUnknown else {
            status = "Сначала сверка незавершённой записи; журнал должен быть доступен."
            return
        }
        do {
            guard let choice = choices.first(where: { $0.id == selectedID }) else {
                throw CalendarFailure.notConnected
            }
            let target = try calendar(choice)
            let shifts = try ScheduleValidator.resolve(draft)
            for shift in shifts {
                if try isDuplicate(shift, calendar: target) { throw CalendarFailure.duplicates }
            }
            let content = try ScheduleValidator.canonicalContent(draft)
            let digest = SHA256.hash(data: Data((choice.id + "\n" + choice.sourceID + "\n" + content).utf8))
                .map { String(format: "%02x", $0) }.joined()
            preview = ImportPreview(id: UUID(), digest: digest, calendar: choice, shifts: shifts,
                                    expiresAt: Date().addingTimeInterval(300), generation: generation)
            status = "Проверь окончательный список. Добавление начнётся только по кнопке ниже."
        } catch CalendarFailure.duplicates {
            status = "Найдена уже добавленная или совпадающая смена. Удали её из черновика и проверь список заново."
        } catch CalendarFailure.conflicts {
            status = "В выбранном календаре есть пересекающееся событие. Проверь его и исправь черновик; существующие события Сатори не изменяет."
        } catch CalendarFailure.notConnected {
            status = "Подключись заново, выбери календарь и подтверди учётную запись iCloud."
        } catch { status = "Не удалось подготовить добавление. Проверь смены и доступ к выбранному календарю." }
    }

    func execute(_ accepted: ImportPreview) async {
        guard !busy, let current = preview, current.id == accepted.id,
              current.digest == accepted.digest, current.generation == generation,
              Date() < current.expiresAt, let journal, !journal.hasUnknown else {
            invalidatePreview()
            status = "Подтверждение устарело. Подготовь список заново."
            return
        }
        // Consume before any effect. This exact preview can never execute twice.
        preview = nil
        busy = true
        let token = generation
        defer { busy = false; hasUnknown = journal.hasUnknown }
        var batch = JournalBatch(id: UUID(), calendarID: current.calendar.id,
                                 sourceID: current.calendar.sourceID, previewDigest: current.digest,
                                 createdAt: Date(), items: current.shifts.map {
            JournalItem(id: Self.fingerprint($0), start: $0.startDate, end: $0.endDate, state: .unattempted)
        })
        do {
            let target = try calendar(current.calendar)
            for shift in current.shifts {
                if try isDuplicate(shift, calendar: target) { throw CalendarFailure.duplicates }
            }
            try journal.replace(batch)
            for (index, shift) in current.shifts.enumerated() {
                guard token == generation, Date() < current.expiresAt else { throw CalendarFailure.changed }
                let target = try calendar(current.calendar)
                if try isDuplicate(shift, calendar: target) { throw CalendarFailure.duplicates }
                batch.items[index].state = .pending
                try journal.replace(batch) // Durable intent precedes this one native effect.
                let eventMarker = marker(batch.items[index].id)
                do {
                    try gateway.create(shift, calendar: target, marker: eventMarker)
                    let observed = try events(start: shift.startDate, end: shift.endDate, calendar: target)
                        .filter { $0.marker == eventMarker && $0.start == shift.startDate && $0.end == shift.endDate && $0.title == shift.title }
                    guard observed.count == 1 else { throw CalendarFailure.unknown }
                    batch.items[index].state = .saved
                    batch.items[index].eventIdentifier = observed[0].id
                    try journal.replace(batch)
                } catch {
                    batch.items[index].state = .unknown
                    try? journal.replace(batch)
                    throw CalendarFailure.unknown
                }
                status = "Локально подтверждено: \(index + 1) из \(current.shifts.count)."
                await Task.yield()
            }
            status = "Все \(current.shifts.count) смены видны в календаре iPhone. Открой «Работа» на Mac и проверь доставку через iCloud."
        } catch {
            let count = batch.items.filter { $0.state == .saved }.count
            status = journal.hasUnknown
                ? "Подтверждено локально: \(count). Исход одной записи неизвестен. Повтор заблокирован: нажми «Сверить результат»."
                : "Добавление остановлено. Локально подтверждено: \(count). Проверь календарь и подготовь новый список оставшихся смен."
        }
    }

    func reconcile() {
        invalidatePreview()
        guard !busy, let journal else { return }
        do {
            guard let choice = choices.first(where: { $0.id == selectedID }) else {
                throw CalendarFailure.notConnected
            }
            let target = try calendar(choice)
            for var batch in journal.batches where batch.hasUnknown {
                guard batch.calendarID == choice.id, batch.sourceID == choice.sourceID else { continue }
                for index in batch.items.indices where [.pending, .unknown].contains(batch.items[index].state) {
                    let item = batch.items[index]
                    let found = try events(start: item.start, end: item.end, calendar: target).filter {
                        $0.marker == marker(item.id) && $0.start == item.start && $0.end == item.end &&
                            Self.fingerprint(title: $0.title, start: $0.start, end: $0.end) == item.id
                    }
                    if found.count == 1 {
                        batch.items[index].state = .saved
                        batch.items[index].eventIdentifier = found[0].id
                    }
                }
                try journal.replace(batch)
            }
            hasUnknown = journal.hasUnknown
            status = hasUnknown
                ? "Не все записи найдены в исходном календаре. Повтор остаётся заблокирован. Проверь iCloud вручную; не импортируй тот же список другим способом."
                : "Незавершённые записи найдены локально. Доставку iCloud проверь на Mac."
        } catch { status = "Сверка недоступна. Нужен прежний точный календарь и новый доступ; повтор записи заблокирован." }
    }
}

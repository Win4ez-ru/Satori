import Foundation

public struct ShiftDraft: Codable, Equatable, Identifiable, Sendable {
    public var id = UUID()
    public var date: String
    public var start: String
    public var end: String
    public var endsNextDay: Bool
    public var title: String
    public var endDate: String?
    public var startOffsetSeconds: Int?
    public var endOffsetSeconds: Int?
    public var startSecond: Int
    public var endSecond: Int

    public init(id: UUID = UUID(), date: String, start: String, end: String,
                endsNextDay: Bool = false, title: String = "Работа", endDate: String? = nil,
                startOffsetSeconds: Int? = nil, endOffsetSeconds: Int? = nil,
                startSecond: Int = 0, endSecond: Int = 0) {
        self.id = id
        self.date = date
        self.start = start
        self.end = end
        self.endsNextDay = endsNextDay
        self.title = title
        self.endDate = endDate
        self.startOffsetSeconds = startOffsetSeconds
        self.endOffsetSeconds = endOffsetSeconds
        self.startSecond = startSecond
        self.endSecond = endSecond
    }

    private enum CodingKeys: String, CodingKey {
        case date, start, end, endsNextDay, title, endDate, startOffsetSeconds, endOffsetSeconds, startSecond, endSecond
    }
}

public struct ScheduleDraft: Codable, Equatable, Sendable {
    public var version: Int = 1
    public var year: Int
    public var month: Int
    public var timeZoneID: String
    public var shifts: [ShiftDraft]
    public var datedPlan: Bool

    public init(year: Int, month: Int, timeZoneID: String, shifts: [ShiftDraft] = [], datedPlan: Bool = false) {
        self.year = year
        self.month = month
        self.timeZoneID = timeZoneID
        self.shifts = shifts
        self.datedPlan = datedPlan
    }
}

public struct ResolvedShift: Equatable, Identifiable, Sendable {
    public let id: UUID
    public let title: String
    public let startDate: Date
    public let endDate: Date
    public let timeZoneID: String
}

public struct ScheduleError: Error, LocalizedError, Equatable, Sendable {
    public let message: String
    public init(_ message: String) { self.message = message }
    public var errorDescription: String? { message }
}

public enum ScheduleValidator {
    public static let maximumShifts = 100

    public static func resolve(_ draft: ScheduleDraft) throws -> [ResolvedShift] {
        guard draft.version == 1 else { throw ScheduleError("Неизвестная версия графика.") }
        guard (1900...2200).contains(draft.year), (1...12).contains(draft.month) else {
            throw ScheduleError("Укажи год 1900–2200 и месяц 1–12.")
        }
        let explicitUTCNames: Set<String> = ["Etc/UTC", "Etc/GMT", "UTC"]
        guard (TimeZone.knownTimeZoneIdentifiers.contains(draft.timeZoneID) || explicitUTCNames.contains(draft.timeZoneID)),
              let zone = TimeZone(identifier: draft.timeZoneID) else {
            throw ScheduleError("Укажи известный часовой пояс IANA, например Europe/Moscow.")
        }
        guard (1...maximumShifts).contains(draft.shifts.count) else {
            throw ScheduleError("График должен содержать от 1 до 100 смен.")
        }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = zone
        var result: [ResolvedShift] = []
        var ids = Set<UUID>()
        for (index, shift) in draft.shifts.enumerated() {
            guard ids.insert(shift.id).inserted else { throw ScheduleError("Повторный идентификатор смены.") }
            guard validTitle(shift.title) else {
                throw ScheduleError("Смена \(index + 1): название должно содержать 1–120 символов без управляющих знаков.")
            }
            let components = try dateParts(shift.date)
            guard draft.datedPlan || (components.year == draft.year && components.month == draft.month) else {
                throw ScheduleError("Смена \(index + 1): дата вне выбранного месяца и года.")
            }
            guard draft.datedPlan || (shift.startOffsetSeconds == nil && shift.endOffsetSeconds == nil && shift.endDate == nil
                                     && shift.startSecond == 0 && shift.endSecond == 0) else {
                throw ScheduleError("Явные даты конца, секунды и UTC-смещения доступны только для датированного плана.")
            }
            let start = try instant(date: components, time: shift.start, calendar: calendar,
                                    second: shift.startSecond, offsetSeconds: shift.startOffsetSeconds)
            var endDay = components
            if let explicitEnd = shift.endDate {
                endDay = try dateParts(explicitEnd)
            } else if shift.endsNextDay {
                var noon = components
                noon.hour = 12
                guard let day = calendar.date(from: noon),
                      let next = calendar.date(byAdding: .day, value: 1, to: day) else {
                    throw ScheduleError("Не удалось определить следующий день.")
                }
                endDay = calendar.dateComponents([.year, .month, .day], from: next)
            }
            let end = try instant(date: endDay, time: shift.end, calendar: calendar,
                                  second: shift.endSecond, offsetSeconds: shift.endOffsetSeconds)
            guard end > start, end.timeIntervalSince(start) <= 36 * 3600 else {
                throw ScheduleError("Смена \(index + 1): конец должен быть после начала, длительность не больше 36 часов. Для ночной смены включи следующий день.")
            }
            result.append(ResolvedShift(id: shift.id, title: shift.title, startDate: start,
                                        endDate: end, timeZoneID: draft.timeZoneID))
        }
        result.sort { $0.startDate < $1.startDate }
        if let first = result.first, let last = result.last,
           last.endDate.timeIntervalSince(first.startDate) > 62 * 86400 {
            throw ScheduleError("План охватывает больше 62 суток.")
        }
        for pair in zip(result, result.dropFirst()) where pair.1.startDate < pair.0.endDate {
            throw ScheduleError("Есть повторные или пересекающиеся смены. Исправь их перед добавлением.")
        }
        return result
    }

    /// Stable across row ordering and ephemeral UUIDs; callers may hash these UTF-8 bytes.
    public static func canonicalContent(_ draft: ScheduleDraft) throws -> String {
        let resolved = try resolve(draft)
        let rows = resolved.map { row in
            let normalizedTitle = row.title.precomposedStringWithCanonicalMapping
            return [String(Int64(row.startDate.timeIntervalSince1970)),
                    String(Int64(row.endDate.timeIntervalSince1970)),
                    String(normalizedTitle.utf8.count) + ":" + normalizedTitle].joined(separator: "|")
        }
        return "satori.schedule.v1|\(draft.timeZoneID)\n" + rows.joined(separator: "\n")
    }

    static func validTitle(_ title: String) -> Bool {
        !title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && title.unicodeScalars.count <= 120
            && !title.unicodeScalars.contains { CharacterSet.controlCharacters.contains($0) }
    }

    static func dateParts(_ date: String) throws -> DateComponents {
        guard date.range(of: #"^\d{4}-\d{2}-\d{2}$"#, options: .regularExpression) != nil else {
            throw ScheduleError("Дата должна иметь формат ГГГГ-ММ-ДД.")
        }
        let parts = date.split(separator: "-").compactMap { Int($0) }
        guard parts.count == 3, (1900...2200).contains(parts[0]), (1...12).contains(parts[1]),
              (1...31).contains(parts[2]) else { throw ScheduleError("Недопустимая дата.") }
        return DateComponents(year: parts[0], month: parts[1], day: parts[2])
    }

    static func instant(date: DateComponents, time: String, calendar: Calendar,
                        second: Int = 0, offsetSeconds: Int? = nil) throws -> Date {
        guard time.range(of: #"^\d{2}:\d{2}$"#, options: .regularExpression) != nil else {
            throw ScheduleError("Время должно иметь формат ЧЧ:ММ.")
        }
        let parts = time.split(separator: ":").compactMap { Int($0) }
        guard parts.count == 2, (0...23).contains(parts[0]), (0...59).contains(parts[1]), (0...59).contains(second) else {
            throw ScheduleError("Недопустимое время.")
        }
        var components = date
        components.hour = parts[0]
        components.minute = parts[1]
        components.second = second
        let fields: Set<Calendar.Component> = [.year, .month, .day, .hour, .minute, .second]
        if let offsetSeconds {
            guard (-14 * 3600...14 * 3600).contains(offsetSeconds), offsetSeconds % 60 == 0 else {
                throw ScheduleError("Недопустимое UTC-смещение.")
            }
            var utc = Calendar(identifier: .gregorian)
            utc.timeZone = TimeZone(secondsFromGMT: 0)!
            guard let civil = utc.date(from: components), utc.dateComponents(fields, from: civil) == components else {
                throw ScheduleError("Несуществующая дата.")
            }
            let candidate = civil.addingTimeInterval(-Double(offsetSeconds))
            guard calendar.timeZone.secondsFromGMT(for: candidate) == offsetSeconds,
                  calendar.dateComponents(fields, from: candidate) == components else {
                throw ScheduleError("UTC-смещение не соответствует часовому поясу в указанную дату.")
            }
            return candidate
        }
        guard let candidate = calendar.date(from: components),
              calendar.dateComponents(fields, from: candidate) == components else {
            throw ScheduleError("Несуществующая дата или время при переводе часов.")
        }
        let anchor = candidate.addingTimeInterval(-172800)
        guard let first = calendar.nextDate(after: anchor, matching: components,
                                            matchingPolicy: .strict, repeatedTimePolicy: .first),
              let last = calendar.nextDate(after: anchor, matching: components,
                                           matchingPolicy: .strict, repeatedTimePolicy: .last),
              first == last else {
            throw ScheduleError("Неоднозначное местное время при переводе часов. Укажи другое время.")
        }
        return first
    }
}

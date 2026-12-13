import Foundation

public struct ShiftLegend: Equatable, Sendable {
    public var start: String
    public var end: String
    public var endsNextDay: Bool
    public init(start: String, end: String, endsNextDay: Bool = false) {
        self.start = start
        self.end = end
        self.endsNextDay = endsNextDay
    }
}

public struct TextParseResult: Sendable {
    public let draft: ScheduleDraft
    public let issues: [String]
    public let unresolvedIssues: [String]
}

public enum ScheduleParser {
    public static let maximumInputBytes = 262144

    public static func parseText(_ text: String, year: Int, month: Int,
                                 timeZoneID: String, legend: [String: ShiftLegend] = [:],
                                 datedPlan: Bool = false) -> TextParseResult {
        var draft = ScheduleDraft(year: year, month: month, timeZoneID: timeZoneID, datedPlan: datedPlan)
        var issues: [String] = []
        guard text.utf8.count <= maximumInputBytes else {
            return TextParseResult(draft: draft, issues: ["Текст превышает 256 КиБ."], unresolvedIssues: ["Текст превышает 256 КиБ."])
        }
        let lines = text.components(separatedBy: .newlines)
        guard lines.count <= 512 else {
            return TextParseResult(draft: draft, issues: ["Текст содержит больше 512 строк."], unresolvedIssues: ["Текст содержит больше 512 строк."])
        }
        for (index, raw) in lines.enumerated() {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.isEmpty { continue }
            if let groups = captures(#"^(\d{1,2})\.(\d{2})\.(\d{4})\s+(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})(\s+\+1)?$"#, line),
               let day = Int(groups[0]), let explicitMonth = Int(groups[1]), let explicitYear = Int(groups[2]) {
                draft.shifts.append(ShiftDraft(date: isoDate(explicitYear, explicitMonth, day),
                                               start: groups[3], end: groups[4], endsNextDay: !groups[5].isEmpty))
            } else if let groups = captures(#"^(\d{1,2})\s+(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})(\s+\+1)?$"#, line),
                      let day = Int(groups[0]) {
                draft.shifts.append(ShiftDraft(date: isoDate(year, month, day), start: groups[1],
                                               end: groups[2], endsNextDay: !groups[3].isEmpty))
            } else if let groups = captures(#"^(\d{1,2})\s+(\S+)$"#, line), let day = Int(groups[0]),
                      let item = legend[groups[1]] {
                draft.shifts.append(ShiftDraft(date: isoDate(year, month, day), start: item.start,
                                               end: item.end, endsNextDay: item.endsNextDay))
            } else {
                issues.append("Строка \(index + 1): не распознана дата, время или код. Исправь строку либо добавь код в легенду.")
            }
        }
        let unresolvedIssues = issues
        do { _ = try ScheduleValidator.resolve(draft) }
        catch { issues.append((error as? ScheduleError)?.message ?? "График не прошёл проверку.") }
        return TextParseResult(draft: draft, issues: issues, unresolvedIssues: unresolvedIssues)
    }

    public static func parseJSON(_ data: Data) throws -> ScheduleDraft {
        guard data.count <= maximumInputBytes else { throw ScheduleError("Файл превышает 256 КиБ.") }
        do {
            var scanner = UniqueKeyScanner(data: data)
            try scanner.check()
            guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  Set(object.keys) == Set(["schema_version", "time_zone", "shifts"]),
                  let rows = object["shifts"] as? [[String: Any]], rows.count <= ScheduleValidator.maximumShifts,
                  rows.allSatisfy({ Set($0.keys) == Set(["title", "start", "end"]) }) else {
                throw ScheduleError("JSON содержит неизвестные или отсутствующие поля.")
            }
            let plan = try JSONDecoder().decode(PortablePlan.self, from: data)
            guard plan.schema_version == 1, !plan.shifts.isEmpty else { throw ScheduleError("Неизвестная версия или пустой график.") }
            var shifts: [ShiftDraft] = []
            for row in plan.shifts {
                let start = try parseOffsetDate(row.start)
                let end = try parseOffsetDate(row.end)
                shifts.append(ShiftDraft(date: start.date, start: start.time, end: end.time,
                                         title: row.title, endDate: end.date,
                                         startOffsetSeconds: start.offset, endOffsetSeconds: end.offset,
                                         startSecond: start.second, endSecond: end.second))
            }
            let first = try ScheduleValidator.dateParts(shifts[0].date)
            let draft = ScheduleDraft(year: first.year!, month: first.month!, timeZoneID: plan.time_zone,
                                      shifts: shifts, datedPlan: true)
            _ = try ScheduleValidator.resolve(draft)
            return draft
        } catch let error as ScheduleError { throw error }
        catch { throw ScheduleError("Не удалось прочитать JSON графика версии 1.") }
    }

    public static func exportJSON(_ draft: ScheduleDraft) throws -> Data {
        let rows = try ScheduleValidator.resolve(draft)
        guard let zone = TimeZone(identifier: draft.timeZoneID) else { throw ScheduleError("Неизвестный часовой пояс.") }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = zone
        formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ssXXXXX"
        let shifts = try rows.map { row -> PortablePlan.Row in
            guard zone.secondsFromGMT(for: row.startDate) % 60 == 0, zone.secondsFromGMT(for: row.endDate) % 60 == 0 else {
                throw ScheduleError("Историческое смещение с секундами не поддерживается переносимым JSON.")
            }
            return PortablePlan.Row(title: row.title, start: formatter.string(from: row.startDate), end: formatter.string(from: row.endDate))
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(PortablePlan(schema_version: 1, time_zone: draft.timeZoneID, shifts: shifts))
    }

    private struct PortablePlan: Codable {
        let schema_version: Int
        let time_zone: String
        let shifts: [Row]
        struct Row: Codable { let title: String; let start: String; let end: String }
    }

    private static func parseOffsetDate(_ raw: String) throws -> (date: String, time: String, second: Int, offset: Int) {
        guard let groups = captures(#"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:\d{2})$"#, raw) else {
            throw ScheduleError("JSON требует полностью датированное ISO 8601 время с явным UTC-смещением, без дробных секунд.")
        }
        let second = groups[2].isEmpty ? 0 : Int(groups[2])!
        var offset = 0
        if groups[3] != "Z" {
            let value = groups[3]
            let parts = value.dropFirst().split(separator: ":").compactMap { Int($0) }
            guard parts.count == 2, parts[0] <= 14, parts[1] <= 59,
                  (parts[0] < 14 || parts[1] == 0), value != "-00:00" else {
                throw ScheduleError("Недопустимое или неизвестное UTC-смещение JSON.")
            }
            offset = (parts[0] * 3600 + parts[1] * 60) * (value.first == "-" ? -1 : 1)
        }
        return (groups[0], groups[1], second, offset)
    }

    public static func parseICS(_ text: String, timeZoneID: String? = nil) throws -> ScheduleDraft {
        guard text.utf8.count <= maximumInputBytes else { throw ScheduleError("Файл превышает 256 КиБ.") }
        // The supported subset is intentionally explicit; unsupported calendar semantics are never dropped.
        let physical = text.replacingOccurrences(of: "\r\n", with: "\n").split(separator: "\n", omittingEmptySubsequences: false)
        var lines: [String] = []
        for row in physical {
            let line = String(row)
            guard !line.contains("\r"), !line.contains("\0") else { throw ScheduleError("Недопустимая строка ICS.") }
            if line.hasPrefix(" ") || line.hasPrefix("\t") {
                guard !lines.isEmpty else { throw ScheduleError("Неверное продолжение строки ICS.") }
                lines[lines.count - 1] += line.dropFirst()
            } else if !line.isEmpty { lines.append(line) }
        }
        guard lines.first == "BEGIN:VCALENDAR", lines.last == "END:VCALENDAR" else {
            throw ScheduleError("ICS должен содержать один VCALENDAR.")
        }
        var topKeys = Set<String>()
        var events: [[String: String]] = []
        var event: [String: String]?
        for line in lines.dropFirst().dropLast() {
            if line == "BEGIN:VEVENT" {
                guard event == nil, events.count < ScheduleValidator.maximumShifts else { throw ScheduleError("Недопустимое число или вложение событий ICS.") }
                event = [:]
                continue
            }
            if line == "END:VEVENT" {
                guard let finished = event else { throw ScheduleError("Неверная граница события ICS.") }
                events.append(finished)
                event = nil
                continue
            }
            guard let separator = line.firstIndex(of: ":") else { throw ScheduleError("Неизвестная строка ICS.") }
            let key = String(line[..<separator])
            let value = String(line[line.index(after: separator)...])
            if event != nil {
                let base = key.components(separatedBy: ";")[0]
                guard ["DTSTART", "DTEND", "SUMMARY", "UID", "DTSTAMP", "URL"].contains(base),
                      event?[base] == nil,
                      (base == "DTSTART" || base == "DTEND" || key == base) else {
                    throw ScheduleError("ICS содержит повторные или неподдерживаемые свойства события.")
                }
                if base == "URL", value.range(of: #"^satori-calendar://shift/v1/[0-9a-f]{64}$"#, options: .regularExpression) == nil {
                    throw ScheduleError("ICS содержит неподдерживаемый URL. Разрешён только собственный маркер Сатори без внешнего действия.")
                }
                event?[base] = key + ":" + value
            } else {
                guard ["VERSION", "PRODID", "CALSCALE"].contains(key), topKeys.insert(key).inserted,
                      (key != "VERSION" || value == "2.0"),
                      (key != "CALSCALE" || value == "GREGORIAN") else {
                    throw ScheduleError("ICS содержит неподдерживаемые свойства календаря.")
                }
            }
        }
        guard event == nil, topKeys.contains("VERSION"), !events.isEmpty else {
            throw ScheduleError("ICS не содержит завершённых смен.")
        }
        var draft: ScheduleDraft?
        var utcEncoding: Bool?
        for item in events {
            guard let startRaw = item["DTSTART"], let endRaw = item["DTEND"],
                  let titleRaw = item["SUMMARY"] else { throw ScheduleError("В ICS нужны DTSTART, DTEND и SUMMARY.") }
            let startUTC = startRaw.hasPrefix("DTSTART:") && startRaw.hasSuffix("Z")
            let endUTC = endRaw.hasPrefix("DTEND:") && endRaw.hasSuffix("Z")
            guard startUTC == endUTC, utcEncoding == nil || utcEncoding == startUTC else {
                throw ScheduleError("Смешанные UTC/TZID даты в одном плане ICS не поддерживаются.")
            }
            utcEncoding = startUTC
            let title = try unescapeICS(String(titleRaw.dropFirst("SUMMARY:".count)))
            if startUTC {
                guard let timeZoneID,
                      (TimeZone.knownTimeZoneIdentifiers.contains(timeZoneID) || ["UTC", "Etc/UTC", "Etc/GMT"].contains(timeZoneID)),
                      let zone = TimeZone(identifier: timeZoneID) else {
                    throw ScheduleError("Для UTC-событий ICS явно выбери часовой пояс IANA для просмотра и проверки.")
                }
                let start = try icsUTCDate(startRaw, name: "DTSTART")
                let end = try icsUTCDate(endRaw, name: "DTEND")
                let row = try localShift(title: title, start: start, end: end, zone: zone)
                if draft == nil {
                    let parts = try ScheduleValidator.dateParts(row.date)
                    draft = ScheduleDraft(year: parts.year!, month: parts.month!, timeZoneID: timeZoneID, datedPlan: true)
                }
                draft?.shifts.append(row)
                continue
            }
            let start = try icsDate(startRaw, name: "DTSTART")
            let end = try icsDate(endRaw, name: "DTEND")
            guard start.zone == end.zone else { throw ScheduleError("Разные часовые пояса начала и конца ICS не поддерживаются.") }
            let parts = try ScheduleValidator.dateParts(start.date)
            if draft == nil { draft = ScheduleDraft(year: parts.year!, month: parts.month!, timeZoneID: start.zone) }
            guard draft?.timeZoneID == start.zone else { throw ScheduleError("Все смены должны иметь один часовой пояс.") }
            var calendar = Calendar(identifier: .gregorian)
            guard let zone = TimeZone(identifier: start.zone) else { throw ScheduleError("Неизвестный часовой пояс ICS.") }
            calendar.timeZone = zone
            let startInstant = try ScheduleValidator.instant(date: parts, time: start.time, calendar: calendar)
            let endParts = try ScheduleValidator.dateParts(end.date)
            let endInstant = try ScheduleValidator.instant(date: endParts, time: end.time, calendar: calendar)
            let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: startInstant),
                                               to: calendar.startOfDay(for: endInstant)).day
            guard days == 0 || days == 1 else { throw ScheduleError("ICS поддерживает смены в пределах дня или до следующего дня.") }
            draft?.shifts.append(ShiftDraft(date: start.date, start: start.time, end: end.time,
                                            endsNextDay: days == 1, title: title))
        }
        guard let result = draft else { throw ScheduleError("Пустой ICS.") }
        _ = try ScheduleValidator.resolve(result)
        return result
    }

    private static func icsDate(_ raw: String, name: String) throws -> (zone: String, date: String, time: String) {
        guard let groups = captures("^" + name + #";TZID=([A-Za-z0-9_+\-/]+):(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})00$"#, raw) else {
            throw ScheduleError("ICS требует явный TZID с нулевыми секундами либо полностью датированное UTC-время с выбранным поясом. Плавающее и суточное время не поддерживаются.")
        }
        return (groups[0], "\(groups[1])-\(groups[2])-\(groups[3])", "\(groups[4]):\(groups[5])")
    }

    private static func icsUTCDate(_ raw: String, name: String) throws -> Date {
        guard let groups = captures("^" + name + #":(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$"#, raw),
              let second = Int(groups[5]) else { throw ScheduleError("Недопустимое UTC-время ICS.") }
        let parts = try ScheduleValidator.dateParts("\(groups[0])-\(groups[1])-\(groups[2])")
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        return try ScheduleValidator.instant(date: parts, time: "\(groups[3]):\(groups[4])", calendar: calendar, second: second, offsetSeconds: 0)
    }

    private static func localShift(title: String, start: Date, end: Date, zone: TimeZone) throws -> ShiftDraft {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = zone
        let fields: Set<Calendar.Component> = [.year, .month, .day, .hour, .minute, .second]
        let from = calendar.dateComponents(fields, from: start)
        let to = calendar.dateComponents(fields, from: end)
        let days = calendar.dateComponents([.day], from: calendar.startOfDay(for: start), to: calendar.startOfDay(for: end)).day
        return ShiftDraft(date: isoDate(from.year!, from.month!, from.day!),
                          start: String(format: "%02d:%02d", from.hour!, from.minute!),
                          end: String(format: "%02d:%02d", to.hour!, to.minute!), endsNextDay: days == 1,
                          title: title, endDate: isoDate(to.year!, to.month!, to.day!),
                          startOffsetSeconds: zone.secondsFromGMT(for: start), endOffsetSeconds: zone.secondsFromGMT(for: end),
                          startSecond: from.second!, endSecond: to.second!)
    }

    private static func unescapeICS(_ value: String) throws -> String {
        var result = ""
        var escaped = false
        for character in value {
            if escaped {
                guard ["\\", ",", ";"].contains(character) else { throw ScheduleError("Неподдерживаемая escape-последовательность ICS.") }
                result.append(character)
                escaped = false
            } else if character == "\\" { escaped = true }
            else { result.append(character) }
        }
        guard !escaped else { throw ScheduleError("Незавершённая escape-последовательность ICS.") }
        return result
    }

    private static func isoDate(_ year: Int, _ month: Int, _ day: Int) -> String {
        String(format: "%04d-%02d-%02d", year, month, day)
    }

    private static func captures(_ pattern: String, _ string: String) -> [String]? {
        guard let regex = try? NSRegularExpression(pattern: pattern),
              let match = regex.firstMatch(in: string, range: NSRange(string.startIndex..., in: string)) else { return nil }
        return (1..<match.numberOfRanges).map { index in
            guard let range = Range(match.range(at: index), in: string) else { return "" }
            return String(string[range])
        }
    }
}

/// JSONSerialization accepts repeated keys; a bounded lexical pass rejects them before decoding.
private struct UniqueKeyScanner {
    let bytes: [UInt8]
    var offset = 0
    init(data: Data) { bytes = Array(data) }

    mutating func check() throws {
        try value(depth: 0)
        whitespace()
        guard offset == bytes.count else { throw ScheduleError("Лишние данные после JSON.") }
    }

    mutating func value(depth: Int) throws {
        guard depth <= 16 else { throw ScheduleError("JSON слишком глубоко вложен.") }
        whitespace()
        guard offset < bytes.count else { throw ScheduleError("Незавершённый JSON.") }
        if bytes[offset] == 123 {
            offset += 1
            whitespace()
            var keys = Set<String>()
            if consume(125) { return }
            while true {
                whitespace()
                let key = try string()
                guard keys.insert(key).inserted else { throw ScheduleError("JSON содержит повторный ключ.") }
                whitespace()
                guard consume(58) else { throw ScheduleError("Некорректный JSON.") }
                try value(depth: depth + 1)
                whitespace()
                if consume(125) { return }
                guard consume(44) else { throw ScheduleError("Некорректный JSON.") }
            }
        } else if bytes[offset] == 91 {
            offset += 1
            whitespace()
            if consume(93) { return }
            while true {
                try value(depth: depth + 1)
                whitespace()
                if consume(93) { return }
                guard consume(44) else { throw ScheduleError("Некорректный JSON.") }
            }
        } else if bytes[offset] == 34 { _ = try string() }
        else {
            let start = offset
            while offset < bytes.count && ![9, 10, 13, 32, 44, 93, 125].contains(bytes[offset]) { offset += 1 }
            guard offset > start else { throw ScheduleError("Некорректный JSON.") }
            _ = try JSONSerialization.jsonObject(with: Data(bytes[start..<offset]), options: .fragmentsAllowed)
        }
    }

    mutating func string() throws -> String {
        let start = offset
        guard consume(34) else { throw ScheduleError("JSON-ключ должен быть строкой.") }
        while offset < bytes.count {
            let byte = bytes[offset]
            offset += 1
            if byte == 92 {
                guard offset < bytes.count else { throw ScheduleError("Незавершённая строка JSON.") }
                offset += 1
            } else if byte == 34 {
                guard let result = try JSONSerialization.jsonObject(with: Data(bytes[start..<offset]), options: .fragmentsAllowed) as? String else {
                    throw ScheduleError("Некорректная строка JSON.")
                }
                return result
            }
        }
        throw ScheduleError("Незавершённая строка JSON.")
    }

    mutating func whitespace() {
        while offset < bytes.count && [9, 10, 13, 32].contains(bytes[offset]) { offset += 1 }
    }

    mutating func consume(_ byte: UInt8) -> Bool {
        guard offset < bytes.count, bytes[offset] == byte else { return false }
        offset += 1
        return true
    }
}

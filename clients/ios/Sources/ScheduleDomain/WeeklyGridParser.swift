import Foundation

/// A local Vision observation. Coordinates use Vision's normalized bottom-left origin.
public struct OCRTextObservation: Equatable, Sendable {
    public let text: String
    public let x: Double
    public let y: Double
    public let width: Double
    public let height: Double

    public init(text: String, x: Double, y: Double, width: Double, height: Double) {
        self.text = text
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    fileprivate var centerX: Double { x + width / 2 }
    fileprivate var centerY: Double { y + height / 2 }
    fileprivate var hasValidBounds: Bool {
        [x, y, width, height].allSatisfy(\.isFinite) && x >= 0 && y >= 0 && width > 0 && height > 0
            && x + width <= 1.000001 && y + height <= 1.000001
    }
}

public struct WeeklyGridResult: Sendable {
    public let draft: ScheduleDraft
    /// Extraction ambiguities only; the editor must recompute ScheduleValidator failures live.
    public let issues: [String]
    public let normalizedText: String
}

public enum WeeklyGridParser {
    private struct Header {
        let index: Int
        let observation: OCRTextObservation
        let date: Date
        let dateString: String
        let year: Int
        let month: Int
        let day: Int
    }

    /// Returns nil when an unambiguous seven-day header structure cannot be established.
    public static func parse(_ observations: [OCRTextObservation], timeZoneID: String) -> WeeklyGridResult? {
        guard observations.count <= 1024,
              observations.reduce(0, { $0 + $1.text.utf8.count }) <= ScheduleParser.maximumInputBytes else { return nil }
        let headers = observations.enumerated().compactMap { index, observation in
            header(observation, index: index)
        }
        var groups: [[Header]] = []
        var signatures = Set<String>()
        for anchor in headers {
            let band = headers.filter {
                abs($0.observation.centerY - anchor.observation.centerY)
                    <= max(0.018, min(0.04, max($0.observation.height, anchor.observation.height) * 0.8))
            }.sorted { $0.observation.centerX < $1.observation.centerX }
            guard band.count == 7 else { continue }
            let consecutive = zip(band, band.dropFirst()).allSatisfy {
                $1.date.timeIntervalSince($0.date) == 86400 && $1.observation.centerX - $0.observation.centerX >= 0.025
            }
            guard consecutive else { continue }
            let signature = band.map { String($0.index) }.joined(separator: ",")
            if signatures.insert(signature).inserted { groups.append(band) }
        }
        guard groups.count == 1, let week = groups.first, let first = week.first else { return nil }

        let centers = week.map { $0.observation.centerX }
        let left = max(0, centers[0] - (centers[1] - centers[0]) / 2)
        let right = min(1, centers[6] + (centers[6] - centers[5]) / 2)
        let boundaries = [left] + zip(centers, centers.dropFirst()).map { ($0 + $1) / 2 } + [right]
        let headerBottom = week.map { $0.observation.y }.min()!
        var shifts: [ShiftDraft] = []
        var issues: [String] = []
        var unresolved: [String] = []
        var columnCounts: [Int: Int] = [:]
        for (index, observation) in observations.enumerated() {
            let text = observation.text.trimmingCharacters(in: .whitespacesAndNewlines)
            let ranges = matches(#"(?<!\d)(\d{1,2}:\d{2})\s*[-–—−‑]\s*(\d{1,2}:\d{2})(?!\d)"#, text)
            let insideGrid = observation.hasValidBounds && observation.centerX >= left && observation.centerX <= right
                && observation.y + observation.height < headerBottom
            let timeLike = !matches(#"\d{1,2}\s*[:：]\s*\d{1,2}"#, text).isEmpty
            // A status clock above the headers is not a shift. Any full range anywhere is accounted for.
            guard !ranges.isEmpty || (insideGrid && timeLike) else { continue }
            func reject(_ reason: String) {
                issues.append("Блок \(index + 1): \(reason)")
                unresolved.append(text)
            }
            guard observation.hasValidBounds else {
                reject("некорректные координаты диапазона времени.")
                continue
            }
            guard ranges.count == 1, let range = ranges.first,
                  hasOnlyValidatedDurationSuffix(text, range: range) else {
                reject("время распознано не полностью или в одном блоке несколько диапазонов. Проверь исходный текст.")
                continue
            }
            guard insideGrid else {
                reject("диапазон времени находится вне однозначно определённой сетки недели.")
                continue
            }
            let columns = (0..<7).filter {
                observation.centerX > boundaries[$0] && observation.centerX < boundaries[$0 + 1]
                    && observation.x >= boundaries[$0] - 0.005
                    && observation.x + observation.width <= boundaries[$0 + 1] + 0.005
            }
            guard columns.count == 1, let column = columns.first,
                  let startRange = Range(range.range(at: 1), in: text), let endRange = Range(range.range(at: 2), in: text) else {
                reject("диапазон пересекает границы столбцов или его день неоднозначен.")
                continue
            }
            let start = normalizedTime(String(text[startRange]))
            let end = normalizedTime(String(text[endRange]))
            // A midnight/lower end remains unresolved by validation until the user explicitly confirms next day.
            shifts.append(ShiftDraft(date: week[column].dateString, start: start, end: end, endsNextDay: false))
            columnCounts[column, default: 0] += 1
        }
        if columnCounts.values.contains(where: { $0 > 1 }) {
            issues.append("В одном дне несколько диапазонов: принадлежность смен неоднозначна. Проверь личную строку графика вручную.")
        }
        shifts.sort { ($0.date, $0.start, $0.end) < ($1.date, $1.start, $1.end) }
        let draft = ScheduleDraft(year: first.year, month: first.month, timeZoneID: timeZoneID,
                                  shifts: shifts, datedPlan: true)
        let datedLines = shifts.map { shift -> String in
            let parts = shift.date.split(separator: "-")
            return "\(parts[2]).\(parts[1]).\(parts[0]) \(shift.start)-\(shift.end)"
        }
        return WeeklyGridResult(draft: draft, issues: issues,
                                normalizedText: (datedLines + unresolved).joined(separator: "\n"))
    }

    private static func header(_ observation: OCRTextObservation, index: Int) -> Header? {
        guard observation.hasValidBounds else { return nil }
        let text = observation.text.replacingOccurrences(of: "\u{00a0}", with: " ").lowercased()
        let numeric = matches(#"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)"#, text)
        let russian = matches(#"(?<!\d)(\d{1,2})\s+([а-яё]+)\.?\s*(\d{4})(?!\d)(?:\s*г\.?)?"#, text)
        guard numeric.count + russian.count == 1 else { return nil }
        let match = (numeric + russian)[0]
        func group(_ value: Int) -> String? {
            Range(match.range(at: value), in: text).map { String(text[$0]) }
        }
        guard let dayText = group(1), let middle = group(2), let yearText = group(3),
              let day = Int(dayText), let year = Int(yearText), (1900...2200).contains(year) else { return nil }
        let month: Int?
        if !numeric.isEmpty { month = Int(middle) }
        else { month = months[middle] }
        guard let month, (1...12).contains(month), (1...31).contains(day) else { return nil }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        let components = DateComponents(year: year, month: month, day: day)
        guard let date = calendar.date(from: components), calendar.dateComponents([.year, .month, .day], from: date) == components else { return nil }
        return Header(index: index, observation: observation, date: date,
                      dateString: String(format: "%04d-%02d-%02d", year, month, day), year: year, month: month, day: day)
    }

    private static func matches(_ pattern: String, _ text: String) -> [NSTextCheckingResult] {
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return [] }
        return regex.matches(in: text, range: NSRange(text.startIndex..., in: text))
    }

    private static func normalizedTime(_ time: String) -> String {
        let parts = time.split(separator: ":").compactMap { Int($0) }
        return String(format: "%02d:%02d", parts[0], parts[1])
    }

    /// The supported personal-grid template may append a duration badge such as ` (9)`.
    /// Checking its arithmetic does not authorize a next-day end or repair the parsed time.
    private static func hasOnlyValidatedDurationSuffix(_ text: String, range: NSTextCheckingResult) -> Bool {
        if range.range == NSRange(text.startIndex..., in: text) { return true }
        guard range.range.location == 0, let wholeRange = Range(range.range, in: text),
              let startRange = Range(range.range(at: 1), in: text), let endRange = Range(range.range(at: 2), in: text) else { return false }
        let suffix = String(text[wholeRange.upperBound...])
        guard let badge = matches(#"^\s+\((\d{1,2})\)$"#, suffix).first,
              let numberRange = Range(badge.range(at: 1), in: suffix), let hours = Int(suffix[numberRange]),
              (1...24).contains(hours) else { return false }
        let start = text[startRange].split(separator: ":").compactMap { Int($0) }
        let end = text[endRange].split(separator: ":").compactMap { Int($0) }
        guard start.count == 2, end.count == 2, (0...23).contains(start[0]), (0...59).contains(start[1]),
              (0...23).contains(end[0]), (0...59).contains(end[1]) else { return false }
        var minutes = end[0] * 60 + end[1] - start[0] * 60 - start[1]
        if minutes <= 0 { minutes += 24 * 60 }
        return minutes == hours * 60
    }

    private static let months: [String: Int] = [
        "янв": 1, "январь": 1, "января": 1,
        "фев": 2, "февр": 2, "февраль": 2, "февраля": 2,
        "мар": 3, "март": 3, "марта": 3,
        "апр": 4, "апрель": 4, "апреля": 4,
        "май": 5, "мая": 5,
        "июн": 6, "июнь": 6, "июня": 6,
        "июл": 7, "июль": 7, "июля": 7,
        "авг": 8, "август": 8, "августа": 8,
        "сен": 9, "сент": 9, "сентябрь": 9, "сентября": 9,
        "окт": 10, "октябрь": 10, "октября": 10,
        "ноя": 11, "нояб": 11, "ноябрь": 11, "ноября": 11,
        "дек": 12, "декабрь": 12, "декабря": 12
    ]
}

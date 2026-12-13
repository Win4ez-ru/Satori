import Foundation

/// An explicit selection in Vision's normalized bottom-left coordinates.
public struct NormalizedGridRegion: Equatable, Sendable {
    public var x: Double
    public var y: Double
    public var width: Double
    public var height: Double

    public init(x: Double, y: Double, width: Double, height: Double) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    public var isValid: Bool {
        [x, y, width, height].allSatisfy(\.isFinite) && x >= 0 && y >= 0 && width > 0 && height > 0
            && x + width <= 1.000001 && y + height <= 1.000001
    }
}

/// The import month is a separate human choice; a reviewed week may cross month/year boundaries.
public struct ExplicitScheduleMonth: Equatable, Sendable {
    public var year: Int
    public var month: Int
    public init(year: Int, month: Int) { self.year = year; self.month = month }
}

/// OCR may suggest values in the UI, but it cannot create this object's human confirmation.
public struct EditableWeekScope: Equatable, Sendable {
    /// A fresh ID is required whenever the immutable OCR observation array/generation changes.
    public var sourceID: UUID
    public var dates: [String]
    public var columnBoundaries: [Double]
    public var timeZoneID: String
    public var ignoredObservationIDs: Set<Int>

    public init(sourceID: UUID = UUID(), dates: [String], columnBoundaries: [Double], timeZoneID: String,
                ignoredObservationIDs: Set<Int> = []) {
        self.sourceID = sourceID
        self.dates = dates
        self.columnBoundaries = columnBoundaries
        self.timeZoneID = timeZoneID
        self.ignoredObservationIDs = ignoredObservationIDs
    }

    /// Derives seven civil dates only from a complete explicitly entered week start, never from OCR.
    public static func fromExplicitWeekStart(_ date: String, sourceID: UUID = UUID(), columnBoundaries: [Double],
                                             timeZoneID: String, ignoredObservationIDs: Set<Int> = []) throws -> EditableWeekScope {
        let first = try ReviewedGridParser.civilDate(date)
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar(identifier: .gregorian)
        formatter.timeZone = TimeZone(secondsFromGMT: 0)!
        formatter.dateFormat = "yyyy-MM-dd"
        let dates = (0..<7).map { formatter.string(from: first.addingTimeInterval(Double($0) * 86400)) }
        return EditableWeekScope(sourceID: sourceID, dates: dates, columnBoundaries: columnBoundaries,
                                  timeZoneID: timeZoneID, ignoredObservationIDs: ignoredObservationIDs)
    }

    /// The UI calls this only from the explicit review button. Any later selection edit invalidates the snapshot.
    public func confirmColumns(in region: NormalizedGridRegion, month: ExplicitScheduleMonth) throws -> ConfirmedWeekColumns {
        try ReviewedGridParser.validate(scope: self, region: region, month: month)
        return ConfirmedWeekColumns(scope: self, region: region, month: month)
    }
}

public struct ConfirmedWeekColumns: Equatable, Sendable {
    public let id: UUID
    public let scope: EditableWeekScope
    public let region: NormalizedGridRegion
    public let month: ExplicitScheduleMonth
    fileprivate init(scope: EditableWeekScope, region: NormalizedGridRegion, month: ExplicitScheduleMonth) {
        id = UUID()
        self.scope = scope
        self.region = region
        self.month = month
    }
}

public enum ReviewedGridCandidateKind: String, Sendable { case range, partialTime, unknownText }
public enum ReviewedGridDisposition: String, Sendable {
    case eligible, outsideMonth, ignoredByUser, invalidBounds, boundaryAmbiguous, columnAmbiguous, unrecognized
}

/// Transient source provenance stays separate from editable shift data and is never an instruction or Core evidence.
public struct ReviewedGridCandidate: Identifiable, Sendable {
    public let id: String
    public let sourceID: UUID
    public let observationIndex: Int
    public let originalText: String
    public let bounds: NormalizedGridRegion
    public let kind: ReviewedGridCandidateKind
    public let disposition: ReviewedGridDisposition
    public let column: Int?
    public let shiftID: UUID?
}

public struct ReviewedGridResult: Sendable {
    public let draft: ScheduleDraft
    public let issues: [String]
    public let validationIssues: [String]
    public let candidates: [ReviewedGridCandidate]
    public let columnsConfirmed: Bool
    public let canReviewImport: Bool
    public let normalizedText: String
    public let excludedOutsideRegionCount: Int
    public let excludedOutsideMonthCount: Int
}

public enum ReviewedGridParser {
    public static func parse(_ observations: [OCRTextObservation], scope: EditableWeekScope, region: NormalizedGridRegion,
                             month: ExplicitScheduleMonth, confirmation: ConfirmedWeekColumns? = nil) -> ReviewedGridResult {
        var draft = ScheduleDraft(year: month.year, month: month.month, timeZoneID: scope.timeZoneID, datedPlan: true)
        let confirmed = confirmation?.scope == scope && confirmation?.region == region && confirmation?.month == month
        func invalid(_ message: String) -> ReviewedGridResult {
            ReviewedGridResult(draft: draft, issues: [message], validationIssues: [], candidates: [], columnsConfirmed: false,
                               canReviewImport: false, normalizedText: "", excludedOutsideRegionCount: 0, excludedOutsideMonthCount: 0)
        }
        do { try validate(scope: scope, region: region, month: month) }
        catch { return invalid((error as? ScheduleError)?.message ?? "Не удалось проверить выбранную неделю.") }
        guard observations.count <= 1024, observations.reduce(0, { $0 + $1.text.utf8.count }) <= ScheduleParser.maximumInputBytes else {
            return invalid("Распознанный материал превышает допустимый размер.")
        }
        guard scope.ignoredObservationIDs.allSatisfy({ $0 < observations.count }) else {
            return invalid("Исключённые подписи не соответствуют текущему распознаванию. Проверь выбор заново.")
        }
        var issues: [String] = []
        var candidates: [ReviewedGridCandidate] = []
        var unresolved: [String] = []
        var counts: [Int: Int] = [:]
        var outsideRegion = 0
        var outsideMonth = 0
        for (index, observation) in observations.enumerated() {
            let text = observation.text.trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            let bounds = NormalizedGridRegion(x: observation.x, y: observation.y, width: observation.width, height: observation.height)
            let kind = kind(of: text)
            func record(_ disposition: ReviewedGridDisposition, column: Int? = nil, shiftID: UUID? = nil) {
                candidates.append(ReviewedGridCandidate(id: scope.sourceID.uuidString.lowercased() + ":" + String(index),
                                                        sourceID: scope.sourceID, observationIndex: index, originalText: observation.text,
                                                        bounds: bounds, kind: kind, disposition: disposition, column: column, shiftID: shiftID))
            }
            func reject(_ message: String, disposition: ReviewedGridDisposition, column: Int? = nil) {
                issues.append("Блок \(index + 1): \(message)")
                unresolved.append(text)
                record(disposition, column: column)
            }
            guard bounds.isValid else {
                reject("неизвестны допустимые координаты. Уточни выделение или исправь график вручную.", disposition: .invalidBounds)
                continue
            }
            guard intersects(bounds, region) else { outsideRegion += 1; continue }
            guard strictlyContains(region, bounds) else {
                reject("текст касается границы выделенной области или обрезан ею. Уточни область.", disposition: .boundaryAmbiguous)
                continue
            }
            let columns = (0..<7).filter {
                bounds.x > scope.columnBoundaries[$0] + 0.000001
                    && bounds.x + bounds.width < scope.columnBoundaries[$0 + 1] - 0.000001
            }
            guard columns.count == 1, let column = columns.first else {
                reject("текст пересекает границу дней. Проверь вертикальные разделители.", disposition: .columnAmbiguous)
                continue
            }
            let date = scope.dates[column]
            let parts = date.split(separator: "-").compactMap { Int($0) }
            guard parts[0] == month.year && parts[1] == month.month else {
                outsideMonth += 1
                record(.outsideMonth, column: column)
                continue
            }
            if scope.ignoredObservationIDs.contains(index) {
                guard kind == .unknownText else {
                    reject("диапазон или неполное время нельзя скрыть как подпись. Уточни область или исправь данные вручную.", disposition: .unrecognized, column: column)
                    continue
                }
                record(.ignoredByUser, column: column)
                continue
            }
            guard let times = range(in: text) else {
                reject("не распознан полный диапазон или код смены неизвестен. Исправь данные либо явно исключи отдельную подпись.", disposition: .unrecognized, column: column)
                continue
            }
            let shift = ShiftDraft(date: date, start: times.start, end: times.end, endsNextDay: false)
            draft.shifts.append(shift)
            counts[column, default: 0] += 1
            record(.eligible, column: column, shiftID: shift.id)
        }
        if counts.values.contains(where: { $0 > 1 }) {
            issues.append("В одном выбранном дне несколько диапазонов. Уточни личную строку или область; принадлежность смен не определяется по именам.")
        }
        draft.shifts.sort { ($0.date, $0.start, $0.end) < ($1.date, $1.start, $1.end) }
        var validationIssues: [String] = []
        do { _ = try ScheduleValidator.resolve(draft) }
        catch { validationIssues.append((error as? ScheduleError)?.message ?? "Смены требуют исправления.") }
        let lines = draft.shifts.map { row -> String in
            let parts = row.date.split(separator: "-")
            return "\(parts[2]).\(parts[1]).\(parts[0]) \(row.start)-\(row.end)"
        }
        return ReviewedGridResult(draft: draft, issues: issues, validationIssues: validationIssues, candidates: candidates,
                                  columnsConfirmed: confirmed, canReviewImport: confirmed && issues.isEmpty && validationIssues.isEmpty,
                                  normalizedText: (lines + unresolved).joined(separator: "\n"),
                                  excludedOutsideRegionCount: outsideRegion, excludedOutsideMonthCount: outsideMonth)
    }

    fileprivate static func validate(scope: EditableWeekScope, region: NormalizedGridRegion, month: ExplicitScheduleMonth) throws {
        guard region.isValid else { throw ScheduleError("Явно выдели допустимую область личных смен.") }
        guard (1900...2200).contains(month.year), (1...12).contains(month.month) else {
            throw ScheduleError("Явно выбери год и месяц импорта.")
        }
        guard scope.dates.count == 7 else { throw ScheduleError("Нужно явно указать семь полных дат столбцов.") }
        let dates = try scope.dates.map(civilDate)
        guard zip(dates, dates.dropFirst()).allSatisfy({ $1.timeIntervalSince($0) == 86400 }) else {
            throw ScheduleError("Семь дат должны идти подряд слева направо.")
        }
        guard scope.columnBoundaries.count == 8, scope.columnBoundaries.allSatisfy(\.isFinite),
              abs(scope.columnBoundaries[0] - region.x) <= 0.000001,
              abs(scope.columnBoundaries[7] - region.x - region.width) <= 0.000001,
              zip(scope.columnBoundaries, scope.columnBoundaries.dropFirst()).allSatisfy({ $1 - $0 >= 0.005 }) else {
            throw ScheduleError("Проверь восемь разделителей семи столбцов внутри выбранной области.")
        }
        guard scope.ignoredObservationIDs.allSatisfy({ (0..<1024).contains($0) }) else {
            throw ScheduleError("Недопустимый номер исключённой подписи.")
        }
        guard (TimeZone.knownTimeZoneIdentifiers.contains(scope.timeZoneID) || ["UTC", "Etc/UTC", "Etc/GMT"].contains(scope.timeZoneID)),
              TimeZone(identifier: scope.timeZoneID) != nil else { throw ScheduleError("Явно выбери известный часовой пояс IANA.") }
    }

    fileprivate static func civilDate(_ string: String) throws -> Date {
        let parts = try ScheduleValidator.dateParts(string)
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        guard let date = calendar.date(from: parts), calendar.dateComponents([.year, .month, .day], from: date) == parts else {
            throw ScheduleError("Укажи существующую полную дату с годом. Год не восстанавливается по фотографии.")
        }
        return date
    }

    private static func intersects(_ first: NormalizedGridRegion, _ second: NormalizedGridRegion) -> Bool {
        first.x <= second.x + second.width + 0.000001 && first.x + first.width >= second.x - 0.000001
            && first.y <= second.y + second.height + 0.000001 && first.y + first.height >= second.y - 0.000001
    }

    private static func strictlyContains(_ outer: NormalizedGridRegion, _ inner: NormalizedGridRegion) -> Bool {
        inner.x > outer.x + 0.000001 && inner.y > outer.y + 0.000001
            && inner.x + inner.width < outer.x + outer.width - 0.000001
            && inner.y + inner.height < outer.y + outer.height - 0.000001
    }

    private static func kind(of text: String) -> ReviewedGridCandidateKind {
        if text.range(of: #"\d{1,2}:\d{2}\s*[-–—−‑]\s*\d{1,2}:\d{2}"#, options: .regularExpression) != nil { return .range }
        if text.range(of: #"\d{1,2}\s*[:：]\s*\d{1,2}"#, options: .regularExpression) != nil { return .partialTime }
        // Preserve OCR-confusable clock text as unresolved time, never as an ignorable label.
        // This is classification only: no character is repaired or converted into a numeric time.
        let confusableClock = #"(?<![\p{L}\p{N}|])[0-9OoОоIl|]{1,2}\s*[:：]\s*[0-9OoОоIl|]{1,2}(?![\p{L}\p{N}|])"#
        if text.range(of: confusableClock, options: .regularExpression) != nil { return .partialTime }
        return .unknownText
    }

    private static func range(in text: String) -> (start: String, end: String)? {
        let pattern = #"^(\d{1,2}):(\d{2})\s*[-–—−‑]\s*(\d{1,2}):(\d{2})(?:\s+\((\d{1,2})\))?$"#
        guard let regex = try? NSRegularExpression(pattern: pattern),
              let match = regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) else { return nil }
        func number(_ index: Int) -> Int? { Range(match.range(at: index), in: text).flatMap { Int(text[$0]) } }
        guard let startHour = number(1), let startMinute = number(2), let endHour = number(3), let endMinute = number(4) else { return nil }
        if let hours = number(5) {
            guard (0...23).contains(startHour), (0...59).contains(startMinute), (0...23).contains(endHour),
                  (0...59).contains(endMinute), (1...24).contains(hours) else { return nil }
            var minutes = endHour * 60 + endMinute - startHour * 60 - startMinute
            if minutes <= 0 { minutes += 1440 }
            guard minutes == hours * 60 else { return nil }
        }
        return (String(format: "%02d:%02d", startHour, startMinute), String(format: "%02d:%02d", endHour, endMinute))
    }
}

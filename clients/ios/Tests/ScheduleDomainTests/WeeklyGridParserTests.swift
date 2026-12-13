import Foundation
import Testing
@testable import ScheduleDomain

private func weeklyHeaders(start: String = "2026-10-19", russian: Bool = true, y: Double = 0.90) -> [OCRTextObservation] {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = TimeZone(secondsFromGMT: 0)!
    let components = start.split(separator: "-").compactMap { Int($0) }
    let date = calendar.date(from: DateComponents(year: components[0], month: components[1], day: components[2]))!
    let months = ["янв", "февр", "мар", "апр", "мая", "июн", "июл", "авг", "сент", "окт", "нояб", "дек"]
    return (0..<7).map { column in
        let day = calendar.date(byAdding: .day, value: column, to: date)!
        let fields = calendar.dateComponents([.year, .month, .day], from: day)
        let title = russian ? "\(fields.day!) \(months[fields.month! - 1]). \(fields.year!) г."
            : String(format: "%02d.%02d.%04d", fields.day!, fields.month!, fields.year!)
        return OCRTextObservation(text: title, x: 0.025 + Double(column) * 0.14, y: y, width: 0.11, height: 0.025)
    }
}

private func weeklyRange(_ column: Int, text: String = "15:00–22:00", y: Double = 0.70) -> OCRTextObservation {
    OCRTextObservation(text: text, x: 0.045 + Double(column) * 0.14, y: y, width: 0.07, height: 0.025)
}

@Test func personalWeeklyGridMapsRangesByColumn() throws {
    let observations = weeklyHeaders() + [weeklyRange(0), weeklyRange(2), weeklyRange(4)]
    let result = try #require(WeeklyGridParser.parse(observations.shuffled(), timeZoneID: "Europe/Moscow"))
    #expect(result.issues.isEmpty)
    #expect(result.draft.datedPlan)
    #expect(result.draft.shifts.map(\.date) == ["2026-10-19", "2026-10-21", "2026-10-23"])
    #expect(result.draft.shifts.allSatisfy { !$0.endsNextDay && $0.endDate == nil && $0.startOffsetSeconds == nil && $0.endOffsetSeconds == nil })
    #expect(result.normalizedText == "19.10.2026 15:00-22:00\n21.10.2026 15:00-22:00\n23.10.2026 15:00-22:00")
    #expect(try ScheduleValidator.resolve(result.draft).count == 3)
}

@Test func weeklyGridNumericHeadersAndYearBoundary() throws {
    let result = try #require(WeeklyGridParser.parse(weeklyHeaders(start: "2026-12-28", russian: false) + [weeklyRange(0), weeklyRange(6)], timeZoneID: "Europe/Moscow"))
    #expect(result.issues.isEmpty)
    #expect(result.draft.shifts.map(\.date) == ["2026-12-28", "2027-01-03"])
    #expect(try ScheduleValidator.resolve(result.draft).count == 2)
}

@Test func weeklyNormalizedCrossMonthTextPreservesDatedPlan() throws {
    let result = try #require(WeeklyGridParser.parse(weeklyHeaders(start: "2026-10-29") + [weeklyRange(0), weeklyRange(6)], timeZoneID: "Europe/Moscow"))
    let reparsed = ScheduleParser.parseText(result.normalizedText, year: result.draft.year, month: result.draft.month,
                                            timeZoneID: result.draft.timeZoneID, datedPlan: true)
    #expect(reparsed.draft.datedPlan)
    #expect(reparsed.issues.isEmpty)
    #expect(reparsed.draft.shifts.map(\.date) == ["2026-10-29", "2026-11-04"])
}

@Test func weeklyMidnightEndNeverInventsOvernight() throws {
    let result = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0, text: "15:00–00:00")], timeZoneID: "Europe/Moscow"))
    #expect(result.issues.isEmpty)
    #expect(!result.draft.shifts[0].endsNextDay)
    #expect(!result.normalizedText.contains("+1"))
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(result.draft) }
    var corrected = result.draft
    corrected.shifts[0].endsNextDay = true
    #expect(try ScheduleValidator.resolve(corrected).count == 1)
}

@Test func weeklyGridRequiresSevenCompleteConsecutiveHeaders() {
    #expect(WeeklyGridParser.parse(Array(weeklyHeaders().dropLast()) + [weeklyRange(0)], timeZoneID: "Europe/Moscow") == nil)
    var headers = weeklyHeaders()
    headers[6] = OCRTextObservation(text: "26 окт. 2026 г.", x: 0.865, y: 0.90, width: 0.11, height: 0.025)
    #expect(WeeklyGridParser.parse(headers + [weeklyRange(0)], timeZoneID: "Europe/Moscow") == nil)
    let incomplete = weeklyHeaders().map { OCRTextObservation(text: $0.text.replacingOccurrences(of: "2026 г.", with: ""), x: $0.x, y: $0.y, width: $0.width, height: $0.height) }
    #expect(WeeklyGridParser.parse(incomplete + [weeklyRange(0)], timeZoneID: "Europe/Moscow") == nil)
}

@Test func weeklyGridRequiresOneUnambiguousHeaderBand() {
    #expect(WeeklyGridParser.parse(weeklyHeaders() + weeklyHeaders(start: "2026-10-26", y: 0.40) + [weeklyRange(0)], timeZoneID: "Europe/Moscow") == nil)
    var headers = weeklyHeaders()
    headers[6] = OCRTextObservation(text: "25 окт. 2026 г.", x: 0.865, y: 0.82, width: 0.11, height: 0.025)
    #expect(WeeklyGridParser.parse(headers + [weeklyRange(0)], timeZoneID: "Europe/Moscow") == nil)
}

@Test func weeklyGridBlocksSpanningOrUnassignedRanges() throws {
    for observation in [
        OCRTextObservation(text: "15:00–22:00", x: 0.14, y: 0.7, width: 0.08, height: 0.025),
        OCRTextObservation(text: "15:00–22:00", x: 0.045, y: 0.95, width: 0.07, height: 0.025),
        OCRTextObservation(text: "15:00–22:00", x: 0.001, y: 0.7, width: 0.005, height: 0.025),
        OCRTextObservation(text: "15:00–22:00", x: .nan, y: 0.7, width: 0.07, height: 0.025)
    ] {
        let result = try #require(WeeklyGridParser.parse(weeklyHeaders() + [observation], timeZoneID: "Europe/Moscow"))
        #expect(!result.issues.isEmpty)
        #expect(result.draft.shifts.isEmpty)
        #expect(result.normalizedText.contains("15:00–22:00"))
    }
}

@Test(arguments: ["15:0–22:0", "15:00", "I5:00–22:00", "15:00–22:00 16:00–23:00", "Сотрудник 15:00–22:00"])
func weeklyGridBlocksPartialAndMultipleRanges(_ text: String) throws {
    let result = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0, text: text)], timeZoneID: "Europe/Moscow"))
    #expect(!result.issues.isEmpty)
    #expect(result.draft.shifts.isEmpty)
    #expect(result.normalizedText.contains(text))
}

@Test func weeklyGridBlocksMultipleRangesPerDayAndAcceptsDifferentStartPositions() throws {
    let sameDay = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0), weeklyRange(0, text: "08:00–12:00", y: 0.68)], timeZoneID: "Europe/Moscow"))
    #expect(!sameDay.issues.isEmpty)
    #expect(sameDay.draft.shifts.count == 2)
    let rows = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0, y: 0.83), weeklyRange(2, y: 0.55), weeklyRange(4, y: 0.39)], timeZoneID: "Europe/Moscow"))
    #expect(rows.issues.isEmpty)
    #expect(rows.draft.shifts.count == 3)
    #expect(try ScheduleValidator.resolve(rows.draft).count == 3)
}

@Test func weeklyGridIgnoresGenericLabelsAndStatusClock() throws {
    let generic = [OCRTextObservation(text: "Личный график", x: 0.2, y: 0.96, width: 0.3, height: 0.02),
                   OCRTextObservation(text: "14:53", x: 0.02, y: 0.96, width: 0.08, height: 0.02),
                   OCRTextObservation(text: "Понедельник", x: 0.02, y: 0.85, width: 0.1, height: 0.02)]
    let result = try #require(WeeklyGridParser.parse(weeklyHeaders() + generic + [weeklyRange(0, text: "9:00—18:00")], timeZoneID: "Europe/Moscow"))
    #expect(result.issues.isEmpty)
    #expect(result.draft.shifts[0].start == "09:00")
}

@Test func weeklyGridChecksKnownDurationBadgeWithoutApprovingNight() throws {
    let daytime = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0, text: "09:00–18:00 (9)")], timeZoneID: "Europe/Moscow"))
    #expect(daytime.issues.isEmpty)
    #expect(daytime.draft.shifts.count == 1)
    #expect(try ScheduleValidator.resolve(daytime.draft).count == 1)
    #expect(!daytime.normalizedText.contains("(9)"))
    let nighttime = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0, text: "15:00–00:00 (9)")], timeZoneID: "Europe/Moscow"))
    #expect(nighttime.issues.isEmpty)
    #expect(!nighttime.draft.shifts[0].endsNextDay)
    #expect(!nighttime.normalizedText.contains("+1"))
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(nighttime.draft) }
}

@Test(arguments: ["09:00–18:00 (8)", "09:00–18:00 (25)", "09:00–18:00 (0)", "09:00–18:00 (9) имя",
                  "09:00–18:00 имя", "09:00–18:00(9)", "09:30–18:00 (8)"])
func weeklyGridRejectsUnknownOrMismatchedBadges(_ text: String) throws {
    let result = try #require(WeeklyGridParser.parse(weeklyHeaders() + [weeklyRange(0, text: text)], timeZoneID: "Europe/Moscow"))
    #expect(!result.issues.isEmpty)
    #expect(result.draft.shifts.isEmpty)
    #expect(result.normalizedText.contains(text))
}

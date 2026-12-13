import Foundation
import Testing
@testable import ScheduleDomain

private func shift(_ date: String = "2026-10-01", _ start: String = "09:00",
                   _ end: String = "18:00", overnight: Bool = false) -> ShiftDraft {
    ShiftDraft(date: date, start: start, end: end, endsNextDay: overnight)
}

private func draft(_ shifts: [ShiftDraft] = [shift()], year: Int = 2026,
                   month: Int = 10, zone: String = "Europe/Moscow") -> ScheduleDraft {
    ScheduleDraft(year: year, month: month, timeZoneID: zone, shifts: shifts)
}

@Test func resolvesExplicitLocalTime() throws {
    let resolved = try ScheduleValidator.resolve(draft())
    #expect(resolved.count == 1)
    #expect(resolved[0].endDate.timeIntervalSince(resolved[0].startDate) == 9 * 3600)
    #expect(resolved[0].startDate == ISO8601DateFormatter().date(from: "2026-10-01T06:00:00Z"))
}

@Test func overnightIsExplicit() throws {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift("2026-10-01", "20:00", "08:00")])) }
    let resolved = try ScheduleValidator.resolve(draft([shift("2026-10-31", "20:00", "08:00", overnight: true)]))
    #expect(resolved[0].endDate.timeIntervalSince(resolved[0].startDate) == 12 * 3600)
}

@Test(arguments: ["2026-02-30", "2026-02-29", "2026-02-00", "2026-2-01", "2026-02-31"])
func rejectsImpossibleDates(_ value: String) {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift(value)], month: 2)) }
}

@Test func leapDateAccepted() throws {
    #expect(try ScheduleValidator.resolve(draft([shift("2028-02-29")], year: 2028, month: 2)).count == 1)
}

@Test(arguments: ["24:00", "09:60", "9:00", "00:00:00", "-1:00"])
func rejectsBadTimes(_ value: String) {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift("2026-10-01", value)])) }
}

@Test func rejectsSpringGapAndAutumnFold() {
    #expect(throws: ScheduleError.self) {
        try ScheduleValidator.resolve(draft([shift("2026-03-29", "02:30", "04:00")], month: 3, zone: "Europe/Berlin"))
    }
    #expect(throws: ScheduleError.self) {
        try ScheduleValidator.resolve(draft([shift("2026-10-25", "02:30", "04:00")], zone: "Europe/Berlin"))
    }
}

@Test func ordinaryDSTDateStillWorks() throws {
    let result = try ScheduleValidator.resolve(draft([shift("2026-03-29", "01:00", "04:00")], month: 3, zone: "Europe/Berlin"))
    #expect(result[0].endDate.timeIntervalSince(result[0].startDate) == 2 * 3600)
}

@Test func rejectsEmptyAndOversizeBatches() {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([])) }
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft((0..<101).map { _ in shift() })) }
}

@Test func rejectsOverlapsDuplicatesAndRepeatedIDs() {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift(), shift()])) }
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift(), shift("2026-10-01", "17:59", "20:00")])) }
    let same = shift()
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([same, same])) }
}

@Test func acceptsTouchingShifts() throws {
    #expect(try ScheduleValidator.resolve(draft([shift(), shift("2026-10-01", "18:00", "20:00")])).count == 2)
}

@Test func rejectsTooLongShiftAndMonthMismatch() {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift("2026-10-01", "00:00", "23:00", overnight: true)])) }
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([shift("2026-11-01")])) }
}

@Test(arguments: ["", " ", "bad\nname", String(repeating: "x", count: 121)])
func rejectsInvalidTitles(_ value: String) {
    var item = shift()
    item.title = value
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft([item])) }
}

@Test func rejectsUnknownTimezoneAndVersion() {
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(draft(zone: "Made/Up")) }
    var value = draft()
    value.version = 2
    #expect(throws: ScheduleError.self) { try ScheduleValidator.resolve(value) }
}

@Test(arguments: ["Etc/UTC", "Etc/GMT", "UTC"])
func acceptsExplicitUTCTimezones(_ zone: String) throws {
    #expect(try ScheduleValidator.resolve(draft(zone: zone)).count == 1)
}

@Test func canonicalContentExcludesUUIDsAndOrder() throws {
    let a = draft([shift(), shift("2026-10-02")])
    let b = draft([shift("2026-10-02"), shift()])
    #expect(a.shifts[0].id != b.shifts[1].id)
    #expect(try ScheduleValidator.canonicalContent(a) == ScheduleValidator.canonicalContent(b))
    var changed = a
    changed.shifts[0].title = "Другая смена"
    #expect(try ScheduleValidator.canonicalContent(a) != ScheduleValidator.canonicalContent(changed))
}

@Test func parsesExplicitTextAndLegend() {
    let result = ScheduleParser.parseText("01.10.2026 09:00-18:00\n02 20:00–08:00 +1\n04 Д\n", year: 2026,
                                          month: 10, timeZoneID: "Europe/Moscow",
                                          legend: ["Д": ShiftLegend(start: "08:00", end: "20:00")])
    #expect(result.issues.isEmpty)
    #expect(result.draft.shifts.count == 3)
    #expect(result.draft.shifts[1].endsNextDay)
}

@Test func unknownTextAndCodesBlock() {
    let result = ScheduleParser.parseText("Сотрудник\n01 Н\n02 09:00-18:00", year: 2026, month: 10, timeZoneID: "Europe/Moscow")
    #expect(result.issues.count == 2)
    #expect(result.unresolvedIssues.count == 2)
    #expect(result.draft.shifts.count == 1)
    #expect(!result.issues.joined().contains("Сотрудник"))
}

@Test func editableValidationFailuresAreSeparateFromUnresolvedLines() {
    let invalidTime = ScheduleParser.parseText("01 24:00-18:00", year: 2026, month: 10, timeZoneID: "Europe/Moscow")
    #expect(!invalidTime.issues.isEmpty)
    #expect(invalidTime.unresolvedIssues.isEmpty)
    #expect(invalidTime.draft.shifts.count == 1)
    let unknownCode = ScheduleParser.parseText("01 Н", year: 2026, month: 10, timeZoneID: "Europe/Moscow")
    #expect(!unknownCode.unresolvedIssues.isEmpty)
}

@Test func textNeverInfersOvernightYearOrTimezone() {
    #expect(!ScheduleParser.parseText("01 20:00-08:00", year: 2026, month: 10, timeZoneID: "Europe/Moscow").issues.isEmpty)
    #expect(!ScheduleParser.parseText("01 09:00-18:00", year: 0, month: 0, timeZoneID: "").issues.isEmpty)
    #expect(!ScheduleParser.parseText("01.11.2026 09:00-18:00", year: 2026, month: 10, timeZoneID: "Europe/Moscow").issues.isEmpty)
}

@Test func textBounds() {
    #expect(!ScheduleParser.parseText(String(repeating: "\n", count: 513), year: 2026, month: 10, timeZoneID: "Europe/Moscow").issues.isEmpty)
    #expect(!ScheduleParser.parseText(String(repeating: "x", count: 262145), year: 2026, month: 10, timeZoneID: "Europe/Moscow").issues.isEmpty)
}

private let validJSON = #"{"schema_version":1,"time_zone":"Europe/Moscow","shifts":[{"title":"Работа","start":"2026-10-01T09:00:00+03:00","end":"2026-10-01T18:00:00+03:00"}]}"#

@Test func sharedPortableFixture() throws {
    let url = try #require(Bundle.module.url(forResource: "schedule-portable-v1.synthetic", withExtension: "json", subdirectory: "Fixtures"))
    let value = try ScheduleParser.parseJSON(Data(contentsOf: url))
    #expect(value.shifts.count == 2)
    #expect(value.shifts[1].endDate == "2026-11-01")
}

@Test func jsonRoundTrip() throws {
    let result = try ScheduleParser.parseJSON(Data(validJSON.utf8))
    #expect(result.shifts.count == 1)
    let encoded = try ScheduleParser.exportJSON(result)
    #expect(try ScheduleValidator.canonicalContent(ScheduleParser.parseJSON(encoded)) == ScheduleValidator.canonicalContent(result))
    #expect(!String(decoding: encoded, as: UTF8.self).contains("\"id\""))
    #expect(result.datedPlan)
    #expect(result.shifts[0].startOffsetSeconds == 10800)
    #expect(result.shifts[0].endDate == "2026-10-01")
}

private func portableJSON(zone: String = "Europe/Moscow", start: String, end: String, title: String = "Работа") -> Data {
    try! JSONSerialization.data(withJSONObject: ["schema_version": 1, "time_zone": zone,
                                                "shifts": [["title": title, "start": start, "end": end]]])
}

@Test func jsonExplicitOffsetAdmitsBothSidesOfFold() throws {
    for offset in ["+02:00", "+01:00"] {
        let value = try ScheduleParser.parseJSON(portableJSON(zone: "Europe/Berlin", start: "2026-10-25T02:30:15" + offset,
                                                              end: "2026-10-25T04:00:30+01:00"))
        #expect(value.shifts[0].startSecond == 15)
        #expect(value.shifts[0].endSecond == 30)
        let exported = try ScheduleParser.exportJSON(value)
        #expect(try ScheduleValidator.canonicalContent(value) == ScheduleValidator.canonicalContent(ScheduleParser.parseJSON(exported)))
    }
}

@Test func jsonRequiresOffsetMatchingIANAAndRealLocalTime() {
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseJSON(portableJSON(start: "2026-10-01T09:00:00+02:00", end: "2026-10-01T18:00:00+03:00")) }
    for offset in ["+01:00", "+02:00"] {
        #expect(throws: ScheduleError.self) {
            try ScheduleParser.parseJSON(portableJSON(zone: "Europe/Berlin", start: "2026-03-29T02:30:00" + offset,
                                                       end: "2026-03-29T04:00:00+02:00"))
        }
    }
}

@Test func jsonDatedPlanSpansMonthsAndTwoMidnights() throws {
    let value = try ScheduleParser.parseJSON(portableJSON(start: "2026-10-31T23:00:00+03:00", end: "2026-11-02T00:00:00+03:00"))
    #expect(value.shifts[0].endDate == "2026-11-02")
    let rows = try ScheduleValidator.resolve(value)
    #expect(rows[0].endDate.timeIntervalSince(rows[0].startDate) == 25 * 3600)
    let encoded = try ScheduleParser.exportJSON(value)
    #expect(try ScheduleParser.parseJSON(encoded).shifts[0].endDate == "2026-11-02")
}

@Test func jsonRejectsExcessiveSpanAndAccepts100Shifts() throws {
    let rows = (0..<100).map { index -> [String: String] in
        let day = 1 + index / 24
        let hour = index % 24
        return ["title": "Работа", "start": String(format: "2026-10-%02dT%02d:00:00+03:00", day, hour),
                "end": String(format: "2026-10-%02dT%02d:30:00+03:00", day, hour)]
    }
    let good = try JSONSerialization.data(withJSONObject: ["schema_version": 1, "time_zone": "Europe/Moscow", "shifts": rows])
    #expect(try ScheduleParser.parseJSON(good).shifts.count == 100)
    let tooMany = try JSONSerialization.data(withJSONObject: ["schema_version": 1, "time_zone": "Europe/Moscow", "shifts": rows + [rows[0]]])
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseJSON(tooMany) }
    let tooWide = try JSONSerialization.data(withJSONObject: ["schema_version": 1, "time_zone": "Europe/Moscow", "shifts": [
        ["title": "Работа", "start": "2026-10-01T09:00:00+03:00", "end": "2026-10-01T18:00:00+03:00"],
        ["title": "Работа", "start": "2026-12-02T09:00:00+03:00", "end": "2026-12-02T18:00:00+03:00"]
    ]])
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseJSON(tooWide) }
}

@Test(arguments: ["2026-10-01T09:00:00", "2026-10-01T09:00:00-00:00", "2026-10-01T09:00:00+14:01",
                  "2026-10-01T09:00:00.1+03:00", "2026-10-01T09:00:60+03:00", "2026-10-01T09:00:00+03:99"])
func jsonRejectsUnspecifiedOrUnsupportedOffsets(_ start: String) {
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseJSON(portableJSON(start: start, end: "2026-10-01T18:00:00+03:00")) }
}

@Test func jsonTitleLimitAndLegacySchema() throws {
    #expect(try ScheduleParser.parseJSON(portableJSON(start: "2026-10-01T09:00:00+03:00", end: "2026-10-01T18:00:00+03:00", title: String(repeating: "я", count: 120))).shifts.count == 1)
    #expect(throws: ScheduleError.self) {
        try ScheduleParser.parseJSON(portableJSON(start: "2026-10-01T09:00:00+03:00", end: "2026-10-01T18:00:00+03:00", title: String(repeating: "я", count: 121)))
    }
    #expect(throws: ScheduleError.self) {
        try ScheduleParser.parseJSON(Data(#"{"version":1,"year":2026,"month":10,"timeZoneID":"Europe/Moscow","shifts":[]}"#.utf8))
    }
}

@Test(arguments: [
    validJSON.replacingOccurrences(of: #""schema_version":1"#, with: #""schema_version":1,"schema_version":1"#),
    validJSON.replacingOccurrences(of: #""schema_version":1"#, with: #""schema_version":1,"\u0073chema_version":1"#),
    validJSON.replacingOccurrences(of: #""schema_version":1"#, with: #""schema_version":true"#),
    validJSON.replacingOccurrences(of: #""schema_version":1"#, with: #""schema_version":1,"extra":1"#),
    validJSON.replacingOccurrences(of: #""title":"Работа""#, with: #""title":"Работа","title":"Работа""#),
    validJSON.replacingOccurrences(of: #""title":"Работа""#, with: #""title":"Работа","id":"secret""#),
    validJSON + " trailing",
    "[]", "{}", "null"
])
func rejectsUnsafeJSON(_ value: String) {
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseJSON(Data(value.utf8)) }
}

private let validICS = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Satori Synthetic Test//EN
BEGIN:VEVENT
UID:synthetic-1
DTSTART;TZID=Europe/Moscow:20261001T090000
DTEND;TZID=Europe/Moscow:20261001T180000
SUMMARY:Работа
END:VEVENT
END:VCALENDAR
"""

@Test func parsesBoundedICS() throws {
    let value = try ScheduleParser.parseICS(validICS.replacingOccurrences(of: "\n", with: "\r\n"))
    #expect(value.year == 2026)
    #expect(value.month == 10)
    #expect(value.timeZoneID == "Europe/Moscow")
    #expect(value.shifts.count == 1)
    #expect(value.shifts[0].start == "09:00")
}

@Test func parsesOvernightAndFoldedTitleICS() throws {
    let input = validICS.replacingOccurrences(of: "20261001T090000", with: "20261001T200000")
        .replacingOccurrences(of: "20261001T180000", with: "20261002T080000")
        .replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY:Работа\\,\n  смена")
    let value = try ScheduleParser.parseICS(input)
    #expect(value.shifts[0].endsNextDay)
    #expect(value.shifts[0].title == "Работа, смена")
}

@Test func icsAllowsOnlyEndToCrossMonth() throws {
    let input = validICS.replacingOccurrences(of: "20261001T090000", with: "20261031T200000")
        .replacingOccurrences(of: "20261001T180000", with: "20261101T080000")
    let parsed = try ScheduleParser.parseICS(input)
    #expect(parsed.month == 10)
    #expect(parsed.shifts[0].endsNextDay)
    let novemberEvent = """
    BEGIN:VEVENT
    DTSTART;TZID=Europe/Moscow:20261102T090000
    DTEND;TZID=Europe/Moscow:20261102T180000
    SUMMARY:Работа
    END:VEVENT
    """
    #expect(throws: ScheduleError.self) {
        try ScheduleParser.parseICS(input.replacingOccurrences(of: "END:VCALENDAR", with: novemberEvent + "\nEND:VCALENDAR"))
    }
}

@Test(arguments: [
    validICS.replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY:Работа\nRRULE:FREQ=DAILY"),
    validICS.replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY:Работа\nATTENDEE:mailto:example@example.invalid"),
    validICS.replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY:Работа\nURL:https://example.invalid"),
    validICS.replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY:Работа\nBEGIN:VALARM"),
    validICS.replacingOccurrences(of: "VERSION:2.0", with: "VERSION:2.0\nMETHOD:REQUEST"),
    validICS.replacingOccurrences(of: "VERSION:2.0", with: "VERSION:2.0\nBEGIN:VTIMEZONE\nTZID:Europe/Moscow\nEND:VTIMEZONE"),
    validICS.replacingOccurrences(of: ";TZID=Europe/Moscow", with: ""),
    validICS.replacingOccurrences(of: "20261001T090000", with: "20261001T090030"),
    validICS.replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY:Работа\nSUMMARY:Ещё"),
    validICS.replacingOccurrences(of: "SUMMARY:Работа", with: "SUMMARY;LANGUAGE=ru:Работа"),
    validICS.replacingOccurrences(of: "20261001T180000", with: "20261003T080000"),
    validICS.replacingOccurrences(of: "DTEND;TZID=Europe/Moscow", with: "DTEND;TZID=Europe/Berlin"),
    validICS.replacingOccurrences(of: "END:VEVENT", with: "")
])
func rejectsUnsupportedOrAmbiguousICS(_ input: String) {
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(input) }
}

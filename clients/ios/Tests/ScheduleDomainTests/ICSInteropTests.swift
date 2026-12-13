import Foundation
import Testing
@testable import ScheduleDomain

private func utcEvent(start: String = "20261026T060015Z", end: String = "20261026T150045Z", url: String? = nil) -> String {
    var lines = ["BEGIN:VEVENT", "UID:synthetic-only", "DTSTAMP:20261001T000000Z", "DTSTART:" + start,
                 "DTEND:" + end, "SUMMARY:Рабочая смена"]
    if let url { lines.append("URL:" + url) }
    return (lines + ["END:VEVENT"]).joined(separator: "\n")
}

private func utcCalendar(_ events: [String]) -> String {
    (["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Satori Synthetic UTC Fixture//EN"] + events + ["END:VCALENDAR"]).joined(separator: "\n")
}

@Test func utcICSRequiresExplicitDisplayTimezone() {
    let text = utcCalendar([utcEvent()])
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(text) }
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(text, timeZoneID: "Not/AZone") }
}

@Test func utcICSWithOwnedFoldedMarkerPreservesExactWallClockAndSeconds() throws {
    let marker = "satori-calendar://shift/v1/" + String(repeating: "a", count: 64)
    let split = marker.index(marker.startIndex, offsetBy: 48)
    let folded = String(marker[..<split]) + "\n " + String(marker[split...])
    let text = utcCalendar([utcEvent(url: folded)]).replacingOccurrences(of: "\n", with: "\r\n")
    let draft = try ScheduleParser.parseICS(text, timeZoneID: "Europe/Moscow")
    #expect(draft.datedPlan)
    #expect(draft.shifts[0].date == "2026-10-26")
    #expect(draft.shifts[0].start == "09:00")
    #expect(draft.shifts[0].end == "18:00")
    #expect(draft.shifts[0].startSecond == 15)
    #expect(draft.shifts[0].endSecond == 45)
    #expect(draft.shifts[0].startOffsetSeconds == 10800)
    let rows = try ScheduleValidator.resolve(draft)
    let formatter = ISO8601DateFormatter()
    #expect(rows[0].startDate == formatter.date(from: "2026-10-26T06:00:15Z"))
    #expect(rows[0].endDate == formatter.date(from: "2026-10-26T15:00:45Z"))
    let json = try ScheduleParser.exportJSON(draft)
    #expect(try ScheduleValidator.canonicalContent(ScheduleParser.parseJSON(json)) == ScheduleValidator.canonicalContent(draft))
    #expect(!String(decoding: json, as: UTF8.self).contains("satori-calendar://"))
}

@Test func utcICSPreservesExplicitFoldInstants() throws {
    let value = try ScheduleParser.parseICS(utcCalendar([utcEvent(start: "20261025T003000Z", end: "20261025T013000Z")]), timeZoneID: "Europe/Berlin")
    #expect(value.shifts[0].start == "02:30")
    #expect(value.shifts[0].end == "02:30")
    #expect(value.shifts[0].startOffsetSeconds == 7200)
    #expect(value.shifts[0].endOffsetSeconds == 3600)
    let row = try ScheduleValidator.resolve(value)[0]
    #expect(row.endDate.timeIntervalSince(row.startDate) == 3600)
}

@Test func utcICSCrossesMonthsWithinSharedPlanBounds() throws {
    let events = [utcEvent(start: "20261031T200000Z", end: "20261101T070000Z"),
                  utcEvent(start: "20261115T060000Z", end: "20261115T150000Z")]
    let value = try ScheduleParser.parseICS(utcCalendar(events), timeZoneID: "Europe/Moscow")
    #expect(value.shifts.count == 2)
    #expect(value.shifts[0].date == "2026-10-31")
    #expect(value.shifts[0].endDate == "2026-11-01")
    #expect(value.shifts[1].date == "2026-11-15")
    #expect(throws: ScheduleError.self) {
        try ScheduleParser.parseICS(utcCalendar(events + [utcEvent(start: "20270115T060000Z", end: "20270115T150000Z")]), timeZoneID: "Europe/Moscow")
    }
}

@Test func utcICSHas100EventLimit() throws {
    let events = (0..<100).map { index in
        let day = 1 + index / 24
        let hour = index % 24
        return utcEvent(start: String(format: "202611%02dT%02d0000Z", day, hour),
                        end: String(format: "202611%02dT%02d3000Z", day, hour))
    }
    #expect(try ScheduleParser.parseICS(utcCalendar(events), timeZoneID: "UTC").shifts.count == 100)
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(utcCalendar(events + [events[0]]), timeZoneID: "UTC") }
}

private let unsafeICSURLs: [String] = ["https://example.invalid", "satori-calendar://shift/v1/" + String(repeating: "a", count: 63),
                                       "satori-calendar://shift/v1/" + String(repeating: "a", count: 64) + "?target=elsewhere",
                                       "satori-calendar://shift/v1/" + String(repeating: "A", count: 64),
                                       "satori-calendar://shift/v1/" + String(repeating: "a", count: 64) + "/other"]

@Test(arguments: unsafeICSURLs)
func utcICSRejectsUnownedOrDecoratedURLs(_ url: String) {
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(utcCalendar([utcEvent(url: url)]), timeZoneID: "Europe/Moscow") }
}

@Test func utcICSRejectsMixedEndpointAndEventEncodings() {
    let mixedEndpoint = utcEvent().replacingOccurrences(of: "DTEND:20261026T150045Z", with: "DTEND;TZID=Europe/Moscow:20261026T180000")
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(utcCalendar([mixedEndpoint]), timeZoneID: "Europe/Moscow") }
    let tzid = """
    BEGIN:VEVENT
    DTSTART;TZID=Europe/Moscow:20261027T090000
    DTEND;TZID=Europe/Moscow:20261027T180000
    SUMMARY:Работа
    END:VEVENT
    """
    #expect(throws: ScheduleError.self) { try ScheduleParser.parseICS(utcCalendar([utcEvent(), tzid]), timeZoneID: "Europe/Moscow") }
}

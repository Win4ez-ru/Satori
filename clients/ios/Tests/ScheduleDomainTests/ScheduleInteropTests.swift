import Foundation
import Testing
@testable import ScheduleDomain

private func corpus() throws -> [String: Any] {
    let url = try #require(Bundle.module.url(forResource: "schedule-import-v1.examples", withExtension: "json", subdirectory: "Fixtures"))
    return try #require(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
}

@Test func sharedAcceptedPlansPreserveExactInstants() throws {
    let vectors = try #require(corpus()["accepted"] as? [[String: Any]])
    #expect(vectors.count == 5)
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime]
    for vector in vectors {
        let plan = try #require(vector["plan"] as? [String: Any])
        let original = try #require(plan["shifts"] as? [[String: String]])
        let value = try ScheduleParser.parseJSON(JSONSerialization.data(withJSONObject: plan))
        let resolved = try ScheduleValidator.resolve(value)
        #expect(resolved.count == original.count)
        for (actual, expected) in zip(resolved, original) {
            #expect(actual.startDate == formatter.date(from: try #require(expected["start"])))
            #expect(actual.endDate == formatter.date(from: try #require(expected["end"])))
            #expect(actual.title == expected["title"])
        }
        let roundTrip = try ScheduleParser.parseJSON(ScheduleParser.exportJSON(value))
        #expect(try ScheduleValidator.canonicalContent(roundTrip) == ScheduleValidator.canonicalContent(value))
    }
}

@Test func sharedRejectedPlansFailClosed() throws {
    let vectors = try #require(corpus()["rejected"] as? [[String: Any]])
    #expect(vectors.count == 12)
    for vector in vectors {
        let plan = try #require(vector["plan"] as? [String: Any])
        let data = try JSONSerialization.data(withJSONObject: plan)
        #expect(throws: ScheduleError.self) { try ScheduleParser.parseJSON(data) }
    }
}

@Test func canonicalPlanNormalizesEquivalentUnicodeTitles() throws {
    var first = ScheduleDraft(year: 2026, month: 10, timeZoneID: "Europe/Moscow", shifts: [
        ShiftDraft(date: "2026-10-26", start: "09:00", end: "18:00", title: "Смена е\u{0308}")
    ])
    let decomposed = try ScheduleValidator.canonicalContent(first)
    first.shifts[0].title = "Смена ё"
    #expect(Array(decomposed.utf8) == Array(try ScheduleValidator.canonicalContent(first).utf8))
}

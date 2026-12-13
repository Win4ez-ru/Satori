import Foundation

/// An ephemeral callback/confirmation binding, never serialized as a Calendar permission.
public struct PhotoReviewToken: Hashable, Sendable {
    public let sourceID: UUID
    public let revision: UInt64
}

/// Fences a selected photograph and its editable geometry/date review.
/// Content validation and per-column resolution remain separate requirements.
public struct PhotoReviewGate: Equatable, Sendable {
    public private(set) var sourceID: UUID?
    public private(set) var revision: UInt64 = 0
    private var confirmedToken: PhotoReviewToken?

    public init() {}

    public var revisionToken: PhotoReviewToken? {
        sourceID.map { PhotoReviewToken(sourceID: $0, revision: revision) }
    }

    public var canAdmit: Bool {
        guard let revisionToken else { return false }
        return confirmedToken == revisionToken
    }

    @discardableResult
    public mutating func beginSource() -> PhotoReviewToken {
        sourceID = UUID()
        revision = 0
        confirmedToken = nil
        return revisionToken!
    }

    /// Call before every ROI, column-date, row, legend or timezone change.
    @discardableResult
    public mutating func invalidateSelection() -> PhotoReviewToken? {
        guard sourceID != nil else { return nil }
        advanceRevision()
        return revisionToken
    }

    /// Admits one correlated OCR completion, then invalidates its token and any old review.
    /// Read `revisionToken` again when presenting the newly admitted observations.
    @discardableResult
    public mutating func acceptOCR(_ token: PhotoReviewToken) -> Bool {
        guard revisionToken == token else { return false }
        advanceRevision()
        return true
    }

    /// The caller must first require complete, explicitly reviewed columns and a valid plan.
    @discardableResult
    public mutating func confirmSelection(_ token: PhotoReviewToken) -> Bool {
        guard revisionToken == token else { return false }
        confirmedToken = token
        return true
    }

    public mutating func discardSource() {
        sourceID = nil
        revision = 0
        confirmedToken = nil
    }

    private mutating func advanceRevision() {
        confirmedToken = nil
        if revision == UInt64.max {
            // A new identity prevents revision wrap from re-admitting an ancient token.
            sourceID = UUID()
            revision = 0
        } else {
            revision += 1
        }
    }
}

public enum PhotoColumnDisposition: String, Sendable {
    case unreviewed
    case shift
    case noShift
}

public enum PhotoReviewCompleteness {
    /// Only an explicit human disposition resolves an OCR-empty column.
    /// This checks review coverage, not whether a shift has valid times or matches admitted rows.
    public static func validate(dates: [String], states: [PhotoColumnDisposition],
                                year: Int, month: Int) throws -> Bool {
        guard dates.count == 7, states.count == 7 else {
            throw ScheduleError("Проверь семь дат и семь состояний колонок недели.")
        }
        guard (1900...2200).contains(year), (1...12).contains(month) else {
            throw ScheduleError("Явно выбери корректный год и месяц отбора смен.")
        }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        var instants: [Date] = []
        var requiredIndices: [Int] = []
        for (index, value) in dates.enumerated() {
            let parts = try ScheduleValidator.dateParts(value)
            guard let date = calendar.date(from: parts),
                  calendar.dateComponents([.year, .month, .day], from: date) == parts else {
                throw ScheduleError("В колонках недели есть несуществующая дата.")
            }
            instants.append(date)
            if parts.year == year, parts.month == month { requiredIndices.append(index) }
        }
        guard zip(instants, instants.dropFirst()).allSatisfy({ $1.timeIntervalSince($0) == 86_400 }) else {
            throw ScheduleError("Даты колонок должны идти семь последовательных дней слева направо.")
        }
        guard !requiredIndices.isEmpty else { return false }
        return requiredIndices.allSatisfy { states[$0] != .unreviewed }
    }
}

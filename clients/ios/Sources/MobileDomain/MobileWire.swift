import Foundation

public enum MobileValidationError: Error { case endpoint, fingerprint, shape, bounds, correlation }

public struct PairedEndpoint: Codable, Equatable, Sendable {
    public let url: URL
    public let fingerprint: String
    public var host: String { url.host ?? "" }
    public var port: Int { url.port ?? 443 }
    public var requiresClientIdentity: Bool { !Self.isLocalHost(host) }

    public init(url: String, fingerprint: String) throws {
        guard url.utf8.count <= 2_048,
              let components = URLComponents(string: url.trimmingCharacters(in: .whitespacesAndNewlines)),
              components.scheme?.lowercased() == "https", let host = components.host,
              !host.isEmpty, host.utf8.count <= 253, components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil,
              components.path.isEmpty || components.path == "/",
              (1...65535).contains(components.port ?? 443),
              Self.isLocalHost(host) || (Self.isPublicIPv4(host) && (components.port ?? 443) == 443),
              let value = components.url else {
            throw MobileValidationError.endpoint
        }
        let pin = fingerprint.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard pin.count == 64, pin.unicodeScalars.allSatisfy({
            (48...57).contains($0.value) || (97...102).contains($0.value)
        }) else { throw MobileValidationError.fingerprint }
        self.url = value
        self.fingerprint = pin
    }

    private static func isPublicIPv4(_ host: String) -> Bool {
        let parts = host.split(separator: ".", omittingEmptySubsequences: false)
        let numbers = parts.compactMap { UInt8($0) }
        return numbers.count == 4 && parts.count == 4
            && zip(parts, numbers).allSatisfy { String($0.1) == $0.0 }
            && numbers[0] > 0 && numbers[0] < 224
    }

    private static func isLocalHost(_ host: String) -> Bool {
        let name = host.lowercased()
        if name == "localhost" || name == "::1" || name.hasSuffix(".local") { return true }
        let parts = name.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return false }
        let bytes = parts.compactMap { Int($0) }
        guard bytes.count == 4, zip(parts, bytes).allSatisfy({ String($0.1) == $0.0 && (0...255).contains($0.1) }) else { return false }
        return bytes[0] == 10 || bytes[0] == 127 || (bytes[0] == 172 && (16...31).contains(bytes[1]))
            || (bytes[0] == 192 && bytes[1] == 168) || (bytes[0] == 169 && bytes[1] == 254)
    }
}

public struct MobilePeer: Codable, Equatable, Sendable {
    public let endpoint: PairedEndpoint
    public let deviceID: String
    public let token: String
    public let expiresAt: Date
    public let profileID: String
    public let capabilities: [String]
    public var binding: String { "\(endpoint.url.absoluteString)\n\(endpoint.fingerprint)\n\(deviceID)\n\(profileID)" }

    public init(endpoint: PairedEndpoint, pairing: PairingReceipt) throws {
        try pairing.validate()
        self.endpoint = endpoint; deviceID = pairing.deviceID; token = pairing.token
        expiresAt = pairing.expiresAt; profileID = pairing.profileID; capabilities = pairing.capabilities
    }

    public func validate() throws {
        _ = try PairedEndpoint(url: endpoint.url.absoluteString, fingerprint: endpoint.fingerprint)
        try PairingReceipt(deviceID: deviceID, token: token, expiresAt: expiresAt,
                           profileID: profileID, capabilities: capabilities).validate()
    }
}

public struct PairingReceipt: Codable, Sendable {
    public let deviceID: String
    public let token: String
    public let expiresAt: Date
    public let profileID: String
    public let capabilities: [String]
    public func validate() throws {
        guard UUID(uuidString: deviceID) != nil, boundedID(profileID),
              (32...128).contains(token.utf8.count), token.unicodeScalars.allSatisfy({ (33...126).contains($0.value) }),
              capabilities.count <= 16, Set(capabilities).count == capabilities.count,
              capabilities.allSatisfy({ boundedID($0, limit: 80) }) else { throw MobileValidationError.shape }
    }
}

public enum CoreConnectionState: String, Codable, Sendable { case ready, starting, stopped, error }
public enum SourceConnectionState: String, Codable, Sendable { case connected, disconnected, expired, unknown }
public struct MobileSourceStatus: Codable, Identifiable, Sendable {
    public let id: String
    public let connection: SourceConnectionState
    public let capabilities: [String]
}
public struct MobileStatus: Codable, Sendable {
    public let ready: Bool
    public let coreState: CoreConnectionState
    public let profileID: String
    public let sessionID: String?
    public let sourceStatuses: [MobileSourceStatus]
    public func validate(profile: String) throws {
        guard profileID == profile, boundedID(profileID), sessionID.map({ boundedID($0) }) ?? true,
              ready == (coreState == .ready), sourceStatuses.count <= 3,
              Set(sourceStatuses.map(\.id)).count == sourceStatuses.count,
              sourceStatuses.allSatisfy({ ["calendar", "gmail", "telegram"].contains($0.id)
                  && $0.capabilities.count <= 16 && $0.capabilities.allSatisfy({ boundedID($0, limit: 80) }) }) else {
            throw MobileValidationError.correlation
        }
    }
}

public enum ConversationState: String, Codable, Sendable { case open, closed }
public struct MobileConversation: Codable, Identifiable, Sendable {
    public let id: String
    public let startedAt: Date
    public let status: ConversationState
}
public struct MobileSessions: Codable, Sendable {
    public let activeSessionID: String?
    public let sessions: [MobileConversation]
    public let truncated: Bool
    public func validate() throws {
        guard sessions.count <= 100, Set(sessions.map(\.id)).count == sessions.count,
              sessions.allSatisfy({ boundedID($0.id) }), activeSessionID.map({ boundedID($0) }) ?? true else {
            throw MobileValidationError.bounds
        }
    }
}
public enum MessageRole: String, Codable, Sendable { case user, assistant }
public enum MessageState: String, Codable, Sendable { case completed, pending, failed, unknown }
public struct MobileMessage: Codable, Identifiable, Sendable {
    public let id: String
    public let role: MessageRole
    public let text: String
    public let createdAt: Date
    public let status: MessageState
}
public struct MobileHistory: Codable, Sendable {
    public let sessionID: String
    public let messages: [MobileMessage]
    public let truncated: Bool
    public func validate(session: String) throws {
        guard sessionID == session, messages.count <= 64,
              Set(messages.map(\.id)).count == messages.count,
              messages.allSatisfy({ boundedID($0.id) && $0.text.unicodeScalars.count <= 64_000 }) else {
            throw MobileValidationError.correlation
        }
    }
}
public enum OperationState: String, Codable, Sendable { case completed, pending, unknown, failed }
public enum ResultKind: String, Codable, Sendable { case conversation, assistant }
public enum ActionKind: String, Codable, Sendable { case calendar, reminder, clarification, connection_required, file, search, places, error }
public enum ActionState: String, Codable, Sendable { case completed, partial, empty, permission_required, pending, unknown, failed }
public enum MeetingAvailability: String, Codable, Sendable {
    case free, conflict, duration_needed, unavailable
}

public struct MeetingOverlap: Codable, Sendable {
    public let title: String
    public let start: Date
    public let end: Date
}

public struct MobileMeeting: Codable, Sendable {
    public let title: String
    public let peer: String?
    public let start: Date
    public let end: Date?
    public let timezone: String
    public let availability: MeetingAvailability
    public let canAdd: Bool
    public let overlap: MeetingOverlap?

    func validate() throws {
        guard !title.isEmpty, title.count <= 512, (peer?.count ?? 0) <= 100,
              TimeZone(identifier: timezone) != nil,
              end.map({ $0 > start }) ?? true,
              !canAdd || availability == .free,
              availability != .duration_needed || end == nil,
              availability != .free || end != nil,
              (availability == .conflict) == (overlap != nil) else { throw MobileValidationError.shape }
        if let overlap {
            guard let end, !overlap.title.isEmpty, overlap.title.count <= 512,
                  start <= overlap.start, overlap.start < overlap.end, overlap.end <= end else {
                throw MobileValidationError.shape
            }
        }
    }
}
public struct MobileActionCard: Codable, Sendable {
    public let type: ActionKind
    public let title: String
    public let body: String
    public let source: String?
    public let observedAt: Date?
    public let expiresAt: Date?
    public let status: ActionState
    public let meeting: MobileMeeting?
    public let calendarWriteConfirmed: Bool?
    public func validate() throws {
        if meeting != nil || calendarWriteConfirmed == true {
            guard type == .calendar, source == "telegram+calendar",
                  calendarWriteConfirmed != true || (status == .completed && meeting == nil),
                  meeting?.canAdd != true || (expiresAt != nil && [.empty, .completed].contains(status))
            else { throw MobileValidationError.shape }
            try meeting?.validate()
        }
        guard title.utf8.count <= 2_000, body.unicodeScalars.count <= 24_000,
              (source?.utf8.count ?? 0) <= 2_000,
              observedAt == nil || expiresAt == nil || observedAt! <= expiresAt! else {
            throw MobileValidationError.bounds
        }
    }
}
public struct MobileOperation: Codable, Sendable {
    public let requestID: UUID
    public let state: OperationState
    public let kind: ResultKind?
    public let sessionID: String?
    public let text: String?
    public let interactionID: String?
    public let card: MobileActionCard?
    public func validate(request: PendingMobileRequest) throws {
        guard requestID == request.id, sessionID.map({ boundedID($0) }) ?? true,
              request.sessionID == nil || sessionID == request.sessionID,
              (text?.unicodeScalars.count ?? 0) <= 64_000,
              interactionID.map({ boundedID($0) }) ?? true else { throw MobileValidationError.correlation }
        try card?.validate()
        if request.kind == .chat && state == .completed {
            guard kind != nil, sessionID != nil, text != nil,
                  kind != .conversation || interactionID != nil,
                  kind != .assistant || card != nil else { throw MobileValidationError.shape }
        }
        if request.kind == .newSession && state == .completed && sessionID == nil { throw MobileValidationError.shape }
    }
}
public enum PendingMobileKind: String, Codable, Sendable { case chat, newSession }
public struct PendingMobileRequest: Codable, Equatable, Sendable {
    public let id: UUID
    public let kind: PendingMobileKind
    public let sessionID: String?
    public init(id: UUID = UUID(), kind: PendingMobileKind, sessionID: String?) {
        self.id = id; self.kind = kind; self.sessionID = sessionID
    }
}
public struct MobileDraftState: Codable, Sendable {
    public let peerBinding: String
    public let draft: String
    public let pending: PendingMobileRequest?
    public let lastConfirmedWrite: PendingMobileRequest?
    public init(peerBinding: String, draft: String, pending: PendingMobileRequest?,
                lastConfirmedWrite: PendingMobileRequest? = nil) {
        self.peerBinding = peerBinding; self.draft = draft; self.pending = pending
        self.lastConfirmedWrite = lastConfirmedWrite
    }
    public func validate() throws {
        if let receipt = lastConfirmedWrite {
            guard pending == nil, receipt.kind == .chat, receipt.sessionID.map({ boundedID($0) }) == true else {
                throw MobileValidationError.correlation
            }
        }
        guard peerBinding.utf8.count <= 1_024, draft.unicodeScalars.count <= 8_000,
              pending?.kind != .chat || pending?.sessionID.map({ boundedID($0) }) == true else {
            throw MobileValidationError.bounds
        }
    }
}
public enum ReminderState: String, Codable, Sendable { case scheduled, due, completed, cancelled, unknown }
public enum ReminderNotificationState: String, Codable, Sendable { case not_requested, permission_required, scheduled, delivered, unknown, failed }
public struct MobileReminder: Codable, Identifiable, Sendable {
    public let id: UUID
    public let title: String
    public let dueAt: Date
    public let timezone: String
    public let state: ReminderState
    public let notificationState: ReminderNotificationState
}
public struct MobileReminders: Codable, Sendable {
    public let items: [MobileReminder]
    public let truncated: Bool
    public func validate() throws {
        guard items.count <= 500, Set(items.map(\.id)).count == items.count,
              items.allSatisfy({ $0.title.utf8.count <= 4_000 && TimeZone(identifier: $0.timezone) != nil }) else {
            throw MobileValidationError.bounds
        }
    }
}
public struct MobileRevokeReceipt: Codable, Sendable { public let revoked: Bool }
public enum MobileErrorCode: String, Codable, Sendable {
    case invalid_request, unauthorized, forbidden, pairing_closed, pairing_expired, pairing_rate_limited
    case device_revoked, device_expired, profile_changed, session_closed, session_missing, request_id_conflict
    case request_unknown, request_pending, core_unavailable, busy, too_large, deadline_exceeded
    case operation_failed, not_supported, source_grant_required
}
public struct MobileWireError: Codable, Sendable { public let code: MobileErrorCode; public let retryable: Bool; public let requestID: UUID? }
public struct MobileEnvelope<Value: Decodable & Sendable>: Decodable, Sendable {
    public let ok: Bool
    public let data: Value?
    public let error: MobileWireError?
    public func result() throws -> Value {
        if ok, error == nil, let data { return data }
        if !ok, data == nil, let error { throw error.code }
        throw MobileValidationError.shape
    }
}
extension MobileErrorCode: Error {}

public enum MobileJSON {
    public static func decoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom { decoder in
            let value = try decoder.singleValueContainer().decode(String.self)
            guard value.hasSuffix("Z") || value.hasSuffix("+00:00") else { throw MobileValidationError.shape }
            for options: ISO8601DateFormatter.Options in [[.withInternetDateTime, .withFractionalSeconds], [.withInternetDateTime]] {
                let formatter = ISO8601DateFormatter(); formatter.formatOptions = options
                if let date = formatter.date(from: value) { return date }
            }
            throw MobileValidationError.shape
        }
        return decoder
    }
    public static func decode<Value: Decodable & Sendable>(_ type: Value.Type, from data: Data) throws -> Value {
        guard data.count <= 1_048_576 else { throw MobileValidationError.bounds }
        return try decoder().decode(type, from: data)
    }
}

private func boundedID(_ value: String, limit: Int = 128) -> Bool {
    !value.isEmpty && value.utf8.count <= limit && !value.unicodeScalars.contains { $0.value < 33 || $0.value == 127 }
}

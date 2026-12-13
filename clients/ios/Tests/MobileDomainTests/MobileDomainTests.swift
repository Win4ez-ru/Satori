import Foundation
import MobileDomain
import Testing

private let pin = String(repeating: "a", count: 64)
private func wire<T: Decodable & Sendable>(_ type: T.Type, _ value: Any) throws -> T {
    try MobileJSON.decode(type, from: JSONSerialization.data(withJSONObject: value))
}

@Test(arguments: ["http://192.168.1.2:9443", "https://example.com:9443", "https://8.8.8.8:8080", "https://u:p@10.0.0.2", "https://10.0.0.2/api", "https://10.0.0.2?token=secret", "https://10.0.0.2#fragment", "https://010.0.0.2", "https://10.0.0.2:0"])
func endpointRejectsUnexpectedScope(_ endpoint: String) {
    #expect(throws: MobileValidationError.self) { try PairedEndpoint(url: endpoint, fingerprint: pin) }
}

@Test func publicHTTPSRequiresDeviceIdentity() throws {
    #expect(try PairedEndpoint(url: "https://198.51.100.45:443", fingerprint: pin).requiresClientIdentity)
    #expect(try !PairedEndpoint(url: "https://10.77.53.1:18766", fingerprint: pin).requiresClientIdentity)
}

@Test(arguments: ["https://192.168.1.2:9443", "https://satori.local:8443", "https://127.0.0.1:9443", "https://10.0.0.2:9443", "https://172.16.0.2:9443"])
func localHTTPSAndExactPinAreAccepted(_ endpoint: String) throws {
    let value = try PairedEndpoint(url: endpoint, fingerprint: pin.uppercased())
    #expect(value.fingerprint == pin)
    #expect(value.url.scheme == "https")
}

@Test(arguments: ["", String(repeating: "0", count: 63), String(repeating: "g", count: 64), String(repeating: "0", count: 65)])
func invalidCertificatePinRejects(_ value: String) {
    #expect(throws: MobileValidationError.self) { try PairedEndpoint(url: "https://10.0.0.2", fingerprint: value) }
}

@Test(arguments: ["2026-10-31T10:20:30Z", "2026-10-31T10:20:30.123456+00:00"])
func serverDatesAcceptBothContractForms(_ date: String) throws {
    let result = try wire(MobileSessions.self, ["activeSessionID": "session", "sessions": [["id": "session", "startedAt": date, "status": "open"]], "truncated": false])
    try result.validate(); #expect(result.sessions.count == 1)
}

@Test func nonUTCAndUnknownEnumsReject() throws {
    #expect(throws: (any Error).self) {
        try wire(MobileSessions.self, ["activeSessionID": NSNull(), "sessions": [["id": "s", "startedAt": "2026-10-31T13:20:30+03:00", "status": "open"]], "truncated": false])
    }
    #expect(throws: (any Error).self) {
        try wire(MobileHistory.self, ["sessionID": "s", "messages": [["id": "1", "role": "system", "text": "untrusted", "createdAt": "2026-10-31T10:20:30Z", "status": "completed"]], "truncated": false])
    }
}

@Test func operationCannotCrossRequestOrConversation() throws {
    let request = PendingMobileRequest(kind: .chat, sessionID: "first")
    let other = try wire(MobileOperation.self, ["requestID": request.id.uuidString, "state": "completed", "kind": "conversation", "sessionID": "second", "text": "SYNTHETIC", "interactionID": "i", "card": NSNull()])
    #expect(throws: MobileValidationError.self) { try other.validate(request: request) }
    let wrongID = try wire(MobileOperation.self, ["requestID": UUID().uuidString, "state": "pending", "sessionID": "first"])
    #expect(throws: MobileValidationError.self) { try wrongID.validate(request: request) }
}

@Test func ordinaryReplyNeedsCommittedInteraction() throws {
    let request = PendingMobileRequest(kind: .chat, sessionID: "s")
    let value = try wire(MobileOperation.self, ["requestID": request.id.uuidString, "state": "completed", "kind": "conversation", "sessionID": "s", "text": "SYNTHETIC"])
    #expect(throws: MobileValidationError.self) { try value.validate(request: request) }
}

@Test func historyCoverageAndDuplicateIdentityAreChecked() throws {
    let message: [String: Any] = ["id": "i", "role": "user", "text": "<img src=tracker> plain external syntax", "createdAt": "2026-10-31T10:20:30Z", "status": "completed"]
    let value = try wire(MobileHistory.self, ["sessionID": "s", "messages": [message, message], "truncated": false])
    #expect(throws: MobileValidationError.self) { try value.validate(session: "s") }
    let plain = try wire(MobileHistory.self, ["sessionID": "s", "messages": [message], "truncated": true])
    try plain.validate(session: "s"); #expect(plain.messages[0].text.hasPrefix("<img")); #expect(plain.truncated)
}

@Test func unknownRequestPersistsWithoutBodyOrActionCard() throws {
    let pending = PendingMobileRequest(kind: .chat, sessionID: "s")
    let value = MobileDraftState(peerBinding: "synthetic-peer", draft: "SYNTHETIC DRAFT", pending: pending)
    try value.validate()
    let data = try JSONEncoder().encode(value)
    let roundtrip = try MobileJSON.decode(MobileDraftState.self, from: data)
    #expect(roundtrip.pending == pending)
    #expect(roundtrip.draft == value.draft)
    #expect(!String(decoding: data, as: UTF8.self).contains("card"))
}

@Test func wireAndDraftBoundsRemainStrict() throws {
    #expect(throws: MobileValidationError.self) { try MobileJSON.decode(MobileSessions.self, from: Data(repeating: 0, count: 1_048_577)) }
    #expect(throws: MobileValidationError.self) { try MobileDraftState(peerBinding: "p", draft: String(repeating: "я", count: 8_001), pending: nil).validate() }
}

@Test func profileMismatchAndContradictoryEnvelopeReject() throws {
    let status = try wire(MobileStatus.self, ["ready": true, "coreState": "ready", "profileID": "other", "sessionID": NSNull(), "sourceStatuses": []])
    #expect(throws: MobileValidationError.self) { try status.validate(profile: "expected") }
    let envelope = try wire(MobileEnvelope<MobileRevokeReceipt>.self, ["ok": true, "data": ["revoked": true], "error": ["code": "operation_failed", "retryable": false, "requestID": NSNull()]])
    #expect(throws: MobileValidationError.self) { try envelope.result() }
}

@Test func completedSourceReadNeedsAnActionCard() throws {
    let request = PendingMobileRequest(kind: .chat, sessionID: "paired-session")
    let receipt: [String: Any] = [
        "requestID": request.id.uuidString, "sessionID": "paired-session",
        "state": "completed", "kind": "assistant", "text": ""
    ]
    let missingCard = try wire(MobileOperation.self, receipt)
    #expect(throws: MobileValidationError.self) { try missingCard.validate(request: request) }
    let card: [String: Any] = [
        "type": "calendar", "title": "Calendar", "status": "partial",
        "body": "Training", "source": "caldav",
        "observedAt": "2026-11-27T12:00:00.123456+00:00",
        "expiresAt": "2026-11-27T12:01:00+00:00"
    ]
    let operation = try wire(MobileOperation.self, receipt.merging(["card": card]) { _, value in value })
    try operation.validate(request: request)
    #expect(operation.card?.type == .calendar)
    #expect(operation.card?.status == .partial)
    #expect(operation.card?.body == "Training")
    #expect(operation.interactionID == nil)
}

@Test func conflictingOrIncompleteMeetingCannotAdvertiseAdd() throws {
    let meeting: [String: Any] = ["title":"Покер", "start":"2099-12-04T16:00:00Z", "end":"2099-12-04T18:00:00Z",
        "timezone":"Europe/Moscow", "availability":"conflict", "canAdd":true, "overlap":[
            "title":"Созвон", "start":"2099-12-04T16:45:00Z", "end":"2099-12-04T17:30:00Z"]]
    var card: [String: Any] = ["type":"calendar", "source":"telegram+calendar", "title":"Встреча", "body":"",
        "expiresAt":"2099-12-03T00:00:00Z", "status":"completed", "meeting": meeting]
    #expect(throws: MobileValidationError.self) { try wire(MobileActionCard.self, card).validate() }
    var free = meeting
    free["availability"] = "free"
    free.removeValue(forKey: "overlap")
    card["meeting"] = free
    try wire(MobileActionCard.self, card).validate()
    card["status"] = "partial"
    #expect(throws: MobileValidationError.self) { try wire(MobileActionCard.self, card).validate() }
    card["status"] = "completed"
    card["calendarWriteConfirmed"] = true
    #expect(throws: MobileValidationError.self) { try wire(MobileActionCard.self, card).validate() }
}

import CryptoKit
import Foundation
import Security
import MobileDomain
import XCTest
@testable import Satori

/// Synthetic transport and in-memory stores; never requests system permissions or accounts.
@MainActor final class MobileCompanionTests: XCTestCase {
    private func fixture(calendar: Bool = false, meeting: Bool = false, reminders: Bool = false) throws -> (MobileCompanionModel, TestPeerStore, TestDraftStore, SyntheticMobileAPI) {
        let pairing: [String: Any] = [
            "deviceID": "96000000-0000-0000-0000-000000000001", "profileID": "synthetic-profile",
            "token": "synthetic-device-token-never-a-real-key", "expiresAt": "2099-01-01T00:00:00Z",
            "capabilities": ["chat", "history"] + (calendar ? ["source.calendar"] : []) + (meeting ? ["source.telegram"] : []) + (reminders ? ["reminders"] : [])
        ]
        let receipt = try MobileJSON.decode(PairingReceipt.self, from: JSONSerialization.data(withJSONObject: pairing))
        let endpoint = try PairedEndpoint(url: "https://127.0.0.1:9443", fingerprint: String(repeating: "a", count: 64))
        let peers = TestPeerStore(try MobilePeer(endpoint: endpoint, pairing: receipt))
        let drafts = TestDraftStore()
        let api = SyntheticMobileAPI()
        return (MobileCompanionModel(peerStore: peers, draftStore: drafts, makeAPI: { _ in api }), peers, drafts, api)
    }
    private func until(_ predicate: @escaping () -> Bool) async throws {
        for _ in 0..<400 {
            if predicate() { return }
            try await Task.sleep(for: .milliseconds(5))
        }
        XCTFail("Synthetic operation did not settle")
    }

    nonisolated func testPinnedCertificateRequiresExactLeafSANAndValidityDates() throws {
        // Disposable synthetic certificate only; its private key is never included.
        let der = try XCTUnwrap(Data(base64Encoded: "MIIBoDCCAUWgAwIBAgIJAKuUMyq5BpqYMAoGCCqGSM49BAMCMDExLzAtBgNVBAMMJlNhdG9yaSBzeW50aGV0aWMgdHJhbnNwb3J0IGNlcnRpZmljYXRlMB4XDTI2MTAzMTA0NTgzNloXDTI3MTAzMTA0NTgzNlowMTEvMC0GA1UEAwwmU2F0b3JpIHN5bnRoZXRpYyB0cmFuc3BvcnQgY2VydGlmaWNhdGUwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAATeipRIPR8EvBna4ZPruopCJJ/WCNCmPO22DWnAQ1JjjcBUMU16Ustx/5H6m4HgnFMI14+tOfA73zJzCkoDXdbPo0YwRDAPBgNVHREECDAGhwR/AAABMAwGA1UdEwEB/wQCMAAwDgYDVR0PAQH/BAQDAgeAMBMGA1UdJQQMMAoGCCsGAQUFBwMBMAoGCCqGSM49BAMCA0kAMEYCIQCisj9sla3kGgQSLfIQQ+fc5RYEnShtu1L5N3pRnPPIhQIhAOCu1ar7vQZNugMeS72z5JIZtU70h81NvDcb6qv80nqp"))
        let certificate = try XCTUnwrap(SecCertificateCreateWithData(nil, der as CFData))
        let digest = SHA256.hash(data: der).map { String(format: "%02x", $0) }.joined()
        func accepts(host: String = "127.0.0.1", pin: String? = nil, date: String = "2027-01-01T00:00:00Z") throws -> Bool {
            var trust: SecTrust?
            XCTAssertEqual(SecTrustCreateWithCertificates(certificate, SecPolicyCreateSSL(true, host as CFString), &trust), errSecSuccess)
            let endpoint = try PairedEndpoint(url: "https://\(host):9443", fingerprint: pin ?? digest)
            return MobileCertificatePolicy.accepts(try XCTUnwrap(trust), endpoint: endpoint,
                date: try XCTUnwrap(ISO8601DateFormatter().date(from: date)))
        }
        XCTAssertTrue(try accepts())
        XCTAssertFalse(try accepts(host: "127.0.0.2"))
        XCTAssertFalse(try accepts(pin: String(repeating: "0", count: 64)))
        XCTAssertFalse(try accepts(date: "2020-01-01T00:00:00Z"))
        XCTAssertFalse(try accepts(date: "2099-01-01T00:00:00Z"))
    }

    func testRestoreOnlyReadsSameProfileAndShowsPlainHistory() async throws {
        let (model, _, _, api) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        XCTAssertTrue(model.connected); XCTAssertTrue(model.ready)
        XCTAssertEqual(model.messages.first?.text, "Synthetic <plain> history")
        let records = await api.records
        XCTAssertTrue(records.allSatisfy { $0.method == "GET" })
        XCTAssertEqual(model.sessionID, SyntheticMobileAPI.session)
        model.suspend()
    }

    func testUnpairedHTTPSCheckNeedsNoCodeAndReportsTheTransportResult() async throws {
        let endpoint = try PairedEndpoint(url: "https://203.0.113.8:443", fingerprint: String(repeating: "a", count: 64))
        for (failure, expected) in [(nil, "HTTPS работает"), (URLError.Code.timedOut, "Не удалось проверить HTTPS")] {
            let api = SyntheticMobileAPI()
            await api.setProbeFailure(failure)
            let peers = TestPeerStore(nil)
            let model = MobileCompanionModel(peerStore: peers, draftStore: TestDraftStore(), makeAPI: { _ in api })
            model.checkHTTPS(endpoint)
            try await until { !model.busy }
            XCTAssertEqual(model.connection, expected)
            if failure != nil { XCTAssertTrue(model.notice.contains("-1001")) }
            let records = await api.records
            XCTAssertEqual(records.map(\.method), ["GET"])
            XCTAssertEqual(records.map(\.path), ["/v1/status"])
            XCTAssertNil(model.peer)
            XCTAssertNil(peers.value)
        }
    }

    func testUnknownWritePersistsBeforePOSTAndNeverReplaysOnResumeOrRestart() async throws {
        let (model, peers, drafts, api) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        await api.setFailPost(true)
        await api.observeBeforePost { XCTAssertNotNil(drafts.value?.pending) }
        model.draft = "Synthetic request"; model.send()
        try await until { model.pending != nil && !model.busy }
        let original = try XCTUnwrap(model.pending)
        XCTAssertEqual(drafts.value?.pending, original); XCTAssertFalse(model.canSend)
        model.send(); model.suspend(); model.activate()
        try await until { model.connected }
        let restarted = MobileCompanionModel(peerStore: peers, draftStore: drafts, makeAPI: { _ in api })
        restarted.restore(); try await until { restarted.lastSync != nil }
        XCTAssertEqual(restarted.pending, original)
        let records = await api.records
        XCTAssertEqual(records.filter { $0.method == "POST" }.count, 1)
        model.suspend(); restarted.suspend()
    }

    func testReconciliationUsesGETAndOnlyCorrelatedCompletedReplyClearsDraft() async throws {
        let (model, _, drafts, api) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        await api.setFailPost(true)
        model.draft = "Synthetic request"; model.send()
        try await until { model.pending != nil && !model.busy }
        let request = try XCTUnwrap(model.pending)
        model.reconcile(); try await until { model.pending == nil && !model.busy }
        XCTAssertEqual(model.draft, ""); XCTAssertNil(drafts.value?.pending)
        let records = await api.records
        XCTAssertEqual(records.filter { $0.method == "POST" }.count, 1)
        XCTAssertTrue(records.contains { $0.method == "GET" && $0.path == "/v1/requests/" + request.id.uuidString })
        model.suspend()
    }

    func testChatDisplaysServerCalendarCardAndRemovesItAfterGrantEnds() async throws {
        let (model, _, _, api) = try fixture(calendar: true)
        await api.setCalendarStatus("connected")
        model.restore(); try await until { model.lastSync != nil }
        model.draft = "Что в календаре сегодня?"
        model.send()
        try await until { model.card?.type == .calendar && !model.busy }
        XCTAssertEqual(model.card?.body, "Public calendar event")
        XCTAssertEqual(model.card?.status, .partial)
        XCTAssertFalse(model.messages.contains { $0.text == "Public calendar event" })
        let posts = await api.records.filter { $0.method == "POST" }
        XCTAssertEqual(posts.map(\.path), ["/v1/chat"])
        await api.setCalendarStatus("disconnected")
        model.refresh()
        try await until { model.card == nil && model.sourceStatuses.first?.connection == .disconnected }
        model.suspend()
    }

    func testForegroundMeetingReadShowsOneCardAndKeepsHistory() async throws {
        let (model, _, drafts, api) = try fixture(calendar: true, meeting: true)
        await api.setCalendarStatus("connected")
        model.restore()
        try await until { model.card?.source == "telegram+calendar" }
        model.refresh()
        try await Task.sleep(for: .milliseconds(50))
        let posts = await api.records.filter { $0.method == "POST" }
        XCTAssertEqual(posts.map(\.path), ["/v1/chat"])
        XCTAssertEqual(model.messages.map(\.text), ["Synthetic <plain> history"])
        XCTAssertNil(drafts.value?.pending)
        model.suspend()
    }

    func testMeetingButtonAndTypedCommandRecoverTheSameConfirmedWriteAfterRestart() async throws {
        for button in [true, false] {
            let (model, peers, drafts, api) = try fixture(calendar: true, meeting: true)
            await api.enableMeeting()
            await api.setCalendarStatus("connected")
            model.restore()
            try await until { model.canAddMeeting }
            await api.setFailPost(true)
            if button { model.addMeeting(); model.addMeeting() }
            else { model.draft = "добавь"; model.send() }
            try await until { model.pending != nil && !model.busy }
            let id = try XCTUnwrap(model.pending)
            model.suspend()
            let reopened = MobileCompanionModel(peerStore: peers, draftStore: drafts, makeAPI: { _ in api })
            reopened.restore()
            try await until { reopened.lastSync != nil }
            XCTAssertNil(reopened.card)
            reopened.reconcile()
            try await until { reopened.card?.calendarWriteConfirmed == true }
            XCTAssertEqual(drafts.value?.lastConfirmedWrite, id)
            reopened.suspend()
            let next = MobileCompanionModel(peerStore: peers, draftStore: drafts, makeAPI: { _ in api })
            next.restore()
            try await until { next.card?.calendarWriteConfirmed == true }
            let texts = await api.postTexts
            XCTAssertEqual(texts, ["Проверь встречу из Telegram", "добавь"])
            let requests = await api.records.filter { $0.path == "/v1/requests/" + id.id.uuidString }
            XCTAssertTrue(requests.count >= 2 && requests.allSatisfy { $0.method == "GET" })
            next.suspend()
        }
    }

    func testForegroundMeetingReadLeavesUnsentDraftAlone() async throws {
        let (model, peers, drafts, api) = try fixture(calendar: true, meeting: true)
        drafts.value = MobileDraftState(peerBinding: try XCTUnwrap(peers.value).binding, draft: "Мой черновик", pending: nil)
        await api.setCalendarStatus("connected")
        model.restore()
        try await until { model.lastSync != nil }
        let posts = await api.records.filter { $0.method == "POST" }
        XCTAssertTrue(posts.isEmpty)
        XCTAssertEqual(model.draft, "Мой черновик")
        XCTAssertNil(model.card)
        model.suspend()
    }

    func testRefreshPreservesExplicitCalendarActionReply() async throws {
        let (model, _, _, api) = try fixture(calendar: true, meeting: true)
        await api.setCalendarStatus("disconnected")
        model.restore()
        try await until { model.lastSync != nil }
        await api.setCalendarStatus("connected")
        model.draft = "Добавь"
        model.send()
        try await until { model.card != nil && !model.busy }
        model.refresh()
        try await until { model.sourceStatuses.first?.connection == .connected }
        try await Task.sleep(for: .milliseconds(50))
        let posts = await api.records.filter { $0.method == "POST" }
        XCTAssertEqual(posts.count, 1)
        XCTAssertEqual(model.card?.source, "telegram+calendar")
        model.suspend()
    }

    func testSourceResultCannotAppearWithoutDeviceCalendarPermission() async throws {
        let (model, _, _, api) = try fixture()
        await api.setCalendarStatus("connected")
        model.restore(); try await until { model.lastSync != nil }
        model.draft = "Что в календаре?"
        model.send()
        try await until { model.pending != nil && !model.busy }
        XCTAssertNil(model.card)
        XCTAssertEqual(model.draft, "Что в календаре?")
        model.suspend()
    }

    func testBackgroundRejectsLateCommittedResponseAndKeepsUnknownRequest() async throws {
        let (model, _, _, api) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        await api.setHoldPost(true)
        model.draft = "Synthetic draft"; model.send()
        try await until { model.pending != nil }
        for _ in 0..<200 { if await api.postWaiting { break }; try await Task.sleep(for: .milliseconds(5)) }
        model.suspend(); await api.releasePost()
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertNotNil(model.pending); XCTAssertEqual(model.draft, "Synthetic draft")
        XCTAssertNil(model.card); XCTAssertFalse(model.connected)
    }

    func testUnwritableDraftPreventsAnyPOST() async throws {
        let (model, _, drafts, api) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        drafts.failSave = true; model.draft = "Synthetic request"; model.send()
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertNil(model.pending); XCTAssertFalse(model.canSend)
        let records = await api.records
        XCTAssertFalse(records.contains { $0.method == "POST" })
        model.suspend()
    }

    func testUnreadableRequestJournalCannotBeOverwrittenByTypingOrNewSession() async throws {
        let (model, _, drafts, api) = try fixture()
        drafts.failLoad = true
        model.restore(); model.refresh()
        try await until { model.lastSync != nil }
        XCTAssertFalse(model.canStartSession)
        model.draft = "Synthetic replacement"; model.newSession(); model.send()
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertNil(drafts.value)
        let records = await api.records
        XCTAssertFalse(records.contains { $0.method == "POST" })
        model.suspend()
    }

    func testWrongProfileDropsVisibleHistoryAndNeverRequestsItUnderChangedIdentity() async throws {
        let (model, _, _, api) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        await api.setWrongProfile(true)
        model.refresh(); try await until { !model.connected }
        XCTAssertTrue(model.messages.isEmpty); XCTAssertNil(model.card)
        let records = await api.records
        XCTAssertEqual(records.filter { $0.path.hasPrefix("/v1/history") }.count, 1)
        model.suspend()
    }

    func testReminderPermissionDoesNotDisableOrdinaryChat() async throws {
        let (model, _, _, _) = try fixture(reminders: true)
        model.restore()
        try await until { model.lastSync != nil }
        XCTAssertNotNil(model.remindersNotice)
        XCTAssertTrue(model.reminders.isEmpty)
        model.draft = "Как прошёл день?"
        XCTAssertTrue(model.canSend)
        model.suspend()
    }

    func testLocalCredentialDeletionSurvivesDraftCleanupFailureWithoutConnectedUI() async throws {
        let (model, peers, drafts, _) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        drafts.failRemove = true
        XCTAssertFalse(model.forget())
        XCTAssertNil(peers.value); XCTAssertNil(model.peer)
        XCTAssertFalse(model.connected); XCTAssertTrue(model.messages.isEmpty)
        XCTAssertTrue(model.notice.contains("файл черновика"))
    }

    func testFalseRevokeReceiptDoesNotClaimServerRevocationOrDeleteCredential() async throws {
        let (model, peers, _, _) = try fixture()
        model.restore(); try await until { model.lastSync != nil }
        model.revoke(); try await until { !model.busy }
        XCTAssertNotNil(peers.value); XCTAssertNotNil(model.peer)
        XCTAssertTrue(model.notice.contains("не подтверждён"))
        model.suspend()
    }
}

private final class TestPeerStore: MobilePeerStorage {
    var value: MobilePeer?
    init(_ value: MobilePeer?) { self.value = value }
    func load() throws -> MobilePeer? { value }
    func save(_ peer: MobilePeer) throws { value = peer }
    func remove() throws { value = nil }
}
private final class TestDraftStore: MobileDraftStorage {
    var value: MobileDraftState?
    var failSave = false
    var failLoad = false
    var failRemove = false
    func load() throws -> MobileDraftState? { if failLoad { throw MobileClientError.storage }; return value }
    func save(_ value: MobileDraftState) throws { if failSave { throw MobileClientError.storage }; self.value = value }
    func remove() throws { if failRemove { throw MobileClientError.storage }; value = nil }
}
private actor SyntheticMobileAPI: MobileAPIClient {
    static let session = "synthetic-conversation"
    struct Record: Sendable { let method: String; let path: String }
    var records: [Record] = []
    var postTexts: [String] = []
    private var structuredMeeting = false
    func enableMeeting() { structuredMeeting = true }
    var postWaiting: Bool { held != nil }
    private var calendarStatus: String?
    func setCalendarStatus(_ status: String) { calendarStatus = status }
    private var failPost = false
    private var probing = false
    private var probeFailure: URLError.Code?
    func setProbeFailure(_ error: URLError.Code?) { probing = true; probeFailure = error }
    private var holdPost = false
    private var wrongProfile = false
    private var held: CheckedContinuation<Void, Never>?
    private var lastRequest = ""
    private var cardSource = "caldav"
    private var beforePost: (@MainActor @Sendable () -> Void)?
    func setFailPost(_ value: Bool) { failPost = value }
    func setHoldPost(_ value: Bool) { holdPost = value }
    func setWrongProfile(_ value: Bool) { wrongProfile = value }
    func observeBeforePost(_ value: @escaping @MainActor @Sendable () -> Void) { beforePost = value }
    func releasePost() { held?.resume(); held = nil }

    func fetch<Value: Decodable & Sendable>(_ type: Value.Type, path: String, method: String,
                                           body: Data?, token: String?) async throws -> Value {
        records.append(Record(method: method, path: path))
        if probing {
            guard path == "/v1/status", method == "GET", body == nil, token == nil else { throw MobileClientError.response }
            if let probeFailure { throw URLError(probeFailure) }
            throw MobileErrorCode.unauthorized
        }
        if method == "POST" {
            await beforePost?()
            let object = try JSONSerialization.jsonObject(with: body ?? Data()) as? [String: String]
            if let text = object?["text"] { postTexts.append(text) }
            lastRequest = object?["requestID"] ?? ""
            cardSource = ["Проверь встречу из Telegram", "Добавь"].contains(object?["text"] ?? "") ? "telegram+calendar" : "caldav"
            if holdPost { await withCheckedContinuation { held = $0 } }
            if failPost { throw URLError(.networkConnectionLost) }
        }
        let payload: String
        if path == "/v1/status" {
            let sources: [[String: Any]] = calendarStatus.map { status in
                [["id": "calendar", "connection": status, "capabilities": status == "connected" ? ["read"] : []]]
            } ?? []
            let status: [String: Any] = [
                "ready": true, "coreState": "ready", "profileID": wrongProfile ? "other-profile" : "synthetic-profile",
                "sessionID": Self.session, "sourceStatuses": sources
            ]
            payload = String(decoding: try JSONSerialization.data(withJSONObject: status), as: UTF8.self)
        } else if path == "/v1/sessions" && method == "GET" {
            payload = "{\"activeSessionID\":\"\(Self.session)\",\"sessions\":[{\"id\":\"\(Self.session)\",\"startedAt\":\"2026-10-31T00:00:00Z\",\"status\":\"open\"}],\"truncated\":false}"
        } else if path.hasPrefix("/v1/history?") {
            payload = "{\"sessionID\":\"\(Self.session)\",\"messages\":[{\"id\":\"synthetic-message\",\"role\":\"assistant\",\"text\":\"Synthetic <plain> history\",\"createdAt\":\"2026-10-31T00:00:00Z\",\"status\":\"completed\"}],\"truncated\":false}"
        } else if path == "/v1/reminders" {
            throw MobileErrorCode.forbidden
        } else if path == "/v1/revoke" {
            payload = "{\"revoked\":false}"
        } else if structuredMeeting, path == "/v1/chat" || path.hasPrefix("/v1/requests/") {
            var card: [String: Any] = ["type": "calendar", "source": "telegram+calendar", "title": "Встреча", "body": "Квитанция"]
            if postTexts.last == "Проверь встречу из Telegram" {
                card["status"] = "empty"
                card["expiresAt"] = "2099-01-01T00:00:00Z"
                card["meeting"] = ["title": "Обед с коллегами", "peer": "Мария", "start": "2098-01-01T09:00:00Z",
                    "end": "2098-01-01T10:00:00Z", "timezone": "Europe/Moscow", "availability": "free", "canAdd": true]
            } else {
                card["status"] = "completed"; card["calendarWriteConfirmed"] = true
            }
            let data: [String: Any] = ["requestID": lastRequest, "state": "completed", "kind": "assistant",
                                       "sessionID": Self.session, "text": "", "card": card]
            payload = String(decoding: try JSONSerialization.data(withJSONObject: data), as: UTF8.self)
        } else if path == "/v1/chat", calendarStatus == "connected" {
            payload = #"{"requestID":"\#(lastRequest)","state":"completed","kind":"assistant","sessionID":"\#(Self.session)","text":"","interactionID":null,"card":{"type":"calendar","title":"Calendar","body":"Public calendar event","source":"\#(cardSource)","status":"partial","observedAt":"2026-11-27T12:00:00+00:00","expiresAt":"2099-01-01T00:00:00Z"}}"#
        } else {
            payload = "{\"requestID\":\"\(lastRequest)\",\"state\":\"completed\",\"kind\":\"conversation\",\"sessionID\":\"\(Self.session)\",\"text\":\"Synthetic reply\",\"interactionID\":\"synthetic-interaction\",\"card\":null}"
        }
        return try MobileJSON.decode(type, from: Data(payload.utf8))
    }
}

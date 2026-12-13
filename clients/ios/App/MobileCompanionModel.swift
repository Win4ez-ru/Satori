import Combine
import Foundation
import MobileDomain

protocol MobilePeerStorage { func load() throws -> MobilePeer?; func save(_ peer: MobilePeer) throws; func remove() throws }
protocol MobileDraftStorage { func load() throws -> MobileDraftState?; func save(_ value: MobileDraftState) throws; func remove() throws }
extension MobileCredentialStore: MobilePeerStorage {}
extension MobileDraftStore: MobileDraftStorage {}

@MainActor final class MobileCompanionModel: ObservableObject {
    @Published private(set) var peer: MobilePeer?
    @Published private(set) var connection = "Подключись к своей Сатори"
    @Published private(set) var notice = ""
    @Published private(set) var connected = false
    @Published private(set) var ready = false
    @Published private(set) var busy = false
    @Published private(set) var sessions: [MobileConversation] = []
    @Published private(set) var sessionsTruncated = false
    @Published private(set) var sessionID: String?
    @Published private(set) var messages: [MobileMessage] = []
    @Published private(set) var historyTruncated = false
    @Published private(set) var sourceStatuses: [MobileSourceStatus] = []
    @Published private(set) var reminders: [MobileReminder] = []
    @Published private(set) var remindersTruncated = false
    @Published private(set) var remindersNotice: String?
    @Published private(set) var card: MobileActionCard? {
        didSet { showingAutomaticMeeting = false }
    }
    private var showingAutomaticMeeting = false
    private var lastConfirmedWrite: PendingMobileRequest?
    @Published private(set) var pending: PendingMobileRequest?
    @Published private(set) var lastSync: Date?
    @Published var draft = "" { didSet { scheduleDraftSave() } }
    let dictation = PhoneDictation()
    let notifications = PhoneReminderNotifications()
    private let peerStore: any MobilePeerStorage
    private let draftStore: any MobileDraftStorage
    private var makeAPI: @Sendable (PairedEndpoint) -> any MobileAPIClient
    private var generation = 0
    private var foreground = true
    private var restored = false
    private var restoring = false
    private var storageReady = true
    private var restorationFailed = false
    private var readTask: Task<Void, Never>?
    private var operationTask: Task<Void, Never>?
    private var saveTask: Task<Void, Never>?
    private var lastMeetingCheck: (binding: String, session: String, at: Date)?

    init(peerStore: any MobilePeerStorage = MobileCredentialStore(), draftStore: any MobileDraftStorage = MobileDraftStore(),
         makeAPI: @escaping @Sendable (PairedEndpoint) -> any MobileAPIClient = { MobileAPI(endpoint: $0) }) {
        self.peerStore = peerStore; self.draftStore = draftStore; self.makeAPI = makeAPI
    }

    static func application() -> MobileCompanionModel {
        #if DEBUG && targetEnvironment(simulator)
        if ProcessInfo.processInfo.arguments.contains("--meeting-demo") {
            let peers = EphemeralMobilePeerStore()
            let demo = MobileCompanionModel(peerStore: peers, draftStore: EphemeralMobileDraftStore())
            let env = ProcessInfo.processInfo.environment
            if let payload = env["SATORI_FIXTURE_PEER"], let data = payload.data(using: .utf8),
               let peer = try? MobileJSON.decode(MobilePeer.self, from: data),
               peer.endpoint.host == "127.0.0.1", (try? peer.validate()) != nil {
                peers.save(peer)
                demo.sessionID = env["SATORI_FIXTURE_SESSION"]
            }
            return demo
        }
        if MeetingReplay.enabled {
            let peers = EphemeralMobilePeerStore()
            let json = #"{"deviceID":"96000000-0000-0000-0000-000000000001","token":"synthetic-simulator-only-no-network-credentials","expiresAt":"2099-01-01T00:00:00Z","profileID":"synthetic-demo","capabilities":["chat","history","reminders","source.calendar","source.telegram"]}"#
            if let receipt = try? MobileJSON.decode(PairingReceipt.self, from: Data(json.utf8)),
               let endpoint = try? PairedEndpoint(url: "https://127.0.0.1:9443", fingerprint: String(repeating: "a", count: 64)),
               let peer = try? MobilePeer(endpoint: endpoint, pairing: receipt) {
                peers.save(peer)
            }
            let scenario = DemoMeetingState(rawValue: UserDefaults.standard.string(forKey: "demoMeetingState") ?? "")
                ?? (UserDefaults.standard.bool(forKey: "syntheticMeetingConflict") ? .conflict : .free)
            let api = MeetingReplay(scenario: scenario)
            let model = MobileCompanionModel(peerStore: peers, draftStore: EphemeralMobileDraftStore(), makeAPI: { _ in api })
            model.demoTransport = api
            model.demoScenario = scenario
            return model
        }
        #endif
        #if DEBUG
        if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil
            || ProcessInfo.processInfo.arguments.contains("--mobile-synthetic") {
            return MobileCompanionModel(peerStore: EphemeralMobilePeerStore(), draftStore: EphemeralMobileDraftStore())
        }
        #endif
        return MobileCompanionModel()
    }

    #if DEBUG && targetEnvironment(simulator)
    @Published private(set) var demoScenario: DemoMeetingState = .free

    private var demoTransport: MeetingReplay?
    func changeReplay(scenario: DemoMeetingState) {
        guard let api = demoTransport, peer?.profileID == MeetingReplay.profile, !busy, pending == nil else { return }
        busy = true
        Task {
            await api.changeScenario(scenario)
            busy = false
            guard peer?.profileID == MeetingReplay.profile else { return }
            demoScenario = scenario
            lastConfirmedWrite = nil
            selectSession(MeetingReplay.session)
        }
    }
    #endif

    var canSend: Bool { connected && ready && !busy && pending == nil && sessionIsOpen && storageReady
        && peer?.capabilities.contains("chat") == true
        && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && draft.unicodeScalars.count <= 8_000 }
    var sessionIsOpen: Bool { sessions.contains { $0.id == sessionID && $0.status == .open } }
    var headerStatus: String {
        #if DEBUG && targetEnvironment(simulator)
        if MeetingReplay.enabled { return "Тестовый разговор" }
        #endif
        return connected && ready ? "На связи" : connection
    }
    var canStartSession: Bool { connected && ready && !busy && pending == nil && storageReady && peer?.capabilities.contains("chat") == true }

    func restore() {
        guard !restored else { return }; restored = true; restoring = true
        defer { restoring = false }
        do {
            peer = try peerStore.load()
            if let cached = try draftStore.load(), cached.peerBinding == peer?.binding {
                draft = cached.draft; pending = cached.pending
                lastConfirmedWrite = cached.lastConfirmedWrite
                sessionID = cached.pending?.sessionID ?? cached.lastConfirmedWrite?.sessionID
            }
            if peer != nil { connection = "Подключение сохранено. Проверяю связь…"; refresh() }
        } catch {
            storageReady = false; restorationFailed = true
            notice = "Защищённое хранилище недоступно. Отправка заблокирована; прежний запрос нельзя считать невыполненным."
        }
    }

    func activate() { foreground = true; if restored { refresh() } else { restore() } }
    func suspend() {
        persistDraft()
        foreground = false; generation += 1
        readTask?.cancel(); operationTask?.cancel(); saveTask?.cancel()
        lastMeetingCheck = nil
        dictation.cancel(); card = nil; busy = false; connected = false
        if pending != nil { notice = "Запрос мог уже выполниться. После возвращения сверь результат." }
        if peer != nil { connection = "Проверю связь после возвращения" }
    }

    func checkHTTPS(_ endpoint: PairedEndpoint, alternate: Bool = false) {
        guard endpoint.requiresClientIdentity, !busy,
              peer == nil || peer?.endpoint == endpoint else { return }
        let epoch = generation
        busy = true
        notice = ""
        connection = "Проверяю HTTPS…"
        operationTask = Task {
            defer { if generation == epoch { busy = false } }
            do {
                // With only the client certificate, the gateway must still require a device token.
                let api: any MobileAPIClient = alternate ? MobileAPI(endpoint: endpoint, forcedRoute: .alternate) : makeAPI(endpoint)
                _ = try await api.call(MobileStatus.self, path: "/v1/status")
                guard current(epoch) else { return }
                connection = "Проверь настройки доступа на сервере"
                notice = "Сервер вернул статус без привязки устройства."
            } catch MobileErrorCode.unauthorized {
                guard current(epoch) else { return }
                if alternate { MobileHTTPSRoute.alternate.remember(endpoint) }
                connection = alternate ? "Запасной вход работает" : "HTTPS работает"
                notice = peer == nil ? "Сатори приняла сертификат iPhone. Можно вводить код привязки." : "Сатори приняла сертификат iPhone."
            } catch {
                guard current(epoch) else { return }
                connection = "Не удалось проверить HTTPS"
                notice = message(for: error)
            }
        }
    }

    func pair(url: String, fingerprint: String, code: String) {
        guard !busy, pending == nil else { return }
        do {
            let endpoint = try PairedEndpoint(url: url, fingerprint: fingerprint)
            guard !code.isEmpty, code.utf8.count <= 256,
                  code.unicodeScalars.allSatisfy({ (33...126).contains($0.value) }) else { throw MobileClientError.response }
            generation += 1; readTask?.cancel(); operationTask?.cancel(); dictation.cancel()
            let epoch = generation; busy = true; connection = "Подключаюсь к Сатори…"; notice = ""
            operationTask = Task {
                defer { if generation == epoch { busy = false } }
                do {
                    let receipt = try await makeAPI(endpoint).call(PairingReceipt.self, path: "/v1/pair", method: "POST",
                        body: MobileAPI.body(["code": code, "deviceName": "iPhone"]))
                    guard current(epoch) else { return }
                    let value = try MobilePeer(endpoint: endpoint, pairing: receipt)
                    guard value.expiresAt > Date() else { throw MobileClientError.expired }
                    try peerStore.save(value)
                    restoring = true; draft = ""; restoring = false
                    notifications.removeOwned()
                    lastConfirmedWrite = nil
                    peer = value; storageReady = true; restorationFailed = false; pending = nil; messages = []; sessionID = nil; card = nil
                    sessions = []; reminders = []; sourceStatuses = []; lastSync = nil
                    historyTruncated = false; sessionsTruncated = false; remindersTruncated = false
                    persistDraft(); connection = "Подключение сохранено"; refresh()
                } catch { if current(epoch) { connected = false; connection = "Не удалось подключиться"; notice = message(for: error) } }
            }
        } catch { notice = "Проверь HTTPS-адрес, SHA256 и код привязки." }
    }

    func refresh() {
        guard foreground, let peer else { return }
        guard peer.expiresAt > Date() else {
            connected = false; ready = false; connection = "Срок подключения истёк"
            clearPrivateViews()
            return
        }
        readTask?.cancel(); let epoch = generation
        readTask = Task {
            do {
                let api = makeAPI(peer.endpoint)
                let status = try await api.call(MobileStatus.self, path: "/v1/status", token: peer.token)
                try status.validate(profile: peer.profileID)
                guard current(epoch, peer: peer) else { return }
                connected = true; ready = status.ready; sourceStatuses = status.sourceStatuses
                if card?.type == .calendar, let calendar = sourceStatuses.first(where: { $0.id == "calendar" }),
                   calendar.connection == .disconnected || calendar.connection == .expired {
                    card = nil
                }
                connection = status.ready ? "Сатори на связи" : "Сатори на связи · ядро \(status.coreState == .starting ? "запускается" : "недоступно")"
                if peer.capabilities.contains("history") {
                    let list = try await api.call(MobileSessions.self, path: "/v1/sessions", token: peer.token)
                    try list.validate(); guard current(epoch, peer: peer) else { return }
                    sessions = list.sessions; sessionsTruncated = list.truncated
                    if let selected = sessionID, pending == nil, !list.truncated,
                       !list.sessions.contains(where: { $0.id == selected }) {
                        sessionID = nil; messages = []; card = nil; lastConfirmedWrite = nil
                        persistDraft()
                    }
                    if sessionID == nil { sessionID = pending?.sessionID ?? status.sessionID ?? list.activeSessionID ?? list.sessions.last(where: { $0.status == .open })?.id }
                    if let selected = sessionID {
                        let history = try await api.call(MobileHistory.self, path: "/v1/history?session_id=" + MobileAPI.query(selected), token: peer.token)
                        try history.validate(session: selected)
                        guard current(epoch, peer: peer), sessionID == selected else { return }
                        messages = history.messages; historyTruncated = history.truncated
                    }
                }
                if peer.capabilities.contains("reminders") {
                    do {
                        let list = try await api.call(MobileReminders.self, path: "/v1/reminders", token: peer.token)
                        try list.validate(); guard current(epoch, peer: peer) else { return }
                        reminders = list.items; remindersTruncated = list.truncated; remindersNotice = nil
                        await notifications.synchronize(list.items, binding: peer.binding)
                    } catch let error as MobileErrorCode where [.forbidden, .source_grant_required, .not_supported].contains(error) {
                        guard current(epoch, peer: peer) else { return }
                        reminders = []; remindersTruncated = false
                        remindersNotice = "Сервер не предоставил этому iPhone список напоминаний."
                        notifications.removeOwned()
                    }

                }
                guard current(epoch, peer: peer) else { return }; lastSync = Date()
                if pending == nil { notice = "" }
                else if notice.isEmpty { notice = "Есть отправленный запрос. Сверь результат с сервером." }
                if let request = lastConfirmedWrite, request.sessionID == sessionID, card == nil,
                   pending == nil, !busy {
                    do {
                        let receipt = try await api.call(MobileOperation.self,
                            path: "/v1/requests/" + request.id.uuidString, token: peer.token)
                        try receipt.validate(request: request)
                        guard current(epoch, peer: peer), lastConfirmedWrite == request, !busy else { return }
                        if receipt.state == .completed, receipt.card?.calendarWriteConfirmed == true,
                           peer.capabilities.contains("source.calendar"), peer.capabilities.contains("source.telegram"),
                           sourceStatuses.contains(where: { $0.id == "calendar" && $0.connection == .connected }) {
                            card = receipt.card
                            return
                        }
                    } catch {
                        guard current(epoch, peer: peer), !busy else { return }
                        if let code = error as? MobileErrorCode,
                           [.request_unknown, .unauthorized, .device_revoked, .device_expired, .profile_changed, .forbidden].contains(code) {
                            lastConfirmedWrite = nil
                            persistDraft()
                        } else {
                            notice = "Не удалось сверить последнюю запись. Обнови соединение."
                            return
                        }
                    }
                    lastConfirmedWrite = nil
                    persistDraft()
                }
                await checkSelectedMeeting(peer: peer, epoch: epoch)
            } catch {
                guard current(epoch, peer: peer) else { return }
                connected = false; ready = false; connection = "Нет связи с Сатори"; notice = message(for: error)
                if let code = error as? MobileErrorCode, [.device_revoked, .device_expired, .profile_changed, .unauthorized].contains(code) {
                    clearPrivateViews()
                }
                if error is MobileValidationError {
                    clearPrivateViews()
                }
            }
        }
    }

    private func clearPrivateViews() {
        messages = []; sessions = []; reminders = []; card = nil; sourceStatuses = []
        remindersNotice = nil; remindersTruncated = false; sessionsTruncated = false
        historyTruncated = false; lastSync = nil
        notifications.removeOwned()
    }

    func selectSession(_ id: String) {
        guard pending == nil, !busy else { return }
        generation += 1; readTask?.cancel(); dictation.cancel(); card = nil; messages = []
        lastConfirmedWrite = nil
        sessionID = id; lastMeetingCheck = nil; persistDraft(); refresh()
    }

    private func checkSelectedMeeting(peer: MobilePeer, epoch: Int) async {
        guard let session = sessionID, storageReady, ready, sessionIsOpen, !busy, pending == nil, draft.isEmpty,
              card == nil || showingAutomaticMeeting,
              peer.capabilities.contains("source.telegram"), peer.capabilities.contains("source.calendar"),
              sourceStatuses.contains(where: { $0.id == "calendar" && $0.connection == .connected }) else { return }
        if let prior = lastMeetingCheck, prior.binding == peer.binding, prior.session == session,
           Date().timeIntervalSince(prior.at) < 30 { return }
        lastMeetingCheck = (peer.binding, session, Date())
        func stillSelected() -> Bool {
            current(epoch, peer: peer) && sessionID == session && pending == nil && !busy && draft.isEmpty
                && (card == nil || showingAutomaticMeeting)
        }
        let request = PendingMobileRequest(kind: .chat, sessionID: session)
        let api = makeAPI(peer.endpoint)
        do {
            let body = try MobileAPI.body(["requestID": request.id.uuidString, "sessionID": session,
                                           "text": "Проверь встречу из Telegram"])
            var result = try await api.call(MobileOperation.self, path: "/v1/chat", method: "POST",
                                            body: body, token: peer.token)
            for _ in 0..<20 {
                try result.validate(request: request)
                guard stillSelected() else { return }
                if result.state == .completed {
                    let incoming = result.card
                    card = incoming?.type == .calendar && incoming?.source == "telegram+calendar"
                        && (incoming?.expiresAt ?? .distantPast) > Date() ? incoming : nil
                    showingAutomaticMeeting = card != nil
                    return
                }
                guard result.state == .pending else { break }
                try await Task.sleep(for: .seconds(1))
                guard stillSelected() else { return }
                result = try await api.call(MobileOperation.self, path: "/v1/requests/" + request.id.uuidString, token: peer.token)
            }
        } catch { }
        if stillSelected(), showingAutomaticMeeting { card = nil }
    }
    var canAddMeeting: Bool {
        guard canStartSession, sessionIsOpen, draft.isEmpty, card?.meeting?.canAdd == true,
              let expires = card?.expiresAt, let start = card?.meeting?.start else { return false }
        #if DEBUG && targetEnvironment(simulator)
        // A recording keeps the agreed civil date even after that Friday has passed.
        if MeetingReplay.enabled { return expires > Date() }
        #endif
        return min(expires, start) > Date()
    }

    func addMeeting() {
        guard canAddMeeting else { return }
        draft = "добавь"
        send()
    }

    func send() {
        guard canSend, let id = sessionID else { return }
        begin(PendingMobileRequest(kind: .chat, sessionID: id), text: draft)
    }
    func newSession() { guard canStartSession else { return }; begin(PendingMobileRequest(kind: .newSession, sessionID: nil), text: nil) }

    private func begin(_ request: PendingMobileRequest, text: String?) {
        guard let peer else { return }
        lastConfirmedWrite = nil
        pending = request; card = nil
        guard persistDraft() else { pending = nil; return }
        let epoch = generation; busy = true; notice = "Отправляю запрос…"
        operationTask = Task {
            defer { if generation == epoch { busy = false } }
            do {
                var body = ["requestID": request.id.uuidString]
                if let text, let session = request.sessionID { body["text"] = text; body["sessionID"] = session }
                let result = try await makeAPI(peer.endpoint).call(MobileOperation.self,
                    path: request.kind == .chat ? "/v1/chat" : "/v1/sessions", method: "POST", body: MobileAPI.body(body), token: peer.token)
                try await settle(result, request: request, peer: peer, epoch: epoch)
            } catch { if current(epoch, peer: peer) { notice = "Результат пока неизвестен. Запрос автоматически не повторяется. " + message(for: error) } }
        }
    }

    func reconcile() {
        guard !busy, connected, let request = pending, let peer else { return }
        let epoch = generation; busy = true; notice = "Сверяю результат по номеру запроса…"
        operationTask = Task {
            defer { if generation == epoch { busy = false } }
            do {
                let result = try await makeAPI(peer.endpoint).call(MobileOperation.self,
                    path: "/v1/requests/" + request.id.uuidString, token: peer.token)
                try await settle(result, request: request, peer: peer, epoch: epoch)
            } catch { if current(epoch, peer: peer) { notice = "Статус остаётся неизвестным. " + message(for: error) } }
        }
    }

    private func settle(_ first: MobileOperation, request: PendingMobileRequest, peer: MobilePeer, epoch: Int) async throws {
        var result = first; let deadline = Date().addingTimeInterval(120)
        while true {
            try result.validate(request: request)
            guard current(epoch, peer: peer), pending == request else { return }
            if result.state == .completed && (result.card?.status != .unknown ||
                (result.card?.type == .calendar && result.card?.source == "telegram+calendar")) {
                if result.card?.type == .calendar && !peer.capabilities.contains("source.calendar") {
                    throw MobileValidationError.correlation
                }
                if result.card?.source == "telegram+calendar" && !peer.capabilities.contains("source.telegram") {
                    throw MobileValidationError.correlation
                }
                pending = nil
                if request.kind == .chat { draft = "" }
                if request.kind == .newSession { sessionID = result.sessionID; messages = [] }
                lastConfirmedWrite = result.card?.calendarWriteConfirmed == true ? request : nil
                card = result.card; persistDraft(); notice = ""; refresh(); return
            }
            if result.state == .failed { pending = nil; persistDraft(); notice = "Сатори сообщила об ошибке. Текст сохранён."; return }
            guard result.state == .pending, Date() < deadline else {
                notice = "Результат пока неизвестен. Нажми «Сверить результат» — повторной отправки не будет."; return
            }
            notice = "Сатори выполняет запрос…"
            try await Task.sleep(for: .seconds(2))
            guard current(epoch, peer: peer) else { return }
            result = try await makeAPI(peer.endpoint).call(MobileOperation.self,
                path: "/v1/requests/" + request.id.uuidString, token: peer.token)
        }
    }

    func revoke() {
        guard !busy, let peer else { return }; let epoch = generation; busy = true
        operationTask = Task {
            defer { if generation == epoch { busy = false } }
            do {
                let receipt = try await makeAPI(peer.endpoint).call(MobileRevokeReceipt.self,
                    path: "/v1/revoke", method: "POST", body: Data("{}".utf8), token: peer.token)
                guard current(epoch, peer: peer) else { return }
                guard receipt.revoked else { throw MobileClientError.response }
                let cleaned = forget()
                connected = false; ready = false
                notice = "Подтверждён отзыв доступа этого iPhone." + (cleaned ? "" : " Локальная очистка завершена не полностью; удали подключение повторно.")
            } catch { if current(epoch, peer: peer) { notice = "Отзыв доступа не подтверждён. " + message(for: error) } }
        }
    }

    @discardableResult func forget() -> Bool {
        do { try peerStore.remove() }
        catch { notice = "Не удалось удалить локальное подключение из защищённого хранилища."; return false }
        var draftRemoved = true
        do { try draftStore.remove() } catch { draftRemoved = false }
        generation += 1; readTask?.cancel(); operationTask?.cancel(); saveTask?.cancel(); dictation.cancel()
        notifications.removeOwned(); restoring = true; draft = ""; restoring = false
        lastConfirmedWrite = nil
        peer = nil; pending = nil; messages = []; sessions = []; sessionID = nil; card = nil; reminders = []; remindersNotice = nil
        historyTruncated = false; sessionsTruncated = false; remindersTruncated = false; lastSync = nil
        connected = false; ready = false; busy = false; sourceStatuses = []; connection = "Подключись к своей Сатори"
        notice = "Подключение удалено только с iPhone. Разрешение у Сатори могло сохраниться."
        storageReady = draftRemoved; restorationFailed = !draftRemoved
        if !draftRemoved { notice += " Не удалось удалить файл черновика; он не будет отправлен автоматически." }
        return draftRemoved
    }

    func beginDictation() {
        guard foreground, !busy, pending == nil else { return }
        let epoch = generation, original = draft, selected = sessionID
        dictation.start { [weak self] text in
            guard let self, self.current(epoch), self.sessionID == selected, self.draft == original,
                  self.pending == nil else { return }
            let joined = original.isEmpty ? text : original + " " + text
            if joined.unicodeScalars.count <= 8_000 { self.draft = joined }
        }
    }

    @discardableResult private func persistDraft() -> Bool {
        guard !restoring, let peer else { return true }
        guard !restorationFailed else { storageReady = false; return false }
        do { try draftStore.save(MobileDraftState(peerBinding: peer.binding, draft: draft, pending: pending, lastConfirmedWrite: lastConfirmedWrite)); storageReady = true; return true }
        catch { storageReady = false; notice = "Не удалось сохранить защищённый черновик. Отправка приостановлена."; return false }
    }
    private func scheduleDraftSave() {
        guard !restoring else { return }; saveTask?.cancel()
        saveTask = Task { try? await Task.sleep(for: .milliseconds(250)); if !Task.isCancelled { persistDraft() } }
    }
    private func current(_ epoch: Int, peer: MobilePeer? = nil) -> Bool {
        !Task.isCancelled && foreground && generation == epoch && (peer == nil || self.peer?.binding == peer?.binding)
    }
    private func message(for error: Error) -> String {
        if let code = error as? MobileErrorCode {
            switch code {
            case .pairing_closed, .pairing_expired: return "Открой новое окно сопряжения там, где запущена Сатори."
            case .pairing_rate_limited: return "Слишком много попыток. Создай новый код сопряжения."
            case .device_revoked, .unauthorized, .forbidden: return "Доступ не разрешён или отозван. Проверь настройки сопряжения Сатори."
            case .device_expired: return "Срок доступа истёк. Подключи iPhone заново."
            case .profile_changed: return "Профиль Сатори изменился. Требуется новое подключение."
            case .source_grant_required: return "Для этого источника нужно отдельное разрешение для iPhone."
            case .core_unavailable, .busy: return "Проверь, что Сатори запущена, и дождись готовности."
            case .session_closed, .session_missing: return "Выбери действующий разговор."
            case .request_pending, .request_unknown: return "Сверь результат позже; повторной отправки нет."
            case .request_id_conflict: return "Номер запроса уже связан с другим содержимым. Отправка остановлена."
            default: return "Сатори не смогла выполнить запрос. Проверь соединение."
            }
        }
        if error is MobileValidationError { return "Ответ или параметры подключения не прошли проверку." }
        if let value = error as? MobileClientError, value == .certificate {
            return "Защищённое соединение не прошло проверку. Сверь адрес и отпечаток в настройках сопряжения."
        }
        if let value = error as? URLError {
            let detail: String
            switch value.code {
            case .timedOut: detail = "Истекло время ожидания ответа."
            case .cannotConnectToHost: detail = "iPhone не смог открыть соединение с сервером."
            case .networkConnectionLost: detail = "Соединение оборвалось до получения ответа."
            case .notConnectedToInternet, .dataNotAllowed: detail = "Приложению сейчас недоступен интернет."
            case .clientCertificateRejected, .clientCertificateRequired:
                detail = "Сервер запросил сертификат iPhone и не принял подключение."
            case .serverCertificateUntrusted, .serverCertificateHasBadDate, .serverCertificateHasUnknownRoot, .serverCertificateNotYetValid:
                detail = "iPhone не смог подтвердить сертификат сервера."
            case .secureConnectionFailed: detail = "Не удалось установить защищённое соединение с сервером."
            default: detail = "Запрос к Сатори не завершился."
            }
            return "\(detail) Код iOS \(value.errorCode)."
        }
        if let value = error as? MobileClientError {
            switch value {
            case .clientIdentity: return "Для этого сервера импортируй на iPhone его профиль HTTPS с Mac."
            case .storage: return "Не удалось прочитать или сохранить доступ в связке ключей iPhone."
            case .expired: return "Истёк срок доступа, полученного от Сатори."
            case .response: return "Сервер прислал неожиданный ответ."
            default: break
            }
        }
        if error is DecodingError { return "Ответ сервера отличается от формата этой версии Сатори." }
        return "Не удалось связаться с Сатори. Проверь сеть и адрес сервера."
    }
}

private final class EphemeralMobilePeerStore: MobilePeerStorage {
    private var value: MobilePeer?
    func load() throws -> MobilePeer? { value }
    func save(_ peer: MobilePeer) { value = peer }
    func remove() throws { value = nil }
}
private final class EphemeralMobileDraftStore: MobileDraftStorage {
    private var value: MobileDraftState?
    func load() throws -> MobileDraftState? { value }
    func save(_ draft: MobileDraftState) throws { value = draft }
    func remove() throws { value = nil }
}

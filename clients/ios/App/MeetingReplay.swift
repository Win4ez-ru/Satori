// Simulator-only sample transport. On a paired device all operations use MobileAPI.
#if DEBUG && targetEnvironment(simulator)
import Foundation
import MobileDomain

enum DemoMeetingState: String, CaseIterable {
    case free, conflict, duration, unavailable
    var title: String {
        switch self {
        case .free: "Свободно"
        case .conflict: "Пересечение"
        case .duration: "Неизвестная длительность"
        case .unavailable: "Календарь недоступен"
        }
    }
}

actor MeetingReplay: MobileAPIClient {
    static var enabled: Bool {
        let args = ProcessInfo.processInfo.arguments
        return (Bundle.main.bundleIdentifier == "local.satori.meetingpreview" || args.contains("--meeting-replay"))
            && !args.contains("--meeting-demo") && !args.contains("--paired-server")
    }
    static let session = "demo-friday"
    static let profile = "synthetic-demo"
    private static let archive = "demo-archive"
    private var replies: [String: [String: Any]] = [:]
    private var saved = false
    private var scenario: DemoMeetingState
    private var active = session
    private var conversations: [String: [[String: String]]] = [:]
    private var orderedSessions = [archive, session]
    private static func line(_ role: String, _ text: String) -> [String: String] {
        ["id": UUID().uuidString, "role": role, "text": text, "status": "completed",
         "createdAt": ISO8601DateFormatter().string(from: Date())]
    }

    init(scenario: DemoMeetingState) {
        self.scenario = scenario
        conversations[Self.session] = [Self.line("user", "Что у нас с Андреем в пятницу?"),
            Self.line("assistant", "Вы договорились о покере. Вот что известно о встрече.")]
        conversations[Self.archive] = [Self.line("user", "Я закончил эскиз корпуса."),
            Self.line("assistant", "Какой вариант экрана ты в итоге выбрал?")]
    }

    func changeScenario(_ state: DemoMeetingState) {
        scenario = state
        saved = false
    }

    func fetch<Value: Decodable & Sendable>(_ type: Value.Type, path: String, method: String,
                                            body: Data?, token: String?) throws -> Value {
        let now = Date()
        let date = ISO8601DateFormatter()
        let payload: [String: Any]
        switch path {
        case "/v1/status":
            payload = ["ready": true, "coreState": "ready", "profileID": Self.profile, "sessionID": active,
                       "sourceStatuses": ["telegram", "calendar", "gmail"].map {
                ["id": $0, "capabilities": $0 == "gmail" ? [] : ["read"], "connection": $0 == "gmail" ? "disconnected" : "connected"]
            }]
        case "/v1/sessions" where method == "GET":
            payload = ["sessions": orderedSessions.enumerated().map { index, id in
                ["id": id, "startedAt": date.string(from: now.addingTimeInterval(Double(index - orderedSessions.count + 1) * 86400)),
                 "status": id == Self.archive ? "closed" : "open"]
            }, "activeSessionID": active, "truncated": false]
        case let p where p.hasPrefix("/v1/history?session_id="):
            guard let id = URLComponents(string: p)?.queryItems?.first(where: { $0.name == "session_id" })?.value,
                  let lines = conversations[id] else { throw MobileErrorCode.session_missing }
            payload = ["sessionID": id, "truncated": false, "messages": lines]
        case "/v1/reminders":
            let stamps = [("Проверить макет корпуса", 15, "scheduled"), ("Отправить Мише размеры экрана", 18, "scheduled")]
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = TimeZone(identifier: "Europe/Moscow")!
            payload = ["items": stamps.enumerated().map { i, item in
                ["id": "00000000-0000-0000-0000-00000000000" + String(i+1), "title": item.0,
                 "dueAt": date.string(from: calendar.date(bySettingHour: item.1, minute: 0, second: 0, of: now) ?? now),
                 "state": item.2, "timezone": "Europe/Moscow", "notificationState": "not_requested"]
            }, "truncated": false]
        case let p where p.hasPrefix("/v1/requests/"):
            guard let reply = replies[String(p.dropFirst("/v1/requests/".count))] else { throw MobileErrorCode.request_unknown }
            payload = reply
        case "/v1/chat", "/v1/sessions":
            guard method == "POST", let body, let args = try JSONSerialization.jsonObject(with: body) as? [String: String],
                  let id = args["requestID"] else { throw MobileClientError.response }
            if let existing = replies[id] { payload = existing }
            else if path == "/v1/sessions" {
                active = UUID().uuidString; conversations[active] = []; orderedSessions.append(active)
                payload = ["requestID": id, "state": "completed", "sessionID": active]
            } else {
                guard let text = args["text"], let session = args["sessionID"], conversations[session] != nil,
                      session != Self.archive else { throw MobileErrorCode.session_closed }
                payload = try respond(to: text, id: id, session: session, now: now)
            }
            replies[id] = payload
        case "/v1/revoke": payload = ["revoked": true]
        default: throw MobileErrorCode.not_supported
        }
        return try MobileJSON.decode(type, from: JSONSerialization.data(withJSONObject: payload))
    }

    private func respond(to text: String, id: String, session: String, now: Date) throws -> [String: Any] {
        let words = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var result: [String: Any] = ["requestID": id, "sessionID": session, "state": "completed", "kind": "assistant", "text": ""]
        let automatic = words == "проверь встречу из telegram"
        if session == Self.session && (automatic || words == "добавь" || (scenario == .duration && ["два часа", "2 часа", "до 21:00"].contains(words))) {
            if scenario == .duration && !automatic && words != "добавь" { scenario = .free }
            guard let url = Bundle.main.url(forResource: scenario == .conflict ? "conflict" : "free", withExtension: "json"),
                  let fixture = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any] else { throw MobileClientError.response }
            if words == "добавь" && scenario == .free { saved = true }
            let key = saved || (words == "добавь" && scenario == .conflict) ? "receipt" : "card"
            guard var card = fixture[key] as? [String: Any] else { throw MobileClientError.response }
            if var meeting = card["meeting"] as? [String: Any] {
                if scenario == .duration || scenario == .unavailable {
                    let duration = scenario == .duration
                    meeting["availability"] = duration ? "duration_needed" : "unavailable"
                    meeting["canAdd"] = false
                    if duration { meeting.removeValue(forKey: "end") }
                    card["meeting"] = meeting
                    card["body"] = duration ? "Сколько продлится встреча?" : "Занятость проверить не удалось."
                    card["status"] = "partial"
                }
                card["observedAt"] = ISO8601DateFormatter().string(from: now)
                card["expiresAt"] = ISO8601DateFormatter().string(from: now.addingTimeInterval(3600))
            }
            result["card"] = card
        } else if automatic {
            result["card"] = ["type": "calendar", "title": "Встречи", "body": "В этом разговоре нет выбранной встречи.",
                              "source": "telegram+calendar", "status": "empty"]
        } else {
            result["kind"] = "conversation"; result["interactionID"] = UUID().uuidString
            let response = "Это демонстрационный разговор. Свободные вопросы и команды обрабатывает твоя Сатори в режиме подключения к серверу."
            result["text"] = response
            conversations[session, default: []] += [Self.line("user", text), Self.line("assistant", response)]
        }
        return result
    }
}
#endif

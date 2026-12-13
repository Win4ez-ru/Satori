import Combine
import CryptoKit
import Foundation
import MobileDomain
import UserNotifications

/// Local OS delivery is separate from both reminder persistence and Mac notifications.
@MainActor final class PhoneReminderNotifications: ObservableObject {
    @Published private(set) var enabled = UserDefaults.standard.bool(forKey: "phoneReminderNotificationsEnabled")
    @Published private(set) var status = "Уведомления iPhone ещё не настроены"
    private var generation = 0
    private var mutationTail: Task<Void, Never>?
    private let prefix = "satori.mobile.reminder."

    func enable() async {
        do {
            let allowed = try await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound])
            enabled = allowed; UserDefaults.standard.set(allowed, forKey: "phoneReminderNotificationsEnabled")
            status = allowed ? "Разрешение получено. Обнови напоминания для планирования на iPhone." : "Уведомления не разрешены в iOS."
        } catch { status = "Не удалось запросить разрешение уведомлений." }
    }

    func disable() {
        enabled = false; UserDefaults.standard.set(false, forKey: "phoneReminderNotificationsEnabled")
        removeOwned(); status = "Уведомления на iPhone выключены. Сами напоминания остаются в Сатори."
    }

    func removeOwned() {
        generation += 1; let epoch = generation
        let previous = mutationTail
        mutationTail = Task {
            await previous?.value
            let center = UNUserNotificationCenter.current()
            let requests = await center.pendingNotificationRequests()
            guard generation == epoch else { return }
            center.removePendingNotificationRequests(withIdentifiers: requests.filter { $0.identifier.hasPrefix(prefix) }.map(\.identifier))
        }
    }

    func synchronize(_ reminders: [MobileReminder], binding: String) async {
        guard enabled else { return }
        generation += 1; let epoch = generation
        let previous = mutationTail
        let next = Task {
            await previous?.value
            guard generation == epoch, enabled else { return }
            await synchronizeNow(reminders, binding: binding, epoch: epoch)
        }
        mutationTail = next
        await next.value
    }

    private func synchronizeNow(_ reminders: [MobileReminder], binding: String, epoch: Int) async {
        let center = UNUserNotificationCenter.current()
        let settings = await center.notificationSettings()
        guard generation == epoch, enabled else { return }
        guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else {
            status = "iOS не разрешает уведомления. Записи напоминаний остаются в Сатори."; return
        }
        let owner = SHA256.hash(data: Data(binding.utf8)).prefix(8).map { String(format: "%02x", $0) }.joined()
        let future = reminders.filter { $0.state == .scheduled && $0.dueAt > Date().addingTimeInterval(1) }
            .sorted { $0.dueAt < $1.dueAt }.prefix(32)
        let intended = Dictionary(uniqueKeysWithValues: future.map { (prefix + owner + "." + $0.id.uuidString, $0) })
        let existing = await center.pendingNotificationRequests()
        guard generation == epoch, enabled else { return }
        center.removePendingNotificationRequests(withIdentifiers: existing.filter {
            $0.identifier.hasPrefix(prefix) && intended[$0.identifier] == nil
        }.map(\.identifier))
        var uncertain = false
        for (id, reminder) in intended {
            guard generation == epoch, enabled, !Task.isCancelled else { return }
            let content = UNMutableNotificationContent()
            content.title = "Сатори"; content.body = reminder.title; content.sound = .default
            var calendar = Calendar(identifier: .gregorian); calendar.timeZone = TimeZone(secondsFromGMT: 0)!
            var components = calendar.dateComponents([.year, .month, .day, .hour, .minute, .second], from: reminder.dueAt)
            components.timeZone = calendar.timeZone
            let matches = existing.first { $0.identifier == id }
            if let old = matches, old.content.body == reminder.title,
               let trigger = old.trigger as? UNCalendarNotificationTrigger,
               trigger.dateComponents == components { continue }
            let request = UNNotificationRequest(identifier: id, content: content,
                trigger: UNCalendarNotificationTrigger(dateMatching: components, repeats: false))
            do { try await center.add(request) } catch { uncertain = true }
            // Newer sync/removal is queued behind this native mutation, so it can
            // reconcile an already accepted add without racing the same stable ID.
            guard generation == epoch, enabled else { return }
        }
        let confirmed = await center.pendingNotificationRequests()
        guard generation == epoch, enabled else { return }
        let count = intended.filter { id, reminder in confirmed.contains {
            guard $0.identifier == id, $0.content.body == reminder.title,
                  let trigger = $0.trigger as? UNCalendarNotificationTrigger, !trigger.repeats,
                  let next = trigger.nextTriggerDate() else { return false }
            return abs(next.timeIntervalSince(reminder.dueAt)) < 1
        } }.count
        status = count == intended.count && !uncertain
            ? "iOS подтвердила планирование: \(count). Фактический показ зависит от настроек уведомлений и фокуса."
            : "Планирование на iPhone подтверждено не полностью. Обнови список для сверки; повтора вслепую нет."
    }
}

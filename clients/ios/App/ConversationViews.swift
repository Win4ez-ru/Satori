import MobileDomain
import SwiftUI

enum CompanionTheme {
    // Paired graphite / paper tones follow the device appearance.
    private static func color(_ light: UInt32, _ dark: UInt32) -> Color {
        #if os(iOS)
        Color(uiColor: UIColor { $0.userInterfaceStyle == .dark ? UIColor(rgb: dark) : UIColor(rgb: light) })
        #else
        Color(nsColor: NSColor(name: nil) { appearance in
            NSColor(rgb: appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light)
        })
        #endif
    }
    static let paper = color(0xf5f3ed, 0x171a19)
    static let surface = color(0xfffdf7, 0x232825)
    static let forest = color(0x36684d, 0xabcfac)
    static let ink = color(0x222b24, 0xf0eee4)
    static let muted = color(0x546055, 0xb2baae)
    static let mist = color(0xe1e8dc, 0x303e34)
    static let line = color(0xcdd2c6, 0x404a40)
    static let amber = color(0x855122, 0xe6b481)
    static let onAccent = color(0xffffff, 0x16251b)
}

#if os(iOS)
private typealias PlatformColor = UIColor
#else
private typealias PlatformColor = NSColor
#endif
private extension PlatformColor {
    convenience init(rgb: UInt32) {
        self.init(red: CGFloat(rgb >> 16) / 255, green: CGFloat((rgb >> 8) & 255) / 255,
                  blue: CGFloat(rgb & 255) / 255, alpha: 1)
    }
}

struct ConversationHeader: View {
    let portrait: Image
    let status: String
    let connected: Bool
    let hasHistory: Bool
    let history: () -> Void
    let settings: () -> Void

    var body: some View {
        HStack(spacing: 14) {
            portrait.resizable().scaledToFill().scaleEffect(1.12, anchor: .top)
                .frame(width: 56, height: 60).clipped()
                .background(CompanionTheme.mist)
                .clipShape(RoundedRectangle(cornerRadius: 16))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                Text("Сатори").font(.system(.largeTitle, design: .serif)).foregroundStyle(CompanionTheme.ink)
                Button(action: settings) {
                    HStack(spacing: 6) {
                        Circle().fill(connected ? CompanionTheme.forest : CompanionTheme.muted).frame(width: 6, height: 6)
                        Text(status).font(.caption)
                    }.foregroundStyle(CompanionTheme.muted)
                }.buttonStyle(.plain)
            }
            Spacer()
            Button(action: history) {
                Image(systemName: "clock.arrow.circlepath").font(.body)
                    .frame(width: 44, height: 44)
                    .overlay(Circle().strokeBorder(CompanionTheme.line))
            }.buttonStyle(.plain).foregroundStyle(CompanionTheme.muted)
                .accessibilityLabel("История разговоров").disabled(!hasHistory)
        }
        .padding(.horizontal, 20).padding(.vertical, 10)
        .background(CompanionTheme.paper)
        .overlay(alignment: .bottom) { Rectangle().fill(CompanionTheme.line).frame(height: 0.5) }
    }
}

struct ChatMessageRow: View {
    let message: MobileMessage

    var body: some View {
        HStack {
            if message.role == .user { Spacer(minLength: 36) }
            VStack(alignment: .leading, spacing: 6) {
                if message.role == .assistant {
                    Text("Сатори").font(.caption.weight(.semibold)).foregroundStyle(CompanionTheme.forest)
                }
                Text(verbatim: message.text).font(.body).lineSpacing(3)
                    .foregroundStyle(CompanionTheme.ink).textSelection(.enabled)
                if message.status != .completed {
                    Text("Ответ ещё не завершён").font(.caption).foregroundStyle(CompanionTheme.muted)
                }
            }
            .padding(.horizontal, message.role == .user ? 15 : 0)
            .padding(.vertical, message.role == .user ? 12 : 0)
            .background(message.role == .user ? CompanionTheme.mist : .clear,
                        in: RoundedRectangle(cornerRadius: 17))
            if message.role == .assistant { Spacer(minLength: 12) }
        }
    }
}

struct MeetingCardView: View {
    let meeting: MobileMeeting
    let enabled: Bool
    let add: () -> Void

    private func format(_ date: Date, _ pattern: String) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "ru_RU")
        f.timeZone = TimeZone(identifier: meeting.timezone)
        f.dateFormat = pattern
        return f.string(from: date)
    }
    private func timeRange(_ start: Date, _ end: Date) -> String {
        let sameDay = format(start, "yyyyMMdd") == format(end, "yyyyMMdd")
        return format(start, "HH:mm") + "–" + format(end, sameDay ? "HH:mm" : "dd.MM HH:mm")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 15) {
            HStack(alignment: .top, spacing: 14) {
                VStack(spacing: 0) {
                    Text(format(meeting.start, "dd")).font(.system(.title, design: .serif))
                    Text(format(meeting.start, "MMM").trimmingCharacters(in: CharacterSet(charactersIn: ".")).uppercased())
                        .font(.caption2.weight(.semibold)).tracking(1)
                }
                .padding(8).frame(minWidth: 54).foregroundStyle(CompanionTheme.forest)
                .background(CompanionTheme.mist, in: RoundedRectangle(cornerRadius: 10))
                VStack(alignment: .leading, spacing: 5) {
                    Text(meeting.title).font(.system(.title2, design: .serif).weight(.medium))
                        .foregroundStyle(CompanionTheme.ink)
                    Text(format(meeting.start, "EEEE").capitalized + " · " +
                         (meeting.end.map { timeRange(meeting.start, $0) } ?? format(meeting.start, "HH:mm")))
                        .font(.subheadline.weight(.medium)).monospacedDigit()
                    Text(meeting.timezone == "Europe/Moscow" ? "Московское время" : meeting.timezone)
                        .font(.caption).foregroundStyle(CompanionTheme.muted)
                }
            }
            Rectangle().fill(CompanionTheme.line).frame(height: 0.7)
            VStack(alignment: .leading, spacing: 6) {
                switch meeting.availability {
                case .free:
                    Label("Всё время свободно", systemImage: "checkmark.circle")
                        .foregroundStyle(CompanionTheme.forest)
                    Text("В выбранных календарях пересечений нет.").font(.footnote).foregroundStyle(CompanionTheme.muted)
                case .conflict:
                    Label("Есть пересечение", systemImage: "clock.badge.exclamationmark")
                        .foregroundStyle(CompanionTheme.amber)
                    if let overlap = meeting.overlap {
                        Text(timeRange(overlap.start, overlap.end) + " · " + overlap.title)
                            .font(.subheadline).monospacedDigit().fixedSize(horizontal: false, vertical: true)
                    }
                case .duration_needed:
                    Text("Сколько продлится встреча?")
                    Text("Например, «два часа» или «до 21:00».").font(.footnote).foregroundStyle(CompanionTheme.muted)
                case .unavailable:
                    Text("Занятость проверить не удалось.").foregroundStyle(CompanionTheme.amber)
                }
            }.font(.subheadline.weight(.semibold))
            if meeting.canAdd {
                Button(action: add) {
                    Label("Добавить", systemImage: "calendar.badge.plus").font(.subheadline.weight(.semibold))
                        .frame(maxWidth: .infinity, minHeight: 44)
                        .foregroundStyle(CompanionTheme.onAccent)
                        .background(CompanionTheme.forest, in: RoundedRectangle(cornerRadius: 12))
                }.buttonStyle(.plain).disabled(!enabled).opacity(enabled ? 1 : 0.55)
                    .accessibilityIdentifier("addMeeting")
            }
            HStack(spacing: 6) {
                Image(systemName: "paperplane")
                Text(meeting.peer.map { "Telegram · " + $0 } ?? "Telegram · выбранный диалог")
            }.font(.caption).foregroundStyle(CompanionTheme.muted)
        }
        .padding(17).frame(maxWidth: .infinity, alignment: .leading)
        .foregroundStyle(CompanionTheme.ink)
        .background(CompanionTheme.surface, in: RoundedRectangle(cornerRadius: 19))
        .overlay { RoundedRectangle(cornerRadius: 19).strokeBorder(CompanionTheme.line, lineWidth: 0.8) }
        .accessibilityElement(children: .contain)
    }
}

enum CompanionAppearance: String, CaseIterable {
    case system, light, dark
    var scheme: ColorScheme? {
        switch self { case .system: nil; case .light: .light; case .dark: .dark }
    }
    var title: String {
        switch self { case .system: "Как на iPhone"; case .light: "Светлая"; case .dark: "Тёмная" }
    }
}

extension View {
    func companionList() -> some View {
        scrollContentBackground(.hidden).background(CompanionTheme.paper)
            .tint(CompanionTheme.forest)
    }

    func companionPanel() -> some View {
        padding(16).frame(maxWidth: .infinity, alignment: .leading)
            .background(CompanionTheme.surface, in: RoundedRectangle(cornerRadius: 18))
            .overlay { RoundedRectangle(cornerRadius: 18).strokeBorder(CompanionTheme.line, lineWidth: 0.7).allowsHitTesting(false) }
    }
}

struct ActionResultView: View {
    let card: MobileActionCard
    let settings: () -> Void

    private var symbol: String {
        switch card.type {
        case .calendar: "calendar"
        case .reminder: "bell"
        case .clarification: "bubble.left"
        case .connection_required: "link"
        case .file: "doc.text"
        case .search: "magnifyingglass"
        case .places: "mappin.and.ellipse"
        case .error: "exclamationmark.circle"
        }
    }
    private var status: String? {
        switch card.status {
        case .completed: nil
        case .partial: "Данные неполные"
        case .empty: "Ничего не найдено"
        case .permission_required: "Нужен доступ"
        case .pending: "Выполняется"
        case .unknown: "Результат неизвестен"
        case .failed: "Не удалось выполнить"
        }
    }
    private func sourceName(_ raw: String) -> String {
        switch raw.lowercased() {
        case "telegram+calendar": "Telegram · Календарь"
        case "caldav", "eventkit", "calendar": "Календарь"
        case "gmail": "Gmail"
        case "telegram": "Telegram"
        default: raw
        }
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Image(systemName: card.calendarWriteConfirmed == true ? "checkmark.circle" : symbol)
                    .foregroundStyle(CompanionTheme.forest).accessibilityHidden(true)
                Text(card.calendarWriteConfirmed == true ? "Добавлено" : card.title)
                    .font(.system(.title3, design: .serif).weight(.medium)).accessibilityAddTraits(.isHeader)
            }
            if let status {
                Text(status).font(.subheadline.weight(.semibold)).foregroundStyle(CompanionTheme.muted)
            }
            if !card.body.isEmpty { Text(verbatim: card.body).lineSpacing(3).textSelection(.enabled) }
            if let source = card.source { Text(sourceName(source)).font(.caption).foregroundStyle(CompanionTheme.muted) }
            if card.type == .connection_required || card.status == .permission_required {
                Button("Настройки подключения", action: settings).buttonStyle(.bordered)
            }
        }.foregroundStyle(CompanionTheme.ink).companionPanel()
    }
}

struct CompanionActionRow: View {
    let title: String
    let symbol: String
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 14) {
                Image(systemName: symbol).foregroundStyle(CompanionTheme.forest).frame(width: 24)
                Text(title).foregroundStyle(CompanionTheme.ink)
                Spacer()
                Image(systemName: "chevron.right").font(.caption).foregroundStyle(CompanionTheme.muted)
            }.padding(.horizontal, 16).padding(.vertical, 15).contentShape(Rectangle())
        }.buttonStyle(.plain)
    }
}

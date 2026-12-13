import MobileDomain
import SwiftUI

struct DailyRootView: View {
    @ObservedObject var model: MobileCompanionModel
    @ObservedObject var schedule: ScheduleViewModel
    @State private var tab = 0
    @State private var suggestedDraft: String?
    @AppStorage("satoriAppearance") private var appearance = CompanionAppearance.system
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        TabView(selection: $tab) {
            MobileChatView(model: model, openSettings: { tab = 2 })
                .tabItem { Label("Разговор", systemImage: "bubble.left.and.bubble.right") }.tag(0)
            MobileTodayView(model: model, schedule: schedule, ask: { text in
                if model.draft.isEmpty && model.pending == nil { model.draft = text; tab = 0 }
                else if model.pending != nil { tab = 0 }
                else { suggestedDraft = text }
            })
                .tabItem { Label("Сегодня", systemImage: "sun.max") }.tag(1)
            MobileSettingsView(model: model)
                .tabItem { Label("Настройки", systemImage: "slider.horizontal.3") }.tag(2)
        }
        .tint(CompanionTheme.forest)
        .foregroundStyle(CompanionTheme.ink)
        .preferredColorScheme(appearance.scheme)
        .confirmationDialog("В разговоре есть черновик", isPresented: Binding(
            get: { suggestedDraft != nil }, set: { if !$0 { suggestedDraft = nil } }
        ), presenting: suggestedDraft) { text in
            Button("Открыть мой черновик") { tab = 0 }
            Button("Заменить черновик", role: .destructive) {
                if model.pending == nil { model.draft = text }
                tab = 0
            }
            Button("Отмена", role: .cancel) {}
        }
        .task { model.restore() }
        .onChange(of: scenePhase) { _, phase in
            // A permission dialog must not consume a pairing request. A cancelled
            // press, however, must never resume microphone capture behind it.
            if phase == .active { model.activate() }
            else if phase == .background { model.suspend() }
            else { model.dictation.cancel() }
        }
        .overlay {
            if scenePhase != .active {
                CompanionTheme.paper.ignoresSafeArea()
                Text("Сатори").font(.title2).foregroundStyle(CompanionTheme.forest)
            }
        }
    }
}

private struct MobileChatView: View {
    @ObservedObject var model: MobileCompanionModel
    let openSettings: () -> Void
    @State private var showingSessions = false
    @FocusState private var writing: Bool

    var body: some View {
        NavigationStack {
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 18) {
                        if model.messages.isEmpty && model.card == nil {
                            VStack(spacing: 12) {
                                Text("Я слушаю").font(.system(.largeTitle, design: .serif))
                                Text(model.peer == nil ? "Подключись к своей Сатори, чтобы продолжить общий разговор." : "Что обсудим или сделаем сегодня?")
                                    .foregroundStyle(.secondary).multilineTextAlignment(.center)
                                if model.peer == nil {
                                    Button("Подключиться", action: openSettings).buttonStyle(.borderedProminent)
                                        .accessibilityIdentifier("openMacConnection")
                                } else if model.sessionID == nil {
                                    Button("Начать разговор") { model.newSession() }.buttonStyle(.borderedProminent)
                                        .disabled(!model.canStartSession)
                                }
                            }.frame(maxWidth: .infinity).padding(.vertical, 22)
                        }
                        if model.historyTruncated { Label("Показана последняя часть разговора", systemImage: "clock.arrow.circlepath").font(.caption).foregroundStyle(.secondary) }
                        if model.peer != nil && !model.connected && !model.busy {
                            Button("Проверить связь") { model.refresh() }.font(.subheadline)
                        }
                        if !model.connected && !model.messages.isEmpty {
                            Text("Нет связи с Сатори · история из последней загрузки").font(.caption).foregroundStyle(.secondary)
                        }
                        ForEach(model.messages) { message in
                            ChatMessageRow(message: message).id(message.id)
                        }
                        if model.sessions.contains(where: { $0.id == model.sessionID && $0.status == .closed }) {
                            VStack(alignment: .leading, spacing: 8) {
                                Text("Этот разговор в архиве.").font(.footnote).foregroundStyle(CompanionTheme.muted)
                                Button("Начать новый разговор") { model.newSession() }.disabled(!model.canStartSession)
                            }
                        }
                        if let card = model.card {
                            TimelineView(.periodic(from: .now, by: 1)) { context in
                                if card.expiresAt.map({ $0 > context.date }) ?? true {
                                    if let meeting = card.meeting {
                                        MeetingCardView(meeting: meeting, enabled: model.canAddMeeting, add: model.addMeeting)
                                    } else {
                                        ActionResultView(card: card, settings: openSettings)
                                    }
                                } else {
                                    VStack(alignment: .leading, spacing: 8) {
                                        Text("Время проверки истекло.").font(.footnote).foregroundStyle(.secondary)
                                        if card.source == "telegram+calendar" {
                                            Button("Проверить встречу снова") {
                                                model.draft = "Проверь встречу из Telegram"
                                                model.send()
                                            }.disabled(!model.draft.isEmpty || !model.canStartSession || !model.sessionIsOpen)
                                        }
                                    }
                                }
                            }
                        }
                        if !model.notice.isEmpty {
                            VStack(alignment: .leading, spacing: 9) {
                                Text(verbatim: model.notice).font(.footnote).foregroundStyle(.secondary)
                                if model.pending != nil {
                                    Button("Сверить результат") { model.reconcile() }.disabled(model.busy || !model.connected)
                                        .accessibilityIdentifier("reconcileRequest")
                                }
                            }.padding(.vertical, 4)
                        }

                        Color.clear.frame(height: 1).id("conversationBottom")
                    }.padding(.horizontal, 20).padding(.vertical, 12)
                }
                .scrollDismissesKeyboard(.interactively)
                .onChange(of: model.messages.last?.id) { _, _ in withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo("conversationBottom", anchor: .bottom) } }
                .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { _ in
                    if writing { proxy.scrollTo("conversationBottom", anchor: .bottom) }
                }
                .onChange(of: writing) { _, focused in
                    if focused { proxy.scrollTo("conversationBottom", anchor: .bottom) }
                }
                .onChange(of: model.card?.body) { _, _ in proxy.scrollTo("conversationBottom", anchor: .bottom) }
                .onChange(of: model.notice) { _, _ in proxy.scrollTo("conversationBottom", anchor: .bottom) }
                .safeAreaInset(edge: .bottom, spacing: 0) {
                    MobileComposer(model: model, dictation: model.dictation, writing: $writing)
                }
            }
            .background(CompanionTheme.paper)
            .safeAreaInset(edge: .top, spacing: 0) {
                ConversationHeader(portrait: Image("SatoriPortrait"),
                                   status: model.headerStatus,
                                   connected: model.connected, hasHistory: model.peer != nil,
                                   history: { showingSessions = true }, settings: openSettings)
            }
            .toolbar(.hidden, for: .navigationBar)
            .toolbar {
                ToolbarItemGroup(placement: .keyboard) { Spacer(); Button("Готово") { writing = false } }
            }
            .sheet(isPresented: $showingSessions) {
                NavigationStack {
                    List {
                        Button { model.newSession(); showingSessions = false } label: { Label("Новый разговор", systemImage: "square.and.pencil") }
                            .disabled(!model.canStartSession).listRowBackground(CompanionTheme.surface)
                        if model.sessions.isEmpty { Text("Сохранённых разговоров пока нет.").foregroundStyle(CompanionTheme.muted).listRowBackground(CompanionTheme.surface) }
                        if model.sessionsTruncated { Text("Показана последняя часть списка разговоров").font(.caption).foregroundStyle(.secondary) }
                        ForEach(model.sessions.reversed()) { session in
                            Button {
                                model.selectSession(session.id); showingSessions = false
                            } label: {
                                HStack {
                                    VStack(alignment: .leading) {
                                        Text(session.startedAt.formatted(date: .abbreviated, time: .shortened))
                                        Text(session.status == .closed ? "Архив" : "Разговор").font(.caption).foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    if session.id == model.sessionID { Image(systemName: "checkmark") }
                                }
                            }.disabled(model.pending != nil || model.busy).listRowBackground(CompanionTheme.surface)
                        }
                    }.companionList().navigationTitle("Разговоры")
                        .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Готово") { showingSessions = false } } }
                }
            }
        }
    }
}

private struct MobileComposer: View {
    @ObservedObject var model: MobileCompanionModel
    @ObservedObject var dictation: PhoneDictation
    var writing: FocusState<Bool>.Binding
    private var voiceWorking: Bool { dictation.capturing || dictation.preparing || dictation.recognizing }

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            if !dictation.partial.isEmpty { Text(verbatim: dictation.partial).font(.footnote).foregroundStyle(.secondary).lineLimit(3) }
            if voiceWorking || !dictation.status.hasPrefix("Удерживай") { Text(dictation.status).font(.caption).foregroundStyle(.secondary) }
            HStack(alignment: .bottom, spacing: 10) {
                TextField("Сообщение Сатори", text: $model.draft, axis: .vertical)
                    .lineLimit(1...4).focused(writing).padding(.leading, 8).padding(.vertical, 11)
                    .disabled(model.pending != nil || voiceWorking)
                    .accessibilityIdentifier("chatComposer")
                Image(systemName: dictation.capturing ? "waveform" : "mic")
                    .font(.title3).frame(width: 44, height: 44)
                    .background(dictation.capturing ? CompanionTheme.mist : .clear, in: Circle())
                    .contentShape(Circle())
                    .gesture(DragGesture(minimumDistance: 0).onChanged { _ in model.beginDictation() }.onEnded { _ in dictation.stop() })
                    .accessibilityLabel("Голосовой ввод на iPhone")
                    .accessibilityAddTraits(.isButton)
                    .accessibilityAction { if voiceWorking { dictation.stop() } else { model.beginDictation() } }
                    .accessibilityIdentifier("voiceInput")
                Button { writing.wrappedValue = false; model.send() } label: {
                    Image(systemName: "arrow.up").font(.headline).frame(width: 44, height: 44)
                    .foregroundStyle(CompanionTheme.onAccent)
                        .background(CompanionTheme.forest, in: Circle())
                }.buttonStyle(.plain).disabled(!model.canSend || voiceWorking)
                    .opacity(model.canSend && !voiceWorking ? 1 : 0.45)
                    .accessibilityLabel("Отправить сообщение").accessibilityIdentifier("sendMessage")
            }
            .padding(5).background(CompanionTheme.surface, in: RoundedRectangle(cornerRadius: 26))
                .overlay { RoundedRectangle(cornerRadius: 26).strokeBorder(CompanionTheme.line, lineWidth: 0.8).allowsHitTesting(false) }
            if voiceWorking { Button("Остановить запись и распознавание") { dictation.cancel() }.font(.caption) }
            if model.draft.unicodeScalars.count > 8_000 {
                Text("Максимум 8000 знаков").font(.caption).foregroundStyle(.red)
            }
        }.padding(.horizontal, 14).padding(.top, 8).padding(.bottom, 8).background(CompanionTheme.paper)
    }
}

private struct MobileTodayView: View {
    @ObservedObject var model: MobileCompanionModel
    @ObservedObject var schedule: ScheduleViewModel
    let ask: (String) -> Void
    @State private var importing = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    let date = Date.now.formatted(.dateTime.weekday(.wide).day().month(.wide).locale(Locale(identifier: "ru_RU")))
                    Text(date.prefix(1).uppercased() + date.dropFirst())
                        .font(.system(.title, design: .serif)).foregroundStyle(CompanionTheme.ink).accessibilityAddTraits(.isHeader)
                    VStack(alignment: .leading, spacing: 12) {
                        Text("Напоминания").font(.system(.title2, design: .serif))
                        if model.peer == nil { Text("Подключись к Сатори в настройках, чтобы увидеть общие напоминания.").foregroundStyle(.secondary) }
                        else if model.peer?.capabilities.contains("reminders") != true { Text("Этому iPhone пока не разрешён просмотр общих напоминаний.").foregroundStyle(.secondary) }
                        else if let reason = model.remindersNotice { Text(reason).foregroundStyle(.secondary) }
                        else if !model.connected { Text("Нет связи с Сатори. Показан последний загруженный список.").foregroundStyle(.secondary) }
                        else if model.lastSync == nil { Text("Загружаю напоминания…").foregroundStyle(.secondary) }
                        else if model.reminders.isEmpty { Text("Пока нет напоминаний.").foregroundStyle(.secondary) }
                        ForEach(model.reminders.sorted(by: { $0.dueAt < $1.dueAt })) { reminder in
                            HStack(alignment: .top, spacing: 12) {
                                Image(systemName: reminderSymbol(reminder.state)).foregroundStyle(CompanionTheme.forest)
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(verbatim: reminder.title)
                                    Text(reminderTime(reminder)).font(.caption).foregroundStyle(.secondary)
                                    Text(reminderLabel(reminder.state)).font(.caption).foregroundStyle(.secondary)
                                }
                            }.frame(maxWidth: .infinity, alignment: .leading).padding(14)
                                .background(CompanionTheme.surface, in: RoundedRectangle(cornerRadius: 16))
                        }
                        if model.remindersTruncated { Text("Показана часть напоминаний.").font(.caption).foregroundStyle(.secondary) }
                        if model.peer?.capabilities.contains("reminders") == true && model.remindersNotice == nil {
                            Button { ask("Напомни ") } label: { Label("Создать напоминание", systemImage: "plus") }.buttonStyle(.bordered)
                                .disabled(model.pending != nil || model.busy)
                        }
                    }
                    VStack(spacing: 0) {
                        CompanionActionRow(title: "Планы в разговоре", symbol: "calendar") { ask("Что у меня сегодня по планам?") }
                        Divider().padding(.leading, 53)
                        CompanionActionRow(title: "Импорт рабочего графика", symbol: "calendar.badge.plus") { importing = true }
                            .accessibilityIdentifier("openScheduleImport")
                    }.background(CompanionTheme.surface, in: RoundedRectangle(cornerRadius: 18))

                }.padding(20)
            }.background(CompanionTheme.paper).navigationTitle("Сегодня")
                .toolbar { ToolbarItem(placement: .topBarTrailing) { Button { model.refresh() } label: { Image(systemName: "arrow.clockwise") }.accessibilityLabel("Обновить данные Сатори") } }
                .sheet(isPresented: $importing) {
                    ContentView(model: schedule, close: { importing = false })
                        .interactiveDismissDisabled(schedule.calendar.busy)
                }
        }
    }

    private func reminderSymbol(_ state: ReminderState) -> String {
        switch state { case .scheduled: "clock"; case .due: "bell.fill"; case .completed: "checkmark.circle"
        case .cancelled: "minus.circle"; case .unknown: "questionmark.circle" }
    }

    private func reminderTime(_ reminder: MobileReminder) -> String {
        let formatter = DateFormatter(); formatter.locale = .current; formatter.timeZone = TimeZone(identifier: reminder.timezone)
        formatter.dateStyle = .medium; formatter.timeStyle = .short
        return formatter.string(from: reminder.dueAt) + " · " + reminder.timezone
    }
    private func reminderLabel(_ state: ReminderState) -> String {
        switch state { case .scheduled: return "Сохранено в Сатори"; case .due: return "Срок наступил"; case .completed: return "Выполнено"
        case .cancelled: return "Отменено"; case .unknown: return "Результат неизвестен" }
    }
}

private struct MobileSettingsView: View {
    @ObservedObject var model: MobileCompanionModel
    @State private var url = ""
    @State private var fingerprint = ""
    @State private var code = ""
    @State private var importingHTTPS = false
    @State private var profilePassword = ""
    @State private var profileNotice = ""
    @State private var forgetting = false
    @State private var revoking = false
    @AppStorage("satoriAppearance") private var appearance = CompanionAppearance.system
    @ObservedObject private var notifications: PhoneReminderNotifications
    init(model: MobileCompanionModel) { self.model = model; self.notifications = model.notifications }

    var body: some View {
        NavigationStack {
            Form {
                #if DEBUG && targetEnvironment(simulator)
                if MeetingReplay.enabled {
                    Section("Демонстрация") {
                        Picker("Встреча", selection: Binding(get: { model.demoScenario }, set: { model.changeReplay(scenario: $0) })) {
                            ForEach(DemoMeetingState.allCases, id: \.self) { Text($0.title).tag($0) }
                        }.disabled(model.busy || model.pending != nil)
                        Text("Вымышленные сообщения и календарь.").font(.footnote)
                    }.listRowBackground(CompanionTheme.surface)
                }
                #endif
                Section("Подключение к Сатори") {
                    Label(model.connection, systemImage: model.connected ? "checkmark.shield" : "desktopcomputer")
                    if let peer = model.peer {
                        Text(peer.endpoint.url.absoluteString).font(.footnote).textSelection(.enabled)
                        Text("Доступ до \(peer.expiresAt.formatted(date: .abbreviated, time: .shortened))").font(.caption).foregroundStyle(.secondary)
                        Button("Проверить соединение") { model.refresh() }.disabled(model.busy)
                        if peer.endpoint.requiresClientIdentity {
                            Button("Проверить запасной вход") { model.checkHTTPS(peer.endpoint, alternate: true) }
                                .disabled(model.busy)
                        }
                        Button("Отозвать доступ iPhone", role: .destructive) { revoking = true }.disabled(!model.connected || model.busy || model.pending != nil)
                        Button("Забыть подключение на iPhone", role: .destructive) { forgetting = true }.disabled(model.busy)
                        Text("Чтобы отозвать разрешение, нажми «Отозвать доступ iPhone». Если запрос ещё ожидает результата, сначала сверь его.").font(.caption).foregroundStyle(.secondary)
                    } else {
                        Button("Импортировать профиль с Mac") { importingHTTPS = true }
                            .alert("Пароль профиля HTTPS", isPresented: $importingHTTPS) {
                                SecureField("Пароль, заданный на Mac", text: $profilePassword)
                                Button("Импортировать") {
                                    defer { profilePassword = "" }
                                    do {
                                        let saved = try MobileTLSStore().activate(password: profilePassword)
                                        url = saved.url.absoluteString; fingerprint = saved.fingerprint
                                        profileNotice = "Ключ сохранён на этом iPhone. Введи код привязки с Mac."
                                    } catch { profileNotice = "Проверь пароль и передачу профиля с Mac на этот iPhone." }
                                }
                                Button("Отмена", role: .cancel) { profilePassword = "" }
                            }
                        if !profileNotice.isEmpty { Text(profileNotice).font(.footnote) }
                        Text("Для доступа через интернет импортируй профиль с Mac. При подключении по частной сети введи адрес и SHA256 из мастера привязки.")
                            .font(.footnote).foregroundStyle(.secondary)
                        TextField("https://адрес:порт", text: $url).textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL).accessibilityIdentifier("macURL")
                        TextField("SHA256 сертификата — 64 символа", text: $fingerprint, axis: .vertical).textInputAutocapitalization(.never).autocorrectionDisabled().accessibilityIdentifier("macFingerprint")
                        if let endpoint = try? PairedEndpoint(url: url, fingerprint: fingerprint), endpoint.requiresClientIdentity {
                            Button("Проверить HTTPS") { model.checkHTTPS(endpoint) }
                                .disabled(model.busy)
                            Button("Проверить запасной вход") { model.checkHTTPS(endpoint, alternate: true) }
                                .disabled(model.busy)
                        }
                        SecureField("Одноразовый код", text: $code).textInputAutocapitalization(.never).autocorrectionDisabled().accessibilityIdentifier("macPairingCode")
                        Button(model.busy ? "Подключаюсь…" : "Подключиться") {
                            model.pair(url: url, fingerprint: fingerprint, code: code); code = ""
                        }.disabled(model.busy || (try? PairedEndpoint(url: url, fingerprint: fingerprint)) == nil || code.isEmpty).accessibilityIdentifier("pairMac")
                    }
                    Text("Профиль HTTPS подключает приложение к твоему VPS через интернет. Для локального адреса нужен доступ к соответствующей сети.").font(.caption).foregroundStyle(.secondary)
                    if !model.notice.isEmpty { Text(verbatim: model.notice).font(.footnote).foregroundStyle(.secondary) }
                }
                .listRowBackground(CompanionTheme.surface)
                .onAppear {
                    if model.peer == nil, url.isEmpty, let saved = try? MobileTLSStore().savedEndpoint() {
                        url = saved.url.absoluteString; fingerprint = saved.fingerprint
                    }
                }
                Section("Подключённые источники") {
                    if model.sourceStatuses.isEmpty { Text("Состояния появятся после защищённого подключения.").foregroundStyle(.secondary) }
                    ForEach(model.sourceStatuses) { source in
                        VStack(alignment: .leading, spacing: 5) {
                            LabeledContent(sourceName(source.id), value: model.connected ? connectionName(source.connection) : "Нет свежей связи")
                            if model.connected {
                                Text(model.peer?.capabilities.contains("source." + source.id) == true ? "Доступ выдан этому iPhone" : "Доступ этому iPhone не выдан")
                                    .font(.caption).foregroundStyle(CompanionTheme.muted)
                            }
                        }
                    }
                    Text("Подключённый сервис и разрешение этому iPhone — разные состояния. Частный источник без отдельного доступа недоступен.").font(.caption).foregroundStyle(.secondary)
                }
                .listRowBackground(CompanionTheme.surface)
                Section("Напоминания на iPhone") {
                    if notifications.enabled {
                        Button("Сверить и обновить расписание") { model.refresh() }.disabled(!model.connected)
                        Button("Выключить уведомления iPhone") { notifications.disable() }
                    } else {
                        Button("Разрешить уведомления iPhone") { Task { await notifications.enable(); model.refresh() } }
                    }
                    Text(notifications.status).font(.footnote).foregroundStyle(.secondary)
                    Text("После загрузки iPhone ставит уведомления для ближайших 32 напоминаний.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                .listRowBackground(CompanionTheme.surface)
                Section("Оформление") {
                    Picker("Тема", selection: $appearance) {
                        ForEach(CompanionAppearance.allCases, id: \.self) { Text($0.title).tag($0) }
                    }
                }.listRowBackground(CompanionTheme.surface)
                Section("Голос") {
                    Text("Удерживай микрофон в разговоре. Диктовка работает только локально, если русский язык поддерживается устройством. Текст остаётся черновиком до отправки.").font(.footnote)
                    Text("Сейчас ответы на iPhone доступны в виде текста.").font(.caption).foregroundStyle(.secondary)
                }

                .listRowBackground(CompanionTheme.surface)
            }
            .scrollContentBackground(.hidden).background(CompanionTheme.paper).navigationTitle("Настройки")
            .confirmationDialog("Отозвать доступ этого iPhone на сервере?", isPresented: $revoking, titleVisibility: .visible) {
                Button("Отозвать доступ", role: .destructive) { model.revoke() }
            } message: { Text("Для следующего подключения понадобится новый код сопряжения.") }
            .confirmationDialog("Забыть подключение? Отправленный запрос мог уже выполниться.", isPresented: $forgetting, titleVisibility: .visible) {
                Button("Удалить только с iPhone", role: .destructive) { model.forget() }
            }
        }
    }
    private func sourceName(_ id: String) -> String { ["calendar": "Календарь", "gmail": "Gmail", "telegram": "Telegram"][id] ?? id }
    private func connectionName(_ state: SourceConnectionState) -> String {
        switch state { case .connected: return "Подключён"; case .disconnected: return "Не подключён"
        case .expired: return "Доступ истёк"; case .unknown: return "Нет свежих данных" }
    }
}

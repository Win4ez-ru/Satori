import PhotosUI
import ScheduleDomain
import SwiftUI
import UniformTypeIdentifiers

struct ContentView: View {
    @ObservedObject var model: ScheduleViewModel
    var close: (() -> Void)? = nil
    @FocusState private var editingRows: Bool
    @State private var confirmReset = false
    @State private var photo: PhotosPickerItem?
    @State private var importing = false

    var body: some View {
        NavigationStack {
            Form {
                Section("Источник графика") {
                    PhotosPicker(selection: $photo, matching: .images, photoLibrary: .shared()) {
                        Label("Выбрать фото графика", systemImage: "photo")
                    }
                    .accessibilityIdentifier("choosePhoto")
                    Button { importing = true } label: {
                        Label("Открыть JSON или ICS", systemImage: "doc.badge.arrow.up")
                    }
                    Text(model.sourceStatus).font(.footnote).foregroundStyle(.secondary)
                        .accessibilityIdentifier("sourceStatus")
                    if model.recognizing { ProgressView("Распознавание на iPhone") }
                }.listRowBackground(CompanionTheme.surface)
                Section("Период и часовой пояс") {
                    TextField("Год, например 2026", text: $model.year).keyboardType(.numberPad)
                        .accessibilityIdentifier("year")
                    TextField("Месяц, от 1 до 12", text: $model.month).keyboardType(.numberPad)
                        .accessibilityIdentifier("month")
                    TextField("Часовой пояс, например Europe/Moscow", text: $model.timeZoneID)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .accessibilityIdentifier("timeZone")
                    Button("Выбрать текущий месяц") {
                        var calendar = Calendar(identifier: .gregorian)
                        calendar.timeZone = TimeZone(identifier: model.timeZoneID) ?? .current
                        let components = calendar.dateComponents([.month, .year], from: Date())
                        if let month = components.month, let year = components.year {
                            model.month = String(month); model.year = String(year)
                        }
                    }
                    Text("Для строк без полной даты используется выбранный месяц и часовой пояс.")
                        .font(.footnote).foregroundStyle(.secondary)
                }.listRowBackground(CompanionTheme.surface)
                if model.photoInput.hasSource { PhotoReviewView(model: model.photoInput).listRowBackground(CompanionTheme.surface) }
                if !model.photoInput.hasSource {
                    Section("Распознанный текст и коды") {
                        Text("Одна смена в строке: 02 09:00-18:00. Ночная: 02 20:00-08:00 +1. Для кода: 02 Д. Удали заголовки, чужие строки и выходные; проверь номера дней по фото.")
                            .font(.footnote).foregroundStyle(.secondary)
                        TextEditor(text: $model.sourceText).frame(minHeight: 108).focused($editingRows).scrollContentBackground(.hidden)
                            .accessibilityLabel("Текст графика").accessibilityIdentifier("sourceText")
                            .disabled(model.recognizing)
                        TextField("Легенда: Д=09:00-18:00", text: $model.legendText, axis: .vertical)
                            .textInputAutocapitalization(.never).autocorrectionDisabled()
                            .accessibilityIdentifier("legend")
                        Button("Разобрать строки") { model.parseText() }
                            .disabled(model.recognizing || model.sourceText.isEmpty)
                            .accessibilityIdentifier("parseRows")
                        ForEach(Array(model.issues.enumerated()), id: \.offset) { _, issue in
                            Label(issue, systemImage: "exclamationmark.triangle").foregroundStyle(CompanionTheme.amber)
                        }
                    }.listRowBackground(CompanionTheme.surface)
                }
                Section("Смены для проверки (\(model.shifts.count))") {
                    if model.photoInput.hasSource {
                        ForEach(model.shifts) { shift in
                            VStack(alignment: .leading, spacing: 4) {
                                Text(shift.date).font(.headline)
                                Text("\(shift.start) – \(shift.end)\(shift.endsNextDay ? " (следующий день)" : "")")
                                    .foregroundStyle(.secondary)
                            }
                        }
                        if !model.shifts.isEmpty {
                            Text("Для исправлений вернись к проверке дней на фотографии. Любая правка потребует нового подтверждения.")
                                .font(.footnote).foregroundStyle(.secondary)
                        }
                    } else {
                        ForEach($model.shifts) { $shift in
                            DisclosureGroup {
                                ShiftEditor(shift: $shift)
                                Button("Убрать эту строку", role: .destructive) {
                                    model.shifts.removeAll { $0.id == shift.id }
                                }
                            } label: {
                                VStack(alignment: .leading, spacing: 4) {
                                    Text(shift.date).font(.headline)
                                    Text("\(shift.start) – \(shift.end)\(shift.endsNextDay ? " (следующий день)" : "")")
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                        Button("Добавить строку вручную") { model.addShift() }
                            .disabled(model.recognizing)
                    }
                    if let message = model.validationMessage {
                        Text(message).font(.footnote).foregroundStyle(CompanionTheme.amber)
                            .accessibilityIdentifier("validationMessage")
                    } else {
                        Label("Даты и время проверены. Сверь их с исходным графиком.", systemImage: "checkmark.circle")
                            .foregroundStyle(CompanionTheme.forest).accessibilityIdentifier("scheduleValid")
                    }
                }.listRowBackground(CompanionTheme.surface)
                CalendarPanel(coordinator: model.calendar, model: model).listRowBackground(CompanionTheme.surface)
                Section {
                    Button("Начать новый черновик", role: .destructive) { confirmReset = true }
                    Text("Фото и OCR не сохраняются в постоянное хранилище приложения. После добавления остаётся локальный журнал отпечатков и результатов, защищающий от повторов. iCloud синхронизирует события средствами iOS.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
            }
            .disabled(model.calendar.busy)
            .companionList().navigationTitle("Рабочий график")
            .toolbar {
                if let close { ToolbarItem(placement: .confirmationAction) { Button("Готово", action: close).disabled(model.calendar.busy) } }
                ToolbarItemGroup(placement: .keyboard) { Spacer(); Button("Закончить ввод") { UIApplication.shared.sendAction(#selector(UIResponder.resignFirstResponder), to: nil, from: nil, for: nil) } }
            }
            .confirmationDialog("Очистить текущий график?", isPresented: $confirmReset, titleVisibility: .visible) {
                Button("Начать новый черновик", role: .destructive) { model.newDraft(); photo = nil }
            }
            .scrollDismissesKeyboard(.interactively)
            .fileImporter(isPresented: $importing, allowedContentTypes: [.json, .calendarEvent, .data]) { result in
                if case let .success(url) = result { model.importFile(url) }
            }
            .task(id: photo) {
                guard let photo else { return }
                let ticket = model.beginPhotoLoad()
                do {
                    let transfer = try await photo.loadTransferable(type: SelectedPhotoTransfer.self)
                    guard !Task.isCancelled else { return }
                    guard let transfer else { model.photoLoadFailed(ticket: ticket); return }
                    await model.recognize(transfer.data, ticket: ticket)
                } catch { if !Task.isCancelled { model.photoLoadFailed(ticket: ticket) } }
            }
            .task {
                #if DEBUG
                if ProcessInfo.processInfo.arguments.contains("--synthetic-weekly-photo-smoke") {
                    await model.recognize(LocalOCR.syntheticWeeklyImage())
                } else if ProcessInfo.processInfo.arguments.contains("--synthetic-photo-smoke") {
                    model.year = "2026"
                    model.month = "11"
                    model.timeZoneID = "Europe/Moscow"
                    await model.recognize(LocalOCR.syntheticImage())
                }
                #endif
            }
        }
    }
}

private struct ShiftEditor: View {
    @Binding var shift: ShiftDraft
    var body: some View {
        TextField("Дата YYYY-MM-DD", text: $shift.date).textInputAutocapitalization(.never)
            .onChange(of: shift.date) { _, _ in shift.startOffsetSeconds = nil }
        TextField("Начало HH:mm", text: $shift.start).keyboardType(.numbersAndPunctuation)
            .onChange(of: shift.start) { _, _ in shift.startOffsetSeconds = nil; shift.startSecond = 0 }
        TextField("Конец HH:mm", text: $shift.end).keyboardType(.numbersAndPunctuation)
            .onChange(of: shift.end) { _, _ in shift.endOffsetSeconds = nil; shift.endSecond = 0 }
        if shift.endDate != nil {
            TextField("Дата конца YYYY-MM-DD", text: Binding(get: { shift.endDate ?? "" }, set: {
                shift.endDate = $0; shift.endOffsetSeconds = nil
            }))
        }
        if shift.startSecond != 0 || shift.endSecond != 0 {
            Text("Секунды из файла: начало \(shift.startSecond), конец \(shift.endSecond). При изменении времени секунды сбрасываются.")
                .font(.footnote)
        }
        if shift.endDate == nil { Toggle("Конец на следующий день", isOn: $shift.endsNextDay) }
        TextField("Название события", text: $shift.title)
    }
}

private struct CalendarPanel: View {
    @ObservedObject var coordinator: CalendarCoordinator
    @ObservedObject var model: ScheduleViewModel
    @State private var shown: ImportPreview?

    var body: some View {
        Section("Запись в iCloud") {
            Text("iOS запросит полный доступ к календарям: он нужен для выбора точного календаря и проверки повторов. Сатори читает только выбранный «Работа» при проверке и создаёт только подтверждённые смены.")
                .font(.footnote).foregroundStyle(.secondary)
            Button("Подключить календарь") { Task { await coordinator.connect() } }
                .accessibilityIdentifier("connectCalendar")
            if !coordinator.choices.isEmpty {
                Picker("Календарь «Работа»", selection: $coordinator.selectedID) {
                    Text("Выбери календарь").tag("")
                    ForEach(coordinator.choices) { choice in
                        Text("\(choice.title) · \(choice.source)").tag(choice.id)
                    }
                }
                if let choice = coordinator.choices.first(where: { $0.id == coordinator.selectedID }) {
                    Text("Источник: \(choice.source)\nID: \(choice.id)").font(.caption).textSelection(.enabled)
                }
                Toggle("Проверил: это мой iCloud-календарь «Работа»", isOn: $coordinator.confirmedICloud)
                Button("Подготовить добавление") {
                    model.prepareImport()
                    shown = coordinator.preview
                }
                .disabled(!model.isReady || coordinator.selectedID.isEmpty || !coordinator.confirmedICloud || coordinator.hasUnknown)
                Button("Отключить в Сатори") { coordinator.disconnect() }
            }
            if coordinator.hasUnknown {
                Button("Сверить результат") { coordinator.reconcile() }
            }
            Text(coordinator.status).font(.footnote).accessibilityIdentifier("calendarStatus")
            if coordinator.busy { ProgressView("Добавляю проверенные смены…") }
        }
        .sheet(item: $shown, onDismiss: { coordinator.dismissPreview() }) { accepted in
            NavigationStack {
                List {
                    Section("Куда") {
                        Text("\(accepted.calendar.title) · \(accepted.calendar.source)")
                        Text(accepted.calendar.id).font(.caption).textSelection(.enabled)
                        Text("Подтверждение действует 5 минут. События без гостей, напоминаний и повторений.")
                            .font(.footnote)
                    }
                    Section("\(accepted.shifts.count) смен") {
                        ForEach(accepted.shifts, id: \.id) { shift in
                            VStack(alignment: .leading) {
                                Text(shift.title).font(.headline)
                                Text(format(shift.startDate, zone: shift.timeZoneID))
                                Text("до \(format(shift.endDate, zone: shift.timeZoneID))")
                                Text(shift.timeZoneID).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    Button("Добавить \(accepted.shifts.count) смен") {
                        Task { await coordinator.execute(accepted); shown = nil }
                    }
                    .disabled(coordinator.busy || coordinator.preview?.id != accepted.id)
                    .accessibilityIdentifier("confirmImport")
                    Text("После записи проверь эти же события на Mac: локальное сохранение ещё не подтверждает доставку через iCloud.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                .companionList().navigationTitle("Проверка смен")
                .toolbar { ToolbarItem(placement: .cancellationAction) {
                    Button("Отмена") { shown = nil }.disabled(coordinator.busy)
                } }
                .interactiveDismissDisabled(coordinator.busy)
            }
        }
    }

    private func format(_ date: Date, zone: String) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "ru_RU")
        formatter.timeZone = TimeZone(identifier: zone)
        formatter.dateFormat = "dd.MM.yyyy HH:mm:ss ZZZZZ"
        return formatter.string(from: date)
    }
}

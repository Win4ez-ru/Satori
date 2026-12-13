import ScheduleDomain
import SwiftUI
import UIKit

struct PhotoReviewView: View {
    @ObservedObject var model: PhotoInputModel
    @State private var enlarged = false

    var body: some View {
        Section("Проверка фотографии") {
            Text(model.status).font(.footnote).accessibilityIdentifier("photoReviewStatus")
            if model.isRecognizing { ProgressView("Локальное распознавание") }
            if let jpeg = model.preview, let image = UIImage(data: jpeg) {
                PhotoGridOverlay(image: image, region: model.region, boundaries: model.boundaries)
                    .onTapGesture { enlarged = true }
                    .accessibilityLabel("Фото и направляющие области графика")
                Button("Увеличить фото и направляющие") { enlarged = true }
                HStack {
                    Button("Повернуть на 90°") { Task { await model.rotate() } }
                    Button("Распознать повторно") { Task { await model.retryRecognition() } }
                }.disabled(model.isRecognizing)
                Text("Поворот: \(model.rotation.rawValue * 90)°. Подписи и даты на фото должны читаться прямо. Приложение не выбирает поворот за тебя.")
                    .font(.caption).foregroundStyle(.secondary)
                GeometryControls(model: model)
                TextField("Первый день на фото: YYYY-MM-DD", text: Binding(
                    get: { model.weekStart }, set: { model.setWeekStart($0) }))
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                    .accessibilityIdentifier("photoWeekStart")
                Text("Укажи полную дату первого столбца. Ни год, ни принадлежность смен человеку не восстанавливаются по догадке. Направляющие должны охватывать только выбранный тобой график.")
                    .font(.footnote).foregroundStyle(.secondary)
                if !model.dates.isEmpty {
                    Text(model.dates.joined(separator: " · ")).font(.caption).textSelection(.enabled)
                }
                Button("Разобрать выбранную область") { model.parseSelection() }
                    .disabled(model.scope == nil || model.isRecognizing)
                    .accessibilityIdentifier("parsePhotoSelection")
                Button("Ввести все дни вручную по фото") { model.startManualTranscription() }
                    .disabled(model.scope == nil || model.isRecognizing)
                    .accessibilityIdentifier("manualPhotoTranscription")
                if model.manualTranscription {
                    Label("Ручная запись: OCR не подтверждает эти значения. Заполни каждый день по фотографии.", systemImage: "pencil")
                        .font(.footnote).foregroundStyle(CompanionTheme.amber)
                }
                if !model.manualTranscription {
                    AnnotationReview(model: model)
                    ForEach(Array((model.extraction?.issues ?? []).enumerated()), id: \.offset) { _, issue in
                        Text(issue).font(.footnote).foregroundStyle(CompanionTheme.amber)
                    }
                }
                if model.extraction != nil {
                    ForEach(Array(model.dates.enumerated()), id: \.offset) { index, date in
                        PhotoDayReview(model: model, index: index, date: date)
                    }
                    if let problem = model.confirmationProblem {
                        Text(problem).font(.footnote).foregroundStyle(CompanionTheme.amber)
                    }
                    Button("Подтвердить область, даты и проверенные дни") { model.confirm() }
                        .disabled(model.confirmationProblem != nil)
                        .accessibilityIdentifier("confirmPhotoReview")
                }
            } else if model.hasSource && !model.isRecognizing {
                Button("Распознать повторно") { Task { await model.retryRecognition() } }
            }
        }
        .sheet(isPresented: $enlarged) {
            NavigationStack {
                ZoomedPhotoView(model: model)
                    .navigationTitle("Проверь область и столбцы")
                    .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Готово") { enlarged = false } } }
            }
        }
    }
}

private struct GeometryControls: View {
    @ObservedObject var model: PhotoInputModel
    var body: some View {
        DisclosureGroup("Область графика и границы дней") {
            Text("Синие линии должны идти между днями. В области не должно быть чужой строки, системных часов и заголовков. Блок, задетый границей, не будет принят.")
                .font(.footnote).foregroundStyle(.secondary)
            cropSlider("Левая граница", value: model.left, range: 0...(model.right - 0.1), id: "photoLeft", setter: { model.setLeft($0) })
            cropSlider("Правая граница", value: model.right, range: (model.left + 0.1)...1, id: "photoRight", setter: { model.setRight($0) })
            cropSlider("Нижняя граница", value: model.bottom, range: 0...(model.top - 0.05), id: "photoBottom", setter: { model.setBottom($0) })
            cropSlider("Верхняя граница", value: model.top, range: (model.bottom + 0.05)...1, id: "photoTop", setter: { model.setTop($0) })
            ForEach(1...6, id: \.self) { index in
                cropSlider("Между днями \(index) и \(index + 1)", value: model.fractions[index],
                           range: 0...1,
                           id: "photoCut\(index)", setter: { model.setCut(index, $0) })
            }
        }.accessibilityIdentifier("photoGeometry")
    }
    private func cropSlider(_ label: String, value: Double, range: ClosedRange<Double>,
                            id: String, setter: @escaping @MainActor @Sendable (Double) -> Void) -> some View {
        VStack(alignment: .leading) {
            Text(label).font(.caption)
            Slider(value: Binding(get: { value }, set: setter), in: range)
                .accessibilityLabel(label).accessibilityIdentifier(id)
        }
    }
}

private struct AnnotationReview: View {
    @ObservedObject var model: PhotoInputModel
    var body: some View {
        let actionToken = model.actionToken
        if !model.unknownLabels.isEmpty {
            DisclosureGroup("Подписи требуют решения (\(model.unknownLabels.count))") {
                Text("Исключай только показанные подписи, которые не обозначают отдельную смену. Неполное время таким способом скрыть нельзя.")
                    .font(.footnote)
                ForEach(model.unknownLabels) { item in
                    Toggle(isOn: Binding(get: { model.ignored.contains(item.observationIndex) },
                        set: { model.ignoreLabel(item.id, ignored: $0, token: actionToken) })) {
                        Text(item.originalText)
                    }
                }
                let displayedIDs = Set(model.unknownLabels.map(\.id))
                Button("Проверил показанные подписи: это не смены") { model.ignoreDisplayedLabels(displayedIDs, token: actionToken) }
            }
        }
    }
}

private struct PhotoDayReview: View {
    @ObservedObject var model: PhotoInputModel
    let index: Int
    let date: String
    private var row: ShiftDraft? { model.rows.first { $0.date == date } }
    var body: some View {
        let selectionID = model.selectionID
        let snapshot = model.daySnapshot(date)
        VStack(alignment: .leading, spacing: 8) {
            Text(date).font(.headline)
            if model.isSelectedMonth(date) {
                if let row {
                    TextField("Начало HH:mm", text: Binding(get: { row.start }, set: { model.editTime(date: date, selectionID: selectionID, start: $0) }))
                        .keyboardType(.numbersAndPunctuation).accessibilityIdentifier("photoStart_\(date)")
                    TextField("Конец HH:mm", text: Binding(get: { row.end }, set: { model.editTime(date: date, selectionID: selectionID, end: $0) }))
                        .keyboardType(.numbersAndPunctuation).accessibilityIdentifier("photoEnd_\(date)")
                    Toggle("Конец на следующий день", isOn: Binding(get: { row.endsNextDay },
                        set: { model.editTime(date: date, selectionID: selectionID, nextDay: $0) }))
                    Button("Убрать строку: это не моя смена", role: .destructive) {
                        model.removeDayRow(snapshot)
                    }
                } else { Text("Диапазон не подтверждён. Это ещё не означает отсутствие смены.").font(.caption) }
                HStack {
                    Button(row == nil ? "Ввести смену" : "Смена проверена") { model.setDay(snapshot, .shift) }
                        .accessibilityIdentifier("reviewShift_\(date)")
                    Button("Смены нет") { model.setDay(snapshot, .noShift) }
                        .accessibilityIdentifier("reviewNoShift_\(date)")
                }
                .buttonStyle(.bordered)
                let state = model.states[index]
                Label(state == .unreviewed ? "День не проверен" : (state == .shift ? "Подтверждена смена" : "Подтверждено отсутствие смены"),
                      systemImage: state == .unreviewed ? "circle" : "checkmark.circle")
                    .font(.caption).foregroundStyle(state == .unreviewed ? Color.secondary : CompanionTheme.forest)
            } else { Text("Вне выбранного месяца, не добавляется.").font(.caption).foregroundStyle(.secondary) }
        }.padding(.vertical, 6)
    }
}

private struct PhotoGridOverlay: View {
    let image: UIImage
    let region: NormalizedGridRegion
    let boundaries: [Double]
    var body: some View {
        Image(uiImage: image).resizable().aspectRatio(contentMode: .fit)
            .overlay {
                GeometryReader { geometry in
                    let width = geometry.size.width
                    let height = geometry.size.height
                    Path { path in
                        let rect = CGRect(x: region.x * width, y: (1 - region.y - region.height) * height,
                                          width: region.width * width, height: region.height * height)
                        path.addRect(rect)
                        for cut in boundaries.dropFirst().dropLast() {
                            path.move(to: CGPoint(x: cut * width, y: rect.minY))
                            path.addLine(to: CGPoint(x: cut * width, y: rect.maxY))
                        }
                    }.stroke(.blue, lineWidth: 1.5)
                }
            }
    }
}

private struct ZoomedPhotoView: View {
    @ObservedObject var model: PhotoInputModel
    @State private var zoom = 1.0
    var body: some View {
        VStack {
            GeometryReader { geometry in
                ScrollView([.horizontal, .vertical]) {
                    if let jpeg = model.preview, let image = UIImage(data: jpeg) {
                        PhotoGridOverlay(image: image, region: model.region, boundaries: model.boundaries)
                            .frame(width: geometry.size.width * zoom)
                    }
                }
            }
            HStack { Text("Масштаб"); Slider(value: $zoom, in: 1...4) }.padding(.horizontal)
            ScrollView { GeometryControls(model: model).padding() }.frame(maxHeight: 220)
        }.background(CompanionTheme.paper)
    }
}

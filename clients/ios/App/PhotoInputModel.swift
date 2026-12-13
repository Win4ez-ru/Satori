import Combine
import Foundation
import ScheduleDomain

struct PhotoDayReviewSnapshot: Equatable, Sendable {
    let selectionID: UUID
    let date: String
    let rows: [ShiftDraft]
}

/// Owns transient photo proposals and human selection. It never writes Calendar or Core state.
@MainActor final class PhotoInputModel: ObservableObject {
    @Published private(set) var preview: Data?
    @Published private(set) var selectionID = UUID()
    @Published private(set) var status = "Выбери фотографию."
    @Published private(set) var isRecognizing = false
    @Published private(set) var weekStart = ""
    @Published private(set) var left = 0.0
    @Published private(set) var right = 1.0
    @Published private(set) var bottom = 0.0
    @Published private(set) var top = 1.0
    @Published private(set) var fractions = (0...7).map { Double($0) / 7 }
    @Published private(set) var ignored: Set<Int> = []
    @Published private(set) var extraction: ReviewedGridResult?
    @Published private(set) var rows: [ShiftDraft] = []
    @Published private(set) var states = Array(repeating: PhotoColumnDisposition.unreviewed, count: 7)
    @Published private(set) var rotation = PhotoRotation.none
    @Published private(set) var hasSource = false
    @Published private(set) var approvedDraft: ScheduleDraft?
    @Published private(set) var manualTranscription = false
    var onChange: (() -> Void)?
    var onApproved: ((ScheduleDraft) -> Void)?
    private var gate = PhotoReviewGate()
    private var pending: PhotoReviewToken?
    private var data: Data?
    private var observations: [OCRTextObservation] = []
    private var observationSetID = UUID()
    private var month = ExplicitScheduleMonth(year: 2026, month: 11)
    private var zone = "Europe/Moscow"
    private let recognizePhoto: @Sendable (Data, PhotoRotation) async throws -> LocalOCRResult

    init(recognizePhoto: (@Sendable (Data, PhotoRotation) async throws -> LocalOCRResult)? = nil) {
        if let recognizePhoto { self.recognizePhoto = recognizePhoto }
        else {
            let worker = LocalOCR()
            self.recognizePhoto = { try await worker.recognize($0, rotation: $1) }
        }
    }

    var region: NormalizedGridRegion {
        NormalizedGridRegion(x: left, y: bottom, width: right - left, height: top - bottom)
    }
    var boundaries: [Double] { fractions.map { left + $0 * (right - left) } }
    var scope: EditableWeekScope? {
        try? EditableWeekScope.fromExplicitWeekStart(weekStart, sourceID: observationSetID,
                columnBoundaries: boundaries, timeZoneID: zone, ignoredObservationIDs: ignored)
    }
    var dates: [String] { scope?.dates ?? [] }
    var actionToken: PhotoReviewToken? { gate.revisionToken }
    var canAdmit: Bool { hasSource && gate.canAdmit && approvedDraft != nil }
    var unknownLabels: [ReviewedGridCandidate] {
        extraction?.candidates.filter {
            $0.kind == .unknownText && $0.column != nil &&
                [.unrecognized, .ignoredByUser].contains($0.disposition)
        } ?? []
    }
    var confirmationProblem: String? {
        guard hasSource, preview != nil, !isRecognizing else { return "Дождись загрузки фото." }
        guard let scope, extraction != nil else { return "Укажи первый день недели и разбери выбранную область." }
        guard manualTranscription || extraction?.issues.isEmpty == true else { return "Уточни область, разделители и спорные подписи." }
        guard rows.allSatisfy({ scope.dates.contains($0.date) && isSelectedMonth($0.date) }) else {
            return "В строках есть дата вне подтверждаемой недели или месяца."
        }
        guard (try? PhotoReviewCompleteness.validate(dates: scope.dates, states: states,
                                                     year: month.year, month: month.month)) == true else {
            return "Для каждого дня выбранного месяца явно отметь: смена проверена или смены нет."
        }
        for (index, date) in scope.dates.enumerated() where isSelectedMonth(date) {
            let count = rows.filter { $0.date == date }.count
            if states[index] == .shift && count != 1 { return "Для дня со сменой нужна ровно одна заполненная строка." }
            if states[index] == .noShift && count != 0 { return "В дне без смены осталась строка времени. Проверь её по фото." }
        }
        do { _ = try ScheduleValidator.resolve(currentDraft); return nil }
        catch { return (error as? ScheduleError)?.message ?? "Исправь даты и время перед подтверждением." }
    }
    private var currentDraft: ScheduleDraft {
        ScheduleDraft(year: month.year, month: month.month, timeZoneID: zone, shifts: rows, datedPlan: true)
    }

    func beginSource() {
        _ = gate.beginSource()
        hasSource = true
        pending = nil
        isRecognizing = false
        data = nil
        observations = []
        observationSetID = UUID()
        selectionID = UUID()
        preview = nil
        rotation = .none
        weekStart = ""
        left = 0; right = 1; bottom = 0; top = 1
        fractions = (0...7).map { Double($0) / 7 }
        ignored = []
        extraction = nil
        rows = []
        states = Array(repeating: .unreviewed, count: 7)
        approvedDraft = nil
        manualTranscription = false
        status = "Загружаю выбранное фото."
        notify()
    }

    func discardSource() {
        gate.discardSource()
        hasSource = false
        pending = nil
        isRecognizing = false
        data = nil; preview = nil; observations = []; extraction = nil; rows = []
        ignored = []; approvedDraft = nil
        notify()
    }

    func cancelWork() {
        guard hasSource else { return }
        invalidate(clearExtraction: false)
    }

    func updateScope(year: Int, month: Int, timeZoneID: String) {
        let changed = self.month != ExplicitScheduleMonth(year: year, month: month) || zone != timeZoneID
        self.month = ExplicitScheduleMonth(year: year, month: month)
        zone = timeZoneID
        if changed, hasSource { invalidate(clearExtraction: true) }
    }

    func recognize(_ input: Data) async {
        if !hasSource { beginSource() }
        guard input.count <= PhotoVisionPipeline.maximumInputBytes else {
            data = nil
            status = "Фото превышает 16 МБ. Выбери меньший файл."
            invalidate(clearExtraction: true)
            return
        }
        data = input
        await recognizeStoredPhoto()
    }

    func rotate() async {
        guard data != nil, !isRecognizing else { return }
        rotation = PhotoRotation(rawValue: (rotation.rawValue + 1) % 4) ?? .none
        left = 0; right = 1; bottom = 0; top = 1
        fractions = (0...7).map { Double($0) / 7 }
        ignored = []
        invalidate(clearExtraction: true)
        await recognizeStoredPhoto()
    }

    private func recognizeStoredPhoto() async {
        guard let data else { return }
        invalidate(clearExtraction: true)
        guard let token = gate.revisionToken else { return }
        observations = []
        observationSetID = UUID()
        ignored = []
        preview = nil
        pending = token
        isRecognizing = true
        status = "Распознаю локально. Поворот выбран тобой, даты не исправляются автоматически."
        notify()
        do {
            let result = try await recognizePhoto(data, rotation)
            guard pending == token, gate.acceptOCR(token) else { return }
            pending = nil
            isRecognizing = false
            observationSetID = UUID()
            ignored = []
            observations = result.observations
            preview = result.previewJPEG
            status = "Проверь ориентацию. Выдели только нужный график и явно укажи первый день недели."
            notify()
        } catch {
            guard pending == token, gate.acceptOCR(token) else { return }
            pending = nil
            isRecognizing = false
            observationSetID = UUID()
            observations = []
            ignored = []
            if let visionError = error as? PhotoVisionError, let jpeg = visionError.previewJPEG {
                preview = jpeg
                status = "Автораспознавание не дало текста. Проверь поворот; после выбора области и дат можно заполнить дни вручную."
            } else if let localError = error as? LocalOCRError, case .busy = localError {
                status = "Предыдущее распознавание ещё завершается. Чуть позже нажми «Распознать повторно»."
            } else {
                preview = nil
                status = "Фото не принято. Проверь формат и размер (до 16 МБ и 50 Мп) или выбери другой файл."
            }
            notify()
        }
    }

    func setWeekStart(_ value: String) { weekStart = value; invalidate(clearExtraction: true) }
    func setLeft(_ value: Double) { left = min(max(0, value), right - 0.1); invalidate(clearExtraction: true) }
    func setRight(_ value: Double) { right = max(min(1, value), left + 0.1); invalidate(clearExtraction: true) }
    func setBottom(_ value: Double) { bottom = min(max(0, value), top - 0.05); invalidate(clearExtraction: true) }
    func setTop(_ value: Double) { top = max(min(1, value), bottom + 0.05); invalidate(clearExtraction: true) }
    func setCut(_ index: Int, _ value: Double) {
        guard (1...6).contains(index) else { return }
        fractions[index] = min(max(value, fractions[index - 1] + 0.01), fractions[index + 1] - 0.01)
        invalidate(clearExtraction: true)
    }

    func parseSelection() {
        guard let scope, !isRecognizing else { status = "Нужна полная дата первого дня недели."; notify(); return }
        invalidate(clearExtraction: false)
        manualTranscription = false
        let result = ReviewedGridParser.parse(observations, scope: scope, region: region, month: month)
        extraction = result
        rows = result.draft.shifts
        status = "Найдено строк времени: \(rows.count). Пустая колонка ещё не означает выходной: проверь все дни ниже."
        notify()
    }

    func startManualTranscription() {
        guard let scope, preview != nil, !isRecognizing else {
            status = "Сначала загрузи фото и укажи полный первый день недели."; notify(); return
        }
        invalidate(clearExtraction: true)
        extraction = ReviewedGridParser.parse(observations, scope: scope, region: region, month: month)
        manualTranscription = true
        rows = []
        status = "Ручной ввод: OCR не используется как подтверждение. Заполни каждый день выбранного месяца по фото."
        notify()
    }

    func retryRecognition() async {
        guard !isRecognizing else { return }
        await recognizeStoredPhoto()
    }

    func ignoreLabel(_ id: String, ignored value: Bool, token: PhotoReviewToken?) {
        guard !manualTranscription, token == gate.revisionToken,
              let item = unknownLabels.first(where: { $0.id == id }) else {
            status = "Список подписей изменился. Проверь текущий выбор."; notify(); return
        }
        let index = item.observationIndex
        if value { ignored.insert(index) } else { ignored.remove(index) }
        parseSelection()
    }

    func ignoreDisplayedLabels(_ displayedIDs: Set<String>, token: PhotoReviewToken?) {
        guard !manualTranscription, token == gate.revisionToken, !displayedIDs.isEmpty,
              displayedIDs == Set(unknownLabels.map(\.id)) else {
            status = "Показанные подписи устарели. Проверь текущий список."; notify(); return
        }
        ignored.formUnion(unknownLabels.map(\.observationIndex))
        parseSelection()
    }

    func daySnapshot(_ date: String) -> PhotoDayReviewSnapshot {
        PhotoDayReviewSnapshot(selectionID: selectionID, date: date, rows: rows.filter { $0.date == date })
    }

    func setDay(_ snapshot: PhotoDayReviewSnapshot, _ state: PhotoColumnDisposition) {
        let date = snapshot.date
        guard snapshot == daySnapshot(date), let index = dates.firstIndex(of: date), isSelectedMonth(date) else { return }
        invalidate(clearExtraction: false, clearStates: false)
        if state == .shift, !rows.contains(where: { $0.date == date }) {
            rows.append(ShiftDraft(date: date, start: "", end: ""))
            states[index] = .unreviewed
            status = "Сначала введи время этой смены, затем отметь день проверенным."
        } else { states[index] = state }
        notify()
    }

    func editTime(date: String, selectionID expected: UUID, start: String? = nil, end: String? = nil, nextDay: Bool? = nil) {
        guard selectionID == expected, let index = rows.firstIndex(where: { $0.date == date }) else { return }
        invalidate(clearExtraction: false, clearStates: false)
        if let start { rows[index].start = start; rows[index].startOffsetSeconds = nil; rows[index].startSecond = 0 }
        if let end { rows[index].end = end; rows[index].endOffsetSeconds = nil; rows[index].endSecond = 0 }
        if let nextDay { rows[index].endsNextDay = nextDay }
        if let day = dates.firstIndex(of: date) { states[day] = .unreviewed }
        notify()
    }

    func removeDayRow(_ snapshot: PhotoDayReviewSnapshot) {
        let date = snapshot.date
        guard snapshot == daySnapshot(date), let index = dates.firstIndex(of: date), isSelectedMonth(date) else { return }
        invalidate(clearExtraction: false, clearStates: false)
        rows.removeAll { $0.date == date }
        states[index] = .noShift
        status = "Строка черновика убрана по твоему решению. Проверь остальные дни; исходный OCR сохранён отдельно."
        notify()
    }

    func replacePublishedRows(_ values: [ShiftDraft]) {
        guard hasSource else { return }
        rows = values
        invalidate(clearExtraction: false)
    }

    func confirm() {
        guard confirmationProblem == nil, let scope, let token = gate.revisionToken else {
            status = confirmationProblem ?? "Проверь выбранный график."; notify(); return
        }
        do {
            let confirmation = try scope.confirmColumns(in: region, month: month)
            let result = ReviewedGridParser.parse(observations, scope: scope, region: region,
                                                   month: month, confirmation: confirmation)
            guard result.columnsConfirmed, (manualTranscription || result.issues.isEmpty),
                  gate.confirmSelection(token) else { status = "Выбор изменился. Проверь область заново."; notify(); return }
            approvedDraft = currentDraft
            status = "Область, семь дат и все дни выбранного месяца подтверждены. Проверь итоговый список перед календарём."
            onApproved?(currentDraft)
            notify()
        } catch { status = "Не удалось подтвердить область и даты. Проверь разделители и все дни."; notify() }
    }

    func isSelectedMonth(_ date: String) -> Bool {
        date.hasPrefix(String(format: "%04d-%02d-", month.year, month.month))
    }

    private func invalidate(clearExtraction: Bool, clearStates: Bool = true) {
        if approvedDraft != nil { status = "Выбор изменён. Подтверди область, даты и дни заново." }
        _ = gate.invalidateSelection()
        pending = nil
        isRecognizing = false
        approvedDraft = nil
        if clearExtraction { extraction = nil; rows = []; ignored = []; selectionID = UUID() }
        if clearExtraction { manualTranscription = false }
        if clearStates { states = Array(repeating: .unreviewed, count: 7) }
        notify()
    }
    private func notify() { onChange?() }
}

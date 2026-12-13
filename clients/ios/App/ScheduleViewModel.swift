import Combine
import Foundation
import ScheduleDomain

@MainActor final class ScheduleViewModel: ObservableObject {
    @Published var year = "2026" { didSet { calendar.invalidatePreview(); updatePhotoScope() } }
    @Published var month = "11" { didSet { calendar.invalidatePreview(); updatePhotoScope() } }
    @Published var timeZoneID = "Europe/Moscow" { didSet { calendar.invalidatePreview(); updatePhotoScope() } }
    @Published var datedPlan = false { didSet { calendar.invalidatePreview() } }
    @Published var sourceText = "" { didSet { calendar.invalidatePreview(); parsedSource = false } }
    @Published var legendText = "" { didSet { calendar.invalidatePreview(); parsedSource = false } }
    @Published var shifts: [ShiftDraft] = [] { didSet {
        calendar.invalidatePreview()
        if photoInput.hasSource && !publishingPhoto { photoInput.replacePublishedRows(shifts) }
    } }
    @Published private(set) var issues: [String] = []
    @Published private(set) var sourceStatus = "Фото и распознанный текст обрабатываются только на iPhone."
    @Published private(set) var recognizing = false
    @Published private(set) var parsedSource = true
    let calendar: CalendarCoordinator
    let photoInput = PhotoInputModel()
    private var publishingPhoto = false
    private var loadingPhoto = false
    private var sourceGeneration = 0
    private var sourceFailed = false
    private var ambiguousGridText: String?

    init(calendar: CalendarCoordinator? = nil) {
        self.calendar = calendar ?? CalendarCoordinator()
        photoInput.onChange = { [weak self] in
            if let self {
                self.recognizing = self.loadingPhoto || self.photoInput.isRecognizing
                if self.photoInput.hasSource { self.sourceStatus = self.photoInput.status }
            }
            self?.calendar.invalidatePreview()
            self?.objectWillChange.send()
        }
        photoInput.onApproved = { [weak self] in self?.applyPhotoDraft($0) }
    }

    private func updatePhotoScope() {
        photoInput.updateScope(year: Int(year) ?? 0, month: Int(month) ?? 0, timeZoneID: timeZoneID)
    }

    private func applyPhotoDraft(_ value: ScheduleDraft) {
        publishingPhoto = true
        defer { publishingPhoto = false }
        datedPlan = true
        shifts = value.shifts
        sourceText = ""
        issues = []
        parsedSource = true
        sourceFailed = false
        ambiguousGridText = nil
        sourceStatus = "Фото проверено человеком. Итоговый список ещё требует отдельного подтверждения календаря."
    }

    func prepareImport() {
        guard isReady else { calendar.invalidatePreview(); return }
        calendar.prepare(draft)
    }

    var draft: ScheduleDraft {
        ScheduleDraft(year: Int(year) ?? 0, month: Int(month) ?? 0,
                      timeZoneID: timeZoneID, shifts: shifts, datedPlan: datedPlan)
    }
    var validationMessage: String? {
        if recognizing || photoInput.isRecognizing { return "Дождись распознавания." }
        if photoInput.hasSource && !photoInput.canAdmit {
            return "Проверь область, семь дат и каждый день в разделе фотографии."
        }
        if sourceFailed { return "Загрузи источник заново или начни чистый черновик." }
        if !sourceText.isEmpty && !parsedSource { return "Текст изменён: нажми «Разобрать строки»." }
        if !issues.isEmpty { return "Исправь все неразобранные строки и снова разбери текст." }
        if let selectedYear = Int(year), let selectedMonth = Int(month),
           shifts.contains(where: { !$0.date.hasPrefix(String(format: "%04d-%02d-", selectedYear, selectedMonth)) }) {
            return "В списке есть смены вне выбранного месяца. Убери их перед добавлением."
        }
        do { _ = try ScheduleValidator.resolve(draft); return nil }
        catch { return "Проверь месяц, год, часовой пояс, даты и время. Смены не должны пересекаться; переход через полночь отмечается отдельно." }
    }
    var isReady: Bool { validationMessage == nil }

    func cancelSourceWork() {
        sourceGeneration += 1
        loadingPhoto = false
        recognizing = false
        photoInput.cancelWork()
        calendar.invalidatePreview()
    }

    func beginPhotoLoad() -> Int {
        cancelSourceWork()
        loadingPhoto = true
        recognizing = true
        shifts = []
        issues = []
        sourceText = ""
        sourceFailed = false
        photoInput.beginSource()
        updatePhotoScope()
        sourceStatus = "Распознаю фото локально…"
        return sourceGeneration
    }

    func recognize(_ data: Data, ticket: Int? = nil) async {
        let token = ticket ?? beginPhotoLoad()
        guard token == sourceGeneration else { return }
        loadingPhoto = false
        await photoInput.recognize(data)
        guard token == sourceGeneration else { return }
        sourceStatus = photoInput.status
        recognizing = false
    }

    func photoLoadFailed(ticket: Int) {
        guard ticket == sourceGeneration else { return }
        cancelSourceWork()
        shifts = []
        sourceFailed = true
        sourceStatus = "Фото не загружено. Выбери доступный на iPhone файл не больше 16 МБ и попробуй снова."
    }

    func parseText() {
        guard !photoInput.hasSource else {
            sourceStatus = "Для фото используй проверку области и дней; ручной текст начинается с нового черновика."
            return
        }
        calendar.invalidatePreview()
        if let ambiguousGridText, sourceText == ambiguousGridText {
            sourceStatus = "Автопривязка неоднозначна. Сначала исправь или убери спорные строки по исходному фото."
            return
        }
        do {
            let legend = try parseLegend()
            let result = ScheduleParser.parseText(sourceText, year: Int(year) ?? 0,
                                                  month: Int(month) ?? 0, timeZoneID: timeZoneID,
                                                  legend: legend, datedPlan: datedPlan)
            shifts = result.draft.shifts
            datedPlan = result.draft.datedPlan
            issues = result.unresolvedIssues
            parsedSource = true
            sourceFailed = false
            ambiguousGridText = nil
            sourceStatus = "Разобрано смен: \(shifts.count). Проверь каждую по исходному фото."
        } catch {
            issues = ["Легенда: каждая строка должна иметь вид Д=09:00-18:00 или Н=20:00-08:00 +1. Коды не должны повторяться."]
            parsedSource = false
        }
    }

    private func parseLegend() throws -> [String: ShiftLegend] {
        var result: [String: ShiftLegend] = [:]
        for raw in legendText.split(whereSeparator: \.isNewline) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            guard !line.isEmpty else { continue }
            let parts = line.components(separatedBy: "=")
            guard parts.count == 2 else { throw CalendarFailure.changed }
            let key = parts[0].trimmingCharacters(in: .whitespaces)
            var value = parts[1].trimmingCharacters(in: .whitespaces)
            let overnight = value.hasSuffix("+1")
            if overnight { value = String(value.dropLast(2)).trimmingCharacters(in: .whitespaces) }
            let times = value.components(separatedBy: "-")
            guard !key.isEmpty, key.count <= 16, result[key] == nil, times.count == 2 else {
                throw CalendarFailure.changed
            }
            result[key] = ShiftLegend(start: times[0].trimmingCharacters(in: .whitespaces),
                                      end: times[1].trimmingCharacters(in: .whitespaces),
                                      endsNextDay: overnight)
        }
        return result
    }

    func importFile(_ url: URL) {
        photoInput.discardSource()
        cancelSourceWork()
        shifts = []
        issues = []
        sourceText = ""
        sourceFailed = true
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        do {
            let handle = try FileHandle(forReadingFrom: url)
            defer { try? handle.close() }
            guard let data = try handle.read(upToCount: 262_145), data.count <= 262_144 else {
                throw CalendarFailure.tooMany
            }
            let imported: ScheduleDraft
            if url.pathExtension.lowercased() == "json" { imported = try ScheduleParser.parseJSON(data) }
            else if url.pathExtension.lowercased() == "ics", let text = String(data: data, encoding: .utf8) {
                imported = try ScheduleParser.parseICS(text, timeZoneID: timeZoneID)
            } else { throw CalendarFailure.changed }
            if Int(year) == nil || Int(month) == nil {
                year = String(imported.year)
                month = String(imported.month)
            }
            timeZoneID = imported.timeZoneID
            datedPlan = imported.datedPlan
            shifts = imported.shifts
            parsedSource = true
            sourceFailed = false
            ambiguousGridText = nil
            sourceStatus = "Файл загружен локально. Проверь все даты и время перед добавлением."
        } catch { sourceStatus = "Файл не принят. Нужен строгий JSON v1 или поддерживаемый ICS до 256 КБ; формат описан в README." }
    }

    func newDraft() {
        photoInput.discardSource()
        cancelSourceWork()
        sourceText = ""
        legendText = ""
        year = "2026"
        month = "11"
        timeZoneID = "Europe/Moscow"
        datedPlan = false
        shifts = []
        issues = []
        parsedSource = true
        sourceFailed = false
        ambiguousGridText = nil
        sourceStatus = "Новый пустой черновик. Укажи месяц, год и часовой пояс."
    }

    func addShift() {
        guard let year = Int(year), let month = Int(month), (1...12).contains(month),
              (2000...2100).contains(year), shifts.count < 100 else { return }
        shifts.append(ShiftDraft(date: String(format: "%04d-%02d-01", year, month), start: "", end: "",
                                 endsNextDay: false, title: "Работа"))
    }
}

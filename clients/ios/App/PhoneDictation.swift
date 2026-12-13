import AVFAudio
import Combine
import Foundation
import Speech

/// Explicit press/release, on-device recognition only. No recording file or automatic Send.
@MainActor final class PhoneDictation: ObservableObject {
    @Published private(set) var capturing = false
    @Published private(set) var preparing = false
    @Published private(set) var recognizing = false
    @Published private(set) var status = "Удерживай микрофон, затем проверь текст"
    @Published private(set) var partial = ""
    private var generation = 0
    private var held = false
    private var audioActivated = false
    private var engine: AVAudioEngine?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var recognition: SFSpeechRecognitionTask?
    private var deadline: Task<Void, Never>?
    private var finish: ((String) -> Void)?

    func start(completion: @escaping (String) -> Void) {
        guard !capturing, !preparing, !recognizing else { return }
        cancel(); held = true; preparing = true; generation += 1
        let epoch = generation; finish = completion
        Task {
            let speech = await withCheckedContinuation { continuation in
                SFSpeechRecognizer.requestAuthorization { continuation.resume(returning: $0 == .authorized) }
            }
            guard generation == epoch, held else { return }
            guard speech else { preparing = false; status = "Разреши распознавание речи в настройках iPhone."; return }
            guard let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "ru_RU")),
                  recognizer.isAvailable, recognizer.supportsOnDeviceRecognition else {
                preparing = false; status = "Локальное русское распознавание сейчас недоступно на этом iPhone. Можно ввести текст."; return
            }
            let microphone = await AVAudioApplication.requestRecordPermission()
            guard generation == epoch, held else { return }
            guard microphone else { preparing = false; status = "Разреши микрофон в настройках iPhone."; return }
            do {
                let audio = AVAudioSession.sharedInstance()
                try audio.setCategory(.record, mode: .measurement, options: [.duckOthers])
                try audio.setActive(true)
                audioActivated = true
                let engine = AVAudioEngine()
                let request = SFSpeechAudioBufferRecognitionRequest()
                request.requiresOnDeviceRecognition = true; request.shouldReportPartialResults = true
                let input = engine.inputNode, format = input.outputFormat(forBus: 0)
                guard format.sampleRate > 0, format.channelCount > 0 else { throw MobileClientError.response }
                input.installTap(onBus: 0, bufferSize: 1_024, format: format) { buffer, _ in request.append(buffer) }
                self.engine = engine; self.request = request
                recognition = recognizer.recognitionTask(with: request) { [weak owner = self] result, error in
                    Task { @MainActor in
                        guard let self = owner, self.generation == epoch else { return }
                        if let result { self.partial = result.bestTranscription.formattedString }
                        if result?.isFinal == true {
                            let text = self.partial; let callback = self.finish
                            self.cancel(); self.status = "Проверь распознанный текст и нажми отправку."
                            if !text.isEmpty { callback?(text) }
                        } else if error != nil {
                            self.cancel(); self.status = "Распознавание не завершено. Попробуй ещё раз или введи текст."
                        }
                    }
                }
                engine.prepare(); try engine.start()
                preparing = false; capturing = true; status = "Слушаю · отпусти для распознавания"
                deadline = Task { try? await Task.sleep(for: .seconds(30)); if !Task.isCancelled, generation == epoch { stop() } }
            } catch { cancel(); status = "Микрофон недоступен. Проверь разрешение и другие приложения." }
        }
    }

    func stop() {
        held = false
        if preparing { cancel(); return }
        guard capturing else { return }
        engine?.stop(); engine?.inputNode.removeTap(onBus: 0); engine = nil
        request?.endAudio(); capturing = false; recognizing = true; status = "Распознаю локально…"
        deactivateAudio()
        deadline?.cancel(); let epoch = generation
        deadline = Task {
            try? await Task.sleep(for: .seconds(10))
            if !Task.isCancelled, generation == epoch { cancel(); status = "Распознавание не завершилось. Текст не отправлен." }
        }
    }

    func cancel() {
        generation += 1; held = false; preparing = false; capturing = false; recognizing = false
        deadline?.cancel(); deadline = nil
        if let engine { engine.stop(); engine.inputNode.removeTap(onBus: 0) }
        engine = nil; recognition?.cancel(); recognition = nil
        request?.endAudio(); request = nil; finish = nil; partial = ""
        deactivateAudio()
        status = "Удерживай микрофон, затем проверь текст"
    }

    private func deactivateAudio() {
        guard audioActivated else { return }; audioActivated = false
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }
}

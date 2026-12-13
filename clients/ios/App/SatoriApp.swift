import SwiftUI

@main
struct SatoriApp: App {
    @StateObject private var model = ScheduleViewModel()
    @StateObject private var companion = MobileCompanionModel.application()
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            rootView
                .onChange(of: scenePhase) { _, phase in
                    if phase != .active { model.calendar.dismissPreview() }
                    if phase == .background { model.cancelSourceWork() }
                }
        }
    }

    @ViewBuilder private var rootView: some View {
        #if DEBUG
        if ProcessInfo.processInfo.arguments.contains("--schedule-ui-test") {
            ContentView(model: model)
        } else {
            DailyRootView(model: companion, schedule: model)
        }
        #else
        DailyRootView(model: companion, schedule: model)
        #endif
    }
}

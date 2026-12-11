// RunLogApp.swift — app entry point.

import SwiftUI

@main
struct RunLogApp: App {
    @StateObject private var settings: Settings
    @StateObject private var recorder: RunRecorder
    @StateObject private var ble: BLEManager
    @StateObject private var uploader: Uploader
    @Environment(\.scenePhase) private var phase

    init() {
        let s = Settings()
        let r = RunRecorder()
        _settings = StateObject(wrappedValue: s)
        _recorder = StateObject(wrappedValue: r)
        _ble = StateObject(wrappedValue: BLEManager(recorder: r))
        _uploader = StateObject(wrappedValue: Uploader(settings: s, recorder: r))
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(settings)
                .environmentObject(recorder)
                .environmentObject(ble)
                .environmentObject(uploader)
        }
        .onChange(of: phase) { _, newPhase in
            if newPhase == .active && !recorder.isRecording {
                Task { await uploader.uploadPending() }
            }
        }
    }
}

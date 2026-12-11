// GuidedFlows.swift — "Identify sensors" (left/right, thigh/calf from heel kicks)
// and the Start sequence (stand still to calibrate, jump to sync, then run).

import SwiftUI
import AVFoundation

private let speech = AVSpeechSynthesizer()

@MainActor
private func say(_ text: String) {
    let u = AVSpeechUtterance(string: text)
    u.rate = 0.5
    speech.stopSpeaking(at: .immediate)
    speech.speak(u)
    UIImpactFeedbackGenerator(style: .heavy).impactOccurred()
}

// MARK: - Identify sensors

struct IdentifyView: View {
    @EnvironmentObject var ble: BLEManager
    @Environment(\.dismiss) var dismiss

    enum Phase: Equatable { case intro, countdown(String, Int), capture(String, Double), result, failed(String) }
    @State private var phase: Phase = .intro
    @State private var assign: [UUID: String] = [:]          // node id -> location
    @State private var unsure: Set<String> = []                // sides where thigh/calf was a close call
    @State private var task: Task<Void, Never>?

    var body: some View {
        NavigationStack {
            VStack(spacing: 24) {
                switch phase {
                case .intro:
                    Text("Put all sensors on and switch them on. Stand next to something you can hold for balance.")
                        .multilineTextAlignment(.center)
                    Text("\(ble.nodes.filter { $0.connected }.count) sensor(s) connected").foregroundStyle(.secondary)
                    Text("You'll kick each heel back toward your butt 5 times: left leg first, then right. The phone tells you when.")
                        .font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.center)
                    Button("Start") { run() }.buttonStyle(.borderedProminent)
                case .countdown(let side, let n):
                    Text(side == "L" ? "LEFT leg" : "RIGHT leg").font(.largeTitle.bold())
                    Text("Stand on your \(side == "L" ? "right" : "left") foot").font(.title3)
                    Text("\(n)").font(.system(size: 96, weight: .bold, design: .rounded))
                case .capture(let side, let p):
                    Text("Kick your \(side == "L" ? "LEFT" : "RIGHT") heel back").font(.title.bold()).multilineTextAlignment(.center)
                    Text("5 times, big kicks").font(.title3)
                    ProgressView(value: p).padding(.horizontal, 40)
                case .result:
                    resultList
                case .failed(let msg):
                    Text(msg).multilineTextAlignment(.center)
                    Button("Try again") { run() }.buttonStyle(.borderedProminent)
                }
            }
            .padding(24)
            .navigationTitle("Identify sensors")
            .toolbar { Button("Cancel") { task?.cancel(); dismiss() } }
        }
        .onDisappear { task?.cancel() }
    }

    private var resultList: some View {
        VStack(spacing: 16) {
            List {
                ForEach(ble.nodes.filter { assign[$0.id] != nil }) { n in
                    HStack {
                        Text(n.name)
                        Spacer()
                        Text(pretty(assign[n.id] ?? "")).bold()
                    }
                }
                ForEach(["L", "R"], id: \.self) { side in
                    if unsure.contains(side) || assign.values.filter({ $0.hasPrefix(side + "-") }).count == 1 {
                        Button("Swap thigh / calf on the \(side == "L" ? "left" : "right")") { swap(side) }
                    }
                }
            }
            .frame(minHeight: 260)
            if !unsure.isEmpty {
                Text("Thigh and calf moved by similar amounts on one side; check those two.")
                    .font(.footnote).foregroundStyle(.secondary)
            }
            HStack {
                Button("Try again") { run() }
                Spacer()
                Button("Save") {
                    for n in ble.nodes { if let loc = assign[n.id] { ble.setLocation(loc, for: n) } }
                    dismiss()
                }.buttonStyle(.borderedProminent)
            }
        }
    }

    private func pretty(_ loc: String) -> String {
        let side = loc.hasPrefix("L-") ? "Left" : "Right"
        return side + " " + (loc.hasSuffix("shank") ? "calf" : "thigh")
    }

    private func swap(_ side: String) {
        for (id, loc) in assign where loc.hasPrefix(side + "-") {
            assign[id] = loc.hasSuffix("thigh") ? "\(side)-shank" : "\(side)-thigh"
        }
    }

    private func run() {
        task?.cancel()
        assign = [:]; unsure = []
        task = Task {
            for side in ["L", "R"] {
                for n in stride(from: 3, through: 1, by: -1) {
                    phase = .countdown(side, n)
                    if n == 3 { say("\(side == "L" ? "Left" : "Right") leg. Stand on your \(side == "L" ? "right" : "left") foot.") }
                    try? await Task.sleep(for: .seconds(1))
                    if Task.isCancelled { return }
                }
                say("Kick your \(side == "L" ? "left" : "right") heel back. Five times.")
                ble.resetMotion()
                let total = 6.0
                for i in 0..<60 {
                    phase = .capture(side, Double(i) / 60)
                    try? await Task.sleep(for: .seconds(total / 60))
                    if Task.isCancelled { return }
                }
                // nodes not yet assigned that moved clearly
                let rms = ble.motionRMS().filter { assign[$0.0.id] == nil }
                let top = rms.map(\.1).max() ?? 0
                let moved = rms.filter { $0.1 >= 80 && $0.1 >= 0.3 * top }.sorted { $0.1 > $1.1 }
                if moved.isEmpty {
                    say("No sensor moved.")
                    phase = .failed("No sensor on your \(side == "L" ? "left" : "right") leg moved enough. Kick bigger, and check the sensors are connected.")
                    return
                }
                if moved.count > 2 {
                    phase = .failed("More than two sensors moved when you kicked your \(side == "L" ? "left" : "right") leg. Keep the other leg still and try again.")
                    return
                }
                if moved.count == 2 {
                    assign[moved[0].0.id] = "\(side)-shank"      // the calf rotates more in a heel kick
                    assign[moved[1].0.id] = "\(side)-thigh"
                    if moved[0].1 < 1.25 * moved[1].1 { unsure.insert(side) }
                } else {
                    assign[moved[0].0.id] = "\(side)-thigh"
                }
            }
            say("Done. Check the result and tap save.")
            phase = .result
        }
    }
}

// MARK: - Start sequence

struct StartFlowView: View {
    let keepRaw: Bool
    @EnvironmentObject var ble: BLEManager
    @EnvironmentObject var recorder: RunRecorder
    @Environment(\.dismiss) var dismiss

    enum Phase: Equatable { case ready, still(Int), jump, done }
    @State private var phase: Phase = .ready
    @State private var moved = false
    @State private var landed: Set<UUID> = []
    @State private var task: Task<Void, Never>?

    var body: some View {
        NavigationStack {
            VStack(spacing: 24) {
                switch phase {
                case .ready:
                    let nodes = ble.nodes.filter { $0.connected }
                    Text("\(nodes.count) sensor(s) ready").font(.title2.bold())
                    ForEach(nodes) { n in Text("\(n.name): \(n.location)").foregroundStyle(n.location == "unset" ? .red : .primary) }
                    if nodes.contains(where: { $0.location == "unset" }) {
                        Text("Some sensors have no location. Cancel and use Identify sensors first.").font(.footnote).foregroundStyle(.red)
                    }
                    Text("Next: stand still with straight legs for 10 seconds, then jump once.").multilineTextAlignment(.center)
                    Button("Begin") { begin() }.buttonStyle(.borderedProminent).disabled(nodes.isEmpty)
                case .still(let n):
                    Text("Stand still").font(.largeTitle.bold())
                    Text("Legs straight, feet together").font(.title3)
                    Text("\(n)").font(.system(size: 96, weight: .bold, design: .rounded))
                    if moved { Text("Movement detected: hold still").foregroundStyle(.orange) }
                case .jump:
                    Text("Jump once").font(.largeTitle.bold())
                    Text("Both feet, then land and stay still").font(.title3)
                    Text("\(landed.count) of \(ble.nodes.filter { $0.connected }.count) sensors felt it")
                    Button("Skip") { finish() }
                case .done:
                    Image(systemName: "figure.run").font(.system(size: 72))
                    Text("Recording. Go run!").font(.largeTitle.bold())
                }
            }
            .padding(24)
            .navigationTitle("Start run")
            .toolbar {
                if phase == .ready { Button("Cancel") { dismiss() } }
            }
        }
        .interactiveDismissDisabled(phase != .ready && phase != .done)
        .onDisappear { task?.cancel() }
    }

    private func begin() {
        recorder.start(keepRaw: keepRaw, startSamples: ble.liveSamples())   // recording starts now: calibration + jump are in the data
        task = Task {
            say("Stand still with straight legs.")
            var n = 10
            while n > 0 {
                ble.resetMotion()
                phase = .still(n)
                try? await Task.sleep(for: .seconds(1))
                if Task.isCancelled { return }
                let still = ble.motionRMS().allSatisfy { $0.1 < 15 }
                moved = !still
                n = still ? n - 1 : 10                      // restart the count if anyone moved
            }
            say("Jump once with both feet.")
            phase = .jump
            ble.resetMotion()
            let ids = Set(ble.nodes.filter { $0.connected }.map(\.id))
            for _ in 0..<150 {                               // up to 15 s
                try? await Task.sleep(for: .milliseconds(100))
                if Task.isCancelled { return }
                landed = Set(ble.nodes.filter { ids.contains($0.id) && $0.maxAccel > 2.5 }.map(\.id))
                if landed == ids { break }
            }
            try? await Task.sleep(for: .seconds(1))
            finish()
        }
    }

    private func finish() {
        task?.cancel()
        say("Recording. Go run.")
        phase = .done
        Task {
            try? await Task.sleep(for: .seconds(2))
            dismiss()
        }
    }
}

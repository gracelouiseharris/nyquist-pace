// ContentView.swift — Start/Stop, node status, location tags, run list, settings.

import SwiftUI

let kLocations = ["L-thigh", "R-thigh", "L-ankle", "R-ankle", "L-wrist", "R-wrist",
                  "L-hamstring", "R-hamstring", "L-shank", "R-shank", "other"]

struct ContentView: View {
    @EnvironmentObject var ble: BLEManager
    @EnvironmentObject var recorder: RunRecorder
    @EnvironmentObject var uploader: Uploader
    @State private var showSettings = false
    @State private var showIdentify = false

    var body: some View {
        NavigationStack {
            List {
                Section { RunControl() }
                Section("Sensors") {
                    if ble.nodes.isEmpty {
                        Text(ble.bluetoothOn ? "Searching… switch a sensor on." : "Turn Bluetooth on.")
                            .foregroundStyle(.secondary)
                    }
                    ForEach(ble.nodes) { NodeRow(node: $0) }
                    if ble.nodes.contains(where: { $0.connected }) && !recorder.isRecording {
                        Button {
                            showIdentify = true
                        } label: {
                            Label("Identify sensors (left / right, thigh / calf)", systemImage: "figure.walk.motion")
                        }
                    }
                }
                Section {
                    ForEach(recorder.runs) { RunRow(run: $0) }
                        .onDelete { idx in idx.map { recorder.runs[$0].id }.forEach(recorder.delete) }
                    Button(uploader.busy ? "Uploading…" : "Upload now") {
                        Task { await uploader.uploadPending() }
                    }
                    .disabled(uploader.busy || recorder.isRecording)
                    if !uploader.status.isEmpty {
                        Text(uploader.status).font(.footnote).foregroundStyle(.secondary)
                    }
                } header: { Text("Runs") }
            }
            .navigationTitle("RunLog")
            .toolbar {
                Button { showSettings = true } label: { Image(systemName: "gearshape") }
            }
            .sheet(isPresented: $showSettings) { SettingsView() }
            .sheet(isPresented: $showIdentify) { IdentifyView() }
        }
    }
}

struct RunControl: View {
    @EnvironmentObject var ble: BLEManager
    @EnvironmentObject var recorder: RunRecorder
    @EnvironmentObject var uploader: Uploader
    @AppStorage("keepRawNext") private var keepRaw = false
    @State private var showStart = false

    var body: some View {
        VStack(spacing: 12) {
            if let start = recorder.runStart {
                TimelineView(.periodic(from: .now, by: 1)) { ctx in
                    Text(Duration.seconds(ctx.date.timeIntervalSince(start)).formatted(.time(pattern: .hourMinuteSecond)))
                        .font(.system(size: 48, weight: .semibold, design: .rounded).monospacedDigit())
                }
                Text("Recording · the phone can be locked").font(.footnote).foregroundStyle(.secondary)
            }
            Button {
                if recorder.isRecording {
                    var locs: [String: String] = [:]
                    for n in ble.nodes { locs[n.name] = n.location }
                    recorder.stop(locations: locs)
                    Task { await uploader.uploadPending() }
                } else {
                    showStart = true
                }
            } label: {
                Text(recorder.isRecording ? "Stop run" : "Start run")
                    .font(.title3.weight(.semibold))
                    .frame(maxWidth: .infinity, minHeight: 44)
            }
            .buttonStyle(.borderedProminent)
            .tint(recorder.isRecording ? .red : .green)
            .sheet(isPresented: $showStart) { StartFlowView(keepRaw: keepRaw) }
            if !recorder.isRecording {
                Toggle("Keep raw data (research run)", isOn: $keepRaw)
                    .font(.footnote)
                Text(keepRaw ? "Raw sensor data is kept on the phone and in the cloud."
                             : "Raw data is deleted 14 days after upload; per-minute metrics are kept.")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 6)
    }
}

struct NodeRow: View {
    @EnvironmentObject var ble: BLEManager
    @ObservedObject var node: Node

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Circle().fill(node.connected ? .green : .gray).frame(width: 10, height: 10)
                Text(node.name).font(.headline)
                Spacer()
                Menu(node.location) {
                    ForEach(kLocations, id: \.self) { loc in
                        Button(loc) { ble.setLocation(loc, for: node) }
                    }
                }
            }
            HStack(spacing: 14) {
                Label(String(format: "%.2f V", Double(node.battMv) / 1000), systemImage: "battery.75")
                Label("\(Int(node.packetsPerSec)) pkt/s", systemImage: "dot.radiowaves.left.and.right")
                if node.connected {
                    Label(String(format: "%.0f s behind", node.backlogSeconds), systemImage: "tray.and.arrow.up")
                }
            }
            .font(.caption).foregroundStyle(.secondary)
        }
        .swipeActions { Button("Forget", role: .destructive) { ble.forget(node) } }
    }
}

struct RunRow: View {
    let run: RunInfo
    var body: some View {
        HStack {
            VStack(alignment: .leading) {
                Text(run.startDate.formatted(date: .abbreviated, time: .shortened))
                Text("\(Duration.seconds(run.duration).formatted(.time(pattern: .hourMinute))) · " +
                     run.nodes.map(\.location).joined(separator: ", "))
                    .font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if run.keepRaw == true {
                Image(systemName: "archivebox").foregroundStyle(.secondary)
            }
            Image(systemName: run.uploaded ? "checkmark.icloud" : "icloud.and.arrow.up")
                .foregroundStyle(run.uploaded ? .green : .secondary)
        }
    }
}

struct SettingsView: View {
    @EnvironmentObject var settings: Settings
    @Environment(\.dismiss) var dismiss

    var body: some View {
        NavigationStack {
            Form {
                Section("Supabase project") {
                    TextField("Project URL (https://xxxx.supabase.co)", text: $settings.supabaseURL)
                        .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
                    TextField("anon public key", text: $settings.anonKey)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                }
                Section("Uploader account") {
                    TextField("Email", text: $settings.email)
                        .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.emailAddress)
                    SecureField("Password", text: $settings.password)
                }
                Section {
                    Toggle("Upload on Wi-Fi only", isOn: $settings.wifiOnly)
                }
            }
            .navigationTitle("Settings")
            .toolbar { Button("Done") { dismiss() } }
        }
    }
}

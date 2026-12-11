// RunRecorder.swift — writes one file per node per run, in order and without duplicates,
// and tells BLEManager what to ACK.
//
// Run folder: Documents/Runs/<runId>/
//   <node name>.rlog   64-byte header, then 136-byte entries:
//                      f64 phone receive time (unix s) + the node's 128-byte record
//   run.json           manifest (written at Stop): start, end, nodes + locations

import Foundation
import Combine

enum AcceptResult { case saved, duplicate, gap, notRecording }

struct NodeFileInfo: Codable, Hashable {
    var name: String
    var location: String
    var file: String
    var records: Int
}

struct RunInfo: Codable, Identifiable, Hashable {
    var id: String
    var start: Double
    var end: Double?
    var nodes: [NodeFileInfo]
    var uploaded: Bool = false
    /// Research run: never delete its raw sensor files (phone or cloud).
    var keepRaw: Bool? = nil

    var startDate: Date { Date(timeIntervalSince1970: start) }
    var duration: TimeInterval { (end ?? Date().timeIntervalSince1970) - start }
}

final class NodeWriter {
    static let headerBytes = 64
    static let entryBytes = 136

    let name: String
    var location: String
    let url: URL
    private let handle: FileHandle
    private var buffer = Data()
    var session: UInt16?
    var expected: UInt32 = 0
    var records = 0

    init(name: String, location: String, dir: URL, runStart: Double) throws {
        self.name = name
        self.location = location
        url = dir.appendingPathComponent("\(name).rlog")
        let fm = FileManager.default
        if fm.fileExists(atPath: url.path) {          // resuming after iOS relaunched the app
            handle = try FileHandle(forWritingTo: url)
            let size = try handle.seekToEnd()
            records = max(0, (Int(size) - Self.headerBytes) / Self.entryBytes)
        } else {
            var h = Data("RLOG".utf8)
            h.append(contentsOf: withUnsafeBytes(of: UInt16(1).littleEndian, Array.init))
            h.append(contentsOf: withUnsafeBytes(of: UInt16(Self.headerBytes).littleEndian, Array.init))
            h.append(contentsOf: withUnsafeBytes(of: runStart.bitPattern.littleEndian, Array.init))
            h.append(Self.fixed(name, 16))
            h.append(Self.fixed(location, 16))
            h.append(Data(count: Self.headerBytes - h.count))
            fm.createFile(atPath: url.path, contents: h)
            handle = try FileHandle(forWritingTo: url)
            _ = try handle.seekToEnd()
        }
    }

    static func fixed(_ s: String, _ n: Int) -> Data {
        var d = Data(s.utf8.prefix(n - 1))
        d.append(Data(count: n - d.count))
        return d
    }

    func append(_ record: Data, time: Double) {
        buffer.append(contentsOf: withUnsafeBytes(of: time.bitPattern.littleEndian, Array.init))
        buffer.append(record)
        records += 1
        if buffer.count >= 40 * Self.entryBytes { flush() }
    }

    func flush() {
        guard !buffer.isEmpty else { return }
        try? handle.write(contentsOf: buffer)
        buffer.removeAll(keepingCapacity: true)
    }

    func close() { flush(); try? handle.close() }
}

@MainActor
final class RunRecorder: ObservableObject {
    @Published private(set) var activeRunId: String?
    @Published private(set) var runStart: Date?
    private var keepRawActive = false
    /// Per node: first sample that belongs to this run (data the node logged before Start is skipped).
    private var startSample: [UUID: UInt32] = [:]
    @Published private(set) var runs: [RunInfo] = []

    private var writers: [UUID: NodeWriter] = [:]
    private let activeKey = "activeRun"

    static var runsDir: URL {
        let d = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Runs", isDirectory: true)
        try? FileManager.default.createDirectory(at: d, withIntermediateDirectories: true)
        return d
    }

    init() { loadRuns() }

    var isRecording: Bool { activeRunId != nil }

    func start(keepRaw: Bool = false, startSamples: [UUID: UInt32] = [:]) {
        guard activeRunId == nil else { return }
        keepRawActive = keepRaw
        startSample = startSamples
        let now = Date()
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmmss"
        f.locale = Locale(identifier: "en_US_POSIX")
        let id = f.string(from: now)
        try? FileManager.default.createDirectory(at: Self.runsDir.appendingPathComponent(id),
                                                 withIntermediateDirectories: true)
        activeRunId = id
        runStart = now
        UserDefaults.standard.set([id, now.timeIntervalSince1970, keepRaw] as [Any], forKey: activeKey)
    }

    /// Stops the run and writes run.json. Returns the run id.
    @discardableResult
    func stop(locations: [String: String]) -> String? {
        guard let id = activeRunId, let start = runStart else { return nil }
        var nodes: [NodeFileInfo] = []
        for w in writers.values {
            w.close()
            let loc = locations[w.name] ?? w.location
            nodes.append(NodeFileInfo(name: w.name, location: loc, file: w.url.lastPathComponent, records: w.records))
        }
        let info = RunInfo(id: id, start: start.timeIntervalSince1970, end: Date().timeIntervalSince1970,
                           nodes: nodes.sorted { $0.location < $1.location }, keepRaw: keepRawActive)
        save(info)
        writers.removeAll()
        startSample.removeAll()
        activeRunId = nil
        runStart = nil
        UserDefaults.standard.removeObject(forKey: activeKey)
        loadRuns()
        return id
    }

    /// If iOS terminated and relaunched the app in the background mid-run, keep recording.
    func resumeIfNeeded() {
        guard activeRunId == nil, let a = UserDefaults.standard.array(forKey: activeKey),
              a.count >= 2, let id = a[0] as? String, let t = a[1] as? Double else { return }
        activeRunId = id
        keepRawActive = a.count >= 3 ? (a[2] as? Bool ?? false) : false
        runStart = Date(timeIntervalSince1970: t)
    }

    func accept(record: Data, from node: Node, at time: Double) -> AcceptResult {
        guard record.count == 128, let id = activeRunId, let start = runStart else { return .notRecording }
        let first = record.u32(0)
        let session = record.u16(4)
        if let s0 = startSample[node.id], writers[node.id] == nil, first < s0 {
            return .duplicate                    // logged before Start: not part of this run
        }

        let w: NodeWriter
        if let existing = writers[node.id] {
            w = existing
        } else {
            guard let nw = try? NodeWriter(name: node.name, location: node.location,
                                           dir: Self.runsDir.appendingPathComponent(id),
                                           runStart: start.timeIntervalSince1970) else { return .notRecording }
            writers[node.id] = nw
            w = nw
        }
        w.location = node.location

        if w.session != session {           // first record, or the node rebooted (new session)
            w.session = session
            w.expected = first
        }
        if first == w.expected {
            w.append(record, time: time)
            w.expected = first &+ UInt32(kSamplesPerRecord)
            return .saved
        }
        return first < w.expected ? .duplicate : .gap
    }

    /// What to ACK: everything before `nextSample` in `session` is safely in a file.
    func ackPoint(for id: UUID, session: UInt16) -> (session: UInt16, nextSample: UInt32)? {
        if let w = writers[id], let s = w.session {
            w.flush()
            return (s, w.expected)
        }
        // Nothing saved yet: tell the node everything before Start is done, so it skips its backlog.
        if activeRunId != nil, let s0 = startSample[id], session != 0 {
            return (session, s0)
        }
        return nil
    }

    // MARK: - run list

    func loadRuns() {
        let fm = FileManager.default
        let dirs = (try? fm.contentsOfDirectory(at: Self.runsDir, includingPropertiesForKeys: nil)) ?? []
        runs = dirs.compactMap { d in
            guard let data = try? Data(contentsOf: d.appendingPathComponent("run.json")) else { return nil }
            return try? JSONDecoder().decode(RunInfo.self, from: data)
        }.sorted { $0.start > $1.start }
    }

    func save(_ info: RunInfo) {
        let url = Self.runsDir.appendingPathComponent(info.id).appendingPathComponent("run.json")
        if let d = try? JSONEncoder().encode(info) { try? d.write(to: url) }
    }

    func markUploaded(_ id: String) {
        guard var r = runs.first(where: { $0.id == id }) else { return }
        r.uploaded = true
        save(r)
        loadRuns()
    }

    /// Free phone storage: delete raw sensor files of uploaded runs older than `days`,
    /// unless the run was recorded with "Keep raw data". run.json stays, so the run is still listed.
    func pruneLocal(days: Double = 14) {
        let fm = FileManager.default
        let cutoff = Date().timeIntervalSince1970 - days * 86400
        for r in runs where r.uploaded && r.keepRaw != true && r.start < cutoff {
            let dir = Self.runsDir.appendingPathComponent(r.id)
            for f in (try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
            where f.pathExtension == "rlog" {
                try? fm.removeItem(at: f)
            }
        }
    }

    func delete(_ id: String) {
        try? FileManager.default.removeItem(at: Self.runsDir.appendingPathComponent(id))
        loadRuns()
    }
}

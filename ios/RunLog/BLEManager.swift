// BLEManager.swift — finds every IMU node, keeps them connected (also while the phone is
// locked), passes data records to the RunRecorder and sends ACKs back to the nodes.

@preconcurrency import CoreBluetooth
import Foundation
import Combine

enum NodeUUID {
    static let service  = CBUUID(string: "A3C80100-5B6E-4F6A-9D2E-0C1F2E3D4C5B")
    static let data     = CBUUID(string: "A3C80101-5B6E-4F6A-9D2E-0C1F2E3D4C5B")
    static let ctrl     = CBUUID(string: "A3C80102-5B6E-4F6A-9D2E-0C1F2E3D4C5B")
    static let status   = CBUUID(string: "A3C80103-5B6E-4F6A-9D2E-0C1F2E3D4C5B")
    static let location = CBUUID(string: "A3C80104-5B6E-4F6A-9D2E-0C1F2E3D4C5B")
}

let kSampleRate = 104.0          // node ODR (Hz); the pipeline estimates the true rate per node
let kSamplesPerRecord = 10

@MainActor
final class Node: ObservableObject, Identifiable {
    let id: UUID
    let peripheral: CBPeripheral
    @Published var name: String
    @Published var location = "?"
    @Published var connected = false
    @Published var battMv = 0
    @Published var session = 0
    @Published var nodeRecords = 0     // records the node has logged this session
    @Published var nodeAcked = 0       // records the node knows the phone has saved
    @Published var packetsPerSec = 0.0
    var packetCount = 0
    // live motion for the "identify sensors" flow
    var statusRecords = 0
    var statusTime = Date.distantPast
    var motionSum = 0.0
    var motionCount = 0
    var maxAccel = 0.0          // g, live records since reset (jump detection)
    var dataChar: CBCharacteristic?
    var ctrlChar: CBCharacteristic?
    var locChar: CBCharacteristic?

    init(peripheral: CBPeripheral) {
        self.id = peripheral.identifier
        self.peripheral = peripheral
        self.name = peripheral.name ?? "IMU"
    }

    /// Seconds of data waiting on the node (not yet confirmed saved on the phone).
    var backlogSeconds: Double {
        Double(max(0, nodeRecords - nodeAcked) * kSamplesPerRecord) / kSampleRate
    }
}

@MainActor
final class BLEManager: NSObject, ObservableObject {
    @Published var nodes: [Node] = []
    @Published var bluetoothOn = false

    let recorder: RunRecorder
    private var central: CBCentralManager!
    private var timer: Timer?
    private let knownKey = "knownNodeIDs"

    init(recorder: RunRecorder) {
        self.recorder = recorder
        super.init()
        central = CBCentralManager(delegate: self, queue: nil, options: [
            CBCentralManagerOptionRestoreIdentifierKey: "runlog-central",
            CBCentralManagerOptionShowPowerAlertKey: true,
        ])
        timer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
    }

    // MARK: - public

    func setLocation(_ loc: String, for node: Node) {
        guard let c = node.locChar, let d = loc.prefix(15).data(using: .utf8) else { return }
        node.peripheral.writeValue(d, for: c, type: .withResponse)
        node.location = loc
    }

    /// Ask every connected node to resend everything the phone hasn't saved yet
    /// (on Start: pulls in the data logged since the node was switched on, up to ~26 min).
    func rewindAll() {
        for n in nodes where n.connected { requestRewind(n) }
    }

    func forget(_ node: Node) {
        central.cancelPeripheralConnection(node.peripheral)
        nodes.removeAll { $0.id == node.id }
        saveKnown()
    }

    // MARK: - internals

    private func node(for p: CBPeripheral) -> Node? { nodes.first { $0.id == p.identifier } }

    private func adopt(_ p: CBPeripheral) -> Node {
        if let n = node(for: p) { return n }
        let n = Node(peripheral: p)
        p.delegate = self
        nodes.append(n)
        saveKnown()
        return n
    }

    private func saveKnown() {
        UserDefaults.standard.set(nodes.map { $0.id.uuidString }, forKey: knownKey)
    }

    private func startScanning() {
        guard central.state == .poweredOn else { return }
        let ids = (UserDefaults.standard.stringArray(forKey: knownKey) ?? []).compactMap(UUID.init)
        for p in central.retrievePeripherals(withIdentifiers: ids) {
            let n = adopt(p)
            if !n.connected { central.connect(p) }
        }
        central.scanForPeripherals(withServices: [NodeUUID.service], options: nil)
    }

    /// Once a second: ACK what has been saved, update rates.
    private func tick() {
        for n in nodes {
            n.packetsPerSec = Double(n.packetCount); n.packetCount = 0
            guard n.connected, let c = n.ctrlChar,
                  let ack = recorder.ackPoint(for: n.id, session: UInt16(truncatingIfNeeded: n.session)) else { continue }
            var b = Data([0x01])
            b.append(contentsOf: withUnsafeBytes(of: ack.session.littleEndian, Array.init))
            b.append(contentsOf: withUnsafeBytes(of: ack.nextSample.littleEndian, Array.init))
            n.peripheral.writeValue(b, for: c, type: .withoutResponse)
        }
    }

    func requestRewind(_ n: Node) {
        guard let c = n.ctrlChar else { return }
        n.peripheral.writeValue(Data([0x02]), for: c, type: .withoutResponse)
    }

    fileprivate func handleData(_ data: Data, from n: Node) {
        n.packetCount += 1
        accumulateMotion(data, for: n)
        let result = recorder.accept(record: data, from: n, at: Date().timeIntervalSince1970)
        if result == .gap { requestRewind(n) }
    }

    /// Adds gyro energy from records that are live (not catch-up data), for sensor identification.
    private func accumulateMotion(_ d: Data, for n: Node) {
        guard d.count == 128, n.statusTime != .distantPast else { return }
        let liveRec = Double(n.statusRecords) + Date().timeIntervalSince(n.statusTime) * kSampleRate / Double(kSamplesPerRecord)
        guard Double(d.u32(0)) / Double(kSamplesPerRecord) > liveRec - 40 else { return }   // within ~4 s of now
        for j in 0..<kSamplesPerRecord {
            var e = 0.0, a = 0.0
            for c in 0..<3 {
                let v = Double(Int16(bitPattern: d.u16(8 + j * 12 + c * 2))) * 0.070
                e += v * v
                let g = Double(Int16(bitPattern: d.u16(8 + j * 12 + 6 + c * 2))) * 0.000488
                a += g * g
            }
            n.motionSum += e
            n.motionCount += 1
            n.maxAccel = max(n.maxAccel, sqrt(a))
        }
    }

    func resetMotion() { for n in nodes { n.motionSum = 0; n.motionCount = 0; n.maxAccel = 0 } }

    /// The record index each connected node is at right now (from its last status + elapsed time).
    func liveSamples() -> [UUID: UInt32] {
        var out: [UUID: UInt32] = [:]
        for n in nodes where n.connected && n.statusTime != .distantPast {
            let rec = Double(n.statusRecords) + Date().timeIntervalSince(n.statusTime) * kSampleRate / Double(kSamplesPerRecord)
            out[n.id] = UInt32(max(0, rec - 2)) * UInt32(kSamplesPerRecord)   // 2 records of margin
        }
        return out
    }

    /// RMS gyro magnitude (deg/s) since the last reset, per connected node.
    func motionRMS() -> [(Node, Double)] {
        nodes.filter { $0.connected }.map { ($0, $0.motionCount > 0 ? sqrt($0.motionSum / Double($0.motionCount)) : 0) }
    }

    fileprivate func handleStatus(_ d: Data, for n: Node) {
        guard d.count >= 14 else { return }
        n.session = Int(d.u16(0))
        n.nodeRecords = Int(d.u32(2))
        n.statusRecords = n.nodeRecords
        n.statusTime = Date()
        n.nodeAcked = Int(d.u32(6))
        n.battMv = Int(d.u16(10))
    }
}

// MARK: - CBCentralManagerDelegate

extension BLEManager: CBCentralManagerDelegate {
    nonisolated func centralManagerDidUpdateState(_ central: CBCentralManager) {
        MainActor.assumeIsolated {
            bluetoothOn = central.state == .poweredOn
            startScanning()
        }
    }

    nonisolated func centralManager(_ central: CBCentralManager, willRestoreState dict: [String: Any]) {
        MainActor.assumeIsolated {
            let ps = dict[CBCentralManagerRestoredStatePeripheralsKey] as? [CBPeripheral] ?? []
            for p in ps { _ = adopt(p) }
            recorder.resumeIfNeeded()
        }
    }

    nonisolated func centralManager(_ central: CBCentralManager, didDiscover p: CBPeripheral,
                                    advertisementData: [String: Any], rssi RSSI: NSNumber) {
        MainActor.assumeIsolated {
            let n = adopt(p)
            if !n.connected && p.state == .disconnected { central.connect(p) }
        }
    }

    nonisolated func centralManager(_ central: CBCentralManager, didConnect p: CBPeripheral) {
        MainActor.assumeIsolated {
            let n = adopt(p)
            n.connected = true
            if let name = p.name { n.name = name }
            p.discoverServices([NodeUUID.service])
        }
    }

    nonisolated func centralManager(_ central: CBCentralManager, didDisconnectPeripheral p: CBPeripheral, error: Error?) {
        MainActor.assumeIsolated {
            node(for: p)?.connected = false
            central.connect(p)       // pending connect never times out: reconnects when back in range
        }
    }

    nonisolated func centralManager(_ central: CBCentralManager, didFailToConnect p: CBPeripheral, error: Error?) {
        MainActor.assumeIsolated { central.connect(p) }
    }
}

// MARK: - CBPeripheralDelegate

extension BLEManager: CBPeripheralDelegate {
    nonisolated func peripheral(_ p: CBPeripheral, didDiscoverServices error: Error?) {
        MainActor.assumeIsolated {
            for s in p.services ?? [] where s.uuid == NodeUUID.service {
                p.discoverCharacteristics([NodeUUID.data, NodeUUID.ctrl, NodeUUID.status, NodeUUID.location], for: s)
            }
        }
    }

    nonisolated func peripheral(_ p: CBPeripheral, didDiscoverCharacteristicsFor s: CBService, error: Error?) {
        MainActor.assumeIsolated {
            guard let n = node(for: p) else { return }
            for c in s.characteristics ?? [] {
                switch c.uuid {
                case NodeUUID.data:     n.dataChar = c; p.setNotifyValue(true, for: c)
                case NodeUUID.status:   p.setNotifyValue(true, for: c); p.readValue(for: c)
                case NodeUUID.ctrl:     n.ctrlChar = c
                case NodeUUID.location: n.locChar = c; p.readValue(for: c)
                default: break
                }
            }
        }
    }

    nonisolated func peripheral(_ p: CBPeripheral, didUpdateValueFor c: CBCharacteristic, error: Error?) {
        MainActor.assumeIsolated {
            guard let n = node(for: p), let v = c.value else { return }
            switch c.uuid {
            case NodeUUID.data:     handleData(v, from: n)
            case NodeUUID.status:   handleStatus(v, for: n)
            case NodeUUID.location:
                n.location = String(decoding: v.prefix { $0 != 0 }, as: UTF8.self)
            default: break
            }
        }
    }
}

// MARK: - little-endian helpers

extension Data {
    func u16(_ o: Int) -> UInt16 {
        let i = startIndex + o
        return UInt16(self[i]) | UInt16(self[i + 1]) << 8
    }
    func u32(_ o: Int) -> UInt32 {
        let i = startIndex + o
        return UInt32(self[i]) | UInt32(self[i + 1]) << 8 | UInt32(self[i + 2]) << 16 | UInt32(self[i + 3]) << 24
    }
}

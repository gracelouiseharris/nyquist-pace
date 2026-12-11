// Uploader.swift — compresses finished runs and uploads them to a private Supabase Storage
// bucket ("raw"). Runs stay on the phone until the upload succeeds; failed uploads retry
// the next time the app opens or you tap "Upload now".

import Foundation
import Combine
import Security

@MainActor
final class Settings: ObservableObject {
    @Published var supabaseURL: String { didSet { UserDefaults.standard.set(supabaseURL, forKey: "sbURL") } }
    @Published var anonKey: String     { didSet { UserDefaults.standard.set(anonKey, forKey: "sbAnon") } }
    @Published var email: String       { didSet { UserDefaults.standard.set(email, forKey: "sbEmail") } }
    @Published var password: String    { didSet { Keychain.set(password, for: "sbPassword") } }
    @Published var wifiOnly: Bool      { didSet { UserDefaults.standard.set(wifiOnly, forKey: "wifiOnly") } }

    init() {
        let u = UserDefaults.standard
        supabaseURL = u.string(forKey: "sbURL") ?? ""
        anonKey = u.string(forKey: "sbAnon") ?? ""
        email = u.string(forKey: "sbEmail") ?? ""
        password = Keychain.get("sbPassword") ?? ""
        wifiOnly = u.object(forKey: "wifiOnly") as? Bool ?? true
    }

    var isConfigured: Bool { !supabaseURL.isEmpty && !anonKey.isEmpty && !email.isEmpty && !password.isEmpty }
}

enum Keychain {
    static func set(_ value: String, for key: String) {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrAccount as String: key]
        SecItemDelete(q as CFDictionary)
        var add = q
        add[kSecValueData as String] = Data(value.utf8)
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlock
        SecItemAdd(add as CFDictionary, nil)
    }
    static func get(_ key: String) -> String? {
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrAccount as String: key,
                                kSecReturnData as String: true, kSecMatchLimit as String: kSecMatchLimitOne]
        var out: AnyObject?
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data else { return nil }
        return String(decoding: d, as: UTF8.self)
    }
}

struct UploadError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

@MainActor
final class Uploader: ObservableObject {
    @Published var status = ""
    @Published var busy = false

    let settings: Settings
    let recorder: RunRecorder

    init(settings: Settings, recorder: RunRecorder) {
        self.settings = settings
        self.recorder = recorder
    }

    func uploadPending() async {
        guard !busy else { return }
        guard settings.isConfigured else { status = "Add your Supabase details in Settings"; return }
        let pending = recorder.runs.filter { !$0.uploaded && $0.end != nil }
        guard !pending.isEmpty else { status = "All runs uploaded"; recorder.pruneLocal(); return }
        busy = true
        defer { busy = false }
        do {
            let token = try await signIn()
            for run in pending {
                status = "Uploading \(run.id)…"
                let dir = RunRecorder.runsDir.appendingPathComponent(run.id)
                for n in run.nodes {
                    let raw = try Data(contentsOf: dir.appendingPathComponent(n.file))
                    let z = try (raw as NSData).compressed(using: .zlib) as Data   // raw DEFLATE
                    try await put(z, path: "\(run.id)/\(n.file).z", token: token, type: "application/octet-stream")
                }
                let manifest = try Data(contentsOf: dir.appendingPathComponent("run.json"))
                // Manifest last: the pipeline only processes runs whose run.json exists.
                try await put(manifest, path: "\(run.id)/run.json", token: token, type: "application/json")
                recorder.markUploaded(run.id)
            }
            status = "Uploaded \(pending.count) run(s)"
            recorder.pruneLocal()
        } catch {
            status = "Upload failed: \(error.localizedDescription)"
        }
    }

    private func session() -> URLSession {
        let c = URLSessionConfiguration.default
        c.allowsCellularAccess = !settings.wifiOnly
        c.timeoutIntervalForRequest = 120
        return URLSession(configuration: c)
    }

    /// Project URL reduced to scheme + host, so a pasted ".../rest/v1/" or trailing slash doesn't matter.
    private func base() throws -> URL {
        var raw = settings.supabaseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !raw.contains("://") { raw = "https://" + raw }
        guard let host = URL(string: raw)?.host, host.contains(".") else {
            throw UploadError(message: "Bad Supabase URL — use https://<project>.supabase.co")
        }
        return URL(string: "https://\(host)")!
    }

    private var apiKey: String { settings.anonKey.trimmingCharacters(in: .whitespacesAndNewlines) }

    private func signIn() async throws -> String {
        var req = URLRequest(url: try base().appendingPathComponent("auth/v1/token"))
        req.url = URL(string: req.url!.absoluteString + "?grant_type=password")
        req.httpMethod = "POST"
        req.setValue(apiKey, forHTTPHeaderField: "apikey")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: [
            "email": settings.email.trimmingCharacters(in: .whitespacesAndNewlines), "password": settings.password])
        let (data, resp) = try await session().data(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200,
              let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let token = obj["access_token"] as? String else {
            throw UploadError(message: "Sign-in failed: \(String(decoding: data.prefix(200), as: UTF8.self))")
        }
        return token
    }

    private func put(_ body: Data, path: String, token: String, type: String) async throws {
        var req = URLRequest(url: try base().appendingPathComponent("storage/v1/object/raw/\(path)"))
        req.httpMethod = "POST"
        req.setValue(apiKey, forHTTPHeaderField: "apikey")
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue(type, forHTTPHeaderField: "Content-Type")
        req.setValue("true", forHTTPHeaderField: "x-upsert")
        let (data, resp) = try await session().upload(for: req, from: body)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(code) else {
            throw UploadError(message: "HTTP \(code) for \(path): \(String(decoding: data.prefix(200), as: UTF8.self))")
        }
    }
}

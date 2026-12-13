import CryptoKit
import Foundation
import MobileDomain
import Network
import Security

enum MobileClientError: Error, Equatable { case connection, response, certificate, storage, expired, clientIdentity }

enum MobileCertificatePolicy {
    static func accepts(_ trust: SecTrust, endpoint: PairedEndpoint, date: Date = Date()) -> Bool {
        guard SecTrustSetNetworkFetchAllowed(trust, false) == errSecSuccess,
              let certificates = SecTrustCopyCertificateChain(trust) as? [SecCertificate],
              let leaf = certificates.first else { return false }
        let digest = SHA256.hash(data: SecCertificateCopyData(leaf) as Data).map { String(format: "%02x", $0) }.joined()
        return digest == endpoint.fingerprint
            && SecTrustSetAnchorCertificates(trust, [leaf] as CFArray) == errSecSuccess
            && SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess
            && SecTrustSetPolicies(trust, SecPolicyCreateSSL(true, endpoint.host as CFString)) == errSecSuccess
            && SecTrustSetVerifyDate(trust, date as CFDate) == errSecSuccess
            && SecTrustEvaluateWithError(trust, nil)
    }
}

/// Installed through the owner's Mac. The encrypted import is device-only after activation.
struct MobileTLSProfile: Codable {
    let version: Int
    let url: String
    let sha256: String
    let pkcs12: Data

    static func receivedFile() throws -> URL {
        try FileManager.default.url(for: .documentDirectory, in: .userDomainMask,
                                    appropriateFor: nil, create: false)
            .appendingPathComponent("Satori-HTTPS.json")
    }

    func endpoint() throws -> PairedEndpoint {
        let endpoint = try PairedEndpoint(url: url, fingerprint: sha256)
        guard version == 1, endpoint.requiresClientIdentity, !pkcs12.isEmpty,
              pkcs12.count <= 32_768 else { throw MobileClientError.clientIdentity }
        return endpoint
    }

    func identity(password: String) throws -> SecIdentity {
        var items: CFArray?
        var options: [String: Any] = [kSecImportExportPassphrase as String: password]
        if #available(iOS 18.0, macOS 15.0, *) {
            options[kSecImportToMemoryOnly as String] = true
        }
        guard !password.isEmpty,
              SecPKCS12Import(pkcs12 as CFData, options as CFDictionary, &items) == errSecSuccess,
              let item = (items as? [[String: Any]])?.first,
              let value = item[kSecImportItemIdentity as String],
              CFGetTypeID(value as CFTypeRef) == SecIdentityGetTypeID()
        else { throw MobileClientError.clientIdentity }
        return value as! SecIdentity
    }
}

struct MobileTLSStore {
    private struct Record: Codable {
        let profile: MobileTLSProfile
        let password: String
    }

    private var key: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "local.satori.mobile.https.v1",
         kSecAttrAccount as String: "current"]
    }

    func activate(password: String) throws -> PairedEndpoint {
        let file = try MobileTLSProfile.receivedFile()
        let values = try file.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard values.isRegularFile == true, (1...65_536).contains(values.fileSize ?? 0)
        else { throw MobileClientError.clientIdentity }
        let profile = try JSONDecoder().decode(MobileTLSProfile.self, from: Data(contentsOf: file))
        let endpoint = try profile.endpoint()
        _ = try profile.identity(password: password)
        let data = try JSONEncoder().encode(Record(profile: profile, password: password))
        let attributes: [String: Any] = [kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly]
        let status = SecItemAdd(key.merging(attributes) { _, new in new } as CFDictionary, nil)
        if status == errSecDuplicateItem {
            guard SecItemUpdate(key as CFDictionary, attributes as CFDictionary) == errSecSuccess
            else { throw MobileClientError.storage }
        } else if status != errSecSuccess { throw MobileClientError.storage }
        try FileManager.default.removeItem(at: file)
        return endpoint
    }

    private func read() throws -> Record? {
        var query = key
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data, data.count <= 65_536
        else { throw MobileClientError.storage }
        return try JSONDecoder().decode(Record.self, from: data)
    }

    func savedEndpoint() throws -> PairedEndpoint? { try read()?.profile.endpoint() }

    func remove() throws {
        let status = SecItemDelete(key as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw MobileClientError.storage }
        let file = try MobileTLSProfile.receivedFile()
        if FileManager.default.fileExists(atPath: file.path) { try FileManager.default.removeItem(at: file) }
    }

    func identity(for endpoint: PairedEndpoint) throws -> SecIdentity? {
        guard endpoint.requiresClientIdentity else { return nil }
        guard let record = try read(), try record.profile.endpoint() == endpoint
        else { throw MobileClientError.clientIdentity }
        return try record.profile.identity(password: record.password)
    }
}

/// No cookies, shared credentials, redirects or host-independent trust exceptions.
private final class PinnedDelegate: NSObject, URLSessionDelegate, URLSessionTaskDelegate, @unchecked Sendable {
    let endpoint: PairedEndpoint
    private let lock = NSLock()
    private var rejectedValue = false
    var rejectedCertificate: Bool { lock.withLock { rejectedValue } }
    private let clientIdentity: SecIdentity?
    private let requestHost: String
    init(endpoint: PairedEndpoint, clientIdentity: SecIdentity?, route: MobileHTTPSRoute = .direct) {
        self.endpoint = endpoint
        self.clientIdentity = clientIdentity
        requestHost = route.requestHost(endpoint)
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        let space = challenge.protectionSpace
        if space.authenticationMethod == NSURLAuthenticationMethodClientCertificate {
            guard !space.isProxy(), space.host.lowercased() == requestHost.lowercased(),
                  space.port == endpoint.port, let clientIdentity,
                  challenge.previousFailureCount == 0 else {
                completionHandler(.cancelAuthenticationChallenge, nil); return
            }
            completionHandler(.useCredential, URLCredential(identity: clientIdentity, certificates: nil, persistence: .forSession))
            return
        }
        guard !space.isProxy(), space.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              space.host.lowercased() == requestHost.lowercased(), space.port == endpoint.port,
              let trust = space.serverTrust else {
            lock.withLock { rejectedValue = true }
            completionHandler(.cancelAuthenticationChallenge, nil); return
        }
        guard MobileCertificatePolicy.accepts(trust, endpoint: endpoint) else {
            lock.withLock { rejectedValue = true }
            completionHandler(.cancelAuthenticationChallenge, nil); return
        }
        completionHandler(.useCredential, URLCredential(trust: trust))
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        // Credentials never follow a redirect, including redirects to another local host.
        completionHandler(nil)
    }
}

protocol MobileAPIClient: Sendable {
    func fetch<Value: Decodable & Sendable>(_ type: Value.Type, path: String, method: String,
                                            body: Data?, token: String?) async throws -> Value
}
extension MobileAPIClient {
    func call<Value: Decodable & Sendable>(_ type: Value.Type, path: String, method: String = "GET",
                                           body: Data? = nil, token: String? = nil) async throws -> Value {
        try await fetch(type, path: path, method: method, body: body, token: token)
    }
}

enum MobileHTTPSRoute: String {
    case direct, alternate

    // The relay recognizes one reserved name locally. TLS always verifies the enrolled IP.
    func requestHost(_ endpoint: PairedEndpoint) -> String {
        self == .alternate ? "satori.invalid" : endpoint.host
    }

    private static func key(_ endpoint: PairedEndpoint) -> String {
        "satori.https.route.\(endpoint.host).\(endpoint.port).\(endpoint.fingerprint)"
    }

    static func saved(_ endpoint: PairedEndpoint) -> Self? {
        guard endpoint.requiresClientIdentity,
              let value = UserDefaults.standard.string(forKey: key(endpoint)) else { return nil }
        return Self(rawValue: value)
    }

    func remember(_ endpoint: PairedEndpoint) {
        UserDefaults.standard.set(rawValue, forKey: Self.key(endpoint))
    }

    func configure(_ config: URLSessionConfiguration, endpoint: PairedEndpoint) throws {
        guard self == .alternate else { return }
        guard endpoint.requiresClientIdentity, endpoint.port == 443 else { throw MobileClientError.response }
        var proxy = ProxyConfiguration(httpCONNECTProxy: .hostPort(host: NWEndpoint.Host(endpoint.host), port: 8443))
        proxy.allowFailover = false
        proxy.matchDomains = [requestHost(endpoint)]
        config.proxyConfigurations = [proxy]
    }
}

struct MobileAPI: MobileAPIClient {
    let endpoint: PairedEndpoint
    var forcedRoute: MobileHTTPSRoute? = nil

    func fetch<Value: Decodable & Sendable>(_ type: Value.Type, path: String, method: String,
                                            body: Data?, token: String?) async throws -> Value {
        let saved = MobileHTTPSRoute.saved(endpoint)
        let route = forcedRoute ?? saved ?? .direct
        do {
            return try await fetchVia(route, type, path: path, method: method, body: body, token: token)
        } catch let error as URLError {
            guard method == "GET", body == nil, forcedRoute == nil, saved != nil,
                  !Task.isCancelled, [.timedOut, .cannotConnectToHost, .networkConnectionLost].contains(error.code)
            else { throw error }
            let next: MobileHTTPSRoute = route == .direct ? .alternate : .direct
            let result = try await fetchVia(next, type, path: path, method: method, body: nil, token: token)
            try Task.checkCancellation()
            next.remember(endpoint)
            return result
        }
    }

    private func fetchVia<Value: Decodable & Sendable>(_ route: MobileHTTPSRoute, _ type: Value.Type, path: String,
                                                       method: String, body: Data?, token: String?) async throws -> Value {
        guard path.hasPrefix("/v1/"), (body?.count ?? 0) <= 65_536,
              ["GET", "POST"].contains(method), var components = URLComponents(url: endpoint.url, resolvingAgainstBaseURL: false) else {
            throw MobileClientError.response
        }
        let target = path.split(separator: "?", maxSplits: 1, omittingEmptySubsequences: false)
        if route == .alternate { components.host = route.requestHost(endpoint) }
        components.path = String(target[0]); components.percentEncodedQuery = target.count == 2 ? String(target[1]) : nil
        guard let url = components.url, url.host == route.requestHost(endpoint), url.port == endpoint.url.port else { throw MobileClientError.response }
        var request = URLRequest(url: url)
        request.httpMethod = method; request.httpBody = body
        if route == .alternate { request.setValue(endpoint.host, forHTTPHeaderField: "Host") }
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if body != nil { request.setValue("application/json", forHTTPHeaderField: "Content-Type") }
        if let token {
            guard token.unicodeScalars.allSatisfy({ (33...126).contains($0.value) }) else { throw MobileClientError.response }
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        let configuration = URLSessionConfiguration.ephemeral
        try route.configure(configuration, endpoint: endpoint)
        configuration.httpCookieStorage = nil; configuration.urlCredentialStorage = nil
        configuration.urlCache = nil; configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.timeoutIntervalForRequest = 15; configuration.timeoutIntervalForResource = 30
        let delegate = try PinnedDelegate(endpoint: endpoint, clientIdentity: MobileTLSStore().identity(for: endpoint), route: route)
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        let stream: URLSession.AsyncBytes
        let response: URLResponse
        // The streaming task needs its own delegate to receive the TLS challenges.
        do { (stream, response) = try await session.bytes(for: request, delegate: delegate) }
        catch {
            if delegate.rejectedCertificate { throw MobileClientError.certificate }
            throw error
        }
        defer { stream.task.cancel() }
        guard let http = response as? HTTPURLResponse,
              response.url?.host == url.host, (response.url?.port ?? 443) == endpoint.port,
              http.value(forHTTPHeaderField: "Content-Type")?.lowercased().hasPrefix("application/json") == true,
              response.expectedContentLength <= 1_048_576 else { throw MobileClientError.response }
        var data = Data()
        for try await byte in stream {
            try Task.checkCancellation()
            guard data.count < 1_048_576 else { throw MobileClientError.response }
            data.append(byte)
        }
        let envelope = try MobileJSON.decode(MobileEnvelope<Value>.self, from: data)
        if envelope.error?.code == .unauthorized, http.statusCode != 401 { throw MobileClientError.response }
        if !(200..<300).contains(http.statusCode), envelope.ok { throw MobileClientError.response }
        return try envelope.result()
    }

    static func body(_ value: [String: String]) throws -> Data { try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]) }
    static func query(_ value: String) -> String { value.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? "" }
}

/// The sole phone credential record. No account enumeration or shared access group.
struct MobileCredentialStore {
    private let service = "local.satori.mobile.peer.v1"
    private var key: [String: Any] { [kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: service, kSecAttrAccount as String: "current"] }

    func load() throws -> MobilePeer? {
        var query = key; query[kSecReturnData as String] = true; query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = item as? Data, data.count <= 8_192 else { throw MobileClientError.storage }
        let result = try MobileJSON.decode(MobilePeer.self, from: data); try result.validate(); return result
    }

    func save(_ peer: MobilePeer) throws {
        try peer.validate()
        let encoder = JSONEncoder(); encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(peer)
        var attributes = key
        attributes[kSecValueData as String] = data
        attributes[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        let status = SecItemAdd(attributes as CFDictionary, nil)
        if status == errSecDuplicateItem {
            guard SecItemUpdate(key as CFDictionary, [kSecValueData as String: data,
                kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly] as CFDictionary) == errSecSuccess else { throw MobileClientError.storage }
        } else if status != errSecSuccess { throw MobileClientError.storage }
    }

    func remove() throws {
        try MobileTLSStore().remove()
        let status = SecItemDelete(key as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw MobileClientError.storage }
    }
}

/// This protected draft is a UI cache, never a second canonical history or an outbox.
struct MobileDraftStore {
    private func url() throws -> URL {
        let directory = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
            appropriateFor: nil, create: true).appendingPathComponent("MobileUI", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var excluded = directory; var values = URLResourceValues(); values.isExcludedFromBackup = true
        try excluded.setResourceValues(values)
        return directory.appendingPathComponent("draft-v1.json")
    }
    func load() throws -> MobileDraftState? {
        let file = try url()
        if !FileManager.default.fileExists(atPath: file.path) { return nil }
        let attributes = try FileManager.default.attributesOfItem(atPath: file.path)
        guard attributes[.type] as? FileAttributeType == .typeRegular,
              ((attributes[.size] as? NSNumber)?.intValue ?? Int.max) <= 65_536 else { throw MobileClientError.storage }
        let value = try MobileJSON.decode(MobileDraftState.self, from: Data(contentsOf: file))
        try value.validate(); return value
    }
    func save(_ value: MobileDraftState) throws {
        try value.validate(); let data = try JSONEncoder().encode(value)
        guard data.count <= 65_536 else { throw MobileClientError.storage }
        try data.write(to: url(), options: [.atomic, .completeFileProtection])
    }
    func remove() throws {
        let file = try url()
        if FileManager.default.fileExists(atPath: file.path) { try FileManager.default.removeItem(at: file) }
    }
}

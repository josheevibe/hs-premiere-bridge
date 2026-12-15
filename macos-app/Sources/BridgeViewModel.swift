import AppKit
import Foundation
import SwiftUI

// MARK: - API Models

struct PairingCodeItem: Identifiable, Codable {
    var id: String { code + url }
    let label: String
    let url: String
    let code: String
}

struct HostUserItem: Identifiable, Codable {
    var id: String { username }
    let username: String
    let role: String
    let display_name: String
}

struct DiscoveredHostItem: Identifiable, Codable {
    var id: String { url }
    let hostname: String
    let port: Int
    let url: String
    let auth_required: Bool?
}

struct HostRootShortcut: Identifiable, Codable {
    var id: String { path }
    let label: String
    let path: String
    let kind: String
}

struct HostFsEntry: Identifiable, Codable {
    var id: String { path }
    let name: String
    let path: String
    let kind: String
    let size: Int
    let size_human: String
    let mtime: Int
}

struct ProjectSummaryItem: Identifiable, Codable {
    var id: String { project_id }
    let project_id: String
    let name: String
    let prproj_filename: String
    let host_prproj_abs: String?
    let host_project_root: String?
    let video_count: Int
    let asset_count: Int
    let total_original_human: String
    let total_remote_human: String
    let bandwidth_savings_pct: Double
}

struct ExportPresetItem: Identifiable, Codable {
    let id: String
    let label: String
    let path: String
    let ext: String
}

struct RenderJobItem: Identifiable, Codable {
    var id: String { job_id }
    let job_id: String
    let project_id: String
    let project_name: String
    let sequence_name: String
    let preset_label: String
    let output_filename: String
    let output_size_human: String
    let status: String
    let percent: Int
    let message: String
}

struct EnvCategoryDiffSummary: Codable {
    let host_total: Int
    let synced_count: Int
    let need_auto_migrate: Int
    let need_manual_action: Int
}

enum SidebarSectionItem: String, CaseIterable, Identifiable {
    case connect = "connect"
    case environment = "environment"
    case browser = "browser"
    case projects = "projects"

    var id: String { rawValue }

    var title: String {
        switch self {
        case .connect: return "연결 및 계정"
        case .environment: return "작업 환경 동기화"
        case .browser: return "호스트 파일 탐색"
        case .projects: return "프로젝트 및 렌더링"
        }
    }

    var symbol: String {
        switch self {
        case .connect: return "link"
        case .environment: return "arrow.triangle.2.circlepath"
        case .browser: return "folder"
        case .projects: return "film"
        }
    }
}

// MARK: - Main ViewModel (@MainActor)

@MainActor
final class BridgeViewModel: ObservableObject {
    // Persistent State Restoration (@AppStorage equivalent via UserDefaults)
    @Published var selectedSection: SidebarSectionItem {
        didSet { UserDefaults.standard.set(selectedSection.rawValue, forKey: "hs.selectedSection") }
    }
    @Published var role: String {
        didSet {
            UserDefaults.standard.set(role, forKey: "hs.role")
            persistSharedClientSession()
        }
    }
    @Published var showStatusBar: Bool {
        didSet { UserDefaults.standard.set(showStatusBar, forKey: "hs.showStatusBar") }
    }

    // Installation & Local Daemon State
    @Published var isPluginInstalled: Bool = false
    @Published var isLocalDaemonOnline: Bool = false
    @Published var isPremierePluginConnected: Bool = false
    @Published var installedPremiereName: String = "확인 중"

    // Host Auth & Account Management
    @Published var hostHasAccounts: Bool = false
    @Published var pairingCodes: [PairingCodeItem] = []
    @Published var hostUsers: [HostUserItem] = []
    @Published var hostEnvCounts: [String: Int] = [:]

    // Remote Connection & Login
    @Published var remoteHostInput: String {
        didSet { UserDefaults.standard.set(remoteHostInput, forKey: "hs.remoteHostInput") }
    }
    @Published var resolvedHostUrl: String {
        didSet {
            UserDefaults.standard.set(resolvedHostUrl, forKey: "hs.resolvedHostUrl")
            persistSharedClientSession()
        }
    }
    @Published var loginUsername: String {
        didSet { UserDefaults.standard.set(loginUsername, forKey: "hs.loginUsername") }
    }
    @Published var sessionToken: String {
        didSet {
            UserDefaults.standard.set(sessionToken, forKey: "hs.sessionToken")
            persistSharedClientSession()
        }
    }
    @Published var isRemoteAuthenticated: Bool = false
    @Published var connectedHostName: String = ""
    @Published var discoveredHosts: [DiscoveredHostItem] = []
    @Published var isDiscoveringHosts: Bool = false

    // Workspace & Per-Project Custom Paths
    @Published var remoteWorkspaceRoot: String {
        didSet {
            UserDefaults.standard.set(remoteWorkspaceRoot, forKey: "hs.remoteWorkspaceRoot")
            persistSharedClientSession()
        }
    }
    @Published var customLocalProjectDir: String {
        didSet { UserDefaults.standard.set(customLocalProjectDir, forKey: "hs.customLocalProjectDir") }
    }
    @Published var customHostImportDir: String {
        didSet { UserDefaults.standard.set(customHostImportDir, forKey: "hs.customHostImportDir") }
    }
    @Published var organizeImportsByType: Bool {
        didSet { UserDefaults.standard.set(organizeImportsByType, forKey: "hs.organizeImportsByType") }
    }

    // Adaptive 3-Step Proxy Option
    @Published var proxyModeOption: String {
        didSet { UserDefaults.standard.set(proxyModeOption, forKey: "hs.proxyModeOption") }
    }

    // Host File Browser & Range Selection
    @Published var hostRoots: [HostRootShortcut] = []
    @Published var currentBrowsePath: String {
        didSet { UserDefaults.standard.set(currentBrowsePath, forKey: "hs.currentBrowsePath") }
    }
    @Published var parentBrowsePath: String = ""
    @Published var fsSearchQuery: String = ""
    @Published var fsEntries: [HostFsEntry] = []
    @Published var selectedFilePaths: Set<String> = []
    @Published var isRangeMode: Bool = false
    @Published var rangeStartIndex: Int? = nil
    @Published var remoteDestSubdir: String = ""

    // Environment Sync
    @Published var envSummary: [String: EnvCategoryDiffSummary] = [:]
    @Published var manualPluginWarnings: [String] = []
    @Published var selectedEnvCategories: Set<String> = ["fonts", "mogrts", "luts", "presets", "plugins"]

    // Projects & Render Jobs
    @Published var projects: [ProjectSummaryItem] = []
    @Published var exportPresets: [ExportPresetItem] = []
    @Published var selectedPresetId: String = ""
    @Published var renderJobs: [RenderJobItem] = []

    // Feedback & Active Progress
    @Published var statusNotice: String = ""
    @Published var errorNotice: String = ""
    @Published var activeTaskTitle: String = ""
    @Published var activeTaskPercent: Int = 0
    @Published var isBusy: Bool = false

    private let hostDaemonBase = "http://127.0.0.1:19765"
    private let remoteAgentBase = "http://127.0.0.1:19766"
    private var pollTimer: Timer?

    init() {
        let defaults = UserDefaults.standard
        let savedSec = defaults.string(forKey: "hs.selectedSection") ?? SidebarSectionItem.connect.rawValue
        self.selectedSection = SidebarSectionItem(rawValue: savedSec) ?? .connect
        self.role = defaults.string(forKey: "hs.role") ?? "host"
        self.showStatusBar = defaults.object(forKey: "hs.showStatusBar") as? Bool ?? true

        let defaultWs = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Movies/HS_Premiere_Remote_Edit").path
        self.remoteWorkspaceRoot = defaults.string(forKey: "hs.remoteWorkspaceRoot") ?? defaultWs
        self.remoteHostInput = defaults.string(forKey: "hs.remoteHostInput") ?? ""
        self.resolvedHostUrl = defaults.string(forKey: "hs.resolvedHostUrl") ?? "http://127.0.0.1:19765"
        self.loginUsername = defaults.string(forKey: "hs.loginUsername") ?? ""
        self.sessionToken = defaults.string(forKey: "hs.sessionToken") ?? ""
        self.customLocalProjectDir = defaults.string(forKey: "hs.customLocalProjectDir") ?? ""
        self.customHostImportDir = defaults.string(forKey: "hs.customHostImportDir") ?? ""
        self.organizeImportsByType = defaults.bool(forKey: "hs.organizeImportsByType")
        self.proxyModeOption = defaults.string(forKey: "hs.proxyModeOption") ?? "720p_h264"
        self.currentBrowsePath = defaults.string(forKey: "hs.currentBrowsePath") ?? ""

        checkLocalInstallationState()
        loadSharedClientSessionIfPresent()
    }

    func startLifecyclePolling() {
        Task {
            await ensureActiveDaemonRunning()
            await refreshAllState()
        }
        pollTimer?.invalidate()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            Task { @MainActor in
                await self.refreshPeriodicStatus()
            }
        }
    }

    // MARK: - Bundle Resource Discovery & One-Click App Installer (No Terminal Needed)

    private func locateBundledPayloadRoot() -> URL? {
        if let resURL = Bundle.main.resourceURL {
            let bundledServer = resURL.appendingPathComponent("payload/server/bridge_daemon.py")
            if FileManager.default.fileExists(atPath: bundledServer.path) {
                return resURL.appendingPathComponent("payload")
            }
        }
        let devRoot = URL(fileURLWithPath: "/Users/admin/Documents/Gemini/HS-Premiere-Remote-Bridge")
        if FileManager.default.fileExists(atPath: devRoot.appendingPathComponent("server/bridge_daemon.py").path) {
            return devRoot
        }
        return nil
    }

    func checkLocalInstallationState() {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let cepManifest = home.appendingPathComponent(
            "Library/Application Support/Adobe/CEP/extensions/com.hs.premiere.remotebridge/CSXS/manifest.xml"
        )
        let daemonPy = home.appendingPathComponent(".hs_premiere_remote_bridge/server/bridge_daemon.py")
        isPluginInstalled = FileManager.default.fileExists(atPath: cepManifest.path)
            && FileManager.default.fileExists(atPath: daemonPy.path)
    }

    func installPluginAndConfigureService() async {
        errorNotice = ""
        guard let payloadRoot = locateBundledPayloadRoot() else {
            errorNotice = "앱 내부에서 설치 리소스를 찾지 못했습니다."
            return
        }

        isBusy = true
        activeTaskTitle = "프리미어 플러그인 및 백그라운드 서비스를 구성하고 있습니다."
        activeTaskPercent = 25

        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser
        let appHome = home.appendingPathComponent(".hs_premiere_remote_bridge")
        let serverDest = appHome.appendingPathComponent("server")
        let cepExtensionsRoot = home.appendingPathComponent("Library/Application Support/Adobe/CEP/extensions")
        let cepTarget = cepExtensionsRoot.appendingPathComponent("com.hs.premiere.remotebridge")

        do {
            // 1. CSXS 8~14 PlayerDebugMode 활성화
            for ver in 8...14 {
                let p = Process()
                p.executableURL = URL(fileURLWithPath: "/usr/bin/defaults")
                p.arguments = ["write", "com.adobe.CSXS.\(ver)", "PlayerDebugMode", "1"]
                try? p.run()
                p.waitUntilExit()
            }

            activeTaskPercent = 50
            // 2. 백엔드 서버 설치
            try fm.createDirectory(at: serverDest, withIntermediateDirectories: true)
            let srcServer = payloadRoot.appendingPathComponent("server")
            for item in try fm.contentsOfDirectory(at: srcServer, includingPropertiesForKeys: nil) where item.pathExtension == "py" {
                let dst = serverDest.appendingPathComponent(item.lastPathComponent)
                if fm.fileExists(atPath: dst.path) { try fm.removeItem(at: dst) }
                try fm.copyItem(at: item, to: dst)
            }

            // 3. Premiere Pro CEP 확장 패널 설치
            try fm.createDirectory(at: cepExtensionsRoot, withIntermediateDirectories: true)
            if fm.fileExists(atPath: cepTarget.path) {
                try fm.removeItem(at: cepTarget)
            }
            try fm.copyItem(at: payloadRoot.appendingPathComponent("cep-extension"), to: cepTarget)
            let cepBackend = cepTarget.appendingPathComponent("backend")
            try fm.createDirectory(at: cepBackend, withIntermediateDirectories: true)
            for item in try fm.contentsOfDirectory(at: srcServer, includingPropertiesForKeys: nil) where item.pathExtension == "py" {
                try fm.copyItem(at: item, to: cepBackend.appendingPathComponent(item.lastPathComponent))
            }

            activeTaskPercent = 80
            // 4. 호스트 본체 역할이면 LaunchAgent 상시 서비스 등록
            if role == "host" {
                let launchAgentsDir = home.appendingPathComponent("Library/LaunchAgents")
                try fm.createDirectory(at: launchAgentsDir, withIntermediateDirectories: true)
                let plistURL = launchAgentsDir.appendingPathComponent("com.hs.premiere.remotebridge.host.plist")
                let daemonScript = serverDest.appendingPathComponent("bridge_daemon.py").path
                let plistXml = """
                <?xml version="1.0" encoding="UTF-8"?>
                <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
                <plist version="1.0">
                <dict>
                  <key>Label</key>
                  <string>com.hs.premiere.remotebridge.host</string>
                  <key>ProgramArguments</key>
                  <array>
                    <string>/usr/bin/python3</string>
                    <string>\(daemonScript)</string>
                    <string>--mode</string>
                    <string>host</string>
                    <string>--port</string>
                    <string>19765</string>
                  </array>
                  <key>RunAtLoad</key>
                  <true/>
                  <key>KeepAlive</key>
                  <true/>
                  <key>StandardOutPath</key>
                  <string>\(appHome.appendingPathComponent("host_daemon.out.log").path)</string>
                  <key>StandardErrorPath</key>
                  <string>\(appHome.appendingPathComponent("host_daemon.err.log").path)</string>
                </dict>
                </plist>
                """
                try plistXml.write(to: plistURL, atomically: true, encoding: .utf8)
                let unloadP = Process()
                unloadP.executableURL = URL(fileURLWithPath: "/bin/launchctl")
                unloadP.arguments = ["unload", plistURL.path]
                try? unloadP.run()
                unloadP.waitUntilExit()

                let loadP = Process()
                loadP.executableURL = URL(fileURLWithPath: "/bin/launchctl")
                loadP.arguments = ["load", plistURL.path]
                try? loadP.run()
                loadP.waitUntilExit()
            }

            persistSharedClientSession()
            checkLocalInstallationState()
            await ensureActiveDaemonRunning()
            await refreshAllState()
            statusNotice = "프리미어 플러그인과 백그라운드 서비스를 설치했습니다."
        } catch {
            errorNotice = "설치 중 오류가 발생했습니다: \(error.localizedDescription)"
        }

        isBusy = false
        activeTaskTitle = ""
        activeTaskPercent = 0
    }

    // MARK: - Shared Session Sync & Daemon Auto-Launch

    private func loadSharedClientSessionIfPresent() {
        let sessURL = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".hs_premiere_remote_bridge/client_session.json")
        guard let data = try? Data(contentsOf: sessURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        if let r = obj["role"] as? String, !r.isEmpty { self.role = r }
        if let h = obj["host_url"] as? String, !h.isEmpty {
            self.resolvedHostUrl = h
            if self.remoteHostInput.isEmpty { self.remoteHostInput = h }
        }
        if let tok = obj["token"] as? String, !tok.isEmpty { self.sessionToken = tok }
        if let u = obj["username"] as? String, !u.isEmpty { self.loginUsername = u }
    }

    func persistSharedClientSession() {
        let dir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".hs_premiere_remote_bridge")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let sessURL = dir.appendingPathComponent("client_session.json")
        let dict: [String: Any] = [
            "role": role,
            "host_url": resolvedHostUrl,
            "token": sessionToken,
            "username": loginUsername,
            "remote_workspace": remoteWorkspaceRoot,
            "updated_at": Int(Date().timeIntervalSince1970)
        ]
        if let data = try? JSONSerialization.data(withJSONObject: dict, options: [.prettyPrinted]) {
            try? data.write(to: sessURL)
        }
    }

    func ensureActiveDaemonRunning() async {
        let targetBase = role == "host" ? hostDaemonBase : remoteAgentBase
        if await pingServer(targetBase) {
            isLocalDaemonOnline = true
            return
        }

        let installedScript = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".hs_premiere_remote_bridge/server/bridge_daemon.py")
        var scriptURL: URL? = FileManager.default.fileExists(atPath: installedScript.path) ? installedScript : nil
        if scriptURL == nil, let bundled = locateBundledPayloadRoot() {
            scriptURL = bundled.appendingPathComponent("server/bridge_daemon.py")
        }

        if let sURL = scriptURL, FileManager.default.fileExists(atPath: sURL.path) {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            p.arguments = [sURL.path, "--mode", role, "--port", role == "host" ? "19765" : "19766"]
            p.standardOutput = Pipe()
            p.standardError = Pipe()
            try? p.run()
            try? await Task.sleep(nanoseconds: 900_000_000)
        }
        isLocalDaemonOnline = await pingServer(targetBase)
    }

    private func pingServer(_ base: String) async -> Bool {
        guard let url = URL(string: "\(base)/api/auth/info") else { return false }
        var req = URLRequest(url: url)
        req.timeoutInterval = 2.0
        do {
            let (_, resp) = try await URLSession.shared.data(for: req)
            return (resp as? HTTPURLResponse)?.statusCode == 200
        } catch {
            return false
        }
    }

    // MARK: - Networking Helpers

    private func makeRequest(base: String, path: String, method: String = "GET", body: [String: Any]? = nil, useSessionToken: Bool = true) throws -> URLRequest {
        let cleanBase = base.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard let url = URL(string: "\(cleanBase)\(path)") else {
            throw URLError(.badURL)
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = 25.0
        if useSessionToken && !sessionToken.isEmpty {
            req.setValue(sessionToken, forHTTPHeaderField: "X-Bridge-Token")
        }
        if let body = body {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        return req
    }

    func switchRole(to newRole: String) {
        guard role != newRole else { return }
        role = newRole
        statusNotice = ""
        errorNotice = ""
        Task {
            await ensureActiveDaemonRunning()
            await refreshAllState()
        }
    }

    func refreshAllState() async {
        checkLocalInstallationState()
        await refreshPeriodicStatus()
        if role == "remote" && isRemoteAuthenticated {
            await loadHostRoots()
        }
    }

    func refreshPeriodicStatus() async {
        if role == "host" {
            await refreshHostLocalState()
        } else {
            await refreshRemoteConnectionState()
        }
    }

    // MARK: - Host Mode Operations (Account Setup, Pairing Code, Project Prep)

    private func refreshHostLocalState() async {
        do {
            let infoReq = try makeRequest(base: hostDaemonBase, path: "/api/auth/info", useSessionToken: false)
            let (infoData, _) = try await URLSession.shared.data(for: infoReq)
            if let infoObj = try JSONSerialization.jsonObject(with: infoData) as? [String: Any] {
                isLocalDaemonOnline = true
                hostHasAccounts = infoObj["has_accounts"] as? Bool ?? false
                if let codesArr = infoObj["pairing_codes"],
                   let cData = try? JSONSerialization.data(withJSONObject: codesArr),
                   let decoded = try? JSONDecoder().decode([PairingCodeItem].self, from: cData) {
                    pairingCodes = decoded
                }
            }

            let usersReq = try makeRequest(base: hostDaemonBase, path: "/api/auth/users", useSessionToken: false)
            let (uData, _) = try await URLSession.shared.data(for: usersReq)
            if let uObj = try JSONSerialization.jsonObject(with: uData) as? [String: Any],
               let arr = uObj["users"],
               let arrData = try? JSONSerialization.data(withJSONObject: arr),
               let decodedUsers = try? JSONDecoder().decode([HostUserItem].self, from: arrData) {
                hostUsers = decodedUsers
            }

            let stReq = try makeRequest(base: hostDaemonBase, path: "/api/status", useSessionToken: false)
            let (stData, _) = try await URLSession.shared.data(for: stReq)
            applyStatusPayload(stData)
        } catch {
            isLocalDaemonOnline = false
        }
    }

    func createOrAddHostAccount(username: String, password: String, displayName: String, isInitialSetup: Bool) async -> Bool {
        errorNotice = ""
        let cleanUser = username.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleanUser.count < 2 {
            errorNotice = "아이디는 2자 이상 입력해 주세요."
            return false
        }
        if password.count < 4 {
            errorNotice = "비밀번호는 4자 이상 입력해 주세요."
            return false
        }

        await ensureActiveDaemonRunning()
        do {
            let endpoint = isInitialSetup ? "/api/auth/setup" : "/api/auth/users"
            let req = try makeRequest(
                base: hostDaemonBase,
                path: endpoint,
                method: "POST",
                body: [
                    "username": cleanUser,
                    "password": password,
                    "display_name": displayName.isEmpty ? cleanUser : displayName,
                    "role": isInitialSetup ? "admin" : "editor"
                ],
                useSessionToken: false
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
            if let ok = obj["ok"] as? Bool, ok {
                if let sess = obj["session"] as? [String: Any], let tok = sess["token"] as? String {
                    sessionToken = tok
                    loginUsername = cleanUser
                }
                await refreshHostLocalState()
                statusNotice = isInitialSetup ? "호스트 관리자 계정을 생성했습니다." : "작업자 계정을 추가했습니다."
                return true
            } else {
                errorNotice = obj["error"] as? String ?? "계정을 저장하지 못했습니다."
                return false
            }
        } catch {
            errorNotice = "호스트 서비스와 통신하지 못했습니다."
            return false
        }
    }

    func deleteHostAccount(username: String) async {
        do {
            let req = try makeRequest(
                base: hostDaemonBase,
                path: "/api/auth/users/delete",
                method: "POST",
                body: ["username": username],
                useSessionToken: false
            )
            _ = try await URLSession.shared.data(for: req)
            await refreshHostLocalState()
            statusNotice = "\(username) 계정을 삭제했습니다."
        } catch {
            errorNotice = "계정을 삭제하지 못했습니다."
        }
    }

    // MARK: - Remote Mode Operations (Discovery, Login, File Browser, Sync, Render)

    func discoverNearbyHosts() async {
        isDiscoveringHosts = true
        errorNotice = ""
        await ensureActiveDaemonRunning()
        do {
            let req = try makeRequest(base: remoteAgentBase, path: "/api/remote/discover-hosts", useSessionToken: false)
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let arr = obj["hosts"],
               let arrData = try? JSONSerialization.data(withJSONObject: arr),
               let hosts = try? JSONDecoder().decode([DiscoveredHostItem].self, from: arrData) {
                discoveredHosts = hosts
                if hosts.isEmpty {
                    statusNotice = "같은 네트워크에서 실행 중인 호스트 맥을 찾지 못했습니다."
                }
            }
        } catch {
            errorNotice = "주변 호스트 검색에 실패했습니다."
        }
        isDiscoveringHosts = false
    }

    func loginToHost(rawCodeOrUrl: String, username: String, password: String) async {
        errorNotice = ""
        statusNotice = ""
        let normalizedInput = rawCodeOrUrl.trimmingCharacters(in: .whitespacesAndNewlines)
        if normalizedInput.isEmpty {
            errorNotice = "호스트 연동 코드 또는 주소를 입력해 주세요."
            return
        }

        isBusy = true
        await ensureActiveDaemonRunning()
        do {
            let resolveReq = try makeRequest(
                base: remoteAgentBase,
                path: "/api/remote/resolve-code",
                method: "POST",
                body: ["code_or_url": normalizedInput],
                useSessionToken: false
            )
            let (rData, _) = try await URLSession.shared.data(for: resolveReq)
            guard let rObj = try JSONSerialization.jsonObject(with: rData) as? [String: Any],
                  let ok = rObj["ok"] as? Bool, ok,
                  let hostUrl = rObj["host_url"] as? String else {
                let msg = (try? JSONSerialization.jsonObject(with: rData) as? [String: Any])?["error"] as? String
                errorNotice = msg ?? "호스트 주소에 연결할 수 없습니다."
                isBusy = false
                return
            }

            remoteHostInput = normalizedInput
            resolvedHostUrl = hostUrl
            let hostInfo = rObj["host_info"] as? [String: Any] ?? [:]
            let authReq = hostInfo["auth_required"] as? Bool ?? false

            if authReq {
                let cleanUser = username.trimmingCharacters(in: .whitespacesAndNewlines)
                if cleanUser.isEmpty || password.isEmpty {
                    errorNotice = "호스트 접속 아이디와 비밀번호를 입력해 주세요."
                    isBusy = false
                    return
                }
                let loginReq = try makeRequest(
                    base: hostUrl,
                    path: "/api/auth/login",
                    method: "POST",
                    body: [
                        "username": cleanUser,
                        "password": password,
                        "device_name": Host.current().localizedName ?? "Remote Mac"
                    ],
                    useSessionToken: false
                )
                let (lData, lResp) = try await URLSession.shared.data(for: loginReq)
                let lObj = try JSONSerialization.jsonObject(with: lData) as? [String: Any] ?? [:]
                if (lResp as? HTTPURLResponse)?.statusCode != 200 || (lObj["ok"] as? Bool) != true {
                    errorNotice = lObj["error"] as? String ?? "아이디 또는 비밀번호가 일치하지 않습니다."
                    isBusy = false
                    return
                }
                if let sess = lObj["session"] as? [String: Any], let tok = sess["token"] as? String {
                    sessionToken = tok
                    loginUsername = cleanUser
                }
            }

            persistSharedClientSession()
            await refreshRemoteConnectionState()
            await loadHostRoots()
            statusNotice = "\(connectedHostName) 호스트에 연결했습니다."
        } catch {
            errorNotice = "호스트에 연결하지 못했습니다. 주소와 네트워크 상태를 확인해 주세요."
        }
        isBusy = false
    }

    func logoutRemoteSession() {
        sessionToken = ""
        isRemoteAuthenticated = false
        connectedHostName = ""
        persistSharedClientSession()
        statusNotice = "호스트 연결을 해제했습니다."
    }

    private func refreshRemoteConnectionState() async {
        isLocalDaemonOnline = await pingServer(remoteAgentBase)
        guard !resolvedHostUrl.isEmpty else {
            isRemoteAuthenticated = false
            return
        }
        do {
            let req = try makeRequest(base: resolvedHostUrl, path: "/api/status", useSessionToken: true)
            let (data, resp) = try await URLSession.shared.data(for: req)
            if (resp as? HTTPURLResponse)?.statusCode == 401 {
                isRemoteAuthenticated = false
                return
            }
            applyStatusPayload(data)
            isRemoteAuthenticated = true
        } catch {
            isRemoteAuthenticated = false
        }
    }

    private func applyStatusPayload(_ data: Data) {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (obj["ok"] as? Bool) == true else { return }

        connectedHostName = obj["hostname"] as? String ?? ""
        isPremierePluginConnected = obj["premiere_cep_online"] as? Bool ?? false
        if let counts = obj["env_counts"] as? [String: Int] {
            hostEnvCounts = counts
        }
        if let adobe = obj["adobe_apps"] as? [String: Any],
           let pArr = adobe["premiere"] as? [[String: Any]],
           let first = pArr.first {
            let n = first["name"] as? String ?? "Adobe Premiere Pro"
            let v = first["version"] as? String ?? ""
            installedPremiereName = v.isEmpty ? n : "\(n) (v\(v))"
        } else {
            installedPremiereName = "미감지"
        }
        if let pList = obj["projects"],
           let pData = try? JSONSerialization.data(withJSONObject: pList),
           let decoded = try? JSONDecoder().decode([ProjectSummaryItem].self, from: pData) {
            projects = decoded
        }
        if let eList = obj["export_presets"],
           let eData = try? JSONSerialization.data(withJSONObject: eList),
           let decoded = try? JSONDecoder().decode([ExportPresetItem].self, from: eData) {
            exportPresets = decoded
            if selectedPresetId.isEmpty, let first = decoded.first {
                selectedPresetId = first.id
            }
        }
        if let rList = obj["render_jobs"],
           let rData = try? JSONSerialization.data(withJSONObject: rList),
           let decoded = try? JSONDecoder().decode([RenderJobItem].self, from: rData) {
            renderJobs = decoded
        }
    }

    // MARK: - Host Disk Browser & 2-Click Range / Context Selection

    private var activeTargetHostBase: String {
        role == "host" ? hostDaemonBase : resolvedHostUrl
    }

    func loadHostRoots() async {
        do {
            let req = try makeRequest(base: activeTargetHostBase, path: "/api/fs/roots")
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let arr = obj["roots"],
               let rData = try? JSONSerialization.data(withJSONObject: arr),
               let roots = try? JSONDecoder().decode([HostRootShortcut].self, from: rData) {
                hostRoots = roots
                let startPath = currentBrowsePath.isEmpty ? (roots.first?.path ?? "") : currentBrowsePath
                if !startPath.isEmpty {
                    await browseHostDirectory(startPath)
                }
            }
        } catch {}
    }

    func browseHostDirectory(_ path: String) async {
        isRangeMode = false
        rangeStartIndex = nil
        selectedFilePaths.removeAll()

        var comps = URLComponents()
        comps.queryItems = [URLQueryItem(name: "path", value: path)]
        if !fsSearchQuery.trimmingCharacters(in: .whitespaces).isEmpty {
            comps.queryItems?.append(URLQueryItem(name: "q", value: fsSearchQuery.trimmingCharacters(in: .whitespaces)))
        }
        let query = comps.percentEncodedQuery.map { "?\($0)" } ?? ""

        do {
            let req = try makeRequest(base: activeTargetHostBase, path: "/api/fs/list\(query)")
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] {
                if let err = obj["error"] as? String {
                    errorNotice = err
                    return
                }
                currentBrowsePath = obj["current_path"] as? String ?? path
                parentBrowsePath = obj["parent_path"] as? String ?? ""
                if let arr = obj["entries"],
                   let eData = try? JSONSerialization.data(withJSONObject: arr),
                   let entries = try? JSONDecoder().decode([HostFsEntry].self, from: eData) {
                    fsEntries = entries
                }
            }
        } catch {
            errorNotice = "폴더 목록을 불러오지 못했습니다."
        }
    }

    func createNewHostFolder(folderName: String) async -> Bool {
        let clean = folderName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty, !currentBrowsePath.isEmpty else { return false }
        do {
            let req = try makeRequest(
                base: activeTargetHostBase,
                path: "/api/fs/mkdir",
                method: "POST",
                body: ["parent_path": currentBrowsePath, "folder_name": clean]
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let created = obj["created_path"] as? String {
                await browseHostDirectory(created)
                statusNotice = "새 폴더를 생성했습니다."
                return true
            }
        } catch {}
        errorNotice = "폴더를 생성하지 못했습니다."
        return false
    }

    var selectableMediaEntries: [HostFsEntry] {
        fsEntries.filter { $0.kind != "dir" && $0.kind != "prproj" }
    }

    func handleMediaRowClick(indexInAll: Int, entry: HostFsEntry) {
        guard entry.kind != "dir" && entry.kind != "prproj" else { return }
        if isRangeMode {
            if let startIdx = rangeStartIndex {
                let low = min(startIdx, indexInAll)
                let high = max(startIdx, indexInAll)
                for idx in low...high where idx >= 0 && idx < fsEntries.count {
                    let item = fsEntries[idx]
                    if item.kind != "dir" && item.kind != "prproj" {
                        selectedFilePaths.insert(item.path)
                    }
                }
                isRangeMode = false
                rangeStartIndex = nil
            } else {
                rangeStartIndex = indexInAll
                selectedFilePaths.insert(entry.path)
            }
        } else {
            if selectedFilePaths.contains(entry.path) {
                selectedFilePaths.remove(entry.path)
            } else {
                selectedFilePaths.insert(entry.path)
            }
        }
    }

    func selectAllMediaItems() {
        for item in selectableMediaEntries {
            selectedFilePaths.insert(item.path)
        }
    }

    func clearMediaSelection() {
        selectedFilePaths.removeAll()
        isRangeMode = false
        rangeStartIndex = nil
    }

    func selectFromIndexToEnd(_ idx: Int) {
        guard idx >= 0 && idx < fsEntries.count else { return }
        for i in idx..<fsEntries.count {
            let it = fsEntries[i]
            if it.kind != "dir" && it.kind != "prproj" { selectedFilePaths.insert(it.path) }
        }
    }

    func selectFromStartToIndex(_ idx: Int) {
        guard idx >= 0 && idx < fsEntries.count else { return }
        for i in 0...idx {
            let it = fsEntries[i]
            if it.kind != "dir" && it.kind != "prproj" { selectedFilePaths.insert(it.path) }
        }
    }

    func deselectFromIndexToEnd(_ idx: Int) {
        guard idx >= 0 && idx < fsEntries.count else { return }
        for i in idx..<fsEntries.count {
            selectedFilePaths.remove(fsEntries[i].path)
        }
    }

    // MARK: - Task Poller & Project / Environment Actions

    private func waitTask(base: String, taskId: String) async throws -> [String: Any] {
        isBusy = true
        defer {
            isBusy = false
            activeTaskTitle = ""
            activeTaskPercent = 0
        }
        while true {
            let req = try makeRequest(base: base, path: "/api/tasks/\(taskId)")
            let (data, _) = try await URLSession.shared.data(for: req)
            guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw URLError(.cannotParseResponse)
            }
            let st = obj["status"] as? String ?? ""
            activeTaskTitle = obj["message"] as? String ?? "처리하고 있습니다."
            activeTaskPercent = obj["percent"] as? Int ?? 0
            if st == "completed" {
                return obj["result"] as? [String: Any] ?? [:]
            }
            if st == "failed" {
                let err = obj["error"] as? String ?? "작업을 완료하지 못했습니다."
                throw NSError(domain: "HSBridge", code: 1, userInfo: [NSLocalizedDescriptionKey: err])
            }
            try await Task.sleep(nanoseconds: 650_000_000)
        }
    }

    func compareEnvironmentWithHost() async {
        errorNotice = ""
        await ensureActiveDaemonRunning()
        let agent = role == "host" ? hostDaemonBase : remoteAgentBase
        let targetHost = role == "host" ? hostDaemonBase : resolvedHostUrl
        do {
            let req = try makeRequest(
                base: agent,
                path: "/api/remote/env-compare",
                method: "POST",
                body: ["host_url": targetHost, "token": sessionToken]
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            if let err = obj["error"] as? String {
                errorNotice = err
                return
            }
            if let sumObj = obj["summary"],
               let sData = try? JSONSerialization.data(withJSONObject: sumObj),
               let decoded = try? JSONDecoder().decode([String: EnvCategoryDiffSummary].self, from: sData) {
                envSummary = decoded
            }
            if let diffObj = obj["diff"] as? [String: Any],
               let plugArr = diffObj["plugins"] as? [[String: Any]] {
                manualPluginWarnings = plugArr.compactMap { item in
                    let act = item["action"] as? String ?? ""
                    guard act.contains("manual") else { return nil }
                    let name = item["name"] as? String ?? ""
                    let ver = item["version"] as? String ?? ""
                    return ver.isEmpty ? name : "\(name) (v\(ver))"
                }
            }
            statusNotice = "호스트 작업 환경과 비교를 마쳤습니다."
        } catch {
            errorNotice = "작업 환경을 비교하지 못했습니다."
        }
    }

    func runEnvironmentMigration() async {
        guard !selectedEnvCategories.isEmpty else { return }
        errorNotice = ""
        await ensureActiveDaemonRunning()
        let agent = role == "host" ? hostDaemonBase : remoteAgentBase
        let targetHost = role == "host" ? hostDaemonBase : resolvedHostUrl
        do {
            let req = try makeRequest(
                base: agent,
                path: "/api/remote/env-migrate",
                method: "POST",
                body: [
                    "host_url": targetHost,
                    "token": sessionToken,
                    "categories": Array(selectedEnvCategories)
                ]
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let tid = obj["task_id"] as? String {
                let res = try await waitTask(base: agent, taskId: tid)
                let cnt = res["installed_count"] as? Int ?? 0
                statusNotice = "총 \(cnt)개의 환경 항목을 동기화했습니다."
                await compareEnvironmentWithHost()
            }
        } catch {
            errorNotice = error.localizedDescription
        }
    }

    func prepareHostPrprojFile(_ prprojPath: String) async {
        errorNotice = ""
        await ensureActiveDaemonRunning()
        do {
            let req = try makeRequest(
                base: activeTargetHostBase,
                path: "/api/projects/prepare",
                method: "POST",
                body: [
                    "prproj_path": prprojPath,
                    "preset_key": proxyModeOption == "off" ? "720p_h264" : proxyModeOption
                ]
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let tid = obj["task_id"] as? String {
                _ = try await waitTask(base: activeTargetHostBase, taskId: tid)
                await refreshPeriodicStatus()
                statusNotice = "원격 편집용 프록시 패키지를 준비했습니다."
            }
        } catch {
            errorNotice = error.localizedDescription
        }
    }

    func openHostProjectOnRemote(_ hostPrprojPath: String) async {
        errorNotice = ""
        await ensureActiveDaemonRunning()
        do {
            let req = try makeRequest(
                base: remoteAgentBase,
                path: "/api/remote/open-host-prproj",
                method: "POST",
                body: [
                    "host_url": resolvedHostUrl,
                    "token": sessionToken,
                    "host_prproj_path": hostPrprojPath,
                    "workspace_dir": remoteWorkspaceRoot,
                    "custom_local_dir": customLocalProjectDir,
                    "custom_host_import_dir": customHostImportDir
                ],
                useSessionToken: false
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let tid = obj["task_id"] as? String {
                let res = try await waitTask(base: remoteAgentBase, taskId: tid)
                if let localPrproj = res["local_prproj_path"] as? String {
                    NSWorkspace.shared.open(URL(fileURLWithPath: localPrproj))
                    statusNotice = "프로젝트를 다운로드하여 Premiere Pro에서 열었습니다."
                }
            }
        } catch {
            errorNotice = error.localizedDescription
        }
    }

    func pullRegisteredProject(_ projectId: String) async {
        errorNotice = ""
        await ensureActiveDaemonRunning()
        do {
            let req = try makeRequest(
                base: remoteAgentBase,
                path: "/api/remote/pull-project",
                method: "POST",
                body: [
                    "host_url": resolvedHostUrl,
                    "token": sessionToken,
                    "project_id": projectId,
                    "workspace_dir": remoteWorkspaceRoot,
                    "custom_local_dir": customLocalProjectDir,
                    "custom_host_import_dir": customHostImportDir
                ],
                useSessionToken: false
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let tid = obj["task_id"] as? String {
                let res = try await waitTask(base: remoteAgentBase, taskId: tid)
                if let localPrproj = res["local_prproj_path"] as? String {
                    NSWorkspace.shared.open(URL(fileURLWithPath: localPrproj))
                    statusNotice = "프로젝트를 로컬 작업 폴더로 가져와 열었습니다."
                }
            }
        } catch {
            errorNotice = error.localizedDescription
        }
    }

    func downloadSelectedFilesFromBrowser(paths: [String]) async {
        guard !paths.isEmpty else { return }
        errorNotice = ""
        let destBase = customLocalProjectDir.trimmingCharacters(in: .whitespaces).isEmpty
            ? remoteWorkspaceRoot
            : customLocalProjectDir
        await ensureActiveDaemonRunning()
        do {
            let req = try makeRequest(
                base: role == "host" ? hostDaemonBase : remoteAgentBase,
                path: "/api/remote/import-host-files",
                method: "POST",
                body: [
                    "host_url": activeTargetHostBase,
                    "token": sessionToken,
                    "host_paths": paths,
                    "local_project_root": destBase,
                    "remote_dest_subdir": remoteDestSubdir
                ],
                useSessionToken: false
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let tid = obj["task_id"] as? String {
                _ = try await waitTask(base: role == "host" ? hostDaemonBase : remoteAgentBase, taskId: tid)
                clearMediaSelection()
                statusNotice = "\(paths.count)개 파일을 로컬 작업 폴더로 가져왔습니다."
            }
        } catch {
            errorNotice = error.localizedDescription
        }
    }

    func requestRemoteRender(projectId: String) async {
        errorNotice = ""
        do {
            let req = try makeRequest(
                base: activeTargetHostBase,
                path: "/api/render/jobs",
                method: "POST",
                body: [
                    "project_id": projectId,
                    "preset_id": selectedPresetId,
                    "sequence_name": "",
                    "render_engine": "direct"
                ]
            )
            let (data, _) = try await URLSession.shared.data(for: req)
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               (obj["ok"] as? Bool) == true {
                await refreshPeriodicStatus()
                statusNotice = "호스트 고화질 렌더링 작업을 등록했습니다."
            } else {
                errorNotice = "렌더링 요청을 등록하지 못했습니다."
            }
        } catch {
            errorNotice = error.localizedDescription
        }
    }

    func openRenderDownloadInBrowser(jobId: String) {
        let base = activeTargetHostBase.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        let tokPart = sessionToken.isEmpty ? "" : "?token=\(sessionToken)"
        if let url = URL(string: "\(base)/api/render/jobs/\(jobId)/download\(tokPart)") {
            NSWorkspace.shared.open(url)
        }
    }

    // MARK: - Native macOS File / Folder Pickers

    func chooseLocalFolder(initialPath: String = "") -> String? {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "폴더 선택"
        if !initialPath.isEmpty {
            panel.directoryURL = URL(fileURLWithPath: (initialPath as NSString).expandingTildeInPath)
        }
        return panel.runModal() == .OK ? panel.url?.path : nil
    }

    func chooseLocalPrprojFile() -> String? {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.prompt = "프로젝트 선택"
        return panel.runModal() == .OK ? panel.url?.path : nil
    }
}

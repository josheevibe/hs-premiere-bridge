import AppKit
import SwiftUI

@main
struct HSPremiereBridgeApp: App {
    @StateObject private var vm = BridgeViewModel()
    @Environment(\.openWindow) private var openWindow

    init() {
        let args = CommandLine.arguments
        if let idx = args.firstIndex(of: "--dump-ui-review"), idx + 1 < args.count {
            let outDir = args[idx + 1]
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
                Task { @MainActor in
                    await UIReviewSnapshotDumper.runReviewTour(outputDir: outDir)
                    NSApplication.shared.terminate(nil)
                }
            }
        }
    }

    var body: some Scene {
        WindowGroup(id: "main") {
            MainBridgeWindowView(vm: vm)
                .frame(minWidth: 820, idealWidth: 980, minHeight: 560, idealHeight: 640)
                .onAppear {
                    if !CommandLine.arguments.contains("--dump-ui-review") {
                        vm.startLifecyclePolling()
                    }
                }
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 980, height: 640)
        .commands {
            CommandMenu("보기") {
                Toggle("하단 상태 표시줄 보이기", isOn: $vm.showStatusBar)
                    .keyboardShortcut("/", modifiers: [.command])
            }
        }

        MenuBarExtra("HS Premiere Bridge", systemImage: "arrow.left.arrow.right.square") {
            Text(vm.role == "host" ? "역할: 호스트 본체" : "역할: 리모트 편집")
            Divider()
            Button("메인 설정 창 열기") {
                NSApplication.shared.activate(ignoringOtherApps: true)
                openWindow(id: "main")
            }
            Toggle("하단 상태 표시줄", isOn: $vm.showStatusBar)
            Divider()
            Button("HS Premiere Bridge 종료") {
                NSApplication.shared.terminate(nil)
            }
        }
    }
}

// MARK: - Live Rendered Window Pixel Verification (Master Guide Section 8)

@MainActor
enum UIReviewSnapshotDumper {
    static func runReviewTour(outputDir: String) async {
        let fm = FileManager.default
        let dirURL = URL(fileURLWithPath: outputDir)
        try? fm.createDirectory(at: dirURL, withIntermediateDirectories: true)

        let vm = BridgeViewModel()
        vm.installedPremiereName = "Adobe Premiere Pro 2024 (v24.5)"
        vm.isPluginInstalled = true
        vm.isLocalDaemonOnline = true
        vm.hostHasAccounts = true
        vm.pairingCodes = [
            PairingCodeItem(label: "외부 원격 (Tailscale)", url: "http://100.84.21.9:19765", code: "HSB-MTAwLjg0LjIxLjk6MTg3NjU"),
            PairingCodeItem(label: "같은 네트워크 (LAN)", url: "http://192.168.0.14:19765", code: "HSB-MTkyLjE2OC4wLjE0OjE4NzY1")
        ]
        vm.hostUsers = [
            HostUserItem(username: "studio", role: "admin", display_name: "메인 편집실"),
            HostUserItem(username: "editor_kim", role: "editor", display_name: "김편집")
        ]
        vm.hostEnvCounts = ["fonts": 167, "mogrts": 77, "luts": 12, "presets": 6, "plugins": 4]
        vm.envSummary = [
            "fonts": EnvCategoryDiffSummary(host_total: 167, synced_count: 162, need_auto_migrate: 5, need_manual_action: 0),
            "mogrts": EnvCategoryDiffSummary(host_total: 77, synced_count: 70, need_auto_migrate: 7, need_manual_action: 0),
            "luts": EnvCategoryDiffSummary(host_total: 12, synced_count: 12, need_auto_migrate: 0, need_manual_action: 0),
            "presets": EnvCategoryDiffSummary(host_total: 6, synced_count: 4, need_auto_migrate: 2, need_manual_action: 0),
            "plugins": EnvCategoryDiffSummary(host_total: 4, synced_count: 3, need_auto_migrate: 0, need_manual_action: 1)
        ]
        vm.manualPluginWarnings = ["Magic Bullet Looks (v2024.3)"]
        vm.currentBrowsePath = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Movies/Ep50_무덤에서자는남자").path
        vm.parentBrowsePath = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Movies").path
        vm.hostRoots = [
            HostRootShortcut(label: "홈 (admin)", path: FileManager.default.homeDirectoryForCurrentUser.path, kind: "home"),
            HostRootShortcut(label: "NAS", path: "/Volumes/NAS", kind: "volume")
        ]
        vm.fsEntries = [
            HostFsEntry(name: "01_원본촬영본", path: "/Users/admin/Movies/Ep50/01_원본촬영본", kind: "dir", size: 0, size_human: "", mtime: 0),
            HostFsEntry(name: "02_사운드_BGM", path: "/Users/admin/Movies/Ep50/02_사운드_BGM", kind: "dir", size: 0, size_human: "", mtime: 0),
            HostFsEntry(name: "Ep50_본편마스터.prproj", path: "/Users/admin/Movies/Ep50/Ep50_본편마스터.prproj", kind: "prproj", size: 4_820_000, size_human: "4.6 MB", mtime: 0),
            HostFsEntry(name: "CamA_Interview_4K.mov", path: "/Users/admin/Movies/Ep50/CamA_Interview_4K.mov", kind: "video", size: 14_820_000_000, size_human: "13.8 GB", mtime: 0),
            HostFsEntry(name: "Shaman_Theme_Master.wav", path: "/Users/admin/Movies/Ep50/Shaman_Theme_Master.wav", kind: "audio", size: 48_200_000, size_human: "46.0 MB", mtime: 0),
            HostFsEntry(name: "LowerThird_TitleCard.png", path: "/Users/admin/Movies/Ep50/LowerThird_TitleCard.png", kind: "image", size: 1_820_000, size_human: "1.7 MB", mtime: 0)
        ]
        vm.projects = [
            ProjectSummaryItem(
                project_id: "ep50a1b2c3",
                name: "Ep50_본편마스터",
                prproj_filename: "Ep50_본편마스터.prproj",
                host_prproj_abs: "/Users/admin/Movies/Ep50/Ep50_본편마스터.prproj",
                host_project_root: "/Users/admin/Movies/Ep50",
                video_count: 18,
                asset_count: 42,
                total_original_human: "64.2 GB",
                total_remote_human: "2.8 GB",
                bandwidth_savings_pct: 95.6
            )
        ]
        vm.exportPresets = [
            ExportPresetItem(id: "match_high", label: "원본 맞춤 고화질 MP4 (Match Source High)", path: "/preset.epr", ext: ".mp4")
        ]
        vm.selectedPresetId = "match_high"

        let configs: [(name: String, dark: Bool, size: NSSize, role: String, section: SidebarSectionItem)] = [
            ("01_dark_host_connect", true, NSSize(width: 980, height: 640), "host", .connect),
            ("02_dark_remote_login", true, NSSize(width: 980, height: 640), "remote", .connect),
            ("03_dark_browser_default", true, NSSize(width: 980, height: 640), "remote", .browser),
            ("04_dark_env_sync", true, NSSize(width: 980, height: 640), "remote", .environment),
            ("05_dark_projects_render", true, NSSize(width: 980, height: 640), "remote", .projects),
            ("06_light_host_connect", false, NSSize(width: 980, height: 640), "host", .connect),
            ("07_light_browser_minwidth", false, NSSize(width: 820, height: 560), "remote", .browser)
        ]

        for cfg in configs {
            vm.role = cfg.role
            vm.isRemoteAuthenticated = (cfg.role == "remote" && cfg.section != .connect)
            vm.connectedHostName = "Mac-Studio.local"
            vm.loginUsername = "editor_kim"
            vm.selectedSection = cfg.section

            let window = NSWindow(
                contentRect: NSRect(origin: .zero, size: cfg.size),
                styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                backing: .buffered,
                defer: false
            )
            window.titleVisibility = .hidden
            window.titlebarAppearsTransparent = true
            window.appearance = NSAppearance(named: cfg.dark ? .darkAqua : .aqua)

            let rootView = MainBridgeWindowView(vm: vm)
                .environment(\.colorScheme, cfg.dark ? .dark : .light)
                .frame(width: cfg.size.width, height: cfg.size.height)

            let hosting = NSHostingView(rootView: rootView)
            hosting.frame = NSRect(origin: .zero, size: cfg.size)
            window.contentView = hosting
            window.orderFrontRegardless()
            hosting.layoutSubtreeIfNeeded()
            try? await Task.sleep(nanoseconds: 180_000_000)

            if let targetView = window.contentView?.superview ?? window.contentView,
               let rep = targetView.bitmapImageRepForCachingDisplay(in: targetView.bounds) {
                targetView.cacheDisplay(in: targetView.bounds, to: rep)
                if let pngData = rep.representation(using: .png, properties: [:]) {
                    try? pngData.write(to: dirURL.appendingPathComponent("\(cfg.name).png"))
                }
            }
            window.close()
        }
    }
}

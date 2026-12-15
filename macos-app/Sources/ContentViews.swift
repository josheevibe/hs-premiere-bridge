import AppKit
import SwiftUI

// MARK: - Root Window View (52pt Unified Horizontal Baseline & 20pt Plumb Line)

struct MainBridgeWindowView: View {
    @ObservedObject var vm: BridgeViewModel
    @Environment(\.colorScheme) private var colorScheme

    @State private var showAddUserSheet: Bool = false
    @State private var showNewFolderSheet: Bool = false
    @State private var showBulkImportConfirm: Bool = false

    private var theme: GraphiteTheme { GraphiteTheme(scheme: colorScheme) }

    var body: some View {
        HStack(spacing: 0) {
            sidebarPane
                .frame(width: 232)

            Rectangle()
                .fill(theme.hairline)
                .frame(width: 1)

            contentPane
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(theme.canvas)
        }
        .background(WindowAccessor())
        .sheet(isPresented: $showAddUserSheet) {
            AddUserSheetView(vm: vm, theme: theme)
        }
        .sheet(isPresented: $showNewFolderSheet) {
            NewFolderSheetView(vm: vm, theme: theme)
        }
        .confirmationDialog(
            "현재 폴더의 미디어 \(vm.selectableMediaEntries.count)개를 모두 가져오시겠습니까?",
            isPresented: $showBulkImportConfirm,
            titleVisibility: .visible
        ) {
            Button("전체 가져오기 (\(vm.selectableMediaEntries.count)개)") {
                let allPaths = vm.selectableMediaEntries.map(\.path)
                Task { await vm.downloadSelectedFilesFromBrowser(paths: allPaths) }
            }
            Button("취소", role: .cancel) {}
        }
    }

    // MARK: - Left Sidebar (Vibrancy Material + 52pt Traffic-Light Safe Header)

    private var sidebarPane: some View {
        ZStack {
            SidebarVibrancyBackground()
                .ignoresSafeArea()

            VStack(alignment: .leading, spacing: 0) {
                // 52pt Top Header matching right toolbar baseline exactly
                HStack(spacing: 8) {
                    Spacer().frame(width: 68) // Traffic lights safe inset (76pt total with padding)
                    Circle()
                        .fill((vm.role == "host" ? vm.isLocalDaemonOnline : vm.isRemoteAuthenticated) ? theme.accent : theme.mutedText)
                        .frame(width: 6, height: 6)
                        .accessibilityHidden(true)
                    Text(vm.role == "host" ? "호스트 본체" : "리모트 맥북")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundColor(theme.secondaryText)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 12)
                .frame(height: 52)

                Rectangle()
                    .fill(theme.hairline)
                    .frame(height: 1)

                VStack(alignment: .leading, spacing: 4) {
                    sidebarGroupHeader("연결 및 설정", topPadding: 16)
                    sidebarRow(.connect)
                    sidebarRow(.environment)

                    sidebarGroupHeader("편집 및 미디어", topPadding: 24)
                    sidebarRow(.browser)
                    sidebarRow(.projects)
                }
                .padding(.horizontal, 12)

                Spacer()

                // Compact Role Switcher at bottom of Sidebar
                VStack(alignment: .leading, spacing: 8) {
                    Text("이 맥의 동작 역할")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(theme.mutedText)

                    HStack(spacing: 4) {
                        roleSegmentButton(title: "호스트 본체", key: "host")
                        roleSegmentButton(title: "리모트 편집", key: "remote")
                    }
                    .padding(4)
                    .background(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .fill(theme.raised.opacity(0.75))
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(theme.hairline, lineWidth: 1)
                    )
                }
                .padding(12)
            }
        }
    }

    private func sidebarGroupHeader(_ title: String, topPadding: CGFloat) -> some View {
        Text(title)
            .font(.system(size: 12, weight: .semibold))
            .foregroundColor(theme.mutedText)
            .padding(.top, topPadding)
            .padding(.bottom, 4)
            .padding(.horizontal, 8)
    }

    private func sidebarRow(_ item: SidebarSectionItem) -> some View {
        let isSelected = vm.selectedSection == item
        return Button {
            vm.selectedSection = item
            if item == .browser && vm.fsEntries.isEmpty {
                Task { await vm.loadHostRoots() }
            }
        } label: {
            HStack(spacing: 8) {
                Image(systemName: item.symbol)
                    .font(.system(size: 14, weight: .medium))
                    .foregroundColor(isSelected ? theme.accent : theme.mutedText)
                    .frame(width: 20, alignment: .center)
                    .accessibilityHidden(true)

                Text(item.title)
                    .font(.system(size: 13, weight: isSelected ? .semibold : .regular))
                    .foregroundColor(isSelected ? theme.primaryText : theme.secondaryText)

                Spacer(minLength: 0)
            }
            .padding(.horizontal, 8)
            .frame(height: 32)
            .contentShape(Rectangle())
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(isSelected ? theme.raised : Color.clear)
            )
        }
        .buttonStyle(.plain)
    }

    private func roleSegmentButton(title: String, key: String) -> some View {
        let active = vm.role == key
        return Button {
            vm.switchRole(to: key)
        } label: {
            Text(title)
                .font(.system(size: 12, weight: active ? .semibold : .medium))
                .foregroundColor(active ? theme.primaryText : theme.secondaryText)
                .frame(maxWidth: .infinity)
                .frame(height: 28)
                .background(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(active ? theme.card : Color.clear)
                )
        }
        .buttonStyle(.plain)
    }

    // MARK: - Right Content Pane (52pt Unified Toolbar + 20pt Vertical Plumb Line)

    private var contentPane: some View {
        VStack(alignment: .leading, spacing: 0) {
            // 52pt Unified Toolbar
            HStack(spacing: 12) {
                Text(vm.selectedSection.title)
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundColor(theme.primaryText)

                Spacer()

                // Telemetry Connection Pill (No rainbow badge — clean dot + text)
                HStack(spacing: 8) {
                    Circle()
                        .fill(connectionHealthy ? theme.positive : theme.mutedText)
                        .frame(width: 6, height: 6)
                        .accessibilityHidden(true)
                    Text(connectionSummaryText)
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(theme.secondaryText)
                }
            }
            .padding(.horizontal, 20)
            .frame(height: 52)

            Rectangle()
                .fill(theme.hairline)
                .frame(height: 1)

            // Active Progress Banner (Shown only when busy)
            if vm.isBusy {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text(vm.activeTaskTitle.isEmpty ? "작업을 처리하고 있습니다." : vm.activeTaskTitle)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundColor(theme.primaryText)
                        Spacer()
                        Text("\(vm.activeTaskPercent)%")
                            .font(.system(size: 12, weight: .medium, design: .monospaced))
                            .foregroundColor(theme.secondaryText)
                    }
                    GeometryReader { geo in
                        ZStack(alignment: .leading) {
                            RoundedRectangle(cornerRadius: 2)
                                .fill(theme.raised)
                                .frame(height: 4)
                            RoundedRectangle(cornerRadius: 2)
                                .fill(theme.accent)
                                .frame(width: geo.size.width * CGFloat(max(0, min(100, vm.activeTaskPercent))) / 100.0, height: 4)
                        }
                    }
                    .frame(height: 4)
                }
                .padding(.horizontal, 20)
                .padding(.vertical, 12)
                .background(theme.card)

                Rectangle()
                    .fill(theme.hairline)
                    .frame(height: 1)
            }

            // Inline Feedback Banner (Semantic symbol + text, zero exclamation marks)
            if !vm.errorNotice.isEmpty || !vm.statusNotice.isEmpty {
                let isErr = !vm.errorNotice.isEmpty
                HStack(spacing: 8) {
                    Image(systemName: isErr ? "exclamationmark.triangle" : "checkmark.circle")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundColor(isErr ? theme.danger : theme.positive)
                        .accessibilityHidden(true)
                    Text(isErr ? vm.errorNotice : vm.statusNotice)
                        .font(.system(size: 12, weight: .regular))
                        .foregroundColor(theme.primaryText)
                    Spacer()
                    Button {
                        vm.errorNotice = ""
                        vm.statusNotice = ""
                    } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundColor(theme.mutedText)
                            .frame(width: 24, height: 24)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("알림 닫기")
                }
                .padding(.horizontal, 20)
                .frame(height: 36)
                .background(theme.card)

                Rectangle()
                    .fill(theme.hairline)
                    .frame(height: 1)
            }

            // Main Section Body (Strict 20pt Left/Right Plumb Line)
            Group {
                switch vm.selectedSection {
                case .connect:
                    ConnectAndAccountView(
                        vm: vm,
                        theme: theme,
                        onOpenAddUser: { showAddUserSheet = true }
                    )
                case .environment:
                    EnvironmentSyncSectionView(vm: vm, theme: theme)
                case .browser:
                    HostBrowserSectionView(
                        vm: vm,
                        theme: theme,
                        onOpenNewFolder: { showNewFolderSheet = true },
                        onConfirmBulkImport: { showBulkImportConfirm = true }
                    )
                case .projects:
                    ProjectsAndRenderSectionView(vm: vm, theme: theme)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)

            // Non-intrusive Edge Status Strip (Toggleable)
            if vm.showStatusBar {
                Rectangle()
                    .fill(theme.hairline)
                    .frame(height: 1)

                HStack(spacing: 16) {
                    Text("감지된 앱: \(vm.installedPremiereName)")
                        .font(.system(size: 12))
                        .foregroundColor(theme.mutedText)

                    Text("프리미어 플러그인: \(vm.isPluginInstalled ? "설치됨" : "미설치")")
                        .font(.system(size: 12))
                        .foregroundColor(theme.mutedText)

                    Spacer()

                    Text(vm.role == "host" ? "로컬 포트 19765" : "에이전트 포트 19766")
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundColor(theme.mutedText)
                }
                .padding(.horizontal, 20)
                .frame(height: 28)
            }
        }
    }

    private var connectionHealthy: Bool {
        vm.role == "host" ? vm.isLocalDaemonOnline : vm.isRemoteAuthenticated
    }

    private var connectionSummaryText: String {
        if vm.role == "host" {
            return vm.isLocalDaemonOnline ? "호스트 서비스 실행 중" : "호스트 서비스 대기 중"
        } else {
            if vm.isRemoteAuthenticated {
                let userSuffix = vm.loginUsername.isEmpty ? "" : " · \(vm.loginUsername)"
                return "\(vm.connectedHostName.isEmpty ? "호스트 연결됨" : vm.connectedHostName)\(userSuffix)"
            }
            return "호스트 로그인 필요"
        }
    }
}

// MARK: - Section 1: 연결 및 계정 (One-Click App Setup + Account Creation / Login)

struct ConnectAndAccountView: View {
    @ObservedObject var vm: BridgeViewModel
    let theme: GraphiteTheme
    let onOpenAddUser: () -> Void

    @State private var hostNewUser: String = ""
    @State private var hostNewPass: String = ""
    @State private var remotePass: String = ""
    @State private var inlineFieldError: String = ""
    @FocusState private var focusedField: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                // Moment 1: Plugin & Service Readiness Strip (No terminal needed)
                GraphiteCard(theme: theme, padding: 16) {
                    HStack(alignment: .center, spacing: 16) {
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 8) {
                                Image(systemName: vm.isPluginInstalled ? "checkmark.circle" : "arrow.down.circle")
                                    .font(.system(size: 14, weight: .medium))
                                    .foregroundColor(vm.isPluginInstalled ? theme.positive : theme.secondaryText)
                                    .accessibilityHidden(true)
                                Text(vm.isPluginInstalled ? "Premiere Pro 연동 플러그인이 설치되어 있습니다" : "Premiere Pro 연동 플러그인 설치가 필요합니다")
                                    .font(.system(size: 13, weight: .semibold))
                                    .foregroundColor(theme.primaryText)
                            }
                            Text("터미널 명령어 없이 클릭 한 번으로 Premiere Pro 확장 패널과 백그라운드 연동 서비스를 구성합니다.")
                                .font(.system(size: 12))
                                .foregroundColor(theme.secondaryText)
                        }

                        Spacer(minLength: 16)

                        if vm.isPluginInstalled {
                            Button("플러그인 재설치") {
                                Task { await vm.installPluginAndConfigureService() }
                            }
                            .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                            .disabled(vm.isBusy)
                        } else {
                            Button("원클릭 플러그인 설치") {
                                Task { await vm.installPluginAndConfigureService() }
                            }
                            .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true, isActiveToggle: true))
                            .disabled(vm.isBusy)
                        }
                    }
                }

                // Asymmetric 2-Column Functional Grid (1.15 : 0.85 rhythm)
                if vm.role == "host" {
                    hostModeColumns
                } else {
                    remoteModeColumns
                }
            }
            .padding(20)
        }
    }

    private var hostModeColumns: some View {
        HStack(alignment: .top, spacing: 16) {
            // Left Major Column (Primary Host Setup / Pairing Codes)
            GraphiteCard(theme: theme, padding: 16) {
                if !vm.hostHasAccounts {
                    Text("호스트 관리자 계정 만들기")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundColor(theme.primaryText)

                    Text("외부 리모트 맥북에서 이 본체 맥에 접속할 때 사용할 아이디와 비밀번호를 등록합니다.")
                        .font(.system(size: 12))
                        .foregroundColor(theme.secondaryText)

                    VStack(alignment: .leading, spacing: 8) {
                        FormFieldLabel(theme: theme, title: "관리자 아이디")
                        TextField("예: studio", text: $hostNewUser)
                            .textFieldStyle(.plain)
                            .font(.system(size: 13))
                            .padding(.horizontal, 12)
                            .frame(height: 32)
                            .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                            .focused($focusedField, equals: "hostUser")
                            .onChange(of: hostNewUser) { _, _ in inlineFieldError = "" }

                        FormFieldLabel(theme: theme, title: "비밀번호 (4자 이상)")
                        SecureField("비밀번호 입력", text: $hostNewPass)
                            .textFieldStyle(.plain)
                            .font(.system(size: 13))
                            .padding(.horizontal, 12)
                            .frame(height: 32)
                            .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                            .focused($focusedField, equals: "hostPass")
                            .onChange(of: hostNewPass) { _, _ in inlineFieldError = "" }
                    }

                    if !inlineFieldError.isEmpty {
                        Text(inlineFieldError)
                            .font(.system(size: 12))
                            .foregroundColor(theme.danger)
                    }

                    // Single Primary CTA on this screen
                    Button("관리자 계정 생성") {
                        let u = hostNewUser.trimmingCharacters(in: .whitespacesAndNewlines)
                        if u.count < 2 {
                            inlineFieldError = "아이디는 2자 이상 입력해 주세요."
                            return
                        }
                        if hostNewPass.count < 4 {
                            inlineFieldError = "비밀번호는 4자 이상 입력해 주세요."
                            return
                        }
                        Task {
                            let ok = await vm.createOrAddHostAccount(username: u, password: hostNewPass, displayName: u, isInitialSetup: true)
                            if ok {
                                hostNewUser = ""
                                hostNewPass = ""
                            }
                        }
                    }
                    .buttonStyle(PrimaryActionButtonStyle(theme: theme))
                    .disabled(vm.isBusy)
                } else {
                    Text("리모트 맥북 연결용 연동 코드")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundColor(theme.primaryText)

                    Text("리모트 맥북에서 아래 연동 코드를 붙여넣고 계정으로 로그인하면 IP 설정 없이 바로 연결됩니다.")
                        .font(.system(size: 12))
                        .foregroundColor(theme.secondaryText)

                    VStack(spacing: 0) {
                        ForEach(Array(vm.pairingCodes.enumerated()), id: \.element.id) { idx, item in
                            if idx > 0 {
                                Rectangle()
                                    .fill(theme.hairline)
                                    .frame(height: 1)
                            }
                            HStack(spacing: 12) {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(item.label)
                                        .font(.system(size: 12, weight: .medium))
                                        .foregroundColor(theme.secondaryText)
                                    Text(item.code)
                                        .font(.system(size: 13, weight: .medium, design: .monospaced))
                                        .foregroundColor(theme.primaryText)
                                        .textSelection(.enabled)
                                }
                                Spacer()
                                Button("코드 복사") {
                                    NSPasteboard.general.clearContents()
                                    NSPasteboard.general.setString(item.code, forType: .string)
                                    vm.statusNotice = "연동 코드를 클립보드에 복사했습니다."
                                }
                                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                            }
                            .padding(.vertical, 8)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity)

            // Right Minor Column (Registered Editor Accounts)
            GraphiteCard(theme: theme, padding: 16) {
                HStack {
                    Text("접속 허용 계정")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundColor(theme.primaryText)
                    Spacer()
                    if vm.hostHasAccounts {
                        Button("계정 추가") {
                            onOpenAddUser()
                        }
                        .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                    }
                }

                if vm.hostUsers.isEmpty {
                    Text("등록된 계정이 없습니다. 좌측에서 관리자 계정을 먼저 생성해 주세요.")
                        .font(.system(size: 12))
                        .foregroundColor(theme.mutedText)
                } else {
                    VStack(spacing: 0) {
                        ForEach(Array(vm.hostUsers.enumerated()), id: \.element.id) { idx, user in
                            if idx > 0 {
                                Rectangle()
                                    .fill(theme.hairline)
                                    .frame(height: 1)
                            }
                            HStack(spacing: 8) {
                                Image(systemName: "person")
                                    .font(.system(size: 13, weight: .medium))
                                    .foregroundColor(theme.mutedText)
                                    .frame(width: 20)
                                    .accessibilityHidden(true)
                                Text(user.username)
                                    .font(.system(size: 13, weight: .medium))
                                    .foregroundColor(theme.primaryText)
                                Text(user.role == "admin" ? "관리자" : "편집자")
                                    .font(.system(size: 12))
                                    .foregroundColor(theme.mutedText)
                                Spacer()
                                if vm.hostUsers.count > 1 {
                                    Button("삭제") {
                                        Task { await vm.deleteHostAccount(username: user.username) }
                                    }
                                    .font(.system(size: 12, weight: .medium))
                                    .foregroundColor(theme.danger)
                                    .buttonStyle(.plain)
                                }
                            }
                            .frame(height: 36)
                        }
                    }
                }
            }
            .frame(width: 280)
        }
    }

    private var remoteModeColumns: some View {
        HStack(alignment: .top, spacing: 16) {
            // Left Major Column: Login Form
            GraphiteCard(theme: theme, padding: 16) {
                Text("호스트 본체 로그인")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundColor(theme.primaryText)

                Text("여기서 한 번 로그인하면 Premiere Pro 내부 플러그인에도 연결 세션이 자동으로 적용됩니다.")
                    .font(.system(size: 12))
                    .foregroundColor(theme.secondaryText)

                VStack(alignment: .leading, spacing: 8) {
                    FormFieldLabel(theme: theme, title: "호스트 연동 코드 또는 주소")
                    TextField("HSB-... 또는 http://100.x.y.z:19765", text: $vm.remoteHostInput)
                        .textFieldStyle(.plain)
                        .font(.system(size: 13, design: .monospaced))
                        .padding(.horizontal, 12)
                        .frame(height: 32)
                        .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))

                    HStack(spacing: 12) {
                        VStack(alignment: .leading, spacing: 4) {
                            FormFieldLabel(theme: theme, title: "아이디")
                            TextField("아이디 입력", text: $vm.loginUsername)
                                .textFieldStyle(.plain)
                                .font(.system(size: 13))
                                .padding(.horizontal, 12)
                                .frame(height: 32)
                                .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                        }

                        VStack(alignment: .leading, spacing: 4) {
                            FormFieldLabel(theme: theme, title: "비밀번호")
                            SecureField("비밀번호 입력", text: $remotePass)
                                .textFieldStyle(.plain)
                                .font(.system(size: 13))
                                .padding(.horizontal, 12)
                                .frame(height: 32)
                                .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                        }
                    }
                }

                // Single Primary CTA
                HStack(spacing: 8) {
                    if vm.isRemoteAuthenticated {
                        Button("연결 해제") {
                            vm.logoutRemoteSession()
                        }
                        .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                    }
                    Button(vm.isRemoteAuthenticated ? "다시 연결" : "로그인 및 연동") {
                        Task {
                            await vm.loginToHost(
                                rawCodeOrUrl: vm.remoteHostInput.isEmpty ? vm.resolvedHostUrl : vm.remoteHostInput,
                                username: vm.loginUsername,
                                password: remotePass
                            )
                        }
                    }
                    .buttonStyle(PrimaryActionButtonStyle(theme: theme))
                    .disabled(vm.isBusy)
                }
            }
            .frame(maxWidth: .infinity)

            // Right Minor Column: Auto-Discovery & Default Workspace
            VStack(spacing: 16) {
                GraphiteCard(theme: theme, padding: 16) {
                    HStack {
                        Text("주변 호스트 맥 찾기")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(theme.primaryText)
                        Spacer()
                        Button(vm.isDiscoveringHosts ? "검색 중" : "자동 검색") {
                            Task { await vm.discoverNearbyHosts() }
                        }
                        .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                        .disabled(vm.isDiscoveringHosts)
                    }

                    if vm.discoveredHosts.isEmpty {
                        Text("같은 와이파이·사내망에 있는 호스트 맥을 자동으로 찾아 표시합니다.")
                            .font(.system(size: 12))
                            .foregroundColor(theme.mutedText)
                    } else {
                        VStack(spacing: 0) {
                            ForEach(Array(vm.discoveredHosts.enumerated()), id: \.element.id) { idx, host in
                                if idx > 0 {
                                    Rectangle().fill(theme.hairline).frame(height: 1)
                                }
                                Button {
                                    vm.remoteHostInput = host.url
                                    vm.resolvedHostUrl = host.url
                                } label: {
                                    HStack(spacing: 8) {
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(host.hostname)
                                                .font(.system(size: 13, weight: .medium))
                                                .foregroundColor(theme.primaryText)
                                            Text(host.url)
                                                .font(.system(size: 12, design: .monospaced))
                                                .foregroundColor(theme.mutedText)
                                        }
                                        Spacer()
                                        Image(systemName: "chevron.right")
                                            .font(.system(size: 12, weight: .medium))
                                            .foregroundColor(theme.mutedText)
                                            .accessibilityHidden(true)
                                    }
                                    .padding(.vertical, 6)
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                }

                GraphiteCard(theme: theme, padding: 16) {
                    Text("기본 로컬 작업 루트 폴더")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundColor(theme.primaryText)
                    SignaturePathToken(theme: theme, rawPath: vm.remoteWorkspaceRoot)
                    Button("작업 폴더 변경") {
                        if let picked = vm.chooseLocalFolder(initialPath: vm.remoteWorkspaceRoot) {
                            vm.remoteWorkspaceRoot = picked
                        }
                    }
                    .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                }
            }
            .frame(width: 288)
        }
    }
}

// MARK: - Section 2: 작업 환경 동기화 (Fonts, MOGRTs, LUTs, Presets, Plugins)

struct EnvironmentSyncSectionView: View {
    @ObservedObject var vm: BridgeViewModel
    let theme: GraphiteTheme

    private let categoryRows: [(key: String, title: String, desc: String, symbol: String)] = [
        ("fonts", "설치된 폰트", "사용자 및 공용 설치 서체를 ~/Library/Fonts에 복제합니다.", "textformat"),
        ("mogrts", "자막 및 모션 템플릿 (.mogrt)", "Premiere Pro 로컬 모션 그래픽 템플릿을 동기화합니다.", "rectangle.3.group"),
        ("luts", "색보정 필터 (Lumetri LUT)", "Technical 및 Creative 커스텀 LUT 파일을 복제합니다.", "slider.horizontal.3"),
        ("presets", "이펙트 프리셋 및 단축키", "기존 프로필을 백업한 뒤 프리셋(.prfpset)과 단축키(.kys)를 맞춥니다.", "command"),
        ("plugins", "외부 비디오·오디오 플러그인", "버전 일치 여부를 점검하고 포터블 플러그인 번들을 복사합니다.", "puzzlepiece.extension")
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            GraphiteCard(theme: theme, padding: 16) {
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("호스트 맥의 편집 환경을 이 맥에 동일하게 맞춥니다")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(theme.primaryText)
                        Text("자막 폰트 깨짐이나 템플릿·프리셋 누락 없이 호스트와 동일한 상태로 편집할 수 있습니다.")
                            .font(.system(size: 12))
                            .foregroundColor(theme.secondaryText)
                    }
                    Spacer()
                }

                VStack(spacing: 0) {
                    ForEach(Array(categoryRows.enumerated()), id: \.element.key) { idx, cat in
                        if idx > 0 {
                            Rectangle()
                                .fill(theme.hairline)
                                .frame(height: 1)
                        }
                        let isChecked = vm.selectedEnvCategories.contains(cat.key)
                        let diff = vm.envSummary[cat.key]
                        let hostCnt = diff?.host_total ?? (vm.hostEnvCounts[cat.key] ?? 0)
                        let needCnt = diff?.need_auto_migrate ?? 0

                        Button {
                            if isChecked {
                                vm.selectedEnvCategories.remove(cat.key)
                            } else {
                                vm.selectedEnvCategories.insert(cat.key)
                            }
                        } label: {
                            HStack(spacing: 12) {
                                Image(systemName: isChecked ? "checkmark.square.fill" : "square")
                                    .font(.system(size: 15, weight: .medium))
                                    .foregroundColor(isChecked ? theme.accent : theme.mutedText)
                                    .frame(width: 20)
                                    .accessibilityHidden(true)

                                Image(systemName: cat.symbol)
                                    .font(.system(size: 14, weight: .medium))
                                    .foregroundColor(theme.mutedText)
                                    .frame(width: 20)
                                    .accessibilityHidden(true)

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(cat.title)
                                        .font(.system(size: 13, weight: .medium))
                                        .foregroundColor(theme.primaryText)
                                    Text(cat.desc)
                                        .font(.system(size: 12))
                                        .foregroundColor(theme.secondaryText)
                                }

                                Spacer()

                                if diff != nil {
                                    Text(needCnt > 0 ? "동기화 대상 \(needCnt)개 / 전체 \(hostCnt)개" : "일치함 (\(hostCnt)개)")
                                        .font(.system(size: 12, weight: .medium).monospacedDigit())
                                        .foregroundColor(needCnt > 0 ? theme.primaryText : theme.mutedText)
                                } else {
                                    Text("호스트 \(hostCnt)개")
                                        .font(.system(size: 12).monospacedDigit())
                                        .foregroundColor(theme.mutedText)
                                }
                            }
                            .padding(.vertical, 10)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }

                if !vm.manualPluginWarnings.isEmpty {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 6) {
                            Image(systemName: "info.circle")
                                .font(.system(size: 13))
                                .foregroundColor(theme.secondaryText)
                                .accessibilityHidden(true)
                            Text("전용 라이선스 인스톨러로 직접 설치해야 하는 상용 플러그인")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(theme.primaryText)
                        }
                        Text(vm.manualPluginWarnings.joined(separator: ", "))
                            .font(.system(size: 12))
                            .foregroundColor(theme.secondaryText)
                    }
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                }

                // Bottom Dual Action Bar (1:1 Equal Columns, Single Primary CTA)
                HStack(spacing: 12) {
                    Button("호스트 환경과 비교") {
                        Task { await vm.compareEnvironmentWithHost() }
                    }
                    .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                    .disabled(vm.isBusy)

                    Button("선택 항목 동기화 (\(vm.selectedEnvCategories.count)개 분류)") {
                        Task { await vm.runEnvironmentMigration() }
                    }
                    .buttonStyle(PrimaryActionButtonStyle(theme: theme))
                    .disabled(vm.selectedEnvCategories.isEmpty || vm.isBusy)
                }
            }

            Spacer(minLength: 0)
        }
        .padding(20)
    }
}

// MARK: - Section 3: 호스트 파일 탐색 (2-Click Range Selection, Context Menu, Custom Paths)

struct HostBrowserSectionView: View {
    @ObservedObject var vm: BridgeViewModel
    let theme: GraphiteTheme
    let onOpenNewFolder: () -> Void
    let onConfirmBulkImport: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            // Row 1: Root Shortcut + Path Token + Up / New Folder / Set Import Target
            HStack(spacing: 8) {
                if !vm.hostRoots.isEmpty {
                    Menu {
                        ForEach(vm.hostRoots) { root in
                            let cleanLabel = root.label.replacingOccurrences(
                                of: "^[^\\p{L}\\p{N}]+",
                                with: "",
                                options: .regularExpression
                            )
                            Button(cleanLabel) {
                                Task { await vm.browseHostDirectory(root.path) }
                            }
                        }
                    } label: {
                        HStack(spacing: 6) {
                            Text("위치 이동")
                                .font(.system(size: 12, weight: .medium))
                            Image(systemName: "chevron.down")
                                .font(.system(size: 11, weight: .medium))
                        }
                        .foregroundColor(theme.primaryText)
                        .padding(.horizontal, 12)
                        .frame(height: 32)
                        .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                    }
                    .menuStyle(.borderlessButton)
                    .fixedSize()
                }

                SignaturePathToken(theme: theme, rawPath: vm.currentBrowsePath)

                Button("상위 폴더") {
                    Task { await vm.browseHostDirectory(vm.parentBrowsePath) }
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                .disabled(vm.parentBrowsePath.isEmpty)

                Button("새 폴더") {
                    onOpenNewFolder()
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                .disabled(vm.currentBrowsePath.isEmpty)

                Button("수신 폴더로 지정") {
                    vm.customHostImportDir = vm.currentBrowsePath
                    vm.statusNotice = "현재 폴더를 신규 추가 파일의 호스트 저장 경로로 지정했습니다."
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                .disabled(vm.currentBrowsePath.isEmpty)
            }

            // Row 2: Top Auxiliary Selection Bar (Guide Standard 1:1:1 Equal Columns, Partial Selection Only)
            HStack(spacing: 8) {
                Button("미디어 항목 선택") {
                    vm.selectAllMediaItems()
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                .disabled(vm.selectableMediaEntries.isEmpty)

                Button(vm.isRangeMode ? "구간 취소" : "구간 선택") {
                    vm.isRangeMode.toggle()
                    vm.rangeStartIndex = nil
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme, isActiveToggle: vm.isRangeMode))
                .disabled(vm.selectableMediaEntries.isEmpty)

                Button("선택 해제") {
                    vm.clearMediaSelection()
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                .disabled(vm.selectedFilePaths.isEmpty)
            }

            if vm.isRangeMode {
                HStack(spacing: 8) {
                    Image(systemName: "arrow.left.and.right")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(theme.accent)
                        .accessibilityHidden(true)
                    if let startIdx = vm.rangeStartIndex, startIdx < vm.fsEntries.count {
                        Text("끝 항목을 선택해 주세요 (시작: \(vm.fsEntries[startIdx].name))")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundColor(theme.primaryText)
                    } else {
                        Text("시작 항목을 선택해 주세요.")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundColor(theme.primaryText)
                    }
                    Spacer()
                }
                .padding(.horizontal, 12)
                .frame(height: 32)
                .background(RoundedRectangle(cornerRadius: 8).fill(theme.card))
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.accent.opacity(0.4), lineWidth: 1))
            }

            // File Table List (Virtualized LazyVStack inside Card Surface, Inset 1pt Hairline)
            ScrollView {
                LazyVStack(spacing: 0) {
                    if vm.fsEntries.isEmpty {
                        HStack {
                            Text("표시할 항목이 없습니다.")
                                .font(.system(size: 13))
                                .foregroundColor(theme.mutedText)
                            Spacer()
                        }
                        .padding(16)
                    } else {
                        ForEach(Array(vm.fsEntries.enumerated()), id: \.element.id) { idx, entry in
                            if idx > 0 {
                                Rectangle()
                                    .fill(theme.hairline)
                                    .frame(height: 1)
                                    .padding(.horizontal, 16)
                            }
                            fileRowView(index: idx, entry: entry)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(theme.card))
            .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(theme.hairline, lineWidth: 1))

            // Bottom Execution Bar (Guide Standard: Equal 2-Column Split, Disabled on 0 Selected)
            HStack(spacing: 12) {
                let totalMediaCnt = vm.selectableMediaEntries.count
                Button(totalMediaCnt > 0 ? "폴더 전체 가져오기 (\(totalMediaCnt)개)" : "폴더 전체 가져오기") {
                    if totalMediaCnt > 30 {
                        onConfirmBulkImport()
                    } else {
                        let paths = vm.selectableMediaEntries.map(\.path)
                        Task { await vm.downloadSelectedFilesFromBrowser(paths: paths) }
                    }
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                .disabled(totalMediaCnt == 0 || vm.isBusy)

                let selCnt = vm.selectedFilePaths.count
                Button(selCnt > 0 ? "선택 가져오기 (\(selCnt)개)" : "선택 항목 가져오기") {
                    Task { await vm.downloadSelectedFilesFromBrowser(paths: Array(vm.selectedFilePaths)) }
                }
                .buttonStyle(PrimaryActionButtonStyle(theme: theme))
                .disabled(selCnt == 0 || vm.isBusy)
            }
        }
        .padding(20)
        .task {
            if vm.hostRoots.isEmpty {
                await vm.loadHostRoots()
            }
        }
    }

    @ViewBuilder
    private func fileRowView(index: Int, entry: HostFsEntry) -> some View {
        let isSelected = vm.selectedFilePaths.contains(entry.path)
        HStack(spacing: 10) {
            if entry.kind == "dir" {
                Image(systemName: "folder")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundColor(theme.mutedText)
                    .frame(width: 20)
                    .accessibilityHidden(true)
                Text(entry.name)
                    .font(.system(size: 13, weight: .medium))
                    .foregroundColor(theme.primaryText)
                    .lineLimit(1)
                Spacer()
                Image(systemName: "chevron.right")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundColor(theme.mutedText)
                    .accessibilityHidden(true)
            } else if entry.kind == "prproj" {
                Image(systemName: "film.stack")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundColor(theme.accent)
                    .frame(width: 20)
                    .accessibilityHidden(true)
                Text(entry.name)
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(theme.primaryText)
                    .lineLimit(1)
                Spacer()
                Text(entry.size_human)
                    .font(.system(size: 12, design: .monospaced).monospacedDigit())
                    .foregroundColor(theme.mutedText)
                Button(vm.role == "host" ? "원격 패키지 준비" : "원격 편집으로 열기") {
                    Task {
                        if vm.role == "host" {
                            await vm.prepareHostPrprojFile(entry.path)
                        } else {
                            await vm.openHostProjectOnRemote(entry.path)
                        }
                    }
                }
                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
            } else {
                Image(systemName: isSelected ? "checkmark.square.fill" : "square")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundColor(isSelected ? theme.accent : theme.mutedText)
                    .frame(width: 20)
                    .accessibilityHidden(true)

                Image(systemName: symbolForMediaKind(entry.kind))
                    .font(.system(size: 13, weight: .medium))
                    .foregroundColor(theme.mutedText)
                    .frame(width: 20)
                    .accessibilityHidden(true)

                Text(entry.name)
                    .font(.system(size: 13))
                    .foregroundColor(theme.primaryText)
                    .lineLimit(1)

                Spacer()

                Text(entry.size_human)
                    .font(.system(size: 12, design: .monospaced).monospacedDigit())
                    .foregroundColor(theme.mutedText)
            }
        }
        .padding(.horizontal, 16)
        .frame(height: 36)
        .background(isSelected ? theme.raised.opacity(0.65) : Color.clear)
        .contentShape(Rectangle())
        .onTapGesture {
            if entry.kind == "dir" {
                Task { await vm.browseHostDirectory(entry.path) }
            } else if entry.kind != "prproj" {
                vm.handleMediaRowClick(indexInAll: index, entry: entry)
            }
        }
        .contextMenu {
            if entry.kind != "dir" && entry.kind != "prproj" {
                Button("이 항목부터 끝까지 선택") { vm.selectFromIndexToEnd(index) }
                Button("처음부터 이 항목까지 선택") { vm.selectFromStartToIndex(index) }
                Divider()
                Button("이 항목부터 끝까지 선택 해제") { vm.deselectFromIndexToEnd(index) }
            }
        }
    }

    private func symbolForMediaKind(_ kind: String) -> String {
        switch kind {
        case "video": return "video"
        case "audio": return "waveform"
        case "image": return "photo"
        default: return "doc"
        }
    }
}

// MARK: - Section 4: 프로젝트 및 렌더링 (Custom Per-Project Folders, 3-Step Adaptive Proxy, Render Queue)

struct ProjectsAndRenderSectionView: View {
    @ObservedObject var vm: BridgeViewModel
    let theme: GraphiteTheme

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                HStack(alignment: .top, spacing: 16) {
                    // Left Major Column: Per-Project Custom Directory & Proxy Rules
                    GraphiteCard(theme: theme, padding: 16) {
                        Text("작업별 파일 저장 위치 및 프록시 규칙")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(theme.primaryText)

                        VStack(alignment: .leading, spacing: 8) {
                            FormFieldLabel(theme: theme, title: "이 맥의 개별 프로젝트 작업 폴더 (비워두면 기본 작업 루트 사용)")
                            HStack(spacing: 8) {
                                SignaturePathToken(
                                    theme: theme,
                                    rawPath: vm.customLocalProjectDir.isEmpty ? vm.remoteWorkspaceRoot : vm.customLocalProjectDir
                                )
                                Button("폴더 지정") {
                                    if let p = vm.chooseLocalFolder(initialPath: vm.remoteWorkspaceRoot) {
                                        vm.customLocalProjectDir = p
                                    }
                                }
                                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                            }

                            FormFieldLabel(theme: theme, title: "클라이언트 신규 추가 파일이 저장될 호스트 폴더 경로")
                            HStack(spacing: 8) {
                                TextField("예: 03_추가소스 또는 /Volumes/SSD/50회/추가미디어", text: $vm.customHostImportDir)
                                    .textFieldStyle(.plain)
                                    .font(.system(size: 12, design: .monospaced))
                                    .padding(.horizontal, 12)
                                    .frame(height: 32)
                                    .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                                    .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))

                                Button("호스트 탐색") {
                                    vm.selectedSection = .browser
                                }
                                .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                            }

                            Toggle(isOn: $vm.organizeImportsByType) {
                                Text("지정된 호스트 폴더 안에 Video / Audio / Graphics 하위 폴더 자동 분류")
                                    .font(.system(size: 12))
                                    .foregroundColor(theme.primaryText)
                            }
                            .toggleStyle(.checkbox)

                            // Guide 5-C: Adaptive 3-Step Unambiguous Labels
                            FormFieldLabel(theme: theme, title: "프록시 변환 기준")
                            Picker("", selection: $vm.proxyModeOption) {
                                Text("자동 · 15MB 초과 원본 영상만 720p HD 프록시 생성").tag("720p_h264")
                                Text("켜기 · 모든 원본 영상을 540p 경량 프록시로 변환").tag("540p_h264")
                                Text("켜기 · ProRes 422 편집 전용 프록시로 변환").tag("prores_proxy")
                            }
                            .labelsHidden()
                            .frame(maxWidth: .infinity)
                        }
                    }
                    .frame(maxWidth: .infinity)

                    // Right Minor Column: Prepare New Host Project & Export Preset
                    GraphiteCard(theme: theme, padding: 16) {
                        Text("호스트 출력 화질 및 패키지 등록")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(theme.primaryText)

                        FormFieldLabel(theme: theme, title: "원격 고화질 렌더링 출력 프리셋")
                        if vm.exportPresets.isEmpty {
                            Text("호스트에 연결하면 Adobe Media Encoder 프리셋 목록이 표시됩니다.")
                                .font(.system(size: 12))
                                .foregroundColor(theme.mutedText)
                        } else {
                            Picker("", selection: $vm.selectedPresetId) {
                                ForEach(vm.exportPresets) { p in
                                    Text(p.label).tag(p.id)
                                }
                            }
                            .labelsHidden()
                        }

                        if vm.role == "host" {
                            Divider().opacity(0.3)
                            Text("이 본체 맥의 기존 .prproj 프로젝트를 선택해 원격 편집용 프록시 패키지를 미리 생성합니다.")
                                .font(.system(size: 12))
                                .foregroundColor(theme.secondaryText)

                            Button("호스트 프로젝트 파일 선택") {
                                if let prproj = vm.chooseLocalPrprojFile() {
                                    Task { await vm.prepareHostPrprojFile(prproj) }
                                }
                            }
                            .buttonStyle(PrimaryActionButtonStyle(theme: theme))
                            .disabled(vm.isBusy)
                        }
                    }
                    .frame(width: 296)
                }

                // Registered Remote Projects List
                GraphiteCard(theme: theme, padding: 16) {
                    Text("원격 편집 프로젝트 목록")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundColor(theme.primaryText)

                    if vm.projects.isEmpty {
                        Text("등록된 프로젝트가 없습니다. 호스트 파일 탐색 탭에서 기존 .prproj 파일을 선택해 바로 열 수 있습니다.")
                            .font(.system(size: 12))
                            .foregroundColor(theme.mutedText)
                    } else {
                        VStack(spacing: 0) {
                            ForEach(Array(vm.projects.enumerated()), id: \.element.id) { idx, proj in
                                if idx > 0 {
                                    Rectangle().fill(theme.hairline).frame(height: 1)
                                }
                                HStack(spacing: 12) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(proj.name)
                                            .font(.system(size: 13, weight: .semibold))
                                            .foregroundColor(theme.primaryText)
                                        Text("영상 \(proj.video_count)개 · 에셋 \(proj.asset_count)개 · 원본 \(proj.total_original_human) → 프록시 \(proj.total_remote_human) (-\(String(format: "%.1f", proj.bandwidth_savings_pct))%)")
                                            .font(.system(size: 12).monospacedDigit())
                                            .foregroundColor(theme.secondaryText)
                                    }
                                    Spacer()
                                    if vm.role == "remote" {
                                        Button("가져와 열기") {
                                            Task { await vm.pullRegisteredProject(proj.project_id) }
                                        }
                                        .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                                    }
                                    Button("호스트 렌더링") {
                                        Task { await vm.requestRemoteRender(projectId: proj.project_id) }
                                    }
                                    .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                                }
                                .padding(.vertical, 8)
                            }
                        }
                    }
                }

                // Render Queue List (Auto-hidden when empty to prevent dead dummy clutter)
                if !vm.renderJobs.isEmpty {
                    GraphiteCard(theme: theme, padding: 16) {
                        Text("호스트 고화질 렌더링 내역")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(theme.primaryText)

                        VStack(spacing: 0) {
                            ForEach(Array(vm.renderJobs.enumerated()), id: \.element.id) { idx, job in
                                if idx > 0 {
                                    Rectangle().fill(theme.hairline).frame(height: 1)
                                }
                                HStack(spacing: 12) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text("\(job.project_name) · \(job.sequence_name.isEmpty ? "활성 시퀀스" : job.sequence_name)")
                                            .font(.system(size: 13, weight: .medium))
                                            .foregroundColor(theme.primaryText)
                                        Text(job.preset_label)
                                            .font(.system(size: 12))
                                            .foregroundColor(theme.secondaryText)
                                    }
                                    Spacer()
                                    if job.status == "completed" {
                                        Button("완성본 MP4 저장 (\(job.output_size_human))") {
                                            vm.openRenderDownloadInBrowser(jobId: job.job_id)
                                        }
                                        .buttonStyle(SecondaryActionButtonStyle(theme: theme, fixedWidth: true))
                                    } else {
                                        Text("\(job.message) (\(job.percent)%)")
                                            .font(.system(size: 12).monospacedDigit())
                                            .foregroundColor(theme.secondaryText)
                                    }
                                }
                                .padding(.vertical, 8)
                            }
                        }
                    }
                }
            }
            .padding(20)
        }
    }
}

// MARK: - Unified Auto-Height Modal Sheets (WRAP Content Height, Esc Cancel, Focus Trap)

struct AddUserSheetView: View {
    @ObservedObject var vm: BridgeViewModel
    let theme: GraphiteTheme
    @Environment(\.dismiss) private var dismiss

    @State private var username: String = ""
    @State private var password: String = ""
    @State private var displayName: String = ""
    @State private var errText: String = ""
    @FocusState private var isUserFocused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("새 작업자 계정 추가")
                .font(.system(size: 15, weight: .semibold))
                .foregroundColor(theme.primaryText)

            VStack(alignment: .leading, spacing: 8) {
                FormFieldLabel(theme: theme, title: "아이디")
                TextField("예: editor01", text: $username)
                    .textFieldStyle(.plain)
                    .font(.system(size: 13))
                    .padding(.horizontal, 12)
                    .frame(height: 32)
                    .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                    .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                    .focused($isUserFocused)
                    .onChange(of: username) { _, _ in errText = "" }

                FormFieldLabel(theme: theme, title: "표시 이름 (선택)")
                TextField("예: 김편집", text: $displayName)
                    .textFieldStyle(.plain)
                    .font(.system(size: 13))
                    .padding(.horizontal, 12)
                    .frame(height: 32)
                    .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                    .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))

                FormFieldLabel(theme: theme, title: "비밀번호 (4자 이상)")
                SecureField("비밀번호 입력", text: $password)
                    .textFieldStyle(.plain)
                    .font(.system(size: 13))
                    .padding(.horizontal, 12)
                    .frame(height: 32)
                    .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                    .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                    .onChange(of: password) { _, _ in errText = "" }
            }

            if !errText.isEmpty {
                Text(errText)
                    .font(.system(size: 12))
                    .foregroundColor(theme.danger)
            }

            HStack(spacing: 12) {
                Button("취소") { dismiss() }
                    .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                    .keyboardShortcut(.cancelAction)

                Button("계정 추가") {
                    let u = username.trimmingCharacters(in: .whitespacesAndNewlines)
                    if u.count < 2 { errText = "아이디는 2자 이상 입력해 주세요."; return }
                    if password.count < 4 { errText = "비밀번호는 4자 이상 입력해 주세요."; return }
                    Task {
                        let ok = await vm.createOrAddHostAccount(username: u, password: password, displayName: displayName, isInitialSetup: false)
                        if ok { dismiss() } else { errText = vm.errorNotice }
                    }
                }
                .buttonStyle(PrimaryActionButtonStyle(theme: theme))
            }
        }
        .padding(20)
        .frame(width: 440)
        .background(theme.card)
        .onAppear { isUserFocused = true }
    }
}

struct NewFolderSheetView: View {
    @ObservedObject var vm: BridgeViewModel
    let theme: GraphiteTheme
    @Environment(\.dismiss) private var dismiss

    @State private var folderName: String = ""
    @State private var errText: String = ""
    @FocusState private var isFocused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("호스트 새 작업 폴더 만들기")
                .font(.system(size: 15, weight: .semibold))
                .foregroundColor(theme.primaryText)

            SignaturePathToken(theme: theme, rawPath: vm.currentBrowsePath)

            VStack(alignment: .leading, spacing: 4) {
                FormFieldLabel(theme: theme, title: "새 폴더 이름")
                TextField("예: 50회_원격추가소스", text: $folderName)
                    .textFieldStyle(.plain)
                    .font(.system(size: 13))
                    .padding(.horizontal, 12)
                    .frame(height: 32)
                    .background(RoundedRectangle(cornerRadius: 8).fill(theme.raised))
                    .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(theme.hairline, lineWidth: 1))
                    .focused($isFocused)
                    .onChange(of: folderName) { _, _ in errText = "" }
            }

            if !errText.isEmpty {
                Text(errText)
                    .font(.system(size: 12))
                    .foregroundColor(theme.danger)
            }

            HStack(spacing: 12) {
                Button("취소") { dismiss() }
                    .buttonStyle(SecondaryActionButtonStyle(theme: theme))
                    .keyboardShortcut(.cancelAction)

                Button("폴더 생성") {
                    let clean = folderName.trimmingCharacters(in: .whitespacesAndNewlines)
                    if clean.isEmpty { errText = "폴더 이름을 입력해 주세요."; return }
                    Task {
                        let ok = await vm.createNewHostFolder(folderName: clean)
                        if ok { dismiss() } else { errText = vm.errorNotice }
                    }
                }
                .buttonStyle(PrimaryActionButtonStyle(theme: theme))
            }
        }
        .padding(20)
        .frame(width: 440)
        .background(theme.card)
        .onAppear { isFocused = true }
    }
}

#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <unistd.h>

@interface BridgeAppDelegate : NSObject <NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate>
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSStatusItem *statusItem;
@property (nonatomic, strong) NSURLSession *apiSession;
@property (nonatomic, strong) dispatch_queue_t daemonQueue;
@property (nonatomic, strong) dispatch_queue_t tccProbeQueue;
@property (nonatomic, assign) BOOL statusBarVisible;
@property (nonatomic, assign) BOOL cachedFullDiskAccess;
@property (nonatomic, assign) BOOL tccProbeInFlight;
@property (nonatomic, assign) NSTimeInterval lastTccProbeAt;
@property (nonatomic, copy) NSString *reviewDumpDir;
@property (nonatomic, copy) NSString *verifyCodeArg;
@end

@implementation BridgeAppDelegate

- (BOOL)applicationSupportsSecureRestorableState:(NSApplication *)app {
    return YES;
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    self.statusBarVisible = YES;

    NSURLSessionConfiguration *apiCfg = [NSURLSessionConfiguration ephemeralSessionConfiguration];
    apiCfg.requestCachePolicy = NSURLRequestReloadIgnoringLocalCacheData;
    apiCfg.URLCache = nil;
    apiCfg.timeoutIntervalForRequest = 30.0;
    apiCfg.timeoutIntervalForResource = 120.0;
    self.apiSession = [NSURLSession sessionWithConfiguration:apiCfg];
    self.daemonQueue = dispatch_queue_create("com.hs.premiere.bridge.daemonQueue", DISPATCH_QUEUE_SERIAL);
    self.tccProbeQueue = dispatch_queue_create("com.hs.premiere.bridge.tccProbeQueue", DISPATCH_QUEUE_SERIAL);
    self.cachedFullDiskAccess = NO;
    self.tccProbeInFlight = NO;
    self.lastTccProbeAt = 0.0;

    NSArray<NSString *> *args = [[NSProcessInfo processInfo] arguments];
    NSUInteger dumpIdx = [args indexOfObject:@"--dump-ui-review"];
    if (dumpIdx != NSNotFound && dumpIdx + 1 < args.count) {
        self.reviewDumpDir = args[dumpIdx + 1];
    }
    NSUInteger verIdx = [args indexOfObject:@"--verify-native-http"];
    if (verIdx != NSNotFound && verIdx + 1 < args.count) {
        self.verifyCodeArg = args[verIdx + 1];
    }

    [self setupMainMenu];
    if (!self.reviewDumpDir && !self.verifyCodeArg) {
        [self setupStatusBarItem];
    }
    [self setupWindowAndWebView];

    if (!self.reviewDumpDir && !self.verifyCodeArg) {
        [self syncBundledBackendFilesSilently];
        NSString *role = [self readSavedRole];
        [self ensureDaemonRunningForRole:role];
        [self scheduleBackgroundFullDiskAccessRefreshForced:YES];
    }
}

- (void)applicationDidBecomeActive:(NSNotification *)notification {
    if (!self.reviewDumpDir && !self.verifyCodeArg) {
        [self scheduleBackgroundFullDiskAccessRefreshForced:YES];
    }
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return NO;
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    if (!flag && self.window) {
        [self.window makeKeyAndOrderFront:nil];
    }
    return YES;
}

#pragma mark - Standard macOS Menu (Enables Cmd+C, Cmd+V, Cmd+X, Cmd+A, Cmd+W, Cmd+Q)

- (void)setupMainMenu {
    NSMenu *menubar = [[NSMenu alloc] init];

    // App Menu
    NSMenuItem *appMenuItem = [[NSMenuItem alloc] init];
    [menubar addItem:appMenuItem];
    NSMenu *appMenu = [[NSMenu alloc] init];
    [appMenu addItemWithTitle:@"HS Premiere Bridge 정보" action:@selector(orderFrontStandardAboutPanel:) keyEquivalent:@""];
    NSMenuItem *chkUpd = [[NSMenuItem alloc] initWithTitle:@"업데이트 확인..." action:@selector(menuCheckForUpdates:) keyEquivalent:@"u"];
    [chkUpd setTarget:self];
    [appMenu addItem:chkUpd];
    NSMenuItem *cfgUpd = [[NSMenuItem alloc] initWithTitle:@"업데이트 소스 설정..." action:@selector(menuOpenUpdateSettings:) keyEquivalent:@","];
    [cfgUpd setTarget:self];
    [appMenu addItem:cfgUpd];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:@"HS Premiere Bridge 종료" action:@selector(terminate:) keyEquivalent:@"q"];
    [appMenuItem setSubmenu:appMenu];

    // Edit Menu (Crucial for Cmd+V Paste & Cmd+C Copy in WKWebView)
    NSMenuItem *editMenuItem = [[NSMenuItem alloc] init];
    [menubar addItem:editMenuItem];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"편집"];
    [editMenu addItemWithTitle:@"실행 취소" action:@selector(undo:) keyEquivalent:@"z"];
    [editMenu addItemWithTitle:@"다시 실행" action:@selector(redo:) keyEquivalent:@"Z"];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItemWithTitle:@"오려두기" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"복사하기" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"붙여넣기" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"전체 선택" action:@selector(selectAll:) keyEquivalent:@"a"];
    [editMenuItem setSubmenu:editMenu];

    // View Menu
    NSMenuItem *viewMenuItem = [[NSMenuItem alloc] init];
    [menubar addItem:viewMenuItem];
    NSMenu *viewMenu = [[NSMenu alloc] initWithTitle:@"보기"];
    NSMenuItem *toggleStatus = [[NSMenuItem alloc] initWithTitle:@"하단 상태 표시줄 토글"
                                                          action:@selector(toggleBottomStatusBar:)
                                                   keyEquivalent:@"/"];
    [toggleStatus setTarget:self];
    [viewMenu addItem:toggleStatus];
    [viewMenuItem setSubmenu:viewMenu];

    // Window Menu
    NSMenuItem *winMenuItem = [[NSMenuItem alloc] init];
    [menubar addItem:winMenuItem];
    NSMenu *winMenu = [[NSMenu alloc] initWithTitle:@"윈도우"];
    [winMenu addItemWithTitle:@"닫기" action:@selector(performClose:) keyEquivalent:@"w"];
    [winMenu addItemWithTitle:@"최소화" action:@selector(performMiniaturize:) keyEquivalent:@"m"];
    [winMenuItem setSubmenu:winMenu];

    [NSApp setMainMenu:menubar];
}

- (void)setupStatusBarItem {
    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
    NSImage *img = [NSImage imageWithSystemSymbolName:@"arrow.left.arrow.right.square" accessibilityDescription:@"HS Premiere Bridge"];
    [img setTemplate:YES];
    self.statusItem.button.image = img;

    NSMenu *menu = [[NSMenu alloc] init];
    NSMenuItem *openItem = [[NSMenuItem alloc] initWithTitle:@"HS Premiere Bridge 열기" action:@selector(showMainWindow:) keyEquivalent:@""];
    [openItem setTarget:self];
    [menu addItem:openItem];
    NSMenuItem *updItem = [[NSMenuItem alloc] initWithTitle:@"업데이트 확인..." action:@selector(menuCheckForUpdates:) keyEquivalent:@""];
    [updItem setTarget:self];
    [menu addItem:updItem];
    [menu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *quitItem = [[NSMenuItem alloc] initWithTitle:@"종료" action:@selector(terminate:) keyEquivalent:@"q"];
    [menu addItem:quitItem];
    self.statusItem.menu = menu;
}

- (NSString *)currentAppVersionString {
    NSString *v = [[NSBundle mainBundle] infoDictionary][@"CFBundleShortVersionString"];
    return (v.length > 0) ? v : @"3.6.0";
}

- (void)menuCheckForUpdates:(id)sender {
    [self showMainWindow:sender];
    [self sendJSCallback:@"onMenuCheckForUpdates" dict:@{@"openSettings": @NO}];
}

- (void)menuOpenUpdateSettings:(id)sender {
    [self showMainWindow:sender];
    [self sendJSCallback:@"onMenuCheckForUpdates" dict:@{@"openSettings": @YES}];
}

- (void)showMainWindow:(id)sender {
    [NSApp activateIgnoringOtherApps:YES];
    [self.window makeKeyAndOrderFront:nil];
}

- (void)toggleBottomStatusBar:(id)sender {
    self.statusBarVisible = !self.statusBarVisible;
    NSString *js = [NSString stringWithFormat:@"window.NativeCallbacks && window.NativeCallbacks.onToggleStatusBar(%@);",
                    self.statusBarVisible ? @"true" : @"false"];
    [self.webView evaluateJavaScript:js completionHandler:nil];
}

#pragma mark - Window, Vibrancy Material & Transparent WKWebView

- (void)setupWindowAndWebView {
    NSRect initRect = NSMakeRect(0, 0, 980, 640);
    NSWindowStyleMask style = NSWindowStyleMaskTitled |
                              NSWindowStyleMaskClosable |
                              NSWindowStyleMaskMiniaturizable |
                              NSWindowStyleMaskResizable |
                              NSWindowStyleMaskFullSizeContentView;

    self.window = [[NSWindow alloc] initWithContentRect:initRect
                                              styleMask:style
                                                backing:NSBackingStoreBuffered
                                                  defer:NO];
    self.window.title = @"HS Premiere Bridge";
    self.window.titleVisibility = NSWindowTitleHidden;
    self.window.titlebarAppearsTransparent = YES;
    self.window.minSize = NSMakeSize(820, 560);
    if (!self.reviewDumpDir && !self.verifyCodeArg) {
        [self.window center];
        [self.window setFrameAutosaveName:@"HSPremiereBridgeMainWindow"];
    }

    NSView *container = [[NSView alloc] initWithFrame:initRect];
    container.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;

    // Left 232pt Native macOS Sidebar Vibrancy Material
    NSVisualEffectView *sidebarEffect = [[NSVisualEffectView alloc] initWithFrame:NSMakeRect(0, 0, 232, initRect.size.height)];
    sidebarEffect.material = NSVisualEffectMaterialSidebar;
    sidebarEffect.blendingMode = NSVisualEffectBlendingModeBehindWindow;
    sidebarEffect.state = NSVisualEffectStateFollowsWindowActiveState;
    sidebarEffect.autoresizingMask = NSViewHeightSizable | NSViewMaxXMargin;
    [container addSubview:sidebarEffect];

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    [cfg.userContentController addScriptMessageHandler:self name:@"nativeBridge"];

    self.webView = [[WKWebView alloc] initWithFrame:initRect configuration:cfg];
    self.webView.navigationDelegate = self;
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [self.webView setValue:@NO forKey:@"drawsBackground"];
    [container addSubview:self.webView];

    self.window.contentView = container;

    NSURL *uiURL = [self locateBundledUIHTML];
    if (uiURL) {
        [self.webView loadFileURL:uiURL allowingReadAccessToURL:[uiURL URLByDeletingLastPathComponent]];
    }

    [self.window makeKeyAndOrderFront:nil];
    if (!self.reviewDumpDir && !self.verifyCodeArg) {
        [NSApp activateIgnoringOtherApps:YES];
    }
}

- (NSURL *)locateBundledUIHTML {
    NSURL *res = [[NSBundle mainBundle] resourceURL];
    if (res) {
        NSURL *bundled = [res URLByAppendingPathComponent:@"ui/app_ui.html"];
        if ([[NSFileManager defaultManager] fileExistsAtPath:bundled.path]) {
            return bundled;
        }
    }
    NSString *devPath = @"/Users/admin/Documents/Gemini/HS-Premiere-Remote-Bridge/macos-app/ui/app_ui.html";
    if ([[NSFileManager defaultManager] fileExistsAtPath:devPath]) {
        return [NSURL fileURLWithPath:devPath];
    }
    return nil;
}

- (NSString *)locatePayloadRoot {
    NSURL *res = [[NSBundle mainBundle] resourceURL];
    if (res) {
        NSString *p = [[res URLByAppendingPathComponent:@"payload"] path];
        if ([[NSFileManager defaultManager] fileExistsAtPath:[p stringByAppendingPathComponent:@"server/bridge_daemon.py"]]) {
            return p;
        }
    }
    NSString *dev = @"/Users/admin/Documents/Gemini/HS-Premiere-Remote-Bridge";
    if ([[NSFileManager defaultManager] fileExistsAtPath:[dev stringByAppendingPathComponent:@"server/bridge_daemon.py"]]) {
        return dev;
    }
    return nil;
}

#pragma mark - Plugin Installer, Daemon Spawner & Shared Session

- (BOOL)isPluginInstalledLocally {
    NSString *home = NSHomeDirectory();
    NSString *manifest = [home stringByAppendingPathComponent:@"Library/Application Support/Adobe/CEP/extensions/com.hs.premiere.remotebridge/CSXS/manifest.xml"];
    NSString *daemon = [home stringByAppendingPathComponent:@".hs_premiere_remote_bridge/server/bridge_daemon.py"];
    NSFileManager *fm = [NSFileManager defaultManager];
    return [fm fileExistsAtPath:manifest] && [fm fileExistsAtPath:daemon];
}

- (NSDictionary *)readSharedSessionDict {
    NSString *sessFile = [NSHomeDirectory() stringByAppendingPathComponent:@".hs_premiere_remote_bridge/client_session.json"];
    NSData *d = [NSData dataWithContentsOfFile:sessFile];
    if (!d) return @{};
    NSDictionary *dict = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
    return [dict isKindOfClass:[NSDictionary class]] ? dict : @{};
}

- (NSString *)readSavedRole {
    NSDictionary *s = [self readSharedSessionDict];
    NSString *r = s[@"role"];
    return (r.length > 0) ? r : @"host";
}

- (void)writeSharedSessionDict:(NSDictionary *)updates {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@".hs_premiere_remote_bridge"];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    NSMutableDictionary *merged = [[self readSharedSessionDict] mutableCopy];
    [merged addEntriesFromDictionary:updates];
    merged[@"writer"] = @"mac_app";
    merged[@"updated_at"] = @((NSInteger)[[NSDate date] timeIntervalSince1970]);
    NSData *data = [NSJSONSerialization dataWithJSONObject:merged options:NSJSONWritingPrettyPrinted error:nil];
    [data writeToFile:[dir stringByAppendingPathComponent:@"client_session.json"] atomically:YES];
}

- (void)syncBundledBackendFilesSilently {
    NSString *payload = [self locatePayloadRoot];
    if (!payload) return;
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *home = NSHomeDirectory();
    NSString *appHome = [home stringByAppendingPathComponent:@".hs_premiere_remote_bridge"];
    NSString *serverDst = [appHome stringByAppendingPathComponent:@"server"];
    NSString *serverSrc = [payload stringByAppendingPathComponent:@"server"];

    if ([fm fileExistsAtPath:serverSrc]) {
        [fm createDirectoryAtPath:serverDst withIntermediateDirectories:YES attributes:nil error:nil];
        for (NSString *oldFn in [fm contentsOfDirectoryAtPath:serverDst error:nil]) {
            if ([oldFn hasSuffix:@".py"]) {
                [fm removeItemAtPath:[serverDst stringByAppendingPathComponent:oldFn] error:nil];
            }
        }
        for (NSString *fn in [fm contentsOfDirectoryAtPath:serverSrc error:nil]) {
            if ([fn hasSuffix:@".py"]) {
                NSString *dstFile = [serverDst stringByAppendingPathComponent:fn];
                [fm copyItemAtPath:[serverSrc stringByAppendingPathComponent:fn] toPath:dstFile error:nil];
            }
        }
        NSString *binDstDir = [appHome stringByAppendingPathComponent:@"bin"];
        [fm createDirectoryAtPath:binDstDir withIntermediateDirectories:YES attributes:nil error:nil];
        for (NSString *binName in @[@"HSPremiereFluidEngine", @"cloudflared"]) {
            NSString *bundledBin = [payload stringByAppendingPathComponent:[@"bin" stringByAppendingPathComponent:binName]];
            if ([fm fileExistsAtPath:bundledBin]) {
                NSString *binDst = [binDstDir stringByAppendingPathComponent:binName];
                if ([binName isEqualToString:@"HSPremiereFluidEngine"] || ![fm fileExistsAtPath:binDst]) {
                    [fm removeItemAtPath:binDst error:nil];
                    if ([fm copyItemAtPath:bundledBin toPath:binDst error:nil]) {
                        [fm setAttributes:@{NSFilePosixPermissions: @(0755)} ofItemAtPath:binDst error:nil];
                    }
                }
            }
        }
    }

    // Premiere Pro CEP 확장도 앱 실행 시 항상 동일 최신 버전(v3.0.0)으로 자동 동기화하여 앱↔플러그인 버전 불일치 원천 차단
    for (int v = 8; v <= 14; v++) {
        NSTask *t = [[NSTask alloc] init];
        t.executableURL = [NSURL fileURLWithPath:@"/usr/bin/defaults"];
        t.arguments = @[@"write", [NSString stringWithFormat:@"com.adobe.CSXS.%d", v], @"PlayerDebugMode", @"1"];
        [t launchAndReturnError:nil];
        [t waitUntilExit];
    }

    NSString *cepRoot = [home stringByAppendingPathComponent:@"Library/Application Support/Adobe/CEP/extensions"];
    NSString *cepDst = [cepRoot stringByAppendingPathComponent:@"com.hs.premiere.remotebridge"];
    NSString *cepSrc = [payload stringByAppendingPathComponent:@"cep-extension"];
    if ([fm fileExistsAtPath:cepSrc]) {
        [fm createDirectoryAtPath:cepRoot withIntermediateDirectories:YES attributes:nil error:nil];
        [fm removeItemAtPath:cepDst error:nil];
        [fm copyItemAtPath:cepSrc toPath:cepDst error:nil];
        NSString *cepBackend = [cepDst stringByAppendingPathComponent:@"backend"];
        [fm createDirectoryAtPath:cepBackend withIntermediateDirectories:YES attributes:nil error:nil];
        for (NSString *fn in [fm contentsOfDirectoryAtPath:serverSrc error:nil]) {
            if ([fn hasSuffix:@".py"]) {
                [fm copyItemAtPath:[serverSrc stringByAppendingPathComponent:fn]
                            toPath:[cepBackend stringByAppendingPathComponent:fn]
                             error:nil];
            }
        }
    }
}

- (void)killStaleProcessesOnPort:(int)port role:(NSString *)role {
    pid_t selfPid = getpid();
    NSTask *lsof = [[NSTask alloc] init];
    lsof.executableURL = [NSURL fileURLWithPath:@"/usr/sbin/lsof"];
    lsof.arguments = @[@"-ti", [NSString stringWithFormat:@"tcp:%d", port]];
    NSPipe *pipe = [NSPipe pipe];
    lsof.standardOutput = pipe;
    lsof.standardError = [NSFileHandle fileHandleWithNullDevice];
    if ([lsof launchAndReturnError:nil]) {
        NSData *out = [[pipe fileHandleForReading] readDataToEndOfFile];
        [lsof waitUntilExit];
        NSString *txt = [[NSString alloc] initWithData:out encoding:NSUTF8StringEncoding] ?: @"";
        for (NSString *line in [txt componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]]) {
            int pid = [line intValue];
            if (pid > 1 && pid != (int)selfPid) {
                kill((pid_t)pid, SIGKILL);
            }
        }
    }

    NSTask *pk = [[NSTask alloc] init];
    pk.executableURL = [NSURL fileURLWithPath:@"/usr/bin/pkill"];
    pk.arguments = @[@"-9", @"-f", [NSString stringWithFormat:@"bridge_daemon.py --mode %@", role]];
    pk.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    pk.standardError = [NSFileHandle fileHandleWithNullDevice];
    [pk launchAndReturnError:nil];
    [pk waitUntilExit];
}

- (void)ensureDaemonRunningForRole:(NSString *)role {
    dispatch_async(self.daemonQueue, ^{
        int port = [role isEqualToString:@"remote"] ? 19766 : 19765;
        NSURL *pingURL = [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%d/api/auth/info", port]];
        NSURLSessionConfiguration *sc = [NSURLSessionConfiguration ephemeralSessionConfiguration];
        sc.timeoutIntervalForRequest = 2.2;
        NSURLSession *sess = [NSURLSession sessionWithConfiguration:sc];

        NSString *expectedQuoteVer = [NSString stringWithFormat:@"\"%@\"", [self currentAppVersionString]];
        __block BOOL serviceAlive = NO;
        __block BOOL upToDate = NO;
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        [[sess dataTaskWithURL:pingURL completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
            NSHTTPURLResponse *http = (NSHTTPURLResponse *)resp;
            NSString *bodyStr = data ? [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] : @"";
            serviceAlive = (err == nil && http && http.statusCode == 200 && [bodyStr containsString:@"hs_premiere_bridge"]);
            upToDate = [bodyStr containsString:expectedQuoteVer];
            dispatch_semaphore_signal(sem);
        }] resume];
        dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.6 * NSEC_PER_SEC)));

        if (serviceAlive && upToDate) {
            return;
        }

        // 구버전(v2.1.2 NSPipe 좀비로 Empty reply를 반환하는 경우 포함) 또는 무응답 프로세스가 포트를 점유하고 있으면 무조건 강제 정리
        if (port == 19765) {
            NSString *plistPath = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/LaunchAgents/com.hs.premiere.remotebridge.host.plist"];
            if ([[NSFileManager defaultManager] fileExistsAtPath:plistPath]) {
                NSTask *ul = [[NSTask alloc] init];
                ul.executableURL = [NSURL fileURLWithPath:@"/bin/launchctl"];
                ul.arguments = @[@"unload", plistPath];
                [ul launchAndReturnError:nil];
                [ul waitUntilExit];

                [self killStaleProcessesOnPort:port role:role];
                [NSThread sleepForTimeInterval:0.3];

                NSTask *ld = [[NSTask alloc] init];
                ld.executableURL = [NSURL fileURLWithPath:@"/bin/launchctl"];
                ld.arguments = @[@"load", plistPath];
                [ld launchAndReturnError:nil];
                [ld waitUntilExit];
                return;
            }
        }

        [self killStaleProcessesOnPort:port role:role];
        [NSThread sleepForTimeInterval:0.35];

        NSString *appHome = [NSHomeDirectory() stringByAppendingPathComponent:@".hs_premiere_remote_bridge"];
        [[NSFileManager defaultManager] createDirectoryAtPath:appHome withIntermediateDirectories:YES attributes:nil error:nil];
        NSString *logPath = [appHome stringByAppendingPathComponent:[NSString stringWithFormat:@"%@_daemon.log", role]];
        if (![[NSFileManager defaultManager] fileExistsAtPath:logPath]) {
            [[NSFileManager defaultManager] createFileAtPath:logPath contents:nil attributes:nil];
        }
        NSFileHandle *logHandle = [NSFileHandle fileHandleForWritingAtPath:logPath];
        if (logHandle) {
            @try { [logHandle seekToEndOfFile]; } @catch (NSException *ex) {}
        } else {
            logHandle = [NSFileHandle fileHandleWithNullDevice];
        }

        // 앱 번들 실행파일(--run-daemon)을 Responsible Process로 실행하여 TCC 권한이 항상 HS Premiere Bridge.app 하나로 통합 귀속되게 함
        NSString *selfExec = [[NSBundle mainBundle] executablePath];
        NSTask *task = [[NSTask alloc] init];
        if (selfExec.length > 0 && [[NSFileManager defaultManager] isExecutableFileAtPath:selfExec]) {
            task.executableURL = [NSURL fileURLWithPath:selfExec];
            task.arguments = @[@"--run-daemon", role, [NSString stringWithFormat:@"%d", port]];
        } else {
            NSString *installedDaemon = [NSHomeDirectory() stringByAppendingPathComponent:@".hs_premiere_remote_bridge/server/bridge_daemon.py"];
            NSString *scriptPath = [[NSFileManager defaultManager] fileExistsAtPath:installedDaemon]
                ? installedDaemon
                : [[self locatePayloadRoot] stringByAppendingPathComponent:@"server/bridge_daemon.py"];
            if (!scriptPath || ![[NSFileManager defaultManager] fileExistsAtPath:scriptPath]) return;
            task.executableURL = [NSURL fileURLWithPath:@"/usr/bin/python3"];
            task.arguments = @[scriptPath, @"--mode", role, @"--port", [NSString stringWithFormat:@"%d", port]];
        }
        task.standardOutput = logHandle;
        task.standardError = logHandle;
        [task launchAndReturnError:nil];
    });
}

- (void)installPluginForRole:(NSString *)role {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSString *payload = [self locatePayloadRoot];
        if (!payload) {
            [self sendJSCallback:@"onPluginInstallDone" dict:@{@"ok": @NO, @"installed": @NO, @"error": @"설치 리소스를 찾지 못했습니다."}];
            return;
        }
        NSFileManager *fm = [NSFileManager defaultManager];
        NSString *home = NSHomeDirectory();
        NSString *appHome = [home stringByAppendingPathComponent:@".hs_premiere_remote_bridge"];
        NSString *serverDst = [appHome stringByAppendingPathComponent:@"server"];
        NSString *cepRoot = [home stringByAppendingPathComponent:@"Library/Application Support/Adobe/CEP/extensions"];
        NSString *cepDst = [cepRoot stringByAppendingPathComponent:@"com.hs.premiere.remotebridge"];

        NSError *err = nil;
        // 1. CSXS 8~14 PlayerDebugMode = 1
        for (int v = 8; v <= 14; v++) {
            NSTask *t = [[NSTask alloc] init];
            t.executableURL = [NSURL fileURLWithPath:@"/usr/bin/defaults"];
            t.arguments = @[@"write", [NSString stringWithFormat:@"com.adobe.CSXS.%d", v], @"PlayerDebugMode", @"1"];
            [t launchAndReturnError:nil];
            [t waitUntilExit];
        }

        // 2. Copy Python Backend & Bundled Binaries (Purges legacy v2 .py files; preserves existing users.json / sessions.json)
        [fm createDirectoryAtPath:serverDst withIntermediateDirectories:YES attributes:nil error:&err];
        for (NSString *oldFn in [fm contentsOfDirectoryAtPath:serverDst error:nil]) {
            if ([oldFn hasSuffix:@".py"]) {
                [fm removeItemAtPath:[serverDst stringByAppendingPathComponent:oldFn] error:nil];
            }
        }
        NSString *serverSrc = [payload stringByAppendingPathComponent:@"server"];
        for (NSString *fn in [fm contentsOfDirectoryAtPath:serverSrc error:nil]) {
            if ([fn hasSuffix:@".py"]) {
                NSString *dstFile = [serverDst stringByAppendingPathComponent:fn];
                [fm copyItemAtPath:[serverSrc stringByAppendingPathComponent:fn] toPath:dstFile error:&err];
            }
        }
        NSString *binDstDir = [appHome stringByAppendingPathComponent:@"bin"];
        [fm createDirectoryAtPath:binDstDir withIntermediateDirectories:YES attributes:nil error:nil];
        for (NSString *binName in @[@"HSPremiereFluidEngine", @"cloudflared"]) {
            NSString *bundledBin = [payload stringByAppendingPathComponent:[@"bin" stringByAppendingPathComponent:binName]];
            if ([fm fileExistsAtPath:bundledBin]) {
                NSString *binDst = [binDstDir stringByAppendingPathComponent:binName];
                [fm removeItemAtPath:binDst error:nil];
                if ([fm copyItemAtPath:bundledBin toPath:binDst error:nil]) {
                    [fm setAttributes:@{NSFilePosixPermissions: @(0755)} ofItemAtPath:binDst error:nil];
                }
            }
        }

        // 3. Copy Premiere CEP Extension
        [fm createDirectoryAtPath:cepRoot withIntermediateDirectories:YES attributes:nil error:&err];
        [fm removeItemAtPath:cepDst error:nil];
        [fm copyItemAtPath:[payload stringByAppendingPathComponent:@"cep-extension"] toPath:cepDst error:&err];
        NSString *cepBackend = [cepDst stringByAppendingPathComponent:@"backend"];
        [fm createDirectoryAtPath:cepBackend withIntermediateDirectories:YES attributes:nil error:nil];
        for (NSString *fn in [fm contentsOfDirectoryAtPath:serverSrc error:nil]) {
            if ([fn hasSuffix:@".py"]) {
                [fm copyItemAtPath:[serverSrc stringByAppendingPathComponent:fn]
                            toPath:[cepBackend stringByAppendingPathComponent:fn]
                             error:nil];
            }
        }

        // 4. LaunchAgent for Host Role (Uses App Bundle Executable as TCC Responsible Process for /Volumes/NAS access)
        if ([role isEqualToString:@"host"]) {
            NSString *laDir = [home stringByAppendingPathComponent:@"Library/LaunchAgents"];
            [fm createDirectoryAtPath:laDir withIntermediateDirectories:YES attributes:nil error:nil];
            NSString *plistPath = [laDir stringByAppendingPathComponent:@"com.hs.premiere.remotebridge.host.plist"];
            NSString *bundleExec = [[NSBundle mainBundle] executablePath];
            NSString *installedAppExec = @"/Applications/HS Premiere Bridge.app/Contents/MacOS/HSPremiereBridge";
            NSString *targetExec = [fm isExecutableFileAtPath:installedAppExec] ? installedAppExec : bundleExec;
            NSString *daemonPy = [serverDst stringByAppendingPathComponent:@"bridge_daemon.py"];
            NSString *plist = nil;
            if (targetExec.length > 0 && [fm isExecutableFileAtPath:targetExec]) {
                plist = [NSString stringWithFormat:
                    @"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
                    "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
                    "<plist version=\"1.0\"><dict>\n"
                    "<key>Label</key><string>com.hs.premiere.remotebridge.host</string>\n"
                    "<key>AssociatedBundleIdentifiers</key><string>com.hs.premiere.remotebridge.app</string>\n"
                    "<key>ProgramArguments</key><array>\n"
                    "<string>%@</string><string>--run-daemon</string><string>host</string><string>19765</string>\n"
                    "</array>\n"
                    "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>\n"
                    "<key>StandardOutPath</key><string>%@/host_daemon.out.log</string>\n"
                    "<key>StandardErrorPath</key><string>%@/host_daemon.err.log</string>\n"
                    "</dict></plist>\n", targetExec, appHome, appHome];
            } else {
                plist = [NSString stringWithFormat:
                    @"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
                    "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
                    "<plist version=\"1.0\"><dict>\n"
                    "<key>Label</key><string>com.hs.premiere.remotebridge.host</string>\n"
                    "<key>ProgramArguments</key><array>\n"
                    "<string>/usr/bin/python3</string><string>%@</string><string>--mode</string><string>host</string><string>--port</string><string>19765</string>\n"
                    "</array>\n"
                    "<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>\n"
                    "<key>StandardOutPath</key><string>%@/host_daemon.out.log</string>\n"
                    "<key>StandardErrorPath</key><string>%@/host_daemon.err.log</string>\n"
                    "</dict></plist>\n", daemonPy, appHome, appHome];
            }
            [plist writeToFile:plistPath atomically:YES encoding:NSUTF8StringEncoding error:nil];

            NSTask *ul = [[NSTask alloc] init];
            ul.executableURL = [NSURL fileURLWithPath:@"/bin/launchctl"];
            ul.arguments = @[@"unload", plistPath];
            [ul launchAndReturnError:nil];
            [ul waitUntilExit];

            NSTask *ld = [[NSTask alloc] init];
            ld.executableURL = [NSURL fileURLWithPath:@"/bin/launchctl"];
            ld.arguments = @[@"load", plistPath];
            [ld launchAndReturnError:nil];
            [ld waitUntilExit];
        } else {
            [self ensureDaemonRunningForRole:@"remote"];
        }

        BOOL installed = [self isPluginInstalledLocally];
        [self sendJSCallback:@"onPluginInstallDone" dict:@{
            @"ok": @(installed && err == nil),
            @"installed": @(installed),
            @"error": err ? err.localizedDescription : @""
        }];
    });
}

#pragma mark - WKScriptMessageHandler & UI Review Snapshot Tour

- (void)sendJSCallback:(NSString *)fnName dict:(NSDictionary *)dict {
    NSData *jsonData = [NSJSONSerialization dataWithJSONObject:dict options:0 error:nil];
    NSString *jsonStr = [[NSString alloc] initWithData:jsonData encoding:NSUTF8StringEncoding];
    NSString *js = [NSString stringWithFormat:@"window.NativeCallbacks && window.NativeCallbacks.%@(%@);", fnName, jsonStr];
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.webView evaluateJavaScript:js completionHandler:nil];
    });
}

- (void)executeNativeHttpRequestWithAttempt:(NSInteger)attempt
                                      reqId:(NSString *)reqId
                                        url:(NSString *)urlStr
                                     method:(NSString *)method
                                    headers:(NSDictionary *)headers
                                       body:(NSString *)reqBodyStr {
    NSURL *targetURL = [NSURL URLWithString:urlStr];
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:targetURL];
    req.HTTPMethod = method;
    req.HTTPShouldUsePipelining = NO;
    [req setValue:@"close" forHTTPHeaderField:@"Connection"];
    [req setValue:@"Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 HSPremiereBridge/3.0.0"
forHTTPHeaderField:@"User-Agent"];
    for (NSString *hk in headers) {
        id hv = headers[hk];
        if (hv && hv != [NSNull null]) {
            [req setValue:[NSString stringWithFormat:@"%@", hv] forHTTPHeaderField:hk];
        }
    }
    if (reqBodyStr.length > 0 && ![method isEqualToString:@"GET"]) {
        req.HTTPBody = [reqBodyStr dataUsingEncoding:NSUTF8StringEncoding];
    }

    [[self.apiSession dataTaskWithRequest:req completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        if (err) {
            if (err.code == NSURLErrorAppTransportSecurityRequiresSecureConnection) {
                [self performCurlHttpFallbackForReqId:reqId url:urlStr method:method headers:headers body:reqBodyStr];
                return;
            }
            BOOL isTransientDrop = (err.code == NSURLErrorNetworkConnectionLost ||
                                    err.code == NSURLErrorCannotConnectToHost ||
                                    err.code == NSURLErrorTimedOut);
            if (isTransientDrop && attempt < 2) {
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(180 * (attempt + 1) * NSEC_PER_MSEC)),
                               dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
                    [self executeNativeHttpRequestWithAttempt:(attempt + 1) reqId:reqId url:urlStr method:method headers:headers body:reqBodyStr];
                });
                return;
            }
            if (err.code == NSURLErrorNetworkConnectionLost) {
                [self performCurlHttpFallbackForReqId:reqId url:urlStr method:method headers:headers body:reqBodyStr];
                return;
            }
        }
        NSHTTPURLResponse *http = [resp isKindOfClass:[NSHTTPURLResponse class]] ? (NSHTTPURLResponse *)resp : nil;
        NSInteger status = http ? http.statusCode : 0;
        NSString *respText = data ? ([[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] ?: @"") : @"";
        [self sendJSCallback:@"onHttpResponse" dict:@{
            @"reqId": reqId,
            @"ok": @(err == nil),
            @"status": @(status),
            @"bodyText": respText,
            @"error": err ? err.localizedDescription : @""
        }];
    }] resume];
}

- (void)performCurlHttpFallbackForReqId:(NSString *)reqId
                                    url:(NSString *)urlStr
                                 method:(NSString *)method
                                headers:(NSDictionary *)headers
                                   body:(NSString *)reqBodyStr {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSTask *task = [[NSTask alloc] init];
        task.executableURL = [NSURL fileURLWithPath:@"/usr/bin/curl"];
        NSMutableArray<NSString *> *args = [NSMutableArray arrayWithObjects:
            @"-sS", @"--max-time", @"28",
            @"-X", (method.length ? method : @"GET"),
            @"-A", @"Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 HSPremiereBridge/3.0.0",
            @"-w", @"\n__HS_HTTP_CODE__:%{http_code}",
            nil];
        for (NSString *hk in headers) {
            id hv = headers[hk];
            if (hv && hv != [NSNull null]) {
                [args addObject:@"-H"];
                [args addObject:[NSString stringWithFormat:@"%@: %@", hk, hv]];
            }
        }
        if (reqBodyStr.length > 0 && ![method isEqualToString:@"GET"]) {
            [args addObject:@"--data-binary"];
            [args addObject:reqBodyStr];
        }
        [args addObject:urlStr];
        task.arguments = args;

        NSPipe *outPipe = [NSPipe pipe];
        NSPipe *errPipe = [NSPipe pipe];
        task.standardOutput = outPipe;
        task.standardError = errPipe;

        NSError *launchErr = nil;
        if (![task launchAndReturnError:&launchErr]) {
            [self sendJSCallback:@"onHttpResponse" dict:@{
                @"reqId": reqId, @"ok": @NO, @"status": @0, @"bodyText": @"",
                @"error": launchErr ? launchErr.localizedDescription : @"네트워크 요청 실행 실패"
            }];
            return;
        }
        NSData *outData = [[outPipe fileHandleForReading] readDataToEndOfFile];
        NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
        [task waitUntilExit];

        if (task.terminationStatus != 0) {
            NSString *errMsg = [[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding] ?: @"호스트 응답 없음";
            [self sendJSCallback:@"onHttpResponse" dict:@{
                @"reqId": reqId, @"ok": @NO, @"status": @0, @"bodyText": @"",
                @"error": [errMsg stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
            }];
            return;
        }

        NSString *combined = [[NSString alloc] initWithData:outData encoding:NSUTF8StringEncoding] ?: @"";
        NSRange marker = [combined rangeOfString:@"\n__HS_HTTP_CODE__:" options:NSBackwardsSearch];
        NSInteger statusCode = 200;
        NSString *bodyText = combined;
        if (marker.location != NSNotFound) {
            bodyText = [combined substringToIndex:marker.location];
            NSString *codeStr = [combined substringFromIndex:(marker.location + marker.length)];
            statusCode = [codeStr integerValue];
        }
        [self sendJSCallback:@"onHttpResponse" dict:@{
            @"reqId": reqId,
            @"ok": @YES,
            @"status": @(statusCode),
            @"bodyText": bodyText,
            @"error": @""
        }];
    });
}

- (void)userContentController:(WKUserContentController *)userContentController didReceiveScriptMessage:(WKScriptMessage *)message {
    if (![message.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *body = (NSDictionary *)message.body;
    NSString *action = body[@"action"] ?: @"";

    if ([action isEqualToString:@"uiReady"]) {
        if (self.reviewDumpDir) {
            [self runLiveVisualReviewSnapshots];
            return;
        }
        if (self.verifyCodeArg) {
            [self sendJSCallback:@"runAutomatedHttpSelfTest" dict:@{@"code": self.verifyCodeArg}];
            return;
        }
        NSString *defWs = [NSHomeDirectory() stringByAppendingPathComponent:@"Movies/HS_Premiere_Remote_Edit"];
        [self sendJSCallback:@"onBootstrapInfo" dict:@{
            @"appVersion": [self currentAppVersionString],
            @"homeDir": NSHomeDirectory(),
            @"defaultWorkspace": defWs,
            @"isPluginInstalled": @([self isPluginInstalledLocally]),
            @"fullDiskAccess": @(self.cachedFullDiskAccess),
            @"sharedSession": [self readSharedSessionDict],
            @"premiereLive": [self readPremiereLiveDict]
        }];
        [self scheduleBackgroundFullDiskAccessRefreshForced:NO];
    } else if ([action isEqualToString:@"selfTestResult"]) {
        NSString *out = body[@"summary"] ?: @"";
        printf("%s\n", [out UTF8String]);
        fflush(stdout);
        BOOL ok = [body[@"ok"] boolValue];
        exit(ok ? 0 : 2);
    } else if ([action isEqualToString:@"httpRequest"]) {
        NSString *reqId = body[@"reqId"] ?: @"";
        NSString *urlStr = body[@"url"] ?: @"";
        NSString *method = body[@"method"] ?: @"GET";
        NSDictionary *headers = [body[@"headers"] isKindOfClass:[NSDictionary class]] ? body[@"headers"] : @{};
        NSString *reqBodyStr = [body[@"body"] isKindOfClass:[NSString class]] ? body[@"body"] : nil;

        NSURL *targetURL = [NSURL URLWithString:urlStr];
        if (!targetURL) {
            [self sendJSCallback:@"onHttpResponse" dict:@{
                @"reqId": reqId,
                @"ok": @NO,
                @"status": @0,
                @"bodyText": @"",
                @"error": [NSString stringWithFormat:@"잘못된 URL 형식입니다: %@", urlStr]
            }];
            return;
        }

        [self executeNativeHttpRequestWithAttempt:0 reqId:reqId url:urlStr method:method headers:headers body:reqBodyStr];
    } else if ([action isEqualToString:@"windowDrag"]) {
        NSEvent *ev = [NSApp currentEvent];
        if (ev) [self.window performWindowDragWithEvent:ev];
    } else if ([action isEqualToString:@"setRole"]) {
        NSString *role = body[@"role"] ?: @"host";
        [self writeSharedSessionDict:@{@"role": role}];
        [self ensureDaemonRunningForRole:role];
    } else if ([action isEqualToString:@"saveSharedSession"]) {
        NSMutableDictionary *clean = [body mutableCopy];
        [clean removeObjectForKey:@"action"];
        [self writeSharedSessionDict:clean];
    } else if ([action isEqualToString:@"installPlugin"]) {
        [self installPluginForRole:(body[@"role"] ?: @"host")];
    } else if ([action isEqualToString:@"copyClipboard"]) {
        NSString *txt = body[@"text"] ?: @"";
        [[NSPasteboard generalPasteboard] clearContents];
        [[NSPasteboard generalPasteboard] setString:txt forType:NSPasteboardTypeString];
    } else if ([action isEqualToString:@"pickFolder"]) {
        NSString *target = body[@"target"] ?: @"workspace";
        NSOpenPanel *panel = [NSOpenPanel openPanel];
        panel.canChooseDirectories = YES;
        panel.canChooseFiles = NO;
        panel.canCreateDirectories = YES;
        panel.allowsMultipleSelection = NO;
        panel.prompt = @"폴더 선택";
        if ([panel runModal] == NSModalResponseOK && panel.URL) {
            [self sendJSCallback:@"onFolderPicked" dict:@{@"target": target, @"path": panel.URL.path}];
        }
    } else if ([action isEqualToString:@"pickPrproj"]) {
        NSString *target = body[@"target"] ?: @"hostPrepare";
        NSOpenPanel *panel = [NSOpenPanel openPanel];
        panel.canChooseDirectories = NO;
        panel.canChooseFiles = YES;
        panel.allowsMultipleSelection = NO;
        panel.prompt = @"프로젝트 선택";
        if ([panel runModal] == NSModalResponseOK && panel.URL) {
            [self sendJSCallback:@"onPrprojPicked" dict:@{@"target": target, @"path": panel.URL.path}];
        }
    } else if ([action isEqualToString:@"openLocalFile"]) {
        NSString *p = body[@"path"];
        if (p.length) [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:p]];
    } else if ([action isEqualToString:@"openExternalUrl"]) {
        NSString *u = body[@"url"];
        if (u.length) [[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:u]];
    } else if ([action isEqualToString:@"launchTailscaleApp"]) {
        NSString *tsApp = @"/Applications/Tailscale.app";
        if ([[NSFileManager defaultManager] fileExistsAtPath:tsApp]) {
            [[NSWorkspace sharedWorkspace] openApplicationAtURL:[NSURL fileURLWithPath:tsApp]
                                                  configuration:[NSWorkspaceOpenConfiguration configuration]
                                              completionHandler:nil];
        } else {
            [[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:@"https://tailscale.com/download/mac"]];
        }
    } else if ([action isEqualToString:@"requestVolumePermissions"]) {
        BOOL openSettings = [body[@"openSettings"] boolValue];
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            [self requestStandardFoldersOnce];
            [self probeHostVolumesForTCC:openSettings];
        });
    } else if ([action isEqualToString:@"openFullDiskAccess"]) {
        [self openFullDiskAccessSettings];
    } else if ([action isEqualToString:@"pollLocalSharedFiles"]) {
        [self sendJSCallback:@"onLocalSharedFiles" dict:@{
            @"fullDiskAccess": @(self.cachedFullDiskAccess),
            @"sharedSession": [self readSharedSessionDict],
            @"premiereLive": [self readPremiereLiveDict]
        }];
        [self scheduleBackgroundFullDiskAccessRefreshForced:NO];
    } else if ([action isEqualToString:@"performSelfUpdate"]) {
        [self performSelfUpdateWithOptions:body];
    }
}

- (NSString *)locateAppBundleRecursivelyInDirectory:(NSString *)dirPath {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *direct = [dirPath stringByAppendingPathComponent:@"HS Premiere Bridge.app"];
    if ([fm fileExistsAtPath:[direct stringByAppendingPathComponent:@"Contents/MacOS/HSPremiereBridge"]]) {
        return direct;
    }
    NSDirectoryEnumerator *en = [fm enumeratorAtPath:dirPath];
    NSString *rel = nil;
    while ((rel = [en nextObject])) {
        if ([rel hasSuffix:@".app"] && [rel.lastPathComponent isEqualToString:@"HS Premiere Bridge.app"]) {
            NSString *cand = [dirPath stringByAppendingPathComponent:rel];
            if ([fm fileExistsAtPath:[cand stringByAppendingPathComponent:@"Contents/MacOS/HSPremiereBridge"]]) {
                return cand;
            }
        }
    }
    return nil;
}

- (void)performSelfUpdateWithOptions:(NSDictionary *)opts {
    NSString *dlUrl = [opts[@"downloadUrl"] isKindOfClass:[NSString class]] ? opts[@"downloadUrl"] : @"";
    NSString *assetKind = [opts[@"assetKind"] isKindOfClass:[NSString class]] ? opts[@"assetKind"] : @"zip";
    NSString *targetVer = [opts[@"targetVersion"] isKindOfClass:[NSString class]] ? opts[@"targetVersion"] : @"최신";
    NSDictionary *headers = [opts[@"headers"] isKindOfClass:[NSDictionary class]] ? opts[@"headers"] : @{};
    long long expectedBytes = [opts[@"expectedBytes"] respondsToSelector:@selector(longLongValue)] ? [opts[@"expectedBytes"] longLongValue] : 0;

    if (dlUrl.length == 0) {
        [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
            @"state": @"error",
            @"percent": @100,
            @"detail": @"업데이트 다운로드 주소가 비어 있습니다."
        }];
        return;
    }

    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSFileManager *fm = [NSFileManager defaultManager];
        NSString *tmpRoot = [NSTemporaryDirectory() stringByAppendingPathComponent:[NSString stringWithFormat:@"hs_bridge_ota_%d_%ld", getpid(), (long)time(NULL)]];
        NSString *extractDir = [tmpRoot stringByAppendingPathComponent:@"extracted"];
        [fm createDirectoryAtPath:extractDir withIntermediateDirectories:YES attributes:nil error:nil];

        BOOL isDmg = [[assetKind lowercaseString] isEqualToString:@"dmg"] || [[dlUrl lowercaseString] hasSuffix:@".dmg"];
        NSString *pkgFile = [tmpRoot stringByAppendingPathComponent:(isDmg ? @"update.dmg" : @"update.zip")];

        [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
            @"state": @"running",
            @"percent": @6,
            @"detail": [NSString stringWithFormat:@"HS Premiere Bridge v%@ 패키지를 다운로드하고 있습니다...", targetVer]
        }];

        NSTask *curl = [[NSTask alloc] init];
        curl.executableURL = [NSURL fileURLWithPath:@"/usr/bin/curl"];
        NSMutableArray<NSString *> *cArgs = [NSMutableArray arrayWithObjects:@"-sSL", @"-f", @"--max-time", @"300", @"-o", pkgFile, nil];
        for (NSString *hk in headers) {
            id hv = headers[hk];
            if (hv && hv != [NSNull null]) {
                [cArgs addObject:@"-H"];
                [cArgs addObject:[NSString stringWithFormat:@"%@: %@", hk, hv]];
            }
        }
        [cArgs addObject:dlUrl];
        curl.arguments = cArgs;
        NSPipe *errPipe = [NSPipe pipe];
        curl.standardError = errPipe;

        NSError *launchErr = nil;
        if (![curl launchAndReturnError:&launchErr]) {
            [fm removeItemAtPath:tmpRoot error:nil];
            [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
                @"state": @"error", @"percent": @100,
                @"detail": launchErr ? launchErr.localizedDescription : @"다운로드 프로세스 시작 실패"
            }];
            return;
        }

        long long denom = (expectedBytes > 1024 * 1024) ? expectedBytes : (21LL * 1024LL * 1024LL);
        while ([curl isRunning]) {
            [NSThread sleepForTimeInterval:0.16];
            NSDictionary *attrs = [fm attributesOfItemAtPath:pkgFile error:nil];
            long long curSz = [attrs[NSFileSize] longLongValue];
            if (curSz > 0) {
                int pct = (int)MIN(82, MAX(8, (curSz * 82LL) / denom));
                double mb = (double)curSz / (1024.0 * 1024.0);
                [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
                    @"state": @"running",
                    @"percent": @(pct),
                    @"detail": [NSString stringWithFormat:@"패키지 다운로드 중 (%.1f MB 수신됨)...", mb]
                }];
            }
        }
        [curl waitUntilExit];
        if (curl.terminationStatus != 0 || ![fm fileExistsAtPath:pkgFile]) {
            NSData *ed = [[errPipe fileHandleForReading] readDataToEndOfFile];
            NSString *em = [[NSString alloc] initWithData:ed encoding:NSUTF8StringEncoding] ?: @"다운로드 실패";
            [fm removeItemAtPath:tmpRoot error:nil];
            [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
                @"state": @"error", @"percent": @100,
                @"detail": [NSString stringWithFormat:@"패키지 다운로드 실패: %@", [em stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]]
            }];
            return;
        }

        [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
            @"state": @"running",
            @"percent": @88,
            @"detail": @"다운로드 완료 · 앱 번들 압축 해제 및 무결성 검증 중..."
        }];

        if (isDmg) {
            NSString *mntDir = [tmpRoot stringByAppendingPathComponent:@"dmg_mnt"];
            [fm createDirectoryAtPath:mntDir withIntermediateDirectories:YES attributes:nil error:nil];
            NSTask *att = [[NSTask alloc] init];
            att.executableURL = [NSURL fileURLWithPath:@"/usr/bin/hdiutil"];
            att.arguments = @[@"attach", @"-nobrowse", @"-readonly", @"-noverify", @"-mountpoint", mntDir, pkgFile];
            [att launchAndReturnError:nil];
            [att waitUntilExit];

            NSString *dmgApp = [mntDir stringByAppendingPathComponent:@"HS Premiere Bridge.app"];
            if ([fm fileExistsAtPath:dmgApp]) {
                NSTask *cpTask = [[NSTask alloc] init];
                cpTask.executableURL = [NSURL fileURLWithPath:@"/usr/bin/ditto"];
                cpTask.arguments = @[dmgApp, [extractDir stringByAppendingPathComponent:@"HS Premiere Bridge.app"]];
                [cpTask launchAndReturnError:nil];
                [cpTask waitUntilExit];
            }

            NSTask *det = [[NSTask alloc] init];
            det.executableURL = [NSURL fileURLWithPath:@"/usr/bin/hdiutil"];
            det.arguments = @[@"detach", mntDir, @"-force"];
            [det launchAndReturnError:nil];
            [det waitUntilExit];
        } else {
            NSTask *unz = [[NSTask alloc] init];
            unz.executableURL = [NSURL fileURLWithPath:@"/usr/bin/ditto"];
            unz.arguments = @[@"-x", @"-k", pkgFile, extractDir];
            [unz launchAndReturnError:nil];
            [unz waitUntilExit];
        }

        NSString *stagedApp = [self locateAppBundleRecursivelyInDirectory:extractDir];
        if (!stagedApp) {
            [fm removeItemAtPath:tmpRoot error:nil];
            [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
                @"state": @"error", @"percent": @100,
                @"detail": @"다운로드한 패키지 안에서 유효한 HS Premiere Bridge.app을 찾지 못했습니다."
            }];
            return;
        }

        NSTask *xa = [[NSTask alloc] init];
        xa.executableURL = [NSURL fileURLWithPath:@"/usr/bin/xattr"];
        xa.arguments = @[@"-dr", @"com.apple.quarantine", stagedApp];
        [xa launchAndReturnError:nil];
        [xa waitUntilExit];

        [self sendJSCallback:@"onSelfUpdateProgress" dict:@{
            @"state": @"running",
            @"percent": @97,
            @"detail": @"새 버전 설치 완료 · 앱과 백그라운드 서비스를 자동으로 재실행합니다..."
        }];

        NSString *destApp = @"/Applications/HS Premiere Bridge.app";
        NSString *curBundle = [[NSBundle mainBundle] bundlePath];
        if ([curBundle hasSuffix:@".app"] && ![curBundle isEqualToString:destApp] && [fm isWritableFileAtPath:[curBundle stringByDeletingLastPathComponent]]) {
            // /Applications가 아닌 경로에서 실행 중이었더라도 /Applications와 현재 경로 모두 최신화
            [fm removeItemAtPath:destApp error:nil];
            [fm copyItemAtPath:stagedApp toPath:destApp error:nil];
            destApp = curBundle;
        }

        NSString *swapScriptPath = @"/tmp/hs_premiere_bridge_self_update.sh";
        NSString *swapScript =
            @"#!/bin/zsh\n"
             "OLD_PID=\"$1\"\n"
             "STAGED_APP=\"$2\"\n"
             "DEST_APP=\"$3\"\n"
             "TMP_ROOT=\"$4\"\n"
             "for i in {1..40}; do\n"
             "  if ! kill -0 \"$OLD_PID\" 2>/dev/null; then break; fi\n"
             "  sleep 0.15\n"
             "done\n"
             "/usr/bin/curl -sS -m 2 -X POST http://127.0.0.1:19766/api/remote/drive-unmount >/dev/null 2>&1 || true\n"
             "/usr/sbin/lsof -ti tcp:19766 | xargs kill -9 2>/dev/null || true\n"
             "/usr/sbin/lsof -ti tcp:19765 | xargs kill -9 2>/dev/null || true\n"
             "rm -rf \"$DEST_APP\"\n"
             "mv \"$STAGED_APP\" \"$DEST_APP\"\n"
             "rm -rf \"$TMP_ROOT\"\n"
             "sleep 0.35\n"
             "open \"$DEST_APP\"\n";
        [swapScript writeToFile:swapScriptPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
        [fm setAttributes:@{NSFilePosixPermissions: @(0755)} ofItemAtPath:swapScriptPath error:nil];

        NSTask *swap = [[NSTask alloc] init];
        swap.executableURL = [NSURL fileURLWithPath:@"/bin/zsh"];
        swap.arguments = @[swapScriptPath, [NSString stringWithFormat:@"%d", getpid()], stagedApp, destApp, tmpRoot];
        swap.standardOutput = [NSFileHandle fileHandleWithNullDevice];
        swap.standardError = [NSFileHandle fileHandleWithNullDevice];
        [swap launchAndReturnError:nil];

        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(220 * NSEC_PER_MSEC)), dispatch_get_main_queue(), ^{
            [NSApp terminate:nil];
        });
    });
}

- (NSDictionary *)readPremiereLiveDict {
    NSString *liveFile = [NSHomeDirectory() stringByAppendingPathComponent:@".hs_premiere_remote_bridge/premiere_live_state.json"];
    NSData *d = [NSData dataWithContentsOfFile:liveFile];
    if (!d) return @{};
    NSDictionary *dict = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
    return [dict isKindOfClass:[NSDictionary class]] ? dict : @{};
}

- (BOOL)hasFullDiskAccessLocally {
    NSArray<NSString *> *probes = @[
        [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/com.apple.TCC/TCC.db"],
        @"/Library/Application Support/com.apple.TCC/TCC.db"
    ];
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *p in probes) {
        if ([fm fileExistsAtPath:p]) {
            int fd = open([p fileSystemRepresentation], O_RDONLY | O_NONBLOCK);
            if (fd >= 0) {
                close(fd);
                return YES;
            }
            if (errno == EPERM || errno == EACCES) {
                return NO;
            }
        }
    }
    return NO;
}

- (void)reloadHostDaemonForUpdatedPermissions {
    dispatch_async(self.daemonQueue, ^{
        NSString *role = [self readSavedRole];
        if (![role isEqualToString:@"host"]) return;

        NSURL *pingURL = [NSURL URLWithString:@"http://127.0.0.1:19765/api/auth/info"];
        __block BOOL daemonHasFDA = NO;
        __block BOOL daemonAlive = NO;
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        [[self.apiSession dataTaskWithURL:pingURL completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
            NSHTTPURLResponse *http = (NSHTTPURLResponse *)resp;
            if (!err && http && http.statusCode == 200 && data) {
                NSDictionary *info = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
                if ([info isKindOfClass:[NSDictionary class]]) {
                    daemonAlive = YES;
                    daemonHasFDA = [info[@"full_disk_access"] boolValue];
                }
            }
            dispatch_semaphore_signal(sem);
        }] resume];
        dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.0 * NSEC_PER_SEC)));

        if (daemonAlive && daemonHasFDA) {
            NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:@"http://127.0.0.1:19765/api/host/recheck-permissions"]];
            req.HTTPMethod = @"POST";
            [[self.apiSession dataTaskWithRequest:req completionHandler:^(NSData *d, NSURLResponse *r, NSError *e) {}] resume];
            return;
        }

        // 앱은 전체 디스크 접근 권한을 얻었는데 기존 백그라운드 데몬이 권한 부여 이전 토큰으로 떠 있는 경우 즉시 재기동해 권한 승계
        NSString *plistPath = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/LaunchAgents/com.hs.premiere.remotebridge.host.plist"];
        if ([[NSFileManager defaultManager] fileExistsAtPath:plistPath]) {
            NSTask *ul = [[NSTask alloc] init];
            ul.executableURL = [NSURL fileURLWithPath:@"/bin/launchctl"];
            ul.arguments = @[@"unload", plistPath];
            [ul launchAndReturnError:nil];
            [ul waitUntilExit];

            [self killStaleProcessesOnPort:19765 role:@"host"];
            [NSThread sleepForTimeInterval:0.25];

            NSTask *ld = [[NSTask alloc] init];
            ld.executableURL = [NSURL fileURLWithPath:@"/bin/launchctl"];
            ld.arguments = @[@"load", plistPath];
            [ld launchAndReturnError:nil];
            [ld waitUntilExit];
        } else {
            [self killStaleProcessesOnPort:19765 role:@"host"];
            [self ensureDaemonRunningForRole:@"host"];
        }
    });
}

- (void)scheduleBackgroundFullDiskAccessRefreshForced:(BOOL)forced {
    @synchronized (self) {
        if (self.tccProbeInFlight) {
            return;
        }
        NSTimeInterval now = [[NSDate date] timeIntervalSince1970];
        if (!forced && self.lastTccProbeAt > 0.0 && (now - self.lastTccProbeAt) < 15.0) {
            return;
        }
        self.tccProbeInFlight = YES;
        self.lastTccProbeAt = now;
    }

    dispatch_async(self.tccProbeQueue, ^{
        BOOL hasFDA = [self hasFullDiskAccessLocally];
        BOOL prevFDA = NO;
        @synchronized (self) {
            prevFDA = self.cachedFullDiskAccess;
            self.cachedFullDiskAccess = hasFDA;
            self.tccProbeInFlight = NO;
            self.lastTccProbeAt = [[NSDate date] timeIntervalSince1970];
        }

        if (hasFDA != prevFDA) {
            [self sendJSCallback:@"onLocalSharedFiles" dict:@{
                @"fullDiskAccess": @(hasFDA),
                @"sharedSession": [self readSharedSessionDict],
                @"premiereLive": [self readPremiereLiveDict]
            }];
            if (hasFDA) {
                [self reloadHostDaemonForUpdatedPermissions];
            }
        }
    });
}

- (void)openFullDiskAccessSettings {
    NSURL *fdaURL = [NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"];
    [[NSWorkspace sharedWorkspace] openURL:fdaURL];
    NSString *installedApp = @"/Applications/HS Premiere Bridge.app";
    NSString *appPath = [[NSFileManager defaultManager] fileExistsAtPath:installedApp]
        ? installedApp
        : [[NSBundle mainBundle] bundlePath];
    if (appPath.length > 0 && [appPath hasSuffix:@".app"]) {
        [[NSWorkspace sharedWorkspace] activateFileViewerSelectingURLs:@[[NSURL fileURLWithPath:appPath]]];
    }
}

- (void)requestStandardFoldersOnce {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *home = NSHomeDirectory();
    for (NSString *sub in @[@"Desktop", @"Documents", @"Downloads", @"Movies"]) {
        NSString *dir = [home stringByAppendingPathComponent:sub];
        [fm contentsOfDirectoryAtPath:dir error:nil];
    }
}

- (void)probeHostVolumesForTCC:(BOOL)openSettingsIfBlocked {
    BOOL hasFDA = [self hasFullDiskAccessLocally];
    if (hasFDA) {
        [self sendJSCallback:@"onVolumePermissionStatus" dict:@{
            @"fullDiskAccess": @YES,
            @"blockedVolumes": @[],
            @"accessibleVolumes": @[]
        }];
        return;
    }

    NSFileManager *fm = [NSFileManager defaultManager];
    NSMutableArray<NSString *> *blocked = [NSMutableArray array];
    NSMutableArray<NSString *> *accessible = [NSMutableArray array];

    NSArray<NSString *> *volNames = [fm contentsOfDirectoryAtPath:@"/Volumes" error:nil] ?: @[];
    for (NSString *vn in volNames) {
        if ([vn hasPrefix:@"."]) continue;
        NSString *vp = [@"/Volumes" stringByAppendingPathComponent:vn];
        NSDictionary *attrs = [fm attributesOfItemAtPath:vp error:nil];
        if ([attrs[NSFileType] isEqualToString:NSFileTypeSymbolicLink]) {
            NSString *dest = [fm destinationOfSymbolicLinkAtPath:vp error:nil];
            if ([dest isEqualToString:@"/"]) continue;
        }
        NSError *readErr = nil;
        NSArray *items = [fm contentsOfDirectoryAtPath:vp error:&readErr];
        if (!items && readErr) {
            [blocked addObject:vp];
        } else {
            [accessible addObject:vp];
        }
    }

    [self sendJSCallback:@"onVolumePermissionStatus" dict:@{
        @"fullDiskAccess": @NO,
        @"blockedVolumes": blocked,
        @"accessibleVolumes": accessible
    }];

    NSMutableURLRequest *recheckReq = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:@"http://127.0.0.1:19765/api/host/recheck-permissions"]];
    recheckReq.HTTPMethod = @"POST";
    [[self.apiSession dataTaskWithRequest:recheckReq completionHandler:^(NSData *d, NSURLResponse *r, NSError *e) {}] resume];
    [self scheduleBackgroundFullDiskAccessRefreshForced:YES];

    if (openSettingsIfBlocked) {
        dispatch_async(dispatch_get_main_queue(), ^{
            [self openFullDiskAccessSettings];
        });
    }
}

- (void)runLiveVisualReviewSnapshots {
    [[NSFileManager defaultManager] createDirectoryAtPath:self.reviewDumpDir withIntermediateDirectories:YES attributes:nil error:nil];
    NSArray<NSDictionary *> *steps = @[
        @{@"name": @"01_dark_host_connect", @"dark": @YES, @"w": @980, @"h": @640, @"role": @"host", @"section": @"connect"},
        @{@"name": @"02_dark_remote_login", @"dark": @YES, @"w": @980, @"h": @640, @"role": @"remote", @"section": @"connect"},
        @{@"name": @"03_dark_browser", @"dark": @YES, @"w": @980, @"h": @640, @"role": @"remote", @"section": @"browser"},
        @{@"name": @"04_dark_env_sync", @"dark": @YES, @"w": @980, @"h": @640, @"role": @"remote", @"section": @"environment"},
        @{@"name": @"05_dark_fluid_streaming", @"dark": @YES, @"w": @980, @"h": @640, @"role": @"remote", @"section": @"streaming"},
        @{@"name": @"06_light_host_connect", @"dark": @NO, @"w": @980, @"h": @640, @"role": @"host", @"section": @"connect"},
        @{@"name": @"07_light_browser_minwidth_820", @"dark": @NO, @"w": @820, @"h": @560, @"role": @"remote", @"section": @"browser"}
    ];
    [self captureReviewStepAtIndex:0 steps:steps];
}

- (void)captureReviewStepAtIndex:(NSUInteger)idx steps:(NSArray<NSDictionary *> *)steps {
    if (idx >= steps.count) {
        [NSApp terminate:nil];
        return;
    }
    NSDictionary *cfg = steps[idx];
    BOOL isDark = [cfg[@"dark"] boolValue];
    CGFloat w = [cfg[@"w"] doubleValue];
    CGFloat h = [cfg[@"h"] doubleValue];

    self.window.appearance = [NSAppearance appearanceNamed:isDark ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
    [self.window setContentSize:NSMakeSize(w, h)];
    [self sendJSCallback:@"applyReviewMockState" dict:cfg];

    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(280 * NSEC_PER_MSEC)), dispatch_get_main_queue(), ^{
        WKSnapshotConfiguration *snapCfg = [[WKSnapshotConfiguration alloc] init];
        snapCfg.rect = self.webView.bounds;
        [self.webView takeSnapshotWithConfiguration:snapCfg completionHandler:^(NSImage *img, NSError *err) {
            if (img) {
                NSData *tiff = [img TIFFRepresentation];
                NSBitmapImageRep *rep = [NSBitmapImageRep imageRepWithData:tiff];
                NSData *png = [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
                NSString *outFile = [self.reviewDumpDir stringByAppendingPathComponent:[NSString stringWithFormat:@"%@.png", cfg[@"name"]]];
                [png writeToFile:outFile atomically:YES];
            }
            [self captureReviewStepAtIndex:idx + 1 steps:steps];
        }];
    });
}

@end

static NSTask *gDaemonChildTask = nil;

static void forwardDaemonSignal(int sig) {
    if (gDaemonChildTask && [gDaemonChildTask isRunning]) {
        [gDaemonChildTask terminate];
    }
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        // Headless Daemon Runner Mode: Keeps HSPremiereBridge (.app bundle) as the live TCC Responsible Process
        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--run-daemon") == 0) {
                NSString *role = (i + 1 < argc) ? [NSString stringWithUTF8String:argv[i + 1]] : @"host";
                NSString *port = (i + 2 < argc) ? [NSString stringWithUTF8String:argv[i + 2]] : ([role isEqualToString:@"remote"] ? @"19766" : @"19765");
                NSString *installedPy = [NSHomeDirectory() stringByAppendingPathComponent:@".hs_premiere_remote_bridge/server/bridge_daemon.py"];
                NSString *bundledPy = [[[NSBundle mainBundle] resourcePath] stringByAppendingPathComponent:@"payload/server/bridge_daemon.py"];
                NSString *scriptPath = [[NSFileManager defaultManager] fileExistsAtPath:installedPy] ? installedPy : bundledPy;

                gDaemonChildTask = [[NSTask alloc] init];
                gDaemonChildTask.executableURL = [NSURL fileURLWithPath:@"/usr/bin/python3"];
                gDaemonChildTask.arguments = @[scriptPath, @"--mode", role, @"--port", port];
                signal(SIGTERM, forwardDaemonSignal);
                signal(SIGINT, forwardDaemonSignal);

                NSError *err = nil;
                if (![gDaemonChildTask launchAndReturnError:&err]) {
                    fprintf(stderr, "Failed to launch bridge_daemon.py: %s\n", [[err localizedDescription] UTF8String]);
                    return 1;
                }
                [gDaemonChildTask waitUntilExit];
                return gDaemonChildTask.terminationStatus;
            }
        }

        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        BridgeAppDelegate *del = [[BridgeAppDelegate alloc] init];
        app.delegate = del;
        [app run];
    }
    return 0;
}

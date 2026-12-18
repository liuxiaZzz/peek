import Cocoa
import WebKit

private let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
private func l(_ english: String, _ chinese: String) -> String { zh ? chinese : english }

final class Desktop: NSObject, NSApplicationDelegate {
    let smoke = CommandLine.arguments.contains("--smoke-test")
    private let server = Process()
    private let lifetime = Pipe()
    private let output = Pipe()
    private var workspaces: [Workspace] = []
    private var inputMonitor: Any?
    private(set) var hub: URL?
    private(set) var quitting = false
    private var stopped = false
    private var active: Workspace? {
        let front = NSApp.keyWindow ?? NSApp.mainWindow
        return workspaces.first { $0.window === front } ?? workspaces.last
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        installMenus()
        // Once a window confirms its save, don't let another edit slip in while
        // the other windows are still deciding whether to quit. Sheets stay interactive.
        inputMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown, .leftMouseDown,
                .leftMouseDragged, .rightMouseDown, .otherMouseDown]) { [weak self] event in
            if let app = self, let owner = app.workspaces.first(where: { $0.window === event.window }),
               app.quitting || owner.saving { return nil }
            return event
        }
        openWindow()
        let folder = Bundle.main.resourceURL!.appendingPathComponent("core")
        server.executableURL = folder.appendingPathComponent("peek-core")
        server.arguments = ["--hub", "--port", "0"]
        // Finder does not source shell profiles. SSH ProxyCommand may use Homebrew tools.
        var environment = ProcessInfo.processInfo.environment
        let path = environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + path
        server.environment = environment
        server.standardInput = lifetime
        server.standardOutput = output
        server.standardError = FileHandle.standardError
        server.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async { self?.fail("The local image service stopped unexpectedly.") }
        }
        do { try server.run() } catch { fail(error.localizedDescription); return }
        let source = output.fileHandleForReading
        DispatchQueue.global(qos: .userInitiated).async {
            var bytes = Data()
            while bytes.count < 16384 {
                let data = source.availableData
                if data.isEmpty { return }
                bytes.append(data)
                let line = String(decoding: bytes, as: UTF8.self)
                if let text = line.split(separator: "\n").first(where: { $0.hasPrefix("PEEK_HUB_READY ") }),
                   line.hasSuffix("\n"), let url = URL(string: String(text.dropFirst("PEEK_HUB_READY ".count))),
                   url.scheme == "http", url.host == "127.0.0.1", url.port != nil, url.path == "/" {
                    DispatchQueue.main.async {
                        self.hub = url
                        for workspace in self.workspaces { workspace.load() }
                    }
                    return
                }
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 40) {
            if self.hub == nil || self.smoke { self.fail("Peek could not load its workspace.") }
        }
    }

    private func installMenus() {
        let bar = NSMenu()
        NSApp.mainMenu = bar
        func menu(_ title: String) -> NSMenu {
            let child = NSMenu(title: title)
            bar.addItem(withTitle: title, action: nil, keyEquivalent: "").submenu = child
            return child
        }
        let app = menu("Peek")
        app.addItem(withTitle: l("About Peek", "关于 Peek"), action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: l("Hide Peek", "隐藏 Peek"), action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        app.addItem(withTitle: l("Quit Peek", "退出 Peek"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let file = menu(l("File", "文件"))
        file.addItem(withTitle: l("New Window", "新建窗口"), action: #selector(newWindow), keyEquivalent: "n").target = self
        file.addItem(withTitle: l("Open Folder…", "打开文件夹…"), action: #selector(openFolder), keyEquivalent: "o").target = self
        file.addItem(withTitle: l("Workspaces", "工作区"), action: #selector(home), keyEquivalent: "1").target = self
        file.addItem(.separator())
        file.addItem(withTitle: l("Close", "关闭"), action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        let edit = menu(l("Edit", "编辑"))
        for (label, command, key) in [(l("Undo","撤销"),"undo:","z"), (l("Redo","重做"),"redo:","Z"),
                                      (l("Cut","剪切"),"cut:","x"), (l("Copy","复制"),"copy:","c"),
                                      (l("Paste","粘贴"),"paste:","v"), (l("Select All","全选"),"selectAll:","a")] {
            edit.addItem(withTitle: label, action: Selector(command), keyEquivalent: key)
        }
        let windows = menu(l("Window", "窗口"))
        NSApp.windowsMenu = windows
        windows.addItem(withTitle: l("Minimize","最小化"), action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windows.addItem(withTitle: l("Arrange Side by Side", "并排显示"), action: #selector(arrange), keyEquivalent: "").target = self
        let full = windows.addItem(withTitle: l("Toggle Full Screen","切换全屏"), action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        full.keyEquivalentModifierMask = [.control, .command]
    }

    func applicationDockMenu(_ sender: NSApplication) -> NSMenu? {
        guard !quitting, !stopped else { return nil }
        let menu = NSMenu()
        menu.addItem(withTitle: l("New Window", "新建窗口"), action: #selector(newWindow), keyEquivalent: "").target = self
        return menu
    }

    @objc func newWindow() { openWindow(from: active) }
    @objc func openFolder() { sendCommand("peek-local") }
    @objc func home() { sendCommand("peek-home") }
    private func sendCommand(_ command: String) {
        guard !quitting, let workspace = active, !workspace.saving else { return }
        workspace.web.evaluateJavaScript("window.postMessage({type:'\(command)'},location.origin)")
    }

    func openWindow(from source: Workspace? = nil, compare: String? = nil) {
        guard !quitting, !stopped else { return }
        let next = Workspace(self, first: workspaces.isEmpty, compare: compare)
        workspaces.append(next)
        if let previous = source?.window {
            if compare != nil {
                tile(previous, next.window)
            } else {
                next.window.cascadeTopLeft(from: NSPoint(x: previous.frame.minX + 22, y: previous.frame.maxY - 22))
            }
        }
        next.window.makeKeyAndOrderFront(nil)
        // Dock actions can arrive while another application has focus.
        if !NSApp.isActive { NSApp.activate(ignoringOtherApps: true) }
        if hub != nil { next.load() }
    }

    @objc func arrange() {
        guard let current = active?.window, let other = NSApp.orderedWindows.first(where: { candidate in
            candidate !== current && workspaces.contains { $0.window === candidate }
        }) else { return }
        tile(current, other)
        other.orderFront(nil)
        current.makeKeyAndOrderFront(nil)
    }

    private func tile(_ left: NSWindow, _ right: NSWindow) {
        guard let frame = (left.screen ?? NSScreen.main)?.visibleFrame else { return }
        let width = floor((frame.width - 4) / 2)
        for workspace in workspaces where workspace.window === left || workspace.window === right {
            workspace.beforeTile(width: width)
        }
        left.setFrame(NSRect(x: frame.minX, y: frame.minY, width: width, height: frame.height), display: true)
        right.setFrame(NSRect(x: frame.maxX - width, y: frame.minY, width: width, height: frame.height), display: true)
    }

    func closed(_ workspace: Workspace) {
        workspaces.removeAll { $0 === workspace }
        if workspaces.isEmpty {
            NSApp.terminate(nil)
            return
        }
        // WebKit need not deliver pagehide when an NSWindow closes.
        if let hub = hub, var parts = URLComponents(url: hub, resolvingAgainstBaseURL: false) {
            parts.path = "/api/hub/bye"
            parts.queryItems?.append(URLQueryItem(name: "w", value: workspace.id))
            if let url = parts.url {
                var request = URLRequest(url: url)
                request.httpMethod = "POST"
                URLSession.shared.dataTask(with: request).resume()
            }
        }
        if smoke {
            guard workspaces.count == 1, let first = workspaces.first, first.first, !workspace.first else {
                fail("Closing a comparison window affected the original workspace.")
                return
            }
            first.web.evaluateJavaScript("typeof peekPrepareClose === 'function'") { value, _ in
                guard value as? Bool == true else { self.fail("First window is no longer usable."); return }
                print("Peek WKWebView ready, workspace center unobstructed, second window opened and closed independently")
                NSApp.terminate(nil)
            }
        }
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if stopped || workspaces.isEmpty { return .terminateNow }
        if quitting { return .terminateLater }
        if workspaces.contains(where: { $0.saving }) { return .terminateCancel }
        // Ask every viewer to save before quitting. A single cancellation keeps all windows open.
        quitting = true
        // AppKit may run a nested event loop inside terminate(_:). A quit initiated
        // on the main dispatch queue must not wait for that same queue to drain.
        RunLoop.main.perform(inModes: [.common, .modalPanel]) { self.prepareQuit(self.workspaces[...]) }
        return .terminateLater
    }

    private func prepareQuit(_ remaining: ArraySlice<Workspace>) {
        guard let next = remaining.first else { NSApp.reply(toApplicationShouldTerminate: true); return }
        next.prepareClose { ok in
            if ok { self.prepareQuit(remaining.dropFirst()) }
            else {
                self.quitting = false
                NSApp.reply(toApplicationShouldTerminate: false)
                next.window.makeKeyAndOrderFront(nil)
                if self.smoke {
                    guard self.workspaces.count == 2, next === self.workspaces.last else {
                        self.fail("Cancelling quit lost a workspace."); return
                    }
                    DispatchQueue.main.async { next.window.performClose(nil) }
                }
            }
        }
    }

    private func stop() {
        guard !stopped else { return }
        stopped = true
        if let inputMonitor = inputMonitor { NSEvent.removeMonitor(inputMonitor) }
        try? lifetime.fileHandleForWriting.close()
        for _ in 0..<100 where server.isRunning { Thread.sleep(forTimeInterval: 0.02) }
        if server.isRunning { server.terminate() }
    }
    func applicationWillTerminate(_ notification: Notification) { stop() }
    func fail(_ reason: String) {
        guard !stopped else { return }
        stop()
        if smoke { fputs(reason + "\n", stderr); exit(1) }
        let alert = NSAlert()
        alert.messageText = "Peek"
        alert.informativeText = reason
        alert.runModal()
        if quitting { NSApp.reply(toApplicationShouldTerminate: true) }
        else { NSApp.terminate(nil) }
    }
}

final class Workspace: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    unowned let app: Desktop
    let id = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    let first: Bool
    private let compare: String?
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1260, height: 810),
                          styleMask: [.titled, .resizable, .closable, .miniaturizable],
                          backing: .buffered, defer: false)
    private let spinner = NSProgressIndicator()
    let web: WKWebView
    private var titleObservation: NSKeyValueObservation?
    private var loaded = false
    private var pending: ((Bool) -> Void)?
    private var timeout: Timer?
    private var deferredCompare: String?
    private var tiled = false
    var saving: Bool { pending != nil }

    init(_ app: Desktop, first: Bool, compare: String?) {
        self.app = app
        self.first = first
        self.compare = compare
        let config = WKWebViewConfiguration()
        if #available(macOS 12.3, *) { config.preferences.isElementFullscreenEnabled = true }
        web = WKWebView(frame: .zero, configuration: config)
        super.init()
        web.configuration.userContentController.add(self, name: "peekClose")
        web.configuration.userContentController.add(self, name: "peekWindow")
        web.uiDelegate = self
        web.navigationDelegate = self
        web.frame = window.contentView!.bounds
        web.autoresizingMask = [.width, .height]
        web.isHidden = true
        window.contentView!.addSubview(web)
        spinner.style = .spinning
        spinner.isDisplayedWhenStopped = false
        spinner.controlSize = .regular
        spinner.translatesAutoresizingMaskIntoConstraints = false
        window.contentView!.addSubview(spinner)
        NSLayoutConstraint.activate([spinner.centerXAnchor.constraint(equalTo: web.centerXAnchor),
                                     spinner.centerYAnchor.constraint(equalTo: web.centerYAnchor)])
        spinner.startAnimation(nil)
        window.title = "Peek"
        titleObservation = web.observe(\.title, options: [.new]) { [weak self] web, _ in
            let title = web.title ?? ""
            self?.window.title = title.isEmpty ? "Peek" : title
        }
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.tabbingMode = .disallowed
        window.minSize = NSSize(width: 460, height: 400)
        window.center()
        if first && !app.smoke { window.setFrameAutosaveName("PeekWorkspace") }
    }

    func beforeTile(width: CGFloat) {
        // A temporary comparison layout must not replace the normal launch frame.
        if first && !app.smoke && !tiled {
            window.setFrameAutosaveName("")
            window.saveFrame(usingName: "PeekWorkspace")
        }
        tiled = true
        window.minSize.width = min(460, width)
    }

    func windowDidEndLiveResize(_ notification: Notification) {
        guard tiled else { return }
        tiled = false
        if first && !app.smoke {
            window.saveFrame(usingName: "PeekWorkspace")
            window.setFrameAutosaveName("PeekWorkspace")
        }
    }

    func load() {
        guard let hub = app.hub, var parts = URLComponents(url: hub, resolvingAgainstBaseURL: false) else { return }
        parts.queryItems?.append(URLQueryItem(name: "w", value: id))
        if !first { parts.queryItems?.append(URLQueryItem(name: "pick", value: "1")) }
        if let ticket = compare { parts.queryItems?.append(URLQueryItem(name: "compare", value: ticket)) }
        guard let url = parts.url else { app.fail("Invalid local workspace address."); return }
        web.load(URLRequest(url: url))
        DispatchQueue.main.asyncAfter(deadline: .now() + 40) { [weak self] in
            if let workspace = self, !workspace.loaded { workspace.fail("Peek could not load its workspace.") }
        }
    }

    private func isHub(_ url: URL?) -> Bool {
        guard let url = url, let hub = app.hub else { return false }
        return url.scheme == hub.scheme && url.host == hub.host && url.port == hub.port && url.path == "/"
    }
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url, let frame = action.targetFrame else { decisionHandler(.cancel); return }
        let local = url.scheme == "http" && url.host == "127.0.0.1"
        let allowed = frame.isMainFrame ? isHub(url) : (local || url.absoluteString == "about:blank")
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        loaded = true
        spinner.stopAnimation(nil)
        spinner.removeFromSuperview()
        webView.isHidden = false
        window.makeFirstResponder(webView)
        if app.smoke {
            webView.evaluateJavaScript("""
                !!document.querySelector('#openLocalBtn')?.getClientRects().length &&
                !!document.querySelector('#newWindowBtn')?.getClientRects().length &&
                typeof peekPrepareClose === 'function' &&
                new URLSearchParams(location.search).get('w') === '\(id)' &&
                new URLSearchParams(location.search).get('pick') === \(first ? "null" : "'1'")
                """) { value, _ in
                guard value as? Bool == true, self.spinner.superview == nil,
                      let content = self.window.contentView, !webView.isHidden,
                      content.hitTest(NSPoint(x: content.bounds.midX, y: content.bounds.midY))?.isDescendant(of: webView) == true
                else { self.app.fail("Workspace did not initialize or the loading view is still covering it"); return }
                if self.first {
                    guard let item = self.app.applicationDockMenu(NSApp)?.items.first,
                          item.target === self.app, item.action == #selector(Desktop.newWindow)
                    else { self.app.fail("New Window missing from Dock menu."); return }
                    self.web.evaluateJavaScript("document.getElementById('newWindowBtn').click()")
                } else {
                    // Simulate cancelling the last save prompt during app-wide quit.
                    // The real close handshake is restored for the next close.
                    self.web.evaluateJavaScript("""
                        const original = window.peekPrepareClose;
                        window.peekPrepareClose = () => {
                            window.peekPrepareClose = original;
                            window.webkit.messageHandlers.peekClose.postMessage(false);
                        };
                        true
                        """) { value, _ in
                        guard value as? Bool == true else { self.app.fail("Could not exercise cancel."); return }
                        NSApp.terminate(nil)
                    }
                }
            }
        }
    }
    private func fail(_ reason: String) {
        if app.smoke { app.fail(reason); return }
        loaded = false
        let alert = NSAlert()
        alert.messageText = "Peek"
        alert.informativeText = reason
        alert.beginSheetModal(for: window) { _ in
            if self.saving { self.answer(false) }
            self.window.close()
        }
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        fail("The workspace stopped responding. Please reopen it.")
    }
    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: l("Continue", "继续"))
        alert.addButton(withTitle: l("Cancel", "取消"))
        alert.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        guard !app.quitting, !saving else { return false }
        if !loaded { return true }
        prepareClose { [weak self] ok in if ok { self?.window.close() } }
        return false
    }
    func windowWillClose(_ notification: Notification) {
        web.configuration.userContentController.removeScriptMessageHandler(forName: "peekWindow")
        web.configuration.userContentController.removeScriptMessageHandler(forName: "peekClose")
        titleObservation = nil
        web.stopLoading()
        web.uiDelegate = nil
        web.navigationDelegate = nil
        app.closed(self)
    }
    func prepareClose(_ completion: @escaping (Bool) -> Void) {
        if !loaded { completion(true); return }
        pending = completion
        web.evaluateJavaScript("window.peekPrepareClose()")
        scheduleTimeout()
    }
    private func scheduleTimeout() {
        let check = Timer(timeInterval: 12, repeats: false) { [weak self] _ in
            guard let self = self, self.saving else { return }
            if self.app.smoke { self.app.fail("Closing handshake timed out"); return }
            if self.window.attachedSheet != nil { self.scheduleTimeout(); return }
            let alert = NSAlert()
            alert.messageText = l("Could not confirm that edits were saved.", "无法确认标注是否已保存。")
            alert.addButton(withTitle: l("Keep Open", "继续编辑"))
            alert.addButton(withTitle: l("Close Anyway", "仍然关闭"))
            alert.beginSheetModal(for: self.window) { self.answer($0 == .alertSecondButtonReturn) }
        }
        timeout = check
        RunLoop.main.add(check, forMode: .common)
    }
    private func answer(_ ok: Bool) {
        guard let completion = pending else { return }
        timeout?.invalidate()
        timeout = nil
        pending = nil
        completion(ok)
    }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.webView === web, message.frameInfo.isMainFrame, isHub(message.frameInfo.request.url) else { return }
        if message.name == "peekClose", let ok = message.body as? Bool {
            answer(ok)
        } else if message.name == "peekWindow", let command = message.body as? String, !app.quitting, !saving {
            if command == "new" {
                app.openWindow(from: self)
            } else if command.hasPrefix("compare:") {
                let ticket = String(command.dropFirst("compare:".count))
                guard ticket.utf8.count == 32, ticket.allSatisfy({ "0123456789abcdef".contains($0) }) else { return }
                if window.styleMask.contains(.fullScreen) {
                    deferredCompare = ticket
                    window.toggleFullScreen(nil)
                } else {
                    app.openWindow(from: self, compare: ticket)
                }
            }
        }
    }
    func windowDidExitFullScreen(_ notification: Notification) {
        if let ticket = deferredCompare {
            deferredCompare = nil
            app.openWindow(from: self, compare: ticket)
        }
    }
}

let app = NSApplication.shared
let desktop = Desktop()
app.setActivationPolicy(.regular)
app.delegate = desktop
app.run()

import Cocoa
import WebKit

final class Desktop: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    let smoke = CommandLine.arguments.contains("--smoke-test")
    let server = Process()
    let lifetime = Pipe()
    let output = Pipe()
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1260, height: 810),
                          styleMask: [.titled, .resizable, .closable, .miniaturizable],
                          backing: .buffered, defer: false)
    let spinner = NSProgressIndicator()
    var web: WKWebView!
    var hub: URL?
    var loaded = false
    var pending = false
    var allowExit = false
    let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    func l(_ english: String, _ chinese: String) -> String { zh ? chinese : english }

    func applicationDidFinishLaunching(_ notification: Notification) {
        installMenus()
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "peekClose")
        if #available(macOS 12.3, *) { config.preferences.isElementFullscreenEnabled = true }
        web = WKWebView(frame: window.contentView!.bounds, configuration: config)
        web.uiDelegate = self
        web.navigationDelegate = self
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
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.minSize = NSSize(width: 800, height: 540)
        window.center()
        if !smoke { window.setFrameAutosaveName("PeekWorkspace") }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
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
            DispatchQueue.main.async { [weak self] in
                guard let app = self, !app.allowExit else { return }
                app.fail("The local image service stopped unexpectedly.")
            }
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
                   url.scheme == "http", url.host == "127.0.0.1", url.port != nil {
                    DispatchQueue.main.async {
                        self.hub = url
                        self.web.load(URLRequest(url: url))
                    }
                    return
                }
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 40) {
            if !self.loaded { self.fail("Peek could not load its workspace.") }
        }
    }

    func installMenus() {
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
        let full = windows.addItem(withTitle: l("Toggle Full Screen","切换全屏"), action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        full.keyEquivalentModifierMask = [.control, .command]
    }

    @objc func openFolder() { web.evaluateJavaScript("window.postMessage({type:'peek-local'},location.origin)") }
    @objc func home() { web.evaluateJavaScript("window.postMessage({type:'peek-home'},location.origin)") }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url, let frame = action.targetFrame else { decisionHandler(.cancel); return }
        let local = url.scheme == "http" && url.host == "127.0.0.1"
        let allowed = frame.isMainFrame ? (local && url.port == hub?.port) : (local || url.absoluteString == "about:blank")
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        loaded = true
        spinner.stopAnimation(nil)
        spinner.removeFromSuperview()
        webView.isHidden = false
        window.makeFirstResponder(webView)
        if smoke {
            webView.evaluateJavaScript("!!document.querySelector('#openLocalBtn')?.getClientRects().length && typeof peekPrepareClose === 'function'") { value, _ in
                guard value as? Bool == true, self.spinner.superview == nil,
                      let content = self.window.contentView, !webView.isHidden,
                      content.hitTest(NSPoint(x: content.bounds.midX, y: content.bounds.midY))?.isDescendant(of: webView) == true
                else { self.fail("Workspace did not initialize or the loading view is still covering it"); return }
                print("Peek WKWebView ready, workspace center unobstructed")
                NSApp.terminate(nil)
            }
        }
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        loaded = false
        fail("The workspace stopped responding. Please reopen Peek.")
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

    func windowShouldClose(_ sender: NSWindow) -> Bool { NSApp.terminate(nil); return false }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if allowExit || !loaded { return .terminateNow }
        if !pending {
            pending = true
            web.evaluateJavaScript("window.peekPrepareClose()")
            DispatchQueue.main.asyncAfter(deadline: .now() + 12) {
                guard self.pending, self.window.attachedSheet == nil else { return }
                if self.smoke { self.fail("Closing handshake timed out"); return }
                let alert = NSAlert()
                alert.messageText = self.l("Could not confirm that edits were saved.", "无法确认标注是否已保存。")
                alert.addButton(withTitle: self.l("Keep Open", "继续编辑"))
                alert.addButton(withTitle: self.l("Quit Anyway", "仍然退出"))
                alert.beginSheetModal(for: self.window) { self.answer($0 == .alertSecondButtonReturn) }
            }
        }
        return .terminateLater
    }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard pending, message.frameInfo.isMainFrame, let url = message.frameInfo.request.url,
              url.host == hub?.host, url.port == hub?.port, let ok = message.body as? Bool else { return }
        answer(ok)
    }
    func answer(_ ok: Bool) {
        guard pending else { return }
        pending = false
        allowExit = ok
        NSApp.reply(toApplicationShouldTerminate: ok)
    }
    func stop() {
        allowExit = true
        try? lifetime.fileHandleForWriting.close()
        for _ in 0..<100 where server.isRunning { Thread.sleep(forTimeInterval: 0.02) }
        if server.isRunning { server.terminate() }
    }
    func applicationWillTerminate(_ notification: Notification) { stop() }
    func fail(_ reason: String) {
        guard !allowExit else { return }
        stop()
        if smoke { fputs(reason + "\n", stderr); exit(1) }
        let alert = NSAlert()
        alert.messageText = "Peek"
        alert.informativeText = reason
        alert.runModal()
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
let desktop = Desktop()
app.setActivationPolicy(.regular)
app.delegate = desktop
app.run()

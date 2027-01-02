import AppKit
import SwiftUI

/// The settings, history and onboarding windows, one of each.
extension AppController {
    func window(_ key: String, title: String, view: some View, resizable: Bool = false) -> NSWindow {
        if let w = windows[key] { return w }
        let host = NSHostingController(rootView: view)
        let w = NSWindow(contentViewController: host)
        w.title = title
        w.styleMask = resizable ? [.titled, .closable, .miniaturizable, .resizable] : [.titled, .closable, .miniaturizable]
        w.isReleasedWhenClosed = false
        w.center()
        windows[key] = w
        return w
    }

    func present(_ w: NSWindow) {
        NSApp.activate(ignoringOtherApps: true)
        w.makeKeyAndOrderFront(nil)
    }

    func showSettings() {
        let w = window("settings", title: "Legato Settings", view: SettingsView(settings: settings, test: test, runTest: { [weak self] in
            self?.runTest()
        }, claude: { [weak self] in self?.claude($0) }))
        if settings.preset.usesLogin { claude(.status) }        // it may have changed in a terminal since
        present(w)
    }

    func showResult(_ result: Handoff) {
        results.show(result, again: { Handoff.load(Notifier.folder.appendingPathComponent(result.id)) })
    }

    func runTest() {
        test.reset()
        if !engine.running { try? engine.start() }
        guard engine.running else {
            test.ok = false
            test.result = "The engine isn’t running: set Engine Python under Advanced."
            return
        }
        let id = UUID().uuidString
        test.requestID = id
        test.running = true
        test.result = nil
        engine.send(["type": "test", "test_id": id, "model": settings.model, "base_url": settings.baseURL, "api_key": settings.apiKey])
    }

    func showHistory(select: String?) {
        history.reload(select: select)
        let w = window("history", title: "Legato History", view: HistoryView(state: history, rerun: { [weak self] task in
            self?.windows["history"]?.orderOut(nil)
            self?.startRun(task: task, context: AX.Context())
        }), resizable: true)
        present(w)
    }

    /// The card beside System Settings takes over from the setup window until every permission is on.
    func guidePermissions() {
        windows.removeValue(forKey: "onboarding")?.orderOut(nil)
        perms.startPolling()
        permissionCard.start()
    }

    func showOnboarding() {
        if permissionCard.running { permissionCard.start(); return }     // Permissions… from the menu: back to its list
        perms.startPolling()
        perms.hotkeyTried = false
        let w = window("onboarding", title: "Welcome to Legato", view: OnboardingView(
            perms: perms, settings: settings,
            allow: { [weak self] in self?.guidePermissions() },
            openSettings: { [weak self] in self?.showSettings() },
            relaunch: { [weak self] in self?.relaunch() },
            claude: { [weak self] in self?.claude($0) },
            done: { [weak self] in self?.windows["onboarding"]?.close() }))
        if settings.preset.usesLogin || settings.problem != nil { claude(.status) }      // for "Connect a model"
        w.delegate = self                           // the red button is Later too
        present(w)
        // macOS asks once more ("bypass the system private window picker") on the first capture: ask here, where the
        // window says to click Allow, not over the app of the first task
        if perms.launchedWithScreen {
            let c = capturer
            Task { _ = try? await c.image(size: CGSize(width: 64, height: 40)) }
        }
    }

    func finishOnboarding() {
        windows["onboarding"] = nil                 // the next Permissions… starts from the steps left then
        permissionCard.stop()
        settings.onboarded = true
        perms.stopPolling()
        refreshMenu()
        // on a full menu bar macOS hides the icon (behind the notch or the front app's menus): say where Legato is instead
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in
            guard let self else { return }
            defer { self.notifier.ask() }           // the last question of setup, after the alert
            guard self.statusItemHidden else { return }
            let a = NSAlert()
            a.messageText = "Legato is running, but its menu bar icon is hidden"
            a.informativeText = "Your menu bar is full, so macOS hid Legato’s icon (behind the notch or another app’s menus). Tap Fn or press ⌥⇧Space to open Legato. To see the icon, quit or remove other menu bar apps (hold ⌘ and drag their icons off the menu bar)."
            NSApp.activate(ignoringOtherApps: true)
            a.runModal()
        }
    }

    func relaunch() {
        let path = Bundle.main.bundlePath
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", #"sleep 1 && exec /usr/bin/open "$1""#, "legato-relaunch", path]
        try? p.run()
        NSApp.terminate(nil)
    }
}

extension AppController: NSWindowDelegate {
    func windowWillClose(_ n: Notification) {
        if (n.object as? NSWindow) === windows["onboarding"] { finishOnboarding() }
    }
}

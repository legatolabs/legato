import AppKit
import SwiftUI

/// Ties the pieces together: the menu bar item, the command bar, the HUD, the ghost cursor, the input monitor and the
/// engine. This file holds its state and start; a run (RunSession), the engine's messages (EngineProtocol), the
/// menu (MenuBar), the windows (Windows) and the captions (Captions) are extensions in their own files.
final class AppController: NSObject {
    let settings = AppSettings.shared
    let model = RunModel()
    let test = TestState()
    let perms = PermissionState()
    let engine = EngineClient()
    let capturer = ScreenCapturer()
    let monitor = InputMonitor()
    let hotkey = HotKey()
    lazy var ghost = GhostCursor()
    lazy var history = HistoryState(base: settings.runsDir)
    lazy var permissionCard = PermissionCardController(perms: perms, end: { [weak self] in self?.showOnboarding() },
                                                       later: { [weak self] in self?.finishOnboarding() },
                                                       relaunch: { [weak self] in self?.relaunch() })
    let updater = Updater()
    let results = ResultPanelController()
    lazy var notifier = Notifier(show: { [weak self] in self?.results.show($0) })
    var hud: HUDController!
    var bar: CommandBarController!
    var statusItem: NSStatusItem!

    var windows: [String: NSWindow] = [:]
    var heldWillAct: Int?                  // a go-ahead held while the run is paused
    var pendingAsk: (id: Int, kind: AskKind)?
    var pausedSincePlan = false            // the model's plan was made before a pause: look again first
    var pausedWhyNote = ""
    var watchFrom = Date.distantPast
    var stopFallback: DispatchWorkItem?
    var lastEngineAt = Date()              // the engine's last message: for the watchdog
    var watchdog: Timer?
    var engineHung: String?                // why the watchdog ended the engine, shown when it exits

    /// A run whose engine says nothing for this long while it should be working is ended. A model call takes at most
    /// about 250 s (two 60 s attempts and up to 120 s of waiting out a busy server, legato.model), commands 30 s.
    static let engineSilenceLimit: TimeInterval = 300

    enum AskKind { case click, engine }

    /// The last task's answer, offered as a follow-up the next time the command bar opens (for ten minutes).
    var lastResult: PriorResult?


    // ------------------------------------------------------------ start
    func start(forResult: Bool = false) {
        notifier.start()
        hud = HUDController(model: model, actions: HUDActions(
            pause: { [weak self] in self?.pause(what: "paused the run") },
            resume: { [weak self] in self?.resume() },
            stop: { [weak self] in self?.stop() },
            answer: { [weak self] yes in self?.answer(yes) },
            allowForTask: { [weak self] in self?.answer(true, always: true) },
            history: { [weak self] in self?.showHistory(select: self?.model.runID) },
            close: { [weak self] in self?.hud.hide(); self?.model.phase = .idle; self?.refreshMenu() },
            settings: { [weak self] in self?.showSettings() },
            amend: { [weak self] text in self?.amend(text) }))
        bar = CommandBarController(model: model, settings: settings,
                                   prior: { [weak self] in self?.lastResult.flatMap { Date().timeIntervalSince($0.at) < 600 ? $0 : nil } },
                                   submit: { [weak self] text, ctx, fu in self?.startRun(task: text, context: ctx, followUp: fu) },
                                   stop: { [weak self] in self?.stop() },
                                   openSettings: { [weak self] in self?.showSettings() })
        _ = ghost                                   // a window of ours exists before the first screenshot filter

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.image = MenuBarIcon.image(.idle)
        statusItem.button?.toolTip = "Legato"
        refreshMenu()

        monitor.onTakeover = { [weak self] why in self?.takeover(why) }
        monitor.onEscape = { [weak self] in
            guard let self, self.model.active else { return }
            self.stop()
        }
        monitor.onFnTap = { [weak self] in
            guard let self, self.settings.fnKey else { return }
            self.toggleCommandBar()
        }
        monitor.onFnHoldStart = { [weak self] in self?.startTalking() }
        monitor.onFnHoldEnd = { [weak self] in self?.endTalking() }
        monitor.onFnHoldCancel = { [weak self] in
            self?.voice.stop()
            self?.bar.stopListening()
        }
        monitor.install()
        hotkey.onPress = { [weak self] in self?.toggleCommandBar() }
        let hotkeyStatus = hotkey.register()
        if hotkeyStatus != noErr { NSLog("Legato: global shortcut unavailable (%d). Use New Task in the menu.", hotkeyStatus) }

        engine.onMessage = { [weak self] msg in self?.handle(msg) }
        engine.onExit = { [weak self] why in self?.engineExited(why) }
        try? engine.start()
        if settings.preset.usesLogin { claude(.status) }
        watchdog = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.checkEngine() }

        // the Mac sleeping or the screen locking mid-run: pause, so nothing is clicked on a screen no one sees
        let ws = NSWorkspace.shared.notificationCenter
        for (name, what) in [(NSWorkspace.willSleepNotification, "put the Mac to sleep"),
                             (NSWorkspace.screensDidSleepNotification, "let the display sleep"),
                             (NSWorkspace.sessionDidResignActiveNotification, "switched to another user")] {
            ws.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in self?.pause(what: what) }
        }
        DistributedNotificationCenter.default().addObserver(forName: .init("com.apple.screenIsLocked"), object: nil,
                                                            queue: .main) { [weak self] _ in self?.pause(what: "locked the screen") }

        perms.onChange = { [weak self] in
            self?.monitor.install()                 // Input Monitoring may just have been allowed
            self?.permissionCard.changed()
            if let c = self?.capturer { Task { await c.invalidate() } }
        }
        if forResult { return }
        // after the first time, only a missing permission brings it back: a task without a model says so itself
        if PermissionCardController.wasInterrupted() && !Permission.missing.isEmpty {
            guidePermissions()                      // reopened by macOS part way through the permissions: carry on
        } else if !settings.onboarded || !Permission.missing.isEmpty {
            showOnboarding()
        } else {
            notifier.ask()                          // someone set up before Legato had notifications
        }
    }

    func shutdown() {
        watchdog?.invalidate()
        if model.active { stop() }
        engine.stop()
    }

    func toggleCommandBar() {
        perms.hotkeyTried = true                    // onboarding's "Tap Fn" step moves on
        if model.phase == .finished { hud.hide(); model.phase = .idle }
        bar.toggle()
    }

    let voice = VoiceInput()
}

import AppKit

/// A run's life: start, pause, resume, stop, questions to the person, the go-ahead before each action, and hold Fn
/// to talk.
extension AppController {
    // ------------------------------------------------------------ hold Fn to talk
    func startTalking() {
        guard settings.fnKey, settings.holdToTalk, !model.active || model.phase != .confirming else { return }
        guard VoiceInput.authorized else {                // the first hold asks; the next one listens
            VoiceInput.authorize { [weak self] problem in
                if let problem { self?.voiceFailed(problem) }
            }
            return
        }
        if model.phase == .finished { hud.hide(); model.phase = .idle }
        bar.listen()
        voice.onText = { [weak self] t in self?.bar.heard(t) }
        do {
            try voice.start()
        } catch {
            bar.stopListening()
            voiceFailed(error.localizedDescription)
        }
    }

    /// A voice problem: shown on its own when idle, or beside the running task, which keeps its Stop control.
    func voiceFailed(_ problem: String) {
        guard model.active else { finishWithError(task: "Hold Fn to talk", problem); return }
        model.did("Hold Fn to talk: \(problem)")
        if model.phase == .paused { model.pausedWhy = "Hold Fn to talk: \(problem)" }   // the paused panel hides the feed
    }

    func endTalking() {
        guard voice.running else { return }
        voice.finish { [weak self] text in self?.bar.spoken(text) }
    }

    // ------------------------------------------------------------ a run
    /// The person's addition to the running task (typed in the HUD, or said with Fn while it runs).
    func amend(_ text: String) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard model.active, !t.isEmpty else { return }
        engine.send(["type": "amend", "id": model.runID, "text": t])
        model.did("Added to task: \(t.count > 40 ? String(t.prefix(39)) + "…" : t)")
    }

    func startRun(task: String, context: AX.Context, followUp: PriorResult? = nil) {
        if model.active { amend(task); return }
        if let problem = settings.problem {
            finishWithError(task: task, problem)
            showSettings()
            return
        }
        if !Permission.screen.granted || !Permission.accessibility.granted {
            finishWithError(task: task, "Legato needs Accessibility and Screen Recording first. Open Permissions… in the menu bar.")
            showOnboarding()
            return
        }
        if !engine.running {
            do { try engine.start() } catch {
                finishWithError(task: task, error.localizedDescription + " (Settings → Advanced)")
                return
            }
        }
        let id = Self.runID()
        lastEngineAt = Date()
        model.reset(task: task, id: id)
        heldWillAct = nil
        pendingAsk = nil
        pausedSincePlan = false
        Task { await capturer.invalidate() }
        monitor.install()
        monitor.resetMovement()
        monitor.watching = true
        watchFrom = Date().addingTimeInterval(0.8)      // the hand that just pressed Return is not a takeover
        hud.show()
        refreshMenu()
        engine.send(["type": "run", "id": id, "task": task, "context": context.summary, "model": settings.model,
                     "base_url": settings.baseURL, "api_key": settings.apiKey, "max_steps": settings.maxSteps, "max_cost_usd": settings.maxCost, "image_max": settings.imageMax, "wait_scope": "screen", "shell": settings.allowShell,
                     "runs_dir": settings.runsDir.path, "repeats": settings.repeats,
                     "follow_up": followUp.map { ["task": $0.task, "result": $0.result] } ?? [:]])
    }

    static func runID() -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmmss"
        return f.string(from: Date()) + "-" + UUID().uuidString.prefix(4).lowercased()
    }

    func finishWithError(task: String, _ message: String) {
        model.reset(task: task, id: "")
        model.phase = .finished
        model.status = "error"
        model.message = message
        hud.show()
        refreshMenu()
    }

    /// `what` finishes "you …" for the person and "the person …" for the model: "moved the mouse", "paused the run".
    func pause(what: String) {
        guard model.active, model.phase != .paused else { return }
        if model.phase == .confirming { return }        // a question is already waiting for the person
        model.phase = .paused
        model.pausedWhy = "You \(what). Resume when you’re ready."
        pausedSincePlan = true
        pausedWhyNote = "The person \(what)."
        ghost.say("Paused")
        refreshMenu()
    }

    func takeover(_ why: String) {
        guard Date() > watchFrom, [.thinking, .acting, .starting].contains(model.phase) else { return }
        pause(what: why)
    }

    func resume() {
        guard model.phase == .paused else { return }
        model.phase = .thinking
        model.line = "Looking at the screen again…"
        lastEngineAt = Date()
        monitor.resetMovement()
        watchFrom = Date().addingTimeInterval(0.5)
        if let id = heldWillAct {
            heldWillAct = nil
            replan(id)
        }
        refreshMenu()
    }

    func replan(_ id: Int) {
        pausedSincePlan = false
        engine.reply(id, ["replan": pausedWhyNote.isEmpty ? "The person paused the run." : pausedWhyNote])
    }

    func stop() {
        guard model.active else { return }
        model.stopping = true
        if let id = heldWillAct { engine.reply(id, ["stop": "stopped from the Legato app"]); heldWillAct = nil }
        if let ask = pendingAsk { engine.reply(ask.id, ["stop": "stopped from the Legato app"]); pendingAsk = nil }
        if model.phase == .paused || model.phase == .confirming { model.phase = .thinking }
        engine.send(["type": "stop"])
        monitor.watching = false
        stopFallback?.cancel()
        let work = DispatchWorkItem { [weak self] in                 // the engine went quiet: end the run here
            guard let self, self.model.active else { return }
            self.finished(["status": "stopped", "message": "Stopped.", "steps": self.model.turn])
        }
        stopFallback = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 5, execute: work)
    }

    func answer(_ yes: Bool, always: Bool = false) {
        guard let ask = pendingAsk else { return }
        pendingAsk = nil
        model.phase = .acting
        lastEngineAt = Date()
        switch ask.kind {
        case .click:
            if yes { go(ask.id, line: model.line) } else {
                engine.reply(ask.id, ["deny": model.question])
                model.phase = .thinking
                model.line = "Not allowed. Thinking again…"
            }
        case .engine:
            if yes { monitor.beginActing() }
            engine.reply(ask.id, ["allow": yes, "always": always])
        }
        model.question = ""
        model.setChoices()
        refreshMenu()
    }

    func ask(_ id: Int, kind: AskKind, question: String) {
        pendingAsk = (id, kind)
        if kind == .click { model.setChoices(forTask: false) }      // a click is asked about each time
        model.phase = .confirming
        model.question = question
        hud.show()
        NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested,
                             userInfo: [.announcement: question, .priority: NSAccessibilityPriorityLevel.high.rawValue])
        NSSound(named: "Tink")?.play()
        refreshMenu()
    }

    /// Wait out a pause before quitting apps; false (after replying stop) when the run was stopped meanwhile.
    func heldWhilePaused(_ id: Int) async -> Bool {
        while model.phase == .paused && !model.stopping {
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        if model.stopping || !model.active {
            engine.reply(id, ["stop": "stopped from the Legato app"])
            return false
        }
        return true
    }

    /// Hold the engine's request until Resume or Stop. The engine can do no work on this run while it waits.
    func authenticationHandoff(_ id: Int) {
        heldWillAct = id
        pausedSincePlan = true
        pausedWhyNote = "The person returned control after an authentication handoff."
        model.phase = .paused
        model.pausedWhy = "Finish signing in or verifying in the app, then choose Resume."
        monitor.endActing()
        ghost.hide()
        hud.show()
        refreshMenu()
    }

    func willAct(_ id: Int, _ m: [String: Any]) {
        if model.stopping || !model.active { engine.reply(id, ["stop": "stopped from the Legato app"]); return }
        if model.phase == .paused { heldWillAct = id; return }
        if pausedSincePlan { replan(id); return }

        let a = m["action"] as? [String: Any] ?? [:]
        let type = a["type"] as? String ?? ""
        let describe = m["describe"] as? String ?? type
        let x = (a["x"] as? NSNumber)?.doubleValue, y = (a["y"] as? NSNumber)?.doubleValue

        var caption = Self.caption(type: type, a: a, describe: describe)
        if let x, let y {
            let p = CGPoint(x: x, y: y)
            hud.avoid(p)
            var el: AX.Element?
            if Self.clicks.contains(type) {
                el = elementUnder(p)
                if let label = el?.label, !label.isEmpty { caption += " · \(label)" }
            }
            model.line = caption
            if settings.ghostCursor { ghost.move(to: p, caption: caption, click: Self.clicks.contains(type)) }
            if settings.guardClicks, Self.clicks.contains(type), let el, let why = AX.risk(of: el.label) {
                let place = el.app.isEmpty ? "" : " in \(el.app)"
                ask(id, kind: .click, question: "\(Self.verb(type)) “\(el.label)”\(place). That \(why).")
                return
            }
        } else {
            model.line = caption
            if settings.ghostCursor { ghost.say(caption) }
        }
        go(id, line: caption)
    }

    func go(_ id: Int, line: String) {
        model.phase = .acting
        model.line = line
        model.did(line)
        monitor.beginActing()
        engine.reply(id, ["go": true])
    }

    /// The control under the agent's target. Our own overlay must not answer for it.
    func elementUnder(_ p: CGPoint) -> AX.Element? {
        guard Permission.accessibility.granted else { return nil }
        let mine = NSRunningApplication.current.localizedName ?? "Legato"
        if let el = AX.element(at: p), el.app != mine { return el }
        return ghost.hidden { AX.element(at: p) }.flatMap { $0.app == mine ? nil : $0 }
    }
}

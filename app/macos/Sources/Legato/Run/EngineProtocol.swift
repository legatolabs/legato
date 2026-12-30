import AppKit

/// The engine's messages: events (a run's progress), requests (a screenshot, the go-ahead, a question), and the
/// watchdog that ends an engine gone quiet.
extension AppController {
    func handle(_ msg: [String: Any]) {
        lastEngineAt = Date()
        switch msg["type"] as? String {
        case "ready":
            monitor.enginePid = pid_t(msg["pid"] as? Int ?? Int(engine.pid))
        case "event":
            event(msg)
        case "request":
            request(msg)
        case "notify":
            if msg["method"] as? String == "acted" { monitor.endActing() }
        default:
            break
        }
    }

    func event(_ m: [String: Any]) {
        let name = m["event"] as? String ?? ""
        if name == "test_result" {
            guard let id = m["test_id"] as? String, id == test.requestID else { return }
            test.requestID = nil
            test.running = false
            test.ok = m["ok"] as? Bool ?? false
            if test.ok {
                let sees = m["sees_images"] as? Bool ?? false
                test.result = String(format: "Answered in %.1f s", m["seconds"] as? Double ?? 0)
                    + (sees ? " and reads images." : ". The image check was inconclusive.")
            } else {
                test.result = m["error"] as? String ?? "failed"
            }
            return
        }
        if name == "claude" { claudeChanged(m); return }
        guard (m["id"] as? String) == model.runID || name == "finished" else { return }
        switch name {
        case "run_started":
            model.phase = .thinking
            model.line = "Looking at the screen…"
            if let r = m["routine"] as? [String: Any], let from = r["from"] as? String {
                model.routine = "Reusing \(r["steps"] as? Int ?? 0) steps that worked " + Self.when(runID: from)
            }
        case "thinking":
            model.turn = m["turn"] as? Int ?? model.turn
            if model.phase != .paused && model.phase != .confirming {
                model.phase = .thinking
                model.line = "Thinking…"
            }
        case "plan":
            let text = (m["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty { model.thought = text.replacingOccurrences(of: "\n", with: " ") }
            if let u = m["usage"] as? [String: Any] { model.cost = u["cost_usd"] as? Double ?? model.cost }
        case "requirements":
            model.requirements = RunModel.Requirement.list(m["items"])
        case "step":
            model.turn = m["turn"] as? Int ?? model.turn
            for l in RunModel.toolLines(m["actions"] as? [String] ?? []) { model.did(l) }
            if let u = m["usage"] as? [String: Any] { model.cost = u["cost_usd"] as? Double ?? model.cost }
        case "finished":
            if let id = m["id"] as? String, id != model.runID, !model.runID.isEmpty { return }
            finished(m)
        default:
            break
        }
    }

    func finished(_ m: [String: Any]) {
        stopFallback?.cancel()
        monitor.watching = false
        heldWillAct = nil
        pendingAsk = nil
        model.phase = .finished
        model.stopping = false
        model.status = m["status"] as? String ?? "error"
        let err = m["error"] as? String ?? ""
        let msg = (m["message"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        model.message = model.status == "error" ? (err.isEmpty ? msg : err) : msg
        if model.status == "max_steps" && model.message.isEmpty {
            model.message = "It used all \(settings.maxSteps) turns. You can allow more in Settings."
        }
        model.turn = m["steps"] as? Int ?? model.turn
        model.wall = m["wall_s"] as? Double ?? model.started.map { Date().timeIntervalSince($0) } ?? 0
        if let u = m["usage"] as? [String: Any] { model.cost = u["cost_usd"] as? Double ?? model.cost }
        if model.status == "error" && settings.preset.usesLogin { claude(.status) }     // signed out since, perhaps
        ghost.hide()
        hud.show()
        if ["done", "failed"].contains(model.status) && !model.message.isEmpty {
            lastResult = PriorResult(task: model.task, result: model.message, at: Date())
        }
        let long = model.message.count > 220 || model.message.split(separator: "\n").count > 3
        if model.status == "done" && !long { hud.hide(after: 12) }   // an answer to read stays until closed
        refreshMenu()
        if windows["history"]?.isVisible == true { history.reload(select: model.runID) }
    }

    func engineExited(_ why: String) {
        monitor.enginePid = 0
        if [.checking, .signingIn].contains(settings.claude.state) { settings.claude = ClaudeLogin() }
        let hung = engineHung
        engineHung = nil
        if model.active {
            finished(["status": "error", "error": (hung ?? why) + " See Settings → Advanced → Show engine log."])
        }
    }

    /// The watchdog: a run that should be working but has heard nothing from the engine for too long ends the engine.
    /// Paused runs and questions waiting for the person don't count: there the app is the one holding things up.
    func checkEngine() {
        guard model.active, engine.running, engineHung == nil,
              [.starting, .thinking, .acting].contains(model.phase) else { return }
        let silent = Date().timeIntervalSince(lastEngineAt)
        guard silent > Self.engineSilenceLimit else { return }
        engineHung = "The engine stopped responding (nothing for \(Int(silent)) s), so Legato ended it. The next task starts a new one."
        engine.kill()
    }

    func request(_ m: [String: Any]) {
        guard let id = m["id"] as? Int, let method = m["method"] as? String else { return }
        switch method {
        case "capture":
            let kind = m["kind"] as? String ?? "png"
            if model.stopping { engine.reply(id, ["stop": "stopped from the Legato app"]); return }
            let s = m["size"] as? [Double] ?? []
            let size = s.count == 2 ? CGSize(width: s[0], height: s[1]) : MainDisplay.frame.size
            let front = (m["scope"] as? String) == "app" ? NSWorkspace.shared.frontmostApplication?.processIdentifier : nil
            let capturer = self.capturer
            Task.detached {
                do {
                    if kind == "digest" {
                        let img = try await capturer.image(size: size, frontPid: front)
                        let d = ScreenCapturer.md5(img)
                        // the whole screen also comes as a grid of cells, so the wait can leave out what moves on its own
                        let cells = front == nil ? ScreenCapturer.cellDigests(img, cell: ScreenCapturer.cell) : []
                        await MainActor.run { self.engine.reply(id, ["digest": d, "cells": cells]) }
                    } else {
                        let (url, got) = try await capturer.png(size: size)
                        await MainActor.run {
                            self.engine.reply(id, ["path": url.path, "size": [Int(got.width), Int(got.height)]])
                        }
                    }
                } catch {
                    let granted = CGPreflightScreenCaptureAccess()
                    let text = granted ? error.localizedDescription
                        : "Screen Recording is off for Legato (Permissions… in the menu bar)."
                    await MainActor.run { self.engine.reply(id, ["error": text]) }
                }
            }
        case "focus":
            // an app the agent opened with the shell: bring it to the front (see AppFocus)
            let name = m["app"] as? String, bundle = m["bundle"] as? String, url = m["url"] as? String
            Task { @MainActor in
                while self.model.phase == .paused && !self.model.stopping {     // no window switch while paused
                    try? await Task.sleep(nanoseconds: 200_000_000)
                }
                if self.model.stopping || !self.model.active {
                    self.engine.reply(id, ["stop": "stopped from the Legato app"])
                    return
                }
                if self.pausedSincePlan, m["step"] as? Bool == true {   // a focus step: look again first, like will_act
                    self.replan(id)
                    return
                }
                let ok = await AppFocus.bring(name: name, bundle: bundle, url: url)
                self.engine.reply(id, ["ok": ok, "front": NSWorkspace.shared.frontmostApplication?.localizedName ?? ""])
            }
        case "auth_handoff":
            guard model.active, !model.stopping else {
                engine.reply(id, ["stop": "stopped from the Legato app"])
                return
            }
            authenticationHandoff(id)
        case "will_act":
            willAct(id, m)
        case "confirm":
            monitor.endActing()
            if model.stopping { engine.reply(id, ["stop": "stopped from the Legato app"]); return }
            let q = m["question"] as? String ?? "do something that can’t be undone"
            // a question with its own answers (quit_apps: "Discard and quit" / "Keep TextEdit open") is asked as it is
            model.setChoices(title: m["title"] as? String, yes: m["yes"] as? String, no: m["no"] as? String,
                             forTask: (m["once"] as? Bool) != true)
            ask(id, kind: .engine, question: m["text"] as? String ?? "The agent wants to \(q).")
        case "apps":
            Task { @MainActor in self.engine.reply(id, ["apps": AppQuit.running()]) }
        case "quit_apps":
            let names = m["apps"] as? [String] ?? []
            Task { @MainActor in
                guard await self.heldWhilePaused(id) else { return }
                if self.pausedSincePlan {                 // the task may have been edited: look again first
                    self.monitor.endActing()
                    self.replan(id)
                    return
                }
                let r = await AppQuit.quit(names)
                self.lastEngineAt = Date()
                self.monitor.endActing()
                self.engine.reply(id, ["quit": r.quit, "unsaved": r.unsaved, "still_open": r.stillOpen])
            }
        case "resolve_unsaved":
            let name = m["app"] as? String ?? "", discard = m["discard"] as? Bool ?? false
            Task { @MainActor in
                guard await self.heldWhilePaused(id) else { return }
                let r = await AppQuit.resolve(name, discard: discard) { [weak self] in self?.model.stopping ?? true }
                self.lastEngineAt = Date()
                self.monitor.endActing()
                self.engine.reply(id, ["quit": r.quit, "pressed": r.pressed])
            }
        default:
            engine.reply(id, ["error": "unknown request \(method)"])
        }
    }
}

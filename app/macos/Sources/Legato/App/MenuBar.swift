import AppKit

/// The menu bar item: its menu, its icon, and whether macOS hid it.
extension AppController {
    func refreshMenu() {
        let menu = NSMenu()
        if model.active {
            let t = NSMenuItem(title: "Working: \(model.task.prefix(48))", action: nil, keyEquivalent: "")
            t.isEnabled = false
            menu.addItem(t)
            if model.phase == .paused {
                menu.addItem(item("Resume", #selector(menuResume)))
            } else {
                menu.addItem(item("Pause", #selector(menuPause)))
            }
            menu.addItem(item("Stop", #selector(menuStop)))
        } else {
            let n = item("New Task…", #selector(menuNewTask))
            n.keyEquivalent = " "
            n.keyEquivalentModifierMask = [.option, .shift]
            menu.addItem(n)
        }
        menu.addItem(.separator())
        if Bundle.main.url(forResource: "THIRD_PARTY_NOTICES", withExtension: "txt") != nil {
            menu.addItem(item("Acknowledgements…", #selector(menuNotices)))
        }
        menu.addItem(item("History…", #selector(menuHistory)))
        menu.addItem(item("Settings…", #selector(menuSettings), key: ","))
        let missing = Permission.missing
        menu.addItem(item(missing.isEmpty ? "Permissions…" : "Permissions… (\(missing.count) missing)", #selector(menuOnboarding)))
        if updater.enabled { menu.addItem(item("Check for Updates…", #selector(menuUpdates))) }
        menu.addItem(.separator())
        menu.addItem(item("Quit Legato", #selector(menuQuit), key: "q"))
        statusItem.menu = menu
        let icon: MenuBarIcon.State
        switch model.phase {
        case .paused: icon = .paused
        case .confirming: icon = .attention
        case .starting, .thinking, .acting: icon = .running
        default: icon = missing.isEmpty ? .idle : .attention
        }
        statusItem.button?.image = MenuBarIcon.image(icon)
    }

    func item(_ title: String, _ sel: Selector, key: String = "") -> NSMenuItem {
        let i = NSMenuItem(title: title, action: sel, keyEquivalent: key)
        i.target = self
        return i
    }

    @objc private func menuNewTask() { bar.show() }
    @objc private func menuPause() { pause(what: "paused the run") }
    @objc private func menuResume() { resume() }
    @objc private func menuStop() { stop() }
    @objc private func menuNotices() {
        if let url = Bundle.main.url(forResource: "THIRD_PARTY_NOTICES", withExtension: "txt") { NSWorkspace.shared.open(url) }
    }
    @objc private func menuHistory() { showHistory(select: nil) }
    @objc private func menuSettings() { showSettings() }
    @objc private func menuOnboarding() { showOnboarding() }
    @objc private func menuQuit() { NSApp.terminate(nil) }
    @objc private func menuUpdates() { updater.check() }

    /// macOS hid the status item: not drawn (no room left of the other items), behind the notch, or off screen.
    var statusItemHidden: Bool {
        guard let w = statusItem.button?.window, let screen = w.screen ?? NSScreen.main else { return true }
        if !w.occlusionState.contains(.visible) { return true }
        if let left = screen.auxiliaryTopLeftArea, let right = screen.auxiliaryTopRightArea {
            let x = w.frame.midX - screen.frame.minX
            if x > left.maxX && x < right.minX { return true }
        }
        return !screen.frame.intersects(w.frame)
    }
}

/// The whole-note mark, drawn as a template image for the menu bar.
enum MenuBarIcon {
    enum State { case idle, running, paused, attention }

    static func image(_ state: State) -> NSImage {
        let size = NSSize(width: 20, height: 16)
        let img = NSImage(size: size, flipped: false) { rect in
            NSColor.black.setStroke()
            NSColor.black.setFill()
            // the note: an oval tilted like a whole note, with a tilted hole
            let center = NSPoint(x: 8.5, y: rect.midY)
            let outer = NSBezierPath(ovalIn: NSRect(x: center.x - 6.5, y: center.y - 4.6, width: 13, height: 9.2))
            let inner = NSBezierPath(ovalIn: NSRect(x: center.x - 2.4, y: center.y - 3.6, width: 4.8, height: 7.2))
            let tilt = AffineTransform(rotationByDegrees: -24)
            var t = AffineTransform(translationByX: -center.x, byY: -center.y)
            t.append(tilt)
            t.append(AffineTransform(translationByX: center.x, byY: center.y))
            let innerTilt = AffineTransform(rotationByDegrees: 30)
            var ti = AffineTransform(translationByX: -center.x, byY: -center.y)
            ti.append(innerTilt)
            ti.append(AffineTransform(translationByX: center.x, byY: center.y))
            outer.transform(using: t)
            inner.transform(using: ti)
            let note = NSBezierPath()
            note.append(outer)
            note.append(inner.reversed)
            note.windingRule = .evenOdd
            note.fill()
            switch state {
            case .idle:
                break
            case .running:
                NSBezierPath(ovalIn: NSRect(x: 16, y: rect.midY - 2, width: 4, height: 4)).fill()
            case .paused:
                NSBezierPath(rect: NSRect(x: 16, y: rect.midY - 3.5, width: 1.4, height: 7)).fill()
                NSBezierPath(rect: NSRect(x: 18.4, y: rect.midY - 3.5, width: 1.4, height: 7)).fill()
            case .attention:
                NSBezierPath(rect: NSRect(x: 17.3, y: rect.midY - 1, width: 1.6, height: 5.5)).fill()
                NSBezierPath(ovalIn: NSRect(x: 17.3, y: rect.midY - 4, width: 1.6, height: 1.6)).fill()
            }
            return true
        }
        img.isTemplate = true
        return img
    }
}

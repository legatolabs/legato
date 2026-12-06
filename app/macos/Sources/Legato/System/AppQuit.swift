import AppKit
import ApplicationServices

/// Quitting apps for the agent's `quit_apps` tool. `NSRunningApplication.terminate()` asks an app to quit the way the
/// Dock's Quit does: no Apple Event of ours, so no Automation prompt, and nothing blocks when an app has unsaved work.
/// That app stays open with its save panel, which `resolve` answers through Accessibility once the person has chosen.
@MainActor
enum AppQuit {
    /// Apps with a window or a Dock icon, by name, without Legato and Finder.
    static func running() -> [String] {
        let me = Bundle.main.bundleIdentifier
        return NSWorkspace.shared.runningApplications
            .filter { $0.activationPolicy == .regular && $0.bundleIdentifier != me && $0.bundleIdentifier != "com.apple.finder" }
            .compactMap(\.localizedName)
    }

    private struct Prompt {
        let app: NSRunningApplication
        let panel: AXUIElement
        let discard: AXUIElement
        let cancel: AXUIElement
        let title: String
    }
    private static var pending: [String: Prompt] = [:]

    /// Bind a decision only to a fresh, recognizable save panel of the exact process asked to quit.
    static func quit(_ names: [String], timeout: TimeInterval = 8) async -> (quit: [String], unsaved: [String], stillOpen: [String]) {
        pending.removeAll()
        var waiting: [(String, NSRunningApplication)] = []
        var quit: [String] = [], unsaved: [String] = [], stillOpen: [String] = []
        for name in names {
            let matches = NSWorkspace.shared.runningApplications.filter {
                $0.localizedName == name && $0.activationPolicy == .regular &&
                    $0.bundleIdentifier != Bundle.main.bundleIdentifier && $0.bundleIdentifier != "com.apple.finder"
            }
            guard matches.count == 1, let app = matches.first,
                  panels(app)?.isEmpty == true, app.terminate() else {
                stillOpen.append(name)
                continue
            }
            waiting.append((name, app))
        }
        let deadline = ProcessInfo.processInfo.systemUptime + timeout
        while !waiting.isEmpty {
            waiting.removeAll { entry in
                let (name, app) = entry
                if app.isTerminated { quit.append(name); return true }
                if let prompt = savePrompt(app) {
                    pending[name] = prompt
                    unsaved.append(name)
                    return true
                }
                return false
            }
            if waiting.isEmpty || ProcessInfo.processInfo.systemUptime >= deadline { break }
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        return (quit, unsaved, stillOpen + waiting.map { $0.0 })
    }

    /// Each choice applies to one visible panel and can be consumed once.
    static func resolve(_ name: String, discard: Bool, timeout: TimeInterval = 3,
                        stopped: () -> Bool = { false }) async -> (quit: Bool, pressed: [String]) {
        guard let initial = pending.removeValue(forKey: name) else { return (false, []) }
        if initial.app.isTerminated { return (true, []) }
        guard !stopped(), let live = savePrompt(initial.app), CFEqual(initial.panel, live.panel),
              CFEqual(initial.cancel, live.cancel), CFEqual(initial.discard, live.discard),
              initial.title == live.title else { return (false, []) }
        let button = discard ? live.discard : live.cancel
        let sent = AXUIElementPerformAction(button, kAXPressAction as CFString)
        // A process that exits inside its button handler can disappear before replying to AX.
        let deadline = ProcessInfo.processInfo.systemUptime + timeout
        while discard && !initial.app.isTerminated && ProcessInfo.processInfo.systemUptime < deadline {
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        return (initial.app.isTerminated, sent == .success ? [discard ? live.title : "Cancel"] : [])
    }

    private static func savePrompt(_ app: NSRunningApplication) -> Prompt? {
        guard let open = panels(app), open.count == 1, let panel = open.first else { return nil }
        var buttons: [String: [AXUIElement]] = [:]
        func walk(_ node: AXUIElement, _ depth: Int) {
            guard depth < 8 else { return }
            if string(node, kAXRoleAttribute) == kAXButtonRole as String, let title = string(node, kAXTitleAttribute) {
                buttons[title, default: []].append(node)
            }
            for child in children(node) { walk(child, depth + 1) }
        }
        walk(panel, 0)
        guard let cancel = buttons["Cancel"], cancel.count == 1 else { return nil }
        var titles = ["Discard Changes and Quit"]
        if buttons["Save"]?.count == 1 { titles += ["Don’t Save", "Don't Save", "Discard Changes"] }
        let choices = titles.filter { buttons[$0] != nil }
        guard choices.count == 1, let title = choices.first, let choice = buttons[title], choice.count == 1 else { return nil }
        return Prompt(app: app, panel: panel, discard: choice[0], cancel: cancel[0], title: title)
    }

    private static func panels(_ app: NSRunningApplication) -> [AXUIElement]? {
        var value: CFTypeRef?
        let root = AXUIElementCreateApplication(app.processIdentifier)
        guard AXUIElementCopyAttributeValue(root, kAXWindowsAttribute as CFString, &value) == .success,
              let windows = value as? [AXUIElement] else { return nil }
        var result: [AXUIElement] = []
        for window in windows {
            let subrole = string(window, kAXSubroleAttribute)
            if subrole == kAXDialogSubrole as String || subrole == kAXSystemDialogSubrole as String {
                result.append(window)
            } else {
                result += children(window).filter { string($0, kAXRoleAttribute) == kAXSheetRole as String }
            }
        }
        return result
    }

    private static func string(_ e: AXUIElement, _ attr: String) -> String? {
        var v: CFTypeRef?
        return AXUIElementCopyAttributeValue(e, attr as CFString, &v) == .success ? v as? String : nil
    }

    private static func children(_ e: AXUIElement) -> [AXUIElement] {
        var v: CFTypeRef?
        AXUIElementCopyAttributeValue(e, kAXChildrenAttribute as CFString, &v)
        return (v as? [AXUIElement]) ?? []
    }
}

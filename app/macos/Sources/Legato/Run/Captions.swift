import Foundation

/// What the HUD and the ghost cursor say about an action ("Click · Send", "Pressing ⌘S") and when a routine ran.
extension AppController {
    static let clicks: Set<String> = ["click", "double_click", "triple_click", "right_click"]

    /// "on 18 Nov" or "earlier today" for a run id (yyyyMMdd-HHmmss-xxxx).
    static func when(runID: String) -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmmss"
        guard let d = f.date(from: String(runID.prefix(15))) else { return "before" }
        if Calendar.current.isDateInToday(d) { return "earlier today" }
        if Calendar.current.isDateInYesterday(d) { return "yesterday" }
        let g = DateFormatter()
        g.dateFormat = "d MMM"
        return "on " + g.string(from: d)
    }

    static func verb(_ type: String) -> String {
        switch type {
        case "double_click": return "Double-click"
        case "triple_click": return "Triple-click"
        case "right_click": return "Right-click"
        case "drag": return "Drag"
        case "scroll": return "Scroll"
        default: return "Click"
        }
    }

    static func caption(type: String, a: [String: Any], describe: String) -> String {
        switch type {
        case "click", "double_click", "triple_click", "right_click", "drag": return verb(type)
        case "scroll": return "Scroll \(a["direction"] as? String ?? "down")"
        case "type":
            let t = (a["text"] as? String ?? "").replacingOccurrences(of: "\n", with: "⏎")
            return "Typing “\(t.prefix(40))\(t.count > 40 ? "…" : "")”"
        case "key": return "Pressing " + prettyKeys(a["keys"] as? String ?? "")
        case "wait": return "Waiting"
        default: return describe
        }
    }

    static func prettyKeys(_ keys: String) -> String {
        let map = ["super": "⌘", "cmd": "⌘", "command": "⌘", "ctrl": "⌘", "control": "⌃", "alt": "⌥", "option": "⌥",
                   "shift": "⇧", "Return": "↩", "Escape": "Esc", "Tab": "⇥", "BackSpace": "⌫", "Delete": "⌦",
                   "space": "Space", "Up": "↑", "Down": "↓", "Left": "←", "Right": "→"]
        return keys.split(separator: " ").map { combo in
            combo.split(separator: "+").map { k in map[String(k)] ?? String(k).uppercased() }.joined()
        }.joined(separator: " ")
    }
}

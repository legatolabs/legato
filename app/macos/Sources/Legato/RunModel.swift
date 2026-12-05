import Foundation

/// What the HUD, the command bar and the menu show about the current run.
final class RunModel: ObservableObject {
    enum Phase: Equatable { case idle, starting, thinking, acting, paused, confirming, finished }

    @Published var phase: Phase = .idle
    @Published var task = ""
    @Published var turn = 0
    @Published var line = ""               // what the agent is doing now
    @Published var thought = ""            // the model's latest words, when it writes any
    @Published var started: Date?
    @Published var cost: Double = 0
    @Published var pausedWhy = ""
    @Published var question = ""           // what the agent wants a yes for
    @Published var askTitle = "Allow this?"
    @Published var yesLabel = "Allow"
    @Published var noLabel = "Don’t allow"
    @Published var canAllowForTask = true      // "Allow for this task": the same kind of question is not asked again
    @Published var status = ""             // done, failed, stopped, error, max_steps, cost_cap
    @Published var message = ""            // the model's final words, or the error
    @Published var wall: Double = 0
    @Published var runID = ""
    @Published var stopping = false
    @Published var feed: [String] = []         // what it has done this run, oldest first (the HUD shows the last few)
    @Published var routine = ""                // "Repeating steps that worked on 18 Nov" when the engine found some
    @Published var requirements: [Requirement] = []   // the run's checklist, from the engine's "requirements" event

    var active: Bool { [.starting, .thinking, .acting, .paused, .confirming].contains(phase) }

    func reset(task: String, id: String) {
        phase = .starting
        self.task = task
        runID = id
        turn = 0
        line = "Starting…"
        thought = ""
        started = Date()
        cost = 0
        pausedWhy = ""
        question = ""
        setChoices()
        status = ""
        message = ""
        wall = 0
        stopping = false
        feed = []
        routine = ""
        requirements = []
    }

    /// The answers the next question offers (the defaults: Allow, Don’t allow, Allow for this task).
    func setChoices(title: String? = nil, yes: String? = nil, no: String? = nil, forTask: Bool = true) {
        askTitle = title ?? "Allow this?"
        yesLabel = yes ?? "Allow"
        noLabel = no ?? "Don’t allow"
        canAllowForTask = forTask
    }

    /// Add a done step to the feed, in the past tense ("Typing “x”" -> "Typed “x”"), skipping repeats and waits.
    func did(_ caption: String) {
        let past = RunModel.past(caption)
        guard !past.isEmpty, feed.last != past else { return }
        feed.append(past)
        if feed.count > 40 { feed.removeFirst(feed.count - 40) }
    }

    static func past(_ c: String) -> String {
        let swaps = [("Typing ", "Typed "), ("Pressing ", "Pressed "), ("Double-click", "Double-clicked"),
                     ("Triple-click", "Triple-clicked"), ("Right-click", "Right-clicked"), ("Click", "Clicked"),
                     ("Scroll ", "Scrolled "), ("Drag", "Dragged")]
        if c.hasPrefix("Waiting") || c.hasPrefix("Starting") || c.hasPrefix("Thinking") || c.hasPrefix("Looking") { return "" }
        for (a, b) in swaps where c.hasPrefix(a) { return b + c.dropFirst(a.count) }
        return c
    }

    /// The shell and AppleScript steps of an engine "step" event, as feed lines.
    static func toolLines(_ actions: [String]) -> [String] {
        actions.compactMap { a in
            if a.hasPrefix("bash(") {
                let cmd = (a.range(of: "\"command\": \"").map { String(a[$0.upperBound...]) } ?? a)
                    .replacingOccurrences(of: "\\\"", with: "\"")
                let c = cmd.hasSuffix("\"})") ? String(cmd.dropLast(3)) : cmd
                return "Ran " + (c.count > 48 ? String(c.prefix(47)) + "…" : c)
            }
            if a.hasPrefix("applescript(") { return "Ran AppleScript" }
            if a.hasPrefix("quit_apps(") { return "Quit apps" }
            return nil
        }
    }

    /// One item of the run's requirements list, as the engine sends it.
    struct Requirement: Equatable, Identifiable {
        let id: String
        let text: String
        let status: String          // todo, doing, done, verified, cancelled
        let evidence: String

        var glyph: String {
            switch status {
            case "verified": return "checkmark.circle.fill"
            case "done": return "checkmark.circle"
            case "doing": return "circle.dotted"
            case "cancelled": return "xmark.circle"
            default: return "circle"
            }
        }

        /// The `items` of a "requirements" event (anything else in it is skipped).
        static func list(_ items: Any?) -> [Requirement] {
            (items as? [[String: Any]] ?? []).compactMap { d in
                guard let id = d["id"] as? String, !id.isEmpty else { return nil }
                return Requirement(id: id, text: d["text"] as? String ?? "", status: d["status"] as? String ?? "todo",
                                   evidence: d["evidence"] as? String ?? "")
            }
        }
    }

    var headline: String {
        switch status {
        case "done": return "Done"
        case "failed": return "The agent gave up"
        case "stopped": return "Stopped"
        case "max_steps": return "Out of turns"
        case "cost_cap": return "Reached the cost limit"
        case "error": return "Something went wrong"
        default: return status.capitalized
        }
    }
}

/// The result of "Test connection" in Settings.
final class TestState: ObservableObject {
    var requestID: String?
    func reset() {
        requestID = nil
        running = false
        result = nil
        ok = false
    }

    @Published var running = false
    @Published var result: String?
    @Published var ok = false
}

import AppKit
import SwiftUI

/// `Legato --snapshots DIR` renders the HUD, results, the command bar and the setup window to PNGs and exits, without
/// showing anything or touching the screen: for checking the design and for the docs.
enum Snapshots {
    @MainActor
    static func render(to dir: URL) {
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let noop = HUDActions(pause: {}, resume: {}, stop: {}, answer: { _ in }, history: {}, close: {}, settings: {})

        func hud(_ name: String, _ set: (RunModel) -> Void) {
            let m = RunModel()
            m.reset(task: "Find the cheapest flight to Lisbon on Friday and add it to my calendar", id: "x")
            m.started = Date().addingTimeInterval(-42)
            set(m)
            save(HUDView(model: m, actions: noop), name)
        }
        hud("hud-acting") { m in
            m.phase = .acting; m.turn = 6; m.line = "Click · Search flights"
            m.thought = "The results page has loaded. I'll sort by price before choosing."
        }
        hud("hud-thinking") { m in m.phase = .thinking; m.turn = 2; m.line = "Thinking…" }
        hud("hud-paused") { m in
            m.phase = .paused; m.pausedWhy = "You moved the mouse. Resume when you’re ready."
        }
        hud("hud-confirm") { m in
            m.phase = .confirming
            m.question = "Click “Send” in Mail. That sends something."
        }
        hud("hud-done") { m in
            m.phase = .finished; m.status = "done"; m.turn = 14; m.wall = 96; m.cost = 0.041
            m.message = "Added TAP 1123 (Fri 07:40, €84) to your calendar on Friday."
        }
        hud("hud-error") { m in
            m.phase = .finished; m.status = "error"; m.turn = 0
            m.message = "Add your OpenRouter API key in Settings."
        }

        let page = dir.appendingPathComponent("page.png")          // a page to have a picture of
        save(Text("A Light in the Attic\n£51.77 · In stock (22)").font(.system(size: 40)).foregroundColor(.black)
            .frame(width: 1280, height: 800).background(Color.white), "page", padding: 0)
        func result(_ name: String, done: Bool, _ statement: String, details: String = "", page link: String? = nil,
                    picture: Bool = true, more: Bool = false, doubt: String = "") {
            let h = Handoff(id: "x", task: "Open books.toscrape.com and tell me the prices of 'A Light in the Attic' and 'Brave New World'",
                            status: done ? "done" : "failed", title: done ? "Done" : "Not finished", statement: statement,
                            details: details, page: link.flatMap(URL.init), picture: picture ? page : nil,
                            caption: "The last screen", doubt: doubt, ended: Date())
            save(ResultView(result: h, close: {}, open: { _ in }, enlarge: { _ in }, resized: {}, more: more), name)
        }
        result("result-done", done: true, "'A Light in the Attic' costs £51.77 and 22 copies are in stock.",
               details: "'A Light in the Attic' costs £51.77 and 22 copies are in stock. I read both on the book's page.",
               page: "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html")
        result("result-doubt", done: true, "'A Light in the Attic' costs £15.40.", page: "https://books.toscrape.com/",
               doubt: "15.40 is not on any screen it saw. Check before you rely on it.")
        result("result-more", done: false, "Only one of the two prices found: 'A Light in the Attic' is £51.77.",
               details: "Only one of the two prices found: 'A Light in the Attic' is £51.77. 'Brave New World' is not in any category I checked (Science Fiction, Classics, Fiction), so I couldn't get its price.",
               page: "https://books.toscrape.com/catalogue/category/books/fiction_10/index.html", more: true)
        result("result-error", done: false, "HTTP 401: User not found.",
               details: "HTTP 401: User not found. The key saved by legato setup was refused by https://openrouter.ai/api/v1: run legato setup to save a working one, or export LEGATO_API_KEY.",
               picture: false, more: true)
        result("result-plain", done: false, "It ran out of steps: Open books.toscrape.com and tell me the prices of 'A Light in the Attic' and…", picture: false)

        let state = CommandBarState()
        state.context = AX.Context(app: "Safari", window: "Flights to Lisbon — Google Flights", selection: "Fri 21 Nov",
                                   appIcon: NSWorkspace.shared.icon(forFile: "/Applications/Safari.app"))
        state.text = ""
        let bar = CommandBarView(state: state, model: RunModel(), settings: AppSettings.shared, submit: { _ in },
                                 cancel: {}, stop: {}, openSettings: {})
        save(bar, "command-bar")

        let perms = PermissionState()
        perms.granted = [.accessibility: true, .screen: false, .input: false]
        save(OnboardingView(perms: perms, settings: AppSettings.shared, allow: {}, openSettings: {}, relaunch: {}, claude: { _ in }, done: {})
            .background(Color(nsColor: .windowBackgroundColor)), "onboarding")

        // the last step, where a model is connected: before one is, and at each point of the Claude sign-in
        let s = AppSettings.shared, was = (s.providerID, s.baseURL, s.model, s.onboarded, s.claude)
        perms.granted = Dictionary(uniqueKeysWithValues: Permission.allCases.map { ($0, true) })
        s.onboarded = true
        func model(_ name: String, _ provider: String, _ login: [String: Any]) {
            s.choose(ProviderPreset.find(provider))
            s.claude = ClaudeLogin(login)
            save(OnboardingView(perms: perms, settings: s, step: .done).background(Color(nsColor: .windowBackgroundColor)), name)
        }
        model("model-none", "openai", [:])
        model("model-claude-missing", "claude-code", ["state": "missing"])
        model("model-claude-signed-out", "claude-code", ["state": "signed_out"])
        model("model-claude-signing-in", "claude-code", ["state": "signing_in", "url": "https://claude.ai/oauth/authorize"])
        model("model-claude-signed-in", "claude-code", ["state": "signed_in", "plan": "max"])
        (s.providerID, s.baseURL, s.model, s.onboarded, s.claude) = was

        func card(_ name: String, _ permission: Permission, _ phase: PermissionCardState.Phase, _ side: PermissionCard.Side = .below) {
            let s = PermissionCardState()
            s.permission = permission; s.phase = phase; s.side = side
            s.granted = Set(Permission.allCases.prefix { $0 != permission })
            if phase == .on || phase == .reopen { s.granted.insert(permission) }
            save(PermissionCardView(state: s, later: {}, relaunch: {}), name)
        }
        card("permission-drag", .accessibility, .drag)
        card("permission-dropped", .accessibility, .dropped)
        card("permission-on", .accessibility, .on)
        card("permission-beside", .input, .drag, .right)
        card("permission-left", .screen, .drag, .left)
        card("permission-reopen", .screen, .reopen)
    }

    @MainActor
    private static func save<V: View>(_ view: V, _ name: String, padding: CGFloat = 24) {
        let r = ImageRenderer(content: view.padding(padding).background(Color(white: 0.55)))
        r.scale = 2
        guard let cg = r.cgImage else { print("could not render \(name)"); return }
        let rep = NSBitmapImageRep(cgImage: cg)
        let url = dirURL.appendingPathComponent(name + ".png")
        try? rep.representation(using: .png, properties: [:])?.write(to: url)
        print(url.path)
    }

    static var dirURL = URL(fileURLWithPath: ".")
}

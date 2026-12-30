import AppKit
import SwiftUI

/// `Legato --snapshots DIR` renders the HUD, the command bar and the setup window to PNGs and exits, without showing
/// anything or touching the screen: for checking the design and for the docs.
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
    private static func save<V: View>(_ view: V, _ name: String) {
        let r = ImageRenderer(content: view.padding(24).background(Color(white: 0.55)))
        r.scale = 2
        guard let cg = r.cgImage else { print("could not render \(name)"); return }
        let rep = NSBitmapImageRep(cgImage: cg)
        let url = dirURL.appendingPathComponent(name + ".png")
        try? rep.representation(using: .png, properties: [:])?.write(to: url)
        print(url.path)
    }

    static var dirURL = URL(fileURLWithPath: ".")
}

import AppKit
import SwiftUI

/// The Claude Code login on this Mac, as the engine last told it (legato.claude_code.login_status). Claude Code signs in
/// by itself, in the browser: Legato only starts it, and sees neither the password nor the token.
struct ClaudeLogin: Equatable {
    enum State: String { case unknown, checking, missing, signedOut = "signed_out", signingIn = "signing_in", signedIn = "signed_in", error }
    var state: State = .unknown
    var plan = ""
    var error = ""
    var url: URL?               // the sign-in page, for when no browser opened

    static let install = URL(string: "https://claude.com/claude-code")!

    init(_ state: State = .unknown) { self.state = state }

    /// From the engine's "claude" event.
    init(_ m: [String: Any]) {
        state = State(rawValue: m["state"] as? String ?? "") ?? .error
        plan = m["plan"] as? String ?? ""
        error = m["error"] as? String ?? ""
        url = (m["url"] as? String).flatMap { URL(string: $0) }.flatMap { $0.scheme == "https" ? $0 : nil }
    }

    /// What keeps a task from running, or nil. Not known yet is no problem: the run says so itself if it is one.
    var problem: String? {
        switch state {
        case .missing: return "Install Claude Code to use your Claude plan."
        case .signedOut: return "Sign in to Claude."
        case .signingIn: return "Finish signing in to Claude in your browser."
        case .unknown, .checking, .signedIn, .error: return nil
        }
    }

    var line: String {
        switch state {
        case .unknown, .checking: return "Checking your Claude login…"
        case .missing: return "Claude Code isn’t installed on this Mac."
        case .signedOut: return error.isEmpty ? "Not signed in." : error
        case .signingIn: return "Finish signing in in your browser…"
        case .signedIn: return plan.isEmpty ? "Signed in to Claude." : "Signed in to your Claude \(plan.capitalized) plan."
        case .error: return error.isEmpty ? "Couldn’t read your Claude login." : error
        }
    }
}

/// The login's state and what to do about it: in Settings, and at the end of the setup.
struct ClaudeLoginRow: View {
    @ObservedObject var settings: AppSettings
    let act: (AppController.ClaudeAction) -> Void

    var body: some View {
        let login = settings.claude
        HStack(spacing: 8) {
            switch login.state {
            case .signedIn: Image(systemName: "checkmark.circle.fill").foregroundColor(.green)
            case .checking, .unknown, .signingIn: ProgressView().controlSize(.small)
            default: Image(systemName: "person.crop.circle").foregroundColor(.secondary)
            }
            Text(login.line).font(.system(size: 12)).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            switch login.state {
            case .missing:
                Link("Get Claude Code", destination: ClaudeLogin.install)
                Button("Check again") { act(.status) }
            case .signedOut: Button("Sign in with Claude") { act(.signIn) }
            case .error: Button("Check again") { act(.status) }
            case .signingIn:
                if let url = login.url { Link("Open page", destination: url) }
                Button("Cancel") { act(.cancel) }
            case .unknown, .checking, .signedIn: EmptyView()
            }
        }
    }
}

extension AppController {
    enum ClaudeAction: String { case status, signIn = "sign_in", cancel }

    func claude(_ action: ClaudeAction) {
        if !engine.running { try? engine.start() }
        guard engine.running else {
            settings.claude = ClaudeLogin(["state": "error", "error": "The engine isn’t running: set Engine Python under Advanced."])
            return
        }
        if action == .status && [.unknown, .missing, .error].contains(settings.claude.state) { settings.claude = ClaudeLogin(.checking) }
        engine.send(["type": "claude", "do": action.rawValue])
    }

    func claudeChanged(_ m: [String: Any]) {
        let was = settings.claude.state
        settings.claude = ClaudeLogin(m)
        if was == .signingIn && settings.claude.state == .signedIn { NSApp.activate(ignoringOtherApps: true) }   // back from the browser
        refreshMenu()
    }
}

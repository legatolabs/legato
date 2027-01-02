import AppKit
import SwiftUI
import UserNotifications

struct SettingsView: View {
    @ObservedObject var settings: AppSettings
    @ObservedObject var test: TestState
    let runTest: () -> Void
    let claude: (AppController.ClaudeAction) -> Void
    @State private var key = ""
    @State private var keyShown = false
    @State private var listing = false
    @State private var listed: String?

    private func refreshModels() {
        listing = true
        listed = nil
        let id = settings.providerID
        ModelCatalog.refresh(id, settings) { err in
            listing = false
            let n = settings.catalog[id]?.count ?? 0
            listed = err.map { "Couldn’t list models: \($0)" } ?? "\(n) models from \(ProviderPreset.find(id).name). ⌘K in the command bar searches them."
        }
    }

    var body: some View {
        Form {
            Section("Model") {
                Picker("Provider", selection: Binding(get: { settings.providerID },
                                                      set: { id in
                                                          settings.choose(ProviderPreset.find(id))
                                                          key = settings.apiKey
                                                          if settings.preset.usesLogin { claude(.status); return }
                                                          // no model to offer yet: list the provider's models if a key is there
                                                          if settings.model.isEmpty && settings.usable(id) { refreshModels() }
                                                      })) {
                    ForEach(ProviderPreset.all) { Text($0.name).tag($0.id) }
                }
                if settings.preset.usesLogin {
                    ClaudeLoginRow(settings: settings, act: claude)
                } else {
                    TextField("Base URL", text: $settings.baseURL, prompt: Text("https://…/v1"))
                }
                HStack {
                    TextField("Model", text: $settings.model, prompt: Text("model id"))
                    let known = settings.preset.models + (settings.catalog[settings.providerID] ?? []).filter { !settings.preset.models.contains($0) }
                    if !known.isEmpty {
                        Menu("") {
                            ForEach(known.prefix(200), id: \.self) { m in Button(m) { settings.model = m; settings.noteUsed() } }
                        }
                        .menuStyle(.borderlessButton)
                        .frame(width: 24)
                    }
                    if !settings.preset.usesLogin {
                        Button(action: refreshModels) {
                            Image(systemName: listing ? "hourglass" : "arrow.clockwise")
                        }
                        .buttonStyle(.borderless)
                        .help("Read this provider's models with your key")
                        .disabled(listing)
                    }
                }
                if let listed {
                    Text(listed).font(.system(size: 11)).foregroundColor(.secondary)
                }
                if !settings.preset.usesLogin {
                    HStack {
                        Group {
                            if keyShown {
                                TextField("API key", text: $key, prompt: Text(settings.preset.keyHint))
                            } else {
                                SecureField("API key", text: $key, prompt: Text(settings.preset.keyHint))
                            }
                        }
                        .onSubmit { settings.apiKey = key; refreshModels() }
                        .onChange(of: key) { _, v in settings.apiKey = v.trimmingCharacters(in: .whitespacesAndNewlines) }
                        Button(action: { keyShown.toggle() }) { Image(systemName: keyShown ? "eye.slash" : "eye") }
                            .buttonStyle(.borderless)
                    }
                }
                HStack {
                    Button(test.running ? "Testing…" : "Test connection", action: runTest)
                        .disabled(test.running)
                    if let r = test.result {
                        Image(systemName: test.ok ? "checkmark.circle.fill" : "xmark.octagon.fill")
                            .foregroundColor(test.ok ? .green : .red)
                        Text(r).font(.system(size: 11)).foregroundColor(.secondary).lineLimit(2)
                    }
                }
                Text(settings.preset.usesLogin
                     ? "Legato asks Claude through Claude Code, with the login Claude Code has on this Mac: for your own use, within your plan’s limits. Screenshots of your screen go to Anthropic. Legato stops if a call is billed as extra usage."
                     : "Each provider keeps its own key in your Keychain, sent only to its base URL. Screenshots of your screen go to the same place. Switch between models of any provider with a key from the command bar (⌘1-⌘4, ⌘K).")
                    .font(.system(size: 11)).foregroundColor(.secondary)
            }
            Section("Behaviour") {
                Stepper("At most \(settings.maxSteps) turns a task", value: $settings.maxSteps, in: 5...200, step: 5)
                Picker("At most a task may cost", selection: $settings.maxCost) {
                    Text("No limit").tag(0.0)
                    ForEach([0.25, 0.5, 1.0, 2.0, 5.0], id: \.self) { Text(String(format: "$%.2f", $0)).tag($0) }
                }
                Text("Counts the cost your provider reports for each model call (OpenRouter does; others may not, and a Claude plan has none).")
                    .font(.system(size: 11)).foregroundColor(.secondary)
                Picker("Screenshots the model keeps", selection: $settings.imageMax) {
                    Text("4: faster").tag(4)
                    Text("8: more accurate").tag(8)
                }
                Text("Measured on Mac tasks: 4 is about a third faster and a quarter cheaper than 8, and passes about 5% fewer tasks.")
                    .font(.system(size: 11)).foregroundColor(.secondary)
                Toggle("Ask before clicking Send, Delete, Pay and the like", isOn: $settings.guardClicks)
                Toggle("Let the agent run commands and AppleScript (asks before anything it can’t undo)", isOn: $settings.allowShell)
                Toggle("Show the agent’s cursor", isOn: $settings.ghostCursor)
                Toggle("Open with a tap on Fn (you can also use New Task in the menu)", isOn: $settings.fnKey)
                Toggle("Hold Fn to say the task, let go to run it", isOn: $settings.holdToTalk)
                Text("Speech recognition uses this Mac when available. Otherwise Apple processes the audio.")
                    .font(.caption)
                Toggle("Start a task done before with the steps that finished it then", isOn: $settings.repeats)
                NotificationRow()
            }
            Section("Advanced") {
                TextField("Engine Python", text: $settings.enginePython,
                          prompt: Text(EngineClient.pythonPath() ?? "path to a python with legato installed"))
                HStack {
                    Button("Show engine log") { NSWorkspace.shared.activateFileViewerSelecting([EngineClient.logURL]) }
                    Button("Show runs folder") {
                        try? FileManager.default.createDirectory(at: settings.runsDir, withIntermediateDirectories: true)
                        NSWorkspace.shared.open(settings.runsDir)
                    }
                }
            }
        }
        .formStyle(.grouped)
        .frame(width: 520)
        .fixedSize(horizontal: false, vertical: true)
        .onAppear { key = settings.apiKey }
        .onChange(of: settings.providerID) { _, _ in test.reset() }
        .onChange(of: settings.model) { _, _ in test.reset() }
        .onChange(of: settings.baseURL) { _, _ in test.reset() }
        .onChange(of: key) { _, _ in test.reset() }
    }
}

/// Whether Legato may notify when a handed-off task ends. Only macOS can change it once it has asked.
struct NotificationRow: View {
    @State private var status: UNAuthorizationStatus?

    var body: some View {
        LabeledContent("Tell me when a task my coding agent handed to the cloud ends") {
            HStack {
                if let status { Text(status == .authorized ? "On" : "Off").foregroundColor(.secondary) }
                Button(status == .notDetermined ? "Turn on" : "Change…") {
                    if status == .notDetermined {
                        UNUserNotificationCenter.current().requestAuthorization(options: [.alert]) { _, _ in read() }
                    } else if let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=\(Bundle.main.bundleIdentifier ?? "")") {
                        NSWorkspace.shared.open(url)
                    }
                }
            }
        }
        .onAppear(perform: read)
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in read() }
    }

    private func read() {
        UNUserNotificationCenter.current().getNotificationSettings { s in DispatchQueue.main.async { status = s.authorizationStatus } }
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

import AppKit

@main
final class Fixture: NSObject, NSApplicationDelegate {
    let window = NSWindow(contentRect: NSRect(x: 90, y: 90, width: 320, height: 180),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    let folder = URL(fileURLWithPath: CommandLine.arguments[1])
    let mode = CommandLine.arguments[2]
    var alert: NSAlert?

    static func main() {
        let app = NSApplication.shared
        let delegate = Fixture()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { app.run() }
    }

    func mark(_ event: String) { FileManager.default.createFile(atPath: folder.appendingPathComponent(event).path, contents: nil) }

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.title = "Disposable quit test"
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        if mode == "existing" { show(save: true) }
        if mode == "replaced" {
            Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { timer in
                guard FileManager.default.fileExists(atPath: self.folder.appendingPathComponent("replace").path),
                      let old = self.alert else { return }
                timer.invalidate()
                self.window.endSheet(old.window, returnCode: .abort)
                DispatchQueue.main.async {
                    self.show(save: false)
                    self.mark("replaced")
                }
            }
        }
        mark("ready")
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        mark("requested")
        if mode == "clean" { return .terminateNow }
        if mode == "slow" { return .terminateCancel }
        if alert == nil { show(save: mode != "unrelated") }
        return .terminateCancel
    }

    func show(save: Bool) {
        let prompt = NSAlert()
        prompt.messageText = save ? "Save changes?" : "Delete this object?"
        let titles = save ? ["Save", "Cancel", "Don't Save"] : ["Delete", "Cancel"]
        for title in titles { prompt.addButton(withTitle: title) }
        alert = prompt
        prompt.beginSheetModal(for: window) { result in
            let index = result.rawValue - NSApplication.ModalResponse.alertFirstButtonReturn.rawValue
            if titles.indices.contains(index) {
                self.mark("pressed-" + titles[index])
                if titles[index] == "Don't Save" { exit(0) }
            }
            self.alert = nil
        }
    }
}

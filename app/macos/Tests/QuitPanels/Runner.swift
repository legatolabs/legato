import AppKit

@main
struct Runner {
    static func check(_ ok: Bool, _ message: String) throws {
        if !ok { throw NSError(domain: "QuitPanelTest", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
    }
    @MainActor static func main() async throws {
        let exe = URL(fileURLWithPath: CommandLine.arguments[1])
        let name = "LegatoQuitFixture"
        try check(AXIsProcessTrusted(), "The test process needs Accessibility to inspect native panels")
        for mode in ["clean", "slow", "existing", "unrelated", "keep", "discard"] {
            let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            let process = Process()
            process.executableURL = exe
            process.arguments = [folder.path, mode]
            try process.run()
            defer {
                if process.isRunning { kill(process.processIdentifier, SIGKILL); process.waitUntilExit() }
                try? FileManager.default.removeItem(at: folder)
            }
            let ready = folder.appendingPathComponent("ready").path
            for _ in 0..<50 where !FileManager.default.fileExists(atPath: ready) {
                try await Task.sleep(nanoseconds: 100_000_000)
            }
            try check(FileManager.default.fileExists(atPath: ready), "fixture startup: " + mode)
            let result = await AppQuit.quit([name], timeout: 2)
            print(mode, result)
            if mode == "clean" { try check(result.quit == [name], "clean quit"); continue }
            if ["slow", "existing", "unrelated"].contains(mode) {
                try check(result.stillOpen == [name] && result.unsaved.isEmpty, mode)
                if mode == "existing" {
                    try check(!FileManager.default.fileExists(atPath: folder.appendingPathComponent("requested").path), "quit sent to pre-existing sheet")
                }
                let resolution = await AppQuit.resolve(name, discard: true)
                try check(resolution.pressed.isEmpty, "unrelated button pressed")
            } else {
                try check(result.unsaved == [name], "missing save panel: " + mode)
                let resolution = await AppQuit.resolve(name, discard: mode == "discard")
                let title = mode == "discard" ? "Don't Save" : "Cancel"
                try check(resolution.pressed == [title], "wrong button: " + mode)
                let marker = folder.appendingPathComponent("pressed-" + title).path
                for _ in 0..<20 where !FileManager.default.fileExists(atPath: marker) {
                    try await Task.sleep(nanoseconds: 50_000_000)
                }
                try check(FileManager.default.fileExists(atPath: marker), "native app did not receive decision")
                let again = await AppQuit.resolve(name, discard: true)
                try check(again.pressed.isEmpty, "decision applied twice")
            }
        }
    }
}

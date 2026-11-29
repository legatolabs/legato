import AppKit
import XCTest
@testable import Legato

final class OnboardingTests: XCTestCase {
    func testSavedCustomModelAndMissingSettings() throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        XCTAssertNil(SharedSetup.load(from: url))
        let settings = ["provider": "local-inference", "model": "vision", "base_url": "http://localhost:9000/v1"]
        try JSONSerialization.data(withJSONObject: settings).write(to: url)
        let saved = try XCTUnwrap(SharedSetup.load(from: url))
        XCTAssertEqual(saved.model, "vision")
        XCTAssertEqual(saved.provider, "custom")
        XCTAssertEqual(saved.baseURL, settings["base_url"])
    }

    func testModelCatalogFiltersTextOnlyModels() throws {
        let body = #"{"data":[{"id":"vision","architecture":{"input_modalities":["image"]}},{"id":"text","architecture":{"input_modalities":["text"]}}]}"#
        XCTAssertEqual(ModelCatalog.parse(Data(body.utf8), provider: "openrouter"), ["vision"])
    }

    func testChangingConnectionInvalidatesPendingReply() {
        let state = TestState()
        state.requestID = "previous"
        state.result = "previous result"
        state.running = true
        state.ok = true
        state.reset()
        XCTAssertNil(state.requestID)
        XCTAssertNil(state.result)
        XCTAssertFalse(state.running)
        XCTAssertFalse(state.ok)
    }
}

extension OnboardingTests {
    @MainActor func testTaskControlsThroughMacAccessibility() async throws {
        guard let probe = ProcessInfo.processInfo.environment["LEGATO_TEST_AX_PROBE"] else {
            throw XCTSkip("This live test needs the accessibility probe from the Mac source workflow.")
        }
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.activate(ignoringOtherApps: true)
        let model = RunModel()
        var allowed: Bool?
        let hud = HUDController(model: model, actions: HUDActions(pause: {}, resume: {}, stop: {},
            answer: { allowed = $0 }, history: {}, close: {}, settings: {}))
        model.question = "Allow this synthetic test action?"
        model.phase = .confirming
        hud.show()
        defer { hud.panel.orderOut(nil) }
        let pid = String(ProcessInfo.processInfo.processIdentifier)
        func read(_ mode: String) async throws -> Int32 {
            try await Task.detached {
                let client = Process()
                client.executableURL = URL(fileURLWithPath: probe)
                client.arguments = [pid, mode]
                try client.run()
                client.waitUntilExit()
                return client.terminationStatus
            }.value
        }
        let hudStatus = try await read("hud")
        XCTAssertEqual(hudStatus, 0)
        XCTAssertEqual(allowed, false)
        hud.panel.orderOut(nil)
        let command = CommandBarController(model: model, settings: AppSettings(), prior: { nil },
                                           submit: { _, _, _ in }, stop: {}, openSettings: {})
        command.panel.makeKeyAndOrderFront(nil)
        defer { command.panel.orderOut(nil) }
        let commandStatus = try await read("command")
        XCTAssertEqual(commandStatus, 0)
    }
}

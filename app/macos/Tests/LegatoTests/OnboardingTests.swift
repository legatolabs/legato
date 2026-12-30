import AppKit
import ApplicationServices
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

    func testRequirementsEventDecodes() throws {
        let line = #"{"type":"event","event":"requirements","id":"r1","items":[{"id":"R1","text":"Type the ticker","values":{"ticker":"KSTL"},"status":"verified","evidence":"check: KSTL","cancelled_by":""},{"id":"R2","text":"Send it","values":{},"status":"todo"},{"text":"no id"}]}"#
        let msg = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any])
        let items = RunModel.Requirement.list(msg["items"])
        XCTAssertEqual(items.map(\.id), ["R1", "R2"])
        XCTAssertEqual(items[0].status, "verified")
        XCTAssertEqual(items[0].evidence, "check: KSTL")
        XCTAssertEqual(items[0].glyph, "checkmark.circle.fill")
        XCTAssertEqual(items[1].glyph, "circle")
        XCTAssertEqual(RunModel.Requirement.list(nil), [])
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
        app.finishLaunching()
        app.activate(ignoringOtherApps: true)
        let control = NSWindow(contentRect: NSRect(x: 20, y: 40, width: 200, height: 100),
                               styleMask: [.titled], backing: .buffered, defer: false)
        control.title = "Ordinary control window"
        control.contentView = NSButton(title: "Native control", target: nil, action: nil)
        control.makeKeyAndOrderFront(nil)
        defer { control.orderOut(nil) }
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
        let baseline = try await read("control")
        XCTAssertEqual(baseline, 0, "Native control window must be visible to Accessibility")
        let hudStatus = try await read("hud")
        XCTAssertEqual(hudStatus, 0)
        XCTAssertEqual(allowed, false)
        hud.panel.orderOut(nil)
        model.phase = .idle
        let command = CommandBarController(model: model, settings: AppSettings(), prior: { nil },
                                           submit: { _, _, _ in }, stop: {}, openSettings: {})
        command.load()
        command.panel.makeKeyAndOrderFront(nil)
        defer { command.panel.orderOut(nil) }
        let commandStatus = try await read("command")
        XCTAssertEqual(commandStatus, 0)
    }
}

extension OnboardingTests {
    func testEngineLogRetainsRecentDiagnosticsAcrossRestartsAndLargeWrites() throws {
        let log = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: log) }
        try Data("old session".utf8).write(to: log)
        EngineClient.appendLog(Data(": error".utf8), to: log, limit: 24)
        XCTAssertEqual(try String(contentsOf: log, encoding: .utf8), "old session: error")
        EngineClient.appendLog(Data("new session".utf8), to: log, limit: 24)
        XCTAssertTrue(try String(contentsOf: log, encoding: .utf8).hasSuffix("errornew session"))
        XCTAssertLessThanOrEqual(try Data(contentsOf: log).count, 24)
        EngineClient.appendLog(Data(repeating: 65, count: 100), to: log, limit: 24)
        XCTAssertEqual(try Data(contentsOf: log), Data(repeating: 65, count: 24))
    }
}

extension OnboardingTests {
    @MainActor func testRetiringEngineCannotFinishOrDeliverMessagesForItsReplacement() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let stub = dir.appendingPathComponent("engine")
        let log = dir.appendingPathComponent("engine.log")
        let script = #"""
        #!/bin/sh
        if [ ! -f "$0.started" ]; then
          touch "$0.started"
          echo '{"phase":"first"}'
          cat >/dev/null
          sleep 0.3
          echo '{"phase":"old-late"}'
          exit 2
        fi
        echo '{"phase":"second"}'
        sleep 0.8
        echo '{"phase":"alive"}'
        cat >/dev/null
        """#
        try script.write(to: stub, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: stub.path)
        let engine = EngineClient()
        var events: [String] = [], exits = 0
        let first = expectation(description: "first engine ready")
        let alive = expectation(description: "replacement engine still running")
        engine.onMessage = { message in
            guard let phase = message["phase"] as? String else { return }
            events.append(phase)
            if phase == "first" { first.fulfill() }
            if phase == "alive" { alive.fulfill() }
        }
        engine.onExit = { _ in exits += 1 }
        try engine.start(python: stub.path, logURL: log)
        defer { engine.stop() }
        await fulfillment(of: [first], timeout: 5)
        engine.stop()
        try engine.start(python: stub.path, logURL: log)
        await fulfillment(of: [alive], timeout: 5)
        XCTAssertEqual(events, ["first", "second", "alive"])
        XCTAssertEqual(exits, 0)
        XCTAssertTrue(engine.running)
    }
}

extension OnboardingTests {
    @MainActor func testTaskContextOmitsSelectedPasswordText() async throws {
        guard AXIsProcessTrusted(), ProcessInfo.processInfo.environment["LEGATO_TEST_AX_PROBE"] != nil else {
            throw XCTSkip("This test needs an interactive Mac with Accessibility access for the test process.")
        }
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.finishLaunching()
        app.activate(ignoringOtherApps: true)
        let frame = NSRect(x: 0, y: 0, width: 240, height: 30)
        let window = NSWindow(contentRect: NSRect(x: 100, y: 200, width: 240, height: 30),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.title = "Task context test"
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }

        func context(_ field: NSTextField, expecting selection: String) async -> Bool {
            window.contentView = field
            guard window.makeFirstResponder(field) else { return false }
            field.selectText(nil)
            for _ in 0..<20 {
                let matches = await Task.detached {
                    let observed = AX.frontContext()
                    return observed.window == "Task context test" && observed.selection == selection
                }.value
                if matches { return true }
                try? await Task.sleep(nanoseconds: 100_000_000)
            }
            return false
        }

        let normal = NSTextField(frame: frame)
        normal.stringValue = "ordinary selection"
        let included = await context(normal, expecting: normal.stringValue)
        XCTAssertTrue(included)

        let password = NSSecureTextField(frame: frame)
        password.stringValue = "synthetic password"
        let omitted = await context(password, expecting: "")
        XCTAssertTrue(omitted)
    }
}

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

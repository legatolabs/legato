import XCTest
@testable import Legato

final class ClaudeLoginTests: XCTestCase {
    private let kept = ["providerID", "baseURL", "model", "recents"]
    private var before: [String: Any] = [:]

    override func setUp() { for k in kept { before[k] = UserDefaults.standard.object(forKey: k) } }
    override func tearDown() { for k in kept { UserDefaults.standard.set(before[k], forKey: k) } }

    private func settings(_ login: [String: Any]) -> AppSettings {
        let s = AppSettings()
        s.choose(ProviderPreset.find("claude-code"))
        s.claude = ClaudeLogin(login)
        return s
    }

    func testTheEnginesEventDecodes() {
        let login = ClaudeLogin(["state": "signed_in", "plan": "max", "error": ""])
        XCTAssertEqual(login.state, .signedIn)
        XCTAssertEqual(login.line, "Signed in to your Claude Max plan.")
        XCTAssertEqual(ClaudeLogin(["state": "signing_in", "url": "https://claude.ai/x"]).url?.host, "claude.ai")
        XCTAssertNil(ClaudeLogin(["state": "signing_in", "url": "file:///etc/hosts"]).url)
        XCTAssertEqual(ClaudeLogin(["state": "something new"]).state, .error)
    }

    func testATaskWaitsForTheLoginAndNotForAKey() {
        XCTAssertNotNil(settings(["state": "signed_out"]).problem)
        XCTAssertNotNil(settings(["state": "missing"]).problem)
        XCTAssertNotNil(settings(["state": "signing_in"]).problem)
        XCTAssertNil(settings(["state": "signed_in", "plan": "pro"]).problem)
    }

    func testItsModelsAreOfferedOnlyWhenSignedIn() {
        func offered(_ s: AppSettings) -> Bool { s.usable("claude-code") }
        XCTAssertFalse(offered(settings(["state": "signed_out"])))
        let on = settings(["state": "signed_in"])
        XCTAssertTrue(offered(on))
        XCTAssertTrue(on.choices.contains(ModelChoice(provider: "claude-code", model: "claude-opus-5-5")))
    }

    /// macOS may ask for a password at a Keychain read, and this provider has no key there.
    func testItNeverTouchesTheKeychain() {
        let s = settings(["state": "signed_in"])
        let reads = Keychain.reads
        s.apiKey = "sk-pasted-by-mistake"
        XCTAssertEqual(s.apiKey, "")
        XCTAssertNil(s.problem)
        XCTAssertEqual(Keychain.reads, reads)
    }

    func testLegatoSetupsChoiceIsKept() throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        try Data(#"{"provider":"claude-code","model":"claude-opus-5-5","base_url":"claude-code://local"}"#.utf8).write(to: url)
        XCTAssertEqual(try XCTUnwrap(SharedSetup.load(from: url)).provider, "claude-code")
    }
}

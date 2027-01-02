import XCTest
@testable import Legato

final class HandoffTests: XCTestCase {
    private var dir: URL!

    override func setUpWithError() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    override func tearDown() { try? FileManager.default.removeItem(at: dir) }

    /// A record as legato/mcp_server/tasks.py writes it, with `changes`.
    private func load(_ changes: [String: Any] = [:]) throws -> Handoff? {
        let record: [String: Any] = [
            "v": 1, "id": "91a4e9386de8", "task": "Find the price of the book", "status": "done", "title": "Done",
            "statement": "It costs £51.77 and 22 are in stock.", "answer": "It costs £51.77 and 22 are in stock. I read it on its page.",
            "error": "", "page": "https://books.toscrape.com/a", "caption": "The last screen", "ended": 1798880397.3]
        try JSONSerialization.data(withJSONObject: record.merging(changes) { $1 }).write(to: dir.appendingPathComponent("result.json"))
        return Handoff.load(dir)
    }

    func testARecordIsRead() throws {
        try Data("a picture".utf8).write(to: dir.appendingPathComponent("proof.jpg"))
        let h = try XCTUnwrap(load())
        XCTAssertEqual(h.title, "Done")
        XCTAssertEqual(h.statement, "It costs £51.77 and 22 are in stock.")
        XCTAssertEqual(h.details, "It costs £51.77 and 22 are in stock. I read it on its page.")
        XCTAssertEqual(h.page?.host, "books.toscrape.com")
        XCTAssertEqual(h.picture?.lastPathComponent, "proof.jpg")
        XCTAssertEqual(h.ended.timeIntervalSince1970, 1798880397.3, accuracy: 0.01)
    }

    func testADoubtIsReadAndAnOlderRecordHasNone() throws {
        XCTAssertEqual(try load(["doubt": "15.40 is not on any screen it saw."])?.doubt, "15.40 is not on any screen it saw.")
        XCTAssertEqual(try load()?.doubt, "")
    }

    func testThereIsNothingMoreWhenTheStatementSaysItAll() throws {
        XCTAssertEqual(try load(["answer": "It costs £51.77 and 22 are in stock."])?.details, "")
    }

    func testAnErrorKeepsItsCauseAndFixForMore() throws {
        let error = "HTTP 402: Insufficient credits. Add more at https://example.com/credits"
        let h = try load(["status": "error", "title": "Not finished", "statement": "HTTP 402: Insufficient credits.", "answer": "", "error": error])
        XCTAssertEqual(h?.details, error)
    }

    func testARunThatHitALimitDoesNotShowItsRawError() throws {
        let h = try load(["status": "max_steps", "statement": "It ran out of steps: Find the price", "answer": "",
                          "error": "max_steps (40) ran out before the model called done"])
        XCTAssertEqual(h?.details, "")
    }

    func testOnlyAWebPageIsALink() throws {
        for page in ["", "file:///etc/passwd", "javascript:alert(1)", "legato://run", "https:", "not a page"] {
            XCTAssertNil(try XCTUnwrap(load(["page": page])).page, page)
        }
    }

    func testAnUnknownVersionOrNoRecordIsNotRead() throws {
        XCTAssertNil(Handoff.load(dir))
        XCTAssertNil(try load(["v": 2]))
        XCTAssertNil(try XCTUnwrap(load()).picture)          // and a record can be without a picture
    }
}

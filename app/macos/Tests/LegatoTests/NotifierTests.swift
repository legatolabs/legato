import XCTest
@testable import Legato

final class NotifierTests: XCTestCase {
    private var folder: URL!
    private let now = Date()

    override func setUpWithError() throws {
        folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    }

    override func tearDown() { try? FileManager.default.removeItem(at: folder) }

    private func record(_ name: String, secondsAgo: Double = 1) throws {
        let dir = folder.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let j: [String: Any] = ["v": 1, "status": "done", "title": "Done", "statement": name, "ended": now.timeIntervalSince1970 - secondsAgo]
        try JSONSerialization.data(withJSONObject: j).write(to: dir.appendingPathComponent("result.json"))
    }

    func testEachNewRecordIsTakenOnceOldestFirst() throws {
        try record("second", secondsAgo: 1)
        try record("first", secondsAgo: 2)
        XCTAssertEqual(Notifier.take(from: folder, now: now).map(\.id), ["first", "second"])
        XCTAssertTrue(FileManager.default.fileExists(atPath: folder.appendingPathComponent("first/claimed").path))
        XCTAssertEqual(Notifier.take(from: folder, now: now), [])
    }

    func testARecordTheServerClaimedAnOldOneAndOneBeingWrittenAreLeftAlone() throws {
        try record("theirs")
        try Data().write(to: folder.appendingPathComponent("theirs/claimed"))
        try record("old", secondsAgo: 61)
        try record(".new-abc")
        try FileManager.default.createDirectory(at: folder.appendingPathComponent("empty"), withIntermediateDirectories: true)
        XCTAssertEqual(Notifier.take(from: folder, now: now), [])
        for name in ["old", ".new-abc", "empty"] {
            XCTAssertFalse(FileManager.default.fileExists(atPath: folder.appendingPathComponent("\(name)/claimed").path), name)
        }
    }

    func testNoFolderIsNothingToTell() {
        XCTAssertEqual(Notifier.take(from: folder.appendingPathComponent("gone")), [])
    }

    func testANotificationWhoseRecordIsGoneStillOpensWhatItSaid() {
        let h = Handoff(id: "x", title: "Not finished", statement: "It ran out of steps.")
        XCTAssertEqual([h.title, h.statement, h.status], ["Not finished", "It ran out of steps.", "failed"])
        XCTAssertNil(h.picture)
    }
}

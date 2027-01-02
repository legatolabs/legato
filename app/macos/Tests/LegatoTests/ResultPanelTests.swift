import XCTest
@testable import Legato

final class ResultPanelTests: XCTestCase {
    func testThePageOpensBeforeThePanelCloses() {          // closing can end the app (`Legato --result`)
        let panel = ResultPanelController()
        var done: [String] = []
        panel.openURL = { done.append($0.absoluteString) }
        panel.onClose = { done.append("closed") }
        panel.open(URL(string: "https://example.com/a")!)
        XCTAssertEqual(done, ["https://example.com/a", "closed"])
    }

    func testThePanelOpensTopRightAndGrowsDown() {
        let screen = NSRect(x: 1512, y: 0, width: 1440, height: 900)
        let first = ResultPanelController.frame(size: NSSize(width: 640, height: 560), visible: screen, now: nil)
        XCTAssertEqual(first, NSRect(x: 2300, y: 328, width: 640, height: 560))
        let moved = first.offsetBy(dx: -200, dy: -20)
        let grown = ResultPanelController.frame(size: NSSize(width: 640, height: 700), visible: screen, now: moved)
        XCTAssertEqual(grown.maxY, moved.maxY)
        XCTAssertEqual(grown.minX, moved.minX)
        XCTAssertEqual(ResultPanelController.frame(size: NSSize(width: 640, height: 2000), visible: screen, now: first).minY, 0)
    }
}

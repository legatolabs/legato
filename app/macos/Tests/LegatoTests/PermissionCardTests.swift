import AppKit
import XCTest
@testable import Legato

final class PermissionCardTests: XCTestCase {
    private let screen = NSRect(x: 0, y: 80, width: 1512, height: 860)

    func testCardGoesUnderSystemSettingsWhenThereIsRoom() {
        let settings = NSRect(x: 400, y: 300, width: 720, height: 600)
        let (frame, side) = PermissionCard.place(settings: settings, visible: screen)
        XCTAssertEqual(side, .below)
        XCTAssertEqual(frame, NSRect(x: 490, y: 156, width: 540, height: 132))
    }

    func testCardGoesBesideATallWindowAndNeverOffTheScreen() {
        let tall = NSRect(x: 100, y: 90, width: 720, height: 840)
        XCTAssertEqual(PermissionCard.place(settings: tall, visible: screen).side, .right)
        let atRightEdge = NSRect(x: 780, y: 90, width: 720, height: 840)
        XCTAssertEqual(PermissionCard.place(settings: atRightEdge, visible: screen).side, .left)
        let small = NSRect(x: 0, y: 80, width: 1000, height: 600)
        for s in [tall, atRightEdge, NSRect(x: -300, y: 400, width: 720, height: 500), NSRect(x: 1300, y: 400, width: 720, height: 500)] {
            XCTAssertTrue(screen.contains(PermissionCard.place(settings: s, visible: screen).frame), "\(s)")
        }
        let full = PermissionCard.place(settings: small, visible: small)
        XCTAssertEqual(full.side, .below)
        XCTAssertTrue(small.contains(full.frame))
    }

    func testIconSquareIsInsideTheCard() {
        for side in [PermissionCard.Side.below, .left, .right] {
            XCTAssertTrue(NSRect(origin: .zero, size: PermissionCard.size(side)).contains(PermissionCard.tileRect(side)))
        }
    }

    func testADropCountsOnTheListAndNotOnTheSidebar() {
        let settings = NSRect(x: 400, y: 300, width: 720, height: 600)
        let pane = PermissionCard.pane(settings: settings)
        XCTAssertTrue(pane.contains(PermissionCard.listPoint(settings: settings)))
        XCTAssertFalse(pane.contains(NSPoint(x: 500, y: 600)))
    }

    func testNextPermissionFollowsTheOrderAndSkipsWhatIsOn() {
        let perms = PermissionState()
        perms.granted = [:]
        XCTAssertEqual(perms.next, .accessibility)
        perms.granted = [.accessibility: true, .input: false, .screen: true]
        XCTAssertEqual(perms.next, .input)
        perms.granted = [.accessibility: true, .input: true, .screen: true]
        XCTAssertNil(perms.next)
    }

    /// macOS may ask for the login password when Legato reads its key: not at launch, over the permission steps.
    @MainActor func testTheCommandBarReadsNoKeyUntilItOpens() {
        let before = Keychain.reads
        let bar = CommandBarController(model: RunModel(), settings: AppSettings(), prior: { nil },
                                       submit: { _, _, _ in }, stop: {}, openSettings: {})
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        XCTAssertFalse(bar.isVisible)
        XCTAssertEqual(Keychain.reads, before)
        bar.load()
        XCTAssertGreaterThan(bar.panel.contentView?.fittingSize.height ?? 0, 40)
    }

    func testAnInterruptedSetupIsResumedOnce() {
        UserDefaults.standard.set(true, forKey: "guidingPermissions")
        XCTAssertTrue(PermissionCardController.wasInterrupted())
        XCTAssertFalse(PermissionCardController.wasInterrupted())
    }
}

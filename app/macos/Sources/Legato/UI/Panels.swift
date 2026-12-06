import AppKit
import SwiftUI

/// A hosting view that takes the first click even when its panel is not key (buttons in the HUD).
final class FirstMouseHostingView<Content: View>: NSHostingView<Content> {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

/// A borderless panel that can still take keyboard focus without activating Legato (the command bar).
final class KeyablePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

/// The main display: the one with the menu bar, where screen points start at the top left (the engine's coordinates).
enum MainDisplay {
    static var screen: NSScreen? { NSScreen.screens.first ?? NSScreen.main }
    static var frame: NSRect { screen?.frame ?? .zero }

    /// Engine coordinates (origin top left, y down) to AppKit coordinates (origin bottom left, y up).
    static func toAppKit(_ p: CGPoint) -> NSPoint {
        NSPoint(x: p.x, y: frame.maxY - p.y)
    }

    static func fromAppKit(_ p: NSPoint) -> CGPoint {
        CGPoint(x: p.x, y: frame.maxY - p.y)
    }

    /// An AppKit rect to engine (top-left) coordinates.
    static func rectFromAppKit(_ r: NSRect) -> CGRect {
        CGRect(x: r.minX, y: frame.maxY - r.maxY, width: r.width, height: r.height)
    }
}

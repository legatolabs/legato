import AppKit
import SwiftUI

/// The brand: ink and white, with neon only on ink (never neon on white).
enum Theme {
    static let ink = Color(red: 0x0A / 255, green: 0x0A / 255, blue: 0x0A / 255)
    static let neon = Color(red: 0xD7 / 255, green: 0xFF / 255, blue: 0x3A / 255)
    static let inkNS = NSColor(srgbRed: 0x0A / 255, green: 0x0A / 255, blue: 0x0A / 255, alpha: 1)
    static let neonNS = NSColor(srgbRed: 0xD7 / 255, green: 0xFF / 255, blue: 0x3A / 255, alpha: 1)
    static let panelFill = Color(red: 0x14 / 255, green: 0x14 / 255, blue: 0x14 / 255).opacity(0.96)
    static let line = Color.white.opacity(0.10)
    static let dim = Color.white.opacity(0.55)
}

func formatDuration(_ s: Double) -> String {
    let t = Int(s.rounded())
    return t >= 60 ? String(format: "%d:%02d", t / 60, t % 60) : "\(t) s"
}

/// A task's time to the tenth under a minute ("8.2 s"), else minutes and seconds.
func formatSpeed(_ s: Double) -> String {
    s < 60 ? String(format: "%.1f s", s) : formatDuration(s)
}

func formatCost(_ usd: Double) -> String {
    usd <= 0 ? "" : usd < 0.01 ? String(format: "$%.3f", usd) : String(format: "$%.2f", usd)
}

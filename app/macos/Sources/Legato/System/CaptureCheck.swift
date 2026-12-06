import AppKit

/// `open -n -g Legato.app --args --capture-check OUT.json` watches the screen for 2 s without touching anything, and
/// writes how often it changes (exact digests, as the engine's wait sees it), how big the changes are, and how long
/// captures take.
/// It runs as Legato.app, so it has Legato's Screen Recording permission.
enum CaptureCheck {
    static func run(out: URL) async {
        var report: [String: Any] = ["front_app": NSWorkspace.shared.frontmostApplication?.localizedName ?? ""]
        let cap = ScreenCapturer()
        let size = await MainActor.run { MainDisplay.frame.size }
        report["screen"] = [size.width, size.height]
        do {
            // the old wait: exact digests of full-size frames
            var exact: [String] = [], fullMs: [Double] = [], cellMs: [Double] = []
            var prevCells: [String] = [], moving = Set<Int>()
            let t0 = Date()
            while Date().timeIntervalSince(t0) < 2 {
                let t = Date()
                let img = try await cap.image(size: size)
                exact.append(ScreenCapturer.md5(img))
                fullMs.append(Date().timeIntervalSince(t) * 1000)
                let tc = Date()
                let cells = ScreenCapturer.cellDigests(img, cell: ScreenCapturer.cell)
                cellMs.append(Date().timeIntervalSince(tc) * 1000)
                if prevCells.count == cells.count {
                    for i in cells.indices where cells[i] != prevCells[i] { moving.insert(i) }
                }
                prevCells = cells
                try await Task.sleep(nanoseconds: 30_000_000)
            }
            // how big the changes are: quarter-size grey frames
            var smallMs: [Double] = [], fractions: [Double] = []
            var prev: [UInt8] = []
            let t1 = Date()
            while Date().timeIntervalSince(t1) < 2 {
                let t = Date()
                let g = try await cap.gray(size: CGSize(width: size.width / 4, height: size.height / 4))
                smallMs.append(Date().timeIntervalSince(t) * 1000)
                if !prev.isEmpty { fractions.append(ScreenCapturer.changed(prev, g)) }
                prev = g
                try await Task.sleep(nanoseconds: 30_000_000)
            }
            func changes(_ xs: [String]) -> Int { zip(xs, xs.dropFirst()).filter { $0 != $1 }.count }
            func median(_ xs: [Double]) -> Double { xs.isEmpty ? 0 : xs.sorted()[xs.count / 2] }
            report["exact"] = ["frames": exact.count, "changes": changes(exact), "median_ms": median(fullMs)]
            // what the wait would leave out: the cells that moved while nothing was touched
            let cols = (Int(size.width) + ScreenCapturer.cell - 1) / ScreenCapturer.cell
            report["cells"] = ["total": prevCells.count, "moving": moving.count, "hash_ms": median(cellMs),
                               "moving_xy": moving.sorted().map { [($0 % cols) * ScreenCapturer.cell, ($0 / cols) * ScreenCapturer.cell] }]
            report["quarter_grey"] = ["frames": smallMs.count, "median_ms": median(smallMs)]
            report["changed_fraction"] = ["median": median(fractions), "max": fractions.max() ?? 0,
                                          "frames_over_threshold": fractions.filter { $0 >= ScreenCapturer.quietFraction }.count,
                                          "frames_with_any_change": fractions.filter { $0 > 0 }.count]
        } catch {
            report["error"] = error.localizedDescription
        }
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: out)
        }
    }
}

/// The tolerance `--capture-check` measures with: how often a real desktop changes by more than a caret or a
/// spinner. The engine's wait doesn't use it (see "waiting for the screen" in Capture.swift).
extension ScreenCapturer {
    static let quietFraction = 0.002
    static let pixelDelta: Int = 12

    /// The display scaled down by ScreenCaptureKit, as one grey byte per pixel.
    func gray(size: CGSize) async throws -> [UInt8] {
        let img = try await image(size: size)
        return Self.grayBytes(img)
    }

    static func grayBytes(_ img: CGImage) -> [UInt8] {
        let w = img.width, h = img.height
        var out = [UInt8](repeating: 0, count: w * h)
        out.withUnsafeMutableBytes { buf in
            guard let ctx = CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w,
                                      space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)
            else { return }
            ctx.interpolationQuality = .none
            ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
        }
        return out
    }

    /// The fraction of pixels that differ by more than `pixelDelta`.
    static func changed(_ a: [UInt8], _ b: [UInt8]) -> Double {
        guard a.count == b.count, !a.isEmpty else { return 1 }
        var n = 0
        a.withUnsafeBufferPointer { pa in
            b.withUnsafeBufferPointer { pb in
                for i in 0..<pa.count where abs(Int(pa[i]) - Int(pb[i])) > pixelDelta { n += 1 }
            }
        }
        return Double(n) / Double(a.count)
    }
}

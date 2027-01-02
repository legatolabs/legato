import AppKit
import SwiftUI

/// The result of a handed-off task, over whatever is in front, a fullscreen app included: what happened, the screenshot
/// that shows it and a link to the page. Esc or the cross closes it and gives the keyboard back to the app before.
final class ResultPanelController {
    private var panel: NSPanel?
    private var enlarged: NSPanel?              // the picture, large, over everything else
    private var before: NSRunningApplication?
    private var watch: NSObjectProtocol?
    private var refresh: Timer?
    var onClose: () -> Void = {}
    var openURL: (URL) -> Void = { NSWorkspace.shared.open($0) }

    init() {
        // a click on a notification has already made Legato the active app, so the one before is noted as it goes
        note(NSWorkspace.shared.frontmostApplication)
        watch = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { [weak self] n in
            self?.note(n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication)
        }
    }

    deinit { watch.map(NSWorkspace.shared.notificationCenter.removeObserver) }

    private func note(_ app: NSRunningApplication?) {
        if let app, app != .current { before = app }
    }

    /// again: reads the record once more. The server puts the better picture, and a doubt, in up to 10 s after the notification.
    func show(_ result: Handoff, again: @escaping () -> Handoff? = { nil }) {
        refresh?.invalidate()
        shrink()
        panel?.orderOut(nil)
        let p = ResultWindow { [weak self] in self?.close() }
        p.hasShadow = true
        p.isMovableByWindowBackground = true
        func view(_ r: Handoff) -> ResultView {
            ResultView(result: r, close: { [weak self] in self?.close() },
                       open: { [weak self] url in self?.open(url) }, enlarge: { [weak self] in self?.enlarge($0) },
                       resized: { [weak p] in DispatchQueue.main.async { p.map(Self.place) } })
        }
        let host = FirstMouseHostingView(rootView: view(result))
        var shown = result
        refresh = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak p, weak host] t in
            if Date().timeIntervalSince(result.ended) > 15 { t.invalidate() }
            guard let p, let host, let r = again(), r != shown else { return }
            shown = r
            host.rootView = view(r)
            DispatchQueue.main.async { Self.place(p) }
        }
        host.sizingOptions = [.intrinsicContentSize]
        p.contentView = host
        p.setAccessibilitySubrole(.floatingWindow)
        p.setAccessibilityLabel("Legato result")
        panel = p
        Self.place(p)
        p.makeKeyAndOrderFront(nil)
        p.orderFrontRegardless()
    }

    /// The picture large in the middle of the same screen, with everything behind it blurred, the panel too. A click
    /// beside it or Esc goes back to the panel.
    private func enlarge(_ image: NSImage) {
        guard let screen = panel?.screen ?? NSScreen.main else { return }
        let w = ResultWindow { [weak self] in self?.shrink() }
        w.level = .statusBar + 1
        w.setFrame(screen.frame, display: false)
        let blur = NSVisualEffectView(frame: NSRect(origin: .zero, size: screen.frame.size))
        blur.material = .fullScreenUI
        blur.blendingMode = .behindWindow
        blur.state = .active
        let host = FirstMouseHostingView(rootView: EnlargedPicture(image: image, close: { [weak self] in self?.shrink() }))
        host.frame = blur.bounds
        host.autoresizingMask = [.width, .height]
        blur.addSubview(host)
        w.contentView = blur
        w.setAccessibilityLabel("The picture, full size")
        enlarged = w
        w.alphaValue = 0
        w.makeKeyAndOrderFront(nil)
        NSAnimationContext.runAnimationGroup { $0.duration = 0.15; w.animator().alphaValue = 1 }
    }

    private func shrink() {
        enlarged?.orderOut(nil)
        enlarged = nil
        panel?.makeKeyAndOrderFront(nil)
    }

    /// Open the page, and then make way for it.
    func open(_ url: URL) {
        openURL(url)
        close(giveBack: false)
    }

    /// giveBack: to the app before, unless the person has moved on to another by themselves.
    func close(giveBack: Bool = true) {
        refresh?.invalidate()
        enlarged?.orderOut(nil)
        enlarged = nil
        panel?.orderOut(nil)
        panel = nil
        if giveBack && NSApp.isActive { before?.activate() }
        onClose()
    }

    /// Top right, on the display with the pointer the first time and where it is after that: its top edge stays put.
    private static func place(_ p: NSPanel) {
        let screen = p.isVisible ? p.screen : NSScreen.screens.first { NSMouseInRect(NSEvent.mouseLocation, $0.frame, false) }
        guard let visible = (screen ?? NSScreen.main)?.visibleFrame, let size = p.contentView?.fittingSize else { return }
        p.setFrame(frame(size: size, visible: visible, now: p.isVisible ? p.frame : nil), display: true)
    }

    static func frame(size: NSSize, visible: NSRect, now: NSRect?) -> NSRect {
        let x = now?.minX ?? visible.maxX - size.width - 12, top = now?.maxY ?? visible.maxY - 12
        return NSRect(x: x, y: max(top - size.height, visible.minY), width: size.width, height: size.height)
    }
}

/// A window over everything, on every Space, that takes the keyboard for Esc.
private final class ResultWindow: NSPanel {
    private let onEscape: () -> Void

    init(onEscape: @escaping () -> Void) {
        self.onEscape = onEscape
        super.init(contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        isOpaque = false
        backgroundColor = .clear
        level = .statusBar
        collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        hidesOnDeactivate = false
        isReleasedWhenClosed = false
    }

    override var canBecomeKey: Bool { true }
    override func cancelOperation(_ sender: Any?) { onEscape() }
}

struct EnlargedPicture: View {
    let image: NSImage
    let close: () -> Void

    var body: some View {
        ZStack {
            Color.clear.contentShape(Rectangle()).onTapGesture(perform: close)
            Image(nsImage: image).resizable().scaledToFit()
                .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
                .shadow(radius: 30)
                .padding(60)
        }
        .ignoresSafeArea()
    }
}

struct ResultView: View {
    let result: Handoff
    let close: () -> Void
    let open: (URL) -> Void
    let enlarge: (NSImage) -> Void
    let resized: () -> Void
    @State var more = false
    static let width: CGFloat = 640

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 7) {
                Image(systemName: result.status == "done" ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                    .foregroundColor(result.status == "done" ? Theme.neon : .white.opacity(0.8))
                Text(result.title).font(.system(size: 13, weight: .semibold))
                Spacer()
                Button(action: close) {
                    Image(systemName: "xmark").font(.system(size: 11, weight: .bold)).foregroundColor(Theme.dim)
                        .frame(width: 22, height: 22).contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityLabel("Close")
            }
            Text(result.statement)
                .font(.system(size: 16, weight: .semibold))
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            if !result.doubt.isEmpty {
                Label(result.doubt, systemImage: "exclamationmark.triangle.fill")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let url = result.picture, let image = NSImage(contentsOf: url) {
                Button { enlarge(image) } label: {
                    Image(nsImage: image).resizable().scaledToFit()
                        .frame(maxWidth: .infinity, maxHeight: 400)
                        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
                .buttonStyle(.plain)
                .help("Show the picture large")
                .accessibilityLabel("\(result.caption). Show the picture large")
                Text(result.caption).font(.system(size: 11)).foregroundColor(Theme.dim)
            }
            if result.page != nil || !result.details.isEmpty {
                HStack(spacing: 8) {
                    if let page = result.page {
                        PillButton(title: "Open the page", primary: true) { open(page) }
                    }
                    if !result.details.isEmpty {
                        PillButton(title: more ? "Less" : "More") { more.toggle() }
                    }
                    Spacer()
                    Text(result.page?.host ?? "").font(.system(size: 11)).foregroundColor(Theme.dim).lineLimit(1)
                }
            }
            if more {
                ViewThatFits(in: .vertical) {          // scrolls only when it is long
                    details
                    ScrollView { details }
                }
                .frame(maxHeight: 180)
            }
            Text(result.task).font(.system(size: 11)).foregroundColor(Theme.dim).lineLimit(2)
        }
        .padding(16)
        .frame(width: Self.width, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 16, style: .continuous).fill(Theme.panelFill))
        .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).stroke(Theme.line, lineWidth: 1))
        .foregroundColor(.white)
        .environment(\.colorScheme, .dark)
        .fixedSize(horizontal: false, vertical: true)
        .onChange(of: more) { resized() }
    }

    private var details: some View {
        Text(result.details)
            .font(.system(size: 12.5))
            .foregroundColor(.white.opacity(0.9))
            .textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

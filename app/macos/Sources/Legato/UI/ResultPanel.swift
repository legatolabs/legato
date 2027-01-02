import AppKit
import SwiftUI

/// The result of a handed-off task, over whatever is in front, a fullscreen app included: what happened, the screenshot
/// that shows it and a link to the page. Esc or the cross closes it and gives the keyboard back to the app before.
final class ResultPanelController {
    private var panel: NSPanel?
    private var before: NSRunningApplication?
    private var watch: NSObjectProtocol?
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

    func show(_ result: Handoff) {
        panel?.orderOut(nil)
        let p = ResultWindow(contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.level = .statusBar
        p.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        p.isMovableByWindowBackground = true
        p.hidesOnDeactivate = false
        p.isReleasedWhenClosed = false
        p.onEscape = { [weak self] in self?.close() }
        let host = FirstMouseHostingView(rootView: ResultView(
            result: result, close: { [weak self] in self?.close() },
            open: { [weak self] url in self?.open(url) },
            resized: { [weak p] in DispatchQueue.main.async { p.map(Self.place) } }))
        host.sizingOptions = [.intrinsicContentSize]
        p.contentView = host
        p.setAccessibilitySubrole(.floatingWindow)
        p.setAccessibilityLabel("Legato result")
        panel = p
        Self.place(p)
        p.makeKeyAndOrderFront(nil)
        p.orderFrontRegardless()
    }

    /// Open the page or the picture, and then make way for it.
    func open(_ url: URL) {
        openURL(url)
        close(giveBack: false)
    }

    /// giveBack: to the app before, unless the person has moved on to another by themselves.
    func close(giveBack: Bool = true) {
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

private final class ResultWindow: NSPanel {
    var onEscape: () -> Void = {}
    override var canBecomeKey: Bool { true }
    override func cancelOperation(_ sender: Any?) { onEscape() }
}

struct ResultView: View {
    let result: Handoff
    let close: () -> Void
    let open: (URL) -> Void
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
            if let url = result.picture, let image = NSImage(contentsOf: url) {
                Button { open(url) } label: {
                    Image(nsImage: image).resizable().scaledToFit()
                        .frame(maxWidth: .infinity, maxHeight: 400)
                        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
                .buttonStyle(.plain)
                .help("Open the picture full size")
                .accessibilityLabel("\(result.caption). Open the picture full size")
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

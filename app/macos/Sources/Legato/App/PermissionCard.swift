import AppKit
import SwiftUI

/// What the card beside System Settings says: one permission at a time, from dragging Legato in to it being on.
final class PermissionCardState: ObservableObject {
    enum Phase: Equatable { case drag, over, missed, dropped, on, reopen }

    @Published var permission = Permission.accessibility
    @Published var phase = Phase.drag
    @Published var side = PermissionCard.Side.below
    @Published var granted: Set<Permission> = []

    var next: Permission? { Permission.allCases.first { !granted.contains($0) } }

    var title: String {
        let app = OnboardingView.appName
        switch phase {
        case .drag: return side == .below ? "Drag \(app) into the list above" : "Drag \(app) into the list"
        case .over: return "Let go"
        case .missed: return "Drop it on the list of apps"
        case .dropped: return "Adding \(app) to the list"       // it comes on by itself, after macOS has asked
        case .on: return "\(permission.title) is on"
        case .reopen: return "All three are on"
        }
    }

    var detail: String {
        switch phase {
        case .drag, .over, .missed:
            // an ad-hoc copy's old entry looks on, but is for the build before this one
            return "\(permission.why) " + (Signing.adhoc ? "Listed but stuck? Remove it with − first." : "Already listed? Just switch it on.")
        case .dropped: return "macOS may ask for Touch ID or your password. Still off? Switch it on, or drag it in again."
        case .on: return next.map { "Next: \($0.title)" } ?? ""
        case .reopen: return "Legato reopens to start using them."
        }
    }
}

/// Where the card goes, and its measurements (the drag view lies over the icon the SwiftUI view draws).
enum PermissionCard {
    enum Side { case below, left, right }

    static let gap: CGFloat = 12
    static let tile: CGFloat = 92

    static func size(_ side: Side) -> NSSize {
        side == .below ? NSSize(width: 540, height: 132) : NSSize(width: 200, height: 330)
    }

    /// The icon's square in the card (origin bottom left).
    static func tileRect(_ side: Side) -> NSRect {
        side == .below ? NSRect(x: 18, y: 20, width: tile, height: tile)
            : NSRect(x: 18, y: size(side).height - 58 - tile, width: tile, height: tile)
    }

    /// Under the System Settings window; beside it when the screen has no room there; over its bottom edge when there
    /// is no room anywhere. `visible` is the screen without the menu bar and Dock.
    static func place(settings s: NSRect, visible v: NSRect) -> (frame: NSRect, side: Side) {
        let below = size(.below), beside = size(.right)
        let x = min(max(s.midX - below.width / 2, v.minX), v.maxX - below.width)
        let y = min(max(s.midY - beside.height / 2, v.minY), v.maxY - beside.height)
        if s.minY - gap - below.height >= v.minY {
            return (NSRect(origin: NSPoint(x: x, y: s.minY - gap - below.height), size: below), .below)
        }
        if s.maxX + gap + beside.width <= v.maxX { return (NSRect(origin: NSPoint(x: s.maxX + gap, y: y), size: beside), .right) }
        if s.minX - gap - beside.width >= v.minX {
            return (NSRect(origin: NSPoint(x: s.minX - gap - beside.width, y: y), size: beside), .left)
        }
        return (NSRect(origin: NSPoint(x: x, y: v.minY), size: below), .below)
    }

    /// The part of a System Settings window right of its sidebar, where the list is.
    static func pane(settings s: NSRect) -> NSRect {
        let sidebar = min(230, s.width * 0.35)
        return NSRect(x: s.minX + sidebar, y: s.minY, width: s.width - sidebar, height: s.height)
    }

    /// About the middle of the app list in a System Settings window, right of its sidebar.
    static func listPoint(settings s: NSRect) -> NSPoint {
        NSPoint(x: s.minX + s.width * 0.64, y: s.maxY - min(s.height * 0.45, 240))
    }
}

/// Walks through the missing permissions: opens System Settings on each one's list and keeps the card next to that
/// window, moving on as macOS reports each permission on.
final class PermissionCardController {
    let state = PermissionCardState()
    private let perms: PermissionState
    private let end: () -> Void
    private let panel: NSPanel
    private let icon = AppDragView()
    private let hint = DragHint()
    private var timer: Timer?
    private var advance: DispatchWorkItem?
    private var openBy = Date.distantPast
    private var settingsFrame: NSRect?
    private var dragging = false

    private static let settingsID = "com.apple.systempreferences"
    private static let guidingKey = "guidingPermissions"

    /// Legato was quit with the card up: macOS offers to quit and reopen it as a switch goes on. Reading it clears it.
    static func wasInterrupted() -> Bool {
        defer { UserDefaults.standard.removeObject(forKey: guidingKey) }
        return UserDefaults.standard.bool(forKey: guidingKey)
    }

    var running: Bool { timer != nil }

    /// `end`: every permission is on, or System Settings was closed. `later`: the card's own close button.
    init(perms: PermissionState, end: @escaping () -> Void, later: @escaping () -> Void, relaunch: @escaping () -> Void) {
        self.perms = perms
        self.end = end
        panel = NSPanel(contentRect: NSRect(origin: .zero, size: PermissionCard.size(.below)),
                        styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.setAccessibilityLabel("Legato permission setup")
        let content = NSView(frame: NSRect(origin: .zero, size: PermissionCard.size(.below)))
        let host = FirstMouseHostingView(rootView: PermissionCardView(state: state, later: later, relaunch: relaunch))
        host.sizingOptions = []
        host.frame = content.bounds
        host.autoresizingMask = [.width, .height]
        content.addSubview(host)
        content.addSubview(icon)
        panel.contentView = content

        icon.onBegin = { [weak self] in self?.dragging = true; self?.hint.hide() }
        icon.onMove = { [weak self] p in
            guard let self else { return }
            let phase: PermissionCardState.Phase = self.settingsFrame.map { PermissionCard.pane(settings: $0).contains(p) } == true ? .over : .drag
            if self.state.phase != phase { self.state.phase = phase }
        }
        icon.onEnd = { [weak self] p in
            guard let self else { return }
            self.dragging = false
            // where it landed, not what System Settings answers
            self.state.phase = self.settingsFrame.map { PermissionCard.pane(settings: $0).contains(p) } == true ? .dropped : .missed
            self.changed()
        }
        icon.onClick = { [weak self] in self?.state.phase = .missed }
        icon.onPress = { [weak self] in self?.state.permission.request() }
    }

    func start() {
        guard let p = perms.next else { return }
        UserDefaults.standard.set(true, forKey: Self.guidingKey)
        guide(p)
        timer?.invalidate()
        let t = Timer(timeInterval: 0.05, repeats: true) { [weak self] _ in self?.follow() }
        RunLoop.main.add(t, forMode: .common)       // also while the icon is being dragged
        timer = t
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        advance?.cancel()
        UserDefaults.standard.removeObject(forKey: Self.guidingKey)
        hide()
    }

    /// macOS's answers may have changed: show it, then go on to the next permission.
    func changed() {
        guard running, !dragging else { return }
        state.granted = Set(Permission.allCases.filter { perms.granted[$0] == true })
        guard state.granted.contains(state.permission), state.phase != .on, state.phase != .reopen else { return }
        if perms.next == nil && perms.needsRelaunch { state.phase = .reopen; return }
        state.phase = .on
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.running else { return }
            if let p = self.perms.next { self.guide(p) } else if self.perms.needsRelaunch { self.state.phase = .reopen } else { self.finish() }
        }
        advance = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.3, execute: work)
    }

    private func guide(_ p: Permission) {
        state.granted = Set(Permission.allCases.filter { perms.granted[$0] == true })
        state.permission = p
        state.phase = .drag
        openBy = Date().addingTimeInterval(10)
        p.open()
    }

    private func finish() {
        stop()
        end()
    }

    private func hide() {
        panel.orderOut(nil)
        hint.hide()
    }

    /// Keeps the card next to the System Settings window, and out of the way of any other app.
    private func follow() {
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: Self.settingsID).first else {
            settingsFrame = nil
            if Date() > openBy { finish() } else { hide() }
            return
        }
        openBy = .distantPast                       // it opened: from now on gone means closed
        let front = NSWorkspace.shared.frontmostApplication
        let busy = front.map { $0.activationPolicy == .regular && $0.processIdentifier != app.processIdentifier } ?? false
        settingsFrame = Self.window(of: app.processIdentifier)
        guard let s = settingsFrame, !busy || dragging else { hide(); return }
        let screen = NSScreen.screens.max { a, b in Self.overlap(a.frame, s) < Self.overlap(b.frame, s) }
        guard let visible = screen?.visibleFrame else { return }
        let (frame, side) = PermissionCard.place(settings: s, visible: visible)
        if state.side != side { state.side = side }
        if panel.frame != frame { panel.setFrame(frame, display: true) }
        icon.frame = PermissionCard.tileRect(side)
        icon.isHidden = state.phase == .on || state.phase == .reopen
        if !panel.isVisible { panel.orderFrontRegardless() }
        if !dragging && (state.phase == .drag || state.phase == .missed) {
            let tile = icon.frame.offsetBy(dx: frame.minX, dy: frame.minY)
            hint.show(from: NSPoint(x: tile.midX, y: tile.midY), to: PermissionCard.listPoint(settings: s))
        } else {
            hint.hide()
        }
    }

    private static func overlap(_ a: NSRect, _ b: NSRect) -> CGFloat {
        let r = a.intersection(b)
        return r.width * r.height
    }

    /// The app's main window on screen (AppKit coordinates). Window bounds need no permission; only titles do.
    private static func window(of pid: pid_t) -> NSRect? {
        let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        let frames = list.compactMap { w -> CGRect? in
            guard w[kCGWindowOwnerPID as String] as? pid_t == pid, w[kCGWindowLayer as String] as? Int == 0,
                  let b = w[kCGWindowBounds as String] as? NSDictionary, let r = CGRect(dictionaryRepresentation: b),
                  r.width > 300, r.height > 300 else { return nil }
            return r
        }
        guard let r = frames.max(by: { $0.width * $0.height < $1.width * $1.height }) else { return nil }
        return NSRect(origin: MainDisplay.toAppKit(CGPoint(x: r.minX, y: r.maxY)), size: r.size)
    }
}

/// Lies over the card's icon and drags this copy of Legato, as Finder would drag the app.
final class AppDragView: NSView, NSDraggingSource {
    var onBegin: () -> Void = {}
    var onMove: (NSPoint) -> Void = { _ in }
    var onEnd: (NSPoint) -> Void = { _ in }
    var onClick: () -> Void = {}
    var onPress: () -> Void = {}
    private var dragged = false

    static let image: NSImage = {
        let i = NSWorkspace.shared.icon(forFile: Bundle.main.bundlePath)
        i.size = NSSize(width: 72, height: 72)
        return i
    }()

    init() {
        super.init(frame: .zero)
        setAccessibilityElement(true)
        setAccessibilityRole(.button)
        setAccessibilityLabel("\(OnboardingView.appName) icon. Drag it into the list in System Settings, or press it for macOS to ask.")
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override var mouseDownCanMoveWindow: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    /// VoiceOver can't drag between apps: macOS's own prompt adds Legato to the list instead.
    override func accessibilityPerformPress() -> Bool { onPress(); return true }

    override func mouseDown(with event: NSEvent) { dragged = false }
    override func mouseUp(with event: NSEvent) { if !dragged { onClick() } }

    override func mouseDragged(with event: NSEvent) {
        guard !dragged else { return }
        dragged = true
        let item = NSDraggingItem(pasteboardWriter: Bundle.main.bundleURL as NSURL)
        item.setDraggingFrame(bounds.insetBy(dx: 10, dy: 10), contents: Self.image)
        beginDraggingSession(with: [item], event: event, source: self)
    }

    /// Copy only: a drop on the Trash or a folder must not move the app.
    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation { .copy }
    func draggingSession(_ session: NSDraggingSession, willBeginAt p: NSPoint) { onBegin() }
    func draggingSession(_ session: NSDraggingSession, movedTo p: NSPoint) { onMove(p) }
    func draggingSession(_ session: NSDraggingSession, endedAt p: NSPoint, operation: NSDragOperation) { onEnd(p) }
}

/// A faint icon that glides from the card to the list, over and over: what to do, without reading. Clicks go through it.
final class DragHint {
    private let panel: NSPanel
    private let icon = CALayer()
    private var move: CGSize?

    init() {
        panel = NSPanel(contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        let view = NSView()
        view.wantsLayer = true
        icon.contents = AppDragView.image
        icon.bounds = CGRect(x: 0, y: 0, width: 64, height: 64)
        icon.opacity = 0
        view.layer?.addSublayer(icon)
        panel.contentView = view
    }

    func show(from a: NSPoint, to b: NSPoint) {
        guard !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion else { hide(); return }
        let box = NSRect(x: min(a.x, b.x), y: min(a.y, b.y), width: abs(a.x - b.x), height: abs(a.y - b.y))
            .insetBy(dx: -40, dy: -40).integral
        if panel.frame != box { panel.setFrame(box, display: true) }
        let by = CGSize(width: (b.x - a.x).rounded(), height: (b.y - a.y).rounded())
        if move != by {
            move = by
            animate(from: CGPoint(x: a.x - box.minX, y: a.y - box.minY), to: CGPoint(x: b.x - box.minX, y: b.y - box.minY))
        }
        if !panel.isVisible { panel.orderFrontRegardless() }
    }

    func hide() {
        guard panel.isVisible else { return }
        panel.orderOut(nil)
        icon.removeAllAnimations()
        move = nil
    }

    private func animate(from a: CGPoint, to b: CGPoint) {
        let position = CAKeyframeAnimation(keyPath: "position")
        position.values = [a, a, b, b].map { NSValue(point: $0) }
        position.keyTimes = [0, 0.12, 0.6, 1]
        position.timingFunctions = Array(repeating: CAMediaTimingFunction(name: .easeInEaseOut), count: 3)
        let opacity = CAKeyframeAnimation(keyPath: "opacity")
        opacity.values = [0, 0.75, 0.75, 0, 0]
        opacity.keyTimes = [0, 0.12, 0.6, 0.75, 1]
        let scale = CAKeyframeAnimation(keyPath: "transform.scale")
        scale.values = [1, 1, 0.7, 0.7]
        scale.keyTimes = [0, 0.12, 0.6, 1]
        let all = CAAnimationGroup()
        all.animations = [position, opacity, scale]
        all.duration = 2.8
        all.repeatCount = .infinity
        icon.add(all, forKey: "glide")
    }
}

struct PermissionCardView: View {
    @ObservedObject var state: PermissionCardState
    let later: () -> Void
    let relaunch: () -> Void
    @Environment(\.accessibilityReduceMotion) private var still
    @State private var nudge = false

    private var below: Bool { state.side == .below }
    private var isOn: Bool { state.phase == .on || state.phase == .reopen }
    private var waiting: Bool { state.phase == .drag || state.phase == .missed }

    var body: some View {
        let size = PermissionCard.size(state.side)
        Group {
            if below {
                HStack(spacing: 18) {
                    tile
                    text
                    Spacer(minLength: 0)
                    if waiting { arrow("arrow.up").offset(y: nudge ? -6 : 0) }
                    if state.phase == .reopen { reopen }
                }
                .padding(.leading, 18).padding(.trailing, 34)
            } else {
                VStack(alignment: .leading, spacing: 14) {
                    tile
                    text
                    if state.phase == .reopen { reopen }
                    Spacer(minLength: 0)
                }
                .padding(.top, 58).padding(.horizontal, 18)
                .frame(maxWidth: .infinity, alignment: .leading)
                .overlay(alignment: state.side == .right ? .topLeading : .topTrailing) {
                    if waiting {
                        arrow(state.side == .right ? "arrow.left" : "arrow.right").padding(.top, 14)
                            .padding(state.side == .right ? .leading : .trailing, state.side == .right ? 18 : 40)
                    }
                }
            }
        }
        .frame(width: size.width, height: size.height)
        .background(RoundedRectangle(cornerRadius: 16).fill(Theme.panelFill))
        .overlay(RoundedRectangle(cornerRadius: 16).strokeBorder(Theme.line))
        .overlay(alignment: .topTrailing) {
            Button(action: later) {
                Image(systemName: "xmark").font(.system(size: 10, weight: .semibold)).foregroundColor(Theme.dim)
                    .frame(width: 24, height: 24).contentShape(Rectangle())
            }
            .buttonStyle(.plain).padding(5).help("Later").accessibilityLabel("Later")
        }
        .environment(\.colorScheme, .dark)
        .onAppear {
            if !still { withAnimation(.easeInOut(duration: 0.65).repeatForever()) { nudge = true } }
        }
    }

    @ViewBuilder private var tile: some View {
        ZStack {
            if isOn {
                RoundedRectangle(cornerRadius: 18).fill(Color.green)
                Image(systemName: "checkmark").font(.system(size: 40, weight: .bold)).foregroundColor(.white)
            } else {
                RoundedRectangle(cornerRadius: 18).strokeBorder(Theme.dim, style: StrokeStyle(lineWidth: 1.5, dash: [4, 3]))
                Image(nsImage: AppDragView.image).resizable().frame(width: 72, height: 72)
                    .opacity(state.phase == .over || state.phase == .dropped ? 0.25 : 1)
            }
        }
        .frame(width: PermissionCard.tile, height: PermissionCard.tile)
        .accessibilityHidden(true)                  // AppDragView over it is the button
    }

    private var text: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                ForEach(Permission.allCases) { p in
                    Capsule().fill(state.granted.contains(p) ? Color.green : p == state.permission ? Color.white : Color.white.opacity(0.18))
                        .frame(height: 3)
                }
            }
            .frame(maxWidth: below ? 120 : .infinity).padding(.bottom, 7).accessibilityHidden(true)
            Text(state.title).font(.system(size: below ? 17 : 15, weight: .semibold)).foregroundColor(.white)
            Text(state.detail).font(.system(size: 12)).foregroundColor(.white.opacity(0.62))
        }
        .fixedSize(horizontal: false, vertical: true)
    }

    private func arrow(_ name: String) -> some View {
        Image(systemName: name).font(.system(size: 30, weight: .semibold)).foregroundColor(Theme.neon).accessibilityHidden(true)
    }

    private var reopen: some View {
        Button("Reopen Legato", action: relaunch).controlSize(.large)
    }
}

import AppKit
import UserNotifications

/// Tells the person that a task their coding agent handed off has ended. The MCP server leaves a record of each in a
/// folder (legato/mcp_server/handoffs.py); whoever claims it first tells them. This claims only when Legato may notify, and
/// otherwise the server shows its own notification after 2 seconds. A click opens the result.
final class Notifier: NSObject, UNUserNotificationCenterDelegate {
    static let folder = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Legato/handoffs", isDirectory: true)
    private let show: (Handoff) -> Void
    private var watch: DispatchSourceFileSystemObject?
    private var center: UNUserNotificationCenter { .current() }

    init(show: @escaping (Handoff) -> Void) { self.show = show }

    /// Called as the app launches: a click that started it is delivered to the delegate once launching ends.
    func start() {
        center.delegate = self
        watchFolder()
    }

    /// macOS asks the person once, ever. After that this does nothing.
    func ask() { center.requestAuthorization(options: [.alert]) { _, _ in } }

    /// The folder is what tells the server there is an app, so it is made here, and again if it is deleted.
    private func watchFolder() {
        watch?.cancel()
        watch = nil
        try? FileManager.default.createDirectory(at: Self.folder, withIntermediateDirectories: true)
        let fd = open(Self.folder.path, O_EVTONLY)
        guard fd >= 0 else { NSLog("Legato: can't watch %@: results of handed-off tasks won't show here", Self.folder.path); return }
        let source = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd, eventMask: [.write, .delete, .rename], queue: .main)
        source.setEventHandler { [weak self, weak source] in
            if source?.data.isDisjoint(with: [.delete, .rename]) == false { self?.watchFolder() } else { self?.look() }
        }
        source.setCancelHandler { close(fd) }
        source.resume()
        watch = source
        look()
    }

    private func look() {
        center.getNotificationSettings { [weak self] s in
            guard s.authorizationStatus == .authorized else { return }
            DispatchQueue.main.async { Self.take(from: Self.folder).forEach { self?.post($0) } }
        }
    }

    /// The records nobody has told the person about, claimed for Legato, oldest first. One over a minute old is history.
    static func take(from folder: URL, now: Date = Date()) -> [Handoff] {
        let found = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil, options: .skipsHiddenFiles)) ?? []
        return found.filter { !FileManager.default.fileExists(atPath: $0.appendingPathComponent("claimed").path) }
            .compactMap(Handoff.load)
            .filter { now.timeIntervalSince($0.ended) < 60 && claim(folder.appendingPathComponent($0.id)) }
            .sorted { $0.ended < $1.ended }
    }

    private static func claim(_ dir: URL) -> Bool {
        let fd = open(dir.appendingPathComponent("claimed").path, O_CREAT | O_EXCL | O_WRONLY, 0o600)
        if fd >= 0 { close(fd) }
        return fd >= 0
    }

    private func post(_ result: Handoff) {
        let c = UNMutableNotificationContent()
        c.title = result.title
        c.body = result.statement
        center.add(UNNotificationRequest(identifier: result.id, content: c, trigger: nil)) { [weak self] error in
            if error != nil { DispatchQueue.main.async { self?.show(result) } }      // it is claimed: nobody else will say it
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner, .list])                      // also when one of Legato's windows is in front
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        let n = response.notification.request
        // the newest 50 records are kept: an older notification still opens what it said
        show(Handoff.load(Self.folder.appendingPathComponent(n.identifier))
             ?? Handoff(id: n.identifier, title: n.content.title, statement: n.content.body))
        done()
    }
}

import Foundation
import Darwin

/// The Python engine (`python -m legato app-engine`) as a child process, spoken to in JSON lines.
/// Being Legato.app's child, it uses Legato.app's Accessibility permission to post input.
final class EngineClient {
    typealias JSON = [String: Any]

    var onMessage: ((JSON) -> Void)?
    var onExit: ((String) -> Void)?
    private(set) var pid: pid_t = 0
    private(set) var running = false

    private var process: Process?
    private var stdin: FileHandle?
    private var buffer = Data()
    private let writeQueue = DispatchQueue(label: "legato.engine.write")
    private var stderrTail = ""

    static var logURL: URL {
        let dir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/Legato", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("engine.log")
    }

    /// Preserve recent stderr across restarts. Compact only when the next write would exceed the byte limit.
    static func appendLog(_ data: Data, to url: URL, limit: Int = 4 * 1024 * 1024) {
        guard !data.isEmpty, limit > 0 else { return }
        let fd = open(url.path, O_CREAT | O_RDWR | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? file.close() }
        guard flock(fd, LOCK_EX) == 0 else { return }
        defer { flock(fd, LOCK_UN) }
        do {
            let end = try file.seekToEnd()
            let incoming = data.suffix(limit)
            if end > UInt64(limit - incoming.count) {
                let keep = min(Int(min(end, UInt64(limit / 2))), limit - incoming.count)
                try file.seek(toOffset: end - UInt64(keep))
                let tail = keep > 0 ? try file.read(upToCount: keep) ?? Data() : Data()
                try file.truncate(atOffset: 0)
                try file.seek(toOffset: 0)
                try file.write(contentsOf: tail)
            }
            try file.write(contentsOf: incoming)
        } catch {
            return  // The engine can still run if the log volume becomes unavailable.
        }
    }

    /// The Python that has legato installed: the setting, else the one bundled in the app, else the one build.sh found.
    static func pythonPath() -> String? {
        let fm = FileManager.default
        let setting = AppSettings.shared.enginePython.trimmingCharacters(in: .whitespaces)
        var candidates: [String] = []
        if !setting.isEmpty { candidates.append((setting as NSString).expandingTildeInPath) }
        if let res = Bundle.main.resourcePath { candidates.append(res + "/engine/bin/python3") }
        if let dev = Bundle.main.object(forInfoDictionaryKey: "LegatoEnginePython") as? String, !dev.isEmpty {
            candidates.append(dev)
        }
        return candidates.first { fm.isExecutableFile(atPath: $0) }
    }

    func start(python: String? = EngineClient.pythonPath(), logURL: URL = EngineClient.logURL) throws {
        guard !running else { return }
        guard let python else {
            throw NSError(domain: "Legato", code: 1, userInfo: [NSLocalizedDescriptionKey:
                "No engine found. Set the Python that has legato installed in Settings → Advanced, or rebuild with build.sh."])
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = ["-u", "-m", "legato", "app-engine"]
        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        env["LEGATO_CONFIRM"] = "off"                     // the app asks; the engine never reads a terminal
        if let res = Bundle.main.resourcePath, python.hasPrefix(res) {
            env["PYTHONDONTWRITEBYTECODE"] = "1"          // the bundled engine: never write into the signed app
            env["PYTHONNOUSERSITE"] = "1"                 // nor read the person's own Python packages
            env.removeValue(forKey: "PYTHONPATH")
            env.removeValue(forKey: "PYTHONHOME")
        }
        p.environment = env
        let inPipe = Pipe(), outPipe = Pipe(), errPipe = Pipe()
        p.standardInput = inPipe
        p.standardOutput = outPipe
        p.standardError = errPipe

        Self.appendLog(Data("\n--- engine start \(Date()) \(python)\n".utf8), to: logURL)
        stderrTail = ""
        buffer.removeAll(keepingCapacity: true)

        outPipe.fileHandleForReading.readabilityHandler = { [weak self, weak p] h in
            let data = h.availableData
            guard let self, !data.isEmpty else { return }
            DispatchQueue.main.async { [weak self, weak p] in
                guard let self, let p, self.process === p else { return }
                self.consume(data)
            }
        }
        errPipe.fileHandleForReading.readabilityHandler = { [weak self, weak p] h in
            let data = h.availableData
            guard let self, !data.isEmpty else { return }
            Self.appendLog(data, to: logURL)
            if let s = String(data: data, encoding: .utf8) {
                DispatchQueue.main.async { [weak self, weak p] in
                    guard let self, let p, self.process === p else { return }
                    self.stderrTail = String((self.stderrTail + s).suffix(1500))
                }
            }
        }
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                guard let self, self.process === proc else { return }
                self.running = false
                self.pid = 0
                let tail = self.stderrTail.trimmingCharacters(in: .whitespacesAndNewlines)
                self.onExit?("The engine stopped (exit \(proc.terminationStatus)). \(tail.split(separator: "\n").last.map(String.init) ?? "")")
            }
        }
        try p.run()
        process = p
        stdin = inPipe.fileHandleForWriting
        pid = p.processIdentifier
        running = true
    }

    func stop() {
        stdin?.closeFile()                                  // the engine stops its run and exits on end of input
        if let p = process, p.isRunning {
            DispatchQueue.global().asyncAfter(deadline: .now() + 3) { if p.isRunning { p.terminate() } }
        }
        running = false
    }

    /// Ends an engine that has stopped answering: SIGTERM, then SIGKILL if it is still there 2 s later.
    /// `onExit` follows, and the next run starts a fresh engine.
    func kill() {
        guard let p = process, p.isRunning else { return }
        p.terminate()
        let pid = p.processIdentifier
        DispatchQueue.global().asyncAfter(deadline: .now() + 2) { if p.isRunning { Darwin.kill(pid, SIGKILL) } }
    }

    func send(_ msg: JSON) {
        guard let stdin, running,
              var data = try? JSONSerialization.data(withJSONObject: msg, options: []) else { return }
        data.append(0x0A)
        writeQueue.async { try? stdin.write(contentsOf: data) }
    }

    func reply(_ id: Int, _ payload: JSON) {
        var msg = payload
        msg["type"] = "reply"
        msg["id"] = id
        send(msg)
    }

    private func consume(_ data: Data) {
        buffer.append(data)
        while let nl = buffer.firstIndex(of: 0x0A) {
            let line = buffer.subdata(in: buffer.startIndex..<nl)
            buffer.removeSubrange(buffer.startIndex...nl)
            guard !line.isEmpty,
                  let obj = try? JSONSerialization.jsonObject(with: line) as? JSON else { continue }
            onMessage?(obj)
        }
    }
}

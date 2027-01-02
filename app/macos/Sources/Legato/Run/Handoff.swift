import Foundation

/// A cloud task a coding agent handed off, as it ended: one folder, written whole by the MCP server
/// (legato/mcp_server/handoffs.py), with result.json and the screenshot that goes with it.
struct Handoff: Equatable {
    let id: String             // its folder's name
    let task: String
    let status: String
    let title: String          // Done, or Not finished
    let statement: String      // one sentence
    let details: String        // everything it said, or the whole error; "" when the statement is all there is
    let page: URL?             // the web page it ended on
    let picture: URL?
    let caption: String
    var doubt = ""            // figures of the answer that no screenshot shows
    let ended: Date

    static func load(_ dir: URL) -> Handoff? {
        guard let data = try? Data(contentsOf: dir.appendingPathComponent("result.json")),
              let j = try? JSONSerialization.jsonObject(with: data) as? [String: Any], j["v"] as? Int == 1,
              let statement = j["statement"] as? String else { return nil }
        let text = { (key: String) in (j[key] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
        // a run that hit a limit has an error in the model's terms ("max_steps (40) ran out ..."), which the statement
        // already says in words
        let limit = ["max_steps", "max_requests", "timeout"].contains(text("status"))
        let all = text("error").isEmpty || limit ? text("answer") : text("error")
        let page = URL(string: text("page")).flatMap { ["http", "https"].contains($0.scheme?.lowercased()) && $0.host != nil ? $0 : nil }
        let picture = dir.appendingPathComponent("proof.jpg")
        return Handoff(id: dir.lastPathComponent, task: text("task"), status: text("status"), title: text("title"), statement: statement,
                       details: all == statement ? "" : all, page: page,
                       picture: FileManager.default.fileExists(atPath: picture.path) ? picture : nil, caption: text("caption"),
                       doubt: text("doubt"), ended: Date(timeIntervalSince1970: j["ended"] as? Double ?? 0))
    }
}

extension Handoff {
    /// What a notification said, when its record is no longer kept.
    init(id: String, title: String, statement: String) {
        self.init(id: id, task: "Its screenshot and its link are no longer kept.", status: title == "Done" ? "done" : "failed",
                  title: title, statement: statement, details: "", page: nil, picture: nil, caption: "", ended: .distantPast)
    }
}

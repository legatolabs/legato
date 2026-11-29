import AppKit
import ApplicationServices

let app = AXUIElementCreateApplication(Int32(CommandLine.arguments[1])!)
let mode = CommandLine.arguments[2]

func value(_ element: AXUIElement, _ attribute: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, attribute as CFString, &result) == .success else { return nil }
    return result
}

var seen: [String] = []
for _ in 0..<30 {
    var deny: AXUIElement?, hasQuestion = false, hasField = false
    var buttons = Set<String>()
    seen = []
    func visit(_ element: AXUIElement, _ depth: Int) {
        guard depth < 12 else { return }
        let role = value(element, kAXRoleAttribute) as? String ?? ""
        let labels = [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].compactMap { value(element, $0) as? String }
        seen.append(role + " " + labels.joined(separator: "/"))
        if role == kAXTextFieldRole as String { hasField = true }
        if mode == "control", role == kAXButtonRole as String, labels.contains("Native control") { exit(0) }
        if labels.contains("Allow this synthetic test action?") { hasQuestion = true }
        if role == kAXButtonRole as String {
            buttons.formUnion(labels)
            if labels.contains("Don’t allow") { deny = element }
        }
        for child in value(element, kAXChildrenAttribute) as? [AXUIElement] ?? [] { visit(child, depth + 1) }
    }
    for attr in [kAXWindowsAttribute, kAXChildrenAttribute] {
        for window in value(app, attr) as? [AXUIElement] ?? [] { visit(window, 0) }
    }
    if mode == "command", hasField { exit(0) }
    if mode == "hud", hasQuestion, buttons.isSuperset(of: ["Allow", "Stop"]), let deny {
        exit(AXUIElementPerformAction(deny, kAXPressAction as CFString) == .success ? 0 : 2)
    }
    Thread.sleep(forTimeInterval: 0.1)
}
print("AX probe", mode, "trusted", AXIsProcessTrusted(), "process", NSRunningApplication(processIdentifier: Int32(CommandLine.arguments[1])!)?.localizedName ?? "unknown")
print("Accessibility roles and labels from test process:", seen)
exit(1)

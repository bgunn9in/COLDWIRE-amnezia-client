import AppKit
import ApplicationServices
import CoreGraphics
import Vision

guard CommandLine.arguments.count >= 3,
      let pid = Int32(CommandLine.arguments[1]),
      ["click", "visible", "escape", "deny-automation"].contains(CommandLine.arguments[2]),
      AXIsProcessTrusted(),
      CGPreflightPostEventAccess() else {
    fatalError("The runner must already grant Accessibility and PostEvent access.")
}

let operation = CommandLine.arguments[2]
let label = CommandLine.arguments.dropFirst(3).joined(separator: " ")
let axApp = AXUIElementCreateApplication(pid)
AXUIElementSetMessagingTimeout(axApp, 0.7)
let running = NSRunningApplication(processIdentifier: pid)
running?.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
Thread.sleep(forTimeInterval: 0.4)

func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success ? value : nil
}

func matches(_ candidate: String, _ wanted: String) -> Bool {
    let normalized = candidate.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
    let trimmed = normalized.trimmingCharacters(in: .punctuationCharacters)
    return operation == "visible" ? trimmed.localizedCaseInsensitiveContains(wanted) :
           trimmed.caseInsensitiveCompare(wanted) == .orderedSame
}

func accessibilityMatch() -> AXUIElement? {
    var queue = attribute(axApp, kAXWindowsAttribute) as? [AXUIElement] ?? []
    var index = 0
    while index < min(queue.count, 600) {
        let item = queue[index]
        index += 1
        let labels = [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute, kAXHelpAttribute].compactMap {
            attribute(item, $0) as? String
        }
        if labels.contains(where: { matches($0, label) }) {
            return item
        }
        queue += attribute(item, kAXChildrenAttribute) as? [AXUIElement] ?? []
    }
    return nil
}

func click(_ point: CGPoint) {
    print("Mouse target \(Int(point.x)),\(Int(point.y)); active=\(running?.isActive == true)")
    let source = CGEventSource(stateID: .hidSystemState)
    CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.12)
    for kind in [CGEventType.leftMouseDown, .leftMouseUp] {
        if let event = CGEvent(mouseEventSource: source, mouseType: kind, mouseCursorPosition: point, mouseButton: .left) {
            event.setIntegerValueField(.mouseEventClickState, value: 1)
            event.post(tap: .cghidEventTap)
        }
        Thread.sleep(forTimeInterval: 0.15)
    }
}

func clickElement(_ element: AXUIElement) -> Bool {
    if AXUIElementPerformAction(element, kAXPressAction as CFString) == .success {
        return true
    }
    guard let p = attribute(element, kAXPositionAttribute), CFGetTypeID(p) == AXValueGetTypeID(),
          let s = attribute(element, kAXSizeAttribute), CFGetTypeID(s) == AXValueGetTypeID() else { return false }
    var position = CGPoint.zero
    var size = CGSize.zero
    guard AXValueGetValue(p as! AXValue, .cgPoint, &position),
          AXValueGetValue(s as! AXValue, .cgSize, &size),
          size.width > 0, size.height > 0 else { return false }
    click(CGPoint(x: position.x + size.width / 2, y: position.y + size.height / 2))
    return true
}

func screenMatch() -> CGPoint? {
    let display = CGMainDisplayID()
    let bounds = CGDisplayBounds(display)
    let appWindows = (CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
                      as? [[String: Any]] ?? []).compactMap { info -> CGRect? in
        guard info[kCGWindowOwnerPID as String] as? Int32 == pid,
              let raw = info[kCGWindowBounds as String] as? [String: CGFloat],
              let x = raw["X"], let y = raw["Y"], let width = raw["Width"], let height = raw["Height"] else { return nil }
        return CGRect(x: x, y: y, width: width, height: height)
    }
    guard !appWindows.isEmpty else { return nil }
    let image = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".png")
    defer { try? FileManager.default.removeItem(at: image) }
    let capture = Process()
    capture.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    capture.arguments = ["-x", "-D", "1", image.path]
    capture.standardError = FileHandle.nullDevice
    let request = VNRecognizeTextRequest()
    request.recognitionLanguages = ["en-US"]
    do {
        try capture.run()
        capture.waitUntilExit()
        guard capture.terminationStatus == 0 else { return nil }
        try VNImageRequestHandler(url: image, options: [:]).perform([request])
    } catch {
        return nil
    }
    let lines = (request.results ?? []).compactMap { observation in
        observation.topCandidates(1).first.map { ($0.string, observation.boundingBox) }
    }
    func displayPoint(_ rect: CGRect) -> CGPoint {
        CGPoint(x: bounds.minX + rect.midX * bounds.width,
                y: bounds.minY + (1 - rect.midY) * bounds.height)
    }
    if operation == "deny-automation" {
        let words = lines.map { $0.0.lowercased() }.joined(separator: " ")
        guard words.contains("amneziavpn"), words.contains("wants access"),
              words.contains("system events") else { return nil }
        return lines.first(where: {
            $0.0.lowercased().replacingOccurrences(of: "’", with: "'") == "don't allow"
        }).map { displayPoint($0.1) }
    }
    for (index, line) in lines.enumerated() {
        for end in (index + 1)...min(index + 3, lines.count) {
            let block = lines[index..<end]
            let text = block.map { $0.0 }.joined(separator: " ")
            if matches(text, label) {
                let center = displayPoint(line.1)
                if appWindows.contains(where: { $0.contains(center) }) { return center }
            }
        }
    }
    return nil
}

if operation == "escape" {
    for down in [true, false] {
        CGEvent(keyboardEventSource: nil, virtualKey: 53, keyDown: down)?.post(tap: .cghidEventTap)
    }
    exit(0)
}

let deadline = Date().addingTimeInterval(25)
repeat {
    if operation != "deny-automation", let item = accessibilityMatch(), operation == "visible" || clickElement(item) {
        print("AX \(operation): \(label)")
        exit(0)
    }
    if CGPreflightScreenCaptureAccess(), let point = screenMatch() {
        if operation == "click" || operation == "deny-automation" { click(point) }
        print("OCR \(operation): \(label)")
        exit(0)
    }
    Thread.sleep(forTimeInterval: 0.7)
} while Date() < deadline
if operation == "deny-automation" {
    print("No COLDWIRE System Events consent dialog was shown")
    exit(0)
}
fputs("Menu control was not visible: \(label) (active=\(running?.isActive == true))\n", stderr)
exit(1)

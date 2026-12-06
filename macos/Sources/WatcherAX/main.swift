// watcher-ax: reads other apps' progress bars through the macOS Accessibility API.
//
//   watcher-ax progress <bundle-id> [--window-title <substring>] [--dock]
//   watcher-ax nudge <session-url> <message> [--expect-title <title>]
//   watcher-ax apps
//
// Prints one JSON object on stdout. Needs Accessibility permission for the
// app that launched it (Watcher.app). `--dock` also reads a progress bar drawn
// on the app's Dock icon (which no accessibility API exposes) by screenshotting
// the tile, and so needs Screen Recording permission too.
import AppKit
import ApplicationServices
import Foundation

func emit(_ object: [String: Any], exitCode: Int32 = 0) -> Never {
    let data = (try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])) ?? Data("{}".utf8)
    print(String(decoding: data, as: UTF8.self))
    exit(exitCode)
}

func fail(_ code: String, _ message: String) -> Never {
    emit(["error": code, "message": message], exitCode: 2)
}

func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(el, name as CFString, &value) == .success ? value : nil
}

func string(_ el: AXUIElement, _ name: String) -> String? {
    (attr(el, name) as? String).flatMap { $0.isEmpty ? nil : $0 }
}

func number(_ el: AXUIElement, _ name: String) -> Double? {
    guard let value = attr(el, name) else { return nil }
    if let n = value as? NSNumber { return n.doubleValue }
    return (value as? String).flatMap(Double.init)
}

func bool(_ el: AXUIElement, _ name: String) -> Bool? {
    (attr(el, name) as? NSNumber)?.boolValue
}

let maxNodes = 5000
let maxDepth = 40

/// Collects every AXProgressIndicator under `el` (bounded, to survive huge trees).
func collectProgress(_ el: AXUIElement, depth: Int, budget: inout Int, into out: inout [[String: Any]]) {
    budget -= 1
    if budget <= 0 || depth > maxDepth { return }
    if string(el, kAXRoleAttribute) == "AXProgressIndicator" {
        var entry: [String: Any] = [:]
        if let v = number(el, kAXValueAttribute) { entry["value"] = v }
        if let lo = number(el, kAXMinValueAttribute) { entry["min"] = lo }
        if let hi = number(el, kAXMaxValueAttribute) { entry["max"] = hi }
        if let t = string(el, kAXTitleAttribute) ?? string(el, kAXDescriptionAttribute) { entry["title"] = t }
        out.append(entry)
    }
    for child in (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? [] {
        collectProgress(child, depth: depth + 1, budget: &budget, into: &out)
    }
}

// MARK: - Dock tile progress (pixel based)

struct Pixels {
    let width: Int
    let height: Int
    let data: [UInt8]  // RGBA

    func rgb(_ x: Int, _ y: Int) -> (Int, Int, Int) {
        let i = (y * width + x) * 4
        return (Int(data[i]), Int(data[i + 1]), Int(data[i + 2]))
    }
}

func distance(_ a: (Int, Int, Int), _ b: (Int, Int, Int)) -> Int {
    max(abs(a.0 - b.0), abs(a.1 - b.1), abs(a.2 - b.2))
}

struct Run {
    var start: Int
    var end: Int  // exclusive
    var color: (Int, Int, Int)
    var length: Int { end - start }
}

/// Splits one pixel row into runs of near-constant color.
func runs(in px: Pixels, row y: Int) -> [Run] {
    var out: [Run] = []
    var x = 0
    while x < px.width {
        let color = px.rgb(x, y)
        var end = x + 1
        while end < px.width && distance(px.rgb(end, y), color) <= 18 { end += 1 }
        out.append(Run(start: x, end: end, color: color))
        x = end
    }
    return out
}

struct Bar {
    var left: Int
    var right: Int
    var top: Int
    var bottom: Int  // exclusive
    var fill: Int
    var split: Int  // x where the fill ends
    var thickness: Int { bottom - top }
    var width: Int { right - left }
}

/// Finds a horizontal bar: a long, uniform "track" run with a differently colored "fill" run
/// directly to its left, repeated over a few consecutive rows. Returns the best candidate.
func findBar(in px: Pixels) -> Bar? {
    let minBar = px.width * 40 / 100
    let maxThickness = max(4, px.height / 5)
    var best: Bar?
    var current: Bar?

    /// A bar is framed: the rows just above and below it differ from both its fill and its track,
    /// whereas two-tone icon art keeps the same colors going past the band.
    func isFramed(_ bar: Bar) -> Bool {
        guard bar.top >= 1, bar.bottom < px.height else { return false }
        let mid = (bar.top + bar.bottom) / 2
        let fillX = (bar.left + bar.split) / 2
        let trackX = (bar.split + bar.right) / 2
        let fillColor = px.rgb(fillX, mid), trackColor = px.rgb(trackX, mid)
        for y in [bar.top - 1, bar.bottom] {
            if distance(px.rgb(fillX, y), fillColor) < 40 || distance(px.rgb(trackX, y), trackColor) < 25 { return false }
        }
        return true
    }

    func flush() {
        if let bar = current, bar.thickness >= max(5, px.height / 20) && bar.thickness <= maxThickness, isFramed(bar) {
            if best == nil || bar.width * bar.thickness > best!.width * best!.thickness { best = bar }
        }
        current = nil
    }

    for y in 0..<px.height {
        var candidate: Bar?
        let rowRuns = runs(in: px, row: y)
        // Keep the widest match: a bar's border or antialiased edge is a short run that can
        // also look like a "fill" next to the track, and would otherwise win by coming first.
        for i in 0..<rowRuns.count {
            let fill = rowRuns[i]
            // A real bar sits inside its icon: there is something on both sides of it.
            guard fill.length >= 2, i > 0 else { continue }
            // Skip an antialiased 1-3px edge between the fill and the track.
            var gap = 0
            for track in rowRuns[(i + 1)...] {
                if track.length >= 3 {
                    // Judge the whole bar (fill + track) so a mostly-full bar still matches.
                    if track.end - fill.start >= minBar, distance(fill.color, track.color) >= 60, track.end < px.width {
                        let match = Bar(left: fill.start, right: track.end, top: y, bottom: y + 1, fill: fill.length + gap / 2, split: fill.end)
                        if candidate == nil || match.width > candidate!.width { candidate = match }
                    }
                    break
                }
                gap += track.length
                if gap > 3 { break }
            }
        }
        if let c = candidate, var cur = current, abs(c.left - cur.left) <= 1, abs(c.right - cur.right) <= 1, abs(c.split - cur.split) <= 1 {
            cur.bottom = y + 1
            cur.fill = max(cur.fill, c.fill)
            cur.split = c.split
            current = cur
        } else {
            flush()
            current = candidate
        }
    }
    flush()
    return best
}

func loadPixels(_ path: String) -> Pixels? {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return nil }
    let w = image.width, h = image.height
    var data = [UInt8](repeating: 0, count: w * h * 4)
    let drawn = data.withUnsafeMutableBytes { buf -> Bool in
        guard let ctx = CGContext(
            data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return false }
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        return true
    }
    return drawn ? Pixels(width: w, height: h, data: data) : nil
}

/// The on-screen frame (points) of the app's Dock tile, found through the Dock's accessibility tree.
func dockTileFrame(for app: NSRunningApplication) -> CGRect? {
    guard let dock = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dock").first else {
        return nil
    }
    let name = app.localizedName
    let bundlePath = app.bundleURL?.standardizedFileURL.path
    var found: CGRect?

    func visit(_ el: AXUIElement, depth: Int) {
        if found != nil || depth > 6 { return }
        if string(el, kAXSubroleAttribute) == "AXApplicationDockItem" {
            let urlMatch = (attr(el, "AXURL") as? URL)?.standardizedFileURL.path == bundlePath
            if urlMatch || string(el, kAXTitleAttribute) == name,
               let posValue = attr(el, kAXPositionAttribute), let sizeValue = attr(el, kAXSizeAttribute) {
                var p = CGPoint.zero, s = CGSize.zero
                AXValueGetValue(posValue as! AXValue, .cgPoint, &p)
                AXValueGetValue(sizeValue as! AXValue, .cgSize, &s)
                found = CGRect(origin: p, size: s)
            }
            return
        }
        for child in (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? [] { visit(child, depth: depth + 1) }
    }
    visit(AXUIElementCreateApplication(dock.processIdentifier), depth: 0)
    return found
}

/// Reads the progress bar drawn on the app's Dock icon, as one `progress` entry (0-100) or nil if none is showing.
func dockProgress(for app: NSRunningApplication) -> [String: Any]? {
    guard CGPreflightScreenCaptureAccess() else {
        fail("screen_recording_denied", "Screen Recording permission is not granted to Watcher.")
    }
    // Failing to look is an error, not "no bar": otherwise a sleeping display would read as a finished task.
    guard let frame = dockTileFrame(for: app) else {
        fail("dock_tile_not_found", "Could not find \(app.localizedName ?? "the app")'s Dock icon.")
    }
    let path = NSTemporaryDirectory() + "watcher-dock-\(getpid()).png"
    defer { try? FileManager.default.removeItem(atPath: path) }
    let rect = "\(Int(frame.minX.rounded())),\(Int(frame.minY.rounded())),\(Int(frame.width.rounded())),\(Int(frame.height.rounded()))"
    let capture = Process()
    capture.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    capture.arguments = ["-x", "-R", rect, path]
    do { try capture.run() } catch { fail("capture_failed", "Could not run screencapture: \(error.localizedDescription)") }
    capture.waitUntilExit()
    guard capture.terminationStatus == 0, let px = loadPixels(path) else {
        fail("capture_failed", "Could not capture the Dock icon (is the display asleep or locked?).")
    }
    guard let bar = findBar(in: px) else { return nil }
    let pct = 100.0 * Double(bar.fill) / Double(bar.width)
    return ["value": pct.rounded(), "min": 0, "max": 100, "title": "Dock icon", "source": "dock"]
}

func requireTrust() {
    if !AXIsProcessTrusted() {
        fail("accessibility_denied", "Accessibility permission is not granted to Watcher.")
    }
}

func progress(bundleID: String, windowTitle: String?, dock: Bool) -> Never {
    requireTrust()
    guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first else {
        emit(["running": false, "windows": 0, "progress": [[String: Any]]()])
    }
    let root = AXUIElementCreateApplication(app.processIdentifier)
    let allWindows = (attr(root, kAXWindowsAttribute) as? [AXUIElement]) ?? []
    let needle = windowTitle?.lowercased()
    let windows = allWindows.filter {
        guard let needle else { return true }
        return (string($0, kAXTitleAttribute) ?? "").lowercased().contains(needle)
    }
    var found: [[String: Any]] = []
    var budget = maxNodes
    for window in windows {
        collectProgress(window, depth: 0, budget: &budget, into: &found)
    }
    if found.isEmpty, dock, let entry = dockProgress(for: app) { found.append(entry) }
    emit(["running": true, "windows": windows.count, "progress": found])
}

func listApps() -> Never {
    let apps = NSWorkspace.shared.runningApplications
        .filter { $0.activationPolicy == .regular }
        .compactMap { app -> [String: Any]? in
            guard let id = app.bundleIdentifier else { return nil }
            return ["bundle_id": id, "name": app.localizedName ?? id]
        }
        .sorted { ($0["name"] as? String ?? "") < ($1["name"] as? String ?? "") }
    emit(["apps": apps])
}

func findElement(
    under roots: [AXUIElement],
    maxDepth: Int = 40,
    maxNodes: Int = 5000,
    where matches: (AXUIElement) -> Bool
) -> AXUIElement? {
    var budget = maxNodes
    func visit(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        budget -= 1
        if budget < 0 || depth > maxDepth { return nil }
        if matches(el) { return el }
        for child in (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? [] {
            if let found = visit(child, depth + 1) { return found }
        }
        return nil
    }
    for root in roots {
        if let found = visit(root, 0) { return found }
    }
    return nil
}

func copilotWindows(_ app: NSRunningApplication) -> [AXUIElement] {
    let root = AXUIElementCreateApplication(app.processIdentifier)
    return (attr(root, kAXWindowsAttribute) as? [AXUIElement]) ?? []
}

func pause(_ seconds: TimeInterval) {
    Thread.sleep(forTimeInterval: seconds)
}

func abortNudge(_ code: String, _ message: String, restoring app: NSRunningApplication?) -> Never {
    app?.activate(options: [.activateIgnoringOtherApps])
    fail(code, message)
}

func pressKey(_ keyCode: CGKeyCode, flags: CGEventFlags = []) {
    let source = CGEventSource(stateID: .hidSystemState)
    guard let down = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false) else {
        return
    }
    down.flags = flags
    up.flags = flags
    down.post(tap: .cghidEventTap)
    up.post(tap: .cghidEventTap)
}

func nudge(sessionURL: String, message: String, expectedTitle: String?) -> Never {
    requireTrust()
    guard message.count <= 16_000 else {
        fail("message_too_long", "Copilot messages may not exceed 16000 characters.")
    }
    guard let url = URL(string: sessionURL), url.scheme == "ghapp" else {
        fail("invalid_session_url", "The Copilot session URL is invalid.")
    }
    let priorApp = NSWorkspace.shared.frontmostApplication
    guard NSWorkspace.shared.open(url) else {
        fail("open_failed", "Could not open the Copilot session.")
    }

    var copilot: NSRunningApplication?
    let openDeadline = Date().addingTimeInterval(12)
    while Date() < openDeadline {
        if let app = NSRunningApplication.runningApplications(
            withBundleIdentifier: "com.github.githubapp"
        ).first {
            let windows = copilotWindows(app)
            let expectedViewReady = expectedTitle.map { title in
                findElement(under: windows, where: {
                    string($0, kAXRoleAttribute) == "AXHeading"
                        && string($0, kAXTitleAttribute) == "Session: \(title)"
                }) != nil
            } ?? true
            if !windows.isEmpty, expectedViewReady {
                copilot = app
                break
            }
        }
        pause(0.25)
    }
    guard let app = copilot else {
        abortNudge("session_not_ready", "Copilot did not open the requested session in time.", restoring: priorApp)
    }
    _ = app.activate(options: [.activateIgnoringOtherApps])
    pause(0.4)

    let composer: AXUIElement
    let deadline = Date().addingTimeInterval(4)
    var found: AXUIElement?
    while Date() < deadline {
        found = findElement(under: copilotWindows(app), where: {
            string($0, kAXRoleAttribute) == "AXTextArea"
                && string($0, kAXTitleAttribute) == "Message"
        })
        if found != nil { break }
        pause(0.2)
    }
    guard let input = found else {
        abortNudge("composer_not_found", "The Copilot message composer is not available.", restoring: priorApp)
    }
    composer = input
    if bool(composer, kAXEnabledAttribute) == false {
        abortNudge("composer_disabled", "The Copilot message composer is disabled.", restoring: priorApp)
    }
    let existingDraft = string(composer, kAXValueAttribute)?
        .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    if !existingDraft.isEmpty, existingDraft != message {
        abortNudge(
            "composer_not_empty",
            "The Copilot message composer already contains different unsent text.",
            restoring: priorApp
        )
    }

    _ = AXUIElementSetAttributeValue(composer, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    let focusDeadline = Date().addingTimeInterval(2)
    while bool(composer, kAXFocusedAttribute) != true, Date() < focusDeadline {
        pause(0.1)
    }
    guard bool(composer, kAXFocusedAttribute) == true else {
        abortNudge("focus_failed", "Could not focus the Copilot message composer.", restoring: priorApp)
    }
    if existingDraft.isEmpty {
        let pasteboard = NSPasteboard.general
        let previousClipboard = pasteboard.string(forType: .string)
        pasteboard.clearContents()
        guard pasteboard.setString(message, forType: .string) else {
            abortNudge("input_failed", "Could not prepare the nudge for Copilot.", restoring: priorApp)
        }
        pressKey(9, flags: .maskCommand)  // Cmd+V
        pause(0.3)
        if let previousClipboard {
            pasteboard.clearContents()
            _ = pasteboard.setString(previousClipboard, forType: .string)
        } else {
            pasteboard.clearContents()
        }
    }
    guard string(composer, kAXValueAttribute)?
        .trimmingCharacters(in: .whitespacesAndNewlines) == message else {
        abortNudge("input_failed", "Copilot did not accept the nudge text.", restoring: priorApp)
    }

    guard findElement(under: copilotWindows(app), where: {
        string($0, kAXRoleAttribute) == "AXButton"
            && string($0, kAXTitleAttribute) == "Send message"
            && bool($0, kAXEnabledAttribute) != false
    }) != nil else {
        abortNudge(
            "session_busy",
            "The session does not currently have an enabled Send message button.",
            restoring: priorApp
        )
    }
    pressKey(36)  // Return

    let submittedDeadline = Date().addingTimeInterval(3)
    while Date() < submittedDeadline {
        if string(composer, kAXValueAttribute)?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? false {
            priorApp?.activate(options: [.activateIgnoringOtherApps])
            emit(["sent": true, "session_url": sessionURL])
        }
        pause(0.15)
    }
    abortNudge(
        "submit_unconfirmed",
        "Copilot did not clear the composer after the nudge was submitted.",
        restoring: priorApp
    )
}

let args = Array(CommandLine.arguments.dropFirst())
switch args.first {
case "progress":
    guard args.count >= 2 else { fail("usage", "progress <bundle-id> [--window-title <text>] [--dock]") }
    var title: String?
    if let i = args.firstIndex(of: "--window-title"), i + 1 < args.count { title = args[i + 1] }
    progress(bundleID: args[1], windowTitle: title, dock: args.contains("--dock"))
case "apps":
    listApps()
case "nudge":
    guard args.count >= 3 else {
        fail("usage", "nudge <ghapp-session-url> <message> [--expect-title <title>]")
    }
    var title: String?
    if let i = args.firstIndex(of: "--expect-title"), i + 1 < args.count { title = args[i + 1] }
    nudge(sessionURL: args[1], message: args[2], expectedTitle: title)
default:
    fail(
        "usage",
        "usage: watcher-ax progress <bundle-id> [--window-title <text>] [--dock] | "
            + "nudge <ghapp-session-url> <message> [--expect-title <title>] | apps"
    )
}

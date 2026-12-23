// eyes: resident helper that streams a window, reads its accessibility tree and presses controls in the background.
//
// Built on first use by helper.py (swiftc) and driven over pipes. It has no policy of its own: which windows may be
// watched or pressed is decided in desktop.py. It exits when stdin closes, so it cannot outlive its parent.
//
// stdin : one JSON object per line, {"id": n, "op": "...", ...}
// stdout: messages [u8 kind][u32le length][payload]
//   'J'  JSON: {"id": n, ...} is a reply, {"event": "..."} is unsolicited
//   'T'  a frame arrived: u32 gen, u32 seq, u64 uptime_ns, u32 delta, then a 160x100 grey thumbnail
//        (delta = thumbnail pixels that differ from the previous frame)
//   'I'  image reply: u32 id, u32 gen, u32 seq, u64 uptime_ns, u32 delta, 160x100 thumbnail, JPEG
import AppKit
import ApplicationServices
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers
import Vision

// Window number of an AX window. Undocumented but long stable (used by every macOS window manager); if it ever
// disappears the linker fails, helper.py reports it and the caller falls back to cua-driver.
@_silgen_name("_AXUIElementGetWindow")
func _AXUIElementGetWindow(_ e: AXUIElement, _ id: UnsafeMutablePointer<CGWindowID>) -> AXError

let TW = 160, TH = 100

// ------------------------------------------------------------------ output
let outLock = NSLock()
func emit(_ kind: Character, _ payload: Data) {
    var m = Data(capacity: payload.count + 5)
    m.append(kind.asciiValue!)
    withUnsafeBytes(of: UInt32(payload.count).littleEndian) { m.append(contentsOf: $0) }
    m.append(payload)
    outLock.lock(); defer { outLock.unlock() }
    m.withUnsafeBytes { p in
        var off = 0
        while off < p.count {
            let n = write(1, p.baseAddress! + off, p.count - off)
            if n <= 0 { exit(0) }
            off += n
        }
    }
}
func reply(_ id: Int, _ d: [String: Any]) {
    var d = d; d["id"] = id
    emit("J", (try? JSONSerialization.data(withJSONObject: d)) ?? Data("{\"id\":\(id),\"error\":\"encode\"}".utf8))
}
extension Data {
    mutating func le<T: FixedWidthInteger>(_ v: T) { Swift.withUnsafeBytes(of: v.littleEndian) { append(contentsOf: $0) } }
}

// ------------------------------------------------------------------ video stream
struct Shot { var buf: CVPixelBuffer; var gen: UInt32; var seq: UInt32; var t: UInt64; var delta: UInt32; var thumb: [UInt8] }

final class Eyes: NSObject, SCStreamOutput, SCStreamDelegate, @unchecked Sendable {
    let q = DispatchQueue(label: "frames", qos: .userInteractive)
    let lock = NSLock()
    var stream: SCStream?
    var gen: UInt32 = 0, seq: UInt32 = 0
    var last: Shot?
    var known: [CGWindowID: SCWindow] = [:]
    var display: SCDisplay?

    func watch(ids: [CGWindowID], rect: CGRect, fps: Int32) async throws -> [String: Any] {
        if display == nil || ids.contains(where: { known[$0] == nil }) {
            let c = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            known = Dictionary(c.windows.map { ($0.windowID, $0) }, uniquingKeysWith: { a, _ in a })
            display = c.displays.first { $0.displayID == CGMainDisplayID() } ?? c.displays.first
        }
        guard let display else { throw NSError(domain: "eyes", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display"]) }
        let wins = ids.compactMap { known[$0] }
        guard wins.count == ids.count else { throw NSError(domain: "eyes", code: 2, userInfo: [NSLocalizedDescriptionKey: "window gone"]) }
        await stop()
        // Only the listed windows are composited: whatever covers them on screen is never captured.
        let filter = SCContentFilter(display: display, including: wins)
        let k = CGFloat(filter.pointPixelScale)
        let cfg = SCStreamConfiguration()
        cfg.sourceRect = rect.offsetBy(dx: -display.frame.minX, dy: -display.frame.minY)
        cfg.width = max(2, Int((rect.width * k).rounded())); cfg.height = max(2, Int((rect.height * k).rounded()))
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: fps)
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.showsCursor = false
        cfg.queueDepth = 4
        let s = SCStream(filter: filter, configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: q)
        let g: UInt32 = lock.withLock { gen += 1; last = nil; stream = s; return gen }
        try await s.startCapture()
        return ["ok": true, "gen": Int(g), "w": cfg.width, "h": cfg.height]
    }

    func stop() async {
        let s: SCStream? = lock.withLock { let s = stream; stream = nil; last = nil; return s }
        if let s { try? await s.stopCapture() }
    }

    func stream(_ s: SCStream, didStopWithError e: Error) {
        let mine = lock.withLock { () -> Bool in if stream === s { stream = nil; last = nil; return true }; return false }
        let byUser = (e as? SCStreamError)?.code == .userStopped       // "Stop Sharing" in the menu bar
        if mine { emit("J", Data("{\"event\":\"stream_stopped\",\"by_user\":\(byUser)}".utf8)) }
    }

    func stream(_ s: SCStream, didOutputSampleBuffer b: CMSampleBuffer, of t: SCStreamOutputType) {
        let now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW)
        guard t == .screen, let at = (CMSampleBufferGetSampleAttachmentsArray(b, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let raw = at[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete, let pb = b.imageBuffer else { return }
        let th = thumb(pb)
        lock.lock()
        guard s === stream else { lock.unlock(); return }
        var delta = UInt32(TW * TH)
        if let l = last { delta = 0; for i in 0..<th.count where abs(Int(th[i]) - Int(l.thumb[i])) > 24 { delta += 1 } }
        seq &+= 1
        let shot = Shot(buf: pb, gen: gen, seq: seq, t: now, delta: delta, thumb: th)
        last = shot
        lock.unlock()
        var d = Data(capacity: 24 + th.count)
        d.le(shot.gen); d.le(shot.seq); d.le(shot.t); d.le(shot.delta); d.append(contentsOf: th)
        emit("T", d)
    }

    /// Grey thumbnail: mean of a few samples per cell. Cheap enough to run on every frame.
    func thumb(_ pb: CVPixelBuffer) -> [UInt8] {
        CVPixelBufferLockBaseAddress(pb, .readOnly); defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        let w = CVPixelBufferGetWidth(pb), h = CVPixelBufferGetHeight(pb), stride = CVPixelBufferGetBytesPerRow(pb)
        let p = CVPixelBufferGetBaseAddress(pb)!.assumingMemoryBound(to: UInt8.self)
        var out = [UInt8](repeating: 0, count: TW * TH)
        let nx = max(1, min(6, w / TW)), ny = max(1, min(6, h / TH))
        for ty in 0..<TH {
            for tx in 0..<TW {
                var sum = 0
                for j in 0..<ny {
                    let row = p + min(h - 1, (ty * h + j * h / ny) / TH) * stride
                    for i in 0..<nx {
                        let q = row + min(w - 1, (tx * w + i * w / nx) / TW) * 4
                        sum += Int(q[0]) * 29 + Int(q[1]) * 150 + Int(q[2]) * 77
                    }
                }
                out[ty * TW + tx] = UInt8((sum / (nx * ny)) >> 8)
            }
        }
        return out
    }

    /// Latest frame, cropped (stream pixels) and scaled, as JPEG.
    func grab(_ id: Int, out: (Int, Int)?, crop: CGRect?, quality: Double) {
        guard let s = lock.withLock({ last }) else { return reply(id, ["ok": false, "error": "no frame yet"]) }
        CVPixelBufferLockBaseAddress(s.buf, .readOnly); defer { CVPixelBufferUnlockBaseAddress(s.buf, .readOnly) }
        let w = CVPixelBufferGetWidth(s.buf), h = CVPixelBufferGetHeight(s.buf)
        let cs = CGColorSpace(name: CGColorSpace.sRGB)!
        let info = CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue
        guard let src = CGContext(data: CVPixelBufferGetBaseAddress(s.buf), width: w, height: h, bitsPerComponent: 8,
                                  bytesPerRow: CVPixelBufferGetBytesPerRow(s.buf), space: cs, bitmapInfo: info),
              var img = src.makeImage() else { return reply(id, ["ok": false, "error": "image"]) }
        if let crop, let c = img.cropping(to: crop) { img = c }
        if let (ow, oh) = out, ow != img.width || oh != img.height,
           let ctx = CGContext(data: nil, width: ow, height: oh, bitsPerComponent: 8, bytesPerRow: 0, space: cs, bitmapInfo: info) {
            ctx.interpolationQuality = .high
            ctx.draw(img, in: CGRect(x: 0, y: 0, width: ow, height: oh))
            if let i = ctx.makeImage() { img = i }
        }
        let jpg = NSMutableData()
        guard let dst = CGImageDestinationCreateWithData(jpg, UTType.jpeg.identifier as CFString, 1, nil) else { return reply(id, ["ok": false, "error": "jpeg"]) }
        CGImageDestinationAddImage(dst, img, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        CGImageDestinationFinalize(dst)
        var d = Data(capacity: 28 + s.thumb.count + jpg.length)
        d.le(UInt32(id)); d.le(s.gen); d.le(s.seq); d.le(s.t); d.le(s.delta); d.append(contentsOf: s.thumb); d.append(jpg as Data)
        emit("I", d)
    }
}

// ------------------------------------------------------------------ text in the picture
func textRequest() -> VNRecognizeTextRequest {
    let r = VNRecognizeTextRequest()
    r.recognitionLevel = .accurate
    r.recognitionLanguages = ["zh-Hans", "en-US"]
    r.usesLanguageCorrection = false
    return r
}
/// macOS prepares the recogniser when a program first uses it: 40 s once, 0.3 s from then on. Done in the background, a
/// little after the start so that it does not slow down the first look; until then there is no picture text.
let reading = DispatchQueue(label: "text", qos: .userInitiated)
nonisolated(unsafe) var canRead = false
func prepareText() {
    DispatchQueue.global(qos: .background).asyncAfter(deadline: .now() + 6) {
        // one program at a time: several at once slow the Mac down so much that screen capture stalls
        let turn = open(NSTemporaryDirectory() + "skydive-lite-text.lock", O_CREAT | O_RDWR, 0o600)
        if turn >= 0 { flock(turn, LOCK_EX) }
        defer { if turn >= 0 { close(turn) } }
        guard let c = CGContext(data: nil, width: 320, height: 80, bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return }
        c.setFillColor(.white); c.fill(CGRect(x: 0, y: 0, width: 320, height: 80))
        NSGraphicsContext.current = NSGraphicsContext(cgContext: c, flipped: false)
        ("确定 OK" as NSString).draw(at: CGPoint(x: 20, y: 20), withAttributes: [.font: NSFont.systemFont(ofSize: 32)])
        if let i = c.makeImage(), (try? VNImageRequestHandler(cgImage: i).perform([textRequest()])) != nil { canRead = true }
    }
}
/// Text of the latest frame with its boxes in stream pixels (on this Mac, Vision framework).
func readText(_ id: Int) {
    guard canRead else { return reply(id, ["ok": false, "error": "not ready"]) }
    guard let s = eyes.lock.withLock({ eyes.last }) else { return reply(id, ["ok": false, "error": "no frame yet"]) }
    let t0 = Date(), w = Double(CVPixelBufferGetWidth(s.buf)), h = Double(CVPixelBufferGetHeight(s.buf))
    let r = textRequest()
    do { try VNImageRequestHandler(cvPixelBuffer: s.buf).perform([r]) } catch { return reply(id, ["ok": false, "error": error.localizedDescription]) }
    let out: [[String: Any]] = (r.results ?? []).compactMap { o in
        guard let c = o.topCandidates(1).first, c.confidence >= 0.3 else { return nil }
        let b = o.boundingBox
        return ["text": c.string, "box": [b.minX * w, (1 - b.maxY) * h, b.width * w, b.height * h]]
    }
    reply(id, ["ok": true, "lines": out, "ms": Date().timeIntervalSince(t0) * 1000])
}

// ------------------------------------------------------------------ accessibility
var lists: [(gen: Int, els: [AXUIElement])] = []      // the last few element lists; tokens are "e<gen>:<index>"
var listGen = 0
var awakened: Set<pid_t> = []
/// The three buttons of every title bar have no names of their own.
let titleButtons = ["AXCloseButton": "关闭窗口", "AXMinimizeButton": "最小化窗口", "AXZoomButton": "缩放窗口", "AXFullScreenButton": "全屏"]
let attrs = ["AXRole", "AXDescription", "AXTitle", "AXValue", "AXPosition", "AXSize", "AXEnabled", "AXChildren", "AXSubrole"]

let named: Set<String> = ["AXButton", "AXTextField", "AXTextArea", "AXCheckBox", "AXPopUpButton", "AXMenuButton", "AXRadioButton", "AXComboBox", "AXImage"]

func get(_ e: AXUIElement, _ a: [String]) -> [AnyObject?] {
    var v: CFArray?
    guard AXUIElementCopyMultipleAttributeValues(e, a as CFArray, [], &v) == .success, let r = v as? [AnyObject] else { return a.map { _ in nil } }
    return r.map { CFGetTypeID($0) == AXValueGetTypeID() && AXValueGetType($0 as! AXValue) == .axError ? nil : $0 }
}
func one(_ e: AXUIElement, _ a: String) -> AnyObject? { var v: CFTypeRef?; return AXUIElementCopyAttributeValue(e, a as CFString, &v) == .success ? v : nil }
func windowID(_ e: AXUIElement) -> CGWindowID { var i: CGWindowID = 0; return _AXUIElementGetWindow(e, &i) == .success ? i : 0 }
func text(_ v: AnyObject?) -> String {
    if let s = v as? String { return s }
    if let n = v as? NSNumber { return n.stringValue }
    if let a = v as? NSAttributedString { return a.string }
    return ""
}

/// Chromium browsers and Electron apps expose page content only after being asked. Returns true if we just asked.
var chromium: [pid_t: AXUIElement] = [:]      // browsers whose accessibility mode we switched on
func wake(_ app: AXUIElement, _ pid: pid_t) -> Bool {
    if AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue) == .success { return true }   // Electron
    let b = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier ?? ""
    guard ["com.google.Chrome", "org.chromium.", "com.microsoft.edgemac", "com.brave.Browser", "com.vivaldi.", "com.operasoftware.", "company.thebrowser."].contains(where: b.hasPrefix),
          (one(app, "AXEnhancedUserInterface") as? Bool) != true else { return false }
    AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)     // Chrome obeys but may report an error
    chromium[pid] = app
    return true
}
func leave() -> Never {
    for (_, app) in chromium { AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface" as CFString, kCFBooleanFalse) }
    exit(0)
}

func frame(_ e: AXUIElement) -> CGRect? {
    guard let a = one(e, "AXPosition"), let b = one(e, "AXSize") else { return nil }
    var p = CGPoint.zero, s = CGSize.zero
    AXValueGetValue(a as! AXValue, .cgPoint, &p); AXValueGetValue(b as! AXValue, .cgSize, &s)
    return CGRect(origin: p, size: s)
}
func list(_ id: Int, pid: pid_t, window: CGWindowID, clip: CGRect, limit: Int, budget: Double) {
    let t0 = Date()
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 1.0)
    var root: AXUIElement?
    let windows = one(app, "AXWindows") as? [AXUIElement] ?? []
    for w in windows {
        if windowID(w) == window { root = w; break }
        // a sheet (save dialog etc.) has its own window number but lives inside its parent's tree
        for c in one(w, "AXChildren") as? [AXUIElement] ?? [] where text(one(c, "AXRole")) == "AXSheet" && windowID(c) == window { root = c; break }
        if root != nil { break }
    }
    if root == nil {                       // the app does not tell the number of its windows: the one at the same place
        let same = windows.filter { guard let f = frame($0) else { return false }
            return abs(f.minX - clip.minX) < 2 && abs(f.minY - clip.minY) < 2 && abs(f.width - clip.width) < 2 && abs(f.height - clip.height) < 2 }
        if same.count == 1 { root = same[0] }
    }
    guard let root else { return reply(id, ["ok": false, "error": "no accessibility window (\(windows.count) others)"]) }
    let first = awakened.insert(pid).inserted, waking = first && wake(app, pid)
    var els: [AXUIElement] = [], out: [[String: Any]] = [], visited = 0, cut = false, page = false
    var t1 = t0
    func fin(_ x: CGFloat) -> CGFloat { x.isFinite ? x : 0 }
    func walk(_ e: AXUIElement, _ depth: Int, _ clip: CGRect) {
        if out.count >= limit || visited >= 6000 || Date().timeIntervalSince(t1) > budget { cut = true; return }
        visited += 1
        let v = get(e, attrs)
        var p = CGPoint.zero, s = CGSize.zero
        if let x = v[4] { AXValueGetValue(x as! AXValue, .cgPoint, &p) }
        if let x = v[5] { AXValueGetValue(x as! AXValue, .cgSize, &s) }
        p = CGPoint(x: fin(p.x), y: fin(p.y)); s = CGSize(width: fin(s.width), height: fin(s.height))
        let role = v[0] as? String ?? "", f = CGRect(origin: p, size: s)
        if role == "AXWebArea", !((v[7] as? [AXUIElement]) ?? []).isEmpty { page = true }
        // scrolled-out rows and page parts: skip the whole subtree (this is what keeps long pages fast)
        // (Chrome reports scrolled-out nodes as 1 pixel slivers on the edge of the page)
        if s.width > 0, s.height > 0, !f.intersects(clip) || s.width < 2 || s.height < 2 { return }
        let secure = v[8] as? String == "AXSecureTextField"
        var label = text(v[1])
        if label.isEmpty, let what = v[8] as? String, let n = titleButtons[what] { label = n }
        if label.isEmpty, text(v[2]).isEmpty, s.width > 0, named.contains(role) {
            let x = get(e, ["AXPlaceholderValue", "AXHelp"]); label = x.lazy.map(text).first { !$0.isEmpty } ?? ""
        }
        out.append(["role": secure ? "AXSecureTextField" : role, "label": label, "title": text(v[2]), "value": secure ? "•" : text(v[3]),
                    "enabled": (v[6] as? Bool) ?? true, "frame": ["x": p.x, "y": p.y, "w": s.width, "h": s.height],
                    "element_token": "e\(listGen):\(els.count)"])
        els.append(e)
        if depth < 60 { for c in (v[7] as? [AXUIElement]) ?? [] { walk(c, depth + 1, clip) } }
    }
    listGen += 1
    walk(root, 0, clip)
    // First contact: web content (Chromium, Electron, WebKit) builds its tree only now and delivers it in pieces.
    // Wait until two reads agree; a thin tree gets a little longer, an expected page (waking) up to 2 s.
    var before = -1
    while first, out.count != before || (waking ? !page : out.count < 20 && Date().timeIntervalSince(t0) < 0.6), Date().timeIntervalSince(t0) < 2.0 {
        before = out.count
        usleep(150_000); els = []; out = []; visited = 0; cut = false; t1 = Date()
        walk(root, 0, clip)
    }
    // open menus: the menu bar (always listed, like cua-driver does) and context menus hang off the application
    let everywhere = CGRect(x: -1e5, y: -1e5, width: 2e5, height: 2e5)
    var menus: [String] = []
    for item in menuBar(app) {
        menus.append(text(one(item, "AXTitle")))
        if (one(item, "AXSelected") as? Bool) == true { walk(item, 0, everywhere) }
    }
    for c in one(app, "AXChildren") as? [AXUIElement] ?? [] where text(one(c, "AXRole")) == "AXMenu" { walk(c, 0, everywhere) }
    lists.append((listGen, els)); if lists.count > 4 { lists.removeFirst() }
    reply(id, ["ok": true, "elements": out, "menus": menus.filter { !$0.isEmpty }, "truncated": cut, "ms": Date().timeIntervalSince(t0) * 1000])
}

/// The menus of an app, without the Apple menu (shut down, log out, ... are nobody's business here).
func menuBar(_ app: AXUIElement) -> [AXUIElement] {
    guard let bar = one(app, "AXMenuBar"), CFGetTypeID(bar) == AXUIElementGetTypeID() else { return [] }
    return Array((one(bar as! AXUIElement, "AXChildren") as? [AXUIElement] ?? []).dropFirst())
}
/// Choose an item of the menu bar by its path. The menu does not have to be open for that. But apps bring their items up
/// to date ("Make Plain Text" / "Make Rich Text", greyed out or not) only when a menu opens: before saying no, open it.
func menu(_ id: Int, pid: pid_t, path: [String]) {
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 1.0)
    let front = NSRunningApplication(processIdentifier: pid)?.isActive == true
    func plain(_ s: String) -> String { s.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: " .…:：")) }
    func inside(_ e: AXUIElement) -> [AXUIElement] { (one(e, "AXChildren") as? [AXUIElement] ?? []).flatMap { one($0, "AXChildren") as? [AXUIElement] ?? [] } }
    func names(_ l: [AXUIElement]) -> [String] { l.map { text(one($0, "AXTitle")) } }
    func find() -> (item: AXUIElement?, no: [String: Any]) {
        var here = menuBar(app), found: AXUIElement?
        for (n, want) in path.enumerated() {
            let all = names(here), w = plain(want)
            var hits = all.indices.filter { plain(all[$0]) == w }
            if hits.isEmpty, !w.isEmpty { hits = all.indices.filter { plain(all[$0]).hasPrefix(w) } }
            guard let i = hits.first, hits.count == 1 || plain(all[i]) == w else { return (nil, ["result": "missing", "at": n, "items": all.filter { !$0.isEmpty }]) }
            found = here[i]
            here = inside(here[i])
        }
        guard let item = found else { return (nil, ["result": "missing", "at": 0, "items": names(here)]) }
        if !here.isEmpty || path.count < 2 { return (nil, ["result": "missing", "at": path.count, "items": names(here).filter { !$0.isEmpty }]) }     // a menu, not a command
        return (one(item, "AXEnabled") as? Bool) == false ? (nil, ["result": "disabled"]) : (item, [:])
    }
    var r = find(), opened: AXUIElement?
    if r.item == nil, front, path.count > 1, (r.no["at"] as? Int ?? 1) > 0,
       let bar = menuBar(app).first(where: { plain(text(one($0, "AXTitle"))) == plain(path[0]) }) {
        AXUIElementSetMessagingTimeout(bar, 0.3)                   // it answers only after the menu has closed
        AXUIElementPerformAction(bar, kAXPressAction as CFString)
        usleep(200_000)
        opened = (one(bar, "AXChildren") as? [AXUIElement])?.first
        r = find()
    }
    guard let item = r.item else {
        if let opened { AXUIElementPerformAction(opened, kAXCancelAction as CFString) }
        return reply(id, r.no.merging(["front": front]) { a, _ in a })
    }
    let e = AXUIElementPerformAction(item, kAXPressAction as CFString)
    reply(id, ["result": e == .success ? "done" : e == .cannotComplete ? "unsure" : "unsupported", "err": Int(e.rawValue)])
}

func listed(_ token: String) -> AXUIElement? {
    let p = token.dropFirst().split(separator: ":").compactMap { Int($0) }
    guard p.count == 2, let l = lists.first(where: { $0.gen == p[0] }), p[1] < l.els.count else { return nil }
    return l.els[p[1]]
}
func name(_ id: Int, token: String) {
    guard let e = listed(token) else { return reply(id, ["name": ""]) }
    AXUIElementSetMessagingTimeout(e, 0.3)
    reply(id, ["name": called(e).name])
}
func called(_ e: AXUIElement) -> (role: String, name: String) {
    let v = get(e, attrs).map(text)
    return v.count > 2 ? (v[0], v[1].isEmpty ? v[2] : v[1]) : ("", "")
}
/// The control at a point of the screen as it is now: the button around the innermost element, if there is one.
func at(_ id: Int, pid: pid_t, x: Double, y: Double) {
    let app = pid > 0 ? AXUIElementCreateApplication(pid) : AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(app, 0.3)
    var hit: AXUIElement?
    guard AXUIElementCopyElementAtPosition(app, Float(x), Float(y), &hit) == .success, var e = hit else { return reply(id, ["role": "", "name": ""]) }
    let inner = called(e), own = inner.name.isEmpty ? text(one(e, "AXValue")) : inner.name
    let buttons: Set<String> = ["AXButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXLink", "AXCheckBox", "AXRadioButton", "AXDockItem"]
    var c = inner
    for _ in 0..<8 where !buttons.contains(c.role) {
        guard let p = one(e, "AXParent"), CFGetTypeID(p) == AXUIElementGetTypeID() else { break }
        e = p as! AXUIElement; c = called(e)
    }
    if buttons.contains(c.role) { return reply(id, ["role": c.role, "name": c.name.isEmpty ? own : c.name]) }
    reply(id, ["role": inner.role, "name": inner.role == "AXSecureTextField" ? "" : own])
}
func focus(_ id: Int) {
    let all = AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(all, 0.3)
    guard let f = one(all, "AXFocusedUIElement"), CFGetTypeID(f) == AXUIElementGetTypeID() else { return reply(id, ["secure": false]) }
    let e = f as! AXUIElement, c = called(e)
    var out: [String: Any] = ["secure": text(one(e, "AXSubrole")) == "AXSecureTextField" || c.role == "AXSecureTextField", "role": c.role, "name": c.name]
    // what Return would press
    if let w = one(e, "AXWindow"), CFGetTypeID(w) == AXUIElementGetTypeID(), let d = one(w as! AXUIElement, "AXDefaultButton"), CFGetTypeID(d) == AXUIElementGetTypeID() {
        out["default"] = called(d as! AXUIElement).name
    }
    if out["secure"] as? Bool != true, let s = one(e, "AXValue") as? String { out["value"] = String(s.suffix(400)) }
    reply(id, out)
}
func press(_ id: Int, token: String) {
    guard let e = listed(token) else { return reply(id, ["result": "gone"]) }
    let t0 = Date()
    AXUIElementSetMessagingTimeout(e, 0.6)
    let r = AXUIElementPerformAction(e, kAXPressAction as CFString)
    let res: String
    switch r {
    case .success: res = "done"
    case .cannotComplete: res = "unsure"          // delivered, no answer in time (typical when it opens a menu)
    case .invalidUIElement: res = "gone"
    default: res = "unsupported"                  // nothing happened: the caller may click instead
    }
    reply(id, ["result": res, "err": Int(r.rawValue), "ms": Date().timeIntervalSince(t0) * 1000])
}

// ------------------------------------------------------------------ commands
signal(SIGPIPE, SIG_IGN)
let nsapp = NSApplication.shared
nsapp.setActivationPolicy(.prohibited)
let eyes = Eyes()

func rect(_ v: Any?) -> CGRect? {
    guard let a = v as? [Double], a.count == 4 else { return nil }
    return CGRect(x: a[0], y: a[1], width: a[2], height: a[3])
}
func handle(_ m: [String: Any]) {
    let id = m["id"] as? Int ?? 0
    switch m["op"] as? String ?? "" {
    case "list":
        list(id, pid: pid_t(m["pid"] as? Int ?? 0), window: CGWindowID(m["window"] as? Int ?? 0),
             clip: rect(m["clip"]) ?? CGRect(x: -1e5, y: -1e5, width: 2e5, height: 2e5), limit: m["limit"] as? Int ?? 1500, budget: m["budget"] as? Double ?? 1.0)
    case "text": reading.async { readText(id) }
    case "name": name(id, token: m["token"] as? String ?? "")
    case "focus": focus(id)
    case "menu": menu(id, pid: pid_t(m["pid"] as? Int ?? 0), path: m["path"] as? [String] ?? [])
    case "at": at(id, pid: pid_t(m["pid"] as? Int ?? 0), x: m["x"] as? Double ?? 0, y: m["y"] as? Double ?? 0)
    case "press": press(id, token: m["token"] as? String ?? "")
    case "grab":
        let o = m["out"] as? [Int]
        eyes.grab(id, out: o.map { ($0[0], $0[1]) }, crop: rect(m["crop"]), quality: m["quality"] as? Double ?? 0.7)
    case "watch":
        let ids = (m["windows"] as? [Int] ?? []).map { CGWindowID($0) }, r = rect(m["rect"]) ?? .zero, fps = Int32(m["fps"] as? Int ?? 30)
        let sem = DispatchSemaphore(value: 0)
        Task.detached {
            do { reply(id, try await eyes.watch(ids: ids, rect: r, fps: fps)) } catch { eyes.known = [:]; reply(id, ["ok": false, "error": error.localizedDescription]) }
            sem.signal()
        }
        if sem.wait(timeout: .now() + 5) == .timedOut { reply(id, ["ok": false, "error": "stream start timed out"]) }
    case "unwatch":
        let sem = DispatchSemaphore(value: 0)
        Task.detached { await eyes.stop(); sem.signal() }
        _ = sem.wait(timeout: .now() + 3); reply(id, ["ok": true])
    default: reply(id, ["error": "unknown op"])
    }
}

NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: nil) { _ in
    emit("J", Data("{\"event\":\"front\"}".utf8))
}
prepareText()
reply(0, ["hello": 1, "ax": AXIsProcessTrusted(), "screen": CGPreflightScreenCaptureAccess()])   // checks only, never prompts
let reader = Thread {
    while let l = readLine() {
        if let m = try? JSONSerialization.jsonObject(with: Data(l.utf8)) as? [String: Any] { autoreleasepool { handle(m) } }
    }
    leave()
}
reader.stackSize = 8 << 20      // the tree walk is recursive
reader.start()
RunLoop.main.run()

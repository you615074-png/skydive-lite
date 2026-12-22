import AppKit
import ScreenCaptureKit
import Vision
import CoreMedia

// Measures: change-on-screen -> frame-callback latency, frames delivered while idle, dirty rects, OCR cost. No pixels are saved.
setbuf(stdout, nil)
let W = 1920, H = 1080
final class Out: NSObject, SCStreamOutput, @unchecked Sendable {
    var frames = 0, complete = 0, idle = 0
    var tFlip: UInt64 = 0, want: UInt8 = 0
    var lat: [Double] = [], dirtyArea: [Double] = []
    var probe = (x: 0, y: 0)
    var last: CVPixelBuffer?
    let lock = NSLock()
    func stream(_ s: SCStream, didOutputSampleBuffer b: CMSampleBuffer, of t: SCStreamOutputType) {
        let now = mach_absolute_time()
        lock.lock(); defer { lock.unlock() }
        frames += 1
        guard let at = (CMSampleBufferGetSampleAttachmentsArray(b, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let raw = at[.status] as? Int, let st = SCFrameStatus(rawValue: raw) else { return }
        if st == .idle { idle += 1 }
        guard st == .complete, let pb = b.imageBuffer else { return }
        complete += 1; last = pb
        if let rs = at[.dirtyRects] as? [Any] {
            var a = 0.0
            for r in rs { if let d = r as! CFDictionary?, let c = CGRect(dictionaryRepresentation: d) { a += c.width * c.height } }
            dirtyArea.append(a / Double(W * H))
        }
        if tFlip != 0 {
            CVPixelBufferLockBaseAddress(pb, .readOnly)
            let p = CVPixelBufferGetBaseAddress(pb)!.assumingMemoryBound(to: UInt8.self)
            let v = p[probe.y * CVPixelBufferGetBytesPerRow(pb) + probe.x * 4 + 1]   // green channel
            CVPixelBufferUnlockBaseAddress(pb, .readOnly)
            if (want > 128) == (v > 128) {
                var tb = mach_timebase_info_data_t(); mach_timebase_info(&tb)
                lat.append(Double(now - tFlip) * Double(tb.numer) / Double(tb.denom) / 1e6); tFlip = 0
            }
        }
    }
}
func pct(_ a: [Double], _ p: Double) -> Double { a.isEmpty ? -1 : a.sorted()[min(a.count - 1, Int(Double(a.count) * p))] }
func cpu() -> Double { var u = rusage(); getrusage(RUSAGE_SELF, &u); return Double(u.ru_utime.tv_sec + u.ru_stime.tv_sec) + Double(u.ru_utime.tv_usec + u.ru_stime.tv_usec) / 1e6 }

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let win = NSPanel(contentRect: NSRect(x: 8, y: 8, width: 60, height: 60), styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
win.level = .floating; win.backgroundColor = .black; win.ignoresMouseEvents = true
win.orderFrontRegardless()

Task { @MainActor in
    do {
        let c = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        let d = c.displays[0]
        print("display", d.width, d.height)
        let cfg = SCStreamConfiguration()
        cfg.width = d.width; cfg.height = d.height
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: 60); cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.queueDepth = 4; cfg.showsCursor = false
        let o = Out(); o.probe = (38, d.height - 38)
        let s = SCStream(filter: SCContentFilter(display: d, excludingWindows: []), configuration: cfg, delegate: nil)
        try s.addStreamOutput(o, type: .screen, sampleHandlerQueue: DispatchQueue(label: "f", qos: .userInteractive))
        let t0 = Date(); try await s.startCapture()
        print(String(format: "start %.0f ms", Date().timeIntervalSince(t0) * 1000))
        let c0 = cpu(), w0 = Date(); o.lock.withLock { o.frames = 0; o.complete = 0; o.idle = 0; o.dirtyArea = [] }
        try await Task.sleep(for: .seconds(5))
        o.lock.withLock { print("passive 5s: callbacks \(o.frames) complete \(o.complete) idle \(o.idle)  dirty p50 \(pct(o.dirtyArea, 0.5)) p90 \(pct(o.dirtyArea, 0.9))") }
        print(String(format: "cpu %.1f%% of one core", (cpu() - c0) / Date().timeIntervalSince(w0) * 100))
        var on = false
        for _ in 0..<60 {
            on.toggle()
            o.lock.withLock { o.want = on ? 255 : 0; o.tFlip = mach_absolute_time() }
            win.backgroundColor = on ? .white : .black; win.display(); CATransaction.flush()
            try await Task.sleep(for: .milliseconds(130 + Int.random(in: 0...40)))
        }
        o.lock.withLock { print(String(format: "change->frame n=%d p50 %.1f ms p90 %.1f ms max %.1f ms", o.lat.count, pct(o.lat, 0.5), pct(o.lat, 0.9), o.lat.max() ?? -1)) }
        if let pb = o.lock.withLock({ o.last }) {
            for (n, lv, w) in [("fast", VNRequestTextRecognitionLevel.fast, 1), ("accurate", .accurate, 1)] {
                var ts: [Double] = []; var k = 0
                for _ in 0..<(4 * w) {
                    let r = VNRecognizeTextRequest(); r.recognitionLevel = lv; r.usesLanguageCorrection = false
                    if lv == .accurate { r.recognitionLanguages = ["zh-Hans", "en-US"] }
                    let t = Date(); try VNImageRequestHandler(cvPixelBuffer: pb).perform([r]); ts.append(Date().timeIntervalSince(t) * 1000); k = r.results?.count ?? 0
                }
                print(String(format: "ocr %@ full screen: %d boxes, first %.0f ms, best %.0f ms", n, k, ts[0], ts.min()!))
            }
        }
        try await s.stopCapture()
    } catch { print("ERR", error) }
    exit(0)
}
app.run()

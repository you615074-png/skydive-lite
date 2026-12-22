import AppKit
import ScreenCaptureKit
import ImageIO
import UniformTypeIdentifiers
import CoreImage
// winstream <windowID>: writes a frame to stdout only when the window changes: [u64 uptime ns][u32 len][jpeg]
_ = NSApplication.shared
let id = CGWindowID(CommandLine.arguments[1])!
final class Out: NSObject, SCStreamOutput, @unchecked Sendable {
    let ctx = CIContext(); var last: [UInt8] = []
    func stream(_ s: SCStream, didOutputSampleBuffer b: CMSampleBuffer, of t: SCStreamOutputType) {
        let now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW)
        guard let at = (CMSampleBufferGetSampleAttachmentsArray(b, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let raw = at[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete, let pb = b.imageBuffer,
              let cg = ctx.createCGImage(CIImage(cvPixelBuffer: pb), from: CGRect(x: 0, y: 0, width: CVPixelBufferGetWidth(pb), height: CVPixelBufferGetHeight(pb))) else { return }
        let d = NSMutableData(); let dst = CGImageDestinationCreateWithData(d, UTType.jpeg.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(dst, cg, [kCGImageDestinationLossyCompressionQuality: 0.85] as CFDictionary); CGImageDestinationFinalize(dst)
        var h = Data(); withUnsafeBytes(of: now.littleEndian) { h.append(contentsOf: $0) }; withUnsafeBytes(of: UInt32(d.length).littleEndian) { h.append(contentsOf: $0) }
        FileHandle.standardOutput.write(h); FileHandle.standardOutput.write(d as Data)
    }
}
let o = Out(); var st: SCStream?
Task {
    let c = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
    guard let w = c.windows.first(where: { $0.windowID == id }) else { exit(2) }
    let cfg = SCStreamConfiguration(); cfg.width = Int(w.frame.width); cfg.height = Int(w.frame.height); cfg.showsCursor = false
    cfg.minimumFrameInterval = CMTime(value: 1, timescale: 30); cfg.ignoreShadowsSingleWindow = true; cfg.pixelFormat = kCVPixelFormatType_32BGRA
    st = SCStream(filter: SCContentFilter(desktopIndependentWindow: w), configuration: cfg, delegate: nil)
    try st!.addStreamOutput(o, type: .screen, sampleHandlerQueue: DispatchQueue(label: "f", qos: .userInteractive)); try await st!.startCapture()
}
signal(SIGPIPE, SIG_DFL); RunLoop.main.run()

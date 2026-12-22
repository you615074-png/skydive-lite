import Speech
import AVFoundation
setbuf(stdout, nil)
// feeds wav files in real time to SpeechTranscriber; prints when the right text first appears relative to end of speech
let sem = DispatchSemaphore(value: 0)
Task.detached {
    do {
        for path in CommandLine.arguments.dropFirst() {
            let tr = SpeechTranscriber(locale: Locale(identifier: "zh_CN"), transcriptionOptions: [], reportingOptions: [.volatileResults, .fastResults], attributeOptions: [])
            let an = SpeechAnalyzer(modules: [tr]); let fmt = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [tr])!
            let f = try AVAudioFile(forReading: URL(fileURLWithPath: path)); let src = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: AVAudioFrameCount(f.length))!; try f.read(into: src)
            let conv = AVAudioConverter(from: f.processingFormat, to: fmt)!; let dst = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(Double(f.length) * fmt.sampleRate / f.processingFormat.sampleRate) + 1024)!
            var given = false; conv.convert(to: dst, error: nil) { _, s in if given { s.pointee = .endOfStream; return nil }; given = true; s.pointee = .haveData; return src }
            // end of speech = last sample above threshold
            var lastLoud = 0; if let c = dst.int16ChannelData?[0] { for i in 0..<Int(dst.frameLength) where abs(Int(c[i])) > 500 { lastLoud = i } }
            if ProcessInfo.processInfo.environment["CTX"] != nil { let ctx = AnalysisContext(); ctx.contextualStrings[.general] = ["点清除","点七","点八","点九","点乘号","点除号","点加号","点减号","点等号","打开计算器","停","退出"]; try await an.setContext(ctx) }
            let (stream, cont) = AsyncStream<AnalyzerInput>.makeStream(); try await an.prepareToAnalyze(in: fmt); try await an.start(inputSequence: stream)
            let t0 = Date(); let eos = Double(lastLoud) / fmt.sampleRate; var log: [(Double, String, Bool)] = []
            let rd = Task { for try await r in tr.results { log.append((Date().timeIntervalSince(t0) - eos, String(r.text.characters), r.isFinal)) } }
            let n = Int(fmt.sampleRate * 0.05); var i = 0; let total = min(Int(dst.frameLength), lastLoud + Int(fmt.sampleRate * 0.2))
            while i < total {
                let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(n))!; b.frameLength = AVAudioFrameCount(n); let p = b.int16ChannelData![0]
                for k in 0..<n { p[k] = i + k < Int(dst.frameLength) ? dst.int16ChannelData![0][i + k] : 0 }
                cont.yield(AnalyzerInput(buffer: b)); i += n
                let due = Double(i) / fmt.sampleRate - Date().timeIntervalSince(t0); if due > 0 { try await Task.sleep(for: .seconds(due)) }
            }
            cont.finish(); try await an.finalizeAndFinishThroughEndOfInput(); try await rd.value
            let fin = log.filter { $0.2 }.map { $0.1 }.joined(); let vol = log.filter { !$0.2 }
            let lastV = vol.last?.1 ?? ""; let first = vol.first { $0.1 == lastV }
            print((path as NSString).lastPathComponent, "final:", fin, String(format: "@%+.0f ms", (log.last { $0.2 }?.0 ?? 9) * 1000), "| last partial:", lastV, String(format: "first seen %+.0f ms vs end of speech", (first?.0 ?? 9) * 1000))
        }
    } catch { print("ERR", error) }
    sem.signal()
}
_ = sem.wait(timeout: .now() + 50)

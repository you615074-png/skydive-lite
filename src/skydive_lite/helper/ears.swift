// ears: resident helper that turns speech into text with the recognisers built into macOS 26+ (on device, offline).
//
// Built on first use by helper/__init__.py (swiftc) and driven over pipes by helper/ears.py. It never opens the
// microphone: the parent sends audio that was already cut into utterances. It exits when stdin closes.
//
// argv  : locale, e.g. zh_CN
// stdin : messages [u8 kind][u32le length][payload]
//   'S'  JSON {"id": n, "words": [...]}: a new utterance starts; words are names that are likely to be said
//   'A'  audio of the current utterance: 16 kHz mono s16le
//   'E'  the utterance is over: transcribe and reply
//   'X'  forget the current utterance
// stdout: one JSON object per line
//   {"id": 0, "ok": true, "engines": [...]} once ready, or {"id": 0, "ok": false, "error": "..."}
//   {"id": n, "speech": [[best, other, ...], ...], "dictation": [...], "ms": n}: per engine a list of consecutive
//   segments, each with its alternatives
import AVFoundation
import Speech

let outLock = NSLock()
func say(_ d: [String: Any]) {
    guard var m = try? JSONSerialization.data(withJSONObject: d) else { return }
    m.append(10)
    outLock.lock(); defer { outLock.unlock() }
    FileHandle.standardOutput.write(m)
}

let locale = Locale(identifier: CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "zh_CN")
let RATE = 16000.0

final class Found: @unchecked Sendable {
    private var segs: [(CMTimeRange, [String])] = []
    private let lock = NSLock()
    func add(_ range: CMTimeRange, _ texts: [String]) {     // dictation repeats its results when it finishes
        lock.lock(); defer { lock.unlock() }
        segs.removeAll { $0.0 == range || $0.0.intersection(range).duration.seconds > 0.02 }
        segs.append((range, texts))
    }
    var all: [[String]] {
        lock.lock(); defer { lock.unlock() }
        return segs.sorted { $0.0.start < $1.0.start }.map { $0.1 }
    }
}

final class Utterance: @unchecked Sendable {
    let id: Int
    private let format: AVAudioFormat
    private let feed: AsyncStream<AnalyzerInput>.Continuation
    private let work: Task<(SpeechAnalyzer, Task<Void, Error>), Error>
    private let speech = Found(), dictation = Found()

    init(id: Int, words: [String], format: AVAudioFormat, engines: Set<String>) {
        self.id = id
        self.format = format
        let (stream, cont) = AsyncStream<AnalyzerInput>.makeStream()
        feed = cont
        let (speech, dictation) = (self.speech, self.dictation)
        work = Task {
            let s = SpeechTranscriber(locale: locale, transcriptionOptions: [],
                                      reportingOptions: [.volatileResults, .fastResults, .alternativeTranscriptions], attributeOptions: [])
            let d = DictationTranscriber(locale: locale, contentHints: [.shortForm], transcriptionOptions: [],
                                         reportingOptions: [.volatileResults, .alternativeTranscriptions], attributeOptions: [])
            var mods: [any SpeechModule] = []
            if engines.contains("speech") { mods.append(s) }
            if engines.contains("dictation") { mods.append(d) }
            let an = SpeechAnalyzer(modules: mods, options: .init(priority: .userInitiated, modelRetention: .processLifetime))
            if !words.isEmpty {
                let c = AnalysisContext()
                c.contextualStrings[.general] = words
                try await an.setContext(c)
            }
            let results = Task {
                try await withThrowingTaskGroup(of: Void.self) { g in
                    if engines.contains("speech") {
                        g.addTask { for try await r in s.results where r.isFinal { speech.add(r.range, r.alternatives.map { String($0.characters) }) } }
                    }
                    if engines.contains("dictation") {
                        g.addTask { for try await r in d.results where r.isFinal { dictation.add(r.range, r.alternatives.map { String($0.characters) }) } }
                    }
                    try await g.waitForAll()
                }
            }
            try await an.start(inputSequence: stream)
            return (an, results)
        }
    }

    func add(_ pcm: Data) {
        let n = pcm.count / 2
        guard n > 0, let b = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n)) else { return }
        b.frameLength = AVAudioFrameCount(n)
        pcm.withUnsafeBytes { p in _ = memcpy(b.int16ChannelData![0], p.baseAddress!, n * 2) }
        feed.yield(AnalyzerInput(buffer: b))
    }

    func finish() async -> [String: Any] {
        let t0 = Date()
        feed.finish()
        var d: [String: Any] = ["id": id]
        do {
            let (an, results) = try await work.value
            try await an.finalizeAndFinishThroughEndOfInput()
            try await results.value
        } catch { d["error"] = "\(error)" }
        d["speech"] = speech.all; d["dictation"] = dictation.all
        d["ms"] = Int(Date().timeIntervalSince(t0) * 1000)
        return d
    }

    func cancel() {
        feed.finish()
        let w = work
        Task { if let (an, results) = try? await w.value { await an.cancelAndFinishNow(); results.cancel() } }
    }
}

func readExactly(_ n: Int) -> Data? {
    var d = Data(capacity: n)
    while d.count < n {
        guard let part = try? FileHandle.standardInput.read(upToCount: n - d.count), !part.isEmpty else { return nil }
        d.append(part)
    }
    return d
}

func fail(_ why: String) -> Never { say(["id": 0, "ok": false, "error": why]); exit(1) }

signal(SIGPIPE, SIG_IGN)
Task.detached {
    var engines: Set<String> = []
    let want = locale.identifier(.bcp47)
    if SpeechTranscriber.isAvailable, await SpeechTranscriber.installedLocales.contains(where: { $0.identifier(.bcp47) == want }) { engines.insert("speech") }
    if await DictationTranscriber.installedLocales.contains(where: { $0.identifier(.bcp47) == want }) { engines.insert("dictation") }
    if engines.isEmpty { fail("系统里没有装 \(locale.identifier) 的听写语言包（系统设置 → 键盘 → 听写 里加上中文后会自动下载）") }
    let mods: [any SpeechModule] = [SpeechTranscriber(locale: locale, preset: .transcription)] as [any SpeechModule]
    let probe: [any SpeechModule] = engines.contains("speech") ? mods : [DictationTranscriber(locale: locale, preset: .shortDictation)]
    guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: probe), format.sampleRate == RATE,
          format.channelCount == 1, format.commonFormat == .pcmFormatInt16 else { fail("系统识别要的声音格式和预期不同") }
    // load the models now, so that the first real sentence is as fast as the others
    let warm = Utterance(id: 0, words: [], format: format, engines: engines)
    warm.add(Data(count: Int(RATE)))
    _ = await warm.finish()
    say(["id": 0, "ok": true, "engines": engines.sorted()])

    var cur: Utterance?
    while let head = readExactly(5), let body = readExactly(Int(head[head.startIndex + 1]) | Int(head[head.startIndex + 2]) << 8
                                                            | Int(head[head.startIndex + 3]) << 16 | Int(head[head.startIndex + 4]) << 24) {
        switch Character(UnicodeScalar(head[head.startIndex])) {
        case "S":
            let m = (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] ?? [:]
            cur?.cancel()
            cur = Utterance(id: m["id"] as? Int ?? 0, words: m["words"] as? [String] ?? [], format: format, engines: engines)
        case "A": cur?.add(body)
        case "E":
            if let u = cur { cur = nil; say(await u.finish()) }
        case "X": cur?.cancel(); cur = nil
        default: break
        }
    }
    exit(0)
}
RunLoop.main.run()

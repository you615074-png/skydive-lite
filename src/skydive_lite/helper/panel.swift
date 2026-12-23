// panel: the visible part of skydive-lite. A capsule to type into (hot key), a menu bar icon, a second pointer that shows
// where the agent acts, and the yes/no question before something risky.
//
// It has no logic of its own: panel.py tells it what to show, it reports what the user typed or pressed. It never takes
// the focus away from the app the user is in (except the settings window) and exits when stdin closes.
//
// stdin : {"ev": "say"|"state"|"step"|"act"|"point"|"ask"|"result"|"setup"|"setup_result"|"flags", ...} one per line
// stdout: {"text": "..."} | {"stop": true} | {"answer": "确定"} | {"voice": bool} | {"speak": bool} | {"setup": {...}} | {"quit": true}
import AVFoundation
import AppKit
import Carbon.HIToolbox
import SwiftUI

let ink = Color(nsColor: NSColor(name: nil) { $0.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? NSColor(white: 0.95, alpha: 1) : NSColor(red: 0.13, green: 0.12, blue: 0.11, alpha: 1) })
let paper = Color(nsColor: NSColor(name: nil) { $0.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? NSColor(red: 0.13, green: 0.125, blue: 0.12, alpha: 1) : NSColor(red: 0.98, green: 0.97, blue: 0.95, alpha: 1) })
let clayNS = NSColor(red: 0.79, green: 0.45, blue: 0.33, alpha: 1)
let clay = Color(nsColor: clayNS)

func send(_ d: [String: Any]) {
    guard var m = try? JSONSerialization.data(withJSONObject: d) else { return }
    m.append(10)
    m.withUnsafeBytes { if write(1, $0.baseAddress!, $0.count) <= 0 { exit(0) } }
}

// ------------------------------------------------------------------ what is shown
enum Mood: String { case idle, listening, thinking, working, asking, done, failed }

struct Step: Identifiable, Equatable { let id: Int; let text: String }

final class Model: ObservableObject {
    @Published var mood = Mood.idle
    @Published var task = ""                // what the user asked for
    @Published var steps: [Step] = []
    @Published var question = ""
    @Published var plan = ""
    @Published var canAgree = true          // yes/no question (else: a free answer)
    @Published var alone = false            // only the question: nobody is there yet to read a line of text
    @Published var yes = "可以"
    @Published var no = "先不要"
    @Published var result = ""
    @Published var typed = ""
    @Published var hint = ""
    @Published var voice = false
    @Published var canVoice = false
    @Published var speak = false
    @Published var focus = 0                // bumped to put the cursor into the field
    var n = 0
    var mayVoice = false                    // recogniser and recorder are installed; the microphone is looked for each time
    var busy: Bool { [.thinking, .working, .asking].contains(mood) }
    static let hints = ["点一下第三条结果", "把音量调小一点", "打开计算器，算 18% 小费", "把这页往下翻", "搜索一下附近的书店", "保存，然后关掉这个窗口", "这个设置在哪里？"]
}
let model = Model()

// ------------------------------------------------------------------ the pointer: logo, companion and cursor
struct Pointer: Shape {
    func path(in r: CGRect) -> Path {
        // a pointer cut from paper: slightly long, soft corners
        let p = [(0.10, 0.04), (0.93, 0.47), (0.55, 0.58), (0.38, 0.96)].map { CGPoint(x: r.minX + $0.0 * r.width, y: r.minY + $0.1 * r.height) }
        var s = Path(); let c = r.width * 0.09
        for i in 0..<4 {
            let a = p[(i + 3) % 4], b = p[i], d = p[(i + 1) % 4]
            func toward(_ q: CGPoint) -> CGPoint { let l = hypot(q.x - b.x, q.y - b.y); return CGPoint(x: b.x + (q.x - b.x) / l * c, y: b.y + (q.y - b.y) / l * c) }
            if i == 0 { s.move(to: toward(a)) } else { s.addLine(to: toward(a)) }
            s.addQuadCurve(to: toward(d), control: b)
        }
        s.closeSubpath(); return s
    }
}

struct Companion: View {
    @ObservedObject var m = model
    var body: some View {
        TimelineView(.animation(minimumInterval: 1 / 30, paused: !(m.mood == .thinking || m.mood == .listening || m.mood == .working))) { t in
            let s = t.date.timeIntervalSinceReferenceDate
            let sway = m.mood == .thinking ? sin(s * 2.2) * 7 : m.mood == .listening ? sin(s * 1.4) * 3 : 0
            Pointer().fill(clay.gradient)
                .frame(width: 21, height: 21)
                .rotationEffect(.degrees(sway + (m.mood == .asking ? -16 : 0)))
                .scaleEffect(m.mood == .working ? 0.94 + 0.04 * sin(s * 5) : 1)
                .overlay(alignment: .topTrailing) {
                    if m.mood == .listening {
                        ForEach(0..<2, id: \.self) { i in
                            Circle().trim(from: 0.80, to: 0.95).stroke(clay.opacity(0.55 + 0.35 * sin(s * 3 - Double(i))), style: .init(lineWidth: 1.6, lineCap: .round))
                                .frame(width: 16 + CGFloat(i) * 9, height: 16 + CGFloat(i) * 9)
                        }
                    }
                }
        }
        .frame(width: 28, height: 28)
        .keyframeAnimator(initialValue: CGSize.zero, trigger: m.mood) { v, o in v.offset(o) } keyframes: { _ in
            KeyframeTrack(\.height) {          // a nod when it worked
                CubicKeyframe(m.mood == .done ? 4 : 0, duration: 0.14); SpringKeyframe(0, duration: 0.45, spring: .bouncy)
            }
            KeyframeTrack(\.width) {           // a small shake of the head when it did not
                CubicKeyframe(m.mood == .failed ? -4 : 0, duration: 0.09); CubicKeyframe(m.mood == .failed ? 4 : 0, duration: 0.12); SpringKeyframe(0, duration: 0.35)
            }
        }
        .accessibilityHidden(true)
    }
}

// ------------------------------------------------------------------ the capsule
/// (@State is a macro in recent SDKs and does not compile with the Command Line Tools alone.)
final class Hover: ObservableObject { @Published var over = false }
struct Quiet: ButtonStyle {
    var strong = false
    @StateObject private var mouse = Hover()
    func makeBody(configuration c: Configuration) -> some View {
        c.label.font(.system(size: 13, weight: strong ? .semibold : .regular))
            .foregroundStyle(strong ? Color.white : ink)
            .padding(.horizontal, 15).padding(.vertical, 7)
            .background(strong ? clay.opacity(mouse.over ? 0.88 : 1) : ink.opacity(mouse.over ? 0.13 : 0.07), in: Capsule())
            .scaleEffect(c.isPressed ? 0.96 : 1).animation(.snappy(duration: 0.16), value: c.isPressed)
            .onHover { mouse.over = $0 }
    }
}
struct Icon: View {
    let name: String, help: String; var on = false; let run: () -> Void
    @StateObject private var mouse = Hover()
    var body: some View {
        Button(action: run) {
            Image(systemName: name).font(.system(size: 13, weight: .medium)).foregroundStyle(on ? clay : ink.opacity(mouse.over ? 0.9 : 0.5))
                .frame(width: 28, height: 28).background(ink.opacity(mouse.over ? 0.08 : 0), in: Circle()).contentShape(Circle())
        }.buttonStyle(.plain).help(help).accessibilityLabel(help).onHover { mouse.over = $0 }
    }
}

struct CapsuleView: View {
    @ObservedObject var m = model
    @FocusState private var typing: Bool
    var open: Bool { !m.task.isEmpty || !m.steps.isEmpty || !m.question.isEmpty || !m.result.isEmpty }
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if open { story.padding(.horizontal, 20).padding(.top, 16).transition(.opacity.combined(with: .move(edge: .bottom))) }
            if m.alone { Color.clear.frame(height: 18) } else { HStack(spacing: 10) {
                Companion()
                TextField("", text: $m.typed, prompt: Text(prompt).foregroundStyle(ink.opacity(0.5))).textFieldStyle(.plain).font(.system(size: 16)).foregroundStyle(ink)
                    .focused($typing).onSubmit(submit).accessibilityLabel("指令")
                if m.busy { Icon(name: "stop.fill", help: "停下（或连按两次 Esc）", on: true) { send(["stop": true]) } }
                else if !m.typed.isEmpty { Icon(name: "arrow.up", help: "开始（回车）", on: true, run: submit) }
                if m.canVoice { Icon(name: m.voice ? "mic.fill" : "mic", help: m.voice ? "别听了" : "听我说话", on: m.voice) { m.voice.toggle(); send(["voice": m.voice]) } }
                Icon(name: "xmark", help: "收起（Esc）") { capsule.hide() }
            }.padding(.leading, 16).padding(.trailing, 10).frame(height: 56) }
        }
        .frame(width: 560)
        .modifier(Glass())
        .padding(24)
        .animation(.smooth(duration: 0.32), value: m.steps).animation(.smooth(duration: 0.32), value: m.task).animation(.smooth(duration: 0.32), value: m.question).animation(.smooth(duration: 0.32), value: m.result)
        .onChange(of: m.focus) { typing = true }
        .onExitCommand { capsule.hide() }
        .fixedSize().frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
    }
    var prompt: String { m.busy ? (m.mood == .asking && !m.canAgree ? "写下你的回答" : "想改主意就直接说") : m.voice ? "说吧，我在听" : "比如：" + m.hint }
    func submit() {
        let t = m.typed.trimmingCharacters(in: .whitespacesAndNewlines); m.typed = ""
        guard !t.isEmpty else { return }
        send(["text": t]); capsule.letGo()
    }
    @ViewBuilder var story: some View {
        VStack(alignment: .leading, spacing: 10) {
            if !m.task.isEmpty { Text(m.task).font(.system(size: 13)).foregroundStyle(ink.opacity(0.55)).lineLimit(2) }
            if !m.steps.isEmpty && m.result.isEmpty && m.question.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(m.steps.suffix(3)) { s in
                        HStack(spacing: 9) {
                            Circle().fill(s.id == m.steps.last?.id ? clay : ink.opacity(0.22)).frame(width: 6, height: 6)
                            Text(s.text).font(.system(size: 13)).foregroundStyle(ink.opacity(s.id == m.steps.last?.id ? 0.95 : 0.5)).lineLimit(1).truncationMode(.middle)
                        }.transition(.opacity.combined(with: .offset(y: 8)))
                    }
                }
            }
            if !m.question.isEmpty {
                Text(m.question).font(.system(size: 15, weight: .medium)).foregroundStyle(ink).fixedSize(horizontal: false, vertical: true)
                if !m.plan.isEmpty { Text(m.plan).font(.system(size: 12)).foregroundStyle(ink.opacity(0.55)).lineLimit(2) }
                if m.canAgree {
                    HStack(spacing: 8) {
                        Button(m.no) { send(["answer": "取消"]) }.buttonStyle(Quiet()).keyboardShortcut(.cancelAction)
                        Button(m.yes) { send(["answer": "确定"]) }.buttonStyle(Quiet(strong: true))
                    }
                }
            }
            if !m.result.isEmpty {
                ScrollView { Text(m.result).font(.system(size: 15)).foregroundStyle(ink).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) }
                    .frame(maxHeight: 180).fixedSize(horizontal: false, vertical: true).scrollBounceBehavior(.basedOnSize)
            }
        }
    }
}
struct Glass: ViewModifier {
    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: 28, style: .continuous)
        if #available(macOS 26.0, *) { content.background(paper.opacity(0.78), in: shape).glassEffect(.regular, in: shape) }      // a glass that stays readable over any page
        else { content.background(.regularMaterial, in: shape).overlay(shape.strokeBorder(.white.opacity(0.25), lineWidth: 0.5)).shadow(color: .black.opacity(0.18), radius: 18, y: 8) }
    }
}

/// Floats above everything and takes key presses only while the user is writing into it.
final class CapsulePanel: NSPanel {
    var wantsKeys = false
    override var canBecomeKey: Bool { wantsKeys }
    /// It gives the keyboard back after each instruction; a click on the line to type into takes it again.
    override func sendEvent(_ e: NSEvent) {
        if e.type == .leftMouseDown, !wantsKeys, e.locationInWindow.y < 80, e.locationInWindow.x > 60, e.locationInWindow.x < frame.width - 130 {
            show(typing: true)
        }
        super.sendEvent(e)
    }
    private var fade: DispatchWorkItem?, shrink: DispatchWorkItem?
    private let host = NSHostingView(rootView: CapsuleView())
    init() {
        super.init(contentRect: NSRect(x: 0, y: 0, width: 608, height: 104), styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        isOpaque = false; backgroundColor = .clear; hasShadow = false; level = .statusBar; isMovableByWindowBackground = true
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]; hidesOnDeactivate = false; title = "Skydive Lite"
        // inside a plain view: as the content view itself, the hosting view would resize the window
        let box = NSView(frame: NSRect(origin: .zero, size: frame.size)); contentView = box
        host.sizingOptions = [.intrinsicContentSize]; host.frame = box.bounds; host.autoresizingMask = [.width, .height]; box.addSubview(host)
    }
    /// Grows upwards, so the line being typed stays where it is. Shrinks when the contents have finished moving.
    func fit() {
        let h = host.fittingSize.height
        guard h > 1 else { return }
        shrink?.cancel()
        if h > frame.height { resize(h) } else if h < frame.height - 0.5 {
            let w = DispatchWorkItem { [weak self] in self?.resize(h) }
            shrink = w; DispatchQueue.main.asyncAfter(deadline: .now() + 0.4, execute: w)
        }
    }
    private func resize(_ h: CGFloat) { setFrame(NSRect(x: frame.minX, y: frame.minY, width: frame.width, height: h), display: true); tell() }
    /// Where the capsule is (top-left origin), so that a click meant for the app below is not caught by it.
    func tell() {
        let top = (NSScreen.screens.first?.frame.height ?? 0) - frame.maxY
        send(["open": isVisible && alphaValue > 0, "frame": [frame.minX, top, frame.width, frame.height]])
    }
    /// Let the next click through.
    func aside() {
        ignoresMouseEvents = true; alphaValue = 0.25
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
            guard let self else { return }
            self.ignoresMouseEvents = false; NSAnimationContext.runAnimationGroup { $0.duration = 0.25; self.animator().alphaValue = 1 }
        }
    }
    func show(typing: Bool) {
        fade?.cancel()
        if !isVisible {
            if model.mood == .done || model.mood == .failed { clear() }
            model.hint = Model.hints.randomElement()!
            let s = (NSScreen.screens.first { NSMouseInRect(NSEvent.mouseLocation, $0.frame, false) } ?? NSScreen.main!).visibleFrame
            if !s.intersects(frame) || !placed { setFrameOrigin(NSPoint(x: s.midX - frame.width / 2, y: s.minY + 40)); placed = true }
            alphaValue = 0
        }
        model.canVoice = model.mayVoice && AVCaptureDevice.default(for: .audio) != nil
        wantsKeys = typing; fit()
        if typing { makeKeyAndOrderFront(nil); model.focus += 1 } else { orderFrontRegardless() }
        NSAnimationContext.runAnimationGroup { $0.duration = 0.18; animator().alphaValue = 1 }
        tell()
    }
    var placed = false
    /// Give the keyboard back to the app the user is in: what the agent types must land there.
    func letGo() { if wantsKeys { wantsKeys = false; orderOut(nil); orderFrontRegardless() } }
    func hide() {
        wantsKeys = false; send(["open": false])
        NSAnimationContext.runAnimationGroup({ $0.duration = 0.16; animator().alphaValue = 0 }) { if self.alphaValue < 0.05 { self.orderOut(nil) } }
    }
    func hideLater(_ s: Double) {
        fade?.cancel()
        let w = DispatchWorkItem { [weak self] in guard let self, !self.wantsKeys, !model.busy, !NSMouseInRect(NSEvent.mouseLocation, self.frame, false) else { return }; self.hide() }
        fade = w; DispatchQueue.main.asyncAfter(deadline: .now() + s, execute: w)
    }
    func clear() { model.task = ""; model.steps = []; model.question = ""; model.plan = ""; model.result = ""; if !model.busy { model.mood = model.voice ? .listening : .idle } }
}

// ------------------------------------------------------------------ the second pointer
final class FromTop: NSView { override var isFlipped: Bool { true } }      // y runs down, as in the screen coordinates we get
final class Stage: NSPanel {
    let pen = CAShapeLayer(), root = CALayer()
    var at: CGPoint?, leave: DispatchWorkItem?
    let screenFrame: NSRect
    init() {
        screenFrame = NSScreen.screens.first?.frame ?? .zero
        super.init(contentRect: screenFrame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        isOpaque = false; backgroundColor = .clear; hasShadow = false; ignoresMouseEvents = true; level = .screenSaver
        collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]; hidesOnDeactivate = false; title = "Skydive Lite"
        let v = NSView(frame: screenFrame), canvas = FromTop(frame: NSRect(origin: .zero, size: screenFrame.size))
        root.frame = canvas.bounds; canvas.layer = root; canvas.wantsLayer = true; v.addSubview(canvas); contentView = v
        pen.path = Pointer().path(in: CGRect(x: 0, y: 0, width: 22, height: 22)).cgPath
        pen.bounds = CGRect(x: 0, y: 0, width: 22, height: 22); pen.anchorPoint = CGPoint(x: 0.12, y: 0.06)
        pen.fillColor = clayNS.cgColor; pen.strokeColor = NSColor.white.withAlphaComponent(0.95).cgColor; pen.lineWidth = 1.5
        pen.shadowOpacity = 0.28; pen.shadowRadius = 4; pen.shadowOffset = CGSize(width: 0, height: 2); pen.opacity = 0
        root.addSublayer(pen)
    }
    func glide(to p: CGPoint) {
        orderFrontRegardless(); leave?.cancel()
        let from = at ?? CGPoint(x: min(p.x + 90, screenFrame.width - 30), y: min(p.y + 70, screenFrame.height - 30)); at = p
        CATransaction.begin(); CATransaction.setDisableActions(true); pen.position = p; pen.opacity = 1; CATransaction.commit()
        // a slight arc, like a hand moves; far targets take a little longer
        let d = hypot(p.x - from.x, p.y - from.y), path = CGMutablePath(); path.move(to: from)
        path.addQuadCurve(to: p, control: CGPoint(x: (from.x + p.x) / 2 - (p.y - from.y) * 0.12, y: (from.y + p.y) / 2 + (p.x - from.x) * 0.12))
        let a = CAKeyframeAnimation(keyPath: "position"); a.path = path; a.duration = min(0.42, 0.16 + d / 3200)
        a.timingFunction = CAMediaTimingFunction(controlPoints: 0.25, 0.8, 0.3, 1); pen.add(a, forKey: "glide")
        let l = DispatchWorkItem { [weak self] in
            guard let self else { return }
            CATransaction.begin(); CATransaction.setAnimationDuration(0.5); self.pen.opacity = 0; CATransaction.commit(); self.at = nil
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { if self.at == nil && self.root.sublayers?.count == 1 { self.orderOut(nil) } }
        }
        leave = l; DispatchQueue.main.asyncAfter(deadline: .now() + 2.2, execute: l)
    }
    func ripple(_ p: CGPoint, after: Double, radius: CGFloat = 17, stay: Double = 0) {
        let r = CAShapeLayer(); r.path = CGPath(ellipseIn: CGRect(x: -radius, y: -radius, width: radius * 2, height: radius * 2), transform: nil)
        r.position = p; r.fillColor = clayNS.withAlphaComponent(0.10).cgColor; r.strokeColor = clayNS.cgColor; r.lineWidth = 2; r.opacity = 0; root.addSublayer(r)
        let grow = CABasicAnimation(keyPath: "transform.scale"); grow.fromValue = stay > 0 ? 1.7 : 0.35; grow.toValue = 1
        let vis = CAKeyframeAnimation(keyPath: "opacity"); vis.values = stay > 0 ? [0, 1, 1, 0] : [0, 0.9, 0]; vis.keyTimes = stay > 0 ? [0, 0.07, 0.93, 1] : [0, 0.25, 1]
        let g = CAAnimationGroup(); g.animations = [grow, vis]; g.duration = stay > 0 ? stay : 0.5; g.beginTime = CACurrentMediaTime() + after; g.timingFunction = CAMediaTimingFunction(name: .easeOut)
        grow.duration = stay > 0 ? 0.4 : 0.5; vis.duration = g.duration
        CATransaction.begin(); CATransaction.setCompletionBlock { r.removeFromSuperlayer() }; r.add(g, forKey: nil); CATransaction.commit()
    }
    /// Circle a place and write a few words next to it.
    func point(_ p: CGPoint, _ words: String) {
        glide(to: CGPoint(x: p.x + 20, y: p.y + 20)); ripple(p, after: 0.3, radius: 26, stay: 6)
        guard !words.isEmpty else { return }
        let t = NSTextField(labelWithString: words); t.font = .systemFont(ofSize: 14, weight: .medium); t.textColor = .white; t.lineBreakMode = .byWordWrapping; t.maximumNumberOfLines = 0
        let fit = t.sizeThatFits(NSSize(width: 240, height: 400)), s = NSSize(width: ceil(fit.width) + 2, height: ceil(fit.height))
        let box = NSView(frame: .zero); box.wantsLayer = true; box.layer?.backgroundColor = clayNS.cgColor; box.layer?.cornerRadius = 12
        let w = s.width + 24, h = s.height + 14, x = p.x + 46 + w > screenFrame.width ? p.x - 46 - w : p.x + 46
        box.frame = NSRect(x: x, y: min(max(8, screenFrame.height - p.y - 34 - h / 2), screenFrame.height - h - 8), width: w, height: h); t.frame = NSRect(x: 12, y: 7, width: s.width, height: s.height)
        box.addSubview(t); box.alphaValue = 0; contentView?.addSubview(box)
        NSAnimationContext.runAnimationGroup { $0.duration = 0.35; box.animator().alphaValue = 1 }
        DispatchQueue.main.asyncAfter(deadline: .now() + 5.8) { NSAnimationContext.runAnimationGroup({ $0.duration = 0.4; box.animator().alphaValue = 0 }) { box.removeFromSuperview() } }
    }
}

// ------------------------------------------------------------------ settings
final class Setup: ObservableObject {
    @Published var providers: [[String: Any]] = []
    @Published var pick = ""
    @Published var name = ""
    @Published var key = ""
    @Published var say = ""
    @Published var good = false
    @Published var testing = false
    var needsKey: Bool { (providers.first { $0["id"] as? String == pick }?["key"] as? Bool) ?? true }
    var hasKey: Bool { (providers.first { $0["id"] as? String == pick }?["have"] as? Bool) ?? false }
}
let setup = Setup()
struct SetupView: View {
    @ObservedObject var s = setup
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                Pointer().fill(clay.gradient).frame(width: 30, height: 30)
                VStack(alignment: .leading, spacing: 3) {
                    Text("接一个会看图的模型").font(.system(size: 18, weight: .semibold))
                    Text("复杂的任务会把当前窗口的截图发给它。简单的点击和语音识别都在这台 Mac 上完成。").font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                }
            }
            Grid(alignment: .leadingFirstTextBaseline, horizontalSpacing: 12, verticalSpacing: 12) {
                GridRow { Text("服务商"); Picker("", selection: $s.pick) { ForEach(s.providers.indices, id: \.self) { i in Text(s.providers[i]["title"] as? String ?? "").tag(s.providers[i]["id"] as? String ?? "") } }.labelsHidden() }
                GridRow { Text("模型名"); TextField("例如 deepseek-flash", text: $s.name) }
                if s.needsKey { GridRow { Text("API Key"); SecureField(s.hasKey ? "已经存好了，不用再填" : "粘贴到这里，只存在这台 Mac 上", text: $s.key) } }
            }
            HStack {
                if s.testing { ProgressView().controlSize(.small) }
                Text(s.say).font(.system(size: 12)).foregroundStyle(s.good ? .green : clay).fixedSize(horizontal: false, vertical: true)
                Spacer()
                Button(s.good ? "完成" : "试一下并保存") {
                    if s.good { setupWindow.close(); capsule.show(typing: true); return }
                    s.testing = true; s.say = "正在让它看一张测试图……"
                    send(["setup": ["provider": s.pick, "model": s.name.trimmingCharacters(in: .whitespaces), "key": s.key.trimmingCharacters(in: .whitespacesAndNewlines)]])
                }.keyboardShortcut(.defaultAction).disabled(s.testing || s.pick.isEmpty || s.name.isEmpty || (s.needsKey && !s.hasKey && s.key.isEmpty))
            }
        }
        .padding(24).frame(width: 460)
        .onChange(of: s.pick) { s.say = ""; s.good = false }.onChange(of: s.name) { s.good = false }.onChange(of: s.key) { s.good = false }
    }
}

// ------------------------------------------------------------------ start
signal(SIGPIPE, SIG_IGN)
if CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--icon" {       // the app icon, for bundle.py
    let art = ZStack {
        RoundedRectangle(cornerRadius: 185, style: .continuous).fill(Color(red: 0.98, green: 0.965, blue: 0.93)).frame(width: 824, height: 824)
            .shadow(color: .black.opacity(0.25), radius: 14, y: 10)
        Pointer().fill(clay.gradient).frame(width: 430, height: 430).offset(x: 14, y: 14).shadow(color: .black.opacity(0.18), radius: 16, y: 12)
    }.frame(width: 1024, height: 1024)
    let done = MainActor.assumeIsolated { () -> Bool in
        guard let i = ImageRenderer(content: art).cgImage, let png = NSBitmapImageRep(cgImage: i).representation(using: .png, properties: [:]) else { return false }
        return (try? png.write(to: URL(fileURLWithPath: CommandLine.arguments[2]))) != nil
    }
    exit(done ? 0 : 1)
}
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let capsule = CapsulePanel(), stage = Stage()
let setupWindow: NSWindow = {
    let w = NSWindow(contentRect: .zero, styleMask: [.titled, .closable], backing: .buffered, defer: true)
    w.title = "Skydive Lite 设置"; w.contentView = NSHostingView(rootView: SetupView()); w.isReleasedWhenClosed = false; return w
}()

final class Menu: NSObject, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let keys = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "⌃⇧空格"
    override init() {
        super.init()
        let img = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { r in
            NSColor.black.setFill(); NSBezierPath(cgPath: Pointer().path(in: r.insetBy(dx: 2, dy: 2)).cgPath).fill(); return true
        }
        img.isTemplate = true; item.button?.image = img; item.button?.toolTip = "Skydive Lite"; item.button?.setAccessibilityLabel("Skydive Lite")
        let m = NSMenu(); m.delegate = self; m.autoenablesItems = false; item.menu = m
    }
    func menuNeedsUpdate(_ m: NSMenu) {
        m.removeAllItems()
        func add(_ t: String, _ s: Selector, on: Bool = false) { let i = NSMenuItem(title: t, action: s, keyEquivalent: ""); i.target = self; i.state = on ? .on : .off; m.addItem(i) }
        add("说一件事……　\(keys)", #selector(open))
        if model.busy { add("停下　连按两次 Esc", #selector(halt)) }
        m.addItem(.separator())
        if model.canVoice { add("听我说话", #selector(voice), on: model.voice) }
        add("读出结果", #selector(speak), on: model.speak)
        add("换模型……", #selector(settings))
        m.addItem(.separator()); add("退出", #selector(quit))
    }
    @objc func open() { capsule.show(typing: true) }
    @objc func halt() { send(["stop": true]) }
    @objc func voice() { model.voice.toggle(); send(["voice": model.voice]) }
    @objc func speak() { model.speak.toggle(); send(["speak": model.speak]) }
    @objc func settings() { send(["settings": true]) }
    @objc func quit() { send(["quit": true]); DispatchQueue.main.asyncAfter(deadline: .now() + 3) { exit(0) } }
}
let quiet = CommandLine.arguments.count > 1 && CommandLine.arguments[1].isEmpty      // only the pointer and questions
let menu = quiet ? nil : Menu()

func handle(_ m: [String: Any]) {
    let text = m["text"] as? String ?? ""
    func num(_ k: String) -> CGFloat { CGFloat(m[k] as? Double ?? 0) }
    switch m["ev"] as? String ?? "" {
    case "say":                                  // an instruction arrived (typed or spoken)
        capsule.clear(); model.task = text; model.mood = .thinking; capsule.show(typing: false)
    case "state":
        model.mood = Mood(rawValue: text) ?? .idle
    case "step":
        model.mood = .working; model.n += 1; model.steps.append(Step(id: model.n, text: text)); if model.steps.count > 30 { model.steps.removeFirst() }
    case "act":
        let p = CGPoint(x: num("x"), y: num("y")); stage.glide(to: p); if m["press"] as? Bool ?? true { stage.ripple(p, after: 0.2) }
    case "point": stage.orderFrontRegardless(); stage.point(CGPoint(x: num("x"), y: num("y")), text)
    case "ask":
        model.question = text; model.plan = m["plan"] as? String ?? ""; model.canAgree = m["yesno"] as? Bool ?? true
        model.alone = m["alone"] as? Bool ?? false
        model.yes = m["yes"] as? String ?? "可以"; model.no = m["no"] as? String ?? "先不要"
        model.mood = text.isEmpty ? .working : .asking
        if !text.isEmpty { capsule.show(typing: !model.canAgree) }
    case "result":
        model.question = ""; model.result = text; model.mood = m["ok"] as? Bool ?? true ? .done : .failed
        capsule.show(typing: false); capsule.hideLater(max(4, Double(text.count) * 0.12))
    case "flags":
        model.voice = m["voice"] as? Bool ?? model.voice; model.mayVoice = m["can_voice"] as? Bool ?? model.mayVoice; model.canVoice = model.mayVoice && AVCaptureDevice.default(for: .audio) != nil; model.speak = m["speak"] as? Bool ?? model.speak
        if !model.busy { model.mood = model.voice ? .listening : .idle }
    case "setup":
        setup.providers = m["providers"] as? [[String: Any]] ?? []; setup.pick = m["pick"] as? String ?? ""; setup.name = m["model"] as? String ?? ""; setup.key = ""; setup.say = ""; setup.good = false; setup.testing = false
        setupWindow.setContentSize(setupWindow.contentView!.fittingSize); setupWindow.center(); NSApp.activate(ignoringOtherApps: true); setupWindow.makeKeyAndOrderFront(nil)
    case "setup_result": setup.testing = false; setup.good = m["ok"] as? Bool ?? false; setup.say = text; if setup.good { setup.key = "" }
    case "hide": capsule.clear(); capsule.hide()
    case "open": capsule.show(typing: true)
    case "look": NSApp.appearance = NSAppearance(named: text == "dark" ? .darkAqua : .aqua)
    case "aside": capsule.aside(); send(["aside": true])
    default: break
    }
    DispatchQueue.main.async { capsule.fit() }
}

// hot key (no permission needed): show the capsule, or put it away when it is waiting for text
var hot: EventHotKeyRef?
var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
InstallEventHandler(GetApplicationEventTarget(), { _, _, _ in
    DispatchQueue.main.async { if capsule.isVisible && capsule.isKeyWindow { capsule.hide() } else { capsule.show(typing: true) } }; return noErr
}, 1, &spec, nil, nil)
let mods = CommandLine.arguments.count > 2 ? UInt32(CommandLine.arguments[2]) ?? 0 : UInt32(controlKey | shiftKey)
let code = CommandLine.arguments.count > 3 ? UInt32(CommandLine.arguments[3]) ?? 49 : 49
let registered = !quiet && RegisterEventHotKey(code, mods, EventHotKeyID(signature: OSType(0x534B5944), id: 1), GetApplicationEventTarget(), 0, &hot) == noErr
send(["hello": true, "hotkey": registered])

Thread {
    while let l = readLine() { if let m = try? JSONSerialization.jsonObject(with: Data(l.utf8)) as? [String: Any] { DispatchQueue.main.async { handle(m) } } }
    exit(0)
}.start()
app.run()

// launcher: the program inside "Skydive Lite.app". It only starts Python with the menu bar app and waits for it, so that
// macOS shows one app with its own name, icon and permissions instead of "Terminal".
import AppKit

let info = Bundle.main.infoDictionary ?? [:]
guard let python = info["SkydivePython"] as? String, FileManager.default.isExecutableFile(atPath: python) else {
    NSApplication.shared.setActivationPolicy(.accessory)
    let a = NSAlert(); a.messageText = "找不到运行它的 Python"
    a.informativeText = "大概是 skydive-lite 被移动或删掉了。重新安装后，在终端运行一次 skydive-lite install-app。"
    NSApp.activate(ignoringOtherApps: true); a.runModal(); exit(1)
}
let logs = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/Skydive Lite.log")
FileManager.default.createFile(atPath: logs.path, contents: nil, attributes: [.posixPermissions: 0o600])
let log = try? FileHandle(forWritingTo: logs)
let p = Process()
p.executableURL = URL(fileURLWithPath: python)
p.arguments = ["-u", "-m", "skydive_lite.cli", "app"]
var env = ProcessInfo.processInfo.environment
if let src = info["SkydiveSource"] as? String, !src.isEmpty { env["PYTHONPATH"] = src }
env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")      // ffmpeg, whisper, llama.cpp
p.environment = env
if let log { p.standardOutput = log; p.standardError = log }
p.standardInput = FileHandle.nullDevice
p.terminationHandler = { exit($0.terminationStatus) }
signal(SIGTERM, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
term.setEventHandler { p.interrupt() }
term.resume()
do { try p.run() } catch { exit(1) }
// a minimal app object, so that "open" on the running app and Quit from the Dock/Activity Monitor behave
final class Delegate: NSObject, NSApplicationDelegate {
    func applicationShouldTerminate(_ s: NSApplication) -> NSApplication.TerminateReply { p.interrupt(); return .terminateLater }
}
let d = Delegate()
NSApplication.shared.setActivationPolicy(.prohibited)
NSApplication.shared.delegate = d
NSApplication.shared.run()

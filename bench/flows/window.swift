// Shows one local page in its own window without taking focus, and keeps writing the page's `S` object (its state) to a file.
//   window <page.html> <title> <x> <y> <w> <h> <state.json> [front|focus]   (front: above other windows; focus: also takes the keyboard)
import Cocoa
import WebKit

let a = CommandLine.arguments
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let web = WKWebView(frame: NSRect(x: 0, y: 0, width: Double(a[5])!, height: Double(a[6])!))
let sel = NSSelectorFromString("_setWindowOcclusionDetectionEnabled:")      // keep drawing while covered by other windows
if web.responds(to: sel) { web.setValue(false, forKey: "windowOcclusionDetectionEnabled") }
let win = NSWindow(contentRect: NSRect(x: Double(a[3])!, y: Double(a[4])!, width: Double(a[5])!, height: Double(a[6])!),
                   styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
win.title = a[2]
win.contentView = web
let url = URL(fileURLWithPath: a[1])
web.loadFileURL(url, allowingReadAccessTo: url.deletingLastPathComponent())
// without an Edit menu, macOS has nobody who handles ⌘A, ⌘C, ⌘V
let bar = NSMenu(), edit = NSMenuItem(), menu = NSMenu(title: "Edit")
bar.addItem(NSMenuItem()); bar.items[0].submenu = NSMenu()
for (t, s, k) in [("Cut", "cut:", "x"), ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")] {
    menu.addItem(withTitle: t, action: NSSelectorFromString(s), keyEquivalent: k)
}
edit.submenu = menu; bar.addItem(edit); app.mainMenu = bar
let front = a.count > 8
if front && a[8] == "focus" { DispatchQueue.main.async { app.activate(ignoringOtherApps: true); win.makeKeyAndOrderFront(nil); win.makeFirstResponder(web) } }
if front { win.orderFrontRegardless() } else { win.orderBack(nil) }
if !front { for t in [0.1, 0.5] { DispatchQueue.main.asyncAfter(deadline: .now() + t) { win.orderBack(nil) } } }
Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { _ in
    web.evaluateJavaScript("JSON.stringify(typeof S === 'undefined' ? {} : S)") { r, _ in
        if let s = r as? String { try? s.write(toFile: a[7], atomically: true, encoding: .utf8) }
    }
}
app.run()

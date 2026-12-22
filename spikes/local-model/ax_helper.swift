import ApplicationServices
import Foundation
// ax <pid>: resident helper. stdin "list" -> elements as JSON; stdin "press <n>" -> AXPress on element n of the last list
setbuf(stdout, nil)
let app = AXUIElementCreateApplication(pid_t(CommandLine.arguments[1])!)
var els: [AXUIElement] = []
func get(_ e: AXUIElement, _ a: [String]) -> [AnyObject?] {
    var v: CFArray?; guard AXUIElementCopyMultipleAttributeValues(e, a as CFArray, [], &v) == .success, let r = v as? [AnyObject] else { return a.map { _ in nil } }
    return r.map { CFGetTypeID($0) == AXValueGetTypeID() && AXValueGetType($0 as! AXValue) == .axError ? nil : $0 }
}
func walk(_ e: AXUIElement, _ out: inout [[String: Any]], _ depth: Int) {
    let v = get(e, ["AXRole", "AXDescription", "AXTitle", "AXValue", "AXPosition", "AXSize", "AXChildren"])
    var p = CGPoint.zero, s = CGSize.zero
    if let x = v[4] { AXValueGetValue(x as! AXValue, .cgPoint, &p) }; if let x = v[5] { AXValueGetValue(x as! AXValue, .cgSize, &s) }
    let lab = [v[1], v[2]].compactMap { $0 as? String }.first { !$0.isEmpty } ?? ""
    out.append(["n": els.count, "role": v[0] as? String ?? "", "label": lab, "value": (v[3] as? String) ?? "", "frame": [p.x, p.y, s.width, s.height]]); els.append(e)
    if depth < 30, out.count < 1500 { for c in (v[6] as? [AXUIElement]) ?? [] { walk(c, &out, depth + 1) } }
}
while let l = readLine() {
    let t = Date()
    if l == "list" {
        els = []; var out: [[String: Any]] = []; let w = get(app, ["AXWindows"])[0] as? [AXUIElement] ?? []
        for x in w { walk(x, &out, 0) }
        let ms = Date().timeIntervalSince(t) * 1000
        print(String(data: try! JSONSerialization.data(withJSONObject: ["ms": ms, "els": out]), encoding: .utf8)!)
    } else if l.hasPrefix("press "), let n = Int(l.dropFirst(6)), n < els.count {
        let r = AXUIElementPerformAction(els[n], kAXPressAction as CFString); print("{\"ok\":\(r == .success),\"err\":\(r.rawValue),\"ms\":\(Date().timeIntervalSince(t) * 1000)}")
    }
}

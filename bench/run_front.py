"""Tests that need the keyboard focus, the mouse or the screen: typing, clicking text in a picture, the menu bar app.

Waits until nobody has used the Mac for a while, works only in its own windows, stops at once when the user comes back
and goes on with the remaining parts when they have left again.

    python bench/run_front.py [typing] [canvas] [app] [--idle 180] [--shots DIR]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "src")]

from skydive_lite import native
from skydive_lite.desktop import SKIP_APPS, CuaDriver, Desktop, front_app, screen_locked
from skydive_lite.helper import Eyes
from skydive_lite.types import Action, Capabilities, Target

TEXTS = ["hello world 123", "北京天气怎么样？", "混合 mixed，标点：“引号”、（括号）。", "emoji 😀👨‍👩‍👧 ok", "https://example.com/a?b=1&c=2",
         "长一点的句子，用来确认一次事件放不下的时候会分成几段，而且顺序不乱：一二三四五六七八九十，甲乙丙丁戊己庚辛壬癸。" * 2]
CAPS = Capabilities(tools=True, vision=True)


class UserBack(Exception):
    pass


def idle() -> float:
    out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True, text=True).stdout
    m = re.search(r'"HIDIdleTime" = (\d+)', out)
    return int(m[1]) / 1e9 if m else 0.0


class Stage:
    def __init__(self, tmp: str, shots: str | None):
        self.tmp, self.shots = tmp, shots
        self.hands = native.UserInput(on_stop=lambda: None)
        self.hands.begin()
        self.desk = Desktop(CuaDriver(), eyes=Eyes.launch())
        self.rows: list[bool] = []
        self.win: subprocess.Popen[bytes] | None = None
        self.box = (0, 0, 0, 0)
        info = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True).stdout.strip()
        info = subprocess.run(["lsappinfo", "info", "-only", "bundleid", info], capture_output=True, text=True).stdout
        m = re.search(r'"([\w.-]+\.[\w.-]+)"\s*$', info.strip())
        self.before = m[1] if m else ""

    def check(self) -> None:
        """Only while the user is away and our window has the focus."""
        if self.hands.last:
            raise UserBack
        assert self.win is not None
        if front_app()[0] != self.win.pid:
            raise SystemExit(f"前台不是测试窗口，而是 {front_app()[1]}，停止")
        # a click meant for us must not press "Force Quit" in some dialog that floats above everything (it did, once)
        for w in native.windows_front_to_back():
            if w["pid"] == self.win.pid:
                break
            if 0 < w.get("layer", 0) < 25 and w["app_name"] not in SKIP_APPS and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60:
                raise SystemExit(f"{w['app_name']} 的窗口浮在测试窗口上面，停止。请先处理它")

    def open(self, page: str, title: str, w: int, h: int) -> None:
        self.shut()
        dh = int(native.display_points()[1])
        self.box = (420, dh - 90 - h - 28, w, h + 28)           # low enough to lie behind the capsule
        self.win = subprocess.Popen([f"{self.tmp}/window", f"{HERE}/flows/{page}.html", title, "420", "90", str(w), str(h),
                                     f"{self.tmp}/s.json", "focus"])
        for _ in range(60):
            time.sleep(0.2)
            if front_app()[0] == self.win.pid:
                break
        else:
            raise UserBack                                      # another app keeps the focus: later
        time.sleep(0.6)
        self.check()

    def shut(self) -> None:
        if self.win is not None:
            self.win.terminate()
            self.win.wait(5)
            self.win = None

    def state(self, wait: float = 0.5) -> dict[str, Any]:
        time.sleep(wait)
        return json.load(open(f"{self.tmp}/s.json"))

    def until(self, ok: Callable[[dict[str, Any]], bool], seconds: float) -> float | None:
        t = time.time()
        while time.time() - t < seconds:
            with contextlib.suppress(ValueError):
                if ok(self.state(0.05)):
                    return time.time() - t
        return None

    def row(self, ok: bool, *what: Any) -> None:
        self.rows.append(bool(ok))
        print("✓" if ok else "✗", *what, flush=True)

    def shot(self, name: str) -> None:
        """Our own window and what is drawn over it."""
        if self.shots:
            x, y, w, h = self.box
            subprocess.run(["screencapture", "-x", "-R", f"{x},{y},{w},{h}", os.path.join(self.shots, name + ".png")])

    def close(self) -> None:
        self.shut()
        self.hands.close()
        self.desk.close()
        if self.before:
            subprocess.run(["open", "-b", self.before])          # give the focus back


def typing(s: Stage) -> None:
    s.open("form", "打字测试", 620, 320)
    for field in ("单行", "多行"):
        for text in TEXTS + (["第一行\n第二行"] if field == "多行" else []):
            s.check()
            obs = s.desk.observe(0)
            box = next(e for e in obs.elements if e.label == field or e.role == ("AXTextField" if field == "单行" else "AXTextArea"))
            s.desk.act(Action("click", target=Target(element=box.idx)), obs, CAPS)
            s.desk.act(Action("key", text="cmd+a"), obs, CAPS)
            t = time.time()
            r = s.desk.act(Action("type", text=text), obs, CAPS)
            ms = (time.time() - t) * 1000
            got = s.state()["a" if field == "单行" else "b"]
            s.row(got == text and r["ok"], field, f"{ms:.0f} ms", text[:40].replace("\n", "⏎"), "" if got == text else f"| 得到 {got[:80]!r}")
    obs = s.desk.observe(0)
    box = next(e for e in obs.elements if e.role == "AXTextField")
    s.desk.act(Action("type", target=Target(element=box.idx), text="提交", submit=True), obs, CAPS)
    s.desk.act(Action("key", text="escape"), obs, CAPS)
    st = s.state()
    s.row(st["enter"] == 1 and st["esc"] == 1, "回车和 Esc")
    # a password field, reached the long way round: click it first, then type without naming a target
    obs = s.desk.observe(0)
    box = next(e for e in obs.elements if e.role == "AXSecureTextField")
    s.desk.act(Action("click", target=Target(element=box.idx)), obs, CAPS)
    time.sleep(0.3)
    r = s.desk.act(Action("type", text="hunter2"), obs, CAPS)
    s.row(not r["ok"] and s.state()["p"] == "", "密码框不输入", r.get("error", "")[:30])


def canvas(s: Stage) -> None:
    """A page whose buttons are only painted: found by reading the picture, clicked with the mouse."""
    s.open("canvas", "小游戏", 900, 580)
    for _ in range(50):                             # the recogniser may still be getting ready
        s.check()
        obs = s.desk.observe(0)
        if any("开始游戏" in (e.label or "") for e in obs.elements):
            break
        time.sleep(1)
    for label, page in (("排行榜", "rank"), ("返回", "menu"), ("开始游戏", "play"), ("喝药水", "play"), ("逃跑", "menu")):
        s.check()
        obs = s.desk.observe(0)
        e = next((e for e in obs.elements if label in (e.label or "")), None)
        r = s.desk.act(Action("click", target=Target(element=e.idx)), obs, CAPS) if e else {"error": "没认出来"}
        st = s.state()
        s.row(st["page"] == page and label in (st["clicks"] or [""])[-1], "画面文字", label, r.get("error", ""))
        s.desk.settle(Action("click"))


def app(s: Stage) -> None:
    """The whole thing as a user meets it: hot key, typing into the capsule, the question, the emergency stop."""
    s.open("mail", "邮箱", 900, 640)
    log = open(f"{s.tmp}/app.log", "w+")
    p = subprocess.Popen([sys.executable, "-m", "skydive_lite.cli", "app", "--provider", "deepseek", "--model", "deepseek-flash"],
                         stdout=log, stderr=log, env={**os.environ, "PYTHONPATH": os.path.join(HERE, "..", "src"), "PYTHONUNBUFFERED": "1"})
    s.hands._ours[p.pid] = True

    def panel() -> dict[str, Any] | None:
        kids = subprocess.run(["pgrep", "-P", str(p.pid), "-f", "panel-"], capture_output=True, text=True).stdout.split()
        return next((w for w in native.windows_front_to_back() if str(w["pid"]) in kids and w["layer"] == 25), None)

    def shown(want: bool, seconds: float = 3) -> bool:
        t = time.time()
        while time.time() - t < seconds:
            if (panel() is not None) == want:
                return True
            time.sleep(0.05)
        return False

    def button(name: str) -> tuple[float, float] | None:
        w = panel()
        if w is None:
            return None
        o = s.desk.observe(0, only=w)
        e = next((e for e in o.elements if name in (e.label or "")), None)
        return s.desk._pt(*e.center) if e else None

    def say(text: str) -> float:
        if panel() is None:
            native.key("ctrl+shift+space")
            shown(True)
            time.sleep(0.4)
        else:                                       # still open after the last result: into the field with a click
            w = panel()["bounds"]
            native.click(w["x"] + 200, w["y"] + w["height"] - 52)
            time.sleep(0.3)
        s.check()
        native.type_text(text)
        time.sleep(0.4)
        s.shot(f"{len(s.rows)}-typed-" + text[:4])
        s.check()
        native.key("return")
        return time.time()
    try:
        t = time.time()
        s.row(shown(True, 60), "启动后胶囊出现", f"{time.time() - t:.1f} s")
        time.sleep(3)
        s.shot("open")
        native.key("ctrl+shift+space")
        gone = shown(False)
        native.key("ctrl+shift+space")
        s.row(gone and shown(True), "快捷键收起、再打开")
        t = say("点李娜")
        took = s.until(lambda x: x["open"] is not None and "李娜" in x["log"], 8)
        s.row(took is not None, "一句话点一下", f"{took or 0:.2f} s", s.state()["log"])
        s.shot("clicked")
        say("用快捷回复告诉她我会准时到")
        pos, t = None, time.time()
        while pos is None and time.time() - t < 40:
            time.sleep(0.3)
            pos = button("可以")
        s.shot("ask")
        s.row(pos is not None and s.state()["sent"] == [], "发送前先问", f"{time.time() - t:.1f} s")
        if pos is not None:
            s.check()
            native.click(*pos)
            took = s.until(lambda x: bool(x["sent"]), 10)
            s.row(took is not None and s.state()["sent"][0]["b"] == "我会准时到", "点“可以”以后才发", f"{took or 0:.2f} s")
        time.sleep(5)
        s.shot("result")
        say("把每封邮件依次点开看一遍，再告诉我哪一封最急")
        time.sleep(4)
        s.check()
        native.key("escape")
        native.key("escape")
        time.sleep(0.4)
        n = len(s.state()["log"])
        s.shot("stopped")
        time.sleep(4)
        s.row(len(s.state()["log"]) == n, "连按两次 Esc 后不再点")
        say("退出")
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(10)
        s.row(p.poll() == 0, "说“退出”能退干净")
    finally:
        if p.poll() is None:
            p.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(8)
        log.seek(0)
        print("--- 程序输出\n" + log.read()[-3500:])


def mcp(s: Stage) -> None:
    """What Claude Code or Codex would do: connect, look, act, meet the question to the user, hand over a whole task."""
    s.open("mail", "邮箱", 900, 640)
    log = open(f"{s.tmp}/mcp.log", "w+")
    p = subprocess.Popen([sys.executable, "-m", "skydive_lite.cli", "mcp", "--provider", "deepseek", "--model", "deepseek-flash"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True,
                         env={**os.environ, "PYTHONPATH": os.path.join(HERE, "..", "src")})
    s.hands._ours[p.pid] = True
    n = 0

    def post(method: str, **params: Any) -> None:
        nonlocal n
        n += 1
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}) + "\n")
        p.stdin.flush()

    def ask(method: str, **params: Any) -> dict[str, Any]:
        post(method, **params)
        return json.loads(p.stdout.readline())["result"]

    def number(r: dict[str, Any], name: str) -> int:
        return int(re.search(rf'#(\d+) \w+ "{name}', r["content"][0]["text"])[1])

    def answer(name: str, seconds: float) -> bool:
        """Press a button of the question on the screen."""
        end = time.time() + seconds
        while time.time() < end:
            kids = subprocess.run(["pgrep", "-P", str(p.pid), "-f", "panel-"], capture_output=True, text=True).stdout.split()
            w = next((w for w in native.windows_front_to_back() if str(w["pid"]) in kids and w["layer"] == 25), None)
            if w is not None:
                e = next((e for e in s.desk.observe(0, only=w).elements if name in (e.label or "")), None)
                if e is not None:
                    s.shot("mcp-" + name)
                    s.check()
                    native.click(*s.desk._pt(*e.center))
                    return True
            time.sleep(0.3)
        return False
    try:
        r = ask("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "bench", "version": "0"})
        s.row(r["serverInfo"]["name"] == "skydive-lite" and len(ask("tools/list")["tools"]) == 3, "连接，列出三个工具")
        r = ask("tools/call", name="look", arguments={})
        s.row(any(c["type"] == "image" for c in r["content"]) and "李娜" in r["content"][0]["text"], "看：控件和截图")
        r = ask("tools/call", name="act", arguments={"commands": f"click #{number(r, '李娜')}"})
        s.row(s.state()["open"] == 2, "点一下")
        r = ask("tools/call", name="act", arguments={"commands": f"click #{number(r, '快捷回复')}"})
        r = ask("tools/call", name="act", arguments={"commands": f"click #{number(r, '我会准时到')}"})
        for button, sent in (("先不要", 0), ("可以", 1)):
            post("tools/call", name="act", arguments={"commands": f"click #{number(r, '发送')}"})
            asked = answer(button, 15)
            r = json.loads(p.stdout.readline())["result"]
            s.row(asked and len(s.state()["sent"]) == sent and r["isError"] == (not sent), f"发送：用户点“{button}”")
        s.check()
        t = time.time()
        r = ask("tools/call", name="do_task", arguments={"task": "打开王老师的邮件，告诉我实验报告什么时候交"})
        s.row(not r["isError"] and "周日" in r["content"][0]["text"], f"交办一整件事 {time.time() - t:.1f} s")
        p.stdin.close()
        s.row(p.wait(10) == 0, "断开后退干净")
    finally:
        if p.poll() is None:
            p.terminate()
            p.wait(8)
        log.seek(0)
        print("--- 程序输出\n" + log.read()[-1500:])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("parts", nargs="*", default=["typing", "canvas", "app", "mcp"])
    ap.add_argument("--idle", type=float, default=180)
    ap.add_argument("--shots")
    a = ap.parse_args()
    todo, rows = list(a.parts), []
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["swiftc", "-O", f"{HERE}/flows/window.swift", "-o", f"{tmp}/window"], check=True)
        while todo:
            while idle() < a.idle or screen_locked():
                time.sleep(3)
            print(f"== {todo[0]}  {time.strftime('%H:%M:%S')}", flush=True)
            s = Stage(tmp, a.shots)
            try:
                {"typing": typing, "canvas": canvas, "app": app, "mcp": mcp}[todo[0]](s)
                rows += s.rows
                todo.pop(0)
            except UserBack:
                print("   用户回来了，等下次离开再重做这一部分", flush=True)
            except (StopIteration, OSError, ValueError, RuntimeError) as e:
                print("✗ 中断：", type(e).__name__, e, flush=True)
                rows += [*s.rows, False]
                todo.pop(0)
            finally:
                s.close()
    print(f"{sum(rows)}/{len(rows)}")


if __name__ == "__main__":
    main()

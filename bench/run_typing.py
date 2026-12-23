"""Typing, keys and mouse need the keyboard focus, so this waits until nobody has used the Mac for a while, works in its
own window for a few seconds and stops at once if the user comes back.

    python bench/run_typing.py [--idle 180]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "src")]

from skydive_lite import native
from skydive_lite.desktop import CuaDriver, Desktop, screen_locked
from skydive_lite.helper import Eyes
from skydive_lite.types import Action, Capabilities, Target

TEXTS = ["hello world 123", "北京天气怎么样？", "混合 mixed，标点：“引号”、（括号）。", "emoji 😀👨‍👩‍👧 ok", "https://example.com/a?b=1&c=2",
         "长一点的句子，用来确认一次事件放不下的时候会分成几段，而且顺序不乱：一二三四五六七八九十，甲乙丙丁戊己庚辛壬癸。" * 2]


def idle() -> float:
    out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True, text=True).stdout
    m = re.search(r'"HIDIdleTime" = (\d+)', out)
    return int(m[1]) / 1e9 if m else 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--idle", type=float, default=180)
    a = ap.parse_args()
    while idle() < a.idle or screen_locked():
        time.sleep(5)
    hands = native.UserInput(on_stop=lambda: None)
    hands.begin()
    before = subprocess.run(["lsappinfo", "info", "-only", "bundleid", subprocess.run(
        ["lsappinfo", "front"], capture_output=True, text=True).stdout.strip()], capture_output=True, text=True).stdout
    eyes = Eyes.launch()
    desk = Desktop(CuaDriver(), eyes=eyes)
    caps, rows, state = Capabilities(tools=True, vision=True), [], {}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["swiftc", "-O", f"{HERE}/flows/window.swift", "-o", f"{tmp}/window"], check=True)
        p = subprocess.Popen([f"{tmp}/window", f"{HERE}/flows/form.html", "打字测试", "300", "200", "620", "320",
                              f"{tmp}/s.json", "front"])

        def read() -> dict:
            time.sleep(0.5)
            return json.load(open(f"{tmp}/s.json"))
        try:
            time.sleep(1.2)
            for field in ("单行", "多行"):
                for text in TEXTS + (["第一行\n第二行"] if field == "多行" else []):
                    if hands.last:
                        raise SystemExit("用户回来了，停止")
                    obs = desk.observe(0)
                    if obs.pid != p.pid:
                        raise SystemExit(f"前台不是测试窗口，而是 {obs.app}")
                    box = next(e for e in obs.elements if e.label == field or e.role == (
                        "AXTextField" if field == "单行" else "AXTextArea"))
                    desk.act(Action("click", target=Target(element=box.idx)), obs, caps)
                    desk.act(Action("key", text="cmd+a"), obs, caps)
                    t = time.time()
                    r = desk.act(Action("type", text=text), obs, caps)
                    ms = (time.time() - t) * 1000
                    got = read()["a" if field == "单行" else "b"]
                    rows.append(got == text and r["ok"])
                    print("✓" if rows[-1] else "✗", field, f"{ms:.0f} ms", text[:40].replace("\n", "⏎"),
                          "" if rows[-1] else f"| 得到 {got[:80]!r}")
            obs = desk.observe(0)
            box = next(e for e in obs.elements if e.role == "AXTextField")
            desk.act(Action("type", target=Target(element=box.idx), text="提交", submit=True), obs, caps)
            desk.act(Action("key", text="escape"), obs, caps)
            state = read()
            rows.append(state["enter"] == 1 and state["esc"] == 1)
            print("✓" if rows[-1] else "✗", "回车和 Esc", state)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(p.pid, signal.SIGTERM)
            hands.close()
            desk.close()
            if (m := re.search(r'"([\w.-]+\.[\w.-]+)"\s*$', before.strip())):
                subprocess.run(["open", "-b", m[1]])          # give the focus back
    print(f"{sum(rows)}/{len(rows)}")


if __name__ == "__main__":
    main()

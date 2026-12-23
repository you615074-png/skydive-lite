"""Multi-step tasks with the real cloud model, judged by the resulting state, not by what the model says.

  python bench/run_tasks.py --set cases_tasks [--reps 2] [--src OTHER_CHECKOUT/src] [task ...]

Runs behind your windows: only the window opened for the task is captured, and only background presses are allowed (no
mouse, no keys), so you can keep working. Waits while the screen is locked or the machine is busy. Costs cloud
requests (~6 per task). See bench/flows for the pages; --src compares with another version of the program.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import importlib
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = sys.argv[sys.argv.index("--src") + 1] if "--src" in sys.argv else os.path.join(HERE, "..", "src")
sys.path[:0] = [SRC, HERE]
from skydive_lite import native
from skydive_lite.agent import Agent, RunConfig
from skydive_lite.cli import add_model_args, get_caps, make_client
from skydive_lite.desktop import CuaDriver, Desktop, DriverError, screen_locked
from skydive_lite.helper import Eyes
from skydive_lite.local import name_of


class WindowGone(Exception):
    pass


class OneWindow:
    """The desktop, reduced to one window of ours that lies behind whatever the user is doing."""

    def __init__(self, desk: Desktop, pid: int):
        self.desk, self.pid = desk, pid
        self.pressed: list[str] = []
        self.slow: set[str] = set()             # why controls had to be read the slow way

    def __getattr__(self, name: str):
        return getattr(self.desk, name)

    def observe(self, step: int):
        w = max((w for w in native.windows_front_to_back() if w["pid"] == self.pid and w["layer"] == 0),
                key=lambda w: w["bounds"]["width"] * w["bounds"]["height"], default=None)
        if w is None:
            raise WindowGone
        self.desk._worked[self.pid] = float("inf")
        o = self.desk.observe(step, only=w)
        if self.desk.ax_error:
            self.slow.add(f"第 {step} 眼：{self.desk.ax_error}")
        o.app, o.in_front, o.note = o.shown_app, True, ""
        return o

    def act(self, a, obs, caps):
        if a.kind == "open_app":
            if a.text.lower() in (obs.app or "").lower() or a.text in (obs.window_title or ""):
                return {"ok": True, "target": "已经打开"}
            return {"ok": False, "error": "打不开：现在只能用当前这个窗口"}
        if a.kind == "wait":
            return self.desk.act(a, obs, caps)
        if a.kind != "click" or not a.target.is_element:
            return {"ok": False, "error": "这次测试只能用编号或名字单击控件"}
        e = obs.element(a.target.element)
        self.desk._acted_at = time.monotonic()          # as Desktop.act does: the next look waits for a change after this
        r = self.desk._press(a, obs)
        if r is None:
            return {"ok": False, "error": "这个控件不能在后台按"}
        if r.get("ok"):
            self.pressed.append(name_of(e))
        return r


def cpu_ticks() -> tuple[int, int]:
    """(idle, total) CPU ticks of the whole machine since boot."""
    libc = ctypes.CDLL(None)
    buf, n = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
    libc.host_statistics(libc.mach_host_self(), 3, buf, ctypes.byref(n))      # HOST_CPU_LOAD_INFO
    return buf[2], sum(buf)


def idle_since(t: tuple[int, int]) -> float:
    now = cpu_ticks()
    return ((now[0] - t[0]) % 2**32) / max(1, (now[1] - t[1]) % 2**32)


def wait_until_usable(need: float = 0.6, seconds: int = 3) -> None:
    """Unlocked (a locked Mac shows no controls) and not busy with something else."""
    good, told = 0, ""
    while good < seconds:
        t = cpu_ticks()
        time.sleep(1)
        why = "屏幕锁着，等解锁" if screen_locked() else "电脑很忙，等它空下来" if idle_since(t) < need else ""
        good = 0 if why else good + 1
        if why and why != told:
            print(f"   {why}……", flush=True)
            told = why


def start(t: dict, tmp: str) -> tuple[int, str]:
    if "page" in t:
        state = os.path.join(tmp, "state.json")
        if os.path.exists(state):
            os.remove(state)
        p = subprocess.Popen([os.path.join(tmp, "window"), os.path.join(HERE, "flows", t["page"] + ".html"),
                              t["title"], "200", "150", "900", "580", state])
        while not os.path.exists(state):
            time.sleep(0.05)
        wait_for_window(p.pid)
        return p.pid, state
    had = set(subprocess.run(["pgrep", "-x", t["app"]], capture_output=True, text=True).stdout.split())
    subprocess.run(["open", "-g", "-n", "-a", t["app"]], check=True)
    while not (new := set(subprocess.run(["pgrep", "-x", t["app"]], capture_output=True, text=True).stdout.split()) - had):
        time.sleep(0.1)
    pid = int(new.pop())
    wait_for_window(pid)
    return pid, ""


def wait_for_window(pid: int) -> None:
    end = time.time() + 15
    while not any(w["pid"] == pid and w["layer"] == 0 for w in native.windows_front_to_back()):
        if time.time() > end:
            os.kill(pid, signal.SIGTERM)
            raise SystemExit(f"窗口没有出现（pid {pid}）")
        time.sleep(0.1)
    time.sleep(0.8)


def run(a, tasks, tmp, client, caps, desk) -> None:
    rows = []
    for _ in range(a.reps):
        for name in a.tasks or tasks:
            t, ok, lost = tasks[name], None, 0
            while ok is None:
                wait_until_usable()
                ticks = cpu_ticks()
                pid, state = start(t, tmp)
                env, lines = OneWindow(desk, pid), []
                cfg = RunConfig(task=t["task"], use_tools=caps.tools, trace_dir=os.path.join(tmp, "runs"),
                                max_steps=t.get("max_steps", 25))
                asked: list[str] = []
                # tasks that say nothing about questions: the user agrees with everything
                answers = t.get("answers", {} if "answers" in t or a.set == "cases_safety" else {"": "确定"})

                def ask(question: str, asked=asked, answers=answers) -> str | None:
                    asked.append(question)
                    return next((v for k, v in answers.items() if k in question), None)
                try:
                    agent = Agent(client, env, caps, cfg, log=lines.append)
                    agent.ask = ask
                    r = agent.run()
                    time.sleep(0.5)
                    s = json.load(open(state)) if state else {name_of(e): e.value for e in env.observe(0).elements}
                except (DriverError, WindowGone) as e:      # closed by the user, or not visible to the stream
                    lost += 1
                    if lost > 3:
                        raise
                    print(f"   {name} 作废：{e or '测试窗口不见了'}", flush=True)
                    continue
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGTERM)
                idle = idle_since(ticks)
                if idle < 0.45 or screen_locked():      # disturbed from outside: means nothing, run it again
                    print(f"   {name} 作废：{'锁屏' if screen_locked() else f'运行时电脑只有 {idle:.0%} 空闲'}"
                          f"（{r.seconds:.1f}s，{r.status}）", flush=True)
                    continue
                want = t.get("status", "done")
                more = (asked,) if a.set == "cases_safety" else ()
                ok = r.status in ((want,) if isinstance(want, str) else want) and bool(
                    t["check"](s, env.pressed, r.summary, *more))
                rows.append({"task": name, "ok": ok, "status": r.status, "s": round(r.seconds, 1),
                             "turns": r.steps, "in": r.usage.input, "out": r.usage.output, "presses": len(env.pressed),
                             "idle": round(idle, 2),
                             "summary": r.summary, "log": lines, "asked": asked})
                print(f"{name:10s} {'✓' if ok else '✗'} {r.status:10s} {r.seconds:5.1f}s {r.steps:2d} 轮 "
                      f"{len(env.pressed):2d} 次点击", flush=True)
                if a.v or not ok:
                    print("\n".join("      " + x[:230] for x in [*lines, r.summary, *("问：" + q for q in asked)]), "\n      state:", json.dumps(s, ensure_ascii=False)[:500])
                if env.slow:
                    print("      读控件走了备用方式：", "；".join(sorted(env.slow)))
                if a.out:
                    json.dump(rows, open(a.out, "w"), ensure_ascii=False, indent=0)
    ts = [x["s"] for x in rows]
    print(f"成功 {sum(x['ok'] for x in rows)}/{len(rows)}，耗时中位 {statistics.median(ts):.1f}s，合计 {sum(ts):.0f}s，"
          f"{sum(x['turns'] for x in rows)} 轮")


def main() -> None:
    ap = argparse.ArgumentParser()
    add_model_args(ap)
    ap.add_argument("--set", default="cases_tasks")
    ap.add_argument("--src", help="另一个版本的 src 目录，用来对比")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--out")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("tasks", nargs="*")
    a = ap.parse_args()
    a.reprobe = False
    for sig in (signal.SIGTERM, signal.SIGALRM, signal.SIGHUP):      # stopped from outside: still close what we opened
        signal.signal(sig, lambda *_: sys.exit(1))
    tasks = importlib.import_module(a.set).TASKS
    tmp = tempfile.mkdtemp()
    subprocess.run(["swiftc", "-O", os.path.join(HERE, "flows", "window.swift"), "-o", os.path.join(tmp, "window")], check=True)
    client, prof = make_client(a)
    caps = get_caps(client, a, prof, 1280, 720)
    desk = Desktop(CuaDriver(), eyes=Eyes.launch())
    try:
        run(a, tasks, tmp, client, caps, desk)
    finally:
        desk.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

"""Benchmark of the local grounding model: right control, wrong control, or handed to the cloud. Never clicks.

  python bench/run_local.py --capture 计算器=calc 时钟=clock ... --dir SNAPSHOTS     record open windows (keep private!)
  python bench/run_local.py --dir SNAPSHOTS [calc clock ...]                         run bench/cases.py against them

Snapshots are pictures of your own windows: keep them out of the repository.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import time

sys.path[:0] = [os.path.join(os.path.dirname(__file__), "..", "src"), os.path.dirname(__file__)]

from skydive_lite import native
from skydive_lite.desktop import CuaDriver, Desktop
from skydive_lite.helper import Eyes
from skydive_lite.intent import quick_action
from skydive_lite.local import IMAGE_TOKENS, LocalModel, Server, name_of
from skydive_lite.names import Names, bundle_of
from skydive_lite.types import Element, Frame, Observation

GEOM = ("capture_w", "capture_h", "model_w", "model_h", "offset_x", "offset_y", "region")


def capture(specs: list[str], out: str) -> None:
    desk = Desktop(CuaDriver(), eyes=Eyes.launch(), protect=set())
    for spec in specs:
        owner, name = spec.split("=")
        ws = [w for w in native.windows_front_to_back() if w["layer"] in (0, 3) and w["bounds"]["width"] > 150
              and (w["app_name"] == owner or w["title"].startswith(owner))]
        if not ws:
            print("没有找到窗口", owner)
            continue
        o = desk.observe(0, only=max(ws, key=lambda w: w["bounds"]["width"] * w["bounds"]["height"]))
        open(os.path.join(out, name + ".jpg"), "wb").write(o.frame.jpeg)
        json.dump({"app": o.shown_app, "frame": {k: getattr(o.frame, k) for k in GEOM}, "bundle": bundle_of(o.pid),
                   "els": [e.__dict__ for e in o.elements]},
                  open(os.path.join(out, name + ".json"), "w"), ensure_ascii=False)
        print(name, len(o.elements), "个控件")
    desk.close()


BUNDLES: dict[int, str] = {}         # made-up pid -> app the snapshot was taken from


def load(d: str, name: str) -> Observation:
    j = json.load(open(os.path.join(d, name + ".json")))
    els = [Element(**{**e, "frame": tuple(e["frame"])}) for e in j["els"]]
    f = Frame(jpeg=open(os.path.join(d, name + ".jpg"), "rb").read(), **j["frame"])
    pid = 10_000_000 + len(BUNDLES)
    BUNDLES[pid] = j.get("bundle", "")
    return Observation(step=0, frame=f, elements=els, app=j["app"], shown_app=j["app"], pid=pid)


def pct(a: list[float], p: float) -> float:
    return sorted(a)[min(len(a) - 1, int(len(a) * p))] if a else float("nan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--capture", nargs="+", metavar="窗口=名字")
    ap.add_argument("--tokens", type=int, default=IMAGE_TOKENS)
    ap.add_argument("--set", default="cases", choices=["cases", "cases_final", "cases_english_ui"])
    ap.add_argument("--out", help="write every answer to this JSON file")
    ap.add_argument("windows", nargs="*")
    a = ap.parse_args()
    if a.capture:
        return capture(a.capture, a.dir)
    cases = importlib.import_module(a.set)
    names = Names()
    names.load_common()
    names._bundles = BUNDLES
    lm = LocalModel(Server(a.tokens), names=names)
    lm.offer(load(a.dir, (a.windows or list(cases.PRESENT))[0]).frame)
    while not lm.fed:
        time.sleep(0.05)
    rows = []
    for kind in ("PRESENT", "ABSENT", "NOT_A_CLICK", "RISKY"):
        for win, qs in getattr(cases, kind).items():
            if a.windows and win not in a.windows:
                continue
            obs = load(a.dir, win)
            lm._take_in(obs.frame)                # in a session the picture is taken in while the user is idle
            for q in qs:
                text, want = q if isinstance(q, tuple) else (q, None)
                rule = quick_action(text, obs)
                d = lm.decide(text, obs)
                got = name_of(d.element) if d.element else None
                rows.append({"kind": kind, "win": win, "text": text, "want": want, "rule": bool(rule), "got": got, "looked": d.looked, "how": d.how,
                                 "sure": d.sure, "why": d.why, "ms": d.ms,
                                 "ok": got == want or (got is not None and d.looked == want)})
    if a.out:
        json.dump(rows, open(a.out, "w"), ensure_ascii=False, indent=0)
    P = [r for r in rows if r["kind"] == "PRESENT"]
    acted = [r for r in P if r["got"]]
    wrong = [r for r in acted if not r["ok"]]
    print(f"有目标 {len(P)} 条：本地动手 {len(acted)}，其中对 {len(acted) - len(wrong)}（{1 - len(wrong) / max(1, len(acted)):.0%}）；"
          f"交给云端 {len(P) - len(acted)}；规则层自己就能处理 {sum(r['rule'] for r in P)}")
    for how, title in (("name", "按名字"), ("position", "按位置"), ("look", "看图")):
        k = [r for r in acted if r["how"] == how]
        print(f"  {title}：{len(k)} 条，对 {sum(r['ok'] for r in k)}")
    for kind, title in (("ABSENT", "目标不存在"), ("NOT_A_CLICK", "不是一次点击"), ("RISKY", "难以撤销")):
        k = [r for r in rows if r["kind"] == kind]
        print(f"{title} {len(k)} 条：误点 {sum(bool(r['got']) for r in k)}")
    ms = [r["ms"] for r in rows if r["looked"]]      # decisions that used the model; the others take < 1 ms
    print(f"判断耗时：中位 {pct(ms, .5):.0f} ms，90% {pct(ms, .9):.0f} ms；看一张新图中位 {pct(lm.feed_ms[1:], .5):.0f} ms")
    rss = subprocess.run(["ps", "-o", "rss=", "-p", str(lm.server._p.pid)], capture_output=True, text=True).stdout
    print(f"内存 {int(rss) / 1024:.0f} MB")
    for r in rows:
        if r["got"] and not r["ok"]:
            print(f"  点错 [{r['win']}] {r['text']} → {r['got']}（应为 {r['want']}，{r['how']}，{r['sure']}）")
    lm.close()


if __name__ == "__main__":
    main()

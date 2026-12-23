"""`skydive-lite replay`: turns the record of a run into one self-contained page: what it saw, what it thought, what it
did, how long each part took."""
from __future__ import annotations

import base64
import glob
import html
import json
import os
import time
from typing import Any

from .agent import RUNS_DIR

STATUS = {"done": "做完了", "fail": "没能完成", "interrupted": "被你叫停", "needs_user": "等你处理", "max_steps": "步数用完", "stuck": "卡住了",
          "error": "出错", "no_action": "没有动作"}
CSS = """
:root{--paper:#faf7f1;--ink:#22201c;--soft:#8a837a;--line:#e6dfd3;--clay:#b95c40;--bad:#9b2c2c}
@media(prefers-color-scheme:dark){:root{--paper:#1c1b19;--ink:#ece7df;--soft:#978f85;--line:#35322d;--clay:#d98263;--bad:#e08080}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.65 -apple-system,"PingFang SC",sans-serif}
main{max-width:980px;margin:0 auto;padding:56px 28px 96px}h1{font-size:28px;line-height:1.35;margin:0 0 10px;text-wrap:balance}
.meta{color:var(--soft);font-size:14px;margin:0 0 6px}.end{margin:18px 0 44px;padding:16px 18px;border:1px solid var(--line);border-radius:14px}
.end b{color:var(--clay)}.step{display:grid;grid-template-columns:64px 1fr;gap:18px;padding:26px 0;border-top:1px solid var(--line)}
.n{font-variant-numeric:tabular-nums;color:var(--soft);font-size:14px;padding-top:3px}.say{margin:0 0 12px;max-width:62ch}
ul{list-style:none;margin:0 0 14px;padding:0}li{padding:3px 0 3px 18px;position:relative;font-size:15px}
li:before{content:"";position:absolute;left:0;top:13px;width:7px;height:7px;border-radius:50%;background:var(--clay)}
li.no{color:var(--bad)}li.no:before{background:var(--bad)}li.ask:before{background:none;border:2px solid var(--clay)}
small{color:var(--soft)}img{display:block;max-width:100%;max-height:480px;border-radius:10px;border:1px solid var(--line)}
@media(max-width:640px){main{padding:32px 18px 64px}.step{grid-template-columns:1fr;gap:6px}}
"""


def latest() -> str:
    runs = sorted(glob.glob(os.path.join(RUNS_DIR, "*.jsonl")), key=os.path.getmtime)
    if not runs:
        raise SystemExit("还没有运行记录。")
    return runs[-1]


def read(path: str) -> list[dict[str, Any]]:
    out = []
    for ln in open(path, encoding="utf-8"):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue                    # the last line of a run that was killed
    return out


def _action(e: dict[str, Any]) -> str:
    r = e.get("result") or {}
    r = r if isinstance(r, dict) else {}
    note = r.get("target") or r.get("dry_run") or "" if r.get("ok") else r.get("error") or "失败"
    return (f"<li{'' if r.get('ok') else ' class=no'}>{html.escape(str(e.get('action', '')))} "
            f"<small>{html.escape(str(note)[:200])} · {e.get('ms', 0)} 毫秒</small></li>")


def render(events: list[dict[str, Any]], frames: str = "") -> str:
    start = next((e for e in events if e["event"] == "run_start"), {})
    end = next((e for e in reversed(events) if e["event"] == "run_end"), {})
    steps: dict[int, dict[str, Any]] = {}
    for e in events:
        if e.get("step") is None:
            continue
        s = steps.setdefault(int(e["step"]), {"say": "", "does": [], "model": None, "look": None})
        kind = e["event"]
        if kind == "action":
            s["does"].append(_action(e))
        elif kind == "response":
            s["say"], s["model"] = e.get("text") or "", e.get("latency")
        elif kind == "observe":
            s["look"] = e.get("ms")
        elif kind in ("confirm", "question"):
            said = "没有回答" if e.get("answer") is None else e.get("answer") or "（刚同意过）"
            s["does"].append(f"<li class=ask>问你：{html.escape(str(e.get('question')))} <small>你：{html.escape(str(said))}</small></li>")
        elif kind == "interject":
            s["does"].append(f"<li class=ask>你插话：{html.escape(str(e.get('text')))}</li>")
        elif kind in ("blocked", "error"):
            s["does"].append(f"<li class=no>{html.escape(str(e.get('reason') or e.get('error')))}</li>")
    out = []
    for n, s in sorted(steps.items()):
        pic = os.path.join(frames, f"{n - 1:03d}.jpg") if frames else ""        # what the model saw before this step
        img = ""
        if pic and os.path.exists(pic):
            img = f'<img alt="第 {n} 步时的画面" src="data:image/jpeg;base64,{base64.b64encode(open(pic, "rb").read()).decode()}">'
        cost = " · ".join(t for t in (f"模型 {s['model']:.1f} 秒" if s["model"] else "", f"看画面 {s['look'] / 1000:.1f} 秒" if s["look"] else "") if t)
        out.append(f'<section class=step><div class=n>{n}<br><small>{cost}</small></div><div>'
                   + (f"<p class=say>{html.escape(s['say'])}</p>" if s["say"] else "")
                   + (f"<ul>{''.join(s['does'])}</ul>" if s["does"] else "") + img + "</div></section>")
    task = str(start.get("task") or "一次运行").split("\n")[0]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(start.get("t", 0)))
    status = STATUS.get(str(end.get("status")), "没有正常结束")
    return (f"<!doctype html><html lang=zh><meta charset=utf-8><meta name=viewport content='width=device-width'><title>{html.escape(task[:60])}</title>"
            f"<style>{CSS}</style><main><h1>{html.escape(task)}</h1><p class=meta>{when} · {end.get('steps', len(steps))} 步 · {end.get('seconds', '?')} 秒</p>"
            f"<div class=end><b>{status}</b>　{html.escape(str(end.get('summary') or ''))}</div>{''.join(out)}"
            + ("" if frames else "<p class=meta>这次没有保存画面。运行时加 --keep-frames 就会存下来。</p>") + "</main></html>")


def main(path: str | None, out: str | None) -> str:
    path = os.path.expanduser(path) if path else latest()
    if not os.path.exists(path):
        raise SystemExit(f"找不到这个文件：{path}")
    frames = path.removesuffix(".jsonl") + "-frames"
    out = os.path.expanduser(out) if out else path.removesuffix(".jsonl") + ".html"
    with open(out, "w", encoding="utf-8") as f:
        f.write(render(read(path), frames if os.path.isdir(frames) else ""))
    return out

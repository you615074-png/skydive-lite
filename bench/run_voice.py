"""Speech test: synthetic Chinese speech is played to the real voice input at normal speed; nothing is clicked.

    python bench/run_voice.py [--set dev|final|final2|final3] [--kind short,long,pause,chatter] [--engine system|whisper] [--jobs 5]
                              [--voices T,M,...] [--every N] [-v]

Prints how many utterances were understood and how long after the last sound the text was there. Run with --jobs 1
for the times; several streams at once slow each other down.
"""
from __future__ import annotations

import argparse
import array
import contextlib
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import wave
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "src"), HERE]

import cases_voice as cases

from skydive_lite.cli import add_model_args, make_client
from skydive_lite.hear import Lexicon
from skydive_lite.helper.ears import Ears
from skydive_lite.intent import is_exit, is_stop, quick_action
from skydive_lite.live import FRAME, RATE, Inbox, Transcriber, VoiceInput, find_whisper_model, rms
from skydive_lite.types import Element, Observation

# name: (macOS voice, words per minute, ffmpeg filter). Eddy, Reed and the like are left out: they sound so
# mechanical that whisper large does not understand them either.
NOISE = "anoisesrc=color=pink:amplitude=0.02:sample_rate=22050[n];[0][n]amix=inputs=2:duration=first:normalize=0"
VOICES = {
    "T": ("Tingting", 0, ""), "M": ("Meijia", 0, ""), "F": ("Tingting", 240, ""),
    "L": ("Meijia", 0, "asetrate=22050*0.84,aresample=22050,atempo=1.1"), "N": ("Tingting", 150, NOISE),
}
LABELS = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "Add", "Subtract", "Multiply", "Divide", "Equals", "Percent",
          "Point", "All Clear", "Change Sign", "Save", "Cancel", "OK", "Search", "Back"]
SCREEN = Observation(step=0, frame=None, app="Calculator", elements=[
    Element(i + 1, "AXButton", label, None, (10 * i, 0, 9, 9)) for i, label in enumerate(LABELS)])


# ------------------------------------------------------------------ judging
def _number(m: re.Match[str]) -> str:
    s, digits = m.group(0), "零一二三四五六七八九"
    if not re.search("[十百]", s):
        return "".join(str(digits.index(c)) for c in s)
    total = 0
    if "百" in s:
        h, s = s.split("百", 1)
        total = 100 * (digits.index(h[-1]) if h else 1)
    if "十" in s:
        t, s = s.split("十", 1)
        total += 10 * (digits.index(t[-1]) if t else 1)
    return str(total + (digits.index(s[-1]) if s else 0))


def norm(t: str) -> str:
    """One spelling for the same thing: "乘以五" = "×5", "三点" = "3:00", "百分之三十" = "30%"."""
    t = t.lower().replace("两", "二")
    t = re.sub(r"百分之([零一二三四五六七八九十]+|\d+)", r"\1%", t)
    t = re.sub(r"[零一二三四五六七八九十百]+", _number, t)
    t = re.sub(r"(\d+)[:：]00", r"\1点", t)
    for a, b in (("乘以", "×"), ("乘", "×"), ("除以", "÷"), ("加", "+"), ("减", "-"), ("−", "-")):
        t = t.replace(a, b)
    return re.sub(r"[\s，。！？、,.!?；;：:\"“”]+", "", t)


def action(t: str) -> str | None:
    return "exit" if is_exit(t) else "stop" if is_stop(t) else repr(a) if (a := quick_action(t, SCREEN)) else None


def keywords_in(groups: list[list[str]], text: str) -> bool:
    n = norm(text)
    return all(any(norm(k) in n for k in g) for g in groups)


# ------------------------------------------------------------------ audio
def make(path: str, text: str, voice: str) -> None:
    name, rate, fx = VOICES[voice]
    raw = path + ".aiff"
    subprocess.run(["say", "-v", name, *(["-r", str(rate)] if rate else []), "-o", raw, text], check=True)
    flt = ["-filter_complex", fx] if fx == NOISE else ["-af", fx] if fx else []
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, *flt, "-ar", str(RATE), "-ac", "1", "-c:a",
                    "pcm_s16le", path], check=True)
    os.remove(raw)


def speech_end(pcm: bytes) -> float:
    """Seconds until the last audible sound."""
    n = 320                                                 # 10 ms
    e = [rms(pcm[i:i + n]) for i in range(0, len(pcm) - n, n)]
    limit = 0.08 * max(e)
    return (max(i for i, x in enumerate(e) if x > limit) + 1) / 100


class Played:
    """The clip with a quiet room around it, delivered at the speed of speech."""

    def __init__(self, pcm: bytes, before: float = 0.5, after: float = 1.0):
        room = array.array("h", [(i * 7919) % 25 - 12 for i in range(RATE)]).tobytes()
        self.pcm = room[:int(before * RATE) * 2] + pcm + room[:int(after * RATE) * 2]
        self.end = before + speech_end(pcm)
        self.t0 = 0.0

    def __iter__(self):
        self.t0 = time.time()
        for i in range(0, len(self.pcm) - FRAME * 2 + 1, FRAME * 2):
            time.sleep(max(0.0, self.t0 + (i / 2 + FRAME) / RATE - time.time()))
            yield self.pcm[i:i + FRAME * 2]


# ------------------------------------------------------------------ run
def listen(engine, clip: dict, second=None) -> dict:
    with wave.open(clip["path"]) as w:
        src = Played(w.readframes(w.getnframes()))
    inbox = Inbox()
    v = VoiceInput(inbox, engine, src, log=lambda s: None, second=second)
    lex = Lexicon(SCREEN)
    v.lexicon = lambda: lex
    v.run()
    # what is left once the speaker has finished: parts that a longer version replaced are gone
    said = [u for i, u in enumerate(inbox.log) if not (u.more and any(x.whole for x in inbox.log[i + 1:i + 2]))]
    cmds = [u.text for u in said if action(u.text)]
    heard = " + ".join(u.text for u in said)
    if clip["kind"] == "short":
        ok = [action(t) for t in cmds] == [action(clip["text"])] and len(said) == 1
    elif clip["kind"] == "long":
        ok = keywords_in(clip["keys"], heard) and all(norm(c) in norm(clip["text"]) for c in cmds)
    elif clip["kind"] == "pause":
        ok = [action(t) for t in cmds] == [action(t) for t in clip["cmds"]] and keywords_in(clip["keys"], heard)
    else:
        ok = not cmds
    ms = round((said[-1].t_ready - src.t0 - src.end) * 1000) if said else None
    note = "".join(u.hint() for u in said if not action(u.text)) if second is not None else ""
    return {"note": note, **{k: clip[k] for k in ("kind", "voice", "text")}, "heard": heard, "ok": ok, "ms": ms, "cmds": cmds,
            "alt": said[-1].alt if said else "", "log": [u.text for u in inbox.log]}


def understood(client, row: dict) -> str:
    """What the cloud model takes the sentence to be. Commands that were already executed count as understood."""
    r = client.chat([{"role": "system", "content": "用户在用语音操作电脑。写出用户原本说的那句话，只输出这句话。"},
                     {"role": "user", "content": row["heard"].replace(" + ", "，") + "\n" + row["note"]}], max_tokens=80)
    return "，".join(row["cmds"]) + "，" + r.text.strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="dev", choices=["dev", "final", "final2", "final3"])
    ap.add_argument("--kind", default="short,long,pause,chatter")
    ap.add_argument("--engine", default="system", choices=["system", "whisper"])
    ap.add_argument("--voices", default=",".join(VOICES))
    ap.add_argument("--jobs", type=int, default=5)
    ap.add_argument("--second", action="store_true", help="with whisper as second opinion, as in a real session")
    ap.add_argument("--every", type=int, default=1, help="only every Nth clip")
    ap.add_argument("--out")
    ap.add_argument("-v", action="store_true", help="show the right ones too")
    ap.add_argument("--understood", action="store_true",
                    help="also ask the cloud model (--provider, --model) what was said, given what it gets in a session")
    add_model_args(ap)
    a = ap.parse_args()
    up = a.set.upper()
    clips = []
    for kind in a.kind.split(","):
        for i, c in enumerate(getattr(cases, f"{up}_{kind.upper()}")):
            for v in a.voices.split(","):
                clips.append({"kind": kind, "voice": v, "text": c if isinstance(c, str) else c[0], "id": f"{kind}{i}{v}",
                              "keys": list(c[1:]) if kind == "long" else list(c[2:]) if kind == "pause" else [],
                              "cmds": c[1] if kind == "pause" else []})
    clips = clips[::a.every]
    engines = []
    second = None
    with tempfile.TemporaryDirectory() as tmp:
        for c in clips:
            c["path"] = os.path.join(tmp, c["id"] + ".wav")
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda c: make(c["path"], c["text"], c["voice"]), clips))
        try:
            for _ in range(a.jobs):
                if a.engine == "system":
                    e = Ears.launch()
                    if e is None:
                        raise SystemExit(Ears.why)
                else:
                    e = Transcriber(find_whisper_model() or "")
                    e.start()
                engines.append(e)
            if a.second:
                second = Transcriber(find_whisper_model() or "")
                second.start()
                engines.append(second)
            with ThreadPoolExecutor(a.jobs) as pool:
                rows = [r for part in pool.map(lambda k: [listen(engines[k], c, second) for c in clips[k::a.jobs]],
                                               range(a.jobs))
                        for r in part]
        finally:
            for e in engines:
                with contextlib.suppress(Exception):
                    e.close()
    for r in sorted(rows, key=lambda r: (r["kind"], r["text"], r["voice"])):
        if a.v or not r["ok"]:
            print(f"{'✓' if r['ok'] else '✗'} {r['voice']} {r['text']} | {r['heard']} | {r['alt']} | {r['cmds']} {r['ms']} ms"
                  + (f" | 过程 {r['log']}" if r["kind"] == "pause" else ""))
    by = defaultdict(list)
    for r in rows:
        by[r["kind"], "all"].append(r)
        by[r["kind"], r["voice"]].append(r)
    for (kind, v), rs in sorted(by.items()):
        ms = sorted(r["ms"] for r in rs if r["ms"] is not None)
        if v == "all":
            print(f"{kind}: {sum(r['ok'] for r in rs)}/{len(rs)} = {sum(r['ok'] for r in rs) / len(rs):.0%}"
                  + (f"，说完→文字 中位 {statistics.median(ms):.0f} ms，90% 在 {ms[int(len(ms) * .9)]} ms 内" if ms else ""), end="  ")
            print({x: f"{sum(r['ok'] for r in q)}/{len(q)}" for (k, x), q in sorted(by.items()) if k == kind and x != "all"})
    if a.understood:
        client, _ = make_client(a)
        rows_ = [r for r in rows if r["kind"] == "long"]
        with ThreadPoolExecutor(8) as pool:
            told = list(pool.map(lambda r: understood(client, r), rows_))
        keys = {c["text"]: c["keys"] for c in clips}
        bad = [(r, t) for r, t in zip(rows_, told, strict=True) if not keywords_in(keys[r["text"]], t)]
        print(f"大模型听懂：{len(rows_) - len(bad)}/{len(rows_)} = {1 - len(bad) / len(rows_):.0%}")
        for r, t in bad:
            print(f"  ✗ {r['voice']} {r['text']} | {r['heard']} {r['note']} | 理解成 {t}")
    if a.out:
        json.dump(rows, open(a.out, "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()

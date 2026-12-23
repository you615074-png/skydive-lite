"""Capability probe (docs/DESIGN.md §6.5): vision? tool calling? which coordinate convention, how accurate?

Uses synthetic images built locally with random content, so a model cannot pass by guessing.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import coords
from .codec import TOOL_SPECS, DecodeError, coord_sentence, decode_tool_call
from .imaging import Canvas
from .providers import OpenAICompat, ProviderError, image_part
from .types import Capabilities

COLORS = {"red": (220, 40, 40), "green": (40, 170, 60), "blue": (40, 80, 220), "yellow": (240, 200, 20)}
CN = {"red": "红", "green": "绿", "blue": "蓝", "yellow": "黄"}
CACHE_DIR = os.path.expanduser("~/.cache/skydive-lite/caps")
CACHE_TTL = 7 * 86400


@dataclass
class ProbeReport:
    caps: Capabilities
    calls: int
    seconds: float
    log: list[str]


def cache_path(base_url: str, model: str, img_w: int, img_h: int, codec: str = "auto") -> str:
    # The coordinate convention a model uses can differ between tool calls and text commands
    # (DeepSeek: pixels via tools, 0-1000 via text), so the codec is part of the key.
    h = hashlib.sha256(f"{base_url}|{model}|{img_w}x{img_h}|{codec}".encode()).hexdigest()[:16]
    return os.path.join(CACHE_DIR, h + ".json")


def load_cached(base_url: str, model: str, img_w: int, img_h: int, codec: str = "auto") -> Capabilities | None:
    p = cache_path(base_url, model, img_w, img_h, codec)
    if os.path.exists(p) and time.time() - os.path.getmtime(p) < CACHE_TTL:
        try:
            return Capabilities.from_json(json.load(open(p)))
        except (OSError, ValueError, TypeError):
            return None
    return None


def save_cached(base_url: str, model: str, img_w: int, img_h: int, caps: Capabilities, codec: str = "auto") -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    json.dump(caps.to_json(), open(cache_path(base_url, model, img_w, img_h, codec), "w"), ensure_ascii=False, indent=1)


def _ask(client: OpenAICompat, png: bytes, prompt: str, **kw) -> tuple[str, list]:
    if kw.get("tools") is None:
        kw.pop("tools", None)
    r = client.chat([{"role": "user", "content": [image_part(png, "image/png"), {"type": "text", "text": prompt}]}],
                    max_tokens=kw.pop("max_tokens", 400), **kw)
    return r.text, r.tool_calls


def probe_vision(client: OpenAICompat, rng: random.Random, log: Callable[[str], None]) -> tuple[bool, int]:
    calls = 0
    for _ in range(2):
        color = rng.choice(list(COLORS))
        cv = Canvas(480, 320)
        cv.rect(rng.randint(40, 200), rng.randint(40, 120), 200, 160, COLORS[color])
        try:
            text, _ = _ask(client, cv.png(), "图片中间那个大色块是什么颜色？只用一个英文单词回答：red、green、blue 或 yellow。")
        except ProviderError as e:
            log(f"vision: request rejected ({e.status}): {str(e)[:200]}")
            return False, calls + 1
        calls += 1
        ans = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).lower()
        got = [c for c in COLORS if c in ans] or [c for c in COLORS if CN[c] in ans]
        log(f"vision: truth={color} answer={text.strip()[:60]!r}")
        if got[:1] != [color]:
            return False, calls
    return True, calls


def probe_tools(client: OpenAICompat, log: Callable[[str], None]) -> tuple[bool, int]:
    try:
        r = client.chat([{"role": "user", "content": "这是工具调用测试。请直接调用 done 工具，summary 填 ok。"}],
                        tools=TOOL_SPECS, max_tokens=300)
    except ProviderError as e:
        log(f"tools: request rejected ({e.status}): {str(e)[:200]}")
        return False, 1
    ok = any(c["name"] == "done" for c in r.tool_calls)
    log(f"tools: tool_calls={[c['name'] for c in r.tool_calls]} text={r.text.strip()[:60]!r}")
    return ok, 1


def _place(rng: random.Random, w: int, h: int, n: int, size: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    while len(out) < n:
        x, y = rng.randint(size, w - 2 * size), rng.randint(size, h - 2 * size)
        if all(abs(x - a) > 2 * size and abs(y - b) > size for a, b in out) and abs(x / w - y / h) > 0.08:
            out.append((x, y))
    return out


CLICK_SPEC = next(t for t in TOOL_SPECS if t["function"]["name"] == "click")


def _xy_from_answer(text: str, tool_calls: list) -> tuple[float, float] | None:
    for c in tool_calls or []:
        try:
            a = decode_tool_call(c["name"], c["arguments"])
        except DecodeError:
            continue
        if a.target and a.target.is_point:
            return a.target.x, a.target.y  # type: ignore[return-value]
    body = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    nums = re.findall(r"-?\d+(?:\.\d+)?", body.split("click")[-1] if "click" in body else body)
    return (float(nums[0]), float(nums[1])) if len(nums) >= 2 else None


def probe_grounding(client: OpenAICompat, rng: random.Random, img_w: int, img_h: int,
                    log: Callable[[str], None], use_tools: bool = False) -> tuple[Capabilities, int]:
    """Ask for the centre of 4 coloured squares; infer the coordinate convention and accuracy."""
    size = max(40, img_w // 24)
    pos = _place(rng, img_w, img_h, 4, size)
    cv = Canvas(img_w, img_h)
    # distractor bars so the image is not trivially empty
    for _ in range(6):
        cv.rect(rng.randint(0, img_w - 200), rng.randint(0, img_h - 20), 200, 14, (190, 190, 190))
    names = list(COLORS)
    rng.shuffle(names)
    truth: dict[str, tuple[float, float]] = {}
    for name, (x, y) in zip(names, pos):
        cv.rect(x, y, size, size, COLORS[name])
        truth[name] = (x + size / 2, y + size / 2)
    png = cv.png()
    outs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    calls = 0
    for name in names:
        ask = f"点击{CN[name]}色（{name}）方块的中心。"
        if use_tools:
            prompt = f"{coord_sentence(img_w, img_h)}请调用 click 工具，用 x、y {ask}"
        else:
            prompt = f"{coord_sentence(img_w, img_h)}{ask}只输出一行，格式严格为：click @x,y"
        try:
            text, tcalls = _ask(client, png, prompt, tools=[CLICK_SPEC] if use_tools else None)
        except ProviderError as e:
            log(f"grounding: request failed: {str(e)[:200]}")
            calls += 1
            continue
        calls += 1
        xy = _xy_from_answer(text, tcalls)
        shown = tcalls[0]["arguments"] if tcalls else re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        log(f"grounding: {name} truth=({truth[name][0]:.0f},{truth[name][1]:.0f}) answer={shown[:80]!r}")
        if xy:
            outs.append((xy, truth[name]))
    caps = Capabilities()
    if len(outs) < 2:
        caps.notes.append(f"grounding: only {len(outs)}/4 parseable answers")
        caps.coord_mode, caps.grounding_err_px = "pixel", None
        return caps, calls

    def err(sx: float, sy: float) -> tuple[float, int]:
        ds = [((o[0] * sx - t[0]) ** 2 + (o[1] * sy - t[1]) ** 2) ** 0.5 for o, t in outs]
        inside = sum(1 for (o, t) in outs if abs(o[0] * sx - t[0]) <= size * 0.75 and abs(o[1] * sy - t[1]) <= size * 0.75)
        return sum(ds) / len(ds), inside

    cands: dict[str, tuple[float, float]] = {m: coords.convention_scale(m, img_w, img_h) for m in coords.CONVENTIONS}
    if len(outs) >= 3:
        with contextlib.suppress(ValueError):
            cands["fitted"] = (coords.fit_scale([(o[0], t[0]) for o, t in outs]),
                               coords.fit_scale([(o[1], t[1]) for o, t in outs]))
    scored = {m: (*err(*s), s) for m, s in cands.items()}
    # prefer a named convention when it is (almost) as good as the free fit
    best_named = min((m for m in scored if m != "fitted"), key=lambda m: scored[m][0])
    best = best_named
    if "fitted" in scored and scored["fitted"][0] < scored[best_named][0] * 0.6 and scored[best_named][1] < len(outs):
        best = "fitted"
    e, inside, (sx, sy) = scored[best]
    if len(outs) < 3 and inside < len(outs):            # two answers prove a convention only if both hit their squares
        caps.notes.append("grounding: only 2/4 parseable answers, and they do not agree on a convention")
        return caps, calls
    caps.coord_mode, caps.grounding_err_px = best, round(e, 1)
    caps.coord_sx, caps.coord_sy = sx / img_w, sy / img_h     # stored relative to image size
    caps.notes.append(f"grounding: mode={best} mean_err={e:.1f}px inside={inside}/{len(outs)} "
                      + " ".join(f"{m}:{v[0]:.0f}px" for m, v in scored.items()))
    return caps, calls


def run_probe(client: OpenAICompat, img_w: int = 1280, img_h: int = 720, seed: int | None = None,
              verbose: Callable[[str], None] | None = None, codec: str = "auto") -> ProbeReport:
    """codec: "auto" (tools if supported), "tools" or "text" — grounding is measured with that codec."""
    rng = random.Random(seed)
    log_lines: list[str] = []

    def log(s: str) -> None:
        log_lines.append(s)
        if verbose:
            verbose(s)

    t0 = time.time()
    vision, n1 = probe_vision(client, rng, log)
    tools, n2 = probe_tools(client, log)
    calls = n1 + n2
    if vision:
        use_tools = tools if codec == "auto" else (codec == "tools" and tools)
        caps, n3 = probe_grounding(client, rng, img_w, img_h, log, use_tools=use_tools)
        calls += n3
    else:
        caps = Capabilities()
    caps.vision, caps.tools = vision, tools
    caps.notes = [*caps.notes, *[s for s in log_lines if s.startswith(("vision: request", "tools: request"))]]
    return ProbeReport(caps=caps, calls=calls, seconds=time.time() - t0, log=log_lines)

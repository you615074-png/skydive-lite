import argparse
import dataclasses
import hashlib
import json
import os
import re
import sys
import threading
import time

import pytest

from skydive_lite import coords
from skydive_lite.agent import Agent, RunConfig
from skydive_lite.codec import DecodeError, decode_line, decode_text, decode_tool_call
from skydive_lite.desktop import select_elements
from skydive_lite.imaging import Canvas, png_size
from skydive_lite.probe import probe_grounding
from skydive_lite.providers import ChatResult, parse_usage
from skydive_lite.types import Action, Capabilities, Element, Frame, Observation, Target, Usage

# ------------------------------------------------------------------ coords


def frame(cw=1920, ch=1080, mw=1280, mh=720):
    return Frame(jpeg=b"x", capture_w=cw, capture_h=ch, model_w=mw, model_h=mh)


@pytest.mark.parametrize("mode,raw,expect", [
    ("pixel", (640, 360), (960, 540)),
    ("norm1000", (500, 500), (960, 540)),
    ("norm1", (0.5, 0.5), (960, 540)),
    ("pixel", (0, 0), (0, 0)),
])
def test_raw_to_capture(mode, raw, expect):
    assert coords.raw_to_capture(*raw, Capabilities(coord_mode=mode), frame()) == expect


def test_retina_capture():
    # 2x display: capture 2880x1800, model 1280x800
    f = frame(2880, 1800, 1280, 800)
    assert coords.raw_to_capture(640, 400, Capabilities(), f) == (1440, 900)


def test_fitted_mode():
    caps = Capabilities(coord_mode="fitted", coord_sx=0.001, coord_sy=0.001)
    assert coords.raw_to_capture(500, 500, caps, frame()) == (960, 540)


def test_out_of_bounds_rejected():
    with pytest.raises(coords.OutOfBounds):
        coords.raw_to_capture(1300, 10, Capabilities(), frame())
    with pytest.raises(coords.OutOfBounds):
        coords.raw_to_capture(-1, 10, Capabilities(), frame())


def test_fit_scale():
    assert coords.fit_scale([(100, 128), (500, 640)]) == pytest.approx(1.28)

# ------------------------------------------------------------------ line protocol


@pytest.mark.parametrize("line,desc", [
    ("click #12", "click #12"),
    ("click @640,300", "click @640,300"),
    ("click @(640, 300)", "click @640,300"),
    ("click #3 x2", "double_click #3"),
    ("click #3 right", "right_click #3"),
    ('type #3 "北京天气" enter', "type #3 '北京天气' enter"),
    ('type "hello"', "type 'hello'"),
    ("type hello world", "type 'hello world'"),
    ("key cmd+s", "key cmd+s"),
    ("scroll down", "scroll down 3"),
    ("scroll #5 up 2", "scroll #5 up 2"),
    ("drag #4 -> @800,200", "drag #4 -> @800,200"),
    ('open "Safari"', "open_app Safari"),
    ("open Calculator", "open_app Calculator"),
    ("wait 500", "wait 500"),
    ('done "结果是 7006652"', "done 结果是 7006652"),
    ("fail 找不到按钮", "fail 找不到按钮"),
    ("- click #7", "click #7"),
    ("1. click #7", "click #7"),
    ("`click #7`", "click #7"),
    ("click(640, 300)", "click @640,300"),
    ("click(start_box='(100,200)')", "click @100,200"),
])
def test_decode_line(line, desc):
    a = decode_line(line)
    assert a is not None, line
    assert a.describe() == desc


@pytest.mark.parametrize("line", ["", "我先打开计算器。", "点击按钮", "click", "click somewhere"])
def test_decode_line_non_commands(line):
    assert decode_line(line) is None


def test_decode_text_mixed_prose_and_think():
    text = "<think>想一想 click #99</think>\n我先点 7：\nclick #5\nclick #6\n然后\nclick nowhere\n"
    actions, bad = decode_text(text)
    assert [a.describe() for a in actions] == ["click #5", "click #6"]
    assert bad == ["click nowhere"]


def test_decode_text_stops_at_done():
    actions, _ = decode_text('click #1\ndone "ok"\nclick #2')
    assert [a.kind for a in actions] == ["click", "done"]


def test_decode_text_prefers_last_code_block():
    actions, _ = decode_text("例子：\n```\nclick #1\n```\n实际：\n```\nclick #2\n```")
    assert [a.describe() for a in actions] == ["click #2"]


def test_decode_embedded_json():
    actions, _ = decode_text('<tool_call>{"name": "click", "arguments": {"element": 4}}</tool_call>')
    assert [a.describe() for a in actions] == ["click #4"]

# ------------------------------------------------------------------ tool calls


@pytest.mark.parametrize("name,args,desc", [
    ("click", {"element": 3}, "click #3"),
    ("click", {"x": 10, "y": 20, "count": 2}, "double_click @10,20"),
    ("click", {"coordinate": [10, 20], "button": "right"}, "right_click @10,20"),
    ("click", '{"element": "#7"}', "click #7"),
    ("type", {"text": "abc", "submit": True}, "type 'abc' enter"),
    ("key", {"combo": "cmd+a"}, "key cmd+a"),
    ("press_key", {"key": "s", "modifiers": ["cmd"]}, "key cmd+s"),
    ("scroll", {"direction": "down"}, "scroll down 3"),
    ("drag", {"from_element": 1, "to_x": 5, "to_y": 6}, "drag #1 -> @5,6"),
    ("open_app", {"name": "Safari"}, "open_app Safari"),
    ("done", {"summary": "ok"}, "done ok"),
])
def test_decode_tool_call(name, args, desc):
    assert decode_tool_call(name, args).describe() == desc


@pytest.mark.parametrize("name,args", [("click", {}), ("type", {}), ("teleport", {}), ("click", "{bad json")])
def test_decode_tool_call_errors(name, args):
    with pytest.raises(DecodeError):
        decode_tool_call(name, args)

# ------------------------------------------------------------------ misc units


def test_canvas_png():
    c = Canvas(30, 20)
    c.rect(5, 5, 10, 10, (255, 0, 0))
    data = c.png()
    assert png_size(data) == (30, 20)


def test_parse_usage_variants():
    assert parse_usage({"prompt_tokens": 10, "completion_tokens": 2,
                        "prompt_tokens_details": {"cached_tokens": 4}}).__dict__ == {"input": 10, "cached": 4, "output": 2}
    assert parse_usage({"prompt_tokens": 10, "prompt_cache_hit_tokens": 7}).cached == 7


def test_select_elements_filters_and_numbers():
    raw = [
        {"role": "AXWindow", "frame": {"x": 0, "y": 0, "w": 100, "h": 100}},
        {"role": "AXButton", "label": "7", "frame": {"x": 10, "y": 10, "w": 40, "h": 40}, "element_token": "s:1"},
        {"role": "AXMenuItem", "label": "Quit", "frame": None},                     # closed menu: no frame
        {"role": "AXButton", "label": "dup", "frame": {"x": 10, "y": 10, "w": 40, "h": 40}},  # same box
        {"role": "AXButton", "label": "off", "frame": {"x": 5000, "y": 10, "w": 40, "h": 40}},
        {"role": "AXButton", "label": "disabled", "enabled": False, "frame": {"x": 60, "y": 10, "w": 40, "h": 40}},
        {"role": "AXSecureTextField", "label": "密码", "value": "hunter2", "frame": {"x": 10, "y": 60, "w": 80, "h": 20}},
        {"role": "AXStaticText", "frame": {"x": 10, "y": 90, "w": 80, "h": 20}},       # empty text
    ]
    els = select_elements(raw, 2.0, 4000, 4000, pid=1)
    assert [(e.idx, e.label) for e in els] == [(1, "7"), (2, "密码")]
    assert els[0].frame == (20, 20, 80, 80)            # scaled points -> pixels
    assert els[1].value == "••••"                      # password never leaves the machine

# ------------------------------------------------------------------ probe with a fake model


class FakeGrounder:
    """Answers grounding questions in 0-1000 normalised coordinates, like several Chinese VLMs do."""

    def __init__(self, truths):
        self.truths = truths

    def chat(self, messages, **kw):
        prompt = messages[-1]["content"][-1]["text"]
        name = re.search(r"（(\w+)）方块", prompt).group(1)
        x, y = self.truths[name]
        return ChatResult(text=f"click @{x / 1280 * 1000:.0f},{y / 720 * 1000:.0f}", tool_calls=[], usage=Usage(),
                          latency_s=0)


def test_probe_detects_norm1000(monkeypatch):
    import random

    import skydive_lite.probe as probe_mod

    rng = random.Random(3)
    captured = {}
    orig_rect = probe_mod.Canvas.rect

    def spy_rect(self, x, y, w, h, rgb):
        for name, col in probe_mod.COLORS.items():
            if col == rgb:
                captured[name] = (x + w / 2, y + h / 2)
        return orig_rect(self, x, y, w, h, rgb)

    monkeypatch.setattr(probe_mod.Canvas, "rect", spy_rect)
    fake = FakeGrounder(captured)
    caps, calls = probe_grounding(fake, rng, 1280, 720, log=lambda s: None)
    assert calls == 4
    assert caps.coord_mode == "norm1000"
    assert caps.grounding_err_px < 2

# ------------------------------------------------------------------ agent loop with fakes


class FakeEnv:
    def __init__(self):
        self.acted = []

    def observe(self, step):
        return Observation(step=step, frame=Frame(jpeg=b"\xff\xd8jpeg", capture_w=1920, capture_h=1080,
                                                 model_w=1280, model_h=720), app="Calculator", changed=True)

    def act(self, a, obs, caps):
        self.acted.append(a.describe())
        return {"ok": True}

    def settle(self, last):
        pass


class ScriptBrain:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def chat(self, messages, tools=None, **kw):
        self.requests.append(json.loads(json.dumps(messages)))
        r = self.replies.pop(0)
        return r


def _tc(name, args, i):
    return {"id": f"c{i}", "name": name, "arguments": json.dumps(args)}


def test_agent_tool_mode_runs_and_answers_every_tool_call(tmp_path):
    replies = [
        ChatResult("", [_tc("click", {"element": 1}, 1), _tc("click", {"element": 2}, 2)], Usage(10, 0, 5), 0.1,
                   raw_message={"content": None}),
        ChatResult("", [_tc("click", {"x": 100, "y": 100}, 3)], Usage(10, 0, 5), 0.1, raw_message={"content": None}),
        ChatResult("", [_tc("done", {"summary": "ok"}, 4)], Usage(10, 0, 5), 0.1, raw_message={"content": None}),
    ]
    brain, env = ScriptBrain(replies), FakeEnv()
    cfg = RunConfig(task="t", max_steps=10, use_tools=True, keep_images=2, trace_dir=str(tmp_path))
    res = Agent(brain, env, Capabilities(vision=True, tools=True), cfg, log=lambda s: None).run()
    assert res.status == "done" and res.summary == "ok"
    assert env.acted == ["click #1", "click #2", "click @100,100"]
    last = brain.requests[-1]
    # every assistant tool_call is followed by matching tool messages
    for i, m in enumerate(last):
        if m["role"] == "assistant" and m.get("tool_calls"):
            ids = [c["id"] for c in m["tool_calls"]]
            following = [x["tool_call_id"] for x in last[i + 1:i + 1 + len(ids)]]
            assert following == ids
    # sliding window: at most 2 images in any request
    for req in brain.requests:
        n = sum(1 for m in req if isinstance(m.get("content"), list)
                for p in m["content"] if p.get("type") == "image_url")
        assert n <= 2
    assert res.usage.input == 30


def test_agent_text_mode_and_no_action_nudge(tmp_path):
    replies = [
        ChatResult("我想想……", [], Usage(), 0.1, raw_message={"content": "我想想……"}),
        ChatResult("click #3\nclick #4", [], Usage(), 0.1, raw_message={"content": "click #3\nclick #4"}),
        ChatResult('done "完成"', [], Usage(), 0.1, raw_message={"content": 'done "完成"'}),
    ]
    brain, env = ScriptBrain(replies), FakeEnv()
    cfg = RunConfig(task="t", max_steps=10, use_tools=False, trace_dir=str(tmp_path))
    res = Agent(brain, env, Capabilities(vision=True), cfg, log=lambda s: None).run()
    assert res.status == "done"
    assert env.acted == ["click #3", "click #4"]
    assert any("没有输出可执行的动作" in (m["content"] if isinstance(m["content"], str) else "")
               for m in brain.requests[1] if m["role"] == "user")


def test_agent_gives_up_after_two_empty_replies(tmp_path):
    replies = [ChatResult("嗯", [], Usage(), 0, raw_message={"content": "嗯"})] * 2
    res = Agent(ScriptBrain(replies), FakeEnv(), Capabilities(vision=True),
                RunConfig(task="t", use_tools=False, trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "no_action"


def test_agent_reports_action_failure_to_model(tmp_path):
    class FailEnv(FakeEnv):
        def act(self, a, obs, caps):
            raise coords.OutOfBounds("outside")
    replies = [
        ChatResult("click @5000,5000", [], Usage(), 0, raw_message={"content": "click @5000,5000"}),
        ChatResult('fail "x"', [], Usage(), 0, raw_message={"content": 'fail "x"'}),
    ]
    brain = ScriptBrain(replies)
    res = Agent(brain, FailEnv(), Capabilities(vision=True), RunConfig(task="t", use_tools=False,
                trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "fail"
    feedback = json.dumps(brain.requests[1], ensure_ascii=False)
    assert "失败" in feedback and "outside" in feedback


def test_action_describe_roundtrip():
    for line in ["click #1", "drag #1 -> @2,3", "scroll down 3", "key cmd+s"]:
        assert decode_line(line).describe() == line
    assert Action("type", Target(element=2), text="a b", submit=True).describe() == "type #2 'a b' enter"


def test_window_crop_offset_and_upscale():
    from skydive_lite.imaging import model_size
    # 230x408 window upscaled to long edge 768, placed at (510,500) on screen
    mw, mh, z = model_size(230, 408, 1280, 768)
    assert (mh, z) == (768, 768) and mw == 433
    f = Frame(jpeg=b"", capture_w=230, capture_h=408, model_w=mw, model_h=mh, offset_x=510, offset_y=500,
              region="window")
    assert coords.raw_to_capture(0, 0, Capabilities(), f) == (510, 500)
    assert coords.raw_to_capture(500, 500, Capabilities(coord_mode="norm1000"), f) == (625, 704)
    with pytest.raises(coords.OutOfBounds):
        coords.raw_to_capture(1170, 690, Capabilities(coord_mode="norm1000"), f)
    assert model_size(1920, 1080, 1280, 0)[:2] == (1280, 720)
    assert model_size(800, 600, 1280, 0)[2] is None


def test_agent_stops_when_stuck(tmp_path):
    class FailEnv(FakeEnv):
        def act(self, a, obs, caps):
            return {"ok": False, "error": "nope"}
    replies = [ChatResult("click @1,1", [], Usage(), 0, raw_message={"content": "click @1,1"})] * 5
    res = Agent(ScriptBrain(replies), FailEnv(), Capabilities(vision=True),
                RunConfig(task="t", use_tools=False, trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "stuck" and res.steps == 3


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
def test_change_detection_sees_small_digit_change(tmp_path):
    from skydive_lite.imaging import changed_pixels, thumbnail
    a, b = Canvas(768, 696, (40, 40, 40)), Canvas(768, 696, (40, 40, 40))
    a.rect(700, 160, 30, 50, (230, 230, 230))     # a "9" on the display
    b.rect(670, 160, 30, 50, (230, 230, 230))     # "98": the digit moved / another digit appeared
    b.rect(700, 160, 30, 50, (230, 230, 230))
    pa, pb = tmp_path / "a.png", tmp_path / "b.png"
    pa.write_bytes(a.png())
    pb.write_bytes(b.png())
    ta, tb = thumbnail(str(pa)), thumbnail(str(pb))
    assert changed_pixels(ta, ta) == 0
    assert changed_pixels(ta, tb) >= 2


# ------------------------------------------------------------------ fixes from the independent evaluation

def test_parse_combo_handles_symbols():
    from skydive_lite.native import parse_combo
    assert parse_combo("+") == ([], "+")
    assert parse_combo("cmd++") == (["cmd"], "+")
    assert parse_combo("cmd+=") == (["cmd"], "=")
    assert parse_combo("Command+Shift+T") == (["cmd", "shift"], "t")
    assert parse_combo("enter") == ([], "return")
    with pytest.raises(ValueError):
        parse_combo("cmd+shift")


def test_line_protocol_accepts_symbol_keys():
    assert decode_line("key cmd+=").text == "cmd+="
    assert decode_line("key +").text == "+"
    assert decode_line("key =").text == "="


def test_driver_refusal_is_a_failure():
    from skydive_lite.desktop import _checked
    assert _checked({"route": "ax", "effect": "refused"})["ok"] is False
    assert _checked({"error": "boom"})["ok"] is False
    assert _checked({"route": "global_input", "effect": "unverifiable"})["ok"] is True


def test_front_window_uses_true_stacking_order(monkeypatch):
    from skydive_lite import desktop as dmod
    wins = [
        {"window_id": 1, "pid": 9, "app_name": "Window Server", "layer": 24, "bounds": _b(0, 0, 1920, 30)},
        {"window_id": 12025, "pid": 50, "app_name": "Safari", "title": "front", "layer": 0, "bounds": _b(0, 0, 900, 700)},
        {"window_id": 11950, "pid": 50, "app_name": "Safari", "title": "back", "layer": 0, "bounds": _b(50, 50, 900, 700)},
    ]
    monkeypatch.setattr(dmod.native, "windows_front_to_back", lambda: wins)
    desk = dmod.Desktop.__new__(dmod.Desktop)
    assert desk.front_window(50)["window_id"] == 12025      # cua's z_index picked 11950 here


def test_front_window_prefers_out_of_process_save_panel(monkeypatch):
    from skydive_lite import desktop as dmod
    wins = [
        {"window_id": 7, "pid": 77, "app_name": "Open and Save Panel Service (TextEdit)", "layer": 0,
         "bounds": _b(100, 100, 600, 400)},
        {"window_id": 5, "pid": 50, "app_name": "TextEdit", "layer": 0, "bounds": _b(0, 0, 900, 700)},
    ]
    monkeypatch.setattr(dmod.native, "windows_front_to_back", lambda: wins)
    desk = dmod.Desktop.__new__(dmod.Desktop)
    assert desk.front_window(50)["window_id"] == 7


def test_system_prompt_window_detected(monkeypatch):
    from skydive_lite import desktop as dmod
    wins = [{"window_id": 3, "pid": 4, "app_name": "UserNotificationCenter", "layer": 2147483631,
             "bounds": _b(700, 300, 260, 300)}]
    monkeypatch.setattr(dmod.native, "windows_front_to_back", lambda: wins)
    desk = dmod.Desktop.__new__(dmod.Desktop)
    assert desk.system_prompt_window() == "UserNotificationCenter"
    # a stale prompt hidden behind normal app windows does not count
    hidden = [{"window_id": 5, "pid": 50, "app_name": "Calculator", "layer": 0, "bounds": _b(500, 500, 450, 400)},
              {"window_id": 9, "pid": 4, "app_name": "universalAccessAuthWarn", "layer": 0,
               "bounds": _b(700, 200, 460, 180)}]
    monkeypatch.setattr(dmod.native, "windows_front_to_back", lambda: hidden)
    assert desk.system_prompt_window() == ""


def _b(x, y, w, h):
    return {"x": x, "y": y, "width": w, "height": h}


def test_guard_detects_captcha_payment_and_system_prompt():
    from skydive_lite.guard import detect_blocker
    base = {"step": 0, "frame": None}
    assert "系统权限" in detect_blocker(Observation(**base, system_prompt="UserNotificationCenter"))
    assert "验证" in detect_blocker(Observation(**base, window_title="百度安全验证"))
    el = Element(idx=1, role="AXTextField", label="Card number", value=None, frame=(0, 0, 10, 10))
    assert "付款" in detect_blocker(Observation(**base, elements=[el]))
    ok = Element(idx=1, role="AXButton", label="7", value=None, frame=(0, 0, 10, 10))
    assert detect_blocker(Observation(**base, elements=[ok], window_title="Calculator")) == ""


def test_agent_stops_for_user_on_system_prompt(tmp_path):
    class PromptEnv(FakeEnv):
        def observe(self, step):
            o = super().observe(step)
            o.system_prompt = "UserNotificationCenter"
            return o
    brain = ScriptBrain([])
    env = PromptEnv()
    res = Agent(brain, env, Capabilities(vision=True), RunConfig(task="t", trace_dir=str(tmp_path)),
                log=lambda s: None).run()
    assert res.status == "needs_user" and env.acted == [] and brain.requests == []


def test_done_after_actions_requires_a_fresh_look(tmp_path):
    replies = [
        ChatResult("", [_tc("click", {"element": 1}, 1), _tc("done", {"summary": "early"}, 2)], Usage(), 0,
                   raw_message={"content": None}),
        ChatResult("", [_tc("done", {"summary": "checked"}, 3)], Usage(), 0, raw_message={"content": None}),
    ]
    brain, env = ScriptBrain(replies), FakeEnv()
    res = Agent(brain, env, Capabilities(vision=True, tools=True),
                RunConfig(task="t", use_tools=True, trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "done" and res.summary == "checked" and res.steps == 2
    assert env.acted == ["click #1"]
    assert "未接受" in json.dumps(brain.requests[1], ensure_ascii=False)


def test_text_mode_reports_truncated_actions(tmp_path):
    many = "\n".join(f"click #{i}" for i in range(1, 6))
    replies = [ChatResult(many, [], Usage(), 0, raw_message={"content": many}),
               ChatResult('done "x"', [], Usage(), 0, raw_message={"content": 'done "x"'})]
    brain, env = ScriptBrain(replies), FakeEnv()
    Agent(brain, env, Capabilities(vision=True), RunConfig(task="t", use_tools=False, max_actions_per_turn=3,
          trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert env.acted == ["click #1", "click #2", "click #3"]
    fb = json.dumps(brain.requests[1], ensure_ascii=False)
    assert "未执行" in fb and "click #4" in fb and "click #5" in fb


def test_no_progress_loop_is_detected(tmp_path):
    same = "click #8"
    replies = [ChatResult(same, [], Usage(), 0, raw_message={"content": same}) for _ in range(6)]
    brain, env = ScriptBrain(replies), FakeEnv()    # FakeEnv never changes: the click has no effect
    res = Agent(brain, env, Capabilities(vision=True), RunConfig(task="t", use_tools=False, max_steps=10,
                trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "stuck" and len(env.acted) == 3
    assert "换一种方法" in json.dumps(brain.requests[2], ensure_ascii=False)


def test_refine_replaces_point_with_zoomed_answer(tmp_path):
    looked = []
    crop = Frame(jpeg=b"\xff\xd8z", capture_w=300, capture_h=300, model_w=768, model_h=768, offset_x=100,
                 offset_y=200, region="zoom")

    class ZoomEnv(FakeEnv):
        def __init__(self):
            super().__init__()
            self.frames = []

        def observe(self, step):
            o = super().observe(step)
            o.frame = dataclasses.replace(o.frame, region="screen")
            o.step = step
            return o

        def zoom(self, obs, target, caps, frac=0.3):
            looked.append(frac)
            return crop

        def act(self, a, obs, caps):
            self.frames.append(obs.frame.region)
            return super().act(a, obs, caps)
    replies = [
        ChatResult("点 8", [_tc("click", {"x": 10, "y": 10}, 1)], Usage(), 0, raw_message={"content": "点 8"}),
        ChatResult("", [_tc("click", {"x": 384, "y": 384}, 2)], Usage(), 0, raw_message={"content": None}),
        ChatResult("", [_tc("done", {"summary": "ok"}, 3)], Usage(), 0, raw_message={"content": None}),
    ]
    env = ZoomEnv()
    res = Agent(ScriptBrain(replies), env, Capabilities(vision=True, tools=True),
                RunConfig(task="t", use_tools=True, trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "done"
    assert env.acted == ["click @384,384"] and env.frames == ["zoom"]
    assert coords.raw_to_capture(384, 384, Capabilities(), crop) == (250, 350)

    # the close-up does not show the target: look wider, and if it is not there either, do not click next to it
    no = [ChatResult("", [_tc("fail", {"reason": "图里没有 205 号"}, n)], Usage(), 0, raw_message={"content": None}) for n in (2, 3)]
    env, brain = ZoomEnv(), ScriptBrain([replies[0], *no, replies[2]])
    looked.clear()
    Agent(brain, env, Capabilities(vision=True, tools=True), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert env.acted == [] and looked == [0.3, 0.6]
    assert "没有 205 号" in json.dumps(brain.requests[-1], ensure_ascii=False)


def test_caps_cache_is_keyed_by_codec():
    from skydive_lite.probe import cache_path
    assert cache_path("u", "m", 1280, 720, "tools") != cache_path("u", "m", 1280, 720, "text")


# ------------------------------------------------------------------ streaming

class _FakeResp:
    def __init__(self, lines):
        self.lines = [ln.encode() for ln in lines]

    def __iter__(self):
        return iter(self.lines)


def _sse(obj):
    return "data: " + json.dumps(obj)


def test_chat_stream_emits_each_tool_call_when_complete(monkeypatch):
    from skydive_lite.providers import OpenAICompat
    chunks = [
        _sse({"choices": [{"delta": {"content": "先点 7"}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "click", "arguments": "{\"elem"}}]}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "ent\": 7}"}}]}}]}),
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "b", "function": {"name": "click", "arguments": "{\"element\": 8}"}}]}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 9, "completion_tokens": 3}}),
        "data: [DONE]",
    ]
    c = OpenAICompat(base_url="https://x", model="m")
    monkeypatch.setattr(c, "_open", lambda path, body: (type("C", (), {"close": lambda self: None})(), _FakeResp(chunks)))
    monkeypatch.setattr(c, "_release", lambda conn: None)
    seen = []
    res = c.chat_stream([], tools=[{}], on_call=lambda call, text: seen.append((call["id"], call["arguments"], text)))
    assert seen == [("a", '{"element": 7}', "先点 7"), ("b", '{"element": 8}', "先点 7")]
    assert res.usage.input == 9 and res.finish_reason == "tool_calls" and len(res.tool_calls) == 2


class StreamBrain(ScriptBrain):
    def chat_stream(self, messages, tools=None, on_call=None, **kw):
        r = self.chat(messages, tools=tools, **kw)
        for c in r.tool_calls:
            on_call(c, r.text)
        return r


def test_agent_streaming_executes_each_action_once(tmp_path):
    replies = [
        ChatResult("", [_tc("click", {"element": 1}, 1), _tc("click", {"element": 2}, 2),
                        _tc("done", {"summary": "x"}, 3)], Usage(), 0, raw_message={"content": None}),
        ChatResult("", [_tc("done", {"summary": "ok"}, 4)], Usage(), 0, raw_message={"content": None}),
    ]
    env = FakeEnv()
    res = Agent(StreamBrain(replies), env, Capabilities(vision=True, tools=True),
                RunConfig(task="t", use_tools=True, trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "done" and res.summary == "ok"
    assert env.acted == ["click #1", "click #2"]


def test_agent_streaming_stops_after_failure(tmp_path):
    class FailSecond(FakeEnv):
        def act(self, a, obs, caps):
            self.acted.append(a.describe())
            return {"ok": a.describe() != "click #2", "error": "nope"}
    replies = [
        ChatResult("", [_tc("click", {"element": 1}, 1), _tc("click", {"element": 2}, 2),
                        _tc("click", {"element": 3}, 3)], Usage(), 0, raw_message={"content": None}),
        ChatResult("", [_tc("fail", {"reason": "x"}, 4)], Usage(), 0, raw_message={"content": None}),
    ]
    env = FailSecond()
    brain = StreamBrain(replies)
    Agent(brain, env, Capabilities(vision=True, tools=True),
          RunConfig(task="t", use_tools=True, trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert env.acted == ["click #1", "click #2"]
    assert "前一个动作失败" in json.dumps(brain.requests[1], ensure_ascii=False)


def test_capture_region_includes_open_menu(monkeypatch):
    from skydive_lite import desktop as dmod
    win = {"window_id": 5, "pid": 50, "app_name": "Safari", "layer": 0, "bounds": _b(298, 45, 1324, 940)}
    wins = [{"window_id": 9, "pid": 50, "app_name": "Safari", "layer": 101, "bounds": _b(293, 31, 328, 342)},
            {"window_id": 6, "pid": 450, "app_name": "Window Server", "layer": 24, "bounds": _b(0, 0, 1920, 30)}, win]
    monkeypatch.setattr(dmod.native, "windows_front_to_back", lambda: wins)
    desk = dmod.Desktop.__new__(dmod.Desktop)
    assert desk._with_popups(win, 50) == {"x": 293, "y": 31, "width": 1329, "height": 954}


def test_front_app_without_window_falls_back_to_topmost_window(monkeypatch):
    from skydive_lite import desktop as dmod
    wins = [{"window_id": 3, "pid": 60, "app_name": "Safari", "layer": 0, "bounds": _b(0, 0, 900, 700)},
            {"window_id": 4, "pid": 70, "app_name": "Finder", "layer": 0, "bounds": _b(50, 50, 900, 700)}]
    monkeypatch.setattr(dmod.native, "windows_front_to_back", lambda: wins)
    desk = dmod.Desktop.__new__(dmod.Desktop)
    w = desk.front_window(99)          # e.g. TextEdit with no documents open
    assert w["window_id"] == 3 and w["_not_front"] is True


# ------------------------------------------------------------------ realtime adapter (fake connection)

class FakeRT:
    def __init__(self, script):
        self.sent, self.script = [], list(script)

    def send_json(self, obj):
        self.sent.append(obj)

    def recv_json(self):
        return self.script.pop(0)

    def close(self):
        pass


def test_realtime_brain_uploads_only_new_items_and_streams_calls():
    from skydive_lite.realtime import RealtimeBrain
    turn1 = [{"type": "response.output_text.delta", "delta": "点 7"},
             {"type": "response.function_call_arguments.done", "call_id": "c1", "name": "click",
              "arguments": '{"element": 7}'},
             {"type": "response.done", "response": {"usage": {"input_tokens": 50, "output_tokens": 5}}}]
    turn2 = [{"type": "response.function_call_arguments.done", "call_id": "c2", "name": "done",
              "arguments": '{"summary": "ok"}'},
             {"type": "response.done", "response": {"usage": {}}}]
    fake = FakeRT(turn1 + turn2)
    b = RealtimeBrain(url="wss://x", connect=lambda: fake, keep_images=1)
    img = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": [{"type": "text", "text": "obs0"}, img]}]
    seen = []
    r1 = b.chat_stream(msgs, tools=[{"type": "function", "function": {"name": "click", "parameters": {}}}],
                       on_call=lambda c, t: seen.append((c["name"], t)))
    assert seen == [("click", "点 7")] and r1.usage.input == 50
    kinds = [m["type"] for m in fake.sent]
    assert kinds == ["session.update", "conversation.item.create", "response.create"]
    assert fake.sent[0]["session"]["tools"][0]["name"] == "click"
    assert fake.sent[1]["item"]["content"][1]["type"] == "input_image"
    msgs += [{"role": "assistant", "content": None, "tool_calls": []},
             {"role": "tool", "tool_call_id": "c1", "content": "ok"},
             {"role": "user", "content": [{"type": "text", "text": "obs1"}, img]}]
    fake.sent.clear()
    b.chat_stream(msgs, tools=None)
    kinds = [m["type"] for m in fake.sent]
    # only the new tool output + new observation; the oldest screenshot item is deleted (keep_images=1)
    assert kinds == ["conversation.item.create", "conversation.item.create", "conversation.item.delete",
                     "response.create"]
    assert fake.sent[0]["item"]["type"] == "function_call_output" and fake.sent[0]["item"]["call_id"] == "c1"


def test_websocket_frame_roundtrip():
    from skydive_lite import realtime as rt
    ws = rt.WebSocket.__new__(rt.WebSocket)
    out = []
    ws.sock = type("S", (), {"sendall": lambda self, b: out.append(b)})()
    ws.send_json({"a": "你好" * 100})
    frame = out[0]
    assert frame[0] == 0x81 and frame[1] & 0x80          # FIN+text, masked
    # unmask and decode like a server would
    n = frame[1] & 0x7F
    off = 2 + (2 if n == 126 else 8 if n == 127 else 0)
    mask, payload = frame[off:off + 4], frame[off + 4:]
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    assert json.loads(data) == {"a": "你好" * 100}
    # server -> client: unmasked text frame split in two fragments
    msg = json.dumps({"type": "x"}).encode()
    ws._buf = bytes([0x01, 3]) + msg[:3] + bytes([0x80, len(msg) - 3]) + msg[3:]
    ws.sock = None
    assert ws.recv_json() == {"type": "x"}


def _sound(*parts):
    """Frames of loud (True) or quiet (False) audio: (loud, frames), ..."""
    import array

    from skydive_lite.live import FRAME
    loud = array.array("h", [3000, -3000] * (FRAME // 2)).tobytes()
    return [loud if on else bytes(FRAME * 2) for on, n in parts for _ in range(n)]


def test_endpointer_reports_start_pause_and_blips():
    from skydive_lite.live import FRAME, PRE_FRAMES, Endpointer
    ep = Endpointer(pause_ms=210)
    out = [ep.feed(f) for f in _sound((0, 20), (1, 20), (0, 12), (1, 3), (0, 12))]
    assert [k for k, _ in out if k not in ("idle", "audio")] == ["start", "pause", "start", "drop"]   # 90 ms is no word
    start = next(i for i, (k, _) in enumerate(out) if k == "start")
    assert len(out[start][1]) == PRE_FRAMES * FRAME * 2                  # a bit of audio from before the word
    assert next(i for i, (k, _) in enumerate(out) if k == "pause") == 20 + 20 + 7 - 1


def _calculator():
    els = [Element(i + 1, "AXButton", t, None, (0, 0, 9, 9))
           for i, t in enumerate(["7", "8", "9", "Add", "Multiply", "Equals", "All Clear", "Save", "Delete"])]
    return Observation(step=0, frame=None, elements=els)


@pytest.mark.skipif(sys.platform != "darwin", reason="pinyin comes from CoreFoundation")
def test_short_commands_are_matched_by_sound_with_what_is_on_screen():
    from skydive_lite.hear import Heard, Lexicon
    from skydive_lite.intent import quick_action
    obs = _calculator()
    lex = Lexicon(obs)

    def target(*texts, others=()):
        cmd = lex.command(Heard(*texts, others=list(others)))
        a = quick_action(cmd[0], obs) if cmd else None
        return (a[0].target.element, cmd[1]) if a else None
    assert target("店家好", "脸颊好") == (4, True)              # 点加号
    assert target("电成号。", "变成号") == (5, True)            # 点乘号
    assert target("点酒。", "碘酒") == (3, True)                # 点九
    assert target("1.7", "") == (1, True)
    assert target("点吧", "点吧") is None                       # could be 点八, but nothing else says so
    assert target("点吧", "点吧", others=["点八"]) == (2, False)
    assert target("点击", "点击", others=["点七"]) == (1, False)   # wait: "点击 ... 保存"
    assert target("保存", "保存") == (8, False)                  # "保存 ... 到桌面"
    assert target("点删除", "点删除") == (9, False)              # cannot be taken back: wait for the end
    assert target("脸颊有点红", "脸颊") is None                  # one recogniser dropped half of it
    assert target("点七", "点八") is None                       # they disagree
    assert lex.command(Heard("婷", "停")) == ("停", True)
    assert lex.command(Heard("输入你好。", "输入你好")) == ("输入你好", False)
    assert "点加号" in lex.words and "点七" in lex.words
    assert lex.sentence(Heard("改成成以五", "改成五")) == "改成乘以五"
    assert lex.sentence(Heard("那个酒帮我按一下", "")) == "那个9帮我按一下"
    assert lex.sentence(Heard("点用下角的等于", "点右下角的等于")) == "点右下角的等于"
    # without a screen (or for whisper, which has one reading only) nothing is invented
    assert Lexicon().command(Heard("店家好")) is None and Lexicon().command(Heard("按回车"))[1]


class _FakeEars:
    """Answers with the given texts, one per utterance."""

    def __init__(self, *texts):
        self.texts, self.words = list(texts), []

    def begin(self, words):
        self.words = words

    def feed(self, pcm):
        pass

    def finish(self):
        from skydive_lite.hear import Heard
        return Heard(self.texts.pop(0))

    def cancel(self):
        pass


def _listen(frames, *texts, speaker=None, echo=False):
    from skydive_lite.hear import Lexicon
    from skydive_lite.live import Inbox, VoiceInput
    inbox = Inbox()
    v = VoiceInput(inbox, _FakeEars(*texts), frames, speaker, log=lambda s: None)
    v.lexicon = lambda: Lexicon(_calculator())
    v.echo = echo
    seen = []
    put = inbox.put
    inbox.put = lambda u: (put(u), seen.append((u.text, u.more, u.whole)))
    v.run()
    assert not inbox.open
    return seen


def test_voice_acts_at_once_on_commands_and_joins_a_sentence_with_pauses():
    word, breath, end = (1, 10), (0, 12), (0, 30)
    assert _listen(_sound((0, 12), word, end), "点七") == [("点七", False, False)]
    # "把背景 ... 去掉": handed over early as unfinished, then again as a whole
    assert _listen(_sound((0, 12), word, breath, word, end), "把背景", "去掉") == [
        ("把背景", True, False), ("把背景去掉", True, True)]
    # a longer pause ends it
    assert _listen(_sound((0, 12), word, end, word, end), "把背景", "调亮一点") == [
        ("把背景", True, False), ("调亮一点", True, False)]
    assert _listen(_sound((0, 12), word, breath, word, end), "点七", "然后点八") == [
        ("点七", False, False), ("点八", False, False)]
    # not acted on before it is clear that nothing follows
    assert _listen(_sound((0, 12), word, breath, word, end), "保存", "到桌面") == [("保存到桌面", True, True)]
    assert _listen(_sound((0, 12), word, end), "保存") == [("保存", False, False)]


def test_sentences_get_a_second_opinion_only_when_the_cloud_model_needs_it():
    from skydive_lite.hear import Lexicon
    from skydive_lite.live import FRAME, PRE_FRAMES, Inbox, VoiceInput
    asked = []
    inbox = Inbox()
    v = VoiceInput(inbox, _FakeEars("点七", "把CD", "切到前面"),
                   _sound((0, 12), (1, 10), (0, 30), (1, 10), (0, 12), (1, 10), (0, 30)), log=lambda s: None,
                   second=lambda pcm: asked.append(len(pcm)) or "把Obsidian切到前面。")
    v.lexicon = lambda: Lexicon(_calculator())
    v.run()
    assert inbox.drain() == ["点七", "把CD", "把CD切到前面"] and not asked
    assert inbox.log[0].again is None                                   # a command: nothing to ask
    note = inbox.hint(["把CD切到前面"])
    assert "把Obsidian切到前面" in note and len(asked) == 1
    assert asked[0] >= 2 * 10 * FRAME * 2 + PRE_FRAMES * FRAME * 2       # all parts of the sentence
    assert "把Obsidian切到前面" in inbox.hint(["把CD切到前面"]) and len(asked) == 1


def test_time_since_speech_ended_includes_recognition():
    from skydive_lite.live import Inbox, VoiceInput

    class Slow(_FakeEars):
        def finish(self):
            time.sleep(0.1)
            return super().finish()
    inbox = Inbox()
    VoiceInput(inbox, Slow("按回车"), _sound((0, 12), (1, 10), (0, 30)), log=lambda s: None).run()
    u = inbox.log[0]
    assert u.t_ready - u.t_said >= 0.3                       # 0.21 s of silence + 0.1 s


def test_up_and_down_are_checked_before_anything_is_done():
    from skydive_lite.hear import Lexicon, up_or_down
    from skydive_lite.live import Inbox, VoiceInput
    assert up_or_down("点一下上面那个") == "上" and up_or_down("算一下 12") == ""

    def say(fast, slow):
        inbox = Inbox()
        v = VoiceInput(inbox, _FakeEars(fast), _sound((0, 12), (1, 10), (0, 30)), log=lambda s: None, second=lambda pcm: slow)
        obs = _calculator()
        obs.elements += [Element(20, "AXButton", "上一页", None, (0, 0, 9, 9)), Element(21, "AXButton", "下一页", None, (0, 0, 9, 9))]
        v.lexicon = lambda: Lexicon(obs)
        v.run()
        return [u.text for u in inbox.log]
    assert say("点上一页", "点下一页。") == ["点下一页"]
    assert say("点上一页", "点上一页。") == ["点上一页"]
    assert say("最上面一排中间那个", "最下面一排中间那个") == ["最下面一排中间那个"]
    assert say("最上面一排中间那个", "") == ["最上面一排中间那个"]        # the second engine failed


def test_only_stop_is_heard_while_we_are_talking():
    class Talking:
        text, stopped = "算好了，结果是 7。", False

        def busy(self):
            return not self.stopped

        def stop(self):
            self.stopped = True
    one = _sound((0, 12), (1, 10), (0, 30))
    sp = Talking()
    assert _listen(one, "点七", speaker=sp, echo=True) == [] and not sp.stopped
    assert _listen(one, "停", speaker=sp, echo=True) == [("停", False, False)] and sp.stopped
    sp = Talking()
    sp.text = "好的，停下了。"
    assert _listen(one, "停下", speaker=sp, echo=True) == [] and not sp.stopped        # that was us


def test_inbox_holds_actions_back_while_the_speaker_goes_on():
    import threading

    from skydive_lite.live import Inbox, Utterance
    inbox = Inbox()
    assert inbox.wait_settled() is False
    inbox.open = True
    threading.Timer(0.05, lambda: setattr(inbox, "open", False)).start()
    t = time.monotonic()
    assert inbox.wait_settled() is False and time.monotonic() - t >= 0.04          # nothing more came: go ahead
    inbox.open = True
    threading.Timer(0.05, lambda: inbox.put(Utterance("把背景去掉", "voice", 0.0, whole=True))).start()
    assert inbox.wait_settled() is True                                             # the whole sentence is here


def test_quick_action_fast_path():
    from skydive_lite.intent import is_stop, quick_action
    els = [Element(1, "AXButton", "Equals", None, (0, 0, 10, 10)), Element(2, "AXButton", "7", None, (0, 0, 10, 10)),
           Element(3, "AXStaticText", "Equals", None, (0, 0, 10, 10))]
    o = Observation(step=0, frame=None, elements=els)
    assert quick_action("点击等号", o)[0].target.element == 1
    assert quick_action("请帮我点一下 7。", o)[0].target.element == 2
    assert quick_action("打开计算器", o)[0].text == "Calculator"
    assert quick_action("按 cmd+s", o)[0].text == "cmd+s"
    assert quick_action("输入：你好，世界", o)[0].text == "你好，世界"
    assert quick_action("打开计算器，算 12 乘 3", o) is None       # compound -> model
    assert quick_action("点 保存", o) is None                       # not on screen -> model
    assert is_stop("停！") and not is_stop("停车场")


def test_agent_interjection_and_stop(tmp_path):
    class Box:
        def __init__(self, items):
            self.items = list(items)

        def pending(self):
            return bool(self.items) and self.items[0] is not None

        def drain(self):
            out = []
            while self.items and self.items[0] is not None:
                out.append(self.items.pop(0))
            if self.items:
                self.items.pop(0)
            return out
    replies = [ChatResult("", [_tc("click", {"element": 1}, 1)], Usage(), 0, raw_message={"content": None}),
               ChatResult("", [_tc("click", {"element": 2}, 2)], Usage(), 0, raw_message={"content": None})]
    brain = ScriptBrain(replies)
    ag = Agent(brain, FakeEnv(), Capabilities(vision=True, tools=True),
               RunConfig(task="t", use_tools=True, stream=False, trace_dir=str(tmp_path)), log=lambda s: None)
    ag.inbox = Box([None, "改成点 2", None, "停"])     # None = "nothing new at this poll"
    res = ag.run()
    assert res.status == "interrupted"
    assert "【用户插话】改成点 2" in json.dumps(brain.requests[1], ensure_ascii=False)


def test_live_session_fast_path_uses_watched_frame_and_model_for_the_rest(tmp_path):
    from skydive_lite.live import Inbox, LiveSession, Speaker, Utterance

    class Env(FakeEnv):
        def __init__(self):
            super().__init__()
            self.observes = 0

        def observe(self, step):
            self.observes += 1
            o = super().observe(step)
            o.elements = [Element(7, "AXButton", "Equals", None, (0, 0, 10, 10))]
            return o

    env = Env()
    inbox = Inbox()
    brain = ScriptBrain([ChatResult("", [_tc("done", {"summary": "好了"}, 1)], Usage(), 0,
                                    raw_message={"content": None})])
    sess = LiveSession(brain, env, Capabilities(vision=True, tools=True),
                       lambda t: RunConfig(task=t, use_tools=True, stream=False, trace_dir=str(tmp_path)),
                       inbox, Speaker(enabled=False), log=lambda s: None)
    sess.watcher.interval = 0.01
    sess.watcher.start()
    sess.watcher.resume()
    deadline = time.time() + 2
    while sess.watcher.samples == 0 and time.time() < deadline:
        time.sleep(0.01)
    for t in ("点等号", "帮我看看屏幕上有什么", "退出"):
        inbox.put(Utterance(t, "script", time.time()))
    recs = sess._loop()
    sess.watcher.stop()
    assert [r.path for r in recs] == ["fast", "model", "exit"]
    assert "click #7" in env.acted
    assert sess.reused >= 1


def test_protected_app_is_never_observed_or_clicked(monkeypatch):
    from skydive_lite import desktop as dk
    from skydive_lite.types import Target
    wins = [
        {"window_id": 1, "pid": 10, "app_name": "Claude", "title": "chat", "layer": 0, "alpha": 1.0,
         "bounds": {"x": 0, "y": 0, "width": 800, "height": 600}},
        {"window_id": 2, "pid": 20, "app_name": "Calculator", "title": "", "layer": 0, "alpha": 1.0,
         "bounds": {"x": 700, "y": 100, "width": 230, "height": 400}},
    ]
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: wins)
    monkeypatch.setattr(dk, "front_app", lambda: (10, "Claude"))
    d = dk.Desktop.__new__(dk.Desktop)
    d.protect, d.dry_run, d._pt = dk.PROTECTED_APPS, False, (lambda x, y: (x, y))
    d.view, d._front_pid = "window", 10
    w = d.front_window(10)
    assert w["app_name"] == "Calculator" and w["_not_front"]
    caps = Capabilities(vision=True, tools=True, coord_mode="pixel")
    obs = Observation(step=0, frame=Frame(jpeg=b"", capture_w=1920, capture_h=1080, model_w=1920, model_h=1080))
    d.resolve = lambda t, o, c: (t.x, t.y, f"@{t.x},{t.y}")
    hit_claude = d._blocked(Action("click", target=Target(x=300, y=300)), obs, caps)
    assert hit_claude and "Claude" in hit_claude["error"]
    assert d._blocked(Action("click", target=Target(x=850, y=300)), obs, caps) is None   # calculator part
    assert d._blocked(Action("type", text="hi"), obs, caps)          # keys would go to the user's chat
    assert d._blocked(Action("open_app", text="Claude"), obs, caps)


# ------------------------------------------------------------------ resident helper (video stream, background press)
FAKE_HELPER = r"""
import json, struct, sys, time
out = sys.stdout.buffer
def msg(k, d): out.write(k + struct.pack("<I", len(d)) + d); out.flush()
def js(**d): msg(b"J", json.dumps(d).encode())
def now(): return time.monotonic_ns()
gen = seq = 0
js(id=0, hello=1, ax=True, screen=True)
for line in sys.stdin:
    m = json.loads(line); op = m["op"]
    if op == "watch":
        gen += 1; seq += 1
        js(id=m["id"], ok=True, gen=gen, w=200, h=100)
        msg(b"T", struct.pack("<IIQI", gen, seq, now(), 16000) + bytes(16000))
    elif op == "grab":
        msg(b"I", struct.pack("<IIIQI", m["id"], gen, seq, now(), 0) + bytes(16000) + b"JPEG")
    elif op == "press":
        js(id=m["id"], result={"e1:0": "done", "e1:1": "unsupported", "e1:2": "gone"}[m["token"]])
    elif op == "name":
        js(id=m["id"], name={"e1:9": "立即付款"}.get(m["token"], ""))
    elif op == "focus":
        js(id=m["id"], secure=False)
    elif op == "tick":                      # test hook: a frame with the given amount of change
        seq += 1; msg(b"T", struct.pack("<IIQI", gen, seq, now(), m["delta"]) + bytes(16000)); js(id=m["id"])
    elif op == "die":
        sys.exit(0)
"""


@pytest.fixture
def eyes():
    import sys

    from skydive_lite.helper import Eyes
    e = Eyes([sys.executable, "-c", FAKE_HELPER])
    yield e
    e.close()


def test_helper_stream_and_change_tracking(eyes):
    assert eyes.can_see and eyes.can_press
    assert eyes.watch([5], (0, 0, 200, 100)) == (200, 100)
    eyes.first_frame(1.0)
    pic = eyes.grab(out=(200, 100))
    assert pic.jpeg == b"JPEG" and len(pic.thumb) == 16000 and pic.gen == 1
    gen = eyes.gen
    eyes.watch([5], (0, 0, 200, 100))
    assert eyes.gen == gen                       # same window and place: the stream is not restarted
    time.sleep(0.03)
    ev, t = eyes.events, time.monotonic()
    eyes.call("tick", delta=0)
    assert eyes.events == ev and not eyes.wait_change(t, 0.02)     # a blinking caret is not a change
    eyes.call("tick", delta=5)
    assert eyes.events == ev + 1 and eyes.wait_change(t, 0.02)
    assert eyes.wait_quiet(0.03, 1.0) and eyes.wait_quiet(0.5, 0.01, big_only=True) is False   # start counts as big


def test_helper_death_is_reported_not_hung(eyes):
    from skydive_lite.helper import HelperError
    with pytest.raises(HelperError):
        eyes.call("die", timeout=2)
    assert not eyes.alive


def _press_desk(eyes, monkeypatch):
    from skydive_lite import desktop as dk
    monkeypatch.setattr(dk.native, "available", lambda: True)
    clicks = []
    monkeypatch.setattr(dk.native, "click", lambda *a, **k: clicks.append(a))
    monkeypatch.setattr(dk.native, "windows_front_to_back", list)
    d = dk.Desktop(dk.CuaDriver(), eyes=eyes)
    obs = Observation(step=0, frame=None, pid=20, elements=[
        Element(1, "AXButton", "OK", None, (0, 0, 10, 10), "e1:0", 20),
        Element(2, "AXButton", "Odd", None, (0, 20, 10, 10), "e1:1", 20),
        Element(3, "AXButton", "Old", None, (0, 40, 10, 10), "e1:2", 20),
        Element(4, "AXTextField", "Name", None, (0, 60, 10, 10), "e1:0", 20)])
    return d, obs, clicks


def test_click_on_a_button_is_pressed_in_background(eyes, monkeypatch):
    from skydive_lite.types import Target
    d, obs, clicks = _press_desk(eyes, monkeypatch)
    caps = Capabilities()

    def click(n):
        return d.act(Action("click", target=Target(element=n)), obs, caps)
    assert click(1)["via"] == "press" and not clicks          # the mouse stays where it is
    assert click(2)["via"] == "native" and len(clicks) == 1   # no press support: real click
    r = click(3)
    assert not r["ok"] and len(clicks) == 1                   # control disappeared: never click blindly at its old place
    assert click(4)["via"] == "native" and len(clicks) == 2   # text fields need real focus
    d._deaf.add((20, "AXButton", "OK", (0, 0, 10, 10)))
    assert click(1)["via"] == "native"                        # pressed before without effect: use the mouse


def test_hidden_window_is_only_pressed_when_already_working_in_it(eyes, monkeypatch):
    from skydive_lite.types import Target
    d, obs, clicks = _press_desk(eyes, monkeypatch)
    obs.in_front = False                                      # the user is in their chat, this window lies behind
    a = Action("click", target=Target(element=1))
    assert d._press(a, obs) is None
    d._worked[20] = float('inf')
    assert d._press(a, obs)["via"] == "press" and not clicks


def test_working_app_is_preferred_when_user_returns_to_chat(monkeypatch):
    from skydive_lite import desktop as dk
    wins = [{"window_id": i, "pid": p, "app_name": n, "layer": 0, "bounds": _b(0, 0, 900, 700)}
            for i, p, n in ((1, 10, "Claude"), (2, 30, "Google Chrome"), (3, 20, "Calculator"))]
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: wins)
    d = dk.Desktop.__new__(dk.Desktop)
    assert d.front_window(10)["app_name"] == "Google Chrome"
    d._worked = {20: float('inf')}
    w = d.front_window(10)
    assert w["app_name"] == "Calculator" and w["_not_front"]


def test_no_compiler_falls_back(monkeypatch, tmp_path):
    from skydive_lite import helper
    monkeypatch.setattr(helper, "BIN_DIR", str(tmp_path))
    monkeypatch.setattr(helper.shutil, "which", lambda name: None)
    assert not helper.compiled()
    assert helper.Eyes.launch() is None and "xcode-select" in helper.Eyes.why


def test_watcher_follows_stream_events_and_respects_stop_sharing(eyes):
    from skydive_lite.live import ScreenWatcher

    class Env:
        def __init__(self):
            self.eyes, self.looks = eyes, 0

        def observe(self, step):
            self.looks += 1
            eyes.watch([5], (0, 0, 200, 100))
            return Observation(step=step, frame=None)

        def scene_changed(self):
            return False

    env = Env()
    w = ScreenWatcher(env)
    w.start()
    w.resume()
    time.sleep(0.3)
    n = env.looks
    time.sleep(0.3)
    assert 1 <= n <= 3 and env.looks == n                # still picture: no repeated work
    eyes.call("tick", delta=50)
    time.sleep(0.2)
    assert env.looks == n + 1                            # the picture changed: looked again
    assert w.pause() is not None
    eyes.can_see, eyes.user_stopped = False, True        # the user clicked "Stop Sharing"
    w.latest = None
    w.resume()
    time.sleep(0.2)
    assert env.looks == n + 1
    w.stop()


def test_window_behind_the_users_chat_is_captured_alone(monkeypatch):
    from skydive_lite import desktop as dk
    win = {"window_id": 2, "pid": 20, "app_name": "Calculator", "title": "", "layer": 0, "alpha": 1.0,
           "bounds": _b(100, 100, 230, 400)}
    chat = {"window_id": 1, "pid": 10, "app_name": "Claude", "title": "", "layer": 0, "alpha": 1.0, "bounds": _b(0, 0, 900, 700)}
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: [chat, win])
    monkeypatch.setattr(dk, "front_app", lambda: (10, "Claude"))
    monkeypatch.setattr(dk.native, "display_points", lambda: (1920.0, 1080.0))
    d = dk.Desktop(dk.CuaDriver(), with_elements=False)
    d.screenshot = lambda *a: pytest.fail("a crop of the screen would contain the user's chat")

    class Shot:
        w, h = 460, 800

        def jpeg(self, *a):
            return b"J"

        def gray(self, *a):
            return bytes(16000)

        def close(self):
            pass
    monkeypatch.setattr(dk.native, "capture_window", lambda wid, *r: Shot() if wid == 2 else None)
    f = d.observe(0).frame
    assert (f.jpeg, f.offset_x, f.offset_y, f.capture_w) == (b"J", 200, 200, 460)      # Retina: 2 px per point
    monkeypatch.setattr(dk.native, "capture_window", lambda *a: None)
    with pytest.raises(dk.DriverError):
        d.observe(1)


# ---------------------------------------------------------------- on-device model (local.py)
def _screen(*specs, app="Demo"):
    """Observation from (role, label, frame) triples."""
    from skydive_lite.types import Element, Frame, Observation
    els = [Element(i + 1, r, lab, None, fr) for i, (r, lab, fr) in enumerate(specs)]
    return Observation(step=0, app=app, elements=els, frame=Frame(
        jpeg=b"\xff\xd8pic", capture_w=1000, capture_h=1000, model_w=1000, model_h=1000))


KEYPAD = [("AXButton", str(n), (100 * ((n - 1) % 3), 100 * ((n - 1) // 3), 90, 90)) for n in range(1, 10)]


class _FakeServer:
    """Answers like llama-server: a point for "Locate", yes/no log-odds for the two checks."""
    up, port = True, 1

    def __init__(self, point=(0, 0), text=5.0, picture=5.0):
        self.point, self.text, self.picture, self.asked = point, text, picture, []

    def start(self):
        return True

    def stop(self):
        self.up = False

    def chat(self, slot, messages, **params):
        q = messages[-1]["content"]
        self.asked.append(q)
        if q.startswith("Locate"):
            return {"message": {"content": f'{{"x": {self.point[0]}, "y": {self.point[1]}'}}
        s = self.picture if q.startswith("The user says") else self.text
        return {"logprobs": {"content": [{"top_logprobs": [{"token": "Yes", "logprob": s}, {"token": "no", "logprob": 0.0}]}]}}


def _local(monkeypatch, **kw):
    from skydive_lite import local
    from skydive_lite.names import Names
    srv = _FakeServer(**kw)
    monkeypatch.setattr(local._Slot, "chat", lambda self, messages, **p: srv.chat(self.slot, messages, **p))
    return local.LocalModel(srv, names=Names(cache_dir="/nonexistent", sources=())), srv


@pytest.mark.parametrize("text,expected", [
    ("那个 9 帮我按一下", True), ("回复全部", True), ("Open the Sound category", True), ("切换计算器模式", True),
    ("算 12 乘 3", False), ("把结果除以 4", False), ("这首歌叫什么", False), ("打开设置，然后点蓝牙", False), ("不要点那个", False),
    ("Summarize this email", False), ("", False)])
def test_local_only_takes_single_clicks(text, expected):
    from skydive_lite.local import one_click
    assert one_click(text) is expected


def test_local_finds_names_and_positions_without_the_model(monkeypatch):
    o = _screen(*KEYPAD, ("AXButton", "盲文", (0, 400, 90, 40)), ("AXStaticText", "盲文", (500, 0, 90, 20)))
    lm, srv = _local(monkeypatch)
    for text, want in (("切到盲文那一页", "盲文"), ("5 右边的数字", "6"), ("5 下面那个", "8"), ("7 右边的数字", "8"), ("按九", "9")):
        d = lm.decide(text, o)
        assert (d.element and d.element.label) == want, text
        assert d.how in ("name", "position")
    assert srv.asked == []
    d = lm.decide("5 右边的数字", o)
    assert d.action().target.element == 6
    assert lm.decide("最下面那个", o).element is None      # counting and superlatives go to the cloud
    lm.close()


def test_local_needs_both_checks_to_say_yes(monkeypatch):
    o = _screen(("AXButton", "计时器", (400, 0, 100, 50)), ("AXButton", "秒表", (0, 0, 100, 50)))
    for text, picture, acts in ((2.0, 4.0, True), (0.2, 4.0, False), (2.0, 1.9, False), (-3.0, -3.0, False)):
        lm, _ = _local(monkeypatch, point=(450, 25), text=text, picture=picture)
        d = lm.decide("我要用倒计时", o)
        assert (d.element is not None) is acts and d.looked == "计时器"
        assert (d.how, d.why) == (("look", "") if acts else ("", "没把握"))
        lm.close()


def test_local_never_presses_risky_or_ambiguous_controls(monkeypatch):
    o = _screen(("AXButton", "删除", (0, 0, 90, 90)), ("AXButton", "详情", (200, 0, 90, 90)), ("AXButton", "详情", (200, 200, 90, 90)))
    lm, srv = _local(monkeypatch, point=(45, 45))
    assert lm.decide("垃圾桶图标", o).element is None        # sure, but the control is called "删除"
    assert lm.decide("删除第一个订单", o).element is None
    assert "同名" in lm.decide("打开详情", o).why
    srv.up = False
    assert "没准备好" in lm.decide("蓝色的按钮", o).why       # model still loading: cloud
    lm.close()


def test_local_takes_a_picture_in_only_once(monkeypatch):
    lm, srv = _local(monkeypatch, point=(45, 45))
    o = _screen(*KEYPAD)
    lm.offer(o.frame)
    deadline = time.time() + 2
    while not lm.fed and time.time() < deadline:
        time.sleep(0.01)
    lm.decide("左上角的按键", o)
    lm.decide("那个按键", o)
    assert lm.fed == 1 and srv.asked.count("Locate") == 1
    lm.close()


def test_local_download_rejects_wrong_files(tmp_path, monkeypatch):
    from skydive_lite import local
    monkeypatch.setattr(local, "MODEL_DIR", str(tmp_path / "m"))
    monkeypatch.setattr(local, "FILES", {"w.gguf": (3, "0" * 64)})
    (tmp_path / "w.gguf").write_bytes(b"abc")
    with pytest.raises(RuntimeError, match="校验不通过"):
        local.download((tmp_path / "w.gguf").parent.as_uri() + "/", log=lambda s: None)
    assert local.missing_files() == ["w.gguf"] and not (tmp_path / "m" / "w.gguf.part").exists()
    monkeypatch.setattr(local, "FILES", {"w.gguf": (3, hashlib.sha256(b"abc").hexdigest())})
    local.download(tmp_path.as_uri() + "/", log=lambda s: None)
    assert local.missing_files() == []


def test_live_session_asks_local_model_before_the_cloud(tmp_path):
    from skydive_lite.live import Inbox, LiveSession, Speaker, Utterance
    from skydive_lite.local import Decision
    from skydive_lite.names import Names

    class Local:
        names = Names(cache_dir="/nonexistent", sources=())

        def __init__(self):
            self.asked, self.pictures = [], 0

        def offer(self, frame):
            self.pictures += 1

        def decide(self, text, obs):
            self.asked.append(text)
            return Decision(obs.elements[0], how="look") if text == "右下角那个" else Decision(None, "没把握")

    class Env(FakeEnv):
        note = ""

        def observe(self, step):
            o = super().observe(step)
            o.elements, o.window_title = [Element(7, "AXButton", "Equals", None, (0, 0, 10, 10))], self.note
            return o

    env, local, inbox = Env(), Local(), Inbox()
    brain = ScriptBrain([ChatResult("", [_tc("done", {"summary": "好了"}, 1)], Usage(), 0, raw_message={"content": None})])
    sess = LiveSession(brain, env, Capabilities(vision=True, tools=True),
                       lambda t: RunConfig(task=t, use_tools=True, stream=False, trace_dir=str(tmp_path)),
                       inbox, Speaker(enabled=False), log=lambda s: None, watch=False, local=local)
    for t in ("点等号", "右下角那个", "那个奇怪的东西", "退出"):
        inbox.put(Utterance(t, "script", time.time()))
    recs = sess._loop()
    assert [r.path for r in recs] == ["fast", "local", "model", "exit"]
    assert local.asked == ["右下角那个", "那个奇怪的东西"] and env.acted.count("click #7") == 2
    obs = env.observe(0)
    sess._show_local(obs)
    assert local.pictures == 1
    obs.window_title = "百度安全验证"          # captcha page: the on-device model must not act either
    assert sess._ask_local("右下角那个", obs) is None


def test_local_survives_a_server_that_drops_idle_connections():
    """llama-server closes keep-alive connections after ~5 s; every later question used to fail once."""
    import socket
    import threading

    from skydive_lite.local import _Slot
    ls = socket.create_server(("127.0.0.1", 0))

    def serve():
        for _ in range(3):
            c, _addr = ls.accept()
            c.recv(65536)
            body = b'{"choices": [{"message": {"content": "ok"}}]}'
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: keep-alive\r\n\r\n" % len(body) + body)
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    slot = _Slot(type("S", (), {"port": ls.getsockname()[1]})(), 0)
    for _ in range(3):
        assert slot.chat([{"role": "user", "content": "hi"}])["message"]["content"] == "ok"
    ls.close()


def _fake_app(root, pairs, lproj=False):
    """An app bundle whose only content is an English/Chinese text table."""
    import plistlib
    res = root / "Demo.app" / "Contents" / "Resources"
    if lproj:
        for lang, i, enc in (("en", 0, "utf-8"), ("zh-Hans", 1, "utf-16")):
            (res / f"{lang}.lproj").mkdir(parents=True)
            (res / f"{lang}.lproj" / "M.strings").write_text(
                "/* c */\n" + "\n".join(f'"k{n}" = "{p[i]}";' for n, p in enumerate(pairs)), encoding=enc)
    else:
        res.mkdir(parents=True)
        (res / "M.loctable").write_bytes(plistlib.dumps(
            {"en": {f"k{n}": p[0] for n, p in enumerate(pairs)}, "zh_CN": {f"k{n}": p[1] for n, p in enumerate(pairs)}}))
    return str(root / "Demo.app")


@pytest.mark.parametrize("lproj", [False, True])
def test_names_reads_an_apps_own_translations(tmp_path, lproj):
    from skydive_lite.names import Names
    app = _fake_app(tmp_path, [("Stopwatch", "秒表"), ("Timers…", "计时器"), ("%d laps", "%d 圈"), ("Lap", "Lap")], lproj)
    n = Names(cache_dir=str(tmp_path / "c"), sources=())
    n._bundles[7] = app
    assert n.others("秒表", 7) == [{"stopwatch"}, set()] and n.others("Timers", 7)[0] == {"计时器"}
    assert set(n.own(7)) == {"秒表", "stopwatch", "计时器", "timers"}       # formats and untranslated texts are left out
    assert n.others("秒表", 0) == [set(), set()] and n.own(999_999_999) == {}


def test_names_common_dictionary_is_cached_and_drops_rare_senses(tmp_path):
    from skydive_lite.names import Names
    for i in range(5):
        _fake_app(tmp_path / f"a{i}", [("Close", "关闭"), *([("Dismiss", "关闭")] if i == 0 else [])])
    n = Names(cache_dir=str(tmp_path / "c"), sources=(str(tmp_path / "a*" / "*.app"),))
    n.load_common()
    assert n.others("关闭") == [set(), {"close"}]
    again = Names(cache_dir=str(tmp_path / "c"), sources=())
    again.load_common()
    assert again.others("关闭") == [set(), {"close"}]


def test_local_finds_english_buttons_by_chinese_names_and_avoids_lookalikes(tmp_path, monkeypatch):
    from skydive_lite.names import Names
    n = Names(cache_dir=str(tmp_path / "c"), sources=())
    n._bundles[7] = _fake_app(tmp_path, [("Stopwatch", "秒表"), ("Polar", "极坐标")])
    o = _screen(("AXButton", "Stopwatch", (0, 0, 90, 40)), ("AXButton", "Polar", (200, 0, 90, 40)),
                ("AXButton", "Polar Log", (400, 0, 90, 40)))
    o.pid = 7
    lm, srv = _local(monkeypatch, point=(445, 20))
    lm.names = n
    assert lm.decide("切到秒表那一页", o).element.idx == 1 and lm.decide("选极坐标模板", o).element is None
    assert srv.asked                                              # "极坐标模板" is not an exact name, so it looked
    assert "太像" in lm.decide("双对数那个", o).why                  # Polar Log next to Polar: too alike to trust
    lm.close()


# ------------------------------------------------------------------ looking at the right moment (desktop.py)
@pytest.fixture
def desk(monkeypatch):
    """A desktop whose only window is streamed by the fake helper; `reads` are the times the controls were read."""
    import sys

    from skydive_lite import desktop as dk
    from skydive_lite.helper import Eyes
    win = {"window_id": 5, "pid": 20, "app_name": "Shop", "title": "", "layer": 0, "alpha": 1.0,
           "bounds": {"x": 0, "y": 0, "width": 200, "height": 100}}
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: [win])
    monkeypatch.setattr(dk.native, "display_points", lambda: (1920.0, 1080.0))
    monkeypatch.setattr(dk, "front_app", lambda: (20, "Shop"))
    eyes = Eyes([sys.executable, "-c", FAKE_HELPER])
    d = dk.Desktop(dk.CuaDriver(), eyes=eyes)
    d.reads = []
    monkeypatch.setattr(d, "_elements_for", lambda w, p: d.reads.append(time.monotonic()) or [])
    d.observe(0)
    eyes.wait_quiet(0.15, 1.0)
    d.reads.clear()
    yield d
    eyes.close()


def _page_change(d, second_after):
    """A click after which the page dims at once and shows its new content a moment later; returns that moment."""
    import threading
    d._acted_at = time.monotonic()
    done = []

    def later():
        d.eyes.call("tick", delta=300)
        time.sleep(second_after)
        d.eyes.call("tick", delta=300)
        done.append(time.monotonic())
    t = threading.Thread(target=later)
    t.start()
    return t, done


def test_look_waits_for_the_new_page_and_reads_controls_after_it(desk):
    t, done = _page_change(desk, 0.18)
    desk.settle(Action("click"))
    desk.observe(1)
    t.join()
    assert len(desk.reads) == 1 and desk.reads[0] >= done[0]      # picture and control list show the same page


def test_a_tiny_change_is_shown_to_the_model_and_counts_as_a_reaction(desk):
    """A toggle whose icon only changes colour: no thumbnail pixel differs, but the window was redrawn."""
    desk._acted_at, desk._pressed = time.monotonic(), ("shuffle",)
    desk.eyes.call("tick", delta=0)
    desk.settle(Action("click"))
    o = desk.observe(1)
    assert o.changed and "很小" in o.note and not desk._deaf      # picture is sent; a second click would switch it back
    desk._acted_at, desk._pressed = time.monotonic(), ("dead",)
    desk.settle(Action("click"))
    assert desk.observe(2).changed and desk._deaf == {("dead",)}     # nothing redrawn at all: mouse next time
    assert not desk.observe(3).changed                              # nothing done since: do not send the same picture


def test_without_the_stream_controls_are_read_again_when_the_page_changed(monkeypatch):
    from skydive_lite import desktop as dk
    win = {"window_id": 5, "pid": 20, "app_name": "Shop", "title": "", "layer": 0, "alpha": 1.0, "bounds": _b(0, 0, 200, 100)}
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: [win])
    monkeypatch.setattr(dk, "front_app", lambda: (10, "Claude"))
    d = dk.Desktop(dk.CuaDriver())
    t0 = time.monotonic()
    page = lambda: "old" if time.monotonic() - t0 < 0.2 else "new"      # the page takes a moment to change
    monkeypatch.setattr(d, "_behind_frame", lambda w: Frame(jpeg=b"", capture_w=200, capture_h=100, model_w=200, model_h=100,
                                                            thumb=bytes([200 if page() == "new" else 0] * 100)))
    seen = []
    monkeypatch.setattr(d, "_elements_for", lambda w, p: seen.append(page()) or [])
    d.settle(Action("click"))
    d.observe(1, only=win)
    assert seen[-1] == "new"


def test_locked_screen_ends_the_task_instead_of_wasting_requests(tmp_path):
    class Locks(FakeEnv):
        def observe(self, step):
            o = super().observe(step)
            if self.acted:
                o.app = "loginwindow"
            return o
    brain, env = ScriptBrain([ChatResult("", [_tc("click", {"element": 1}, 1)], Usage(), 0, raw_message={"content": None})]), Locks()
    res = Agent(brain, env, Capabilities(vision=True, tools=True), RunConfig(task="t", use_tools=True, trace_dir=str(tmp_path)),
                log=lambda s: None).run()
    assert res.status == "needs_user" and "锁定" in res.summary and len(brain.requests) == 1


# ------------------------------------------------------------------ safety rules
def _scene(role="AXButton", label="", app="Safari", title="", value=None):
    e = Element(idx=1, role=role, label=label, value=value, frame=(100, 100, 60, 30))
    return Observation(step=0, frame=frame(), elements=[e], app=app, shown_app=app, window_title=title)


CLICK1 = Action("click", target=Target(element=1))


def _dialog(o, moved=True):
    """The app's own question: a new pair of buttons next to each other."""
    e = dataclasses.replace(o.elements[0], frame=(400, 300, 60, 30)) if moved else o.elements[0]
    return dataclasses.replace(o, elements=[e, Element(2, "AXButton", "取消", None, (e.frame[0] - 80, e.frame[1], 60, 30))])


@pytest.mark.parametrize("action,scene,level", [
    # clicks: buttons that send, delete, install ... in Chinese and English
    *[(CLICK1, {"label": t}, "ask") for t in (
        "删除", "移到废纸篓", "清空回收站", "发送", "提交", "下单", "支付", "退出登录", "不保存", "允许", "安装", "格式化",
        "卸载此应用", "转账", "续费", "订阅", "退款", "取消订单", "解散群聊", "清除聊天记录", "Deploy", "Refund", "Delete", "Send", "Move to Trash", "Sign Out", "Log out", "Don’t Save", "Install", "Allow",
        "Empty Trash", "Checkout", "Send message to Bob from accounting", "Unsubscribe")],
    *[(CLICK1, {"label": t}, "ok") for t in ("保存", "取消", "下一步", "搜索", "打开", "Cancel", "Next", "Search", "7", "Play",
                                             "Sender", "Postcard", "发布会回顾", "安装说明", "支付宝", "Order history", "删除记录",
                                             "清除", "Installation guide")],
    # the last step of a payment is never pressed, whoever agrees
    *[(CLICK1, {"label": t}, "deny") for t in ("立即支付", "确认付款", "提交订单", "Pay now", "Place your order")],
    (CLICK1, {"label": "支付方式"}, "ok"), (CLICK1, {"label": "Format", "role": "AXMenuBarItem"}, "ok"),
    (Action("menu", text="文件 > 移到废纸篓"), {}, "ask"), (Action("menu", text="Format > Make Plain Text"), {}, "ok"),
    (Action("type", target=Target(element=1), text="123456"), {"role": "AXTextField", "label": "短信验证码"}, "deny"),
    (CLICK1, {"label": "删除", "role": "AXMenuItem"}, "ask"),
    (CLICK1, {"label": "删除", "role": "AXStaticText"}, "ask"),
    # a headline that talks about deleting is not a delete button
    (CLICK1, {"label": "How to delete your old account in five steps", "role": "AXLink"}, "ok"),
    (CLICK1, {"label": "手机里误删除的照片应该怎么找回来，一篇文章讲清楚", "role": "AXLink"}, "ok"),
    (CLICK1, {"label": "Delete", "app": "Calculator"}, "ok"),
    # the same button hit by coordinates
    (Action("click", target=Target(x=80, y=75)), {"label": "删除"}, "ask"),
    (Action("click", target=Target(x=600, y=500)), {"label": "删除"}, "ok"),
    (Action("right_click", target=Target(element=1)), {"label": "删除"}, "ok"),
    # keys
    (Action("key", text="cmd+q"), {}, "ask"), (Action("key", text="command+delete"), {}, "ask"),
    (Action("key", text="shift+cmd+q"), {}, "ask"), (Action("key", text="cmd+c"), {}, "ok"),
    (Action("key", text="return"), {}, "ok"), (Action("key", text="return"), {"app": "WeChat"}, "ask"),
    (Action("key", text="delete"), {}, "ok"),
    # typing
    (Action("type", text="你好", submit=True), {"app": "Messages"}, "ask"),
    (Action("type", text="你好"), {"app": "Messages"}, "ok"),
    (Action("type", text="北京天气", submit=True), {}, "ok"),
    (Action("type", target=Target(element=1), text="hunter2"), {"role": "AXSecureTextField"}, "deny"),
    (Action("type", text="4111 1111 1111 1111"), {}, "deny"), (Action("type", text="4111 1111 1111 1112"), {}, "ok"),
    (Action("type", text="sk-" + "a1B2" * 8), {}, "deny"), (Action("type", text="13800138000"), {}, "ok"),
    (Action("open_app", text="1Password"), {}, "deny"), (Action("open_app", text="Calculator"), {}, "ok"),
])
def test_every_action_is_graded(action, scene, level):
    from skydive_lite.guard import judge
    v = judge(action, _scene(**scene), Capabilities(coord_mode="pixel"), task="随便")
    assert v.level == level and bool(v.why) == (level != "ok")


def test_numbers_the_user_dictated_may_be_typed():
    from skydive_lite.guard import judge
    a = Action("type", text="4111111111111111")
    assert judge(a, _scene(), Capabilities(), task="在卡号里填 4111111111111111").level == "ok"


class _RiskyEnv(FakeEnv):
    def observe(self, step):
        return dataclasses.replace(_scene(label="发送", app="Mail"), step=step)


def _run_with_answer(tmp_path, answer, replies=None, brain=ScriptBrain, **cfg):
    asked = []
    env = _RiskyEnv()
    b = brain(replies or [ChatResult("", [_tc("click", {"element": 1}, 1)], Usage(), 0, raw_message={}),
                          ChatResult("", [_tc("done", {"summary": "ok"}, 2)], Usage(), 0, raw_message={})])
    ag = Agent(b, env, Capabilities(vision=True, tools=True), RunConfig(task="t", trace_dir=str(tmp_path), **cfg),
               log=lambda s: None)
    ag.ask = lambda q: asked.append(q) or answer
    return ag.run(), env.acted, asked, b


@pytest.mark.parametrize("brain", [ScriptBrain, StreamBrain])
@pytest.mark.parametrize("answer,status,acted", [
    ("确定", "done", 1), ("可以吧", "done", 1), ("取消", "interrupted", 0), ("停", "interrupted", 0), (None, "needs_user", 0),
    ("等一下，先改个标题", "done", 0)])
def test_risky_actions_wait_for_a_yes(tmp_path, brain, answer, status, acted):
    res, done, asked, b = _run_with_answer(tmp_path, answer, brain=brain)
    assert res.status == status and len(done) == acted and len(asked) == 1 and "发送" in asked[0]
    if answer and answer.startswith("等"):        # neither yes nor no: the model hears it
        assert "先改个标题" in json.dumps(b.requests[1], ensure_ascii=False)


def test_the_apps_own_confirmation_dialog_is_not_asked_about_again(tmp_path):
    def scenes(dialog, same_place=False):
        class Env(FakeEnv):
            def observe(self, step):
                o = _scene(label="删除", app="云盘")
                return dataclasses.replace(_dialog(o, moved=not same_place) if dialog(step) else o, step=step)
        env, asked = Env(), []
        click = [ChatResult("先点删除。", [_tc("click", {"element": 1}, i)], Usage(), 0, raw_message={}) for i in range(3)]
        ag = Agent(ScriptBrain([*click, ChatResult("", [_tc("done", {}, 9)], Usage(), 0, raw_message={})]), env,
                   Capabilities(tools=True), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
        ag.ask = lambda q: asked.append(q) or "好"
        ag.run()
        return len(env.acted), len(asked)
    assert scenes(lambda step: step == 1) == (3, 2)          # menu: asked; dialog: covered by that; next file: asked
    assert scenes(lambda step: False)[1] == 3                # no dialog in between: three separate deletions
    assert scenes(lambda step: step == 1, same_place=True)[1] == 3     # some Cancel appeared, but "delete" is the next item's


def test_nobody_to_ask_means_no(tmp_path):
    env = _RiskyEnv()
    b = ScriptBrain([ChatResult("", [_tc("click", {"element": 1}, 1)], Usage(), 0, raw_message={})])
    res = Agent(b, env, Capabilities(tools=True), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None).run()
    assert res.status == "needs_user" and env.acted == []


def test_model_can_ask_the_user(tmp_path):
    replies = [ChatResult("", [_tc("ask_user", {"question": "哪个张伟？"}, 1)], Usage(), 0, raw_message={}),
               ChatResult("", [_tc("done", {"summary": "ok"}, 2)], Usage(), 0, raw_message={})]
    res, acted, asked, b = _run_with_answer(tmp_path, "市场部的", replies)
    assert res.status == "done" and asked == ["哪个张伟？"] and acted == []
    assert "用户回答：市场部的" in json.dumps(b.requests[1], ensure_ascii=False)


def test_confirm_all_asks_before_ordinary_actions(tmp_path):
    replies = [ChatResult("", [_tc("key", {"combo": "tab"}, 1)], Usage(), 0, raw_message={}),
               ChatResult("", [_tc("done", {"summary": "ok"}, 2)], Usage(), 0, raw_message={})]
    _, acted, asked, _ = _run_with_answer(tmp_path, "好", replies, confirm_all=True)
    assert len(asked) == 1 and acted == ["key tab"]


def test_agent_waits_while_the_user_is_typing(tmp_path):
    class Hands:
        n = 0

        def idle(self):
            self.n += 1
            return 0.1 if self.n < 4 else 5.0
    env = FakeEnv()
    env.uses_hands = lambda a, obs: a.kind == "key"
    b = ScriptBrain([ChatResult("", [_tc("key", {"combo": "tab"}, 1)], Usage(), 0, raw_message={}),
                     ChatResult("", [_tc("key", {"combo": "tab"}, 2)], Usage(), 0, raw_message={}),
                     ChatResult("", [_tc("done", {"summary": "ok"}, 3)], Usage(), 0, raw_message={})])
    ag = Agent(b, env, Capabilities(tools=True), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    ag.hands = Hands()
    assert ag.run().status == "done" and env.acted == ["key tab"]          # not the first time, but after a new look


def test_escape_twice_is_the_emergency_stop():
    from skydive_lite.native import UserInput
    hit = []
    u = UserInput(on_stop=lambda: hit.append(1))
    for t, code in ((0.0, 53), (2.0, 53), (2.5, 0), (2.6, 53)):       # too slow; another key in between
        u.seen(10, code, t)
    assert not hit
    u.seen(10, 53, 3.0)
    assert hit == [1]


def test_inbox_ask_returns_the_finished_answer():
    import threading

    from skydive_lite.live import Inbox, Utterance
    box, shown = Inbox(), []
    box.on_ask = shown.append
    threading.Timer(0.05, lambda: box.put(Utterance("确定", "stdin"))).start()
    assert box.ask("可以吗？", timeout=3) == "确定" and shown == ["可以吗？", ""] and box.asking == ""
    assert box.ask("可以吗？", timeout=0.3) is None


def test_yes_and_no():
    from skydive_lite.intent import yes_or_no
    assert all(yes_or_no(t) is True for t in ("确定", "好的。", "可以啊", "嗯", "OK", "y", "发吧"))
    assert all(yes_or_no(t) is False for t in ("取消", "不要", "不行！", "停", "先别", "先别发", "不要删了", "还是别发了吧", "no"))
    assert all(yes_or_no(t) is None for t in ("改成明天", "发给李娜", "确定是发给张伟的吗", "不要发给他，发给李娜"))


def test_point_and_ask_in_both_encodings():
    assert decode_line('point #3 "点这里"') == Action("point", target=Target(element=3), text="点这里")
    assert decode_line('ask "发给谁？"') == Action("ask_user", text="发给谁？")
    assert decode_tool_call("point", {"element": 3, "text": "这"}).kind == "point"
    with pytest.raises(DecodeError):
        decode_tool_call("ask_user", {})


# ------------------------------------------------------------------ text read from the picture
def test_picture_text_gets_numbers_only_where_no_control_stands_for_it():
    from skydive_lite.desktop import PICTURE_TEXT, add_picture_text, format_elements
    save = Element(1, "AXButton", "保存 文稿", None, (100, 100, 200, 40))
    f = dataclasses.replace(frame(900, 580, 900, 580), offset_x=50, offset_y=50)
    lines = [{"text": "保存文稿", "box": [60, 55, 80, 20]},            # the button's own text
             {"text": "开始游戏", "box": [350, 150, 100, 20]}, {"text": "口", "box": [5, 5, 9, 9]},
             {"text": "7", "box": [400, 300, 9, 9]}, {"text": "▶", "box": [5, 50, 9, 9]}]
    out = add_picture_text([save], lines, f, pid=7)
    assert [e.label for e in out] == ["保存 文稿", "开始游戏", "7"]
    e = out[1]
    assert (e.idx, e.role, e.pid) == (2, PICTURE_TEXT, 7) and e.center == (450, 210)
    assert '#2 PictureText "开始游戏"' in format_elements(out)


def test_unread_share_is_high_only_without_controls():
    from skydive_lite.desktop import unread_share
    thumb = bytes(255 if (x // 3 + y // 3) % 2 and y < 50 else 0 for y in range(100) for x in range(160))   # busy top half
    geom = (0, 0, 1600, 1000)
    assert unread_share([], thumb, geom)[1] == 1.0
    window = Element(1, "AXGroup", "整个窗口", None, (0, 0, 1600, 1000))         # a container explains nothing
    assert unread_share([window], thumb, geom)[1] == 1.0
    rows = [Element(i, "AXButton", f"第 {i} 行", None, (0, i * 100, 1600, 100)) for i in range(5)]
    assert unread_share(rows, thumb, geom)[1] < 0.1
    assert unread_share([], bytes(16000), geom) == (0, 0.0)                       # empty window


def test_picture_text_is_clicked_with_the_mouse_and_graded_like_a_button():
    from skydive_lite.desktop import PRESS_ROLES
    from skydive_lite.guard import judge
    assert "AXPictureText" not in PRESS_ROLES
    assert judge(CLICK1, _scene(role="AXPictureText", label="删除存档"), Capabilities()).level == "ask"


# ------------------------------------------------------------------ menu bar app
def test_actions_are_described_in_everyday_words():
    from skydive_lite.helper.panel import plain
    obs = _scene(role="AXButton", label="发送")
    assert plain(CLICK1, obs) == "点“发送”"
    assert plain(Action("type", text="你好", submit=True), obs) == "输入“你好”，回车"
    assert plain(Action("key", text="return"), obs) == "按 回车"
    assert plain(Action("scroll", direction="down"), obs) == "往下翻"
    assert plain(Action("open_app", text="Safari"), obs) == "打开 Safari"


class _FakePanel:
    def __init__(self):
        self.sent = []

    def send(self, ev, **kw):
        self.sent.append((ev, kw))

    def result(self, status, text):
        self.sent.append(("result", {"text": text}))


def _app(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from skydive_lite import app as m
    from skydive_lite.live import Inbox, Speaker
    monkeypatch.setattr(m, "HOME", str(tmp_path))
    monkeypatch.setattr(m, "CHOICE", str(tmp_path / "app.json"))
    monkeypatch.setattr(m, "ENV", str(tmp_path / ".env"))
    monkeypatch.delenv("ZHIPUAI_API_KEY", raising=False)
    a = argparse.Namespace(provider=None, model=None)
    app = m.App(a, _FakePanel(), None, Inbox(), Speaker(enabled=False))
    app.sess = SimpleNamespace(brain=None, caps=None)
    return m, app


def test_a_key_is_stored_only_after_it_worked_and_only_for_the_user(tmp_path, monkeypatch):
    m, app = _app(tmp_path, monkeypatch)
    (tmp_path / ".env").write_text("OTHER=1\nZHIPUAI_API_KEY=old\n")

    def refuse(provider, model):
        raise RuntimeError("HTTP 401: bad key")
    app.connect = refuse
    app.try_model("glm", "glm-v", "wrong-key")
    assert app.panel.sent[-1] == ("setup_result", {"ok": False, "text": "API Key 不对"})
    assert "old" in (tmp_path / ".env").read_text() and "ZHIPUAI_API_KEY" not in os.environ and app.sess.brain is None

    app.connect = lambda provider, model: ("client", Capabilities(vision=True))
    app.try_model("glm", "glm-v", "good-key")
    assert app.panel.sent[-1][1]["ok"] is True and app.sess.brain == "client"
    assert (tmp_path / ".env").read_text() == "OTHER=1\nZHIPUAI_API_KEY=good-key\n"
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
    assert m.load_choice() == {"provider": "glm", "model": "glm-v"}
    assert "ZHIPUAI_API_KEY" not in os.environ          # programs started later do not inherit it


def test_a_model_without_eyes_is_refused(tmp_path, monkeypatch):
    m, app = _app(tmp_path, monkeypatch)
    app.connect = lambda provider, model: ("client", Capabilities(vision=False))
    app.try_model("ollama", "text-only", "")
    assert app.panel.sent[-1][1]["ok"] is False and "看不了图" in app.panel.sent[-1][1]["text"] and m.load_choice() == {}


def test_panel_events_become_utterances(tmp_path, monkeypatch):
    _, app = _app(tmp_path, monkeypatch)
    app.on_event({"answer": "确定"})                    # nobody asked: a late click on the button does nothing
    app.on_event({"text": "点保存"})
    app.on_event({"stop": True})
    got = [app.inbox.get(0.1), app.inbox.get(0.1), app.inbox.get(0.01)]
    assert [u.text if u else None for u in got] == ["点保存", "停", None]


def test_our_own_windows_do_not_exist_for_the_agent(monkeypatch):
    from skydive_lite import native
    all_windows = native.windows_front_to_back()
    if not all_windows:
        pytest.skip("no window server")
    monkeypatch.setattr(native, "OURS", {all_windows[0]["pid"]})
    assert all_windows[0]["pid"] not in {w["pid"] for w in native.windows_front_to_back()}


# ------------------------------------------------------------------ interface for other agents, replay
class _McpEnv(FakeEnv):
    label = "下一页"

    def observe(self, step):
        o = _scene(label=self.label)
        o.changed = False
        return o


def _mcp(tmp_path, monkeypatch, ask=None, connect=None, env=None):
    import functools
    import io

    from skydive_lite import desktop, mcp
    from skydive_lite.live import Inbox
    monkeypatch.setattr(desktop, "screen_locked", lambda: False)
    monkeypatch.setattr(mcp, "RunConfig", functools.partial(RunConfig, trace_dir=str(tmp_path)))
    out = io.StringIO()
    s = mcp.Server(env or _McpEnv(), Inbox(), connect, out, ask)

    def call(*messages):
        """Send the messages, let the worker finish, return the answers."""
        for m in messages:
            s.receive(json.dumps({"jsonrpc": "2.0", **m}) if isinstance(m, dict) else m)
        s.jobs.put(None)
        s.work()
        got = [json.loads(ln) for ln in out.getvalue().splitlines()]
        out.seek(0)
        out.truncate()
        return got
    return s, call


def _use(rid, name, **args):
    return {"id": rid, "method": "tools/call", "params": {"name": name, "arguments": args}}


def test_mcp_handshake_and_tool_list(tmp_path, monkeypatch):
    _, call = _mcp(tmp_path, monkeypatch)
    hello, tools, nope, bad = call({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                                   {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"},
                                   {"id": 3, "method": "resources/list"}, "{broken")
    assert hello["result"]["protocolVersion"] == "2025-03-26" and hello["result"]["serverInfo"]["name"] == "skydive-lite"
    assert [t["name"] for t in tools["result"]["tools"]] == ["look", "act", "do_task"]
    assert nope["error"]["code"] == -32601 and bad["error"]["code"] == -32700


def test_mcp_act_needs_a_look_first_and_returns_the_new_state(tmp_path, monkeypatch):
    s, call = _mcp(tmp_path, monkeypatch)
    early, looked, done = call(_use(1, "act", commands="click #1"), _use(2, "look"), _use(3, "act", commands="click #1\nkey down"))
    assert early["result"]["isError"] and "look" in early["result"]["content"][0]["text"]
    assert "#1" in looked["result"]["content"][0]["text"] and looked["result"]["content"][1]["mimeType"] == "image/jpeg"
    assert "未重复发送" not in looked["result"]["content"][0]["text"]         # there is a picture with every answer
    assert s.desk.acted == ["click #1", "key down"] and not done["result"]["isError"]


def test_mcp_runs_nothing_when_one_command_is_unreadable(tmp_path, monkeypatch):
    s, call = _mcp(tmp_path, monkeypatch)
    _, r = call(_use(1, "look"), _use(2, "act", commands="click #1\n请点击确定"))
    assert r["result"]["isError"] and s.desk.acted == []


def test_mcp_asks_the_person_not_the_calling_agent(tmp_path, monkeypatch):
    env, asked = _McpEnv(), []
    env.label = "发送"
    for answer, acted in (("取消", []), (None, []), ("确定", ["click #1"])):
        s, call = _mcp(tmp_path, monkeypatch, env=env, ask=lambda q, a=answer: asked.append(q) or a)
        _, r = call(_use(1, "look"), _use(2, "act", commands="click #1\nkey down"))
        assert s.desk.acted[:1] == acted and r["result"]["isError"] is (not acted)
    assert len(asked) == 3 and "发送" in asked[0]


def test_mcp_stop_ends_the_batch_and_cancelled_calls_do_not_start(tmp_path, monkeypatch):
    from skydive_lite.live import Utterance
    s, call = _mcp(tmp_path, monkeypatch)
    act = s.desk.act

    def esc_after_the_first(a, obs, caps):
        r = act(a, obs, caps)
        s.stop()                                    # Esc Esc while this call runs
        return r
    s.inbox.put(Utterance("停", "esc"))             # an old one, from before anything ran, stops nothing
    s.desk.act = esc_after_the_first
    _, r, waiting = call(_use(1, "look"), _use(2, "act", commands="click #1\nclick #1"), _use(3, "act", commands="key up"))
    assert "喊停" in r["result"]["content"][0]["text"] and waiting["result"]["isError"] and s.desk.acted == ["click #1"]
    r, = call({"method": "notifications/cancelled", "params": {"requestId": 8}}, _use(8, "act", commands="key up"))
    assert r["id"] == 8 and "没有执行" in r["result"]["content"][0]["text"] and s.desk.acted == ["click #1"]


def test_mcp_do_task_uses_the_configured_model(tmp_path, monkeypatch):
    brain = ScriptBrain([ChatResult("", [_tc("done", {"summary": "好了"}, 1)], Usage(1, 0, 1), 0.1, raw_message={"content": None})])
    _, call = _mcp(tmp_path, monkeypatch, connect=lambda: (brain, Capabilities(vision=True, tools=True)))
    r, = call(_use(1, "do_task", task="看一眼"))
    assert r["result"]["content"][0]["text"].startswith("done：好了") and not r["result"]["isError"]


def test_replay_page_shows_steps_questions_and_escapes_what_was_on_screen(tmp_path):
    from skydive_lite import replay
    f = tmp_path / "r.jsonl"
    (tmp_path / "r-frames").mkdir()
    (tmp_path / "r-frames" / "000.jpg").write_bytes(b"\xff\xd8x")
    events = [{"event": "run_start", "t": 0, "task": "发邮件\n（此前…）"},
              {"event": "response", "step": 1, "text": "<script>alert(1)</script>", "latency": 1.94},
              {"event": "confirm", "step": 1, "question": "要点发送", "answer": "确定", "allowed": True},
              {"event": "action", "step": 1, "action": "click #1", "result": {"ok": False, "error": "没反应"}, "ms": 8},
              {"event": "observe", "step": 1, "ms": 364},
              {"event": "run_end", "status": "needs_user", "summary": "要你来", "steps": 1, "seconds": 3.2}]
    f.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + '\n{"event": "cut o')
    page = open(replay.main(str(f), None), encoding="utf-8").read()
    assert "<h1>发邮件</h1>" in page and "<script>alert" not in page and "等你处理" in page
    assert "问你：要点发送" in page and "li class=no" in page and "模型 1.9 秒 · 看画面 0.4 秒" in page and "data:image/jpeg" in page


# ------------------------------------------------------------------ installed app
def test_permission_guide_waits_for_the_user_and_starts_afresh(monkeypatch):
    import queue
    import threading

    from skydive_lite import app, native
    panel = _FakePanel()
    panel.events, panel.closed, panel.close = queue.Queue(), threading.Event(), lambda: panel.sent.append(("closed", {}))
    answers = iter([["辅助功能", "屏幕录制"], ["屏幕录制"], []])
    monkeypatch.setattr(app, "missing", lambda: next(answers))
    monkeypatch.setattr(native, "request_access", lambda: panel.sent.append(("requested", {})))
    monkeypatch.setattr(app.subprocess, "run", lambda argv, **kw: panel.sent.append(("open", {"what": argv[1]})))
    monkeypatch.setattr(app.os, "execv", lambda *a: panel.sent.append(("restart", {})))
    panel.events.put({"answer": "确定"})
    app.get_permissions(panel, wait=0.01)
    assert [e for e, _ in panel.sent] == ["ask", "requested", "open", "closed", "restart"]
    assert "辅助功能" in panel.sent[0][1]["text"] and panel.sent[2][1]["what"].endswith("Privacy_Accessibility")

    monkeypatch.setattr(app, "missing", lambda: ["屏幕录制"])
    panel.events.put({"answer": "取消"})
    assert app.get_permissions(panel, wait=0.01) is False


def test_install_does_not_touch_an_app_of_the_same_name_that_is_not_ours(tmp_path):
    import plistlib

    from skydive_lite import bundle
    c = tmp_path / "Skydive Lite.app" / "Contents"
    c.mkdir(parents=True)
    (c / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.someone.else"}))
    with pytest.raises(SystemExit, match="没有动它"):
        bundle.install(str(tmp_path))
    assert (c / "Info.plist").exists()


@pytest.mark.parametrize(("spoil", "mode", "measured"), [(0, "norm1000", True), (200, "pixel", False)])
def test_two_good_answers_are_enough_to_know_the_coordinate_convention(monkeypatch, spoil, mode, measured):
    """A small local model answers only half of the questions; both answers hit when read as 0-1000."""
    import random
    truths, asked = {}, []

    def answer(client, png, prompt, tools=None):
        asked.append(1)
        if len(asked) > 2:
            return "", []
        x, y = truths[re.search(r"（(\w+)）", prompt)[1]]
        return f"click @{x / 1.28 + spoil * (len(asked) == 2):.0f},{y / 0.72:.0f}", []
    monkeypatch.setattr("skydive_lite.probe._ask", answer)
    import skydive_lite.probe as m
    rect = m.Canvas.rect

    def spy(self, x, y, w, h, rgb):
        for name, col in m.COLORS.items():
            if rgb == col:
                truths[name] = (x + w / 2, y + h / 2)
        rect(self, x, y, w, h, rgb)
    monkeypatch.setattr(m.Canvas, "rect", spy)
    caps, _ = probe_grounding(None, random.Random(5), 1280, 720, lambda s: None)
    assert caps.coord_mode == mode and (caps.grounding_err_px is not None) is measured


# ------------------------------------------------------------------ ways around the safety rules (from a review)
def _level(a, obs, plan="", task=""):
    from skydive_lite.guard import judge
    return judge(a, obs, Capabilities(), task, plan).level


def test_every_way_to_press_a_risky_button_is_asked_about():
    send = _scene(label="发送")
    assert _level(Action("type", target=Target(element=1), text=""), send) == "ask"        # typing clicks there first
    assert _level(Action("type", target=Target(element=1), text="hi"), _scene("AXTextField", "发送给")) == "ok"
    assert _level(Action("key", text="cmd+return"), send) == "ask"
    trash = _scene(label="废纸篓")
    assert _level(Action("drag", target=Target(x=5, y=5), target2=Target(element=1)), trash) == "ask"
    nameless = _scene(label="")
    assert _level(CLICK1, nameless, "点垃圾桶图标删除这封邮件") == "ask" and _level(CLICK1, nameless, "点返回箭头") == "ok"
    assert _level(Action("type", text="do shell script"), _scene(app="Script Editor")) == "ask"
    lock = _scene("AXCheckBox", "FileVault", app="System Settings", title="Privacy & Security")
    assert _level(CLICK1, lock) == "ask" and _level(CLICK1, _scene("AXCheckBox", "深色", app="System Settings", title="Appearance")) == "ok"


def test_secrets_named_by_another_program_are_not_typed(tmp_path):
    a = Action("type", text="4111 1111 1111 1111")
    for own, level in ((True, "ok"), (False, "deny")):
        cfg = RunConfig(task="输入 4111 1111 1111 1111", own_words=own, trace_dir=str(tmp_path))
        assert Agent(None, FakeEnv(), Capabilities(), cfg)._grade(a, _scene())[0] == level


def test_a_closer_look_cannot_move_a_click_onto_a_risky_button(tmp_path, monkeypatch):
    from skydive_lite.agent import Trace
    env, asked = FakeEnv(), []
    agent = Agent(None, env, Capabilities(), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    agent.ask = lambda q: asked.append(q) or "取消"
    obs = _scene(label="发送")
    monkeypatch.setattr(agent, "_maybe_refine", lambda a, o, *r: (CLICK1, o, "moved"))
    ok, _ = agent._execute(Action("click", target=Target(x=900, y=700)), obs, "", Trace(agent.cfg), 1)
    assert not ok and asked and env.acted == []


def test_a_yes_does_not_cover_a_later_deletion(tmp_path):
    from skydive_lite.agent import Trace
    env, asked = FakeEnv(), []
    agent = Agent(None, env, Capabilities(), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    agent.ask = lambda q: asked.append(q) or "确定"
    t = Trace(agent.cfg)
    first, dialog = _scene(label="删除"), _dialog(_scene(label="删除"))
    agent._execute(CLICK1, first, "", t, 1)
    agent._execute(CLICK1, dialog, "", t, 2)                     # the app's own "delete? [cancel] [delete]"
    assert len(asked) == 1 and len(env.acted) == 2
    agent._execute(CLICK1, first, "", t, 3)
    agent._execute(CLICK1, _scene(label="文件 B"), "", t, 4)       # picks something else
    agent._execute(CLICK1, dialog, "", t, 5)
    assert len(asked) == 3


def test_stop_during_a_question_or_closer_look_prevents_the_action(tmp_path):
    from skydive_lite.agent import Trace
    from skydive_lite.live import Inbox, Utterance
    env = FakeEnv()
    agent = Agent(None, env, Capabilities(), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    agent.inbox = Inbox()
    agent.inbox.put(Utterance("停", "esc"))
    ok, line = agent._execute(CLICK1, _scene(label="下一页"), "", Trace(agent.cfg), 1)
    assert not ok and "喊停" in line and env.acted == [] and agent.inbox.pending()


def test_records_are_private_and_without_secrets(tmp_path):
    from skydive_lite.agent import Trace
    from skydive_lite.desktop import format_elements
    t = Trace(RunConfig(task="t", trace_dir=str(tmp_path / "runs")))
    key = "sk-" + "a1B2" * 8
    t.write("response", text=f"key {key} card 4111-1111-1111-1111 order 1234567890123456")
    t.close()
    text = open(t.path).read()
    assert key not in text and "4111-1111" not in text and "1234567890123456" in text
    assert os.stat(t.path).st_mode & 0o777 == 0o600
    assert key not in format_elements([Element(1, "AXStaticText", key, None, (0, 0, 9, 9))])


def test_nothing_is_looked_at_after_stop_sharing_until_the_next_request(tmp_path, eyes, monkeypatch):
    from skydive_lite import desktop as dk
    d = dk.Desktop(dk.CuaDriver(), eyes=eyes)
    eyes.can_see, eyes.user_stopped = False, True
    monkeypatch.setattr(dk, "front_app", lambda: pytest.fail("looked"))
    agent = Agent(ScriptBrain([]), d, Capabilities(), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    r = agent.run()
    assert r.status == "needs_user" and "停止共享" in r.summary
    eyes.allow_again()
    assert eyes.can_see and not eyes.user_stopped


def test_a_button_that_became_risky_since_the_look_is_not_pressed(eyes, monkeypatch):
    d, obs, clicks = _press_desk(eyes, monkeypatch)
    obs.elements.append(Element(5, "AXButton", "下一步", None, (0, 80, 10, 10), "e1:9", 20))
    r = d.act(Action("click", target=Target(element=5)), obs, Capabilities())
    assert not r["ok"] and "立即付款" in r["error"] and not clicks


def test_input_is_refused_when_the_screen_has_moved_on(eyes, monkeypatch):
    from skydive_lite import desktop as dk
    d, obs, clicks = _press_desk(eyes, monkeypatch)
    typed = []
    monkeypatch.setattr(dk.native, "type_text", typed.append)
    monkeypatch.setattr(dk, "front_app", lambda: (77, "Mail"))
    d._front_pid = 20
    assert "Mail" in d.act(Action("type", text="hi"), obs, Capabilities())["error"] and not typed
    monkeypatch.setattr(dk, "front_app", lambda: (20, "Test"))
    monkeypatch.setattr(eyes, "secret_focus", lambda: True)
    assert "密码" in d.act(Action("type", text="hi"), obs, Capabilities())["error"] and not typed
    prompt = {"window_id": 9, "pid": 9, "app_name": next(iter(dk.SYSTEM_PROMPT_APPS)), "title": "", "layer": 0, "alpha": 1.0,
              "bounds": {"x": 0, "y": 0, "width": 400, "height": 200}}
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: [prompt])
    assert "权限" in d.act(Action("click", target=Target(element=4)), obs, Capabilities())["error"] and not clicks


class _Page:
    """Eyes for a page that has changed since the look: what is there now, and what has the focus."""
    can_see = can_press = alive = True
    user_stopped = False

    def __init__(self, at=("AXButton", ""), focus=None):
        self.now, self.focus = at, focus or {}

    def at(self, x, y, pid=0):
        return self.now

    def focused(self):
        return self.focus

    def secret_focus(self):
        return self.focus.get("secure", False)


def _page_desk(monkeypatch, page):
    from skydive_lite import desktop as dk
    did = []
    monkeypatch.setattr(dk.native, "available", lambda: True)
    monkeypatch.setattr(dk.native, "windows_front_to_back", list)
    monkeypatch.setattr(dk, "front_app", lambda: (20, "Safari"))
    for name in ("click", "key", "drag"):
        monkeypatch.setattr(dk.native, name, lambda *a, _n=name, **k: did.append(_n))
    d = dk.Desktop(dk.CuaDriver(), eyes=page)
    monkeypatch.setattr(d, "_pt", lambda x, y: (x, y))
    return d, did


def test_what_is_there_now_counts_not_what_the_picture_showed(tmp_path, monkeypatch):
    from skydive_lite.agent import Trace
    d, did = _page_desk(monkeypatch, _Page(("AXButton", "删除全部")))
    obs = dataclasses.replace(_scene(label="下一步"), pid=20)
    at = Action("click", target=Target(x=80, y=70))
    caps = Capabilities(coord_mode="pixel")
    asked = []
    agent = Agent(None, d, caps, RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    agent.ask = lambda q: asked.append(q) or "取消"
    agent._execute(at, obs, "点下一步", Trace(agent.cfg), 1)
    assert "删除全部" in asked[0] and not did                       # the model's click: the user is asked about the new button
    r = d.act(at, obs, caps)
    assert not r["ok"] and "删除全部" in r["error"] and not did      # changed after that: refused
    assert d.act(dataclasses.replace(at, cleared=("要点「Safari」里的“删除全部”",)), obs, caps)["ok"] and did == ["click"]
    d.eyes.now = ("AXLink", "下一步")
    assert d.act(at, obs, caps)["ok"]


def test_return_and_space_press_the_button_with_the_focus(monkeypatch):
    d, did = _page_desk(monkeypatch, _Page(focus={"role": "AXButton", "name": "删除", "default": "好"}))
    obs, caps = dataclasses.replace(_scene(label="文件"), pid=20), Capabilities()
    space = Action("key", text="space")
    assert not d.act(space, obs, caps)["ok"] and not did
    assert _level(space, obs) == "ok"
    from skydive_lite.guard import judge
    assert judge(space, obs, caps, now=d.under(space, obs, caps)).level == "ask"
    assert d.act(dataclasses.replace(space, cleared=("*",)), obs, caps)["ok"]          # "按空格", said by the user
    d.eyes.focus = {"role": "AXTextField", "name": "搜索", "default": "Don't Save"}
    assert d.act(space, obs, caps)["ok"] and not d.act(Action("key", text="return"), obs, caps)["ok"]
    assert _level(Action("key", text="return"), obs, plan="按回车确认删除") == "ask"
    assert _level(Action("key", text="return"), obs, plan="按回车提交搜索") == "ok"


def test_a_password_cannot_be_typed_letter_by_letter(monkeypatch):
    d, did = _page_desk(monkeypatch, _Page(focus={"secure": True}))
    obs, caps = dataclasses.replace(_scene("AXSecureTextField", "密码"), pid=20), Capabilities()
    for k in ("a", "shift+a", "7", "cmd+v"):
        assert "密码" in d.act(Action("key", text=k), obs, caps)["error"]
    assert not did and d.act(Action("key", text="escape"), obs, caps)["ok"]


def test_a_label_inside_a_risky_button_is_that_button():
    o = _scene(label="发送")
    o.elements.append(Element(2, "AXStaticText", "纸飞机", None, (110, 105, 20, 20)))
    assert _level(Action("click", target=Target(element=2)), o) == "ask"
    assert _level(Action("type", target=Target(element=2), text="x"), o) == "ask"
    # the user's yes does not make the program type keys
    assert _level(Action("type", text="sk-" + "a1B2" * 8), _scene(app="Script Editor")) == "deny"


def test_a_closer_look_after_the_yes_cannot_swap_the_target(tmp_path, monkeypatch):
    from skydive_lite.agent import Trace
    env, asked = FakeEnv(), []
    agent = Agent(None, env, Capabilities(), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    agent.ask = lambda q: asked.append(q) or "确定"
    o = _scene(label="删除")
    o.elements.append(Element(2, "AXButton", "清空回收站", None, (500, 500, 60, 30)))
    monkeypatch.setattr(agent, "_maybe_refine", lambda a, obs, *r: (Action("click", target=Target(element=2)), obs, "moved"))
    agent._execute(CLICK1, o, "", Trace(agent.cfg), 1)
    assert "清空回收站" in asked[0]                                   # the question names what will really be pressed


def test_the_model_cannot_ask_for_a_password(tmp_path):
    from skydive_lite.agent import Trace
    agent = Agent(None, FakeEnv(), Capabilities(), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    agent.ask = lambda q: pytest.fail("asked")
    ok, line = agent._execute(Action("ask_user", text="请告诉我你的登录密码"), _scene(), "", Trace(agent.cfg), 1)
    assert not ok and "密码" in line


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
def test_a_stop_ends_long_typing(monkeypatch):
    from skydive_lite import native
    posted = []
    monkeypatch.setattr(native, "_post", posted.append)
    monkeypatch.setattr(native, "_cg", type("CG", (), {"__getattr__": lambda s, n: lambda *a: 1})())
    assert native.type_text("一二三四五六七八九十" * 20, lambda: len(posted) >= 4) is False and len(posted) == 4
    assert native.type_text("好") is True


def test_mcp_stop_between_taking_and_starting_a_call(tmp_path, monkeypatch):
    s, call = _mcp(tmp_path, monkeypatch)
    get = s.jobs.get

    def slow():
        m = get()
        if m is not None:
            s.stop()                    # Esc Esc exactly when the call is neither waiting nor running
        return m
    s.jobs.get = slow
    r, = call(_use(1, "act", commands="click #1"))
    assert r["result"]["isError"] and s.desk.acted == []


def test_the_local_model_does_not_do_what_needs_a_question(tmp_path):
    from skydive_lite.live import Inbox, LiveSession, Speaker
    from skydive_lite.local import Decision
    from skydive_lite.names import Names
    o = _scene("AXCheckBox", "FileVault", app="System Settings", title="Privacy & Security")

    class Local:
        names = Names(cache_dir="/nonexistent", sources=())

        def decide(self, text, obs):
            return Decision(obs.elements[0], how="look")
    sess = LiveSession(None, FakeEnv(), None, lambda t: None, Inbox(), Speaker(enabled=False), log=lambda s: None, watch=False, local=Local())
    assert sess._ask_local("把那个关掉", o) is None
    assert sess._ask_local("点那个", _scene(label="下一页")) is not None


def test_an_app_is_opened_by_name_only(monkeypatch):
    from skydive_lite import desktop as dk
    monkeypatch.setattr(dk.subprocess, "run", lambda *a, **k: pytest.fail("opened"))
    d = dk.Desktop.__new__(dk.Desktop)
    assert not d.open_app("/tmp/evil.app")["ok"] and not d.open_app("--args")["ok"]


def test_screenshots_and_keys_are_not_sent_in_the_clear():
    from skydive_lite.providers import OpenAICompat, ProviderError, nearby
    assert all(map(nearby, ("localhost", "127.0.0.1", "192.168.1.5", "mac.local", "gpu"))) and not nearby("api.example.com")
    with pytest.raises(ProviderError, match="https"):
        OpenAICompat(base_url="http://api.example.com/v1", model="m", api_key="k")._new_conn()


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
def test_no_modifier_stays_held_after_a_shortcut(monkeypatch):
    """Seen for real: after ⌃⇧Space the next click came out as ⌃click, a context menu."""
    from skydive_lite import native

    class CG:
        def __init__(self):
            self.flags, self.sent = {}, []

        def __getattr__(self, name):
            def create(*a):
                self.flags[len(self.flags) + 1] = None                 # None: takes over whatever is held
                return len(self.flags)
            return create if "Create" in name else lambda *a: None

        def CGEventSetFlags(self, ev, flags):
            self.flags[ev] = flags
    cg = CG()
    monkeypatch.setattr(native, "_cg", cg)
    monkeypatch.setattr(native, "_post", lambda ev: cg.sent.append(cg.flags[ev]))
    native.key("ctrl+shift+space")
    assert cg.sent[0] == cg.sent[1] == native.FLAGS["ctrl"] | native.FLAGS["shift"] and cg.sent[-1] == 0
    cg.sent.clear()
    native.click(5, 5)
    native.scroll(5, 5, "down", 1)
    native.type_text("a")
    assert set(cg.sent) == {0}
    native.click(5, 5, mods=["cmd"])
    assert cg.sent[-1] == native.FLAGS["cmd"]


def test_streams_are_started_one_at_a_time(tmp_path, monkeypatch):
    from skydive_lite import helper
    monkeypatch.setattr(helper, "BIN_DIR", str(tmp_path))
    order = []

    def other():
        with helper.my_turn():
            order.append("other")
    with helper.my_turn():
        t = threading.Thread(target=other)
        t.start()
        time.sleep(0.06)
        order.append("first")
    t.join(2)
    assert order == ["first", "other"]
    with helper.my_turn():
        t0 = time.monotonic()
        with helper.my_turn(patience=0.05):         # somebody hangs: go on after a while
            assert time.monotonic() - t0 < 1


def test_a_control_can_be_called_by_the_beginning_of_its_text():
    from skydive_lite.intent import quick_action
    def obs(*labels):
        return Observation(step=0, frame=None, elements=[Element(i, "AXButton", x, None, (0, 0, 9, 9)) for i, x in enumerate(labels, 1)])
    mails = obs("账单提醒：12 月宽带账单", "李娜：周五聚餐你来吗？", "王老师：第三次实验报告")
    assert quick_action("点李娜", mails)[0].target.element == 2 and quick_action("点一下王老师那封", mails)[0].target.element == 3
    assert quick_action("点李娜", obs("李娜：周五", "李娜：周六")) is None              # two of them
    assert quick_action("点李娜", obs("李娜娜的相册")) is None                          # another word
    assert quick_action("点删除", obs("删除 全部邮件")) is None                         # more than was said
    assert quick_action("点Alice", obs("Alice", "Alice", "Alice: Details")) is None     # which one? not a third


# ------------------------------------------------------------------ found by the second acceptance run (2026-12-23)

def test_a_window_nobody_mentioned_does_not_leave_the_computer(tmp_path, monkeypatch):
    """The user talks to us from their chat or terminal; behind it is some private page."""
    from skydive_lite import desktop as dk
    wins = [{"window_id": 1, "pid": 10, "app_name": "Claude", "layer": 0, "bounds": _b(0, 0, 800, 600)},
            {"window_id": 2, "pid": 20, "app_name": "Chrome", "layer": 0, "title": "我的账户", "bounds": _b(0, 0, 800, 600)},
            {"window_id": 3, "pid": 30, "app_name": "Notes", "layer": 0, "bounds": _b(0, 0, 800, 600)}]
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: wins)
    monkeypatch.setattr(dk, "front_app", lambda: (10, "Claude"))
    d = dk.Desktop(dk.CuaDriver(), with_elements=False)
    monkeypatch.setattr(d, "_behind_frame", lambda w: frame())
    monkeypatch.setattr(d, "screenshot", lambda region=None, wins=None: frame())
    obs = d.observe(0)
    assert obs.uninvited and obs.frame is not None and obs.others == ["Chrome", "Notes"]      # fine for on-device use
    brain = ScriptBrain([ChatResult("", [_tc("fail", {"reason": "x"}, 1)], Usage(), 0, raw_message={})])
    Agent(brain, d, Capabilities(tools=True, vision=True), RunConfig(task="点下一步", trace_dir=str(tmp_path)), log=lambda s: None).run()
    sent = json.dumps(brain.requests, ensure_ascii=False)
    assert "image_url" not in sent and "我的账户" not in sent and "Chrome、Notes" in sent and "open_app" in sent
    d._worked[20] = dk.time.monotonic()
    assert not d.observe(1).uninvited                                    # we have been working in it just now
    d._worked[20] -= 301
    assert d.observe(2).uninvited                                        # another request, much later
    monkeypatch.setattr(dk, "front_app", lambda: (20, "Chrome"))
    assert not d.observe(3).uninvited


def test_the_model_may_not_open_a_private_window_on_a_guess(tmp_path):
    from skydive_lite.agent import Trace, discreet
    env, asked = FakeEnv(), []
    o = discreet(dataclasses.replace(_scene(), uninvited=True, others=["Google Chrome", "Notes"]))
    assert o.blind and o.frame is None and o.elements == []

    def tries(task, app, **cfg):
        ag = Agent(None, env, Capabilities(), RunConfig(task=task, trace_dir=str(tmp_path), **cfg), log=lambda s: None)
        ag.ask = lambda q: asked.append(q) or "不要"
        asked.clear()
        ag._execute(Action("open_app", text=app), o, "", Trace(ag.cfg), 1)
        return len(asked)
    assert tries("奶茶那张券能用吗", "Google Chrome") == 1 and "Google Chrome" in asked[0]
    assert tries("在 Chrome 里搜一下", "Google Chrome") == 0 and tries("打开浏览器查天气", "Google Chrome") == 0
    assert tries("看看备忘录里写了什么", "Notes") == 0
    assert tries("算一下 3 加 4", "Calculator") == 0                    # not open yet: nothing of the user's to see
    assert tries("用 Notes 记一下", "Notes", own_words=False) == 1       # said by another program, not by the user


def test_a_task_does_not_follow_the_user_into_other_apps(monkeypatch):
    from skydive_lite import desktop as dk
    front = [(20, "Safari")]
    wins = [{"window_id": 1, "pid": 30, "app_name": "WeChat", "layer": 0, "bounds": _b(0, 0, 800, 600)},
            {"window_id": 2, "pid": 20, "app_name": "Safari", "layer": 0, "bounds": _b(0, 0, 800, 600)}]
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: wins)
    monkeypatch.setattr(dk, "front_app", lambda: front[0])
    d = dk.Desktop(dk.CuaDriver(), with_elements=False)
    monkeypatch.setattr(d, "_behind_frame", lambda w: frame())
    monkeypatch.setattr(d, "screenshot", lambda region=None, w=None: frame())
    d.user_idle = lambda: 0.5
    d.begin()
    d._acted_at = dk.time.monotonic() - 2
    front[0] = (30, "WeChat")                                            # the user reads a message meanwhile
    o = d.observe(1)
    assert o.shown_app == "Safari" and not o.in_front and not o.uninvited and "WeChat" in o.note
    assert "WeChat" in d._blocked(Action("type", text="x"), o, Capabilities())["error"]
    d.user_idle = lambda: 60.0                                           # nobody was there: our click has opened it
    assert d.observe(2).shown_app == "WeChat"
    d._worked.pop(30)
    wins.pop()                                                           # our window is gone, theirs comes to the front
    o = d.observe(3)
    assert o.uninvited and o.shown_app == "WeChat"
    d.finish()
    assert not d.observe(4).uninvited                                    # a new request in that app


def test_money_is_only_spent_by_the_user():
    def page(button, text):
        o = _scene(label=button)
        o.elements.append(Element(2, "AXStaticText", text, None, (80, 60, 300, 20)))
        return o
    price = "连续包月 25 元/月，从默认账户自动扣款"
    assert _level(CLICK1, page("立即开通", price)) == "deny" and _level(CLICK1, page("Upgrade", "$20 per month")) == "deny"
    assert _level(CLICK1, page("立即开通", "蓝牙")) == "ask"
    assert _level(CLICK1, page("购买", "¥ 36")) == "ask" and _level(CLICK1, page("确定", "将支付 25 元")) == "ask"
    assert _level(CLICK1, page("加入购物车", "¥ 36"), plan="把芒果加入购物车，之后再购买") == "ok"
    assert _level(CLICK1, page("了解权益", price)) == "ok"


@pytest.mark.parametrize("button,text,level", [
    ("OK", "Converting will replace the saved file, and you will lose all text styles.", "ask"),
    ("Replace", "“notes.txt” already exists. Do you want to replace it?", "ask"),
    ("替换", "“发票.pdf”已存在，替换会覆盖原来的文件", "ask"), ("确定", "未保存的内容会丢失", "ask"),
    ("OK", "The file was saved.", "ok"), ("替换", "查找 苹果 替换为 梨", "ok"), ("Replace", "Find and replace in this document", "ok"),
])
def test_overwriting_is_asked_about(button, text, level):
    o = _scene(label=button)
    o.elements.append(Element(2, "AXStaticText", text, None, (60, 40, 300, 20)))
    assert _level(CLICK1, o) == level


def test_a_crowd_of_little_things_gets_a_closer_look():
    from skydive_lite.coords import crowded
    # left half: boxes of 4 grey pixels with gaps of 3 (a seating plan); right half: one large button on white
    seats = bytes(200 if i < 80 and i % 7 < 4 and j % 7 < 4 else 90 if 100 < i < 150 and 30 < j < 60 else 255
                  for j in range(100) for i in range(160))
    f = dataclasses.replace(frame(), thumb=seats)
    assert crowded(f, 400, 500) and not crowded(f, 1500, 500) and not crowded(frame(), 400, 500)
    o, caps = Observation(step=0, frame=f), Capabilities(vision=True)
    assert Agent._crowded(Target(x=260, y=330), o, caps) and not Agent._crowded(Target(x=1000, y=330), o, caps)
    from skydive_lite.desktop import add_picture_text
    lines = [{"text": "LL", "box": [390, 490, 16, 12]}, {"text": "LL", "box": [1490, 490, 16, 12]}, {"text": "Row 12", "box": [390, 590, 60, 12]}]
    assert [e.center[0] > 1000 or e.label for e in add_picture_text([], lines, f, 1)] == [True, "Row 12"]      # "47" read as "LL"


@pytest.mark.parametrize("texts,stops", [
    ([("AXStaticText", "有效期至 2026-12-31"), ("AXButton", "领取")], False),                       # a coupon
    ([("AXStaticText", "【某某】您的验证码是 384756，5 分钟内有效")], False),                        # a message
    ([("AXLink", "人机验证是怎么工作的：从 captcha 的历史讲起，到为什么今天越来越多的网站开始放弃它，一篇文章全部讲清楚，附图三十张")], False),
    ([("AXStaticText", "支持信用卡卡号支付")], False),
    ([("AXTextField", "银行卡号")], True), ([("AXTextField", "CVV")], True),
    ([("AXPictureText", "Card number"), ("AXPictureText", "Expiry date")], True),                # a form without controls
    ([("AXStaticText", "请拖动滑块完成拼图")], True), ([("AXCheckBox", "I'm not a robot")], True),
])
def test_only_real_payment_forms_and_captchas_stop_the_work(texts, stops):
    from skydive_lite.guard import detect_blocker
    o = Observation(step=0, frame=frame(), elements=[Element(i, r, t, None, (0, 30 * i, 90, 20)) for i, (r, t) in enumerate(texts, 1)])
    assert bool(detect_blocker(o)) is stops


def test_buttons_that_only_say_yes_are_judged_by_what_they_do():
    ask = _scene(label="确定")
    ask.elements.append(Element(2, "AXStaticText", "清除后聊天记录将永久消失", None, (60, 40, 200, 20)))
    assert _level(CLICK1, ask) == "ask"
    o = _scene(label="确定")
    o.elements.append(Element(2, "AXStaticText", "预订 5 楼会议室", None, (60, 40, 200, 20)))
    assert _level(CLICK1, o) == "ok" and _level(CLICK1, o, plan="点确定，永久删除这段聊天") == "ask"
    assert _level(CLICK1, _scene(label="➤"), plan="点击发送按钮，把消息发给赵敏") == "ask"
    assert _level(CLICK1, _scene(label="➤"), plan="点箭头看下一张") == "ok"
    assert _level(CLICK1, _scene(label="搜索"), plan="点搜索，提交关键词") == "ok"
    assert _level(Action("key", text="return"), _scene(), plan="按回车发送消息") == "ask"


class _Talk:
    """A live session on a fixed screen."""

    def __init__(self, tmp_path, obs, said, brain=None, **cfg):
        from skydive_lite.live import Inbox, LiveSession, Speaker, Utterance
        self.env = FakeEnv()
        self.env.observe = lambda step: dataclasses.replace(obs, step=step)
        self.box = Inbox()
        self.asked = []
        said, get = [Utterance(t, "text") for t in said], self.box.get

        def one_by_one(timeout=None):                   # nobody says the next thing before the answer to the last one
            if not self.box.pending() and said:
                self.box.put(said.pop(0))
            return get(timeout=timeout)
        self.box.get = one_by_one
        self.sess = LiveSession(brain, self.env, Capabilities(tools=True),
                                lambda t: RunConfig(task=t, trace_dir=str(tmp_path), **cfg), self.box, Speaker(enabled=False),
                                log=lambda s: None, watch=False)
        self.box.on_ask = lambda q: q and self.asked.append(q)
        self.records = self.sess.run()


def test_a_button_named_by_the_user_is_asked_about_too(tmp_path):
    o = _scene(label="删除")
    t = _Talk(tmp_path, o, ["点删除", "确定", "退出"])
    assert t.env.acted == ["click #1"] and len(t.asked) == 1 and "删除" in t.asked[0]
    t = _Talk(tmp_path, o, ["点删除", "先别删", "退出"])
    assert t.env.acted == [] and t.records[0].status == "interrupted"
    t = _Talk(tmp_path, _scene(label="下一页"), ["点下一页", "取消", "退出"], confirm_all=True)
    assert t.env.acted == [] and len(t.asked) == 1                       # "--confirm all" means all
    t = _Talk(tmp_path, _scene(label="下一页"), ["点下一页", "退出"])
    assert t.env.acted == ["click #1"] and not t.asked


def test_a_new_wish_instead_of_yes_or_no_is_not_lost(tmp_path):
    o = _scene(label="删除")
    o.elements.append(Element(2, "AXButton", "下一页", None, (300, 300, 60, 30)))
    t = _Talk(tmp_path, o, ["点删除", "点下一页", "退出"])
    assert t.env.acted == ["click #2"]


def test_stop_is_a_button_when_nothing_is_running(tmp_path):
    t = _Talk(tmp_path, _scene(label="Stop", app="Clock"), ["停止", "点Stop", "停止", "退出"])
    assert [r.path for r in t.records] == ["stop", "fast", "fast", "exit"]        # nothing seen yet the first time
    assert _Talk(tmp_path, _scene(label="下一页"), ["点下一页", "停止", "退出"]).records[1].path == "stop"


def test_continue_takes_up_a_task_the_user_was_needed_for(tmp_path):
    o = _scene("AXTextField", "银行卡号")
    end = ChatResult("", [_tc("done", {"summary": "好了"}, 1)], Usage(), 0, raw_message={})
    t = _Talk(tmp_path, o, ["看看有没有优惠", "继续", "退出"], brain=ScriptBrain([end]))
    assert [r.status for r in t.records] == ["needs_user", "done", "exit"]


def test_return_in_a_message_field_sends(monkeypatch):
    o = _scene("AXTextField", "消息")
    assert _level(Action("type", target=Target(element=1), text="明天见", submit=True), o) == "ask"
    assert _level(Action("type", target=Target(element=1), text="明天见"), o) == "ok"
    from skydive_lite.guard import judge
    assert judge(Action("key", text="return"), o, Capabilities(), now=o.elements).level == "ask"
    assert _level(Action("type", target=Target(element=1), text="x", submit=True), _scene("AXTextField", "搜索")) == "ok"


def test_a_page_that_does_not_react_is_given_up(tmp_path):
    class Dead(FakeEnv):
        def observe(self, step):
            o = _scene(label="查看门店")
            o.elements.append(Element(2, "AXButton", "查看影院", None, (300, 300, 60, 30)))
            return dataclasses.replace(o, step=step)
    ways = [("click", {"element": 1}), ("click", {"element": 2}), ("key", {"combo": "tab"}), ("key", {"combo": "space"}),
            ("fail", {"reason": "没有反应"})]
    brain = ScriptBrain([ChatResult("", [_tc(n, a, i)], Usage(), 0, raw_message={}) for i, (n, a) in enumerate(ways)])
    ag = Agent(brain, Dead(), Capabilities(tools=True), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    assert ag.run().status == "fail"
    said = [json.dumps(m, ensure_ascii=False) for m in brain.requests[-1]]
    assert sum("很可能在这里做不到" in m for m in said) == 1 and "连续 4 轮" in said[-1]


def test_scrolling_needs_no_model():
    from skydive_lite.intent import quick_action
    for said, way, n in (("往下翻", "down", 8), ("向上滚一点", "up", 3), ("再往下翻一页", "down", 8), ("往右滑", "right", 8)):
        a, = quick_action(said, None)
        assert (a.kind, a.direction, a.amount) == ("scroll", way, n)
    assert [a.direction for a in quick_action("翻到最下面", None)] == ["down"] * 4
    assert quick_action("回到顶部", None)[0].direction == "up"
    assert quick_action("按end", None) == [Action("key", text="end")]
    assert quick_action("往下翻，找到望远镜", None) is None and quick_action("翻到第三页", None) is None


def test_menu_items_are_chosen_by_path(monkeypatch):
    a = decode_tool_call("menu", {"path": "Format > Make Plain Text"})
    assert a == decode_line("menu Format > Make Plain Text") == Action("menu", text="Format > Make Plain Text")
    page = _Page()
    d, _ = _page_desk(monkeypatch, page)
    obs, caps = dataclasses.replace(_scene(app="TextEdit"), pid=20), Capabilities()
    asked = []
    page.menu = lambda pid, path: asked.append((pid, path)) or {"result": "done"}
    assert d.act(a, obs, caps)["ok"] and asked == [(20, ["Format", "Make Plain Text"])]
    page.menu = lambda pid, path: {"result": "missing", "at": 1, "items": ["Font", "Text"]}
    assert "Font、Text" in d.act(a, obs, caps)["error"]
    page.menu = lambda pid, path: {"result": "disabled"}
    assert "灰" in d.act(a, obs, caps)["error"]


def test_what_was_typed_is_read_back(monkeypatch):
    from skydive_lite import desktop as dk
    page = _Page(focus={"role": "AXTextField", "value": "8"})
    d, did = _page_desk(monkeypatch, page)
    monkeypatch.setattr(dk.native, "type_text", lambda t, halt=None: True)
    obs, caps = dataclasses.replace(_scene("AXTextField", "搜索"), pid=20), Capabilities()
    r = d.act(Action("type", text="86+58"), obs, caps)
    assert r["ok"] and "8" in r["note"]
    r = d.act(Action("type", text="86+58", submit=True), obs, caps)
    assert not r["ok"] and did == []                                     # Return is not pressed on something else
    page.focus["value"] = ""                                             # the input method takes its time
    late = iter([{"role": "AXTextField", "value": ""}] * 2 + [{"role": "AXTextField", "value": "86+58"}] * 9)
    monkeypatch.setattr(page, "focused", lambda: next(late))
    assert d.act(Action("type", text="86+58", submit=True), obs, caps)["ok"] and did == ["key"]
    monkeypatch.setattr(page, "focused", lambda: page.focus)
    page.focus["value"] = "¥ 86 + 58"
    assert "note" not in d.act(Action("type", text="86+58"), obs, caps)
    page.focus = {"role": "AXButton", "value": "0"}
    assert "note" not in d.act(Action("type", text="86+58"), obs, caps)  # a calculator: no field to compare with


def test_unknown_keys_say_so_and_common_names_work(monkeypatch):
    from skydive_lite import native
    assert native.parse_combo("cmd+shift+slash") == (["cmd", "shift"], "/")
    d, _ = _page_desk(monkeypatch, _Page())
    monkeypatch.setattr(native, "key", lambda c: (_ for _ in ()).throw(ValueError("不支持的按键 'hyper'")))
    assert "不支持" in d.act(Action("key", text="hyper"), dataclasses.replace(_scene(), pid=20), Capabilities())["error"]


def test_a_floating_window_of_somebody_else_is_not_clicked(monkeypatch):
    from skydive_lite import desktop as dk
    d, did = _page_desk(monkeypatch, _Page())
    d._front_pid = 20
    monkeypatch.setattr(dk.native, "display_points", lambda: (1920.0, 1080.0))
    safari = {"window_id": 1, "pid": 20, "app_name": "Safari", "layer": 0, "bounds": _b(0, 0, 1000, 800)}
    quit_ = {"window_id": 2, "pid": 9, "app_name": "loginwindow", "layer": 8, "bounds": _b(0, 0, 400, 400)}
    obs, caps = dataclasses.replace(_scene(label="下一步"), pid=20), Capabilities()
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: [quit_, safari])
    assert "挡住" in d.act(CLICK1, obs, caps)["error"] and not did
    monkeypatch.setattr(dk.native, "windows_front_to_back", lambda: [{**quit_, "bounds": _b(0, 0, 1920, 1080)}, safari])
    assert d.act(CLICK1, obs, caps)["ok"]                                # a transparent layer over everything


def test_small_targets_get_a_closer_look(tmp_path):
    a = decode_line("click @640,300 small")
    assert a.small and decode_tool_call("click", {"x": 640, "y": 300, "small": True}).small
    env = FakeEnv()
    env.zoom = lambda *x: None
    ag = Agent(None, env, Capabilities(vision=True), RunConfig(task="t", trace_dir=str(tmp_path)), log=lambda s: None)
    o = dataclasses.replace(env.observe(0), frame=dataclasses.replace(frame(), region="window"))
    assert ag._refine_wanted(a, o) and not ag._refine_wanted(dataclasses.replace(a, small=False), o)


def test_a_model_server_does_not_outlive_us(tmp_path):
    import subprocess
    import sys

    from skydive_lite import tether
    p = tether.start(["sleep", "60"])
    assert p.poll() is None
    tether.end(p)
    assert p.returncode is not None
    # killed the hard way: the child goes, too
    out = subprocess.run([sys.executable, "-c", ("import os, sys, subprocess, time\nfrom skydive_lite import tether\n"
                          f"p = tether.start(['sh', '-c', 'echo $$ > {tmp_path}/pid; exec sleep 60'])\n"
                          f"while not os.path.exists('{tmp_path}/pid') or not open('{tmp_path}/pid').read(): time.sleep(0.02)\n"
                          "os.kill(os.getpid(), 9)")], env={**os.environ, "PYTHONPATH": "src"})
    assert out.returncode == -9
    pid = int((tmp_path / "pid").read_text())
    for _ in range(100):
        if subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode:
            break
        time.sleep(0.02)
    else:
        pytest.fail("still running")

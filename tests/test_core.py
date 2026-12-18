import dataclasses
import json
import re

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
    assert "支付" in detect_blocker(Observation(**base, elements=[el]))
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

        def zoom(self, obs, target, caps):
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


def test_caps_cache_is_keyed_by_codec():
    from skydive_lite.probe import cache_path
    assert cache_path("u", "m", 1280, 720, "tools") != cache_path("u", "m", 1280, 720, "text")

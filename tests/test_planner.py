"""Plan with the cloud model, act locally: what is carried out, and above all when the list must stop."""
import time

import pytest
from test_core import FakeEnv, ScriptBrain

from skydive_lite.agent import RunConfig
from skydive_lite.live import Inbox, Utterance
from skydive_lite.names import Names
from skydive_lite.planner import Planner, parse
from skydive_lite.providers import ChatResult
from skydive_lite.types import Capabilities, Element, Usage


class Screens(FakeEnv):
    """A tiny app: {screen: {button: next screen}}. A button that leads to its own screen changes nothing."""

    def __init__(self, screens, at):
        super().__init__()
        self.screens, self.at, self.pressed, self.guessed = screens, at, [], []

    def observe(self, step, quiet=None):
        o = super().observe(step)
        o.elements = [Element(i + 1, "AXButton", n, None, (0, 40 * i, 90, 30)) for i, n in enumerate(self.screens[self.at])]
        return o

    def act(self, a, obs, caps):
        super().act(a, obs, caps)
        if a.target is not None:
            n = obs.element(a.target.element).label
            if n not in self.screens[self.at]:
                return {"ok": False, "error": "不在了"}
            self.pressed.append(n)
            self.at = self.screens[self.at][n]
        return {"ok": True}


class Local:
    names = Names(cache_dir="/nonexistent", sources=())

    def __init__(self, **knows):
        self.knows = knows          # what "looking" would answer

    def find(self, name, obs):
        e = next((e for e in obs.elements if e.label == self.knows.get(name)), None)
        return e, "看图" if e else "最像的是别的"


def say(text):
    return ChatResult(text, [], Usage(10, 0, 5), 0.1, raw_message={"content": text})


def plan(tmp_path, monkeypatch, env, *replies, local=None, inbox=None):
    monkeypatch.setattr("skydive_lite.planner.APPEAR_S", 0.05)
    brain = ScriptBrain([say(r) for r in replies])
    cfg = RunConfig(task="做点事", use_tools=False, stream=False, trace_dir=str(tmp_path))
    p = Planner(brain, env, Capabilities(vision=True), cfg, local or Local(), log=lambda s: None)
    p.inbox = inbox
    return p.run(), brain, p


def sent(brain, i):
    return brain.requests[i][1]["content"][0]["text"]


@pytest.mark.parametrize("line,kind,arg", [
    ("点 往返", "click", "往返"), ("1. 点 只看直飞", "click", "只看直飞"), ("- 点击“确定”", "click", "确定"),
    ("点#12", "click", "#12"), ("双击 照片", "double_click", "照片"), ("输入 “引号” 和 空格", "type", "“引号” 和 空格"),
    ("按 cmd+s", "key", "cmd+s"), ("打开 Safari", "open_app", "Safari"), ("完成", "done", ""), ("无法 要登录", "fail", "要登录")])
def test_parse_steps(line, kind, arg):
    s = parse(line)
    assert (s.kind, s.arg) == (kind, arg)


@pytest.mark.parametrize("line", ["", "点", "我先看看当前画面", "点评一下这家店", "完成度已经很高了，继续"])
def test_parse_ignores_everything_else(line):
    assert parse(line) is None


def test_one_reply_carries_out_steps_on_screens_the_model_has_not_seen(tmp_path, monkeypatch):
    env = Screens({"list": {"查看": "item"}, "item": {"更多": "menu", "返回": "list"}, "menu": {"加急": "item"}}, "list")
    r, brain, _ = plan(tmp_path, monkeypatch, env, "点 查看\n点 更多\n点 加急\n点 返回\n完成 好了", "完成 已加急")
    assert env.pressed == ["查看", "更多", "加急", "返回"] and len(brain.requests) == 2
    assert (r.status, r.summary) == ("done", "已加急")            # only believed after a look at the result
    assert "已经做完：点 查看；点 更多；点 加急；点 返回" in sent(brain, 1)


def test_list_stops_when_a_button_is_not_there_and_goes_on_from_that_screen(tmp_path, monkeypatch):
    env = Screens({"a": {"下一步": "b"}, "b": {"靠窗座位": "b", "提示": "b"}}, "a")
    r, brain, _ = plan(tmp_path, monkeypatch, env, "点 下一步\n点 支付方式\n点 提示", "点 靠窗", "完成",
                       local=Local(靠窗="靠窗座位"))
    assert env.pressed == ["下一步", "靠窗座位"] and r.status == "done"
    assert "没有找到「支付方式」" in sent(brain, 1) and "靠窗座位" in sent(brain, 1)


@pytest.mark.parametrize("dialog,step", [
    ({"删除": "x", "取消": "x"}, "删除"),                         # hard to undo, not seen by the model yet
    ({"文件会被删除，不能恢复": "x", "确定": "x"}, "确定")])      # harmless word, but look at what it confirms
def test_risky_buttons_are_shown_to_the_model_first(tmp_path, monkeypatch, dialog, step):
    env = Screens({"start": {"整理": "x"}, "x": dialog}, "start")
    r, brain, _ = plan(tmp_path, monkeypatch, env, f"点 整理\n点 {step}", f"点 {step}", "完成")
    assert "看清楚" in sent(brain, 1)                             # stopped there, with the reason
    assert env.pressed == ["整理", step] and r.status == "done"   # and carried out once it had been seen


def test_second_dialog_with_the_same_button_is_checked_too(tmp_path, monkeypatch):
    env = Screens({"a": {"确定": "b"}, "b": {"文件会被删除": "b", "确定": "a"}}, "a")
    _, brain, _ = plan(tmp_path, monkeypatch, env, "点 确定\n点 确定", "点 确定", "完成")
    assert "文件会被删除" in sent(brain, 1) and env.pressed == ["确定", "确定"]


def test_leaving_a_panel_without_apply_stops_the_list(tmp_path, monkeypatch):
    env = Screens({"main": {"滤镜": "panel", "导出": "main"}, "panel": {"滤镜": "panel", "导出": "main", "应用": "main"}}, "main")
    _, brain, _ = plan(tmp_path, monkeypatch, env, "点 滤镜\n点 导出", "点 应用\n点 导出", "完成")
    assert "没按过的「应用」" in sent(brain, 1) and env.pressed == ["滤镜", "应用", "导出"]


def test_numbers_refer_to_the_picture_the_model_saw(tmp_path, monkeypatch):
    env = Screens({"a": {"甲": "b", "乙": "a"}, "b": {"丙": "b", "丁": "b"}}, "a")
    _, brain, _ = plan(tmp_path, monkeypatch, env, "点 甲\n点 #2", "点 #2", "完成")
    assert "不在了" in sent(brain, 1) and env.pressed == ["甲", "丁"]        # #2 was 乙, which is gone; never 丁 by accident


def test_same_name_twice_asks_for_a_number(tmp_path, monkeypatch):
    env = Screens({"a": {"删": "a"}}, "a")
    look = env.observe

    def two(step, quiet=None):
        o = look(step)
        o.elements = [Element(1, "AXButton", "编辑", None, (0, 0, 9, 9)), Element(2, "AXButton", "编辑", None, (0, 50, 9, 9))]
        return o
    env.observe, env.screens = two, {"a": {"编辑": "a"}}
    _, brain, _ = plan(tmp_path, monkeypatch, env, "点 编辑", "点 #2", "完成")
    assert "有 2 个叫「编辑」" in sent(brain, 1) and env.acted == ["click #2"]


def test_hands_over_to_the_step_by_step_agent(tmp_path, monkeypatch):
    env = Screens({"a": {"甲": "a", "乙": "a"}}, "a")
    r, brain, _ = plan(tmp_path, monkeypatch, env, "点 甲\n点 没有的", "点 没有的", "我不知道", 'done "收尾"')
    assert (r.status, r.summary) == ("done", "收尾") and r.steps == 4
    assert "已经做完：点 甲" in str(brain.requests[3])             # the agent knows what not to repeat


def test_user_can_stop_and_change_the_task_in_the_middle(tmp_path, monkeypatch):
    env, inbox = Screens({"a": {"甲": "a", "乙": "a", "丙": "a"}}, "a"), Inbox()
    act = env.act

    def act_and_speak(a, obs, caps):
        if not env.pressed:
            inbox.put(Utterance("改成点丙", "script", time.time()))
        elif len(env.pressed) == 1:
            inbox.put(Utterance("停", "script", time.time()))
        return act(a, obs, caps)
    env.act = act_and_speak
    r, brain, _ = plan(tmp_path, monkeypatch, env, "点 甲\n点 乙", "点 丙\n点 乙", inbox=inbox)
    assert env.pressed == ["甲", "丙"] and r.status == "interrupted"
    assert "用户中途补充" in sent(brain, 1) and "改成点丙" in sent(brain, 1)


def test_system_prompt_window_is_left_to_the_user(tmp_path, monkeypatch):
    env = Screens({"a": {"允许": "a"}}, "a")
    look = env.observe

    def with_prompt(step, quiet=None):
        o = look(step)
        o.system_prompt = "UserNotificationCenter"
        return o
    env.observe = with_prompt
    r, brain, _ = plan(tmp_path, monkeypatch, env)
    assert r.status == "needs_user" and env.pressed == [] and brain.requests == []


def test_locked_screen_ends_the_task_instead_of_wasting_requests(tmp_path, monkeypatch):
    env = Screens({"a": {"甲": "a"}}, "a")
    look, act = env.observe, env.act

    def maybe_locked(step, quiet=None):
        o = look(step)
        if env.pressed:
            o.app, o.elements = "loginwindow", []
        return o
    env.observe, env.act = maybe_locked, act
    r, brain, _ = plan(tmp_path, monkeypatch, env, "点 甲\n点 甲\n点 甲")
    assert r.status == "needs_user" and "锁定" in r.summary and len(brain.requests) == 1 and env.pressed == ["甲"]


# ------------------------------------------------------------------ looking at the right moment (desktop.py)
@pytest.fixture
def desk(monkeypatch):
    """A desktop whose only window is streamed by the fake helper; `reads` are the times the controls were read."""
    import sys

    from test_core import FAKE_HELPER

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
    from skydive_lite.types import Action
    t, done = _page_change(desk, 0.18)
    desk.settle(Action("click"))
    desk.observe(1)
    t.join()
    assert len(desk.reads) == 1 and desk.reads[0] >= done[0]      # picture and control list show the same page


def test_a_hasty_look_does_not_call_a_slow_button_dead(desk):
    from skydive_lite.types import Action
    desk._acted_at, desk._pressed = time.monotonic(), ("key",)
    desk.settle(Action("click"))
    desk.observe(1, quiet=0.05)
    assert desk._pressed is not None and not desk._deaf
    desk.observe(1)                                               # a proper look, still no reaction: use the mouse next time
    assert desk._deaf == {("key",)}

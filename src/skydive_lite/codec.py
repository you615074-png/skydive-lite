"""Action encodings: native tool calling (OpenAI function format) and a one-command-per-line text protocol.

Both decode into the same `Action` objects. Pure functions, no I/O.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .types import Action, Target


# The exact same wording is used by the capability probe and by every observation, so the coordinate habit the
# probe measures is the one the model shows during a run. Never tell the model which convention to use: some
# models switch conventions when told, which silently breaks the calibration.
def coord_sentence(w: int, h: int) -> str:
    return f"截图宽 {w}、高 {h}。坐标指目标在这张截图上的位置。"


# ----------------------------------------------------------------- tool calling

_TARGET_PROPS = {
    "element": {"type": "integer", "description": "元素编号（观察里的 #N）。优先使用。"},
    "x": {"type": "number", "description": "目标在截图上的 x 坐标（没有合适编号时才用）"},
    "y": {"type": "number", "description": "目标在截图上的 y 坐标"},
}


def _fn(name: str, desc: str, props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required or []}}}


TOOL_SPECS: list[dict[str, Any]] = [
    _fn("click", "单击一个元素或坐标。", {**_TARGET_PROPS,
        "button": {"type": "string", "enum": ["left", "right"]},
        "count": {"type": "integer", "description": "1=单击，2=双击"},
        "small": {"type": "boolean", "description": "用坐标点很小的目标（不到约 30 像素），或同类目标挤在一起时填 true，程序会放大后再点准"}}),
    _fn("type", "输入文字。给了目标就先点击它再输入。", {**_TARGET_PROPS,
        "text": {"type": "string"},
        "submit": {"type": "boolean", "description": "输入后是否按回车"}}, ["text"]),
    _fn("key", "按键或快捷键，如 return、escape、tab、cmd+a、cmd+shift+t。", {
        "combo": {"type": "string"}}, ["combo"]),
    _fn("scroll", "滚动。", {**_TARGET_PROPS,
        "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
        "amount": {"type": "integer", "description": "滚动格数，默认 3"}}, ["direction"]),
    _fn("drag", "从一个位置拖到另一个位置。", {
        "from_element": {"type": "integer"}, "from_x": {"type": "number"}, "from_y": {"type": "number"},
        "to_element": {"type": "integer"}, "to_x": {"type": "number"}, "to_y": {"type": "number"}}),
    _fn("menu", "选屏幕顶部菜单栏里的一项（截图里看不到菜单栏）。写完整路径；子菜单继续用 > 往下写。", {
        "path": {"type": "string", "description": "如 Format > Make Plain Text"}}, ["path"]),
    _fn("open_app", "打开或切换到一个应用（应用名或 bundle id）。", {"name": {"type": "string"}}, ["name"]),
    _fn("wait", "等待界面加载。", {"ms": {"type": "integer"}}, ["ms"]),
    _fn("point", "只在屏幕上指出一个位置给用户看，不点击。用户问“在哪里”“怎么弄”时用。", {**_TARGET_PROPS,
        "text": {"type": "string", "description": "显示在旁边的一句说明"}}),
    _fn("ask_user", "任务里缺了只有用户知道的信息（发给谁、选哪一个）时，问用户一个问题并等待回答。能自己从屏幕上找到的不要问。",
        {"question": {"type": "string"}}, ["question"]),
    _fn("done", "任务完成，给出结果摘要。", {"summary": {"type": "string"}}, ["summary"]),
    _fn("fail", "任务无法完成，说明原因。", {"reason": {"type": "string"}}, ["reason"]),
]


class DecodeError(ValueError):
    pass


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _target(args: dict[str, Any], prefix: str = "") -> Target | None:
    el = args.get(prefix + "element")
    if el not in (None, ""):
        try:
            return Target(element=int(str(el).lstrip("#")))
        except ValueError:
            pass
    x, y = _num(args.get(prefix + "x")), _num(args.get(prefix + "y"))
    if x is not None and y is not None:
        return Target(x=x, y=y)
    # some models send "coordinate": [x, y] or "point": "x,y"
    for k in (prefix + "coordinate", prefix + "point", prefix + "position"):
        c = args.get(k)
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            return Target(x=float(c[0]), y=float(c[1]))
        if isinstance(c, str):
            m = re.findall(r"-?\d+(?:\.\d+)?", c)
            if len(m) >= 2:
                return Target(x=float(m[0]), y=float(m[1]))
    return None


def decode_tool_call(name: str, args: dict[str, Any] | str, call_id: str | None = None) -> Action:
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError as e:
            raise DecodeError(f"{name}: arguments are not valid JSON: {e}") from e
    if not isinstance(args, dict):
        raise DecodeError(f"{name}: arguments must be an object")
    n = name.strip().lower()
    if n == "click":
        t = _target(args)
        if t is None:
            raise DecodeError("click needs element or x,y")
        count = int(args.get("count") or 1)
        kind = "right_click" if args.get("button") == "right" else ("double_click" if count >= 2 else "click")
        return Action(kind, target=t, small=bool(args.get("small")), call_id=call_id)
    if n == "menu":
        path = args.get("path") or args.get("text")
        if isinstance(path, list):
            path = " > ".join(map(str, path))
        if not path:
            raise DecodeError("menu needs path")
        return Action("menu", text=str(path), call_id=call_id)
    if n in ("double_click", "right_click"):
        t = _target(args)
        if t is None:
            raise DecodeError(f"{n} needs element or x,y")
        return Action(n, target=t, call_id=call_id)
    if n in ("type", "type_text"):
        text = args.get("text")
        if not isinstance(text, str):
            raise DecodeError("type needs text")
        return Action("type", target=_target(args), text=text, submit=bool(args.get("submit")), call_id=call_id)
    if n in ("key", "press_key", "hotkey"):
        combo = args.get("combo") or args.get("key") or args.get("keys")
        if isinstance(combo, list):
            combo = "+".join(combo)
        mods = args.get("modifiers")
        if isinstance(combo, str) and isinstance(mods, list) and mods:
            combo = "+".join([*mods, combo])
        if not combo:
            raise DecodeError("key needs combo")
        return Action("key", text=str(combo), call_id=call_id)
    if n == "scroll":
        d = str(args.get("direction") or "down").lower()
        if d not in ("up", "down", "left", "right"):
            raise DecodeError(f"bad scroll direction {d!r}")
        return Action("scroll", target=_target(args), direction=d, amount=int(args.get("amount") or 3), call_id=call_id)
    if n == "drag":
        a, b = _target(args, "from_"), _target(args, "to_")
        if a is None or b is None:
            raise DecodeError("drag needs from_* and to_*")
        return Action("drag", target=a, target2=b, call_id=call_id)
    if n in ("open_app", "launch_app", "open"):
        name_ = args.get("name") or args.get("app") or args.get("bundle_id")
        if not name_:
            raise DecodeError("open_app needs name")
        return Action("open_app", text=str(name_), call_id=call_id)
    if n == "point":
        t = _target(args)
        if t is None:
            raise DecodeError("point needs element or x,y")
        return Action("point", target=t, text=str(args.get("text") or ""), call_id=call_id)
    if n in ("ask_user", "ask"):
        q = args.get("question") or args.get("text")
        if not q:
            raise DecodeError("ask_user needs question")
        return Action("ask_user", text=str(q), call_id=call_id)
    if n == "wait":
        return Action("wait", amount=int(args.get("ms") or 1000), call_id=call_id)
    if n == "done":
        return Action("done", text=str(args.get("summary") or args.get("text") or ""), call_id=call_id)
    if n == "fail":
        return Action("fail", text=str(args.get("reason") or args.get("text") or ""), call_id=call_id)
    raise DecodeError(f"unknown tool {name!r}")


# ----------------------------------------------------------------- line protocol

LINE_PROTOCOL_HELP = """每行一条命令，只写命令本身：
  click #12            单击编号 12 的元素（优先用编号）
  click @640,300       单击截图坐标 (640,300)
  click #12 x2         双击；click #12 right 右键
  click @640,300 small 目标很小或挤在一起时加 small，程序会放大后再点准
  type #3 "北京天气" enter   点击 #3 后输入文字并回车（#3 和 enter 都可省略）
  key cmd+s            按键/快捷键（return, escape, tab, space, up, down, cmd+a, =, + ...）
  scroll #5 down 3     在 #5 处向下滚 3 格（目标可省略）
  drag #4 -> @800,200  拖拽
  menu Format > Make Plain Text   选屏幕顶部菜单栏里的一项（截图里看不到菜单栏）
  open "Safari"        打开/切换应用
  wait 1000            等待毫秒
  point #12 "点这里"    只指给用户看，不点击
  ask "发给哪个张伟？"   缺少只有用户知道的信息时提问
  done "结果摘要"       任务完成
  fail "原因"           无法完成"""

_TGT = r"(?:#\s*(?P<{n}e>\d+)|@\s*\(?\s*(?P<{n}x>-?\d+(?:\.\d+)?)\s*,\s*(?P<{n}y>-?\d+(?:\.\d+)?)\s*\)?)"


def _tgt_re(n: str) -> str:
    return _TGT.format(n=n)


def _mk_target(m: re.Match[str], n: str) -> Target | None:
    if m.group(n + "e") is not None:
        return Target(element=int(m.group(n + "e")))
    if m.group(n + "x") is not None:
        return Target(x=float(m.group(n + "x")), y=float(m.group(n + "y")))
    return None


def _string_arg(rest: str) -> tuple[str, str]:
    """Parse a leading JSON/quoted string; fall back to the whole remainder. Returns (value, remainder)."""
    rest = rest.strip()
    if rest[:1] in ('"', "“", "'", "「"):
        close = {'"': '"', "“": "”", "'": "'", "「": "」"}[rest[0]]
        if rest[0] == '"':
            try:
                val, end = json.JSONDecoder().raw_decode(rest)
                return str(val), rest[end:]
            except json.JSONDecodeError:
                pass
        j = rest.find(close, 1)
        if j > 0:
            return rest[1:j], rest[j + 1:]
    return rest, ""


_CLICK = re.compile(r"^(click|double_click|right_click|tap)\s+" + _tgt_re("a") + r"(?:\s+(?P<mod>x2|right|double))?(?P<small>\s+small)?\s*$", re.IGNORECASE)
_MENU = re.compile(r"^menu\s+(?P<rest>.+)$", re.IGNORECASE)
_TYPE = re.compile(r"^type(?:\s+" + _tgt_re("a") + r")?\s+(?P<rest>.+)$", re.IGNORECASE)
_KEY = re.compile(r"^(?:key|press|hotkey)\s+(?P<combo>\S+)\s*$", re.IGNORECASE)
_SCROLL = re.compile(r"^scroll(?:\s+" + _tgt_re("a") + r")?\s+(?P<dir>up|down|left|right)(?:\s+(?P<n>\d+))?\s*$", re.IGNORECASE)
_DRAG = re.compile(r"^drag\s+" + _tgt_re("a") + r"\s*(?:->|→|to)\s*" + _tgt_re("b") + r"\s*$", re.IGNORECASE)
_OPEN = re.compile(r"^(?:open|open_app|launch)\s+(?P<rest>.+)$", re.IGNORECASE)
_POINT = re.compile(r"^point\s+" + _tgt_re("a") + r"(?:\s+(?P<rest>.+))?$", re.IGNORECASE)
_ASK = re.compile(r"^(?:ask|ask_user)\s+(?P<rest>.+)$", re.IGNORECASE)
_WAIT = re.compile(r"^wait\s+(?P<n>\d+)\s*(?:ms)?\s*$", re.IGNORECASE)
_END = re.compile(r"^(?P<k>done|fail)(?:\s+(?P<rest>.*))?$", re.IGNORECASE)
# function-call style some VLMs emit: click(640, 300) / click(#12) / click(start_box='(640,300)')
_FUNC = re.compile(r"^(?P<k>click|double_click|right_click|left_double|right_single)\s*\((?P<args>.*)\)\s*$", re.IGNORECASE)

_THINK = re.compile(r"<think>.*?</think>|<thinking>.*?</thinking>", re.DOTALL | re.IGNORECASE)


def _clean(line: str) -> str:
    line = line.strip()
    line = re.sub(r"^(?:[-*•>]|\d+[.)、])\s+", "", line)   # list bullets
    line = line.strip("`").strip()
    line = re.sub(r"^(?:action|命令|动作)\s*[:：]\s*", "", line, flags=re.IGNORECASE)
    return line


def decode_line(line: str) -> Action | None:
    """Return an Action, or None if the line is not a command (prose, blank)."""
    s = _clean(line)
    if not s:
        return None
    if m := _CLICK.match(s):
        k = m.group(1).lower()
        mod = (m.group("mod") or "").lower()
        kind = {"tap": "click"}.get(k, k)
        if mod in ("x2", "double"):
            kind = "double_click"
        elif mod == "right":
            kind = "right_click"
        return Action(kind, target=_mk_target(m, "a"), small=bool(m.group("small")))
    if m := _MENU.match(s):
        return Action("menu", text=_string_arg(m.group("rest"))[0].strip())
    if m := _FUNC.match(s):
        k = m.group("k").lower()
        kind = {"left_double": "double_click", "right_single": "right_click"}.get(k, k)
        a = m.group("args")
        if e := re.search(r"#\s*(\d+)", a):
            return Action(kind, target=Target(element=int(e.group(1))))
        nums = re.findall(r"-?\d+(?:\.\d+)?", a)
        if len(nums) >= 2:
            return Action(kind, target=Target(x=float(nums[0]), y=float(nums[1])))
        return None
    if m := _DRAG.match(s):
        return Action("drag", target=_mk_target(m, "a"), target2=_mk_target(m, "b"))
    if m := _SCROLL.match(s):
        return Action("scroll", target=_mk_target(m, "a"), direction=m.group("dir").lower(),
                      amount=int(m.group("n") or 3))
    if m := _TYPE.match(s):
        rest = m.group("rest")
        submit = False
        text, tail = _string_arg(rest)
        if tail.strip().lower() in ("enter", "return", "回车"):
            submit = True
        elif not tail and re.search(r"\s+(enter|return)$", text, re.IGNORECASE) and rest[:1] not in '"“\'「':
            text = re.sub(r"\s+(enter|return)$", "", text, flags=re.IGNORECASE)
            submit = True
        return Action("type", target=_mk_target(m, "a"), text=text, submit=submit)
    if m := _KEY.match(s):
        return Action("key", text=m.group("combo").lower())
    if m := _OPEN.match(s):
        name, _ = _string_arg(m.group("rest"))
        return Action("open_app", text=name.strip())
    if m := _POINT.match(s):
        return Action("point", target=_mk_target(m, "a"), text=_string_arg(m.group("rest") or "")[0])
    if m := _ASK.match(s):
        return Action("ask_user", text=_string_arg(m.group("rest"))[0])
    if m := _WAIT.match(s):
        return Action("wait", amount=int(m.group("n")))
    if m := _END.match(s):
        text, _ = _string_arg(m.group("rest") or "")
        return Action(m.group("k").lower(), text=text)
    return None


def decode_text(text: str) -> tuple[list[Action], list[str]]:
    """Decode every command line in a model reply. Returns (actions, lines that looked like commands but failed)."""
    text = _THINK.sub("", text or "")
    # If the model wrapped commands in a code block, prefer the last block.
    blocks = re.findall(r"```(?:\w+)?\n(.*?)```", text, re.DOTALL)
    body = blocks[-1] if blocks else text
    actions: list[Action] = []
    bad: list[str] = []
    cmd_word = re.compile(r"^(click|double_click|right_click|tap|type|key|press|hotkey|scroll|drag|menu|open|open_app|"
                          r"launch|wait|point|ask|ask_user|done|fail)\b", re.IGNORECASE)
    for raw in body.splitlines():
        a = decode_line(raw)
        if a is not None:
            actions.append(a)
            if a.kind in ("done", "fail"):
                break
        elif cmd_word.match(_clean(raw)):
            bad.append(raw.strip())
    if not actions and not blocks:
        actions, extra_bad = _decode_embedded_json(text)
        bad.extend(extra_bad)
    return actions, bad


def _decode_embedded_json(text: str) -> tuple[list[Action], list[str]]:
    """Some models print tool calls as JSON text (e.g. <tool_call>{"name":..,"arguments":..}</tool_call>)."""
    actions: list[Action] = []
    bad: list[str] = []
    dec = json.JSONDecoder()
    i = 0
    while (j := text.find("{", i)) != -1:
        try:
            obj, end = dec.raw_decode(text, j)
        except json.JSONDecodeError:
            i = j + 1
            continue
        i = end
        if isinstance(obj, dict) and isinstance(obj.get("name"), str):
            try:
                actions.append(decode_tool_call(obj["name"], obj.get("arguments") or obj.get("parameters") or {}))
            except DecodeError as e:
                bad.append(str(e))
        elif isinstance(obj, dict) and isinstance(obj.get("action"), str):
            try:
                actions.append(decode_tool_call(obj["action"], obj))
            except DecodeError as e:
                bad.append(str(e))
    return actions, bad

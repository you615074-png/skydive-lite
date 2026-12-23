"""Local fast path: simple spoken/typed commands resolved without a model call.

"点 Equals" / "点击保存" / "按回车" / "打开计算器" / "输入 hello" are matched against the current observation's
element list and executed directly (~0.1 s instead of ~2 s). Anything compound or ambiguous returns None and goes
to the model. Deliberately conservative: a wrong fast-path click is worse than a slow correct one.
"""
from __future__ import annotations

import re

from .guard import RISKY
from .types import Action, Observation, Target

APP_NAMES = {
    "计算器": "Calculator", "文本编辑": "TextEdit", "访达": "Finder", "系统设置": "System Settings",
    "设置": "System Settings", "备忘录": "Notes", "日历": "Calendar", "提醒事项": "Reminders", "照片": "Photos",
    "邮件": "Mail", "信息": "Messages", "音乐": "Music", "地图": "Maps", "预览": "Preview", "浏览器": "Safari",
    "safari": "Safari", "时钟": "Clock", "天气": "Weather", "活动监视器": "Activity Monitor",
}
KEY_NAMES = {
    "回车": "return", "确认键": "return", "enter": "return", "return": "return", "退出键": "escape", "esc": "escape",
    "escape": "escape", "空格": "space", "删除": "delete", "退格": "delete", "tab": "tab", "制表": "tab",
    "上": "up", "下": "down", "左": "left", "右": "right", "全选": "cmd+a", "复制": "cmd+c", "粘贴": "cmd+v",
    "翻页键": "pagedown", "end": "end", "home": "home", "pagedown": "pagedown", "pageup": "pageup",
    "撤销": "cmd+z", "保存": "cmd+s", "关闭窗口": "cmd+w", "新建": "cmd+n", "刷新": "cmd+r",
}
# common Chinese names for English UI labels (used only for exact matches)
LABEL_SYNONYMS = {
    "等号": ["equals", "=", "等于"], "等于": ["equals", "="], "加号": ["add", "+", "加"], "加": ["add", "+"],
    "减号": ["subtract", "−", "-", "减"], "减": ["subtract", "−", "-"], "乘号": ["multiply", "×", "乘"],
    "乘": ["multiply", "×"],
    "除号": ["divide", "÷", "除"], "除": ["divide", "÷"], "清除": ["clear", "all clear", "ac", "全部清除"],
    "清空": ["all clear", "clear", "全部清除", "清除"],
    "取消": ["cancel"], "确定": ["ok", "done"], "好": ["ok"], "保存": ["save"], "删除": ["delete"], "关闭": ["close"],
    "打开": ["open"], "下一步": ["next", "continue"], "继续": ["continue"], "返回": ["back"], "搜索": ["search"],
    "新建文稿": ["new document"], "不保存": ["don't save", "delete"], "百分号": ["percent", "%", "百分比"],
    "小数点": ["point", ".", "点"], "停止": ["stop"], "暂停": ["pause"],
}
_WAYS = {"上": "up", "下": "down", "左": "left", "右": "right"}
_SCROLL = re.compile(r"(?:再)?(?:往|向|朝)?(上|下|左|右)(?:面|边)?(?:翻|滚|滑|拉|拖)(?:动)?(?:屏幕|页面)?(一?页|一?屏|一?点|一些|很多|多一点)?")
_TO_END = re.compile(r"(?:一直)?(?:翻|滚|滑|拉|回)(?:动)?(?:到|回)?(?:页面|网页)?(?:的)?(?:最)?(底部?|底下|下面|末尾|顶部?|顶端|上面|开头)")
STOP_WORDS = {"停", "停止", "停下", "别动", "暂停", "stop", "取消任务", "算了", "停停停", "停停", "先停",
              "住手", "别点了", "别弄了", "不要动", "不要点了"}
EXIT_WORDS = {"退出", "结束会话", "再见", "exit", "quit"}

YES_WORDS = {"确定", "确认", "是", "是的", "好", "好的", "可以", "对", "对的", "嗯", "行", "没问题", "同意", "允许", "发", "发送", "点", "删", "删除",
             "继续", "yes", "y", "ok", "okay", "sure"}
NO_WORDS = {"取消", "不", "不要", "不行", "不用", "不可以", "不同意", "别", "否", "不是", "不对", "先别", "先不要", "no", "n", "cancel"}

# Frequent speech-recognition slips on short commands (homophones), fixed before matching.
_VERB_SLIPS = re.compile(r"^(电|店|垫|典|殿|甸|练|恋|顛|颠|滇)(?=\S)")
_WORD_SLIPS = {"程号": "乘号", "成号": "乘号", "城号": "乘号", "惩号": "乘号", "清楚": "清除", "等好": "等号",
               "加好": "加号", "减好": "减号", "除好": "除号", "回扯": "回车", "会车": "回车"}
_CN_DIGITS = {"零": "0", "一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7",
              "八": "8", "九": "9"}

_PUNCT = re.compile(r"[，。！？、,.!?；;：:\s\"“”'‘’「」]+")
_FILLER = re.compile(r"^(请|帮我|麻烦|给我|你)+|(一下|吧|啊|呀|哦)+$")
_COMPOUND = re.compile(r"[，,；;]|然后|再|接着|之后|并且|并")


def normalize(text: str) -> str:
    t = text.strip()
    t = _FILLER.sub("", _PUNCT.sub(" ", t).strip())
    return _FILLER.sub("", t).strip()


def is_stop(text: str) -> bool:
    """Stops the current task. Exit words stop it too (the session then ends)."""
    t = normalize(text).lower()
    return t in STOP_WORDS or t in EXIT_WORDS


def yes_or_no(text: str) -> bool | None:
    """The answer to "may I?". None: neither, the user said something else."""
    t = _PUNCT.sub("", text).lower()
    t = re.sub(r"(吧|啊|呀|哦|了|的话)+$", "", t)
    if t in NO_WORDS or is_stop(t) or re.fullmatch(r"(还是|先)*(别|不要|不用|不)(发|删|点|按|动|做|弄|提交|安装|退出)?(送|除)?了?", t):
        return False
    return True if t in YES_WORDS else None


def names_a_button(text: str, obs: Observation | None) -> bool:
    """"停止" while a stopwatch is running on the screen means its button. (Only asked when no task is running.)"""
    return obs is not None and normalize(text).lower() in STOP_WORDS \
        and find_element(obs, normalize(text), pressable_only=True) is not None


def is_exit(text: str) -> bool:
    return normalize(text).lower() in EXIT_WORDS


def fix_slips(t: str) -> str:
    t = _VERB_SLIPS.sub("点", t)
    for wrong, right in _WORD_SLIPS.items():
        t = t.replace(wrong, right)
    return t


def _candidates(name: str) -> list[str]:
    n = name.lower().strip()
    out = [n]
    if len(n) == 1 and n in _CN_DIGITS:
        out.append(_CN_DIGITS[n])
    out += LABEL_SYNONYMS.get(n, [])
    return out


PRESSABLE = ("AXButton", "AXMenuItem", "AXMenuBarItem", "AXLink", "AXTab", "AXCheckBox", "AXRadioButton",
             "AXPopUpButton")


def find_element(obs: Observation, name: str, pressable_only: bool = False) -> int | None:
    """Unique element whose label/value equals `name` (or a known synonym), case-insensitive."""
    names = set(_candidates(name))
    hits = [e for e in obs.elements
            if (e.label or "").strip().lower() in names or (e.value or "").strip().lower() in names]
    if pressable_only:
        hits = [e for e in hits if e.role in PRESSABLE and (e.label or "").strip().lower() in names]
    elif len(hits) > 1:   # prefer buttons/menu items over static text with the same words
        pressable = [e for e in hits if e.role in PRESSABLE]
        hits = pressable if len(pressable) == 1 else hits
    return hits[0].idx if len(hits) == 1 else None


def _starts_with(obs: Observation, name: str) -> int | None:
    """The one control whose text begins with this name, e.g. "李娜" for the mail "李娜：周五聚餐你来吗？"."""
    want = name.lower().removesuffix("那封").removesuffix("那条").removesuffix("那个").removesuffix("的").strip()
    if len(want) < 2 or any((e.label or "").strip().lower() == want for e in obs.elements):
        return None                         # several are called exactly that: ask, do not take a third one
    hits = [e for e in obs.elements if (e.label or "").lower().startswith(want)
            and re.match(r"\s*[：:，,·|\n\t—–(（]|\s+\S", e.label[len(want):])]
    # "点删除" is not "删除 全部邮件": anything with consequences has to be named in full
    return hits[0].idx if len(hits) == 1 and hits[0].role in PRESSABLE and not RISKY.search(hits[0].label) else None


def quick_action(text: str, obs: Observation | None) -> list[Action] | None:
    """Return actions for a simple, unambiguous command, else None (send it to the model)."""
    raw = text.strip()
    if re.match(r"^(?:请|帮我)?\s*(?:输入|打字|键入)", raw):       # typed text may itself contain commas
        body = _after_verb(raw)
        return [Action("type", text=body)] if body else None
    t = fix_slips(normalize(raw))
    if m := _SCROLL.fullmatch(t):
        n = {"点": 3, "多": 20, "很": 20}.get((m.group(2) or "").lstrip("一")[:1], 8)
        return [Action("scroll", direction=_WAYS[m.group(1)], amount=n)]
    if m := _TO_END.fullmatch(t):
        return [Action("scroll", direction="up" if m.group(1)[0] in "顶上开" else "down", amount=30)] * 4
    if not raw or _COMPOUND.search(raw.strip("，。,. ")):
        return None
    if m := re.fullmatch(r"(?:打开|启动|切换到|切到)\s*(.+)", t):
        name = m.group(1).strip()
        app = APP_NAMES.get(name.lower()) or APP_NAMES.get(name)
        if app:
            return [Action("open_app", text=app)]
        if re.fullmatch(r"[A-Za-z][A-Za-z ]{1,30}", name):
            return [Action("open_app", text=name)]
        return None
    if m := re.fullmatch(r"(?:按|按下|敲)\s*(.+?)(?:键)?", t):
        k = m.group(1).strip().lower()
        if k in KEY_NAMES:
            return [Action("key", text=KEY_NAMES[k])]
        if re.fullmatch(r"(?:(?:cmd|command|shift|option|alt|ctrl|control)\s*\+\s*)+[a-z0-9=+\-]", k):
            return [Action("key", text=k.replace(" ", ""))]
    if obs is None:
        return None
    if len(t) <= 8 and (idx := find_element(obs, t, pressable_only=True)) is not None:
        return [Action("click", target=Target(element=idx))]       # a bare button name: "等号", "Cancel"
    if m := re.fullmatch(r"(双击|右键点?击?|右键|点击|单击|点一下|点|按)\s*(.+)", t):
        verb, name = m.group(1), m.group(2).strip()
        idx = find_element(obs, name)
        if idx is None:
            idx = _starts_with(obs, name)
        if idx is None:
            return None
        kind = "double_click" if verb == "双击" else ("right_click" if verb.startswith("右键") else "click")
        return [Action(kind, target=Target(element=idx))]
    return None


def _after_verb(raw: str) -> str:
    """Text to type, preserving the user's punctuation/case: everything after the verb."""
    m = re.search(r"(?:输入|打字|键入)\s*[:：]?\s*(.+)$", raw.strip())
    s = m.group(1) if m else raw
    return s.strip().strip("“”\"「」")

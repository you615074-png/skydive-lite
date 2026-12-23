"""What the agent may do on its own, what it must ask about, and what it never does.

Rule-based on purpose: testable, no model call, and text on the screen cannot talk it out of a rule.
  * `judge`           grades one action: "ok" | "ask" (hard to undo or affects others) | "deny" (never)
  * `detect_blocker`  situations to hand back to the user: permission prompts, CAPTCHAs, payment pages, locked screen
  * `SENSITIVE_APPS`  apps that are never captured or operated (password managers and the like)
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from . import coords
from .types import Action, Capabilities, Element, Observation, Target

SENSITIVE_APPS = {"1Password", "1Password 7", "Passwords", "密码", "Keychain Access", "钥匙串访问", "Bitwarden", "LastPass",
                  "KeePassXC", "Dashlane", "Enpass", "Strongbox", "Proton Pass", "Authy", "Ledger Live", "支付宝", "Alipay"}
# Pressing Return here sends a message to somebody.
CHAT_APPS = {"Messages", "信息", "WeChat", "微信", "QQ", "WeCom", "企业微信", "DingTalk", "钉钉", "Lark", "Feishu", "飞书", "Slack",
             "Discord", "Telegram", "WhatsApp", "Microsoft Teams", "LINE", "Signal", "Messenger", "Zoom", "zoom.us"}
# What is typed or run here is a program: every action is asked about.
SCRIPT_APPS = {"Script Editor", "脚本编辑器", "Automator", "自动操作", "Shortcuts", "快捷指令"}
SETTINGS_APPS = {"System Settings", "系统设置", "System Preferences", "系统偏好设置"}
_LOCKS = re.compile(r"隐私|安全|防火墙|用户与群组|登录|共享|密码|触控 ?ID|锁定屏幕|描述文件|VPN|privacy|security|firewall|users? & groups|login"
                    r"|sharing|password|touch id|lock screen|profiles|full disk|accessibility|screen (&|recording)", re.IGNORECASE)
_SWITCHES = {"AXCheckBox", "AXSwitch", "AXRadioButton", "AXPopUpButton", "AXButton", "AXMenuItem"}
HARMLESS_APPS = {"Calculator", "计算器"}            # their "Delete" key is a backspace

# Hard to undo, or affecting other people. The on-device model never does these; the cloud model has to ask.
RISKY = re.compile(
    r"删除(?!线|记录|历史)|移除|移到废纸篓|废纸篓|抹掉|清倒|清空|永久|彻底|清除(?=.{0,4}(记录|数据|聊天|缓存|历史|全部|所有))|发送(?!时间|记录)|发出"
    r"|提交(?!记录|历史|时间)|发布(?!会|时间|日期|者|于|说明|记录)|付款(?!方式|记录|码)|支付(?!宝|方式|记录|成功)|购买(?!记录|须知|说明)|下单(?!时间)|结账|转账(?!记录)"
    r"|发货|续费|订阅|开通|充值|打赏|抢购|退款|取消订单|解散|退出登录|退群|退出群|注销|关机|重启|重新启动"
    r"|分区|不保存|不存储|放弃|格式化|卸载|还原|重置|拨打|呼叫|拉黑|举报|退订|授权|允许|安装(?!说明|指南|教程|包|位置|步骤)"
    r"|\b(delete|remove|erase|trash|send|submit|publish|post|pay|buy|purchase|order(?! (history|by|status|details|number|id)\b)"
    r"|checkout|transfer|sign ?out|log ?out|shut ?down|restart|don.?t save|discard|format|uninstall|restore|reset|revert|call"
    r"|block|report|(un)?subscribe|refund|renew|upgrade|donate|top ?up|start (your |my )?(free )?trial|deploy|disband|allow|authorize|empty|partition|quit|install(?!ation| guide))\b",
    re.IGNORECASE)
# Buttons that only say yes: what they do is written next to them, or in what the model says it is doing.
_YES = re.compile(r"(确定|确认|是|是的|好|好的|继续|完成|同意|我知道了|替换|覆盖|转换|replace|overwrite|convert|ok|okay|yes|confirm|continue|done|proceed|agree|got it)[!！。.]?", re.IGNORECASE)
_NO_WAY_BACK = re.compile(r"无法(撤销|恢复|找回|撤回)|不(可|能)(撤销|恢复|找回|撤回)|永久|彻底|can(no|.?)t be undone|cannot undo|permanent"
                          r"|(覆盖|替换)(掉|原|已|现有|旧|同名|它)|(将|会|可能)(被)?(覆盖|替换|丢失)|overwrit|replac(e|es|ing) (it|the|an?|your|this) ?(existing|saved|current|old|original|file)?"
                          r"|\b(you.?ll|will|may|might) (lose|be lost)\b|\blose (all|any|the|your)\b", re.IGNORECASE)
# The last step of a payment: never pressed, whoever says yes.
_PAY = re.compile(r"(确认|立即|去)(支付|付款)|支付密码|提交订单|确认下单|\b(pay now|(confirm|complete)( and)? (pay(ment)?|purchase)|place (your )?order)\b", re.IGNORECASE)
# Fields whose text goes to other people as soon as Return is pressed.
_SAYS = re.compile(r"消息|信息|回复|评论|留言|说点什么|发言|聊天|\b(message|reply|comment|chat|tweet)\b", re.IGNORECASE)
# Money next to a button: what it costs belongs into the question.
_MONEY = re.compile(r"[¥￥$€£]\s?\d|\d\s?(元|块钱|美元|美金|欧元|USD|CNY)|扣款|扣费|自动续费|免费试用|charged? |billed", re.IGNORECASE)
_CHARGES = re.compile(r"开通|续费|充值|打赏|订阅|升级|加入会员|\b(subscribe|upgrade|donate|top ?up|start (your |my )?(free )?trial|get (plus|pro|premium))\b", re.IGNORECASE)
_SPEND = re.compile(r"付款|支付|扣款|扣费|购买|下单|抢购|花钱|\b(pay(ment)?|purchase|buy|charge)\b", re.IGNORECASE)
_CODE = re.compile(r"验证码|校验码|动态码|安全码|\b(verification code|one-time (code|password)|otp|cvv2?|cvc)\b", re.IGNORECASE)
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXSecureTextField", "AXWebArea"}
_BUTTONS = {"AXButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton"}
RISKY_KEYS = {"cmd+q", "cmd+delete", "cmd+shift+delete", "cmd+option+shift+delete", "cmd+option+delete", "cmd+shift+q",
              "cmd+option+shift+q", "cmd+ctrl+q", "cmd+option+escape", "cmd+shift+d", "cmd+return", "ctrl+return"}
_KEY_ORDER = ("cmd", "ctrl", "option", "shift")
_SECRET = re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[abp]-[A-Za-z0-9-]{10,})\b"
                     r"|-----BEGIN [A-Z ]*PRIVATE KEY-----")

CAPTCHA = re.compile(
    r"captcha|verify (that )?you are (a )?human|are you a robot|i'?m not a robot|security verification"
    r"|人机验证|安全验证|滑块验证|(拖动|按住|向右拖).{0,4}滑块|请完成.{0,4}验证|cloudflare.*(checking|verify)",
    re.IGNORECASE)
# What a form for a payment asks for. One such field is enough; as plain text it takes two different ones, because
# coupons have an expiry date, too, and shops write "we accept credit cards" everywhere.
_CARD_FORM = [re.compile(p, re.IGNORECASE) for p in (
    r"card number|(银行|信用|储蓄)卡(卡)?号|^卡号", r"\b(cvv2?|cvc)\b|security code|安全码|卡背面", r"支付密码|付款密码|payment password",
    r"expir(y|ation) date|\bmm ?/ ?yy|有效期")]


def _is_card_form(obs: Observation) -> str:
    seen: dict[int, str] = {}
    for e in obs.elements:
        t = (e.label or "") + (" " + e.value if e.value and e.role != "AXSecureTextField" else "")
        for i, r in enumerate(_CARD_FORM):
            if len(t) <= 60 and r.search(t):
                if e.role in TEXT_ROLES - {"AXWebArea"} and i < 3:
                    return t.strip()
                seen.setdefault(i, t.strip())
    return next(iter(seen.values())) if len(seen) >= 2 and seen.keys() - {3} else ""


def detect_blocker(obs: Observation) -> str:
    """Return a user-facing reason when the agent must stop and hand over, else ''."""
    if obs.system_prompt:
        return (f"屏幕上出现了 macOS 系统权限/认证弹窗（{obs.system_prompt}）。"
                "这类弹窗必须由你本人决定，程序不会替你点击。处理完后可以重新运行任务。")
    if obs.app == "loginwindow":        # no controls can be read or pressed any more; every request would be wasted
        return "屏幕已锁定，或者最前面是系统的“强制退出应用程序”窗口。这要你本人处理，之后可以重新运行任务。"
    for t in [obs.window_title or "", *(e.label or e.value or "" for e in obs.elements if e.role != "AXSecureTextField")]:
        if len(t) <= 60 and CAPTCHA.search(t):              # longer: somebody is writing about it
            return f"页面出现人机验证（“{t[:40]}”）。需要你本人完成。做完后说“继续”就行；如果是我看错了，也说“继续”。"
    if t := _is_card_form(obs):
        return f"这一页要填付款信息（“{t[:40]}”）。卡号、密码和付款必须由你本人操作。做完后说“继续”就行；如果是我看错了，也说“继续”。"
    return ""


@dataclass(frozen=True)
class Verdict:
    level: str                  # ok | ask | deny
    why: str = ""               # deny: told to the model; ask: the question put to the user


OK = Verdict("ok")


def redact(text: str) -> str:
    """Keys and card numbers do not belong into records or control lists."""
    text = _SECRET.sub("[密钥已隐藏]", text)
    return _CARD.sub(lambda m: "[卡号已隐藏]" if card_number(m[0]) else m[0], text)


def aimed_at(t: Target | None, obs: Observation, caps: Capabilities) -> Element | None:
    """The control a target means; for coordinates, the smallest named one under that point."""
    if t is None:
        return None
    if t.is_element:
        return obs.element(t.element)          # type: ignore[arg-type]
    return min(_stack(t, obs, caps), key=lambda e: e.frame[2] * e.frame[3], default=None)


def _stack(t: Target, obs: Observation, caps: Capabilities) -> list[Element]:
    """All named controls at the place a target means."""
    if t.is_element:
        e = obs.element(t.element)             # type: ignore[arg-type]
        if e is None:
            return []
        x, y = e.frame[0] + e.frame[2] / 2, e.frame[1] + e.frame[3] / 2
    elif t.is_point and obs.frame is not None:
        try:
            x, y = coords.raw_to_capture(t.x, t.y, caps, obs.frame)     # type: ignore[arg-type]
        except coords.OutOfBounds:
            return []
    else:
        return []
    return [e for e in obs.elements if (e.label or e.value) and e.frame[0] <= x <= e.frame[0] + e.frame[2]
            and e.frame[1] <= y <= e.frame[1] + e.frame[3]]


def controls_at(t: Target | None, obs: Observation, caps: Capabilities) -> list[Element]:
    """What a click there would trigger: the control itself and any button around it (a label inside "Send")."""
    e = aimed_at(t, obs, caps)
    around = [x for x in _stack(t, obs, caps) if x.role in _BUTTONS and x is not e] if t is not None else []
    return ([e] if e is not None else []) + around


def _name(e: Element) -> str:
    return e.label or e.value or ""


def risky_control(e: Element) -> bool:
    """Does this control do something hard to undo? A headline that merely mentions deleting does not."""
    name = e.label or e.value or ""
    if e.role in TEXT_ROLES or e.role == "AXMenuBarItem" or not RISKY.search(name):   # opening the menu "Format" is harmless
        return False
    short = len(name) <= 12 if re.search(r"[\u4e00-\u9fff]", name) else len(name.split()) <= 4
    return e.role in _BUTTONS or short


def _price_near(e: Element, obs: Observation) -> str:
    """The text with a sum of money in the neighbourhood of a button (its row, or a little above or below)."""
    h = obs.frame.capture_h if obs.frame is not None else 1080
    own = _name(e)
    if _MONEY.search(own):
        return own
    near = [t for t in obs.elements if t is not e and t.role not in TEXT_ROLES and len(_name(t)) <= 80 and _MONEY.search(_name(t))
            and abs(t.frame[1] + t.frame[3] / 2 - e.frame[1] - e.frame[3] / 2) < 0.2 * h]
    return _name(min(near, key=lambda t: abs(t.frame[1] - e.frame[1]))) if near else ""


def _consequence(e: Element, obs: Observation, plan: str) -> str:
    """For a button whose name does not say what it does ("➤", "确定"): the sentence that does, if it is a serious one."""
    name = _name(e).strip()
    if any(c.isalnum() for c in name) and not _YES.fullmatch(name):
        return ""
    planned = [m[0] for m in RISKY.finditer(plan) if m[0].lower() not in ("提交", "submit")]    # also said of a search
    if planned:
        return plan
    if name and obs.frame is not None:
        x, y = e.frame[0] + e.frame[2] / 2, e.frame[1]
        w, h = obs.frame.capture_w, obs.frame.capture_h
        for t in obs.elements:                              # the text of the dialog, above its buttons
            text = _name(t)
            if t is not e and t.role not in _BUTTONS and abs(t.frame[0] + t.frame[2] / 2 - x) < 0.3 * w \
                    and -20 <= y - t.frame[1] < 0.35 * h and (_NO_WAY_BACK.search(text) or
                                                              _MONEY.search(text) or
                                                              len(text) <= 60 and RISKY.search(text) and re.search(r"[?？吗]", text)):
                return text
    return ""


_CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def card_number(text: str) -> bool:
    """A run of 13-19 digits (spaces or dashes allowed) that passes the Luhn check."""
    for m in _CARD.finditer(text):
        d = [int(c) for c in m[0] if c.isdigit()]
        if sum(n if i % 2 == 0 else (n * 2 - 9 if n > 4 else n * 2) for i, n in enumerate(reversed(d))) % 10 == 0:
            return True
    return False


def _combo(text: str) -> str:
    from .native import parse_combo
    try:
        mods, key = parse_combo(text)
    except ValueError:
        return ""
    return "+".join([m for m in _KEY_ORDER if m in mods] + [key])


def judge(a: Action, obs: Observation, caps: Capabilities, task: str = "", plan: str = "", now: Sequence[Element] = ()
          ) -> Verdict:
    """Grade an action the model has decided on. `task` is what the user asked for, in their own words; `plan` is what
    the model says it is about to do, which is all we know about a button without a name; `now` are the controls it
    would hit at this moment, as the app itself reports them (the picture may be older)."""
    app = obs.shown_app or obs.app
    where = f"「{app}」" + (f"的「{obs.window_title[:30]}」窗口" if obs.window_title and obs.window_title != app else "")
    if a.kind == "open_app" and (a.text or "").removesuffix(".app") in SENSITIVE_APPS:
        return Verdict("deny", f"「{a.text}」里有密码或钱，程序不会打开或操作它，请让用户本人来")
    e = aimed_at(a.target, obs, caps)
    text = a.text or ""
    if a.kind == "type":                                    # whatever the user agrees to, these are never typed
        if e is not None and e.role == "AXSecureTextField":
            return Verdict("deny", "这是密码框：密码必须由用户本人输入，请调用 fail 说明需要用户输入密码")
        if text not in task and (_SECRET.search(text) or card_number(text)):
            return Verdict("deny", "要输入的内容像密钥或银行卡号，程序不会输入；需要的话请用户本人输入")
        if e is not None and text not in task and _CODE.search(_name(e)):
            return Verdict("deny", "这里要填验证码：验证码只能由用户本人看和输入，请调用 fail 说明")
    if app in SCRIPT_APPS and a.kind in ("click", "double_click", "type", "key", "drag"):
        return Verdict("ask", f"要在{where}里操作（这里可以运行程序）：{a.describe()[:80]}")
    if app in HARMLESS_APPS:
        return OK
    if a.kind == "menu":
        last = re.split(r"\s*(?:>|→|›)\s*", text)[-1]
        return Verdict("ask", f"要选{where}的菜单“{text[:60]}”") if RISKY.search(last) else OK
    hits = [*controls_at(a.target2 if a.kind == "drag" else a.target, obs, caps), *now]
    risky = next((_name(x) for x in hits if risky_control(x)), "")
    if a.kind == "drag":
        return Verdict("ask", f"要在{where}里把东西拖到“{risky[:40]}”") if risky else OK
    if a.kind == "key":
        combo = _combo(text)
        if combo in RISKY_KEYS:
            return Verdict("ask", f"要在{where}按 {combo}")
        if combo in ("return", "enter") and (app in CHAT_APPS or any(x.role in TEXT_ROLES and _SAYS.search(_name(x)) for x in now)):
            return Verdict("ask", f"要在{where}按回车发出消息")
        if combo in ("return", "enter", "space"):           # they press the button that has the focus
            planned = [m[0].lower() for m in RISKY.finditer(plan)]
            if risky or any(p not in ("提交", "submit") for p in planned):       # "submit" is also said of a search
                return Verdict("ask", f"要在{where}按 {combo}" + (f"，会触发“{risky[:40]}”" if risky else ""))
        return OK
    if a.kind not in ("click", "double_click", "type"):
        return OK
    name = _name(e) if e is not None else ""
    if any(_PAY.search(_name(x)) and x.role not in TEXT_ROLES and len(_name(x)) <= 24 for x in hits):
        return Verdict("deny", "这是付款的最后一步，只能由用户本人点。请调用 fail，说明已经准备好、等用户自己付款")
    on = next((x for x in hits if x.role not in TEXT_ROLES), None)
    cost = _price_near(on, obs) if on is not None else ""
    if cost and _CHARGES.search(_name(on)):                    # type: ignore[arg-type]    # one press and the money is gone
        return Verdict("deny", f"这个按钮会花用户的钱（旁边写着：{cost[:50]}），只能由用户本人点。请调用 fail，说明要花多少钱、等用户自己点")
    if cost and (_SPEND.search(_name(on)) or re.search(r"付款|支付|扣款|扣费|\bpay(ment)?\b", plan, re.IGNORECASE)):     # type: ignore[arg-type]
        return Verdict("ask", f"要点{where}里的“{_name(on)[:30]}”（旁边写着：{cost[:50]}）")       # type: ignore[arg-type]
    if risky:
        return Verdict("ask", f"要点{where}里的“{risky[:40]}”")
    if app in SETTINGS_APPS and _LOCKS.search(obs.window_title or "") and a.target is not None \
            and (e is None or e.role in _SWITCHES):
        return Verdict("ask", f"要改{where}里的“{name[:40] or '一个开关'}”")
    if a.kind == "type":
        field = [x for x in (e, *now) if x is not None and x.role in TEXT_ROLES and _SAYS.search(_name(x))]
        return Verdict("ask", f"要在{where}发出：“{text[:80]}”") if a.submit and (app in CHAT_APPS or field) else OK
    if not name and not any(_name(x) for x in now):
        return Verdict("ask", f"要点{where}里一个没有名字的按钮") if RISKY.search(plan) else OK
    for x in hits:
        if x.role not in TEXT_ROLES and (does := _consequence(x, obs, plan)):
            return Verdict("ask", f"要点{where}里的“{_name(x)[:20]}”" + (f"（上面写着：{does[:60]}）" if does != plan else ""))
    return OK

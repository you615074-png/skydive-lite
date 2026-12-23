"""What the agent may do on its own, what it must ask about, and what it never does.

Rule-based on purpose: testable, no model call, and text on the screen cannot talk it out of a rule.
  * `judge`           grades one action: "ok" | "ask" (hard to undo or affects others) | "deny" (never)
  * `detect_blocker`  situations to hand back to the user: permission prompts, CAPTCHAs, payment pages, locked screen
  * `SENSITIVE_APPS`  apps that are never captured or operated (password managers and the like)
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import coords
from .types import Action, Capabilities, Element, Observation

SENSITIVE_APPS = {"1Password", "1Password 7", "Passwords", "密码", "Keychain Access", "钥匙串访问", "Bitwarden", "LastPass",
                  "KeePassXC", "Dashlane", "Enpass", "Strongbox", "Proton Pass", "Authy", "Ledger Live", "支付宝", "Alipay"}
# Pressing Return here sends a message to somebody.
CHAT_APPS = {"Messages", "信息", "WeChat", "微信", "QQ", "WeCom", "企业微信", "DingTalk", "钉钉", "Lark", "Feishu", "飞书", "Slack",
             "Discord", "Telegram", "WhatsApp", "Microsoft Teams", "LINE", "Signal", "Messenger", "Zoom", "zoom.us"}
HARMLESS_APPS = {"Calculator", "计算器"}            # their "Delete" key is a backspace

# Hard to undo, or affecting other people. The on-device model never does these; the cloud model has to ask.
RISKY = re.compile(
    r"删除|移除|移到废纸篓|废纸篓|抹掉|清倒|清空|发送|发出|提交|发布|付款|支付|购买|下单|结账|转账|发货|退出登录|注销|关机|重启|重新启动"
    r"|分区|不保存|不存储|放弃|格式化|卸载|还原|重置|拨打|呼叫|拉黑|举报|退订|授权|允许|安装"
    r"|\b(delete|remove|erase|trash|send|submit|publish|post|pay|buy|purchase|order|checkout|transfer|sign ?out|log ?out"
    r"|shut ?down|restart|don.?t save|discard|format|uninstall|restore|reset|revert|call|block|report|unsubscribe|allow"
    r"|authorize|empty|partition|quit|install)\b", re.IGNORECASE)
_BUTTONS = {"AXButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXMenuBarItem"}
RISKY_KEYS = {"cmd+q", "cmd+delete", "cmd+shift+delete", "cmd+option+shift+delete", "cmd+option+delete", "cmd+shift+q",
              "cmd+option+shift+q", "cmd+ctrl+q", "cmd+option+escape", "cmd+shift+d"}
_KEY_ORDER = ("cmd", "ctrl", "option", "shift")
_SECRET = re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[abp]-[A-Za-z0-9-]{10,})\b"
                     r"|-----BEGIN [A-Z ]*PRIVATE KEY-----")

CAPTCHA = re.compile(
    r"captcha|recaptcha|hcaptcha|verify you are (a )?human|are you a robot|i'?m not a robot|security verification"
    r"|人机验证|安全验证|滑块验证|拖动滑块|请完成验证|验证码|百度安全验证|cloudflare.*(checking|verify)",
    re.IGNORECASE)
PAYMENT = re.compile(
    r"card number|cvv|cvc|security code|expiration date|pay now|place (your )?order|confirm (and )?pay"
    r"|银行卡号|信用卡号|安全码|有效期|确认支付|立即支付|确认付款|立即付款|支付密码|提交订单",
    re.IGNORECASE)


def _texts(obs: Observation) -> list[str]:
    out = [obs.window_title or ""]
    for e in obs.elements:
        out.append(e.label or "")
        if e.value and e.role != "AXSecureTextField":
            out.append(e.value)
    return [t for t in out if t]


def detect_blocker(obs: Observation) -> str:
    """Return a user-facing reason when the agent must stop and hand over, else ''."""
    if obs.system_prompt:
        return (f"屏幕上出现了 macOS 系统权限/认证弹窗（{obs.system_prompt}）。"
                "这类弹窗必须由你本人决定，程序不会替你点击。处理完后可以重新运行任务。")
    if obs.app == "loginwindow":        # no controls can be read or pressed any more; every request would be wasted
        return "屏幕已锁定。解锁后可以重新运行任务。"
    texts = _texts(obs)
    for t in texts:
        if CAPTCHA.search(t):
            return f"页面出现人机验证/验证码（“{t[:40]}”）。需要你本人完成验证。"
    for t in texts:
        if PAYMENT.search(t):
            return f"页面涉及支付信息（“{t[:40]}”）。付款和填写卡号必须由你本人操作。"
    return ""



@dataclass(frozen=True)
class Verdict:
    level: str                  # ok | ask | deny
    why: str = ""               # deny: told to the model; ask: the question put to the user


OK = Verdict("ok")


def aimed_at(a: Action, obs: Observation, caps: Capabilities) -> Element | None:
    """The control an action points to; for coordinates, the smallest named one under that point."""
    if a.target is None:
        return None
    if a.target.is_element:
        return obs.element(a.target.element)          # type: ignore[arg-type]
    if not a.target.is_point or obs.frame is None:
        return None
    try:
        x, y = coords.raw_to_capture(a.target.x, a.target.y, caps, obs.frame)     # type: ignore[arg-type]
    except coords.OutOfBounds:
        return None
    hit = [e for e in obs.elements if (e.label or e.value) and e.frame[0] <= x <= e.frame[0] + e.frame[2]
           and e.frame[1] <= y <= e.frame[1] + e.frame[3]]
    return min(hit, key=lambda e: e.frame[2] * e.frame[3], default=None)


def risky_control(e: Element) -> bool:
    """Does this control do something hard to undo? A headline that merely mentions deleting does not."""
    name = e.label or e.value or ""
    if not RISKY.search(name):
        return False
    short = len(name) <= 12 if re.search(r"[\u4e00-\u9fff]", name) else len(name.split()) <= 4
    return e.role in _BUTTONS or short


def card_number(text: str) -> bool:
    """A run of 13-19 digits (spaces or dashes allowed) that passes the Luhn check."""
    for m in re.finditer(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)", text):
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


def judge(a: Action, obs: Observation, caps: Capabilities, task: str = "") -> Verdict:
    """Grade an action the model has decided on. `task` is what the user asked for, in their own words."""
    app = obs.shown_app or obs.app
    where = f"「{app}」" + (f"的「{obs.window_title[:30]}」窗口" if obs.window_title and obs.window_title != app else "")
    if a.kind == "open_app" and (a.text or "").removesuffix(".app") in SENSITIVE_APPS:
        return Verdict("deny", f"「{a.text}」里有密码或钱，程序不会打开或操作它，请让用户本人来")
    e = aimed_at(a, obs, caps)
    if a.kind == "type":
        text = a.text or ""
        if e is not None and e.role == "AXSecureTextField":
            return Verdict("deny", "这是密码框：密码必须由用户本人输入，请调用 fail 说明需要用户输入密码")
        if text not in task and (_SECRET.search(text) or card_number(text)):
            return Verdict("deny", "要输入的内容像密钥或银行卡号，程序不会输入；需要的话请用户本人输入")
        if a.submit and app in CHAT_APPS:
            return Verdict("ask", f"要在{where}发出：“{text[:80]}”")
        return OK
    if a.kind == "key":
        combo = _combo(a.text or "")
        if combo in RISKY_KEYS:
            return Verdict("ask", f"要在{where}按 {combo}")
        if combo == "return" and app in CHAT_APPS:
            return Verdict("ask", f"要在{where}按回车发出消息")
        return OK
    if a.kind in ("click", "double_click") and e is not None and app not in HARMLESS_APPS and risky_control(e):
        return Verdict("ask", f"要点{where}里的“{(e.label or e.value or '')[:40]}”")
    return OK

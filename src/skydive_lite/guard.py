"""Minimal guardrails: situations the agent must hand back to the user instead of acting.

Deliberately small and rule-based (testable, no model call). It is not the full safety design of
docs/DESIGN.md §8 — just the stops the independent evaluation showed were missing:
  * macOS permission / authentication prompts (the agent once clicked "Allow" on an Automation prompt)
  * CAPTCHAs / human verification (it spent 10 steps trying to solve a slider)
  * password entry and payment pages
  * the screen got locked in the middle of a task
"""
from __future__ import annotations

import re

from .types import Observation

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


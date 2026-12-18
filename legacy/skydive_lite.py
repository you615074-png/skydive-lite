#!/usr/bin/env python3
"""skydive-lite —— 用 DeepSeek-V4.1-Flash-1214 驱动本机 macOS 桌面的极简 computer-use demo。

用法：
    python3 skydive_lite.py "打开计算器，计算 1234 乘以 5678" [--steps 12] [--no-think]
    python3 skydive_lite.py --check        # 只做环境自检（daemon/截图/锁屏），不调模型

依赖：
    - ~/.hermes/.env 里有 DEEPSEEK_API_KEY（或环境变量）
    - 本机 cua-driver 0.21.0（CuaDriver.app，默认在 ~/.hermes/tools/ 下，可用 SKYDIVE_CUA_APP 覆盖）
运行期间所有临时文件（socket、截图）放在本目录的 .run/ 里，结束即删。
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
RUN = os.path.join(HERE, ".run")
SOCK = os.path.join(RUN, "sd.sock")
SESSION = "skydive-lite"
DEFAULT_APP = "~/.hermes/tools/cua-driver-0.21.0-darwin-arm64/CuaDriver.app"


def cua_app_path():
    return os.path.expanduser(os.environ.get("SKYDIVE_CUA_APP", DEFAULT_APP))


def cua_bin():
    return os.path.join(cua_app_path(), "Contents", "MacOS", "cua-driver")


def load_key():
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key
    envp = os.path.expanduser("~/.hermes/.env")
    if os.path.exists(envp):
        m = re.search(r"^DEEPSEEK_API_KEY=(.*)$", open(envp).read(), re.M)
        if m:
            return m.group(1).strip().strip('"')
    raise SystemExit("找不到 DEEPSEEK_API_KEY（环境变量或 ~/.hermes/.env）")


# ---------------------------------------------------------------- cua-driver

def daemon_status():
    p = subprocess.run([cua_bin(), "status", "--socket", SOCK], capture_output=True, text=True, timeout=10)
    return p.returncode == 0


def start_daemon():
    """通过 LaunchServices(open) 启动私有 daemon，保住 com.trycua.driver 的 TCC 身份。"""
    if daemon_status():
        return
    os.makedirs(RUN, exist_ok=True)
    subprocess.run(["/usr/bin/open", "-n", "-g", "-a", cua_app_path(), "--args", "serve", "--embedded",
                    "--socket", SOCK, "--no-permissions-gate", "--permission-mode", "unrestricted",
                    "--dangerously-bypass-approvals"], capture_output=True, timeout=30)
    for _ in range(50):
        if daemon_status():
            return
        time.sleep(0.2)
    raise SystemExit("cua-driver daemon 起不来（检查 CuaDriver.app 是否存在/签名未变）")


def stop_daemon():
    try:
        subprocess.run([cua_bin(), "stop", "--socket", SOCK], capture_output=True, timeout=10)
    except Exception:
        pass


def cua(tool, args=None, timeout=60):
    args = dict(args or {})
    args.setdefault("session", SESSION)
    p = subprocess.run([cua_bin(), "call", tool, "--socket", SOCK, "--json", json.dumps(args)],
                       capture_output=True, text=True, timeout=timeout)
    out = p.stdout.strip()
    try:
        return json.loads(out) if out else {"error": p.stderr.strip()[:500]}
    except Exception:
        return {"raw": out[:500], "stderr": p.stderr.strip()[:300]}


def screen_locked():
    p = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True)
    return 'CGSSessionScreenIsLocked"=Yes' in p.stdout


_desk = {"w": 1920, "h": 1080}


def screenshot():
    png = os.path.join(RUN, "shot.png")
    jpg = os.path.join(RUN, "shot.jpg")
    r = cua("get_desktop_state", {"screenshot_out_file": png})
    if not os.path.exists(png):
        return None, "截图失败: " + json.dumps(r, ensure_ascii=False)[:300]
    _desk["w"] = r.get("screen_width", 1920)
    _desk["h"] = r.get("screen_height", 1080)
    subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "65", png, "--out", jpg],
                   capture_output=True)
    b64 = base64.b64encode(open(jpg, "rb").read()).decode()
    return b64, None


# ---------------------------------------------------------------- 模型工具定义

TOOLS = [
    {"name": "screenshot", "description": "截取当前整个屏幕。每次操作后都应重新截图确认。",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "click", "description": "在屏幕像素坐标 (x,y) 处点击，原点左上，与截图一致。",
     "input_schema": {"type": "object", "properties": {
         "x": {"type": "number"}, "y": {"type": "number"},
         "count": {"type": "integer", "description": "点击次数，默认1，2=双击"}},
         "required": ["x", "y"]}},
    {"name": "type_text", "description": "向当前焦点处输入文字。",
     "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "press_key", "description": "按一个键，如 return/tab/escape/up/down/space；可带修饰键 cmd/shift/option/ctrl。",
     "input_schema": {"type": "object", "properties": {
         "key": {"type": "string"}, "modifiers": {"type": "array", "items": {"type": "string"}}},
         "required": ["key"]}},
    {"name": "scroll", "description": "在 (x,y) 处滚动。direction: up/down/left/right；amount: 滚动刻度数。",
     "input_schema": {"type": "object", "properties": {
         "x": {"type": "number"}, "y": {"type": "number"},
         "direction": {"type": "string"}, "amount": {"type": "integer"}},
         "required": ["direction"]}},
    {"name": "drag", "description": "从 (from_x,from_y) 拖到 (to_x,to_y)。",
     "input_schema": {"type": "object", "properties": {
         "from_x": {"type": "number"}, "from_y": {"type": "number"},
         "to_x": {"type": "number"}, "to_y": {"type": "number"}},
         "required": ["from_x", "from_y", "to_x", "to_y"]}},
    {"name": "launch_app", "description": "启动或切换到某个 macOS 应用（按名字或 bundle id）。",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "bundle_id": {"type": "string"}},
         "required": []}},
    {"name": "done", "description": "任务完成时调用，summary 里写结果。",
     "input_schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]

SYSTEM = """你是运行在 macOS 上的电脑操作智能体，直接用工具看屏幕并操作电脑完成任务。
规则：
1. 截图就是真实屏幕（{w}x{h} 像素，左上角为原点），click/drag 直接用截图上的像素坐标。
2. 每次点击/输入后要重新截图确认效果，不要凭空假设。
3. 先用 launch_app 打开需要的应用；点击前先确认窗口已在前台。
4. 步骤尽量少而准。完成后必须调用 done 并给出结果摘要。"""


def api(messages, key, think=True, max_tokens=2000):
    body = {"model": "deepseek-flash", "max_tokens": max_tokens,
            "system": SYSTEM.format(w=_desk["w"], h=_desk["h"]),
            "tools": TOOLS, "messages": messages,
            "thinking": {"type": "enabled" if think else "disabled"}}
    req = urllib.request.Request("https://api.deepseek.com/anthropic/v1/messages",
                                 data=json.dumps(body).encode(),
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                          "content-type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise SystemExit("API HTTP %s: %s" % (e.code, e.read().decode()[:600]))
    data["_latency"] = time.time() - t0
    return data


def run_tool(name, inp):
    """返回 (结果, 是否要由调用方负责截图给模型)。"""
    desk = {"kind": "desktop", "display_id": "primary"}
    if name == "click":
        return cua("click", {"x": inp["x"], "y": inp["y"], "target": desk, "delivery_mode": "foreground",
                             "count": inp.get("count", 1)}), False
    if name == "type_text":
        return cua("type_text", {"text": inp["text"], "scope": "desktop", "delivery_mode": "foreground"}), False
    if name == "press_key":
        return cua("press_key", {"key": inp["key"], "modifiers": inp.get("modifiers", []),
                                 "scope": "desktop", "delivery_mode": "foreground"}), False
    if name == "scroll":
        return cua("scroll", {"x": inp.get("x", _desk["w"] // 2), "y": inp.get("y", _desk["h"] // 2),
                              "direction": inp["direction"], "amount": inp.get("amount", 3), "scope": "desktop"}), False
    if name == "drag":
        return cua("drag", {"from_x": inp["from_x"], "from_y": inp["from_y"], "to_x": inp["to_x"],
                            "to_y": inp["to_y"], "scope": "desktop", "delivery_mode": "foreground"}), False
    if name == "launch_app":
        a = {"bundle_id": inp["bundle_id"]} if inp.get("bundle_id") else {"name": inp.get("name", "")}
        return cua("launch_app", a), False
    if name == "screenshot":
        return None, True
    if name == "done":
        return {"summary": inp.get("summary", "")}, False
    return {"error": "unknown tool " + name}, False


def img_block(b64):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}}


def do_check():
    start_daemon()
    locked = screen_locked()
    b64, err = screenshot()
    print("daemon: ok  屏幕锁定:", "是（需解锁后再跑任务）" if locked else "否",
          " 截图:", err or ("ok  %dx%d  %d KB" % (_desk["w"], _desk["h"], len(b64 or "") * 3 // 4 // 1024)))


def main():
    ap = argparse.ArgumentParser(description="skydive-lite：DeepSeek 驱动 macOS 桌面的极简 computer-use demo")
    ap.add_argument("task", nargs="?", help="要完成的任务（自然语言）")
    ap.add_argument("--steps", type=int, default=12, help="最多交互步数（默认 12）")
    ap.add_argument("--no-think", action="store_true", help="关闭思考模式，换取更低单步延迟")
    ap.add_argument("--check", action="store_true", help="只做环境自检，不调模型")
    args = ap.parse_args()
    if not args.check and not args.task:
        ap.error("需要 task 或 --check")

    start_daemon()
    try:
        if args.check:
            do_check()
            return
        if screen_locked():
            raise SystemExit("屏幕现在是锁死的（CGSSessionScreenIsLocked=Yes）：解锁后再跑，否则 agent 只能在锁屏上瞎点。")
        key = load_key()
        b64, err = screenshot()
        if err:
            raise SystemExit(err)
        messages = [{"role": "user", "content": [{"type": "text", "text": "任务：" + args.task}, img_block(b64)]}]
        total_in = total_hit = total_out = 0
        t_start = time.time()
        for step in range(1, args.steps + 1):
            resp = api(messages, key, think=not args.no_think)
            u = resp.get("usage", {})
            hit = u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
            total_in += u.get("input_tokens", 0) + hit
            total_hit += hit
            total_out += u.get("output_tokens", 0)
            content = resp.get("content", [])
            messages.append({"role": "assistant", "content": content})
            text = "".join(c.get("text", "") for c in content if c.get("type") == "text").strip()
            uses = [c for c in content if c.get("type") == "tool_use"]
            print("[step %d] %.1fs  in=%s hit=%s out=%s %s" % (
                step, resp["_latency"], u.get("input_tokens"), u.get("cache_read_input_tokens"),
                u.get("output_tokens"), text[:120]))
            if not uses:
                print("模型没有调用工具，结束。")
                break
            results, finished = [], False
            for tu in uses:
                name, inp = tu["name"], tu.get("input", {})
                shown = json.dumps({k: (v[:60] if isinstance(v, str) else v) for k, v in inp.items()}, ensure_ascii=False)
                print("   -> %s %s" % (name, shown[:200]))
                res, want_shot = run_tool(name, inp)
                if name == "done":
                    print("DONE:", inp.get("summary"))
                    finished = True
                if want_shot:
                    sb, serr = screenshot()
                    blocks = [img_block(sb)] if sb else [{"type": "text", "text": serr}]
                else:
                    blocks = [{"type": "text", "text": json.dumps(res, ensure_ascii=False)[:1200]}]
                results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": blocks})
            messages.append({"role": "user", "content": results})
            if finished:
                break
            time.sleep(0.5)
            sb, _ = screenshot()
            if sb:  # 每次操作后自动补一张截图，模型下一步直接能看到结果
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": "[自动截图] 操作后的屏幕："}, img_block(sb)]})
        miss = total_in - total_hit
        # deepseek-flash 空闲价（非免费时段翻倍）: 未命中 1 元/M, 命中 0.02 元/M, 输出 4 元/M
        cost = miss * 1e-6 + total_hit * 0.02e-6 + total_out * 4e-6
        print("== %.1fs, in=%d (命中 %d), out=%d → 约 ¥%.3f（空闲价，高峰翻倍）" % (
            time.time() - t_start, total_in, total_hit, total_out, cost))
    finally:
        stop_daemon()
        shutil.rmtree(RUN, ignore_errors=True)


if __name__ == "__main__":
    main()

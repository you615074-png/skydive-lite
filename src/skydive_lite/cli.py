"""Command line: run / probe / check / providers."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any

from .providers import PRESETS, OpenAICompat, lookup_key
from .types import Capabilities

CONFIG = os.path.expanduser("~/.config/skydive-lite/config.toml")


def load_profile(name: str | None) -> dict[str, Any]:
    cfg = user_config()
    name = name or cfg.get("default_profile")
    if not name:
        return {}
    prof = (cfg.get("profiles") or {}).get(name)
    if prof is None:
        if name in PRESETS:
            return {"preset": name}
        raise SystemExit(f"配置里没有 profile {name!r}（{CONFIG}）")
    return dict(prof)


def make_client(a: argparse.Namespace) -> tuple[Any, dict[str, Any]]:
    prof = load_profile(a.profile)
    rt_url = getattr(a, "realtime_url", None) or prof.get("realtime_url")
    if rt_url:     # experimental realtime backend (OpenAI Realtime protocol over WebSocket)
        from .realtime import RealtimeBrain
        key_env = a.api_key_env or prof.get("api_key_env") or "OPENAI_API_KEY"
        key = lookup_key(key_env)
        if not key:
            raise SystemExit(f"找不到 API Key：请设置环境变量 {key_env}")
        return RealtimeBrain(url=rt_url, api_key=key, model=a.model or prof.get("model") or "realtime"), prof
    preset_name = a.provider or prof.get("preset")
    preset = PRESETS.get(preset_name or "", {})
    if preset_name and not preset:
        raise SystemExit(f"未知 provider {preset_name!r}；可选：{', '.join(PRESETS)}")
    base_url = a.base_url or prof.get("base_url") or preset.get("base_url")
    model = a.model or prof.get("model")
    key_env = a.api_key_env or prof.get("api_key_env") or preset.get("api_key_env", "")
    if not base_url or not model:
        raise SystemExit("需要 --provider/--base-url 和 --model（或在 ~/.config/skydive-lite/config.toml 里配置 profile）")
    key = lookup_key(key_env)
    local = base_url.startswith(("http://localhost", "http://127.0.0.1"))
    if not key and key_env and not local:
        raise SystemExit(f"找不到 API Key：请设置环境变量 {key_env}（或写进 ~/.config/skydive-lite/.env）")
    extra = dict(prof.get("extra") or preset.get("extra") or {})
    if a.extra:
        extra.update(json.loads(a.extra))
    client = OpenAICompat(base_url=base_url, model=model, api_key=key, extra=extra,
                          timeout=float(prof.get("timeout", 180)), name=preset_name or "custom")
    return client, prof


def get_caps(client: Any, a: argparse.Namespace, prof: dict[str, Any], img_w: int, img_h: int) -> Capabilities:
    from .probe import load_cached, run_probe, save_cached
    codec = getattr(a, "mode", None) or prof.get("mode") or "auto"
    caps = None if getattr(a, "reprobe", False) else load_cached(client.base_url, client.model, img_w, img_h, codec)
    if caps is None:
        print(f"== 能力探测：{client.model} @ {client.base_url}，动作编码={codec}（约 7 次请求）")
        rep = run_probe(client, img_w, img_h, verbose=lambda s: print("   " + s), codec=codec)
        caps = rep.caps
        save_cached(client.base_url, client.model, img_w, img_h, caps, codec)
        print(f"   用时 {rep.seconds:.1f}s，{rep.calls} 次请求")
    # explicit overrides win over the probe
    if getattr(a, "coord_mode", None) or prof.get("coord_mode"):
        caps.coord_mode = a.coord_mode or prof["coord_mode"]
    if codec == "tools":
        caps.tools = True
    elif codec == "text":
        caps.tools = False
    return caps


def summarize_caps(c: Capabilities) -> str:
    level = "L0(纯文本)" if not c.vision else ("L2(视觉+坐标)" if (c.grounding_err_px or 99) <= 30 else "L1(视觉+编号)")
    err = f"{c.grounding_err_px}px" if c.grounding_err_px is not None else "未测"
    return (f"视觉={'是' if c.vision else '否'}  工具调用={'是' if c.tools else '否'}  坐标格式={c.coord_mode}"
            f"  定位误差={err}  → 工作级别 {level}，动作编码={'tools' if c.tools else '文本命令'}")


def cmd_providers(_: argparse.Namespace) -> None:
    for k, v in PRESETS.items():
        have = "✓" if (not v["api_key_env"] or lookup_key(v["api_key_env"])) else " "
        print(f"{have} {k:12s} {v['base_url']:55s} {v['api_key_env']}")
    print("\n✓ = 已找到对应的 Key（或本地服务无需 Key）。模型名用 --model 指定。")


def launch_eyes(a: argparse.Namespace) -> Any:
    """Start the resident Swift helper unless disabled; None means the slower screenshot path is used."""
    from .helper import SOURCE, Eyes, compiled
    if getattr(a, "no_helper", False) or getattr(a, "no_native", False) or getattr(a, "no_elements", False):
        return None
    if not compiled():
        print(f"== 首次使用，编译常驻小程序（约 20 秒，只需一次）：{SOURCE}")
    eyes = Eyes.launch()
    if eyes is None:
        print(f"!! 视频流和后台点击不可用（{Eyes.why}），改用逐张截图和鼠标点击。")
    return eyes


def launch_stt(a: argparse.Namespace) -> tuple[Any, Any]:
    """Speech to text on this Mac: (first, second opinion). The recognisers built into macOS 26+ are fast and good at
    short commands; whisper.cpp, if installed, is asked again about sentences for the cloud model."""
    from .helper.ears import Ears
    from .live import Transcriber, find_whisper_model
    t = time.time()
    model = find_whisper_model(a.whisper_model) if a.stt != "system" else None
    if a.stt != "whisper":
        if not Ears.compiled():
            print("== 首次使用，编译听写小程序（几秒，只需一次）")
        ears = Ears.launch()
        if ears is not None:
            second = Transcriber(model) if model and shutil.which("whisper-server") else None
            if second is not None:
                threading.Thread(target=second.start, daemon=True).start()
            print(f"== 语音识别：{ears.name}（启动 {time.time() - t:.1f}s），输入：{a.voice}"
                  + ("；要交给云端的整句再由 whisper.cpp 复核" if second is not None else ""))
            return ears, second
        if a.stt == "system":
            raise SystemExit("系统自带的语音识别不可用：" + Ears.why)
        print(f"!! 系统自带的语音识别不可用（{Ears.why}），改用 whisper.cpp。")
    if not model:
        raise SystemExit("找不到 whisper.cpp 模型（ggml-*.bin），用 --whisper-model 指定")
    stt = Transcriber(model)
    stt.start()
    print(f"== 语音识别：whisper.cpp {os.path.basename(model)}（{'常驻服务' if stt.port else '命令行'}，"
          f"启动 {time.time() - t:.1f}s），输入：{a.voice}")
    return stt, None


def launch_local(a: argparse.Namespace) -> Any:
    """The on-device model (loads in the background), or None with a one-line hint."""
    from .local import LocalModel, why_unavailable
    if a.no_local:
        return None
    if why := why_unavailable():
        print(f"== 本地小模型未启用：{why}。按名字能对上的指令仍在本地执行，其余交给云端模型。")
        return LocalModel(log=print, look=False)
    print("== 本地小模型：Holo-3.1-0.8B，后台加载中（约 1.4 GB 内存；--no-local 关闭）")
    return LocalModel(log=print)


def cmd_local(a: argparse.Namespace) -> None:
    from .local import FILES, MODEL_DIR, REPO, download, why_unavailable
    if a.download:
        print(f"来源：{REPO}")
        download()
    why = why_unavailable()
    print(f"本地小模型：{'可用' if not why else '不可用，' + why}\n目录：{MODEL_DIR}")
    for name, (size, _) in FILES.items():
        print(f"  {name}  {size / 1e6:.0f} MB")


def user_config() -> dict[str, Any]:
    if not os.path.exists(CONFIG):
        return {}
    with open(CONFIG, "rb") as f:
        return tomllib.load(f)


def make_desktop(a: argparse.Namespace, **kw: Any) -> Any:
    """The desktop with everything this Mac allows. `[safety] protect / unprotect` in the config file adds or removes
    apps that are never looked at or operated."""
    from . import native
    from .desktop import PROTECTED_APPS, CuaDriver, Desktop
    from .guard import SENSITIVE_APPS
    rules = user_config().get("safety") or {}
    protect = (PROTECTED_APPS | set(rules.get("protect") or [])) - (set(rules.get("unprotect") or []) - SENSITIVE_APPS)
    desk = Desktop(CuaDriver(permission_mode=getattr(a, "permission_mode", "standard")), eyes=launch_eyes(a),
                   protect=protect, **kw)
    if desk.native and not native.available():
        print("!! 启动本程序的应用没有“辅助功能”权限，不能直接点击和打字，退回 cua-driver（每次点击约 1.5 秒）。")
    return desk


def listen_to_hands(inbox: Any, on_stop: Any = None) -> Any:
    """Esc Esc = emergency stop; also tells when the user is at the keyboard."""
    from .live import Utterance
    from .native import UserInput
    hands = UserInput(on_stop=on_stop or (lambda: inbox.put(Utterance("停", "esc"))))
    if hands.begin():
        print("== 急停：连按两次 Esc")
        return hands
    print("!! 收不到按键（缺少“辅助功能”权限），急停只能用 Ctrl+C。")
    return None


def ask_in_terminal(question: str) -> str | None:
    """None when nobody can answer (not started from a terminal)."""
    if not sys.stdin.isatty():
        return None
    try:
        return input(f"？ {question} [y/N 或直接回答] ").strip() or "n"
    except EOFError:
        return None


def cmd_check(a: argparse.Namespace) -> None:
    from . import native
    from .desktop import CuaDriver, front_app, screen_locked
    from .helper.ears import Ears
    from .live import find_whisper_model
    from .local import why_unavailable
    how = "系统设置 → 隐私与安全性 → {} → 打开启动本程序的应用（终端、Skydive Lite 等），再重新启动它"

    def line(ok: bool, what: str, fix: str = "") -> bool:
        print(("✓ " if ok else "✗ ") + what + ("" if ok or not fix else f"\n    怎么修：{fix}"))
        return ok
    can = [line(sys.platform == "darwin", "macOS"),
           line(shutil.which("swiftc") is not None, "编译工具（视频流、后台点击、语音、菜单栏用）", "在终端运行 xcode-select --install"),
           line(native.available(), "辅助功能权限（点击和打字）", how.format("辅助功能"))]
    eyes = launch_eyes(a)
    can.append(line(eyes is not None and eyes.can_see, "屏幕录制权限（看窗口）", how.format("屏幕录制")))
    if eyes is not None:
        eyes.close()
    line(CuaDriver().available(), "cua-driver（可选，只在缺少权限时备用）")
    line(why_unavailable() == "", "本地小模型（可选，口语指令更快）" + (f"：{why_unavailable()}" if why_unavailable() else ""),
         "skydive-lite local --download")
    line(Ears.compiled() or Ears.launch() is not None, "系统自带的中文语音识别（可选）", "macOS 26 以上；系统设置 → 键盘 → 听写，加上中文")
    line(find_whisper_model() is not None and shutil.which("whisper-server") is not None, "whisper.cpp（可选，整句更准）",
         "brew install whisper-cpp，再下载一个 ggml 模型文件")
    line(shutil.which("ffmpeg") is not None, "ffmpeg（用麦克风时需要）", "brew install ffmpeg")
    keys = [k for k, v in PRESETS.items() if v["api_key_env"] and lookup_key(v["api_key_env"])]
    line(bool(keys), "模型的 API Key" + (f"：{', '.join(keys)}" if keys else ""),
         "写进 ~/.config/skydive-lite/.env，例如 DEEPSEEK_API_KEY=……；名字见 skydive-lite providers")
    print("屏幕锁定：" + ("是（解锁后才能用）" if screen_locked() else "否"), " 前台应用：", front_app()[1])
    if not all(can):
        raise SystemExit(1)


def cmd_probe(a: argparse.Namespace) -> None:
    client, prof = make_client(a)
    a.reprobe = True
    caps = get_caps(client, a, prof, a.width, a.height)
    print(summarize_caps(caps))
    for n in caps.notes:
        print("  ", n)


def cmd_run(a: argparse.Namespace) -> None:
    from .agent import Agent, RunConfig
    from .desktop import screen_locked
    from .live import Inbox
    client, prof = make_client(a)
    if screen_locked():
        raise SystemExit("屏幕已锁定，解锁后再运行。")
    desk = make_desktop(a, max_edge=a.max_edge, min_edge=a.min_edge, with_elements=not a.no_elements,
                        dry_run=a.dry_run, view=a.view, use_native=not a.no_native)
    if a.view == "screen":
        print("!! 整屏模式：屏幕上除受保护应用以外，所有窗口的内容都会发送给模型服务商。")
    inbox = Inbox()
    hands = listen_to_hands(inbox)
    try:
        caps = get_caps(client, a, prof, 1280, 720)
        print("== " + summarize_caps(caps))
        if not caps.vision:
            print("!! 探测认为该模型不能看图；将只依赖元素编号列表（L0）。")
        cfg = RunConfig(task=a.task, max_steps=a.steps, use_tools=caps.tools, keep_images=a.keep_images,
                        keep_frames=a.keep_frames, refine=a.refine, guard=not a.no_guard,
                        confirm_all=a.confirm == "all")
        if a.trace_dir:
            cfg.trace_dir = os.path.expanduser(a.trace_dir)
        agent = Agent(client, desk, caps, cfg)
        agent.inbox, agent.ask, agent.hands = inbox, ask_in_terminal, hands
        res = agent.run()
        u = res.usage
        print(f"== {res.status}  {res.steps} 步  {res.seconds:.1f}s  tokens in={u.input} (缓存 {u.cached}) out={u.output}")
        if res.summary:
            print("   " + res.summary)
        print("   轨迹：" + res.trace_path)
    finally:
        if hands is not None:
            hands.close()
        desk.close()
        desk.d.stop()


def cmd_live(a: argparse.Namespace) -> None:
    from .agent import RunConfig
    from .desktop import screen_locked
    from .live import Inbox, LineInput, LiveSession, Speaker, VoiceInput
    client, prof = make_client(a)
    if screen_locked():
        raise SystemExit("屏幕已锁定，解锁后再运行。")
    desk = make_desktop(a, max_edge=a.max_edge, min_edge=a.min_edge)
    inbox, speaker = Inbox(), Speaker(enabled=not a.no_speak)
    hands = listen_to_hands(inbox)
    sources: list = []
    stt = second = local = None
    try:
        caps = get_caps(client, a, prof, 1280, 720)
        print("== " + summarize_caps(caps))
        if a.voice:
            stt, second = launch_stt(a)
            sources.append(VoiceInput(inbox, stt, a.voice, speaker, second=second))
        if a.script is not None:
            sources.append(LineInput(inbox, script=a.script))
        if not sources or a.stdin:
            sources.append(LineInput(inbox))
            print("== 直接输入指令后回车；执行中可以随时输入新指令插话，输入“停”打断，输入“退出”结束。")
        local = launch_local(a)

        def make_cfg(task: str) -> RunConfig:
            return RunConfig(task=task, max_steps=a.steps, use_tools=caps.tools, keep_frames=a.keep_frames,
                             guard=not a.no_guard, confirm_all=a.confirm == "all")
        sess = LiveSession(client, desk, caps, make_cfg, inbox, speaker, fast_path=not a.no_fast,
                           sources=sources, idle_exit_s=a.idle_exit, watch=not a.no_watch, local=local)
        sess.hands = hands
        for s in sources:
            s.start()
        recs = sess.run()
        print("\n== 会话记录（从说完/输入完到第一个动作，以及总耗时）")
        for r in recs:
            first = f"{r.seconds_to_first_action:.2f}s" if r.seconds_to_first_action is not None else "-"
            print(f"  [{r.path:5s}] {r.status:11s} 首动作 {first:>6s}  总 {r.seconds_total:5.1f}s  {r.text[:40]}")
        if local is not None and local.feed_ms:
            print(f"== 本地小模型看了 {local.fed} 张新画面")
        if sess.watcher is not None:
            print(f"== 后台画面采样 {sess.watcher.samples} 次；{sess.reused} 条指令直接用了预先采到的画面")
    finally:
        for s in sources:
            if hasattr(s, "stop"):
                s.stop()
        for engine in (stt, second, local, hands):
            if engine is not None:
                engine.close()
        speaker.stop()
        desk.close()
        desk.d.stop()


def cmd_app(a: argparse.Namespace) -> None:
    from .app import main as run_app
    run_app(a)


def cmd_mcp(a: argparse.Namespace) -> None:
    from .mcp import main as serve
    serve(a)


def cmd_install(a: argparse.Namespace) -> None:
    from .bundle import install
    print(f"装好了：{install(a.to)}\n双击打开，或在“聚焦”里搜 Skydive Lite。第一次会带你去开两个权限。")


def cmd_replay(a: argparse.Namespace) -> None:
    from .replay import main as replay
    out = replay(a.trace, a.out)
    print(out)
    if not a.no_open:
        subprocess.run(["open", out])


def add_model_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--profile", help="~/.config/skydive-lite/config.toml 里的 profile 名")
    p.add_argument("--provider", help="预设：" + ", ".join(PRESETS))
    p.add_argument("--base-url", help="OpenAI 兼容接口地址（覆盖预设）")
    p.add_argument("--model", help="模型名")
    p.add_argument("--api-key-env", help="存放 API Key 的环境变量名")
    p.add_argument("--extra", help='合并进请求体的 JSON，例如 \'{"thinking":{"type":"disabled"}}\'')
    p.add_argument("--coord-mode", choices=["pixel", "norm1000", "norm1", "fitted"], help="强制指定坐标格式")
    p.add_argument("--mode", choices=["auto", "tools", "text"], default=None, help="动作编码：工具调用或文本命令")
    p.add_argument("--realtime-url", help="实验性：实时接口（OpenAI Realtime 协议）的 wss:// 地址，代替 chat completions")


def main(argv: list[str] | None = None) -> None:
    for s in (signal.SIGTERM, signal.SIGHUP):               # end as if by Ctrl-C: helpers and model servers go, too
        with contextlib.suppress(ValueError):               # (not in the main thread)
            signal.signal(s, lambda n, f: sys.exit(128 + n))
    ap = argparse.ArgumentParser(prog="skydive-lite", description="让任意 OpenAI 兼容的视觉模型看屏幕、操作 Mac")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="执行一个任务")
    p.add_argument("task")
    add_model_args(p)
    p.add_argument("--steps", type=int, default=25)
    p.add_argument("--max-edge", type=int, default=1280, help="发给模型的截图长边像素")
    p.add_argument("--min-edge", type=int, default=768, help="窗口截图太小时放大到的长边像素")
    p.add_argument("--view", choices=["window", "screen"], default="window", help="发给模型的画面：前台窗口或整个屏幕")
    p.add_argument("--keep-images", type=int, default=2, help="上下文里保留几张截图")
    p.add_argument("--no-elements", action="store_true", help="不读取 AX 元素列表，纯视觉")
    p.add_argument("--dry-run", action="store_true", help="只显示动作，不真正执行")
    p.add_argument("--reprobe", action="store_true", help="忽略缓存，重新做能力探测")
    p.add_argument("--keep-frames", action="store_true", help="把每步截图存进轨迹目录")
    p.add_argument("--trace-dir")
    p.add_argument("--permission-mode", default="standard", choices=["standard", "unrestricted"])
    p.add_argument("--refine", choices=["auto", "on", "off"], default="auto",
                   help="坐标点击前放大局部再定位一次：auto=整屏模式，或模型说目标很小时")
    p.add_argument("--no-native", action="store_true", help="不直接发系统输入事件，全部走 cua-driver（慢）")
    p.add_argument("--no-helper", action="store_true", help="不用常驻小程序（视频流、后台点击），退回逐张截图")
    p.add_argument("--no-guard", action="store_true", help="关闭系统弹窗/验证码/支付页面的自动停止（不建议）")
    p.add_argument("--confirm", choices=["risky", "all"], default="risky",
                   help="哪些动作先问你：risky=发送、删除等难以撤销的；all=每一个")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("live", help="实时会话：持续接收语音/文字指令，执行中可插话、打断")
    add_model_args(p)
    p.add_argument("--voice", help="语音输入：mic（默认麦克风）、mic:设备号，或音频文件路径（按实时速度播放，用于测试）")
    p.add_argument("--stt", choices=["auto", "system", "whisper"], default="auto",
                   help="语音识别：auto=macOS 26 自带的，装了 whisper.cpp 时用它复核整句；system / whisper=只用一种")
    p.add_argument("--whisper-model", help="whisper.cpp 模型文件（ggml-*.bin），默认自动查找")
    p.add_argument("--script", help='测试用的定时指令，例如 "0:打开计算器; 5:点 7"')
    p.add_argument("--stdin", action="store_true", help="同时从终端读取文字指令")
    p.add_argument("--idle-exit", type=float, default=None, help="输入源结束后空闲多少秒退出（测试用）")
    p.add_argument("--no-speak", action="store_true", help="不用语音播报结果")
    p.add_argument("--no-fast", action="store_true", help="关闭本地快速通道（所有指令都交给模型）")
    p.add_argument("--no-local", action="store_true", help="不用本地小模型（口语化的单步指令交给云端模型）")
    p.add_argument("--no-watch", action="store_true", help="关闭空闲时的后台画面采样")
    p.add_argument("--no-helper", action="store_true", help="不用常驻小程序（视频流、后台点击），退回逐张截图")
    p.add_argument("--no-guard", action="store_true")
    p.add_argument("--confirm", choices=["risky", "all"], default="risky", help="哪些动作先问你：难以撤销的，或每一个")
    p.add_argument("--steps", type=int, default=20)
    p.add_argument("--max-edge", type=int, default=1280)
    p.add_argument("--min-edge", type=int, default=768)
    p.add_argument("--keep-frames", action="store_true")
    p.add_argument("--permission-mode", default="standard", choices=["standard", "unrestricted"])
    p.set_defaults(fn=cmd_live)

    p = sub.add_parser("app", help="菜单栏程序：按 ⌃⇧空格 说一件事，看着它做")
    add_model_args(p)
    p.add_argument("--no-local", action="store_true", help="不用本地小模型")
    p.add_argument("--steps", type=int, default=25)
    p.add_argument("--confirm", choices=["risky", "all"], default="risky", help="哪些动作先问你：难以撤销的，或每一个")
    p.set_defaults(fn=cmd_app)

    p = sub.add_parser("install-app", help="装成一个能双击打开的 App（放在 ~/Applications）")
    p.add_argument("--to", default="~/Applications", help="装到哪个文件夹")
    p.set_defaults(fn=cmd_install)

    p = sub.add_parser("mcp", help="给 Claude Code、Codex 等其他 agent 用的接口（MCP，stdio）")
    add_model_args(p)
    p.set_defaults(fn=cmd_mcp)

    p = sub.add_parser("replay", help="把一次运行的记录变成网页：看到什么、想了什么、点了哪里")
    p.add_argument("trace", nargs="?", help="运行记录 .jsonl；不写就用最近一次")
    p.add_argument("-o", "--out", help="网页存到哪里")
    p.add_argument("--no-open", action="store_true", help="只生成，不打开")
    p.set_defaults(fn=cmd_replay)

    p = sub.add_parser("probe", help="探测模型能力（视觉/工具/坐标格式）")
    add_model_args(p)
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("check", help="检查本机环境（不调用模型）")
    p.add_argument("--no-helper", action="store_true", help="不用常驻小程序")
    p.add_argument("--permission-mode", default="standard", choices=["standard", "unrestricted"])
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("local", help="查看或下载本地小模型（Holo-3.1-0.8B，约 1 GB）")
    p.add_argument("--download", action="store_true", help="下载缺少的模型文件并校验")
    p.set_defaults(fn=cmd_local)

    p = sub.add_parser("providers", help="列出内置的服务商预设")
    p.set_defaults(fn=cmd_providers)

    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()

"""`skydive-lite app`: the session as a menu bar app. Hot key, say or type something, watch it happen.

Python stays the parent process and holds the session; the windows live in helper/panel.swift. While nobody is talking
to it the app does not look at the screen.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any

from .providers import PRESETS, lookup_key

HOME = os.path.expanduser("~/.config/skydive-lite")
CHOICE, ENV = os.path.join(HOME, "app.json"), os.path.join(HOME, ".env")
TITLES = {"deepseek": "DeepSeek", "qwen": "通义千问", "qwen-intl": "通义千问（国际）", "glm": "智谱 GLM", "kimi": "Kimi", "doubao": "豆包",
          "siliconflow": "硅基流动", "minimax": "MiniMax", "openrouter": "OpenRouter", "openai": "OpenAI", "ollama": "Ollama（本机）",
          "lmstudio": "LM Studio（本机）", "vllm": "vLLM（本机）"}


def load_choice() -> dict[str, Any]:
    try:
        d = json.load(open(CHOICE, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_choice(**kw: Any) -> None:
    os.makedirs(HOME, exist_ok=True)
    d = {**load_choice(), **kw}
    with open(CHOICE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def save_key(name: str, key: str) -> None:
    """Into ~/.config/skydive-lite/.env, readable only by the user."""
    os.makedirs(HOME, exist_ok=True)
    lines = open(ENV, encoding="utf-8").read().splitlines() if os.path.exists(ENV) else []
    lines = [ln for ln in lines if not ln.startswith(name + "=")] + [f"{name}={key}"]
    fd, tmp = tempfile.mkstemp(dir=HOME, prefix=".env.")            # new file, readable only by the user
    with open(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, ENV)


class App:
    def __init__(self, a: argparse.Namespace, panel: Any, desk: Any, inbox: Any, speaker: Any):
        self.a, self.panel, self.desk, self.inbox, self.speaker = a, panel, desk, inbox, speaker
        self.sess: Any = None
        self.ears: tuple[Any, Any] | None = None        # recognisers, once loaded
        self.voice: Any = None                          # the running VoiceInput
        self._lock = threading.Lock()
        self._trying = threading.Lock()

    # ---------------------------------------------------------------- the model
    def connect(self, provider: str, model: str) -> tuple[Any, Any]:
        """Client and measured capabilities; raises SystemExit / ProviderError with a readable reason."""
        from .cli import get_caps, make_client
        a = argparse.Namespace(**{**vars(self.a), "provider": provider or None, "model": model or None})
        client, prof = make_client(a)
        return client, get_caps(client, a, prof, 1280, 720)

    def setup_info(self) -> dict[str, Any]:
        c = load_choice()
        pick = self.a.provider or c.get("provider") or next(
            (k for k, v in PRESETS.items() if v["api_key_env"] and lookup_key(v["api_key_env"])), "deepseek")
        return {"providers": [{"id": k, "title": TITLES.get(k, k), "key": bool(v["api_key_env"]),
                               "have": bool(lookup_key(v["api_key_env"]))} for k, v in PRESETS.items()],
                "pick": pick, "model": self.a.model or c.get("model") or ""}

    def try_model(self, provider: str, model: str, key: str) -> None:
        with self._trying:                              # one at a time: each puts its key into the environment
            self._try_model(provider, model, key)

    def _try_model(self, provider: str, model: str, key: str) -> None:
        env = PRESETS[provider]["api_key_env"]
        before = os.environ.get(env)
        if key:
            os.environ[env] = key                       # used for the test; written down only if it works
        try:
            client, caps = self.connect(provider, model)
            if not caps.vision:
                raise SystemExit("这个模型看不了图，请换一个带视觉的")
        except (Exception, SystemExit) as e:
            why = str(e)
            why = "API Key 不对" if re.search(r"\b(401|403)\b", why) else "没有这个模型名" if re.search(r"\b404\b|not.?exist", why) else why
            self.panel.send("setup_result", ok=False, text=why[:160])
            return
        finally:
            if key:                                     # programs we start later need not inherit it
                os.environ.pop(env, None)
                if before is not None:
                    os.environ[env] = before
        if key:
            save_key(env, key)
        save_choice(provider=provider, model=model)
        self.sess.brain, self.sess.caps = client, caps
        self.panel.send("setup_result", ok=True, text="可以用，已保存")

    # ---------------------------------------------------------------- voice
    def can_listen(self) -> bool:
        from .helper.ears import Ears
        from .live import find_whisper_model
        return shutil.which("ffmpeg") is not None and (Ears.compiled() or shutil.which("swiftc") is not None
                                                       or find_whisper_model() is not None)

    def listen(self, on: bool) -> None:
        from .cli import launch_stt
        from .live import VoiceInput
        with self._lock:
            if self.voice is not None:
                self.voice.stop()
                self.voice = None
            if on:
                try:
                    if self.ears is None:
                        self.ears = launch_stt(argparse.Namespace(stt="auto", whisper_model=None, voice="mic"))
                    self.voice = VoiceInput(self.inbox, self.ears[0], "mic", self.speaker, second=self.ears[1])
                    self.voice.lexicon = self.sess.lexicon
                    self.voice.start()
                except (SystemExit, OSError) as e:
                    self.panel.result("fail", str(e))
                    on = False
        self.panel.send("flags", voice=on)

    # ---------------------------------------------------------------- what the user does
    def on_event(self, m: dict[str, Any]) -> None:
        from .live import Utterance
        if "text" in m:
            self.inbox.put(Utterance(str(m["text"]), "panel"))
        elif "answer" in m and self.inbox.asking:
            self.inbox.put(Utterance(str(m["answer"]), "panel"))
        elif "stop" in m:
            self.inbox.put(Utterance("停", "panel"))
        elif "quit" in m:
            self.inbox.put(Utterance("退出", "panel"))
        elif "speak" in m:
            self.speaker.enabled = bool(m["speak"])
            save_choice(speak=self.speaker.enabled)
        elif "voice" in m:
            threading.Thread(target=self.listen, args=(bool(m["voice"]),), daemon=True).start()
        elif "settings" in m:
            self.panel.send("setup", **self.setup_info())
        elif "setup" in m:
            s = m["setup"]
            threading.Thread(target=self.try_model, args=(s["provider"], s["model"], s.get("key", "")), daemon=True).start()

    def close(self) -> None:
        if self.voice is not None:
            self.voice.stop()
        for e in self.ears or ():
            if e is not None:
                e.close()


def missing() -> list[str]:
    """Permissions that are not there yet, asked of a fresh process: macOS does not update a running one."""
    p = subprocess.run([sys.executable, "-c", "from skydive_lite import native as n; print(int(n.available()), int(n.screen_allowed()))"],
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    ok = p.stdout.split()
    return [name for name, y in zip(("辅助功能", "屏幕录制"), ok, strict=False) if y != "1"] if len(ok) == 2 else []


def get_permissions(panel: Any, wait: float = 1.0) -> bool:
    """Guide the user through System Settings. False: they closed the app instead."""
    from . import native
    asked = False
    while need := missing():
        if not asked:
            panel.send("ask", text=f"先给它{'和'.join(f'“{n}”' for n in need)}权限，它才能看到窗口、替你点。",
                       plan="在打开的设置页里，把 Skydive Lite（或你用来启动它的应用）打开。开好后这里会自动继续。", yesno=True,
                       yes="打开设置", no="退出", alone=True)
            asked = True
        try:
            m = panel.events.get(timeout=wait)
        except queue.Empty:
            if panel.closed.is_set():
                return False
            continue
        if "quit" in m or m.get("answer") == "取消":
            return False
        if m.get("answer") == "确定":
            native.request_access()
            pane = "Accessibility" if "辅助功能" in need else "ScreenCapture"
            subprocess.run(["open", f"x-apple.systempreferences:com.apple.preference.security?Privacy_{pane}"])
    if asked:                                   # the running process still has the old answer: start afresh
        panel.close()
        os.execv(sys.executable, [sys.executable, "-u", "-m", "skydive_lite.cli", *sys.argv[1:]])
    return True


def main(a: argparse.Namespace) -> None:
    from .agent import RunConfig
    from .cli import launch_local, listen_to_hands, make_desktop
    from .helper.panel import Panel
    from .live import Inbox, LiveSession, Speaker
    if not Panel.compiled():
        print("== 首次使用，编译界面（约 10 秒，只需一次）")
    panel = Panel.launch()
    if panel is None:
        raise SystemExit("界面打不开：" + Panel.why)
    if not get_permissions(panel):
        panel.close()
        return
    desk = make_desktop(a)
    desk.overlay = panel
    inbox, speaker = Inbox(), Speaker(enabled=bool(load_choice().get("speak")))
    hands = listen_to_hands(inbox)
    app = App(a, panel, desk, inbox, speaker)
    local = launch_local(a)
    try:
        brain = caps = None
        c = load_choice()
        try:
            brain, caps = app.connect(a.provider or c.get("provider", ""), a.model or c.get("model", ""))
        except (Exception, SystemExit) as e:
            print(f"== 还没有可用的模型：{e}")
        app.sess = LiveSession(brain, desk, caps, lambda task: RunConfig(
            task=task, max_steps=a.steps, use_tools=app.sess.caps is not None and app.sess.caps.tools, confirm_all=a.confirm == "all"),
            inbox, speaker, sources=[panel], local=local, ui=panel)
        app.sess.hands = hands
        app.sess.attentive = lambda: panel.open or app.voice is not None
        panel.on_event = app.on_event
        while not panel.events.empty():
            app.on_event(panel.events.get())
        panel.send("flags", voice=False, speak=speaker.enabled, can_voice=app.can_listen())
        if brain is None:
            panel.send("setup", **app.setup_info())
        else:
            panel.send("open")
        print("== 菜单栏里有它的图标；" + ("按 ⌃⇧空格 说一件事。" if panel.hello.get("hotkey") else "快捷键被占用了，从菜单栏打开。"))
        app.sess.run()
    finally:
        app.close()
        for x in (local, hands):
            if x is not None:
                x.close()
        speaker.stop()
        desk.close()
        desk.d.stop()
        panel.close()

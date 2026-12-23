"""Live session: keep listening, act on each instruction, accept interjections mid-task.

    voice (mic or audio file) --VAD--> whisper.cpp (local) --+
    typed lines (stdin) --------------------------------------+--> Inbox --> rules (intent.py), else the on-device
    scripted lines (tests) -----------------------------------+    0.8B model (local.py), else Agent.run() with the
                                                                   cloud model; interjections abort its current
                                                                   reply and re-plan
    Speaker: short spoken replies through macOS `say`.

This is "near-real-time" on top of a turn-based OpenAI-compatible model: the screen is sampled in-process whenever it
settles rather than streamed as video, and speech is recognised locally. A true realtime backend (audio+video in one
session) plugs in at the Brain level; see realtime.py.
"""
from __future__ import annotations

import array
import glob
import http.client
import json
import math
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .guard import detect_blocker
from .intent import is_exit, is_stop, quick_action

# No initial prompt: in tests a vocabulary prompt fixed one long sentence but made whisper drop or rewrite short
# commands ("点七" -> "" / "点击"). Homophone slips are fixed in intent.fix_slips and by the model instead.
STT_PROMPT = ""
RATE = 16000
FRAME = 480                     # 30 ms at 16 kHz
WHISPER_MODELS = (
    "~/.cache/skydive-lite/whisper/*.bin",
    "~/.hermes/cache/models/ggml-large-v3-turbo*.bin",
    "~/.cache/hyperframes/whisper/models/ggml-small.bin",
    "~/.cache/hyperframes/whisper/models/ggml-medium.bin",
    "/opt/homebrew/share/whisper*/ggml-*.bin",
)


# ------------------------------------------------------------------ inbox
@dataclass
class Utterance:
    text: str
    source: str                       # voice | stdin | script
    t_said: float                     # when the user finished speaking/typing
    t_ready: float = field(default_factory=time.time)    # when the text became available


class Inbox:
    def __init__(self) -> None:
        self.q: queue.Queue[Utterance] = queue.Queue()
        self.log: list[Utterance] = []
        self.voice_used = False
        self.exit_requested = False

    def put(self, u: Utterance) -> None:
        self.log.append(u)
        if is_exit(u.text):
            self.exit_requested = True
        self.q.put(u)

    def pending(self) -> bool:
        return not self.q.empty()

    def drain(self) -> list[str]:
        out = []
        while True:
            try:
                out.append(self.q.get_nowait().text)
            except queue.Empty:
                return out

    def get(self, timeout: float | None = None) -> Utterance | None:
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None


# ------------------------------------------------------------------ speech output
class Speaker:
    def __init__(self, enabled: bool = True, voice: str = "Tingting", rate: int = 230):
        self.enabled = enabled and shutil.which("say") is not None
        self.voice, self.rate = voice, rate
        self._p: subprocess.Popen[bytes] | None = None
        self.quiet_until = 0.0        # voice input ignores audio until then (avoid hearing ourselves)

    def say(self, text: str) -> None:
        if not self.enabled or not text:
            return
        self.stop()
        self._p = subprocess.Popen(["say", "-v", self.voice, "-r", str(self.rate), text[:300]],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.quiet_until = time.time() + 0.3 + len(text) * 0.25

    def busy(self) -> bool:
        return (self._p is not None and self._p.poll() is None) or time.time() < self.quiet_until

    def stop(self) -> None:
        if self._p is not None and self._p.poll() is None:
            self._p.terminate()
        self._p = None


# ------------------------------------------------------------------ speech input
def find_whisper_model(explicit: str | None = None) -> str | None:
    if explicit:
        return os.path.expanduser(explicit)
    for pat in WHISPER_MODELS:
        hits = sorted(glob.glob(os.path.expanduser(pat)))
        if hits:
            return hits[0]
    return None


class Transcriber:
    """Local speech-to-text with whisper.cpp: a resident whisper-server if available, else whisper-cli."""

    def __init__(self, model: str, language: str = "zh"):
        self.model, self.language = model, language
        self.port = 0
        self._srv: subprocess.Popen[bytes] | None = None
        self._tmp = tempfile.mkdtemp(prefix="skydive-stt-")

    def start(self) -> None:
        exe = shutil.which("whisper-server")
        if not exe:
            return
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self._srv = subprocess.Popen([exe, "-m", self.model, "-l", self.language, "--host", "127.0.0.1",
                                      "--port", str(self.port), "-nt"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):                       # model load: ~1-3 s
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.1)
        self.close()

    def close(self) -> None:
        if self._srv is not None:
            self._srv.terminate()
            self._srv = None
        shutil.rmtree(self._tmp, ignore_errors=True)

    def __call__(self, pcm: bytes) -> str:
        path = os.path.join(self._tmp, f"{uuid.uuid4().hex}.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        try:
            text = self._server(path) if self._srv is not None else self._cli(path)
        finally:
            os.remove(path)
        return clean_transcript(text)

    def _server(self, path: str) -> str:
        boundary = uuid.uuid4().hex
        data = open(path, "rb").read()
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
                f"Content-Type: audio/wav\r\n\r\n").encode() + data + \
            (f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson"
             + (f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"prompt\"\r\n\r\n{STT_PROMPT}"
                if STT_PROMPT else "") + f"\r\n--{boundary}--\r\n").encode()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("POST", "/inference", body, {"content-type": f"multipart/form-data; boundary={boundary}"})
        r = c.getresponse()
        raw = r.read().decode("utf-8", "replace")
        c.close()
        try:
            return json.loads(raw).get("text", "")
        except json.JSONDecodeError:
            return raw

    def _cli(self, path: str) -> str:
        prompt = ["--prompt", STT_PROMPT] if STT_PROMPT else []
        p = subprocess.run(["whisper-cli", "-m", self.model, "-l", self.language, "-nt", "-np", *prompt, "-f", path],
                           capture_output=True, text=True, timeout=60)
        return p.stdout


def clean_transcript(text: str) -> str:
    t = " ".join(text.split()).strip()
    if not any(ch.isalnum() for ch in t):      # "。" / "..." : noise, not words
        return ""
    for junk in ("[BLANK_AUDIO]", "(音乐)", "[音乐]", "字幕由", "请不吝点赞"):
        if junk in t:
            t = t.replace(junk, "")
    return t.strip(" ,，")


def rms(frame: bytes) -> float:
    a = array.array("h", frame)
    if not a:
        return 0.0
    return math.sqrt(sum(x * x for x in a) / len(a))


class Segmenter:
    """Energy VAD: split a 16 kHz mono s16le stream into utterances at pauses."""

    def __init__(self, end_silence_ms: int = 500, min_speech_ms: int = 300, max_ms: int = 15000):
        self.end_frames = end_silence_ms // 30
        self.min_frames = min_speech_ms // 30
        self.max_frames = max_ms // 30
        self.floor = 200.0
        self.buf: list[bytes] = []
        self.pre: list[bytes] = []
        self.voiced = 0
        self.silent = 0
        self.speech = 0
        self.active = False

    def feed(self, frame: bytes) -> bytes | None:
        """Returns a finished utterance's PCM, or None."""
        e = rms(frame)
        speech = e > max(400.0, self.floor * 3.5)
        if not speech:
            self.floor = 0.95 * self.floor + 0.05 * max(e, 50.0)
        if not self.active:
            self.pre = (self.pre + [frame])[-10:]      # 300 ms pre-roll
            self.voiced = self.voiced + 1 if speech else 0
            if self.voiced >= 2:
                self.active, self.buf, self.silent, self.speech = True, list(self.pre), 0, self.voiced
            return None
        self.buf.append(frame)
        self.silent = 0 if speech else self.silent + 1
        self.speech += 1 if speech else 0
        if self.silent >= self.end_frames or len(self.buf) >= self.max_frames:
            pcm, n = b"".join(self.buf), self.speech
            self.active, self.buf, self.pre, self.voiced, self.speech = False, [], [], 0, 0
            return pcm if n >= self.min_frames else None
        return None


class VoiceInput(threading.Thread):
    """Reads audio through ffmpeg (microphone or file), segments it and pushes transcripts into the inbox."""

    def __init__(self, inbox: Inbox, stt: Transcriber, source: str, speaker: Speaker | None = None,
                 log: Callable[[str], None] = print):
        super().__init__(daemon=True)
        self.inbox, self.stt, self.source, self.speaker, self.log = inbox, stt, source, speaker, log
        self.finished = threading.Event()
        self._p: subprocess.Popen[bytes] | None = None

    def _cmd(self) -> list[str]:
        common = ["-ac", "1", "-ar", str(RATE), "-f", "s16le", "-loglevel", "error", "-"]
        if self.source.startswith("mic"):
            dev = self.source.split(":", 1)[1] if ":" in self.source else "default"
            return ["ffmpeg", "-f", "avfoundation", "-i", f":{dev}", *common]
        # a file is played in real time (-re) so it behaves like someone speaking
        return ["ffmpeg", "-re", "-i", os.path.expanduser(self.source), *common]

    def run(self) -> None:
        seg = Segmenter()
        try:
            self._p = subprocess.Popen(self._cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            self.log(f"!! 无法启动录音：{e}")
            self.finished.set()
            return
        assert self._p.stdout is not None
        while True:
            frame = self._p.stdout.read(FRAME * 2)
            if len(frame) < FRAME * 2:
                break
            if self.speaker is not None and self.speaker.busy() and self.source.startswith("mic"):
                continue                                   # don't transcribe our own voice
            pcm = seg.feed(frame)
            if pcm is None:
                continue
            t_said = time.time()
            text = self.stt(pcm)
            if text:
                self.log(f"🎤 {text}   (识别 {time.time() - t_said:.2f}s)")
                self.inbox.put(Utterance(text, "voice", t_said))
                self.inbox.voice_used = True
        err = self._p.stderr.read().decode("utf-8", "replace").strip() if self._p.stderr else ""
        if err and self.source.startswith("mic"):
            self.log("!! 录音结束：" + err[:200])
        self.finished.set()

    def stop(self) -> None:
        if self._p is not None and self._p.poll() is None:
            self._p.terminate()


class LineInput(threading.Thread):
    """Typed instructions (stdin) or a test script "秒:文字; 秒:文字"."""

    def __init__(self, inbox: Inbox, script: str | None = None):
        super().__init__(daemon=True)
        self.inbox, self.script = inbox, script
        self.finished = threading.Event()

    def run(self) -> None:
        if self.script is not None:
            t0 = time.time()
            for part in [p for p in self.script.split(";") if p.strip()]:
                at, _, text = part.partition(":")
                time.sleep(max(0.0, t0 + float(at) - time.time()))
                self.inbox.put(Utterance(text.strip(), "script", time.time()))
        else:
            for line in sys.stdin:
                if line.strip():
                    self.inbox.put(Utterance(line.strip(), "stdin", time.time()))
        self.finished.set()


# ------------------------------------------------------------------ continuous screen sampling
class ScreenWatcher(threading.Thread):
    """Keeps a fresh observation (screenshot + element list) while the session is idle.

    With the resident helper this is event driven: the window is streamed, and we look again only when the picture,
    the front app or the window layout changed. Without it, the screen is sampled at ~2 fps.

    A command can then act on what is already on screen instead of first capturing it: the fast path clicks in
    tens of milliseconds, and the model's first request skips one observation. Paused while acting, because the
    desktop driver is not used from two threads at once.
    """

    def __init__(self, env: Any, interval: float = 0.5, max_age: float = 1.2, on_look: Callable[[Any], None] | None = None):
        super().__init__(daemon=True)
        self.env, self.interval, self.max_age = env, interval, max_age
        self.on_look = on_look          # told about every new observation (feeds the on-device model)
        self.lock = threading.Lock()
        self.active = threading.Event()
        self.stopped = threading.Event()
        self.latest: Any = None
        self.latest_at = 0.0
        self.latest_event = -1          # stream event number the latest observation is based on
        self.samples = 0

    def run(self) -> None:
        while not self.stopped.is_set():
            if not self.active.wait(0.1):
                continue
            eyes = self._eyes()
            if eyes is not None and eyes.user_stopped:
                self.stopped.wait(0.5)          # "Stop Sharing" was clicked: no more looking on our own initiative
                continue
            if self._up_to_date():
                eyes.wait_event(self.latest_event, 0.5)
                continue
            with self.lock:
                if not self.active.is_set():
                    continue
                seen = eyes.events if eyes is not None else -1
                try:
                    obs = self.env.observe(0)
                except Exception:
                    obs = None
                if obs is not None:
                    self.latest, self.latest_at, self.latest_event = obs, time.time(), seen
                    self.samples += 1
                    if self.on_look is not None:
                        self.on_look(obs)
            if eyes is None or not eyes.watching or obs is None:
                self.stopped.wait(self.interval)

    def _eyes(self) -> Any:
        """The helper, if it is streaming or can."""
        eyes = getattr(self.env, "eyes", None)
        return eyes if eyes is not None and eyes.alive and (eyes.can_see or eyes.user_stopped) else None

    def _up_to_date(self) -> bool:
        """Streaming, and nothing visible happened since the latest observation."""
        eyes = self._eyes()
        return (eyes is not None and bool(eyes.watching) and self.latest is not None
                and eyes.events == self.latest_event and not self.env.scene_changed())

    def resume(self) -> None:
        self.active.set()

    def pause(self) -> Any:
        """Stop sampling and return the latest observation if it is fresh enough, else None."""
        self.active.clear()
        with self.lock:                     # wait for an in-flight sample to finish
            fresh = self.latest is not None and (self._up_to_date() if self._eyes() is not None else
                                                 time.time() - self.latest_at <= self.max_age)
            obs, self.latest = (self.latest if fresh else None), None
            return obs

    def stop(self) -> None:
        self.active.clear()
        self.stopped.set()


# ------------------------------------------------------------------ session
class TimedEnv:
    """Wraps the desktop: timestamps the first action after an instruction, and serves a pre-captured observation
    to the first observe() of a task."""

    def __init__(self, env: Any):
        self.env = env
        self.first_action_at: float | None = None
        self.primed: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.env, name)

    def observe(self, step: int, **kw: Any) -> Any:
        if self.primed is not None:
            obs, self.primed = self.primed, None
            obs.step = step
            return obs
        return self.env.observe(step, **kw)

    def act(self, a: Any, obs: Any, caps: Any) -> dict[str, Any]:
        r = self.env.act(a, obs, caps)
        if self.first_action_at is None and a.kind not in ("wait", "done", "fail"):
            self.first_action_at = time.time()
        return r


@dataclass
class TurnRecord:
    text: str
    source: str
    path: str                 # fast (rules) | local (on-device model) | model (cloud) | stop | exit
    status: str
    seconds_to_first_action: float | None
    seconds_total: float
    summary: str = ""


class LiveSession:
    def __init__(self, brain: Any, desk: Any, caps: Any, make_cfg: Callable[[str], Any], inbox: Inbox,
                 speaker: Speaker, fast_path: bool = True, log: Callable[[str], None] = print,
                 sources: list[Any] | None = None, idle_exit_s: float | None = None, watch: bool = True,
                 local: Any = None, plan: bool = True):
        self.brain, self.caps, self.make_cfg, self.inbox, self.speaker = brain, caps, make_cfg, inbox, speaker
        self.env = TimedEnv(desk)
        self.fast_path, self.log = fast_path, log
        self.sources = sources or []
        self.idle_exit_s = idle_exit_s
        self.records: list[TurnRecord] = []
        self.local = local                   # local.LocalModel, or None
        self.plan = plan                     # let the cloud model list all steps at once where that is possible
        self.watcher = ScreenWatcher(desk, on_look=self._show_local) if watch else None
        self.memory: list[str] = []          # short summaries of finished tasks, carried into the next task
        self.reused = 0                      # commands served from the watcher's pre-captured observation

    def _sources_done(self) -> bool:
        return bool(self.sources) and all(s.finished.is_set() for s in self.sources)

    def run(self) -> list[TurnRecord]:
        self.speaker.say("我在，请说。")
        if self.watcher is not None:
            self.watcher.start()
        try:
            return self._loop()
        finally:
            if self.watcher is not None:
                self.watcher.stop()

    def _loop(self) -> list[TurnRecord]:
        from .agent import Agent
        from .planner import Planner, usable
        idle_since = time.time()
        while True:
            if self.watcher is not None:
                self.watcher.resume()
            u = self.inbox.get(timeout=0.2)
            if u is None:
                idle_ok = self.idle_exit_s is None or time.time() - idle_since > self.idle_exit_s
                if self._sources_done() and not self.inbox.pending() and idle_ok:
                    break
                continue
            self.speaker.stop()                 # barge-in on our own speech
            text = u.text.strip().rstrip("。.!！")
            if is_exit(text):
                self.records.append(TurnRecord(text, u.source, "exit", "exit", None, 0.0))
                break
            if is_stop(text):
                self.records.append(TurnRecord(text, u.source, "stop", "idle", None, 0.0))
                continue
            self.env.first_action_at = None
            t0 = u.t_said
            cached = self.watcher.pause() if self.watcher is not None else None
            try:
                obs = cached if cached is not None else self.env.observe(0)
            except Exception as e:                  # e.g. the window cannot be captured: say so, keep the session
                self.log(f"!! 看不到屏幕：{e}")
                self.speaker.say("我看不到要操作的窗口。")
                self.records.append(TurnRecord(text, u.source, "model", "error", None, time.time() - t0, str(e)))
                continue
            acts, path = (quick_action(text, obs), "fast") if self.fast_path else (None, "fast")
            if not acts:
                acts, path = self._ask_local(text, obs), "local"
            if acts:
                self.reused += cached is not None
                ok = True
                for a in acts:
                    r = self.env.act(a, obs, self.caps)
                    ok = ok and bool(r.get("ok"))
                    self.log(f"{'⚡' if path == 'fast' else '◎'} {a.describe()} → {'成功' if r.get('ok') else '失败：' + str(r.get('error'))}"
                             f"（{r.get('target', '')}）")
                rec = TurnRecord(text, u.source, path, "done" if ok else "fail",
                                 _since(self.env.first_action_at, t0), time.time() - t0)
                if not ok:              # the fast path could not do it: let the model try
                    acts, cached = None, None
                else:
                    self.records.append(rec)
                    self.memory.append(f"用户说「{text}」，已直接执行。")
                    idle_since = time.time()
                    continue
            task = text if not self.memory else (text + "\n（此前在本次会话里：" + " ".join(self.memory[-3:]) + "）")
            if u.source == "voice":
                task += "\n（这条指令来自语音识别，可能有同音字错误；请按读音推测原意，例如“成以”=“乘以”。）"
            if cached is not None:
                self.env.primed = cached        # the model's first look reuses the frame we already have
                self.reused += 1
            cfg = self.make_cfg(task)
            agent: Any = (Planner(self.brain, self.env, self.caps, cfg, self.local, log=self.log)
                          if self.plan and usable(self.env, self.caps, self.local) else
                          Agent(self.brain, self.env, self.caps, cfg, log=self.log))
            agent.inbox = self.inbox
            if self.fast_path:
                agent.quick = self._quick
            res = agent.run()
            rec = TurnRecord(text, u.source, "model", res.status, _since(self.env.first_action_at, t0),
                             time.time() - t0, res.summary)
            self.records.append(rec)
            if res.summary:
                self.memory.append(f"任务「{text[:30]}」{res.status}：{res.summary[:80]}")
            spoken = {"done": res.summary, "fail": "没能完成：" + res.summary,
                      "needs_user": res.summary, "interrupted": "好的，停下了。"}.get(res.status, "")
            if self.inbox.exit_requested:      # "退出" said while the task was running
                self.records.append(TurnRecord("退出", "voice" if self.inbox.voice_used else "stdin", "exit", "exit",
                                               None, 0.0))
                break
            self.speaker.say(_short(spoken))
            idle_since = time.time()
        return self.records

    def _show_local(self, obs: Any) -> None:
        if self.local is not None:
            self.local.names.own(obs.pid)       # read the app's translation tables before they are needed
            self.local.offer(obs.frame)

    def _ask_local(self, text: str, obs: Any) -> list[Any] | None:
        """Let the on-device model decide, when it is sure. None: the cloud model takes over."""
        if self.local is None or detect_blocker(obs):
            return None
        d = self.local.decide(text, obs)
        a = d.action()
        if a is None:
            self.log(f"◎ 交给云端模型（{d.why}，{d.ms:.0f} ms）")
            return None
        how = {"name": "按名字", "position": "按位置", "look": "看图"}.get(d.how, d.how)
        self.log(f"◎ 本地判断：{d.element.label or d.element.value}（{how}，{d.ms:.0f} ms）")
        return [a]

    def _quick(self, text: str, obs: Any) -> str | None:
        """Run a simple interjected command right away (mid-task). Returns what was done, or None."""
        acts = quick_action(text, obs)
        if not acts:
            return None
        lines = []
        for a in acts:
            r = self.env.act(a, obs, self.caps)
            lines.append(f"{a.describe()} → {'成功' if r.get('ok') else '失败：' + str(r.get('error'))}")
            self.log(f"⚡ {lines[-1]}（{r.get('target', '')}）")
            if not r.get("ok"):
                break
        return "；".join(lines)


def _since(t: float | None, t0: float) -> float | None:
    return None if t is None else round(t - t0, 2)


def _short(s: str, n: int = 60) -> str:
    s = s.replace("\n", " ").strip()
    for stop in ("。", "；", ". "):
        i = s.find(stop)
        if 0 < i < n:
            return s[:i + 1]
    return s[:n]

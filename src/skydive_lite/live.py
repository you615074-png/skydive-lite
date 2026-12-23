"""Live session: keep listening, act on each instruction, accept interjections mid-task.

    voice (mic or file) --VAD--> speech to text (local) -----+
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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from . import tether
from .guard import detect_blocker, judge
from .hear import Heard, Lexicon, up_or_down
from .helper import HelperError
from .intent import is_exit, is_stop, names_a_button, quick_action, yes_or_no
from .names import Names
from .types import Capabilities

# No initial prompt: in tests a vocabulary prompt fixed one long sentence but made whisper drop or rewrite short
# commands ("点七" -> "" / "点击"). Homophone slips are fixed in intent.fix_slips and by the model instead.
STT_PROMPT = ""
RATE = 16000
FRAME_MS = 30
FRAME = RATE * FRAME_MS // 1000
PRE_FRAMES = 10                 # audio kept from before the first loud frame
PAUSE_MS = 210                  # silence after which the text is taken
HOLD_MS = 600                   # silence after which the speaker is taken to have finished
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
    t_said: float = field(default_factory=time.time)                     # when the user finished speaking/typing
    t_ready: float = field(default_factory=time.time)    # when the text became available
    more: bool = False                # spoken, and the speaker may still go on: prepare, but do not act yet
    whole: bool = False               # the previous utterance went on after a pause; this is all of it
    alt: str = ""                     # what the second recogniser understood, if different
    better: str = ""                  # the same from a slower recogniser that is better at sentences
    again: Callable[[], str] | None = None      # asks that recogniser

    def hint(self) -> str:
        """For the cloud model: this was spoken, and what else it may have been."""
        if self.source != "voice":
            return ""
        if self.again is not None:
            self.better, self.again = self.again(), None
        same = {"", self.text.strip(" 。")}
        note = "来自语音识别，可能有同音字错误；请按读音推测原意，例如“成以”=“乘以”。"
        if self.better.strip(" 。") not in same:
            note += f"另一个更擅长整句的识别引擎听成：{self.better}。"
        if self.alt.strip(" 。") not in same | {self.better.strip(" 。")}:
            note += f"第三个听成：{self.alt}。"
        return f"（{note}）"


class Inbox:
    def __init__(self) -> None:
        self.q: queue.Queue[Utterance] = queue.Queue()
        self.log: list[Utterance] = []
        self.drained: list[Utterance] = []
        self.exit_requested = False
        self.asking = ""              # the question the user is being asked right now
        self.on_ask: Callable[[str], None] = lambda q: None        # shows or says it
        self.open = False             # the last utterance may not be finished yet (or its speaker is going on)

    def wait_settled(self, timeout: float = 16.0) -> bool:
        """Wait until the speaker is known to have finished. True if there is something new to read."""
        end = time.time() + timeout
        while self.open and not self.pending() and time.time() < end:
            time.sleep(0.005)
        return self.pending()

    def put(self, u: Utterance) -> None:
        self.log.append(u)
        if is_exit(u.text):
            self.exit_requested = True
        self.q.put(u)

    def say(self, text: str) -> None:
        """Something the user said that nobody has dealt with yet, e.g. a new wish in place of a yes or no."""
        u = next((u for u in reversed(self.log) if u.text == text), None) or Utterance(text, "text")
        with self.q.mutex:
            self.q.queue.appendleft(u)                  # before anything said after it
            self.q.not_empty.notify()

    def pending(self) -> bool:
        return not self.q.empty()

    def stopped(self) -> bool:
        """Is there an unread "stop"? Leaves it in the queue."""
        with self.q.mutex:
            return any(is_stop(u.text) and not is_exit(u.text) for u in self.q.queue)

    def ask(self, question: str, timeout: float = 60.0) -> str | None:
        """Put a question to the user and wait for what they say or type next. None: no answer."""
        self.asking = question
        self.on_ask(question)
        end = time.time() + timeout
        try:
            while time.time() < end:
                u = self.get(timeout=0.2)
                if u is not None and not (u.more and self.wait_settled()):     # else: a longer version is waiting
                    return u.text
            return None
        finally:
            self.asking = ""
            self.on_ask("")

    def drain(self) -> list[str]:
        self.drained = []
        while True:
            try:
                self.drained.append(self.q.get_nowait())
            except queue.Empty:
                return [u.text for u in self.drained]

    def hint(self, texts: list[str]) -> str:
        """Notes on those of the utterances just drained."""
        return "".join(dict.fromkeys(u.hint() for u in self.drained if u.text in texts))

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
        self._ended = 0.0
        self.text = ""                # what is being said
        self.interrupted = False      # did the last stop() cut us short?

    def say(self, text: str) -> None:
        if not self.enabled or not text:
            return
        self.stop()
        self._p = subprocess.Popen(["say", "-v", self.voice, "-r", str(self.rate), text[:300]],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.text = text[:300]

    def busy(self) -> bool:
        """Speaking, or just finished (the room still echoes)."""
        if self._p is not None:
            if self._p.poll() is None:
                return True
            self._p, self._ended = None, time.time()
        return time.time() - self._ended < 0.3

    def stop(self) -> None:
        self.interrupted = self._p is not None and self._p.poll() is None
        if self.interrupted:
            self._p.terminate()             # type: ignore[union-attr]
            self._ended = time.time()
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
    """Local speech-to-text with whisper.cpp: a resident whisper-server if available, else whisper-cli.

    It needs the whole utterance and ~0.3 s. Used on its own on systems without helper/ears.py, else as the second
    opinion on sentences for the cloud model: it is better at English names ("切到 Obsidian")."""

    name = "whisper.cpp"

    def __init__(self, model: str, language: str = "zh"):
        self.model, self.language = model, language
        self.port = 0
        self._srv: subprocess.Popen[bytes] | None = None
        self._buf: list[bytes] = []
        self._tmp = tempfile.mkdtemp(prefix="skydive-stt-")

    def start(self) -> None:
        exe = shutil.which("whisper-server")
        if not exe:
            return
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self._srv = tether.start([exe, "-m", self.model, "-l", self.language, "--host", "127.0.0.1",
                                  "--port", str(self.port), "-nt"])
        for _ in range(100):                       # model load: ~1-3 s
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.1)
        self.close()

    def close(self) -> None:
        if self._srv is not None:
            tether.end(self._srv)
            self._srv = None
        shutil.rmtree(self._tmp, ignore_errors=True)

    def begin(self, words: list[str]) -> None:
        self._buf = []

    def feed(self, pcm: bytes) -> None:
        self._buf.append(pcm)

    def finish(self) -> Heard:
        return Heard(speech=self(b"".join(self._buf)))

    def cancel(self) -> None:
        self._buf = []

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


class Endpointer:
    """Energy VAD on 30 ms frames: tells when speech starts and when it pauses."""

    def __init__(self, pause_ms: int = PAUSE_MS, min_speech_ms: int = 120, max_ms: int = 15000):
        self.pause_frames = pause_ms // FRAME_MS
        self.min_frames = min_speech_ms // FRAME_MS
        self.max_frames = max_ms // FRAME_MS
        self.floor = 200.0
        self.pre: list[bytes] = []
        self.voiced = self.silent = self.speech = self.length = 0
        self.active = False

    def feed(self, frame: bytes) -> tuple[str, bytes]:
        """("idle", b""), ("start", audio from 0.3 s before), ("audio", frame), ("pause", frame) or, if the noise was
        too short to be a word, ("drop", b"")."""
        e = rms(frame)
        speech = e > max(400.0, self.floor * 3.5)
        if not speech:
            self.floor = 0.95 * self.floor + 0.05 * max(e, 50.0)
        if not self.active:
            self.pre = (self.pre + [frame])[-PRE_FRAMES:]     # recognisers need it: "点七" became "0.7" without
            self.voiced = self.voiced + 1 if speech else 0
            self.silent += 1
            if self.voiced < 2:
                return "idle", b""
            self.active, self.silent, self.speech, self.length = True, 0, self.voiced, len(self.pre)
            return "start", b"".join(self.pre)
        self.silent = 0 if speech else self.silent + 1
        self.speech += speech
        self.length += 1
        if self.silent < self.pause_frames and self.length < self.max_frames:
            return "audio", frame
        self.active, self.voiced = False, 0
        self.pre = []
        return ("pause", frame) if self.speech >= self.min_frames else ("drop", b"")


class VoiceInput(threading.Thread):
    """Listens, cuts the audio into utterances and pushes their text into the inbox.

    A pause of 0.2 s is enough to get the text. What happens next depends on the text: a simple command that works on
    this screen is final at once; anything else is handed over as "more may come", so that the models can start
    thinking, and becomes final after 0.6 s of silence. If the speaker goes on before that, the parts are joined.
    """

    def __init__(self, inbox: Inbox, stt: Any, source: Any, speaker: Speaker | None = None,
                 log: Callable[[str], None] = print, second: Callable[[bytes], str] | None = None):
        super().__init__(daemon=True)
        self.second = second            # a slower recogniser, asked only about sentences that go to the cloud model
        self._pcm: list[bytes] = []     # audio since the utterance began, for `second`
        self.inbox, self.stt, self.source, self.speaker, self.log = inbox, stt, source, speaker, log
        self.finished = threading.Event()
        self.lexicon: Callable[[], Lexicon] = Lexicon       # LiveSession replaces it by one for the current screen
        self.echo = isinstance(source, str) and source.startswith("mic")     # the microphone also hears our own voice
        self._p: subprocess.Popen[bytes] | None = None
        self._part: Heard | None = None         # what was said so far, while the speaker may go on
        self._later: Utterance | None = None    # goes to the inbox when it is clear that nothing follows
        self._over = False                      # we were talking ourselves during this utterance

    def _cmd(self) -> list[str]:
        common = ["-ac", "1", "-ar", str(RATE), "-f", "s16le", "-loglevel", "error", "-"]
        if self.source.startswith("mic"):
            dev = self.source.split(":", 1)[1] if ":" in self.source else "default"
            return ["ffmpeg", "-f", "avfoundation", "-i", f":{dev}", *common]
        return ["ffmpeg", "-i", os.path.expanduser(self.source), *common]

    def _frames(self) -> Iterator[bytes]:
        if not isinstance(self.source, str):
            yield from self.source
            return
        self._p = subprocess.Popen(self._cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert self._p.stdout is not None
        if self.echo:
            while len(frame := self._p.stdout.read(FRAME * 2)) == FRAME * 2:
                yield frame
            return
        pcm = self._p.stdout.read() + bytes(RATE * 2)          # a file: play it at the speed of speech
        t0 = time.monotonic()
        for i in range(0, len(pcm) - FRAME * 2 + 1, FRAME * 2):
            time.sleep(max(0.0, t0 + (i / 2 + FRAME) / RATE - time.monotonic()))
            yield pcm[i:i + FRAME * 2]

    def run(self) -> None:
        try:
            self._listen()
        except OSError as e:
            self.log(f"!! 无法启动录音：{e}")
        except HelperError as e:
            self.log(f"!! 语音识别中断：{e}")
        err = self._p.stderr.read().decode("utf-8", "replace").strip() if self._p is not None and self._p.stderr else ""
        if err and self.echo:
            self.log("!! 录音结束：" + err[:200])
        self._settle()
        self.finished.set()

    def _listen(self) -> None:
        ep = Endpointer()
        for frame in self._frames():
            own = self.echo and self.speaker is not None and self.speaker.busy()
            kind, audio = ep.feed(frame)
            if kind == "start":
                self._over = own
                if self._part is None:
                    self._pcm = []
                self.stt.begin(self.lexicon().words)
            self._over = self._over or (own and kind != "idle")
            if kind in ("start", "audio", "pause"):
                self.stt.feed(audio)
                self._pcm.append(audio)
            if kind == "drop":
                self.stt.cancel()
            elif kind == "pause":
                t_said = time.time() - ep.silent * FRAME_MS / 1000        # before the recogniser takes its time
                self._said(self.stt.finish(), t_said)
            elif kind == "idle" and self._part is not None and ep.silent * FRAME_MS >= HOLD_MS:
                self._settle()

    def _said(self, heard: Heard, t_said: float) -> None:
        lex = self.lexicon()
        if self._over:                            # mixed with our own voice: only "stop" is reliable enough
            cmd = lex.command(heard)
            if cmd is None or not is_stop(cmd[0]) or cmd[0] in (self.speaker.text if self.speaker else ""):
                return
            if self.speaker is not None:
                self.speaker.stop()
        if self._part is not None:
            heard = self._part + heard
        cmd = lex.command(heard)
        text = cmd[0] if cmd else lex.sentence(heard)
        if not text:
            return self._settle()
        pcm, better = b"".join(self._pcm), ""
        if self.second is not None and up_or_down(text):
            better = self._again(pcm)               # the fast recognisers sometimes swap 上 and 下: worth 0.3 s
            if better and up_or_down(better) != up_or_down(text):
                cmd = lex.command(Heard(better))
                text = cmd[0] if cmd else better
        alt = next((t for t in heard.texts if t != text), "") if cmd is None else ""
        u = Utterance(text, "voice", t_said, alt=alt, better=better, whole=self._part is not None)
        if self.second is not None and cmd is None and not better:
            u.again = partial(self._again, pcm)
        self.log(f"🎤 {text}   （{heard.speech or heard.dictation}，说完后 {u.t_ready - t_said:.2f}s）")
        self._later = None
        if cmd is not None and cmd[1]:
            self._part = None
            self._put(u)
            self.inbox.open = False
        elif cmd is not None or len(text) <= 2:
            self._part, self._later = heard, u
        else:
            self._part, u.more = heard, True
            self.inbox.open = True
            self._put(u)

    def _settle(self) -> None:
        """Nothing more came."""
        if self._later is not None:
            self._later.t_ready = time.time()
            self._put(self._later)
        self._part = self._later = None
        self.inbox.open = False

    def _again(self, pcm: bytes) -> str:
        assert self.second is not None
        try:
            return self.second(pcm)
        except (OSError, http.client.HTTPException, subprocess.SubprocessError) as e:
            self.log(f"!! 第二识别引擎出错：{e}")
            return ""

    def _put(self, u: Utterance) -> None:
        self.inbox.put(u)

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
        self.off = False                # the user clicked "Stop Sharing": only look when asked to do something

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
        if not self.off:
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
class NoFace:
    """What a user interface is told (helper/panel.py). In the terminal the log lines are enough."""

    def heard(self, text: str) -> None: ...
    def acting(self, a: Any, obs: Any, at: tuple[float, float] | None) -> None: ...
    def asked(self, question: str) -> None: ...
    def result(self, status: str, text: str) -> None: ...


class TimedEnv:
    """Wraps the desktop: timestamps the first action after an instruction, and serves a pre-captured observation
    to the first observe() of a task."""

    def __init__(self, env: Any):
        self.env = env
        self.first_action_at: float | None = None
        self.primed: Any = None
        self.last: Any = None           # the newest observation, whoever made it
        self.ui: Any = NoFace()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.env, name)

    def observe(self, step: int) -> Any:
        if self.primed is not None:
            obs, self.primed = self.primed, None
            obs.step = step
            return obs
        self.last = self.env.observe(step)
        return self.last

    def act(self, a: Any, obs: Any, caps: Any) -> dict[str, Any]:
        where = getattr(self.env, "where", None)
        self.ui.acting(a, obs, where(a, obs, caps) if where is not None else None)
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
                 local: Any = None, ui: Any = None):
        self.ui = ui or NoFace()
        self.attentive: Callable[[], bool] = lambda: True       # is somebody there? else the screen is left alone
        self.brain, self.caps, self.make_cfg, self.inbox, self.speaker = brain, caps, make_cfg, inbox, speaker
        self.env = TimedEnv(desk)
        self.env.ui = self.ui
        self.fast_path, self.log = fast_path, log
        self.sources = sources or []
        self.idle_exit_s = idle_exit_s
        self.records: list[TurnRecord] = []
        self.local = local                   # local.LocalModel, or None
        self.watcher = ScreenWatcher(desk, on_look=self._show_local) if watch else None
        self.memory: list[str] = []          # short summaries of finished tasks, carried into the next task
        self.reused = 0                      # commands served from the watcher's pre-captured observation
        self.names = local.names if local is not None else Names()
        self._lex: Lexicon | None = None
        self.paused: tuple[str, str] | None = None      # a task handed to the user, and why: "继续" takes it up again
        self.hands: Any = None               # native.UserInput
        inbox.on_ask = self._show_question
        for src in self.sources:
            if isinstance(src, VoiceInput):
                src.lexicon = self.lexicon

    def _show_question(self, question: str) -> None:
        self.ui.asked(question)
        if question:
            self.log("？ " + question + "（说或输入“确定”“取消”，或直接回答）")
            self.speaker.say(question)

    def lexicon(self) -> Lexicon:
        """What can be said on the current screen."""
        obs, lex = self.env.last, self._lex
        if lex is None or lex.obs is not obs:
            lex = self._lex = Lexicon(obs, self.names)
        return lex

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
        idle_since = time.time()
        while True:
            if self.watcher is not None:
                if self.attentive():
                    self.watcher.resume()
                elif self.watcher.active.is_set():
                    self.watcher.pause()
                    if (eyes := getattr(self.env.env, "eyes", None)) is not None and eyes.watching:
                        eyes.unwatch()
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
            if is_stop(text) and not names_a_button(text, self._screen_now()):
                self.records.append(TurnRecord(text, u.source, "stop", "idle", None, 0.0))
                self.ui.result("stop", "")
                continue
            self.ui.heard(text)
            self.env.first_action_at = None
            t0 = u.t_said
            cached = self.watcher.pause() if self.watcher is not None else None
            if (eyes := getattr(self.env.env, "eyes", None)) is not None and eyes.user_stopped:
                eyes.allow_again()                  # a new request is a new permission, for this request
                if self.watcher is not None:
                    self.watcher.off = True
            try:
                obs = cached if cached is not None else self.env.observe(0)
            except Exception as e:                  # e.g. the window cannot be captured: say so, keep the session
                self.log(f"!! 看不到屏幕：{e}")
                self.speaker.say("我看不到要操作的窗口。")
                self.ui.result("error", "我看不到要操作的窗口。" + str(e)[:120])
                self.records.append(TurnRecord(text, u.source, "model", "error", None, time.time() - t0, str(e)))
                continue
            again, self.paused = self.paused, None
            waived = ""
            if again is not None and text in CONTINUE:              # the user has dealt with it, or sees no problem
                text, waived = again
            acts, path = (_as_said(quick_action(text, obs)), "fast") if self.fast_path else (None, "fast")
            careful = getattr(self.make_cfg(text), "confirm_all", False)
            if obs.system_prompt:                   # permission dialogs are the user's own; the agent loop says so
                acts = None
            elif not acts and not careful:
                acts, path = self._ask_local(text, obs), "local"
                if acts and u.more and self.inbox.wait_settled():
                    self.log("    （话还没说完，按完整的一句重新判断）")
                    continue
                if acts and self.inbox.stopped():
                    continue
            if acts and path == "fast":
                acts, no = self._ask_first(acts, obs, text, careful)
                if no:
                    self.records.append(TurnRecord(text, u.source, path, "interrupted", None, time.time() - t0, no))
                    self.ui.result("interrupted", no)
                    self.log("    " + no)
                    continue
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
                    self.ui.result("done", "")
                    idle_since = time.time()
                    continue
            if self.brain is None:
                self.ui.result("fail", "这件事要用云端模型，还没有设置。从菜单栏图标的“换模型”里接一个。")
                self.records.append(TurnRecord(text, u.source, "model", "error", None, time.time() - t0, "没有模型"))
                continue
            task = text if not self.memory else (text + "\n（此前在本次会话里：" + " ".join(self.memory[-3:]) + "）")
            if hint := u.hint():
                task += "\n" + hint
            if cached is not None:
                self.env.primed = cached        # the model's first look reuses the frame we already have
                self.reused += 1
            cfg = self.make_cfg(task)
            agent = Agent(self.brain, self.env, self.caps, cfg, log=self.log)
            agent.waived = waived
            agent.inbox, agent.ask, agent.hands = self.inbox, self.inbox.ask, self.hands
            if self.fast_path:
                agent.quick = self._quick
            res = agent.run()
            rec = TurnRecord(text, u.source, "model", res.status, _since(self.env.first_action_at, t0),
                             time.time() - t0, res.summary)
            self.records.append(rec)
            if res.status == "needs_user":
                self.paused = (text, res.summary)
            if res.summary:
                self.memory.append(f"任务「{text[:30]}」{res.status}：{res.summary[:80]}")
            spoken = {"done": res.summary, "fail": "没能完成：" + res.summary,
                      "needs_user": res.summary, "interrupted": "好的，停下了。"}.get(res.status, "")
            if self.inbox.exit_requested:      # "退出" said while the task was running
                self.records.append(TurnRecord("退出", self.inbox.log[-1].source, "exit", "exit",
                                               None, 0.0))
                break
            self.speaker.say(_short(spoken))
            self.ui.result(res.status, spoken or {"error": "模型服务出错：" + res.summary[:160]}.get(
                res.status, "没能完成：" + res.summary[:200]))
            idle_since = time.time()
        return self.records

    def _screen_now(self) -> Any:
        """The controls we know of, unless the user has just interrupted our own voice: then "停" is about that."""
        return None if self.speaker.interrupted else self.env.last

    def _ask_first(self, acts: list[Any], obs: Any, text: str, careful: bool) -> tuple[list[Any] | None, str]:
        """The rules for what needs a yes also hold for a button the user names: it may do more than they think, and it
        may have been misheard. Returns the actions as agreed, or why they are not done."""
        out = []
        for a in acts:
            v = judge(a, obs, self.caps or Capabilities(), text)
            if v.level == "deny":
                return None, v.why.split("请调用")[0].rstrip("，。 ") + "。"
            named = a.kind == "key" and not careful         # "按回车": there is nothing to misunderstand
            if (v.level == "ask" and not named) or careful:
                why = v.why or "要执行：" + text
                answer = self.inbox.ask(why + "，可以吗？")
                yes = yes_or_no(answer) if answer is not None else None
                if not yes:
                    if answer is not None and yes is None:
                        self.inbox.say(answer)              # they want something else: that comes next
                    return None, "没有执行：" + ("你没有同意。" if answer is not None else "没有得到回答。")
                a = replace(a, cleared=(*a.cleared, why))
            out.append(a)
        return out, ""

    def _show_local(self, obs: Any) -> None:
        self.names.own(obs.pid)                 # read the app's translation tables before they are needed
        self.env.last = obs
        self.lexicon()
        if self.local is not None:
            self.local.offer(obs.frame)

    def _ask_local(self, text: str, obs: Any) -> list[Any] | None:
        """Let the on-device model decide, when it is sure. None: the cloud model takes over."""
        if self.local is None or detect_blocker(obs):
            return None
        d = self.local.decide(text, obs)
        a = d.action()
        if a is not None and judge(a, obs, self.caps or Capabilities(), text).level != "ok":
            a, d.why = None, "要先问你"
        if a is None:
            self.log(f"◎ 交给云端模型（{d.why}，{d.ms:.0f} ms）")
            return None
        how = {"name": "按名字", "position": "按位置", "look": "看图"}.get(d.how, d.how)
        self.log(f"◎ 本地判断：{d.element.label or d.element.value}（{how}，{d.ms:.0f} ms）")
        return [a]

    def _quick(self, text: str, obs: Any) -> str | None:
        """Run a simple interjected command right away (mid-task). Returns what was done, or None."""
        acts = _as_said(quick_action(text, obs))
        if not acts or obs.system_prompt:
            return None
        careful = getattr(self.make_cfg(text), "confirm_all", False)
        if careful or any(a.kind != "key" and judge(a, obs, self.caps or Capabilities(), text).level != "ok" for a in acts):
            return None                         # the agent that is working takes it up, and asks
        lines = []
        for a in acts:
            r = self.env.act(a, obs, self.caps)
            lines.append(f"{a.describe()} → {'成功' if r.get('ok') else '失败：' + str(r.get('error'))}")
            self.log(f"⚡ {lines[-1]}（{r.get('target', '')}）")
            if not r.get("ok"):
                break
        return "；".join(lines)


CONTINUE = {"继续", "继续做", "接着做", "继续吧", "接着来", "continue", "go on"}


def _as_said(acts: list[Any] | None) -> list[Any] | None:
    """Key presses the user has asked for by name need no further question, whatever has the focus."""
    return [replace(a, cleared=("*",)) if a.kind == "key" else a for a in acts] if acts else acts


def _since(t: float | None, t0: float) -> float | None:
    return None if t is None else round(t - t0, 2)


def _short(s: str, n: int = 60) -> str:
    s = s.replace("\n", " ").strip()
    for stop in ("。", "；", ". "):
        i = s.find(stop)
        if 0 < i < n:
            return s[:i + 1]
    return s[:n]

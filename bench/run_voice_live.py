"""The whole chain with synthetic speech: voice -> rules / on-device model / cloud model -> press, on a Calculator of
our own that stays behind the user's windows. Prints the time from the last sound to the press.

    python bench/run_voice_live.py --provider deepseek --model deepseek-flash [--no-cloud]
"""
from __future__ import annotations

import argparse
import contextlib
import os
import signal
import sys
import tempfile
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "src"), HERE]

from run_tasks import OneWindow, start
from run_voice import make, speech_end

from skydive_lite.agent import RunConfig
from skydive_lite.cli import add_model_args, get_caps, launch_local, launch_stt, make_client
from skydive_lite.desktop import CuaDriver, Desktop, screen_locked
from skydive_lite.helper import Eyes
from skydive_lite.live import FRAME, RATE, Inbox, LiveSession, Speaker, VoiceInput

# (what is said, by which voice, buttons that must be pressed)
SAID = [
    ("点七", "T", ["7"]), ("点加号", "M", ["Add"]), ("点八", "T", ["8"]), ("点等号", "M", ["Equals"]),
    ("点清除", "T", ["All Clear"]),
    ("帮我按一下那个九", "M", ["9"]), ("右下角那个等于", "T", ["Equals"]), ("数字五按一下", "M", ["5"]),
    ("把刚才的全部清掉", "T", ["Clear"]), ("最下面一排中间那个零", "M", ["0"]),
]
CLOUD = [("算一下十二乘以三", "T", ["1", "2", "Multiply", "3", "Equals"])]


class Conversation:
    """Says one thing, waits (in silence) until it has been dealt with, says the next."""

    def __init__(self, clips: list[bytes], done):
        self.clips, self.done, self.ends = clips, done, []
        self.next = time.time()

    def _play(self, pcm: bytes):
        for i in range(0, len(pcm) - FRAME * 2 + 1, FRAME * 2):
            self.next += FRAME / RATE
            time.sleep(max(0.0, self.next - time.time()))
            yield pcm[i:i + FRAME * 2]

    def __iter__(self):
        quiet = bytes(FRAME * 2 * 10)
        self.next = time.time()
        for _ in range(8):                          # the session looks at the window first
            yield from self._play(quiet)
        for k, pcm in enumerate(self.clips):
            self.ends.append(self.next + speech_end(pcm))
            yield from self._play(pcm)
            limit = time.time() + 45
            while self.done() <= k and time.time() < limit:
                yield from self._play(quiet)
            for _ in range(4):
                yield from self._play(quiet)


class Timed(OneWindow):
    def __init__(self, desk, pid):
        super().__init__(desk, pid)
        self.log: list[tuple[float, str]] = []

    def act(self, a, obs, caps):
        n = len(self.pressed)
        r = super().act(a, obs, caps)
        self.log += [(time.time(), x) for x in self.pressed[n:]]
        return r


def path_of(recs, k: int) -> str:
    return recs[k].path if k < len(recs) else "?"


def main() -> None:
    ap = argparse.ArgumentParser()
    add_model_args(ap)
    ap.add_argument("--no-cloud", action="store_true")
    ap.add_argument("--stt", default="auto")
    ap.add_argument("--whisper-model")
    a = ap.parse_args()
    a.reprobe, a.no_local, a.voice = False, False, "bench"
    if screen_locked():
        raise SystemExit("屏幕已锁定")
    client, prof = make_client(a)
    caps = get_caps(client, a, prof, 1280, 720)
    said = SAID + ([] if a.no_cloud else CLOUD)
    eyes, local, stt, second, pid = Eyes.launch(), None, None, None, 0
    c = CuaDriver()
    c.start()
    desk = Desktop(c, eyes=eyes)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            clips = []
            for i, (text, voice, _) in enumerate(said):
                make(path := f"{tmp}/{i}.wav", text, voice)
                with wave.open(path) as w:
                    clips.append(w.readframes(w.getnframes()))
            local = launch_local(a)
            stt, second = launch_stt(a)
            pid, _ = start({"app": "Calculator"}, tmp)
            env, inbox = Timed(desk, pid), Inbox()
            deadline = time.time() + 40
            while local is not None and not local.ready and time.time() < deadline:
                time.sleep(0.2)
            talk = Conversation(clips, lambda: len(sess.records))
            v = VoiceInput(inbox, stt, talk, second=second)
            sess = LiveSession(client, env, caps, lambda t: RunConfig(task=t, max_steps=12, use_tools=caps.tools), inbox,
                               Speaker(enabled=False), sources=[v], local=local)
            v.start()
            recs = sess.run()
            print("\n说的话 | 谁处理 | 话音落下→按下 | 按了什么")
            good = 0
            for k, ((text, _, want), end) in enumerate(zip(said, talk.ends, strict=False)):
                until = talk.ends[k + 1] if k + 1 < len(talk.ends) else 1e12
                got = [(t, x) for t, x in env.log if end - 1 < t < until]
                names = [x for _, x in got]
                ok = names == want or (path_of(recs, k) == "model" and names[1:] == want and "Clear" in names[0]) or (want == ["Clear"] and got and "Clear" in got[0][1])
                good += ok
                print(f"{'✓' if ok else '✗'} {text} | {path_of(recs, k)} | {f'{got[0][0] - end:.2f} s' if got else '-'} | {[x for _, x in got]}")
            print(f"{good}/{len(said)}")
        finally:
            if pid:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGTERM)
            for e in (stt, second, local):
                if e is not None:
                    e.close()
            desk.close()
            c.stop()


if __name__ == "__main__":
    main()

"""Client for the resident Swift helper (eyes.swift): window video stream, accessibility tree, background press.

Optional: `Eyes.launch()` returns None (with a reason in `Eyes.why`) when there is no Swift compiler, the build
fails or macOS permissions are missing, and desktop.py then keeps using cua-driver plus in-process screenshots.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

SOURCE = os.path.join(os.path.dirname(__file__), "eyes.swift")
BIN_DIR = os.path.expanduser("~/.cache/skydive-lite/bin")
THUMB = 160 * 100
CHANGED = 2                 # thumbnail pixels that count as "the picture changed" (one calculator digit is 4+)
BIG_CHANGE = THUMB // 200   # spinners and carousels stay below this


class HelperError(RuntimeError):
    pass


@contextlib.contextmanager
def my_turn(patience: float = 3.0) -> Iterator[None]:
    """One stream start at a time, across all our programs (menu bar app, MCP server, ...): when two start in the same
    moment, the capture service of macOS hangs for five seconds and then claims that there is no permission."""
    os.makedirs(BIN_DIR, exist_ok=True)
    with open(os.path.join(BIN_DIR, "stream.lock"), "w") as f:
        end = time.monotonic() + patience
        while time.monotonic() < end:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.02)
        yield                                   # closing the file gives the turn to the next one


@dataclass
class Picture:
    """One frame pulled from the stream."""
    jpeg: bytes
    thumb: bytes
    gen: int
    seq: int
    t: float        # time.monotonic() when the frame reached the helper


def binary(source: str = SOURCE) -> str:
    stem = os.path.splitext(os.path.basename(source))[0]
    return os.path.join(BIN_DIR, f"{stem}-" + hashlib.sha256(open(source, "rb").read()).hexdigest()[:12])


def compiled() -> bool:
    return os.access(binary(), os.X_OK)


def build(source: str = SOURCE) -> str:
    """Path of the compiled helper; compiles it on first use or after the source changed."""
    path = binary(source)
    stem = os.path.basename(path).partition("-")[0]
    if os.access(path, os.X_OK):
        return path
    if not shutil.which("swiftc"):
        raise HelperError("没有 Swift 编译器（运行 xcode-select --install 可以装上）")
    os.makedirs(BIN_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BIN_DIR) as td:
        tmp = os.path.join(td, stem)
        try:
            p = subprocess.run(["swiftc", "-O", "-swift-version", "5", source, "-o", tmp], capture_output=True, text=True,
                               timeout=180)
        except subprocess.TimeoutExpired:
            raise HelperError("编译超时") from None
        if p.returncode != 0:
            err = next((ln for ln in p.stderr.splitlines() if "error:" in ln), p.stderr[-200:])
            raise HelperError("编译失败：" + err[:300])
        os.replace(tmp, path)
    for old in os.listdir(BIN_DIR):          # binaries of earlier source versions
        if old.startswith(stem + "-") and old != os.path.basename(path):
            with contextlib.suppress(OSError):
                os.remove(os.path.join(BIN_DIR, old))
    return path


class Eyes:
    why = ""                # reason the last launch() returned None

    def __init__(self, argv: list[str]):
        self._p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._id = 0
        self._wlock = threading.Lock()
        self._cv = threading.Condition()
        self._replies: dict[int, Any] = {}
        self._waiting: set[int] = set()
        self.alive = True
        self.gen = 0                    # current watch; frames of earlier watches are ignored
        self.watching: tuple[Any, ...] | None = None
        self.size = (0, 0)
        self.seq = self.frame_gen = 0
        self.frame_at = 0.0             # last frame of any kind (monotonic seconds)
        self.changed_at = 0.0           # last frame that looked different
        self.big_change_at = 0.0        # last frame where a large part changed
        self.can_press = self.can_see = self.user_stopped = False
        self.events = 0                 # bumped on visible change, app switch or stream loss
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()
        hello = self._wait(0, 5.0)
        self.can_press, self.can_see = bool(hello.get("ax")), bool(hello.get("screen"))

    @classmethod
    def launch(cls) -> Eyes | None:
        cls.why = ""
        eyes = None
        try:
            eyes = cls([build()])
            if eyes.can_press or eyes.can_see:
                return eyes
            cls.why = "终端没有“辅助功能”和“屏幕录制”权限"
        except (HelperError, OSError) as e:
            cls.why = str(e)
        if eyes is not None:
            eyes.close()
        return None

    # ---------------------------------------------------------------- pipe
    def _read(self) -> None:
        out = self._p.stdout
        assert out is not None
        while True:
            head = out.read(5)
            if len(head) < 5:
                break
            kind, n = head[:1], struct.unpack("<I", head[1:])[0]
            data = out.read(n)
            if len(data) < n:
                break
            with self._cv:
                if kind == b"T":
                    self._on_frame(data)
                elif kind == b"I":
                    rid, gen, seq, t, _ = struct.unpack_from("<IIIQI", data)
                    self._store(rid, Picture(data[24 + THUMB:], data[24:24 + THUMB], gen, seq, t / 1e9))
                else:
                    m = json.loads(data)
                    if "event" in m:
                        self.events += 1
                        if m["event"] == "stream_stopped":
                            self.watching = None
                            if m.get("by_user"):         # "Stop Sharing" in the menu bar: do not start again
                                self.can_see, self.user_stopped = False, True
                    else:
                        self._store(m["id"], m)
                self._cv.notify_all()
        with self._cv:
            self.alive = False
            self.watching = None
            self._cv.notify_all()

    def _store(self, rid: int, value: Any) -> None:
        if rid == 0 or rid in self._waiting:         # drop replies nobody waits for any more
            self._replies[rid] = value

    def _on_frame(self, data: bytes) -> None:
        gen, seq, t, delta = struct.unpack_from("<IIQI", data)
        if gen < self.gen:
            return
        self.seq, self.frame_gen, self.frame_at = seq, gen, t / 1e9
        if delta >= CHANGED:
            self.changed_at = t / 1e9
            self.events += 1
        if delta >= BIG_CHANGE:
            self.big_change_at = t / 1e9

    def _wait(self, rid: int, timeout: float) -> Any:
        end = time.monotonic() + timeout
        with self._cv:
            while rid not in self._replies:
                left = end - time.monotonic()
                if not self.alive or left <= 0:
                    self._waiting.discard(rid)
                    raise HelperError("常驻程序已退出" if not self.alive else "常驻程序没有响应")
                self._cv.wait(left)
            self._waiting.discard(rid)
            return self._replies.pop(rid)

    def call(self, op: str, timeout: float = 5.0, **args: Any) -> Any:
        with self._wlock:
            self._id += 1
            rid = self._id
            with self._cv:
                self._waiting.add(rid)
            try:
                assert self._p.stdin is not None
                self._p.stdin.write(json.dumps({"id": rid, "op": op, **args}).encode() + b"\n")
                self._p.stdin.flush()
            except (OSError, ValueError):
                self.alive = False
                raise HelperError("常驻程序已退出") from None
        return self._wait(rid, timeout)

    def close(self) -> None:
        self.alive = False
        with contextlib.suppress(OSError):
            if self._p.stdin is not None:
                self._p.stdin.close()               # the helper exits on end of input
        try:
            self._p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._p.kill()

    # ---------------------------------------------------------------- operations
    def elements(self, pid: int, window: int, clip: dict[str, float] | None = None) -> dict[str, Any]:
        """Accessibility elements of a window, in the same shape cua-driver's get_window_state returns."""
        c = [float(clip[k]) for k in ("x", "y", "width", "height")] if clip else None
        r = self.call("list", pid=pid, window=window, **({"clip": c} if c else {}))
        if not r.get("ok"):
            raise HelperError(r.get("error", "list failed"))
        return r

    def text(self) -> list[dict[str, Any]]:
        """Text recognised in the latest frame: [{text, box: [x, y, w, h] in frame pixels}]."""
        r = self.call("text", timeout=4.0)
        if not r.get("ok"):
            raise HelperError(str(r.get("error")))
        return r["lines"]

    def allow_again(self) -> None:
        """The user has asked for something new after "Stop Sharing"."""
        self.can_see, self.user_stopped = True, False

    def name(self, token: str) -> str:
        """What a listed control is called right now."""
        return self.call("name", timeout=0.5, token=token).get("name", "")

    def secret_focus(self) -> bool:
        """Is the cursor in a password field?"""
        return bool(self.call("focus", timeout=0.5).get("secure"))

    def focused(self) -> dict[str, Any]:
        """The control with the keyboard focus: role, name, and "default", the button Return would press."""
        return self.call("focus", timeout=0.5)

    def at(self, x: float, y: float, pid: int = 0) -> tuple[str, str]:
        """(role, name) of the control at this point of the screen right now; pid: only within this app."""
        r = self.call("at", timeout=0.7, x=float(x), y=float(y), pid=pid)
        return r.get("role", ""), r.get("name", "")

    def menu(self, pid: int, path: list[str]) -> dict[str, Any]:
        """Choose an item of an app's menu bar. result: done | unsure | disabled | unsupported | missing (then "items"
        is what there is at level "at")."""
        return self.call("menu", timeout=6.0, pid=pid, path=path)

    def press(self, token: str) -> str:
        """done | unsure (delivered, no answer) | gone (control disappeared) | unsupported (nothing happened)."""
        return self.call("press", token=token)["result"]

    def watch(self, windows: list[int], rect: tuple[float, float, float, float], fps: int = 30
              ) -> tuple[int, int]:
        """Stream these windows (and nothing that covers them); returns the frame size in pixels.
        No-op when already watching exactly this."""
        key = (tuple(windows), rect)
        if self.watching == key:
            return self.size
        with my_turn():
            r = self.call("watch", timeout=6.0, windows=windows, rect=[float(v) for v in rect], fps=fps)
        if not r.get("ok"):
            self.watching = None
            raise HelperError(r.get("error", "watch failed"))
        with self._cv:
            self.gen, self.watching, self.size = r["gen"], key, (r["w"], r["h"])
        return self.size

    def first_frame(self, timeout: float) -> None:
        """Wait until the current watch has delivered a frame."""
        end = time.monotonic() + timeout
        with self._cv:
            while self.frame_gen < self.gen:
                left = end - time.monotonic()
                if left <= 0 or not self.alive or self.watching is None:
                    raise HelperError("没有收到画面")
                self._cv.wait(left)

    def wait_change(self, since: float, timeout: float) -> bool:
        """Block until the picture has changed after monotonic time `since`; False on timeout."""
        end = time.monotonic() + timeout
        with self._cv:
            while self.changed_at < since:
                left = end - time.monotonic()
                if left <= 0 or not self.alive:
                    return False
                self._cv.wait(left)
            return True

    def unwatch(self) -> None:
        self.watching = None
        with contextlib.suppress(HelperError):
            self.call("unwatch")

    def grab(self, out: tuple[int, int] | None = None, crop: tuple[int, int, int, int] | None = None,
             timeout: float = 1.0) -> Picture:
        """Latest frame of the current watch as JPEG; waits for the first one after watch()."""
        end = time.monotonic() + timeout
        args: dict[str, Any] = {}
        if out:
            args["out"] = list(out)
        if crop:
            args["crop"] = [float(v) for v in crop]
        while True:
            r = self.call("grab", **args)
            if isinstance(r, Picture) and r.gen >= self.gen:
                return r
            if time.monotonic() > end or self.watching is None:
                raise HelperError("没有收到画面")
            time.sleep(0.004)

    def wait_quiet(self, quiet: float, budget: float, big_only: bool = False) -> bool:
        """Block until the picture has been still for `quiet` seconds. False if it kept changing for `budget`."""
        end = time.monotonic() + budget
        while True:
            now = time.monotonic()
            left = (self.big_change_at if big_only else self.changed_at) + quiet - now
            if left <= 0 or not self.alive:
                return True
            if now >= end:
                return False
            time.sleep(min(left, end - now, 0.05))

    def wait_event(self, since: int, timeout: float) -> int:
        """Block until something visible happened after event number `since` (or timeout). Returns the new number."""
        end = time.monotonic() + timeout
        with self._cv:
            while self.events == since and self.alive and (left := end - time.monotonic()) > 0:
                self._cv.wait(left)
            return self.events

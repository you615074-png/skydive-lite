"""Client for ears.swift: the speech recognisers built into macOS 26+, on device.

`Ears.launch()` returns None (reason in `Ears.why`) when the system, the compiler or the Chinese language pack is
missing; live.py then uses whisper.cpp.
"""
from __future__ import annotations

import contextlib
import json
import os
import struct
import subprocess
import threading
import time

from ..hear import Heard
from . import HelperError, binary, build

SOURCE = os.path.join(os.path.dirname(__file__), "ears.swift")


class Ears:
    why = ""
    name = "macOS 自带识别"

    def __init__(self, argv: list[str]):
        self._p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._id = 0
        self._cv = threading.Condition()
        self._replies: dict[int, dict] = {}
        self.alive = True
        threading.Thread(target=self._read, daemon=True).start()
        hello = self._wait(0, 30.0)
        if not hello.get("ok"):
            raise HelperError(hello.get("error", "启动失败"))
        self.engines: list[str] = hello["engines"]

    @classmethod
    def launch(cls, locale: str = "zh_CN") -> Ears | None:
        cls.why = ""
        try:
            argv = [build(SOURCE), locale]
        except (HelperError, OSError) as e:
            cls.why = str(e)
            return None
        ears = cls.__new__(cls)
        try:
            ears.__init__(argv)
            return ears
        except (HelperError, OSError) as e:
            cls.why = str(e)
            ears.close()
            return None

    @staticmethod
    def compiled() -> bool:
        return os.access(binary(SOURCE), os.X_OK)

    # ---------------------------------------------------------------- pipe
    def _read(self) -> None:
        assert self._p.stdout is not None
        for line in self._p.stdout:
            with contextlib.suppress(ValueError), self._cv:
                m = json.loads(line)
                self._replies[m["id"]] = m
                self._cv.notify_all()
        with self._cv:
            self.alive = False
            self._cv.notify_all()

    def _wait(self, rid: int, timeout: float) -> dict:
        end = time.monotonic() + timeout
        with self._cv:
            while rid not in self._replies:
                left = end - time.monotonic()
                if not self.alive or left <= 0:
                    raise HelperError("听写程序已退出" if not self.alive else "听写程序没有响应")
                self._cv.wait(left)
            m = self._replies.pop(rid)
            for old in [k for k in self._replies if k < rid]:       # answers nobody waited for
                del self._replies[old]
            return m

    def _send(self, kind: bytes, payload: bytes = b"") -> None:
        try:
            assert self._p.stdin is not None
            self._p.stdin.write(kind + struct.pack("<I", len(payload)) + payload)
            self._p.stdin.flush()
        except (OSError, ValueError):
            self.alive = False
            raise HelperError("听写程序已退出") from None

    def close(self) -> None:
        self.alive = False
        p = getattr(self, "_p", None)
        if p is None:
            return
        with contextlib.suppress(OSError):
            if p.stdin is not None:
                p.stdin.close()                 # the helper exits on end of input
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()

    # ---------------------------------------------------------------- one utterance at a time
    def begin(self, words: list[str]) -> None:
        self._id += 1
        self._send(b"S", json.dumps({"id": self._id, "words": words}).encode())

    def feed(self, pcm: bytes) -> None:
        self._send(b"A", pcm)

    def finish(self) -> Heard:
        self._send(b"E")
        m = self._wait(self._id, 5.0)
        return Heard.from_segments(m.get("speech") or [], m.get("dictation") or [])

    def cancel(self) -> None:
        self._send(b"X")

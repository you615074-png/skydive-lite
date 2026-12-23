"""Client for panel.swift: the capsule, the menu bar icon, the second pointer and the yes/no question.

Implements what LiveSession and Desktop expect of a user interface (`live.NoFace`) and turns what the user does there
into utterances.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from .. import native
from ..types import Action, Observation
from . import HelperError, binary, build

SOURCE = os.path.join(os.path.dirname(__file__), "panel.swift")
KEYS = {"return": "回车", "escape": "Esc", "space": "空格", "tab": "Tab", "delete": "退格", "up": "↑", "down": "↓", "left": "←",
        "right": "→"}


def plain(a: Action, obs: Observation) -> str:
    """An action in everyday words."""
    e = obs.element(a.target.element) if a.target is not None and a.target.is_element else None    # type: ignore[arg-type]
    name = f"“{(e.label or e.value or '')[:30]}”" if e is not None and (e.label or e.value) else "这里"
    k = a.kind
    if k in ("click", "double_click", "right_click"):
        return {"click": "点", "double_click": "双击", "right_click": "右键点"}[k] + name
    if k == "type":
        return "输入“" + (a.text or "")[:40] + "”" + ("，回车" if a.submit else "")
    if k == "key":
        return "按 " + KEYS.get((a.text or "").lower(), a.text or "")
    if k == "scroll":
        return "往" + {"up": "上", "down": "下", "left": "左", "right": "右"}.get(a.direction or "", "下") + "翻"
    if k == "drag":
        return "拖动" + name
    if k == "open_app":
        return f"打开 {a.text}"
    if k == "point":
        return "指给你看：" + (a.text or name)
    if k == "ask_user":
        return "问你一个问题"
    return "等画面加载" if k == "wait" else k


class Panel:
    why = ""

    def __init__(self, argv: list[str]):
        self._p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.closed = threading.Event()
        self.finished = self.closed             # an input source of the session: over when the panel is gone
        self.on_event: Callable[[dict[str, Any]], None] = self.events.put
        self.open = False                       # is the capsule on screen?
        self.frame = (0.0, 0.0, 0.0, 0.0)       # and where (points, from the top left)
        self._aside = threading.Event()
        native.OURS.add(self._p.pid)            # its windows are never captured, clicked or taken for an app
        hello: queue.Queue[dict[str, Any]] = queue.Queue()
        self._hello = hello.put
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.hello = hello.get(timeout=20)
        except queue.Empty:
            raise HelperError("界面程序没有响应") from None

    @classmethod
    def launch(cls, hotkey: tuple[str, int, int] | None = ("⌃⇧空格", 0x1200, 49)) -> Panel | None:
        """Without a hot key there is no menu bar icon either: only the pointer and questions."""
        cls.why = ""
        panel = None
        try:
            argv = [build(SOURCE), *map(str, hotkey or ("",))]
            panel = cls.__new__(cls)
            panel.__init__(argv)
            return panel
        except (HelperError, OSError) as e:
            cls.why = str(e)
            if panel is not None and hasattr(panel, "_p"):
                panel.close()
            return None

    @staticmethod
    def compiled() -> bool:
        return os.access(binary(SOURCE), os.X_OK)

    def _read(self) -> None:
        assert self._p.stdout is not None
        for line in self._p.stdout:
            with contextlib.suppress(ValueError):
                m = json.loads(line)
                if "hello" in m:
                    self._hello(m)
                elif "open" in m:
                    self.open = bool(m["open"])
                    self.frame = tuple(m.get("frame", self.frame))
                elif "aside" in m:
                    self._aside.set()
                else:
                    self.on_event(m)
        self.closed.set()

    def send(self, ev: str, **kw: Any) -> None:
        assert self._p.stdin is not None
        with contextlib.suppress(OSError, ValueError):
            self._p.stdin.write((json.dumps({"ev": ev, **kw}, ensure_ascii=False) + "\n").encode())
            self._p.stdin.flush()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            if self._p.stdin is not None:
                self._p.stdin.close()
        try:
            self._p.wait(2)
        except subprocess.TimeoutExpired:
            self._p.kill()
        native.OURS.discard(self._p.pid)

    # ---------------------------------------------------------------- what LiveSession tells the user
    def heard(self, text: str) -> None:
        self.send("say", text=text)

    def acting(self, a: Action, obs: Observation, at: tuple[float, float] | None) -> None:
        self.send("step", text=plain(a, obs))
        if at is not None:
            x, y, w, h = self.frame
            if self.open and x <= at[0] < x + w and y <= at[1] < y + h:     # our own capsule is in the way
                self._aside.clear()
                self.send("aside")
                self._aside.wait(0.3)
            self.send("act", x=at[0], y=at[1], press=a.kind != "scroll")

    def asked(self, question: str) -> None:
        q, _, plan = question.partition("（它的打算：")
        self.send("ask", text=q, plan=plan.rstrip("）"), yesno="可以吗" in q)

    def result(self, status: str, text: str) -> None:
        self.send("result", text=text, ok=status in ("done", "stop"))

    # ---------------------------------------------------------------- what Desktop uses (action "point")
    def point(self, x: float, y: float, text: str) -> bool:
        self.send("point", x=x, y=y, text=text)
        return True

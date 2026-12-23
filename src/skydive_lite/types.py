"""Plain data structures shared by every module. No I/O here."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Action kinds understood by the agent. Keep in sync with codec.TOOL_SPECS.
ACTION_KINDS = (
    "click", "double_click", "right_click", "type", "key", "scroll", "drag",
    "open_app", "wait", "point", "ask_user", "done", "fail",
)


class NeedsUser(RuntimeError):
    """The run cannot go on without the user; the message says why."""


@dataclass(frozen=True)
class Target:
    """Where an action points: an element number from the current observation, or model-space coordinates."""
    element: int | None = None
    x: float | None = None
    y: float | None = None

    @property
    def is_element(self) -> bool:
        return self.element is not None

    @property
    def is_point(self) -> bool:
        return self.x is not None and self.y is not None


@dataclass(frozen=True)
class Action:
    kind: str
    target: Target | None = None
    target2: Target | None = None          # drag destination
    text: str | None = None                # type / done / fail / open_app / key combo
    direction: str | None = None           # scroll
    amount: int | None = None              # scroll ticks / wait ms
    submit: bool = False                   # type: press return afterwards
    small: bool = False                    # a tiny target given by coordinates: look closer before clicking
    call_id: str | None = None             # tool_call id when it came from native tool calling
    cleared: tuple[str, ...] = ()          # names of risky controls the user has agreed to; "*": their own explicit words

    def describe(self) -> str:
        def t(tg: Target | None) -> str:
            if tg is None:
                return ""
            if tg.is_element:
                return f"#{tg.element}"
            if tg.is_point:
                return f"@{tg.x:g},{tg.y:g}"
            return "?"
        k = self.kind
        if k in ("click", "double_click", "right_click"):
            return f"{k} {t(self.target)}"
        if k == "type":
            s = f"type {t(self.target)} {self.text!r}".replace("  ", " ")
            return s + (" enter" if self.submit else "")
        if k == "key":
            return f"key {self.text}"
        if k == "scroll":
            return f"scroll {t(self.target)} {self.direction} {self.amount or 3}".replace("  ", " ")
        if k == "drag":
            return f"drag {t(self.target)} -> {t(self.target2)}"
        if k == "wait":
            return f"wait {self.amount}"
        if k == "point":
            return f"point {t(self.target)} {self.text or ''}".strip()
        return f"{k} {self.text or ''}".strip()


@dataclass(frozen=True)
class Element:
    """An actionable UI element from the accessibility tree."""
    idx: int                     # number shown to the model (dense, 1-based)
    role: str
    label: str
    value: str | None
    frame: tuple[float, float, float, float]   # x, y, w, h in capture pixels
    token: str | None = None
    pid: int | None = None
    enabled: bool = True

    @property
    def center(self) -> tuple[float, float]:
        x, y, w, h = self.frame
        return x + w / 2, y + h / 2


@dataclass
class Frame:
    """One encoded screenshot plus the geometry needed to map model coordinates back to the screen."""
    jpeg: bytes
    capture_w: int      # pixels of the original capture (== cua-driver desktop pixel space)
    capture_h: int
    model_w: int        # pixels of the image the model sees
    model_h: int
    scale: float = 1.0  # backing scale factor (points -> pixels)
    thumb: bytes = b""   # grayscale thumbnail for change detection
    offset_x: int = 0   # where the image's (0,0) sits on the full screen, in capture pixels (window crops)
    offset_y: int = 0
    region: str = "screen"   # "screen" or "window"
    live: bool = False       # taken from the window stream (already settled, nothing else on screen in it)


@dataclass
class Observation:
    step: int
    frame: Frame | None
    elements: list[Element] = field(default_factory=list)
    app: str = ""
    window_title: str = ""
    changed: bool = True
    note: str = ""
    pid: int | None = None       # process that owns the window in the frame
    shown_app: str = ""          # app that owns that window (differs from `app` when it lies behind)
    in_front: bool = True        # False: the window lies behind the app the user is in
    uninvited: bool = False      # a window the user has not asked us to look at: stays on this computer
    blind: bool = False          # ... and so the model has been shown nothing yet
    others: list[str] = field(default_factory=list)      # then: the apps with a window on the screen, front to back
    menus: list[str] = field(default_factory=list)       # names in the menu bar of the app
    system_prompt: str = ""      # process name of an on-screen macOS permission/auth prompt, if any

    def element(self, idx: int) -> Element | None:
        for e in self.elements:
            if e.idx == idx:
                return e
        return None


@dataclass
class Capabilities:
    vision: bool = False
    tools: bool = False
    coord_mode: str = "pixel"          # pixel | norm1000 | norm1 | fitted
    coord_sx: float = 1.0              # fitted mode only: model output * coord_sx * image_width = image x
    coord_sy: float = 1.0
    grounding_err_px: float | None = None
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Capabilities:
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Usage:
    input: int = 0
    cached: int = 0
    output: int = 0

    def add(self, other: Usage) -> None:
        self.input += other.input
        self.cached += other.cached
        self.output += other.output

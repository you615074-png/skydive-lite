"""macOS desktop access through cua-driver: daemon lifecycle, observation (screenshot + AX elements), execution."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar

from . import coords, native
from .guard import HARMLESS_APPS, RISKY, SENSITIVE_APPS, TEXT_ROLES, controls_at, redact, risky_control
from .helper import Eyes, HelperError
from .imaging import changed_pixels, crop_png, model_size, png_size, thumbnail, to_model_jpeg
from .types import Action, Capabilities, Element, Frame, NeedsUser, Observation, Target

DEFAULT_APP = "~/.hermes/tools/cua-driver-0.21.0-darwin-arm64/CuaDriver.app"
STATE_DIR = os.path.expanduser("~/.local/state/skydive-lite")

ACTIONABLE_ROLES = {
    "AXButton", "AXTextField", "AXTextArea", "AXSearchField", "AXSecureTextField", "AXCheckBox", "AXRadioButton",
    "AXPopUpButton", "AXComboBox", "AXLink", "AXMenuItem", "AXMenuBarItem", "AXMenuButton", "AXTab", "AXTabGroup",
    "AXCell", "AXRow", "AXSlider", "AXIncrementor", "AXDisclosureTriangle", "AXSegmentedControl", "AXImage",
    "AXStaticText", "AXColorWell", "AXDockItem", "AXOutlineRow",
}
# Apps the agent never looks at or operates: the ones the user drives the agent from (their chat, terminal,
# editor). In a live session the user often switches back to these while the agent works; acting on "whatever
# is in front" would then click into the user's own conversation.
PROTECTED_APPS = SENSITIVE_APPS | {
                  "Claude", "Terminal", "终端", "iTerm2", "Code", "Visual Studio Code", "Cursor", "Ghostty", "Warp",
                  "WezTerm", "kitty", "Alacritty", "Codex", "ChatGPT"}
SKIP_APPS = {"Cua Driver", "CuaDriver", "Window Server", "Dock", "CursorUIViewService", "universalAccessAuthWarn",
             "Control Center", "Notification Center", "SystemUIServer", "Spotlight", "TextInputMenuAgent"}
# Processes that draw macOS permission / authentication prompts. The agent must never answer these.
SYSTEM_PROMPT_APPS = {"UserNotificationCenter", "universalAccessAuthWarn", "SecurityAgent", "coreautha",
                      "CoreServicesUIAgent", "tccd", "LocalAuthenticationRemoteService", "Captive Network Assistant"}
# Out-of-process panels that belong to the front app (sandboxed open/save dialogs)
PANEL_HINTS = ("Open and Save Panel", "openAndSavePanel", "QuickLookUIService")
# Window levels of menus (101), floating panels (3) and modal panels (8) that belong to the front app
POPUP_LAYERS = {3, 8, 101}
# Seconds to wait after the last action of a turn before observing again (by action kind).
SETTLE_AFTER = {"click": 0.05, "double_click": 0.1, "right_click": 0.1, "key": 0.05, "type": 0.05, "scroll": 0.1,
                "drag": 0.1, "open_app": 0.3, "wait": 0.0}   # observe() then waits until the screen is stable
QUIET_AFTER_ACTION = 0.3        # seconds the picture must be still after an action before we look
# Controls pressed through the accessibility API: works in the background and leaves the mouse alone. Text fields,
# rows and plain images are not here on purpose, they need a real click (focus, selection).
PRESS_ROLES = {"AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXMenuButton", "AXPopUpButton", "AXLink",
               "AXDisclosureTriangle", "AXTab"}
PICTURE_TEXT = "AXPictureText"  # text recognised in the picture where the app does not describe its controls
CHANGED_MIN_PIXELS = 2   # thumbnail pixels that must differ before we call the screen "changed"


class DriverError(RuntimeError):
    pass


class CuaDriver:
    """Owns a private cua-driver daemon reached over a unix socket.

    Only a fallback: with the Accessibility and Screen Recording permissions everything is done by native.py and the
    helper, and cua-driver need not be installed. It is started by the first call that needs it."""

    def __init__(self, app_path: str | None = None, socket: str | None = None, permission_mode: str = "standard"):
        self.app = os.path.expanduser(app_path or os.environ.get("SKYDIVE_CUA_APP", DEFAULT_APP))
        self.bin = os.path.join(self.app, "Contents", "MacOS", "cua-driver")
        self.socket = socket or os.path.join(STATE_DIR, "cua.sock")
        self.permission_mode = permission_mode
        self.session = "skydive-lite"
        self.started = False

    def available(self) -> bool:
        return os.access(self.bin, os.X_OK)

    def running(self) -> bool:
        try:
            p = subprocess.run([self.bin, "status", "--socket", self.socket], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return p.returncode == 0

    def start(self) -> None:
        if self.started:
            return
        if not self.available():
            raise DriverError("缺少权限，也没有安装备用的 cua-driver。请在 系统设置 → 隐私与安全性 里，给启动本程序的应用"
                              "打开“辅助功能”和“屏幕录制”，然后重新启动它")
        if self.running():
            self.started = True
            return
        os.makedirs(os.path.dirname(self.socket), exist_ok=True)
        # Launch through LaunchServices so macOS attributes TCC grants to com.trycua.driver, not to the terminal.
        args = ["/usr/bin/open", "-n", "-g", "-a", self.app, "--args", "serve", "--embedded", "--socket", self.socket,
                "--no-permissions-gate", "--permission-mode", self.permission_mode]
        subprocess.run(args, capture_output=True, timeout=30)
        for _ in range(60):
            if self.running():
                self.started = True
                return
            time.sleep(0.2)
        raise DriverError("cua-driver daemon did not start; run `cua-driver permissions grant` once and retry")

    def stop(self) -> None:
        if not self.started:
            return
        self.started = False
        try:
            subprocess.run([self.bin, "stop", "--socket", self.socket], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def call(self, tool: str, args: dict[str, Any] | None = None, timeout: float = 60) -> dict[str, Any]:
        self.start()
        args = dict(args or {})
        p = subprocess.run([self.bin, "call", tool, "--socket", self.socket, "--json", json.dumps(args)],
                           capture_output=True, text=True, timeout=timeout)
        out = p.stdout.strip()
        if p.returncode != 0 and not out:
            raise DriverError(f"{tool}: {p.stderr.strip()[:400]}")
        try:
            data = json.loads(out) if out else {}
        except json.JSONDecodeError:
            raise DriverError(f"{tool}: non-JSON output: {out[:300]}") from None
        if isinstance(data, dict) and data.get("error") and p.returncode != 0:
            raise DriverError(f"{tool}: {json.dumps(data['error'], ensure_ascii=False)[:400]}")
        return data


STOPPED = "你点了“停止共享”，所以不再看屏幕了。要继续，再说一次要做什么就行。"


class SharingStopped(DriverError, NeedsUser):
    """The user clicked "Stop Sharing" in the menu bar."""


def screen_locked() -> bool:
    p = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True)
    return 'CGSSessionScreenIsLocked"=Yes' in p.stdout


def front_app() -> tuple[int | None, str]:
    p = subprocess.run(["lsappinfo", "info", "-only", "name", "-only", "pid", "front"], capture_output=True, text=True)
    if "front" not in p.stdout:  # older lsappinfo needs the ASN
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True).stdout.strip()
        p = subprocess.run(["lsappinfo", "info", "-only", "name", "-only", "pid", asn], capture_output=True, text=True)
    m_pid = re.search(r"pid\s*=\s*(\d+)", p.stdout)
    m_name = re.search(r'"([^"]+)"', p.stdout)
    return (int(m_pid.group(1)) if m_pid else None), (m_name.group(1) if m_name else "")


def select_elements(raw: list[dict[str, Any]], scale: float, screen_w: int, screen_h: int, pid: int,
                    limit: int = 120) -> list[Element]:
    """Filter the AX tree down to visible, actionable elements and number them 1..N."""
    out: list[Element] = []
    seen: set[tuple[int, int, int, int]] = set()
    for e in raw:
        role = e.get("role") or ""
        f = e.get("frame")
        if role not in ACTIONABLE_ROLES or not f:
            continue
        label = (e.get("label") or e.get("title") or "").strip()
        value = e.get("value")
        value = None if value in (None, "") else str(value)
        if role == "AXSecureTextField":
            value = "••••" if value else None
        if role in ("AXStaticText", "AXImage", "AXCell", "AXRow") and not (label or value):
            continue
        if role == "AXStaticText" and all("\ue000" <= c <= "\uf8ff" for c in label + (value or "")):
            continue                 # icon-font glyphs
        x, y, w, h = (float(f["x"]) * scale, float(f["y"]) * scale, float(f["w"]) * scale, float(f["h"]) * scale)
        if w < 4 or h < 4 or x + w <= 0 or y + h <= 0 or x >= screen_w or y >= screen_h:
            continue
        if e.get("enabled") is False and role not in ("AXStaticText",):
            continue
        key = (round(x), round(y), round(w), round(h))
        if key in seen:
            continue
        seen.add(key)
        out.append(Element(idx=len(out) + 1, role=role, label=label[:60], value=(value[:60] if value else None),
                           frame=(x, y, w, h), token=e.get("element_token"), pid=pid,
                           enabled=e.get("enabled") is not False))
        if len(out) >= limit:
            break
    return out


def unread_share(obs_elements: list[Element], thumb: bytes, geom: tuple[int, int, int, int]) -> tuple[int, float]:
    """How much of what is drawn in the window do the controls not account for? (blocks with something in them that no
    named control covers, their share of all such blocks)"""
    ox, oy, cw, ch = geom
    named = [e.frame for e in obs_elements if (e.label or e.value) and e.frame[2] * e.frame[3] < 0.3 * cw * ch]
    busy = bare = 0
    for by in range(20):
        for bx in range(32):
            px = [thumb[(by * 5 + j) * 160 + bx * 5 + i] for j in range(5) for i in range(5)]
            if max(px) - min(px) < 40:
                continue
            busy += 1
            x, y = ox + (bx + 0.5) / 32 * cw, oy + (by + 0.5) / 20 * ch
            pad = cw / 64
            bare += not any(f[0] - pad <= x <= f[0] + f[2] + pad and f[1] - pad <= y <= f[1] + f[3] + pad for f in named)
    return bare, bare / busy if busy else 0.0


def add_picture_text(elements: list[Element], lines: list[dict[str, Any]], frame: Frame, pid: int | None,
                     limit: int = 60) -> list[Element]:
    """Number recognised text that no control stands for, so it can be pointed at like a control."""
    out = list(elements)
    named = [e for e in elements if e.label or e.value]
    for ln in lines:
        x, y, w, h = ln["box"]
        x, y, text = x + frame.offset_x, y + frame.offset_y, ln["text"].strip()
        cx, cy, key = x + w / 2, y + h / 2, "".join(text.lower().split())
        if len(re.sub(r"\W", "", key)) < 2 and not re.fullmatch(r"[A-Za-z0-9+\-×÷=]", key):
            continue                                     # icons are easily taken for a single character
        if any(e.frame[0] <= cx <= e.frame[0] + e.frame[2] and e.frame[1] <= cy <= e.frame[1] + e.frame[3]
                          and (key in (s := "".join(f"{e.label}{e.value or ''}".lower().split())) or s in key)
                          for e in named):
            continue
        if len(key) <= 2 and coords.crowded(frame, cx, cy):
            continue                                     # "47" is read as "LL" there, which leads the model astray
        out.append(Element(idx=len(out) + 1, role=PICTURE_TEXT, label=text[:60], value=None, frame=(x, y, w, h), pid=pid))
        if len(out) - len(elements) >= limit:
            break
    return out


def format_elements(elements: list[Element]) -> str:
    lines = []
    for e in elements:
        r = e.role.removeprefix("AX")
        s = f"#{e.idx} {r}"
        if e.label:
            s += f' "{e.label}"'
        if e.value and e.value != e.label:
            s += f" = {e.value!r}"
        lines.append(s)
    return redact("\n".join(lines))


class Desktop:
    """Observation + execution on the real desktop.

    view="window": send the model only the front window (bigger targets, less clutter -> much better grounding
    for general VLMs); view="screen": the whole display, like Skydive does.
    """

    protect: set[str] = PROTECTED_APPS
    hidden: frozenset[str] = frozenset(SENSITIVE_APPS | {"Skydive Lite"})     # never in a picture of the whole screen
    overlay: Any = None
    user_idle: Callable[[], float] | None = None        # seconds since the user last touched keyboard or mouse
    _working = False                            # a task is under way
    ax_error = ""                               # why the controls were not read by our own helper
    halt: Callable[[], bool] | None = None      # has the user called a stop? asked while typing long texts
    eyes: Eyes | None = None
    _worked: ClassVar[dict[int, float]] = {}    # apps this session operates: process id -> when it last did
    _menus: ClassVar[list[str]] = []            # menu bar of the window just read

    def __init__(self, driver: CuaDriver, max_edge: int = 1280, min_edge: int = 768, with_elements: bool = True,
                 dry_run: bool = False, view: str = "window", use_native: bool = True,
                 protect: set[str] | None = None, eyes: Eyes | None = None):
        self.d = driver
        self.eyes = eyes                              # resident helper; None -> screenshots + cua-driver only
        self._worked = {}
        self._acted_at = 0.0
        self._pressed: tuple[Any, ...] | None = None  # control pressed since the last look
        self._deaf: set[tuple[Any, ...]] = set()      # controls that ignore background presses: use the mouse
        self._scene: tuple[Any, ...] | None = None
        self._restarts = 0
        self._front_pid: int | None = None
        self.protect = PROTECTED_APPS if protect is None else protect
        self.hidden = frozenset(self.protect | {"Skydive Lite"})
        self.native = use_native
        self.max_edge, self.min_edge = max_edge, min_edge
        self.with_elements = with_elements
        self.dry_run = dry_run
        self.view = view
        self._tmp = tempfile.mkdtemp(prefix="skydive-")
        self._last_key: tuple[bytes, tuple[int, int, int, int]] | None = None
        self._cursor_hidden = False
        self._last_win: int | None = None
        self._shot: native.Shot | None = None
        self._patient = False
        self._acted = False              # an action ran since the last look
        self._pool = ThreadPoolExecutor(max_workers=1)
        self.overlay: Any = None         # draws on the screen where we act or point (helper/panel.py)
        self.points_w = 0.0     # logical width of the main display, in points
        self.screen_px = (0, 0)  # full capture size in pixels
        self.scale = 1.0

    def close(self) -> None:
        self._pool.shutdown(wait=False)
        if self._shot is not None:
            self._shot.close()
        if self.eyes is not None:
            self.eyes.close()
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ------------------------------------------------------------- observe
    def _capture(self) -> tuple[str, int, int]:
        """Full-screen PNG in capture pixels. Returns (path, width, height)."""
        self.d.start()
        self._hide_agent_cursor()
        png = os.path.join(self._tmp, "desk.png")
        if os.path.exists(png):
            os.remove(png)
        r = self.d.call("get_desktop_state", {"screenshot_out_file": png, "session": self.d.session})
        if not os.path.exists(png):
            raise DriverError("screenshot failed: " + json.dumps(r, ensure_ascii=False)[:300])
        if not self.points_w:
            sz = self.d.call("get_screen_size", {})
            self.points_w = float(sz.get("width") or 0)
            self.scale = float(sz.get("scale_factor") or 1.0)
        cw, ch = png_size(open(png, "rb").read(32))
        self.screen_px = (cw, ch)
        return png, cw, ch

    @property
    def pt_to_px(self) -> float:
        """macOS points -> capture pixels."""
        return self.screen_px[0] / self.points_w if self.points_w and self.screen_px[0] else self.scale

    def _region_px(self, region_pts: dict[str, float] | None, cw: int, ch: int) -> tuple[int, int, int, int] | None:
        if not region_pts:
            return None
        f = self.pt_to_px
        x, y = max(0, round(region_pts["x"] * f)), max(0, round(region_pts["y"] * f))
        w = min(round(region_pts["width"] * f), cw - x)
        h = min(round(region_pts["height"] * f), ch - y)
        if w >= 40 and h >= 40 and (w < cw or h < ch):
            return x, y, w, h
        return None

    def _hide_agent_cursor(self) -> None:
        if self.d.started and not self._cursor_hidden:
            # cua-driver draws a labelled agent cursor; it lands in screenshots and hides buttons from the model
            try:
                self.d.call("set_agent_cursor_enabled", {"session": self.d.session, "enabled": False})
            except DriverError:
                pass
            self._cursor_hidden = True

    def screenshot(self, region_pts: dict[str, float] | None = None, wins: list[int] | None = None) -> Frame:
        """Capture the screen; if region_pts (window bounds in points) is given, crop to it, and show only `wins`:
        what covers them may be anything."""
        if self.native and native.capture_available():
            self._hide_agent_cursor()
            shot = native.capture(self.hidden, wins)
            if shot is not None:
                if self._shot is not None:
                    self._shot.close()
                self._shot = shot
                self.screen_px = (shot.w, shot.h)
                self.points_w = native.display_points()[0]
                r = self._region_px(region_pts, shot.w, shot.h)
                x, y, w, h = r if r else (0, 0, shot.w, shot.h)
                kind = "window" if r else "screen"
                mw, mh, _ = model_size(w, h, self.max_edge, self.min_edge if kind == "window" else 0)
                return Frame(jpeg=shot.jpeg(x, y, w, h, mw, mh), capture_w=w, capture_h=h, model_w=mw, model_h=mh,
                             scale=self.scale, thumb=shot.gray(x, y, w, h), offset_x=x, offset_y=y, region=kind)
        # cua-driver captures everything there is, so this way is closed while something private is on the screen
        seen = native.windows_front_to_back()
        if not seen:
            raise DriverError("读不到窗口列表，不知道画面里有没有受保护的应用，所以没有截图。")
        for w in seen:
            if wins and w.get("window_id") in wins:
                wins = None                            # reached our window: the rest lies behind it
            if wins and w.get("app_name") not in SKIP_APPS and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60 \
                    and w.get("alpha", 1.0) > 0.05 and _overlap(w["bounds"], region_pts):
                raise DriverError(f"「{w['app_name']}」的窗口挡在前面，没有截图。请先把它移开。")
            if w.get("app_name") in self.hidden and w.get("alpha", 1.0) > 0.05 and _overlap(w["bounds"], region_pts):
                raise DriverError(f"「{w['app_name']}」的窗口也在画面里，它受保护，所以没有截图。请先把它最小化。")
        png, cw, ch = self._capture()
        ox = oy = 0
        src, kind = png, "screen"
        r = self._region_px(region_pts, cw, ch)
        if r:
            x, y, w, h = r
            src = os.path.join(self._tmp, "crop.png")
            crop_png(png, src, x, y, w, h)
            ox, oy, cw, ch, kind = x, y, w, h, "window"
        jpeg, mw, mh = to_model_jpeg(src, self.max_edge, min_edge=self.min_edge if kind == "window" else 0)
        return Frame(jpeg=jpeg, capture_w=cw, capture_h=ch, model_w=mw, model_h=mh, scale=self.scale,
                     thumb=thumbnail(src), offset_x=ox, offset_y=oy, region=kind)

    def _behind_frame(self, win: dict[str, Any]) -> Frame:
        """Without the stream: a window lying behind the user's own app, captured on its own. A crop of the screen
        would contain whatever covers it, e.g. the user's conversation."""
        dw, dh = native.display_points()
        b = win["bounds"]
        x0, y0 = max(0.0, b["x"]), max(0.0, b["y"])
        w, h = min(dw, b["x"] + b["width"]) - x0, min(dh, b["y"] + b["height"]) - y0
        shot = native.capture_window(win["window_id"], x0, y0, w, h) if w >= 40 and h >= 40 else None
        if shot is None:
            raise DriverError(f"「{win.get('app_name')}」被你正在用的窗口挡住，没法单独截取它。请先把它切到最前面。")
        try:
            k = shot.w / w
            self.points_w, self.screen_px = dw, (round(dw * k), round(dh * k))
            mw, mh, _ = model_size(shot.w, shot.h, self.max_edge, self.min_edge)
            return Frame(jpeg=shot.jpeg(0, 0, shot.w, shot.h, mw, mh), capture_w=shot.w, capture_h=shot.h, model_w=mw,
                         model_h=mh, scale=self.scale, thumb=shot.gray(0, 0, shot.w, shot.h),
                         offset_x=round(x0 * k), offset_y=round(y0 * k), region="window")
        finally:
            shot.close()

    def _stream_frame(self, wins: list[int], region_pts: dict[str, float], quiet: float, budget: float,
                      big_only: bool) -> Frame | None:
        """Frame from the live window stream once the picture is still, or None if there is no stream to use.
        Only `wins` are in it: windows covering them (possibly the user's private ones) are never captured."""
        eyes = self.eyes
        if eyes is None or not eyes.can_see or self.view != "window":
            return None
        dw, dh = native.display_points()
        x0, y0 = max(0.0, region_pts["x"]), max(0.0, region_pts["y"])
        x1 = min(dw, region_pts["x"] + region_pts["width"])
        y1 = min(dh, region_pts["y"] + region_pts["height"])
        if x1 - x0 < 40 or y1 - y0 < 40:
            return None
        try:
            px_w, px_h = eyes.watch(wins, (x0, y0, x1 - x0, y1 - y0))
            k = px_w / (x1 - x0)
            self.points_w, self.screen_px = dw, (round(dw * k), round(dh * k))
            eyes.first_frame(1.0)
            eyes.wait_quiet(quiet, budget, big_only)
            mw, mh, _ = model_size(px_w, px_h, self.max_edge, self.min_edge)
            pic = eyes.grab(out=(mw, mh))
        except HelperError:
            return None
        return Frame(jpeg=pic.jpeg, capture_w=px_w, capture_h=px_h, model_w=mw, model_h=mh, scale=self.scale,
                     thumb=pic.thumb, offset_x=round(x0 * k), offset_y=round(y0 * k), region="window", live=True)

    def scene_changed(self) -> bool:
        """Would observe() now look at another window, place or menu than last time? (~1 ms. What is *in* the
        window is watched by the stream, a switch to another app is announced by the helper.)"""
        return self._scene is None or self._scene_of(self._front_pid) != self._scene

    def _scene_of(self, pid: int | None) -> tuple[Any, ...]:
        win = self.front_window(pid) if pid else None
        if win is None:
            return ()
        region, ids = self._region_and_ids(win, pid)
        return (*ids, *region.values())

    def front_window(self, pid: int) -> dict[str, Any] | None:
        """The window the user is looking at: topmost normal window of the front app, or a panel above it."""
        ws = native.windows_front_to_back()
        if ws:
            normal = [w for w in ws if w.get("layer") == 0 and w.get("app_name") not in SKIP_APPS
                      and w.get("app_name") not in self.protect
                      and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60]
            mine = [w for w in normal if w.get("pid") == pid]
            if normal and mine and normal[0] is not mine[0] and any(h in normal[0]["app_name"] for h in PANEL_HINTS):
                return normal[0]         # e.g. a sandboxed app's Save panel, owned by a helper process
            stranger = self._working and bool(mine) and not self._invited(pid)
            if mine and not stranger:
                return mine[0]
            # the user went back to their chat/terminal: stay with the app we were working in
            if (busy := [w for w in normal if self._ours(w.get("pid"))]):
                return {**busy[0], "_not_front": True}
            if stranger:
                return {**mine[0], "_stranger": True}
            if normal:
                # front app has no window (e.g. TextEdit after closing its last document): what the user sees is
                # the topmost window of some other app, so show that instead of the whole screen
                return {**normal[0], "_not_front": True}
            return None
        # fallback: cua-driver's list (z_index is not always reliable; see docs/STATUS.md)
        ws = self.d.call("list_windows", {}).get("windows", [])
        mine = [w for w in ws if w.get("pid") == pid and w.get("is_on_screen") and w.get("layer") == 0
                and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60 and w.get("app_name") not in SKIP_APPS
                and w.get("app_name") not in self.protect]
        return max(mine, key=lambda w: w.get("z_index") or 0) if mine else None

    def _ours(self, pid: int | None) -> bool:
        """Have we been working in this app just now? Then it stays in view while the user is in another one. Not for
        long: by the next request the window may show something that is none of our business."""
        return pid is not None and time.monotonic() - self._worked.get(pid, -1e9) < 300

    def begin(self) -> None:
        """A task starts: it is about the app the user is in, or about apps it opens itself. Not about whatever comes to
        the front meanwhile, because the user reads their messages or because a window was closed."""
        self._working = True
        if self.eyes is not None and self.eyes.user_stopped:
            return
        pid, app = front_app()
        if pid and app not in self.protect:
            self._worked[pid] = time.monotonic()

    def finish(self) -> None:
        self._working = False

    def _invited(self, pid: int | None) -> bool:
        if self._ours(pid):
            return True
        since = time.monotonic() - self._acted_at
        theirs = self.user_idle is not None and self.user_idle() < since
        if since < 5 and not theirs and any(w.get("layer") == 0 and self._ours(w.get("pid")) for w in native.windows_front_to_back()):
            self._worked[pid] = time.monotonic()            # type: ignore[index]    # our last action opened it (a link, "open with")
            return True
        return False

    def _with_popups(self, win: dict[str, Any], pid: int | None) -> dict[str, float]:
        """Window bounds grown to include the same app's open menus, popovers and floating panels,
        which are separate windows above it (menus: layer 101) and would otherwise be cropped away."""
        return self._region_and_ids(win, pid)[0]

    def _region_and_ids(self, win: dict[str, Any], pid: int | None) -> tuple[dict[str, float], list[int]]:
        b = dict(win["bounds"])
        owner = {win.get("pid"), None if win.get("_not_front") else pid}
        ids = [win.get("window_id")]
        for w in native.windows_front_to_back():
            wb = w["bounds"]
            if w.get("pid") in owner and w.get("layer") in POPUP_LAYERS and wb["width"] >= 20 and wb["height"] >= 20:
                x1, y1 = min(b["x"], wb["x"]), min(b["y"], wb["y"])
                x2 = max(b["x"] + b["width"], wb["x"] + wb["width"])
                y2 = max(b["y"] + b["height"], wb["y"] + wb["height"])
                b = {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}
                ids.append(w.get("window_id"))
        return b, [i for i in ids if i is not None]

    def system_prompt_window(self) -> str:
        """Name of a process showing a macOS permission/authentication prompt *in front*, else ''.

        Only prompts stacked above the first ordinary app window count: macOS keeps stale, fully occluded
        prompt windows around (seen in testing: a 'Screen Recording' window behind every app).
        """
        for w in native.windows_front_to_back():
            name = w.get("app_name")
            big = w["bounds"]["width"] >= 120 and w["bounds"]["height"] >= 60
            if name in SYSTEM_PROMPT_APPS and big and w.get("alpha", 1.0) > 0.05:
                return name
            if w.get("layer") == 0 and name not in SKIP_APPS and big:
                return ""          # reached a normal app window: anything below it is hidden
        return ""

    def _revive(self) -> None:
        """Restart the helper if it died (at most 3 times per session)."""
        if self.eyes is not None and not self.eyes.alive and self._restarts < 3:
            self._restarts += 1
            self.eyes = Eyes.launch() or self.eyes

    def observe(self, step: int, _retry: bool = True, only: dict[str, Any] | None = None) -> Observation:
        """Look at the front window (or at the window `only`, wherever it lies)."""
        if self.eyes is not None and self.eyes.user_stopped:
            raise SharingStopped(STOPPED)
        self._revive()
        pid, app = front_app()
        try:
            win = {**only, "_not_front": True} if only else self.front_window(pid) if pid else None
        except DriverError:
            win = None
        raw: list[dict[str, Any]] = []
        note = ""
        # Controls and picture must show the same moment. With the stream we read them (~20 ms) once the picture is
        # still; the slow way (a cua-driver subprocess) runs while we capture.
        want = self.with_elements and win is not None
        slow_ax = self.eyes is None or not self.eyes.can_press
        fut = self._pool.submit(self._elements_for, win, pid) if want and slow_ax else None
        wid = (win or {}).get("window_id")
        switched = self._last_win is not None and wid != self._last_win
        self._last_win = wid
        self._front_pid = pid
        self._scene = self._scene_of(pid) if self.eyes is not None else None
        behind = win is not None and bool(win.get("_not_front")) and self.view == "window"
        region, wins = self._region_and_ids(win, pid) if (win and self.view == "window") else (None, [])
        frame = None
        if region is not None and wins:
            # loading pages: ignore spinners, want half a second of calm; after any other action, enough calm to
            # not catch a page that has only dimmed so far (the model would spend a whole turn waiting)
            calm = ((0.5, 3.0, True) if self._patient else (QUIET_AFTER_ACTION, 1.2, False) if self._acted else
                    (0.1, 0.4, False))                 # first look at a page that never stands still: do not wait for it
            frame = self._stream_frame(wins, region, *calm)
            if frame is None and behind and self.eyes is not None and self.eyes.can_see:
                time.sleep(0.5)                        # another recorder just started; there is no other way to see this window
                frame = self._stream_frame(wins, region, *calm)
            if frame is not None:
                self._patient = switched = False           # already settled
        acted, self._acted = self._acted, False
        if frame is None:
            if self.eyes is not None and self.eyes.user_stopped:       # just now, while we were looking
                raise SharingStopped(STOPPED)
            frame = self._behind_frame(win) if behind else self.screenshot(region, wins)      # type: ignore[arg-type]
        moved = self._last_key is None or changed_pixels(frame.thumb, self._last_key[0]) >= CHANGED_MIN_PIXELS
        patient, self._patient = self._patient, False
        stale, in_process = False, behind or self._shot is not None
        if not frame.live and (switched or patient or ((moved or acted) and in_process)):
            # Something changed (page transition, window open animation, loading): wait until consecutive captures
            # agree. In-process capture costs ~20 ms, so this is cheap; with the slow fallback only on window switch.
            # After a submit / app launch, be patient (pages load for seconds) and require a longer quiet period.
            # Loading changes large areas; carousels/spinners change a few pixels forever, so the patient mode
            # treats <0.5% changed thumbnail pixels as quiet (the strict mode still sees one calculator digit).
            if not in_process:
                interval, budget, need, tol = 0.2, 0.8, 1, CHANGED_MIN_PIXELS
            elif patient:
                interval, budget, need, tol = 0.25, 3.0, 2, max(CHANGED_MIN_PIXELS, len(frame.thumb) // 200)
            else:
                interval, budget, need, tol = 0.1, 1.2, round(QUIET_AFTER_ACTION / 0.1) if acted else 1, CHANGED_MIN_PIXELS
            t_end, quiet = time.time() + budget, 0
            while time.time() < t_end and quiet < need:
                time.sleep(interval)
                again = self._behind_frame(win) if behind else self.screenshot(region, wins)   # type: ignore[arg-type]
                quiet = quiet + 1 if changed_pixels(again.thumb, frame.thumb) < tol else 0
                frame = again
                stale = stale or quiet == 0
        if want and (fut is None or stale):                # not read yet, or read before the picture changed again
            fut = self._pool.submit(self._elements_for, win, pid)
        if fut is not None:
            try:
                raw = fut.result(timeout=35)
            except (DriverError, subprocess.TimeoutExpired, TimeoutError) as e:
                note = f"(读取控件失败：{str(e)[:120]})"
        live = {w.get("window_id") for w in native.windows_front_to_back()} if _retry and wid is not None else set()
        if live and wid not in live:
            time.sleep(0.25)        # the window closed while we were capturing it: look again
            return self.observe(step, _retry=False, only=only)
        geom = (frame.offset_x, frame.offset_y, frame.capture_w, frame.capture_h)
        changed = self._last_key is None or geom != self._last_key[1] or \
            changed_pixels(frame.thumb, self._last_key[0]) >= CHANGED_MIN_PIXELS
        self._last_key = (frame.thumb, geom)
        if self._pressed is not None:
            # Said "pressed" but nothing was redrawn: use the mouse next time. The stream only delivers frames when
            # something was drawn, so it also notices an icon that merely changed colour; the thumbnail does not, and
            # clicking such a toggle again would switch it back.
            if not (self.eyes.frame_at > self._acted_at if frame.live and self.eyes is not None else changed):
                self._deaf.add(self._pressed)
            self._pressed = None
        if acted and not changed:                  # may be a change too small for the thumbnail: let the model look
            changed = True
            note = (note + " " if note else "") + "（截图和上一步几乎一样；如果有变化也很小，比如图标变了颜色，请仔细看截图。）"
        if win is not None and win.get("_not_front") and (app in self.protect or self._ours(win.get("pid"))):
            note = (note + " " if note else "") + (f"（前台是用户自己正在用的「{app}」，不会被截图或操作。"
                                                   f"截图是它后面最上层的窗口，属于「{win.get('app_name')}」；"
                                                   + ("你正在后台操作它：按钮、菜单、链接用编号点击即可，不会打扰用户；"
                                                      "需要输入文字或按键时才用 open_app 切过去。）"
                                                      if self._ours(win.get("pid")) and self.eyes is not None else
                                                      "要操作某个应用请先用 open_app 切换过去。）"))
        elif win is not None and win.get("_not_front"):
            note = (note + " " if note else "") + (f"（前台应用「{app}」当前没有可见窗口。截图是屏幕最上层的窗口，"
                                                   f"属于「{win.get('app_name')}」；点击它会切换到该应用。）")
        if win is None and app:
            note = (note + " " if note else "") + (f"（前台应用「{app}」当前没有可见窗口，下面是整个屏幕的截图。"
                                                   "要使用某个应用请先用 open_app 打开或切换，不要去点别的窗口。）")
        obs = Observation(step=step, frame=frame, app=app, changed=changed,
                          window_title=(win or {}).get("title") or "", note=note)
        obs.system_prompt = self.system_prompt_window()
        obs.pid = (win or {}).get("pid") or pid
        obs.shown_app = (win or {}).get("app_name") or app
        obs.in_front = not (win or {}).get("_not_front")
        obs.menus, self._menus = self._menus, []
        # in view only because nothing of the front app is: the window of whoever happens to be behind it
        if self.view == "window" and only is None and (win is None or win.get("_not_front") or win.get("_stranger")) \
                and not self._ours(obs.pid):
            obs.uninvited = True
            obs.others = list(dict.fromkeys(
                w["app_name"] for w in native.windows_front_to_back() if w.get("layer") == 0 and w["bounds"]["width"] >= 80
                and w["bounds"]["height"] >= 60 and w.get("app_name") not in SKIP_APPS and w.get("app_name") not in self.protect))
        if raw:
            sw, sh = self.screen_px
            obs.elements = select_elements(raw, self.pt_to_px, sw, sh, win.get("pid") or pid)  # type: ignore[union-attr]
        if self.with_elements and frame.live and self.eyes is not None:
            bare, share = unread_share(obs.elements, frame.thumb, geom)
            if bare >= 8 and share >= 0.35:                 # games, canvases, pictures: read the text ourselves
                with contextlib.suppress(HelperError):
                    obs.elements = add_picture_text(obs.elements, self.eyes.text(), frame, obs.pid)
        return obs

    def _elements_for(self, win: dict[str, Any], pid: int) -> list[dict[str, Any]]:
        """AX elements of `win`. Sheets (save dialogs etc.) are separate CG windows but live inside their parent's
        AX tree, so cua-driver returns nothing for them; then read the parent and keep what lies on the sheet."""
        wpid = win.get("pid") or pid
        if self.eyes is not None and self.eyes.can_press:
            try:
                r = self.eyes.elements(wpid, win["window_id"], win["bounds"])
                self._menus, self.ax_error = r.get("menus", []), ""
                return r["elements"]
            except HelperError as e:
                self.ax_error = str(e)              # goes into the record: from here on it is slow and needs the mouse
        elif self.eyes is not None:
            self.ax_error = "常驻程序没有“辅助功能”权限"
        st = self._window_state(wpid, win["window_id"])
        if st.get("elements") or not str(st.get("degraded_reason", "")).startswith("ax_window_unresolved"):
            return st.get("elements", [])
        b = win["bounds"]
        cx, cy = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
        for w in native.windows_front_to_back():
            wb = w["bounds"]
            if (w.get("pid") == wpid and w.get("layer") == 0 and w.get("window_id") != win["window_id"]
                    and wb["x"] <= cx <= wb["x"] + wb["width"] and wb["y"] <= cy <= wb["y"] + wb["height"]):
                parent = self._window_state(wpid, w["window_id"]).get("elements", [])
                return [e for e in parent if e.get("frame") and _inside(e["frame"], b)
                        and float(e["frame"]["w"]) <= b["width"] and float(e["frame"]["h"]) <= b["height"]]
        return []

    def _window_state(self, pid: int, window_id: int) -> dict[str, Any]:
        args = {"pid": pid, "window_id": window_id, "include_screenshot": False, "max_elements": 800,
                "session": self.d.session}
        try:
            return self.d.call("get_window_state", args, timeout=30)
        except DriverError as e:
            m = re.search(r"owner_pid\D{0,5}(\d+)", str(e))
            if not m:
                raise
            args["pid"] = int(m.group(1))     # window belongs to a helper process (open/save panel)
            return self.d.call("get_window_state", args, timeout=30)

    def settle(self, last: Action | None) -> None:
        """Short, action-dependent pause before the next observation (replaces a fixed settle wait)."""
        d = SETTLE_AFTER.get(last.kind, 0.15) if last else 0.0
        submit = last is not None and ((last.kind == "type" and last.submit) or last.kind == "open_app" or
                                       (last.kind == "key" and (last.text or "").lower() in ("return", "enter")))
        self._acted = last is not None and last.kind != "wait"
        if submit:
            d = 0.4
            self._patient = True       # observe() will wait for the page/app to finish loading (<= 3 s)
        if self.eyes is not None and self.eyes.watching and last is not None and last.kind not in ("wait", "open_app"):
            self.eyes.wait_change(self._acted_at, max(d, 0.25))    # observe() then waits for the picture to be still
        elif d:
            time.sleep(d)

    def zoom(self, obs: Observation, target: Target, caps: Capabilities, frac: float = 0.3) -> Frame | None:
        """Crop the last full screenshot around the model's point and upscale it (two-stage grounding)."""
        f = obs.frame
        png = os.path.join(self._tmp, "desk.png")
        if f is None or (not f.live and self._shot is None and not os.path.exists(png)):
            return None
        cx, cy, _ = self.resolve(target, obs, caps)
        size = max(240, round(min(f.capture_w, f.capture_h) * frac))
        size = min(size, f.capture_w, f.capture_h)
        x0 = min(max(cx - size // 2, f.offset_x), f.offset_x + f.capture_w - size)
        y0 = min(max(cy - size // 2, f.offset_y), f.offset_y + f.capture_h - size)
        if f.live and self.eyes is not None:
            mw, mh, _ = model_size(size, size, self.max_edge, 768)
            try:
                pic = self.eyes.grab(out=(mw, mh), crop=(x0 - f.offset_x, y0 - f.offset_y, size, size))
            except HelperError:
                return None
            return Frame(jpeg=pic.jpeg, capture_w=size, capture_h=size, model_w=mw, model_h=mh, scale=self.scale,
                         thumb=b"", offset_x=x0, offset_y=y0, region="zoom")
        if self._shot is not None:
            mw, mh, _ = model_size(size, size, self.max_edge, 768)
            return Frame(jpeg=self._shot.jpeg(x0, y0, size, size, mw, mh), capture_w=size, capture_h=size,
                         model_w=mw, model_h=mh, scale=self.scale, thumb=b"", offset_x=x0, offset_y=y0, region="zoom")
        out = os.path.join(self._tmp, "zoom.png")
        crop_png(png, out, x0, y0, size, size)
        jpeg, mw, mh = to_model_jpeg(out, self.max_edge, min_edge=768)
        return Frame(jpeg=jpeg, capture_w=size, capture_h=size, model_w=mw, model_h=mh, scale=self.scale,
                     thumb=b"", offset_x=x0, offset_y=y0, region="zoom")

    # ------------------------------------------------------------- act
    def open_app(self, name: str) -> dict[str, Any]:
        """Launch or switch to an app and make sure it ends up frontmost.

        cua-driver's launch_app deliberately starts apps in the background, and bring_to_front does not
        reliably activate an app that is already running, so LaunchServices (`open`) is used first.
        """
        name = name.strip().removesuffix(".app")
        if "/" in name or name.startswith("-"):
            return {"ok": False, "error": "open_app 只接受应用的名字，不接受文件路径"}
        is_bundle = re.fullmatch(r"[\w-]+(\.[\w-]+){2,}", name) is not None
        p = subprocess.run(["open", "-b" if is_bundle else "-a", name], capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            try:
                r = self.d.call("launch_app", {"bundle_id": name} if is_bundle else {"name": name}, timeout=30)
            except DriverError:
                r = {}
            if not r.get("pid"):
                return {"ok": False, "error": f"找不到应用 {name!r}：{(p.stderr or '').strip()[:150]}"}
            try:
                self.d.call("bring_to_front", {"pid": r["pid"]})
            except DriverError:
                pass
        for _ in range(20):          # wait until it is really in front
            pid, front = front_app()
            if front and (front.lower() == name.lower() or name.lower() in front.lower()):
                if pid:
                    self._worked[pid] = time.monotonic()
                return {"ok": True, "front": front}
            time.sleep(0.15)
        return {"ok": True, "front": front_app()[1], "note": "应用已启动，但前台应用名与请求不同"}

    def resolve(self, t: Target, obs: Observation, caps: Capabilities) -> tuple[int, int, str]:
        if t.is_element:
            el = obs.element(t.element)  # type: ignore[arg-type]
            if el is None:
                raise coords.OutOfBounds(f"#{t.element} 不在当前元素列表里")
            cx, cy = el.center
            return round(cx), round(cy), f'#{el.idx} {el.role[2:]} "{el.label}"'
        if t.is_point and obs.frame:
            try:
                cx, cy = coords.raw_to_capture(t.x, t.y, caps, obs.frame)  # type: ignore[arg-type]
            except coords.OutOfBounds as e:
                raise coords.OutOfBounds(f"{e}；{coords.valid_range_hint(caps, obs.frame)}") from None
            return cx, cy, f"屏幕({cx},{cy})"
        raise coords.OutOfBounds("没有可用的目标")

    def _pt(self, x: int, y: int) -> tuple[float, float]:
        """capture pixels -> global points (CGEvent space)."""
        f = self.pt_to_px or 1.0
        return x / f, y / f

    def window_at(self, x: float, y: float) -> dict[str, Any] | None:
        """The topmost window at capture pixel (x, y)."""
        px, py = self._pt(int(x), int(y))
        for w in native.windows_front_to_back():
            b = w["bounds"]
            if w.get("app_name") in SKIP_APPS or w.get("alpha", 1.0) <= 0.05 or w.get("layer", 0) > 101:
                continue
            if b["x"] <= px < b["x"] + b["width"] and b["y"] <= py < b["y"] + b["height"]:
                return w
        return None

    @staticmethod
    def screen_area() -> float:
        w, h = native.display_points()
        return float(w * h) or 1e12

    def protected_at(self, x: float, y: float) -> str:
        """Name of the protected app whose window is topmost at capture pixel (x, y), else ""."""
        w = self.window_at(x, y)
        return w["app_name"] if w is not None and w.get("app_name") in self.protect else ""

    def _blocked(self, a: Action, obs: Observation, caps: Capabilities) -> dict[str, Any] | None:
        """Refuse actions that would land in a protected app (the user's own chat / terminal / editor)."""
        if not self.protect or self.dry_run:
            return None
        if a.kind == "open_app" and (a.text or "") in self.protect:
            return {"ok": False, "error": f"「{a.text}」受保护（用户自己在用，或里面有密码），不能操作"}
        pts: list[tuple[int, int]] = []
        for t in (a.target, a.target2):
            if t is not None:
                with contextlib.suppress(Exception):    # a bad target is reported by the action itself
                    x, y, _ = self.resolve(t, obs, caps)
                    pts.append((x, y))
        for x, y in pts:
            w = self.window_at(x, y)
            name = (w or {}).get("app_name") or ""
            if name in self.protect:
                return {"ok": False, "error": f"这个位置是用户自己在用的「{name}」窗口，受保护，不会点击。"
                                             "请先用 open_app 切到要操作的应用。"}
            # the picture this was decided on is older than the screen: somebody switched windows since
            # (a floating panel or dialog of somebody else counts; a sheet of glass over the whole screen does not)
            b = (w or {}).get("bounds", {})
            solid = w is not None and (w.get("layer") == 0 or b["width"] * b["height"] < 0.5 * self.screen_area())
            if (w is not None and solid and self.view == "window" and obs.pid
                    and w.get("pid") not in (obs.pid, self._front_pid) and not any(h in name for h in PANEL_HINTS)):
                return {"ok": False, "error": f"那个位置现在被「{name}」的窗口挡住了，没有点。请看新截图再决定"}
        if a.kind in ("key", "type", "scroll") and not pts:
            pid, app = front_app()
            if a.kind != "scroll" and self._working and not obs.in_front:
                return {"ok": False, "error": f"前台是用户自己正在用的「{app}」，按键和输入不会发出。"
                                             "请先用 open_app 切到要操作的应用。"}
            if a.kind != "scroll" and self._front_pid and pid and pid != self._front_pid:
                return {"ok": False, "error": f"前台刚切换成了「{app}」，没有输入。请看新截图再决定"}
            if app in self.protect:
                return {"ok": False, "error": f"当前前台是用户自己在用的「{app}」，受保护，按键/输入不会发出。"
                                             "请先用 open_app 切到要操作的应用。"}
        return None

    def under(self, a: Action, obs: Observation, caps: Capabilities) -> list[Element]:
        """The controls an action would hit right now, asked of the app itself: the picture may be older than the page."""
        if self.eyes is None or not self.eyes.can_press or self.dry_run:
            return []
        try:
            if a.kind == "key":
                mods, key = native.parse_combo(a.text or "")
                if mods or key not in ("return", "enter", "space"):
                    return []
                f = self.eyes.focused()
                found = [(f.get("role", ""), f.get("name", ""))]
                if key != "space":
                    found.append(("AXButton", f.get("default", "")))
            else:
                t = a.target2 if a.kind == "drag" else a.target if a.kind in ("click", "double_click", "type") else None
                if t is None or (a.kind == "click" and self._pressable(a, obs) is not None):
                    return []                               # pressed by name, checked in _press
                x, y, _ = self.resolve(t, obs, caps)
                found = [self.eyes.at(*self._pt(x, y), 0 if a.kind == "drag" else obs.pid or 0)]
        except (HelperError, coords.OutOfBounds, ValueError):
            return []
        return [Element(0, role, name, None, (0, 0, 0, 0)) for role, name in found if name]

    def _turned_risky(self, a: Action, obs: Observation, caps: Capabilities) -> str:
        """Name of a risky control that is there now but was neither seen when deciding nor agreed to by the user."""
        if "*" in a.cleared or (obs.shown_app or obs.app) in HARMLESS_APPS:
            return ""
        seen = [e.label or e.value or "" for e in controls_at(a.target2 if a.kind == "drag" else a.target, obs, caps)]
        return next((e.label for e in self.under(a, obs, caps) if risky_control(e) and e.label not in seen
                     and not any(e.label[:40] in c for c in a.cleared)), "")

    def _secret_focus(self) -> bool:
        if self.eyes is not None and self.eyes.can_press:
            with contextlib.suppress(HelperError):
                return self.eyes.secret_focus()
        return native.secure_input()

    @staticmethod
    def _key_of(el: Element) -> tuple[Any, ...]:
        return (el.pid, el.role, el.label, tuple(round(v) for v in el.frame))

    def _pressable(self, a: Action, obs: Observation) -> Element | None:
        """The control, if it can be pressed through the accessibility API (needs neither mouse nor focus)."""
        el = obs.element(a.target.element) if a.target is not None and a.target.is_element else None  # type: ignore[arg-type]
        if (el is None or self.eyes is None or not self.eyes.can_press or self.dry_run or el.role not in PRESS_ROLES
                or not (el.token or "").startswith("e") or not el.enabled or self._key_of(el) in self._deaf):
            return None
        # a window the user has not asked us to work in: never press it unseen
        return el if obs.in_front or self._ours(el.pid) else None

    def where(self, a: Action, obs: Observation, caps: Capabilities) -> tuple[float, float] | None:
        """Screen point (in points) an action aims at, if that spot of the window can be seen by the user."""
        if a.target is None or a.kind == "point":
            return None
        try:
            x, y, _ = self.resolve(a.target, obs, caps)
        except coords.OutOfBounds:
            return None
        px, py = self._pt(x, y)
        for w in native.windows_front_to_back():
            b = w["bounds"]
            if w.get("app_name") not in SKIP_APPS and w.get("alpha", 1.0) > 0.05 and w.get("layer", 0) <= 101 \
                    and b["x"] <= px < b["x"] + b["width"] and b["y"] <= py < b["y"] + b["height"]:
                return (px, py) if w.get("pid") == obs.pid or w.get("layer") in POPUP_LAYERS else None
        return None

    def uses_hands(self, a: Action, obs: Observation) -> bool:
        """Would this action move the mouse or type, i.e. get in the way of a user who is doing so?"""
        return a.kind not in ("wait", "point", "ask_user", "menu", "done", "fail") and not (
            a.kind == "click" and self._pressable(a, obs) is not None)

    def _press(self, a: Action, obs: Observation) -> dict[str, Any] | None:
        """Press a control through the accessibility API. None: not possible here, use the mouse."""
        el = self._pressable(a, obs)
        if el is None:
            return None
        key = self._key_of(el)
        desc = f'#{el.idx} {el.role[2:]} "{el.label}"'
        try:
            now = ""
            with contextlib.suppress(HelperError):
                now = self.eyes.name(el.token or "")
            if now and now != el.label and RISKY.search(now) and not RISKY.search(el.label or ""):
                return {"ok": False, "target": desc, "error": f"这个按钮刚刚变成了“{now[:40]}”，没有按。请看新截图再决定"}
            r = self.eyes.press(el.token or "")
        except HelperError as e:
            return {"ok": False, "target": desc, "error": f"按下后没有得到确认（{e}），请看新截图确认结果"}
        if r == "gone":
            return {"ok": False, "target": desc, "error": "这个控件已经不在了（画面刚变过），请看新截图"}
        if r == "unsupported":
            self._deaf.add(key)
            return None
        self._pressed = key
        return {"ok": True, "target": desc, "via": "press"}

    def _typed_otherwise(self, text: str, patient: bool = False) -> str | None:
        """What the text field holds instead of the text just typed; None: it is there, or the app does not say.
        patient: an empty field may still be waiting for the input method, which delivers the text on its own time. Return
        would overtake it and send nothing."""
        def plain(s: str) -> str:
            return "".join(c for c in s.lower() if c.isalnum())
        want = plain(text[-200:])
        if self.eyes is None or not self.eyes.can_press or not want:
            return None
        end, value = time.monotonic() + 0.4, ""
        with contextlib.suppress(HelperError):
            while time.monotonic() < end:                   # fields of web pages report it a moment later
                f = self.eyes.focused()
                value = f.get("value") or ""
                if f.get("role") not in TEXT_ROLES or (not value and not patient) or want in plain(value):
                    return None
                time.sleep(0.05)
        return value[-60:] or None

    def _menu(self, path: str, obs: Observation) -> dict[str, Any]:
        steps = [s for s in re.split(r"\s*(?:>|→|›)\s*", path.strip()) if s]
        if self.dry_run:
            return {"ok": True, "dry_run": f"menu {path}"}
        if self.eyes is None or not self.eyes.can_press or not obs.pid:
            return {"ok": False, "error": "这里用不了 menu，请改用快捷键"}
        try:
            r = self.eyes.menu(obs.pid, steps)
        except HelperError as e:
            return {"ok": False, "error": f"选了菜单，但没有得到确认（{e}），请看新截图确认结果"}
        what = r.get("result")
        behind = "" if r.get("front", True) else "这个应用不在最前面，菜单可能没有更新，可以先用 open_app 切过去。"
        if what in ("done", "unsure"):
            return {"ok": True, "target": f"菜单 {' > '.join(steps)}"}
        if what == "disabled":
            return {"ok": False, "error": f"菜单项“{steps[-1]}”现在是灰的，用不了（可能要先选中内容）。{behind}"}
        if what == "missing":
            at, items = r.get("at", 0), "、".join(r.get("items", [])[:40])
            under = f"“{' > '.join(steps[:at])}”里" if at else "菜单栏里"
            return {"ok": False, "error": (f"{under}没有“{steps[at]}”。" if at < len(steps) else "要选到具体的一项。") + f"{under}有：{items or '（空的）'}。{behind}"}
        return {"ok": False, "error": "这一项选不了，请改用快捷键"}

    def act(self, a: Action, obs: Observation, caps: Capabilities) -> dict[str, Any]:
        self._acted_at = time.monotonic()
        if a.kind not in ("wait", "point", "done", "fail") and not obs.system_prompt and not self.dry_run \
                and (prompt := self.system_prompt_window()):
            return {"ok": False, "error": f"刚弹出了系统权限窗口（{prompt}），没有执行。这要用户本人处理"}
        if self.eyes is not None and self.eyes.user_stopped and a.kind not in ("wait", "done", "fail"):
            return {"ok": False, "error": "用户点了“停止共享”，没有执行"}
        r = self._press(a, obs) if a.kind == "click" else None
        if r is None and (name := self._turned_risky(a, obs, caps)):
            return {"ok": False, "error": f"那里现在是“{name[:40]}”，和刚才看到的不一样，没有执行。请看新截图再决定"}
        if r is None:
            r = self._act(a, obs, caps)
        if r.get("ok") and obs.in_front and obs.pid and a.kind not in ("done", "fail", "wait", "open_app", "point"):
            self._worked[obs.pid] = time.monotonic()
        return r

    def _act(self, a: Action, obs: Observation, caps: Capabilities) -> dict[str, Any]:
        if a.kind not in ("done", "fail", "wait", "point") and (blocked := self._blocked(a, obs, caps)) is not None:
            return blocked
        desk = {"kind": "desktop", "display_id": "primary"}
        s = self.d.session
        fast = self.native and native.available()
        if a.kind in ("done", "fail"):
            return {"ok": True}
        if a.kind == "point":
            x, y, desc = self.resolve(a.target, obs, caps)       # type: ignore[arg-type]
            shown = self.overlay is not None and self.overlay.point(*self._pt(x, y), a.text or "")
            return {"ok": True, "target": desc + ("，已在屏幕上圈出来" if shown else "，请在 done 里用文字说清楚位置")}
        if a.kind == "wait":
            time.sleep(min(10.0, (a.amount or 1000) / 1000))
            return {"ok": True}
        if a.kind == "open_app":
            if self.dry_run:
                return {"ok": True, "dry_run": f"open {a.text}"}
            return self.open_app(a.text or "")
        if a.kind == "key":
            try:
                mods, key = native.parse_combo(a.text or "")
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            if self.dry_run:
                return {"ok": True, "dry_run": a.describe()}
            writes = not set(mods) - {"shift"} and (len(key) == 1 or key == "space") or (mods == ["cmd"] and key == "v")
            if writes and self._secret_focus():             # letter by letter is typing, too
                return {"ok": False, "error": "光标在密码框里：密码必须由用户本人输入，请调用 fail 说明需要用户输入密码"}
            if fast:
                try:
                    native.key(a.text or "")
                    return {"ok": True, "via": "native"}
                except ValueError as e:
                    return {"ok": False, "error": str(e)}
            r = self.d.call("press_key", {"key": key, "modifiers": mods, "scope": "desktop",
                                          "delivery_mode": "foreground", "session": s})
            return _checked(r)
        if a.kind == "menu":
            return self._menu(a.text or "", obs)
        if a.kind == "drag":
            x1, y1, d1 = self.resolve(a.target, obs, caps)    # type: ignore[arg-type]
            x2, y2, d2 = self.resolve(a.target2, obs, caps)   # type: ignore[arg-type]
            if self.dry_run:
                return {"ok": True, "dry_run": f"drag {d1} -> {d2}"}
            if fast:
                native.drag(*self._pt(x1, y1), *self._pt(x2, y2))
                return {"ok": True, "target": f"{d1} -> {d2}", "via": "native"}
            r = self.d.call("drag", {"from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2, "scope": "desktop",
                                     "delivery_mode": "foreground", "session": s})
            return {**_checked(r), "target": f"{d1} -> {d2}"}
        if a.kind == "scroll":
            if a.target is not None:
                x, y, desc = self.resolve(a.target, obs, caps)
            else:
                f = obs.frame
                x, y, desc = (f.offset_x + f.capture_w // 2, f.offset_y + f.capture_h // 2, "画面中央") if f else (0, 0, "")
            if self.dry_run:
                return {"ok": True, "dry_run": f"scroll {desc} {a.direction}"}
            if fast:
                native.scroll(*self._pt(x, y), a.direction or "down", min(max(a.amount or 3, 1), 30))
                return {"ok": True, "target": desc, "via": "native"}
            r = self.d.call("scroll", {"x": x, "y": y, "direction": a.direction, "amount": min(max(a.amount or 3, 1), 30),
                                       "scope": "desktop", "session": s})
            return {**_checked(r), "target": desc}
        if a.kind in ("click", "double_click", "right_click", "type"):
            desc = ""
            if a.kind == "type" and a.target is not None and a.target.is_element:
                el = obs.element(a.target.element)  # type: ignore[arg-type]
                if el is not None and el.role == "AXSecureTextField":
                    return {"ok": False, "error": "这是密码框：密码必须由用户本人输入，请调用 fail 说明需要用户输入密码"}
            if a.target is not None:
                x, y, desc = self.resolve(a.target, obs, caps)
                if self.dry_run:
                    return {"ok": True, "dry_run": f"{a.kind} {desc}"}
                count = 2 if a.kind == "double_click" else 1
                button = "right" if a.kind == "right_click" else "left"
                if fast:
                    native.click(*self._pt(x, y), button=button, count=count)
                else:
                    args = {"x": x, "y": y, "target": desk, "delivery_mode": "foreground", "session": s,
                            "count": count}
                    if button == "right":
                        args["button"] = "right"
                    r = _checked(self.d.call("click", args))
                    if not r["ok"]:
                        return {**r, "target": desc}
            if a.kind != "type":
                return {"ok": True, "target": desc, **({"via": "native"} if fast else {})}
            if self.dry_run:
                return {"ok": True, "dry_run": f"type {a.text!r}"}
            if a.target is not None:
                time.sleep(0.12)
            if self._secret_focus():
                return {"ok": False, "target": desc,
                        "error": "光标在密码框里：密码必须由用户本人输入，请调用 fail 说明需要用户输入密码"}
            if fast:
                done = native.type_text(a.text or "", self.halt)
                r = {"ok": done, **({} if done else {"error": "用户喊停，只输入了前面一部分"})}
            else:
                r = _checked(self.d.call("type_text", {"text": a.text or "", "scope": "desktop",
                                                       "delivery_mode": "foreground", "session": s}))
            if not r["ok"]:
                return {**r, "target": desc}
            if (other := self._typed_otherwise(a.text or "", a.submit)) is not None:
                if a.submit:
                    return {"ok": False, "target": desc, "error": f"输入后框里是“{other}”，和要输入的不一样，所以没有按回车"}
                r["note"] = f"注意：输入后框里是“{other}”，和要输入的不一样"
            if a.submit:
                time.sleep(0.08)
                if fast:
                    native.key("return")
                else:
                    self.d.call("press_key", {"key": "return", "scope": "desktop", "delivery_mode": "foreground",
                                              "session": s})
            return {"ok": True, "target": desc, **({"note": r["note"]} if "note" in r else {})}
        return {"ok": False, "error": f"不支持的动作 {a.kind}"}


def _overlap(a: dict[str, float], b: dict[str, float] | None) -> bool:
    return b is None or (a["x"] < b["x"] + b["width"] and b["x"] < a["x"] + a["width"]
                         and a["y"] < b["y"] + b["height"] and b["y"] < a["y"] + a["height"])


def _inside(f: dict[str, Any], b: dict[str, Any]) -> bool:
    """Centre of AX frame f (x,y,w,h in points) lies within window bounds b."""
    x, y = float(f["x"]) + float(f["w"]) / 2, float(f["y"]) + float(f["h"]) / 2
    return b["x"] <= x <= b["x"] + b["width"] and b["y"] <= y <= b["y"] + b["height"]


def _checked(r: dict[str, Any]) -> dict[str, Any]:
    """cua-driver reports refused / failed deliveries in the payload, not the exit code."""
    b = _brief(r)
    eff = str(b.get("effect", "")).lower()
    if b.get("error") or eff in ("refused", "failed", "blocked", "denied"):
        return {"ok": False, "error": f"驱动拒绝了这个动作：{json.dumps(b, ensure_ascii=False)[:200]}", "driver": b}
    return {"ok": True, "driver": b}


def _brief(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r[k] for k in ("route", "effect", "error") if k in r}

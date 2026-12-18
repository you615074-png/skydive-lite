"""macOS desktop access through cua-driver: daemon lifecycle, observation (screenshot + AX elements), execution."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from . import coords
from .imaging import changed_pixels, crop_png, png_size, thumbnail, to_model_jpeg
from .types import Action, Capabilities, Element, Frame, Observation, Target

DEFAULT_APP = "~/.hermes/tools/cua-driver-0.21.0-darwin-arm64/CuaDriver.app"
STATE_DIR = os.path.expanduser("~/.local/state/skydive-lite")

ACTIONABLE_ROLES = {
    "AXButton", "AXTextField", "AXTextArea", "AXSearchField", "AXSecureTextField", "AXCheckBox", "AXRadioButton",
    "AXPopUpButton", "AXComboBox", "AXLink", "AXMenuItem", "AXMenuBarItem", "AXMenuButton", "AXTab", "AXTabGroup",
    "AXCell", "AXRow", "AXSlider", "AXIncrementor", "AXDisclosureTriangle", "AXSegmentedControl", "AXImage",
    "AXStaticText", "AXColorWell", "AXDockItem", "AXOutlineRow",
}
SKIP_APPS = {"Cua Driver", "CuaDriver", "Window Server", "Dock", "CursorUIViewService", "universalAccessAuthWarn"}
CHANGED_MIN_PIXELS = 2   # thumbnail pixels that must differ before we call the screen "changed"


class DriverError(RuntimeError):
    pass


class CuaDriver:
    """Owns a private cua-driver daemon reached over a unix socket."""

    def __init__(self, app_path: str | None = None, socket: str | None = None, permission_mode: str = "standard"):
        self.app = os.path.expanduser(app_path or os.environ.get("SKYDIVE_CUA_APP", DEFAULT_APP))
        self.bin = os.path.join(self.app, "Contents", "MacOS", "cua-driver")
        self.socket = socket or os.path.join(STATE_DIR, "cua.sock")
        self.permission_mode = permission_mode
        self.session = "skydive-lite"

    def available(self) -> bool:
        return os.access(self.bin, os.X_OK)

    def running(self) -> bool:
        try:
            p = subprocess.run([self.bin, "status", "--socket", self.socket], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return p.returncode == 0

    def start(self) -> None:
        if not self.available():
            raise DriverError(f"cua-driver not found at {self.bin} (set SKYDIVE_CUA_APP)")
        if self.running():
            return
        os.makedirs(os.path.dirname(self.socket), exist_ok=True)
        # Launch through LaunchServices so macOS attributes TCC grants to com.trycua.driver, not to the terminal.
        args = ["/usr/bin/open", "-n", "-g", "-a", self.app, "--args", "serve", "--embedded", "--socket", self.socket,
                "--no-permissions-gate", "--permission-mode", self.permission_mode]
        subprocess.run(args, capture_output=True, timeout=30)
        for _ in range(60):
            if self.running():
                return
            time.sleep(0.2)
        raise DriverError("cua-driver daemon did not start; run `cua-driver permissions grant` once and retry")

    def stop(self) -> None:
        try:
            subprocess.run([self.bin, "stop", "--socket", self.socket], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def call(self, tool: str, args: dict[str, Any] | None = None, timeout: float = 60) -> dict[str, Any]:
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
                           frame=(x, y, w, h), token=e.get("element_token"), pid=pid))
        if len(out) >= limit:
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
    return "\n".join(lines)


class Desktop:
    """Observation + execution on the real desktop.

    view="window": send the model only the front window (bigger targets, less clutter -> much better grounding
    for general VLMs); view="screen": the whole display, like Skydive does.
    """

    def __init__(self, driver: CuaDriver, max_edge: int = 1280, min_edge: int = 768, with_elements: bool = True,
                 dry_run: bool = False, view: str = "window"):
        self.d = driver
        self.max_edge, self.min_edge = max_edge, min_edge
        self.with_elements = with_elements
        self.dry_run = dry_run
        self.view = view
        self._tmp = tempfile.mkdtemp(prefix="skydive-")
        self._last_key: tuple[bytes, tuple[int, int, int, int]] | None = None
        self._cursor_hidden = False
        self.points_w = 0.0     # logical width of the main display, in points
        self.screen_px = (0, 0)  # full capture size in pixels
        self.scale = 1.0

    def close(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ------------------------------------------------------------- observe
    def _capture(self) -> tuple[str, int, int]:
        """Full-screen PNG in capture pixels. Returns (path, width, height)."""
        if not self._cursor_hidden:
            # cua-driver draws a labelled agent cursor; it lands in screenshots and hides buttons from the model
            try:
                self.d.call("set_agent_cursor_enabled", {"session": self.d.session, "enabled": False})
            except DriverError:
                pass
            self._cursor_hidden = True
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

    def screenshot(self, region_pts: dict[str, float] | None = None) -> Frame:
        """Capture the screen; if region_pts (window bounds in points) is given, crop to it."""
        png, cw, ch = self._capture()
        ox = oy = 0
        src, kind = png, "screen"
        if region_pts:
            f = self.pt_to_px
            x, y = max(0, round(region_pts["x"] * f)), max(0, round(region_pts["y"] * f))
            w = min(round(region_pts["width"] * f), cw - x)
            h = min(round(region_pts["height"] * f), ch - y)
            if w >= 40 and h >= 40 and (w < cw or h < ch):
                src = os.path.join(self._tmp, "crop.png")
                crop_png(png, src, x, y, w, h)
                ox, oy, cw, ch, kind = x, y, w, h, "window"
        jpeg, mw, mh = to_model_jpeg(src, self.max_edge, min_edge=self.min_edge if kind == "window" else 0)
        return Frame(jpeg=jpeg, capture_w=cw, capture_h=ch, model_w=mw, model_h=mh, scale=self.scale,
                     thumb=thumbnail(src), offset_x=ox, offset_y=oy, region=kind)

    def front_window(self, pid: int) -> dict[str, Any] | None:
        ws = self.d.call("list_windows", {}).get("windows", [])
        mine = [w for w in ws if w.get("pid") == pid and w.get("is_on_screen") and w.get("layer") == 0
                and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60 and w.get("app_name") not in SKIP_APPS]
        return max(mine, key=lambda w: w.get("z_index", 0)) if mine else None

    def observe(self, step: int) -> Observation:
        pid, app = front_app()
        try:
            win = self.front_window(pid) if pid else None
        except DriverError:
            win = None
        frame = self.screenshot(win["bounds"] if (win and self.view == "window") else None)
        geom = (frame.offset_x, frame.offset_y, frame.capture_w, frame.capture_h)
        changed = self._last_key is None or geom != self._last_key[1] or \
            changed_pixels(frame.thumb, self._last_key[0]) >= CHANGED_MIN_PIXELS
        self._last_key = (frame.thumb, geom)
        obs = Observation(step=step, frame=frame, app=app, changed=changed,
                          window_title=(win or {}).get("title") or "")
        if self.with_elements and pid and win:
            try:
                st = self.d.call("get_window_state", {"pid": pid, "window_id": win["window_id"],
                                                      "include_screenshot": False, "max_elements": 800,
                                                      "session": self.d.session}, timeout=30)
                sw, sh = self.screen_px
                obs.elements = select_elements(st.get("elements", []), self.pt_to_px, sw, sh, pid)
            except (DriverError, subprocess.TimeoutExpired) as e:
                obs.note = f"(读取控件失败：{str(e)[:120]})"
        return obs

    def wait_settle(self, max_s: float = 1.5, interval: float = 0.15) -> None:
        """Wait until two consecutive cheap screenshots hash the same, or max_s passes."""
        t0 = time.time()
        prev = None
        while time.time() - t0 < max_s:
            png = os.path.join(self._tmp, "settle.png")
            try:
                self.d.call("get_desktop_state", {"screenshot_out_file": png, "session": self.d.session}, timeout=10)
                h = thumbnail(png, 96, 60)
            except (DriverError, RuntimeError, subprocess.TimeoutExpired):
                return
            if prev is not None and changed_pixels(h, prev) == 0:
                return
            prev = h
            time.sleep(interval)

    # ------------------------------------------------------------- act
    def open_app(self, name: str) -> dict[str, Any]:
        """Launch or switch to an app and make sure it ends up frontmost.

        cua-driver's launch_app deliberately starts apps in the background, and bring_to_front does not
        reliably activate an app that is already running, so LaunchServices (`open`) is used first.
        """
        name = name.strip().removesuffix(".app")
        is_bundle = re.fullmatch(r"[\w-]+(\.[\w-]+){2,}", name) is not None
        p = subprocess.run(["open", "-b" if is_bundle else "-a", name], capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            r = self.d.call("launch_app", {"bundle_id": name} if is_bundle else {"name": name}, timeout=30)
            if not r.get("pid"):
                return {"ok": False, "error": f"找不到应用 {name!r}：{(p.stderr or '').strip()[:150]}"}
            try:
                self.d.call("bring_to_front", {"pid": r["pid"]})
            except DriverError:
                pass
        for _ in range(20):          # wait until it is really in front
            _, front = front_app()
            if front and (front.lower() == name.lower() or name.lower() in front.lower()):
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

    def act(self, a: Action, obs: Observation, caps: Capabilities) -> dict[str, Any]:
        desk = {"kind": "desktop", "display_id": "primary"}
        s = self.d.session
        if a.kind in ("done", "fail"):
            return {"ok": True}
        if a.kind == "wait":
            time.sleep(min(10.0, (a.amount or 1000) / 1000))
            return {"ok": True}
        if a.kind == "open_app":
            if self.dry_run:
                return {"ok": True, "dry_run": f"open {a.text}"}
            return self.open_app(a.text or "")
        if a.kind == "key":
            parts = [p.strip().lower() for p in (a.text or "").replace(" ", "").split("+") if p.strip()]
            alias = {"command": "cmd", "⌘": "cmd", "control": "ctrl", "alt": "option", "opt": "option",
                     "enter": "return", "esc": "escape", "del": "delete", "backspace": "delete"}
            parts = [alias.get(p, p) for p in parts]
            mods = [p for p in parts if p in ("cmd", "shift", "option", "ctrl", "fn")]
            keys = [p for p in parts if p not in mods]
            if len(keys) != 1:
                return {"ok": False, "error": f"无法识别的按键组合 {a.text!r}"}
            if self.dry_run:
                return {"ok": True, "dry_run": a.describe()}
            r = self.d.call("press_key", {"key": keys[0], "modifiers": mods, "scope": "desktop",
                                          "delivery_mode": "foreground", "session": s})
            return {"ok": True, "driver": _brief(r)}
        if a.kind == "drag":
            x1, y1, d1 = self.resolve(a.target, obs, caps)    # type: ignore[arg-type]
            x2, y2, d2 = self.resolve(a.target2, obs, caps)   # type: ignore[arg-type]
            if self.dry_run:
                return {"ok": True, "dry_run": f"drag {d1} -> {d2}"}
            r = self.d.call("drag", {"from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2, "scope": "desktop",
                                     "delivery_mode": "foreground", "session": s})
            return {"ok": True, "target": f"{d1} -> {d2}", "driver": _brief(r)}
        if a.kind == "scroll":
            if a.target is not None:
                x, y, desc = self.resolve(a.target, obs, caps)
            else:
                f = obs.frame
                x, y, desc = (f.offset_x + f.capture_w // 2, f.offset_y + f.capture_h // 2, "画面中央") if f else (0, 0, "")
            if self.dry_run:
                return {"ok": True, "dry_run": f"scroll {desc} {a.direction}"}
            r = self.d.call("scroll", {"x": x, "y": y, "direction": a.direction, "amount": a.amount or 3,
                                       "scope": "desktop", "session": s})
            return {"ok": True, "target": desc, "driver": _brief(r)}
        if a.kind in ("click", "double_click", "right_click", "type"):
            desc = ""
            if a.target is not None:
                x, y, desc = self.resolve(a.target, obs, caps)
                if self.dry_run:
                    return {"ok": True, "dry_run": f"{a.kind} {desc}"}
                args = {"x": x, "y": y, "target": desk, "delivery_mode": "foreground", "session": s,
                        "count": 2 if a.kind == "double_click" else 1}
                if a.kind == "right_click":
                    args["button"] = "right"
                self.d.call("click", args)
            if a.kind != "type":
                return {"ok": True, "target": desc}
            if self.dry_run:
                return {"ok": True, "dry_run": f"type {a.text!r}"}
            if a.target is not None:
                time.sleep(0.15)
            r = self.d.call("type_text", {"text": a.text or "", "scope": "desktop", "delivery_mode": "foreground",
                                          "session": s})
            if a.submit:
                time.sleep(0.1)
                self.d.call("press_key", {"key": "return", "scope": "desktop", "delivery_mode": "foreground",
                                          "session": s})
            return {"ok": True, "target": desc, "driver": _brief(r)}
        return {"ok": False, "error": f"不支持的动作 {a.kind}"}


def _brief(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r[k] for k in ("route", "effect", "error") if k in r}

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

from . import coords, native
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
SKIP_APPS = {"Cua Driver", "CuaDriver", "Window Server", "Dock", "CursorUIViewService", "universalAccessAuthWarn",
             "Control Center", "Notification Center", "SystemUIServer", "Spotlight", "TextInputMenuAgent"}
# Processes that draw macOS permission / authentication prompts. The agent must never answer these.
SYSTEM_PROMPT_APPS = {"UserNotificationCenter", "universalAccessAuthWarn", "SecurityAgent", "coreautha",
                      "CoreServicesUIAgent", "tccd", "LocalAuthenticationRemoteService", "Captive Network Assistant"}
# Out-of-process panels that belong to the front app (sandboxed open/save dialogs)
PANEL_HINTS = ("Open and Save Panel", "openAndSavePanel", "QuickLookUIService")
# Seconds to wait after the last action of a turn before observing again (by action kind).
SETTLE_AFTER = {"click": 0.12, "double_click": 0.2, "right_click": 0.2, "key": 0.1, "type": 0.1, "scroll": 0.2,
                "drag": 0.2, "open_app": 0.5, "wait": 0.0}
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
                 dry_run: bool = False, view: str = "window", use_native: bool = True):
        self.d = driver
        self.native = use_native
        self.max_edge, self.min_edge = max_edge, min_edge
        self.with_elements = with_elements
        self.dry_run = dry_run
        self.view = view
        self._tmp = tempfile.mkdtemp(prefix="skydive-")
        self._last_key: tuple[bytes, tuple[int, int, int, int]] | None = None
        self._cursor_hidden = False
        self._last_win: int | None = None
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
        """The window the user is looking at: topmost normal window of the front app, or a panel above it."""
        ws = native.windows_front_to_back()
        if ws:
            normal = [w for w in ws if w.get("layer") == 0 and w.get("app_name") not in SKIP_APPS
                      and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60]
            mine = [w for w in normal if w.get("pid") == pid]
            if normal and mine and normal[0] is not mine[0] and any(h in normal[0]["app_name"] for h in PANEL_HINTS):
                return normal[0]         # e.g. a sandboxed app's Save panel, owned by a helper process
            if mine:
                return mine[0]
            return None
        # fallback: cua-driver's list (z_index is not always reliable; see docs/STATUS.md)
        ws = self.d.call("list_windows", {}).get("windows", [])
        mine = [w for w in ws if w.get("pid") == pid and w.get("is_on_screen") and w.get("layer") == 0
                and w["bounds"]["width"] >= 80 and w["bounds"]["height"] >= 60 and w.get("app_name") not in SKIP_APPS]
        return max(mine, key=lambda w: w.get("z_index") or 0) if mine else None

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

    def observe(self, step: int, _retry: bool = True) -> Observation:
        pid, app = front_app()
        try:
            win = self.front_window(pid) if pid else None
        except DriverError:
            win = None
        raw: list[dict[str, Any]] = []
        note = ""
        if self.with_elements and win:
            try:
                raw = self._elements_for(win, pid)
            except (DriverError, subprocess.TimeoutExpired) as e:
                note = f"(读取控件失败：{str(e)[:120]})"
        wid = (win or {}).get("window_id")
        switched = self._last_win is not None and wid != self._last_win
        self._last_win = wid
        region = win["bounds"] if (win and self.view == "window") else None
        frame = self.screenshot(region)
        if switched:
            # a window just opened / switched: macOS animates it, so wait until two captures agree (<= ~1.2 s)
            for _ in range(4):
                time.sleep(0.2)
                again = self.screenshot(region)
                stable = changed_pixels(again.thumb, frame.thumb) < CHANGED_MIN_PIXELS
                frame = again
                if stable:
                    break
        live = {w.get("window_id") for w in native.windows_front_to_back()} if _retry and wid is not None else set()
        if live and wid not in live:
            time.sleep(0.25)        # the window closed while we were capturing it: look again
            return self.observe(step, _retry=False)
        geom = (frame.offset_x, frame.offset_y, frame.capture_w, frame.capture_h)
        changed = self._last_key is None or geom != self._last_key[1] or \
            changed_pixels(frame.thumb, self._last_key[0]) >= CHANGED_MIN_PIXELS
        self._last_key = (frame.thumb, geom)
        if win is None and app:
            note = (note + " " if note else "") + (f"（前台应用「{app}」当前没有可见窗口，下面是整个屏幕的截图。"
                                                   "要使用某个应用请先用 open_app 打开或切换，不要去点别的窗口。）")
        obs = Observation(step=step, frame=frame, app=app, changed=changed,
                          window_title=(win or {}).get("title") or "", note=note)
        obs.system_prompt = self.system_prompt_window()
        if raw:
            sw, sh = self.screen_px
            obs.elements = select_elements(raw, self.pt_to_px, sw, sh, win.get("pid") or pid)  # type: ignore[union-attr]
        return obs

    def _elements_for(self, win: dict[str, Any], pid: int) -> list[dict[str, Any]]:
        """AX elements of `win`. Sheets (save dialogs etc.) are separate CG windows but live inside their parent's
        AX tree, so cua-driver returns nothing for them; then read the parent and keep what lies on the sheet."""
        wpid = win.get("pid") or pid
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
        if last and last.kind == "type" and last.submit:
            d = 0.6
        if last and last.kind == "key" and (last.text or "").lower() in ("return", "enter"):
            d = 0.5
        if d:
            time.sleep(d)

    def zoom(self, obs: Observation, target: Target, caps: Capabilities, frac: float = 0.3) -> Frame | None:
        """Crop the last full screenshot around the model's point and upscale it (two-stage grounding)."""
        f = obs.frame
        png = os.path.join(self._tmp, "desk.png")
        if f is None or not os.path.exists(png):
            return None
        cx, cy, _ = self.resolve(target, obs, caps)
        size = max(240, round(min(f.capture_w, f.capture_h) * frac))
        size = min(size, f.capture_w, f.capture_h)
        x0 = min(max(cx - size // 2, f.offset_x), f.offset_x + f.capture_w - size)
        y0 = min(max(cy - size // 2, f.offset_y), f.offset_y + f.capture_h - size)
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

    def _pt(self, x: int, y: int) -> tuple[float, float]:
        """capture pixels -> global points (CGEvent space)."""
        f = self.pt_to_px or 1.0
        return x / f, y / f

    def act(self, a: Action, obs: Observation, caps: Capabilities) -> dict[str, Any]:
        desk = {"kind": "desktop", "display_id": "primary"}
        s = self.d.session
        fast = self.native and native.available()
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
            try:
                mods, key = native.parse_combo(a.text or "")
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            if self.dry_run:
                return {"ok": True, "dry_run": a.describe()}
            if fast:
                try:
                    native.key(a.text or "")
                    return {"ok": True, "via": "native"}
                except ValueError:
                    pass              # unknown key name: let cua-driver try its own vocabulary
            r = self.d.call("press_key", {"key": key, "modifiers": mods, "scope": "desktop",
                                          "delivery_mode": "foreground", "session": s})
            return _checked(r)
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
                native.scroll(*self._pt(x, y), a.direction or "down", a.amount or 3)
                return {"ok": True, "target": desc, "via": "native"}
            r = self.d.call("scroll", {"x": x, "y": y, "direction": a.direction, "amount": a.amount or 3,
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
            r = _checked(self.d.call("type_text", {"text": a.text or "", "scope": "desktop",
                                                   "delivery_mode": "foreground", "session": s}))
            if not r["ok"]:
                return {**r, "target": desc}
            if a.submit:
                time.sleep(0.08)
                if fast:
                    native.key("return")
                else:
                    self.d.call("press_key", {"key": "return", "scope": "desktop", "delivery_mode": "foreground",
                                              "session": s})
            return {"ok": True, "target": desc}
        return {"ok": False, "error": f"不支持的动作 {a.kind}"}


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

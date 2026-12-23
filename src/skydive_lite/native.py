"""Direct macOS input and window listing through CoreGraphics (ctypes, no third-party deps).

Why: cua-driver's pixel click takes 1.4-2.5 s per call (it fronts the window and waits for the UI to settle);
a CGEvent click takes ~25 ms. Posting events needs the Accessibility / "post event" permission of the process
that launched us (the terminal or IDE); `available()` checks it and callers fall back to cua-driver otherwise.

All coordinates here are global display *points* with a top-left origin (the CGEvent / CGWindow space).
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

_ok = sys.platform == "darwin"
if _ok:
    try:
        _cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        _cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    except OSError:
        _ok = False


class _Pt(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _Size(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _Rect(ctypes.Structure):
    _fields_ = [("origin", _Pt), ("size", _Size)]


_VP = ctypes.c_void_p
if _ok:
    _cg.CGPreflightPostEventAccess.restype = ctypes.c_bool
    _cg.CGEventCreateMouseEvent.restype = _VP
    _cg.CGEventCreateMouseEvent.argtypes = [_VP, ctypes.c_uint32, _Pt, ctypes.c_uint32]
    _cg.CGEventCreateKeyboardEvent.restype = _VP
    _cg.CGEventCreateKeyboardEvent.argtypes = [_VP, ctypes.c_uint16, ctypes.c_bool]
    _cg.CGEventCreateScrollWheelEvent2.restype = _VP
    _cg.CGEventCreateScrollWheelEvent2.argtypes = [_VP, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32,
                                                   ctypes.c_int32, ctypes.c_int32]
    _cg.CGEventSetFlags.argtypes = [_VP, ctypes.c_uint64]
    _cg.CGEventSetIntegerValueField.argtypes = [_VP, ctypes.c_uint32, ctypes.c_int64]
    _cg.CGEventSetLocation.argtypes = [_VP, _Pt]
    _cg.CGEventPost.argtypes = [ctypes.c_uint32, _VP]
    _cg.CGEventCreate.restype = _VP
    _cg.CGEventCreate.argtypes = [_VP]
    _cg.CGEventGetLocation.restype = _Pt
    _cg.CGEventGetLocation.argtypes = [_VP]
    _cg.CGWindowListCopyWindowInfo.restype = _VP
    _cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    _cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
    _cg.CGRectMakeWithDictionaryRepresentation.argtypes = [_VP, ctypes.POINTER(_Rect)]
    _cg.CGEventKeyboardSetUnicodeString.argtypes = [_VP, ctypes.c_ulong, _VP]
    _cg.CGEventKeyboardSetUnicodeString.restype = None
    _cg.CGEventGetIntegerValueField.restype = ctypes.c_int64
    _cg.CGEventGetIntegerValueField.argtypes = [_VP, ctypes.c_uint32]
    _cg.CGEventTapEnable.argtypes = [_VP, ctypes.c_bool]
    _cf.CFMachPortCreateRunLoopSource.restype = _VP
    _cf.CFMachPortCreateRunLoopSource.argtypes = [_VP, _VP, ctypes.c_long]
    _cf.CFMachPortInvalidate.argtypes = [_VP]
    _cf.CFRunLoopGetCurrent.restype = _VP
    _cf.CFRunLoopAddSource.argtypes = [_VP, _VP, _VP]
    _cf.CFRunLoopStop.argtypes = [_VP]
    _cf.CFArrayCreateMutable.restype = _VP
    _cf.CFArrayCreateMutable.argtypes = [_VP, ctypes.c_long, _VP]
    _cf.CFArrayAppendValue.argtypes = [_VP, _VP]
    _cf.CFRelease.argtypes = [_VP]
    _cf.CFArrayGetCount.restype = ctypes.c_long
    _cf.CFArrayGetCount.argtypes = [_VP]
    _cf.CFArrayGetValueAtIndex.restype = _VP
    _cf.CFArrayGetValueAtIndex.argtypes = [_VP, ctypes.c_long]
    _cf.CFDictionaryGetValue.restype = _VP
    _cf.CFDictionaryGetValue.argtypes = [_VP, _VP]
    _cf.CFStringCreateWithCString.restype = _VP
    _cf.CFStringCreateWithCString.argtypes = [_VP, ctypes.c_char_p, ctypes.c_uint32]
    _cf.CFStringGetCString.restype = ctypes.c_bool
    _cf.CFStringGetCString.argtypes = [_VP, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    _cf.CFStringCreateMutable.restype = _VP
    _cf.CFStringCreateMutable.argtypes = [_VP, ctypes.c_long]
    _cf.CFStringAppend.argtypes = [_VP, _VP]
    _cf.CFStringAppend.restype = None
    _cf.CFStringTransform.restype = ctypes.c_bool
    _cf.CFStringTransform.argtypes = [_VP, _VP, _VP, ctypes.c_bool]
    _cf.CFNumberGetValue.restype = ctypes.c_bool
    _cf.CFNumberGetValue.argtypes = [_VP, ctypes.c_int, _VP]

_UTF8 = 0x08000100
# CGEventType
_MOVED, _LDOWN, _LUP, _RDOWN, _RUP, _LDRAG = 5, 1, 2, 3, 4, 6
_CLICK_STATE = 1            # kCGMouseEventClickState
_HID = 0                    # kCGHIDEventTap
FLAGS = {"shift": 0x20000, "ctrl": 0x40000, "option": 0x80000, "cmd": 0x100000, "fn": 0x800000}
_MOD_KEYS = {"shift": 56, "ctrl": 59, "option": 58, "cmd": 55, "fn": 63}

# ANSI virtual key codes (kVK_*). Symbols map to the key that produces them; shifted symbols add shift.
KEYCODES: dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13,
    "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
    "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38,
    "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forwarddelete": 117,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
    "f11": 103, "f12": 111,
}
SHIFTED = {"+": "=", "_": "-", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8",
           "(": "9", ")": "0", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
           "~": "`"}
KEY_ALIASES = {"command": "cmd", "⌘": "cmd", "meta": "cmd", "super": "cmd", "control": "ctrl", "alt": "option",
               "opt": "option", "⌥": "option", "⇧": "shift", "enter": "return", "esc": "escape",
               "backspace": "delete", "del": "delete", "page_up": "pageup", "page_down": "pagedown",
               "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
               "slash": "/", "question": "?", "backslash": "\\", "comma": ",", "period": ".", "dot": ".", "semicolon": ";",
               "quote": "'", "grave": "`", "backquote": "`", "tilde": "~", "bracketleft": "[", "bracketright": "]",
               "plus": "+", "minus": "-", "equal": "=", "equals": "=", "spacebar": "space", "回车": "return"}


def parse_combo(combo: str) -> tuple[list[str], str]:
    """'cmd+shift+t' -> (['cmd','shift'], 't'); 'cmd++' / '+' / 'shift+=' work. Raises ValueError."""
    s = combo.strip().replace(" ", "")
    if not s:
        raise ValueError("空的按键")
    if s == "+":
        parts = ["+"]
    elif s.endswith("++"):                 # "cmd++" -> cmd + the '+' key
        parts = [p for p in s[:-2].split("+") if p] + ["+"]
    else:
        parts = [p for p in s.split("+") if p]
    parts = [KEY_ALIASES.get(p.lower(), p if len(p) == 1 else p.lower()) for p in parts]
    mods = [p for p in parts if p in FLAGS]
    keys = [p for p in parts if p not in FLAGS]
    if mods:                              # "cmd+T" means cmd+t; a lone "T" still means shift+t
        keys = [k.lower() for k in keys]
    if len(keys) != 1:
        raise ValueError(f"无法识别的按键组合 {combo!r}")
    return mods, keys[0]


def available() -> bool:
    """True when this process may post synthetic input events."""
    if not _ok:
        return False
    try:
        return bool(_cg.CGPreflightPostEventAccess())
    except Exception:
        return False


def screen_allowed() -> bool:
    """May this process record the screen? Checks only."""
    try:
        _cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(_cg.CGPreflightScreenCaptureAccess())
    except Exception:
        return False


def secure_input() -> bool:
    """macOS protects the keyboard: normally because the cursor is in a password field."""
    try:
        f = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Carbon.framework/Carbon").IsSecureEventInputEnabled
        f.restype = ctypes.c_bool
        return bool(f())
    except Exception:
        return False


def request_access() -> None:
    """Puts the app on the lists in System Settings and shows the system's own dialogs. Only the user can say yes."""
    for name in ("CGRequestPostEventAccess", "CGRequestScreenCaptureAccess"):
        if (f := getattr(_cg, name, None)) is not None:
            f.restype = ctypes.c_bool
            f()


def _post(ev: int | None) -> None:
    if not ev:
        raise RuntimeError("CGEvent 创建失败")
    _cg.CGEventPost(_HID, ev)
    _cf.CFRelease(ev)


def _mouse(kind: int, x: float, y: float, button: int = 0, click_state: int = 0, flags: int = 0) -> None:
    ev = _cg.CGEventCreateMouseEvent(None, kind, _Pt(x, y), button)
    if click_state:
        _cg.CGEventSetIntegerValueField(ev, _CLICK_STATE, click_state)
    _cg.CGEventSetFlags(ev, flags)        # always: otherwise a Control still held from a shortcut makes this a right click
    _post(ev)


def cursor() -> tuple[float, float]:
    ev = _cg.CGEventCreate(None)
    p = _cg.CGEventGetLocation(ev)
    _cf.CFRelease(ev)
    return p.x, p.y


def click(x: float, y: float, button: str = "left", count: int = 1, mods: list[str] | None = None) -> None:
    flags = sum(FLAGS[m] for m in (mods or []))
    down, up, b = (_RDOWN, _RUP, 1) if button == "right" else (_LDOWN, _LUP, 0)
    _mouse(_MOVED, x, y)
    time.sleep(0.01)
    for n in range(1, count + 1):
        _mouse(down, x, y, b, n, flags)
        time.sleep(0.015)
        _mouse(up, x, y, b, n, flags)
        if n < count:
            time.sleep(0.04)


def drag(x1: float, y1: float, x2: float, y2: float, steps: int = 12, duration: float = 0.25) -> None:
    _mouse(_MOVED, x1, y1)
    time.sleep(0.02)
    _mouse(_LDOWN, x1, y1, 0, 1)
    time.sleep(0.05)
    for i in range(1, steps + 1):
        t = i / steps
        _mouse(_LDRAG, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
        time.sleep(duration / steps)
    _mouse(_LUP, x2, y2, 0, 1)


def scroll(x: float, y: float, direction: str, amount: int = 3) -> None:
    _mouse(_MOVED, x, y)
    time.sleep(0.01)
    dy = {"up": 1, "down": -1}.get(direction, 0)
    dx = {"left": 1, "right": -1}.get(direction, 0)
    for _ in range(max(1, amount)):
        ev = _cg.CGEventCreateScrollWheelEvent2(None, 1, 2, dy * 3, dx * 3, 0)   # units=line
        _cg.CGEventSetLocation(ev, _Pt(x, y))
        _cg.CGEventSetFlags(ev, 0)
        _post(ev)
        time.sleep(0.01)


def key(combo: str) -> None:
    mods, k = parse_combo(combo)
    if k in SHIFTED:
        mods, k = [*mods, "shift"], SHIFTED[k]
    elif len(k) == 1 and k.isupper():
        mods, k = [*mods, "shift"], k.lower()
    if k not in KEYCODES:
        raise ValueError(f"不支持的按键 {k!r}")
    code, flags = KEYCODES[k], sum(FLAGS[m] for m in dict.fromkeys(mods))
    for down in (True, False):
        ev = _cg.CGEventCreateKeyboardEvent(None, code, down)
        _cg.CGEventSetFlags(ev, flags)
        _post(ev)
        time.sleep(0.008)
    if flags:
        # let go of the modifiers too: macOS otherwise believes they are still held, and the user's next click is a ⌃click
        ev = _cg.CGEventCreateKeyboardEvent(None, _MOD_KEYS[dict.fromkeys(mods).popitem()[0]], False)
        _cg.CGEventSetFlags(ev, 0)
        _post(ev)


def type_text(text: str, halt: Callable[[], bool] | None = None) -> bool:
    """Type into whatever has the keyboard focus. The characters travel with the key events, so the keyboard layout
    does not matter. False: `halt` said stop half way."""
    lines = text.replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        if i:
            key("shift+return")                       # a new line, not "send"
        raw = line.encode("utf-16-le")
        # Calculators, games and shortcuts take one character per key press and ignore the rest of the event
        step = 2 if len(line) <= 200 and line.isascii() else 32
        n = 0
        while n < len(raw):
            if halt is not None and halt():
                return False
            end = min(n + step, len(raw))              # macOS drops everything after ~20 characters of one event
            if end < len(raw) and 0xD8 <= raw[end - 1] <= 0xDB:
                end -= 2                              # keep both halves of an emoji together
            chunk = raw[n:end]
            for down in (True, False):
                ev = _cg.CGEventCreateKeyboardEvent(None, 0, down)
                _cg.CGEventSetFlags(ev, 0)
                _cg.CGEventKeyboardSetUnicodeString(ev, len(chunk) // 2, chunk)
                _post(ev)
                time.sleep(0.004)
            n = end
    return True


# ------------------------------------------------------------------ the user's own keyboard and mouse
_TAP = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p)
_SOURCE_PID, _KEYCODE, _KEYDOWN = 41, 9, 10


class UserInput(threading.Thread):
    """Notices that the user is using keyboard or mouse: Esc twice within a second is the emergency stop, and while
    they are busy the agent keeps its hands off. Only "was it Esc?" and the time are looked at; nothing is kept."""

    def __init__(self, on_stop: Callable[[], None]):
        super().__init__(daemon=True)
        self.on_stop = on_stop
        self.last = 0.0                     # time.monotonic() of the user's last key press, click or scroll
        self.ok = False
        self._esc = -1e9
        self._ready = threading.Event()
        self._loop: int | None = None
        self._ours: dict[int, bool] = {0: False, os.getpid(): True}

    def idle(self) -> float:
        return time.monotonic() - self.last

    def begin(self) -> bool:
        """Start listening. False: macOS does not allow it (no Accessibility / Input Monitoring permission)."""
        if not _ok:
            return False
        self.start()
        self._ready.wait(2.0)
        return self.ok

    def close(self) -> None:
        if self._loop:
            _cf.CFRunLoopStop(self._loop)

    def _is_ours(self, pid: int) -> bool:
        if pid not in self._ours:           # cua-driver types on our behalf
            p = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True)
            self._ours[pid] = "cua-driver" in p.stdout
        return self._ours[pid]

    def seen(self, kind: int, keycode: int, now: float) -> None:
        self.last = now
        if kind != _KEYDOWN:
            return
        if keycode == KEYCODES["escape"]:
            if now - self._esc <= 1.0:
                self._esc = -1e9
                self.on_stop()
            else:
                self._esc = now
        else:
            self._esc = -1e9

    def run(self) -> None:
        def heard(_: Any, kind: int, ev: int, __: Any) -> int:
            if kind >= 0xFFFFFFFE:                  # macOS switched the tap off (we were too slow): on again
                _cg.CGEventTapEnable(tap, True)
            elif not self._is_ours(_cg.CGEventGetIntegerValueField(ev, _SOURCE_PID)):
                self.seen(kind, _cg.CGEventGetIntegerValueField(ev, _KEYCODE) if kind == _KEYDOWN else -1,
                          time.monotonic())
            return ev
        call = _TAP(heard)
        make = _cg.CGEventTapCreate
        make.restype = _VP
        make.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint64, _TAP, _VP]
        # session tap, listen only: left/right mouse down, key down, scroll
        tap = make(1, 1, 1, 1 << _LDOWN | 1 << _RDOWN | 1 << _KEYDOWN | 1 << 22, call, None)
        if tap:
            src = _cf.CFMachPortCreateRunLoopSource(None, tap, 0)
            self._loop = _cf.CFRunLoopGetCurrent()
            _cf.CFRunLoopAddSource(self._loop, src, _VP.in_dll(_cf, "kCFRunLoopCommonModes"))
            self.ok = True
        self._ready.set()
        if tap:
            _cf.CFRunLoopRun()
            _cf.CFMachPortInvalidate(tap)
            _cf.CFRelease(src)
            _cf.CFRelease(tap)


# ------------------------------------------------------------------ windows
def _cfstr(s: str) -> int:
    return _cf.CFStringCreateWithCString(None, s.encode(), _UTF8)


def to_latin(text: str) -> str:
    """Pinyin with tone marks for Chinese characters (CoreFoundation's own table)."""
    if not _ok:
        return text
    m = _cf.CFStringCreateMutable(None, 0)
    src = _cfstr(text)
    try:
        _cf.CFStringAppend(m, src)
        _cf.CFStringTransform(m, None, ctypes.c_void_p.in_dll(_cf, "kCFStringTransformMandarinLatin"), False)
        buf = ctypes.create_string_buffer(64 + 16 * len(text))
        return buf.value.decode() if _cf.CFStringGetCString(m, buf, len(buf), _UTF8) else text
    finally:
        _cf.CFRelease(src)
        _cf.CFRelease(m)


_KEYS: dict[str, int] = {}


def _k(name: str) -> int:
    if name not in _KEYS:
        _KEYS[name] = _cfstr(name)
    return _KEYS[name]


def _num(d: int, name: str) -> int | None:
    v = _cf.CFDictionaryGetValue(d, _k(name))
    if not v:
        return None
    out = ctypes.c_int64()
    _cf.CFNumberGetValue(v, 4, ctypes.byref(out))   # kCFNumberSInt64Type
    return out.value


def _float(d: int, name: str) -> float | None:
    v = _cf.CFDictionaryGetValue(d, _k(name))
    if not v:
        return None
    out = ctypes.c_double()
    _cf.CFNumberGetValue(v, 13, ctypes.byref(out))   # kCFNumberFloat64Type
    return out.value


def _str(d: int, name: str) -> str:
    v = _cf.CFDictionaryGetValue(d, _k(name))
    if not v:
        return ""
    buf = ctypes.create_string_buffer(1024)
    return buf.value.decode("utf-8", "replace") if _cf.CFStringGetCString(v, buf, 1024, _UTF8) else ""


OURS: set[int] = set()       # processes that draw our own interface: their windows do not exist for the agent


def windows_front_to_back() -> list[dict[str, Any]]:
    """On-screen windows in true stacking order, frontmost first (CGWindowListCopyWindowInfo).

    Each: {window_id, pid, app_name, title, layer, bounds{x,y,width,height}} in points.
    """
    if not _ok:
        return []
    arr = _cg.CGWindowListCopyWindowInfo(1 | 16, 0)   # OnScreenOnly | ExcludeDesktopElements
    if not arr:
        return []
    out: list[dict[str, Any]] = []
    try:
        for i in range(_cf.CFArrayGetCount(arr)):
            d = _cf.CFArrayGetValueAtIndex(arr, i)
            r = _Rect()
            if _num(d, "kCGWindowOwnerPID") in OURS:
                continue
            b = _cf.CFDictionaryGetValue(d, _k("kCGWindowBounds"))
            if not b or not _cg.CGRectMakeWithDictionaryRepresentation(b, ctypes.byref(r)):
                continue
            out.append({"window_id": _num(d, "kCGWindowNumber"), "pid": _num(d, "kCGWindowOwnerPID"),
                        "app_name": _str(d, "kCGWindowOwnerName"), "title": _str(d, "kCGWindowName"),
                        "layer": _num(d, "kCGWindowLayer") or 0,
                        "alpha": _float(d, "kCGWindowAlpha") if _float(d, "kCGWindowAlpha") is not None else 1.0,
                        "bounds": {"x": r.origin.x, "y": r.origin.y, "width": r.size.width,
                                   "height": r.size.height}})
    finally:
        _cf.CFRelease(arr)
    return out


# ------------------------------------------------------------------ capture (in-process, no subprocesses)
# CGDisplayCreateImage + CoreGraphics scaling + ImageIO JPEG encoding: ~30 ms for a window crop, versus
# ~250 ms for cua-driver's screenshot file plus several `sips` processes.
if _ok:
    try:
        _io = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ImageIO.framework/ImageIO")
    except OSError:
        _io = None
    _cg.CGMainDisplayID.restype = ctypes.c_uint32
    _cg.CGDisplayCreateImage.restype = _VP
    _cg.CGDisplayCreateImage.argtypes = [ctypes.c_uint32]
    _cg.CGDisplayBounds.restype = _Rect
    _cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    _cg.CGImageGetWidth.restype = ctypes.c_size_t
    _cg.CGImageGetWidth.argtypes = [_VP]
    _cg.CGImageGetHeight.restype = ctypes.c_size_t
    _cg.CGImageGetHeight.argtypes = [_VP]
    _cg.CGImageCreateWithImageInRect.restype = _VP
    _cg.CGImageCreateWithImageInRect.argtypes = [_VP, _Rect]
    _cg.CGImageRelease.argtypes = [_VP]
    _cg.CGColorSpaceCreateDeviceRGB.restype = _VP
    _cg.CGColorSpaceCreateDeviceGray.restype = _VP
    _cg.CGColorSpaceRelease.argtypes = [_VP]
    _cg.CGBitmapContextCreate.restype = _VP
    _cg.CGBitmapContextCreate.argtypes = [_VP, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t,
                                          _VP, ctypes.c_uint32]
    _cg.CGBitmapContextCreateImage.restype = _VP
    _cg.CGBitmapContextCreateImage.argtypes = [_VP]
    _cg.CGContextSetInterpolationQuality.argtypes = [_VP, ctypes.c_int]
    _cg.CGContextDrawImage.argtypes = [_VP, _Rect, _VP]
    _cg.CGContextRelease.argtypes = [_VP]
    _cf.CFDataCreateMutable.restype = _VP
    _cf.CFDataCreateMutable.argtypes = [_VP, ctypes.c_long]
    _cf.CFDataGetLength.restype = ctypes.c_long
    _cf.CFDataGetLength.argtypes = [_VP]
    _cf.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_ubyte)
    _cf.CFDataGetBytePtr.argtypes = [_VP]
    _cf.CFNumberCreate.restype = _VP
    _cf.CFNumberCreate.argtypes = [_VP, ctypes.c_int, _VP]
    _cf.CFDictionaryCreate.restype = _VP
    _cf.CFDictionaryCreate.argtypes = [_VP, ctypes.POINTER(_VP), ctypes.POINTER(_VP), ctypes.c_long, _VP, _VP]
    if _io is not None:
        _io.CGImageDestinationCreateWithData.restype = _VP
        _io.CGImageDestinationCreateWithData.argtypes = [_VP, _VP, ctypes.c_size_t, _VP]
        _io.CGImageDestinationAddImage.argtypes = [_VP, _VP, _VP]
        _io.CGImageDestinationFinalize.restype = ctypes.c_bool
        _io.CGImageDestinationFinalize.argtypes = [_VP]


class Shot:
    """A full-display capture held in memory (CGImageRef). Crop/scale/encode from it without touching disk."""

    def __init__(self, img: int):
        self.img = img
        self.w = int(_cg.CGImageGetWidth(img))
        self.h = int(_cg.CGImageGetHeight(img))

    def close(self) -> None:
        if self.img:
            _cg.CGImageRelease(self.img)
            self.img = 0

    def _crop(self, x: int, y: int, w: int, h: int) -> int:
        if (x, y, w, h) == (0, 0, self.w, self.h):
            return 0
        return _cg.CGImageCreateWithImageInRect(self.img, _Rect(_Pt(x, y), _Size(w, h)))

    def jpeg(self, x: int, y: int, w: int, h: int, out_w: int, out_h: int, quality: float = 0.7) -> bytes:
        """Crop (capture px) -> scale to out_w x out_h -> JPEG bytes."""
        crop = self._crop(x, y, w, h)
        src = crop or self.img
        cs = _cg.CGColorSpaceCreateDeviceRGB()
        ctx = _cg.CGBitmapContextCreate(None, out_w, out_h, 8, 0, cs, 5)   # kCGImageAlphaNoneSkipLast
        _cg.CGContextSetInterpolationQuality(ctx, 3)                        # high
        _cg.CGContextDrawImage(ctx, _Rect(_Pt(0, 0), _Size(out_w, out_h)), src)
        scaled = _cg.CGBitmapContextCreateImage(ctx)
        try:
            return _encode_jpeg(scaled, quality)
        finally:
            _cg.CGImageRelease(scaled)
            _cg.CGContextRelease(ctx)
            _cg.CGColorSpaceRelease(cs)
            if crop:
                _cg.CGImageRelease(crop)

    def gray(self, x: int, y: int, w: int, h: int, out_w: int = 160, out_h: int = 100) -> bytes:
        """Tiny grayscale thumbnail of a region, for change detection."""
        crop = self._crop(x, y, w, h)
        src = crop or self.img
        cs = _cg.CGColorSpaceCreateDeviceGray()
        buf = (ctypes.c_ubyte * (out_w * out_h))()
        ctx = _cg.CGBitmapContextCreate(buf, out_w, out_h, 8, out_w, cs, 0)  # kCGImageAlphaNone
        _cg.CGContextSetInterpolationQuality(ctx, 2)
        _cg.CGContextDrawImage(ctx, _Rect(_Pt(0, 0), _Size(out_w, out_h)), src)
        _cg.CGContextRelease(ctx)
        _cg.CGColorSpaceRelease(cs)
        if crop:
            _cg.CGImageRelease(crop)
        return bytes(buf)


_JPEG_UTI = 0
_QUALITY_KEY = 0


def _encode_jpeg(img: int, quality: float) -> bytes:
    global _JPEG_UTI, _QUALITY_KEY
    if not _JPEG_UTI:
        _JPEG_UTI = _cfstr("public.jpeg")
        _QUALITY_KEY = _cfstr("kCGImageDestinationLossyCompressionQuality")
    data = _cf.CFDataCreateMutable(None, 0)
    dest = _io.CGImageDestinationCreateWithData(data, _JPEG_UTI, 1, None)
    q = ctypes.c_double(quality)
    num = _cf.CFNumberCreate(None, 13, ctypes.byref(q))    # kCFNumberFloat64Type
    keys = (_VP * 1)(_QUALITY_KEY)
    vals = (_VP * 1)(num)
    kcb = ctypes.addressof(ctypes.c_char.in_dll(_cf, "kCFTypeDictionaryKeyCallBacks"))
    vcb = ctypes.addressof(ctypes.c_char.in_dll(_cf, "kCFTypeDictionaryValueCallBacks"))
    props = _cf.CFDictionaryCreate(None, keys, vals, 1, kcb, vcb)
    try:
        _io.CGImageDestinationAddImage(dest, img, props)
        if not _io.CGImageDestinationFinalize(dest):
            raise RuntimeError("JPEG 编码失败")
        n = _cf.CFDataGetLength(data)
        return ctypes.string_at(_cf.CFDataGetBytePtr(data), n)
    finally:
        for o in (props, num, dest, data):
            if o:
                _cf.CFRelease(o)


def capture_available() -> bool:
    return _ok and _io is not None


def capture(without: set[str] | frozenset[str] = frozenset(), only: list[int] | None = None) -> Shot | None:
    """Capture the main display in pixels, leaving out the windows of the apps in `without`; with `only`, everything but
    those windows is left out. None if not possible."""
    if not capture_available():
        return None
    if only or OURS or (without and any(w["app_name"] in without for w in windows_front_to_back())):
        return _capture_without(without, set(only or ()))
    img = _cg.CGDisplayCreateImage(_cg.CGMainDisplayID())
    return Shot(img) if img else None


def _capture_without(apps: set[str] | frozenset[str], only: set[int]) -> Shot | None:
    fn = getattr(_cg, "CGWindowListCreateImageFromArray", None)
    infos = _cg.CGWindowListCopyWindowInfo(1, 0) if fn is not None else None      # on-screen windows and the desktop
    if fn is None or not infos:
        return None
    fn.restype, fn.argtypes = _VP, [_Rect, _VP, ctypes.c_uint32]
    ids = _cf.CFArrayCreateMutable(None, 0, None)
    try:
        for i in range(_cf.CFArrayGetCount(infos)):
            d = _cf.CFArrayGetValueAtIndex(infos, i)
            n = _num(d, "kCGWindowNumber")
            if n and _str(d, "kCGWindowOwnerName") not in apps and _num(d, "kCGWindowOwnerPID") not in OURS and (not only or n in only):
                _cf.CFArrayAppendValue(ids, n)
        img = fn(_cg.CGDisplayBounds(_cg.CGMainDisplayID()), ids, 8)
        return Shot(img) if img else None
    finally:
        _cf.CFRelease(infos)
        _cf.CFRelease(ids)


def capture_window(window_id: int, x: float, y: float, w: float, h: float) -> Shot | None:
    """Capture one window (points rect) without anything that covers it. None if macOS no longer offers this."""
    fn = getattr(_cg, "CGWindowListCreateImage", None) if capture_available() else None
    if fn is None:
        return None
    fn.restype, fn.argtypes = _VP, [_Rect, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    img = fn(_Rect(_Pt(x, y), _Size(w, h)), 8, window_id, 8)      # IncludingWindow only, best resolution
    return Shot(img) if img else None


def display_points() -> tuple[float, float]:
    r = _cg.CGDisplayBounds(_cg.CGMainDisplayID())
    return r.size.width, r.size.height

"""Direct macOS input and window listing through CoreGraphics (ctypes, no third-party deps).

Why: cua-driver's pixel click takes 1.4-2.5 s per call (it fronts the window and waits for the UI to settle);
a CGEvent click takes ~25 ms. Posting events needs the Accessibility / "post event" permission of the process
that launched us (the terminal or IDE); `available()` checks it and callers fall back to cua-driver otherwise.

All coordinates here are global display *points* with a top-left origin (the CGEvent / CGWindow space).
"""
from __future__ import annotations

import ctypes
import ctypes.util
import sys
import time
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
    _cf.CFNumberGetValue.restype = ctypes.c_bool
    _cf.CFNumberGetValue.argtypes = [_VP, ctypes.c_int, _VP]

_UTF8 = 0x08000100
# CGEventType
_MOVED, _LDOWN, _LUP, _RDOWN, _RUP, _LDRAG = 5, 1, 2, 3, 4, 6
_CLICK_STATE = 1            # kCGMouseEventClickState
_HID = 0                    # kCGHIDEventTap
FLAGS = {"shift": 0x20000, "ctrl": 0x40000, "option": 0x80000, "cmd": 0x100000, "fn": 0x800000}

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


def _post(ev: int | None) -> None:
    if not ev:
        raise RuntimeError("CGEvent 创建失败")
    _cg.CGEventPost(_HID, ev)
    _cf.CFRelease(ev)


def _mouse(kind: int, x: float, y: float, button: int = 0, click_state: int = 0, flags: int = 0) -> None:
    ev = _cg.CGEventCreateMouseEvent(None, kind, _Pt(x, y), button)
    if click_state:
        _cg.CGEventSetIntegerValueField(ev, _CLICK_STATE, click_state)
    if flags:
        _cg.CGEventSetFlags(ev, flags)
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


# ------------------------------------------------------------------ windows
def _cfstr(s: str) -> int:
    return _cf.CFStringCreateWithCString(None, s.encode(), _UTF8)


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

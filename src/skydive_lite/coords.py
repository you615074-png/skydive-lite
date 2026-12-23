"""Coordinate spaces (see docs/DESIGN.md §6.1).

raw     : numbers exactly as the model wrote them (its own convention: pixels, 0-1000, 0-1 ...)
model   : pixels of the image we sent  = raw * (sx, sy) from calibration
capture : pixels of the original screenshot = cua-driver desktop pixel space
point   : macOS logical points = capture / scale
"""
from __future__ import annotations

from .types import Capabilities, Frame

# Named conventions. "fitted" uses the calibrated sx/sy directly.
CONVENTIONS = ("pixel", "norm1000", "norm1")


class OutOfBounds(ValueError):
    pass


def convention_scale(mode: str, model_w: int, model_h: int) -> tuple[float, float]:
    if mode == "pixel":
        return 1.0, 1.0
    if mode == "norm1000":
        return model_w / 1000.0, model_h / 1000.0
    if mode == "norm1":
        return float(model_w), float(model_h)
    raise ValueError(f"unknown coordinate convention {mode!r}")


def raw_to_model(x: float, y: float, caps: Capabilities, frame: Frame) -> tuple[float, float]:
    if caps.coord_mode == "fitted":   # calibrated as a fraction of the image size, so it survives resizing/cropping
        sx, sy = caps.coord_sx * frame.model_w, caps.coord_sy * frame.model_h
    else:
        sx, sy = convention_scale(caps.coord_mode, frame.model_w, frame.model_h)
    return x * sx, y * sy


def model_to_capture(x: float, y: float, frame: Frame) -> tuple[int, int]:
    """Image pixels -> full-screen capture pixels (adds the crop offset). Rejects points outside the image."""
    cx = round(x * frame.capture_w / frame.model_w)
    cy = round(y * frame.capture_h / frame.model_h)
    if not (0 <= cx < frame.capture_w and 0 <= cy < frame.capture_h):
        raise OutOfBounds(f"坐标换算后为图片上的 ({x:.0f},{y:.0f})，超出了 {frame.model_w}x{frame.model_h} 的截图范围")
    return cx + frame.offset_x, cy + frame.offset_y


def valid_range_hint(caps: Capabilities, frame: Frame) -> str:
    if caps.coord_mode == "norm1000":
        return "坐标必须在 0~1000 之间（归一化）"
    if caps.coord_mode == "norm1":
        return "坐标必须在 0~1 之间（归一化）"
    return f"x 必须在 0~{frame.model_w - 1}、y 必须在 0~{frame.model_h - 1} 之间（截图像素）"


def raw_to_capture(x: float, y: float, caps: Capabilities, frame: Frame) -> tuple[int, int]:
    mx, my = raw_to_model(x, y, caps, frame)
    return model_to_capture(mx, my, frame)


def fit_scale(pairs: list[tuple[float, float]]) -> float:
    """Least-squares s for truth ≈ s * output, through the origin. pairs = [(output, truth), ...]."""
    num = sum(o * t for o, t in pairs)
    den = sum(o * o for o, _ in pairs)
    if den == 0:
        raise ValueError("cannot fit scale: all outputs are zero")
    return num / den


THUMB_W, THUMB_H = 160, 100


def _turns(v: list[int], step: int = 5) -> int:
    """How often the brightness along a line goes up and down again."""
    n = way = 0
    hi = lo = v[0]
    for x in v:
        hi, lo = max(hi, x), min(lo, x)
        if way <= 0 and x - lo >= step:
            way, hi, n = 1, x, n + 1
        elif way >= 0 and hi - x >= step:
            way, lo, n = -1, x, n + 1
    return n


def crowded(frame: Frame, x: float, y: float) -> bool:
    """Many little things side by side around this point (capture pixels): a seating plan, a calendar, tiny icons. A few
    pixels off is the neighbour there. Judged by the small grey picture: light and dark alternate in both directions."""
    t, r = frame.thumb, 12
    if not t or len(t) != THUMB_W * THUMB_H or not frame.capture_w or not frame.capture_h:
        return False
    cx = int((x - frame.offset_x) * THUMB_W / frame.capture_w)
    cy = int((y - frame.offset_y) * THUMB_H / frame.capture_h)
    xs, ys = range(max(0, cx - r), min(THUMB_W, cx + r + 1)), range(max(0, cy - r), min(THUMB_H, cy + r + 1))
    if len(xs) < r or len(ys) < r:
        return False
    rows = sorted(_turns([t[j * THUMB_W + i] for i in xs]) for j in ys)
    cols = sorted(_turns([t[j * THUMB_W + i] for j in ys]) for i in xs)
    return min(rows[len(rows) // 2], cols[len(cols) // 2]) >= 3

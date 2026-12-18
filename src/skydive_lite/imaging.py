"""Tiny stdlib-only imaging helpers: draw rectangles into a PNG, downscale/encode via macOS `sips`, average hash."""
from __future__ import annotations

import os
import struct
import subprocess
import tempfile
import zlib


class Canvas:
    """RGB canvas that can draw filled rectangles and encode to PNG. Enough for synthetic probe images."""

    def __init__(self, w: int, h: int, bg: tuple[int, int, int] = (235, 235, 235)):
        self.w, self.h = w, h
        self.px = bytearray(bytes(bg) * (w * h))

    def rect(self, x: int, y: int, w: int, h: int, rgb: tuple[int, int, int]) -> None:
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(self.w, x + w), min(self.h, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(rgb) * (x1 - x0)
        for yy in range(y0, y1):
            off = (yy * self.w + x0) * 3
            self.px[off:off + len(row)] = row

    def png(self) -> bytes:
        raw = bytearray()
        stride = self.w * 3
        for yy in range(self.h):
            raw.append(0)
            raw += self.px[yy * stride:(yy + 1) * stride]

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")


def png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def _sips(*args: str) -> None:
    p = subprocess.run(["sips", *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("sips failed: " + (p.stderr or p.stdout)[:300])


def model_size(w: int, h: int, max_edge: int, min_edge: int = 0) -> tuple[int, int, int | None]:
    """Target size for the model image: long edge clamped into [min_edge, max_edge]. Third value: sips -Z arg."""
    long = max(w, h)
    target = min(max_edge, max(long, min_edge)) if min_edge else min(max_edge, long)
    if target == long:
        return w, h, None
    r = target / long
    return round(w * r), round(h * r), target


def to_model_jpeg(png_path: str, max_edge: int = 1280, quality: int = 70, min_edge: int = 0) -> tuple[bytes, int, int]:
    """Resize so the long edge is within [min_edge, max_edge] and encode as JPEG. Returns (jpeg, w, h)."""
    w, h = png_size(open(png_path, "rb").read(32))
    mw, mh, z = model_size(w, h, max_edge, min_edge)
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "m.jpg")
        args = ["-s", "format", "jpeg", "-s", "formatOptions", str(quality)]
        if z:
            args += ["-Z", str(z)]
        _sips(*args, png_path, "--out", out)
        data = open(out, "rb").read()
    return data, mw, mh


def crop_png(src: str, dst: str, x: int, y: int, w: int, h: int) -> None:
    """Crop a PNG to the rectangle (x, y, w, h) in pixels. Note sips takes height/width and offsetY/offsetX."""
    _sips("-s", "format", "png", "-c", str(h), str(w), "--cropOffset", str(y), str(x), src, "--out", dst)


def thumbnail(png_path: str, w: int = 160, h: int = 100) -> bytes:
    """Grayscale w*h thumbnail, one byte per pixel. Used to detect whether the screen changed."""
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "t.bmp")
        _sips("-s", "format", "bmp", "-z", str(h), str(w), png_path, "--out", out)
        data = open(out, "rb").read()
    off = struct.unpack("<I", data[10:14])[0]
    bw, bh = struct.unpack("<ii", data[18:26])
    bpp = struct.unpack("<H", data[28:30])[0] // 8
    stride = (bw * bpp + 3) & ~3
    out_b = bytearray()
    for row in range(abs(bh)):
        base = off + row * stride
        for col in range(bw):
            b, g, r = data[base + col * bpp: base + col * bpp + 3]
            out_b.append((r * 299 + g * 587 + b * 114) // 1000)
    return bytes(out_b)


def changed_pixels(a: bytes, b: bytes, tol: int = 24) -> int:
    """How many thumbnail pixels differ by more than tol grey levels (len mismatch counts as fully changed)."""
    if len(a) != len(b):
        return max(len(a), len(b))
    return sum(1 for x, y in zip(a, b) if abs(x - y) > tol)

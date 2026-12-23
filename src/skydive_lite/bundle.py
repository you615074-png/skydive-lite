"""`skydive-lite install-app`: puts "Skydive Lite.app" into ~/Applications.

The app is a few files made on this Mac: a small launcher, an icon and an ad-hoc signature. Python and the code stay
where they are installed.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile

from . import __version__
from .helper import HelperError, build
from .helper.panel import SOURCE as PANEL

LAUNCHER = os.path.join(os.path.dirname(PANEL), "launcher.swift")
IDENT = "io.github.skydive-lite"


def _run(*argv: str) -> None:
    p = subprocess.run(argv, capture_output=True, text=True)
    if p.returncode:
        raise SystemExit(f"{os.path.basename(argv[0])} 失败：{(p.stderr or p.stdout).strip()[:300]}")


def icon(out: str) -> None:
    with tempfile.TemporaryDirectory(suffix=".iconset") as d:
        big = os.path.join(d, "icon_512x512@2x.png")
        _run(build(PANEL), "--icon", big)
        for size in (16, 32, 128, 256, 512):
            _run("sips", "-z", str(size), str(size), big, "--out", os.path.join(d, f"icon_{size}x{size}.png"))
            if size < 512:
                _run("sips", "-z", str(size * 2), str(size * 2), big, "--out", os.path.join(d, f"icon_{size}x{size}@2x.png"))
        _run("iconutil", "-c", "icns", d, "-o", out)


def install(folder: str = "~/Applications") -> str:
    folder = os.path.expanduser(folder)
    app = os.path.join(folder, "Skydive Lite.app")
    if os.path.exists(app):
        try:
            ours = plistlib.load(open(os.path.join(app, "Contents", "Info.plist"), "rb")).get("CFBundleIdentifier") == IDENT
        except (OSError, plistlib.InvalidFileException):
            ours = False
        if not ours:
            raise SystemExit(f"{app} 已经存在，而且不是这个程序装的，没有动它。")
    try:
        launcher = build(LAUNCHER)
    except HelperError as e:
        raise SystemExit(str(e)) from None
    src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    info = {"CFBundleIdentifier": IDENT, "CFBundleName": "Skydive Lite", "CFBundleDisplayName": "Skydive Lite",
            "CFBundleExecutable": "SkydiveLite", "CFBundleIconFile": "icon", "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": __version__, "CFBundleVersion": __version__, "LSMinimumSystemVersion": "14.0",
            "LSUIElement": True, "NSHighResolutionCapable": True, "CFBundleDevelopmentRegion": "zh_CN",
            "NSMicrophoneUsageDescription": "听你说的指令。语音在这台 Mac 上识别，不会上传。",
            "NSSpeechRecognitionUsageDescription": "把你说的指令变成文字，在这台 Mac 上完成。",
            "SkydivePython": sys.executable, "SkydiveSource": "" if "site-packages" in src else src}
    os.makedirs(folder, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".skydive-") as td:
        new = os.path.join(td, "Skydive Lite.app")
        os.makedirs(os.path.join(new, "Contents", "MacOS"))
        os.makedirs(os.path.join(new, "Contents", "Resources"))
        shutil.copy2(launcher, os.path.join(new, "Contents", "MacOS", "SkydiveLite"))
        icon(os.path.join(new, "Contents", "Resources", "icon.icns"))
        with open(os.path.join(new, "Contents", "Info.plist"), "wb") as f:
            plistlib.dump(info, f)
        _run("codesign", "--force", "--sign", "-", "--identifier", IDENT, new)
        if os.path.exists(app):
            shutil.rmtree(app)                  # checked above: an earlier version of this very app
        os.rename(new, app)
    return app

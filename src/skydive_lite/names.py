"""Chinese <-> English names of controls, read from the translation tables that ship with Mac apps.

People say "切到秒表" while the button says "Stopwatch". The app itself knows both names: macOS apps carry their texts
in every language (`*.loctable`, or `<lang>.lproj/*.strings`). We read the front app's own tables (~10 ms, once per
app), and merge those of all built-in apps into a common dictionary for web pages and apps without tables (~2.5 s,
once per macOS version, cached). Exact names only; nothing is guessed.
"""
from __future__ import annotations

import contextlib
import ctypes
import glob
import json
import os
import platform
import plistlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterator

CACHE_DIR = os.path.expanduser("~/.cache/skydive-lite")
COMMON_SOURCES = ("/System/Applications/*.app", "/System/Applications/Utilities/*.app", "/Applications/Safari.app",
                  "/System/Cryptexes/App/System/Applications/*.app", "/System/Library/CoreServices/Finder.app",
                  "/System/Library/Frameworks/AppKit.framework", "/System/Library/ExtensionKit/Extensions/*.appex")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_PAIR = re.compile(r'"((?:[^"\\]|\\.)*)"\s*=\s*"((?:[^"\\]|\\.)*)"\s*;')
Table = dict[str, Counter[str]]


def has_cjk(s: str) -> bool:
    return bool(_CJK.search(s))


def norm(s: str) -> str:
    return re.sub(r"[\s…。.·:：“”]+", " ", s).strip().lower()


def _strings(path: str) -> dict[str, str]:
    """A .strings file: property list, or the old `"key" = "text";` format."""
    with open(path, "rb") as f:
        raw = f.read(4_000_000)
    with contextlib.suppress(Exception):
        return plistlib.loads(raw)
    for enc in ("utf-16", "utf-8"):
        with contextlib.suppress(UnicodeError):
            return dict(_PAIR.findall(raw.decode(enc)))
    return {}


def _texts(bundle: str) -> Iterator[tuple[dict[str, str], dict[str, str]]]:
    """(English, Chinese) texts by key, one pair per table of the bundle."""
    res = next((r for r in (bundle + "/Contents/Resources", bundle + "/Versions/Current/Resources", bundle + "/Resources")
                if os.path.isdir(r)), "")
    for f in glob.glob(glob.escape(res) + "/*.loctable") if res else ():
        with contextlib.suppress(Exception), open(f, "rb") as fh:
            d = plistlib.load(fh)
            yield d.get("en") or {}, d.get("zh_CN") or d.get("zh-Hans") or {}
    zh = next((z for z in (f"{res}/zh-Hans.lproj", f"{res}/zh_CN.lproj") if res and os.path.isdir(z)), "")
    for f in glob.glob(glob.escape(zh) + "/*.strings") if zh else ():
        for en in ("en.lproj", "Base.lproj", "English.lproj"):
            if os.path.isfile(e := os.path.join(res, en, os.path.basename(f))):
                with contextlib.suppress(OSError):
                    yield _strings(e), _strings(f)
                break


def read_table(bundle: str) -> Table:
    """Both directions in one table: Chinese and English words cannot collide."""
    pairs = set()
    for en, zh in _texts(bundle):
        for k, e in en.items():
            z = zh.get(k)
            if (isinstance(e, str) and isinstance(z, str) and 0 < len(z) <= 12 and 0 < len(e) <= 40 and "%" not in e + z
                    and has_cjk(z) and not has_cjk(e)):
                pairs.add((norm(z), norm(e)))
    t: Table = defaultdict(Counter)
    for z, e in pairs:
        t[z][e] += 1
        t[e][z] += 1
    return dict(t)


def bundle_of(pid: int) -> str:
    """/Applications/X.app of a running process."""
    buf = ctypes.create_string_buffer(4096)
    with contextlib.suppress(OSError):
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf)) > 0:
            path = os.fsdecode(buf.value)
            i = path.find(".app/")
            return path[:i + 4] if i > 0 else ""
    return ""


class Names:
    def __init__(self, cache_dir: str = CACHE_DIR, sources: tuple[str, ...] = COMMON_SOURCES):
        self._cache = os.path.join(cache_dir, f"names-{platform.mac_ver()[0]}.json")
        self._sources = sources
        self._common: Table = {}
        self._own: dict[str, Table] = {}
        self._bundles: dict[int, str] = {}

    def load_common(self) -> None:
        """Slow the first time; call it from a background thread."""
        with contextlib.suppress(OSError, ValueError), open(self._cache, encoding="utf-8") as f:
            self._common = {k: Counter(v) for k, v in json.load(f).items()}
            return
        t: Table = defaultdict(Counter)
        for b in (b for s in self._sources for b in glob.glob(s)):
            for word, others in read_table(b).items():
                for o in others:
                    t[word][o] += 1             # in how many apps
        self._common = dict(t)
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(self._cache), exist_ok=True)
            with open(self._cache + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self._common, f, ensure_ascii=False)
            os.replace(self._cache + ".tmp", self._cache)

    def own(self, pid: int | None) -> Table:
        if not pid or pid < 0:
            return {}
        b = self._bundles.get(pid)
        if b is None:
            b = self._bundles[pid] = bundle_of(pid)
        if b not in self._own:
            self._own[b] = read_table(b) if b else {}
        return self._own[b]

    def others(self, word: str, pid: int | None = None) -> list[set[str]]:
        """Names of the same thing in the other language: from this app, then from the common dictionary."""
        w = norm(word)
        c = self._common.get(w) or Counter()
        top = max(c.values(), default=0)
        return [set(self.own(pid).get(w) or ()), {o for o, n in c.items() if n * 4 >= top}]

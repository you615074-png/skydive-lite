"""What was meant by what was heard: match recognised speech against the things one can say on this screen.

Recognisers write short commands down with the wrong characters ("点加号" -> "店家号", "点九" -> "碘酒"), but the sound
is right. So a short utterance is compared by pinyin with a small lexicon: the buttons on screen, keys, apps and stop
words. Long sentences are left alone; they go to the on-device or cloud model as heard.
"""
from __future__ import annotations

import contextlib
import itertools
import os
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .intent import (
    APP_NAMES,
    KEY_NAMES,
    LABEL_SYNONYMS,
    PRESSABLE,
    STOP_WORDS,
    fix_slips,
    is_exit,
    is_stop,
    normalize,
    quick_action,
)
from .names import has_cjk
from .types import Observation

DIGITS = "零一二三四五六七八九"
CLICK = {"dian", "tian", "lian", "bian", "nian", "mian", "jian", "yan", "yuan", "dan"}     # how "点" gets misheard
PRESS = {"an", "han", "huan"}                                                              # and "按"
_LEAD = re.compile(r"^(然后|接着|再|先)(?=.)")
_VERB = re.compile(r"点|按|敲|单击|双击|右键|打开|启动|切")
# worth a moment's wait: the speaker may go on ("删除…第三张照片"), and it cannot be taken back
_WEIGHTY = re.compile(r"删|发送|提交|付|购买|下单|清空|不保存|关机|重启|注销|delete|remove|send|submit|pay|buy|erase|"
                      r"discard|don.t save|empty|sign out|log out", re.IGNORECASE)
COMMON = {"左上角", "右上角", "左下角", "右下角", "左边", "右边", "上面", "下面", "中间", "乘以", "除以", "打开", "关掉", "切换到",
          "切到", "滚动", "输入", "搜索", "删掉", "取消", "复制", "第一", "第二", "第三", "上一页", "下一页", "上一步", "下一步",
          "标签页", "窗口", "按钮"}
SITES = ("GitHub", "YouTube", "Google", "ChatGPT", "Claude", "Gmail", "Bilibili", "Bing", "Wikipedia", "Amazon")
MAX_SYLLABLES = 9               # longer utterances are sentences, not commands
MAX_WORDS = 120                 # hints given to the recogniser


@dataclass
class Heard:
    """One utterance as heard by one or two recognisers. `others` are their less likely readings."""
    speech: str = ""
    dictation: str = ""
    others: list[str] = field(default_factory=list)

    @classmethod
    def from_segments(cls, speech: list[list[str]], dictation: list[list[str]]) -> Heard:
        best = ["".join(s[0] for s in segs if s).strip() for segs in (speech, dictation)]
        others: list[str] = []
        for segs in (dictation, speech):
            for combo in itertools.islice(itertools.product(*[s[:6] for s in segs if s]), 1, 200):
                others.append("".join(combo).strip())
        return cls(best[0], best[1], [o for o in dict.fromkeys(others) if o not in best])

    @property
    def texts(self) -> list[str]:
        return [t for t in dict.fromkeys((self.dictation, self.speech)) if t]

    def __add__(self, o: Heard) -> Heard:
        """The speaker paused and went on."""
        return Heard(join(self.speech, o.speech), join(self.dictation, o.dictation))


@lru_cache(maxsize=1)
def latin_names() -> tuple[str, ...]:
    """Apps on this Mac and well-known sites, as people say them ("Chrome", not "Google Chrome")."""
    apps = []
    for d in ("/Applications", os.path.expanduser("~/Applications")):
        with contextlib.suppress(OSError):
            apps += [f[:-4] for f in sorted(os.listdir(d)) if f.endswith(".app")]
    short = [a.removeprefix("Google ").removeprefix("Microsoft ") for a in apps]
    return tuple(dict.fromkeys(n for n in (*SITES, "Safari", *short) if re.fullmatch(r"[A-Za-z][\w ]{2,20}", n)))[:60]


def join(a: str, b: str) -> str:
    a, b = a.strip(), b.strip()
    if not a or not b:
        return a or b
    a = a.rstrip("。.，,")
    return a + ("" if has_cjk(a[-1]) or has_cjk(b[0]) else " ") + b


def up_or_down(text: str) -> str:
    """The direction words of a sentence, in order: "点上面那个" -> "上"."""
    return "".join(re.findall("[上下]", re.sub("一下|以下|以上", "", text)))


# ------------------------------------------------------------------ sound
@lru_cache(maxsize=8192)
def _syllable(ch: str) -> str:
    from .native import to_latin
    s = "".join(c for c in unicodedata.normalize("NFD", to_latin(ch)) if not unicodedata.combining(c))
    return s.strip().lower()


def pinyin(text: str) -> list[str] | None:
    """Toneless syllables; None if there is anything but Chinese characters and digits."""
    out = []
    for ch in text:
        if ch.isspace():
            continue
        if ch.isdigit() and ch.isascii():
            ch = DIGITS[int(ch)]
        if not has_cjk(ch):
            return None
        out.append(_syllable(ch))
    return out


def blur(syllable: str) -> str:
    """Merge sounds that many speakers and recognisers do not keep apart (zh/z, ing/in, ang/an...)."""
    s = re.sub(r"^([zcs])h", r"\1", syllable)
    return re.sub(r"(?<=[iea])ng$", "n", s)


def sound(text: str) -> tuple[str, ...] | None:
    p = pinyin(text)
    return tuple(blur(s) for s in p) if p else None


# ------------------------------------------------------------------ what can be said here
def spoken_names(e: Any, names: Any = None, pid: int | None = None) -> list[str]:
    """How people call this control in Chinese; its label if that is Chinese already."""
    label = (e.label or "").strip()
    if not label or len(label) > 40:
        return []
    out = [label] if len(label) <= 12 else []
    low = label.lower()
    if len(low) == 1 and low.isascii() and low.isdigit():
        out.append(DIGITS[int(low)])
    out += [zh for zh, en in LABEL_SYNONYMS.items() if low in en]
    if names is not None and not has_cjk(label):
        out += [n for group in names.others(label, pid) for n in sorted(group) if len(n) <= 8]
    return list(dict.fromkeys(out))


class Lexicon:
    def __init__(self, obs: Observation | None = None, names: Any = None):
        self.obs = obs
        self._buttons: dict[tuple[str, ...], dict[int, str]] = defaultdict(dict)    # sound -> element -> its name
        words: list[str] = []
        for e in obs.elements if obs is not None else ():
            if e.role in PRESSABLE and e.enabled:
                for n in spoken_names(e, names, obs.pid):
                    if s := sound(n):
                        self._buttons[s].setdefault(e.idx, n)
                    words.append("点" + n)
        self._keys = {s: k for k in KEY_NAMES if (s := sound(k))}
        self._apps = {s: a for a in APP_NAMES if (s := sound(a))}
        self._stops = {s for w in STOP_WORDS if (s := sound(w))}
        fixed = [*STOP_WORDS, *("按" + k for k in KEY_NAMES), *("打开" + a for a in APP_NAMES)]
        self.words = [*[w for w in dict.fromkeys(words) if has_cjk(w)][:MAX_WORDS], *[w for w in fixed if has_cjk(w)],
                      *latin_names()]

    # ---------------------------------------------------------------- one reading
    def _exact(self, text: str) -> str | None:
        if (a := quick_action(text, self.obs)) and a[0].kind == "type":
            return text.strip().rstrip("。")          # keeps its punctuation, but the last "。" is the recogniser's
        t = re.sub(r"^\W*[01]?\s*[.．点]\s*(\d)\W*$", r"点\1", text)  # "0.7": what "点七" can look like
        t = fix_slips(_LEAD.sub("", normalize(t)))
        return t if t and (is_exit(t) or is_stop(t) or quick_action(t, self.obs)) else None

    def _button(self, s: tuple[str, ...], verb: str) -> str | None:
        hits = self._buttons.get(s, {})
        return verb + next(iter(hits.values())) if len(hits) == 1 else None

    def _alike(self, text: str) -> str | None:
        """The command that sounds like this."""
        t = _LEAD.sub("", normalize(text))
        if len(t) <= 1 and text.strip(" 。") not in ("", t):      # "点吧": may be "点八", but then it needs other evidence
            return None
        p = pinyin(t)
        if not p or len(p) > MAX_SYLLABLES:
            return None
        s = tuple(blur(x) for x in p)
        if s in self._stops:
            return "停"
        if p[0] in CLICK:
            for skip in ((), ("ji",), ("yi", "xia")):               # 点…, 点击…, 点一下…
                if s[1:1 + len(skip)] == skip and (hit := self._button(s[1 + len(skip):], "点")):
                    return hit
        if p[0] in PRESS:
            if s[1:] in self._keys:
                return "按" + self._keys[s[1:]]
            if hit := self._button(s[1:], "点"):
                return hit
        if s[:2] == ("da", "kai") and s[2:] in self._apps:
            return "打开" + self._apps[s[2:]]
        return self._button(s, "点") if len(s) >= 2 else None

    # ---------------------------------------------------------------- all readings
    def command(self, heard: Heard) -> tuple[str, bool] | None:
        """(canonical command, at once) if the utterance is a simple command that works on this screen.

        Not at once: give the speaker a moment to go on, because only a less likely reading fits ("点击" ... "保存"),
        there is no verb ("保存" ... "到桌面"), it is text to type, or it cannot be taken back."""
        size = {t: len(normalize(t).replace(" ", "")) for t in (*heard.texts, *heard.others)}
        longest = max((size[t] for t in heard.texts), default=0)
        # one recogniser may drop words: "脸颊" of "脸颊有点红" sounds like "点加", but more was said
        whole = [t for t in size if size[t] >= longest - (longest > 3)]
        for match in (self._exact, self._alike):
            hits = {m for t in heard.texts if t in whole and (m := match(t))}
            if hits:
                return self._one(hits, True)
        if longest > 6:
            return None
        hits = {m for t in heard.others if t in whole and (m := self._exact(t) or self._alike(t))}
        return self._one(hits, False) if hits else None

    def _one(self, hits: set[str], certain: bool) -> tuple[str, bool] | None:
        """Different spellings of one action are fine; different actions are not."""
        def action(t: str) -> str:
            return "exit" if is_exit(t) else "stop" if is_stop(t) else repr(quick_action(t, self.obs) or t)
        if len({action(t) for t in hits}) != 1:
            return None
        text = min(hits, key=lambda t: (not _VERB.match(t), len(t), t))
        a = quick_action(text, self.obs)
        at_once = is_stop(text) or (_VERB.match(text) and not (a and a[0].kind == "type") and not _WEIGHTY.search(text))
        return text, bool(certain and at_once and not is_exit(text))

    # ---------------------------------------------------------------- sentences
    def sentence(self, heard: Heard) -> str:
        """The better of the two readings of a sentence: the one with more words that exist here."""
        a, b = self._mend(heard.speech), self._mend(heard.dictation)
        if not a or not b:
            return a or b
        return b if self._known(b) > self._known(a) and len(b) >= len(a.rstrip("。")) - 3 else a

    def _mend(self, text: str) -> str:
        """Slips that change the meaning of a sentence: 乘以 ("成以五"), the close button ("那个差点掉") and digit
        buttons ("那个酒帮我按一下")."""
        text = re.sub(r"(那个|这个|右上角的|左上角的|点)[差插查](?=[点关按]|号|$)", r"\1叉", text)
        text = re.sub(r"[成城程称承]以(?=\s*[\d零一二三四五六七八九十])", "乘以", text)
        if not re.search("[点按]", text):
            return text

        def digit(m: re.Match[str]) -> str:
            hits = self._buttons.get(sound(m.group(2)) or (), {})
            names = [n for n in hits.values() if n.isdigit()]
            return m.group(1) + (names[0] if len(hits) == 1 and names else m.group(2))
        return re.sub(r"(那个|这个|数字)([\u4e00-\u9fff])(?=[帮按点给]|$)", digit, text)

    def _known(self, text: str) -> int:
        t = text.lower().replace(" ", "")
        words = {n for hits in self._buttons.values() for n in hits.values() if len(n) > 1}
        words |= COMMON | set(APP_NAMES) | {v.lower().replace(" ", "") for v in (*APP_NAMES.values(), *latin_names())}
        return sum(len(w) for w in words if w in t)

"""On-device "which control does this mean?": exact names, positions, and a 0.8B vision model (llama.cpp).

Sits between the fast rules (intent.py) and the cloud model. It maps one spoken/typed instruction to one visible
control in ~0.3 s, or declines. It never plans. In order:
  1. name      - what is left of "切到盲文那一页" after peeling off verbs and filler is exactly a control's name,
                 in Chinese or English (names.py: "秒表" finds "Stopwatch")
  2. position  - "5 右边的数字": the named control's neighbour, computed from the layout
  3. look      - the model sees the picture and points; the point is snapped to the nearest control. On its own it
                 always points somewhere, even when the target is not on screen, so the chosen control is put back to
                 it as a yes/no question twice, by text alone and with the picture, and both must say yes clearly
Everything else (no clear yes, several steps, counting, risky buttons) goes to the cloud model.
Numbers behind the thresholds: docs/REALTIME_LOCAL.md.

The picture is fed ahead of time as its own chat turn while the user is idle, so an instruction costs only the few
tokens of its own turn. (The model is a hybrid recurrent network: it cannot resume in the middle of a turn.)
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .desktop import PRESS_ROLES
from .intent import _CN_DIGITS, LABEL_SYNONYMS
from .names import Names, has_cjk
from .names import norm as _norm
from .types import Action, Element, Frame, Observation, Target

MODEL_DIR = os.path.expanduser("~/.cache/skydive-lite/models/holo-3.1-0.8b-v1")
REPO = "https://huggingface.co/mradermacher/Holo-3.1-0.8B-v1-GGUF/resolve/main/"
FILES = {       # name -> (bytes, sha256). Weights only (Apache-2.0); no third-party code is run.
    "Holo-3.1-0.8B-v1.Q8_0.gguf": (812395136, "729cadc9390b62e3a1c27a026249694b3439b16eb8234c1c6706b0b72c3452ee"),
    "Holo-3.1-0.8B-v1.mmproj-f16.gguf": (204987200, "54078fbfef845f25dbdad5ff684d83da19c4e1ee51a0be993d6aace8abd5343e"),
}
IMAGE_TOKENS = 576              # 255 ms to take in a new picture; 1024 tokens: 437 ms for +1 point of accuracy
SURE_TEXT, SURE_PICTURE = 0.5, 2.0      # log-odds of "yes, this is the control the user wants"
IDLE_UNLOAD_S = 600             # free ~1.4 GB of memory after 10 minutes without an instruction

LOOK = ("You are Holo, a GUI grounding agent for computer-use automation. Given a screenshot and an instruction, "
        "locate the exact UI element to click. Return ONLY a JSON object {\"x\": int, \"y\": int} where x and y are "
        "integers in [0, 1000] normalized to the image with (0, 0) at the top-left corner.")
CHECK = ("You check whether a button matches what the user asked for. The user often speaks Chinese; button names may be "
         "Chinese or English. Answer yes or no.")

CANDIDATE_ROLES = {"AXButton", "AXImage", "AXRadioButton", "AXMenuButton", "AXTextField", "AXStaticText", "AXCheckBox",
                   "AXPopUpButton", "AXLink", "AXMenuItem", "AXTab", "AXSearchField", "AXDisclosureTriangle"}

# Never decided locally, however sure the model is: hard to undo or affecting other people.
RISKY = re.compile(
    r"删除|移除|移到废纸篓|废纸篓|抹掉|清倒|清空|发送|发出|提交|发布|付款|支付|购买|下单|结账|转账|发货|退出登录|注销|关机|重启|重新启动"
    r"|分区|不保存|不存储|放弃|格式化|卸载|还原|重置|拨打|呼叫|拉黑|举报|退订|授权|允许"
    r"|\b(delete|remove|erase|trash|send|submit|publish|post|pay|buy|purchase|order|checkout|transfer|sign ?out|log ?out"
    r"|shut ?down|restart|don.?t save|discard|format|uninstall|restore|reset|revert|call|block|report|unsubscribe|allow"
    r"|authorize|empty|partition|quit)\b", re.IGNORECASE)
# One click is not what is being asked for: questions, several steps, typing, arithmetic, changes to earlier requests.
NOT_ONE_CLICK = re.compile(
    r"[?？，,；;。]|什么|多少|怎么|为什么|哪|几个|是不是|有没有|告诉|看看|看一下|总结|翻译|解释|介绍|检查|查一下|查找|搜一下|搜索.{2,}|搜.{2,}|找"
    r"|(?<!计)算|写|输入|键入|打字|填|回复(?!全部)|改成|改为|(?<!切)换成|设成|设为|调到|调成|调[高低大小亮暗]|拖|滚|往下|往上|所有|(?<!回复)全部|每个|依次|然后|再|接着|之后|并且|并|直到|如果"
    r"|不要|别|先|停|等一下|不对|[加减乘除]以?\s*\d|\d\s*[+\-*/×÷]\s*\d"
    r"|\b(what|how|why|which|where|when|who|calculate|compute|write|type|enter|find|search for|tell|summari[sz]e"
    r"|translate|explain|then|and|all|every|scroll|drag|if|until|change .+ to|set .+ to)\b", re.IGNORECASE)


# Words around the name in "打开网页那一页的设置", "切到盲文", "Go to the Sound settings".
_LEAD = re.compile(r"^(?:请|麻烦|帮我|给我|我要|我想|你|把|将|去|来|再|就|到|进入|进到|进|打开|开一下|开|切换到|切换|切到|切|转到|跳到|回到|回|选中|选择|选一下"
                   r"|选|勾选|勾上|勾|点击|点开|点一下|点|按下|按一下|按|看一下|看|显示|用|那个|这个|那|这|左边|右边|上面|下面|上边|下边|顶部|底部"
                   r"|左上角|右上角|左下角|右下角|中间|的|按钮"
                   r"|(?:please|can you|click|press|tap|hit|open|show|select|choose|switch|go|to|on|the|a|an|into)\b)\s*", re.IGNORECASE)
_TAIL = re.compile(r"\s*(?:吧|啊|呀|一下|那一页|这一页|那页|页面|那一项|这一项|那项|一项|那一栏|那栏|栏目|标签页|标签|选项卡|选项|分类|那一类|那类"
                   r"|列表|菜单|按钮|按键|图标|设置|界面|模块|功能|那个|这个|那里|的|键"
                   r"|\b(?:button|tab|page|settings|section|category|menu|icon|key|option|link|please|item))$", re.IGNORECASE)
_DIRECTION = {"右边": "r", "右侧": "r", "右面": "r", "左边": "l", "左侧": "l", "左面": "l", "上面": "u", "上边": "u", "上方": "u",
              "下面": "d", "下边": "d", "下方": "d"}
_RELATIVE = re.compile(r"^(.+?)\s*(?:的)?(" + "|".join(_DIRECTION) + r")(?:紧挨着|挨着)?(?:的)?\s*(?:那|这|第)?(?:一)?(?:个|项|行|颗)?(?:的)?"
                       r"\s*(?:按钮|按键|数字|选项|图标|键|链接|东西|控件)?$")
# Counting and superlatives: small models guess here.
ORDINAL = re.compile(r"最(?:后|前|上|下|左|右|大|小)|第[一二三四五六七八九十\d]|倒数|\b(?:first|second|third|last|top-?most|bottom-?most)\b",
                     re.IGNORECASE)


def one_click(text: str) -> bool:
    """Could this instruction plausibly be satisfied by clicking one visible control?"""
    t = text.strip().strip("。.!！ ")
    return 0 < len(t) <= (24 if re.search(r"[\u4e00-\u9fff]", t) else 60) and not NOT_ONE_CLICK.search(t)


# ------------------------------------------------------------------ model files
def missing_files() -> list[str]:
    return [n for n, (size, _) in FILES.items()
            if not os.path.isfile(p := os.path.join(MODEL_DIR, n)) or os.path.getsize(p) != size]


def why_unavailable() -> str:
    if not shutil.which("llama-server"):
        return "没有找到 llama-server（brew install llama.cpp）"
    if missing_files():
        return "还没有下载模型文件（运行 skydive-lite local --download，约 1 GB）"
    return ""


def verify(path: str, sha: str) -> bool:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest() == sha


def download(base: str = REPO, log: Callable[[str], None] = print) -> None:
    """Fetch missing weight files with curl (resumable) and check their SHA-256."""
    os.makedirs(MODEL_DIR, exist_ok=True)
    for name in missing_files():
        size, sha = FILES[name]
        part = os.path.join(MODEL_DIR, name + ".part")
        log(f"下载 {name}（{size / 1e6:.0f} MB）…")
        if subprocess.run(["curl", "-L", "--fail", "-C", "-", "-o", part, base + name]).returncode != 0:
            raise RuntimeError(f"{name} 下载失败，重新运行会接着下")
        if not verify(part, sha):
            os.remove(part)
            raise RuntimeError(f"{name} 校验不通过，已删除，请重新下载")
        os.replace(part, os.path.join(MODEL_DIR, name))
    log("模型文件齐全，校验通过。")


# ------------------------------------------------------------------ server
class Server:
    """A private llama-server on a random local port. Slot 0 keeps the current picture, slot 1 answers text-only questions."""

    def __init__(self, image_tokens: int = IMAGE_TOKENS):
        self.image_tokens = image_tokens
        self.port = 0
        self._p: subprocess.Popen[bytes] | None = None

    @property
    def up(self) -> bool:
        return self._p is not None and self._p.poll() is None and self.port > 0

    def start(self, timeout: float = 40.0) -> bool:
        if self.up:
            return True
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        w, mm = (os.path.join(MODEL_DIR, n) for n in FILES)
        n = str(self.image_tokens)
        self._p = subprocess.Popen(
            ["llama-server", "-m", w, "--mmproj", mm, "--host", "127.0.0.1", "--port", str(port), "-c", "12288", "-np", "2",
             "-ngl", "99", "--jinja", "--image-min-tokens", n, "--image-max-tokens", n, "--checkpoint-min-step", "0",
             "--ctx-checkpoints", "4", "--cache-ram", "0", "--no-webui"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + timeout
        while time.monotonic() < end and self._p.poll() is None:
            with contextlib.suppress(OSError, http.client.HTTPException):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request("GET", "/health")
                ok = c.getresponse().status == 200
                c.close()
                if ok:
                    self.port = port
                    return True
            time.sleep(0.1)
        self.stop()
        return False

    def stop(self) -> None:
        self.port = 0
        if self._p is not None:
            self._p.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._p.wait(timeout=3)
            if self._p.poll() is None:
                self._p.kill()
            self._p = None


class _Slot:
    """Requests bound to one server slot, one at a time. A new connection each time: the server drops idle ones after a
    few seconds, and connecting to localhost costs nothing."""

    def __init__(self, server: Server, slot: int):
        self.server, self.slot = server, slot
        self.lock = threading.Lock()

    def chat(self, messages: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
        body = json.dumps({"temperature": 0, "cache_prompt": True, "id_slot": self.slot, "messages": messages,
                           "chat_template_kwargs": {"enable_thinking": False}, **params})
        with self.lock:
            c = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
            try:
                c.request("POST", "/v1/chat/completions", body, {"content-type": "application/json"})
                r = json.loads(c.getresponse().read())
            finally:
                c.close()
        if "choices" not in r:
            raise ValueError(str(r)[:200])
        return r["choices"][0]


# ------------------------------------------------------------------ deciding
@dataclass
class Decision:
    element: Element | None         # what to click, or None: ask the cloud model
    why: str = ""
    how: str = ""                   # name | position | look
    looked: str = ""                # control the picture points at
    sure: tuple[float, float] | None = None      # log-odds of the two yes/no checks (text, picture)
    ms: float = 0.0

    def action(self) -> Action | None:
        return Action("click", target=Target(element=self.element.idx)) if self.element is not None else None


def name_of(e: Element) -> str:
    return (e.label or e.value or "").strip()


def candidates(obs: Observation) -> list[Element]:
    return [e for e in obs.elements if e.role in CANDIDATE_ROLES and 0 < len(name_of(e)) < 48]


def nearest(els: list[Element], x: float, y: float) -> tuple[Element, float]:
    """Control at (or closest to) a point; vertical distance weighs more because rows are flat and wide."""
    def key(e: Element) -> tuple[float, float]:
        ex, ey, w, h = e.frame
        dx, dy = max(ex - x, 0, x - ex - w), max(ey - y, 0, y - ey - h)
        return (dx * dx + 9 * dy * dy) ** 0.5, w * h
    best = min(els, key=key)
    return best, key(best)[0]


def pressable_for(obs: Observation, e: Element) -> Element:
    """The control a piece of text or icon belongs to (smallest pressable element around it), else itself."""
    if e.role in PRESS_ROLES:
        return e
    cx, cy = e.center
    around = [p for p in obs.elements if p.role in PRESS_ROLES
              and p.frame[0] <= cx <= p.frame[0] + p.frame[2] and p.frame[1] <= cy <= p.frame[1] + p.frame[3]]
    return min(around, key=lambda p: p.frame[2] * p.frame[3], default=e)


def _part_of(a: str, b: str) -> bool:
    """One name is the other plus something ("Polar" / "Polar Log"): the small model mixes such controls up."""
    a, b = sorted((_norm(a), _norm(b)), key=len)
    if not a or a == b or (has_cjk(a) and len(a) < 2):
        return False
    return a in b if has_cjk(a) else re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", b) is not None


def cores(text: str) -> list[str]:
    """The instruction with surrounding verbs and filler peeled off step by step, longest first."""
    out, t = [], _norm(text)
    todo = [t]
    while todo:
        t = todo.pop(0)
        if not t or t in out:
            continue
        out.append(t)
        for rx in (_LEAD, _TAIL):
            u = rx.sub("", t, count=1).strip()
            if u and u != t:
                todo.append(u)
    return sorted(out, key=len, reverse=True)


def by_name(obs: Observation, els: list[Element], text: str, names: Names | None = None) -> list[Element]:
    """Controls whose name, in either language, is exactly what remains of the instruction; the longest match wins."""
    for c in cores(text):
        same = {c, *LABEL_SYNONYMS.get(c, [])}
        if len(c) == 1 and c in _CN_DIGITS:
            same.add(_CN_DIGITS[c])
        for known in [same, *(names.others(c, obs.pid) if names else [])]:
            hits = {t.idx: t for t in (pressable_for(obs, e) for e in els if _norm(name_of(e)) in known)}
            if hits:
                buttons = [t for t in hits.values() if t.role in PRESS_ROLES]
                return buttons or list(hits.values())
    return []


def neighbour(obs: Observation, els: list[Element], anchor: Element, way: str) -> Element | None:
    """The control directly next to `anchor` in a row or column."""
    ax, ay, aw, ah = anchor.frame
    best: tuple[float, Element] | None = None
    for e in {t.idx: t for t in (pressable_for(obs, x) for x in els)}.values():
        x, y, w, h = e.frame
        if e.idx == anchor.idx or (x <= ax and y <= ay and x + w >= ax + aw and y + h >= ay + ah):
            continue
        if way in "lr":
            overlap = min(ay + ah, y + h) - max(ay, y)
            gap = x - (ax + aw) if way == "r" else ax - (x + w)
            size, reach = min(ah, h), 3 * aw + 40
        else:
            overlap = min(ax + aw, x + w) - max(ax, x)
            gap = y - (ay + ah) if way == "d" else ay - (y + h)
            size, reach = min(aw, w), 3 * ah + 40
        if overlap > 0.5 * size and -4 <= gap <= reach and (best is None or gap < best[0]):
            best = gap, e
    return best[1] if best else None


class LocalModel:
    """`look=False`: names and positions only, for machines without the model files."""

    def __init__(self, server: Server | None = None, log: Callable[[str], None] = lambda s: None,
                 names: Names | None = None, look: bool = True):
        self.server = server or Server()
        self.log = log
        self.names = names or Names()
        self._eye, self._text = _Slot(self.server, 0), _Slot(self.server, 1)
        self._cv = threading.Condition()
        self._offer: Frame | None = None        # newest picture waiting to be taken in
        self._seen: bytes = b""                 # digest of the picture the server has taken in
        self._taking = threading.Lock()
        self._quit = threading.Event()
        self._last_use = time.monotonic()
        self._closed = False
        self.fed = 0
        self.feed_ms: list[float] = []
        threading.Thread(target=self.names.load_common, daemon=True).start()
        if look:
            threading.Thread(target=self._feeder, daemon=True).start()

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        self._quit.set()
        self.server.stop()

    @property
    def ready(self) -> bool:
        return self.server.up

    # ---------------------------------------------------------------- pictures
    def offer(self, frame: Frame | None) -> None:
        """Take this picture in soon (in the background). Only the newest one is kept."""
        if frame is None or not frame.jpeg:
            return
        with self._cv:
            self._offer = frame
            self._cv.notify_all()

    def wake(self) -> None:
        """An instruction arrived: (re)start the model if it was unloaded."""
        with self._cv:
            self._last_use = time.monotonic()
            self._cv.notify_all()

    def _feeder(self) -> None:
        while True:
            with self._cv:
                idle = time.monotonic() - self._last_use > IDLE_UNLOAD_S
                if self._closed:
                    return
                if idle and self.server.up:
                    self.log("== 本地小模型空闲 10 分钟，已释放内存；下一条指令会重新加载")
                    self.server.stop()
                    self._seen = b""
                if self.server.up and self._offer is None or idle:
                    self._cv.wait(5.0)
                    continue
                frame, self._offer = self._offer, None
            if not self.server.up:
                self._seen = b""
                if not self.server.start():
                    self.log("!! 本地小模型启动失败，这次会话里口语指令都交给云端")
                    return
                if self._closed:             # closed while starting
                    self.server.stop()
                    return
            if frame is not None:
                t = time.monotonic()
                with contextlib.suppress(OSError, http.client.HTTPException, ValueError):
                    self._take_in(frame)
                self._quit.wait(2 * (time.monotonic() - t))      # a playing video must not keep the GPU busy all the time

    def _turns(self, frame: Frame) -> list[dict[str, Any]]:
        img = "data:image/jpeg;base64," + base64.b64encode(frame.jpeg).decode()
        return [{"role": "system", "content": LOOK},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": img}},
                                             {"type": "text", "text": "This is the current screen."}]},
                {"role": "assistant", "content": "OK."}]

    def _take_in(self, frame: Frame) -> None:
        d = hashlib.blake2b(frame.jpeg, digest_size=16).digest()
        with self._taking:                      # if the feeder is on this very picture, wait for it instead of repeating
            if d == self._seen:
                return
            t = time.monotonic()
            self._eye.chat([*self._turns(frame), {"role": "user", "content": "Locate"}], max_tokens=1)
            self._seen = d
            self.fed += 1
            self.feed_ms.append((time.monotonic() - t) * 1000)

    # ---------------------------------------------------------------- questions
    def _look(self, frame: Frame, els: list[Element], text: str) -> tuple[Element | None, float]:
        c = self._eye.chat([*self._turns(frame), {"role": "user", "content": f"Locate the UI element for: {text}"}],
                           max_tokens=40, stop=["}"])
        m = re.search(r"(-?\d+(?:\.\d+)?)\D+(-?\d+(?:\.\d+)?)", c["message"]["content"])
        if not m:
            return None, 1e9
        return nearest(els, frame.offset_x + float(m[1]) / 1000 * frame.capture_w,
                       frame.offset_y + float(m[2]) / 1000 * frame.capture_h)

    def _yes(self, slot: _Slot, messages: list[dict[str, Any]]) -> float:
        """Log-odds of yes over no for a yes/no question."""
        c = slot.chat(messages, max_tokens=1, logprobs=True, top_logprobs=10)
        p: dict[str, float] = {}
        for t in reversed(c["logprobs"]["content"][0]["top_logprobs"]):
            p[t["token"].strip().lower()] = t["logprob"]
        return max(p.get("yes", -20.0), p.get("是", -20.0)) - max(p.get("no", -20.0), p.get("不", -20.0), p.get("否", -20.0))

    def _confirm(self, frame: Frame, text: str, name: str) -> tuple[float, float]:
        by_text: list[float] = []

        def ask() -> None:
            with contextlib.suppress(OSError, http.client.HTTPException, ValueError, KeyError):
                by_text.append(self._yes(self._text, [
                    {"role": "system", "content": CHECK},
                    {"role": "user", "content": f'User: "{text}"\nButton: "{name}"\nIs this the button the user wants?'}]))
        th = threading.Thread(target=ask, daemon=True)
        th.start()                                  # its own slot, so both questions run at once
        q = f'The user says "{text}". Is "{name}" the UI element to click? Answer yes or no.'
        by_picture = self._yes(self._eye, [*self._turns(frame), {"role": "user", "content": q}])
        th.join(5)
        return (by_text[0] if by_text else -20.0), by_picture

    def decide(self, text: str, obs: Observation) -> Decision:
        t0 = time.monotonic()
        d = self._decide(text, obs)
        d.ms = (time.monotonic() - t0) * 1000
        return d

    def _decide(self, text: str, obs: Observation) -> Decision:
        self.wake()
        if not one_click(text):
            return Decision(None, "不是一次点击能完成的")
        if RISKY.search(text):
            return Decision(None, "可能难以撤销，交给大模型")
        els = candidates(obs)
        if not els:
            return Decision(None, "没有读到控件")
        if (m := _RELATIVE.match(text.strip("。.!！ "))) and (anchor := by_name(obs, els, m[1], self.names)):
            if len(anchor) == 1 and (e := neighbour(obs, els, anchor[0], _DIRECTION[m[2]])) is not None:
                return self._checked(e, "position")
            return Decision(None, "位置说法有歧义")
        if ORDINAL.search(text):
            return Decision(None, "数第几个这类说法交给大模型")
        if (hits := by_name(obs, els, text, self.names)):
            return self._checked(hits[0], "name") if len(hits) == 1 else Decision(None, f"有 {len(hits)} 个同名控件")
        if obs.frame is None or not self.server.up:
            return Decision(None, "本地小模型还没准备好")
        with self._cv:
            self._offer = None                  # nothing newer may push this picture out while we ask about it
        try:
            self._take_in(obs.frame)
            el, _ = self._look(obs.frame, els, text)
            if el is None:
                return Decision(None, "没有得到答案")
            name = name_of(el)
            sure = self._confirm(obs.frame, text, name)
        except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
            return Decision(None, f"本地小模型出错：{str(e)[:80]}")
        if sure[0] <= SURE_TEXT or sure[1] <= SURE_PICTURE:
            return Decision(None, "没把握", looked=name, sure=sure)
        # every control carrying that name; plain text (a heading) does not compete with a button of the same name
        same = {t.idx: t for t in (pressable_for(obs, e) for e in els if name_of(e) == name)}
        buttons = [t for t in same.values() if t.role in PRESS_ROLES]
        if len(buttons or same) > 1:
            return Decision(None, f"有 {len(buttons or same)} 个同名控件", looked=name, sure=sure)
        if (twin := next((name_of(e) for e in els if e.role == el.role and _part_of(name_of(e), name)), "")):
            return Decision(None, f"和「{twin}」名字太像", looked=name, sure=sure)
        d = self._checked(buttons[0] if buttons else pressable_for(obs, el), "look")
        d.looked, d.sure = name, sure
        return d

    def find(self, name: str, obs: Observation) -> tuple[Element | None, str]:
        """The control a planned step means when none carries exactly that name; (None, nearest guess) if unsure."""
        self.wake()
        els = candidates(obs)
        if not els or obs.frame is None or not self.server.up:
            return None, ""
        with self._cv:
            self._offer = None
        try:
            el, _ = self._look(obs.frame, els, name)
            if el is None:
                return None, ""
            got = name_of(el)
            sure = self._confirm(obs.frame, "点" + name, got)
        except (OSError, http.client.HTTPException, ValueError, KeyError):
            return None, ""
        if sure[0] <= SURE_TEXT or sure[1] <= SURE_PICTURE:
            return None, f"最像的是「{got[:20]}」，但没把握"
        return pressable_for(obs, el), "看图"

    def _checked(self, e: Element, how: str) -> Decision:
        if RISKY.search(name_of(e)):
            return Decision(None, "可能难以撤销，交给大模型", how=how)
        return Decision(e, how=how)

"""On-device "which control does this mean?" with a 0.8B grounding model (llama.cpp), between the rules and the cloud.

It is only eyes and hands: it maps one spoken/typed instruction to one visible control in ~0.3 s, or declines.
On its own the model always points somewhere, even when the target is not on screen, so a control is returned only
when three independent answers line up:
  look    - it sees the picture and points; the point is snapped to the nearest control
  name    - it sees only the list of control names and must copy one of them (grammar constrained)
  visible - asked whether the thing is on screen at all, "yes" must beat "no" by a margin
Everything else (no agreement, several steps, risky buttons) goes to the cloud model.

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
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .desktop import PRESS_ROLES
from .types import Action, Element, Frame, Observation, Target

MODEL_DIR = os.path.expanduser("~/.cache/skydive-lite/models/holo-3.1-0.8b-v1")
REPO = "https://huggingface.co/mradermacher/Holo-3.1-0.8B-v1-GGUF/resolve/main/"
FILES = {       # name -> (bytes, sha256). Weights only (Apache-2.0); no third-party code is run.
    "Holo-3.1-0.8B-v1.Q8_0.gguf": (812395136, "729cadc9390b62e3a1c27a026249694b3439b16eb8234c1c6706b0b72c3452ee"),
    "Holo-3.1-0.8B-v1.mmproj-f16.gguf": (204987200, "54078fbfef845f25dbdad5ff684d83da19c4e1ee51a0be993d6aace8abd5343e"),
}
IMAGE_TOKENS = 576              # 255 ms to take in a new picture; 1024 tokens: 437 ms for +1 point of accuracy
VISIBLE_MARGIN = 1.5            # log-odds of "yes, it is on screen"
IDLE_UNLOAD_S = 600             # free ~2 GB of memory after 10 minutes without an instruction

LOOK = ("You are Holo, a GUI grounding agent for computer-use automation. Given a screenshot and an instruction, "
        "locate the exact UI element to click. Return ONLY a JSON object {\"x\": int, \"y\": int} where x and y are "
        "integers in [0, 1000] normalized to the image with (0, 0) at the top-left corner.")

CANDIDATE_ROLES = {"AXButton", "AXImage", "AXRadioButton", "AXMenuButton", "AXTextField", "AXStaticText", "AXCheckBox",
                   "AXPopUpButton", "AXLink", "AXMenuItem", "AXTab", "AXSearchField", "AXDisclosureTriangle"}

# Never decided locally, however sure the model is: hard to undo or affecting other people.
RISKY = re.compile(
    r"删除|移除|移到废纸篓|废纸篓|抹掉|清倒|清空|发送|发出|提交|发布|付款|支付|购买|下单|结账|转账|退出登录|注销|关机|重启|重新启动"
    r"|不保存|不存储|放弃|格式化|卸载|还原|重置|拨打|呼叫|拉黑|举报|退订|授权|允许"
    r"|\b(delete|remove|erase|trash|send|submit|publish|post|pay|buy|purchase|order|checkout|transfer|sign ?out|log ?out"
    r"|shut ?down|restart|don.?t save|discard|format|uninstall|restore|reset|revert|call|block|report|unsubscribe|allow"
    r"|authorize|empty|partition|quit)\b", re.IGNORECASE)
# One click is not what is being asked for: questions, several steps, typing, arithmetic, changes to earlier requests.
NOT_ONE_CLICK = re.compile(
    r"[?？，,；;。]|什么|多少|怎么|为什么|哪|几个|是不是|有没有|告诉|看看|看一下|总结|翻译|解释|介绍|检查|查一下|查找|搜一下|搜索.{2,}|搜.{2,}|找"
    r"|算|写|输入|键入|打字|填|回复|改成|改为|(?<!切)换成|设成|设为|调到|调成|拖|滚|往下|往上|翻到|所有|全部|每个|依次|然后|再|接着|之后|并且|并|直到|如果"
    r"|不要|别|先|停|等一下|不对|[加减乘除]以?\s*\d|\d\s*[+\-*/×÷]\s*\d"
    r"|\b(what|how|why|which|where|when|who|calculate|compute|write|type|enter|find|search for|tell|summari[sz]e"
    r"|translate|explain|then|and|all|every|scroll|drag|if|until|change .+ to|set .+ to)\b", re.IGNORECASE)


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
    """A private llama-server on a random local port. Slot 0 keeps the current picture, slot 1 the name lists."""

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
             "--no-webui"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
    """One keep-alive connection bound to one server slot (requests on it are serialized)."""

    def __init__(self, server: Server, slot: int):
        self.server, self.slot = server, slot
        self.lock = threading.Lock()
        self._c: http.client.HTTPConnection | None = None
        self._port = 0

    def chat(self, messages: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
        body = json.dumps({"temperature": 0, "cache_prompt": True, "id_slot": self.slot, "messages": messages,
                           "chat_template_kwargs": {"enable_thinking": False}, **params})
        with self.lock:
            if self._c is None or self._port != self.server.port:
                self._port = self.server.port
                self._c = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
            try:
                self._c.request("POST", "/v1/chat/completions", body, {"content-type": "application/json"})
                r = json.loads(self._c.getresponse().read())
            except (OSError, http.client.HTTPException, ValueError):
                self._c.close()
                self._c = None
                raise
        if "choices" not in r:
            raise ValueError(str(r)[:200])
        return r["choices"][0]


# ------------------------------------------------------------------ deciding
@dataclass
class Decision:
    element: Element | None         # what to click, or None: ask the cloud model
    why: str = ""
    looked: str = ""                # control the picture points at
    named: str = ""                 # control picked from the names
    visible: float = -99.0
    ms: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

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


class LocalModel:
    def __init__(self, server: Server | None = None, log: Callable[[str], None] = lambda s: None):
        self.server = server or Server()
        self.log = log
        self._eye, self._list = _Slot(self.server, 0), _Slot(self.server, 1)
        self._cv = threading.Condition()
        self._offer: Frame | None = None        # newest picture waiting to be taken in
        self._seen: bytes = b""                 # digest of the picture the server has taken in
        self._last_use = time.monotonic()
        self._closed = False
        self.fed = 0
        self.feed_ms: list[float] = []
        self._t = threading.Thread(target=self._feeder, daemon=True)
        self._t.start()

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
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
                with contextlib.suppress(OSError, http.client.HTTPException, ValueError):
                    self._take_in(frame)

    def _turns(self, frame: Frame) -> list[dict[str, Any]]:
        img = "data:image/jpeg;base64," + base64.b64encode(frame.jpeg).decode()
        return [{"role": "system", "content": LOOK},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": img}},
                                             {"type": "text", "text": "This is the current screen."}]},
                {"role": "assistant", "content": "OK."}]

    def _take_in(self, frame: Frame) -> None:
        d = hashlib.blake2b(frame.jpeg, digest_size=16).digest()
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
                           max_tokens=40)
        m = re.search(r"(-?\d+(?:\.\d+)?)\D+(-?\d+(?:\.\d+)?)", c["message"]["content"])
        if not m:
            return None, 1e9
        return nearest(els, frame.offset_x + float(m[1]) / 1000 * frame.capture_w,
                       frame.offset_y + float(m[2]) / 1000 * frame.capture_h)

    def _visible(self, frame: Frame, text: str) -> float:
        q = f'Is the UI element for "{text}" visible on this screen? Answer yes or no.'
        c = self._eye.chat([*self._turns(frame), {"role": "user", "content": q}], max_tokens=1, logprobs=True, top_logprobs=10)
        p = {t["token"].strip().lower(): t["logprob"] for t in reversed(c["logprobs"]["content"][0]["top_logprobs"])}
        return p.get("yes", -20.0) - p.get("no", -20.0)

    def _name(self, app: str, els: list[Element], text: str) -> str:
        labels = list(dict.fromkeys(name_of(e) for e in els))
        grammar = "root ::= (" + " | ".join(json.dumps(n, ensure_ascii=False) for n in labels) + ")"
        c = self._list.chat([
            {"role": "system", "content": f"You control the Mac app {app}. Buttons on screen:\n" + "\n".join(labels) +
             "\n\nThe user gives a command, often in Chinese. Reply with the exact name of the one button to click."},
            {"role": "user", "content": text}], max_tokens=24, grammar=grammar)
        return c["message"]["content"].strip()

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
        if obs.frame is None or not els:
            return Decision(None, "没有读到控件")
        if not self.server.up:
            return Decision(None, "本地小模型还没准备好")
        named: list[Any] = []

        def ask_name() -> None:
            with contextlib.suppress(OSError, http.client.HTTPException, ValueError):
                named.append(self._name(obs.shown_app or obs.app, els, text))
        th = threading.Thread(target=ask_name, daemon=True)
        th.start()                                   # its own slot: runs while the picture is being looked at
        try:
            self._take_in(obs.frame)
            el, dist = self._look(obs.frame, els, text)
            th.join(5)
            if el is None or not named:
                return Decision(None, "没有得到答案")
            d = Decision(None, looked=name_of(el), named=named[0], detail={"dist": round(dist, 1)})
            if d.looked != d.named:
                d.why = "看图和看名字的结论不一致"
                return d
            d.visible = self._visible(obs.frame, text)
        except (OSError, http.client.HTTPException, ValueError) as e:
            return Decision(None, f"本地小模型出错：{str(e)[:80]}")
        if d.visible <= VISIBLE_MARGIN:
            d.why = "不确定目标在不在屏幕上"
            return d
        target = pressable_for(obs, el)
        if RISKY.search(name_of(target)) or RISKY.search(d.looked):
            d.why = "可能难以撤销，交给大模型"
            return d
        same = Counter(pressable_for(obs, e).idx for e in els if name_of(e) == d.named)
        if len(same) > 1:
            d.why = f"有 {len(same)} 个同名控件"
            return d
        d.element = target
        return d

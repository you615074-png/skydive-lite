"""Realtime backend (EXPERIMENTAL, not yet verified against a live service — no key was available).

Speaks the OpenAI Realtime WebSocket protocol (GA event names), which several providers mirror:
  session.update -> conversation.item.create (input_text + input_image, function_call_output) -> response.create
  <- response.output_text.delta / response.function_call_arguments.done / response.done / error

Compared with chat completions it keeps one stateful session open, so each turn only uploads the *new* observation
(no re-sending of the history), and tool calls stream back as soon as each is complete. It implements the same
`chat_stream()` interface as OpenAICompat, so Agent and LiveSession use it unchanged.

Stdlib only: a minimal RFC 6455 client (text frames, ping/pong, close, fragmentation; client frames masked).
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import struct
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .providers import ChatResult, ProviderError, StreamAborted, parse_usage


# ------------------------------------------------------------------ websocket
def _mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(k, "little")).to_bytes(n, "little")


class WebSocket:
    def __init__(self, url: str, headers: dict[str, str], timeout: float = 60.0):
        u = urllib.parse.urlsplit(url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        raw = socket.create_connection((u.hostname, port), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) \
            if u.scheme == "wss" else raw
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        req = [f"GET {path} HTTP/1.1", f"Host: {u.hostname}", "Upgrade: websocket", "Connection: Upgrade",
               f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13", *[f"{k}: {v}" for k, v in headers.items()]]
        self.sock.sendall(("\r\n".join(req) + "\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ProviderError("websocket handshake: connection closed")
            head += chunk
        status_line, _, rest = head.partition(b"\r\n")
        if b" 101 " not in status_line:
            raise ProviderError(f"websocket handshake failed: {status_line.decode(errors='replace')} "
                                f"{rest[:300].decode(errors='replace')}")
        self._buf = head.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ProviderError("websocket closed by server")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_frame(self, opcode: int, payload: bytes) -> None:
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + _mask(payload, mask))

    def send_json(self, obj: dict[str, Any]) -> None:
        self.send_frame(0x1, json.dumps(obj, ensure_ascii=False).encode())

    def recv_json(self) -> dict[str, Any]:
        parts: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin, op, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if b2 & 0x80 else b""
            data = self._recv_exact(n)
            if mask:
                data = _mask(data, mask)
            if op == 0x9:
                self.send_frame(0xA, data)          # ping -> pong
                continue
            if op == 0x8:
                raise ProviderError("websocket closed: " + data[2:].decode(errors="replace"))
            if op in (0x1, 0x0):
                parts.append(data)
                if fin:
                    return json.loads(b"".join(parts).decode("utf-8"))

    def close(self) -> None:
        try:
            self.send_frame(0x8, b"")
        except OSError:
            pass
        self.sock.close()


class Conn(Protocol):
    def send_json(self, obj: dict[str, Any]) -> None: ...
    def recv_json(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


# ------------------------------------------------------------------ brain
def realtime_tools(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chat-completions tool specs -> realtime session tool specs (flattened)."""
    out = []
    for t in tool_specs:
        f = t.get("function", t)
        out.append({"type": "function", "name": f["name"], "description": f.get("description", ""),
                    "parameters": f.get("parameters", {"type": "object", "properties": {}})})
    return out


def _content_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    parts = []
    for p in content or []:
        if p.get("type") == "text":
            parts.append({"type": "input_text", "text": p["text"]})
        elif p.get("type") == "image_url":
            parts.append({"type": "input_image", "image_url": p["image_url"]["url"]})
    return parts


@dataclass
class RealtimeBrain:
    url: str                                  # e.g. wss://api.openai.com/v1/realtime?model=gpt-realtime
    api_key: str = ""
    model: str = "realtime"
    base_url: str = ""                        # for the capability cache key
    keep_images: int = 2
    headers: dict[str, str] = field(default_factory=dict)
    connect: Callable[[], Conn] | None = None  # injectable for tests
    _ws: Conn | None = field(default=None, repr=False)
    _sent: int = field(default=0, repr=False)            # history messages already uploaded
    _image_items: list[str] = field(default_factory=list, repr=False)
    _instructions: str = field(default="", repr=False)
    _seq: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        self.base_url = self.base_url or self.url

    # -------------------------------------------------- session
    def _open(self) -> Conn:
        if self.connect is not None:
            return self.connect()
        h = {"Authorization": f"Bearer {self.api_key}", **self.headers}
        return WebSocket(self.url, h)

    def reset(self) -> None:
        if self._ws is not None:
            self._ws.close()
        self._ws, self._sent, self._image_items, self._instructions = None, 0, [], ""

    def _ensure(self, system: str, tools: list[dict[str, Any]] | None) -> Conn:
        if self._ws is None:
            self._ws = self._open()
        if system != self._instructions:
            session: dict[str, Any] = {"type": "realtime", "instructions": system, "output_modalities": ["text"]}
            if tools:
                session["tools"] = realtime_tools(tools)
                session["tool_choice"] = "auto"
            self._ws.send_json({"type": "session.update", "session": session})
            self._instructions = system
        return self._ws

    def _item_id(self) -> str:
        self._seq += 1
        return f"sk_{self._seq}"

    def _upload(self, ws: Conn, messages: list[dict[str, Any]]) -> None:
        """Send history messages not yet in the server-side conversation."""
        body = [m for m in messages if m.get("role") != "system"]
        if self._sent > len(body):     # history was rebuilt by the caller: start a fresh conversation
            self.reset()
            ws = self._ensure(next((m["content"] for m in messages if m.get("role") == "system"), ""), None)
        for m in body[self._sent:]:
            role = m.get("role")
            if role == "user":
                iid = self._item_id()
                parts = _content_parts(m.get("content"))
                ws.send_json({"type": "conversation.item.create",
                              "item": {"id": iid, "type": "message", "role": "user", "content": parts}})
                if any(p["type"] == "input_image" for p in parts):
                    self._image_items.append(iid)
            elif role == "tool":
                ws.send_json({"type": "conversation.item.create",
                              "item": {"type": "function_call_output", "call_id": m.get("tool_call_id"),
                                       "output": str(m.get("content", ""))}})
            # assistant messages are the server's own output: already in its conversation
        self._sent = len(body)
        while len(self._image_items) > self.keep_images:   # sliding window of screenshots, server-side
            ws.send_json({"type": "conversation.item.delete", "item_id": self._image_items.pop(0)})

    # -------------------------------------------------- API used by Agent / probe
    def chat_stream(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
                    max_tokens: int = 1500, temperature: float | None = 0.0,
                    on_call: Callable[[dict[str, Any], str], None] | None = None,
                    should_abort: Callable[[], bool] | None = None) -> ChatResult:
        t0 = time.time()
        system = next((m["content"] for m in messages if m.get("role") == "system"), "")
        ws = self._ensure(system, tools)
        self._upload(ws, messages)
        ws.send_json({"type": "response.create", "response": {"max_output_tokens": max_tokens}})
        text: list[str] = []
        calls: list[dict[str, Any]] = []
        usage: dict[str, Any] = {}
        while True:
            if should_abort is not None and should_abort():
                ws.send_json({"type": "response.cancel"})
                self.reset()            # simplest consistent state after a cancel
                raise StreamAborted(ChatResult("".join(text), calls, parse_usage({}), time.time() - t0,
                                               "aborted"))
            ev = ws.recv_json()
            kind = ev.get("type", "")
            if kind in ("response.output_text.delta", "response.text.delta"):
                text.append(ev.get("delta", ""))
            elif kind == "response.function_call_arguments.done":
                c = {"id": ev.get("call_id") or f"call_{len(calls)}", "name": ev.get("name", ""),
                     "arguments": ev.get("arguments") or "{}"}
                calls.append(c)
                if on_call is not None:
                    on_call(c, "".join(text))
            elif kind == "response.output_item.done" and (ev.get("item") or {}).get("type") == "function_call":
                it = ev["item"]
                if all(c["id"] != it.get("call_id") for c in calls):   # servers that skip the args.done event
                    c = {"id": it.get("call_id"), "name": it.get("name", ""), "arguments": it.get("arguments", "{}")}
                    calls.append(c)
                    if on_call is not None:
                        on_call(c, "".join(text))
            elif kind == "response.done":
                r = ev.get("response") or {}
                u = r.get("usage") or {}
                usage = {"prompt_tokens": u.get("input_tokens", 0), "completion_tokens": u.get("output_tokens", 0),
                         "prompt_tokens_details": {"cached_tokens": (u.get("input_token_details") or {})
                                                   .get("cached_tokens", 0)}}
                break
            elif kind == "error":
                err = ev.get("error") or {}
                raise ProviderError(f"realtime error: {err.get('type')} {err.get('message')}")
        content = "".join(text)
        return ChatResult(content, calls, parse_usage(usage), time.time() - t0, "tool_calls" if calls else "stop",
                          {"role": "assistant", "content": content or None})

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             max_tokens: int = 1500, temperature: float | None = 0.0) -> ChatResult:
        """One-shot request in a fresh conversation (used by the capability probe)."""
        self.reset()
        try:
            return self.chat_stream(messages, tools=tools, max_tokens=max_tokens)
        finally:
            self.reset()

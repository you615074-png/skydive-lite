"""OpenAI-compatible Chat Completions client (stdlib only) and provider presets.

Any service exposing POST {base_url}/chat/completions with image_url content parts works.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .types import Usage

# Presets only fix base_url and the env var holding the key; model ids change too often to hard-code.
# Verify base URLs against each provider's current docs; every field can be overridden in config or on the CLI.
PRESETS: dict[str, dict[str, Any]] = {
    # `extra` goes into every request unless --extra or a profile says otherwise: thinking takes seconds per step
    "deepseek":    {"base_url": "https://api.deepseek.com", "api_key_env": "DEEPSEEK_API_KEY",
                    "extra": {"thinking": {"type": "disabled"}}},
    "qwen":        {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "api_key_env": "DASHSCOPE_API_KEY"},
    "qwen-intl":   {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "api_key_env": "DASHSCOPE_API_KEY"},
    "glm":         {"base_url": "https://open.bigmodel.cn/api/paas/v4", "api_key_env": "ZHIPUAI_API_KEY"},
    "kimi":        {"base_url": "https://api.moonshot.cn/v1", "api_key_env": "MOONSHOT_API_KEY"},
    "doubao":      {"base_url": "https://ark.cn-beijing.volces.com/api/v3", "api_key_env": "ARK_API_KEY"},
    "siliconflow": {"base_url": "https://api.siliconflow.cn/v1", "api_key_env": "SILICONFLOW_API_KEY"},
    "minimax":     {"base_url": "https://api.minimaxi.com/v1", "api_key_env": "MINIMAX_API_KEY"},
    "openrouter":  {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY"},
    "openai":      {"base_url": "https://api.openai.com/v1", "api_key_env": "OPENAI_API_KEY"},
    "ollama":      {"base_url": "http://localhost:11434/v1", "api_key_env": ""},
    "lmstudio":    {"base_url": "http://localhost:1234/v1", "api_key_env": ""},
    "vllm":        {"base_url": "http://localhost:8000/v1", "api_key_env": ""},
}

ENV_FILES = ("~/.config/skydive-lite/.env", "~/.hermes/.env")


class StreamAborted(RuntimeError):
    """chat_stream was cancelled by its should_abort callback (e.g. the user started speaking)."""

    def __init__(self, partial: ChatResult):
        super().__init__("stream aborted")
        self.partial = partial


class ProviderError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None, body: str = ""):
        super().__init__(msg)
        self.status = status
        self.body = body


def lookup_key(env_name: str) -> str:
    if not env_name:
        return ""
    v = os.environ.get(env_name, "").strip()
    if v:
        return v
    for p in ENV_FILES:
        p = os.path.expanduser(p)
        if os.path.exists(p):
            m = re.search(rf"^{re.escape(env_name)}=(.*)$", open(p, encoding="utf-8").read(), re.MULTILINE)
            if m and m.group(1).strip():
                return m.group(1).strip().strip('"').strip("'")
    return ""


def nearby(host: str) -> bool:
    """This Mac or a machine in the same private network, where plain http is usual."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith((".localhost", ".local", ".lan")) or "." not in host
    return ip.is_loopback or ip.is_private or ip.is_link_local


def redact(s: str, secret: str) -> str:
    return s.replace(secret, "***") if secret else s


@dataclass
class ChatResult:
    text: str
    tool_calls: list[dict[str, Any]]          # [{"id","name","arguments"(str)}]
    usage: Usage
    latency_s: float
    finish_reason: str | None = None
    raw_message: dict[str, Any] = field(default_factory=dict)


@dataclass
class OpenAICompat:
    base_url: str
    model: str
    api_key: str = ""
    extra: dict[str, Any] = field(default_factory=dict)    # merged into every request body
    timeout: float = 180.0
    max_retries: int = 3
    name: str = "openai-compat"

    _idle: list[http.client.HTTPConnection] = field(default_factory=list, repr=False)

    # ------------------------------------------------------------ requests
    def _body(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, max_tokens: int,
              temperature: float | None) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        body.update(self.extra)
        return body

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             max_tokens: int = 1500, temperature: float | None = 0.0) -> ChatResult:
        data = self._post("/chat/completions", self._body(messages, tools, max_tokens, temperature))
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError(f"unexpected response shape: {json.dumps(data)[:400]}") from e
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = fn.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args or {}, ensure_ascii=False)
            calls.append({"id": tc.get("id") or f"call_{len(calls)}", "name": fn.get("name", ""), "arguments": args})
        return ChatResult(text=content or "", tool_calls=calls, usage=parse_usage(data.get("usage") or {}),
                          latency_s=data.get("_latency", 0.0), finish_reason=choice.get("finish_reason"),
                          raw_message=msg)

    def chat_stream(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
                    max_tokens: int = 1500, temperature: float | None = 0.0,
                    on_call: Callable[[dict[str, Any], str], None] | None = None,
                    should_abort: Callable[[], bool] | None = None) -> ChatResult:
        """Streamed chat completion. `on_call(call, text_so_far)` fires as soon as each tool call is complete,
        so the caller can act while the model is still writing the next calls."""
        body = self._body(messages, tools, max_tokens, temperature)
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
        t0 = time.time()
        conn, resp = self._open("/chat/completions", body)
        text, reasoning, finish = [], [], None
        calls: list[dict[str, Any]] = []
        emitted = 0
        usage: dict[str, Any] = {}

        def emit_until(n: int) -> None:
            nonlocal emitted
            while emitted < n:
                c = calls[emitted]
                emitted += 1
                if on_call is not None:
                    on_call(c, "".join(text))

        try:
            for raw in resp:
                if should_abort is not None and should_abort():
                    conn.close()
                    raise StreamAborted(ChatResult(text="".join(text), tool_calls=calls[:emitted], usage=Usage(),
                                                   latency_s=time.time() - t0, finish_reason="aborted"))
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices") or []:
                    finish = ch.get("finish_reason") or finish
                    d = ch.get("delta") or {}
                    if d.get("content"):
                        text.append(d["content"] if isinstance(d["content"], str) else "")
                    if d.get("reasoning_content"):
                        reasoning.append(d["reasoning_content"])
                    for tc in d.get("tool_calls") or []:
                        i = tc.get("index")
                        if i is None:
                            i = len(calls) if (tc.get("id") and all(c["id"] != tc["id"] for c in calls)) else len(calls) - 1
                        while len(calls) <= i:
                            calls.append({"id": "", "name": "", "arguments": ""})
                        emit_until(i)                     # everything before index i is finished
                        fn = tc.get("function") or {}
                        c = calls[i]
                        c["id"] = c["id"] or tc.get("id") or f"call_{i}"
                        c["name"] = c["name"] or fn.get("name") or ""
                        args = fn.get("arguments")
                        if args is not None:
                            c["arguments"] += args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            self._release(conn)
        except StreamAborted:
            raise
        except BaseException:
            conn.close()
            raise
        emit_until(len(calls))
        content = "".join(text)
        msg: dict[str, Any] = {"role": "assistant", "content": content or None}
        if reasoning:
            msg["reasoning_content"] = "".join(reasoning)
        return ChatResult(text=content, tool_calls=calls, usage=parse_usage(usage), latency_s=time.time() - t0,
                          finish_reason=finish, raw_message=msg)

    # ------------------------------------------------------------ transport (keep-alive)
    def _new_conn(self) -> http.client.HTTPConnection:
        u = urllib.parse.urlsplit(self.base_url)
        if u.scheme != "https" and not nearby(u.hostname or ""):
            raise ProviderError(f"{u.hostname} 没有用 https：截图和 API Key 会在网上明文传输，不会发送。请换成 https 地址")
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        return cls(u.hostname or "", u.port, timeout=self.timeout)

    def _release(self, conn: http.client.HTTPConnection) -> None:
        if len(self._idle) < 4:
            self._idle.append(conn)
        else:
            conn.close()

    def _open(self, path: str, body: dict[str, Any]) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """POST with retries; returns the open connection and a 200 response (caller reads it, then releases)."""
        u = urllib.parse.urlsplit(self.base_url)
        url_path = (u.path.rstrip("/") + path) or path
        payload = json.dumps(body, ensure_ascii=False).encode()
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = "Bearer " + self.api_key
        delay = 2.0
        attempt = 0
        while True:
            reused = bool(self._idle)
            conn = self._idle.pop() if reused else self._new_conn()
            try:
                conn.request("POST", url_path, payload, headers)
                resp = conn.getresponse()
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                if reused:
                    continue                       # stale keep-alive socket: retry at once on a fresh one
                if attempt < self.max_retries:
                    attempt += 1
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise ProviderError(f"cannot reach {self.base_url}{path}: {e}") from None
            if resp.status == 200:
                return conn, resp
            text = redact(resp.read().decode("utf-8", "replace"), self.api_key)
            self._release(conn)
            if resp.status in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                attempt += 1
                ra = resp.getheader("retry-after")
                time.sleep(float(ra) if ra and ra.replace(".", "").isdigit() else delay)
                delay *= 2
                continue
            if resp.status == 400 and "stream_options" in body and "stream_options" in text:
                body = {k: v for k, v in body.items() if k != "stream_options"}   # some servers reject it
                payload = json.dumps(body, ensure_ascii=False).encode()
                continue
            raise ProviderError(f"HTTP {resp.status} from {self.base_url}{path}: {text[:600]}", resp.status, text)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        t0 = time.time()
        conn, resp = self._open(path, body)
        try:
            data = json.loads(resp.read().decode("utf-8"))
        except BaseException:
            conn.close()
            raise
        self._release(conn)
        data["_latency"] = time.time() - t0
        return data


def parse_usage(u: dict[str, Any]) -> Usage:
    inp = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    out = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    det = u.get("prompt_tokens_details") or {}
    cached = int(det.get("cached_tokens") or u.get("prompt_cache_hit_tokens") or u.get("cache_read_input_tokens") or 0)
    return Usage(input=inp, cached=cached, output=out)


def image_part(jpeg_or_png: bytes, mime: str = "image/jpeg") -> dict[str, Any]:
    import base64
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(jpeg_or_png).decode()}"}}

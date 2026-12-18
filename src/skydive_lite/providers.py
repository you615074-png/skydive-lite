"""OpenAI-compatible Chat Completions client (stdlib only) and provider presets.

Any service exposing POST {base_url}/chat/completions with image_url content parts works.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .types import Usage

# Presets only fix base_url and the env var holding the key; model ids change too often to hard-code.
# Verify base URLs against each provider's current docs; every field can be overridden in config or on the CLI.
PRESETS: dict[str, dict[str, str]] = {
    "deepseek":    {"base_url": "https://api.deepseek.com", "api_key_env": "DEEPSEEK_API_KEY"},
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

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             max_tokens: int = 1500, temperature: float | None = 0.0) -> ChatResult:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        body.update(self.extra)
        data = self._post("/chat/completions", body)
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

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = self.base_url.rstrip("/") + path
        payload = json.dumps(body, ensure_ascii=False).encode()
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = "Bearer " + self.api_key
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.loads(r.read().decode("utf-8"))
                data["_latency"] = time.time() - t0
                return data
            except urllib.error.HTTPError as e:
                text = redact(e.read().decode("utf-8", "replace"), self.api_key)
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    ra = e.headers.get("retry-after")
                    time.sleep(float(ra) if ra and ra.replace(".", "").isdigit() else delay)
                    delay *= 2
                    continue
                raise ProviderError(f"HTTP {e.code} from {url}: {text[:600]}", e.code, text) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < self.max_retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise ProviderError(f"cannot reach {url}: {e}") from None
        raise ProviderError("unreachable")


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

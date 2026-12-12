"""OpenAI-compatible chat clients for Groq, Gemini and Ollama (all free tiers / local).

One HTTP shape covers all three: POST {base_url}/chat/completions with `tools`. Differences are
captured as data in `ProviderSpec` (e.g. Ollama ignores `tool_choice`). Errors are classified so
the fallback chain can decide: transient (429/5xx/network) -> try another model; context too long
-> trim and retry the same model; auth -> disable the provider.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Final, Literal

import httpx
from pydantic import SecretStr

from inventory_agent_bridge.config import Settings

ErrorKind = Literal["transient", "context", "auth", "bad_request", "tool_args"]


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    name: str
    base_url: str
    key_field: str | None  # Settings attribute holding the API key
    supports_tool_choice: bool
    rpm: int  # pacing so we never trip the free tier's per-minute cap
    min_output_tokens: int = 0  # local reasoning models need room to think *and* answer


PROVIDERS: Final[dict[str, ProviderSpec]] = {
    "groq": ProviderSpec("groq", "https://api.groq.com/openai/v1", "groq_api_key", True, 25),
    "gemini": ProviderSpec(
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini_api_key",
        True,
        5,
    ),
    "ollama": ProviderSpec("ollama", "http://127.0.0.1:11434/v1", None, False, 600, 4096),
}


@dataclass(frozen=True, slots=True)
class ModelRef:
    provider: str
    model: str

    @classmethod
    def parse(cls, text: str) -> ModelRef:
        provider, sep, model = text.strip().partition(":")
        if not sep or provider not in PROVIDERS or not model:
            valid = ", ".join(PROVIDERS)
            raise ValueError(
                f"Bad model spec {text!r}: use <provider>:<model>, provider in {valid}"
            )
        return cls(provider, model)

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


class ProviderError(Exception):
    def __init__(self, kind: ErrorKind, message: str, retry_after_s: float = 0.0) -> None:
        self.kind = kind
        self.retry_after_s = retry_after_s
        super().__init__(message)


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


@dataclass
class ChatReply:
    message: dict[str, Any]
    usage: Usage
    model: ModelRef
    latency_s: float


@dataclass
class _Pacer:
    min_interval_s: float
    last: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def wait(self) -> float:
        async with self.lock:
            delay = self.last + self.min_interval_s - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self.last = time.monotonic()
            return max(0.0, delay)


class ChatClient:
    """Sends one chat-completions request to one provider/model."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http = http
        self._pacers: dict[str, _Pacer] = {}
        self.paced_s = 0.0  # total time spent waiting for our own pacing

    def has_key(self, ref: ModelRef) -> bool:
        spec = PROVIDERS[ref.provider]
        return spec.key_field is None or bool(self._key(spec).get_secret_value())

    def _key(self, spec: ProviderSpec) -> SecretStr:
        if spec.key_field is None:
            return SecretStr("ollama")
        value = getattr(self._settings, spec.key_field)
        return value if isinstance(value, SecretStr) else SecretStr("")

    async def complete(
        self,
        ref: ModelRef,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int = 1024,
    ) -> ChatReply:
        spec = PROVIDERS[ref.provider]
        pacer = self._pacers.setdefault(str(ref), _Pacer(60.0 / spec.rpm))
        self.paced_s += await pacer.wait()
        if ref.provider == "ollama" and ref.model.startswith("qwen3"):
            # qwen3 thinks by default; without this its reasoning can use the whole output
            # budget and return empty content (seen in the first local eval run).
            messages = [{"role": "system", "content": "/no_think"}, *messages]
        body: dict[str, Any] = {
            "model": ref.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max(max_tokens, spec.min_output_tokens),
        }
        if tools:
            body["tools"] = tools
            if spec.supports_tool_choice:
                body["tool_choice"] = "auto"
        started = time.monotonic()
        try:
            response = await self._http.post(
                f"{spec.base_url}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {self._key(spec).get_secret_value()}"},
                timeout=httpx.Timeout(120.0, connect=10.0),
            )
        except httpx.TransportError as exc:
            raise ProviderError(
                "transient", f"{ref}: network error {type(exc).__name__}", 2
            ) from None
        latency = time.monotonic() - started
        if response.status_code != httpx.codes.OK:
            raise _classify(ref, response)
        payload = response.json()
        choice = payload["choices"][0]["message"]
        usage = payload.get("usage") or {}
        return ChatReply(
            message=choice,
            usage=Usage(
                int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
            ),
            model=ref,
            latency_s=latency,
        )


def _classify(ref: ModelRef, response: httpx.Response) -> ProviderError:
    status = response.status_code
    text = response.text[:300]
    lowered = text.lower()
    retry = response.headers.get("retry-after")
    retry_s = float(retry) if retry and retry.replace(".", "", 1).isdigit() else 0.0
    if "tool_use_failed" in lowered or "tool call validation failed" in lowered:
        # The model produced arguments that violate the tool schema; the loop lets it retry.
        try:
            detail = str(response.json()["error"]["message"])[:300]
        except (ValueError, KeyError, TypeError):
            detail = text
        return ProviderError("tool_args", detail)
    if status in (401, 403):
        return ProviderError("auth", f"{ref}: HTTP {status} (check the API key)")
    if status == 413 or ("context" in lowered and ("length" in lowered or "window" in lowered)):
        return ProviderError("context", f"{ref}: request too large")
    if status == 429:
        return ProviderError("transient", f"{ref}: rate limited", retry_s or 20.0)
    if status >= 500:
        return ProviderError("transient", f"{ref}: HTTP {status}", retry_s or 5.0)
    if status == 404 or ("model" in lowered and "not" in lowered and "found" in lowered):
        return ProviderError("auth", f"{ref}: model not available")
    return ProviderError("bad_request", f"{ref}: HTTP {status}: {text}")

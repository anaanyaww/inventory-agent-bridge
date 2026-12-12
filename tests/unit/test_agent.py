from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client
from pydantic import SecretStr

from inventory_agent_bridge.agent import chain as chain_mod
from inventory_agent_bridge.agent.chain import ChainExhausted, ModelChain
from inventory_agent_bridge.agent.loop import _simplify_schema, openai_tools, run_agent
from inventory_agent_bridge.agent.providers import ChatClient, ModelRef, ProviderError
from inventory_agent_bridge.config import Settings
from inventory_agent_bridge.surface.server import build_server
from tests.support import wired_services

Reply = dict[str, Any] | tuple[int, dict[str, Any]]


def settings() -> Settings:
    return Settings(
        _env_file=None,
        groq_api_key=SecretStr("gsk_test"),
        gemini_api_key=SecretStr("gem_test"),
    )


def message(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {
        "choices": [{"message": msg}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }


def tool_call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
        "extra_content": {"google": {"thought_signature": "sig"}},
    }


class ScriptedLLM:
    """Serves queued replies per model and records every request body."""

    def __init__(self, script: dict[str, list[Reply]]) -> None:
        self.script = script
        self.bodies: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        queue = self.script.get(body["model"], [])
        if not queue:
            return httpx.Response(500, json={"error": "script exhausted"})
        item = queue.pop(0)
        if isinstance(item, tuple):
            return httpx.Response(item[0], json=item[1])
        return httpx.Response(200, json=item)


def make_chain(llm: ScriptedLLM, models: list[str]) -> tuple[ModelChain, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(llm.handler))
    client = ChatClient(settings(), http)
    client._pacers.clear()
    for ref in models:
        from inventory_agent_bridge.agent.providers import _Pacer

        client._pacers[ref] = _Pacer(0.0)
    return ModelChain(client, [ModelRef.parse(m) for m in models]), http


# ---------------------------------------------------------------- providers


def test_model_ref_parsing() -> None:
    ref = ModelRef.parse("ollama:qwen3:4b")
    assert (ref.provider, ref.model) == ("ollama", "qwen3:4b")
    assert str(ModelRef.parse("groq:openai/gpt-oss-120b")) == "groq:openai/gpt-oss-120b"
    with pytest.raises(ValueError, match="provider"):
        ModelRef.parse("openai:gpt-9")


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (429, {"error": "slow down"}, "transient"),
        (503, {"error": "busy"}, "transient"),
        (401, {"error": "bad key"}, "auth"),
        (404, {"error": "model not found"}, "auth"),
        (413, {"error": "too big"}, "context"),
        (400, {"error": "context length exceeded"}, "context"),
        (400, {"error": "weird"}, "bad_request"),
        (
            400,
            {"error": {"message": "tool call validation failed: bad", "code": "tool_use_failed"}},
            "tool_args",
        ),
    ],
)
async def test_error_classification(status: int, body: dict[str, Any], kind: str) -> None:
    llm = ScriptedLLM({"m": [(status, body)]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(llm.handler)) as http:
        client = ChatClient(settings(), http)
        with pytest.raises(ProviderError) as exc:
            await client.complete(ModelRef("groq", "m"), [], [])
    assert exc.value.kind == kind


async def test_ollama_omits_tool_choice_and_groq_sends_it() -> None:
    llm = ScriptedLLM({"a": [message("x")], "b": [message("y")]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(llm.handler)) as http:
        client = ChatClient(settings(), http)
        tools = [{"type": "function", "function": {"name": "t", "parameters": {}}}]
        await client.complete(ModelRef("ollama", "a"), [], tools)
        await client.complete(ModelRef("groq", "b"), [], tools)
    assert "tool_choice" not in llm.bodies[0]
    assert llm.bodies[1]["tool_choice"] == "auto"
    assert llm.bodies[1]["temperature"] == 0


def test_models_without_keys_are_skipped() -> None:
    no_keys = Settings(_env_file=None)
    client = ChatClient(no_keys, httpx.AsyncClient())
    chain = ModelChain(client, [ModelRef.parse("groq:x"), ModelRef.parse("ollama:y")])
    assert [str(m) for m in chain.models] == ["ollama:y"]
    with pytest.raises(ChainExhausted):
        ModelChain(client, [ModelRef.parse("groq:x")])


# ---------------------------------------------------------------- chain


async def test_chain_falls_back_on_rate_limit() -> None:
    llm = ScriptedLLM({"a": [(429, {"e": 1})], "b": [message("from b")]})
    chain, http = make_chain(llm, ["groq:a", "groq:b"])
    async with http:
        reply = await chain.complete([], [])
    assert reply.message["content"] == "from b"
    assert chain.fallbacks == 1


async def test_chain_disables_bad_model_for_session() -> None:
    llm = ScriptedLLM({"a": [(401, {"e": 1})], "b": [message("1"), message("2")]})
    chain, http = make_chain(llm, ["groq:a", "groq:b"])
    async with http:
        await chain.complete([], [])
        await chain.complete([], [])
    assert [b["model"] for b in llm.bodies] == ["a", "b", "b"]


async def test_chain_gives_up_when_waits_are_long(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ScriptedLLM({"a": [(429, {"e": 1})]})
    chain, http = make_chain(llm, ["groq:a"])
    monkeypatch.setattr(chain_mod, "MAX_IDLE_WAIT_S", 1.0)
    async with http:
        with pytest.raises(ChainExhausted, match="rate limited"):
            await chain.complete([], [])


async def test_context_error_is_not_a_fallback() -> None:
    llm = ScriptedLLM({"a": [(413, {"e": 1})], "b": [message("b")]})
    chain, http = make_chain(llm, ["groq:a", "groq:b"])
    async with http:
        with pytest.raises(ProviderError) as exc:
            await chain.complete([], [])
    assert exc.value.kind == "context"


# ---------------------------------------------------------------- schemas


def test_schema_simplifier_flattens_optional_and_drops_noise() -> None:
    schema = {
        "title": "args",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "sku": {
                "anyOf": [{"type": "string", "pattern": "^x"}, {"type": "null"}],
                "default": None,
            },
            "when": {"type": "string", "format": "date"},
            "id": {"type": "string", "format": "uuid"},
        },
    }
    assert _simplify_schema(schema) == {
        "type": "object",
        "properties": {
            "sku": {"type": "string", "pattern": "^x"},
            "when": {"type": "string", "format": "date"},
            "id": {"type": "string"},
        },
    }


# ---------------------------------------------------------------- full loop (fake Zoho)


async def run_scripted(
    tmp_path: Path, script: dict[str, list[Reply]], check: Callable[[Any, ScriptedLLM], None]
) -> None:
    llm = ScriptedLLM(script)
    chain, http = make_chain(llm, [f"groq:{m}" for m in script])
    async with http, wired_services(tmp_path / "s") as w, Client(build_server(w.services)) as mcp:
        result = await run_agent(
            "What is low on stock?", mcp=mcp, chain=chain, today=date(2026, 12, 12)
        )
    check(result, llm)


async def test_loop_calls_tools_and_answers(tmp_path: Path) -> None:
    script: dict[str, list[Reply]] = {
        "m": [
            message(tool_calls=[tool_call("get_low_stock_report", {"limit": 3})]),
            message("DT-TEE-002 is lowest."),
        ]
    }

    def check(result: Any, llm: ScriptedLLM) -> None:
        assert result.answer == "DT-TEE-002 is lowest."
        assert [t.name for t in result.tool_calls] == ["get_low_stock_report"]
        assert result.zoho_calls == 1
        assert (result.llm_calls, result.prompt_tokens, result.completion_tokens) == (
            2,
            200,
            10 * 2,
        )
        second = llm.bodies[1]["messages"]
        assert second[0]["content"].startswith("You are an inventory operations assistant")
        echoed = second[2]["tool_calls"][0]
        assert echoed["extra_content"] == {"google": {"thought_signature": "sig"}}
        tool_msg = second[3]
        assert tool_msg["role"] == "tool"
        assert "DT-TEE-002" in tool_msg["content"]
        assert result.error is None

    await run_scripted(tmp_path, script, check)


async def test_loop_records_tool_errors_and_step_limit(tmp_path: Path) -> None:
    looping: list[Reply] = [
        message(tool_calls=[tool_call("get_item", {"sku": "NOPE"})]) for _ in range(9)
    ]

    def check(result: Any, _llm: ScriptedLLM) -> None:
        assert result.error == "max_steps"
        assert len(result.tool_calls) == 8
        assert all(t.is_error for t in result.tool_calls)
        assert '"not_found"' in result.tool_calls[0].output

    await run_scripted(tmp_path, {"m": looping}, check)


async def test_openai_tool_conversion(tmp_path: Path) -> None:
    async with wired_services(tmp_path / "s") as w, Client(build_server(w.services)) as mcp:
        tools = await openai_tools(mcp)
    names = {t["function"]["name"] for t in tools}
    assert "get_low_stock_report" in names
    text = json.dumps(tools)
    assert "anyOf" not in text
    assert '"title"' not in text


async def test_loop_repairs_rejected_tool_arguments(tmp_path: Path) -> None:
    rejected = (
        400,
        {"error": {"message": "parameters did not match schema", "code": "tool_use_failed"}},
    )
    script: dict[str, list[Reply]] = {
        "m": [
            rejected,
            message(tool_calls=[tool_call("search_items", {"query": "kurta"})]),
            message("Three kurtas."),
        ]
    }

    def check(result: Any, llm: ScriptedLLM) -> None:
        assert result.error is None
        assert result.answer == "Three kurtas."
        assert result.arg_repairs == 1
        assert "rejected" in llm.bodies[1]["messages"][-1]["content"]

    await run_scripted(tmp_path, script, check)


async def test_local_qwen3_gets_no_think_and_room_to_answer() -> None:
    llm = ScriptedLLM({"qwen3:4b": [message("4")]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(llm.handler)) as http:
        await ChatClient(settings(), http).complete(
            ModelRef("ollama", "qwen3:4b"), [{"role": "user", "content": "2+2"}], []
        )
    body = llm.bodies[0]
    assert body["messages"][0] == {"role": "system", "content": "/no_think"}
    assert body["max_tokens"] == 4096

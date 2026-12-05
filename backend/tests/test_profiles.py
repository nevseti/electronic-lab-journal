"""Профиль запроса: что клиент модели кладёт в запрос, а что — нет.

Поддельный эндпоинт /chat/completions запоминает тело запроса — проверяем
ровно то, что уйдёт на сервер (как test_llm для эмбеддингов).
"""

import json

import httpx2
import pytest

from agent_rag.agent.core import FINAL_SCHEMA
from agent_rag.llm import ContextOverflow, LLMClient, estimate_tokens
from agent_rag.settings import RequestProfile, Settings
from test_llm import CFG

AGENT = RequestProfile(
    name="Агент", max_tokens=8192, temperature=0.2, top_p=0.8, top_k=20,
    repetition_penalty=1.0, presence_penalty=0.0, thinking="off",
)
TOOLS = [{"type": "function", "function": {"name": "search_rag", "description": "поиск",
          "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}}]
MESSAGES = [{"role": "user", "content": "где живёт коля?"}]


class FakeChat:
    def __init__(self):
        self.bodies: list[dict] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        return httpx2.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })


async def sent(profile, **chat_kwargs) -> dict:
    endpoint = FakeChat()
    client = LLMClient(CFG, "k", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint)),
                       profile=profile)
    try:
        await client.chat(chat_kwargs.pop("messages", MESSAGES), **chat_kwargs)
    finally:
        await client.close()
    return endpoint.bodies[0]


async def test_agent_profile_sends_sampling_and_vllm_extras():
    body = await sent(AGENT, tools=TOOLS, thinking=True)
    assert (body["temperature"], body["top_p"], body["presence_penalty"], body["max_tokens"]) == (0.2, 0.8, 0.0, 8192)
    # top_k и repetition_penalty — не из API OpenAI: vLLM берёт их из тела запроса
    assert (body["top_k"], body["repetition_penalty"]) == (20, 1.0)
    assert body["parallel_tool_calls"] is True
    # thinking="off" в профиле главнее просьбы вызова
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


async def test_empty_fields_are_not_sent_at_all():
    """«Умолчания сервера»: пустое поле — не передаём, а не передаём «ноль»."""
    body = await sent(RequestProfile(name="умолчания"), tools=TOOLS)
    for field in ("temperature", "top_p", "top_k", "presence_penalty", "repetition_penalty", "max_tokens"):
        assert field not in body


async def test_without_profile_request_is_as_in_agent_rag():
    body = await sent(None, thinking=False)
    assert set(body) == {"model", "messages", "chat_template_kwargs"}


@pytest.mark.parametrize(("mode", "asked", "enabled"), [
    ("off", True, False), ("on", False, True), ("request", True, True), ("request", False, False),
])
async def test_thinking_mode(mode, asked, enabled):
    body = await sent(AGENT.model_copy(update={"thinking": mode}), thinking=asked)
    assert ("chat_template_kwargs" in body) is (not enabled)


async def test_parallel_tool_calls_only_with_tools():
    assert "parallel_tool_calls" not in await sent(AGENT)
    body = await sent(AGENT.model_copy(update={"parallel_tool_calls": False}), tools=TOOLS)
    assert body["parallel_tool_calls"] is False


async def test_strict_schema_only_when_profile_asks_and_schema_given():
    body = await sent(AGENT, json_mode=True, schema=FINAL_SCHEMA)
    assert body["response_format"] == {"type": "json_object"}

    strict = AGENT.model_copy(update={"structured_output": "json_schema"})
    body = await sent(strict, json_mode=True, schema=FINAL_SCHEMA)
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"]["required"] == ["answer", "sources", "writes"]
    # без схемы (проверка связи и т. п.) — обычный JSON-режим
    assert (await sent(strict, json_mode=True))["response_format"] == {"type": "json_object"}


async def test_answer_budget_is_cut_to_fit_the_window():
    small = AGENT.model_copy(update={"context_window": 4000, "max_tokens": 3000})
    long_message = [{"role": "user", "content": "я" * 5000}]  # ~2000 токенов по оценке
    body = await sent(small, messages=long_message)
    expected = 4000 - small.margin - estimate_tokens(long_message)
    assert body["max_tokens"] == expected < 3000


async def test_request_that_cannot_fit_fails_before_the_server():
    tiny = AGENT.model_copy(update={"context_window": 2000})
    endpoint = FakeChat()
    client = LLMClient(CFG, "k", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint)), profile=tiny)
    with pytest.raises(ContextOverflow, match="не помещается"):
        await client.chat([{"role": "user", "content": "я" * 10000}])
    await client.close()
    assert endpoint.bodies == []  # до сервера не дошло


def test_margin_is_three_percent_by_default():
    assert RequestProfile(name="x", context_window=131072).margin == 3933  # как на странице с фото
    assert RequestProfile(name="x", context_window=131072, safety_margin=1000).margin == 1000


def test_packaged_profiles_are_valid_and_agent_is_active(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_DATA_DIR", raising=False)
    s = Settings(_env_file=None)
    assert s.llm.profile == "agent" and s.profile.temperature == 0.2
    defaults = s.profiles["server_defaults"]
    assert defaults.temperature is None and defaults.max_tokens is None and defaults.top_k == 0


def test_unknown_active_profile_is_a_settings_error(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM__PROFILE", "нет-такого")
    with pytest.raises(ValueError, match="нет профиля"):
        Settings(_env_file=None)

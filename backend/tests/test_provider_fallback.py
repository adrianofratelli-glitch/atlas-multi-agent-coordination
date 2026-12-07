import json
from unittest.mock import AsyncMock

import anthropic
import httpx
import pytest

from app.budget import TurnBudget
from app.config import Settings
from app.llm import LLMGateway, _circuits


async def mocked_gateway(monkeypatch, primary_status, response_status="completed"):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/messages"):
            return httpx.Response(primary_status, json={"type": "error", "error": {
                "type": "not_found_error" if primary_status == 404 else "api_error",
                "message": "test failure"}})
        return httpx.Response(200, json={"id": "r", "status": response_status, "output": [
            {"type": "function_call", "call_id": "t2", "name": "get_order",
             "arguments": '{"order_id":"PED-1001"}'}], "usage": {
                 "input_tokens": 100, "output_tokens": 10,
                 "input_tokens_details": {"cached_tokens": 80}}})

    client_class = httpx.AsyncClient
    settings = Settings(_env_file=None, grove_api_key="test-key",
                        grove_anthropic_base_url="https://gateway.example.mongodb.com/anthropic",
                        grove_chat_completions_url="https://gateway.example.mongodb.com/v1/chat/completions")
    gateway = LLMGateway(settings)
    await gateway.anthropic_client.close()
    gateway.anthropic_client = anthropic.AsyncAnthropic(
        api_key="test-key", base_url=settings.grove_anthropic_base_url, max_retries=0,
        http_client=client_class(transport=httpx.MockTransport(handler)))

    class MockedClient(client_class):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", MockedClient)
    monkeypatch.setattr("app.llm.asyncio.sleep", AsyncMock())
    _circuits.clear()
    return gateway, seen


async def call_tools(gateway):
    budget = TurnBudget(4000, {"a": 4000})
    response = await gateway.complete_tools(
        agent={"agent_key": "a", "model": "claude-sonnet-5-5", "fallback_model": "gpt-6.2-sol",
               "persona": "policy", "max_turn_tokens": 4000, "max_output_tokens": 512},
        static_context="", dynamic_context="", budget=budget,
        tools=[{"name": "get_order", "input_schema": {"type": "object", "properties": {}}}],
        messages=[{"role": "user", "content": "lookup"},
                  {"role": "assistant", "content": [{"type": "tool_use", "id": "t1",
                                                       "name": "get_order", "input": {}}]},
                  {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                  "content": "found"}]}])
    return response, budget


@pytest.mark.parametrize("status,attempts", [(404, 1), (500, 3), (429, 3)])
async def test_real_transport_switch_preserves_tools_history_and_accounting(monkeypatch, status, attempts):
    gateway, seen = await mocked_gateway(monkeypatch, status)
    try:
        response, budget = await call_tools(gateway)
        assert response.stop_reason == "tool_use"
        assert response.content[0].input == {"order_id": "PED-1001"}
        assert len(seen) == attempts + 1
        body = json.loads(seen[-1].content)
        assert seen[-1].url.path == "/v1/responses"
        assert seen[-1].headers["x-api-key"] == "test-key"
        assert not body["store"]
        assert body["input"][-1] == {"type": "function_call_output", "call_id": "t1", "output": "found"}
        assert budget.llm_calls[-1]["fallback"]
        assert budget.llm_calls[-1]["protocol"] == "responses"
        assert budget.llm_calls[-1]["input_tokens"] == 20
        assert budget.llm_calls[-1]["cache_read_tokens"] == 80
        assert all(c["status"] == "error" for c in budget.llm_calls[:-1])
    finally:
        await gateway.anthropic_client.close()


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_bad_request_and_auth_fail_closed_without_fallback(monkeypatch, status):
    gateway, seen = await mocked_gateway(monkeypatch, status)
    try:
        response, _ = await call_tools(gateway)
        assert response is None
        assert len(seen) == 1
    finally:
        await gateway.anthropic_client.close()


async def test_incomplete_fallback_never_returns_a_tool(monkeypatch):
    gateway, _ = await mocked_gateway(monkeypatch, 404, response_status="incomplete")
    try:
        response, budget = await call_tools(gateway)
        assert response is None
        assert budget.llm_calls[-1]["status"] == "incomplete"
        assert budget.llm_calls[-1]["usage_known"]
    finally:
        await gateway.anthropic_client.close()

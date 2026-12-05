import asyncio
import json
from contextlib import aclosing

import httpx
import anyio
import pytest
from langchain_core.output_parsers import StrOutputParser
from openai import AsyncOpenAI, APIStatusError

from agent_core.langchain_model import ProviderChatModel
from agent_core.llm_provider import DashScopeProvider, DeepSeekProvider, ZhipuProvider


def attach_transport(provider, handler):
    clients = []

    def create_client():
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(http_client)
        return AsyncOpenAI(
            api_key="test-key", base_url=provider.base_url, http_client=http_client, timeout=1, max_retries=0
        )

    provider._get_client = create_client
    return clients


def completion(content="answer"):
    return {
        "id": "test",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }


def frame(delta=None, *, choices=None):
    payload = {
        "id": "test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test-model",
        "choices": choices if choices is not None else [{"index": 0, "delta": delta or {}, "finish_reason": None}],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,model,path",
    [
        (DashScopeProvider, "qwen-max", "/compatible-mode/v1/chat/completions"),
        (ZhipuProvider, "glm-4", "/api/paas/v4/chat/completions"),
        (DeepSeekProvider, "deepseek-flash", "/chat/completions"),
    ],
)
async def test_native_client_uses_provider_path_and_preserves_token_parameter(kind, model, path):
    provider = kind(model=model, api_key="test-key")
    requests = []

    async def handle(request):
        requests.append(request)
        return httpx.Response(200, json=completion())

    clients = attach_transport(provider, handle)
    chain = ProviderChatModel(provider=provider).bind(max_tokens=123, temperature=0.2) | StrOutputParser()
    assert await chain.ainvoke([{"role": "user", "content": "hello"}]) == "answer"
    assert requests[0].url.path == path
    body = json.loads(requests[0].content)
    assert body["model"] == model
    assert body["max_tokens"] == 123 and "max_completion_tokens" not in body
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy,thinking", [("deepseek-chat", "disabled"), ("deepseek-reasoner", "enabled")])
async def test_retired_deepseek_names_preserve_mode_at_transport_boundary(legacy, thinking):
    provider = DeepSeekProvider(model=legacy, api_key="test-key")

    async def handle(request):
        body = json.loads(request.content)
        assert body["model"] == "deepseek-flash"
        assert body["thinking"] == {"type": thinking}
        return httpx.Response(200, json=completion())

    attach_transport(provider, handle)
    assert await provider.chat([{"role": "user", "content": "hi"}]) == "answer"
    assert provider.model == legacy


class TestStream(httpx.AsyncByteStream):
    __test__ = False

    def __init__(self, *, wait=False):
        self.closed = asyncio.Event()
        self.waiting = asyncio.Event()
        self.wait = wait

    async def __aiter__(self):
        yield frame({"content": ""})
        yield frame({"reasoning_content": "private reasoning"})
        yield frame({"content": "part-1"})
        if self.wait:
            self.waiting.set()
            await asyncio.Event().wait()
        yield frame({"content": "part-2"})
        yield frame(choices=[])
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        await anyio.sleep(0)
        self.closed.set()


@pytest.mark.asyncio
async def test_stream_skips_empty_reasoning_and_usage_frames():
    provider, body = DashScopeProvider(api_key="test-key"), TestStream()
    attach_transport(
        provider, lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
    )
    chunks = [part async for part in provider.chat_stream([{"role": "user", "content": "hi"}])]
    assert chunks == ["part-1", "part-2"]
    assert body.closed.is_set()


@pytest.mark.asyncio
async def test_reasoning_only_stream_is_not_saved_as_a_successful_empty_answer():
    class ReasoningOnly(TestStream):
        async def __aiter__(self):
            yield frame({"reasoning_content": "private reasoning"})
            yield b"data: [DONE]\n\n"

    provider, body = DashScopeProvider(api_key="test-key"), ReasoningOnly()
    attach_transport(
        provider, lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
    )
    with pytest.raises(RuntimeError, match="no answer text"):
        _ = [part async for part in provider.chat_stream([{"role": "user", "content": "hi"}])]
    assert body.closed.is_set()


@pytest.mark.asyncio
async def test_cancellation_closes_real_sdk_response_without_replacing_cancelled_error():
    provider, body = DeepSeekProvider(api_key="test-key"), TestStream(wait=True)
    clients = attach_transport(
        provider, lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
    )
    chain = ProviderChatModel(provider=provider) | StrOutputParser()
    async with aclosing(chain.astream([{"role": "user", "content": "hi"}])) as stream:
        assert await anext(stream) == "part-1"
        pending = asyncio.create_task(anext(stream))
        await asyncio.wait_for(body.waiting.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    await asyncio.wait_for(body.closed.wait(), 1)
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_asgi_style_cancel_scope_allows_awaiting_response_cleanup():
    provider, body = DeepSeekProvider(api_key="test-key"), TestStream(wait=True)
    clients = attach_transport(
        provider, lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)
    )

    async def consume():
        async with aclosing(provider.chat_stream([{"role": "user", "content": "hi"}])) as stream:
            async for _ in stream:
                pass

    async with anyio.create_task_group() as group:
        group.start_soon(consume)
        await asyncio.wait_for(body.waiting.wait(), 1)
        group.cancel_scope.cancel()
    assert body.closed.is_set()
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["chat", "embedding"])
async def test_cancellation_before_response_finishes_client_transport_cleanup(method):
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def handle(request):
        started.set()
        await asyncio.Event().wait()

    class Transport(httpx.MockTransport):
        async def aclose(self):
            await anyio.sleep(0)
            cleaned.set()

    provider = DashScopeProvider(api_key="test-key")
    client = httpx.AsyncClient(transport=Transport(handle))
    provider._get_client = lambda: AsyncOpenAI(
        api_key="test-key", base_url=provider.base_url, http_client=client, max_retries=0
    )

    async def call():
        if method == "chat":
            await provider.chat([{"role": "user", "content": "hi"}])
        else:
            await provider.embedding(["hi"])

    async with anyio.create_task_group() as group:
        group.start_soon(call)
        await asyncio.wait_for(started.wait(), 1)
        group.cancel_scope.cancel()
    assert cleaned.is_set() and client.is_closed


@pytest.mark.asyncio
async def test_provider_failure_is_not_retried_or_replaced_with_answer():
    provider, calls = DashScopeProvider(api_key="test-key"), []

    async def handle(request):
        calls.append(request)
        return httpx.Response(503, json={"error": {"message": "unavailable", "type": "server_error"}})

    clients = attach_transport(provider, handle)
    with pytest.raises(APIStatusError):
        await provider.chat([{"role": "user", "content": "hi"}])
    assert len(calls) == 1
    assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_dashscope_embeddings_keep_configured_model_and_input_order():
    from agent_core.llm_provider import settings

    provider = DashScopeProvider(api_key="test-key")

    async def handle(request):
        body = json.loads(request.content)
        assert request.url.path == "/compatible-mode/v1/embeddings"
        assert body["model"] == settings.QWEN_EMBEDDING_MODEL
        assert body["input"] == ["one", "two"]
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": body["model"],
                "data": [
                    {"object": "embedding", "index": 1, "embedding": [2.0, 0.0]},
                    {"object": "embedding", "index": 0, "embedding": [1.0, 0.0]},
                ],
                "usage": {"prompt_tokens": 2, "total_tokens": 2},
            },
        )

    attach_transport(provider, handle)
    assert await provider.embedding(["one", "two"]) == [[1.0, 0.0], [2.0, 0.0]]

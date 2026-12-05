"""Async provider contract backed by official OpenAI-compatible HTTP APIs."""

from abc import ABC, abstractmethod
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from anyio import CancelScope
import httpx
from openai import AsyncOpenAI

from core.config import get_settings

settings = get_settings()


async def _cancellable_io(awaitable):
    """Translate ASGI level cancellation into one cancellation owned by the SDK.

    OpenAI/httpx cleanup contains awaits. Repeated AnyIO cancellation would
    interrupt that cleanup after a response has already marked itself closed.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.cancel()
        with CancelScope(shield=True):
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise


class BaseLLMProvider(ABC):
    @abstractmethod
    async def chat(self, messages: list[dict], **kwargs) -> str: ...

    @abstractmethod
    async def chat_stream(self, messages: list[dict], **kwargs):
        yield ""

    @abstractmethod
    async def embedding(self, texts: list[str]) -> list[list[float]]: ...


class AsyncCompatibleProvider(BaseLLMProvider):
    """Own each async client/stream within its calling API or Celery event loop."""

    BASE_URL: str
    KEY_SETTING: str
    MODEL_SETTING: str
    URL_SETTING: str

    def __init__(self, model: str | None = None, api_key: str | None = None):
        self.model = model or getattr(settings, self.MODEL_SETTING)
        self.api_key = api_key or getattr(settings, self.KEY_SETTING)
        self.base_url = getattr(settings, self.URL_SETTING) or self.BASE_URL
        if not self.api_key:
            raise ValueError(f"Configure {self.KEY_SETTING} before calling the model service")

    def _get_client(self) -> AsyncOpenAI:
        seconds = settings.LLM_REQUEST_TIMEOUT_SECONDS
        return AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=httpx.Timeout(seconds, connect=min(seconds, 10)),
            max_retries=0,
        )

    def _request_parameters(self, kwargs: dict) -> dict:
        return {"model": self.model, **kwargs}

    @asynccontextmanager
    async def _client_scope(self):
        stack = AsyncExitStack()
        try:
            client = await stack.enter_async_context(self._get_client())
            yield client, stack
        finally:
            # ASGI disconnects use level cancellation: shield cleanup awaits too.
            with CancelScope(shield=True):
                await stack.aclose()

    async def chat(self, messages: list[dict], **kwargs) -> str:
        async with self._client_scope() as (client, _):
            response = await _cancellable_io(
                client.chat.completions.create(messages=messages, **self._request_parameters(kwargs))
            )
        content = response.choices[0].message.content if response.choices else None
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("Model service returned no answer text")
        return content

    async def chat_stream(self, messages: list[dict], **kwargs):
        async with self._client_scope() as (client, stack):
            stream = await _cancellable_io(
                client.chat.completions.create(
                    messages=messages,
                    stream=True,
                    **self._request_parameters(kwargs),
                )
            )
            await stack.enter_async_context(stream)
            iterator = stream.__aiter__()
            has_answer = False
            while True:
                try:
                    chunk = await _cancellable_io(anext(iterator))
                except StopAsyncIteration:
                    break
                content = chunk.choices[0].delta.content if chunk.choices else None
                if isinstance(content, str) and content:
                    has_answer = has_answer or bool(content.strip())
                    yield content
            if not has_answer:
                raise RuntimeError("Model service returned no answer text")

    async def _embed(self, model: str, inputs: list[str] | str) -> list[list[float]]:
        async with self._client_scope() as (client, _):
            response = await _cancellable_io(client.embeddings.create(model=model, input=inputs))
        return [item.embedding for item in sorted(response.data, key=lambda item: item.index)]

    async def embedding(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError("This provider does not offer an embedding model")


class DashScopeProvider(AsyncCompatibleProvider):
    BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    KEY_SETTING, MODEL_SETTING, URL_SETTING = "DASHSCOPE_API_KEY", "QWEN_MODEL", "DASHSCOPE_BASE_URL"

    async def embedding(self, texts: list[str]) -> list[list[float]]:
        return await self._embed(settings.QWEN_EMBEDDING_MODEL, texts) if texts else []


class ZhipuProvider(AsyncCompatibleProvider):
    BASE_URL = "https://open.bigmodel.cn/api/paas/v4/"
    KEY_SETTING, MODEL_SETTING, URL_SETTING = "ZHIPU_API_KEY", "ZHIPU_MODEL", "ZHIPU_BASE_URL"

    async def embedding(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            result = await self._embed("embedding-3", text)
            if not result:
                raise RuntimeError("Embedding service returned no vectors")
            vectors.append(result[0])
        return vectors


class DeepSeekProvider(AsyncCompatibleProvider):
    BASE_URL = "https://api.deepseek.com"
    KEY_SETTING, MODEL_SETTING, URL_SETTING = "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "DEEPSEEK_BASE_URL"

    def _request_parameters(self, kwargs: dict) -> dict:
        # Keep historical snapshots readable after the provider retired these names.
        model = "deepseek-flash" if self.model in {"deepseek-chat", "deepseek-reasoner"} else self.model
        extra = dict(kwargs.get("extra_body") or {})
        extra.setdefault("thinking", {"type": "enabled" if self.model == "deepseek-reasoner" else "disabled"})
        return {**kwargs, "model": model, "extra_body": extra}

    async def embedding(self, texts: list[str]) -> list[list[float]]:
        return await DashScopeProvider().embedding(texts)


def get_llm_provider(provider: str | None = None, model: str | None = None) -> BaseLLMProvider:
    name = provider or settings.DEFAULT_LLM_PROVIDER
    providers = {"dashscope": DashScopeProvider, "zhipu": ZhipuProvider, "deepseek": DeepSeekProvider}
    if name not in providers:
        raise ValueError(f"Unsupported LLM provider: {name}")
    return providers[name](model=model)

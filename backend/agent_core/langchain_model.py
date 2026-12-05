"""LangChain chat-model adapter for the platform's configured providers."""

from typing import Any
from contextlib import aclosing

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field


class ProviderChatModel(BaseChatModel):
    """Keep provider credentials outside graph state and serialized model data."""

    provider: Any = Field(exclude=True, repr=False)

    @property
    def _llm_type(self) -> str:
        return "eduai-provider"

    @staticmethod
    def _messages(messages: list[BaseMessage]) -> list[dict]:
        roles = {"human": "user", "ai": "assistant", "system": "system"}
        return [{"role": roles[m.type], "content": m.content} for m in messages]

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError("EduAI models support async invocation; use ainvoke/astream")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if stop is not None:
            kwargs["stop"] = stop
        content = await self.provider.chat(self._messages(messages), **kwargs)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=content))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        if stop is not None:
            kwargs["stop"] = stop
        async with aclosing(self.provider.chat_stream(self._messages(messages), **kwargs)) as stream:
            async for content in stream:
                if content:
                    yield ChatGenerationChunk(message=AIMessageChunk(content=content))

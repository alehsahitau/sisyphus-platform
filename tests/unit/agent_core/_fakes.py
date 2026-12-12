"""Единые fakes для unit-тестов agent_core и observability."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk


class ToolSupportingFakeModel(GenericFakeChatModel):
    """Детерминированная модель с захватом привязанных инструментов."""

    model_name: str = 'qwen3:8b'
    provider_label: str = 'ollama'

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        del kwargs
        object.__setattr__(self, '_bound_tools', list(tools))
        return self

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
        del stop, kwargs
        return {
            'ls_provider': self.provider_label,
            'ls_model_name': self.model_name,
            'ls_model_type': 'chat',
        }


@dataclass(frozen=True)
class StubToolRequest:
    """Минимальный tool-request для проверки middleware."""

    tool_call: dict[str, Any]
    tool: Any = None


class StreamingRecordingFakeModel(ToolSupportingFakeModel):
    """Стримящая fake-модель, которая запоминает всё, что получила от графа.

    `GenericFakeChatModel` теряет tool-calls при стриме, поэтому чанк собирается
    из того же `_generate`, который исполняет граф. `seen` — список вызовов,
    каждый вызов — снимок сообщений (system + human + tool-результаты).
    """

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Записать вход модели и отдать один чанк с tool-calls."""
        object.__setattr__(self, 'seen', [*getattr(self, 'seen', []), list(messages)])
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        message = result.generations[0].message
        chunk = ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                tool_calls=getattr(message, 'tool_calls', []),
                id=message.id,
            )
        )
        if run_manager is not None:
            run_manager.on_llm_new_token(str(message.content or ''), chunk=chunk)
        yield chunk


__all__ = ['StreamingRecordingFakeModel', 'StubToolRequest', 'ToolSupportingFakeModel']

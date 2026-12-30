"""Единые fakes для unit-тестов agent_core и observability."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field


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


__all__ = ['ScriptedStreamingModel', 'StreamingRecordingFakeModel', 'StubToolRequest', 'ToolSupportingFakeModel']


class ScriptedStreamingModel(BaseChatModel):
    """Fake streaming-модель с раздельными сценариями родителя и ревьюера.

    Выбор очереди идёт по последнему `bind_tools`: вложенный `create_agent`
    ревьюера привязывает структурный инструмент `ReviewReport`, родительский
    граф — нет. `_stream` отдаёт один чанк с текстом и tool calls, поэтому без
    тега `nostream` черновик и токены ревьюера оказались бы в родительском
    `messages`-потоке.
    """

    model_name: str = 'fake'
    provider_label: str = 'fake'
    parent_script: list[AIMessage] = Field(default_factory=list)
    reviewer_script: list[AIMessage] = Field(default_factory=list)
    calls: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return 'scripted-chat-model'

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """Запомнить привязанные инструменты, чтобы маршрутизировать сценарий."""
        names = tuple(
            str(tool.get('name', '')) if isinstance(tool, dict) else str(getattr(tool, 'name', '')) for tool in tools
        )
        object.__setattr__(self, '_bound_names', names)
        return self

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
        del stop, kwargs
        return {
            'ls_provider': self.provider_label,
            'ls_model_name': self.model_name,
            'ls_model_type': 'chat',
        }

    def _next_message(self, messages: list[BaseMessage]) -> AIMessage:
        names = getattr(self, '_bound_names', ())
        reviewer_call = 'ReviewReport' in names
        script = self.reviewer_script if reviewer_call else self.parent_script
        if not script:
            raise AssertionError(f'сценарий {self.model_name} исчерпан (reviewer={reviewer_call})')
        message = script.pop(0)
        self.calls.append(
            {
                'reviewer': reviewer_call,
                'tools': list(names),
                'messages': list(messages),
                'content': message.content,
            }
        )
        if message.id is None:
            message = message.model_copy(update={'id': f'scripted-{len(self.calls)}'})
        return message

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        return ChatResult(generations=[ChatGeneration(message=self._next_message(messages))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        del stop, run_manager, kwargs
        message = self._next_message(messages)
        chunk = AIMessageChunk(
            content=message.content,
            tool_calls=list(getattr(message, 'tool_calls', ()) or ()),
            id=message.id,
            usage_metadata=getattr(message, 'usage_metadata', None),
        )
        yield ChatGenerationChunk(message=chunk)

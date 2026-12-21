"""Критическая рубрика для применённых критических мутаций данных.

`CriticalRubricMiddleware` расширяет `deepagents.middleware.rubric.RubricMiddleware`
и запускает грейдер только после строго успешной критической мутации текущего
хода. Текст рубрики, список триггерных инструментов и число проходов берутся из
фиксированной `CriticalRubricPolicy` спеки, а не из запроса клиента и не из
состояния графа.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from deepagents.middleware.rubric import (
    RUBRIC_GRADER_MESSAGE_SOURCE,
    RubricEvaluation,
    RubricMiddleware,
)
from langchain.agents.middleware.types import hook_config
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    add_notification_metadata,
)
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from deepagents.middleware.rubric import RubricState
    from langchain_core.language_models import BaseChatModel
    from langgraph.runtime import Runtime

    from src.agent_core.agents.settings import CriticalRubricPolicy

_log = get_logger(__name__)

_NO_CHANGE_STATUSES = frozenset({'no_change', 'error'})


class CriticalRubricMiddleware(RubricMiddleware[Any, Any]):
    """Проверять итог хода после применённой критической операции.

    Грейдер использует модель самого агента, поэтому не выходит за его
    privacy-границу. Неуспешный грейдер или неподдерживаемый structured output
    сохраняют финальный ответ и помечают запуск `degraded`, а не роняют ход.
    """

    def __init__(
        self,
        *,
        policy: CriticalRubricPolicy,
        model: str | BaseChatModel,
        on_evaluation: Callable[[RubricEvaluation], None] | None = None,
    ) -> None:
        """Собрать middleware с фиксированной политикой спеки.

        Args:
            policy: Неизменяемая политика рубрики из `AgentCapabilities`.
            model: Модель агента, которой передаётся грейдер.
            on_evaluation: Необязательный наблюдатель оценок; исключения
                подавляются базовым middleware, кроме `GraphBubbleUp`.
        """
        self._policy = policy
        self._external_on_evaluation = on_evaluation
        super().__init__(
            model=model,
            max_iterations=policy.max_iterations,
            on_evaluation=self._record_evaluation,
        )

    @property
    def policy(self) -> CriticalRubricPolicy:
        """Вернуть фиксированную политику middleware."""
        return self._policy

    def before_agent(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Не включать рубрику до оценки: клиентский `rubric` не читается."""
        del state, runtime
        return None

    async def abefore_agent(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Асинхронный вариант `before_agent` без арма рубрики."""
        del state, runtime
        return None

    @hook_config(can_jump_to=['model'])
    def after_agent(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Оценить ход только при успешной критической мутации текущего хода."""
        armed, reset_update = self._armed_state(state)
        if armed is None:
            return None
        result = super().after_agent(cast('RubricState', armed), runtime)
        return _merge_update(result, reset_update)

    @hook_config(can_jump_to=['model'])
    async def aafter_agent(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Асинхронный вариант `after_agent` с тем же условием запуска."""
        armed, reset_update = self._armed_state(state)
        if armed is None:
            return None
        result = await super().aafter_agent(cast('RubricState', armed), runtime)
        return _merge_update(result, reset_update)

    def _armed_state(self, state: Any) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Подготовить копию состояния с фиксированной рубрикой для оценки."""
        if not isinstance(state, Mapping) or state.get('__interrupt__') or not self._current_turn_applied(state):
            return None, {}
        armed = dict(state)
        armed['rubric'] = self._policy.rubric
        reset_update = self._reset_for_new_rubric(cast('RubricState', armed)) or {}
        armed.update(reset_update)
        return armed, reset_update

    def _current_turn_applied(self, state: Mapping[str, Any]) -> bool:
        """Проверить строго успешный результат критического инструмента текущего хода."""
        messages = state.get('messages')
        if not isinstance(messages, (list, tuple)):
            return False
        last_human = -1
        for index, message in enumerate(messages):
            if _is_genuine_human(message):
                last_human = index
        if last_human < 0:
            return False
        turn = messages[last_human + 1 :]
        critical_call_ids = self._critical_call_ids(turn)
        if not critical_call_ids:
            return False
        return any(
            isinstance(message, ToolMessage)
            and not _is_grader_message(message)
            and getattr(message, 'status', 'success') != 'error'
            and str(getattr(message, 'tool_call_id', '') or '') in critical_call_ids
            and _is_applied_success(message.content)
            for message in turn
        )

    def _critical_call_ids(self, turn: Any) -> set[str]:
        """Собрать id вызовов критических инструментов из AIMessage текущего хода."""
        triggers = frozenset(self._policy.trigger_tools)
        ids: set[str] = set()
        for message in turn:
            if not isinstance(message, AIMessage) or _is_grader_message(message):
                continue
            for call in getattr(message, 'tool_calls', ()) or ():
                if not isinstance(call, Mapping):
                    continue
                if call.get('name') not in triggers:
                    continue
                call_id = call.get('id')
                if call_id is not None and str(call_id):
                    ids.add(str(call_id))
        return ids

    def _record_evaluation(self, evaluation: RubricEvaluation) -> None:
        """Сопоставить терминальный исход оценки с причиной деградации."""
        result = str(evaluation.get('result') or '')
        if result == 'max_iterations_reached':
            mark_degraded('rubric_max_iterations')
        elif result in {'grader_error', 'failed'} or (evaluation.get('unverified') and result == 'satisfied'):
            mark_degraded('rubric_grader_error')
        if self._external_on_evaluation is not None:
            self._external_on_evaluation(evaluation)

    def _compose_update(self, state: Any, evaluation: RubricEvaluation) -> dict[str, Any]:
        """Собрать обновление состояния без логирования критериев и обратной связи."""
        iteration = evaluation['iteration']
        update: dict[str, Any] = {
            '_rubric_evaluations': [*state.get('_rubric_evaluations', []), evaluation],
            '_rubric_iterations': iteration + 1,
            '_rubric_status': evaluation['result'],
        }
        if not state.get('_rubric_criteria') and evaluation['criteria'] and evaluation['result'] != 'failed':
            update['_rubric_criteria'] = [criterion['name'] for criterion in evaluation['criteria']]
        if evaluation['result'] != 'needs_revision':
            return update
        message = add_notification_metadata(
            HumanMessage(content=self._revision_prompt(evaluation), name=RUBRIC_GRADER_MESSAGE_SOURCE),
            source=RUBRIC_GRADER_MESSAGE_SOURCE,
        )
        return {**update, 'messages': [message], 'jump_to': 'model'}

    def _handle_grader_exception(
        self,
        runtime: Runtime[Any],
        state: Any,
        grading_run_id: str,
        iteration: int,
        exc: Exception,
    ) -> dict[str, Any]:
        """Сохранить ответ и отметить деградацию без текста исключения в логах."""
        metadata = self._grader_trace_metadata()
        self._record_grader_trace_metadata(metadata)
        _log.warning(
            'критическая рубрика: ошибка грейдера',
            extra={
                'rubric_result': 'grader_error',
                'iteration': iteration,
                'error_type': type(exc).__name__,
            },
        )
        evaluation: RubricEvaluation = {
            'grading_run_id': grading_run_id,
            'iteration': iteration,
            'result': 'grader_error',
            'explanation': '',
            'criteria': [],
            'unverified': False,
        }
        self._emit(runtime, 'rubric_evaluation_end', grading_run_id, iteration, evaluation)
        if self._on_evaluation is not None:
            try:
                self._on_evaluation(evaluation)
            except GraphBubbleUp:
                raise
            except Exception as callback_exc:  # noqa: BLE001 - наблюдатель не должен ронять ход
                _log.error(
                    'критическая рубрика: наблюдатель оценки упал',
                    extra={'error_type': type(callback_exc).__name__},
                )
        return {
            '_rubric_evaluations': [*state.get('_rubric_evaluations', []), evaluation],
            '_rubric_iterations': iteration + 1,
            '_rubric_status': 'grader_error',
        }

    @staticmethod
    def _log_coverage_retry_failure(state: Any, iteration: int, graded: Any) -> None:
        """Залогировать неудачный повтор покрытия без текста исключения и критериев."""
        del state
        _log.warning(
            'критическая рубрика: повтор грейдера не удался',
            extra={
                'rubric_result': str(getattr(graded, 'result', '')),
                'iteration': iteration,
                'criteria_count': len(getattr(graded, 'criteria', ()) or ()),
            },
        )

    def _emit(
        self,
        runtime: Runtime[Any],
        event_type: str,
        grading_run_id: str,
        iteration: int,
        evaluation: RubricEvaluation | None = None,
    ) -> None:
        """Передать только безопасные метаданные оценки, без текстов и критериев."""
        writer = getattr(runtime, 'stream_writer', None)
        if writer is None:
            return
        payload: dict[str, Any] = {
            'type': event_type,
            'grading_run_id': grading_run_id,
            'iteration': iteration,
        }
        if evaluation is not None:
            payload['result'] = evaluation.get('result')
            payload['unverified'] = bool(evaluation.get('unverified', False))
        try:
            writer(payload)
        except Exception:  # noqa: BLE001 - запись события не должна ломать оценку
            _log.debug('критическая рубрика: запись события оценки не удалась')


def create_critical_rubric_middleware(
    *,
    policy: CriticalRubricPolicy,
    model: str | BaseChatModel,
    on_evaluation: Callable[[RubricEvaluation], None] | None = None,
) -> CriticalRubricMiddleware:
    """Создать новый экземпляр `CriticalRubricMiddleware` для фиксированной политики."""
    return CriticalRubricMiddleware(policy=policy, model=model, on_evaluation=on_evaluation)


def _merge_update(
    result: dict[str, Any] | None,
    reset_update: dict[str, Any],
) -> dict[str, Any] | None:
    """Соединить обновление базового middleware с началом нового прохода оценки."""
    if not reset_update:
        return result
    if result is None:
        return dict(reset_update)
    return {**reset_update, **result}


def _is_genuine_human(message: Any) -> bool:
    """Отличить пользовательское сообщение от синтетического сообщения грейдера."""
    return isinstance(message, HumanMessage) and not _is_grader_message(message)


def _is_grader_message(message: Any) -> bool:
    """Сообщение инжектировано рубрикой, а не пользователем и не моделью."""
    additional = getattr(message, 'additional_kwargs', None)
    if not isinstance(additional, Mapping):
        return False
    return bool(additional.get('lc_source') == RUBRIC_GRADER_MESSAGE_SOURCE)


def _is_applied_success(content: Any) -> bool:
    """Разобрать envelope инструмента и подтвердить применённую мутацию."""
    envelope = _parse_envelope(content)
    if envelope is None or envelope.get('status') != 'ok':
        return False
    if envelope.get('error_code') is not None:
        return False
    data = envelope.get('data')
    if not isinstance(data, Mapping):
        return False
    if data.get('applied') is False:
        return False
    return data.get('status') not in _NO_CHANGE_STATUSES


def _parse_envelope(content: Any) -> Mapping[str, Any] | None:
    """Извлечь envelope из JSON-строки, mapping или текстовых блоков сообщения."""
    payload = _content_text(content)
    if isinstance(payload, Mapping):
        return payload
    if not isinstance(payload, str):
        return None
    text = payload.strip()
    if not text:
        return None
    return _decode_mapping(text)


def _content_text(content: Any) -> Any:
    """Привести список текстовых блоков сообщения к строке, сохранив mapping."""
    if not isinstance(content, list):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, Mapping) and 'status' in block and ('data' in block or 'error_code' in block):
            return block
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, Mapping) and block.get('type') == 'text':
            parts.append(str(block.get('text') or ''))
    return '\n'.join(parts)


def _decode_mapping(text: str) -> Mapping[str, Any] | None:
    """Разобрать JSON или литеральный dict-контент без падения на мусоре."""
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        _log.debug('критическая рубрика: контент не JSON', extra={'error_type': type(exc).__name__})
        parsed = None
    if not isinstance(parsed, Mapping) and text.startswith('{'):
        try:
            parsed = ast.literal_eval(text)
        except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError) as exc:
            _log.debug('критическая рубрика: контент не dict-литерал', extra={'error_type': type(exc).__name__})
            return None
    return parsed if isinstance(parsed, Mapping) else None


__all__ = [
    'CriticalRubricMiddleware',
    'create_critical_rubric_middleware',
]

"""Детерминированный worker для E2E: тот же durable-контур, но без LLM.

Запускается отдельным процессом (`python -m tests.e2e._fake_worker`), чтобы E2E
проверял реальную границу worker'а: UI принимает запуск, worker захватывает его по
lease, пишет события в `app.run_events`, а UI читает журнал по курсору.

Этот модуль — тестовая инфраструктура, а не продуктовый код: он не входит в `src/`.
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import TYPE_CHECKING

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.worker import RunWorker
from src.bootstrap import bootstrap_app_container, setup_observability, shutdown_observability
from src.infrastructure.config.env import load_env_file
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from src.application.approvals.proposal_service import ProposalService
    from src.application.shared.dto import RunRequest
    from src.application.shared.ports import ResumeRequest

#: Владелец, чьи запуски обслуживает фейковый worker (не трогаем чужие runs).
_E2E_USER = os.getenv('SISYPHUS_REFLEX_USER_ID', 'e2e-reflex-user')

#: Префикс медленного запуска: он остаётся живым, пока UI проверяет reload и отмену.
_SLOW_PREFIX = 'slow:'

#: Префикс HITL-запуска: worker создаёт durable-предложение и паркует run в
#: `awaiting_decision`, чтобы E2E проверял карточку и решение без LLM.
_HITL_PREFIX = 'hitl:'

#: Префикс сбоя: терминальный `failed` с безопасной причиной. Нужен reload-сценарию:
#: после перезагрузки UI обязан восстановить статус и текст причины из журнала.
_FAIL_PREFIX = 'fail:'
_FAIL_MESSAGE = 'E2E: провайдер недоступен.'

#: Префикс markdown-ответа: списки, таблица и fenced code для проверки rich-рендера.
_MARKDOWN_PREFIX = 'markdown:'
_MARKDOWN_ANSWER = (
    '## Итог\n\n'
    'Проверка закрывает **5 из 7** пунктов.\n\n'
    '- Сверил требования с фактами.\n'
    '- Нашёл три основания в памяти.\n\n'
    '1. Проверил актуальность данных.\n'
    '2. Сравнил ожидания и результат.\n\n'
    '| Пункт | Покрытие |\n'
    '|---|---|\n'
    '| Python и SQL | подтверждено |\n'
    '| Платёжные сервисы | подтверждено |\n\n'
    '```python\n'
    'def match_score(matched: int, total: int) -> float:\n'
    '    return round(matched / total, 2)\n'
    '```\n'
)

#: Нейтральное имя инструмента и аргументы: ProposalService создаёт
#: `mcp_tool`-предложение без вложений, цитат и внешних зависимостей.
_HITL_TOOL = 'mcp__e2e_demo_tool'
_HITL_ARG_VALUE = 'e2e-подтверждение'

#: Финал продолжения после решения: UI должен увидеть, что журнал пошёл дальше.
_HITL_CONTINUED = 'e2e-hitl: продолжение завершено'

#: Сколько секунд медленный запуск удерживается в `running`.
_SLOW_SECONDS = float(os.getenv('SISYPHUS_E2E_SLOW_SECONDS', '15'))

#: Дельта длиннее порога батчирования worker'а (`delta_flush_chars` = 64), чтобы
#: частичный ответ попал в журнал до reload, а не остался в буфере до финала.
_SLOW_DELTA = 'e2e-медленный ответ: работа ещё идёт, пожалуйста, дождитесь финального результата. '

#: Режим съёмки визуального аудита: те же сценарии, но с человеческими
#: формулировками вместо e2e-заглушек. Обычные e2e-сценарии его не включают.
_CAPTURE_UI = os.getenv('SISYPHUS_E2E_CAPTURE_UI') == '1'
_CAPTURE_HITL_VALUE = 'подтверждение внешнего действия'
_CAPTURE_SLOW_DELTA = 'Проверяю условие задачи и сверяю факты: собираю короткий план с опорой на память… '
_CAPTURE_SLOW_FINAL = 'План готов: три шага проверки результата с опорой на сохранённые факты.'
_CAPTURE_TOOL_QUERY = '{"query": "подтверждённые факты для ответа"}'
_CAPTURE_TOOL_FINAL = 'В памяти нашлось два подтверждённых факта — учту их в ответе.'
_CAPTURE_RESUME_APPLIED = 'Подтверждение учтено. Продолжаю работу.'
_CAPTURE_RESUME_REJECTED = 'Действие отклонено. Продолжаю работу.'


class FakeExecutor:
    """Сценарий успешного хода: дельты, финал и терминальный `completed`.

    `slow:` держит запуск живым заданное время — на нём E2E проверяет reload
    посреди исполнения и кооперативную отмену. `hitl:` создаёт durable-предложение
    и переводит запуск в `awaiting_decision`: карточка и решение проверяются без
    LLM, но через настоящую БД и worker-границу. Модель не вызывается.
    """

    def __init__(self, *, proposals: ProposalService) -> None:
        """Сохранить серверный сервис предложений для HITL-сценария."""
        self._proposals = proposals

    async def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Отдать события с небольшой паузой (UI должен увидеть поток)."""
        if _CAPTURE_UI:
            async for event in self._capture_events(request):
                yield event
            return
        if request.prompt.startswith(_HITL_PREFIX):
            async for event in self._hitl_events(request):
                yield event
            return
        if request.prompt.startswith(_MARKDOWN_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _MARKDOWN_ANSWER})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        if request.prompt.startswith(_SLOW_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': _SLOW_DELTA})
            await asyncio.sleep(_SLOW_SECONDS)
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': f'e2e-ответ: {request.prompt}'})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        if request.prompt.startswith(_FAIL_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'e2e-сбой: '})
            yield RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {
                    'status': RunStatus.FAILED.value,
                    'error': {'code': 'provider_unavailable', 'message': _FAIL_MESSAGE},
                },
            )
            return
        if request.prompt.startswith(('tool:', 'tool-error:')):
            failed = request.prompt.startswith('tool-error:')
            call_id = 'e2e-tool-1'
            yield RuntimeEvent(
                EventKind.TOOL_START,
                {'call_id': call_id, 'tool': 'search_memory', 'scope': 'root', 'attempt': 1, 'affects': 'memory'},
            )
            await asyncio.sleep(0.05)
            if failed:
                yield RuntimeEvent(
                    EventKind.TOOL_ERROR,
                    {
                        'call_id': call_id,
                        'tool': 'search_memory',
                        'scope': 'root',
                        'attempt': 1,
                        'outcome': 'error',
                        'duration_ms': 50,
                        'error_code': 'source_unavailable',
                        'retry': 'none',
                        'affects': 'memory',
                    },
                )
                result_preview = 'Источник недоступен.'
            else:
                yield RuntimeEvent(
                    EventKind.TOOL_RESULT,
                    {
                        'call_id': call_id,
                        'tool': 'search_memory',
                        'scope': 'root',
                        'attempt': 2,
                        'outcome': 'ok',
                        'duration_ms': 50,
                        'error_code': '',
                        'retry': 'none',
                        'affects': 'memory',
                    },
                )
                result_preview = 'Найдено 2 подтверждённые записи.'
            yield RuntimeEvent(
                EventKind.TOOL_DETAIL,
                {
                    'call_id': call_id,
                    'tool': 'search_memory',
                    'args_preview': '{"query": "проверка действий"}',
                    'result_preview': result_preview,
                    'args_truncated': False,
                    'result_truncated': False,
                    'preview_format': 'json',
                },
            )
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'e2e-'})
        await asyncio.sleep(0.05)
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'ответ'})
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': f'e2e-ответ: {request.prompt}'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _capture_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Сценарий съёмки по обычному запросу: без служебных префиксов в заголовке чата."""
        low = request.prompt.lower()
        if low.startswith(_MARKDOWN_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _MARKDOWN_ANSWER})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        if 'внешн' in low or 'подтверди' in low:
            proposal = await self._proposals.create_from_action(
                run_id=request.run_id,
                conversation_id=request.conversation_id,
                user_id=request.user_id,
                action={
                    'id': 'capture-hitl-call',
                    'name': _HITL_TOOL,
                    'args': {'query': _CAPTURE_HITL_VALUE},
                },
                batch_id=f'capture-{request.run_id}',
                action_index=0,
            )
            if proposal is None:
                yield RuntimeEvent(
                    EventKind.RUN_TERMINAL,
                    {
                        'status': RunStatus.FAILED.value,
                        'error': {'code': 'hitl_seed_failed', 'message': 'Не удалось подготовить подтверждение.'},
                    },
                )
                return
            yield RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': [proposal.proposal_id]})
            yield RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {
                    'status': RunStatus.AWAITING_DECISION.value,
                    'interrupt_count': 1,
                    'proposal_ids': [proposal.proposal_id],
                },
            )
            return
        if 'развёрнут' in low or 'подробн' in low:
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': _CAPTURE_SLOW_DELTA})
            await asyncio.sleep(_SLOW_SECONDS)
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _CAPTURE_SLOW_FINAL})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        if 'провайдер' in low or 'недоступ' in low:
            yield RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {
                    'status': RunStatus.FAILED.value,
                    'error': {'code': 'provider_unavailable', 'message': _FAIL_MESSAGE},
                },
            )
            return
        call_id = f'capture-tool-{request.run_id[:8]}'
        yield RuntimeEvent(
            EventKind.TOOL_START,
            {'call_id': call_id, 'tool': 'search_memory', 'scope': 'root', 'attempt': 1, 'affects': 'memory'},
        )
        await asyncio.sleep(0.05)
        yield RuntimeEvent(
            EventKind.TOOL_RESULT,
            {
                'call_id': call_id,
                'tool': 'search_memory',
                'scope': 'root',
                'attempt': 2,
                'outcome': 'ok',
                'duration_ms': 50,
                'error_code': '',
                'retry': 'none',
                'affects': 'memory',
            },
        )
        yield RuntimeEvent(
            EventKind.TOOL_DETAIL,
            {
                'call_id': call_id,
                'tool': 'search_memory',
                'args_preview': _CAPTURE_TOOL_QUERY,
                'result_preview': 'Найдено 2 подтверждённые записи.',
                'args_truncated': False,
                'result_truncated': False,
                'preview_format': 'json',
            },
        )
        await asyncio.sleep(0.3)
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _CAPTURE_TOOL_FINAL})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _hitl_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Создать предложение вызова внешнего инструмента и остановить запуск."""
        proposal = await self._proposals.create_from_action(
            run_id=request.run_id,
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            action={
                'id': 'e2e-hitl-call',
                'name': _HITL_TOOL,
                'args': {'query': _HITL_ARG_VALUE},
            },
            batch_id=f'e2e-{request.run_id}',
            action_index=0,
        )
        if proposal is None:
            # Карточки нет — запуск не должен «висеть» в ожидании:
            # честный типизированный сбой.
            yield RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {
                    'status': RunStatus.FAILED.value,
                    'error': {'code': 'hitl_seed_failed', 'message': 'Не удалось создать предложение E2E.'},
                },
            )
            return
        yield RuntimeEvent(EventKind.APPROVAL_REQUESTED, {'proposal_ids': [proposal.proposal_id]})
        yield RuntimeEvent(
            EventKind.RUN_TERMINAL,
            {
                'status': RunStatus.AWAITING_DECISION.value,
                'interrupt_count': 1,
                'proposal_ids': [proposal.proposal_id],
            },
        )


class ScopedWorker(RunWorker):
    """Worker, который забирает только запуски E2E-пользователя.

    Общая dev-БД может содержать чужие запуски; без фильтра фейковый исполнитель
    «съел» бы их и записал фиктивный ответ в чужую историю. `reconcile_stale()`
    тоже глобален, поэтому здесь он отключён: E2E не должен менять чужие runs.
    """

    async def _reconcile_if_due(self) -> None:
        """Не трогать чужие запуски: глобальный reconcile в тесте недопустим."""

    async def _claim_candidates(self, limit: int) -> list[str]:
        """Вернуть только запуски `_E2E_USER` (чужие runs не трогаем)."""
        if limit <= 0:
            return []
        # Фильтр по владельцу применяется после SQL `LIMIT`, поэтому берём с запасом:
        # иначе старые чужие `accepted`-runs могли бы навсегда занять батч.
        candidates = await self._runs.claimable(
            limit=500,
            max_active_per_user=self._max_active_runs_per_user,
        )
        selected: list[str] = []
        for run_id in candidates:
            record = await self._runs.get(run_id)
            if record is None or record.user_id != _E2E_USER:
                continue
            selected.append(run_id)
            if len(selected) >= limit:
                break
        return selected


class FakeResumer:
    """Продолжение после HITL: финал по решениям без модели и сети.

    Решение уже durable (`ResolveApprovalUseCase`), поэтому здесь важно только
    провести журнал до терминала: без этого UI остался бы в `accepted` и не
    показал, что запуск продолжился.
    """

    async def resume(self, request: ResumeRequest) -> AsyncIterator[RuntimeEvent]:
        """Завершить запуск успешным продолжением с отметкой о решении."""
        decision = request.decisions[0].get('type', '') if request.decisions else ''
        if _CAPTURE_UI:
            note = _CAPTURE_RESUME_REJECTED if decision == 'reject' else _CAPTURE_RESUME_APPLIED
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': note})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        note = f'{_HITL_CONTINUED}: {decision}' if decision else _HITL_CONTINUED
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': note})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


async def _main() -> int:
    """Собрать контейнер и крутить worker до сигнала остановки."""
    load_env_file()
    # Без startup-maintenance: reconcile/TTL глобальны и не должны трогать чужие runs.
    container = await bootstrap_app_container()
    await setup_observability()
    worker = ScopedWorker(
        runs=container.run_coordinator,
        executor=FakeExecutor(proposals=container.proposal_service),
        resumer=FakeResumer(),
        worker_id=f'e2e-{os.getpid()}',
        max_active_runs_per_user=container.run_execution_config.worker_max_active_runs_per_user,
        proposals=container.proposals,
        history=container.history,
        poll_interval=0.2,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        except ValueError, OSError:
            continue
    try:
        await worker.run_forever(stop)
    finally:
        await shutdown_observability()
        await container.aclose()
    return 0


if __name__ == '__main__':
    raise SystemExit(run_compatible(_main()))

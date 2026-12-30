"""Детерминированный worker для E2E: тот же durable-контур, но без LLM.

Запускается отдельным процессом (`python -m tests.e2e._fake_worker`), чтобы E2E
проверял реальную границу worker'а: UI принимает запуск, worker захватывает его по
lease, пишет события в `app.run_events`, а UI читает журнал по курсору.

Этот модуль — тестовая инфраструктура, а не продуктовый код: он не входит в `src/`.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from typing import TYPE_CHECKING, Any

from src.application.citation_refs import memory_citation_ref
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.worker import RunWorker
from src.bootstrap import bootstrap_app_container, setup_observability, shutdown_observability
from src.infrastructure.config.env import load_env_file
from src.infrastructure.persistence import PostgresRunMessageQueue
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

#: Префикс деградации: терминальный `degraded` с машинной причиной и финальным
#: ответом. Проверяет, что UI не улучшает `degraded` до `completed` и переживает reload.
_DEGRADED_PREFIX = 'degraded:'
_DEGRADED_REASON = 'token_budget'

#: Префикс очереди/steer: долгий поток, в который E2E ставит сообщение и
#: запрашивает немедленную доставку; FakeExecutor реализует `RunSteeringPort`.
_STEER_QUEUE_PREFIX = 'steer_queue:'
_STEER_SECONDS = float(os.getenv('SISYPHUS_E2E_STEER_SECONDS', '12'))
_STEER_DELTA = 'e2e-steer: промежуточный ответ, работа ещё идёт; можно поставить сообщение в очередь. '
_STEER_RESUMED_PREFIX = 'e2e-steer-ответ: '

#: Префикс длинного треда: много дельт с паузой, чтобы E2E проверил ручную
#: прокрутку вверх во время стрима и возврат к низу кнопкой.
_LONG_THREAD_PREFIX = 'long_thread:'
_LONG_CHUNKS = int(os.getenv('SISYPHUS_E2E_LONG_CHUNKS', '48'))
_LONG_DELAY_SECONDS = float(os.getenv('SISYPHUS_E2E_LONG_DELAY_SECONDS', '0.18'))
_LONG_CHUNK = (
    'Потоковый ответ для проверки ручной прокрутки: строка {index} остаётся на месте, пока пользователь читает историю.'
)
_LONG_FINAL_PREFIX = 'e2e-long: завершено'

#: Префикс сценария с несколькими инструментами и субагентом: проверяет
#: группу шагов, карточку делегации и восстановление ленты после reload.
_MULTI_TOOL_SUBAGENT_PREFIX = 'multi_tool_subagent:'
_MULTI_TOOL_FINAL_PREFIX = 'e2e-subagent-ответ: '
_MULTI_TOOL_SUBAGENT = 'reviewer'

#: Префикс длинного следа: десять шагов, чтобы проверить выборку 3 из 10 и полный след.
_MANY_TOOLS_PREFIX = 'tools-many:'

#: Префикс богатого следа: двенадцать действий с безопасными превью, чтобы E2E
#: проверял выборку «Последние 3 из 12», раскрытие шагов и полный список.
_RICH_STEPS_PREFIX = 'rich_steps:'
#: Вымышленный query-секрет и id страницы: в UI-превью попадать не должны.
_RICH_PAGE_QUERY = 'page-query-secret'
_RICH_PAGE_ID = 'page_fixture_secret'
_RICH_PAGE_URL = f'https://docs.example.test/guide/42?token={_RICH_PAGE_QUERY}'
_RICH_QUERY = 'подтверждённые факты для ответа'
_RICH_FINAL = (
    '## Краткий вывод\n\n'
    'Проверка закрывает **5 из 7** пунктов; в ответе стоит уточнить детали и добавить ссылки на источники.'
)


def _envelope(data: dict[str, Any]) -> str:
    """Сериализовать ACI-envelope результата инструмента для `tool.detail`."""
    return json.dumps({'status': 'ok', 'data': data}, ensure_ascii=False)


#: Префикс графика: markdown с валидным fenced-блоком `plotly` и JSON-фигурой.
_PLOTLY_PREFIX = 'plotly:'
_PLOTLY_TITLE = 'E2E график'
_PLOTLY_CHART = {
    'data': [{'type': 'bar', 'x': ['A', 'B'], 'y': [3, 5]}],
    'layout': {'title': {'text': _PLOTLY_TITLE}},
}
_PLOTLY_FINAL = f'E2E: график по данным памяти.\n\n```plotly\n{json.dumps(_PLOTLY_CHART, ensure_ascii=False)}\n```\n'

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

#: Префикс ответа с citations памяти: все ссылки указывают на файлы памяти,
#: а статус деталей сверяет owner-scoped резолвер по активной ревизии.
_CITATION_PREFIX = 'citation:'
_CITATION_FINAL = 'E2E: ответ с проверенными источниками.'
_CITATION_PATH_ALPHA = 'notes/alpha.md'
_CITATION_PATH_BETA = 'notes/beta.md'
_CITATION_PATH_MISSING = 'notes/missing.md'
_CITATION_PATH_FOREIGN = 'notes/foreign.md'
_CITATION_REF_CONFIRMED = memory_citation_ref(_CITATION_PATH_ALPHA, 2)
_CITATION_REF_CHANGED = memory_citation_ref(_CITATION_PATH_ALPHA, 1)
_CITATION_REF_BETA = memory_citation_ref(_CITATION_PATH_BETA, 2)
_CITATION_REF_MISSING = memory_citation_ref(_CITATION_PATH_MISSING, 1)
_CITATION_REF_FOREIGN = memory_citation_ref(_CITATION_PATH_FOREIGN, 1)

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
_CAPTURE_TOOL_ITEMS: tuple[dict[str, str], ...] = (
    {
        'path': 'memory/projects/payments.md',
        'locator': 'Запуск платёжного сервиса',
        'excerpt': 'Вывел платёжный сервис в прод: 12 тыс. платежей в сутки и SLA 99,9 %.',
    },
    {
        'path': 'memory/projects/data_mart.md',
        'locator': 'Развитие витрины данных',
        'excerpt': 'Собрал витрину данных для продуктовой аналитики: 40 отчётов и ежедневная загрузка.',
    },
)
_CAPTURE_TOOL_RESULT = json.dumps(
    {'status': 'ok', 'data': {'items': list(_CAPTURE_TOOL_ITEMS)}},
    ensure_ascii=False,
)
_CAPTURE_TOOL_FINAL = 'В памяти нашлось два подтверждённых факта — учту их в ответе.'
_CAPTURE_RESUME_APPLIED = 'Подтверждение учтено. Продолжаю работу.'
_CAPTURE_RESUME_REJECTED = 'Действие отклонено. Продолжаю работу.'


class FakeExecutor:
    """Сценарий успешного хода: дельты, финал и терминальный `completed`.

    Профили выбираются префиксом `prompt`, модель не вызывается:

    - `slow:` — долгий `running` для reload и кооперативной отмены;
    - `hitl:` — durable-предложение и пауза `awaiting_decision`;
    - `fail:` — терминальный `failed` с безопасной причиной;
    - `degraded:` — терминальный `degraded` с причиной `token_budget`;
    - `steer_queue:` — долгий поток с очередью; `inject_messages` принимает
      доставленные сообщения и второй `stream` завершает запуск с их текстом;
    - `long_thread:` — длинный поток дельт для ручной прокрутки и кнопки «Вниз»;
    - `multi_tool_subagent:` — несколько `tool.*` и `delegation.*` событий;
    - `citation:` — ответ с citations файлов памяти;
    - `tools-many:` — десять поисков памяти для выборки 3 из 10 и полного следа;
    - `rich_steps:` — двенадцать шагов с разными превью (память, страница,
      веб-поиск, субагент), чтобы проверить выборку 3 из 12 и раскрытие;
    - `markdown:` — rich-markdown ответ: списки, таблица и fenced code;
    - `plotly:` — ответ с fenced-блоком `plotly` и валидной JSON-фигурой графика;
    - `tool:` / `tool-error:` и обычный текст — активность и успешный ход.

    Модель не вызывается, все события проходят реальную границу worker/БД/журнала.
    """

    def __init__(self, *, proposals: ProposalService) -> None:
        """Сохранить сервис предложений и буфер очереди для steer."""
        self._proposals = proposals
        self._injected: dict[str, dict[str, str]] = {}

    async def inject_messages(self, request: RunRequest, *, messages: tuple[tuple[str, str], ...]) -> int:
        """Запомнить доставленные worker'ом сообщения очереди для продолжения хода."""
        bucket = self._injected.setdefault(request.run_id, {})
        added = 0
        for message_id, text in messages:
            if message_id not in bucket:
                bucket[message_id] = text
                added += 1
        return added

    async def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:  # noqa: C901, PLR0911, PLR0912, PLR0915 - плоский диспетчер сценариев
        """Отдать события с небольшой паузой (UI должен увидеть поток)."""
        if _CAPTURE_UI:
            async for event in self._capture_events(request):
                yield event
            return
        if request.resume_from_checkpoint and not request.prompt:
            injected = tuple(self._injected.pop(request.run_id, {}).values())
            if injected:
                async for event in self._steer_resumed_events(injected):
                    yield event
                return
        if request.prompt.startswith(_HITL_PREFIX):
            async for event in self._hitl_events(request):
                yield event
            return
        if request.prompt.startswith(_STEER_QUEUE_PREFIX):
            async for event in self._steer_queue_events(request):
                yield event
            return
        if request.prompt.startswith(_LONG_THREAD_PREFIX):
            async for event in self._long_thread_events(request):
                yield event
            return
        if request.prompt.startswith(_MULTI_TOOL_SUBAGENT_PREFIX):
            async for event in self._multi_tool_subagent_events(request):
                yield event
            return
        if request.prompt.startswith(_CITATION_PREFIX):
            async for event in self._citation_events():
                yield event
            return
        if request.prompt.startswith(_MANY_TOOLS_PREFIX):
            async for event in self._many_tools_events(request):
                yield event
            return
        if request.prompt.startswith(_RICH_STEPS_PREFIX):
            async for event in self._rich_steps_events(request, capture=False):
                yield event
            return
        if request.prompt.startswith(_MARKDOWN_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _MARKDOWN_ANSWER})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        if request.prompt.startswith(_PLOTLY_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'E2E: строю график… '})
            await asyncio.sleep(0.05)
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _PLOTLY_FINAL})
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
        if request.prompt.startswith(_DEGRADED_PREFIX):
            async for event in self._degraded_events(request):
                yield event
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

    async def _degraded_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Завершить ход с честной деградацией и машинной причиной."""
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'e2e-degraded: '})
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': f'e2e-degraded-ответ: {request.prompt}'})
        yield RuntimeEvent(
            EventKind.RUN_TERMINAL,
            {'status': RunStatus.DEGRADED.value, 'degraded_reason': _DEGRADED_REASON},
        )

    async def _steer_queue_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Держать поток живым, пока тест ставит сообщение в очередь и просит доставку."""
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': _STEER_DELTA})
        await asyncio.sleep(_STEER_SECONDS)
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': f'e2e-ответ: {request.prompt}'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _steer_resumed_events(self, texts: tuple[str, ...]) -> AsyncIterator[RuntimeEvent]:
        """Продолжить запуск после `inject_messages` текстом доставленной очереди."""
        text = f'{_STEER_RESUMED_PREFIX}{" | ".join(texts)}'
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': text})
        await asyncio.sleep(0.05)
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': text})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _long_thread_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Стримить длинный ответ: лента переполняется, пока идёт поток."""
        parts: list[str] = []
        for index in range(1, _LONG_CHUNKS + 1):
            chunk = f'{_LONG_CHUNK.format(index=index)}\n'
            parts.append(chunk)
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': chunk})
            await asyncio.sleep(_LONG_DELAY_SECONDS)
        yield RuntimeEvent(
            EventKind.MESSAGE_FINAL,
            {'text': f'{"".join(parts)}{_LONG_FINAL_PREFIX} ({request.prompt})'},
        )
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _multi_tool_subagent_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Собрать группу из двух инструментов и карточки субагента."""
        steps = (
            ('e2e-multi-tool-1', 'search_memory', 'memory', 'Найдено 2 подтверждённые записи.'),
            ('e2e-multi-tool-2', 'web_search', 'web_search', 'Найдено 3 публичных источника.'),
        )
        for call_id, tool, affects, result_preview in steps:
            yield RuntimeEvent(
                EventKind.TOOL_START,
                {
                    'call_id': call_id,
                    'tool': tool,
                    'scope': 'root',
                    'attempt': 1,
                    'affects': affects,
                    'server_label': '',
                },
            )
            await asyncio.sleep(0.05)
            yield RuntimeEvent(
                EventKind.TOOL_RESULT,
                {
                    'call_id': call_id,
                    'tool': tool,
                    'scope': 'root',
                    'attempt': 1,
                    'outcome': 'ok',
                    'duration_ms': 50,
                    'error_code': '',
                    'retry': 'none',
                    'affects': affects,
                    'server_label': '',
                },
            )
            yield RuntimeEvent(
                EventKind.TOOL_DETAIL,
                {
                    'call_id': call_id,
                    'tool': tool,
                    'args_preview': '{}',
                    'result_preview': result_preview,
                    'args_truncated': False,
                    'result_truncated': False,
                    'preview_format': 'text',
                },
            )
        subagent_call = 'e2e-multi-subagent-1'
        delegation = {'call_id': subagent_call, 'subagent': _MULTI_TOOL_SUBAGENT, 'scope': 'root'}
        yield RuntimeEvent(EventKind.DELEGATION_START, delegation)
        yield RuntimeEvent(
            EventKind.DELEGATION_STATUS,
            {'call_id': subagent_call, 'subagent': _MULTI_TOOL_SUBAGENT, 'status': 'running'},
        )
        yield RuntimeEvent(
            EventKind.DELEGATION_REASONING,
            {
                'call_id': subagent_call,
                'subagent': _MULTI_TOOL_SUBAGENT,
                'text': 'Сверяю подтверждённые факты.',
                'collapsed': True,
            },
        )
        yield RuntimeEvent(
            EventKind.DELEGATION_DELTA,
            {'call_id': subagent_call, 'subagent': _MULTI_TOOL_SUBAGENT, 'text': 'Проверено: ', 'seq_in_agent': 0},
        )
        await asyncio.sleep(0.05)
        yield RuntimeEvent(
            EventKind.DELEGATION_DELTA,
            {
                'call_id': subagent_call,
                'subagent': _MULTI_TOOL_SUBAGENT,
                'text': 'два факта подтверждены.',
                'seq_in_agent': 1,
            },
        )
        yield RuntimeEvent(
            EventKind.DELEGATION_STATUS,
            {'call_id': subagent_call, 'subagent': _MULTI_TOOL_SUBAGENT, 'status': 'complete'},
        )
        yield RuntimeEvent(
            EventKind.DELEGATION_RESULT,
            {
                'call_id': subagent_call,
                'subagent': _MULTI_TOOL_SUBAGENT,
                'scope': 'root',
                'outcome': 'ok',
                'duration_ms': 120,
                'error_code': '',
            },
        )
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': _MULTI_TOOL_FINAL_PREFIX})
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': f'{_MULTI_TOOL_FINAL_PREFIX}{request.prompt}'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _citation_events(self) -> AsyncIterator[RuntimeEvent]:
        """Вернуть ответ с citations файлов памяти для Evidence Drawer."""
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'E2E: сверяю источники… '})
        await asyncio.sleep(0.05)
        citations = [
            {'kind': 'memory', 'ref': _CITATION_REF_CONFIRMED, 'status': 'confirmed'},
            {'kind': 'memory', 'ref': _CITATION_REF_BETA, 'status': 'confirmed'},
            {'kind': 'memory', 'ref': _CITATION_REF_CHANGED, 'status': 'confirmed'},
            {'kind': 'memory', 'ref': _CITATION_REF_MISSING, 'status': 'confirmed'},
            {'kind': 'memory', 'ref': _CITATION_REF_FOREIGN, 'status': 'confirmed'},
        ]
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _CITATION_FINAL, 'citations': citations})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _many_tools_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Десять поисков памяти: свёрнутое окно 8 строк и раскрытие полного следа."""
        prefix = request.run_id[:8]
        for index in range(10):
            call_id = f'e2e-many-{prefix}-{index}'
            yield RuntimeEvent(
                EventKind.TOOL_START,
                {'call_id': call_id, 'tool': 'search_memory', 'scope': 'root', 'attempt': 1, 'affects': 'memory'},
            )
            yield RuntimeEvent(
                EventKind.TOOL_RESULT,
                {
                    'call_id': call_id,
                    'tool': 'search_memory',
                    'scope': 'root',
                    'attempt': 1,
                    'outcome': 'ok',
                    'duration_ms': 10,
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
                    'args_preview': json.dumps({'query': f'запрос {index + 1}'}, ensure_ascii=False),
                    'result_preview': f'Найдено записей: {index + 1}',
                    'args_truncated': False,
                    'result_truncated': False,
                    'preview_format': 'json',
                },
            )
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': f'e2e-ответ: {request.prompt}'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _rich_steps_events(self, request: RunRequest, *, capture: bool) -> AsyncIterator[RuntimeEvent]:
        """Двенадцать шагов с разными `tool.detail`: выборка, превью и полный след.

        Последние три строки — память, страница и веб-поиск — дают богатую
        выборку «Последние 3 из 12». Субагент `researcher` стоит в первой
        девятке, чтобы не вытеснять её. В режиме съёмки финал — как в макете;
        в обычном E2E к нему добавляется метка `e2e-rich:`.
        """
        prefix = request.run_id[:8]
        memory_items = [
            {
                'path': 'memory/projects/payments.md',
                'locator': 'Запуск платёжного сервиса',
                'excerpt': 'Вывел платёжный сервис в прод: 12 тыс. платежей в сутки и SLA 99,9 %.',
            },
            {
                'path': 'memory/projects/data_mart.md',
                'locator': 'Развитие витрины данных',
                'excerpt': 'Собрал витрину данных для продуктовой аналитики: 40 отчётов и ежедневная загрузка.',
            },
        ]
        steps: list[dict[str, Any]] = [
            {
                'tool': 'search_memory',
                'affects': 'memory',
                'args': json.dumps({'query': 'проверка памяти'}, ensure_ascii=False),
                'result': _envelope(
                    {
                        'items': [
                            {
                                'path': 'memory/notes.md',
                                'locator': 'Сводка проверки',
                                'excerpt': 'Проверка подтвердила два факта из заметок.',
                            }
                        ]
                    }
                ),
            },
            {
                'tool': 'propose_memory_note',
                'affects': 'memory',
                'args': json.dumps({'text': 'Заметка для inbox'}, ensure_ascii=False),
                'format': 'text',
                'result': 'Заметка поставлена в очередь inbox.',
            },
            {
                'tool': 'search_public_web',
                'affects': 'web_search',
                'args': json.dumps({'query': 'надёжные сервисы 2026'}, ensure_ascii=False),
                'format': 'text',
                'result': 'Найдено 3 публикации о требованиях к надёжным сервисам: очереди, ретраи и наблюдаемость.',
            },
            {
                'tool': 'mcp__e2e_demo_tool',
                'affects': 'external_service',
                'args': json.dumps({'action': 'lookup'}, ensure_ascii=False),
                'format': 'text',
                'result': 'Внешний сервис подтвердил доступные настройки.',
            },
            {
                'tool': 'fetch_public_document',
                'affects': 'public_page',
                'args': json.dumps({'url': _RICH_PAGE_URL}, ensure_ascii=False),
                'result': _envelope(
                    {
                        'url': _RICH_PAGE_URL,
                        'final_url': _RICH_PAGE_URL,
                        'page_id': _RICH_PAGE_ID,
                        'title': 'Руководство — docs.example.test',
                        'text': 'Команда платформы описала шаги проверки результата и работу с очередями.',
                    }
                ),
            },
            {
                'tool': 'search_memory',
                'affects': 'memory',
                'args': json.dumps({'query': 'источники для ответа'}, ensure_ascii=False),
                'format': 'text',
                'result': 'В памяти найдено два подтверждённых фрагмента.',
            },
            {
                'tool': 'propose_memory_note',
                'affects': 'memory',
                'args': json.dumps({'text': 'Уточнить детали'}, ensure_ascii=False),
                'format': 'text',
                'result': 'Заметка поставлена в inbox.',
            },
            {
                'delegation': 'researcher',
                'reasoning': 'Сверяю требования задачи с подтверждёнными фактами.',
                'content': 'Проверено: подтверждены очереди и ретраи.',
            },
            {
                'tool': 'search_public_web',
                'affects': 'web_search',
                'args': json.dumps({'query': 'очереди и ретраи'}, ensure_ascii=False),
                'format': 'text',
                'result': 'Найдено 2 публикации о работе очередей.',
            },
            {
                'tool': 'search_memory',
                'affects': 'memory',
                'args': json.dumps({'query': _RICH_QUERY}, ensure_ascii=False),
                'result': _envelope({'items': memory_items}),
            },
            {
                'tool': 'fetch_public_document',
                'affects': 'public_page',
                'args': json.dumps({'url': _RICH_PAGE_URL}, ensure_ascii=False),
                'result': _envelope(
                    {
                        'url': _RICH_PAGE_URL,
                        'final_url': _RICH_PAGE_URL,
                        'page_id': _RICH_PAGE_ID,
                        'title': 'Руководство — docs.example.test',
                        'text': 'Команда платформы описала шаги проверки результата и работу с очередями.',
                    }
                ),
            },
            {
                'tool': 'search_public_web',
                'affects': 'web_search',
                'args': json.dumps({'query': 'наблюдаемость сервисов'}, ensure_ascii=False),
                'format': 'text',
                'result': 'Найдено 3 публикации о надёжных сервисах: очереди, ретраи и наблюдаемость.',
            },
        ]
        for index, step in enumerate(steps, start=1):
            call_id = f'e2e-rich-{prefix}-{index}'
            if step.get('delegation'):
                subagent = str(step['delegation'])
                yield RuntimeEvent(
                    EventKind.DELEGATION_START,
                    {'call_id': call_id, 'subagent': subagent, 'scope': 'root'},
                )
                yield RuntimeEvent(
                    EventKind.DELEGATION_STATUS,
                    {'call_id': call_id, 'subagent': subagent, 'status': 'running'},
                )
                yield RuntimeEvent(
                    EventKind.DELEGATION_REASONING,
                    {
                        'call_id': call_id,
                        'subagent': subagent,
                        'text': str(step['reasoning']),
                        'collapsed': True,
                    },
                )
                yield RuntimeEvent(
                    EventKind.DELEGATION_DELTA,
                    {'call_id': call_id, 'subagent': subagent, 'text': str(step['content']), 'seq_in_agent': 0},
                )
                await asyncio.sleep(0.02)
                yield RuntimeEvent(
                    EventKind.DELEGATION_STATUS,
                    {'call_id': call_id, 'subagent': subagent, 'status': 'complete'},
                )
                yield RuntimeEvent(
                    EventKind.DELEGATION_RESULT,
                    {
                        'call_id': call_id,
                        'subagent': subagent,
                        'scope': 'root',
                        'outcome': 'ok',
                        'duration_ms': 120,
                        'error_code': '',
                    },
                )
                continue
            tool = str(step['tool'])
            affects = str(step['affects'])
            yield RuntimeEvent(
                EventKind.TOOL_START,
                {
                    'call_id': call_id,
                    'tool': tool,
                    'scope': 'root',
                    'attempt': 1,
                    'affects': affects,
                    'server_label': '',
                },
            )
            await asyncio.sleep(0.02)
            yield RuntimeEvent(
                EventKind.TOOL_RESULT,
                {
                    'call_id': call_id,
                    'tool': tool,
                    'scope': 'root',
                    'attempt': 1,
                    'outcome': 'ok',
                    'duration_ms': 40,
                    'error_code': '',
                    'retry': 'none',
                    'affects': affects,
                    'server_label': '',
                },
            )
            yield RuntimeEvent(
                EventKind.TOOL_DETAIL,
                {
                    'call_id': call_id,
                    'tool': tool,
                    'args_preview': str(step.get('args', '{}')),
                    'result_preview': str(step['result']),
                    'args_truncated': False,
                    'result_truncated': False,
                    'preview_format': str(step.get('format', 'json')),
                },
            )
            await asyncio.sleep(0.02)
        yield RuntimeEvent(
            EventKind.MESSAGE_DELTA,
            {'text': 'Собираю вывод по шагам… '},
        )
        await asyncio.sleep(0.05)
        final_text = _RICH_FINAL if capture else f'e2e-rich: анализ готов.\n\n{_RICH_FINAL}'
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': final_text})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _capture_events(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Сценарий съёмки по обычному запросу: без служебных префиксов в заголовке чата."""
        low = request.prompt.lower()
        if low.startswith(_MARKDOWN_PREFIX):
            yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': _MARKDOWN_ANSWER})
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            return
        if 'многошаговый' in low:
            async for event in self._rich_steps_events(request, capture=True):
                yield event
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
            # Пока запуск в работе, лента одновременно показывает активный шаг и
            # текст ответа: live-строка при этом скрыта, группа остаётся свёрнутой.
            slow_call = f'capture-slow-{request.run_id[:8]}'
            yield RuntimeEvent(
                EventKind.TOOL_START,
                {
                    'call_id': slow_call,
                    'tool': 'search_memory',
                    'scope': 'root',
                    'attempt': 1,
                    'affects': 'memory',
                    'server_label': '',
                },
            )
            yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': _CAPTURE_SLOW_DELTA})
            await asyncio.sleep(_SLOW_SECONDS)
            yield RuntimeEvent(
                EventKind.TOOL_RESULT,
                {
                    'call_id': slow_call,
                    'tool': 'search_memory',
                    'scope': 'root',
                    'attempt': 1,
                    'outcome': 'ok',
                    'duration_ms': 1200,
                    'error_code': '',
                    'retry': 'none',
                    'affects': 'memory',
                    'server_label': '',
                },
            )
            yield RuntimeEvent(
                EventKind.TOOL_DETAIL,
                {
                    'call_id': slow_call,
                    'tool': 'search_memory',
                    'args_preview': json.dumps({'query': _RICH_QUERY}, ensure_ascii=False),
                    'result_preview': _CAPTURE_TOOL_RESULT,
                    'args_truncated': False,
                    'result_truncated': False,
                    'preview_format': 'json',
                },
            )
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
                'result_preview': _CAPTURE_TOOL_RESULT,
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

    Целевая БД может содержать чужие запуски (например, при ручной настройке
    E2E на общую базу); без фильтра фейковый исполнитель «съел» бы их и записал
    фиктивный ответ в чужую историю. `reconcile_stale()` тоже глобален, поэтому
    здесь он отключён: E2E не должен менять чужие runs.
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
            max_running_subagent=self._max_running_subagent,
            background_age_boost_after_sec=self._background_age_boost_after_sec,
            max_background_candidates=self._background_candidate_budget,
            prefer_foreground=self._max_concurrent_runs == 1,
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

    Решение уже durable, поэтому здесь важно только провести журнал до
    терминала: без этого UI остался бы в `accepted` и не показал, что запуск
    продолжился.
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
    runtime = container.persistence_handle.postgres_runtime
    run_messages = PostgresRunMessageQueue(pool=runtime.pool) if runtime is not None else None
    worker = ScopedWorker(
        runs=container.run_coordinator,
        executor=FakeExecutor(proposals=container.proposal_service),
        resumer=FakeResumer(),
        worker_id=f'e2e-{os.getpid()}',
        max_active_runs_per_user=container.run_execution_config.worker_max_active_runs_per_user,
        proposals=container.proposals,
        history=container.history,
        run_messages=run_messages,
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

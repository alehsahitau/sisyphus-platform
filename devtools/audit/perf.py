"""Бенчмарк критических путей без LLM, браузера и сети.

Зачем отдельный harness, а не pytest: замеры долгие и нестабильные на общем
gate; здесь они запускаются явно (`make audit-perf`), печатают медиану/IQR и не
влияют на `make check`.

Сценарии покрывают то, что пользователь ощущает как «тормоза»:
- сборка composition root при старте worker/UI;
- приём хода (submit) в worker-режиме;
- применение журнала событий к проекции чата (polling-тик);
- запись и чтение журнала на реальном PostgreSQL (пропускается без БД);
- throughput worker'а: один процесс и несколько параллельных на PostgreSQL;
- cold start процесса UI (импорт приложения).

Правила интерпретации:
- один прогон = один сценарий целиком; setup/warmup не входят в замер;
- отчёт даёт медиану и IQR: сравнивать сценарии по min/max нельзя;
- `--profile` печатает top-10 по cumulative time, а не «на глаз».
"""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import gc
import io
import json
import os
import pstats
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg
from devtools.audit import safety
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.agent_core.persistence import PersistenceConfig
from src.application.events import EventFactory, EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.queries import GetRunSnapshotQuery
from src.application.runs.worker import RunWorker
from src.application.shared.dto import SubmitTurnCommand
from src.bootstrap.container import create_app_container
from src.bootstrap.factories.storage import bootstrap_persistence, build_postgres_storage
from src.infrastructure.persistence import (
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)
from src.ui_reflex.projection import ChatView

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

#: Локальный dev-контейнер (`docker-compose.yml`); в CI/DATABASE_URL не используется.
_PG_DSN = 'postgresql+asyncpg://sisyphus_user:sisyphus_pass@localhost:5432/sisyphus_dev'
#: Namespace прогона: уникален для процесса, поэтому параллельные сессии не удаляют
#: строки друг друга и cleanup остаётся точечным.
_RUN_PREFIX = safety.run_prefix('run')
# Внутренние повторы: на Windows таймер шумит на суб-миллисекундных замерах,
# поэтому каждый сценарий делает несколько операций и сообщает это в note.
_PROJECTION_EVENTS = 5000
_CONTAINER_ROUNDS = 5
_ACCEPT_ROUNDS = 25
_PG_EVENTS = 200
_PG_BATCH = 20
_PG_SEED_RUNS = 12
#: Ходов на один тик worker'а в in-memory сценарии.
_WORKER_BATCH = 20
#: Параллельных worker-процессов в PostgreSQL-сценарии.
_WORKER_CONCURRENCY = 4
#: Ходов на одну сессию замера в PostgreSQL-сценарии.
_WORKER_PG_BATCH = 40
#: Запас seed-ходов: `_main` выставляет его под фактическое число прогонов.
_SEED_BUDGET = {'batches': 40}
#: Сколько ждать появления claimable-запусков, прежде чем считать seed исчерпанным.
_WORKER_IDLE_TIMEOUT = 10.0
_MIN_REPEATS = 5
_DEFAULT_REPEATS = 9
_MIN_QUARTILE_SAMPLES = 4


@dataclass(frozen=True)
class Sample:
    """Результат одного сценария: имя, единица и сырые замеры."""

    name: str
    unit: str
    samples: tuple[float, ...]
    note: str = ''

    @property
    def median(self) -> float:
        """Медиана замеров (устойчива к выбросам)."""
        return statistics.median(self.samples)

    @property
    def iqr(self) -> float:
        """Межквартильный размах: честная мера разброса на малых выборках."""
        if len(self.samples) < _MIN_QUARTILE_SAMPLES:
            return max(self.samples) - min(self.samples)
        quartiles = statistics.quantiles(self.samples, n=4)
        return quartiles[2] - quartiles[0]

    @property
    def spread(self) -> float:
        """Относительный разброс IQR/median (доля единицы)."""
        return self.iqr / self.median if self.median else 0.0

    def as_dict(self) -> dict[str, Any]:
        """Сериализуемое представление для JSON-отчёта."""
        return {
            'name': self.name,
            'unit': self.unit,
            'note': self.note,
            'samples': list(self.samples),
            'median': self.median,
            'iqr': self.iqr,
            'min': min(self.samples),
            'max': max(self.samples),
        }


@dataclass(frozen=True)
class Scenario:
    """Сценарий: setup → warmup → N замеров → teardown."""

    name: str
    description: str
    setup: Callable[[], Awaitable[Any]]
    body: Callable[[Any], Awaitable[Any]]
    teardown: Callable[[Any], Awaitable[None]]
    unit: str = 'ms'


async def _noop_setup() -> None:
    return None


async def _noop_teardown(_: Any) -> None:
    return None


def _projection_events(count: int) -> list[tuple[int, Any, dict[str, Any]]]:
    """Собрать реалистичную смесь событий одного хода."""
    events: list[tuple[int, Any, dict[str, Any]]] = []
    seq = 0
    while len(events) < count:
        events.append((seq, EventKind.RUN_ACCEPTED, {'status': 'accepted'}))
        seq += 1
        for index in range(5):
            events.append((seq, EventKind.MESSAGE_DELTA, {'text': f'фрагмент {index} '}))
            seq += 1
        events.append(
            (
                seq,
                EventKind.TODOS_UPDATED,
                {'todos': [{'content': f'шаг {index}', 'status': 'pending'} for index in range(5)]},
            )
        )
        seq += 1
        events.append(
            (
                seq,
                EventKind.APPROVAL_REQUESTED,
                {'proposal_ids': ['p1']},
            )
        )
        seq += 1
        events.append((seq, EventKind.MESSAGE_FINAL, {'text': 'Итоговый ответ ассистента.'}))
        seq += 1
        events.append(
            (seq, EventKind.RUN_TERMINAL, {'status': 'completed', 'final_text': 'Итоговый ответ ассистента.'})
        )
        seq += 1
    return events[:count]


async def _projection_setup() -> list[tuple[int, Any, dict[str, Any]]]:
    return _projection_events(_PROJECTION_EVENTS)


async def _projection_body(events: list[tuple[int, Any, dict[str, Any]]]) -> int:
    view = ChatView()
    view.start_turn('вопрос', run_id='perf-run')
    proposals = {'p1': {'proposal_id': 'p1', 'section': 'summary', 'base_version': 'v1'}}
    for seq, kind, payload in events:
        view.apply(seq=seq, kind=kind, payload=payload, proposals=proposals)
    return len(view.messages)


async def _container_body(_: Any) -> int:
    """Собрать контейнер несколько раз на одном PG-handle и storage bundle."""
    handle = await bootstrap_persistence(PersistenceConfig.load(dsn=_plain_dsn()))
    try:
        runtime = handle.postgres_runtime
        if runtime is None:
            raise RuntimeError('container-build требует PostgreSQL')
        storage = build_postgres_storage(runtime.pool)
        modes = {
            create_app_container(persistence=handle, storage=storage).run_execution_mode
            for _ in range(_CONTAINER_ROUNDS)
        }
        return len(modes)
    finally:
        await handle.aclose()


def _submit_command(index: int) -> Any:
    return SubmitTurnCommand(
        user_id='perf-user',
        user_role='user',
        conversation_id=f'perf-conv-{index}',
        thread_id=f'perf-conv-{index}',
        prompt='Короткий пользовательский вопрос для замера приёма хода.',
    )


async def _submit_setup() -> Any:
    handle = await bootstrap_persistence(PersistenceConfig.load(dsn=_plain_dsn()))
    runtime = handle.postgres_runtime
    if runtime is None:
        raise RuntimeError('turn-accept-postgres требует PostgreSQL')
    container = create_app_container(
        persistence=handle,
        storage=build_postgres_storage(runtime.pool),
    )
    return container, runtime.pool.conninfo


async def _submit_body(state: Any) -> int:
    container, _dsn = state
    accepted = 0
    for _ in range(_ACCEPT_ROUNDS):
        command = _submit_command(time.perf_counter_ns())
        record: RunRecord = await container.accept_turn_use_case.execute(command)
        accepted += int(bool(record.run_id))
    return accepted


async def _submit_teardown(state: Any) -> None:
    """Закрыть пул и убрать следы benchmark-пользователя."""
    container, dsn = state
    await container.aclose()
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute("DELETE FROM app.runs WHERE user_id = 'perf-user'")
        await connection.execute("DELETE FROM app.conversations WHERE user_id = 'perf-user'")
    finally:
        await connection.close()


def _plain_dsn() -> str:
    """DSN без SQLAlchemy-драйвера; запись разрешена только в локальную БД."""
    dsn = os.getenv('DATABASE_URL', '').strip() or _PG_DSN
    normalized = dsn.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')
    return safety.require_local_dsn(normalized)


async def _database_available() -> bool:
    try:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
    except OSError, asyncpg.PostgresError:
        return False
    await connection.close()
    return True


async def _pg_run_stack(
    *,
    max_size: int = 2,
) -> tuple[AsyncConnectionPool[Any], RunCoordinator, PostgresRunRepository, PostgresRunEventStore]:
    """Поднять пул и собрать координатор поверх схемы `app`."""
    pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
        conninfo=_plain_dsn(),
        min_size=1,
        max_size=max_size,
        open=False,
        kwargs={'autocommit': True, 'row_factory': dict_row},
    )
    await pool.open(wait=True)
    runs = PostgresRunRepository(pool=pool)
    event_store = PostgresRunEventStore(pool=pool)
    coordinator = RunCoordinator(
        runs=runs,
        events=event_store,
        clock=lambda: datetime.now(tz=UTC),
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    return pool, coordinator, runs, event_store


async def _pg_setup(events: int = _PG_EVENTS) -> Any:
    """Пул, координатор и seed-запуски с фиксированным журналом."""
    pool, coordinator, runs, _events = await _pg_run_stack()
    seeded: list[RunRecord] = []
    for index in range(_PG_SEED_RUNS):
        record = await coordinator.accept(
            conversation_id=f'{_RUN_PREFIX}conv-{index}',
            thread_id=f'{_RUN_PREFIX}conv-{index}',
            user_id='perf-user',
            agent_id='agent',
            run_id=f'{_RUN_PREFIX}seed-{index}-{time.perf_counter_ns()}',
        )
        factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
        batch = [
            RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': f'фрагмент {index}'}))
            for index in range(events)
        ]
        await coordinator.record(batch)
        seeded.append(record)
    return {
        'pool': pool,
        'coordinator': coordinator,
        'runs': seeded,
        'snapshot': GetRunSnapshotQuery(runs=runs),
        'cursor': 0,
    }


async def _pg_teardown(state: Any) -> None:
    """Удалить строки сценария и закрыть пул даже при ошибке очистки."""
    pool = state['pool']
    try:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            # `app.run_events` ссылается на `app.runs` через ON DELETE CASCADE.
            await connection.execute('DELETE FROM app.runs WHERE run_id LIKE $1', f'{_RUN_PREFIX}%')
        finally:
            await connection.close()
    finally:
        await pool.close()


async def _pg_write_body(state: Any) -> int:
    """Тик worker'а: accept, пачка событий в журнал, чтение с курсора."""
    coordinator = state['coordinator']
    record: RunRecord = await coordinator.accept(
        conversation_id=f'{_RUN_PREFIX}write-conv-{time.perf_counter_ns()}',
        thread_id=f'{_RUN_PREFIX}write-conv-{time.perf_counter_ns()}',
        user_id='perf-user',
        agent_id='agent',
        run_id=f'{_RUN_PREFIX}write-{time.perf_counter_ns()}',
    )
    factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
    batch = [
        RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': f'фрагмент {index}'}))
        for index in range(_PG_EVENTS)
    ]
    for start in range(0, len(batch), _PG_BATCH):
        await coordinator.record(batch[start : start + _PG_BATCH])
    stored = await coordinator.events_after(record.run_id, after_seq=-1, limit=500)
    return len(stored)


async def _pg_snapshot_body(state: Any) -> int:
    """Один polling-тик UI: снимок независимого запуска с фиксированным журналом."""
    runs: list[RunRecord] = state['runs']
    cursor: int = state['cursor']
    state['cursor'] = (cursor + 1) % len(runs)
    snapshot = await state['snapshot'].execute(
        run_id=runs[cursor].run_id, actor_user_id='perf-user', after_seq=-1, limit=200
    )
    return len(snapshot.events)


class _FastExecutor:
    """Детерминированный исполнитель хода: две дельты, финал и терминал, без LLM."""

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать фиксированный поток событий без задержек."""
        del request
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'Го'})
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'тово'})
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Готово'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _NoResumer:
    """Resume в этих сценариях не используется."""

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Не вызывается: сценарии исполняют только новые ходы."""
        del request
        return
        yield  # pragma: no cover - делает функцию async-генератором


async def _pg_worker_setup() -> dict[str, Any]:
    """Поднять пул и заранее принять ходы для всех будущих замеров сессии."""
    # Каждый drain держит одно соединение, heartbeat-задача (при долгом ходе)
    # может взять ещё одно: даём двойной запас, чтобы пул не был узким местом.
    pool, coordinator, _runs, _events = await _pg_run_stack(max_size=_WORKER_CONCURRENCY * 2 + 1)
    seeded = 0
    for batch in range(_SEED_BUDGET['batches']):
        for index in range(_WORKER_PG_BATCH):
            conversation = f'{_RUN_PREFIX}worker-{batch}-{index}'
            record = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id='perf-user',
                agent_id='agent',
                run_id=f'{_RUN_PREFIX}worker-{batch}-{index}-{time.perf_counter_ns()}',
            )
            await coordinator.save_input(run_id=record.run_id, prompt='Короткий запрос для замера worker-а.')
            seeded += 1
    return {'pool': pool, 'coordinator': coordinator, 'seeded': seeded}


def _pg_worker_body_factory(concurrency: int) -> Callable[[dict[str, Any]], Awaitable[int]]:
    """Собрать тело замера для заданного числа параллельных worker'ов."""

    async def _body(state: dict[str, Any]) -> int:
        """Один замер: N ходов дренируют M параллельных worker'ов."""
        coordinator: RunCoordinator = state['coordinator']
        budget = {'left': _WORKER_PG_BATCH}
        processed = {'count': 0}

        async def _drain(index: int) -> None:
            worker = RunWorker(
                runs=coordinator,
                executor=_FastExecutor(),
                resumer=_NoResumer(),
                worker_id=f'perf-worker-{index}',
                claim_batch=5,
                delta_flush_chars=1,
            )
            idle_since = time.perf_counter()
            while budget['left'] > 0:
                candidates = await coordinator.claimable(limit=5)
                if not candidates:
                    if time.perf_counter() - idle_since > _WORKER_IDLE_TIMEOUT:
                        raise RuntimeError('очередь пуста: seed-запуски кончились или остались только чужие lease')
                    await asyncio.sleep(0.001)
                    continue
                idle_since = time.perf_counter()
                for run_id in candidates:
                    if budget['left'] <= 0:
                        return
                    budget['left'] -= 1
                    record = await coordinator.claim(run_id, worker_id=worker.worker_id)
                    if record is None:
                        # Гонку за lease выиграл другой worker — вернуть бюджет.
                        budget['left'] += 1
                        continue
                    await worker.process(record)
                    processed['count'] += 1

        await asyncio.gather(*(_drain(index) for index in range(concurrency)))
        if processed['count'] != _WORKER_PG_BATCH:
            raise RuntimeError(f'параллельные worker-ы обработали {processed["count"]}')
        return processed['count']

    return _body


async def _cold_start_setup() -> Path:
    root = Path.cwd()
    if not (root / 'src' / 'ui_reflex' / 'app.py').exists():
        raise RuntimeError('запускать из корня репозитория (ожидается src/ui_reflex/app.py)')
    return root


def _import_ui_once(root: Path) -> None:
    """Запустить отдельный процесс, который импортирует приложение UI."""
    existing = os.environ.get('PYTHONPATH', '')
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join(part for part in (str(root), existing) if part)}
    try:
        result = subprocess.run(
            [sys.executable, '-c', 'import src.ui_reflex.app'],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - защита от зависания
        raise RuntimeError('холодный старт UI не завершился за 180 с') from exc
    if result.returncode != 0:
        raise RuntimeError(f'импорт UI упал: {result.stderr[-500:]}')


async def _cold_start_body(root: Path) -> int:
    """Один холодный старт: новый процесс импортирует приложение UI."""
    await asyncio.to_thread(_import_ui_once, root)
    return 0


def _scenarios() -> list[Scenario]:
    """Реестр сценариев: быстрые первыми, БД — последними."""
    return [
        Scenario(
            name='projection-chat-1k',
            description=f'Применение {_PROJECTION_EVENTS} событий журнала к ChatView (polling-батч)',
            setup=_projection_setup,
            body=_projection_body,
            teardown=_noop_teardown,
        ),
        Scenario(
            name='pg-container-build',
            description=f'PostgreSQL: сборка AppContainer (composition root), x{_CONTAINER_ROUNDS}',
            setup=_noop_setup,
            body=_container_body,
            teardown=_noop_teardown,
        ),
        Scenario(
            name='ui-cold-start',
            description='Холодный старт процесса UI: spawn python + import src.ui_reflex.app',
            setup=_cold_start_setup,
            body=_cold_start_body,
            teardown=_noop_teardown,
        ),
        Scenario(
            name='pg-turn-accept',
            description=f'PostgreSQL: AcceptTurnUseCase — валидация, ACL, accept, запись хода, x{_ACCEPT_ROUNDS}',
            setup=_submit_setup,
            body=_submit_body,
            teardown=_submit_teardown,
        ),
        Scenario(
            name='pg-journal-write-200',
            description=f'PostgreSQL: accept + {_PG_EVENTS} событий пачками по {_PG_BATCH} + чтение журнала',
            setup=_pg_setup,
            body=_pg_write_body,
            teardown=_pg_teardown,
            unit='ms',
        ),
        Scenario(
            name='pg-worker-single-40',
            description=(f'PostgreSQL: {_WORKER_PG_BATCH} ходов обрабатывает 1 worker (claim/lease/журнал/финал)'),
            setup=_pg_worker_setup,
            body=_pg_worker_body_factory(1),
            teardown=_pg_teardown,
        ),
        Scenario(
            name='pg-worker-concurrent-40',
            description=(
                f'PostgreSQL: {_WORKER_PG_BATCH} ходов дренируют {_WORKER_CONCURRENCY} worker-а '
                '(claim/lease/журнал/финал)'
            ),
            setup=_pg_worker_setup,
            body=_pg_worker_body_factory(_WORKER_CONCURRENCY),
            teardown=_pg_teardown,
        ),
        Scenario(
            name='pg-snapshot-poll',
            description=f'PostgreSQL: снимок запуска с {_PG_EVENTS} событиями (страница 200)',
            setup=_pg_setup,
            body=_pg_snapshot_body,
            teardown=_pg_teardown,
        ),
    ]


async def _measure(scenario: Scenario, repeats: int) -> Sample:
    """Одна сессия: setup/warmup/teardown вне замера."""
    state = await scenario.setup()
    try:
        await scenario.body(state)  # warmup: импорты, кэши, первая компиляция
        gc.collect()  # стабильное состояние кучи до серии, без сборки внутри замера
        samples: list[float] = []
        for _ in range(repeats):
            started = time.perf_counter()
            await scenario.body(state)
            samples.append((time.perf_counter() - started) * 1000.0)
    finally:
        await scenario.teardown(state)
    return Sample(name=scenario.name, unit='ms', samples=tuple(samples), note=scenario.description)


async def _measure_sessions(scenario: Scenario, repeats: int, sessions: int) -> Sample:
    """Несколько независимых сессий: медиана медиан и разброс между сессиями.

    Одна сессия на NTFS/Windows не воспроизводима (разброс между сессиями до
    ×1.7), поэтому baseline по умолчанию — три сессии, а не один прогон.
    """
    medians = [(await _measure(scenario, repeats)).median for _ in range(sessions)]
    note = f'{scenario.description}; sessions={sessions}, repeats={repeats}'
    return Sample(name=scenario.name, unit='ms', samples=tuple(medians), note=note)


async def _profile(scenario: Scenario, repeats: int) -> str:
    """cProfile-профиль только по телу сценария: setup, warmup и teardown не входят."""
    state = await scenario.setup()
    try:
        await scenario.body(state)
        gc.collect()
        profiler = cProfile.Profile()
        profiler.enable()
        for _ in range(repeats):
            await scenario.body(state)
        profiler.disable()
    finally:
        await scenario.teardown(state)
    stream = io.StringIO()
    stats = pstats.Stats(profiler, stream=stream).sort_stats('cumulative')
    stats.print_stats(10)
    return stream.getvalue()


def _print_table(samples: list[Sample], sessions: int) -> None:
    print()
    print(f'{"scenario":<26} {"median":>9} {"min":>9} {"max":>9} {"spread":>7}')
    for sample in samples:
        print(
            f'{sample.name:<26} {sample.median:>9.2f} '
            f'{min(sample.samples):>9.2f} {max(sample.samples):>9.2f} {sample.spread:>6.0%}'
        )
    print()
    if sessions > 1:
        print(f'Единицы: миллисекунды; медиана медиан по {sessions} сессиям, min/max — между сессиями.')
        print('spread = (max-min)/median по сессиям.')
    else:
        print('Единицы: миллисекунды на один прогон; min/max — внутри одной сессии.')
    print('spread > 50% означает шумную среду: выводы по такому сценарию не делать.')


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Бенчмарк критических путей Sisyphus Platform без LLM.')
    parser.add_argument('--repeats', type=int, default=_DEFAULT_REPEATS, help='Замеров на сценарий (>=5).')
    parser.add_argument('--sessions', type=int, default=3, help='Независимых сессий (>=1); baseline — 3.')
    parser.add_argument('--scenario', action='append', default=[], help='Имя сценария (можно несколько).')
    parser.add_argument('--profile', default='', help='Имя сценария для cProfile top-10.')
    parser.add_argument('--json', default='', help='Путь JSON-отчёта (пусто — не писать).')
    return parser


def _write_report(path: str, payload: dict[str, Any]) -> None:
    """Записать JSON-отчёт (синхронно: файл маленький, event loop не нужен)."""
    Path(path).write_text(json.dumps(payload, indent=2), encoding='utf-8')


async def _main() -> int:
    args = _parser().parse_args()
    # INFO-логи сценариев не должны попадать в таблицу замеров.
    os.environ.setdefault('LOG_LEVEL', 'WARNING')
    if args.repeats < _MIN_REPEATS:
        print(f'нужно не меньше {_MIN_REPEATS} замеров: на меньшей выборке медиана не устойчива', file=sys.stderr)
        return 2
    if args.sessions < 1:
        print('нужна хотя бы одна сессия', file=sys.stderr)
        return 2

    _SEED_BUDGET['batches'] = args.sessions * (args.repeats + 1) + 2
    scenarios = _scenarios()
    selected = [item for item in scenarios if not args.scenario or item.name in args.scenario]
    if not selected:
        print(f'неизвестный сценарий; доступны: {[item.name for item in scenarios]}', file=sys.stderr)
        return 2

    database_ready = await _database_available()
    results: list[Sample] = []
    profile_text = ''
    for scenario in selected:
        if scenario.name.startswith('pg-') and not database_ready:
            print(f'[skip] {scenario.name}: PostgreSQL недоступен', file=sys.stderr)
            continue
        sample = await _measure_sessions(scenario, args.repeats, args.sessions)
        if scenario.name == args.profile:
            profile_text = await _profile(scenario, args.repeats)
        results.append(sample)
        print(f'[done] {scenario.name}: median={sample.median:.2f} ms, spread={sample.spread:.0%}')

    if not results:
        print('нет выполненных сценариев', file=sys.stderr)
        return 1

    _print_table(results, args.sessions)
    if profile_text:
        print('=== cProfile top-10 (cumulative) ===')
        print(profile_text)
    if args.json:
        _write_report(
            args.json,
            {
                'sessions': args.sessions,
                'repeats': args.repeats,
                'results': [item.as_dict() for item in results],
            },
        )
        print(f'JSON: {args.json}')
    return 0


def main() -> None:
    """Точка входа: селекторный event loop нужен async `psycopg` на Windows."""
    raise SystemExit(asyncio.run(_main(), loop_factory=asyncio.SelectorEventLoop))


if __name__ == '__main__':
    main()

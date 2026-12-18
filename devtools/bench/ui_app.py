"""Локальный Reflex dev-UI benchmark-контура.

Запускается отдельно от продуктового UI: список Phoenix datasets, запуск
native-адаптера, визуализация прогона, чат с аналитиком и HTML-презентации в
sandbox-iframe. Все файлы — в `.bench/`; наружу уходит только явный запуск
раннера и запросы к Phoenix/LLM по инициативе разработчика.
"""

from __future__ import annotations

import asyncio
from typing import Any

import reflex as rx
from devtools.bench.analyst import ask_analyst, build_run_context
from devtools.bench.catalog import BENCHMARK_ORDER
from devtools.bench.native import NativeRunOptions, run_native_benchmark
from devtools.bench.paths import BenchPaths
from devtools.bench.phoenix_api import PhoenixRestClient
from devtools.bench.report import build_report
from devtools.bench.runs import load_runs, load_selected_runs, summarize_run

__all__ = ['BenchDevState', 'app', 'index']


def _paths() -> BenchPaths:
    return BenchPaths.resolve(None)


def _list_phoenix_datasets() -> tuple[list[dict[str, str]], str]:
    rows: list[dict[str, str]] = []
    try:
        with PhoenixRestClient.from_config() as client:
            for item in client.list_datasets():
                if not item.name.startswith('bench/'):
                    continue
                benchmark_id = item.name.removeprefix('bench/').strip()
                if not benchmark_id:
                    continue
                rows.append(
                    {
                        'name': item.name,
                        'id': item.id,
                        'label': f'{item.name} · {item.example_count} примеров · Phoenix',
                        'benchmark_id': benchmark_id,
                        'example_count': str(item.example_count),
                        'source': 'Phoenix',
                    }
                )
        if rows:
            return sorted(rows, key=lambda row: row['name']), 'Phoenix доступен'
    except Exception as exc:  # noqa: BLE001 - UI должен работать и без Phoenix
        fallback_status = f'Phoenix недоступен ({type(exc).__name__}); показаны локальные наборы'
    else:
        fallback_status = 'Phoenix доступен, benchmark datasets не найдены; показаны локальные наборы'
    local_rows: list[dict[str, str]] = []
    for benchmark_id in BENCHMARK_ORDER:
        manifest_path = _paths().dataset_manifest(benchmark_id)
        try:
            import json  # noqa: PLC0415 - локальный fallback без Phoenix

            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get('status') != 'available':
            continue
        local_rows.append(
            {
                'name': f'bench/{benchmark_id}',
                'id': '',
                'label': f'bench/{benchmark_id} · {manifest.get("task_count")} задач · локально',
                'benchmark_id': benchmark_id,
                'example_count': str(manifest.get('task_count') or 0),
                'source': 'local',
            }
        )
    return local_rows, fallback_status


def _run_rows() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for record in load_runs(_paths()):
        stats = summarize_run(record)
        metrics = stats['metrics']
        agent_model = ' / '.join(part for part in (str(stats['agent']), str(stats['model'])) if part) or '—'
        rows.append(
            {
                'run_id': record.run_id,
                'name': str(stats['name']),
                'benchmark_id': str(stats['benchmark_id']),
                'status': str(stats['status']),
                'pass_rate': '—' if metrics['pass_rate'] is None else f'{metrics["pass_rate"] * 100:.1f}%',
                'mean_score': '—' if metrics['mean_score'] is None else f'{metrics["mean_score"]:.3f}',
                'total': str(metrics['total']),
                'created_at': str(stats['created_at']),
                'label': f'{record.run_id} · {stats["benchmark_id"]} · {agent_model} · {metrics["passed"]}/{metrics["total"]} passed',
                'error': str(record.manifest.get('error') or ''),
            }
        )
    return rows


def _run_details(run_id: str) -> dict[str, Any]:
    records = load_selected_runs(_paths(), [run_id]) if run_id else []
    if not records:
        return {
            'title': '',
            'metrics': [],
            'categories': [],
            'trials': [],
        }
    record = records[0]
    stats = summarize_run(record)
    metrics = stats['metrics']
    metric_cards = [
        {'label': 'Trials', 'value': str(metrics['total'])},
        {'label': 'Passed / Failed', 'value': f'{metrics["passed"]} / {metrics["failed"]}'},
        {'label': 'Errors / Skipped', 'value': f'{metrics["errors"]} / {metrics["skipped"]}'},
        {'label': 'Pass rate', 'value': '—' if metrics['pass_rate'] is None else f'{metrics["pass_rate"] * 100:.1f}%'},
        {'label': 'Mean score', 'value': '—' if metrics['mean_score'] is None else f'{metrics["mean_score"]:.4f}'},
        {
            'label': 'Cost USD',
            'value': '—' if metrics['cost_total_usd'] is None else f'{metrics["cost_total_usd"]:.4f}',
        },
    ]
    categories = [
        {
            'category': category,
            'total': str(item['total']),
            'passed': str(item['passed']),
            'failed': str(item['failed']),
            'errors': str(item['errors']),
            'pass_rate': '—' if item['pass_rate'] is None else f'{item["pass_rate"] * 100:.1f}%',
            'bar_width': f'{max(0.0, min(100.0, (item["pass_rate"] or 0.0) * 100.0)):.1f}%',
        }
        for category, item in stats['by_category'].items()
    ]
    trials = [
        {
            'task_id': str(trial.get('task_id') or ''),
            'category': str(trial.get('category') or '—'),
            'status': str(trial.get('status') or ''),
            'score': '—' if not isinstance(trial.get('score'), (int, float)) else f'{float(trial["score"]):.3f}',
            'latency': '—'
            if not isinstance(trial.get('latency_ms'), (int, float))
            else f'{float(trial["latency_ms"]):.1f}',
            'error': str(trial.get('error') or '')[:160],
        }
        for trial in record.trials[:500]
    ]
    return {
        'title': f'{stats["name"]} · {stats["benchmark_id"]} · {stats["status"]}',
        'metrics': metric_cards,
        'categories': categories,
        'trials': trials,
    }


class BenchDevState(rx.State):
    """Состояние локального dev-UI: datasets, runs, визуализация и чат."""

    datasets: list[dict[str, str]] = []  # noqa: RUF012 - reactive State var
    dataset_options: list[str] = []  # noqa: RUF012 - reactive State var
    runs: list[dict[str, str]] = []  # noqa: RUF012 - reactive State var
    run_options: list[str] = []  # noqa: RUF012 - reactive State var
    selected_dataset_label: str = ''
    selected_run: str = ''
    selected_run_label: str = ''
    status_message: str = 'Загрузка…'
    is_running: bool = False
    command_override: str = ''
    model: str = ''
    selected_run_title: str = ''
    metric_cards: list[dict[str, str]] = []  # noqa: RUF012 - reactive State var
    category_rows: list[dict[str, str]] = []  # noqa: RUF012 - reactive State var
    trial_rows: list[dict[str, str]] = []  # noqa: RUF012 - reactive State var
    chat_input: str = ''
    chat_messages: list[dict[str, str]] = []  # noqa: RUF012 - reactive State var
    chat_busy: bool = False

    def _apply_details(self, run_id: str) -> None:
        details = _run_details(run_id)
        self.selected_run_title = str(details['title'])
        self.metric_cards = list(details['metrics'])
        self.category_rows = list(details['categories'])
        self.trial_rows = list(details['trials'])

    def _refresh_local(self) -> None:
        rows = _run_rows()
        self.runs = rows
        self.run_options = [row['label'] for row in rows]
        run_ids = [row['run_id'] for row in rows]
        if self.selected_run not in run_ids:
            self.selected_run = run_ids[-1] if run_ids else ''
        match = next((row for row in rows if row['run_id'] == self.selected_run), None)
        self.selected_run_label = str(match['label']) if match is not None else ''
        self._apply_details(self.selected_run)

    @rx.event
    async def load(self) -> None:
        """Загрузить Phoenix datasets и локальные прогоны при открытии страницы."""
        datasets, phoenix_status = await asyncio.to_thread(_list_phoenix_datasets)
        self.datasets = datasets
        self.dataset_options = [item['label'] for item in datasets]
        labels = [item['label'] for item in datasets]
        if self.selected_dataset_label not in labels:
            self.selected_dataset_label = labels[0] if labels else ''
        self._refresh_local()
        self.status_message = phoenix_status

    @rx.event
    async def refresh(self) -> None:
        """Перечитать datasets Phoenix и локальные прогоны."""
        await self.load()

    @rx.event
    def set_selected_dataset(self, value: str) -> None:
        """Выбрать Phoenix dataset."""
        self.selected_dataset_label = value

    @rx.event
    def set_selected_run(self, value: str) -> None:
        """Выбрать локальный прогон и загрузить его детали."""
        match = next((row for row in self.runs if row['label'] == value), None)
        if match is None:
            return
        self.selected_run_label = value
        self.selected_run = str(match['run_id'])
        self._apply_details(self.selected_run)

    @rx.event
    def set_command_override(self, value: str) -> None:
        """Обновить wrapper-команду native runner-а."""
        self.command_override = value

    @rx.event
    def set_model(self, value: str) -> None:
        """Обновить model для native runner-а."""
        self.model = value

    @rx.event
    def set_chat_input(self, value: str) -> None:
        """Обновить поле ввода чата."""
        self.chat_input = value

    @rx.event(background=True)
    async def start_run(self) -> None:
        """Запустить native-адаптер для выбранного Phoenix dataset в фоне."""
        async with self:
            dataset_label = self.selected_dataset_label
            dataset_row = next((item for item in self.datasets if item['label'] == dataset_label), None)
            command_override = self.command_override
            model = self.model
            if dataset_row is None:
                self.status_message = 'Сначала выберите benchmark dataset.'
                return
            dataset_name = str(dataset_row['name'])
            self.is_running = True
            self.status_message = f'Запуск {dataset_name}…'
        try:
            options = NativeRunOptions(
                benchmark_id=str(dataset_row['benchmark_id']),
                dataset_name=dataset_name,
                dataset_id=str(dataset_row['id']),
                model=model,
                agent='sisyphus',
                harness='deepagents',
                command_override=command_override,
            )
            record = await asyncio.to_thread(run_native_benchmark, _paths(), options)
            await asyncio.to_thread(build_report, _paths())
            error = str(record.manifest.get('error') or '')
            status = str(record.manifest.get('status') or '')
            async with self:
                self.is_running = False
                self.status_message = (
                    f'Прогон {record.run_id}: {status}'
                    if status == 'recorded'
                    else f'Прогон {record.run_id} не выполнен: {error}'
                )
                self._refresh_local()
                self.selected_run = record.run_id
                match = next((row for row in self.runs if row['run_id'] == record.run_id), None)
                self.selected_run_label = str(match['label']) if match is not None else ''
                self._apply_details(record.run_id)
        except Exception as exc:  # noqa: BLE001 - ошибка UI показывается статусом
            async with self:
                self.is_running = False
                self.status_message = f'Ошибка запуска: {type(exc).__name__}: {exc}'

    async def _send_question(self, question: str) -> None:
        async with self:
            run_id = self.selected_run
            history = list(self.chat_messages)
            self.chat_input = ''
            self.chat_messages = [*history, {'role': 'user', 'text': question, 'html': ''}]
            self.chat_busy = True
        try:
            context = await asyncio.to_thread(build_run_context, _paths(), run_id)
            result = await asyncio.to_thread(ask_analyst, question, context, history=history)
            async with self:
                self.chat_messages = [
                    *self.chat_messages,
                    {'role': 'assistant', 'text': str(result.get('text') or ''), 'html': str(result.get('html') or '')},
                ]
                self.chat_busy = False
        except Exception as exc:  # noqa: BLE001 - чат не должен ронять UI
            async with self:
                self.chat_messages = [
                    *self.chat_messages,
                    {
                        'role': 'assistant',
                        'text': (
                            f'Не удалось получить ответ аналитика ({type(exc).__name__}). '
                            'Проверьте LLM-провайдера в окружении стенда.'
                        ),
                        'html': '',
                    },
                ]
                self.chat_busy = False

    @rx.event(background=True)
    async def send_chat(self) -> None:
        """Отправить вопрос аналитику по выбранному прогону."""
        async with self:
            question = self.chat_input.strip()
            if not question:
                return
        await self._send_question(question)

    @rx.event(background=True)
    async def visualize_run(self) -> None:
        """Попросить аналитика построить HTML-визуализацию выбранного прогона."""
        await self._send_question(
            'Визуализируй результаты выбранного прогона: сделай красивую HTML-страницу с ключевыми метриками, '
            'диаграммой по категориям и таблицей проблемных trials.'
        )


def _chat_message(message: Any) -> rx.Component:
    return rx.box(
        rx.text(message['text'], white_space='pre-wrap'),
        rx.cond(
            message['html'] != '',
            rx.el.iframe(
                src_doc=message['html'],
                sandbox='',
                title='HTML-визуализация бенчмарка',
                style={
                    'width': '100%',
                    'height': '560px',
                    'marginTop': '10px',
                    'border': '1px solid #d8dee6',
                    'borderRadius': '10px',
                    'background': '#ffffff',
                },
            ),
            rx.fragment(),
        ),
        padding='12px',
        border_radius='10px',
        border='1px solid #d8dee6',
        background=rx.cond(message['role'] == 'user', '#eef4ff', '#ffffff'),
    )


def _metric_card(card: Any) -> rx.Component:
    return rx.box(
        rx.text(card['label'], font_size='11px', color='#5f6b7a', text_transform='uppercase'),
        rx.text(card['value'], font_size='24px', font_weight='650', margin_top='4px'),
        padding='12px 14px',
        border='1px solid #d8dee6',
        border_radius='10px',
        background='#ffffff',
    )


def _category_row(row: Any) -> rx.Component:
    return rx.el.tr(
        rx.el.td(row['category']),
        rx.el.td(row['total']),
        rx.el.td(row['passed']),
        rx.el.td(row['failed']),
        rx.el.td(row['errors']),
        rx.el.td(row['pass_rate']),
        rx.el.td(
            rx.box(
                rx.box(
                    width=row['bar_width'],
                    height='8px',
                    background='#2457c5',
                    border_radius='999px',
                ),
                width='100%',
                min_width='90px',
                height='8px',
                background='#e3e8ef',
                border_radius='999px',
                overflow='hidden',
            )
        ),
        style={'borderBottom': '1px solid #e3e8ef'},
    )


def _trial_row(row: Any) -> rx.Component:
    return rx.el.tr(
        rx.el.td(rx.code(row['task_id'])),
        rx.el.td(row['category']),
        rx.el.td(row['status']),
        rx.el.td(row['score']),
        rx.el.td(row['latency']),
        rx.el.td(row['error']),
        style={'borderBottom': '1px solid #e3e8ef', 'fontSize': '12px'},
    )


def index() -> rx.Component:
    """Страница локального dev-UI."""
    return rx.box(
        rx.vstack(
            rx.hstack(
                rx.heading('Sisyphus Bench · Dev UI', size='6'),
                rx.spacer(),
                rx.button('Обновить', on_click=BenchDevState.refresh, variant='soft'),
                width='100%',
                align='center',
            ),
            rx.text(BenchDevState.status_message, color='#5f6b7a'),
            rx.box(
                rx.vstack(
                    rx.text('1. Benchmark из Phoenix dataset', font_weight='650'),
                    rx.hstack(
                        rx.select(
                            BenchDevState.dataset_options,
                            value=BenchDevState.selected_dataset_label,
                            on_change=BenchDevState.set_selected_dataset,
                            width='420px',
                            placeholder='Выберите dataset',
                        ),
                        rx.input(
                            placeholder='Опционально: wrapper-команда, пишущая JSONL в {output}',
                            value=BenchDevState.command_override,
                            on_change=BenchDevState.set_command_override,
                            width='360px',
                        ),
                        rx.input(
                            placeholder='model (для native runner)',
                            value=BenchDevState.model,
                            on_change=BenchDevState.set_model,
                            width='190px',
                        ),
                        rx.button(
                            'Запустить',
                            on_click=BenchDevState.start_run,
                            loading=BenchDevState.is_running,
                            disabled=BenchDevState.is_running,
                        ),
                        spacing='3',
                        width='100%',
                        wrap='wrap',
                    ),
                    rx.text(
                        'Без команды используется официальный CLI (gaia2-runner / scripts/run.sh / tau2) с каноническим JSONL в {output}.',
                        font_size='11px',
                        color='#5f6b7a',
                    ),
                    spacing='2',
                    width='100%',
                    align='start',
                ),
                padding='16px',
                border='1px solid #d8dee6',
                border_radius='12px',
                width='100%',
                background='#fafbfc',
            ),
            rx.hstack(
                rx.text('2. Прогон', font_weight='650'),
                rx.select(
                    BenchDevState.run_options,
                    value=BenchDevState.selected_run_label,
                    on_change=BenchDevState.set_selected_run,
                    width='520px',
                    placeholder='Выберите прогон',
                ),
                spacing='3',
                align='center',
                width='100%',
            ),
            rx.cond(
                BenchDevState.selected_run_title != '',
                rx.vstack(
                    rx.heading(BenchDevState.selected_run_title, size='4'),
                    rx.grid(
                        rx.foreach(BenchDevState.metric_cards, _metric_card),
                        columns='repeat(auto-fit, minmax(150px, 1fr))',
                        spacing='3',
                        width='100%',
                    ),
                    rx.box(
                        rx.el.table(
                            rx.el.thead(
                                rx.el.tr(
                                    rx.el.th('Категория'),
                                    rx.el.th('Trials'),
                                    rx.el.th('Pass'),
                                    rx.el.th('Fail'),
                                    rx.el.th('Err'),
                                    rx.el.th('Pass rate'),
                                    rx.el.th(''),
                                )
                            ),
                            rx.el.tbody(rx.foreach(BenchDevState.category_rows, _category_row)),
                            style={
                                'width': '100%',
                                'borderCollapse': 'collapse',
                                'fontSize': '13px',
                                'textAlign': 'left',
                            },
                        ),
                        width='100%',
                        overflow_x='auto',
                    ),
                    rx.box(
                        rx.el.table(
                            rx.el.thead(
                                rx.el.tr(
                                    rx.el.th('Task'),
                                    rx.el.th('Category'),
                                    rx.el.th('Status'),
                                    rx.el.th('Score'),
                                    rx.el.th('Latency ms'),
                                    rx.el.th('Error'),
                                )
                            ),
                            rx.el.tbody(rx.foreach(BenchDevState.trial_rows, _trial_row)),
                            style={
                                'width': '100%',
                                'borderCollapse': 'collapse',
                                'fontSize': '13px',
                                'textAlign': 'left',
                            },
                        ),
                        width='100%',
                        max_height='420px',
                        overflow='auto',
                    ),
                    spacing='3',
                    width='100%',
                    align='start',
                ),
                rx.text('Импортируйте или запустите прогон, чтобы увидеть метрики.', color='#5f6b7a'),
            ),
            rx.heading('3. Аналитик по результатам', size='4'),
            rx.box(
                rx.vstack(
                    rx.foreach(BenchDevState.chat_messages, _chat_message),
                    rx.hstack(
                        rx.input(
                            placeholder='Спросите о результатах или попросите HTML-визуализацию…',
                            value=BenchDevState.chat_input,
                            on_change=BenchDevState.set_chat_input,
                            width='100%',
                            flex='1',
                        ),
                        rx.button('Спросить', on_click=BenchDevState.send_chat, disabled=BenchDevState.chat_busy),
                        rx.button(
                            'Визуализировать HTML',
                            on_click=BenchDevState.visualize_run,
                            variant='soft',
                            disabled=BenchDevState.chat_busy,
                        ),
                        width='100%',
                        spacing='2',
                    ),
                    spacing='3',
                    width='100%',
                    align='start',
                ),
                padding='16px',
                border='1px solid #d8dee6',
                border_radius='12px',
                width='100%',
                background='#fafbfc',
            ),
            spacing='5',
            width='100%',
            max_width='1240px',
            margin='0 auto',
            align='start',
        ),
        padding='24px',
        min_height='100vh',
        background='#f6f7f9',
        font_family='ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif',
    )


app = rx.App()
app.add_page(index, route='/', title='Sisyphus Bench · Dev UI', on_load=BenchDevState.load)

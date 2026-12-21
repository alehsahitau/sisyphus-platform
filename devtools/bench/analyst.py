"""Аналитик результатов бенчмарков и генератор HTML-визуализаций для dev-UI."""

from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING, Any

from devtools.bench.runs import load_runs, load_selected_runs, overall_summary, summarize_run

if TYPE_CHECKING:
    from collections.abc import Sequence

    from devtools.bench.paths import BenchPaths

__all__ = ['ask_analyst', 'build_run_context', 'sanitize_bench_html']

_VISUAL_KEYWORDS = (
    'визуал',
    'график',
    'диаграмм',
    'презентац',
    'html',
    'chart',
    'visual',
    'dashboard',
    'дашборд',
)
_SYSTEM_ANALYST = (
    'Ты аналитик результатов бенчмарков агентных harness-ов. Отвечай по-русски, кратко и по делу. '
    'Опирайся только на переданный JSON-контекст, не выдумывай чисел. Указывай run_id и task_id, '
    'если ссылаешься на конкретные результаты; явно отмечай ошибки и skipped.'
)
_SYSTEM_VISUAL = (
    'Ты аналитик результатов бенчмарков и HTML-дизайнер. Верни ТОЛЬКО один полный HTML-документ '
    'без markdown-обёртки: <!doctype html><html>...</html>. Используй только inline CSS и SVG, '
    'без JavaScript, без внешних ресурсов, шрифтов, картинок и ссылок. Построй наглядную '
    'визуализацию по переданному JSON-контексту с точными числами: заголовок, карточки метрик, '
    'столбчатые диаграммы по категориям и таблицу ключевых trials. Не придумывай данные.'
)


def _is_visual_request(question: str) -> bool:
    lowered = question.lower()
    return any(keyword in lowered for keyword in _VISUAL_KEYWORDS)


def _sample_trials(record: Any, *, limit: int = 60) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for trial in record.trials:
        rows.append(
            {
                'task_id': trial.get('task_id'),
                'category': trial.get('category'),
                'status': trial.get('status'),
                'score': trial.get('score'),
                'passed': trial.get('passed'),
                'latency_ms': trial.get('latency_ms'),
                'cost_usd': trial.get('cost_usd'),
                'error': (str(trial.get('error') or '')[:160] or None),
            }
        )
    if len(rows) <= limit:
        return rows
    interesting = [row for row in rows if row.get('status') in {'error', 'failed'}]
    return (interesting[:limit] + rows)[:limit]


def build_run_context(paths: BenchPaths, run_id: str = '') -> str:
    """Собрать компактный JSON-контекст выбранного прогона (или всех)."""
    records = load_selected_runs(paths, [run_id]) if run_id else load_runs(paths)
    if run_id and not records:
        return json.dumps({'error': f'run_id {run_id!r} не найден в локальном хранилище'}, ensure_ascii=False)
    payload = {
        'selected_run_id': run_id or None,
        'overall': overall_summary(records),
        'runs': [
            {
                **summarize_run(record),
                'manifest': {
                    key: record.manifest.get(key)
                    for key in (
                        'run_id',
                        'name',
                        'benchmark_id',
                        'benchmark_version',
                        'agent',
                        'model',
                        'harness',
                        'status',
                        'created_at',
                    )
                },
                'trials_sample': _sample_trials(record),
                'trial_count_total': len(record.trials),
            }
            for record in records
        ],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _message_text(message: Any) -> str:
    content = getattr(message, 'content', message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get('text'), str):
                parts.append(str(block['text']))
        return '\n'.join(parts)
    return str(content or '')


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    fence = re.search(r'```(?:html)?\s*(.*?)```', text, re.IGNORECASE | re.DOTALL)
    if fence:
        return str(fence.group(1)).strip()
    start = text.lower().find('<!doctype')
    if start == -1:
        start = text.lower().find('<html')
    return text[start:].strip() if start != -1 else text


def sanitize_bench_html(raw: str) -> str:
    """Очистить HTML модели от скриптов/событий/внешних ресурсов для sandbox-iframe."""
    text = _strip_code_fence(raw)
    if not text:
        return ''
    tag_attrs = r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*"
    text = re.sub(
        r'<\s*(script|iframe|object|embed|link|base|form)\b' + tag_attrs + r'>.*?<\s*/\s*\1\s*>',
        '',
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(
        r'<\s*(?:script|iframe|object|embed|link|base|form)\b' + tag_attrs + r'/?>',
        '',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r'\son[a-z]+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', '', text, flags=re.IGNORECASE)
    text = re.sub(r'(?i)javascript\s*:', '', text)
    text = re.sub(r'\s(?:src|href)\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', '', text, flags=re.IGNORECASE)
    text = re.sub(r'@import[^;]+;?', '', text, flags=re.IGNORECASE)
    text = re.sub(r'url\s*\(\s*(?!["\']?data:)[^)]+\)', 'none', text, flags=re.IGNORECASE)
    csp = (
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:;\">"
    )
    if '<head' in text.lower():
        text = re.sub(r'(<head\b[^>]*>)', r'\1' + csp, text, count=1, flags=re.IGNORECASE)
    elif '<html' in text.lower():
        text = re.sub(r'(<html\b[^>]*>)', r'\1<head>' + csp + '</head>', text, count=1, flags=re.IGNORECASE)
    else:
        text = f'<!doctype html><html><head><meta charset="utf-8">{csp}</head><body>{text}</body></html>'
    return text


def ask_analyst(
    question: str,
    context: str,
    *,
    model: Any | None = None,
    history: Sequence[dict[str, str]] | None = None,
    provider: str | None = None,
    model_name: str | None = None,
) -> dict[str, str]:
    """Ответить на вопрос по результатам; при запросе визуализации вернуть HTML.

    Возвращает `{'text': ..., 'html': ...}`; `html` заполнен только для
    визуализации и уже очищен для sandbox-iframe. Провайдер/модель по умолчанию
    берутся из `BENCH_ANALYST_PROVIDER`/`BENCH_ANALYST_MODEL`, затем из
    штатного `LLMConfig`.
    """
    visual = _is_visual_request(question)
    if model is None:
        from src.agent_core.models import get_chat_model  # noqa: PLC0415 - модель нужна только при запросе без инъекции

        resolved_provider = (provider or os.getenv('BENCH_ANALYST_PROVIDER') or '').strip() or None
        resolved_model = (model_name or os.getenv('BENCH_ANALYST_MODEL') or '').strip() or None
        kwargs: dict[str, Any] = {'model': resolved_model} if resolved_model else {}
        model = get_chat_model(resolved_provider, **kwargs) if resolved_provider else get_chat_model(**kwargs)
    from langchain_core.messages import HumanMessage, SystemMessage  # noqa: PLC0415 - ленивый импорт LLM-зависимости

    messages: list[Any] = [
        SystemMessage(content=f'{_SYSTEM_VISUAL if visual else _SYSTEM_ANALYST}\n\nКонтекст:\n{context}')
    ]
    for item in (history or [])[-6:]:
        role = str(item.get('role') or '')
        text = str(item.get('text') or '')
        if role == 'user' and text:
            messages.append(HumanMessage(content=text))
    messages.append(HumanMessage(content=question))
    raw = _message_text(model.invoke(messages))
    if visual:
        html = sanitize_bench_html(raw)
        text = 'Визуализация готова и отображена в чате.' if html else 'Не удалось получить HTML-визуализацию.'
        return {'text': text, 'html': html}
    return {'text': raw.strip(), 'html': ''}

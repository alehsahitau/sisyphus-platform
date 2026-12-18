"""Локальные статистика, Markdown-отчёт и статический dev-UI без сети."""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from devtools.bench.paths import BenchPaths, atomic_write_json, atomic_write_text
from devtools.bench.runs import load_runs, overall_summary, summarize_run
from devtools.bench.sources import write_catalog

__all__ = ['ReportArtifacts', 'build_report']


@dataclass(frozen=True, slots=True)
class ReportArtifacts:
    """Пути трёх локальных артефактов отчёта."""

    statistics: str
    markdown: str
    ui: str


def _iso_now(now: datetime | None) -> str:
    return (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _fmt_pct(value: Any) -> str:
    return '—' if not isinstance(value, (int, float)) else f'{value * 100:.1f}%'


def _fmt_num(value: Any, digits: int = 4) -> str:
    return '—' if not isinstance(value, (int, float)) else f'{value:.{digits}f}'


def _fmt_cost(value: Any) -> str:
    return '—' if not isinstance(value, (int, float)) else f'${value:.4f}'


def _fmt_int(value: Any) -> str:
    return '—' if value is None else str(value)


def _short_source(url: str) -> str:
    """Показать URL как текст без схемы: UI не содержит внешних ссылок."""
    if not url:
        return '—'
    parsed = urlsplit(url)
    if parsed.scheme and parsed.netloc:
        return f'{parsed.netloc}{parsed.path}'
    return url.replace('https://', '').replace('http://', '')


def _md_cell(value: Any) -> str:
    return str(value if value is not None else '—').replace('|', '\\|').replace('\n', ' ')


def _render_markdown(statistics: dict[str, Any]) -> str:
    benchmarks: list[dict[str, Any]] = statistics['benchmarks']
    runs: list[dict[str, Any]] = statistics['runs']
    overall = statistics['overall']
    lines = [
        '# Sisyphus bench — локальный отчёт',
        '',
        f'- Сформирован (UTC): `{statistics["generated_at"]}`',
        f'- Локальное хранилище: `{statistics["home"]}`',
        '- Отчёт, статистика и dev-UI лежат только в локальной untracked-папке и не отправляются наружу.',
        '',
        '## Наборы',
        '',
        '| ID | Название | Статус | Версия | Задач | Лицензия | Источник | Получено |',
        '|---|---|---|---|---:|---|---|---|',
    ]
    for item in benchmarks:
        task_count = item.get('task_count')
        count_text = (
            _fmt_int(task_count)
            if item.get('status') == 'available'
            else f'н/д (ожидается {_fmt_int(item.get("expected_task_count"))})'
        )
        lines.append(
            '| '
            + ' | '.join(
                _md_cell(value)
                for value in (
                    item.get('id'),
                    item.get('title'),
                    item.get('status'),
                    item.get('version'),
                    count_text,
                    item.get('license'),
                    _short_source(str(item.get('source_url') or '')),
                    item.get('fetched_at'),
                )
            )
            + ' |'
        )
    blocked = [item for item in benchmarks if item.get('status') != 'available']
    if blocked:
        lines.extend(['', '### Недоступные источники', ''])
        for item in blocked:
            lines.append(f'- **{item.get("id")}** ({item.get("status")}): {item.get("reason") or "причина не указана"}')
    metrics = overall['metrics']
    lines.extend(
        [
            '',
            '## Сводка',
            '',
            f'- Прогонов: **{overall["run_count"]}**, trials: **{overall["trial_count"]}**',
            f'- Passed / Failed / Errors / Skipped: **{metrics["passed"]} / {metrics["failed"]} / {metrics["errors"]} / {metrics["skipped"]}**',
            f'- Pass rate: **{_fmt_pct(metrics["pass_rate"])}**',
            f'- Mean score: **{_fmt_num(metrics["mean_score"])}**',
            f'- Стоимость: **{_fmt_cost(metrics["cost_total_usd"])}**, cost per success: **{_fmt_cost(metrics["cost_per_success_usd"])}**',
            f'- Latency p50 / p95: **{_fmt_num(metrics["latency_ms"]["p50"], 2)} / {_fmt_num(metrics["latency_ms"]["p95"], 2)} ms**',
            '',
            '## Прогоны',
            '',
        ]
    )
    if not runs:
        lines.append('Пока нет импортированных прогонов. `python -m devtools.bench import-run <file.jsonl>`')
    else:
        lines.extend(
            [
                '| Run | Набор | Агент / модель | Trials | Pass | Fail | Err | Skip | Pass rate | Mean score | Cost | p50 / p95 ms |',
                '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
            ]
        )
        for run in runs:
            item = run['metrics']
            lines.append(
                '| '
                + ' | '.join(
                    _md_cell(value)
                    for value in (
                        run['run_id'],
                        run['benchmark_id'],
                        ' / '.join(part for part in (run['agent'], run['model']) if part) or '—',
                        item['total'],
                        item['passed'],
                        item['failed'],
                        item['errors'],
                        item['skipped'],
                        _fmt_pct(item['pass_rate']),
                        _fmt_num(item['mean_score']),
                        _fmt_cost(item['cost_total_usd']),
                        f'{_fmt_num(item["latency_ms"]["p50"], 2)} / {_fmt_num(item["latency_ms"]["p95"], 2)}',
                    )
                )
                + ' |'
            )
        lines.extend(['', '## Категории', ''])
        for run in runs:
            lines.append(f'### {run["run_id"]}')
            lines.append('')
            if not run['by_category']:
                lines.append('Нет категорий.')
                lines.append('')
                continue
            lines.extend(
                [
                    '| Категория | Trials | Pass | Fail | Err | Pass rate | Mean score |',
                    '|---|---:|---:|---:|---:|---:|---:|',
                ]
            )
            for category, item in run['by_category'].items():
                lines.append(
                    f'| {_md_cell(category)} | {item["total"]} | {item["passed"]} | {item["failed"]} | '
                    f'{item["errors"]} | {_fmt_pct(item["pass_rate"])} | {_fmt_num(item["mean_score"])} |'
                )
            lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


_CSS = """
:root { color-scheme: light dark; --bg:#f6f7f9; --card:#fff; --text:#182026; --muted:#5f6b7a;
  --border:#d8dee6; --pass:#16794a; --fail:#b3261e; --warn:#8a5a00; --accent:#2457c5; }
@media (prefers-color-scheme: dark) { :root { --bg:#11151b; --card:#181e27; --text:#e8edf3;
  --muted:#9aa7b6; --border:#2b3542; --pass:#5fd39a; --fail:#ff8a80; --warn:#f0c36d; --accent:#8ab4ff; } }
* { box-sizing: border-box; }
body { margin:0; padding:24px; background:var(--bg); color:var(--text);
  font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; line-height:1.45; }
main { max-width: 1240px; margin: 0 auto; }
h1 { margin: 0 0 6px; font-size: 28px; }
h2 { margin: 30px 0 12px; font-size: 20px; }
h3 { margin: 18px 0 8px; font-size: 16px; }
a { color: var(--accent); }
.lead { color: var(--muted); margin: 0 0 18px; }
.cards { display:grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap:12px; }
.card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }
.card .label { color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.04em; }
.card .value { font-size:24px; font-weight:650; margin-top:4px; }
.panel { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin-top:12px; overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); vertical-align:top; }
th { color:var(--muted); font-weight:600; white-space:nowrap; }
td.num, th.num { text-align:right; font-variant-numeric: tabular-nums; }
.badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; font-weight:600;
  border:1px solid currentColor; white-space:nowrap; }
.badge.available, .badge.passed { color:var(--pass); }
.badge.blocked, .badge.failed, .badge.error { color:var(--fail); }
.badge.skipped, .badge.recorded { color:var(--muted); }
.badge.available { color:var(--pass); }
.bar { height:8px; background:var(--border); border-radius:999px; overflow:hidden; min-width:80px; }
.bar > span { display:block; height:100%; background:var(--accent); }
code { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; }
details { margin-top:12px; }
summary { cursor:pointer; font-weight:600; }
.note { color:var(--muted); font-size:12px; margin-top:10px; }
.empty { color:var(--muted); }
"""


def _esc(value: Any) -> str:
    return html.escape('—' if value is None else str(value), quote=True)


def _badge(status: Any) -> str:
    raw = str(status or 'unknown')
    safe = html.escape(raw, quote=True)
    return f'<span class="badge {safe}">{safe}</span>'


def _pct_cell(value: Any) -> str:
    if not isinstance(value, (int, float)):
        return '—'
    width = max(0.0, min(100.0, float(value) * 100.0))
    return f'<div class="bar" aria-label="{_esc(_fmt_pct(value))}"><span style="width:{width:.1f}%"></span></div><div>{_esc(_fmt_pct(value))}</div>'


def _render_run_panel(run: dict[str, Any]) -> str:
    item = run['metrics']
    agent_model = ' / '.join(part for part in (run['agent'], run['model']) if part) or '—'
    category_rows = []
    for category, stats in run['by_category'].items():
        category_rows.append(
            '<tr>'
            f'<td>{_esc(category)}</td>'
            f'<td class="num">{stats["total"]}</td>'
            f'<td class="num">{stats["passed"]}</td>'
            f'<td class="num">{stats["failed"]}</td>'
            f'<td class="num">{stats["errors"]}</td>'
            f'<td>{_pct_cell(stats["pass_rate"])}</td>'
            f'<td class="num">{_esc(_fmt_num(stats["mean_score"]))}</td>'
            '</tr>'
        )
    category_html = (
        '<table><thead><tr><th>Категория</th><th class="num">Trials</th><th class="num">Pass</th>'
        '<th class="num">Fail</th><th class="num">Err</th><th>Pass rate</th><th class="num">Mean score</th></tr></thead>'
        f'<tbody>{"".join(category_rows)}</tbody></table>'
        if category_rows
        else '<p class="empty">Нет категорий.</p>'
    )
    return (
        '<div class="panel">'
        f'<h3><code>{_esc(run["run_id"])}</code> {_badge(run["status"])}</h3>'
        f'<p class="lead">{_esc(run["name"])} · {_esc(run["benchmark_id"])} {_esc(run["benchmark_version"])} · {_esc(agent_model)} · '
        f'создан {_esc(run["created_at"])}</p>'
        '<div class="cards">'
        f'<div class="card"><div class="label">Trials</div><div class="value">{item["total"]}</div></div>'
        f'<div class="card"><div class="label">Passed / Failed</div><div class="value">{item["passed"]} / {item["failed"]}</div></div>'
        f'<div class="card"><div class="label">Errors / Skipped</div><div class="value">{item["errors"]} / {item["skipped"]}</div></div>'
        f'<div class="card"><div class="label">Pass rate</div><div class="value">{_esc(_fmt_pct(item["pass_rate"]))}</div></div>'
        f'<div class="card"><div class="label">Mean score</div><div class="value">{_esc(_fmt_num(item["mean_score"]))}</div></div>'
        f'<div class="card"><div class="label">Cost</div><div class="value">{_esc(_fmt_cost(item["cost_total_usd"]))}</div></div>'
        '</div>'
        '<details open><summary>Категории</summary>'
        f'{category_html}'
        '</details>'
        '</div>'
    )


def _render_trials_section(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return ''
    blocks: list[str] = []
    for run in runs:
        trials = run.get('_trials') or []
        rows: list[str] = []
        for trial in trials:
            score = trial.get('score')
            latency = trial.get('latency_ms')
            cost = trial.get('cost_usd')
            rows.append(
                '<tr>'
                f'<td><code>{_esc(trial.get("task_id"))}</code></td>'
                f'<td>{_esc(trial.get("category") or "—")}</td>'
                f'<td>{_badge(trial.get("status"))}</td>'
                f'<td class="num">{_esc(_fmt_num(score) if isinstance(score, (int, float)) else "—")}</td>'
                f'<td class="num">{_esc("—" if not isinstance(latency, (int, float)) else f"{latency:.1f}")}</td>'
                f'<td class="num">{_esc(_fmt_cost(cost))}</td>'
                f'<td>{_esc((trial.get("error") or "—")[:200])}</td>'
                '</tr>'
            )
        body = ''.join(rows) if rows else '<tr><td colspan="7" class="empty">Нет trials.</td></tr>'
        blocks.append(
            f'<details><summary>Trials: <code>{_esc(run["run_id"])}</code> ({len(trials)})</summary>'
            '<div class="panel"><table><thead><tr><th>Task</th><th>Category</th><th>Status</th>'
            '<th class="num">Score</th><th class="num">Latency ms</th><th class="num">Cost</th><th>Error</th></tr></thead>'
            f'<tbody>{body}</tbody></table></div></details>'
        )
    return ''.join(blocks)


def _render_html(statistics: dict[str, Any], runs: list[dict[str, Any]]) -> str:
    benchmarks: list[dict[str, Any]] = statistics['benchmarks']
    overall = statistics['overall']
    metrics = overall['metrics']
    benchmark_rows: list[str] = []
    for item in benchmarks:
        is_available = item.get('status') == 'available'
        count = (
            _fmt_int(item.get('task_count'))
            if is_available
            else f'н/д (ожидается {_fmt_int(item.get("expected_task_count"))})'
        )
        reason = item.get('reason') if not is_available else ''
        benchmark_rows.append(
            '<tr>'
            f'<td><code>{_esc(item.get("id"))}</code><br>{_esc(item.get("title"))}</td>'
            f'<td>{_badge(item.get("status"))}</td>'
            f'<td><code>{_esc(item.get("version"))}</code></td>'
            f'<td class="num">{_esc(count)}</td>'
            f'<td>{_esc(item.get("license"))}</td>'
            f'<td><code>{_esc(_short_source(str(item.get("source_url") or "")))}</code></td>'
            f'<td>{_esc(item.get("fetched_at"))}</td>'
            '</tr>' + (f'<tr><td colspan="7" class="note">Причина: {_esc(reason)}</td></tr>' if reason else '')
        )
    if not benchmark_rows:
        benchmark_rows.append(
            '<tr><td colspan="7" class="empty">Наборы ещё не скачаны: выполните python -m devtools.bench pull.</td></tr>'
        )

    run_rows: list[str] = []
    for run in runs:
        item = run['metrics']
        agent_model = ' / '.join(part for part in (run['agent'], run['model']) if part) or '—'
        run_rows.append(
            '<tr>'
            f'<td><code>{_esc(run["run_id"])}</code><br>{_esc(run["name"])}</td>'
            f'<td>{_esc(run["benchmark_id"])}</td>'
            f'<td>{_esc(agent_model)}</td>'
            f'<td class="num">{item["total"]}</td>'
            f'<td class="num">{item["passed"]}</td>'
            f'<td class="num">{item["failed"]}</td>'
            f'<td class="num">{item["errors"]}</td>'
            f'<td class="num">{item["skipped"]}</td>'
            f'<td>{_pct_cell(item["pass_rate"])}</td>'
            f'<td class="num">{_esc(_fmt_num(item["mean_score"]))}</td>'
            f'<td class="num">{_esc(_fmt_cost(item["cost_total_usd"]))}</td>'
            f'<td class="num">{_esc(_fmt_num(item["latency_ms"]["p50"], 2))} / {_esc(_fmt_num(item["latency_ms"]["p95"], 2))}</td>'
            '</tr>'
        )
    if not run_rows:
        run_rows.append(
            '<tr><td colspan="12" class="empty">Прогонов пока нет. Импорт: python -m devtools.bench import-run &lt;file.jsonl&gt;.</td></tr>'
        )
    panels = ''.join(_render_run_panel(run) for run in runs) or '<p class="panel empty">Прогонов пока нет.</p>'
    trials_section = _render_trials_section(runs)
    return (
        '<!doctype html>\n<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Sisyphus bench — локальный отчёт</title>'
        f'<style>{_CSS}</style></head><body><main>'
        '<h1>Sisyphus bench</h1>'
        f'<p class="lead">Локальный dev-UI и отчёт. Сформирован {_esc(statistics["generated_at"])}; '
        f'хранилище <code>{_esc(statistics["home"])}</code>. Файл не содержит внешних ресурсов и ничего не отправляет.</p>'
        '<section class="cards" aria-label="Сводка">'
        f'<div class="card"><div class="label">Наборов доступно</div><div class="value">{sum(1 for item in benchmarks if item.get("status") == "available")} / {len(benchmarks)}</div></div>'
        f'<div class="card"><div class="label">Прогонов</div><div class="value">{overall["run_count"]}</div></div>'
        f'<div class="card"><div class="label">Trials</div><div class="value">{overall["trial_count"]}</div></div>'
        f'<div class="card"><div class="label">Pass rate</div><div class="value">{_esc(_fmt_pct(metrics["pass_rate"]))}</div></div>'
        f'<div class="card"><div class="label">Mean score</div><div class="value">{_esc(_fmt_num(metrics["mean_score"]))}</div></div>'
        f'<div class="card"><div class="label">Cost</div><div class="value">{_esc(_fmt_cost(metrics["cost_total_usd"]))}</div></div>'
        '</section>'
        '<h2>Наборы</h2>'
        '<div class="panel"><table><thead><tr><th>Набор</th><th>Статус</th><th>Версия</th><th class="num">Задач</th>'
        '<th>Лицензия</th><th>Источник</th><th>Получено</th></tr></thead><tbody>'
        + ''.join(benchmark_rows)
        + '</tbody></table></div>'
        '<h2>Прогоны</h2>'
        '<div class="panel"><table><thead><tr><th>Run</th><th>Набор</th><th>Агент / модель</th><th class="num">Trials</th>'
        '<th class="num">Pass</th><th class="num">Fail</th><th class="num">Err</th><th class="num">Skip</th>'
        '<th>Pass rate</th><th class="num">Mean score</th><th class="num">Cost</th><th class="num">p50 / p95 ms</th></tr></thead><tbody>'
        + ''.join(run_rows)
        + '</tbody></table></div>'
        '<h2>Детали прогонов</h2>'
        + panels
        + '<h2>Trials</h2>'
        + (trials_section or '<p class="panel empty">Нет trials.</p>')
        + '<p class="note">Обновить: <code>python -m devtools.bench report</code>. Данные и отчёт остаются в локальной untracked-папке.</p>'
        '</main></body></html>\n'
    )


def build_report(paths: BenchPaths, *, now: datetime | None = None) -> ReportArtifacts:
    """Пересобрать `statistics.json`, `report.md` и `index.html` из `.bench`."""
    paths.ensure()
    manifests = write_catalog(paths)
    records = load_runs(paths)
    run_stats: list[dict[str, Any]] = []
    ui_runs: list[dict[str, Any]] = []
    for record in records:
        summary = summarize_run(record)
        run_stats.append(summary)
        ui_runs.append({**summary, '_trials': list(record.trials)})
    statistics: dict[str, Any] = {
        'schema_version': 1,
        'generated_at': _iso_now(now),
        'home': str(paths.home),
        'benchmarks': manifests,
        'runs': run_stats,
        'overall': overall_summary(records),
    }
    stats_path = paths.reports / 'statistics.json'
    md_path = paths.reports / 'report.md'
    ui_path = paths.reports / 'index.html'
    atomic_write_json(stats_path, statistics)
    atomic_write_text(md_path, _render_markdown(statistics))
    atomic_write_text(ui_path, _render_html(statistics, ui_runs))
    return ReportArtifacts(statistics=str(stats_path), markdown=str(md_path), ui=str(ui_path))

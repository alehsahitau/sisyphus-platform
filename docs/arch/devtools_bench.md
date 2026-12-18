# devtools/bench — локальный benchmark-контур

Пакет `devtools/bench` — dev-инструмент вне `src/` и production-зависимостей.
Все данные, отчёты, статистика и dev-UI живут в untracked-каталоге `.bench/`
(переопределяется `--home`), не коммитятся и не отправляются наружу. Внешний
трафик возникает только при явных действиях: `pull` (загрузка наборов),
`phoenix-datasets`/`phoenix-experiments`/`phoenix-import` (REST в Phoenix),
`phoenix-sync` (OTLP-спаны), `run` (выбранный native runner) и чат аналитика
(LLM-провайдер стенда).

## Команды

- `python -m devtools.bench pull [--only gaia2,pinchbench,tau2,hermes_bench] [--force]`
  — скачивает наборы в `.bench/datasets/<id>/payload/` и пишет manifest с
  версией/лицензией/checksum; повторный pull без `--force` не ходит в сеть.
- `python -m devtools.bench catalog` — печатает манифесты локальных наборов.
- `python -m devtools.bench import-run FILE [--benchmark ... --name ... --agent ... --model ... --harness ...]`
  — импортирует JSON `{trials: [...]}` или JSONL в `.bench/runs/<run_id>/`.
- `python -m devtools.bench report` (алиас `ui`) — пересобирает
  `.bench/reports/statistics.json`, `report.md` и `index.html`.
- `python -m devtools.bench phoenix-sync [--run RUN_ID ...]` — опционально
  отправляет выбранные прогоны в Phoenix через штатный `setup_tracing()`
  (endpoint/TLS/auth/маскирование из `PHOENIX_*`), пишет итог в
  `.bench/reports/phoenix-sync.json`. В спаны идут только метрики и id, без
  prompt/output/error-текста; при недоступном коллекторе статус `skipped`.
- `python -m devtools.bench run <gaia2|pinchbench|tau2> [--command WRAPPER ...]`
  — запускает native-адаптер и сохраняет `.bench/runs/<run_id>/`.
- `python -m devtools.bench phoenix-datasets [--only ...]` — перегружает
  `.bench/datasets` в Phoenix datasets `bench/<id>` (idempotent create/update).
- `python -m devtools.bench phoenix-experiments [--run RUN_ID ...]` — пересобирает
  Phoenix experiments/runs/оценки из локальных прогонов.
- `python -m devtools.bench phoenix-import` — datasets + experiments одним запуском.
- Makefile: `bench-pull`, `bench-report`, `bench-ui`, `bench-dev-ui`,
  `bench-phoenix-sync`, `bench-phoenix-datasets`, `bench-phoenix-experiments`,
  `bench-phoenix-import`.

## Наборы

| ID | Источник | Версия | Примечание |
|---|---|---|---|
| `gaia2` | Hugging Face `meta-agents-research-environments/gaia2-cli` | commit `240ac47b…` | 5 configs × 160 = 800 сценариев; сырые parquet (~495 MB), CC BY 4.0 |
| `pinchbench` | GitHub `pinchbench/skill` | tag `v2.0.0` | tasks/manifest + task_*.md; фактическое число задач из manifest — 147, MIT |
| `tau2` | GitHub `sierra-research/tau2-bench` | tag `v2.0.0` | `data/tau2/{domains,benchmarks,user_simulator,judge_catalog,task_subsets}`; results/voice/переводы не тянутся, MIT |
| `hermes_bench` | Nous Research Hermes Bench | `official-2026-10` | **blocked**: официальный набор 150 задач не опубликован; публичный `riceharvest/hermesbench` — другой набор и не подменяет его |

## Формат trial и статистика

Trial: `task_id`, `status` (`passed|failed|error|skipped`), `passed`, `score`
(0..1), `category`, `latency_ms`, `cost_usd`, `error`, `trace_id`, `metadata`.
Отчёт считает `total/completed/passed/failed/errors/skipped`, pass rate с
Wilson 95% CI, mean score, cost/cost per success, p50/p95 latency и разрез по
категориям. `index.html` — самодостаточный файл без `<script>`, внешних
ресурсов и сетевых запросов; его можно открыть напрямую из `.bench/reports/`.

## Native runner-адаптеры

Команда `python -m devtools.bench run <gaia2|pinchbench|tau2> ...` вызывает
официальный CLI набора (`gaia2-runner`, `scripts/run.sh` PinchBench, `tau2 run`)
либо wrapper из `--command` / поля UI. Обязательный контракт wrapper-а:
получить путь в `BENCH_OUTPUT_JSONL` (или плейсхолдер `{output}`) и записать
туда канонический JSONL trials (`task_id/status/score/category/...`). Если
официальный рантайм не установлен/не найден, создаётся честный `status=error`
run с подсказкой — без synthetic-подмены. `phoenix-import` перегружает
`.bench/datasets` в Phoenix datasets (`bench/<id>`, стабильные example_ids,
create/update) и пересобирает experiments для локальных runs: runs +
CODE-оценки `benchmark_score`/`benchmark_pass`; task_id сопоставляется с
dataset-примерами, несопоставленные попадают в `unmatched_tasks`.

## Dev-UI и чат аналитика

`make bench-dev-ui` запускает отдельное локальное Reflex-приложение
(`devtools/bench/ui`, http://localhost:8914): выбирает benchmark dataset из
Phoenix (fallback — локальные `.bench/datasets`), запускает native-адаптер
(опционально с wrapper-командой и моделью), показывает метрики, категории и
trials выбранного прогона. Встроенный чат (`BenchDevState`) отвечает по
локальному контексту выбранного run через `get_chat_model()`; по запросу
визуализации (`Визуализировать HTML` или ключевые слова) модель возвращает
самодостаточный HTML, который очищается `sanitize_bench_html` (без script/
iframe/событий/внешних URL, CSP `default-src 'none'`) и рендерится в
`sandbox=''` iframe. UI — dev-инструмент, не продуктовый экран.

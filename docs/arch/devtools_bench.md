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
  `.bench/reports/phoenix-sync.json`. В production-профиле в спаны идут только
  метрики и id; в локальном dev-профиле (`capture_content=true`) добавляются
  prompt/output/error/metadata trial для отладки. При недоступном коллекторе
  статус `skipped`.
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
| `pinchbench` | GitHub `pinchbench/skill` | tag `v2.0.0` | tasks/manifest + task_*.md + `assets/` fixtures; фактическое число задач из manifest — 147, MIT |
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
туда канонический JSONL trials (`task_id/status/score/category/...`).
Native-адаптер запускает `--command` wrapper из workspace задачи, а не из корня
репозитория, поэтому wrapper обязан до первого `load()` конфигурации выставить
`APP_CONFIG_DIR` на корень репозитория (или передать абсолютные пути к
конфигам); иначе `HarnessConfig`/`LLMConfig` не найдутся. Если официальный
рантайм не установлен/не найден, создаётся честный `status=error` run с
подсказкой — без synthetic-подмены. `phoenix-import` перегружает
`.bench/datasets` в Phoenix datasets (`bench/<id>`, стабильные example_ids,
create/update) и пересобирает experiments для локальных runs: runs +
CODE-оценки `benchmark_score`/`benchmark_pass`; task_id сопоставляется с
dataset-примерами, несопоставленные попадают в `unmatched_tasks`.

## Dev-UI и чат аналитика

`make bench-dev-ui` запускает отдельное локальное Reflex-приложение
(`devtools/bench/ui`, production-сборка на одном порту http://localhost:8914):
выбирает benchmark dataset из Phoenix (fallback — локальные `.bench/datasets`),
запускает native-адаптер (опционально с wrapper-командой и моделью), показывает
метрики, категории и trials выбранного прогона. Встроенный чат (`BenchDevState`)
отвечает по локальному контексту выбранного run через `get_chat_model()`;
провайдер/модель аналитика по умолчанию задаёт `LLM_DEFAULT_PROVIDER`, а для
локального smoke без смены профиля стенда можно задать
`BENCH_ANALYST_PROVIDER`/`BENCH_ANALYST_MODEL` (например, `server` и
`deepseek-v4.1-flash`). По запросу визуализации (`Визуализировать HTML` или
ключевые слова) модель возвращает самодостаточный HTML, который очищается
`sanitize_bench_html` (без script/iframe/событий/внешних URL, CSP
`default-src 'none'`) и рендерится в `sandbox=''` iframe. UI — dev-инструмент,
не продуктовый экран.

Для PinchBench есть reusable wrapper
`devtools/bench/wrappers/pinchbench_agent.py` v2. Он собирает агента через
`build_agent`/`AgentSpec` с middleware продукта (бюджеты, retry/loop guard,
контекстное окно и HITL-политика), пишет канонический JSONL trials и
`task-details/<task>.json`, а в metadata trial добавляет `wrapper_version`,
`workspace_mode`, `grading_type`, `tool_calls`/`tool_call_count`/`tool_error_count`,
`input_tokens`/`output_tokens`/`total_tokens`/`request_count`, `breakdown`,
`judge_model` и необязательный `cost_usd`.

- Режимы `--workspace-mode auto|local|sandbox`: `local` использует
  `FilesystemBackend` поверх host-workspace; `sandbox` поднимает изолированный
  sandbox, загружает в него fixtures из `assets/`, benchmark-only CLI-шимы
  `gws`/`gh` (`.bench_bin` + `.profile` с PATH) и подключает `code_worker`
  (с `run_playwright`), `data_analyst`, `doc_analyst` и `integration_worker`
  (data/doc-инструменты только своим аналитикам), после ответа материализует
  файлы обратно для официального grader (служебные `.bench_bin/.bench_state/.profile`
  не синхронизируются) и удаляет workspace; `auto` выбирает sandbox только при
  включённом `SANDBOX_ENABLED`, иначе local; недоступный провайдер в
  sandbox-режиме даёт error-trials с причиной.
- Multi-session задачи (`frontmatter.sessions`, `new_session: true`) выполняются
  последовательно в общем workspace; новая сессия получает отдельный
  `thread_id`, история сообщений агрегируется без дублей.
- Для `gws`/`gh` задач основной агент выполняет CLI-команды через `execute`:
  automated-проверки PinchBench читают transcript родителя, а вызовы инструментов
  внутри субагента в него не попадают; `integration_worker` остаётся для
  планирования/сводки.
- Benchmark-агент получает generic `web_search` и `fetch_page` (если поиск/HTTP
  доступны в конфиге): `web_search` идёт через общий `WebSearchService`,
  `fetch_page` — через SSRF-safe `HttpPublicWeb`/`RenderedPublicWeb` с
  браузерным fallback; оба возвращают `untrusted_data` и работают в процессе
  wrapper-а, а не в sandbox с `network=none`.
- Таймауты: `--timeout-multiplier` масштабирует `task.timeout_seconds`, явный
  `--task-timeout-sec` переопределяет его; превышение даёт `status=error`.
  Бюджеты `--model-call-limit`, `--tool-call-limit`, `--max-total-tokens`,
  `--max-wall-clock-sec` передаются в capabilities агента. Провайдер/модель
  берутся из `--provider`/`--model` или `BENCH_PROVIDER`/`BENCH_MODEL`.
- `automated`, `hybrid` и `llm_judge` оцениваются официальным
  `lib_grading.grade_task`; для `hybrid`/`llm_judge` вызов судьи заменяется на
  Sisyphus-модель (`--judge-provider`/`--judge-model` или основной
  provider/model). Ответ судьи парсится официальным grader-ом; ошибка судьи
  или нераспарсенный ответ дают `status=error`, а не `passed`, и попадают в
  `error`/`notes`.
- Transcript содержит блоки `toolCall` в assistant-сообщениях и роль
  `toolResult` для результатов инструментов — это формат, который ожидают
  automated-проверки и LLM-судья PinchBench. Недоступный sandbox, отсутствующий
  fixture или сбой задачи фиксируются отдельным error-trial с причиной.
- Необязательная цена задаётся `--price-input-per-1m`/`--price-output-per-1m`;
  без явных цен wrapper пытается взять pricing из `LLMConfig`.

### GAIA2 и tau2 локальные адаптеры

Для разработки без официальных runtime-ов добавлены wrapper-ы
`devtools/bench/wrappers/gaia2_agent.py` и `tau2_agent.py`:

- GAIA2: `gaia2_env.py` поднимает in-process `Gaia2Environment` с приложениями
  сценария (`AgentUserInterface`, `Files`, `Contacts`, `InternalContacts`,
  `Messages`, `Chats`, `Emails`, `Calendar`, `RentAFlat`, `City`, `Cabs`,
  `Shopping`) и generic-инструментами `gaia2_list_apps`/`gaia2_read_app`/
  `gaia2_act`/`gaia2_current_time`; оценка локальная по `OracleEvent`
  (финальный ответ + ожидаемые действия). Parquet-сценарии читаются при
  установленном `pyarrow`; для проверки без него поддерживается
  `--scenario-file`/`GAIA2_SCENARIO_FILE` с JSON. Официальный лидерборд
  по-прежнему считается `gaia2-runner`/evaluator-ом.
- tau2: `tau2_env.py` читает `policy.md`, `db.json`, `documents/` и `tasks.json`
  домена (`--domain`/`BENCH_TAU2_DOMAIN`), даёт инструменты `tau2_policy`,
  `tau2_list_collections`, `tau2_db_query`, `tau2_documents_search`,
  `tau2_action` и ведёт диалог через `Tau2UserSimulator`; локальная оценка
  сверяет `action_log` и финальный ответ с `evaluation_criteria.actions` и
  `communicate_info`. Официальный reward остаётся за `tau2` CLI.
- Оба wrapper-а пишут канонический JSONL trials и `task-details/<task_id>.json`
  и запускаются через `python -m devtools.bench run ... --command "<python>
  .../gaia2_agent.py"` (или `tau2_agent.py --domain ...`).

# Changelog

Формат: записи о синках с живым Sisyphus и заметные изменения базы.
Источник провенанса — [ADR-0001](docs/adr/0001-engine-extraction.md).

## 2026-12-11 — Genesis: вынос движка из Sisyphus

- База извлечена из `sisyphus@7db502093a25795eb3624a88c068d569ffa04711`
  (механизм fork-and-strip; см. ADR-0001).
- Продуктовый агент — нейтральный `assistant` (todo_list + think + memory +
  search, read-only ФС) + read-only `support_assistant`; namespace промптов
  `platform.*`; карьерные спеки/промпты/скиллы удалены, один скилл
  `structured-plan`.
- Карьерные домены удалены целиком (CV/резюме-варианты, вакансии, требования,
  опыт/episodes/skill-evidence, профиль-контакты, ATS/consistency, ingestion):
  application/domain/infrastructure/bootstrap + миграции
  `030/070/100/120/130/181/212/220` + каталог БД (50 → 37 таблиц).
- Переименования контракта: `vacancy_snapshot_id` → `context_ref`;
  `allow_cv_egress` → `allow_data_egress`; `career_tools` (поле контейнера) →
  `product_tools`; `RuntimeStatus.cv_backend` → `storage_backend`;
  `TOOL_CRITICALITY` переехал в `src/bootstrap/tools/tool_catalog.py`;
  таксономия памяти `career.*`/`job_search.*` → `task.*`/`communication.*`;
  `OnboardingStatus` упрощён до `registered/onboarded/skipped`.
- Ре-хоумы движковых механик из карьерных пакетов: HITL-бюджет
  (`resume_budget`) → `src/application/runs/budget.py`;
  `FetchedDocument`/`PublicWebPort`/SSRF-поиск → `src/application/search/*`;
  инструмент `fetch_public_document` → `src/bootstrap/tools/search_tools.py`.
- UI: экраны резюме/вакансий/профиля/концепций удалены; навигация 6 секций
  (хоткеи Alt+1,3,4,6,7,8); i18n-каталоги прунеды (−380 ключей) с сохранением
  паритета ru/en.
- Зависимости: удалены `pypdf`, `reportlab`, `pyasn1` (карьерные потребители
  исчезли); UI-образ больше не тянет Chromium.
- Зависимости, принятый риск (2026-12-12): `orjson 3.13.0` — транзитивная
  зависимость `langgraph-checkpoint-postgres`; патченного релиза не
  существует (адвайзори 2026-12-10, CVE-2026-111182/111186). Векторы
  требуют попадания атакующих JSON-байтов в процесс; здесь orjson
  обрабатывает только самописанные чекпоинты из собственной БД. Внесено в
  принятые риски аудита (`devtools/audit/osv.py`); пересмотр при выходе
  фикса upstream.
- Первый пуш базы: история публичного репозитория начинается с этого
  состояния (см. ADR-0001, п.6).

## 2026-12-18 — Синк с Sisyphus `e8f381b` (96 коммитов)

- Движок синхронизирован с `sisyphus@e8f381bb3eacd7a425edef854ad176d23df6bc20`
  (база выноса `7db5020`); прикладные карьерные домены, их UI/тесты/доки/скиллы
  не переносились. Платформенные переименования сохранены: `context_ref`,
  `allow_data_egress`, `product_tools`, `storage_backend`, таксономия памяти
  `task.*`/`communication.*`, namespace промптов `platform.*`, агенты
  `assistant`/`support_assistant` (+ системный `research_assistant`).
- Backend/runtime: API `/api/v1` (view-модели, write-ядро, Bearer-auth, CLI-токены
  и миграция `250_api_tokens`), фоновые исследования (`270_research_tasks`,
  системный `research_assistant`, UI-секция `research`), screening v1,
  context editing/critical rubric/tool search/skill disclosure, закрытые реестры
  кодов ошибок и локализация, HITL-квитанция `approval.resolved`, security/
  durability/perf-фиксы, `run_trace_id` (`260_run_trace_id`), graceful
  degradation entrypoints, sandbox-workspace (`src/infrastructure/sandbox`) и
  bench-контур (`devtools/bench`), coverage floors.
- UI: J1–J9 (след делегаций и шагов, markdown-карточка субагента, стриминг
  рассуждений, HITL-квитанция, вкладка плана todos в инспекторе, welcome с
  выбором агента из `DEFAULT_PRODUCT_SPECS`, поповер «Контекст» на подтверждённых
  целях через `context_ref`), live-sync web-клиента, секция `research`,
  CLI-токены в настройках; welcome visual-эталоны пересняты.
- Фреймворки (факт из `uv.lock`): Reflex `0.12.0`, deepagents `0.7.53`,
  langchain `1.7.0`, langchain-core `1.9.5`, langchain-openai `1.8.10`,
  langchain-anthropic `1.9.1`, langgraph `1.3.4`,
  langgraph-checkpoint-postgres `3.3.0`, openinference-instrumentation `0.1.86`,
  openinference-instrumentation-langchain `0.1.94`, `starlette` прямой
  зависимостью; добавлены `typings/`-тени, `REFLEX_SECRET_KEY`, обновлён
  `ty-baseline.json`.
- HR-аудит: код, комментарии, i18n, промпты, тесты, скрипты, конфиги и
  документация очищены от остатков карьерного домена и удалённых сущностей
  (`watch.*`/подписки, экспорт документов, legacy-метод Store и т.п.).
  Исторический провенанс остаётся только в ADR-0001 и genesis-записи выше.
- Skills: удалены `personal-agent`, `personal-orchestrator`, `ub-mode`,
  `context-tree-design`, `skill-engineer`; утилиты валидации перенесены в
  `.skills/tools/`; обновлены `AGENTS.md`, `context-map`, README и lock (21 skill).

## 2026-12-18 — Догон Sisyphus `e8f381b..977243c` (7 коммитов)

- Движок синхронизирован с `sisyphus@977243c9bcfee548619848d312014c7d05eb402a`
  (7 коммитов после `e8f381b`); прикладные домены источника, не входящие в
  платформу, не переносились, платформенные переименования сохранены.
- Sandbox-воркеры: декларативные `code_worker`, `data_analyst`, `doc_analyst`
  и benchmark-only `integration_worker` (`src/agent_core/registry/workers.py`,
  промпты `prompts/system/subagents/workers/*.md`), подключение к продуктовым
  спекам при активном sandbox (`build_agent_stack` → `sandbox_workers.py`),
  проброс `AgentCapabilities.allow_shell_execute` в `AgentToolPolicyMiddleware`
  субагента; typed-tools `run_playwright`, `inspect_dataset`/`query_dataset`/
  `render_chart`/`export_table`, `extract_document_text`/`search_document` с
  base64-runner и path guard (`sandbox_runner.py`), provenance
  `untrusted_data`; критичность/HITL-исключения в `tool_catalog.py`.
- Веб и benchmark-контур: фабрика `web_access.py` (поиск и SSRF-safe чтение
  страниц), generic `web_search`/`fetch_page` (`web_tools.py`), алиасы имени
  поискового инструмента, PinchBench wrapper v2, адаптеры/окружения GAIA2 и
  tau2, CLI-шимы `gws`/`gh`, dev-UI на одном порту; sandbox-образ получил
  Chromium/Node/Git и data/doc-пакеты.
- Документация (`docs/arch`) и тесты обновлены;
  `tests/unit/infrastructure/test_tracing_local_content.py` проверяет
  локальный профиль Phoenix.

# План и рабочий контекст

> Единственный источник открытых задач, долгов, тестового контура, операционных
> заметок и ручных чек-листов. История решений и закрытые аудиты — в git; здесь
> только то, что нужно для следующей работы.

## Текущее состояние

Работает: durable run-core (worker, lease/heartbeat, журнал событий, отмена,
resume после HITL), память v1, пользовательские MCP-коннекторы, workspace
(«Сегодня», чат, история, цели, исследования, память, подключения, настройки),
цели, уведомления, веб-поиск и голосовой ввод. Прикладные домены исходного
продукта, не входящие в платформу, удалены при выносе движка —
[ADR-0001](../adr/0001-engine-extraction.md); остатки их документации удалены
вместе с кодом.

Контракты и инварианты подсистем — `docs/arch/` (маршруты — `docs/README.md`);
состав гейтов и команды — `AGENTS.md` §1 и `Makefile`; ниже — только открытые
задачи, решения и операционные заметки. Индекс срезов аудита качества 2026-12
и remediation-статусов — [audit/README](../audit/README.md), статус трёх волн
исправлений — [quality_remediation](../audit/2026_12_quality_remediation.md)
(технические кандидаты исчерпаны, открыты только owner-решения — разделы 7/9
срезов). Глобальный аудит 2026-11 и его статус — в git (срез закрыт).
Операционно: `agent-doctor` предупреждает об устаревшем git-индексе
(`git:index`, `warn`) — перед коммитом разряди
`git diff --cached HEAD --ignore-space-at-eol` до пустоты.

Python 3.14.10: runtime, Docker и CI переключены (2026-12-05), 3.12 остаётся
контрольной веткой в CI. Cutover (`requires-python >=3.14,<3.15`, mypy/ruff
3.14) — после cross-version checkpoint/rollback и canary; отчёт —
[python314_migration](../audit/2026_12_python314_migration.md). Ruff расширен
на `RSE/ISC/PTH/G`; `ty 1.2.0` добавлен как non-blocking core-check с baseline
50 диагностик.

## Открытые задачи

### P1 — надёжность агента

- **Read goal-predicate.** `completed` ставится, даже если запрошенные данные не
  найдены. Проверять артефакт/состояние среды перед финалом; при провале —
  `degraded` или повтор в бюджете.
- **Reconcile `unknown_outcome`.** Неизвестный статус write-операции сверять с
  `app.operations` до повтора; повторная мутация запрещена до подтверждения.
- **Prompt management + LLM-eval.** Подключить версию шаблона в спан, затем
  ручной/полуавтоматический прогон success/partial, violations, tokens, cost.
- **Default-FAIL проверка результата.** Критерий считается выполненным только
  при предъявленном основании: артефакт, цитата, состояние среды. До этого —
  `false`, а не «модель сказала, что готово». Сейчас частично закрыто
  ревьюером и evidence-цитатами в подтверждаемых инструментах, но механики нет.

### P1 — итоги аудита качества 2026-12 (волны 1–3 закрыты, сверка 2026-12-15)

Срезы и remediation-статусы — [audit/README](../audit/README.md), статусы
исправлений с regression-доказательствами —
[quality_remediation](../audit/2026_12_quality_remediation.md). Закрыто в
волне 1 (коммиты `01602a8`, `629b282`, `aadf08f`, `132b013`): journal-окно
write-операций (UoW+savepoint, fault-injection на живой PG); дедуп кандидатов
памяти (`run_id` как `source_segment_id`); инъекция `side_effect_tools`
сохраняется при финальной регистрации спек; `TOOL_CRITICALITY` полон; список
HITL-исключений контрактно закрыт; O1/O2/O3/O4; steer_limit regression.
Волна 2 (2026-12-07, `d9d646e`/`ceac386`/`d024ac7`/`c2b0ed0`) закрыла их
все: batch-чтения HITL/MCP, счётный round-trip `list_claimable`, поля
наблюдаемости (`worker_id`/`attempt` в граничном логе, `tool_name`/`run_id`
в envelope, `user_id` в разделах и INFO входа-выхода), NULL-контракт занятого
advisory-lock, regression окна reconcile — статусы с доказательствами в
[quality_remediation](../audit/2026_12_quality_remediation.md). Волна 3
(2026-12-07, `080362f`/`5695652`) закрыла и их: advisory-ключи 010/030
разведены (030 → 16–19), NULL-контракт един для 010/030/050; `list_claimable`
прикрыт EXPLAIN-стражем поверх round-trip-теста; logout при сбое `resolve`
покрыт тестом (503, cookie не сбрасывается). Технических кандидатов не
осталось; открыты только owner-решения — разделы 7/9 срезов (без решения
владельца не закрываются).

### P1 — остатки remediation мета-аудита

Волны 1–11 закрыты; открытые пункты и триггеры перечислены ниже, полная
история мета-аудита — в git.
In-process паритет A5-1…A5-7/A5-10 закрыт удалением ветки: исполнение только
worker'ом, а без PostgreSQL ход отклоняется fail-closed (тест
`tests/unit/test_run_execution_fallback.py`). Открыто, с триггером:

- **A3-9.** Retention бэкапов (30 дней, `SISYPHUS_BACKUP_RETENTION_DAYS`),
  runbook и исполненный restore drill зафиксированы в
  [deployment](../arch/deployment.md). Drill 2026-12-06 (аудит качества):
  seed 50 → backup → restore → release → replay → проверки — PASS, RTO
  9.46 с; локально обязателен `SISYPHUS_PG_CLIENT_CONTAINER` (WSL-клиент
  новее сервера; формулировка deployment.md уточнена, `132b013` — drill без
  knob падает, а не «шумит»). Осталось: повтор на реальном
  production-объёме/отдельном хосте — DoD релиза.

### P1 — наблюдаемость: остаток ревизии 2 (сверка 2026-12-15)

Два независимых read-only аудита от 2026-11-15 сверены с кодом; закрытые пункты
и снятые предупреждения — в
[observability_remediation](../audit/observability_remediation.md). Здесь только
то, что подтверждено в коде и осталось открытым.

- **O1 — закрыт (`aadf08f`, сверка 2026-12-07).** Ключ
  `chat.degraded.history_write_failed` есть в обеих локалях и в карте причин;
  тест проекции даёт специфичный notice, не `default`; полнота каталога
  защищена контрактом `test_degraded_catalog.py`. Статусы —
  [quality_remediation](../audit/2026_12_quality_remediation.md).
- **O2 — закрыт (`aadf08f`, сверка 2026-12-07).** Store логирует `DEBUG`,
  `INFO` остаётся на use case; `caplog`-тест видит на одно удаление ровно
  одну `INFO`-запись.
- **O3 — закрыт (`aadf08f`, сверка 2026-12-07).** Неизвестный непустой статус
  нормализуется в `failed` + `WARNING` с `run_id` и исходным значением; тест
  проекции подтверждает (статус `paused` рендерится ошибкой, не «готов»).
- **O4 — закрыт (`dadc0c4` + `132b013`, сверка 2026-12-07).** `run.error_code`
  пишется (`stream_helpers.py:213-215,269-284`, вызов `executor.py:941`);
  unit-тест на набор атрибутов — `tests/unit/infrastructure/test_run_span_error.py`.
- **O5 — закрыт (сверка 2026-12-15).** Граничный ERROR падения handler'а в
  `TaskLoop._run` (`src/application/tasks/loop.py`) несёт `task_id`, `task_type`,
  `error_type`, `worker_id` и `attempt` из lease, а для `TaskType.AGENT_RUN` —
  `run_id`; regression —
  `tests/unit/application/test_task_loop.py::test_handler_error_log_carries_worker_attempt_and_run`.
  Владелец и попытка также есть в `run_scope` task/tick-пути и спане.

Закрыто волной 2 ([quality_remediation](../audit/2026_12_quality_remediation.md),
`ceac386`; сверка с кодом 2026-12-15):

- `bootstrap/tools/tool_envelope.py::fail_envelope` добавляет в `extra` лога
  `tool_name` (аргумент или кадр стека) и `run_id` (аргумент или контекст
  исполнения); regression —
  `tests/unit/test_observability_regressions.py::test_tool_envelope_log_carries_tool_name_and_run_id`.
- CAS-отказ `mark_failed` в memory jobs не глотается: `_mark_failed` пишет
  WARNING `memory job не помечен failed: владение потеряно` с `job_id`,
  `user_id`, `error_type=cas_conflict`; regression —
  `tests/unit/test_memory_jobs.py::test_cas_conflict_on_mark_failed_is_logged`.
- Вход/выход пользователя логируются на `INFO` с `user_id` без username/email:
  `src/ui_reflex/auth/routes.py::_authenticate_credentials/_register/_logout`;
  regression — `test_login_info_carries_user_id_without_pii`,
  `test_logout_info_carries_user_id`.

Открыто (подтверждено по коду 2026-12-15):

- **L2-линтер.** `scripts/quality/observability_lint.py` пока не различает
  импортированные алиасы логирующих функций и контрольный поток
  (`CancelledError`/`TimeoutError`/`StopAsyncIteration`), а `contextlib.suppress`
  не выделен в правило; рекомендация владельцу — отдельное изменение линтера и
  его тестов.
- **Поля HITL-логов.** `_interrupt_events` (`src/infrastructure/agent_runtime/executor.py`)
  и `_batch_failure_events` (`.../stream_helpers.py`) не несут `run_id`/`user_id`
  в логе паузы HITL.
- **`user_id`/`action` в логах workspace-разделов — частично.** `history` и
  часть `memory` несут `user_id`; `mcp._apply`/`add_server`, `memory._apply`
  его не добавляют, отдельного `action` в логах нет.
- **CAS-отказ `mark_completed`.** В `memory/jobs.py::_process` результат
  `mark_completed` по-прежнему возвращается без лога (в отличие от
  `_mark_failed`); требуется решение по семантике повтора job.
- **`contextlib.suppress` и дубль reconcile.** `_closing`/`_consume`
  используют подавление без отдельного правила линтера; дубль WARNING
  периодического reconcile при старте больше не пишется — `reconcile_runs`
  логирует восстановление на `DEBUG` (`bootstrap/factories/persistence.py`),
  поэтому пункт закрыт по факту кода (сверка 2026-12-15).

Срез 2026-12: `RunMetrics` получил `queue_wait_ms`/`first_token_ms`/
`tool_calls`/`tool_failures`, worker оборачивает claim/execute в
`run_span_context`. Остаются accept/UI-спаны, checkpoint/finalize метрики и
worker-readiness — статус в [remediation](../audit/observability_remediation.md).

Ревизия 2026-12 ([2026_12_observability_audit](../audit/2026_12_observability_audit.md),
снимок `b006dc0`) добавила к срезу сквозной путь run: нет end-to-end спана
accept→claim→finalize→UI, нет метрик очереди/first-token/checkpoint,
`log_context` не привязан к границам worker/UI/HTTP, readiness не видит worker,
нет клиентской телеметрии. Статус этих пунктов ведётся в самом срезе, пока
владелец не выбран.

### P1 — приёмка arch_audit: исполнение J1–J5 (сверка 2026-11-24, HEAD 2205fbe)

Черновик `.project_docs/arch_audit.md` прошёл трёхстороннюю приёмку (2×
beam-free#max срезами 5–6 и 1–4, deepseek-v4.1-flash#high вычитка, кросс-ревью
оркестратора); выверенная версия — `.project_docs/arch_audit_verified.md`
(локальный файл, вне git). Ядро подтверждено; P2#2 «кэш графов» снят по коду:
ревизия каталога — производный хэш снимка, бамп атомарен в том же UPDATE
(`user_mcp_postgres.py:130-143,239`), на cache hit провайдер ревалидируется.
Закрыто 2026-11-24; критерии исполнены (гейты: `make check` 3149 passed /
coverage 77.65%; db-gate 176 integration по изолированной копии
`sisyphus_test`; ревью beam-free#max по каждому кластеру, у J4 один
revise-цикл; полный гейт поймал и закрыл mypy-ошибку в тесте J1):

- **J1 memory-observability — 46f9354.** `trace_context` вокруг
  `extractor.aextract` (`src/application/memory/jobs.py`): спаны экстракции
  памяти без хешированного `user.id` и привязки к run. Regression-тест
  атрибутов контекста трейсинга исполнен.
- **J2 storage-compensation — e47bbcc.** Компенсирующий best-effort `delete`
  при сбое INSERT после успешного `put` в объектном хранилище; сбой
  компенсации не подменяет исходную ошибку. Unit-тесты с фейковым object
  store исполнены; db-gate прошёл всем остальным контуром.
- **J3 ingest-threading — 988c28d.** `asyncio.to_thread` вокруг
  синхронного extract (документы разбираются вне event loop).
  Unit-тесты: extract вне потока цикла, loop отвечает во время извлечения,
  ошибка доходит из потока.
- **J4 prod-like-ops — 9962a9c.** Единый SQL round-trip снимка журнала
  (`LEFT JOIN LATERAL`), пул ui=8 с overcommit-обоснованием, снятие холостого
  `PHOENIX_*` env с ui, таблица образов `docs/arch/deployment.md`,
  `devtools/audit/perf.py` на новой сигнатуре. Семантика NotFound/Forbidden
  сохранена (unit + integration по живой PG).

По триггерам, не сейчас: deletion ledger во внешний immutable-контур
(multi-node), HA UI
(масштабирование). Single-replica UI — принятое ограничение, а не P0
(`docs/arch/worker_instances.md`, Фаза 4 DB-плана).

### P2 — инфраструктура и качество

- **Production-auth.** Базовая локальная session (`app.users`/`app.sessions`,
  scrypt, opaque HttpOnly-cookie, CSRF-барьер, negative-тесты). Нужен
  OIDC+PKCE/BFF или AuthPlugin и внешний TLS/reverse proxy. Туда же CSP
  (Report-Only → enforce), MFA/passkeys для привилегированных и метрика
  revocation latency.
- **Отключение аккаунта — только CLI.** `python -m src.bootstrap.entrypoints.disable_user
  --user-id <id>` пишет `disabled_at` и отзывает сессии одной транзакцией;
  `SessionAuthService.authenticate`/`resolve` отклоняют выключенного пользователя.
  Административной поверхности в UI нет — это принятое ограничение.
- **Production-инфраструктура.** Образы и prod-like compose готовы; остались
  managed PostgreSQL/PITR, egress-политики и отдельный migrator-кластер —
  см. [deployment](../arch/deployment.md).
- **Публичный `SpanExporter`.** Исправлено: `MaskingSpanExporter` оборачивает
  реальный экспортёр и создаёт новые `ReadableSpan`/`Event`/`Link`/`Status` без
  мутации `_immutable`/`status._description` (`8760350`). Для `BatchSpanProcessor`
  wiring всё ещё использует `_batch_processor._exporter` — публичного setter'а
  в OTel нет.
- **`excluded_tools` без рестарта.** `deepagents` объединяет множества при
  перерегистрации. Исправлено: после merge `excluded_tools` заменяется на новый
  набор (и `excluded_middleware`) по fingerprint, поэтому снятие исключения
  применяется без рестарта; regression-тесты — `test_registered_profile_removes_*`.
  Для уже собранных графов нужен `AgentRegistry.clear_cache()`, для конфига —
  `HarnessConfig.reload()`; автоматического hot-reload нет.
- **Mutation scope / UI coverage.** Baseline измерен, порог не вводится; scope
  ограничен `run_policy.py`. Расширение — отдельное решение.
- **Multi-worker.** Цель beta — 20 одновременных пользователей с несколькими
  задачами у каждого. Один процесс исполняет до
  `SISYPHUS_WORKER_MAX_CONCURRENT_RUNS` запусков одновременно; fencing по
  `attempt` проверяется на журнале, heartbeat и финале, SIGTERM ждёт активные
  `drain_timeout`. Второй run-worker разрешается флагом
  `SISYPHUS_WORKER_ALLOW_MULTIPLE=true`; memory-worker всегда один, со своим
  lock'ом и атомарным `try_mark_running` — ключи, роли и fencing описаны в
  [worker_instances](../arch/worker_instances.md). Fencing двух worker'ов проверен
  на живом PostgreSQL: `tests/integration/test_two_worker_fencing.py` — Barrier
  claim выигрывает ровно один worker, takeover даёт `attempt+1`, stale
  event/final отклоняются, терминальное событие одно. Остаётся
  production-приёмка: включить `SISYPHUS_WORKER_ALLOW_MULTIPLE=true` на стенде с
  реальным PostgreSQL и PgBouncer, снять замер очереди и латентности и
  зафиксировать порог «двух worker'ов хватает» до beta.
- **`db-verify` не проверяет SQL-синтаксис.** `scripts/db/db_manager.sh verify`
  проверяет раскладку, непустоту и отсутствие stray-файлов; синтаксическая
  ошибка выявляется только применением к живой или временной базе. Критерий: офлайн-проверка или шаг
  `check-db` парсит каждый `*.sql` и падает на синтаксисе до release, а не на
  первом применении.
- **N+1 на чтении — уточнение аудита 2026-12.** «История решений» уже идёт
  одним SQL (`hitl_store_postgres.py:428-441`); реальные циклы `get_decision` —
  batch-подтверждение (`approvals/resolve_approval.py:274-278`) и resume-план
  (`runs/queries.py:303-307`); MCP-каталог подтверждён
  (`mcp/service.py:107-109`). Критерий прежний: пакетные запросы + тест
  числа обращений.
- **Границы арендатора.** Workspace остаётся личным: `user_id` — граница
  изоляции, `workspace_id` не вводится; shared-режима между пользователями нет,
  кроме read-only ссылки на разговор. Поэтому миграции `workspace_id` и
  membership не планируются.
- **Повтор `interrupted`.** Автоповтора нет: запуск с истёкшим lease
  терминален, повтор — новое действие пользователя. Критерий «нет потерянных
  runs» означает отсутствие двойной финализации, а не переисполнение.
- **Потеря финала при полной недоступности БД.** Наблюдаемость есть: ERROR-лог
  «финальный ответ не сохранён» с `run_id`. Durable-outbox не реализован;
  триггер — требование durable-сохранности финала; история аудита — в git.
- **Пользовательские тексты ссылаются на несуществующие файлы конфигурации.**
  `src/application/mcp/service.py` и ключи `workspace.mcp.disabled_note`/
  `notice_disabled` говорят «выключены в `config/mcp.toml`», а ключи памяти —
  «выключена в `config/memory.toml`». Ни одного из этих файлов в поставке нет:
  обе подсистемы настраиваются дефолтами класса и env. Критерий: формулировка
  без пути («выключены настройкой установки») в коде и обеих локалях, тест не
  находит `config/` в пользовательских текстах MCP и памяти.
- **Два переключателя `general_purpose_subagent` — формулировка уточнена
  (сверка 2026-12-14).** deepagents 0.7.49 читает harness-поле
  (`graph.py:898-916`), поэтому «никто не читает» неверно; риск реален в
  другом: два пути включения дают разные графы (capability — спека с нашими
  middleware, harness — дефолтный стек deepagents), в поставке оба выключены.
  Критерий прежний: один источник истины; harness-поле удалено либо связано
  `check_invariants()`, contract-тест запрещает второго владельца.
- **Структура `docs/`.** Два решения из аудита документации 2026-11-15: статус
  `docs/audit/*` (архив закрытых циклов или рабочий документ) и разделение
  `docs/arch/deployment.md` на контракт (топология, роли, TLS) и runbook
  (restore, probe, нагрузка). Три файла закрытого WP2.2 сведены в раздел
  «Фаза 2» этого плана и удалены; из реестра нужно убрать три записи. Критерий:
  реестр `docs/README.md` не содержит дублей и несуществующих файлов; runbook
  вынесен или явно признан частью контракта.

#### Beta-production: что осталось

- **Admission control:** лимит `SISYPHUS_MAX_ACTIVE_RUNS_PER_USER` (5) проверяется
  и в выборке `claimable`, и в атомарном `claim` с per-user
  `pg_advisory_xact_lock`; шестой запуск остаётся `accepted` («подготовка»),
  `max_pending` не ограничен.
- **Журнал операций:** расширять `app.operations` полями попытки/диспетчеризации,
  а не создавать второй `app.tool_operations` — иначе два источника истины для
  exactly-once write.
- **Memory-worker отдельно:** `make memory-worker` — отдельный процесс со своим
  advisory lock, `src.bootstrap.entrypoints.memory_worker` и `try_mark_running`
  для атомарного claim job'ов; ключи — [worker_instances](../arch/worker_instances.md).
  Run-worker больше не запускает extraction inline.
- **Credential grants** для resume после рестарта: это ослабление текущего
  инварианта «ключ только в RAM», нужно отдельное решение.
- **Шифрование PII и реестр хранения:** ADR
  [adr_pii_encryption](adr_pii_encryption.md) — proposed (2026-11-12). Решение:
  baseline (шифрование volume/snapshot/WAL/backup) + application-level envelope
  encryption для содержимого; per-user DEK. Целевой production-режим A (ключ
  вне БД, KMS), B (wrapped DEK в БД) — fallback для self-hosted. Настоящий
  crypto-shredding старых бэкапов возможен только в режиме A; режим B оставляет
  окно retention, а KMS pending-deletion добавляет своё окно. Первый срез —
  `app.messages.content` + `app.conversations.title`; память — после решения по
  поиску, checkpoints — обёрткой serde. Реализация не начата; открыты KMS,
  escrow и поиск памяти. При включённом режиме B новая `app.user_data_keys`
  требует записи в `db/catalog.toml`, путь удаления и contract-тест; в режиме A
  действует alias-конвенция KMS без таблицы.
- **Контейнеры и prod-like стенд:** образы `worker`/`memory-worker`/`migrate`/`ui`,
  PgBouncer, NGINX, Phoenix на PostgreSQL, TLS-прокси и release-роль готовы —
  топология, роли и приёмка в [deployment](../arch/deployment.md). Остались
  managed PostgreSQL/PITR, egress и отдельный migrator-кластер.
- **Restore drill и RPO/RTO.** Runbook, retention, целевые показатели
  (RPO ≤ 24 ч при ежедневном бэкапе, RTO ≤ 1 ч) и исполненные замеры (drill
  2026-11-12 и synthetic volume) — в [deployment](../arch/deployment.md). Drill
  автоматизирован: `scripts/db/restore_drill.py` (seed A/B → backup → restore в
  отдельную БД → release → replay → проверки), CI job `restore-drill` на
  одноразовых БД. Осталось повторить на реальных production-данных и отдельном
  хосте — DoD релиза; без записи production-drill «backup есть» не равно
  «восстановление проверено».
- **Апгрейд-путь БД в CI.** Путь «схема N-1 + данные → последняя миграция»
  покрыт `scripts/db/db_upgrade_smoke.py` в job `schema`. Путь «N-1 + данные →
  dump → restore → release → replay → smoke» покрыт job `restore-drill`
  (`--prepare` + `restore_drill.py`): локально 45 миграций N-1, dump 130 КБ,
  RTO 7.07 с. Осталось: прогнать артефакт именно прошлой сборки (а не N-1,
  собранный из текущих файлов) и проверить ломающую миграцию на production-
  объёме.
- **Совместимость версии приложения и схемы — закрыта** (сверка 2026-12-07):
  `/readyz` сверяет ledger миграций со сборкой (`routes.py:375-394`,
  `src/agent_core/persistence/schema_version.py:96-108`); regression —
  `tests/unit/ui_reflex/test_readyz_schema_version.py` и integration
  `tests/integration/test_schema_version.py`, зелёные в db-gate 2026-12-06
  (188 passed). Живое подтверждение: несовпадающая применённая миграция
  честно даёт 503.
- **Нагрузочный профиль:** prod-like `compose.loadtest.yml` +
  `scripts/load/load_executor.py`/`load_stand.py`; методика, зафиксированные
  значения и ограничения — в [deployment](../arch/deployment.md). Пересмотреть
  после замера с реальным LLM и pool wait. Runbook при cached-plan/частых
  переподготовках — PgBouncer-секция [deployment](../arch/deployment.md);
  capacity по LLM не заявлен.
- **Fair scheduling** (round-robin по пользователю) и `SKIP LOCKED` в claim —
  только если замеры покажут голодание; корректность уже держит атомарный
  `UPDATE`.
- **Dev-toolkit: приёмка remote Phoenix MCP.** Включать удалённый MCP только
  после отрицательного теста: мутации отклоняются сервером или правами, а не
  инструкцией клиенту. Плюс метрики пилота (ручные шаги до воспроизведения,
  доля задач с регрессией, конфликты окружения).
- **Аудит PR #8: остатки.** Закрытые I-04 (гонка `seq`) и I-08 (две схемы
  checkpoint) подтверждены тестами; `F-14` — закрыт (сверка 2026-12-07): в
  запуск идут только токены активных серверов с подтверждённым инструментом
  и ключ выбранного LLM-провайдера, regression
  `tests/unit/ui_reflex/test_llm_state_privacy.py:51-78`. Открыто: `X-03` —
  `/_upload` без аутентификации (подтверждён, закрывать на reverse proxy);
  `X-09` — replay жёстко берёт 1000 событий (подтверждён, UI-уровень без
  теста); `B-13` — план индекса глобального обхода pending-proposals не
  проверен.
- **Абляция harness-компонентов.** При смене модели проверять, нужен ли ещё
  каждый слой (budget warnings, `think`, ревьюер, компрессия): harness кодирует
  допущения о слабых местах модели, и эти допущения устаревают.

#### Релизный чек-лист: периметр Phoenix (A6-7)

Правило периметра, схема портов и пошаговая отрицательная LAN-проверка —
[security](../arch/security.md). Чек-лист выполняется до открытия внешнего
доступа; проверка с хоста Docker не считается.

- [ ] **Bind.** Локальный compose (`--profile observability`) показывает
      `host_ip: 127.0.0.1` для `6006`/`4317`; на prod-like Phoenix доступен на
      `127.0.0.1:16006`, а `phoenix-tls` не имеет `ports`.
- [ ] **Auth.** `PHOENIX_ENABLE_AUTH=false` только в локальном контуре;
      prod-like и production — `true` + `PHOENIX_API_KEY`, приложение
      экспортирует на `https://phoenix-tls:6006`.
- [ ] **Внешний доступ.** Наружу опубликован только TLS-прокси (`8443`);
      Phoenix напрямую из LAN не отвечает.
- [ ] **LAN-проверка с другого хоста.** `6006` и `4317` (на стенде также
      `16006`) не отвечают; `https://<host>:8443/healthz` возвращает `200`.
- [ ] **Запись результата.** Дата, хост-источник, стенд, проверенные порты и
      вердикт внесены в таблицу; при нарушении внешний доступ не открывается.
- [ ] **A6-7 закрыт.** Статус меняется только после записи результата.

| Дата | Стенд | Хост-источник | Проверенные порты | Результат |
|---|---|---|---|---|
| — | — | — | — | не выполнено: нужен второй хост |

#### Агентное ядро: что осталось

- **`build_declarative_subagents`** не используется фабрикой (только тест):
  native-режим собирает `CompiledSubAgent`. Решить — удалить или перевести
  `subagent_mode='native'` на декларативные спеки.
- **Prompt management не подключён.** `PromptRegistry` и
  `prompt_trace_context` существуют, но сборка агентов их не использует:
  версия шаблона не попадает в спан. Либо подключить, либо удалить.

#### DB и SQL: что осталось

Исторические аудиты БД и SQL удалены; ниже — только решения, которые нельзя
потерять.

Открытые решения по контуру:

- **Версионирование maintenance.** `maintenance/*.sql` применяются повторно и вне
  ledger. Решение — repeatable-миграции с checksum или явно принятое ограничение
  с проверкой идемпотентности.
- **Метрика отставания retention.** Функции возвращают только число удалённых
  строк; oldest eligible row, duration и lag не измеряются. Без этого «удалено 0»
  неотличимо от «чистить нечего».
- **Владение пулом.** Пул создаётся в `src/agent_core/persistence/checkpointer.py`;
  нейтрального инфраструктурного владельца lifecycle нет: `StorageBundle`
  выбирает backend до сборки потребителей, но сам пул принадлежит
  LangGraph-слою. Пересмотреть при упрощении инициализации.
- **После beta (отложено осознанно):** Flyway spike, SQLAlchemy Core пилот на
  одном контексте, zero-downtime deploy. Решение не переезжать на ORM и условия
  пересмотра — [src_infrastructure_persistence](../arch/src_infrastructure_persistence.md).

Контекст, который нельзя потерять:

- **Retention чекпоинтов.** Тред удаляется целиком, только если он старше
  6 месяцев и у него нет `accepted`/`running`/`awaiting_decision`; тот же
  retention применяется при удалении разговора. Продолжение старого чата
  создаёт свежий чекпоинт и сохраняет тред. Терминальный тред теряет
  чекпоинты, но история остаётся в `app.messages`; пауза HITL сохраняется.
  `p_limit` считает thread'ы, а не группы `(thread_id, checkpoint_ns)` или
  строки, поэтому ручной вызов может удалить больше строк, чем лимит.
- **Миграция `run_metrics_status_check`.** На чужой БД применится только если
  в `app.run_metrics` уже нет не-терминальных статусов; перед деплоем проверить
  `SELECT DISTINCT status FROM app.run_metrics`.
- **Сжатие LangGraph.** `checkpoint_*` намеренно `STORAGE EXTERNAL` (приоритет
  доступа): `SET COMPRESSION lz4` для них — no-op, не включать без бенчмарка.
- **Партиционирование `app.run_events` (DB-7)** не включено: глобальный
  `UNIQUE(event_id)` и `PK(run_id, seq)` несовместимы с разбиением по времени —
  нужна отдельная таблица дедупликации и окно простоя.
- **FK-границы истории (DB-8/DB-9):** `app.messages.run_id`,
  `app.proposals.conversation_id/user_id` и `app.runs.conversation_id` без FK:
  история переживает purge запуска и разговора, но остаются «висячие» строки —
  это осознанно. Политика для runs (SET NULL/CASCADE/оставить) не выбрана.
- **`pg_cron` (DB-11)** не включён в compose по умолчанию: без расширения
  retention запускается вручную через `make db-cleanup`.
- **Очистка conversation и run.** `purge_inactive_conversations` пропускает
  разговоры с `accepted`/`running`/`awaiting_decision`; отдельного завершения
  run retention не делает.
- **`reconcile_stale`** удаляет входы терминальных runs только за последние
  7 дней; более старые ждут purge runs (180 дней).
- **`thread_id`:** закрыт инвариантом `thread_id == conversation_id` в
  `TurnPreparer` (`AcceptTurnUseCase`); `conversation_id` — глобальный PK,
  поэтому namespace по `user_id` не нужен. Старые данные с расхождением требуют
  отдельного аудита перед изменением контракта.
- **Advisory lock.** Retention-функции `010_retention.sql` при занятом ключе
  возвращают NULL (проход не выполнялся), а 0/N — число удалённых строк;
  `make db-cleanup` печатает NULL пустой ячейкой.
- **Операционный контур.** На чистой БД — `make.exe db-setup`; затем один раз
  `make.exe db-cleanup` для проверки функций. Без `pg_cron` retention работает
  только вручную. Bootstrap и миграции применяются по ledger
  `app.schema_migrations`: уже применённый файл проверяется по checksum, а
  изменённый требует новой миграции.
- **Аудит без FK.** `memory_events.memory_id`, `mcp_call_events.server_id`
  намеренно не связаны FK, чтобы аудит переживал
  удаление объекта; при отладке это даёт «висячие» идентификаторы.
- **Избыточные индексы.** `memories_current_idx` дублирует
  `memories_active_slot_uniq`. Удалять после замера нагрузки на запись.
- **Ссылки на разговор** не имеют retention отозванных строк: они живут до
  удаления разговора. Решить, нужен ли срок хранения аудита ссылок.

#### UI-конфигурация: что осталось

Тема, токены и геометрия — `config/ui.toml`; контракт классов и приоритет
источников — [config](../arch/config.md).

- **Runtime-поля `rx.Config`** (порты, `state_manager_mode`, transport,
  plugins/sitemap) остаются в `rxconfig.py`: у них отдельная граница применения
  и своя effective-валидация, в TOML они не переезжают.
- **Дизайн-система:** recipes (`primary_action`, `workspace_panel`, `diff_block`,
  `empty_state`), словарь UI-copy, responsive shell и breakpoints.
- **Stage E:** переключатель схемы и кастомная палитра закрыты; остаются visual
  regression, проверки zoom/узкого экрана/длинных HITL-карточек и сценарные
  usability-прогоны (reload, незавершённый batch, unknown-ответ).

#### Аудит UI: что осталось

Инженерные пункты выверки Reflex-слоя закрыты. Осталось продуктовое решение:

- **Внутренние идентификаторы.** В строке запуска видны `run_id` и `agent_id`;
  решить, показывать ли понятное имя агента вместо технических ключей.
- **Пароль в дельте.** Вход отправляет пароль через state-событие и повторно
  встраивает его в `rx.call_script`; без TLS/reverse proxy это открытый текст
  в websocket. Нужен клиентский POST без прохода через состояние — это смена
  контракта входа, а не локальная правка.


### Документация и контекст (сверка 2026-11-29, снимок 60e2605)

- **F-6: дубли `AGENTS.md` ↔ skills ↔ `docs/`.** Сверка 2026-12-05: реестр
  `docs/audit/` сведён в [индекс](../audit/README.md) «текущие / статусы /
  архив», закрытый `pre_production_closure_plan.md` удалён (итоги уже в
  `deployment.md` и этом плане). Остаётся содержательное дублирование
  `src_ui_reflex.md` ↔ `src/ui_reflex/AGENTS.md` и локальных `.skills/*` ↔
  `AGENTS.md`: правила не удалены, переписать без потери контрактов — отдельная
  задача.

Ревью 2026-12 ([отчёт](../audit/2026_12_project_architecture_review.md))
зафиксировало структурный долг: `WorkspaceState`, `run_store_postgres`,
`create_app_container`, CI/Docker; приоритеты и быстрые победы — в отчёте.


### P3 — продуктовые срезы

- **Цели:** `Target`/`Workspace`, ограничения и приоритеты как сущности, UI.
  Первый срез — [goal_contract](goal_contract.md): домен, схема, сервис,
  выпуск дочернего запуска, привязка артефакта, прогресс по финалу,
  `goal.ready`, экран «Цели», цепочка шагов, расход в бюджете и сверка
  зависших целей реализованы. Осталось: фоновая проверка доступа.
- **Уведомления:** канал — колокольчик с выпадающим списком и счётчиком в шапке;
  контракт и критерии приёмки — [notifications](notifications.md). Read-model,
  PostgreSQL-таблица, retention и UI реализованы; событие `goal.ready` уже
  пишется при готовности цели, другие производители появятся по мере развития подсистем.
  Почта и push не вводятся.
- **Прозрачность инструментов:** сделаны контракт payload, эмиссия
  `tool.start/result/error`, проекция, свёрнутая строка и раскрытие в чате,
  оговорка к ответу с сохранением в `app.messages`, лента действий в «Истории
  запусков», `delegation.*` с отдельной строкой субагента, видимость повторов
  через `ToolAttemptMiddleware`, e2e на ширине 375 px, `prefers-reduced-motion`
  и настройка `[activity].expanded_by_default`. Срез закрыт; новые идеи —
  отдельными задачами.
- **Внешний поиск:** провайдеры выбраны и реализованы — Exa и ddgs за одним
  инструментом, квота Exa на разговор и ретраи по статусам;
  `docs/arch/src_infrastructure_search.md`. Осталось: DLP-проверка запросов и
  политика хранения внешних текстов.
- **Память:** vector/hybrid search; curator-проход procedural-правил.
- **MCP:** OAuth-flow, квоты на частоту вызовов, защита от DNS-rebinding;
  `allow_data_egress` остаётся декларацией без DLP-проверки.
- **Бюджеты:** resume после исчерпания бюджета вместо терминального `degraded`.
- **След завершённого запуска в чате:** ленивая подгрузка журнала по клику.
  Сейчас детали доступны только в «Истории»; в чате после перезагрузки остаются
  текст и оговорка.
- **Экспорт разговора:** текст и `caveat` по умолчанию, опция «с действиями»
  (подписи, статусы, длительности). Экспорта разговора в продукте нет вообще.

### P2 — U1: апгрейд Reflex 0.11.0 → 0.12.0 (решение владельца, 2026-12-13)

Основа — синтез двух read-only исследований (линза A: инвентаризация кода по
20 пунктам гайда; линза B: зависимости/риски/план) с ревью code-reviewer
(Beam `#max`, вердикт `revise` — все findings внесены). Официальный гайд —
[Upgrading to Reflex 0.12](https://reflex.dev/docs/changelog/upgrading/upgrading-to-0-12/);
сверка против HEAD `6beacce`.
Вывод: код приложения уже 0.12-совместим по главным осям (нет server-side
записи чужого state, StateProxy, `rx.html`, backend vars, mixin-конфликтов;
фоновые петли пишут под `async with`; iframe-превью через `src_doc`). Конфликтов
зависимостей нет (транзитивы в lock уже удовлетворяют 0.12). Исполнение —
worker, приёмка кода — Beam `#max`; запуск после коммита текущего чужого
WIP (адаптируемый e2e-файл в его владении). **Статус (2026-12-14):** ядро среза закрыто — ревью Beam `accept`,
коммит `43556d2` (бамп + static_cache + guard + REFLEX_SECRET_KEY +
typings-тени mypy + Literal-фиксы; `--no-verify` раскрыт в сообщении).
**Статус (2026-12-14, шаг A):** mypy-baseline из 5 ошибок в
`chat/composer.py`, `chat/components.py`, `workspace/components/shell.py`
закрыт типизационными фиксами (файлы осиротели после завершения
параллельного стрима; контент равен HEAD, EOL-шум индекса не тронут) —
`make check` зелёный целиком (3856 passed, coverage 78.89), впервые с
апгрейда; hook должен проходить без обхода. Остались: U1b (e2e
raw-socket), тяжёлые гейты (check-db/test-ui/visual/stand) — на чистом
дереве; `audit-osv` исполнен (2026-12-14): новых уязвимостей от бампа
нет, orjson-волна PYSEC принята с обоснованием и триггером (см.
[audit/README](../audit/README.md)); снятие теней `typings/` — при релизе
reflex-components с исправленными стабами.
**Финал (2026-12-14):** все исполнимые гейты зелёные — `make check`
(3856/78.89%), `check-db` (236), `test-ui` e2e 35/35 (сырой сокет
адаптирован под 0.12: session-обмен → namespace+auth → ping/pong;
единственный ред — флейк гонки навигации React Router 8 — закрыт
фиксом локатора, `96d00de`), browser unit 4/4, visual-эталоны без
дрейфа. `make stand` заблокирован предусловием владельца: все процессы
стенда падают на `LLMConfig` («в production профиль 'mistral' требует
api_key») — нужен `MISTRAL_API_KEY` (или другой дефолтный провайдер) в
личном `environment/.env.prod`; после этого приёмка сессий на стенде —
5 минут (`make stand` → POST /_reflex/session: 200 + `__Host-` Secure
cookie). Cookie-нюанс: dev-8913 и stand-8443 делят reflex-куку на
localhost — dev открывать как `127.0.0.1`.

Шаги (гейт → критерий перехода):
1. Lock: `reflex==0.12.0`; комментарий `redis<9` → «0.12 сам требует
   redis>=6.4,<9» (логика без изменений); `starlette` объявить прямой
   зависимостью (19 файлов импортируют без объявления; в lock уже 1.10.0).
   `uv.exe lock` → diff только reflex-family + hosting-cli; `uv.exe sync
   --frozen`.
2. Код: `runtime/static_cache.py` — добавить `/_reflex` И `/_reflex/` в
   `_NON_PAGE_PREFIXES` и в обе формы `_is_no_store` (точное совпадение и
   `startswith`) + regression-тест `POST /_reflex/session` → no-store;
   `chat/follow.py:42-65` — приватный guard `token_to_sid`: проверить на
   живом 0.12, добавить детектор тишины (лог при недоступности namespace;
   тест отключения вкладки), при поломке приватного API — адаптировать.
3. Env/доки: `REFLEX_SECRET_KEY` (≥32 байта) в `environment/.env.prod`,
   `.env.local.sample`, `compose.prod-like.yml` (сейчас отсутствует везде —
   без него рестарт сбрасывает state вкладок); `deployment.md` — `/_reflex/`
   идёт за nginx catch-all (отдельная локация не нужна), HTTPS/Secure,
   секрет/ротация, LAN-warning для `lan-run`.
4. Compile: `make.exe reflex-compile` — без `BackendVarFormatError`/
   `MixinVarNameConflictError`; регенерация `reflex.lock`/`bun.lock`
   (DOMPurify/rehype-sanitize добавят фронтенд-зависимости) →
   `make.exe audit-osv`.
5. Тесты: `pytest tests/unit/ui_reflex` — приватные API
   (`_reflex_internal_init`, `istate.data`, `reflex_base.event`) править
   только по факту падений; `make.exe check` (mypy: возможен EventSpec-шум);
   e2e raw-socket: `socketio_path="/_event"`, `namespaces=["/_event"]`,
   `auth={"token": client_token}` (из sessionStorage
   `reflex:<ws-url>:token`) + session-cookie через `POST /_reflex/session`,
   классификация rejected/accepted сохранена.
6. Полный контур: `make.exe check-db` → `make.exe test-ui` (порт свободен,
   worker остановлен) → при CSS-дрейфе radix 0.12 пере-снять 4 baseline'а
   отдельным прогоном `SISYPHUS_UPDATE_VISUALS=1` (через `cmd.exe /c`).
7. Stand: `make.exe stand` — login, reload, `POST /_reflex/session` 200,
   Secure cookies; cookie-collision dev/stand (кука `ui_reflex` игнорирует
   порты): dev открывать как `127.0.0.1:8913`.

Версионные baseline'ы (отдельным коммитом вместе с шагом 3): README,
`rxconfig.py:72`, `src/ui_reflex/AGENTS.md:50`, `docs/arch/src_ui_reflex.md`
(10 мест), `deployment.md:146`, skills `.skills/reflex-docs`/
`.skills/platform-reflex-ui` (+ `metadata.version` и `skill_lock.py
--write`), корневой `AGENTS.md` §6a, `.opencode/agents/ui-reviewer.md`.

Явно не применимо (не возвращаться): server-side state/`SharedState`
(использований нет; live-sync — polling своего endpoint), app-module env
(`rxconfig.py` грузит dotenv до `rx.Config`; `app.py` выставляет только
`SISYPHUS_*`), HTTPX2/certifi (httpx объявлен напрямую, certifi не
импортируется), формы (все контролы `name=`; чекбокс парсит `"on"`),
`rx.html` (превью — `iframe src_doc`, серверная санитизация уже есть),
`rx.download` (`data=`, не URL), `use_raw=False` в `rx.markdown` (только
проверить сохранение пропа), plotly/enterprise/xy/`@rx.dynamic`/
`_all_routes`/`_ScreenshotPlugin` (нет) — вне scope.

Откат: пин 0.11.0 → `uv.exe lock`/sync → снести `.states/` (dev; state
store DISK, override `REFLEX_STATES_WORKDIR`) / пересоздать `ui` (stand,
volume не выделен) → перезагрузить вкладки. `REFLEX_SESSION_TOKEN_MODE=
warn` НЕ используем: код lock-safe, enforce — дефолт, warn депрекейтится
к 1.0.

Порядок: **U1 до J2–J9** — baseline'ы пере-снимаются один раз до фич, J3
строится сразу на 0.12-санитайзе, без двойной UI-приёмки на двух версиях.
Windows-рантайм (`run.py`: Uvicorn + SelectorEventLoop, `REFLEX_USE_GRANIAN=
false`) — проверять первым живым прогоном `make.exe reflex-run`; при
поломке — отдельный срез (не расширять U1 молча). Главный объём с высокой
дисперсией — тестовая обвязка на приватных API (~30 файлов): править по
факту падений, не превентивно.

### P2 — UX-доработки чата (решения владельца, 2026-12-12)

Основа — сверка UX-ресерча `.project_docs/ux_ui_sisyphys.md` (снимок
`fecbfc8`, reflex 0.10.1) против HEAD `7db5020` (reflex 0.11.0) с
независимым ревью ui-reviewer: 9 находок подтверждены, 3 частично закрыты
после снимка, 2 оспорены решениями кода. Исполнение — блоками J1–J9, каждый
с regression-тестом (падает до фикса) и отдельным коммитом; приёмка кода —
code-reviewer (Beam `#max`), итоговый визуал — ui-reviewer (hy4-flash).
Очередь: **J1 закрыт (`ae1ca31`); U1 (апгрейд 0.12) — до J2–J9; J2+ —
после U1 и коммита текущего чужого WIP.** Полные гейты — на чистом дереве.

**Финал (2026-12-15): вся очередь J1–J9 закрыта.** Коммиты: J1
`ae1ca31`, U1 `43556d2`+`89d4f52`+`8f6f236`+`1a25d65`+`354914b`
(+ skills `2cc5c78`), mypy-baseline `9797987`, U1b `9770384`,
e2e-флейк `96d00de`, статус `3ccc1c4`; J2 `7bdde7a`, J2b `a5fd9e8`,
J3a `3c26c2f`, J3b `3dc0c17`, J4 `23a2e16`, J5 `ea79d2a` (+ visual
`36b07b9`), J6 `808a745`, J7 `42ebd1c`, J8 `f2a0286`, J9 `fcf354d`.
Каждый блок: worker (deepseek) → валидация оркестратора → Beam `#max`
(accept) → hook-коммит. Остатки: stand — предусловие владельца
(MISTRAL_API_KEY); `_capture_ui.py` — ручной helper отстаёт от
details-механики.

Решения владельца по оспоренным пунктам: welcome `align='end'` и скрепка
`SOON` — оставить; слияние шапок — отложено; план `todos` — вкладка
инспектора; чип «Контекст» — поповер в чате; квитанция HITL — журнальная
(`approval.resolved`) + локализация текстов.

- **J1 (закрыт: ревью `accept`). Делегации `task_<name>`:** регистрация в проекции
  только при `name == 'task'` (`projection.py:48,301,414`) — в дефолтном
  `subagent_mode='tools'` события `delegation.*` не эмитятся и
  `subagent_card` мёртв. Фикс: префикс `task_`, имя субагента из суффикса;
  native-режим без изменений; ограничение для кастомных `tool_name`
  задокументировать.
- **J2. Честный тон и подписи:** ошибки HITL/resume наследуют прошлый тон
  (`hitl.py:82-141` без `notice_kind`; `follow.py:197-220`);
  `notice(..., live='polite')` (`components.py:1242,1438`) даёт
  `role='status'` ошибкам вопреки контракту `notices.py:63-67`; `title` для
  обрезанных `model_notice`/`detail`/заголовка разговора; нейтральная
  пилюля «Параметры» с живой подписью «модель · рассуждения»; видимое
  состояние `deciding`.
- **J3 (закрыт частично: J3a, ревью `accept`). Читаемость карточки субагента
  и тактильность:** срез `[-_MAX_CARD_TEXT:]` отрубал начало отчёта —
  теперь голова сохраняется с локализованным маркером усечения; `h1–h6`
  нормализованы в `design/markdown.py`; CSS-отклик `[data-copied]` и
  тултип «Скопировано» работают (лейбл — data-атрибут из Python, паттерн
  `mic.js`). **Остаток J3b (владелец — чужой `components.py`):** рендер
  карточки субагента через `rx.markdown` вместо `pre-wrap`; кнопка «Вниз»
  при откреплении скролла (монтирование и лейблы в чужом файле);
  полировка таймера повторного копирования (pre-existing).
- **J4. Постоянный след шагов по ходам:** `start_turn` сбрасывает
  активность (`projection/chat.py:372`), reload строит ленту только из
  сообщений (`state.py:503-507`), «История» теряет `DELEGATION_*` и
  `DELEGATION_INTERRUPT` (`run_activity_view`, фильтр `TOOL_*`) —
  включает пункт «След завершённого запуска в чате» выше; раскрытие групп
  шагов независимо.
- **J5. Продуктовые агенты в чате:** выбор агента на welcome и привязка
  стартеров строятся из платформенных `DEFAULT_PRODUCT_SPECS` (`assistant`;
  `support_assistant` — по флагу) вместо мёртвых `ui_starter_*`; серверный
  `modes['agent']` готов — сегментированный выбор на welcome + привязка
  стартеров; вторая строка-пояснение в карточках-стартерах (`hint`).
- **J6. Одна поверхность решения HITL + журнальная квитанция:** убрать дубли
  (`_answer_artifact` берёт только `approvals[0]`), эмитить `approval.resolved`
  (reserved → implemented) как источник постоянной квитанции в ленте,
  локализовать `status_message` (сейчас только русский в
  `resolve_approval.py`), единая поверхность решения без второго превью.
- **J7. Стриминг рассуждений корневого агента:** расширение каталога
  `reasoning.delta` (вперёд, с `docs/reference/events.md`), извлечение
  `content_blocks`/`reasoning_content` в `stream_helpers.py`, `think` не
  глотать (`projection.py:45`), сворачиваемый блок в UI; `_turn_modes` не
  терять `reasoning` при пустой модели (`conversation.py:663-665`).
- **J8. «Контекст» — поповер в чате:** прикрепление подтверждённых объектов
  контекста (`context_ref`) к ходу без ухода с `/chat` (сейчас — ссылка
  в настройки; решение владельца: заменить на поповер подтверждённых объектов
  с перечитыванием при открытии и чипом-подсказкой черновика).
- **J9. План `todos` — вкладка инспектора:** убрать блок с потолка ленты
  (`components.py:1157-1171`), вкладка «План» рядом с
  «Контекст/Действия/Параметры», семантические статусы вместо
  одноцветных бейджей.

Не начинать без отдельного решения владельца: HITL-редактирование аргументов
и `reject+message` (смена инварианта подтверждения), native-режим субагентов
(оценка после J1), сворачиваемый инспектор-drawer, perf-фаза (`@rx.memo`/
client-state/неконтролируемый композер — сначала сверка API reflex 0.12.0 с
`llms.txt`), LISTEN/NOTIFY.

### Screening v1 (decision-model): решения и техдолг (реализация 2026-12-14, снимок cb6f173)

Jev-подобный вероятностный слой называется `screening`: имя `decision` занято
HITL (`app.decisions`, `application/approvals/dto.py::Decision`). План фаз 0–2
сведён 2026-12-14 (worker DeepSeek + независимое ревью Beam Contributor `#max`);
шаги 1–5 реализованы тем же днём (коммиты `4ffc4b5`, `7557846`, `d853732`,
`80979ee`, `cb6f173`), ревью `#max` — accept без подтверждённых дефектов,
полный `make.exe check` зелёный (coverage 79.55%). Канон архитектуры —
`docs/arch/screening.md`. Открытые пункты:

- **Владение `registry.py` + `assembly.py` — динамическое** (решение
  владельца 2026-12-14): постоянного владельца нет; перед правкой файл
  перечитывается, при активной чужой правке — уступить и вернуться позже,
  свои hunks коммитить точечно (§7 корневого AGENTS.md).
- **Распил/упрощение исполнено 2026-12-14** (вердикт владельца: A+B+C):
  `assembly.py` 991 → 629 строк — блоки auth/agent_stack/engagement/
  screening/research вынесены в `factories/` (коммиты `2a45b10`, `6049135`,
  `726e05d`, `3f3fd64`, `5a97ce5`; ревью Beam `#max` — accept без
  дефектов; полный `make.exe check` зелёный, coverage 79.65%). `registry.py`
  сознательно не дробится (решение — `src_agent_core_registry.md`);
  канон «фича = фабрика + поле контейнера + одна строка вызова» —
  `src_bootstrap.md`.
- **Shadow PoC (шаг 6 плана) отложен** до появления внешнего typesafe
  endpoint (решение владельца 2026-12-14). Замер `would_block`/латентности
  без стенда не проводится; `content_mode='text'` дополнительно требует
  sentinel-тестов и отдельного одобрения. Остаточные ограничения v1 из
  ревью: нет in-flight дедупа двух конкурентных одинаковых вызовов (только
  стоимость, решение идемпотентно); LRU бюджета/дедупа деградирует свыше
  ~512 параллельных runs.
- **Обновление агентного стэка завершено** (2026-12-14, `a1f2bd9`):
  deepagents 0.7.49, langchain 1.6.0/core 1.9.4, langgraph 1.3.3,
  checkpoint-postgres 3.3.0; OSV — 0 блокирующих; ревью `#max` accept,
  P3-находка (граница `truncated` в grep) закрыта `3343797`. Позиция
  screening-middleware подтверждена по 0.7.49: `_apply_custom_middleware`
  graph.py:223-263, вызов :1039, HITL в хвосте :1029.

### Отложено по решению (feature requests)

Не задача, а зафиксированная идея: возвращаться к ней только вместе с выбором
продуктовой модели, а не «потому что можем».

- **Async-субагенты.** Streaming, reasoning и HITL субагентов реализованы;
  фоновый async-режим (`background_task`/`AsyncSubAgent`) отложен: требует
  Agent Protocol server или отдельного ADR о параллельном исполнении и
  восстановлении. Возвращаться только при реальной потребности в фоновых
  субагентах.
- **Использование оценок ответов.** Лайк/дизлайк уже хранится по паре
  `(conversation_id, run_id)` и не меняет ответ, данные и run. Дальше — продуктовое
  решение: агрегаты для evals, выгрузка, влияние на промпты или отказ от
  использования сигнала. Сейчас сознательно отложено.

### Припарковано из рабочей памяти (`.project_docs` закрыт)

Проверено по коду на момент закрытия; сюда перенесено только то, что осталось
открытым и не является дефектом.

- **Вложение файла в ход чата.** Кнопки скрепки и микрофона стоят в
  композере и управляются tri-state флагами `FeatureConfig` (`composer_attach`,
  `composer_mic`): `composer_mic=on` — голос уже работает локально
  (`faster-whisper` на CPU, аудио не сохраняется, текст вставляется в поле до
  отправки), а `composer_attach=soon` — скрепка неактивна. Скрепке нужен
  продуктовый контракт «файл как контекст хода»: `app.*` не содержит вложений,
  а загрузка документа меняет пользовательские данные и вложением не является.
  Поэтому `on` включать нельзя до появления контракта (сверка 2026-12-15).
- **Модель для целей.** `StartGoalUseCase` принимает только `goal_id`/`prompt`:
  цель всегда идёт на провайдера поставки, выбор модели из чата не
  пробрасывается. Нужно решение: передавать `model`/`provider`/`run_secrets`
  или явно запрещать пользовательскую модель для целей с сообщением.
- **Типизированные ошибки провайдера.** SDK/HTTP по-прежнему сводятся к
  `llm_error`; кодов `provider_auth`/`provider_model_not_found`/
  `provider_rate_limited`/`provider_unreachable` нет. Нужна безопасная
  маппинг-таблица, чтобы UI показывал причину, а не общий текст.
- **Один валидатор идентификатора модели.** `add` провайдера проверяет только
  длину/обрезку (`_normalize_models`), а выбор запуска — регуляркой `_MODEL_ID`.
  Часть идентификаторов принимается в профиль и отклоняется при запуске; нужен
  общий доменный валидатор.
- **Ключ LLM на HITL-resume.** Ключ живёт только в памяти сессии: после
  рестарта UI/worker пользователь вводит его заново. Альтернатива — хранить в
  защищённом виде до терминального статуса — продуктовое решение, не дефект.
- **Живой E2E провайдерного пути.** E2E использует fake worker; сценарий
  «добавить провайдера → ключ → модель → запуск → `app.runs.provider/model`»
  не покрыт и требует живого ключа.
- **`rx.data_list` вместо самописных пар «подпись — значение».** Решили не
  внедрять: текущие пары несут ARIA-связи и проверены визуальными эталонами,
  замена DOM без функциональной выгоды. Решение пересмотреть, если появится
  требование единой семантики списков.

### Явно не делать

- Строить отдельный чат на каждую специализацию как главную навигацию.
- Drag-and-drop Kanban до определения объектов и переходов.
- Публиковать наши инструменты как MCP-сервер.
- Давать агенту управление настройками, MCP-грантами, ключами провайдеров и
  share-ссылками: это конфигурация безопасности, а не контент, — такие действия
  остаются за пользователем в UI.
- Переписывать persistence на ORM или Alembic без срабатывания триггеров из
  [src_infrastructure_persistence](../arch/src_infrastructure_persistence.md).

### Старт линии платформы

Вынос движка из прикладного продукта в публичную базу зафиксирован
[ADR-0001](../adr/0001-engine-extraction.md): границы вынесенного, имена
(`sisyphus-platform`), что осталось за пределами базы и правила дальнейшей
анонимизации. Прикладные домены исходного продукта удалены из домена,
application, persistence и UI; база поставляет абстрактный agentic workspace —
durable runs, HITL, память, цели, conversation sharing, пользовательские MCP,
веб-поиск, голосовой ввод, поддержку и наблюдаемость Phoenix.

### Синк 2026-12-17 (снапшот `sisyphus@e8f381b`)

Перенос движковых изменений источника в платформу (96 коммитов после
`7db5020`; статус — завершён 2026-12-18: локальные гейты `make check`,
integration на PostgreSQL и UI-приёмка зелёные; детали — `CHANGELOG.md`).
Перенесено: движок (API `/api/v1` с Bearer/CLI-токенами, фоновые
исследования, screening, обновления HITL/квитанции `approval.resolved`,
reasoning-стриминг, tool search и раскрытие скиллов, graceful degradation,
миграции `250/260/270`, i18n-ключи, coverage floors), бампы фреймворков
(Reflex 0.12.0 и агентный стек) и обновлённая документация (`docs/arch`,
`docs/reference`, `docs/user`, реестр `docs/README.md`). Исключено:
прикладные домены, спеки, скиллы, UI-секции и документация исходного
продукта, не входящие в платформу; провенанс — только ADR-0001 и
genesis-раздел `CHANGELOG.md`. Сохранены платформенные переименования
(`context_ref`, `allow_data_egress`, `product_tools`, `storage_backend`,
`task.*`/`communication.*`, агенты `assistant`/`support_assistant` и
системный `research_assistant`) и 6 видимых секций навигации с добавленной
секцией `research`.

### Догон 2026-12-18 (7 коммитов `sisyphus@e8f381b..977243c`)

Синхронизированы новые коммиты источника после снапшота `e8f381b`
(`977243c9bcfee548619848d312014c7d05eb402a`). Перенесено: sandbox-воркеры
`code_worker`, `data_analyst`, `doc_analyst`, benchmark-only
`integration_worker` и их typed-tools (`run_playwright`, data/doc tools,
base64 runner), проброс `allow_shell_execute` субагента в tool policy;
фабрика `web_access.py`, generic `web_search`/`fetch_page`, PinchBench
wrapper v2, адаптеры GAIA2/tau2, CLI-шимы `gws`/`gh`, dev-UI bench;
Dockerfile sandbox и документация (`docs/arch`). Локальные адаптации:
`PublicWebPort`/DTO из `application/search`, `tool_catalog.py` (каталог инструментов
платформы), спеки `assistant`/`research_assistant` в тестах,
нейтральный текст tracing-теста. Исключено: прикладные домены источника, не
входящие в платформу, и его незакоммиченный WIP (capabilities/selection/queue
и др.). Статус — завершён 2026-12-18: локальные гейты (`make check`,
integration, E2E, визуальный эталон), независимые ревью и CI 12/12 зелёные.

### Промпты и разделения агентов (сверка 2026-11-24, HEAD 981a661)

Системные промпты живут в `src/agent_core/prompts/system/*.md`
(frontmatter `name/version/description`, loader fail-closed) и подключаются
спеками (`AgentSpec.system_prompt`/`SubAgentSpec.system_prompt`);
`PromptRegistry` и `SkillsMiddleware` — канал доставки. Открытые хвосты,
каждый с триггером:

- **`ui_label`/`ui_starter_*` в `AgentSpec.metadata`** не читаются рантаймом
  (стартеры — i18n-ключи `chat.welcome.starter_*`): кандидат на удаление или
  на переименование в trace-метаданные; док уже отражает фактическое
  состояние.
- **Phoenix-привязка `prompt_trace_context`** к live-пути системных промптов
  остаётся отдельной задачей (см. [src_agent_core_prompts](../arch/src_agent_core_prompts.md)).
- **Поведенческие evals промптов** (paired trials на целевой модели по
  лестнице `prompt-and-skill-architect`) не выполнялись: проверены статикой,
  unit-контуром и drift-guard инвариантов; первый запуск — по решению
  владельца на живом стенде (qwen3:8b + mistral-large).
- **Поведенческие evals продуктовых скиллов** (`structured-plan`):
  доставка проверена сквозным unit-тестом (секция скиллов в системном
  промпте) и контрактами формата/layout/инструментов, но paired
  baseline/candidate на целевой модели не запускались
  (DELIVERED_UNEVALUATED). Метрики для триала — activation (`read_file`
  скилла в трейсе до целевого инструмента) и outcome (grounded-цитаты с
  первой попытки, unknown вместо догадки).

## DB-план (ADR-DB-001): прогресс

Обоснование варианта 2, оценка нагрузки, отклонённые альтернативы и исходные
риски — [ADR-DB-001](adr_db_001.md); актуальные статусы рисков — в его шапке.

**Закрыто:** WP0.3–WP0.6, WP1.1–WP1.6, WP2.1–WP2.3, WP3.1–WP3.4; доказательства —
коммиты в ADR и `docs/arch/` (persistence, deployment), статусы рисков — шапка
ADR. Остаются только следствия, которые нельзя восстановить из кода:

- **LangGraph живёт в схеме `langgraph`.** Копии в `public` запрещены, startup
  fail-closed при открытии пула не пускает процесс с копией.
- **`/readyz` сверяет head ledger** с `db/migrations`; каталог данных —
  `db/catalog.toml` (50 таблиц: 44 `app.*` + 6 `langgraph.*`), сверка —
  `scripts/db/db_catalog.py --check`.
- **Удаление не восстанавливается из копии:** append-only реестр удалений пишется
  fail-closed до `delete_user_data`, `scripts/db/replay_deletions.py` обязателен
  в `db_restore.sh`.
- **`message.delta` не живут после терминала:** их удаляет терминальная
  транзакция; `app.run_events` — транспорт, долговременная копия ответа —
  `app.messages`.
- **Checkpoint-resume:** первый обрыв с непотраченной попыткой возвращает запуск
  в `accepted` с маркером `checkpoint_resume`, worker продолжает граф через
  `astream(None)`; после лимита — `interrupted`.
- **Финал без потерь:** недоступность БД в `PostgresRunFinalizer` —
  `RunFinalizeUnavailableError`, повтор с backoff, пока жив lease; после окна —
  reconcile.
- **Окно истории 40/20** задано в `config/agents.toml`; retention чекпоинтов
  равен 6 месяцам разговора (`purge_inactive_conversations`,
  `purge_old_checkpoints`).

Осталось из ближайшего:
- **WP0.7 периметр Phoenix**: контракт и процедура LAN-проверки
  в [security](../arch/security.md), contract-тест prod-like; фактическая
  проверка с другого хоста — release gate по релизному чек-листу выше.
- **Release gate (при появлении production)**: WP0.1/0.2 (HA/PITR,
  синхронный standby, бэкапы по расписанию, production-drill), повторный
  замер checkpoint/durability на production-объёме.

### Фаза 2 — закрыта

Правило: **одно хранилище = порт + один PostgreSQL-адаптер + запись в
`db/catalog.toml` + миграция + интеграционный тест.** Новый `Postgres*` без
упоминания в `tests/integration` валит
`test_every_postgres_adapter_has_integration_coverage`. `InMemory*` и прокси в
`src/infrastructure/persistence` отсутствуют (ratchet = 0), `StorageBundle`
выбирает backend до сборки контейнера, `bind_run_storage` удалён. Оставшиеся
`InMemory*` — доменный двойник в `tests/support/storage`, а не рабочий адаптер.

Срезы 5–6 закрыты: двойники перенесены в `tests/support/storage`,
прокси и `_BaseProxy` удалены, `AppContainer` и `RunStackDeps` типизированы
портами, `storage_backend` показывает backend в runtime status. Contract-бюджеты
`InMemory*` и прокси = 0, тест переключения прокси удалён, интеграционный контур
persistence идёт на реальном PostgreSQL.

Критерий приёмки выполнен: все `Postgres*`-адаптеры покрыты
`pytest tests/integration --require-db`; перечень тестов по адаптерам не
дублируется — инвентарь даёт contract-тест.

### Фаза 3 — закрыта

WP3.1–3.4 закрыты: транзитные дельты не живут после терминала, run- и
memory-задачи идут через общее ядро. Откат — unified-режим включается только
флагом `SISYPHUS_UNIFIED_TASK_WORKER` (по умолчанию выключен): штатный контур —
отдельные `make worker` и `make memory-worker`, unified заменяет их обоих.
Production-подтверждение на реальном объёме — release gate.

### Фаза 4 — по триггерам, не по календарю

Read-only отчёт `scripts/ops/phase4_triggers.py` / `make phase4-triggers`
принимает внешние метрики (`--metrics`); команды, пороги и классификация —
[deployment](../arch/deployment.md). На dev-БД и на synthetic prod-like замерах
ни один триггер не сработал, поэтому партиционирование `app.run_events`,
LISTEN/NOTIFY и внешний UI-state не включаются; production-значения — release
gate, synthetic нельзя экстраполировать на месяц.

### Зафиксированные решения (Q1–Q5)

1. **Q1 «нельзя терять»** — T1: пользовательские данные и их версии, HITL,
   сообщения, память. Прогресс run и ответ LLM регенерируемы: R5/R6 —
   качество, не SLA; фаза 3 — P2.
2. **Q2 production** — пока нет; WP0.1/0.2 и production-замер — release gate.
3. **Q3 checkpoint** — ориентиры 1–10 КБ/шаг, 30 шагов ≈ 0.5–5 МБ, windowing
   ~40 сообщений ≈ 80 КБ; пороги run > 5 МБ / тред > 100 МБ.
4. **Q4 фоновая работа** — сейчас 2 типа; при 3+ за 12 месяцев gate варианта 3
   (DBOS) становится актуальным.
5. **Q5 PII/бэкапы** — старый разговор продолжается с полным контекстом;
   удаление распространяется на бэкапы/PITR через внешний реестр и replay.

## Тестовый контур

Состав гейтов, команды и пороги — `AGENTS.md` §1 и `Makefile` (канон; здесь не
дублируются). Правила, которые нельзя вывести из команд:

- **`tests/integration`** требует `SISYPHUS_TEST_DATABASE_URL`; при `--require-db`
  skip становится fail. Для release — `make check-db`.
- **`tests/e2e`** — прод-сборка Reflex, Chromium, PostgreSQL, порт 8913;
  `make test-ui` передаёт `--require-ui`, где skip = fail. Worker в E2E ограничен
  E2E-пользователем и не делает глобальный reconcile. stdout сервера дренируется
  фоновым потоком: иначе pipe заполняется и страница перестаёт отвечать на
  поздних шагах сценария.
- **`tests/live/`** — opt-in: `SISYPHUS_LIVE_PROVIDERS=1 uv run pytest tests/live -m live -q`.
- **Правила:** regression-first (сначала падающий тест), детерминизм (фейки,
  `httpx.MockTransport`, без платных API), зеркалирование модулей в тестах,
  не пинить версии пакетов.
- **Ключевые зоны:** `tests/unit/agent_core/` (middleware, бюджеты, субагенты),
  `tests/unit/test_run_executor.py` (stream, HITL, usage/cost, goal-predicate),
  `tests/unit/application/` (runs, worker, HITL, queries),
  `tests/unit/ui_reflex/` (проекции, state, follower), `tests/contract/`
  (границы слоёв), `tests/integration/` (PostgreSQL), `tests/e2e/`.

Остаток проверок (подтверждён на `d1d1b58`):

- **Покрытие PG-адаптеров.**
  `test_every_postgres_adapter_has_integration_coverage` ищет имя класса
  подстрокой в тексте `tests/integration`, поэтому упоминание в комментарии
  закрывает проверку. Критерий: поиск инстанцирования `PostgresX(` в
  интеграционных тестах.
- **Порядок миграций.** Guard «новый файл не вклинивается перед применённой»
  живёт в `scripts/db/db_manager.sh`, а
  `tests/unit/infrastructure/test_db_inventory.py` читает строки скрипта.
  Критерий: поведенческий тест — применить N миграций на временной БД, добавить
  файл с меньшим префиксом и получить отказ; текстовые проверки остаются smoke.
- **Ownership и concurrency.** Матрица A/B со сверкой БД уже есть
  (`test_postgres_tenant_isolation.py`: разговоры, запуски, предложения,
  память, MCP, ссылки, удаление аккаунта), барьер — в гонках запусков
  и удалении разговора (`test_postgres_run_races.py`,
  `test_postgres_conversation_delete.py`, `test_postgres_run_store.py`).
  Остаток: снапшот A до и после отказа B для LLM-провайдеров, оценок ответа и
  `web_search_usage`; два независимых пула и
  `asyncio.Barrier` для upsert оценки и claim memory-job. Критерий: отказ B не
  меняет БД A, а параллельные вызовы дают один детерминированный результат.

## Живые провайдеры (ручная приёмка)

1. `make deps`, затем `make check`.
2. Ollama: модель `qwen3:8b-q4_K_M`, эмбеддинги `nomic-embed-text`;
   `check_provider('ollama')` → `available=True`, `model_available=True`.
3. Tool-calling: Hermes-формат, `num_ctx=8192`; при выгрузке слоёв — 4096–6144.
4. Внешний провайдер: ключ в dotenv стенда (`environment/.env.local`),
   `check_provider(...)`, строгая JSON Schema (`additionalProperties: false`).
5. Phoenix: `make phoenix-up`, агент с `todo_list=True` и саб-агентом; спаны
   родителя и саб-агента в одной `session.id`, без упора в `model_call_limit`.

## Доступность (ручной чек-лист)

Глобальные шорткаты (`assets/shortcuts.js`): `Alt+1…8` — разделы, `Alt+N` — новый
чат, `Alt+M` — поле сообщения, `Alt+D` — карточки решений, `Esc` — снять фокус;
подтверждение правок клавишей намеренно не выполняется. Подписи используют 11-й
оттенок Radix (9–10 — фоны, не текст), фокус рисует токен `focus_ring`.

Проверить: полный проход клавиатурой; возврат фокуса из форм/оверлеев; чтение
скринридером навигации и notice; контраст в обеих темах; стриминг не перехватывает
фокус; diff читается последовательно; масштаб 200% и узкий экран.

Остаток: нет axe/pa11y и полного Playwright-теста фокус-порядка; E2E проверяет
только переходы `Alt+…`, фокус поля сообщения и разрешение токенов темы.

## Performance

- Методика: `make perf`, 3 сессии × 9 замеров, медиана медиан; `spread > 50%`
  означает шумную среду и запрещает выводы. Профиль — `cProfile`.
- Baseline (2026-11-01): `worker-tick-memory` 20.5 мс/20 ходов;
  `pg-worker-single-40` 29.6 мс/ход; `pg-worker-concurrent-40` 10.7 мс/ход
  (×2.8 к одному worker'у); `ui-cold-start` ~5.3 с.
- Где время: несколько autocommit-коммитов на ход worker'а и cold start импорта
  UI. Оба требуют структурного решения, не локальной правки.
- Правило: не оптимизировать без профиля и повторяемого baseline.

## Окружение и операции

- Среда разработки: NTFS, CRLF в дереве, `uv.exe`/`make.exe`/`git.exe`, WSL для
  POSIX-скриптов, `psycopg` + `SelectorEventLoop` — `AGENTS.md` §0.1 и §6.
- **Локальный гейт до коммита:** `make check-fast` и git-хук `make hooks-install`;
  хук обходится `git commit --no-verify`. Состав гейтов — `AGENTS.md` §1.
- Ollama: GTX 1660 Ti Max-Q 6 GB, `qwen3:8b-q4_K_M`, `num_ctx` 4096–8192,
  `LLM_OLLAMA__NUM_PREDICT=1024`, `LLM_OLLAMA__REASONING=false` (иначе thinking
  съедает лимит и `content` пустой). Первый вызов после загрузки — до ~2 минут,
  далее `keep_alive=30m`.
- Безобидные предупреждения: `Missing tracer for spans` (Phoenix выключен),
  `Video dependency probe failed` (optional `[video]`).
- Dotenv стенда — `environment/` (`.env.local` не в git); справочник значений — `environment/.env.local.sample`, prod-шаблон — `environment/.env.prod`, данные поставки — `config/*.toml`.
- База: `make db-up` → `make db-setup` (init + migrations + cron + status),
  `db-cleanup` — retention вручную, `db-verify` — офлайн-проверка раскладки SQL.
  SQL-файлы живут в управляемой раскладке `db/` с числовыми префиксами.
- **Весь стек одной командой:** `make up` (`python -m scripts.dev.dev_stack`):
  поднимает Postgres, Phoenix (если `PHOENIX_ENABLED`), применяет схему, запускает
  worker, memory-worker и UI, ждёт готовности и держит процессы до Ctrl+C. Каждая
  попытка пишет свой лог `logs/<имя>.<метка>-<pid>.log`, а `logs/worker.log`,
  `logs/memory-worker.log` и `logs/ui.log` — общие хвосты: они только дописываются,
  с заголовком `=== запуск … (PID …) ===`, поэтому повторный запуск не стирает лог
  живого процесса. Готовность, классификация отказа worker'а и сбой сборки UI
  читают лог своей попытки, а не общий хвост. Флаги `--no-phoenix`,
  `--skip-setup`, `--no-worker`, `--dry-run`,
  `--check`, `--timeout`. UI при старте всегда собирает прод-фронтенд (Reflex не
  умеет пропускать сборку), а prerender на Windows иногда рвёт соединение с
  собственным preview-сервером: падение сборки повторяется один раз, лог первой
  попытки — `logs/ui.<метка>-<pid>.build-failure.log`. Занятый порт 8913
  проверяется до сборки, дочерние логи пишутся в UTF-8. Если стек уже работает,
  второй worker не берёт advisory lock: запуск сообщает «уже запущен», проверяет
  ответ UI и выходит с кодом 0, не останавливая процессы живого стека; мёртвый UI
  при занятой БД — отказ, а не успех.
- **Prod-like стенд:** `docker compose -f compose.prod-like.yml up -d --build`
  поднимает `postgres-app`, `postgres-phoenix`, PgBouncer (transaction mode,
  prepared statements), migrate, UI, два run-worker'а (`ALLOW_MULTIPLE=true`),
  memory-worker, Phoenix и NGINX с self-signed TLS на `https://localhost:8443`.
  Phoenix закрыт TLS-прокси `phoenix-tls`, auth включён; app экспортирует
  `https://phoenix-tls:6006` с CA-сертификатом. Release-роль
  `sisyphus_migrator` делает DDL, runtime `sisyphus_user` получает только DML.
  Ollama должен быть доступен хосту (`host.docker.internal:11434`); пароли —
  dev-дефолты. Проверено: `/readyz` 200, оба worker'а в multi-режиме,
  перезапуск PgBouncer восстанавливает пул, kill одного worker'а не
  останавливает второй, runtime DDL запрещён, OTLP-спан дошёл до Phoenix.
  Нагрузочный override — `compose.loadtest.yml`; он скрывает реальные worker'ы
  профилем `loadtest-disabled` и добавляет фейковые executor'ы + loadgen.
- **Контейнеры:** `docker build --target worker -t sisyphus-worker .`,
  `--target memory-worker -t sisyphus-memory-worker .`,
  `--target migrate -t sisyphus-migrate .` и `--target ui -t sisyphus-ui .`.
  Worker запускает Chromium под non-root
  (проверено); UI содержит `docs/user`, HEALTHCHECK на `/healthz`, компилирует
  frontend на сборке и пересобирает bundle при старте без сети (Bun прогрет).
  `SISYPHUS_BACKEND_HOST=0.0.0.0` уже задан в образе; с `APP_ENV=prod` и живой
  БД `/readyz` отвечает 200, `auto_setup=false`.
- **Phoenix — отдельное хранилище.** Это не Postgres приложения: по умолчанию
  SQLite (`sqlite:////mnt/data/phoenix.db`) в собственном volume
  `sis-phoenix-data`; при старте видны SQLite-миграции, а на диске появляется
  `phoenix.db`. Postgres для Phoenix допустим только как отдельная БД/инстанс;
  совпадение с `DATABASE_URL` проверяет `scripts/dev/dev_stack.py --check`.
  Образ зафиксирован по digest (обновление — осознанный шаг; переопределяется
  `PHOENIX_IMAGE`).
- **Локально auth Phoenix выключен** (`PHOENIX_ENABLE_AUTH=false`): в актуальном
  образе он включён по умолчанию, и OTLP-ingestion без ключа получает 401.
  В production auth включают и выдают приложению `PHOENIX_API_KEY`.
- Postgres для разработки слушает только loopback (`127.0.0.1:5432`).
- **Аудит проекта:** `make audit` = pip-audit (runtime и dev) + OSV (Python и
  npm) + SBOM; отдельные виды — `audit-deps`, `audit-deps-all`, `audit-osv`,
  `audit-sbom`, `audit-perf`, `audit-mutation`. Артефакты и `summary.md` —
  `logs/devtools/audit/`, чистка — `audit-clean`; список проверок —
  `audit-list`. Реализация — `devtools/audit`, CI —
  `.github/workflows/audit.yml`.
- **Frontend-фиксы:** `katex` закреплён override до `0.18.11`
  (CVE-2026-103923, prototype pollution в KaTeX обходил trust-ограничения).
  `minimatch@10.2.6` (CVE-2026-118764) принят как риск: он только в сборке
  React Router, а override на 11 ломает route config.
- **Спаны в Phoenix локально не маскируются** (`mask_spans = false`): значения
  вида `__REDACTED__` мешают отладке. Production-профиль
  (`config/tracing.prod.toml`) возвращает маскирование, плюс инвариант не даёт
  запуститься с выключенным маскированием. Локально тексты промптов и ответов
  пишутся в спаны (`capture_content = true`); production оставляет их скрытыми.
- **Образ Phoenix** — `arize-phoenix-v21.0.0` (зафиксирован digest).
- **Python-пакет `arize-phoenix` — 21.0.0**, как и образ, но ставится отдельно
  (`uv pip install arize-phoenix==21.0.0`) только для локального `autostart`:
  extra удалён, потому что пакет капит `anthropic<2` и держал SDK на 1.x
  (сверено 2026-11-29). Runtime-экспорт — `arize-phoenix-otel`. Вместе с ним `mcp`
  обновлён до 2.x: клиент переведён на `streamable_http_client` +
  `create_mcp_http_client`, пагинацию через `PaginatedRequestParams` и
  snake_case-поля SDK (`input_schema`, `next_cursor`, `structured_content`,
  `is_error`). Интерактивный `InputRequiredResult` вне политики инструментов и
  возвращает ошибку вызова.

## Harness: принципы и eval

Не откатывать:

1. Model-family адаптация (`HarnessProfile`: Hermes для Qwen3, strict JSON для
   Mistral, запрет tools для Codestral, `strip_think_tags`).
2. Composition root без глобальных middleware: свежие экземпляры на агента.
3. Privacy-guard fallback: локальная модель не уходит в облако без
   `allow_external_fallback`; у субагента своя пара primary/fallback.
4. Двухслойная защита ФС/shell (`excluded_tools` + `AgentToolPolicyMiddleware`),
   `filesystem_mode='read_only'`.
5. Durable run-core + worker: запуск и HITL переживают рестарт, PII-вход
   удаляется.

Eval:

- `tests/fixtures/harness_eval_cases.json` + `tests/unit/test_harness_eval_cases.py`:
  классы `read/update/approval/degraded/limit/loop/injection/memory/
  tool_down_optional/tool_down_required`; тест запрещает неизвестные предикаты.
- Детерминированные прогоны: memory-кейсы — runtime, остальные — unit/
  fault-injection.
- Ручной LLM-протокол: фиксированные model/harness version, бюджет, 3 повтора;
  success/partial, violations, interventions, tokens, wall-clock, cost per success;
  LLM-judge только для субъективной части.

## Git и процесс

Коммиты, CRLF-шум и параллельные workstreams — `AGENTS.md` §7; правила
документации — `docs/README.md`. Здесь остаются только решения по текущим
задачам.

**Закрыто:** бюджет ожидания E2E-стека — 300 с при измеренной холодной
prod-компиляции ~105 с (`tests/e2e/test_reflex_worker_acceptance.py`,
`_SERVER_STARTUP_TIMEOUT_SEC`, коммит `0835467`); бюджет покрывает сборку
фронтенда с запасом.

**Припарковано (процесс, не готовое правило):**
- После вердикта ревью «требует доработки» повторный проход идёт по диффу
  исправлений, а каждая новая находка закрывается regression-тестом, который
  падает на старом коде.

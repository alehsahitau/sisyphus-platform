# Remediation: глобальный аудит 2026-11

**Снимок аудита:** `60e2605` (2026-11-27). **Статус на:** 2026-11-29.
**Правило статуса:** «закрыт» — только при regression/contract-тесте, который
падает без фикса; иначе «частично», «принято» или «отложено».
**Срез доказательств:** `2026_11_global_audit.md` (снимок `60e2605`) удалён,
история — в git.

**Сверка 2026-12-21:** Python 3.14.10 — единственный поддерживаемый
интерпретатор; `mypy`/`typings/`/`ty-baseline.json` удалены, type-check — `ty`
strict full-scope (blocking); распилены `WorkspaceState`/UI-компоненты/
`projection/chat.py`/`run_repository_postgres.py`, внедрены `module_size`
(порог 1000, `MONOLITHS` пуст) и typed `AppContainer`; добавлены миграции
`271`–`273`, maintenance checksum-ledger, `retention_lag`, `sqlglot` db-verify
и L1/L2/L3 observability lint. Ниже — исходный статус среза и что осталось.

## 1. Закрыто

| ID | Что сделано | Доказательство | Коммит |
|---|---|---|---|
| B-01 | `degraded` для любого side-effect инструмента; набор инъектируется из composition root | `test_run_executor.py`, `test_agent_core_tool_names.py` | `79e8979` |
| B-02 | `MCPTimeoutError.started` → `unknown_outcome/retryable=False`; иначе `unavailable/retryable=True` | `test_mcp_client.py` | `79e8979` |
| B-03 | Перерегистрация harness откатывается к снимку базы; удалённые middleware не остаются | `test_harness_profiles.py` | `79e8979` |
| B-04 | `retryable_tools` валидируется по side-effect набору; в ядре нет продуктовых имён | `test_agent_core_tool_names.py` | `79e8979` |
| B-07 | `openai_responses`: `store=False` + `include=['reasoning.encrypted_content']` | `test_user_models.py` | `79e8979` |
| H4 | `delegation.interrupt` в `EventKind`; обратный контракт bridge-событий | `test_agent_core_tool_names.py`, `test_event_catalog.py` | `79e8979` |
| A-01 | Внутренний сбой approval — `InternalApplicationError`, не 422 | `test_hitl_decisions.py` | `79e8979` |
| A-02 | Требование снято вместе с удалёнными прикладными доменами при выносе движка | — | — |
| A-05 | Механика требований и покрытия снята при выносе движка (не входит в платформу) | — | — |
| I-3 | Единые `ONE_DAY_TTL`, `MAX_URL_CHARS` | затронутые unit-тесты | `79e8979` |
| D-01 | `:focus-visible` восстановлен; composer сохраняет исключение | `test_design.py`, `test_floating_surfaces.py`, E2E `test_chat_field_has_no_focus_ring` | `947358d` |
| D-02 | `messages` → backend-only `_messages`; `timeline` — единственная wire-репрезентация | `test_state_and_components.py` | `947358d` |
| D-05 | Ключ идемпотентности сбрасывается при отказе | `test_send_regenerates_idempotency_key_after_refusal` | `947358d` |
| D-06 | Chat и workspace отправляют только выбранный LLM-ключ и токены активных MCP-серверов | `test_llm_state_privacy.py`, `test_mcp_state_privacy.py` | `947358d` |
| D-07 | Единая карта статусов для чата и истории | `test_run_status_map.py` | `947358d` |
| H1 | `GoalView` с `can_start/can_decide/can_cancel`; UI не дублирует переходы | `test_goal_view.py`, `test_goals_state.py` | `947358d` |
| D-09 | Мёртвая ветка навигации и двойной загрузчик удалены | `test_navigation_loads.py` | `947358d` |
| D-13 | «Обновить» грузит текущий раздел, а не 12 запросов | `test_navigation_loads.py` | `947358d` |
| D-14 | `role`/`aria-live`/`data-notice` у callout | `test_review_screen.py` | `947358d` |
| E-01 | `coverage-db` измеряет persistence: 82.92% на unit+contract+integration | `Makefile`, CI `coverage-db` | `a36f1e9` |
| E-04 | Порог покрытия 75 един в `Makefile`, `pyproject.toml` и CI | CI job `coverage` | `a36f1e9` |
| E-05 | Chromium-тесты в browser-контуре, не выпадают из гейтов | `make test-ui`, `browser-acceptance` | `a36f1e9` |
| E-07 | `pytest-timeout` + `timeout=300` (thread, func-only) | `pyproject.toml`, probe | `e6afbcc` |
| E-08 | Смена API Reflex — `fail`, не `skip` | `test_runtime_annotations.py` | `a36f1e9` |
| E-09 | `schema` job с `--require-db`, skip = fail | CI job `schema` | `a36f1e9` |
| E-10 | Отсутствие TTF-шрифта — `fail`, не `skip` | снято при выносе движка (экспорт документов вне базы) | — |
| C-01 | `db-cleanup` вызывает все purge; checkpoint-retention 6 месяцев как pg_cron | `test_db_inventory.py`, `db_manager.sh` | `a36f1e9` |
| C-02 | `purge-soft-deleted-conversations-7d` в unschedule-списке | `db/maintenance/010_retention.sql` | `a36f1e9` |
| C-05 | Индекс `runs(conversation_id, created_at DESC)` | миграция `230_query_indexes`, `EXPLAIN` | `a36f1e9` |
| C-06 | Частичный индекс `conversations(deleted_at)` | миграция `230_query_indexes`, `EXPLAIN` | `a36f1e9` |
| C-07 | `umask 077` для дампов БД | `db_backup.sh`, `db_restore.sh` | `a36f1e9` |
| C-08 | Секреты и `.bak` — `0600`; plaintext-копия удаляется | `test_secrets_script.py` | `a36f1e9` |
| I-1 | Тайминги memory-worker в `MemoryConfig` (`MEMORY_WORKER_*`) | `test_memory_worker_entrypoint.py` | `a36f1e9` |
| F-1 | Фактическое направление зависимостей `agent_core` + contract-тест | `test_clean_architecture_contracts.py` | `fd4cc06` |
| F-2 | Два битых пути в `AGENTS.md` | проверка ссылок | `fd4cc06` |
| F-3 | i18n: 1116 ключей, RU 88 276 Б, EN 64 195 Б, goals/notifications | `test_i18n.py` | `fd4cc06` |
| F-4 | Ledger и дата drill привязаны к снимку | `deployment.md` | `fd4cc06` |
| F-5 | Правило имён `src_application_*` уточнено | `docs/README.md` | `fd4cc06` |
| I-4 | `config.md` и `_CLASSES`: Storage/RunExecution, harness-поле | `test_config_files.py` | `fd4cc06` |
| I-5 | Удалён orphan `UiConfig.focus.offset` | `test_ui_config.py` | `fd4cc06` |
| G-CVE | `opentelemetry-api 1.45.2` закрывает CVE-2026-126360 | `pip-audit` | `e6afbcc` |
| G-W0 | Patch-волна зависимостей, `pytest-timeout`, constraint-dependencies | `uv.lock`, `make check` | `e6afbcc` |
| G-W1 | Массовая волна: deepagents 0.7.43, langchain 1.5.2/core 1.8.5, langgraph 1.2.24, playwright 1.65.2, boto3 1.44.13, av 18.1.1; outdated 80 → 11 | `make check`, integration 179, pip-audit | `64a5739` |
| G-W2 | Reflex 0.11.0, anthropic 2.14, redis 8.2; снят extra `phoenix-local` | `test-ui` 30+4, `make check` 3248 | `a541a47` |
| G-av | Граница `av<19` и корректный комментарий | `pyproject.toml`, `src_infrastructure_speech.md` | `e6afbcc` |
| H3 | `MarketDataPort` удалён (нет адаптера и потребителя); steering — `RunSteeringPort` + `isinstance`, строковая проба запрещена contract-тестом | `test_every_declared_port_has_consumer`, `test_no_string_probe_of_declared_port_capability`, `test_steer_ignored_by_executor_without_steering_capability` | `f0ec6e8` |
| H5 | Payload типизирован по `EventKind`: `TypedDict`, `EventPayload`, `PAYLOAD_TYPES`; contract-тест ключей | `tests/contract/test_event_payloads.py` | `a4b9a96` |
| D-04 | Производные списки убраны из wire (11 → 4 источника); чистая логика в `workspace/derivations.py` | `test_workspace_wire_state.py`, `test_workspace_derivations.py` | `eebb2fc` |
| C-04 | Текст `run_messages` обнуляется в терминальной транзакции; `purge_run_messages` удаляет строки через сутки | `test_postgres_run_queue.py`, `test_run_queue.py`, `test_lifecycle.py` | `b585bcd` |

## 2. Частично

| ID | Что закрыто | Что осталось |
|---|---|---|
| H2 | `GoalView` закрывает goals; UI больше не мапит цель через `Any` | Остальные read-запросы (`User` и др.) возвращают домен |
| H6 | Направление внутри `agent_core` закреплено тестом | Общий цикл-тест по всем слоям не обобщён |
| E-02 | `coverage-db` показывает persistence; parity-контур четырёх самых рискованных портов (`RunRepository`, `ConversationRepository`, `MemoryRepository`, `UserMCPRepository`) исполняет один сценарий на фейке и PostgreSQL (`test_port_parity.py`, `6318715`) | Остальные порты и конкурентные гонки вне parity |

Parity-контур нашёл расхождение адаптера, не исправленное в этом срезе:
`PostgresRunRepository.transition` после неудачного `UPDATE` возвращает запись,
если запрошенный статус уже достигнут, не проверяя `worker_id`/`attempt`
(`src/infrastructure/persistence/runs/run_store_postgres.py`, ветка
идемпотентного повтора). InMemory-фейк в той же ситуации отдаёт `None`, то есть
fail-closed. Порт требует проверки попытки, поэтому это кандидат на решение
«повтор разрешён только владельцу попытки»; ожидание parity-теста под него не
подгонялось.

## 3. Отложено с причиной

| ID | Причина |
|---|---|
| B-05 | Усиление prompt-injection требует отдельного контракта изоляции блоков |
| B-06 | Замена суммаризатора — продуктовый обмен: теряется offload истории |
| B-08 | Wall-clock дедлайн меняет семантику бюджета и требует нагрузочной проверки |
| B-09 | Кэш registry с `tracing`/`model` требует ревизии жизненного цикла handle |
| B-10 | Проверка длительности аудио до инференса требует PyAV-пути и теста CPU-нагрузки |
| B-11–B-16 | Классификация 4xx, backend субагента, config-дубли, `stream_default`, doc `tool_call_limit`, loop-guard |
| C-03, C-09–C-15 | Нужны продуктовые/эксплуатационные решения: advisory-ключи, TLS S3, scrypt, DSN в argv |
| D-03 | Закрыт 2026-12-21: `WorkspaceState` и UI-компоненты распилены на substates/секции-фасады, `module_size`-гейт активен |
| D-11, D-12 | 32 мёртвых i18n-ключа и токены — отдельная чистка со snapshot-тестом |
| E-03, E-06, E-11, E-12 | Слабый contract адаптеров, `match=` в 225 `pytest.raises`, E2E reconnect, ownership-snapshot |
| H7, H10, H11, H13 | Фасад runtime, barrel persistence, адаптер памяти, `Any` в composition root |
| I-2, I-6–I-8 | `RunExecutionConfig` → `BaseAppConfig`, UI-литералы, шаблон env, двойные флаги |
| F-6 | Дубли `AGENTS.md`↔skills↔docs и split `deployment.md`/`src_ui_reflex.md` |
| Остаточные блокеры | `av 19` ломает `faster-whisper` (закреплён `av<19`), `python-dateutil 4` держит `botocore`, `uuid-utils 1` держит `langsmith`, `tenacity 9.2` держит `google-genai`; Python 3.14.10 — единственный поддерживаемый и проверяется CI |
| Отложенные прикладные домены | Roadmap по решению владельца: механика и расчёт остаются за пределами платформы (H3) |

## 3.1 Performance baseline

Снят на изолированной `sisyphus_perf` без живого worker'а (2026-11-29):
`projection-chat-1k` 17.46 ms, `doc-extract` 51.50 ms, `pg-container-build`
143.20 ms, `ui-cold-start` 6510 ms, `pg-turn-accept` 678.89 ms,
`pg-journal-write-200` 13.40 ms, `pg-worker-single-40` 2756.90 ms,
`pg-worker-concurrent-40` 1093.27 ms, `pg-snapshot-poll` 2.06 ms. Разброс
6–27%; production-объём и нагрузочный профиль не проверялись.

## 4. Гейты на финальном снимке

| Контур | Команда | Результат |
|---|---|---|
| Быстрый гейт | `make.exe check` | 3275 passed, 2 skipped, coverage 77.79% |
| Покрытие с БД | `coverage-db` | 3462 passed, 2 skipped, coverage 83.19% |
| Браузер | `make.exe test-ui` | 30 E2E + 4 Chromium, exit 0 |
| Промежуточный браузер | `make.exe test-ui` до фиксов | 2 failed, 28 passed (composer ring, history refresh); повтор зелёный |
| Мутации | `make.exe audit-mutation` | 16.9% all / 38.5% runtime-only; артефакт перезаписан, нужен повтор |
| Зависимости | `pip-audit` | уязвимостей нет; outdated 107 → 11 |
| Схема | `db_manager.sh status` | 61 SQL, ledger 62 |
| Structure | `project_structure.py --fail-on violations` | 0 нарушений, exit 0 |

Не запускались: live-провайдеры, production-объём, нагрузка, restore drill,
OSV (SSL), cross-browser, axe. `make check-all` одной командой не запускался:
`check`, `coverage-db` и `test-ui` выполнены раздельно на одном содержимом HEAD.

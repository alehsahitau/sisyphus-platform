# Remediation аудита качества 2026-12

> **Актуализация 2026-12-28 (HEAD `e5eb185`).** Документ фиксирует
> исторические волны 1–3 и срезы 2026-12-19; текущие факты уточнены по месту:
> все CI-jobs на 3.14.10, type-check — `ty==1.5.0` blocking full-scope, `mypy`
> в проекте отсутствует, `reflex.lock` — `react-router@8.5.5`/
> `@react-router/*@8.5.5` и `ws@8.23.0`. Prebuilt-фронтенд используется
> `make up`/E2E, Docker остаётся legacy (backend-only образ — backlog).

Волна 1 (2026-12-07) аудита качества исходного продукта (срезы trust и
operations хранятся в его истории). Статус «закрыт» — только при
regression-тесте, падающем без фикса; все ссылки — по символам,
снимок волны — коммиты ниже. Строки о механиках, не входящих в платформу,
удалены вместе с ними при выносе движка.

## Закрыто в волне 1

| Пункт (срез) | Фикс | Regression-доказательство | Коммит |
|---|---|---|---|
| B-02/B-03 дедуп кандидатов памяти (trust) | `propose_memory`/`propose_procedure` передают `run_id` как `source_segment_id` | `test_memory_procedural.py`: повтор в run → один кандидат, разные run → два (красные до фикса) | `629b282` |
| C-01 потеря `side_effect_tools` (trust) | финальная регистрация спек стартует от смонтированной, инъекция сохраняется | `test_agent_capabilities_contract.py`: контейнер ⊇ `side_effect_tool_names()`; негативный «retryable с side-effect валит сборку» (красный до) | `01602a8` |
| C-02 `TOOL_CRITICALITY` неполон (trust) | разметка `search_memory`/`propose_memory`/`propose_procedure` и support-инструментов | тот же контракт: bundle ⊆ каталог | `01602a8` |
| C-03 список HITL-исключений (trust) | `HITL_EXEMPT_SIDE_EFFECTS` с обоснованием каждого имени | тот же контракт: side-effect == `interrupt_on` ∪ exempt, закрыто | `01602a8` |
| C-04/F2 фантомные required (trust) | `with_required_tools` фильтрует глобальные required по bundle агента | тот же контракт + `test_support_tools.py` | `01602a8` |
| O1 причина `history_write_failed` (trust, план) | ключ в обеих локалях и в `_DEGRADED_REASON_KEYS` | `test_projection.py` ru/en (специфичный notice, не «предохранитель»); `test_degraded_catalog.py` | `aadf08f` |
| C-09 полнота degraded-каталога (trust) | единый реестр `DEGRADED_REASONS` в `runs/dto.py` | `test_degraded_catalog.py`: продюсеры == карта == каталоги ru/en | `aadf08f` |
| O3 неизвестный статус (trust, план) | нормализация в `failed` + WARNING с `run_id`/исходным значением | `test_projection.py` (статус `paused` → `failed`, не «готов») | `aadf08f` |
| O2 двойной INFO удаления (план) | store-лог понижен до DEBUG | `test_conversation_deletion.py`: caplog — ровно одна INFO | `aadf08f` |
| O4 остаток: unit спана (план) | — (код был в `dadc0c4`) | `test_run_span_error.py`: `run.error_code` при `failed` | `132b013` |
| B-07 steer_limit (trust) | — | `test_worker.py::test_steer_limit_fails_run_and_redacts_queue` | `132b013` |
| B-08/X-09 граница 1000/1001 (trust) | — | `test_run_queries.py`: 1001 событие, хвост курсором без потерь/дублей | `132b013` |
| CI coverage-db: env-зависимый memory-guard | тест фиксирует env через `monkeypatch` | зелёный и с `DATABASE_URL`, и без (проверено обоими режимами) | `132b013` |
| CI ty: 8 диагностик support-кода | union-narrowing в `support_tools.py`, `ClassVar` по базовому типу в `config/support.py`; baseline не тронут | `make typecheck-ty` — All checks passed | `132b013` |
| D1 формулировка drill-knob (operations §11-1) | `deployment.md`: без knob drill падает, не «шумит» | исполненные прогоны 2026-12-06: с knob PASS RTO 9.46 с; без — FAIL | `132b013` |

Процессные: правило снимка аудита — `AGENTS.md` §8 (ссылки по символу,
line-номера один раз с SHA, «дерево == HEAD» только по `git diff <SHA>`);
guard `git:index` в devtools doctor (статус `warn`) — 60b349f; устаревший
индекс разряжен до пустого `git diff --cached HEAD`.

Гейты волны: `make check` 3395 passed / coverage 78.18%; db-gate
`--require-db` 190 passed; `reflex-compile` ok; `test-ui` 31 + 4 passed.

## Волна 2 (2026-12-07)

| Пункт (operations/trust) | Фикс | Regression-доказательство | Коммит |
|---|---|---|---|
| §11-5 N+1 batch | `get_decisions(proposal_ids)` и `list_tools_for_servers(server_ids)` — один запрос; паритет in-memory двойников | counting-фейки: N=2..5 → ровно 1 batch-обращение (красные до); integration 28 passed | `d9d646e` |
| §11-7 поля наблюдаемости | граничный ERROR `loop.py` несёт `worker_id`/`attempt`/`run_id`; `fail_envelope` — `tool_name`+`run_id`; INFO входа/выхода с `user_id` (без PII); CAS-отказ `mark_failed` → WARNING | caplog/extra-тесты (94+111 passed); logout-успех получает INFO, сбой `resolve` → 503 «отзыв не подтверждён» | `ceac386` |
| §11-4 retention-lag | 11 purge-функций: занятый lock → `NULL`, `0`/N — выполнено; легенда SQL, `db/AGENTS.md`, arch-док и план синхронны | lock-тест красный на старом `RETURN 0` → зелёный; integration 38+24 | `d024ac7` |
| trust §6.9 окно reconcile | — | fresh-терминал → вход удалён; 8 дней → ждёт purge | `d024ac7` |
| §11-6 round-trip `list_claimable` | test-only счётный прокси-пул | N=1 и N=10 → ровно 1 `execute`; счётчик доказан красным probe | `c2b0ed0` |

Гейты волны 2: `make check` 3406 passed / coverage 78.28%; db-gate
`--require-db` 193 passed; `reflex-compile` ok; `test-ui` 31 + 4 passed.

Остаточные риски (записаны, не дефекты): `tool_name` в `fail_envelope`
определяется по кадру стека — под LangChain-обёрткой production-стек не
воспроизводился (unit-покрыт; при смене обёртки доработать
`_calling_tool_name`); logout при сбое `resolve` → 503 — сценарий покрыт
unit, integration не добавлялся; коллизия advisory-ключей `(72401, 11–14)`
между `010` и `030` — долг в `db/AGENTS.md`; round-trip-тест ловит
Python-N+1, реверс CTE внутрь одного statement стражем плана не является.

## Волна 3 (2026-12-07)

| Пункт (tracker/audit) | Фикс | Regression-доказательство | Коммит |
|---|---|---|---|
| Коллизия advisory-ключей + NULL-контракт (долг `db/AGENTS.md`) | 030-функции → ключи `(72401, 16–19)`, диапазон проверен grep'ом по `db/`,`src/`,`scripts/`,`tests/`; 030/050 при занятом ключе → `NULL`, законные `RETURN 0` сохранены; легенды SQL и `db/AGENTS.md` синхронны | lock-тесты на фактических ключах (3 красных на старых функциях → зелёные); статический тест попарной уникальности ключей и NULL-ветвей; guard release-ключа расширен до 1–19 | `080362f` |
| Страж плана `list_claimable` (operations §11-6) | SQL извлечён в `_LIST_CLAIMABLE_SQL` (текст не изменён); EXPLAIN-страж: `WITH RUNNING` в тексте запроса + агрегат в плане + SubPlan-блоки без агрегата — ассерты не зависят от выбора планировщика | красный probe временным реверсом запроса; устойчивость проверена эмпирически на TRUNCATE+ANALYZE копии БД | `5695652` |
| Logout при сбое `resolve` (остаточный риск волны 2) | — (контракт волны 2) | `test_logout_resolve_failure_reports_503_without_dropping_cookie`: 503, `logout` не вызван, `Set-Cookie` нет; уровень — роут (httpx ASGITransport + фейковый сервис), integration-паттерна ASGI с настоящей БД в проекте нет | `5695652` |

Гейты волны 3 (2026-12-07, дерево включает параллельный split
`WorkspaceState`): `make check` 3419 passed / coverage 78.27%; db-gate
`--require-db` 198 passed. UI-код волны не менялся — `test-ui` не
требовался.

## Документационные пункты (сверка 2026-12-15)

Находки-документация исходного среза trust не имеют regression-теста к тексту
справки (это поставка UI); для них принято исключение из правила «закрыт только
тестом»: статус подтверждён чтением кода и обновлением `docs/user/`.

| Пункт (срез) | Фикс | Доказательство сверки | Коммит |
|---|---|---|---|
| C-11 P1 (trust) | `docs/user/02-chat.md`: микрофон активен (`composer_mic=on`), распознавание локальное (faster-whisper на CPU, аудио не хранится), текст вставляется в поле до отправки; скрепка остаётся `soon`; «Контекст» — поповер, план — вкладка инспектора, добавлен блок «Рассуждения» | `src/infrastructure/config/features.py::FeatureConfig`, `src/ui_reflex/chat/composer_actions.py`, `assets/mic.js`, `src/infrastructure/config/speech.py`, `src/ui_reflex/workspace/components/inspector.py` | — |
| C-13 P2 (trust) | Снято при выносе движка: механика и связанные термины удалены из `docs/user/11-glossary.md` | — | — |

Проверено дополнительно (исправлены ранее, исходный срез не переписывается):
C-12 — `application/tool_events.py::answer_caveat` берёт тексты из каталога
i18n по `locale`; C-14 — `docs/reference/events.md` перечисляет полный
`DEGRADED_REASONS`, включая `unconfirmed_write`.

## Осталось

Технические кандидаты волн 1–3 исчерпаны; документационные C-11/C-13 исправлены
по сверке с кодом 2026-12-15 (принятое исключение без regression-теста),
C-12/C-14 проверены. Открыты только
owner-решения — разделы 7/9 срезов: consent-контур, PII-шифрование, OSV-акцепт
react-router, visual-baselines CI, prebuilt runtime для Docker (backend-only образ
без пересборки frontend при старте; `make up`/E2E уже используют `--prebuilt` с
manifest), retention отозванных shares, клиентская телеметрия. Сверка
2026-12-21: `push:main` добавлен в CI (`.github/workflows/audit.yml`); Python
3.14.10-only, `ty` strict, `module_size`, миграции `271`–`273`, maintenance
checksum-ledger и `retention_lag` закрыты синком `977243c..6b9693e7 + 32b27719`
(детали — `CHANGELOG.md`). На 2026-12-28 `reflex.lock` обновлён до
`react-router`/`@react-router/*` 8.5.5 и `ws` 8.23.0, `parse5` 8.1.1;
`minimatch` остаётся принятым ограничением (`OSV_IGNORED:
GHSA-c859-jr93-m5j4`).

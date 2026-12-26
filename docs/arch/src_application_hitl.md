# Durable HITL и журнал операций

> Слой `application`. Хранилища: тестовые двойники (`tests/support/storage`) и
> PostgreSQL (`app.operations`, `app.proposals`, `app.decisions`)
> (см. [persistence](./src_infrastructure_persistence.md)).

Модули capability: `approvals/dto.py`, `approvals/ports.py`,
`approvals/proposal_service.py`, `approvals/resolve_approval.py`,
`approvals/resume_run.py`, `approvals/queries.py`; пакет не реэкспортирует
модули (`approvals/__init__.py` пуст), импорт идёт напрямую по модулю.

## Зачем

Два требования: (1) не повторять write side effects при ретраях/возобновлениях;
(2) подтверждение человека привязано к сохранённому действию, а не к payload
клиента. Клиент присылает только `proposal_id` и `approve|reject`; `before`,
`after`, `base_version` берутся из БД.

## Поток

```text
агент вызывает подтверждаемый инструмент (propose_*, mcp__*)
   │
   ├─ LangGraph interrupt (HITL) ── executor: ProposalService.create_from_action
   │       app.proposals: pending, статус run → awaiting_decision
   │       вид предложения (kind): mcp_tool | support_issue
   │
UI: карточка (proposal_id) → approval_decide {proposal_id, decision}
   │
   ├─ ResolveApprovalUseCase (UoW: lock proposal+run, одна транзакция)
   │     owner + pending + not expired + run=awaiting_decision
   │     side-effect kinds проверяются по SIDE_EFFECT_KINDS;
   │       decision → app.decisions + app.proposals (та же транзакция)
   │
   └─ ResumeRunUseCase
         Command(resume={'decisions': [...]}) → executor.resume
         события продолжают seq, run → completed/degraded/failed
         tool читает committed-решение и возвращает результат модели
```

## Батчевый HITL

LangGraph может остановить несколько tool-call'ов одним `interrupt()`, а
`Command(resume=...)` принимает решения **позиционно**:

- все proposals одного interrupt'а получают общий `batch_id` и `action_index`;
- `ResolveApprovalUseCase` возвращает `resume_decisions` только когда решены
  **все** proposals batch'а, в порядке `action_index`;
- до этого UI показывает «ожидайте решения по остальным карточкам»;
- `approve` проверяет, что подтверждаемое содержимое не изменилось
  (`section_text == before`); правка после изменения → `version_conflict`.

`ProposalService.create_from_action` создаёт proposals для внешних
MCP-инструментов с префиксом `mcp__` (карточка вызова, см.
[user MCP](./src_application_user_mcp.md)) и для обращения в поддержку
(`support_issue`, см. [support](./src_application_support.md)). Вид
предложения — `evidence.kind`. Для нового gated-инструмента другого типа нужен
свой адаптер; если gated-инструмент не породил proposal (невалидные аргументы),
batch будет неполным.

### Атомарность журнала и мутации

`ResolveApprovalUseCase` пишет решение и предложение в одной транзакции
(`ProposalDecisionUnitOfWorkPort`): проверки и `commit` идут на одном
соединении. Падение процесса до `commit` (включая обрыв соединения) не
оставляет частичного состояния, поэтому повтор начинается с чистого листа и
не применяет решение второй раз. Инструменты без UoW (unit-двойники) сохраняют
прежнюю семантику отдельных вызовов журнала.

### Автономные решения (AdaptiveAutonomy)

`ResolveApprovalUseCase.execute_autonomy` — внутренний путь для
`AutonomyHitlService` (не вызывается из UI/HTTP). Под тем же lock'ом
proposal+run он проверяет владельца, повторно применяет детерминированную
политику P0 и `is_side_effect_proposal`: P0 (`propose_support_issue`,
destructive/неизвестные MCP, `execute`), неизвестные виды, `manual` и иной
исход отклоняются `InvalidCommandError(reason='autonomy_not_allowed')` до
записи решения. Для явного non-P0 (MCP read/write в разрешённом режиме)
записывается `Decision(decision='approve', actor_kind='autonomy',
autonomy_mode='high'|'unattended', autonomy_outcome='silent_execute')`;
решение проходит тот же владельческий путь и не даёт классификатору обойти
HITL. Повтор возвращает сохранённое решение идемпотентно,
`_batch_decisions`/mixed batch работают по значениям `approve`/`reject`
независимо от `actor_kind`. Обычный `execute(...)` всегда пишет
`actor_kind='user'` и не принимает `actor_kind` от клиента. После полного
batch `ResumeRunUseCase`/`AutonomyHitlService` вызывают `requeue`, и квитанция
`_record_approval_resolved` отражает решения из БД.

## Инварианты

1. **Клиент не авторитет.** В payload только `proposal_id` и решение.
2. **Одно решение на предложение** (`UNIQUE (proposal_id)`); повторный клик
   идемпотентен.
3. **Одна мутация на proposal** (`operation_id = proposal:<id>`): повторный
   approve/resume возвращает сохранённый результат.
4. **Конфликт содержимого** → `version_conflict`, мутации нет, proposal остаётся
   `pending` для повторного решения.
5. **`failed` в журнале** = «можно повторить»; `pending`/`unknown` — повтор
   запрещён без reconciliation (`WriteOperationRunner`). Эти два исхода
   приходят в UI типизированно (`operation_in_progress`, `unknown_outcome`),
   а не как `invalid_command`: «запись могла пройти» нельзя выдавать за ошибку
   ввода пользователя.
6. **`awaiting_decision` снимает lease** и блокирует claim до решения (Q1).
7. **Отклонение** не мутирует данные и не создаёт операцию.
8. **Решение принимается только пока run ждёт HITL.** `run_status` читается под
   `FOR UPDATE`; после resume/cancel/terminal карточка даёт `already_resolved`.
9. **TTL проверяется в момент решения**, а не только фоновой очисткой: старое
   `pending`-предложение не применится.
10. **Атомарность Postgres:** блокировка proposal+run, `app.operations`,
    `app.decisions` и статус proposal — одна транзакция. In-memory UoW
    сериализует те же шаги одним lock'ом.
11. **Replay до `before`-проверки:** если операция уже `committed` (падение между
    мутацией и решением), повтор возвращает её результат, а не падает на
    изменившемся `before`.

## Схема БД

| Таблица | Ключевое |
|---|---|
| `app.operations` | PK `operation_id`; UNIQUE `(run_id, tool_name, payload_hash)`; `pending/committed/failed/unknown` |
| `app.proposals` | PK `proposal_id`; UNIQUE `(run_id, proposal_hash)`; `base_version`, `batch_id`, `action_index`, `origin_subagent`, `evidence` JSONB; `pending/approved/rejected/expired/superseded` |
| `app.decisions` | UNIQUE `proposal_id`; `approve|reject`; актор, время, `actor_kind` (`user`/`autonomy`), `autonomy_mode` (`high`/`unattended`) и `autonomy_outcome` (`silent_execute`) для автономных решений |

Миграции: `db/migrations/020_hitl/010_hitl_and_operations.sql`,
`020_proposal_batch.sql`, `030_proposal_batch_key.sql`,
`040_proposal_evidence.sql`, `170_hitl_origin/010_proposal_origin.sql` —
применяются сортировкой путей (glob), без ручного списка в
`scripts/db/db_manager.sh`.

`origin_subagent` заполняет исполнитель, когда `interrupt()` пришёл из
write-инструмента субагента; пустое значение — вопрос от родительского агента.
Поле не участвует в правах и решении, только в подписи карточки HITL.

## Границы

- Resume ставится в очередь (`requeue` + `resume_payload`), исполняет worker
  ([runs](./src_application_runs.md)); в процессе UI граф не исполняется.
- `expired`/`superseded` предусмотрены схемой; TTL реализован в
  `ExpireStaleProposalsUseCase`; `superseded` пока не используется.
- Событие `approval.requested` содержит только `proposal_ids` (без текста предложения),
  поэтому в `app.run_events` нет диффа.
- Логи паузы HITL (`executor._interrupt_events`) и отказа неполного batch'а
  (`stream_helpers._batch_failure_events`) несут `run_id`/`user_id`/
  `conversation_id` для корреляции; текст действий и данные пользователя в лог
  не попадает.

## Тесты

- `tests/unit/application/test_hitl_decisions.py` — run не в `awaiting_decision`,
  TTL, гонка approve/reject, replay committed-операции,
  типизированные `unknown_outcome`/`operation_in_progress`;
- `tests/unit/application/test_operations.py` — идемпотентность журнала,
  `pending`, `failed`;
- `tests/unit/test_run_executor.py` — interrupt создаёт proposal с серверным `before`;
- `tests/integration/test_postgres_hitl_uow.py` — атомарный approve, откат при
  `version_conflict`, отказ при неверном статусе run;
- `tests/unit/infrastructure/test_observability_trace_attributes.py` — HITL-логи
  с `run_id`/`user_id`/`conversation_id`;
- `tests/unit/application/test_resolve_approval_autonomy.py` — автономные
  решения: отказ для P0/non-side-effect, `actor_kind/mode/outcome`,
  идемпотентность, смешанный batch и неизменность данных;
- `tests/unit/application/test_autonomy_hitl.py` — авто-резолв после паузы и
  `requeue` полного batch.

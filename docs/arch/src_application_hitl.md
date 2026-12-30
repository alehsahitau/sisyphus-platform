# Durable HITL и журнал операций

> Слой `application`. Хранилища: тестовые двойники (`tests/support/storage`) и
> PostgreSQL (`app.operations`, `app.proposals`, `app.decisions`)
> (см. [persistence](./src_infrastructure_persistence.md)).

Модули capability: `approvals/dto.py`, `approvals/ports.py`,
`approvals/proposal_service.py`, `approvals/resolve_approval.py`,
`approvals/resume_run.py`, `approvals/queries.py`; пакет не реэкспортирует
модули (`approvals/__init__.py` пуст), импорт идёт напрямую по модулю.

UI-чтения решений owner-scoped: `ListDecisionHistoryQuery` отдаёт пары
«предложение владельца — решение» (`DecisionHistoryEntry`) для истории и
экрана проверки, `GetProposalDecisionsQuery` — решения по принадлежащим
владельцу `proposal_id` для квитанций чата после reload. Чужие предложения и
решения в ответ не попадают; комментарий остаётся в `app.decisions` и не
копируется в события `approval.resolved` и share-срез.

## Зачем

Два требования: (1) не повторять write side effects при ретраях/возобновлениях;
(2) подтверждение человека привязано к сохранённому действию, а не к payload
клиента. Клиент присылает `proposal_id`, `approve|reject` и необязательный
`comment`; `before`, `after`, `base_version` берутся из БД. Поле
`edited_after_text` остаётся в DTO и схеме для совместимости типизированных
правок, но платформенные виды предложений его не принимают (непустое значение
отклоняется `edited_after_text_not_allowed`), а UI-формы правки текста нет.

## Поток

```text
агент вызывает подтверждаемый инструмент (propose_*, mcp__*)
   │
   ├─ LangGraph interrupt (HITL) ── executor: ProposalService.create_from_action
   │       app.proposals: pending, статус run → awaiting_decision
   │       вид предложения (kind): mcp_tool | support_issue
   │
UI: карточка (proposal_id) → ChatState.decide / WorkspaceState.decide_review
   (или POST /api/v1/proposals/{id}/decision) с {proposal_id, decision, comment?}
   │
   ├─ ResolveApprovalUseCase (UoW: lock proposal+run, одна транзакция)
   │     owner + pending + not expired + run=awaiting_decision
   │     side-effect kinds проверяются по SIDE_EFFECT_KINDS;
   │       decision (+ comment) → app.decisions + app.proposals (та же транзакция)
   │
   └─ ResumeRunUseCase
         Command(resume={'decisions': [...]}) → executor.resume
         события продолжают seq, run → completed/degraded/failed
         reject несёт message из Decision.comment; worker строго проверяет resume_payload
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

### Предварительное ревью действия (PreActionReview)

Generic-механизм `PreActionReviewMiddleware`
(`src/agent_core/agents/middlewares/pre_action_review.py`) проверяет
триггерные tool calls до HITL внутри `awrap_model_call`: политика
`PreActionReviewPolicy` задаёт `trigger_tools`, имя изолированного ревьюера
из `pre_action_reviewers`, `max_revisions` (0..2) и `timeout_sec`; ядро не
знает продуктовых имён, а платформенные спеки по умолчанию ревьюера не
подключают. Ревьюер собирается отдельным compiled-графом с read-only
инструментами родителя по явному allow-list и возвращает структурный
`ReviewReport` (`OK`/`RISK`, `findings`, `evidence_refs`); `RISK` даёт
ограниченную ревизию ответа, после исчерпания — обычный HITL с замечаниями,
таймаут/ошибка — явную пометку «Проверка не выполнена», а не `OK`.
Вердикт привязан к `tool_call_id` и отпечатку
`sha256(tool_name + canonical_args)`, сохраняется в состоянии графа
(`pre_action_reviews`) и переносится в `evidence.review` proposal
нормализованными полями (`reviewer`, `verdict`, `status`, `findings`,
`evidence_refs`, `after_sha256` и др.) через `ProposalService`; при
пользовательской правке текста `review_applies_to_text` помечает, что вердикт
относится к прежней версии. После HITL-resume ревью повторно не запускается.
Токены и черновые tool events ревьюера/отклонённого черновика не попадают в
поток родителя. UI показывает блок ревью в HITL-карточке при наличии
`evidence.review` (вердикт, статус, замечания, ссылки, признак актуальности).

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

1. **Клиент не авторитет.** В payload только `proposal_id`, решение и
   необязательный `comment`; содержимое правки и владелец проверяются сервером.
2. **Одно решение на предложение** (`UNIQUE (proposal_id)`); повторный клик с
   тем же решением и тем же `edited_after_text` идемпотентен. Другой текст
   правки или противоположное решение при уже принятом — `already_resolved`
   (409) без второй мутации; API для противоположного решения сохраняет ответ
   с текущим состоянием.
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
12. **Причина reject доходит до модели.** `_batch_decisions`, `ResumePlan`
    (`queries.py`) и `_resume_decisions` переносят `Decision.comment` в
    `{'type': 'reject', 'message': comment}` (в пределах
    `MAX_DECISION_COMMENT_CHARS`); approve `message` не получает. Worker строго
    проверяет `resume_payload`: только известные top-level-поля и поля решения,
    правильные типы и длина; нарушение даёт `failed(runtime_contract)` до
    вызова исполнителя и без side effect.
13. **`comment` ограничен и хранится в решении.** Длина комментария —
    ≤ `MAX_DECISION_COMMENT_CHARS` (2000), иначе `InvalidCommandError`
    (`comment_too_long`); комментарий остаётся в `app.decisions` и не пишется
    в `approval.resolved`.

## Схема БД

| Таблица | Ключевое |
|---|---|
| `app.operations` | PK `operation_id`; UNIQUE `(run_id, tool_name, payload_hash)`; `pending/committed/failed/unknown` |
| `app.proposals` | PK `proposal_id`; UNIQUE `(run_id, proposal_hash)`; `base_version`, `batch_id`, `action_index`, `origin_subagent`, `evidence` JSONB; `pending/approved/rejected/expired/superseded` |
| `app.decisions` | UNIQUE `proposal_id`; `approve|reject`; `comment`, `edited_after_text` (пусто при approve без правки и reject), актор, время, `actor_kind` (`user`/`autonomy`), `autonomy_mode` (`high`/`unattended`) и `autonomy_outcome` (`silent_execute`) для автономных решений; CHECK запрещает непустой `edited_after_text` у reject |

Миграции: `db/migrations/020_hitl/010_hitl_and_operations.sql`,
`020_proposal_batch.sql`, `030_proposal_batch_key.sql`,
`040_proposal_evidence.sql`, `170_hitl_origin/010_proposal_origin.sql`,
`354_hitl_edited_after_text/010_decision_edited_after_text.sql` —
применяются сортировкой путей (glob), без ручного списка в
`scripts/db/db_manager.sh`.

`origin_subagent` заполняет исполнитель, когда `interrupt()` пришёл из
write-инструмента субагента; пустое значение — вопрос от родительского агента.
Поле не участвует в правах и решении, только в подписи карточки HITL.

## Границы

- HITL-resume — продолжение того же запуска и хода: серверный маркер стартового
  `HumanMessage` и `turn_prompt` сохраняют границу citations, кандидаты до паузы
  восстанавливаются без дублей, прошлые ходы и попытки не наследуются
  ([citations](./src_application_citations.md)).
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
  типизированные `unknown_outcome`/`operation_in_progress`, reject `message`
  в batch-решениях, лимит и нормализация `comment`, отказ непустого
  `edited_after_text` для платформенных видов;
- `tests/unit/application/test_worker.py` — строгая проверка `resume_payload`
  (`message` reject, approve без `message`, неизвестные поля/типы) и
  `failed(runtime_contract)` без вызова исполнителя;
- `tests/unit/ui_reflex/api/test_write_decision.py` — allowlist `comment`,
  422/409 и проброс в сценарий;
- `tests/unit/infrastructure/test_hitl_edited_after_text_migration.py` — порядок
  миграции `354`, колонка/CHECK/комментарий;
- `tests/unit/application/test_operations.py` — идемпотентность журнала,
  `pending`, `failed`;
- `tests/unit/test_run_executor.py` — interrupt создаёт proposal с серверным `before`;
- `tests/integration/test_postgres_hitl_uow.py` — атомарный approve, откат при
  `version_conflict`, отказ при неверном статусе run, причина reject в
  `ResumePlan`/`resume_payload`;
- `tests/unit/infrastructure/test_observability_trace_attributes.py` — HITL-логи
  с `run_id`/`user_id`/`conversation_id`;
- `tests/unit/application/test_resolve_approval_autonomy.py` — автономные
  решения: отказ для P0/non-side-effect, `actor_kind/mode/outcome`,
  идемпотентность, смешанный batch и неизменность данных;
- `tests/unit/application/test_autonomy_hitl.py` — авто-резолв после паузы и
  `requeue` полного batch.

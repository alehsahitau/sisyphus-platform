# Карта возможностей: где искать модули

> Навигационная карта: где живут файлы одной возможности. Оба слоя сгруппированы
> по capability-пакетам, но наборы пакетов разные:
>
> - `src/application/`: `runs`, `approvals`, `conversations`, `identity`, `mcp`,
>   `llm`, `search`, `shared`, `memory`, `goals`, `notifications`, `tasks`,
>   `support`;
> - `src/infrastructure/persistence/`: `conversations`, `goals`, `hitl`,
>   `identity`, `llm`, `mcp`, `memory`, `notifications`, `runs`, `search`;
>   `repositories.py` — адаптер очистки Store и реэкспорт хеширования паролей.
>
> Фасады `application/dto/`, `application/ports/` и `application/use_cases/`
> удалены полностью: внутренние импорты идут напрямую в capability-модуль
> (`src.application.<capability>.<module>`).

| Возможность | Домен | Application | Infrastructure | Bootstrap / UI | Тесты |
|---|---|---|---|---|---|
| Идентичность и вход | `entities/` (`User`), `value_objects/` | `identity/auth.py`, `identity/dto.py`, `identity/ports.py`, `identity/selection.py`, `identity/data_lifecycle.py` | `persistence/identity/auth_postgres.py`, `persistence/identity/account_data_{store,postgres}.py`, `security/login_throttle.py` | `ui_reflex/auth/state.py`, `ui_reflex/auth/routes.py` | `test_postgres_identity.py`, `test_auth.py` |
| Память | `memory.py` | `memory/dto.py`, `memory/ports.py`, `memory/service.py`, `memory/extraction.py`, `memory/jobs.py` | `persistence/memory/{postgres,jobs_postgres}.py` | `bootstrap/tools/memory_tools.py`, `bootstrap/entrypoints/memory_worker.py`, `ui_reflex/workspace/sections/memory.py` | `test_memory*.py`, `test_postgres_memory.py` |
| Запуски и ход | — | `runs/dto.py`, `runs/ports.py`, `runs/coordinator.py`, `runs/turn.py`, `runs/policy.py`, `runs/worker.py`, `runs/worker_execution.py`, `runs/worker_finalize.py`, `runs/queries.py`, `runs/lifecycle.py`, `shared/query_limits.py` | `persistence/runs/{run_repository_postgres,run_event_store_postgres,run_finalizer_postgres,run_store_postgres}.py`, `persistence/runs/worker_lock.py`, `infrastructure/agent_runtime/executor.py` | `bootstrap/entrypoints/worker.py`, `ui_reflex/chat/state.py` | `test_run_*.py`, `test_postgres_run_races.py` |
| HITL и решения | — | `approvals/dto.py`, `approvals/ports.py`, `approvals/proposal_service.py`, `approvals/resolve_approval.py`, `approvals/resume_run.py`, `approvals/queries.py` | `persistence/hitl/hitl_store_postgres.py` | `ui_reflex/workspace/sections/approvals.py` | `test_hitl_*.py`, `test_postgres_hitl_uow.py` |
| Разговоры, история, оценки, ссылки | — | `conversations/dto.py`, `conversations/ports.py`, `conversations/history.py`, `conversations/feedback.py`, `conversations/sharing.py`, `conversations/queries.py` | `persistence/conversations/history_store*.py`, `persistence/conversations/feedback_store*.py`, `persistence/conversations/share_store*.py` | `ui_reflex/chat/share_state.py`, `workspace/sections/history.py` | `test_history.py`, `tests/unit/ui_reflex/test_sharing_ui.py`, `test_postgres_shares.py` |
| Пользовательские MCP | `mcp.py` | `mcp/dto.py`, `mcp/ports.py`, `mcp/service.py`, `mcp/changes.py` | `mcp/`, `persistence/mcp/user_mcp*.py`, `persistence/mcp/mcp_audit*.py` | `bootstrap/tools/user_mcp_tools.py`, `bootstrap/agents/user_agents.py`, `ui_reflex/workspace/sections/mcp.py` | `test_user_mcp*.py`, `test_mcp_client.py` |
| LLM-провайдеры и поиск | `llm_provider.py` | `llm/dto.py`, `llm/ports.py`, `llm/service.py`, `search/ports.py`, `search/service.py` | `persistence/llm/llm_provider_postgres.py`, `persistence/search/web_search_usage_*.py`, `search/` | `bootstrap/tools/search_tools.py`, `ui_reflex/workspace/sections/settings.py` | `test_web_search.py`, `test_search_adapters.py` |
| Цели | `goal.py` | `goals/dto.py`, `goals/ports.py`, `goals/service.py`, `goals/start.py`, `goals/progress.py`, `goals/artifact.py`, `goals/notifier.py`, `goals/reconcile.py`, `goals/queries.py` | `persistence/goals/{postgres,artifact}.py` | `bootstrap/factories/assembly.py` (нотификатор и старт), `ui_reflex/workspace/sections/goals.py` | `test_goals.py`, `test_goal_progress.py`, `test_goals_state.py`, `test_postgres_goals.py` |
| Уведомления | `notification.py` | `notifications/dto.py`, `notifications/ports.py`, `notifications/service.py`, `notifications/queries.py` | `persistence/notifications/postgres.py` | `bootstrap/factories/assembly.py` (политика и сервис), `ui_reflex/workspace/sections/notifications.py` | `test_notifications.py`, `test_notifications_state.py` |
| Durable task core | — | `tasks/dto.py`, `tasks/ports.py`, `tasks/loop.py`, `tasks/run_queue.py`, `tasks/run_handler.py`, `tasks/memory_queue.py` | — (claim и lease берутся у run- и memory-очередей) | `bootstrap/entrypoints/task_worker.py` | `test_task_loop.py`, `test_task_contract.py`, `test_task_adapters.py`, `test_task_worker_entrypoint.py` |
| Справка и оболочка | — | `support/docs.py` | — | `ui_reflex/workspace/sections/docs.py`, `workspace/components/settings.py`, `workspace/components/shell.py` | `test_docs_catalog.py`, `test_workspace_sections.py` |
| Поддержка | — | `support/docs.py`, `support/diagnostics.py`, `support/constants.py` | — | `bootstrap/tools/support_tools.py`, `bootstrap/factories/assembly.py`, `ui_reflex/chat/state.py`, `workspace/components/shell.py` | `test_support_tools.py`, `test_diagnostics.py`, `test_support_mode.py` |

## Как читать карту

- Одна возможность проходит через несколько слоёв, но её файлы имеют общий
  словарь (`memory`, `hitl`, `goals`, `user_mcp`).
- Сквозные контракты (`application/events.py`, `application/errors.py`,
  `application/shared/dto.py`) не принадлежат одной возможности и меняются
  осознанно.
- Проверка циклов импортов внутри `application` — контрактный тест
  `test_application_has_no_import_cycles`; карта не заменяет эту проверку.

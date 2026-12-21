# Карта возможностей: где искать модули

> Навигационная карта: где живут файлы одной возможности. Оба слоя сгруппированы
> по capability-пакетам, но наборы пакетов разные:
>
> - `src/application/`: `runs`, `approvals`, `conversations`, `identity`, `mcp`,
>   `llm`, `search`, `speech`, `shared`, `memory`, `goals`, `notifications`,
>   `screening`, `support`, `tasks`, `research_tasks`;
> - `src/infrastructure/persistence/`: `conversations`, `goals`, `hitl`,
>   `identity`, `llm`, `mcp`, `memory`, `notifications`, `research`, `runs`,
>   `search`; `repositories.py` — адаптер очистки Store и реэкспорт хеширования
>   паролей.
>
> Фасады `application/dto/`, `application/ports/` и `application/use_cases/`
> удалены полностью: внутренние импорты идут напрямую в capability-модуль
> (`src.application.<capability>.<module>`).

| Возможность | Домен | Application | Infrastructure | Bootstrap / UI | Тесты |
|---|---|---|---|---|---|
| Идентичность и вход | `entities/` (`User`), `value_objects/` | `identity/auth.py` (`confirm_session`), `identity/confirmation.py` (`ConfirmationCache`), `identity/api_tokens.py`, `identity/dto.py`, `identity/ports.py`, `identity/selection.py`, `identity/data_lifecycle.py` | `persistence/identity/auth_postgres.py`, `persistence/identity/api_tokens_postgres.py`, `persistence/identity/account_data_{store,postgres}.py`, `security/login_throttle.py` | `ui_reflex/auth/state.py`, `ui_reflex/auth/routes.py`, `ui_reflex/auth/bearer.py`, `ui_reflex/workspace/cli_tokens_state.py`, `ui_reflex/workspace/sections/tokens.py` | `test_postgres_identity.py`, `test_postgres_api_tokens.py`, `test_api_tokens.py`, `test_api_token_middleware.py`, `test_auth.py`, `test_confirmation_cache.py`, `test_session_confirmation_cache.py` |
| Память | `memory.py` | `memory/dto.py`, `memory/ports.py`, `memory/service.py`, `memory/extraction.py` (`MemoryExtractorPort`/`DeterministicMemoryExtractor`), `memory/jobs.py` | `persistence/memory/{postgres,jobs_postgres}.py`, `llm/memory_extraction.py` (`LLMMemoryExtractor`) | `bootstrap/tools/memory_tools.py`, `bootstrap/entrypoints/memory_worker.py`, `ui_reflex/workspace/sections/memory.py` | `test_memory*.py`, `test_memory_slot_sources.py`, `test_postgres_memory.py` |
| Запуски и ход | — | `runs/dto.py`, `runs/ports.py`, `runs/coordinator.py`, `runs/turn.py`, `runs/policy.py`, `runs/worker.py`, `runs/worker_execution.py`, `runs/worker_finalize.py`, `runs/queries.py`, `runs/lifecycle.py`, `shared/query_limits.py` | `persistence/runs/{run_repository_postgres,run_event_store_postgres,run_finalizer_postgres,run_store_postgres}.py`, `persistence/runs/{message_redaction,run_metrics_sql}.py`, `persistence/runs/worker_lock.py`, `infrastructure/agent_runtime/executor.py` | `bootstrap/entrypoints/worker.py`, `ui_reflex/chat/state.py` | `test_run_*.py`, `test_postgres_run_races.py`, `test_expire_stale_batching.py`, `test_heartbeat_status_poll.py`, `test_run_metrics_sql.py`, `test_message_redaction_sql.py` |
| HITL и решения | — | `approvals/dto.py`, `approvals/ports.py`, `approvals/limits.py` (`MAX_DECISION_COMMENT_CHARS`), `approvals/proposal_service.py`, `approvals/resolve_approval.py`, `approvals/resume_run.py`, `approvals/queries.py` | `persistence/hitl/hitl_store_postgres.py` | `ui_reflex/workspace/sections/approvals.py` | `test_hitl_*.py`, `test_postgres_hitl_uow.py` |
| Разговоры, история, оценки, ссылки | — | `conversations/dto.py`, `conversations/ports.py`, `conversations/history.py`, `conversations/feedback.py`, `conversations/sharing.py`, `conversations/queries.py` | `persistence/conversations/history_store*.py`, `persistence/conversations/feedback_store*.py`, `persistence/conversations/share_store*.py` | `ui_reflex/chat/share_state.py`, `workspace/sections/history.py` | `test_history.py`, `tests/unit/ui_reflex/test_sharing_ui.py`, `test_postgres_shares.py` |
| Фоновые исследования | `research_task.py` | `research_tasks/dto.py`, `research_tasks/ports.py`, `research_tasks/start.py`, `research_tasks/cancel.py`, `research_tasks/reconcile.py`, `research_tasks/progress.py`, `research_tasks/queries.py` | `persistence/research/tasks_postgres.py` | `bootstrap/factories/research.py`, `ui_reflex/workspace/research_state.py`, `ui_reflex/workspace/sections/research.py` | `test_research_tasks.py`, `test_research_contract.py`, `test_postgres_research.py`, `test_research_migration.py`, `test_research_state.py`, `test_research_components.py` |
| Внутренний MCP-шлюз | — | — | — | `agent_core/mcp/internal.py`, `bootstrap/factories/internal_mcp.py` | `test_internal_mcp.py`, `test_product_agent.py` |
| Пользовательские MCP | `mcp.py` | `mcp/dto.py`, `mcp/ports.py`, `mcp/service.py` (TTL-кэш каталога 5 с), `mcp/changes.py` | `mcp/`, `persistence/mcp/user_mcp*.py`, `persistence/mcp/mcp_audit*.py` | `bootstrap/tools/user_mcp_tools.py` (TTL-кэш discovery 5 с), `bootstrap/agents/user_agents.py`, `ui_reflex/workspace/sections/mcp.py` | `test_user_mcp*.py`, `test_mcp_client.py`, `test_user_mcp_catalog_cache.py`, `test_user_mcp_discovery_cache.py` |
| LLM-провайдеры и поиск | `llm_provider.py` | `llm/dto.py`, `llm/ports.py`, `llm/service.py`, `search/ports.py`, `search/service.py` | `persistence/llm/llm_provider_postgres.py`, `persistence/search/web_search_usage_*.py`, `search/` | `bootstrap/tools/search_tools.py`, `ui_reflex/workspace/sections/settings.py` | `test_web_search.py`, `test_search_adapters.py` |
| Голосовой ввод | — | `speech/ports.py` (`SpeechTranscriptionPort`), `speech/service.py` (`SpeechTranscriptionService`) | `speech/transcriber.py` (`WhisperTranscriber`), `config/speech.py` | `bootstrap/factories/speech.py`, `ui_reflex/auth/routes.py` (`/api/transcribe`), `ui_reflex/chat/composer_actions.py` | `test_speech_config.py`, `test_speech_transcriber.py`, `test_transcribe_route.py`, `test_transcript_script.py` |
| Цели | `goal.py` | `goals/dto.py`, `goals/ports.py`, `goals/service.py`, `goals/start.py`, `goals/progress.py`, `goals/artifact.py`, `goals/notifier.py`, `goals/reconcile.py`, `goals/queries.py` | `persistence/goals/{postgres,artifact}.py` | `bootstrap/factories/assembly.py` (нотификатор и старт), `ui_reflex/workspace/sections/goals.py` | `test_goals.py`, `test_goal_progress.py`, `test_goals_state.py`, `test_postgres_goals.py` |
| Уведомления | `notification.py` | `notifications/dto.py`, `notifications/ports.py`, `notifications/service.py`, `notifications/queries.py` | `persistence/notifications/postgres.py` | `bootstrap/factories/assembly.py` (политика и сервис), `ui_reflex/workspace/sections/notifications.py` | `test_notifications.py`, `test_notifications_state.py` |
| Durable task core | — | `tasks/dto.py`, `tasks/ports.py`, `tasks/loop.py`, `tasks/run_queue.py`, `tasks/run_handler.py`, `tasks/memory_queue.py` | — (claim и lease берутся у run- и memory-очередей) | `bootstrap/entrypoints/task_worker.py` | `test_task_loop.py`, `test_task_contract.py`, `test_task_adapters.py`, `test_task_worker_entrypoint.py` |
| Справка и оболочка | — | `support/docs.py` (`UserDocsService`), `support/ports.py` (`DocsCatalogPort`) | `infrastructure/support/user_docs.py` (`FileDocsCatalog`) | `bootstrap/container.py` (`user_docs_service`), `ui_reflex/workspace/docs_state.py`, `ui_reflex/workspace/sections/docs.py`, `workspace/components/settings.py`, `workspace/components/shell.py` | `tests/unit/application/support/test_docs_catalog.py`, `tests/contract/test_application_no_file_io.py`, `test_workspace_sections.py` |
| Поддержка | — | `support/docs.py`, `support/diagnostics.py`, `support/constants.py`, `support/ports.py` | `github/issues.py`, `infrastructure/support/user_docs.py`, `infrastructure/config/support.py` | `bootstrap/tools/support_tools.py`, `bootstrap/support/proposals.py`, `bootstrap/factories/assembly.py` (`UserDocsService`/`FileDocsCatalog`), `ui_reflex/chat/state.py`, `workspace/components/shell.py` | `test_support_tools.py`, `test_support_issue_tool.py`, `test_diagnostics.py`, `test_support_mode.py`, `test_support_config.py` |
| Screening вызовов инструментов | — | `screening/contracts.py`, `screening/ports.py`, `screening/service.py` | `screening/{gateway,fake,observer,policy}.py`, `infrastructure/config/screening.py`, `agent_core/agents/middlewares/tool_screening.py` | `bootstrap/factories/screening.py`, `bootstrap/factories/agent_stack.py` | `test_screening_service.py`, `test_screening_contracts.py`, `test_screening_wiring.py`, `test_tool_screening_middleware.py` |

## Как читать карту

- Одна возможность проходит через несколько слоёв, но её файлы имеют общий
  словарь (`memory`, `hitl`, `goals`, `research_tasks`, `user_mcp`).
- Сквозные контракты (`application/events.py`, `application/errors.py`,
  `application/shared/dto.py`, `application/shared/envelope.py` — ACI-envelope
  инструментов) не принадлежат одной возможности и меняются осознанно.
- Проверка циклов импортов внутри `application` — контрактный тест
  `test_application_has_no_import_cycles`; карта не заменяет эту проверку.

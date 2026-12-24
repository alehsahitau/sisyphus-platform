# Фоновые исследовательские задачи (`src/application/research_tasks/`)

> Слой `application`. Карточка задачи 1:1 связана с обычным durable-запуском
> (`app.runs`, `execution_class='research'`) и не вводит второй worker, очередь
> или runtime. Хранилище: `app.research_tasks`; домен — `domain/research_task.py`.

## Домен

`ResearchTask` хранит `research_task_id`, `user_id`, `title`, `question`,
`agent_id` (`research_assistant` — единственный разрешённый), `status`, `run_id`,
`conversation_id`, `error_code`, времена. Статусы:
`queued → running → completed | failed | cancelled | degraded`; из `queued`
допустим и прямой терминальный переход, если worker успел завершиться до
наблюдения `running`. Терминальные статусы не перезаписываются.

## Запуск и отмена

- `StartResearchTaskUseCase.execute(user_id, title, question)` создаёт карточку
  `queued`, затем принимает durable-запуск через `AcceptTurnUseCase` с ключом
  идемпотентности `research:<task_id>` и `execution_class='research'`. При
  немедленном отказе приёма карточка компенсируется в
  `failed(accept_failed)`, а вызывающему отдаётся типизованная ошибка.
- Скрытый разговор (`conversation_kind='research'`) создаётся в транзакции
  приёма; обычные чтения чата, ссылки и удаление его не видят.
- `CancelResearchTaskUseCase.execute(user_id, research_task_id)` проверяет
  владельца и использует существующий `CancelRunUseCase`: `accepted`
  закрывается сразу, `running` получает кооперативный флаг.
- `ReconcileUserResearchTasksUseCase` закрывает `queued` без запуска как
  `failed(accept_failed)` и синхронизирует статус с терминальным/активным run.
- `GetResearchTaskResultQuery` читает финальный ответ по скрытому разговору
  только после проверки владельца задачи.

## Терминальный хук

`ResearchProgressService.on_run_terminal` реализует общий `RunTerminalHookPort`.
В `RunWorker` хуки (цели и исследовательские задачи) вызываются через
`CompositeRunTerminalHook`: исключение одного хука логируется и не отменяет
остальные и финал запуска. Куратор памяти не читает
`execution_class='research'` (исключён из `list_due_users`/`list_runs_for_curation`
и `list_curation_messages`), а `ListRunsQuery`/`list_for_user` исключают
research-запуски из пользовательской истории.

## Агент

`research_assistant` — системная read-only спека (`allowed_roles=('system',)`,
`allow_user_mcp=False`, `general_purpose_subagent=False`,
`filesystem_mode='read_only'`, без `interrupt_on`), не входит в продуктовый
каталог выбора. Bundle — только читающие инструменты публичного веба
(`fetch_public_document`, `search_public_web`); промпт фиксирует недоверенность
пользовательского вопроса, документов и памяти.

## Хранилище и lifecycle

`app.research_tasks` — tier `T1`, PII `sensitive`, retention `account`,
deletion `explicit`; `run_id` UNIQUE → `app.runs` (`ON DELETE SET NULL`),
индекс `(user_id, created_at DESC, research_task_id DESC)`. Запись входит в
`db/catalog.toml`, реестр удаления аккаунта и сверку `db_catalog.py --check`.
`app.conversations.conversation_kind` (`chat|research`) и расширенный CHECK
`app.runs.execution_class` добавляет миграция `270_research_tasks`.
`purge_inactive_conversations` удаляет по неактивности только `chat`-разговоры:
скрытый `research`-разговор хранит результат задачи до удаления аккаунта,
как и сама карточка.

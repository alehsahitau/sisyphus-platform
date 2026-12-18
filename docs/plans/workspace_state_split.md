# Split `WorkspaceState`: substates

**Снимок:** HEAD `855d569` + `ResearchTasksState`/`CliTokensState` (рабочее дерево). Research-вердикт: разбивать на «плоские» сабстейты
`class XState(rx.State)`, не на mixin'ы. Полный разрез — стадиями, первые срезы
(`GoalsState`, `NotificationsState`, `MemoryState`, `McpState`,
`LlmSettingsState`, `RunsState`, `ResearchTasksState`, `CliTokensState`) уже влиты.

## Почему не mixin

- обычный mixin не contributes аннотированные поля в `vars`;
- mixin, наследующий `rx.State`, даёт поля, но его `@rx.event` не попадает в
  `event_handlers` подкласса (обработчики собираются из `cls.__dict__`);
- `mixin=True` копирует поля/обработчики каждому потребителю, то есть создаёт
  независимые копии состояния, а не разделяет его.

## Карта

```text
PrincipalState (user_id, locale, role)
  ├── WorkspaceState: section/router/shell/notice/_primary_load/_load_section
  ├── GoalsState: goals, форма, poll, решения            (сделано)
  ├── NotificationsState: колокольчик, unread, polling   (сделано)
  ├── MemoryState: список, фильтры, паузы, решения      (сделано)
  ├── McpState + LlmSettingsState: секреты сессии        (сделано)
  ├── RunsState: запуски, разговоры, очередь и решения   (сделано)
  ├── ResearchTasksState: фоновые исследования           (сделано)
  ├── CliTokensState: CLI-токены, показ и отзыв          (сделано)
  └── DocsState: справка, выбор и текст документа        (сделано)
```

`WorkspaceState` остаётся оркестратором маршрута: `on_load_route`,
`_primary_load`, `_load_section`, `section`/`router`, HITL-переходы и общий
notice. Секреты MCP/LLM переезжают вместе с соответствующими состояниями;
`ChatState` получает их через `get_state`.

## Правила среза

- Компоненты импортируют свой substate; `data-*`-контракты не меняются.
- Cross-state чтение/запись — через `await self.get_state(XState)` внутри
  event-контекста; для юнит-контекста `try/except`, как в `ChatState`.
- Сброс principal — sync-метод своего состояния; оркестратор зовёт его из
  async-путей (`_on_load_impl`, `reset_after_auth`, `delete_account`).
- Каждый срез меняет full name дерева: обязательны `make reflex-compile`,
  `make check`, `make test-ui`; e2e-селекторы не трогаем.
- `docs/arch/src_ui_reflex.md` и docstring `workspace/__init__.py` обновляются
  тем же изменением.

## Порядок

1. `GoalsState` — сделано: `goals_state.py`, `support.py`, компонент и тесты.
2. `NotificationsState` — сделано: `notifications_state.py`, компонент, кадр скелетона и polling.
3. `MemoryState` — сделано: `memory_state.py`, компонент и тесты.
4. `McpState` + `LlmSettingsState` — сделано: секреты живут в private-state
   своих разделов, `ChatState` читает их через `get_state`.
5. `RunsState` — сделано: `runs_state.py`; runs, conversations и
   pending/decisions переехали вместе, HITL-переходы остались в оркестраторе.
6. `ResearchTasksState` — сделано: `research_state.py`; список, запуск, отмена
   и результат фоновых исследований; секции получают notify, маршрут и общий
   notice остаются в оркестраторе.
7. `CliTokensState` — сделано: `cli_tokens_state.py`; список, одноразовый показ
   и отзыв CLI-токенов в настройках.
8. Финальная чистка residue и полный `make check-all` — сделано: устаревшие
   docstring/архитектурные формулировки поправлены, гейт пройден.

## Приёмка срезов

- `make check-all` — 3460 passed (unit/contract, coverage 78.22%),
  198 integration (`--require-db`), 32 E2E + 4 browser.
- `make reflex-compile` — успешно.
- `reset_content`/`clear_notice` всех substates покрыты unit-тестами;
  секреты MCP/LLM живут в private-state и не публикуются как события;
  история, исследования и токены сбрасываются вместе с остальными substates.

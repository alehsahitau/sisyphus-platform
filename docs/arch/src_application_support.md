# `src/application/support/` — поддержка пользователей

Read-only контур MLP-1: ответы по пользовательской справке и диагностика
собственного запуска. Запись, память, MCP и внешние сервисы недоступны.

## Состав

| Модуль | Роль |
|---|---|
| `constants.py` | `SUPPORT_AGENT_ID`; совпадение с `AgentSpec.name` проверяет contract-тест |
| `docs.py` | `UserDocsService`: навигация, кэш по подписи дерева, безопасное чтение и полнотекстовый поиск через `DocsCatalogPort` |
| `diagnostics.py` | `SupportDiagnosticsService`: сводка запуска с проверкой владельца |
| `ports.py` | `DocsCatalogPort`, `SupportProposalGatewayPort`, `IssuePublisherPort`, `IssuePublishError`, `IssueRef` |

## Справка

`UserDocsService` работает через порт `DocsCatalogPort` (`support/ports.py`):
`tree_signature()` отдаёт относительный путь, `mtime_ns` и размер, а
`scan_documents()`/`read_document()` — готовую навигацию и текст. Сервис не
ходит на диск: `load_documents` кэширует обход по подписи дерева,
`read_document` кэширует успешное чтение на версию дерева (до 64 страниц),
`search_documents` ищет токены запроса в заголовке и тексте и возвращает
сниппет, а не весь документ. Поиск детерминированный: без эмбеддингов и без
внешних вызовов.

Файловый адаптер — `FileDocsCatalog` в
`src/infrastructure/support/user_docs.py`; `default_docs_root()` указывает на
`docs/user` относительно `src/`, адаптер отвечает за обход, проверку выхода за
каталог, markdown-расширения, заголовки/группы и лимит `MAX_DOC_CHARS` с
`TRUNCATED_NOTE`. Композиция передаёт адаптер в `UserDocsService` и публикует
поле контейнера `user_docs_service`, которым пользуются и раздел
«Документация» в UI, и read-only инструмент агента поддержки в worker'е.
Разделение вынужденное: `bootstrap` не может импортировать `ui_reflex`, а
`ui_reflex` — произвольный `infrastructure`; прикладной сервис общий, а
дисковый адаптер остаётся в infrastructure. Контракт
`tests/contract/test_application_no_file_io.py` запрещает файловый I/O в
`src/application` без исключений.
Логирование — stdlib `logging`, без импорта infrastructure.

## Диагностика

`SupportDiagnosticsService.for_user`:

- явный `run_id`: `RunRepositoryPort.get`, владелец сверяется с `user_id`;
  чужой и отсутствующий запуск неразличимы (`None`);
- пустой `run_id`: последние запуски пользователя, кроме текущего
  support-run; предпочитается последний `failed`/`degraded`;
- журнал: `RunEventStorePort.list_after` с лимитом; учитываются только
  `tool.*`, `approval.*`, legacy `delegation.*` и `run.terminal`;
- `run.terminal` читается явным allow-list: статус, `error.code/message`,
  `degraded_reason`, `usage`. `final_text`, `message.*`, `tool.detail` и
  аргументы инструментов не копируются;
- результат — `RunDiagnostics.as_payload()`; инструмент дополнительно прогоняет
  его через `mask_data`.

Сервис не знает HTTP, Phoenix, SQL-строк и не различает «нет запуска» и
«чужой запуск» в ответе модели.

## Инструменты и флаг

`src/bootstrap/tools/support_tools.py` собирает `search_product_docs` и
`get_run_diagnostics`; `get_run_diagnostics` требует `user_id` из
`RunnableConfig` и не принимает его от модели. Агент
`SUPPORT_ASSISTANT_SPEC` (`src/agent_core/registry/specs.py`) имеет
`allow_user_mcp=False`, `filesystem_mode='none'`, `interrupt_on={}` и
`required_tools=('search_product_docs', 'get_run_diagnostics')`. Инструменты
поддержки регистрируются в общем внутреннем MCP-шлюзе поздним отдельным scope
(только `search_product_docs`/`get_run_diagnostics` + `propose_support_issue`
при настроенном публикаторе), и спека получает его scoped-обёртки.

Регистрация условная: `FeatureConfig.support_assistant is FeatureState.ON` в
`src/bootstrap/factories/engagement.py` (`build_support`), вызывается из
`assembly.py` после сборки `RunRepositoryPort` и `RunEventStorePort`. При `off`/`soon` агента нет в реестре, инструменты не
создаются, а плавающий виджет «Помощь» скрыт или неактивен.

## Границы

- В read-only контуре (без настроенного GitHub) нет write-инструментов,
  HITL-предложений и внешних вызовов.
- Пользовательские MCP-инструменты не подключаются (`allow_user_mcp=False`).
- Память и веб-поиск в bundle не входят.
- Новых таблиц нет: разговоры поддержки — обычные `app.conversations` с
  `agent_id='support_assistant'`, путь удаления аккаунта уже покрывает их.
- В логи и спаны не попадают prompt, тексты сообщений и аргументы
  инструментов.

## Обращение в GitHub (MLP-2)

Единственная внешняя запись включается отдельно от самой поддержки:
`SupportConfig.github.enabled` и `repo` в `config/support.toml`, PAT —
`SUPPORT_GITHUB__TOKEN` только из окружения или secrets. Без токена инструмент
`propose_support_issue` не регистрируется, и агент остаётся read-only.

Поток:

1. `propose_support_issue(run_id)` объявлен в `interrupt_on`; до решения
   человека tool call не выполняется.
2. `SupportProposalGateway` строит заголовок и тело issue **сам** по
   `SupportDiagnosticsService`: `run_id`, статус, ошибка, провайдер, модель,
   длительность, коды инструментов. Модель не передаёт свободный текст.
3. `ProposalService` создаёт предложение `support_issue`; карточка показывает
   точный текст, репозиторий и метки. `SIDE_EFFECT_KINDS` ограничена `mcp_tool` и `support_issue`.
4. После approve инструмент создаёт issue под
   `operation_id=proposal:<id>`; повторный resume возвращает сохранённый номер.
5. В теле стоит маркер `sisyphus-op:<dedup_key>`. Таймаут GitHub даёт
   `unknown_outcome`: журнал переходит в `unknown`, и повтор выполняется только
   после поиска issue по маркеру.

`GitHubIssuesClient` (`src/infrastructure/github/issues.py`) ходит только в
`/repos/{owner}/{name}/issues` и `/search/issues`, не логирует токен и тело.
Права PAT — только `Issues: write` на один приватный репозиторий. Тексты диалога
и сообщений в issue не попадают. Экземпляр один на процесс: общий
`httpx.AsyncClient` создаётся лениво с `trust_env=False`, а его `aclose()`
вызывает `AppContainer.aclose()` (publisher передаётся из `build_support`).

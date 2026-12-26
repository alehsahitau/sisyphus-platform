# Пользовательские MCP-коннекторы (HTTP)

> Дата: 2026-10-31. Решение: **variant A** — отдельный скомпилированный граф на
> пользователя с кэшем по ревизии каталога, а не динамический middleware.
> Базовый админский MCP-клиент описан в [src_agent_core_mcp](./src_agent_core_mcp.md).

## Зачем

Пользователь подключает свой HTTP MCP-сервер и сам решает, какие инструменты
увидит модель. Это расширяет возможности без публикации наших данных: ключ не
хранится как настройка, stdio запрещён, каталог подтверждается поштучно.

## Инварианты

1. **Только HTTPS и публичный хост.** `http`, `localhost`, приватные,
   loopback и link-local адреса, `userinfo` и fragment запрещены (`SSRF`).
   Общий MCP-транспорт (`_ServerWorker`) перед каждым соединением выполняет
   `UrlGuard.validate` и `resolve_public_hosts`, а проверенные IPv4/IPv6
   закрепляет в pinned `httpcore2` backend: TCP подключается только к ним без
   повторного DNS, `Host`/SNI/проверка сертификата остаются по исходному
   hostname, same-origin redirects SDK идут через тот же backend. DNS-rebinding
   для MCP закрыт pinning'ом; сетевую egress-изоляцию приложение по-прежнему не
   заменяет.
2. **Только HTTP-транспорт.** `stdio` для пользовательских серверов запрещён:
   пользовательский `command` был бы исполнением произвольного кода.
3. **Ключ в Secret Vault и привязан к снимку запуска.** Токен шифруется в
   `app.user_secrets` (область `user_mcp`, привязка `mcp.<server_id>`; двоеточие
   запрещено доменом как разделитель AAD). `add_server` сохраняет токен до
   discovery и откатывает секрет при сбое; `save_token` и `refresh_tools`
   работают через Vault, `delete_server` отзывает секрет. UI передаёт значение
   из формы однократно в сервис и показывает только `token_configured`/
   `token_hint`; в `rx.State` токена нет. При приёме хода сервер снимает
   непрозрачные `secret_refs` владельца в `app.run_inputs` (id/scope/binding_key
   без значения); worker разрешает `SecretValue` по снимку при каждом вызове с
   проверкой владельца, отзыва и `allowed_hosts`. Нарушение egress даёт
   `SecretEgressViolationError` до DNS/HTTP; отозванный/недоступный секрет —
   типизированный отказ без сети. Вне запуска инструмент отвечает
   `authorization_required`; в логи, события и чекпоинт токен не попадает.
   **Снимок ссылок** не меняется при смене ключа в UI: новый ключ применяется к
   следующим запускам, а отзыв действует при следующем разрешении старого
   снимка. HITL-resume/requeue ссылки сохраняют. Ключ пользовательского
   LLM-провайдера устроен так же (привязка `provider.<provider_id>`); worker
   разрешает его на границе сборки модели. Ответ MCP редактируется от значения
   токена до `ToolMessage`/событий (`SecretRedactor`).
4. **Инструмент активен только после подтверждения.** Discovery создаёт все
   инструменты в состоянии `enabled=false`; пользователь подтверждает каждый
   отдельно.
5. **Схема фиксируется.** `schema_hash` — хэш канонической JSON Schema на момент
   подтверждения. Живая схема сверяется перед каждым вызовом; расхождение —
   `schema_version_mismatch`, вызов не исполняется.
6. **Риск классифицируем мы, а не сервер.** Аннотации MCP (`readOnlyHint`)
   — подсказка. Неизвестный инструмент считается `write`.
7. **Write/destructive требуют HITL.** Для них в пользовательский `AgentSpec`
   добавляется `interrupt_on`. Read-инструменты не прерывают run.
8. **Права проверяются перед каждым вызовом.** Инструмент спрашивает каталог:
   сервер активен и инструмент подтверждён. Отзыв посреди run даёт `NOT_ACTIVE`,
   а не исполнение из устаревшего графа. `UserMCPService` держит TTL-снимок
   экспонированного каталога на пользователя (5 с, `_CATALOG_CACHE_TTL_SEC`);
   успешные `exposed_tools`/`tool_allowed` читают один снимок, локальная мутация
   (`add_server`/`refresh_tools`/`set_tool_enabled`/`set_server_enabled`/
   `set_egress`/`delete_server`, а также ошибка refresh) вызывает
   `invalidate(user_id)` сразу, другой процесс — не позже TTL. Истёкшая запись
   удаляется до чтения, поэтому сбой БД не отдаёт устаревший снимок как свежий;
   при выключенной политике каталог не читается.
9. **Таймаут/транспорт write — `unknown_outcome` только после старта.** Если
   начавшийся write/destructive не ответил или соединение оборвалось, envelope
   получает `error_code=unknown_outcome`, `retryable=false`, `impact=high`:
   повтор без проверки состояния сервера запрещён. Сбой до старта (включая
   отказ SSRF-гарда/DNS и переполнение очереди) — retryable `unavailable`.
   Типизированные ошибки SDK нормализуются в `MCPCallError`: `INVALID_PARAMS`/
   `INVALID_REQUEST` → не-retryable `invalid_argument`, `METHOD_NOT_FOUND`/
   потеря сессии → `mcp_error`, `InputRequiredResult` → `input_required`;
   транспорт/таймаут на чтении → retryable `unavailable`.
10. **Каждый вызов аудируется.** `app.mcp_call_events` хранит user/server/tool,
    статус, reason code и digest аргументов; аргументы, результаты и токен — нет.
11. **`allow_data_egress` — декларация намерения, не технический контроль.**
    Флаг показывается в UI и предупреждает о передаче пользовательских данных,
    но не блокирует аргументы вызова: DLP-проверка не реализована.
12. **Namespace и provenance.** Инструмент модели — `mcp__user_<server>__<tool>`;
   префикс не даёт пользовательскому серверу подменить админский или доменный
   инструмент. Пользовательский инструмент несёт
   `metadata['mcp'] = {'server': ...}`: по маркеру его узнают tool search и
   очистка MCP-набора, а не по имени.
13. **Чужой сервер невидим.** Все операции проверяют `user_id`; иначе
    `NotFoundError`.
14. **Изменение каталога синхронизирует рантайм.** `UserMCPChangeService`
    сбрасывает кэш графов пользователя после успешной мутации; удаление сервера
    и замена токена отзывают/обновляют секрет в Vault внутри сценария, а не в UI.
    UI не выполняет эту последовательность сам: она работает и из CLI/API.
    Отзыв durable (`app.user_secrets.revoked_at`), поэтому следующий вызов в
    любом процессе получает отказ; `tool_allowed` дополнительно проверяется
    перед каждым вызовом, и выключение сервера/инструмента действует сразу.
15. **Поиск по MCP-инструментам единый.** Per-user граф пересобирает один
    middleware поиска (plain bind или гибридный native) по объединённым
    админским и пользовательским инструментам с provenance-маркером
    `metadata['mcp']`, подчиняясь `MCP_TOOL_SEARCH_ENABLED` и
    `MCP_TOOL_SEARCH_NATIVE_ENABLED`; второе `tool_search` не создаётся.
    Native-ветка доступна только для сертифицированной прямой модели и
    отключается при `capabilities.fallback_providers`; при пользовательском
    OpenAI-совместимом провайдере запрос остаётся в bind-ветке. Скрытие схемы
    до поиска — не авторизация: `interrupt_on`, grant-check, проверка ключа и
    схемы действуют на каждом вызове.

## Слои

| Слой | Где | Что делает |
|---|---|---|
| Домен | `src/domain/mcp.py` | `UserMCPServer`, `UserMCPTool`, риск, валидация URL, `schema_hash` |
| Порты | `src/application/mcp/ports.py` | `UserMCPRepositoryPort`, `UserMCPMutationPort`, `MCPDiscoveryPort` (принимает URL, `SecretValue` и `allowed_hosts`), `MCPAuditPort` |
| Сценарии | `src/application/mcp/service.py` | add/refresh/save_token/confirm/egress/delete, снимок для запуска, TTL-кэш каталога (5 с, инвалидация), ревизия; метаданные ключа и отзыв через `UserSecretsService` |
| Оркестрация | `src/application/mcp/changes.py` | мутация + инвалидация кэша графов; секрет отзывает/обновляет сам каталог |
| Хранилище | `src/infrastructure/persistence/mcp/user_mcp_{store,postgres}.py` | каталог, optimistic locking, сохранение подтверждения при неизменной схеме |
| Discovery | `src/infrastructure/mcp/discovery.py` | один вызов `tools/list` по URL и `SecretValue` с egress-проверкой до DNS/HTTP |
| Ключи | `src/application/secrets/`, `src/domain/secret_{bindings,egress}.py` | Secret Vault (`UserSecretsService`), привязки `mcp.<id>`/`provider.<id>`, egress-guard и редактирование ответа |
| Аудит | `src/infrastructure/persistence/mcp/mcp_audit_*.py` | метаданные вызовов и reason codes |
| Инструменты | `src/bootstrap/tools/user_mcp_tools.py` | `StructuredTool`, проверка гранта, ключа и схемы на каждом вызове; TTL-кэш discovery (5 с, ключ включает run/user/revision/url/tool/schema/token digest) |
| Агенты | `src/bootstrap/agents/user_agents.py` | LRU-кэш графов по `(agent_id, user_id, revision)`, `interrupt_on` и общий tool search |
| Поиск tools | `src/bootstrap/tools/mcp_tool_search.py` | один plain/hybrid middleware по MCP provenance-маркеру, выключатели `tool_search_enabled` и `tool_search_native_enabled` |
| UI | `src/ui_reflex/workspace/sections/mcp.py`, `src/ui_reflex/workspace/components/mcp.py`, раздел «Подключения» | форма сервера, однократная передача ключа в сервис, статус `token_configured`/`token_hint`, подтверждение инструментов; вызывает `UserMCPChangeService` |

## Поток

```text
UI (раздел «Подключения»; форма передаёт ключ один раз, в rx.State его нет)
  → UserMCPChangeService.add_server(name, https-url, token?)
      → UserMCPService: validate (https/public)
      → Secret Vault: сохранить токен (mcp.<server_id>) до discovery
      → discovery (list_tools) с SecretValue и allowed_hosts
      → app.mcp_servers + app.mcp_server_tools(enabled=false)
      → при сбое discovery: отзыв только что сохранённого секрета
  → пользователь подтверждает инструмент
      → set_tool_enabled → revision += 1
  → save_token обновляет Vault и перечитывает каталог

Чат
  → AcceptTurnUseCase: сервер снимает непрозрачные secret_refs владельца
      → app.run_inputs(prompt, secret_refs)
  → worker claim → читает secret_refs → executor привязывает снимок к запуску
  → UserAgentProvider.resolve(agent_id, user_id)
      → revision token = hash(active servers + enabled tools + schema_hash)
      → кэш графа (LRU 16) → build_agent(spec + mcp tools + interrupt_on + tool search)
  → вызов инструмента
      → grant-check (сервер активен, инструмент подтверждён)
      → resolve_egress_secret по secret_refs запуска (владелец, отзыв, allowed_hosts)
      → одноразовый MCP-клиент по HTTPS (создаётся и закрывается внутри вызова)
      → discovery: TTL-кэш 5 с (сброс при сбое/смене схемы/ключа) → иначе tools/list
      → schema_hash == подтверждённый? (проверяется каждый вызов)
      → call_tool → sanitize + redact от токена → envelope (untrusted_data)
  → write/destructive → HITL interrupt → карточка «Внешний инструмент»
      → approve/reject → Command(resume=...) без мутации данных
```

Кэш discovery локальный для созданного инструмента (`_DISCOVERY_CACHE_TTL_SEC =
5.0`, не более 16 записей). Ключ — `(run_id, user_id, server_id,
server_revision, url, tool_name, expected_hash, токен-digest первые 16 hex)`:
сырой токен в ключ и кэш не попадает и живёт только внутри вызова; смена ключа,
ревизии, URL, схемы или run даёт промах, а любой сбой/таймаут/`schema_mismatch`
удаляет запись. `MCPClientManager` всё равно создаётся и закрывается на каждый
вызов, поэтому credential не переживает вызов даже при попадании в кэш.

## Конфиг

```toml
# фрагмент MCPConfig; в поставке config/mcp.toml нет — значения меняются env (MCP_*)
user_connectors_enabled = false
max_servers_per_user = 5
max_tools_per_server = 40
user_timeout_sec = 30.0
```

`user_connectors_enabled` не зависит от админского `enabled`: пользовательские
серверы живут в БД, а не в TOML. По умолчанию всё выключено.

`tool_search_enabled` (env `MCP_TOOL_SEARCH_ENABLED`, по умолчанию `true`)
управляет поиском по MCP-инструментам в обоих графах; `false` убирает
middleware поиска и оставляет MCP-инструменты видимыми напрямую.
`tool_search_native_enabled` (env `MCP_TOOL_SEARCH_NATIVE_ENABLED`, по
умолчанию `false`) включает провайдерский native-поиск только для
сертифицированной прямой модели и без fallback-провайдеров; при отличии
модели или provider-профиля запрос уходит в bind-ветку. Native отправляет
отложенные схемы MCP провайдеру, поэтому включается осознанно.

## HITL для внешних инструментов

`ProposalService.create_from_action` для имени с префиксом `mcp__` создаёт
предложение `section='mcp_tool'` с `evidence.kind='mcp_tool'`,
`tool` и digest аргументов. `ResolveApprovalUseCase` для такого предложения не
трогает пользовательские данные и декларативную память; решение уходит в `Command(resume=...)`.
UI показывает аргументы как недоверенные данные, без diff.

## Reason codes аудита

`OK`, `NOT_ACTIVE`, `AUTHORIZATION_REQUIRED`, `SCHEMA_VERSION_MISMATCH`,
`TOOL_NOT_DISCLOSED`, `EXECUTOR_UNAVAILABLE`, `UNKNOWN_OUTCOME`, `MCP_ERROR`.

## Остаточные риски

- DNS-rebinding для пользовательских MCP закрыт pinning'ом TCP-соединения к
  проверенному публичному IP (`UrlGuard.resolve_public_hosts` →
  `_PinnedNetworkBackend`) с сохранением `Host`/SNI/проверки сертификата по
  исходному hostname и тем же backend для same-origin redirects; для внешних
  клиентов без pinning'а (web-fetch, поиск, LLM-провайдеры) остаётся остаточным
  риском.
- TLS пользовательского MCP доверяет системному хранилищу CA
  (`default_ssl_context(_trust_env=False)`): `SSL_CERT_FILE`/`SSL_CERT_DIR` и
  env-прокси не читаются, отдельной настройки custom CA у MCP нет.
- TTL-кэш каталога (5 с) означает, что отзыв прав из другого процесса виден не
  позже окна; локальная мутация сбрасывает снимок сразу.
- Токен хранится зашифрованным в `app.user_secrets` до отзыва/удаления; в
  `app.run_inputs` лежат только непрозрачные `secret_refs`, а значение
  расшифровывается на время вызова в памяти worker'а и редактируется из
  ответа/событий. Компрометация БД без KEK не раскрывает секрет; компрометация
  процесса worker'а во время вызова — остаточное окно.
- Снимок `secret_refs` фиксируется при приёме: смена ключа в UI не влияет на
  уже принятый запуск, но отзыв секрета действует при следующем разрешении
  снимка; новый ключ применяется к следующим запускам.
- Egress ограничен `allowed_hosts` и pinned-адресом: cross-origin redirect не
  выполняется, а `Authorization` не переносится на другой хост.
- Сервер может изменить поведение инструмента, не меняя схему; доверие к
  пользовательскому серверу — выбор пользователя.
- Квоты на частоту вызовов не реализованы: только таймаут и лимит результата.
- `allow_data_egress` не блокирует передачу данных: это декларация, не DLP.
- Аудит пишется best-effort: сбой БД не отменяет уже начатый внешний вызов.

## Тесты

- `tests/unit/test_user_mcp.py` — URL/SSRF, риск, лимиты, подтверждение,
  сброс подтверждения при смене схемы, egress, удаление, чужой сервер.
- `tests/unit/test_user_mcp_tools.py` — ключ из Secret Vault, drift схемы, грант,
  `unknown_outcome`, аудит, envelope и редактирование токена в ответе.
- `tests/unit/application/test_secret_vault_runtime_integration.py` — сохранение
  токена до discovery, откат при сбое, `save_token`/`refresh_tools` из Vault,
  отзыв при удалении, egress-отказ до discovery.
- `tests/unit/infrastructure/test_secret_redaction.py` — маскирование значения
  токена, chunk-boundary и события.
- `tests/unit/test_user_mcp_write_failure.py` — нормализованные ошибки SDK:
  не-retryable `invalid_argument`/`mcp_error`/`input_required`, retryable
  транспорт до старта и `unknown_outcome` только для начавшегося write.
- `tests/unit/test_user_mcp_discovery_cache.py` — повторный вызов в окне не
  повторяет `list_tools`, смена токена/сбой/схема сбрасывают discovery, клиент
  закрывается, токен не попадает в лог.
- `tests/unit/infrastructure/test_mcp_pinning.py` — discovery и
  пользовательский tool используют pinned-транспорт с проверенным IP,
  токеном из Vault, egress-проверкой до DNS и закрытием ресурсов.
- `tests/unit/application/test_user_mcp_catalog_cache.py` — TTL-снимок каталога
  (5 с), немедленная инвалидация мутацией, fail-closed на истёкшем снимке.
- `tests/unit/infrastructure/test_run_store_input_immutability.py` — снимок
  ссылок при приёме не переписывается сменой ключа в UI; resume сохраняет
  ссылки.
- `tests/unit/test_user_agents.py` — HITL только для write/destructive, кэш по
  ревизии, fallback на базовый агент, единый tool search для админских и
  пользовательских MCP, native-флаг и fallback-запрет при per-user сборке.
- `tests/unit/test_hitl_tool_approval.py` — карточка без мутации, approve/reject.
- `tests/unit/application/test_worker.py` — перенос `secret_refs` и отсутствие
  сырых секретов в событиях.
- `tests/integration/test_postgres_user_mcp.py` — каталог и секреты на живом
  PostgreSQL.

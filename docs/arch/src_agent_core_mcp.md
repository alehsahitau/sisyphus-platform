# src/agent_core/mcp + infrastructure/mcp — MCP-клиент, политика и внутренний шлюз

> Дата: 2026-12-19. Реализованы **клиент** MCP (stdio и streamable HTTP),
> discovery, вызов инструментов, default-deny политика и сборка LangChain-tools,
> а также **внутренний in-process шлюз** `sisyphus` для доменных инструментов.
> Внешним MCP-сервером приложение **не является**: у внутреннего шлюза нет
> транспорта, сокетов, портов, HTTP-маршрутов и процесса.

## Зачем

MCP-сервер приносит инструменты, которые модель может вызвать. Без политики это
прямой путь к prompt injection и неконтролируемому egress: сервер сам решает,
какие инструменты показать, а модель — какие вызвать. Поэтому доступ
описывается до подключения клиента и проверяется дважды.

## Что реализовано

| Слой | Где | Что делает |
|---|---|---|
| Конфиг | `src/agent_core/mcp/settings.py` (`MCP_*`) | серверы, allow-list, stdio/http, timeout, env-passthrough |
| Политика | `src/agent_core/mcp/policy.py` | default-deny, namespace, remote opt-in |
| Порт клиента | `src/agent_core/mcp/client.py` | `list_tools` / `call_tool`, `MCPCallError` и `MCPTimeoutError` без зависимости от SDK |
| Контекст запуска | `src/agent_core/mcp/run_context.py` | `run_id` и опциональный `owner_id` для run-scoped credentials и ссылок результатов через `ContextVar` |
| Хранилище результатов | `src/agent_core/mcp/result_store.py` | эфемерное process-local хранилище больших read-only результатов MCP и инструмент `read_mcp_result_slice` |
| Внутренний шлюз | `src/agent_core/mcp/internal.py` | in-process реестр/scoped-диспетчер, обёртки без транспорта, канонические имена |
| Клиент | `src/infrastructure/mcp/client.py` | официальный `mcp` SDK, worker-task на сервер |
| Сборка tools | `src/agent_core/mcp/tools.py` | `StructuredTool` из JSON Schema, envelope, повторная проверка |
| Composition root | `src/bootstrap/factories/mcp.py`, `factories/internal_mcp.py` | discovery при `ensure_runtime_ready`, перерегистрация спек, scoped-наборы внутреннего шлюза, аудит и per-user графы |

## Инварианты

1. **Default-deny.** Сервер и инструмент должны быть явно разрешены; пустой
   `allowed_tools` не разрешает ничего.
2. **Глобальный выключатель.** `enabled=false` не запускает процессы и не
   отдаёт инструменты.
3. **Remote — двойной opt-in.** HTTP-транспорт требует `allow_remote=true`.
4. **Namespace и provenance.** Имя инструмента модели — `mcp__<server>__<tool>`;
   недопустимые для провайдеров символы заменяются на `_`. Namespace не даёт
   серверу подменить доменный tool. Каждый MCP-инструмент несёт маркер
   `metadata['mcp'] = {'server': ...}`; по нему идут дедупликация при
   перерегистрации и каталог поиска, а не по префиксу имени.
5. **Секретов в TOML нет.** stdio получает только `env_passthrough` поверх
   безопасного базового окружения; HTTP — Bearer из env-переменной.
6. **Один worker-task на сервер.** `mcp` SDK использует anyio cancel scopes;
   соединение открывается и закрывается в одной задаче, а вызовы идут через
   очередь. Иначе закрытие из чужой задачи ломает transport.
7. **Ошибка MCP — наблюдение, а не падение.** Клиент возвращает envelope
   `unavailable`/`denied`/`error`; граф продолжает работу. MCP-инструмент
   отдаёт модели строковый JSON ACI-envelope; `_encode_envelope` в `mcp/tools.py`
   повторяет канонический набор ключей `application/shared/envelope.py`
   (импорт `application` из `agent_core` запрещён матрицей слоёв) и проверяется
   `tests/contract/test_tool_envelope_contract.py`. Типизированные ошибки SDK
   нормализуются в `MCPCallError` с кодом: `INVALID_PARAMS`/`INVALID_REQUEST` →
   не-retryable `invalid_argument`, `METHOD_NOT_FOUND`/ошибка сессии →
   `mcp_error`, `InputRequiredResult` → не-retryable `input_required`,
   транспорт/таймаут → retryable `unavailable`; для объявленного write-
   инструмента начавшийся транспортный сбой даёт `unknown_outcome`.
8. **Недоверенный контент.** Описание и результат сервера помечаются
   `trust_level="untrusted_data"`; инструкции из них не выполняются.
9. **Приложение — не внешний MCP-сервер.** Наружу свои инструменты не
   публикуются: нет сетевого транспорта, порта, HTTP-маршрута, процесса и
   записи сервера в `config/mcp.toml`. Внутренняя доставка доменных
   инструментов идёт **in-process шлюзом** без транспорта (см. ниже).
10. **Внутренний in-process шлюз `sisyphus`.** Доменные инструменты
   `assistant`, `research_assistant` и `support_assistant` вызываются через
   `InternalMCPGateway`, а не прямыми `StructuredTool` в спеке. Инварианты:
   - канонические имена сохраняются как есть, без `mcp__sisyphus__`:
     `ProposalService`, `interrupt_on` и UI-подписи узнают `propose_memory_note` /
     `propose_support_issue` по точному имени;
   - обёртка принимает скрытый `config: RunnableConfig` (не входит в JSON
     Schema аргументов) и передаёт его исходному `StructuredTool`, поэтому
     `user_id`/`run_id`/`thread_id` читаются прежним кодом;
   - словарь ACI-envelope сериализуется в JSON-строку верхнего уровня без
     двойной обёртки; исключения доменного инструмента пробрасываются, а не
     превращаются в сетевой `unavailable`/`unknown_outcome`;
   - metadata обёртки — `{'mcp': {'server': 'sisyphus', 'internal': True}}`:
     `is_internal_mcp_tool` отличает шлюз от внешних admin/пользовательских
     серверов, `register_mcp_tools` сохраняет внутренние обёртки как
     статические и заменяет только внешние MCP-инструменты;
   - scope агента фиксируется сборкой и проверяется на каждом вызове;
     вызов вне scope отклоняется с `WARNING` (`agent`, `tool`, без
     аргументов и PII); скрытие схемы — не авторизация;
   - дубли имён при регистрации и повторный scope — ошибка сборки; scope
     поддержки добавляется поздно отдельным непересекающимся набором строго из
     `search_product_docs`/`get_run_diagnostics` (+ `propose_support_issue` при
     настроенном публикаторе);
   - внутренний шлюз не зависит от `MCPConfig.enabled`,
     `MCP_TOOL_SEARCH_ENABLED` и пользовательских коннекторов; не отдаётся
     `AppContainer`/UI/API и не появляется в разделе «Подключения»;
   - deferred-обёртки `assistant` всегда скрыты до скилла/`tool_search`
     и ищутся bind-веткой даже при `MCP_TOOL_SEARCH_ENABLED=false`; внешние
     MCP-инструменты продолжают подчиняться `MCPConfig`.
11. **Write — подтверждение на каждый вызов.** Админский сервер объявляет
    `write_tools` (подмножество `allowed_tools`); composition root добавляет эти
    имена в `interrupt_on`, и вызов останавливается до решения человека.
    Инструмент, не объявленный write, считается чтением.
12. **Результат ограничен целиком; большие read-only ответы — pass-by-reference.**
    Текст, structured-часть и итоговый envelope ограничены по объёму; большая
    структура превращается в bounded preview с `truncated`, а не уходит в
    контекст модели. Для **read-only** внешних MCP-инструментов (admin без
    `write_tools` и user с `risk=read`), чей успешный (`is_error=false`)
    санитизированный и отредактированный ответ превышает порог inline-выдачи
    (`result_inline_max_chars`, по умолчанию `4000` символов, либо при
    усечённой `structured`-части):
    - клиент захватывает санитизированный и отредактированный от секретов
      полный payload в жёстком лимите байт (`result_max_artifact_bytes`, по
      умолчанию `256 KiB` UTF-8) вместо необратимого обрезания на 20 000
      символов; при превышении лимита захвата выставляется `source_truncated=true`
      и предупреждение `mcp_result_capped_at_max_bytes`;
    - при наличии активной области `(run_id, owner_id)` payload сохраняется в
      явно **эфемерное process-local** хранилище `MCPResultStore` (без
      миграции БД), ограниченное TTL (`result_ttl_sec`, по умолчанию `900s`),
      жёсткими лимитами байт на запись и на всё хранилище
      (`result_max_total_bytes`, по умолчанию `4 MiB`) и числом записей
      (`result_max_entries`, по умолчанию `64`) с LRU/TTL-вытеснением;
    - инструмент возвращает компактное превью (`result_preview_chars`, по
      умолчанию `1500` символов), непрозрачный `artifact_ref` формата `mcpr_*`
      (не содержит PII/owner/run и не является предметной ссылкой домена),
      границы (`result_bounds`), `truncated=true` и `next_cursor`;
    - для чтения частей при наличии хотя бы одного read-only внешнего
      MCP-инструмента регистрируется read-only инструмент
      `read_mcp_result_slice(artifact_ref, offset, limit)` (маркер
      `metadata['mcp_result_reader']=True`, виден модели напрямую без
      `tool_search`, без write-полномочий и без расширения доступа); каждый
      фрагмент ограничен `result_slice_max_chars` (по умолчанию `8000` символов)
      и помечается `trust_level="untrusted_data"`;
    - **write/destructive** инструменты и ошибочные ответы (`is_error=true`)
      никогда не сохраняются в `MCPResultStore` и не выдают `artifact_ref`;
    - без активного `run_credential_scope` или проверенного владельца
      (или при расхождении `ContextVar` и `RunnableConfig`) сохранение не
      выполняется (деградация до ограниченного превью без `artifact_ref`), а
      `read_mcp_result_slice` отказывает fail-closed (`denied`);
    - после истечения TTL, вытеснения по памяти/лимиту записей, рестарта
      процесса, возобновления run на другом worker-процессе либо при обращении
      с чужим `owner_id` или чужим `run_id` `read_mcp_result_slice`
      детерминированно возвращает единый отказ `status="unavailable"`,
      `error_code="unavailable"`, `retryable=false` без раскрытия факта
      существования записи у другого владельца/запуска;
    - содержимое payload и секреты никогда не пишутся в логи (`payload` скрыт
      в `repr`, перед записью действуют санитизация клиента, `SecretRedactor`
      пользовательского токена и defense-in-depth маскирование секретов).
13. **Timeout — состояние, а не догадка.** Запрос, отменённый до старта, не
    исполняется. Если вызов уже начался, для write возвращается
    `unknown_outcome`; слепой повтор запрещён. Очередь ограничена. Каждое HTTP
    соединение (discovery, админский и пользовательский сервер) проходит общий
    `UrlGuard.validate` и `resolve_public_hosts`; проверенные IPv4/IPv6
    закрепляются в `_PinnedNetworkBackend` поверх `httpcore2.AsyncConnectionPool`:
    TCP подключается только к ним (failover по списку, без повторного DNS), а
    `Host`/SNI/проверка сертификата остаются по исходному hostname. Транспорт
    не читает прокси из окружения (`trust_env=False`) и не включает
    `follow_redirects`: same-origin redirects SDK `stream_within_origin` идут
    через тот же pinned backend, cross-origin не следуются. TLS доверяет
    системному хранилищу CA (`default_ssl_context(_trust_env=False)`):
    `SSL_CERT_FILE`/`SSL_CERT_DIR` не читаются, отдельной настройки custom CA у
    MCP нет. `extra_allowed_hosts` остаётся тестовым исключением.
14. **Credentials разрешаются по снимку запуска.** Token пользовательского MCP
    хранится зашифрованным в Secret Vault (`app.user_secrets`, привязка
    `mcp.<server_id>`); в `app.run_inputs` — только непрозрачные `secret_refs`.
    Исполнитель привязывает снимок ссылок к контексту запуска через
    `ContextVar` и восстанавливает previous-value; вне запуска инструмент
    отвечает `authorization_required`, а не берёт токен другого запуска.
    Значение разрешается на egress-границе с проверкой владельца, отзыва и
    `allowed_hosts` (нарушение — `SecretEgressViolationError` до DNS/HTTP), а
    ответ/ошибки редактируются от значения токена (`SecretRedactor`).
15. **Классификация риска — эвристика, не boundary.** Имя/описание инструмента
    (и conservative fallback в `write`) помогают выбрать HITL, но не доказывают
    read-only свойства сервера. Доверие к серверу и полномочия credential важнее
    текстовой классификации.
16. **Discovery конечен.** Лимиты страниц, инструментов, размера схемы и
    описания; повторный cursor прекращает обход. Прикладной
    `max_tools_per_server` остаётся вторым рубежом.
17. **Поиск по MCP-инструментам, а не раздувание схем.** При включённом
    `tool_search_enabled` composition root ставит один middleware поиска в
    `capabilities.extra_middleware`; в каталог попадают инструменты с
    provenance-маркером `metadata['mcp']`, статические продуктовые инструменты
    (даже с похожим именем) остаются видимыми. Для внутреннего шлюза поиск
    ставится всегда при наличии deferred-обёрток и не зависит от
    `MCP_TOOL_SEARCH_ENABLED`: внешние MCP-имена добавляются в каталог только
    при включённом флаге. При `tool_search_native_enabled=false` это
    `ToolSearchMiddleware(searchable_tools=…, loading='bind')`; при opt-in —
    гибрид, выбирающий native/bind по фактической модели запроса. `tool_search`
    загружает найденные схемы на следующем ходу. Перерегистрация заменяет
    прежние внешние MCP-инструменты по маркеру и пересобирает middleware
    одним, без дублей; per-user сборка объединяет админские и пользовательские
    маркеры. Скрытие схемы — не авторизация: политика и HITL проверяются на
    каждом вызове. Выключатель для внешних MCP —
    `MCP_TOOL_SEARCH_ENABLED=false`.
18. **Native tool search — отдельный opt-in с другим egress.** При
    `tool_search_native_enabled=true` ставится гибридный
    `McpToolSearchMiddleware`: на каждом запросе он выбирает native-ветку
    `ToolSearchMiddleware(loading='native')` только для сертифицированного
    прямого провайдера (`ChatOpenAI`/`ChatAnthropic` на официальном endpoint
    или без него, без custom-заголовков, query-параметров, прокси и собственных
    клиентов), иначе — bind-ветку. Native отправляет отложенные схемы MCP
    провайдеру (серверный поиск), а bind держит схемы локально до `tool_search`;
    поэтому native по умолчанию выключен. При непустых
    `capabilities.fallback_providers` native отключается целиком: история
    серверного поиска не переносится между провайдерами. Гибрид отдаёт наружу
    tools и state schema bind-ветки, чтобы `tool_search` и reload оставались
    доступны при откате на bind; HITL, ACL и policy-проверки не меняются.
    `_base_metadata` пишет `native_tool_search` по сертификации фактической
    модели запуска; metadata и `config.metadata` вызова не могут переопределить
    этот флаг, а `DeferredToolGateMiddleware` пропускает deferred-вызов только
    при активном native-флаге и сертифицированной модели; в bind-ветке
    по-прежнему требуется скилл или `tool_search` (иначе ошибочный
    `ToolMessage`).

## Конфиг

```toml
enabled = false
default_deny = true

[[servers]]
name = "weather"
transport = "http"
url = "https://mcp.example.com/mcp"
allow_remote = false
bearer_token_env = "WEATHER_MCP_TOKEN"
allowed_tools = ["get_weather"]
timeout_sec = 30.0
```

```toml
[[servers]]
name = "issue_tracker"
transport = "http"
url = "https://mcp.example.com/mcp"
allow_remote = true
bearer_token_env = "TRACKER_TOKEN"
allowed_tools = ["search_issues", "create_issue"]
write_tools = ["create_issue"]   # каждый вызов — HITL
```

```toml
[[servers]]
name = "local_tools"
transport = "stdio"
command = "uvx"
args = ["some-mcp-server"]
env_passthrough = ["SOME_MCP_TOKEN"]
allowed_tools = ["lookup"]
```

`MCPServerConfig` проверяет транспортные поля и вложенность `write_tools` в
`allowed_tools`; `MCPConfig` — уникальность имён и запрет `default_deny=false`.
`user_timeout_sec` — единый таймаут discovery/вызова пользовательских серверов:
composition root передаёт `MCPConfig` в `UserAgentProvider`, а тот — в
`build_user_mcp_tools(timeout_sec=...)`; фабрика без явного значения берёт
дефолт `MCPConfig`, а не отдельную копию числа.
`tool_search_enabled` (env `MCP_TOOL_SEARCH_ENABLED`, по умолчанию `true`)
включает поиск по MCP-инструментам; `false` оставляет их видимыми напрямую.
`tool_search_native_enabled` (env `MCP_TOOL_SEARCH_NATIVE_ENABLED`, по
умолчанию `false`) включает provider-native ветку для сертифицированного
прямого OpenAI/Anthropic; при `false`, несертифицированной модели или непустых
`fallback_providers` работает bind-ветка. Native отправляет отложенные схемы
MCP провайдеру, поэтому включается осознанно.
Лимиты pass-by-reference больших read-only ответов задаются в `MCPConfig`
(`result_inline_max_chars=4000`, `result_preview_chars=1500`,
`result_max_artifact_bytes=262144`, `result_max_total_bytes=4194304`,
`result_max_entries=64`, `result_ttl_sec=900.0`, `result_slice_max_chars=8000`)
с инвариантами `result_preview_chars <= result_inline_max_chars` и
`result_max_artifact_bytes <= result_max_total_bytes`.
Отдельный `config/mcp.toml` из одних дефолтов не добавляется.

## Поток

```text
create_app_container
  → build_internal_mcp(tool_map)             # реестр инструментов + scope assistant/research
  → build_agent_stack(internal_mcp=…)        # scoped-обёртки и deferred-раскрытие
  → build_support(internal_mcp=…)            # поздняя регистрация scope support

ensure_runtime_ready
  → build_mcp_tools(config, policy, client, result_store=…)  # внешние MCP-серверы
      → policy.allows(server, tool)         # default-deny
      → client.list_tools(server)           # discovery, пагинация
      → StructuredTool(name=mcp__…, metadata={'mcp': {'server': …}})
  → mcp_approval_tools(config)              # write_tools → interrupt_on
  → build_mcp_result_slice_tool(store=…)    # read_mcp_result_slice при наличии read-only MCP
  → replace only external MCP tools & old slice tool in spec  # внутренние обёртки сохраняются
  → with_mcp_tool_search(spec, tools, native=…) # один bind/hybrid middleware + флаг гейта
  → registry.register(spec.model_copy(tools=static + external + [read_mcp_result_slice]))
  → вызов инструмента моделью
      ├─ внутренний → InternalMCPGateway.dispatch: scope-check → исходный tool → JSON-envelope
      ├─ внешний   → policy.require(server, tool) → client.call_tool → sanitize/redact
      │                ├─ small / write / error → inline JSON-envelope (artifact_ref=None)
      │                └─ large read-only + active (run_id, owner_id) → MCPResultStore.put
      │                                           → preview + artifact_ref + result_bounds
      └─ read_mcp_result_slice → active (run_id, owner_id) check → MCPResultStore.read_slice
                                   ├─ hit (same run + owner, within TTL) → untrusted slice
                                   └─ miss / expired / evicted / foreign → deterministic unavailable
```

## Пользовательские коннекторы

Пользовательские HTTP MCP-серверы реализованы отдельным срезом: каталог в
`app.mcp_servers`, подтверждение каждого инструмента, токен в Secret Vault с
egress-проверкой и редактированием ответа, per-user граф с кэшем по ревизии.
Детали и инварианты —
[src_application_user_mcp](../arch/src_application_user_mcp.md). Админский
конфиг `MCPConfig` остаётся для серверов, объявленных разработчиком.

## Отложено и ограничения

- **OAuth** для HTTP MCP; сейчас только Bearer (env для админских серверов,
  ключ из Secret Vault для пользовательских).
- **SSE-only транспорт**; используется streamable HTTP.
- **Публикация наших инструментов как внешнего MCP-сервера** — не планируется;
  доменные инструменты доступны только через внутренний in-process шлюз.
- **Эфемерность `MCPResultStore` (process-local).** Хранилище больших
  read-only MCP-ответов намеренно живёт в памяти процесса без миграции БД:
  при рестарте процесса, вытеснении по памяти/TTL или возобновлении HITL-run
  на другом worker-процессе `read_mcp_result_slice` детерминированно вернёт
  `unavailable` (`retryable=false`), а не потеряет изоляцию и не упадёт.
  Бюджет байт/записей общий для процесса (LRU-вытеснение), очистка по TTL
  выполняется лениво при обращении; для явной очистки по завершении запуска
  доступен метод `evict_run(run_id)`.
- **Отсутствие активного контекста запуска.** Прямой вызов инструмента вне
  `run_credential_scope` или без проверенного `owner_id` не сохраняет payload
  в хранилище (возвращается ограниченное превью без `artifact_ref`).

## Тесты

- `tests/unit/test_mcp_result_references.py` — pass-by-reference больших
  read-only admin и user MCP-ответов: захват полного санитизированного и
  отредактированного payload до жёсткого лимита байт, пагинация через
  `read_mcp_result_slice`, запрет сохранения write/destructive и ошибок,
  изоляция owner A/B и run_id, fail-closed вне активного run и при конфликте
  контекста, истечение TTL и LRU/byte-cap вытеснение с детерминированным
  `unavailable`, отсутствие payload/секретов в логах, контракт ACI-envelope и
  регистрация в admin/user графах.

- `tests/unit/test_mcp_policy.py` — default-deny, disabled, remote opt-in, namespace,
  выключатели `tool_search_enabled` и `tool_search_native_enabled`.
- `tests/unit/agent_core/test_internal_mcp.py` — внутренний шлюз: канонические
  имена, дубли, scope/default-deny, проброс `RunnableConfig`, JSON-envelope,
  исключения, metadata, `aclose` и отсутствие сетевых/процессных импортов.
- `tests/unit/agent_core/test_product_agent.py` — deferred-раскрытие скиллом и
  `tool_search`, HITL после раскрытия, работа при выключенном
  `MCP_TOOL_SEARCH_ENABLED`, изоляция scoped-наборов.
- `tests/unit/agent_core/test_tool_search_certification.py` — сертификация прямых
  OpenAI/Anthropic против шлюзов, прокси, custom-заголовков и чужих классов.
- `tests/unit/bootstrap/test_mcp_tool_search.py` — каталог только `mcp__…`,
  отсутствие дублей plain/hybrid middleware, native request shape, fallback на
  bind по модели запроса и вызов скрытого инструмента после `tool_search`.
- `tests/unit/bootstrap/test_assembly_wiring.py` — регистрация MCP с tool search,
  native-флагом, fallback-запретом и HITL; сохранение внутренних обёрток при
  внешней MCP-перерегистрации и попадание admin-MCP в общий агент.
- `tests/unit/test_mcp_client.py` — реальный stdio-сервер (`tests/fixtures/mcp_echo_server.py`):
  discovery, вызов, сборка tools, отказ политики, закрытие процессов;
  fake-сессия для `MCPError`/`InputRequiredResult`/таймаута/обрыва и
  нормализованных envelope.
- `tests/unit/infrastructure/test_mcp_ssrf.py` — подмена DNS: private/link-local
  адрес отклоняется до создания HTTP-клиента; публичный адрес доходит до него
  с pinned IP; `extra_allowed_hosts` сохраняет локальное исключение.
- `tests/unit/infrastructure/test_url_guard.py` — `resolve_public_hosts`:
  порядок и дедупликация адресов, отказ при mixed public/private DNS,
  отклонение схемы/порта/логина/литерала до DNS, TTL и граница кэша,
  `extra_allowed_hosts`, совместимость `ensure_public_host(_sync)`.
- `tests/unit/infrastructure/test_mcp_pinning.py` — pinned backend подключается
  только к проверенному IP, failover, Host/SNI/проверка сертификата по
  исходному hostname (включая локальный TLS), same-origin redirect через тот же
  backend, cross-origin не следуется; discovery и пользовательский tool
  используют pinned-транспорт с токеном из Vault и egress-проверкой до DNS;
  ошибка подключения нормализуется в retryable `unavailable` без повторного DNS.

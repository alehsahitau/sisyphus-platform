# src/agent_core/mcp + infrastructure/mcp — MCP-клиент и политика

> Дата: 2026-10-31. Реализован **клиент** MCP (stdio и streamable HTTP),
> discovery, вызов инструментов, default-deny политика и сборка LangChain-tools.
> Само приложение MCP-сервером **не является** и не будет.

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
| Порт клиента | `src/agent_core/mcp/client.py` | `list_tools` / `call_tool` и `MCPTimeoutError` без зависимости от SDK |
| Контекст запуска | `src/agent_core/mcp/run_context.py` | `run_id` для run-scoped credentials через `ContextVar` |
| Клиент | `src/infrastructure/mcp/client.py` | официальный `mcp` SDK, worker-task на сервер |
| Сборка tools | `src/agent_core/mcp/tools.py` | `StructuredTool` из JSON Schema, envelope, повторная проверка |
| Composition root | `src/bootstrap/factories/mcp.py` | discovery при `ensure_runtime_ready`, перерегистрация спек, аудит и per-user графы |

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
   `unavailable`/`denied`/`mcp_error`; граф продолжает работу.
8. **Недоверенный контент.** Описание и результат сервера помечаются
   `trust_level="untrusted_data"`; инструкции из них не выполняются.
9. **Приложение — не MCP-сервер.** Мы только клиент; наружу свои инструменты
   не публикуем.
10. **Write — подтверждение на каждый вызов.** Админский сервер объявляет
    `write_tools` (подмножество `allowed_tools`); composition root добавляет эти
    имена в `interrupt_on`, и вызов останавливается до решения человека.
    Инструмент, не объявленный write, считается чтением.
11. **Результат ограничен целиком.** Текст, structured-часть и итоговый
    envelope ограничены по объёму; большая структура превращается в bounded
    preview с `truncated`, а не уходит в контекст модели.
12. **Timeout — состояние, а не догадка.** Запрос, отменённый до старта, не
    исполняется. Если вызов уже начался, для write возвращается
    `unknown_outcome`; слепой повтор запрещён. Очередь ограничена.
13. **Credentials принадлежат запуску.** Ключ хранится по
    `(user_id, run_id, server_id)`; `run_id` приходит из `ContextVar`, который
    выставляет исполнитель. Вне контекста запуска инструмент отвечает
    `authorization_required`, а не берёт токен другого запуска. На терминальном
    статусе credential удаляется; TTL и bound по числу записей не дают RAM
    расти бесконечно.
14. **Классификация риска — эвристика, не boundary.** Имя/описание инструмента
    (и conservative fallback в `write`) помогают выбрать HITL, но не доказывают
    read-only свойства сервера. Доверие к серверу и полномочия credential важнее
    текстовой классификации.
15. **Discovery конечен.** Лимиты страниц, инструментов, размера схемы и
    описания; повторный cursor прекращает обход. Прикладной
    `max_tools_per_server` остаётся вторым рубежом.
16. **Поиск по MCP-инструментам, а не раздувание схем.** При включённом
    `tool_search_enabled` composition root ставит один middleware поиска в
    `capabilities.extra_middleware`; в каталог попадают только инструменты с
    provenance-маркером `metadata['mcp']`, статические продуктовые инструменты
    (даже с похожим именем) остаются видимыми. По умолчанию это
    `ToolSearchMiddleware(searchable_tools=…, loading='bind')`; `tool_search`
    загружает найденные схемы на следующем ходу. Перерегистрация заменяет
    прежние MCP-инструменты по маркеру и пересобирает middleware одним, без
    дублей; per-user сборка объединяет админские и пользовательские маркеры.
    Скрытие схемы — не авторизация: политика и HITL проверяются на каждом
    вызове. Выключатель — `MCP_TOOL_SEARCH_ENABLED=false`.
17. **Native tool search — отдельный opt-in с другим egress.** При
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
`tool_search_enabled` (env `MCP_TOOL_SEARCH_ENABLED`, по умолчанию `true`)
включает поиск по MCP-инструментам; `false` оставляет их видимыми напрямую.
`tool_search_native_enabled` (env `MCP_TOOL_SEARCH_NATIVE_ENABLED`, по
умолчанию `false`) включает provider-native ветку для сертифицированного
прямого OpenAI/Anthropic; при `false`, несертифицированной модели или непустых
`fallback_providers` работает bind-ветка. Native отправляет отложенные схемы
MCP провайдеру, поэтому включается осознанно.
Отдельный `config/mcp.toml` из одних дефолтов не добавляется.

## Поток

```text
ensure_runtime_ready
  → build_mcp_tools(config, policy, client)
      → policy.allows(server, tool)         # default-deny
      → client.list_tools(server)           # discovery, пагинация
      → StructuredTool(name=mcp__…, metadata={'mcp': {'server': …}})
  → mcp_approval_tools(config)              # write_tools → interrupt_on
  → replace marked MCP tools in spec         # статические tools сохраняются
  → with_mcp_tool_search(spec, tools, native=…) # один bind/hybrid middleware по MCP-маркеру
  → registry.register(spec.model_copy(tools=product + mcp))
  → вызов инструмента моделью
      → policy.require(server, tool)        # повторно
      → client.call_tool → envelope
```

## Пользовательские коннекторы

Пользовательские HTTP MCP-серверы реализованы отдельным срезом: каталог в
`app.mcp_servers`, подтверждение каждого инструмента, ключ только в памяти
сессии, per-user граф с кэшем по ревизии. Детали и инварианты —
[src_application_user_mcp](../arch/src_application_user_mcp.md). Админский
конфиг `MCPConfig` остаётся для серверов, объявленных разработчиком.

## Отложено

- **OAuth** для HTTP MCP; сейчас только Bearer (env для админских серверов,
  сессионный ключ для пользовательских).
- **SSE-only транспорт**; используется streamable HTTP.
- **Публикация наших инструментов как MCP-сервера** — не планируется.

## Тесты

- `tests/unit/test_mcp_policy.py` — default-deny, disabled, remote opt-in, namespace,
  выключатели `tool_search_enabled` и `tool_search_native_enabled`.
- `tests/unit/agent_core/test_tool_search_certification.py` — сертификация прямых
  OpenAI/Anthropic против шлюзов, прокси, custom-заголовков и чужих классов.
- `tests/unit/bootstrap/test_mcp_tool_search.py` — каталог только `mcp__…`,
  отсутствие дублей plain/hybrid middleware, native request shape, fallback на
  bind по модели запроса и вызов скрытого инструмента после `tool_search`.
- `tests/unit/bootstrap/test_assembly_wiring.py` — регистрация MCP с tool search,
  native-флагом, fallback-запретом и HITL.
- `tests/unit/test_mcp_client.py` — реальный stdio-сервер (`tests/fixtures/mcp_echo_server.py`):
  discovery, вызов, сборка tools, отказ политики, закрытие процессов.

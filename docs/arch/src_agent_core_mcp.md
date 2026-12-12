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
4. **Namespace.** Имя инструмента модели — `mcp__<server>__<tool>`; недопустимые
   для провайдеров символы заменяются на `_`. Namespace не даёт серверу
   подменить доменный tool.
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

## Конфиг

```toml
enabled = false
default_deny = true

[[servers]]
name = "market_data"
transport = "http"
url = "https://mcp.example.com/mcp"
allow_remote = false
bearer_token_env = "MARKET_MCP_TOKEN"
allowed_tools = ["get_salary_percentiles"]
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

## Поток

```text
ensure_runtime_ready
  → build_mcp_tools(config, policy, client)
      → policy.allows(server, tool)         # default-deny
      → client.list_tools(server)           # discovery, пагинация
      → StructuredTool(name=mcp__…)
  → mcp_approval_tools(config)              # write_tools → interrupt_on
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

- `tests/unit/test_mcp_policy.py` — default-deny, disabled, remote opt-in, namespace.
- `tests/unit/test_mcp_client.py` — реальный stdio-сервер (`tests/fixtures/mcp_echo_server.py`):
  discovery, вызов, сборка tools, отказ политики, закрытие процессов.

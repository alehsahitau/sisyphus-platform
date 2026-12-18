# `devtools/agent` — dev-toolkit для coding-агента

Диагностика запусков, трейсы Phoenix и браузерная сессия для UI-приёмки — по
MCP, с CLI/Make для CI и длинных прогонов с логами.

**Статус:** отдельный проект. Свои `pyproject.toml` и `uv.lock`, свой gate. Код
не импортируется из `src/`, не входит в prod-образ и не линтится корневым
гейтом. Только чтение: ни пользовательские данные, ни proposals, ни `app.*`, ни конфиги клиентов не
меняются.

## Быстрый старт

```sh
make agent-doctor                      # окружение, git-индекс, БД, Phoenix, порты, клиентские конфиги
uv run --project devtools/agent --frozen python -m sisyphus_devtools check
uv run --project devtools/agent --frozen python -m sisyphus_devtools ui screenshot \
  --url http://127.0.0.1:8913/ --out logs/devtools/screenshots/today.png
```

Снимок берёт тот же браузерный lock, что MCP-сессия, и по умолчанию снимает
только loopback-адрес; файл идёт в `logs/devtools/screenshots/` (gitignored, может
содержать PII — не публикуй).

Подключение к MCP-клиенту — локальная настройка разработчика, а не поставка:
шаблоны лежат в [clients/](clients/README.md), готовые конфиги клиентов в
репозиторий не коммитятся.

```sh
opencode mcp add sisyphus -- uv.exe run --project devtools/agent --frozen python -m sisyphus_devtools mcp
opencode mcp list
```

Пять серверов: `sisyphus` (stdio, диагностика и проверки), `playwright`
(stdio через `python -m sisyphus_devtools ui mcp`, берёт браузерный lock),
`phoenix` (remote `http://localhost:6006/mcp`), `postgres` и `docker` —
только локальная разработка. Шестой, внешний, — `github`
(`https://api.githubcopilot.com/mcp/`): настраивается в личном конфиге
клиента, в шаблоны не входит; чтение PR и CI, а также публикация в ветку идут
без спроса, остальная запись в удалённый репозиторий требует подтверждения
владельца.

## Проверки

| Команда | Что проверяет |
|---|---|
| `make agent-doctor` | доступность БД, Phoenix, портов, шаблонов клиентов и совпадение git-индекса с HEAD |
| `make agent-check` | быстрый контур toolkit |
| `make agent-toolkit-check` | полный gate этого проекта (свой `uv.lock`, strict-конфиг) |

## Границы

- DSN только локальный, соединение `default_transaction_read_only=on`, запросы
  из allowlist; исключение — `SISYPHUS_DEVTOOLS_ALLOW_REMOTE_DB=1`.
- Без PII и секретов в ответах и артефактах; артефакты — в `logs/devtools/`.
- `skipped` и `blocked` не превращаются в `ok`; чужие процессы и занятые порты
  не «лечатся» убийством.
- Один браузер: Playwright MCP стартует через lock и использует тот же Chromium,
  base URL, seed и viewport, что e2e; регрессия пишется в `tests/e2e`.

## Где читать дальше

- [AGENTS.md](AGENTS.md) — правила проекта, подключение клиентов, OpenCode v2.
- [docs/arch/devtools_agent.md](../../docs/arch/devtools_agent.md) — устройство
  и контур проверок.
- [clients/README.md](clients/README.md) — шаблоны MCP-конфигов.

Лицензия — проприетарная, условия в [LICENSE](LICENSE).

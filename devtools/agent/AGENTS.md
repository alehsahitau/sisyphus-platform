# AGENTS.md — `devtools/agent/`

Dev-toolkit для coding-agent: диагностика и проверки запусков, Phoenix,
браузерная сессия. Основной канал — **MCP**: stdio-сервер `sisyphus`
(диагностика и проверки), Playwright MCP через общую обёртку и remote
Phoenix MCP. CLI/Make остаются для CI, скриптов и длинных прогонов с
логами. Устройство — `docs/arch/devtools_agent.md`.

## Правила проекта

- **Отдельный проект.** Свои `pyproject.toml`/`uv.lock`; код не
  импортируется из `src/`, не попадает в `AgentSpec`, продуктовые
  инструменты composition root, `container.py` и prod-образ. Корневой
  gate его не линтит — для него `make.exe agent-toolkit-check`.
- **Только чтение.** Никаких записей в пользовательские данные, proposals,
  `app.*` и конфиги клиентов. Соединение с PostgreSQL —
  `default_transaction_read_only=on`,
  выполняются только запросы из allowlist, DSN только локальный (явное
  исключение — `SISYPHUS_DEVTOOLS_ALLOW_REMOTE_DB=1`). Phoenix читается через
  свой MCP; мутации в нём не являются задачей toolkit.
- **Без PII и секретов.** В ответы и артефакты не попадают пользовательские
  документы, сообщения, email, ключи, `.env`, DSN и cookies; артефакты —
  в `logs/devtools/` (в `.gitignore`).
- **Честный статус.** `skipped` и `blocked` не превращаются в `ok`;
  занятый порт 8913 или активная браузерная сессия — `blocked`, чужие
  процессы не убиваются. `warn` — проверка выполнена, но нашла процессный
  риск (устаревший git-индекс); код выхода остаётся 0.
- **Один браузер.** Playwright MCP стартует через
  `python -m sisyphus_devtools ui mcp`: берёт lock, использует Chromium из
  кэша Python Playwright, тот же base URL/seed/viewport, что e2e.
  Регрессия пишется только в `tests/e2e`.
- **Подпроцессы.** Только списком аргументов, `shell=False`, явный `cwd`,
  таймаут и урезанное окружение.

## Подключение MCP-клиента (локальная настройка)

Подключение — это окружение разработчика, а не часть продукта: локальные
конфиги клиентов (`opencode.jsonc` и аналоги) не коммитятся и не считаются
поставкой проекта. Шаблоны в `devtools/agent/clients/` — эталон; агент
вправе править **свой** локальный конфиг, чтобы настроить себе
инструменты, но не должен коммитить клиентские конфиги, токены или
машинные пути.

- **Пять проектных серверов и внешний GitHub.** `sisyphus` — локальный stdio
  (`python -m sisyphus_devtools mcp`); `playwright` — локальный stdio через
  обёртку (`... ui mcp`, берёт lock); `phoenix` — remote
  (`http://localhost:6006/mcp`); `postgres` (restricted) и `docker` —
  только локальная разработка, в prod-контур не входят. Шестой — `github`:
  внешний remote MCP GitHub (`https://api.githubcopilot.com/mcp/`), его
  настраивают в личном конфиге клиента, в шаблоны toolkit он не входит.
  Инструменты видны как `<server>_<tool>`, например `sisyphus_run_diagnose`.
- **GitHub MCP: чтение и публикация без спроса, остальная запись — по
  подтверждению.** Чтение PR, issue и CI (детали, коммиты, файлы, check runs,
  логи job'ов) идёт через MCP без вопросов, публикация в ветку
  (`push_files`) тоже. Любая другая запись в удалённый репозиторий — заголовок
  и тело PR, комментарии, review, создание PR, новые ветки — выполняется только
  после ручного решения владельца: в конфиге клиента правило `github_* → ask`
  стоит перед исключениями для чтения и публикации, поэтому новый write-тул
  попадает под подтверждение автоматически, без правки правил. Merge через MCP
  не включается; токен живёт в окружении клиента, не в конфиге.
- **Активация:** скопируй шаблон из `devtools/agent/clients/` в локальный
  конфиг клиента (`opencode.jsonc`, `claude.json`, `config.toml`), добавь
  `./devtools/agent/skills` и проверь `opencode mcp list` либо
  `make.exe agent-doctor`. Для `postgres`/`docker` нужен `uvx`; DSN
  Postgres берётся из `DATABASE_URL` (env или `.env`) и обязан быть
  локальным.
- **CLI devtools:** `uv run --project devtools/agent --frozen python -m
  sisyphus_devtools doctor | check | run diagnose --run-id ... | phoenix
  projects|trace | clients validate | ui status|mcp|screenshot | external
  postgres|docker`. MCP — основной канал, CLI — для CI, длинных прогонов с
  логами и снимков: `ui screenshot` берёт тот же lock и снимает PNG
  Python-Playwright'ом, потому что картинка из MCP-инструмента не доходит
  до Linux-клиента (пути и file URL между ОС).
- **OpenCode v2:** серверы только в `mcp.servers`; для выключения
  используй `"disabled": true` — поле `enabled` в V2 устарело. **V1:**
  `mcp.<name>` и `permission`. Claude/Codex — `mcpServers` /
  `[mcp_servers.*]`.
- **Добавление без ручной правки:**

  ```sh
  opencode mcp add sisyphus -- uv.exe run --project devtools/agent --frozen python -m sisyphus_devtools mcp
  opencode mcp list
  ```

  Ожидаемое состояние — `connected`; `pending` означает, что процесс не
  стартовал, `failed` — что команда/путь неверны.

- **Пути.** Запускай сессию из корня репозитория: `--project devtools/agent`
  относительный. В WSL/на NTFS — `uv.exe`; на Linux/macOS — `uv`.
- **Skills.** Добавь `./devtools/agent/skills` в конфиг клиента; иначе
  `investigate-run`, `debug-reflex`, `verify-change` не подхватятся.
- **Проверка.** `make.exe agent-doctor` (окружение, git-индекс, БД, Phoenix,
  порты, наличие клиентских конфигов), `make.exe agent-ui-status` (браузерный
  lock), `make.exe agent-toolkit-check` (сам toolkit).
- **Границы.** Если клиент не поддерживает MCP — работает CLI/Make, а не
  дублирующий конфиг в репозитории. Секреты в шаблоны и AGENTS.md не
  пишем: только имена переменных окружения.

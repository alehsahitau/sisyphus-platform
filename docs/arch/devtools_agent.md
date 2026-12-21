# Dev-toolkit агента (`devtools/agent`)

Отдельный read-only инструментарий для coding-agent. Основной канал — **MCP**
(stdio-сервер и браузерная сессия), CLI остаётся для CI, скриптов и длинных
проверок, где нужны логи и таймауты.

## Границы

- Отдельный `pyproject.toml` и `uv.lock`; зависимости приложения не меняются,
  в prod-образ toolkit не попадает и из `src/` не импортируется.
- Инструменты не меняют пользовательские данные, proposals, `app.*` и конфиги клиентов. PostgreSQL
  открывается с `default_transaction_read_only=on`; выполняются только запросы
  из allowlist, DSN обязан быть локальным
  (`SISYPHUS_DEVTOOLS_ALLOW_REMOTE_DB=1` — явное исключение). Side-effect
  функции и `pg_stat_activity`/`pg_stat_statements` в allowlist не попадают.
- В ответы не попадают пользовательские документы, сообщения, email, ключи, `.env`, DSN и cookies;
  артефакты пишутся в `logs/devtools/` (каталог в `.gitignore`).
- **DSN и dotenv.** `environment.py` — единственный helper чтения env/dotenv
  для toolkit: из dotenv допустимы только `DATABASE_URL`, `PHOENIX_URL`,
  `PHOENIX_PROJECT_NAME` (`DOTENV_ALLOWED_KEYS`), порядок файлов —
  `environment/.env.local` (кроме `APP_ENV=prod`) → `environment/.env.<profile>`
  → `environment/.env` → legacy корневой `.env`; прочие строки не читаются и не
  выводятся. SQLAlchemy-DSN нормализуется `normalize_dsn` к
  `postgresql://`. `mcp_proxy` использует те же `read_dotenv_value`/
  `normalize_dsn` и те же файлы, проверяет локальность DSN, а дочернему
  `postgres-mcp` передаёт только allowlist-окружение (`clean_env`) с
  `DATABASE_URI`; секреты провайдеров и `.env` в него не наследуются.
- `skipped` и `blocked` не превращаются в `ok`: пропущенная проверка — не
  пройденная. Недоступный Phoenix — `skipped` (опциональный контур), а занятый
  порт 8913 или активная браузерная сессия в `ui_preflight` — `blocked`.
  Общий статус `doctor` может быть `skipped`, если не настроены необязательные
  клиентские конфиги; обязательные проверки видны в `details.checks`.
  `warn` — замечание без провала (exit 0, попадает в `details.warnings`):
  так работает `git:index` — сигнал, что индекс хранит устаревшие копии
  относительно HEAD и коммитить можно только явными путями
  (`git diff --cached HEAD --ignore-space-at-eol` должен опустеть до коммита).
- Чужие процессы не завершаются: занятый порт 8913 или активная браузерная
  сессия дают `blocked` с причиной.

## Структура

```text
devtools/agent/
├── pyproject.toml, uv.lock          # Python-зависимости, закреплены
├── package.json, bun.lock           # Playwright MCP, версии закреплены
├── src/sisyphus_devtools/
│   ├── mcpserver.py                 # stdio MCP: doctor/check/diagnose/phoenix/ui
│   ├── cli.py, __main__.py          # тот же набор для CI и long-running
│   ├── report.py                    # envelope и коды выхода
│   ├── environment.py               # ОС/WSL, инструменты, порты, DSN/dotenv helper и Phoenix health
│   ├── commands.py                  # doctor, check, clients validate
│   ├── db.py                        # фиксированные read-only запросы
│   ├── diagnostics.py               # run diagnose, bundle, ui preflight
│   ├── phoenix_read.py              # read-only спаны через официальный клиент
│   ├── ui_session.py                # lock, общий Chromium, обёртка Playwright MCP
│   └── sanitize.py                  # маскирование PII/секретов
├── config/profiles.toml             # scope проверок
├── config/playwright.toml           # единая браузерная сессия
├── clients/                         # шаблоны MCP-конфигов клиентов
├── skills/                          # investigate-run, debug-reflex, verify-change
└── tests/
```

## MCP-сервер

Запуск (stdio):

```sh
uv.exe run --project devtools/agent --frozen python -m sisyphus_devtools mcp
```

| Инструмент | Что делает |
|---|---|
| `doctor` | инструменты, lock-файлы, PostgreSQL, Phoenix, порты, клиентские конфиги, git-индекс |
| `check` | `scope=fast` (ruff/format/ty/unit+contract) или `scope=ui` (preflight → e2e). Долгий вызов: полный лог шагов — в CLI |
| `run_diagnose` | статус, lease, `seq`, метрики, счётчики событий и proposals |
| `run_bundle` | санитизированный zip для review |
| `phoenix_projects` | проекты Phoenix |
| `phoenix_trace` | спаны по `run_id`: дерево, длительности, тип ошибки |
| `clients_validate` | проверка шаблонов конфигов без записи |
| `ui_status` | preflight UI и активный браузерный lock |

Ответ инструмента — тот же envelope, что у CLI: `status`, `operation`, `reason`,
`retryable`, `artifacts`, `details`.

## CLI и Make

CLI оставлен там, где MCP неудобен: CI, скрипты, длинные проверки с логами.
MCP-инструмент `check` делает ту же работу, но блокирует вызов до конца прогона;
для полного лога шагов и артефактов используй CLI/Make. Логи шагов —
`logs/devtools/check-<stamp>/`: строки маскируются построчно, хранятся начало и
хвост (до 400 строк), поэтому traceback в конце не теряется.

```sh
uv.exe run --project devtools/agent --frozen python -m sisyphus_devtools <cmd>
uv.exe run --project devtools/agent --frozen python -m sisyphus_devtools --version
```

| Команда | Зачем |
|---|---|
| `doctor` | то же, что MCP-инструмент, но из терминала/CI |
| `check --scope fast\|ui` | полный прогон с логами шагов в `logs/devtools/check-*`; таймаут шага — из `config/profiles.toml` (`fast` 900 с, `ui` 1800 с), `--timeout` перекрывает |
| `phoenix projects\|trace` | fallback, если клиент не подключает remote MCP |
| `run diagnose\|bundle` | диагностика и архив из терминала |
| `clients validate` | проверка шаблонов |
| `ui status\|acquire\|release\|mcp` | браузерная сессия: состояние, lock, обёртка MCP |
| `ui screenshot --url …` | снимок локального стенда в PNG под тем же lock; адрес по умолчанию только loopback, артефакт — в `logs/devtools/screenshots/` |

Make-алиасы: `agent-doctor`, `agent-check`, `agent-diagnose RUN_ID=…`,
`agent-toolkit-check`, `agent-mcp`, `agent-ui-status`, `agent-ui-release`.

Снимок через CLI, а не через MCP-инструмент: `browser_take_screenshot`
возвращает путь в ОС сервера, и клиент из другой ОС (Linux в WSL против
Windows-сервера) падает на преобразовании его в file URL. CLI снимает тем же
Chromium и пишет файл сам.

Коды выхода: `ok`/`skipped` — 0, `failed` — 1, `blocked` — 2.

## Phoenix

- Remote MCP Phoenix (`http://localhost:6006/mcp`) включён в шаблонах клиентов:
  агент исследует трейсы нативно, без промежуточного CLI.
- Локальный `phoenix trace` остаётся fallback для клиентов без MCP и для
  скриптов; он читает официальным клиентом и выводит только технические
  атрибуты (kind, model, provider, error.type) и корреляционные ключи.
- `input.value`, `output.value`, промпты и статус-сообщения не попадают в вывод
  локального инструмента — это не ограничение прав, а экономия контекста.
- Образ Phoenix закреплён digest'ом в `docker-compose.yml`.

## Браузерная сессия

Одна поверхность вместо двух: Playwright MCP запускается обёрткой, которая
берёт lock и передаёт единые флаги из `config/playwright.toml`.

```sh
# клиент запускает это как MCP-сервер:
uv.exe run --project devtools/agent --frozen python -m sisyphus_devtools ui mcp
```

- **Один Chromium.** Обёртка передаёт `--executable-path` на бинарник из кэша
  Python Playwright (`ms-playwright/chromium-*`), поэтому e2e-тесты и MCP-сессия
  используют один и тот же браузер. Если кэш не найден — MCP ставит свой.
- **Один контракт.** `--headless --isolated` и viewport `1280x720` — как в e2e;
  базу `http://localhost:8913` и seed-пользователя задаёт сценарий или тест,
  обёртка их не подставляет.
- **Один lock.** `logs/devtools/ui-session.lock` не даёт открыть вторую
  MCP-сессию (общий Chromium и профиль). E2E, запущенный напрямую, упрётся в
  занятый порт 8913 и будет пропущен; `check --scope ui` показывает активную
  MCP-сессию в `details.preflight`, но не блокируется только из-за неё.
- **Один каталог артефактов.** Скриншоты и трейсы — `logs/devtools/playwright/`.
- **Регрессия — только `tests/e2e`.** MCP используется для воспроизведения и
  доказательств, тест пишется на Python Playwright; второго E2E-раннера нет.

Версии: `@playwright/mcp` и `playwright` закреплены в `package.json`/`bun.lock`.
Установка браузерных зависимостей: `bun install` в `devtools/agent` (bun есть в
окружении Reflex) либо `npx` как fallback.

В шаблонах и примерах используется `uv.exe` — репозиторий живёт на NTFS, шелл
агента в WSL. На Linux/macOS замените на `uv`.

## Клиенты

Шаблоны `clients/` знают пять MCP-серверов: локальный devtools, Playwright
через обёртку, remote Phoenix, а также локальные Postgres (restricted) и Docker.
Последние два выключены по умолчанию; push/merge запрещены, остальное — по
политике клиента.

GitHub MCP в шаблоны не входит: это внешний remote-сервер
(`https://api.githubcopilot.com/mcp/`) с токеном из окружения клиента, и его
настраивают в личном конфиге, а не в поставке toolkit. Чтение PR, issue и CI
идёт без подтверждения, публикация в ветку (`push_files`) — тоже; остальная
запись в удалённый репозиторий (заголовок и тело PR, комментарии, review,
создание PR, новые ветки) требует ручного решения владельца — правило
`<server>_<tool>` с эффектом `ask` для `github_*` стоит перед `allow` для
чтения и публикации, поэтому новый write-тул попадает под подтверждение
автоматически. Merge через MCP не включается.

Локальный `opencode.jsonc` в git не хранится: чтобы включить набор, добавь в
свой конфиг путь `./devtools/agent/skills` и серверы из шаблона
`clients/opencode-*.jsonc`.

## Проверка самого toolkit

```sh
make.exe agent-toolkit-check   # ruff + format + ty (strict) + pytest
```

Отдельный контур обязателен: корневой `ruff`/`ty`/`pytest` не покрывают
`devtools/agent`. В CI это job `devtools-agent`; локальный `make check` его не
запускает.

`uv build --directory devtools/agent` собирает wheel: `config/`, `clients/` и
`package.json` упакованы внутрь `sisyphus_devtools`, лицензия — в `dist-info`.
Запуск toolkit по-прежнему рассчитан на дерево репозитория (`logs/`, lock,
`node_modules`), а не на wheel.

## Ограничения

- `phoenix trace` ищет `run_id` в `metadata` последних спанов проекта; при
  большом объёме старый запуск может не попасть в `limit`. В `details` есть
  `scanned_spans`.
- Успешный матч спана проверяется мок-тестом и live-вызовом `projects`; в dev-БД
  нет исполненных запусков для сквозной проверки.
- Remote MCP Phoenix — внешняя поверхность: его набор инструментов и права
  определяются сервером Phoenix, а не toolkit.

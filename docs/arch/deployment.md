# Эксплуатационный контур: образы, БД, TLS и нагрузка

> Локальный `make up` — для разработки; `compose.prod-like.yml` — для проверки
> production-топологии на одной машине. Managed PostgreSQL/PITR, egress и
> production-секреты сюда не входят.

## Два контура

| | Локальный | Prod-like |
|---|---|---|
| Запуск | `make up` | `docker compose --env-file environment/.env.prod -f compose.prod-like.yml up -d --build` |
| UI | `http://127.0.0.1:8913` | `https://localhost:8443` (self-signed) |
| PostgreSQL | `127.0.0.1:5432` | `127.0.0.1:55432`, приложение — через PgBouncer `56432` |
| Phoenix | `http://127.0.0.1:6006` | `http://127.0.0.1:16006` + TLS-прокси внутри сети |
| S3 (исходные файлы, память, inbox, skills) | `s3` профиль `storage`, `127.0.0.1:8333`, `backend=s3` | `s3:8333` только внутри сети + one-shot `storage-init` |
| DB-роли | одна dev-роль | owner / migrator (DDL) / runtime (DML) |

Ход исполняет только режим `worker`: UI принимает запуск durable-записью и не
исполняет граф, поэтому `AcceptTurnUseCase` отклоняет ход в `inprocess` — иначе
он остался бы навсегда `accepted`. Не смешивай контуры на одной БД: роли и
lease-политики конфликтуют. Порты prod-like выбраны так, чтобы не пересекаться с
локальным стеком.

Локальный Phoenix публикуется только на loopback: UI `127.0.0.1:6006`, OTLP
`127.0.0.1:4317`. Auth по умолчанию выключен, поэтому порты не выводятся в сеть;
внешний доступ — только осознанно через reverse proxy с auth.

### E2E-приёмка

`make test-ui` и CI job `browser-acceptance` не используют dev-БД. Целевой DSN
берётся только из `SISYPHUS_E2E_DATABASE_URL` (готовая отдельная БД) либо
`scripts/dev/e2e_runner.py` по `SISYPHUS_E2E_ADMIN_URL` создаёт уникальную
`sisyphus_e2e_<pid>_<hex>`, применяет штатный `scripts/db/db_release.py` и
удаляет её в `finally` (`DROP DATABASE ... WITH (FORCE)`). Guard отвергает
`sisyphus_dev` и совпадение с `DATABASE_URL`; CI job создаёт `sisyphus_e2e` на
сервисном PostgreSQL, релизит её и удаляет в `if: always()`. Обязательный
`browser-acceptance` запускает E2E с `-m "not visual"`: пиксельные эталоны
зависят от шрифтов/рендеринга хоста и проверяются отдельно на каноническом
Linux-образе; job пишет `--durations=50` и JUnit и использует uv-кэш. Команды и
контракт окружения — [src_ui_reflex](./src_ui_reflex.md).

S3-совместимое хранилище (`s3`, SeaweedFS) живёт в профиле `storage`:
`make reflex-run` работает без него на `backend=postgres`, `make up` поднимает
сервис, выставляет `STORAGE_BACKEND=s3` и endpoint `http://127.0.0.1:8333`
дочерним процессам. Порт dev-стенда — только `127.0.0.1:8333`; креды берутся из
`STORAGE_S3__ACCESS_KEY`/`STORAGE_S3__SECRET_KEY` (единый источник для
приложения и compose; legacy-алиас `SISYPHUS_S3_*` поддерживается dev_stack и
preflight). На prod-like сервис не публикует порт, а one-shot `storage-init`
идемпотентно создаёт бакет `sisyphus-files` и проверяет отсутствие опасного
lifecycle (глобальный TTL не создаётся: в бакете лежит бессрочная память);
`ui`, `run-worker-*` и
`memory-worker` ждут `service_healthy` для `s3` и `service_completed_successfully`
для `storage-init`. Порт, TTL и restore — [src_infrastructure_storage](./src_infrastructure_storage.md).

`make up` собирает шаги сам: Postgres, Phoenix (только если выбранный
`backend=phoenix` и `enabled=true`) и S3 — через compose хоста, `db-setup` —
`sh scripts/db/db_manager.sh setup`. Раскладка CLI-скриптов
(`db/`, `ops/`, `load/`, `quality/`, `dev/`), их назначение и вызывающий код —
`scripts/README.md`. Python CLI-скрипты с DSN/секретом в env санитизируют
ошибки через `scripts._errors.sanitize_error`: в stderr печатаются
`type(exc).__name__` и сообщение с заменой DSN/пароля на плейсхолдеры, без raw
`str(exc)`. Make-цели с POSIX-скриптами
(`db-*`, `check-fast`) на Windows без `sh` в PATH выполняют скрипт в WSL
(`SISYPHUS_WSL_DISTRO`, по умолчанию `Ubuntu`) с `COMPOSE` от Windows-хоста:
интеграция Docker Desktop с дистрибутивом может быть выключена, а `docker.exe`
доступен через interop. `db-backup` пишет в `backups/` в корне репозитория;
`FILE` для `db-restore` указывай относительным путём от корня — WSL видит
репозиторий как `/mnt/...`. В compose-режиме `db-restore` перезаписывает БД
стенда; для drill задайте `DB_MODE=direct` и `RESTORE_DATABASE_URL` отдельной БД —
скрипт отказывается работать, если URL задан без `direct`. Прямой режим
(`DB_MODE=direct`) запускай из WSL-сессии: переменные Windows-окружения в
дистрибутив не наследуются.

## Окружение стенда (`environment/`)

Файлы стенда лежат в `environment/`, а не в корне репозитория. `make env`
создаёт личный `environment/.env.local` из `environment/.env.local.sample` и не
перезаписывает существующий (полный перечень ключей — `environment/.env.local.sample`). Секреты в файлах хранятся зашифрованными (`enc:`): стенд обязан передать `APPLICATION_KEY` через окружение, иначе старт с зашифрованными значениями падает.
`environment/.env.prod` — несекретная prod-раскладка в git; `make env-prod`
проверяет её наличие и подсказывает восстановить из git, а не подменяет
dev-шаблоном (иначе prod-файл получил бы local-значения).
Приоритет: переменные процесса → `.env.local` (кроме профиля `prod`) →
`.env.<APP_ENV>` → `.env`. Профиль `APP_ENV` (`local|test|prod`) задаёт только
процесс (compose `environment`, Docker `ARG/ENV`, shell, CI): значение из файла
игнорируется, иначе профиль выбрался бы раньше, чем прочитан профильный файл.

- Compose-цели Makefile (`db-up`, `db-setup`, `down`, `logs`, `phoenix-*`,
  `clean`) запускают `docker compose --env-file environment/.env.local`: без
  этого интерполяция `${POSTGRES_PASSWORD}` и `${PHOENIX_*}` не видит файл
  стенда. Цели зависят от `make env`, поэтому отсутствующий файл создаётся, а не
  ломает compose.
- `make up` и `make dev` передают тот же `--env-file` в
  `scripts/dev/dev_stack.py`.
- `compose.prod-like.yml` подключает `environment/.env.prod` через `env_file`
  для несекретных настроек приложения. Это dev-стенд, а не production:
  DSN/роли/сеть PgBouncer и dev-креды S3 явно заданы в блоке `environment:`
  (он сильнее файла), потому что топология стенда отличается от шаблона
  production; production-секреты передаёт окружение/секрет-стор, а не
  `.env.prod`. `make stand` и ручной запуск передают
  `--env-file environment/.env.prod` для интерполяции `${STORAGE_S3__*}` и
  `${REFLEX_SECRET_KEY}`. Секреты в образ и в git не попадают.
- `.dockerignore` пропускает в контекст только `environment/.env*.sample`:
  реальные `.env.local` и `.env.prod` остаются на хосте.
- **Secret Vault (`SECRETS_VAULT_*` и `SISYPHUS_SECRETS_KEK_*`).** Пользовательские
  ключи LLM/MCP шифруются в `app.user_secrets` (AES-256-GCM); KEK приходит
  только из окружения/секрет-стора как `SISYPHUS_SECRETS_KEK_V<N>` (base64
  32 байта или 64 hex-символа) с активной версией
  `SISYPHUS_SECRETS_KEK_ACTIVE`. В `prod` при `require_kek_in_prod=true`
  `ensure_runtime_ready` пишет `FATAL` и останавливает процесс
  (`SecretsVaultUnavailableError`/`EXIT_UNAVAILABLE`), если активный KEK не
  задан или невалиден; в `local`/`test` старт без KEK разрешён, но операции с
  секретами отказывают типизированной ошибкой. В `environment/.env.prod` лежат
  только `SECRETS_VAULT_PROVIDER`/`SECRETS_VAULT_ACTIVE_KEK_VERSION`/
  `SECRETS_VAULT_REQUIRE_KEK_IN_PROD`/`SISYPHUS_SECRETS_KEK_ACTIVE` и заглушка
  `SISYPHUS_SECRETS_KEK_V1=<...>`; реальный KEK и его резервная копия (потеря
  KEK — потеря секретов) — ответственность стенда. Ротация —
  `scripts/ops/rotate_secrets_kek.py`.

## Статика, сжатие и HTTP/2

Frontend-сборка печёт предсжатые `.br` и `.gz` рядом с ассетами
(`frontend_compression_formats=['brotli','gzip']` в `rxconfig.py`).
`deploy/nginx/nginx.conf` включает `http2 on` (образ nginx 1.28) и `gzip off`:
сжатие выбирает upstream по `Accept-Encoding` и отдаёт готовый сайдкар, поэтому
прокси не должен пересобирать тело и ломать `Content-Encoding`/`Vary`.
`Cache-Control` ставит приложение (`StaticCacheMiddleware`): хешированные
`/assets` — `immutable`, HTML — `must-revalidate`, `/share` и `/_upload` —
`private, no-store`.

## Весь стек в Docker одной командой

```sh
make.exe build                  # 4 прикладных образа prod-like из текущего дерева
make.exe stand                  # build образов + весь стенд
make.exe stand-status           # что поднялось
make.exe stand-logs             # follow логов
make.exe stand-down             # остановить, volumes сохраняются
make.exe stand STAND_WORKERS=1  # всего 2 run-worker (1 фиксированный + 1 реплика)
```

`build` собирает через `docker compose --env-file environment/.env.prod -f compose.prod-like.yml build`
все прикладные образы: `sisyphus-migrate:prodlike`, `sisyphus-ui:prodlike`,
`sisyphus-worker:prodlike` и `sisyphus-memory-worker:prodlike`; сторонние
сервисы (PostgreSQL, PgBouncer, S3, Phoenix, nginx) идут по закреплённым digest
и не пересобираются. `stand-build` — алиас `build` без запуска стенда.

`stand` — обёртка над
`docker compose --env-file environment/.env.prod -f compose.prod-like.yml up -d --build`:
собирает `sisyphus-ui`, `sisyphus-worker`, `sisyphus-memory-worker` и
`sisyphus-migrate` из текущего дерева и поднимает s3, postgres-app,
postgres-phoenix, PgBouncer, migrate, storage-init, два run-worker'а,
memory-worker, Phoenix с TLS-прокси и nginx на `https://localhost:8443`
(self-signed). `STAND_WORKERS` масштабирует `run-worker-2`, поэтому всего
воркеров `1 + STAND_WORKERS`: профиль 2×10 — это `STAND_WORKERS=1` (дефолт),
`2` даёт трёх воркеров. Если стенд настроен на локальную модель Ollama, сервер
должен быть доступен хосту (`host.docker.internal:11434`); недоступная модель
на старте — `WARNING` и деградация run/job, а не остановка процесса. Первый
build занимает несколько минут, потому что UI компилирует frontend внутри
образа. `make up` остаётся dev-путём:
инфраструктура в compose, UI и worker — процессами хоста с логами в `logs/`.

## Образы

`Dockerfile` собирает четыре цели:

| Target | Назначение | Особенности |
|---|---|---|
| `worker` | run-worker | non-root `app`, Chromium в `/ms-playwright` для рендера публичных страниц (`[browser].render_js`) |
| `memory-worker` | куратор файловой памяти (opt-in) | без Chromium и frontend |
| `ui` | Reflex | без Chromium; frontend компилируется на сборке; prod-процесс пересобирает bundle при старте (Bun прогрет, сеть не нужна) |
| `migrate` | release-job | `db/`, `scripts/`, `psql`, `sh`; entrypoint `python -m scripts.db.db_release` |

Общие правила:

- зависимости ставятся `uv sync --locked --no-dev --no-install-project --no-build`;
  базовый образ — `python:3.14.10-slim-bookworm` по digest `sha256:e60ad028…`;
  `uv` 0.14.0/`uvx` копируются из отдельно закреплённого
  `ghcr.io/astral-sh/uv` по digest `sha256:63f07325…`;
  `UV_PYTHON=/usr/local/bin/python` и `UV_PYTHON_DOWNLOADS=never` запрещают
  подмену интерпретатора;
- сборка проверяет `sys.version_info == (3, 14, 10)`, включённый GIL и
  `uv pip check`; wheel-only установка не должна собирать нативные пакеты из sdist;
  поддерживается только Python 3.14 (`requires-python >=3.14,<3.15`);
- `browser`-stage ставит `libatomic1` до `playwright install`: bundled Node
  драйвера Playwright не стартует без этой библиотеки в slim-образе;
- `PYTHONPATH=/app`, код запускается из `/app/src`;
- `ARG APP_ENV` (дефолт `prod`) и `ENV APP_ENV` задают профиль образа; стенд
  перекрывает его compose `environment`/`--env-file`. `ARG SISYPHUS_VERSION`
  (дефолт `dev`) попадает в `service.version` спанов и логи;
- `.dockerignore` исключает `.git`, логи и тесты, а из `environment/` пропускает
  только шаблоны (`environment/.env*.sample`): реальные `.env.local` и
  `.env.prod` в контекст сборки не попадают; `db/migrations` входит
  во все образы (readiness сверяет версию схемы со сборкой), остальные части
  `db/` и `scripts/` попадают только в `migrate`;
- образы не пишут секреты: только env/compose secrets;
- `reflex compile` в stage `ui` идёт на TOML-дефолтах: dotenv-файлов в образе
  нет, поэтому загрузчик обязан молча пропускать их отсутствие;
- UI-контейнер содержит `docs/user` и HEALTHCHECK на `/healthz`.
- Reflex 0.12.1 требует Node 22.22.0 для npm-пути, а в UI-образе Node 18 из
  Debian. Сборка проходит, потому что Reflex ставит собственный Bun и не
  вызывает npm; для npm-фолбэка (`REFLEX_USE_NPM=1`) Node придётся обновить.

Зафиксированные образы (digest в `docker-compose.yml`/`compose.prod-like.yml`):

| Компонент | Образ |
|---|---|
| PostgreSQL 16 (app и Phoenix) | `postgres:16@sha256:ecbbbb0453093dc78b6b392958709fe7a7c631c1e860f0123ef4938c2c5246ea` |
| PgBouncer | `edoburu/pgbouncer@sha256:60da975e9d47dd4785df5f855ee803dd54a185cc9509a6c81497b18756cabc08` |
| S3 (SeaweedFS) | `chrislusf/seaweedfs@sha256:f26673b1a6c7545d8b68f70513ebe07b71d2c5d1173357039e5b679bcb5ea168` |
| Phoenix v23.2.0 | `arizephoenix/phoenix@sha256:1da28a01ffc354d504210ba015c8feed2830691ba3b7d7142c55fd803e13aa21` |
| Reverse proxy | `nginx:1.28-alpine@sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236` |
| One-shot init-контейнер | `alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2` |
| База приложения и sandbox | `python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d` |
| Донор `uv` 0.14.0 | `ghcr.io/astral-sh/uv@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f` |

Обновление digest — осознанное изменение `Dockerfile`/compose, а не плавающий тег.

## Доступ с другого устройства (LAN)

`make reflex-run` слушает `127.0.0.1` намеренно: это dev-стенд без периметра.
Чтобы открыть сборку с телефона или планшета, есть `make lan-run` — явный
opt-in, а не новое значение по умолчанию.

Что делает цель: поднимает сервер на `0.0.0.0:8913`, добавляет LAN-origin в
`SISYPHUS_CORS_ALLOWED_ORIGINS` рядом с loopback, выключает `Secure`-cookie
(по `http://` браузер её не отправит) и выключает публичную регистрацию.
Адрес печатается в консоль: `LAN UI: http://<ip>:8913`.

Порядок приёмки:

1. `make lan-run`, дождаться печати адреса.
2. На телефоне открыть этот адрес в той же сети.
3. Если страница не открывается — разрешить входящий TCP `8913` для локальной
   подсети в Windows Firewall. Категория сети должна быть «Частная»: для
   «Общественной» Windows дропает входящие соединения.
4. Не оставлять режим включённым без необходимости: это dev-стенд без TLS.
   `Ctrl+C` возвращает обычный локальный запуск. По plain HTTP на LAN-адресе
   браузер не примет `Secure`-cookie, поэтому `lan-run` выключает её, а backend
   переходит на fallback-cookie без защиты; открывай стенд только в доверенной
   сети и не переноси это на production.

Порт `8913` — системная константа `DEFAULT_BACKEND_PORT` (E2E, devtools,
Dockerfile, nginx, `dev_stack`/`lan_run`); переменной окружения для его
переопределения нет. Дефолтный `DEFAULT_CORS_ORIGINS` содержит только loopback
на этом порту.

## Сессии браузера Reflex 0.12 (`REFLEX_SECRET_KEY`)

Reflex 0.12 выдаёт каждому табу подписанную HttpOnly session-cookie и отдаёт
состояние только по сессии, которой принадлежит client token. Без общего ключа
подписи каждая реплика подписывает cookie временным ключом: рестарт сбрасывает
состояние всех вкладок, а реплики отвергают сессии друг друга.

- `REFLEX_SECRET_KEY` — случайное значение не короче 32 байт, одинаковое для
  всех backend-реплик одного инстанса. Генерация:
  `python -c "import secrets; print(secrets.token_hex(32))"`. Ключ короче 32
  байт — отказ старта. Реальный секрет приходит из окружения стенда или
  env-файла, который compose получает через `--env-file` (`make stand` передаёт
  `environment/.env.prod`); в git его нет, в `environment/.env.local.sample` —
  только заглушка с инструкцией.
- Ротация: сменить ключ на всех репликах и развернуть их вместе. Открытые
  вкладки получат новую сессию и потеряют состояние (как при первом переходе
  на 0.12), поэтому пользователей предупреждают перезагрузить табы. Откат на
  0.11 требует очистить state store или указать новое хранилище.
- `/_reflex/` (обмен сессией `POST /_reflex/session`, служебный
  `/_reflex/cookies/sync`) маршрутизируется на backend той же catch-all
  локацией nginx, что `/_event` и `/_upload`; отдельная локация не нужна.
  Прокси, который пропускает только `GET`, отвечает 405 на обмен сессией, и
  вкладка начинает с чистого состояния.
- Production — только HTTPS: по plain HTTP на non-loopback хосте браузер
  отбрасывает `Secure`-cookie, и backend переходит на fallback-cookie без
  `Secure`/`__Host-`, которую может прочитать и воспроизвести кто угодно в сети.
- Cookie называется по `app_name` и игнорирует порты: dev- и stand-копии на
  одном хосте делят cookie. В разработке открывай dev как `127.0.0.1:8913`,
  стенд — как `https://localhost:8443`.

## Память и пользовательские MCP на стенде

Оба контура по умолчанию выключены дефолтами классов (`FileMemoryConfig`,
`MCPConfig`), а не отсутствующим файлом. Включаются переменными процесса или
`environment/.env.local` (личный стенд, в git не хранится); файлов
`config/file_memory.toml` и `config/mcp.toml` нет — значения этих подсистем
задаются дефолтами классов и окружением. Пользовательские секреты (LLM/MCP)
хранятся в Secret Vault (`app.user_secrets`, миграция `341`) и требуют KEK в
`prod`; ссылки на них в `app.run_inputs.secret_refs` добавляет миграция `343`.

Файловая память (`FILE_MEMORY_*`, мастер-флаг `FILE_MEMORY_ENABLED=false`):

- `FILE_MEMORY_ENABLED=true` — включает подсистему целиком: Markdown-файлы в
  S3 (`users/<id>/memory/`, `inbox/`, `skills/`), control plane в PostgreSQL
  (`app.memory_workspace_*`, `app.memory_inbox`, `app.memory_curation_jobs`),
  куратора, пользовательские скиллы и `/memory/` у агента. При `false` память
  честно выключена: сервисы не собраны, маршруты `/memory/`, `/input/` и
  `/skills/user/` не монтируются, куратор не активен; инструменты
  `search_memory`/`propose_memory_note` остаются в наборе и возвращают
  `degraded`/`disabled` envelope, а UI показывает выключенное состояние.
- `FILE_MEMORY_CURATOR_ENABLED=true` — плановый и ручной куратор (при
  выключенном мастере остаётся декларацией). `FILE_MEMORY_CURATOR_SCHEDULE_DAYS`
  (30), `FILE_MEMORY_CURATOR_SCAN_SECONDS` (3600),
  `FILE_MEMORY_CURATOR_LEASE_SECONDS` (1800), `FILE_MEMORY_CURATOR_BATCH_RUNS`
  (20), `FILE_MEMORY_CURATOR_MAX_INPUT_CHARS` (60000).
- `FILE_MEMORY_USER_SKILLS_ENABLED=true` — пользовательские скиллы
  `/skills/user/` у `assistant`; `FILE_MEMORY_PRODUCT_MEMORY_ENABLED=true` —
  ядро продуктовой памяти в system prompt и `/product-memory/`.
- Лимиты: `FILE_MEMORY_REVISION_HISTORY_LIMIT=20`,
  `FILE_MEMORY_REVISION_RETENTION_DAYS=90`,
  `FILE_MEMORY_MAX_MEMORY_FILE_BYTES=32768`,
  `FILE_MEMORY_CORE_MAX_CHARS=4000`, `FILE_MEMORY_INBOX_MAX_ITEMS=50`.
- Куратор скиллов (`FILE_MEMORY_SKILL_CURATOR_ENABLED=false` по умолчанию,
  `FILE_MEMORY_SKILL_CURATOR_SCHEDULE_DAYS=30`,
  `FILE_MEMORY_SKILL_CURATOR_SCAN_SECONDS`, `FILE_MEMORY_SKILL_CURATOR_LEASE_SECONDS`,
  `FILE_MEMORY_SKILL_PROPOSAL_MAX_SOURCES`, `FILE_MEMORY_SKILL_PROPOSAL_MAX_PER_JOB`,
  `FILE_MEMORY_SKILL_AUTOMODE_MAX_APPLIED_PER_JOB`) работает в том же
  memory-worker; ручной запуск — из панели предложений памяти, отдельного
  экрана настроек куратора/автономии на платформе нет. `auto-mode` применений
  дополнительно требует `DECISION_MODELS_ENABLED=true` и
  `DECISION_MODELS_SKILL_AUTOMODE_ENABLED=true`.

Куратор, куратор скиллов и планировщик пользовательских триггеров работают в
процессе с memory-lock 22: `make worker` + `make memory-worker`
(или `make task-worker` с `SISYPHUS_UNIFIED_TASK_WORKER=true`, тогда отдельный
memory-worker запрещён). `memory-worker` обслуживает куратора, куратора скиллов
и `TriggerScheduler` (каждые ~15 с; при выключенном кураторе триггеры всё равно
работают). Run-worker отдельный `TriggerScheduler` не запускает — единственный
владелец планировщика держит memory-lock. Без запущенного `memory-worker` (или
unified `task-worker`) пользовательские триггеры не исполняются.
`memory-worker` обслуживает только куратора (curation-loop: плановый скан раз в
месяц и ручная кнопка), а не старый extraction; unified task-worker запускает
run и curation-loop под тем же memory-lock. Для куратора нужен S3
(`STORAGE_BACKEND=s3`): недоступная модель на старте даёт `WARNING` и старт
продолжается, конкретная задача завершается `failed` с безопасным `error_code`;
ошибки модели/валидации не двигают watermark.

LISTEN/NOTIFY: эмиттеры `pg_notify` встроены в транзакции запусков/уведомлений и
UI-слушатель `runtime/pg_notify_listener.py` включены в поставке
(`LISTEN_NOTIFY_ENABLED=true` в `environment/.env.local.sample` и
`environment/.env.prod`) по итогам локального W7-замера 2026-12-27; команды и
метрики — [plan](../plans/plan.md), устройство — [src_ui_reflex](./src_ui_reflex.md).
Class default `ListenNotifyConfig.enabled=false` остаётся страховкой. Включение
требует `LISTEN_NOTIFY_SECRET` (или `APPLICATION_KEY`/`REFLEX_SECRET_KEY`), в
production без секрета процесс не стартует. Канал — HMAC от `user_id`, сигнал
≤256 байт без PII. UI-слушатель открывает прямое соединение (не пул, не
PgBouncer) по `SISYPHUS_LISTEN_DSN`, fallback `SISYPHUS_WORKER_LOCK_DSN`
(без DSN — честный `degraded` и polling fallback), сам подписывается на каналы
активных пользователей; при отсутствии DSN/секрета или обрыве соединения он
пишет `WARNING` с `error_type` (без DSN/секретов/PII) и переходит в `degraded`
с реконнектом/backoff, не роняя UI. Polling остаётся fallback'ом: при
`disabled`/`degraded` интервалы прежние, при `active` — reconcile 10..15 с
плюс немедленное пробуждение по сигналу.

Пользовательские подключения (`MCP_*`):

- `MCP_USER_CONNECTORS_ENABLED=true` открывает раздел «Подключения» и
  пользовательские HTTPS-коннекторы.
- `MCP_ENABLED=true` относится только к админским серверам из
  `config/mcp.toml` и раздел не открывает; `default_deny=false` запрещён
  инвариантом.
- Пользовательский сервер обязан быть публичным HTTPS; stdio и локальные
  команды для него запрещены. Discovery выполняет UI-процесс, вызовы
  инструментов — worker, поэтому сетевой egress нужен обоим.
- Инструмент активен только после подтверждения; write/destructive требуют
  HITL на каждый вызов. Токен сервера шифруется в Secret Vault (привязка
  `mcp.<server_id>`), в UI-state и `app.run_inputs` его нет (там только
  непрозрачные `secret_refs`), а значение разрешается worker'ом на egress-границе
  с проверкой `allowed_hosts` и не попадает в события, логи и checkpoint.

Конфиг кэшируется на процесс: после изменения флагов перезапусти UI, worker и
memory-worker. Схема файловой памяти — миграции `310_memory_workspace` и
`320_memory_curator` (старые таблицы Memory v1 удалены миграцией
`340_memory_v1_drop` (данные не переносятся; новые таблицы 341–353 — Secret
Vault, автономия/расходы, куратор скиллов, триггеры, fork/steer и
gearshift); `app.mcp_servers` — `090_mcp`.
Проверка: раздел «Память» показывает вкладки
«Файлы»/«История»/«Предложения»/«Скиллы» и статус куратора, раздел
«Подключения» — форму добавления; для полного сценария нужны
`make.exe check-db` и `make.exe test-ui`.

## БД-роли и release

```
sisyphus_owner   — владелец БД/кластера (bootstrap, только init)
sisyphus_migrator — DDL, миграции, LangGraph setup, гранты
sisyphus_user    — runtime: SELECT/INSERT/UPDATE/DELETE, без CREATE
```

- `deploy/postgres/init/010_roles.sql` создаёт роли на пустом volume.
- `migrate` использует `DATABASE_URL`/`MIGRATION_DATABASE_URL` migrator-роли.
- `scripts/db/db_release.py` держит advisory lock `(72401, 30)`, применяет
  `db_manager.sh setup`, делает `AsyncPostgresSaver/Store.setup()`, проверяет
  обязательные таблицы и **после этого** выдаёт runtime-роли DML и default
  privileges на `app`, `langgraph`, `public`. Ошибки release выводятся с
  `type(exc).__name__` и санитизируются через `scripts._errors.sanitize_error`
  (DSN и пароль не попадают в stderr).
- `app.schema_migrations` для runtime read-only: `INSERT/UPDATE/DELETE` отозваны.
- `RUNTIME_DB_USER` задаёт имя runtime-роли (по умолчанию `sisyphus_user`).
- Runtime DDL запрещён; проверка: `CREATE TABLE app.*` от `sisyphus_user` должен
  вернуть `permission denied`.

Для production нужна отдельная release-роль без runtime-прав и отдельный
migrator-контур; в compose обе роли живут в одном PostgreSQL только для стенда.

## Версия схемы и апгрейд

- Ожидаемая версия — последний по сортировке файл
  `db/migrations/<NNN_домен>/<NNN_файл>.sql` текущей сборки
  (`expected_schema_head()`). Ручной константы нет: версия вычисляется из тех
  же файлов, которые применяет release, поэтому отставший образ не может
  «заявить» новую схему.
- Фактическая версия — последняя запись `app.schema_migrations.path`,
  нормализованная к тому же виду (`<NNN_домен>/<файл>.sql` без префикса
  `db/migrations/`).
- `/readyz` отвечает 200 только при живом ping, полном наборе обязательных
  таблиц и совпадении версий. Расхождение — 503 и ERROR-лог с `expected` и
  `applied` (без секретов): трафик не должен идти в процесс, код и схема
  которого разошлись. Отсутствие `db/migrations` в образе — явная ошибка
  сборки, а не «версия неизвестна».
- Порядок выкладки: **expand → deploy → contract**. Миграция N добавляет
  совместимые объекты (новая колонка/таблица/индекс), затем выкладывается код
  N, и только следующим релизом удаляется старое. Миграция не должна требовать
  кода N, а код N не должен требовать объектов, которые появятся позже.
- Апгрейд: release-job применяет миграции, критерий успеха — `applied ==
  expected`. Откат кода допускается на схеме N (предыдущая сборка обязана
  работать на новой схеме); откат схемы — восстановление из бэкапа, а не
  обратная миграция. Поэтому совместимость с N-1 проверяется до релиза.
- CI job `schema`: пустая одноразовая БД → bootstrap → миграции до
  предпоследней → строка пользователя/разговора/запуска → последняя
  миграция → проверка ledger, данных и условий readiness
  (`scripts/db/db_upgrade_smoke.py`; DSN только из `UPGRADE_SMOKE_DATABASE_URL`,
  fallback на `DATABASE_URL` запрещён).

## Release с Windows-хоста (через WSL)

На Windows нет POSIX `sh` и `psql`, поэтому `scripts/db/db_release.py` при
`sys.platform == 'win32'` запускает `db_manager.sh setup` в WSL:

```sh
wsl.exe -d <дистрибутив> --cd <корень репозитория> -e sh -c '<обёртка>'
```

Linux и CI идут прежним путём — `sh` и `psql` из `PATH`; менять их не нужно.

- Дистрибутив задаётся явно, по умолчанию `Ubuntu`; переопределение —
  `SISYPHUS_WSL_DISTRO`. Default-дистрибутив WSL часто `docker-desktop`, где нет
  ни `psql`, ни Ubuntu-утилит, поэтому на него нельзя полагаться.
- DSN release-роли передаётся обёртке на stdin, а не через `WSLENV`: `WSLENV`
  не доходит до `wsl.exe`, запущенного из WSL-interop, а аргумент командной
  строки с паролем виден в списке процессов. `DATABASE_URL`,
  `MIGRATION_DATABASE_URL` и `PERSISTENCE_DSN` при этом удаляются из окружения
  дочернего `wsl.exe` (сравнение без учёта регистра), чтобы пароль не остался в
  environment block.
- Обёртка проверяет наличие `psql` и непустой DSN до первого SQL и выходит с
  кодами 98/97. Потеря DSN или отсутствие клиента — явная ошибка, а не прогон
  миграций не в той БД и не переход в `compose`-режим. `db_release.py`
  возвращает тот же код как код выхода процесса, поэтому make и CI различают
  «нет psql» и «нет DSN».
- `localhost:5432` из WSL достижим: Docker Desktop проксирует published-порты,
  поэтому DSN из `environment/.env.local` работает без замены хоста.
- `--cd` требует WSL 2 с поддержкой флага (WSL ≥ 0.58); на старых сборках
  release падает с ненулевым кодом.

Провижининг WSL один раз (root в дистрибутиве доступен без пароля):

```sh
wsl.exe -l -v                                              # default может быть docker-desktop
wsl.exe -d Ubuntu -u root -e apt-get update
wsl.exe -d Ubuntu -u root -e apt-get install -y postgresql-client
wsl.exe -d Ubuntu -e psql --version                        # psql (PostgreSQL) 18.x
```

Проверка доступа к dev-БД из WSL:

```sh
wsl.exe -d Ubuntu -e sh -c "psql '<DATABASE_URL из environment/.env.local>' -tAc 'SELECT 1'"
```

Запуск: `make.exe db-release` из `cmd.exe` (в WSL-bash `uv`/`make` — с суффиксом
`.exe`). Ограничения Windows-контура: release-роль и пароль должны быть
доступны из WSL по DSN `localhost`; клиентские сертификаты и переменные
Windows-окружения в WSL не наследуются; репозиторий должен лежать на диске,
смонтированном в WSL (`/mnt/...`).

## Резервные копии и restore drill

`db-backup` снимает `pg_dump --format=custom` и парный `<dump>.sha256` в
`backups/` (gitignored). `db-restore` проверяет checksum до `pg_restore`; без
`<dump>.sha256` restore отказывает. Явный opt-in
`SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1` разрешает восстановление без проверки
целостности, выводя `WARN`; без него отсутствие checksum — ошибка. Режимы
запуска и ограничения Windows/WSL — в разделе «Два контура».

### Политика хранения и целевые показатели

- **Retention.** `SISYPHUS_BACKUP_RETENTION_DAYS` (по умолчанию 30) — срок
  хранения копий в `BACKUP_DIR`. После успешного `db-backup` prune-шаг удаляет
  только `sisyphus_*.dump` и парные `sisyphus_*.dump.sha256` старше срока;
  свежие копии и файлы с другим именем остаются. `0` отключает удаление.
  Отдельный запуск — `make.exe db-backup-prune`. Отрицательное или нечисловое
  значение — явная ошибка, а не молчаливое удаление.
- **RPO** — интервал между копиями. Цель стенда — не более 24 часов при
  ежедневном `db-backup`; планировщик (cron) задаёт оператор установки, при
  более редком запуске RPO равен фактическому интервалу.
- **RTO** — время от начала drill до готовности восстановленной БД к
  проверкам. Цель для текущего объёма стенда — не более 1 часа; фактическое
  значение измеряет drill и записывает в таблицу ниже.

### Drill в отдельную БД

Drill выполняется только в отдельную базу: рабочая БД и БД стенда не
затрагиваются. Шаги выполняются в WSL-сессии (`wsl.exe -d Ubuntu --cd
<репозиторий>`), где есть `psql`, `pg_restore` и `sh`. На Windows без `sh`
`make.exe db-restore` делегирует скрипт в WSL, но `DB_MODE` и
`RESTORE_DATABASE_URL` через `wsl.exe` не наследуются: без них скрипт
останется в compose-режиме и перезапишет БД стенда. Direct-режим без
`RESTORE_DATABASE_URL` скрипт отклоняет.

```sh
# 1. Отдельная пустая БД (не рабочая и не БД стенда); владелец — DDL-роль.
psql "<admin-dsn>" -c "CREATE DATABASE sisyphus_restore OWNER <restore-role>"

# 2. Восстановление в неё: checksum проверяется до pg_restore.
export RESTORE_DATABASE_URL="postgresql://<restore-role>:<пароль>@localhost:5432/sisyphus_restore"
DB_MODE=direct SISYPHUS_RESTORE_CONFIRM=YES \
  sh scripts/db/db_restore.sh "backups/sisyphus_<stamp>.dump"
```

`<restore-role>` — owner или migrator: `pg_restore --no-owner` создаёт объекты
от имени подключающейся роли, поэтому runtime-роль без DDL не подойдёт. На
Linux/macOS или в WSL с установленным `make` та же операция:
`DB_MODE=direct RESTORE_DATABASE_URL=… SISYPHUS_RESTORE_CONFIRM=YES make
db-restore FILE=backups/sisyphus_<stamp>.dump`.

Проверки после restore (DSN `sisyphus_restore` уже в
`RESTORE_DATABASE_URL`):

```sh
psql "$RESTORE_DATABASE_URL" -c "SELECT count(*) FROM app.schema_migrations"
psql "$RESTORE_DATABASE_URL" -c "SELECT count(*) FROM app.runs"
psql "$RESTORE_DATABASE_URL" -c "SELECT count(*) FROM app.conversations"
psql "$RESTORE_DATABASE_URL" -c "SELECT count(*) FROM langgraph.checkpoints"
psql "$RESTORE_DATABASE_URL" -c "SELECT to_regclass('public.checkpoints')"  # NULL — копии в public нет
# если предыдущий запрос вернул не NULL:
psql "$RESTORE_DATABASE_URL" -c "SELECT count(*) FROM public.checkpoints"
psql "$RESTORE_DATABASE_URL" -c \
  "SELECT id, conversation_id, created_at FROM app.messages ORDER BY created_at DESC LIMIT 1"
```

Ожидание: ledger миграций читается, counts не нулевые для непустой установки,
checkpoints есть в `langgraph` и (если схема существует) в `public`,
последнее сообщение читается. Нулевой count допустим только для пустой
установки — это фиксируется в результате drill.

Объекты S3 (опциональный бакет `sisyphus-files`) в дамп не входят: drill
проверяет только PostgreSQL. После restore бакет из дампа не восстанавливается;
для аварийного восстановления объектов нужна отдельная копия бакета — решение
установки.

Клиент и сервер PostgreSQL должны совпадать по мажорной версии. Клиент новее
сервера (в WSL — `pg_dump`/`pg_restore` 18.6 против сервера 16.15) пишет в дамп
`SET transaction_timeout`, которого сервер не знает: ручной `pg_restore` ещё
отделывается предупреждением, но автоматический drill на ненулевом коде
останавливается — `scripts/db/db_restore.sh` работает под `set -eu`, а
`restore_drill.py` считает exit≠0 провалом шага. Данные при этом не теряются:
восстанавливаемый дамп уже создан, падает проверка, а не резервная копия.
Поэтому на хосте с клиентом другой мажорной версии задайте контейнер с нужным
клиентом (`SISYPHUS_PG_CLIENT_CONTAINER=<db-container>`) или используйте
бинарник той же версии, что сервер.

```sh
# 3. Удалить временную БД после проверок.
psql "<admin-dsn>" -c "DROP DATABASE sisyphus_restore"
```

### Автоматический drill

`make.exe db-restore-drill` (или `uv run python scripts/db/restore_drill.py`)
проходит весь контур без ручных `psql`:

```sh
RESTORE_DRILL_SOURCE_DATABASE_URL=postgresql://.../sisyphus_drill_src \
RESTORE_DRILL_TARGET_DATABASE_URL=postgresql://.../sisyphus_drill_tgt \
  uv run python scripts/db/restore_drill.py --rows 500
```

- Обе БД создаёт и удаляет вызывающая сторона; target обязан быть пустым.
- `--rows N` сеет `N` A/B-наборов (users/conversations/runs/messages/
  run_events). Первый пользователь — victim: его tombstone пишется во временный
  реестр, после restore replay обязан его удалить; остальные — sentinel и должны
  пережить restore. `--rows 0` не сеет данные и проверяет только ledger/таблицы.
- Скрипт вызывает продуктовые `db_backup.sh`/`db_restore.sh`, затем
  `db_release.py`, `replay_deletions.py` и проверяет ledger, обязательные
  таблицы, sentinel-строки и отсутствие victim. Release идёт раньше replay:
  дамп N-1 не содержит новых таблиц, которые replay затрагивает при удалении
  аккаунта, и без миграций падает на `UndefinedTable`.
- В JSON — `dump_bytes`, `database_bytes` (source/target), `checks` и `timings`;
  `rto_seconds` считается от начала restore до конца проверок. DSN и пароли в
  отчёт не попадают.
- Для prod-like оценки используйте `--rows` (например, `--rows 20000` или
  `--rows 100000`). Synthetic-прогоны 2026-11-12: 160k строк — dump 1.29 МБ,
  RTO 10.74 с; 800k строк — dump 5.88 МБ, RTO 23.34 с. Это синтетика на
  локальном Docker, не production-данные. `source_bytes` — размер всей БД до
  cleanup; source может содержать bloat/dead tuples после seed, target после
  restore компактен. Для сравнения размеров запускайте drill на свежей source
  или после `VACUUM (FULL)`.
- `--keep` оставляет dump и временный каталог `logs/restore-drill-*`; dump
  содержит данные source, поэтому обращайтесь с ним как с резервной копией и
  удаляйте после разбора.
- CI job `restore-drill` прогоняет тот же сценарий на одноразовых БД
  (`--rows 50`) и удаляет их в `always`.
- Если клиент `pg_dump`/`pg_restore` отличается по мажорной версии от сервера
  (WSL PG18 против PG16), без knob автоматический drill падает: `pg_restore`
  получает от клиента `SET transaction_timeout`, завершается ненулевым кодом, а
  `db_restore.sh` под `set -eu` прерывает шаг. Задайте контейнер с клиентом той
  же версии: `SISYPHUS_PG_CLIENT_CONTAINER=sisyphus_postgres`; тогда dump и
  restore идут через `docker exec`, а dump передаётся в `pg_restore` по stdin.
  Дамп при этом создаётся — knob нужен для прохождения проверки, не для
  сохранности данных.

### Апгрейд из дампа N-1

Путь «схема прошлого релиза + данные → dump → restore → release → replay → проверки»
проверяется тем же drill:

```sh
# 1. Пустая source-БД: bootstrap, миграции N-1 и seed.
UPGRADE_SMOKE_DATABASE_URL=postgresql://.../sisyphus_upgrade_src \
  uv run python scripts/db/db_upgrade_smoke.py --prepare

# 2. dump N-1 → restore в пустую target → release (последняя миграция) → replay удалений.
RESTORE_DRILL_SOURCE_DATABASE_URL=postgresql://.../sisyphus_upgrade_src \
RESTORE_DRILL_TARGET_DATABASE_URL=postgresql://.../sisyphus_upgrade_tgt \
  uv run python scripts/db/restore_drill.py --rows 20
```

`--prepare` останавливается после bootstrap, миграций N-1 и seed; последнюю
миграцию применяет `db_release.py` уже на восстановленной target. CI job
`restore-drill` выполняет этот сценарий вместе с обычным restore drill.
Остаётся прогнать артефакт именно прошлой сборки (а не N-1, собранный из
текущих файлов) и production-объём.

### Правила восстановления

- Восстановление **в рабочую БД** — решение владельца установки, а не
  операция drill. Копия возвращает состояние на момент её создания, поэтому
  данные, удалённые после этого момента, снова появятся; удаление обязано быть
  повторено из внешнего реестра (раздел ниже).
- `db-restore` в compose-режиме перезаписывает БД стенда (`--clean
  --if-exists`) и для drill не используется; для drill — только
  `DB_MODE=direct` и отдельная БД.
- **Целостность копии.** Без `<dump>.sha256` `db-restore` отказывает до
  `pg_restore`; явный пропуск проверки — только
  `SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1` с предупреждением. Для штатного
  восстановления используйте дамп вместе с парным checksum-файлом.
- **S3 вне дампа.** Бакет `sisyphus-files` не входит в `pg_dump` и не
  восстанавливается drill'ом. Удаление объектов после restore выполняется
  приложением идемпотентно; остаток виден в логе очистки и повторяется.
  Заявленный TTL исходных байтов — 3 дня (`StorageConfig.ttl_days`), бакетный
  lifecycle не используется; автоматический sweeper для `users/<id>/input/`
  пока не реализован (открытый долг в `docs/plans/plan.md`). Если нужна копия
  исходных файлов, её снимают средствами хранилища отдельно.
- Факт drill фиксируется в таблице ниже: дата, файл, что проверено, результат,
  измеренные RPO и RTO. Без строки в таблице восстановление не считается
  подтверждённым.
- Числа ledger в таблице — исторические: они относятся к схеме на дату drill'а,
  а не к текущему дереву. На снимке `60e2605` в `db/migrations` 59 SQL-файлов,
  ledger этой схемы — 60 (59 миграций + bootstrap); каждая новая миграция
  сдвигает число.

| Дата | Файл | Проверено | Результат | RPO | RTO |
|---|---|---|---|---|---|
| 2026-11-09 | `backups/drill/sisyphus_20261109T144626Z.dump` (315 КБ, `sisyphus_test`) | checksum OK; ledger 46 на дату drill'а; runs 22; conversations 10; messages 10; checkpoints `langgraph` 4 (`public`-копии в тестовой БД нет) | успех; восстановлено бинарником PG16 из контейнера, без предупреждений; временная БД удалена | ≤ 24 ч (цель; бэкап запускается вручную) | ~1 с на тестовом объёме; production-объём не измерен |
| 2026-11-12 | автоматический `restore_drill.py`, dump 148 188 Б, source `sisyphus_drill_ship_src` | checksum OK; ledger 47 на дату drill'а (46 миграций + bootstrap); 10 A/B-наборов; sentinel users/conversations/runs/messages/run_events сохранены; victim удалён replay во всех таблицах; release идемпотентен | успех; backup 0.47 с, restore 1.52 с, replay 0.82 с, release 4.25 с, RTO 6.65 с; временные БД удалены | ≤ 24 ч (цель) | 6.65 с на 10 наборах; production-объём не измерен |
| 2026-11-12 | synthetic volume: 20 000 A/B-наборов, dump 1 289 491 Б, source 82 041 879 Б, target 65 109 015 Б | checksum OK; ~160k строк (users/conversations/runs/messages/run_events); ledger 47 на дату drill'а; sentinel сохранены, victim удалён replay; release идемпотентен | успех; backup 0.75 с, restore 4.92 с, replay 0.95 с, release 4.78 с, RTO 10.74 с | ≤ 24 ч (цель) | 10.74 с на 160k строк; production-данные не использовались |
| 2026-11-12 | synthetic volume: 100 000 A/B-наборов, dump 5 881 337 Б, source 369 744 919 Б, target 280 493 079 Б | checksum OK; ~800k строк; ledger 47 на дату drill'а; 19 проверок OK, sentinel сохранены, victim удалён replay | успех; backup 1.78 с, restore 17.71 с, replay 0.91 с, release 4.57 с, RTO 23.34 с | ≤ 24 ч (цель) | 23.34 с на 800k строк; production-данные не использовались |

### Реестр удалений и replay после restore

Бэкап и PITR возвращают `app.*` и `langgraph.*` на момент копии, поэтому
аккаунты, удалённые после снятия дампа, снова появляются. Tombstone в
восстановленной БД не помогает: он тоже из прошлого.

- `DeleteAccountUseCase` пишет строку `{user_id, deleted_at}` во внешний
  append-only JSONL **до** `DELETE`: `SISYPHUS_DELETION_LEDGER_DIR` (по
  умолчанию `deletions/`, файл `deletions.jsonl`). Запись подтверждается
  `fsync` файла и каталога; недоступный реестр — `DeletionLedgerError` и отказ
  от удаления (fail-closed). Содержимого профиля и секретов в реестре нет.
- После успешного `db_restore.sh` в `direct`-режиме replay выполняется
  автоматически: `uv run python scripts/db/replay_deletions.py --dsn "$TARGET"`
  (в WSL без `uv` скрипт берёт `uv.exe` через interop; явный launcher — `UV=`).
  Ошибка replay — ненулевой exit: восстановленная БД **не принята**. Без replay
  удалённые аккаунты остаются в копии и снова обслуживаются приложением.
- Compose-режим replay не запускает (DSN стенда задаётся внутри compose):
  скрипт печатает обязательную команду. Ручной запуск:
  `REPLAY_DELETIONS_DATABASE_URL=... uv run python scripts/db/replay_deletions.py`
  (DSN только из env/`--dsn`, fallback на `DATABASE_URL` запрещён). `--dry-run`
  показывает список без БД; коды выхода: 0 — успех, 1 — сбой replay, 2 — нет
  DSN или реестра.
- `SISYPHUS_SKIP_DELETION_REPLAY=1` отключает шаг. Это допустимо только для
  проверки копии без приёмки в эксплуатацию; такая БД не считается принятой.
- Реестр хранится вне volume БД и не входит в дамп. Срок хранения — не меньше
  максимального окна, из которого возможен restore (retention бэкапов и PITR
  при его включении), плюс запас: удалить реестр раньше — значит оставить
  старые копии без очистки. Права: файл `0600`, каталог доступен только
  эксплуатационной роли; `db-backup-prune` реестр не трогает.
- В контейнерном стенде каталог реестра обязан быть общим host-томом UI,
  worker'ов и оператора restore (`./deletions:/app/deletions`,
  `SISYPHUS_DELETION_LEDGER_DIR=/app/deletions`). В `compose.prod-like.yml`
  том смонтирован во все процессы, которые могут писать реестр. Новый стенд
  без этого тома пишет реестр внутрь контейнера, и replay после restore его
  не видит.
- Replay идемпотентен: отсутствие пользователя не ошибка, tombstone
  записывается, повторный запуск безопасен.

## Checkpoint: замер и пороги

`make.exe db-checkpoint-metrics` (или `uv run python scripts/ops/checkpoint_metrics.py`)
читает только `langgraph.checkpoints`, `checkpoint_blobs`, `checkpoint_writes` и
`app.runs`. DSN — `CHECKPOINT_METRICS_DATABASE_URL`, фолбэк `DATABASE_URL`;
встроенного значения нет, соединение read-only, чтобы замер не попал в рабочую
БД по ошибке. Make-цель не читает dotenv-файлы: DSN задаётся в окружении явно.
`--store` добавляет размер `langgraph.store`.

Замер печатает JSON:

- по каждой таблице — `rows`, `sum(pg_column_size(...))` и максимальный размер
  строки;
- по каждому треду — разбивку по таблицам, `total_bytes`, число запусков и
  календарный интервал от первого до последнего запуска;
- p50/p95/max на тред и на run, top-N самых больших тредов (`--top`);
- `run`-значение — это полный размер треда на момент замера. Несколько
  запусков одного разговора делят один тред, поэтому сумма по run не аддитивна.

Пороги: `--fail-if-run-mb` (по умолчанию 5 МиБ) и `--fail-if-thread-mb`
(по умолчанию 100 МиБ). Превышение — exit 1, ошибка DSN/схемы/БД — exit 2.
Остановка: при run > 5 МиБ или треде > 100 МиБ windowing/компакция (WP1.2)
выполняются **до** фазы 1.

Индустриальные ориентиры для сверки, не вместо замера:

- 1–10 КБ сериализованного состояния на один super-step;
- 30-шаговый run ≈ 0.5–5 МБ;
- тред без windowing растёт квадратично от числа ходов; windowing ~40 сообщений
  ≈ 80 КБ;
- файлы в state — только ссылки, а не байты содержимого.

Замер на тестовом контуре 2026-11-09 (`sisyphus_test`, HEAD `36f64ab`):
3 треда, 4 checkpoint-строки (20 Б), 2 blob-строки (0 Б), 2 write-строки
(10 Б), `store` 3 строки (15 Б); p50/p95/max на тред 10/10/10 Б; 25 запусков,
checkpoint есть у 3, максимум на run 10 Б. Данные синтетические
(интеграционные фикстуры), поэтому числа не характеризуют реальную нагрузку.
Для масштаба dev-контур: 2 треда, крупнейший `conv-it-mcp` — 42 checkpoint
(112 943 Б) + 66 writes (10 411 Б), 123 354 Б, максимальная строка 3 307 Б,
≈2.5–2.7 КБ на super-step, то есть внутри индустриального диапазона.
Production-объём и p95 `aget_state` — release gate; сам скрипт p95 `aget_state`
не измеряет, для этого нужен профиль чтения на production-объёме. Без этих
данных числа WP1.2 и триггеров фазы 4 не считаются подтверждёнными.

## Мониторинг durability

`make.exe db-health` (или `uv run python scripts/ops/durability_probe.py`) —
read-only проверка без секретов в выводе. DSN — `DURABILITY_DATABASE_URL`,
фолбэк `DATABASE_URL`; make-цель не читает dotenv-файлы, DSN задаётся в
окружении процесса.
Каталог бэкапов — `BACKUP_DIR` (по умолчанию `backups/`).
Коды: 0 — норма, 1 — нарушение порога, 2 — нет DSN/прав/БД.

| Сигнал | Источник | Поля JSON | Порог |
|---|---|---|---|
| Репликация | `pg_stat_replication` | `replicas`, `streaming`, `max_lag_bytes`, `max_lag_seconds`; на primary без реплик — `null` | `DURABILITY_MAX_LAG_SECONDS` (30); `--require-replica` делает отсутствие реплик нарушением |
| WAL-архив | `pg_stat_archiver` | `archive_mode`, `last_archived_time`, `last_archive_age_seconds`, `failed_count` | при `archive_mode != off`: `failed_count > 0` или возраст > `SISYPHUS_ARCHIVE_MAX_AGE_SECONDS` (3600) |
| Бэкап | `BACKUP_DIR`, `sisyphus_*.dump` | `newest`, `age_hours`, `files` | `SISYPHUS_BACKUP_MAX_AGE_HOURS` (24); отсутствие файла — тоже нарушение |
| Пул и сессии | `pg_stat_activity` | `connections`, `active`, `idle`, `idle_in_transaction`, `longest_query_seconds`, `max_connections`, `pool_utilization` | информационно; соединение самого probe исключено |
| Autovacuum | `pg_stat_user_tables`, `pg_stat_progress_vacuum` | `max_dead_tuples`, `table`, `oldest_last_autovacuum`, `oldest_autovacuum_age_seconds`, `running_vacuums` | `MAX_DEAD_TUPLES` (100000) |

Алерты и runbook:

- **`backup.age_hours` = null или выше порога.** Планировщик не запускает
  `db-backup`, изменился `BACKUP_DIR` или prune удалил лишнее. Проверить cron и
  путь, выполнить `make.exe db-backup`, убедиться, что появился свежий
  `sisyphus_*.dump` и checksum. Не продлевать порог, пока причина не устранена.
- **`archiving.*`.** При `archive_mode=on/always` ошибка архивации или старый
  `last_archived_time` означает проблему `archive_command`, места под WAL или
  прав. Проверить `pg_stat_archiver`, каталог архива и свободное место; релиз не
  выпускать до зелёного сигнала. `archive_mode=off` допустим только на
  локальном/тестовом контуре; для production это failure release gate.
- **`replication.missing` / `replication.max_lag_seconds`.** На production probe
  запускается с `--require-replica`. Рост лага — проверить standby, сеть и I/O;
  при дальнейшем росте остановить запись и действовать по failover-runbook
  (WP0.1). Порог 30 секунд — стартовое значение, уточняется на production.
- **Сессии `idle in transaction`.** Найти запрос в `pg_stat_activity`, завершать
  сессию только с подтверждения владельца. Рост `pool_utilization` и
  `longest_query_seconds` — сигнал к проверке PgBouncer и блокировок.
- **`autovacuum.max_dead_tuples`.** Выше `MAX_DEAD_TUPLES` — выполнить
  `VACUUM (VERBOSE, ANALYZE) <таблица>` и проверить долгие транзакции/старые
  snapshot'ы; ход процесса виден в `pg_stat_progress_vacuum`.
- **Exit 2.** Это не алерт о деградации, а ошибка конфигурации: нет DSN, нет
  прав на статистику или БД недоступна. Чинить доступ, а не порог.

Проверка алертов на тестовом контуре 2026-11-09 (`sisyphus_test`): штатный
прогон — `status=ok`, exit 0, `replication=null` (реплики нет), `archive_mode=off`,
свежесть бэкапа ≈4 ч, максимум мёртвых строк 49; для воспроизводимости
`BACKUP_DIR=backups/drill` (по умолчанию `backups/` может быть пуст без свежего
дампа, тогда exit 1 по `backup.age_hours`). Сценарии отказа сработали:
`--backup-max-age-hours 1` → exit 1 (`backup.age_hours`), `--require-replica` →
exit 1 (`replication.missing`), замер checkpoint с нулевыми порогами → exit 1
(`run.max_bytes`, `thread.max_bytes`). Эти прогоны доказывают пороговую логику,
но не production-топологию.

Production release gate: подключение probe к primary с ролью, дающей
`pg_monitor`/`pg_read_all_stats`; `archive_mode=on` и непрерывный WAL-архив;
standby с проверенным лагом; `BACKUP_DIR` на durable-хранилище; запуск с
`--require-replica` и зафиксированный exit 0. Подключение к production-реплике,
архиву и планировщику бэкапов выполняется вместе с WP0.1/0.2, а не в локальном
контуре.

## PgBouncer

- transaction mode, `AUTH_TYPE=scram-sha-256`, `MAX_PREPARED_STATEMENTS=100`;
- `DEFAULT_POOL_SIZE=30`, `MAX_CLIENT_CONN=100`;
- приложение ходит через PgBouncer, но **session advisory lock** — только по
  прямому DSN `SISYPHUS_WORKER_LOCK_DSN` (иначе transaction mode ломает lock);
- `PERSISTENCE_POOL__PREPARED_STATEMENTS=true` должен соответствовать
  `MAX_PREPARED_STATEMENTS`; при несовместимом PgBouncer ставь `false`.
  Ключ — `[pool].prepared_statements` (`PersistenceConfig.pool`), env-путь —
  `PERSISTENCE_POOL__PREPARED_STATEMENTS`;
- `search_path` передаётся через `options` в DSN и проверяется readiness:
  полный список обязательных таблиц — `REQUIRED_SCHEMA_TABLES` в
  `src/agent_core/persistence/checkpointer.py`.
- `MAX_PREPARED_STATEMENTS=100` — LRU-кэш подготовленных запросов на одно
  серверное соединение, а не жёсткий лимит: при переполнении PgBouncer вытесняет
  редкие запросы и готовит их заново. Ручной синтетический прогон на PgBouncer
  1.26.1 (20 клиентов × 100 уникальных запросов при `pool_size=1`) дал 0 ошибок;
  это проверка инфраструктурного лимита, а не профиля реального LLM. Больше
  лимит — меньше переподготовок, но больше памяти и CPU.
- Пересматривать конфигурацию при первом реальном LLM-прогоне и при появлении
  `cached plan must not change result type` в логах.
- При росте CPU/памяти или частых переподготовках: поднять
  `MAX_PREPARED_STATEMENTS` (кэш занимает память на каждом серверном соединении)
  либо ограничить клиентский кэш через `prepared_statements=false`; для
  несовместимой конфигурации PgBouncer остаётся только `false`.
- После DDL-миграции, меняющей типы колонок, ошибка `cached plan must not change
  result type` лечится `RECONNECT` на консоли PgBouncer: кэш планов сбрасывается
  без рестарта приложения.

## Наблюдаемость и выбор backend'а

- Entrypoints и UI поднимают слой через `src.bootstrap.observability`:
  `setup_observability()` читает `ObservabilityConfig` (`OBSERVABILITY_*`),
  проверяет инварианты и выбирает адаптер `phoenix`/`langfuse`/`mlflow`/`opik`;
  `shutdown_observability()` закрывает handle и backend. `build_agent` слой не
  запускает.
- Пока не задан ни один `OBSERVABILITY_*`, старые `PHOENIX_*` и
  `config/tracing*.toml` переводятся в Phoenix-секцию — существующий стенд
  работает без миграции. Явный `OBSERVABILITY_*` сильнее legacy, vendor env
  (`LANGFUSE_HOST`, `MLFLOW_TRACKING_URI`, `OPIK_API_KEY` и т.п.) автоматически
  не читаются; секции задаются как `OBSERVABILITY_<BACKEND>__*`. Ошибка
  конфигурации не откатывается к Phoenix.
- В production внешний endpoint обязан быть HTTPS вне localhost; секции не
  переопределяют `capture_content`/`mask_spans`; `required=true` у worker'ов
  превращает недоступный коллектор/пакет в типизированную ошибку старта, UI
  работает fail-open. `OBSERVABILITY_ENABLED=false` честно выключает слой без
  probe. Устройство — [src_infrastructure_observability](./src_infrastructure_observability.md).
- `scripts/dev/dev_stack.py` поднимает, ждёт health и печатает локальный Phoenix
  только при `backend=phoenix` и `enabled=true`; для Langfuse/MLflow/Opik
  Phoenix-контейнер не запускается. `--no-phoenix` сохранён.

## TLS к Phoenix

```
app → https://phoenix-tls:6006 → phoenix:6006
```

- `phoenix-tls` — NGINX с self-signed сертификатом; SAN включает `phoenix-tls`
  и `localhost`.
- App доверяет CA через единый resolver: приоритет у `PHOENIX_CA_CERTIFICATE`,
  затем `OTEL_EXPORTER_OTLP_CERTIFICATE`; health-check, OTLP-экспортёр,
  feedback-аннотации и `production_preflight.py` используют один путь. Если оба
  пути заданы и различаются, файл отсутствует или нечитаем — явная ошибка
  (preflight блокирует релиз).
- Phoenix auth: `PHOENIX_ENABLE_AUTH=true`, `PHOENIX_SECRET` и
  `PHOENIX_ADMIN_SECRET` (требование Phoenix: ≥32 символа, цифра и строчная
  буква, значение отличается от `PHOENIX_SECRET`).
- На стенде admin secret используется и как bearer для OTLP. В production нужен
  отдельный system API key, а admin secret убирается после провижининга.
- Если коллектор недоступен, поведение задаёт `required`: prod-профиль и
  prod-like стенд для worker'ов работают с `required=true` и падают на старте
  (`CollectorUnavailableError`), а не деградируют молча. Поэтому worker'ы
  (процессы, которые пишут спаны) ждут `phoenix-tls` со `service_healthy`, а
  сам прокси — `phoenix` со `service_healthy`; UI получает общий
  `PHOENIX_COLLECTOR_ENDPOINT`/`PHOENIX_API_KEY`/CA/проект,
  `PHOENIX_SERVICE_NAME=sisyphus-ui` и перекрывает `PHOENIX_REQUIRED=false`: UI
  поднимает трейсинг в lifespan fail-open (accept-спан и `traceparent` уходят,
  когда коллектор доступен), не ждёт `service_healthy` для `phoenix-tls` и
  стартует без коллектора. `PHOENIX_REQUIRED=false` для worker'а preflight
  блокирует (`scripts/ops/production_preflight.py` валидирует
  `PhoenixTracingConfig` из env и допускает `false` только у сервиса с
  суффиксом `-ui`).
  `/readyz` проверяет БД, а не коллектор.
- Битый/отсутствующий CA при `required=false` не роняет процесс: health-check
  возвращает «недоступен», трейсинг выключается. При `required=true` это
  ошибка старта, а не тихий пропуск трейсинга.

## Нагрузочный профиль

```sh
docker compose --env-file environment/.env.prod -f compose.prod-like.yml -f compose.loadtest.yml \
  up -d --build postgres-app postgres-phoenix pgbouncer migrate
docker compose --env-file environment/.env.prod -f compose.prod-like.yml -f compose.loadtest.yml \
  up -d load-worker-1 load-worker-2
docker compose --env-file environment/.env.prod -f compose.prod-like.yml -f compose.loadtest.yml run --rm loadgen
```

- `compose.loadtest.yml` скрывает реальные run-worker/memory-worker профилем
  `loadtest-disabled`, чтобы они не забрали синтетические runs.
- `scripts/load/load_executor.py` подменяет executor и сужает выборку до
  `load-user-*`; claim, lease, fencing, finalize и PgBouncer остаются
  продуктовыми, а reconcile, история и курация памяти осознанно отключены.
- `scripts/load/load_stand.py` вставляет accepted-runs напрямую, считает queue wait,
  execution, throughput и overlap, чистит runs/messages/conversations в `finally`.
- Зафиксированные значения: 2 worker'а × 10 слотов, 10 соединений пула на
  процесс, PgBouncer 30/100, 5 `running` на пользователя.
- Измерения 20×5/20×6/20×10: throughput 48.37/51.16/45.25 run/s, p95 queue
  1.74/1.86/3.95 с, execution p95 304/353/296 мс, max overlap 20; completed
  100/120/200. Это **queue/DB smoke**, не capacity-решение: нет LLM, HITL,
  курации памяти и UI; pool wait/SQL latency не выделены.
- Повторный замер на текущей сборке (20×5/20×6/20×10):
  throughput 44.4/49.0/52.6–55.1 run/s, p95 queue 1.90/2.03/3.17–3.47 с,
  execution p50/p95 244/314 мс, max overlap 20, completed 100/120/200.
  Число зависит от состояния хоста: при нехватке памяти (Docker VM плюс
  параллельные сборки, ~0.9 ГБ свободных) те же профили дают 25–40 run/s и
  p95 execution до 0.6 с, поэтому замер валиден только на свободном стенде и
  без одновременных сборок/тестов. Чужой запуск worker'ов и остатки прошлых
  прогонов на результат не влияют: `load_stand` чистит свои строки в `finally`.
- Fencing двух worker'ов отдельно проверяется на живом PostgreSQL:
  `tests/integration/test_two_worker_fencing.py` — одновременный claim через
  `asyncio.Barrier` выигрывает ровно один worker, takeover истёкшего lease даёт
  `attempt+1`, stale event/final отклоняются, терминальное событие одно.

## Приёмка стенда

- `/healthz` → 200; `/readyz` → 200 при живой БД и совпадении версии схемы со
  сборкой (`expected == applied` в логе readiness); при остановленном PgBouncer
  или расхождении версий — 503 и восстановление после рестарта/релиза.
- Логин выдаёт `__Host-sisyphus_sid` с `Secure`: в `x-app-env` зафиксирован
  `SISYPHUS_SESSION_COOKIE_SECURE=1` (0 — только plain-HTTP локальный стенд).
- `PHOENIX_REQUIRED=true` исполняется: остановить `phoenix`, затем
  `docker compose --env-file environment/.env.prod -f compose.prod-like.yml run --rm --no-deps run-worker-1` →
  процесс завершается с `CollectorUnavailableError` и non-zero кодом (зависимость
  `service_healthy` при обычном `up` до этой ветки не пускает; у UI
  `PHOENIX_REQUIRED=false`, поэтому UI стартует без `phoenix-tls`). Вернуть
  Phoenix и убедиться, что worker стартует. Это проверка ветки отказа, а не
  только декларации compose.
- Оба run-worker'а в multi-режиме; kill одного не останавливает второй.
- Runtime `CREATE TABLE app.*` → `permission denied`; runtime `INSERT/SELECT`
  работает; migrator DDL работает.
- Синтетический OTLP-спан доходит до проекта Phoenix; `/v1/projects` с ключом
  отвечает. UI-спан `run.accept` и дочерний `run.execute` worker'а имеют общий
  `trace_id` (сквозной `traceparent` из `app.runs`).
- `docker compose ... config` валиден; после проверки стенд гасится
  (`down`, volumes сохраняются; `down -v` — только осознанно).

## Логи: хранение, ротация и приватность

Приложение пишет только в `sys.stderr` через `StreamHandler`: файлового
обработчика и встроенной ротации у `setup_logging()` нет. В `local` это текст
и `DEBUG`, в `test`/`prod` — JSON и `INFO`; в `prod` `format='text'` и
`mask=False` запрещены инвариантом `LoggingConfig`. Маскирование секретов/PII
выполняется `MaskingFilter` fail-closed на логгере и namespace `src.*`; реестр
PII и правило «логи не удаляются tombstone-ом» — [security](./security.md),
устройство логгера — [src_infrastructure](./src_infrastructure.md).

Текущее состояние стендов:

- `make up` (`scripts/dev/dev_stack.py`) перенаправляет stdout/stderr дочерних
  процессов в `logs/<name>.<метка>-<pid>.log` и общий `logs/<name>.log`
  (append-only); ротации и retention у скрипта нет, это локальные dev-логи.
- `compose.prod-like.yml` не задаёт `logging`-драйвер и его опции: контейнеры
  пишут в stdout/stderr, Docker складывает их драйвером по умолчанию
  (`json-file`), а `make stand-logs`/`logs` только следуют за потоком.

Контракт production-развёртывания (рекомендация, в compose не включена):
приложение остаётся источником stdout/stderr без файлового sink, а хранение,
ротацию и retention обеспечивает хост или внешний коллектор — драйвер Docker
(`json-file` с `max-size`/`max-file`, `journald`, `fluentd`, `awslogs`, `gelf`)
либо сборщик из stdout. Срок хранения логов задаётся там же и согласуется с
политикой PII и удаления данных; локальный `logs/` не является долговременным
хранилищем и в production не используется.

## Принятые решения и триггеры пересмотра

| Решение | Причина | Пересмотреть, если |
|---|---|---|
| Личный workspace, без `workspace_id` | shared-режима нет; `user_id` — граница | появляются команды/организации |
| Обрыв worker'а | прогресс терялся, `interrupted` терминален | один checkpoint-resume `astream(None)`, затем `interrupted` |
| Один memory-worker | куратор должен иметь один порядок активаций | куратор перестаёт успевать |
| Multi run-worker только флагом | нужен rollback и наблюдаемость | замеры подтверждают необходимость |
| Lock по прямому DSN | session lock несовместим с PgBouncer transaction mode | PgBouncer переходит на session mode |
| Отдельная release-роль | runtime не должен делать DDL | появляется managed-мигратор |
| TLS-прокси к Phoenix | prod-профиль запрещает http-коллектор | появляется OTEL collector с TLS |

## Явно вне scope

- managed PostgreSQL, PITR/failover и реальные сетевые политики. Для egress
  контракт такой: запрет private/loopback/link-local/169.254.169.254 и
  Pod/Service/Node CIDR для IPv4 и IPv6, проверка адреса после DNS и на каждом
  redirect, default-deny NetworkPolicy и отдельный namespace для browser; здесь
  этих границ нет, единственный барьер — SSRF-гард приложения;
- production-секреты, HSTS/CSP/rate limiting на публичном ingress;
- HA UI/Redis state, несколько memory-worker'ов;
- OTEL collector и буферизация при недоступном Phoenix (сейчас экспорт идёт
  напрямую в TLS-прокси).


## UI и PostgreSQL: контракт первого запроса

UI поднимает контейнер в lifespan `rx.App` до `startup.complete`: при
недоступном PostgreSQL процесс не обслуживает запросы и `/readyz` возвращает
`503`. Это осознанный fail-closed: in-memory fallback для UI удалён. Для
деплоя это значит, что порядок «PostgreSQL → миграции → UI/worker» обязателен,
а readiness-probe не должен считаться успешным до первого bootstrap.


## Фаза 4: триггеры по метрикам

Фаза 4 ADR-DB-001 не выполняется по календарю. Read-only отчёт:

```sh
PHASE4_DATABASE_URL=postgresql://... make phase4-triggers
```

Метрики, которых нет в схеме БД, передаются файлом:

```json
{"polling_qps": 1200, "pool_wait_p95_ms": 60, "aget_state_p95_ms": 700, "ui_replicas": 2}
```

```sh
PHASE4_DATABASE_URL=postgresql://... \
  uv run python scripts/ops/phase4_triggers.py --metrics metrics.json
```

Окно наблюдения меньше суток даёт `insufficient_data` для месячного роста: load-прогон нельзя
экстраполировать на месяц. Отчёт классифицирует: месячный рост `app.run_events` (>50 ГиБ), dead tuples
(>100k), размер самого большого checkpoint-треда (>100 МиБ), p95 `aget_state`
(>500 мс), polling QPS (>1000), p95 ожидания пула (>50 мс) и число UI-процессов
(>1). Отсутствующие production-метрики помечаются `insufficient_data`, а не
нулём. Действие для каждого триггера — в JSON-поле `action`. Пока ни один
триггер не сработал, партиционирование `app.run_events` и внешний UI-state не
включаются (ADR §Фаза 4). LISTEN/NOTIFY включён по локальному W7-замеру с
polling fallback (см. [src_ui_reflex](./src_ui_reflex.md) и
[plan](../plans/plan.md)); production-подтверждение по-прежнему требует
production-метрик.


## Pre-production closure: граф, QPS/pool wait, HA/PITR

В Windows-окружении вместо `uv run` используй `uv.exe run`.

```sh
# Реальный registry-граф с fake-LLM; пишет только свои langgraph thread_id.
GRAPH_LOAD_DATABASE_URL=postgresql://... \
  uv run python scripts/load/graph_load.py --threads 3 --turns 60 \
  --metrics-out /tmp/graph_metrics.json

# Probe polling QPS и ожидания пула (синтетический pre-production сигнал).
PHASE4_DATABASE_URL=postgresql://... \
  uv run python scripts/load/phase4_load_probe.py --clients 10 --seconds 3 \
  --target-qps 600 --pool-size 5 --metrics-out /tmp/probe_metrics.json

# HA/PITR preflight: env + pg_settings + durability_probe, read-only.
APP_ENV=prod PREFLIGHT_DATABASE_URL=postgresql://... BACKUP_DIR=backups \
  uv run python scripts/ops/production_preflight.py
```

Preflight читает те же dotenv-файлы стенда, что и приложение, а в профиле
`prod` дополнительно требует `environment/.env.prod` (или явный `--env-file`):
иначе проверка шла бы по неполному набору значений. Приоритет загрузки:
переменные процесса → явный `--env-file` → автоматические файлы стенда.
Production-инварианты `PersistenceConfig`, `StorageConfig`, выбранного
observability-конфига (`ObservabilityConfig` с backend'ом, либо совместимый
`PhoenixTracingConfig` при Phoenix-only env без `OBSERVABILITY_*`) проверяются
той же pydantic-валидацией, что и при старте приложения
(`from_env_mapping(..., app_env=Environment.PROD)`). Preflight блокирует
неизвестный backend, отсутствие обязательных полей выбранной секции (Phoenix —
ключ/CA/required, Langfuse — project/secret, MLflow — experiment и ключ
внешнего endpoint, Opik — ключ/project/workspace) и внешний `http://`; для
worker'а `required=true` обязателен (`false` допустим только у сервиса `*-ui`).
Для legacy Phoenix сообщения и имена проверок (`phoenix_config`, `phoenix_key`,
`phoenix_ca`, `phoenix_required`) сохранены. Секреты Vault preflight не
расшифровывает: наличие/валидность активного KEK проверяет fail-closed граница
запуска (`ensure_runtime_ready`/`validate_active_kek`), а ротация выполняется
`scripts/ops/rotate_secrets_kek.py` с резервной копией KEK у оператора.

`--metrics-out` пишет только ключи, которые принимает
`phase4_triggers.py --metrics`: `checkpoint_max_thread_bytes`/`aget_state_p95_ms`
и `polling_qps`/`pool_wait_p95_ms`. Полный JSON остаётся в stdout.

`graph_load` использует продуктовый `AgentRegistry`/middleware и fake-модель,
поэтому checkpoint-состояние репрезентативно; треды идут последовательно, а
байты считаются по payload-колонкам (`checkpoint`/`blob`), как в
`checkpoint_metrics.py`. Метрики помечены `synthetic`, в отчёте есть
`cleanup.remaining_rows` (после прогона — 0). `phase4_load_probe` — отдельный
пул `min_size=max_size`, а не пул UI; production pool wait берётся из
`get_stats()` общего пула приложения. `production_preflight` требует streaming-
реплику с известным лагом и не заменяет restore drill: свежий дамп не
доказывает PITR.

Провайдерский smoke (ручной, без записи в репозиторий):

```sh
uv run python -c "import asyncio,time; from langchain_ollama import ChatOllama; \
m=ChatOllama(model='qwen3:8b-q4_K_M', base_url='http://localhost:11434', num_predict=16, reasoning=False, timeout=300); \
t=time.perf_counter(); r=asyncio.run(m.ainvoke('Ответь одним словом: столица Франции')); \
print(round(time.perf_counter()-t,2), r.content)"
```

.DEFAULT_GOAL := help

UV      ?= uv
export PYTHONPATH = .

# Рецепты выполняются в cmd.exe на Windows и в sh на Linux/macOS.
# На Windows без `sh` POSIX-скрипты идут через WSL: в дистрибутиве есть sh,
# psql и sha256sum, а compose берётся с Windows-хоста — интеграция Docker
# Desktop с дистрибутивом может быть выключена.
ifeq ($(OS),Windows_NT)
# `copy` не перезаписывает существующий файл только под `if not exist`; косые
# черты внутри кавычек cmd.exe понимает непредсказуемо, поэтому путь переводится
# в Windows-вид.
ENV_LOCAL_COPY = if not exist "$(subst /,\,$(ENV_LOCAL))" copy "$(subst /,\,$(ENV_LOCAL_TPL))" "$(subst /,\,$(ENV_LOCAL))"
ENV_PROD_CHECK = if not exist "$(subst /,\,$(ENV_PROD))" (echo env-prod: $(ENV_PROD) отсутствует, восстановите: git checkout -- $(ENV_PROD) & exit /b 1)
ifeq ($(strip $(shell where sh 2>NUL)),)
WSL_DISTRO ?= $(if $(SISYPHUS_WSL_DISTRO),$(SISYPHUS_WSL_DISTRO),Ubuntu)
COMPOSE    ?= docker.exe compose --env-file $(ENV_LOCAL_DOCKER)
SH          = wsl.exe -d $(WSL_DISTRO) --cd "$(CURDIR)" -e env COMPOSE="$(COMPOSE)" sh
else
COMPOSE    ?= docker compose --env-file $(ENV_LOCAL_DOCKER)
SH          = sh
endif
else
ENV_LOCAL_COPY = test -f "$(ENV_LOCAL)" || cp "$(ENV_LOCAL_TPL)" "$(ENV_LOCAL)"
ENV_PROD_CHECK = test -f "$(ENV_PROD)" || { echo "env-prod: $(ENV_PROD) отсутствует, восстановите: git checkout -- $(ENV_PROD)"; exit 1; }
COMPOSE    ?= docker compose --env-file $(ENV_LOCAL_DOCKER)
SH          = sh
endif

# Dotenv стенда живёт в `environment/` (корневой `.env` — только legacy).
ENV_DIR       = environment
ENV_LOCAL     = $(ENV_DIR)/.env.local
ENV_LOCAL_TPL = $(ENV_DIR)/.env.local.sample
# docker.exe резолвит относительный --env-file от своего cwd, а вызов идёт
# из WSL-шелла: абсолютный путь снимает зависимость от этого.
ENV_LOCAL_DOCKER = $(CURDIR)/$(ENV_LOCAL)
ENV_PROD      = $(ENV_DIR)/.env.prod
ENV_PROD_DOCKER = $(CURDIR)/$(ENV_PROD)

# Снимки и брифы синка Sisyphus пишутся вне репозитория (devtools.sync это проверяет).
SYNC_OUT    ?= ../sisyphus-sync-snapshots
SYNC_BRIEFS ?= ../sisyphus-sync-briefs

# Prod-like стенд целиком в Docker: сборка образов приложения + S3/Phoenix/
# PostgreSQL/nginx. Отдельно от `up`, который держит инфраструктуру в compose,
# а UI/worker запускает процессами хоста.
ifeq ($(OS),Windows_NT)
STAND_COMPOSE ?= docker.exe compose -f compose.prod-like.yml --env-file $(ENV_PROD_DOCKER)
else
STAND_COMPOSE ?= docker compose -f compose.prod-like.yml --env-file $(ENV_PROD_DOCKER)
endif
#: Реплик `run-worker-2`; всего воркеров `1 + STAND_WORKERS`.
STAND_WORKERS ?= 1

DB_MGR = $(SH) scripts/db/db_manager.sh

.PHONY: help build up stand stand-build stand-down stand-logs stand-status check-fast check-all check-db hooks-install hooks-check audit audit-deps audit-deps-all audit-osv audit-sbom audit-perf audit-mutation audit-list audit-clean phase4-triggers env env-prod deps worker task-worker memory-worker reflex-compile ui-build reflex-run lan-run db-up db-setup db-init db-migrate db-cron db-cleanup db-status db-verify db-reset db-release db-backup db-backup-prune db-restore db-restore-drill db-checkpoint-metrics db-health dev lint fmt typecheck test test-ui playwright-install check policy-check down logs clean clean-volumes phoenix-up phoenix-down phoenix-logs coverage coverage-db audit audit-all sbom mutation perf agent-doctor agent-check agent-diagnose model-capabilities agent-toolkit-check agent-mcp agent-ui-status agent-ui-release sandbox-up sandbox-prune bench-pull bench-report bench-ui bench-dev-ui bench-phoenix-sync bench-phoenix-datasets bench-phoenix-experiments bench-phoenix-import sync-status sync-plan sync-snapshot sync-briefs sync-verify sync-record sync-mirror sync-domain-trace sync-db-check sync-late-commits sync-gates

help:
	@echo Available targets:
	@echo   up                 весь стек: postgres + phoenix + worker + memory-worker + Reflex UI (Ctrl+C — стоп)
	@echo   dev                env + deps + db-setup + Reflex UI (worker запускается отдельно)
	@echo   env                создать environment/.env.local из шаблона, если файла нет
	@echo   env-prod           проверить наличие environment/.env.prod (несекретная prod-раскладка, в git)
	@echo   deps               uv sync --locked
	@echo   db-up              start postgres container and wait until healthy
	@echo   db-setup           full DB bootstrap via scripts/db/db_manager.sh (init + migrate + cron + status)
	@echo   db-init            create data layer + langgraph persistence schema
	@echo   db-migrate         apply schema migrations
	@echo   db-cron            register retention functions and pg_cron jobs
	@echo   db-cleanup         run history/run-journal retention
	@echo   db-status          show database tables and pg_cron status
	@echo   db-verify          offline verification of all SQL files in db/
	@echo   db-reset           drop volume and rebuild full DB schema from scratch
	@echo   db-release         serialized release: migrations + maintenance + LangGraph setup
	@echo   db-backup          pg_dump custom-format + checksum (BACKUP_DIR, DATABASE_URL)
	@echo   db-backup-prune    удалить копии старше SISYPHUS_BACKUP_RETENTION_DAYS (по умолчанию 30; 0 — не удалять)
	@echo   db-restore         destructive: FILE=backups/...dump, SISYPHUS_RESTORE_CONFIRM=YES; compose-режим перезаписывает БД стенда, для drill — DB_MODE=direct + RESTORE_DATABASE_URL отдельной БД
	@echo   db-restore-drill   backup -> отдельная БД -> replay -> release -> проверки (RESTORE_DRILL_SOURCE/TARGET_DATABASE_URL)
	@echo   db-checkpoint-metrics замер checkpoint LangGraph: байты, p50/p95, пороги (CHECKPOINT_METRICS_DATABASE_URL)
	@echo   db-health          read-only durability: репликация, архив, бэкап, сессии, autovacuum (DURABILITY_DATABASE_URL)
	@echo   worker             durable run worker (UI принудительно worker-режим)
	@echo   task-worker        unified run + memory worker (флаг SISYPHUS_UNIFIED_TASK_WORKER)
	@echo   memory-worker      отдельный extraction worker (durable memory jobs)
	@echo   reflex-compile     compile Reflex UI (Python compile; Vite bundle не собирает)
	@echo   ui-build           полная prod-сборка фронтенда + manifest (.web/.sisyphus-ui-build.json)
	@echo   reflex-run         run Reflex UI in prod mode on :8913
	@echo   lint               ruff check
	@echo   fmt                ruff format
	@echo   typecheck          ty static type check
	@echo   test               run pytest suite
	@echo   test-ui            run Playwright E2E (isolated DB via SISYPHUS_E2E_DATABASE_URL or SISYPHUS_E2E_ADMIN_URL; TARGET=nodeid or "-k expr" for one scenario)
	@echo   playwright-install install Chromium browser for Playwright E2E tests
	@echo   check              ruff check + format --check + ty + semantic noise + domain trace + observability lint + noqa policy + pytest + coverage
	@echo   policy-check       политика подавлений PLC0415/S608 и размера модулей (scripts/quality/{ruff_policy,module_size}.py)
	@echo   check-fast         быстрый gate: lint, format, ty, semantic noise, observability lint, contract tests
	@echo   check-db           обязательный DB-gate: схема + все integration-тесты, skip без БД = fail
	@echo   hooks-install      установить git pre-commit хук с check-fast
	@echo   hooks-check        проверить, установлен ли хук
	@echo   coverage           pytest with coverage threshold (75%, unit+contract)
	@echo   coverage-db        coverage 75% на unit+contract+integration с PostgreSQL
	@echo   audit              deps + deps-all + osv + sbom (артефакты в logs/devtools/audit)
	@echo   audit-deps         pip-audit: runtime-зависимости
	@echo   audit-deps-all     pip-audit: все группы, включая dev
	@echo   audit-osv          OSV: Python (uv.lock) и npm (bun.lock)
	@echo   audit-sbom         CycloneDX SBOM runtime-зависимостей
	@echo   audit-perf         performance baseline критических путей
	@echo   phase4-triggers    read-only триггеры фазы 4 (ADR-DB-001)
	@echo   audit-mutation     scoped mutation baseline (cosmic-ray)
	@echo   audit-list         что проверяется и какие нужны предусловия
	@echo   audit-clean        удалить артефакты аудита
	@echo   audit-all          pip-audit including dev dependencies
	@echo   sbom               CycloneDX SBOM of runtime dependencies (logs/devtools/audit)
	@echo   agent-doctor       read-only окружение, БД, Phoenix, порты (devtools/agent)
	@echo   agent-check        быстрый контур через dev-toolkit (ruff + ty + unit/contract)
	@echo   agent-diagnose     диагностика запуска: make agent-diagnose RUN_ID=run_id
	@echo   model-capabilities read-only скаутинг reasoning: make model-capabilities ARGS="--provider deepseek"
	@echo   agent-toolkit-check lint/ty/pytest самого devtools/agent
	@echo   agent-mcp          stdio MCP-сервер dev-toolkit (для клиента, не для человека)
	@echo   agent-ui-status    preflight UI и активная браузерная сессия
	@echo   agent-ui-release   снять свой lock браузерной сессии
	@echo   sync-status        состояние источника Sisyphus относительно sync_state
	@echo   sync-plan          план переноса: файлы, кластеры, исключения, блокеры
	@echo   sync-snapshot      read-only снимки refs и diff вне репозитория
	@echo   sync-briefs        брифы worker/reviewer/кластеров вне репозитория
	@echo   sync-verify        проверка дерева, diff-check, лексики и гейтов
	@echo   sync-record        обновить sync_state после зелёных гейтов и push
	@echo   sync-mirror        перенести коммиты в push-зеркало и запушить
	@echo   sync-domain-trace  quality-скан предметной лексики и мёртвых UI-токенов
	@echo   sync-db-check      сверка SQL источника с каталогом и схемой платформы
	@echo   sync-late-commits  новые коммиты в ветках источника (watch_branches); --check для финала
	@echo   sync-gates         план затронутых гейтов по изменённым путям
	@echo   down               stop containers
	@echo   build              собрать прикладные образы prod-like (migrate, ui, worker, memory-worker)
	@echo   stand              собрать и поднять весь стек в Docker (s3, phoenix, postgres, UI, workers) на https://localhost:8443
	@echo   stand-build        алиас build: собрать образы prod-like без запуска стенда
	@echo   stand-down         остановить prod-like стенд (volumes сохраняются)
	@echo   stand-logs         логи prod-like стенда
	@echo   stand-status       статус контейнеров prod-like
	@echo   phoenix-up         start Arize Phoenix collector and UI on :6006
	@echo   phoenix-down       stop Phoenix collector
	@echo   phoenix-logs       follow Phoenix logs
	@echo   sandbox-up         собрать образ sandbox и проверить провайдер (нужен SANDBOX_ENABLED=true для включения)
	@echo   sandbox-prune      удалить управляемые sandbox-контейнеры/volume-ы (деструктивно)
	@echo   bench-pull         стянуть GAIA2/PinchBench/tau2 в .bench (Hermes Bench остаётся blocked)
	@echo   bench-report       пересобрать .bench/reports: statistics.json, report.md, index.html
	@echo   bench-ui           алиас bench-report: локальный статический dev-UI .bench/reports/index.html
	@echo   bench-phoenix-sync отправить импортированные прогоны в Phoenix (OTLP, явно)
	@echo   bench-dev-ui       отдельный Reflex dev-UI бенчмарков (:8914, Phoenix datasets, запуск, чат, HTML)
	@echo   bench-phoenix-datasets перегрузить .bench/datasets в Phoenix datasets
	@echo   bench-phoenix-experiments пересобрать Phoenix experiments из локальных прогонов
	@echo   bench-phoenix-import datasets + experiments из локальной папки в Phoenix
	@echo   logs               follow compose logs
	@echo   clean              compose down -v

up: env
	$(UV) run python -m scripts.dev.dev_stack

# Собрать все прикладные образы prod-like контура (migrate, ui, worker,
# memory-worker) из текущего дерева без запуска инфраструктуры.
build: env-prod
	$(STAND_COMPOSE) build
	@echo build: sisyphus-migrate:prodlike sisyphus-ui:prodlike sisyphus-worker:prodlike sisyphus-memory-worker:prodlike

# Полный стек в Docker: образы приложения собираются из текущего дерева.
# Ollama должен быть доступен хосту (host.docker.internal:11434).
stand: env-prod
	$(STAND_COMPOSE) up -d --build --scale run-worker-2=$(STAND_WORKERS)
	@echo Stand: https://localhost:8443 (self-signed TLS); статус: make stand-status

stand-build: build

stand-down:
	$(STAND_COMPOSE) down

stand-logs:
	$(STAND_COMPOSE) logs -f --tail=100

stand-status:
	$(STAND_COMPOSE) ps

# Личный local-профиль: создаётся один раз, дальше правится руками.
env:
	@$(ENV_LOCAL_COPY)
	@echo env: $(ENV_LOCAL) (профиль local; APP_ENV задаёт процесс, не файл)

# Prod-раскладка в git: цель проверяет наличие, а не подменяет файл
# dev-шаблоном — иначе .env.prod получил бы local-значения (cookie secure=0,
# DSN dev-БД). Секреты приходят окружением стенда, не файлом.
env-prod:
	@$(ENV_PROD_CHECK)
	@echo env-prod: $(ENV_PROD) — несекретная раскладка; DSN, ключи и CA задаёт стенд

deps:
	$(UV) sync --locked

db-up: env
	$(COMPOSE) up -d --wait db

db-verify:
	$(DB_MGR) verify-sql

db-init: db-up
	$(DB_MGR) init

db-migrate: db-up
	$(DB_MGR) migrate

db-cron: db-up
	$(DB_MGR) cron

db-setup: db-up
	$(DB_MGR) setup

db-cleanup: db-up
	$(DB_MGR) cleanup

db-status: db-up
	$(DB_MGR) status

db-reset: env
	$(COMPOSE) down -v
	$(MAKE) db-setup

db-release:
	$(UV) run python scripts/db/db_release.py

db-backup:
	$(SH) scripts/db/db_backup.sh

db-backup-prune:
	$(SH) scripts/db/db_backup_prune.sh

db-restore:
	$(SH) scripts/db/db_restore.sh "$(FILE)"

db-restore-drill:
	$(UV) run python scripts/db/restore_drill.py

db-checkpoint-metrics:
	$(UV) run python scripts/ops/checkpoint_metrics.py

db-health:
	$(UV) run python scripts/ops/durability_probe.py

worker:
	$(UV) run python -m src.bootstrap.entrypoints.worker

task-worker:
	$(UV) run python -m src.bootstrap.entrypoints.task_worker

memory-worker:
	$(UV) run python -m src.bootstrap.entrypoints.memory_worker

reflex-compile:
	$(UV) run reflex compile

# `reflex-compile` делает только Python-компиляцию страниц/состояний, а
# `ui-build` собирает Vite-бандл (`--build-only`) и пишет manifest свежести;
# `make up`/E2E переиспользуют свежую сборку и пересобирают только устаревшую.
ui-build:
	$(UV) run python -m src.ui_reflex.run --build-only

reflex-run:
	$(UV) run python -m src.ui_reflex.run

# LAN: 0.0.0.0 + LAN-origin в CORS + Secure-cookie off. Только dev-стенд;
# периметр держит firewall, адрес печатается в консоль.
lan-run:
	$(UV) run python scripts/dev/lan_run.py

dev: env deps db-setup reflex-run

lint:
	$(UV) run ruff check .

fmt:
	$(UV) run ruff format .

typecheck:
	$(UV) run ty check src tests scripts devtools/audit devtools/sync

# DB-gate: явная тестовая база. Без переменной — понятная инструкция, а не
# трейсбек pytest; fallback на dev-DSN запрещён.
check-db: db-setup
	$(UV) run python scripts/ops/check_test_dsn.py
	$(UV) run pytest tests/integration -q --require-db

test:
	$(UV) run pytest

# TARGET=nodeid или "-k выражение" — точечный прогон E2E без browser-unit.
# Целевая БД задаётся изолированно через `SISYPHUS_E2E_DATABASE_URL` или
# `SISYPHUS_E2E_ADMIN_URL` (runner создаёт временную sisyphus_e2e_* с release);
# fallback на dev-БД запрещён. Готовый `.web/build/client` переиспользуется
# через manifest `--prebuilt`; SISYPHUS_E2E_REBUILD=1 форсирует пересборку.
ifeq ($(strip $(TARGET)),)
test-ui:
	$(UV) run python -m scripts.dev.e2e_runner
	$(UV) run pytest tests/unit -m browser --require-ui
else
test-ui:
	$(UV) run python -m scripts.dev.e2e_runner --target "$(TARGET)"
endif

playwright-install:
	$(UV) run playwright install chromium

check-fast:
	$(SH) scripts/quality/pre_commit.sh

hooks-install:
	$(UV) run python scripts/quality/install_hooks.py

hooks-check:
	$(UV) run python scripts/quality/install_hooks.py --check

# Быстрый гейт: статика, unit и contract без PostgreSQL и браузера.
# Полный контур перед пушем — `make check-all`.
check: lint typecheck
	$(UV) run ruff format --check .
	$(UV) run python scripts/quality/semantic_noise.py
	$(UV) run python scripts/quality/domain_trace.py --check
	$(UV) run python scripts/quality/observability_lint.py
	$(MAKE) policy-check
	$(MAKE) coverage

check-all:
	$(MAKE) check
	$(MAKE) check-db
	$(MAKE) test-ui

# Политика подавлений PLC0415/S608 исполняется гейтом, а не только тестом:
# иначе новый `noqa` без причины проходит `make check` незамеченным.
policy-check:
	$(UV) run python scripts/quality/ruff_policy.py
	$(UV) run python scripts/quality/module_size.py --check

# Быстрый контур без внешних сервисов: Chromium-тесты помечены `browser` и
# измеряются только в `coverage-db`/`test-ui`, а не пропускаются здесь молча.
coverage:
	$(UV) run pytest tests/unit tests/contract -m "not browser" --cov=src --cov-report=term:skip-covered --cov-report=json:coverage.json --cov-fail-under=75
	$(UV) run python scripts/quality/coverage_floors.py coverage.json

# Полный контур покрытия с persistence: unit+contract без БД не измеряют
# PostgreSQL-адаптеры. Запускается только на явной тестовой БД (`--require-db`),
# поэтому skip в integration здесь запрещён.
coverage-db:
	$(UV) run pytest tests/unit tests/contract tests/integration -m "not browser" --require-db --cov=src --cov-branch --cov-report=term:skip-covered --cov-report=xml:coverage.xml --cov-report=json:coverage.json --cov-fail-under=75
	$(UV) run python scripts/quality/coverage_floors.py coverage.json

audit:
	$(UV) run python -m devtools.audit run

audit-deps:
	$(UV) run python -m devtools.audit deps

audit-deps-all:
	$(UV) run python -m devtools.audit deps-all

audit-osv:
	$(UV) run python -m devtools.audit osv

audit-sbom:
	$(UV) run python -m devtools.audit sbom

audit-perf:
	$(UV) run python -m devtools.audit perf

phase4-triggers:
	$(UV) run python scripts/ops/phase4_triggers.py

audit-mutation:
	$(UV) run python -m devtools.audit mutation

audit-list:
	$(UV) run python -m devtools.audit list

audit-clean:
	$(UV) run python -m devtools.audit clean

# Алиасы прежних имён: не ломают документацию и привычные команды.
audit-all: audit-deps-all
perf: audit-perf
mutation: audit-mutation
sbom: audit-sbom

agent-doctor:
	$(UV) run --project devtools/agent --frozen python -m sisyphus_devtools doctor

agent-check:
	$(UV) run --project devtools/agent --frozen python -m sisyphus_devtools check --scope fast

agent-diagnose:
	$(UV) run --project devtools/agent --frozen python -m sisyphus_devtools run diagnose --run-id "$(RUN_ID)"

model-capabilities:
	$(UV) run python -m scripts.ops.model_capabilities $(ARGS)

agent-toolkit-check:
	$(UV) run --directory devtools/agent --frozen ruff check .
	$(UV) run --directory devtools/agent --frozen ruff format --check .
	$(UV) run --directory devtools/agent --frozen ty check src tests
	$(UV) run --directory devtools/agent --frozen pytest

agent-mcp:
	$(UV) run --project devtools/agent --frozen python -m sisyphus_devtools mcp

agent-ui-status:
	$(UV) run --project devtools/agent --frozen python -m sisyphus_devtools ui status

agent-ui-release:
	$(UV) run --project devtools/agent --frozen python -m sisyphus_devtools ui release

sync-status:
	$(UV) run python -m devtools.sync status $(ARGS)

sync-plan:
	$(UV) run python -m devtools.sync plan $(ARGS)

sync-snapshot:
	$(UV) run python -m devtools.sync snapshot --out "$(SYNC_OUT)" $(ARGS)

sync-briefs:
	$(UV) run python -m devtools.sync briefs --out "$(SYNC_BRIEFS)" $(ARGS)

sync-verify:
	$(UV) run python -m devtools.sync verify $(ARGS)

sync-record:
	$(UV) run python -m devtools.sync record $(ARGS)

sync-mirror:
	$(UV) run python -m devtools.sync mirror $(ARGS)

sync-domain-trace:
	$(UV) run python scripts/quality/domain_trace.py --check

sync-db-check:
	$(UV) run python -m devtools.sync db-check $(ARGS)

sync-late-commits:
	$(UV) run python -m devtools.sync late-commits $(ARGS)

sync-gates:
	$(UV) run python -m devtools.sync gates $(ARGS)

sandbox-up: env
	$(UV) run python -m scripts.dev.sandbox_ctl prepare

bench-pull:
	$(UV) run python -m devtools.bench pull

bench-report:
	$(UV) run python -m devtools.bench report

bench-ui: bench-report

bench-phoenix-sync:
	$(UV) run python -m devtools.bench phoenix-sync

bench-dev-ui:
	$(UV) run python scripts/dev/bench_dev_ui.py

bench-phoenix-datasets:
	$(UV) run python -m devtools.bench phoenix-datasets

bench-phoenix-experiments:
	$(UV) run python -m devtools.bench phoenix-experiments

bench-phoenix-import:
	$(UV) run python -m devtools.bench phoenix-import

sandbox-prune: env
	$(UV) run python -m scripts.dev.sandbox_ctl prune

down: env
	$(COMPOSE) --profile app down

phoenix-up: env
	$(COMPOSE) --profile observability up -d --wait phoenix
	@echo Phoenix UI: http://localhost:6006

phoenix-down: env
	$(COMPOSE) --profile observability stop phoenix

phoenix-logs: env
	$(COMPOSE) --profile observability logs -f --tail=100 phoenix

logs: env
	$(COMPOSE) logs -f --tail=100

clean: env
	$(COMPOSE) down

clean-volumes: env
	$(COMPOSE) down -v

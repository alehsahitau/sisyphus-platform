# syntax=docker/dockerfile:1

# Общий слой: Python 3.14.10 + uv, зависимости без dev-группы и без установки
# самого проекта (код запускается из /app через PYTHONPATH).
FROM python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS base

# uv/uvx копируются из отдельно закреплённого донора, а не из Python-образа:
# официальный `python:3.14.10` даёт нужный патч CPython, донор — проверенный uv 0.14.0.
COPY --from=ghcr.io/astral-sh/uv@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /usr/local/bin/

# Флаг окружения — граница запуска, а не настройка подсистемы: приходит
# build-arg'ом/ENV и перекрывается compose. Значение из `.env`-файла не
# учитывается. Дефолт `prod`: образ — артефакт развёртывания, поэтому
# `docker run` без явного окружения не должен выглядеть как dev-стенд.
ARG APP_ENV=prod
# Версия сборки: попадает в `service.version` спанов Phoenix и в JSON-логи.
ARG SISYPHUS_VERSION=dev

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON=/usr/local/bin/python \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONPATH=/app \
    APP_ENV=$APP_ENV \
    SISYPHUS_VERSION=$SISYPHUS_VERSION \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --no-build \
    && /app/.venv/bin/python -c "import sys, sysconfig; assert sys.version_info[:3] == (3, 14, 10), sys.version; assert not sysconfig.get_config_var('Py_GIL_DISABLED'), 'free-threaded build is not supported'" \
    && uv pip check --python /app/.venv/bin/python
COPY src ./src
COPY config ./config
# Readiness сравнивает ledger с последним файлом миграций сборки: каталог нужен
# и runtime-образам, а не только release-job. Остальные части db/ остаются в migrate.
COPY db/migrations ./db/migrations

RUN useradd --create-home --uid 10001 app \
    && chown app:app /app
USER app

# Браузерный слой: Chromium нужен worker'у — рендер публичных страниц для
# `fetch_public_document` при включённом `[browser].render_js`. `base` общий
# с migrate/memory-worker, поэтому браузер живёт здесь, а не в базовом слое:
# тем образам он не нужен.
FROM base AS browser

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
USER root
# `python:3.14-slim-bookworm` не содержит libatomic1, а bundled Node драйвера
# Playwright без него не запускается; `--with-deps` ставит зависимости Chromium,
# но не спасает от этой библиотеки на самом раннем шаге.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
RUN playwright install --with-deps chromium \
    && chown -R app:app /ms-playwright \
    && chmod -R 700 /ms-playwright
USER app

# Worker: исполнение durable-запусков и рендер страниц в браузере.
FROM browser AS worker

CMD ["python", "-m", "src.bootstrap.entrypoints.worker"]

# Memory-worker: extraction без Chromium и без frontend.
FROM base AS memory-worker

CMD ["python", "-m", "src.bootstrap.entrypoints.memory_worker"]

# Release-job: миграции + LangGraph setup под advisory lock. DDL выполняет
# только этот образ; UI/worker работают с auto_setup=false.
FROM base AS migrate

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
COPY --chown=app:app db ./db
COPY --chown=app:app scripts ./scripts
USER app

CMD ["python", "-m", "scripts.db.db_release"]

# UI: Redis не обязателен для одной реплики. Frontend компилируется на сборке,
# чтобы прогреть Bun и node_modules; prod-процесс всё равно пересобирает
# production bundle при старте, поэтому Node/Bun остаются в образе.
FROM base AS ui

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm unzip curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --chown=app:app assets ./assets
COPY --chown=app:app docs/user ./docs/user
COPY --chown=app:app rxconfig.py ./
# Канонический lock фронтенда: без него `reflex compile` берёт шаблон Reflex
# и обходит overrides из `reflex.lock/package.json`.
COPY --chown=app:app reflex.lock ./reflex.lock
# Компиляция под тем же пользователем: Bun ставится в его HOME.
USER app
RUN reflex compile

# Deployment-дефолт контейнера: backend должен слушать интерфейс, а не loopback.
# Внешний origin дополнительно задаётся SISYPHUS_CORS_ALLOWED_ORIGINS.
ENV SISYPHUS_BACKEND_HOST=0.0.0.0

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8913/healthz')" || exit 1

EXPOSE 8913
CMD ["python", "-m", "src.ui_reflex.run"]

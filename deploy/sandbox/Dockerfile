# Материализованный workspace для опционального sandbox-профиля.
# Python 3.14.10 даёт shell/coreutils и python3, необходимые BaseSandbox.
FROM python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        libatomic1 \
        nodejs \
        npm

# Data/document/browser packages for subagent-only toolsets. Preinstalled in the
# image because the sandbox runs with `--network none` and cannot install at call time.
RUN pip install --no-cache-dir --disable-pip-version-check \
    pandas==3.1.2 \
    numpy==2.5.5 \
    pyarrow==26.0.1 \
    openpyxl==3.1.5 \
    duckdb==2.0.1 \
    matplotlib==3.11.2 \
    pypdf==7.4.2 \
    PyYAML==6.0.5 \
    requests==2.34.2 \
    pytest==9.2.0 \
    playwright==1.66.1

RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && rm -rf /var/lib/apt/lists/* /root/.cache

RUN useradd --create-home --uid 1000 --shell /bin/bash sandbox \
    && mkdir -p /workspace \
    && chown -R sandbox:sandbox /workspace

WORKDIR /workspace
USER sandbox

ENV HOME=/workspace \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

CMD ["sleep", "infinity"]

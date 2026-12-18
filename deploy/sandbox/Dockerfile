# Материализованный workspace для опционального sandbox-профиля.
# Python 3.12 даёт shell/coreutils и python3, необходимые BaseSandbox.
FROM python:3.12-slim

RUN useradd --create-home --uid 1000 --shell /bin/bash sandbox \
    && mkdir -p /workspace \
    && chown -R sandbox:sandbox /workspace

WORKDIR /workspace
USER sandbox

ENV HOME=/workspace \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

CMD ["sleep", "infinity"]

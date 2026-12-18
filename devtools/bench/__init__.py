"""Локальный benchmark-контур Sisyphus: datasets, runs, отчёты и Phoenix OTLP-sink.

Пакет живёт вне `src/` как dev-tool: все артефакты пишутся в untracked-каталог
`.bench/` (или `--home`), в Git не коммитятся и не отправляются наружу. Phoenix
получает только явно запущенные OTLP-спаны через `phoenix-sync`; отчёты и
dev-UI остаются локальными файлами.
"""

from __future__ import annotations

__all__: list[str] = []

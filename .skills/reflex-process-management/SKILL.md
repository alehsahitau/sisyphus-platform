---
name: reflex-process-management
description: >
  Компиляция, запуск, перезапуск и диагностика Reflex-процесса Sisyphus Platform.
  Используй make.exe-цели (порт 8913, worker-режим); не убивай чужие процессы
  и не открывай новые окна терминала. Для UI-бага — debug-reflex, для
  окружения — reflex-setup-python-env.
metadata:
  version: "1.2.0"
  profile: "reflex"
---

# Reflex Process Management

## Окружение

- Репозиторий на NTFS, шелл агента — WSL, а `uv`/`make` установлены под
  Windows: работай через `uv.exe` и `make.exe`.
- Reflex-процесс запускается Windows-командой. WSL-инструменты (`lsof`,
  `kill`, `ss`) не видят Windows-PID и не доставляют им сигналы — не переноси
  Unix-процедуры остановки в этот стенд.
- Канон команд — корневой `AGENTS.md` (раздел «Команды»). Не вызывай
  `reflex run` напрямую: используй make-цели проекта.

## Компиляция

```sh
make.exe reflex-compile
```

Prod-сборка перед `make.exe test-ui`; ошибка компиляции — не приёмка
сценария. После изменения фронтенда компиляция обязательна до UI-гейта:
встроенная сборка E2E иногда падает на prerender, прогретая — стабильна.

## Запуск

- UI только принимает запуски: `make.exe reflex-run` → :8913.
- Исполняет запуски отдельный процесс `make.exe worker`; в worker-режиме UI
  без worker не исполняет run.
- Весь стек на хосте — `make.exe up` (postgres + phoenix + s3 + worker +
  memory-worker + UI, логи в `logs/`); prod-like стенд — `make.exe stand`
  → `https://localhost:8443`.
- Не открывай новые окна терминала: `CREATE_NEW_CONSOLE`, `start`,
  `cmd /c start`, `wt`, `Start-Process` без `-WindowStyle Hidden` запрещены.
  Фоновый процесс — без окна (`CREATE_NO_WINDOW`, лог в файл).

## Перезапуск

- Останавливай только **свой** процесс из этого же shell/фона: Ctrl+C в его
  терминале либо завершение своего PID.
- «Слушающий порт» — не разрешение на kill: занятый 8913 может быть чужой
  браузерной сессией или worker'ом. Это `blocked`, а не повод трогать чужой
  процесс.
- Статус и браузерный lock: `make.exe agent-ui-status` (MCP
  `sisyphus_ui_status`).
- Два UI-процесса на одном `.web` одновременно запрещены: они пересобирают
  фронтенд друг другу, и чужой запуск падает не по коду.

## Логи и ошибки

- `make.exe up` пишет логи в `logs/`; foreground `make.exe reflex-run` —
  в терминал.
- Ошибка UI: сначала `make.exe agent-ui-status`, затем skill `debug-reflex`
  (Playwright MCP на :8913, lock, seed-данные). Не запускай `test-ui`
  одновременно с браузерной MCP-сессией.
- Не меняй код ради того, чтобы «починить» процесс, пока не установлена
  причина: сначала статус, lock и лог.

## Остановка

Остановись и верни вопрос, если порт занят чужим процессом, нет
PostgreSQL/Chromium для проверки, или запуск не твой. Не убивай чужие
процессы ради собственного прогона.

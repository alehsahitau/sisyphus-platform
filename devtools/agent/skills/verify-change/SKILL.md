---
name: verify-change
description: Выбрать объём проверок по изменённым путям, запустить их через MCP или CLI и отчитаться тремя списками passed/failed/skipped с причинами. Использовать перед коммитом и в конце любой задачи, включая backend evidence.
metadata:
  version: "1.1.1"
  profile: "devtools"
---

# Verify change

## Выбор scope

| Изменённые пути | Scope |
|---|---|
| только `docs/**`, `*.md` | без запуска; проверить ссылки |
| `src/domain`, `src/application`, `src/agent_core` | `check` fast |
| `src/infrastructure`, `src/bootstrap` | fast + затронутые integration-тесты при живой БД |
| `src/ui_reflex/**` | fast + UI-приёмка |
| `devtools/agent/**` | `make.exe agent-toolkit-check` |
| `db/**`, `migrations` | `make.exe db-verify` + fast |

## Backend evidence

Этот контур — дайджест гейтов корневого `AGENTS.md` (разделы «Тесты» и
«Доказательная дисциплина тестирования»); при изменении гейтов синхронизируй.

| Риск | Контур |
|---|---|
| Бизнес-правило | unit |
| Import/layer boundary | contract |
| SQL, constraints, transaction | real PostgreSQL integration |
| Schema upgrade | `scripts/db/db_upgrade_smoke.py`, `make.exe check-db` |
| Race | independent connections + barrier |
| UI/backend journey | E2E с worker и PostgreSQL |
| Provider behavior | отдельный разрешённый live contour |

- Integration DSN — только явно разрешённый test DSN; dev/production fallback
  запрещён.
- `pytest tests/integration --require-db`: skip = fail; недоступная БД —
  `blocked`, а не `passed`.
- Для записи в БД — namespace прогона и cleanup только своих объектов.
- Для багфикса сначала failing regression test.
- Не заменяй concurrency последовательными вызовами.
- Coverage — только по измеренному артефакту с scope и commit.

## Порядок

1. `git.exe diff --ignore-space-at-eol --name-only` — игнорируй CRLF-шум.
2. Быстрый контур: MCP-инструмент `sisyphus_check` со `scope=fast`. Если нужны
   полные логи шагов и артефакты — `make.exe agent-check` (пишет
   `logs/devtools/check-*`).
3. UI: `sisyphus_check` со `scope=ui`. Без PostgreSQL/Chromium это `blocked`,
   не «зелено»; занятый порт 8913 или активная MCP-сессия тоже дают `blocked`.
4. Отчёт строго тремя списками: passed / failed / skipped, у skipped — причина
   (`нет БД`, `нет Chromium`, `чужая сессия`).
5. Независимое ревью саб-агентом; замечания устранить до финального ответа.

## Запреты

- Не выдавай пропущенный тест за пройденный.
- Не запускай UI-проверку параллельно с браузерной MCP-сессией.
- Не коммить чужие файлы и CRLF-шум: только конкретные пути.

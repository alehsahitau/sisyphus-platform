# Python 3.14.10: миграция runtime

**Базовый снимок:** `9ac6bd7` (2026-12-05). **Коммит миграции:** `5508457`.
**Цель:** CPython **3.14.10** с GIL.
**Статус:** runtime, Docker и CI переключены; `requires-python` пока остаётся
`>=3.12` — это осознанное окно dual-support до репетиции отката и canary.

## 1. Что изменено

- `.python-version` → `3.14.10`.
- `Dockerfile`: база `python:3.14.10-slim-bookworm` по digest
  `sha256:e60ad028…`; `uv`/`uvx` копируются из отдельно закреплённого
  `ghcr.io/astral-sh/uv@sha256:e5b65587…` (uv 0.9.30);
  `UV_PYTHON=/usr/local/bin/python`, `UV_PYTHON_DOWNLOADS=never`;
  `uv sync --locked --no-dev --no-install-project --no-build`; проверки
  `sys.version_info == (3, 14, 10)`, включённого GIL и `uv pip check`.
- `browser`-stage: добавлен `libatomic1` — без него bundled Node драйвера
  Playwright не стартует в slim-образе.
- CI: `gate`/`coverage` — матрица 3.12 + 3.14.10; `coverage-db`, `db-gate`,
  `restore-drill`, `browser-acceptance`, `schema`, `audit` — 3.14.10;
  `devtools-agent` остаётся на 3.12; `uv sync --locked` вместо `--frozen`.
- `devtools/agent/.python-version` = `3.12`: отдельный проект не наследует
  корневой pin.
- `make deps`, README, AGENTS и deployment приведены к `--locked` и 3.14.10.
- Зависимости **не менялись**: тот же `uv.lock` (217 пакетов) разрешился под
  3.14; все нативные пакеты взяты колёсами.

## 2. Доказательства установки

- Локально: Python 3.14.10, GIL (`Py_GIL_DISABLED=0`), `uv sync --locked`
  установил 214 пакетов, `uv pip check` — все совместимы.
- Импорт нативных пакетов: `av 18.1.1`, `ctranslate2 4.9.1`, `numpy 2.5.5`,
  `psycopg 3.3.9`, `pydantic_core 2.50.5`, `grpc`, `ormsgpack`, `watchfiles`,
  `lxml`, `PIL`, `tokenizers`, `faster_whisper`.
- Docker: собраны `base`, `browser`, `worker`, `memory-worker`, `migrate`, `ui`.
  В каждом — Python 3.14.10, GIL, `uv pip check` чист. `reflex compile` в UI
  прошёл. В worker проверены `av`-декодирование WAV и Chromium PDF/PNG.
- `av` установлен abi3-колесом; `ctranslate2` — cp314; системный `ffmpeg` не
  требуется.
- Ollama/Whisper: `faster-whisper` tiny на CPU загрузился и выполнил
  `transcribe` (тишина → 0 сегментов); это проверяет ctranslate2, но не
  реальную браузерную запись.

## 3. Функциональные гейты

| Контур | Результат |
|---|---|
| `make check` | **3276 passed, 2 skipped**, coverage **77.79%** |
| `coverage-db` (unit+contract+integration) | **3463 passed, 2 skipped**, coverage **83.21%** |
| `make test-ui` | **30 E2E + 4 Chromium**, exit 0 |
| `uv pip check` | 214 пакетов совместимы |
| `pip-audit` | уязвимостей нет |
| `make agent-toolkit-check` (3.12) | **97 passed** |
| JSON-схемы tool-моделей | **31 модель, 0 отличий** 3.12↔3.14 |
| Docker UI `reflex compile` | успешно |

Предупреждения 3.14 — deprecation `asyncio.WindowsSelectorEventLoopPolicy`,
`get_event_loop_policy`, `asyncio.iscoroutinefunction` (langsmith); до 3.16 они
работают, но это отдельный технический долг.

## 4. Производительность: A/B

Сравнение на одном коде, одном lock и одной изолированной БД; targeted-прогоны
`--repeats 7 --sessions 2`, чтобы убрать шум полного прогона.

| Сценарий | 3.12, median | 3.14, median | Δ |
|---|---:|---:|---:|
| `projection-chat-1k` | 9.83 ms | 10.62 ms | **+8.0%** |
| `resume-extract-txt+docx` | 28.75 ms | 31.02 ms | **+7.9%** |
| `pg-container-build` | 91.52 ms | 99.46 ms | **+8.7%** |
| `ui-cold-start` | 6665.80 ms | 6399.72 ms | **−4.0%** |
| `pg-turn-accept` | 506.57 ms | 536.96 ms | **+6.0%** |
| `pg-journal-write-200` | 10.10 ms | 10.60 ms | **+5.0%** |
| `pg-worker-single-40` | 1990.74 ms | 1996.94 ms | **+0.3%** |
| `pg-worker-concurrent-40` | 848.27 ms | 900.24 ms | **+6.1%** |
| `pg-snapshot-poll` | 1.93 ms | 1.94 ms | **+0.5%** |

Полные прогоны давали более широкий разброс (container до +90%), но targeted-
повторы его не подтвердили: это был шум/порядок сценариев, а не стабильный
эффект. Итог: **3.14 не даёт ускорения**; на CPU/import/parse-путях есть
умеренная регрессия 5–9%, UI cold start немного быстрее. Переход оправдан
веткой обычных исправлений вместо security-only 3.12, а не производительностью.

## 5. Что дало обновление

- Runtime и контейнеры на актуальном CPython 3.14.10 с GIL; 3.12 остаётся
  контрольной веткой в CI.
- Все нативные зависимости ставятся колёсами; source-build не понадобился.
- Схемы инструментов и поведение тестов не изменились.
- Ускорения нет; зафиксирована умеренная регрессия на части микробенчмарков.
- Устранён риск остаться на security-only 3.12 ради аудио-стека: `av 18.1.1`
  abi3-колесо работает на 3.14; блокер остаётся только для `av 19`/3.15.

## 5.1 Ruff, ty и модернизация под 3.14

- Ruff: включены только `RSE`, `ISC`, `PTH`, `G` (12 находок, все исправлены).
  Широкие `Q` (49k), `COM` (896), `EM` (990), `TRY003` (955), `FBT` (38) не
  включены: шум/конфликт с formatter. `target-version` пока `py312`: `py314`
  даёт только `UP043` (3.13+ typing, ломает 3.12) и `TC003` (рантайм-аннотация).
- `ty 1.2.0` добавлен в dev, core-срез (`domain/application/agent_core/
  infrastructure/bootstrap`) и baseline на **50 диагностик**; CI-job
  `ty` — non-blocking, mypy остаётся обязательным. Baseline — preview-формат,
  версия ty закреплена.
- 24 `@contextmanager`/`@asynccontextmanager` переведены с `Iterator`/
  `AsyncIterator` на `Generator[T, None, None]`/`AsyncGenerator[T, None]`;
  26 `ty` warnings `deprecated` исчезли.
- `asyncio`-политики удалены: entrypoints используют `run_compatible()` на
  `asyncio.Runner(loop_factory=SelectorEventLoop)` для Windows; deprecated
  `get/set_event_loop_policy` больше не вызываются.
- `from __future__ import annotations` (764/862 файлов) не удалялись: PEP 649
  меняет момент вычисления аннотаций, а Pydantic/Reflex используют
  интроспекцию. Это отдельный эксперимент после cutover, не массовая правка.
- Осталось в ty baseline: `invalid-argument-type` (23), `config_files`
  mutable-override (20), 4 return-type, 2 точечных; разбирать отдельными
  срезами, не подавлять.

## 6. Что не сделано и гейты до cutover

- **Cross-version checkpoint/resume и rollback** 3.12↔3.14 не проверены:
  нужен 3.12-образ текущего кода и staging-репетиция; это условие cutover.
- **Canary/production load** не проводились; perf — синтетический локальный.
- **3.15** отдельная CI-джоба не добавлена; `av 19`/`faster-whisper` не
  проверялись.
- `requires-python` не поднят, mypy/ruff остаются на 3.12, 3.12 в CI сохранён.
- Реальный браузерный голосовой сценарий (запись → STT) не прогнан; проверены
  decode и модель на CPU.
- GitHub Actions не запускались; локальные эквиваленты контуров пройдены.

## 7. Артефакты

- Логи: `logs/devtools/audit/python314/` (gitignored).
- Образы: `sisyphus-{base,browser,worker,memory-worker,migrate,ui}:py314`.
- Digest'ы: base `3139d805…`, browser `986eb8b6…`, worker `d2cb37fb…`,
  memory-worker `7d72f18e…`, migrate `dec810a2…`, ui `0238e9af…`.
- Для отката сохранить текущие 3.12-образы и их digest'ы; БД-миграций в этой
  волне не было.

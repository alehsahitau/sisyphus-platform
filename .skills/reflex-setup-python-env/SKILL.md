---
name: reflex-setup-python-env
description: >
  Диагностика Python-окружения Sisyphus Platform: проверка uv, .venv и lock,
  восстановление через `uv.exe sync --frozen`. Не создавай новый проект и не
  ставь пакеты вручную (`pip`/`uv add`): зависимости фиксирует `uv.lock`.
  Для обычной правки UI-компонента этот skill не нужен.
metadata:
  version: "1.2.0"
  profile: "reflex"
---

# Python Environment Setup (Sisyphus Platform)

## Проверка

1. Штатный способ получить окружение — `uv.exe sync --frozen`.
2. `uv.exe sync --frozen` падает — это устаревший или несогласованный
   lockfile, а не «нет пакета»: не обходи его ручной установкой.
3. Импорт падает — сначала `uv.exe sync --frozen`, затем проверь, что код
   запускается через `uv.exe run`, а не системным Python.
4. Менялся `pyproject.toml` — `uv.exe lock`, затем `uv.exe sync --frozen`.

## Запреты

- Не `pip install` и не `uv add` для «починки» среды: это меняет lock в обход
  гейта.
- Не создавай второй venv и не запускай `uv init`: у проекта уже есть
  `pyproject.toml` и `.venv`.
- Не правь зависимости ради локального удобства без согласованного изменения
  и обновления lock.

## Windows и WSL

- `uv`/`make` установлены под Windows — используй `uv.exe`/`make.exe`; голые
  `uv`/`make` в WSL не находятся.
- Env из WSL не всегда доходит до Windows-процесса: передавай через
  `cmd.exe /c "set VAR=...&& uv run ..."`.
- `.venv` создан Windows-инструментом; не запускай проект WSL-питоном — это
  другой интерпретатор и другие бинарники.

## Проверка результата

- `uv.exe run python -c "import reflex"` — импорт из окружения проекта.
- Полный контур — `make.exe check`; для UI дополнительно
  `make.exe reflex-compile`.

## Остановка

Если окружение не восстанавливается через sync --frozen, это вопрос к
lock-файлу и зависимостям, а не к skill: зафиксируй ошибку и верни её
пользователю.

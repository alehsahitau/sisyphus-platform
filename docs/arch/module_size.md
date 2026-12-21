# Политика размера модулей и паттерны распила монолитов

Порог — **1000 строк** на модуль `src/**/*.py`. Проверка живёт в
`scripts/quality/module_size.py`:

```
uv.exe run python scripts/quality/module_size.py --check
uv.exe run python scripts/quality/module_size.py --list
```

`--check` запускается в CI отдельным шагом `gate` и в `make policy-check`;
контрактный тест `tests/contract/test_module_size.py` проверяет текущее дерево
и наличие шага CI, unit-тесты `tests/unit/test_module_size.py` — синтетические
нарушения. Коды возврата: 0 — чисто, 1 — есть находки, 2 — неверный корень.

## Правила

- **M1 (новый монолит):** файл вне `MONOLITHS` длиннее 1000 строк — ошибка.
- **M1 (рост долга):** файл из `MONOLITHS` выше своего `ceiling` строк —
  ошибка; потолок можно только понижать, а не поднимать без отдельного
  решения.
- **M2 (закрытый долг):** файл из `MONOLITHS` стал ≤ 1000 строк — путь обязан
  быть удалён из `MONOLITHS` в том же изменении.
- **M3 (потерянный путь):** путь из `MONOLITHS` не найден — ошибка.
- **M4 (неизвестный паттерн):** у записи паттерн вне `PATTERNS` — ошибка.
- Новые модули распила тоже обязаны быть ≤ 1000 строк; публичные имена
  сохраняются фасадом (`__init__`, прежний модуль или реэкспорт), а не
  переносятся молча.
- После распила файл удаляется из `MONOLITHS`; закрытая запись не остаётся
  «на память». Актуальный список долга и рецепты печатает `--list`.

## Паттерны распила

| Паттерн | Когда | Инвариант разбиения |
|---|---|---|
| `component-sections` | UI-компоненты (`chat/components.py`, `workspace/components/{settings,shell}.py`) | Публичный фасад сохраняет импортируемые имена; секции по блокам экрана принимают state/данные параметрами, общие примитивы вынесены в общий модуль, разметка не дублируется. |
| `state-facade` | `rx.State` (`workspace/state.py`) | State хранит поля и точки входа; загрузчики, сбросы и доступ к substates вынесены в helper-mixin, а общие поля и ContextVar живут в одном месте. |
| `projection-reducer` | чистая проекция событий | Публичный `ChatView.apply` и поля остаются в редукторе; трекинг действий и форматирование строк — отдельные модули без импорта Reflex; общие константы — один модуль. |
| `repository-slices` | PostgreSQL-репозиторий | Класс-фасад наследует тематические mixin-модули (accept/read/queue/reconcile); SQL-константы у владельца; публичный импорт через пакет/`run_store_postgres` сохранён. |

Уже закрытые по этим паттернам примеры: `run_repository_postgres.py` разбит на
фасад и `run_repository_{accept,read,queue,reconcile}.py` (паттерн
`repository-slices`); `projection/chat.py` — на редуктор, `chat_common.py`,
`chat_activity.py` и `chat_format.py` (паттерн `projection-reducer`);
`chat/components.py` — на фасад и секции
`components_{messages,history,approvals,activity,panel,support}.py` (паттерн
`component-sections`); `workspace/components/settings.py` — на фасад и
`settings_{common,appearance,llm,tokens,data,docs,layout}.py`,
`workspace/components/shell.py` — на фасад и
`shell_{navigation,profile,chrome,pages}.py` (тот же `component-sections`);
`workspace/state.py` — на фасад и `state_helpers.py` с mixin загрузчиков и
доступа к substates (паттерн `state-facade`).

## Текущий долг

`MONOLITHS` пуст: модулей `src/**/*.py` длиннее 1000 строк нет. Новый файл
сверх порога сразу валит `--check`; при появлении долга запись добавляется с
потолком и паттерном, а после распила удаляется. Исторические ссылки на старый
`KNOWN_LARGE` продолжает поддерживать алиас `module_size.KNOWN_LARGE`; новые
проверки читают `MONOLITHS`.

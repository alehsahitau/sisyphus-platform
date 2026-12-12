# Проекции состояния LangGraph (`src/agent_core/state_projection.py`)

> Слой: `agent_core`. Зависимости: стандартная библиотека. Без Reflex и без UI-типов.

## Правило

Проекция нейтральна: `agent_core` не импортирует UI, а UI только рисует
результат. Поэтому разбор состояния живёт здесь, а не в UI-адаптере: он нужен и
durable-worker'у, и общему контракту событий, а тянуть `ui_reflex` из bootstrap
нельзя.

## Что здесь

| Символ | Роль |
|---|---|
| `TodoItem` | Нормализованный шаг плана: `content`, `status`, `for_id` |
| `normalize_todos(raw)` | Приводит `state['todos']` (dict/`TodoItem`/pydantic-модель) к кортежу `TodoItem`, отбрасывает пустые |
| `extract_todos_from_state(state)` | Достаёт `todos` из снимка `values` либо из `updates`-словаря узлов |
| `extract_latest_ai_text(state)` | Берёт последний текстовый `AIMessage` из **`values`-снимка** (для `updates` текста нет) |

## Инварианты

1. **Без сайд-эффектов и I/O**: чистые функции над снимком состояния.
2. **Не маппит в UI-типы**: отображение статусов живёт в `src/ui_reflex/projection/`.
3. **`write_todos` не аддитивен**: список перезаписывается целиком, поэтому
   дедупликация снимков выполняется на стороне потребителя
   (`_ProjectionAccumulator` в [адаптере рантайма](./src_infrastructure_agent_runtime.md)).
4. **Совместимость режимов ограничена своим назначением**: `todos` извлекаются и из `values`,
   и из `updates`; финальный текст — только из `values` (в `updates` верхнеуровневого `messages` нет).
   Поэтому `'values'` обязателен в режимах стриминга (`RegistryRunExecutor` это проверяет).

## Потребители

- `src/infrastructure/agent_runtime/projection.py` → события `todos.updated`, `message.final`;
- `src/ui_reflex/projection/chat.py` → панель плана (`todos`);
- тесты: `tests/unit/agent_core/test_state_projection.py`.

## Тесты

`tests/unit/agent_core/test_state_projection.py` покрывает
`normalize_todos`, `extract_todos_from_state`, `extract_latest_ai_text` и frozen
`TodoItem`; сквозной `todos.updated` проверяется в executor/UI-тестах.

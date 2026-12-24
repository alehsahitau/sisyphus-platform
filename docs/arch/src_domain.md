# src/domain — домен

> Слой без фреймворков: импорт LangChain/LangGraph/deepagents/psycopg/httpx/Reflex
> запрещён контрактным тестом. `domain` не знает про UI, БД и LLM.

```text
src/domain/
├── entities/       # User
├── value_objects/  # OnboardingStatus, DiffApprovalStatus
├── ports/          # UserRepositoryPort, ObjectStorePort (Protocol)
├── goal.py         # Goal: ограниченный делегированный результат и его артефакт
├── research_task.py # ResearchTask: фоновая задача 1:1 с durable-запуском
├── notification.py # Notification: ссылка на событие без текста и PII
├── llm_provider.py # пользовательский LLM-провайдер: endpoint, протокол, SSRF-политика
├── mcp.py          # UserMCPServer/UserMCPTool, риск и SSRF-валидация
├── net_policy.py   # запрещённые хосты и суффиксы для внешнего I/O
├── memory_workspace.py # пути памяти, manifest, MemoryAuthor/InboxStatus/CurationJobStatus
├── user_storage.py # ключи S3: users/<id>/{memory,inbox,skills,input,staging}/ и legacy documents/
├── model_brand.py  # бренд модели по идентификатору для UI (qwen/deepseek/openai/...)
└── exceptions/     # доменные ошибки (без текстов для UI)
```

## Инварианты

- **Сетевой запрет — один.** `net_policy.py` держит список loopback/metadata и
  внутренних зон для провайдера, MCP и SSRF-гарда; имя нормализуется внутри
  проверки, поэтому `LocalHost.` не обходит запрет. Проверка IP остаётся у
  потребителя: у провайдера и MCP разные правила reserved/global.
- **Онбординг — конечный автомат** (`OnboardingStatus`): запрещённые переходы
  невыразимы.
- **Решение по предложению — закрытый набор** (`DiffApprovalStatus`):
  `Literal`/валидируемые значения.
- **Закрытые наборы:** роль пользователя (`user`/`admin`) — `Literal`/
  валидируемое значение; `User.role` дополнительно проверяется в
  `__post_init__`.
- **Пути памяти — домен.** `normalize_memory_path` допускает только
  относительные POSIX-пути `.md` без `..`, скрытых имён и служебных корней
  (`skills`/`product`/`input`/`inbox`/`staging`); лимиты — 512 символов пути и
  128 сегмента. Manifest ревизии хранит только путь, размер и sha256, без текста.
- **Ключи S3 — один владелец.** `user_storage.py` строит префиксы `users/<id>/`
  для memory, inbox, skills, input и staging, поэтому удаление аккаунта
  очищает весь префикс, а `forget_all` — только memory/inbox/staging.
- **Бренд модели** выводится из идентификатора модели (`infer_model_brand`),
  неизвестное имя даёт пустой бренд и нейтральный знак в UI.
- **Порты — `Protocol`:** домен не импортирует адаптеры; `tests/contract`
  проверяет `@runtime_checkable` и нулевые внешние импорты.

## Границы

Домен не содержит локализованных текстов ошибок интерфейса и не решает,
показывать ли ошибку: это делают `application` (типизированные коды
`ApplicationError`) и UI (каталог i18n). Доменные исключения превращаются в
`ApplicationError` на границе use case.

Детерминированные пользовательские объяснения и проекции данных принадлежат
домену по факту контракта и не подменяются UI: если сущность отдаёт готовое
текстовое/markdown- или JSON-представление, UI показывает его как данные
ассистента и не переводит через i18n. Локализация касается только
интерфейсных подписей, подсказок и сообщений об ошибках.

## Тесты

`tests/unit/domain/`,
`tests/contract/test_clean_architecture_contracts.py`.

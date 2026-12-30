# screening — вероятностный pre-filter вызовов инструментов

Слой оценивает вызов инструмента дешёвой моделью (System-1) до дорогого пути:
полный вызов модели с инструментом, внешний I/O или ожидание подтверждения.
Решение вероятностное, поэтому слой **не заменяет** ACL, HITL и retry: он лишь
снимает вызов раньше проверок либо оставляет путь без изменений.

Статус: слой выключен в поставке. Реализованы конфигурация и инварианты (шаги
1–2), application-контракт с валидацией ответа и воздержанием (шаг 3),
middleware ядра (шаг 4) и wiring в composition root с kill switch (шаг 5).
Сравнение `shadow`-решений с фактическими на реальном трафике (шаг 6) отложено
до появления typesafe-endpoint.

## Границы

- **Screening никогда не выдаёт approval.** Подтверждение остаётся за
  `interrupt()`/`HumanInTheLoopMiddleware`; положительная оценка не делает
  side-effecting инструмент доступным в обход HITL.
- **Screening не отменяет ACL и ownership.** Отказ по правам проверяется до и
  независимо от оценки; вероятность не участвует в решении о доступе.
- **Screening не подменяет retry и terminal-ошибки.** Транзиентный сбой
  инструмента по-прежнему решает `ToolErrorMiddleware`/`ToolRetryMiddleware`.
- **Наблюдаемые инструменты не пересекаются с side-effect и `interrupt_on`.**
  Инструмент с внешним побочным эффектом или обязательным подтверждением не
  попадает в набор screening: вероятностный отказ там менял бы продуктовый
  сценарий, а не экономил вызов.

## Ключевые решения

- **Порты на двух границах, адаптер в infrastructure.** `ToolScreeningPort`
  живёт в `agent_core` (middleware ядра не знает моделей и HTTP),
  `ScreeningModelPort` и `ScreeningObserverPort` — в `application`
  (прикладной сценарий не знает LangChain), их соединяет адаптер в
  `infrastructure`. Так ядро остаётся свободным от продуктовых имён и
  сетевого клиента.
  - `ToolScreeningPort.assess_tool(ToolScreeningRequest) -> ToolScreeningOutcome`
    получает только структурные признаки: `run_id`, `agent_id`, `tool_name`,
    `tool_call_id`, отсортированные `arg_keys` и `args_digest` (sha256, 16 hex).
    Значения аргументов в порт не попадают.
  - `ScreeningModelPort.evaluate(DecisionRequest, *, deadline_s) -> DecisionResult`
    возвращает распределения по вопросам; `ScreeningObserverPort.record(event)`
    принимает структурное событие (`screening_decision`, `screening_timeout`,
    `screening_unavailable`, `screening_invalid_response`) без аргументов вызова.
  - Ответ модели валидируется против спецификации вопроса: ключи распределения
    совпадают точно, значения конечны и лежат в `[0, 1]`, Choice суммируется в 1
    с допуском `1e-3`; превышение `max_questions`/`max_context_chars` — это
    `ABSTAIN(limits)`, а не молчаливая обрезка.
  - Решение: порог применяется только в `enforce`; в `shadow` middleware получает
    `PASS`, а `would_block` уходит в наблюдаемость. `abstain` в middleware
    означает baseline-исполнение вызова, сбой порта — `fail-open` с ERROR-логом.
- **Отказ — до вызова инструмента.** Снятый вызов возвращает агенту структурный
  результат «не выполнено», а не исключение: модель должна увидеть отказ и
  перестроить план, а не потерять ход.
- **Флаг и семантика переключения.** `SCREENING_ENABLED` выключен по умолчанию.
  Включение (`off → on`) применяется после рестарта процесса: стек middleware
  собирается на старте вместе с графом. Выключение (`on → off`) должно быть
  kill switch: слой снимает ограничения без рестарта, потому что оператор
  выключает его именно тогда, когда оценка мешает сценарию.
- **Режимы.** `shadow` только считает решение и пишет его в наблюдаемость;
  `enforce` снял бы вызовы. В v1 доступен только `shadow`, `enforce` отвергается
  инвариантом конфига: без калибровки на реальном трафике вероятностная оценка
  стала бы ограничением функциональности.
- **Egress `content_mode`.** `structural` передаёт только имена инструментов и
  схему аргументов, `text` — ещё и текст аргументов. Второй режим требует
  `backend='typesafe'`: текст пользовательских данных уходит только на
  собственный endpoint с TLS (loopback — исключение для стенда).
- **Бэкенды.** `fake` — детерминированные оценки без сети (тесты и стенд),
  `typesafe` — внешний endpoint с типизированным ответом. Для `fake` адрес не
  проверяется: пустой `base_url` при выключенном слое не должен ронять старт.

## Конфигурация

`ScreeningConfig` (`src/infrastructure/config/screening.py`, префикс
`SCREENING_`, файла `config/screening.toml` нет намеренно) — выключена по
умолчанию:

| Поле | Смысл |
|---|---|
| `enabled` | мастер-флаг слоя; включённая задача без него — ошибка инварианта конфигурации |
| `mode` | `shadow` (только наблюдение) или `enforce` (в v1 отвергается) |
| `backend` | `fake` или `typesafe` |
| `base_url`, `api_key` | адрес и ключ typesafe-endpoint; ключ — только env/секрет-стор |
| `timeout_ms`, `max_calls_per_run`, `sample_rate` | пределы стоимости: таймаут вызова, число оценок на запуск, доля оцениваемых вызовов |
| `content_mode`, `max_context_chars`, `max_questions` | объём данных в запросе: структура или текст, длина контекста, число уточняющих вопросов |
| `policy_version` | версия политики оценки в наблюдаемости |
| `tasks` | вложенные секции по идентификатору задачи: `enabled`, `accept_threshold`, `calibration_id` |

Задачи адресуются через env вложенной секцией
(`SCREENING_TASKS__<TASK>__ENABLED=true`, порог —
`SCREENING_TASKS__<TASK>__ACCEPT_THRESHOLD`). `calibration_id` называет
калибровку, на которой посчитан порог: без него значение нельзя сопоставить с
новой выборкой. Ключи вложенной секции нормализуются в нижний регистр; состав
задач и наблюдаемые инструменты задаёт composition root
(`src/bootstrap/factories/screening.py`), а не конфиг стенда. Встроенных задач
у слоя сейчас нет: проверка действий до HITL вынесена в generic
`PreActionReviewPolicy`/`PreActionReviewMiddleware`, а синхронное
делегирование удалено; неизвестный ключ конфига деградирует слой по разделу
«Деградация».

## Wiring

- **Гейт до единственной привязки.** `build_agent_stack`
  (`src/bootstrap/factories/agent_stack.py`) загружает `ScreeningConfig.load()`,
  собирает слой через `build_screening` и передаёт binding в тот же
  `MiddlewareDependencies`, что и очередь steering. Вторая привязка не делается:
  иначе поколение кэша графов выросло бы дважды, а часть handle'ов осталась бы
  со старым middleware-стеком.
- **Kill switch.** `ScreeningRuntimePolicy` живёт в контейнере как
  `screening_runtime` и не мутирует конфиг. Переход `on → off` мгновенный:
  `screening_runtime.kill(reason)` переводит все последующие решения в baseline
  без инференции. Переход `off → on` требует рестарта процесса: middleware-стек
  и binding фиксируются при компиляции графа. Включённая задача проверяется
  фабрикой: наблюдаемый инструмент не может входить в
  `side-effect ∪ interrupt_on` зарегистрированных спек, а неизвестный ключ
  задачи отвергается; ошибка конфигурации на старте деградирует по разделу
  «Деградация», а не роняет приложение.
- **Backend.** В v1 собран только `fake`: `backend=typesafe` отвергается
  фабрикой на старте, слой при этом выключается (раздел «Деградация»), пока нет
  адаптера и калибровки (шаг 6).
- **Снимок на запуск.** Шлюз пиннит `(run_id, policy_version)` в LRU и считает
  бюджет `max_calls_per_run`, дедуп `(run_id, tool_call_id)` и детерминированный
  сэмплинг `sha256(run_id:tool_call_id)`. Повторный/resume-вызов не делает вторую
  инференцию. `run_id=None` вне графа не роняет оценку.

## Деградация

- **Старт: ошибка конфигурации не роняет приложение.** `build_agent_stack`
  оборачивает `ScreeningConfig.load()` и `build_screening(...)`. `ValidationError`
  и операционная ошибка сборки (`ScreeningConfigurationError`, например
  неизвестный ключ задачи или недоступный backend) дают `WARNING` с событием
  `screening_disabled_misconfigured`; пересечение наблюдаемых инструментов с
  `side-effect ∪ interrupt_on` (`ScreeningSafetyConflict`) — `ERROR` с событием
  `screening_disabled_safety_conflict`. В обоих случаях слой выключается
  (`screening=None`, middleware не добавляется), а безопасная причина пишется в
  `extra['reason']` без PII и секретов. Контракт конфигурации при этом не
  ослаблен: `ScreeningConfig.check_invariants` и `build_screening` по-прежнему
  отвергают такую конфигурацию, деградация происходит только на границе
  composition root.
- **Runtime: сбой слоя — baseline.** Сбой порта в middleware
  (`screening_adapter_error`) и таймаут или недоступность модели в шлюзе дают
  `PASS` и событие наблюдаемости; `kill` переводит последующие решения в
  baseline без инференции.
- **UI-пользователь деградации не видит.** У слоя нет UI-поверхности и он не
  создаёт событий `EventEnvelope`: при отказе на старте чат и остальные сценарии
  работают как с выключенным слоем.

## Наблюдаемость

- События `screening_decision`, `screening_timeout`, `screening_unavailable`,
  `screening_invalid_response` пишет application-сервис; `screening_killed` и
  `screening_budget_exhausted` — шлюз. События не содержат аргументов вызова.
- Уровни: решение — `DEBUG`; таймаут, недоступность, kill и исчерпание бюджета —
  `WARNING` (kill и бюджет — по одному разу); невалидный ответ — `ERROR`.
- Дочерний спан `screening.evaluate` использует глобальный OTel-провайдер и
  безопасен без коллектора. Allowlist атрибутов: `task_id`, `policy_version`,
  `calibration_id`, `mode`, `backend`, `verdict`, `would_block`,
  `abstain_reason`, `latency_ms`, `sampled`, `tool.name`, `agent.name`; текста
  аргументов и пользовательских данных в спане нет.

## Фазы

| Шаг | Состояние | Содержание |
|---|---|---|
| 1 | сделано | middleware-deps доходят до per-user графов, кэш связан с поколением привязки |
| 2 | сделано | `ScreeningConfig` с инвариантами, выключенный по умолчанию |
| 3 | сделано | application-контракт, валидация ответа, сервис с воздержанием |
| 4 | сделано | `ToolScreeningMiddleware` и слот в сборщике middleware |
| 5 | сделано | адаптер в infrastructure, wiring в composition root, kill switch |
| 6 | отложено | `shadow` PoC на реальном трафике — до появления typesafe-endpoint и калибровки |

Unit-контур покрывает шлюз, наблюдаемость, fake-модель и wiring (флаг, граница
HITL, parity, kill на прогретом графе, per-user binding). SQL и UI слой не
меняет: `check-db` и `test-ui` к шагу неприменимы; E2E-сценарий с включённым
слоем не заявляется, пока нет typesafe-бэкенда.

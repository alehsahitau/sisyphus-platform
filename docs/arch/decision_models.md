# Decision models: маршрутизация модели и auto-mode allowlist

> Слой `decision_models` — типизированная оценка состояния через
> `TypeSafeClassifier`, `OpenAIClassifier` или `GoogleGenAIClassifier`. Он
> выключен по умолчанию и подключается фича-флагом, не меняя полномочия
> инструментов и HITL.

## Потребители

- `DecisionModelRouterMiddleware` (наследник LangChain
  `ModelRouterMiddleware`) выбирает модель маршрута до первого вызова модели.
  Сбой классификатора — **fail-open**: маршрут очищается, запрос идёт в
  основную модель, причина пишется `WARNING` без payload.
- `DecisionModelAutoModeMiddleware` (наследник `AutoModeMiddleware`) проверяет
  вызовы инструментов из allowlist. Сбой, таймаут, отказ или отсутствие ответа —
  **fail-closed**: инструмент не исполняется, агент получает
  `ToolMessage(status='error')` с `error_code=decision_model_unavailable`.
  Синхронный путь при активной политике тоже fail-closed. Allowlist строится
  composition root'ом только из read-only инструментов `TOOL_CRITICALITY`;
  `interrupt_on` и `side_effect_tools` исключаются. Auto mode блокирует вызов,
  но не является approval и не обходит HITL.

## Backend'ы и локальный Jev

`DECISION_MODELS_BACKEND`:

- `typesafe` — `TypeSafeClassifier`; модель по умолчанию `jev-latest`.
  Локальный Jev из llama.cpp подключается через `base_url=http://127.0.0.1:<port>`
  (loopback HTTP разрешён; SDK получает placeholder-ключ `local`, если ключ не
  задан). Внешний endpoint требует HTTPS и `DECISION_MODELS_API_KEY`.
- `openai` — `OpenAIClassifier` (`/decisions`), требует `model` и ключ; `base_url`
  необязателен (совместимый шлюз).
- `google` — `GoogleGenAIClassifier`, требует `model` и ключ; `base_url`
  необязателен (например, каталог/шлюз OpenCode).

Пакеты интеграций импортируются лениво в выбранной ветке. Конфигурация без
ключа/модели/валидных маршрутов выключает слой с `WARNING`
(`decision_models_disabled_misconfigured`) и не роняет старт процесса.

## Флаги, политика и бюджет

Файла `config/decision_models.toml` нет: все значения — дефолты
`DecisionModelsConfig`, стенд задаёт их через `DECISION_MODELS_*`:

- `DECISION_MODELS_ENABLED` — мастер-флаг (по умолчанию `false`);
- `DECISION_MODELS_ROUTER_ENABLED`, `DECISION_MODELS_AUTO_MODE_ENABLED` —
  подфлаги, требуют мастер-флага; маршруты задаются
  `DECISION_MODELS_ROUTES__<ID>__PROVIDER|MODEL|CRITERIA`;
- `DECISION_MODELS_TIMEOUT_MS`, `DECISION_MODELS_MAX_CALLS_PER_RUN` —
  таймаут одного вызова и bounded LRU-бюджет по `run_id`;
- `DECISION_MODELS_MODEL`, `DECISION_MODELS_BASE_URL`,
  `DECISION_MODELS_API_KEY`.

`DecisionModelRuntime` проверяет политику до и после вызова классификатора,
применяет таймаут через `asyncio.timeout` и возвращает структурный
`DecisionModelCallResult` (`ok/disabled/killed/budget_exhausted/timeout/refused/error`).
`DecisionModelRuntimePolicy` — односторонний kill switch; политика доступна в
`AppContainer.decision_models_runtime` (`kill(reason)`, `set_enabled`). Логи
содержат `code`, `backend`, `run_id`, `duration_ms`, `error_type`, но не текст
сообщений, пользовательских текстов и аргументы инструментов.

## Composition root и состояние графа

`src/bootstrap/factories/decision_models.py::build_decision_models()` собирает
bundle; `build_agent_stack` передаёт собранные middleware в
`MiddlewareDependencies.extra_middleware` (в effective-стеке они идут в блоке
custom-middleware после `AgentToolPolicy` и до profile/tail). Маршрутные модели
строятся из профилей `LLMConfig`; ошибка одного маршрута пропускает его с
`WARNING`, не роняя сборку.

`DecisionModelRouterMiddleware` хранит `model_route` в состоянии как обычный
JSON-словарь (`type`, `choice`, `probabilities`, `confidence`), а не как
Pydantic `ChoiceAnswer`: checkpoint `JsonPlusSerializer` пишет и читает
состояние без предупреждения о незарегистрированном msgpack-типе. Если
политика неактивна или классификатор недоступен, прежний маршрут очищается.

## Проверки

- `tests/unit/infrastructure/test_decision_models_config.py` — флаги, инварианты,
  секреты и env;
- `test_decision_models_classifier.py` — выбор backend, параметры локального
  Jev/OpenAI/Google, безопасные ошибки;
- `test_decision_models_runtime.py` — kill switch, бюджет, таймаут, отказ;
- `tests/unit/agent_core/test_decision_models_middleware.py` — router fail-open,
  auto-mode fail-closed/allowlist, реальный граф `create_agent` и JSON-состояние
  checkpoint;
- `tests/unit/bootstrap/test_decision_models_factory.py` — безопасный старт и
  сборка middleware.

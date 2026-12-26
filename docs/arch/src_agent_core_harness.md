# src/agent_core/harness — `HarnessProfile` под семейства LLM

Задача слоя — адаптировать рантайм `deepagents.create_deep_agent()` под
протокол конкретного семейства моделей. Это третий уровень конфигурации:
`AgentSpec` (продуктовый режим) → `ProviderProfile` (подключение LLM) →
`HarnessProfile` (поведение рантайма).

```text
harness/
├── settings.py   # HarnessConfig (env_prefix='HARNESS_', config/harness.toml)
├── profiles.py   # ModelFamily -> HarnessProfile, регистрация и fingerprint
├── registry_bridge.py # изолированный pinned-мост к _HARNESS_PROFILES deepagents
├── tool_names.py # единый владелец имён ФС/shell/служебных инструментов
├── middleware.py # ToolSchemaSanitizerMiddleware, ReasoningProtocolMiddleware,
│                 # sanitize_stream_message
├── think.py      # ThinkMiddleware и ThinkState
└── errors.py     # HarnessCompatibilityError / UnknownHarnessProfileError
```

Все секции провайдеров задаются в `config/harness.toml`
(`[ollama]`, `[mistral]`, `[codestral]`, `[openai]`, `[openai_reasoning]`,
`[deepseek]`, `[deepseek_reasoner]`, `[claude]`, `[kimi_k3]`, `[glm_53]`,
`[deepseek_v4]`, `[openai_compatible]`); `[think]` описывает только
`enabled` и `ack_message`. В файле лежат **только** значения, отличные от
дефолта модели: ключ, равный дефолту, замораживает значение и отменяет будущую
правку модели. Бюджеты `think` — секционные (`think_max_calls_per_turn`,
`think_max_thought_chars`), глобальной пары нет.

## Профили семейств

| Семейство | Ключевые правила |
|---|---|
| Qwen3 / Ollama | Hermes-формат tool-calling; запрет ReAct-стоп-слов (`Observation:`) в thinking-режиме, чтобы стоп-слово внутри ` think` не обрывало генерацию; `num_ctx` 4096–8192 под 6 GB VRAM; очистка ` thinking`/`<thinking>` |
| Mistral | строгая JSON Schema Draft-07 с `additionalProperties: false` (частая причина `400`); `codestral` не поддерживает tool-calling |
| OpenAI GPT / reasoning | параллельные tool-вызовы, гигиена `write_todos`, проброс `reasoning_effort`, сохранение reasoning items между шагами |
| DeepSeek V3 / R1 | строгий JSON `tool_calls`; для R1 — извлечение `<thinking>` и перенос `reasoning_content` между tool-вызовами |
| Claude | `think`-инструмент для сложных tool-цепочек, extended thinking как режим; reasoning сохраняется между шагами |
| Kimi K3 / GLM-5.3 / DeepSeek V4 | нативное всегда-включённое мышление: `think` не добавляется, `reasoning_content` возвращается в запрос; Kimi/GLM — параллельные tool-вызовы, DeepSeek — последовательные |

`ReasoningContentPassbackMiddleware` дополняет тело запроса `reasoning_content`
из `additional_kwargs`: `langchain_openai` сохраняет поле, но не отправляет его
обратно, а DeepSeek V4/Kimi K3/GLM-5.3 требуют passback при tool calls.
`ToolSchemaSanitizerMiddleware` неразрушающе копирует `args_schema`; для
`Codestral` вырезает инструменты либо поднимает `HarnessCompatibilityError`.
`ReasoningProtocolMiddleware` выносит reasoning в
`additional_kwargs['reasoning_content']` и маскирует PII.
`sanitize_stream_message` переносит ту же границу приватности на потоковые
`message.delta`/`reasoning.delta`: `<think>`/`<thinking>` уходят из видимого
текста в замаскированный `reasoning_content`, а reasoning-блоки и поля
`additional_kwargs`/`response_metadata` маскируются до событий проекции.

## Инварианты (`HarnessConfig.check_invariants`)

- семья `qwen3` (в любой секции провайдера): `tool_call_format='hermes'` и
  `forbid_react_stopwords=True`;
- `ollama`: локальный сервинг opt-in, секция допускает любое `family`;
  семейство модели определяется по идентификатору (`qwen3`/`qwen-3`/`qwq`),
  не-qwen3 модель без своего семейства получает `openai_compatible`;
- `mistral`: `strict_json_schema=True`;
- `codestral`: `supports_tool_calling=False`;
- остальные секции: `family` совпадает с именем секции (`[claude]` не может
  описывать `qwen3`) — от `family` зависят passback `reasoning_content` и
  атрибуты спанов.

Поля, которые не влияли на стек middleware (`parallel_tool_calls`,
`max_sequential_tool_calls`, `tool_token_limit_before_evict`,
`recommended_ctx_min/max`) удалены вместе с ключами TOML: их значения
перекрывались дефолтами `deepagents` и никем не читались. Набор живых полей
зафиксирован contract-тестом `tests/contract/test_config_files.py`.

## Регистрация и fingerprint

`ensure_harness_profiles_registered()` идемпотентно регистрирует профили в
реестре `deepagents` для базовых ключей (`ollama`, `mistral`, `mistralai`,
`openai`, `deepseek`, `openai_compatible`), точных `provider:model` из
`LLMConfig` и спец-моделей (`codestral`, `deepseek-reasoner`, `deepseek-r1`).

Профиль перерегистрируется при изменении отпечатка декларативной части.
`deepagents` объединяет множества при повторной регистрации, поэтому после
merge `excluded_tools` и `excluded_middleware` принудительно заменяются новым
набором: снятие исключения применяется без рестарта процесса. Доступ к
приватному `_HARNESS_PROFILES` изолирован в `registry_bridge.py`; при
недоступности pinned-моста fingerprint не обновляется и пишется `ERROR` —
перерегистрация не считается подтверждённой. Наборы имён ФС/shell и
`_SCAFFOLDING_TOOL_NAMES` выводятся из `deepagents.FsToolName` и пинятся одним
владельцем `tool_names.py`; `_SHELL_EXECUTE_ALLOWED` (sandbox) и
`exclude_execute_by_default` сходятся в одной функции вычисления
`excluded_tools`. Уже собранные графы нужно инвалидировать через
`AgentRegistry.clear_cache()`, а конфиг — перечитать через
`HarnessConfig.reload()`; перерегистрация профиля сама кэш не трогает.
`clear_cache()` сдвигает поколение привязки реестра
(`binding_generation`), поэтому производные per-user кэши графов (ключ включает
поколение) пересобираются после reload профиля/`excluded_tools`. Автоматического
файлового hot-reload `HarnessConfig` по-прежнему нет: операторский порядок —
`HarnessConfig.reload()` → `ensure_harness_profiles_registered()` →
`AgentRegistry.clear_cache()` (см. [plans/plan](../plans/plan.md)).

## `ThinkMiddleware`

Даёт provider-neutral инструмент `think(thought)` для рефлексии между
tool-вызовами. Состояние `ThinkState` хранит счётчики `think_total_call_count`
и `think_character_count` (`Annotated[..., operator.add]` — безопасно при
параллельных tool-calls и checkpointer). Доступность инструмента управляется в
`before_model`, ответ возвращается `Command(update=...)` в `after_model`.
Содержимое `thought` — рабочий черновик: в UI не выводится и проходит
маскирование PII.

## Per-run reasoning

`ReasoningEffortMiddleware` (`harness/reasoning.py`) читает
`RunnableConfig.configurable['reasoning']` и добавляет провайдер-специфичный
аргумент в `ModelRequest.model_settings`:

- Ollama — `reasoning`;
- OpenAI/DeepSeek/Mistral — `reasoning_effort`.

Уровень `auto` (дефолт UI) не переопределяет статический `[models.*]`.
Capability берётся без сети: manual `[capabilities.*]` или `model.profile`.
Неизвестная модель, неподдержанный уровень и OpenAI Chat Completions с tools
оставляют запрос без изменений и пишут один `WARNING`. Флаг
`HARNESS_APPLY_RUN_REASONING` (дефолт `true`) выключает middleware целиком.

## Prompt caching

`ProviderHarnessSection` (каждая секция провайдера/семейства) задаёт политику
prompt caching; дефолты класса, поэтому `config/harness.toml` их не дублирует:

| Поле | Дефолт | Смысл |
|---|---|---|
| `prompt_cache_mode` | `auto` | `auto`/`off`/`anthropic_ephemeral`/`openai_cache_key` |
| `prompt_cache_ttl` | `5m` | TTL ephemeral-кэша Anthropic: `5m` или `1h` |
| `prompt_cache_min_tokens` | `1024` | Минимальный приблизительный размер стабильного префикса |
| `prompt_cache_user_prefix_enabled` | `false` | Opt-in cache-breakpoint на пользовательской истории |

`auto` выбирает `anthropic_ephemeral` для Anthropic/Claude-семейства и
`openai_cache_key` для OpenAI/OpenAI-совместимых моделей; остальные провайдеры
получают no-op. `src/bootstrap/factories/prompt_caching.py` собирает
`PromptCacheMiddleware` с резолвером настроек по фактической модели
(`resolve_harness_section` из `profiles.py`), а composition root кладёт его в
`MiddlewareDependencies.extra_middleware`. Поведение и границы кэширования
описаны в [src_agent_core_agents](./src_agent_core_agents.md#prompt-caching).
Сжатие контекста остаётся cache-aware: суммаризатор пишет стабильные
`[ANCHOR_INDEX]`/блоки сводки, lean-хвост ограничивает дословную часть, а
pre-compaction `memoryFlush`/`prepare_ahead` не меняют system/tools-префикс и
checkpoint (детали —
[src_agent_core_agents](./src_agent_core_agents.md#cache-aware-compaction-anchorindex-и-tail_mode)).

## Fallback и приватность

`ModelFallbackMiddleware` — единственный механизм деградации между
провайдерами (`get_chat_model` не отдаёт `RunnableWithFallbacks`). Правило
`Local → Cloud`: fallback с локального `ollama` на облачный API разрешён только
при `allow_external_fallback=True`; `validate_fallback_privacy` проверяет пару
primary/fallback. У субагента свои `primary_provider` и `fallback_providers`
(см. [agents](./src_agent_core_agents.md)). Санитизация cache-полей при
переключении модели остаётся в базовом `ModelFallbackMiddleware` pinned
LangChain 1.7; `PromptCacheMiddleware` применяет стратегию к фактической модели
попытки.

## Тесты

`tests/unit/agent_core/test_harness_profiles.py`,
`test_harness_middleware.py`, `test_reasoning_middleware.py`: регистрация
профилей, инварианты, sanitizer, reasoning, think-бюджет, privacy-check,
per-run reasoning и его safety-ограничения.
`tests/unit/agent_core/test_prompt_caching_middleware.py`,
`tests/unit/bootstrap/test_prompt_caching_wiring.py`: режимы и семейства
prompt caching, TTL/порог, system/tools, ключ OpenAI, fail-open и сборка из
harness-секций.
`tests/unit/agent_core/test_registry_binding.py`, `tests/unit/test_user_agents.py`:
`clear_cache()` сдвигает поколение и пересобирает per-user граф после reload.

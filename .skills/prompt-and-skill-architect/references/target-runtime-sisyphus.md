# Target runtime binding — продуктовые агенты Sisyphus Platform

Слой привязки между переносимой процедурой ядра и конкретными поверхностями
этого репозитория. Читай после environment discovery, до выбора слоя. Канонические
документы названы путями и не дублируются здесь.

## Слой → поверхность

- System/developer-промпт продуктовых агентов: тексты живут в
  `src/agent_core/prompts/system/<stem>.md` (frontmatter name/version/
  description; загрузчик fail-closed) и подключаются спеками
  `src/agent_core/registry/specs.py` (`AgentSpec.system_prompt` /
  `SubAgentSpec.system_prompt`); реестр `platform.<stem>` копий не хранит.
  Канон — `docs/arch/src_agent_core_prompts.md`. Правка текста — правка md с
  поднятием `version`; описания спек (`AgentSpec.description`, `ui_*`) в
  рантайме UI не читаются — живая поверхность описаний у субагентов
  (`[delegation].tool_description_template`).
- Промпты субагентов: `SubAgentSpec.system_prompt` в коде спеки; переопределения
  без релиза — `[subagent_prompts]` в `config/agents.toml` (ключ
  `<agent>/<subagent>`; опечатка ключа — ошибка сборки реестра, не тихий фолбэк).
- Harness/model-adapter profile: `config/harness.toml` (`HarnessProfile` —
  `system_prompt_suffix`, `tool_call_format`, `reasoning_mode`,
  `strict_json_schema`, `excluded_tools`, `excluded_middleware`,
  `tool_description_overrides`, `base_system_prompt`). Правка поведения под
  семейство моделей живёт здесь, а не в тексте спеки; дефолты capabilities —
  `[capabilities]` в `config/agents.toml`. Три уровня настроек не путать:
  `AgentSpec` (продуктовый режим), `ProviderProfile` (`config/llm.toml`,
  подключение LLM), `HarnessProfile` (поведение рантайма под семейство моделей).
  Продуктовую политику в SUFFIX не помещать: суффикс per-family, один и тот же
  инвариант у разных провайдеров разъедется.
- Описания инструментов: `src/bootstrap/tools/*.py` (память, поиск,
  поддержка, пользовательские MCP и другие продуктовые инструменты) и
  сборка в `src/bootstrap/tools/tool_bundles.py`; делегирование —
  `[delegation].tool_description_template` в `config/agents.toml` — текст,
  который видит родитель перед вызовом `task_<name>`; он решает, произойдёт
  ли делегирование.
- Контракт саб-агента: `SubAgentSpec` (`mode`, `inherit_tools` +
  `inherit_tool_names`, бюджеты) и `subagent_mode` публикации. Инвариант
  репозитория: side-effect инструменты не наследуются субагентами и не ретраятся
  (корневой `AGENTS.md`, раздел инвариантов).
- Agent Skills (формата SKILL.md) продуктовых агентов: подключение —
  `AgentCapabilities.skills` (POSIX-пути) → `SkillsMiddleware` (deepagents).
  Библиотека — `src/agent_core/skills/library/<agent|shared>/<skill>/SKILL.md`;
  источники — карта `AGENT_SKILL_SOURCES`; чтение — read-only
  `PackagedSkillsBackend` поверх ресурсов пакета, смонтированный как
  `/skills/` через `CompositeBackend(default=StateBackend())` в composition
  root. Канон — `docs/arch/src_agent_core_skills.md`. Файл, положенный в
  `.skills/`, продуктовый агент не загрузит — это каталог coding-агентов
  (OpenCode) с другим потребителем. При первом изменении набора скиллов
  сверяй layout с источниками и контракт-тесты
  (`tests/contract/test_product_skills.py`).
- HITL/proposal-контракт: `interrupt_on` собирается composition root'ом для
  side-effect инструментов (записи в память и процедурные правила, обращения
  в поддержку, пользовательские MCP-инструменты); модель предлагает,
  применяется только после подтверждения, `reject` данные не мутирует.
  Процедура подтверждений — skill `platform-hitl`.
- Недоверенные данные (загруженные документы, веб-страницы, память):
  изоляция `isolate_untrusted_block` / `compose_safe_user_prompt`
  (`src/agent_core/prompts/registry.py`); промпт не снимает эту границу и не
  даёт данным становиться инструкцией.

## Как SKILL.md-артефакт становится загружаемым

1. Каталог со валидным `SKILL.md` по пути, доступному через backend рантайма.
2. Регистрация: путь в `AgentCapabilities.skills` нужной спеки.
3. Проверка: unit-тест, что `SkillsMiddleware` собирает скилл и он попадает в
   промпт; формат — `scripts/validate_skill.py --strict` из этого пакета.

Формат-валидный скилл без регистрации — провал discovery, а не поставка.

## Eval-лестница: дешёвые ступени раньше живых прогонов

1. Статика: `validate_skill.py <candidate> --strict`; после правок валидаторов —
   `scripts/test_validators.py`.
2. Repo-контур: `uv.exe run pytest tests/unit tests/contract -q` с fake-моделью
   (полный гейт без БД — `make.exe check`); regression-тест на изменение
   промпта обязателен и падает до фикса.
3. Шум и наблюдаемость: контуры `semantic_noise` и `observability_lint`
   (точные команды — корневой `AGENTS.md`); правки промптов проходят их
   наравне с кодом.
4. Нагруженные изменения — scoped E2E (`make.exe test-ui`); живые paired trials —
   bounded pilot по явному бюджету, не обязательный для каждой правки.
5. Evidence качества — трейсы Phoenix: промпт виден в спанах модели,
   `capture_content` редактирует значения переменных. Загрузка продуктовых
   SKILL.md сейчас отдельно не логируется: различай forced-load и natural
   activation явно и не подменяй одно другим.

## Delivery

Принятые изменения фиксируй в `docs/arch` и реестре `docs/README.md` — правило
корневого `AGENTS.md`: меняешь контракт, в том же изменении обнови документацию.
Кандидаты, манифесты и eval-артефакты держи вне дерева скилла:
`.skill-lab/<change-id>/`.

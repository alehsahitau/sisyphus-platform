# src/agent_core/skills — продуктовые скиллы агентов

Пакет — данные поставки: библиотека процедурных знаний для продуктовых
агентов и инфраструктура её монтирования в VFS агентов через
`SkillsMiddleware` (deepagents). Это НЕ скиллы coding-агентов репозитория
(корень `.skills/`, OpenCode): у них другой потребитель и другой каталог.

```text
skills/
├── catalog.py            # AGENT_SKILL_SOURCES: агент → источники /skills/<...>/
├── curator_contract.py   # SkillCuratorDecision/SkillProposalItem (extra=forbid)
├── packaged_backend.py   # PackagedSkillsBackend, build_agent_backend()
└── library/
    └── assistant/structured-plan/SKILL.md
```

`assistant` получает каталог библиотеки; это единственный продуктовый агент с
продуктовыми `skills` (пользовательские скиллы — отдельный источник
`/skills/user/`, см. ниже).

## Как скилл достигает модели

1. `AgentCapabilities.skills` (`registry/specs.py`) объявляет POSIX-источники
   из `AGENT_SKILL_SOURCES` — абсолютные пути со слэшем (валидация в
   `agents/settings.py` валит опечатку на сборке спеки).
2. Composition root (`bootstrap/factories/assembly.py`) монтирует всем
   продуктовым спекам один `build_agent_backend()`:
   `CompositeBackend(default=StateBackend(), routes={'/skills/': PackagedSkillsBackend()})`.
   Спеки остаются декларативными — как с инструментами.
3. `create_deep_agent` создаёт `SkillsMiddleware` с тем же backend'ом:
   системный промпт получает секцию-каталог (name + description + путь);
   модель читает тело по требованию через `read_file` (progressive
   disclosure, формат Agent Skills: frontmatter `name`/`description`).
4. Ревьюер (`pre_action_reviewers`) не публикуется как субагент-делегация;
   его изолированный граф не поднимает `SkillsMiddleware` и продуктовых
   источников не получает, а пользовательский `/skills/user/` подключается
   отдельным контуром (`with_user_skills`/`with_user_skills_backend`, см. ниже).

## Раскрытие инструментов по скиллу

`metadata.include_tools` frontmatter (space-separated строка, не YAML-список)
перечисляет полный рабочий набор процедуры: и чтение, и действия. У
`structured-plan` это `fetch_public_document propose_memory_note search_memory
search_public_web`; контракт-тест проверяет формат, подмножество
bundle агента и упоминание каждого имени в теле.

- **Общий агент `assistant`** использует штатный deferred-механизм deepagents:
  обёртки внутреннего MCP-шлюза помечены
  `extras={'defer_loading': True}` в его представлении, в стартовом запросе
  модели их схем нет. `SkillsMiddleware` получает полный bundle как resolver:
  после успешного `read_file` скилла перечисленные в `include_tools` обёртки
  раскрываются, а `DeferredToolGateMiddleware` отклоняет вызов скрытого
  инструмента до скилла/`tool_search` (`ToolSearchMiddleware` остаётся
  запасным каналом и работает даже при `MCP_TOOL_SEARCH_ENABLED=false`).
  При включённом `MCP_TOOL_SEARCH_NATIVE_ENABLED` и без fallback-провайдеров
  гибридный поиск использует provider-native ветку для сертифицированной
  прямой модели; гейт в этом режиме пропускает deferred-вызов, поскольку
  раскрытие схем выполняет провайдер (scope шлюза и HITL сохраняются).
  HITL (`HumanInTheLoopMiddleware`) не ослабляется: раскрытый write-инструмент
  всё равно идёт через `interrupt_on`.

`bootstrap/factories/agent_stack.py` для общего агента ставит
`with_deferred_skill_tools` (кастомный `SkillsMiddleware` с backend'ом,
источниками и полным bundle + гейт), затем `with_mcp_tool_search`.
`interrupt_on`, `side_effect_tools`, `backend` и порядок инструментов не
меняются.

## Пользовательские скиллы (`/skills/user/`)

Пользователь может создавать собственные Agent Skills в разделе «Память»
(`src/application/user_skills/`): форма полей (название, что делает,
когда/когда не применять, шаги, границы, проверка) нормализуется, проверяется
на лимиты и секреты, а сервер сам собирает `SKILL.md`. Frontmatter содержит
только `name` (slug) и `description`; секции тела фиксированы, скрипты,
`include_tools`, `metadata` и дополнительные файлы пользователю недоступны.
Файл живёт в S3 `users/<id>/skills/<slug>/SKILL.md`; метаданных в PostgreSQL
нет. Ревизия — SHA-256 текста `SKILL.md`; `expected_revision` проверяется до
записи, но S3 не даёт атомарного CAS, поэтому конкурентные правки из разных
процессов не сериализуются (принятое ограничение, UI показывает конфликт).

- Источник `/skills/user/` дописывается `with_user_skills` после продуктовых
  каталогов и повторяет capability `user_skills` по всему дереву `assistant`
  (включая саб-агентов). `support_assistant`, `research_assistant`,
  `memory_curator` и `skill_curator` источник не получают.
- `UserSkillsBackend` (`src/infrastructure/storage/user_skills_backend.py`) —
  read-only backend поверх `UserSkillsService`; он привязан к проверенному
  `user_id` и отдаёт только `/<slug>/SKILL.md`, собранный сервером. Запись,
  правка, удаление и upload отклоняются; чужие ключи недоступны.
- `with_user_skills_backend` корневой спеке с `capabilities.user_skills` отдаёт
  полный per-user `CompositeBackend` (`/memory/`, `/input/`, `/skills/user/`).
  Саб-агент с capability сохраняет собственный backend (`default`, `/skills/`,
  `/product-memory/`) и получает только overlay-маршрут `/skills/user/` из
  per-user backend; `/memory/` и `/input/` саб-агентам не передаются, рекурсия
  по вложенным саб-агентам сохраняется. Если собственный backend саб-агента
  равен `None` и маршрут `/skills/user/` есть, строится минимальный безопасный
  `CompositeBackend` (`StateBackend` + только `/skills/user/`, без `/memory/`,
  `/input/`, `/skills/` и полного per-user backend). Не-composite non-None
  backend саб-агента (включая test doubles) и не-composite переданный per-user
  backend дают fail-closed: саб-агент сохраняет исходный backend. Саб-агенты
  без capability не меняются.
- Скиллы создаются/удаляются только пользователем через UI/сервис; лимит — 50
  скиллов, slug — `a-z0-9-` (≤64), продуктовые имена зарезервированы.
  Изменения подхватываются со следующего запуска агента; при выключенных
  `FILE_MEMORY_ENABLED`/`FILE_MEMORY_USER_SKILLS_ENABLED` список пуст, источник
  не монтируется.
- Пользовательский скилл не перечисляет deferred-инструменты в
  `metadata.include_tools`, поэтому не раскрывает агенту скрытые инструменты
  сверх его bundle и не обходит `DeferredToolGateMiddleware`/HITL.

## Контракты

- `PackagedSkillsBackend` — read-only: `ls`/`read`/`grep`/`glob`/
  `download_files` обслуживают статическое дерево `library/`; запись
  (`write`/`edit`/`delete`/`upload_files`) возвращает ошибку — скиллы
  поставляются с релизом. Ошибки путей — в полях `error` результатов
  (контракт middleware), без исключений.
- Пути backend'а живут в пространстве `/skills/`: маршрутизатор
  `CompositeBackend` отрезает префикс до вызова и добавляет его к путям
  записей `ls` после.
- Файлы скиллов не попадают в checkpoint: они читаются из ресурсов пакета,
  а не из `StateBackend` (эфемерный scratchpad остаётся дефолтом композита).
- Инстанс backend'а не имеет состояния: один на процесс, все спеки делят его
  безопасно (`StateBackend` разрешает рантайм на каждый вызов).

## Почему не FilesystemBackend

Гайдбук deep-agents-memory прямо запрещает `FilesystemBackend` в
веб-серверах (доступ к реальному диску). Продуктовый рантайм Sisyphus —
веб-сервер, поэтому статичные данные поставки обслуживает
`PackagedSkillsBackend` поверх `importlib.resources`: тот же контракт
`BackendProtocol`, но без доступа к диску хоста. Примеры гайдбуков с
backend-фабриками (`backend=lambda rt: ...`) устарели относительно
установленной версии deepagents (0.7 требует инстансы — `FilesystemMiddleware`
отвергает callable); верим версии из `uv.lock`.

## Набор скиллов (v1)

| Скилл | Агенты | Назначение | `include_tools` (рабочий набор) |
|---|---|---|---|
| `structured-plan` | assistant | структурированный план многошаговой задачи: наблюдаемые шаги, критерии готовности, честные статусы | `fetch_public_document`, `propose_memory_note`, `search_memory`, `search_public_web` |

Каждый скилл сверен с bundle агента: контракт-тест запрещает упоминать
инструмент, недоступный загрузившему скилл агенту. Поведенческая
эффективность не измерена (paired-триалы — по триггеру владельца,
`docs/plans/plan.md`).

## Куратор скиллов (`skill_curator`)

Скрытый системный эфемерный агент `skill_curator` предлагает создать новый
пользовательский скилл или обновить существующий. Спека
(`registry/specs.py`, входит в `CURATOR_SYSTEM_SPECS`) не имеет tools/ФС/
skills/memory/async_subagents/pre_action_review/checkpoint
(`metadata={'system_only': True, 'ephemeral': True}`,
`allowed_roles=('system',)`, `response_format=SkillCuratorDecision`), не входит
в `DEFAULT_PRODUCT_SPECS`; ACL обычного
пользователя её отклоняет, а `get_handle`/`warmup` отказывают — сборка только
через `get_ephemeral_handle`.

Контракт ответа — `skills/curator_contract.py`: `SkillCuratorDecision`
(`propose|no_changes`, ≤5 предложений) и `SkillProposalItem` (`create|update`,
`target_skill_id` только для update, `fields: SkillFieldsModel` — ровно поля
`UserSkillFields`, `rationale`, `source_conversation_ids`). `extra='forbid'`
на обоих уровнях запрещает `metadata`, `include_tools`, `permissions`,
`scripts`, произвольный Markdown и frontmatter. Промпт —
`prompts/system/skill_curator.md` (`platform.skill_curator`); вход адаптера
`infrastructure/agent_runtime/skill_curator.py` изолирует `current_skills`,
`new_conversations` и `product_memory` как `untrusted_data`. Содержимое
`SKILL.md` по-прежнему собирает сервер из `UserSkillFields`; модель не может
задать YAML-ключи или раскрыть инструменты.

## Ограничения

- Загрузка скиллов логируется только внутри deepagents (`logging.debug` для
  pinning, `warning` для пропусков) — observability-контур репозитория их не
  видит; подключение к `src/infrastructure/logging` — отдельное изменение.
- `skills_metadata` кэшируется на тред: правка SKILL.md в живом процессе не
  подхватывается до сброса (`skills_metadata=None`) или рестарта; для
  релизного цикла это рестарт процесса.
- `pinned_skills` кладёт тело скилла в сообщения и checkpoint — размер
  контролируется лимитом самого middleware и компактностью SKILL.md.

## Тесты

- `tests/unit/agent_core/test_skills_backend.py` — контракт backend'а,
  маршрутизация композита, POSIX-валидация источников, сквозная сборка
  (секция скиллов в системном промпте первого вызова модели).
- `tests/unit/agent_core/test_product_agent.py` — deferred-раскрытие скиллом,
  гейт до чтения, `tool_search` при выключенном MCP-флаге, HITL после раскрытия,
  native-гибрид для общего агента.
- `tests/unit/bootstrap/test_skill_tool_disclosure.py` — установка
  `SkillsMiddleware`/`DeferredToolGateMiddleware`, native-флаг гейта, отсутствие
  дубля middleware, скрытый вызов до раскрытия.
- `tests/contract/test_product_skills.py` — формат SKILL.md, layout ↔
  источники без сирот, `metadata.include_tools` ⊆ bundle общего агента,
  упомянутые инструменты ⊆ bundle.
- `tests/unit/application/test_user_skills.py` — форма, рендер/разбор,
  slug/резерв/лимиты, секреты, CRUD и `expected_revision`.
- `tests/unit/bootstrap/test_user_skills_wiring.py` —
  `with_user_skills`/`with_user_skills_backend` (overlay `/skills/user/` без
  `/memory/`/`/input/`, fail-closed), reserved-имена, сборка стека.
- `tests/unit/infrastructure/test_user_skills_backend.py` — read-only backend
  `/skills/user/`, изоляция владельца, ошибки путей.
- `tests/unit/test_user_agents_user_skills.py` — user skills в per-user графе
  и саб-агентах (overlay только поверх собственного backend).
- `tests/unit/agent_core/test_skill_curator_agent.py`,
  `tests/unit/infrastructure/test_skill_curator_adapter.py` — контракт
  `extra=forbid`, эфемерная спека/ACL, промпт и изоляция входа.

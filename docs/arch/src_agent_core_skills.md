# src/agent_core/skills — продуктовые скиллы агентов

Пакет — данные поставки: библиотека процедурных знаний для продуктовых
агентов и инфраструктура её монтирования в VFS агентов через
`SkillsMiddleware` (deepagents). Это НЕ скиллы coding-агентов репозитория
(корень `.skills/`, OpenCode): у них другой потребитель и другой каталог.

```text
skills/
├── catalog.py            # AGENT_SKILL_SOURCES: агент → источники /skills/<...>/
├── packaged_backend.py   # PackagedSkillsBackend, build_agent_backend()
└── library/
    └── assistant/structured-plan/SKILL.md
```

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
4. Субагенты скиллов не наследуют и источников
   не получают — их контракт целиком в системном промпте.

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

| Скилл | Агенты | Назначение |
|---|---|---|
| `structured-plan` | assistant | структурированный план многошаговой задачи: наблюдаемые шаги, критерии готовности, честные статусы |

Каждый скилл сверен с bundle агента: контракт-тест запрещает упоминать
инструмент, недоступный загрузившему скилл агенту. Поведенческая
эффективность не измерена (paired-триалы — по триггеру владельца,
`docs/plans/plan.md`).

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
- `tests/contract/test_product_skills.py` — формат SKILL.md, layout ↔
  источники без сирот, упомянутые инструменты ⊆ bundle агента.

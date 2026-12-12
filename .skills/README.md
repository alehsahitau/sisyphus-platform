# Локальные skills

Каталог `.skills/` — проектные Context Files базы Sisyphus Platform: карта
контекста, routers, гайдбуки фреймворков и рабочие процедуры coding-агентов.
Skill'ом считается только каталог с `SKILL.md`; исследовательские гайды
могут лежать рядом, но в routing не попадают.

## Версионирование

`skills.lock.json` — манифест поставки: имя, версия из `metadata.version`,
SHA-256, размер и число строк. Семантическая версия видна в frontmatter
(`metadata.version`), а lock фиксирует точный байтовый состав.

Правила:

- меняешь поведение skill — подними `metadata.version`;
- после изменения запусти `uv.exe run python .skills/tools/skill_lock.py --write`;
- перед использованием проверь `uv.exe run python .skills/tools/skill_lock.py --check`;
- lock — часть поставки репозитория: он доказывает воспроизводимость
  каталога для любого клона;
- для полной истории изменений можно отдельно инициализировать локальный
  git-репозиторий внутри `.skills/`, но это не делается автоматически.

## Проверка

```sh
uv.exe run python .skills/skill-engineer/scripts/skillcheck.py audit . \
  --skills-root .skills --include-ignored
uv.exe run python .skills/skill-engineer/scripts/skillcheck.py validate .skills/<name>
uv.exe run python .skills/tools/skill_lock.py --check
```

`skillcheck.py` проверяет portable frontmatter, ссылки, symlink'и и размер
`SKILL.md`. Lock проверяет дрейф версии и содержимого. Он покрывает `.skills/`;
devtools skills живут в отдельном проекте `devtools/agent/skills` и проходят
свой `make.exe agent-toolkit-check`. Ни один из них не доказывает качество
routing или execution.

## Слои

- `context-map` — bootstrap resolver; пакеты и лимит 10 skills —
  `context-map/references/packages.md`;
- `agent-runtime-engineering`, `reflex-engineering` — domain routers;
- `context-tree-design` — изменение карты;
- `platform-ux-spec`, `platform-reflex-ui`, `platform-ui-review`,
  `platform-ui-acceptance` — UX/UI workflow;
- `platform-postgres-runtime`, `platform-db-lifecycle`,
  `platform-durable-runs`, `platform-hitl`,
  `platform-security-boundaries` — backend workflow;
- `platform-code-review` — независимое ревью backend-изменений (leaf пакета
  `audit`);
- `skill-engineer` — lifecycle одного skill;
- `prompt-and-skill-architect` — промпты, tool-описания, контракты саб-агентов
  и Agent Skills продуктовых агентов (условный leaf пакета `runtime`);
- `personal-orchestrator` — крупные задачи и subagent workflow;
- `personal-agent`, `reflex-*`, `deep-agents-*`, `audit-project`, `ub-mode` —
  процессные и предметные skills.

Публичные design-craft/browser/quality/Postgres/Phoenix/LangChain skills не
вендорены: их применимые методы перенесены в проектные skills и
`docs/reference/agentic_ux.md`, остальное доступно как upstream при
необходимости. Пакет загружается по области и фазе, не более 10 skills
одновременно. Правило безопасности не живёт только в skill: запреты и честный
статус проверок остаются в корневом `AGENTS.md`.

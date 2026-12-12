# Format and hosts

## Portable core

`SKILL.md` содержит YAML frontmatter и Markdown body.

`name`: 1–64 символа; для portable profile используй `a-z`, `0-9` и одиночные
дефисы; без дефиса по краям; имя равно имени родительского каталога.

`description`: непустая строка до 1024 символов.

Необязательные поля:

- `license`: строка;
- `compatibility`: строка 1–500 символов;
- `metadata`: mapping `string -> string`;
- `allowed-tools`: строка; экспериментальная host-dependent семантика.

Рекомендации спецификации: body менее 5000 tokens, файл менее 500 строк.
Это не универсальные hard parser limits.

Ссылки на обязательные resources делай непосредственно из `SKILL.md`.

## Host profile

Зафиксируй:

- название и версию harness;
- project/personal skill roots;
- правила nested discovery;
- supported frontmatter extensions;
- invocation controls;
- permissions и sandbox отдельно от skill;
- поведение при compaction и restart.

Не считай `.agents/skills` универсальным автоматически читаемым путём.
Не считай `context: fork` или `allowed-tools` переносимой security boundary.

Claude Code, Codex, Cursor и Copilot имеют разные discovery и extension
contracts. Для неподтверждённого клиента ставь `compatibility = unknown`.

## Host profile этого репозитория

- Harness — OpenCode; roots объявлены в `opencode.jsonc`:
  `./.skills` и `./devtools/agent/skills`.
- `.skills/` — локальные Context Files: каталог в `.gitignore`, поэтому
  inventory запускается с `--include-ignored`.
- Staging кандидатов — `.skill-lab/` в корне репозитория; каталог не входит
  в skill roots и не коммитится.
- Invocation: `description` попадает в список skills; auto-selection и
  manual invocation проверяются в новом сеансе клиента. В текущем сеансе
  новый skill ещё не мог быть выбран.
- Permissions задаёт `opencode.jsonc` и глобальные настройки клиента;
  skill не расширяет их.
- Compaction/restart клиента не проверялись. Состояние длинной операции
  держи в `.skill-lab/<change-id>/checkpoint.json`, а не в пересказе
  контекста.

## Sources

[S] Agent Skills:
https://agentskills.io/specification

[E] Claude Code:
https://code.claude.com/docs/en/skills

[E] Cursor:
https://cursor.com/docs/context/skills

[E] VS Code:
https://code.visualstudio.com/docs/copilot/customization/agent-skills

[E] Codex instructions:
https://learn.chatgpt.com/docs/agent-configuration/agents-md

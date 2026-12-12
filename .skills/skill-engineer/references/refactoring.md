# Refactoring without silent contract loss

## Before editing

Сохрани frozen baseline.

Извлеки contract inventory:

- поддерживаемые inputs;
- output requirements;
- предусловия;
- ветвления;
- исключения;
- запреты и approval boundaries;
- проверки;
- recovery и stop conditions;
- triggers и negative boundaries.

Дай каждому существенному элементу стабильный идентификатор.
Это checklist для проверки, не материал для автоматической загрузки.

## Transformation

Удаляй повторение, но оставляй одно авторитетное место правила.

Сначала вынеси variant-specific detail, затем редактируй формулировки.
Держи route condition рядом со ссылкой на reference.

Не заменяй проверяемую инструкцию общим призывом «be careful».
Не удаляй редкие исключения только потому, что их нет в train set.

Merge допустим при общем capability и понятном routing.
Split допустим, когда пользователю и агенту можно объяснить различие
по задаче, входам или результату.

## Verification

Сопоставь каждый элемент contract inventory с новым местом.
Отдельно проверь negative cases и recovery paths.

Сравни новый вариант с frozen baseline и no-skill condition.
Проверь не только длину файла, но и реально загруженный контекст.

Не называй результат семантически эквивалентным только по checklist.
Корректная формулировка: сохранены перечисленные контракты и пройдены
указанные regression tests; непроверенные сценарии остаются неизвестными.

## Rollback

Зафиксируй способ возврата baseline и условия отката.
Не удаляй baseline evidence при принятии refactor.

## Sources

[P] Lean instructions, generalization and transcript-based improvement:
https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

[S] Progressive disclosure:
https://agentskills.io/specification

[R] Focused skills and benchmark limitations:
https://www.skillsbench.ai/skillsbench.pdf

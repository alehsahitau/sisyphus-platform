# Evaluation protocol

## Conditions

- `N`: task без candidate и его metadata/resources.
- `I`: frozen incumbent, если он существует.
- `C`: candidate.

Сохраняй одинаковые task inputs, project instructions, model settings,
tool access и ограничения среды.

Проверь две формы execution:

1. Forced activation — проверяет процедуру отдельно от routing.
2. Natural selection — проверяет end-to-end поведение.

Не смешивай их результаты в одну необъяснённую метрику.

## Data separation

- Train: можно использовать для изменения candidate.
- Validation: можно использовать для отбора candidate.
- Locked holdout: только финальная проверка.

Не распределяй варианты одной задачи по разным splits.
Не используй скрытые expected answers в контексте исполнителя.

Стартовая routing smoke-suite может включать 10 positives и 10 сложных
near-negatives. Это рабочий старт, не гарантия статистической мощности.

Повторяй стохастические запуски, если решение чувствительно к variance.
Единица обобщения — независимая задача, не число почти одинаковых traces.

## Metrics

Routing:

- true positives, false positives, false negatives;
- precision и recall;
- конфликты с соседними skills.

Execution:

- task success;
- критические нарушения;
- соблюдение обязательных assertions;
- tokens, latency, tool calls и стоимость при доступности.

Resource:

- размер metadata и body;
- реально прочитанные references;
- объём tool output.

Не подменяй task success субъективным впечатлением grader.

## Gate

До запуска выбери:

- superiority по качеству; либо
- non-inferiority по качеству с улучшением стоимости/latency.

Заранее зафиксируй допустимые отклонения.
Критические нарушения оценивай отдельно, не усредняй с обычными успехами.

При малом числе задач используй smoke-test формулировки.
Не заявляй statistical significance без подходящего анализа.

## Evidence record

Каждый run хранит:
`task_id`, `split`, `condition`, `repeat_id`, `model`, `harness_version`,
`repository_revision`, `skill_digest`, `configuration`, `artifact_paths`,
`assertions`, `critical_violations`, `tokens`, `latency_ms`, `status`.

Неизвестные значения записывай `null`, а не предполагаемое число.
Blocked run не считается successful run.

## Sources

[P] Comparative execution, transcript analysis, trigger evals:
https://github.com/anthropics/skills/blob/main/skills/skill-creator/SKILL.md

[R] SkillsBench:
https://www.skillsbench.ai/skillsbench.pdf

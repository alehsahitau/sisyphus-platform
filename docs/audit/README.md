# Аудиты и статус исправлений

Индекс срезов. Документы описывают состояние на дату снимка и дату последней
сверки; закрытые циклы удаляются, их выводы переносятся в профильные документы
и [plan](../plans/plan.md). Сверка индекса и статусов: 2026-12-28 (HEAD
`e5eb185`).

## Текущие срезы

- [2026_12_observability_audit](2026_12_observability_audit.md) — сквозной путь
  run: трейсы, метрики, корреляция логов, silent-ветви, SLO-пробелы; статусы
  исправлений и остаток — в [observability_remediation](observability_remediation.md).
- [2026_12_project_architecture_review](2026_12_project_architecture_review.md) —
  исторический обзор архитектуры, больших файлов, clean-architecture, CI/Docker
  и оптимизации (факты на 2026-12-19, актуальные уточнения внесены по месту:
  prebuilt manifest, 10 CI jobs на 3.14.10, `ty` strict, распилы и
  `module_size`).

## Статусы исправлений

- [observability_remediation](observability_remediation.md) — что закрыто по
  срезу наблюдаемости и ревизии 2, что осталось открытым.
- [2026_12_quality_remediation](2026_12_quality_remediation.md) — итоги волн
  1–3 и документационной сверки по срезу качества 2026-12; открытые
  owner-решения.
- [2026_11_global_audit_remediation](2026_11_global_audit_remediation.md) —
  открытые и отложенные пункты глобального аудита 2026-11; закрытые удалены.

## История

Архивные срезы 2026-11 (frontend/backend/db_sql, PR #8, clean-arch,
before-push, external/meta audit, consolidated/global audit, observability)
удалены как закрытые: их выводы и статусы уже перенесены в профильные
документы и `plan.md`, полная история — в git. Закрытый отчёт о миграции
Python 3.14 (`2026_12_python314_migration`) удалён: Python 3.14.10 —
единственный поддерживаемый интерпретатор, актуальное состояние —
[deployment](../arch/deployment.md) и [plan](../plans/plan.md).

## Правила

- Срез — доказательства на дату, а не список задач. Открытые пункты ведутся в
  [plan](../plans/plan.md).
- Статус «закрыт» — только при regression-тесте, который падает без фикса;
  иначе «частично» или «принятое ограничение».
- Исходный срез не переписывается: меняется отдельный `*_remediation.md` или
  выходит новый срез.
- Закрытый документ, чьи итоги уже перенесены в `docs/arch/` и `plan.md`,
  удаляется: история остаётся в git.

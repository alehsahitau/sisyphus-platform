# Аудиты и статус исправлений

Индекс срезов. Текущие документы описывают актуальное состояние; закрытые
циклы удалены, их выводы перенесены в профильные документы и `plan.md`.

## Текущие срезы

- [2026_12_observability_audit](2026_12_observability_audit.md) — сквозной путь
  run: трейсы, метрики, корреляция логов, silent-ветви, SLO-пробелы.
- [2026_12_project_architecture_review](2026_12_project_architecture_review.md) —
  архитектура, большие файлы, clean-architecture, CI/Docker и оптимизация.
- [2026_12_python314_migration](2026_12_python314_migration.md) — переход
  runtime/образов на CPython 3.14.10: изменения, гейты, A/B, границы cutover.

## Статусы исправлений

- [observability_remediation](observability_remediation.md) — что закрыто по
  срезу наблюдаемости 2026-11 и какие L2-пункты остались.
- [2026_12_quality_remediation](2026_12_quality_remediation.md) — волна 1
  исправлений аудита качества 2026-12: закрытые пункты с
  regression-доказательствами и кандидаты волны 2.
- [2026_11_global_audit_remediation](2026_11_global_audit_remediation.md) —
  статус исправлений глобального аудита 2026-11 и отложенные пункты.

## История

Архивные срезы 2026-11 (frontend/backend/db_sql, PR #8, clean-arch,
before-push, external/meta audit, consolidated/global audit, observability)
удалены как закрытые: их выводы и статусы уже перенесены в профильные
документы и `plan.md`, полная история — в git.

## Правила

- Срез — доказательства на дату, а не список задач. Открытые пункты ведутся в
  [plan](../plans/plan.md).
- Статус «закрыт» — только при regression-тесте, который падает без фикса;
  иначе «частично» или «принятое ограничение».
- Исходный срез не переписывается: меняется отдельный `*_remediation.md` или
  выходит новый срез.
- Закрытый документ, чьи итоги уже перенесены в `docs/arch/` и `plan.md`,
  удаляется: история остаётся в git.

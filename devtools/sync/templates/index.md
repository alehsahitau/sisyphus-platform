# Синк Sisyphus → sisyphus-platform: пакет брифов

- Платформенный репозиторий: `{{PLATFORM_ROOT}}`
- Исходный Sisyphus (read-only): `{{SOURCE_REPO}}`
- Снимки/диффы: `{{SOURCE_SNAPSHOTS}}`

## Состояние

{{STATE_SUMMARY}}

## Модели

{{MODELS}}

## Кластеры

{{CLUSTER_ROWS}}

## Порядок работы

1. Оркестратор ревьюит план у `plan_reviewer`, фиксирует отсечку и снимки.
2. Фундаментный кластер F выполняется первым (toolchain/quality/CI/зависимости).
3. Остальные кластеры запускаются параллельно по ownership; у каждого worker —
   свой `per_worker_reviewer` (read-only, `accept`/`revise`).
4. После интеграции кода — финальный `ty`/docs проход, полные гейты, mirror и
   push, затем `final_acceptor`.
5. Коммиты собираются оркестратором по кластерам; source-репозиторий не
   меняется; push-зеркало синхронизируется через `devtools.sync mirror`.

Подробности правил — в `worker-common.md`, `reviewer-common.md` и
`cluster-<KEY>.md`.

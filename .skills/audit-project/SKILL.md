---
name: audit-project
description: >
  Прогнать и интерпретировать аудит проекта Sisyphus Platform: зависимости (pip-audit и
  OSV, включая npm), SBOM, performance baseline и mutation baseline. Загружай, когда нужно
  проверить уязвимости, обновить зависимости, снять бенчмарк, оценить тестовый набор
  мутациями или разобраться, почему аудит красный.
metadata:
  version: "1.1.0"
  profile: "process"
---

# Аудит проекта

Один контур вместо разрозненных скриптов: `python -m devtools.audit`.
Make-обёртки — `make audit*`; артефакты — `logs/devtools/audit/`.

## Когда использовать

- Проверить зависимости на CVE перед релизом или после обновления lock-файлов.
- Снять/сравнить performance baseline после изменений горячего пути.
- Оценить качество тестов мутационным baseline.
- Понять, какой отчёт где лежит и что он доказывает.

Для диагностики запусков и UI используй другой toolkit (`devtools/agent`),
этот скилл про аудит кода и зависимостей.

## Команды

| Команда | Что делает | Нужно |
|---|---|---|
| `make audit` | deps + deps-all + OSV + SBOM, пишет `summary.md` | сеть |
| `make audit-list` | список проверок и их предусловий | — |
| `make audit-deps` | pip-audit по runtime | сеть |
| `make audit-deps-all` | pip-audit по всем группам, включая dev | сеть |
| `make audit-osv` | OSV: `uv.lock` (PyPI) + `reflex.lock/bun.lock` (npm) | сеть |
| `make audit-sbom` | CycloneDX SBOM runtime | — |
| `make audit-perf` | медиана/IQR критических путей | PostgreSQL для `pg-*` |
| `make audit-mutation` | scoped cosmic-ray во временной копии | — |
| `make audit-clean` | удалить `logs/devtools/audit` | — |

Прямой вызов: `uv run python -m devtools.audit <deps|deps-all|osv|sbom|perf|mutation|run|list|clean>`.
`run --with-perf --with-mutation` добавляет долгие проверки к основному набору.

## Артефакты

```
logs/devtools/audit/
  summary.md            # итог прогона: статус, время, ссылка на лог
  summary.json          # то же для скриптов
  sbom.json             # CycloneDX
  osv-report.json       # машинный отчёт OSV
  perf-report.json      # результаты замеров
  requirements-*.txt    # экспорт зависимостей для pip-audit
  *.log                 # полный вывод каждой проверки
```

Каталог в `.gitignore`: отчёты не коммитятся. Старые артефакты в корне
(`sbom.json`, `perf-report.json`, `requirements-audit*.txt`) больше не создаются.

## Правила интерпретации

- **Честный статус.** Ненулевой код возврата и отсутствие сети — `fail`, а не
  «пропущено успешно». Allowlist OSV (`OSV_IGNORED`) — только build-time пакеты
  с записанной причиной, не способ «позеленить» отчёт.
- **Разные уровни доверия.** pip-audit и OSV отвечают «известно на момент
  прогона»; они не заменяют ревью кода и не доказывают отсутствие уязвимостей.
- **Контейнерные образы** этим контуром не сканируются: обновление базовых
  образов — `docker compose pull`, проверка — `trivy image --severity CRITICAL,HIGH`.
- **Performance** сравнивай по медиане и IQR, не по min/max; `--profile` даёт
  top-10 по cumulative time.
- **Mutation** показывает выжившие мутанты в выбранном модуле; это индикатор
  качества тестов, а не покрытие.

## Порядок действий при красном аудите

1. Открой `logs/devtools/audit/summary.md`, затем лог упавшей проверки.
2. Зависимость: проверь версию фикса (`fixed`) и доступность обновления в рамках
   текущих ограничений lock-файла.
3. Frontend: правки — через `overrides` в `reflex.lock/package.json` и
   `bun install` в `reflex.lock`; после этого обязательны `make reflex-compile` и
   `make test-ui`.
4. Если обновление ломает сборку или API — оформи осознанный allowlist с причиной
   и проверкой, а не отключай проверку.
5. Не ослабляй `make check` и не переноси аудит в гейт: он требует сети.

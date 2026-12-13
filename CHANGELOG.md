# Changelog

Формат: записи о синках с живым Sisyphus и заметные изменения базы.
Источник провенанса — [ADR-0001](docs/adr/0001-engine-extraction.md).

## 2026-12-11 — Genesis: вынос движка из Sisyphus

- База извлечена из `sisyphus@7db502093a25795eb3624a88c068d569ffa04711`
  (механизм fork-and-strip; см. ADR-0001).
- Продуктовый агент — нейтральный `assistant` (todo_list + think + memory +
  search, read-only ФС) + read-only `support_assistant`; namespace промптов
  `platform.*`; карьерные спеки/промпты/скиллы удалены, один скилл
  `structured-plan`.
- Карьерные домены удалены целиком (CV/резюме-варианты, вакансии, требования,
  опыт/episodes/skill-evidence, профиль-контакты, ATS/consistency, ingestion):
  application/domain/infrastructure/bootstrap + миграции
  `030/070/100/120/130/181/212/220` + каталог БД (50 → 37 таблиц).
- Переименования контракта: `vacancy_snapshot_id` → `context_ref`;
  `allow_cv_egress` → `allow_data_egress`; `career_tools` (поле контейнера) →
  `product_tools`; `RuntimeStatus.cv_backend` → `storage_backend`;
  `TOOL_CRITICALITY` переехал в `src/bootstrap/tools/tool_catalog.py`;
  таксономия памяти `career.*`/`job_search.*` → `task.*`/`communication.*`;
  `OnboardingStatus` упрощён до `registered/onboarded/skipped`.
- Ре-хоумы движковых механик из карьерных пакетов: HITL-бюджет
  (`resume_budget`) → `src/application/runs/budget.py`;
  `FetchedDocument`/`PublicWebPort`/SSRF-поиск → `src/application/search/*`;
  инструмент `fetch_public_document` → `src/bootstrap/tools/search_tools.py`.
- UI: экраны резюме/вакансий/профиля/концепций удалены; навигация 6 секций
  (хоткеи Alt+1,3,4,6,7,8); i18n-каталоги прунеды (−380 ключей) с сохранением
  паритета ru/en.
- Зависимости: удалены `pypdf`, `reportlab`, `pyasn1` (карьерные потребители
  исчезли); UI-образ больше не тянет Chromium.
- Зависимости: удалены `pypdf`, `reportlab`, `pyasn1` (карьерные потребители
  исчезли); UI-образ больше не тянет Chromium.
- Зависимости, принятый риск (2026-12-12): `orjson 3.13.0` — транзитивная
  зависимость `langgraph-checkpoint-postgres`; патченного релиза не
  существует (адвайзори 2026-12-10, CVE-2026-111182/111186). Векторы
  требуют попадания атакующих JSON-байтов в процесс; здесь orjson
  обрабатывает только самописанные чекпоинты из собственной БД. Внесено в
  принятые риски аудита (`devtools/audit/osv.py`); пересмотр при выходе
  фикса upstream.
- Первый пуш базы: история публичного репозитория начинается с этого
  состояния (см. ADR-0001, п.6).

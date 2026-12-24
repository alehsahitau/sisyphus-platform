# src/infrastructure/sandbox — опциональный материализованный workspace

Sandbox подменяет VFS (`StateBackend`) у продуктовых агентов только при
`SANDBOX_ENABLED=true` в локальном профиле и в бенчмарках. В production флаг
запрещён: `SandboxConfig.check_invariants()` не даёт включить контур без
отдельного решения по изоляции и хранению.

## Границы

- `settings.py` — `SandboxConfig` (`SANDBOX_`): провайдер, лимиты, образ,
  `docker_bin` (`SANDBOX_DOCKER_BIN`, пусто — поиск в PATH), E2B-ключ
  (`SecretStr`), `fallback_to_vfs`.
- `context.py` — `workspace_scope(conversation_id, user_id)` и fallback на
  `thread_id`/`user_id` из LangGraph-конфига. Один скомпилированный граф
  обслуживает много разговоров, поэтому backend выбирает песочницу по
  контексту вызова, а не хранит её в конструкторе.
- `docker.py` — `DockerWorkspaceProvider` и `DockerSandboxBackend(BaseSandbox)`:
  per-conversation контейнер + named volume, только хеши id в именах/метках,
  путь к Docker CLI из `SandboxConfig.docker_bin` (не из сырого env),
  сеть `none`, read-only rootfs, tmpfs `/tmp`, `cap-drop ALL`,
  `no-new-privileges`, non-root UID 1000. Volume переживает пересоздание
  контейнера и рестарт worker; `/workspace` — материализованный корень.
- `e2b.py` — опциональный `E2BWorkspaceProvider`: ленивый импорт `e2b`
  (`uv add e2b` или отдельное окружение бенчмарка), Firecracker-песочницы,
  состояние `conversation_hash → sandbox_id` в
  `logs/sandbox/e2b-sessions.json` (сырые id не пишутся), pause/auto-resume при
  поддержке SDK. API-ключ передаётся в методы SDK явно и не мутирует
  `os.environ`; `lifecycle` передаётся только если сигнатура `create` его
  объявляет, а `TypeError` внутри `create` не повторяет создание песочницы.
- `routing.py` — `SandboxWorkspaceBackend`: делегирует файловые операции и
  `execute` выбранной песочнице; при сбое `ensure` переводит разговор в
  `StateBackend` и возвращает честную ошибку `execute`, не запуская shell на
  хосте. Ошибки уже открытой сессии не подменяются VFS молча.
- `factory.py` — `build_sandbox_workspace()`: probe провайдера; при
  `fallback_to_vfs=true` недоступность даёт `backend=None` (обычный VFS), а
  `SandboxCleanupService` удаляет workspace-ы при удалении аккаунта.

## Сборка и скиллы

`build_agent_backend(workspace_backend=..., artifacts_root=...)` всегда монтирует
`/skills/` в `PackagedSkillsBackend` отдельным маршрутом `CompositeBackend`, а
offload/summarization уводит в `/workspace/.sisyphus` (read-only root контейнера
не принял бы запись в `/conversation_history`). Поэтому сбой sandbox на этапе
сборки или в рантайме не лишает агента скиллов. При активном
sandbox composition root расширяет capabilities продуктовых агентов до
`filesystem_mode='all'` и `allow_shell_execute=True`, добавляет инструкцию про
`/workspace` и передаёт тот же backend саб-агентам, сохраняя их собственные
ограничения (ревьюер остаётся read-only).

## Data-пакеты, документы, web и sandbox-воркеры

Образ `deploy/sandbox/Dockerfile` ставит pinned data/document/browser-пакеты
(`pandas`, `numpy`, `pyarrow`, `openpyxl`, `duckdb`, `matplotlib`, `pypdf`,
`PyYAML`, `requests`, `pytest`, `playwright`) и системные `git`, `nodejs`, `npm`,
`libatomic1`; Chromium ставится через `playwright install --with-deps chromium`
в `/opt/playwright` (`PLAYWRIGHT_BROWSERS_PATH`). Контейнер работает с сетью
`none`, поэтому доустановка в рантайме невозможна, а браузерные e2e-тесты
запускаются только против локальных файлов/фикстур.

При активном sandbox composition root подключает subagent-only воркеров к
продуктовым спекам и передаёт им тот же backend: `code_worker` получает
`filesystem_mode='all'`, `allow_shell_execute=True` и инструмент
`run_playwright` (запуск локальных Playwright/pytest-скриптов с Chromium);
`data_analyst` и `doc_analyst` — `filesystem_mode='all'` (пишут отчёт в
`/workspace`) без shell. `integration_worker` с shell и benchmark-only CLI-шимами
`gws`/`gh` подключается только benchmark-wrapper-ом и не попадает в продуктовые
спеки. Data-инструменты (`inspect_dataset`, `query_dataset`, `render_chart`,
`export_table`) привязаны только к `data_analyst`; doc-инструменты
(`extract_document_text`, `search_document`) — только к `doc_analyst`; основные
агенты этих инструментов не получают и делегируют через `task_data_analyst` /
`task_doc_analyst` / `task_integration_worker`. Runner data-инструмента исполняет фиксированный Python-скрипт
в sandbox: читает только файлы `/workspace`, SQL — только `SELECT/WITH` через
DuckDB, пишет только в `/workspace`. Runner doc-инструмента извлекает PDF, DOCX,
PPTX, HTML и текстовые файлы (логи, MD, JSON, YAML, код) и ищет фрагменты с
локаторами `page/line/paragraph/slide`, читая только `/workspace`. Лимиты
извлечения (распакованный объём, PDF-потоки/страницы/символы) задаются в
`src/bootstrap/tools/doc_tools.py` и подставляются в автономный скрипт: ZIP-члены
читаются ограниченно, диапазон страниц применяется до извлечения текста, число
страниц/слайдов ограничено, текст читается не целиком. Успешные
envelope обоих toolset-ов несут `provenance.trust_level='untrusted_data'`;
`render_chart`/`export_table` классифицированы как `side-effect`, но исключены
из HITL как запись только в sandbox, а не в канонические данные.

## Локальный запуск и эксплуатация

- `make sandbox-up` — собрать `deploy/sandbox/Dockerfile` в
  `sisyphus-sandbox:local` и проверить Docker/E2B probe.
- `make up` при `SANDBOX_ENABLED=true` вызывает ту же подготовку best-effort:
  её сбой печатает предупреждение, стек стартует, worker собирает VFS со
  скиллами.
- `make sandbox-prune` — явное удаление всех управляемых контейнеров/volume-ов
  Docker или сохранённых E2B-песочниц. Обычный `make down` их не удаляет:
  workspace переживает рестарт стенда.
- Бенчмарк-адаптер использует те же `build_sandbox_workspace`,
  `build_agent_backend` и `workspace_scope`: на каждый trial достаточно задать
  уникальный `conversation_id`, не смешивая песочницы между trials.

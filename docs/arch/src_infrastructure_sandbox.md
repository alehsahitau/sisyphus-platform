# src/infrastructure/sandbox — опциональный материализованный workspace

Sandbox подменяет VFS (`StateBackend`) у продуктовых агентов только при
`SANDBOX_ENABLED=true` в локальном профиле и в бенчмарках. В production флаг
остаётся fail-closed запрещённым: `SandboxConfig.check_invariants()` и
`build_sandbox_workspace()` отклоняют `SANDBOX_ENABLED=true` при `APP_ENV=prod`,
пока не закрыты явные блокеры безопасного production-исполнения.

## Production-политика и явные блокеры

Включение sandbox в production запрещено до подтверждения всех условий
изоляции, хранения и эксплуатации:

1. **Изолированный daemon/топология:** `compose.prod-like.yml` и прикладные
   образы не содержат выделенного rootless/remote Docker daemon для sandbox;
   проброс хостового `/var/run/docker.sock` в worker эквивалентен root на хосте
   и запрещён.
2. **Изоляция ядра (OCI runtime):** стандартный `runc` делит ядро хоста;
   для production требуется подтверждённый runtime с изоляцией ядра
   (`runsc`/gVisor или `kata*`), зарегистрированный в целевом daemon и
   проверенный на стенде.
3. **Квота диска на volume:** стандартный `local`-драйвер Docker volumes не
   гарантирует переносимую per-volume квоту диска без отдельной настройки
   файловой системы/storage-драйвера и проверки на целевом хосте.
4. **Неподтверждённый внешний провайдер (`e2b`):** SDK `e2b` не входит в
   runtime-зависимости, внешние сетевые ограничения нельзя подтвердить офлайн,
   а локальный JSON состояния (`logs/sandbox/e2b-sessions.json`) не подходит
   для multi-replica production worker'ов.

Оценка готовности конфигурации и (опционально) локального Docker daemon
выполняется без изменения fail-closed запрета через
`evaluate_production_readiness()` и CLI `scripts/ops/sandbox_ops.py readiness`.

## Границы

- `settings.py` — `SandboxConfig` (`SANDBOX_`): провайдер, лимиты, образ,
  `docker_bin` (`SANDBOX_DOCKER_BIN`, пусто — поиск в PATH), опциональный
  `docker_runtime` (`--runtime`), E2B-ключ (`SecretStr`), `fallback_to_vfs`,
  `workspace_ttl_sec`, `max_workspaces_per_user`, `max_total_workspaces`,
  `max_file_bytes`, `tmpfs_size_mb`. Валидаторы отклоняют пустые/инъекционные
  идентификаторы (`image`, `container_prefix`, `docker_runtime`), невалидный
  формат `memory_limit`, а также ограничивают верхние пороги квот.
- `contracts.py` — `WorkspaceKey` (только хеши `conversation_hash`/`user_hash`),
  `WorkspaceProvider`, иерархия ошибок (`SandboxUnavailableError`,
  `SandboxPolicyError`, `SandboxOwnershipError`, `SandboxQuotaExceededError`),
  DTO инвентаризации и очистки (`WorkspaceInventoryItem`, `CleanupReport`).
- `context.py` — `workspace_scope(conversation_id, user_id)` и fallback на
  `thread_id`/`user_id` из LangGraph-конфига. Один скомпилированный граф
  обслуживает много разговоров, поэтому backend выбирает песочницу по
  контексту вызова, а не хранит её в конструкторе.
- `docker.py` (+ вспомогательные `docker_cli.py`, `docker_posture.py`) —
  `DockerWorkspaceProvider` и `DockerSandboxBackend(BaseSandbox)`:
  per-conversation контейнер + named volume, только хеши id в именах/метках,
  путь к Docker CLI из `SandboxConfig.docker_bin` (не из сырого env),
  детерминированный `--network none`, `--read-only`,
  `--tmpfs /tmp:rw,noexec,nosuid,nodev,size=<mb>m`, `--cap-drop ALL`,
  `--security-opt no-new-privileges:true`, `--ipc private`, `--memory` +
  `--memory-swap` (запрет неограниченного swap), `--cpus`, `--pids-limit`,
  non-root UID `1000:1000`, метки TTL (`created_at`/`expires_at`). При
  повторном `ensure()` выполняется fail-closed проверка posture существующего
  контейнера (`NetworkMode`, `ReadonlyRootfs`, `Privileged`, `CapDrop`,
  отсутствие `CapAdd`/`Devices`/`Binds`, `PidMode`/`IpcMode`/`UTSMode`/
  `UsernsMode`, отсутствие `unconfined` в `SecurityOpt`, точное совпадение
  образа и `Mounts` с единственным ожидаемым volume, лимиты `Memory`/
  `MemorySwap`/`NanoCpus`/`PidsLimit` не слабее заданных) и совпадения
  владельца (`user_hash`); ослабленный/с дрейфом конфигурации или legacy-контейнер
  без валидной метки `expires_at` отклоняется `SandboxPolicyError` при `ensure()`
  до запуска `reap` (`reap_expired()` / `sandbox_ops.py reap`), чужой владелец —
  `SandboxOwnershipError`, а валидный просроченный контейнер удаляется вместе с
  volume и пересоздаётся. Перед созданием контейнера дополнительно проверяется
  существующий volume (метки `managed`, `user_hash`, `expires_at`): чужой
  volume даёт `SandboxOwnershipError`, ошибка/таймаут `volume inspect` (не
  `No such volume`) завершается fail-closed `SandboxUnavailableError` без
  `volume create`/монтирования/`volume rm`, невалидный/просроченный volume
  пересоздаётся только после подтверждённого удаления. Перед созданием нового workspace запускается
  очистка просроченных (`reap_expired()`), затем проверяются квоты
  `max_total_workspaces` и `max_workspaces_per_user`. `remove_user`/`prune`/
  `_remove_unlocked` работают fail-closed (ошибки Docker пробрасываются, а не
  глотаются), все lifecycle-вызовы `docker` имеют таймаут (по умолчанию 30 с).
  `upload_files`/`download_files` ограничиваются поддеревом `workspace_dir` и
  `max_file_bytes` (для `upload_files` допускается узкий префикс
  `/tmp/.deepagents_edit_*`, необходимый `deepagents` для крупных правок);
  `download_files` (`head -c <limit+1>`) и `execute()` ограничивают объём
  данных до буферизации в памяти хоста, зажимают `timeout` сверху значением
  `command_timeout_sec` и никогда не запускают shell на хосте.
- `e2b.py` — опциональный `E2BWorkspaceProvider`: ленивый импорт `e2b`
  (`uv add e2b` или отдельное окружение бенчмарка), Firecracker-песочницы,
  состояние `conversation_hash → {sandbox_id, user_hash, created_at, expires_at, network_off}`
  в `logs/sandbox/e2b-sessions.json` (сырые id не пишутся), проверка владельца
  (`SandboxOwnershipError`), квоты и TTL-очистка (`reap_expired()`, legacy-записи
  без `expires_at` считаются просроченными), ограничение путей `workspace_dir`
  (+ `/tmp/.deepagents_edit_*` на upload) и `max_file_bytes`. `allow_internet_access=False`
  передаётся fail-closed: если установленный SDK не принимает этот аргумент
  или `_connect` не подтверждает `network_off`, провайдер бросает
  `SandboxPolicyError`. Ошибка `_kill()` не затирает запись состояния и не
  считает песочницу удалённой. API-ключ передаётся в методы SDK явно и не
  мутирует `os.environ`; `lifecycle` передаётся только если сигнатура `create`
  его объявляет, а `TypeError` внутри `create` не повторяет создание песочницы.
- `routing.py` — `SandboxWorkspaceBackend`: делегирует файловые операции и
  `execute` выбранной песочнице; проверяет владельца в кэше сессий,
    инвалидирует истёкшие сессии и при активном `task_scope` запрещает VFS
    fallback, проверяя пути файловых операций по корням задачи, а `execute`
    для не-исключительного scope допускает только команды из рабочего каталога
    задачи. При сбое доступности (`SandboxUnavailableError`) и включённом
    `fallback_enabled` переводит разговор в `StateBackend` и возвращает честную
    ошибку `execute`, не запуская shell на хосте; нарушения владения
    (`SandboxOwnershipError`) и политики изоляции (`SandboxPolicyError`) никогда
    не подавляются VFS fallback-ом. Ошибки уже открытой сессии не подменяются
    VFS молча.
  - `task_scope.py` — `TaskScope`, `task_scope(...)`/`bind_task_scope(...)` и
    `current_task_scope()`: изоляция путей фоновых задач через `ContextVar`.
    `workspace_access='artifacts'` читает `/workspace`, но пишет только в
    `/workspace/tasks/{task_id}/`; `exclusive` пишет во весь workspace; `none`
    только читает. Scope проверяет `task_id` (пустой/небезопасный — ошибка),
    нормализует путь и запрещает управляющие символы, `..`, обратный слэш, NUL,
    абсолютный путь вне корня и кодированные обходы (включая двойное
    кодирование и смешанные разделители). Sandbox-путь — сырая POSIX-строка без
    URL-декодирования: `%2e%2e` не является сегментом `..`, но отклоняется
    fail-closed; проверка лексическая, реальный путь после `Path.resolve`
    (symlink/junction escape) проверяют sandbox-runners.
    `TaskScope.from_task(task, workspace_dir=...)` собирает scope из строки
    задачи и разговора родителя. Вне scope поведение инструментов и backend-а
    прежнее.
  - `workspace_guard.py` — `WorkspaceWriteGuardPort`, in-memory guard и
    `PinnedWorkspaceWriteGuard`: пока активен эксклюзивный воркер разговора,
    запись родителя получает `workspace_busy`, чтение — пометку о меняющихся
    файлах; воркер с тем же `task_id` пишет свободно. Guard привязывается к
    запуску через `ContextVar`, `SandboxWorkspaceBackend` проверяет его до
    файловых операций и shell.
  - `task_workspace.py` и `executor_workspace.py` — резолвер `SubagentTask` по
    `run_id`/скрытому разговору/владельцу и сборка `WorkspaceBinding`; исполнитель
    привязывает workspace родителя, `TaskScope`, guard записи и удерживает
    эксклюзивную запись на время дочернего запуска. Запуск `subagent` без задачи
    или с чужим владельцем отклоняется fail-closed (`sandbox_unavailable`), а
    второй эксклюзивный писатель — `workspace_busy`.
  - `readiness.py` — `evaluate_production_readiness()`, `SandboxReadinessReport`,
    `SandboxReadinessCheck`, `ReadinessStatus`: детерминированная проверка
    production-готовности конфигурации и опционально локального Docker daemon
    (без внешних сетевых вызовов) с явным перечнем блокеров.
  - `factory.py` — `build_sandbox_workspace()`: defense-in-depth проверка
    production-запрета и probe провайдера; при `fallback_to_vfs=true` вне prod
    недоступность даёт `backend=None` (обычный VFS), а `SandboxCleanupService`
    удаляет workspace-ы пользователя (`delete_user_workspaces`), разговора
    (`delete_workspace`) и истёкшие по TTL (`reap_expired_workspaces`).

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
`data_analyst` и `doc_analyst` — `filesystem_mode='all'` без shell; в
`task_scope` они читают workspace родителя, а пишут только в
`/workspace/tasks/{task_id}/`, что проверяют и typed-инструменты, и
`SandboxWorkspaceBackend` (включая файловые инструменты). `integration_worker` с shell и benchmark-only CLI-шимами
`gws`/`gh` подключается только benchmark-wrapper-ом и не попадает в продуктовые
спеки. Data-инструменты (`inspect_dataset`, `query_dataset`, `render_chart`,
`export_table`) привязаны только к `data_analyst`; doc-инструменты
(`extract_document_text`, `search_document`) — только к `doc_analyst`; основные
агенты этих инструментов не получают и делегируют через `start_async_task` с
типами `data_analyst` / `doc_analyst` / `integration_worker`. Runner
data-инструмента исполняет фиксированный Python-скрипт
в sandbox: читает только файлы разрешённого workspace, SQL — только `SELECT/WITH`
через DuckDB, пишет только в разрешённый корень (в `task_scope` — в каталог
задачи); runner дополнительно проверяет реальный путь после `resolve`, поэтому
symlink/junction за корень отклоняется. Runner doc-инструмента извлекает PDF,
DOCX, PPTX, HTML и текстовые файлы (логи, MD, JSON, YAML, код) и ищет фрагменты
с локаторами `page/line/paragraph/slide`, читая только разрешённый workspace и
проверяя реальный путь аналогично. Лимиты
извлечения (распакованный объём, PDF-потоки/страницы/символы) задаются в
`src/bootstrap/tools/doc_tools.py` и подставляются в автономный скрипт: ZIP-члены читаются
ограниченно, диапазон страниц применяется до извлечения текста, число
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
- `uv run python scripts/ops/sandbox_ops.py readiness [--probe-daemon] [--json]`
  — read-only проверка production-готовности конфигурации и (опционально)
  локального Docker daemon с явным перечнем блокеров; возвращает код `1`,
  пока действует fail-closed запрет или не закрыты блокеры.
- `uv run python scripts/ops/sandbox_ops.py inventory [--env-file <path>] [--json]`
  — инвентаризация управляемых workspace (только хеши id, статус running, TTL и
  квоты). Без `--env-file` операционные подкоманды (`inventory`, `reap`,
  `cleanup-user`) читают конфигурацию через `SandboxConfig.load()`
  (`environment/.env.local` + TOML + env); для cron/отдельного стенда передавайте
  `--env-file` явно.
- `uv run python scripts/ops/sandbox_ops.py reap [--dry-run] [--env-file <path>] [--json]`
  — детерминированная очистка истёкших по TTL (и legacy без `expires_at`)
  контейнеров/volume-ов/сессий без затрагивания активных workspace.
- `uv run python scripts/ops/sandbox_ops.py cleanup-user --user-id <id> [--env-file <path>] [--json]`
  — точечная очистка workspace конкретного владельца без затрагивания других
  пользователей и без вывода сырого `user_id`.
- Бенчмарк-адаптер использует те же `build_sandbox_workspace`,
  `build_agent_backend` и `workspace_scope`: на каждый trial достаточно задать
  уникальный `conversation_id`, не смешивая песочницы между trials.

## Известные ограничения и координация

- **Квоты в multi-worker режиме:** проверка `max_total_workspaces` и
  `max_workspaces_per_user` сериализуется per-process lock-ом; между
  несколькими независимыми worker-процессами возможно TOCTOU-окно до внедрения
  общего координатора/advisory lock.
- **Периодическая очистка в рантайме:** `reap_expired()` вызывается при
  создании нового workspace и по расписанию через `scripts/ops/sandbox_ops.py reap`
  (cron/systemd timer); до подключения фонового reaper-цикла в `src/bootstrap/`
  просроченные контейнеры продолжают работать до следующего `create` или вызова CLI `reap`.
- **Повторное подключение к legacy/drifted контейнерам и E2B:** контейнеры без
  `expires_at` или с расхождением posture отклоняются `SandboxPolicyError` при
  `ensure()` до явной очистки через `reap`; в E2B при сбое `_connect` к активной
  непросроченной сессии провайдер бросает `SandboxUnavailableError` и сохраняет
  `sandbox_id` в state, не создавая дублирующую песочницу.

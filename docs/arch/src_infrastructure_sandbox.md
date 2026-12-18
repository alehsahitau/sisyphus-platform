# src/infrastructure/sandbox — опциональный материализованный workspace

Sandbox подменяет VFS (`StateBackend`) у продуктовых агентов только при
`SANDBOX_ENABLED=true` в локальном профиле и в бенчмарках. В production флаг
запрещён: `SandboxConfig.check_invariants()` не даёт включить контур без
отдельного решения по изоляции и хранению.

## Границы

- `settings.py` — `SandboxConfig` (`SANDBOX_`): провайдер, лимиты, образ,
  E2B-ключ (`SecretStr`), `fallback_to_vfs`.
- `context.py` — `workspace_scope(conversation_id, user_id)` и fallback на
  `thread_id`/`user_id` из LangGraph-конфига. Один скомпилированный граф
  обслуживает много разговоров, поэтому backend выбирает песочницу по
  контексту вызова, а не хранит её в конструкторе.
- `docker.py` — `DockerWorkspaceProvider` и `DockerSandboxBackend(BaseSandbox)`:
  per-conversation контейнер + named volume, только хеши id в именах/метках,
  сеть `none`, read-only rootfs, tmpfs `/tmp`, `cap-drop ALL`,
  `no-new-privileges`, non-root UID 1000. Volume переживает пересоздание
  контейнера и рестарт worker; `/workspace` — материализованный корень.
- `e2b.py` — опциональный `E2BWorkspaceProvider`: ленивый импорт `e2b`
  (`uv add e2b` или отдельное окружение бенчмарка), Firecracker-песочницы,
  состояние `conversation_hash → sandbox_id` в
  `logs/sandbox/e2b-sessions.json` (сырые id не пишутся), pause/auto-resume при
  поддержке SDK.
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

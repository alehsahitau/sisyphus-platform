# Reflex UI: workspace, чат, история и HITL (`src/ui_reflex/`)

> Тонкий презентационный адаптер поверх application-контрактов.
> `reflex==0.12.1` импортируется только здесь; конфигурация — корневой
> `rxconfig.py`. UI исполняет граф **только через** durable worker: единственный
> путь доставки событий — журнал `app.run_events` (D2).

```text
src/ui_reflex/
├── app.py                 # rx.App (html_lang, global style токенов), страницы и on_load
├── run.py                 # legacy/--prebuilt запуск, --build-only prod-сборка + manifest
├── auth/                  # HTTP-граница сессии и серверный principal
│   ├── routes.py          # ASGI-роуты `/auth/*`: HttpOnly-cookie, CSRF, `build_auth_app`
│   ├── body_limit.py      # политика pre-read JSON-тела `/auth/*` (32 КиБ)
│   ├── principal_scope.py # единый namespaced-ключ проверенного principal в scope
│   ├── bearer.py          # ASGI-барьер `Authorization: Bearer` для `/api/v1`
│   ├── http.py            # общие cookie/CSRF/error-хелперы для auth и api
│   ├── components.py      # формы входа, регистрации и сброса пароля
│   └── state.py           # PrincipalState: cookie-сессия, login/logout
├── api/                   # HTTP API v1 (`Mount('/api/v1')` в `auth_app`)
│   ├── router.py          # READ_ROUTES/WRITE_ROUTES, build_api_app, ленивый api_app
│   ├── auth.py            # cookie-сессия, CSRF и `PRINCIPAL_SCOPE_KEY` для W3
│   ├── errors.py          # единый формат ошибок, forbidden → 404
│   ├── dto.py             # сериализаторы с allow-list полей
│   ├── limits.py          # лимит JSON-тела и размеры страниц
│   ├── rate_limit.py      # per-user in-process лимитер и 429
│   ├── middleware.py      # политика лимита тела, `no-store`, DEBUG-событие запроса
│   ├── reads.py           # обработчики read-эндпоинтов
│   ├── stream.py          # SSE `GET /runs/{id}/stream`: owner-scoped журнал запуска
│   ├── tokens_routes.py   # POST/GET `/tokens`, DELETE `/tokens/{id}`
│   ├── view.py            # сборка view-модели разговора для тонких клиентов
│   └── writes/            # POST: turns, очередь, steer, cancel, decision, background-tasks, webhooks
├── runtime/               # рантайм-обвязка Reflex
│   ├── framework_config.py    # CORS-allowlist и effective-проверка
│   ├── body_limit.py      # BodyLimitMiddleware/BodyLimitPolicy: единая таблица лимитов тела
│   ├── loop.py            # SelectorEventLoop Uvicorn: восстановление self-pipe на Windows
│   ├── prebuilt.py        # content-fingerprint manifest и file lock prod-сборки
│   ├── static_cache.py    # Cache-Control для `/assets`, HTML, `/_upload`, `/share`, `/auth`
│   ├── upload_guard.py    # политика лимита тела `/_upload` до парсинга multipart
│   ├── wake_bus.py        # процессный WakeBus: signal/wait/clear по client_token
│   ├── notify_runtime.py  # статус LISTEN/NOTIFY disabled/active/degraded и reconcile-интервал
│   └── pg_notify_listener.py # прямой LISTEN/NOTIFY: HMAC-каналы, debounce и fan-out
├── charts/                # безопасные данные графиков ответа
│   └── plotly_spec.py     # разбор/sanitizer/лимиты fenced `plotly` без скриптов и внешних URL
├── chat/                  # чат и просмотр по ссылке
│   ├── conversation.py    # ConversationCore (mixin): accept/poll/HITL/cancel/очередь одного диалога
│   ├── surface_hooks.py   # SurfaceHooksMixin: capability-флаги и хуки хода поверхности диалога
│   ├── approval_forms.py  # ApprovalFormsMixin: причина отказа и состояние форм HITL
│   ├── attachments_state.py # ChatAttachmentsState: вложения черновика (txt/md/csv/docx/pdf)
│   ├── attachments_ui.py  # UI вложений черновика: поповер, превью, снятие, ошибки
│   ├── background_tasks.py # BackgroundTasksMixin: карточки фоновых задач саб-агентов в доке чата
│   ├── citation_state.py  # CitationDrawerMixin: ленивая загрузка деталей citation и transient-поля шторки
│   ├── compact_draft.py   # директива `/compact [focus]` и черновик ручного сжатия контекста
│   ├── components_citations.py # Evidence Drawer: controlled Radix-шторка одной поверхности чата
│   ├── components_rewrite.py # диалог переписывания последней реплики
│   ├── drafts.py          # черновики композера по разговорам (JSON-карта в состоянии сессии)
│   ├── rewrite.py         # RewriteMixin: доступность и отправка StartForkedTurnCommand(rewrite_last=True)
│   ├── history_rows.py    # строки истории/сообщений с citations после reload
│   ├── state.py           # ChatState: маршрут, история, ссылки и каталог моделей основного чата
│   ├── support_state.py   # SupportChatState: диалог поддержки и признак открытого виджета
│   ├── activity_state.py  # ActivityTraceMixin: ленивый полный след шагов (ActivityUiState — совместимость)
│   ├── agents.py          # каталог продуктовых агентов для стартового экрана
│   ├── components.py      # фасад секций чата: чат, HITL, история, лента, панель, поддержка
│   ├── components_activity.py  # строки действий, субагенты, группы шагов, статус хода
│   ├── components_activity_preview.py # безопасные превью шагов (memory/page/document/text)
│   ├── components_activity_rows.py    # строки и `<details>` группы шагов
│   ├── components_approvals.py # HITL-карточки, квитанции и док решений
│   ├── components_background_tasks.py # док фоновых задач над композером
│   ├── components_history.py   # список/шторка истории разговоров
│   ├── components_messages.py  # пузырь сообщения, оценки, рассуждения
│   ├── components_panel.py     # панель чата, шапка, лента, инспектор, доки
│   ├── components_support.py   # лаунчер и плавающий виджет поддержки
│   ├── composer.py        # общий композер: поле хода, параметры, вложения, отправка
│   ├── composer_actions.py # скрепка/микрофон и `ComposerContextState`
│   ├── welcome.py         # стартовый экран пустого чата: сценарии и переключатель при нескольких агентах
│   ├── tool_preview.py    # раскрываемое превью аргументов и результата tool-вызова в «Истории»
│   ├── follower.py        # RunFollower: polling policy с инжектируемыми clock/sleep/port
│   ├── follow.py          # порт `RunFollower` и фоновая петля опроса журнала
│   ├── fork_groups.py     # карточки ForkAdvisor/SpeculativeFork: проекция, загрузка, действия владельца
│   ├── sharing_flag.py    # признак доступности шаринга в UI (настройка [sharing].enabled)
│   ├── watcher.py         # ConversationWatcher: чистая петля state-endpoint и триггеры
│   ├── watch.py           # порт watcher'а: state-запрос, карточки, attach и поколения
│   ├── watch_state.py     # изменения состояния live-sync: история, карточки, поток
│   ├── hitl.py            # HITL-решение чата и продолжение запуска
│   ├── outbox.py          # очередь активного запуска: постановка, outbox и немедленная доставка
│   ├── models.py          # каталог моделей, выбор модели и разбор провайдера
│   ├── wire.py            # публикация `timeline`/`streaming_text` и скаляров без лишних присваиваний
│   ├── feedback.py        # оценки ответов: чтение, переключение и снятие
│   ├── share_state.py     # SharedChatState: read-only просмотр по ссылке
│   └── share_components.py    # страница `/share/<token>` без композера и действий
├── workspace/             # WorkspaceState, навигация, логика разделов и компоненты
│   ├── state.py           # WorkspaceState: разделы, HITL-переходы и общий notice
│   ├── state_helpers.py   # mixin хелперов WorkspaceState: загрузчики, сбросы, principal
│   ├── docs_state.py      # DocsState: справка, выбор и текст документа
│   ├── derivations.py     # чистые фильтры и разбиения загруженных окон без Reflex
│   ├── goals_state.py     # GoalsState: цели, форма, poll и решения
│   ├── notifications_state.py  # NotificationsState: колокольчик, unread, polling
│   ├── memory_state.py    # MemoryState: файлы, история, inbox, скиллы, куратор и паузы
│   ├── mcp_state.py       # McpState: серверы, инструменты и статус ключа (token_configured/token_hint)
│   ├── llm_state.py       # LlmSettingsState: провайдеры, каталог и статус ключа (key_configured/key_hint)
│   ├── automations_state.py # AutomationsState: триггеры владельца и диалог настройки
│   ├── context_state.py   # ContextInspectorState: usage/compaction инспектора контекста
│   ├── cli_tokens_state.py # CliTokensState: CLI-токены, одноразовый показ и отзыв
│   ├── research_state.py  # ResearchTasksState: фоновые исследования, статус и результат
│   ├── runs_state.py      # RunsState: запуски, разговоры, очередь и решения
│   ├── support.py         # общий principal/locale-helper для workspace-стейтов
│   ├── confirmation.py    # единое подтверждающее слово разрушающих действий
│   ├── navigation.py      # единый реестр разделов, производные карты, route builders и разбор URL
│   ├── pages/             # page-callable на раздел: route-level split Vite-чанков без общего workspace_page
│   ├── components/        # UI-слой: строители компонентов по разделам
│   │   ├── __init__.py    # реэкспорт строителей компонентов workspace
│   │   ├── helpers.py     # уведомление, пустое состояние, строка «параметр — значение»
│   │   ├── shell.py       # фасад секций оболочки
│   │   ├── shell_chrome.py     # бренд, шапка, рейл, мобильное меню
│   │   ├── shell_navigation.py # пункты рейла, группы, скрытые якоря
│   │   ├── shell_pages.py      # диспетчер разделов, вход, boot-кадр
│   │   ├── shell_profile.py    # меню аккаунта в футере рейла (имя файла — контракт)
│   │   ├── today.py       # «Сегодня»: слоган, композер, продолжение работы, активность, workstreams
│   │   ├── inspector.py   # правая панель чата: три вкладки — план, действия, параметры
│   │   ├── goals.py       # «Цели»: карточка цели, статус, бюджет, решение
│   │   ├── research.py    # «Исследования»: фоновые задачи, статус и результат
│   │   ├── review.py      # «Проверка»: объект, основание, область действия и решение
│   │   ├── notifications.py # колокольчик и список уведомлений
│   │   ├── memory.py      # «Память»: управление, вкладки, файлы/редактор, inbox, куратор
│   │   ├── memory_history.py # история ревизий, diff и подтверждение отката
│   │   ├── memory_skills.py  # список и форма пользовательских скиллов
│   │   ├── memory_skill_fields.py # общие поля формы скилла/предложения
│   │   ├── memory_skill_proposals.py # предложения куратора скиллов, diff и ручной запуск
│   │   ├── mcp.py         # «Подключения»: серверы, инструменты, статус ключа
│   │   ├── history.py     # «История»: разговоры, запуски, решения
│   │   ├── settings.py    # фасад секций настроек и справки
│   │   ├── settings_appearance.py # тема, палитра, язык
│   │   ├── settings_common.py     # навигация, секция, поле, definition
│   │   ├── settings_data.py       # горячие клавиши, данные/удаление, диагностика
│   │   ├── settings_docs.py       # раздел «Документация»
│   │   ├── settings_layout.py      # компоновка экрана настроек
│   │   ├── settings_llm.py         # модели и ключи провайдеров
│   │   ├── settings_tokens.py      # CLI-токены
│   │   └── automations.py # «Автоматизации» в настройках: список, статус и диалог формы
│   └── sections/          # логика разделов без Reflex-событий
│       ├── __init__.py
│       ├── approvals.py   # HITL-решения и повтор resume
│       ├── automations.py # автоматизации: проекция строк, пресеты расписания и CRUD trigger_service
│       ├── automations.py # автоматизации: проекция строк, пресеты расписания и CRUD trigger_service
│       ├── docs.py        # UI-адаптер справки: вызовы `application/support/docs.py`
│       ├── errors.py      # безопасные тексты ошибок и причин деградации
│       ├── goals.py       # цели: загрузка, создание, запуск и решение
│       ├── history.py     # очередь, запуски и решения
│       ├── lifecycle.py   # удаление разговора и аккаунта
│       ├── mcp.py         # read-модель и мутации MCP без секретов
│       ├── memory.py      # вкладки памяти: файлы, история, inbox, куратор, паузы и notice
│       ├── memory_skills.py # CRUD пользовательских скиллов
│       ├── memory_skill_proposals.py # предложения куратора скиллов, polling и ручной запуск
│       ├── memory_view.py # MemoryStateView и доступ к MemoryUiFacade
│       ├── notices.py     # итог загрузки раздела: объяснение состояния или очистка
│       ├── notifications.py # уведомления: чтение, счётчик и отметка прочитанных
│       ├── research.py    # исследования: список, запуск, отмена и результат
│       ├── tokens.py      # CLI-токены: список, одноразовый показ и отзыв
│       └── settings.py    # каталог и мутации LLM-провайдеров без ключей
├── blocks/                # композиции, общие для двух экранов
│   ├── charts.py          # plotly_chart: интерактивный график `rx.plotly.cartesian` без HTML/скриптов
│   ├── chat.py            # реплика ленты и действия ответа без `ChatState`
│   ├── citations.py       # чипы источников ответа и подписи статусов без импорта состояний
│   ├── conversations.py   # строка разговора: сайдбар чата и «История»
│   ├── proposals.py       # HITL/proposal-карточки: diff, формы причины отказа, действия, ссылка на проверку
│   └── starters.py        # плитка-сценарий: кнопка подсказки на стартовом экране чата
├── components/            # общие компоненты
│   └── time.py            # iso_moment/timestamp/absolute_title: ISO → момент клиента
├── design/                # адаптеры оформления (без импорта состояния/контейнера)
│   ├── anchor_nav.py      # локальная якорная навигация: рельс секций и строка ссылок
│   ├── appearance.py      # THEME_OPTIONS, кнопки/сегменты темы и схемы оформления
│   ├── badges.py          # статусные бейджи и пары токенов тона
│   ├── buttons.py         # icon_button: aria-label из каталога, размер, токены
│   ├── dialogs.py         # подтверждающие диалоги
│   ├── focus.py           # focus_outline: одно кольцо фокуса на все компоненты
│   ├── fonts.py           # FONT_SANS и шрифтовая стека
│   ├── headings.py        # eyebrow/page_title/page_lead/section_title
│   ├── layout.py          # BRAND/LAYOUT/SIZES/ICONS/BORDERS/FOCUS/LAYERS/MOTION/RADII/TYPE/SPACE
│   ├── links.py           # link_button: ссылка с видом кнопки одним `<a>`
│   ├── markdown.py        # стили и component_map для ответов ассистента
│   ├── metadata.py        # document_head/page_meta: иконки, manifest, theme-color, OG/Twitter
│   ├── notices.py         # notice_tone/tone_pair: тон inline-сообщений
│   ├── surfaces.py        # рецепты поверхностей карточек и общий скелетон загрузки
│   ├── tiles.py           # icon_tile: плитка-иконка
│   ├── tokens.py          # TOKENS/ELEVATION: ссылки var(--sis-*)
│   └── theme.py           # build_theme, token_style, shadow_style, motion_style, page_background_css
├── i18n/                  # локализация RU/EN: адаптер каталога, plural(), даты, коды ошибок
│   ├── catalog/           # установка валидированного каталога в src.application.i18n, KEYS, LOCALES
│   ├── state.py           # I18nState: зеркало локали и словарь подписей
│   ├── dates.py           # форматирование дат с явными месяцами
│   ├── plural.py          # числовые формы RU/EN
│   └── errors.py          # translate_error(code, locale) с RU-фолбэком
├── projection/            # правила отображения без Reflex: редуктор, статусы, типы, workspace
│   ├── __init__.py        # реэкспорт ChatView, run_activity_view, статусов и workspace-views
│   ├── chat.py            # ChatView: события запуска → сообщения, действия, HITL-итоги
│   ├── chat_activity.py   # activity-mixin: строки шагов, субагенты, сводки и объявления
│   ├── activity_preview.py # безопасные превью шагов из tool.detail без JSON/ID/query
│   ├── background_tasks.py # проекция фоновых задач: статусы, агент, длительность, результат
│   ├── context.py         # проекция инспектора контекста: usage, пороги и compaction
│   ├── chat_common.py     # константы строк (ACTIVITY_LIMIT=3), карты статусов и исходов
│   ├── chat_format.py     # форматирование строк ленты, сводок и терминальных сообщений
│   ├── status.py          # статусы запуска/соединения, тона и подписи
│   ├── types.py           # общие структуры проекции (карточка субагента)
│   └── workspace.py       # запуски, MCP, память, решения и ссылки
```

Справка читается не из UI-модуля, а из общего прикладного сервиса
`UserDocsService` (`src/application/support/docs.py`) через порт
`DocsCatalogPort`; дисковый адаптер `FileDocsCatalog` живёт в
`src/infrastructure/support/user_docs.py`, а контейнер отдаёт UI поле
`user_docs_service`. UI-адаптер — `src/ui_reflex/workspace/sections/docs.py`
(функции представления) и `src/ui_reflex/workspace/docs_state.py` (`DocsState`,
события документации). Контракт —
`tests/unit/application/support/test_docs_catalog.py`; запрет файлового I/O в
application — `tests/contract/test_application_no_file_io.py`; UI-граница —
`tests/unit/ui_reflex/test_settings_profile_docs_layout.py`.

## Граница с контейнером

UI получает из `AppContainer` только прикладные операции: use cases, запросы и
сервисы. Репозитории, `PersistenceHandle`, политики, кэш графов и Secret Vault
(репозиторий/шифр) — внутренние детали: их чтение пришлось бы повторять в CLI и
API, а изменение MCP-каталога — синхронизировать вручную. Диагностика режима и
флагов приходит `GetRuntimeStatusQuery`, изменение MCP-каталога —
`UserMCPChangeService` (сброс кэша графов и отзыв секрета в Vault внутри
сценария).
Голосовой ввод получает `transcription_service` —
`SpeechTranscriptionService` (`max_audio_bytes` и `transcribe`), поэтому
`/api/transcribe` не читает `WhisperTranscriber.config`.
Контракт проверяет
`tests/contract/test_clean_architecture_contracts.py::test_ui_reflex_uses_only_application_container_surface`:
он сверяет не только суффикс поля (`_use_case`/`_query`/`_service`), но и
аннотацию в `AppContainer` — поле, доступное UI, обязано быть типом из
`src.application` без `Any` и инфраструктурных/доменных адаптеров.
Файловая память и куратор живут вне UI: UI получает готовые DTO через
`MemoryUiFacade` (`container.memory_ui_service`), ставит ручную задачу куратора
`RequestMemoryCurationUseCase` и читает её статус
`GetMemoryCurationStatusQuery`. Куратор исполняется memory-worker'ом или
unified task-worker'ом, не UI; сам UI не читает S3 и репозитории.

## HTTP API v1 (`src/ui_reflex/api/`)

CLI и будущий HTTP-клиент читают сервер через `Mount('/api/v1')` в routes
`auth_app` — второго приложения и порта нет, `/auth/*` и `/api/transcribe`
работают как раньше.

- **Ленивые приложения:** `api_app` и `auth_app` не строятся на импорте
  модулей. Явные фабрики — `build_api_app(settings=None)` /
  `build_auth_app(api_app=None)`, singleton — `get_api_app()` /
  `get_auth_app()` с `reset_api_app()` / `reset_auth_app()` для тестов;
  прежние имена `api_app`/`auth_app` сохранены через module-level
  `__getattr__` и остаются `Starlette`. Импорт `src.ui_reflex.api` и
  `src.ui_reflex.auth.routes` больше не читает `ApiSettings`. `app.py` по
  контракту Reflex получает готовый `Starlette` в `api_transformer` при
  загрузке приложения, поэтому там `auth_app` создаётся при импорте `app`.

- **Барьер:** cookie-сессия (`auth_service.resolve`) + `X-Sisyphus-CSRF: 1` +
  разрешённый `Origin`/`Sec-Fetch-Site` для **всех** методов, включая GET.
  Проверенный principal кладётся в `scope['state']['sisyphus.api_principal']` —
  это единственная точка стыка с Bearer-middleware W3. Явный `Authorization` без
  principal не откатывается на cookie.
- **Порядок middleware** (`build_api_app`): response → cookie → rate-limit →
  body → routes. `add_middleware` вставляет в начало, поэтому последний
  добавленный — самый внешний; cookie должен стоять снаружи лимитера, иначе
  лимитер не видит пользователя.
- **Ответы:** `Cache-Control: no-store` на всех ответах, включая 4xx/5xx.
  Ошибка — `{'ok': False, 'code', 'message', 'params'?}`; `code` первичен,
  `message` — текст на языке запроса (`locale` query/principal) с RU-fallback
  для неизвестного кода; write-слой и `/api/v1/tokens` используют общий
  `api.errors.request_locale`, поэтому отказ формы, сценария и cookie-барьера
  тоже локализован. `ForbiddenError` в read-слое отображается в тот же
  `404 not_found`, что и отсутствие ресурса.
- **Read-эндпоинты:** `/capabilities`, `/me`, `/citations/detail`,
  `/conversations`, `/conversations/{id}/state`,
  `/conversations/{id}/snapshot`, `/conversations/{id}/messages`,
  `/conversations/{id}/view`, `/runs`, `/runs/{id}`, `/runs/{id}/events`,
  `/runs/{id}/stream`.
  State/snapshot/messages приходят из `GetConversationStateQuery`/
  `GetConversationSnapshotQuery`/`GetConversationMessagesQuery`; комментарии к
  read-модели — [src_application_conversations](src_application_conversations.md).
- **SSE-поток журнала запуска (`GET /runs/{id}/stream`, `api/stream.py`):**
  аутентифицированный owner-scoped Server-Sent Events поверх существующего
  `GetRunSnapshotQuery` без отказа от polling (`GET /runs/{id}/events`,
  `/conversations/{id}/view`). Работает за тем же периметром `/api/v1`
  (Bearer CLI-токен либо cookie + `X-Sisyphus-CSRF: 1` + Origin, per-user
  rate-limit, `Cache-Control: no-store`, `X-Accel-Buffering: no`); principal
  берётся только из проверенного scope. Cookie-клиент использует `fetch`-SSE
  (нативный `EventSource` не передаёт `X-Sisyphus-CSRF`). Начальная валидация
  параметров и проверка владельца выполняются до отправки `200
  text/event-stream`: чужой и неизвестный запуск приводятся к единому JSON
  `404 not_found` без расходящихся `params`, неверные `after_seq`/
  `Last-Event-ID`/`limit` — `422 invalid_command`. Курсор задаётся `after_seq`
  (`>= -1`) и/или заголовком `Last-Event-ID` (при наличии обоих проверяются
  оба, приоритет у `Last-Event-ID` для reconnect); гэпы `seq` сохраняются.
  Каждое событие идёт кадром `id: <seq>`, `event: run.event`, `data: <JSON>`
  через allow-list `dto.serialize_event` (без `user_id`, `thread_id`,
  секретов, `resume_payload`, lease/attempt/`idempotency_key`); при простое —
  комментарий `: heartbeat`. Ограничения: постраничное чтение (`limit` в
  `1..MAX_EVENT_PAGE`, по умолчанию 100), адаптивный backoff polling,
  `StreamAdmissionGate` (`max_concurrent_per_user=4`,
  `max_concurrent_total=128`; переполнение до открытия потока — `429
  too_many_attempts` + `Retry-After`), потолок длительности `300` с, потолок
  `5000` событий на подключение и периодическая перепроверка авторизации
  (`5` с). При дочитывании терминала, лимите, отзыве сессии/токена,
  исчезновении запуска или исчерпании ретраев поток завершается кадром
  `event: stream.end` с полем `reason` (`terminal`, `max_duration`,
  `max_events`, `unauthorized`, `not_found`, `unavailable`) и `reconnect`; слот
  освобождается гарантированно. `HEAD /runs/{id}/stream` после проверки
  доступа возвращает `200 text/event-stream` без тела.
- **Детали citation (`GET /citations/detail?kind=&ref=`):** owner-scoped
  карточка источника для Evidence Drawer через `GetCitationDetailQuery`
  (container-surface `get_citation_detail_query`). Principal берётся только из
  проверенной сессии/Bearer; `user_id` и прочие лишние query-параметры не
  читаются. `kind` и `ref` обязательны, непусты после trim и ограничены по
  длине (`kind` до 64, `ref` до `MAX_CITATION_REF_CHARS`); отсутствие,
  пустота, повтор или превышение — `422 invalid_command` с `params.reason`
  (`missing_parameter`/`empty_parameter`/`duplicate_parameter`/
  `parameter_too_long`) и `field`. Валидные по форме параметры с чужим,
  отсутствующим или неизвестным источником отвечают `200` с единым
  `unavailable` без label/excerpt — не `422`/`404`; семантика статусов и refs —
  [src_application_citations](src_application_citations.md). Ответ — закрытый
  DTO `{'ok': true, 'citation': {...}}`: `kind` (платформа принимает `memory`),
  `ref`, `status` (`confirmed|changed|unavailable`), `label`, `excerpt`,
  `truncated`. `Cache-Control: no-store` действует на всех ветках, включая
  `401`/`422`; ref, excerpt и query не логируются.
- **View-модель (`GET /conversations/{id}/view`):** сервер отдаёт готовое к
  отображению состояние — история страницей, группа шагов, HITL-карточки с
  готовым diff и подписями, план, очередь, статус запуска и `background_tasks`
  (allow-list безопасных карточек фоновых задач без скрытых id, промптов и
  текста результата; пустой список при отсутствии задач), а также
  `background_tasks_key` для остановки polling. `view_cursor` —
  strong ETag `v1:<sha256>` канонического снимка; совпавший `If-None-Match`
  отвечает `304` без тела, поэтому поллинг без изменений не собирает ленту.
  `locale` — query-параметр (входит в ETag; неизвестный — `422`), `message_limit`
  приводится к `1..200`, `truncated=true` означает упор в `VIEW_EVENTS_MAX=5000`
  при дочитывании журнала активного запуска. Сборка идёт только через
  `src.ui_reflex.projection`; web на view не переключается. При наличии ветки
  разговора view и `/snapshot` отдают `fork` (тема, выдержка, счётчик, время)
  без идентификаторов исходного разговора и запуска.
- **Capabilities (`GET /capabilities`):** `protocol_version` и
  `view_schema_version` (клиент сверяет точным равенством), локали, лимиты
  (импортируются у владельцев значений; HITL 2.0 публикует
  `decision_comment_chars`) и фичи (включая `background_tasks` и `sse`).
  `locale` не читается: это машинный контракт, а не пользовательский текст.
- **Внутреннее для CLI:** `GET /runs/{id}/events` — диагностический журнал для
  существующих клиентов (polling-fallback и единый `404 not_found` для чужого и
  отсутствующего запуска); новый тонкий клиент его не вызывает, а view не
  является event-контрактом.
- **DTO allow-list:** `dto.serialize_*` не отдают `user_id`, `thread_id`,
  `secret_refs`, значения секретов, `resume_payload`,
  lease/attempt/`idempotency_key`. `RunDto` включает `required_credentials`
  (имена ключей-подсказок). `EventDto` повторяет
  `EventEnvelope.to_dict`, гэпы `seq` — контракт, не ошибка.
- **Лимит тела:** 64 КиБ на запросах к `/api/v1`; превышение — `413
  payload_too_large` с локализованным текстом, `Cache-Control: no-store`,
  `Content-Length` и `Connection: close` до чтения потока. Лимит `/_upload`
  отвечает `413` с `code: payload_too_large` и `params: {max_bytes}`; лимит
  `/api/transcribe` использует `SpeechTranscriptionService.max_audio_bytes`
  через общий потоковый helper.
- **Write-эндпоинты** (`api/writes/*`): `POST /conversations/{id}/turns`,
  `POST /conversations/{id}/background-tasks/{task_id}/cancel`,
  `POST /runs/{id}/messages`, `POST /runs/{id}/steer`, `POST /runs/{id}/cancel`,
  `POST /proposals/{id}/decision`, `POST /webhooks/triggers/{trigger_id}`.
  Отмена фоновой задачи идемпотентна и возвращает фактический статус
  (`cancelling`, `terminal`); webhook принимает только `event_id`/`Idempotency-Key`
  (контракт — [src_application_triggers](src_application_triggers.md)).
  Приём хода и очередь требуют `Idempotency-Key`
  (`1..128`, `[A-Za-z0-9._:-]`): новый ключ фиксирует запуск/сообщение, повтор
  возвращает существующее, тот же ключ с другим содержимым — `409
  idempotency_conflict`. Приём хода синхронен, поэтому `425` не эмитится.
  `POST /turns` отвечает `200` с `conversation_id`, `run_id`, `message_id`
  (читается страницей истории после приёма; `null`, если прочитать не удалось),
  `status` и `required_credentials`. Тело — JSON-объект: `user_id`, `thread_id`,
  `secret_refs`, ключи/секреты и `idempotency_key` запрещены (владелец и ссылки
  Secret Vault задаются сервером), ключ идемпотентности передаётся только
  заголовком. Причина отказа формы — `params.reason` (`empty_text`,
  `text_too_long`, `unsupported_field`, `invalid_field`, `run_closed`,
  `queue_full`, `queue_empty`, `not_running`, `message_redacted`,
  `invalid_decision`, `comment_too_long`); пределы текста берутся из
  прикладного слоя (`MAX_TURN_PROMPT_CHARS`, `MAX_QUEUED_MESSAGE_CHARS`), а не
  объявляются второй копией. `POST /cancel` возвращает фактическое состояние
  (`completed` не перекрашивается), `POST /decision` ставит best-effort
  продолжение по сохранённым решениям (`resume.status`: `not_needed`,
  `requeued`, `already_requested`, `failed`) и отвечает `200` даже при сбое
  продолжения: решение уже durable.
- **Rate-limit:** per-user in-process фиксированное окно (`ApiSettings`,
  env-only; старт `1200/60`), ключ — `principal.user_id`. Превышение — `429
  too_many_attempts` + `retry_after_seconds` + `Retry-After`.
- **Наблюдаемость:** обработанный запрос — DEBUG (`method`, `path_template`,
  `status`, `duration_ms`, `user_id`); ожидаемый отказ — WARNING с `code` и
  идентификаторами (`user_id`, `conversation_id`/`run_id`/`proposal_id`);
  непредвиденный сбой — ERROR с `error_type`, без тела и query. Текст хода,
  комментарий и `Idempotency-Key` не логируются.

## Разделы workspace

Логика разделов выносится в `workspace/sections/*.py` как функции, которые меняют
только поля своего `Protocol`-представления. Данные и event-хендлеры раздела
живут в его substate (`*_state.py`), внутренние поля состояния — там же;
`WorkspaceState` держит маршрут, загрузку текущего раздела, HITL-переходы и
общий notice. Значения секретов в `rx.State` не хранятся: форма передаёт их в
прикладной сервис однократно, а состояние показывает только
`key_configured`/`key_hint` или `token_configured`/`token_hint`.
Функции секций проверяются без поднятия Reflex-состояния: раздел не тянет импорт
`rx.State` и не получает доступа к чужим полям. Граница импортов односторонняя:
`sections/` не импортирует `components/`, а `components/*` импортирует
`*_state.py`/`state.py`, соседние модули `components/*` (`helpers`, `history`,
`research`, `today`) и `design/*`; оболочка
`components/shell.py` дополнительно тянет `chat/state.py`, `chat/components.py`
и `auth/state.py`. Обратных импортов из `components/*` в `sections/` нет.

### Настройки: короткие секции вместо простыни

Раздел использует локальную навигацию по якорям: обычные `<a href="#…">` внутри
страницы, без нового маршрута, поэтому черновик чата и состояние разделов
сохраняются. Общий строитель — `design/anchor_nav.py`
(`anchor_nav`/`anchor_nav_link`, варианты `rail` и `inline`); id якорей —
константы рядом с секциями (`SETTINGS_ANCHOR_*`, `HISTORY_ANCHOR_*`), их
используют `_section` и группы, а не строковые литералы. «Настройки» делятся
на оформление, язык, модели и ключи, токены CLI, горячие клавиши, данные и
удаление, диагностику. Секции идут колонкой 720 px
рядом с навигацией 220 px; на `<md` навигация встаёт строкой сверху.

Тема идёт через `set_color_mode` (`localStorage`, серверного состояния нет),
схема — через `WorkspaceState.set_palette` с `PrincipalState.palette` как
источником выбранного значения, а язык не дублируется — единственный
переключатель остаётся в `/profile/settings`. У каждого выбора один владелец,
поэтому разметка не расходится с инвариантом «язык меняется только в
настройках». Сводка сроков хранения в danger-разделе «Данные и удаление»
строится из метаданных `src/infrastructure/config/retention.py`
(`RETENTION_NOTES`, `RETENTION_DURATION_KEYS`), а не из зашитых фраз: подписи
приходят ключами каталога i18n, метки сроков сверяются с `db/catalog.toml`.

Формы берут постоянную подпись из `helpers._form_field` (подпись связана с
полем через `html_for`, `placeholder` — пример значения), а главное действие —
`helpers._primary`: один primary на форму. Деструктивные действия вынесены в
отдельный danger-раздел с описанием последствий: удаление аккаунта — вводом
слова подтверждения. Слово проверяет обработчик состояния UI до вызова use
case через `workspace/confirmation.py` (без учёта регистра и пробелов по
краям); прикладной слой слово не получает и не проверяет. Пустые группы —
одна строка `helpers._empty_row`, а не пунктирная карточка.

Поле ключа провайдера — write-only: значение из формы однократно уходит в
`UserLLMProviderService.save_key` и шифруется в Secret Vault, а `LlmSettingsState`
хранит только `key_configured`/`key_hint`. Иконка показа переключает `type`
поля на клиенте через `rx.call_script`; после сохранения форма очищается.
Кнопка проверки вызывает `probe(user_id, provider_id)` без передачи ключа:
сервер сам разрешает секрет из Vault с egress-проверкой.

Секция «Автоматизации» встроена в `/profile/settings`
(`SETTINGS_ANCHOR_AUTOMATIONS`, без отдельного маршрута и пункта в боковом
рейле) и опирается на `AutomationsState`,
`workspace/sections/automations.py` и
`workspace/components/automations.py`. Все операции идут через
`container.trigger_service` с проверкой principal (`ensure_principal`) и
`automations_busy`-защитой. Список показывает только компактные JSON-примитивные
строки без шаблонов payload; при открытии диалога правки и перед сохранением
выполняется `trigger_service.get`, чтобы не терять `kind`, текущий `enabled`,
`agent_id`, `attached_skill_slugs` и event-параметры. Сбой загрузки переводит
секцию в `automations_load_failed` (отключает создание и не подменяет ошибку
пустым состоянием); при `webhook_enabled=True` (`agent_prompt`) строка и
диалог показывают точный путь
`POST /api/v1/webhooks/triggers/{trigger_id}` с копированием. Сброс состояния
на logout/смену пользователя идёт через
`AutomationsState.reset_content()` в `state_helpers.py` и `lifecycle.py`.

## Общие блоки (`blocks/`)

Композиция, которая нужна больше чем на одном экране, живёт в `blocks/` и не
импортирует состояния: данные (`rx.Var`), ссылки и `EventHandler` приходят
параметрами, а привязку к `ChatState`/`WorkspaceState` делает адаптер раздела.
Проверяется `tests/unit/ui_reflex/test_blocks_components.py` (скан импортов и
контракт `data-*`).

- `blocks/conversations.py::conversation_row` — одна разметка строки разговора
  с вариантом `sidebar`/`history`: подсветка открытого и закрытие шторки в
  сайдбаре, шеврон и плотная строка в «Истории». Контракты экранов сохранены:
  `data-conversation` у ссылки сайдбара, `data-action='open-conversation'` у
  «Истории», удаление с подтверждением — в обоих.
- `blocks/chat.py::message_bubble` — реплика ленты без `ChatState`. Раньше
  разметка жила в `chat/components.py` и читала `ChatState.is_busy`, поэтому
  публичная страница `/share/<token>` тянула приватное состояние ради скрытия
  оценки. Теперь оценки передаёт адаптер чата, а ссылка получает только копию
  ответа. `copy_button` — общее действие ответа.
- `blocks/charts.py::plotly_chart` — санитизированная фигура
  (`charts/plotly_spec.py`) рисуется `rx.plotly.cartesian` с
  `config={'displaylogo': False, 'responsive': True}`,
  `use_resize_handler=True` и `aria-label` из `chat.chart.aria`; обёртка
  `[data-plotly-chart="true"]`. HTML, iframe и скрипты не используются;
  поддерживаются статический dict и `Var`-элемент `rx.foreach`.
- `blocks/proposals.py` — базовый каркас HITL/proposal-карточек: `diff_side`/
  `diff_grid`/`diff_block` (стороны «Было/Стало»), `action_row`/`decision_button`/
  `confirm_reject_button` (действия решения), `approval_reject_panel` (общая
  inline-форма причины отказа с валидацией `MAX_DECISION_COMMENT_CHARS` из
  `application`), `review_link` (переход в `/review/<id>`), `text_panel`,
  `value_badge` и `proposal_card` (общая рамка). Состояния и `data-*`-контракты
  экранов остаются в адаптерах `chat/components_approvals.py`, `today.py`,
  `review.py`. Новый вид HITL композится из этих примитивов; вторая копия
  разметки карточки запрещена. Проверяет `test_blocks_proposals_surfaces.py`.
- `blocks/citations.py` — чипы источников ответа без импорта состояний: вид и
  статус подписаны текстом (не только цветом), есть `aria-label` и
  `data-citation-chip`/`data-citation-kind`/`data-citation-ref`/
  `data-citation-status`, перенос строк и `min-width: 0` без горизонтального
  переполнения. Блок строится только у ответа ассистента с непустыми
  `citations` и переданным обработчиком открытия; share-реплика обработчик не
  передаёт, поэтому чипов и шторки там нет.

## Поверхности и скелетоны

`design/surfaces.py` держит рецепт `SurfaceRecipe` (фон `surface_card`, рамка
`BORDERS.hairline`/`border_default`, радиус `RADII.card`, возвышение
`ELEVATION.card`, отступ `SPACE`): `surface_style` отдаёт props для `rx.box`,
`radix_card_style` — общую часть для `rx.card`, у которого фон и рамку задаёт
Radix. Карточки «Проверки», «Сегодня», «Цели», «Исследования» и пустых состояний
используют рецепт; память и MCP оставляют дефолт `.rt-Card` без тени, чтобы не
менять их вид. Скелетон
загрузки один — `skeleton_rows`: им пользуются `helpers._skeleton` и
стартовый кадр `_boot_page` (`data-boot` на контейнере и `data-skeleton` на
строках); `_boot_page` держит `role='status'` снаружи, чтобы не объявлять
регион дважды. Проверяет `tests/unit/ui_reflex/test_design_surfaces.py`.

## Чат: состояние и коллабораторы

Диалог описан один раз: `chat/conversation.py::ConversationCore` — Reflex-mixin
(`mixin=True`) с полями, `@rx.var` и событиями одного разговора (приём хода,
чтение журнала, HITL, очередь, отмена, оценки). Экземпляра в дереве состояний у
mixin нет; поля и обработчики копируются наследникам, поэтому два диалога в
одной сессии независимы. Наследники добавляют только специфику поверхности:

- `ChatState` — раздел «Чат»: маршрут `/chat/<id>`, список разговоров и шторка
  истории, ссылки на разговор, загрузка каталога моделей для композера;
- `SupportChatState` — чат поддержки в плавающем окне: закреплённый агент
  `support_assistant` и признак `support_widget_open`. Открытие поддержки не
  сбрасывает рабочий разговор и его черновик; центральный чат и виджет не
  рендерят один и тот же диалог.

Прикладные шаги поверх mixin вынесены в `chat/*.py` и принимают state
параметром (цикл `chat.state -> helper -> chat.state` исключён):

- `chat/follow.py` — порт `RunFollower` и фоновая петля: снимок журнала,
  карточки HITL, проверка клиента и серверной сессии, сброс run при
  прекращении наблюдения; общий session-guard (`_SessionGuardPort`) и
  connection-статус делятся с watcher'ом; список разговоров обновляет хук
  `_refresh_history` (у поддержки он пуст);
- `chat/watcher.py` — чистая петля наблюдения за открытым разговором:
  state-endpoint раз в секунду, attach к новому запуску, рост истории,
  карточки HITL, очередь и восстановление терминального исхода; поколения
  отсекают запоздалые результаты, follower и watcher не читают тот же
  источник одновременно;
- `chat/watch.py` — порт watcher'а: композитный `GetConversationStateQuery`,
  `connection_status`, память эпизода (`_watch_message_seq`, `_watch_latest`,
  `_watch_attached`) и inline-запуск follower'а после attach;
- `chat/hitl.py` — сбор `proposal_ids` из журнала, `ResolveApprovalUseCase` и
  `ResumeRunUseCase`; durable resume общий с `workspace/sections/approvals.py`;
- `chat/outbox.py` — durable-очередь активного запуска: постановка сообщения,
  вставка в ленту перед ответом текущего запуска, чтение outbox и немедленная
  доставка (`RequestSteerCommand`); обработчики остаются на `ConversationCore`;
- `chat/models.py` — каталог моделей, выбор по `id`/подписи, разбор
  `<provider>:<model>`, сериализация capability-метаданных, динамические уровни
  reasoning выбранной модели (`available_reasoning_levels`, пустой/неизвестный
  список оставляет только `auto`), tri-state подсказка возможностей
  (`chat.caps.no_data` для unknown) и `turn_modes`; каталог читается на
  маршрутах, где есть композер (`/`, `/today`, `/chat`, `/chat/<id>`). Пустой
  каталог выставляет `chat.models.not_configured`, сбой чтения —
  `chat.models.load_failed`, а появившиеся модели очищают notice.
  Синтетическая опция `auto` приходит из `UserLLMProviderService.catalog`
  только при включённом CognitiveGearshift; UI локализует её по id
  (`chat.model_auto` — «Лучший (авто)»/«Best (auto)», `chat.model_auto_hint`
  вместо capability-сводки), а после исчезновения опции сохранённый выбор
  заменяется preferred/первой моделью, как любая пропавшая модель;
- `chat/selection.py` — mixin выбора модели/reasoning и метаданных ветки
  (`model_options`, `selected_model`, уровни, `source_*`/`branch_*`), вынесенный
  из `conversation.py`; поля остаются JSON-примитивами; выбор модели и
  загрузка каталога сбрасывают несовместимый reasoning в `auto`;
- `chat/surface_hooks.py` — `SurfaceHooksMixin` с базовыми ответами поверхностей
  (`supports_fork`, `supports_rewrite`, хуки `_after_turn_accepted`,
  `_post_turn_redirect`, `_prepare_turn_conversation`), вынесенный из
  `conversation.py` ради лимита размера модуля; наследники переопределяют только
  то, что умеют;
- `chat/approval_forms.py` — `ApprovalFormsMixin`: состояние inline-формы
  причины отказа (`comment`, лимит `MAX_DECISION_COMMENT_CHARS`), локальные
  ошибки полей и очистка после решения; платформенные виды предложений правку
  текста не принимают;
- `chat/citation_state.py` + `chat/components_citations.py` — Evidence Drawer
  (см. раздел «Citations в UI и Evidence Drawer»);
- `chat/drafts.py` — JSON-карта черновиков композера по разговорам; в браузер
  уходит только активный черновик, остальные тексты остаются backend-only;
- `chat/rewrite.py` + `chat/components_rewrite.py` — диалог переписывания
  последней реплики, доступность и `StartForkedTurnCommand(rewrite_last=True)`;
- `chat/history_rows.py` — восстановление `citations` из `metadata.citations`
  при перечитывании истории;
- `chat/branch.py` — черновик ответвления, карточка ветки, `start_fork`,
  `send_fork_prompt` и `build_forked_turn_command`: до первого `send` серверная
  запись не создаётся; новый `conversation_id`/`thread_id` возвращает
  `StartForkedTurnUseCase`, а клиент не передаёт их; при отказе черновик
  сохраняется, после успеха метаданные переносятся в карточку ветки; карточка
  показывает тему, выдержку и счётчик без идентификаторов источника;
- `chat/fork_groups.py` — `ForkGroupsMixin` и проекция карточек
  ForkAdvisor/SpeculativeFork: `list_fork_groups_query`, `resolve_fork_proposal`
  и `adopt_speculative_branch`, состояния и busy-кадры без автозапуска ветки;
  компоненты — `chat/components_fork_groups.py`;
- `design/brand_icons.py` — локальные монохромные inline SVG брендов
  (`qwen`, `deepseek`, `openai`, `anthropic`, `google`, `mistral`, `meta`,
  `moonshot`, `zhipu`, `xai`, generic fallback) без внешних запросов, с
  `aria-hidden`; иконка декоративная, рядом всегда есть текстовая подпись;
- `chat/feedback.py` — текущая оценка ответа, переключение/снятие лайка и
  восстановление оценок вместе с историей;
- `chat/background_tasks.py` — карточки фоновых задач саб-агентов:
  `list_subagent_tasks_query` (reload из БД), отмена через
  `cancel_subagent_task_use_case`, ленивое раскрытие результата через
  `get_subagent_task_query`, ссылка уведомления `/chat?task=<task_id>`;
  `ConversationWatcher` перечитывает карточки только при изменении ключа
  активных/недоставленных задач; компоненты —
  `chat/components_background_tasks.py`, проекция —
  `projection/background_tasks.py`;
- `chat/attachments_state.py` + `chat/attachments_ui.py` — ограниченные
  съёмные текстовые вложения черновика основного чата (`txt/md/csv/docx/pdf`):
  проверка размера/числа, извлечение платформенным generic-экстрактором,
  безопасное превью, маркер подозрительного ввода, `composer_attach=on` в
  `FeatureConfig`; вложения живут только в памяти черновика, не пишутся в
  `app.run_events` и не меняют память/внешние хранилища;
- `chat/compact_draft.py` — распознавание директивы `/compact [focus]` в
  черновике и подсказка о ручном сжатии контекста; сама директива исполняется
  executor'ом, а `UsageLedger` отдаёт `run.terminal.context` для инспектора;
- `chat/sharing_flag.py` — единый UI-признак доступности шаринга (настройка
  `[sharing].enabled`); закрытый рубильник скрывает действие и закрывает уже
  созданные ссылки.

`ConversationCore.selected_agent_id` закрепляет агента за разговором: `send`
передаёт его в `modes.agent` и `session_agent_id`, `_open_conversation`
восстанавливает из `page.conversation.agent_id`, а `new_chat` сбрасывает.
Переключатель на стартовом экране рисуется только при двух и более опциях
каталога (`show_agent_switcher = len(agent_options) > 1`): на платформе это
`assistant` и, при включённом флаге `support_assistant`, вторая опция. Карточки-
подсказки адресуют сценарии платформы (`plan`, `memory`, `web`) и заполняют
черновик локализованным промптом из каталога i18n (`chat.welcome.starter_N_prompt`),
не меняя выбранного агента. Пункт «Помощь» — круглая кнопка в правом нижнем углу рабочей
области, не раздел `SECTION_REGISTRY`: она и строка «Помощь» в мобильном
drawer открывают `support_widget` (`SupportChatState.start_support`) с новым
чатом `support_assistant` без автозапуска. Открытие переводит фокус в виджет
(кнопка закрытия), закрытие возвращает его на лаунчер: виджет — обычный
фиксированный блок, а не Radix-диалог, поэтому фокус сам не восстанавливается.
При `FeatureState.SOON` вход неактивен, при `OFF` — отсутствует. Активность
пункта «Помощь» следует `SupportChatState.support_widget_open`, а «Чат» —
разделу. Заголовок стартового экрана поддержки — `h2`: второй `h1` в документе
недопустим, когда открыт основной экран.

Шапка панели (`chat/components.py::_panel_header`) объявляет единственный `h1`
рабочего экрана — тему открытого разговора. Тему отдаёт вычисляемая переменная
`ChatState.conversation_title`: заголовок из уже загруженного списка чатов,
поэтому отдельного поля нет и оно не рассинхронизируется с хранилищем. Без темы
(новый чат) `h1` — «Ассистент». В приветствии заголовок шапки не рендерится:
первый уровень держит стартовый блок, иначе на одном экране было бы два `h1`.
Если список разговоров прочитать не удалось, заголовок остаётся от прошлого
успешного чтения и может отстать от фактического разговора.

## Citations в UI и Evidence Drawer

- `message.final.citations` и `metadata.citations` переносятся в
  `ChatView.messages`/`timeline` и сообщение wire/view-DTO полем `citations`
  только при непустом проверенном списке (`chat/history_rows.py` и
  `projection/chat_format.py` восстанавливают их после reload). Поля те же
  закрытые `kind/ref/status`; платформенный источник один — `memory`, UI не
  читает текст источника из события.
- `chat/wire.py::normalize_timeline_citations` добавляет пустой список
  `citations` ответам ассистента при публикации ленты в состоянии, не меняя
  необязательный контракт проекции и view.
- `blocks/citations.py` — чипы без импорта состояний (см. «Общие блоки»).
- `chat/citation_state.py::CitationDrawerMixin` наследуется
  `ConversationCore`, у каждого экземпляра диалога (чат, поддержка) свои поля и
  выбранный источник. Состояние хранит только JSON-примитивы; excerpt и label
  живут в памяти сессии, очищаются при закрытии, сбросе разговора и смене
  пользователя (`_reset_view`) и не пишутся в localStorage. `open_citation`
  проверяет закрытый вид и канонический ref до обращения к principal, лениво
  читает `get_citation_detail_query.execute(user_id=..., kind=..., ref=...)`
  через container-surface и отсекает устаревший ответ номером запроса; ошибка
  загрузки показывается с повтором, лог содержит только `kind` и `error_type`
  без ref и excerpt. Статус `changed`/`unavailable` (и неизвестный) всегда
  оставляет excerpt пустым, чтобы новый текст источника не выдавался за старую
  цитату.
- `chat/components_citations.py::citation_drawer` монтирует одну controlled
  Radix-шторку справа на поверхность (`rx.drawer.root` с `open` и
  `on_open_change`, overlay `LAYERS.drawer`, portal/content, close с
  `aria-label`, фокус в шторку при открытии и возврат на чип при
  Escape/клике вне/кнопке). Состояния: загрузка, ошибка с кнопкой «Повторить»,
  `confirmed`, `changed`, `unavailable`. Excerpt рисуется только
  обычным `rx.text` с пометкой о сокращении; вид, статус и пояснение
  человекочитаемы, внизу постоянная оговорка, что статус описывает источник, а
  не истинность утверждения; сырой ref в шторке не выводится. Share-страница
  шторку не монтирует.

## Переписывание реплики, черновики и HITL-причины

- `chat/rewrite.py` (`RewriteMixin`) + `chat/components_rewrite.py`: кнопка
  `data-answer-action="rewrite"` есть только у последней user-реплики основного
  чата при терминальном статусе, `connected`, без outbox/approvals и ровно
  одной user-реплике у её run; в поддержке, read-only share и во время
  активного запуска её нет. `RewriteMixin.rewriteable_run_id` — `@rx.var` с
  явным `deps=[...]` на поля helper'а `eligible_rewrite_run_id` (см. план,
  Framework-долг). Диалог `data-rewrite-dialog` с полем `data-rewrite-input`
  монтируется один раз в `_chat_panel`, сообщает последствие «новая ветка,
  прежний ответ остаётся в истории». Submit шлёт
  `StartForkedTurnCommand(rewrite_last=True)`, переносит метаданные ветки (тема,
  выдержка — старый текст; счётчик контекста приходит с `page.fork`) и уводит
  `conversation_route(new_id)`; исходный разговор не меняется.
- Черновики по разговорам (`chat/drafts.py`): при переключении разговоров и
  разделов активный черновик сохраняется/восстанавливается по ключу разговора,
  отправка очищает черновик своего разговора, удаление разговора убирает
  черновик, «Новый чат» начинает с чистого поля.
- HITL-формы (`chat/approval_forms.py` + `blocks/proposals.py`): «Отклонить»
  раскрывает поле необязательной причины (`MAX_DECISION_COMMENT_CHARS`), `comment`
  уходит только с `reject`; локальные ошибки поля показываются рядом,
  `AlreadyResolved`/`version_conflict` — тоном `error` без потери карточки и
  повторной мутации. Квитанция (`approval.resolved`) показывает причину отказа
  по owner-scoped `GetProposalDecisionsQuery` (комментарий в событие не
  копируется); share-срез metadata решений не раскрывает. При наличии
  `evidence.review` карточка показывает блок предварительного ревью (вердикт,
  статус, замечания, ссылки на доказательства и признак актуальности после
  пользовательской правки); поля приходят готовыми в view-DTO и не раскрывают
  сырых evidence.

## Раздел «Подключения» (MCP)

Пользователь добавляет HTTP MCP-сервер и подтверждает инструменты поштучно.
Токен из формы однократно передаётся в `UserMCPChangeService.add_server`/
`save_token`, шифруется в Secret Vault (привязка `mcp.<server_id>`) и в
`McpState` не хранится: UI видит только `token_configured`/`token_hint`.
Риск и схема показываются в карточке; write/destructive помечены как требующие
подтверждения. При отправке хода `ChatState` не передаёт ключи: сервер сам
снимает непрозрачные `secret_refs` владельца. Удаление сервера отзывает секрет
в Vault. Детали — [src_application_user_mcp](./src_application_user_mcp.md).

## LISTEN/NOTIFY: wake и polling fallback

- **Слушатель (`runtime/pg_notify_listener.py`)** регистрируется в `app.py`
  через `app.register_lifespan_task(_notify_lifespan)` после
  `_bootstrap_lifespan`. При `LISTEN_NOTIFY_ENABLED=false` (class default;
  в поставке включено, см. ниже) — no-op. Включённый
  слушатель открывает **прямое** `psycopg.AsyncConnection.connect(...)`
  (`autocommit=True`, `prepare_threshold=None`, не pool и не PgBouncer) по
  `SISYPHUS_LISTEN_DSN`, fallback `SISYPHUS_WORKER_LOCK_DSN`. Нет DSN/секрета
  или соединение недоступно — `WARNING` с `error_type` (без DSN/секрета/PII),
  статус `degraded`, UI и старт не падают; реконнект идёт с backoff до отмены,
  на shutdown задача отменяется и соединение закрывается в `finally`.
- **Подписка на per-user каналы.** PostgreSQL не поддерживает `LISTEN *`, а
  эмиттер пишет в HMAC-канал `channel_for_user(user_id, secret)`. Процесс
  периодически (и по `notify_runtime.request_sync()` при старте
  follower/watcher) перечисляет активные `client_token` из
  `app.event_namespace.token_to_sid`, читает `PrincipalState.user_id` через
  `app.state_manager.get_state(BaseStateToken(...))` и держит `LISTEN` только
  на каналах активных пользователей; исчезнувшие каналы получают `UNLISTEN`,
  отложенные сигналы отключившихся токенов очищаются. В имени канала и логах
  нет открытого `user_id`.
- **Fan-out.** По `NOTIFY` payload ≤256 байт разбирается в `kind`/`entity_id`
  (битый/длинный отбрасывается); токены выбираются заново по свежему principal
  и совпадению HMAC-канала. Совпавшим токенам отправляется
  `wake_bus.signal(token)`; пачка `pg_notify` склеивается debounce-окном ~75 мс.
  Для `run.*` событие состояния не ставится: follower/watcher уже ждут
  `WakeBus`. Для `notification.created` дополнительно ставится
  `on_notify_wake` колокольчику и секциям Goals/Research/Memory с
  `SessionToken.SYSTEM`, пустым payload и проверкой principal/секции внутри
  обработчика — payload не влияет на данные, ownership проверяется при каждом
  чтении.
- **WakeBus (`runtime/wake_bus.py`)** — процессный реестр `client_token →
  asyncio.Event`, не в `rx.State`. `signal` будит всех ожидающих или помнит
  один отложенный сигнал; `wait(token, timeout)` возвращает `True` по сигналу
  (включая гонку с таймаутом) и `False` по таймауту; `clear` при отключении
  будит ожидающих и удаляет токен. Число токенов ограничено LRU-вытеснением,
  пустые и чужие токены не накапливаются.
- **Политика ожиданий.** `notify_runtime` хранит `disabled|active|degraded` и
  `reconcile_interval_seconds` (10..15, дефолт 12). При `active` follower и
  watcher ждут `WakeBus` с reconcile-интервалом вместо `0.4/0.12` и `1.0`,
  а `_SessionGuardPort.sleep` будит тик сигналом; guard'ы `client_alive`,
  `session_alive`, `is_current`/поколение сохраняются. При
  `disabled`/`degraded` используется обычный `asyncio.sleep` с прежними
  интервалами `FollowerPolicy`/watcher (и прежним fast-poll памяти 1500 мс):
  выключенный флаг сохраняет поведение polling 100%. Активный слушатель
  переводит polling-триггеры разделов на reconcile-интервал (`notify_active` /
  `notify_poll_ms` в состояниях), а `assets/visible-poll.js` остаётся
  fallback-механизмом и перечитывает интервал при смене ветки/атрибута.
- **Включение и замер W7.** В поставке `LISTEN_NOTIFY_ENABLED=true` в
  `environment/.env.local.sample` и `environment/.env.prod`; class default
  `ListenNotifyConfig.enabled=false` остаётся страховкой. Для `active` нужны
  секрет (`LISTEN_NOTIFY_SECRET` или `APPLICATION_KEY`/`REFLEX_SECRET_KEY`; в
  `prod` без секрета старт отвергается) и прямой DSN слушателя
  (`SISYPHUS_LISTEN_DSN` или `SISYPHUS_WORKER_LOCK_DSN`); без DSN — честный
  `degraded` и polling fallback. Локальный замер 2026-12-27 на временном клоне
  dev-БД (удалён после): `scripts/load/phase4_load_probe.py` (10 clients / 3 s /
  600 target-qps / pool 5) и `listen_notify_probe.py` (50 подписок × 10 раундов)
  показали отсутствие деградации QPS/pool wait и пробуждения без missed;
  критерий `notify→wake p95 <= 1000 мс` при 50 подписках — локальный тестовый,
  не production-порог. Полные команды и параметры — [plan](../plans/plan.md);
  production-подтверждение по-прежнему требует production-метрик.

## Что реализовано

- Приём хода через `AcceptTurnUseCase` и чтение журнала по курсору
  (`GetRunSnapshotQuery`). Интервал polling адаптивный: `0.12` с во время
  активного потока, `0.4` с в покое и на паузе HITL, backoff до `0.8` с на
  пустых опросах неактивного запуска; сброс backoff — на первом же событии.
  Статус берётся из снимка `app.runs`: `accepted` — worker ещё не захватил
  запуск, `running` — исполняет; поэтому «подготовка» не растягивается на весь
  ход, а очередь сообщений доступна с момента claim.
  Базовый и активный интервалы настраиваются env
  (`SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_SECONDS`,
  `SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_ACTIVE_SECONDS`), активный не может
  быть медленнее базового. Вне режима `worker` (fallback без
  PostgreSQL или явный `inprocess`) отправка отклоняется до приёма: исполнять
  запуск некому. Баннер `on_load` и отказ `send` выбирают текст по
  `RuntimeStatus.fallback_reason` через `execution_unavailable_notice`
  (`workspace/sections/errors.py`): недоступная PostgreSQL называется базой, явный
  `inprocess` — отсутствующим worker'ом, общий совет по режиму остаётся только
  без причины.
- Переход по разделам грузит только панели открытого экрана
  (`_load_section`); явное «Обновить» читает те же панели плюс колокольчик, а не
  все разделы. Решение HITL обновляет панели, на которые оно влияет (очередь,
  запуски, история). Периодический опрос целей, исследований и уведомлений
  идёт скрытым триггером (`data-visible-poll`) через `assets/visible-poll.js`:
  таймер живёт только на видимой вкладке (`document.hidden`), а при возврате
  опрос срабатывает сразу. При активном LISTEN/NOTIFY те же триггеры переходят
  на reconcile-интервал и редкий fallback, а состояние будится `on_notify_wake`.
- Дельты и финал в одном сообщении ассистента (`projection.ChatView`). В браузер
  лента уходит полем `timeline`, а растущий текст потокового ответа — отдельным
  скаляром `streaming_text`, поэтому дельта не пересылает всю ленту; backend-only
  `_messages` держит оценки и очередь и не сериализуется в дельту. Публикацию
  ведёт `chat/wire.py`: `split_streaming_timeline`/`sync_wire_timeline` выносят
  текст потокового элемента в скаляр, а `sync_text` сравнивает скалярные поля
  перед присваиванием, поэтому холостой тик follower'а без событий и со сменой
  только статуса не пересобирает проекцию.
- Карточка HITL строится из `app.proposals` (`approval_view`), кнопки
  Approve/Reject → `ResolveApprovalUseCase`; при завершённом batch —
  `ResumeRunUseCase` (`Command(resume=...)` через worker). Вид карточки задаёт
  `kind`: `mcp_tool` (аргументы вызова) и `support_issue`
  (текст обращения, репозиторий, метки). Если `origin_subagent`
  не пуст, карточка помечается бейджем «Субагент: <имя>». Док решений над
  композером больше не оборачивает карточки во вторую `rx.card` (нет матрёшки
  рамок); раскрытые шаги идут по вертикальной направляющей.
- Cancel → `CancelRunUseCase` (durable `cancel_requested_at` или мгновенное
  закрытие паузы). `run_id` — строка в состоянии, сбрасывается на терминальном
  статусе.
- История (S6): список чатов (`ListConversationsQuery`), загрузка
  (`GetConversationPageQuery`) и «Новый чат»; продолжение идёт в `thread_id`
  выбранного разговора.
- После reload `open_conversation` через `GetConversationRunQuery` поднимает
  активный run, HITL-карточки и курсор, затем снова запускает `follow_run`.
  Cancel снова доступен. Если активного run нет, оттуда же приходит последний
  терминальный запуск: статус берётся из `app.runs`, причина — из payload
  `run.terminal` (`error.message`, `degraded_reason`), поэтому `failed`,
  `cancelled` и `degraded` переживают перезагрузку и не превращаются в «готов».
  Ответ не переигрывается: он уже лежит в `app.messages`.
- Guard poller'а: цикл останавливается, если `client_token` больше нет в
  `app.event_namespace.token_to_sid` (Q6); повторный poller для того же run не
  запускается (`_following_run_id`).
- `RunFollower` держит stall, timeout, страницу журнала и лимит ошибок из
  `ReflexSettings.follower` (`SISYPHUS_REFLEX_FOLLOWER__*`); тот же `event_page_size` используется и в
  запросе снимка, поэтому размер страницы не расходится между политикой и
  чтением. Паузы и backoff считает `FollowerPolicy` из
  `src.infrastructure.config.reflex` — по тем же дефолтам, из которых собрана
  `ReflexSettings.follower`. Выходы покрыты unit-тестами без Reflex.
- **Рассуждения корневого агента** (`reasoning.delta`): сворачиваемый блок
  «Рассуждения» над ответом ассистента (нативный `<details>`); раскрыт, пока
  ответ не начался, и сворачивается с первым токеном ответа. Текст ограничен
  лимитом карточки с локализованным маркером усечения.
- **Live-sync разговора.** `ConversationWatcher` раз в секунду читает
  `GetConversationStateQuery`, пока открыт разговор и нет живого follower'а.
  Триггеры: новый `active_run` → attach (чужой запуск перечитывает историю и
  переигрывает журнал, пауза→продолжение сохраняет курсор); рост
  `message_seq` → слияние истории с потоковым хвостом и финалом при
  `history_write_failed`; смена `pending_proposal_ids` → карточки; уход
  `awaiting_decision` → notice «решение в другом клиенте»; `queue_count` →
  очередь; исчезновение активного запуска → терминальный исход по
  `latest_run`. `connection_status` (`connected|reconnecting|detached`)
  отделён от статуса запуска: потеря наблюдения не пишет `interrupted`, его
  источник — только серверный `run.terminal`. Бейдж
  `[data-connection-badge]` показывается лишь при `reconnecting`/`detached`.
  Watcher останавливается сменой разговора/маршрута (`_stop_watcher`),
  отзывом сессии, закрытием вкладки и `404 not_found` (удаление).
  Интервал — `ReflexSettings.watcher` (`SISYPHUS_REFLEX_WATCHER__*`): базовая
  пауза `poll_interval_seconds` (1.0 с), потолок
  `reconnect_max_interval_seconds` (5.0 с, не ниже базы). Пустые тики и ожидание
  при живом follower'е удваивают паузу от базы до потолка, сбой чтения даёт
  `reconnecting` и экспоненциальный backoff с тем же потолком; результативный
  шаг сбрасывает idle-backoff. Guard повторного запуска —
  `_watching_conversation_id`, запоздалые результаты отсекает
  `_watch_generation`.
- План (`todos.updated`) — вкладка «План» инспектора чата (всего три
  вкладки: «План», «Действия», «Параметры»; активная по умолчанию —
  «Действия», хранится в DOM `rx.tabs` и не тратит websocket-раунд); очистка
  при новом ходе. Подтверждённые объекты `context_ref` показывает чип
  «Контекст» композера, а не вкладка инспектора.
- Вкладка «Параметры» показывает модель, глубину, режим исполнения и блок
  оценки контекста (`context_state.py`, `projection/context.py`): последний
  достоверный `input_tokens`, окно фактической модели, `cache_read` и
  мини-индикатор заполнения, а также статус ручного `/compact`
  (`compacted`/`skipped_short_history`/`skipped_unsafe_boundary`/`failed`).
  Источник — `run.terminal.context` (`RunContextPayload`), который
  публикуется в том числе на паузе HITL и восстанавливается после reload;
  `UsageLedger` отделяет накопленный расход запуска от последнего корневого
  контекста, поэтому токены суммаризации не искажают заполнение окна.
- Строка действия и группа шагов («агентная лента») не показывают сырые
  аргументы, JSON, идентификаторы, длительность, попытки и `status_label`
  (`готово`/`выполняется`) — только человеческую подпись операции и безопасное
  превью. `projection/activity_preview.py::build_activity_preview` извлекает из
  маскированных `tool.detail` поля `preview_kind`
  (`none|memory|document|page|text`), `preview_title`, `preview_subtitle`,
  `preview_quote` (до 240 символов, только текст), `preview_source`,
  `preview_items` (`{label, text}`, до 3), `preview_truncated`,
  `preview_line` (до 96) и `preview_version`; `has_details` и `show_affects`
  решают, что раскрывается и нужна ли строка «На основе: …». Источники:
  `search_memory` — записи и выдержки (`memory`, «Из памяти»); документы
  (`read_document` и др.) — заголовок, формат и «Версия N» без id
  (`document`); `fetch_public_document` — только хост из URL и первый
  фрагмент текста, без path/query (`page`); прочие инструменты — связный
  не-JSON текст (`text`) или пустое превью (`none`). Сырой JSON, HTML, args,
  ID, query и разметка в поля превью не попадают; подпись шага —
  человеческое название операции (`chat.tool.<name>.done|failed|running`), а
  пустой поиск памяти — `chat.activity.preview.no_matches`. `kind` строки
  выбирает декоративную Lucide-иконку рядом со знаком статуса;
  `empty`/`cancelled`/`unknown` не получают формулировку сбоя. Сводка группы
  (`_activity_summary`) для активной строки — её подпись, для нескольких
  активных — человеческая формулировка без номеров шага и длительности;
  ошибка — «Не удалось выполнить: …», отмена/прерывание/сбой — отдельные
  подписи, несколько успешных — «Ход работы». Поля группы: `single` (ровно
  одна строка во всём запуске), `summary_kind`, `has_details`, `sample_label`,
  `problems_note` и `hidden_label` («Показать все шаги (N)»).
- Группа шагов — нативный `<details>`; доступное имя `<summary>` включает саму
  сводку. Все группы всегда стартуют свёрнутыми: активная группа не
  раскрывается автоматически, а `ReflexSettings.activity.expanded_by_default`
  (и `ActivityUiState`) больше не влияет на `open` группы — обе ветки
  `rx.cond` несут константный `_ACTIVITY_OPEN_DEFAULT = False`, чтобы React не
  переписывал нативный `open` после клика. Свёрнутая строка — без белой
  карточки/рамки/фона, ≥40 px на десктопе и ≥44 px на тач (hover только у
  строки, focus-visible кольцо на всей строке), иконка типа/статуса и шеврон
  только при `has_details='1'`; если раскрывать нечего — статическая строка без
  `<details>` и шеврона, но с `data-activity="true"` и `data-run-id`.
- Раскрытая группа показывает выборку до 3 строк (`ACTIVITY_LIMIT = 3`:
  сначала проблемы и ожидание с конца, затем активные, затем последние с конца;
  вывод — в хронологическом порядке) по одной направляющей без вложенных
  карточек. Если строк в запуске больше, перед списком стоит `sample_label`
  (`data-activity-sample="true"`), а `problems_note` сообщает о проблемах вне
  выборки; кнопка `hidden_label` загружает полный след лениво. При
  `single='1'` раскрытие сразу показывает превью единственной строки без
  повторения заголовка; при нескольких строках каждая строка —
  `<details data-step-row>` с `<summary>` (иконка типа/статуса, человеческая
  подпись, `preview_line` под ней, шеврон при `has_details='1'`) и телом
  превью. `memory`/`document`/`page`/`text` — заголовок/подзаголовок, элементы
  `label + text`, цитату на `surface_muted_bg` с подписью источника и пометку
  `data-preview-truncated="true"`. `<pre>`, `args_preview`/`result_preview` и
  `chat/tool_preview.py` в чате не используются. Отдельная скрытая live-region
  (`_activity_announcer`) озвучивает значимые шаги. Строки собирает
  `projection.ChatView` (`chat_activity.py`) из `tool.*` и legacy
  `delegation.*`; тексты и статусы формирует сервер, поэтому UI не знает имён
  инструментов, только категорию `kind`. Полный след хранит
  `ActivityTraceMixin` в `ConversationCore` (общий для чата и поддержки):
  текущий запуск — из backend-only `_activity_rows`, архивный — через
  `GetRunSnapshotQuery` с `actor_user_id` постранично и
  `run_activity_view(all_rows=True)`; в `rx.State` не больше 200 строк, чтение
  ограничено 10 страницами, loading/ошибка/частичное чтение/лимит показываются
  notice, `_reset_view` очищает поля; при ошибке полного следа доступна кнопка
  `chat.activity.retry_load`. Раскрытие — нативные `<details>/<summary>`
  (0 мс, без серверного раундтрипа для самой группы; кнопка полного следа
  грузит журнал лениво). Регион раскрытия адресуется
  `activity-details-<run_id>`: шаги рендерятся и в ленте основного чата, и в
  ленте виджета поддержки, поэтому фиксированный `id` дал бы два элемента на
  документ.
- Группы шагов постоянны: `start_turn`/`restart_stream` замораживают текущую
  группу в архив по `run_id`, а не стирают; лента раскладывает каждую группу
  перед ответом своего хода. После перезагрузки `_open_conversation`
  восстанавливает группу последнего завершённого хода из журнала
  (`GetRunSnapshotQuery`, ≤5 страниц по 1000 событий; старые ходы — за
  «Историей»).
- Пока запуск `accepted`/`running` не имеет строк активности и у него ещё нет
  текста ответа, лента показывает элемент `kind='live'` (`data-live-run`,
  спиннер и сводка `chat.activity.accepted`/`processing`); при появлении строк
  или текста `live` исчезает, а группа шагов занимает её место. При
  `prefers-reduced-motion` спиннер заменяется статичной точкой
  (`assets/reduced-motion.css`). Отдельной строки на попытку нет: `attempts` и
  длительность остаются полями wire-совместимости, но в чат не выводятся.
- Фоновые задачи саб-агентов показываются отдельным доком над композером
  (`chat/background_tasks.py`, `components_background_tasks.py`,
  `projection/background_tasks.py`): карточка содержит название, агента,
  статус, длительность, отмену и лениво раскрываемый результат; статусы
  `pending`/`running`/`cancelling`/`success`/`error`/`cancelled`/`timeout`
  подписаны i18n-ключами `chat.background_tasks.*`. Карточки строятся из БД по
  owner-scoped запросам и переживают reload; `ConversationWatcher` перечитывает
  их только при смене ключа активных/недоставленных задач, а ссылка
  `/chat?task=<task_id>` открывает карточку владельца.
- «История»: у каждого запуска кнопка «Действия» читает журнал
  (`GetRunSnapshotQuery`, `after_seq=-1`) и показывает ленту строк из
  `run_activity_view` (`tool.*` и legacy `delegation.*`). «История»
  по-прежнему раскрывает строку в маскированные аргументы/результат через
  `chat/tool_preview.py::tool_preview_sections` (`<pre>`); безопасные превью
  без JSON/ID использует только чат. Если журнал вычищен retention,
  показывается «Детали выполнения больше недоступны», а не пустая лента.
- Подписи состояний без служебных чисел: `accepted` — «В очереди на
  выполнение», отмена — «Остановлено», `interrupted` — «Выполнение прервано»,
  статус-бейдж отмены — «остановлен»; `chat.connection` и
  `chat.follow.connection_lost` сообщают «Связь потеряна» / «Связь потеряна.
  Статус уточняется». Если непустой черновик можно поставить в очередь,
  под полем показывается подсказка `chat.composer.queue_notice`
  (`data-composer-queue-notice="true"`), не меняя высоту в покое. При
  блокировке отправки из-за вложений или контекста вместо неё видна причина
  отказа.
- `answer_caveat` — системная оговорка, когда проверка осталась невыполненной.
  Во время запуска видна рядом с блоком действий, а после финала сохраняется в
  `app.messages.caveat` и показывается над текстом ответа: после перезагрузки
  уверенный ответ не остаётся без ограничения.
- Явные сеттеры (`set_draft`): в Reflex 0.12.1 неявных `set_<var>` нет
  (`state_auto_setters=False` — дефолт).
- Композер — `rx.text_area` с `enter_key_submit`: Enter отправляет форму,
  Shift+Enter переносит строку. Поле и Send disabled во время run и на паузе
  HITL; ответы рендерит `rx.markdown`; `has_approvals` вместо `rx.cond(list)`
  (в JS пустой массив truthy).
- Курсор нового run всегда `-1`; после failed/cancelled карточки очищаются.
- На ширине `<md` чат и справка переходят в одну колонку: история разговоров
  живёт в шторке до `105em` (1680 px), от порога — постоянная левая колонка;
  оглавление справки — над текстом, тулбары памяти переносятся (`wrap`).
  Десктопная геометрия не меняется.
- Разрушающие действия подтверждаются диалогом: удаление MCP-сервера и
  LLM-провайдера, отзыв всех ссылок разговора. «Очистить всю память» вынесена
  в отдельный danger-блок с вводом слова `УДАЛИТЬ` (регистр не важен).
- Сводка HITL различает вид решения: внешний инструмент или обращение
  в поддержку.

## Оформление и конфигурация

`config/ui.toml` — единственный источник темы, семантических токенов, геометрии
shell, типографики markdown и имени бренда. Владелец данных — `UiConfig`
(`src/infrastructure/config/ui.py`), он не импортирует Reflex.

- Тема собирается `design.theme.build_theme` и передаётся в
  `RadixThemesPlugin(theme=...)`: в 0.12.1 `rx.App(theme=...)` — deprecated.
- Палитра — коралловый бренд-акцент в духе референса: `accent_color = "tomato"`,
  `gray_color = "slate"`, `radius = "large"`, `panel_background = "solid"`.
  Radix `tomato` задаёт шкалу, но заливка акцента переопределяется
  бренд-токенами: `design.theme.accent_scale_css` добавляет в `<head>` правило
  `.radix-themes.radix-themes{--accent-9/10/11/--accent-contrast}`. Причина:
  `tomato-9` под белым текстом даёт 3.87:1, а `#C6331B` — 5.40:1, поэтому
  кнопки библиотеки не опускаются ниже AA и не требуют правки каждого
  компонента. Удвоенный класс нужен из-за специфичности: Radix объявляет
  акцент в `[data-accent-color='tomato']` на самом узле темы, а `app.style`
  попадает в `body`, где это объявление переменную перекрывает. Для тёмной
  темы то же правило повторяется под `.dark` с её значениями.
- Токены — закрытый `TokenName` и значение одной из двух форм:
  `"<палитра>.<оттенок>"` (Radix, следует за темой) либо
  `"#RRGGBB@#RRGGBB"` (точный цвет, светлая@тёмная). Компонент ссылается на
  `var(--sis-*)`, конкретное значение выбирает конфиг.
- Тёмная тема переключается классом `dark` на корне Radix: его ставит
  `RadixThemesColorModeProvider` по системной теме или выбору пользователя.
  Светлые значения точных цветов Emotion кладёт классом на узел темы, тёмные
  объявляются правилом `.radix-themes.dark`; Radix-ссылки переключает сама
  палитра. `UiConfig.check_invariants` падает, если у точного цвета нет тёмной
  половины при `appearance` / `default_color_mode`, допускающих тёмную тему:
  иначе тёмный режим открылся бы наполовину. Одиночный HEX допустим только при
  явно светлой теме.
- Поверхности — лестница тонов, а не тени: `surface_chrome` (шапка, рейл,
  drawer) светлее холста `surface_page` (`#F7F8FA` на `#F3F5F8`), чтобы каркас
  читался отдельной плоскостью, а не провалом в контент; `surface_sunken` —
  колодцы (diff, код, вывод инструментов), `surface_card` — читаемые плоскости,
  `surface_raised` — композер и popover. Четыре уровня различаются тоном, а
  `raised` дополнительно отделяется тенью `ELEVATION.raised`; раньше сайдбар и
  шапка совпадали с холстом, а карточка — с композером, и каркас не читался.
  Холст красит
  `design.theme.page_background_css` — при `theme.has_background = false` у корня
  Radix нет своего фона, и роль страницы не работала бы; правило объявляет обе
  половины на узле темы, потому что класс `dark` ставится именно туда.
- `surface_muted_bg` — отдельная роль hover-заливки и внутренних плашек, а не
  хром: иначе рейл, ховер и чип получают один и тот же серый.
- Возвышение — ровно один слой: `card` (карточки действий) и `raised` (композер)
  из секции `[shadows]`. `design.theme.shadow_style` объявляет `--sis-shadow-*`,
  компоненты ссылаются на `ELEVATION.*`. Блюра нет: `backdrop-filter` на липкой
  шапке даёт джиттер в Chromium/Windows и делает снимок кадра недетерминированным.
- Радиусы — px-шкала `control 8 / surface 8 / card 16 / panel 24 / compact 4 /
  pill 999`: `em` зависел от кегля наследника и давал разные радиусы у одного
  токена, а Radix `radius = "large"` (6 px по шкале Radix) больше не подмешивает
  3 px от `small`.
  Кегли — `body/display/lead/body_sm/meta/micro` (rem); `body` — базовый 14 px
  интерфейса, ответ читается отдельной шкалой (`markdown_font_size` 15 px,
  `markdown_line_height` 1.75), `display` — 36 px, стартовый `hero` — 44 px;
  пункт меню 13 px/500 при строке из `SIZES.row` (40 px), метаданные 12 px,
  микро-подписи и хоткеи — 11 px. Текст получает кегль только из `TYPE.*`;
  Radix `size='1…9'` остаётся у контролов (кнопка, поле), а не у текстовых
  компонентов.
  Гарнитура задаётся `design/fonts.FONT_SANS` (system-ui → Segoe UI → Inter →
  Roboto → Arial) и объявляется на узле Radix `typography_css`; `body`
  перекрывается Radix, поэтому нужен удвоенный класс.
  Отступы — `SPACE.gap_xs/sm/md/lg` (4/8/16/24 px).
  Трекинг капса (`eyebrow_tracking` 0.1em) и заголовка (`title_tracking`
  -0.02em), интерлиньяж `h1` (`title_line_height` 1.2) и секционного
  заголовка (`heading_line_height` 1.3) задаются `[typography]` и приходят
  через `TYPE.*`; код, хэши и diff-строки берут `design/fonts.FONT_MONO`.
- Плотность и доступность — отдельные секции, а не цвета: `SIZES` (`touch_min`
  44 px, `touch_compact` 32 px, `row` 40 px), `ICONS` (`sm/md/lg/xl` = 14/16/18/20
  для `rx.icon(size=...)`), `BORDERS` (hairline 1 px, кольцо фокуса 2 px,
  акцентная полоса 3 px), `LAYERS`
  (header < sidebar < drawer < popover < critical; порядок проверяет
  `check_invariants`), `MOTION` (`fast/base/slow` = 120/180/400 ms + `easing`).
  Секции с длиной принимают только px: `em` плавал бы по кеглю наследника.
- Кольцо keyboard-focus видимо: WCAG 2.2 AA 2.4.7. `design.focus.focus_outline()`
  отдаёт `outline`/`outline-offset` из `[borders].focus` и токена `focus_ring`,
  а глобальное правило `.radix-themes :focus-visible` рисует то же кольцо
  контролам без своих props. Единственное исключение — композер: поле ввода и
  его обёртка не получают второе кольцо, потому что рамку уже держит карточка
  (`composer_field_css`). Границы приходят из `BORDERS.*`, их цвет — из токенов
  `border_*`.
- Стартовый экран прижат к композеру (`align_items = flex-end` + `gap_sm`):
  разрыв между подсказками и полем ввода остаётся ритмическим, вместо 150 px
  пустого поля. Знак продукта — глиф 32 px без плитки, подсказки — три
  карточки-сценария (на широком экране в ряд, на узком — колонкой), которые
  заполняют черновик и не меняют агента. Появление
  блока — `assets/motion.css` (`welcome-in`, fade + 8 px),
  длительность и кривая берутся из `--sis-motion-slow`/`--sis-motion-easing`
  (`design.theme.motion_style`), при `prefers-reduced-motion: reduce` анимация выключается в
  `assets/reduced-motion.css`. Снимок делает `animations='disabled'`, поэтому
  переход не попадает в baseline.
- Композер `chat/composer.py` один для ленты, стартового экрана и виджета
  поддержки: `composer_card(dock=..., state=ChatState, compact=...)` собирает
  поле и нижний ряд действий (`_composer_footer`). Состояние приходит
  параметром: виджет передаёт `SupportChatState`, поэтому ввод не дублируется в
  основном чате. `compact` прячет подписи чипов (остаются иконки с
  `aria-label`): в виджете 420 px подписи с иконками не помещаются. Поле
  занимает всю ширину карточки, действия идут строкой под ним: скрепка,
  «Контекст», триггер настроек ответа, микрофон и единственная primary-кнопка
  справа. `data-composer-dock` ставится только при `dock=True` (лента чата),
  иначе e2e нашёл бы два дока. Модель и глубина живут в поповере `_mode_menu`
  (`data-composer-settings`), `data-model-select`/`data-reasoning-select`
  остаются на элементах; поповеры параметров и контекста несут
  `z_index=LAYERS.popover`, чтобы карточка композера не перекрывала их текст.
  Триггер показывает компактную однострочную подпись модели
  (`compact_model_label`: провайдер отбрасывается, токены бренда
  капитализируются) и локализованную глубину (`chat.reasoning_*`), полный label
  модели — в `title`, доступное имя — `chat.composer.settings`; подсказка
  хоткеев перенесена в поповер. `_submit_slot` — одна кнопка: в `running` при
  пустом черновике и в `accepted` это графитовый «Стоп», в `running` с текстом
  — активная отправка в очередь; на паузе `awaiting_decision` «Стоп» скрыт,
  отправка активна только при тексте; в покое и терминальных статусах — Send,
  disabled без текста и остаётся в DOM. Отдельной «В очередь» рядом со «Стоп»
  нет. Плавающий лаунчер поддержки показывается только с `lg`, чтобы не
  перекрывать композер на 1024; на меньших ширинах поддержка открывается из
  меню/шторки. У внутреннего `rx.text_area` снята своя рамка
  (`border='none'`), иначе Radix-граница 1.57:1 складывалась с внешней и
  композер выглядел двойной рамкой. Обратный импорт
  `composer.py → chat/components.py` запрещён: `components.py` импортирует и
  реэкспортирует строители композера.
- Селектор модели собран на low-level `rx.select.root/trigger/content/item`:
  строка опции показывает бренд-знак, подпись, видимую мета-строку возможностей
  и полную hover-подсказку (`data-model-capabilities`, `title`, Radix tooltip);
  триггер несёт бренд выбранной модели, компактную подпись и `aria-description`
  с возможностями. Опция «Лучший (авто)» показывает нейтральный общий знак
  (пустой бренд) и локализованную подсказку автоматического выбора вместо
  ложных capability; выбор уходит в `modes.model='auto'`. Уровни reasoning в
  селекторе — динамические подписи `reasoning_labels` из capability выбранной
  модели; `_turn_modes()` отправляет только нормализованный допустимый уровень.
  Это покрыто `tests/unit/ui_reflex/test_model_picker.py` и `test_fork_ui.py`.
- Ответвление разговора: у финального ответа (`_feedback_row`) есть действие
  `data-answer-action="fork"` (скрыто у busy/ошибки/пустого ответа и в
  support-виджете). `start_fork` создаёт локальный черновик с темой, выдержкой
  и счётчиком, сохраняет выбранные модель/агента/reasoning и ведёт в `/chat` без
  записи на сервер; первый `send` уходит через `StartForkedTurnUseCase`, после
  чего показывается карточка ветки (`branch_card`, `data-branch-origin`) в
  пустом экране и над лентой; reload берёт `page.fork`. Исходная история в UI не
  дублируется, идентификаторы источника в карточку не выводятся.
- Поле ввода растёт само и не тянется мышью: `resize='none'`, высота от одной
  строки до `components.composer_field_max_rows` (5), дальше внутренняя
  прокрутка. Считает `assets/composer-autosize.js` по фактическому
  `line-height` браузера; предел строк приходит атрибутом
  `data-composer-max-rows`, поэтому второй список размеров не появляется.
  Программная запись `value` (очистка после отправки, вставка текста) тоже
  пересчитывает высоту через сеттер прототипа: React не порождает `input`;
  повторная запись того же значения и чужие изменения DOM пересчёт не планируют.
  Тот же скрипт публикует `--sis-composer-offset` — расстояние от низа окна до
  верхней границы дока; по нему шторка инспектора заканчивается выше поля
  ввода (`design.layout.inspector_drawer_height`). Offset пересчитывается на
  каждом `sync()`, включая любые childList-мутации внутри `[data-chat-panel]`
  вне ленты (`[data-transcript]`), поэтому появление/исчезновение соседних
  доков HITL/steer/fork сразу сдвигает границу шторки.
- Границы разделены по роли: `border_default` — разделители и карточки,
  `border_control` — граница поля ввода и других контролов, `border_strong` —
  сильная рамка. Только `border_control` обязан давать 3:1 к соседнему фону.
- Акцент — одна роль: действие. `accent_brand`, `accent_solid` и
  `accent_text` сведены к кораллу `#C6331B` (5.4:1 на белом), а `on_accent` и
  `on_danger` задают текст на заливке. Выделение текста (`selection_bg`),
  пузырь пользователя (`message_user_bg`), активный пункт навигации
  (`nav_active_bg`/`nav_active_text`) и кольцо фокуса (`focus_ring`) — отдельные
  нейтральные токены: коралл больше не означает фон, выбор или фокус.
- Пары «фон/текст» неразлучны: `success_bg`/`success_text`,
  `danger_bg`/`danger_text`. Зелёный `#73B077` и красный `#FF7B76` годятся
  только как заливка: как текст они дают 2.5:1, а между собой в градациях серого
  неразличимы (1.02:1), поэтому рядом обязательны знак и иконка.
- Solid-заливки действий — свои пары с текстом на ней: `success_solid`/
  `success_solid_hover`/`on_success`, `danger_solid`/`danger_solid_hover`/
  `on_danger`. Radix-палитры для этого не годятся: `green-9` под белым текстом
  даёт 3.2:1, `red-9` — около 4:1.
- Бейджи состояний собирает `design.badges.status_badge`: Radix soft-бейдж берёт
  пару «шаг 3 + шаг 11», у зелёного и янтарного это 4.21:1 и 4.25:1 — ниже AA.
  Роль (`neutral`/`accent`/`success`/`warning`/`danger`) выбирает пару токенов.
- Компоненты не обращаются к палитре напрямую: `rx.color(...)` и HEX в
  `src/ui_reflex` запрещены контракт-тестом, исключение — адаптер
  `design/theme.py`, который и разворачивает токены.
- `--sis-*` объявляются через `rx.App(style=...)`, а не через `style` Theme:  `Theme._render` в 0.12.1 перезаписывает `css` (`theme.styles.global`), и
  пользовательский style молча теряется. `App.style` попадает в
  `theme.styles.global.body`, поэтому Radix-alias (`var(--gray-1)`) резолвится:
  `--sis-*` наследуются узлом `.radix-themes`, а Radix эти имена не объявляет.
  Переменную, которую Radix объявляет на самом узле (`--accent-*`), так
  переопределить нельзя — нужен `<style>` с большей специфичностью.
- Бренд берётся из `BRAND.name`: `title` всех страниц и оба видимых заголовка;
  строки `'Sisyphus'` в коде нет (проверяется тестом).
- Геометрия: `LAYOUT` (sidebar/nav/workspace/высоты, `content_width` 720 —
  единая колонка ленты, композера и карточек разделов; `workspace_max_width`
  1280 — предел full-bleed зон (кроме чата: его `main` не ограничен,
  чтобы инспектор стоял у правого края); `page_padding` 24; `drawer_width`,
  `drawer_padding` 0.75rem для шторок, `form_width` 560 как осознанное
  исключение из колонки), `SIZES`, `ICONS`,
  `BORDERS`, `FOCUS`, `LAYERS`, `MOTION`, `RADII`, `TYPE` и `SPACE` для
  собственных `rx.box`; `theme.radius` управляет только Radix-компонентами.
  Одноразовые ширины полей, `width='100%'`, `100dvh`, `env()` и `em`-отступы
  остаются в коде: это свойство одного компонента или viewport-примитив, а не
  решение о плотности.
- `COMPONENTS` (`[components]`) — геометрия **общих** блоков, у которых больше
  одного потребителя: сторона плитки-иконки (36 px), знак пустого состояния и
  стартового экрана (32 px), высота плитки-сценария (7rem), предел дока решений
  (40vh), ширина реплики (90%), предел роста поля ввода (5 строк), ширина
  поповеров контекста/уведомлений (22rem), ширины полей версии/формата и
  сравнения версий (150 px) и селекта шаблона (200 px), окно поддержки
  (420×640 px; на узком экране — вьюпорт за вычетом `page_padding`). Правка
  одного значения меняет несколько экранов сразу, поэтому оно живёт в конфиге и
  закреплено тестом.
- `DATETIME` (`[datetime]`) — форматы клиентского момента: `short_ru`,
  `short_en`, `title`. Локали — отдельные поля, а не словарь: ветки `rx.cond` в
  `components/time.py` литеральные, иначе `moment` тянет в бандл все локали.
  Значение формата проверяется по форме и остаётся литералом на этапе сборки.
- Оболочка: рейл разделов (224 px) — `<nav>` с `aria-label`, шапка — `<header>`,
  колонка контента — `<main id="workspace-main" tabindex="-1">`; skip-link —
  нативный `<a>` и первый фокусируемый элемент, он переводит фокус в `<main>`.
  Шапка (`header_height` 64 px) держит крошку «Личное пространство» 11 px
  капсом и имя раздела 12 px/600; справа — переключатель темы и триггер
  инспектора. Активный пункт навигации — заливка `nav_active_bg`, вес 600 и
  левая полоса `BORDERS.accent` 3 px при строке `SIZES.row` 40 px, поэтому
  выбор не держится на одном оттенке.
- Рейл собран из визуальных групп `SectionGroup` (`MAIN` — «Сегодня», «Чат»;
  `CONTEXT` — «Память», «Подключения»; `FUTURE` — «Цели», «Исследования») с
  подписями-капсом; видимость по-прежнему задаёт `Menu`
  (`PRIMARY`/`SECONDARY`/`UTILITY`/`HIDDEN`), а `SectionGroup` отвечает только
  за порядок и заголовок блока. «Цели» и «Исследования» — рабочие
  `PRIMARY`-разделы `/goals` и `/research` в группе «Дальнейшее». Ниже групп
  идут «История», служебные
  «Документация»/«Настройки», личность владельца (аватар, имя, «Личное
  пространство») и переключатель ширины. Кнопка меню аккаунта в футере имеет
  `aria-label` из `nav.profile_aria`, открывает «Настройки» и «Выйти»; раздела
  «Профиль» в реестре нет, поэтому `data-nav='profile'` не ставится. Активная
  заливка/полоса рейла и `aria-current='page'` относятся к разделам реестра.
  Иконочные утилиты шапки, тема, колокольчик и вторичные ghost/soft-кнопки
  используют `color_scheme='gray'` или явные токены; это закреплено тестом
  `test_ui_accent_discipline.py`. Якорная навигация «Настроек» и «Истории»
  помечена `data-anchor-nav='true'`; `assets/anchors.js` (подключён в `app.py`
  рядом с `docs-links.js`) наблюдает за секциями и ставит `data-active`/
  `aria-current` текущему якорю, а `assets/anchors.css` рисует ту же
  полосу/заливку, что у рейла.
- Узкая колонка собирается `design.layout.narrow_container(children, width=...)`
  и помечается `data-narrow-column`: это `box` с `width='100%'`,
  `max_width` из токена, `min_width='0'` и `margin='0 auto'`. Radix `Container`
  для колонки не годится: он ставит `flex-shrink: 0`, а `max-width` держит не на
  себе, а на внутреннем `.rt-ContainerInner` с дискретной шириной `size`
  (448/688/880/1136). Поэтому токен не ограничивал колонку, и в двухпанельных
  «Настройках» она выходила за `main` (на 1024–1280 — под обрезку).
  `min_width: 0` позволяет flex-родителю сжать колонку до остатка ряда, ширина
  ряда — продуктовая ось `content_width`. Применяется к одноколоночным экранам
  (настройки, справка, формы, пустые состояния). Full-bleed зоны —
  транскрипт, карточки решений, списки истории и рейл навигации — в колонку не
  оборачиваются: она урезала бы ширину и отодвинула полосу прокрутки от края
  области контента. Проверяют `tests/unit/ui_reflex/test_narrow_container.py` и
  e2e `test_settings_and_profile_fit_product_column` (колонка внутри `main`,
  правый край формы провайдера достижим, горизонтального скролла нет).
- Политика `RunFollower`, интервалы watcher'а и размер истории —
  `ReflexSettings` (`SISYPHUS_REFLEX_*`), читается один раз при импорте
  `chat/state.py`.
- Текст подписей использует оттенки 11–12: 9–10 в Radix — фоны, а не текст.
- Markdown-ответы: `design/markdown.py` переопределяет дефолтные
  `p/ul/ol/li/code/pre` (inline-отступы перебивали CSS) и задаёт стили
  таблиц, цитат, ссылок и разделителей; `h1–h6` нормализованы — кегль от
  markdown-токена (1.3…0.88), вес 600 и компактные отступы, чтобы
  заголовки внутри ответа не кричали гигантским кеглем; широкие таблицы
  скроллятся внутри сообщения. Списки задают `list-style-type` и
  `list-style-position` явно, иначе reset Reflex скрывает маркеры; шапка
  таблицы — на `surface_muted_bg` с весом 600. Fenced code получает шапку с
  языком в верхнем регистре (пусто — без подписи, для подсветки fallback
  `text`) и кнопку копирования `rx.set_clipboard(value)`; `use_raw=False`
  по-прежнему запрещает исполнение сырого HTML. В `component_map` нет
  реактивных `Var`/`t()`: карта компилируется в функцию рендера, и хук
  состояния внутри неё ломает порядок хуков React (#310). Кнопка кода несёт
  статический fallback `chat.copy` из каталога, а актуальную локаль ставит
  `assets/transcript.js` (`syncCodeCopyLabels`) по `aria-label` действия
  копирования ответа в том же сообщении.
- Вне конфигурации осознанно: event handlers, статусы/переходы run, права
  доступа, тексты кнопок и бизнес-правила.

Изменения темы/токенов — build-time: нужен `make.exe ui-build` (или auto
ensure в `make up`/E2E) и перезапуск UI; `reflex-compile` делает только
Python-компиляцию, а `BaseAppConfig.reload()` пересобирает Python-кэш, но не
frontend.

### Схемы оформления и выбор пользователя

`config/ui.toml` несёт несколько схем `[palettes.<имя>]`, а `default_palette`
задаёт схему поставки. Схема — полный набор семантических токенов: компоненты
говорят ролями, поэтому вторая палитра не требует правки компонентов.

- Все схемы попадают в документ сразу (`design.theme.palette_override_css`), под
  `html[data-sis-palette="<имя>"]`. Схема поставки остаётся безусловной, чтобы
  первый кадр не зависел от JS. Селекторы с атрибутом специфичнее `body`,
  `:root` и `.radix-themes`, иначе значения поставки перебивали бы выбор.
- Активная схема — предпочтение профиля: `app.users.palette` (NULL — схема
  поставки) и `SetPaletteUseCase`. Набор имён приходит из конфигурации UI,
  поэтому новая палитра не требует миграции CHECK-констрейнта.
- `PrincipalState.palette` отдаёт схему в оболочку (`data-palette`), а
  `assets/palette.js` переносит её на `<html>`, на узлы `.radix-themes`
  (Radix-акцент и нейтраль) и запоминает в `localStorage`. Сервер не рендерит
  страницу под конкретного пользователя, поэтому `localStorage` — подсказка
  против вспышки чужой схемы при перезагрузке; источник истины — профиль.
- Порталы Radix рендерятся отдельными узлами `.radix-themes`; скрипт выставляет
  акцент и им, иначе меню и тултипы остались бы на шкале схемы поставки.
- `theme-color` в `manifest.json` и `<meta>` — константа бренда: PWA-иконка не
  следует за схемой аккаунта, это осознанное ограничение.

- Карта схем (`window.__sisPalettes`) и `assets/palette.js` подключены в `<head>`
  сырыми `rx.el.script`, а не `rx.script`: `rx.script` оборачивает тег в Helmet,
  и тот появляется только после монтирования React, то есть уже после первого
  кадра со схемой поставки. Порядок в head — «карта, затем скрипт».
- Кадр до проверки сессии не несёт `data-palette`: скрипт запоминает первый
  увиденный атрибут как подсказку, и схема поставки «отравила» бы выбор
  пользователя. Наблюдатель схемы слушает только атрибут
  (`attributeFilter: ['data-palette']`), а наблюдатель порталов ставится после
  появления `body`: скрипт исполняется из `<head>` до его разбора.

Контраст палитры закреплён тестом: `tests/unit/infrastructure/test_ui_palette_contrast.py`
считает WCAG-отношения для пар «текст/фон», «граница контрола/фон»,
«кольцо фокуса/фон» в обеих темах и падает при смене цвета без пересчёта.
Параметризация идёт по схемам из файла поставки, поэтому новая палитра без AA
не проходит гейт.
Матрица покрывает все роли поверхностей (page/sunken/chrome), placeholder поля
ввода, границу контрола на каждой поверхности и глиф на акцентной подложке;
отдельные проверки фиксируют лестницу поверхностей (карточка светлее холста и
колодца) и правило «графика на tinted-поверхности — `accent_text`».
E2E проверяет, что заливка Radix-акцента заменена бренд-цветом и что
переключение класса `dark` меняет и палитру, и токены; визуальный baseline —
`tests/support/visual_baseline.py` (запись: `SISYPHUS_UPDATE_VISUALS=1` на
стабильном снимке).

### Сглаживание потока в DOM

Сервер пишет дельту пачками, UI опрашивает журнал адаптивно, и каждый опрос
приносит полный текст ответа. Перепарсивать markdown всех сообщений на каждую
дельту и сглаживать посимвольно через `rx.State` (десятки перерисовок в
секунду) нельзя. Поэтому проекция помечает `streaming='1'` только ответ
ассистента текущего запуска; компонент отдаёт его как `data-streaming="true"`
на пузыре, а адрес сглаживания —
`[data-message="assistant"][data-streaming="true"] [data-message-text]`.

`assets/transcript.js` держит полный текст в `WeakMap` по текстовым узлам
(`TreeWalker`) и показывает префикс, дописывая остаток в
`requestAnimationFrame`: меняется только `nodeValue`, структура markdown не
пересобирается. Скорость адаптивная — сглаженная оценка символов/с по
приростам, clamp, буфер около 220 мс и догон накопленного отставания.
Собственные записи помечаются в `WeakMap` и отфильтровываются наблюдателем
(вместе с мутациями вне ленты), поэтому observer → paint → observer не
зацикливается и чужие рендеры не планируют кадр; маска применяется в microtask
`MutationObserver`, до кадра.
При `prefers-reduced-motion: reduce` сглаживание не запускается (смена
настройки в рантайме тоже учитывается). Терминал, отмена, `aria-busy="false"`
и `pagehide` показывают полный текст сразу; копирование читает полный текст
через `restore → чтение → paint` в одном задании. Пока ответ пишется, лента
получает `aria-live="off"` (значимые шаги озвучивает announcer), после
завершения — снова `polite`.

## Даты и время

Проекция отдаёт дату **парой**: готовая локализованная строка и ISO-поле
`{field}_iso` (например `created_at` / `created_at_iso`). Строка нужна для
`title`, серверных текстов и E2E-ассертов, ISO — для отображения на клиенте.
Пара обязательна: строка форматируется серверной локалью, ISO от локали не
зависит вообще, и без неё компоненту нечего рисовать.

`components/time.py::iso_moment(iso, locale_var=...)` собирает момент:
`rx.cond` на две ветки `ru`/`en`, в каждой `locale` — **литерал**. Динамический
`Var` в `locale` заставляет `Moment` импортировать `moment/min/locales`, то есть
все локали moment в бандл; литерал подключает один модуль локали. Часовой пояс —
`utc=True`, а не `tz='UTC'`: строковый пояс тянет `moment-timezone@0.6.5`
отдельной библиотекой. Наши даты и так в UTC, поэтому `utc=True` сохраняет
серверную семантику.

Сами форматы приходят из `[datetime]` (`DATETIME.short_ru`/`short_en`/`title`):
одно место правки для обоих экранов. Формат — литерал на этапе сборки, поэтому
инвариант бандла сохраняется; ключи локалей фиксированные поля, потому что новая
локаль всё равно требует новой литеральной ветки в компоненте.

`absolute_title(server_string)` возвращает `title` с абсолютной строкой: у
`Moment` клиентский `with_title` бесполезен, потому что `Moment` —
`NoSSRComponent` и до гидратации отдаёт пустоту. Текстовый фолбэк в первом кадре
не ставится (иначе дата мигает дважды: строка → пустота → момент), высоту строки
держат соседние элементы. Пустое ISO даёт прочерк без `Moment`.

Видимая дата собирается только через `components/time.py::timestamp`: одна кегль
`TYPE.meta` (12 px), табличные цифры, `nowrap` и полный `title` с годом и UTC из
того же момента. Серверная короткая строка (`15.11 13:30`) в `title` не попадает:
она не отвечает на вопрос «какой это год и пояс». Тон различает уровни, но не
размер: `emphasis='subtle'` — дата как хвост строки, `chip=True` — отдельный блок
(срок действия ссылки). `as_='span'` нужен, когда дата продолжает уже начатую
строку (`v3 · дата`): блочный элемент внутри текста дал бы вложенный абзац.
`absolute_title` с полной строкой остаётся для подсказки без видимого значения.

Заменены шапка разговора и запуска, «Сегодня», история (разговоры, запуски,
решения), память, цели, MCP и настройки. Относительных форм («2 ч назад») нет: в read-модели нет поля
«обновлено», а такой текст без таймера устаревает через минуту.


Вес бандла измеряется `du -sb .web/build` после `reflex export --frontend-only`:
пара A/B (moment включён/выключен) даёт +99 KB raw / +22 KB gzip.

## «Сегодня»: старт, композер и концепты

Стартовый экран отвечает на вопрос «что делать дальше», а не показывает три
равноправные пустые зоны. Порядок `today._today_content`:

1. шапка: eyebrow `TYPE.micro` капсом, `h1` `TYPE.display` (36) в две строки с
   акцентом только на второй и lead `TYPE.lead`; декоративные бейджи-псевдочипы
   убраны, чтобы не дублировать «Личное пространство» и не выглядеть фильтрами;
2. `composer_card(dock=False)` и подсказка под ним; подсказка видна только при
   пустом черновике и исчезает с первым введённым символом;
3. «Продолжить работу» (`data-today='queue'`): строки ожидающих предложений
   ведут в `/review/<proposal_id>`, постоянная строка памяти — в `/memory`.
   Пустая очередь — одно состояние с действием «Спросить ассистента», а не
   карточка на треть экрана; очередь стоит выше остальных блоков, потому что
   требует решения человека;
4. «Активность»: компактные зоны `data-today='active'`/`'finished'` со
   счётчиками; пустая зона остаётся одной строкой внутри своей карточки.
   Обновление — общий `icon_button('refresh_cw')` с `data-action='refresh-today'`.

`h1` остаётся семантическим заголовком раздела: видимый слоган — оформление,
доступное имя — «Сегодня», поэтому навигация скринридером и e2e совпадают.
Отправка с «Сегодня» идёт через `ChatState.send`: ход продолжает активный
разговор и уводит на `/chat/<id>`, а «Новый диалог» остаётся в чате. Панели
чата на экране нет, поэтому `_chat_notice` показывает `ChatState.notice` рядом
с общим `WorkspaceState.notice`: отказ отправки и загрузки каталога виден там,
где пользователь нажал кнопку.

Колонка «Сегодня» — `content_width` (720), инспектора на экране нет:
`_content()` отдаёт композер, продолжение работы и активность, а ширина `main`
остаётся читательской.
`data-today`, `data-action='refresh-today'` и счётчики сохранены для
unit-тестов и e2e.

## Дельта состояния: один список на окно

Списки, которые разделы загружают (`pending`, `runs`, `conversations` в
`RunsState`; `memory_files`, `memory_history`, `memory_diff`, `memory_inbox`,
`memory_skills` в `MemoryState`), — единственные массивы в дельте. Производные
представления (`active_runs`/`finished_runs`, `filtered_conversations`,
`review_items`) объявлены backend-only (`@rx.var(backend=True)`), а подписи,
флаги и `has_memory_*` в `MemoryState` вычисляются `@rx.var` из уже загруженных
полей и не дублируют массивы. Компонент строит строки из источника
через `rx.cond`, поэтому вкладка/фильтр и адресация не присылают вторую копию
окна. Правила фильтрации живут в `workspace/derivations.py` без Reflex, а
`title_folded` в строке разговора — нормализованный ключ клиентского поиска.
Контракт закреплён `tests/unit/ui_reflex/test_workspace_wire_state.py`.

## «Память»: вкладки, файлы, куратор и скиллы

Раздел `/memory` загружает обзор через `MemoryUiFacade.overview` и имеет
вкладки `files` / `history` / `inbox` / `skills` (`memory_tab`,
`normalize_memory_tab`; неизвестное значение не сбрасывает выбор). Вкладка
грузится лениво (`ensure_tab_loaded`), а query `?tab=<tab>&revision=<id>`
применяет `apply_route_query` — по нему уведомление `memory.updated` ведёт в
`/memory?tab=history&revision=<revision_id>` (`memory_route`). Уведомление о
предложении куратора скиллов открывает `/memory?tab=skills&proposal=<id>` и
передаёт `proposal` в `apply_route_query`.

- **Файлы.** Слева список `.md` активной ревизии (`MEMORY.md` первым с бейджем
  ядра), справа редактор пути/содержимого с фактическим размером и лимитами.
  Сохранение/удаление передают `expected_revision = memory_active_revision`;
  при `VersionConflictError` показывается блок «Файл изменён» с кнопкой
  «Обновить» (`refresh_memory_file`), которая перечитывает файл без перезаписи.
- **История.** `memory_history` — строки ревизий (`memory_revision_row`: автор,
  дата, число файлов, изменённые пути), выбранная ревизия строит diff к
  родителю (`memory_diff_rows`, ограничение числа строк). Откат доступен
  только для неактивной выбранной ревизии (`memory_restore_disabled`), требует
  подтверждения и создаёт новую ревизию; при конфликте активной ревизии
  показывается `history_conflict` и список перечитывается.
- **Предложения.** `memory_inbox` — pending-заметки inbox; отсутствующий текст
  показывается как `inbox_content_missing`, удаление (`discard`) без
  подтверждения; конфликт уже обработанной заметки освежает список.
- **Скиллы.** `memory_skills` — список и форма полей (`name`, `description`,
  `when_to_use`, `when_not_to_use`, `steps`, `boundaries`, `verification`);
  сохранение/удаление передают `expected_revision` SHA-256, при конфликте
  показывается `skill_conflict` и список обновляется. При выключенном слое —
  честное `skills_disabled_*`.
- **Куратор скиллов и предложения.** Над списком скиллов — `_skill_curator_panel`
  (`components/memory_skill_proposals.py`): disabled-состояние при выключенном
  кураторе, кнопка «Проанализировать диалоги и обновить скиллы»
  (`request_skill_curation` → `MemoryUiFacade.request_skill_curation`), статус
  задачи с polling (`poll_skill_curation`, fast/slow и LISTEN/NOTIFY wake),
  последний анализ и пауза. Список предложений фильтруется по статусу
  (`set_memory_skill_proposal_filter`), загружается лениво через
  `ensure_tab_loaded` и показывает бейджи статуса, auto-вердикт/риск, число
  источников и дату. Выбор предложения (`select_memory_skill_proposal`) тянет
  `get_skill_proposal` и серверный `skill_proposal_diff` (field-level + unified,
  с ограничением строк/длины); Approve/Reject/Edit/Rollback идут через фасад,
  конфликт и чужой id дают единый безопасный notice без раскрытия
  существования, Rollback и Reject подтверждаются `confirm_dialog`. Правка
  предложения использует те же человеческие поля `UserSkillFields`, что и форма
  скилла (`skill_form_fields` из `memory_skill_fields.py`), без
  metadata/include_tools/frontmatter.
- **Управление.** Тумблеры чтения и актуализации — `rx.switch` с постоянной
  подписью и статусом; события `set_memory_read_paused`/
  `set_memory_update_paused` принимают `bool`. Запрос куратора
  (`request_memory_curation` → `request_memory_curation_use_case`) показывает
  исход `queued/already_running/no_input/paused/disabled/failed`; пока статус
  `pending`/`running`, UI опрашивает `get_memory_curation_status_query`
  (`poll_memory_curation`, первые опросы чаще, затем реже; лимиты
  `CURATION_MAX_POLLS`/`CURATION_MAX_POLL_ERRORS` дают честное «ещё
  выполняется»/«статус недоступен»), в терминале перечитывает обзор и историю.
  Кнопка недоступна при выключенном кураторе, паузе или активной задаче.
- **Forget All.** Опасная зона внизу раздела с `confirm_dialog` («Очистить
  память»): текст предупреждает, что удалятся файлы, история и inbox, а скиллы
  и разговоры останутся; результат `content_cleaned=false` показывается как
  частичная очистка, а не как успех.
- **Выключенная память.** При `FILE_MEMORY_ENABLED=false` компонент рисует
  `_disabled_state` с `data-memory-disabled` (без вкладок и операций), а не
  пустые списки. Ошибки и локальные notice сбрасываются/переезжают по общему
  контракту `_local_notice`/`_NOTICE_SUBSTATES`.

## Графики Plotly в ответе

- `charts/plotly_spec.py` разбирает fenced-блок с info-string `plotly`:
  `PLOTLY_FENCE_LANGUAGE='plotly'`, `MAX_CHART_SPEC_CHARS=48_000`,
  `MAX_CHARTS_PER_MESSAGE=4`. `sanitize_plotly_chart` принимает JSON-объект
  `{'data': 1..12 трейсов, 'layout': ...}` только с JSON-примитивами и
  конечными числами; разрешены типы `scatter`, `bar`, `pie`, `histogram`,
  `box`, `heatmap`, `violin` (алиасы `line` → scatter с `mode='lines'`,
  `area` → scatter с `mode='lines'` и `fill='tozeroy'`). Запрещены ключи
  `images`, `image`, `backgroundimage`, `mapbox`, `map`, `geo`, `template`,
  `geojson`, `topojsonurl`, `source`, `src`, `sourcetype`, `href`, `url`,
  `link`, строки с `<`/`>` и внешними URL, `javascript:`/`data:`/`vbscript:`,
  `NaN`/`Infinity`; `layout.width` отбрасывается, `layout.height` клампится
  200..800, неизвестные ключи layout игнорируются. `extract_plotly_charts`
  вырезает не более четырёх валидных блоков из markdown; невалидный, слишком
  большой или лишний блок остаётся обычным fenced-кодом.
  `strip_plotly_blocks_streaming` скрывает завершённые блоки и незавершённый
  хвост `plotly` из потокового текста.
- `blocks/charts.py::plotly_chart` рисует sanitized-фигуру через
  `rx.plotly.cartesian` с безопасным `config={'displaylogo': False,
  'responsive': True}`, `use_resize_handler=True` и
  `style={'width': '100%', 'minHeight': '280px'}`, `aria-label` из
  `chat.chart.aria`; обёртка `[data-plotly-chart="true"]`.
- `chat/wire.py`: `split_streaming_timeline` применяет
  `strip_plotly_blocks_streaming`; `normalize_timeline_citations` для ответа
  ассистента (не streaming) вырезает графики: `text` — очищенный markdown,
  `charts` — список фигур; у всех message-элементов есть `charts` (у user —
  `[]`). `blocks/chat.py::message_bubble` рисует графики после markdown (и
  разбирает статический dict без `charts`), а
  `chat/share_state.py::normalize_share_messages` нормализует share тем же
  парсером. Промпт основного агента описывает формат и требует только реальные
  данные без внешних URL/скриптов; зависимость — `plotly>=7.3.0`.

## Вложения черновика и ручное сжатие

- `chat/attachments_state.py::ChatAttachmentsState` + `chat/attachments_ui.py`
  дают ограниченные съёмные текстовые вложения черновика основного чата:
  `txt`/`md`/`csv`/`docx`/`pdf` извлекаются платформенным generic-экстрактором
  (`src/infrastructure/chat_attachments/`), проверяются лимиты числа файлов,
  размера и суммарных символов, вложения остаются только в памяти черновика и
  не пишутся в `app.run_events`, память или внешние хранилища. При отправке
  блоки `<attached_file ...>` дописываются после текста пользователя, а
  недоверенное содержимое помечается; при флагах `composer_attach=off` кнопка
  скрепки скрыта, при `on` (поставка) доступна.
- `chat/compact_draft.py`: распознаёт директиву `/compact [focus]` в черновике
  и удерживает её до безопасного хода (`chat.compact_draft.busy`/`too_long`/
  `pending`), не отправляя скрытый флаг; исполнитель разбирает префикс и
  снимает его перед моделью, передавая `manual_compaction` в configurable.
  Результат (`compacted`/`skipped_*`/`failed`) и оценка контекста видны во
  вкладке «Параметры» инспектора.
- `chat/sharing_flag.py` — единый UI-признак доступности шаринга: рубильник
  `[sharing].enabled` закрывает действие и уже созданные ссылки; share-срез
  строится без metadata, citations и результатов инструментов.

## Действия композера: скрепка, контекст и микрофон

Поле ввода занимает всю ширину карточки, а действия стоят **одной строкой под
ним**: скрепка, «Контекст», триггер настроек ответа, затем микрофон и
единственная primary-кнопка справа. «Контекст» — поповер `chat/composer.py`
(`ComposerContextState` из `chat/composer_actions.py`): при открытии перечитывает
подтверждённые объекты платформы с нейтральной ссылкой `context_ref` (цели),
выбранный объект показывает чипом-подсказкой черновика (в команду хода он не
входит). Триггер настроек — поповер `_mode_menu` с компактной подписью модели и
локализованной глубиной. Отправка — единственное действие, вынесенное к правому
краю; микрофон стоит левее неё, а не вместо. Ряд не переносится: на узком
экране подписи чипов скрываются (ниже `md` остаются иконки с
`aria-label`), иначе отправка уезжала бы на вторую строку влево и переставала
читаться как главное действие.

Состояние действий — `FeatureConfig` (`off | soon | on`): `composer_attach=on`
включает вложения черновика, `composer_mic=on` — микрофон. Микрофон работает
без серверного события: запись, отправку на `/api/transcribe` и вставку текста
делает `assets/mic.js`, поэтому кнопка включается признаком `client_driven`, а
не наличием `EventHandler`.

Голосовой ввод: `MediaRecorder` (webm/opus) → `POST /api/transcribe` с
`X-Sisyphus-CSRF` → текст ставится в поле ввода до отправки. Аудио не
сохраняется, распознавание локальное (faster-whisper на CPU) — детали в
[src_infrastructure_speech](src_infrastructure_speech.md). Состояние записи
объявляет `[data-mic-status]` (`role="status"`, `aria-live="polite"`), подписи
приходят из каталога атрибутами `data-mic-*`: ассет не знает локаль. Микрофон
ищет поле и статус в карточке `[data-composer-card]` нажатой кнопки, поэтому
основной чат и виджет поддержки не перехватывают ввод друг друга. Отказы
`/api/transcribe` различаются по `payload.code` (`speech_unavailable`,
`unsupported_audio`, `too_large`, `too_long`, `empty_audio`,
`empty_transcript`, `unauthenticated`, `csrf_rejected`), а не сводятся к
общему `mic_failed`; неизвестный код остаётся общим.

Неактивное действие помечается `aria-disabled`, а не `disabled`: нативно
выключенная кнопка выпадает из tab-порядка, и причину недоступности нельзя ни
прочитать, ни навести. `data-composer-action="attach|mic"` — селектор для тестов.

Кольцо фокуса поля снято: Radix рисует его на обёртке `.rt-TextAreaRoot`, а
границу держит карточка композера (`composer_field_css`). Второе кольцо спорило
с рамкой и выглядело как двойной контур.

## Состояния раздела: загрузка и тон уведомления

`WorkspaceState.loading` — **только первичная загрузка** раздела: он ставится в
`_primary_load`, который отдаёт клиенту кадр «загружаем» до чтения БД
(промежуточный `yield` в событии обязателен, иначе дельты уходят только в конце и
скелетон не виден). Скелетон показывается по условию «идёт загрузка **и** строк
ещё нет» (`helpers._empty_or_skeleton`), иначе при обновлении заполненного
раздела он мигал бы на каждом событии.

`notice_kind` (`error|success|info`) есть в `WorkspaceState` и `ChatState`, а также
в `ChatView`: текст и тон меняются одной операцией (`_notify`), прямое
присваивание `self.notice` запрещено и проверяется тестом. Тон выбирает пару
токенов через `design.badges.notice_tone`/`tone_pair`: ошибка — `danger_*`,
подтверждение — `success_*`, информация (пауза, деградация, «занято») —
янтарная `notice_bg`, как раньше. Плашка — `rx.callout` с `color_scheme='gray'`
и явной заливкой: палитра Radix остаётся выключенной. Необязательный
`on_close` добавляет кнопку закрытия с `aria-label` из `common.close`; общий
`WorkspaceState.notice` и `ChatState.notice` используют его через
`dismiss_notice`, а `on_load_route` сбрасывает глобальное сообщение при любом
переходе между разделами (раньше — только для `review`). Исключение — причина
редиректа: `show_route_notice` помечает сообщение флагом
`_notice_survives_route`, и оно переживает ровно один переход в целевой раздел
(«Разговор недоступен.»), чтобы пользователь увидел причину на экране, куда
его перенаправили; `dismiss_notice` снимает и флаг.

Локальные сообщения разделов (`memory_notice`, `mcp_notice`, `llm_notice`,
`docs_notice`, `research_notice`, `share_notice`) держат собственный
`*_notice_kind`: успех и отказ одной операции больше не рисуются одной плашкой.
Текст и тон пишутся вместе (`sections.memory/_notify`, `sections.mcp/_notify`,
`sections.settings/_notify`, `sections.docs/_notify`,
`ChatState._set_share_notice`). Общий
builder — `helpers._local_notice`: `role='alert'` + `aria-live='assertive'` для
`error`, `role='status'` + `aria-live='polite'` для успеха и информации.
`role`/`aria-live` задаются литералами в ветках кондишена: подставить их `Var`
нельзя без потери атрибута, а `aria_live`-проп `callout` перекрывается его
собственным дефолтом. Сброс при смене пользователя — `_reset_local_notices`.

Сообщение раздела — либо объяснение состояния (слой выключен, лимит, пустой
каталог), либо исход последнего действия. Итог загрузки решает один контракт —
`sections/notices.py::settle_load_notice`: при перечитывании по следам действия
(`keep_notice=True`) непустое сообщение действия сохраняется, а объяснение
пишется только когда сообщения нет; обычная загрузка (`keep_notice=False`)
выставляет объяснение и сбрасывает прошлое. Так отказ операции на выключенном
слое не подменяется текстом «слой выключен», то есть причина отказа не
скрывается. Перечитывание идёт через `WorkspaceState._reload_after_action` с
`keep_notice=True`, поэтому успех и отказ остаются на экране, а `_load_section`
и явное «Обновить» их сбрасывают. При смене раздела сообщение покинутого экрана
стирает `_clear_departed_section_notice` (`research`, `memory`, `mcp`,
`settings`, `goals` через `_NOTICE_SUBSTATES`, `docs`; для `history` —
раскрытый след запуска вместе с его
сообщением): результат прошлой операции не должен выглядеть состоянием текущего
каталога.

## Кнопка-ссылка: `<a>`, а не `<a><button>`

Навигация с внешним видом кнопки — `design/links.py::link_button`: один узел
`rx.link` (`<a href>`), один tab-stop, роль ссылки. Пара `rx.link(rx.button(...))`
рендерится как `<a><button>`, то есть даёт два фокусируемых элемента на одно
действие и роль, зависящую от того, куда попал фокус.

Подпись — ключ каталога через `t()`; доступное имя — видимый текст, `aria-label`
его не дублирует. Варианты: `solid` (`accent_solid`/`on_accent`) — единственное
главное действие экрана, `soft` (`surface_muted_bg`/`text_secondary`) и `ghost`
(`text_primary`). Кольцо фокуса, радиус, пресс-таргеты и воздух берутся из
`focus_outline()`, `RADII.control`, `SIZES.touch_*` и `SPACE`; `data-action` и
дополнительные `data-*` остаются на самой ссылке, поэтому e2e-селекторы не
меняются.

## Нативные компоненты вместо самописа

- **Меню аккаунта** — `rx.popover.root/trigger/content/close`. Открытие живёт в
  DOM Radix: `profile_menu_open`/`toggle_profile_menu`/`close_profile_menu`
  удалены, Escape, клик вне и возврат фокуса на аватар даёт компонент.
  `on_click` на дочерней кнопке триггера не ставится: иначе
  `RadixThemesTriggerComponent` оборачивает её в `Flex` и перехватывает
  собственный обработчик. Портал рендерится в отдельном Theme-узле, поэтому
  контент объявляет `--sis-*` через `token_style(UI)`. Кнопка меню аккаунта не
  несёт `data-nav='profile'`: контракт навигации остаётся у пунктов рейла.
- **Язык и тема в настройках** — `rx.segmented_control.root/item`
  (`type='single'`). Выбранный сегмент остаётся фокусируемым, стрелки
  переключают значение, AT читает группу, а не набор кнопок.
  `data-locale-switch`, `data-locale-option` сохранены на элементах. Событие
  группы приходит как `str | list[str]`, поэтому сеттеры нормализуют список.
- **Схема инструмента MCP** — `rx.code_block(language='json', can_copy=True)` с
  собственным `copy_button`: стандартная кнопка говорит `Copy code`. Подпись
  копирования локализована (`workspace.mcp.copy_schema`), копируется то же
  значение, что показано. Заливка и радиус — токены; палитра подсветки остаётся
  темой `one-light`/`one-dark` самого React Syntax Highlighter, потому что она
  задаётся токенами подсветки, а не семантическими цветами интерфейса.
- **Кейкапы горячих клавиш** — `rx.text.kbd` (Radix `Kbd`, нативный `<kbd>`).
  Цвет, фон, рамка, радиус, отступы и моноширинный шрифт задаются props из
  токенов: собственный `color` Radix (`--gray-12`) перекрыт `text_primary`,
  поэтому самописный `rx.el.kbd` не нужен.

## Принятые ограничения

Нативные компоненты, которые в этом UI сознательно не используются: замена
ухудшила бы поведение или сломала контракт, а не упростила код.

- **`rx.tabs` для разделов.** Раздел — маршрут и якорь, а не вкладка: `tabs`
  ломает deep-link, кнопку Back и `Alt+1…8`.
- **`rx.scroll_area` вместо контейнера транскрипта.** Компонент рендерит
  собственный viewport, `data-transcript` перестаёт указывать на фактический
  скроллер и ломается связка с `assets/transcript.js`.
- **`rx.data_table`/`rx.table` для списков.** Списки — карточки; GridJS тянет
  свою вёрстку, цвета и скролл.
- **`rx.toast` вместо inline-notice.** Inline-сообщения контекстны и не
  перекрывают композер и safe-area.
- **`rx.progress`.** Реального прогресса нет, фейковый — ложь; спиннера
  достаточно.
- **`rx.hover_card`.** Тултипов хватает, rich-preview не нужен.
- **`rx.portal`.** В 0.12.1 отсутствует.
- **`rx.radio_group`/`radio_cards` для перечислений.** `rx.select` уже даёт
  `name` для формы, выгоды нет.
- **Широкий `rx.moment`.** State хранит готовые строки дат; динамический
  `locale` тянет все локали в бандл, поэтому `components.time.iso_moment`.
- **Прямой `rx.container` и `rx.blockquote` в markdown.** Ширины `container`
  дискретны и не совпадают с токенами, а тег `blockquote` уже нативный; CSS —
  правильный слой.
- **`rx.badge` вместо status-dot и `rx.card` вместо кастомных
  card-поверхностей.** Плашка спорит с единственным акцентом экрана, а
  `.rt-Card` пересекается с e2e-фильтрами HITL и памяти.

## Отклонения от референсного макета

Дизайн-референс задаёт плотность, но не является шкалой: часть его чисел —
следствие демонстрационных данных. Осознанно взято иное:

- ответ ассистента — 15 px с интерлиньяжем 1.75 вместо 14/1.85: на 15 px
  интерлиньяж 1.85 читается рыхло;
- `h1` экрана — 36 px (`TYPE.display`) вместо 37: значение из шкалы, а не
  одиночное число;
- отступы — `SPACE` 4/8/16/24 вместо тридцати разных значений макета;
- коралл — знак и главное действие, а не 6–8 ролей: ссылки и активный пункт
  остаются на графите, иначе акцент перестаёт указывать на действие;
- радиус модалки — 16 px (`RADII.card`) вместо 19: шкала из трёх ступеней
  важнее одного числа, а диалог не должен быть меньше карточки;
- инспектор — от 1536 px (`xl`), история разговоров — постоянная колонка от
  1680 px (`105em`, порог из арифметики 224 + 48 + 260 + 720 + 320 = 1572): на
  1280/1440 третья постоянная колонка не помещается рядом с лентой и рейлом,
  поэтому инспектор открывается шторкой из шапки, а история — шторкой до `105em`;
- сетка карточек раздела — `repeat(auto-fill, minmax(min(100%, 19.5rem), 1fr))`
  вместо `rx.breakpoints`: брейкпоинты измеряют вьюпорт, а предел `main` у
  раздела меняется 720 → 1280 независимо от окна, и медиазапрос на 1280 дал бы
  три карточки по 229 px внутри колонки 720;
- мобильная навигация — drawer из бургера, а не нижняя панель макета: шесть
  основных разделов плюс history и служебная группа docs/settings — нижняя
  панель превратилась бы в две строки иконок и отняла бы высоту у ленты.

Числа макета, которые совпадают с нашими токенами (колонка 720, nav 224,
шапка 64, база 14/1.6, радиусы 8/16), правятся только через `config/ui.toml`.

## Длительные действия: нативный `loading`

`rx.button(loading=...)` показывается, пока обработчик держит флаг в состоянии;
флаг ставится **до** первого `yield`, иначе кадр с индикатором уходит клиенту
только после ответа. Контракт:

- проверка ключа провайдера — `llm_testing` (id провайдера);
- первичная загрузка раздела — `loading`.

`loading` заменяет children спиннером, поэтому доступное имя держат видимая подпись + `title`; `aria_label` остаётся у иконочных действий.


## Лента чата: владелец скролла

Контейнер транскрипта — `rx.auto_scroll` (`div` с `overflow='auto'` и нативным
прижатием к низу, пока пользователь у границы). Своё правило «новый ввод
возвращает прижатие» и паузу при чтении истории держит `assets/transcript.js`:
у компонента нет внешнего переключателя, а его `ResizeObserver` пересоздаётся на
каждый рендер, поэтому листенер `scroll` вешается один раз на каждый узел
`[data-transcript="true"]` и снимается при его замене. Одновременно могут быть
смонтированы основной чат и виджет поддержки: корни помечены
`data-chat-surface="main|support"`, явные действия скрипта адресуются своей
поверхности, а не первой ленте документа. Мутации дельт батчатся в
`requestAnimationFrame`; явная отправка реплики прокручивается плавно, при
`prefers-reduced-motion` — мгновенно. Второго `ResizeObserver` в скрипте нет.

Единственный владелец скролла сохраняется: у панели чата своего `overflowY` нет,
а у транскрипта нет `overflowY`-стиля — `overflow` приходит от компонента.
Read-only страница ссылки использует тот же контейнер с маркером
`data-transcript="readonly"` и без pin-логики: читатель сам решает, где стоять.
Верхний отступ ленты задан `SPACE.gap_md`, горизонтальное переполнение скрыто:
край скролла не режет кнопки действий под плашкой сообщения.

Кнопка «Вниз» позиционируется не от композера, а внутри общего
relative-контейнера ленты (`_transcript` и кнопка — flex-колонка, `flex: 1`,
`min-height: 0`): `bottom: var(--sis-space-sm)`, видимость по-прежнему включает
CSS-сосед `[data-transcript][data-unpinned="true"] ~ [data-transcript-action="bottom"]`.
У транскрипта есть нижний резерв `calc(touch_min + gap_sm)`, чтобы последний
контент прокручивался выше кнопки; `--sis-composer-offset` остаётся только у
шторки инспектора. Скролл-владелец по-прежнему один — `rx.auto_scroll`
транскрипта.

Терминальный исход `cancelled`/`failed`/`interrupted` без ответа ассистента
оставляет в `timeline` компактную строку `kind='status'` под репликой
пользователя (`data-terminal-status`, причина и кнопка «Повторить» →
`retry_turn`); у `failed` рядом есть ссылка на настройки модели
(`open-model-settings` → `/profile/settings`). Исход хранится на сообщении
пользователя и переживает следующий ход; после reload его восстанавливает
`list_runs_query` по `run_id`, а `merge_history_rows`/`reload_history_messages`
сохраняют поля при перечитывании истории. Если ответ ассистента уже есть,
строка не дублируется. Верхний баннер `notice` не повторяет этот исход
(`ChatState.notice_visible` скрывает баннер при inline-строке статуса и на
паузе HITL с карточками), а оценки/повтор у сообщения с `outcome` скрыты:
несостоявшийся ответ не получает 👍/👎 и «Повторить» в пузыре.

## Клавиатура и доступность

Горячие клавиши реализованы в `assets/shortcuts.js` (`rx.App(head_components=...)`):
обработчик живёт в браузере и не отправляет каждый `keydown` на сервер, а сводит
действие к клику по существующей кнопке или фокусу. Контракт с компонентами —
`data-*`-атрибуты (`data-nav`, `data-nav-href`, `data-action="new-chat"`,
`data-chat-surface`, `data-chat-input`, `data-approvals`, `data-conversation`);
скрытая SPA-ссылка `data-nav-target` нужна только разделу без видимого пункта
рейла, у которого есть горячая клавиша. «Документация» и «Настройки»
(`Alt+8`) — видимые служебные ссылки и открываются обычным `<a>`. Карты
`SECTIONS`/`ACTIONS` в JS и таблица действий в «Настройках» строятся из
Python-реестра (`SHORTCUT_SECTIONS` в `workspace/navigation.py`,
`SHORTCUT_ACTIONS`/`shortcut_rows` в `workspace/shortcuts.py`); расхождение и
таблицу `docs/user/09-settings.md` ловит
`tests/contract/test_shortcuts_registry.py`.

Фокус `Alt+M` не ставится одним синхронным вызовом: переход раздела заменяет
разметку, и узел уходящего экрана исчезает уже после `focus()`, оставляя фокус
на `body`. Обработчик удерживает фокус по кадрам в пределах 1.5 с, возвращая его
на живой видимый узел, а любое действие пользователя (клавиша, клик) удержание
прекращает.

| Клавиши | Действие |
|---|---|
| `Alt+1…8` | переход между разделами рейла |
| `Alt+N` | Новый чат (при необходимости сначала открывает «Чат») |
| `Alt+M` | Фокус в поле сообщения |
| `Alt+D` | Прокрутка к карточкам подтверждения и фокус на первой кнопке |
| `Esc` | Снять фокус с поля ввода |
| `Enter`/`Space` | Активировать строку истории (элемент с `role="button"`) |

Навигация и доступность:

- Skip-link «К содержимому» — первый элемент в tab-порядке; основное окно имеет
  `id="workspace-main"` и `tabindex="-1"`.
- Кнопки разделов — Radix `button` с `aria_label` и focus-outline; собственные
  кликабельные `rx.box` (строки истории) получают `role="button"`, `tabindex="0"`
  и `:focus-visible` через токен `focus_ring`.
- Подтверждение предложений намеренно не привязано к клавише: `Alt+D` только
  приводит к карточкам, решение принимается явным кликом (HITL-инвариант).
- Ограничение: сочетания с `Alt` может перехватить ОС/браузер; перенастройка
  шорткатов не предусмотрена. Полный порядок фокуса Playwright не проверяет —
  только конкретные переходы и фокус поля.

### Формы

`helpers._form_field` — единственная точка сборки поля: постоянная подпись
(`html_for` + `id`) над контролом и подсказка под ним. Пример значения живёт в
`placeholder`, а не в подписи: после ввода имени поля не должно исчезать.

При известном `for_id` подсказка получает `id` вида `{for_id}-hint`, а контрол —
`aria-describedby` на этот id (`control.set(custom_attrs=...)`, потому что
произвольный ARIA-атрибут не входит в объявленные props Radix-поля).

`aria-invalid` намеренно **не выставляется**: серверные ошибки приходят общим
уведомлением раздела и не привязаны к конкретному полю, поэтому пометка «поле
неверно» была бы ложью — скринридер сообщил бы об ошибке, не указав, в каком
поле. Тест `tests/unit/ui_reflex/test_form_a11y.py` фиксирует отсутствие
атрибута, а не его наличие.

Auth-поля (`auth/components._field`) держат текущий `placeholder` (на него
опираются E2E-сценарии входа) и добавляют постоянную подпись с `html_for`.

## Workspace shell

Одна страница `/` с закреплённой шапкой над зоной контента и навигацией слева.
Сайдбар и шапка — sticky-панели: при скролле контента они остаются на месте.
Сайдбар по умолчанию развёрнут, сворачивается кнопкой внизу панели;
подписи скрываются через `display`, а в схлопнутом виде название раздела
дублируется тултипом. При ширине меньше `md` (62em в Reflex 0.12.1) постоянный
сайдбар скрыт, а разделы открываются из drawer в шапке; начиная с `md` панель
видна постоянно.

Раздел выбирается ссылками сайдбара (`rx.link`) и восстанавливается из URL:
прямые маршруты `/today`, `/research`, `/memory`, `/mcp`, `/goals`, `/review`,
`/history`, `/docs`, `/profile/settings`, `/chat`, `/chat/[conversation_id]`
открывают тот же экран после reload и Back. «Исследования» — рабочий раздел
группы «Дальнейшее»; подсветка сайдбара и история переходов совпадают с
разделом. `WorkspaceState.open_section` остаётся для программного перехода и
сам возвращает канонический адрес раздела.

### Первый кадр: проверка сессии вместо формы входа

Пререндер prod-сборки не знает cookie-сессию, поэтому `PrincipalState.authenticated`
в нём равен `False` независимо от пользователя. Форма входа по этому дефолту
мелькала перед вошедшим, а `is_hydrated` не годится: гидратация заканчивается
только после чтения всех read-моделей и мигает на SPA-переходах.

Поэтому `PrincipalState.auth_checked` («сессия проверена хотя бы раз»)
выставляется в `finally` у `on_load` и `ensure_valid`, включая ранние выходы и
сброс principal, а `workspace_page()` выбирает третье состояние:

    rx.cond(auth_checked, rx.cond(authenticated, shell, login), boot)

`_boot_page()` — нейтральный скелет (`rx.skeleton`, `role='status'`,
`aria-busy`, `aria-label` из `common.loading`, фон `surface_page`) без
`data-nav`, `data-palette` и `data-locale`: он не публикует ни навигацию, ни
язык, ни схему и ничего не знает о владельце. Пульсация скелетона выключается
существующим правилом `.rt-Skeleton` в `assets/reduced-motion.css`.

### Инспектор чата и история в drawer

Чат — единственный экран с правой панелью: `workspace/components/inspector.py`
собирает `rx.el.aside` шириной `LAYOUT.inspector_width` (320) с тремя
вкладками `rx.tabs` — «План» (`ChatState.todos` — шаги задачи, сводка
`Готово {done} из {total} шагов` (RU-ключ `chat.inspector.plan_progress`) и
мини-бар прогресса), «Действия» (`ChatState.activity`, то есть проекция
`app.run_events`, сводка запуска и ссылка в `/history`) и «Параметры»
(модель, глубина, режим исполнения и блок оценки контекста/`/compact` —
только чтение). Активная вкладка по умолчанию — «Действия» и хранится в DOM
(`default_value='actions'`): переключение не отправляет websocket-событие и не
требует поля в `rx.State`. Подтверждённые объекты контекста (`context_ref`)
показывает чип «Контекст» композера, а не вкладка инспектора.

Порог панели — `xl` (96em = 1536 px): на 1280 и 1440 статичная колонка скрыта,
а то же тело открывается `rx.drawer` справа, триггер которого стоит в шапке; на
1536 и шире колонка занимает 320 px рядом с лентой. Портал шторки получает
`style=token_style(UI)`, иначе `--sis-*` в отдельном Theme-узле не резолвятся.
Шторка живёт внутри полосы чата: сверху её ограничивает шапка
(`top=header_height`), снизу — верхняя граница дока композера
(`height=design.layout.inspector_drawer_height()`). Высоту дока публикует
`composer-autosize.js` как `--sis-composer-offset`, поэтому окно не доходит до
поля ввода и не перекрывает его, даже когда поле выросло до пяти строк; без
скрипта действует резерв из тех же токенов. Содержимое шторки прокручивается
внутри окна (`overflow_y='auto'`): на низком вьюпорте вкладка «Действия» не
обрезается. Колонка ленты держит `flex='1'`,
`min_width='0'` и `max_width=720`, поэтому
сжимается до остатка ряда, а не выталкивает инспектор за экран. Для чата
`chat_view`, `main` и внешний контейнер не ограничены `workspace_max_width`:
колонка ленты 720 px центрируется auto-margin'ами в свободной части между
колонкой истории (от `105em`) и инспектором, а инспектор пристыкован к правому
краю окна; при скрытом инспекторе колонка центрируется по всей ширине.
Остальные экраны остаются на `content_width`
(720), пока их внутренние сетки не перестроены своими кластерами.

В «Настройках» тема — нейтральный `rx.segmented_control` (`variant='surface'`,
`color_scheme='gray'`), как палитра и язык; сегменты несут `data-theme-option`,
`aria-pressed` и `data-active`, а выбор уходит в браузер через
`set_color_mode`. `THEME_OPTIONS` в `design/appearance.py` — единый список
режимов и ключей подписей для меню шапки и сегментов настроек; подписи языков —
`LOCALE_LABEL_KEYS` в `i18n.catalog` поверх `LOCALES`, без локального дубля на
экране. `run_view.agent_label` локализует имя агента (сырой `agent_id` остаётся
в проекции и `title`); в истории используются `status_badge`, а не сырые
soft-бейджи.

Якорная навигация «Настроек» и «Истории» помечена `data-anchor-nav='true'`;
`assets/anchors.js` (подключён в `app.py` рядом с `docs-links.js`) наблюдает за
секциями и ставит `data-active`/`aria-current` текущему якорю, а
`assets/anchors.css` рисует ту же полосу/заливку, что у рейла.

Постоянная колонка истории разговоров (`_history_sidebar`, 260 px, свой
`overflow_y='auto'`) смонтирована в `chat_view` первой в ряду, перед панелью
чата, и только при `ChatState.has_conversations` (`rx.cond` по флагу, а не по
списку): на приветствии и без истории она не занимает ширину. Видимость задаёт
`display=rx.breakpoints(custom=...)` с порогом `105em` (1680 px) из
`components_history.py`; арифметика порога: рейл 224 + боковые отступы 48 +
колонка 260 + лента 720 + инспектор 320 = 1572 px, на 1536 колонка с
инспектором не помещается. Внутри — общая `_history_list` (заголовок, строки
`data-conversation` с удалением или пустое состояние). Ниже `105em` колонка
скрыта (`display: none`), и история открывается шторкой `_history_drawer` из
шапки панели; триггер шторки и сама шторка остаются доступными на всех ширинах.

### Метаданные документа

`app.py` собирает `<head>` через `design.metadata`: `document_head(UI)` ставит
иконки `/favicon.svg`, `/favicon.ico`, `/apple-touch-icon.png`, manifest, два
`theme-color` под светлую и тёмную схему, `og:type`/`og:site_name` и
Twitter-карточку (`twitter:card`/`twitter:image`); `og:image` выводит
`add_page(image=...)` ровно одним тегом на страницу — дубль в общем `<head>`
запрещён и проверяется `test_branding_metadata.py`. `page_meta(...)` добавляет
`og:title`/`og:description` и Twitter-пару маршрута, canonical при заданном
`[brand] public_base_url` и `noindex`.
Заголовки и описания разделов — проекция `SECTION_REGISTRY` в
`workspace/navigation.py` (`SECTION_TITLES`/`SECTION_DESCRIPTIONS`);
динамические маршруты получают статический заголовок раздела, поэтому тема
разговора в `<title>` не попадает. `/share/[token]` и
catch-all всегда нейтральны и закрыты `noindex`, остальные страницы
индексируются только при `APP_ENV=prod`.
Файлы лежат в `assets/`: `manifest.json`, `og-default.png` и иконки
копируются в `.web/public` при компиляции, замена — теми же именами с
пересборкой.

Шапка держит крошку «Личное пространство» и название текущего раздела, а
справа — переключатель темы и триггер инспектора (до `xl`). «Документация» и
«Настройки» — видимые служебные ссылки внизу рейла; имя владельца в футере —
кнопка меню аккаунта: аватар открывает «Настройки» и «Выйти». Кнопка выбора
темы в «Настройках» — нейтральный `rx.button` с `color_scheme='gray'` и явными
токенами (`nav_active_bg`/`text_primary` для активной,
`surface_muted_bg`/`text_secondary` для остальных): выбранная тема больше не
выглядит главным действием страницы. `run_view.agent_label` локализует имя
агента запуска (сырой `agent_id` остаётся в проекции и `title`), а в истории
используются `status_badge`, а не сырые soft-бейджи. Раздел описан в
`SECTION_REGISTRY`: маршрут, иконка Lucide, описание для meta, группа меню
(`primary`/`secondary`/`utility`/`hidden`) и визуальная группа рейла.
Подпись не дублируется в коде — это ключ каталога `nav.<key>`, поэтому новый
раздел без пары RU/EN падает на импорте `navigation`. `SECTIONS`,
`SECTION_ROUTES`, `SECTION_TITLES`, `SECTION_DESCRIPTIONS` и
`SHORTCUT_SECTIONS` — производные реестра; порядок `SECTIONS` совпадает с
порядком меню, а цифры `Alt+1…8` остаются явным полем раздела. Адреса вне
реестра собирают builders `section_route`/`conversation_route`/`review_route`; фиксированные литералы маршрутов в UI-модулях запрещены
контракт-тестом. Навигация различает `router.route_id` — matched route
pattern 0.12.1 (`/chat/[conversation_id]`) — и браузерный `router.url.path`
(`/chat/<id>`), поэтому редирект не путает шаблон с конкретным адресом; для
fallback/канонизации используется `replace=True`, чтобы не плодить записи Back.
Иконки
иконочных действий собирает `design/buttons.py::icon_button`: `aria-label`
всегда из каталога, `type="button"`, размер 32/44 px, варианты на токенах и
`data-icon-button` для e2e.

| Раздел | Состояние | Источник |
|---|---|---|
| Сегодня | Реализован | `ListPendingProposalsQuery` + `ListRunsQuery` |
| Документация (служебная ссылка) | Реализован (read-only) | Файлы `docs/user/**/*.md` |
| Память | Реализован | `MemoryUiFacade`: файлы/история/inbox, куратор, скиллы, предложения и ручной анализ |
| MCP | Реализован | пользовательские HTTP-коннекторы |
| История | Реализован | чаты, запуски, история решений |
| Чат | Реализован | `ChatState` |
| Подтверждения (`/review`) | Реализован | карточки proposals и решение |
| Цели | Реализован | карточка цели, запуск, проверка и решение пользователя |
| Исследования | Реализован | фоновые задачи: карточка, статус и готовый результат |
| Уведомления (колокольчик) | Реализован | read-model + счётчик |
| CLI-токены | Реализован | список, одноразовый показ и отзыв |
| Настройки | Реализован | язык, модели, CLI-токены, удаление аккаунта |

Инварианты:

- UI не импортирует `src.domain`: запуски/предложения приходят как application
  DTO, а не сущности домена.
- Очередь решений — проекция существующего `Proposal`, а не второй lifecycle.
  `WorkspaceState.decide` вызывает `ResolveApprovalUseCase`; при завершённом
  batch'е — `ResumeRunUseCase`, затем передаёт разговор в
  `ChatState.open_conversation_force`. Навигация не отменяет run.
- `open_conversation_force` отличается от обычного открытия только отсутствием
  guard'а по `BUSY_STATUSES`; новый follower подхватывает активный run, старый
  останавливается по смене `_run_id`.
- Если решения batch'а записаны, а `resume` не удался, строка run получает
  `needs_resume` и кнопку «Продолжить»: `GetRunResumePlanQuery` перечитывает
  durable-решения, `ResumeRunUseCase` ставит run в очередь, чат подхватывает
  журнал. Правки повторно не применяются.
- Запросы (`ListRunsQuery`, очередь proposals) собираются
  один раз при сборке контейнера на готовых адаптерах: backend выбирается до
  сборки потребителей, поэтому пересборки после переключения хранилища нет.
- После reload маршрут сохраняет раздел (`on_load_route`); без маршрута
  открывается «Сегодня».

## Раздел «Документация»

Раздел строится обходом `docs/user/` (`src.application.support.docs.load_documents`),
а не списком ссылок в коде: новый файл появляется в UI без правок компонентов.
Колонка оглавления — 260 px (`LAYOUT.docs_nav_width`), строки — нативные
кнопки во всю ширину с левым выравниванием, высотой 36 px: Radix ghost-button
давал отрицательные margin и перекрывал соседние строки. Иконка у каждого
пункта не рисуется: подпись страницы важнее одинаковых файловых значков, а
группа (имя подкаталога) показана вторичной строкой. Выбранный пункт получает
`aria-current="page"`, фон `accent_subtle_bg` и акцентную полосу слева — это не
единственный признак: подпись остаётся текстом.
Подпись страницы — её первый заголовок `#`, для файлов без заголовка — имя файла
без числового префикса; группа — имя подкаталога; порядок задают числовые
префиксы имён, `README` открывается первым как вводная страница. Служебные имена
(`.` или `_` в начале) и не-markdown не показываются. Заголовок первого уровня
снимается из текста: его рисует заголовок раздела, поэтому название не
дублируется. При входе в раздел `on_load_route`/`open_section` открывают первую
статью реестра автоматически (если только пользователь не вернулся к оглавлению
кнопкой «Документация»); пустое состояние остаётся для явного возврата к
оглавлению.

Текст читается из файла при открытии (`read_document`), в состояние попадает не
больше `MAX_DOC_CHARS` с явной пометкой об усечении. В заголовке страницы видно
человекочитаемое название, а не путь файла: `02-chat.md` остаётся деталью
каталога. Повторный клик по «Документация» в рейле и кнопка «К оглавлению»
сбрасывают выбранный документ и возвращают к списку разделов.

Границы:

- путь разрешается только внутри каталога справки и только для markdown: `..`,
  абсолютный путь и не-markdown отклоняются, а UI показывает причину, а не
  пустой экран;
- `use_raw=False` — разметку задаёт markdown, HTML из файла не исполняется;
- ссылки между страницами (`02-chat.md`) не уводят SPA на несуществующий
  маршрут: `assets/docs-links.js` читает путь открытой страницы из
  `data-doc-path` (контейнер `#docs-content`), разрешает относительную ссылку и
  нажимает кнопку оглавления `[data-doc="…"]`; внешние адреса, якоря и `mailto:`
  остаются обычными ссылками;
- каталог читается из рабочего дерева, поэтому в образе без `docs/user/` раздел
  честно сообщает «Справка недоступна», а не показывает пустое оглавление.

## Auth и multi-user

Страница сначала показывает вход. `PrincipalState` не хранит токен: его выдаёт
HTTP-роут (`auth/routes.py`) в HttpOnly-cookie, а состояние читает cookie из
handshake и проверяет через `SessionAuthService.resolve`; `user_id` и роль берутся
только из проверенной сессии. Login/logout идут через `fetch` + reload, чтобы
новый Socket.IO-handshake принёс cookie; `X-Sisyphus-CSRF` и `Origin` защищают
эти мутации.
`ChatState`/`WorkspaceState` читают principal через `get_state(PrincipalState)`,
вызывают `ensure_valid()` (перепроверка в БД не чаще раза в 5 с) и не используют
`SISYPHUS_REFLEX_USER_ID` для UI. Logout отзывает сессию в `app.sessions`; если
revoke не удался, HTTP-роут возвращает `503 ok:false` и **не** удаляет cookie:
локальный выход не должен выглядеть завершённым при живой серверной сессии.
При успехе reload очищает дочерние состояния; polling журнала останавливается с
причиной `session_revoked`.

Допуск по роли — только `PrincipalState.require_role(*roles)`: он читает роль из
свежего DTO сессии. Публичный `role` служит отображению и не является основанием
для авторизации.

Ограничение: MFA/OIDC не реализованы; для внешнего доступа нужен reverse proxy
с TLS и проксированием `/auth/*` (роуты живут на корне, не под `backend_path`).
JSON-тела `/auth/*` ограничены политикой `auth/body_limit.py` (`pre_read`,
32 КиБ, `413 payload_too_large` до обработчика); `/api/v1` (64 КиБ) и
`/_upload` (6 МиБ) использует общая таблица политик `runtime/body_limit.py`
(`BodyLimitMiddleware`/`BodyLimitPolicy`: `Content-Length` и фактический поток,
проброс `PayloadTooLargeError` после начала ответа, `Connection: close`,
локализованный JSON через `auth/http.py::localized_error_response`), общий ключ
проверенного principal в ASGI scope объявлен в `auth/principal_scope.py`.
`/api/transcribe` читает запись общим helper'ом `read_request_body_limited` с
пределом `SpeechTranscriptionService.max_audio_bytes` и отвечает кодом
`too_large`. `PayloadTooLargeError` проходит `api_error_guard` и `json_body` без
подмены на `500`/пустой ввод, поэтому chunked или заниженный `Content-Length`
даёт `413 payload_too_large` и на `/api/v1`, и на `/api/v1/tokens`. CSRF-проверка
mutating `/auth/*` и `/api/transcribe` централизована в
`csrf_protected`/`csrf_rejection` (`auth/http.py`), cookie-путь `/api/v1`
использует тот же `csrf_rejection` до сессии; Bearer, preflight и `/share/*` не
затрагиваются. Ошибки middleware (401/403/413/429) собираются через
`localized_error_response` с `Content-Type`, `Content-Length`,
`Cache-Control: no-store`, `WWW-Authenticate`/`Retry-After` по необходимости.
База reset-ссылки
(`_canonical_reset_base_url`) при пустом `brand.public_base_url` принимает
только origin из effective `allowed_origins()`: точный origin запроса, `Origin`
с тем же хостом или за прокси, срезающим порт в `Host`, схему из
`X-Forwarded-Proto` и единственный разрешённый origin с тем же хостом.

### Bearer для `/api/v1`

`auth/bearer.ApiTokenAuthMiddleware` стоит на `auth_app` снаружи cookie-барьера
и работает только на `/api/v1`; `/auth/*`, `/share/*`, `/_upload` он не трогает.
Если заголовок `Authorization` есть, cookie не рассматривается: иначе браузер с
живой сессией маскировал бы отозванный CLI-токен. Проверенный principal кладётся
в `scope['state']['sisyphus.api_principal']` с признаком источника
`sisyphus.api_auth_source`, поэтому роутер читает его через `api_principal()` и
`api_auth_source()`, а не по строке-литералу.

Проверка кэшируется в процессе на окно `API_TOKEN_RECHECK_SECONDS` (5 с, при
переопределении `SISYPHUS_API_TOKEN_RECHECK_SECONDS`; stale-limit 60 с, до 1024
записей): это гарантия отзыва, а не мгновенная инвалидация уже выданного ответа.
Общий механизм — `ConfirmationCache` из
`src/application/identity/confirmation.py` (ключ — SHA-256 credential, успешный
ответ переиспользуется в окне, отрицательный инвалидирует запись, сбой
хранилища до stale-limit отдаёт последний подтверждённый principal; cookie-сессия
подтверждается `SessionConfirmation`/`confirm_session` из
`application/identity/auth.py` с тем же окном 5 с и явным сбросом при
logout/disable/reset). Парольный scrypt в PostgreSQL-адаптере выполняется через
`asyncio.to_thread`, не блокируя event loop UI/API.
Отказы: `401` единый для неверного/отозванного/истёкшего/чужого токена (с
`WWW-Authenticate: Bearer` и `no-store`), `429` с `retry_after_seconds` при
throttle `token:…`, `503 auth_unavailable` при недоступной БД — CLI не должен
удалять рабочий токен из-за сбойной проверки. Создание токена возможно только
cookie-сессией (`403 cookie_required` для Bearer); список и отзыв работают и по
Bearer, поэтому `sisyphus logout` отзывает свой токен им же.

## Маршруты и импорт

- `/`, `/today`, `/research`, `/profile/settings`, `/docs`, `/memory`, `/mcp`,
  `/goals`, `/review`, `/history`, `/chat`, `/chat/[conversation_id]` — прямые
  ссылки на предметные окна (один `workspace_page`); неизвестный путь
  открывает «Сегодня».
- `WorkspaceState.on_load_route` восстанавливает раздел из URL; неизвестный
  маршрут открывает «Сегодня» с notice.
- Публичный `/_upload` монтируется Reflex; `UploadSizeLimitMiddleware` на
  `api_transformer` отклоняет тело больше 6 МБ по `Content-Length` и факту
  потока ответом `413` с `code: payload_too_large` и `params: {max_bytes}`.
  Обработчик проверяет размер до чтения, а на reverse proxy `/_upload` нужно
  дополнительно ограничить.
- Окна истории явные: разделы показывают «Показаны последние N» и кнопку
  «Показать ещё» (шаг 50, максимум 200); это не полнотекстовый поиск.

## Кэширование статики и справки

`runtime/static_cache.StaticCacheMiddleware` подключён в `auth/routes.py` рядом с
`BodyLimitMiddleware` и ставит `Cache-Control` по пути, методу и статусу,
не читая тело и не перезаписывая уже заданный заголовок. Хешированные
`/assets/<name>-<hash8>.(js|css|woff2)` при 200/304 — `immutable`; HTML-маршруты
и корневые файлы `public/` — `must-revalidate`; иконки — час; `/share/*` и
`/_upload/*` — `private, no-store`; `/auth/*`, `/healthz`, `/readyz`, `/_event` —
`no-store`; 404 под `/assets` — `no-store` без `immutable`. WebSocket-scope не
трогается. HTML ревалидируется намеренно: иначе старая страница ссылается на
удалённые чанки.

`ApiTokenAuthMiddleware` добавляется после неё, то есть оказывается снаружи:
отказ Bearer-запроса (`401`/`429`/`503`) политика кэша уже не увидит, поэтому
middleware ставит `Cache-Control: no-store` (и `WWW-Authenticate` для `401`)
сама.

Сборка печёт `.br` и `.gz` (`frontend_compression_formats` в `rxconfig.py`);
reverse proxy не сжимает повторно (`gzip off`) и включает HTTP/2.

`ChatState.on_load` читает каталог моделей и список разговоров только на
`/chat` и `/chat/<id>`. `WorkspaceState` держит свой список только для раздела
«История», поэтому в `_load_section('chat')` его нет. Справка
(`UserDocsService` из `src/application/support/docs.py`) кэширует обход и
прочитанные страницы по подписи дерева (`mtime_ns` + размер) через
`DocsCatalogPort` (`FileDocsCatalog` в
`src/infrastructure/support/user_docs.py`): повторное открытие не читает файлы,
правка страницы инвалидирует кэш; application не выполняет файловый I/O.

## Запуск

```sh
uv.exe sync --locked
make.exe ui-build             # полная prod-сборка фронтенда + manifest свежести

make.exe worker               # исполняет
make.exe memory-worker        # куратор файловой памяти (opt-in, отдельный процесс)
make.exe reflex-run           # http://localhost:8913 (legacy `reflex run --env prod`)
```

`make.exe ui-build` запускает `python -m src.ui_reflex.run --build-only`: в
run-context (`__REFLEX_COMPILE_CONTEXT=run`, `REFLEX_ENV_MODE=prod`) выполняет
`_compile_app()` и `build.setup_frontend_prod(Path.cwd())`, затем атомарно
пишет `.web/.sisyphus-ui-build.json` с LF. Manifest хранит content-fingerprint
явных frontend-входов: `src/ui_reflex/**`, `assets/**`, `rxconfig.py`,
`config/ui.toml`, `config/i18n/*.toml`, `src/infrastructure/config/ui.py`,
`pyproject.toml`, `uv.lock`, `reflex.lock/package.json` и
`reflex.lock/bun.lock`, версию Reflex и build-влияющие env/порты
(`REFLEX_*_PORT`, `REFLEX_ENV_MODE`, `REFLEX_API_URL`, Vite-флаги,
`SISYPHUS_UI_*`/`SISYPHUS_I18N_*`). Backend-код (`src/application`,
`src/domain`, `src/infrastructure` кроме UI-конфига), tests и docs в
fingerprint не входят; mtime не используется.

`make.exe reflex-compile` остаётся Python-компиляцией (`reflex compile`) и
Vite-бандл не собирает. `make.exe reflex-run` и Docker-образ по умолчанию
сохраняют legacy `reflex run --env prod` (frontend пересобирается при старте;
prebuilt-режим в Docker отдельно не проверялся и остаётся backlog).
`python -m src.ui_reflex.run --prebuilt` проверяет свежесть manifest и
запускает Uvicorn-фабрику `reflex.utils.exec:_backend_app` в том же процессе с
SelectorEventLoop (`__REFLEX_SKIP_COMPILE=true`,
`__REFLEX_MOUNT_FRONTEND_COMPILED_APP=true`, `__REFLEX_COMPILE_CONTEXT=run`,
`REFLEX_ENV_MODE=prod`, оба `REFLEX_*_PORT` равны `DEFAULT_BACKEND_PORT`,
`REFLEX_USE_GRANIAN=false`); отсутствующая или устаревшая сборка сначала
собирается полной prod-сборкой, stale-бандл не обслуживается. `make up` и E2E
перед стартом UI сверяют manifest и запускают UI в `--prebuilt`: свежая сборка
переиспользуется, устаревшая собирается один раз (file lock
`.web/.sisyphus-ui-build.lock` сериализует сборщиков); `SISYPHUS_UI_REBUILD=1`
и `SISYPHUS_E2E_REBUILD=1` форсируют пересборку. `run.py`, `dev_stack.py` и
E2E-стенд используют общий `prebuilt.ensure_build`: stale-сборка выполняется с
одним retry на известный prerender `ECONNRESET`, после сборки обязательна
проверка свежего manifest. Стадия `ui` Dockerfile копирует `reflex.lock` до
`reflex compile`, поэтому сборка образа использует закреплённые
`package.json`/`bun.lock` и `overrides`.

`reflex.lock/` хранит канонические `package.json`/`bun.lock` фронтенда: без него
чистый checkout ставит версии из шаблона Reflex и сборка расходится между
машинами. Шаблон Reflex 0.12.1 фиксирует `react-router`/`@react-router/*` 8.5.5,
Vite 8.3.8 и postcss 8.5.35; Radix Themes (3.3.0) и React (19.3.1) остаются
прежними.

Прямые версии `package.json` задаёт шаблон Reflex, поэтому `overrides` добавляются
только для security-фиксов: `ws` 8.23.0 (advisory исправлены; framework-owned
override сохранён), `katex` 0.18.11 и `parse5` 8.1.1 (CVE-2026-133245; для
`hast-util-from-html`). `react-router`/`@react-router/*` overrides
удалены — шаблон 8.5.5 уже содержит исправления. `minimatch` разрешается
естественно в 10.2.6 (`@react-router/fs-routes` пиннит `^10.2.5`; фиксы вышли
только в 11.x и ломают route config «Route config in routes.js is invalid»).
Оба принятых minimatch-риска — DoS по glob-шаблонам при статической генерации
маршрутов — зафиксированы в `devtools/audit/osv.py::OSV_IGNORED`; `semver`
обновлён до 7.8.6 (CVE-фикс).

`app.py` при импорте выставляет `SISYPHUS_RUN_EXECUTION_MODE=worker` и читает
dotenv-файлы стенда из `environment/` (иначе `DATABASE_URL` был бы доступен
только при явном экспорте; `make env` создаёт `environment/.env.local`). `run.py`
задаёт loop/launcher для legacy prod-режима, а `--build-only`/`--prebuilt` —
полную сборку и запуск из готового бандла. Если PostgreSQL недоступен и режим
понижен, UI показывает явное сообщение, а не исполняет граф.

Тег модели стенда задаётся `LLM_OLLAMA__MODEL` в `environment/.env.local`;
поставка не задаёт активную модель Ollama (провайдер — opt-in). Если модель не
задана или тега нет на сервере Ollama, worker пишет `WARNING` и стартует;
ошибка провайдера локализуется в run.

## Границы

- **Auth — базовый локальный контур:** `app.users`/`app.sessions`, scrypt,
  opaque-токен в HttpOnly-cookie (`__Host-` при TLS; `Secure` снимается только
  `SISYPHUS_SESSION_COOKIE_SECURE=0` для plain-HTTP стенда), лимит попыток
  входа. Мутации `/auth/*` защищены `X-Sisyphus-CSRF`, `SameSite=Lax` и сверкой
  `Origin`. `SISYPHUS_REFLEX_USER_ID` используется только E2E fake-worker'ом.
  Не реализованы OIDC/MFA/passkeys и отключение аккаунта — до них внешний
  доступ требует reverse proxy.
- **Health-контракт:** `/healthz` отвечает 200, пока процесс жив; `/readyz`
  делает `SELECT 1`, проверяет ledger и обязательные таблицы и отдаёт 503, если
  PostgreSQL/схема недоступны. Probe не запускает reconcile и не зависит от
  длины LLM-вызова.
- **Периметр по умолчанию:** `backend_host=127.0.0.1` (не `0.0.0.0`), CORS — только
  явные origin'ы из `SISYPHUS_CORS_ALLOWED_ORIGINS` (без `*`), причём
  effective-значение после `REFLEX_*`-override проверяется повторно
  (`src/ui_reflex/runtime/framework_config.py`). `DEFAULT_CORS_ORIGINS` содержит
  только `http://localhost:8913` и `http://127.0.0.1:8913` (без dev-фронтенда
  `:3000`). `state_auto_setters` не задаётся: в Reflex 0.12.1 это дефолт
  `False`, явная передача deprecated. Внешний доступ требует осознанно задать
  `SISYPHUS_BACKEND_HOST` и origin'ы.
- **Origin-checks в prod (0.12).** `deploy_url` теперь по умолчанию `None`:
  backend отвечает CORS только своему origin и `deploy_url`, а Socket.IO
  принимает same-origin. Single-port prod и прокси с исходным `Host` ничего не
  требуют; при отдельном frontend/CDN нужен `REFLEX_DEPLOY_URL`, при прокси,
  переписывающем `Host`, — `REFLEX_TRUSTED_PROXY_HOPS`. Явный
  `cors_allowed_origins` заменяет собственный origin, поэтому список из
  `SISYPHUS_CORS_ALLOWED_ORIGINS` обязан включать публичный origin стенда.
- **`rx.foreach` и ключи.** Если элемент списка несёт lifecycle-хуки, 0.12
  предупреждает при компиляции и после удаления запускает `on_unmount` у
  последнего элемента. Списки памяти, MCP-серверов и LLM-провайдеров задают
  `key` по стабильному id.
- **TLS/HSTS/CSP/лимиты** — на reverse proxy. Приложение не задаёт CSP:
  Reflex/Vite используют inline-скрипты, политику сначала проверяют в
  `Content-Security-Policy-Report-Only`. За прокси нужен
  `REFLEX_TRUSTED_PROXY_HOPS` (по умолчанию `0`, `X-Forwarded-For` игнорируется).
- **Один backend-процесс (Q9):** состояние Reflex in-memory; run-данные в
  PostgreSQL от state store не зависят. Prod-порт один — `DEFAULT_BACKEND_PORT`
  (`8913`) из `src/ui_reflex/runtime/framework_config.py`; env-переменной для
  его переопределения нет, а `Dockerfile`/`nginx`/`dev_stack`/`lan_run` сверяет
  `tests/contract/test_backend_port_contract.py`.
- **Windows/psycopg:** `make reflex-run` идёт через `src.ui_reflex.run`, который
  принудительно использует Uvicorn и фабрику `src/ui_reflex/runtime/loop.py`:
  на Windows это `RecoveringSelectorEventLoop` (пересоздаёт self-pipe после
  EOF/сброса), на остальных платформах — `SelectorEventLoop`; `--prebuilt`
  передаёт ту же фабрику в Uvicorn в том же процессе; Granian/Proactor с async
  `psycopg` несовместим. Браузерный рендер Playwright работает в своём выделенном
  browser loop и от цикла Uvicorn не зависит.
- **Маршрут `/_upload` монтируется Reflex:** buffered upload не пишет в
  `rx.get_upload_dir()`, но endpoint существует; приложение ограничивает тело,
  а на reverse proxy его нужно дополнительно закрыть/ограничить.
- Веб-интерфейс продолжает использовать polling. Для внешних клиентов HTTP
  API v1 дополнительно поддерживает SSE через `GET /runs/{id}/stream`.

## Тесты

- `tests/unit/ui_reflex/test_projection.py` — дельты/финал, карточки, дедуп,
  терминальные статусы, курсор, серверные `before/after`, очередь и история;
- `tests/unit/ui_reflex/test_research_state.py` и
  `tests/unit/ui_reflex/test_research_components.py` — фоновые исследования:
  загрузка, запуск, отмена, статусы и готовый результат;
- `tests/unit/ui_reflex/test_workspace_wire_state.py` — после `load_*` в дельте
  только списки-источники, без производных копий; компоненты читают источник;
- `tests/unit/ui_reflex/test_workspace_derivations.py` — чистые фильтры и
  разбиения окон без Reflex;
- `tests/unit/application/support/test_docs_catalog.py` — обход `docs/user/`,
  порядок и группы, подписи из заголовков, отказ для путей вне каталога,
  усечение;
- `tests/unit/ui_reflex/test_sharing_ui.py` — read-only срез, вход зрителя,
  отказ и выключенный шаринг, абсолютный URL ссылки;
- `tests/unit/ui_reflex/test_share_anonymous_access.py` — просмотр по ссылке не
  читает сессию: capability-токена достаточно;
- `tests/unit/ui_reflex/test_share_citations.py` — share-срез не раскрывает
  citations/metadata;
- `tests/unit/ui_reflex/test_projection_citations.py`,
  `test_w6_citations_ui.py`, `api/test_read_citations.py` — citations в view и
  истории, чипы, Evidence Drawer (loading/ошибка/3 статуса/focus/Escape) и
  HTTP-контракт `GET /api/v1/citations/detail`;
- `tests/unit/ui_reflex/test_activity_regressions.py`,
  `test_chat_activity_components.py`, `test_projection_activity.py` — редизайн
  шагов активности: безопасные превью, группы `<details>`, свёрнутый старт,
  подписи и live-region;
- `tests/unit/ui_reflex/test_background_tasks_ui.py` — док фоновых задач,
  статусы, отмена, ленивое раскрытие и polling по ключу набора;
- `tests/unit/ui_reflex/test_chat_context_and_attachments.py` — вложения
  черновика и гарды композера;
- `tests/unit/ui_reflex/test_compact_draft.py` — директива `/compact [focus]`,
  удержание и подсказки;
- `tests/unit/ui_reflex/test_plotly_chart.py` — `charts/plotly_spec.py`,
  нормализация wire/share, `plotly_chart` без HTML/iframe/скриптов;
- `tests/unit/ui_reflex/test_automations_ui.py` — секция автоматизаций,
  webhook-путь и CRUD через `trigger_service`;
- `tests/unit/ui_reflex/test_pre_action_review_card.py` — блок ревью в
  HITL-карточке (вердикт, замечания, ссылки, актуальность);
- `tests/unit/ui_reflex/test_context_inspector_projection.py`,
  `test_context_popover.py` — оценка контекста и инспектор;
- `tests/unit/ui_reflex/test_rewrite_ui.py` — доступность rewrite
  (`deps` computed var), диалог, `rewrite_last`, отказы и сохранение черновика;
- `tests/unit/ui_reflex/test_prebuilt.py`, `test_run.py` — fingerprint/manifest
  сборки (fresh/missing/stale, backend-only reuse, env/порт/версия, force-флаги,
  LF и lock), CLI `--build-only`/`--prebuilt`, фабрика цикла Uvicorn;
- `tests/contract/test_reflex_prebuilt_contract.py`,
  `test_markdown_component_map_contract.py`, `test_chat_surface_structure.py`,
  `test_citation_surface.py` — prebuilt-контракт, статичность component_map,
  поверхности/колонка истории и citations surface;
- `tests/unit/ui_reflex/test_feedback_ui.py` — восстановление оценок после reload,
  переключение и снятие лайка;
- `tests/integration/test_postgres_shares.py` — хеш, заморозка, отзыв и каскад;
- `tests/unit/application/test_auth.py` — login/resolve/logout/TTL, лимит попыток;
- `tests/unit/infrastructure/test_login_throttle.py` — окно, блокировка, сброс;
- `tests/unit/ui_reflex/test_framework_config.py` — CORS-allowlist и
  `REFLEX_*`-override;
- `tests/integration/test_postgres_workspace_queries.py` — ACL и границы очереди
  решений и истории запусков;
- `tests/unit/ui_reflex/test_mcp_state_privacy.py` — токены MCP не в публичном state;
- `tests/unit/ui_reflex/test_wake_bus.py`, `test_pg_notify_listener.py`,
  `test_notify_polling.py` — `WakeBus`, подписки/fan-out/debounce/деградация
  слушателя, wake-интервалы follower/watcher и fallback polling;
  `tests/integration/test_pg_notify_listener.py` — `NOTIFY` после `COMMIT` и
  отсутствие доставки после отката на живом PostgreSQL;
- `tests/unit/ui_reflex/test_follower.py` — client lost, отзыв сессии, ошибки, stall,
  timeout, superseded, многостраничный финал;
- `tests/unit/ui_reflex/test_watcher.py` — триггеры live-sync, поколения,
  backoff, останов по удалению/сессии/клиенту и повтор шага без памяти;
- `tests/integration/test_postgres_identity.py` — пользователь/сессия и retention
  истёкших сессий;
- `tests/contract/test_clean_architecture_contracts.py` — `reflex` только в
  `src/ui_reflex`;
- `make ui-build` — полная prod-сборка фронтенда + manifest; `reflex compile` —
  только Python-компиляция;
- `tests/e2e/test_reflex_worker_acceptance.py` — отдельный worker-процесс с
  детерминированным исполнителем: login → routes /docs,/research →
  «Сегодня» → «Документация» (чтение страницы и переход по
  ссылке оглавления) → «Чат» → submit → lease → журнал → дельты/финал → reload →
  история → лайк ответа → шаринг (read-only вкладка, истечение и продление,
  отзыв ссылки). Пропуск без изолированной E2E-БД, PostgreSQL/миграций, при
  чужом worker'е или занятом порте 8913; `make test-ui` передаёт `--require-ui`,
  где skip = fail. Стек стартует через `prebuilt.ensure_build` и
  `src.ui_reflex.run --prebuilt` (manifest свежести; stale/отсутствующая сборка
  собирается один раз), `SISYPHUS_E2E_REBUILD=1` форсирует сборку,
  `make test-ui TARGET=...` сужает прогон.
- `tests/e2e/_harness.py` — lifecycle E2E-стека и диагностика: session-lock
  `.ui_tests/e2e.lock` (PID/start-time/boot-id/host/port/DB; атомарное создание,
  stale только при доказанной смерти владельца с защитой от PID reuse, живой
  чужой lock не удаляется), остановка только своего дерева без kill по порту;
  серверный/worker-логи `.ui_tests/e2e-server.log` и `e2e-worker.log`
  (построчный flush, ограниченный хвост/размер); `open_page`/`open_two_pages`
  сохраняют при исключении `.ui_tests/failures/<nodeid-slug>/screenshot*.png` и
  `meta.json` (nodeid, URL/title, console/pageerror, ошибка, время; без
  cookies/токенов/DSN) и очищают только свой каталог на успехе.
  `pytest_terminal_summary` печатает `.ui_tests/`, артефакты и хвосты логов;
  CI `browser-acceptance` загружает `.ui_tests/` и `logs/` с `if: always()`.
- **Изолированная E2E-БД.** `tests/e2e/conftest.py` требует
  `SISYPHUS_E2E_DATABASE_URL` либо запуск через `scripts/dev/e2e_runner.py`
  (`scripts/dev/e2e_db.py`). Runner по `SISYPHUS_E2E_ADMIN_URL` создаёт
  уникальную `sisyphus_e2e_<pid>_<hex>`, применяет `scripts/db/db_release.py` и
  удаляет её в `finally` (`DROP DATABASE ... WITH (FORCE)`); ошибка cleanup не
  маскирует код pytest. Guard отвергает `sisyphus_dev`, совпадение с dev DSN и
  admin=dev; без обоих env pytest пропускает E2E с инструкцией (под
  `--require-ui` skip → fail). Дочерние UI/worker получают очищенное окружение
  только с target DSN (`scrub_db_env` через `_harness.child_env`): admin DSN,
  DB/DSN-ключи и `POSTGRES_*` из dotenv не наследуются. CI
  `browser-acceptance` создаёт, релизит и удаляет отдельную `sisyphus_e2e`.
  Локально (WSL → Windows): `cmd.exe /c "set SISYPHUS_E2E_ADMIN_URL=<admin-dsn>&&
  make.exe test-ui"` или `SISYPHUS_E2E_DATABASE_URL=<dsn>` на готовую БД.

## Deep links: URL как адресуемое состояние

Навигация — `rx.link`, поэтому reload, Back/Forward и новая вкладка сохраняют
раздел. URL — единственный адресуемый источник «где пользователь», состояние —
проекция данных.

### Контракт URL

| URL | Экран | Примечание |
|---|---|---|
| `/` и `/today` | «Сегодня» | `/` — алиас, канонический адрес `/today` |
| `/memory` | «Память» | вкладки `?tab=files`, `?tab=history`, `?tab=inbox`, `?tab=skills`; уведомление ведёт в `?tab=history&revision=<id>` |
| `/mcp` | «Подключения» | список серверов и инструментов |
| `/goals` | «Цели» | рабочий раздел: список, создание, запуск и решение; в рейле — группа «Дальнейшее» |
| `/research` | «Исследования» | фоновые задачи: список, запуск, статус и результат; в рейле — группа «Дальнейшее» |
| `/history` | «История» | список разговоров |
| `/docs` | «Документация» | справка пользователя из `docs/user/` |
| `/profile/settings` | «Настройки» | внешний вид, язык, провайдеры, токены, данные |
| `/review` | «Проверка» | скрытый раздел: вся очередь решений владельца |
| `/review/<proposal_id>` | проверка одного предложения | `proposal_id` читается только из очереди владельца; чужой не отличается от несуществующего |
| `/chat` | «Чат» | пустой композер, если разговор ещё не выбран |
| `/chat/<conversation_id>` | чат разговора | активный run восстанавливается по владельцу |
| `/chat/<conversation_id>?run=<run_id>` | чат + наблюдение run | `run` обязан принадлежать разговору |
| `/share/<token>` | read-only просмотр разговора | токен — capability; срез заморожен на момент создания |

Неизвестный путь обрабатывает catch-all: notice и `/today`, а не 404. Чужой
`conversation_id` → notice и `/history`: наличие ресурса не подтверждаем.
Чужой или несуществующий `proposal_id` на `/review/<id>` даёт один и тот же
экран «Уже решено или не найдено»: существование чужого предложения не
раскрывается, и БД не меняется.

### Проверка изменений (`/review`)

Скрытый раздел без пункта рейла: вход — ссылка «Проверить изменения» из
карточки HITL в чате и из очереди «Сегодня», а также иконка проверки в строке
ожидающего решения в «Истории». Экран читает уже загруженную очередь владельца
(`pending`), поэтому `proposal_id` из URL не расширяет доступ: он только сужает
уже полученный список. Без идентификатора показывается вся очередь.

Состав экрана: шапка с предметом решения, карточка с объектом действия
(`_object_label`: имя инструмента или заголовок обращения), бейджем вида и
репозитория обращения, телом (`_action_body`: аргументы вызова или текст и
метки обращения), основанием, последствием подтверждения (`approval_consequence`)
и предупреждением «Проверка перед записью». Справа — колонка 285 px с областью
действия (объект, внешняя передача, «Запись на сервер: после подтверждения») и
напоминанием «Предложение ещё не факт». Колонки сужаются по `lg`, на мобильном
остаётся одна.

Действия: «Подтвердить вызов»/«Отправить в GitHub» — `WorkspaceState.decide_review`
(тот же `approvals_section.decide`, что у очереди «Сегодня»); «Не применять»
раскрывает inline-подтверждение с необязательной причиной (`comment`, лимит
`MAX_DECISION_COMMENT_CHARS`) и отправляет `reject`; «В диалог» открывает
разговор и не блокируется. Формы общие с чатом (`blocks/proposals.py`),
состояние формы — в `RunsState` (`approval_reject_*`). Решение durable: экран не
меняет данные сам, а вызывает существующий use case. В отличие от очереди
«Сегодня», экран проверки после решения не уводит в чат: он перечитывает
очередь и историю и показывает статус с отдельным путём в разговор, поэтому
результат действия виден там, где оно принято.

Конфликт версий не моделируется переключателем: карточка «Исходная версия
изменилась» появляется только после реального отказа `version_conflict` от
`ResolveApprovalUseCase`, гасит кнопки и предлагает «Перечитать». После
решения или при отсутствии предложения в очереди экран берёт статус из истории
решений (`load_decisions` → `ListDecisionHistoryQuery`, owner-scoped пары
«предложение + решение») и предлагает разговор, продолжение запуска (если
`get_run_resume_plan_query` видит незапущенный resume) и «Историю решений».
«Уже решено» показывает причину отказа; при `already_resolved` (409) экран
честно показывает отказ и сохранённое решение без второй мутации.

### Навигация

- Пункты сайдбара — `rx.link` (настоящие `<a>`), а не серверные кнопки:
  Back/Forward, Ctrl+Click и копирование ссылки работают без JS-состояния.
  Аватар в футере рейла — кнопка меню, поэтому хоткей берёт адрес из
  `data-nav-href`, а не кликает по кнопке.
- `WorkspaceState.on_load_route` парсит путь и query, загружает нужную секцию и
  выставляет `section`; сам раздел в state — производное от URL.
- Ссылка «Чат» ведёт на `/chat/<активный>` при выбранном разговоре и на `/chat`
  без него — reload возвращает тот же разговор.
- Клик по разговору в истории ведёт на `/chat/<id>`.
- Обработчики тоже фиксируют адрес SPA-переходом (`rx.redirect`, не
  `window.location`): после принятия хода — `/chat/<conversation_id>`, «Новый
  чат» — `/chat`, решение HITL и открытие разговора из «Сегодня»/истории —
  `/chat/<conversation_id>`.
  Повторный on_load по тому же адресу не перечитывает открытый разговор с
  живым запуском: follower и лента продолжаются, а не сбрасываются.
- Аутентификация: при `on_load` без сессии сохраняем исходный путь и после
  входа возвращаемся на него (`?next=` только для внутренних путей).

### Совместимость и ограничения

- Deep link в чат во время активного run: follower стартует, только если run
  принадлежит пользователю и разговору; иначе показывает обычную историю.
- URL не содержит секретов: идентификаторы и capability-токен ссылки; остальное
  читается на сервере с проверкой прав.
- Старые ссылки без `/today` продолжают работать через алиас `/`.
- URL не управляет правами: ACL остаётся в use cases и запросах.

### Приёмка

- Прямой переход на каждый URL, reload, Back/Forward.
- Неизвестный путь — notice и `/today`; catch-all не отдаёт 404.
- `/chat/<чужой>` — notice и `/history`, без утечки данных.
- `/review/<чужой>` — тот же экран «Уже решено или не найдено», что для
  несуществующего; предложение другого пользователя остаётся `pending`, новых
  решений в БД нет.
- `/review/<свой>` переживает reload и применяет действие только после нажатия
  «Подтвердить вызов»/«Отправить в GitHub»; повторный заход показывает статус
  из истории решений.
- Reload во время run возвращает в тот же разговор и продолжает журнал.
- После отправки хода на экране стоит `/chat/<conversation_id>`; «Новый чат» и
  пункт сайдбара возвращают `/chat`.
- Каждый раздел открывается по своему URL; после reload подсвечен тот же
  пункт сайдбара.
- Ссылка на разговор открывается в новой вкладке без потери состояния.
- E2E: `data-nav` на пунктах рейла, мобильного drawer и футера соответствует slug'ам (контракт с
  `assets/shortcuts.js`).

## Ссылки на разговор (read-only)

Владелец разговора может выдать ссылку на просмотр переписки. Получатель
открывает `/share/<token>`, видит замороженный срез и не может продолжить
разговор или принять HITL-решение.

### Поведение владельца

- Кнопка «Поделиться» доступна в чате при выбранном разговоре и включённой
  настройке `[sharing].enabled`.
- Каждое нажатие создаёт новую ссылку с окном 24 часа и замораживает её на
  текущем `snapshot_seq`. Токен показывается один раз: в БД лежит только
  SHA-256, поэтому повторно показать ссылку нельзя.
- Панель показывает неотозванные ссылки со статусом «Активна/Истекла» и кнопкой
  «Продлить на 24 часа»: продление сдвигает `expires_at` от текущего момента,
  поэтому тот же URL снова работает.
- «Скопировать» кладёт абсолютный URL в буфер (`rx.set_clipboard`).
- «Отозвать ссылки» гасит все неотозванные ссылки разговора; отзыв не удаляет
  строки (аудит), удаление разговора или аккаунта уносит их каскадом.

### Поведение получателя

- `SharedChatState.on_load_share` не требует серверной сессии: ссылка —
  capability, поэтому получатель открывает срез без входа. Токен не даёт
  доступа к остальным данным и не превращается в сессию.
- Истёкшая ссылка показывает «Ссылка недействительна» — получатель уже знал
  токен, поэтому отдельный текст здесь честнее общего отказа.
- Неизвестная, отозванная или удалённая ссылка даёт единый экран «Ссылка
  недоступна» — существование разговора не подтверждается.
- На странице нет композера, карточек HITL, кнопок отмены и шаринга: только
  заголовок разговора, «Срез на …» и сообщения с их `caveat`. Язык берётся из
  языковой cookie-сессии, если она есть (аноним остаётся RU); корень несёт
  `data-locale`, а момент среза рисуется `timestamp` по ISO-полю.
- Сообщения после `snapshot_seq` не видны: продолжение разговора владельцем не
  меняет то, что видит получатель. В срез попадают последние ≤200 сообщений до
  снимка — тот же лимит, что у страницы истории.

### Границы

- Ссылка не даёт доступа к `app.run_events`, HITL, памяти, citations и
  инструментам: запрос читает только `app.conversations`/`app.messages` до
  среза; metadata/citations в `/share` не раскрываются.
- `SharingSection` включает шаринг по умолчанию (`enabled = true`); рубильник
  `[sharing].enabled` закрывает и уже созданные ссылки — это защита от утечки,
  а не только UI-флаг.
- Токен и сообщения не попадают в логи; логируется только тип ошибки.

### Приёмка

- Владелец создаёт ссылку, получатель в другой вкладке того же контекста видит
  сообщения и не видит композера.
- Новый ход после создания ссылки не появляется в срезе.
- Через 24 часа страница показывает «Ссылка недействительна»; продление в чате
  возвращает тот же URL к жизни.
- «Отозвать ссылки» переводит страницу в «Ссылка недоступна».
- Неизвестный токен и чужая попытка создать/отозвать/продлить ссылку не
  раскрывают существование разговора.

## Оценки ответов (лайк/дизлайк)

Под каждым ответом ассистента — две кнопки: «Ответ полезен» и «Ответ не полезен».
Оценка — сигнал предпочтений пользователя, а не часть истории: она не меняет
ответ и не влияет на запуск.

- `ChatState.rate_message` проверяет владельца разговора и существование
  финального ответа запуска (`get_message_by_run(role='assistant')`).
- Одна оценка на пару `(conversation_id, run_id)`: повторный клик по активной
  кнопке снимает оценку, клик по противоположной — заменяет.
- После reload оценки восстанавливаются из `app.message_feedback` вместе с
  сообщениями; кнопки неактивного ответа не рендерятся.
- Сбой записи показывает notice и не ломает чат; ответ остаётся доступным.
- Оценки удаляются каскадом вместе с разговором; отдельного retention нет.

## Отмена запуска

Кнопка «Стоп» активна для `accepted`, `running` и `awaiting_decision`. Если
`run_id` потерян (reload, смена разговора, гонка с рендером), UI спрашивает
`GetActiveRunQuery` по разговору; без активного запуска показывает объяснение,
а не молчит. Запрос отмены — durable: `app.runs.cancel_requested_at`, worker
замечает флаг на heartbeat (lease/3) и закрывает поток; для паузы
`awaiting_decision` запуск финализируется `cancelled` сразу.

## Очередь сообщений

Пока запуск активен (`running`), композер не блокируется: Enter или та же
primary-кнопка с непустым черновиком ставят текст в durable-очередь
(`app.run_messages`, до трёх сообщений). При пустом поле primary-кнопка —
графитовый «Стоп»; как только в поле появляется текст, она становится отправкой.
Сообщение сразу попадает в историю и в блок «Ждут доставки» над полем; агент
получает его на ближайшем вызове модели (middleware доставки), а кнопка
«Отправить сейчас» просит worker прервать текущий шаг (`steer_requested_at`) и
влить очередь в checkpoint. На паузе HITL «Отправить сейчас» недоступно: сначала
решение по карточке; отправка в очередь на паузе доступна при непустом поле, а
«Стоп» скрыт.

Очередь принимают только `running` и `awaiting_decision` (`can_queue`):
в `accepted` запуск ещё не исполняется и primary-кнопка остаётся «Стоп» при
любом черновике. Поставленное сообщение встаёт в ленту перед ответом текущего
запуска — в том же порядке, что и история. При смене разговора `outbox`
очищается и перечитывается по восстановленному `run_id`, поэтому чужая очередь
не показывается.

## ForkAdvisor и SpeculativeFork: карточки ветвления

`ForkGroupsMixin` (`chat/fork_groups.py`, база `ConversationCore`) хранит
`fork_groups: list[dict[str, str | list[dict[str, str]]]]` (только
JSON-примитивы: скаляры группы и вложенный список веток), busy-поля
`fork_groups_busy_id`/`fork_groups_busy_branch_id`, `fork_groups_loaded` и
ограниченное ожидание `fork_groups_watching`/`fork_groups_watch_attempts`;
computed vars `has_fork_groups`, `has_active_fork_groups` (`running`/
`adjudicating`), `fork_groups_polling` (`активная группа или ожидание`),
`shows_fork_groups_waiting` и `shows_fork_groups_dock` управляют доком и
опросом. `chat/components_fork_groups.py` рендерит карточки и строку ожидания
над композером в основном чате; виджет поддержки карточки не грузит и не
показывает (`supports_fork_groups`), read-only просмотр по ссылке их не имеет.

Проекция (`fork_group_rows`) оставляет только видимые статусы `proposed`,
`running`, `adjudicating`, `decided`, `tied`, `failed`, сохраняет порядок
backend (новые первыми) и ограничивает док тремя последними видимыми группами
(`MAX_VISIBLE_FORK_GROUPS = 3`); `dismissed`/`accepted` скрыты. Подписи
статусов, тона, заголовки, пояснения, число веток (`plural`), стратегии и
выдержки вычисляются по локали; сырые `error_code`/`adjudication_reason` в
состоянии не выводятся пользователю. `load_fork_groups` читает
`list_fork_groups_query` владельца по текущему разговору и вызывается при
открытии/reload разговора; после завершённого терминала follower и watcher
(`restore_terminal`) вызывают `watch_fork_groups_after_terminal`: первый
refresh, и если видимых групп нет и `list_fork_groups_query.enabled` (слой
ForkAdvisor собран), включается ограниченное ожидание
`fork_groups_watching` (5 опросов по 3 с = 15 с) с компактной строкой
`chat.fork_group.checking` и `aria-busy` (`data-fork-waiting`). Каждый
`poll_fork_groups` перечитывает группы; появление карточек, лимит попыток,
новый запуск, `_reset_view`/смена principal или разговора снимают ожидание.
Ошибка чтения пишет WARNING без контента, очищает карточки и не показывает
ложный notice; при уже существующих группах или выключенном ForkAdvisor
(`enabled=false`) ожидание не стартует — выполняется один refresh.

Карточка `proposal` (`proposed`) показывает подписанный фрагмент исходного
ответа (`chat.fork_group.source_label`), дату через `timestamp` и две кнопки:
«Ответвить» (`accept_fork_proposal`) и «Не сейчас» (`dismiss_fork_proposal`).
Обе отдают промежуточный кадр `yield` до await, блокируют кнопки всех карточек
на время действия и отсекают повторный клик guard'ом; общая busy-подпись
`chat.fork_group.deciding` (`data-fork-busy`) видна в доке, `aria-busy`
выставлен на всех карточках. `accept_fork_proposal` проверяет principal и
отсутствие активного run, вызывает `resolve_fork_proposal_use_case(action='accept')`,
убирает карточку и открывает обычный черновик `chat_branch.start_fork(source_run_id)`
(без запуска run; redirect `/chat` отдаётся, если он нужен, иначе черновик
остаётся в state). `dismiss_fork_proposal` вызывает resolve с `dismiss`,
убирает карточку и показывает notice. Чужое/неизвестное предложение даёт
единый безопасный notice и убирает карточку; прочий отказ переводит код через
`translate_error` и оставляет карточку; серверный текст не показывается.

Спекулятивные карточки: `running`/`adjudicating` показывают заголовок и
статусы веток без кнопок (`aria-busy`, ветки read-only и не меняют историю);
`decided` показывает выдержку победителя и кнопку «Открыть ветку» (пустая
выдержка даёт нейтральное `chat.fork_group.winner_excerpt_missing`, исходный
ответ под меткой победителя не подставляется); `tied` — обе ветки с
выдержками и отдельными кнопками без автовыбора; `failed` — компактное
пояснение без действий и сырых кодов. «Открыть ветку» (`open_fork_branch`)
вызывает
`adopt_speculative_branch_use_case.execute(AdoptSpeculativeBranchCommand(...))`
(идемпотентно для уже принятой ветки), обновляет карточку, показывает notice и
отдаёт SPA-редирект `conversation_route(conversation_id)`; ошибка оставляет
карточку и снимает busy, серверный текст не выводится.

HITL-, steer- и fork-доки рендерятся одним контейнером `_composer_docks`
(`data-composer-docks`) с общим `max_height=COMPONENTS.approvals_max_height` и
`overflow_y='auto'`; встроенные доки (`embedded=True`) не задают второй лимит,
иначе суммарная высота доходила бы до трёх пределов. Отдельный док поддержки
сохраняет свой предел. Скрытый триггер
`data-visible-poll="fork-groups"` с интервалом 3000 мс
(`assets/visible-poll.js`) активен при `has_active_fork_groups` или
`fork_groups_watching`; `poll_fork_groups` перечитывает группы только при
подтверждённом principal и активной группе/ожидании, без запроса у анонима.
Строки карточек — `config/i18n/{ru,en}.toml` (`chat.fork_group.*`,
`chat.notice.fork_*`); контракт — `tests/unit/ui_reflex/test_fork_groups_ui.py`.

## SmartSteerTriage: карточка отдельной ветки

`ConversationCore` хранит `steer_proposals: list[dict[str, str]]` (только
JSON-примитивы: `proposal_id`, `preview`, `created_label`, `created_at_iso`) и флаг
`steer_deciding`; `has_steer_proposals` управляет доком
`components_steer_triage.py` над композером. Карточка показывает заголовок,
безопасный предпросмотр (перенос длинного текста без горизонтального overflow),
строку-последствие (сообщение ещё не отправлено; что делают «Открыть ветку»,
«Добавить в текущий запуск» и «Отклонить»), дату через общий `timestamp`
(`TYPE.meta`, `tabular-nums`, полный `title` и UTC) и три явных действия.
Пока идёт решение, кнопки заблокированы, `aria-busy` и подпись
`chat.steer.deciding` видны: обработчик отдаёт промежуточный кадр `yield` до
вызова сценария, повторный клик отсекается guard'ом до первого `await`;
карточки нет при пустом списке.

Отправка сообщения в активный запуск (`chat/outbox.py`) вызывает
`triage_run_message_use_case`: при `queued` поведение прежнее (outbox, лента,
очистка черновика, notice), при `side_branch_proposed` черновик очищается,
добавляется карточка, notice предлагает ветку, но сообщение не попадает ни в
ленту, ни в историю, ни в outbox — автозапуска ветки нет. `_load_outbox`
перечитывает очередь и pending-предложения активного запуска
(`list_steer_proposals_query`) при reload/смене разговора; ошибка чтения
очищает карточки, пишет структурный WARNING и не ломает чат. При смене
разговора/principal и `_reset_view` карточки очищаются.

Обработчики `accept_steer_branch`, `enqueue_steer_proposal`,
`dismiss_steer_proposal` проверяют проверенный principal и вызывают
`resolve_steer_proposal_use_case` с действием `accept_branch`/`enqueue_now`/
`dismiss`; владелец — из сессии, не из карточки. При успехе карточка убирается:
`accept_branch` показывает notice и отдаёт SPA-редирект на
`conversation_route(new_id)`, `enqueue_now` добавляет сообщение в outbox/ленту
как обычная очередь, `dismiss` только сообщает об отклонении. Чужое/уже
недоступное предложение даёт единый безопасный notice и убирает карточку;
уже обработанное (`steer_proposal_resolved`) — тоже без серверного текста.
Все новые строки — в `config/i18n/{ru,en}.toml` (`chat.steer.*`,
`chat.notice.steer_*`).

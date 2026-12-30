# AGENTS.md — `src/ui_reflex/`

Тонкий Reflex-адаптер: state, components, projection, run/loop. UI не
содержит бизнес-правил и не пишет события: единственный канал —
`app.run_events`, исполнение — worker. Контракт `EventEnvelope` и
инварианты — корневой `AGENTS.md` (§3); здесь — специфика Reflex.

## Перед глубокой правкой

- Вычитай `https://reflex.dev/docs/llms.txt` как карту документации, затем
  релевантные руководства. Явно ищи **пересечения нескольких документов из
  разных разделов** (State + Events + Vars, Components + Styling,
  API Routes + State): нужный ответ часто на стыке, а не в одном гайде.
  Не проектируй по памяти.
- Локальные скиллы `reflex-docs`, `reflex-process-management`,
  `reflex-setup-python-env` — дополнение, а не замена `llms.txt`: версия
  `reflex` зафиксирована (`pyproject.toml`/`uv.lock`); при расхождении верь
  установленной версии и официальной документации.

## Контракт UI

- Разделы: workspace («Сегодня», чат, история, память, MCP, цели, проверка,
  исследования, документация, настройки), HITL, отмена, polling журнала и
  фоновые задачи. Шапка держит крошку с текущим разделом, переключатель темы и
  триггер инспектора; «Документация» и «Настройки» (включая «Автоматизации»)
  живут в рейле
  (футер и служебная группа), ровно по одному `data-nav` на раздел — это
  контракт с `assets/shortcuts.js` и e2e. Инспектор чата: `aside` 320 px от
  `xl` (96em/1536 px), ниже — drawer с той же начинкой; шторка ограничена
  полосой чата — сверху шапкой, снизу верхней границей дока композера
  (`design.layout.inspector_drawer_height`, замер `--sis-composer-offset`).
  Чат — рабочая поверхность: `chat_view`, `main` и внешний контейнер не
  ограничены `workspace_max_width`; колонка 720 центрируется в свободной части,
  инспектор пристыкован к правому краю. История разговоров: постоянная колонка
  260 px (`LAYOUT.chat_sidebar_width`, свой скролл, монтаж только при
  `has_conversations`) от `105em` (1680 px, `HISTORY_SIDEBAR_BREAKPOINT` в
  `chat/components_history.py`), ниже — drawer из шапки; порог выбран по
  арифметике: 224 рейла + 48 отступов + 260 колонки + 720 ленты + 320 инспектора
  = 1572 px, поэтому на 1536 с инспектором колонка не помещается. Триггер
  шторки остаётся на всех ширинах.
- Чат поддержки — отдельное состояние (`chat/support_state.py`), а не режим
  основного чата: виджет и «Помощь» в рейле открывают `SupportChatState`,
  поэтому основной разговор и его черновик не сбрасываются и не рендерятся
  дважды. Общая механика диалога — mixin `ConversationCore`; общий композер
  принимает состояние параметром (`composer_card(state=...)`). Каждая
  дополнительная поверхность ленты получает состояние параметром, а не вторую
  копию разметки на общей `rx.State`: иначе лента и ввод дублируются на двух
  экранах, а `id`/`aria-controls` становятся неоднозначными.
- UI-процесс (`make reflex-run`) только принимает запуски; исполняет
  `make worker`. UI не исполняет граф и не пишет события: единственный
  канал — `app.run_events`.
- Общая композиция двух экранов живёт в `blocks/` и не импортирует
  `ChatState`/`WorkspaceState`: данные, ссылки и `EventHandler` приходят
  параметрами, привязку делает адаптер раздела. Вторая копия разметки строки
  или карточки на другом экране запрещена — расходится контракт `data-*`.
- Базовый каркас HITL/proposal-карточек — `blocks/proposals.py`: «Было/Стало»
  и пословный diff, `text_panel`, кнопки решения, ссылка на проверку и общая
  рамка. Чат, «Сегодня» и «Проверка» — адаптеры со своим `data-*`-контрактом;
  новый вид HITL композится из этого блока, второй копии разметки нет. Соседние
  экраны не импортируют приватные строители друг друга.
- **Периметр:** `backend_host` — loopback, CORS — явный allowlist из
  `SISYPHUS_CORS_ALLOWED_ORIGINS` (без `*`), причём effective-значение после
  `REFLEX_*`-override проверяется повторно; `state_auto_setters` не задаём —
  в 0.12.1 это дефолт `False`, явная передача deprecated. TLS, HSTS, CSP и
  лимиты — на reverse proxy; `X-Forwarded-For` учитывается только при
  `REFLEX_TRUSTED_PROXY_HOPS`. Auth в UI — только с серверной session
  (`PrincipalState.ensure_valid`), без доверия к клиентским полям.

## Секции и внешний вид

- Компоненты чата разбиты на секции `chat/components_<раздел>.py` (activity,
  approvals, history, messages, panel, support), настройки — на
  `workspace/components/settings_<раздел>.py`, оболочка — на `shell_*.py`, а
  хелперы `WorkspaceState` вынесены в `workspace/state_helpers.py` (mixin).
  Публичные фасады `chat/components.py`, `workspace/components/settings.py`,
  `workspace/components/shell.py`, `workspace/state.py` и `projection/chat.py`
  сохраняют прежние импорты; секции не импортируют фасад и принимают состояние
  параметром.
- `chat/wire.py` ведёт публикацию ленты: `timeline` — плоская лента, растущий
  текст потокового ответа — отдельный скаляр `streaming_text` (и
  `streaming_reasoning`), `_sync` сравнивает скалярные поля перед присваиванием.
- `assets/visible-poll.js` останавливает таймеры скрытой вкладки: опрос
  разделов идёт скрытым триггером `data-visible-poll` (`data-poll-interval`), а
  при возврате на вкладку срабатывает сразу. `assets/anchors.js`/`anchors.css`
  подсвечивают активный якорь локальной навигации (`data-anchor-nav`).
- Единый конфиг внешнего вида — `config/ui.toml`/`UiConfig`
  (`src/infrastructure/config/ui.py`): `TYPE.*` (включая `eyebrow_tracking`,
  `title_tracking`, `title_line_height`, `heading_line_height`), `LAYOUT.drawer_padding`,
  `COMPONENTS.popover_width`, `support_widget_width`/`_height`. Литеральные размеры и `size='1…9'` у
  текстовых компонентов запрещены — кегль только из `TYPE.*`, `FONT_MONO` — из
  `design/fonts.py`.
- Стартовые подсказки — сценарии (`use_starter(scenario_id)`): клик заполняет
  черновик локализованным промптом из i18n и не меняет выбранного агента;
  `show_agent_switcher = len(agent_options) > 1` скрывает переключатель при
  одном агенте.

## Версия и характерные грабли (`reflex==0.12.1`)

- Явные сеттеры (`set_draft`); неявных `set_<var>` нет.
- Origin-checks в prod: `deploy_url` по умолчанию `None`, backend отвечает CORS
  только своему origin и `deploy_url`, Socket.IO — same-origin. Single-port и
  прокси с исходным `Host` не требуют настроек; отдельный frontend/CDN —
  `REFLEX_DEPLOY_URL`; прокси с переписанным `Host` — `REFLEX_TRUSTED_PROXY_HOPS`.
  Явный `cors_allowed_origins` заменяет собственный origin: публичный origin
  стенда обязан быть в списке.
- `@rx.event` возвращает `EventHandler`, а не функцию: декораторы ставь **под**
  ним, иначе 0.12 пишет deprecation-warning.
- `rx.foreach` по элементам с lifecycle-хуками предупреждает при компиляции и
  после удаления запускает `on_unmount` у последнего элемента — задавай
  `key` по стабильному id (списки памяти, MCP и провайдеров это делают).
- `rx.cond(list)` в JS truthy даже для пустого списка — используй явный
  флаг (`has_approvals`).
- Форма с `on_submit` для Enter; поле ввода не блокируется. В композере одна
  primary-кнопка: в `running` с пустым черновиком — «Стоп», с непустым —
  отправка в durable-очередь; в `accepted` всегда «Стоп»; на паузе HITL «Стоп»
  скрыт, отправка в очередь активна при непустом поле, «Отправить сейчас»
  недоступно. Отдельной кнопки «В очередь» нет; очередь вынесена в
  `chat/outbox.py`. `rx.markdown` для ответов.
- Маркеры списков в `rx.markdown` задаются явно (`list_style_type` и
  `list_style_position`), иначе reset Reflex их скрывает. В `component_map`
  переопределяется `pre`: Reflex 0.12.1 передаёт в фабрику `language` из
  `language-*`, дочерний текст приходит как `Var`; копирование работает через
  `rx.set_clipboard(Var)`. Fenced code получает шапку с языком и кнопку
  копирования, `use_raw=False` остаётся обязательным. В фабрике `component_map`
  нельзя использовать реактивные `Var`/`t()`: Reflex компилирует карту в
  функцию, вызываемую во время рендера, и хук состояния внутри неё ломает
  порядок хуков React (#310) при условном рендере markdown. Локализованную
  подпись кнопки кода ставит `assets/transcript.js` по `aria-label` действия
  копирования ответа; в разметке остаётся статический fallback из каталога.
- `@rx.var`, вызывающий helper вне getter, объявляет `deps=[...]` явно:
  автоанализ Reflex видит только байткод getter и иначе не пересчитывает
  значение при изменении полей, которые читает helper.
- `rx.State` — только JSON-примитивы; скомпилированные агенты и пулы живут
  в процессе/`AgentRegistry`, не в состоянии сессии.
- Polling адаптивный: базовый `0.4` с, `0.12` с пока запуск `running`
  (`SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_ACTIVE_SECONDS`), backoff до `0.8` с
  на пустых опросах неактивного запуска; stall-notice через 60 с; общий timeout
  30 мин. После failed/cancelled карточки и `run_id` очищаются.
- Windows: `src/ui_reflex/run.py` принудительно включает Uvicorn +
  `SelectorEventLoop` (legacy и `--prebuilt` используют одну фабрику цикла);
  Granian/Proactor с async `psycopg` несовместим.
- `rx.moment`: `locale` **только литералом** в каждой ветке `rx.cond` —
  динамический `Var` тянет `moment/min/locales` (все локали) в бандл; пояс
  времени — `utc=True`, `tz='UTC'` тянет `moment-timezone`. Компонент общий:
  `components/time.py::iso_moment`.
- `rx.container` даёт четыре дискретных Radix-ширины и свой `padding` 16 px:
  для наших колонок есть `design.layout.narrow_container`, а full-bleed зоны
  (транскрипт, diff, списки, рейл) в него не оборачиваются.
- `rx.auto_scroll` — только контейнер: у него **нет** пропа `auto_scroll`,
  «прижатие на новый ввод» живёт в `assets/transcript.js`, а свой
  `ResizeObserver` он пересоздаёт на каждый рендер.
- Поле ввода занимает всю ширину карточки, а действия идут одной строкой под
  ним: скрепка, «Контекст», триггер настроек ответа, микрофон и primary-кнопка.
  Триггер настроек показывает компактную подпись модели и локализованную глубину
  (`DeepSeek V4.1 Flash · Авто`), полный label модели — в `title`, доступное имя —
  `chat.composer.settings`; подсказка хоткеев перенесена в поповер. Микрофон —
  левее отправки, основное действие всегда крайнее справа. Ряд не переносится:
  на 390 ширину освобождают подписи чипов (ниже `md` остаются иконки с
  `aria-label`), а не вторая строка с отправкой. В виджете поддержки (420 px)
  подписи скрыты всегда (`composer_card(compact=True)`), иначе ряд не
  помещается и кнопка отправки срезается краем панели.
- Поповеры композера (параметры и контекст) несут `z_index=LAYERS.popover`:
  без явного слоя карточка композера перекрывала легенду хоткеев, а поле
  просвечивало сквозь поповер.
- Кольцо фокуса поля снято: Radix рисует его на обёртке `.rt-TextAreaRoot`, и
  вместе с рамкой карточки получался двойной контур (`composer_field_css`).
- Голосовой ввод живёт в браузере: `assets/mic.js` пишет webm/opus, шлёт
  `POST /api/transcribe` с `X-Sisyphus-CSRF` и вставляет текст в поле ввода.
  Кнопка включается признаком `client_driven`, а не обработчиком: серверного события у
  микрофона нет. Текст ставится в поле, а не отправляется сразу, — ошибка
  распознавания остаётся исправимой.
- Поле ввода чата растёт само до `components.composer_field_max_rows` строк
  (5), дальше листается внутри; ручной `resize` снят. Высоту считает
  `assets/composer-autosize.js` по фактическому `line-height`, а программную
  запись `value` (очистка после отправки) ловит сеттер прототипа: React
  `input` не порождает, и без этого поле осталось бы высоким.
- Поток ответа сглаживается **только в DOM** (`assets/transcript.js`): React
  приносит полный текст, скрипт показывает префикс и дописывает остаток в
  `requestAnimationFrame`, меняя лишь `nodeValue` (`TreeWalker` + `WeakMap`).
  Признак потока живёт на конкретном пузыре (`[data-streaming="true"]`), а не
  глобально; `prefers-reduced-motion: reduce` отключает сглаживание, а терминал,
  `aria-busy=false` и `pagehide` показывают полный текст сразу. Посимвольный
  `rx.State` для этого недопустим: это десятки перерисовок в секунду.
- `rx.script` в `head_components` — это Helmet: тег попадает в документ только
  после монтирования React. Для кода, который обязан работать в первом кадре
  (палитра, тема), бери `rx.el.script` — сырой `<script>` в `<head>`.
- `PrincipalState.authenticated` в пререндере равен `False` для всех: это
  «сессия не проверена», а не «аноним». Страница выбирается по `auth_checked`
  (`on_load`/`ensure_valid` ставят его в `finally`), третьим состоянием —
  `_boot_page()`. Кадр до проверки не несёт `data-palette`.
- `runtime/static_cache.py` ставит `Cache-Control`: `/assets/<hash8>` —
  `immutable`, HTML — `must-revalidate`, `/_upload` и `/share` —
  `private, no-store`, `/auth`, health и `/_event` — `no-store`; существующий
  заголовок не перезаписывается. Сборка печёт `.br`/`.gz`, nginx не сжимает
  повторно и включает HTTP/2.
- `rx.State` хранит готовые строки дат, поэтому клиентский форматтер
  (`moment`) работает только там, где рядом есть ISO-поле `{field}_iso`.
- `loading` для скелетона и длительных действий выставляется в событии с
  промежуточным `yield`: без него дельты уходят клиенту только в конце
  обработчика. Флаги — `loading` (первичная загрузка), `llm_testing`,
  `deciding`; повторный клик отсекает guard до первого `await`.
  `rx.button(loading=...)` заменяет children спиннером — оставляй `aria_label`.
- Нативные контролы вместо самописа: меню профиля — `rx.popover` (не ставь
  `on_click` на дочерний элемент триггера: обёртка `Flex` перехватит клик),
  режим исполнения и язык — `rx.segmented_control` (`str | list[str]` в
  `on_change`), схема MCP — `rx.code_block` с локализованным `copy_button`.
  Тема в настройках — `rx.segmented_control` с `on_click=set_color_mode(mode)`
  на каждом сегменте: `on_change` получает `str | list[str]`, а
  `set_color_mode` в `ty strict` ждёт `Literal['light','dark','system']`.
  Локальные сообщения разделов —
  `helpers._local_notice` с `*_notice_kind`: `role='alert'` для ошибки,
  `role='status'` для успеха и информации.

- `theme.radius='full'` — это `--radius-full: 9999px`, то есть пилюли, а не
  шкала: радиусы контролов и всплывающих поверхностей задаёт
  `design.theme.radius_style()` (`.rt-Button`, `.rt-Card`, `.rt-Badge`,
  `.rt-BaseDialogContent`, `.rt-PopoverContent`, `.rt-SelectContent`,
  `.rt-DropdownMenuContent`, `.rt-HoverCardContent`, `.rt-SegmentedControlRoot`).
  Radix берёт радиус поповеров и диалогов из `--radius-*` темы, поэтому без
  этого правила они остаются на `large` = 6 px, пока кнопки уже на 8.
- Radix `Heading` без `as_` рендерится как `h1`. Заголовки собирай через
  `design.headings.py` (`eyebrow`/`page_title`/`page_lead`/`section_title`), а
  срезовый уровень проверяет `tests/unit/ui_reflex/test_design_headings.py`.
- `rx.button(variant='ghost')` компенсирует свой padding отрицательным
  `margin: -4px -8px`: внутри сетки карточка становится шире ячейки и
  перекрывает соседнюю. Для карточки-кнопки ставь `margin='0'`.
- То же правило для любой ghost-кнопки **внутри скроллящегося контейнера**
  (лента чата): без `margin='0'` она шире колонки на 8 px и включает
  горизонтальную прокрутку, которая видна как полоса со стрелками над
  композером. Проверяется замером `scrollWidth == clientWidth` и «ни один
  потомок не выходит за правую границу».
- `rx.segmented_control` держит `min-width: max-content`: длинные подписи не
  сжимаются, и в узкой колонке переполнение уходит наружу. Дай родителю
  `minmax(0, 1fr)` и `min_width: 0`, а прокрутку — внутри самого блока.
- **`disabled` у `rx.segmented_control.root` — только через `custom_attrs`.**
  В Reflex 0.12.1 `SegmentedControlRoot` не объявляет prop `disabled`, поэтому
  `disabled=...` попадает в CSS-объект (`css: {disabled: ...}`), а не в
  DOM-атрибут. Передавай `custom_attrs={'disabled': <Var>}` (сохраняя
  `aria-label`/`data-*`) и проверяй структурным тестом дерева рендера, что
  `disabled` есть в props и отсутствует в `css`; обычная проверка подстроки
  `'disabled'` даёт ложный положительный результат.
- `rx.switch` присылает **новое состояние** («включено»), а не «переключи».
  Если тумблер собран как `checked=~paused`, обработчик обязан писать
  `paused = not value`, иначе клик не меняет ничего.
- `rx.color_mode.button(allow_system=True)` даёт три пункта, но подписывает их
  по-английски (Light/Dark/System). В русском UI — свой dropdown с
  `set_color_mode('light'|'dark'|'system')` из `reflex.style`.
- `rx.link(rx.button(...))` рендерится как `<a><button>`: два tab-stop на одно
  действие и роль, зависящая от фокуса. Навигация с видом кнопки —
  `design.links.link_button` (один `<a>`, вид из токенов).
- Inline `<a>` не применяет `min-height`: строка рейла должна быть
  `display: flex` + `box-sizing: border-box`, иначе заливка активного пункта
  выходит за строку и наезжает на соседнюю.
- Кегль текста берётся только из `TYPE` (`hero` 44, `display` 36, `lead` 15,
  `body` 14, `body_sm` 13, `meta` 12, `micro` 11). Литеральный `font_size` в
  компоненте запрещён, а Radix `size='1…9'` — это **другая** шкала: он остаётся
  у контролов (кнопка, поле) и не задаёт кегль текстовым компонентам.
- `t()` бросает `KeyError` при сборке, поэтому ключи каталога добавляются
  раньше кода; каталог общий на оба языка — паритет обязателен.
- Видимые даты собираются только через `components/time.py::timestamp`
  (`TYPE.meta`, `tabular-nums`, `nowrap`, `title` с годом и UTC). Короткий
  `absolute_title` без года допустим лишь там, где дата не показывается.
- Рантайм-аннотации (обработчики Reflex и upload, pydantic-модели) не
  ссылаются на имена из `if TYPE_CHECKING:` — иначе `get_type_hints()` теряет
  параметры или бросает `NameError`; правило и contract-тест — корневой
  `AGENTS.md` (слои и границы). Специфика UI:
  обработчик upload (`upload_files: list[rx.UploadFile]`) не распознаётся
  (upload → 500), async-генераторы логируют
  `name 'AsyncIterator' is not defined`; импорт — на
  уровне модуля (`# noqa: TC003` с причиной).
- **Mixin-состояние (`mixin=True`) — не самостоятельное состояние.** Наследник,
  у которого единственная база — mixin, сам становится mixin'ом и не
  инстанцируется (`ReflexRuntimeError: state mixin`): указывай вторую базу
  `rx.State` (`class SupportChatState(ConversationCore, rx.State)`). Поля,
  `@rx.var` и обработчики mixin'а копируются наследникам, поэтому цикл
  `chat.state -> helper -> chat.state` всё равно запрещён; `yield` чужого
  обработчика внутри mixin'а берётся как `type(self).handler`, а не как
  `ChatState.handler`.

## Агентная лента и HITL

- Пока активный запуск `accepted`/`running` не имеет строк активности и текста
  ответа, `ChatView.timeline` отдаёт элемент `kind='live'` (`data-live-run`);
  при появлении строк или текста `live` исчезает, группа шагов занимает место.
- В чат не попадают сырые аргументы/JSON, ID, path/query URL, длительность,
  `attempts` и `status_label` («готово»/«Шаг N»). Безопасное превью строит
  `projection/activity_preview.py` из маскированных `tool.detail`:
  `preview_kind` (`none|memory|document|page|text`),
  `preview_title`/`preview_subtitle`/`preview_quote`/`preview_source`,
  `preview_items` (`{label, text}`, до 3), `preview_line`,
  `preview_truncated`, `preview_version`, `has_details`, `show_affects`.
  «На основе: …» показывается только при `show_affects='1'`; для
  `memory`/`document`/`page` не дублируется. Подпись шага — человеческое
  название операции (`chat.tool.<name>.*`) без объекта/«готово»; пустой поиск
  памяти — `chat.activity.preview.no_matches`; субагент — роль
  (`chat.activity.subagent.<kind>`), внутреннее имя агента не показывается.
  У строки стабильный `kind`/иконка (`aria-hidden`), полная подпись — в
  `title`; `empty`/`cancelled`/`unknown` не получают формулировку сбоя. Текст
  остаётся недоверенным и рендерится только текстом.
- Группа шагов — нативный `<details>`; доступное имя `summary` включает саму
  сводку, а не только роль «Действия агента». Все группы всегда стартуют
  свёрнутыми: активная группа не открывается принудительно, а
  `ReflexSettings.activity.expanded_by_default`/`ActivityUiState` на `open`
  группы больше не влияют. Обе ветки `rx.cond` несут константный `open`
  (`_ACTIVITY_OPEN_DEFAULT = False`): связанный с состоянием `open` React
  переписывал бы после клика пользователя. Свёрнутая строка — без белой
  карточки/рамки, ≥40 px на десктопе и ≥44 px на тач, шеврон только при
  `has_details='1'`; раскрывать нечего — статическая строка с
  `data-activity="true"`/`data-run-id` без `<details>`.
- Раскрытие показывает выборку до 3 строк (`ACTIVITY_LIMIT = 3`: проблемы и
  ожидание, затем активные, затем последние с конца; хронологический порядок).
  Неполная выборка подписана `data-activity-sample="true"`
  (`sample_label` «Последние 3 из 12»/«Проблемы и последние шаги · N из M») и
  `problems_note`; остальные строки раскрываются кнопкой «Показать все шаги (N)»
  из `hidden_label` (не тупиковый текст). При `single='1'` раскрытие сразу
  показывает превью единственной строки без повторения заголовка и второго
  `<details>`; при нескольких — каждая строка `<details data-step-row>` с
  `summary` (подпись + `preview_line` + шеврон). Превью `document` — обложка
  `data-document-cover="true"` (48×64 / 36×48 через `rx.breakpoints`,
  `aria-hidden`, без `<img>` и ссылок), название, формат, «Версия N»; обложка
  декоративная и без перехода к версии.
  `memory`/`page`/`text` — заголовок/подзаголовок, пункты `label+text`, цитата
  на `surface_muted_bg` с подписью источника и `data-preview-truncated="true"`.
  `<pre>`/`tool_preview.py` в чате не используются (история оставляет
  `tool_preview_sections`). Субагент — одна строка с ролью и статусом;
  раскрытие показывает «Ответ специалиста» и отдельный свёрнутый `<details>`
  «Рассуждения». Отдельная скрытая live-region (`_activity_announcer`)
  озвучивает значимые шаги.
- Состояние полного следа — `ActivityTraceMixin` в `ConversationCore` (общий для
  чата и поддержки): текущий запуск читается из backend-only `_activity_rows`,
  архивный или восстановленный — лениво через `GetRunSnapshotQuery` постранично
  с `actor_user_id` (ACL владельца) и `run_activity_view(all_rows=True)`; в
  публичном состоянии не больше 200 строк и 10 страниц, loading/ошибка/
  частичное чтение/лимит показываются честным notice (при ошибке —
  `chat.activity.retry_load`), `_reset_view` очищает поля. Селекторы
  `[data-activity="true"]`, `data-step`, `data-step-row`,
  `[data-activity-sample]`, `[data-action="show-full-activity"]`/
  `collapse-activity-full`, `[data-document-cover="true"]` и
  `activity-details-<run_id>` сохранены.
- Подписи отмены/прерывания/связи: `chat.activity.cancelled` «Остановлено»,
  `chat.activity.interrupted` «Выполнение прервано», статус-бейдж «остановлен»,
  `chat.connection`/`chat.follow.connection_lost` «Связь потеряна» /
  «Связь потеряна. Статус уточняется». Подсказка очереди
  `chat.composer.queue_notice` (`data-composer-queue-notice="true"`) видна под
  полем только при `can_queue & has_draft & ~context_send_blocked` и не меняет
  высоту в покое. Если отправка заблокирована, видна только причина блокировки.
- Кнопка «Вниз» занимает отдельную полосу под `_transcript` в общей
  flex-колонке (`flex='1'`, `min_height='0'`; кнопка `align_self='center'`,
  `flex_shrink='0'`), вне скролла: она не перекрывает текст ответа и не
  отсчитывается от `--sis-composer-offset`. Селектор
  `[data-transcript][data-unpinned="true"] ~ [data-transcript-action="bottom"]`
  сохранён; скрытая кнопка оставляет высоту полосы (`visibility`), поэтому
  лента не прыгает. Нижний отступ транскрипта — `SPACE.gap_md`.
- Фоновые задачи: док над композером (`chat/background_tasks.py`,
  `components_background_tasks.py`, `projection/background_tasks.py`) строится
  из БД по `ListSubagentTasksQuery`, переживает reload, статусы
  `pending/running/cancelling/success/error/cancelled/timeout` подписаны
  i18n; отмена — `CancelSubagentTaskUseCase`, результат раскрывается лениво
  owner-scoped `GetSubagentTaskQuery`; ссылка `/chat?task=<task_id>` открывает
  карточку. `ConversationWatcher` перечитывает карточки только при смене ключа
  `background_tasks_active`/`undelivered`/`revision`; `rx.State` хранит только
  JSON-примитивы без скрытых run/conversation id.
- Вложения и `/compact`: `ChatAttachmentsState` держит в памяти черновика до 3
  текстовых файлов (`txt/md/csv/docx/pdf`, лимиты размера/символов), UI
  показывает превью и чипы, при отправке блоки `<attached_file ...>` идут после
  текста и помечаются как недоверенные; сырые байты не попадают в события.
  `composer_attach` управляется `FeatureConfig`. `compact_draft.py` удерживает
  `/compact [focus]` до безопасного хода и показывает причину; оценка контекста
  и статус сжатия приходят из `run.terminal.context` в инспектор.
- Графики: `charts/plotly_spec.py` санитизирует fenced `plotly` (лимиты 4
  графика/48K символов, только безопасные трейсы/лейаут), `blocks/charts.py`
  рисует `rx.plotly.cartesian` без HTML/скриптов; `chat/wire.py` и
  `share_state.py` вырезают блоки в `charts`, потоковый текст скрывает
  незавершённый блок. Сырой JSON в ответе не показывается.
- HITL-карточка показывает блок `evidence.review` (вердикт/статус/замечания/
  ссылки/актуальность) готовыми полями view-DTO без сырых evidence.
- Терминальный исход `cancelled`/`failed`/`interrupted` без ответа остаётся
  inline-строкой `kind='status'` (`[data-terminal-status]`); у `failed` есть
  ссылка настроек модели. `ChatState.notice_visible` скрывает верхний баннер,
  когда исход уже показан inline или на паузе HITL есть карточки; E2E проверяет
  `[data-terminal-status]`, а не `role='alert'`.
- HITL: `approval_view` отдаёт `diff_before`/`diff_after` (`equal/delete/insert`),
  карточка рисует пословный inline-diff, последствие
  (`data-approval-consequence`), кнопки 44 px и ссылку `/review/<id>` `size='md'`.
  `ApprovalFormsMixin` (`chat/approval_forms.py`) ведёт состояние формы причины
  отказа (`MAX_DECISION_COMMENT_CHARS` из `application`), а общие формы
  `blocks/proposals.py::approval_reject_panel` используют чат, «Сегодня» и
  «Проверка». «Отклонить» раскрывает поле необязательной причины и подтверждение;
  `comment` уходит только с `reject`, локальные ошибки поля показываются рядом,
  `AlreadyResolved`/`version_conflict` — тоном `error` без потери карточки и
  повторной мутации. Платформенные виды предложений (`mcp_tool`,
  `support_issue`) пользовательскую правку текста не принимают и не показывают
  UI-формы правки. Квитанция — чип с иконкой тона: одиночное решение без
  счётчика, batch — со счётчиками; `detail` квитанции показывает причину отказа
  по owner-scoped чтению решений (`GetProposalDecisionsQuery`; комментарий в
  событие `approval.resolved` не попадает). Справа ссылка «История»
  (`/history`); при полном batch верхний баннер очищается, при неполном остаётся
  info-подсказка.
- Карточка в доке HITL (`max_height=40vh`, `overflow_y='auto'`) обязана иметь
  `flex_shrink='0'`: Radix Card с `overflow:hidden` как flex-элемент иначе
  сжимается и обрезает нижний ряд кнопок, хотя сам `button` остаётся 44 px.
- Пустой основной чат — `_welcome_stage` (приветствие, выбор агента, карточки и
  композер одним центрированным блоком, `margin-block: auto` внутри скролла);
  виджет поддержки сохраняет `_welcome_area` с прижатием к низу. Инспектор чата —
  три вкладки «План / Действия / Параметры», активная по умолчанию «Действия»;
  «План» показывает `Готово {done} из {total} шагов` (RU
  `chat.inspector.plan_progress`) и прогресс из `todos`, «Параметры» — модель,
  глубину, режим и блок оценки контекста/`/compact` из `run.terminal.context`;
  контекст (`context_ref`) показывает чип «Контекст» композера, а не вкладка
  инспектора.
- Автоматизации: секция `workspace/sections/automations.py` +
  `AutomationsState` встроена в `/profile/settings` (`SETTINGS_ANCHOR_AUTOMATIONS`),
  работает через `container.trigger_service` с `ensure_principal` и
  `automations_busy`, при `webhook_enabled=True` показывает путь
  `POST /api/v1/webhooks/triggers/{trigger_id}`; сброс состояния на logout/смену
  пользователя — `AutomationsState.reset_content()`.
- Шаринг: `chat/sharing_flag.py` читает `[sharing].enabled`; закрытый рубильник
  скрывает действие и закрывает уже созданные ссылки. Share-срез строится без
  metadata, citations, результатов инструментов и вложений.
- Citations: `message.final.citations` и `metadata.citations` переносятся в
  `ChatView.messages`/`timeline` и сообщение wire/view-DTO полем `citations`
  только при непустом проверенном списке (закрытые `kind/ref/status`; платформа
  принимает только `memory`). `blocks/citations.py` рисует чипы с текстовой
  подписью вида/статуса, `aria-label`, `data-citation-chip` и
  `data-citation-kind/ref/status`, без горизонтального переполнения; share-
  реплика обработчик открытия не передаёт, поэтому чипов и шторки там нет.
  `CitationDrawerMixin` (`chat/citation_state.py`) хранит только JSON-примитивы
  и transient excerpt/label (очищаются при закрытии/сбросе/смене пользователя,
  не пишутся в localStorage), лениво читает `get_citation_detail_query`, отсекает
  устаревший ответ номером запроса, логирует только `kind`/`error_type` без ref
  и текста; `changed`/`unavailable` всегда оставляют excerpt пустым.
  `chat/components_citations.py::citation_drawer` — одна controlled Radix-шторка
  на поверхность (загрузка, ошибка с повтором, три статуса, plain-text
  excerpt, закрытие по Escape/вне/кнопке с возвратом фокуса на чип, постоянная
  оговорка о статусе источника). Share-страница шторку не монтирует.
- Переписывание последней реплики: `chat/rewrite.py` (`RewriteMixin`) и
  `chat/components_rewrite.py`. Кнопка `data-answer-action="rewrite"` есть только
  у последней user-реплики основного чата при терминальном статусе, `connected`,
  без outbox/approvals и ровно одной user-реплике у её run; в поддержке,
  read-only share и во время активного запуска её нет. `RewriteMixin.rewriteable_run_id`
  — `@rx.var(deps=[...])`, потому что helper вне getter не виден автоанализу
  Reflex. Диалог `data-rewrite-dialog` с полем `data-rewrite-input` монтируется
  один раз в `_chat_panel`, явно говорит о последствии «новая ветка, прежний
  ответ остаётся в истории». Submit шлёт `StartForkedTurnCommand(rewrite_last=True)`
  в `start_forked_turn_use_case`, переносит метаданные ветки (тема, выдержка —
  старый текст; счётчик контекста приходит с `page.fork`) и уводит
  `conversation_route(new_id)`; исходный разговор не меняется.
- Черновики по разговорам (`chat/drafts.py`): у каждого разговора свой черновик
  поля ввода в состоянии сессии; переключение разделов/разговоров не переносит
  текст в чужой чат, отправка очищает черновик своего разговора, удаление
  разговора убирает и его черновик, «Новый чат» начинает с чистого поля.

## Сборка фронтенда

- `make.exe ui-build` — полная prod-сборка Vite и manifest свежести
  `.web/.sisyphus-ui-build.json` (`python -m src.ui_reflex.run --build-only`);
  `make.exe reflex-compile` — только Python-компиляция, бандл не собирает.
- `make up`/E2E перед стартом UI сверяют manifest: свежая сборка
  переиспользуется, устаревшая собирается один раз (file lock
  `.web/.sisyphus-ui-build.lock`). Force — `SISYPHUS_UI_REBUILD=1` /
  `SISYPHUS_E2E_REBUILD=1`; через WSL передавай `cmd.exe /c "set ...&&"`.
- Backend-правки (`src/application`, `src/domain`, `src/infrastructure` кроме
  UI-конфига), tests и docs сборку не инвалидируют; входы перечислены в
  `runtime/prebuilt.py` (`config/ui.toml`, `config/i18n/*.toml`,
  `src/infrastructure/config/ui.py`, `rxconfig.py`, `src/ui_reflex/**`,
  `assets/**`, lockfiles и версия Reflex).
- `make reflex-run` и Docker остаются на legacy `reflex run --env prod`;
  `python -m src.ui_reflex.run --prebuilt` запускает Uvicorn-фабрику
  `reflex.utils.exec:_backend_app` в том же процессе из готового бандла, а при
  отсутствии/устаревании manifest сначала пересобирает фронтенд.

## Приёмка

- **Один стенд и один `.web` на прогон.** Два UI-процесса одновременно
  пересобирают фронтенд друг другу: чужой запуск получает чужой backend-порт
  и падает не по коду. Компиляцию и браузерные замеры ведёт назначенный турн,
  остальные проверяют unit-тестами. Параллельный E2E на той же БД и том же
  E2E-пользователе чистит сессии и меняет палитру, поэтому ручные capture и
  проверки выноси на отдельный порт и пользователя, а штатный `make test-ui`
  запускай, когда чужой E2E-прогон не активен.
- **Геометрия — замером, а не на глаз.** Матрица «экран × ширина × тема» с
  `getBoundingClientRect`: `scrollWidth == clientWidth` у документа и у
  скроллера раздела, ширина колонки, рейла, шапки, инспектора, высота строки
  рейла и пересечение соседних пунктов. Отчёт без чисел не является приёмкой.
  Съёмочные кадры — только `page.screenshot(..., animations='disabled',
  caret='hide')`: иначе поповер и welcome ловятся в fade-in и выглядят
  полупрозрачными. Для HITL-карточки проверяй `scrollHeight <= clientHeight`
  карточки и `bounding_box` кнопки высотой ≥44 px.
- **Тултип/поповер: у обёртки `Tooltip.Trigger` `bounding_box` возвращает
  `None` или нули при видимой кнопке.** Геометрию контрола внутри Radix-обёртки
  мерь `getBoundingClientRect` через `locator.evaluate`; `locator.bounding_box`
  даёт ложное падение на раскладке, которой нет.
- **Визуальные эталоны** обновляются только после того, как код зафиксирован:
  `SISYPHUS_UPDATE_VISUALS=1` и затем повторный прогон **без** переменной.
  Через WSL переменная до Windows-`uv` не доходит — запускай
  `cmd.exe /c "set SISYPHUS_UPDATE_VISUALS=1&& uv run pytest ..."`.
- `SISYPHUS_TEST_DATABASE_URL` тоже передаётся через `cmd.exe /c "set ...&&"`,
  иначе `check-db` честно откажется запускать integration.
- **E2E-диагностика, TARGET и изолированная БД.** Логи стека и
  failure-артефакты лежат в `.ui_tests/` (`e2e-server.log`, `e2e-worker.log`,
  `failures/<nodeid-slug>/` со скриншотом и `meta.json` без
  cookies/токенов/DSN); `make up`/`dev_stack.py` пишут в `logs/`. Session-lock
  `.ui_tests/e2e.lock` не даёт двум прогонам делить порт 8913; чужой слушатель
  порта не убивается — занятый порт или живой lock дают понятный
  отказ/пропуск. Точечный прогон:
  `make.exe test-ui TARGET=tests/e2e/test_x.py::test_y` (или `TARGET="-k expr"`);
  без `TARGET` запуск полный. E2E не ходит в `sisyphus_dev`: нужен
  `SISYPHUS_E2E_DATABASE_URL` (готовая отдельная БД) или
  `SISYPHUS_E2E_ADMIN_URL` — runner создаст `sisyphus_e2e_<pid>_<hex>`,
  применит release и удалит её; без env pytest пропускает E2E (с
  `--require-ui` — падает) с инструкцией, fallback на dev/dotenv запрещён.
- Перед prod — `make.exe ui-build` (полная prod-сборка + manifest; E2E сам
  пересобирает устаревший manifest); изменения UI дополнительно проверяй
  `make.exe test-ui` (PostgreSQL + Chromium).
- E2E-контракт (независимые сценарии, без `networkidle`, классификация
  Origin-отказа) — корневой `AGENTS.md` (§6) и
  `tests/e2e/test_reflex_worker_acceptance.py`.
- `docs/user/` — пользовательская справка платформы: UI читает эти файлы из
  рабочего дерева, меняй осторожно и только по фактическим ошибкам; после
  изменения состава страниц сверь `docs/README.md`/`docs/user/README.md` и
  `tests/contract/test_docs_registry.py` + `test_user_docs_coverage.py`.

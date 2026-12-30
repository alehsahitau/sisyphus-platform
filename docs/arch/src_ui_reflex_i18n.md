# Локализация интерфейса (`src/ui_reflex/i18n/`)

> Язык интерфейса — свойство аккаунта (`app.users.locale`), а не сессии.
> Каталоги RU/EN лежат в `config/i18n/*.toml`, подстановка — через
> `dict[str, str]` в состоянии Reflex. Переводится весь shell и разделы рабочей
> области, чат, HITL, настройки и сервисные notice; справка `docs/user/` и ответы
> ассистента остаются русскими.

```text
config/i18n/
├── ru.toml            # "[catalogs.ru.<section>]" + ключ = последний сегмент
└── en.toml            # тот же набор ключей по-английски

src/application/i18n.py  # реестр: CATALOGS/KEYS, install_catalogs, resolve(), validate_catalogs

src/ui_reflex/i18n/
├── __init__.py        # публичная поверхность: t, resolve, translate_error, format_datetime, I18nState
├── catalog/
│   └── __init__.py    # адаптер: install_catalog_files → KEYS/LOCALES
├── state.py           # I18nState: зеркало локали и словарь подписей для рендера
├── dates.py           # format_date / format_datetime / format_short_datetime
├── plural.py          # plural(): RU три формы, EN две
└── errors.py          # translate_error(code, locale) и error_hint(code, locale, reason)

src/infrastructure/config/i18n.py         # I18nConfig: чтение, паритет, плейсхолдеры, коды ошибок
src/infrastructure/config/i18n_files.py   # установка файлового каталога в application-реестр
```

Реестр каталога живёт в `src/application/i18n.py`, потому что тексты нужны не
только UI: оговорку к ответу (`answer_caveat`) формирует и worker-процесс,
которому запрещено импортировать `ui_reflex`. Сервер остаётся авторитетом:
`I18nConfig` валидирует канон, а `install_catalogs` заменяет каталог процесса.
UI устанавливает каталог при импорте `src.ui_reflex.i18n.catalog`, worker — на
старте entrypoint через `install_catalog_files()`. Без установки `resolve` и
`known_keys` поднимают `RuntimeError`: application-слой файлов не читает,
отдельной bundled-копии нет — канон один.

## Хранение

`I18nConfig` (`BaseAppConfig`) читает ровно `config/i18n/ru.toml` и
`config/i18n/en.toml` из корня репозитория. Ключ живёт последним сегментом
таблицы: `[catalogs.ru.nav]` + `today = "Сегодня"`; ридер разворачивает секции
обратно в `nav.today`, а точка внутри имени ключа отклоняется как скрытая
вложенность. Устаревший вариант с плоским ключом в кавычках больше не читается,
поэтому такая структура отклоняется с подсказкой.

- Env, dotenv, `secrets_dir` и профильные оверлеи (`ru.prod.toml`) **не
  подключены**: тексты — данные поставки, а не настройка стенда. `APP_ENV` и
  `SISYPHUS_I18N_*` на каталог не влияют.
- Оба файла обязательны. Отсутствующий файл — `FileNotFoundError` с путём;
  битый TOML или рассинхрон ключей/плейсхолдеров/кодов ошибок —
  `I18nCatalogError` на старте, а не пустая подпись.
- UI загружает канон один раз при импорте `src.ui_reflex.i18n.catalog`, worker —
  на старте entrypoint; `install_catalog_files` через `install_catalogs`
  передаёт валидированный набор реестру `src.application.i18n`, значение канона
  кэшируется на классе `I18nConfig`, тесты сбрасывают его
  `clear_config_cache()`, а каталог ставят session-fixture из `tests/conftest.py`.
  Горячей перезагрузки текстов в процессе нет.

## Ключи

Плоские ключи с namespace-префиксом: `nav.*` (оболочка и навигация), `auth.*`
(вход, регистрация, восстановление), `settings.*` (включая подписи сроков
хранения `retention_*`), `today.*`, `chat.*` (включая `chat.welcome.starter_N_prompt`,
`chat.timeline.*` и `chat.share.link_*`), `agent_labels.*` (подписи
платформенных агентов), `workspace.*` (разделы рабочей области: память, MCP,
цели, история, решения, жизненный цикл, справка, заглушки), `goals.*`,
`notifications.*`, `research.*`, `common.*` и `errors.*` (машинные коды
`ApplicationError`). Точка внутри ключа — часть имени
(`chat.composer.placeholder`); вложенных словарей нет, потому что компонент
обращается к словарю по строке. Актуальный объём — 1507 ключей на локаль;
канонический компактный JSON (`sort_keys`, без пробелов) занимает 124 620 байт
для RU и 90 866 байт для EN, а исходные `config/i18n/ru.toml`/`en.toml` —
107 509 и 73 585 байт соответственно. JSON состояния с пробелами (RU) —
127 633 байта при пороге 130 000 (проверяет
`tests/unit/ui_reflex/test_i18n.py`).

Пользовательские тексты выключенных MCP и памяти не упоминают несуществующие
`config/mcp.toml`, `config/memory.toml` и `config/file_memory.toml`: подписи
`workspace.mcp.disabled_note`/`notice_disabled` и
`workspace.memory.disabled_title`/`disabled_hint`/`skills_disabled_*`/
`curation_disabled` говорят «настройкой установки», серверный текст отказа MCP
— тот же смысл.

`chat.welcome.starter_1..3` — заголовки нейтральных сценарных подсказок
платформы, `chat.welcome.starter_1..3_prompt` — их промпты для черновика; клик
заполняет черновик и не меняет выбранного агента.

Новые платформенные группы ключей: `chat.activity.*` (сводки и подписи шагов
активности), `chat.background_tasks.*` (статусы и ошибки фоновых задач),
`chat.attachments.*` (вложения черновика), `chat.compact_draft.*` (ручное
сжатие), `chat.chart.*` (Plotly), `chat.inspector.*` (включая RU
`plan_progress = "Готово {done} из {total} шагов"`), `chat.context.*`
(инспектор контекста), `workspace.automations.*` (автоматизации) и
`agent_labels.*` (включая async-воркеров). Удалённые продуктовые группы
отсутствуют; RU/EN паритет и снапшот `tests/unit/ui_reflex/test_i18n.py`
обновлены вместе с ключами.


Проекции рабочей области генерируют подписи на сервере: `mcp_server_view`,
`mcp_tool_view`, `memory_file_row`, `memory_inbox_row`, `memory_revision_row`,
`memory_skill_row`, `approval_view`, `proposal_queue_view`,
`decision_history_view`, `share_link_view` и `run_view` (включая
`agent_label`) принимают `locale` и форматируют даты тем же языком. Разделы
передают `view.locale`; отсутствие поля у фейка даёт RU-фолбэк, поэтому
серверный слой не зависит от Reflex-состояния.

Обе локали обязаны описывать одинаковый набор ключей и одинаковые `{placeholders}`,
а `errors.*` — покрывать коды `ApplicationError`: это проверяет `I18nConfig`
при загрузке, поэтому рассинхрон валит старт, а не рендерится пустой подписью.
`tests/unit/ui_reflex/test_i18n.py` дополнительно сверяет каталог со снимком
ключей/размера/хэша, а `tests/unit/infrastructure/test_i18n_config.py` — сами
правила загрузчика.

## Подстановка в компонентах

`t('nav.today')` возвращает `Var[str]`: обращение `state.messages["nav.today"]`
компилируется в `state.messages?.["nav.today"]`, поэтому смена языка обновляет
уже отрисованный tree без reload и без `@rx.var` на каждую подпись. Значение
подписи в PY-коде (серверные notice) берётся через `resolve(key, locale, **values)`;
плейсхолдеры подставляются тем же вызовом.

## Числовые формы

Русский требует три формы (`1 попытка`, `2 попытки`, `5 попыток`), английский —
две. Формы лежат в каталоге как обычные ключи `base.one`, `base.few`,
`base.many`, поэтому паритет RU/EN проверяется общим тестом; у EN `few` и `many`
совпадают. `plural(count, base, locale)` выбирает форму по последним цифрам
(исключение 11–14) и подставляет `{count}`; `t()` не меняется.

Состояние сессии получает только словарь текущей локали — не оба сразу.
Тест ограничивает JSON русской локали с пробелами 130 000 байтами; он занимает
127 633 байта. На группы workspace отдельно отведено менее 14 000 байт. До
следующего крупного расширения стоит вынести редко используемые группы настроек
в отдельное состояние с загрузкой по требованию.

## Локаль аккаунта

Значение живёт в `app.users.locale TEXT NOT NULL DEFAULT 'ru' CHECK (locale IN
('ru','en'))`. Набор совпадает с доменным `USER_LOCALES`; смена — только через
`SetLocaleUseCase`, который принимает `user_id` из проверенной сессии и
отклоняет значение вне набора. `AuthenticatedSessionDTO.locale` доносит выбор до
`PrincipalState`, а `I18nState.apply_locale` синхронизирует зеркало. Анонимный
посетитель всегда видит RU; страница публичной ссылки читает локаль из
`PrincipalState`, если сессия есть.

## Даты

`strftime('%b')` зависит от локали процесса, а она не переключается вместе с
интерфейсом. Поэтому месяцы заданы явными таблицами, а выбор формы идёт по
локали аккаунта: `format_short_datetime` повторяет текущий вид `14.11 13:30`
(EN — `Nov 14, 13:30`), `format_datetime` даёт `14 ноября, 13:30`, `format_date`
— `14 ноября 2026`. Шаблон короткой формы один на сервер и клиент:
`format_short_datetime` и `iso_moment` читают `config/ui.toml [datetime]`
(`short_ru`/`short_en`), поэтому override конфигурации меняет обе отрисовки.
Время выводится в той зоне, в которой пришло значение.

## Язык документа

`rx.App(html_lang=...)` фиксирует `<html lang="ru">` при компиляции: SSR не
знает аккаунт и не должен зависеть от сессии, поэтому компиляция всегда даёт
RU. Фактический язык переносит `assets/lang.js`: он читает `data-locale` с
корня авторизованной оболочки или страницы ссылки и присваивает
`document.documentElement.lang` после гидратации и при каждом переключении.
Скрипт статический и не отправляет события на сервер; анонимный посетитель
остаётся с RU.

## Принятые ограничения

- **Серверные тексты, записанные в момент события.** `run_view.detail`,
  `answer_caveat`, `ResolvedApproval.status_message` и подобные строки
  формируются application-слоем при записи и лежат в БД/событиях как есть.
  Они не переводятся на рендере: иначе журнал переписывал бы историю под
  текущий язык. Пользователь видит язык момента.
- **HTTP-ошибки auth.** `message` в `{ok:false, code, message}` остаётся
  RU-фолбэком: анонимные роуты (`login`, `register`, `forgot`, `reset`) не
  имеют проверенной сессии, а `Accept-Language` — клиентский ввод. Контракт для
  UI — `code`; коды и статусы не меняются, тела ответов при anti-enumeration
  остаются одинаковыми.
- **Справка и SSR-метаданные.** Тела `docs/user/*.md`, навигация и заголовки
  справки, `SECTION_TITLES`/`SECTION_DESCRIPTIONS` в `<title>` и meta остаются
  RU: контент справки — поставка на русском, а заголовок страницы компилируется
  до сессии. Полноту справки по разделам, ссылки README и страницу
  «Исследования» проверяет `tests/contract/test_user_docs_coverage.py`.
- **Отказ ссылки на разговор.** Серверные `UNIFORM_SHARE_DENIAL` и
  `EXPIRED_SHARE_MESSAGE` остаются RU в application-слое, но UI
  `SharedChatState.on_load_share` не показывает `exc.message`: истёкшая ссылка
  маппится на `chat.share.link_invalid`, остальные `ApplicationError` — на
  единое `chat.share.link_unavailable`, поэтому существование разговора не
  раскрывается, а текст зависит от `locale`.
- **Подтверждающее слово.** Формы удаления проверяет обработчик состояния UI
  до вызова use case: слово `УДАЛИТЬ` сравнивается без учёта регистра и
  пробелов по краям (`workspace/confirmation.py`), прикладной слой его не
  получает. EN-подписи честно просят русское слово; это значение исключено из
  проверки «EN без кириллицы».
- **Служебные тексты оператора.** Валидация конфигурации (`runtime/*`) и
  лимит загрузки (`upload_guard`) адресованы администратору стенда и остаются
  RU.

## Ошибки

Сервер отдаёт стабильный `ApplicationError.code` и машинные детали
(`details.reason`). Каталог обязан покрывать объединение закрытых реестров:
иерархию `ApplicationError`, `SPEECH_REJECTED_CODES`, `RUN_TERMINAL_ERROR_CODES`
и `API_BOUNDARY_ERROR_CODES`; полноту проверяют `I18nConfig` и
`tests/contract/test_error_codes_catalog.py`, паритет RU/EN —
`validate_catalogs`.

Пользовательская ошибка собирается из двух частей: `translate_error(code,
locale)` даёт текст `errors.<code>`, `error_hint(code, locale, reason=...)` —
что сделать (`error_reasons.<code>_<reason>`, иначе `error_hints.<code>`, иначе
пустая строка). Неизвестный или пустой код показывает `errors.internal`;
сырой серверный `message` пользователю не выводится и остаётся только для
логов и совместимости вызовов. Технические детали (имена классов, адреса,
конфиг) в каталог не попадают.

Notice-пути чата, терминальный исход запуска (payload `run.terminal` или код
`app.runs`) и строка истории запусков используют общий
`terminal_restore_notice`/`translate_error`: `error.message` в UI не
показывается, причина берётся из `error.details.reason`. Проверка ключа
провайдера (`probe_user_provider`) возвращает машинные причины, а экран
настроек переводит их через `workspace.settings.probe_*`. Локальные сообщения
разделов и чата следуют тому же правилу: код и причина вместо сырого текста.
`EventEnvelope.payload` несёт только код, серверный текст и машинные детали —
локализованные подписи в конверт не попадают.

## Проверки

`tests/unit/ui_reflex/test_i18n.py` — паритет ключей и плейсхолдеров, снимок
«тексты не изменились», `translate_error`/`error_hint`, `t()` как Var-выражение,
даты, числовые формы, размер словаря, отсутствие локализованного текста в
конверте события.
`tests/contract/test_ui_catalog_hygiene.py` — ни одного мёртвого ключа каталога
с явным allow-list динамических семейств и ни одной роли `TokenName` без
потребителя в UI-коде.
`tests/contract/test_error_codes_catalog.py` — покрытие `errors.<code>` всех
реестров (запуск, API, речь, `ApplicationError`), `chat.tool_error.<code>` для
`ERROR_CODES`, `error_reasons.provider_unavailable_<reason>` для всех причин и
инварианты `I18nConfig`.
`tests/unit/infrastructure/test_i18n_config.py` — загрузка двух файлов, отказ
при отсутствующем файле, паритет, плейсхолдеры, коды ошибок, игнорирование env и
профильного оверлея, изоляция кэша конфига.
`tests/unit/ui_reflex/test_i18n_ui.py` — связывание локали с сессией, EN-рендер
оболочки, чата, «Сегодня» и всех разделов рабочей области без кириллицы,
единственный переключатель в Settings, маркер `data-locale` и контракт
`assets/lang.js` для `<html lang>`.
`tests/unit/ui_reflex/test_projection.py` — подписи проекций чата/решений, подписи
агентов и даты на языке аккаунта.
`tests/unit/ui_reflex/test_share_localization.py` — локализованный отказ
просмотра по ссылке (истёкшая/недоступная) без серверного текста.
`tests/unit/ui_reflex/test_i18n_installation_texts.py` — тексты MCP и памяти не
ссылаются на `config/` и упоминают выключенное состояние «настройкой установки».
`tests/unit/application/test_user_locale.py` — владелец, допустимые значения,
неизменность чужого профиля.
`tests/integration/test_postgres_identity.py` — запись/чтение `locale` на живом
PostgreSQL и отказ CHECK на третьем языке.

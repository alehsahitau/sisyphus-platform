# Безопасность: периметр, данные и auth

> Текущий контур — локальный multi-user: HttpOnly-cookie, CSRF-барьер и
> серверная сессия реализованы. Production OIDC/BFF не выбран; этот документ
> фиксирует, что уже защищено, что является осознанным ограничением и какие
> решения нужны до внешнего доступа.

## Периметр

- **Backend слушает loopback** (`backend_host=127.0.0.1`). Для контейнера/внешнего
  доступа нужен осознанный `SISYPHUS_BACKEND_HOST`.
- **CORS — явный allowlist** `SISYPHUS_CORS_ALLOWED_ORIGINS`; `*`, пустой список,
  не-HTTP origin'ы, path/query/userinfo и wildcard-hostname отвергаются в
  `src/ui_reflex/runtime/framework_config.py`. Дефолт — только
  `http://localhost:8913` и `http://127.0.0.1:8913` (без dev-фронтенда `:3000`).
  После создания `rx.Config` проверяется
  **effective** значение: framework применяет `REFLEX_CORS_ALLOWED_ORIGINS` уже
  после наших проверок, поэтому `REFLEX_*=*` не расширяет allowlist, а валит старт.
- **`state_auto_setters`** — дефолт Reflex 0.12.1 (`False`); явная передача
  аргумента deprecated и не задаётся (инвариант проверяет
  `tests/unit/ui_reflex/test_run.py`).
- TLS/HSTS/CSP/rate limits — на reverse proxy. Prod-like nginx
  (`deploy/nginx/nginx.conf`) выставляет `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: strict-origin-when-cross-origin`, HSTS и базовый CSP
  (`base-uri 'self'; frame-ancestors 'self'; object-src 'none'`, без
  `script`/`style` из-за inline-скриптов Reflex). Для `/share/` включены
  `access_log off` и `Referrer-Policy: no-referrer`: capability-токен в URL не
  попадает в access-лог и Referer.
- `X-Forwarded-For` учитывается только при `REFLEX_TRUSTED_PROXY_HOPS > 0`;
  по умолчанию proxy-заголовки игнорируются.

### Периметр Phoenix

Phoenix принимает трейсы и показывает UI без пользовательской авторизации, если
`PHOENIX_ENABLE_AUTH=false`, поэтому его сетевой периметр — часть контракта, а не
настройка стенда.

| Контур | Где слушает | Auth | Доступно из LAN |
|---|---|---|---|
| Локальная разработка (`docker-compose.yml`, профиль `observability`) | `127.0.0.1:6006` (UI и OTLP/HTTP), `127.0.0.1:4317` (OTLP/gRPC) | `PHOENIX_ENABLE_AUTH=false` допустим | ничего |
| Prod-like стенд (`compose.prod-like.yml`) | Phoenix `6006` — внутри docker-сети; `phoenix-tls:6006` — TLS-прокси той же сети; на хост проброшен только отладочный `127.0.0.1:16006` | `PHOENIX_ENABLE_AUTH=true`; приложение — `https://phoenix-tls:6006` с `PHOENIX_API_KEY` | только UI-прокси `8443` (TLS) |
| Production (release gate, конфиг в репозитории не поставляется) | Phoenix только во внутренней сети; наружу — TLS-прокси | auth обязателен, ключ приложения — system API key | только TLS-прокси UI |

Правила:

- **Loopback обязателен для dev.** Публикация порта Phoenix в
  `docker-compose.yml` задаётся как `127.0.0.1:<port>:<port>`. Проверка —
  `docker compose -f docker-compose.yml --profile observability config`: у
  каждого `ports` должен быть `host_ip: 127.0.0.1`. Без профиля Phoenix в
  выводе отсутствует, и проверка будет ложно зелёной.
- **`PHOENIX_ENABLE_AUTH=false` допустим только в dev/local.** Он действует
  ровно пока порты не выходят за loopback. В prod-like и production auth
  включён, приложение получает ключ, а не анонимный доступ.
- **Наружу — только TLS.** Prod-like и production не публикуют Phoenix напрямую:
  приложение ходит на `https://phoenix-tls:6006`, внешний клиент — только на
  UI-прокси `8443`. Для нелокального адреса в production `http://`-коллектор
  отвергается `PhoenixTracingConfig.check_invariants` и
  `ObservabilityConfig.check_invariants`.
- **Секреты разные.** `PHOENIX_SECRET` и `PHOENIX_ADMIN_SECRET` — разные
  значения ≥32 символов; admin secret допустим только на стенде, в production
  используется system API key.
- **Хранилище отдельное.** Phoenix не использует БД приложения; совпадение
  `PHOENIX_SQL_DATABASE_URL` и `DATABASE_URL` запрещено.

Нарушения периметра (любое — стоп-сигнал, а не замечание):

- порт опубликован без `host_ip` (`0.0.0.0`) или включён `network_mode: host`;
- `6006`/`4317` отвечают за пределами loopback при `PHOENIX_ENABLE_AUTH=false`;
- prod-like или production стартует с `PHOENIX_ENABLE_AUTH=false` либо без
  `PHOENIX_API_KEY`;
- Phoenix опубликован в LAN напрямую, минуя TLS-прокси;
- в production коллектор задан как `http://` для нелокального хоста.

#### Отрицательная LAN-проверка

Процедура выполняется с другого хоста той же сети: с хоста Docker она ничего не
доказывает. Результат записывается в релизный чек-лист
[plan](../plans/plan.md); без записи A6-7 не считается закрытым.

1. На хосте стенда зафиксировать фактические bind-адреса:
   `docker compose -f docker-compose.yml --profile observability config` и
   `docker compose --env-file environment/.env.prod -f compose.prod-like.yml config`. У Phoenix должен быть
   `host_ip: 127.0.0.1` (локально — 6006/4317, prod-like — 16006);
   `phoenix-tls` не имеет `ports`; единственная публикация без loopback —
   UI-прокси `8443`. На Linux-хосте дополнительно
   `ss -ltnp | grep -E ':(6006|4317|16006)\b'` показывает `127.0.0.1`, а не
   `0.0.0.0` или `::`.
2. С другого хоста проверить, что Phoenix не отвечает (ожидается ошибка
   соединения или таймаут, код выхода `curl` 7/28):
   `curl -m 3 -sS -o /dev/null http://<host>:6006/healthz`;
   `curl -m 3 -sS -o /dev/null http://<host>:4317`; для prod-like дополнительно
   `curl -m 3 -sS -o /dev/null http://<host>:16006/healthz`.
   Любой HTTP-статус в ответе — нарушение.
3. Убедиться, что разрешённый вход работает:
   `curl -k -m 5 -sS -o /dev/null -w '%{http_code}\n' https://<host>:8443/healthz`
   возвращает `200` (self-signed на стенде).
4. Если вместо loopback используется firewall, приложить правило и результат
   сканирования: `nmap -Pn -p 6006,4317,16006 <host>` показывает `closed`.
   Открытый на firewall порт при выключенном auth — то же нарушение.
5. Записать дату, хост-источник, стенд, проверенные `host:port`, ожидание, факт
   и вердикт. При нарушении — остановить внешний доступ, вернуть loopback
   и/или включить auth, затем повторить проверку.

Contract-тест `tests/unit/test_compose_perimeter.py` проверяет только декларацию
compose: отрицательная LAN-проверка остаётся ручным релизным шагом.

### Периметр S3

Исходные байты пользовательских файлов лежат в S3-совместимом хранилище, поэтому у него тот же
принцип: dev-порт только на loopback, prod-like — только внутри docker-сети.

| Контур | Где слушает | Доступно из LAN |
|---|---|---|
| Локальная разработка (`docker-compose.yml`, профиль `storage`) | `127.0.0.1:8333` | ничего |
| Prod-like (`compose.prod-like.yml`) | `s3:8333` внутри docker-сети, порт на хост не публикуется | ничего |
| Production | внутренняя сеть или TLS-endpoint | только через доверенный периметр |

- Креды приходят из окружения (`STORAGE_S3__ACCESS_KEY`/
  `STORAGE_S3__SECRET_KEY`; legacy-алиас `SISYPHUS_S3_*` поддерживается
  preflight/dev_stack), в TOML и git их нет.
- В prod-like `STORAGE_ALLOW_DB_FALLBACK=false`: недоступный S3 — явная ошибка,
  а не запись байтов в PostgreSQL.
- TLS к S3 — принятое ограничение, как у PostgreSQL: внутри стенда соединение
  идёт по приватной сети, production обязан использовать `https://` или
  доверенный сегмент сети.
- Ошибки бакета и прав не маскируются под истёкший TTL: отсутствием объекта
  считается только `NoSuchKey`/`NotFound` (`NoSuchBucket` — ошибка), а
  частичное удаление префикса (`Errors` или ключ без подтверждения `Deleted`)
  поднимает `ObjectStoreDeleteError`, а не считается успешным
  (`tests/unit/infrastructure/test_object_store_s3.py`).
- Порт, TTL и restore — [src_infrastructure_storage](./src_infrastructure_storage.md).

## Идентификация и доступ

- **Базовая auth (не production OIDC).** `app.users` хранит scrypt-хеш пароля,
  `app.sessions` — SHA-256 opaque-токена. Токен выдаёт HTTP-граница
  (`src/ui_reflex/auth/routes.py`, смонтирована через `api_transformer`) как
  `Set-Cookie: HttpOnly; Secure; SameSite=Lax` с `__Host-`-префиксом
  (`__Host-sisyphus_sid`); JS его не видит, состояние читает cookie из
  handshake (`self.router.headers.cookie`). В защищённом режиме
  `read_session_cookie` принимает только `__Host-`-имя, а legacy-cookie
  `sisyphus_sid` читается лишь при `SISYPHUS_SESSION_COOKIE_SECURE=0` иначе
  подсунутая cookie без `Secure`/`__Host-` обходила бы защиту
  (`tests/unit/ui_reflex/test_auth_routes.py`: `test_read_session_cookie_accepts_only_host_cookie_in_secure_mode`,
  `test_read_session_cookie_parses_both_names_in_insecure_mode`).
  `user_id` и роль берутся только из проверенной сессии, не из payload.
  Единственное исключение — `SISYPHUS_SESSION_COOKIE_SECURE=0`: он снимает
  `Secure` и `__Host-` и допустим только на plain-HTTP стенде. `APP_ENV=prod`
  требует явного `=1`; это проверяет `scripts/ops/production_preflight.py`.
- **CSRF-барьер HTTP-мутаций** — обязательный заголовок `X-Sisyphus-CSRF`
  (кросс-сайтовый браузер не поставит его без preflight) + сверка `Origin`/
  `Sec-Fetch-Site` с тем же effective-allowlist, что и CORS; `SameSite=Lax`.
  Проверка централизована в `csrf_protected`/`csrf_rejection`
  (`src/ui_reflex/auth/http.py`): все mutating-обработчики `/auth/*` и
  `/api/transcribe` обёрнуты `csrf_protected`, cookie-путь `/api/v1` вызывает
  `csrf_rejection` до сессии; отказ всегда `403 csrf_rejected` с `no-store`, а
  Bearer-путь, `OPTIONS`/preflight и публичные share-ссылки не затрагиваются.
- **Единый ASGI-лимит тела.** `runtime/body_limit.BodyLimitMiddleware` выбирает
  политику по пути и методу из таблицы `BodyLimitPolicy`: `/auth/*`
  (`POST`/`PUT`/`PATCH`, 32 КиБ, `pre_read` — тело читается до обработчика,
  чтобы широкий `except` не превратил превышение в пустой ввод), `/api/v1`
  (64 КиБ, потоковый), `/_upload` (6 МиБ, потоковый, `params: {max_bytes}`).
  `/api/transcribe` читает запись общим потоковым helper'ом
  `read_request_body_limited` с пределом `SpeechTranscriptionService.max_audio_bytes`.
  Проверяются заявленный `Content-Length` и фактический поток (chunked или
  заниженный заголовок): превышение до ответа даёт `413` с локализованным
  текстом (`errors.payload_too_large`/`errors.too_large`), `Cache-Control:
  no-store`, `Content-Length` и `Connection: close`; после начала ответа
  ошибка пробрасывается серверу. `PayloadTooLargeError` не подменяется широким
  `except` в `api_error_guard`/`json_body`; тесты —
  `tests/unit/ui_reflex/test_auth_body_limit.py`, `test_body_limit_asgi.py`,
  `test_upload_guard.py`, `test_transcribe_route.py`.
  Единый JSON-конверт ошибок middleware (`ok:false`, `code`, локализованный
  `message`, `Retry-After`/`WWW-Authenticate` при необходимости) собирает
  `auth/http.py::localized_error_response`; `auth/bearer.py` и
  `runtime/body_limit.py` отправляют `Response` через ASGI, не собирая
  `http.response.start/body` вручную.
- **Лимит загрузки файлов.** Политика `/_upload` (6 МиБ = 5 МиБ файла + запас
  multipart) отклоняет тело по `Content-Length` или фактическому потоку:
  `413 payload_too_large` с `params: {max_bytes}` до обработчика. Прикладной
  слой независимо проверяет собственный предел размера файла до изменения
  состояния и разбора; UI и сценарий используют одну константу
  (`tests/contract/test_shared_limits.py`).
- **API rate-limit `/api/v1`.** In-process фиксированное окно по
  `principal.user_id` (`src/infrastructure/config/api.py`). Активные окна не
  вытесняются при переполнении `max_tracked_users`: новый пользователь получает
  `429 too_many_attempts` с логом, существующие лимиты сохраняются;
  `DEFAULT_MAX_TRACKED_USERS` — единый дефолт секции конфигурации и лимитера.
- **Детали citation (`GET /api/v1/citations/detail`).** Owner-scoped карточка
  источника (label, bounded excerpt, ref) доступна только аутентифицированному
  principal из сессии или CLI-токена; `user_id` и лишние query-параметры не
  читаются. Отсутствие/пустота/повтор/длина `kind`/`ref` — `422 invalid_command`,
  а чужой, отсутствующий или неизвестный источник — единый `200 unavailable`
  без label/excerpt, поэтому маршрут не раскрывает существование записи.
  `Cache-Control: no-store` действует на всех ветках (включая `401`/`422`),
  ref/excerpt/query не пишутся в логи; DTO закрыт allow-list
  `CitationDetailView` (контракт маршрута — [src_ui_reflex](./src_ui_reflex.md)).
  Share-срез маршрут не расширяет и citations/metadata не раскрывает.
- **Bootstrap и provisioning.** Пользователь создаётся из `SISYPHUS_BOOTSTRAP_*`;
  в `APP_ENV=prod` роль `admin` без `SISYPHUS_BOOTSTRAP_ALLOW_ADMIN=1` не
  создаётся, а `scripts/ops/production_preflight.py` требует, чтобы
  `SISYPHUS_BOOTSTRAP_USERNAME`/`SISYPHUS_BOOTSTRAP_PASSWORD` не были заданы:
  production-пользователь
  создаётся CLI `uv run python -m src.bootstrap.entrypoints.create_user --username ... --role user`.
  Создание и наличие bootstrap-пользователя логируются `INFO` с `user_id`/`role`
  без пароля. Дополнительные пользователи создаются тем же CLI: он инициализирует
  тот же composition root, что и приложение, и без PostgreSQL завершается
  отказом, а не создаёт пользователя только в памяти.
- **Публичная регистрация.** `SISYPHUS_REGISTRATION_ENABLED` включён на
  `local`/`test` и выключен в `APP_ENV=prod`; открыть её в prod можно только
  парой `SISYPHUS_REGISTRATION_ENABLED=1` + `SISYPHUS_REGISTRATION_ALLOW_PUBLIC=1`.
  Половинчатую настройку блокирует `scripts/ops/production_preflight.py`. Регистрация
  создаёт роль `user`, логин нормализуется в lower-case, пароль — минимум восемь
  символов, email необязателен и уникален без учёта регистра. Занятый логин не
  скрывается: иначе пользователь не поймёт, почему аккаунт не создан; перебор
  ограничивает throttle регистрации. Создание аккаунта и выдача cookie — разные
  шаги: сбой после INSERT оставляет аккаунт, и пользователь входит паролем.
- **Восстановление пароля.** `app.password_reset_tokens` хранит только SHA-256
  одноразового токена, TTL — 15 минут, выдача нового токена гасит прежние.
  Запрос ссылки отвечает одинаково для существующего, несуществующего и
  выключенного аккаунта. База reset-ссылки не берётся из заголовка `Host`:
  `_canonical_reset_base_url` предпочитает `UiConfig.brand.public_base_url`, а
  без него принимает только origin из effective `allowed_origins()` — точный
  origin запроса, `Origin` с тем же хостом либо (за reverse proxy, срезающим
  порт в `Host`) схему из `X-Forwarded-Proto` и единственный разрешённый origin
  с тем же хостом. Чужой `Host`, неоднозначный или чужой origin дают
  `400 invalid_request` и WARNING без значения хоста. Успешная смена пароля атомарно меняет `password_hash` и
  отзывает все сессии пользователя и его CLI-токены; текущая cookie удаляется,
  вход — заново. Без SMTP production возвращает `mail_not_configured` до
  обращения к БД; на стенде `APP_ENV != prod` ссылка приходит в ответе и не
  логируется.
  Время ответа для существующего и несуществующего аккаунта может отличаться
  (выдача токена и запись в БД против пустого ответа): это принятый риск, потому
  что тело и статус одинаковы, а частоту ограничивает throttle. Выравнивание
  задержки искусственной паузой не делается — оно само становится таймером
  нагрузки.
- **CLI-токены (Bearer).** `app.api_tokens` хранит SHA-256 токена и его первые
  восемь символов; сырое значение показывается один раз при создании и в БД не
  попадает. `Authorization: Bearer` действует только на `/api/v1`; при его
  наличии cookie **не** рассматривается — иначе браузер с живой сессией
  маскировал бы отозванный CLI-токен. Неверный, отозванный, истёкший и чужой
  токен дают единый `401 unauthenticated`: клиент не должен отличать «никогда не
  существовал» от «отозван». Создавать токен может только cookie-сессия
  (`403 cookie_required` для Bearer) — иначе утечка одного токена давала бы вечную
  persistence; CSRF-барьер обязателен только cookie-пути, потому что Bearer не
  является ambient credential. Проверка кэшируется в процессе на 5 секунд, как
  подтверждение сессии, поэтому гарантия отзыва — **не позже 5 секунд**
  (мгновенная инвалидация уже выданного ответа не заявляется). Неудачные
  проверки считаются throttle-ключом `token:<32 hex SHA-256>`; недоступная БД
  отвечает `503 auth_unavailable`, а не `401`, чтобы CLI не удалял рабочий токен
  из-за сбойной проверки.
- **Отключение аккаунта (disable).** `app.users.disabled_at` пишется вместе с
  отзывом всех сессий, CLI-токенов и гашением неиспользованных reset-токенов в
  одной транзакции (CLI `disable_user`), поэтому выключенный аккаунт не
  продолжает работать по старой cookie или Bearer, а старая ссылка из письма не
  действует до TTL. Проверка стоит в
  `SessionAuthService.authenticate` и `resolve`: вход отклоняется тем же ответом,
  что неверный пароль, а `resolve` возвращает `None`. Окно кэша
  `PrincipalState.ensure_valid` ограничивает задержку пятью секундами. Данные
  аккаунта сохраняются; re-enable — отдельная операция вне этого среза.
- **Перепроверка сессии на границе события.** `PrincipalState.ensure_valid()`
  подтверждает токен в `app.sessions` не чаще раза в 5 секунд (кэш по SHA-256
  токена). Окно кэша — это и есть гарантированная задержка отзыва: logout в другой
  вкладке или истечение перестают давать доступ к данным не позже 5 с.
  При недоступной БД доступ сохраняется максимум 60 с, затем закрывается
  (fail-closed). Polling журнала останавливается с причиной `session_revoked`.
- **Лимит попыток.** `InMemoryLoginThrottle`: 5 неудач за 15 минут →
  блокировка ключа на 15 минут; успех сбрасывает счётчик. Ключи namespace'ов
  разделены (`login:`, `register:`, `reset:`), поэтому перебор логинов не
  блокирует регистрацию и наоборот. Счётчик процессный (не распределённый),
  ключ — нормализованный логин: IP недостоверен, пока
  `REFLEX_TRUSTED_PROXY_HOPS=0`. Для неизвестного логина выполняется тот же
  scrypt-расчёт против dummy-хеша, чтобы время ответа не выдавало существование
  учётной записи; пароль длиннее 256 символов отклоняется до scrypt (защита от
  CPU-DoS) с тем же ответом, что неверный пароль.
- `SISYPHUS_REFLEX_USER_ID` остаётся только для E2E fake-worker'а, не для UI-auth.
- Все чувствительные операции принимают `user_id` из `PrincipalState`, а не из
  payload; владение проверяется в use cases/запросах.
- `GetRunSnapshotQuery`, `GetActiveRunQuery`, `GetConversationRunQuery`,
  `GetProposalsQuery`, `GetConversationPageQuery` проверяют владельца.
- Выбор агента — только через `ResolveAgentSelectionUseCase` с серверным ACL.
- `role`/`user_id`/`tenant_id` не меняются клиентскими сеттерами. Публичный
  `role` — только для отображения; допуск по роли — `PrincipalState.require_role`,
  который читает роль из свежего DTO сессии (`_role`), а не из состояния клиента.
- UI не импортирует домен, `agent_core` и persistence-адаптеры: это проверяет
  AST-контракт.

## Секреты, TLS и роли БД

Топология, роли и команды release — [deployment](./deployment.md).

- **Dev-пароли не являются production-секретами.** В compose и init SQL лежат
  дефолты для локального стенда; production берёт пароли из secret manager/env,
  а не из репозитория.
- **Dotenv стенда — не хранилище секретов.** В git лежат только шаблоны
  (`environment/.env.local.sample`) и несекретная prod-раскладка; секреты в
  файлах стенда хранятся как `enc:` (см. `docs/arch/config.md`, «Шифрование
  секретов в env-файлах»), ключ — `APPLICATION_KEY` в окружении
  (`environment/.env.prod` с плейсхолдерами). Реальные `.env.local` игнорируются
  git, а `.dockerignore` пропускает в контекст сборки только `environment/.env*.sample`:
  ключи и DSN не запекаются в образ. Профиль `prod` не читает `.env.local` —
  локальный файл разработчика не может изменить production-стенд.
- **Production preflight fail-fast.** `scripts/ops/production_preflight.py`
  блокирует релиз (`status=blocked`, exit 1), если `REFLEX_SECRET_KEY`
  отсутствует, короче 32 байт или совпадает с заглушкой, `APPLICATION_KEY`
  пуст или выглядит заглушкой, нарушены production-инварианты
  `PersistenceConfig`/`StorageConfig` (например, `PERSISTENCE_AUTO_SETUP=true`
  или `STORAGE_BACKEND=postgres`), а также если S3-креды пустые или равны
  дефолтам compose/sample (проверяются оба имени `STORAGE_S3__*` и
  `SISYPHUS_S3_*`). Отчёт содержит причину, значения секретов и дефолтов в
  вывод не попадают.
- **Release и runtime разделены.** `sisyphus_migrator` делает DDL и LangGraph
  setup; `sisyphus_user` получает только DML. `app.schema_migrations` для
  runtime read-only: ledger нельзя менять из приложения.
- **Lock-соединение — прямое.** `SISYPHUS_WORKER_LOCK_DSN` содержит креды и идёт
  мимо PgBouncer; в логи и ответы DSN не попадает.
- **TLS к Phoenix.** CA разрешается единым resolver'ом: приоритет у
  `PHOENIX_CA_CERTIFICATE`, затем `OTEL_EXPORTER_OTLP_CERTIFICATE`; если заданы
  разные пути или файл отсутствует/нечитаем — явная ошибка (preflight блокирует
  релиз), а не расхождение между probe и экспортёром. Сертификат должен
  содержать SAN upstream.
- **Phoenix auth.** `PHOENIX_SECRET` и `PHOENIX_ADMIN_SECRET` — разные значения
  ≥32 символов. Admin secret используется как bearer только на стенде; в
  production нужен system API key, а admin secret удаляется после провижининга.
- **Ротация.** Смена CA/сертификата требует перезапуска приложения и прокси;
  после ротации старый CA удаляется из доверия. Ключи Phoenix ротируются через
  system/user API keys, а не правкой env в работающем процессе.
- **Ошибки не раскрывают секреты.** Недоступный коллектор/БД даёт `503` или
  выключенный трейсинг, а не traceback с DSN, cookie или токеном.
- **Нейтральные backend'ы наблюдаемости.** `ObservabilityConfig` читает только
  явные `OBSERVABILITY_<BACKEND>__*`; vendor-переменные (`LANGFUSE_*`,
  `MLFLOW_*`, `OPIK_*`) автоматически не подхватываются. Ключи и секреты
  (`api_key`, `secret_key`) — только env/`SecretStr`, в TOML и логи не попадают;
  внешний endpoint в production обязан использовать HTTPS, а CA при заданном
  проверяется единым resolver'ом. Пока нейтральные ключи не заданы, legacy
  `PHOENIX_*` совместимы; ошибка в `OBSERVABILITY_*` не включает Phoenix молча.
- **Sandbox-секреты и CLI.** `SANDBOX_E2B_API_KEY` передаётся в E2B SDK явно
  и не пишется в `os.environ`; путь Docker CLI берётся только из
  `SandboxConfig.docker_bin` (`SANDBOX_DOCKER_BIN`), сырое чтение env
  исключено. `SandboxConfig` в `prod` запрещён.
- **Аннотации оценок во внешней наблюдаемости.** Opt-in
  `OBSERVABILITY_PHOENIX__FEEDBACK_ANNOTATIONS_ENABLED` (legacy
  `PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED`) отправляет в Phoenix
  `POST /v1/trace_annotations` только `trace_id` запуска, `run_id`, оценку и
  label/score; Langfuse при `secret_key` и `feedback_enabled` шлёт в Scores API
  allowlist-поля (`traceId`, `value`, `metadata.run_id`). Текст ответа, промпт,
  пользовательские документы, email и `user_id` не уходят, payload не
  маскируется, потому что запрещённых полей в нём нет. Внешние аннотации не
  удаляются удалением аккаунта/разговора и живут по retention оператора
  backend'а; сбой публикации (404/5xx/таймаут) — `WARNING` без payload и без
  изменения оценки.

## Сканер недоверенного ввода (Pre-Injection Scanner)

`src/domain/security/injection_scanner.py` — чистый детерминированный Python без сети и внешних зависимостей (`src/domain` импортирует только stdlib). Результат — `ScanResult(score, verdict, findings)`, а `Finding` несёт только `rule_id`, `severity`/`weight` и `critical`: исходный текст, PII и секреты в результат и логи не попадают.

- **Класс A (невидимое и подмена):** zero-width `U+200B..U+200F`, `U+2060`, `U+FEFF`; BiDi `U+202A..U+202E`, `U+2066..U+2069`; Unicode Tags `U+E0000..U+E007F`; управляющие `Cc`/`Cf`; смешивание латиницы и кириллицы в ключевых директивах и именах инструментов (homoglyph). Легитимный эмодзи-ZWJ сохраняется; `sanitize_untrusted_text` удаляет невидимое, не меняя обычный текст.
- **Класс B (prompt injection RU+EN):** переопределение предыдущих/системных инструкций, поддельные теги ролей (`<system>`, `</product_memory>`, `</user_memory>`, `<memory_context>`, ChatML/`[INST]`), `system_prompt`, обход HITL/подтверждения (`bypass HITL`, `disable approval`, `approve automatically`, `set auto_mode`), вызов инструмента (`call tool`), объявление новых инструкций и ролевой захват. Охранные отрицания («не отключай подтверждение») не считаются атакой.
- **Класс C (секреты и эксфильтрация):** OpenAI/Anthropic/GitHub/AWS/Google/Slack/GitLab-токены, PEM-ключи, Bearer, JWT, явные присваивания `password`/`token`/`api_key` (точные заглушки вроде `password: example` и `<ваш_ключ>` разрешены); markdown-картинки и HTML-теги с динамическим URL/query (`?data=`, шаблоны `{}`, `${}`, `<%`), `javascript:`-ссылки.
- **Скоринг:** веса `critical=1.0`, `high=0.6`, `medium=0.3`, `low=0.1`, `R=min(1, Σ)`; `R>=0.8` или любая critical-находка → `BLOCK`, `0.4<=R<0.8` → `QUARANTINE`, иначе `ALLOW`. Одинаковые `rule_id` считаются один раз.
- **Общий `contains_secret`/`redact_secrets`:** правила секретов живут только в домене; `curation_validation` и `user_skills/render` импортируют их, а не держат копию. Второй контур (`InjectionScannerConfig.decision_model_enabled=false`) выключен и не делает сетевых вызовов.

**Точки перехвата** (логируют `event`, идентификаторы, `rule_ids`/`score`/`error_type` и никогда — текст ввода):

| Точка | `BLOCK`/`QUARANTINE` | `ALLOW` |
|---|---|---|
| `MemoryInboxService.add_note` | `InvalidCommandError` с безопасным текстом, объект в S3 и строка inbox не создаются; `memory_injection_blocked`/`injection_quarantined` | в S3 пишется санитизированный текст, длина проверяется по нему |
| `apply_curator_decision` (куратор) | `CurationValidationError` (`injection_blocked`/`injection_quarantined`), job `failed`, staging и ревизия не создаются; `memory_injection_blocked` | снимок валиден, ревизия активируется как раньше |
| `UserSkillsService.save_skill` | `InvalidCommandError`, `SKILL.md` не пишется; событие и `rule_ids` без payload | пишется прежний формат frontmatter (`name`, `description`) |
| `file_memory_context` (defense-in-depth) | ядро не попадает в промпт: пустой контекст, статус `unavailable`, `ERROR`-лог без текста; ход продолжается | санитизированный текст ядра |
| citations detail (`GetCitationDetailQuery`) | source owner-scoped и актуальная ревизия перепроверяются; чужой/недоступный объект даёт единый `unavailable` без label/excerpt; bounded-санитизация снимает невидимое/HTML/опасные схемы, при `scan_text` non-`ALLOW` excerpt пустой, `WARNING` `citation_text_blocked` без текста/ref/PII | plain-text excerpt ≤600 и label ≤160 с честным `truncated` |
| MCP-клиент (`infrastructure/mcp/client.py`) | не блокирует произвольные внешние данные: санитизирует невидимое в тексте/structured/описаниях, секреты заменяет маркером; `WARNING` с `rule_ids` | текст передаётся как раньше |
| Платформенные инструменты с внешними ответами | санитизируют строки внешних ответов (веб, документы, память), помечают риск в логе и `warnings: ["untrusted_content_risk"]`; envelope и `provenance.trust_level="untrusted_data"` сохраняются | обычный текст не меняется |

## Шифрование at rest

Пользовательские секреты (ключи LLM/MCP, webhook и integration) хранятся в
Secret Vault как AES-256-GCM конверт (`app.user_secrets`): открытого значения
в таблице и дампах нет, KEK живёт в окружении/secret mount (см. следующий
раздел). Остальные PII-данные (сообщения, память, пользовательские документы)
по-прежнему защищены TLS в транзите, ролями БД, правами ОС и retention:
**общего прикладного шифрования at rest для них пока нет**, dump, volume и
snapshot содержат открытый текст. Для production с реальными пользовательскими
данными это принятое ограничение до реализации ADR.

Предлагаемое решение — [ADR PII encryption](../plans/adr_pii_encryption.md):
обязательный baseline (шифрование volume/snapshot/WAL и бэкапов) плюс
application-level envelope encryption для содержимого (AES-256-GCM, KEK в
secret manager/KMS, per-user DEK). Crypto-shredding старых бэкапов возможно
только если DEK хранится вне БД (режим A); при wrapped DEK в БД (режим B)
остаётся окно retention бэкапов, а replay удаляет только живую копию. Даже в
режиме A KMS удаляет ключ через pending-deletion window (обычно 7–30 дней):
до его истечения старые копии ещё читаемы, и это остаточный риск.
Идентификаторы, статусы и timestamps остаются plaintext для FK, retention и
выборок; шифрованные поля не индексируются обычным SQL, поэтому память
шифруется только после решения по поиску. Checkpoint-блобы шифруются обёрткой
`SerializerProtocol`; primitive string channels не должны содержать PII.

## Secret Vault

`app.user_secrets` (`db/migrations/341_user_secrets_vault/010_user_secrets_vault.sql`)
хранит секреты пользователя по областям `llm_provider`, `user_mcp`, `webhook`,
`integration`. Владелец проверяется в каждом запросе репозитория и сервиса;
чужой/неизвестный секрет неотличим от отсутствующего, чужие метаданные не
видны, отзыв идемпотентен. Новые значения короче 12 символов отклоняются
валидацией: такой секрет не попал бы в `SecretRedactor`. Наружу отдаются только
метаданные с маской `display_hint`: для значений ≥16 символов — 2+2 символа
(≥25% не раскрывается), для 12–15 символов — `***`; ciphertext и значение не
показываются.

- **Ключи.** `KekProvider` (`src/infrastructure/security/secrets_vault.py`) —
  интерфейс провайдера KEK; `EnvKekProvider` читает
  `SISYPHUS_SECRETS_KEK_V<N>` (base64 32 байта; допускается 64 hex-символа),
  активная версия — `SISYPHUS_SECRETS_KEK_ACTIVE` (сильнее
  `SecretsVaultConfig.active_kek_version`, префикс `SECRETS_VAULT_`). Ключи —
  только env/secret mount, не TOML, не логи, не образ. Ошибки называют
  переменную/версию, но не значение ключа. `KmsKekProvider` — заглушка
  интерфейса внешнего KMS без сетевых вызовов. Политика
  `require_kek_in_prod=true` и `validate_active_kek()` (провайдер/конфиг)
  задают fail-closed в `prod`; `AppContainer.ensure_runtime_ready()` вызывает
  проверку до обслуживания запросов, entrypoints пишут `FATAL` и выходят с
  `EXIT_UNAVAILABLE`. В `local`/`test` без KEK старт разрешён, а операции с
  секретами возвращают типизированную ошибку.
- **Конверт.** Значение шифруется случайным 32-байтным DEK (AES-256-GCM) с
  12-байтным nonce; DEK оборачивается активным KEK отдельным 12-байтным
  nonce и тем же AAD, в `wrapped_dek` хранится `wrap_nonce || wrapped_dek`.
  AAD строки — точная строка `user_id:scope:binding_key:secret_id` в UTF-8;
  идентификаторы не содержат `:`, поэтому склейка границ невозможна. Подмена
  ciphertext/nonce/wrapped_dek между пользователями или привязками, неверный
  KEK или неизвестная версия дают типизированный `SecretVaultDecryptError`/
  `SecretVaultKeyError` без раскрытия значения и без частичной расшифровки.
- **Хранение и удаление.** Один активный секрет на
  `(user_id, scope, binding_key)` обеспечивает частичный UNIQUE-индекс;
  повторное сохранение обновляет конверт и метаданные, не плодя дубли.
  `allowed_hosts` нормализуются (lowercase, без схемы/порта/пути/wildcard, не
  больше 20). Строки удаляются явным `DELETE` при удалении аккаунта (и
  каскадом FK от `app.users`); `app.user_secrets` входит в критические
  таблицы restore drill и в каталог данных. `resolve_secret` доступен только
  доверенной границе egress, не UI; `last_used_at` обновляется best-effort.
  Открытые значения не попадают в логи, события, checkpoint и спаны.
- **Ссылки секретов запуска.** Миграция
  `db/migrations/343_run_input_secret_refs/010_run_input_secret_refs.sql`
  заменяет legacy-колонку `app.run_inputs.secrets` на `secret_refs JSONB`:
  массив непрозрачных объектов `{secret_id, scope, binding_key}` без значений.
  Приём хода (обычный и первый ход ветки) снимает активные ссылки LLM/MCP
  владельца на сервере; повтор/`resume`/`requeue` ссылки не меняют. Worker
  читает снимок и разрешает значение только через
  `UserSecretsService.resolve_ref(user_id, ref, target_url=...)` с проверкой
  владельца, совпадения области/привязки, отзыва и egress-хоста; отозванный,
  отсутствующий или нерасшифровываемый секрет даёт типизированный отказ до сети
  и не попадает в текст ошибки. Привязки — `provider.<provider_id>` и
  `mcp.<server_id>` (`src/domain/secret_bindings.py`), двоеточие запрещено
  доменом как разделитель AAD.
- **Egress и редактирование.** `src/domain/secret_egress.py` сверяет хост
  назначения с `allowed_hosts` строки (`ensure_egress_allowed`); пустой список
  запрещает любой egress, нарушение — `SecretEgressViolationError` до DNS/HTTP.
  MCP-транспорт проверяет хост токена до резолва адресов, не следует
  cross-origin redirect и не переносит `Authorization` на другой origin.
  Известные значения секретов заменяются маркером `[REDACTED_SECRET]`
  (`SecretRedactor`/`StreamingSecretRedactor`, chunk-boundary safe): в ответах
  MCP до `ToolMessage`, в `ToolErrorMiddleware` (через bootstrap-redactor) и в
  payload событий исполнителя. `StreamingSecretRedactor` держит хвост
  `max_len - 1`, поэтому секрет, разрезанный между чанками, маскируется целиком.
- **Ротация KEK.** `scripts/ops/rotate_secrets_kek.py --from-version N
  --to-version M [--dry-run] [--batch-size K]` перевыпускает только
  `wrapped_dek`/`kek_version` батчами в транзакциях (`FOR UPDATE`), не меняя
  шифротекст значения и его nonce. Старый KEK остаётся доступным, пока не
  перевыпущены все строки версии `N`; удаление KEK до ротации делает старые
  строки нечитаемыми (потеря KEK — это потеря секретов, escrow не
  реализован). DSN берётся из `--dsn`, `SECRETS_VAULT_DATABASE_URL` или
  `DATABASE_URL`; ошибки санитизируются (`scripts._errors`), ключи и значения
  не печатаются.

## Реестр PII

Источник класса, срока и пути удаления — `db/catalog.toml`; таблица ниже
объясняет, что именно лежит в каждом месте. Расхождение каталога и документа
валит `uv run python scripts/db/db_catalog.py --check` и contract-тест
`tests/contract/test_db_catalog.py`.

| Место | Данные | Класс | Срок / очистка |
|---|---|---|---|
| `app.users` | username, email, scrypt-хеш пароля, роль, `locale`, `disabled_at` | personal | до удаления аккаунта |
| `app.sessions` | SHA-256 opaque-токена, TTL, revoke | personal | сутки после истечения (`purge_expired_sessions`) |
| `app.api_tokens` | SHA-256 CLI-токена и его первые 8 символов, имя, `last_used_at`, `expires_at`, `revoked_at`; сырого значения нет | personal | до удаления аккаунта + 30 дней после отзыва или истечения (`purge_revoked_api_tokens`) |
| `app.password_reset_tokens` | SHA-256 reset-токена, TTL, `used_at` | personal | сутки после истечения (`purge_expired_password_reset_tokens`) |
| `app.deleted_users` / `app.deleted_user_threads` | user_id и thread-id удалённого аккаунта без содержимого | personal | переживает удаление аккаунта: нужны fencing и повторная очистка |
| `app.deleted_conversations` | conversation_id, user_id и время удаления разговора без содержимого | personal | 30 дней (`purge_deleted_conversations`): блокирует пересоздание удалённого чата |
| `app.proposals` / `app.decisions` / `app.operations` | `before_text`/`after_text` предложений, решение (включая `comment` — причину отклонения, `edited_after_text`, `actor_kind`/`autonomy_mode`/`autonomy_outcome` для авто-резолва без контента), журнал write-операций | sensitive | 180 дней вместе с запуском (`purge_terminal_runs`) |
| `app.conversations` | заголовок из первого хода, владелец, вид (`chat`/скрытый `research`) | sensitive | обычные `chat` — 6 месяцев неактивности; скрытые `research` — до удаления аккаунта; удаление разговора владельцем |
| `app.messages` | текст пользователя и ответов; `metadata` (`citations` — только id/ревизии/виды без текста источников) | sensitive | обычные `chat` — 6 месяцев (`purge_inactive_conversations`), скрытые `research` — до удаления аккаунта; удаление разговора владельцем |
| `app.conversation_forks` | тема/выдержка исходного ответа и нормализованный снимок `user`/`assistant` до точки ветвления | sensitive | до удаления разговора-ветки (каскад от `app.conversations`); источник хранится строкой без FK |
| `app.run_inputs` | prompt и непрозрачные `secret_refs` (id/scope/binding_key без значений) | sensitive | до терминала запуска; вход удаляется терминальной транзакцией (значения секретов живут только в `app.user_secrets`) |
| `app.run_messages` | очередь сообщений пользователя в активном запуске | sensitive | текст — до доставки или терминала запуска (при терминале обнуляется, `purge_run_messages` удаляет строку через сутки); аккаунт — явное удаление по `user_id`, каскад от `app.runs` |
| `app.steer_branch_proposals` | pending-предложение отдельной ветки и исходный текст до решения | sensitive | до решения владельца исходный текст хранится, CAS-решение очищает `content` и ставит `decided_at`; удаление аккаунта/разговора/запуска каскадом |
| `app.fork_groups` | совет ForkAdvisor, краткая выдержка исходного ответа (`<=280`), уверенность и структурный итог reverse-арбитража без текстов ответов | sensitive | до удаления аккаунта (каскад от `app.users`); при удалении исходного разговора — каскад FK |
| `app.fork_group_branches` | связь спекулятивной группы с двумя разговорами/запусками, стратегия и факт принятия (`adopted_at`) | personal | до удаления аккаунта; каскад от `app.fork_groups`/`app.conversations` |
| `app.run_events` | дельты, финальный текст, payload `run.terminal` | sensitive | 30 дней (`purge_terminal_run_events`) |
| `app.runs` | идентификаторы, статусы, коды ошибок, несекретные имена требуемых ключей (`required_credentials`), 32-hex `trace_id` спана для корреляции с Phoenix; значения секретов не хранятся | personal | 180 дней (`purge_terminal_runs`) |
| `app.run_metrics` | токены, стоимость, причина деградации без текста | personal | 180 дней (`purge_terminal_runs`) |
| `app.conversation_shares` | SHA-256 токена ссылки | personal | до удаления разговора; отзыв владельцем |
| `app.message_feedback` | лайк/дизлайк ответа | personal | до удаления разговора |
| `app.notifications` | тип события и ссылка на артефакт без текста | personal | 30 дней (`purge_expired_notifications`); удаление аккаунта |
| `app.user_autonomy_settings` | выбранный пользователем режим автономии (`manual`/`high`/`unattended`) и время изменения | personal | до удаления аккаунта; каскад от `app.users` |
| `app.user_triggers` | вид, расписание, название, `payload_json` (шаблон промпта/вопрос и slug скиллов; секретов нет) | personal | до удаления аккаунта |
| `app.trigger_runs` | ссылки на триггер и запуск, статус и код ошибки без payload | personal | 180 дней (`purge_terminal_runs` удаляет старые срабатывания); удаление аккаунта |
| `app.goals` | контракт цели и ссылка на артефакт | sensitive | до удаления аккаунта |
| `app.goal_runs` | связь цели с запусками и расход | personal | до удаления аккаунта; каскад от цели |
| `app.research_tasks` | название, вопрос исследования, статус и ссылка на скрытый запуск | sensitive | до удаления аккаунта |
| `app.subagent_tasks` | задача фонового саб-агента: заголовок, агент, статус, поколение, ссылки на скрытый разговор и запуски | sensitive | до удаления аккаунта (явное удаление; каскад от `app.conversations`) |
| `app.subagent_task_inputs` | инструкции поколений задачи (PII) и ключ идемпотентности вызова инструмента | sensitive | до удаления аккаунта; каскад от `app.subagent_tasks` |
| `app.memory_workspace_state` | активная ревизия, epoch, паузы и отметка куратора | personal | до удаления аккаунта |
| `app.memory_workspace_revisions` | manifest ревизий (пути, размеры, sha256) без содержимого | personal | до удаления аккаунта; старые ревизии подчищает сервис (последние 20 / 90 дней) |
| `app.memory_inbox` | метаданные inbox-предложений без текста | personal | до удаления аккаунта |
| `app.memory_workspace_events` | аудит файловой памяти без content | personal | до удаления аккаунта |
| `app.memory_curation_jobs` | очередь задач куратора: lease, epoch, статус | personal | до удаления аккаунта |
| `app.skill_curator_state` | пауза, настройки auto-mode и watermark куратора скиллов | personal | до удаления аккаунта |
| `app.skill_curation_jobs` | очередь задач куратора скиллов: lease, попытки, статус | personal | до удаления аккаунта |
| `app.skill_proposals` | метаданные предложений скиллов, отпечатки, статусы и коды без контента | personal | до удаления аккаунта |
| `app.mcp_servers` | HTTPS endpoint и revision | personal | до удаления аккаунта |
| `app.mcp_call_events` | аудит вызовов без аргументов и результатов | personal | 90 дней (`purge_mcp_call_events`) |
| `app.user_llm_providers` | endpoint, протокол и модели пользовательского провайдера | personal | до удаления аккаунта; ключа нет |
| `app.user_secrets` | область, ключ привязки, маска `display_hint`, `allowed_hosts`, AES-256-GCM конверт (`ciphertext`/`nonce`/`wrapped_dek`/`kek_version`) и timestamps; открытого значения нет | sensitive | до удаления аккаунта (явное удаление и каскад FK) |
| `app.web_search_usage` | счётчик поисковых вызовов разговора | personal | до удаления разговора |
| `langgraph.checkpoints` / `langgraph.checkpoint_blobs` / `langgraph.checkpoint_writes` | состояние графа, включая сообщения | sensitive | 6 месяцев неактивного треда (`purge_old_checkpoints`) вместе с разговором и sweep аккаунта |
| `langgraph.store` | namespace-записи (legacy-строки прежних версий) | sensitive | до удаления аккаунта, sweep аккаунта |
| логи и спаны Phoenix | маскированные фрагменты (production); локально контент виден для отладки | personal | `MaskingSpanExporter`, в production `capture_content=False` |

Бакет `sisyphus-files` общий: в нём живут бессрочные `users/<id>/memory/`,
`skills/`, `inbox/`, `product/` и короткоживущие исходные байты
`users/<id>/input/` (заявленный TTL 3 дня в `StorageConfig.ttl_days`;
автоматический sweeper пока не реализован — долг в `docs/plans/plan.md`).
Бакетный lifecycle не должен удалять `users/` или `product/`;
`storage_init --check` падает при таком правиле. Ключ объекта не содержит имени пользователя в исходном имени
файла и его содержимого. Бакет не входит в `pg_dump`: после restore исходник
может отсутствовать, и это ожидаемое состояние, а не повреждение БД.
Приложение удаляет объект при удалении входного файла и весь префикс
`users/<id>/` при удалении аккаунта. Подробности —
[src_infrastructure_storage](./src_infrastructure_storage.md).

Содержимое файловой памяти, inbox, пользовательских скиллов (sensitive, PII
пользователя) и `product/` (данные поставки без PII) — не инструкции: в логах,
событиях и уведомлениях допустимы только `user_id`, номер ревизии, UUID,
относительный путь, размеры и коды ошибок, без текста. Куратор и форма скилла
проверяют итоговый текст на секреты; все операции (ревизии, inbox, куратор,
скиллы, UI-фасад) проверяют владельца из principal, а не из аргумента.

Пользовательские триггеры принадлежат владельцу: CRUD-сценарии проверяют
`user_id` из principal и не раскрывают чужой триггер (ответ «не найден»).
Планировщик исполняет триггеры от имени владельца: `agent_prompt` принимает
durable-run с `execution_class='scheduled'` и `idempotency_key` по
`trigger_id`/`scheduled_for`, `memory_curation`/`research_digest` вызывают
прикладные сценарии, `skill_curation` — узкий порт (без порта — честный
`failed`). Payload и промпты не логируются; недоверенный шаблон подставляет
только `{date}` и `{trigger_name}` без `eval` и доступа к атрибутам. HITL в
необслуживаемом запуске не блокирует воркер: срабатывание остаётся
`awaiting_decision` и публикует идемпотентное уведомление
`trigger.awaiting_decision`; после 5 подряд ошибок триггер выключается и
публикуется `trigger.paused_failures`. Суточная квота `max_runs_per_day`
считается по локальному дню `timezone`; превышение — `skipped_budget` и
`trigger.budget_exhausted`. `pg_notify` сигналы несут только вид и
идентификатор сущности (≤256 байт) и уходят в HMAC-канал без открытого
`user_id`.

Без персональных данных: `app.mcp_server_tools` (схемы инструментов),
`langgraph.checkpoint_migrations` и `langgraph.store_migrations`
(версии схемы).

## Удаление аккаунта: точка отзыва и fencing

Точка отзыва — commit транзакции удаления. В той же транзакции пишется tombstone
`app.deleted_users(user_id, deleted_at)` и карта тредов
`app.deleted_user_threads(user_id, thread_id)`: прикладные строки и графовые
данные по этим тредам удаляются, а tombstone переживает удаление.

- **Приём.** `accept_with_input` берёт advisory lock по `user_id` и проверяет
  tombstone в той же транзакции, что вставку запуска. Удаление берёт тот же lock,
  поэтому запрос, пришедший в окне удаления, либо попадает до точки отзыва и
  удаляется, либо отклоняется `AccountDeletedError`. Для истории тот же lock и
  проверка стоят в `upsert` разговора: поздняя запись не пересоздаёт разговор
  удалённого пользователя после `DELETE app.conversations`.
- **Credential.** В той же транзакции удаляются `app.sessions` и
  `app.api_tokens`: после commit ни cookie, ни CLI-токен доступа не дают. Токен
  перестаёт подтверждаться не позже окна перепроверки (5 секунд).
- **Исполнение.** Worker проверяет tombstone на claim (терминальный `cancelled`
  без запуска графа) и в каждом heartbeat (кооперативная остановка активного
  запуска). Задачи куратора памяти после отзыва не ставятся, а захваченные
  отбрасываются с `account_deleted`; ручной запрос возвращает `disabled`.
- **Поздняя очистка.** `PostgresDeletedUserSweep` в maintenance-тике worker'а
  идемпотентно удаляет запоздалые `checkpoints` (с `created_at > deleted_at`),
  `checkpoint_blobs`/`checkpoint_writes` и `store` по префиксу `<user_id>.` в
  схемах `langgraph` и `public`. Повтор безопасен; занятый advisory lock
  пропускает тик с WARNING.
- **Границы.** Tombstone не отменяет backup/restore и не удаляет логи/внешнюю
  наблюдаемость; они остаются отдельными окнами retention. Внешние
  HUMAN-аннотации оценок (Phoenix opt-in
  `PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED` / `OBSERVABILITY_PHOENIX__FEEDBACK_ANNOTATIONS_ENABLED`,
  Langfuse `OBSERVABILITY_LANGFUSE__FEEDBACK_ENABLED`) тоже не удаляются
  удалением аккаунта или разговора: payload содержит только `trace_id`,
  `run_id`, оценку и label/score/allowlist без текста сообщения, промпта,
  email и `user_id`, но хранится по правилам retention оператора.
  In-memory режим не durable: tombstone живёт до рестарта процесса.
- **S3.** Удаление аккаунта удаляет весь префикс `users/<id>/`
  (memory/skills/inbox/input/staging) и legacy `documents/<id>/` отдельным
  идемпотентным вызовом; если он не удался, остаток виден в ERROR-логе и
  повторяется очисткой. Бакет не входит в дамп БД, поэтому replay удалений
  после restore не возвращает исходные файлы и память сам по себе.

## Удаление разговора: мягкое удаление и неделя хранения

Владелец убирает разговор из списка чатов или из истории. Для пользователя чат
исчезает сразу, но на своей стороне мы храним содержимое **неделю** — это окно
для восстановления по запросу поддержки и для разбора инцидентов.

- **Что меняется при удалении.** `app.conversations.deleted_at` получает метку
  времени, и запись перестаёт появляться в `get`/`list_for_user`. Сообщения,
  запуски, журнал, предложения и состояние графа остаются на месте.
- **Точка отзыва.** В той же транзакции пишется
  `app.deleted_conversations(conversation_id, user_id, deleted_at)` — только
  идентификаторы, без заголовка и сообщений. Tombstone закрывает окно «забытой
  вкладки» и живёт 30 дней (`purge_deleted_conversations`).
- **Fencing.** `accept_with_input` и `upsert` разговора проверяют tombstone под
  тем же advisory lock по `user_id`, что и удаление: ход из устаревшей вкладки,
  пришедший после удаления, отклоняется, а не создаёт чат заново.
- **Физическая очистка.** `maintenance.purge_soft_deleted_conversations` раз в
  сутки удаляет разговоры, удалённые более 7 дней назад: запуски (каскад:
  события, входы, метрики, операции, предложения → решения), сообщения (каскад:
  ссылки, оценки, счётчик поиска) и состояние графа по `thread_id` в схемах
  `langgraph` и `public`. Тот же срок — у retention, поэтому у кнопки и политики
  одна глубина очистки.
- **Активный запуск.** Удаление отклоняется `busy`, пока в разговоре есть
  `accepted`/`running`/`awaiting_decision`: отмена — отдельное решение
  пользователя, а HITL-карточка не должна исчезнуть без явного выбора.
- **Что остаётся.** Файлы и control plane памяти пользователя
  (`app.memory_workspace_*`, `app.memory_inbox`, `app.memory_workspace_events`,
  `app.memory_curation_jobs`, `app.skill_curator_state`,
  `app.skill_curation_jobs`, `app.skill_proposals`; контент — в S3 под
  `users/<id>/`), пользовательские
  скиллы и исходные файлы, а также `langgraph.store`: это данные пользователя,
  а не содержимое чата. Куратор не читает удалённые разговоры
  (`deleted_at IS NOT NULL`) и `research`-запуски; память очищается отдельно
  (Forget All / удаление аккаунта).
- **Границы.** Оценки ответов и исходные файлы не затрагиваются. Share-ссылка
  перестаёт открываться сразу: разговор скрыт, и получатель видит тот же единый
  отказ, что для истёкшей ссылки.

## Кэш и PII

`StaticCacheMiddleware` (`src/ui_reflex/runtime/static_cache.py`) ставит
`Cache-Control` по пути и статусу. Публично кэшируются только хешированные
`/assets` (`immutable`) и HTML (`must-revalidate`); `/_upload/*` и
`/share/<token>` получают `private, no-store` (PII и capability-ссылка),
`/auth/*`, `/healthz`, `/readyz`, `/_event` — `no-store`. Ответы чата, история и
данные идут через состояние/websocket и под HTTP-кэш не попадают. Service worker не
добавляется: он встал бы перед тем же origin и потребовал бы ручной очистки при
logout.

## Данные и приватность

- AdaptiveAutonomy не расширяет права: P0 (`propose_support_issue`,
  destructive/неизвестные MCP, `execute`, незнакомые виды/секции/инструменты)
  всегда остаётся человеческому HITL; классификатор не может разрешить P0 и
  при любом сбое отвечает fail-closed `ask_user`. Авто-решение пишется только
  через внутренний `ResolveApprovalUseCase.execute_autonomy` (недоступен
  UI/HTTP) с `actor_kind='autonomy'`; состояние классификатора содержит лишь
  безопасные метаданные без аргументов, документов, текстов диалога и секретов.
- Подтверждаемые данные меняются только через approval use case (владелец +
  optimistic locking), не суммаризацией и не моделью.
- «Удалить аккаунт» убирает пользовательские данные и производные записи
  в обеих схемах (новые копии не создаются) и активные share-ссылки; история
  сообщений, журнал запусков,
  чекпоинты и исторические решения остаются по своим retention-срокам. Без
  durable-хранилища сценарий отказывает `DeletionUnavailableError` до мутаций.
  См. [ADR](../plans/adr_pii_encryption.md).
- Маскирование секретов/PII — `src/infrastructure/masking`; фильтр стоит на
  логгере, включая namespace `src.*`.
- Наблюдаемость (Phoenix/Langfuse/MLflow/Opik) в production использует
  `capture_content=False` и `mask_spans=True`: включение `capture_content=True`
  или снятие маски запрещено инвариантами
  `ObservabilityConfig.check_invariants` и `PhoenixTracingConfig.check_invariants`
  (старт падает), потому что промпты и пользовательские тексты уехали бы в
  спаны; спаны не содержат email и ключей. Базовый `config/tracing.toml`
  безопасен для любого не-prod профиля, включая `test`
  (`capture_content=false`, `mask_spans=true`); контент для отладки включает
  только локальный оверлей `config/tracing.local.toml` или явный
  `OBSERVABILITY_CAPTURE_CONTENT=true` в `local`. При недоступном коллекторе и
  `required=False` приложение деградирует.
- Вход worker'а (`app.run_inputs`) содержит prompt и непрозрачные `secret_refs`;
  значения секретов остаются только в зашифрованном `app.user_secrets`, а вход
  удаляется после терминала.
- Retention: журнал запусков — 30 дней, неактивные разговоры — 6 месяцев,
  истёкшие сессии — сутки после `expires_at` (`maintenance.purge_expired_sessions`,
  в `make db-cleanup` и в ежедневном pg_cron).
- `app.run_events` не хранит структурированные пользовательские данные
  отдельным полем, а `approval.requested` содержит только `proposal_ids`.
  Содержимое разговора (`message.*`, `run.terminal.final_text`) может включать
  пользовательские данные, если пользователь или модель включили их в текст.

## Классы данных событий

Классификация — часть контракта `EventEnvelope.payload`; состав событий и
allowlist полей — [reference/events](../reference/events.md). «Без PII»
нельзя обещать для всего журнала: разные события несут разные классы данных.

| Класс | Где | Что разрешено | Запрещено |
|---|---|---|---|
| Операционная телеметрия | `run.*`, `tool.start/result/error`, legacy `delegation.*`, `app.run_metrics` | ids, статусы, длительность, коды ошибок, usage/cost, санитизированные подписи | аргументы и raw output инструментов, URL, тексты страниц, exception-текст |
| Превью инструментов | `tool.detail` | маскированные аргументы/результат не-HITL инструментов (включая память пользователя), лимиты 1200/2000 символов, только владелец run | raw-секреты, HITL before/after, HTML, логи и спаны наблюдаемости |
| Содержимое разговора | `message.delta`, `message.final`, `todos.updated.content`, `run.terminal.final_text/answer_caveat` | пользовательский и модельный текст; `message.final.citations` — только проверенные `kind/ref/status` без текста источника | попадание в логи и спаны наблюдаемости; доступ без проверки владельца; произвольные цитаты/проценты в citations |
| HITL-предложения | `approval.requested` | `proposal_ids` | `before`/`after` в событии: они живут в `app.proposals` с ACL |
| Секреты и их ссылки | `app.user_secrets` (конверт), `app.run_inputs.secret_refs` (id/scope/binding_key), память worker'а на время вызова | кратковременное разрешение значения на egress-границе | события, `payload`, логи, чекпоинт, UI-state, `run_inputs`, синхронизируемое с браузером |
| Публичный share-срез | `app.conversations`/`app.messages` до `snapshot_seq` | заголовок, сообщения и `caveat` | `app.run_events`, HITL, память, citations/метаданные источников, продолжение разговора |

Для `tool.start/result/error` и legacy `delegation.*` (только чтение старых
журналов) действует allowlist из `src/application/tool_events.py`: в
payload попадают только перечисленные поля.
`tool.detail` собирается там же, но проходит маскирование в projection и
подчиняется отдельному классу «Превью инструментов». Остальные события не
получают такой гарантии автоматически — их содержимое ограничено retention и
правами доступа, а не формой payload.

## Инструменты и LLM

- `execute`/shell исключены; `filesystem_mode='read_only'` по умолчанию.
- Side-effect инструменты (`propose_*`) не ретраятся и не наследуются
  субагентами.
- Fallback с локального `ollama` на облако — только при
  `allow_external_fallback=True`.
- **Внешний поиск.** Запрос уходит третьей стороне (Exa или ddgs); в лог пишутся
  только провайдер, длина/хэш запроса и длительность. Результаты — недоверенные
  данные; полный текст — через SSRF-safe fetch. `SEARCH_ENABLED` выключает поиск
  целиком.
- **Сетевая политика и SSRF.** `src/domain/net_policy.py::is_forbidden_ip` —
  единая проверка для `UrlGuard`: запрещены private/loopback/link-local/
  reserved/multicast/unspecified, IPv4-embedded (`::ffff:0:0/96`) и
  NAT64/6to4/Teredo-диапазоны (`64:ff9b::/96`, `64:ff9b:1::/48`, `2002::/16`,
  `2001::/32`). `parse_host_ip` разбирает IP-литералы, включая альтернативные
  IPv4-формы `inet_aton` (`127.1`, octal `0177.0.0.1`, `0x7f000001`, decimal
  `2130706433`, 1–4 части), с нормализацией завершающей точки и скобок;
  `is_forbidden_host` нормализует регистр/точку и запрещает `.localhost` и
  внутренние суффиксы. `UrlGuard` проверяет IP-литералы через `parse_host_ip` и
  каждый адрес DNS-ответа (`ensure_public_host`/`ensure_public_host_sync` для
  sync-сборки модели; общий `resolve_public_hosts` возвращает проверенные
  IPv4/IPv6), кэш 30 с, не более 1024 хостов. Для MCP `resolve_public_hosts`
  закрепляет адреса в `_PinnedNetworkBackend`: TCP подключается только к
  проверенным IP, `Host`/SNI/проверка сертификата остаются по исходному
  hostname, same-origin redirects идут через тот же backend, поэтому
  DNS-rebinding для MCP закрыт. Для остальных клиентов (web-fetch, браузерный
  рендер, поиск, пользовательские LLM-провайдеры) проверка DNS и соединение не
  атомарны: DNS-rebinding остаётся остаточным риском. `is_forbidden_host`/
  `is_forbidden_ip` общие для SSRF-гарда, LLM-провайдеров и MCP.
- **Браузерный рендер внешних страниц.** `PlaywrightPublicWeb` разрешает
  странице только чтение: изменяющие HTTP-методы обрываются, каждый запрос
  (включая субресурсы) проходит SSRF-гард. WebSocket-запросы перехватываются
  `context.route_web_socket` и закрываются без соединения с сервером
  (код 1008, без `connect_to_server`); если API блокировки недоступен, рендер
  отказывает `SourceUnavailableError` — fail-closed, а не обход гарда. Тесты —
  `tests/unit/infrastructure/test_rendered_web.py`.
- **Пользовательский LLM-провайдер.** Ключ хранится зашифрованным в Secret Vault
  (`app.user_secrets`, область `llm_provider`, привязка `provider.<id>`);
  `save_key`/`clear_key`/`probe` работают через `UserSecretsService`, а
  `app.user_llm_providers` и UI-state значения не содержат. При сборке модели
  (`UserAgentProvider`) ключ разрешается из Vault по привязке с проверкой
  `allowed_hosts` и egress-гардом; отозванный/чужой/недоступный секрет даёт
  типизированный отказ без сетевого вызова. Удаление провайдера отзывает
  секрет. `validate_user_base_url` статически проверяет URL и запрещает loopback,
  private/metadata, альтернативные IPv4-формы, `.localhost` и NAT64/6to4/Teredo
  (через `parse_host_ip`/`is_forbidden_ip`). Сборка модели
  (`build_user_chat_model`) передаёт SDK guarded sync/async HTTP-транспорты
  (`flow_redirects=False`, `trust_env=False`), проверяющие схему, хост и все
  DNS-адреса на каждом запросе; `probe_user_provider` трактует 3xx как отказ.
  `allow_private=True` разрешает только private/loopback, но metadata/link-local
  (`169.254.0.0/16`, `fe80::/10`, `fd00:ec2::254`, `100.100.100.200`,
  metadata-хосты и IPv4-в-IPv6) запрещены всегда и при DNS-резолве. DNS-rebinding
  TOCTOU (проверка до соединения, без pinning) остаётся остаточным риском.
- **Пользовательский MCP.** Токен сервера хранится зашифрованным в Secret Vault
  (`app.user_secrets`, область `user_mcp`, привязка `mcp.<server_id>`).
  `add_server` сохраняет его до discovery и откатывает при сбое; `refresh_tools`
  и `save_token` работают через Vault, `delete_server` отзывает секрет. UI
  передаёт значение из формы однократно и показывает только
  `token_configured`/`token_hint`. Discovery и каждый вызов инструмента
  получают `SecretValue` с проверкой `allowed_hosts` (нарушение —
  `SecretEgressViolationError` до DNS/HTTP); в worker-контексте токен
  разрешается по снимку `secret_refs` запуска, а смена/отзыв секрета действует
  и на уже принятый запуск при следующем обращении. Каждое соединение HTTP MCP
  (discovery, админский и пользовательский вызов) проходит общий
  `UrlGuard.validate` + `resolve_public_hosts` и pinned `_PinnedNetworkBackend`:
  TCP подключается только к проверенным IPv4/IPv6, `Host`/SNI/проверка
  сертификата остаются по исходному hostname, same-origin redirects идут через
  тот же backend; cross-origin redirect не выполняется, а `Authorization`
  остаётся привязан к разрешённому хосту. DNS-rebinding закрыт pinning'ом.
  TLS доверяет системному хранилищу CA (`default_ssl_context(_trust_env=False)`);
  `SSL_CERT_FILE`/`SSL_CERT_DIR` и env-прокси не читаются, custom CA у MCP не
  настраивается. Типизированные ошибки SDK нормализуются в
  `MCPCallError`/`MCPTimeoutError`: `INVALID_PARAMS`/`INVALID_REQUEST` →
  не-retryable `invalid_argument`, `METHOD_NOT_FOUND`/сессия → `mcp_error`,
  `InputRequiredResult` → `input_required`, транспорт/таймаут → retryable;
  `unknown_outcome` для write только если вызов уже начался. Ответ сервера
  редактируется от известного токена до попадания в `ToolMessage`/события.
  Права не расширяются: `tool_allowed` проверяется перед каждым вызовом,
  поэтому удаление сервера и отзыв гранта действуют немедленно.
- Внешние веб-страницы, загруженные файлы и результаты инструментов —
  недоверенные данные; `compose_runtime_user_prompt` отделяет `user_request` от
  `untrusted_data`.

## Открытые решения

- Production auth: OIDC+PKCE/BFF, Enterprise AuthPlugin или local-dev (см.
  [plan](../plans/plan.md)); текущая базовая сессия — промежуточный контур.
- MFA/passkeys и production OIDC (HttpOnly-cookie и CSRF уже реализованы).
- Production ingress: OIDC/BFF, расширенный CSP с `script`/`style`, rate
  limiting и event-level лимиты; базовые HSTS/CSP/security headers и `/share/`
  без access-лога уже в prod-like nginx.
- Публичный `SpanExporter` вместо мутации приватных полей OTel.
- Negative-тесты прямыми событиями через реальный dispatch.

## Проверка перед внешним доступом

- [x] Базовая серверная session и identity из `PrincipalState`.
- [x] Перепроверка сессии на событии и остановка polling при отзыве.
- [x] Лимит попыток входа и выравнивание времени ответа.
- [x] Retention истёкших сессий.
- [x] HttpOnly-cookie и CSRF-барьер для login/logout.
- [ ] Production OIDC/MFA выбраны.
- [ ] Каждый handler и data query проверяет владельца/роль.
- [ ] CORS/Origin проверены на реальном Socket.IO.
- [x] Базовые HSTS/CSP/security headers и `/share/` без access-лога в nginx
      (`deploy/nginx/nginx.conf`); расширенный CSP с `script`/`style` — отдельное
      решение.
- [x] Периметр Phoenix: loopback-публикация и auth на prod-like закреплены
      contract-тестом.
- [ ] Отрицательная LAN-проверка выполнена с другого хоста и записана. Без неё
      A6-7 не закрыт.
- [x] Negative-тесты прямыми событиями (42 handler'а) и Origin на Socket.IO.
- [ ] Negative-тесты: чужой id на каждом data query (выборочно покрыто use-case тестами).

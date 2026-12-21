# ADR: PII at rest — слои шифрования и управление ключами

**Статус:** proposed (2026-11-12, сверка с кодом 2026-12-21). Шифрование
PII at rest не начато; документ фиксирует предложенное решение и границы
первого среза и ждёт owner decision (не удаляется до решения). Единственная
реализованная часть — runtime-гард primitive string channels checkpoint
(см. «Слой 2»).

**Связанные документы:** [security](../arch/security.md),
[deployment](../arch/deployment.md), [database catalog](../../db/catalog.toml),
[persistence](../arch/src_agent_core_persistence.md), [plan](plan.md).

## Контекст

В PostgreSQL лежат сообщения, память, HITL-предложения,
состояние LangGraph и журнал запусков. Класс данных — `sensitive` по
`db/catalog.toml`. Сейчас:

- TLS защищает трафик, роли `migrator`/runtime разделены, PII маскируется в
  логах и Phoenix;
- **шифрования at rest на уровне приложения нет**; защита ограничена правами
  ОС, правами роли БД и политикой бэкапов;
- `db_backup.sh` снимает custom-format dump, который содержит те же PII;
- удаление аккаунта удаляет строки и повторяет удаления после restore, но старые
  бэкапы и PITR остаются носителями PII до истечения retention.

Этого недостаточно для production с реальными пользовательскими данными: украденный volume, dump
или доступ на чтение к БД раскрывают содержимое. Нужен явный слой шифрования и
управления ключами.

## Threat model

### Активы

| Актив | Где лежит | Класс |
|---|---|---|
| Сообщения и заголовки разговоров | `app.messages.content`, `app.conversations.title` | sensitive |
| Вход запуска и события | `app.run_inputs.prompt/secrets`, `app.run_events.payload` | sensitive |
| HITL-предложения | `app.proposals.before_text/after_text/rationale`, `app.operations` | sensitive |
| Память | `app.memories.content/value` | sensitive |
| Состояние графа | `langgraph.checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `store` | sensitive |
| Бэкапы и PITR | `backups/*.dump`, WAL-архив, snapshot'ы | sensitive |
| Сессии, share-токены, tombstone | `app.sessions`, `app.conversation_shares`, `app.deleted_*` | personal |

### Нарушитель и сценарии

1. **Кража носителя/бэкапа.** Похищен disk, snapshot или dump; нужен offline-
   доступ к данным.
2. **Компрометация runtime-роли.** SQL-инъекция, украденный DSN или RCE
   приложения дают `SELECT` по `app.*`/`langgraph.*`, но не `DDL` и не ключи.
3. **Привилегированный оператор/облако.** Читает volume или snapshot, но не
   secret manager приложения.
4. **Восстановление старой копии.** Удалённые данные возвращаются из бэкапа;
   replay tombstone обязателен, но не убирает копию из чужого restore.
5. **Утечка через логи/трейсы.** Уже закрывается маскированием и
   `capture_content=False`; шифрование БД его не заменяет.

### Вне scope

- Компрометация LLM-провайдера и egress: расшифрованное содержимое всё равно
  уходит в модель; это отдельная политика раскрытия данных, а не свойство БД.
- Компрометация endpoint пользователя, malicious browser extension.
- RAM-dump процесса, где ключ уже расшифрован.
- Шифрование метаданных, необходимых для маршрутизации и retention
  (идентификаторы, статусы, timestamps, счётчики).

### Остаточные риски, которые нужно принять явно

- **LLM/egress.** Шифрование at rest не мешает отправке сообщений
  провайдеру. Нужны `allow_data_egress`, политика раскрытия и минимизация
  контекста; это не закрывается ключами.
- **Phoenix, логи, экспорты.** Они не входят в PostgreSQL-шифрование; PII
  закрывается маскированием, `capture_content=False` и отсутствием файла в
  экспорте. Компрометация коллектора остаётся отдельным риском.
- **Deletion ledger.** Хранит только `user_id`/`deleted_at`, содержимого нет;
  ledger не шифруется, но и не является носителем PII.
- **PITR/WAL.** Шифрование volume должно покрывать и WAL; иначе PITR-копия
  остаётся plaintext.
- **Компрометация KEK/KMS.** Даёт доступ ко всем DEK; нужны аудит, ротация,
  минимальные права и отдельный контур доступа.
- **Metadata correlation.** `user_id`, время и размеры остаются plaintext;
  шифрование не скрывает факт наличия данных и паттерны активности.

## Решение

Принять **слоистую схему**; ни один слой не считается достаточным сам по себе.

### Слой 0 — инфраструктура (обязателен до production)

- Шифрование volume/snapshot'ов и WAL на уровне ОС или managed PostgreSQL.
- Шифрование бэкапов: `pg_dump` пишется только в зашифрованный каталог/бакет;
  ключ бэкапа не совпадает с ключом БД.
- TLS в транзите, минимальные роли, запрет прямого доступа к БД из интернета.
- Секреты — в secret manager/env, не в TOML и не в образе.

Это закрывает сценарий 1 и частично 3, но не даёт защиты от чтения через
runtime-роль (сценарий 2).

### Слой 1 — application-level envelope encryption

Шифровать **содержимое**, а не идентификаторы и служебные поля:

- AES-256-GCM: 12-байтовый случайный nonce на запись (никогда не переиспользуется
  в рамках ключа), 16-байтовый tag.
- AAD связывает `v`, `kid`, таблицу, колонку, `user_id`, `row_id` и версию поля:
  подмена ciphertext между строками/пользователями должна ломать расшифровку.
  Каноническое кодирование — length-prefixed (`4` байта big-endian на длину,
  затем UTF-8) в фиксированном порядке, с префиксом `aad_v=1`: конкатенация
  через разделитель не допускается из-за коллизий границ.
- Хранение: `BYTEA`-конверт `{"v":1,"kid":"...","nonce":"...","ct":"..."}`;
  `kid` и `v` дублируются в отдельных колонках только если нужны для ротации и
  выборок. Не хранить одновременно plaintext и ciphertext после cutover.
- Ключевая иерархия: **KEK** — версия в KMS/secret manager на окружение;
  **DEK** — на пользователя. Целевой production-режим:
  - **A (true crypto-shredding, выбран для production):** DEK хранится в
    KMS/Vault по детерминированному alias `sisyphus/{env}/user/{user_id}`;
    в БД ключа нет. Удаление alias в KMS делает старые копии нечитаемыми после
    окна pending-deletion.
  - **B (fallback для local/self-hosted без KMS):** DEK обёрнут KEK и лежит в
    `app.user_data_keys(user_id, key_version, wrapped_dek, created_at,
    retired_at)`. Восстановленная копия содержит и wrapped DEK, поэтому
    crypto-shredding ограничен replay/retention, а не бэкапом.
  `app.user_data_keys` и её каталог/registry обязательны только при включённом
  режиме B; в режиме A вместо таблицы действует alias-конвенция и удаление в
  KMS.
- DEK кэшируется только на время запроса/транзакции; долгоживущий кэш
  не допускается. При удалении аккаунта и ротации key_ref/alias инвалидируется.
- Ротация:
  - режим A: новая версия ключа/alias на пользователя, lazy re-encryption,
    старый ключ удаляется после перешифрования и истечения retention бэкапов;
  - режим B: KEK-версия перевыпускает wrapped DEK, затем lazy re-encryption
    данных. Старые версии живут, пока есть не перешифрованные строки или не
    истёк retention бэкапов.
- Recovery/escrow — явное решение: без escrow потеря KEK означает потерю данных.
- Расшифровка — только в `src/infrastructure/security`; domain/application
  получают обычные DTO и не знают о ciphertext.

**Crypto-shredding.** Удаление wrapped DEK в текущей БД не делает старый dump
нечитаемым: при restore строка `app.user_data_keys` вернётся вместе с данными,
а KEK останется в KMS. Поэтому:

- режим B даёт только «удаление в живой БД + replay», а старые бэкапы остаются
  читаемыми до истечения retention;
- настоящий shredding требует режима A (ключ вне БД) либо уничтожения
  KEK-версии, покрывающей старые копии;
- KMS обычно удаляет ключ не мгновенно, а через pending-deletion window
  (7–30 дней). До его истечения старые копии ещё читаемы; это окно входит в
  остаточный риск и в критерии приёмки;
- в любом режиме tombstone и replay обязательны для метаданных и для
  восстановленной БД.

Первый срез — `app.messages.content` + `app.conversations.title` (заголовок тоже
sensitive). Затем: `app.run_inputs.prompt` и `secrets`,
`app.run_events.payload`, `app.proposals.before_text/after_text/rationale`,
`app.memories.content/value` — **после решения по
поиску памяти**.

`app.run_inputs.secrets` живут до claim, но попадают в бэкапы/PITR, поэтому
шифруются вместе с `prompt`.

Остаются plaintext: `user_id`, `conversation_id`, `run_id`, `status`,
`created_at`, `version`, `count`, хеши токенов, `checksum_sha256`, названия
моделей, agent id и `app.user_llm_providers.endpoint` (нужен для маршрутизации;
это personal, но не содержимое). Это нужно для FK, retention, выборок и
идемпотентности; доступ к ним ограничен ролями.

**Разрешение владельца и DEK.** Не у всех шифруемых таблиц есть `user_id`
напрямую. Владелец определяется до выбора DEK и включается в AAD:

| Таблица | Владелец / ключ |
|---|---|
| `app.messages`, `app.conversation_shares` | `app.conversations.user_id` по `conversation_id` |
| `app.run_inputs`, `app.run_events` | `app.runs.user_id` по `run_id` |
| `app.proposals`, `app.operations` | `user_id`, иначе `app.runs.user_id` |
| `app.memories` | `user_id` |
| `langgraph.checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `store` | `app.conversations.user_id` по `thread_id`; Store — legacy-очистка, write-path новых пользовательских данных отсутствует; при появлении namespace обязан начинаться с `user_id`, иначе Store исключается |

Если владелец не разрешается, запись/чтение шифрованного поля завершается
контролируемой ошибкой (**fail-closed**), а не записью под общим ключом.

### Канонический AAD

AAD — байтовая строка, одинаковая у записи и чтения:

`aad = 0x01 || lp(field_1) || ... || lp(field_n)`, где
`lp(x) = uint32_be(len(utf8(x))) || utf8(x)`. `0x01` — `aad_v`; версия конверта
`v` — отдельное поле и не заменяет `aad_v`.

App-level поля строго по порядку: `v`, `kid`, `table`, `column`, `user_id`,
`row_id`, `field_version`.

- `v` и `field_version` — канонические десятичные строки без ведущих нулей;
- `row_id` — одна строка: text PK как есть, UUID в lowercase с дефисами,
  composite PK — `len(part1):part1|len(part2):part2` (длины исключают
  коллизии границ);
- `user_id` — серверный principal, не значение из payload клиента.

Checkpoint:
`0x01 || lp('checkpoint') || lp(thread_id) || lp(checkpoint_ns) || lp(checkpoint_id) || lp(channel) || lp(serde_type)`.

Несовпадение AAD, неверный ключ или повреждённый ciphertext — fail-closed
`crypto_error`, без частичной расшифровки и без ciphertext/ключа в логе.

### Слой 2 — LangGraph checkpoints

Для `checkpoint_blobs`/`checkpoint_writes` использовать обёртку
`SerializerProtocol`: сериализовать `JsonPlusSerializer`, затем шифровать
`(type, bytes)` и сохранять с префиксом `enc:v1:<kid>:<nonce>:<ciphertext>`.
Чтение поддерживает legacy plaintext и encrypted, запись после cutover — только
encrypted. AAD включает `thread_id`, `checkpoint_ns`, `checkpoint_id`, канал и
тип сериализатора, закодированные length-prefixed (`aad_v=1`). `user_id` в
LangGraph-таблицах нет: DEK выбирается по владельцу треда из
`app.conversations`; при недоступном маппинге запись/чтение завершается
fail-closed, thread-scoped fallback не используется.

`langgraph.checkpoints.checkpoint` — JSONB с примитивными значениями каналов;
если в нём остаются пользовательские строки, их нельзя считать защищёнными.
Правило состояния: **никаких PII в primitive string channels**; текст живёт в
`messages`/`dict`/`list`, которые уходят в blobs. Первый шаг runtime-гарда уже
реализован: NUL/C0-контрол в primitive string channel даёт
`CheckpointStateError` до записи в PostgreSQL. Guard покрывает только значения
каналов; имена, `channel_versions` и `metadata` остаются framework-controlled. Полный allowlist каналов
`AgentSpec` и fail-closed для неизвестных каналов — часть шага checkpoint
encryption, потому что требует явного списка служебных ID/статусов;
`EphemeralValue`/`PrivateStateAttr`-каналы не персистятся и в allowlist не
входят. Контрактный тест схемы и ревью нового канала обязательны, но одного
соглашения недостаточно.

`langgraph.store.value` — legacy-путь: новые копии пользовательских данных туда
не пишутся. Шифровать
его нужно только если остаётся реальный write-path с пользовательскими данными;
перед реализацией это проверяется по коду.

## Рассмотренные альтернативы

| Вариант | Защита от кражи диска | Защита от чтения ролью | Влияние на запросы | Вердикт |
|---|---|---|---|---|
| Только disk/volume encryption | да | нет | нет | обязательный baseline, недостаточно |
| PostgreSQL TDE | да | частично | нет | в core PG нет; extension lock-in |
| Шифрование всей БД на клиенте | да | да | полностью ломает SQL | отклонено |
| Field-level envelope encryption | да | да | нет для plaintext-полей; шифрованные нельзя искать | принято |
| Tokenization идентификаторов | частично | частично | нужны обратные таблицы | не нужно сейчас |
| `pgcrypto` в БД | да | нет (ключ в SQL/сессии) | зависит | отклонено как основной слой |

## Последствия

**Плюсы**

- Украденный dump/volume без KEK бесполезен для защищённых полей.
- Режим A даёт crypto-shredding старых копий; режим B уменьшает окно только в
  живой БД.
- Слой совместим с текущими retention и replay: удаление строк не меняется.

**Минусы и ограничения**

- Шифрованные поля нельзя индексировать и искать обычным SQL. Для
  `app.memories` это ломает текущий `ILIKE`/FTS-поиск: нужен client-side scan,
  отдельный search-сервис или отказ от поиска. Без решения память не шифруется.
- Появляется key management: ротация, бэкап ключей, recovery, аудит доступа.
- Backfill больших таблиц требует batch-миграции и dual-read.
- Ошибка ключа/повреждение ciphertext должна давать fail-closed, а не тихую
  пустую строку.
- Производительность: замер p95 на чтение/запись обязателен; бюджет — не более
  +5 мс на строку для типового профиля.
- Шифрование не скрывает метаданные и паттерны активности.

## План внедрения

1. **ADR + выбор KMS и режима ключей** (A/B): согласовать провайдера, escrow и
   первый набор полей.
2. **Baseline:** включить шифрование volume/snapshot/WAL и бэкапов, проверить
   restore drill с зашифрованным dump.
3. **Ключи и каталог:** для режима B — миграция `app.user_data_keys`, запись в
   `db/catalog.toml`, путь удаления в `account_data_registry`, contract-тест
   `tests/contract/test_db_catalog.py`; для режима A — alias-конвенция KMS и
   удаление ключа при удалении аккаунта без новой таблицы.
4. **Вертикальный срез:** envelope helper, `app.messages.content` +
   `app.conversations.title`, dual-read/backfill, тесты tamper/wrong-key/rotation.
5. **Расширение:** run inputs/events, HITL; память — после решения по
   поиску; Store — после проверки write-path.
6. **Checkpoints:** обёртка serde, dual-read, DB-level тест NUL/primitive string
   channel, замер размера и latency; решение по `LANGGRAPH_STRICT_MSGPACK`.
7. **Crypto-shredding:** по выбранному режиму; drill с restore старой копии,
   проверка невозможности расшифровки или явная фиксация остаточного окна.

Rollback: dual-read позволяет вернуться к plaintext-записи, пока старые ключи
доступны; после cutover и удаления plaintext-колонок rollback — только restore
из проверенной копии.

## Критерии приёмки

- [ ] Для выбранных полей в БД и dump нет plaintext; чтение без ключа
      возвращает контролируемую ошибку, а не данные.
- [ ] Wrong key/tampered ciphertext/неизвестная версия/AAD mismatch — fail-closed
      с `error_type` без PII в логе.
- [ ] Dual-read и backfill не теряют строки; rollback возвращает старый формат.
- [ ] Retention, удаление аккаунта и replay работают на ciphertext; удаление
      key_ref/alias/wrapped DEK не оставляет живых ключей в БД.
- [ ] Для режима B `app.user_data_keys` зарегистрирована в `db/catalog.toml`,
      имеет путь удаления и contract-тест; для режима A alias удаляется в KMS.
- [ ] Владелец и DEK разрешаются для таблиц без `user_id`; при отсутствии
      маппинга — fail-closed, без общего ключа.
- [ ] Restore drill с зашифрованным dump проходит; остаточное окно старых
      бэкапов и KMS pending-deletion зафиксировано для выбранного режима.
- [ ] p95 overhead в бюджете; размер checkpoint не растёт неконтролируемо.
- [ ] Ключи не попадают в логи, события, checkpoint, Phoenix и артефакты.
- [ ] Для памяти есть решение по поиску; для checkpoints — DB-level тест
      primitive string channel.

## Открытые вопросы

1. **KMS:** облачный KMS, Vault или локальный key file для dev? Режим A для
   production уже выбран; остаётся провайдер, допустимость B для self-hosted,
   customer-managed key и escrow/recovery.
2. **Первый срез:** рекомендация — `app.messages.content` +
   `app.conversations.title`; остальные пользовательские данные — вторым. Подтвердить.
3. **Поиск памяти:** client-side scan, отдельный search-сервис или отказ от
   поиска по содержимому? От этого зависит, шифровать ли `app.memories`.
4. **Checkpoints:** шифровать blobs сразу или после сообщений и подтверждённых данных? Текущий
   объём checkpoint в dev невелик, production-объём не измерен.
5. **Crypto-shredding:** допустимо ли терять данные при потере ключа, или нужен
   escrow/recovery? Приемлемо ли остаточное окно retention бэкапов в режиме B?
6. **Compliance:** есть ли требование конкретного стандарта (GDPR/152-ФЗ) к
   срокам и способу уничтожения?

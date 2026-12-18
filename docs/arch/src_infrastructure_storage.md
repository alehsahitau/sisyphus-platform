# Хранилище объектов: S3-совместимый адаптер

> `S3ObjectStore` — опциональный инфраструктурный адаптер-задел под тяжёлые
> вложения. Продуктовой загрузки документов и извлечения текста в базе нет;
> прикладные данные и файлы справки живут в PostgreSQL и `docs/user/`.

## Назначение и границы

Порт `ObjectStorePort` объявлен в `src/domain/ports/contracts.py` и описывает
чтение, запись, удаление и очистку по префиксу (`put`/`get`/`delete`/
`delete_prefix`). `StorageBundle.object_store` равен `None`, пока выбран
`backend=postgres`; при `backend=s3` composition root собирает
`S3ObjectStore` (`src/infrastructure/storage/object_store_s3.py`).

Адаптер не участвует в пользовательских сценариях чата, исследований, целей
или справки. Единственный текущий потребитель очистки — удаление аккаунта:
`DeleteAccountUseCase` best-effort вызывает
`delete_prefix(f'documents/{user_id}/')`, если объектный адаптер подключён.

- **В бакете** — только объекты адаптера (тяжёлые вложения в будущем); ключи не
  содержат email, имени пользователя и исходного имени файла.
- **В PostgreSQL** — все прикладные данные, включая справку пользователя
  (`docs/user/` читается через `DocsCatalogPort`, не через S3).
- **Вне S3** — секреты, ключи, логи, спаны Phoenix, содержимое разговоров и
  пользовательские MCP-ключи.

## Параметры и режимы

Параметры читает `StorageConfig` (`src/infrastructure/config/storage.py`,
префикс `STORAGE_`); файла `config/storage.toml` нет. Значения приходят из
окружения стенда.

| `STORAGE_BACKEND` | Что делает composition root | Когда используется |
|---|---|---|
| `postgres` | `object_store = None`; объектный адаптер выключен | локальная разработка и тесты по умолчанию |
| `s3` | `object_store = S3ObjectStore(STORAGE_S3__*)` | prod-like и production-контур |

`StorageConfig.check_invariants()` требует `s3` в production и запрещает там
`STORAGE_ALLOW_DB_FALLBACK`; при `s3` обязательны `STORAGE_S3__ENDPOINT_URL`,
`STORAGE_S3__ACCESS_KEY`, `STORAGE_S3__SECRET_KEY`. Отдельного адаптера
объектов в PostgreSQL нет: `STORAGE_ALLOW_DB_FALLBACK` остаётся запасным
флагом dev-контура без реализации записи в БД.

Параметры S3: `STORAGE_S3__ENDPOINT_URL`, `STORAGE_S3__BUCKET` (дефолт
`sisyphus-files`), `STORAGE_S3__ACCESS_KEY`, `STORAGE_S3__SECRET_KEY`,
`STORAGE_S3__ADDRESSING_STYLE=path`, `STORAGE_S3__REGION`,
`STORAGE_S3__CA_PATH`. Ключи приходят только из окружения процесса; в
`config/*.toml` и git их нет.

## TTL и очистка

- **Lifecycle бакета** — `Expiration.Days = STORAGE_TTL_DAYS` (по умолчанию 3).
  Правило удаляет объекты, даже если приложение не успело их удалить.
- **`STORAGE_TTL_DAYS`** должен совпадать с lifecycle бакета: менять одно
  значение без другого нельзя.
- **Удаление аккаунта** вызывает `delete_prefix` best-effort; ошибка очистки
  не отменяет удаление данных аккаунта, а lifecycle ограничивает остаток.
- `scripts/ops/storage_init.py` идемпотентно создаёт бакет и выставляет
  lifecycle; `--check` только читает состояние. `--no-s3` у `make up`
  возвращает контур без объектного адаптера.

## Безопасность и TLS

- В dev порт `8333` опубликован только на `127.0.0.1`; в prod-like сервис
  `s3` не публикует порт и доступен только внутри docker-сети.
- Креды — из окружения стенда. В логах, ошибках и отчётах ключи не печатаются;
  CLI-скрипты санитизируют сообщения.
- Путь к объекту не содержит PII: только служебный префикс и идентификатор.
- **TLS — принятое ограничение, как у PostgreSQL.** Внутри dev/prod-like
  контура соединение идёт по `http://` в приватной docker-сети. Для production
  endpoint должен быть `https://` либо сеть должна быть доверенной; проверка
  сертификата — на стороне boto3 и инфраструктуры. Шифрование диска/volume и
  серверное шифрование бакета — ответственность установки, а не приложения.

## Резервное копирование и restore

- **Бакет не входит в `pg_dump`.** `db-backup` и restore drill восстанавливают
  только PostgreSQL; объекты S3 остаются вне дампа.
- После restore бакет не восстанавливается из дампа; для аварийного
  восстановления объектов нужна отдельная копия бакета (snapshot/versioning
  средствами хранилища) с той же политикой доступа.
- Replay удалений после restore относится к PostgreSQL. Объекты S3 удаляются
  приложением идемпотентно; остаток после сбоя ограничен lifecycle бакета.

## Проверки

```sh
docker compose -f docker-compose.yml --profile storage config >/dev/null
docker compose -f compose.prod-like.yml config >/dev/null
uv run python -m scripts.ops.storage_init --check
uv run python -m scripts.ops.storage_probe
```

Первые две команды проверяют только декларацию compose. Реальный старт
SeaweedFS, создание бакета и lifecycle проверяются на стенде: `storage_init`
печатает статусы `bucket`/`lifecycle`, `storage_probe` — `put`/`get`/`delete`.

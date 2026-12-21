---
name: platform-postgres-runtime
description: >-
  Изменение SQL, PostgreSQL repositories и транзакций Sisyphus Platform на
  psycopg. Используй для data access, атомарности, конкурентных записей и
  диагностики запросов. Для миграций и эксплуатации дополнительно загрузи
  platform-db-lifecycle.
metadata:
  version: "1.2.0"
  profile: "project-backend"
---

# PostgreSQL runtime

## Найди владельца данных

1. Прочитай `db/AGENTS.md` и относящийся к задаче persistence adapter.
2. Найди port, callers, схему таблиц, constraints и существующие тесты.
3. Определи principal, business key, idempotency key и владельца транзакции.
4. Отдели прикладные `app.*` данные от LangGraph persistence.
5. Используй существующий psycopg pool и принятый connection lifecycle.

Не добавляй SQLAlchemy, asyncpg runtime или второй пул ради локального
удобства без архитектурной необходимости.

## Опиши write contract

До правки перечисли:

- что читается и изменяется;
- какие записи должны фиксироваться вместе;
- как предотвращается потерянное обновление;
- что произойдёт при повторе команды;
- как проверяется пользователь и, при необходимости, worker attempt;
- что останется в БД при ошибке между двумя записями.

Транзакция принадлежит операции, а не случайному helper-методу.
Проверь, что участвующие записи действительно используют одну connection
и одну transaction boundary.

## Реализуй SQL

- Параметризуй значения. Динамические identifiers оформляй средствами
  драйвера, а не конкатенацией пользовательского ввода.
- Соблюдай принятые явные schema names и не меняй `search_path` локально
  без проверки влияния на LangGraph и runtime role.
- Согласуй `ON CONFLICT` с реальными unique constraints и predicates.
- Для конкурентного изменения выбери минимальный механизм:
  constraint, version predicate, row lock или существующий lock protocol.
- Проверь nullable cases, отсутствие строки и частичный результат.
- Не удерживай транзакцию на время LLM-вызова или внешнего HTTP-запроса
  без явно доказанной необходимости.

Для конкретных PostgreSQL-правил используй
[PostgreSQL rules](references/postgres.md); проектные правила `db/AGENTS.md`
выше этого reference.

## Докажи поведение

Для write добавь rollback-test и проверку состояния БД после отказа.
Для races используй независимые соединения и управляемую синхронизацию.
In-memory adapter не считается доказательством PostgreSQL-атомарности.

Для optimization сначала получи план на безопасном стенде.
Не запускай исполняющую диагностику изменяющего запроса на production
без отдельного разрешения.

## Результат

Укажи SQL contract, transaction owner, constraints/locks,
негативные сценарии и фактически выполненные DB-проверки.

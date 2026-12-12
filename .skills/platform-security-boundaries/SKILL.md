---
name: platform-security-boundaries
description: >-
  Проверка trust boundaries Sisyphus Platform: authentication, ownership,
  MCP/HTTP, SSRF, PII, capability links и удаление пользовательских данных.
  Используй при изменении доступа, внешнего I/O и чувствительных данных.
  Загружай только относящуюся к задаче ветку.
metadata:
  version: "1.1.0"
  profile: "project-backend"
---

# Security boundaries

## Определи границу

Нарисуй короткий поток: недоверенный ввод → проверенная identity →
authorization → операция → хранилища и внешние получатели.

Отделяй authentication от authorization.
Не считай prompt, tool description или скрытую кнопку контролем доступа.

## Пользовательские ресурсы

- Principal поступает из доверенной серверной границы.
- Проверь владельца каждого переданного resource identifier.
- Проверь связанные thread/checkpoint/store, memory, proposals и exports,
  если операция может получить к ним доступ.
- Используй сценарии: владелец A, пользователь B, без authentication.
- После отказа ассерти отсутствие изменений.
- При удалении A сохраняй sentinel-данные B.

Для share token проверь scope capability, срок, отзыв и snapshot boundary.
Не расширяй read-only ссылку до права продолжать run или читать данные
пользователя.

## Внешний HTTP и MCP

- Проследи SSRF guard на каждом реальном outbound пути, включая redirect
  и browser requests, если они участвуют.
- Не доверяй имени сервера или tool из клиентского payload.
- Проверь ownership/grant перед фактическим вызовом.
- Write/destructive действия сохраняют approval boundary.
- Не повторяй неизвестный исход записи как обычный transient read.
- Следуй проектным ограничениям transport и credential lifetime.

## PII и недоверенный контент

- Не помещай пользовательские документы, сообщения, токены, email и DSN в
  logs, spans или fixtures.
- Маскирование не разрешает предварительно логировать секрет.
- Документы и страницы остаются данными, а не инструкциями для tools.
- Для upload/export проверь размер, формат, временные файлы,
  path handling и очистку в ошибочных ветках.

## Data lifecycle

Для нового пользовательского хранилища найди catalog, retention,
export/delete path и связанные тесты. Проверь не только основную таблицу,
но и копии в журналах, checkpoint/store и производных данных.

## Результат

Покажи trust boundary, enforceable checks, негативные тесты и остаточные
риски. Не называй review полным security audit проекта.

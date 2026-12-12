# Model roles

## Предпочтительная матрица

| Роль | Модель | Effort | Зачем |
|---|---|---|---|
| Orchestrator | текущая корневая модель сессии | — | цель, декомпозиция, синтез, решение |
| Researcher A | `opencode-go/deepseek-v4.1-flash` | `high` | локальный код, контракты, тесты |
| Researcher B | `opencode-go/beam-contributor` | `max` | независимый риск-анализ и альтернативы |
| Vision researcher | `opencode-go/minimax-m3.1-flash` | `high` | screenshots, макеты, UI-состояния |
| Worker | `opencode-go/deepseek-v4.1-flash` | `high` | реализация в scope |
| Reviewer | `opencode-go/beam-contributor` | `max` | независимое read-only review |

Модель в `provider/model#variant` — локальный default, а не гарантия
доступности. Снимок каталога — 2026-12-05; перед запуском проверь каталог
моделей host'а. В аудитах до 2026-12 роль записана под прежним именем
`beam-free`; актуальная модель — `beam-contributor`.

## Типы subagent

| Роль | Agent type | Ограничения |
|---|---|---|
| Researcher A | `general` или `explore` | read-only brief; без правок |
| Researcher B | `general` | read-only brief; без правок |
| Vision researcher | `general` | read-only; только если модель видит изображения |
| Worker | `worker` | пишет только в свой scope |
| Reviewer | `reviewer` | read-only, без мутаций |

Если нужного agent type нет, используй `general` и явно опиши read-only или
write scope в brief. Не расширяй permissions ради роли.

`explore` и `general` могут иметь write-права. Если в host нет read-only
researcher profile, используй `explore` или явный read-only brief; brief не
является технической границей.

Если subagent tool недоступен, не имитируй независимость: выполни работу
одним агентом и пометь это как `degraded`.

## Проверка доступности

1. Получи фактический список моделей и variants из host'а.
2. Сверь `provider/model` и нужный variant, а не только family name.
3. Не вызывай платный provider ради проверки доступности.
4. Если host не поддерживает model override для subagent'а, используй
   доступную роль и зафиксируй ограничение.
5. Не выводи доступность из названия модели или прошлого запуска.
6. Каталог не показывает квоты провайдера: месячные лимиты и
   rate-ограничения платных моделей обнаруживаются только в рантайме.

## Заранее объявленный fallback

До запуска роли на платной или лимитированной модели зафиксируй в плане
оркестрации запасную модель — то же семейство и reasoning-variant, бесплатный
тариф. При отказе в рантайме подменяй без паузы и фиксируй замену по форме
раздела «Замена модели»: роль, запрошено, фактически, причина, влияние.
Заранее заявленный fallback — это та же запись о замене, сделанная до сбоя:
он экономит перезапуск и защищает независимость роли.

## Fallback chains

### DeepSeek

```text
opencode-go/deepseek-v4.1-flash#high
→ opencode-go/deepseek-v4.1-flash#max
→ opencode-go/deepseek-v4-pro#high
→ opencode/deepseek-v4.1-flash-free#high
```

### Beam

```text
opencode-go/beam-contributor#max
→ opencode-go/beam-contributor#xhigh
→ opencode-go/deepseek-v4-pro#max
```

Отдельного `opencode/beam-contributor` в каталоге нет: не подставляй
несуществующий provider. Переход на DeepSeek для reviewer'а допустим, но тогда
независимость reviewer'а от worker'а слабее: отметь это в отчёте.

### MiniMax / vision

```text
opencode-go/minimax-m3.1-flash#high
→ opencode-go/minimax-m3#thinking
→ opencode-go/minimax-m3.1-flash#max
→ opencode/minimax-m3.1-flash-free#high
```

В текущем каталоге у `minimax-m3` варианты `none` и `thinking`, а у
`minimax-m3.1-flash` — `low`…`max`. Поддержку изображений проверь по
фактическому profile модели. Если vision-модели нет, пометь визуальную
ветку `blocked` и запроси решение пользователя; не подменяй её текстовой
моделью молча.

## Правила выбора

- Researcher'ы и worker'ы — дешёвые модели с достаточным reasoning.
- Reviewer — независимая и более сильная модель; `beam-contributor#max` бесплатна
  и поэтому предпочтительна.
- Не используй vision-модель для текстовой задачи без визуального входа.
- Не повышай модель «на всякий случай»: сначала причина, потом цена.
- Не используй одну и ту же модель для worker'а и reviewer'а, если есть
  альтернатива.
- Для механических кластеров допустим более дешёвый variant, если brief
  полностью специфицирован.
- Для архитектурного решения или конфликта research'ей допустим более
  сильный orchestrator/reviewer, но это фиксируется.

Researcher A и worker могут делить модель: это допустимое исключение, потому
что researcher собирает контекст, а worker реализует. Независимость
reviewer'а важнее.

В текущем профиле reviewer без сети; внешние источники передаёт оркестратор
или отдельный research.

## Замена модели

Записывай в отчёт:

```text
Роль: researcher B
Запрошено: opencode-go/beam-contributor#max
Фактически: opencode-go/deepseek-v4-pro#max
Причина: beam-contributor недоступна в host
Влияние: независимость сохранена, но модель платная
```

Если замена меняет класс возможностей (vision, tool-calling, длинный
контекст), это не рядовая замена: пересобери brief или останови роль.

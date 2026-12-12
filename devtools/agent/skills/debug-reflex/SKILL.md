---
name: debug-reflex
description: Воспроизвести и починить UI-баг Reflex в Sisyphus через Playwright MCP — preflight, браузерная сессия на вымышленных данных, доказательства, regression-тест, UI-приёмка. Использовать для проблем workspace, чата, HITL-карточек и загрузки файлов.
metadata:
  version: "1.0.0"
  profile: "devtools"
---

# Debug Reflex UI

Браузерная поверхность одна: Playwright MCP работает на том же Chromium, base URL,
seed-данных и lock, что и e2e. Второй браузерный контур не подключаем.

## Порядок

1. Прочитай профильные `docs/arch/src_ui_reflex*.md`; для глубокой правки —
   `https://reflex.dev/docs/llms.txt` и нужные разделы (State/Events/Vars,
   Components/Styling, API Routes).
2. `sisyphus_doctor` и `sisyphus_ui_status`: порт 8913 свободен, нет второй
   MCP-сессии. `blocked` значит, что идёт чужая сессия или worker исполняет
   запуск — чужой процесс не убивать.
3. Подними UI и worker: `make.exe reflex-run` (порт 8913) и `make.exe worker`;
   данные — только `make.exe seed-dev-cv` и вымышленные пользователи.
4. MCP-инструменты Playwright: `browser_navigate` на `http://localhost:8913`,
   `browser_snapshot` для дерева доступности, `browser_click`/`browser_fill_form`
   по `ref`, `browser_console_messages` для ошибок, `browser_take_screenshot`.
   Обёртка сессии сама берёт lock и пишет артефакты в `logs/devtools/playwright/`.
5. Зафиксируй шаги и доказательства: селектор/ref, событие, статус run,
   скриншот или текст ошибки. Без доказательства гипотеза остаётся гипотезой.
6. Regression-тест: `tests/unit` для state/projection, `tests/e2e` для сценария.
   Сценарий из MCP-сессии переносится в Python Playwright, а не остаётся
   «ручным».
7. Закрой браузерную сессию (`browser_close`), затем `sisyphus_check` со
   `scope=ui` (или `make agent-check` для быстрого контура).
8. Независимое ревью диффа саб-агентом до финального ответа.

## Границы

- MCP и `make test-ui` не запускаются одновременно: общий порт 8913 и очистка
  e2e-пользователя. E2E при занятом порте пропускается.
- Не меняй пользовательские тексты и стили ради «чистоты» — это продукт.
- `rx.State` — только JSON-примитивы; агенты и пулы живут в процессе.
- Не добавляй второй E2E-раннер и не оборачивай Playwright в собственный сервер.

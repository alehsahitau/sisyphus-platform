"""Каталог критичности инструментов для политики деградации.

Разметка живёт в `TOOL_CRITICALITY` и не должна теряться при расширении набора:

    * `required` — без инструмента цель недостижима. Сбой = soft-fail:
      частичный результат, названный блокер, статус `partial`/`degraded`.
    * `optional` — обогащение (внешние источники, память).
      Сбой не отменяет задачу: продолжаем доступными средствами и указываем
      ограничение в итоге; run может остаться `completed` с caveat.
    * `side-effect` — запись/мутация. Только HITL + идемпотентность; при
      `unknown_outcome` — reconciliation, не retry.

Поля `impact`, `alternatives`, `status` в envelope **опциональны**. `None`
означает «impact неизвестен / инструмент малозначимый» и НЕ является ошибкой:
harness продолжает работу. Явный `impact='high'` у `unavailable` — сигнал
модели, что без этого инструмента цель, скорее всего, не достигнута.
"""

from __future__ import annotations

from typing import Literal

#: Класс критичности инструмента для политики деградации.
type ToolCriticality = Literal['required', 'optional', 'side-effect']

#: Разметка критичности: новый инструмент обязан быть добавлен сюда.
#: Правило и поведение при сбое — в docstring модуля.
TOOL_CRITICALITY: dict[str, ToolCriticality] = {
    # Память: поиск по активным файлам — чтение, inbox-заметка — side effect.
    'search_memory': 'optional',
    'propose_memory_note': 'side-effect',
    # Внешние источники — обогащение, их сбой не отменяет задачу.
    'search_public_web': 'optional',
    'fetch_public_document': 'optional',
    # Поиск по заголовкам диалогов — read-only подсказка, не обязателен для ответа.
    'session_search': 'optional',
    # Справка и диагностика обязательны для цели поддержки; обращение — write.
    'search_product_docs': 'required',
    'get_run_diagnostics': 'required',
    # Sandbox-аналитики: чтение — optional, артефакты в /workspace — side-effect.
    'inspect_dataset': 'optional',
    'query_dataset': 'optional',
    'render_chart': 'side-effect',
    'export_table': 'side-effect',
    'run_playwright': 'optional',
    'extract_document_text': 'optional',
    'search_document': 'optional',
    # Generic web benchmark-сборки — read-only.
    'web_search': 'optional',
    'fetch_page': 'optional',
    # Обращение поддержки создаёт внешнюю запись только после HITL.
    'propose_support_issue': 'side-effect',
}


def side_effect_tool_names() -> frozenset[str]:
    """Вернуть имена инструментов побочного действия для политик рантайма.

    `agent_core` не знает продуктовых имён, поэтому набор передаётся из
    composition root. `execute` добавляется отдельно: это встроенный shell-
    инструмент, а не продуктовый, но повтор/неизвестный исход требуют той же
    осторожности.
    """
    return frozenset(name for name, kind in TOOL_CRITICALITY.items() if kind == 'side-effect') | {'execute'}


#: Side-effect инструменты без HITL: закрытый список с причиной исключения.
#: Новый side-effect обязан попасть в `interrupt_on` спеки или сюда.
HITL_EXEMPT_SIDE_EFFECTS: dict[str, str] = {
    'propose_memory_note': 'inbox-заметка памяти, не меняет активную память до решения пользователя',
    'propose_support_issue': 'HITL добавляется только при включённом publisher',
    'render_chart': 'пишет график только в sandbox /workspace, не канонические данные',
    'export_table': 'пишет артефакт только в sandbox /workspace, не канонические данные',
    'execute': 'встроенный shell в изолированном sandbox: вне продуктовых bundle, у sandbox-воркеров без HITL',
}

__all__ = [
    'HITL_EXEMPT_SIDE_EFFECTS',
    'TOOL_CRITICALITY',
    'ToolCriticality',
    'side_effect_tool_names',
]

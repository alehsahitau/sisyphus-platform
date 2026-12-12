"""Идентификаторы поддержки, общие для UI и composition root.

`agent_core` не импортирует application, поэтому спека держит то же имя
литералом; совпадение проверяет contract-тест.
"""

__all__ = ['SUPPORT_AGENT_ID']

SUPPORT_AGENT_ID = 'support_assistant'

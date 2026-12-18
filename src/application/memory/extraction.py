"""Детерминированный extractor памяти из реплики пользователя.

Это baseline v1: только явные формулировки («запомни …») и известные слоты.
LLM-адаптер живёт в `src.infrastructure.llm.memory_extraction` и реализует
`MemoryExtractorPort`, поэтому pipeline не зависит от реализации извлечения.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

__all__ = [
    'DeterministicMemoryExtractor',
    'ExtractedMemory',
    'MemoryExtractorPort',
]

_WHITESPACE = re.compile(r'\s+')


@dataclass(frozen=True, slots=True)
class ExtractedMemory:
    """Типизированный кандидат из сегмента пользователя."""

    slot_key: str
    value: Any
    content: str


@runtime_checkable
class MemoryExtractorPort(Protocol):
    """Асинхронный extractor: детерминированный baseline или LLM-адаптер."""

    async def aextract(self, user_text: str) -> tuple[ExtractedMemory, ...]:
        """Вернуть кандидатов из реплики пользователя."""
        ...


class DeterministicMemoryExtractor:
    """Извлекать semantic-кандидатов из явных просьб «запомни …»."""

    def extract(self, user_text: str) -> tuple[ExtractedMemory, ...]:
        """Вернуть кандидатов; пустой кортеж, если явной просьбы нет."""
        normalized = _WHITESPACE.sub(' ', user_text).strip()
        lowered = normalized.casefold()
        if 'запомни' not in lowered and 'remember' not in lowered:
            return ()
        candidates: list[ExtractedMemory] = []
        candidate = self._language(lowered)
        if candidate:
            candidates.append(candidate)
        candidate = self._detail(lowered)
        if candidate:
            candidates.append(candidate)
        return tuple(candidates)

    async def aextract(self, user_text: str) -> tuple[ExtractedMemory, ...]:
        """Асинхронная обёртка над детерминированным `extract`."""
        return self.extract(user_text)

    @staticmethod
    def _language(lowered: str) -> ExtractedMemory | None:
        """Язык общения: русский/английский."""
        if not any(word in lowered for word in ('язык', 'language')):
            return None
        if any(word in lowered for word in ('англ', 'english')):
            return ExtractedMemory('communication.language', 'en', 'communication.language: en')
        if any(word in lowered for word in ('рус', 'russian')):
            return ExtractedMemory('communication.language', 'ru', 'communication.language: ru')
        return None

    @staticmethod
    def _detail(lowered: str) -> ExtractedMemory | None:
        """Подробность ответов."""
        if not any(word in lowered for word in ('подроб', 'detail', 'кратк', 'short')):
            return None
        if any(word in lowered for word in ('кратк', 'short')):
            value = 'short'
        elif any(word in lowered for word in ('подроб', 'detailed')):
            value = 'detailed'
        else:
            return None
        return ExtractedMemory('communication.detail_level', value, f'communication.detail_level: {value}')

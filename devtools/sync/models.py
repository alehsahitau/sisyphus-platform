"""Общие модели данных devtools.sync."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['Finding']


@dataclass(frozen=True, slots=True)
class Finding:
    """Одна находка проверки синка."""

    rule: str
    path: str
    message: str
    line: int | None = None
    severity: str = 'error'

    @property
    def is_error(self) -> bool:
        """Является ли находка блокирующей для --check."""
        return self.severity == 'error'

    def as_dict(self) -> dict[str, object]:
        """Преобразовать в JSON-совместимый словарь."""
        return {
            'rule': self.rule,
            'path': self.path,
            'line': self.line,
            'message': self.message,
            'severity': self.severity,
        }

    def render(self) -> str:
        """Строка для человекочитаемого отчёта."""
        location = f'{self.path}:{self.line}' if self.line is not None else self.path
        return f'{location}: [{self.severity}:{self.rule}] {self.message}'

"""Тень 1:1: нужна как корень пакета, чтобы подхватить `core/cond.pyi` с
исправленными overloads (upstream пишет ковариантные TypeVar в позиции
параметра, mypy их отбрасывает). Снять вместе с cond.pyi при релизе с фиксом."""

from . import base, core, datadisplay, el

__all__ = ["base", "core", "datadisplay", "el"]

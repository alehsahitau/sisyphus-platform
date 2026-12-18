"""Тень: upstream cond.py объявляет ковариантные TypeVar в позициях параметров,
mypy такие overloads отбрасывает. Ковариантность снята; контракт = runtime cond().
Снять при релизе reflex-components-core с исправленными overloads."""
from typing import Any, LiteralString, TypeVar, overload

from reflex_base.components.component import Component
from reflex_base.vars import Var

class Cond(Component): ...


T = TypeVar("T")
U = TypeVar("U")
LITERAL_STRING_S = TypeVar("LITERAL_STRING_S", bound=LiteralString)


@overload
def cond(condition: Any, c1: Component, c2: Any, /) -> Component: ...


@overload
def cond(condition: Any, c1: Component, /) -> Component: ...


@overload
def cond(condition: Any, c1: Any, c2: Component, /) -> Component: ...


@overload
def cond(condition: Any, c1: LITERAL_STRING_S, c2: LITERAL_STRING_S, /) -> Var[LITERAL_STRING_S]: ...


@overload
def cond(condition: Any, c1: LITERAL_STRING_S, c2: Var[U], /) -> Var[LITERAL_STRING_S | U]: ...


@overload
def cond(condition: Any, c1: Var[T], c2: LITERAL_STRING_S, /) -> Var[T | LITERAL_STRING_S]: ...


@overload
def cond(condition: Any, c1: Var[T], c2: Var[U], /) -> Var[T | U]: ...


@overload
def cond(condition: Any, c1: T, c2: Var[U], /) -> Var[T | U]: ...


@overload
def cond(condition: Any, c1: Var[T], c2: U, /) -> Var[T | U]: ...


@overload
def cond(condition: Any, c1: T, c2: U, /) -> Var[T | U]: ...


@overload
def color_mode_cond(light: Component, dark: Component | None = None) -> Component: ...


@overload
def color_mode_cond(light: Any, dark: Any = None) -> Var[Any]: ...

"""Доменная модель памяти пользователя (Memory v1).

Слой не зависит от фреймворков и БД. Здесь живут:
    * оси классификации (`kind`, `origin_type`, `assertion_mode`, ...);
    * `SlotRegistry` — какие слоты можно запоминать и как их менять;
    * `MemoryRecord` — ревизия утверждения с инвариантами.

Authoritative-источник по домену: подтверждённые semantic-записи — цели и
ограничения пользователя; «что обсуждали» — episodic summary.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

__all__ = [
    'DEFAULT_SLOT_REGISTRY',
    'AssertionMode',
    'ConfirmationState',
    'MemoryKind',
    'MemoryOrigin',
    'MemoryRecord',
    'MemoryStatus',
    'ScopeType',
    'SlotRegistry',
    'SlotSpec',
    'UpdateMode',
    'render_slot_content',
]


class MemoryKind(StrEnum):
    """Тип знания: предпочтение, эпизод или правило процесса."""

    SEMANTIC = 'semantic'
    EPISODIC = 'episodic'
    PROCEDURAL = 'procedural'


class MemoryOrigin(StrEnum):
    """Откуда пришло утверждение (источник, а не подтверждение)."""

    USER_MESSAGE = 'user_message'
    USER_UI = 'user_ui'
    DOMAIN_EVENT = 'domain_event'


class AssertionMode(StrEnum):
    """Как утверждение получено: явно, выводом, производно от события."""

    EXPLICIT = 'explicit'
    INFERRED = 'inferred'
    DERIVED = 'derived'


class ConfirmationState(StrEnum):
    """Подтверждено ли утверждение пользователем."""

    UNREVIEWED = 'unreviewed'
    CONFIRMED = 'confirmed'


class MemoryStatus(StrEnum):
    """Lifecycle записи."""

    CANDIDATE = 'candidate'
    ACTIVE = 'active'
    SUPERSEDED = 'superseded'
    REJECTED = 'rejected'
    REVOKED = 'revoked'
    EXPIRED = 'expired'


class ScopeType(StrEnum):
    """Область действия записи."""

    GLOBAL = 'global'
    PROJECT = 'project'
    TASK = 'task'


type UpdateMode = Literal['replace', 'set_add_remove', 'append']


@dataclass(frozen=True, slots=True)
class SlotSpec:
    """Описание слота памяти.

    Attributes:
        key: Стабильный ключ слота.
        description: Человекочитаемое назначение.
        value_schema: Простая JSON-схема значения (для валидации/подсказки).
        allowed_scopes: Допустимые области действия.
        update_mode: `replace` (скаляр), `set_add_remove` (множество), `append` (список).
        pinnable: Можно ли доставлять в pinned-проекцию.
        confirmation_required: Требуется ли подтверждение пользователя.
        sensitivity: Уровень чувствительности (`low`/`medium`/`high`).
        review_after_days: Через сколько дней просить подтвердить актуальность.
    """

    key: str
    description: str
    value_schema: dict[str, Any]
    allowed_scopes: tuple[ScopeType, ...] = (ScopeType.GLOBAL, ScopeType.PROJECT, ScopeType.TASK)
    update_mode: UpdateMode = 'replace'
    pinnable: bool = True
    confirmation_required: bool = True
    sensitivity: Literal['low', 'medium', 'high'] = 'low'
    review_after_days: int | None = 180


#: Стартовый набор слотов (расширяется только явным решением).
DEFAULT_SLOT_REGISTRY: dict[str, SlotSpec] = {
    'communication.language': SlotSpec(
        key='communication.language',
        description='Предпочитаемый язык общения.',
        value_schema={'type': 'string', 'enum': ['ru', 'en']},
        update_mode='replace',
    ),
    'communication.detail_level': SlotSpec(
        key='communication.detail_level',
        description='Желаемая подробность ответов.',
        value_schema={'type': 'string', 'enum': ['short', 'normal', 'detailed']},
        update_mode='replace',
    ),
    'task.constraints': SlotSpec(
        key='task.constraints',
        description='Явные ограничения текущей работы пользователя: границы, форматы, запреты.',
        value_schema={'type': 'array', 'items': {'type': 'string'}},
        update_mode='set_add_remove',
    ),
    'task.output_format': SlotSpec(
        key='task.output_format',
        description='Предпочитаемый формат результата (конспект, таблица, план, код).',
        value_schema={'type': 'string'},
        update_mode='replace',
    ),
}


class SlotRegistry:
    """Реестр слотов и проверка значений по `update_mode`."""

    def __init__(self, slots: Mapping[str, SlotSpec] | None = None) -> None:
        """Собрать реестр (по умолчанию — `DEFAULT_SLOT_REGISTRY`)."""
        self._slots = dict(slots or DEFAULT_SLOT_REGISTRY)

    def get(self, key: str) -> SlotSpec | None:
        """Вернуть слот по ключу."""
        return self._slots.get(key)

    def require(self, key: str) -> SlotSpec:
        """Вернуть слот или поднять `KeyError` (неизвестный слот запрещён)."""
        spec = self.get(key)
        if spec is None:
            raise KeyError(f'Слот памяти {key!r} не зарегистрирован')
        return spec

    def keys(self) -> tuple[str, ...]:
        """Вернуть все ключи (детерминированный порядок)."""
        return tuple(self._slots)

    @staticmethod
    def parse_input(spec: SlotSpec, raw: str) -> Any:
        """Разобрать пользовательскую строку в значение слота.

        Тип значения определяет схема слота, а не UI: список — через запятую,
        остальное — как есть. Пустая строка остаётся строкой и отклоняется
        валидацией `apply_update`.

        Args:
            spec: Описание слота.
            raw: Текст из формы.

        Returns:
            Список строк для `array`-слота, иначе исходная строка.
        """
        text = raw.strip()
        if spec.value_schema.get('type') == 'array':
            return [item.strip() for item in text.split(',') if item.strip()]
        return text

    def apply_update(self, spec: SlotSpec, current: Any, incoming: Any) -> Any:
        """Применить операцию слота к текущему значению.

        `replace` — новое значение; `set_add_remove` — объединение множеств;
        `append` — добавление в конец. Для set слот `incoming` может быть
        списком или `{'add': [...], 'remove': [...]}`.
        """
        if spec.update_mode == 'replace':
            return self._validate_scalar(spec, incoming)
        current_list = self._as_list(current)
        if spec.update_mode == 'append':
            return [*current_list, *self._as_list(incoming)]
        if isinstance(incoming, Mapping):
            add = self._as_list(incoming.get('add'))
            remove = {item.casefold() for item in self._as_list(incoming.get('remove'))}
            merged = [item for item in current_list if item.casefold() not in remove]
            for item in add:
                if item.casefold() not in {existing.casefold() for existing in merged}:
                    merged.append(item)
            return merged
        merged = list(current_list)
        for item in self._as_list(incoming):
            if item.casefold() not in {existing.casefold() for existing in merged}:
                merged.append(item)
        return merged

    @staticmethod
    def _validate_scalar(spec: SlotSpec, value: Any) -> str:
        """Проверить скалярное значение по простой схеме."""
        if not isinstance(value, str):
            raise ValueError(f'Слот {spec.key!r} ожидает непустую строку')
        text = str(value).strip()
        if not text:
            raise ValueError(f'Слот {spec.key!r} ожидает непустую строку')
        allowed = spec.value_schema.get('enum')
        if isinstance(allowed, list) and value not in allowed:
            raise ValueError(f'Слот {spec.key!r}: допустимые значения {allowed}')
        return text

    @staticmethod
    def _as_list(value: Any) -> list[str]:
        """Привести значение к списку непустых строк."""
        if value is None:
            return []
        if isinstance(value, str):
            return [value.strip()] if value.strip() else []
        if isinstance(value, (list, tuple)):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError('Ожидался список строк')


def render_slot_content(slot_key: str, value: Any) -> str:
    """Детерминированно отрендерить значение слота в человекочитаемый текст."""
    if isinstance(value, list):
        return f'{slot_key}: ' + ', '.join(str(item) for item in value)
    return f'{slot_key}: {value}'


@dataclass(frozen=True, slots=True)
class MemoryRecord:
    """Ревизия утверждения памяти.

    Attributes соответствуют `app.memories`; `content` — человекочитаемое
    представление, `value` — типизированное значение semantic-слота.
    """

    memory_id: UUID
    logical_id: UUID
    revision: int
    user_id: str
    kind: MemoryKind
    content: str
    scope_type: ScopeType
    origin_type: MemoryOrigin
    assertion_mode: AssertionMode
    confirmation_state: ConfirmationState
    status: MemoryStatus
    policy_version: str
    memory_epoch: int
    observed_at: datetime
    slot_key: str | None = None
    value: Any = None
    scope_id: str | None = None
    source_refs: tuple[dict[str, Any], ...] = ()
    supersedes_id: UUID | None = None
    is_pinned: bool = False
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    review_after: datetime | None = None
    expires_at: datetime | None = None
    run_id: str | None = None
    source_segment_id: str | None = None
    extractor_version: str | None = None
    schema_version: int = 1
    created_at: datetime | None = None
    deleted_at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Проверить инварианты, которые нельзя оставить только в БД."""
        if self.revision <= 0:
            raise ValueError('revision должен быть > 0')
        if not self.content.strip():
            raise ValueError('content не может быть пустым')
        if self.kind is MemoryKind.SEMANTIC and not self.slot_key:
            raise ValueError('semantic-запись обязана иметь slot_key')
        if self.is_pinned and not (
            self.kind is MemoryKind.SEMANTIC
            and self.status is MemoryStatus.ACTIVE
            and self.confirmation_state is ConfirmationState.CONFIRMED
        ):
            raise ValueError('pinned допустим только для confirmed active semantic')
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError('valid_to не может быть раньше valid_from')
        if self.scope_type is ScopeType.GLOBAL and self.scope_id:
            raise ValueError('global scope не должен иметь scope_id')
        if self.scope_type is not ScopeType.GLOBAL and not self.scope_id:
            raise ValueError('project/task scope требует scope_id')
        if self.status is MemoryStatus.ACTIVE and self.kind is MemoryKind.EPISODIC and self.expires_at is None:
            raise ValueError('active episodic требует expires_at')
        if self.status is MemoryStatus.CANDIDATE and self.expires_at is None:
            raise ValueError('candidate требует expires_at')

    @property
    def is_current(self) -> bool:
        """Может ли запись быть текущим значением (без учёта времени/scope)."""
        return self.status is MemoryStatus.ACTIVE and self.deleted_at is None

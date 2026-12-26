"""DTO адаптивной автономии: настройки, запрос/решение гейта и сводка паузы."""

from __future__ import annotations

from dataclasses import dataclass, field

from src.domain.autonomy import AUTONOMY_MODES, AutonomyMode, AutonomyOutcome, AutonomyPriority

__all__ = [
    'AutonomyDecision',
    'AutonomyDecisionRequest',
    'AutonomyHitlSummary',
    'AutonomySettingsView',
    'SetAutonomyModeCommand',
]


@dataclass(frozen=True, slots=True)
class AutonomySettingsView:
    """Режим автономии пользователя и честный признак доступности фичи.

    Attributes:
        mode: Сохранённый режим (`manual`, если пользователь ещё не выбирал).
        feature_enabled: Включена ли фича флагами и собранным decision-model guard.
            При `False` гейт не вызывает классификатор и не разрешает авто-резолв.
        available_modes: Все поддерживаемые режимы в порядке показа.
    """

    mode: AutonomyMode = AutonomyMode.MANUAL
    feature_enabled: bool = False
    available_modes: tuple[AutonomyMode, ...] = AUTONOMY_MODES


@dataclass(frozen=True, slots=True)
class SetAutonomyModeCommand:
    """Команда смены режима; `user_id` приходит только из проверенного principal."""

    user_id: str
    mode: AutonomyMode | str = AutonomyMode.MANUAL


@dataclass(frozen=True, slots=True)
class AutonomyDecisionRequest:
    """Безопасные метаданные предложения для гейта автономии.

    Сырые аргументы инструмента, пользовательские документы, тексты диалога и
    секреты сюда не входят: только вид, секция, имя инструмента, риск-класс,
    краткое основание и уже вычисленный детерминированной политикой приоритет.

    Attributes:
        run_id: Запуск (бюджет и корреляция вызова классификатора).
        user_id: Владелец запуска.
        proposal_id: Предложение HITL.
        mode: Режим пользователя (`manual` разрешается отдельно и не доходит сюда).
        proposal_kind: Вид предложения (`mcp_tool`, `support_issue`, ...).
        section: Секция предложения.
        tool_name: Имя MCP-инструмента (`mcp__...`) или пусто.
        risk: Риск-класс действия (`read`/`write`/`destructive`).
        priority: Приоритет политики; `p0` жёстко остаётся у пользователя.
        rationale: Краткое основание без контента; гейт обрезает до 500 символов.
    """

    run_id: str
    user_id: str
    proposal_id: str
    mode: AutonomyMode = AutonomyMode.MANUAL
    proposal_kind: str = ''
    section: str = ''
    tool_name: str = ''
    risk: str = ''
    priority: AutonomyPriority = AutonomyPriority.P0
    rationale: str = ''


@dataclass(frozen=True, slots=True)
class AutonomyDecision:
    """Исход проверки автономии без побочных эффектов.

    Attributes:
        outcome: `ask_user` (карточка остаётся человеку) или `silent_execute`.
        priority: Приоритет действия, перепроверенный гейтом.
        reason: Машинная причина исхода без пользовательского текста.
        risk_score: `1 - вероятность` безопасного ответа классификатора.
        backend: Имя backend классификатора при успешном вызове.
        error_type: Тип сбоя без payload, если исход связан с ошибкой.
    """

    outcome: AutonomyOutcome
    priority: AutonomyPriority
    reason: str
    risk_score: float | None = None
    backend: str = ''
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class AutonomyHitlSummary:
    """Итог обработки паузы HITL после фиксации `awaiting_decision`.

    Attributes:
        mode: Прочитанный режим пользователя (пусто, если фича выключена).
        processed: Сколько pending-предложений рассмотрел проход.
        auto_approved: Сколько предложений разрешено автономно.
        pending: Сколько pending-предложений осталось человеку.
        requeued: Поставлен ли запуск в очередь на resume.
    """

    mode: str = ''
    processed: int = 0
    auto_approved: int = 0
    pending: int = 0
    requeued: bool = False
    details: tuple[AutonomyDecision, ...] = field(default_factory=tuple)

"""Типизированные ошибки прикладного слоя (`ApplicationError`).

Зачем отдельный тип: UI-адаптер (Reflex) не должен разбирать
исключения фреймворков, домена или рантайма. Каждая ошибка обязана прийти на границу
UI с устойчивым машинным `code` и безопасным `message`; трассировка в UI не выводится.

Правила:
    1. `code` — часть контракта: повторное использование одного `code` для разных
       сценариев запрещено, переименование — ломающее изменение.
    2. `http_status` нужен будущим HTTP/Reflex-границам; UI не обязан его отображать.
    3. Сообщения не содержат PII и внутренних деталей (путей, SQL, ключей).
"""

from __future__ import annotations

from typing import Any, ClassVar

__all__ = [
    'API_BOUNDARY_ERROR_CODES',
    'CONTROL_FLOW_EXCEPTIONS',
    'SPEECH_REJECTED_CODES',
    'SPEECH_REJECTED_HTTP_STATUS',
    'AccountDeletedError',
    'AlreadyResolvedError',
    'ApplicationError',
    'BusyError',
    'DeletionLedgerError',
    'DeletionUnavailableError',
    'ForbiddenError',
    'IdempotencyConflictError',
    'InternalApplicationError',
    'InvalidCommandError',
    'InvalidEmailError',
    'InvalidResetTokenError',
    'InvalidUsernameError',
    'MCPUnavailableError',
    'MailNotConfiguredError',
    'MemoryEpochChangedError',
    'NotFoundError',
    'OperationInProgressError',
    'ProviderUnavailableError',
    'RecursionLimitError',
    'RegistrationDisabledError',
    'RunExecutionUnavailableError',
    'RunFinalizeUnavailableError',
    'SecretsVaultUnavailableError',
    'SourceUnavailableError',
    'SpeechRejectedError',
    'SpeechUnavailableError',
    'TooManyAttemptsError',
    'TurnAcceptWriteError',
    'UnauthenticatedError',
    'UnknownOutcomeError',
    'UsernameTakenError',
    'VersionConflictError',
    'WeakPasswordError',
    'translate_selection_error',
]


#: Исключения управления потоком LangGraph (HITL-прерывание, graceful shutdown).
#: Сравнение по имени класса: `application` не импортирует LangGraph.
CONTROL_FLOW_EXCEPTIONS: frozenset[str] = frozenset({'GraphBubbleUp', 'GraphInterrupt', 'GraphDrained'})

#: Машинные коды HTTP-границы вне классов `ApplicationError`: транспорт,
#: авторизация и отказы write-эндпоинтов до вызова сценария.
API_BOUNDARY_ERROR_CODES: frozenset[str] = frozenset(
    {
        'already_resolved',
        'api_unavailable',
        'auth_unavailable',
        'busy',
        'cookie_required',
        'csrf_rejected',
        'internal',
        'invalid_command',
        'invalid_credentials',
        'invalid_idempotency_key',
        'invalid_json',
        'invalid_request',
        'mail_not_configured',
        'missing_idempotency_key',
        'not_found',
        'payload_too_large',
        'registration_disabled',
        'speech_unavailable',
        'too_many_attempts',
        'unauthenticated',
    }
)


class ApplicationError(Exception):
    """Базовая типизированная ошибка прикладного сценария.

    Attributes:
        code: Машинный код ошибки (стабильный контракт для UI).
        message: Безопасное для показа человеку сообщение.
        details: Дополнительные машинные детали (без PII).
    """

    code: ClassVar[str] = 'internal'
    http_status: ClassVar[int] = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        """Создать ошибку с машинным кодом класса и безопасным сообщением."""
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = dict(details or {})

    def to_payload(self) -> dict[str, Any]:
        """Вернуть машиночитаемое представление для события/ответа границы."""
        payload: dict[str, Any] = {'code': self.code, 'message': self.message}
        if self.details:
            payload['details'] = self.details
        return payload


class UnauthenticatedError(ApplicationError):
    """Пользователь не аутентифицирован либо сессия истекла."""

    code = 'unauthenticated'
    http_status = 401


class ForbiddenError(ApplicationError):
    """Аутентифицированный пользователь не имеет права на операцию."""

    code = 'forbidden'
    http_status = 403


class AccountDeletedError(ApplicationError):
    """Аккаунт удалён: новые запуски и записи от его имени запрещены.

    Точка отзыва — commit транзакции удаления; tombstone проверяется в той же
    транзакции, что и приём запуска, поэтому отклоняется и запрос, пришедший
    в окне удаления.
    """

    code = 'account_deleted'
    http_status = 410


class DeletionUnavailableError(ApplicationError):
    """Удаление данных недоступно без durable-хранилища.

    Без PostgreSQL данные живут в памяти процесса: удаление не освобождает
    профиль, исходный документ и Store-копии. Сценарий отказывает до мутаций,
    а не сообщает ложный успех.
    """

    code = 'deletion_unavailable'
    http_status = 503


class DeletionLedgerError(ApplicationError):
    """Внешний реестр удалений недоступен, поэтому удаление не выполнено.

    Реестр живёт вне восстанавливаемого окна БД: без durable-записи restore
    бэкапа или PITR вернул бы данные удалённого аккаунта, а replay не смог бы
    их найти. Сценарий отказывает до мутаций, а не удаляет «наполовину».
    """

    code = 'deletion_ledger_unavailable'
    http_status = 503


class NotFoundError(ApplicationError):
    """Запрошенная сущность (агент, тред, предложение) не найдена."""

    code = 'not_found'
    http_status = 404


class VersionConflictError(ApplicationError):
    """Optimistic locking не сошёлся: данные изменились между чтением и записью."""

    code = 'version_conflict'
    http_status = 409


class AlreadyResolvedError(ApplicationError):
    """Решения по предложению уже принято (повторное нажатие или stale-вкладка)."""

    code = 'already_resolved'
    http_status = 409


class BusyError(ApplicationError):
    """Ресурс занят другим запуском (политика конкурентности run)."""

    code = 'busy'
    http_status = 409


class OperationInProgressError(ApplicationError):
    """Write-операция уже выполняется: исход предыдущей попытки неизвестен.

    Повторять side effect вслепую нельзя, поэтому отказ типизирован отдельно от
    `invalid_command`: это не ошибка ввода пользователя, а незавершённая
    операция, которую нужно дождаться.
    """

    code = 'operation_in_progress'
    http_status = 409


class UnknownOutcomeError(ApplicationError):
    """Исход write-операции неизвестен: side effect мог выполниться.

    Отдельный код обязателен: подмена такого исхода клиентской ошибкой
    (`invalid_command`) скрывала бы от пользователя необходимость сверить
    результат, а от эксплуатации — незавершённую запись.
    """

    code = 'unknown_outcome'
    http_status = 409


class IdempotencyConflictError(ApplicationError):
    """Ключ идемпотентности уже связан с командой другого содержимого.

    Тот же `idempotency_key` в разговоре обязан описывать ту же команду.
    Возвращать чужой запуск молча нельзя: клиент получил бы ответ на другой
    вопрос, а его ввод остался бы несохранённым.
    """

    code = 'idempotency_conflict'
    http_status = 409


class TooManyAttemptsError(ApplicationError):
    """Слишком много попыток операции: требуется пауза перед повтором."""

    code = 'too_many_attempts'
    http_status = 429


class RegistrationDisabledError(ApplicationError):
    """Публичная регистрация выключена конфигурацией этого стенда."""

    code = 'registration_disabled'
    http_status = 403


class UsernameTakenError(ApplicationError):
    """Логин уже занят другой учётной записью.

    Саморегистрация не скрывает занятость логина: иначе пользователь не поймёт,
    почему вход не создаёт аккаунт. Перебор ограничивает throttle регистрации,
    а не единый ответ.
    """

    code = 'username_taken'
    http_status = 409


class WeakPasswordError(ApplicationError):
    """Пароль короче политики: минимум восемь символов."""

    code = 'weak_password'
    http_status = 400


class InvalidEmailError(ApplicationError):
    """Email не похож на адрес доставки либо уже занят другим аккаунтом."""

    code = 'invalid_email'
    http_status = 400


class InvalidUsernameError(ApplicationError):
    """Логин не проходит нормализацию и ограничения длины/символов."""

    code = 'invalid_username'
    http_status = 400


class InvalidResetTokenError(ApplicationError):
    """Reset-токен неизвестен, истёк или уже использован.

    Один код на все три случая: клиент не должен различать существование
    аккаунта и срок жизни конкретного токена.
    """

    code = 'invalid_token'
    http_status = 400


class MailNotConfiguredError(ApplicationError):
    """Доставка писем не настроена: ссылку восстановления отправить некуда.

    Отказ возвращается до обращения к БД и одинаков для любого `identifier`,
    поэтому недоступность почты не становится оракулом существования аккаунта.
    """

    code = 'mail_not_configured'
    http_status = 503


class InvalidCommandError(ApplicationError):
    """Некорректный пользовательский ввод либо неподдерживаемая команда."""

    code = 'invalid_command'
    http_status = 422


class MemoryEpochChangedError(InvalidCommandError):
    """Поколение памяти изменилось во время извлечения (Forget All выиграл)."""

    code = 'memory_epoch_changed'
    http_status = 409


class ProviderUnavailableError(ApplicationError):
    """Провайдер LLM/инструмент недоступен; сценарий можно повторить позже."""

    code = 'provider_unavailable'
    http_status = 503


class RunExecutionUnavailableError(ApplicationError):
    """Приём хода невозможен: нет durable-хранилища и worker'а.

    Запуск нельзя ни принять, ни исполнить в процессе UI: `inprocess` — fallback
    без PostgreSQL, и никто не заберёт запуск из очереди. Отклонение до записи
    честнее, чем запуск, который навсегда останется `accepted`.
    """

    code = 'run_execution_unavailable'
    http_status = 503


class RunFinalizeUnavailableError(ApplicationError):
    """Финал не зафиксирован: хранилище временно недоступно.

    Worker удерживает уже полученный результат и повторяет финал с backoff,
    пока не истечёт окно попытки или lease не будет потерян.
    """

    code = 'run_finalize_unavailable'
    http_status = 503


class SecretsVaultUnavailableError(ApplicationError):
    """Secret Vault не готов к запуску: в production нет валидного KEK.

    Fail-closed на границе запуска: без KEK нельзя ни расшифровать
    пользовательские секреты, ни безопасно принять новый секрет. Процесс
    обязан завершиться кодом недоступности, а не отвечать отказом на каждый
    последующий запрос.
    """

    code = 'secrets_vault_unavailable'
    http_status = 503


class SourceUnavailableError(ApplicationError):
    """Внешний источник (URL/поиск) недоступен; сценарий можно повторить."""

    code = 'source_unavailable'
    http_status = 503


class SpeechUnavailableError(ApplicationError):
    """Локальное распознавание речи недоступно: выключено или модель не загрузилась.

    Это не пустой текст: клиент обязан сказать «не распознано», а не подсунуть
    пользователю пустое поле как успех.
    """

    code = 'speech_unavailable'
    http_status = 503


#: HTTP-статус каждого кода отказа записи: формат — 415, размер/длительность —
#: 413, пустой вход или результат — 422. Один маппинг для HTTP-границы и тестов.
SPEECH_REJECTED_HTTP_STATUS: dict[str, int] = {
    'unsupported_audio': 415,
    'too_large': 413,
    'too_long': 413,
    'empty_audio': 422,
    'empty_transcript': 422,
}

#: Коды отказа записи, которые экземпляр `SpeechRejectedError` отдаёт клиенту.
SPEECH_REJECTED_CODES: frozenset[str] = frozenset(SPEECH_REJECTED_HTTP_STATUS)


class SpeechRejectedError(ApplicationError):
    """Запись отклонена до/во время распознавания: формат, размер, длительность, тишина.

    `code` и `http_status` задаются экземпляром (`unsupported_audio`,
    `too_large`, `too_long`, `empty_audio`, `empty_transcript`), потому что отказ
    пользователю нужно объяснить точнее, чем «не получилось».
    """

    code = 'speech_rejected'
    http_status = 422

    def __init__(self, code: str, message: str) -> None:
        """Зафиксировать машинный код отказа, HTTP-статус и безопасное сообщение."""
        status = SPEECH_REJECTED_HTTP_STATUS.get(code)
        if status is None:
            raise ValueError(f'Неизвестный код отказа записи: {code!r}')
        super().__init__(message)
        # Код и статус отказа — часть экземпляра: одни коды требуют 415/413, другие 422.
        # ClassVar переопределяется экземпляром осознанно: код отказа зависит от вызова.
        self.code = code  # ty: ignore[invalid-attribute-access]
        self.http_status = status  # ty: ignore[invalid-attribute-access]


class MCPUnavailableError(ApplicationError):
    """Пользовательский MCP-сервер недоступен либо отклонил соединение."""

    code = 'mcp_unavailable'
    http_status = 503


class RecursionLimitError(ApplicationError):
    """Агент исчерпал предел шагов графа (`GraphRecursionError`).

    Это срыв предохранителя, а не частичный успех: run фиксируется `failed`, а
    не `degraded`, иначе незавершённый ответ выглядел бы допустимым. `details`
    несут машинную диагностику (лимит, число вызовов модели/инструментов,
    последний инструмент и субагент) без аргументов и PII.
    """

    code = 'recursion_limit_exceeded'
    http_status = 500


class InternalApplicationError(ApplicationError):
    """Непредвиденный сбой; детали остаются в логах и трейсах."""

    code = 'internal'
    http_status = 500


class FinalReplyWriteError(ApplicationError):
    """Финальный ответ не записался в историю вместе с terminal run.

    Транзакция финала откатывается целиком: worker выбирает повтор или честный
    `degraded`, но не оставляет `completed` без восстановимой истории.
    """

    code = 'final_reply_write_failed'
    http_status = 500


class TurnAcceptWriteError(ApplicationError):
    """Приём хода не зафиксирован: транзакция приёма откатилась.

    Повтор с тем же `idempotency_key` безопасен: откат не оставил ни запуска,
    ни входа, ни хода в истории. Отдельный код нужен клиенту, чтобы отличить
    временный сбой хранилища от отказа валидации или занятого разговора.
    """

    code = 'turn_accept_write_failed'
    http_status = 503


#: Сопоставление ошибок реестра агентов с типизированными: `application` не может
#: импортировать `agent_core`, поэтому перевод идёт по имени класса. С общим пакетом
#: доменных ошибок таблица станет ненужной.
_REGISTRY_ERROR_TYPES: dict[str, type[ApplicationError]] = {
    'UnknownAgentError': NotFoundError,
    'AgentAccessDeniedError': ForbiddenError,
}


def translate_selection_error(exc: Exception) -> ApplicationError:
    """Перевести исключение выбора агента в типизированную ошибку прикладного слоя.

    Args:
        exc: Исключение, полученное из порта реестра либо валидации `modes`.

    Returns:
        `ApplicationError` соответствующего класса (никогда не `None`).
    """
    if isinstance(exc, ApplicationError):
        return exc
    mapped = _REGISTRY_ERROR_TYPES.get(type(exc).__name__)
    if mapped is not None:
        return mapped(str(exc))
    if isinstance(exc, ValueError):
        return InvalidCommandError(str(exc))
    return InternalApplicationError('Внутренняя ошибка. Попробуйте ещё раз.')

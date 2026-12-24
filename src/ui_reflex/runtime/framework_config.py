"""Проверка сетевого периметра Reflex до старта приложения.

`rx.Config` применяет `REFLEX_*`-override уже после того, как `rxconfig.py`
проверил `SISYPHUS_*`. Значит проверки исходного значения недостаточно: нужно
валидировать effective-значение, иначе `REFLEX_CORS_ALLOWED_ORIGINS=*` открывает
backend любому origin в обход явного allowlist.

Модуль намеренно не импортирует Reflex: функции чистые, их можно тестировать без
сборки приложения и без побочных эффектов импорта `rxconfig.py`.
"""

from __future__ import annotations

from urllib.parse import urlsplit

__all__ = [
    'DEFAULT_BACKEND_PORT',
    'DEFAULT_CORS_ORIGINS',
    'allowed_origins',
    'parse_origin',
    'parse_origins',
    'set_allowed_origins',
    'validate_effective_origins',
]

#: Разрешённые схемы origin'а. WebSocket проксируется по `http(s)`.
_ALLOWED_SCHEMES = frozenset({'http', 'https'})

#: Порт backend по умолчанию; совпадает с `EXPOSE`/`HEALTHCHECK` образа и документацией.
DEFAULT_BACKEND_PORT = 8913

#: CORS/CSRF allowlist по умолчанию: только локальная машина на одном порту.
DEFAULT_CORS_ORIGINS = f'http://localhost:{DEFAULT_BACKEND_PORT},http://127.0.0.1:{DEFAULT_BACKEND_PORT}'

#: Effective-allowlist, зафиксированный `rxconfig.py` после проверки `REFLEX_*`.
_EFFECTIVE_ORIGINS: tuple[str, ...] | None = None


def set_allowed_origins(origins: list[str] | tuple[str, ...]) -> None:
    """Зафиксировать effective-allowlist для CSRF/Origin-проверок в HTTP-роутах."""
    global _EFFECTIVE_ORIGINS  # noqa: PLW0603 - намеренная инициализация при старте процесса
    _EFFECTIVE_ORIGINS = tuple(origins)


def allowed_origins() -> frozenset[str]:
    """Вернуть effective-allowlist (после `rxconfig`), иначе — значение из env."""
    if _EFFECTIVE_ORIGINS is not None:
        return frozenset(_EFFECTIVE_ORIGINS)
    import os  # noqa: PLC0415 - минимальный импорт на границе конфигурации

    raw = os.getenv('SISYPHUS_CORS_ALLOWED_ORIGINS', DEFAULT_CORS_ORIGINS)
    return frozenset(parse_origins(raw, source='SISYPHUS_CORS_ALLOWED_ORIGINS'))


def parse_origin(raw: str, *, source: str) -> str:
    """Разобрать и нормализовать один origin.

    Origin — это `scheme://host[:port]`. Путь, query, fragment, userinfo и
    wildcard недопустимы: CORS сравнивает origin целиком, поэтому «почти
    origin» с путём молча не совпадёт и создаст ложное чувство защиты.

    Args:
        raw: Значение из env/TOML/кода.
        source: Имя источника для текста ошибки.

    Returns:
        Нормализованный origin без завершающего слэша.

    Raises:
        ValueError: Значение не является допустимым origin.
    """
    value = raw.strip().rstrip('/')
    if not value:
        raise ValueError(f'{source}: пустой origin')
    if '*' in value:
        raise ValueError(f"{source}: wildcard запрещён, перечислите origin'ы явно")

    parts = urlsplit(value)
    if parts.scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f'{source}: origin должен начинаться с http:// или https://, получено {value!r}')
    if not parts.hostname:
        raise ValueError(f'{source}: origin без hostname: {value!r}')
    if parts.hostname.startswith('*') or parts.hostname.startswith('.'):
        raise ValueError(f'{source}: wildcard-hostname запрещён: {value!r}')
    if parts.username is not None or parts.password is not None:
        raise ValueError(f'{source}: origin не должен содержать учётные данные: {value!r}')
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f'{source}: недопустимый порт в origin {value!r}') from exc
    if parts.path not in ('', '/'):
        raise ValueError(f'{source}: origin не должен содержать path: {value!r}')
    if parts.query or parts.fragment:
        raise ValueError(f'{source}: origin не должен содержать query или fragment: {value!r}')
    return f'{parts.scheme}://{parts.netloc}'


def parse_origins(raw: str, *, source: str) -> list[str]:
    """Разобрать список origin'ов через запятую без пустых значений и дублей.

    Args:
        raw: Строка вида `https://a.example,http://localhost:8913`.
        source: Имя источника для текста ошибки.

    Returns:
        Проверенные origin'ы в исходном порядке.

    Raises:
        ValueError: Список пуст или содержит недопустимый origin.
    """
    items = [item for item in raw.split(',') if item.strip()]
    if not items:
        raise ValueError(f'{source} не может быть пустым')
    return list(dict.fromkeys(parse_origin(item, source=source) for item in items))


def validate_effective_origins(origins: object, *, source: str) -> list[str]:
    """Проверить итоговый allowlist после framework-override.

    Args:
        origins: Значение поля `rx.Config.cors_allowed_origins` (список или
            строка, если значение пришло из env).
        source: Имя источника для текста ошибки.

    Returns:
        Проверенный список origin'ов без дублей.

    Raises:
        ValueError: Значение пустое, не список/строка или содержит недопустимый origin.
    """
    if isinstance(origins, str):
        return parse_origins(origins, source=source)
    if not isinstance(origins, (list, tuple)):
        raise ValueError(f"{source}: ожидался список origin'ов, получено {type(origins).__name__}")
    if not origins:
        raise ValueError(f'{source} не может быть пустым')
    return list(dict.fromkeys(parse_origin(str(item), source=source) for item in origins))

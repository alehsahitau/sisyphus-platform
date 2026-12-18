"""Сетевая политика домена: какие адреса запрещены для внешнего I/O.

Один список на три потребителя — LLM-провайдера, пользовательский MCP-сервер и
SSRF-гард внешнего чтения. Копии уже расходились: в MCP имя нормализовалось
(`rstrip('.')`, `casefold`), в двух других — нет, поэтому правка правила
доезжала не до всех. Нормализация теперь внутри проверки, а проверка IP-адреса
остаётся у транспорта: у провайдера и MCP разные правила reserved/global.
"""

from __future__ import annotations

import ipaddress

__all__ = [
    'FORBIDDEN_HOSTS',
    'FORBIDDEN_SUFFIXES',
    'MAX_URL_CHARS',
    'is_forbidden_host',
    'is_forbidden_ip',
    'parse_host_ip',
]

#: Loopback, metadata-сервисы облака и их короткие имена.
FORBIDDEN_HOSTS: frozenset[str] = frozenset(
    {
        'localhost',
        'localhost.localdomain',
        'metadata',
        'metadata.google.internal',
    }
)

#: Суффиксы внутренних зон: `.local`, `.internal`, домашние сети и loopback-зона
#: `*.localhost` (RFC 6761 резолвится в loopback у системного резолвера).
FORBIDDEN_SUFFIXES: tuple[str, ...] = ('.local', '.internal', '.home.arpa', '.lan', '.localhost')

#: Максимальная длина URL провайдера или MCP-сервера.
MAX_URL_CHARS = 2048

#: IPv6-диапазоны с встроенным IPv4 и transitional-механизмы (NAT64/6to4/Teredo):
#: часть из них `ipaddress` считает глобальной, хотя адрес ведёт во внутреннюю сеть.
_FORBIDDEN_IPV6_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(network)
    for network in (
        '::ffff:0:0/96',
        '64:ff9b::/96',
        '64:ff9b:1::/48',
        '2002::/16',
        '2001::/32',
    )
)


def is_forbidden_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Проверить IP-адрес на внутренний, служебный или IPv4-embedded диапазон.

    Единая проверка для SSRF-гарда и остальных потребителей сетевой политики:
    `is_global` сам по себе пропускает NAT64 (`64:ff9b::/96`), 6to4 и Teredo,
    поэтому диапазоны и флаги reserved/loopback/link-local/multicast/unspecified
    проверяются явно.

    Args:
        address: Разобранный IP-адрес источника.

    Returns:
        `True`, если адрес запрещён для внешнего вызова.
    """
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
        or getattr(address, 'is_site_local', False)
    ):
        return True
    if not address.is_global:
        return True
    if isinstance(address, ipaddress.IPv6Address):
        return any(address in network for network in _FORBIDDEN_IPV6_NETWORKS)
    return False


def is_forbidden_host(host: str) -> bool:
    """Проверить имя хоста на loopback, metadata и внутренние зоны.

    Имя нормализуется здесь, а не у вызывающих: `LocalHost.` и `LOCALHOST`
    должны попадать под тот же запрет, что и точное имя. Числовая запись
    IPv4 (`127.1`, `0x7f000001`, `2130706433`) проверяется отдельно через
    `parse_host_ip`: `ipaddress` такие формы не принимает, а системный
    резолвер разрешает их в loopback/приватный адрес.

    Args:
        host: Имя хоста из разобранного URL.

    Returns:
        `True`, если хост запрещён для внешнего вызова.
    """
    normalized = host.rstrip('.').casefold()
    return normalized in FORBIDDEN_HOSTS or normalized.endswith(FORBIDDEN_SUFFIXES)


#: Раскладка числовых частей формы `inet_aton`: сдвиги и допустимые максимумы.
_IPV4_LAYOUT: dict[int, tuple[tuple[int, ...], tuple[int, ...]]] = {
    1: ((0,), (0xFFFFFFFF,)),
    2: ((24, 0), (0xFF, 0xFFFFFF)),
    3: ((24, 16, 0), (0xFF, 0xFF, 0xFFFF)),
    4: ((24, 16, 8, 0), (0xFF, 0xFF, 0xFF, 0xFF)),
}


def _parse_ipv4_part(part: str) -> int | None:
    """Разобрать одну числовую часть IPv4 в стиле `inet_aton`."""
    if not part:
        return None
    if part.lower().startswith('0x'):
        digits = part[2:]
        if not digits or any(ch not in '0123456789abcdefABCDEF' for ch in digits):
            return None
        return int(digits, 16)
    if len(part) > 1 and part.startswith('0'):
        if any(ch not in '01234567' for ch in part):
            return None
        return int(part, 8)
    return int(part, 10) if part.isdigit() else None


def parse_host_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Разобрать IP-литерал хоста, включая альтернативные формы IPv4.

    Системные резолверы (в том числе `getaddrinfo`) принимают сокращённую,
    восьмеричную, шестнадцатеричную и десятичную запись IPv4, поэтому
    статическая проверка обязана понимать те же формы, иначе
    `http://127.1/` и `http://0x7f000001/` проходят как доменные имена.

    Поддерживаются формы `inet_aton`: 1–4 числовых части, каждая часть —
    десятичная, восьмеричная с ведущим `0` или шестнадцатеричная с `0x`.

    Args:
        host: Хост из URL (уже без завершающей точки допустим, но нормализуется здесь).

    Returns:
        Разобранный адрес либо `None`, если хост не является IP-литералом.
    """
    normalized = host.strip().rstrip('.').strip('[]')
    if not normalized:
        return None
    try:
        return ipaddress.ip_address(normalized)
    except ValueError:
        pass
    parts = normalized.split('.')
    layout = _IPV4_LAYOUT.get(len(parts))
    if layout is None:
        return None
    numbers = [_parse_ipv4_part(part) for part in parts]
    if any(number is None for number in numbers):
        return None
    shifts, limits = layout
    if any(number > limit for number, limit in zip(numbers, limits, strict=True)):  # type: ignore[operator]
        return None
    value = 0
    for number, shift in zip(numbers, shifts, strict=True):
        value |= number << shift  # type: ignore[operator]
    return ipaddress.IPv4Address(value)

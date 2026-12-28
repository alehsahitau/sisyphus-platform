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
    'METADATA_HOSTS',
    'is_always_forbidden_ip',
    'is_forbidden_host',
    'is_forbidden_ip',
    'is_forbidden_target',
    'is_metadata_host',
    'parse_host_ip',
]

#: Имена облачных metadata-сервисов: запрещены даже при `allow_private`.
METADATA_HOSTS: frozenset[str] = frozenset(
    {
        'metadata',
        'metadata.google.internal',
        'metadata.goog',
        'metadata.azure.com',
        'instance-data',
        'instance-data.ec2.internal',
    }
)

#: Loopback-имена: запрещены без явного разрешения приватной сети.
_LOOPBACK_HOSTS: frozenset[str] = frozenset({'localhost', 'localhost.localdomain'})

#: Loopback, metadata-сервисы облака и их короткие имена.
FORBIDDEN_HOSTS: frozenset[str] = _LOOPBACK_HOSTS | METADATA_HOSTS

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

#: Link-local, metadata-сети и IPv6 IMDS AWS: запрещены при любом `allow_private`.
_ALWAYS_FORBIDDEN_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(network)
    for network in (
        '169.254.0.0/16',
        'fe80::/10',
        'fd00:ec2::/32',
        '100.100.100.200/32',
    )
)

#: NAT64 well-known prefix: встроенный IPv4 проверяется отдельно.
_NAT64_NETWORK = ipaddress.ip_network('64:ff9b::/96')


def is_metadata_host(host: str) -> bool:
    """Проверить имя облачного metadata-сервиса.

    Нормализует регистр, скобки IPv6 и завершающую точку; срабатывает только
    на точное имя, чтобы публичный `metadata.example.com` не блокировался.

    Args:
        host: Имя хоста из разобранного URL.

    Returns:
        `True`, если хост — известный metadata-сервис.
    """
    normalized = host.strip().strip('[]').rstrip('.').casefold()
    return normalized in METADATA_HOSTS


def is_always_forbidden_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Проверить link-local/metadata IP, запрещённый даже при `allow_private`.

    Учитывает встроенный IPv4 в IPv4-mapped, NAT64 и 6to4 адресах, чтобы
    metadata нельзя было закодировать через IPv6-форму.

    Args:
        address: Разобранный IP-адрес.

    Returns:
        `True`, если адрес link-local или принадлежит metadata-сети.
    """
    if address.is_link_local:
        return True
    if any(address.version == network.version and address in network for network in _ALWAYS_FORBIDDEN_NETWORKS):
        return True
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None and is_always_forbidden_ip(mapped):
            return True
        sixtofour = address.sixtofour
        if sixtofour is not None and is_always_forbidden_ip(sixtofour):
            return True
        if address in _NAT64_NETWORK:
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
            if is_always_forbidden_ip(embedded):
                return True
    return False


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
    if is_always_forbidden_ip(address):
        return True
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
    normalized = host.strip().strip('[]').rstrip('.').casefold()
    return normalized in FORBIDDEN_HOSTS or normalized.endswith(FORBIDDEN_SUFFIXES)


def is_forbidden_target(host: str, *, allow_private: bool = False) -> bool:
    """Проверить хост/IP по сетевой политике с учётом `allow_private`.

    Metadata-хосты, link-local и metadata-сети запрещены всегда. Без
    `allow_private` действует полная проверка `is_forbidden_host`/
    `is_forbidden_ip`; с ней разрешены только private/loopback и публичные
    адреса.

    Args:
        host: Имя хоста или IP-литерал из URL.
        allow_private: Разрешена ли приватная сеть и loopback.

    Returns:
        `True`, если адрес назначения запрещён.
    """
    normalized = host.strip().strip('[]').rstrip('.').casefold()
    if not normalized:
        return True
    if is_metadata_host(normalized):
        return True
    address = parse_host_ip(normalized)
    if address is not None:
        if is_always_forbidden_ip(address):
            return True
        return not allow_private and is_forbidden_ip(address)
    if allow_private:
        return False
    return is_forbidden_host(normalized)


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
    numbers: list[int] = []
    for part in parts:
        number = _parse_ipv4_part(part)
        if number is None:
            return None
        numbers.append(number)
    shifts, limits = layout
    if any(number > limit for number, limit in zip(numbers, limits, strict=True)):
        return None
    value = 0
    for number, shift in zip(numbers, shifts, strict=True):
        value |= number << shift
    return ipaddress.IPv4Address(value)

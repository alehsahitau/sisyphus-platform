"""Единый ключ ASGI scope для проверенного principal `/api/v1`.

Bearer-барьер W3 кладёт сюда владельца запроса, cookie-барьер W2 читает и
дописывает его же. Один владелец строки не даёт барьерам разойтись по имени
ключа и молча терять аутентификацию.
"""

from __future__ import annotations

from typing import Final

__all__ = ['API_PRINCIPAL_KEY', 'PRINCIPAL_SCOPE_KEY']

#: Namespaced-ключ исключает коллизию с полями cookie-мидлвари.
PRINCIPAL_SCOPE_KEY: Final = 'sisyphus.api_principal'

#: Историческое имя Bearer-барьера: тот же ключ, а не вторая копия строки.
API_PRINCIPAL_KEY: Final = PRINCIPAL_SCOPE_KEY

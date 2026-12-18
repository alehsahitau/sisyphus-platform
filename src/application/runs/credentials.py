"""Серверный вывод несекретных имён ключей, которые понадобятся запуску на resume.

Клиент без секретов (терминальный) получает только имена каналов и решает,
предупредить ли пользователя. Значения ключей здесь не читаются: каталоги
провайдеров и MCP-серверов отдают представления без секретов.

Ограничение, зафиксированное явно: `mcp:<server_id>` означает «запуск настроен
использовать этот сервер», а не «сервер точно требует токен» — конфигурация MCP
не хранит признак обязательности. Клиент формулирует это как «могут понадобиться
ключи».
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.application.mcp.dto import UserMCPServersQuery

if TYPE_CHECKING:
    from src.application.llm.service import UserLLMProviderService
    from src.application.mcp.service import UserMCPService

__all__ = ['CREDENTIAL_LLM_PREFIX', 'CREDENTIAL_MCP_PREFIX', 'RequiredCredentialsResolver']

_log = logging.getLogger(__name__)

#: Префикс имени канала LLM-провайдера в `required_credentials`.
CREDENTIAL_LLM_PREFIX = 'llm:'

#: Префикс имени MCP-сервера в `required_credentials`; не совпадает с ключами
#: `run_secrets` (там `<server_id>` без префикса), поэтому списки не взаимозаменяемы.
CREDENTIAL_MCP_PREFIX = 'mcp:'

#: Статус пользовательского MCP-сервера, при котором запуск может его вызвать.
_ACTIVE_MCP_STATUS = 'active'


class RequiredCredentialsResolver:
    """Реализация `RequiredCredentialsResolverPort` (derivation W4).

    Сбой одного источника (каталог провайдеров или серверов) не блокирует приём:
    имена ключей — метаданные для предупреждения, а не условие запуска. Пустой
    результат — законный ответ.
    """

    def __init__(
        self,
        *,
        llm: UserLLMProviderService | None,
        mcp: UserMCPService | None,
    ) -> None:
        """Сохранить каталоги, из которых выводится потребность в ключах.

        Args:
            llm: Каталог пользовательских LLM-провайдеров; `None` — функция выключена.
            mcp: Каталог пользовательских MCP-серверов; `None` — функция выключена.
        """
        self._llm = llm
        self._mcp = mcp

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        """Вернуть `llm:<provider>`/`mcp:<server_id>` в порядке приоритета показа.

        Args:
            user_id: Владелец запуска (проверенный principal).
            provider: Профиль провайдера, разрешённый серверным резолвером.

        Returns:
            Отсортированные уникальные имена каналов; секретов не содержит.
        """
        names: set[str] = set()
        llm_name = await self._llm_name(user_id=user_id, provider=provider)
        if llm_name:
            names.add(llm_name)
        names.update(await self._mcp_names(user_id=user_id))
        resolved = tuple(sorted(names))
        _log.debug(
            'credentials: вычислены',
            extra={'user_id': user_id, 'count': len(resolved), 'names': list(resolved)},
        )
        return resolved

    async def _llm_name(self, *, user_id: str, provider: str) -> str:
        """Вернуть `llm:<provider>`, если выбран пользовательский провайдер с ключом.

        Серверный провайдер и локальный провайдер без ключа не попадают в список:
        клиенту нечего предъявлять. Признак `enabled` не учитывается: выбор уже
        разрешён резолвером, а выключенный провайдер — отдельный дефект настройки,
        который не должен скрывать требование ключа.
        """
        if self._llm is None or not provider:
            return ''
        try:
            server = self._llm.server_provider()
            if server is not None and server.provider_id == provider:
                return ''
            for view in await self._llm.list_providers(user_id=user_id):
                if view.provider_id != provider:
                    continue
                return f'{CREDENTIAL_LLM_PREFIX}{provider}' if view.requires_api_key else ''
        except Exception as exc:  # noqa: BLE001 - метаданные ключей не должны блокировать приём
            self._warn(user_id=user_id, source='llm', exc=exc)
        return ''

    async def _mcp_names(self, *, user_id: str) -> tuple[str, ...]:
        """Вернуть `mcp:<server_id>` для активных серверов с включённым инструментом.

        Это тот же набор, из которого web собирает сессионные токены, но без
        фильтра «токен есть в сессии»: headless-клиент токена не имеет.
        """
        if self._mcp is None or not self._mcp.policy.enabled:
            return ()
        try:
            servers = await self._mcp.list_servers(UserMCPServersQuery(user_id=user_id))
        except Exception as exc:  # noqa: BLE001 - метаданные ключей не должны блокировать приём
            self._warn(user_id=user_id, source='mcp', exc=exc)
            return ()
        return tuple(
            f'{CREDENTIAL_MCP_PREFIX}{view.server_id}'
            for view in servers
            if view.status == _ACTIVE_MCP_STATUS and any(tool.enabled for tool in view.tools)
        )

    @staticmethod
    def _warn(*, user_id: str, source: str, exc: Exception) -> None:
        """Записать деградацию одного источника без имени и значения ключа."""
        _log.warning(
            'credentials: не удалось вычислить',
            extra={'user_id': user_id, 'source': source, 'error_type': type(exc).__name__},
        )

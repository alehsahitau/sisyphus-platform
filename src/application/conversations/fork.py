"""Чистые правила ветвления разговора: снимок контекста, выдержка и fingerprint.

Ветка хранит только нормализованные пары `(role, content)`: при обычном
ветвлении — по финальный ответ источника, при `rewrite_last` — строго до
переписываемой реплики пользователя. Оговорки, рассуждения, инструменты, план и
HITL-ссылки остаются у исходного разговора и в снимок не копируются.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.conversations.dto import MessageRecord
    from src.application.shared.dto import StartForkedTurnCommand

#: Граница выдержки карточки ветки: финальный ответ или старый текст пользователя.
MAX_FORK_EXCERPT_CHARS = 280

__all__ = [
    'MAX_FORK_EXCERPT_CHARS',
    'fork_command_fingerprint',
    'fork_source_excerpt',
    'normalize_fork_context',
    'normalize_modes',
]


def fork_source_excerpt(content: str) -> str:
    """Сжать пробелы выдержки ветки и оставить первые `MAX_FORK_EXCERPT_CHARS`.

    Выдержкой служит финальный ответ источника в обычном ветвлении либо старый
    текст переписываемой реплики пользователя в режиме `rewrite_last`.
    """
    collapsed = ' '.join(content.split())
    return collapsed[:MAX_FORK_EXCERPT_CHARS]


def normalize_fork_context(messages: Sequence[MessageRecord]) -> tuple[tuple[str, str], ...]:
    """Оставить только пары `(role, content)` пользователя и ассистента.

    Порядок исходных сообщений сохраняется; роль вне `user`/`assistant` или
    нестроковое содержимое отбрасываются, чтобы снимок оставался JSON-формой
    `[{"role": ..., "content": ...}]`.
    """
    allowed = {'user', 'assistant'}
    result: list[tuple[str, str]] = []
    for message in messages:
        role = str(message.role)
        content = message.content
        if role in allowed and isinstance(content, str):
            result.append((role, content))
    return tuple(result)


def normalize_modes(modes: dict[str, str] | None) -> dict[str, str]:
    """Привести недоверенные `modes` к `dict[str, str]` с непустыми строками."""
    if not isinstance(modes, dict):
        return {}
    return {str(key): str(value) for key, value in modes.items() if isinstance(value, str) and value.strip()}


def fork_command_fingerprint(command: StartForkedTurnCommand, *, agent_id: str) -> str:
    """Вернуть SHA-256 структурной части команды ветвления.

    Ссылки секретов исключены как непрозрачные credential-ссылки, а `user_id`/`user_role`
    — как ACL. В идентичность входят источник, срез, разрешённый агент и
    параметры первого хода. Поле `rewrite_last` добавляется в canonical JSON
    только для режима переписывания: fingerprint обычного fork совпадает с
    ранее сохранённым.
    """
    payload: dict[str, object] = {
        'source_conversation_id': command.source_conversation_id,
        'source_run_id': command.source_run_id,
        'agent_id': agent_id,
        'prompt': command.prompt.strip(),
        'command': command.command or '',
        'modes': normalize_modes(command.modes),
        'chat_profile': command.chat_profile or '',
        'session_agent_id': command.session_agent_id or '',
        'execution_class': command.execution_class or '',
        'phrase': command.phrase or '',
    }
    if command.rewrite_last:
        payload['rewrite_last'] = True
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

"""Fingerprint команды: устойчивый хэш только структурной части хода."""

from __future__ import annotations

from dataclasses import replace

from src.application.runs.turn import command_fingerprint
from src.application.shared.dto import SubmitTurnCommand

_AGENT = 'assistant'


def _command(**overrides: object) -> SubmitTurnCommand:
    payload: dict[str, object] = {
        'user_id': 'usr_1',
        'user_role': 'user',
        'conversation_id': 'conv-1',
        'thread_id': 'conv-1',
        'prompt': 'Разбери задачу',
        'modes': {'agent': _AGENT},
        'idempotency_key': 'msg-1',
    }
    payload.update(overrides)
    return SubmitTurnCommand(**payload)  # ty: ignore[invalid-argument-type]  # динамический payload теста


def test_fingerprint_is_stable_and_content_addressed() -> None:
    """Одинаковая команда даёт один sha256, другой текст — другой хэш."""
    first = command_fingerprint(_command(), agent_id=_AGENT)
    same = command_fingerprint(_command(modes={'agent': _AGENT}), agent_id=_AGENT)
    changed = command_fingerprint(_command(prompt='Другой вопрос'), agent_id=_AGENT)

    assert first == same
    assert len(first) == 64
    assert first != changed


def test_fingerprint_ignores_secrets_and_canonicalizes_modes() -> None:
    """Секреты не хэшируются, а порядок `modes` не создаёт ложный конфликт."""
    base = _command(run_secrets={'srv-1': 'token-a'}, modes={'agent': _AGENT, 'model': 'm1'})
    other_secret = replace(base, run_secrets={'srv-1': 'token-b'})
    reordered = replace(base, modes={'model': 'm1', 'agent': _AGENT})

    assert command_fingerprint(base, agent_id=_AGENT) == command_fingerprint(other_secret, agent_id=_AGENT)
    assert command_fingerprint(base, agent_id=_AGENT) == command_fingerprint(reordered, agent_id=_AGENT)


def test_fingerprint_covers_resolved_agent_and_command() -> None:
    """Смена разрешённого агента или команды — это другая команда."""
    base = _command(command='agent.select.other')
    assert command_fingerprint(base, agent_id=_AGENT) != command_fingerprint(base, agent_id='other_agent')
    assert command_fingerprint(base, agent_id=_AGENT) != command_fingerprint(_command(command=None), agent_id=_AGENT)


def test_fingerprint_normalizes_transport_whitespace() -> None:
    """Хвостовые пробелы транспорта не превращают повтор в конфликт."""
    assert command_fingerprint(_command(prompt='Разбери задачу'), agent_id=_AGENT) == command_fingerprint(
        _command(prompt='  Разбери задачу\n'), agent_id=_AGENT
    )

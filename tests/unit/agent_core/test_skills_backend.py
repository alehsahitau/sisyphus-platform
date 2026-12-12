"""Контракт `PackagedSkillsBackend` и монтаж `/skills/` в агентов.

Покрывает: чтение статической библиотеки, отказ записи, маршрутизацию
`CompositeBackend`, POSIX-валидацию источников и сквозную сборку агента —
секция скиллов попадает в системный промпт первого вызова модели.
"""

from __future__ import annotations

from typing import Any

import pytest
from deepagents.backends.composite import CompositeBackend
from langchain_core.messages import AIMessage

from src.agent_core import build_agent
from src.agent_core.agents.settings import AgentCapabilities, AgentSpec
from src.agent_core.registry.specs import ASSISTANT_ID, DEFAULT_PRODUCT_SPECS
from src.agent_core.skills import (
    AGENT_SKILL_SOURCES,
    PackagedSkillsBackend,
    build_agent_backend,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

_SKILL_MD = '/assistant/structured-plan/SKILL.md'


def test_ls_root_lists_agent_dirs() -> None:
    """Корень библиотеки отдаёт каталоги агентов как директории."""
    entries = PackagedSkillsBackend().ls('/').entries or []

    assert {entry['path'] for entry in entries} >= {'/assistant/'}
    assert all(entry['is_dir'] for entry in entries)


def test_ls_skill_dir_and_read_body() -> None:
    """Скилл виден как каталог; SKILL.md читается постранично с метаданными."""
    backend = PackagedSkillsBackend()
    entries = backend.ls('/assistant/').entries or []

    assert any(entry['path'] == '/assistant/structured-plan/' for entry in entries)

    result = backend.read(_SKILL_MD)

    assert result.error is None
    assert result.file_data is not None
    assert 'write_todos' in result.file_data['content']
    assert result.total_lines
    assert result.total_lines > 20


def test_read_pagination_window() -> None:
    """Второе окно чтения продолжает файл с `next_offset`."""
    backend = PackagedSkillsBackend()
    first = backend.read(_SKILL_MD, offset=0, limit=5)
    second = backend.read(_SKILL_MD, offset=first.next_offset or 0, limit=5)

    assert first.file_data is not None
    assert second.file_data is not None
    assert first.file_data['content'] != second.file_data['content']


def test_read_missing_path_and_traversal_rejected() -> None:
    """Отсутствующий путь и `..` — ошибки результата, а не исключения."""
    backend = PackagedSkillsBackend()

    assert backend.read('/ghost/SKILL.md').error == 'file_not_found'
    assert backend.ls('/../..').error == 'file_not_found'


def test_write_family_is_read_only() -> None:
    """Запись/правка/удаление/загрузка в библиотеку отклоняются."""
    backend = PackagedSkillsBackend()

    assert backend.write('/skills-x.md', 'x').error
    assert backend.edit(_SKILL_MD, 'a', 'b').error
    assert backend.delete('/assistant/').error
    assert backend.upload_files([('/x.md', b'x')])[0].error


def test_download_files_for_skills_middleware() -> None:
    """Контракт `SkillsMiddleware`: SKILL.md скачивается как bytes."""
    responses = PackagedSkillsBackend().download_files([_SKILL_MD, '/ghost.md'])

    assert responses[0].content is not None
    assert responses[0].error is None
    assert b'write_todos' in responses[0].content
    assert responses[1].content is None
    assert responses[1].error == 'file_not_found'


@pytest.mark.parametrize(
    'method',
    ['ls', 'read', 'download', 'write'],
)
async def test_async_surface_mirrors_sync(method: str) -> None:
    """Async-методы отдают те же результаты, что синхронные."""
    backend = PackagedSkillsBackend()

    if method == 'ls':
        assert (await backend.als('/')).error is None
    elif method == 'read':
        assert (await backend.aread(_SKILL_MD)).error is None
    elif method == 'download':
        assert (await backend.adownload_files([_SKILL_MD]))[0].error is None
    else:
        assert (await backend.awrite('/x.md', 'y')).error


def test_build_agent_backend_routes_skills_read_only() -> None:
    """Композит: `/skills/` уходит в пакетный backend, запись туда закрыта."""
    backend = build_agent_backend()

    assert isinstance(backend, CompositeBackend)
    entries = backend.ls('/skills/assistant/').entries or []
    assert any(entry['path'].startswith('/skills/assistant/structured-plan') for entry in entries)
    assert backend.write('/skills/new.md', 'x').error


def test_composite_root_aggregates_skills_route() -> None:
    """`ls('/skills/')` композита отдаёт каталоги библиотеки с префиксом роута."""
    entries = build_agent_backend().ls('/skills/').entries or []

    assert {entry['path'] for entry in entries} >= {'/skills/assistant/'}
    assert all(entry['is_dir'] for entry in entries)


def test_product_specs_carry_declared_skill_sources() -> None:
    """Спеки продуктовых агентов подключают источники из каталога."""
    for spec in DEFAULT_PRODUCT_SPECS:
        assert spec.capabilities.skills == AGENT_SKILL_SOURCES[spec.name]


def test_skills_paths_validation_rejects_relative_and_traversal() -> None:
    """Опечатка источника валит сборку спеки, а не рантайм."""
    with pytest.raises(ValueError, match='POSIX'):
        AgentCapabilities(skills=('skills/assistant/',))
    with pytest.raises(ValueError, match='относительные'):
        AgentCapabilities(skills=('/skills/../etc/',))


async def test_agent_system_prompt_lists_mounted_skills() -> None:
    """Сквозная сборка: секция скиллов попадает в системный промпт модели."""

    class _RecordingFake(ToolSupportingFakeModel):
        """Записывает каждый вызов модели (снимок сообщений с system-промптом)."""

        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            object.__setattr__(self, '_seen_calls', [*getattr(self, '_seen_calls', []), list(messages)])
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model = _RecordingFake(messages=iter([AIMessage(content='ок')]))
    spec = AgentSpec(
        name=ASSISTANT_ID,
        system_prompt='Ты тестовый ассистент workspace.',
        provider='ollama',
        backend=build_agent_backend(),
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='read_only',
            skills=AGENT_SKILL_SOURCES[ASSISTANT_ID],
        ),
    )

    handle = await build_agent(spec, model=model, tracing=False)
    await handle.atext('Собери скиллы', session_id='skills-wiring', user_id='u-1')

    seen_calls = getattr(model, '_seen_calls', [])
    assert seen_calls, 'модель не была вызвана'

    system_text = '\n'.join(str(message.content) for message in seen_calls[0] if message.type == 'system')

    assert 'Available Skills' in system_text
    assert 'structured-plan' in system_text
    assert '/skills/' in system_text

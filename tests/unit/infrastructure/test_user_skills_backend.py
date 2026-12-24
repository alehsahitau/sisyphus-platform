"""Read-only backend `/skills/user/`: листинг, чтение, поиск, path-safety и A/B scoping."""

from __future__ import annotations

from typing import Any, cast

from deepagents.backends.protocol import FILE_NOT_FOUND
from deepagents.middleware.skills import SkillsMiddleware

from src.agent_core.skills import AGENT_SKILL_SOURCES, build_agent_backend
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.user_skills import (
    UserSkillFields,
    UserSkillsService,
    render_skill_markdown,
    user_skill_object_key,
)
from src.infrastructure.storage.user_skills_backend import UserSkillsBackend

_SEED = 'plan-interview'
_SKILLS_SOURCE = '/skills/user/'


class _FakeContent:
    """In-memory S3 content plane с управляемыми отказами."""

    def __init__(self) -> None:
        self.objects: dict[str, str] = {}
        self.fail_read: Exception | None = None
        self.fail_list: Exception | None = None
        self.list_calls: list[str] = []

    async def read_content(self, key: str) -> str | None:
        if self.fail_read is not None:
            raise self.fail_read
        return self.objects.get(key)

    async def write_content(self, key: str, text: str) -> None:
        self.objects[key] = text

    async def delete(self, key: str) -> bool:
        return self.objects.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self.objects if key.startswith(prefix)]
        for key in keys:
            del self.objects[key]
        return len(keys)

    async def list_keys(self, prefix: str) -> list[str]:
        self.list_calls.append(prefix)
        if self.fail_list is not None:
            raise self.fail_list
        return sorted(key for key in self.objects if key.startswith(prefix))


def _fields(name: str = 'План интервью') -> UserSkillFields:
    return UserSkillFields(
        name=name,
        description='Готовит вопросы и факты к интервью',
        when_to_use='пользователь готовится к собеседованию',
        when_not_to_use='нужен разбор конкретной задачи',
        steps=('Собери требования задачи', 'Сопоставь с подтверждёнными фактами'),
        boundaries='Не придумывай факты и метрики.',
    )


def _service(
    content: _FakeContent | None = None,
    *,
    policy: FileMemoryPolicy | None = None,
) -> tuple[UserSkillsService, _FakeContent]:
    store = content if content is not None else _FakeContent()
    service = UserSkillsService(
        store,
        policy or FileMemoryPolicy(enabled=True),
        reserved_names=('system-skill',),
    )
    return service, store


def _seed(store: _FakeContent, user_id: str, slug: str, fields: UserSkillFields | None = None) -> None:
    store.objects[user_skill_object_key(user_id, slug)] = render_skill_markdown(fields or _fields(), slug)


async def _seeded() -> tuple[UserSkillsService, _FakeContent, str, str]:
    service, store = _service()
    first_slug = 'plan-intervyu'
    second_slug = 'offer-response'
    _seed(store, 'alice', first_slug)
    _seed(store, 'alice', second_slug, _fields(name='Ответ на оффер'))
    _seed(store, 'bob', 'foreign-skill', _fields(name='Чужой скилл'))
    store.list_calls.clear()
    return service, store, first_slug, second_slug


def _backend(service: UserSkillsService, user_id: str = 'alice') -> UserSkillsBackend:
    return UserSkillsBackend(service=service, user_id=user_id)


async def test_ls_read_grep_glob_and_download_use_only_own_skills() -> None:
    """Каталоги и `SKILL.md` читаются из S3 владельца; фильтры и скачивание работают."""
    service, store, first_slug, second_slug = await _seeded()
    backend = _backend(service)
    raw = store.objects[user_skill_object_key('alice', first_slug)]

    root = await backend.als('/')
    assert root.error is None
    assert [entry['path'] for entry in root.entries or []] == [
        f'/{slug}/' for slug in sorted((first_slug, second_slug))
    ]

    one = await backend.als(f'/{first_slug}/')
    assert one.entries == [{'path': f'/{first_slug}/SKILL.md', 'is_dir': False, 'size': len(raw.encode('utf-8'))}]
    assert (await backend.als(f'/{first_slug}/SKILL.md')).error == FILE_NOT_FOUND
    assert (await backend.als('/missing/')).error == FILE_NOT_FOUND

    page = await backend.aread(f'/{first_slug}/SKILL.md')
    assert page.file_data is not None
    assert page.file_data['content'] == raw
    assert page.total_lines == len(raw.splitlines())

    window = await backend.aread(f'/{first_slug}/SKILL.md', offset=1, limit=2)
    assert window.file_data is not None
    assert window.start_line == 2
    assert window.next_offset == 3
    assert (await backend.aread(f'/{first_slug}/SKILL.md', offset=0, limit=0)).no_lines_requested is True
    assert (await backend.aread(f'/{first_slug}/SKILL.md', offset=10_000)).error == 'offset_out_of_range'
    assert (await backend.aread('/missing/SKILL.md')).error == FILE_NOT_FOUND

    matches = await backend.agrep('Сопоставь')
    raw_lines = raw.splitlines()
    match_line = next(index for index, line in enumerate(raw_lines, start=1) if 'Сопоставь' in line)
    assert {(item['path'], item['line']) for item in matches.matches or []} == {
        (f'/{slug}/SKILL.md', match_line) for slug in (first_slug, second_slug)
    }
    scoped = await backend.agrep('Сопоставь', path=f'/{first_slug}/')
    assert [item['path'] for item in scoped.matches or []] == [f'/{first_slug}/SKILL.md']
    assert (await backend.agrep('Сопоставь', path='/missing/')).error == FILE_NOT_FOUND
    assert (await backend.agrep('Сопоставь', glob='SKILL.md')).matches

    globbed = await backend.aglob('SKILL.md')
    assert [item['path'] for item in globbed.matches or []] == [
        f'/{slug}/SKILL.md' for slug in sorted((first_slug, second_slug))
    ]
    assert [item['path'] for item in (await backend.aglob('SKILL.md', path=f'/{first_slug}/')).matches or []] == [
        f'/{first_slug}/SKILL.md'
    ]

    downloaded = await backend.adownload_files([f'/{first_slug}/SKILL.md', '/missing/SKILL.md', '../outside/SKILL.md'])
    assert downloaded[0].content == raw.encode('utf-8')
    assert downloaded[0].error is None
    assert downloaded[1].error == FILE_NOT_FOUND
    assert downloaded[2].error == 'invalid_path'


async def test_backend_is_read_only_and_rejects_unsafe_paths() -> None:
    """Запись отклоняется, обход пути — `invalid_path` до обращения к сервису."""
    service, store, slug, _second = await _seeded()
    backend = _backend(service)
    before = dict(store.objects)

    assert (await backend.awrite(f'/{slug}/SKILL.md', 'hacked')).error
    assert (await backend.aedit(f'/{slug}/SKILL.md', 'План', 'Hacked')).error
    assert (await backend.adelete(f'/{slug}/')).error
    assert (await backend.aupload_files([('/new/SKILL.md', b'x')]))[0].error
    assert store.objects == before

    bad_paths = [
        '/../secret',
        f'/{slug}/../../other/SKILL.md',
        '/a\\b',
        'relative/SKILL.md',
        '/./x',
        '/x\x00/SKILL.md',
    ]
    for path in bad_paths:
        assert (await backend.aread(path)).error == 'invalid_path', path
        assert (await backend.als(path)).error == 'invalid_path', path
    assert (await backend.aread('/')).error == 'invalid_path'
    assert (await backend.aread('//')).error == 'invalid_path'
    assert (await backend.als('/')).error is None
    for path in ('/../secret', '/a\\b', 'relative/SKILL.md'):
        assert (await backend.agrep('x', path=path)).error == 'invalid_path', path
        assert (await backend.aglob('*.md', path=path)).error == 'invalid_path', path
        assert (await backend.adownload_files([path]))[0].error == 'invalid_path'
    assert (await backend.aglob('../*.md')).error == 'invalid_glob'
    assert (await backend.agrep('x', glob='../*.md')).error == 'invalid_glob'
    assert (await backend.aread(f'/{slug}/')).error == FILE_NOT_FOUND
    assert (await backend.aread(f'/{slug}/other.md')).error == FILE_NOT_FOUND
    assert (await backend.aread('/Bad_Slug/SKILL.md')).error == FILE_NOT_FOUND
    assert all(call.startswith('users/alice/skills/') for call in store.list_calls)


async def test_storage_errors_disabled_and_corrupted_objects_are_structured() -> None:
    """Сбой S3, выключенная политика и битый SKILL.md не бросают исключения."""
    service, store, slug, _second = await _seeded()
    backend = _backend(service)

    store.fail_read = RuntimeError('s3 down')
    assert (await backend.aread(f'/{slug}/SKILL.md')).error == 'user_skills_unavailable'
    assert (await backend.adownload_files([f'/{slug}/SKILL.md']))[0].error == 'user_skills_unavailable'
    # list_skills пропускает нечитаемые объекты: discovery остаётся живым без исключения.
    assert (await backend.als('/')).error is None
    assert (await backend.agrep('План')).error is None
    assert (await backend.aglob('*.md')).error is None
    store.fail_read = None

    store.fail_list = ConnectionError('s3 list down')
    assert (await backend.als('/')).error == 'user_skills_unavailable'
    assert (await backend.agrep('План')).error == 'user_skills_unavailable'
    assert (await backend.aglob('*.md')).error == 'user_skills_unavailable'
    store.fail_list = None

    disabled_service, disabled_store = _service(policy=FileMemoryPolicy(enabled=False))
    disabled_store.objects = dict(store.objects)
    disabled = _backend(disabled_service)
    assert (await disabled.als('/')).error == 'user_skills_disabled'
    assert (await disabled.aread(f'/{slug}/SKILL.md')).error == 'user_skills_disabled'
    assert (await disabled.agrep('x')).error == 'user_skills_disabled'
    assert (await disabled.aglob('*.md')).error == 'user_skills_disabled'

    store.objects['users/alice/skills/broken/SKILL.md'] = 'без frontmatter'
    root = await backend.als('/')
    assert all(entry['path'] != '/broken/' for entry in root.entries or [])
    assert (await backend.aread('/broken/SKILL.md')).error == FILE_NOT_FOUND


async def test_empty_user_skills_list_is_not_an_error_for_discovery() -> None:
    """Активный сервис без скиллов отдаёт пустой каталог без ошибки."""
    service, _store = _service()
    backend = _backend(service)

    root = await backend.als('/')
    assert root.error is None
    assert root.entries == []
    assert (await backend.agrep('x')).error is None
    assert (await backend.agrep('x')).matches == []
    assert (await backend.aglob('*.md')).error is None
    assert (await backend.aglob('*.md')).matches == []
    assert (await backend.aread('/missing/SKILL.md')).error == FILE_NOT_FOUND


async def test_user_scoping_isolates_alice_and_bob() -> None:
    """Alice не видит скиллы Bob, а её листинг читает только свой префикс."""
    service, store, alice_slug, second_slug = await _seeded()
    bob_slug = 'foreign-skill'
    alice = _backend(service, 'alice')
    bob = _backend(service, 'bob')

    alice_root = await alice.als('/')
    assert {entry['path'] for entry in alice_root.entries or []} == {f'/{alice_slug}/', f'/{second_slug}/'}
    assert (await alice.aread(f'/{bob_slug}/SKILL.md')).error == FILE_NOT_FOUND
    bob_page = await bob.aread(f'/{bob_slug}/SKILL.md')
    assert bob_page.file_data is not None
    assert 'Чужой скилл' in bob_page.file_data['content']
    bob_matches = await bob.agrep('Чужой')
    assert [item['path'] for item in bob_matches.matches or []] == [f'/{bob_slug}/SKILL.md']
    assert (await bob.agrep('План')).matches == []
    alice_calls = [call for call in store.list_calls if 'alice' in call]
    assert alice_calls
    assert all(call == 'users/alice/skills/' for call in alice_calls)
    assert all(call == 'users/bob/skills/' for call in store.list_calls if 'bob' in call)


def test_sync_surface_reads_skill_and_returns_read_only_errors() -> None:
    """Синхронные методы работают вне event loop и видят тот же `SKILL.md`."""
    content = _FakeContent()
    slug = _SEED
    content.objects[user_skill_object_key('alice', slug)] = render_skill_markdown(_fields(), slug)
    service = UserSkillsService(content, FileMemoryPolicy(enabled=True))
    backend = _backend(service)

    assert [entry['path'] for entry in (backend.ls('/').entries or [])] == [f'/{slug}/']
    page = backend.read(f'/{slug}/SKILL.md')
    assert page.file_data is not None
    assert '# План' in page.file_data['content']
    downloaded = backend.download_files([f'/{slug}/SKILL.md'])
    assert downloaded[0].content is not None
    assert backend.write(f'/{slug}/SKILL.md', 'x').error
    assert backend.grep('План').matches
    assert backend.glob('SKILL.md').matches


async def test_composite_mount_and_skills_middleware_discover_user_skill() -> None:
    """Композит монтирует `/skills/user/`, а `SkillsMiddleware` видит `SKILL.md`."""
    service, store, slug, _second = await _seeded()
    route = _backend(service)
    composite = build_agent_backend(
        workspace_backend=build_agent_backend(),
        extra_routes={_SKILLS_SOURCE: route},
    )
    raw = store.objects[user_skill_object_key('alice', slug)]

    root = await composite.als(_SKILLS_SOURCE)
    assert root.error is None
    assert f'{_SKILLS_SOURCE}{slug}/' in {entry['path'] for entry in root.entries or []}
    page = await composite.aread(f'{_SKILLS_SOURCE}{slug}/SKILL.md')
    assert page.file_data is not None
    assert page.file_data['content'] == raw
    assert (await composite.awrite(f'{_SKILLS_SOURCE}{slug}/SKILL.md', 'x')).error
    packaged = await composite.als('/skills/')
    assert any(entry['path'].startswith('/skills/assistant/') for entry in packaged.entries or [])

    middleware = SkillsMiddleware(
        backend=composite,
        sources=(*AGENT_SKILL_SOURCES['assistant'], _SKILLS_SOURCE),
    )
    update = await middleware.abefore_agent(cast('Any', {'messages': []}), cast('Any', None), cast('Any', None))
    assert update is not None
    assert update.get('skills_load_errors') == []
    loaded = {item['name']: item for item in update['skills_metadata']}
    assert 'structured-plan' in loaded
    assert slug in loaded
    user_skill = loaded[slug]
    assert user_skill['path'] == f'{_SKILLS_SOURCE}{slug}/SKILL.md'
    assert user_skill['metadata'] == {}
    assert user_skill['allowed_tools'] == []
    assert 'include_tools' not in raw
    assert 'metadata:' not in raw


async def test_empty_user_skills_source_does_not_break_discovery() -> None:
    """Пустой каталог `/skills/user/` не создаёт warning и не ломает скиллы продукта."""
    service, _store = _service()
    composite = build_agent_backend(
        workspace_backend=build_agent_backend(),
        extra_routes={_SKILLS_SOURCE: _backend(service)},
    )
    middleware = SkillsMiddleware(
        backend=composite,
        sources=(*AGENT_SKILL_SOURCES['assistant'], _SKILLS_SOURCE),
    )

    update = await middleware.abefore_agent(cast('Any', {'messages': []}), cast('Any', None), cast('Any', None))

    assert update is not None
    assert update.get('skills_load_errors') == []
    assert {item['name'] for item in update['skills_metadata']} >= {'structured-plan'}

# ty: ignore[unknown-argument]
"""Файловая память в UI: фасад, проекция, раздел, обработчики и куратор."""

from __future__ import annotations

from typing import Any, cast

import pytest
from reflex.istate.data import RouterData
from tests.support.storage.memory_workspace_store import InMemoryMemoryContent, InMemoryMemoryWorkspaceRepository
from tests.unit.ui_reflex.memory_support import (
    NOW,
    USER,
    FakeCurationRequestUseCase,
    FakeCurationStatusQuery,
    FakeMemoryFacade,
    make_container,
    make_overview,
    make_skill,
)

from src.application.errors import InvalidCommandError, NotFoundError, VersionConflictError
from src.application.memory_workspace.dto import (
    MemoryCurationStatusView,
)
from src.application.memory_workspace.inbox import MemoryInboxService
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.memory_workspace.ui_queries import (
    MemoryDiffChange,
    MemoryFileMeta,
    MemoryInboxView,
    MemoryRevisionDiff,
    MemoryRevisionSummary,
    MemoryUiFacade,
)
from src.application.user_skills.dto import UserSkillFields
from src.application.user_skills.service import UserSkillsService
from src.domain.user_storage import memory_object_key
from src.ui_reflex.projection import (
    memory_diff_rows,
    memory_file_row,
    memory_inbox_row,
    memory_revision_row,
    memory_skill_row,
)
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.navigation import memory_route
from src.ui_reflex.workspace.sections import memory as memory_section
from src.ui_reflex.workspace.state import WorkspaceState

_NOW = NOW
_OTHER_USER = 'usr_other_owner'


def _state(**fields: Any) -> MemoryState:
    state = MemoryState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    for name, value in fields.items():
        setattr(state, name, value)
    return state


def _real_facade(
    *,
    policy: FileMemoryPolicy | None = None,
    content: InMemoryMemoryContent | None = None,
) -> tuple[MemoryUiFacade, InMemoryMemoryWorkspaceRepository, InMemoryMemoryContent, FileMemoryPolicy]:
    policy = policy or FileMemoryPolicy(enabled=True)
    repository = InMemoryMemoryWorkspaceRepository()
    content = content or InMemoryMemoryContent()
    workspace = MemoryWorkspaceService(repository=repository, content=content, policy=policy, clock=lambda: _NOW)
    inbox = MemoryInboxService(repository=repository, content=content, policy=policy, clock=lambda: _NOW)
    skills = UserSkillsService(content, policy)
    facade = MemoryUiFacade(service=workspace, inbox=inbox, skills=skills, policy=policy)
    return facade, repository, content, policy


# --- Проекция ---------------------------------------------------------------


def test_memory_file_row_marks_core_and_selection() -> None:
    """Строка файла несёт путь, размер и признаки ядра/выбора без текста файла."""
    row = memory_file_row(MemoryFileMeta('MEMORY.md', 12, True), selected=True, locale='ru')

    assert row['path'] == 'MEMORY.md'
    assert row['size_label'] == '12 Б'
    assert row['is_core'] == '1'
    assert row['is_selected'] == '1'


def test_memory_revision_row_localizes_author_date_and_changes() -> None:
    """Строка истории показывает автора, дату-момент с ISO и затронутые пути."""
    summary = MemoryRevisionSummary(
        revision_id=4,
        parent_revision=3,
        author='curator',
        created_at=_NOW,
        is_active=True,
        file_count=2,
        changed_paths=('MEMORY.md', 'notes/goals.md'),
    )

    row = memory_revision_row(summary, locale='ru')

    assert row['revision_label'] == 'v4'
    assert row['author_label'] == 'Куратор'
    assert row['is_active'] == '1'
    assert row['file_count_label'] == 'Файлов: 2'
    assert 'MEMORY.md' in row['changed_paths_text']
    assert row['created_at_iso'] == '2026-11-20T10:00:00+00:00'
    assert row['created_at'] == '20.11 10:00'
    assert 'куратор' in row['author_label'].lower()


def test_memory_diff_rows_show_signs_and_explicit_truncation() -> None:
    """Unified-diff различает строки знаком, а не только цветом, и не режет молча."""
    diff = MemoryRevisionDiff(
        revision_id=2,
        parent_revision=1,
        changes=(
            MemoryDiffChange(path='MEMORY.md', kind='changed', before='цель\nстарое', after='цель\nновое'),
            MemoryDiffChange(path='notes/goals.md', kind='added', before='', after='первая строка\nвторая строка'),
        ),
    )

    rows = memory_diff_rows(diff, locale='ru')
    kinds = {row['kind'] for row in rows}
    texts = '\n'.join(row['text'] for row in rows)
    assert {'meta', 'context', 'added', 'removed'} <= kinds
    assert '-старое' in texts
    assert '+новое' in texts
    assert all(row['row_id'] == str(index) for index, row in enumerate(rows))

    truncated = memory_diff_rows(diff, locale='ru', max_lines=2)
    assert truncated[-1]['kind'] == 'notice'
    assert 'Показаны первые 2 строк' in truncated[-1]['text']


def test_memory_inbox_row_marks_missing_content_honestly() -> None:
    """Отсутствующий текст предложения помечается флагом, а не пустой строкой."""
    item = MemoryInboxView(inbox_id='inbox-1', text='', content_missing=True, created_at=_NOW)

    row = memory_inbox_row(item, locale='en')

    assert row['content_missing'] == '1'
    assert row['text'] == ''
    assert row['created_at_iso'] == '2026-11-20T10:00:00+00:00'


def test_memory_skill_row_exposes_human_fields_for_form() -> None:
    """Строка скилла несёт человеческие поля формы, а не slug/frontmatter."""
    row = memory_skill_row(make_skill())

    assert row['skill_id'] == 'weekly-review'
    assert row['title'] == 'Еженедельный обзор'
    assert row['description'] == 'Подводит итоги недели'
    assert 'Собрать факты' in row['steps_text']
    assert 'slug' not in row


def test_memory_route_builds_history_link_with_revision() -> None:
    """Уведомление получает адрес истории через builder навигации."""
    assert memory_route(tab='history', revision='7') == '/memory?tab=history&revision=7'
    assert memory_route() == '/memory'


# --- Прикладной фасад на реальных сервисах ---------------------------------


async def test_facade_disabled_policy_returns_disabled_overview_without_io() -> None:
    """Выключенная файловая память даёт disabled-обзор без обращения к сервисам."""
    policy = FileMemoryPolicy(enabled=False)
    facade = MemoryUiFacade(service=None, inbox=None, skills=None, policy=policy)

    overview = await facade.overview(USER)

    assert overview.enabled is False
    assert overview.curator_enabled is False
    assert overview.user_skills_enabled is False
    assert overview.files == ()
    assert overview.max_file_bytes == policy.max_memory_file_bytes
    assert await facade.list_skills(USER) == ()
    with pytest.raises(InvalidCommandError):
        await facade.save_file(USER, path='MEMORY.md', content='x', expected_revision=None)


async def test_facade_file_lifecycle_and_owner_isolation() -> None:
    """Сохранение, чтение, diff, откат и удаление работают; чужой владелец получает отказ."""
    # Arrange
    facade, _repository, _content, _policy = _real_facade()

    # Act: сохранение создаёт активную ревизию с файлом.
    first = await facade.save_file(USER, path='MEMORY.md', content='Цели', expected_revision=None)
    await facade.save_file(USER, path='notes/goals.md', content='Цели квартала', expected_revision=first.revision)

    overview = await facade.overview(USER)
    file = await facade.read_file(USER, 'MEMORY.md')
    revisions = await facade.list_revisions(USER)
    diff = await facade.revision_diff(USER, revision=revisions[0].revision_id)
    restored = await facade.restore_revision(
        USER,
        revision=revisions[0].revision_id,
        expected_revision=overview.active_revision,
    )
    deleted = await facade.delete_file(USER, path='notes/goals.md', expected_revision=restored.revision)
    functions = await facade.overview(USER)

    # Assert: ревизии последовательны, состав файлов отражает операции.
    assert overview.enabled is True
    assert overview.curator_enabled is True
    assert overview.user_skills_enabled is True
    assert [item.path for item in overview.files] == ['MEMORY.md', 'notes/goals.md']
    assert overview.files[0].is_core is True
    assert file.content == 'Цели'
    assert file.revision == 2
    assert revisions[0].is_active is True
    assert revisions[0].changed_paths == ('notes/goals.md',)
    assert diff.parent_revision == first.revision
    assert [(change.path, change.kind) for change in diff.changes] == [('notes/goals.md', 'added')]
    assert restored.revision is not None
    assert deleted.revision == restored.revision + 1
    assert [item.path for item in functions.files] == ['MEMORY.md']

    # Чужой владелец не читает файл и ревизию другого пользователя.
    with pytest.raises(NotFoundError):
        await facade.read_file(_OTHER_USER, 'MEMORY.md')
    with pytest.raises(NotFoundError):
        await facade.revision_diff(_OTHER_USER, revision=revisions[0].revision_id)


async def test_facade_controls_inbox_and_forget_all() -> None:
    """Паузы, inbox и Forget All проходят через фасад и сохраняют скиллы."""
    # Arrange
    facade, repository, content, policy = _real_facade()
    inbox_service = MemoryInboxService(
        repository=repository,
        content=content,
        policy=policy,
        clock=lambda: _NOW,
    )
    saved = await facade.save_file(USER, path='MEMORY.md', content='Цели', expected_revision=None)
    await inbox_service.add_note(USER, 'Запомнить цель')
    await facade.save_skill(
        USER,
        skill_id=None,
        fields=UserSkillFields.from_form(
            name='Обзор',
            description='Итоги недели',
            when_to_use='нужен обзор',
            when_not_to_use='нет данных',
            steps='собрать факты',
            boundaries='не менять настройки',
            verification='проверить',
        ),
        expected_revision=None,
    )

    # Act
    controls = await facade.set_controls(USER, read_paused=True, update_paused=False)
    inbox = await facade.list_inbox(USER)
    await facade.discard_inbox_item(USER, inbox[0].inbox_id)
    empty_inbox = await facade.list_inbox(USER)
    result = await facade.forget_all(USER)
    after = await facade.overview(USER)
    skills = await facade.list_skills(USER)

    # Assert
    assert controls.read_paused is True
    assert controls.update_paused is False
    assert inbox[0].text == 'Запомнить цель'
    assert empty_inbox == ()
    assert result.content_cleaned is True
    assert after.active_revision is None
    assert after.files == ()
    assert len(skills) == 1
    assert saved.revision is not None
    assert content.objects  # скилл остался в хранилище после Forget All


async def test_facade_overview_counts_pending_inbox_without_reading_content() -> None:
    """Обзор получает счётчик pending из control plane и не читает тексты inbox из S3."""
    # Arrange
    facade, repository, content, policy = _real_facade()
    inbox_service = MemoryInboxService(
        repository=repository,
        content=content,
        policy=policy,
        clock=lambda: _NOW,
    )
    first = await inbox_service.add_note(USER, 'Первая заметка')
    second = await inbox_service.add_note(USER, 'Вторая заметка')
    await inbox_service.mark_processed(USER, ids=[first.inbox_id], job_id=None)
    content.read_calls.clear()

    # Act
    overview = await facade.overview(USER)
    listed = await facade.list_inbox(USER)

    # Assert
    assert overview.inbox_count == 1
    assert content.read_calls == [second.object_key]
    assert [item.inbox_id for item in listed] == [str(second.inbox_id)]
    assert listed[0].text == 'Вторая заметка'


async def test_facade_read_file_reads_only_requested_key() -> None:
    """Просмотр файла читает из S3 только запрошенный ключ ревизии."""
    # Arrange
    facade, _repository, content, _policy = _real_facade()
    first = await facade.save_file(USER, path='MEMORY.md', content='Ядро', expected_revision=None)
    saved = await facade.save_file(USER, path='notes/goals.md', content='Цели', expected_revision=first.revision)
    content.read_calls.clear()

    # Act
    snapshot = await facade.read_file(USER, 'notes/goals.md')

    # Assert
    assert saved.revision is not None
    assert snapshot.content == 'Цели'
    assert snapshot.revision == saved.revision
    assert content.read_calls == [memory_object_key(USER, saved.revision, 'notes/goals.md')]

    content.read_calls.clear()
    with pytest.raises(NotFoundError):
        await facade.read_file(USER, 'notes/missing.md')
    assert content.read_calls == []


async def test_facade_skill_version_conflict_and_owner_isolation() -> None:
    """Чужой скилл не виден, устаревшая ревизия даёт конфликт версий."""
    # Arrange
    facade, _repository, _content, _policy = _real_facade()
    fields = UserSkillFields.from_form(
        name='Обзор',
        description='Итоги недели',
        when_to_use='нужен обзор',
        when_not_to_use='нет данных',
        steps='собрать факты',
    )
    created = await facade.save_skill(USER, skill_id=None, fields=fields, expected_revision=None)
    updated_fields = UserSkillFields.from_form(
        name='Обзор',
        description='Новые итоги недели',
        when_to_use='нужен обзор',
        when_not_to_use='нет данных',
        steps='собрать факты',
    )
    updated = await facade.save_skill(
        USER,
        skill_id=created.skill_id,
        fields=updated_fields,
        expected_revision=created.revision,
    )

    # Act / Assert
    assert updated.revision != created.revision
    assert [item.skill_id for item in await facade.list_skills(USER)] == [created.skill_id]
    assert await facade.list_skills(_OTHER_USER) == ()
    with pytest.raises(VersionConflictError):
        await facade.save_skill(
            USER,
            skill_id=created.skill_id,
            fields=fields,
            expected_revision=created.revision,
        )
    await facade.delete_skill(USER, skill_id=created.skill_id, expected_revision=updated.revision)
    assert await facade.list_skills(USER) == ()


async def test_facade_forget_all_reports_uncleaned_storage() -> None:
    """Сбой удаления объектов S3 честно отражается `content_cleaned=False`."""

    class _FailingDeleteContent(InMemoryMemoryContent):
        async def delete_prefix(self, prefix: str) -> int:
            del prefix
            raise RuntimeError('s3 down')

    facade, _repository, _content, _policy = _real_facade(content=_FailingDeleteContent())
    await facade.save_file(USER, path='MEMORY.md', content='Цели', expected_revision=None)

    result = await facade.forget_all(USER)

    assert result.content_cleaned is False


# --- Раздел: файлы, история, inbox, скиллы, куратор ------------------------


async def test_section_disabled_memory_has_no_requests_and_no_data() -> None:
    """Выключенная память оставляет пустые списки и не дёргает вкладки."""
    view = _state()
    facade = FakeMemoryFacade(overview=make_overview(enabled=False))
    status_query = FakeCurationStatusQuery()
    container = cast('Any', make_container(facade=facade, status_query=status_query))

    await memory_section.load_memory_section(view, container, user_id=USER)
    await memory_section.ensure_tab_loaded(view, container, user_id=USER, tab='history')

    assert view.memory_loaded is True
    assert view.memory_enabled is False
    assert view.memory_files == []
    assert view.memory_history == []
    assert [name for name, _ in facade.calls] == ['overview']
    assert status_query.calls == []


async def test_section_file_save_conflict_requires_explicit_refresh() -> None:
    """Конфликт сохранения не перезаписывает expected_revision молча и даёт кнопку обновления."""
    # Arrange
    view = _state(
        memory_enabled=True,
        memory_active_revision=2,
        memory_file_revision=2,
        memory_selected_path='MEMORY.md',
        memory_editor_path='MEMORY.md',
        memory_editor_content='Новый текст',
        memory_editor_initial='Старый текст',
    )
    facade = FakeMemoryFacade()
    facade.failures['save_file'] = VersionConflictError('Активная ревизия памяти изменилась.')
    container = cast('Any', make_container(facade=facade))

    # Act: сохранение отклонено конфликтом.
    await memory_section.save_file(view, container, user_id=USER)

    # Assert
    assert view.memory_file_conflict is True
    assert view.memory_editor_content == 'Новый текст'
    assert view.memory_file_revision == 2
    assert view.memory_notice == 'Файл изменён. Обновите данные и повторите сохранение.'
    assert view.memory_save_disabled is True

    # Act: явное «Обновить» перечитывает файл и принимает новую ревизию.
    await memory_section.refresh_file(view, container, user_id=USER)

    # Assert
    assert view.memory_file_conflict is False
    assert view.memory_file_revision == 2
    assert view.memory_editor_content == view.memory_editor_initial
    assert 'Обновлён' in view.memory_notice or 'обновлён' in view.memory_notice
    assert view.memory_can_save is False


async def test_section_file_new_duplicate_path_is_rejected_locally() -> None:
    """Дубль пути по дереву отсекается до сервера и объясняется пользователю."""
    view = _state(
        memory_enabled=True,
        memory_editor_is_new=True,
        memory_editor_path='MEMORY.md',
        memory_editor_content='Другой текст',
        memory_files=[
            {'path': 'MEMORY.md', 'size_bytes': '12', 'size_label': '12 Б', 'is_core': '1', 'is_selected': '0'}
        ],
    )
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    await memory_section.save_file(view, container, user_id=USER)

    assert 'уже есть' in view.memory_notice
    assert all(name != 'save_file' for name, _ in facade.calls)


async def test_section_file_delete_clears_editor_and_reloads_files() -> None:
    """Удаление файла очищает редактор, перечитывает обзор и историю, если она открыта."""
    # Arrange
    view = _state(
        memory_enabled=True,
        memory_active_revision=2,
        memory_file_revision=2,
        memory_selected_path='notes/goals.md',
        memory_editor_path='notes/goals.md',
        memory_editor_content='Цели',
        memory_editor_initial='Цели',
        memory_history_loaded=True,
    )
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    # Act
    await memory_section.delete_file(view, container, user_id=USER, path='notes/goals.md')

    # Assert
    delete_calls = [kwargs for name, kwargs in facade.calls if name == 'delete_file']
    assert delete_calls == [
        {'user_id': USER, 'path': 'notes/goals.md', 'expected_revision': 2},
    ]
    assert view.memory_selected_path == ''
    assert view.memory_editor_content == ''
    assert view.memory_file_conflict is False
    assert view.memory_notice == 'Файл удалён.'
    names = [name for name, _ in facade.calls]
    assert 'overview' in names
    assert 'list_revisions' in names


async def test_section_history_diff_and_restore_conflict() -> None:
    """Выбор ревизии строит diff, а конфликт отката обновляет список и сообщает причину."""
    # Arrange
    view = _state(memory_enabled=True, memory_active_revision=2)
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))
    await memory_section.load_history(view, container, user_id=USER)

    # Act: выбор старой ревизии.
    await memory_section.select_revision(view, container, user_id=USER, revision_id='2')

    # Assert
    assert view.memory_selected_revision == 2
    assert view.memory_diff_can_restore is False
    assert any(row['kind'] == 'added' for row in view.memory_diff)

    # Act: конфликт отката.
    facade.failures['restore_revision'] = VersionConflictError('Активная ревизия изменилась.')
    await memory_section.restore_revision(view, container, user_id=USER, revision_id='1')

    # Assert
    assert view.memory_notice == 'Память изменилась. Список обновлён, повторите.'
    names = [name for name, _ in facade.calls]
    assert names.count('list_revisions') >= 2
    assert 'overview' in names


async def test_section_history_restore_success_creates_new_revision_and_notice() -> None:
    """Успешный откат перечитывает обзор и историю и не стирает сообщение."""
    view = _state(
        memory_enabled=True,
        memory_active_revision=2,
        memory_history_loaded=True,
        memory_selected_revision=1,
    )
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    await memory_section.restore_revision(view, container, user_id=USER, revision_id='1')

    restore_calls = [kwargs for name, kwargs in facade.calls if name == 'restore_revision']
    assert restore_calls == [{'user_id': USER, 'revision': 1, 'expected_revision': 2}]
    assert view.memory_notice == 'Ревизия восстановлена.'
    assert 'overview' in [name for name, _ in facade.calls]


async def test_section_inbox_discard_updates_count_and_keeps_missing_content_row() -> None:
    """Inbox показывает отсутствующий текст честно и после удаления обновляет счётчик."""
    # Arrange
    view = _state(memory_enabled=True)
    missing = MemoryInboxView(inbox_id='inbox-missing', text='', content_missing=True, created_at=_NOW)
    facade = FakeMemoryFacade(
        inbox=[
            MemoryInboxView(inbox_id='inbox-1', text='Запомнить цель', content_missing=False, created_at=_NOW),
            missing,
        ]
    )
    container = cast('Any', make_container(facade=facade))

    # Act
    await memory_section.load_inbox(view, container, user_id=USER)
    rows_before = list(view.memory_inbox)
    await memory_section.discard_inbox_item(view, container, user_id=USER, inbox_id='inbox-1')

    # Assert
    assert rows_before[0]['text'] == 'Запомнить цель'
    assert rows_before[1]['content_missing'] == '1'
    assert rows_before[1]['text'] == ''
    assert [row['inbox_id'] for row in view.memory_inbox] == ['inbox-missing']
    assert view.memory_inbox_count == 1
    assert view.memory_notice == 'Предложение удалено.'


async def test_section_skills_save_conflict_and_disabled_state() -> None:
    """Скиллы: disabled без запроса, конфликт закрывает форму и просит обновить список."""
    # Arrange: выключенные скиллы не читаются.
    disabled = _state(memory_enabled=True, memory_user_skills_enabled=False)
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))
    await memory_section.load_skills(disabled, container, user_id=USER)
    assert disabled.memory_skills == []
    assert all(name != 'list_skills' for name, _ in facade.calls)

    # Arrange: форма редактирования заполнена.
    view = _state(
        memory_enabled=True,
        memory_user_skills_enabled=True,
        memory_skills_loaded=True,
        memory_skills=[
            {
                'skill_id': 'weekly-review',
                'revision': 'rev-1',
                'title': 'Еженедельный обзор',
                'description': 'Подводит итоги недели',
                'when_to_use': 'нужен обзор недели',
                'when_not_to_use': 'нет данных',
                'steps_text': 'Собрать факты',
                'boundaries': '',
                'verification': '',
            }
        ],
    )
    memory_section.open_skill_form(view, 'weekly-review')
    view.memory_skill_description = 'Новое описание'
    facade.failures['save_skill'] = VersionConflictError('Скилл был изменён.')

    # Act
    await memory_section.save_skill(view, container, user_id=USER)

    # Assert
    save_calls = [kwargs for name, kwargs in facade.calls if name == 'save_skill']
    assert save_calls[0]['skill_id'] == 'weekly-review'
    assert save_calls[0]['expected_revision'] == 'rev-1'
    assert isinstance(save_calls[0]['fields'], UserSkillFields)
    assert save_calls[0]['fields'].description == 'Новое описание'
    assert view.memory_notice == 'Скилл изменён. Обновите список и повторите.'
    assert view.memory_skill_editing is False
    assert 'list_skills' in [name for name, _ in facade.calls]


async def test_section_skill_save_success_notice_and_delete() -> None:
    """Сохранение скилла даёт обещанный notice, удаление подтверждается и обновляет список."""
    # Arrange
    view = _state(memory_enabled=True, memory_user_skills_enabled=True)
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))
    memory_section.start_new_skill(view)
    view.memory_skill_name = 'Обзор'
    view.memory_skill_description = 'Итоги недели'
    view.memory_skill_when_to_use = 'нужен обзор'
    view.memory_skill_when_not_to_use = 'нет данных'
    view.memory_skill_steps = 'Собрать факты\nВыделить шаг'

    # Act
    await memory_section.save_skill(view, container, user_id=USER)

    # Assert
    assert view.memory_notice == 'Скилл сохранён. Изменения подействуют со следующего запуска агента.'
    assert view.memory_skill_editing is False
    assert 'list_skills' in [name for name, _ in facade.calls]

    # Act: удаление скилла.
    await memory_section.delete_skill(
        view,
        container,
        user_id=USER,
        skill_id='weekly-review',
        revision='rev-1',
    )

    # Assert
    delete_calls = [kwargs for name, kwargs in facade.calls if name == 'delete_skill']
    assert delete_calls == [{'user_id': USER, 'skill_id': 'weekly-review', 'expected_revision': 'rev-1'}]
    assert view.memory_notice == 'Скилл удалён.'


async def test_section_skill_invalid_command_is_shown_in_russian_only() -> None:
    """Понятная причина валидации показывается в RU и не протекает сырой в EN."""
    view = _state(
        memory_enabled=True,
        memory_user_skills_enabled=True,
        memory_skill_editing=True,
        memory_skill_name='Секрет',
    )
    facade = FakeMemoryFacade()
    facade.failures['save_skill'] = InvalidCommandError('Название скилла обязательно.')
    container = cast('Any', make_container(facade=facade))

    await memory_section.save_skill(view, container, user_id=USER)
    assert view.memory_notice == 'Название скилла обязательно.'

    view.locale = 'en'
    await memory_section.save_skill(view, container, user_id=USER)
    assert view.memory_notice == 'The command was rejected.'


async def test_section_controls_save_flags_and_leave_on_failure() -> None:
    """Тумблеры пишут фактическое значение и не переключаются при отказе сервера."""
    view = _state(memory_enabled=True)
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    await memory_section.set_controls(view, container, user_id=USER, read_paused=True)
    assert view.memory_read_paused is True
    assert view.memory_notice == 'Настройки сохранены.'

    facade.failures['set_controls'] = RuntimeError('db down')
    await memory_section.set_controls(view, container, user_id=USER, update_paused=True)
    assert view.memory_update_paused is False
    assert view.memory_notice_kind == 'error'
    assert view.memory_read_paused is True


@pytest.mark.parametrize(
    ('outcome', 'expected_notice', 'polling'),
    [
        ('queued', 'Задача актуализации поставлена в очередь.', True),
        ('already_running', 'Актуализация уже выполняется.', True),
        ('no_input', 'Новых данных нет — актуализация не требуется.', False),
        ('paused', 'Актуализация памяти на паузе.', False),
        ('disabled', 'Куратор выключен настройкой установки.', False),
        ('failed', 'Не удалось актуализировать память.', False),
    ],
)
async def test_section_request_curation_reports_each_outcome(
    outcome: str,
    expected_notice: str,
    polling: bool,
) -> None:
    """Ручной запуск куратора показывает честный исход и опрашивает только активные задачи."""
    # Arrange
    view = _state(memory_enabled=True, memory_curator_enabled=True, memory_update_paused=False)
    use_case = FakeCurationRequestUseCase(outcome=outcome, status='pending' if polling else 'failed')
    container = cast('Any', make_container(request_use_case=use_case))

    # Act
    await memory_section.request_curation(view, container, user_id=USER)

    # Assert
    assert use_case.calls == [USER]
    assert view.memory_notice == expected_notice
    assert view.memory_curation_polling is polling


async def test_section_request_curation_guard_blocks_paused_and_running() -> None:
    """На паузе или при активной задаче повторный запрос не уходит в use case."""
    facade = FakeMemoryFacade()
    use_case = FakeCurationRequestUseCase()
    container = cast('Any', make_container(facade=facade, request_use_case=use_case))

    paused = _state(memory_enabled=True, memory_curator_enabled=True, memory_update_paused=True)
    await memory_section.request_curation(paused, container, user_id=USER)
    running = _state(memory_enabled=True, memory_curator_enabled=True, memory_curation_status='running')
    await memory_section.request_curation(running, container, user_id=USER)

    assert use_case.calls == []


async def test_section_poll_curation_announces_terminal_and_refreshes_data() -> None:
    """Опрос останавливается на терминале, показывает итог и обновляет обзор/историю."""
    # Arrange
    view = _state(
        memory_enabled=True,
        memory_curator_enabled=True,
        memory_curation_status='running',
        memory_curation_polling=True,
        memory_history_loaded=True,
    )
    status_query = FakeCurationStatusQuery(
        [
            MemoryCurationStatusView(job_id='job-1', status='completed', last_curated_at=_NOW),
        ]
    )
    container = cast('Any', make_container(status_query=status_query))

    # Act
    await memory_section.poll_curation(view, container, user_id=USER)

    # Assert
    assert view.memory_curation_status == 'completed'
    assert view.memory_curation_polling is False
    assert view.memory_notice == 'Память актуализирована.'
    names = [name for name, _ in container.memory_ui_service.calls]
    assert 'overview' in names
    assert 'list_revisions' in names


async def test_section_poll_curation_failure_code_is_safe() -> None:
    """Терминальный failed показывает общий текст и перевод известного кода, без raw."""
    view = _state(
        memory_enabled=True,
        memory_curation_status='running',
        memory_curation_polling=True,
    )
    status_query = FakeCurationStatusQuery(
        [
            MemoryCurationStatusView(job_id='job-1', status='failed', error_code='provider_unavailable'),
        ]
    )
    container = cast('Any', make_container(status_query=status_query))

    await memory_section.poll_curation(view, container, user_id=USER)

    assert view.memory_notice.startswith('Не удалось актуализировать память.')
    assert 'Провайдер модели недоступен.' in view.memory_notice
    assert view.memory_curation_polling is False


async def test_section_poll_curation_stops_after_failure_cap() -> None:
    """Серия отказов запроса статуса останавливает опрос и сообщает причину."""
    view = _state(
        memory_enabled=True,
        memory_curation_status='pending',
        memory_curation_polling=True,
    )
    status_query = FakeCurationStatusQuery()
    status_query.failure = RuntimeError('db down')
    container = cast('Any', make_container(status_query=status_query))

    for _ in range(memory_section.CURATION_MAX_POLL_ERRORS):
        await memory_section.poll_curation(view, container, user_id=USER)

    assert view.memory_curation_polling is False
    assert view.memory_curation_poll_errors == memory_section.CURATION_MAX_POLL_ERRORS
    assert 'Статус недоступен' in view.memory_notice


async def test_section_forget_all_clears_files_history_inbox_but_keeps_skills() -> None:
    """Forget All очищает память, историю и inbox, но не пользовательские скиллы."""
    view = _state(
        memory_enabled=True,
        memory_user_skills_enabled=True,
        memory_selected_path='MEMORY.md',
        memory_editor_content='текст',
        memory_history=[{'revision_id': '1'}],
        memory_history_loaded=True,
        memory_inbox=[{'inbox_id': 'inbox-1'}],
        memory_inbox_count=1,
        memory_skills=[{'skill_id': 'weekly-review', 'revision': 'rev-1', 'title': 'Обзор'}],
    )
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    await memory_section.forget_all(view, container, user_id=USER)

    assert view.memory_notice == 'Память очищена.'
    assert view.memory_selected_path == ''
    assert view.memory_history == []
    assert view.memory_inbox == []
    assert view.memory_inbox_count == 0
    assert view.memory_skills == [{'skill_id': 'weekly-review', 'revision': 'rev-1', 'title': 'Обзор'}]


async def test_section_forget_all_partial_message_is_honest() -> None:
    """Неполная очистка хранилища не подменяется сообщением об успехе."""
    view = _state(memory_enabled=True)
    facade = FakeMemoryFacade()
    facade.forget_result = facade.forget_result.__class__(
        memory_epoch=1,
        revisions_removed=2,
        inbox_removed=1,
        content_cleaned=False,
    )
    container = cast('Any', make_container(facade=facade))

    await memory_section.forget_all(view, container, user_id=USER)

    assert view.memory_notice == 'Память очищена не полностью: файлы в хранилище удалить не удалось.'
    assert view.memory_notice_kind == 'error'


async def test_section_apply_route_query_opens_history_revision() -> None:
    """Переход из уведомления открывает вкладку истории и выбранную ревизию."""
    view = _state(memory_enabled=True)
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    await memory_section.apply_route_query(view, container, user_id=USER, tab='history', revision='2')

    assert view.memory_tab == 'history'
    assert view.memory_history_loaded is True
    assert view.memory_selected_revision == 2
    assert view.memory_diff
    assert view.memory_notice == ''


def test_state_computed_statuses_and_limits_have_text_tones() -> None:
    """Статусы пауз, куратора и лимитов вычисляются текстом, а не только цветом."""
    view = _state(
        memory_enabled=True,
        memory_curator_enabled=True,
        memory_read_paused=True,
        memory_update_paused=True,
        memory_active_revision=3,
        memory_editor_is_new=False,
        memory_file_revision=3,
        memory_editor_size_bytes=10,
        memory_max_file_bytes=1024,
        memory_core_max_chars=4000,
        memory_history_limit=20,
        memory_history_retention_days=90,
        memory_selected_revision=3,
    )

    assert view.memory_read_status_label == 'Пауза: в ответах не используется'
    assert view.memory_read_status_tone == 'warning'
    assert view.memory_update_status_label == 'Актуализация на паузе'
    assert view.memory_active_revision_label == 'v3'
    assert 'v3' in view.memory_editor_meta_label
    assert '1024' in view.memory_limits_hint
    assert view.memory_diff_title == 'Изменения в v3'

    view.memory_selected_revision = 0
    assert view.memory_diff_title == ''


def test_state_reset_clears_identity_bound_memory_fields() -> None:
    """Смена principal не оставляет выбранный файл, ревизию и сообщения."""
    view = _state(
        memory_loaded=True,
        memory_enabled=True,
        memory_selected_path='MEMORY.md',
        memory_editor_content='секрет',
        memory_history=[{'revision_id': '1'}],
        memory_notice='ошибка',
        memory_notice_kind='error',
        memory_curation_polling=True,
        memory_curation_status='running',
    )

    view.reset_content()

    assert view.memory_loaded is False
    assert view.memory_enabled is False
    assert view.memory_selected_path == ''
    assert view.memory_editor_content == ''
    assert view.memory_history == []
    assert view.memory_notice == ''
    assert view.memory_notice_kind == 'info'
    assert view.memory_curation_polling is False
    assert view.memory_curation_status == ''


async def test_workspace_route_query_opens_history_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Query уведомления открывает историю и выбирает ревизию при загрузке раздела."""
    # Arrange
    memory = _state(memory_loaded=True, memory_enabled=True)
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    workspace.router = RouterData.from_router_data(
        {
            'pathname': '/memory',
            'asPath': '/memory?tab=history&revision=2',
            'query': {'tab': 'history', 'revision': '2'},
        }
    )

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is MemoryState:
            return memory
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    # Act
    await workspace._apply_memory_route_query(cast('Any', make_container()), user_id=USER)

    # Assert
    assert memory.memory_tab == 'history'
    assert memory.memory_selected_revision == 2
    assert memory.memory_diff


async def test_state_switch_handlers_send_new_paused_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тумблеры пишут новое состояние паузы прямо в `read_paused`/`update_paused`."""
    state = _state(memory_loaded=True, memory_enabled=True, memory_curator_enabled=True)
    facade = FakeMemoryFacade()
    container = make_container(facade=facade)

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return USER

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(MemoryState, 'get_state', _get_state)
    monkeypatch.setattr('src.ui_reflex.workspace.memory_state.get_app_container', lambda: container)

    await state.set_memory_read_paused(True)
    await state.set_memory_update_paused(True)

    calls = [kwargs for name, kwargs in facade.calls if name == 'set_controls']
    assert calls == [
        {'user_id': USER, 'read_paused': True, 'update_paused': None},
        {'user_id': USER, 'read_paused': None, 'update_paused': True},
    ]
    assert state.memory_read_paused is True
    assert state.memory_update_paused is True
